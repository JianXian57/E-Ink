"""Coarse, provisional voltage-band icon. Never an estimated capacity percent."""
from dashboard.device_state import battery_status


def battery_band(device_state, config, now):
    if not config.device_name or not isinstance(device_state, dict) or device_state.get("device_name") != config.device_name:
        return None
    battery = device_state.get("battery") or {}
    if battery_status(battery, now=now, max_age_seconds=config.battery_max_age_seconds) != "ok":
        return None
    return 1 + sum(battery["voltage_mv"] >= limit for limit in config.battery_thresholds_mv)


def draw_battery(painter, boxes, device_state, now):
    cfg = painter.config
    box = boxes["battery"]
    painter.rectangle(box, outline=cfg.white)
    painter.rectangle(boxes["battery_terminal"], fill=cfg.white)
    level = battery_band(device_state, cfg, now)
    x0, y0, x1, y1 = box
    inset = cfg.unit(2)
    if level is not None:
        for index in range(level):
            left = x0 + inset + round(index * (x1 - x0 - 2 * inset) / 4)
            right = x0 + inset + round((index + 1) * (x1 - x0 - 2 * inset) / 4) - cfg.unit(1)
            painter.rectangle((left, y0 + inset, right, y1 - inset), fill=cfg.white)
