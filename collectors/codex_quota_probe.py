#!/usr/bin/env python3
"""Read Codex subscription rate limits using the official local Codex App Server.

Requires: Python 3.9+ and a locally installed, logged-in `codex` CLI.
Does not read auth.json, export tokens, start a model turn or modify Codex files.
"""

import datetime as dt
import json
import math
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from collectors.codex_errors import CodexQueryError, classify_error
from core.paths import ROOT

TIMEOUT_SECONDS = 30
OUTFILE = ROOT / "codex_quota.json"


def run_codex_command():
    exe = shutil.which("codex")
    if not exe:
        raise RuntimeError("找不到 codex 命令。请先在 PowerShell 中运行 codex --version。")
    if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
        command = ["cmd.exe", "/d", "/c", exe, "app-server"]
    else:
        command = [exe, "app-server"]
    return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="replace", bufsize=1)


def stop_process(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=5)
            return
        except Exception:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def send(proc, message):
    proc.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    proc.stdin.flush()


def reader(proc, outputs):
    try:
        for line in proc.stdout:
            if line.strip():
                try:
                    outputs.put(json.loads(line))
                except json.JSONDecodeError:
                    outputs.put({"_local_parse_error": True})
    finally:
        outputs.put(None)


def request(proc, outputs, ident, method, params=None):
    message = {"method": method, "id": ident}
    if params is not None:
        message["params"] = params
    try:
        send(proc, message)
    except (OSError, ValueError) as exc:
        raise CodexQueryError("process", "broken_pipe", method=method) from None
    deadline = time.monotonic() + TIMEOUT_SECONDS
    malformed = False
    while True:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            if malformed:
                raise CodexQueryError("parse", "invalid_rpc_response", method=method)
            raise CodexQueryError("timeout", "response_timeout", method=method, retryable=method != "initialize")
        try:
            item = outputs.get(timeout=seconds)
        except queue.Empty:
            if malformed:
                raise CodexQueryError("parse", "invalid_rpc_response", method=method) from None
            raise CodexQueryError("timeout", "response_timeout", method=method, retryable=method != "initialize") from None
        if item is None:
            raise CodexQueryError("parse" if malformed else "process", "invalid_rpc_response" if malformed else "server_exited", method=method)
        if not isinstance(item, dict) or item.get("_local_parse_error"):
            malformed = True
            continue
        if item.get("id") != ident:
            continue   # Ignore notifications and unrelated responses.
        if item.get("error"):
            detail = classify_error(item["error"], method=method)
            raise CodexQueryError(**detail)
        result = item.get("result", {})
        if not isinstance(result, dict):
            raise CodexQueryError("parse", "invalid_rpc_response", method=method)
        return result


def window_label(minutes):
    if minutes is None:
        return "未知窗口"
    try:
        minutes = int(minutes)
    except (ValueError, TypeError):
        return f"{minutes} 分钟窗口"
    if minutes == 300:
        return "5 小时"
    if minutes == 10080:
        return "每周"
    if minutes % 1440 == 0:
        return f"{minutes // 1440} 天"
    if minutes % 60 == 0:
        return f"{minutes // 60} 小时"
    return f"{minutes} 分钟"


def local_reset(value):
    if not isinstance(value, (float, int)):
        return None
    try:
        return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def reset_credit_details(summary):
    """Read-only summary; opaque credit IDs are used for deduplication in memory."""
    summary = summary if isinstance(summary, dict) else {}
    available, credits = summary.get("availableCount"), summary.get("credits")
    valid_count = type(available) is int and available >= 0
    result = {"status": "unavailable", "details_returned": isinstance(credits, list),
              "returned_count": len(credits) if isinstance(credits, list) else None,
              "available_details_count": 0, "list_complete": None,
              "all_expirations_known": False, "earliest_expires_at": None, "expirations": []}
    if not valid_count:
        return result
    if not isinstance(credits, list):
        result["status"] = "count_only"
        return result
    available_rows = [row for row in credits if isinstance(row, dict) and row.get("status") == "available"]
    known_rows = all(isinstance(row, dict) and row.get("status") in {
        "available", "redeeming", "redeemed"} for row in credits)
    ids = [row.get("id") for row in available_rows]
    unique = all(isinstance(ident, str) and ident for ident in ids) and len(set(ids)) == len(ids)
    result["available_details_count"] = len(available_rows)
    result["list_complete"] = known_rows and unique and len(available_rows) == available
    for row in available_rows:
        value = row.get("expiresAt")
        expiry = None
        if type(value) is int:
            try:
                expiry = dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat(timespec="seconds")
            except (ValueError, OverflowError, OSError):
                pass
        result["expirations"].append({"expires_at": expiry})
    result["all_expirations_known"] = (result["list_complete"] and available > 0
                                        and all(row["expires_at"] is not None for row in result["expirations"]))
    if result["all_expirations_known"]:
        result["earliest_expires_at"] = min(row["expires_at"] for row in result["expirations"])
        result["status"] = "complete"
    elif result["list_complete"] and available == 0:
        result["status"] = "no_available_credits"
    elif result["list_complete"]:
        result["status"] = "expiry_unavailable"
    else:
        result["status"] = "partial" if len(available_rows) < available else "invalid_data"
    return result


def normalize(result):
    buckets = result.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        single = result.get("rateLimits")
        buckets = {single.get("limitId") or "codex": single} if isinstance(single, dict) else {}
    entries = []
    for bucket_id, bucket in buckets.items():
        if not isinstance(bucket, dict):
            continue
        for role in ("primary", "secondary"):
            w = bucket.get(role)
            if not isinstance(w, dict):
                continue
            raw = w.get("usedPercent")
            try:
                used = float(raw) if raw is not None else None
                if used is not None and not math.isfinite(used):
                    used = None
            except (ValueError, TypeError):
                used = None
            minutes = w.get("windowDurationMins")
            reset_ts = w.get("resetsAt")
            entries.append({
                "bucket_id": bucket_id,
                "bucket_name": bucket.get("limitName"),
                "window_role": role,
                "window": window_label(minutes),
                "window_minutes": minutes,
                "used_percent": round(used, 2) if used is not None else None,
                "remaining_percent": round(max(0.0, 100.0 - used), 2) if used is not None else None,
                "resets_at_local": local_reset(reset_ts),
                "resets_at_unix": reset_ts,
                "limit_reached_type": bucket.get("rateLimitReachedType"),
            })
    reset_credits = result.get("rateLimitResetCredits")
    return {
        "source": "codex_app_server",
        "collected_at_local": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "limits": entries,
        "earned_reset_credits_available": reset_credits.get("availableCount") if isinstance(reset_credits, dict) else None,
        "reset_credit_details": reset_credit_details(reset_credits),
    }


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    proc = run_codex_command()
    try:
        outputs = queue.Queue()
        threading.Thread(target=reader, args=(proc, outputs), daemon=True).start()
        request(proc, outputs, 1, "initialize", {
            "clientInfo": {"name": "local_quota_display", "title": "Local Quota Display", "version": "0.1.0"}
        })
        send(proc, {"method": "initialized"})
        result = request(proc, outputs, 2, "account/rateLimits/read")
        data = normalize(result)
        if not data["limits"]:
            raise CodexQueryError("parse", "empty_limits", method="account/rateLimits/read")
        OUTFILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("\nCodex 额度查询成功：\n")
        for x in data["limits"]:
            remaining = (f"{x['remaining_percent']:g}%" if x["remaining_percent"] is not None else "未知")
            reset = x["resets_at_local"] or "未返回"
            print(f"[{x['bucket_id']}] {x['window']}: 剩余 {remaining}，重置时间 {reset}")
        if data["earned_reset_credits_available"] is not None:
            print(f"可用额度重置次数：{data['earned_reset_credits_available']}")
        print(f"\nJSON 文件：{OUTFILE}")
    finally:
        stop_process(proc)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, TimeoutError, OSError) as exc:
        print(f"\n查询失败：{exc}", file=sys.stderr)
        sys.exit(1)
