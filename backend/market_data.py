"""行情、财报缓存与公告数据引擎
优先复用本地日线 CSV（支持自动读取同级 astock-monitor-v2/data/）；
盘中实时行情和分时直连腾讯免费接口（qt.gtimg.cn / web.ifzq.gtimg.cn），无需复杂依赖；
在尚未下载全市场日线前，提供清晰的内置演示行情，确保首次打开即可体验完整 K 线、选股与计算器。
"""
import csv
import datetime as dt
import glob
import json
import math
import os
import random
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from backend.db import BASE_DIR, STORAGE_DIR, get_settings, save_settings
from backend.net import smart_get

LOCAL_DATA_DIR = os.path.join(STORAGE_DIR, "data")
UNIVERSE_CSV = os.path.join(STORAGE_DIR, "universe.csv")
FUNDAMENTALS_CSV = os.path.join(STORAGE_DIR, "fundamentals_cache.csv")
FLOAT_SHARES_CSV = os.path.join(STORAGE_DIR, "float_shares_cache.csv")
INDEX_CSV = os.path.join(STORAGE_DIR, "sh000001.csv")

UPDATE_STATE = {
    "running": False,
    "stage": "idle",
    "done": 0,
    "total": 0,
    "ok": 0,
    "fail": 0,
    "message": "尚未启动行情更新",
    "started_at": "",
    "finished_at": "",
}
_UPDATE_LOCK = threading.Lock()

# 演示股票库（首次未下载真实数据时用于体验全套功能，界面会明确标注“演示数据”）
DEMO_STOCKS = [
    {"code": "600872", "name": "中炬高新", "ex": "sh", "sector": "食品饮料", "base": 19.60, "profile": "v1_pullback", "ocf": 8.6, "deduct_yoy": 24.5, "turnover": 2.4},
    {"code": "600888", "name": "新疆众和", "ex": "sh", "sector": "有色金属", "base": 8.15, "profile": "v1_pullback", "ocf": 12.4, "deduct_yoy": 18.2, "turnover": 3.1},
    {"code": "000333", "name": "美的集团", "ex": "sz", "sector": "家用电器", "base": 68.50, "profile": "v2_slowbull", "ocf": 380.0, "deduct_yoy": 14.8, "turnover": 1.6},
    {"code": "600036", "name": "招商银行", "ex": "sh", "sector": "银行", "base": 36.80, "profile": "v2_slowbull", "ocf": 620.0, "deduct_yoy": 11.2, "turnover": 1.2},
    {"code": "601899", "name": "紫金矿业", "ex": "sh", "sector": "有色金属", "base": 17.40, "profile": "rps_leader", "ocf": 290.0, "deduct_yoy": 42.6, "turnover": 2.8},
    {"code": "002475", "name": "立讯精密", "ex": "sz", "sector": "消费电子", "base": 38.90, "profile": "vcp_tight", "ocf": 185.0, "deduct_yoy": 26.3, "turnover": 2.1},
    {"code": "600887", "name": "伊利股份", "ex": "sh", "sector": "食品饮料", "base": 27.80, "profile": "v2_slowbull", "ocf": 142.0, "deduct_yoy": 12.1, "turnover": 1.8},
    {"code": "000651", "name": "格力电器", "ex": "sz", "sector": "家用电器", "base": 43.20, "profile": "vcp_tight", "ocf": 245.0, "deduct_yoy": 16.5, "turnover": 1.9},
    {"code": "002371", "name": "北方华创", "ex": "sz", "sector": "半导体", "base": 36.20, "profile": "rps_leader", "ocf": 48.0, "deduct_yoy": 52.0, "turnover": 3.6},
    {"code": "600276", "name": "恒瑞医药", "ex": "sh", "sector": "医药生物", "base": 44.50, "profile": "v1_pullback", "ocf": 66.0, "deduct_yoy": 29.4, "turnover": 2.2},
    {"code": "000977", "name": "浪潮信息", "ex": "sz", "sector": "算力硬件", "base": 41.80, "profile": "rps_leader", "ocf": 32.0, "deduct_yoy": 38.7, "turnover": 4.9},
    {"code": "601088", "name": "中国神华", "ex": "sh", "sector": "煤炭", "base": 39.40, "profile": "v2_slowbull", "ocf": 710.0, "deduct_yoy": 10.5, "turnover": 1.1},
    {"code": "600690", "name": "海尔智家", "ex": "sh", "sector": "家用电器", "base": 28.90, "profile": "vcp_tight", "ocf": 165.0, "deduct_yoy": 19.2, "turnover": 1.7},
    {"code": "600900", "name": "长江电力", "ex": "sh", "sector": "公用事业", "base": 29.50, "profile": "v2_slowbull", "ocf": 520.0, "deduct_yoy": 15.0, "turnover": 1.0},
    {"code": "002594", "name": "比亚迪", "ex": "sz", "sector": "新能源汽车", "base": 24.80, "profile": "v1_pullback", "ocf": 850.0, "deduct_yoy": 31.4, "turnover": 2.7},
    {"code": "600438", "name": "通威股份", "ex": "sh", "sector": "光伏设备", "base": 21.30, "profile": "weak_downtrend", "ocf": -12.0, "deduct_yoy": -35.0, "turnover": 3.5},
]
_DEMO_MAP = {s["code"]: s for s in DEMO_STOCKS}


def _http_get(url: str, timeout: float = 8.0, encoding: str = "utf-8", referer: str = "https://gu.qq.com/") -> str:
    return smart_get(
        url,
        headers={"Referer": referer},
        timeout=timeout,
        encoding=encoding,
        route_group="domestic",
    )


def get_code_exchange(code: str) -> str:
    c = str(code).zfill(6)
    if c.startswith(("6", "9")):
        return "sh"
    if c.startswith(("8", "4")):
        return "bj"
    return "sz"


def _is_mainboard_ashare(code: str) -> bool:
    """仅保留纯沪深主板 A 股代码，排除 B 股（200/201/900）及非主板代码"""
    c = str(code).zfill(6)
    return c.startswith(("000", "001", "002", "003", "600", "601", "603", "605"))


def _find_v2_dirs() -> list[str]:
    candidates = []
    p1 = os.path.dirname(BASE_DIR)
    p2 = os.path.dirname(p1)
    for parent in (p1, p2):
        for sub in ("astock-monitor-v2", "astock-monitor-v2-main", os.path.join("astock-monitor-v2-main", "astock-monitor-v2-main")):
            d = os.path.join(parent, sub)
            if os.path.isdir(d):
                candidates.append(d)
    return candidates


def resolve_data_dir() -> tuple[str, bool]:
    """返回 (日线CSV目录, 是否存在真实本地日线数据)"""
    os.makedirs(LOCAL_DATA_DIR, exist_ok=True)
    if glob.glob(os.path.join(LOCAL_DATA_DIR, "*.csv")):
        return LOCAL_DATA_DIR, True

    cfg_dir = (get_settings().get("data", {}).get("v2_data_dir") or "").strip()
    if cfg_dir and os.path.isdir(cfg_dir) and glob.glob(os.path.join(cfg_dir, "*.csv")):
        return cfg_dir, True

    for v2_root in _find_v2_dirs():
        d = os.path.join(v2_root, "data")
        if os.path.isdir(d) and glob.glob(os.path.join(d, "*.csv")):
            return d, True

    return LOCAL_DATA_DIR, False


def is_demo_mode() -> bool:
    _, has_real = resolve_data_dir()
    return not has_real


def _trading_days(n: int = 120) -> list[str]:
    days = []
    d = dt.date.today()
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.strftime("%Y-%m-%d"))
        d -= dt.timedelta(days=1)
    days.reverse()
    return days


def _generate_demo_klines(code: str, n: int = 120) -> list[dict]:
    meta = _DEMO_MAP.get(code)
    if not meta:
        meta = {"code": code, "name": f"标的{code}", "ex": get_code_exchange(code), "sector": "主板", "base": 15.0, "profile": "v1_pullback", "ocf": 10.0, "deduct_yoy": 15.0, "turnover": 2.2}
    rng = random.Random(int(code) + 2026)
    dates = _trading_days(n)
    profile = meta["profile"]
    target_end = meta["base"]
    bars = []

    # Build deterministic realistic price curve ending near target_end
    price = target_end * 0.78 if profile != "weak_downtrend" else target_end * 1.25
    for i, d_str in enumerate(dates):
        pct = 0.0
        vol_mult = 1.0
        if profile == "v1_pullback":
            if i < n - 18:
                pct = rng.uniform(-0.015, 0.020)
            elif i < n - 5:
                pct = rng.uniform(0.004, 0.026)
                vol_mult = rng.uniform(1.1, 1.55)
            elif i < n - 1:
                pct = rng.uniform(-0.016, -0.002)
                vol_mult = rng.uniform(0.58, 0.82)
            else:
                pct = rng.uniform(0.005, 0.018)
                vol_mult = rng.uniform(0.75, 0.95)
        elif profile == "v2_slowbull":
            if i < n - 6:
                pct = rng.uniform(-0.010, 0.013)
                vol_mult = rng.uniform(0.85, 1.15)
            elif i < n - 1:
                pct = rng.uniform(-0.008, 0.002)
                vol_mult = rng.uniform(0.70, 0.92)
            else:
                pct = rng.uniform(0.008, 0.022)
                vol_mult = rng.uniform(1.05, 1.35)
        elif profile == "vcp_tight":
            if i < n - 35:
                pct = rng.uniform(-0.016, 0.024)
            elif i < n - 20:
                pct = rng.uniform(-0.022, 0.020)
                vol_mult = rng.uniform(0.95, 1.25)
            elif i < n - 10:
                pct = rng.uniform(-0.012, 0.013)
                vol_mult = rng.uniform(0.72, 0.92)
            elif i < n - 1:
                pct = rng.uniform(-0.006, 0.007)
                vol_mult = rng.uniform(0.48, 0.70)
            else:
                pct = rng.uniform(0.006, 0.016)
                vol_mult = rng.uniform(0.60, 0.78)
        elif profile == "rps_leader":
            if i < n - 8:
                pct = rng.uniform(-0.012, 0.028)
                vol_mult = rng.uniform(1.0, 1.45)
            elif i < n - 1:
                pct = rng.uniform(-0.018, -0.003)
                vol_mult = rng.uniform(0.60, 0.85)
            else:
                pct = rng.uniform(0.004, 0.017)
                vol_mult = rng.uniform(0.72, 0.90)
        else:
            pct = rng.uniform(-0.024, 0.014)
            vol_mult = rng.uniform(0.8, 1.3)

        open_p = price * (1 + rng.uniform(-0.006, 0.006))
        close_p = max(2.0, price * (1 + pct))
        hi = max(open_p, close_p) * (1 + rng.uniform(0.002, 0.012))
        lo = min(open_p, close_p) * (1 - rng.uniform(0.002, 0.012))
        base_amt = 2.6e8 * (1 + rng.uniform(-0.25, 0.35)) * vol_mult
        vol = int(base_amt / max(close_p, 1.0))
        bars.append(
            {
                "date": d_str,
                "open": round(open_p, 2),
                "high": round(hi, 2),
                "low": round(lo, 2),
                "close": round(close_p, 2),
                "volume": vol,
                "amount": round(base_amt, 2),
                "turnover": round(meta["turnover"] * vol_mult, 2),
            }
        )
        price = close_p

    # Rescale cleanly so latest close matches meta["base"]
    scale = target_end / bars[-1]["close"]
    for b in bars:
        b["open"] = round(b["open"] * scale, 2)
        b["high"] = round(b["high"] * scale, 2)
        b["low"] = round(b["low"] * scale, 2)
        b["close"] = round(b["close"] * scale, 2)
        b["high"] = max(b["high"], b["open"], b["close"])
        b["low"] = min(b["low"], b["open"], b["close"])
    return bars


def _generate_demo_index(n: int = 120) -> list[dict]:
    rng = random.Random(300001)
    dates = _trading_days(n)
    price = 3240.0
    bars = []
    for i, d_str in enumerate(dates):
        pct = rng.uniform(-0.007, 0.009) if i < n - 10 else rng.uniform(-0.005, 0.007)
        o = price * (1 + rng.uniform(-0.002, 0.002))
        c = price * (1 + pct)
        h = max(o, c) * (1 + rng.uniform(0.001, 0.005))
        l = min(o, c) * (1 - rng.uniform(0.001, 0.005))
        bars.append(
            {
                "date": d_str,
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": int(rng.uniform(3.2e8, 4.8e8)),
                "amount": round(rng.uniform(3.8e11, 5.6e11), 2),
            }
        )
        price = c
    return bars


def _read_csv_bars(path: str) -> list[dict]:
    bars = []
    if not os.path.exists(path):
        return bars
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        reader = csv.DictReader(f)
        for r in reader:
            try:
                d_str = str(r.get("date") or r.get("日期") or "").strip()[:10]
                o = float(r.get("open") or r.get("开盘") or 0)
                h = float(r.get("high") or r.get("最高") or 0)
                l = float(r.get("low") or r.get("最低") or 0)
                c = float(r.get("close") or r.get("收盘") or 0)
                v = float(r.get("volume") or r.get("成交量") or 0)
                a = float(r.get("amount") or r.get("成交额") or 0)
                if a <= 0 and v > 0 and c > 0:
                    a = v * c * 100.0 if v < 1e7 else v * c
                t = float(r.get("turnover") or r.get("换手率") or 0)
                if d_str and c > 0 and v > 0:
                    bars.append(
                        {
                            "date": d_str,
                            "open": round(o, 2),
                            "high": round(h, 2),
                            "low": round(l, 2),
                            "close": round(c, 2),
                            "volume": int(v),
                            "amount": round(a, 2),
                            "turnover": round(t, 2),
                        }
                    )
            except Exception:
                continue
    bars.sort(key=lambda x: x["date"])
    return bars


_MEM_CACHE: dict[str, tuple[float, object]] = {}


def _cache_get(key: str, ttl: float = 300.0):
    item = _MEM_CACHE.get(key)
    if not item:
        return None
    ts, val = item
    if time.time() - ts <= ttl:
        return val
    return None


def _cache_set(key: str, val: object):
    _MEM_CACHE[key] = (time.time(), val)
    return val


def fetch_tencent_index_bars(count: int = 140) -> list[dict]:
    cached = _cache_get("idx_sh000001", ttl=300.0)
    if cached is not None:
        return cached
    url = f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param=sh000001,day,,,{count},qfq"
    for attempt in range(2):
        try:
            txt = _http_get(url, timeout=5.0)
            obj = json.loads(txt)
            node = obj.get("data", {}).get("sh000001", {})
            raw = node.get("day") or node.get("qfqday") or []
            bars = []
            for x in raw:
                if len(x) >= 6:
                    amt_wan = _parse_optional_float(x[8]) if len(x) > 8 else None
                    turn = _parse_optional_float(x[7]) if len(x) > 7 else None
                    bars.append(
                        {
                            "date": str(x[0])[:10],
                            "open": round(float(x[1]), 2),
                            "close": round(float(x[2]), 2),
                            "high": round(float(x[3]), 2),
                            "low": round(float(x[4]), 2),
                            "volume": int(float(x[5]) * 100),
                            "amount": round(amt_wan * 10000.0, 2) if amt_wan else 0.0,
                            "turnover": round(turn, 2) if turn else 0.0,
                        }
                    )
            if len(bars) >= 60:
                return _cache_set("idx_sh000001", bars)
        except Exception:
            if attempt == 0:
                time.sleep(0.35)
    # 二级兜底：新浪财经上证指数日线
    try:
        sina_url = f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol=sh000001&scale=240&ma=no&datalen={count}"
        txt = _http_get(sina_url, timeout=6.0, referer="https://finance.sina.com.cn/")
        arr = json.loads(txt)
        if isinstance(arr, list) and len(arr) >= 60:
            bars = [
                {
                    "date": str(x.get("day", ""))[:10],
                    "open": round(float(x["open"]), 2),
                    "close": round(float(x["close"]), 2),
                    "high": round(float(x["high"]), 2),
                    "low": round(float(x["low"]), 2),
                    "volume": int(float(x.get("volume") or 0)),
                    "amount": 0.0,
                    "turnover": 0.0,
                }
                for x in arr
                if x.get("day")
            ]
            if len(bars) >= 60:
                return _cache_set("idx_sh000001", bars)
    except Exception:
        pass
    return []


def load_index_bars() -> tuple[list[dict], bool]:
    """加载上证指数日线；优先本地CSV -> 在线腾讯 -> 离线演示（自动校验点位 > 500 防止误存个股）"""
    for p in (
        INDEX_CSV,
        os.path.join(os.path.dirname(BASE_DIR), "astock-monitor-v2", "sh000001.csv"),
    ):
        if os.path.exists(p):
            bars = _read_csv_bars(p)
            if len(bars) >= 60 and bars[-1]["close"] > 500:
                return bars, False
    live = fetch_tencent_index_bars(140)
    if live and live[-1]["close"] > 500:
        try:
            _save_bars_csv(INDEX_CSV, live)
        except Exception:
            pass
        return live, False
    return _generate_demo_index(120), True


def load_universe_map() -> dict[str, dict]:
    """返回 {code: {code, name, ex, sector}}（自动剔除 B 股与 ST/退市股）"""
    out = {}
    for p in (
        UNIVERSE_CSV,
        os.path.join(os.path.dirname(BASE_DIR), "astock-monitor-v2", "universe.csv"),
    ):
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                for r in csv.DictReader(f):
                    code = str(r.get("code", "")).zfill(6)
                    name = str(r.get("name", code) or code).strip()
                    if not code or not _is_mainboard_ashare(code):
                        continue
                    if "ST" in name or "退" in name:
                        continue
                    out[code] = {
                        "code": code,
                        "name": name,
                        "ex": r.get("ex", get_code_exchange(code)),
                        "sector": r.get("sector", _DEMO_MAP.get(code, {}).get("sector", "沪深主板")),
                    }
            if out:
                return out
    for s in DEMO_STOCKS:
        out[s["code"]] = {"code": s["code"], "name": s["name"], "ex": s["ex"], "sector": s["sector"]}
    return out


def _parse_optional_float(val) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if s == "" or s.lower() in ("none", "nan", "null", "--", "-"):
        return None
    try:
        v = float(s)
        return None if math.isnan(v) or math.isinf(v) else v
    except Exception:
        return None


def load_fundamentals_map() -> dict[str, dict]:
    """读取季度基本面缓存 {code: {ocf, deduct_yoy, pe, sector}}。
    绝不向真实模式混入演示股假数据，缺失字段保留为 None（绝不伪造 0.0）。
    """
    out = {}
    if os.path.exists(FUNDAMENTALS_CSV):
        with open(FUNDAMENTALS_CSV, "r", encoding="utf-8", errors="ignore") as f:
            for r in csv.DictReader(f):
                code = str(r.get("code", "")).zfill(6)
                if code:
                    out[code] = {
                        "ocf": _parse_optional_float(r.get("ocf")),
                        "deduct_yoy": _parse_optional_float(r.get("deduct_yoy")),
                        "pe": _parse_optional_float(r.get("pe")),
                        "sector": (r.get("sector") or "").strip() or "沪深主板",
                    }
        return out
    if is_demo_mode():
        for s in DEMO_STOCKS:
            out[s["code"]] = {
                "ocf": s["ocf"],
                "deduct_yoy": s["deduct_yoy"],
                "pe": 18.5,
                "sector": s["sector"],
            }
    return out


_FLOAT_LOCK = threading.Lock()


def load_float_shares_map() -> dict[str, float]:
    """读取本地缓存的真实流通股本（股）{code: float_shares}"""
    out = {}
    if not os.path.exists(FLOAT_SHARES_CSV):
        return out
    try:
        with open(FLOAT_SHARES_CSV, "r", encoding="utf-8", errors="ignore") as f:
            for r in csv.DictReader(f):
                code = str(r.get("code", "")).zfill(6)
                fs = _parse_optional_float(r.get("float_shares"))
                if code and fs and fs > 0:
                    out[code] = fs
    except Exception:
        pass
    return out


def _save_float_shares_updates(updates: dict[str, float]) -> None:
    if not updates:
        return
    with _FLOAT_LOCK:
        cur = load_float_shares_map()
        changed = False
        for c, fs in updates.items():
            if fs and fs > 0 and abs(cur.get(c, 0.0) - fs) > 1.0:
                cur[c] = round(fs, 2)
                changed = True
        if not changed and os.path.exists(FLOAT_SHARES_CSV):
            return
        os.makedirs(STORAGE_DIR, exist_ok=True)
        with open(FLOAT_SHARES_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["code", "float_shares"])
            w.writeheader()
            for c in sorted(cur.keys()):
                w.writerow({"code": c, "float_shares": cur[c]})


def fetch_batch_real_turnovers(codes: list[str], progress_cb=None) -> dict[str, dict]:
    """通过腾讯实时快照批量获取真实换手率与真实流通股本（每批60只，4线程，5分钟缓存）。
    绝不估算，抓不到则 turnover 为 None。
    """
    clean_codes = list(dict.fromkeys(str(c).zfill(6) for c in codes if c))
    if not clean_codes:
        return {}
    out: dict[str, dict] = {}
    missing: list[str] = []
    for c in clean_codes:
        cached = _cache_get(f"qt_turn_{c}", ttl=300.0)
        if cached is not None:
            out[c] = cached
        else:
            missing.append(c)

    if not missing:
        return out

    chunks = [missing[i : i + 60] for i in range(0, len(missing), 60)]
    float_updates: dict[str, float] = {}

    def _fetch_chunk(chunk: list[str]) -> dict[str, dict]:
        syms = [f"{get_code_exchange(c)}{c}" for c in chunk]
        url = "https://qt.gtimg.cn/q=" + ",".join(syms)
        res = {}
        try:
            txt = _http_get(url, timeout=5.0, encoding="gbk")
            for line in txt.strip().splitlines():
                if '="' not in line:
                    continue
                body = line.split('="', 1)[1].rstrip('";')
                parts = body.split("~")
                if len(parts) < 46:
                    continue
                code = str(parts[2]).zfill(6)
                price = _parse_optional_float(parts[3]) or 0.0
                chg_pct = _parse_optional_float(parts[32]) or 0.0
                turn_val = _parse_optional_float(parts[38])
                turnover = round(turn_val, 2) if (turn_val is not None and turn_val > 0) else None
                fcap_yi = _parse_optional_float(parts[44])
                float_shares = round((fcap_yi * 1e8) / price, 2) if (fcap_yi and fcap_yi > 0 and price > 0) else None
                res[code] = {
                    "turnover": turnover,
                    "float_shares": float_shares,
                    "price": round(price, 2),
                    "chg_pct": round(chg_pct, 2),
                }
        except Exception:
            pass
        return res

    done_chunks = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_fetch_chunk, ch) for ch in chunks]
        for fut in as_completed(futs):
            chunk_res = fut.result()
            for code, item in chunk_res.items():
                out[code] = item
                _cache_set(f"qt_turn_{code}", item)
                if item.get("float_shares"):
                    float_updates[code] = item["float_shares"]
            done_chunks += 1
            if progress_cb:
                progress_cb(done_chunks, len(chunks), len(out))

    if float_updates:
        try:
            _save_float_shares_updates(float_updates)
        except Exception:
            pass
    return out



def load_stock_bars(code: str, limit: int = 160) -> tuple[list[dict], bool]:
    """加载单只股票日线，优先本地 CSV，其次尝试腾讯在线，最后回退演示数据"""
    c = str(code).zfill(6)
    data_dir, has_real = resolve_data_dir()
    if has_real:
        p = os.path.join(data_dir, f"{c}.csv")
        if os.path.exists(p):
            bars = _read_csv_bars(p)
            if bars:
                return bars[-limit:], False

    # 尝试直连腾讯日线接口（单只查询非常快）
    live_bars = fetch_tencent_daily_bars(c, count=limit)
    if live_bars:
        return live_bars[-limit:], False

    return _generate_demo_klines(c, min(limit, 120)), True


def _fetch_sina_daily_bars(code: str, count: int = 120) -> list[dict]:
    """二级日线兜底源：新浪财经免费日线接口（当腾讯接口偶发限流时自动顶上）"""
    c = str(code).zfill(6)
    sym = f"{get_code_exchange(c)}{c}"
    url = f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen={count}"
    try:
        txt = _http_get(url, timeout=6.0, referer="https://finance.sina.com.cn/")
        arr = json.loads(txt)
        if not isinstance(arr, list):
            return []
        bars = []
        for x in arr:
            d_str = str(x.get("day") or "")[:10]
            if not d_str:
                continue
            o = float(x["open"])
            cl = float(x["close"])
            hi = float(x["high"])
            lo = float(x["low"])
            vol = int(float(x.get("volume") or 0))
            bars.append(
                {
                    "date": d_str,
                    "open": round(o, 2),
                    "close": round(cl, 2),
                    "high": round(hi, 2),
                    "low": round(lo, 2),
                    "volume": vol,
                    "amount": round(vol * cl, 2),
                    "turnover": 0.0,
                }
            )
        return bars
    except Exception:
        return []


def fetch_tencent_daily_bars(code: str, count: int = 120, allow_sina_fallback: bool = True) -> list[dict]:
    """直连腾讯新版 newfqkline 免费前复权日线接口（含真实换手率与成交额），自动重试并支持新浪兜底"""
    c = str(code).zfill(6)
    cache_key = f"day_{c}_{count}"
    cached = _cache_get(cache_key, ttl=300.0)
    if cached is not None:
        return cached
    sym = f"{get_code_exchange(c)}{c}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param={sym},day,,,{count},qfq"
    for attempt in range(2):
        try:
            txt = _http_get(url, timeout=5.5 if attempt == 0 else 7.5)
            obj = json.loads(txt)
            node = obj.get("data", {}).get(sym, {})
            raw_bars = node.get("qfqday") or node.get("day") or []
            bars = []
            for item in raw_bars:
                if len(item) >= 6:
                    o, cl, hi, lo, vol = float(item[1]), float(item[2]), float(item[3]), float(item[4]), float(item[5])
                    turn = _parse_optional_float(item[7]) if len(item) > 7 else None
                    amt_wan = _parse_optional_float(item[8]) if len(item) > 8 else None
                    bars.append(
                        {
                            "date": str(item[0])[:10],
                            "open": round(o, 2),
                            "close": round(cl, 2),
                            "high": round(hi, 2),
                            "low": round(lo, 2),
                            "volume": int(vol * 100),
                            "amount": round(amt_wan * 10000.0, 2) if (amt_wan and amt_wan > 0) else round(vol * 100 * cl, 2),
                            "turnover": round(turn, 2) if (turn and turn > 0) else 0.0,
                        }
                    )
            if bars:
                return _cache_set(cache_key, bars)
        except Exception:
            if attempt == 0:
                time.sleep(0.3 + random.uniform(0.05, 0.2))
    if allow_sina_fallback:
        sina_bars = _fetch_sina_daily_bars(c, count=count)
        if sina_bars:
            return _cache_set(cache_key, sina_bars)
    return []


def fetch_realtime_quotes(codes: list[str]) -> dict[str, dict]:
    """批量拉取腾讯实时行情快照（一次 HTTP 查 40~60 只股票，毫秒级、极稳定）"""
    if not codes:
        return {}
    clean_codes = [str(c).zfill(6) for c in dict.fromkeys(codes)]
    out = {}
    float_updates: dict[str, float] = {}
    for i in range(0, len(clean_codes), 60):
        chunk = clean_codes[i : i + 60]
        syms = [f"{get_code_exchange(c)}{c}" for c in chunk]
        url = "https://qt.gtimg.cn/q=" + ",".join(syms)
        try:
            txt = _http_get(url, timeout=4.5, encoding="gbk")
            for line in txt.strip().splitlines():
                if '="' not in line:
                    continue
                body = line.split('="', 1)[1].rstrip('";')
                parts = body.split("~")
                if len(parts) < 46:
                    continue
                code = str(parts[2]).zfill(6)
                price = _parse_optional_float(parts[3]) or 0.0
                prev_close = _parse_optional_float(parts[4]) or 0.0
                open_p = _parse_optional_float(parts[5]) or 0.0
                vol_hand = _parse_optional_float(parts[6]) or 0.0
                out_vol = _parse_optional_float(parts[7]) or 0.0  # 外盘（主动买入）
                in_vol = _parse_optional_float(parts[8]) or 0.0   # 内盘（主动卖出）
                high_p = _parse_optional_float(parts[33]) or price
                low_p = _parse_optional_float(parts[34]) or price
                amt_wan = _parse_optional_float(parts[37]) or 0.0
                turn_val = _parse_optional_float(parts[38])
                turnover = round(turn_val, 2) if (turn_val is not None and turn_val > 0) else None
                vr_val = _parse_optional_float(parts[49]) if len(parts) > 49 else None
                v_ratio = round(vr_val, 2) if (vr_val is not None and vr_val > 0) else None
                fcap_yi = _parse_optional_float(parts[44])
                float_shares = round((fcap_yi * 1e8) / price, 2) if (fcap_yi and fcap_yi > 0 and price > 0) else None
                if float_shares:
                    float_updates[code] = float_shares
                chg_pct = _parse_optional_float(parts[32]) or 0.0
                vwap = round((amt_wan * 10000.0) / (vol_hand * 100.0), 2) if vol_hand > 0 and amt_wan > 0 else price
                out[code] = {
                    "code": code,
                    "name": parts[1],
                    "price": round(price, 2),
                    "prev_close": round(prev_close, 2),
                    "open": round(open_p, 2),
                    "high": round(high_p, 2),
                    "low": round(low_p, 2),
                    "chg_pct": round(chg_pct, 2),
                    "volume": int(vol_hand * 100),
                    "amount": round(amt_wan * 10000.0, 2),
                    "turnover": turnover,
                    "v_ratio": v_ratio,
                    "float_shares": float_shares,
                    "outer_vol": int(out_vol),
                    "inner_vol": int(in_vol),
                    "vwap": vwap,
                    "is_live": True,
                    "time": parts[30] if len(parts) > 30 else "",
                }
                _cache_set(
                    f"qt_turn_{code}",
                    {
                        "turnover": turnover,
                        "v_ratio": v_ratio,
                        "float_shares": float_shares,
                        "price": round(price, 2),
                        "chg_pct": round(chg_pct, 2),
                    },
                )
        except Exception:
            pass

    if float_updates:
        try:
            _save_float_shares_updates(float_updates)
        except Exception:
            pass

    # Fallback for any missing code (offline or non-trading demo)
    u_map = load_universe_map()
    for c in clean_codes:
        if c not in out:
            bars, is_demo = load_stock_bars(c, limit=5)
            last = bars[-1] if bars else {"close": 10.0, "open": 10.0, "high": 10.2, "low": 9.8, "volume": 100000, "amount": 1e6, "turnover": 0.0}
            prev = bars[-2] if len(bars) >= 2 else last
            chg = (last["close"] / prev["close"] - 1) * 100 if prev["close"] > 0 else 0
            bar_turn = last.get("turnover")
            real_turn = round(float(bar_turn), 2) if (bar_turn is not None and float(bar_turn) > 0) else None
            out[c] = {
                "code": c,
                "name": u_map.get(c, {}).get("name", c),
                "price": last["close"],
                "prev_close": prev["close"],
                "open": last["open"],
                "high": last["high"],
                "low": last["low"],
                "chg_pct": round(chg, 2),
                "volume": last["volume"],
                "amount": last["amount"],
                "turnover": real_turn,
                "float_shares": None,
                "outer_vol": int(last["volume"] * 0.54),
                "inner_vol": int(last["volume"] * 0.46),
                "vwap": round((last["open"] + last["close"] + last["low"] + last["high"]) / 4.0, 2),
                "is_live": False,
                "is_demo": is_demo,
                "time": last.get("date", ""),
            }
    return out


def fetch_intraday_series(code: str) -> dict:
    """获取当日分时数据（时间、现价、累计均价黄线 VWAP、分钟量），支持离线演示"""
    c = str(code).zfill(6)
    sym = f"{get_code_exchange(c)}{c}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={sym}"
    try:
        txt = _http_get(url, timeout=4.0)
        obj = json.loads(txt)
        node = obj.get("data", {}).get(sym, {})
        raw_lines = node.get("data", {}).get("data", [])
        qt = node.get("qt", {}).get(sym, [])
        prev_close = float(qt[4]) if len(qt) > 4 and qt[4] else 0.0
        points = []
        cum_vol = 0.0
        cum_amt = 0.0
        prev_cum_vol = 0.0
        for row in raw_lines:
            parts = row.split(" ")
            if len(parts) < 3:
                continue
            t_raw = parts[0]
            t_str = f"{t_raw[:2]}:{t_raw[2:4]}" if len(t_raw) >= 4 else t_raw
            p = float(parts[1])
            tot_v = float(parts[2])
            bar_v = max(0.0, tot_v - prev_cum_vol)
            prev_cum_vol = tot_v
            cum_vol += bar_v
            cum_amt += bar_v * p
            vwap = round(cum_amt / cum_vol, 2) if cum_vol > 0 else round(p, 2)
            points.append({"time": t_str, "price": round(p, 2), "vwap": vwap, "volume": int(bar_v * 100)})
        if points:
            if prev_close <= 0:
                prev_close = points[0]["price"]
            return {"code": c, "prev_close": round(prev_close, 2), "points": points, "is_live": True}
    except Exception:
        pass

    # Demo intraday curve showing realistic morning dip -> 20min base -> volume lift above yellow VWAP line
    bars, _ = load_stock_bars(c, limit=5)
    prev_close = bars[-2]["close"] if len(bars) >= 2 else (bars[-1]["close"] if bars else 15.0)
    rng = random.Random(int(c) + 99)
    times = []
    cur = dt.datetime(2026, 1, 1, 9, 30)
    for _ in range(121):
        times.append(cur.strftime("%H:%M"))
        cur += dt.timedelta(minutes=1)
    cur = dt.datetime(2026, 1, 1, 13, 0)
    for _ in range(121):
        times.append(cur.strftime("%H:%M"))
        cur += dt.timedelta(minutes=1)

    p = prev_close * (1 + rng.uniform(-0.004, 0.004))
    points = []
    cum_v = 0.0
    cum_a = 0.0
    for idx, t_str in enumerate(times):
        if idx < 35:
            drift = -0.00055
            v = rng.uniform(450, 950)
        elif idx < 68:
            # 30 分钟不破前低缩量企稳
            drift = 0.00005
            v = rng.uniform(220, 460)
        elif idx < 95:
            # 主动买盘温和放量站上分时黄线
            drift = 0.00075
            v = rng.uniform(680, 1300)
        else:
            drift = 0.00012
            v = rng.uniform(350, 720)
        p = max(prev_close * 0.91, p * (1 + drift + rng.uniform(-0.0014, 0.0014)))
        cum_v += v
        cum_a += v * p
        points.append(
            {
                "time": t_str,
                "price": round(p, 2),
                "vwap": round(cum_a / cum_v, 2),
                "volume": int(v * 100),
            }
        )
    return {"code": c, "prev_close": round(prev_close, 2), "points": points, "is_live": False}


def fetch_five_day_series(code: str) -> dict:
    """获取近 5 日分时走势（时间、日期、现价、均价、分钟量、每日分割索引），直连腾讯免费接口"""
    c = str(code).zfill(6)
    sym = f"{get_code_exchange(c)}{c}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={sym}"
    try:
        txt = _http_get(url, timeout=5.0)
        obj = json.loads(txt)
        raw_days = obj.get("data", {}).get(sym, {}).get("data", [])
        if raw_days:
            # Tencent returns newest day first; reverse to chronological oldest -> newest
            ordered = list(reversed(raw_days))
            points = []
            day_breaks = []  # [{"index": int, "date": "MM-DD"}]
            base_prev_close = 0.0
            for d_idx, d_node in enumerate(ordered):
                d_raw = str(d_node.get("date") or "")
                d_label = f"{d_raw[4:6]}-{d_raw[6:8]}" if len(d_raw) == 8 else d_raw
                prec = _parse_optional_float(d_node.get("prec")) or 0.0
                if d_idx == 0 and prec > 0:
                    base_prev_close = prec
                rows = d_node.get("data") or []
                if not rows:
                    continue
                day_breaks.append({"index": len(points), "date": d_label})
                cum_v = 0.0
                cum_a = 0.0
                prev_tot_v = 0.0
                # Sample every 2nd minute if 5-day is huge? Keep all ~1200 pts or 1-min clean (Canvas handles 1300 pts effortlessly!)
                for row in rows:
                    parts = row.split(" ")
                    if len(parts) < 3:
                        continue
                    t_raw = parts[0]
                    t_str = f"{t_raw[:2]}:{t_raw[2:4]}" if len(t_raw) >= 4 else t_raw
                    p = float(parts[1])
                    tot_v = float(parts[2])
                    bar_v = max(0.0, tot_v - prev_tot_v)
                    prev_tot_v = tot_v
                    cum_v += bar_v
                    cum_a += bar_v * p
                    vwap = round(cum_a / cum_v, 2) if cum_v > 0 else round(p, 2)
                    points.append(
                        {
                            "date": d_label,
                            "time": f"{d_label} {t_str}",
                            "hhmm": t_str,
                            "price": round(p, 2),
                            "vwap": vwap,
                            "volume": int(bar_v * 100),
                        }
                    )
            if points:
                if base_prev_close <= 0:
                    base_prev_close = points[0]["price"]
                return {
                    "code": c,
                    "prev_close": round(base_prev_close, 2),
                    "points": points,
                    "day_breaks": day_breaks,
                    "is_live": True,
                }
    except Exception:
        pass

    # Offline fallback: synthesize 5-day series from last 5 daily bars
    bars, _ = load_stock_bars(c, limit=10)
    tail = bars[-5:] if len(bars) >= 5 else bars
    points = []
    day_breaks = []
    base_prev = bars[-6]["close"] if len(bars) >= 6 else (tail[0]["open"] if tail else 15.0)
    rng = random.Random(int(c) + 505)
    for b in tail:
        d_label = b["date"][5:]
        day_breaks.append({"index": len(points), "date": d_label})
        p = b["open"]
        cum_v = 0.0
        cum_a = 0.0
        for step in range(48):
            frac = step / 47.0
            target = b["open"] * (1 - frac) + b["close"] * frac
            p = max(b["low"], min(b["high"], target + rng.uniform(-0.004, 0.004) * b["close"]))
            v = max(10.0, b["volume"] / 4800.0 * rng.uniform(0.5, 1.5))
            cum_v += v
            cum_a += v * p
            hh = 9 + ((30 + step * 5) // 60)
            mm = (30 + step * 5) % 60
            t_str = f"{hh:02d}:{mm:02d}"
            points.append({"date": d_label, "time": f"{d_label} {t_str}", "hhmm": t_str, "price": round(p, 2), "vwap": round(cum_a / cum_v, 2), "volume": int(v * 100)})
    return {"code": c, "prev_close": round(base_prev, 2), "points": points, "day_breaks": day_breaks, "is_live": False}


def _aggregate_period_bars(daily_bars: list[dict], period: str) -> list[dict]:
    """将日线聚合为周K或月K（离线回退用）"""
    if not daily_bars or period not in ("week", "month"):
        return daily_bars
    buckets: dict[str, list[dict]] = {}
    order: list[str] = []
    for b in daily_bars:
        try:
            d = dt.date.fromisoformat(b["date"])
            if period == "week":
                iso = d.isocalendar()
                key = f"{iso[0]}-W{iso[1]:02d}"
            else:
                key = b["date"][:7]
        except Exception:
            key = b["date"][:7]
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(b)
    out = []
    for k in order:
        grp = buckets[k]
        out.append(
            {
                "date": grp[-1]["date"],
                "open": grp[0]["open"],
                "high": max(x["high"] for x in grp),
                "low": min(x["low"] for x in grp),
                "close": grp[-1]["close"],
                "volume": sum(x["volume"] for x in grp),
                "amount": round(sum(x["amount"] for x in grp), 2),
                "turnover": round(sum(float(x.get("turnover") or 0) for x in grp), 2),
            }
        )
    return out


def fetch_tencent_period_bars(code: str, period: str = "week", count: int = 120) -> list[dict]:
    """直连腾讯 newfqkline 免费前复权周K / 月K 接口"""
    if period not in ("week", "month"):
        return fetch_tencent_daily_bars(code, count=count)
    c = str(code).zfill(6)
    cache_key = f"kline_{period}_{c}_{count}"
    cached = _cache_get(cache_key, ttl=300.0)
    if cached is not None:
        return cached
    sym = f"{get_code_exchange(c)}{c}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param={sym},{period},,,{count},qfq"
    try:
        txt = _http_get(url, timeout=5.0)
        obj = json.loads(txt)
        node = obj.get("data", {}).get(sym, {})
        raw_bars = node.get(f"qfq{period}") or node.get(period) or []
        bars = []
        for item in raw_bars:
            if len(item) >= 6:
                o, cl, hi, lo, vol = float(item[1]), float(item[2]), float(item[3]), float(item[4]), float(item[5])
                turn = _parse_optional_float(item[7]) if len(item) > 7 else None
                amt_wan = _parse_optional_float(item[8]) if len(item) > 8 else None
                bars.append(
                    {
                        "date": str(item[0])[:10],
                        "open": round(o, 2),
                        "close": round(cl, 2),
                        "high": round(hi, 2),
                        "low": round(lo, 2),
                        "volume": int(vol * 100),
                        "amount": round(amt_wan * 10000.0, 2) if amt_wan else round(vol * 100 * cl, 2),
                        "turnover": round(turn, 2) if turn else 0.0,
                    }
                )
        if bars:
            return _cache_set(cache_key, bars)
    except Exception:
        pass
    return []


def load_stock_period_bars(code: str, period: str = "day", limit: int = 160) -> tuple[list[dict], bool]:
    """加载日K / 周K / 月K；周K与月K优先实时拉取腾讯前复权数据，离线回退本地日线聚合"""
    if period in ("week", "month"):
        live = fetch_tencent_period_bars(code, period=period, count=min(limit, 140))
        if live:
            return live[-limit:], False
        daily, is_demo = load_stock_bars(code, limit=360)
        return _aggregate_period_bars(daily, period)[-limit:], is_demo
    return load_stock_bars(code, limit=limit)


def fetch_orderbook_and_ticks(code: str) -> dict:
    """获取个股免费实时五档盘口（卖5~卖1 / 买1~买5）、头部行情快照与最新逐笔成交明细（腾讯免费 Level-1）"""
    c = str(code).zfill(6)
    sym = f"{get_code_exchange(c)}{c}"
    quote = {}
    asks = []
    bids = []
    ticks = []
    is_live = False

    # 1. Fetch 5-level order book & live snapshot from qt.gtimg.cn
    try:
        txt = _http_get(f"https://qt.gtimg.cn/q={sym}", timeout=4.5, encoding="gbk")
        if '="' in txt:
            body = txt.split('="', 1)[1].rstrip('";\r\n')
            parts = body.split("~")
            if len(parts) >= 46:
                price = _parse_optional_float(parts[3]) or 0.0
                prev_close = _parse_optional_float(parts[4]) or 0.0
                open_p = _parse_optional_float(parts[5]) or 0.0
                vol_hand = _parse_optional_float(parts[6]) or 0.0
                out_vol = _parse_optional_float(parts[7]) or 0.0
                in_vol = _parse_optional_float(parts[8]) or 0.0
                high_p = _parse_optional_float(parts[33]) or price
                low_p = _parse_optional_float(parts[34]) or price
                chg_yuan = _parse_optional_float(parts[31]) or round(price - prev_close, 2)
                chg_pct = _parse_optional_float(parts[32]) or 0.0
                amt_wan = _parse_optional_float(parts[37]) or 0.0
                turn_val = _parse_optional_float(parts[38])
                pe_ttm = _parse_optional_float(parts[39])
                fcap_yi = _parse_optional_float(parts[44])
                mcap_yi = _parse_optional_float(parts[45])
                v_ratio = _parse_optional_float(parts[49]) if len(parts) > 49 else None
                vwap = round((amt_wan * 10000.0) / (vol_hand * 100.0), 2) if vol_hand > 0 and amt_wan > 0 else price
                t_raw = parts[30] if len(parts) > 30 else ""
                date_str = f"{t_raw[:4]}-{t_raw[4:6]}-{t_raw[6:8]}" if len(t_raw) >= 8 else ""
                time_str = f"{t_raw[8:10]}:{t_raw[10:12]}:{t_raw[12:14]}" if len(t_raw) >= 14 else ""

                for i in range(5):
                    bp = _parse_optional_float(parts[9 + i * 2]) or 0.0
                    bv = int(_parse_optional_float(parts[10 + i * 2]) or 0)
                    bids.append({"level": f"买{i+1}", "price": round(bp, 2), "lots": bv})
                # Asks displayed top-to-bottom as 卖5 -> 卖1
                for i in range(4, -1, -1):
                    ap = _parse_optional_float(parts[19 + i * 2]) or 0.0
                    av = int(_parse_optional_float(parts[20 + i * 2]) or 0)
                    asks.append({"level": f"卖{i+1}", "price": round(ap, 2), "lots": av})

                quote = {
                    "code": c,
                    "name": parts[1],
                    "price": round(price, 2),
                    "prev_close": round(prev_close, 2),
                    "open": round(open_p, 2),
                    "high": round(high_p, 2),
                    "low": round(low_p, 2),
                    "chg": round(chg_yuan, 2),
                    "chg_pct": round(chg_pct, 2),
                    "volume": int(vol_hand * 100),
                    "vol_hand": int(vol_hand),
                    "amount": round(amt_wan * 10000.0, 2),
                    "amount_yi": round(amt_wan / 10000.0, 2),
                    "turnover": round(turn_val, 2) if (turn_val is not None and turn_val > 0) else None,
                    "v_ratio": round(v_ratio, 2) if v_ratio is not None else None,
                    "pe_ttm": round(pe_ttm, 2) if pe_ttm is not None else None,
                    "float_cap_yi": round(fcap_yi, 2) if fcap_yi is not None else None,
                    "mkt_cap_yi": round(mcap_yi, 2) if mcap_yi is not None else None,
                    "outer_vol": int(out_vol),
                    "inner_vol": int(in_vol),
                    "vwap": vwap,
                    "date": date_str,
                    "time": time_str,
                }
                is_live = True
    except Exception:
        pass

    # 2. Fetch latest tick-by-tick trade details (cached 4s to keep 5s polling super snappy)
    tick_key = f"ticks_{c}"
    cached_ticks = _cache_get(tick_key, ttl=4.0)
    if cached_ticks is not None:
        ticks = cached_ticks
    else:
        try:
            tl_txt = _http_get(
                f"https://stock.gtimg.cn/data/index.php?appn=detail&action=timeline&c={sym}",
                timeout=4.0,
                encoding="gbk",
            )
            if '"' in tl_txt:
                pages_str = tl_txt.split('"', 1)[1].rsplit('"', 1)[0]
                pages = [p for p in pages_str.split("|") if p]
                last_p = max(0, len(pages) - 1)
                dt_txt = _http_get(
                    f"https://stock.gtimg.cn/data/index.php?appn=detail&action=data&c={sym}&p={last_p}",
                    timeout=4.0,
                    encoding="gbk",
                )
                if '"' in dt_txt:
                    rows_str = dt_txt.split('"', 1)[1].rsplit('"', 1)[0]
                    raw_rows = [r for r in rows_str.split("|") if r]
                    parsed_ticks = []
                    for r in raw_rows[-24:]:
                        flds = r.split("/")
                        if len(flds) >= 7:
                            parsed_ticks.append(
                                {
                                    "time": flds[1][:5] if len(flds[1]) >= 5 else flds[1],
                                    "full_time": flds[1],
                                    "price": round(float(flds[2]), 2),
                                    "lots": int(float(flds[4])),
                                    "side": flds[6].strip().upper(),  # B=买盘(红), S=卖盘(绿), M=中性(灰)
                                }
                            )
                    parsed_ticks.reverse()  # newest on top
                    ticks = parsed_ticks[:20]
                    _cache_set(tick_key, ticks)
        except Exception:
            pass

    if not quote:
        bars, _ = load_stock_bars(c, limit=5)
        last = bars[-1] if bars else {"close": 10.0, "open": 10.0, "high": 10.2, "low": 9.8, "volume": 100000, "amount": 1e6, "date": ""}
        prev = bars[-2] if len(bars) >= 2 else last
        chg = round(last["close"] - prev["close"], 2)
        chg_pct = round((last["close"] / prev["close"] - 1) * 100, 2) if prev["close"] > 0 else 0.0
        quote = {
            "code": c,
            "name": load_universe_map().get(c, {}).get("name", c),
            "price": last["close"],
            "prev_close": prev["close"],
            "open": last["open"],
            "high": last["high"],
            "low": last["low"],
            "chg": chg,
            "chg_pct": chg_pct,
            "volume": last["volume"],
            "vol_hand": int(last["volume"] / 100),
            "amount": last["amount"],
            "amount_yi": round(last["amount"] / 1e8, 2),
            "turnover": last.get("turnover") or None,
            "v_ratio": None,
            "pe_ttm": None,
            "float_cap_yi": None,
            "mkt_cap_yi": None,
            "outer_vol": 0,
            "inner_vol": 0,
            "vwap": last["close"],
            "date": last.get("date", ""),
            "time": "",
        }

    return {
        "code": c,
        "is_live": is_live,
        "quote": quote,
        "asks": asks,
        "bids": bids,
        "ticks": ticks,
        "fetched_at": dt.datetime.now().strftime("%H:%M:%S"),
    }


def fetch_recent_announcements(code: str, days: int = 30, force_refresh: bool = False) -> dict:
    """抓取个股近30天公告标题并用风险关键词初筛（统一缓存接口：status 为 risk | clean | error，严禁将拉取失败误判为无高危）"""
    c = str(code).zfill(6)
    cache_key = f"ann_{c}_{days}"
    if not force_refresh:
        cached = _cache_get(cache_key, ttl=600.0)
        if cached is not None:
            return cached

    risk_keywords = ["减持", "立案", "处罚", "警示函", "预亏", "亏损", "诉讼", "仲裁", "停牌", "退市", "质押", "解禁", "问询函"]
    items = []
    live = False
    error_msg = ""
    url = (
        "https://np-anotice-stock.eastmoney.com/api/security/ann"
        f"?sr=-1&page_size=30&page_index=1&ann_type=A&stock_list={c}&f_node=0&s_node=0"
    )
    for attempt in range(2):
        try:
            txt = _http_get(url, timeout=8.0, referer="https://data.eastmoney.com/")
            obj = json.loads(txt)
            data_node = obj.get("data") if isinstance(obj, dict) else None
            raw_list = data_node.get("list") if isinstance(data_node, dict) else None
            if not isinstance(raw_list, list):
                raise ValueError("公告接口返回结构异常")
            cutoff = (dt.date.today() - dt.timedelta(days=days)).strftime("%Y-%m-%d")
            items = []
            for row in raw_list:
                title = str(row.get("title") or "").strip()
                ndate = str(row.get("notice_date") or "")[:10]
                if ndate and ndate < cutoff:
                    continue
                hits = [kw for kw in risk_keywords if kw in title]
                items.append({"date": ndate, "title": title, "risk_hits": hits})
            live = True
            error_msg = ""
            break
        except Exception as e:
            error_msg = str(e)
            if attempt == 0:
                time.sleep(0.4)

    risk_items = [it for it in items if it["risk_hits"]]
    if not live:
        status = "error"
    elif risk_items:
        status = "risk"
    else:
        status = "clean"

    result = {
        "code": c,
        "days": days,
        "live": live,
        "status": status,
        "error_msg": error_msg,
        "total": len(items),
        "risk_count": len(risk_items),
        "has_risk": len(risk_items) > 0,
        "items": items[:25],
        "fetched_at": dt.datetime.now().strftime("%H:%M:%S"),
    }
    if live:
        _cache_set(cache_key, result)
    return result


def _save_bars_csv(path: str, bars: list[dict]):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = {}
    if os.path.exists(path):
        for b in _read_csv_bars(path):
            existing[b["date"]] = b
    for b in bars:
        existing[b["date"]] = b
    merged = sorted(existing.values(), key=lambda x: x["date"])
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "open", "high", "low", "close", "volume", "amount", "turnover"])
        w.writeheader()
        for b in merged:
            w.writerow(b)


def start_full_data_update(scope: str = "watchlist") -> dict:
    """后台异步更新行情（scope='watchlist' 极速更新自选/演示池；scope='all' 更新全主板）"""
    with _UPDATE_LOCK:
        if UPDATE_STATE["running"]:
            return dict(UPDATE_STATE)
        UPDATE_STATE.update(
            {
                "running": True,
                "stage": "init",
                "done": 0,
                "total": 0,
                "ok": 0,
                "fail": 0,
                "message": "正在准备更新行情...",
                "started_at": dt.datetime.now().strftime("%H:%M:%S"),
                "finished_at": "",
            }
        )

    def _worker():
        try:
            # 1. Update SH index (strictly sh000001, never sz000001)
            UPDATE_STATE["stage"] = "index"
            UPDATE_STATE["message"] = "正在更新上证指数日线..."
            _MEM_CACHE.pop("idx_sh000001", None)
            idx_bars = fetch_tencent_index_bars(160)
            if idx_bars and idx_bars[-1]["close"] > 500:
                _save_bars_csv(INDEX_CSV, idx_bars)

            latest_idx_date = idx_bars[-1]["date"] if (idx_bars and idx_bars[-1].get("date")) else ""
            if not latest_idx_date:
                local_idx, _ = load_index_bars()
                if local_idx and local_idx[-1].get("date"):
                    latest_idx_date = local_idx[-1]["date"]

            # 2. Decide stock list
            codes = []
            if scope == "all":
                UPDATE_STATE["stage"] = "universe"
                UPDATE_STATE["message"] = "正在获取全沪深主板股票名单与季报..."
                u_map = load_universe_map()
                if len(u_map) < 100:
                    merged, _ = _sync_mainboard_from_datacenter()
                    if merged:
                        os.makedirs(STORAGE_DIR, exist_ok=True)
                        with open(UNIVERSE_CSV, "w", encoding="utf-8", newline="") as f:
                            w = csv.DictWriter(f, fieldnames=["code", "name", "ex", "sector"])
                            w.writeheader()
                            for item in merged.values():
                                w.writerow({k: item[k] for k in ("code", "name", "ex", "sector")})
                        with open(FUNDAMENTALS_CSV, "w", encoding="utf-8", newline="") as f:
                            w = csv.DictWriter(f, fieldnames=["code", "ocf", "deduct_yoy", "pe", "sector"])
                            w.writeheader()
                            for item in merged.values():
                                w.writerow({k: item[k] for k in ("code", "ocf", "deduct_yoy", "pe", "sector")})
                        u_map = {c: {k: v[k] for k in ("code", "name", "ex", "sector")} for c, v in merged.items()}
                    else:
                        try:
                            os.environ["NO_PROXY"] = "localhost,127.0.0.1,.sse.com.cn,.szse.cn,.eastmoney.com,.gtimg.cn,.sinajs.cn"
                            os.environ["no_proxy"] = os.environ["NO_PROXY"]
                            import akshare as ak

                            sh = ak.stock_info_sh_name_code(symbol="主板A股")
                            sz = ak.stock_info_sz_name_code(symbol="A股列表")
                            sz = sz[sz["板块"] == "主板"]
                            rows = []
                            for _, r in sh.iterrows():
                                nm = str(r["证券简称"])
                                code_s = str(r["证券代码"]).zfill(6)
                                if _is_mainboard_ashare(code_s) and "ST" not in nm and "退" not in nm:
                                    rows.append({"code": code_s, "name": nm, "ex": "sh", "sector": "沪市主板"})
                            for _, r in sz.iterrows():
                                nm = str(r["A股简称"])
                                code_s = str(r["A股代码"]).zfill(6)
                                if _is_mainboard_ashare(code_s) and "ST" not in nm and "退" not in nm:
                                    rows.append({"code": code_s, "name": nm, "ex": "sz", "sector": "深市主板"})
                            if rows:
                                os.makedirs(STORAGE_DIR, exist_ok=True)
                                with open(UNIVERSE_CSV, "w", encoding="utf-8", newline="") as f:
                                    w = csv.DictWriter(f, fieldnames=["code", "name", "ex", "sector"])
                                    w.writeheader()
                                    w.writerows(rows)
                                u_map = {r["code"]: r for r in rows}
                        except Exception:
                            pass
                codes = [c for c in u_map.keys() if _is_mainboard_ashare(c)]
            else:
                from backend.db import list_watchlist
                w_codes = [w["code"] for w in list_watchlist()]
                codes = list(dict.fromkeys(w_codes + [s["code"] for s in DEMO_STOCKS]))

            UPDATE_STATE["stage"] = "klines"
            UPDATE_STATE["total"] = len(codes)

            def _is_csv_fresh(c: str) -> bool:
                if scope != "all" or not latest_idx_date:
                    return False
                p = os.path.join(LOCAL_DATA_DIR, f"{c}.csv")
                if not os.path.exists(p):
                    return False
                try:
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        lines = [ln.strip() for ln in f if ln.strip()]
                    if len(lines) < 25:
                        return False
                    last_d = lines[-1].split(",", 1)[0][:10]
                    return last_d >= latest_idx_date
                except Exception:
                    return False

            need_codes = []
            skipped = 0
            for c in codes:
                if _is_csv_fresh(c):
                    skipped += 1
                    UPDATE_STATE["done"] += 1
                    UPDATE_STATE["ok"] += 1
                else:
                    need_codes.append(c)

            if skipped > 0:
                UPDATE_STATE["message"] = f"已跳过最新日线 {skipped} 只，正在增量补齐其余 {len(need_codes)} 只..."
            else:
                UPDATE_STATE["message"] = f"正在使用新版高速接口拉取 {len(need_codes)} 只股票日线..."

            def _dl(c: str, pause_sec: float = 0.025) -> tuple[str, bool]:
                if pause_sec > 0:
                    time.sleep(pause_sec + random.uniform(0.0, pause_sec * 0.5))
                bars = fetch_tencent_daily_bars(c, count=140, allow_sina_fallback=True)
                if bars:
                    _save_bars_csv(os.path.join(LOCAL_DATA_DIR, f"{c}.csv"), bars)
                    return c, True
                return c, False

            failed_pass1: list[str] = []
            if need_codes:
                with ThreadPoolExecutor(max_workers=5) as ex:
                    futs = [ex.submit(_dl, c, 0.025) for c in need_codes]
                    for fut in as_completed(futs):
                        c_code, ok = fut.result()
                        UPDATE_STATE["done"] += 1
                        if ok:
                            UPDATE_STATE["ok"] += 1
                        else:
                            UPDATE_STATE["fail"] += 1
                            failed_pass1.append(c_code)
                        if UPDATE_STATE["done"] % 20 == 0 or UPDATE_STATE["done"] == UPDATE_STATE["total"]:
                            UPDATE_STATE["message"] = f"已处理 {UPDATE_STATE['done']}/{UPDATE_STATE['total']}（成功 {UPDATE_STATE['ok']}，待补齐 {len(failed_pass1)}）"

            # 自动二轮 & 三轮降速补齐（冷却后自动重试+新浪兜底，确保冲刺 3053/3053 完整）
            pending_retry = failed_pass1
            for round_idx, (wait_s, workers, pace_s) in enumerate(((2.0, 3, 0.18), (4.0, 2, 0.35)), 2):
                if not pending_retry:
                    break
                UPDATE_STATE["message"] = f"第 {round_idx} 轮自动补齐：冷却 {wait_s:.0f} 秒后降速重拉剩余 {len(pending_retry)} 只..."
                time.sleep(wait_s)
                next_pending = []
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(_dl, c, pace_s) for c in pending_retry]
                    for idx_r, fut in enumerate(as_completed(futs), 1):
                        c_code, ok = fut.result()
                        if ok:
                            UPDATE_STATE["ok"] += 1
                            UPDATE_STATE["fail"] = max(0, UPDATE_STATE["fail"] - 1)
                        else:
                            next_pending.append(c_code)
                        if idx_r % 10 == 0 or idx_r == len(pending_retry):
                            UPDATE_STATE["message"] = f"第 {round_idx} 轮补齐 {idx_r}/{len(pending_retry)}（累计成功 {UPDATE_STATE['ok']}/{UPDATE_STATE['total']}）"
                pending_retry = next_pending

            if UPDATE_STATE["ok"] > 0:
                UPDATE_STATE["message"] = f"日线已就绪 {UPDATE_STATE['ok']}/{UPDATE_STATE['total']} 只，正在同步真实流通股本..."
                try:
                    fetch_batch_real_turnovers(codes)
                except Exception:
                    pass
                save_settings({"data": {"last_update_date": dt.date.today().strftime("%Y-%m-%d")}})
                skip_note = f"（其中跳过已是最新 {skipped} 只）" if skipped > 0 else ""
                UPDATE_STATE["message"] = f"行情更新完成：成功 {UPDATE_STATE['ok']} 只{skip_note}，失败 {UPDATE_STATE['fail']} 只（已同步真实流通股本）。"
            else:
                UPDATE_STATE["message"] = "当前网络无法直连外部行情源，继续使用本地/演示数据。"
            UPDATE_STATE["stage"] = "done"
        except Exception as e:
            UPDATE_STATE["stage"] = "error"
            UPDATE_STATE["message"] = f"更新出错：{e}"
        finally:
            UPDATE_STATE["running"] = False
            UPDATE_STATE["finished_at"] = dt.datetime.now().strftime("%H:%M:%S")

    threading.Thread(target=_worker, daemon=True).start()
    return dict(UPDATE_STATE)


def get_update_status() -> dict:
    return dict(UPDATE_STATE)


FUND_STATE = {
    "running": False,
    "done": 0,
    "total": 0,
    "message": "尚未更新全市场季报与行业缓存",
    "finished_at": "",
}
_FUND_LOCK = threading.Lock()


def batch_fetch_announcements(codes: list[str], days: int = 30, force_refresh: bool = False) -> dict[str, dict]:
    """并发批量扫描一组股票近 30 天公告风险（10~25只仅需约 1~2 秒）"""
    clean = list(dict.fromkeys(str(c).zfill(6) for c in codes if c))
    out = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_recent_announcements, c, days, force_refresh): c for c in clean}
        for fut in as_completed(futs):
            c = futs[fut]
            try:
                out[c] = fut.result()
            except Exception as e:
                out[c] = {
                    "code": c,
                    "days": days,
                    "live": False,
                    "status": "error",
                    "error_msg": str(e),
                    "total": 0,
                    "risk_count": 0,
                    "has_risk": False,
                    "items": [],
                    "fetched_at": dt.datetime.now().strftime("%H:%M:%S"),
                }
    return out


def list_available_sectors() -> list[str]:
    sectors = set()
    for info in load_fundamentals_map().values():
        s = (info.get("sector") or "").strip()
        if s and s not in ("沪深主板", "沪市主板", "深市主板", "-"):
            sectors.add(s)
    for info in load_universe_map().values():
        s = (info.get("sector") or "").strip()
        if s and s not in ("沪深主板", "沪市主板", "深市主板", "-"):
            sectors.add(s)
    return sorted(sectors)


def _latest_report_dates() -> list[str]:
    today = dt.date.today()
    y = today.year
    cands = [f"{y}-09-30", f"{y}-06-30", f"{y}-03-31", f"{y-1}-12-31", f"{y-1}-09-30", f"{y-1}-06-30"]
    t_str = today.strftime("%Y-%m-%d")
    return [d for d in cands if d <= t_str][:3]


def get_data_inventory() -> dict:
    """统计本地已缓存的纯主板 A 股日线、季报行业与真实流通股本数量"""
    data_dir, has_real = resolve_data_dir()
    u_map = load_universe_map()
    universe_count = len(u_map) if len(u_map) >= 100 else 0

    kline_count = 0
    if has_real:
        for p in glob.glob(os.path.join(data_dir, "*.csv")):
            stem = os.path.splitext(os.path.basename(p))[0]
            if stem.isdigit() and _is_mainboard_ashare(stem):
                kline_count += 1

    fund_map = load_fundamentals_map()
    fund_count = sum(1 for c in fund_map if _is_mainboard_ashare(c))
    float_map = load_float_shares_map()
    float_count = sum(1 for c in float_map if _is_mainboard_ashare(c))

    cfg_data = get_settings().get("data", {})
    return {
        "has_real_klines": has_real,
        "universe_count": universe_count,
        "kline_count": kline_count,
        "fund_count": fund_count,
        "float_count": float_count,
        "data_dir": data_dir,
        "last_update_date": cfg_data.get("last_update_date", ""),
        "last_fundamentals_date": cfg_data.get("last_fundamentals_date", ""),
    }


def _sync_mainboard_from_datacenter(progress_cb=None) -> tuple[dict[str, dict], str]:
    """直连东方财富数据中心 RPT_LICO_FN_CPD，并发拉取全沪深主板 A 股名单、所属行业、每股经营现金流与净利同比"""
    merged: dict[str, dict] = {}
    used_rdate = ""

    def _fetch_page(rdate: str, page: int):
        q_filter = urllib.parse.quote(f"(REPORTDATE='{rdate}')")
        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get?"
            "reportName=RPT_LICO_FN_CPD"
            "&columns=SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_MARKET,PUBLISHNAME,BOARD_NAME,MGJYXJJE,SJLTZ,WEIGHTAVG_ROE"
            f"&pageNumber={page}&pageSize=500&filter={q_filter}"
        )
        for attempt in range(2):
            try:
                txt = _http_get(url, timeout=8.0, referer="https://data.eastmoney.com/")
                obj = json.loads(txt)
                res_node = obj.get("result") or {}
                return int(res_node.get("pages") or 1), (res_node.get("data") or [])
            except Exception:
                time.sleep(0.6 * (attempt + 1))
        return 0, []

    def _ingest(rows):
        for r in rows:
            mkt = str(r.get("TRADE_MARKET") or "")
            if "主板" not in mkt:
                continue
            c = str(r.get("SECURITY_CODE") or "").zfill(6)
            nm = str(r.get("SECURITY_NAME_ABBR") or "").strip()
            if not c or not nm or not _is_mainboard_ashare(c) or "ST" in nm or "退" in nm:
                continue
            sec = str(r.get("PUBLISHNAME") or r.get("BOARD_NAME") or "沪深主板").strip()
            ocf_v = r.get("MGJYXJJE")
            yoy_v = r.get("SJLTZ")
            roe_v = r.get("WEIGHTAVG_ROE")
            merged[c] = {
                "code": c,
                "name": nm,
                "ex": get_code_exchange(c),
                "sector": sec,
                "ocf": round(float(ocf_v), 3) if isinstance(ocf_v, (int, float)) else "",
                "deduct_yoy": round(float(yoy_v), 2) if isinstance(yoy_v, (int, float)) else "",
                "pe": round(float(roe_v), 2) if isinstance(roe_v, (int, float)) else "",
            }

    for rdate in _latest_report_dates():
        total_pages, rows1 = _fetch_page(rdate, 1)
        if not rows1:
            continue
        _ingest(rows1)
        total_pages = min(total_pages, 18)
        done_pages = 1
        if progress_cb:
            progress_cb(min(75, int((done_pages / max(1, total_pages)) * 75)), f"正在同步 {rdate} 季报与行业（第 1/{total_pages} 页，已获取主板 {len(merged)} 只）...")

        if total_pages > 1:
            with ThreadPoolExecutor(max_workers=4) as ex:
                futs = [ex.submit(_fetch_page, rdate, p) for p in range(2, total_pages + 1)]
                for fut in as_completed(futs):
                    _, rows = fut.result()
                    _ingest(rows)
                    done_pages += 1
                    if progress_cb:
                        pct = min(75, int((done_pages / max(1, total_pages)) * 75))
                        progress_cb(pct, f"正在同步 {rdate} 季报与行业（第 {done_pages}/{total_pages} 页，已获取主板 {len(merged)} 只）...")
        if len(merged) >= 500:
            used_rdate = rdate
            break
    return merged, used_rdate


def start_fundamentals_update() -> dict:
    """后台一键抓取全沪深主板行业分类、每股经营现金流、净利同比与真实流通股本并缓存到本地 CSV"""
    with _FUND_LOCK:
        if FUND_STATE["running"]:
            return dict(FUND_STATE)
        FUND_STATE.update({"running": True, "done": 5, "total": 100, "message": "正在连接东方财富季报数据中心...", "finished_at": ""})

    def _worker():
        try:
            def _on_prog(pct, msg):
                FUND_STATE["done"] = pct
                FUND_STATE["message"] = msg

            merged, rdate = _sync_mainboard_from_datacenter(progress_cb=_on_prog)
            if merged:
                os.makedirs(STORAGE_DIR, exist_ok=True)
                with open(FUNDAMENTALS_CSV, "w", encoding="utf-8", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=["code", "ocf", "deduct_yoy", "pe", "sector"])
                    w.writeheader()
                    for item in merged.values():
                        w.writerow({k: item[k] for k in ("code", "ocf", "deduct_yoy", "pe", "sector")})
                with open(UNIVERSE_CSV, "w", encoding="utf-8", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=["code", "name", "ex", "sector"])
                    w.writeheader()
                    for item in merged.values():
                        w.writerow({k: item[k] for k in ("code", "name", "ex", "sector")})

                FUND_STATE["done"] = 78
                FUND_STATE["message"] = f"季报同步完成（{len(merged)} 只），正在同步真实流通股本用于精准换手率..."

                def _on_float_prog(done_c, tot_c, got_n):
                    FUND_STATE["done"] = min(98, 78 + int((done_c / max(1, tot_c)) * 20))
                    FUND_STATE["message"] = f"正在同步真实流通股本（{got_n}/{len(merged)} 只）..."

                try:
                    fetch_batch_real_turnovers(list(merged.keys()), progress_cb=_on_float_prog)
                except Exception:
                    pass

                save_settings({"data": {"last_fundamentals_date": dt.date.today().strftime("%Y-%m-%d")}})
                FUND_STATE["done"] = 100
                FUND_STATE["message"] = f"✅ 季报、行业与真实流通股本缓存完成（报告期 {rdate}）：共 {len(merged)} 只沪深主板股！"
            else:
                FUND_STATE["done"] = 0
                FUND_STATE["message"] = "⚠ 未能获取到季报数据，请检查网络后重试。"
        except Exception as e:
            FUND_STATE["message"] = f"财报缓存更新异常：{e}"
        finally:
            FUND_STATE["running"] = False
            FUND_STATE["finished_at"] = dt.datetime.now().strftime("%H:%M:%S")

    threading.Thread(target=_worker, daemon=True).start()
    return dict(FUND_STATE)


def get_fundamentals_status() -> dict:
    return dict(FUND_STATE)

