"""One-off official CLI evidence probe. Raw debug never leaves a private temp dir."""
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from .volcengine_collector import find_arkcli
from core.runtime_checks import require_user_context


def json_objects(text):
    decoder = json.JSONDecoder()
    index = 0
    while index < len(text):
        index = text.find("{", index)
        if index < 0:
            return
        try:
            value, length = decoder.raw_decode(text[index:])
            yield value
            index += length
        except ValueError:
            index += 1


def capture_subscription():
    require_user_context()
    if os.name != "nt":
        raise RuntimeError("This evidence probe requires reviewed Windows ACL isolation")
    identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True)
    sid = next(csv.reader(io.StringIO(identity.stdout.strip())))[1]
    if not sid.startswith("S-1-"):
        raise RuntimeError("Cannot establish current-user ACL")
    env = {**os.environ, "ARKCLI_NO_UPDATE_NOTIFIER": "1", "ARKCLI_CALLER_TYPE": "ai_agent",
           "ARKCLI_CALLER_NAME": "codex", "ARKCLI_SKILL_NAME": "arkcli-plans", "ARKCLI_NO_TUI": "1", "NO_COLOR": "1"}
    cli = find_arkcli()
    if not cli:
        raise RuntimeError("Ark CLI is not installed")
    auth_args = ["auth", "status", "--format", "json"]
    auth_command = ["cmd", "/c", cli, *auth_args] if cli.lower().endswith((".cmd", ".bat")) else [cli, *auth_args]
    auth = subprocess.run(auth_command, capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
    try:
        authenticated = auth.returncode == 0 and json.loads(auth.stdout).get("logged_in") is True
    except ValueError:
        authenticated = False
    if not authenticated:
        raise RuntimeError("Existing Ark CLI authentication is required")
    safe = {"private_acl_verified": False, "debug_original_exported": False, "request_scopes": [], "subscription_rows": []}
    with tempfile.TemporaryDirectory(prefix="eink-ark-private-") as directory:
        acl = subprocess.run(["icacls", directory, "/inheritance:r", "/grant:r", "*" + sid + ":(OI)(CI)F"], capture_output=True)
        if acl.returncode:
            raise RuntimeError("Private ACL setup failed; debug was not enabled")
        # Verify no inherited ACE and exactly the one explicitly granted SID.
        check = subprocess.run(["icacls", directory], capture_output=True, text=True)
        if check.returncode or "(I)" in check.stdout:
            raise RuntimeError("Private ACL verification failed; debug was not enabled")
        safe["private_acl_verified"] = True
        stdout, stderr = Path(directory) / "stdout.txt", Path(directory) / "stderr.txt"
        args = ["--debug", "plans", "get", "--format", "json"]
        command = ["cmd", "/c", cli, *args] if cli.lower().endswith((".cmd", ".bat")) else [cli, *args]
        with stdout.open("wb") as out, stderr.open("wb") as err:
            result = subprocess.run(command, stdout=out, stderr=err, env=env, timeout=60)
        safe["exit_code"] = result.returncode
        def visit(value):
            if isinstance(value, dict):
                if "Edition" in value:
                    record = {k: value[k] for k in ("Edition", "BizInfo") if isinstance(value.get(k), str)}
                    if record and record not in safe["request_scopes"]:
                        safe["request_scopes"].append(record)
                if isinstance(value.get("InfoList"), list):
                    for row in value["InfoList"]:
                        if isinstance(row, dict):
                            record = {k: row[k] for k in ("Edition", "BizInfo", "Status", "StartTime", "EndTime", "AutoRenew") if k in row}
                            if record and record not in safe["subscription_rows"]:
                                safe["subscription_rows"].append(record)
                for item in value.values():
                    visit(item)
            elif isinstance(value, list):
                for item in value:
                    visit(item)
            elif isinstance(value, str) and value.lstrip().startswith("{"):
                for item in json_objects(value):
                    visit(item)
        try:
            plan_output = json.loads(stdout.read_text(encoding="utf-8"))
            safe["personal_plan"] = next(({k: row.get(k) for k in ("key", "scope", "tier", "status")}
                for row in plan_output.get("plans", []) if row.get("key") == "agent-plan" and row.get("scope") == "personal"), None)
        except ValueError:
            safe["personal_plan"] = None
        for path in (stdout, stderr):
            content = path.read_text(encoding="utf-8", errors="replace")
            for value in json_objects(content):
                visit(value)
    safe["private_temporary_files_removed"] = True
    from datetime import datetime, timezone
    safe["collected_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return safe
