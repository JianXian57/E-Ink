"""公共组件：状态定义、时间格式、日志脱敏、.env 加载、金额解析、统一结果骨架。

设计约束（对应任务要求）：
- 金额用 Decimal 解析，避免浮点精度误差；输出保留原始精度字符串。
- 时间统一存为带时区的 ISO 8601，展示层负责格式化。
- 查询失败保留独立状态，不用 0 代替失败，不影响其他平台。
- API Key / Cookie / Token 等敏感串在日志与异常文本中一律脱敏。
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

# ---- 统一状态 ----
STATUS_OK = "ok"
STATUS_AUTH_REQUIRED = "auth_required"      # 未登录 / Key 无效 / 登录态过期
STATUS_NOT_INSTALLED = "not_installed"      # CLI 或依赖未安装
STATUS_NOT_SUBSCRIBED = "not_subscribed"    # 账户无有效订阅
STATUS_NOT_CONFIGURED = "not_configured"    # 缺少必需配置（如 API Key）
STATUS_ERROR = "error"                      # 查询失败（网络 / 超时 / 解析等）
STATUS_UNKNOWN = "unknown"                  # 尚未查询

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_OUTPUT_PATH = DATA_DIR / "ai_usage.json"

# ---- 敏感信息脱敏 ----
_REDACTED = "***REDACTED***"
_secrets_lock = threading.Lock()
_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """登记一个不得出现在日志/异常文本中的字符串（长度 >= 6 才有效）。"""
    if value and len(value.strip()) >= 6:
        with _secrets_lock:
            _secrets.add(value.strip())


def redact(text: str) -> str:
    """把文本中出现的已登记敏感串替换为占位符。"""
    if not text:
        return text
    with _secrets_lock:
        for secret in _secrets:
            if secret in text:
                text = text.replace(secret, _REDACTED)
    return text


class RedactingFilter(logging.Filter):
    """日志过滤器：拦截所有 record 做脱敏（保留非字符串参数的类型）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(str(record.msg))
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            else:
                record.args = tuple(
                    redact(a) if isinstance(a, str) else a for a in record.args
                )
        return True


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(RedactingFilter())
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[handler],
    )


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


# ---- 时间 ----
def iso_now() -> str:
    """当前本地时间，带时区的 ISO 8601（展示层再格式化）。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ---- .env 加载 ----
def load_env_file(path: Path | None = None) -> Path | None:
    """加载 collect_all.py 同目录的 .env；真实环境变量优先，不被覆盖。"""
    env_path = path or (PROJECT_ROOT / ".env")
    if not env_path.is_file():
        return None
    try:
        for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)
        return env_path
    except OSError:
        return None


# ---- 金额解析 ----
def parse_decimal(value) -> Decimal | None:
    """按 Decimal 解析金额（字符串/数字均可）；失败返回 None，绝不用 float。"""
    if value is None:
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def decimal_to_str(d: Decimal | None) -> str | None:
    """Decimal -> 定点字符串，保留原始精度（如 API 返回的 "110.00"）。"""
    if d is None:
        return None
    return format(d, "f")


# ---- 统一 provider 结果骨架 ----
def make_provider_result(
    ptype: str,
    status: str,
    *,
    updated_at: str | None = None,
    error_detail: str | None = None,
) -> dict:
    """生成带统一字段的 provider 结果；错误文本先脱敏。"""
    return {
        "type": ptype,
        "status": status,
        "updated_at": updated_at,
        "error_detail": redact(error_detail) if error_detail else None,
    }
