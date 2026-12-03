"""Offline, allowlisted sanitization and dynamic image comparison. No BLE imports."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from sender.common import ROOT, write_json
from sender.image_encoder import encode_png
from sender.protocol_adapter import DATA_UUID, VERSION_UUID, image_packets, image_response_modes
from sender.rle_codec import decode

FIXTURE = ROOT / "sender/fixtures/epdiy_success.sanitized.json"
GOLDEN_IMAGE = ROOT / "sender/fixtures/dashboard_golden.png"


def sanitize(trace):
    """Export only reviewed protocol bytes; discard identity and wall-clock fields."""
    records = []
    secrets = []
    base = trace["records"][0]["relative_ms"]
    for source in trace["records"]:
        record = {key: source[key] for key in (
            "seq", "direction", "method", "characteristic_uuid", "length", "result", "duration_ms")
                  if key in source}
        record["relative_ms"] = round(source["relative_ms"] - base, 4)
        data = bytes.fromhex(source.get("hex") or "")
        if source["direction"] == "TX":
            safe_control = data in (b"", b"\x01", b"\x31\x00\x00", b"\x31\x01\x00", b"\x05")
            safe_image = len(data) >= 4 and data[0] == 0x30 and data[1] in (4, 5, 6, 7)
            if source["characteristic_uuid"] != DATA_UUID or not (safe_control or safe_image):
                raise ValueError("Trace includes an unreviewed TX; refusing export")
            record["hex"] = data.hex()
        elif data.startswith(b"sid="):
            secrets.extend((data[4:].decode("ascii"), data[4:].hex(), data.hex()))
            record.update(hex=None, redacted="authorization")
        elif (data in (b"slots=8 0x1 0", b"slots=8 0x0 0", b"clock_enable=0", b"mtu=244 rle=1")
              or source["characteristic_uuid"] == VERSION_UUID and data == b"v1.10-gr5513"):
            record["hex"] = data.hex()
        else:
            record.update(hex=None, redacted="configuration_or_telemetry")
            if source["seq"] == 3 and len(data) == 14:
                record["driver_hex"] = f"{data[7]:02x}"
        records.append(record)
    result = {"schema": "epdiy-sanitized-golden-v1", "capture_complete": trace["capture_complete"],
              "manual_screen_success": trace["counts"]["screen_observation"]["success"], "records": records}
    serialized = json.dumps(result)
    if any(secret in serialized for secret in secrets):
        raise ValueError("Sanitized fixture still contains private authorization material")
    return result


def image_writes(fixture):
    return [r for r in fixture["records"] if r["direction"] == "TX"
            and r["method"].startswith("writeValue") and (r.get("hex") or "").startswith("30")]


def compare(fixture, image_path):
    encoded = encode_png(image_path)
    recorded = image_writes(fixture)
    results = {}
    for name, red, plane in (("bw", False, encoded.bw), ("red", True, encoded.red)):
        rows = [r for r in recorded if bytes.fromhex(r["hex"])[1] & 1 == int(red)]
        actual = [bytes.fromhex(r["hex"]) for r in rows]
        generated = list(image_packets(plane, red=red, value_limit=244, rle_supported=True))
        golden_stream = b"".join(p[2:] for p in actual)
        local_stream = b"".join(p[2:] for p in generated)
        results[name] = {
            "packets": len(actual), "rle_bytes": len(golden_stream),
            "rle_sha256": hashlib.sha256(golden_stream).hexdigest(),
            "rle_stream_byte_identical": golden_stream == local_stream,
            "all_packet_bytes_identical": actual == generated,
            "decoded_plane_identical": decode(golden_stream, maximum=len(plane)) == plane,
            "write_response_modes_identical": [r["method"] == "writeValueWithResponse" for r in rows]
                == list(image_response_modes(len(generated))),
        }
    return {"source_image_sha256": encoded.source_sha256, "records": len(fixture["records"]),
            "tx": sum(r["direction"] == "TX" for r in fixture["records"]),
            "rx": sum(r["direction"] == "RX" for r in fixture["records"]),
            "manual_screen_success": fixture["manual_screen_success"], "planes": results,
            "ble_operations_performed": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT / "output/ble_trace.json")
    parser.add_argument("--image", type=Path, default=GOLDEN_IMAGE,
                        help="Use the original captured PNG for exact packet regression; newer dashboards have different image bytes")
    args = parser.parse_args()
    fixture = sanitize(json.loads(args.source.read_text(encoding="utf-8")))
    write_json(FIXTURE, fixture)
    report = compare(fixture, args.image)
    write_json(ROOT / "output/ble_golden_comparison.json", report)
    print(json.dumps(report, indent=2))
    return 0 if all(all(p[k] for k in ("rle_stream_byte_identical", "all_packet_bytes_identical",
                                     "decoded_plane_identical", "write_response_modes_identical"))
                    for p in report["planes"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
