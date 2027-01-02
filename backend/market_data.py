"""行情、财报缓存与公告数据引擎
优先复用绑定数据目录中的本地日线 CSV；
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

from backend.db import (
    BASE_DIR,
    STORAGE_DIR,
    get_meta,
    get_settings,
    is_valid_cn_trading_date,
    save_settings,
    set_meta,
)
from backend.net import RateLimitError, smart_get, _TLS
from backend.storage import TEST, store

BJ_TZ = dt.timezone(dt.timedelta(hours=8))

# v1.10.4.3 Item 2: Explicit price-basis constants (strict raw vs adjusted isolation)
PRICE_BASIS_RAW = "raw_unadjusted"
PRICE_BASIS_QFQ = "qfq_forward_adjusted"
PRICE_BASIS_HFQ = "hfq_backward_adjusted"
PRICE_BASIS_UNKNOWN = "unknown"

# v1.10.4.5 Item 1: Traceable confirmed raw-unadjusted sources (cannot trust bare raw_unadjusted label alone!)
VERIFIED_RAW_SOURCES = frozenset({
    "tencent_day_raw",
    "sina_day_raw",
    "exchange_raw_official",
})


def normalize_price_basis(val: str | None, default: str = PRICE_BASIS_UNKNOWN) -> str:
    """Normalize any price-adjustment tag into a canonical PRICE_BASIS_* constant."""
    s = str(val or "").strip().lower()
    if s in ("none", "raw", "raw_unadjusted", "unadjusted", "actual", "day"):
        return PRICE_BASIS_RAW
    if s in ("qfq", "qfq_forward_adjusted", "forward_adjusted", "qfqday"):
        return PRICE_BASIS_QFQ
    if s in ("hfq", "hfq_backward_adjusted", "backward_adjusted", "hfqday"):
        return PRICE_BASIS_HFQ
    return default


def infer_bars_price_basis(bars: list[dict], default: str = PRICE_BASIS_UNKNOWN) -> str:
    """Inspect explicit price_basis tags across a bar sequence.
    - Returns 'mixed_basis' if multiple incompatible known bases coexist within one list.
    - Returns PRICE_BASIS_UNKNOWN if ANY bar explicitly carries 'unknown' (e.g. legacy untagged CSV!).
    - Falls back to `default` ONLY when bars carry no price_basis/adjust key at all."""
    if not bars:
        return default
    seen: set[str] = set()
    has_explicit_unknown = False
    for b in bars:
        if not isinstance(b, dict):
            continue
        has_key = ("price_basis" in b) or ("adjust" in b)
        raw_tag = b.get("price_basis") if "price_basis" in b else b.get("adjust")
        if has_key:
            norm = normalize_price_basis(str(raw_tag or ""), default=PRICE_BASIS_UNKNOWN)
            if norm == PRICE_BASIS_UNKNOWN:
                has_explicit_unknown = True
            else:
                seen.add(norm)
    if len(seen) > 1:
        return "mixed_basis"
    if has_explicit_unknown:
        return "mixed_basis" if seen else PRICE_BASIS_UNKNOWN
    if not seen:
        return default
    return next(iter(seen))


def assess_bars_raw_provenance(
    bars: list[dict],
    *,
    require_confirmed_close: bool = False,
) -> dict:
    """v1.10.4.5 Item 1: Verify BOTH price_basis label AND traceable confirmed raw source evidence.

    - NEVER trusts a bare `price_basis='raw_unadjusted'` label (e.g. v1.10.4.3 default backfill or local CSV
      without a verified raw source such as `tencent_day_raw`, `sina_day_raw`, `exchange_raw_official`)!
    - When `require_confirmed_close=True` (used for disk caches), also requires persisted `confirmed_close` metadata.
    """
    valid_bars = [b for b in (bars or []) if isinstance(b, dict) and float(b.get("close") or 0) > 0]
    if not valid_bars:
        return {
            "verified": False,
            "status": "empty_bars",
            "price_basis": PRICE_BASIS_UNKNOWN,
            "primary_source": "",
            "verified_sources": [],
            "unverified_sources": [],
            "confirmed_close_present": False,
            "evidence": "",
            "reason": "缺少有效日线数据",
        }
    basis = infer_bars_price_basis(valid_bars, default=PRICE_BASIS_UNKNOWN)
    if basis != PRICE_BASIS_RAW:
        st = "unknown_basis" if basis == PRICE_BASIS_UNKNOWN else "basis_mismatch"
        return {
            "verified": False,
            "status": st,
            "price_basis": basis,
            "primary_source": "",
            "verified_sources": [],
            "unverified_sources": sorted({str(b.get("source") or "").strip() for b in valid_bars}),
            "confirmed_close_present": any(b.get("confirmed_close") is not None for b in valid_bars),
            "evidence": "",
            "reason": f"日线价格口径为 {basis}，非经确认的原始未复权({PRICE_BASIS_RAW})口径",
        }

    sources = {str(b.get("source") or "").strip() for b in valid_bars}
    verified_sources = sorted(s for s in sources if s in VERIFIED_RAW_SOURCES)
    unverified_sources = sorted(s for s in sources if s not in VERIFIED_RAW_SOURCES)
    conf_present = any(b.get("confirmed_close") is not None for b in valid_bars)

    if unverified_sources or not verified_sources:
        disp = ",".join(s or "empty" for s in (unverified_sources or [""]))
        return {
            "verified": False,
            "status": "unverified_basis_source",
            "price_basis": PRICE_BASIS_RAW,
            "primary_source": "",
            "verified_sources": verified_sources,
            "unverified_sources": unverified_sources,
            "confirmed_close_present": conf_present,
            "evidence": "",
            "reason": (
                f"行情虽标记 {PRICE_BASIS_RAW}，但来源({disp})缺少可追溯原始行情证据，"
                "不能仅凭已有标签认定有效（待审计）"
            ),
        }

    if require_confirmed_close and not conf_present:
        return {
            "verified": False,
            "status": "unverified_basis_source",
            "price_basis": PRICE_BASIS_RAW,
            "primary_source": verified_sources[0],
            "verified_sources": verified_sources,
            "unverified_sources": ["missing_confirmed_close"],
            "confirmed_close_present": False,
            "evidence": "",
            "reason": "行情缓存缺少收盘确认标记(confirmed_close)，无法证实其口径与收盘状态（待审计）",
        }

    primary_src = verified_sources[0]
    ev = f"verified_raw_source:{','.join(verified_sources)}|confirmed_close={'1' if conf_present else '0'}|bars={len(valid_bars)}"
    return {
        "verified": True,
        "status": "verified_raw",
        "price_basis": PRICE_BASIS_RAW,
        "primary_source": primary_src,
        "verified_sources": verified_sources,
        "unverified_sources": [],
        "confirmed_close_present": conf_present,
        "evidence": ev,
        "reason": "",
    }


def _raw_daily_cache_dir() -> str:
    """Independent directory for confirmed raw_unadjusted daily bars; NEVER overwrites user legacy CSVs."""
    try:
        from . import db as _db
        base = _db.STORAGE_DIR
    except Exception:
        base = STORAGE_DIR
    return os.path.join(base, "raw_daily_cache")


def _raw_daily_cache_path(code: str) -> str:
    return os.path.join(_raw_daily_cache_dir(), f"{str(code).zfill(6)}.csv")


def _raw_daily_cache_verified_dir() -> str:
    """Secondary isolated directory for v1.10.4.5+ verified raw cache when an unverified legacy file occupies raw_daily_cache."""
    try:
        from . import db as _db
        base = _db.STORAGE_DIR
    except Exception:
        base = STORAGE_DIR
    return os.path.join(base, "raw_daily_cache_verified")


def _raw_daily_cache_verified_path(code: str) -> str:
    return os.path.join(_raw_daily_cache_verified_dir(), f"{str(code).zfill(6)}.csv")


def identify_legacy_csv_source(
    path: str,
    *,
    code: str = "",
    fieldnames: list[str] | None = None,
) -> tuple[str, bool]:
    """v1.10.4.4 Item 1: Identify historical legacy Tencent QFQ CSVs that lack an explicit price_basis column.
    Returns `(source_label, legacy_qfq_suspected)`.
    - Legacy v1.6.2..v1.10.4.2 `_save_bars_csv` wrote exact 9-column header
      `date,open,high,low,close,volume,amount,turnover,amount_estimated` from Tencent `qfq` sync,
      and recorded synced codes in meta `kline_finalized_dates`.
    """
    c6 = str(code or "").strip()
    if not c6 and path:
        stem = os.path.splitext(os.path.basename(path))[0]
        if stem.isdigit() and len(stem) == 6:
            c6 = stem
    try:
        fin = get_meta("kline_finalized_dates", {})
        if isinstance(fin, dict) and c6 and c6 in fin:
            return "legacy_tencent_qfq_csv", True
    except Exception:
        pass
    cols = [str(x or "").strip().lower() for x in (fieldnames or [])]
    if cols == ["date", "open", "high", "low", "close", "volume", "amount", "turnover", "amount_estimated"]:
        return "legacy_tencent_qfq_csv", True
    return "legacy_csv_unknown", False


LOCAL_DATA_DIR = os.path.join(STORAGE_DIR, "data")
UNIVERSE_CSV = os.path.join(STORAGE_DIR, "universe.csv")
FUNDAMENTALS_CSV = os.path.join(STORAGE_DIR, "fundamentals_cache.csv")
FLOAT_SHARES_CSV = os.path.join(STORAGE_DIR, "float_shares_cache.csv")
INDEX_CSV = os.path.join(STORAGE_DIR, "sh000001.csv")


def now_beijing() -> dt.datetime:
    """统一返回北京时间（UTC+8，不依赖宿主机时区）"""
    return dt.datetime.now(BJ_TZ)


def latest_cn_trading_date(ref_date: dt.date | None = None, include_today: bool = True) -> dt.date:
    """返回不晚于 ref_date 的最近一个有效 A 股交易日"""
    d = ref_date or now_beijing().date()
    if not include_today:
        d -= dt.timedelta(days=1)
    for _ in range(20):
        if is_valid_cn_trading_date(d.isoformat()):
            return d
        d -= dt.timedelta(days=1)
    return d


def parse_quote_timestamp_bj(raw_time: str) -> dt.datetime | None:
    """解析腾讯行情时间戳（YYYYMMDDHHMMSS 或 YYYY-MM-DD HH:MM:SS）为北京时间 datetime"""
    s = "".join(ch for ch in str(raw_time or "").strip() if ch.isdigit())
    if len(s) >= 14:
        try:
            return dt.datetime(
                int(s[0:4]),
                int(s[4:6]),
                int(s[6:8]),
                int(s[8:10]),
                int(s[10:12]),
                int(s[12:14]),
                tzinfo=BJ_TZ,
            )
        except Exception:
            return None
    return None


def is_quote_fresh_for_live(
    q: dict | None,
    now_bj: dt.datetime | None = None,
    max_stale_seconds: int = 300,
    allow_post_close: bool = False,
    require_afternoon_fresh: bool = True,
    max_future_skew_seconds: int = 15,
) -> tuple[bool, str]:
    """严格核验实时报价是否可用于实盘/盘中风控判断。
    核查：is_live=True、is_demo!=True、价格>0、完整北京时间时间戳、交易日一致、非未来时间（领先超过 15 秒判时钟异常）、盘中非冻结过期。
    默认 require_afternoon_fresh=True：13:00–15:00 强制要求报价时间戳 >= 13:00:00（严禁 13:02 沿用 11:29 上午价）。
    """
    if not isinstance(q, dict):
        return False, "缺少报价数据"
    if q.get("is_demo"):
        return False, "演示报价不可用于实盘判断"
    if q.get("is_live") is not True:
        return False, "非实时降级报价（可能为断网旧收盘价）"
    price = float(q.get("price") or 0.0)
    if price <= 0:
        return False, "报价价格无效"

    now_dt = now_bj or now_beijing()
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=BJ_TZ)
    q_dt = parse_quote_timestamp_bj(q.get("time", ""))
    if q_dt is None:
        return False, "报价缺少完整时间戳"

    # Reject timestamps ahead of local clock beyond max_future_skew_seconds (default 15s -> clock anomaly!)
    future_skew = (q_dt - now_dt).total_seconds()
    if future_skew > max_future_skew_seconds:
        return False, f"时钟异常：报价时间戳晚于当前北京时间（{q_dt.strftime('%H:%M:%S')}，领先本机 {int(round(future_skew))} 秒，超 {max_future_skew_seconds} 秒上限）"

    today_d = now_dt.date()
    if not is_valid_cn_trading_date(today_d.isoformat()):
        return False, "非交易日，不视作盘中实时报价"

    if q_dt.date() != today_d:
        return False, f"报价日期({q_dt.date().isoformat()})非当日({today_d.isoformat()})"

    # Active continuous trading session staleness check (09:30-11:30, 13:00-15:00)
    hm_now = now_dt.hour * 60 + now_dt.minute
    hm_q = q_dt.hour * 60 + q_dt.minute

    # Before 09:15 no valid auction/live quote
    if hm_now < 9 * 60 + 15:
        return False, "早于 09:15 竞价时段"

    # During morning session (09:30 - 11:30)
    if 9 * 60 + 30 <= hm_now <= 11 * 60 + 30:
        age = (now_dt - q_dt).total_seconds()
        if age > max_stale_seconds:
            return False, f"盘中报价冻结超 {int(age)} 秒（停留于 {q_dt.strftime('%H:%M:%S')}）"
        return True, "ok"

    # Lunch break (11:30 - 13:00): quote must be from late morning (>= 11:25)
    if 11 * 60 + 30 < hm_now < 13 * 60:
        if hm_q >= 11 * 60 + 25:
            return True, "ok"
        return False, f"午休期间报价停留在 {q_dt.strftime('%H:%M:%S')}（过旧）"

    # Afternoon session (13:00 - 15:00): strictly require afternoon quote (>= 13:00)
    if 13 * 60 <= hm_now <= 15 * 60:
        if require_afternoon_fresh and hm_q < 13 * 60:
            return False, f"午后时段拒绝上午冻结报价（停留在 {q_dt.strftime('%H:%M:%S')}，须取得 13:00 后新报价）"
        age = (now_dt - q_dt).total_seconds()
        if age > max_stale_seconds:
            return False, f"盘中报价冻结超 {int(age)} 秒（停留于 {q_dt.strftime('%H:%M:%S')}）"
        return True, "ok"

    # Post-close (>= 15:00): only valid if allow_post_close and quote >= 14:57
    if hm_now > 15 * 60:
        if allow_post_close and hm_q >= 14 * 60 + 57:
            return True, "ok"
        return False, "已收盘（非盘中连续交易报价）"

    # Call auction 09:15 - 09:30
    age = (now_dt - q_dt).total_seconds()
    if age > max_stale_seconds:
        return False, f"竞价报价已过期（{q_dt.strftime('%H:%M:%S')}）"
    return True, "ok"


def evaluate_dual_freshness(
    idx_q: dict | None,
    stk_q: dict | None,
    now_bj: dt.datetime | None = None,
    max_future_skew_seconds: int = 15,
) -> dict:
    """并行评估新入场终审的两套时效阈值（GPT v0.4 第 3③ 节 + v1.7.2 未来时钟偏差防线）：
    - 严组（默认推送门槛）：指数与个股年龄均须在 [-15s, 30s]、两者源时间差 ≤ 15s，且午后均须 ≥ 13:00。
    - 宽组（本地对照统计）：指数 [-15s, 30s]、个股 [-15s, 60s]、两者源时间差 ≤ 45s，且午后均须 ≥ 13:00。
    """
    now_dt = now_bj or now_beijing()
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=BJ_TZ)

    idx_strict_ok, idx_strict_msg = is_quote_fresh_for_live(
        idx_q,
        now_bj=now_dt,
        max_stale_seconds=30,
        require_afternoon_fresh=True,
        max_future_skew_seconds=max_future_skew_seconds,
    )
    stk_strict_ok, stk_strict_msg = is_quote_fresh_for_live(
        stk_q,
        now_bj=now_dt,
        max_stale_seconds=30,
        require_afternoon_fresh=True,
        max_future_skew_seconds=max_future_skew_seconds,
    )
    stk_wide_ok, stk_wide_msg = is_quote_fresh_for_live(
        stk_q,
        now_bj=now_dt,
        max_stale_seconds=60,
        require_afternoon_fresh=True,
        max_future_skew_seconds=max_future_skew_seconds,
    )

    idx_dt = parse_quote_timestamp_bj((idx_q or {}).get("time", ""))
    stk_dt = parse_quote_timestamp_bj((stk_q or {}).get("time", ""))
    idx_age = round((now_dt - idx_dt).total_seconds(), 1) if idx_dt else None
    stk_age = round((now_dt - stk_dt).total_seconds(), 1) if stk_dt else None
    skew_sec = round(abs((idx_dt - stk_dt).total_seconds()), 1) if (idx_dt and stk_dt) else None
    clock_anomaly = bool(
        (idx_age is not None and idx_age < -float(max_future_skew_seconds))
        or (stk_age is not None and stk_age < -float(max_future_skew_seconds))
    )

    strict_reasons = []
    if not idx_strict_ok:
        strict_reasons.append(f"指数:{idx_strict_msg}")
    if not stk_strict_ok:
        strict_reasons.append(f"个股:{stk_strict_msg}")
    if skew_sec is None:
        strict_reasons.append("缺少时间戳无法核验同步差")
    elif skew_sec > 15.0:
        strict_reasons.append(f"指数与个股源时间差 {skew_sec:.1f}s > 15s")

    wide_reasons = []
    if not idx_strict_ok:
        wide_reasons.append(f"指数:{idx_strict_msg}")
    if not stk_wide_ok:
        wide_reasons.append(f"个股:{stk_wide_msg}")
    if skew_sec is None:
        wide_reasons.append("缺少时间戳无法核验同步差")
    elif skew_sec > 45.0:
        wide_reasons.append(f"指数与个股源时间差 {skew_sec:.1f}s > 45s")

    return {
        "strict_ok": len(strict_reasons) == 0,
        "strict_reason": "；".join(strict_reasons) if strict_reasons else "ok",
        "wide_ok": len(wide_reasons) == 0,
        "wide_reason": "；".join(wide_reasons) if wide_reasons else "ok",
        "clock_anomaly": clock_anomaly,
        "idx_age_sec": idx_age,
        "stk_age_sec": stk_age,
        "skew_sec": skew_sec,
        "idx_quote_time": idx_dt.strftime("%H:%M:%S") if idx_dt else "",
        "stk_quote_time": stk_dt.strftime("%H:%M:%S") if stk_dt else "",
    }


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


_QUOTE_DIAG_LOCK = threading.Lock()
_QUOTE_DIAG: dict[str, dict] = {
    "index": {
        "scope": "index",
        "label": "上证指数行情",
        "status": "uninitialized",
        "category": "",
        "source": "腾讯行情(qt.gtimg.cn)",
        "request_time": "",
        "last_success_time": "",
        "last_error_time": "",
        "last_error_code": "",
        "retry_status": "待首次获取",
        "summary": "尚未发起指数行情请求",
        "consecutive_failures": 0,
    },
    "stock": {
        "scope": "stock",
        "label": "个股实时行情",
        "status": "uninitialized",
        "category": "",
        "source": "腾讯行情(qt.gtimg.cn)",
        "request_time": "",
        "last_success_time": "",
        "last_error_time": "",
        "last_error_code": "",
        "retry_status": "待首次获取",
        "summary": "尚未发起个股行情请求",
        "consecutive_failures": 0,
        "live_count": 0,
        "fallback_count": 0,
        "demo_fallback_count": 0,
    },
    "m1": {
        "scope": "m1",
        "label": "分钟K线行情",
        "status": "uninitialized",
        "category": "",
        "source": "腾讯分钟线(ifzq.gtimg.cn)",
        "request_time": "",
        "last_success_time": "",
        "last_error_time": "",
        "last_error_code": "",
        "retry_status": "待首次获取",
        "summary": "尚未发起分钟K线请求",
        "consecutive_failures": 0,
    },
}


def _classify_quote_exception(exc: Exception) -> str:
    msg = f"{type(exc).__name__} {exc}".upper()
    for code in (
        "PROXY_ERROR",
        "SOURCE_UNREACHABLE",
        "TIMEOUT",
        "UPSTREAM_HTTP",
        "BAD_FORMAT",
        "INVALID_RESPONSE",
        "RATE_LIMIT",
        "NETWORK_ERROR",
    ):
        if code in msg:
            return code
    if "HTTP " in msg:
        return "UPSTREAM_HTTP"
    return "NETWORK_ERROR"


def _is_market_closed_now(now_bj: dt.datetime | None = None) -> bool:
    from . import db as _db
    now = now_bj or now_beijing()
    if not _db.is_valid_cn_trading_date(now.date().isoformat()):
        return True
    hm = (now.hour, now.minute)
    return not ((9, 15) <= hm <= (11, 30) or (13, 0) <= hm <= (15, 0))


def _record_quote_diag(
    scope: str,
    *,
    ok: bool,
    source: str = "",
    category: str = "",
    summary: str = "",
    retry_status: str = "",
    live_count: int | None = None,
    fallback_count: int | None = None,
    demo_fallback_count: int | None = None,
) -> dict:
    now = now_beijing()
    now_s = now.strftime("%Y-%m-%d %H:%M:%S")
    closed = _is_market_closed_now(now)
    with _QUOTE_DIAG_LOCK:
        st = _QUOTE_DIAG.setdefault(scope, {
            "scope": scope, "label": scope, "status": "uninitialized", "category": "",
            "source": source or "腾讯行情", "request_time": "", "last_success_time": "",
            "last_error_time": "", "last_error_code": "", "retry_status": "",
            "summary": "", "consecutive_failures": 0,
        })
        st["request_time"] = now_s
        if source:
            st["source"] = source
        if live_count is not None:
            st["live_count"] = int(live_count)
        if fallback_count is not None:
            st["fallback_count"] = int(fallback_count)
        if demo_fallback_count is not None:
            st["demo_fallback_count"] = int(demo_fallback_count)
        if ok:
            st["last_success_time"] = now_s
            st["consecutive_failures"] = 0
            st["last_error_code"] = ""
            if closed:
                st["status"] = "market_closed"
                st["category"] = category or "MARKET_CLOSED"
                st["retry_status"] = "休市期间按最近收盘快照展示"
                st["summary"] = summary or "正常休市：已获取最新真实收盘快照（不用于盘中实时信号）"
            else:
                st["status"] = "ok"
                st["category"] = category or "OK"
                st["retry_status"] = "正常"
                st["summary"] = summary or "行情通道正常"
        else:
            st["last_error_time"] = now_s
            st["consecutive_failures"] = int(st.get("consecutive_failures") or 0) + 1
            st["last_error_code"] = category or "NETWORK_ERROR"
            st["category"] = category or "NETWORK_ERROR"
            st["status"] = "error" if st["consecutive_failures"] >= 2 else "degraded"
            st["retry_status"] = retry_status or "等待下轮自动重试"
            st["summary"] = summary or st["last_error_code"]
        return dict(st)


def get_quote_diagnostics() -> dict:
    """Return separated index / stock / m1 quote health plus sanitized network host diagnostics."""
    from . import net as _net
    with _QUOTE_DIAG_LOCK:
        idx = dict(_QUOTE_DIAG["index"])
        stk = dict(_QUOTE_DIAG["stock"])
        m1 = dict(_QUOTE_DIAG["m1"])
    # Overall status MUST NOT report 'ok' when stock quotes are failing even if index succeeded!
    states = [idx["status"], stk["status"]]
    if "error" in states:
        overall = "error"
    elif "degraded" in states or m1["status"] in ("error", "degraded"):
        overall = "degraded"
    elif all(s == "uninitialized" for s in states):
        overall = "uninitialized"
    elif any(s == "market_closed" for s in states):
        overall = "market_closed"
    else:
        overall = "ok"
    return {
        "overall_status": overall,
        "market_closed_now": _is_market_closed_now(),
        "index": idx,
        "stock": stk,
        "m1": m1,
        "hosts": _net.get_network_diagnostics(),
    }


def valid_snapshot(url, body):
    """Validate Tencent qt.gtimg.cn structural & field integrity ONLY.

    NOTE (v1.10.4.6): Do NOT reject weekends, holidays, pre-market, lunch break (11:30 stamp),
    or suspended stocks (>60s without ticks) as INVALID_RESPONSE! Doing so caused red false-positive
    '响应校验失败' floods and forced stock views onto offline/demo fallback. Live trading freshness
    is strictly enforced downstream by `is_quote_fresh_for_live()`.
    """
    requested = {s.strip() for s in url.split("q=")[-1].split(",") if s.strip()}
    if not requested or not body:
        return False
    for line in body.splitlines():
        symbol, sep, raw = line.partition('="')
        if not sep:
            continue
        sym_clean = symbol.strip()
        if sym_clean.startswith("v_"):
            sym_clean = sym_clean[2:]
        if sym_clean not in requested:
            continue
        fields = raw.rstrip('";\r\n ').split("~")
        if len(fields) < 46 or fields[2] != sym_clean[-6:]:
            continue
        px = _parse_optional_float(fields[3])
        prev_c = _parse_optional_float(fields[4])
        if (px is None or px < 0) and (prev_c is None or prev_c <= 0):
            continue
        ts = parse_quote_timestamp_bj(fields[30])
        if ts is not None:
            return True
    return False


def _http_get(
    url: str,
    timeout: float = 8.0,
    encoding: str = "utf-8",
    referer: str = "https://gu.qq.com/",
    route_group: str = "domestic",
) -> str:
    return smart_get(
        url,
        headers={"Referer": referer},
        validator=(lambda body: valid_snapshot(url, body)) if "qt.gtimg.cn/q=" in url else None,
        timeout=timeout,
        encoding=encoding,
        route_group=route_group,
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
    # Legacy compatibility for test fixtures. External data requires explicit import.
    return []


def resolve_data_dir() -> tuple[str, bool]:
    return LOCAL_DATA_DIR, bool(glob.glob(os.path.join(LOCAL_DATA_DIR, "*.csv")))


def list_local_stock_codes() -> list[str]:
    """返回本地已缓存日线 CSV 的 6 位股票代码列表（自动排除指数与非 6 位文件）"""
    data_dir, _ = resolve_data_dir()
    codes: list[str] = []
    if os.path.isdir(data_dir):
        for p in glob.glob(os.path.join(data_dir, "*.csv")):
            stem = os.path.splitext(os.path.basename(p))[0].strip()
            if len(stem) == 6 and stem.isdigit():
                codes.append(stem)
    return sorted(set(codes))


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
        fnames = list(reader.fieldnames or [])
        legacy_src, legacy_qfq_suspected = identify_legacy_csv_source(path, fieldnames=fnames)
        for r in reader:
            try:
                d_str = str(r.get("date") or r.get("日期") or "").strip()[:10]
                o = float(r.get("open") or r.get("开盘") or 0)
                h = float(r.get("high") or r.get("最高") or 0)
                l = float(r.get("low") or r.get("最低") or 0)
                c = float(r.get("close") or r.get("收盘") or 0)
                v = float(r.get("volume") or r.get("成交量") or 0)
                raw_a = _parse_optional_float(r.get("amount") if "amount" in r else r.get("成交额"))
                est_flag = str(r.get("amount_estimated") or "").strip().lower() in ("1", "true", "yes")
                a = round(raw_a, 2) if (raw_a is not None and raw_a > 0 and not est_flag) else None
                raw_t = _parse_optional_float(r.get("turnover") if "turnover" in r else r.get("换手率"))
                t = round(raw_t, 2) if (raw_t is not None and raw_t > 0) else None

                # v1.10.4.4/v1.10.4.5 Item 1: Missing price_basis MUST be marked 'unknown', NEVER defaulted to 'raw_unadjusted'!
                raw_basis = str(r.get("price_basis") or r.get("adjust") or "").strip()
                p_basis = normalize_price_basis(raw_basis, default=PRICE_BASIS_UNKNOWN)

                row_src = str(r.get("source") or "").strip()
                if not row_src:
                    if p_basis == PRICE_BASIS_UNKNOWN:
                        row_src = legacy_src
                    elif p_basis == PRICE_BASIS_RAW:
                        # Bare raw_unadjusted label with NO source column (e.g. v1.10.4.3 default) MUST NOT be trusted!
                        row_src = "unverified_csv_raw_label"
                    else:
                        row_src = "local_csv"
                # If explicit source wasn't accompanied by price_basis, keep p_basis=unknown unless source is explicitly qfq
                if p_basis == PRICE_BASIS_UNKNOWN and row_src in ("tencent_day_qfq",):
                    p_basis = PRICE_BASIS_QFQ

                raw_cc = str(r.get("confirmed_close") or "").strip().lower()
                if raw_cc in ("1", "true", "yes"):
                    conf_close: bool | None = True
                elif raw_cc in ("0", "false", "no"):
                    conf_close = False
                else:
                    conf_close = None

                prov_ok = bool(p_basis == PRICE_BASIS_RAW and row_src in VERIFIED_RAW_SOURCES and conf_close is not None)
                if d_str and c > 0 and v >= 0:
                    bar_obj = {
                        "date": d_str,
                        "open": round(o, 2),
                        "high": round(h, 2),
                        "low": round(l, 2),
                        "close": round(c, 2),
                        "volume": int(v),
                        "amount": a,
                        "amount_estimated": a is None,
                        "turnover": t,
                        "price_basis": p_basis,
                        "source": row_src,
                        "confirmed_close": conf_close,
                        "basis_provenance_verified": prov_ok,
                        "basis_audit_status": "verified_raw" if prov_ok else "pending_audit_unverified_basis",
                    }
                    if p_basis == PRICE_BASIS_UNKNOWN and legacy_qfq_suspected:
                        bar_obj["legacy_qfq_suspected"] = True
                    bars.append(bar_obj)
            except Exception:
                continue
    bars.sort(key=lambda x: x["date"])
    return bars


def _read_raw_daily_cache(code: str, limit: int = 200) -> list[dict]:
    """Read confirmed raw_unadjusted daily bars ONLY if traceable source + confirmed_close provenance passes!
    - Checks `raw_daily_cache_verified/{code}.csv` first, then `raw_daily_cache/{code}.csv`.
    - Any v1.10.4.3 / untrusted cache file lacking verified raw source provenance is NEVER trusted (and NEVER deleted/overwritten!).
    """
    for p in (_raw_daily_cache_verified_path(code), _raw_daily_cache_path(code)):
        if not os.path.isfile(p):
            continue
        bars = _read_csv_bars(p)
        if not bars:
            continue
        prov = assess_bars_raw_provenance(bars, require_confirmed_close=True)
        if prov["verified"]:
            return bars[-limit:]
    return []


def _save_raw_daily_cache(code: str, bars: list[dict]) -> str | None:
    """Persist confirmed raw_unadjusted daily bars into independent raw cache (NEVER overwrites legacy CSVs or unverified caches!).

    - Strictly requires BOTH `price_basis == raw_unadjusted` AND `source in VERIFIED_RAW_SOURCES` (NEVER fabricates a raw source!).
    - If `raw_daily_cache/{code}.csv` already exists and fails provenance verification (e.g. a v1.10.4.3 unverified cache),
      preserves that file bit-for-bit untouched and writes verified bars into `raw_daily_cache_verified/{code}.csv` instead!
    """
    if not bars:
        return None
    raw_only = [
        dict(b, price_basis=PRICE_BASIS_RAW)
        for b in bars
        if normalize_price_basis(str(b.get("price_basis") or ""), default=PRICE_BASIS_UNKNOWN) == PRICE_BASIS_RAW
        and str(b.get("source") or "").strip() in VERIFIED_RAW_SOURCES
        and float(b.get("close") or 0) > 0
    ]
    if not raw_only:
        return None
    p = _raw_daily_cache_path(code)
    if os.path.isfile(p):
        existing_bars = _read_csv_bars(p)
        if existing_bars and not assess_bars_raw_provenance(existing_bars, require_confirmed_close=True)["verified"]:
            # Preserve unverified legacy cache file verbatim; write verified bars to secondary verified cache!
            p = _raw_daily_cache_verified_path(code)
    _save_bars_csv(p, raw_only)
    return p


def audit_market_data_caches(data_dir: str | None = None) -> dict:
    """v1.10.4.5 Item 1: Non-destructively audit local CSVs & raw caches for unverified `raw_unadjusted` labels.
    NEVER modifies, overwrites, or deletes any file on disk!
    """
    dirs_to_scan: list[tuple[str, str]] = []
    if data_dir:
        dirs_to_scan.append(("data_dir", data_dir))
    else:
        resolved, _ = resolve_data_dir()
        if resolved:
            dirs_to_scan.append(("data_dir", resolved))
    dirs_to_scan.append(("raw_daily_cache", _raw_daily_cache_dir()))
    dirs_to_scan.append(("raw_daily_cache_verified", _raw_daily_cache_verified_dir()))

    verified_files: list[dict] = []
    pending_audit_raw_label_files: list[dict] = []
    legacy_unknown_files: list[dict] = []
    qfq_or_other_files: list[dict] = []

    seen_paths: set[str] = set()
    for bucket, dpath in dirs_to_scan:
        if not dpath or not os.path.isdir(dpath):
            continue
        for fname in sorted(os.listdir(dpath)):
            if not fname.lower().endswith(".csv"):
                continue
            fpath = os.path.abspath(os.path.join(dpath, fname))
            if fpath in seen_paths:
                continue
            seen_paths.add(fpath)
            bars = _read_csv_bars(fpath)
            if not bars:
                continue
            prov = assess_bars_raw_provenance(bars, require_confirmed_close=True)
            entry = {
                "bucket": bucket,
                "path": fpath,
                "rows": len(bars),
                "price_basis": prov["price_basis"],
                "status": prov["status"],
                "verified_sources": prov["verified_sources"],
                "unverified_sources": prov["unverified_sources"],
                "reason": prov["reason"],
            }
            if prov["verified"]:
                verified_files.append(entry)
            elif prov["status"] == "unverified_basis_source":
                pending_audit_raw_label_files.append(entry)
            elif prov["price_basis"] == PRICE_BASIS_UNKNOWN:
                legacy_unknown_files.append(entry)
            else:
                qfq_or_other_files.append(entry)

    return {
        "verified_count": len(verified_files),
        "pending_audit_raw_label_count": len(pending_audit_raw_label_files),
        "legacy_unknown_count": len(legacy_unknown_files),
        "qfq_or_other_count": len(qfq_or_other_files),
        "verified_files": verified_files,
        "pending_audit_raw_label_files": pending_audit_raw_label_files,
        "legacy_unknown_files": legacy_unknown_files,
        "qfq_or_other_files": qfq_or_other_files,
    }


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


def fetch_tencent_index_quote() -> dict | None:
    """获取上证指数实时盘中快照（sh000001），含完整北京时间时间戳"""
    url = "https://qt.gtimg.cn/q=sh000001"
    try:
        txt = _http_get(url, timeout=4.5, encoding="gbk")
        for line in txt.strip().splitlines():
            if '="' not in line:
                continue
            body = line.split('="', 1)[1].rstrip('";')
            parts = body.split("~")
            if len(parts) < 38:
                continue
            price = _parse_optional_float(parts[3]) or 0.0
            prev_close = _parse_optional_float(parts[4]) or 0.0
            open_p = _parse_optional_float(parts[5]) or price
            high_p = _parse_optional_float(parts[33]) or price
            low_p = _parse_optional_float(parts[34]) or price
            vol_hand = _parse_optional_float(parts[6]) or 0.0
            amt_wan = _parse_optional_float(parts[37]) or 0.0
            if price > 500:
                _record_quote_diag(
                    "index",
                    ok=True,
                    source="腾讯行情(qt.gtimg.cn)",
                    summary=f"上证指数 {price:.2f}（时间 {parts[30] if len(parts) > 30 else ''}）",
                )
                return {
                    "code": "000001",
                    "name": parts[1] or "上证指数",
                    "price": round(price, 2),
                    "prev_close": round(prev_close, 2),
                    "open": round(open_p, 2),
                    "high": round(high_p, 2),
                    "low": round(low_p, 2),
                    "volume": int(vol_hand * 100),
                    "amount": round(amt_wan * 10000.0, 2) if amt_wan > 0 else None,
                    "is_live": True,
                    "is_demo": False,
                    "time": parts[30] if len(parts) > 30 else "",
                }
        _record_quote_diag(
            "index",
            ok=False,
            source="腾讯行情(qt.gtimg.cn)",
            category="INVALID_RESPONSE",
            summary="上证指数快照缺少有效价格字段",
        )
    except Exception as exc:
        _record_quote_diag(
            "index",
            ok=False,
            source="腾讯行情(qt.gtimg.cn)",
            category=_classify_quote_exception(exc),
            summary=f"上证指数获取失败({_classify_quote_exception(exc)})",
        )
    return None


def fetch_tencent_index_bars(count: int = 140, bypass_cache: bool = False) -> list[dict]:
    if not bypass_cache:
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
                            "amount": round(amt_wan * 10000.0, 2) if (amt_wan and amt_wan > 0) else None,
                            "amount_estimated": not (amt_wan and amt_wan > 0),
                            "turnover": round(turn, 2) if (turn and turn > 0) else None,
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
                    "amount": None,
                    "amount_estimated": True,
                    "turnover": None,
                }
                for x in arr
                if x.get("day")
            ]
            if len(bars) >= 60:
                return _cache_set("idx_sh000001", bars)
    except Exception:
        pass
    return []


def _summarize_index_close(bars: list[dict]) -> dict | None:
    if not bars or len(bars) < 60:
        return None
    closes = [float(b["close"]) for b in bars]
    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else last
    ma20 = round(sum(closes[-20:]) / 20.0, 2)
    ma60 = round(sum(closes[-60:]) / 60.0, 2)
    chg_pct = round((last["close"] / prev["close"] - 1.0) * 100.0, 2) if prev["close"] > 0 else 0.0
    ok20 = last["close"] >= ma20
    ok60 = last["close"] >= ma60
    if ok20 and ok60:
        level, light, ma_rel = "green", "绿灯", "站上MA20与MA60"
    elif ok20:
        level, light, ma_rel = "yellow", "黄灯", "站上MA20但压在MA60下方"
    elif ok60:
        level, light, ma_rel = "yellow", "黄灯", "跌破MA20但守住MA60"
    else:
        level, light, ma_rel = "red", "红灯", "跌破MA20与MA60"
    return {
        "date": last["date"],
        "close": round(float(last["close"]), 2),
        "chg_pct": chg_pct,
        "ma20": ma20,
        "ma60": ma60,
        "ok20": ok20,
        "ok60": ok60,
        "level": level,
        "light": light,
        "ma_relation": ma_rel,
        "is_confirmed": True,
    }


def load_index_bars_with_status(
    now_bj: dt.datetime | None = None,
    allow_live_fetch: bool = True,
    max_stale_seconds: int = 300,
    require_afternoon_fresh: bool = False,
    live_index_quote: dict | None = None,
) -> tuple[list[dict], bool, dict]:
    """加载上证指数日线并严格区分新鲜度状态，同时附带上一完整交易日确认收盘摘要(prev_close_summary)：
    freshness:
      - 'confirmed_close': 已确认最近完整交易日收盘数据
      - 'intraday_live': 交易日盘中实时快照合并（当日只计入一次，15:00前不算收盘确认）
      - 'prev_close': 仅含前一交易日收盘（盘中实时未拉通时不可当作当日站稳均线证明）
      - 'stale': 本地缓存日期落后于最近应有收盘交易日，且在线刷新失败
      - 'demo': 本地与在线均失败，仅离线演示数据（严禁参与实盘判定）
    """
    now_dt = now_bj or now_beijing()
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=BJ_TZ)
    fetched_at_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    today_d = now_dt.date()
    today_str = today_d.isoformat()
    today_is_trading = is_valid_cn_trading_date(today_str)
    hm = now_dt.hour * 60 + now_dt.minute
    is_intraday_window = today_is_trading and (9 * 60 + 15 <= hm < 15 * 60 + 5)
    is_post_close_today = today_is_trading and (hm >= 15 * 60 + 5)

    # Expected latest finalized trading close date
    if is_post_close_today:
        expected_close_date = today_d
    elif today_is_trading:
        expected_close_date = latest_cn_trading_date(today_d, include_today=False)
    else:
        expected_close_date = latest_cn_trading_date(today_d, include_today=True)
    expected_close_str = expected_close_date.isoformat()

    bars: list[dict] = []
    source = "none"
    for p in (
        INDEX_CSV,
    ):
        if os.path.exists(p):
            cand = _read_csv_bars(p)
            if len(cand) >= 60 and cand[-1]["close"] > 500:
                bars = cand
                source = "local_csv"
                break

    finalized_idx_date = str(get_meta("index_finalized_date", "") or "")

    need_online = not bars
    if bars:
        last_d = bars[-1]["date"]
        if last_d < expected_close_str:
            need_online = True
        elif is_post_close_today and last_d == today_str and finalized_idx_date != today_str:
            need_online = True

    if need_online and allow_live_fetch:
        live_bars = fetch_tencent_index_bars(140, bypass_cache=is_post_close_today)
        if live_bars and len(live_bars) >= 60 and live_bars[-1]["close"] > 500:
            bars = live_bars
            source = "online_daily"
            try:
                _save_bars_csv(INDEX_CSV, live_bars)
                if is_post_close_today and live_bars[-1]["date"] == today_str:
                    set_meta("index_finalized_date", today_str)
                    finalized_idx_date = today_str
            except Exception:
                pass

    if not bars:
        return (
            _generate_demo_index(120),
            True,
            {
                "freshness": "demo",
                "is_confirmed": False,
                "is_intraday": False,
                "expected_close_date": expected_close_str,
                "actual_date": "",
                "quote_time": "",
                "fetched_at": fetched_at_str,
                "source": "demo",
                "prev_close_summary": None,
                "reason": "本地与在线上证指数均不可用，当前仅演示数据（禁止实盘开新仓）",
            },
        )

    hist_bars = [b for b in bars if b["date"] < today_str]
    today_bar_in_csv = next((b for b in bars if b["date"] == today_str), None)
    prev_expected_d = latest_cn_trading_date(today_d, include_today=not today_is_trading).isoformat()
    prev_summary = (
        _summarize_index_close(hist_bars)
        if (hist_bars and len(hist_bars) >= 60 and hist_bars[-1]["date"] >= prev_expected_d)
        else None
    )

    # Case 1: Trading day intraday (09:15 - 15:05) -> merge live quote ONCE on top of prior closes
    if is_intraday_window:
        iq = live_index_quote
        if iq is None and allow_live_fetch:
            iq = fetch_tencent_index_quote()
        if iq is not None:
            q_ok, q_reason = is_quote_fresh_for_live(
                iq,
                now_bj=now_dt,
                max_stale_seconds=max_stale_seconds,
                require_afternoon_fresh=require_afternoon_fresh,
            )
            if q_ok and len(hist_bars) >= 59 and hist_bars[-1]["date"] >= expected_close_str:
                merged_bars = hist_bars + [
                    {
                        "date": today_str,
                        "open": float(iq.get("open") or iq["price"]),
                        "high": float(iq.get("high") or iq["price"]),
                        "low": float(iq.get("low") or iq["price"]),
                        "close": float(iq["price"]),
                        "volume": float(iq.get("volume") or 0.0),
                        "amount": iq.get("amount"),
                        "amount_estimated": iq.get("amount") is None,
                        "turnover": None,
                    }
                ]
                return (
                    merged_bars,
                    False,
                    {
                        "freshness": "intraday_live",
                        "is_confirmed": False,
                        "is_intraday": True,
                        "expected_close_date": expected_close_str,
                        "actual_date": today_str,
                        "quote_time": iq.get("time", ""),
                        "fetched_at": fetched_at_str,
                        "source": "live_quote",
                        "live_quote": iq,
                        "prev_close_summary": prev_summary,
                        "reason": "当日盘中实时指数（仅作盘中观察，最终需以 15:00 后收盘确认为准）",
                    },
                )
            else:
                # Explicitly record why live quote was rejected (e.g. 13:02 still showing 11:29)
                reject_note = q_reason
        else:
            reject_note = "盘中实时指数未获取"

        if hist_bars and hist_bars[-1]["date"] >= expected_close_str:
            return (
                hist_bars,
                False,
                {
                    "freshness": "prev_close",
                    "is_confirmed": False,
                    "is_intraday": False,
                    "expected_close_date": expected_close_str,
                    "actual_date": hist_bars[-1]["date"],
                    "quote_time": (iq or {}).get("time", ""),
                    "fetched_at": fetched_at_str,
                    "source": source,
                    "prev_close_summary": prev_summary,
                    "reason": f"{reject_note}，当前仅为上一交易日({hist_bars[-1]['date']})收盘，不可作为当日开仓依据",
                },
            )
        return (
            bars,
            False,
            {
                "freshness": "stale",
                "is_confirmed": False,
                "is_intraday": False,
                "expected_close_date": expected_close_str,
                "actual_date": bars[-1]["date"],
                "quote_time": "",
                "fetched_at": fetched_at_str,
                "source": source,
                "prev_close_summary": prev_summary,
                "reason": f"上证指数缓存过期（停留在 {bars[-1]['date']}，应至少更新至 {expected_close_str}）",
            },
        )

    # Case 2: Post-close on a trading day (>= 15:05)
    if is_post_close_today:
        if today_bar_in_csv and (source == "online_daily" or finalized_idx_date == today_str):
            return (
                bars,
                False,
                {
                    "freshness": "confirmed_close",
                    "is_confirmed": True,
                    "is_intraday": False,
                    "expected_close_date": expected_close_str,
                    "actual_date": today_str,
                    "quote_time": f"{today_str} 15:00:00",
                    "fetched_at": fetched_at_str,
                    "source": source,
                    "prev_close_summary": prev_summary,
                    "reason": f"已确认当日({today_str})收盘指数",
                },
            )
        if allow_live_fetch:
            iq = live_index_quote or fetch_tencent_index_quote()
            q_ok, _ = is_quote_fresh_for_live(iq, now_bj=now_dt, allow_post_close=True)
            if q_ok and iq and len(hist_bars) >= 59 and hist_bars[-1]["date"] >= latest_cn_trading_date(today_d, include_today=False).isoformat():
                merged_bars = hist_bars + [
                    {
                        "date": today_str,
                        "open": iq["open"],
                        "high": iq["high"],
                        "low": iq["low"],
                        "close": iq["price"],
                        "volume": iq["volume"],
                        "amount": iq["amount"],
                        "amount_estimated": iq["amount"] is None,
                        "turnover": None,
                    }
                ]
                return (
                    merged_bars,
                    False,
                    {
                        "freshness": "confirmed_close",
                        "is_confirmed": True,
                        "is_intraday": False,
                        "expected_close_date": expected_close_str,
                        "actual_date": today_str,
                        "quote_time": iq.get("time", ""),
                        "fetched_at": fetched_at_str,
                        "source": "live_post_close",
                        "prev_close_summary": prev_summary,
                        "reason": f"已确认当日({today_str})收盘后指数快照",
                    },
                )
        return (
            bars,
            False,
            {
                "freshness": "stale",
                "is_confirmed": False,
                "is_intraday": False,
                "expected_close_date": expected_close_str,
                "actual_date": bars[-1]["date"],
                "quote_time": "",
                "fetched_at": fetched_at_str,
                "source": source,
                "prev_close_summary": prev_summary,
                "reason": f"尚未获取到今日({today_str})收盘后确认指数（本地仅至 {bars[-1]['date']}）",
            },
        )

    # Case 3: Non-trading day or pre-open (< 09:15 on trading day)
    final_bars = hist_bars if (today_is_trading and len(hist_bars) >= 60) else bars
    if final_bars and final_bars[-1]["date"] >= expected_close_str:
        conf_summary = _summarize_index_close(final_bars)
        return (
            final_bars,
            False,
            {
                "freshness": "confirmed_close",
                "is_confirmed": True,
                "is_intraday": False,
                "expected_close_date": expected_close_str,
                "actual_date": final_bars[-1]["date"],
                "quote_time": f"{final_bars[-1]['date']} 15:00:00",
                "fetched_at": fetched_at_str,
                "source": source,
                "prev_close_summary": conf_summary,
                "reason": f"最近完整交易日({final_bars[-1]['date']})确认收盘",
            },
        )
    return (
        final_bars,
        False,
        {
            "freshness": "stale",
            "is_confirmed": False,
            "is_intraday": False,
            "expected_close_date": expected_close_str,
            "actual_date": final_bars[-1]["date"] if final_bars else "",
            "quote_time": "",
            "fetched_at": fetched_at_str,
            "source": source,
            "prev_close_summary": prev_summary,
            "reason": f"上证指数缓存过期（停留在 {final_bars[-1]['date'] if final_bars else '无'}，应更新至 {expected_close_str}）",
        },
    )


def load_index_bars() -> tuple[list[dict], bool]:
    """兼容旧调用签名，返回 (bars, is_demo)"""
    bars, is_demo, _ = load_index_bars_with_status()
    return bars, is_demo


def load_universe_map() -> dict[str, dict]:
    """返回 {code: {code, name, ex, sector}}（自动剔除 B 股与 ST/退市股）"""
    out = {}
    for p in (
        UNIVERSE_CSV,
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
    """读取季度基本面缓存 {code: {ocf, deduct_yoy, deduct_verified, deduct_profit, net_profit_yoy, roe, report_date, sector}}。
    严格遵守 3-B 规则：
    - 仅当 CSV 具备 v2 已核验标记（deduct_verified == '1'）时才读取 deduct_yoy（真实扣非归母净利润同比）。
    - 旧版 CSV（存的是归母净利同比 SJLTZ）绝不可仅改列名沿用，deduct_yoy 一律置 None 并标 deduct_verified=False。
    - 绝不向真实模式混入演示股假数据。
    """
    out = {}
    if os.path.exists(FUNDAMENTALS_CSV):
        with open(FUNDAMENTALS_CSV, "r", encoding="utf-8", errors="ignore") as f:
            reader = csv.DictReader(f)
            fields = set(reader.fieldnames or [])
            has_v2_schema = "deduct_verified" in fields
            for r in reader:
                code = str(r.get("code", "")).zfill(6)
                if not code:
                    continue
                verified = has_v2_schema and str(r.get("deduct_verified") or "").strip() == "1"
                deduct_yoy = _parse_optional_float(r.get("deduct_yoy")) if verified else None
                net_profit_yoy = _parse_optional_float(r.get("net_profit_yoy")) if has_v2_schema else _parse_optional_float(r.get("deduct_yoy"))
                roe_val = _parse_optional_float(r.get("roe")) if "roe" in fields else _parse_optional_float(r.get("pe"))
                out[code] = {
                    "ocf": _parse_optional_float(r.get("ocf")),
                    "deduct_yoy": deduct_yoy,
                    "deduct_verified": verified,
                    "deduct_profit": _parse_optional_float(r.get("deduct_profit")) if has_v2_schema else None,
                    "net_profit_yoy": net_profit_yoy,
                    "roe": roe_val,
                    "report_date": (r.get("report_date") or "").strip(),
                    "sector": (r.get("sector") or "").strip() or "沪深主板",
                }
        return out
    if is_demo_mode():
        for s in DEMO_STOCKS:
            out[s["code"]] = {
                "ocf": s["ocf"],
                "deduct_yoy": s["deduct_yoy"],
                "deduct_verified": True,
                "deduct_profit": None,
                "net_profit_yoy": s["deduct_yoy"],
                "roe": 15.0,
                "report_date": "演示样例",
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
        if not TEST:
            store.verify()
        else:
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
                if len(parts) < 46 or parts[2] not in chunk:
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



def local_holding_bars(code, limit=45):
    """Risk evaluation must not wait for remote fallback or synthetic chart data."""
    path = os.path.join(LOCAL_DATA_DIR, f"{code}.csv")
    return _read_csv_bars(path)[-limit:] if os.path.isfile(path) else []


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


# v1.10.5 §8.4-1: network-free counters, asserted by tests that the cache-only path never touches remote sources.
CACHE_ONLY_STATS: dict[str, int] = {"calls": 0, "hits": 0, "misses": 0}


def load_stock_bars_cache_only(code: str, limit: int = 160) -> tuple[list[dict], bool]:
    """v1.10.5 §8.4-1: TRUE cache-only daily loader (local CSV only, never Tencent/Sina, never demo).

    Returns ``(bars, missing)``. ``missing=True`` means no usable local file exists; callers must then
    enqueue the rate-limited async backfill instead of blocking the monitoring thread on a network call.
    """
    c = str(code).zfill(6)
    CACHE_ONLY_STATS["calls"] += 1
    data_dir, has_real = resolve_data_dir()
    if has_real:
        p = os.path.join(data_dir, f"{c}.csv")
        if os.path.exists(p):
            bars = _read_csv_bars(p)
            if bars:
                CACHE_ONLY_STATS["hits"] += 1
                return bars[-limit:], False
    CACHE_ONLY_STATS["misses"] += 1
    return [], True


_FORECAST_DAILY_REFRESH_TS: dict[str, float] = {}
_FORECAST_DAILY_REFRESH_COOLDOWN_SEC = 180.0


def validate_price_basis_compatibility(
    local_bars: list[dict],
    remote_bars: list[dict],
    *,
    required_basis: str = PRICE_BASIS_RAW,
) -> dict:
    """v1.10.4.3 Item 2: Strict raw vs adjusted price-basis & ex-dividend/recalc check.

    - FORBIDS treating overlapping close diff <= 2.5% as proof of identical adjustment basis.
    - Rejects any explicit qfq/hfq/mixed basis when raw_unadjusted is required (even if overlap diff is 0.0%).
    - Rejects overlapping historical price divergence > 0.1% (and > 0.015 CNY), flagging potential
      ex-dividend / split / historical price recalculation instead of silently merging.
    """
    local_basis = infer_bars_price_basis(local_bars, default=PRICE_BASIS_UNKNOWN)
    remote_basis = infer_bars_price_basis(remote_bars, default=PRICE_BASIS_UNKNOWN)

    if local_basis == "mixed_basis" or remote_basis == "mixed_basis":
        return {
            "compatible": False,
            "status": "basis_mismatch",
            "local_basis": local_basis,
            "remote_basis": remote_basis,
            "corporate_action_detected": False,
            "max_rel_diff": None,
            "overlap_count": 0,
            "reason": f"行情序列内部混用多种复权口径(local={local_basis}, remote={remote_basis})，拒绝使用",
        }

    if required_basis == PRICE_BASIS_RAW:
        if remote_basis in (PRICE_BASIS_QFQ, PRICE_BASIS_HFQ):
            return {
                "compatible": False,
                "status": "basis_mismatch",
                "local_basis": local_basis,
                "remote_basis": remote_basis,
                "corporate_action_detected": False,
                "max_rel_diff": None,
                "overlap_count": 0,
                "reason": f"远端日线为复权口径({remote_basis})，严禁混入原始未复权({PRICE_BASIS_RAW})预测与核验链路",
            }
        if local_basis in (PRICE_BASIS_QFQ, PRICE_BASIS_HFQ):
            return {
                "compatible": False,
                "status": "basis_mismatch",
                "local_basis": local_basis,
                "remote_basis": remote_basis,
                "corporate_action_detected": False,
                "max_rel_diff": None,
                "overlap_count": 0,
                "reason": f"本地日线为复权口径({local_basis})，与原始未复权({PRICE_BASIS_RAW})要求冲突",
            }

    if (
        local_basis != PRICE_BASIS_UNKNOWN
        and remote_basis != PRICE_BASIS_UNKNOWN
        and local_basis != remote_basis
    ):
        return {
            "compatible": False,
            "status": "basis_mismatch",
            "local_basis": local_basis,
            "remote_basis": remote_basis,
            "corporate_action_detected": False,
            "max_rel_diff": None,
            "overlap_count": 0,
            "reason": f"本地口径({local_basis})与远端口径({remote_basis})不一致，拒绝混用",
        }

    if not local_bars or not remote_bars:
        return {
            "compatible": True,
            "status": "ok",
            "local_basis": local_basis,
            "remote_basis": remote_basis,
            "corporate_action_detected": False,
            "max_rel_diff": 0.0,
            "overlap_count": 0,
            "reason": "",
        }

    l_map = {
        str(b.get("date") or "")[:10]: (float(b.get("open") or 0), float(b.get("close") or 0))
        for b in local_bars[-60:]
        if float(b.get("close") or 0) > 0
    }
    overlaps: list[tuple[str, float, float, float]] = []
    for rb in remote_bars[-60:]:
        d = str(rb.get("date") or "")[:10]
        rc = float(rb.get("close") or 0)
        ro = float(rb.get("open") or 0)
        if d in l_map and rc > 0:
            lo, lc = l_map[d]
            rel_c = abs(rc / lc - 1.0)
            abs_c = abs(rc - lc)
            rel_o = abs(ro / lo - 1.0) if (lo > 0 and ro > 0) else 0.0
            abs_o = abs(ro - lo) if (lo > 0 and ro > 0) else 0.0
            overlaps.append((d, max(rel_c, rel_o), max(abs_c, abs_o), rc / lc))

    if not overlaps:
        return {
            "compatible": True,
            "status": "ok",
            "local_basis": local_basis,
            "remote_basis": remote_basis,
            "corporate_action_detected": False,
            "max_rel_diff": 0.0,
            "overlap_count": 0,
            "reason": "",
        }

    max_rel = max(x[1] for x in overlaps)
    diverged = [x for x in overlaps if x[1] > 0.001 and x[2] > 0.015]
    if diverged:
        # Even a 0.2%–2.4% overlap shift (e.g., cash dividend qfq recalc) MUST NOT be silently merged!
        ratios = [x[3] for x in diverged]
        is_recalc_shift = len(diverged) >= 1 and (max(ratios) - min(ratios) <= 0.02 or max_rel >= 0.003)
        return {
            "compatible": False,
            "status": "basis_mismatch",
            "local_basis": local_basis,
            "remote_basis": remote_basis,
            "corporate_action_detected": bool(is_recalc_shift),
            "max_rel_diff": round(max_rel, 6),
            "overlap_count": len(overlaps),
            "diverged_dates": [x[0] for x in diverged[:5]],
            "reason": (
                f"重叠历史日线价格存在偏差(最大{max_rel*100:.2f}%，涉及{len(diverged)}日，"
                f"疑似除权除息重算或复权口径不一致)，严禁静默混用"
            ),
        }

    return {
        "compatible": True,
        "status": "ok",
        "local_basis": local_basis,
        "remote_basis": remote_basis,
        "corporate_action_detected": False,
        "max_rel_diff": round(max_rel, 6),
        "overlap_count": len(overlaps),
        "reason": "",
    }


def _bars_price_basis_compatible(local_bars: list[dict], remote_bars: list[dict]) -> bool:
    """Backward-compatible boolean wrapper around strict validate_price_basis_compatibility()."""
    return bool(validate_price_basis_compatibility(local_bars, remote_bars, required_basis=PRICE_BASIS_RAW)["compatible"])


def load_stock_bars_for_forecast(
    code: str,
    *,
    required_date: str | None = None,
    limit: int = 160,
    allow_remote_refresh: bool = True,
    now_bj: dt.datetime | None = None,
    required_basis: str = PRICE_BASIS_RAW,
    for_verification: bool = False,
) -> dict:
    """P0-2 / v1.10.4.3 / v1.10.4.4 Item 1: Unified raw-price daily-bar loader for ALL forecast & verification entries.

    - Strictly rejects demo bars.
    - Legacy CSVs lacking `price_basis` are tagged `unknown` (NEVER defaulted to `raw_unadjusted`).
    - When local bars have `unknown`, `qfq`, `hfq`, or `mixed_basis` (including legacy Tencent QFQ CSVs):
      1) Checks independent `raw_daily_cache/{code}.csv` first (NEVER overwrites user's legacy CSV!).
      2) Re-fetches confirmed raw unadjusted bars via `fetch_tencent_raw_daily_bars()` and persists ONLY into
         the independent `raw_daily_cache/{code}.csv` with persisted `price_basis`, `source`, `confirmed_close`.
      3) If unavailable, returns `ok=False` with `status='unknown_basis'` or `'basis_mismatch'` (never fakes raw!).
    - Post-close (`>= 15:05`) refresh strictly bypasses pre-close unconfirmed cache.
    """
    from . import db as _db, model_inference as _mi
    c = str(code).zfill(6)
    ref_now = now_bj or now_beijing()
    exp_date = required_date or _mi.expected_latest_completed_trading_day(ref_now)
    today_str = ref_now.date().isoformat()
    allow_today_close = (ref_now.hour, ref_now.minute) >= (15, 5)
    confirmed_phase = "post_close" if allow_today_close else "pre_close"

    def _confirmed_last(blist: list[dict]) -> str:
        ds = [
            str(b.get("date") or "")[:10]
            for b in blist
            if not b.get("is_demo") and b.get("confirmed_close") is not False
            and float(b.get("close") or 0) > 0
            and (str(b.get("date") or "")[:10] < today_str or (str(b.get("date") or "")[:10] == today_str and allow_today_close))
        ]
        return max(ds) if ds else ""

    if allow_remote_refresh:
        bars, is_demo = load_stock_bars(c, limit=limit)
        cache_missing = False
    else:
        # v1.10.5 §8.4-1: hot paths (allow_remote_refresh=False) must NEVER fall through to a synchronous
        # network request inside load_stock_bars(); read local files only.
        bars, cache_missing = load_stock_bars_cache_only(c, limit=limit)
        is_demo = False
    if is_demo or not bars:
        # Even if legacy/default dir has only demo, check if independent raw_daily_cache already exists for this stock
        cached_raw = _read_raw_daily_cache(c, limit=limit)
        if cached_raw:
            bars = cached_raw
            is_demo = False
        elif cache_missing:
            return {
                "ok": False, "fresh": False, "status": "cache_missing", "is_demo": False,
                "data_source_error": False, "source": "cache_only", "last_date": "",
                "expected_date": exp_date, "bars": [], "price_basis": PRICE_BASIS_UNKNOWN,
                "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                "reason": "仅缓存模式：本地无该股日线缓存，已交由限流异步补采（不阻塞监控与风控）",
            }
        else:
            return {
                "ok": False, "fresh": False, "status": "demo_rejected", "is_demo": True,
                "data_source_error": False, "source": "demo", "last_date": "",
                "expected_date": exp_date, "bars": [], "price_basis": PRICE_BASIS_UNKNOWN,
                "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                "reason": "仅存在演示数据或无真实日线，禁止参与预测与评分",
            }

    # v1.10.4.5 Item 1: Verify BOTH price_basis label AND traceable confirmed raw source evidence!
    # NEVER trust a bare `raw_unadjusted` label (e.g. v1.10.4.3 default backfill or local CSV without verified raw source).
    local_prov = assess_bars_raw_provenance(bars)
    local_basis = local_prov["price_basis"]
    local_src = local_prov["primary_source"] or str((bars[-1].get("source") if bars else "") or "local_csv")
    local_ev = local_prov["evidence"]
    legacy_qfq_flag = bool(any(b.get("legacy_qfq_suspected") for b in bars[-5:]))

    if required_basis == PRICE_BASIS_RAW and not local_prov["verified"]:
        # Step 1: Check independent verified raw cache first (never touches user's legacy CSV or unverified cache!)
        cached_raw = _read_raw_daily_cache(c, limit=limit)
        if cached_raw:
            c_prov = assess_bars_raw_provenance(cached_raw, require_confirmed_close=True)
            c_last = _confirmed_last(cached_raw)
            if c_last >= exp_date:
                return {
                    "ok": True, "fresh": True, "status": "fresh", "is_demo": False,
                    "data_source_error": False, "source": "raw_daily_cache",
                    "last_date": c_last, "expected_date": exp_date, "bars": cached_raw,
                    "price_basis": PRICE_BASIS_RAW,
                    "price_basis_source": c_prov["primary_source"],
                    "price_basis_evidence": c_prov["evidence"],
                    "basis_provenance_verified": True,
                    "corporate_action_detected": False,
                    "confirmed_close_phase": confirmed_phase, "legacy_source": local_src,
                    "legacy_qfq_suspected": legacy_qfq_flag, "reason": "",
                }
            # Cached verified raw exists but stale -> use it as raw baseline for refresh below
            bars = cached_raw
            local_prov = c_prov
            local_basis = PRICE_BASIS_RAW
            local_src = c_prov["primary_source"]
            local_ev = c_prov["evidence"]
        else:
            err_status = local_prov["status"] if local_prov["status"] in ("unknown_basis", "unverified_basis_source", "basis_mismatch") else "unknown_basis"
            if not allow_remote_refresh:
                return {
                    "ok": False, "fresh": False, "status": err_status, "is_demo": False,
                    "data_source_error": True, "source": local_src, "last_date": "",
                    "expected_date": exp_date, "bars": [], "price_basis": local_basis,
                    "price_basis_source": "", "price_basis_evidence": "",
                    "basis_provenance_verified": False,
                    "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                    "legacy_qfq_suspected": legacy_qfq_flag,
                    "reason": local_prov["reason"] or (
                        f"本地日线口径或来源未证实({local_basis}，来源 {local_src})，禁止默认当作原始未复权({PRICE_BASIS_RAW})用于预测或核验"
                    ),
                }
            # Step 2: Re-fetch confirmed raw unadjusted bars and store ONLY in independent verified cache!
            _db.yield_if_patrol_active(max_wait=0.02)
            try:
                raw_live = fetch_tencent_raw_daily_bars(c, count=limit, bypass_cache=allow_today_close, now_bj=ref_now)
            except Exception as exc:
                return {
                    "ok": False, "fresh": False, "status": "source_error", "is_demo": False,
                    "data_source_error": True, "source": local_src, "last_date": "",
                    "expected_date": exp_date, "bars": [], "price_basis": local_basis,
                    "price_basis_source": "", "price_basis_evidence": "",
                    "basis_provenance_verified": False,
                    "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                    "legacy_qfq_suspected": legacy_qfq_flag,
                    "reason": f"旧日线口径未证实({local_basis}/{local_src})且远端原始日线重采异常({type(exc).__name__})",
                }
            if not raw_live:
                return {
                    "ok": False, "fresh": False, "status": err_status, "is_demo": False,
                    "data_source_error": True, "source": local_src, "last_date": "",
                    "expected_date": exp_date, "bars": [], "price_basis": local_basis,
                    "price_basis_source": "", "price_basis_evidence": "",
                    "basis_provenance_verified": False,
                    "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                    "legacy_qfq_suspected": legacy_qfq_flag,
                    "reason": f"旧日线口径未证实({local_basis}/{local_src})且原始未复权接口返回空，拒绝混用",
                }
            raw_prov = assess_bars_raw_provenance(raw_live)
            if not raw_prov["verified"]:
                return {
                    "ok": False, "fresh": False,
                    "status": raw_prov["status"] if raw_prov["status"] == "unverified_basis_source" else "basis_mismatch",
                    "is_demo": False, "data_source_error": True, "source": "conflict", "last_date": "",
                    "expected_date": exp_date, "bars": [], "price_basis": raw_prov["price_basis"],
                    "price_basis_source": "", "price_basis_evidence": "",
                    "basis_provenance_verified": False,
                    "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                    "legacy_qfq_suspected": legacy_qfq_flag,
                    "reason": raw_prov["reason"] or f"远端接口返回未证实原始口径({raw_prov['price_basis']})，拒绝用于预测或核验",
                }
            saved_cache_p = _save_raw_daily_cache(c, raw_live)
            raw_last = _confirmed_last(raw_live)
            if raw_last >= exp_date:
                return {
                    "ok": True, "fresh": True, "status": "refreshed_live", "is_demo": False,
                    "data_source_error": False, "source": raw_prov["primary_source"],
                    "last_date": raw_last, "expected_date": exp_date, "bars": raw_live[-limit:],
                    "price_basis": PRICE_BASIS_RAW,
                    "price_basis_source": raw_prov["primary_source"],
                    "price_basis_evidence": raw_prov["evidence"],
                    "basis_provenance_verified": True,
                    "corporate_action_detected": False,
                    "confirmed_close_phase": confirmed_phase, "legacy_source": local_src,
                    "legacy_qfq_suspected": legacy_qfq_flag, "cache_path": saved_cache_p or _raw_daily_cache_path(c),
                    "reason": "",
                }
            return {
                "ok": True, "fresh": False, "status": "stale_data", "is_demo": False,
                "data_source_error": False, "source": "tencent_day_raw_stale",
                "last_date": raw_last, "expected_date": exp_date, "bars": raw_live[-limit:],
                "price_basis": PRICE_BASIS_RAW,
                "price_basis_source": raw_prov["primary_source"],
                "price_basis_evidence": raw_prov["evidence"],
                "basis_provenance_verified": True,
                "corporate_action_detected": False,
                "confirmed_close_phase": confirmed_phase, "legacy_source": local_src,
                "legacy_qfq_suspected": legacy_qfq_flag, "cache_path": saved_cache_p or _raw_daily_cache_path(c),
                "reason": f"已重采原始未复权日线至独立缓存，最新为 {raw_last}，尚未达到 {exp_date}",
            }

    last_d = _confirmed_last(bars)
    if last_d >= exp_date:
        return {
            "ok": True, "fresh": True, "status": "fresh", "is_demo": False,
            "data_source_error": False, "source": local_src,
            "last_date": last_d, "expected_date": exp_date, "bars": bars,
            "price_basis": local_basis,
            "price_basis_source": local_src if local_prov["verified"] else "",
            "price_basis_evidence": local_ev,
            "basis_provenance_verified": bool(local_prov["verified"]),
            "corporate_action_detected": False,
            "confirmed_close_phase": confirmed_phase, "reason": "",
        }

    # Local confirmed raw data is stale -> try rate-limited remote refresh via RAW unadjusted feed!
    if allow_remote_refresh:
        now_m = time.monotonic()
        last_try = _FORECAST_DAILY_REFRESH_TS.get(c, 0.0)
        if (now_m - last_try) >= _FORECAST_DAILY_REFRESH_COOLDOWN_SEC:
            _FORECAST_DAILY_REFRESH_TS[c] = now_m
            _db.yield_if_patrol_active(max_wait=0.02)
            try:
                live = fetch_tencent_raw_daily_bars(
                    c, count=limit, bypass_cache=allow_today_close, now_bj=ref_now
                )
            except Exception as exc:
                return {
                    "ok": True, "fresh": False, "status": "source_error", "is_demo": False,
                    "data_source_error": True, "source": "local_csv_stale", "last_date": last_d,
                    "expected_date": exp_date, "bars": bars, "price_basis": local_basis,
                    "price_basis_source": local_src if local_prov["verified"] else "",
                    "price_basis_evidence": local_ev,
                    "basis_provenance_verified": bool(local_prov["verified"]),
                    "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                    "reason": f"本地日线过期({last_d}<{exp_date})且远端原始日线补采异常({type(exc).__name__})",
                }
            if live:
                compat = validate_price_basis_compatibility(bars, live, required_basis=required_basis)
                if not compat["compatible"]:
                    return {
                        "ok": False, "fresh": False, "status": "basis_mismatch", "is_demo": False,
                        "data_source_error": True, "source": "conflict", "last_date": last_d,
                        "expected_date": exp_date, "bars": [],
                        "price_basis": compat.get("remote_basis") or PRICE_BASIS_UNKNOWN,
                        "price_basis_source": "", "price_basis_evidence": "",
                        "basis_provenance_verified": False,
                        "corporate_action_detected": bool(compat.get("corporate_action_detected")),
                        "confirmed_close_phase": confirmed_phase,
                        "basis_check": compat,
                        "reason": compat.get("reason") or "本地CSV与远端日线价格口径不一致，拒绝混用",
                    }
                live_prov = assess_bars_raw_provenance(live)
                if required_basis == PRICE_BASIS_RAW and not live_prov["verified"]:
                    return {
                        "ok": False, "fresh": False,
                        "status": live_prov["status"] if live_prov["status"] == "unverified_basis_source" else "basis_mismatch",
                        "is_demo": False, "data_source_error": True, "source": "conflict",
                        "last_date": last_d, "expected_date": exp_date, "bars": [],
                        "price_basis": live_prov["price_basis"],
                        "price_basis_source": "", "price_basis_evidence": "",
                        "basis_provenance_verified": False,
                        "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                        "reason": live_prov["reason"] or "远端补采日线缺少可验证原始来源证据，拒绝使用",
                    }
                if live_prov["verified"]:
                    _save_raw_daily_cache(c, live)
                live_basis = live_prov["price_basis"]
                live_last = _confirmed_last(live)
                if live_last >= exp_date:
                    return {
                        "ok": True, "fresh": True, "status": "refreshed_live", "is_demo": False,
                        "data_source_error": False, "source": live_prov["primary_source"] or "tencent_day_raw",
                        "last_date": live_last, "expected_date": exp_date, "bars": live[-limit:],
                        "price_basis": live_basis,
                        "price_basis_source": live_prov["primary_source"],
                        "price_basis_evidence": live_prov["evidence"],
                        "basis_provenance_verified": bool(live_prov["verified"]),
                        "corporate_action_detected": False,
                        "confirmed_close_phase": confirmed_phase, "reason": "",
                    }
                chosen = live[-limit:] if live_last > last_d else bars
                chosen_prov = live_prov if live_last > last_d else local_prov
                return {
                    "ok": True, "fresh": False, "status": "stale_data", "is_demo": False,
                    "data_source_error": False, "source": "tencent_day_raw_stale",
                    "last_date": max(live_last, last_d), "expected_date": exp_date, "bars": chosen,
                    "price_basis": chosen_prov["price_basis"],
                    "price_basis_source": chosen_prov["primary_source"],
                    "price_basis_evidence": chosen_prov["evidence"],
                    "basis_provenance_verified": bool(chosen_prov["verified"]),
                    "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                    "reason": f"日线最新为 {max(live_last, last_d)}，尚未达到应完成交易日 {exp_date}（待补采，不直接判停牌）",
                }
            return {
                "ok": True, "fresh": False, "status": "source_error", "is_demo": False,
                "data_source_error": True, "source": "local_csv_stale", "last_date": last_d,
                "expected_date": exp_date, "bars": bars, "price_basis": local_basis,
                "price_basis_source": local_src if local_prov["verified"] else "",
                "price_basis_evidence": local_ev,
                "basis_provenance_verified": bool(local_prov["verified"]),
                "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
                "reason": f"本地日线过期({last_d}<{exp_date})且远端原始日线补采返回空",
            }

    return {
        "ok": True, "fresh": False, "status": "stale_data", "is_demo": False,
        "data_source_error": False, "source": "local_csv_stale", "last_date": last_d,
        "expected_date": exp_date, "bars": bars, "price_basis": local_basis,
        "price_basis_source": local_src if local_prov["verified"] else "",
        "price_basis_evidence": local_ev,
        "basis_provenance_verified": bool(local_prov["verified"]),
        "corporate_action_detected": False, "confirmed_close_phase": confirmed_phase,
        "reason": f"本地日线过期({last_d}<{exp_date})，限流期内等待补采，拒绝冒充今日最新预测",
    }


# ==================== v1.10.4.9 Item 1: Unified A/B Research Raw Daily Loader ====================
_AB_RAW_BACKFILL_LOCK = threading.Lock()
_AB_RAW_BACKFILL_QUEUE: list[str] = []
_AB_RAW_BACKFILL_QUEUED_SET: set[str] = set()
_AB_RAW_BACKFILL_LAST_TRY: dict[str, float] = {}
_AB_RAW_BACKFILL_THREAD: threading.Thread | None = None
_AB_RAW_BACKFILL_MAX_QUEUE = 200
_AB_RAW_BACKFILL_COOLDOWN_SEC = 600.0
_AB_RAW_BACKFILL_STATS: dict[str, object] = {
    "enqueued_total": 0,
    "succeeded_total": 0,
    "failed_total": 0,
    "last_code": "",
    "last_status": "",
    "last_error": "",
    "last_success_at": "",
}


def get_ab_raw_backfill_status() -> dict:
    with _AB_RAW_BACKFILL_LOCK:
        return {
            "queue_len": len(_AB_RAW_BACKFILL_QUEUE),
            "max_queue": _AB_RAW_BACKFILL_MAX_QUEUE,
            "worker_alive": bool(_AB_RAW_BACKFILL_THREAD and _AB_RAW_BACKFILL_THREAD.is_alive()),
            **dict(_AB_RAW_BACKFILL_STATS),
        }


def drain_ab_raw_backfill_once(*, max_items: int = 1, now_bj: dt.datetime | None = None) -> dict:
    """Process up to `max_items` queued codes for rate-limited verified raw-daily backfill.
    - Yields to holding hard-stop patrol via db.yield_if_patrol_active() before every fetch.
    - Reuses load_stock_bars_for_forecast(allow_remote_refresh=True, required_basis=PRICE_BASIS_RAW)
      so old QFQ CSVs are NEVER overwritten and sources are NEVER fabricated.
    """
    from . import db as _db
    processed = 0
    succeeded = 0
    failed = 0
    results: list[dict] = []
    for _ in range(max(1, int(max_items))):
        with _AB_RAW_BACKFILL_LOCK:
            if not _AB_RAW_BACKFILL_QUEUE:
                break
            c = _AB_RAW_BACKFILL_QUEUE.pop(0)
            _AB_RAW_BACKFILL_QUEUED_SET.discard(c)
            _AB_RAW_BACKFILL_LAST_TRY[c] = time.monotonic()
        _db.yield_if_patrol_active(max_wait=0.05)
        try:
            res = load_stock_bars_for_forecast(
                c,
                limit=160,
                allow_remote_refresh=True,
                now_bj=now_bj,
                required_basis=PRICE_BASIS_RAW,
            )
            ok_raw = bool(res.get("ok") and res.get("basis_provenance_verified") and res.get("bars"))
            st = str(res.get("status") or "")
            err = "" if ok_raw else str(res.get("reason") or st or "backfill_failed")
        except Exception as exc:
            ok_raw = False
            st = "exception"
            err = f"{type(exc).__name__}: {exc}"
        processed += 1
        with _AB_RAW_BACKFILL_LOCK:
            _AB_RAW_BACKFILL_STATS["last_code"] = c
            _AB_RAW_BACKFILL_STATS["last_status"] = st
            if ok_raw:
                succeeded += 1
                _AB_RAW_BACKFILL_STATS["succeeded_total"] = int(_AB_RAW_BACKFILL_STATS["succeeded_total"]) + 1
                _AB_RAW_BACKFILL_STATS["last_error"] = ""
                _AB_RAW_BACKFILL_STATS["last_success_at"] = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
            else:
                failed += 1
                _AB_RAW_BACKFILL_STATS["failed_total"] = int(_AB_RAW_BACKFILL_STATS["failed_total"]) + 1
                _AB_RAW_BACKFILL_STATS["last_error"] = err[:240]
        results.append({"code": c, "ok": ok_raw, "status": st, "error": err})
    return {"processed": processed, "succeeded": succeeded, "failed": failed, "results": results}


def _ab_raw_backfill_loop() -> None:
    while True:
        with _AB_RAW_BACKFILL_LOCK:
            has_work = bool(_AB_RAW_BACKFILL_QUEUE)
        if not has_work:
            break
        drain_ab_raw_backfill_once(max_items=1)
        time.sleep(0.15)


def enqueue_ab_raw_daily_backfill(code: str, *, start_worker: bool = True) -> bool:
    """Rate-limited, bounded, non-blocking enqueue for verified raw daily cache backfill."""
    global _AB_RAW_BACKFILL_THREAD
    c = str(code).zfill(6)
    now_m = time.monotonic()
    with _AB_RAW_BACKFILL_LOCK:
        if c in _AB_RAW_BACKFILL_QUEUED_SET:
            return False
        last_t = _AB_RAW_BACKFILL_LAST_TRY.get(c, 0.0)
        if last_t and (now_m - last_t) < _AB_RAW_BACKFILL_COOLDOWN_SEC:
            return False
        if len(_AB_RAW_BACKFILL_QUEUE) >= _AB_RAW_BACKFILL_MAX_QUEUE:
            return False
        _AB_RAW_BACKFILL_QUEUE.append(c)
        _AB_RAW_BACKFILL_QUEUED_SET.add(c)
        _AB_RAW_BACKFILL_STATS["enqueued_total"] = int(_AB_RAW_BACKFILL_STATS["enqueued_total"]) + 1
        in_test = bool(os.environ.get("ASTOCK_TEST_ROOT") or os.environ.get("ASTOCK_DISABLE_AUTO_MONITOR"))
        if start_worker and not in_test:
            if _AB_RAW_BACKFILL_THREAD is None or not _AB_RAW_BACKFILL_THREAD.is_alive():
                _AB_RAW_BACKFILL_THREAD = threading.Thread(
                    target=_ab_raw_backfill_loop,
                    name="ab-raw-daily-backfill",
                    daemon=True,
                )
                _AB_RAW_BACKFILL_THREAD.start()
        return True


def load_stock_bars_for_ab_research(
    code: str,
    *,
    limit: int = 160,
    now_bj: dt.datetime | None = None,
    allow_remote_refresh: bool = False,
    enqueue_async_backfill: bool = True,
) -> dict:
    """v1.10.4.9 Item 1: Unified daily-bar loader for ALL V1 5-day-low A/B research entrypoints
    (intraday_scanner, monitor/star, holding_observations, strategies, manual research API).

    - Cache-first via load_stock_bars_for_forecast(required_basis=PRICE_BASIS_RAW) + assess_bars_raw_provenance().
    - Strictly enforces VERIFIED_RAW_SOURCES whitelist; NEVER falls back to unverified QFQ/local_csv as raw.
    - Separates `execution_price_basis` (verified raw_unadjusted only) from `trend_price_basis` (optional local chart basis).
    - NEVER overwrites user's legacy QFQ CSV; NEVER blocks holding hard-stop patrol (hot paths use
      allow_remote_refresh=False + non-blocking rate-limited async backfill into independent raw_daily_cache).
    """
    c = str(code).zfill(6)
    res = load_stock_bars_for_forecast(
        c,
        limit=limit,
        allow_remote_refresh=allow_remote_refresh,
        now_bj=now_bj,
        required_basis=PRICE_BASIS_RAW,
    )
    bars_raw = list(res.get("bars") or [])
    verified = bool(res.get("ok") and res.get("basis_provenance_verified") and bars_raw)
    if verified:
        # Independent double-check against canonical VERIFIED_RAW_SOURCES whitelist
        prov_check = assess_bars_raw_provenance(bars_raw)
        verified = bool(prov_check.get("verified"))
        if not verified:
            bars_raw = []

    backfill_queued = False
    if (not verified or not res.get("fresh")) and (not allow_remote_refresh) and enqueue_async_backfill and not res.get("is_demo"):
        backfill_queued = enqueue_ab_raw_daily_backfill(c)

    # Preserve local chart/trend bars strictly SEPARATE from verified raw execution bars!
    trend_bars: list[dict] = []
    trend_basis = PRICE_BASIS_RAW if verified else str(res.get("price_basis") or PRICE_BASIS_UNKNOWN)
    if not verified:
        if allow_remote_refresh:
            local_b, local_demo = load_stock_bars(c, limit=limit)
        else:
            local_b, _missing = load_stock_bars_cache_only(c, limit=limit)
            local_demo = False
        if local_b and not local_demo:
            trend_bars = list(local_b)
            trend_basis = infer_bars_price_basis(trend_bars[-60:], default=PRICE_BASIS_UNKNOWN)
    else:
        trend_bars = bars_raw

    return {
        "ok": verified,
        "fresh": bool(res.get("fresh")) if verified else False,
        "is_demo": bool(res.get("is_demo")),
        "status": str(res.get("status") or ("verified_raw" if verified else "unverified_raw")),
        "bars": bars_raw if verified else [],
        "trend_bars": trend_bars,
        "execution_price_basis": PRICE_BASIS_RAW if verified else "unverified",
        "trend_price_basis": trend_basis,
        "price_basis": PRICE_BASIS_RAW if verified else str(res.get("price_basis") or PRICE_BASIS_UNKNOWN),
        "price_basis_source": str(res.get("price_basis_source") or "") if verified else "",
        "price_basis_evidence": str(res.get("price_basis_evidence") or "") if verified else "",
        "basis_provenance_verified": verified,
        "last_date": str(res.get("last_date") or ""),
        "expected_date": str(res.get("expected_date") or ""),
        "legacy_qfq_suspected": bool(res.get("legacy_qfq_suspected")),
        "backfill_queued": backfill_queued,
        "reason": "" if verified else str(res.get("reason") or "缺少经 VERIFIED_RAW_SOURCES 白名单证实的原始未复权日线"),
    }



def _fetch_sina_daily_bars(code: str, count: int = 120) -> list[dict]:
    """二级日线兜底源：新浪财经免费原始日线接口（不含真实成交额与换手率，明确标记 amount=None, price_basis=raw_unadjusted）"""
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
                    "amount": None,
                    "amount_estimated": True,
                    "turnover": None,
                    "price_basis": PRICE_BASIS_RAW,
                    "source": "sina_day_raw",
                }
            )
        return bars
    except Exception:
        return []


def fetch_tencent_daily_bars(
    code: str,
    count: int = 120,
    allow_sina_fallback: bool = True,
    bypass_cache: bool = False,
    adjust: str = "qfq",
    now_bj: dt.datetime | None = None,
) -> list[dict]:
    """直连腾讯新版 newfqkline 免费日线接口（含真实换手率与成交额）。
    v1.10.4.3 Item 2:
    - 显式区分 adjust='qfq'(前复权，看图展示默认) 与 adjust='none'/'raw_unadjusted'(原始未复权，预测与核验专用)。
    - 收盘前(15:05前)与收盘后(15:05起)缓存键严格隔离，收盘后刷新绝不复用收盘前未确认缓存。
    - 每根 K 线显式附带 price_basis、source、fetched_at、confirmed_close 标记。
    """
    c = str(code).zfill(6)
    ref_now = now_bj or now_beijing()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=BJ_TZ)
    today_str = ref_now.date().isoformat()
    after_close = (ref_now.hour, ref_now.minute) >= (15, 5)
    cache_phase = f"{today_str}_postclose" if after_close else f"{today_str}_intraday"

    norm_adj = normalize_price_basis(adjust, default=PRICE_BASIS_QFQ)
    want_raw = norm_adj == PRICE_BASIS_RAW
    req_mode = "raw" if want_raw else "qfq"

    cache_key = f"day_{c}_{count}_{req_mode}_{cache_phase}"
    if not bypass_cache:
        cached = _cache_get(cache_key, ttl=300.0)
        if cached is not None:
            return cached

    sym = f"{get_code_exchange(c)}{c}"
    if want_raw:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param={sym},day,,,{count},"
    else:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param={sym},day,,,{count},qfq"

    fetched_ts = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    for attempt in range(2):
        try:
            txt = _http_get(url, timeout=5.5 if attempt == 0 else 7.5)
            obj = json.loads(txt)
            node = obj.get("data", {}).get(sym, {})
            if want_raw:
                # Strict: NEVER fall back to qfqday when raw unadjusted is requested!
                raw_bars = node.get("day") or []
                p_basis = PRICE_BASIS_RAW
                src_tag = "tencent_day_raw"
            else:
                if node.get("qfqday"):
                    raw_bars = node.get("qfqday") or []
                    p_basis = PRICE_BASIS_QFQ
                    src_tag = "tencent_day_qfq"
                else:
                    raw_bars = node.get("day") or []
                    p_basis = PRICE_BASIS_RAW
                    src_tag = "tencent_day_raw"
            bars = []
            for item in raw_bars:
                if len(item) >= 6:
                    d_str = str(item[0])[:10]
                    o, cl, hi, lo, vol = float(item[1]), float(item[2]), float(item[3]), float(item[4]), float(item[5])
                    turn = _parse_optional_float(item[7]) if len(item) > 7 else None
                    amt_wan = _parse_optional_float(item[8]) if len(item) > 8 else None
                    has_real_amt = amt_wan is not None and amt_wan > 0
                    is_confirmed = bool(d_str < today_str or (d_str == today_str and after_close))
                    bars.append(
                        {
                            "date": d_str,
                            "open": round(o, 2),
                            "close": round(cl, 2),
                            "high": round(hi, 2),
                            "low": round(lo, 2),
                            "volume": int(vol * 100),
                            "amount": round(amt_wan * 10000.0, 2) if has_real_amt else None,
                            "amount_estimated": not has_real_amt,
                            "turnover": round(turn, 2) if (turn is not None and turn > 0) else None,
                            "price_basis": p_basis,
                            "source": src_tag,
                            "fetched_at": fetched_ts,
                            "confirmed_close": is_confirmed,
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
            for sb in sina_bars:
                d_str = str(sb.get("date") or "")[:10]
                sb["fetched_at"] = fetched_ts
                sb["confirmed_close"] = bool(d_str < today_str or (d_str == today_str and after_close))
            return _cache_set(cache_key, sina_bars)
    return []


def fetch_tencent_raw_daily_bars(
    code: str,
    count: int = 120,
    bypass_cache: bool = False,
    now_bj: dt.datetime | None = None,
    allow_sina_fallback: bool = False,
) -> list[dict]:
    """v1.10.4.3 Item 2: 预测与核验专用的原始未复权日线接口（严禁返回 qfq 前复权价格）。"""
    return fetch_tencent_daily_bars(
        code,
        count=count,
        allow_sina_fallback=allow_sina_fallback,
        bypass_cache=bypass_cache,
        adjust="none",
        now_bj=now_bj,
    )


def fetch_realtime_quotes(codes: list[str], *,route_group="domestic") -> dict[str, dict]:
    """批量拉取腾讯实时行情快照（一次 HTTP 查 40~60 只股票，毫秒级、极稳定）"""
    if not codes:
        return {}
    clean_codes = [str(c).zfill(6) for c in dict.fromkeys(codes)]
    from . import quotes as shared
    out = {} if getattr(_TLS,"holding",False) else shared.recent(clean_codes)
    clean_codes=[c for c in clean_codes if c not in out]
    float_updates: dict[str, float] = {}
    live_fetched_n = 0
    chunk_err_code = ""
    for i in range(0, len(clean_codes), 60):
        chunk = clean_codes[i : i + 60]
        syms = [f"{get_code_exchange(c)}{c}" for c in chunk]
        url = "https://qt.gtimg.cn/q=" + ",".join(syms)
        try:
            txt = _http_get(url, timeout=4.5, encoding="gbk", route_group=route_group)
            for line in txt.strip().splitlines():
                if '="' not in line:
                    continue
                body = line.split('="', 1)[1].rstrip('";')
                parts = body.split("~")
                if len(parts) < 46 or parts[2] not in chunk:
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
                    "bid1": _parse_optional_float(parts[9]),
                    "ask1": _parse_optional_float(parts[19]),
                    "outer_vol": int(out_vol),
                    "inner_vol": int(in_vol),
                    "vwap": vwap,
                    "is_live": True,
                    "time": parts[30] if len(parts) > 30 else "",
                }
                live_fetched_n += 1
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
        except Exception as exc:
            chunk_err_code = _classify_quote_exception(exc)

    shared.publish(out)
    if getattr(_TLS, "holding", False):
        if clean_codes:
            if live_fetched_n > 0 and not chunk_err_code:
                _record_quote_diag("stock", ok=True, source="腾讯行情(qt.gtimg.cn)", live_count=live_fetched_n, fallback_count=0, demo_fallback_count=0)
            elif chunk_err_code:
                _record_quote_diag("stock", ok=False, source="腾讯行情(qt.gtimg.cn)", category=chunk_err_code, summary=f"持仓行情批次拉取失败({chunk_err_code})", live_count=live_fetched_n)
        return out
    if float_updates:
        try:
            _save_float_shares_updates(float_updates)
        except Exception:
            pass
    # Fallback for any missing code (offline or non-trading demo)
    u_map = load_universe_map()
    fb_n = 0
    demo_fb_n = 0
    for c in clean_codes:
        if c not in out:
            fb_n += 1
            bars, is_demo = load_stock_bars(c, limit=5)
            if is_demo:
                demo_fb_n += 1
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
                "fallback_reason": chunk_err_code or "DATA_TEMP_MISSING",
                "time": last.get("date", ""),
            }
    if clean_codes:
        if chunk_err_code:
            _record_quote_diag(
                "stock",
                ok=False,
                source="腾讯行情(qt.gtimg.cn)",
                category=chunk_err_code,
                summary=f"个股实时行情拉取异常({chunk_err_code})，成功 {live_fetched_n} 只，回退 {fb_n} 只",
                live_count=live_fetched_n,
                fallback_count=fb_n,
                demo_fallback_count=demo_fb_n,
            )
        elif live_fetched_n > 0:
            _record_quote_diag(
                "stock",
                ok=True,
                source="腾讯行情(qt.gtimg.cn)",
                summary=f"个股实时行情正常（成功 {live_fetched_n} 只" + (f"，本地回退 {fb_n} 只" if fb_n else "") + "）",
                live_count=live_fetched_n,
                fallback_count=fb_n,
                demo_fallback_count=demo_fb_n,
            )
    return out


def fetch_live_quotes_strict(
    codes: list[str],
    *,
    include_index: bool = False,
    route_group: str = "scanner",
    max_workers: int = 2,
    timeout: float = 4.0,
) -> dict:
    """v1.7 纯实时批量快照接口（专供盘中机会扫描与触发前终审）：
    - 零磁盘写盘（绝不触碰 float_shares_cache.csv）；
    - 零本地 CSV / 演示行情回退；
    - 区分 valid / suspended / missing，并解析卖一价(ask1)与真实累计 VWAP（vol==0 时 vwap=None）；
    - 遇到 HTTP 429 立即按源退避并显式返回 rate_limited=True，绝不污染 domestic 持仓路由。
    """
    clean_codes = [str(c).zfill(6) for c in dict.fromkeys(codes) if str(c).strip()]
    fetched_at = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
    if not clean_codes and not include_index:
        return {
            "quotes": {},
            "index_quote": None,
            "suspended": [],
            "missing": [],
            "batches_total": 0,
            "batches_failed": 0,
            "rate_limited": False,
            "rate_limit_msg": "",
            "fetched_at": fetched_at,
        }

    chunks: list[list[str]] = []
    if clean_codes:
        for i in range(0, len(clean_codes), 60):
            syms = [f"{get_code_exchange(c)}{c}" for c in clean_codes[i : i + 60]]
            chunks.append(syms)
    if include_index:
        if chunks and len(chunks[0]) < 60:
            chunks[0] = ["sh000001"] + chunks[0]
        else:
            chunks.insert(0, ["sh000001"])

    quotes: dict[str, dict] = {}
    index_quote: dict | None = None
    suspended: list[str] = []
    batches_failed = 0
    rate_limited = False
    rate_limit_msg = ""

    def _fetch_batch(syms: list[str]) -> tuple[dict[str, dict], dict | None, list[str]]:
        url = "https://qt.gtimg.cn/q=" + ",".join(syms)
        txt = _http_get(url, timeout=timeout, encoding="gbk", route_group=route_group)
        b_quotes: dict[str, dict] = {}
        b_idx: dict | None = None
        b_susp: list[str] = []
        batch_fetched = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
        for line in txt.strip().splitlines():
            if '="' not in line:
                continue
            head, body_raw = line.split('="', 1)
            body = body_raw.rstrip('";')
            parts = body.split("~")
            if len(parts) < 46:
                continue
            is_idx_line = "v_sh000001" in head
            code = str(parts[2]).zfill(6)
            price = _parse_optional_float(parts[3]) or 0.0
            prev_close = _parse_optional_float(parts[4]) or 0.0
            open_p = _parse_optional_float(parts[5]) or 0.0
            vol_hand = _parse_optional_float(parts[6]) or 0.0
            out_vol = _parse_optional_float(parts[7]) or 0.0
            in_vol = _parse_optional_float(parts[8]) or 0.0
            bid1 = _parse_optional_float(parts[9]) or 0.0
            ask1 = _parse_optional_float(parts[19]) or 0.0
            high_p = _parse_optional_float(parts[33]) or 0.0
            low_p = _parse_optional_float(parts[34]) or 0.0
            amt_wan = _parse_optional_float(parts[37]) or 0.0
            turn_val = _parse_optional_float(parts[38])
            turnover = round(turn_val, 2) if (turn_val is not None and turn_val > 0) else None
            vr_val = _parse_optional_float(parts[49]) if len(parts) > 49 else None
            v_ratio = round(vr_val, 2) if (vr_val is not None and vr_val > 0) else None
            chg_pct = _parse_optional_float(parts[32]) or 0.0
            q_time = parts[30] if len(parts) > 30 else ""

            if is_idx_line:
                b_idx = {
                    "code": "000001",
                    "name": parts[1] or "上证指数",
                    "price": round(price, 2),
                    "prev_close": round(prev_close, 2),
                    "open": round(open_p or price, 2),
                    "high": round(high_p or price, 2),
                    "low": round(low_p or price, 2),
                    "chg_pct": round(chg_pct, 2),
                    "volume": int(vol_hand * 100),
                    "amount": round(amt_wan * 10000.0, 2) if amt_wan > 0 else None,
                    "v_ratio": v_ratio,
                    "is_live": True,
                    "is_demo": False,
                    "time": q_time,
                    "fetched_at": batch_fetched,
                }
                continue

            is_susp = (vol_hand <= 0.0) and (open_p <= 0.0)
            if is_susp:
                b_susp.append(code)
            vwap = (
                round((amt_wan * 10000.0) / (vol_hand * 100.0), 4)
                if (vol_hand > 0.0 and amt_wan > 0.0)
                else None
            )
            b_quotes[code] = {
                "code": code,
                "name": parts[1],
                "price": round(price, 2),
                "prev_close": round(prev_close, 2),
                "open": round(open_p, 2),
                "high": round(high_p or price, 2),
                "low": round(low_p or price, 2),
                "bid1": round(bid1, 2) if bid1 > 0 else None,
                "ask1": round(ask1, 2) if ask1 > 0 else None,
                "chg_pct": round(chg_pct, 2),
                "volume": int(vol_hand * 100),
                "amount": round(amt_wan * 10000.0, 2) if amt_wan > 0 else None,
                "turnover": turnover,
                "v_ratio": v_ratio,
                "outer_vol": int(out_vol),
                "inner_vol": int(in_vol),
                "vwap": vwap,
                "is_suspended": is_susp,
                "is_live": True,
                "is_demo": False,
                "time": q_time,
                "fetched_at": batch_fetched,
            }
        return b_quotes, b_idx, b_susp

    workers = max(1, min(int(max_workers or 1), len(chunks)))
    if workers == 1:
        for ch in chunks:
            try:
                bq, bi, bs = _fetch_batch(ch)
                quotes.update(bq)
                if bi is not None:
                    index_quote = bi
                suspended.extend(bs)
            except RateLimitError as e:
                rate_limited = True
                rate_limit_msg = str(e)
                batches_failed += 1
                break
            except Exception:
                batches_failed += 1
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_fetch_batch, ch) for ch in chunks]
            for fut in as_completed(futs):
                try:
                    bq, bi, bs = fut.result()
                    quotes.update(bq)
                    if bi is not None:
                        index_quote = bi
                    suspended.extend(bs)
                except RateLimitError as e:
                    rate_limited = True
                    rate_limit_msg = str(e)
                    batches_failed += 1
                except Exception:
                    batches_failed += 1

    # Single targeted retry for missing codes ONLY if not rate-limited and small gap
    missing = [c for c in clean_codes if c not in quotes]
    if missing and (not rate_limited) and len(missing) <= 120:
        for i in range(0, len(missing), 60):
            retry_syms = [f"{get_code_exchange(c)}{c}" for c in missing[i : i + 60]]
            try:
                bq, _, bs = _fetch_batch(retry_syms)
                quotes.update(bq)
                suspended.extend(bs)
            except RateLimitError as e:
                rate_limited = True
                rate_limit_msg = str(e)
                break
            except Exception:
                pass
        missing = [c for c in clean_codes if c not in quotes]

    from . import quotes as shared
    shared.publish(quotes)
    return {
        "quotes": quotes,
        "index_quote": index_quote,
        "suspended": sorted(set(suspended)),
        "missing": missing,
        "batches_total": len(chunks),
        "batches_failed": batches_failed,
        "rate_limited": rate_limited,
        "rate_limit_msg": rate_limit_msg,
        "fetched_at": now_beijing().strftime("%Y-%m-%d %H:%M:%S"),
    }


def fetch_intraday_m1_ohlc(
    code: str,
    *,
    count: int = 260,
    target_date: str | None = None,
    route_group: str = "scanner",
    cache_ttl: float = 15.0,
) -> dict:
    """获取腾讯真实 1 分钟 K 线 OHLCV（ifzq.gtimg.cn mkline m1）。
    - 每根含真实 open / close / high / low / volume(股)，时间戳为分钟结束时刻（09:31..11:30, 13:01..15:00）。
    - 绝不回退演示或伪造低点；若遇 429 或失败明确返回 is_live=False。
    """
    c = str(code).zfill(6)
    sym = f"{get_code_exchange(c)}{c}"
    cache_key = f"m1_{c}_{count}_{target_date or 'all'}"
    if cache_ttl > 0:
        cached = _cache_get(cache_key, ttl=cache_ttl)
        if cached is not None:
            return cached

    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={sym},m1,,{int(count)}"
    fetched_at = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
    try:
        txt = _http_get(url, timeout=4.5, encoding="utf-8", route_group=route_group)
        obj = json.loads(txt)
        raw_bars = obj.get("data", {}).get(sym, {}).get("m1", [])
        if not isinstance(raw_bars, list):
            raise ValueError("m1 分钟接口返回结构异常")
        bars: list[dict] = []
        for row in raw_bars:
            if not isinstance(row, list) or len(row) < 6:
                continue
            ts = str(row[0] or "").strip()
            if len(ts) < 12 or not ts[:12].isdigit():
                continue
            d_str = f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}"
            t_str = f"{ts[8:10]}:{ts[10:12]}"
            if target_date and d_str != target_date:
                continue
            o = _parse_optional_float(row[1])
            cl = _parse_optional_float(row[2])
            hi = _parse_optional_float(row[3])
            lo = _parse_optional_float(row[4])
            vol_h = _parse_optional_float(row[5])
            if None in (o, cl, hi, lo) or lo <= 0 or hi < lo:
                continue
            bars.append(
                {
                    "date": d_str,
                    "time": t_str,
                    "ts": ts[:12],
                    "open": round(float(o), 2),
                    "close": round(float(cl), 2),
                    "high": round(float(hi), 2),
                    "low": round(float(lo), 2),
                    "volume": int(round(vol_h * 100.0)) if vol_h is not None and vol_h >= 0 else None,
                    "volume_unit": "shares",
                    "amount_unit": "yuan",
                }
            )
        res = {
            "code": c,
            "bars": bars,
            "is_live": True,
            "rate_limited": False,
            "fetched_at": fetched_at,
            "error": "",
        }
        return _cache_set(cache_key, res) if cache_ttl > 0 else res
    except RateLimitError as e:
        return {
            "code": c,
            "bars": [],
            "is_live": False,
            "rate_limited": True,
            "fetched_at": fetched_at,
            "error": str(e),
        }
    except Exception as e:
        return {
            "code": c,
            "bars": [],
            "is_live": False,
            "rate_limited": False,
            "fetched_at": fetched_at,
            "error": str(e),
        }


def fetch_intraday_series(code: str, route_group: str = "domestic", allow_demo_fallback: bool = True) -> dict:
    """获取当日分时数据（时间、现价、交易所真实累计额均价黄线 VWAP、分钟量）。
    优先使用第 4 列真实累计成交额(元) / (累计手数×100) 计算精确 VWAP；无真实额时 vwap=None（或绘图模式回退估算）。
    """
    c = str(code).zfill(6)
    sym = f"{get_code_exchange(c)}{c}"
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={sym}"
    try:
        txt = _http_get(url, timeout=4.0, route_group=route_group)
        obj = json.loads(txt)
        node = obj.get("data", {}).get(sym, {})
        raw_lines = node.get("data", {}).get("data", [])
        data_date = str(node.get("data", {}).get("date", "") or "")
        if len(data_date) == 8 and data_date.isdigit():
            data_date = f"{data_date[:4]}-{data_date[4:6]}-{data_date[6:8]}"
        qt = node.get("qt", {}).get(sym, [])
        prev_close = float(qt[4]) if len(qt) > 4 and qt[4] else 0.0
        points = []
        cum_vol = 0.0
        cum_amt_approx = 0.0
        prev_cum_vol = 0.0
        has_exact_amt = False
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
            cum_amt_approx += bar_v * p

            exact_amt = _parse_optional_float(parts[3]) if len(parts) >= 4 else None
            if exact_amt is not None and exact_amt > 0 and tot_v > 0:
                has_exact_amt = True
                exact_vwap = round(exact_amt / (tot_v * 100.0), 4)
                vwap_disp = round(exact_vwap, 2)
            else:
                exact_vwap = None
                vwap_disp = round(cum_amt_approx / cum_vol, 2) if (allow_demo_fallback and cum_vol > 0) else None
            points.append(
                {
                    "time": t_str,
                    "price": round(p, 2),
                    "vwap": vwap_disp if vwap_disp is not None else round(p, 2),
                    "exact_vwap": exact_vwap,
                    "cum_volume": int(round(tot_v * 100.0)),
                    "cum_amount": round(exact_amt, 2) if exact_amt is not None else None,
                    "volume": int(round(bar_v * 100.0)),
                }
            )
        if points:
            if prev_close <= 0:
                prev_close = points[0]["price"]
            return {
                "code": c,
                "date": data_date,
                "prev_close": round(prev_close, 2),
                "points": points,
                "has_exact_vwap": has_exact_amt,
                "is_live": True,
            }
    except RateLimitError as e:
        if not allow_demo_fallback:
            return {"code": c, "date": "", "prev_close": 0.0, "points": [], "has_exact_vwap": False, "is_live": False, "rate_limited": True, "error": str(e)}
    except Exception as e:
        if not allow_demo_fallback:
            return {"code": c, "date": "", "prev_close": 0.0, "points": [], "has_exact_vwap": False, "is_live": False, "rate_limited": False, "error": str(e)}

    if not allow_demo_fallback:
        return {"code": c, "date": "", "prev_close": 0.0, "points": [], "has_exact_vwap": False, "is_live": False, "rate_limited": False, "error": "分时接口无有效数据"}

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
                "amount": round(sum(x["amount"] for x in grp), 2) if all(x.get("amount") is not None for x in grp) else None,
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
            if len(parts) >= 46 and parts[2]==c:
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
                    "bid1": _parse_optional_float(parts[9]),
                    "ask1": _parse_optional_float(parts[19]),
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
        amt_val = last.get("amount")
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
            "amount": amt_val,
            "amount_yi": round(amt_val / 1e8, 2) if (amt_val is not None and amt_val > 0) else None,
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


def fetch_recent_announcements(
    code: str,
    days: int = 30,
    force_refresh: bool = False,
    route_group: str = "domestic",
) -> dict:
    """抓取个股近 N 天完整窗口公告标题并用风险关键词初筛。
    - 完整翻页直至超出日期窗口或拉满 total_hits（含去重、重复页检测、页数安全上限）。
    - 任一页失败、结构异常或未翻完时绝不判 clean：已命中风险标 risk_incomplete，未命中标 incomplete/error。
    - 返回全部窗口内公告明细（风险命中项置顶可追溯，不截断丢弃第 26+ 条）。
    - 支持独立 route_group（如 scanner），避免扫描公告请求污染 domestic 通道。
    """
    c = str(code).zfill(6)
    cache_key = f"ann_{c}_{days}"
    if not force_refresh:
        cached = _cache_get(cache_key, ttl=600.0)
        if cached is not None:
            return {**cached, "from_cache": True}

    risk_keywords = ["减持", "立案", "处罚", "警示函", "预亏", "亏损", "诉讼", "仲裁", "停牌", "退市", "质押", "解禁", "问询函"]
    cutoff = (now_beijing().date() - dt.timedelta(days=days)).strftime("%Y-%m-%d")

    page_size = 30
    max_pages = 12
    seen_keys: set[tuple[str, str]] = set()
    items: list[dict] = []
    live = False
    complete = False
    incomplete_reason = ""
    error_msg = ""
    pages_fetched = 0
    total_hits_reported: int | None = None

    for page_idx in range(1, max_pages + 1):
        url = (
            "https://np-anotice-stock.eastmoney.com/api/security/ann"
            f"?sr=-1&page_size={page_size}&page_index={page_idx}&ann_type=A&stock_list={c}&f_node=0&s_node=0"
        )
        page_ok = False
        raw_list = None
        for attempt in range(2):
            try:
                txt = _http_get(url, timeout=8.0, referer="https://data.eastmoney.com/", route_group=route_group)
                obj = json.loads(txt)
                data_node = obj.get("data") if isinstance(obj, dict) else None
                rl = data_node.get("list") if isinstance(data_node, dict) else None
                if not isinstance(rl, list):
                    raise ValueError("公告接口返回结构异常")
                th = data_node.get("total_hits")
                if isinstance(th, (int, float)):
                    total_hits_reported = int(th)
                raw_list = rl
                page_ok = True
                error_msg = ""
                break
            except Exception as e:
                error_msg = str(e)
                if attempt == 0:
                    time.sleep(0.35)

        if not page_ok or raw_list is None:
            incomplete_reason = f"第 {page_idx} 页公告拉取失败：{error_msg}"
            break

        live = True
        pages_fetched += 1

        if not raw_list:
            complete = True
            break

        added_this_page = 0
        reached_before_cutoff = False
        for row in raw_list:
            title = str(row.get("title") or "").strip()
            ndate = str(row.get("notice_date") or "")[:10]
            if ndate and ndate < cutoff:
                reached_before_cutoff = True
                continue
            key = (ndate, title)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            hits = [kw for kw in risk_keywords if kw in title]
            items.append({"date": ndate, "title": title, "risk_hits": hits})
            added_this_page += 1

        if reached_before_cutoff:
            complete = True
            break

        # Duplicate page guard MUST run before total_hits/page_size completion check:
        # if server repeats identical items while still inside cutoff, we cannot confirm completeness!
        if added_this_page == 0:
            incomplete_reason = f"第 {page_idx} 页返回重复公告，无法确认窗口是否完整"
            break

        if len(raw_list) < page_size:
            complete = True
            break

        if total_hits_reported is not None and page_idx * page_size >= total_hits_reported:
            complete = True
            break

        if page_idx == max_pages:
            incomplete_reason = f"近 {days} 天公告超过 {max_pages * page_size} 条上限，未翻完"

    # Sort risk hits to top for instant visibility while keeping full window items intact
    risk_items = [it for it in items if it["risk_hits"]]
    normal_items = [it for it in items if not it["risk_hits"]]
    ordered_items = risk_items + normal_items

    if not live:
        status = "error"
    elif risk_items and not complete:
        status = "risk_incomplete"
    elif risk_items:
        status = "risk"
    elif not complete:
        status = "incomplete"
    else:
        status = "clean"

    result = {
        "code": c,
        "days": days,
        "cutoff_date": cutoff,
        "live": live,
        "complete": complete,
        "pages_fetched": pages_fetched,
        "status": status,
        "error_msg": incomplete_reason or error_msg,
        "total": len(items),
        "risk_count": len(risk_items),
        "has_risk": len(risk_items) > 0,
        "risk_items": risk_items,
        "items": ordered_items,
        "note": "公告排雷基于标题关键词初筛，未解析 PDF 正文；高危或未完整拉取项请结合券商/巨潮原文人工复核。",
        "fetched_at": now_beijing().strftime("%H:%M:%S"),
    }
    if live and complete:
        _cache_set(cache_key, result)
    return result


def _save_bars_csv(path: str, bars: list[dict]):
    if not TEST:
        store.verify()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = {}
    if os.path.exists(path):
        for b in _read_csv_bars(path):
            existing[b["date"]] = b
    for b in bars:
        existing[b["date"]] = b
    merged = sorted(existing.values(), key=lambda x: x["date"])
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "date", "open", "high", "low", "close", "volume",
                "amount", "turnover", "amount_estimated",
                "price_basis", "source", "confirmed_close",
            ],
            extrasaction="ignore",
        )
        w.writeheader()
        for b in merged:
            cc = b.get("confirmed_close")
            cc_str = "1" if cc is True else ("0" if cc is False else "")
            p_basis = normalize_price_basis(str(b.get("price_basis") or ""), default=PRICE_BASIS_UNKNOWN)
            row = {
                "date": b["date"],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
                "amount": "" if b.get("amount") is None else b["amount"],
                "turnover": "" if b.get("turnover") is None else b["turnover"],
                "amount_estimated": "1" if (b.get("amount_estimated") or b.get("amount") is None) else "0",
                "price_basis": p_basis,
                "source": str(b.get("source") or ""),
                "confirmed_close": cc_str,
            }
            w.writerow(row)


def start_full_data_update(scope: str = "watchlist") -> dict:
    """后台异步更新行情（scope='watchlist' 极速更新自选/演示池；scope='all' 更新全主板）。
    v1.6.2:
    - 显式更新一律绕过 5 分钟内存缓存（bypass_cache=True）。
    - 仅当某股当日日线是在北京时间 15:05 收盘后确认落盘并记录于 finalized_dates 时才在下次全量更新中跳过，
      避免盘中拉取的未收盘日线被收盘后增量跳过。
    """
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
            now_bj = now_beijing()
            today_str = now_bj.date().isoformat()
            is_post_close_today = is_valid_cn_trading_date(today_str) and (now_bj.hour * 60 + now_bj.minute >= 15 * 60 + 5)

            # 1. Update SH index (strictly sh000001, bypassing 5-min cache)
            UPDATE_STATE["stage"] = "index"
            UPDATE_STATE["message"] = "正在更新上证指数日线..."
            _MEM_CACHE.pop("idx_sh000001", None)
            idx_bars = fetch_tencent_index_bars(160, bypass_cache=True)
            if idx_bars and idx_bars[-1]["close"] > 500:
                _save_bars_csv(INDEX_CSV, idx_bars)
                if is_post_close_today and idx_bars[-1]["date"] == today_str:
                    set_meta("index_finalized_date", today_str)

            latest_idx_date = idx_bars[-1]["date"] if (idx_bars and idx_bars[-1].get("date")) else ""
            if not latest_idx_date:
                local_idx, _ = load_index_bars()
                if local_idx and local_idx[-1].get("date"):
                    latest_idx_date = local_idx[-1]["date"]

            # 2. Decide stock list
            codes = []
            if scope == "all":
                UPDATE_STATE["stage"] = "universe"
                UPDATE_STATE["message"] = "正在获取全沪深主板股票名单..."
                u_map = load_universe_map()
                if len(u_map) < 100:
                    sync_res = _sync_mainboard_from_datacenter()
                    if sync_res["ok"] and sync_res["universe_complete"]:
                        _persist_fundamentals_and_universe(sync_res)
                        u_map = load_universe_map()
                codes = [c for c in u_map.keys() if _is_mainboard_ashare(c)]
            else:
                from backend.db import list_watchlist
                w_codes = [w["code"] for w in list_watchlist()]
                codes = list(dict.fromkeys(w_codes + [s["code"] for s in DEMO_STOCKS]))

            UPDATE_STATE["stage"] = "klines"
            UPDATE_STATE["total"] = len(codes)

            finalized_map = get_meta("kline_finalized_dates", {})
            if not isinstance(finalized_map, dict):
                finalized_map = {}

            def _is_csv_fresh(c: str) -> bool:
                if scope != "all" or not latest_idx_date:
                    return False
                p = os.path.join(LOCAL_DATA_DIR, f"{c}.csv")
                if not os.path.exists(p):
                    return False
                # Must have been confirmed as finalized close for latest_idx_date
                if str(finalized_map.get(c) or "") < latest_idx_date:
                    return False
                try:
                    bars = _read_csv_bars(p)
                    if len(bars) < 25:
                        return False
                    return bars[-1]["date"] >= latest_idx_date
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
                UPDATE_STATE["message"] = f"已跳过收盘已确认日线 {skipped} 只，正在拉取其余 {len(need_codes)} 只..."
            else:
                UPDATE_STATE["message"] = f"正在使用新版高速接口拉取 {len(need_codes)} 只股票日线（已绕过缓存）..."

            finalized_updates: dict[str, str] = {}
            fin_lock = threading.Lock()

            def _dl(c: str, pause_sec: float = 0.025) -> tuple[str, bool]:
                if pause_sec > 0:
                    time.sleep(pause_sec + random.uniform(0.0, pause_sec * 0.5))
                bars = fetch_tencent_daily_bars(c, count=140, allow_sina_fallback=True, bypass_cache=True)
                if bars:
                    _save_bars_csv(os.path.join(LOCAL_DATA_DIR, f"{c}.csv"), bars)
                    last_d = bars[-1]["date"]
                    # Mark finalized if last bar is strictly before today OR today after 15:05 close
                    if last_d < today_str or (last_d == today_str and is_post_close_today):
                        with fin_lock:
                            finalized_updates[c] = last_d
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

            # 自动二轮 & 三轮降速补齐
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

            if finalized_updates:
                finalized_map.update(finalized_updates)
                try:
                    set_meta("kline_finalized_dates", finalized_map)
                except Exception:
                    pass

            if UPDATE_STATE["ok"] > 0:
                UPDATE_STATE["message"] = f"日线已就绪 {UPDATE_STATE['ok']}/{UPDATE_STATE['total']} 只，正在同步真实流通股本..."
                try:
                    fetch_batch_real_turnovers(codes)
                except Exception:
                    pass
                save_settings({"data": {"last_update_date": latest_idx_date or today_str}})
                skip_note = f"（其中跳过收盘已确认 {skipped} 只）" if skipped > 0 else ""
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
                    "complete": False,
                    "status": "error",
                    "error_msg": str(e),
                    "total": 0,
                    "risk_count": 0,
                    "has_risk": False,
                    "risk_items": [],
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
    today = now_beijing().date()
    y = today.year
    cands = [
        f"{y}-09-30", f"{y}-06-30", f"{y}-03-31",
        f"{y-1}-12-31", f"{y-1}-09-30", f"{y-1}-06-30", f"{y-1}-03-31",
    ]
    t_str = today.strftime("%Y-%m-%d")
    return [d for d in cands if d <= t_str][:4]


def _prev_year_report_date(rdate: str) -> str:
    y = int(rdate[:4]) - 1
    return f"{y}{rdate[4:]}"


def get_data_inventory() -> dict:
    """精确统计本地有效纯主板 A 股日线（仅计入当前股票池内、非空且有效行数>=25的 CSV，区分最新/过期/无效文件）、
    已核验扣非季报缓存与真实流通股本数量。
    """
    data_dir, has_real = resolve_data_dir()
    u_map = load_universe_map()
    has_real_universe = os.path.exists(UNIVERSE_CSV) and len(u_map) > 0
    universe_count = len(u_map) if has_real_universe else 0

    expected_d = latest_cn_trading_date(now_beijing().date(), include_today=(now_beijing().hour * 60 + now_beijing().minute >= 15 * 60 + 5)).isoformat()

    kline_count = 0
    fresh_kline_count = 0
    stale_kline_count = 0
    invalid_kline_count = 0
    residual_kline_count = 0
    if has_real:
        for p in glob.glob(os.path.join(data_dir, "*.csv")):
            stem = os.path.splitext(os.path.basename(p))[0]
            if not (stem.isdigit() and _is_mainboard_ashare(stem)):
                continue
            if has_real_universe and stem not in u_map:
                residual_kline_count += 1
                continue
            bars = _read_csv_bars(p)
            if len(bars) < 25:
                invalid_kline_count += 1
                continue
            kline_count += 1
            if bars[-1]["date"] >= expected_d:
                fresh_kline_count += 1
            else:
                stale_kline_count += 1

    fund_map = load_fundamentals_map()
    fund_count = sum(1 for c in fund_map if _is_mainboard_ashare(c))
    deduct_verified_count = sum(1 for c, v in fund_map.items() if _is_mainboard_ashare(c) and v.get("deduct_verified") and v.get("deduct_yoy") is not None)
    report_dates = {v.get("report_date") for v in fund_map.values() if v.get("report_date")}
    fund_report_date = sorted(report_dates)[-1] if report_dates else ""

    float_map = load_float_shares_map()
    float_count = sum(1 for c in float_map if _is_mainboard_ashare(c))

    cfg_data = get_settings().get("data", {})
    return {
        "has_real_klines": has_real,
        "universe_count": universe_count,
        "kline_count": kline_count,
        "fresh_kline_count": fresh_kline_count,
        "stale_kline_count": stale_kline_count,
        "invalid_kline_count": invalid_kline_count,
        "residual_kline_count": residual_kline_count,
        "expected_latest_date": expected_d,
        "fund_count": fund_count,
        "deduct_verified_count": deduct_verified_count,
        "fundamentals_report_date": fund_report_date,
        "float_count": float_count,
        "data_dir": data_dir,
        "last_update_date": cfg_data.get("last_update_date", ""),
        "last_fundamentals_date": cfg_data.get("last_fundamentals_date", ""),
    }


def _fetch_datacenter_all_pages(
    report_name: str,
    columns: str,
    filter_expr: str,
    page_size: int = 500,
    max_pages: int = 20,
    progress_cb=None,
    prog_start: int = 0,
    prog_end: int = 50,
    label: str = "",
) -> tuple[list[dict], bool, int]:
    """完整拉取东方财富数据中心某一报告期全部页，返回 (rows, all_pages_ok, failed_pages)。
    任意一页失败均返回 all_pages_ok=False，绝不把残缺数据伪装为全市场完整池。
    """
    q_filter = urllib.parse.quote(filter_expr)

    def _get_page(page: int) -> tuple[bool, int, list[dict]]:
        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get?"
            f"reportName={report_name}&columns={columns}"
            f"&pageNumber={page}&pageSize={page_size}&filter={q_filter}"
        )
        for attempt in range(2):
            try:
                txt = _http_get(url, timeout=9.0, referer="https://data.eastmoney.com/")
                obj = json.loads(txt)
                res_node = obj.get("result")
                if not isinstance(res_node, dict):
                    return True, 0, []
                pages = int(res_node.get("pages") or 0)
                data = res_node.get("data") or []
                return True, pages, data
            except Exception:
                time.sleep(0.5 * (attempt + 1))
        return False, 0, []

    ok1, total_pages, rows1 = _get_page(1)
    if not ok1:
        return [], False, 1
    if not rows1 or total_pages <= 0:
        return [], True, 0

    all_rows = list(rows1)
    truncated_cap = total_pages > max_pages
    eff_pages = min(total_pages, max_pages)
    failed_pages = 0
    done_pages = 1
    if progress_cb:
        progress_cb(prog_start, f"{label}（第 1/{eff_pages} 页）...")

    if eff_pages > 1:
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(_get_page, p): p for p in range(2, eff_pages + 1)}
            for fut in as_completed(futs):
                ok_p, _, rows_p = fut.result()
                done_pages += 1
                if ok_p:
                    all_rows.extend(rows_p)
                else:
                    failed_pages += 1
                if progress_cb:
                    pct = prog_start + int((done_pages / max(1, eff_pages)) * (prog_end - prog_start))
                    progress_cb(pct, f"{label}（第 {done_pages}/{eff_pages} 页，失败 {failed_pages}）...")

    all_ok = (failed_pages == 0) and (not truncated_cap)
    return all_rows, all_ok, failed_pages


def _sync_mainboard_from_datacenter(progress_cb=None) -> dict:
    """双源交叉拉取并核验沪深主板季报数据（遵循 3-B 规则）：
    1) RPT_LICO_FN_CPD：获取主板股票名单、所属行业、每股经营现金流(MGJYXJJE)、归母净利同比(SJLTZ)、加权ROE(WEIGHTAVG_ROE)
    2) RPT_DMSK_FN_INCOME（本期 + 去年同期）：获取扣非归母净利润(DEDUCT_PARENT_NETPROFIT)，按同报告期累计口径精确计算
       扣非归母净利润同比 = (curr - prev) / abs(prev) * 100（已与 RPT_F10_FINANCE_MAINFINADATA.KCFJCXSYJLRTZ 交叉核验完全一致）。
    严格保护：
    - 若某报告期披露家数不足（如新季报刚出少数家）自动回退上一完整报告期，绝不用残缺季报覆盖现有完整股票池。
    - 若任一分页拉取失败，标记不完整并保留旧缓存，绝不污染本地 universe.csv 或 fundamentals_cache.csv。
    """
    existing_u = load_universe_map() if os.path.exists(UNIVERSE_CSV) else {}
    min_complete_mainboard = max(1800, int(len(existing_u) * 0.85)) if len(existing_u) >= 1000 else 1800

    for rdate in _latest_report_dates():
        cpd_rows, cpd_ok, cpd_fail = _fetch_datacenter_all_pages(
            report_name="RPT_LICO_FN_CPD",
            columns="SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_MARKET,PUBLISHNAME,BOARD_NAME,MGJYXJJE,SJLTZ,WEIGHTAVG_ROE",
            filter_expr=f"(REPORTDATE='{rdate}')",
            progress_cb=progress_cb,
            prog_start=5,
            prog_end=35,
            label=f"正在拉取 {rdate} 主板季报与现金流",
        )
        if not cpd_rows:
            continue

        merged: dict[str, dict] = {}
        for r in cpd_rows:
            mkt = str(r.get("TRADE_MARKET") or "")
            if "主板" not in mkt:
                continue
            c = str(r.get("SECURITY_CODE") or "").zfill(6)
            nm = str(r.get("SECURITY_NAME_ABBR") or "").strip()
            if not c or not nm or not _is_mainboard_ashare(c) or "ST" in nm or "退" in nm:
                continue
            sec = str(r.get("PUBLISHNAME") or r.get("BOARD_NAME") or "沪深主板").strip()
            ocf_v = r.get("MGJYXJJE")
            sjltz_v = r.get("SJLTZ")
            roe_v = r.get("WEIGHTAVG_ROE")
            merged[c] = {
                "code": c,
                "name": nm,
                "ex": get_code_exchange(c),
                "sector": sec,
                "ocf": round(float(ocf_v), 3) if isinstance(ocf_v, (int, float)) else "",
                "deduct_yoy": "",
                "deduct_profit": "",
                "deduct_prev_profit": "",
                "net_profit_yoy": round(float(sjltz_v), 2) if isinstance(sjltz_v, (int, float)) else "",
                "roe": round(float(roe_v), 2) if isinstance(roe_v, (int, float)) else "",
                "report_date": rdate,
                "deduct_verified": "0",
            }

        # Skip report period if disclosure is still partial (e.g., early earnings season)
        if len(merged) < min_complete_mainboard:
            continue

        if not cpd_ok:
            return {
                "ok": False,
                "universe_complete": False,
                "report_date": rdate,
                "merged": {},
                "error": f"{rdate} 季报分页拉取不完整（失败 {cpd_fail} 页），已保留原有股票池与缓存避免污染",
            }

        # Fetch verified DEDUCT_PARENT_NETPROFIT for current & prior-year same report period
        prev_rdate = _prev_year_report_date(rdate)
        inc_curr_rows, inc_curr_ok, inc_curr_fail = _fetch_datacenter_all_pages(
            report_name="RPT_DMSK_FN_INCOME",
            columns="SECURITY_CODE,REPORT_DATE,DEDUCT_PARENT_NETPROFIT",
            filter_expr=f"(REPORT_DATE='{rdate}')",
            progress_cb=progress_cb,
            prog_start=36,
            prog_end=58,
            label=f"正在核验 {rdate} 扣非归母净利润",
        )
        inc_prev_rows, inc_prev_ok, inc_prev_fail = _fetch_datacenter_all_pages(
            report_name="RPT_DMSK_FN_INCOME",
            columns="SECURITY_CODE,REPORT_DATE,DEDUCT_PARENT_NETPROFIT",
            filter_expr=f"(REPORT_DATE='{prev_rdate}')",
            progress_cb=progress_cb,
            prog_start=59,
            prog_end=78,
            label=f"正在拉取去年同期 {prev_rdate} 扣非基数",
        )

        if not (inc_curr_ok and inc_prev_ok):
            return {
                "ok": False,
                "universe_complete": False,
                "report_date": rdate,
                "merged": {},
                "error": f"{rdate}/{prev_rdate} 扣非净利润接口分页失败（{inc_curr_fail + inc_prev_fail} 页），已保留原缓存，严禁静默改用归母净利同比",
            }

        curr_kc: dict[str, float] = {}
        for r in inc_curr_rows:
            c = str(r.get("SECURITY_CODE") or "").zfill(6)
            v = r.get("DEDUCT_PARENT_NETPROFIT")
            if c and isinstance(v, (int, float)) and not math.isnan(v):
                curr_kc[c] = float(v)

        prev_kc: dict[str, float] = {}
        for r in inc_prev_rows:
            c = str(r.get("SECURITY_CODE") or "").zfill(6)
            v = r.get("DEDUCT_PARENT_NETPROFIT")
            if c and isinstance(v, (int, float)) and not math.isnan(v):
                prev_kc[c] = float(v)

        verified_cnt = 0
        for c, item in merged.items():
            c_val = curr_kc.get(c)
            p_val = prev_kc.get(c)
            if c_val is not None:
                item["deduct_profit"] = round(c_val, 2)
            if p_val is not None:
                item["deduct_prev_profit"] = round(p_val, 2)
            if c_val is not None and p_val is not None and abs(p_val) > 1e-6:
                yoy = round(((c_val - p_val) / abs(p_val)) * 100.0, 2)
                item["deduct_yoy"] = yoy
                item["deduct_verified"] = "1"
                verified_cnt += 1
            else:
                # 缺失基数或零基数严格标缺失，绝不用 SJLTZ 顶替
                item["deduct_yoy"] = ""
                item["deduct_verified"] = "0"

        return {
            "ok": True,
            "universe_complete": cpd_ok and len(merged) >= min_complete_mainboard,
            "report_date": rdate,
            "verified_deduct_count": verified_cnt,
            "merged": merged,
            "error": "",
        }

    return {
        "ok": False,
        "universe_complete": False,
        "report_date": "",
        "merged": {},
        "error": "未找到完整覆盖全沪深主板的季报报告期（已保留原有缓存，未覆盖股票池）",
    }


def _persist_fundamentals_and_universe(sync_res: dict) -> None:
    """原子落盘已核验的 v2 财务缓存；仅当同步成功且股票池确认完整时才更新 universe.csv"""
    if sync_res.get("ok") is False:
        return
    merged = sync_res.get("merged") or {}
    if not merged:
        return
    if not TEST:
        store.verify()
    else:
        os.makedirs(STORAGE_DIR, exist_ok=True)
    tmp_fund = FUNDAMENTALS_CSV + ".tmp"
    cols = ["code", "ocf", "deduct_yoy", "deduct_profit", "deduct_prev_profit", "net_profit_yoy", "roe", "report_date", "deduct_verified", "sector"]
    with open(tmp_fund, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for item in merged.values():
            w.writerow({k: item.get(k, "") for k in cols})
    os.replace(tmp_fund, FUNDAMENTALS_CSV)

    if sync_res.get("universe_complete"):
        tmp_u = UNIVERSE_CSV + ".tmp"
        with open(tmp_u, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["code", "name", "ex", "sector"])
            w.writeheader()
            for item in merged.values():
                w.writerow({k: item[k] for k in ("code", "name", "ex", "sector")})
        os.replace(tmp_u, UNIVERSE_CSV)


def start_fundamentals_update() -> dict:
    """后台一键抓取全沪深主板行业分类、每股经营现金流、已核验扣非归母净利同比与真实流通股本并原子缓存到本地 CSV"""
    with _FUND_LOCK:
        if FUND_STATE["running"]:
            return dict(FUND_STATE)
        FUND_STATE.update({"running": True, "done": 5, "total": 100, "message": "正在连接东方财富数据中心（核验真实扣非同比）...", "finished_at": ""})

    def _worker():
        try:
            def _on_prog(pct, msg):
                FUND_STATE["done"] = pct
                FUND_STATE["message"] = msg

            sync_res = _sync_mainboard_from_datacenter(progress_cb=_on_prog)
            if sync_res.get("ok") and sync_res.get("merged"):
                merged = sync_res["merged"]
                rdate = sync_res["report_date"]
                v_cnt = sync_res.get("verified_deduct_count", 0)
                _persist_fundamentals_and_universe(sync_res)

                FUND_STATE["done"] = 80
                FUND_STATE["message"] = f"已核验 {rdate} 扣非同比（{v_cnt}/{len(merged)} 只），正在同步真实流通股本..."

                def _on_float_prog(done_c, tot_c, got_n):
                    FUND_STATE["done"] = min(98, 80 + int((done_c / max(1, tot_c)) * 18))
                    FUND_STATE["message"] = f"正在同步真实流通股本（{got_n}/{len(merged)} 只）..."

                try:
                    fetch_batch_real_turnovers(list(merged.keys()), progress_cb=_on_float_prog)
                except Exception:
                    pass

                save_settings({"data": {"last_fundamentals_date": now_beijing().date().isoformat()}})
                FUND_STATE["done"] = 100
                FUND_STATE["message"] = f"✅ 季报、行业与扣非同比核验完成（报告期 {rdate}）：主板 {len(merged)} 只，扣非已核验 {v_cnt} 只！"
            else:
                FUND_STATE["done"] = 0
                FUND_STATE["message"] = f"⚠ {sync_res.get('error') or '未能获取到完整季报数据，已保留旧缓存，请稍后重试。'}"
        except Exception as e:
            FUND_STATE["message"] = f"财报缓存更新异常：{e}"
        finally:
            FUND_STATE["running"] = False
            FUND_STATE["finished_at"] = dt.datetime.now().strftime("%H:%M:%S")

    threading.Thread(target=_worker, daemon=True).start()
    return dict(FUND_STATE)


def get_fundamentals_status() -> dict:
    return dict(FUND_STATE)

