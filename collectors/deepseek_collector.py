"""DeepSeek 官方 API 账户余额采集器。

接口（官方文档 https://api-docs.deepseek.com/zh-cn/api/get-user-balance/）：
    GET https://api.deepseek.com/user/balance
    认证：Authorization: Bearer <DEEPSEEK_API_KEY>

要点：
- 仅查询余额，绝不发起任何模型推理请求。
- 金额按 Decimal 解析（官方返回为字符串），输出保留原始精度，不做汇率换算。
- 支持官方返回的不同币种（CNY / USD），币种原样报告。
- 状态：缺 key -> not_configured；Key 无效 -> auth_required；超时/网络/解析失败 -> error。
- 余额为零属于正常查询结果，status 仍为 ok，配合 is_available 表达可用性。
"""
from __future__ import annotations

import os

from .common import (
    STATUS_AUTH_REQUIRED,
    STATUS_ERROR,
    STATUS_NOT_CONFIGURED,
    STATUS_NOT_INSTALLED,
    STATUS_OK,
    decimal_to_str,
    get_logger,
    iso_now,
    make_provider_result,
    parse_decimal,
    redact,
    register_secret,
)

API_URL = "https://api.deepseek.com/user/balance"
REQUEST_TIMEOUT_SECONDS = 15

log = get_logger("collector.deepseek")


def collect(api_key: str | None = None) -> dict:
    result = make_provider_result("balance", STATUS_ERROR)
    result.update(
        {
            "currency": None,
            "total_balance": None,
            "granted_balance": None,
            "topped_up_balance": None,
            "is_available": None,
        }
    )

    api_key = (api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()
    register_secret(api_key)
    if not api_key:
        result["status"] = STATUS_NOT_CONFIGURED
        result["error_detail"] = (
            "DEEPSEEK_API_KEY 环境变量未设置。"
            "请在 Windows 系统环境变量或本目录 .env 中配置（勿硬编码、勿提交）。"
        )
        return result

    try:
        import requests
    except ImportError:
        result["status"] = STATUS_NOT_INSTALLED
        result["error_detail"] = "缺少 Python 依赖 requests：pip install -r requirements.txt"
        return result

    try:
        resp = requests.get(
            API_URL,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.exceptions.Timeout:
        result["error_detail"] = f"请求超时（>{REQUEST_TIMEOUT_SECONDS}s）。"
        return result
    except requests.exceptions.ConnectionError as exc:
        result["error_detail"] = f"网络连接失败：{type(exc).__name__}"
        return result
    except requests.exceptions.RequestException as exc:
        response = getattr(exc, "response", None)
        code = f"HTTP {response.status_code}, " if response is not None else ""
        result["error_detail"] = f"请求异常：{code}{type(exc).__name__}: {redact(str(exc)[:200])}"
        return result

    if resp.status_code in (401, 403):
        result["status"] = STATUS_AUTH_REQUIRED
        result["error_detail"] = f"认证失败（HTTP {resp.status_code}）：API Key 无效或未授权。"
        return result
    if resp.status_code != 200:
        result["error_detail"] = f"HTTP {resp.status_code}：{redact(resp.text[:200])}"
        return result

    try:
        payload = resp.json()
    except ValueError:
        result["error_detail"] = "响应不是合法 JSON。"
        return result

    infos = payload.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        result["error_detail"] = "响应缺少 balance_infos 字段。"
        return result

    # 官方可能返回不同币种条目；默认取第一条，可用 DEEPSEEK_PREFERRED_CURRENCY 指定
    entry = infos[0]
    preferred = os.environ.get("DEEPSEEK_PREFERRED_CURRENCY", "").strip().upper()
    if preferred:
        for info in infos:
            if str(info.get("currency", "")).upper() == preferred:
                entry = info
                break

    total = parse_decimal(entry.get("total_balance"))
    if total is None:
        result["error_detail"] = "total_balance 无法按金额解析。"
        return result

    is_available = payload.get("is_available")

    result.update(
        {
            "status": STATUS_OK,
            "currency": entry.get("currency"),
            "total_balance": decimal_to_str(total),
            "granted_balance": decimal_to_str(parse_decimal(entry.get("granted_balance"))),
            "topped_up_balance": decimal_to_str(parse_decimal(entry.get("topped_up_balance"))),
            "is_available": bool(is_available) if isinstance(is_available, bool) else None,
            "updated_at": iso_now(),
            "error_detail": None,
        }
    )
    log.info("DeepSeek 余额查询成功（币种 %s，金额见输出 JSON）", entry.get("currency"))
    return result


if __name__ == "__main__":  # 独立执行
    import json
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from collectors import common

    common.setup_logging()
    common.load_env_file()
    print(json.dumps(collect(), ensure_ascii=False, indent=2))
