"""Safe classification for the existing read-only Codex App Server protocol."""
import json
import re

MARKER = "DASHBOARD_CODEX_DIAGNOSTIC:"
CATEGORIES = {"authentication", "timeout", "network", "process", "api", "parse", "ok"}


class CodexQueryError(RuntimeError):
    def __init__(self, category, reason, *, method=None, http_status=None, rpc_code=None, retryable=False):
        self.detail = {"category": category, "reason": reason, "method": method,
            "http_status": http_status, "rpc_code": rpc_code, "retryable": retryable}
        super().__init__(f"Codex {category}: {reason}" + (f" ({method})" if method else ""))


def classify_error(error, *, method=None):
    """Inspect text in memory; all returned values come from fixed vocabularies."""
    if isinstance(error, CodexQueryError):
        return dict(error.detail)
    message = str(error.get("message", "")) if isinstance(error, dict) else str(error)
    data = error.get("data") if isinstance(error, dict) else None
    status = None
    if isinstance(data, dict):
        for key in ("http_status", "httpStatus", "status", "status_code"):
            candidate = data.get(key)
            if type(candidate) is int and 400 <= candidate < 600:
                status = candidate
                break
    match = re.search(r"(?i)(?:http(?: error| status)?|status(?:_code| code)?)\s*[:=]?\s*([45]\d{2})\b", message)
    if status is None and match:
        status = int(match[1])
    code = error.get("code") if isinstance(error, dict) else None
    code = code if type(code) is int else None
    lower = message.lower()
    category, reason, retryable = "api", "rpc_error", False
    if status in (401, 403) or any(x in lower for x in ("authentication required", "authentication is required", "unauthorized", "unauthenticated", "not authenticated", "not logged in", "refresh_token", "refresh token", "access token expired", "invalid_grant", "please log in")):
        category, reason = "authentication", "credentials_rejected"
    elif isinstance(error, TimeoutError) or any(x in lower for x in ("timed out", "timeout", "超时")):
        category, reason, retryable = "timeout", "response_timeout", method != "initialize"
    elif status is not None and status >= 500:
        category, reason, retryable = "network", "upstream_server_error", True
    elif any(x in lower for x in ("certificate", "sslerror", "tls error")):
        category, reason = "network", "tls_validation_failed"
    elif any(x in lower for x in ("error sending request", "connection refused", "connection reset", "connectionerror", "dns", "econnreset", "econnrefused")):
        category, reason, retryable = "network", "transport_error", True
    elif isinstance(error, (OSError, BrokenPipeError)):
        category, reason = "process", "local_process_error"
    elif isinstance(error, (ValueError, json.JSONDecodeError)):
        category, reason = "parse", "invalid_response"
    elif status == 429:
        reason = "rate_limited"  # No short-backoff retry without a Retry-After contract.
    return {"category": category, "reason": reason, "method": method,
        "http_status": status, "rpc_code": code, "retryable": retryable}


def process_failure(process=None, exception=None):
    if exception is not None:
        if type(exception).__name__ == "TimeoutExpired":
            # A killed Python parent cannot prove its App Server tree is gone.
            # Only the probe's own (cleaned-up) RPC/network timeout may retry.
            return {"category":"timeout","reason":"child_timeout","method":None,"http_status":None,"rpc_code":None,"retryable":False}
        return classify_error(exception)
    text = (getattr(process,"stdout",None) or "") + "\n" + (getattr(process,"stderr",None) or "")
    for line in text.splitlines():
        if line.startswith(MARKER):
            try:
                payload=json.loads(line[len(MARKER):])
                # The child only uses these local constants. Never accept remote text.
                if payload.get("category") in CATEGORIES:
                    known_reasons={"credentials_rejected","response_timeout","upstream_server_error","tls_validation_failed","transport_error","local_process_error","invalid_response","rpc_error","rate_limited","server_exited","empty_limits","initialization_timeout","broken_pipe","invalid_rpc_response"}
                    return {"category":payload["category"],"reason":payload.get("reason") if payload.get("reason") in known_reasons else "rpc_error",
                        "method":payload.get("method") if payload.get("method") in {"initialize","account/rateLimits/read"} else None,
                        "http_status":payload.get("http_status") if type(payload.get("http_status")) is int and 400<=payload["http_status"]<600 else None,
                        "rpc_code":payload.get("rpc_code") if type(payload.get("rpc_code")) is int else None,
                        "retryable":payload.get("retryable") is True and payload["category"] in {"network","timeout"}}
            except (ValueError,TypeError,AttributeError):
                pass
    # Compatibility with an older probe. Unknown failures never trigger retries.
    if "TimeoutError" in text:
        return classify_error(TimeoutError("timeout"),method="account/rateLimits/read")
    return classify_error(text)
