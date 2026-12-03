#!/usr/bin/env python3
"""
competitor_pipeline.py
----------------------
Playwright port of the Selenium Lumens prototype, wrapped in the queue / worker /
checkpoint / Excel-report pipeline that lumen.py expects.

Public API (unchanged):
    CompetitorPipeline(
        context=..., pages=[...], sellers=[...],
        checkpoint_path=..., report_path=...,
        log=..., overwrite_links=...,
        captcha_api_key=None, screenshot_dir=None,
    )
    .initialize()
    .start_workers()
    .schedule(record, product, link_products, brand_name, write_lock)
    .reassign_pages(extra_pages)
    .join_and_shutdown()
    .write_report(product_names=None)
    .reset_checkpoint_files()

Per-product flow (from the Selenium prototype):
    1. Clean size, build 3 queries (loose -> specific).
    2. Open Google Shopping, scroll, collect the first 10 product cards.
    3. A card matches if the MFR ID is in its title, else if its image is
       IDENTICAL / SIMILAR to the Lumens image.
    4. For each matched card (in order): open the offer box -> ensure_color ->
       click "More stores" -> extract offers.
    5. Verify the card: open the Lumens offer in a new tab and check the MFR ID
       is on that page (VERIFY_LUMENS). If not verified, try the next card.
    6. Keep the non-Lumens offers whose site fuzzy-matches the sellers sheet
       (>= 80), open each in a NEW TAB, read the price, close the tab.
    7. Price order: JSON-LD -> meta -> [data-price] -> class*=price ->
       generic recursive JSON price walk.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote_plus,
    urlencode,
    urlparse,
    urlsplit,
    urlunsplit,
)

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from rapidfuzz import fuzz

from src.automation import img_compare as image_compare
from src.automation.captcha_playwright import is_captcha_page, solve_captcha_playwright

# --------------------------------------------------------------------------- config
COMPETITOR_WORKERS = 3

GOOGLE_SHOPPING_URL = "https://www.google.com/search?q={query}"

MAX_PRODUCTS_TO_CHECK = 10          # first N cards on the results page
MAX_MORE_STORES_CLICKS = 6
MATCHING_VERSION = 7                # bumped: logic changed, old checkpoints are ignored
BLOCK_LIMIT = 3
COLOR_MATCH_THRESHOLD = 80
SELLER_FUZZY_THRESHOLD = 80
VERIFY_LUMENS = True                # the old found=False mode; False = old found=True

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BLOCK_MARKERS = (
    "access denied", "captcha", "verify you are human", "verify you are a human",
    "just a moment", "unusual traffic", "are you a robot", "pardon our interruption",
    "attention required", "performing security verification",
    "verifying you are human", "checking your browser", "press & hold",
)

PAGE_OPEN_TIMEOUT_MS = 30_000
SELLER_INITIAL_SETTLE_MS = 3_500
SELLER_BLOCK_WAIT_MS = 20_000
LUMENS_VERIFY_SETTLE_MS = 3_000

SCREENSHOT_DIR = Path("Screenshots")

CAPTCHA_COOLDOWN_SECONDS = 5.0
CAPTCHA_MAX_SOLVES_PER_PRODUCT = 2

GOOGLE_CONTINUE_MARKERS = (
    "you'll be able to continue in a few seconds",
    "you\u2019ll be able to continue in a few seconds",
    "don't refresh this page",
    "don\u2019t refresh this page",
    "do not refresh",
    "please don't refresh",
    "please don\u2019t refresh",
)

# Cloudflare / "verify you are human" interstitial on seller sites
CF_MARKERS = (
    "just a moment", "verify you are human", "verifying you are human",
    "checking your browser", "performing security verification", "ray id",
)
CF_IFRAME_SEL = ('iframe[src*="challenges.cloudflare.com"], '
                 'iframe[title*="Cloudflare" i], iframe[title*="challenge" i]')
CONTINUE_BTN_RE = re.compile(r"^\s*continue\b", re.I)
CONTINUE_WAIT_MS = 30_000
CHALLENGE_CLEAR_WAIT_MS = 15_000

# ------------------------------------------------------------------ selectors
OFFER_CTX_SEL = 'div[data-report-feedback-about-context]'
OFFER_LIST_SEL = 'div[role="list"][data-ntof]'
CARD_TITLE_CLASS = ".gkQHve"

COLOR_ROOT_SEL = 'div.tCCaJe'
COLOR_SELECTED_SEL = COLOR_ROOT_SEL + ' a[role="button"][data-selected="true"]'
COLOR_SWATCH_SEL = COLOR_ROOT_SEL + ' a[role="button"][data-label]'

VARIANT_BTN_XPATH = (
    'xpath=//div[@role="listitem"]'
    '//div[@role="button" and @data-pvf]'
    '[not(ancestor::g-dialog)]'
)
VARIANT_SELECTED_XPATH = VARIANT_BTN_XPATH + '[@selected="true"]'
VARIANT_LABEL_SEL = "span.cHaqb"

# generic JSON price walk
JSON_PRICE_KEYS = {
    "price", "saleprice", "currentprice", "regularprice", "finalprice",
    "offerprice", "lowprice", "highprice", "listprice", "amount",
    "sellingprice", "discountedprice",
}
# keys we are willing to PICK (regular/list/high/amount are collected but too noisy)
JSON_PICK_PRIORITY = [
    "finalprice", "saleprice", "currentprice", "offerprice",
    "sellingprice", "discountedprice", "price", "lowprice",
]

REPORT_COLUMNS = [
    "Lumens Product Name", "MFR ID", "Lumens URL", "Lumens Price",
    "Search Query", "Search URL", "Match Method", "Matched Google Title",
    "Seller", "Seller Domain", "Seller URL", "Final URL",
    "Google Listed Price", "Seller Page Price", "Price Source",
    "Price Diff (Seller - Lumens)", "MFR On Seller Page",
    "Other Domains Offered", "Status", "Screenshot",
]

# --------------------------------------------------------------------------- page JS
EXTRACT_CARDS_JS = f"""
() => {{
  const out = [];
  const seen = new Set();
  document.querySelectorAll('product-viewer-entrypoint').forEach((el, idx) => {{
    el.setAttribute('data-cp-idx', String(idx));
    const root = el.closest('[data-pid]') || el;
    const pid = root.getAttribute('data-pid') || root.getAttribute('data-oid') || ('idx' + idx);
    if (seen.has(pid)) return;
    seen.add(pid);
    const label = (el.querySelector('[role="button"][aria-label]')?.getAttribute('aria-label') || '')
                + ' ' + (root.getAttribute('aria-label') || '');
    const title = (el.querySelector('div[data-pv][pvet][jsaction] > div:nth-child(2) > div[style]')?.textContent ||
                   el.querySelector('{CARD_TITLE_CLASS}')?.textContent ||
                   el.querySelector('[role="heading"], h3, [data-title]')?.textContent || '').trim();
    const imgs = [...el.querySelectorAll('img')]
      .filter(i => !(i.getAttribute('style') || '').includes('16px'))
      .map(i => i.currentSrc || i.src || '')
      .filter(s => s && !s.includes('favicon'));
    const hrefs = [...el.querySelectorAll('a[href]')].map(a => a.href);
    const deferredImg = el.querySelector('img[data-deferred="2"]')?.getAttribute('src') || '';
    out.push({{ idx, pid, title, text: (el.innerText || '') + ' ' + label + ' ' + title,
              imgs, hrefs, deferred_img: deferredImg }});
  }});
  return out;
}}
"""

EXTRACT_OFFERS_JS = f"""
() => {{
  const out = [];
  const seen = new Set();
  const lists = [...document.querySelectorAll('{OFFER_LIST_SEL}')];
  const roots = lists.length ? lists : [document];

  for (const root of roots) {{
    for (const ctxEl of root.querySelectorAll('{OFFER_CTX_SEL}')) {{
      if (ctxEl.closest('g-dialog')) continue;
      const ctx = (ctxEl.getAttribute('data-report-feedback-about-context') || ctxEl.textContent || '').trim();
      if (!ctx) continue;

      let a = ctxEl.closest('a[href]');
      if (!a) {{
        let p = ctxEl.parentElement;
        while (p && !a && p.querySelectorAll('{OFFER_CTX_SEL}').length === 1) {{
          a = p.querySelector('a[href]');
          p = p.parentElement;
        }}
      }}
      if (!a) continue;

      const href = a.href || '';
      if (!href) continue;
      const key = ctx + '|' + href;
      if (seen.has(key)) continue;
      seen.add(key);

      const sellerEl = ctxEl.closest('.hP4iBf') || ctxEl;
      const seller = (sellerEl.textContent || ctx).trim();
      const priceEl = a.querySelector('[aria-label^="Current price"]') || a.querySelector('.Pgbknd');
      const google_price = priceEl ? (priceEl.getAttribute('aria-label') || priceEl.textContent || '') : '';

      out.push({{ seller, href, google_price, context: ctx }});
    }}
  }}
  return out;
}}
"""

JSON_SCRIPTS_JS = """
() => Array.from(document.scripts)
  .filter(s => s.type === 'application/ld+json' || s.type === 'application/json'
               || s.id === '__NEXT_DATA__')
  .map(s => ({ type: s.type || '', id: s.id || '', text: (s.textContent || '').trim() }))
  .filter(s => s.text)
"""

META_PRICE_JS = """
() => {
  const sels = ['meta[property="product:price:amount"]', 'meta[property="og:price:amount"]',
                'meta[itemprop="price"]', '[itemprop="price"]'];
  for (const s of sels) {
    const el = document.querySelector(s);
    if (!el) continue;
    const v = el.getAttribute('content') || el.getAttribute('value') || el.textContent;
    if (v && /\\d/.test(v)) return { value: v, source: s };
  }
  const d = document.querySelector('[data-price]');
  if (d && /\\d/.test(d.getAttribute('data-price') || '')) return { value: d.getAttribute('data-price'), source: '[data-price]' };
  for (const el of document.querySelectorAll('[class*="price" i]')) {
    if (el.closest('del, s, [class*="was" i], [class*="old" i], [class*="strike" i], [class*="compare" i], [class*="msrp" i]')) continue;
    const m = (el.textContent || '').match(/\\$\\s?\\d[\\d,]*(?:\\.\\d{2})?/);
    if (m) return { value: m[0], source: 'dom:class*=price' };
  }
  return null;
}
"""


# --------------------------------------------------------------------------- small helpers
def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _contains(text, code) -> bool:
    nc = _norm(code)
    return len(nc) >= 4 and nc in _norm(text)


def _slug(s, n: int = 60) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s or "")).strip("_")[:n] or "x"


def _clean_site_text(text) -> str:
    """Lower-case, drop scheme/www, keep '.com', strip every other special character."""
    s = re.sub(r"https?://|\bwww\.", "", str(text or "").lower())
    s = s.replace(".com", "\x00")
    s = re.sub(r"[^a-z0-9\x00]", "", s)
    return s.replace("\x00", ".com")


def clean_site_name(site_name) -> str:
    """Remove special characters, keeping only letters, digits and spaces."""
    return re.sub(r"[^A-Za-z0-9\s]", "", str(site_name or "")).strip()


def fuzzy_match(str1, str2, threshold: int = 80) -> bool:
    if not str1 or not str2:
        return False
    return fuzz.ratio(str(str1).lower().strip(), str(str2).lower().strip()) >= threshold


def check_for_bot(page_source: str) -> bool:
    low = (page_source or "").lower()
    return "verify you are a human" in low or "unusual traffic" in low


async def scroll_to_bottom(page, smooth: bool = True) -> None:
    behavior = "smooth" if smooth else "auto"
    await page.evaluate(
        "(b) => window.scrollTo({ top: document.documentElement.scrollHeight, behavior: b })",
        behavior,
    )


def save_price_urls(file_path, mfr_id, urls) -> None:
    """Write MFR ID + Price URL columns to an Excel file (utility, not used by the pipeline)."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["MFR ID", "Price URL"])
    for u in urls:
        ws.append([mfr_id, u])
    wb.save(file_path)


def _clean_size(size) -> str:
    s = str(size or "").strip()
    return "" if s.isalpha() else s


def _host(url) -> str:
    if not url:
        return ""
    u = str(url).strip()
    if "//" not in u:
        u = "https://" + u
    h = (urlparse(u).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def _unwrap_google(href: str) -> str:
    try:
        p = urlparse(href)
    except ValueError:
        return href
    if (p.hostname or "").endswith("google.com") and p.path in ("/url", "/aclk"):
        q = parse_qs(p.query)
        for k in ("q", "url", "adurl"):
            if q.get(k) and q[k][0].startswith("http"):
                return q[k][0]
    return href


def _is_google_host(url_or_host: str) -> bool:
    h = url_or_host if "." in url_or_host and "/" not in url_or_host else _host(url_or_host)
    return h.endswith("google.com")


def _clean_url(url: str) -> str:
    s = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(s.query, keep_blank_values=True)
         if k != "srsltid" and not k.startswith("utm_")]
    return urlunsplit((s.scheme, s.netloc, s.path, urlencode(q), ""))


def _to_float(s) -> Optional[float]:
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return float(s)
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(s))
    if not m:
        return None
    try:
        return float(m.group().replace(",", ""))
    except ValueError:
        return None


def _clean_color(color: str) -> str:
    return re.sub(r"\s+", " ", str(color or "")).strip()


def _offer_prices(offers) -> list:
    out = []
    if isinstance(offers, list):
        for o in offers:
            out += _offer_prices(o)
    elif isinstance(offers, dict):
        for k in ("price", "lowPrice"):
            if offers.get(k) not in (None, ""):
                out.append((offers[k], offers.get("priceCurrency")))
                return out
        spec = offers.get("priceSpecification")
        if spec:
            out += _offer_prices(spec)
        if offers.get("offers"):
            out += _offer_prices(offers["offers"])
    return out


def _price_from_jsonld(blobs: list, mfr: str):
    """JSON-LD price; prefers the Product whose sku/mpn/model/name contains the MFR ID."""
    cands = []

    def walk(node):
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            if "@graph" in node:
                walk(node["@graph"])
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if "Product" in types or "ProductGroup" in types or node.get("offers"):
                ident = " ".join(str(node.get(k, "")) for k in
                                 ("sku", "mpn", "model", "productID", "name"))
                for val, cur in _offer_prices(node.get("offers")):
                    f = _to_float(val)
                    if f is not None:
                        cands.append((_contains(ident, mfr), f, cur))
            if node.get("hasVariant"):
                walk(node["hasVariant"])

    for blob in blobs:
        try:
            walk(json.loads(blob))
        except (ValueError, TypeError):
            continue
    if not cands:
        return None, None
    for c in cands:
        if c[0]:
            return c[1], c[2]
    return cands[0][1], cands[0][2]


def extract_prices_from_json(blobs: list[str], limit: int = 300) -> list[dict]:
    """Recursively walk JSON blobs (ld+json, application/json, __NEXT_DATA__) for
    price-like keys. Keeps values > 0, de-duplicates on (price, currency)."""
    results: list[dict] = []
    seen: set = set()

    def find(data, context: str = ""):
        if len(results) >= limit:
            return
        if isinstance(data, dict):
            currency = data.get("priceCurrency") or data.get("currency") or None
            ident = " ".join(str(data.get(k, "")) for k in
                             ("name", "sku", "mpn", "model", "productID")).strip()
            ctx = ident or context
            for key, value in data.items():
                nk = re.sub(r"[^a-z]", "", str(key).lower())
                if (nk in JSON_PRICE_KEYS
                        and isinstance(value, (str, int, float, Decimal))
                        and not isinstance(value, bool)):
                    m = re.search(r"\d+(?:,\d{3})*(?:\.\d+)?", str(value).strip())
                    if m:
                        price = m.group().replace(",", "")
                        try:
                            if Decimal(price) > 0:
                                uk = (price, currency)
                                if uk not in seen:
                                    seen.add(uk)
                                    results.append({
                                        "price": float(price), "currency": currency,
                                        "key": str(key), "context": ctx,
                                    })
                        except InvalidOperation:
                            pass
                find(value, ctx or str(key))
        elif isinstance(data, list):
            for item in data:
                find(item, context)

    for blob in blobs:
        try:
            find(json.loads(blob))
        except (ValueError, TypeError):
            continue
    return results


def _pick_json_price(cands: list[dict], mfr: str) -> Optional[dict]:
    """Choose the most likely selling price from the noisy JSON-walk candidates."""
    def nk(c):
        return re.sub(r"[^a-z]", "", c["key"].lower())

    usable = [c for c in cands if nk(c) in JSON_PICK_PRIORITY]
    if not usable:
        return None
    return min(usable, key=lambda c: (
        0 if _contains(c["context"], mfr) else 1,
        JSON_PICK_PRIORITY.index(nk(c)),
    ))


def load_sellers_from_excel(path, sheet_name: str = "details", column: Optional[str] = None) -> list[str]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    names = {n.lower(): n for n in wb.sheetnames}
    if sheet_name.lower() not in names:
        raise KeyError(f"Sheet '{sheet_name}' not found. Available: {wb.sheetnames}")
    ws = wb[names[sheet_name.lower()]]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []

    domain_re = re.compile(r"^(https?://)?([a-z0-9-]+\.)+[a-z]{2,}(/.*)?$", re.I)
    wanted = {column.lower()} if column else {"url", "urls", "domain", "domains", "website",
                                              "seller", "seller sites", "site", "competitor"}
    header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]
    col_idx = next((i for i, h in enumerate(header) if h in wanted), None)

    values = ([r[col_idx] for r in rows[1:] if col_idx < len(r)]
              if col_idx is not None else [c for r in rows for c in r])

    out, seen = [], set()
    for v in values:
        if isinstance(v, str) and domain_re.match(v.strip()):
            h = _host(v)
            if h and h not in seen:
                seen.add(h)
                out.append(v.strip())
    return out


# ===========================================================================
# PriceComparisonBox: open box -> ensure_color -> click_more_sites -> extract,
# then verify the card through the Lumens offer page.
# ===========================================================================
class PriceComparisonBox:
    def __init__(self, record: dict, pipeline: "CompetitorPipeline"):
        self.record = record
        self.pipeline = pipeline
        self.log = pipeline.log
        self.mfr_id = str(record.get("MFR ID") or "").strip()
        self.color = _clean_color(record.get("Color"))

    # ------------------------------------------------------------------ open
    async def open_offer_box(self, page, idx: int) -> bool:
        card = page.locator(f'product-viewer-entrypoint[data-cp-idx="{idx}"]')
        clickable = card.locator('[jsaction]').first
        try:
            await clickable.click(timeout=10000)
        except Exception:
            try:
                await card.first.click(timeout=10000)
            except Exception as exc:
                self.log("[box] card click failed: %s", exc)
                return False

        for selector in (f'{OFFER_LIST_SEL} {OFFER_CTX_SEL}', OFFER_CTX_SEL, COLOR_ROOT_SEL):
            try:
                await page.wait_for_selector(selector, state="attached", timeout=8000)
                await page.wait_for_timeout(500)
            except Exception:
                continue
        await page.wait_for_timeout(1000)
        return True

    # ------------------------------------------------------------------ colour
    async def ensure_color(self, page, timeout=10000, threshold=COLOR_MATCH_THRESHOLD) -> bool:
        if not self.color:
            return True
        if await self._variant_buttons(page):
            return await self._ensure_color_variant(page, timeout, threshold)
        return await self._ensure_color_legacy(page, timeout, threshold)

    async def _variant_buttons(self, page):
        loc = page.locator(VARIANT_BTN_XPATH)
        out = []
        try:
            n = await loc.count()
        except Exception:
            return out
        for i in range(n):
            btn = loc.nth(i)
            try:
                if not await btn.is_visible():
                    continue
                label = (await btn.locator(VARIANT_LABEL_SEL).first.inner_text()).strip()
            except Exception:
                continue
            if label:
                out.append((label, btn))
        return out

    async def _selected_variant_label(self, page) -> str:
        loc = page.locator(VARIANT_SELECTED_XPATH)
        try:
            for i in range(await loc.count()):
                b = loc.nth(i)
                if await b.is_visible():
                    return (await b.locator(VARIANT_LABEL_SEL).first.inner_text()).strip()
        except Exception:
            pass
        return ""

    async def _ensure_color_variant(self, page, timeout: int, threshold: int) -> bool:
        current = await self._selected_variant_label(page)
        if current and fuzz.ratio(current.lower(), self.color.lower()) >= threshold:
            self.log("[color] variant already selected: %s", current)
            return True
        scored = []
        for label, btn in await self._variant_buttons(page):
            ratio = fuzz.ratio(label.lower(), self.color.lower())
            if ratio >= threshold:
                scored.append((ratio, label, btn))
        if not scored:
            self.log("[color] no variant pill matched >= %s for '%s'", threshold, self.color)
            return False
        scored.sort(key=lambda c: c[0], reverse=True)
        _, best_label, best_btn = scored[0]
        try:
            await best_btn.scroll_into_view_if_needed()
            await best_btn.click(timeout=timeout)
        except Exception:
            try:
                await best_btn.click(force=True, timeout=timeout)
            except Exception as exc:
                self.log("[color] variant click failed: %s", exc)
                return False
        try:
            await page.wait_for_function(
                """(label) => {
                    const sel = [...document.querySelectorAll(
                        'div[role="listitem"] div[role="button"][data-pvf][selected="true"]'
                    )].filter(e => !e.closest('g-dialog') && e.offsetParent !== null);
                    return sel.some(e =>
                        (e.querySelector('span.cHaqb')?.textContent || '').trim().toLowerCase()
                        === label.toLowerCase());
                }""", arg=best_label, timeout=timeout)
        except Exception:
            self.log("[color] variant '%s' did not become selected", best_label)
            return False
        await page.wait_for_timeout(1500)
        return True

    async def _ensure_color_legacy(self, page, timeout: int, threshold: int) -> bool:
        try:
            await page.wait_for_selector(COLOR_ROOT_SEL, timeout=timeout)
        except Exception:
            self.log("[color] no color box (target=%s)", self.color)
            return False
        current = None
        try:
            sel = page.locator(COLOR_SELECTED_SEL).first
            if await sel.count() > 0:
                current = (await sel.get_attribute("data-label")) or None
        except Exception:
            pass
        if current and fuzz.ratio(current.lower().strip(), self.color.lower()) >= threshold:
            self.log("[color] legacy already selected: %s", current)
            return True
        swatches = page.locator(COLOR_SWATCH_SEL)
        try:
            await swatches.first.wait_for(state="attached", timeout=timeout)
        except Exception:
            self.log("[color] no labelled swatches for '%s'", self.color)
            return False
        candidates = []
        for i in range(await swatches.count()):
            sw = swatches.nth(i)
            try:
                label = ((await sw.get_attribute("data-label")) or "").strip()
            except Exception:
                continue
            if not label:
                continue
            candidates.append((fuzz.ratio(label.lower(), self.color.lower()), label, sw))
        candidates = [c for c in candidates if c[0] >= threshold]
        if not candidates:
            self.log("[color] no swatch fuzzy-matched >= %s for '%s'", threshold, self.color)
            return False
        candidates.sort(key=lambda c: c[0], reverse=True)
        _, best_label, best_swatch = candidates[0]
        try:
            await best_swatch.scroll_into_view_if_needed()
            await best_swatch.click()
        except Exception:
            try:
                await best_swatch.click(force=True)
            except Exception as exc:
                self.log("[color] swatch click failed: %s", exc)
                return False
        try:
            await page.wait_for_function(
                """(sel) => {
                    const el = document.querySelector(sel);
                    return !!el && (el.getAttribute('data-label') || '').trim().length > 0;
                }""", arg=COLOR_SELECTED_SEL, timeout=timeout)
            sel_label = ((await page.locator(COLOR_SELECTED_SEL).first
                          .get_attribute("data-label")) or "").strip()
            return sel_label.lower() == best_label.lower()
        except Exception:
            return False

    # ------------------------------------------------------------------ more stores
    async def click_more_sites(self, page) -> None:
        last_count = -1
        for _ in range(MAX_MORE_STORES_CLICKS):
            clicked = False
            for label in ("More stores", "More sites"):
                btn = page.get_by_text(label, exact=True)
                try:
                    if await btn.count() > 0 and await btn.first.is_visible():
                        await btn.first.click()
                        await page.wait_for_timeout(500)
                        clicked = True
                except Exception:
                    continue
            try:
                await page.wait_for_function(
                    """(prev) => document.querySelectorAll(
                        'div[data-report-feedback-about-context]'
                    ).length > prev""",
                    arg=last_count if last_count >= 0 else 0,
                    timeout=8000 if clicked else 2000)
            except Exception:
                pass
            current_count = await page.locator(OFFER_CTX_SEL).count()
            if current_count == last_count and not clicked:
                await page.wait_for_timeout(1500)
                current_count = await page.locator(OFFER_CTX_SEL).count()
                if current_count == last_count:
                    break
            last_count = current_count
        await page.wait_for_timeout(1000)

    # ------------------------------------------------------------------ open + extract
    async def open_and_extract(self, page, card_idx: int) -> list[dict]:
        """open box -> ensure_color -> click_more_sites -> raw offers (Lumens included)."""
        if not await self.open_offer_box(page, card_idx):
            return []
        try:
            await self.ensure_color(page)
        except Exception as exc:
            self.log("[box] color selection failed: %s: %s", type(exc).__name__, exc)
        try:
            await self.click_more_sites(page)
        except Exception as exc:
            self.log("[box] more-stores click failed: %s: %s", type(exc).__name__, exc)
        try:
            return await page.evaluate(EXTRACT_OFFERS_JS)
        except Exception as exc:
            self.log("[box] offer extraction failed: %s: %s", type(exc).__name__, exc)
            return []

    # ------------------------------------------------------------------ Lumens check
    async def verify_lumens(self, raw_offers: list[dict]) -> bool:
        """Open each Lumens offer in a new tab; True if the MFR ID is on that page."""
        lumens = [o for o in raw_offers
                  if (o.get("context") or "").strip().lower() == "lumens"]
        if not lumens:
            self.log("[verify] no Lumens offer in this box")
            return False

        tried: set[str] = set()
        for o in lumens:
            href = _unwrap_google(o.get("href") or "")
            if not href or href in tried:
                continue
            tried.add(href)

            tab = None
            try:
                tab = await self.pipeline.context.new_page()
                try:
                    await tab.goto(href, wait_until="domcontentloaded",
                                   timeout=PAGE_OPEN_TIMEOUT_MS)
                except PlaywrightTimeoutError:
                    self.log("[verify] Lumens page timed out; checking partial page")
                await tab.wait_for_timeout(LUMENS_VERIFY_SETTLE_MS)

                await self.pipeline._clear_challenges(tab, "lumens", settle=False)

                html = await tab.content()
                if (self.mfr_id and self.mfr_id in html) \
                        or _contains(html, self.mfr_id) or _contains(tab.url, self.mfr_id):
                    self.log("[verify] MFR %s found on Lumens page %s", self.mfr_id, tab.url[:100])
                    return True
                self.log("[verify] MFR %s NOT on Lumens page %s", self.mfr_id, tab.url[:100])
            except Exception as exc:
                self.log("[verify] Lumens page failed: %s: %s", type(exc).__name__, exc)
            finally:
                if tab is not None:
                    try:
                        await tab.close()
                    except Exception:
                        pass
        return False


# --------------------------------------------------------------------------- pipeline
class CompetitorPipeline:
    def __init__(
        self,
        *,
        context,
        pages: list,
        sellers: list[str],
        checkpoint_path: Path,
        report_path: Path,
        log: Callable[..., None],
        overwrite_links: Callable[[str, list], None],
        captcha_api_key: Optional[str] = None,
        screenshot_dir: Optional[Path] = None,
    ):
        self.context = context
        self.pages = list(pages)
        self.seller_sites = sellers
        self.checkpoint_path = Path(checkpoint_path)
        self.report_path = Path(report_path)
        self.log = log
        self.overwrite_links = overwrite_links
        self.screenshot_dir = Path(screenshot_dir) if screenshot_dir else SCREENSHOT_DIR

        self.captcha_api_key = captcha_api_key or os.environ.get("APIKEY_2CAPTCHA")
        self._captcha_lock: Optional[asyncio.Lock] = None
        self._captcha_cooldown_until: float = 0.0
        self._captcha_solves: int = 0
        self._captcha_solves_this_product: int = 0  # shared by all workers, reset when a job starts

        self.queue: Optional[asyncio.Queue] = None
        self.done: dict = {}
        self.pending: set = set()
        self.pending_lock: Optional[asyncio.Lock] = None
        self.checkpoint_lock: Optional[asyncio.Lock] = None
        self.sellers: dict[str, str] = {}
        self._seller_keys: dict[str, str] = {}
        self._blocked_hosts: dict[str, int] = {}

        self._workers: list[asyncio.Task] = []
        self._initialized = False

    # ------------------------------------------------------------------ setup
    def _load_checkpoint(self) -> dict:
        done: dict = {}
        if self.checkpoint_path.exists():
            with open(self.checkpoint_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if obj.get("matching_version") != MATCHING_VERSION:
                            continue
                        done[obj["key"]] = obj["rows"]
                    except (ValueError, KeyError):
                        continue
        return done

    def initialize(self) -> None:
        self.done = self._load_checkpoint()
        self.pending = set(self.done)
        self.pending_lock = asyncio.Lock()
        self.checkpoint_lock = asyncio.Lock()
        self._captcha_lock = asyncio.Lock()
        self.queue = asyncio.Queue(maxsize=COMPETITOR_WORKERS * 2)
        self._blocked_hosts.clear()

        self.sellers = {}
        for seller_url in self.seller_sites:
            if not isinstance(seller_url, str) or not seller_url.strip():
                continue
            seller_url = seller_url.strip()
            host = _host(seller_url)
            if host:
                self.sellers[host] = seller_url

        self._seller_keys = {h: _clean_site_text(h) for h in self.sellers}

        self._initialized = True
        self.log(
            "[competitors] ready: %s seller domains, %s checkpointed products, captcha=%s, verify_lumens=%s",
            len(self.sellers), len(self.done),
            "on" if self.captcha_api_key else "off", VERIFY_LUMENS,
        )

    def start_workers(self) -> None:
        self._require_ready()
        for worker_id, page in enumerate(self.pages, start=1):
            self._workers.append(asyncio.create_task(self._worker(worker_id, page)))

    def _require_ready(self) -> None:
        if not self._initialized:
            raise RuntimeError("CompetitorPipeline.initialize() was not called")

    @staticmethod
    def _priced(rows: list) -> int:
        return sum(1 for r in rows if r.get("Seller Page Price") not in ("", None))

    # ------------------------------------------------------------------ CAPTCHA
    async def _handle_captcha(self, page, reason: str = "") -> bool:
        if not self.captcha_api_key:
            self.log("[captcha] disabled (no API key); reason=%s", reason)
            return False
        if self._captcha_solves_this_product >= CAPTCHA_MAX_SOLVES_PER_PRODUCT:
            self.log("[captcha] per-product cap reached (%s); skipping",
                     CAPTCHA_MAX_SOLVES_PER_PRODUCT)
            return False

        async with self._captcha_lock:  # only one solve at a time
            now = asyncio.get_event_loop().time()
            if now < self._captcha_cooldown_until:
                await asyncio.sleep(self._captcha_cooldown_until - now)

            self._captcha_solves += 1
            self._captcha_solves_this_product += 1
            self.log("[captcha] solving #%s (product #%s) on %s [%s]",
                     self._captcha_solves, self._captcha_solves_this_product,
                     page.url[:120], reason)
            token = await solve_captcha_playwright(
                page,
                api_key=self.captcha_api_key,
                log=lambda m, *a: self.log(m, *a),
            )
            self._captcha_cooldown_until = (
                asyncio.get_event_loop().time() + CAPTCHA_COOLDOWN_SECONDS)
            return token is not None

    # ------------------------------------------------------------------ google interstitial
    async def _is_google_continue_page(self, page) -> bool:
        try:
            text = (await page.evaluate(
                "() => (document.body && document.body.innerText || '').slice(0, 5000)"
            )).lower()
        except Exception:
            return False
        return any(m in text for m in GOOGLE_CONTINUE_MARKERS)

    async def _wait_out_google_interstitial(self, page, max_wait_ms: int = 20000) -> bool:
        if not await self._is_google_continue_page(page):
            return True
        self.log("[google] interstitial detected, waiting (no refresh): %s", page.url[:100])
        start = asyncio.get_event_loop().time() * 1000
        while (asyncio.get_event_loop().time() * 1000) - start < max_wait_ms:
            await page.wait_for_timeout(2000)
            try:
                if not await self._is_google_continue_page(page):
                    self.log("[google] interstitial cleared")
                    return True
            except Exception:
                return True
        self.log("[google] interstitial did not clear in %sms", max_wait_ms)
        return False

    # ------------------------------------------------------------------ challenges (seller sites)
    async def _has_cloudflare_challenge(self, page) -> bool:
        try:
            text = ((await page.title() or "") + " " + await page.evaluate(
                "() => (document.body && document.body.innerText || '').slice(0, 3000)"
            )).lower()
        except Exception:
            return False
        return any(m in text for m in CF_MARKERS)

    async def _challenge_kind(self, page) -> Optional[str]:
        """'continue' | 'cloudflare' | 'captcha' | None"""
        if await self._is_google_continue_page(page):
            return "continue"
        if await self._has_cloudflare_challenge(page):
            return "cloudflare"
        try:
            if await is_captcha_page(page):
                return "captcha"
        except Exception:
            pass
        return None

    async def _click_cloudflare_checkbox(self, page) -> bool:
        """Click 'Verify you are human'. Returns True if a click was made."""
        iframe = page.locator(CF_IFRAME_SEL).first
        try:
            await iframe.wait_for(state="attached", timeout=8000)
        except Exception:
            self.log("[cloudflare] no challenge iframe found")
            return False
        await page.wait_for_timeout(1500)  # let the widget finish rendering

        # 1) real checkbox inside the iframe (works when it is reachable)
        try:
            frame = page.frame_locator(CF_IFRAME_SEL).first
            await frame.locator('input[type="checkbox"]').first.click(timeout=3000)
            self.log("[cloudflare] clicked checkbox inside iframe")
            return True
        except Exception:
            pass

        # 2) mouse click on the checkbox area (left side of the widget)
        try:
            await iframe.scroll_into_view_if_needed(timeout=3000)
            box = await iframe.bounding_box()
            if not box or box["width"] < 20 or box["height"] < 20:
                self.log("[cloudflare] iframe has no usable size")
                return False
            x = box["x"] + min(30.0, box["width"] * 0.15)
            y = box["y"] + box["height"] / 2
            await page.mouse.move(max(1.0, x - random.uniform(40, 120)),
                                  max(1.0, y - random.uniform(20, 60)), steps=8)
            await page.mouse.move(x + random.uniform(-3, 3), y + random.uniform(-3, 3), steps=12)
            await page.wait_for_timeout(random.randint(150, 400))
            await page.mouse.click(x, y)
            self.log("[cloudflare] clicked checkbox by coordinates (%.0f, %.0f)", x, y)
            return True
        except Exception as exc:
            self.log("[cloudflare] coordinate click failed: %s", exc)
            return False

    async def _wait_and_click_continue(self, page, max_wait_ms: int = CONTINUE_WAIT_MS) -> bool:
        """'Don't refresh' pages: wait (no reload) for the Continue button, then click it."""
        self.log("[continue] waiting for Continue button (no refresh): %s", page.url[:100])
        loop = asyncio.get_event_loop()
        deadline = loop.time() + max_wait_ms / 1000
        while loop.time() < deadline:
            candidates = [
                page.get_by_role("button", name=CONTINUE_BTN_RE).first,
                page.get_by_role("link", name=CONTINUE_BTN_RE).first,
                page.locator('input[type="submit"][value*="continue" i], '
                             'input[type="button"][value*="continue" i]').first,
            ]
            for btn in candidates:
                try:
                    if (await btn.count() > 0 and await btn.is_visible()
                            and await btn.is_enabled()):
                        await btn.click(timeout=5000)
                        self.log("[continue] clicked Continue")
                        try:
                            await page.wait_for_load_state("domcontentloaded", timeout=10000)
                        except Exception:
                            pass
                        await page.wait_for_timeout(1500)
                        return True
                except Exception:
                    continue
            if not await self._is_google_continue_page(page):
                return False  # page moved on by itself
            await page.wait_for_timeout(1000)
        self.log("[continue] no Continue button after %sms", max_wait_ms)
        return False

    async def _wait_challenge_gone(self, page, timeout_ms: int = CHALLENGE_CLEAR_WAIT_MS) -> bool:
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout_ms / 1000
        while loop.time() < deadline:
            await page.wait_for_timeout(1000)
            try:
                if await self._challenge_kind(page) is None:
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except Exception:
                        pass
                    await page.wait_for_timeout(1500)
                    return True
            except Exception:
                continue  # mid-navigation
        return False

    async def _clear_challenges(self, page, host: str, settle: bool = True,
                                max_rounds: int = 3) -> bool:
        """Cloudflare checkbox -> (if that fails) 2Captcha API; 'don't refresh' ->
        wait for Continue and click it. True when the page is free of challenges."""
        if settle:
            await page.wait_for_timeout(SELLER_INITIAL_SETTLE_MS)
        for rnd in range(max_rounds):
            kind = await self._challenge_kind(page)
            if kind is None:
                return True
            self.log("[challenge] %s on %s (round %s)", kind, page.url[:100], rnd + 1)

            if kind == "continue":
                await self._wait_and_click_continue(page)
                continue

            if kind == "cloudflare":
                if await self._click_cloudflare_checkbox(page) \
                        and await self._wait_challenge_gone(page):
                    continue  # re-check from the top
                self.log("[challenge] checkbox click did not clear it; trying CAPTCHA API")

            if not await self._handle_captcha(page, reason=f"{kind}:{host}"):
                return False
            await page.wait_for_timeout(3000)
            await self._wait_challenge_gone(page)
        return await self._challenge_kind(page) is None

    # ------------------------------------------------------------------ screenshots
    async def _screenshot(self, page, kind: str, host: str, mfr: str) -> str:
        try:
            folder = self.screenshot_dir / kind
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{_slug(host)}_{_slug(mfr)}_{int(time.time())}.png"
            await page.screenshot(path=str(path), timeout=10000)
            return str(path)
        except Exception as exc:
            self.log("[screenshot] failed (%s): %s", kind, exc)
            return ""

    # ------------------------------------------------------------------ scheduling
    async def schedule(self, record, product, link_products, brand_name, write_lock) -> None:
        self._require_ready()
        product_url = record.get("Lumnes Product Url")
        if not product_url:
            return

        async with self.pending_lock:
            if product_url in self.done:
                async with write_lock:
                    product["Competitor Status"] = "Completed"
                    product["Competitor Result Count"] = self._priced(self.done[product_url])
                    self.overwrite_links(brand_name, link_products)
                return
            if product_url in self.pending:
                return
            self.pending.add(product_url)
            async with write_lock:
                product["Competitor Status"] = "In Progress"
                self.overwrite_links(brand_name, link_products)

        try:
            await self.queue.put((record, product, link_products, brand_name, write_lock))
        except BaseException:
            async with self.pending_lock:
                self.pending.discard(product_url)
            raise

    # ------------------------------------------------------------------ worker
    async def _worker(self, worker_id, page) -> None:
        while True:
            job = await self.queue.get()
            try:
                if job is None:
                    return
                record, product, link_products, brand_name, write_lock = job
                product_url = record["Lumnes Product Url"]
                self._captcha_solves_this_product = 0
                try:
                    self.log("[competitor-%s] Searching %s", worker_id, product_url)
                    rows = await self._process(page, record)
                    async with self.checkpoint_lock:
                        with open(self.checkpoint_path, "a", encoding="utf-8") as f:
                            f.write(json.dumps({
                                "key": product_url,
                                "rows": rows,
                                "matching_version": MATCHING_VERSION,
                            }, default=str) + "\n")
                        self.done[product_url] = rows
                    async with write_lock:
                        product["Competitor Status"] = "Completed"
                        product["Competitor Result Count"] = self._priced(rows)
                        self.overwrite_links(brand_name, link_products)
                    await self._safe_blank(page)
                except Exception as exc:
                    self.log("[competitor-%s] Failed %s: %s: %s",
                             worker_id, product_url, type(exc).__name__, exc)
                    async with write_lock:
                        product["Competitor Status"] = f"Failed: {type(exc).__name__}: {exc}"[:240]
                        self.overwrite_links(brand_name, link_products)
                        if str(product.get("Status", "")).startswith("Completed"):
                            product["Status"] = "Completed"
                    await self._safe_blank(page)
            finally:
                if job is not None:
                    async with self.pending_lock:
                        self.pending.discard(job[0].get("Lumnes Product Url"))
                self.queue.task_done()

    @staticmethod
    async def _safe_blank(page) -> None:
        try:
            await page.goto("about:blank", wait_until="commit")
        except Exception:
            pass

    # ------------------------------------------------------------------ per-product
    @staticmethod
    def _row(base: dict, **kw) -> dict:
        row = {c: "" for c in REPORT_COLUMNS}
        row.update(base)
        row.update(kw)
        return row

    def _build_queries(self, record) -> list[str]:
        name = str(record.get("Lumnes Product Name") or "").strip()
        mfr = str(record.get("MFR ID") or "").strip()
        brand = str(record.get("Brand Name") or "").strip()
        color = _clean_color(record.get("Color"))
        queries = [
            f"{name} {mfr}".strip(),
            f"{name} {brand} {mfr}".strip(),
            f"{name} {brand} {mfr} {color}".strip(),
        ]
        out, seen = [], set()
        for q in queries:
            if q and q not in seen:
                seen.add(q)
                out.append(q)
        return out

    async def _process(self, page, record) -> list[dict]:
        name = str(record.get("Lumnes Product Name") or "").strip()
        mfr = str(record.get("MFR ID") or "").strip()
        lumens_price = _to_float(record.get("Lumens Product Price")
                                 or record.get("Lumnes Product Price"))
        size = _clean_size(record.get("Size"))
        color = _clean_color(record.get("Color"))
        self.log("[competitors] product=%r mfr=%r brand=%r color=%r size=%r",
                 name, mfr, record.get("Brand Name"), color, size)

        lumens_img = await self._fetch_image(record.get("Lumnes Product Image Url"))

        base = {
            "Lumens Product Name": name,
            "MFR ID": mfr,
            "Lumens URL": record.get("Lumnes Product Url") or "",
            "Lumens Price": lumens_price if lumens_price is not None else "",
        }

        last_status_row: Optional[dict] = None

        for query in self._build_queries(record):
            search_url = GOOGLE_SHOPPING_URL.format(query=quote_plus(query))

            base["Search Query"] = query

            cards,curr_url = await self._search(page, search_url)

            base["Search URL"] = curr_url

            if not cards:
                continue

            result = await self._product_looping(page, search_url, cards, record, lumens_img)

            if result["status"] == "no_match":
                last_status_row = self._row(base, Status="No matching product on Google Shopping")
                continue

            method_txt = result["method"]
            title_txt = result["title"]

            if result["status"] == "no_offers":
                last_status_row = self._row(base, **{
                    "Match Method": method_txt,
                    "Matched Google Title": title_txt,
                    "Status": "Matched on Google, but no offers extracted",
                })
                continue

            if result["status"] == "unverified":
                last_status_row = self._row(base, **{
                    "Match Method": method_txt,
                    "Matched Google Title": title_txt,
                    "Status": "Matched on Google, but MFR ID not confirmed on the Lumens offer page",
                })
                continue

            if result["status"] == "no_seller":
                last_status_row = self._row(base, **{
                    "Match Method": method_txt,
                    "Matched Google Title": title_txt,
                    "Other Domains Offered": ", ".join(sorted(result["other_domains"])),
                    "Status": "Matched on Google, but no offer domain is in the sellers sheet",
                })
                continue

            # status == "ok"
            rows = []
            other = ", ".join(sorted(result["other_domains"]))
            for url, o, host in result["seller_offers"]:
                rows.append(await self._scrape_offer(
                    base, url, o, host, mfr, lumens_price, other))
            return rows

        if last_status_row is not None:
            return [last_status_row]
        return [self._row(base, Status="No matching product on Google Shopping")]

    # ------------------------------------------------------------------ product_looping
    async def _product_looping(self, page, search_url: str, cards: list[dict],
                               record, lumens_img) -> dict:
        """Walk the matched cards in order; stop at the first one that yields seller offers."""
        candidates = await self._find_matches(page, cards, record, lumens_img)
        if not candidates:
            return {"status": "no_match"}

        box = PriceComparisonBox(record, self)
        any_offers = False
        any_verified = False
        other_domains: set[str] = set()
        last = candidates[0]

        for i, m in enumerate(candidates):
            last = m
            # fresh results page between cards so the offer box starts clean
            if i > 0:
                fresh_cards, _ = await self._search(page, search_url)
                fresh = next((c for c in fresh_cards if c["pid"] == m["pid"]), None)
                if not fresh:
                    continue
                m = {**m, "idx": fresh["idx"]}

            raw_offers = await box.open_and_extract(page, m["idx"])
            if not raw_offers:
                continue

            if VERIFY_LUMENS:
                if not await box.verify_lumens(raw_offers):
                    self.log("[competitors] card not verified via Lumens page: %s", m["title"][:70])
                    continue
            any_verified = True

            offers = self._normalise_offers(raw_offers, m)
            if not offers:
                continue
            any_offers = True

            seller_offers, od = await self._classify_offers(offers)
            other_domains |= od
            if seller_offers:
                return {
                    "status": "ok", "seller_offers": seller_offers,
                    "other_domains": other_domains,
                    "method": m["method"], "title": m["title"][:300],
                }

        method_txt = ", ".join(sorted({c["method"] for c in candidates}))
        title_txt = " | ".join(c["title"] for c in candidates)[:300]
        if VERIFY_LUMENS and not any_verified:
            status = "unverified"
        elif not any_offers:
            status = "no_offers"
        else:
            status = "no_seller"
        return {"status": status, "other_domains": other_domains,
                "method": method_txt, "title": title_txt, "last": last}

    # ------------------------------------------------------------------ seller matching
    def _match_seller(self, host: str) -> Optional[str]:
        for s in self.sellers:
            if host == s or host.endswith("." + s):
                return s
        return None

    def _match_seller_by_name(self, context: str) -> Optional[str]:
        """Match an offer label ('Lighting Direct', 'foo.com') to the sellers sheet."""
        label = _clean_site_text(context)
        if not label:
            return None

        # pass 1: exact / containment
        for host, key in self._seller_keys.items():
            if label.endswith(".com"):
                if label == key or key.endswith(label):
                    return host
                continue
            base = key[:-4] if key.endswith(".com") else key
            if len(base) >= 4 and base in label:
                return host
            if len(label) >= 6 and label in base:
                return host

        # pass 2: fuzzy (>= SELLER_FUZZY_THRESHOLD), best score wins
        lab = label[:-4] if label.endswith(".com") else label
        best_host, best_ratio = None, 0.0
        for host, key in self._seller_keys.items():
            base = key[:-4] if key.endswith(".com") else key
            ratio = fuzz.ratio(lab, base)
            if ratio >= SELLER_FUZZY_THRESHOLD and ratio > best_ratio:
                best_host, best_ratio = host, ratio
        return best_host

    async def _resolve_redirect_host(self, url: str) -> str:
        try:
            resp = await self.context.request.get(
                url, headers={"User-Agent": USER_AGENT}, max_redirects=10, timeout=15000)
            h = _host(resp.url)
            return "" if _is_google_host(h) else h
        except Exception:
            return ""

    def _normalise_offers(self, raw_offers: list[dict], primary: dict) -> dict:
        """Raw offer dicts -> {url: offer}. Lumens' own offer is skipped."""
        out: dict[str, dict] = {}
        for o in raw_offers:
            ctx = (o.get("context") or "").strip()
            if ctx.lower() == "lumens":
                continue
            raw_href = o.get("href") or o.get("url") or ""
            if not raw_href:
                continue
            url = _clean_url(_unwrap_google(raw_href))
            host = _host(url)

            if _is_google_host(host) or _is_google_host(_host(raw_href)):
                seller_host = self._match_seller_by_name(ctx)
                entry = {
                    "seller": o.get("seller") or ctx,
                    "url": raw_href,
                    "google_price": o.get("google_price", ""),
                    "title": primary["title"],
                    "method": primary["method"],
                    "ctx_seller": seller_host,
                    "is_redirect": True,
                }
                if not seller_host:
                    entry["unknown_context"] = ctx
                out.setdefault(raw_href, entry)
                continue

            if not host:
                continue
            name_host = None if self._match_seller(host) else self._match_seller_by_name(ctx)
            out.setdefault(url, {
                "seller": o.get("seller") or ctx,
                "url": url,
                "google_price": o.get("google_price", ""),
                "title": primary["title"],
                "method": primary["method"],
                "ctx_seller": name_host,
                "is_redirect": False,
            })
        return out

    async def _classify_offers(self, offers: dict):
        seller_offers, other_domains = [], set()
        for url, o in offers.items():
            if o.get("is_redirect") and not o.get("ctx_seller"):
                label = (o.get("unknown_context") or o.get("seller") or "").strip()
                resolved = await self._resolve_redirect_host(url)
                if resolved and self._match_seller(resolved):
                    seller_offers.append((url, o, resolved))
                    continue
                self.log("[competitors] dropped redirect offer: label=%r resolved=%r",
                         label, resolved)
                if label:
                    other_domains.add(label)
                continue

            host = o.get("ctx_seller") or _host(url)
            if self._match_seller(host):
                seller_offers.append((url, o, host))
            else:
                self.log("[competitors] offer host not in sellers sheet: %s", host)
                other_domains.add(host)
        return seller_offers, other_domains

    # ------------------------------------------------------------------ google results

    async def _search(self, page, url: str) -> tuple[list[dict], str]:
        await asyncio.sleep(random.uniform(1.5, 3.5))          # gentler pacing

        await page.goto(url, wait_until="networkidle", timeout=45000)

        await self._wait_out_google_interstitial(page)

        if await is_captcha_page(page):
            if not await self._handle_captcha(page, reason="google-search"):
                raise RuntimeError("Google CAPTCHA could not be solved")
            await page.wait_for_timeout(3000)
            await self._wait_out_google_interstitial(page)
            if await is_captcha_page(page):
                raise RuntimeError("Google still shows CAPTCHA after solve")

        # Force Shopping view deterministically via the udm=28 param we kept;
        # only click the tab as a fallback.

        try:
            await page.get_by_role("link", name="Shopping", exact=True).click(timeout=5000)

            await page.wait_for_selector(
                "div[data-sokoban-container], product-viewer-entrypoint",
                timeout=15000,
            )
        except Exception:
            try:
                await page.get_by_role("link", name="Shopping", exact=True).click(timeout=5000)
                await page.wait_for_selector(
                    "div[data-sokoban-container], product-viewer-entrypoint",
                    timeout=15000,
                )
            except Exception:
                print("Shopping not clicked; relying on udm=28 param in URL")
                return [], page.url
        # try:
        #     await page.wait_for_selector(
        #         "div[data-sokoban-container], product-viewer-entrypoint",
        #         timeout=15000,
        #     )
        # except Exception:
        #     try:
        #         await page.get_by_role("link", name="Shopping", exact=True).click(timeout=5000)
        #         await page.wait_for_selector(
        #             "div[data-sokoban-container], product-viewer-entrypoint",
        #             timeout=15000,
        #         )
        #     except Exception:
        #         return [], page.url

        # Scroll until card count stabilises (not fixed timeouts)
        last = -1

        for _ in range(12):
            await page.evaluate("window.scrollBy(0, window.innerHeight)")
            await page.wait_for_timeout(600)
            n = await page.evaluate("document.querySelectorAll('div[data-sokoban-container]').length")
            if n == last and n > 0:
                break
            last = n

        await page.wait_for_timeout(800)

        cards = await page.evaluate(EXTRACT_CARDS_JS)

        # Deduplicate + stable sort so A→B→A becomes A→A→A
        seen, stable = set(), []
        for c in cards:
            key = c.get("product_id") or c.get("link") or c.get("title")
            if key and key not in seen:
                seen.add(key)
                stable.append(c)

        return stable, page.url

    # async def _search(self, page, url: str) -> list[dict]:

    #     await asyncio.sleep(random.uniform(0.5, 2.0))
    #     await page.goto(url, wait_until="domcontentloaded", timeout=45000)

    #     await self._wait_out_google_interstitial(page)

    #     if await is_captcha_page(page):
    #         if not await self._handle_captcha(page, reason="google-search"):
    #             raise RuntimeError("Google CAPTCHA could not be solved")
    #         await page.wait_for_timeout(3000)
    #         await self._wait_out_google_interstitial(page)
    #         if await is_captcha_page(page):
    #             raise RuntimeError("Google still shows CAPTCHA after solve")
    #     try:
    #         await page.wait_for_selector("//span[contains(text(),'Shopping')]//ancestor::a[@data-hveid and @tabindex]", timeout=5000).click()
    #     except Exception:
    #         pass
    #     try:
    #         await page.wait_for_selector("product-viewer-entrypoint", timeout=20000)
    #     except Exception:
    #         return []

    #     await scroll_to_bottom(page, smooth=True)
    #     await page.wait_for_timeout(1500)
    #     await scroll_to_bottom(page, smooth=False)
    #     await page.wait_for_timeout(1000)
    #     return await page.evaluate(EXTRACT_CARDS_JS) , page.current_url

    # ------------------------------------------------------------------ card matching
    async def _find_matches(self, page, cards: list[dict], record, lumens_img) -> list[dict]:
        """First 10 cards, in page order. Match = MFR ID in title, else image IDENTICAL/SIMILAR."""
        mfr = str(record.get("MFR ID") or "").strip()
        name = str(record.get("Lumnes Product Name") or "").strip()

        products_to_check = cards[:MAX_PRODUCTS_TO_CHECK]
        self.log("[competitors] checking first %s of %s Google Shopping cards",
                 len(products_to_check), len(cards))

        matches = []    
        
        for c in products_to_check:
            text = c.get("text") or ""
            # title = (c.get("title") or "").strip()
            
            # if not title:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            title = lines[0] if lines else ""
            check_lumen = any("lumens" in ln.lower() for ln in lines)
            if check_lumen:
                image_match = bool(await self._image_hit(c, lumens_img))
                if image_match:
                    matches.append({
                                    **c,
                                    "title": title or c.get("title", ""),
                                    "method": "mfr_id" if has_mfr else "image",
                                })
                    continue
                # title = max(
                #     lines,
                #     key=lambda ln: fuzz.token_sort_ratio(name.casefold(), ln.casefold()),
                #     default="",
                # )

            has_mfr = bool(mfr) and (mfr in title or _contains(title, mfr))
            
            image_match = False

            if not has_mfr and lumens_img:
                image_match = bool(await self._image_hit(c, lumens_img))

            if not has_mfr and not image_match:
                self.log("[competitors] no MFR-title or image match for card: %s", title[:80])
                continue

            matches.append({
                **c,
                "title": title or c.get("title", ""),
                "method": "mfr_id" if has_mfr else "image",
            })

        self.log("[competitors] %s matching card(s): %s", len(matches),
                 " | ".join(f'{m["title"][:45]} [{m["method"]}]' for m in matches[:5]))
        
        return matches

    async def _image_hit(self, card: dict, lumens_img: bytes) -> Optional[dict]:
        candidates = []
        if card.get("deferred_img"):
            candidates.append(card["deferred_img"])
        candidates += [u for u in card["imgs"][:3] if u and u not in candidates]
        for src in candidates:
            raw = await self._fetch_image(src)
            if not raw:
                continue
            try:
                def compare_images():
                    wanted = image_compare.load_image(lumens_img)
                    found = image_compare.load_image(raw)
                    result, _ = image_compare.compare_pil(wanted, found)
                    return result

                res = await asyncio.to_thread(compare_images)
            except Exception:
                continue
            verdict = res.get("verdict", "")
            if "IDENTICAL" in verdict or "SIMILAR" in verdict:
                return res
        return None

    async def _fetch_image(self, src) -> Optional[bytes]:
        if not src:
            return None
        if str(src).startswith("data:image"):
            try:
                b64 = src.split(",", 1)[1]
                return base64.b64decode(b64 + "=" * (-len(b64) % 4))
            except Exception:
                return None
        try:
            resp = await self.context.request.get(
                src, headers={"User-Agent": USER_AGENT}, timeout=30000)
            if resp.ok:
                return await resp.body()
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------ seller pages
    async def _wait_for_seller_page(self, page, settle: bool = True) -> bool:
        if settle:
            await page.wait_for_timeout(SELLER_INITIAL_SETTLE_MS)

        async def has_block_marker() -> bool:
            try:
                if await is_captcha_page(page):
                    return True
                text = ((await page.title()) + " " + await page.evaluate(
                    "() => (document.body && document.body.innerText || '').slice(0, 3000)"
                )).lower()
            except Exception:
                return False
            return any(marker in text for marker in BLOCK_MARKERS)

        if not await has_block_marker():
            return True

        self.log("[seller] transient block/interstitial detected; waiting up to %ss: %s",
                 SELLER_BLOCK_WAIT_MS // 1000, page.url[:100])
        deadline = asyncio.get_event_loop().time() + SELLER_BLOCK_WAIT_MS / 1000
        while asyncio.get_event_loop().time() < deadline:
            await page.wait_for_timeout(3000)
            if not await has_block_marker():
                self.log("[seller] interstitial cleared; continuing extraction")
                await page.wait_for_timeout(2000)
                return True

        self.log("[seller] interstitial still present after wait; trying available page data")
        return False

    async def _scrape_offer(self, base, url, offer, host, mfr, lumens_price, other_domains) -> dict:
        """Open the seller URL in a NEW TAB, read the price, close the tab."""
        is_redirect = offer.get("is_redirect")
        row = self._row(
            base,
            **{
                "Match Method": offer["method"],
                "Matched Google Title": offer["title"],
                "Seller": offer["seller"],
                "Seller Domain": host,
                "Seller URL": url,
                "Google Listed Price": _to_float(offer["google_price"]) or "",
                "Other Domains Offered": other_domains,
            },
        )

        effective_host = host
        if not is_redirect and self._blocked_hosts.get(host, 0) >= BLOCK_LIMIT:
            row["Status"] = "Skipped: host blocked earlier in this run"
            return row

        tab = None
        try:
            tab = await self.context.new_page()
            return await self._scrape_in_tab(
                tab, row, url, host, is_redirect, mfr, lumens_price)
        except Exception as exc:
            row["Status"] = f"Failed: {type(exc).__name__}: {exc}"[:240]
            if tab is not None:
                row["Screenshot"] = await self._screenshot(tab, "Blocked", effective_host, mfr)
            return row
        finally:
            if tab is not None:
                try:
                    await tab.close()
                except Exception:
                    pass

    async def _scrape_in_tab(self, tab, row, url, host, is_redirect, mfr, lumens_price) -> dict:
        started = time.monotonic()
        try:
            await tab.goto(url, wait_until="domcontentloaded", timeout=PAGE_OPEN_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            self.log("[seller] navigation timed out; checking the partially loaded page: %s",
                     tab.url[:120])

        left_ms = max(PAGE_OPEN_TIMEOUT_MS - int((time.monotonic() - started) * 1000), 1000)
        try:
            await tab.wait_for_load_state("load", timeout=left_ms)
        except PlaywrightTimeoutError:
            pass

        target_page = tab
        wayfair_popup = None
        if _host(tab.url).endswith("wayfair.com"):
            wayfair_popup = await self._open_wayfair_options(tab)
            if wayfair_popup is not None:
                target_page = wayfair_popup
                try:
                    await target_page.wait_for_load_state(
                        "domcontentloaded", timeout=PAGE_OPEN_TIMEOUT_MS)
                except PlaywrightTimeoutError:
                    self.log("[wayfair] options tab load timed out; checking partial page: %s",
                             target_page.url[:120])

        try:
            return await self._scrape_loaded_seller_page(
                target_page, row, host, is_redirect, mfr, lumens_price)
        finally:
            if wayfair_popup is not None:
                try:
                    await wayfair_popup.close()
                except Exception:
                    pass

    async def _open_wayfair_options(self, page):
        """Click Wayfair's 'See all options' and return its newly opened tab."""
        options = page.get_by_text("See all options", exact=True).first
        try:
            if await options.count() == 0 or not await options.is_visible():
                self.log("[wayfair] 'See all options' link not found; using current page")
                return None
            async with page.expect_popup(timeout=10_000) as popup_info:
                await options.click(timeout=10_000)
            popup = await popup_info.value
            self.log("[wayfair] opened options tab: %s", popup.url[:120])
            return popup
        except PlaywrightTimeoutError:
            self.log("[wayfair] options link did not open a new tab; using current page")
            return None
        except Exception as exc:
            self.log("[wayfair] could not open options tab: %s: %s",
                     type(exc).__name__, exc)
            return None

    async def _scrape_loaded_seller_page(
        self, tab, row, host, is_redirect, mfr, lumens_price
    ) -> dict:
        effective_host = host

        async def blocked(status: str) -> dict:
            self._blocked_hosts[effective_host] = self._blocked_hosts.get(effective_host, 0) + 1
            row["Final URL"] = tab.url
            row["Screenshot"] = await self._screenshot(tab, "Blocked", effective_host, mfr)
            row["Status"] = status
            return row

        # Cloudflare checkbox / CAPTCHA API / "don't refresh" -> Continue button
        cleared = await self._clear_challenges(tab, _host(tab.url) or host)
        effective_host = _host(tab.url) or host
        row["Final URL"] = tab.url
        if is_redirect:
            row["Seller Domain"] = effective_host
        if not cleared:
            self.log("[seller] challenge did not clear; waiting, then attempting price extraction: %s",
                     tab.url[:120])

        seller_ready = await self._wait_for_seller_page(tab, settle=False)
        effective_host = _host(tab.url) or host
        row["Final URL"] = tab.url
        if is_redirect:
            row["Seller Domain"] = effective_host

        info = await self._read_seller_page(tab, mfr)

        row["Final URL"] = tab.url
        row["MFR On Seller Page"] = "Yes" if info["mfr_on_page"] else "No"
        if info["price"] is None:
            if info["blocked"] or not seller_ready or not cleared:
                reason = ("Blocked by challenge (price unavailable after wait)"
                          if not cleared or not seller_ready else "Blocked by site")
                return await blocked(reason)
            row["Screenshot"] = await self._screenshot(tab, "Found", effective_host, mfr)
            row["Status"] = "Price not found"
            return row

        # A price was successfully extracted, so this is a found result even if
        # challenge/interstitial text remains in the page shell.
        row["Screenshot"] = await self._screenshot(tab, "Found", effective_host, mfr)
        row["Seller Page Price"] = info["price"]
        row["Price Source"] = info["source"]
        if lumens_price is not None:
            row["Price Diff (Seller - Lumens)"] = round(info["price"] - lumens_price, 2)
        row["Status"] = "OK" if info["mfr_on_page"] else "OK (MFR ID not seen on page - verify)"
        return row

    async def _read_seller_page(self, page, mfr: str) -> dict:
        title = await page.title() or ""
        body = await page.evaluate(
            "() => (document.body && document.body.innerText || '').slice(0, 200000)"
        )
        scripts = await page.evaluate(JSON_SCRIPTS_JS)
        ld = [s["text"] for s in scripts if s.get("type") == "application/ld+json"]

        # 1) JSON-LD (prefers the product matching the MFR ID)
        price, _cur = _price_from_jsonld(ld, mfr)
        source = "json-ld" if price is not None else None

        # 2) meta tags -> 3) [data-price] -> 4) class*=price (struck-through excluded)
        if price is None:
            meta = await page.evaluate(META_PRICE_JS)
            if meta:
                price = _to_float(meta["value"])
                source = meta["source"] if price is not None else None

        # 5) last resort: recursive walk over every JSON script
        if price is None:
            cand = _pick_json_price(
                extract_prices_from_json([s["text"] for s in scripts]), mfr)
            if cand:
                price = cand["price"]
                source = f"json-walk:{cand['key']}"

        low = (title + " " + body[:600]).lower()
        blocked = price is None and any(m in low for m in BLOCK_MARKERS)
        mfr_on_page = (
            _contains(body, mfr)
            or _contains(page.url, mfr)
            or any(_contains(t, mfr) for t in ld)
        )
        return {"price": price, "source": source, "blocked": blocked, "mfr_on_page": mfr_on_page}

    # ------------------------------------------------------------------ lifecycle
    async def reassign_pages(self, extra_pages: list) -> None:
        self._require_ready()
        next_id = len(self._workers) + 1
        for page in extra_pages:
            if page.is_closed():
                continue
            self._workers.append(asyncio.create_task(self._worker(next_id, page)))
            next_id += 1

    async def join_and_shutdown(self) -> None:
        self._require_ready()
        await self.queue.join()
        for _ in self._workers:
            await self.queue.put(None)
        await asyncio.gather(*self._workers, return_exceptions=True)

    # ------------------------------------------------------------------ report
    async def write_report(self, product_names: Optional[dict] = None) -> None:
        if not self.done:
            return
        rows = [row for product_rows in self.done.values() for row in product_rows]
        if product_names:
            for row in rows:
                if not row.get("Lumens Product Name"):
                    row["Lumens Product Name"] = product_names.get(row.get("Lumens URL"), "")
        await asyncio.to_thread(self._write_xlsx, rows)
        self.log("[competitors] saved %s rows to %s", len(rows), self.report_path)

    def _write_xlsx(self, rows: list[dict]) -> None:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = "Competitor Prices"
        ws.append(REPORT_COLUMNS)
        for r in rows:
            ws.append([r.get(c, "") for c in REPORT_COLUMNS])

        sm = wb.create_sheet("Summary")
        sm_cols = [
            "Lumens Product Name", "MFR ID", "Lumens URL", "Lumens Price",
            "Seller URLs Found", "Prices Found", "Lowest Seller Price",
            "Lowest Seller", "Status",
        ]
        sm.append(sm_cols)
        by_product: dict[str, list[dict]] = {}
        for r in rows:
            by_product.setdefault(r.get("Lumens URL", ""), []).append(r)
        for url, rs in by_product.items():
            priced = [r for r in rs if isinstance(r.get("Seller Page Price"), (int, float))]
            low = min(priced, key=lambda r: r["Seller Page Price"]) if priced else None
            seller_rows = [r for r in rs if r.get("Seller URL")]
            status = "Priced" if priced else rs[0].get("Status", "")
            sm.append([
                rs[0].get("Lumens Product Name", ""), rs[0].get("MFR ID", ""), url,
                rs[0].get("Lumens Price", ""), len(seller_rows), len(priced),
                low["Seller Page Price"] if low else "",
                low["Seller Domain"] if low else "", status,
            ])

        for sheet, width in ((ws, 22), (sm, 24)):
            for cell in sheet[1]:
                cell.font = Font(bold=True)
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
            for i in range(1, sheet.max_column + 1):
                sheet.column_dimensions[get_column_letter(i)].width = width

        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(self.report_path)

    def reset_checkpoint_files(self) -> None:
        for path in (self.checkpoint_path, self.report_path):
            if path.exists():
                path.unlink()