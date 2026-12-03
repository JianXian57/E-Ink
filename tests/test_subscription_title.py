"""Offline subscription identity/time and Codex one-line expiry regressions."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import ImageChops
from collectors.volcengine_collector import subscription_from_evidence
from dashboard.dashboard_data import normalize_provider, ROOT
from jsonschema import Draft202012Validator, FormatChecker
from renderer.codex_title import credit_display
from renderer.config import RenderConfig
from renderer.render_dashboard import render_dashboard
from tests.test_dashboard import snapshot_document, NOW


def cards(count=3, dates=None):
    dates = dates or ["2026-11-06T23:02:32Z", "2026-11-30T20:29:15Z", "2026-12-01T22:06:50Z"][:count]
    return {"status": "ok", "freshness": "fresh", "reset_credits": count, "reset_credit_details": {
        "status": "complete", "details_returned": True, "returned_count": count,
        "available_details_count": count, "list_complete": True, "all_expirations_known": True,
        "earliest_expires_at": min(dates) if dates else None,
        "expirations": [{"expires_at": date} for date in dates]}}


def evidence():
    return {"collected_at": NOW.isoformat(), "personal_plan": {
        "key": "agent-plan", "scope": "personal", "tier": "small", "status": "Running"},
        "subscription_rows": [{"BizInfo": "small", "Status": "Running", "StartTime": "2026-09-14T06:01:31Z",
                               "EndTime": "2026-11-14T15:59:59Z", "InstanceID": "PRIVATE_CANARY"}]}


class SubscriptionTests(unittest.TestCase):
    def test_private_capture_erases_raw_credentials_before_returning(self):
        from collectors import volcengine_subscription as probe
        temporary_paths = []
        def run(command, **kwargs):
            if command[0] == "whoami":
                return SimpleNamespace(returncode=0, stdout='"TestUser","S-1-5-21-111"\n')
            if "auth" in command:
                return SimpleNamespace(returncode=0, stdout='{"logged_in":true}')
            if command[0] == "icacls":
                temporary_paths.append(Path(command[1]))
                return SimpleNamespace(returncode=0, stdout="explicit current-user ACL only")
            self.assertIn("--debug", command)
            kwargs["stdout"].write(json.dumps({"plans": [evidence()["personal_plan"]]}).encode())
            kwargs["stderr"].write(json.dumps({"Result": {"InfoList": evidence()["subscription_rows"],
                                                         "ApiKey": "PRIVATE_CANARY", "Token": "PRIVATE_CANARY"}}).encode())
            return SimpleNamespace(returncode=0)
        with patch.object(probe, "require_user_context"), patch.object(probe, "find_arkcli", return_value="test-cli"), patch.object(probe.subprocess, "run", side_effect=run):
            result = probe.capture_subscription()
        self.assertTrue(result["private_acl_verified"])
        self.assertTrue(result["private_temporary_files_removed"])
        self.assertFalse(result["debug_original_exported"])
        self.assertNotIn("PRIVATE_CANARY", json.dumps(result))
        self.assertTrue(all(not path.exists() for path in temporary_paths))

    def test_acl_failure_prevents_debug_process(self):
        from collectors import volcengine_subscription as probe
        commands = []
        def run(command, **kwargs):
            commands.append(command)
            if command[0] == "whoami":
                return SimpleNamespace(returncode=0, stdout='"TestUser","S-1-5-21-111"\n')
            if "auth" in command:
                return SimpleNamespace(returncode=0, stdout='{"logged_in":true}')
            return SimpleNamespace(returncode=1, stdout="")
        with patch.object(probe, "require_user_context"), patch.object(probe, "find_arkcli", return_value="test-cli"), patch.object(probe.subprocess, "run", side_effect=run):
            with self.assertRaises(RuntimeError):
                probe.capture_subscription()
        self.assertFalse(any("--debug" in command for command in commands))

    def test_real_shape_preserves_source_timezone_and_unknown_auto_renew(self):
        result = subscription_from_evidence(evidence())
        self.assertEqual(result["expires_at"], "2026-11-14T15:59:59Z")
        self.assertEqual(result["starts_at"], "2026-09-14T06:01:31Z")
        self.assertEqual((result["tier"], result["plan_status"]), ("small", "Running"))
        self.assertIsNone(result["auto_renew"])
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("PRIVATE_CANARY", json.dumps(result))
        from zoneinfo import ZoneInfo
        self.assertEqual(datetime.fromisoformat(result["expires_at"].replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"), "2026-11-14 23:59:59")

    def test_wrong_product_tier_scope_and_ambiguous_records_fail_closed(self):
        for key, value in (("key", "coding-plan"), ("scope", "team"), ("tier", "medium"), ("status", "Expired")):
            raw = evidence()
            raw["personal_plan"][key] = value
            self.assertIsNone(subscription_from_evidence(raw)["expires_at"])
        raw = evidence()
        raw["subscription_rows"].append(copy.deepcopy(raw["subscription_rows"][0]))
        self.assertIsNone(subscription_from_evidence(raw)["expires_at"])

    def test_missing_invalid_or_naive_end_time_never_uses_quota_reset(self):
        for value in (None, 0, True, "2026-11-14T23:59:59", "invalid", 1794671999000):
            raw = evidence()
            raw["subscription_rows"][0].update(EndTime=value, reset_at="2026-11-14T23:59:59+08:00")
            self.assertIsNone(subscription_from_evidence(raw)["expires_at"])
        raw = evidence()
        raw["subscription_rows"][0]["EndTime"] = int(datetime(2026, 11, 14, 15, 59, 59, tzinfo=timezone.utc).timestamp())
        self.assertEqual(subscription_from_evidence(raw)["expires_at"], "2026-11-14T15:59:59+00:00")

    def test_boolean_auto_renew_is_only_preserved_when_actually_returned(self):
        for value in (False, True, "false", 0):
            raw = evidence()
            raw["subscription_rows"][0]["AutoRenew"] = value
            result = subscription_from_evidence(raw)
            if type(value) is bool:
                self.assertIs(result["auto_renew"], value)
                self.assertEqual(result["status"], "ok")
            else:
                self.assertIsNone(result["auto_renew"])

    def test_quota_query_does_not_query_subscription_or_refresh_cached_time(self):
        from collectors import volcengine_collector as collector
        from types import SimpleNamespace
        result = subscription_from_evidence(evidence())
        payload = {"items": [{"product": "agent-plan", "edition": "personal", "subscribed": True,
                              "tier": "small", "periods": [{"label": "5h", "used": 1, "total": 100,
                                                            "percent": 1, "reset_at": "2026-11-05T05:00:00+08:00"}]}]}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "subscription.json"
            path.write_text(json.dumps(result), encoding="utf-8")
            with patch.object(collector, "SUBSCRIPTION_PATH", path), patch.object(collector, "find_arkcli", return_value="test-cli"), patch.object(collector, "_run_cli", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload))) as run, patch.object(collector, "collect_subscription", side_effect=AssertionError("Extra online subscription query forbidden")):
                collected = collector.collect()
        run.assert_called_once_with("test-cli", ["usage", "plan", "--product", "agent-plan", "--format", "json"])
        self.assertEqual(collected["subscription"]["collected_at"], NOW.isoformat())
        self.assertEqual(collected["periods"][0]["remaining_percent"], 99)


class CodexTitleTests(unittest.TestCase):
    def test_zero_one_three_timezone_and_long_date(self):
        self.assertEqual(credit_display(cards(0), NOW), (0, None))
        self.assertEqual(credit_display(cards(1), NOW), (1, "Nov 7 07:02"))
        self.assertEqual(credit_display(cards(3), NOW), (3, "Nov 7 07:02"))
        self.assertEqual(credit_display(cards(1, ["2026-11-30T15:59:00Z"]), NOW), (1, "Nov 30 23:59"))
        self.assertEqual(credit_display(cards(1), NOW.astimezone(timezone.utc)), (1, "Nov 6 23:02"))

    def test_missing_partial_and_invalid_expiry_do_not_use_partial_earliest(self):
        for update in ({"list_complete": False}, {"status": "partial"}, {"returned_count": 1},
                       {"all_expirations_known": False}, {"available_details_count": 1},
                       {"expirations": [{"expires_at": "2026-11-06T23:02:32Z"}]},
                       {"expirations": [{"expires_at": None}] * 3},
                       {"expirations": [{"expires_at": "2026-11-06T23:02:32"}] * 3}):
            raw = cards()
            raw["reset_credit_details"].update(update)
            self.assertEqual(credit_display(raw, NOW), (3, "--"))
        raw = cards()
        raw.pop("reset_credit_details")
        self.assertEqual(credit_display(raw, NOW), (3, "--"))

    def test_complete_list_filters_expired_cards_and_all_expired_is_zero(self):
        raw = cards(3, [(NOW - timedelta(seconds=1)).isoformat(), NOW.isoformat(), (NOW + timedelta(days=1)).isoformat()])
        self.assertEqual(credit_display(raw, NOW), (1, "Nov 5 17:16"))
        raw = cards(1, [NOW.isoformat()])
        self.assertEqual(credit_display(raw, NOW), (0, None))
        raw = cards()
        raw.update(status="stale", freshness="stale")
        self.assertEqual(credit_display(raw, NOW), (None, "--"))

    def test_dynamic_single_line_bounds_and_other_regions_pixel_identical(self):
        config = RenderConfig()
        reference, _ = render_dashboard(snapshot_document(), now=NOW)
        for raw in (cards(0), cards(1), cards(3), cards(1, ["2026-11-30T15:59:00Z"]),
                    {"status": "ok", "freshness": "fresh", "reset_credits": 3}):
            doc = snapshot_document()
            doc["providers"]["codex"].update(raw)
            image, bounds = render_dashboard(doc, now=NOW)
            self.assertEqual(image.size, (400, 300))
            self.assertEqual({c for _, c in image.getcolors(4)}, {config.black, config.white, config.red})
            delta = ImageChops.difference(reference, image)
            delta.paste((0, 0, 0), (8, 186, 240, 210))
            self.assertIsNone(delta.getbbox())
            titles = [row for row in bounds if row["box"][1:4:2] == [186, 210] and row["box"][2] <= 240]
            self.assertEqual(len(titles), 2 if raw["reset_credits"] == 0 else 3)
            for row in titles:
                a, b, c, d = row["box"]
                x, y, z, w = row["ink"]
                self.assertTrue(a <= x <= z <= c and b <= y <= w <= d)
                self.assertGreaterEqual(row["font_size"], config.codex_title_detail_min_size)
            for a, b in zip(titles, titles[1:]):
                self.assertLessEqual(a["ink"][2], b["ink"][0])

    def test_merged_metadata_is_optional_allowlisted_and_schema_valid(self):
        raw = {"collected_at_local": NOW.isoformat(), "earned_reset_credits_available": 3,
               "reset_credit_details": {**cards()["reset_credit_details"], "id": "PRIVATE_CANARY"}}
        raw["reset_credit_details"]["expirations"][0]["id"] = "PRIVATE_CANARY"
        normalized = normalize_provider("codex", raw, now=NOW)
        self.assertNotIn("PRIVATE_CANARY", json.dumps(normalized))
        doc = snapshot_document()
        doc["providers"]["codex"] = normalized
        schema = json.loads((ROOT / "schemas/dashboard.schema.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        validator.validate(doc)
        validator.validate(snapshot_document())


if __name__ == "__main__":
    unittest.main()
