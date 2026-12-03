"""Offline adapters for the original collector files. No API or renderer imports."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from provider_registry import load_registry, enabled_ids

ROOT = Path(__file__).resolve().parent
PROVIDERS = ("codex", "deepseek", "joyagent", "volcengine_agent_plan")
OPTIONAL_PROVIDERS = ("halion", "gpteam", "sheepapi")
SOURCE_STATUSES = {
    "ok", "unknown", "error", "auth_required", "not_installed",
    "not_subscribed", "not_configured", "unavailable", "invalid_data", "missing", "partial",
}


def iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp(value):
    """Reject naive/invalid times instead of silently inventing a timezone."""
    if not isinstance(value, str):
        return None
    try:
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.isoformat(timespec="seconds")
    except ValueError:
        return None


def decimal_value(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def quantity(value, *, nonnegative=True):
    value = decimal_value(value)
    if value is None or (nonnegative and value < 0):
        return None
    return format(value, "f")


def percent(value, *, remaining=False):
    value = decimal_value(value)
    if value is None or value < 0 or (remaining and value > 100):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def count(value):
    value = decimal_value(value)
    if value is None or value < 0 or value != value.to_integral_value():
        return None
    return int(value)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def read_document(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return (data, None) if isinstance(data, dict) else ({}, "invalid_data")
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError):
        return {}, "invalid_data"


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temp.replace(path)


def period(raw=None, *, codex=False):
    raw = raw if isinstance(raw, dict) else {}
    reset = timestamp(raw.get("resets_at_local") if codex else raw.get("reset_at"))
    if codex and reset is None:
        epoch = decimal_value(raw.get("resets_at_unix"))
        if epoch is not None:
            try:
                reset = datetime.fromtimestamp(float(epoch), timezone.utc).isoformat(timespec="seconds")
            except (OSError, OverflowError, ValueError):
                pass
    return {
        "remaining_percent": percent(raw.get("remaining_percent"), remaining=True),
        "used_percent": percent(raw.get("used_percent")),
        "used": quantity(raw.get("used")),
        "total": quantity(raw.get("total")),
        "reset_at": reset,
    }


def base_provider(key, raw, attempt, *, now, stale_hours, file_error=None):
    source_status = raw.get("status", "ok" if key == "codex" and raw else "unknown")
    source_status = source_status if source_status in SOURCE_STATUSES else "error"
    legacy_time = timestamp(raw.get("collected_at_local") if key == "codex" else raw.get("updated_at"))
    last_success = legacy_time if source_status in {"ok", "partial"} else None
    collected = timestamp(raw.get("collected_at")) or legacy_time
    basis = "collector_reported" if collected else "unknown"
    # A manually refreshed original source wins over an older attempt record.
    if attempt.get("source_fingerprint") == fingerprint(raw):
        source_status = attempt.get("status") if attempt.get("status") in SOURCE_STATUSES else "error"
        collected = timestamp(attempt.get("collected_at"))
        basis = "attempt_record" if collected else "unknown"
    else:
        attempt = {}
    status = file_error or source_status
    # A failed attempt's timestamp is not the age of the cached successful data.
    freshness_time = last_success if source_status not in {"ok", "partial"} else collected
    age = (now - datetime.fromisoformat(freshness_time)).total_seconds() if freshness_time else None
    freshness = "unknown" if age is None else ("stale" if age > stale_hours * 3600 or age < -300 else "fresh")
    if status in {"ok", "partial"} and freshness != "fresh":
        status = "stale"
    return {
        "status": status,
        "source_status": source_status,
        "collected_at": collected,
        "last_successful_collection_at": last_success,
        # Existing collectors' updated_at means query completion, NOT upstream update.
        "data_updated_at": timestamp(raw.get("data_updated_at")),
        "timestamp_basis": basis,
        "freshness": freshness,
        "error_code": (attempt.get("error_code") if attempt.get("error_code") in {
            "query_failed", "authentication_required", "cli_state_migration_blocked",
            "dependency_missing", "configuration_missing", "collector_error", "network_access_denied",
        } else None) if status not in {"ok", "stale"} else None,
    }


def reset_credit_metadata(value):
    """Optional allowlisted metadata; never propagate reset-card identifiers."""
    if not isinstance(value, dict):
        return None
    statuses = {"complete", "partial", "count_only", "unavailable", "invalid_data", "no_available_credits", "expiry_unavailable"}
    return {
        "status": value.get("status") if value.get("status") in statuses else "unavailable",
        "details_returned": value.get("details_returned") is True,
        "returned_count": count(value.get("returned_count")),
        "available_details_count": count(value.get("available_details_count")),
        "list_complete": value.get("list_complete") if type(value.get("list_complete")) is bool else None,
        "all_expirations_known": value.get("all_expirations_known") is True,
        "earliest_expires_at": timestamp(value.get("earliest_expires_at")),
        "expirations": [{"expires_at": timestamp(row.get("expires_at"))} for row in value.get("expirations", [])
                        if isinstance(row, dict)] if isinstance(value.get("expirations"), list) else [],
    }


def normalize_provider(key, raw, attempt=None, *, now=None, stale_hours=6, file_error=None):
    raw = raw if isinstance(raw, dict) else {}
    now = now or datetime.now(timezone.utc)
    out = base_provider(key, raw, attempt or {}, now=now, stale_hours=stale_hours, file_error=file_error)
    usable = out["status"] in {"ok", "partial", "stale"}
    values = raw if usable else {}
    if key in {"codex", "volcengine_agent_plan"}:
        names = ("5h", "weekly") if key == "codex" else ("5h", "weekly", "monthly")
        periods = {name: period() for name in names}
        source = values.get("limits" if key == "codex" else "periods")
        for entry in source if isinstance(source, list) else []:
            if not isinstance(entry, dict):
                continue
            if key == "codex":
                # Other model buckets may coexist; never substitute their quotas.
                if entry.get("bucket_id") != "codex":
                    continue
                name = {300: "5h", 10080: "weekly"}.get(entry.get("window_minutes"))
            else:
                name = entry.get("label")
            if name in periods:
                periods[name] = period(entry, codex=key == "codex")
        out["periods"] = periods
        if key == "codex":
            out["reset_credits"] = count(values.get("earned_reset_credits_available"))
            if "reset_credit_details" in raw:
                out["reset_credit_details"] = reset_credit_metadata(values.get("reset_credit_details"))
            required = [periods[n]["remaining_percent"] for n in names] + [out["reset_credits"]]
        else:
            tier = values.get("tier")
            out["tier"] = tier if tier in {"lite", "pro", "small", "medium", "large", "max"} else None
            required = [periods[n]["remaining_percent"] for n in names]
        required += [periods[n]["reset_at"] for n in names]
    elif key == "deepseek":
        currency = values.get("currency")
        out.update({
            "currency": currency if currency in {"CNY", "USD"} else None,
            "is_available": values.get("is_available") if isinstance(values.get("is_available"), bool) else None,
            "total_balance": quantity(values.get("total_balance"), nonnegative=False),
            "granted_balance": quantity(values.get("granted_balance"), nonnegative=False),
            "topped_up_balance": quantity(values.get("topped_up_balance"), nonnegative=False),
        })
        out["available_balance"] = out["total_balance"] if out["is_available"] is True else None
        if usable and out["is_available"] is False:
            out["status"] = "unavailable"
        required = [out["available_balance"], out["currency"]]
    elif key == "halion":
        currency = values.get("currency")
        out.update({
            "type": "balance",
            "currency": currency if isinstance(currency, str) and len(currency) == 3 and currency.isascii() and currency.isupper() and currency.isalpha() else None,
            "available_balance": quantity(values.get("available_balance"), nonnegative=False),
            "source": "web_api" if values.get("source") == "web_api" else None,
            "balance_kind": "account_wallet" if values.get("balance_kind") == "account_wallet" else None,
            "currency_source": values.get("currency_source") if values.get("currency_source") in {"api", "verified_frontend_wallet_contract"} else None,
            "dashboard_verified": values.get("dashboard_verified") is True,
        })
        required = [out["available_balance"], out["currency"], out["source"], out["balance_kind"]]
        if not out["dashboard_verified"]:
            out["available_balance"] = None
            required.append(None)
    elif key != 'joyagent':
        def unit(value):
            return value if isinstance(value, str) and re.fullmatch(r'[A-Z]{3}|credits?|points?|tokens?|额度', value) else None
        out.update(type='account_value', available_value=quantity(values.get('available_value'), nonnegative=False),
                   unit=unit(values.get('unit')), source='readonly_api' if values.get('source') == 'readonly_api' else None,
                   value_kind=values.get('value_kind') if values.get('value_kind') in {'account_wallet', 'key_quota', 'subscription_quota', 'spendable_quota'} else None,
                   unlimited=values.get('unlimited') is True,
                   display_period=values.get('display_period') if values.get('display_period') in {'daily','weekly','monthly'} else None,
                   dashboard_verified=values.get('dashboard_verified') is True)
        windows = values.get('windows')
        out['windows'] = {name: {field: quantity(row.get(field)) for field in ('total','used','remaining')}
                          for name, row in (windows.items() if isinstance(windows,dict) else [])
                          if name in {'daily','weekly','monthly'} and isinstance(row,dict)}
        required = [out['unit'], out['value_kind'], out['source']]
        if not out['unlimited']:
            required.append(out['available_value'])
    else:
        expirations = []
        source = values.get("expiring_points")
        for entry in source if isinstance(source, list) else []:
            if not isinstance(entry, dict):
                continue
            amount, expires = quantity(entry.get("points")), timestamp(entry.get("expire_at"))
            if amount is not None and expires is not None:
                expirations.append({"points": amount, "expires_at": expires})
        expirations.sort(key=lambda row: datetime.fromisoformat(row["expires_at"]))
        out.update({
            "available_points": quantity(values.get("remaining_points")),
            "unit": "points",
            "expires_at": expirations[0]["expires_at"] if expirations else None,
            "expirations": expirations,
        })
        required = [out["available_points"]]
    if out["status"] == "ok" and any(value is None for value in required):
        out["status"] = "partial" if any(value is not None for value in required) else "invalid_data"
    return out


def merge_sources(codex_path, usage_path, attempts_path, *, now=None, stale_hours=None, registry=None):
    now = now or datetime.now(timezone.utc)
    codex, codex_error = read_document(codex_path)
    usage, usage_error = read_document(usage_path)
    attempts, _ = read_document(attempts_path)
    raw_providers = usage.get("providers")
    raw_providers = raw_providers if isinstance(raw_providers, dict) else {}
    attempts = attempts.get("providers") if isinstance(attempts.get("providers"), dict) else {}
    providers = {}
    registry = registry if registry is not None else load_registry()
    selected = enabled_ids(registry)
    for key in selected:
        raw = codex if key == "codex" else raw_providers.get(key)
        error = codex_error if key == "codex" else usage_error
        if not isinstance(raw, dict) or not raw:
            error = error or "missing"
            raw = {}
        attempt = attempts.get(key) if isinstance(attempts.get(key), dict) else {}
        try:
            ttl = stale_hours if stale_hours is not None else registry[key]['cache_ttl_minutes']/60
            providers[key] = normalize_provider(key, raw, attempt, now=now, stale_hours=ttl, file_error=error)
        except (ValueError, TypeError, OverflowError):
            providers[key] = normalize_provider(key, {}, now=now, stale_hours=ttl, file_error="invalid_data")
    times = [p["last_successful_collection_at"] for p in providers.values() if p["last_successful_collection_at"]]
    return {
        "schema_version": "1.2.0",
        "generated_at": now.isoformat(timespec="seconds"),
        "dashboard_updated_at": max(times, key=datetime.fromisoformat) if times else None,
        "providers": providers,
    }
