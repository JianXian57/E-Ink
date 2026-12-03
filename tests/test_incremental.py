"""Battery telemetry, mixed fonts and read-only Codex credit detail regressions."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from collectors.codex_quota_probe import normalize, reset_credit_details
from dashboard.device_state import read_device_state, save_battery_observation
from renderer.battery import battery_band
from renderer.config import RenderConfig
from renderer.drawing import Painter
from renderer.formatting import reset_credit_expiry
from renderer.render_dashboard import render_dashboard
from sender.protocol_adapter import SessionState
from tests.test_dashboard import snapshot_document

NOW = datetime(2026, 11, 5, 7, 0, tzinfo=timezone.utc)


def ready_state():
    state = SessionState()
    state.feed(bytes(7) + b"\x16")
    return state


def device_document(voltage=2983, age=0):
    return {"device_name": "NRF_EPD_TEST", "battery": {
        "voltage_mv": voltage, "collected_at": (NOW - timedelta(seconds=age)).isoformat(), "status": "ok"}}


class BatteryTests(unittest.TestCase):
    def test_real_telemetry_extracts_both_values_without_protocol_error(self):
        state = ready_state()
        for message, voltage in ((b"t=1793846794 bat=2991", 2991), (b"t=1793846841 bat=2983", 2983)):
            state.feed(message)
            state.check()
            self.assertEqual(state.battery_voltage_mv, voltage)
            self.assertEqual(state.battery_status, "ok")
            self.assertIsNotNone(datetime.fromisoformat(state.battery_collected_at).tzinfo)
        self.assertEqual(state.battery_device_time, "2026-11-05T02:47:21+00:00")
        self.assertEqual(state.driver_id, 0x16)

    def test_malformed_battery_does_not_interrupt_transfer(self):
        for value in (b"0", b"65535", b"nan", b"-1", b"999"):
            state = ready_state()
            state.feed(b"t=1793846841 bat=" + value)
            state.check()
            self.assertIsNone(state.battery_voltage_mv)
            self.assertEqual(state.battery_status, "invalid_data")
        state.feed(b"t=invalid bat=2991")
        self.assertEqual(state.battery_voltage_mv, 2991)
        self.assertIsNone(state.battery_device_time)

    def test_cache_is_allowlisted_and_expiry_uses_host_reception(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            observation = {"voltage_mv": 2983, "collected_at": NOW.isoformat(),
                           "device_time": (NOW + timedelta(hours=8)).isoformat(),
                           "status": "ok", "source": "ble_notification", "sid": "PRIVATE_CANARY"}
            save_battery_observation(observation, device_name="NRF_EPD_TEST", path=path, now=NOW)
            self.assertNotIn("PRIVATE_CANARY", path.read_text())
            self.assertEqual(read_device_state(path, now=NOW)["battery"]["status"], "ok")
            self.assertEqual(read_device_state(path, now=NOW + timedelta(hours=7))["battery"]["status"], "stale")
            self.assertEqual(read_device_state(path, now=NOW - timedelta(hours=1))["battery"]["status"], "stale")
            path.write_text("broken", encoding="utf-8")
            self.assertEqual(read_device_state(path, now=NOW)["battery"]["status"], "unavailable")

    def test_voltage_bands_and_unknown_states(self):
        config = RenderConfig(device_name="NRF_EPD_TEST")
        for voltage, expected in ((2500, 1), (2600, 2), (2800, 3), (2983, 3), (2991, 3), (3000, 4)):
            self.assertEqual(battery_band(device_document(voltage), config, NOW), expected)
        for data in (None, {}, device_document(None), device_document(0), device_document(age=21601)):
            self.assertIsNone(battery_band(data, config, NOW))
        wrong = device_document()
        wrong["device_name"] = "other"
        self.assertIsNone(battery_band(wrong, config, NOW))


class FontAndHeaderTests(unittest.TestCase):
    def test_requested_windows_faces_and_mixed_runs(self):
        config = RenderConfig()
        for bold in (False, True):
            self.assertEqual(Path(config.font_path(bold=bold)).name.lower(), "msyhbd.ttc")
            self.assertEqual(Path(config.font_path(latin=True, bold=bold)).name.lower(), "arialbd.ttf")
        painter = Painter(config)
        painter.text("余100% / API余额", (0, 0, 220, 40), size=18)
        runs = painter.text_bounds[0]["font_runs"]
        self.assertEqual("".join(r["text"] for r in runs), "余100% / API余额")
        self.assertEqual({Path(r["font"]).name.lower() for r in runs}, {"msyhbd.ttc", "arialbd.ttf"})

    def test_font_path_fallback_without_copying_fonts(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            user_fonts = root / "Microsoft/Windows/Fonts"
            user_fonts.mkdir(parents=True)
            for name in ("msyhbd.ttc", "arialbd.ttf"):
                (user_fonts / name).touch()  # Path resolution only; no font loading.
            with patch.dict("os.environ", WINDIR=folder, LOCALAPPDATA=folder):
                self.assertEqual(Path(RenderConfig().font_path()), user_fonts / "msyhbd.ttc")
                self.assertEqual(Path(RenderConfig().font_path(latin=True)), user_fonts / "arialbd.ttf")
                (user_fonts / "msyhbd.ttc").unlink()
                (user_fonts / "simsun.ttc").touch()
                with self.assertRaises(FileNotFoundError):
                    RenderConfig().font_path()

    def test_panel_positions_and_header_palette(self):
        config = RenderConfig()
        self.assertEqual({k: v for k, v in config.panels.items() if k != "top"}, {
            "api": (8, 38, 240, 178), "calendar": (248, 38, 392, 178),
            "codex": (8, 186, 240, 292), "volcengine": (248, 186, 392, 292)})
        image, bounds = render_dashboard(snapshot_document(), now=NOW)
        self.assertIn("星期四", [r["text"] for r in bounds])
        self.assertEqual(set(image.crop((0, 28, 400, 30)).getdata()), {config.red})
        self.assertTrue(set(image.crop(config.header_slots["weekday"]).getdata()) <= {config.black, config.white})
        self.assertEqual(image.size, (400, 300))
        self.assertEqual({color for _, color in image.getcolors(4)}, {config.black, config.white, config.red})

    def test_all_weekdays_and_fresh_stale_battery_icons(self):
        for index, name in enumerate("一二三四五六日"):
            now = NOW - timedelta(days=NOW.weekday()) + timedelta(days=index)
            _, bounds = render_dashboard(snapshot_document(), now=now)
            self.assertIn("星期" + name, [row["text"] for row in bounds])
        _, fresh = render_dashboard(snapshot_document(), now=NOW, device_state=device_document())
        _, stale = render_dashboard(snapshot_document(), now=NOW, device_state=device_document(age=21601))
        self.assertNotIn("?", [r["text"] for r in fresh])
        self.assertNotIn("?", [r["text"] for r in stale])

    def test_long_values_mixed_fonts_stay_inside_boxes(self):
        doc = copy.deepcopy(snapshot_document())
        for period in doc["providers"]["codex"]["periods"].values():
            period.update(remaining_percent=100, reset_at="2026-11-30T23:59:59+08:00")
        doc["providers"]["joyagent"]["available_points"] = "999999999999.99"
        doc["providers"]["codex"]["reset_credits"] = 999999
        _, bounds = render_dashboard(doc, now=NOW)
        for row in bounds:
            x0, y0, x1, y1 = row["ink"]
            a, b, c, d = row["box"]
            self.assertTrue(a <= x0 <= x1 <= c and b <= y0 <= y1 <= d, row)
        for index, a in enumerate(bounds):
            for b in bounds[index + 1:]:
                x0, y0, x1, y1 = a["ink"]
                a0, b0, a1, b1 = b["ink"]
                self.assertFalse(max(x0, a0) < min(x1, a1) and max(y0, b0) < min(y1, b1))


class CodexCreditTests(unittest.TestCase):
    def credit(self, expiry=1794006152, ident="PRIVATE_ID_1", status="available"):
        return {"id": ident, "status": status, "expiresAt": expiry}

    def test_complete_list_earliest_time_and_timezone_without_ids(self):
        detail = reset_credit_details({"availableCount": 2, "credits": [self.credit(), self.credit(1796070555, "PRIVATE_ID_2")]})
        self.assertEqual(detail["status"], "complete")
        self.assertTrue(detail["list_complete"])
        self.assertNotIn("PRIVATE_ID", json.dumps(detail))
        self.assertEqual(detail["earliest_expires_at"], "2026-11-06T23:02:32+00:00")
        self.assertEqual(reset_credit_expiry(detail, ZoneInfo("Asia/Shanghai")), "2026-11-07 07:02:32")

    def test_count_only_partial_null_and_invalid_do_not_claim_expiry(self):
        cases = [
            ({"availableCount": 3}, "count_only"),
            ({"availableCount": 3, "credits": None}, "count_only"),
            ({"availableCount": 3, "credits": [self.credit()]}, "partial"),
            ({"availableCount": 1, "credits": [self.credit(None)]}, "expiry_unavailable"),
            ({"availableCount": 1, "credits": [self.credit(True)]}, "expiry_unavailable"),
            ({"availableCount": 0, "credits": []}, "no_available_credits"),
            ({"availableCount": 2, "credits": [self.credit(), self.credit()]}, "invalid_data"),
            ({"availableCount": 1, "credits": [self.credit(status="unknown")]}, "partial"),
            ({"availableCount": True, "credits": []}, "unavailable"),
        ]
        for raw, expected in cases:
            with self.subTest(status=expected):
                detail = reset_credit_details(raw)
                self.assertEqual(detail["status"], expected)
                self.assertIsNone(detail["earliest_expires_at"])
                self.assertIsNone(reset_credit_expiry(detail, ZoneInfo("Asia/Shanghai")))

    def test_original_quota_fields_unchanged_and_nonavailable_rows_excluded(self):
        result = {"rateLimits": {"limitId": "codex", "primary": {
            "usedPercent": 11, "windowDurationMins": 300, "resetsAt": 1793891652}},
            "rateLimitResetCredits": {"availableCount": 1, "credits": [self.credit(), self.credit(None, status="redeemed")]}}
        data = normalize(result)
        self.assertEqual(data["limits"][0]["remaining_percent"], 89)
        self.assertEqual(data["earned_reset_credits_available"], 1)
        self.assertEqual(data["reset_credit_details"]["status"], "complete")
        self.assertNotIn("PRIVATE_ID", json.dumps(data))


if __name__ == "__main__":
    unittest.main()
