"""Independent device telemetry cache. No BLE, account or renderer dependencies."""
from datetime import datetime, timezone
import json
from pathlib import Path

from core.paths import ROOT

STATE_PATH = ROOT / "data/device_state.json"
DEFAULT_MAX_AGE_SECONDS = 6 * 3600


def aware_time(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo is not None and result.utcoffset() is not None else None
    except (ValueError, TypeError, AttributeError):
        return None


def battery_status(battery, *, now=None, max_age_seconds=DEFAULT_MAX_AGE_SECONDS):
    now = now or datetime.now(timezone.utc)
    if not isinstance(battery, dict):
        return "unavailable"
    value, collected = battery.get("voltage_mv"), aware_time(battery.get("collected_at"))
    if battery.get("status") == "invalid_data":
        return "invalid_data"
    if type(value) is not int or not 1000 <= value <= 6000 or collected is None:
        return "unavailable"
    age = (now - collected).total_seconds()
    return "ok" if 0 <= age <= max_age_seconds else "stale"


def read_device_state(path=STATE_PATH, *, now=None, max_age_seconds=DEFAULT_MAX_AGE_SECONDS):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("battery"), dict):
            raise ValueError("Invalid device state")
    except (OSError, ValueError):
        return {"schema_version": "1.0.0", "battery": {"voltage_mv": None, "collected_at": None, "status": "unavailable"}}
    data["battery"]["status"] = battery_status(data["battery"], now=now, max_age_seconds=max_age_seconds)
    return data


def save_battery_observation(observation, *, device_name, path=STATE_PATH, now=None):
    """Allowlist telemetry only; never store SID, pin configuration or raw RX."""
    now = now or datetime.now(timezone.utc)
    collected = aware_time(observation.get("collected_at"))
    device_time = aware_time(observation.get("device_time"))
    value = observation.get("voltage_mv")
    value = value if type(value) is int and 1000 <= value <= 6000 else None
    battery = {"voltage_mv": value, "voltage_unit": "mV", "unit_assumed": True,
               "collected_at": collected.isoformat() if collected else None,
               "device_time": device_time.isoformat() if device_time else None,
               "status": "invalid_data" if observation.get("status") == "invalid_data" else "unavailable",
               "source": observation.get("source") if observation.get("source") in {"ble_notification", "browser_trace"} else "unknown"}
    battery["status"] = battery_status(battery, now=now)
    observed_status = battery["status"]
    # A transient invalid/older notification must not erase a recent good sample
    # or relabel its original reception time as a new successful collection.
    previous = read_device_state(path, now=now)
    prior = previous.get("battery") or {}
    if (previous.get("device_name") == device_name and prior.get("status") == "ok"
            and (battery["status"] != "ok" or aware_time(prior["collected_at"]) > collected)):
        battery = prior
    data = {"schema_version": "1.0.0", "device_name": device_name, "battery": battery}
    data["last_observation"] = {"status": observed_status,
        "collected_at": collected.isoformat() if collected else None}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(path)
    return data
