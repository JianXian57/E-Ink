"""Replay a sanitized successful browser trace; absolutely no BLE/network calls."""
import asyncio
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
from sender.common import ROOT
from sender.golden_trace import FIXTURE, GOLDEN_IMAGE, compare, image_writes
from sender.image_encoder import encode_png
from sender.protocol_adapter import (DATA_UUID, SERVICE_UUID, VERSION_UUID, FIRMWARE, INIT, SET_SLOT, DISPLAY_SLOT, REFRESH,
                                     SessionState, ProtocolError, image_packets)
from sender.ble_sender import transfer_session, load_config, send_image, single_send_permission
from sender.test_sender import TEST_DEVICE_CONFIG, report_empty


def golden():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class ReplayClient:
    is_connected = True
    mtu_size = 247

    def __init__(self, state, *, drop_slot=False, drop_upload_metadata=False):
        self.state = state
        self.rows = golden()["records"]
        self.writes = [r for r in self.rows if r["direction"] == "TX" and r["method"].startswith("writeValue")]
        self.index = 0
        self.actual = []
        self.drop_slot = drop_slot
        self.drop_upload_metadata = drop_upload_metadata
        self.ack_entered = asyncio.Event()
        self.ack_release = None

    async def write_gatt_char(self, characteristic, payload, response):
        expected = self.writes[self.index]
        # Compare bytes without dumping payloads in assertion failure output.
        if characteristic.uuid != DATA_UUID or payload != bytes.fromhex(expected["hex"]):
            raise AssertionError(f"Golden TX mismatch at application write {self.index + 1}")
        if response != (expected["method"] == "writeValueWithResponse"):
            raise AssertionError(f"Golden response mode mismatch at application write {self.index + 1}")
        self.actual.append((payload, response))
        self.index += 1
        if payload[0] == 0x30 and response and self.ack_release is not None:
            self.ack_entered.set()
            await self.ack_release.wait()
        # Replay the real corresponding RX notifications before the next TX.
        next_seq = self.writes[self.index]["seq"] if self.index < len(self.writes) else 10**9
        for row in self.rows:
            if not expected["seq"] < row["seq"] < next_seq or row["direction"] != "RX":
                continue
            if self.drop_slot and payload == SET_SLOT:
                continue
            if self.drop_upload_metadata and payload == INIT and self.index > 1:
                continue
            if row.get("hex") is not None and row["characteristic_uuid"] == DATA_UUID:
                self.state.feed(bytes.fromhex(row["hex"]))
            elif row.get("redacted") == "authorization":
                # Explicit synthetic test-only credential; no real SID in fixture.
                self.state.feed(b"sid=" + b"a" * 64)


def setup_replay(**kwargs):
    state = SessionState()
    # Real initial config is redacted. Only reviewed driver byte is reconstructed.
    state.feed(bytes(7) + bytes((0x16,)))
    client = ReplayClient(state, **kwargs)
    config = load_config(TEST_DEVICE_CONFIG)
    config.update(refresh_observation_seconds=0, initialization_timeout=0.025)
    return state, client, config


async def run_replay(state, client, config):
    report = report_empty()
    await transfer_session(client, SimpleNamespace(uuid=DATA_UUID, max_write_without_response_size=244),
                           encode_png(GOLDEN_IMAGE), state, config, report)
    return report


@unittest.skipUnless(FIXTURE.is_file() and GOLDEN_IMAGE.is_file(), "Local BLE capture is optional")
class GoldenEncodingTests(unittest.TestCase):
    def test_counts_and_redaction(self):
        fixture = golden()
        self.assertEqual(len(fixture["records"]), 58)
        self.assertEqual(sum(r["direction"] == "TX" for r in fixture["records"]), 42)
        self.assertEqual(sum(r["direction"] == "RX" for r in fixture["records"]), 16)
        self.assertTrue(fixture["manual_screen_success"])
        self.assertEqual(sum(r.get("redacted") == "authorization" for r in fixture["records"]), 2)
        for row in fixture["records"]:
            self.assertFalse({"device_name", "timestamp", "device_id", "sid"} & row.keys())
            if row.get("redacted"):
                self.assertIsNone(row["hex"])

    def test_real_slot_bytes_reproduce_old_bug_and_parse_correctly(self):
        slots = [bytes.fromhex(r["hex"]) for r in golden()["records"] if (r.get("hex") or "").startswith("736c6f74733d")]
        self.assertEqual(set(slots), {b"slots=8 0x1 0", b"slots=8 0x0 0"})
        state = SessionState()
        state.feed(bytes(7) + b"\x16")
        old = r"slots=(\d+)(?:\s+([0-9a-fA-F]+)(?:\s+(\d+))?)?"
        for payload in slots:
            self.assertIsNone(re.fullmatch(old, payload.decode()))
            state.feed(payload)
            state.check()
            self.assertEqual((state.slot_count, state.selected_slot), (8, 0))
        self.assertEqual(state.slot_update_count, len(slots))
        self.assertEqual([p.decode().split()[1] for p in slots][-2:], ["0x0", "0x1"])

    def test_every_stream_packet_flag_and_response_matches(self):
        report = compare(golden(), GOLDEN_IMAGE)
        for name, count, size in (("bw", 26, 6108), ("red", 10, 2246)):
            p = report["planes"][name]
            self.assertEqual((p["packets"], p["rle_bytes"]), (count, size))
            for key in ("rle_stream_byte_identical", "all_packet_bytes_identical", "decoded_plane_identical", "write_response_modes_identical"):
                self.assertTrue(p[key], key)
        packets = image_writes(golden())
        self.assertEqual([i + 1 for i, p in enumerate(packets) if p["method"] == "writeValueWithResponse"], [11, 22])
        self.assertLessEqual(max(p["length"] for p in packets), 244)

    def test_native_writes_are_sequential_and_ack_is_a_barrier(self):
        packets = image_writes(golden())
        for before, after in zip(packets, packets[1:]):
            self.assertGreaterEqual(after["relative_ms"] + 0.001,
                                    before["relative_ms"] + before["duration_ms"])
        self.assertTrue(all(p["duration_ms"] > 300 for p in packets if p["method"] == "writeValueWithResponse"))

    def test_encoder_is_dynamic_and_does_not_replay_fixed_image(self):
        original = encode_png(GOLDEN_IMAGE)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "other.png"
            Image.new("RGB", (400, 300), (255, 0, 0)).save(path)
            alternate = encode_png(path)
        args = dict(red=False, value_limit=244, rle_supported=True)
        self.assertNotEqual(list(image_packets(original.bw, **args)), list(image_packets(alternate.bw, **args)))


@unittest.skipUnless(FIXTURE.is_file() and GOLDEN_IMAGE.is_file(), "Local BLE capture is optional")
class GoldenReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_sender_lifecycle_subscribes_before_version_and_disconnects(self):
        config = load_config(TEST_DEVICE_CONFIG)
        config["refresh_observation_seconds"] = 0
        characteristic = SimpleNamespace(uuid=DATA_UUID, max_write_without_response_size=244,
                                         properties=["write", "write-without-response", "notify"])

        class LifecycleClient(ReplayClient):
            is_connected = False
            services = SimpleNamespace(get_service=lambda uuid: SimpleNamespace(characteristics=[characteristic])
                                       if uuid == SERVICE_UUID else None)
            subscribed = False
            async def connect(self): self.is_connected = True
            async def disconnect(self): self.is_connected = False
            async def read_gatt_char(self, uuid, **kwargs):
                if uuid == VERSION_UUID:
                    if not self.subscribed:
                        raise AssertionError("Golden Trace subscribes before reading the version")
                    return FIRMWARE.encode()
                return config["device_name"].encode()
            async def start_notify(self, char, callback):
                self.subscribed = True
                self.state = SessionState()
                # Feed sender's actual state and replay later messages into it.
                self.callback = callback
                callback(char, bytes(7) + b"\x16")
                callback(char, b"t=1793846841 bat=2983")
            async def stop_notify(self, char): self.subscribed = False
            async def write_gatt_char(self, char, payload, response):
                # Bridge ReplayClient's state.feed to the real notification callback.
                self.state = SimpleNamespace(feed=lambda data: self.callback(char, data))
                await super().write_gatt_char(char, payload, response)

        client = LifecycleClient(SessionState())
        with TemporaryDirectory() as folder, single_send_permission(config) as permitted:
            selected = [(object(), {"name": config["device_name"], "address": config["device_address"]})]
            with patch("sender.ble_sender.discover_candidates", new=AsyncMock(return_value=selected)), patch("sender.ble_sender.BleakClient", return_value=client), patch("sender.ble_sender.authorize_with_seller", return_value=True), patch("sender.ble_sender.asyncio.sleep", new_callable=AsyncMock), patch("sender.ble_sender.save_battery_observation") as save_battery, redirect_stdout(io.StringIO()):
                report = await send_image(GOLDEN_IMAGE, permitted, report_path=Path(folder) / "report.json")
        self.assertEqual(report["status"], "awaiting_visual_confirmation")
        self.assertEqual(client.index, 41)
        self.assertTrue(report["disconnect_confirmed"])
        self.assertFalse(client.subscribed)
        self.assertFalse(permitted["write_enabled"])
        self.assertNotIn("a" * 64, json.dumps(report))
        save_battery.assert_called_once()
        self.assertEqual(save_battery.call_args.args[0]["voltage_mv"], 2983)
        self.assertTrue(report["device_state_saved"])

    async def test_complete_order_matches_all_41_browser_writes(self):
        state, client, config = setup_replay()
        with patch("sender.ble_sender.authorize_with_seller", return_value=True), patch("sender.ble_sender.asyncio.sleep", new_callable=AsyncMock) as sleep, redirect_stdout(io.StringIO()):
            report = await run_replay(state, client, config)
        self.assertEqual(client.index, 41)
        self.assertEqual([p for p, _ in client.actual if p[0] != 0x30], [INIT, SET_SLOT, INIT, DISPLAY_SLOT, REFRESH])
        self.assertEqual(report["initialization_attempt_count"], 2)
        self.assertEqual(report["image_payload_bytes_written"], 8354)
        self.assertEqual(report["gatt_writes_acknowledged"], 7)
        self.assertEqual(report["image_payload_bytes_acknowledged"], 477)
        self.assertEqual([r["mask"] for r in report["slot_observations"]], ["1", "0", "1"])
        self.assertIsNone(report["screen_refresh_confirmed"])
        delays = [call.args[0] for call in sleep.await_args_list]
        self.assertEqual(len(delays), 2)
        self.assertTrue(0 <= delays[0] <= .2)
        self.assertEqual(delays[1], .3)

    async def test_missing_fresh_slot_or_init_metadata_stops_without_image(self):
        for options, expected_count in (({"drop_slot": True}, 2), ({"drop_upload_metadata": True}, 3)):
            state, client, config = setup_replay(**options)
            with patch("sender.ble_sender.authorize_with_seller", return_value=True), redirect_stdout(io.StringIO()):
                with self.assertRaises(ProtocolError):
                    await run_replay(state, client, config)
            self.assertEqual(client.index, expected_count)
            self.assertFalse(any(p[0] == 0x30 for p, _ in client.actual))
            self.assertNotIn((REFRESH, True), client.actual)

    async def test_image_response_write_must_complete_before_next_packet(self):
        state, client, config = setup_replay()
        config["initialization_timeout"] = 1
        client.ack_release = asyncio.Event()
        with patch("sender.ble_sender.authorize_with_seller", return_value=True), redirect_stdout(io.StringIO()):
            task = asyncio.create_task(run_replay(state, client, config))
            try:
                await asyncio.wait_for(client.ack_entered.wait(), 3)
                self.assertEqual(client.index, 14)  # Three controls + eleven images.
                await asyncio.sleep(.025)
                self.assertEqual(client.index, 14)
                client.ack_release.set()
                await asyncio.wait_for(task, 3)
            finally:
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass


if __name__ == "__main__":
    unittest.main()
