"""Stage A: scan matching EPD devices, enumerate GATT, perform allowlisted reads.

Default: no writes, notifications, pairing, refresh or firmware commands.
--listen-seconds explicitly subscribes ONLY to EPD notifications (standard CCCD),
without sending any application command; intended for passive capability checks.
Run: python -m sender.ble_probe [--address ADDRESS | --name NRF_EPD_XXXX]
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import json
import math
import time

from bleak import BleakClient, BleakScanner
from sender.common import ROOT, now_iso, write_json

PREFIX = "NRF_EPD_"


def standard_uuid(short):
    return f"0000{short}-0000-1000-8000-00805f9b34fb"


READ_FIELDS = {
    standard_uuid("2a00"): "device_name",
    standard_uuid("2a24"): "model_number",
    standard_uuid("2a26"): "firmware_revision",
    standard_uuid("2a27"): "hardware_revision",
    standard_uuid("2a28"): "software_revision",
    standard_uuid("2a29"): "manufacturer",
    standard_uuid("2a19"): "battery_level",
    "62750003-d828-918d-fb46-b6c11c675aec": "epd_app_version",
}


async def discover_candidates(timeout=120, *, address=None, name=None):
    """Stop immediately on an exact bound identity; never pick the first neighbour."""
    candidates, matched = {}, asyncio.Event()

    def detected(device, advertisement):
        advertised_name = advertisement.local_name or device.name or ""
        if not advertised_name.startswith(PREFIX):
            return
        if address is not None and device.address.casefold() != address.casefold():
            return
        if expected_name is not None and advertised_name != expected_name:
            return
        candidates[device.address.casefold()] = (device, {
            "name": advertised_name, "address": device.address, "rssi": advertisement.rssi,
            "advertised_service_uuids": sorted(advertisement.service_uuids),
        })
        if address is not None and expected_name is not None:
            matched.set()

    expected_name = name
    # Keep the fresh Windows BLEDevice, including its platform identifier, for
    # BleakClient. Passing only a string would trigger a second implicit scan.
    async with BleakScanner(detection_callback=detected):
        if address is not None and expected_name is not None:
            try:
                await asyncio.wait_for(matched.wait(), timeout=timeout)
            except TimeoutError:
                pass
        else:
            # Without a full binding, scan the window to detect ambiguity.
            await asyncio.sleep(timeout)
    return sorted(candidates.values(), key=lambda item: (item[1]["name"], item[1]["address"]))


def select_candidate(candidates, *, address=None, name=None):
    selected = [(device, info) for device, info in candidates
                if (address is None or info["address"].casefold() == address.casefold())
                and (name is None or info["name"] == name)]
    return selected[0] if len(selected) == 1 else None


async def inspect_device(device, info, *, timeout=25, read_timeout=6, listen_seconds=0):
    report = {"device": info, "connection_established": False, "disconnect_confirmed": False,
              "services": [], "device_information": {}, "battery_percent": None,
              "notification_subscriptions": 0}
    client = BleakClient(device, timeout=timeout, pair=False)
    notifying = None
    try:
        await asyncio.wait_for(client.connect(), timeout=timeout)
        report["connection_established"] = bool(client.is_connected)
        report["negotiated_mtu"] = client.mtu_size
        for service in client.services:
            entry = {"uuid": service.uuid, "handle": service.handle, "characteristics": []}
            report["services"].append(entry)
            for characteristic in service.characteristics:
                item = {"uuid": characteristic.uuid, "handle": characteristic.handle,
                        "properties": list(characteristic.properties),
                        "descriptors": [{"uuid": d.uuid, "handle": d.handle} for d in characteristic.descriptors]}
                entry["characteristics"].append(item)
                if "write-without-response" in characteristic.properties:
                    item["max_write_without_response_size"] = characteristic.max_write_without_response_size
                field = READ_FIELDS.get(characteristic.uuid.lower())
                if field and "read" in characteristic.properties:
                    try:
                        value = bytes(await asyncio.wait_for(client.read_gatt_char(characteristic, use_cached=False), read_timeout))
                        if field == "battery_level":
                            level = value[0] if len(value) == 1 and value[0] <= 100 else None
                            report["battery_percent"] = level
                            item["read"] = {"field": field, "value": level}
                        else:
                            item["read"] = {"field": field, "hex": value.hex(),
                                            "text": value.decode("utf-8", errors="replace").rstrip("\0")}
                            report["device_information"][field] = item["read"]
                    except Exception as exc:
                        item["read"] = {"field": field, "error_type": type(exc).__name__}
                elif "read" in characteristic.properties:
                    item["read_skipped"] = "Unverified characteristic semantics"
        if listen_seconds:
            from sender.protocol_adapter import SessionState, validate_gatt, ProtocolError
            version = report["device_information"].get("epd_app_version", {}).get("text")
            characteristic = validate_gatt(client.services, version)
            state = SessionState()
            await asyncio.wait_for(client.start_notify(characteristic, lambda _, data: state.feed(data)), read_timeout)
            notifying = characteristic
            report["notification_subscriptions"] = 1
            await asyncio.sleep(listen_seconds)
            report["observed_capabilities"] = state.capabilities()
            report["notification_count"] = state.notification_count
            report["passive_listen_seconds"] = listen_seconds
            report["device_error"] = state.error
            report["capability_check"] = "incomplete"
            if state.ready:
                try:
                    state.validate_transfer("16")
                    report["capability_check"] = "confirmed"
                except ProtocolError:
                    report["capability_check"] = "incompatible"
            if state.error:
                report["capability_check"] = "invalid_notification"
        report["status"] = "ok"
    except Exception as exc:
        report["status"] = "connection_or_read_failed"
        report["error_type"] = type(exc).__name__
    finally:
        if notifying is not None and client.is_connected:
            with suppress(Exception):
                await asyncio.wait_for(client.stop_notify(notifying), timeout=5)
        with suppress(Exception):
            await asyncio.wait_for(client.disconnect(), timeout=6)
        report["disconnect_confirmed"] = not client.is_connected
    return report


async def probe(*, address=None, name=None, scan_timeout=120, connect_timeout=25, listen_seconds=0):
    report = {"probed_at": now_iso(), "application_writes_performed": 0,
              "notification_subscriptions": 0, "candidates": [], "scan_timeout_seconds": scan_timeout}
    started = time.monotonic()
    try:
        candidates = await discover_candidates(scan_timeout, address=address, name=name)
    except Exception as exc:
        return {**report, "status": "scan_failed", "error_type": type(exc).__name__,
                "scan_elapsed_seconds": round(time.monotonic() - started, 3)}
    report["scan_elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["candidates"] = [info for _, info in candidates]
    selected = select_candidate(candidates, address=address, name=name)
    if selected is None:
        report["status"] = "selection_required" if len(candidates) > 1 else "target_not_found"
        report["guidance"] = "Target not uniquely discovered within this bounded scan. Close other BLE connections and check advertising; no automatic retry."
        return report
    report.update(await inspect_device(*selected, timeout=connect_timeout, listen_seconds=listen_seconds))
    return report


def seconds(value):
    number = float(value)
    if not math.isfinite(number) or not 1 <= number <= 120:
        raise argparse.ArgumentTypeError("Timeout must be between 1 and 120 seconds")
    return number


def main():
    configured = json.loads((ROOT / "sender/device_config.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address")
    parser.add_argument("--name")
    parser.add_argument("--scan-timeout", type=seconds, default=configured["scan_timeout"])
    parser.add_argument("--connect-timeout", type=seconds, default=25)
    parser.add_argument("--listen-seconds", type=seconds, default=0,
                        help="Passive EPD notification subscription only; no application commands")
    parser.add_argument("--output", default=ROOT / "output/ble_probe.json")
    args = parser.parse_args()
    if args.address is None and args.name is None:
        args.address, args.name = configured["device_address"], configured["device_name"]
    report = asyncio.run(probe(address=args.address, name=args.name,
                              scan_timeout=args.scan_timeout, connect_timeout=args.connect_timeout,
                              listen_seconds=args.listen_seconds))
    write_json(args.output, report)
    print("Probe:", report["status"])
    for candidate in report["candidates"]:
        print(f"  {candidate['name']}  {candidate['address']}  RSSI={candidate['rssi']}")
    for service in report.get("services", []):
        print("Service:", service["uuid"])
        for item in service["characteristics"]:
            print("  ", item["uuid"], ", ".join(item["properties"]), item.get("read", ""))
    print("Report:", args.output)
    if "observed_capabilities" in report:
        print("Capabilities:", report["observed_capabilities"])
    return 0 if report["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
