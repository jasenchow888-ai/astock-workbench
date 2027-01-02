"""Host-scoped routes. Preferences never include request URLs or proxy credentials."""

import os
import random
import math
from email.utils import parsedate_to_datetime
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
_PROXY_OPENER = None  # compatibility for isolated transport fakes
_generation = 0
_signature = None
_gate = threading.Lock()
_capacity = {}
_observer = None
_observer_detail = None
_NET_DIAG_LOCK = threading.Lock()
_HOST_DIAG: dict[str, dict] = {}


def observe(callback):
    global _observer
    _observer = callback


def observe_detail(callback):
    global _observer_detail
    _observer_detail = callback


def _source_label_for_host(host: str) -> str:
    h = str(host or "").lower()
    if "gtimg.cn" in h:
        return "腾讯行情(qt/ifzq.gtimg.cn)"
    if "sina.com.cn" in h or "sinajs.cn" in h:
        return "新浪行情(sina)"
    if "eastmoney.com" in h:
        return "东方财富"
    if "cninfo.com.cn" in h:
        return "巨潮资讯"
    return h or "未知源"


def _now_bj_str() -> str:
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def _record_host_diag(host: str, route: str, *, ok: bool, error_code: str = "", http_status: int | None = None, retry_status: str = "", summary: str = "") -> dict:
    now_s = _now_bj_str()
    src = _source_label_for_host(host)
    with _NET_DIAG_LOCK:
        st = _HOST_DIAG.setdefault(host or "unknown", {
            "host": host or "unknown",
            "source": src,
            "last_route": route,
            "last_request_time": now_s,
            "last_success_time": "",
            "last_error_time": "",
            "last_error_code": "",
            "http_status": None,
            "consecutive_failures": 0,
            "retry_status": "正常",
            "summary": "",
        })
        st["last_route"] = route
        st["last_request_time"] = now_s
        if ok:
            st["last_success_time"] = now_s
            st["last_error_code"] = ""
            st["http_status"] = http_status or 200
            st["consecutive_failures"] = 0
            st["retry_status"] = "正常"
            st["summary"] = summary or "请求成功"
        else:
            st["last_error_time"] = now_s
            st["last_error_code"] = error_code
            st["http_status"] = http_status
            st["consecutive_failures"] = int(st.get("consecutive_failures") or 0) + 1
            st["retry_status"] = retry_status or "等待重试"
            st["summary"] = summary or error_code
        return dict(st)


def get_network_diagnostics() -> dict[str, dict]:
    with _NET_DIAG_LOCK:
        return {k: dict(v) for k, v in _HOST_DIAG.items()}


def _event(reason, group, detail=None):
    if _observer_detail:
        try:
            _observer_detail(reason, group, detail)
            return
        except Exception:
            pass
    if _observer:
        try:
            _observer(reason, group)
        except Exception:
            pass


def local_bypass():
    for key in ("no_proxy", "NO_PROXY"):
        previous = os.environ.get(key, "")
        os.environ[key] = ",".join(
            dict.fromkeys(
                filter(None, [*previous.split(","), "localhost", "127.0.0.1", "::1"])
            )
        )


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
        super().__init__(
            message or f"上游主机 {host} 触发限流(429)，退避 {int(retry_after)} 秒"
        )


def _extract_host(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def get_host_backoff_remaining(url_or_host: str, route_group: str = "scanner") -> float:
    host = _extract_host(url_or_host) if "://" in url_or_host else url_or_host.lower()
    with _BACKOFF_LOCK:
        until = _HOST_BACKOFF_UNTIL.get((route_group, host), 0.0)
    return max(0.0, until - time.monotonic())


def record_host_429(
    url_or_host: str,
    route_group: str = "scanner",
    retry_after_header: str | None = None,
) -> float:
    host = _extract_host(url_or_host) if "://" in url_or_host else url_or_host.lower()
    parsed_ra: float | None = None
    if retry_after_header:
        try:
            parsed_ra = float(str(retry_after_header).strip())
        except Exception:
            try:
                parsed_ra = (
                    parsedate_to_datetime(str(retry_after_header)).timestamp()
                    - time.time()
                )
            except (TypeError, ValueError, OverflowError):
                parsed_ra = None
    with _BACKOFF_LOCK:
        key = (route_group, host)
        streak = _HOST_429_STREAK.get(key, 0) + 1
        _HOST_429_STREAK[key] = streak
        if parsed_ra is not None and math.isfinite(parsed_ra) and parsed_ra > 0:
            delay = max(5.0, parsed_ra)
        else:
            delay = min(600, 30 * 2 ** min(streak - 1, 5)) + random.uniform(0, 5)
        _HOST_BACKOFF_UNTIL[key] = max(
            _HOST_BACKOFF_UNTIL.get(key, 0), time.monotonic() + delay
        )
    _event("RATE_LIMIT", route_group)
    return delay


def reset_host_backoff(
    url_or_host: str | None = None, route_group: str | None = None
) -> None:
    with _BACKOFF_LOCK:
        if url_or_host is None and route_group is None:
            _HOST_BACKOFF_UNTIL.clear()
            _HOST_429_STREAK.clear()
            return
        host = (
            _extract_host(url_or_host)
            if (url_or_host and "://" in url_or_host)
            else (url_or_host or "").lower()
        )
        for k in list(_HOST_BACKOFF_UNTIL.keys()):
            if (route_group is None or k[0] == route_group) and (
                not host or k[1] == host
            ):
                _HOST_BACKOFF_UNTIL.pop(k, None)
                _HOST_429_STREAK.pop(k, None)


def get_route_diagnostics():
    with _BACKOFF_LOCK:
        busy = sum(t > time.monotonic() for t in _HOST_BACKOFF_UNTIL.values())
    return dict(generation=_generation, active_cooldowns=busy)


def _expire_sessions():
    global _generation
    with _PREF_LOCK:
        _generation += 1
        _ROUTE_PREF.clear()


def _configuration():
    global _signature
    proxies = urllib.request.getproxies()
    # On Windows a process-only NO_PROXY produces a nonempty mapping
    # and urllib would otherwise omit Internet Settings entirely.
    registry=getattr(urllib.request,"getproxies_registry",None)
    if registry and not any(proxies.get(k) for k in ("http","https","all")):
        proxies={**registry(),**proxies}
    try:
        interfaces = tuple(socket.if_nameindex())
    except (AttributeError, OSError):
        interfaces = ()
    sig = (
        tuple(sorted(proxies.items())),
        interfaces,
        os.getenv("REQUESTS_CA_BUNDLE"),
        os.getenv("CURL_CA_BUNDLE"),
    )
    with _gate:
        changed = sig != _signature
        if changed:
            _signature = sig
            _expire_sessions()
    if changed:
        _event("PROXY_CHANGED", "network")
    return proxies


class _FallbackSession:
    def __init__(self):
        self.trust_env = False
        self.proxies = {}
        self.verify = True

    def close(self):
        pass


def _session(group, route, opener):
    if getattr(_TLS, "generation", None) != _generation:
        for session in getattr(_TLS, "sessions", {}).values():
            session.close()
        _TLS.generation = _generation
        _TLS.sessions = {}
    key = group, route
    if key not in _TLS.sessions:
        s = _requests_mod.Session() if _requests_mod is not None else _FallbackSession()
        s.trust_env = False
        s.proxies = getattr(opener, "mapped_proxies", {})
        s.verify = (
            os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or True
        )
        _TLS.sessions[key] = s
    return _TLS.sessions[key]


def detect_ai_route_group(url: str) -> str:
    host = _extract_host(url)
    for dom in _DOMESTIC_AI_HOSTS:
        if host == dom or host.endswith("." + dom):
            return "domestic"
    return "overseas"


def _has_system_proxy():
    return any(urllib.request.getproxies().get(k) for k in ("http", "https", "all"))


def _get_ordered_routes(group, url):
    mapping = _configuration()
    target = urllib.parse.urlsplit(url)
    host = target.hostname or ""
    direct = ("直连", _DIRECT_OPENER)
    proxy = mapping.get(target.scheme) or mapping.get("all")
    if (
        not proxy
        or host in ("localhost", "::1", "127.0.0.1")
        or urllib.request.proxy_bypass(host)
        or urllib.request.proxy_bypass(target.netloc)
    ):
        return [direct]
    mapped = {target.scheme: proxy}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(mapped))
    opener.mapped_proxies = mapped
    routes = [direct, ("系统代理", opener)]
    if group == "overseas":
        routes.reverse()
    with _PREF_LOCK:
        pref = _ROUTE_PREF.get((group, host, _generation))
        if pref and time.monotonic() - pref[1] < 300 and pref[0] != routes[0][0]:
            routes.reverse()
    return routes


def _remember_route(key, route):
    with _PREF_LOCK:
        old = _ROUTE_PREF.get(key)
        if not old or old[0] != route or time.monotonic() - old[1] >= 300:
            _ROUTE_PREF[key] = (route, time.monotonic())


def _check_limit(host, group):
    # Independent reservations protect risk polling. A real upstream 429 applies to all lanes.
    rem = max(get_host_backoff_remaining(host, g) for g in (group, "upstream"))
    if rem:
        raise RateLimitError(host, rem)


def _limited(host, group, headers):
    delay = record_host_429(host, group, (headers or {}).get("Retry-After"))
    record_host_429(host, "upstream", str(delay))
    return RateLimitError(host, delay)


def _remaining(end):
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError("请求预算已用尽")
    return left


def smart_get(
    url,
    *,
    headers=None,
    timeout=6.0,
    encoding="utf-8",
    route_group="domestic",
    validator=None,
):
    host = _extract_host(url)
    if getattr(_TLS, "holding", False):
        route_group = "holding"
    deadline = time.monotonic() + timeout
    routes = _get_ordered_routes(route_group, url)
    with _gate:
        lane = "risk" if route_group == "holding" else "shared"
        slot = _capacity.setdefault(
            (host, lane), threading.BoundedSemaphore(2 if lane == "risk" else 5)
        )
    if not slot.acquire(timeout=_remaining(deadline)):
        raise TimeoutError("上游并发预算不足")
    hdrs = {"User-Agent": "Mozilla/5.0 AStockWorkbench/1.8", **(headers or {})}
    try:
        for i, (name, opener) in enumerate(routes):
            _check_limit(host, route_group)
            key = route_group, host, _generation
            t = _remaining(deadline) / (len(routes) - i)
            try:
                if _requests_mod is not None:
                    with _session(route_group, name, opener).get(
                        url,
                        headers=hdrs,
                        timeout=(min(t, 2), t),
                        stream=True,
                        allow_redirects=False,
                    ) as response:
                        if response.status_code == 429:
                            raise _limited(host, route_group, response.headers)
                        if not 200 <= response.status_code < 300:
                            raise urllib.error.HTTPError(
                                url,
                                response.status_code,
                                "HTTP",
                                response.headers,
                                None,
                            )
                        parts = []
                        for chunk in response.iter_content(65536):
                            _remaining(deadline)
                            parts.append(chunk)
                        raw = b"".join(parts)
                else:
                    req = urllib.request.Request(url, headers=hdrs)
                    with opener.open(req, timeout=t) as response:
                        parts = []
                        while True:
                            _remaining(deadline)
                            chunk = response.read(65536)
                            if not chunk:
                                break
                            if not isinstance(chunk, (bytes, bytearray)):
                                parts = [chunk]
                                break
                            parts.append(chunk)
                            if len(chunk) < 65536:
                                break
                        raw = b"".join(parts)
                _remaining(deadline)
                body = raw.decode(encoding, errors="replace").strip()
                if not body or body.startswith("<"):
                    raise ValueError("BAD_FORMAT")
                if validator and not validator(body):
                    raise ValueError("INVALID_RESPONSE")
                if validator:
                    _remember_route(key, name)
                _record_host_diag(host, name, ok=True, http_status=200)
                return body
            except RateLimitError:
                _record_host_diag(host, name, ok=False, error_code="RATE_LIMIT", http_status=429, retry_status="限流退避中", summary="上游返回429限流")
                raise
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    _record_host_diag(host, name, ok=False, error_code="RATE_LIMIT", http_status=429, retry_status="限流退避中", summary="上游返回429限流")
                    raise _limited(host, route_group, e.headers)
                diag = _record_host_diag(
                    host, name, ok=False, error_code="UPSTREAM_HTTP", http_status=int(e.code),
                    retry_status="切换通路重试" if (i + 1 < len(routes) and e.code in (502, 503, 504)) else "终止重试",
                    summary=f"HTTP {e.code} 响应异常",
                )
                if e.code not in (502, 503, 504):
                    _event("UPSTREAM_HTTP", route_group, detail={
                        "source": diag["source"], "route": name, "http_status": int(e.code),
                        "request_time": diag["last_request_time"], "last_success_time": diag["last_success_time"],
                        "retry_status": "非临时HTTP错误，已停止重试", "category": "UPSTREAM_HTTP",
                        "summary": f"上游返回 HTTP {e.code}",
                    })
                    raise RuntimeError(f"HTTP {e.code}") from None
                error = "UPSTREAM_HTTP"
                err_detail = {
                    "source": diag["source"], "route": name, "http_status": int(e.code),
                    "request_time": diag["last_request_time"], "last_success_time": diag["last_success_time"],
                    "retry_status": "切换通路重试" if i + 1 < len(routes) else "等待下轮重试",
                    "category": "UPSTREAM_HTTP", "summary": f"上游返回临时错误 HTTP {e.code}",
                }
            except ValueError as ve:
                is_bad_fmt = str(ve) == "BAD_FORMAT"
                error = "BAD_FORMAT" if is_bad_fmt else "INVALID_RESPONSE"
                diag = _record_host_diag(
                    host, name, ok=False, error_code=error, http_status=200,
                    retry_status="切换通路重试" if i + 1 < len(routes) else "等待下轮重试",
                    summary="返回为空或HTML页" if is_bad_fmt else "行情字段结构或代码校验未通过",
                )
                err_detail = {
                    "source": diag["source"], "route": name, "http_status": 200,
                    "request_time": diag["last_request_time"], "last_success_time": diag["last_success_time"],
                    "retry_status": diag["retry_status"], "category": error, "summary": diag["summary"],
                }
            except Exception as exc:
                low_exc = f"{type(exc).__name__} {exc}".lower()
                if name == "proxy" or any(tok in low_exc for tok in ("proxyerror", "cannot connect to proxy", "proxy")):
                    error = "PROXY_ERROR"
                    err_sum = "代理通路连接或转发异常"
                elif "timeout" in low_exc or isinstance(exc, (TimeoutError, socket.timeout)):
                    error = "TIMEOUT"
                    err_sum = "上游请求超时"
                elif isinstance(exc, (socket.gaierror, ConnectionRefusedError)) or any(
                    tok in low_exc for tok in ("connection refused", "10061", "getaddrinfo", "name or service not known", "nodename", "unreachable")
                ):
                    error = "SOURCE_UNREACHABLE"
                    err_sum = "行情源不可达或连接被拒"
                else:
                    error = "NETWORK_ERROR"
                    err_sum = f"网络连接异常({type(exc).__name__})"
                _expire_sessions()
                diag = _record_host_diag(
                    host, name, ok=False, error_code=error,
                    retry_status="切换通路重试" if i + 1 < len(routes) else "等待下轮重试",
                    summary=err_sum,
                )
                err_detail = {
                    "source": diag["source"], "route": name,
                    "request_time": diag["last_request_time"], "last_success_time": diag["last_success_time"],
                    "retry_status": diag["retry_status"], "category": error, "summary": err_sum,
                }
            _event(error, route_group, detail=err_detail)
        raise RuntimeError(error)
    finally:
        slot.release()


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
        if isinstance(
            reason,
            (
                TimeoutError,
                socket.timeout,
                ConnectionResetError,
                BrokenPipeError,
                http.client.HTTPException,
            ),
        ):
            return False
        low = str(reason or exc).lower()
        if any(
            tok in low
            for tok in (
                "connection refused",
                "10061",
                "name or service not known",
                "nodename nor servname",
                "getaddrinfo failed",
                "cannot connect to proxy",
                "proxyerror",
            )
        ):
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
    deadline = time.monotonic() + timeout
    host = _extract_host(url)
    routes = _get_ordered_routes(route_group, url)
    last_err = None
    for idx, (rname, opener) in enumerate(routes):
        _check_limit(host, route_group)
        t = _remaining(deadline) / (len(routes) - idx)
        try:
            req = urllib.request.Request(
                url, data=raw_bytes, headers=hdrs, method="POST"
            )
            with opener.open(req, timeout=t) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
            _remaining(deadline)
            try:
                parsed = json.loads(body)
            except Exception:
                raise AmbiguousDeliveryError("响应格式未知") from None
            return (parsed, rname) if return_route else parsed
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise _limited(host, route_group, e.headers)
            if e.code in (502, 503, 504) and not idempotent:
                raise AmbiguousDeliveryError(f"HTTP {e.code}，投递结果未知") from None
            if e.code in (502, 503, 504) and idx + 1 < len(routes):
                continue
            raise RuntimeError(f"HTTP {e.code}") from None
        except Exception as e:
            if (not idempotent) and (not _is_provably_pre_send_error(e)):
                raise AmbiguousDeliveryError("投递结果未知，禁止重发") from None
            last_err = RuntimeError("连接未建立")
            if idx + 1 < len(routes):
                continue
    raise last_err or RuntimeError("网络请求失败")
