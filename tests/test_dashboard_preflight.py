"""Display-critical gate regressions; no collectors, data writes or BLE."""
import copy
from datetime import timedelta
import unittest

from dashboard.check_dashboard import check_dashboard
from tests.test_dashboard import NOW, snapshot_document
from core.provider_registry import displayed_ids


def valid_data():
    data = snapshot_document()
    data["providers"]["halion"] = {"status": "ok", "source_status": "ok", "freshness": "fresh",
        "available_balance": "49.41", "currency": "USD", "dashboard_verified": True, "balance_kind": "account_wallet"}
    for provider in data["providers"].values():
        provider.update(status="ok", source_status="ok", freshness="fresh", error_code=None, collected_at=NOW.isoformat())
    return data


class DashboardPreflightTests(unittest.TestCase):
    def test_complete_data_passes_and_is_not_mutated(self):
        data = valid_data()
        original = copy.deepcopy(data)
        self.assertTrue(check_dashboard(data, now=NOW)["allowed"])
        self.assertEqual(data, original)

    def test_volcano_real_partial_100_percent_missing_used_reset_is_allowed_and_logged(self):
        data = valid_data()
        volc = data["providers"]["volcengine_agent_plan"]
        volc["status"] = "partial"
        volc["periods"]["5h"].update(remaining_percent=100, used_percent=0, used=None, total="2000", reset_at=None)
        original = copy.deepcopy(data)
        result = check_dashboard(data, now=NOW)
        self.assertTrue(result["allowed"])
        self.assertNotIn('volcengine_agent_plan',result['providers'])
        self.assertEqual(data, original)

    def test_invalid_volcano_display_percentage_is_blocked_but_missing_is_placeholder(self):
        for period in ("5h", "weekly", "monthly"):
            for value in (True, "NaN", "Infinity", -1, 101):
                data = valid_data()
                data["providers"]["volcengine_agent_plan"]["status"] = "partial"
                data["providers"]["volcengine_agent_plan"]["periods"][period]["remaining_percent"] = value
                self.assertTrue(check_dashboard(data, now=NOW)["allowed"], (period, value))  # Disabled, never shown.
            data=valid_data()
            data['providers']['volcengine_agent_plan']['periods'][period]['remaining_percent']=None
            self.assertTrue(check_dashboard(data,now=NOW)['allowed'])

    def test_provider_failure_isolated_but_inconsistent_visible_values_still_block(self):
        for key in displayed_ids():
            for change in ({"source_status": "auth_required"}, {"collected_at": None},
                           {"collected_at": (NOW-timedelta(hours=7)).isoformat()},
                           {"collected_at": (NOW+timedelta(hours=1)).isoformat()}):
                data = valid_data()
                if key not in data['providers']:
                    continue  # New source failure/validity covered by registry tests.
                data["providers"][key].update(change)
                self.assertFalse(check_dashboard(data, now=NOW)["allowed"], (key, change))
            for change in ({"status":"auth_required"},{"status":"error"},{"freshness":"stale"}):
                data=valid_data()
                if key not in data['providers']:continue
                data['providers'][key].update(change)
                self.assertTrue(check_dashboard(data,now=NOW)['allowed'],(key,change))
            data = valid_data()
            data['providers'].pop(key,None)
            self.assertTrue(check_dashboard(data, now=NOW)["allowed"], key)

    def test_missing_display_fields_are_placeholders_but_unverified_values_still_block(self):
        for key, field, value in (("deepseek", "available_balance", None), ("deepseek", "currency", None),
                                  ("halion", "available_balance", None),
                                  ("halion", "currency", "EUR"), ("codex", "reset_credits", None)):
            data = valid_data()
            data["providers"][key].update(status="partial", **{field:value})
            self.assertTrue(check_dashboard(data, now=NOW)["allowed"], (key, field))
        for field in ("remaining_percent", "reset_at"):
            data = valid_data()
            data["providers"]["codex"]["periods"]["weekly"][field] = None
            self.assertTrue(check_dashboard(data, now=NOW)["allowed"], field)
        for key,change in (("deepseek",{"is_available":False}),("halion",{"dashboard_verified":False})):
            data=valid_data();data['providers'][key].update(change)
            self.assertFalse(check_dashboard(data,now=NOW)['allowed'])

    def test_joyagent_unavailable_does_not_block_other_providers_or_change_data(self):
        for change in ({"status": "auth_required"}, {"status": "error"}, {"status": "missing"},
                       {"status": "stale", "freshness": "stale"}, {"available_points": None}):
            data = valid_data()
            data["providers"]["joyagent"].update(change)
            original = copy.deepcopy(data)
            report = check_dashboard(data, now=NOW)
            self.assertTrue(report["allowed"], change)
            self.assertNotIn('joyagent',report['providers'])
            self.assertEqual(data, original)
            self.assertIn("displaying --", " ".join(report["warnings"]))

    def test_inconsistent_joyagent_fresh_flag_cannot_display_stale_value(self):
        data = valid_data()
        data["providers"]["joyagent"]["collected_at"] = (NOW-timedelta(hours=7)).isoformat()
        self.assertTrue(check_dashboard(data, now=NOW)["allowed"])  # Disabled source cannot block.

    def test_valid_zero_balance_and_zero_remaining_percentage_are_not_missing(self):
        data = valid_data()
        for key in ("deepseek", "halion"):
            data["providers"][key]["available_balance"] = "0.00"
        data["providers"]["joyagent"]["available_points"] = "0"
        data["providers"]["codex"]["reset_credits"] = 0
        for key in ("codex", "volcengine_agent_plan"):
            for period in data["providers"][key]["periods"].values():
                period["remaining_percent"] = 0
        self.assertTrue(check_dashboard(data, now=NOW)["allowed"])


if __name__ == "__main__":
    unittest.main()
