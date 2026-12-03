"""Offline integration and rendering tests. No collector/network calls."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from jsonschema import Draft202012Validator, FormatChecker
from PIL import Image

from dashboard.dashboard_data import ROOT, PROVIDERS, atomic_json, fingerprint, merge_sources, normalize_provider, timestamp
from renderer.calendar_utils import month_rows
from renderer.config import RenderConfig
from renderer.formatting import local_time, money, percentage, points
from renderer.render_dashboard import render_dashboard
from zoneinfo import ZoneInfo

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime.fromisoformat("2026-11-04T17:16:35+08:00")


def snapshot_document():
    # ONLY this offline historical-layout preview extends freshness to 72h.
    from core.provider_registry import load_registry
    registry = {k:{**v, 'enabled':True} for k,v in load_registry().items()
                if k in {'codex','deepseek','joyagent','volcengine_agent_plan'}}
    return merge_sources(FIXTURES / "handoff_codex_quota.json", FIXTURES / "handoff_ai_usage.json",
                         FIXTURES / "no_attempts.json", now=NOW, stale_hours=72, registry=registry)


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.validator = Draft202012Validator(
            json.loads((ROOT / "schemas/dashboard.schema.json").read_text(encoding="utf-8")),
            format_checker=FormatChecker())
        cls.doc = snapshot_document()

    def test_original_snapshots_and_schema(self):
        self.validator.validate(self.doc)
        providers = self.doc["providers"]
        self.assertEqual(providers["codex"]["periods"]["5h"]["remaining_percent"], 0)
        self.assertEqual(providers["codex"]["periods"]["weekly"]["remaining_percent"], 31)
        self.assertEqual(providers["codex"]["reset_credits"], 3)
        self.assertEqual(providers["deepseek"]["available_balance"], "12.34")
        self.assertEqual(providers["joyagent"]["available_points"], "123456.7")
        self.assertEqual(providers["joyagent"]["expires_at"], "2027-08-19T23:59:59+08:00")
        p = providers["volcengine_agent_plan"]["periods"]["5h"]
        self.assertEqual(p["used"], "480.125")
        self.assertEqual(p["total"], "2000")
        self.assertEqual(p["used_percent"], 24.00625)
        for provider in providers.values():
            self.assertIsNone(provider["data_updated_at"])

    def test_no_queries_during_merge_or_render(self):
        import unittest.mock as mock
        with mock.patch("subprocess.run", side_effect=AssertionError("Network/CLI forbidden")):
            image, _ = render_dashboard(snapshot_document(), now=NOW)
            self.assertEqual(image.size, (400, 300))

    def test_each_provider_failure_isolated(self):
        raw_usage = json.loads((FIXTURES / "handoff_ai_usage.json").read_text(encoding="utf-8"))
        raw_codex = json.loads((FIXTURES / "handoff_codex_quota.json").read_text(encoding="utf-8"))
        for key in PROVIDERS:
            with self.subTest(provider=key):
                raw = raw_codex if key == "codex" else raw_usage["providers"][key]
                normalized = normalize_provider(key, raw, {
                    "status": "error", "collected_at": NOW.isoformat(),
                    "source_fingerprint": fingerprint(raw), "error_code": "query_failed",
                }, now=NOW)
                doc = copy.deepcopy(self.doc)
                doc["providers"][key] = normalized
                self.validator.validate(doc)
                image, _ = render_dashboard(doc, now=NOW)
                self.assertEqual(image.size, (400, 300))
                if "periods" in normalized:
                    self.assertTrue(all(p["remaining_percent"] is None for p in normalized["periods"].values()))
                elif key == "deepseek":
                    self.assertIsNone(normalized["available_balance"])
                else:
                    self.assertIsNone(normalized["available_points"])

    def test_browser_query_does_not_copy_or_restore_existing_profile(self):
        from unittest.mock import patch
        from collectors.refresh_data import collect_existing
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "profile"
            profile.mkdir()
            state = profile / "test_cookie_state"
            state.write_text("existing_login", encoding="utf-8")

            with patch("collectors.joyagent_collector.get_profile_dir", return_value=str(profile)), \
                 patch("core.runtime_checks.require_user_context"), \
                 patch("core.runtime_checks.require_decryptable_profile"), \
                 patch("core.runtime_checks.require_profile_idle"), \
                 patch("collectors.collect_all._collect_one", return_value={"status": "error"}), \
                 patch("shutil.copytree", side_effect=AssertionError("Profile copying is forbidden")):
                self.assertEqual(collect_existing("joyagent")["status"], "error")
            self.assertEqual(state.read_text(encoding="utf-8"), "existing_login")

    def test_wrong_windows_identity_stops_refresh_before_query(self):
        from unittest.mock import patch
        from collectors.refresh_data import main
        with patch("core.runtime_checks.windows_username", return_value="CodexSandboxOffline"), \
             patch("sys.argv", ["refresh_data.py", "--provider", "codex"]), \
             patch("collectors.refresh_data.refresh_codex", side_effect=AssertionError("Must not query from the wrong account")):
            self.assertEqual(main(), 2)

    def test_browser_guard_failure_does_not_start_collector(self):
        from unittest.mock import patch
        from collectors.joyagent_collector import collect
        with patch("core.runtime_checks.require_user_context"), \
             patch("core.runtime_checks.require_decryptable_profile", side_effect=RuntimeError("Cannot decrypt profile")), \
             patch("collectors.joyagent_session.record_guard_failure"), \
             patch("collectors.joyagent_collector._collect_guarded", side_effect=AssertionError("Browser must not start")):
            self.assertEqual(collect()["status"], "error")

    def test_corrupt_or_missing_files_do_not_crash(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            broken = folder / "broken.json"
            broken.write_text("invalid JSON", encoding="utf-8")
            doc = merge_sources(broken, folder / "missing.json", folder / "attempts.json", now=NOW)
            self.validator.validate(doc)
            self.assertEqual(doc["providers"]["codex"]["status"], "invalid_data")
            self.assertNotIn('joyagent', doc['providers'])
            render_dashboard(doc, now=NOW)

    def test_sensitive_fields_never_exported(self):
        usage = json.loads((FIXTURES / "handoff_ai_usage.json").read_text(encoding="utf-8"))
        raw = usage["providers"]["deepseek"]
        secret = "SECRET_CANARY_API_KEY_COOKIE_TOKEN"
        raw.update({"api_key": secret, "cookie": secret, "error_detail": secret, "token": secret})
        result = normalize_provider("deepseek", raw, now=NOW, stale_hours=72)
        self.assertNotIn(secret, json.dumps(result))
        raw["currency"] = secret
        raw["total_balance"] = secret
        result = normalize_provider("deepseek", raw, now=NOW, stale_hours=72)
        self.assertNotIn(secret, json.dumps(result))
        self.assertIsNone(result["available_balance"])

    def test_unavailable_zero_and_invalid_numeric_values(self):
        raw = {"status": "ok", "updated_at": NOW.isoformat(), "currency": "CNY",
               "is_available": False, "total_balance": "19.01"}
        result = normalize_provider("deepseek", raw, now=NOW)
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["available_balance"])
        raw.update(is_available=True, total_balance="0.00")
        result = normalize_provider("deepseek", raw, now=NOW)
        self.assertEqual(result["available_balance"], "0.00")
        self.assertEqual(result["status"], "ok")
        for bad in (True, "NaN", "Infinity", {}, "sk-invalid"):
            raw["total_balance"] = bad
            result = normalize_provider("deepseek", raw, now=NOW)
            self.assertIsNone(result["available_balance"])
            self.validator.validate({**self.doc, "providers": {**self.doc["providers"], "deepseek": result}})

    def test_times_freshness_and_manual_new_source(self):
        raw = json.loads((FIXTURES / "handoff_codex_quota.json").read_text(encoding="utf-8"))
        stale = normalize_provider("codex", raw, now=NOW)
        self.assertEqual(stale["status"], "stale")
        image, texts = render_dashboard({**self.doc, "providers": {**self.doc["providers"], "codex": stale}}, now=NOW)
        self.assertNotIn("31%", [item["text"] for item in texts])
        attempt = {"status": "error", "source_fingerprint": fingerprint(raw), "collected_at": NOW.isoformat()}
        raw["collected_at_local"] = NOW.isoformat()
        self.assertEqual(normalize_provider("codex", raw, attempt, now=NOW)["status"], "ok")
        self.assertIsNone(timestamp("2026-11-04T17:16:35"))
        self.assertEqual(local_time("2026-11-04T23:30:00Z", ZoneInfo("Asia/Shanghai")).day, 5)

    def test_calendar_dates_and_six_week_layouts(self):
        self.assertEqual(month_rows(2026, 11)[0], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(NOW.weekday(), 2)
        self.assertEqual(len(month_rows(2026, 8)), 6)
        self.assertIn(29, sum(month_rows(2028, 2), []))
        # Exercise all month layouts, including six rows, without screenshots/API calls.
        for month in range(1, 13):
            render_dashboard(self.doc, now=NOW.replace(month=month, day=1))

    def test_display_rounding_and_units(self):
        self.assertEqual(percentage(68.65), "69%")
        self.assertEqual(percentage(70.5), "71%")
        self.assertEqual(percentage(0), "0%")
        self.assertEqual(points("299392.4"), "299.4K")
        self.assertEqual(points("999950"), "1M")
        self.assertEqual(points("999.99"), "1K")
        self.assertEqual(points(0), "0")
        self.assertEqual(money("19.005", "CNY"), "¥19.01")
        self.assertEqual(money("19.01", "USD"), "$19.01")
        self.assertEqual(money(None, "CNY"), "--")

    def test_full_preview_palette_glyphs_and_layout_bounds(self):
        image, texts = render_dashboard(self.doc, now=NOW)
        self.assertEqual(image.size, (400, 300))
        self.assertEqual({color for _, color in image.getcolors(maxcolors=4)}, {(0, 0, 0), (255, 255, 255), (255, 0, 0)})
        labels = [item["text"] for item in texts]
        for expected in ("Claude源", "GPTeam", "CodeKey", "API 2", "API 3", "剩余重置卡：3", "0%", "31%",
                         "¥12.34", "Nov 5", "21:39", "2026-11-04", "星期三"):
            self.assertIn(expected, labels)
        for item in texts:
            x0, y0, x1, y1 = item["ink"]
            bx0, by0, bx1, by1 = item["box"]
            self.assertTrue(bx0 <= x0 <= x1 <= bx1 and by0 <= y0 <= y1 <= by1, item)
        # Text rectangles must not overlap each other (backgrounds excluded).
        for i, a in enumerate(texts):
            for b in texts[i + 1:]:
                ax0, ay0, ax1, ay1 = a["ink"]
                bx0, by0, bx1, by1 = b["ink"]
                self.assertFalse(max(ax0, bx0) < min(ax1, bx1) and max(ay0, by0) < min(ay1, by1), (a, b))
        output = ROOT / "output/dashboard_handoff_snapshot.png"
        output.parent.mkdir(exist_ok=True)
        image.save(output)
        with Image.open(output) as reopened:
            self.assertEqual(reopened.size, (400, 300))
        atomic_json(output.with_suffix(".layout.json"), {
            "purpose": "Offline layout validation ONLY: real historical snapshots from Nov 2/3/4, NOT current quotas",
            "rendered_as_of": NOW.isoformat(), "stale_hours_for_this_test_only": 72, "texts": texts,
        })

    def test_largest_percentages_and_configured_resolution(self):
        doc = copy.deepcopy(self.doc)
        for row in doc["providers"]["codex"]["periods"].values():
            row["remaining_percent"] = 100
        doc["providers"]["codex"]["reset_credits"] = 999999
        doc["providers"]["deepseek"].update(available_balance="999999.99", currency="USD")
        doc["providers"]["joyagent"]["available_points"] = "999999999999.99"
        render_dashboard(doc, now=NOW)
        image, _ = render_dashboard(doc, now=NOW, config=RenderConfig(width=800, height=600))
        self.assertEqual(image.size, (800, 600))


if __name__ == "__main__":
    unittest.main()
