"""One scheduled check, then exit. Existing collectors/render/sender stay independent."""
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta
import argparse
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid
from zoneinfo import ZoneInfo

from dashboard.dashboard_data import ROOT, atomic_json, fingerprint, read_document
from scheduler.rules import display_snapshot, decide_refresh
from renderer.config import RenderConfig
from renderer.formatting import number
from core.provider_registry import load_registry, enabled_ids
from scheduler.snapshot_archive import archive_data_snapshots

CONFIG = ROOT / "automation_config.json"
STATE_DIR = ROOT / "data/automation"
OUTPUT = ROOT / "output/automation"
STATE = STATE_DIR / "state.json"
PYTHON = ROOT / ".venv/Scripts/python.exe"
PROVIDERS = enabled_ids()
IMAGE_SNAPSHOT_RETENTION = timedelta(hours=24)
IMAGE_SNAPSHOT_NAME = re.compile(r"\d{8}T\d{6}-[0-9a-f]{8}\.png")


def clock():
    return datetime.now(ZoneInfo(RenderConfig().timezone))


def load_config(path=CONFIG):
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("query_interval_minutes", "minimum_refresh_minutes", "login_delay_seconds", "collector_timeout_seconds"):
        if type(config.get(key)) is not int or config[key] < 1:
            raise ValueError("Invalid automation interval: "+key)
    if type(config.get("debounce_seconds")) is not int or config["debounce_seconds"] < 0:
        raise ValueError("Invalid debounce")
    if config.get("send_retries") != 0 or type(config["send_retries"]) is not int:
        raise ValueError("Only zero automatic retries is supported")
    if type(config.get("scan_timeout_seconds")) is not int or not 1 <= config["scan_timeout_seconds"] <= 120:
        raise ValueError("Scan timeout must be 1..120")
    if type(config.get("refresh_observation_seconds")) is not int or not 0 <= config["refresh_observation_seconds"] <= 120:
        raise ValueError("Invalid refresh observation duration")
    thresholds = [entry['important_change'] for entry in load_registry().values()]
    if any(number(v) is None or number(v) < 0 for v in thresholds):
        raise ValueError("Thresholds must be finite and nonnegative; zero disables a threshold")
    if not isinstance(config.get("task_name"), str) or not config["task_name"]:
        raise ValueError("Missing scheduled task name")
    return config


@contextmanager
def task_lock(path=None):
    path = Path(path or STATE_DIR / "task.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if not handle.tell(): handle.write(b"0"); handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BlockingIOError("Another dashboard automation run owns the lock") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt": msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else: fcntl.flock(handle, fcntl.LOCK_UN)


def _run(args, timeout):
    # Raw child stdout/stderr remains in memory and is never written to logs.
    return subprocess.run([str(PYTHON), *map(str, args)], cwd=ROOT, capture_output=True,
        encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


def codex_query_diagnostic(process=None, *, exception=None, failed=False):
    """Allowlisted facts only; never persist raw CLI output or authentication data."""
    stdout = getattr(process, "stdout", None) or ""
    stderr = getattr(process, "stderr", None) or ""
    text = stdout + "\n" + stderr
    signatures = ("authentication required", "refresh_token_reused", "refresh_token_expired",
        "refresh token", "error sending request", "connection refused", "connection reset",
        "certificate", "timed out", "initialize", "account/rateLimits/read", "401", "403", "429",
        "App Server 已退出", "超时", "没有找到额度窗口", "找不到 codex")
    classes = re.findall(r"(?m)^([A-Za-z][A-Za-z0-9_]*(?:Error|Exception)):", text)
    frames = re.findall(r'File "[^"\r\n]*codex_quota_probe\.py", line (\d+)', text)
    return {"at": clock().isoformat(timespec="seconds"), "failed": failed,
        "return_code": process.returncode if process else None,
        "exception_type": type(exception).__name__ if exception else (classes[-1] if classes else None),
        "error_signatures": [s for s in signatures if s.lower() in text.lower()],
        "probe_line_numbers": [int(line) for line in frames],
        "stdout_length": len(stdout),
        "stderr_length": len(stderr),
        "runtime": {"python": sys.executable, "codex_executable": shutil.which("codex"),
            "codex_home_override": bool(os.environ.get("CODEX_HOME")),
            "proxy_variables_present": [k for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY") if os.environ.get(k)]}}


def collect_once(config, run_id):
    """Reuse existing query code. Preserve last successful raw caches on failure."""
    attempts_path = ROOT / "data/collection_attempts.json"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    usage_path = ROOT / "data/ai_usage.json"
    registry = load_registry()
    selected = enabled_ids(registry)
    for key in selected:
        attempts, _ = read_document(attempts_path)
        last = ((attempts.get('providers') or {}).get(key) or {}).get('collected_at')
        try:
            elapsed = (clock()-datetime.fromisoformat(last)).total_seconds()
        except (ValueError, TypeError):
            elapsed = None
        # Completion timestamps lag task triggers; tolerate up to a minute of
        # launch/query jitter so a 30-minute schedule does not become hourly.
        due_seconds = max(1, registry[key]['query_interval_minutes']*60 - 60)
        if (not config.get('force_collection') and registry[key]['query_interval_minutes'] > config['query_interval_minutes']
                and elapsed is not None and 0 <= elapsed < due_seconds):
            continue  # Preserve both original data/attempt timestamps; never fake a fresh query.
        usage, _ = read_document(usage_path)
        previous = (usage.get("providers") or {}).get(key)
        failure = None
        if key == "codex":
            stage = STATE_DIR / (run_id+"-codex.json")
            process = None
            query_exception = None
            query_report = {}
            try:
                from collectors.codex_collection import query_codex
                raw, query_report, process = query_codex(_run, stage, config["collector_timeout_seconds"])
                if raw is None:
                    failure = "query_failed"
                else:
                    atomic_json(ROOT / "codex_quota.json", raw)
            except (OSError, subprocess.TimeoutExpired) as exc:
                failure = "query_failed"
                query_exception = exc
            finally:
                stage.unlink(missing_ok=True)
            try:
                diagnostic = codex_query_diagnostic(process, exception=query_exception, failed=bool(failure))
                diagnostic.update(query_report)
                atomic_json(OUTPUT / "codex_last_query.json", diagnostic)
                if failure:
                    atomic_json(OUTPUT / "codex_last_failure.json", diagnostic)
            except OSError:
                pass  # Local diagnostics must not discard a valid collected result.
            raw, _ = read_document(ROOT / "codex_quota.json")
            attempts, _ = read_document(attempts_path)
            authentication = failure and query_report.get("category") == "authentication"
            attempts.setdefault("providers", {})[key] = {"status": "auth_required" if authentication else "error" if failure else "ok",
                "collected_at": clock().isoformat(timespec="seconds"), "error_code": "authentication_required" if authentication else failure,
                "diagnostic": query_report,
                "source_fingerprint": fingerprint(raw)}
            atomic_json(attempts_path, attempts)
        else:
            try:
                process = _run(["-m", "collectors.refresh_data", "--provider", key], config["collector_timeout_seconds"])
                if process.returncode: failure = "collector_error"
            except (OSError, subprocess.TimeoutExpired):
                failure = "query_failed"
            if failure:
                current, _ = read_document(usage_path)
                if previous and previous.get("status") in {"ok", "partial"}:
                    current.setdefault("providers", {})[key] = previous
                    atomic_json(usage_path, current)
                attempts, _ = read_document(attempts_path)
                record = attempts.setdefault("providers", {}).get(key) or {}
                status = record.get("status") if record.get("status") in {"auth_required", "not_installed", "not_configured"} else "error"
                raw = (current.get("providers") or {}).get(key) or {}
                attempts["providers"][key] = {"status": status, "error_code": record.get("error_code") or failure,
                    "collected_at": clock().isoformat(timespec="seconds"), "source_fingerprint": fingerprint(raw)}
                atomic_json(attempts_path, attempts)
    attempts, _ = read_document(attempts_path)
    return {k: {field: (attempts.get("providers", {}).get(k) or {}).get(field)
                for field in ("status", "collected_at", "error_code")} for k in selected}


def _hash(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def valid_checkpoint(record, *, now=None):
    if not isinstance(record, dict) or not record.get("at") or not record.get("summary"):
        return False
    try:
        snapshot = (ROOT / record["snapshot"]).resolve()
        if not snapshot.is_relative_to(ROOT.resolve()) or _hash(snapshot) != record["snapshot_sha256"]:
            return False
        png = (ROOT / record["png"]).resolve()
        if not png.is_relative_to(ROOT.resolve()):
            return False
        digest = record["image_sha256"]
        try:
            return _hash(png) == digest
        except FileNotFoundError:
            # An expired archive image is optional. Keep the verified data snapshot
            # as the refresh baseline even when the computer was off for a day.
            return (png.parent == OUTPUT.resolve() / "snapshots"
                    and IMAGE_SNAPSHOT_NAME.fullmatch(png.name) is not None
                    and (now or clock()) - datetime.fromisoformat(record["at"]) >= IMAGE_SNAPSHOT_RETENTION)
    except (OSError, KeyError, TypeError, ValueError):
        return False


def prune_image_snapshots(now):
    """Remove expired generated PNGs from the dedicated history directory."""
    folder = OUTPUT / "snapshots"
    cutoff = (now - IMAGE_SNAPSHOT_RETENTION).timestamp()
    result = {"removed": 0, "reclaimed_bytes": 0, "errors": 0}
    try:
        if folder.resolve() != OUTPUT.resolve() / "snapshots" or not folder.resolve().is_relative_to(ROOT.resolve()):
            return {**result, "errors": 1}
        entries = list(folder.iterdir())
    except FileNotFoundError:
        return result
    except OSError:
        return {**result, "errors": 1}
    for path in entries:
        if IMAGE_SNAPSHOT_NAME.fullmatch(path.name) is None:
            continue
        try:
            info = path.lstat()
            is_reparse_point = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            if stat.S_ISREG(info.st_mode) and not is_reparse_point and info.st_mtime <= cutoff:
                path.unlink()
                result["removed"] += 1
                result["reclaimed_bytes"] += info.st_size
        except FileNotFoundError:
            continue
        except OSError:
            result["errors"] += 1
    return result


def send_once(config):
    process = _run(["-m", "sender.send_image", ROOT / "output/dashboard.png", "--allow-once",
        "--scan-timeout", config["scan_timeout_seconds"],
        "--refresh-observation-seconds", config["refresh_observation_seconds"]], 300)
    report, _ = read_document(ROOT / "output/ble_send_result.json")
    return process.returncode, report


def _log(report):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(OUTPUT / "automation.log", maxBytes=1024*1024, backupCount=3, encoding="utf-8")
    try:
        handler.setFormatter(logging.Formatter("%(message)s"))
        entry = logging.LogRecord("automation", logging.INFO, "", 0, json.dumps(report, ensure_ascii=False), (), None)
        handler.emit(entry)
    finally:
        handler.close()


def run_once(config, *, force=False, dry_run=False, collect=collect_once, send=send_once):
    now = clock()
    run_id = now.strftime("%Y%m%dT%H%M%S")+"-"+uuid.uuid4().hex[:8]
    state, _ = read_document(STATE)
    report = {"run_id": run_id, "started_at": now.isoformat(timespec="seconds"),
        "mode": "dry-run" if dry_run else "force" if force else "once", "status": "running", "ble_attempted": False}
    state["last_run_at"] = report["started_at"]
    previous = state.get("last_success")
    if not valid_checkpoint(previous, now=now): previous = None

    def finish(status, reasons, code=0):
        finished = clock()
        report.update(status=status, reasons=reasons, finished_at=finished.isoformat(timespec="seconds"))
        report["next_expected_check_at"] = (finished+timedelta(minutes=config["query_interval_minutes"])).isoformat(timespec="seconds")
        state["last_result"] = {k: report[k] for k in ("run_id", "status", "reasons", "finished_at", "next_expected_check_at")}
        atomic_json(STATE, state)
        cleanup = prune_image_snapshots(finished)
        if cleanup["removed"] or cleanup["errors"]:
            report["image_snapshot_cleanup"] = cleanup
        checkpoint = state.get("last_success")
        archived = archive_data_snapshots(STATE_DIR, finished, retention=IMAGE_SNAPSHOT_RETENTION,
                                          checkpoint=checkpoint.get("snapshot") if isinstance(checkpoint, dict) else None)
        if archived["archived"] or archived["errors"]:
            report["data_snapshot_archive"] = archived
        atomic_json(OUTPUT / "last_run.json", report)
        _log(report)
        return code, report

    try:
        report["stage"] = "collecting"
        report["collector_statuses"] = collect({**config, 'force_collection':force or dry_run}, run_id)
        state["last_query_at"] = clock().isoformat(timespec="seconds")
        from dashboard.dashboard_data import merge_sources
        data = merge_sources(ROOT / "codex_quota.json", ROOT / "data/ai_usage.json", ROOT / "data/collection_attempts.json")
        atomic_json(ROOT / "data/merged_dashboard_data.json", data)
        from dashboard.check_dashboard import validate_dashboard
        with redirect_stdout(io.StringIO()):
            preflight = validate_dashboard(ROOT / "data/merged_dashboard_data.json", OUTPUT / "preflight.json")
        report["provider_statuses"] = preflight.get("providers", {})
        report["warnings"] = preflight["warnings"]
        previous_health = state.get("provider_health") or {}
        health = {key:{"status":p.get("status"),"source_status":p.get("source_status"),"freshness":p.get("freshness"),
            "last_successful_collection_at":p.get("last_successful_collection_at")} for key,p in data.get("providers",{}).items()}
        report["health_events"] = [{"provider":key,"previous":previous_health.get(key),"current":value}
            for key,value in health.items() if any((previous_health.get(key) or {}).get(f)!=value[f] for f in ("status","source_status","freshness"))]
        report["provider_health"] = health
        state["provider_health"] = health
        if not preflight["allowed"]:
            report["errors"] = preflight["errors"]
            return finish("blocked", ["display_fields_authentication_or_freshness_failed"], 1)
        # Retired subscription state must not participate in new refresh decisions.
        subscription = {}
        summary = display_snapshot(data, subscription, clock())
        decision = decide_refresh(summary, previous, config, clock(), force=force, last_attempt_at=state.get("last_send_attempt_at"))
        report["decision"] = decision
        state["last_decision"] = decision
        from renderer.cli import render_file
        if dry_run:
            report["stage"] = "preview"
            render_file(ROOT / "data/merged_dashboard_data.json", ROOT / "output/dashboard.png")
            return finish("preview", ["dry_run_no_ble", *decision["reasons"]])
        if not preflight.get("usable_providers"):
            return finish("skipped", ["no_usable_display_data_keep_existing_screen"])
        if not decision["refresh"]:
            return finish("skipped", decision["reasons"])
        report["stage"] = "rendering"
        render_file(ROOT / "data/merged_dashboard_data.json", ROOT / "output/dashboard.png")
        report["stage"] = "sending_once"
        report["ble_attempted"] = True
        state["last_send_attempt_at"] = clock().isoformat(timespec="seconds")
        atomic_json(STATE, state)
        exit_code, result = send(config)
        allowed_fields = ("status", "started_at", "finished_at", "stage", "stage_seconds", "connection_established",
            "image_payload_bytes_written", "image_packets_written", "refresh_command_accepted", "screen_refresh_confirmed",
            "disconnect_confirmed", "write_permission_revoked", "battery_for_image", "error_type", "error")
        report["ble"] = {k: result.get(k) for k in allowed_fields}
        accepted = (exit_code == 0 and result.get("status") == "awaiting_visual_confirmation"
            and result.get("refresh_command_accepted") is True and result.get("disconnect_confirmed") is True
            and result.get("write_permission_revoked") is True and result.get("image_sha256") == _hash(ROOT / "output/dashboard.png")
            and datetime.fromisoformat(result["started_at"]) >= datetime.fromisoformat(report["started_at"]))
        if not accepted: return finish("send_failed", ["one_send_attempt_failed_no_retry"], 1)
        completed = clock()
        snapshot = STATE_DIR / "snapshots" / (run_id+".json")
        png = OUTPUT / "snapshots" / (run_id+".png")
        atomic_json(snapshot, {"data": data, "subscription": subscription,
            "summary": display_snapshot(data, subscription, completed), "refresh_command_accepted": True,
            "hardware_refresh_confirmed": None, "image_sha256": result["image_sha256"]})
        from core.atomic_files import atomic_bytes
        atomic_bytes(png, (ROOT / "output/dashboard.png").read_bytes())
        state["last_success"] = {"at": completed.isoformat(timespec="seconds"),
            "basis": "image_transferred_and_normal_refresh_command_accepted", "hardware_refresh_confirmed": None,
            "summary": display_snapshot(data, subscription, completed),
            "snapshot": str(snapshot.relative_to(ROOT)), "snapshot_sha256": _hash(snapshot),
            "png": str(png.relative_to(ROOT)), "image_sha256": _hash(png)}
        state["last_successful_transfer_at"] = completed.isoformat(timespec="seconds")
        return finish("sent", decision["reasons"])
    except Exception as exc:
        report["error_type"] = type(exc).__name__
        return finish("failed", ["stage_failed_no_retry"], 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--force", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--status", action="store_true")
    parser.add_argument("--config", type=Path, default=CONFIG)
    args = parser.parse_args()
    if sys.stdout is None: sys.stdout = io.StringIO()
    if sys.stderr is None: sys.stderr = io.StringIO()
    if args.status:
        report, error = read_document(OUTPUT / "last_run.json")
        print(json.dumps(report if not error else {"status":"never_run"}, ensure_ascii=False, indent=2))
        return 0
    try:
        from core.runtime_checks import require_user_context
        require_user_context()
        os.chdir(ROOT)
        config = load_config(args.config)
        with task_lock():
            code, report = run_once(config, force=args.force, dry_run=args.dry_run)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return code
    except BlockingIOError:
        report = {"status":"skipped", "reason":"task_lock_held", "at":clock().isoformat(timespec="seconds")}
        atomic_json(OUTPUT / "lock_skip.json", report)
        _log(report)
        print(json.dumps(report))
        return 0
    except Exception as exc:
        report = {"status":"startup_failed", "error_type":type(exc).__name__, "at":clock().isoformat(timespec="seconds")}
        atomic_json(OUTPUT / "startup_error.json", report)
        _log(report)
        print(json.dumps(report))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
