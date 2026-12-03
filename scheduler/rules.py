"""Pure refresh rules. No files, network, collectors or BLE."""
from datetime import datetime
from zoneinfo import ZoneInfo

from renderer.calendar_utils import MONTHS
from renderer.codex_title import credit_display
from renderer.config import RenderConfig
from renderer.formatting import local_time, money, number, percentage, points, visible
from core.provider_registry import load_registry, load_display, displayed_ids
from renderer.balance_rows import display_rows


def display_snapshot(data, subscription, now):
    now = now.astimezone(ZoneInfo(RenderConfig().timezone))
    providers = data.get("providers") or {}
    codex = providers.get("codex") or {}
    cards, card_expiry = credit_display(codex, now)
    registry, sections = load_registry(), load_display()
    selected = displayed_ids(sections, registry)
    view = {"date": now.strftime("%Y-%m-%d"), "codex": {},
            "cards": cards, "card_expiry": card_expiry, "api": {},
            "sections": {name:{'title':section['title'], 'panel':section['panel'], 'rows':display_rows(data,section,registry)} for name,section in sections.items()}}
    events = {"quotas": {}, "reset_at": {}, "balances": {}, "currencies": {}, "health": {}, 'value_kinds':{},
              "cards": cards, "card_expiry": card_expiry}
    for key, names in (("codex", ("5h", "weekly")),):
        p = providers.get(key) or {}
        for name in names:
            period = ((p.get("periods") or {}).get(name) or {}) if visible(p) else {}
            label = f"{key}.{name}"
            view[key][name] = percentage(period.get("remaining_percent"))
            value = number(period.get("remaining_percent"))
            events["quotas"][label] = str(value) if value is not None else None
            reset = local_time(period.get("reset_at"), now.tzinfo)
            events["reset_at"][label] = reset.isoformat() if reset else None
            if key == "codex":
                view[key][name+"_reset"] = (reset.strftime("%H:%M") if name == "5h" else
                    f"{MONTHS[reset.month-1]} {reset.day} {reset:%H:%M}") if reset else None
    for key in (key for key in selected if key != 'codex'):
        p = providers.get(key) or {}
        value = p.get('available_value') if p.get('type') == 'account_value' else p.get("available_points" if key == "joyagent" else "available_balance")
        value = value if visible(p) else None
        parsed = number(value)
        events["balances"][key] = str(parsed) if parsed is not None else None
        events["currencies"][key] = p.get('unit') if p.get('type') == 'account_value' else "points" if key == "joyagent" else p.get("currency")
        events['value_kinds'][key] = p.get('value_kind') if p.get('type') == 'account_value' else p.get('balance_kind', 'account_wallet')
    for key, p in providers.items():
        if key not in selected:
            continue
        events["health"][key] = ("usable" if p.get("status") in {"ok", "partial"}
                                and p.get("freshness") == "fresh" else p.get("status"))
    details = codex.get("reset_credit_details") or {}
    events["card_list_complete"] = details.get("list_complete") is True and details.get("all_expirations_known") is True
    return {"view": view, "events": events}


def _time(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo is not None else None
    except (ValueError, AttributeError, TypeError):
        return None


def decide_refresh(current, previous, config, now, *, force=False, last_attempt_at=None):
    def decision(needed, *reasons): return {"refresh": needed, "reasons": list(reasons)}
    if force:
        return decision(True, "manual_force")
    last = _time((previous or {}).get("at"))
    old = (previous or {}).get("summary")
    attempt = _time(last_attempt_at)
    if attempt and (now-attempt).total_seconds() < config["debounce_seconds"]:
        return decision(False, "short_term_debounce")
    if not last or not isinstance(old, dict) or "view" not in old or "events" not in old:
        return decision(True, "first_run_without_valid_display_record")
    guard = max(last, attempt) if attempt else last
    if (now-guard).total_seconds() < config["debounce_seconds"]:
        return decision(False, "short_term_debounce")
    before, after = old["events"], current["events"]
    reasons = []
    if current["view"]["date"] != old["view"]["date"]:
        reasons.append("calendar_date_changed")
    codex_usable = before.get("health",{}).get("codex")=="usable" and after.get("health",{}).get("codex")=="usable"
    # Missing/recovered query data follows the ordinary 120-minute rule. It is
    # logged by the runner, but cannot manufacture a card/reset/currency event.
    for field in ("cards", "card_expiry", "card_list_complete", "plan"):
        if field not in after:
            continue
        if field != "plan" and not codex_usable:
            continue
        if before.get(field) != after.get(field):
            reasons.append(field+"_changed")
    for key in after.get("currencies",{}):
        if (before.get("health",{}).get(key)=="usable" and after.get("health",{}).get(key)=="usable"
                and before.get("currencies",{}).get(key)!=after["currencies"][key]):
            reasons.append("currencies_changed:"+key)
        if (before.get('health',{}).get(key)=='usable' and after.get('health',{}).get(key)=='usable'
                and before.get('value_kinds',{}).get(key) is not None
                and before['value_kinds'][key] != after.get('value_kinds',{}).get(key)):
            reasons.append('quota_mode_changed:'+key)
    for key, value in after["reset_at"].items():
        provider = key.split(".")[0]
        if before.get("health",{}).get(provider)!="usable" or after.get("health",{}).get(provider)!="usable":
            continue
        a, b = _time(before.get("reset_at", {}).get(key)), _time(value)
        if a and ((b and b > a) or (b is None and now >= a)):
            reasons.append("quota_reset:"+key)
    changed = current["view"] != old["view"]
    if changed:
        registry = load_registry()
        for key, value in after["quotas"].items():
            a, b = number(before.get("quotas", {}).get(key)), number(value)
            threshold = number(registry.get(key.split('.')[0], {}).get('important_change', '0'))
            if a is not None and b is not None and threshold > 0 and abs(a-b) >= threshold:
                reasons.append("quota_threshold:"+key)
        for key, value in after["balances"].items():
            a, b = number(before.get("balances", {}).get(key)), number(value)
            limit = number(registry.get(key, {}).get('important_change', '0'))
            if (a is not None and b is not None and limit > 0 and abs(a-b) >= limit
                    and before.get('value_kinds',{}).get(key) == after.get('value_kinds',{}).get(key)
                    and before.get("currencies", {}).get(key) == after["currencies"].get(key)):
                reasons.append("balance_threshold:"+key)
    if reasons:
        return decision(True, *reasons)
    if not changed:
        return decision(False, "display_unchanged")
    if (now-last).total_seconds() >= config["minimum_refresh_minutes"]*60:
        return decision(True, "minimum_interval_elapsed_and_display_changed")
    return decision(False, "ordinary_change_waiting_for_minimum_interval")
