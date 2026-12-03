"""Single-target, single-image BLE send. No retries after application writes begin."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
import json
import math
from pathlib import Path
import time

from bleak import BleakClient
from dashboard.device_state import read_device_state, save_battery_observation
from sender.ble_probe import discover_candidates, select_candidate
from sender.common import ROOT, now_iso, write_json
from sender.image_encoder import WIDTH, HEIGHT, encode_png
from sender.protocol_adapter import (
    DATA_UUID, VERSION_UUID, FIRMWARE, PROTOCOL_ID, DRIVERS, INIT, SET_SLOT, DISPLAY_SLOT, REFRESH,
    ProtocolError, SessionState, authorize_with_seller, image_packets, image_response_modes, validate_gatt, data_characteristic,
)

CONFIG_PATH = ROOT / "sender/device_config.json"


@contextmanager
def single_send_permission(config):
    """Authorize one invocation in memory; never enable the config file."""
    permitted = dict(config)
    permitted["write_enabled"] = True
    permitted["connect_retries"] = 0
    try:
        yield permitted
    finally:
        permitted["write_enabled"] = False


def load_config(path=CONFIG_PATH):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("protocol") != PROTOCOL_ID or data.get("firmware") != FIRMWARE:
        raise ProtocolError("Configuration is not the reviewed protocol/firmware")
    if data.get("width") != WIDTH or data.get("height") != HEIGHT:
        raise ProtocolError("Configured dimensions differ from the reviewed 400x300 target")
    if not data.get("device_name", "").startswith("NRF_EPD_") or not data.get("device_address"):
        raise ProtocolError("An explicit NRF_EPD target name and address are required")
    for key in ("scan_timeout", "connect_timeout", "operation_timeout", "initialization_timeout"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not 1 <= value <= 120:
            raise ProtocolError(f"Invalid timeout: {key}")
    if type(data.get("connect_retries")) is not int or not 0 <= data["connect_retries"] <= 2:
        raise ProtocolError("Connect retries must be 0, 1 or 2")
    wait = data.get("refresh_observation_seconds")
    if isinstance(wait, bool) or not isinstance(wait, (float, int)) or not math.isfinite(wait) or not 0 <= wait <= 120:
        raise ProtocolError("Invalid refresh observation interval")
    expected_driver = data.get("expected_driver_id")
    if expected_driver != "16":
        raise ProtocolError("This bound device must retain its observed SSD1683 model 0x16")
    return data


@contextmanager
def sender_lock():
    """Prevent two instances writing to the same project target concurrently."""
    import os
    path = ROOT / "sender/.ble_send.lock"
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ProtocolError("Another BLE sender is active") from None
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ProtocolError("Another BLE sender is active") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


async def wait_for_metadata(client, state, timeout, *, configuration_only=False):
    deadline = asyncio.get_running_loop().time() + timeout
    while (state.driver_id is None if configuration_only else not state.ready):
        state.check()
        if not client.is_connected:
            raise ProtocolError("Disconnected during initialization")
        if asyncio.get_running_loop().time() >= deadline:
            raise ProtocolError("Required configuration/MTU/RLE/slot/authorization metadata missing; no image data was sent")
        await asyncio.sleep(0.05)
    state.check()


async def wait_for_update(client, state, timeout, predicate, reason):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        state.check()
        if not client.is_connected:
            raise ProtocolError("Disconnected while waiting for a fresh capability notification")
        if asyncio.get_running_loop().time() >= deadline:
            raise ProtocolError(reason)
        await asyncio.sleep(0.01)
    state.check()


def metadata_versions(state):
    return state.slot_update_count, state.mtu_update_count, state.sid_update_count


async def wait_for_fresh_metadata(client, state, timeout, before):
    await wait_for_update(client, state, timeout,
                          lambda: all(a > b for a, b in zip(metadata_versions(state), before)),
                          "INIT did not return fresh slot/MTU/authorization metadata; no further write is safe")


async def write_once(client, characteristic, payload, timeout, state, report, *, response=True):
    """A failed or timed-out write is never replayed: it may already be applied."""
    state.check()
    if not client.is_connected:
        raise ProtocolError("Disconnected; transfer stopped without reinitializing or refreshing")
    if characteristic.uuid.lower() != DATA_UUID:
        raise ProtocolError("Attempt to use an unreviewed characteristic")
    image = len(payload) >= 4 and payload[0] == 0x30 and payload[1] in {4, 5, 6, 7}
    if payload not in (INIT, SET_SLOT, DISPLAY_SLOT, REFRESH) and not image:
        raise ProtocolError("Only stored-model INIT, slot-0 write/display selection, RLE image and normal REFRESH are allowed")
    if type(response) is not bool or (not image and not response):
        raise ProtocolError("Write response mode differs from the reviewed control/image sequence")
    if payload == INIT:
        report["initialization_attempted"] = True
        report["initialization_attempt_count"] = report.get("initialization_attempt_count", 0) + 1
    elif payload == SET_SLOT:
        report["slot_selection_attempted"] = True
    elif payload == DISPLAY_SLOT:
        report["display_slot_selection_attempted"] = True
    elif payload == REFRESH:
        report["refresh_command_attempted"] = True
    report["application_write_attempts"] += 1
    await asyncio.wait_for(client.write_gatt_char(characteristic, payload, response=response), timeout)
    report["write_calls_completed"] = report.get("write_calls_completed", 0) + 1
    if response:
        report["gatt_writes_acknowledged"] += 1
    state.check()


async def transfer_session(client, characteristic, encoded, state, config, report, *, prepare_image=None):
    def stage(name):
        report["stage"] = name
        print(name, flush=True)

    started = time.monotonic()
    stage("verifying_original_driver_before_model_init")
    await wait_for_metadata(client, state, config["initialization_timeout"], configuration_only=True)
    # A parameterized INIT can persist the model; use the seller's bare INIT.
    state.validate_display(config["expected_driver_id"])
    # Golden Trace has two distinct INIT stages, not a retry of a failed write.
    stage("connection_initialization_stored_model_16")
    before = metadata_versions(state)
    await write_once(client, characteristic, INIT, config["operation_timeout"], state, report)
    await wait_for_fresh_metadata(client, state, config["initialization_timeout"], before)
    state.validate_transfer(config["expected_driver_id"])
    report["driver_id"] = f"{state.driver_id:02x}"
    report["driver_model"] = DRIVERS[state.driver_id]
    report["init_command_hex"] = INIT.hex()
    report["driver_override_sent"] = False
    report["verified_resolution"] = [WIDTH, HEIGHT]
    report["stage_seconds"]["initialization"] = round(time.monotonic() - started, 3)

    stage("validating_with_seller")
    started = time.monotonic()
    authorized_sid = state.sid  # Memory only; never add this to diagnostics.
    report["seller_authorization_ok"] = await asyncio.to_thread(authorize_with_seller, authorized_sid, 8)
    if not report["seller_authorization_ok"]:
        raise ProtocolError("Seller authorization was not confirmed; no image or refresh command was sent")
    report["stage_seconds"]["authorization"] = round(time.monotonic() - started, 3)

    async def slot_command(payload, stage_name, accepted_key):
        stage(stage_name)
        before_slot = state.slot_update_count
        await write_once(client, characteristic, payload, config["operation_timeout"], state, report)
        await wait_for_update(client, state, config["initialization_timeout"],
                              lambda: state.slot_update_count > before_slot,
                              "Missing fresh slot notification; no further command was sent")
        if state.selected_slot != 0 or not state.slot_count:
            raise ProtocolError("Slot notification did not confirm selection of slot 0")
        # Observations only: do not infer undocumented mask business semantics.
        report.setdefault("slot_observations", []).append({
            "stage": stage_name, "count": state.slot_count,
            "mask": state.slot_used_mask, "selected": state.selected_slot})
        report[accepted_key] = True

    await slot_command(SET_SLOT, "selecting_image_slot_0", "slot_selection_command_accepted")
    stage("upload_initialization_stored_model_16")
    before = metadata_versions(state)
    await write_once(client, characteristic, INIT, config["operation_timeout"], state, report)
    upload_init_ack = time.monotonic()
    await wait_for_fresh_metadata(client, state, config["initialization_timeout"], before)
    state.validate_transfer(config["expected_driver_id"])
    if state.sid != authorized_sid or state.selected_slot != 0:
        raise ProtocolError("Upload initialization changed authorization identity or slot selection")
    report["device_value_limit"] = state.value_limit
    report["negotiated_mtu"] = client.mtu_size
    value_limit = min(state.value_limit, client.mtu_size - 3,
                      characteristic.max_write_without_response_size, 244)
    if value_limit < 20:
        raise ProtocolError("Negotiated GATT value size is too small")
    report["packet_value_limit"] = value_limit
    report["pixel_bytes_per_packet"] = value_limit - 2
    report["image_flag_dialect"] = "slot-rle-bw-06-04-red-07-05"
    report["compression_used"] = True
    report["image_data_acknowledgement"] = "per_plane_10_without_response_then_1_with_response"
    if prepare_image is not None:
        stage("finalizing_image_with_current_connection_telemetry")
        started = time.monotonic()
        encoded = await asyncio.wait_for(prepare_image(), timeout=config["operation_timeout"])
        if (encoded.width, encoded.height) != (WIDTH, HEIGHT):
            raise ProtocolError("Finalized image dimensions differ from reviewed target")
        state.check()
        report["image_sha256"] = encoded.source_sha256
        report["same_connection_image_finalized"] = True
        report["stage_seconds"]["image_finalization"] = round(time.monotonic() - started, 3)
    frames_by_plane = [(name, list(image_packets(plane, red=is_red, value_limit=value_limit,
                                               rle_supported=state.rle_supported)))
                       for name, plane, is_red in (("bw", encoded.bw, False), ("red", encoded.red, True))]
    report["plane_compression"] = {name: {"uncompressed_bytes": len(plane),
                                         "rle_bytes": sum(len(frame) - 2 for frame in frames),
                                         "packets": len(frames)}
                                   for (name, frames), plane in zip(frames_by_plane, (encoded.bw, encoded.red))}
    report["expected_image_payload_bytes"] = sum(p["rle_bytes"] for p in report["plane_compression"].values())
    # Seller's upload waits 200ms after INIT; metadata waiting counts toward it.
    await asyncio.sleep(max(0, 0.20 - (time.monotonic() - upload_init_ack)))
    stage("writing_image_bitplanes")
    started = time.monotonic()
    async with asyncio.timeout(120):
        for name, frames in frames_by_plane:
            for index, (frame, response) in enumerate(zip(frames, image_response_modes(len(frames)))):
                # Await every native write, including the two ATT response barriers.
                await write_once(client, characteristic, frame, config["operation_timeout"], state, report, response=response)
                report["image_payload_bytes_written"] = report.get("image_payload_bytes_written", 0) + len(frame) - 2
                if response:
                    report["image_payload_bytes_acknowledged"] += len(frame) - 2
                report["image_packets_written"] = report.get("image_packets_written", 0) + 1
                if index == 0 or index + 1 == len(frames):
                    print(f"  {name}: {index + 1}/{len(frames)} write calls completed", flush=True)
    report["data_write_complete"] = True
    report["stage_seconds"]["image_data"] = round(time.monotonic() - started, 3)
    await asyncio.sleep(0.30)
    await slot_command(DISPLAY_SLOT, "selecting_written_slot_0_for_display", "display_slot_selection_command_accepted")
    started = time.monotonic()
    await slot_command(REFRESH, "requesting_normal_refresh", "refresh_command_accepted")
    report["stage_seconds"]["refresh_request"] = round(time.monotonic() - started, 3)
    stage("observing_refresh_without_retransmission")
    started = time.monotonic()
    deadline = started + config["refresh_observation_seconds"]
    while time.monotonic() < deadline:
        state.check()
        if not client.is_connected:
            report["disconnected_during_refresh_observation"] = True
            break
        await asyncio.sleep(min(0.25, max(0, deadline - time.monotonic())))
    report["stage_seconds"]["refresh_observation"] = round(time.monotonic() - started, 3)
    state.check()
    # No reliable hardware BUSY/refresh-complete message is defined by the seller.
    report["status"] = "awaiting_visual_confirmation"
    report["screen_refresh_confirmed"] = None
    stage("data_and_refresh_request_complete_manual_screen_check_required")


async def send_image(path, config, *, report_path=ROOT / "output/ble_send_result.json", prepare_image=None):
    encoded = encode_png(path)
    report = {
        "started_at": now_iso(), "device": {"name": config["device_name"], "address": config["device_address"]},
        "protocol": PROTOCOL_ID, "image_sha256": encoded.source_sha256,
        "image_size": [encoded.width, encoded.height], "uncompressed_image_bytes": encoded.size_bytes,
        "expected_image_payload_bytes": None,
        "status": "not_started", "stage": "preflight", "connection_established": False,
        "application_write_attempts": 0, "gatt_writes_acknowledged": 0,
        "image_payload_bytes_acknowledged": 0, "image_payload_bytes_written": 0,
        "image_packets_written": 0, "image_data_acknowledgement": "not_started",
        "initialization_attempted": False, "slot_selection_attempted": False,
        "slot_selection_command_accepted": False,
        "display_slot_selection_attempted": False, "display_slot_selection_command_accepted": False,
        "data_write_complete": False, "refresh_command_attempted": False,
        "refresh_command_accepted": False, "screen_refresh_confirmed": None,
        "stage_seconds": {}, "disconnect_confirmed": False,
    }
    client, characteristic, subscribed = None, None, False
    state = SessionState()
    last_valid_battery = None

    def on_notification(_, data):
        nonlocal last_valid_battery
        state.feed(data)
        if state.battery_status == "ok" and state.battery_collected_at is not None:
            last_valid_battery = state.battery_observation()

    async def finalize_image():
        # Passive, bounded wait on the SAME connection; never adds a BLE request.
        deadline = asyncio.get_running_loop().time() + 1.0
        while last_valid_battery is None and asyncio.get_running_loop().time() < deadline:
            state.check()
            if not client.is_connected:
                raise ProtocolError("Disconnected before image finalization; no image was sent")
            await asyncio.sleep(0.05)
        device = read_device_state()
        if last_valid_battery is not None:
            try:
                device = save_battery_observation(last_valid_battery, device_name=config["device_name"])
                report["device_state_saved_before_image"] = True
            except OSError as exc:
                device = {"device_name": config["device_name"], "battery": last_valid_battery}
                report["device_state_saved_before_image"] = False
                report["device_state_error_type"] = type(exc).__name__
        if device.get("device_name") != config["device_name"]:
            device = {"device_name": config["device_name"], "battery": {"status": "unavailable"}}
        battery = device.get("battery") or {}
        report["battery_for_image"] = {k: battery.get(k) for k in ("voltage_mv", "collected_at", "status")}
        report["battery_for_image"]["selection"] = ("current_connection" if last_valid_battery is not None
            else "recent_cache" if battery.get("status") == "ok" else "unavailable")
        return await prepare_image(device)
    started = time.monotonic()
    try:
        if config.get("write_enabled") is not True:
            raise ProtocolError("Stage C has not been approved; write_enabled is false. Use --dry-run first")
        report["stage"] = "scanning_configured_target"
        scan_start = time.monotonic()
        candidates = await discover_candidates(config["scan_timeout"], address=config["device_address"], name=config["device_name"])
        selected = select_candidate(candidates, address=config["device_address"], name=config["device_name"])
        if selected is None:
            raise ProtocolError("Configured target was not uniquely found within the scan timeout; no automatic scan retry")
        device, _ = selected
        report["stage_seconds"]["scan"] = round(time.monotonic() - scan_start, 3)
        report["stage"] = "connecting"
        connect_start = time.monotonic()
        for attempt in range(config["connect_retries"] + 1):
            client = BleakClient(device, timeout=config["connect_timeout"], pair=False)
            try:
                await asyncio.wait_for(client.connect(), timeout=config["connect_timeout"])
                break
            except Exception:
                with suppress(Exception):
                    await asyncio.wait_for(client.disconnect(), timeout=6)
                if attempt == config["connect_retries"]:
                    raise ProtocolError("Connection failed before application writes; no image or refresh was sent") from None
                await asyncio.sleep(0.5)
        report["connection_established"] = bool(client.is_connected)
        report["stage_seconds"]["connect"] = round(time.monotonic() - connect_start, 3)
        report["stage"] = "verifying_live_firmware_and_gatt"
        live_name = bytes(await asyncio.wait_for(client.read_gatt_char("00002a00-0000-1000-8000-00805f9b34fb", use_cached=False),
                                               config["operation_timeout"])).decode("utf-8").rstrip("\0")
        if live_name != config["device_name"]:
            raise ProtocolError("Live GATT device name differs from the configured target")
        report["live_device_name_verified"] = True
        characteristic = data_characteristic(client.services)
        await asyncio.wait_for(client.start_notify(characteristic, on_notification), config["operation_timeout"])
        subscribed = True
        version = bytes(await asyncio.wait_for(client.read_gatt_char(VERSION_UUID, use_cached=False),
                                              config["operation_timeout"])).decode("utf-8").rstrip("\0")
        characteristic = validate_gatt(client.services, version)
        report["firmware"] = version
        await transfer_session(client, characteristic, encoded, state, config, report,
                               prepare_image=finalize_image if prepare_image is not None else None)
    except Exception as exc:
        report["status"] = "failed"
        report["error_type"] = type(exc).__name__
        report["error"] = str(exc) if isinstance(exc, ProtocolError) else "Operation failed; see stage and error_type. No command was retried."
        print(f"Stopped at {report['stage']}: {report['error']}", flush=True)
    finally:
        if client is not None:
            if subscribed and client.is_connected:
                with suppress(Exception):
                    await asyncio.wait_for(client.stop_notify(characteristic), timeout=5)
            with suppress(Exception):
                await asyncio.wait_for(client.disconnect(), timeout=6)
            report["disconnect_confirmed"] = not client.is_connected
        report["notification_count"] = state.notification_count
        report["observed_capabilities"] = state.capabilities()
        report["notification_parse_or_device_error"] = state.error
        report["latest_battery_notification_status"] = state.battery_status
        if state.battery_collected_at is not None:
            try:
                save_battery_observation(last_valid_battery or state.battery_observation(), device_name=config["device_name"])
                report["device_state_saved"] = True
            except OSError as exc:
                # Cache failure cannot change an already completed transmission.
                report["device_state_saved"] = False
                report["device_state_error_type"] = type(exc).__name__
        report["finished_at"] = now_iso()
        report["total_seconds"] = round(time.monotonic() - started, 3)
        write_json(report_path, report)
    return report
