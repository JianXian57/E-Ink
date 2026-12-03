"""Offline dashboard_v1 send preflight. Never changes data or connects to BLE."""
import argparse
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from dashboard.dashboard_data import ROOT, atomic_json, read_document, timestamp
from renderer.formatting import money, number, percentage, points, visible
from core.provider_registry import load_registry, load_display, displayed_ids
from renderer.balance_rows import row_value


def check_dashboard(data, *, now=None):
    now = now or datetime.now(timezone.utc)
    providers = data.get("providers") or {}
    report = {"allowed": False, "checked_at": now.isoformat(timespec="seconds"),
              "providers": {}, "warnings": [], "errors": [], "usable_providers": []}

    def require(condition, key, field):
        if not condition:
            report["errors"].append(f"{key}: required display field unavailable: {field}")

    def valid_percent(value):
        parsed = number(value)
        return parsed is not None and 0 <= parsed <= 100 and percentage(value) != "--"

    def display_field(value, valid, key, field):
        if value is None:
            report["warnings"].append(f"{key}: missing {field}; displaying --")
        else:
            require(valid,key,field)

    registry, sections = load_registry(), load_display()
    for key in displayed_ids(sections, registry):
        p = providers.get(key) or {}
        report["providers"][key] = {name: p.get(name) for name in ("status", "source_status", "freshness", "collected_at")}
        usable = (p.get("status") in {"ok", "partial"} and p.get("source_status") in {"ok", "partial"}
                  and p.get("freshness") == "fresh" and not p.get("error_code"))
        collected = timestamp(p.get("collected_at"))
        age = (now - datetime.fromisoformat(collected)).total_seconds() if collected else None
        usable = usable and age is not None and -300 <= age <= registry[key]['cache_ttl_minutes'] * 60
        if not usable:
            if not visible(p):
                report["warnings"].append(f"{key}: unavailable/auth_required/stale; displaying --; other platforms continue")
                report["providers"][key]["display"] = "unavailable"
                continue
            # Inconsistent externally supplied JSON must not let the unmodified
            # template display a stale value with a forged 'fresh' flag.
            report["errors"].append(f"{key}: unsafe visible data conflicts with authentication/freshness")
            continue
        if p.get("status") == "partial" or p.get("source_status") == "partial":
            report["warnings"].append(f"{key}: partial status retained; validating actual display fields")
        if key in {"codex", "volcengine_agent_plan"}:
            for name in (("5h", "weekly") if key == "codex" else ("5h", "weekly", "monthly")):
                period = (p.get("periods") or {}).get(name) or {}
                display_field(period.get("remaining_percent"), valid_percent(period.get("remaining_percent")), key, f"periods.{name}.remaining_percent")
                if key == "codex":
                    display_field(period.get("reset_at"), timestamp(period.get("reset_at")) is not None, key, f"periods.{name}.reset_at")
                else:
                    absent = [field for field in ("used", "total", "reset_at") if period.get(field) is None]
                    if absent:
                        report["warnings"].append(f"{key}: periods.{name} missing optional fields: {', '.join(absent)}")
            if key == "codex":
                credits = p.get("reset_credits")
                display_field(credits, type(credits) is int and credits >= 0, key, "reset_credits")
                # Card expiry metadata is optional; template explicitly supports --.
        elif registry[key]['data_type'] == 'account_value':
            require(p.get('source') == 'readonly_api', key, 'verified read-only API source')
            require(p.get('value_kind') in {'account_wallet','key_quota','subscription_quota','spendable_quota'}, key, 'value_kind')
            require(p.get('unlimited') is True or number(p.get('available_value')) is not None or p.get('available_value') is None, key, 'available_value')
        elif key == "joyagent":
            if points(p.get("available_points")) == "--":
                report["warnings"].append("joyagent: missing points; displaying --; other platforms continue")
                report["providers"][key]["display"] = "unavailable"
        else:
            if money(p.get("available_balance"),p.get("currency"))=="--":
                report["warnings"].append(f"{key}: missing/unsupported balance or currency; displaying --")
            if key == "deepseek":
                require(p.get("is_available") is True or p.get("available_balance") is None, key, "is_available")
            elif key == 'halion':
                require(p.get("available_balance") is None or (p.get("dashboard_verified") is True and p.get("balance_kind") == "account_wallet"),
                        key, "verified account_wallet")
        if registry[key]['data_type'] == 'account_value':
            rows = [row for section in sections.values() for row in section['rows'] if row.get('provider') == key]
            if any(row_value(row,p) != row.get('placeholder','--') for row in rows):
                report['usable_providers'].append(key)
            continue
        quantities = ([((p.get("periods") or {}).get(n) or {}).get("remaining_percent") for n in ("5h","weekly","monthly")]
                      if key in {"codex","volcengine_agent_plan"} else [p.get("available_points" if key=="joyagent" else "available_balance")])
        meaningful = (any(valid_percent(value) for value in quantities) if key in {"codex","volcengine_agent_plan"}
            else points(p.get("available_points"))!="--" if key=="joyagent"
            else money(p.get("available_balance"),p.get("currency"))!="--")
        if meaningful:
            report["usable_providers"].append(key)
    report["allowed"] = not report["errors"]
    return report


def validate_dashboard(input_path=ROOT / "data/merged_dashboard_data.json",
                       report_path=ROOT / "output/dashboard_preflight.json"):
    """Same field gate for the command line and the explicit dashboard sender."""
    data, error = read_document(input_path)
    schema, schema_error = read_document(ROOT / "schemas/dashboard.schema.json")
    if error or schema_error or not Draft202012Validator(schema, format_checker=FormatChecker()).is_valid(data):
        report = {"allowed": False, "warnings": [], "errors": ["Dashboard input/schema missing or invalid"]}
    else:
        report = check_dashboard(data)
    atomic_json(report_path, report)
    for warning in report["warnings"]:
        print("WARNING:", warning, flush=True)
    for error in report["errors"]:
        print("BLOCKED:", error, flush=True)
    print("Dashboard preflight: " + ("allowed" if report["allowed"] else "blocked"), flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "data/merged_dashboard_data.json")
    parser.add_argument("--report", type=Path, default=ROOT / "output/dashboard_preflight.json")
    args = parser.parse_args()
    report = validate_dashboard(args.input, args.report)
    return 0 if report["allowed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
