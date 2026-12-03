"""Halion's private, read-only wallet API using a dedicated browser login session.

Observed GET /api/v1/auth/me -> data.balance. This is NOT /v1/usage and NOT a
model API key. Wallet USD is verified from Halion's wallet/recharge frontend
contract; the API currently omits currency. No exchange-rate calculation.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from .common import (DATA_DIR, STATUS_OK, STATUS_ERROR, STATUS_AUTH_REQUIRED,
                     STATUS_NOT_INSTALLED, iso_now, make_provider_result, register_secret)

ORIGIN = "https://halion.asia"
DASHBOARD_URL = ORIGIN + "/dashboard"
BALANCE_URL = ORIGIN + "/api/v1/auth/me"
PROFILE_DIR = DATA_DIR / "halion_profile"
PAGE_TIMEOUT_MS = 45000
QUERY_TIMEOUT_SECONDS = 15
LOGIN_TIMEOUT_SECONDS = 300


def parse_balance(text):
    """Parse exact JSON number lexemes; export no account identity or token."""
    try:
        payload = json.loads(text, parse_float=Decimal)
        if not isinstance(payload, dict) or payload.get("code", 0) != 0:
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        value = data.get("balance")
        if isinstance(value, bool) or value is None or not isinstance(value, (str, int, Decimal)):
            return None
        amount = Decimal(str(value))
        if not amount.is_finite():
            return None
        currency = data.get("currency")
        if currency is None:
            currency, basis = "USD", "verified_frontend_wallet_contract"
        elif isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency):
            basis = "api"
        else:
            return None
        return {"available_balance": format(amount, "f"), "currency": currency, "currency_source": basis}
    except (ValueError, TypeError, InvalidOperation):
        return None


def parse_dom_balance(text):
    match = re.search(r"([$¥￥€£])\s*(-?\d[\d,]*(?:\.\d+)?)", text)
    if not match:
        return None
    try:
        value = Decimal(match[2].replace(",", ""))
        return {"symbol": match[1], "amount": format(value, "f")} if value.is_finite() else None
    except InvalidOperation:
        return None


def balance_matches(parsed, displayed):
    if parsed is None or displayed is None:
        return False
    symbol = {"USD": "$", "CNY": "¥", "EUR": "€", "GBP": "£"}.get(parsed["currency"])
    if displayed["symbol"].replace("￥", "¥") != symbol:
        return False
    try:
        return Decimal(parsed["available_balance"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal(displayed["amount"])
    except InvalidOperation:
        return False


@contextmanager
def profile_lock():
    """Serialize Halion only; never use another platform's profile or lock."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with (DATA_DIR / ".halion_query.lock").open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def read_dom(page):
    labels = page.get_by_text(re.compile(r"^(?:余额|Balance|Account balance)$", re.I))
    for index in range(min(labels.count(), 3)):
        parsed = parse_dom_balance(labels.nth(index).locator("xpath=..").inner_text(timeout=3000))
        if parsed is not None:
            return parsed
    return None


def read_api_once(context, page):
    """Fallback HTTP client: same-origin web token in memory, never model key."""
    if urlsplit(page.url).scheme != "https" or urlsplit(page.url).netloc != "halion.asia":
        return None, 401
    token = page.evaluate("() => localStorage.getItem('auth_token')")
    if not isinstance(token, str) or not token or token.startswith("sk-"):
        return None, 401
    register_secret(token)
    response = context.request.get(BALANCE_URL, headers={"Authorization": "Bearer " + token},
                                   timeout=15000, max_redirects=0)
    return (parse_balance(response.text()) if response.status == 200 else None), response.status


def collect(*, interactive_login=False):
    result = make_provider_result("balance", STATUS_ERROR)
    result.update(available_balance=None, currency=None, currency_source=None, balance_kind="account_wallet",
                  source="web_api", source_url=BALANCE_URL, auth_method="browser_session",
                  dashboard_verified=False, dashboard_balance=None, collected_at=iso_now())
    try:
        from core.runtime_checks import require_user_context, require_decryptable_profile, require_profile_idle
        require_user_context()  # Wrong Windows identity must never open the login profile.
        from playwright.sync_api import sync_playwright
    except ImportError:
        result.update(status=STATUS_NOT_INSTALLED, error_detail="Playwright is not installed")
        return result
    except RuntimeError:
        result.update(error_detail="Run Halion collection as the signed-in Windows user; profile was not opened")
        return result
    if not PROFILE_DIR.is_dir() and not interactive_login:
        result.update(status=STATUS_AUTH_REQUIRED, error_detail="Run python -m collectors.collect_all --halion-login and log in manually")
        return result
    try:
        with profile_lock():
            if (PROFILE_DIR / "Local State").is_file():
                require_decryptable_profile(PROFILE_DIR)
            require_profile_idle(PROFILE_DIR)
            with sync_playwright() as playwright:
                context = playwright.chromium.launch_persistent_context(
                    str(PROFILE_DIR), channel="chrome", headless=not interactive_login,
                    viewport={"width": 1280, "height": 900})
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    observed = {"parsed": None, "http_status": None, "received_at": None}

                    def received(response):
                        # Listen to the real wallet GET, never key/quota/usage responses.
                        if response.url != BALANCE_URL or response.request.method != "GET":
                            return
                        observed["http_status"] = response.status
                        observed["received_at"] = iso_now()
                        if response.status == 200:
                            try:
                                observed["parsed"] = parse_balance(response.text())
                            except Exception:
                                observed["parsed"] = None

                    page.on("response", received)
                    page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                    deadline = time.monotonic() + (LOGIN_TIMEOUT_SECONDS if interactive_login else QUERY_TIMEOUT_SECONDS)
                    while time.monotonic() < deadline:
                        page.wait_for_timeout(250)
                        if observed["parsed"] is not None:
                            break
                        if not interactive_login and ("/login" in urlsplit(page.url).path or observed["http_status"] in (401, 403)):
                            break
                    if observed["parsed"] is None and "/dashboard" == urlsplit(page.url).path and observed["http_status"] is None:
                        observed["parsed"], observed["http_status"] = read_api_once(context, page)
                        observed["received_at"] = iso_now()
                    parsed = observed["parsed"]
                    if parsed is None:
                        if "/login" in urlsplit(page.url).path or observed["http_status"] in (401, 403):
                            result.update(status=STATUS_AUTH_REQUIRED, error_detail="Halion session expired; log in manually with --halion-login")
                        else:
                            result["error_detail"] = "Wallet API unavailable or response structure changed; no balance published"
                        return result
                    # Let the reactive UI consume exactly the response we observed.
                    displayed = None
                    for _ in range(12):
                        page.wait_for_timeout(250)
                        displayed = read_dom(page)
                        if balance_matches(parsed, displayed):
                            break
                    if not balance_matches(parsed, displayed):
                        result["error_detail"] = "Wallet API and Dashboard display could not be verified; no balance published"
                        return result
                    result.update(parsed)
                    result.update(status=STATUS_OK, updated_at=observed["received_at"],
                                  collected_at=observed["received_at"], error_detail=None,
                                  dashboard_verified=True,
                                  dashboard_balance=displayed["symbol"] + displayed["amount"])
                    return result
                finally:
                    context.close()  # Normal close persists this dedicated login, no cookie cleanup.
    except Exception as exc:
        result["error_detail"] = "Halion browser/query failed (" + type(exc).__name__ + "); existing login data was not restored or cleared"
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--login", action="store_true")
    args = parser.parse_args()
    result = collect(interactive_login=args.login)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == STATUS_OK else 1


if __name__ == "__main__":
    raise SystemExit(main())
