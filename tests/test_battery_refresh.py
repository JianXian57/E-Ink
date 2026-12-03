"""Battery-cache and same-connection finalization tests. All BLE is mocked."""
import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import functools
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import ImageChops

from dashboard.device_state import read_device_state, save_battery_observation
from renderer.config import RenderConfig
from renderer.render_dashboard import render_dashboard
from sender.ble_sender import load_config, send_image, single_send_permission
from sender.image_encoder import encode_png, EncodedImage, decode_image
from sender.protocol_adapter import DATA_UUID, SERVICE_UUID, VERSION_UUID, FIRMWARE, INIT, SET_SLOT, DISPLAY_SLOT, REFRESH
from sender.rle_codec import decode
from tests.test_dashboard import snapshot_document
from sender.test_sender import TEST_DEVICE_CONFIG


def observation(voltage=2985, now=None, status="ok"):
    now = now or datetime.now(timezone.utc)
    return {"voltage_mv": voltage, "collected_at": now.isoformat(), "status": status,
            "device_time": (now+timedelta(hours=8)).isoformat(), "source": "ble_notification"}


class BatteryCacheTests(unittest.TestCase):
    def test_invalid_and_older_samples_preserve_valid_value_and_original_timestamp(self):
        now = datetime.now(timezone.utc)
        with TemporaryDirectory() as folder:
            path = Path(folder)/"state.json"
            first = save_battery_observation(observation(now=now), device_name="NRF_EPD_TEST", path=path, now=now)
            later = save_battery_observation(observation(None, now+timedelta(seconds=2), "invalid_data"),
                device_name="NRF_EPD_TEST", path=path, now=now+timedelta(seconds=2))
            self.assertEqual(later["battery"], first["battery"])
            self.assertEqual(later["last_observation"]["status"], "invalid_data")
            older = save_battery_observation(observation(2900, now-timedelta(seconds=1)),
                device_name="NRF_EPD_TEST", path=path, now=now)
            self.assertEqual(older["battery"], first["battery"])
            self.assertEqual(read_device_state(path, now=now+timedelta(hours=7))["battery"]["status"], "stale")

    def test_unknown_or_expired_battery_is_empty_outline_and_only_battery_pixels_change(self):
        now = datetime.now(timezone.utc)
        cfg = RenderConfig(device_name="NRF_EPD_TEST")
        fresh = {"device_name": cfg.device_name, "battery": observation(now=now)}
        unknown, texts = render_dashboard(snapshot_document(), now=now, config=cfg)
        self.assertNotIn("?", [t["text"] for t in texts])
        self.assertEqual(set(unknown.crop((365, 11, 386, 20)).get_flattened_data()), {cfg.black})
        known, _ = render_dashboard(snapshot_document(), now=now, config=cfg, device_state=fresh)
        expired, _ = render_dashboard(snapshot_document(), now=now, config=cfg,
            device_state={"device_name": cfg.device_name, "battery": observation(now=now-timedelta(hours=7))})
        self.assertEqual(expired.tobytes(), unknown.tobytes())
        delta = ImageChops.difference(known, unknown)
        self.assertIsNotNone(delta.getbbox())
        delta.paste((0,0,0), (363,9,391,22))
        self.assertIsNone(delta.getbbox())


class SameConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def run_case(self, live, cached=None):
        config = load_config(TEST_DEVICE_CONFIG)
        config["refresh_observation_seconds"] = 0
        char = SimpleNamespace(uuid=DATA_UUID, max_write_without_response_size=244,
                               properties=["write", "write-without-response", "notify"])
        test = self
        prepared = []

        class Client:
            is_connected = False
            mtu_size = 247
            services = SimpleNamespace(get_service=lambda uuid: SimpleNamespace(characteristics=[char])
                                       if uuid == SERVICE_UUID else None)
            def __init__(self): self.writes = []; self.connects = 0
            async def connect(self): self.connects += 1; self.is_connected = True
            async def disconnect(self): self.is_connected = False
            async def read_gatt_char(self, uuid, **kwargs):
                return FIRMWARE.encode() if uuid == VERSION_UUID else config["device_name"].encode()
            async def start_notify(self, characteristic, callback):
                self.callback = callback
                callback(char, bytes(7)+b"\x16")
                for msg in live: callback(char, msg)
            async def stop_notify(self, characteristic): pass
            async def write_gatt_char(self, characteristic, payload, response):
                if payload[0] == 0x30:
                    test.assertEqual(len(prepared),1, "Final rendering must precede the first image packet")
                self.writes.append(bytes(payload))
                if payload == INIT:
                    for msg in (b"slots=8 0x1 0", b"mtu=244 rle=1", b"sid="+b"a"*64):
                        self.callback(char,msg)
                elif payload in (SET_SLOT, DISPLAY_SLOT, REFRESH):
                    self.callback(char,b"slots=8 0x0 0" if payload == DISPLAY_SLOT else b"slots=8 0x1 0")

        with TemporaryDirectory() as folder:
            path, cache = Path(folder)/"dashboard.png", Path(folder)/"device_state.json"
            image,_ = render_dashboard(snapshot_document())
            image.save(path)
            before = encode_png(path)
            if cached:
                save_battery_observation(cached, device_name=config["device_name"], path=cache)
            async def prepare(device):
                prepared.append(device)
                current,_ = render_dashboard(snapshot_document(), config=RenderConfig(device_name=config["device_name"]), device_state=device)
                current.save(path)
                return encode_png(path)
            client = Client()
            target = [(object(), {"name":config["device_name"], "address":config["device_address"]})]
            with single_send_permission(config) as permission, \
                 patch("sender.ble_sender.discover_candidates", new=AsyncMock(return_value=target)), \
                 patch("sender.ble_sender.BleakClient", return_value=client), \
                 patch("sender.ble_sender.authorize_with_seller", return_value=True), \
                 patch("sender.ble_sender.read_device_state", side_effect=lambda: read_device_state(cache)), \
                 patch("sender.ble_sender.save_battery_observation", side_effect=functools.partial(save_battery_observation,path=cache)), \
                 redirect_stdout(io.StringIO()):
                report = await send_image(path, permission, report_path=Path(folder)/"result.json", prepare_image=prepare)
            self.assertFalse(permission["write_enabled"])
            self.assertEqual(report["status"],"awaiting_visual_confirmation")
            self.assertEqual(client.connects,1)
            self.assertTrue(report["disconnect_confirmed"])
            self.assertEqual([p for p in client.writes if p[0]!=0x30], [INIT,SET_SLOT,INIT,DISPLAY_SLOT,REFRESH])
            final = encode_png(path)
            self.assertEqual(report["image_sha256"],final.source_sha256)
            recovered = []
            for flags in ({4,6},{5,7}):
                recovered.append(b"".join(decode(p[2:],maximum=15000) for p in client.writes if p[0]==0x30 and p[1] in flags))
            self.assertEqual(recovered,[final.bw,final.red])
            self.assertNotIn("a"*64,json.dumps(report))
            return report, prepared[0], before.source_sha256 != final.source_sha256

    async def test_live_battery_updates_this_image_with_one_connection_and_no_extra_command(self):
        report,device,changed = await self.run_case([b"t=1793910000 bat=2987"])
        self.assertEqual(report["battery_for_image"]["selection"],"current_connection")
        self.assertEqual(device["battery"]["voltage_mv"],2987)
        self.assertTrue(changed)
        self.assertTrue(report["device_state_saved_before_image"])

    async def test_transient_missing_live_sample_uses_unretimed_recent_cache(self):
        prior = observation(2985,datetime.now(timezone.utc)-timedelta(minutes=5))
        report,device,changed = await self.run_case([],prior)
        self.assertEqual(report["battery_for_image"]["selection"],"recent_cache")
        self.assertEqual(device["battery"]["collected_at"],prior["collected_at"])
        self.assertTrue(changed)

    async def test_good_then_bad_live_sample_keeps_the_good_value(self):
        report,device,_ = await self.run_case([b"t=1793910000 bat=2987",b"t=1793910001 bat=0"])
        self.assertEqual(device["battery"]["voltage_mv"],2987)
        self.assertEqual(report["latest_battery_notification_status"],"invalid_data")

    async def test_no_battery_does_not_abort_or_invent_full_charge(self):
        report,device,changed = await self.run_case([])
        self.assertEqual(report["battery_for_image"]["selection"],"unavailable")
        self.assertIsNone(device["battery"].get("voltage_mv"))
        self.assertFalse(changed)


class DashboardModeTests(unittest.TestCase):
    def test_rejected_display_fields_stop_before_sender_or_ble_connection(self):
        from sender.common import ROOT
        from sender import send_image as entry
        for flags in ([],["--dashboard"]):
            with self.subTest(flags=flags), \
                 patch("sys.argv",["send_image.py",str(ROOT/"output/dashboard.png"),"--allow-once",*flags]), \
                 patch("dashboard.check_dashboard.validate_dashboard",return_value={"allowed":False}), \
                 patch.object(entry,"send_image",new_callable=AsyncMock) as send, redirect_stdout(io.StringIO()):
                self.assertEqual(entry.main(),1)
            send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
