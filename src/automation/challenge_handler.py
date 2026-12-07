#!/usr/bin/env python3
"""
challenge_handler.py   (put it next to captcha_playwright.py in src/automation/)
-------------------------------------------------------------------------------
Detects and clears the interstitials seen on Google and seller pages.

detect_challenge(page) returns one of:
    "continue"    Google "Verifying your request ... Continue" page
    "presshold"   PerimeterX / HUMAN "Press & Hold" page (Wayfair, ...)
    "cloudflare"  Cloudflare "Just a moment..." / Turnstile "Verify you are human"
    "blocked"     hard block page (Cloudflare 1020, Akamai "Access Denied") - nothing to solve
    "imagecaptcha" "Enter the characters seen in the image" (Fastly and similar)
    "slider"      "Slide right to secure your access" (Neiman Marcus and similar)
    "captcha"     Google /sorry/ or a VISIBLE reCAPTCHA challenge
    None          normal page

Design rule: text markers only count on SHORT pages (< SHORT_PAGE_CHARS of visible
text). A real product page that happens to contain "verify you are human" in a
footer or a form is never treated as a challenge.
"""

from __future__ import annotations

import asyncio
import base64
import math
import os
import random
import re
from typing import Callable, Optional

from src.automation.captcha_playwright import is_captcha_page

SHORT_PAGE_CHARS = 1800

CONTINUE_MARKERS = (
    "you'll be able to continue in a few seconds",
    "you\u2019ll be able to continue in a few seconds",
    "don't refresh this page",
    "don\u2019t refresh this page",
    "do not refresh",
    "please don't refresh",
    "please don\u2019t refresh",
)
PX_MARKERS = ("press & hold", "press and hold", "(and not a bot)", "confirm you are a human")
PX_LOAD_FAIL_MARKERS = (
    "check your internet connection",
    "disable your ad-blocker",
    "disable your ad blocker",
)
CF_TITLE_MARKERS = ("just a moment", "attention required", "security check")
CF_TEXT_MARKERS = (
    "verify you are human", "verifying you are human", "checking your browser",
    "performing security verification", "security of your connection",
    "enable javascript and cookies to continue",
)
HARD_BLOCK_MARKERS = (
    "you have been blocked", "access denied", "error 1020", "error 1015",
    "error 1006", "error 1010", "this request was blocked", "request blocked",
)
CF_IFRAME_SEL = ('iframe[src*="challenges.cloudflare.com"], '
                 'iframe[title*="Cloudflare" i], iframe[title*="challenge" i]')

SLIDER_MARKERS = ("slide right to", "slide to verify", "slide to unlock", "slide to continue",
                  "drag the slider", "slide the slider")
# The widget text can live in an iframe, so the surrounding page text counts too.
SLIDER_PAGE_MARKERS = ("why is this step needed",
                       "we detected unusual activity from your device or network")
SLIDER_LABEL_RE = re.compile(r"slide\s+(?:right|to|the)|drag\s+the\s+slider", re.I)
SLIDER_CANDIDATES_SEL = ('[role="slider"], [draggable="true"], button, [role="button"], '
                         '[class*="slider" i], [class*="handle" i], [class*="thumb" i], '
                         '[class*="knob" i], [class*="drag" i], [class*="slide" i]')

IMAGE_CAPTCHA_MARKERS = (
    "enter the characters seen in the image",
    "enter the characters you see",
    "type the characters you see",
)

CONTINUE_BTN_RE = re.compile(r"^\s*continue\s*$", re.I)
PX_BTN_EXACT_RE = re.compile(r"^\s*press\s*(?:&|and)\s*hold\s*$", re.I)

PROBE_JS = r"""
() => {
  const body = document.body;
  const text = (body && body.innerText) || '';
  return {
    title: document.title || '',
    text: text.slice(0, 4000),
    length: text.length,
    px: !!document.querySelector('#px-captcha, [id^="px-captcha"]'),
  };
}
"""


# --------------------------------------------------------------------------- helpers
async def _body_text(page, limit: int = 5000) -> str:
    try:
        return (await page.evaluate(
            "(n) => (document.body && document.body.innerText || '').slice(0, n)", limit
        )).lower()
    except Exception:
        return ""


async def _move_mouse(page, x: float, y: float) -> None:
    """Approach the target in two curved-ish segments instead of teleporting."""
    sx = max(1.0, x - random.uniform(60, 220))
    sy = max(1.0, y - random.uniform(30, 120))
    await page.mouse.move(sx, sy, steps=random.randint(5, 9))
    await page.mouse.move(x, y, steps=random.randint(10, 18))


async def _human_click(page, locator) -> None:
    await locator.scroll_into_view_if_needed(timeout=3000)
    box = await locator.bounding_box()
    if not box:
        await locator.click(timeout=5000)
        return
    x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
    y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
    await _move_mouse(page, x, y)
    await page.wait_for_timeout(random.randint(120, 320))
    await page.mouse.down()
    await page.wait_for_timeout(random.randint(60, 140))
    await page.mouse.up()


async def _cf_widget_box(page) -> Optional[dict]:
    """Bounding box of a VISIBLE Cloudflare challenge iframe.

    Cloudflare's full-page challenge usually puts the widget inside a closed shadow
    root, which page.locator('iframe...') cannot see. page.frames still lists the
    frame and frame.frame_element() resolves its owner element anyway."""
    for frame in page.frames:
        if "challenges.cloudflare.com" not in (frame.url or ""):
            continue
        try:
            el = await frame.frame_element()
            box = await el.bounding_box()
        except Exception:
            continue
        if box and box["width"] >= 150 and box["height"] >= 40:
            return box
    try:                                    # open-DOM fallback
        loc = page.locator(CF_IFRAME_SEL).first
        if await loc.count() > 0:
            box = await loc.bounding_box()
            if box and box["width"] >= 150 and box["height"] >= 40:
                return box
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- detection
async def is_continue_page(page) -> bool:
    text = await _body_text(page)
    return any(m in text for m in CONTINUE_MARKERS)


async def detect_challenge(page) -> Optional[str]:
    try:
        probe = await page.evaluate(PROBE_JS)
    except Exception:
        return None                          # mid-navigation: not (yet) a challenge
    url = page.url or ""
    text = (probe.get("text") or "").lower()
    title = (probe.get("title") or "").lower()
    short = int(probe.get("length") or 0) < SHORT_PAGE_CHARS

    if "/sorry/" in url:
        return "captcha"
    if short:
        if any(m in text for m in CONTINUE_MARKERS):
            return "continue"
        if probe.get("px") or any(m in text for m in PX_MARKERS):
            return "presshold"
        if (any(m in text for m in SLIDER_MARKERS)
                or all(m in text for m in SLIDER_PAGE_MARKERS)):
            return "slider"
        if any(m in text or m in title for m in HARD_BLOCK_MARKERS):
            return "blocked"
        if any(m in text for m in IMAGE_CAPTCHA_MARKERS):
            return "imagecaptcha"
        if (any(title.startswith(m) for m in CF_TITLE_MARKERS)
                or any(m in text for m in CF_TEXT_MARKERS)
                or await _cf_widget_box(page) is not None):
            return "cloudflare"
    try:
        if await is_captcha_page(page):
            return "captcha"
    except Exception:
        pass
    return None


async def _wait_gone(page, kind: Optional[str], timeout_ms: int, poll_ms: int = 1000) -> bool:
    """True once `kind` (or a different challenge, or none) is on the page."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    while loop.time() < deadline:
        await page.wait_for_timeout(poll_ms)
        current = await detect_challenge(page)
        if current is None or (kind is not None and current != kind):
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=10_000)
            except Exception:
                pass
            await page.wait_for_timeout(1000)
            return True
    return False


# --------------------------------------------------------------------------- Google "Continue"
async def _find_continue_button(page):
    candidates = (
        page.get_by_role("button", name=CONTINUE_BTN_RE),
        page.get_by_role("link", name=CONTINUE_BTN_RE),
        page.locator('input[type="submit"][value*="continue" i], '
                     'input[type="button"][value*="continue" i]'),
        page.locator('button, a, [role="button"]').filter(has_text=CONTINUE_BTN_RE),
    )
    for loc in candidates:
        try:
            if await loc.count() > 0 and await loc.first.is_visible():
                return loc.first
        except Exception:
            continue
    return None


async def _button_enabled(btn, lenient: bool = False) -> bool:
    try:
        if not await btn.is_enabled():
            return False
        if lenient:
            return True
        return bool(await btn.evaluate(r"""el => {
            const cs = getComputedStyle(el);
            return !(el.disabled
                  || el.getAttribute('aria-disabled') === 'true'
                  || /(^|[\s_-])disabled([\s_-]|$)/i.test(String(el.className || ''))
                  || cs.pointerEvents === 'none'
                  || parseFloat(cs.opacity) < 0.6);
        }"""))
    except Exception:
        return False


async def _wait_not_continue(page, timeout_ms: int) -> bool:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    while loop.time() < deadline:
        if not await is_continue_page(page):
            return True
        await page.wait_for_timeout(500)
    return False


async def wait_and_click_continue(page, log: Callable[..., None], max_wait_ms: int = 60_000) -> bool:
    """'Verifying your request ... Don't refresh this page' -> wait (NO reload) until the
    Continue button is visible AND enabled, click it, and confirm the page moved on.
    Returns True when we are past the interstitial."""
    log("[continue] waiting for the Continue button to enable (no refresh): %s", page.url[:100])
    loop = asyncio.get_event_loop()
    started = loop.time()
    deadline = started + max_wait_ms / 1000
    clicks = 0
    while loop.time() < deadline:
        if not await is_continue_page(page):
            return True                      # page moved on by itself
        btn = await _find_continue_button(page)
        if btn is not None:
            # Last third of the wait: trust the DOM 'enabled' state only, not style heuristics.
            lenient = (loop.time() - started) > (max_wait_ms / 1000) * 0.66
            if await _button_enabled(btn, lenient):
                try:
                    await _human_click(page, btn)
                except Exception:
                    try:
                        await btn.click(force=True, timeout=3000)
                    except Exception:
                        pass
                clicks += 1
                log("[continue] clicked Continue (click #%s)", clicks)
                if await _wait_not_continue(page, 12_000):
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=10_000)
                    except Exception:
                        pass
                    await page.wait_for_timeout(1500)
                    return True
                log("[continue] still on the interstitial after the click; waiting again")
        try:                                  # a little real-looking input while we wait
            await page.mouse.move(random.uniform(200, 900), random.uniform(150, 600),
                                  steps=random.randint(4, 9))
        except Exception:
            pass
        await page.wait_for_timeout(random.randint(700, 1300))
    log("[continue] Continue never became clickable after %sms", max_wait_ms)
    return not await is_continue_page(page)


# --------------------------------------------------------------------------- Cloudflare
async def _wait_for_cf_box(page, timeout_ms: int) -> Optional[dict]:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    while loop.time() < deadline:
        box = await _cf_widget_box(page)
        if box:
            return box
        await page.wait_for_timeout(500)
    return None


async def clear_cloudflare(page, log: Callable[..., None], auto_wait_ms: int = 8_000,
                           click_wait_ms: int = 15_000, attempts: int = 2) -> bool:
    """Turnstile / 'Verify you are human'. Non-interactive challenges clear themselves, so
    wait first; only then click the checkbox like a person would."""
    if await _wait_gone(page, "cloudflare", auto_wait_ms):
        log("[cloudflare] cleared without interaction")
        return True
    for attempt in range(1, attempts + 1):
        box = await _wait_for_cf_box(page, 10_000)
        if box is None:
            log("[cloudflare] checkbox widget not found (attempt %s); frames=%s", attempt,
                [f.url[:70] for f in page.frames][:6])
            continue
        await page.wait_for_timeout(random.randint(1000, 1800))   # let its spinner finish
        box = await _cf_widget_box(page) or box
        x = box["x"] + min(max(box["width"] * 0.08, 18.0), 32.0) + random.uniform(-2, 2)  # checkbox is on the left
        y = box["y"] + box["height"] / 2 + random.uniform(-3, 3)
        await _move_mouse(page, x, y)
        await page.wait_for_timeout(random.randint(150, 400))
        await page.mouse.down()
        await page.wait_for_timeout(random.randint(60, 140))
        await page.mouse.up()
        log("[cloudflare] clicked checkbox at (%.0f, %.0f) (attempt %s)", x, y, attempt)
        if await _wait_gone(page, "cloudflare", click_wait_ms):
            return True
        try:
            log("[cloudflare] still challenged after click: title=%r text=%r",
                await page.title(), (await _body_text(page, 300))[:140])
        except Exception:
            pass
    log("[cloudflare] click strategy exhausted. If the click landed and the widget just reloads, "
        "Cloudflare is rejecting the browser fingerprint / IP, not the click.")
    return False


# --------------------------------------------------------------------------- Press & Hold (PerimeterX)
async def _find_press_hold_box(page) -> Optional[dict]:
    for frame in page.frames:                 # the button usually lives in a nested iframe
        try:
            loc = frame.get_by_text(PX_BTN_EXACT_RE).first
            if await loc.count() > 0 and await loc.is_visible():
                box = await loc.bounding_box()
                if box and box["width"] > 40 and box["height"] > 20:
                    return box
        except Exception:
            continue
    for sel in ("#px-captcha", '[id^="px-captcha"]'):    # fall back to the PX container
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                box = await loc.bounding_box()
                if box and box["width"] > 40 and box["height"] > 20:
                    return box
        except Exception:
            continue
    return None


async def _wait_press_hold_box(page, timeout_ms: int) -> Optional[dict]:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    while loop.time() < deadline:
        box = await _find_press_hold_box(page)
        if box:
            return box
        await page.wait_for_timeout(500)
    return None


async def _px_load_failed(page) -> bool:
    text = await _body_text(page)
    return any(m in text for m in PX_LOAD_FAIL_MARKERS)


async def solve_press_and_hold(page, log: Callable[..., None], attempts: int = 2) -> bool:
    """Press and hold the PX button for 7-11 s with tiny pointer jitter."""
    loop = asyncio.get_event_loop()

    if await _px_load_failed(page):
        log("[presshold] widget shows the 'check your connection / ad-blocker' error; reloading once")
        try:
            await page.reload(wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            pass
        await page.wait_for_timeout(random.randint(3000, 5000))
        if await _px_load_failed(page):
            log("[presshold] PX scripts still fail to load: a proxy / DNS / route filter / "
                "fingerprint check is blocking them. Holding the button cannot pass this.")
            return False

    for attempt in range(1, attempts + 1):
        box = await _wait_press_hold_box(page, 12_000)
        if box is None:
            log("[presshold] button not found (attempt %s)", attempt)
            continue
        cx = box["x"] + box["width"] * random.uniform(0.4, 0.6)
        cy = box["y"] + box["height"] * random.uniform(0.4, 0.6)
        await _move_mouse(page, cx, cy)
        await page.wait_for_timeout(random.randint(250, 600))
        await page.mouse.down()
        log("[presshold] holding at (%.0f, %.0f) (attempt %s)", cx, cy, attempt)
        t0 = loop.time()
        hold_s = random.uniform(7.0, 11.0)
        try:
            while loop.time() - t0 < hold_s:
                await page.wait_for_timeout(random.randint(250, 600))
                await page.mouse.move(cx + random.uniform(-2, 2), cy + random.uniform(-1.5, 1.5), steps=2)
                if loop.time() - t0 > 3.0 and await detect_challenge(page) != "presshold":
                    break                     # page already moved on
        finally:
            try:
                await page.mouse.up()
            except Exception:
                pass
        if await _wait_gone(page, "presshold", 12_000):
            log("[presshold] cleared on attempt %s", attempt)
            return True
        log("[presshold] challenge still showing after attempt %s", attempt)
    return False


# --------------------------------------------------------------------------- content ready
async def wait_for_content_ready(page, timeout_ms: int = 8_000, min_chars: int = 600) -> None:
    """SPA / lazy sites (Lamps Plus, Wayfair, ...) render the product block after 'load'.
    Wait for real content before reading the price or taking the screenshot."""
    for state, t in (("load", timeout_ms), ("networkidle", 2_000)):
        try:
            await page.wait_for_load_state(state, timeout=t)
        except Exception:
            pass
    try:
        await page.wait_for_function(
            r"""(n) => {
                const b = document.body;
                if (!b) return false;
                return (b.innerText || '').trim().length >= n
                    && !!document.querySelector('h1, [itemprop="name"], [class*="price" i]');
            }""",
            arg=min_chars, timeout=timeout_ms)
    except Exception:
        pass
    try:                                      # nudge lazy hydration, then back to the top
        await page.evaluate("window.scrollBy(0, 400)")
        await page.wait_for_timeout(500)
        await page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    await page.wait_for_timeout(500)


# --------------------------------------------------------------------------- Cloudflare via 2Captcha token
# Installed on the CONTEXT before any navigation. It does not stop the widget from rendering
# (so the click path still works); it only records the parameters 2Captcha needs.
CF_INTERCEPT_JS = r"""
(() => {
  if (window.__cpCfHook) return;
  window.__cpCfHook = true;
  const wrap = (ts) => {
    if (!ts || ts.__cpHooked || typeof ts.render !== 'function') return false;
    const orig = ts.render;
    ts.render = function (el, opts) {
      try {
        const o = opts || {};
        window.__cfParams = { sitekey: o.sitekey, pageurl: location.href, data: o.cData,
                              pagedata: o.chlPageData, action: o.action,
                              userAgent: navigator.userAgent };
        window.__cfCallback = o.callback;
      } catch (e) {}
      return orig.apply(this, arguments);
    };
    ts.__cpHooked = true;
    return true;
  };
  let current = window.turnstile;
  try {
    Object.defineProperty(window, 'turnstile', {
      configurable: true,
      get() { return current; },
      set(v) { current = v; wrap(v); },
    });
  } catch (e) {}
  const timer = setInterval(() => { if (wrap(window.turnstile)) clearInterval(timer); }, 20);
  setTimeout(() => clearInterval(timer), 30000);
})();
"""


async def install_cf_interceptor(context) -> None:
    """Call once, right after the browser context is created (before any page.goto)."""
    await context.add_init_script(CF_INTERCEPT_JS)


async def _wait_cf_params(page, timeout_ms: int) -> Optional[dict]:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    while loop.time() < deadline:
        try:
            params = await page.evaluate("() => window.__cfParams || null")
        except Exception:
            params = None
        if params and params.get("sitekey"):
            return params
        await page.wait_for_timeout(500)
    return None


async def solve_cloudflare_with_2captcha(page, api_key: Optional[str] = None, *,
                                         proxy: Optional[dict] = None,
                                         log: Callable[..., None] = print,
                                         wait_for_params_ms: int = 8_000) -> Optional[str]:
    """Cloudflare challenge page -> 2Captcha Turnstile token -> hand it to the page's own callback.
    proxy: {"type": "HTTPS", "uri": "user:pass@host:port"}; use the SAME proxy as the browser,
    because the token is bound to the IP that solved it."""
    api_key = api_key or os.environ.get("APIKEY_2CAPTCHA")
    if not api_key:
        log("[cf-api] no 2Captcha key")
        return None
    params = await _wait_cf_params(page, wait_for_params_ms)
    if not params:
        log("[cf-api] no Turnstile parameters captured (interceptor not installed before the "
            "navigation, or this challenge does not use turnstile.render)")
        return None

    from twocaptcha import TwoCaptcha
    solver = TwoCaptcha(api_key)
    kwargs = {"sitekey": params["sitekey"], "url": params.get("pageurl") or page.url,
              "userAgent": params.get("userAgent")}
    for src, dst in (("data", "data"), ("pagedata", "pagedata"), ("action", "action")):
        if params.get(src):
            kwargs[dst] = params[src]
    if proxy:
        kwargs["proxy"] = proxy
    log("[cf-api] requesting Turnstile token (sitekey %s..., cData=%s, pagedata=%s)",
        str(params["sitekey"])[:12], bool(params.get("data")), bool(params.get("pagedata")))
    try:
        result = await asyncio.to_thread(solver.turnstile, **kwargs)
    except Exception as exc:
        log("[cf-api] 2Captcha failed: %s", str(exc)[:160])
        return None
    token = result["code"]
    delivered = await page.evaluate(
        "(t) => { if (typeof window.__cfCallback === 'function') { window.__cfCallback(t); return true; } return false; }",
        token)
    if not delivered:
        log("[cf-api] token received but the page callback was not captured")
        return None
    log("[cf-api] token delivered to the page callback")
    return token


# --------------------------------------------------------------------------- image captcha (Fastly, ...)
async def _find_captcha_image(page):
    best, best_area = None, 0.0
    loc = page.locator("img, canvas")
    try:
        n = min(await loc.count(), 12)
    except Exception:
        return None
    for i in range(n):
        el = loc.nth(i)
        try:
            if not await el.is_visible():
                continue
            box = await el.bounding_box()
        except Exception:
            continue
        if not box or box["width"] < 150 or box["height"] < 40:   # skips the logo
            continue
        area = box["width"] * box["height"]
        if area > best_area:
            best, best_area = el, area
    return best


async def solve_image_captcha(page, api_key: Optional[str] = None, *, max_attempts: int = 3,
                              log: Callable[..., None] = print) -> Optional[str]:
    """'Enter the characters seen in the image below' -> 2Captcha image-to-text -> type + Submit."""
    api_key = api_key or os.environ.get("APIKEY_2CAPTCHA")
    if not api_key:
        log("[image-captcha] no 2Captcha key")
        return None
    from twocaptcha import TwoCaptcha
    solver = TwoCaptcha(api_key)

    for attempt in range(1, max_attempts + 1):
        img = await _find_captcha_image(page)
        if img is None:
            log("[image-captcha] captcha image not found")
            return None
        # element screenshot works for data:, blob:, URL and canvas images alike
        b64 = base64.b64encode(await img.screenshot(type="png")).decode()
        try:
            res = await asyncio.to_thread(solver.normal, b64, caseSensitive=1,
                                          minLen=3, maxLen=10, lang="en")
        except Exception as exc:
            log("[image-captcha] 2Captcha failed (attempt %s): %s", attempt, str(exc)[:160])
            continue
        answer, cid = str(res["code"]).strip(), res.get("captchaId")
        log("[image-captcha] answer received (attempt %s, %s chars)", attempt, len(answer))

        field = page.locator('input[type="text"], input:not([type])').first
        try:
            await field.click(timeout=5000)
            await field.fill("")
            await field.type(answer, delay=random.randint(60, 140))
            submit = page.get_by_role("button", name=re.compile(r"^\s*submit\s*$", re.I)).first
            if await submit.count() > 0:
                await _human_click(page, submit)
            else:
                await page.keyboard.press("Enter")
        except Exception as exc:
            log("[image-captcha] could not fill/submit: %s", exc)
            return None

        if await _wait_gone(page, "imagecaptcha", 10_000):
            return answer
        if cid:                                   # wrong answer: ask 2Captcha to refund it
            try:
                await asyncio.to_thread(solver.report, cid, False)
            except Exception:
                pass
        log("[image-captcha] rejected; retrying with the new image")
    return None


# --------------------------------------------------------------------------- diagnostics
_NET_INTERESTING = ("px-", "perimeterx", "challenges.cloudflare", "gstatic", "googleadservices",
                    "doubleclick", "google.com/gen_204", "fastly", "captcha", "recaptcha", "hcaptcha")


def attach_failure_logger(page, log: Callable[..., None], everything: bool = False) -> None:
    """Logs requests that fail on a tab. On a challenge page the failed host tells you what is
    being blocked (proxy, DNS, page.route filter, ad-block list)."""
    def _on_failed(req):
        try:
            url = req.url
            if everything or any(k in url for k in _NET_INTERESTING):
                log("[net] FAILED %s %s -> %s", req.method, url[:140], req.failure)
        except Exception:
            pass
    page.on("requestfailed", _on_failed)


# --------------------------------------------------------------------------- slider ("Slide right to ...")
async def _find_slider(page) -> Optional[dict]:
    """Locate the draggable handle and the x where it must end, in MAIN-viewport coordinates.

    Anchor = the instruction text ("Slide right to secure your access"), searched in every frame.
    Handle = the left-most button-sized element in the band just below that text.
    End    = the right-most such element on the same row (the greyed target button), else the
             far end of the nearest track-like ancestor."""
    for frame in page.frames:
        try:
            label = frame.get_by_text(SLIDER_LABEL_RE).first
            if not (await label.count() > 0 and await label.is_visible()):
                continue
            lb = await label.bounding_box()
        except Exception:
            continue
        if not lb:
            continue
        top, bottom = lb["y"] + lb["height"] - 4, lb["y"] + lb["height"] + 140

        cands = []
        loc = frame.locator(SLIDER_CANDIDATES_SEL)
        try:
            n = min(await loc.count(), 80)
        except Exception:
            continue
        for i in range(n):
            el = loc.nth(i)
            try:
                if not await el.is_visible():
                    continue
                b = await el.bounding_box()
            except Exception:
                continue
            if not b or not (22 <= b["width"] <= 120 and 18 <= b["height"] <= 80):
                continue
            if not (top <= b["y"] + b["height"] / 2 <= bottom):
                continue
            cands.append((b, el))
        if not cands:
            continue

        cands.sort(key=lambda c: c[0]["x"])
        handle, handle_el = cands[0]
        hy = handle["y"] + handle["height"] / 2
        same_row = [b for b, _ in cands if abs(b["y"] + b["height"] / 2 - hy) < 12]
        if len(same_row) > 1 and same_row[-1]["x"] - handle["x"] > handle["width"] * 1.5:
            end_x = same_row[-1]["x"] + same_row[-1]["width"] / 2
        else:
            end_x = None
            try:
                track = await handle_el.evaluate(
                    """el => { const hr = el.getBoundingClientRect();
                               let n = el.parentElement;
                               for (let i = 0; i < 4 && n; i++, n = n.parentElement) {
                                 const r = n.getBoundingClientRect();
                                 if (r.width >= hr.width * 3 && r.height <= hr.height * 2.5)
                                   return { left: hr.left, right: r.right };
                               } return null; }""")
                if track:        # frame-local -> main-viewport offset
                    end_x = track["right"] + (handle["x"] - track["left"]) - handle["width"] / 2
            except Exception:
                pass
            if end_x is None:
                continue
        return {"handle": handle, "end_x": end_x}
    return None


async def _wait_for_slider(page, timeout_ms: int) -> Optional[dict]:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_ms / 1000
    while loop.time() < deadline:
        found = await _find_slider(page)
        if found:
            return found
        await page.wait_for_timeout(500)
    return None


def _drag_path(x0: float, y0: float, x1: float, y1: float, rng=random) -> list:
    """Points for a human-looking drag: slow start, fast middle, slow end, a few px of
    vertical wobble, a small overshoot that settles back on the target."""
    steps = rng.randint(38, 55)
    overshoot = rng.uniform(2, 6)
    wobble = rng.uniform(1.0, 2.5)
    phase = rng.uniform(0, math.pi)
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        e = t * t * (3 - 2 * t)                              # smoothstep
        x = x0 + (x1 + overshoot - x0) * e
        y = y0 + math.sin(t * math.pi * 2 + phase) * wobble * (1 - t) + rng.gauss(0, 0.35)
        pts.append((x, y))
    for k in range(1, 5):
        pts.append((x1 + overshoot * (1 - k / 4), y1 + rng.gauss(0, 0.3)))
    return pts


async def _drag(page, x0: float, y0: float, x1: float, y1: float) -> None:
    await _move_mouse(page, x0, y0)
    await page.wait_for_timeout(random.randint(200, 450))
    await page.mouse.down()
    await page.wait_for_timeout(random.randint(120, 280))
    pts = _drag_path(x0, y0, x1, y1)
    base_ms = random.uniform(900, 1700) / len(pts)
    try:
        for x, y in pts:
            await page.mouse.move(x, y)
            await page.wait_for_timeout(max(5, int(base_ms * random.uniform(0.6, 1.4))))
        await page.wait_for_timeout(random.randint(80, 220))
    finally:
        await page.mouse.up()


async def solve_slider(page, log: Callable[..., None], attempts: int = 3) -> bool:
    """'Slide right to secure your access': drag the handle to the end with a human-like path."""
    for attempt in range(1, attempts + 1):
        found = await _wait_for_slider(page, 8_000)
        if not found:
            log("[slider] handle not found (attempt %s); frames=%s", attempt,
                [f.url[:70] for f in page.frames][:6])
            continue
        h = found["handle"]
        x0 = h["x"] + h["width"] / 2 + random.uniform(-3, 3)
        y0 = h["y"] + h["height"] / 2 + random.uniform(-2, 2)
        x1 = found["end_x"]
        if x1 - x0 < 30:
            log("[slider] drag distance only %.0fpx; the target was probably misread", x1 - x0)
        log("[slider] dragging (%.0f,%.0f) -> x=%.0f (attempt %s)", x0, y0, x1, attempt)
        await _drag(page, x0, y0, x1, y0)
        if await _wait_gone(page, "slider", 10_000):
            log("[slider] cleared on attempt %s", attempt)
            return True
        log("[slider] still showing after attempt %s", attempt)
    log("[slider] not cleared. If the drag lands on the target and the slider just resets, the "
        "challenge is rejecting the browser fingerprint / IP, not the drag.")
    return False