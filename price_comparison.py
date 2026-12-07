import asyncio
import re
import json
import time
from decimal import Decimal, InvalidOperation

import pandas as pd
from playwright.async_api import async_playwright, TimeoutError as PWTimeoutError
from src.automation.captcha_playwright import solve_captcha_playwright
import img_compare as igc
from rapidfuzz import fuzz

file = "/home/suntec/Documents/Lumens/Lumen_data.csv"
imap_file = "/home/suntec/Documents/Lumen-Project/IMAP DETAILS.xlsx"

MAX_CONCURRENT_ROWS = 1      # rows processed one at a time (matches original for-loop)
MAX_GOOGLE_TABS = 2          # phase 1 parallelism
MAX_PRICE_TABS = 2           # phase 2 parallelism


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def fuzzy_match(str1, str2, threshold=80):
    if not str1 or not str2:
        return False
    ratio = fuzz.ratio(str1.lower().strip(), str2.lower().strip())
    print(f"Fuzzy match ratio between '{str1}' and '{str2}': {ratio}")
    return ratio >= threshold


def clean_site_name(site_name):
    return re.sub(r"[^A-Za-z0-9\s]", "", str(site_name or "")).strip()


async def scroll_to_bottom(page, smooth=True):
    behavior = "smooth" if smooth else "auto"
    await page.evaluate(
        f"window.scrollTo({{ top: document.documentElement.scrollHeight, "
        f"behavior: '{behavior}' }});"
    )


def check_for_bot(page_source):
    if "Verify you are a human" in page_source or "unusual traffic" in page_source:
        print("Bot detection triggered. Please check the page manually.")
        return True
    return False


def save_price_urls(file_path, mfr_id, urls):
    df = pd.DataFrame({"MFR ID": [mfr_id] * len(urls), "Price URL": urls})
    df.to_excel(file_path, index=False)
    print(f"Saved {len(urls)} URL(s) to {file_path}")


# --------------------------------------------------------------------------- #
# JSON price extraction (pure, operates on already-fetched page)
# --------------------------------------------------------------------------- #
PRICE_KEYS = {
    "price", "saleprice", "currentprice",
    "regularprice", "finalprice", "offerprice",
    "lowprice", "highprice", "listprice",
    "amount", "sellingprice", "discountedprice",
}


async def extract_prices_from_json(page):
    results, seen = [], set()

    scripts = await page.evaluate(
        """
        () => Array.from(document.scripts)
            .filter(s =>
                s.type === 'application/ld+json' ||
                s.type === 'application/json' ||
                s.id === '__NEXT_DATA__'
            )
            .map(s => s.textContent.trim())
            .filter(Boolean)
        """
    )

    def find_prices(data, context=""):
        if isinstance(data, dict):
            currency = data.get("priceCurrency") or data.get("currency") or None
            for key, value in data.items():
                normalized_key = re.sub(r"[^a-z]", "", str(key).lower())
                if normalized_key in PRICE_KEYS:
                    if isinstance(value, (str, int, float, Decimal)):
                        raw_price = str(value).strip()
                        match = re.search(r"\d+(?:,\d{3})*(?:\.\d+)?", raw_price)
                        if match:
                            price = match.group().replace(",", "")
                            try:
                                if Decimal(price) > 0:
                                    unique_key = (price, currency)
                                    if unique_key not in seen:
                                        seen.add(unique_key)
                                        results.append({
                                            "price": price,
                                            "currency": currency,
                                            "key": key,
                                            "context": context,
                                        })
                            except InvalidOperation:
                                pass
                find_prices(value, context or str(key))
        elif isinstance(data, list):
            for item in data:
                find_prices(item, context)

    for script in scripts:
        try:
            find_prices(json.loads(script))
        except (json.JSONDecodeError, TypeError):
            continue
    return results


# --------------------------------------------------------------------------- #
# Color swatch selection
# --------------------------------------------------------------------------- #
async def ensure_color(page, color, timeout=10_000, threshold=80):
    root_xpath = '//div[contains(@class,"tCCaJe")]'
    selected_xpath = root_xpath + '//a[@role="button" and @data-selected="true"]'
    all_swatches_xpath = root_xpath + '//a[@role="button" and @data-label]'

    # 1. Already-selected fuzzy match?
    current = None
    try:
        await page.wait_for_selector(f"xpath={selected_xpath}", timeout=timeout)
        current = await page.locator(f"xpath={selected_xpath}").first.get_attribute(
            "data-label"
        )
    except PWTimeoutError:
        current = None

    if current and fuzzy_match(current, color, threshold):
        print(f"Color already selected (fuzzy match): {current}")
        return True

    # 2. Enumerate swatches
    try:
        await page.wait_for_selector(f"xpath={all_swatches_xpath}", timeout=timeout)
    except PWTimeoutError:
        print(f"No swatches found on page for color: {color}")
        return False

    candidates = []
    for sw in await page.locator(f"xpath={all_swatches_xpath}").all():
        label = (await sw.get_attribute("data-label") or "").strip()
        if not label:
            continue
        candidates.append((fuzz.ratio(label.lower(), color.lower()), label, sw))

    candidates = [c for c in candidates if c[0] >= threshold]
    if not candidates:
        print(f"No swatch fuzzy-matched >= {threshold} for color: {color}")
        return False

    candidates.sort(key=lambda c: c[0], reverse=True)
    best_ratio, best_label, best_swatch = candidates[0]
    print(f"Best fuzzy match for '{color}' -> '{best_label}' (ratio={best_ratio})")

    await best_swatch.scroll_into_view_if_needed()
    await best_swatch.evaluate("el => el.click()")

    try:
        await page.wait_for_function(
            """([sel, label]) => {
                const el = document.evaluate(
                    sel, document, null,
                    XPathResult.FIRST_ORDERED_NODE_TYPE, null
                ).singleNodeValue;
                return el && el.getAttribute('data-label').trim().toLowerCase()
                           === label.toLowerCase();
            }""",
            arg=[selected_xpath, best_label],
            timeout=timeout,
        )
        print(f"Selected color: {best_label}")
        return True
    except PWTimeoutError:
        print(f"Clicked {best_label} but selection did not update")
        return False


# --------------------------------------------------------------------------- #
# "More stores" expansion
# --------------------------------------------------------------------------- #
async def click_more_sites(page):
    more_sites_xpath = (
        '//*[contains(text(),"More stores")]/ancestor::div'
        '[@jsaction and @data-remove-merchant-and-store-restricts="true"]'
    )
    await asyncio.sleep(5)
    while True:
        try:
            btn = page.locator(f"xpath={more_sites_xpath}").first
            await btn.wait_for(state="visible", timeout=5_000)
            await btn.click()
            await asyncio.sleep(5)
        except Exception:
            print("No more 'More stores' button found")
            break


# --------------------------------------------------------------------------- #
# PHASE 2: open up to N price URLs in parallel
# --------------------------------------------------------------------------- #
async def open_price_urls_parallel(context, price_urls, max_concurrent=2):
    """
    Open price URLs (up to `max_concurrent` at a time) and return
    {url: price_results} mapping for those that succeeded.
    """
    results = {}
    sem = asyncio.Semaphore(max_concurrent)

    async def _one(price_url):
        async with sem:
            tab = await context.new_page()
            try:
                await tab.goto(price_url, wait_until="domcontentloaded", timeout=60_000)
                data = await extract_prices_from_json(tab)
                print(f"[price tab] {price_url} -> {len(data)} price(s)")
                return price_url, data
            except Exception as e:
                print(f"[price tab] {price_url} failed: {e}")
                return price_url, []
            finally:
                await tab.close()

    pairs = await asyncio.gather(*(_one(u) for u in price_urls))
    for url, data in pairs:
        results[url] = data
    return results


# --------------------------------------------------------------------------- #
# PHASE 1: run 2 Google searches in parallel
# --------------------------------------------------------------------------- #
async def google_search_tab(
    context, query, mfr_id, lumen_url, lumen_img_url, color, max_price_tabs=2
):
    """
    Open one Google shopping tab, scroll, find the matching product,
    expand the price box, and open price URLs in parallel.

    Returns list of (price_url, prices) tuples.
    """
    page = await context.new_page()
    found_urls = []
    try:
        url = (
            f"https://www.google.com/search?q={query}"
            "&udm=28&source=hp"
            "&sclient=gws-wiz-modeless-shopping"
        )
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        
        # solve_captcha_playwright(
        #     page=page,
        # )

        await scroll_to_bottom(page, smooth=True)

        gs_products = await page.locator(
            "xpath=//div[@id='search']//product-viewer-entrypoint"
            "//div[@jscontroller and @id]"
        ).all()

        for product in gs_products:
            product_name = await product.locator(
                "xpath=.//div[@data-pv and @pvet and @jsaction]"
                "/div[2]/div[@style]"
            ).first.inner_text()

            match = mfr_id in product_name
            if not match:
                # image fallback
                try:
                    lp_img_url = await product.locator(
                        "xpath=.//div[@id]/img[@data-deferred='2']"
                    ).first.get_attribute("src")
                    image_comp = igc.compare(lumen_img_url, lp_img_url)
                    print(f"[img] verdict={image_comp['verdict']}")
                    if "IDENTICAL" in image_comp["verdict"] or "SIMILAR" in image_comp["verdict"]:
                        match = True
                except Exception as e:
                    print(f"[img] failed: {e}")

            if not match:
                continue

            print(f"[google tab] match found: {product_name}")
            await product.locator("xpath=.//.").first.click()

            # expand color + more stores
            await ensure_color(page, color)
            await click_more_sites(page)

            # collect other-store links
            not_lumens_xpath = (
                '//div[@role="list" and @data-ntof]//a//div'
                '[@data-report-feedback-about-context and '
                'not(@data-report-feedback-about-context="Lumens")]'
            )
            boxes = await page.locator(f"xpath={not_lumens_xpath}").all()

            candidate_urls = []
            for box in boxes:
                try:
                    site_name = clean_site_name((await box.inner_text()).strip().lower())
                    if not any(
                        fuzzy_match(
                            site_name,
                            s.lower().split("www.")[-1].split(".com")[0].split("https://")[-1],
                            threshold=80,
                        )
                        for s in seller_sites
                    ):
                        continue
                    href = await box.locator("xpath=./ancestor::a").first.get_attribute("href")
                    if href:
                        candidate_urls.append(href)
                except Exception as e:
                    print(f"[price box] error: {e}")

            if candidate_urls:
                # PHASE 2: open in parallel
                prices = await open_price_urls_parallel(
                    page.context, candidate_urls, max_concurrent=max_price_tabs
                )
                found_urls.extend(prices.items())

            break  # only first matching product card

    except Exception as e:
        print(f"[google tab] error: {e}")
    finally:
        await page.close()

    return found_urls


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
async def main():
    df = pd.read_csv(file).fillna("")
    imap_df = pd.read_excel(imap_file, sheet_name="Seller Sites")
    global seller_sites
    seller_sites = imap_df["Seller Sites"].dropna().tolist()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
            )
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )

        # per-row limit — process rows one at a time (same as original loop)
        row_sem = asyncio.Semaphore(MAX_CONCURRENT_ROWS)

        async def process_row(row):
            async with row_sem:
                lumen_product_name = row["Lumnes Product Name"]
                mfr_id = row["MFR ID"]
                size = row["Size"]
                color = row["Color"]
                brand_name = row["Brand Name"]
                lumen_url = row["Lumnes Product Url"]
                lumen_img_url = row["Lumnes Product Image Url"]

                size = "" if size.strip().isalpha() else size.strip()
                print(f"\n===== Row: {lumen_product_name} | MFR {mfr_id} =====")

                queries = [
                    f"{lumen_product_name} {mfr_id}".strip(),
                    f"{lumen_product_name} {brand_name} {mfr_id}".strip(),
                    f"{lumen_product_name} {brand_name} {mfr_id} {color}".strip(),
                ]

                # PHASE 1: 2 Google tabs in parallel
                google_sem = asyncio.Semaphore(MAX_GOOGLE_TABS)

                async def _g(q):
                    async with google_sem:
                        return await google_search_tab(
                            context, q, mfr_id, lumen_url, lumen_img_url, color,
                            max_price_tabs=MAX_PRICE_TABS,
                        )

                results_per_query = await asyncio.gather(
                    *(_g(q) for q in queries[:MAX_GOOGLE_TABS])
                )

                all_price_urls = []
                for lst in results_per_query:
                    all_price_urls.extend(lst)

                # dedupe
                seen = set()
                deduped = []
                for url, prices in all_price_urls:
                    if url not in seen:
                        seen.add(url)
                        deduped.append((url, prices))

                print(f"[row] {len(deduped)} price URL(s) collected")
                return mfr_id, deduped

        # Process rows sequentially (change MAX_CONCURRENT_ROWS for batch parallelism)
        for _, row in df.iterrows():
            mfr_id, urls = await process_row(row)
            # if urls:
            #     out_path = f"price_urls_{mfr_id}.xlsx"
            #     save_price_urls(out_path, mfr_id, [u for u, _ in urls])

        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())