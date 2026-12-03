"""京东 JoyAgent 积分余额采集器。

【方案 A 调查结论】（对前端 bundle /pl/assets/index-*.js 的只读检查 + 登录态实测，
非猜测）：
  - 积分数据来源为两个只读接口（基座 https://agentrs.jd.com，前端 axios 真实基址）：
      GET  /api/saas/resources/points/user-points-account/v1/list-by-user
           -> data.pointsIssueRecordMap = {积分包类型: 剩余积分}
      POST /api/saas/resources/points/user-points-account/v1/page-issue-record-by-user
           -> data.list[] = 积分包发放明细（含 remainPoints / expiredTime epoch ms）
    前端请求拦截器统一附加 header `logintype: PIN_JD_CLOUD`；
    鉴权依赖京东 SSO cookie 会话；失效可能为 HTTP 200 + 业务码 401，或登录页，
    不存在免鉴权的公开积分 API。
  - 平台有"积分包"概念（有效期 1 个月或 1 年，优先扣最先过期的包），
    与任务的 expiring_points（分批到期）要求对应。

【实施方案 B】Playwright + 独立浏览器用户数据目录：
  - 首次使用需用户在打开的浏览器窗口手动完成登录及必要验证（本工具不绕过任何验证）。
  - 登录态保存在专用 profile 目录（默认 data/joyagent_profile），与日常浏览器隔离。
  - 查询时优先复用浏览器会话 Cookie 请求上述两个只读接口（source=api）；
    不每轮加载 SPA，以免触发网页的 SSO 自动退出分支。不使用截图 OCR。
  - 仅在官方 userInfo 明确返回 replaceCredential 时执行该正常授权流程一次。
  - 登录过期只返回 auth_required 状态，绝不伪造数据。
  - 只读积分账户数据；不获取无关账户信息；不发起任何模型请求。

安全：不导出、打印或手工改写 Cookie / localStorage；由原浏览器正常持久化。
接口响应中的 userId 等标识
不写入日志；错误文本经脱敏。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from .common import (
    DATA_DIR,
    PROJECT_ROOT,
    STATUS_AUTH_REQUIRED,
    STATUS_ERROR,
    STATUS_NOT_INSTALLED,
    STATUS_OK,
    get_logger,
    iso_now,
    make_provider_result,
)

log = get_logger("collector.joyagent")

API_BASE = "https://agentrs.jd.com"
POINTS_LIST_PATH = "/api/saas/resources/points/user-points-account/v1/list-by-user"
POINTS_ISSUE_PATH = "/api/saas/resources/points/user-points-account/v1/page-issue-record-by-user"
POINTS_URL = os.environ.get("JOYAGENT_POINTS_URL", "").strip() or "https://joyagent.jd.com/pl/points-mall"
LOGIN_WAIT_SECONDS = 600          # 交互登录最长等待（手动扫码/验证）
PAGE_TIMEOUT_MS = 45_000
API_WAIT_SECONDS = 15
ISSUE_PAGE_SIZE = 50              # 单页足够覆盖常规积分包数量

# 北京时间（京东服务端时间戳均按东八区语义）
_TZ_CN = timezone(timedelta(hours=8))

_LOGIN_URL_HINTS = ("passport", "login", "sso.jd", "account.jdcloud", "/auth")
_LOGIN_TEXT_MARKERS = ("扫码登录", "账号登录", "请登录", "登录京东", "京东登录", "立即登录", "登录 / 注册")


def get_profile_dir() -> str:
    """JoyAgent 专用浏览器 profile 目录（独立于日常浏览器）。"""
    override = os.environ.get("JOYAGENT_PROFILE_DIR", "").strip()
    profile = Path(override).expanduser() if override else DATA_DIR / "joyagent_profile"
    # A scheduled task's working directory must never select a different profile.
    if not profile.is_absolute():
        profile = PROJECT_ROOT / profile
    return str(profile.resolve())


# ---------------------------------------------------------------- 页面判定

def _looks_like_login(page) -> bool:
    try:
        if page.is_closed():
            return True  # A closed tab is not evidence of successful authentication.
        url = (page.url or "").lower()
    except Exception:
        return True
    if url and any(h in url for h in _LOGIN_URL_HINTS):
        return True
    try:
        body = page.inner_text("body", timeout=2000)[:2000]
    except Exception:
        return False
    return any(marker in body for marker in _LOGIN_TEXT_MARKERS)


def _live_page(context, preferred=None):
    pages = [p for p in context.pages if not p.is_closed()]
    # SSO can finish in a new tab while the original guest tab stays open.
    joy_pages = [p for p in pages if urlsplit(p.url).hostname == "joyagent.jd.com"]
    if joy_pages:
        return joy_pages[-1]
    if preferred in pages:
        return preferred
    return pages[0] if pages else None


def _wait_for_manual_login(page, context, diagnostics):
    """等待用户在已打开的浏览器窗口完成手动登录（含验证码等）。"""
    print()
    print("=" * 60)
    print("请在打开的浏览器窗口中完成 JoyAgent 登录（含必要的验证）。")
    print(f"最长等待 {LOGIN_WAIT_SECONDS // 60} 分钟；完成后本程序会自动继续。")
    print("=" * 60)
    deadline = time.monotonic() + LOGIN_WAIT_SECONDS
    while time.monotonic() < deadline:
        page = _live_page(context, page)
        if page is None:
            return None  # Do not open another window if the user closed this one.
        try:
            page.wait_for_timeout(2000)
            if urlsplit(page.url).hostname == "joyagent.jd.com" and not _looks_like_login(page):
                payload, kind = _request_json(page, "GET", f"{API_BASE}{POINTS_LIST_PATH}", diagnostics=diagnostics)
                if kind == "json" and _parse_list_payload(payload) is not None:
                    print("已从积分接口确认登录成功，继续查询…")
                    return page, payload
                page.wait_for_timeout(3000)
        except Exception:
            if not context.pages:
                return None
    return None


# ---------------------------------------------------------------- 解析

def _epoch_ms_to_iso(value) -> str | None:
    """京东 epoch 毫秒 -> ISO 8601（北京时间）。失败返回 None。"""
    try:
        ms = int(float(value))
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    dt = datetime.fromtimestamp(ms / 1000, tz=_TZ_CN)
    return dt.isoformat(timespec="seconds")


def _to_number(value):
    """积分值转 int（整数）或 float；失败返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text or not re.fullmatch(r"-?\d+(?:\.\d+)?", text):
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if number < 0:
        return None
    return int(number) if number.is_integer() else round(number, 2)


def _parse_list_payload(payload) -> dict | None:
    """解析 list-by-user：data.pointsIssueRecordMap = {包类型: 剩余积分}。"""
    if not isinstance(payload, dict) or payload.get("code") != 0:
        return None
    data = payload.get("data") or {}
    bucket = data.get("pointsIssueRecordMap")
    if not isinstance(bucket, dict):
        return None
    total = 0.0
    found = False
    for value in bucket.values():
        number = _to_number(value)
        if number is not None:
            found = True
            total += float(number)
    if not found:
        return None  # 结构异常时不返回 0 冒充成功
    return {"remaining_points": round(total, 2)}


def _parse_issue_payload(payload) -> list:
    """解析 page-issue-record-by-user：剩余 > 0 的积分包分批到期明细。"""
    if not isinstance(payload, dict) or payload.get("code") != 0:
        return []
    data = payload.get("data") or {}
    records = data.get("list") or []
    expiring = []
    for record in records:
        if not isinstance(record, dict):
            continue
        if record.get("isValid") == 0:
            continue
        remain = _to_number(record.get("remainPoints"))
        if remain is None or remain <= 0:
            continue
        expiring.append(
            {
                "points": remain,
                "expire_at": _epoch_ms_to_iso(record.get("expiredTime")),
            }
        )
    return expiring


def _read_points_from_dom(page):
    """DOM 兜底：仅在确认登录态（接口可用）后允许调用。

    余额显示在页面顶部导航："299,392.4 | 购买积分"。
    注意：游客页 FAQ 文案"当前积分包有效期为 1 个月…"会造成
    关键词"当前积分"误匹配（实测踩坑），故排除该词并锚定"购买积分"布局。
    """
    try:
        text = page.inner_text("body", timeout=3000)
    except Exception:
        return None
    # 优先：顶部导航"数字 购买积分"形态
    match = re.search(r"([\d,]+(?:\.\d+)?)\s*\n?\s*购买积分", text)
    if not match:
        match = re.search(
            r"(?:剩余积分|可用积分|我的积分|积分余额)[^\d\-]{0,12}([\d,]+(?:\.\d+)?)",
            text,
        )
    if not match:
        return None
    return _to_number(match.group(1))


# ---------------------------------------------------------------- 主流程

def _classify_response(status, url, text):
    """Separate transport, HTTP, business authentication and verification failures."""
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        payload = None
    code = payload.get("code") if isinstance(payload, dict) else None
    text = text or ""
    verification = any(term in text.lower() for term in ("captcha", "risk_verify", "security verification", "安全验证", "风险验证", "滑块验证", "短信验证"))
    if verification and (status in (401, 403) or payload is None or code not in (None, 0)):
        return payload, "verification_required"
    if status == 401 or code in (401, "401"):
        return payload, "auth_required"
    if status == 403 or code in (403, "403"):
        return payload, "forbidden"
    if status == 429:
        return payload, "rate_limited"
    if status >= 500:
        return payload, "server_error"
    if status >= 400:
        return payload, "http_error"
    if payload is not None:
        return payload, "json" if code in (None, 0) else "api_error"
    if any(term in urlsplit(url).netloc.lower() for term in ("passport", "sso.")) or any(marker in text for marker in _LOGIN_TEXT_MARKERS):
        return None, "auth_required"
    return None, "unexpected_response"


def _request_json(page, method: str, url: str, post_body: dict | None = None, *, diagnostics=None):
    """用浏览器会话 Cookie 请求只读接口；返回 (payload|None, kind)。

    No response text, redirect query, headers, cookies or identifiers enter diagnostics.
    """
    headers = {"logintype": "PIN_JD_CLOUD", "Accept": "application/json"}
    started=time.monotonic()
    if method == "POST":
        headers["Content-Type"] = "application/json"
    try:
        if method == "POST":
            resp = page.request.post(url, headers=headers, data=json.dumps(post_body or {}), timeout=PAGE_TIMEOUT_MS)
        else:
            resp = page.request.get(url, headers=headers, timeout=PAGE_TIMEOUT_MS)
        payload, kind = _classify_response(resp.status, resp.url, resp.text())
        if diagnostics is not None:
            code = payload.get("code") if isinstance(payload, dict) else None
            diagnostics.append({"method": method, "path": urlsplit(url).path,
                "http_status": resp.status, "business_code": code if type(code) is int else None, "kind": kind,
                "elapsed_seconds":round(time.monotonic()-started,3)})
        return payload, kind
    except Exception as exc:  # noqa: BLE001
        log.debug("request failed: %s", type(exc).__name__)
        kind = "timeout" if "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower() else "network_error"
        if diagnostics is not None:
            diagnostics.append({"method": method, "path": urlsplit(url).path, "http_status": None, "kind": kind,
                "elapsed_seconds":round(time.monotonic()-started,3)})
        return None, kind


def _renewal_url(payload):
    """Match the site's server-directed branch, never invent/extend a credential."""
    if not isinstance(payload, dict) or payload.get("code") != 401:
        return None
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        return None
    for field in ("redirectUrl", "loginUrl"):
        url = urlsplit(str(data.get(field) or ""))
        if url.scheme == "https" and url.netloc == "ssojdc.jd.com" and url.path == "/sso/replaceCredential":
            return "https://ssojdc.jd.com/sso/replaceCredential"
    return None


def _userinfo_authenticated(payload):
    # The official SPA checks BOTH code==0 and data.userId. A successful guest
    # response is not proof of an authenticated account. Do not return the ID.
    return (isinstance(payload,dict) and payload.get("code")==0
            and isinstance(payload.get("data"),dict) and bool(payload["data"].get("userId")))


def collect(*, interactive_login: bool = False) -> dict:
    """One shared profile guard covers scheduler, manual login and direct callers."""
    from core.runtime_checks import require_user_context, require_decryptable_profile, require_profile_idle, profile_query_lock
    from collectors.joyagent_session import record_session, record_guard_failure, profile_metadata
    result = make_provider_result("points", STATUS_ERROR)
    result.update(remaining_points=None, expiring_points=[], source=None)
    diagnostics = []
    profile = Path(get_profile_dir())
    try:
        require_user_context()
        require_decryptable_profile(profile)
        with profile_query_lock(profile):
            require_profile_idle(profile)
            before=profile_metadata(profile)
            result = _collect_guarded(interactive_login=interactive_login, diagnostics=diagnostics)
            diagnostics.append({"kind":"local_profile_metadata","before":before,"after":profile_metadata(profile)})
            try:
                record_session(result, diagnostics, profile, interactive=interactive_login)
            except Exception as exc:
                # A local notification failure must not discard a valid API result.
                log.warning("JoyAgent local diagnostic/notice failed: %s", type(exc).__name__)
        return result
    except Exception as exc:
        # Guard failures must not start Chromium, clear its locks, or create a profile.
        reason = "profile_busy" if "in use" in str(exc) or "already running" in str(exc) else "profile_unavailable"
        result.update(error_detail=f"JoyAgent {reason} ({type(exc).__name__}); original profile was not replaced.")
        log.warning("JoyAgent: %s", reason)
        try:
            record_guard_failure(reason, type(exc).__name__)
        except OSError:
            pass
        return result


def _collect_guarded(*, interactive_login: bool = False, diagnostics: list) -> dict:
    """查询 JoyAgent 积分。interactive_login=True 时打开有头浏览器引导手动登录。"""
    result = make_provider_result("points", STATUS_ERROR)
    result.update({"remaining_points": None, "expiring_points": [], "source": None})

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        result["status"] = STATUS_NOT_INSTALLED
        result["error_detail"] = (
            "playwright 未安装。请在项目目录执行：pip install -r requirements.txt "
            "&& python -m playwright install chromium"
        )
        return result

    playwright_mgr = None
    context = None
    try:
        playwright_mgr = sync_playwright().start()
        launch_kwargs: dict = {
            "headless": not interactive_login,
            "locale": "zh-CN",
        }
        if interactive_login:
            # 交互登录：窗口最大化并置于前台，便于用户操作
            launch_kwargs["args"] = ["--start-maximized"]
            launch_kwargs["viewport"] = None
        else:
            launch_kwargs["viewport"] = {"width": 1440, "height": 900}
        context = playwright_mgr.chromium.launch_persistent_context(
            get_profile_dir(), **launch_kwargs
        )
        page = context.pages[0] if context.pages else context.new_page()
        # Query existing session first. Loading the SPA on every poll can trigger
        # its automatic SSO logout branch on a business 401. Never call logout.
        payload, kind = _request_json(page, "GET", f"{API_BASE}{POINTS_LIST_PATH}", diagnostics=diagnostics)
        if kind == "auth_required":
            info, info_kind = _request_json(page, "GET", f"{API_BASE}/api/saas/user/v2/userInfo", diagnostics=diagnostics)
            renewal = _renewal_url(info)
            diagnostics.append({"kind":"session_diagnosis","userinfo_json_success":info_kind=="json",
                "authenticated_account":_userinfo_authenticated(info),"official_renewal_directed":bool(renewal),
                "reason":"server_rejected_points_session" if _userinfo_authenticated(info) else "server_session_unavailable_expiry_or_revocation_not_distinguishable"})
            if renewal:
                diagnostics.append({"kind": "official_server_directed_renewal"})
                try:
                    page.goto(renewal, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                    page.wait_for_timeout(4000)
                    payload, kind = _request_json(page, "GET", f"{API_BASE}{POINTS_LIST_PATH}", diagnostics=diagnostics)
                    if kind not in {"json", "verification_required"}:
                        kind = "auth_required"  # Original 401 is still unresolved.
                except PlaywrightError as exc:
                    diagnostics.append({"kind": "official_renewal_failed", "error_type": type(exc).__name__})
                    payload, kind = None, "auth_required"

        if kind in {"auth_required", "verification_required"} and interactive_login:
            page = _live_page(context, page)
            if page is not None:
                page.goto(POINTS_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                page.bring_to_front()  # Once only; never steal focus every 30 seconds.
                logged_in = _wait_for_manual_login(page, context, diagnostics)
                if logged_in:
                    page, payload = logged_in
                    kind = "json"

        # ---- 已登录：解析余额（前端 bundle 确认的真实数据源）----
        parsed = _parse_list_payload(payload) if kind == "json" else None

        if parsed is not None:
            # 分批到期明细（尽量获取；失败不影响余额）
            issue_payload, _ = _request_json(
                page, "POST", f"{API_BASE}{POINTS_ISSUE_PATH}",
                {"pageNo": 1, "pageSize": ISSUE_PAGE_SIZE},
                diagnostics=diagnostics,
            )
            expiring = _parse_issue_payload(issue_payload) if issue_payload else []

            result.update(
                {
                    "remaining_points": parsed["remaining_points"],
                    "expiring_points": expiring,
                    "source": "api",
                    "status": STATUS_OK,
                    "updated_at": iso_now(),
                    "error_detail": None,
                }
            )
            log.info("JoyAgent 积分查询成功（来源：真实接口响应，余额见输出 JSON）")
            return result

        # ---- 接口异常时的兜底与归因 ----
        if kind in {"auth_required", "verification_required"}:
            result["status"] = STATUS_AUTH_REQUIRED
            result["error_detail"] = f"JoyAgent {kind}; 请执行 tools/windows/run_joyagent_login.cmd 完成官方验证。"
            return result

        # DOM 兜底仅限"确认已登录"场景：顶部导航"数字 购买积分"
        # A network/403/401 error must never be replaced by a cached DOM balance.
        # DOM fallback requires a positively authenticated code=0 response.
        dom_value = _read_points_from_dom(page) if kind == "json" and isinstance(payload, dict) and payload.get("code") == 0 and urlsplit(page.url).hostname == "joyagent.jd.com" else None
        if dom_value is not None:
            result.update(
                {
                    "remaining_points": dom_value,
                    "expiring_points": [],
                    "source": "dom",
                    "status": STATUS_OK,
                    "updated_at": iso_now(),
                    "error_detail": None,
                }
            )
            log.info("JoyAgent 积分查询成功（来源：页面 DOM 兜底，接口解析失败）")
            return result

        result["error_detail"] = f"JoyAgent {kind}: no verified points returned."
        return result

    except PlaywrightError as exc:
        result["error_detail"] = f"JoyAgent browser_error ({type(exc).__name__}); no response or credential logged."
        diagnostics.append({"kind": "browser_error", "error_type": type(exc).__name__})
        return result
    except Exception as exc:  # noqa: BLE001 - 采集器内不让异常逃逸
        result["error_detail"] = f"JoyAgent internal_error ({type(exc).__name__})"
        return result
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        try:
            if playwright_mgr is not None:
                playwright_mgr.stop()
        except Exception:
            pass


if __name__ == "__main__":  # 独立执行（带登录引导）
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from collectors import common

    common.setup_logging()
    print(json.dumps(collect(interactive_login=True), ensure_ascii=False, indent=2))
