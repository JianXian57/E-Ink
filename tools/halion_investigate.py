"""Observe only Halion's normal page traffic; never export authentication data."""
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from collectors.common import iso_now
from core.runtime_checks import require_user_context, require_profile_idle, require_decryptable_profile
from collectors.halion_collector import profile_lock

ORIGIN = "https://halion.asia"
PROFILE = ROOT / "data/halion_profile"
REPORT = ROOT / "output/halion_investigation.json"


def balance_fields(value, path="", depth=0):
    if depth > 5 or not isinstance(value, dict):
        return []
    result = []
    for key, item in value.items():
        # No generic response/body/storage dump: only money semantics and values.
        if not isinstance(key, str):
            continue
        name = path + "." + key if path else key
        if re.fullmatch(r"(?i)(?:balance|available_balance|wallet_balance|currency|currency_code|total_spent|total_used|used_quota|quota)", key):
            if item is None or type(item) in (int, float) or isinstance(item, str) and (
                    re.fullmatch(r"-?\d+(?:\.\d+)?", item) or re.fullmatch(r"[A-Z]{3}", item)):
                result.append({"field": name, "value": item})
        if isinstance(item, dict) and key not in {"headers", "cookies", "tokens"}:
            result.extend(balance_fields(item, name, depth + 1))
    return result


def main():
    require_user_context()
    from playwright.sync_api import sync_playwright
    report = {"started_at": iso_now(), "status": "waiting_for_manual_login", "requests": [], "balance_candidates": [],
              "credential_values_exported": False, "profile": "data/halion_profile"}
    PROFILE.mkdir(parents=True, exist_ok=True)
    with profile_lock(), sync_playwright() as playwright:
        require_profile_idle(PROFILE)
        if (PROFILE / "Local State").is_file():
            require_decryptable_profile(PROFILE)
        context = playwright.chromium.launch_persistent_context(str(PROFILE), channel="chrome", headless=False,
                                                                viewport={"width": 1280, "height": 900})
        page = context.pages[0] if context.pages else context.new_page()

        def response_seen(response):
            request, parsed = response.request, urlsplit(response.url)
            if parsed.scheme != "https" or parsed.netloc != "halion.asia" or request.resource_type not in {"fetch", "xhr"}:
                return
            headers = request.headers
            item = {"path": parsed.path, "method": request.method, "http_status": response.status,
                    "authorization_header_present": "authorization" in headers,
                    "cookie_header_present": "cookie" in headers}
            if item not in report["requests"]:
                report["requests"].append(item)
            if "json" not in response.headers.get("content-type", "") or response.status != 200:
                return
            try:
                fields = balance_fields(response.json())
            except Exception:
                return
            if fields:
                candidate = {**item, "fields": fields}
                if candidate not in report["balance_candidates"]:
                    report["balance_candidates"].append(candidate)

        page.on("response", response_seen)
        try:
            page.goto(ORIGIN + "/dashboard", wait_until="domcontentloaded", timeout=45000)
            print("Halion browser opened; complete login/verification manually if requested. No account writes are automated.", flush=True)
            deadline, ready_at = time.monotonic() + 900, None
            while time.monotonic() < deadline:
                page.wait_for_timeout(1000)
                path = urlsplit(page.url).path
                if report["balance_candidates"] and path.startswith("/dashboard"):
                    ready_at = ready_at or time.monotonic()
                    if time.monotonic() - ready_at > 5:
                        break
            text = page.locator("body").inner_text(timeout=10000)
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            report["dom_balance_labels"] = []
            for index, line in enumerate(lines):
                if re.search(r"余额|钱包|balance", line, re.I):
                    # Labels and amount-shaped lines only; omit profile/email etc.
                    labels = re.findall(r"账户余额|可用余额|钱包余额|余额|wallet balance|account balance|balance", line, re.I)
                    amounts = re.findall(r"[$¥￥€£]\s*-?\d[\d,]*(?:\.\d+)?", line)
                    if index + 1 < len(lines) and re.fullmatch(r"[$¥￥€£]?\s*-?\d[\d,]*(?:\.\d+)?(?:\s*[A-Z]{3})?", lines[index + 1]):
                        amounts.append(lines[index + 1])
                    report["dom_balance_labels"].append({"labels": labels, "amounts": amounts})
            report["final_path"] = urlsplit(page.url).path
            report["status"] = "observed_balance_candidates" if report["balance_candidates"] else "auth_required"
        except Exception as exc:
            report["status"], report["error_type"] = "investigation_incomplete", type(exc).__name__
        finally:
            report["finished_at"] = iso_now()
            REPORT.parent.mkdir(parents=True, exist_ok=True)
            REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            context.close()
    print("Halion investigation:", report["status"], "report:", REPORT, flush=True)


if __name__ == "__main__":
    main()
