"""Central device, layout, typography and colour configuration."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path


def configured_device_name():
    """Match battery telemetry to the locally configured display, if available."""
    path = Path(__file__).resolve().parents[1] / "sender/device_config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    name = data.get("device_name") if isinstance(data, dict) else None
    return name if isinstance(name, str) and name.startswith("NRF_EPD_") else None


@dataclass(frozen=True)
class RenderConfig:
    # Confirmed by the successful 400x300 physical BLE display test.
    width: int = 400
    height: int = 300
    design_width: int = 400
    design_height: int = 300
    resolution_confirmed: bool = True
    timezone: str = "Asia/Shanghai"
    black: tuple = (0, 0, 0)
    white: tuple = (255, 255, 255)
    red: tuple = (255, 0, 0)
    # Coordinates in the 400x300 design space, mapped BEFORE drawing at target size.
    panels: dict = field(default_factory=lambda: {
        "top": (0, 0, 400, 30),
        "api": (8, 38, 240, 178),
        "calendar": (248, 38, 392, 178),
        "codex": (8, 186, 240, 292),
        "volcengine": (248, 186, 392, 292),
    })
    header_slots: dict = field(default_factory=lambda: {
        "date": (8, 0, 88, 28), "weekday": (94, 0, 148, 28),
        "updated_label": (246, 0, 300, 28), "updated_time": (307, 0, 351, 28),
        "battery": (363, 9, 388, 22), "battery_terminal": (388, 13, 391, 18),
    })
    weekly_label_width: int = 40
    weekly_time_width: int = 38
    weekly_padding: int = 4
    calendar_header_height: int = 21
    calendar_padding: int = 2
    api_label_width: int = 108
    title_height: int = 24
    padding: int = 7
    codex_footer_height: int = 28
    codex_title_gap: int = 8
    codex_title_detail_min_size: int = 10
    font_sizes: dict = field(default_factory=lambda: {
        "top": 13, "title": 14, "title_detail": 12,
        "quota": 38, "footer": 11, "label": 13,
        "value": 18, "api_label": 14, "api_value": 18,
        "calendar_header": 12, "calendar_day": 13,
    })
    min_font_size: int = 8
    top_red_strip_height: int = 2
    battery_max_age_seconds: int = 6 * 3600
    # Provisional voltage bands, not calibrated capacity percentages.
    battery_thresholds_mv: tuple = (2600, 2800, 3000)
    device_name: str | None = field(default_factory=configured_device_name)
    cjk_font: str | None = None
    cjk_bold_font: str | None = None
    latin_font: str | None = None
    latin_bold_font: str | None = None

    @property
    def scale(self):
        return min(self.width / self.design_width, self.height / self.design_height)

    def box(self, box):
        return tuple(round(value * (self.width / self.design_width if i % 2 == 0 else self.height / self.design_height))
                     for i, value in enumerate(box))

    def unit(self, value):
        return max(1, round(value * self.scale))

    def font_path(self, *, latin=False, bold=False):
        selected = (self.latin_bold_font if bold else self.latin_font) if latin else (
            self.cjk_bold_font if bold else self.cjk_font)
        fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        if selected:
            if not Path(selected).is_file():
                raise FileNotFoundError(f"Configured font missing: {selected}")
            return str(selected)
        # Both text styles use the requested Bold faces; never substitute Songti.
        user_fonts = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "Microsoft/Windows/Fonts"
        names = ["arialbd.ttf"] if latin else ["msyhbd.ttc"]
        candidates = [folder / name for name in names for folder in (fonts, user_fonts)]
        for path in candidates:
            if path.is_file():
                return str(path)
        raise FileNotFoundError(f"Required Bold font missing: {names[0]}; no substitute font was used.")
