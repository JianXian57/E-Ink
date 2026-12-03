"""Optional one-shot refresh. Reuses original collectors; no authentication changes."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from dashboard.dashboard_data import ROOT, PROVIDERS, OPTIONAL_PROVIDERS, atomic_json, fingerprint, iso_now, read_document
from core.provider_registry import enabled_ids, load_registry


def refresh_codex():
    from collectors.codex_collection import query_codex
    def run(args, timeout):
        return subprocess.run([sys.executable,*map(str,args)],cwd=ROOT,capture_output=True,
            encoding="utf-8",errors="replace",timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
    raw,diagnostic,_=query_codex(run,ROOT/"data/automation"/("manual-"+uuid.uuid4().hex+"-codex.json"),240)
    atomic_json(ROOT/"output/automation/codex_last_query.json",{"at":iso_now(),**diagnostic})
    if raw is not None:
        atomic_json(ROOT/"codex_quota.json",raw)
        return "ok",None
    atomic_json(ROOT/"output/automation/codex_last_failure.json",{"at":iso_now(),**diagnostic})
    return ("auth_required","authentication_required") if diagnostic["category"]=="authentication" else ("error","query_failed")


def ark_gate():
    from collectors.volcengine_collector import find_arkcli, _run_cli
    cli = find_arkcli()
    if not cli:
        return "not_installed", "dependency_missing"
    try:
        proc = _run_cli(cli, ["auth", "status", "--format", "json"])
        payload = json.loads(proc.stdout)
        if isinstance(payload, dict) and payload.get("logged_in") is True and proc.returncode == 0:
            return "ok", None
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict) and error.get("type") == "state_migration":
            return "error", "cli_state_migration_blocked"
        return "auth_required", "authentication_required"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "error", "query_failed"


def collect_existing(key):
    """Keep original query logic; verify identity and locks without restoring cookies."""
    from collectors.collect_all import _collect_one
    from core.runtime_checks import require_user_context
    require_user_context()
    # JoyAgent now owns its profile guard so manual-login and scheduled entry
    # points are equally protected; do not acquire its non-reentrant lock twice.
    return _collect_one(key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=tuple(load_registry()), action="append")
    args = parser.parse_args()
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8")
    from core.runtime_checks import require_user_context
    try:
        require_user_context()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    from collectors import common
    common.load_env_file()
    usage_path = ROOT / "data/ai_usage.json"
    attempts_path = ROOT / "data/collection_attempts.json"
    attempts, _ = read_document(attempts_path)
    records = attempts.get("providers")
    records = records if isinstance(records, dict) else {}
    successes = 0
    for key in dict.fromkeys(args.provider or enabled_ids()):
        print(f"Refreshing {key} ...", flush=True)
        usage, _ = read_document(usage_path)
        providers = usage.get("providers")
        providers = providers if isinstance(providers, dict) else {}
        error = None
        if key == "codex":
            status, error = refresh_codex()
            raw, _ = read_document(ROOT / "codex_quota.json")
        else:
            status, error = ark_gate() if key == "volcengine_agent_plan" else ("ok", None)
            if status == "ok":
                try:
                    raw = collect_existing(key)
                except Exception:
                    raw = {"status": "error", "updated_at": None}
                status = raw.get("status", "error")
                previous = providers.get(key) or {}
                if status not in {"ok", "partial"} and previous.get("status") in {"ok", "partial"}:
                    # Keep successful values and their original timestamp; the
                    # separate attempt record still reports this failure honestly.
                    raw = previous
                providers[key] = raw
                atomic_json(usage_path, {"collected_at": iso_now(), "providers": providers})
            else:
                raw = providers.get(key) or {}
            if status not in {"ok", "partial"} and error is None:
                error = {"auth_required": "authentication_required", "not_installed": "dependency_missing",
                         "not_configured": "configuration_missing"}.get(status, "collector_error")
        records[key] = {"status": status, "collected_at": iso_now(), "error_code": error,
                        "source_fingerprint": fingerprint(raw)}
        # Persist after each platform so later failures do not discard earlier results.
        atomic_json(attempts_path, {"providers": records})
        successes += status in {"ok", "partial"}
        print(f"  {status}" + (f" ({error})" if error else ""), flush=True)
    return 0 if successes else 1


if __name__ == "__main__":
    raise SystemExit(main())
