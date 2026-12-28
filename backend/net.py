"""全软件智能双通路网络引擎（兼容开梯子规则/全局/TUN模式 与 断开梯子纯直连）
- 国内通道（A股行情/K线/五档/公告/季报/飞书/钉钉）：默认直连优先，直连不通自动切换系统代理；
- 海外/AI通道（ChatGPT/Gemini）：默认系统代理优先，不通自动回退直连（DeepSeek/通义千问/Kimi等国内AI自动走国内通道）；
- 自动记忆当前可用通路（有效期 5 分钟），一旦用户开关梯子导致当前通路失效，立即无感切回另一条通路。
"""
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import requests as _requests_mod  # type: ignore
except Exception:
    _requests_mod = None

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_PROXY_OPENER = urllib.request.build_opener()

_PREF_LOCK = threading.Lock()
# route_group -> (preferred_route_name, updated_timestamp)
_ROUTE_PREF: dict[str, tuple[str, float]] = {}
# route_group -> consecutive failure count on current preferred route
_FAIL_STREAK: dict[str, int] = {}

# Per-host HTTP 429 backoff state (isolated by route_group + host so scanner 429 never blocks holdings!)
_BACKOFF_LOCK = threading.Lock()
_HOST_BACKOFF_UNTIL: dict[tuple[str, str], float] = {}
_HOST_429_STREAK: dict[tuple[str, str], int] = {}

# Thread-local persistent Keep-Alive sessions (direct vs system proxy)
_TLS = threading.local()

# Both domestic (holdings/alerts) and scanner (discovery) default to direct connection,
# while maintaining completely separate route preference & failure streak states.
DOMESTIC_ROUTE_GROUPS = frozenset({"domestic", "scanner"})

_DOMESTIC_AI_HOSTS = (
    "deepseek.com",
    "dashscope.aliyuncs.com",
    "moonshot.cn",
    "bigmodel.cn",
    "baidubce.com",
    "volces.com",
    "siliconflow.cn",
    "localhost",
    "127.0.0.1",
)


class RateLimitError(RuntimeError):
    """Raised when an upstream host returns HTTP 429 or is in active backoff window."""

    def __init__(self, host: str, retry_after: float, message: str = ""):
        self.host = host
        self.retry_after = retry_after
        super().__init__(message or f"上游主机 {host} 触发限流(429)，退避 {int(retry_after)} 秒")


def _extract_host(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def get_host_backoff_remaining(url_or_host: str, route_group: str = "scanner") -> float:
    host = _extract_host(url_or_host) if "://" in url_or_host else url_or_host.lower()
    with _BACKOFF_LOCK:
        until = _HOST_BACKOFF_UNTIL.get((route_group, host), 0.0)
    return max(0.0, until - time.time())


def record_host_429(url_or_host: str, route_group: str = "scanner", retry_after_header: str | None = None) -> float:
    host = _extract_host(url_or_host) if "://" in url_or_host else url_or_host.lower()
    parsed_ra: float | None = None
    if retry_after_header:
        try:
            parsed_ra = float(str(retry_after_header).strip())
        except Exception:
            parsed_ra = None
    with _BACKOFF_LOCK:
        key = (route_group, host)
        streak = _HOST_429_STREAK.get(key, 0) + 1
        _HOST_429_STREAK[key] = streak
        if parsed_ra is not None and parsed_ra > 0:
            delay = min(300.0, max(5.0, parsed_ra))
        else:
            delay = [30.0, 60.0, 180.0][min(streak - 1, 2)]
        _HOST_BACKOFF_UNTIL[key] = time.time() + delay
    return delay


def reset_host_backoff(url_or_host: str | None = None, route_group: str | None = None) -> None:
    with _BACKOFF_LOCK:
        if url_or_host is None and route_group is None:
            _HOST_BACKOFF_UNTIL.clear()
            _HOST_429_STREAK.clear()
            return
        host = _extract_host(url_or_host) if (url_or_host and "://" in url_or_host) else (url_or_host or "").lower()
        for k in list(_HOST_BACKOFF_UNTIL.keys()):
            if (route_group is None or k[0] == route_group) and (not host or k[1] == host):
                _HOST_BACKOFF_UNTIL.pop(k, None)
                _HOST_429_STREAK.pop(k, None)


def get_route_diagnostics() -> dict:
    now = time.time()
    with _PREF_LOCK:
        prefs = {k: {"route": v[0], "age_sec": round(now - v[1], 1)} for k, v in _ROUTE_PREF.items()}
    with _BACKOFF_LOCK:
        backoffs = {
            f"{rg}:{h}": round(until - now, 1)
            for (rg, h), until in _HOST_BACKOFF_UNTIL.items()
            if until > now
        }
    return {"route_prefs": prefs, "active_429_backoffs": backoffs}


def _get_requests_session(use_proxy: bool):
    if _requests_mod is None:
        return None
    attr = "proxy_sess" if use_proxy else "direct_sess"
    sess = getattr(_TLS, attr, None)
    if sess is None:
        sess = _requests_mod.Session()
        if not use_proxy:
            sess.trust_env = False
            sess.proxies = {"http": None, "https": None}
        setattr(_TLS, attr, sess)
    return sess


def detect_ai_route_group(url: str) -> str:
    host = _extract_host(url)
    for dom in _DOMESTIC_AI_HOSTS:
        if host == dom or host.endswith("." + dom):
            return "domestic"
    return "overseas"


def _get_ordered_routes(route_group: str) -> list[tuple[str, urllib.request.OpenerDirector]]:
    default_first = "直连" if route_group in DOMESTIC_ROUTE_GROUPS else "系统代理"
    with _PREF_LOCK:
        pref = _ROUTE_PREF.get(route_group)
        if pref and (time.time() - pref[1]) < 300.0:
            first = pref[0]
        else:
            first = default_first
    if first == "直连":
        return [("直连", _DIRECT_OPENER), ("系统代理", _PROXY_OPENER)]
    return [("系统代理", _PROXY_OPENER), ("直连", _DIRECT_OPENER)]


def _remember_route(route_group: str, route_name: str, is_fallback: bool = False) -> None:
    """仅当主通路连续失败 3 次且备用通路成功时才切换记忆路由，防止偶发抖动误切代理；
    scanner 与 domestic 独立记账，扫描限流绝不污染持仓/推送路由。"""
    with _PREF_LOCK:
        if not is_fallback:
            _FAIL_STREAK[route_group] = 0
            _ROUTE_PREF[route_group] = (route_name, time.time())
        else:
            streak = _FAIL_STREAK.get(route_group, 0) + 1
            _FAIL_STREAK[route_group] = streak
            if streak >= 3:
                _ROUTE_PREF[route_group] = (route_name, time.time())
                _FAIL_STREAK[route_group] = 0


def _has_system_proxy() -> bool:
    try:
        return bool(urllib.request.getproxies())
    except Exception:
        return False


def smart_get(
    url: str,
    *,
    headers: dict | None = None,
    timeout: float = 6.0,
    encoding: str = "utf-8",
    route_group: str = "domestic",
) -> str:
    """智能双通路 GET：自动兼容开/关梯子；支持 Keep-Alive 复用、按源 429 退避与 scanner/domestic 路由隔离"""
    host = _extract_host(url)
    if route_group == "scanner":
        rem = get_host_backoff_remaining(host, route_group="scanner")
        if rem > 0:
            raise RateLimitError(host, rem)

    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        **(headers or {}),
    }
    routes = _get_ordered_routes(route_group)
    if not _has_system_proxy():
        routes = [("直连", _DIRECT_OPENER)]

    last_err = None
    for idx, (rname, opener) in enumerate(routes):
        t = timeout if idx == 0 else max(timeout, 7.0)
        try:
            sess = _get_requests_session(use_proxy=(rname != "直连"))
            if sess is not None:
                resp = sess.get(url, headers=hdrs, timeout=t)
                if resp.status_code == 429:
                    ra = resp.headers.get("Retry-After")
                    delay = record_host_429(host, route_group=route_group, retry_after_header=ra)
                    raise RateLimitError(host, delay)
                if resp.status_code >= 400:
                    if resp.status_code in (502, 503, 504) and idx + 1 < len(routes):
                        last_err = RuntimeError(f"HTTP {resp.status_code}")
                        continue
                    resp.raise_for_status()
                raw = resp.content
            else:
                req = urllib.request.Request(url, headers=hdrs, method="GET")
                with opener.open(req, timeout=t) as resp:
                    raw = resp.read()
            _remember_route(route_group, rname, is_fallback=(idx > 0))
            if route_group == "scanner":
                reset_host_backoff(host, route_group="scanner")
            return raw.decode(encoding, errors="ignore")
        except RateLimitError:
            # Never dodge HTTP 429 by hopping onto VPN proxy! Respect rate limit cleanly.
            raise
        except urllib.error.HTTPError as e:
            if e.code == 429:
                ra = e.headers.get("Retry-After") if e.headers else None
                delay = record_host_429(host, route_group=route_group, retry_after_header=ra)
                raise RateLimitError(host, delay)
            if e.code in (502, 503, 504) and idx + 1 < len(routes):
                last_err = e
                continue
            raise
        except Exception as e:
            last_err = e
    raise last_err or RuntimeError("网络请求失败")


class AmbiguousDeliveryError(RuntimeError):
    """非幂等通知 POST 可能已提交至远端（如读超时/连接中断/502-504），严禁换路重发，须记为 unknown 并保留防重"""


def _is_provably_pre_send_error(exc: Exception) -> bool:
    """仅当异常可证明发生在请求报文发出之前（如 DNS 失败、TCP 连接被拒绝、本地代理未监听），才允许切换备用通路。
    读超时、连接重置、EOF、SSL 中断等均视为可能已提交，严禁自动换路重发非幂等通知！
    """
    if isinstance(exc, (socket.gaierror, ConnectionRefusedError)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
            return True
        if isinstance(reason, (TimeoutError, socket.timeout, ConnectionResetError, BrokenPipeError, http.client.HTTPException)):
            return False
        low = str(reason or exc).lower()
        if any(tok in low for tok in ("connection refused", "10061", "name or service not known", "nodename nor servname", "getaddrinfo failed", "cannot connect to proxy", "proxyerror")):
            return True
        return False
    return False


def smart_post_json(
    url: str,
    payload: dict,
    *,
    headers: dict | None = None,
    timeout: float = 10.0,
    route_group: str = "domestic",
    return_route: bool = False,
    idempotent: bool = False,
):
    """智能双通路 POST JSON：自动兼容开/关梯子，且正确读取 HTTP 错误体 JSON。
    安全原则（v1.7.2）：
    - 当 idempotent=False（默认，所有通知 Webhook）：仅在可证明「尚未发出请求」（DNS 失败 / TCP 拒连 / 本地代理不可达）时允许换路重试；
      一旦进入响应读取阶段出现超时、连接重置、EOF 或 502/503/504，立即抛出 AmbiguousDeliveryError，绝不换路二次提交！
    - 当 idempotent=True（如只读 AI 推理/查库接口）：允许跨路由自动回退。
    """
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AStockWorkbench/1.7",
        **(headers or {}),
    }
    routes = _get_ordered_routes(route_group)
    if not _has_system_proxy():
        routes = [("直连", _DIRECT_OPENER)]

    last_err = None
    for idx, (rname, opener) in enumerate(routes):
        t = timeout if idx == 0 else max(timeout, 10.0)
        try:
            req = urllib.request.Request(url, data=raw_bytes, headers=hdrs, method="POST")
            with opener.open(req, timeout=t) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
            _remember_route(route_group, rname)
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = {"_raw": body}
            return (parsed, rname) if return_route else parsed
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            if e.code in (502, 503, 504):
                if not idempotent:
                    raise AmbiguousDeliveryError(f"非幂等通知返回 HTTP {e.code}（结果未知，禁止换路重发）：{body[:160]}") from e
                if idx + 1 < len(routes):
                    last_err = RuntimeError(f"HTTP {e.code} {e.reason}: {body[:160]}")
                    continue
            try:
                parsed = json.loads(body)
                return (parsed, rname) if return_route else parsed
            except Exception:
                raise RuntimeError(f"HTTP {e.code} {e.reason}: {body[:200]}")
        except Exception as e:
            if (not idempotent) and (not _is_provably_pre_send_error(e)):
                raise AmbiguousDeliveryError(f"非幂等通知发送后读响应异常/超时（结果未知，禁止换路重发）：{e}") from e
            last_err = e
            if idx + 1 < len(routes):
                continue
    raise last_err or RuntimeError("网络请求失败")
