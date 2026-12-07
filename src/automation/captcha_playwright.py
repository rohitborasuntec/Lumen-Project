#!/usr/bin/env python3
"""
captcha_playwright.py
---------------------
Playwright-native reCAPTCHA solver using 2Captcha.
"""

from __future__ import annotations

import asyncio
import os
import random
from typing import Callable, Optional
from dotenv import load_dotenv

load_dotenv()
from playwright.async_api import Page
from twocaptcha import TwoCaptcha

# --------------------------------------------------------------------------- JS
EXTRACT_TOKENS_JS = r"""
() => {
    let sitekey = null, data_s = null;

    const skEl = document.querySelector('[data-sitekey]');
    if (skEl) sitekey = skEl.getAttribute('data-sitekey');
    const dsEl = document.querySelector('[data-s]');
    if (dsEl) data_s = dsEl.getAttribute('data-s');

    const iframe = document.querySelector('iframe[src*="recaptcha"]');
    if (iframe) {
        if (!sitekey) {
            const mk = iframe.src.match(/[?&]k=([^&]+)/);
            if (mk) sitekey = decodeURIComponent(mk[1]);
        }
        if (!data_s) {
            const ms = iframe.src.match(/[?&]s=([^&]+)/);
            if (ms) data_s = ms[1];
        }
    }

    if (!data_s) {
        for (const s of document.querySelectorAll('script')) {
            const m = s.textContent.match(/data-s["']?\s*[:=]\s*["']([^"']+)["']/);
            if (m) { data_s = m[1]; break; }
        }
    }
    return { sitekey, data_s };
}
"""

INJECT_TOKEN_JS = r"""
(token) => {
    let el = document.getElementById('g-recaptcha-response');
    if (!el) {
        el = document.createElement('textarea');
        el.id = 'g-recaptcha-response';
        el.name = 'g-recaptcha-response';
        el.style.display = 'none';
        document.body.appendChild(el);
    }
    el.value = token;
    el.innerHTML = token;
    el.dispatchEvent(new Event('input',  { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
}
"""

GET_CALLBACK_JS = r"""
() => {
    const el = document.querySelector('[data-callback]');
    return el ? el.getAttribute('data-callback') : null;
}
"""

DETECT_CAPTCHA_JS = r"""
() => {
    const vis = (el) => {
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
    };

    // Google /sorry/ page
    if (document.querySelector('form#captcha-form')) return true;

    // A VISIBLE challenge iframe. The v3 / invisible badge is also a visible iframe
    // (size=invisible), so it must not count; otherwise every site that loads
    // reCAPTCHA looks "blocked".
    for (const f of document.querySelectorAll('iframe[src*="recaptcha"]')) {
        const src = f.src || '';
        if (src.includes('size=invisible')) continue;
        if (!vis(f)) continue;
        if (src.includes('/bframe')) return true;
        if (f.getBoundingClientRect().width >= 200) return true;
    }

    // Text markers only count on short, interstitial-sized pages. A product page that
    // mentions 'verify you are human' in a footer or form is not a challenge.
    const body = (document.body && document.body.innerText || '');
    if (body.length > 2000) return false;
    const low = body.slice(0, 4000).toLowerCase();
    return (
        low.includes('unusual traffic') ||
        low.includes('solve the captcha') ||
        low.includes('are you a robot') ||
        low.includes('verify you are human')
    );
}
"""


# Helper JS to detect CAPTCHA type and extract parameters
DETECT_AND_EXTRACT_JS = """
() => {
    // 1. Check for Cloudflare Turnstile
    const cfEl = document.querySelector('.cf-turnstile, [data-sitekey^="0x"]');
    if (cfEl) {
        return {
            type: 'turnstile',
            sitekey: cfEl.getAttribute('data-sitekey'),
            data_s: null,
            cdata: cfEl.getAttribute('data-cdata') || null,
            action: cfEl.getAttribute('data-action') || null
        };
    }

    // 2. Fallback to reCAPTCHA detection
    const recaptchaEl = document.querySelector('.g-recaptcha, [data-sitekey]');
    if (recaptchaEl) {
        return {
            type: 'recaptcha',
            sitekey: recaptchaEl.getAttribute('data-sitekey'),
            data_s: recaptchaEl.getAttribute('data-s') || null,
            cdata: null,
            action: null
        };
    }

    return { type: null, sitekey: null, data_s: null, cdata: null, action: null };
}
"""

async def solve_captcha_playwright(
    page: Page,
    api_key: Optional[str] = None,
    *,
    max_retries: int = 3,
    retry_delay: int = 3,
    reload_on_unsolvable: bool = True,
    log: Callable[..., None] = print,
) -> Optional[str]:
    """Detect and solve Cloudflare Turnstile or reCAPTCHA on the current Playwright page."""
    api_key = api_key or os.environ.get("APIKEY_2CAPTCHA")
    if not api_key:
        raise ValueError(
            "2Captcha API key missing. Pass api_key= or set APIKEY_2CAPTCHA."
        )

    solver = TwoCaptcha(api_key)

    async def _extract_tokens() -> dict:
        try:
            # Merge with your existing EXTRACT_TOKENS_JS if it handles iframe/script parsing
            return await page.evaluate(DETECT_AND_EXTRACT_JS)
        except Exception as exc:
            log("[captcha] token extraction failed: %s", exc)
            return {"type": None, "sitekey": None, "data_s": None}

    tokens = await _extract_tokens()
    captcha_type = tokens.get("type")
    sitekey = tokens.get("sitekey")
    data_s = tokens.get("data_s")

    if not sitekey:
        log("[captcha] No supported CAPTCHA (Turnstile or reCAPTCHA) found on this page.")
        return None

    log("[captcha] Detected %s | Found sitekey: %s", captcha_type.upper(), sitekey)
    if data_s:
        log("[captcha] Found data-s: %s...", data_s[:20])

    url = page.url
    token: Optional[str] = None

    for attempt in range(1, max_retries + 1):
        try:
            log("[captcha] Attempt %s/%s (%s)...", attempt, max_retries, captcha_type)
            
            if captcha_type == "turnstile":
                params = {"sitekey": sitekey, "url": url}
                if tokens.get("cdata"):
                    params["data"] = tokens["cdata"]
                if tokens.get("action"):
                    params["action"] = tokens["action"]
                
                result = await asyncio.to_thread(solver.turnstile, **params)
            else:
                params = {"sitekey": sitekey, "url": url}
                if data_s:
                    params["datas"] = data_s
                
                result = await asyncio.to_thread(solver.recaptcha, **params)

            token = result["code"]
            log("[captcha] Solved successfully.")
            break

        except Exception as exc:
            msg = str(exc)
            log("[captcha] Attempt %s failed: %s", attempt, msg[:120])

            is_unsolvable = "ERROR_CAPTCHA_UNSOLVABLE" in msg
            is_transient = any(
                k in msg for k in (
                    "cannot recognize response",
                    "ERROR_NO_SLOT_AVAILABLE",
                    "ERROR_RECAPTCHA_TIMEOUT",
                    "ERROR_CAPTCHA_TIMEOUT",
                )
            )

            if attempt >= max_retries:
                log("[captcha] Giving up after %s attempts.", max_retries)
                return None

            if is_unsolvable and reload_on_unsolvable:
                log("[captcha] Unsolvable challenge; reloading for fresh parameters...")
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=30000)
                    await asyncio.sleep(random.uniform(1, 3))
                except Exception as refresh_exc:
                    log("[captcha] Refresh failed: %s", refresh_exc)

                tokens = await _extract_tokens()
                captcha_type = tokens.get("type")
                sitekey = tokens.get("sitekey")
                data_s = tokens.get("data_s")
                url = page.url
                if not sitekey:
                    log("[captcha] sitekey gone after reload; aborting.")
                    return None

            elif is_transient:
                log("[captcha] Transient error; sleeping %ss.", retry_delay)
                await asyncio.sleep(retry_delay)

            else:
                log("[captcha] Fatal error: %s", msg)
                return None

    if not token:
        log("[captcha] Failed to obtain token after retries.")
        return None

    # ---------- inject token ----------
    try:
        if captcha_type == "turnstile":
            await _inject_turnstile_token(page, token, log)
        else:
            await _inject_recaptcha_token(page, token, log)

    except Exception as exc:
        log("[captcha] Token injection failed: %s", exc)
        return None

    return token


async def _inject_turnstile_token(page: Page, token: str, log: Callable[..., None]) -> None:
    """Inject solved Turnstile token and submit/trigger callback."""
    log("[captcha] Injecting Cloudflare Turnstile token...")
    submitted = await page.evaluate(
        """(token) => {
            // Set standard Turnstile response input(s)
            const inputs = document.querySelectorAll('input[name="cf-turnstile-response"], input[name="g-recaptcha-response"]');
            inputs.forEach(input => { input.value = token; });

            // Trigger data-callback if defined on the widget
            const widget = document.querySelector('.cf-turnstile, [data-sitekey^="0x"]');
            const cbName = widget ? widget.getAttribute('data-callback') : null;
            if (cbName && typeof window[cbName] === 'function') {
                window[cbName](token);
                return 'callback';
            }

            // Fallback: submit parent form if available
            const form = widget ? widget.closest('form') : null;
            if (form) {
                form.submit();
                return 'form';
            }
            return 'none';
        }""",
        token,
    )
    log("[captcha] Turnstile injection action: %s", submitted)


async def _inject_recaptcha_token(page: Page, token: str, log: Callable[..., None]) -> None:
    """Your original reCAPTCHA injection and submission logic."""
    await page.evaluate(INJECT_TOKEN_JS, token)

    callback = await page.evaluate(GET_CALLBACK_JS)
    if callback:
        try:
            exists = await page.evaluate(f"typeof window['{callback}'] === 'function'")
            if exists:
                await page.evaluate(f"(token) => window['{callback}'](token)", token)
            else:
                log(f"[captcha] Callback '{callback}' not found on window, skipping.")
        except Exception as exc:
            log(f"[captcha] Callback '{callback}' failed: {exc}")

    log("[captcha] Attempting to submit the CAPTCHA form directly...")
    submitted = await page.evaluate("""
        () => {
            const form = document.querySelector('form#captcha-form');
            if (form) {
                let input = document.querySelector('input[name="g-recaptcha-response"]');
                if (!input) {
                    input = document.createElement('input');
                    input.type = 'hidden';
                    input.name = 'g-recaptcha-response';
                    form.appendChild(input);
                }
                input.value = document.getElementById('g-recaptcha-response').value;
                form.submit();
                return true;
            }
            return false;
        }
    """)

    if submitted:
        log("[captcha] Form submitted. Waiting for navigation...")

    try:
        await page.wait_for_url(
            lambda url: "/sorry/" not in url,
            timeout=15000
        )
        log("[captcha] Redirected successfully.")
    except Exception:
        log("[captcha] Still on /sorry/ page after 15s. The token may have been rejected.")

async def is_captcha_page(page: Page) -> bool:
    """Detect a Google /sorry/ interstitial or any visible reCAPTCHA."""
    try:
        if "/sorry/" in page.url:
            return True
        return bool(await page.evaluate(DETECT_CAPTCHA_JS))
    except Exception:
        return False