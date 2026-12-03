"""Offline protocol and failure tests. No hardware, network or collectors."""
import asyncio
import ast
from contextlib import redirect_stdout
import io
import random
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
from sender.common import ROOT
from sender.image_encoder import BLACK, WHITE, RED, encode_png, decode_image, EncodedImage
from sender.protocol_adapter import (
    DATA_UUID, SERVICE_UUID, FIRMWARE, INIT, SET_SLOT, DISPLAY_SLOT, REFRESH, ProtocolError,
    SessionState, image_packets, rle_decode, validate_gatt, authorize_with_seller,
)
from sender.ble_probe import select_candidate, discover_candidates, inspect_device
from sender.ble_sender import load_config, send_image, transfer_session, single_send_permission, write_once
from sender.rle_codec import compress, decode, split_codes, encode_chunks

TEST_DEVICE_CONFIG = ROOT / "tests/fixtures/device_config.json"
TEST_IMAGE = ROOT / "tests/fixtures/example_dashboard.png"


def state_ready(rle=True):
    state = SessionState()
    state.feed(bytes([0] * 7 + [0x16] + [0] * 6))
    state.feed(b"mtu=244 rle=1 intl=10" if rle else b"mtu=244")
    state.feed(b"sid=" + b"a" * 64)
    state.feed(b"slots=7 1 0")
    state.feed(b"clock_enable=1")
    return state


def report_empty():
    return dict(stage_seconds={}, application_write_attempts=0,
                gatt_writes_acknowledged=0, image_payload_bytes_acknowledged=0)


class FakeClient:
    is_connected = True
    mtu_size = 247

    def __init__(self, fail_at=None):
        self.writes, self.fail_at = [], fail_at
        self.responses = []
        self.state = None

    async def write_gatt_char(self, characteristic, payload, response):
        if (payload[0] != 0x30 and response is not True) or characteristic.uuid != DATA_UUID:
            raise AssertionError("Must use reviewed control/image write modes")
        self.writes.append(payload)
        self.responses.append(response)
        if len(self.writes) == self.fail_at:
            raise TimeoutError("Simulated uncertain delivery")
        if self.state is not None:
            state = self.state
            if payload == INIT:
                count = state.slot_count
                selected = 0 if count else -1
                state.feed(f"slots={count} 0 {selected}".encode())
                state.feed(b"mtu=244 rle=1" if state.rle_supported else b"mtu=244")
                state.feed(b"sid=" + b"a" * 64)
            elif payload in (SET_SLOT, DISPLAY_SLOT, REFRESH):
                mask = 0 if payload == DISPLAY_SLOT else 1
                state.feed(f"slots=8 0x{mask:x} 0".encode())



class FakeScanner:
    def __init__(self, advertisements=()):
        self.advertisements = advertisements
        self.callback = None
        self.started = self.stopped = False

    def factory(self, **kwargs):
        self.callback = kwargs["detection_callback"]
        return self

    async def __aenter__(self):
        self.started = True
        for device, advertisement in self.advertisements:
            self.callback(device, advertisement)
        return self

    async def __aexit__(self, *args):
        self.stopped = True


class EncodingTests(unittest.TestCase):
    def test_dashboard_roundtrip(self):
        encoded = encode_png(TEST_IMAGE)
        self.assertEqual((len(encoded.bw), len(encoded.red)), (15000, 15000))
        with Image.open(TEST_IMAGE) as image:
            self.assertEqual(decode_image(encoded).tobytes(), image.convert("RGB").tobytes())

    def test_known_bits_and_row_direction(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "pattern.png"
            image = Image.new("RGB", (400, 300), WHITE)
            for x, color in enumerate([WHITE, BLACK, RED, WHITE, BLACK, RED, WHITE, WHITE]):
                image.putpixel((x, 0), color)
            image.putpixel((399, 299), RED)
            image.save(path)
            encoded = encode_png(path)
            self.assertEqual((encoded.bw[0], encoded.red[0]), (0x93, 0xDB))
            self.assertEqual((encoded.bw[50], encoded.red[50]), (255, 255))
            self.assertEqual((encoded.bw[-1], encoded.red[-1]), (254, 254))

    def test_reject_images_without_converting(self):
        cases = [("RGB", (400, 300), (128, 128, 128), "PNG"),
                 ("RGB", (300, 400), WHITE, "PNG"),
                 ("RGB", (400, 300), WHITE, "JPEG"),
                 ("RGBA", (400, 300), (255, 255, 255, 0), "PNG"),
                 ("L", (400, 300), 255, "PNG")]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "invalid"
            for mode, size, color, fmt in cases:
                with self.subTest(mode=mode, size=size, color=color, fmt=fmt):
                    Image.new(mode, size, color).save(path, format=fmt)
                    with self.assertRaises(ValueError):
                        encode_png(path)


class ProtocolTests(unittest.TestCase):
    def test_one_time_permission_is_memory_only_and_revoked(self):
        before = TEST_DEVICE_CONFIG.read_bytes()
        for fail in (False, True):
            original = load_config(TEST_DEVICE_CONFIG)
            with self.subTest(fail=fail):
                try:
                    with single_send_permission(original) as permitted:
                        self.assertTrue(permitted["write_enabled"])
                        self.assertEqual(permitted["connect_retries"], 0)
                        self.assertFalse(original["write_enabled"])
                        if fail:
                            raise RuntimeError("Simulated send failure")
                except RuntimeError:
                    pass
                self.assertFalse(permitted["write_enabled"])
                self.assertEqual(TEST_DEVICE_CONFIG.read_bytes(), before)

    def test_flags_limits_and_payload_reassembly(self):
        plane = bytes(range(256)) * 59
        for red, flags in [(False, [6, 4]), (True, [7, 5])]:
            for limit in (20, 235, 244):
                with self.subTest(red=red, limit=limit):
                    packets = list(image_packets(plane, red=red, value_limit=limit, rle_supported=True))
                    self.assertEqual([packets[0][1], packets[1][1]], flags)
                    self.assertTrue(all(len(p) <= limit and p[0] == 0x30 for p in packets))
                    self.assertEqual(b"".join(decode(p[2:], maximum=len(plane)) for p in packets), plane)
        with self.assertRaises(ProtocolError):
            list(image_packets(plane, red=False, value_limit=235, rle_supported=False))

    def test_raw_and_chunked_configuration(self):
        raw = state_ready()
        self.assertTrue(raw.ready)
        raw.validate_display()
        self.assertEqual(raw.driver_id, 0x16)
        self.assertNotIn("a" * 64, repr(raw))
        state = SessionState()
        state.feed(b"chunk=0 len=14")
        state.feed(bytes([0] * 7))
        state.feed(bytes([3] + [0] * 6))
        state.feed(b"mtu=20")
        self.assertEqual(state.driver_id, 3)
        self.assertFalse(state.rle_supported)
        compressed = b"\x84\x00\x00\x02"  # seven zeroes, one driver byte
        state = SessionState()
        state.feed(b"chunk=0 len=4 rle=1")
        state.feed(compressed)
        self.assertEqual(state.driver_id, 2)

    def test_fail_closed_notifications(self):
        for message in (b"err=busy", b"UNREGISTERED!", b"mtu=1", b"sid=bad", b"chunk=0 len=10000"):
            with self.subTest(message=message):
                state = state_ready()
                state.feed(message)
                with self.assertRaises(ProtocolError):
                    state.check()
        for driver, slots in ((4, 7), (2, 7), (0x16, 0), (0x16, None)):
            state = state_ready()
            state.driver_id, state.slot_count = driver, slots
            with self.assertRaises(ProtocolError):
                state.validate_transfer()
        state = state_ready(False)
        with self.assertRaises(ProtocolError):
            state.validate_transfer()
        with self.assertRaises(ProtocolError):
            rle_decode(b"\xff\x00\xff\x00")
        with self.assertRaises(ProtocolError):
            rle_decode(b"\x01\x00")

    def test_gatt_firmware_matching(self):
        char = SimpleNamespace(uuid=DATA_UUID, properties=["write", "notify", "write-without-response"])
        services = SimpleNamespace(get_service=lambda uuid: SimpleNamespace(characteristics=[char]) if uuid == SERVICE_UUID else None)
        self.assertIs(validate_gatt(services, FIRMWARE), char)
        with self.assertRaises(ProtocolError):
            validate_gatt(services, "v1.10-nrf5")
        char.properties = ["write"]
        with self.assertRaises(ProtocolError):
            validate_gatt(services, FIRMWARE)

    def test_seller_slot_mask_formats_and_unselected_sentinel(self):
        for message, expected_mask, expected_selected in (
            (b"slots=7 0x01 -1", "1", -1),
            (b"slots=7 0X01 0", "1", 0),
            (b"slots=7 10 0", "10", 0),
            (b"slots=7 1 -1 \r\n", "1", -1),
            (b"slots=7", None, None)):
            with self.subTest(message=message):
                state = state_ready()
                state.feed(message)
                state.validate_transfer()
                self.assertEqual(state.slot_count, 7)
                self.assertEqual(state.slot_used_mask, expected_mask)
                self.assertEqual(state.selected_slot, expected_selected)

    def test_invalid_slot_fields_fail_closed_with_safe_format_diagnostics(self):
        for message in (b"slots=7 0x80 -1", b"slots=7 auth-secret 0", b"slots=7 1 -2", b"slots=7 1 7"):
            state = state_ready()
            state.feed(message)
            with self.subTest(message=message), self.assertRaises(ProtocolError):
                state.validate_transfer()
            self.assertIsNotNone(state.capabilities()["slot_notification_shape"])
            self.assertNotIn("auth-secret", repr(state.capabilities()))

    def test_seller_check_fail_closed_without_secret_logging(self):
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def geturl(self): return "https://epdiy.cn/ecc/check"
            def read(self, maximum): return b"OK\n"
        with patch("sender.protocol_adapter.urlopen", return_value=Response()) as urlopen:
            self.assertTrue(authorize_with_seller("a" * 64))
            request = urlopen.call_args.args[0]
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.data, b"hash=" + b"a" * 64)
        with patch("sender.protocol_adapter.urlopen", side_effect=TimeoutError):
            self.assertFalse(authorize_with_seller("a" * 64))


class TransferTests(unittest.IsolatedAsyncioTestCase):
    async def run_transfer(self, client, auth=True, state=None):
        config = load_config(TEST_DEVICE_CONFIG)
        config["refresh_observation_seconds"] = 0
        encoded = EncodedImage(400, 300, b"\xff" * 15000, b"\xff" * 15000, "offline")
        report = report_empty()
        state = state or state_ready()
        client.state = state
        with patch("sender.ble_sender.authorize_with_seller", return_value=auth), patch("sender.ble_sender.asyncio.sleep", new_callable=AsyncMock), redirect_stdout(io.StringIO()):
            await transfer_session(client, SimpleNamespace(uuid=DATA_UUID, max_write_without_response_size=244), encoded,
                                   state, config, report)
        return report

    async def test_success_is_not_screen_confirmation(self):
        client = FakeClient()
        report = await self.run_transfer(client)
        self.assertEqual(client.writes[0], INIT)
        self.assertEqual(INIT, b"\x01")
        self.assertEqual(client.writes[1], SET_SLOT)
        self.assertEqual(client.writes[-1], REFRESH)
        self.assertEqual(client.writes[-2], DISPLAY_SLOT)
        self.assertEqual(len(client.writes), 7)
        self.assertEqual(client.responses, [True, True, True, False, False, True, True])
        self.assertEqual(report["image_payload_bytes_acknowledged"], 0)
        self.assertEqual(report["image_payload_bytes_written"], 464)
        self.assertEqual(report["gatt_writes_acknowledged"], 5)
        self.assertTrue(report["data_write_complete"])
        self.assertEqual(report["status"], "awaiting_visual_confirmation")
        self.assertIsNone(report["screen_refresh_confirmed"])

    async def test_uncertain_write_never_retries_or_refreshes(self):
        client = FakeClient(fail_at=3)
        with self.assertRaises(TimeoutError):
            await self.run_transfer(client)
        self.assertEqual(len(client.writes), 3)
        self.assertEqual(client.writes.count(INIT), 2)
        self.assertNotIn(REFRESH, client.writes)

    async def test_authorization_or_driver_failure_prevents_image(self):
        for auth, driver in ((False, 0x16), (True, 2), (True, 4)):
            state, client = state_ready(), FakeClient()
            state.driver_id = driver
            with self.assertRaises(ProtocolError):
                await self.run_transfer(client, auth, state)
            self.assertEqual(client.writes, [INIT] if driver == 0x16 else [])

    async def test_capability_missing_prevents_slot_and_image(self):
        for rle, slots in ((False, 7), (True, 0)):
            state, client = state_ready(rle), FakeClient()
            state.slot_count = slots
            with self.assertRaises(ProtocolError):
                await self.run_transfer(client, state=state)
            self.assertEqual(client.writes, [INIT])

    async def test_no_settings_calendar_sleep_or_unapproved_commands(self):
        client = FakeClient()
        await self.run_transfer(client)
        self.assertEqual(set(p[0] for p in client.writes), {1, 0x31, 0x30, 5})
        self.assertEqual(client.writes.count(INIT), 2)
        self.assertEqual(client.writes.count(SET_SLOT), 1)
        self.assertEqual(client.writes.count(DISPLAY_SLOT), 1)
        self.assertEqual(client.writes.count(REFRESH), 1)

    async def test_disabled_gate_does_not_scan(self):
        config = load_config(TEST_DEVICE_CONFIG)
        config["write_enabled"] = False
        with TemporaryDirectory() as folder, patch("sender.ble_sender.discover_candidates", new_callable=AsyncMock) as discover, redirect_stdout(io.StringIO()):
            report = await send_image(TEST_IMAGE, config, report_path=Path(folder) / "report.json")
            discover.assert_not_called()
            self.assertEqual(report["application_write_attempts"], 0)
            self.assertEqual(report["status"], "failed")

    async def test_scan_filters_unrelated_identities(self):
        candidates = {"private": (SimpleNamespace(name="Unrelated", address="do-not-log"),
                                  SimpleNamespace(local_name="Unrelated")),
                      "target": (SimpleNamespace(name="NRF_EPD_TEST", address="AA:BB"),
                                 SimpleNamespace(local_name="NRF_EPD_TEST", rssi=-50, service_uuids=[]))}
        scanner = FakeScanner(candidates.values())
        with patch("sender.ble_probe.BleakScanner", side_effect=scanner.factory), patch("sender.ble_probe.asyncio.sleep", new_callable=AsyncMock):
            result = await discover_candidates(1)
        self.assertEqual(len(result), 1)
        self.assertNotIn("do-not-log", repr(result))
        self.assertIsNone(select_candidate(result + result))
        self.assertIsNone(select_candidate(result, address="other"))
        self.assertIsNotNone(select_candidate(result, address="aa:bb", name="NRF_EPD_TEST"))

    async def test_parameterized_init_and_unapproved_controls_never_written(self):
        client, state = FakeClient(), state_ready()
        for payload in (b"\x01\x02", b"\x01\x16", b"\x02", b"\x06", b"\x33\x00\x00", b"\x31\x01\x01"):
            with self.subTest(payload=payload), self.assertRaises(ProtocolError):
                await write_once(client, SimpleNamespace(uuid=DATA_UUID), payload, 1, state, report_empty())
        self.assertEqual(client.writes, [])

    async def test_bound_scan_stops_early_and_returns_fresh_windows_device(self):
        target = SimpleNamespace(name="NRF_EPD_TEST", address="AA:BB", details=object())
        scanner = FakeScanner([
            (SimpleNamespace(name="NRF_EPD_OTHER", address="private-other"),
             SimpleNamespace(local_name="NRF_EPD_OTHER", rssi=-10, service_uuids=[])),
            (target, SimpleNamespace(local_name="NRF_EPD_TEST", rssi=-30, service_uuids=[]))])
        with patch("sender.ble_probe.BleakScanner", side_effect=scanner.factory):
            result = await asyncio.wait_for(discover_candidates(120, address="aa:bb", name="NRF_EPD_TEST"), timeout=0.5)
        self.assertTrue(scanner.started and scanner.stopped)
        self.assertEqual(len(result), 1)
        self.assertIs(result[0][0], target)
        self.assertNotIn("private-other", repr(result))

    async def test_bound_scan_timeout_stops_without_connection_or_retries(self):
        scanner = FakeScanner()
        with patch("sender.ble_probe.BleakScanner", side_effect=scanner.factory) as factory:
            result = await discover_candidates(1, address="AA:BB", name="NRF_EPD_TEST")
        self.assertEqual(result, [])
        self.assertEqual(factory.call_count, 1)
        self.assertTrue(scanner.stopped)

    async def test_partial_binding_does_not_pick_first_of_multiple_devices(self):
        advertisements = [(SimpleNamespace(name="NRF_EPD_TEST", address=address),
                           SimpleNamespace(local_name="NRF_EPD_TEST", rssi=-30, service_uuids=[]))
                          for address in ("AA", "BB")]
        scanner = FakeScanner(advertisements)
        with patch("sender.ble_probe.BleakScanner", side_effect=scanner.factory), patch("sender.ble_probe.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await discover_candidates(120, name="NRF_EPD_TEST")
        sleep.assert_awaited_once_with(120)
        self.assertEqual(len(result), 2)
        self.assertIsNone(select_candidate(result, name="NRF_EPD_TEST"))

    async def test_live_gatt_name_mismatch_stops_before_notifications_or_writes(self):
        class Client:
            is_connected = False
            async def connect(self): self.is_connected = True
            async def disconnect(self): self.is_connected = False
            async def read_gatt_char(self, *args, **kwargs): return b"wrong-device-name"

        config = load_config(TEST_DEVICE_CONFIG)
        config.update(write_enabled=True, connect_retries=0)
        device, client = object(), Client()
        info = {"name": config["device_name"], "address": config["device_address"]}
        with TemporaryDirectory() as folder, patch("sender.ble_sender.discover_candidates", new=AsyncMock(return_value=[(device, info)])), patch("sender.ble_sender.BleakClient", return_value=client), redirect_stdout(io.StringIO()):
            report = await send_image(TEST_IMAGE, config, report_path=Path(folder) / "report.json")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["application_write_attempts"], 0)
        self.assertTrue(report["disconnect_confirmed"])

    async def test_full_dashboard_capabilities_arrive_only_after_bare_init(self):
        state = SessionState()
        state.feed(bytes([0] * 7 + [0x16]))  # Exactly what the passive real probe sees.

        class InitializingClient(FakeClient):
            async def write_gatt_char(self, characteristic, payload, response):
                await super().write_gatt_char(characteristic, payload, response)
                if payload == INIT:
                    for message in (b"mtu=244 rle=1", b"slots=7 1 0", b"sid=" + b"a" * 64):
                        state.feed(message)
                elif payload in (SET_SLOT, DISPLAY_SLOT, REFRESH):
                    state.feed(b"slots=8 0x0 0" if payload == DISPLAY_SLOT else b"slots=8 0x1 0")

        client, report, config = InitializingClient(), report_empty(), load_config(TEST_DEVICE_CONFIG)
        config["refresh_observation_seconds"] = 0
        image = encode_png(TEST_IMAGE)
        with patch("sender.ble_sender.authorize_with_seller", return_value=True), patch("sender.ble_sender.asyncio.sleep", new_callable=AsyncMock), redirect_stdout(io.StringIO()):
            await transfer_session(client, SimpleNamespace(uuid=DATA_UUID, max_write_without_response_size=244),
                                   image, state, config, report)
        self.assertEqual(client.writes[0], b"\x01")
        self.assertEqual(client.writes[1], b"\x31\x00\x00")
        self.assertEqual(client.writes[-2:], [b"\x31\x01\x00", b"\x05"])
        self.assertEqual(len(client.writes), 34)
        self.assertEqual(report["image_packets_written"], 29)
        self.assertEqual(report["image_payload_bytes_written"], 6577)
        self.assertEqual(report["gatt_writes_acknowledged"], 7)
        self.assertEqual(report["image_payload_bytes_acknowledged"], 411)
        self.assertFalse(report["driver_override_sent"])
        self.assertEqual(report["driver_id"], "16")
        self.assertIsNone(report["screen_refresh_confirmed"])


class RleTests(unittest.TestCase):
    def test_known_control_codes(self):
        self.assertEqual(compress(b"a" * 130), b"\xffa")
        self.assertEqual(compress(b"abc"), b"\x02abc")
        self.assertEqual(compress(b"a" * 131), b"\xffa\x00a")

    def test_boundaries_and_deterministic_fuzz(self):
        rng = random.Random(42)
        for size in (1, 2, 3, 127, 128, 130, 131, 300, 15000):
            for data in (b"\x00" * size, bytes(rng.randrange(256) for _ in range(size))):
                for limit in (18, 233, 242):
                    with self.subTest(size=size, limit=limit):
                        chunks = encode_chunks(data, limit=limit)
                        self.assertTrue(all(len(c) <= limit for c in chunks))
                        self.assertEqual(b"".join(decode(c, maximum=len(data)) for c in chunks), data)
                        self.assertEqual(decode(b"".join(chunks), maximum=len(data)), data)
        for malformed in (b"\x80", b"\x03ab"):
            with self.assertRaises(ValueError):
                decode(malformed, maximum=15000)
        with self.assertRaises(ValueError):
            list(split_codes(b"\x7f" + b"a" * 128, limit=18))

    def test_dashboard_rle_reconstructs_original_pixels(self):
        image = encode_png(TEST_IMAGE)
        recovered = []
        for red, plane in ((False, image.bw), (True, image.red)):
            packets = list(image_packets(plane, red=red, value_limit=235, rle_supported=True))
            recovered.append(b"".join(decode(p[2:], maximum=15000) for p in packets))
        rebuilt = EncodedImage(400, 300, *recovered, image.source_sha256)
        with Image.open(TEST_IMAGE) as source:
            self.assertEqual(decode_image(rebuilt).tobytes(), source.convert("RGB").tobytes())

    def test_matches_pinned_reference_pure_functions(self):
        # Execute ONLY these two reviewed, pure functions; never imports or BLE code.
        source = ROOT / "sender/reference/agentming/bleprobe.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {"rle_compress", "rle_chunks"}]
        self.assertEqual(len(functions), 2)
        namespace = {}
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"), namespace)
        image = encode_png(TEST_IMAGE)
        for red, plane in ((False, image.bw), (True, image.red)):
            packed = namespace["rle_compress"](plane)
            self.assertEqual(compress(plane), packed)
            self.assertEqual(list(image_packets(plane, red=red, value_limit=235, rle_supported=True)),
                             namespace["rle_chunks"](packed, int(red)))


class PassiveProbeTests(unittest.IsolatedAsyncioTestCase):
    async def inspect(self, listen):
        data = SimpleNamespace(uuid=DATA_UUID, handle=1, descriptors=[],
                               properties=["write", "write-without-response", "notify"],
                               max_write_without_response_size=244)
        version = SimpleNamespace(uuid="62750003-d828-918d-fb46-b6c11c675aec", handle=2,
                                  properties=["read"], descriptors=[])
        service = SimpleNamespace(uuid=SERVICE_UUID, handle=1, characteristics=[data, version])

        class Services(list):
            def get_service(self, uuid):
                return service if uuid == SERVICE_UUID else None

        class Client:
            is_connected = False
            mtu_size = 247
            services = Services([service])
            subscriptions = 0
            async def connect(self): self.is_connected = True
            async def disconnect(self): self.is_connected = False
            async def read_gatt_char(self, *args, **kwargs): return FIRMWARE.encode()
            async def start_notify(self, characteristic, callback):
                assert characteristic is data
                self.subscriptions += 1
                for message in (bytes([0] * 7 + [0x16]), b"slots=7 1 0", b"clock_enable=1",
                                b"sid=" + b"a" * 64, b"mtu=244 rle=1"):
                    callback(characteristic, message)
            async def stop_notify(self, characteristic): pass
            async def write_gatt_char(self, *args, **kwargs):
                raise AssertionError("Passive probe must not send application commands")

        client = Client()
        with patch("sender.ble_probe.BleakClient", return_value=client), patch("sender.ble_probe.asyncio.sleep", new_callable=AsyncMock):
            report = await inspect_device(object(), {"name": "NRF_EPD_TEST"}, listen_seconds=listen)
        self.assertTrue(report["disconnect_confirmed"])
        self.assertEqual(report["status"], "ok")
        return report, client

    async def test_default_probe_does_not_subscribe(self):
        report, client = await self.inspect(0)
        self.assertEqual(client.subscriptions, 0)
        self.assertEqual(report["notification_subscriptions"], 0)
        self.assertNotIn("observed_capabilities", report)

    async def test_passive_capabilities_without_commands_or_secret_logs(self):
        report, client = await self.inspect(5)
        self.assertEqual(client.subscriptions, 1)
        self.assertEqual(report["capability_check"], "confirmed")
        caps = report["observed_capabilities"]
        self.assertTrue(caps["rle_supported"])
        self.assertEqual(caps["slot_count"], 7)
        self.assertEqual(caps["driver_id"], "16")
        self.assertTrue(caps["clock_supported"])
        self.assertIsNone(caps["active_display_mode"])
        self.assertIsNone(caps["slideshow_enabled"])
        self.assertNotIn("a" * 64, repr(report))


if __name__ == "__main__":
    unittest.main()
