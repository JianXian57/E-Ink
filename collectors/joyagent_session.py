"""Credential-free JoyAgent diagnostics and one local notice per auth outage."""
from datetime import datetime
from contextlib import closing
import os
from pathlib import Path
import subprocess
import sqlite3

from dashboard.dashboard_data import ROOT, atomic_json, read_document
from core.atomic_files import atomic_bytes


def profile_metadata(profile):
    """Read only file/Cookie metadata. Never SELECT cookie values or storage data."""
    profile=Path(profile)
    result={"local_storage_present":(profile/"Default/Local Storage").is_dir()}
    database=profile/"Default/Network/Cookies"
    if not database.is_file():
        result["cookie_database_present"]=False
        return result
    result["cookie_database_present"]=True
    try:
        with closing(sqlite3.connect(database.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            rows=db.execute("SELECT host_key,COUNT(*),SUM(is_persistent) FROM cookies WHERE host_key LIKE '%jd.com' OR host_key LIKE '%jdcloud.com' GROUP BY host_key").fetchall()
        result["cookies"]=[{"host":host,"count":count,"persistent_count":persistent} for host,count,persistent in rows]
    except sqlite3.Error:
        result["cookie_metadata_status"]="unavailable"  # Never copy a locked DB.
    return result


def record_guard_failure(reason, error_type):
    atomic_json(ROOT / "output/automation/joyagent_profile_guard.json", {
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": "error", "reason": reason, "error_type": error_type,
        "browser_started": False,
    })


def _windows_notice():
    if os.name != "nt":
        return False
    powershell = Path(os.environ.get("WINDIR", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    # Fixed local text only, never interpolate remote responses into shell code.
    script = (
        "Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; "
        "$notice=New-Object System.Windows.Forms.NotifyIcon; "
        "$notice.Icon=[System.Drawing.SystemIcons]::Information; $notice.Visible=$true; "
        "$notice.ShowBalloonTip(10000,'AI E-ink: JoyAgent login required',"
        "'Open tools/windows/run_joyagent_login.cmd in your dashboard project. Other providers continue updating.',"
        "[System.Windows.Forms.ToolTipIcon]::Info); "
        "$until=[DateTime]::UtcNow.AddSeconds(12); "
        "while([DateTime]::UtcNow -lt $until){[System.Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 200}; "
        "$notice.Dispose()"
    )
    try:
        subprocess.Popen([str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-WindowStyle", "Hidden", "-Command", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        return True  # Attempted only; Windows quiet hours may suppress a balloon.
    except OSError:
        return False


def record_session(result, diagnostics, profile, *, interactive=False, root=None, notify=None):
    """Caller holds the profile lock; atomically deduplicate across all entry points."""
    from core.provider_registry import is_enabled
    if not is_enabled('joyagent'):
        return
    root = Path(root or ROOT)
    notify = notify or _windows_notice
    at = datetime.now().astimezone().isoformat(timespec="seconds")
    atomic_json(root / "output/automation/joyagent_session_status.json", {
        "checked_at": at, "profile_path": str(profile), "status": result.get("status"),
        "interactive": interactive, "requests": diagnostics,
        "profile_reused": True, "credentials_exported": False,
    })
    state_path = root / "data/automation/joyagent_auth_notice.json"
    reminder = root / "JOYAGENT_LOGIN_REQUIRED.txt"
    state, _ = read_document(state_path)
    if result.get("status") == "ok":
        if state.get("active"):
            state.update(active=False, recovered_at=at)
            atomic_json(state_path, state)
            reminder.unlink(missing_ok=True)
        return
    if result.get("status") != "auth_required":
        return  # Network/permission/profile errors are not evidence of logout.
    if not state.get("active"):
        state = {"active": True, "first_detected_at": at, "notice_attempted": False}
        atomic_bytes(reminder, (
            "JoyAgent 需要手动登录 / JoyAgent login required\n"
            f"首次发现：{at}\n"
            "请双击项目中的 tools/windows/run_joyagent_login.cmd，在浏览器窗口完成官方验证。\n"
            "请勿提供或复制验证码、Cookie、Token；勿删除原浏览器 Profile。\n"
            "其他四个平台继续按原规则更新；失效的 JoyAgent 积分显示 --，不冒充实时数据。\n"
            "恢复成功后此提醒会自动移除。\n"
        ).encode("utf-8-sig"))
    state["last_detected_at"] = at
    if not interactive and not state.get("notice_attempted"):
        state["notice_attempted"] = True
        state["notice_attempted_at"] = at
        atomic_json(state_path, state)  # At-most-once even if notification fails/crashes.
        state["notification_process_started"] = bool(notify())
    atomic_json(state_path, state)
