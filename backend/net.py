"""全软件智能双通路网络引擎（兼容开梯子规则/全局/TUN模式 与 断开梯子纯直连）
- 国内通道（A股行情/K线/五档/公告/季报/飞书/钉钉）：默认直连优先，直连不通自动切换系统代理；
- 海外/AI通道（ChatGPT/Gemini）：默认系统代理优先，不通自动回退直连（DeepSeek/通义千问/Kimi等国内AI自动走国内通道）；
- 自动记忆当前可用通路（有效期 5 分钟），一旦用户开关梯子导致当前通路失效，立即无感切回另一条通路。
"""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_PROXY_OPENER = urllib.request.build_opener()

_PREF_LOCK = threading.Lock()
# route_group -> (preferred_route_name, updated_timestamp)
_ROUTE_PREF: dict[str, tuple[str, float]] = {}
# route_group -> consecutive failure count on current preferred route
_FAIL_STREAK: dict[str, int] = {}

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


def detect_ai_route_group(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    for dom in _DOMESTIC_AI_HOSTS:
        if host == dom or host.endswith("." + dom):
            return "domestic"
    return "overseas"


def _get_ordered_routes(route_group: str) -> list[tuple[str, urllib.request.OpenerDirector]]:
    default_first = "直连" if route_group == "domestic" else "系统代理"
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
    """仅当主通路连续失败 3 次且备用通路成功时才切换记忆路由，防止批量并发偶发抖动误把国内批量请求拖进 VPN 代理"""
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
    """智能双通路 GET：自动兼容开/关梯子"""
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        **(headers or {}),
    }
    routes = _get_ordered_routes(route_group)
    # If no system proxy is configured in OS/env, no need to try duplicate proxy route after direct
    if not _has_system_proxy():
        routes = [("直连", _DIRECT_OPENER)]

    last_err = None
    for idx, (rname, opener) in enumerate(routes):
        t = timeout if idx == 0 else max(timeout, 7.0)
        try:
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            with opener.open(req, timeout=t) as resp:
                raw = resp.read()
            _remember_route(route_group, rname, is_fallback=(idx > 0))
            return raw.decode(encoding, errors="ignore")
        except urllib.error.HTTPError as e:
            # 429/502/503/504 may be proxy/edge transient errors; allow fallback route
            if e.code in (429, 502, 503, 504) and idx + 1 < len(routes):
                last_err = e
                continue
            raise
        except Exception as e:
            last_err = e
    raise last_err or RuntimeError("网络请求失败")


def smart_post_json(
    url: str,
    payload: dict,
    *,
    headers: dict | None = None,
    timeout: float = 10.0,
    route_group: str = "domestic",
    return_route: bool = False,
):
    """智能双通路 POST JSON：自动兼容开/关梯子，且正确读取 HTTP 错误体 JSON"""
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AStockWorkbench/1.4",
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
            if e.code in (502, 503, 504) and idx + 1 < len(routes):
                last_err = RuntimeError(f"HTTP {e.code} {e.reason}: {body[:160]}")
                continue
            try:
                parsed = json.loads(body)
                return (parsed, rname) if return_route else parsed
            except Exception:
                raise RuntimeError(f"HTTP {e.code} {e.reason}: {body[:200]}")
        except Exception as e:
            last_err = e
    raise last_err or RuntimeError("网络请求失败")
