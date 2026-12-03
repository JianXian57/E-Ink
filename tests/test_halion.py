"""Halion offline contract, privacy, failure isolation and legacy-schema tests."""
from contextlib import nullcontext, redirect_stdout
import copy
from decimal import Decimal
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from jsonschema import Draft202012Validator, FormatChecker
from collectors import halion_collector as halion
from dashboard.dashboard_data import ROOT, merge_sources, normalize_provider
from renderer.render_dashboard import render_dashboard
from tests.test_dashboard import NOW, FIXTURES, snapshot_document


def raw_result():
    return {"type": "balance", "status": "ok", "updated_at": NOW.isoformat(),
            "collected_at": NOW.isoformat(), "available_balance": "28.31456557", "currency": "USD",
            "source": "web_api", "currency_source": "verified_frontend_wallet_contract",
            "balance_kind": "account_wallet", "dashboard_verified": True}


class HalionParsingTests(unittest.TestCase):
    def test_decimal_precision_zero_and_debt(self):
        for value in ("28.31456557", "0", "-0.12345678", "0.123456789123456789"):
            parsed = halion.parse_balance('{"code":0,"data":{"balance":' + value + '}}')
            self.assertEqual(Decimal(parsed["available_balance"]), Decimal(value))
            self.assertEqual(parsed["currency"], "USD")
            self.assertEqual(parsed["currency_source"], "verified_frontend_wallet_contract")

    def test_only_account_balance_no_key_quota_or_spend_substitution(self):
        for text in ('{"data":{"quota":100}}', '{"data":{"used_quota":10}}', '{"data":{"total_spent":2}}',
                     '{"code":401,"data":{"balance":99}}', '{"data":{"balance":null}}',
                     '{"data":{"balance":true}}', '{"data":{"balance":"NaN"}}',
                     '{"data":{"balance":"Infinity"}}', 'not json', '[]'):
            with self.subTest(text=text):
                self.assertIsNone(halion.parse_balance(text))

    def test_privacy_and_explicit_currency_preserved(self):
        text = json.dumps({"data": {"balance": "1.23456789", "currency": "EUR", "token": "PRIVATE_CANARY",
                                    "id": "PRIVATE_CANARY", "email": "PRIVATE_CANARY"}})
        parsed = halion.parse_balance(text)
        self.assertEqual(parsed["currency"], "EUR")
        self.assertEqual(parsed["currency_source"], "api")
        self.assertNotIn("PRIVATE_CANARY", json.dumps(parsed))

    def test_dom_verification_and_currency_mismatch(self):
        parsed = halion.parse_balance('{"data":{"balance":28.31456557}}')
        self.assertTrue(halion.balance_matches(parsed, halion.parse_dom_balance("余额\n$28.31\n可用")))
        self.assertFalse(halion.balance_matches(parsed, halion.parse_dom_balance("¥28.31")))
        self.assertFalse(halion.balance_matches(parsed, halion.parse_dom_balance("$57.19")))
        self.assertFalse(halion.balance_matches(parsed, None))

    def test_http_fallback_same_origin_no_redirect_or_model_key(self):
        page = SimpleNamespace(url=halion.DASHBOARD_URL, evaluate=Mock(return_value="TEST_WEB_SESSION_CANARY"))
        response = SimpleNamespace(status=200, text=lambda: '{"data":{"balance":28.31456557}}')
        context = SimpleNamespace(request=SimpleNamespace(get=Mock(return_value=response)))
        parsed, status = halion.read_api_once(context, page)
        self.assertEqual((parsed["available_balance"], status), ("28.31456557", 200))
        args, kwargs = context.request.get.call_args
        self.assertEqual(args, (halion.BALANCE_URL,))
        self.assertEqual(kwargs["max_redirects"], 0)
        context.request.get.reset_mock()
        page.evaluate.return_value = "sk-model-call-key"
        self.assertEqual(halion.read_api_once(context, page), (None, 401))
        page.url = "https://unrelated.example/dashboard"
        self.assertEqual(halion.read_api_once(context, page), (None, 401))
        context.request.get.assert_not_called()


class HalionBrowserTests(unittest.TestCase):
    def test_missing_profile_and_wrong_account_do_not_open_browser(self):
        with TemporaryDirectory() as folder, patch.object(halion, "PROFILE_DIR", Path(folder) / "missing"), patch("core.runtime_checks.require_user_context"), patch("playwright.sync_api.sync_playwright") as browser:
            result = halion.collect()
            self.assertEqual(result["status"], "auth_required")
            self.assertIsNone(result["available_balance"])
            browser.assert_not_called()
        with patch("core.runtime_checks.require_user_context", side_effect=RuntimeError("wrong account")), patch("playwright.sync_api.sync_playwright") as browser:
            result = halion.collect()
            self.assertEqual(result["status"], "error")
            browser.assert_not_called()

    def simulated(self, status=200, *, verified=True):
        class Page:
            url = halion.DASHBOARD_URL
            def on(self, event, callback): self.callback = callback
            def goto(self, *args, **kwargs):
                if status in (401, 403): self.url = halion.ORIGIN + "/auth/login"
                self.callback(SimpleNamespace(url=halion.BALANCE_URL, request=SimpleNamespace(method="GET"),
                    status=status, text=lambda: '{"code":0,"data":{"balance":28.31456557,"email":"PRIVATE_CANARY"}}'))
            def wait_for_timeout(self, *args): pass
        context = SimpleNamespace(pages=[Page()], close=Mock(), request=Mock())
        manager = Mock()
        manager.__enter__ = Mock(return_value=SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=Mock(return_value=context))))
        manager.__exit__ = Mock(return_value=False)
        displayed = {"symbol": "$", "amount": "28.31" if verified else "0.00"}
        with TemporaryDirectory() as folder, patch.object(halion, "PROFILE_DIR", Path(folder)), patch.object(halion, "QUERY_TIMEOUT_SECONDS", 0), patch.object(halion, "profile_lock", return_value=nullcontext()), patch("core.runtime_checks.require_user_context"), patch("core.runtime_checks.require_profile_idle"), patch("playwright.sync_api.sync_playwright", return_value=manager), patch.object(halion, "read_dom", return_value=displayed):
            result = halion.collect()
        context.close.assert_called_once()
        context.request.get.assert_not_called()  # Reuse natural response, no duplicate wallet GET.
        self.assertNotIn("PRIVATE_CANARY", json.dumps(result))
        return result

    def test_success_reuses_normal_response_and_checks_dom(self):
        result = self.simulated()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["available_balance"], "28.31456557")
        self.assertEqual(result["dashboard_balance"], "$28.31")
        self.assertTrue(result["dashboard_verified"])

    def test_expired_session_and_failed_dom_check_publish_null(self):
        for status in (401, 403):
            result = self.simulated(status)
            self.assertEqual(result["status"], "auth_required")
            self.assertIsNone(result["updated_at"])
            self.assertIsNone(result["available_balance"])
        result = self.simulated(verified=False)
        self.assertEqual(result["status"], "error")
        self.assertIsNone(result["available_balance"])


class HalionIntegrationTests(unittest.TestCase):
    def validator(self):
        return Draft202012Validator(json.loads((ROOT / "schemas/dashboard.schema.json").read_text(encoding="utf-8")), format_checker=FormatChecker())

    def test_optional_schema_keeps_old_documents_valid_and_adds_halion(self):
        old = snapshot_document()
        self.validator().validate(old)
        self.assertEqual(old["schema_version"], "1.2.0")
        with TemporaryDirectory() as folder:
            usage = json.loads((FIXTURES / "handoff_ai_usage.json").read_text(encoding="utf-8"))
            usage["providers"]["halion"] = raw_result()
            path = Path(folder) / "usage.json"
            path.write_text(json.dumps(usage), encoding="utf-8")
            doc = merge_sources(FIXTURES / "handoff_codex_quota.json", path, Path(folder) / "none.json", now=NOW, stale_hours=72)
        self.validator().validate(doc)
        self.assertEqual(doc["schema_version"], "1.2.0")
        for key, value in old["providers"].items():
            if key in doc['providers']:
                self.assertEqual(doc["providers"][key], value)
        self.assertNotIn('joyagent',doc['providers'])
        self.assertNotIn('volcengine_agent_plan',doc['providers'])
        self.assertEqual(doc["providers"]["halion"]["available_balance"], "28.31456557")

    def test_failure_zero_staleness_and_secrets(self):
        raw = raw_result()
        raw.update(api_key="PRIVATE_CANARY", cookie="PRIVATE_CANARY", token="PRIVATE_CANARY")
        normalized = normalize_provider("halion", raw, now=NOW)
        self.assertNotIn("PRIVATE_CANARY", json.dumps(normalized))
        raw["available_balance"] = "0"
        self.assertEqual(normalize_provider("halion", raw, now=NOW)["available_balance"], "0")
        raw["status"], raw["updated_at"] = "auth_required", None
        failed = normalize_provider("halion", raw, now=NOW)
        self.assertIsNone(failed["available_balance"])
        self.assertEqual(failed["collected_at"], NOW.isoformat())
        raw = raw_result()
        raw["dashboard_verified"] = False
        self.assertIsNone(normalize_provider("halion", raw, now=NOW)["available_balance"])
        from datetime import timedelta
        stale = normalize_provider("halion", raw_result(), now=NOW + timedelta(hours=7))
        self.assertEqual((stale["status"], stale["freshness"]), ("stale", "stale"))

    def test_claude_source_balance_and_failure_leave_other_panels_intact(self):
        doc = snapshot_document()
        doc["providers"]["halion"] = normalize_provider("halion", raw_result(), now=NOW)
        doc["schema_version"] = "1.1.0"
        self.validator().validate(doc)
        image, bounds = render_dashboard(doc, now=NOW)
        texts = [row["text"] for row in bounds]
        self.assertIn("Halion", texts)
        self.assertIn("¥28.31", texts)
        self.assertIn("API 4", texts)
        self.assertIn("API 3", texts)
        self.assertEqual(next(row for row in bounds if row['text']=='Halion')['box'][0], 255)
        self.assertEqual(image.size, (400, 300))
        self.assertEqual(len(image.getcolors(4)), 3)
        for status in ("auth_required", "error"):
            failed = copy.deepcopy(doc)
            failed["providers"]["halion"] = normalize_provider("halion", {**raw_result(), "status": status}, now=NOW)
            self.validator().validate(failed)
            _, new_bounds = render_dashboard(failed, now=NOW)
            self.assertNotIn("¥28.31", [row["text"] for row in new_bounds])
        for row in bounds:
            a, b, c, d = row["box"]
            x, y, z, w = row["ink"]
            self.assertTrue(a <= x <= z <= c and b <= y <= w <= d)

    def test_single_provider_batch_preserves_all_other_raw_platforms(self):
        from collectors import collect_all
        with TemporaryDirectory() as folder:
            path = Path(folder) / "usage.json"
            original = json.loads((FIXTURES / "handoff_ai_usage.json").read_text(encoding="utf-8"))
            path.write_text(json.dumps(original), encoding="utf-8")
            with patch("collectors.halion_collector.collect", return_value=raw_result()), patch("collectors.deepseek_collector.collect", side_effect=AssertionError("Do not query other platforms")), patch("collectors.joyagent_collector.collect", side_effect=AssertionError("Do not query other platforms")), patch("collectors.volcengine_collector.collect", side_effect=AssertionError("Do not query other platforms")), patch("collectors.common.load_env_file", return_value=None), patch("collectors.common.setup_logging"), redirect_stdout(io.StringIO()):
                self.assertEqual(collect_all.main(["--provider", "halion", "--output", str(path)]), 0)
            result = json.loads(path.read_text(encoding="utf-8"))
            for key, value in original["providers"].items():
                self.assertEqual(result["providers"][key], value)
            self.assertEqual(result["providers"]["halion"], raw_result())


if __name__ == "__main__":
    unittest.main()
