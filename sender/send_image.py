"""Send one PNG; the project's dashboard is finalized on the same BLE connection."""
import argparse
import asyncio
from contextlib import nullcontext
from pathlib import Path

from sender.ble_sender import CONFIG_PATH, load_config, send_image, sender_lock, single_send_permission
from sender.common import ROOT, write_json
from sender.image_encoder import encode_png
from sender.protocol_adapter import image_packets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--dry-run", action="store_true", help="Validate/configure an offline send plan without any BLE operations")
    parser.add_argument("--allow-once", action="store_true", help="User-approved single invocation: memory-only write permission, zero connection retries")
    parser.add_argument("--dashboard", action="store_true", help="Validate dashboard fields and finalize its battery icon before upload on this same connection")
    parser.add_argument("--connect-timeout", type=float)
    parser.add_argument("--connect-retries", type=int)
    parser.add_argument("--scan-timeout", type=int)
    parser.add_argument("--refresh-observation-seconds", type=int)
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        if args.scan_timeout is not None:
            if not 1 <= args.scan_timeout <= 120: parser.error("Scan timeout must be 1..120")
            config["scan_timeout"] = args.scan_timeout
        if args.refresh_observation_seconds is not None:
            if not 0 <= args.refresh_observation_seconds <= 120: parser.error("Invalid refresh observation duration")
            config["refresh_observation_seconds"] = args.refresh_observation_seconds
        if args.connect_timeout is not None:
            if not 1 <= args.connect_timeout <= 120:
                parser.error("Connection timeout must be 1..120 seconds")
            config["connect_timeout"] = args.connect_timeout
        if args.connect_retries is not None:
            if args.connect_retries not in (0, 1, 2):
                parser.error("Connection retries must be 0, 1 or 2")
            config["connect_retries"] = args.connect_retries
        if args.dry_run:
            encoded = encode_png(args.image)
            planes = [(name, list(image_packets(plane, red=is_red, value_limit=244, rle_supported=True)))
                      for name, plane, is_red in (("bw", encoded.bw, False), ("red", encoded.red, True))]
            sizes = {name: {"rle_bytes": sum(len(frame) - 2 for frame in frames), "packets": len(frames)}
                     for name, frames in planes}
            plan = {"device": {"name": config["device_name"], "address": config["device_address"]},
                    "firmware": config["firmware"], "protocol": config["protocol"],
                    "image_sha256": encoded.source_sha256, "size": [encoded.width, encoded.height],
                    "bitplane_bytes": [len(encoded.bw), len(encoded.red)], "uncompressed_image_bytes": encoded.size_bytes,
                    "compression": sizes, "rle_payload_bytes": sum(s["rle_bytes"] for s in sizes.values()),
                    "application_writes_performed": 0, "rle_payload_limit": 242,
                    "runtime_requirements": ["live firmware/GATT match", "400x300 BWR driver from config notification",
                                             "original driver is 0x16 before INIT; no model override", "device confirms rle=1 and slot 0 exists",
                                             "MTU and no-response value size fit packets", "seller ECC check returns OK"],
                    "commands": ["01: initialize stored model 0x16", "31 00 00: select write slot 0", "01: upload initialization of stored model", "30: RLE BW 06/04 then red 07/05", "31 01 00: select slot 0 for display", "05: normal refresh"],
                    "scan": {"maximum_seconds": config["scan_timeout"], "stop_on_bound_identity": True},
                    "stored_driver_id_hex": config["expected_driver_id"], "init_command_hex": "01",
                    "model_override": False,
                    "write_response": {"control": True, "image": "per plane: 10 without response, then 1 with response"},
                    "delays_seconds": {"upload_init_minimum": 0.20, "inter_packet_added": 0, "last_image": 0.30},
                    "forbidden_commands": ["OTA", "clear", "ghost removal", "SET_TIME", "SET_SLIDE", "SLEEP", "pin configuration"],
                    "refresh_completion": "No reliable hardware completion receipt; manual screen confirmation required"}
            write_json(ROOT / "output/ble_send_plan.json", plan)
            print(f"Offline plan ready: {encoded.size_bytes} raw bitplane bytes -> {plan['rle_payload_bytes']} RLE payload bytes, zero BLE operations")
            return 0
        prepare_image = None
        if args.dashboard or args.image.resolve() == (ROOT / "output/dashboard.png").resolve():
            if args.image.resolve() != (ROOT / "output/dashboard.png").resolve():
                raise ValueError("--dashboard requires output/dashboard.png")
            from dashboard.check_dashboard import validate_dashboard
            from renderer.cli import render_file
            if not validate_dashboard()["allowed"]:
                raise ValueError("Dashboard display-field preflight blocked sending; no BLE operations")

            async def prepare_image(device):
                # Recheck freshness after scanning, then use only local data.
                if not validate_dashboard()["allowed"]:
                    raise ValueError("Dashboard became unavailable/stale before upload")
                await asyncio.to_thread(render_file, output_path=args.image, device_state=device)
                return await asyncio.to_thread(encode_png, args.image)

        permission = single_send_permission(config) if args.allow_once else nullcontext(config)
        with sender_lock(), permission as run_config:
            report = asyncio.run(send_image(args.image, run_config, prepare_image=prepare_image))
        if args.allow_once:
            report["one_time_write_permission"] = True
            report["write_permission_revoked"] = run_config["write_enabled"] is False
            write_json(ROOT / "output/ble_send_result.json", report)
            print("One-time write permission revoked; configuration file unchanged", flush=True)
        return 0 if report["status"] == "awaiting_visual_confirmation" else 1
    except Exception as exc:
        print(f"Send aborted ({type(exc).__name__}): {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
