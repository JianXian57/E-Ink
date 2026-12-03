"""Render normalized JSON to a PNG without contacting any platform."""
import argparse
import json
import io
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker
from dashboard.dashboard_data import ROOT, atomic_json, read_document
from renderer.config import RenderConfig
from renderer.render_dashboard import TEMPLATES, render_dashboard
from dashboard.device_state import STATE_PATH, read_device_state


def render_file(input_path=ROOT / "data/merged_dashboard_data.json", output_path=ROOT / "output/dashboard.png",
                *, config=None, template="dashboard_v1", device_state=None, device_state_path=STATE_PATH):
    """Render local files, optionally with telemetry from the current BLE session."""
    config = config or RenderConfig()
    data = json.loads(Path(input_path).read_text(encoding="utf-8-sig"))
    schema = json.loads((ROOT / "schemas/dashboard.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(data)
    if device_state is None:
        device_state = read_device_state(device_state_path, max_age_seconds=config.battery_max_age_seconds)
    subscription_state = {}  # Configured balance panels no longer use retired plan metadata.
    image, bounds = render_dashboard(data, template=template, config=config, device_state=device_state,
                                     subscription_state=subscription_state)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    from core.atomic_files import atomic_bytes
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    atomic_bytes(output_path, buffer.getvalue())
    atomic_json(output_path.with_suffix(".layout.json"), {
        "template": template, "resolution_confirmed": config.resolution_confirmed,
        "size": list(image.size), "palette": sorted(color for _, color in image.getcolors(maxcolors=4)), "texts": bounds,
    })
    return image, bounds


def main():
    defaults = RenderConfig()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "data/merged_dashboard_data.json")
    parser.add_argument("--output", type=Path, default=ROOT / "output/dashboard.png")
    parser.add_argument("--template", choices=TEMPLATES, default="dashboard_v1")
    parser.add_argument("--width", type=int, default=defaults.width)
    parser.add_argument("--height", type=int, default=defaults.height)
    parser.add_argument("--timezone", default=defaults.timezone)
    parser.add_argument("--font", help="Chinese TrueType/OpenType font; default Windows SimHei")
    parser.add_argument("--device-state", type=Path, default=STATE_PATH)
    args = parser.parse_args()
    try:
        config = RenderConfig(width=args.width, height=args.height, timezone=args.timezone,
                              cjk_font=args.font, cjk_bold_font=args.font)
        image, bounds = render_file(args.input, args.output, config=config, template=args.template,
                                    device_state_path=args.device_state)
    except Exception as exc:
        parser.exit(1, f"Render failed ({type(exc).__name__}); check input schema, dimensions and fonts.\n")
    print(f"Rendered: {args.output} ({image.width}x{image.height}, black/white/red)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
