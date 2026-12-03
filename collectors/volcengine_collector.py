"""火山引擎 Agent Plan（个人版）订阅套餐额度采集器。

经官方 Ark CLI 查询（项目 https://github.com/volcengine/ark-cli）：
    arkcli usage plan --product agent-plan --format json

要点：
- 复用官方 CLI 已有授权（SSO），本模块不读取、不存储任何账号凭证。
- 只查询个人版 Agent Plan；不查询 Coding Plan、团队版、资金账户余额。
- 只读查询；不调用付费推理接口，不购买、续费或变更套餐。
- 解析所有实际返回的额度周期（5h / weekly / monthly ...），periods 为空/缺失时置 null。
- 未安装 -> not_installed；未登录/会话失效 -> auth_required；未订阅 -> not_subscribed；其余 -> error。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from .common import (
    STATUS_AUTH_REQUIRED,
    STATUS_ERROR,
    STATUS_NOT_INSTALLED,
    STATUS_NOT_SUBSCRIBED,
    STATUS_OK,
    get_logger,
    iso_now,
    make_provider_result,
    redact,
)

PRODUCT = "agent-plan"          # 仅个人版 Agent Plan
COMMAND_TIMEOUT_SECONDS = 90
SUBSCRIPTION_PATH = Path(__file__).resolve().parents[1] / "data/volcengine_subscription.json"

log = get_logger("collector.volcengine")

# 按 arkcli 官方 skill 约定：标注调用来源，并关闭隐式更新检查 / TUI 装饰
_CLI_ENV = {
    "ARKCLI_NO_UPDATE_NOTIFIER": "1",
    "ARKCLI_CALLER_TYPE": "ai_agent",
    "ARKCLI_CALLER_NAME": "ai-quota-dashboard",
    "ARKCLI_SKILL_NAME": "arkcli-usage",
    "ARKCLI_NO_TUI": "1",
    "NO_COLOR": "1",
}

_INSTALL_HINT = (
    "未检测到 arkcli。安装方式（需 Node.js/npm）：npm i @volcengine/ark-cli -g，"
    "安装后执行 arkcli auth login volc-sso 完成浏览器授权登录。"
)
_AUTH_HINT = (
    "arkcli 未登录或登录会话已失效。请在终端执行：arkcli auth login volc-sso（会打开浏览器完成授权）。"
)


def find_arkcli() -> str | None:
    """定位 arkcli 可执行文件（PATH + npm 全局目录兜底）。"""
    found = shutil.which("arkcli")
    if found:
        return found
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidate = Path(appdata) / "npm" / "arkcli.cmd"
        if candidate.is_file():
            return str(candidate)
    return None


def _run_cli(cli_path: str, args: list[str]) -> subprocess.CompletedProcess:
    exe = [cli_path, *args]
    if cli_path.lower().endswith((".cmd", ".bat")):
        exe = ["cmd", "/c", *exe]
    return subprocess.run(
        exe,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=COMMAND_TIMEOUT_SECONDS,
        env={**os.environ, **_CLI_ENV},
        shell=False,
    )


def _normalize_reset_at(value) -> str | None:
    """校验并归一 reset_at；官方为 RFC3339 北京时间（+08:00），异常时保留原文。"""
    if not value:
        return None
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text  # 无法解析时不造假，原样保留
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt.isoformat(timespec="seconds")


def collect() -> dict:
    result = make_provider_result("subscription_quota", STATUS_ERROR)
    result.update({"tier": None, "periods": []})
    # Independent cache retains its own collection time; no additional CLI query.
    try:
        cached = json.loads(SUBSCRIPTION_PATH.read_text(encoding="utf-8"))
        if isinstance(cached, dict):
            result["subscription"] = cached
    except (OSError, ValueError):
        pass

    cli = find_arkcli()
    if not cli:
        result["status"] = STATUS_NOT_INSTALLED
        result["error_detail"] = _INSTALL_HINT
        return result

    try:
        proc = _run_cli(cli, ["usage", "plan", "--product", PRODUCT, "--format", "json"])
    except subprocess.TimeoutExpired:
        result["error_detail"] = f"arkcli 执行超时（>{COMMAND_TIMEOUT_SECONDS}s）。"
        return result
    except OSError as exc:
        result["error_detail"] = f"arkcli 调用失败：{type(exc).__name__}: {redact(str(exc)[:120])}"
        return result

    if proc.returncode != 0:
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if any(k in combined for k in ("未登录", "未授权", "请先登录", "unauthorized", "Unauthorized", "auth")):
            result["status"] = STATUS_AUTH_REQUIRED
            result["error_detail"] = _AUTH_HINT
            return result
        result["error_detail"] = (
            f"arkcli 退出码 {proc.returncode}：{redact(combined.strip()[:300])}"
        )
        return result

    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        result["error_detail"] = "arkcli 输出不是合法 JSON。"
        return result

    items = payload.get("items") or []
    item = next(
        (it for it in items if it.get("product") == PRODUCT and it.get("edition") == "personal"),
        None,
    )
    if item is None:
        result["status"] = STATUS_NOT_SUBSCRIBED
        result["error_detail"] = "当前身份下没有个人版 Agent Plan 条目（未订阅或账号无权限）。"
        return result

    if item.get("error"):
        error_text = str(item["error"])
        if "AccessDenied" in error_text or "权限" in error_text:
            result["status"] = STATUS_AUTH_REQUIRED
            result["error_detail"] = f"权限不足：{redact(error_text[:200])}"
        else:
            result["error_detail"] = f"arkcli 返回错误：{redact(error_text[:200])}"
        return result

    if not item.get("subscribed"):
        result["status"] = STATUS_NOT_SUBSCRIBED
        result["error_detail"] = "未订阅 Agent Plan（subscribed=false）。"
        return result

    periods = []
    for p in item.get("periods") or []:
        used = p.get("used")
        total = p.get("total")
        percent = p.get("percent")
        used_percent = percent
        remaining_percent = None
        if isinstance(percent, (int, float)):
            remaining_percent = round(100 - float(percent), 2)
        elif used is not None and total:
            try:
                used_percent = round(float(used) / float(total) * 100, 2)
                remaining_percent = round(100 - used_percent, 2)
            except (TypeError, ZeroDivisionError):
                pass
        periods.append(
            {
                "label": p.get("label"),
                "used": used,
                "total": total,
                "used_percent": used_percent,
                "remaining_percent": remaining_percent,
                "reset_at": _normalize_reset_at(p.get("reset_at")),
            }
        )

    result.update(
        {
            "status": STATUS_OK,
            "tier": item.get("tier"),
            "periods": periods,
            "updated_at": iso_now(),
            "error_detail": None,
        }
    )
    log.info("火山 Agent Plan 查询成功：%d 个周期，tier=%s", len(periods), item.get("tier"))
    return result


def subscription_from_evidence(evidence):
    """Only a unique active personal Small trade may provide subscription dates."""
    plan = evidence.get("personal_plan") or {}
    result = {"status": "unavailable", "product": PRODUCT, "edition": "personal", "tier": None,
              "plan_status": None, "starts_at": None, "expires_at": None, "auto_renew": None,
              "source": "arkcli.ListSubscribeTrade", "source_timezone": None,
              "collected_at": evidence.get("collected_at") or iso_now(), "console_verified": False}
    if (evidence.get("exit_code", 0) != 0 or plan.get("key") != PRODUCT or plan.get("scope") != "personal" or plan.get("tier") != "small"
            or plan.get("status") not in {"Running", "Effective"}):
        return result
    result.update(tier="small", plan_status=plan["status"])
    rows = [row for row in evidence.get("subscription_rows", []) if isinstance(row, dict)
            and row.get("BizInfo") == "small" and row.get("Status") in {"Running", "Effective"}]
    if len(rows) != 1:
        return result
    def source_time(value):
        try:
            if isinstance(value, str) and not value.isdigit():
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return value if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
            if isinstance(value, bool) or value is None or float(value) <= 0:
                return None
            from datetime import timezone
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat(timespec="seconds")
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    row = rows[0]
    result["starts_at"], result["expires_at"] = source_time(row.get("StartTime")), source_time(row.get("EndTime"))
    if result["expires_at"]:
        result["source_timezone"] = datetime.fromisoformat(result["expires_at"].replace("Z", "+00:00")).strftime("%z")
        result["status"] = "partial"
    result["auto_renew"] = row.get("AutoRenew") if type(row.get("AutoRenew")) is bool else None
    if result["expires_at"] and result["auto_renew"] is not None:
        result["status"] = "ok"
    return result


def collect_subscription():
    """Explicit low-frequency read; private debug is isolated and erased, never logged."""
    try:
        from .volcengine_subscription import capture_subscription
        return subscription_from_evidence(capture_subscription())
    except Exception:
        return subscription_from_evidence({})


if __name__ == "__main__":  # 独立执行
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from collectors import common

    common.setup_logging()
    if "--subscription-only" in sys.argv:
        from dashboard.dashboard_data import atomic_json
        subscription = collect_subscription()
        atomic_json(SUBSCRIPTION_PATH, subscription)
        print(json.dumps(subscription, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(collect(), ensure_ascii=False, indent=2))
