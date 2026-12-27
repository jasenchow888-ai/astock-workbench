"""v1.7.0 全市场盘中机会监控与实盘候选复核引擎（独立线程、独立限流、默认工程观察模式）

架构边界与铁律：
1. 与 backend/monitor.py 实盘持仓风控完全隔离：独立线程、独立锁、独立网络通道组 route_group="scanner"；
   发生 429 限流或降级时仅影响扫描自身，绝不污染 domestic 持仓风控链路。
2. 严禁自动交易、严禁模拟盘门槛、严禁按日期自动解锁正式推送（push_live_enabled 默认 False，须用户验收后手动开启）。
3. 严禁假数据/演示数据进入终审；严格执行方案 A（结构硬止损 3%~7.5% + 真实前 60 日高点×0.99 + 硬止损净亏 ≤ 预算 + 精确 Decimal 净盈亏比 ≥ 1.5）。
4. 严格执行时段窗口（09:55-11:30、13:00-14:50）、原子额度（上午≤2/下午≤2/全天≤3/每股≤1）、共享资金互斥与重启持久化作废。
"""
import datetime as dt
import math
import statistics
import threading
import time
import uuid

from backend.db import (
    add_alert,
    get_active_reserved_cash,
    get_quota_usage,
    get_settings,
    is_code_voided_today,
    list_opportunity_events,
    record_daily_void,
    reserve_opportunity_event,
    update_opportunity_delivery,
)
from backend.market_data import (
    BJ_TZ,
    evaluate_dual_freshness,
    fetch_intraday_m1_ohlc,
    fetch_intraday_series,
    fetch_live_quotes_strict,
    fetch_recent_announcements,
    now_beijing,
)
from backend.monitor import _enabled_external_channels, _is_high_open_gt_3pct, dispatch_external_notification
from backend.net import get_route_diagnostics
from backend.strategies import (
    build_daily_reachable_universe,
    build_structural_opportunity_plan,
    get_market_session_info,
    get_market_thermometer,
    get_real_portfolio_exposure,
    update_shared_market_state,
)

_SCANNER_LOCK = threading.Lock()
_SCANNER_STOP_EVENT = threading.Event()
_SCANNER_THREAD: threading.Thread | None = None

# In-memory daily state (rebuilt on date change or manual reload; persistent voids & quotas live in SQLite)
_UNIVERSE_CACHE: dict = {"trade_date": "", "data": None}
_STAGE1_TRACKERS: dict[tuple[str, str], dict] = {}
_M1_CACHE: dict[tuple[str, str, str], dict] = {}  # (date, code, latest_min_key) -> result
_PENDING_RETRY_CANCELLED = False

SCANNER_STATE: dict = {
    "running": False,
    "enabled": True,
    "push_live_enabled": False,
    "trade_date": "",
    "total_universe": 0,
    "reachable_count": 0,
    "pending_review_count": 0,
    "strategy_counts": {},
    "missing_fundamental_warnings": {},
    "last_round_at": "",
    "last_success_at": "",
    "last_duration_sec": 0.0,
    "effective_poll_sec": 60,
    "coverage_pct": 0.0,
    "valid_count": 0,
    "suspended_count": 0,
    "missing_count": 0,
    "rate_limited": False,
    "degrade_reason": "",
    "last_summary": "全市场盘中机会监控尚未启动",
    "stage1_candidates": [],
    "tail_v2_previews": [],
    "dual_freshness_stats": {
        "strict_pass": 0,
        "strict_reject_wide_pass": 0,
        "both_reject": 0,
        "max_idx_age_sec": 0.0,
        "max_stk_age_sec": 0.0,
        "max_skew_sec": 0.0,
        "sample_timelines": [],
    },
    "req_counts": {
        "quote_batches": 0,
        "m1_reqs": 0,
        "minute_reqs": 0,
        "ann_reqs": 0,
        "failures": 0,
    },
}


def reset_scanner_runtime_state() -> None:
    """仅用于隔离测试或新交易日重置内存缓存（不清空 SQLite 持久化记录）"""
    _SCANNER_STOP_EVENT.clear()
    with _SCANNER_LOCK:
        _UNIVERSE_CACHE["trade_date"] = ""
        _UNIVERSE_CACHE["data"] = None
        _STAGE1_TRACKERS.clear()
        _M1_CACHE.clear()
        SCANNER_STATE["stage1_candidates"] = []
        SCANNER_STATE["tail_v2_previews"] = []
        SCANNER_STATE["dual_freshness_stats"] = {
            "strict_pass": 0,
            "strict_reject_wide_pass": 0,
            "both_reject": 0,
            "max_idx_age_sec": 0.0,
            "max_stk_age_sec": 0.0,
            "max_skew_sec": 0.0,
            "sample_timelines": [],
        }
        SCANNER_STATE["req_counts"] = {
            "quote_batches": 0,
            "m1_reqs": 0,
            "minute_reqs": 0,
            "ann_reqs": 0,
            "failures": 0,
        }


def _session_bucket_for_time(now_dt: dt.datetime) -> tuple[bool, str, str]:
    """核验北京时间是否处于新机会提醒允许窗口：
    - 上午：09:55 <= t < 11:30 -> ("morning")
    - 下午：13:00 <= t < 14:50 -> ("afternoon")
    """
    mins = now_dt.hour * 60 + now_dt.minute
    if 9 * 60 + 55 <= mins < 11 * 60 + 30:
        return True, "morning", "上午可推送窗口(09:55–11:30)"
    if 13 * 60 <= mins < 14 * 60 + 50:
        return True, "afternoon", "下午可推送窗口(13:00–14:50)"
    if 9 * 60 + 25 <= mins < 9 * 60 + 55:
        return False, "morning_guard", "早盘保护期(09:25–09:55)，仅观察与记录作废"
    if 11 * 60 + 30 <= mins < 13 * 60:
        return False, "lunch", "午间休市"
    if mins >= 14 * 60 + 50:
        return False, "tail_cutoff", "已过 14:50 新机会截止时间"
    return False, "closed", "非交易时段"


def _expected_trading_minutes_between(start_hhmm: str, end_hhmm: str) -> list[str]:
    """返回同一半场（上午 09:31..11:30 或下午 13:01..15:00）内闭区间的标准 1 分钟结束时间戳列表，绝不跨越午休拼接"""
    try:
        sh, sm = int(start_hhmm[:2]), int(start_hhmm[3:5])
        eh, em = int(end_hhmm[:2]), int(end_hhmm[3:5])
    except Exception:
        return []
    s_min = sh * 60 + sm
    e_min = eh * 60 + em
    if e_min < s_min:
        return []
    # Do not stitch across lunch break (11:30 -> 13:01)
    if s_min <= 11 * 60 + 30 and e_min >= 13 * 60 + 1:
        return []
    out = []
    for m in range(s_min, e_min + 1):
        out.append(f"{m // 60:02d}:{m % 60:02d}")
    return out


def verify_m1_stabilization(
    m1_bars: list[dict],
    minute_series: list[dict],
    now_bj: dt.datetime,
    *,
    effective_at_hhmm: str | None = None,
    invalid_price: float | None = None,
    settle_delay_sec: int = 15,
    rebound_pct: float = 0.3,
) -> dict:
    """阶段二核心纯函数：严格验证真实 1 分钟 K 线回踩企稳 + 同分钟交易所累计成交额 VWAP 回收。

    规则（对齐 GPT v0.4 第 3①、3③ 节）：
    1. 仅使用当日且已确认完成的 1 分钟 K 线（bar_end_dt + settle_delay_sec <= now_bj），绝不用未走完的当前分钟；
    2. 按半场核验分钟连续性（绝不跨 11:30–13:00 午休拼接），近 15 根内缺失 >= 2 根直接判未核验不放行；
    3. 先验失效、再验企稳：
       - 若计划在某分钟中途生效（effective_at_hhmm），绝不拿更早分钟去判作废；
       - 若生效当分钟最低价 <= invalid_price，因单根 K 线无法证明先后顺序，判 ambiguous_mid_minute 仅观察；
       - 若生效之后任一已完成分钟最低价 <= invalid_price，判 voided=True 当日永久作废；
    4. 企稳条件：在有效观察区间内找到回踩低点所在分钟（完成后起算），之后连续 3 根已完成分钟均满足
       low >= pullback_low（创新低则重新计时），且第 3 根（最新已完成分钟）收盘价同时满足：
       - close >= pullback_low * (1 + rebound_pct / 100) （默认 +0.3%）
       - close >= 同分钟精确累计 VWAP（minute_series 中必须存在对应分钟的 exact_vwap，缺失或不同步均不放行）。
    """
    today_str = now_bj.date().isoformat()
    now_min = now_bj.hour * 60 + now_bj.minute
    in_afternoon = now_min >= 13 * 60

    # 1) Filter to today's strictly completed bars (bar_end + settle_delay_sec <= now_bj)
    completed: list[dict] = []
    for b in m1_bars or []:
        if str(b.get("date") or "") != today_str:
            continue
        hhmm = str(b.get("hhmm") or "")
        if len(hhmm) != 5 or ":" not in hhmm:
            continue
        try:
            bh, bm = int(hhmm[:2]), int(hhmm[3:5])
        except Exception:
            continue
        bar_end_dt = dt.datetime(now_bj.year, now_bj.month, now_bj.day, bh, bm, 0, tzinfo=BJ_TZ)
        if bar_end_dt + dt.timedelta(seconds=int(settle_delay_sec)) > now_bj:
            continue
        # Session isolation: if afternoon, only confirm within afternoon session (do not stitch lunch)
        bar_min = bh * 60 + bm
        if in_afternoon and bar_min <= 11 * 60 + 30:
            continue
        if (not in_afternoon) and bar_min >= 13 * 60:
            continue
        completed.append(b)

    completed.sort(key=lambda x: str(x.get("hhmm") or ""))
    if len(completed) < 4:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": f"本半场已完成1分钟K线不足4根({len(completed)}根)",
            "completed_count": len(completed),
            "m1_gap_count": 0,
        }

    # 2) Check minute continuity in recent 15 trading minutes (strictly no >=2 missing bars)
    recent = completed[-15:]
    expected_mins = _expected_trading_minutes_between(recent[0]["hhmm"], recent[-1]["hhmm"])
    present_set = {b["hhmm"] for b in recent}
    missing_mins = [m for m in expected_mins if m not in present_set]
    if not expected_mins or len(missing_mins) >= 2:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": f"1分钟K线缺口过多（近15根缺失 {len(missing_mins)} 根：{','.join(missing_mins[:4])}），未核验不放行",
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    # 3) Check post-effective invalidation BEFORE checking stabilization
    if invalid_price is not None and float(invalid_price) > 0 and effective_at_hhmm:
        inv_p = float(invalid_price)
        for b in completed:
            hhmm = b["hhmm"]
            if hhmm < effective_at_hhmm:
                continue
            if hhmm == effective_at_hhmm:
                if float(b["low"]) <= inv_p:
                    return {
                        "ok": False,
                        "voided": False,
                        "ambiguous_mid_minute": True,
                        "reason": f"计划于 {effective_at_hhmm} 分钟中途生效且该分钟最低价 {b['low']:.2f} ≤ 失效价 {inv_p:.2f}，先后顺序无法证明，降级观察",
                        "completed_count": len(completed),
                        "m1_gap_count": len(missing_mins),
                    }
            else:
                if float(b["low"]) <= inv_p:
                    return {
                        "ok": False,
                        "voided": True,
                        "ambiguous_mid_minute": False,
                        "reason": f"生效后已完成分钟 {hhmm} 最低价 {b['low']:.2f} 跌破失效价 {inv_p:.2f}，当日作废",
                        "triggered_price": float(b["low"]),
                        "triggered_hhmm": hhmm,
                        "completed_count": len(completed),
                        "m1_gap_count": len(missing_mins),
                    }

    # 4) Build exact minute -> cumulative VWAP map from minute_series
    vwap_map: dict[str, float] = {}
    for pt in minute_series or []:
        t_lbl = str(pt.get("time") or "")
        if len(t_lbl) == 4 and t_lbl.isdigit():
            t_lbl = f"{t_lbl[:2]}:{t_lbl[2:]}"
        avg_v = pt.get("avg")
        if t_lbl and avg_v is not None and float(avg_v) > 0:
            vwap_map[t_lbl] = float(avg_v)

    # 5) Scan completed bars (preferring post-effective window if available, else recent 30 bars)
    #    Find the pullback low and verify 3 consecutive completed bars strictly AFTER pullback_low bar
    #    with low >= pullback_low (resetting whenever a new lower low appears!).
    scan_bars = completed[-30:]
    if effective_at_hhmm:
        post_bars = [b for b in completed if b["hhmm"] > effective_at_hhmm]
        if len(post_bars) >= 4:
            scan_bars = post_bars[-30:]

    # Track running lowest completed bar and consecutive non-breaking bars after it
    low_val = float(scan_bars[0]["low"])
    low_idx = 0
    for idx in range(1, len(scan_bars)):
        cur_low = float(scan_bars[idx]["low"])
        if cur_low < low_val:
            low_val = cur_low
            low_idx = idx

    # Also allow localized pullback in the trailing window (e.g., last 10 bars) if global low was early
    # Wait: if the lowest bar in scan_bars has < 3 bars after it, check if it broke low recently -> NOT stabilized yet!
    bars_after_low = len(scan_bars) - 1 - low_idx
    if bars_after_low < 3:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": f"回踩低点({low_val:.2f} @ {scan_bars[low_idx]['hhmm']})后仅完成 {bars_after_low} 根分钟线（需连续3根不破新低）",
            "pullback_low": low_val,
            "pullback_low_time": scan_bars[low_idx]["hhmm"],
            "confirm_bars_count": bars_after_low,
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    # Verify the last 3 completed bars have zero breaks below low_val AND no gap among them
    confirm_bars = scan_bars[-3:]
    if any(float(b["low"]) < low_val - 1e-9 for b in confirm_bars):
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": "最近3根已完成分钟线存在破位新低，重新计时",
            "pullback_low": low_val,
            "pullback_low_time": scan_bars[low_idx]["hhmm"],
            "confirm_bars_count": 0,
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    c_expected = _expected_trading_minutes_between(confirm_bars[0]["hhmm"], confirm_bars[-1]["hhmm"])
    if len(c_expected) != 3:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": "企稳确认的连续3根分钟线不连续或跨午休，不放行",
            "pullback_low": low_val,
            "pullback_low_time": scan_bars[low_idx]["hhmm"],
            "confirm_bars_count": bars_after_low,
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    last_bar = confirm_bars[-1]
    last_hhmm = last_bar["hhmm"]
    last_close = float(last_bar["close"])
    min_rebound_close = low_val * (1.0 + float(rebound_pct) / 100.0)
    if last_close < min_rebound_close - 1e-6:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": f"最新已完成分钟({last_hhmm})收盘 {last_close:.2f} 距回踩低点 {low_val:.2f} 反弹不足 +{rebound_pct:.1f}%",
            "pullback_low": low_val,
            "pullback_low_time": scan_bars[low_idx]["hhmm"],
            "last_bar_time": last_hhmm,
            "last_bar_close": last_close,
            "confirm_bars_count": bars_after_low,
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    # Exact VWAP alignment at the exact same completed minute (NO fallback to stale/other-minute VWAP!)
    vwap_at_bar = vwap_map.get(last_hhmm)
    if vwap_at_bar is None or vwap_at_bar <= 0:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": f"缺少与 {last_hhmm} 分钟对齐的精确累计 VWAP 数据（不同步不放行）",
            "pullback_low": low_val,
            "pullback_low_time": scan_bars[low_idx]["hhmm"],
            "last_bar_time": last_hhmm,
            "last_bar_close": last_close,
            "vwap_at_bar": None,
            "confirm_bars_count": bars_after_low,
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    if last_close < vwap_at_bar - 1e-6:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": f"最新已完成分钟({last_hhmm})收盘 {last_close:.2f} 尚未收回同分钟精确分时均价({vwap_at_bar:.3f})",
            "pullback_low": low_val,
            "pullback_low_time": scan_bars[low_idx]["hhmm"],
            "last_bar_time": last_hhmm,
            "last_bar_close": last_close,
            "vwap_at_bar": round(vwap_at_bar, 4),
            "confirm_bars_count": bars_after_low,
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    return {
        "ok": True,
        "voided": False,
        "ambiguous_mid_minute": False,
        "reason": f"回踩低点 {low_val:.2f}({scan_bars[low_idx]['hhmm']}) 后连续 {bars_after_low} 根已完成分钟未破新低，{last_hhmm} 收 {last_close:.2f} 已收回同分钟分时均价 {vwap_at_bar:.3f}",
        "pullback_low": round(low_val, 2),
        "pullback_low_time": scan_bars[low_idx]["hhmm"],
        "last_bar_time": last_hhmm,
        "last_bar_close": round(last_close, 2),
        "vwap_at_bar": round(vwap_at_bar, 4),
        "confirm_bars_count": bars_after_low,
        "completed_count": len(completed),
        "m1_gap_count": len(missing_mins),
    }


def evaluate_stage1_for_code(
    pre: dict,
    q: dict,
    strategy_params: dict[str, dict],
    strategy_engines: dict[str, str],
    trade_date: str,
    now_str: str,
) -> dict:
    """用动态可达池预计算项 + 实时快照评估单只股票的阶段一命中状态（零经验剪枝、严格 AND）。
    返回 {"matched_v1": bool, "matched_v2_tail": bool, "voided": bool, "ex_rights": bool, ...}
    """
    code = pre["code"]
    if not q or not q.get("is_live") or q.get("is_demo"):
        return {"status": "missing", "reason": "缺少有效实时快照"}
    if q.get("is_suspended"):
        return {"status": "suspended", "reason": "今日停牌/零成交"}

    price = float(q.get("price") or 0.0)
    open_p = float(q.get("open") or 0.0)
    prev_c_q = float(q.get("prev_close") or 0.0)
    if price <= 0 or prev_c_q <= 0:
        return {"status": "invalid", "reason": "现价或昨收无效"}

    # Ex-rights / price-basis mismatch guard (> 2% discrepancy vs local CSV prev_close)
    prev_c_local = float(pre.get("prev_close_local") or 0.0)
    if prev_c_local > 0 and abs(prev_c_q / prev_c_local - 1.0) > 0.02:
        return {
            "status": "ex_rights",
            "reason": f"实时昨收({prev_c_q:.2f})与本地前收({prev_c_local:.2f})偏差>2%，疑似除权除息，转待核查",
        }

    # High-open strictly > 3% (integer cents) -> persist void IMMEDIATELY regardless of market light/time!
    if _is_high_open_gt_3pct(open_p, prev_c_q):
        record_daily_void(
            trade_date,
            code,
            "high_open",
            source="dynamic",
            invalid_price=round(prev_c_q * 1.03, 2),
            triggered_price=open_p,
            triggered_at=now_str,
        )
        return {"status": "voided", "reason": f"今日高开超+3%({open_p:.2f}/{prev_c_q:.2f})，当日作废"}

    if is_code_voided_today(trade_date, code):
        return {"status": "voided", "reason": "当日已触发作废纪律"}

    # Exact live indicators
    ma5_live = (pre["sum_prev4"] + price) / 5.0
    ma10_live = (pre["sum_prev9"] + price) / 10.0
    ma20_live = (pre["sum_prev19"] + price) / 20.0
    ma60_live = (pre["sum_prev59"] + price) / 60.0
    chg_pct = round((price / prev_c_q - 1.0) * 100.0, 2)

    # Exact vol20_live with IDENTICAL 2-decimal rounding parity to strategies.compute_indicators!
    prev19_rets = pre.get("prev19_rets") or []
    if len(prev19_rets) >= 19 and prev_c_local > 0:
        r_today = price / prev_c_local - 1.0
        vol20_live = round(statistics.stdev([*prev19_rets[-19:], r_today]) * 100.0, 2)
    else:
        vol20_live = 0.0

    # Exact amt20_live (ONLY real amounts; NEVER synthetic estimate!)
    raw_amt_yuan = float(q.get("amount") or 0.0)
    if int(pre.get("real_amt_days_prev19") or 0) == 19 and raw_amt_yuan > 0:
        amt20_live_yi = round((float(pre["sum_amt_prev19"]) + raw_amt_yuan) / 20.0 / 1e8, 3)
    else:
        amt20_live_yi = None

    v_ratio_raw = q.get("v_ratio")
    v_ratio_live = float(v_ratio_raw) if (v_ratio_raw is not None and float(v_ratio_raw) > 0) else None
    turnover_raw = q.get("turnover")
    turnover_live = float(turnover_raw) if (turnover_raw is not None and float(turnover_raw) > 0) else None

    prior_60d_high = pre.get("prior_60d_high")
    dist_to_high_pct = (
        round((prior_60d_high / price - 1.0) * 100.0, 2)
        if (prior_60d_high is not None and prior_60d_high > price)
        else None
    )

    matched_v1 = False
    v1_pattern_upper = None
    v1_strategy_id = ""
    matched_v2_tail = False
    v2_strategy_id = ""

    for sid in pre.get("strategies") or []:
        p = strategy_params.get(sid) or {}
        et = strategy_engines.get(sid) or sid

        min_price = float(p.get("min_price", 0) or 0)
        max_price = float(p.get("max_price", 9999) or 9999)
        if not (min_price <= price <= max_price):
            continue
        if not (float(p.get("min_day_chg", -20)) <= chg_pct <= float(p.get("max_day_chg", 20))):
            continue
        if bool(p.get("require_above_ma60", True)) and price < ma60_live:
            continue
        if vol20_live > float(p.get("max_vol20_pct", 100)):
            continue
        min_amt = float(p.get("min_amt20_yi", 0) or 0)
        if min_amt > 0 and (amt20_live_yi is None or amt20_live_yi < min_amt):
            continue
        min_turn = float(p.get("min_turnover", 0) or 0)
        max_turn = float(p.get("max_turnover", 100) or 100)
        if (min_turn > 0 or max_turn < 100) and (turnover_live is None or not (min_turn <= turnover_live <= max_turn)):
            continue
        min_dist = float(p.get("min_dist_to_high_pct", 0) or 0)
        if min_dist > 0 and (dist_to_high_pct is None or dist_to_high_pct < min_dist):
            continue

        pb_ma = int(p.get("pullback_ma", 10))
        ma_ref = {5: ma5_live, 10: ma10_live, 20: ma20_live}.get(pb_ma, ma10_live)
        band = float(p.get("pullback_band_pct", 3.0)) / 100.0
        near_ma = ma_ref > 0 and (ma_ref * (1.0 - band * 0.6)) <= price <= (ma_ref * (1.0 + band))
        max_vr = float(p.get("max_vol_ratio", 100) or 100)

        if et == "v1_ultrashort":
            # Intraday V1 strict AND: near_ma AND valid shrinking volume ratio <= max_vol_ratio!
            if (
                ma20_live >= ma60_live * 0.98
                and near_ma
                and v_ratio_live is not None
                and v_ratio_live <= max_vr
            ):
                matched_v1 = True
                v1_strategy_id = sid
                v1_pattern_upper = round(ma_ref * (1.0 + band), 2)
        elif et == "v2_slowbull":
            if ma20_live > ma60_live and near_ma and price >= open_p:
                if max_vr >= 99.0 or (v_ratio_live is not None and v_ratio_live <= max_vr):
                    matched_v2_tail = True
                    v2_strategy_id = sid

    return {
        "status": "ok",
        "code": code,
        "name": pre.get("name", code),
        "price": price,
        "open": open_p,
        "prev_close": prev_c_q,
        "chg_pct": chg_pct,
        "v_ratio": v_ratio_live,
        "turnover": turnover_live,
        "amt20_yi": amt20_live_yi,
        "vol20_pct": vol20_live,
        "ma5": round(ma5_live, 2),
        "ma10": round(ma10_live, 2),
        "ma20": round(ma20_live, 2),
        "ma60": round(ma60_live, 2),
        "dist_to_high_pct": dist_to_high_pct,
        "matched_v1": matched_v1,
        "v1_strategy_id": v1_strategy_id,
        "v1_pattern_upper": v1_pattern_upper,
        "matched_v2_tail": matched_v2_tail,
        "v2_strategy_id": v2_strategy_id,
    }


def format_opportunity_phone_message(
    *,
    strategy_label: str,
    code: str,
    name: str,
    now_dt: dt.datetime,
    mkt: dict,
    m1_res: dict,
    struct_plan: dict,
    idx_quote_time: str,
    stk_quote_time: str,
    ann_checked_at: str,
    is_shadow: bool = False,
) -> tuple[str, str]:
    """严格按 GPT v0.4 第 2 节格式，由同一次终审结果直接生成手机复核文案（绝不拼接过期数字）"""
    p = struct_plan["plan"]
    prev_c = mkt.get("prev_close") or {}
    prev_l = prev_c.get("light") or "未知"
    today_l = mkt.get("light") or "未知"
    ma_rel = mkt.get("ma_relation") or ""
    fresh_lbl = "盘中未确认收盘" if mkt.get("is_intraday") else (mkt.get("freshness_label") or "")

    prefix = "【工程观察拟推送｜" if is_shadow else "【"
    title = f"{prefix}{strategy_label} 候选复核｜{name}({code})】"

    max_buy = struct_plan["max_buy_price"]
    rr_ceil = struct_plan["rr_fee_max_buy"]
    pat_ceil = struct_plan["pattern_upper_bound"]
    ceil_note = f"最高允许买价 {max_buy:.2f} 元（费用与盈亏比上限 {rr_ceil:.2f} 元"
    if pat_ceil is not None:
        ceil_note += f"，形态上沿 {pat_ceil:.2f} 元，取较低者"
    ceil_note += "）"

    lines = [
        f"{title} {now_dt.strftime('%H:%M:%S')} · 昨收{prev_l} / 今日{today_l}({ma_rel})，{fresh_lbl}",
        f"入选原因：{m1_res['reason']}。指数源时间 {idx_quote_time}，个股源时间 {stk_quote_time}。",
        f"参考买价(卖一/现价) {struct_plan['buy_price']:.2f} 元 × {p['rec_shares']} 股｜软止损 {struct_plan['soft_stop']:.2f} 元(60%)｜硬止损 {struct_plan['hard_stop']:.2f} 元(-{struct_plan['stop_width_pct']:.2f}%)｜目标 {struct_plan['target_price']:.2f} 元(前60日高×0.99)。",
        f"计划硬止损净亏 {p['hard_net_loss']:.2f} 元｜目标扣费净赚 {p['target_net_profit']:.2f} 元｜精确扣费净比 {p['exact_rr']:.4f}。",
        f"{ceil_note}。",
        f"失效条件：盘中跌破 {struct_plan['hard_stop']:.2f} 元、超价高于 {max_buy:.2f} 元、大盘转红或过 14:50 即作废。",
        f"公告核验：近30天完整无高危（核验于 {ann_checked_at}）。",
        "风险提示：此为人工复核提醒，非交易指令；T+1/跳空可能导致实际亏损超计划预算，请在申万宏源App核对最新行情与可用资金后自主决定。",
    ]
    return title, "\n".join(lines)


def _record_freshness_metrics(dual: dict, code: str, now_dt: dt.datetime, outcome: str) -> None:
    st = SCANNER_STATE["dual_freshness_stats"]
    if dual["strict_ok"]:
        st["strict_pass"] += 1
    elif dual["wide_ok"]:
        st["strict_reject_wide_pass"] += 1
    else:
        st["both_reject"] += 1
    if dual["idx_age_sec"] is not None:
        st["max_idx_age_sec"] = max(float(st["max_idx_age_sec"]), float(dual["idx_age_sec"]))
    if dual["stk_age_sec"] is not None:
        st["max_stk_age_sec"] = max(float(st["max_stk_age_sec"]), float(dual["stk_age_sec"]))
    if dual["skew_sec"] is not None:
        st["max_skew_sec"] = max(float(st["max_skew_sec"]), float(dual["skew_sec"]))
    tl = st["sample_timelines"]
    tl.append(
        {
            "time": now_dt.strftime("%H:%M:%S"),
            "code": code,
            "idx_age_sec": dual["idx_age_sec"],
            "stk_age_sec": dual["stk_age_sec"],
            "skew_sec": dual["skew_sec"],
            "strict_ok": dual["strict_ok"],
            "wide_ok": dual["wide_ok"],
            "outcome": outcome,
        }
    )
    if len(tl) > 50:
        del tl[:-50]


def audit_and_dispatch_candidate(
    pre: dict,
    stage1_res: dict,
    m1_res: dict,
    now_dt: dt.datetime,
    *,
    strategy_id: str = "v1_ultrashort",
    effective_at_hhmm: str | None = None,
) -> dict:
    """单次同源终审 + 方案 A 精确核算 + 共享资金互斥 + 原子额度占位 + 工程观察/实盘分发。
    所有终审数据均取自同一轮次最新有效报价与完整公告，绝不混用过期缓存。
    """
    code = pre["code"]
    name = pre.get("name", code)
    today_str = now_dt.date().isoformat()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    settings = get_settings()
    acct_cfg = settings["account"]
    disc_cfg = settings.get("discovery", {})
    is_shadow = not bool(disc_cfg.get("push_live_enabled", False))
    stop_min_pct = float(disc_cfg.get("struct_stop_min_pct", 3.0))
    stop_max_pct = float(disc_cfg.get("struct_stop_max_pct", 7.5))
    soft_ratio = float(disc_cfg.get("soft_stop_ratio", 0.6))

    in_window, bucket, win_reason = _session_bucket_for_time(now_dt)
    if not in_window:
        return {"ok": False, "status": "outside_window", "reason": win_reason}

    if is_code_voided_today(today_str, code):
        return {"ok": False, "status": "voided", "reason": "当日已触发作废纪律"}

    # 1) Single combined final quote fetch (index + stock together for minimal skew!)
    SCANNER_STATE["req_counts"]["quote_batches"] += 1
    q_pack = fetch_live_quotes_strict([code], include_index=True, route_group="scanner", max_workers=1)
    if q_pack.get("rate_limited"):
        SCANNER_STATE["req_counts"]["failures"] += 1
        return {"ok": False, "status": "rate_limited", "reason": "终审报价触发限流"}
    idx_q = q_pack.get("index_quote")
    stk_q = (q_pack.get("quotes") or {}).get(code)

    # 2) Dual freshness gate (always collect strict & wide stats; push strictly on strict_ok!)
    dual = evaluate_dual_freshness(idx_q, stk_q, now_bj=now_dt)
    if not dual["strict_ok"]:
        _record_freshness_metrics(dual, code, now_dt, "rejected_freshness")
        return {"ok": False, "status": "stale_quote", "reason": f"终审时效未过严组门槛：{dual['strict_reason']}", "dual": dual}

    # 3) Live market light re-verification using this exact fresh index quote
    mkt = get_market_thermometer(
        now_bj=now_dt,
        allow_live_fetch=False,
        max_stale_seconds=30,
        require_afternoon_fresh=True,
        live_index_quote=idx_q,
    )
    if now_dt.date() == now_beijing().date():
        update_shared_market_state(mkt)

    if not mkt.get("v1_eligible", False):
        _record_freshness_metrics(dual, code, now_dt, f"blocked_market_{mkt.get('level')}")
        return {
            "ok": False,
            "status": "market_blocked",
            "reason": f"大盘状态({mkt.get('light')}/{mkt.get('freshness_label')})禁止新入场提醒",
            "market": mkt,
        }

    # 4) Complete 30-day announcement audit (incomplete / error / risk -> local observe ONLY!)
    SCANNER_STATE["req_counts"]["ann_reqs"] += 1
    ann = fetch_recent_announcements(code, days=30)
    ann_checked_at = now_dt.strftime("%H:%M:%S")
    if (not ann) or ann.get("status") != "clean" or (not bool(ann.get("complete", False))):
        _record_freshness_metrics(dual, code, now_dt, "blocked_announcement")
        reason = f"公告排雷未通过或分页不完整({(ann or {}).get('summary', '拉取失败')})，仅本地观察"
        sig_id = f"{today_str}:{code}:ann_obs:{now_dt.strftime('%H%M')}"
        reserve_opportunity_event(
            {
                "signal_id": sig_id,
                "trade_date": today_str,
                "code": code,
                "name": name,
                "strategy_id": strategy_id,
                "source": "dynamic",
                "session_bucket": bucket,
                "status": "observed",
                "delivery_status": "none",
                "buy_price": float(stk_q.get("ask1") or stk_q.get("price") or 0),
                "market_prev_light": (mkt.get("prev_close") or {}).get("light", ""),
                "market_today_light": mkt.get("light", ""),
                "idx_quote_time": str(idx_q.get("time") or ""),
                "stk_quote_time": str(stk_q.get("time") or ""),
                "ann_checked_at": ann_checked_at,
                "reason_text": m1_res.get("reason", ""),
                "reject_reason": reason,
                "created_at": now_str,
            },
            consume_quota=False,
        )
        return {"ok": False, "status": "observed", "reason": reason}

    # 5) Executable conservative buy price (ask1 if > 0 else latest live price; NEVER stale low!)
    ask1 = float(stk_q.get("ask1") or 0.0)
    last_p = float(stk_q.get("price") or 0.0)
    ref_buy_price = round(ask1 if ask1 > 0 else last_p, 2)
    if ref_buy_price <= 0:
        return {"ok": False, "status": "invalid_price", "reason": "终审无有效可成交买价"}

    # 6) Structural Plan A + Shared-Cash Mutual Exclusion
    used_mv, same_code_mv = get_real_portfolio_exposure(code_for_same=code)
    total_asset = float(acct_cfg.get("total_asset", 7700.0))
    base_cash = max(0.0, round(total_asset - used_mv, 2))
    reserved_cash, _ = get_active_reserved_cash(today_str, include_shadow=is_shadow)

    base_struct = build_structural_opportunity_plan(
        buy_price=ref_buy_price,
        pullback_low=float(m1_res["pullback_low"]),
        prev_5d_low=float(pre["prev_5d_low"]),
        prior_60d_high=pre.get("prior_60d_high"),
        insufficient_history_60=bool(pre.get("insufficient_history_60", False)),
        acct_cfg=acct_cfg,
        used_mv=used_mv,
        same_code_mv=same_code_mv,
        available_cash=base_cash,
        market=mkt,
        pattern_upper_bound=stage1_res.get("v1_pattern_upper"),
        stop_min_pct=stop_min_pct,
        stop_max_pct=stop_max_pct,
        soft_ratio=soft_ratio,
        is_demo_data=False,
    )

    if not base_struct["eligible"]:
        _record_freshness_metrics(dual, code, now_dt, "observed_plan_rejected")
        sig_id = f"{today_str}:{code}:obs:{now_dt.strftime('%H%M')}"
        p_info = base_struct.get("plan") or {}
        reserve_opportunity_event(
            {
                "signal_id": sig_id,
                "trade_date": today_str,
                "code": code,
                "name": name,
                "strategy_id": strategy_id,
                "source": "dynamic",
                "session_bucket": bucket,
                "status": "observed",
                "delivery_status": "none",
                "buy_price": ref_buy_price,
                "max_buy_price": base_struct.get("max_buy_price") or 0.0,
                "soft_stop": base_struct.get("soft_stop") or 0.0,
                "hard_stop": base_struct.get("hard_stop") or 0.0,
                "target_price": base_struct.get("target_price") or 0.0,
                "invalid_price": base_struct.get("hard_stop") or 0.0,
                "shares": p_info.get("rec_shares") or 0,
                "hard_net_loss": p_info.get("hard_net_loss") or 0.0,
                "target_net_profit": p_info.get("target_net_profit") or 0.0,
                "exact_rr": p_info.get("exact_rr") or 0.0,
                "market_prev_light": (mkt.get("prev_close") or {}).get("light", ""),
                "market_today_light": mkt.get("light", ""),
                "idx_quote_time": str(idx_q.get("time") or ""),
                "stk_quote_time": str(stk_q.get("time") or ""),
                "ann_checked_at": ann_checked_at,
                "reason_text": m1_res.get("reason", ""),
                "reject_reason": base_struct["reject_reason"],
                "created_at": now_str,
            },
            consume_quota=False,
        )
        return {"ok": False, "status": "observed", "reason": base_struct["reject_reason"], "struct_plan": base_struct}

    # Check shared-cash mutual exclusion against active un-released signals today!
    final_struct = base_struct
    if reserved_cash > 0:
        eff_cash = max(0.0, round(base_cash - reserved_cash, 2))
        eff_struct = build_structural_opportunity_plan(
            buy_price=ref_buy_price,
            pullback_low=float(m1_res["pullback_low"]),
            prev_5d_low=float(pre["prev_5d_low"]),
            prior_60d_high=pre.get("prior_60d_high"),
            insufficient_history_60=bool(pre.get("insufficient_history_60", False)),
            acct_cfg=acct_cfg,
            used_mv=used_mv,
            same_code_mv=same_code_mv,
            available_cash=eff_cash,
            market=mkt,
            pattern_upper_bound=stage1_res.get("v1_pattern_upper"),
            stop_min_pct=stop_min_pct,
            stop_max_pct=stop_max_pct,
            soft_ratio=soft_ratio,
            is_demo_data=False,
        )
        if not eff_struct["eligible"]:
            _record_freshness_metrics(dual, code, now_dt, "cash_conflict_standby")
            p_base = base_struct["plan"]
            need_cash = round(p_base["buy_amt"] + p_base["buy_fee"], 2)
            c_reason = f"共享可用资金互斥：本计划需 {need_cash:.2f} 元，今日未放弃候选已占位 {reserved_cash:.2f} 元，剩余可用约 {eff_cash:.2f} 元；暂列为互斥备选，不推送手机。"
            sig_id = f"{today_str}:{code}:standby:{now_dt.strftime('%H%M')}"
            reserve_opportunity_event(
                {
                    "signal_id": sig_id,
                    "trade_date": today_str,
                    "code": code,
                    "name": name,
                    "strategy_id": strategy_id,
                    "source": "dynamic",
                    "session_bucket": bucket,
                    "status": "cash_conflict_standby",
                    "delivery_status": "none",
                    "buy_price": ref_buy_price,
                    "max_buy_price": base_struct["max_buy_price"],
                    "soft_stop": base_struct["soft_stop"],
                    "hard_stop": base_struct["hard_stop"],
                    "target_price": base_struct["target_price"],
                    "invalid_price": base_struct["hard_stop"],
                    "shares": p_base["rec_shares"],
                    "hard_net_loss": p_base["hard_net_loss"],
                    "target_net_profit": p_base["target_net_profit"],
                    "exact_rr": p_base["exact_rr"],
                    "buy_amt": p_base["buy_amt"],
                    "reserved_cash": 0.0,
                    "cash_released": 1,
                    "market_prev_light": (mkt.get("prev_close") or {}).get("light", ""),
                    "market_today_light": mkt.get("light", ""),
                    "idx_quote_time": str(idx_q.get("time") or ""),
                    "stk_quote_time": str(stk_q.get("time") or ""),
                    "ann_checked_at": ann_checked_at,
                    "reason_text": m1_res.get("reason", ""),
                    "reject_reason": c_reason,
                    "created_at": now_str,
                },
                consume_quota=False,
            )
            return {"ok": False, "status": "cash_conflict_standby", "reason": c_reason, "struct_plan": base_struct}
        final_struct = eff_struct

    # 7) Format exact GPT Section 2 message from THIS single final audit snapshot
    p_fin = final_struct["plan"]
    need_cash_fin = round(p_fin["buy_amt"] + p_fin["buy_fee"], 2)
    idx_qt = str(idx_q.get("time") or "")
    stk_qt = str(stk_q.get("time") or "")
    strat_label = "V1" if "v1" in strategy_id else strategy_id
    title, msg = format_opportunity_phone_message(
        strategy_label=strat_label,
        code=code,
        name=name,
        now_dt=now_dt,
        mkt=mkt,
        m1_res=m1_res,
        struct_plan=final_struct,
        idx_quote_time=idx_qt,
        stk_quote_time=stk_qt,
        ann_checked_at=ann_checked_at,
        is_shadow=is_shadow,
    )

    sig_id = f"{today_str}:{code}:{strategy_id}:{uuid.uuid4().hex[:8]}"
    ev_payload = {
        "signal_id": sig_id,
        "trade_date": today_str,
        "code": code,
        "name": name,
        "strategy_id": strategy_id,
        "source": "dynamic",
        "session_bucket": bucket,
        "status": "shadow_ready" if is_shadow else "pending",
        "delivery_status": "shadow" if is_shadow else "pending",
        "buy_price": ref_buy_price,
        "max_buy_price": final_struct["max_buy_price"],
        "soft_stop": final_struct["soft_stop"],
        "hard_stop": final_struct["hard_stop"],
        "target_price": final_struct["target_price"],
        "invalid_price": final_struct["hard_stop"],
        "shares": p_fin["rec_shares"],
        "hard_net_loss": p_fin["hard_net_loss"],
        "target_net_profit": p_fin["target_net_profit"],
        "exact_rr": p_fin["exact_rr"],
        "buy_amt": p_fin["buy_amt"],
        "reserved_cash": need_cash_fin,
        "cash_released": 0,
        "market_prev_light": (mkt.get("prev_close") or {}).get("light", ""),
        "market_today_light": mkt.get("light", ""),
        "idx_quote_time": idx_qt,
        "stk_quote_time": stk_qt,
        "ann_checked_at": ann_checked_at,
        "reason_text": m1_res.get("reason", ""),
        "reject_reason": "",
        "payload": {
            "title": title,
            "message": msg,
            "dual_freshness": dual,
            "rr_fee_max_buy": final_struct["rr_fee_max_buy"],
            "pattern_upper_bound": final_struct["pattern_upper_bound"],
            "stop_width_pct": final_struct["stop_width_pct"],
            "m1_summary": m1_res,
            "local_confirmed_at": now_str,
            "platform_accepted_at": "",
            "phone_received_at": "未知（须真机人工核对）",
        },
        "created_at": now_str,
    }

    # 8) Atomic quota reservation BEFORE any network send!
    resv = reserve_opportunity_event(ev_payload, consume_quota=True, shadow_mode=is_shadow)
    if not resv.get("ok"):
        _record_freshness_metrics(dual, code, now_dt, f"quota_blocked_{resv.get('reason')}")
        return {"ok": False, "status": "quota_blocked", "reason": resv.get("message", "额度已满")}

    _record_freshness_metrics(dual, code, now_dt, "shadow_ready" if is_shadow else "live_dispatch")

    # Shadow / Engineering-Observe mode: NEVER push to phone; record cleanly for 1-day live audit!
    if is_shadow:
        return {
            "ok": True,
            "status": "shadow_ready",
            "signal_id": sig_id,
            "title": title,
            "message": msg,
            "struct_plan": final_struct,
            "dual": dual,
        }

    # Live Push mode (ONLY when user manually enabled push_live_enabled=True!)
    if _SCANNER_STOP_EVENT.is_set() or (not bool(get_settings().get("discovery", {}).get("enabled", True))):
        update_opportunity_delivery(
            sig_id,
            status="cancelled",
            delivery_status="cancelled",
            reject_reason="发现模块已关闭，取消待发任务",
            release_cash=True,
        )
        return {"ok": False, "status": "cancelled", "signal_id": sig_id, "reason": "发现模块已关闭"}

    enabled_chs = _enabled_external_channels(settings)
    if not enabled_chs:
        add_alert(code, name, "buy_hit", title, msg, ref_buy_price)
        update_opportunity_delivery(sig_id, status="sent", delivery_status="platform_accepted")
        return {
            "ok": True,
            "status": "sent",
            "delivery_status": "local_only",
            "signal_id": sig_id,
            "title": title,
            "message": msg,
            "struct_plan": final_struct,
        }

    try:
        accepted = dispatch_external_notification(title, msg)
        if accepted:
            add_alert(code, name, "buy_hit", title, msg, ref_buy_price)
            update_opportunity_delivery(sig_id, status="sent", delivery_status="platform_accepted")
            return {
                "ok": True,
                "status": "sent",
                "delivery_status": "platform_accepted",
                "accepted_channels": accepted,
                "signal_id": sig_id,
                "title": title,
                "message": msg,
                "struct_plan": final_struct,
            }
        # Explicit failure -> release quota & cash cleanly (NEVER consume quota on confirmed fail!)
        update_opportunity_delivery(
            sig_id,
            status="failed",
            delivery_status="failed",
            reject_reason="外部通知通道返回明确失败，已释放额度与资金占位",
            release_cash=True,
        )
        return {"ok": False, "status": "failed", "delivery_status": "failed", "signal_id": sig_id, "reason": "通道发送失败"}
    except Exception as e:
        # Timeout / unknown outcome -> KEEP quota occupied to prevent duplicate send on restart!
        update_opportunity_delivery(
            sig_id,
            status="unknown",
            delivery_status="unknown",
            reject_reason=f"发送超时或结果未知({e})，保留额度占位防重启重复发送",
            release_cash=False,
        )
        return {"ok": False, "status": "unknown", "delivery_status": "unknown", "signal_id": sig_id, "reason": str(e)}


def ensure_daily_universe(trade_date: str | None = None, *, force_rebuild: bool = False) -> dict:
    t_date = trade_date or now_beijing().date().isoformat()
    with _SCANNER_LOCK:
        if (not force_rebuild) and _UNIVERSE_CACHE["trade_date"] == t_date and _UNIVERSE_CACHE["data"] is not None:
            return _UNIVERSE_CACHE["data"]
    data = build_daily_reachable_universe(trade_date=t_date)
    with _SCANNER_LOCK:
        _UNIVERSE_CACHE["trade_date"] = t_date
        _UNIVERSE_CACHE["data"] = data
        SCANNER_STATE["trade_date"] = t_date
        SCANNER_STATE["total_universe"] = data["total_universe"]
        SCANNER_STATE["reachable_count"] = data["reachable_count"]
        SCANNER_STATE["pending_review_count"] = data["pending_review_count"]
        SCANNER_STATE["strategy_counts"] = data["strategy_counts"]
        SCANNER_STATE["missing_fundamental_warnings"] = data["missing_fundamental_warnings"]
    return data


def run_discovery_round(
    *,
    force: bool = False,
    now_bj: dt.datetime | None = None,
    universe_override: dict | None = None,
) -> dict:
    """执行一轮全市场动态可达池扫描（阶段一快照 -> 阶段二分钟企稳 -> 终审分发）。
    完全独立于 monitor.py 持仓风控，严禁阻塞或修改实盘账本。
    """
    t0 = time.perf_counter()
    now_dt = now_bj or now_beijing()
    today_str = now_dt.date().isoformat()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    settings = get_settings()
    disc_cfg = settings.get("discovery", {})
    enabled = bool(disc_cfg.get("enabled", True))
    push_live = bool(disc_cfg.get("push_live_enabled", False))
    SCANNER_STATE["enabled"] = enabled
    SCANNER_STATE["push_live_enabled"] = push_live

    if (not enabled) and (not force):
        SCANNER_STATE["last_summary"] = "全市场盘中发现已关闭（持仓风控与当日作废/额度继续生效）"
        return get_scanner_status(trade_date=today_str)

    session = get_market_session_info(now_bj=now_dt)
    if (not force) and (not session["is_open"]):
        SCANNER_STATE["last_summary"] = f"{session['status']}，全市场机会扫描待机中"
        return get_scanner_status(trade_date=today_str)

    univ = universe_override if universe_override is not None else ensure_daily_universe(today_str)
    rmap = univ.get("reachable_map") or {}
    codes = list(rmap.keys())
    if not codes:
        SCANNER_STATE["last_round_at"] = now_dt.strftime("%H:%M:%S")
        SCANNER_STATE["last_duration_sec"] = round(time.perf_counter() - t0, 2)
        SCANNER_STATE["degrade_reason"] = "可达池为空（请确认本地日线/财务缓存已更新）"
        SCANNER_STATE["last_summary"] = SCANNER_STATE["degrade_reason"]
        return get_scanner_status(trade_date=today_str)

    # Batch fetch real-time snapshots over scanner route_group (ZERO disk writes, ZERO demo fallback!)
    batch_size = 60
    num_batches = max(1, math.ceil(len(codes) / batch_size))
    SCANNER_STATE["req_counts"]["quote_batches"] += num_batches
    q_pack = fetch_live_quotes_strict(
        codes,
        include_index=True,
        batch_size=batch_size,
        max_workers=2,
        route_group="scanner",
    )
    quotes = q_pack.get("quotes") or {}
    idx_q = q_pack.get("index_quote")
    rate_limited = bool(q_pack.get("rate_limited"))

    # Refresh live shared market state when index quote is fresh
    mkt_live = get_market_thermometer(
        now_bj=now_dt,
        allow_live_fetch=False,
        max_stale_seconds=60,
        require_afternoon_fresh=(now_dt.hour * 60 + now_dt.minute >= 13 * 60),
        live_index_quote=idx_q,
    )
    if now_bj is None:
        update_shared_market_state(mkt_live)

    valid_cnt = 0
    susp_cnt = 0
    miss_cnt = 0
    stage1_v1: list[dict] = []
    tail_v2: list[dict] = []
    mins_now = now_dt.hour * 60 + now_dt.minute
    is_tail_preview = (14 * 60 + 40 <= mins_now < 14 * 60 + 50)
    cur_hhmm = now_dt.strftime("%H:%M")

    s_params = univ.get("strategy_params") or {}
    s_engines = univ.get("strategy_engines") or {}

    for c in codes:
        q = quotes.get(c)
        if not q:
            miss_cnt += 1
            continue
        if q.get("is_suspended"):
            susp_cnt += 1
            continue
        valid_cnt += 1

        s1 = evaluate_stage1_for_code(rmap[c], q, s_params, s_engines, today_str, now_str)
        if s1.get("status") != "ok":
            continue
        if s1["matched_v1"]:
            key = (today_str, c)
            tracker = _STAGE1_TRACKERS.get(key)
            if tracker is None:
                tracker = {
                    "effective_at_hhmm": cur_hhmm,
                    "first_seen_at": now_str,
                    "invalid_price": None,
                }
                _STAGE1_TRACKERS[key] = tracker
            stage1_v1.append({**s1, "effective_at_hhmm": tracker["effective_at_hhmm"]})
        if s1["matched_v2_tail"] and is_tail_preview:
            tail_v2.append(s1)

    # Coverage & adaptive degradation
    active_den = max(1, len(codes) - susp_cnt)
    coverage_pct = round((valid_cnt / active_den) * 100.0, 1)
    degrade_reasons = []
    if rate_limited:
        degrade_reasons.append("行情源触发 HTTP 429 限流，扫描已自动退避（持仓风控不受影响）")
    if coverage_pct < 85.0:
        degrade_reasons.append(f"本轮有效覆盖率仅 {coverage_pct:.1f}%（<85%），暂停新机会推送")
    if mkt_live.get("level") in ("red", "unconfirmed"):
        degrade_reasons.append(f"大盘处于 {mkt_live.get('light')}（{mkt_live.get('freshness_label')}），新入场提醒静默")

    base_poll = int(disc_cfg.get("tail_poll_seconds", 45) if mins_now >= 14 * 60 + 30 else disc_cfg.get("poll_seconds", 60))
    eff_poll = min(180, base_poll * 2) if (rate_limited or coverage_pct < 85.0) else base_poll

    # Stage 2 + Final Audit (capped at top 12 V1 candidates per round to respect free-API request budget)
    stage1_v1.sort(key=lambda x: (x.get("v_ratio") if x.get("v_ratio") is not None else 99.0))
    in_win, _, _ = _session_bucket_for_time(now_dt)
    dispatched_results = []
    if (not rate_limited) and coverage_pct >= 85.0 and in_win and mkt_live.get("v1_eligible", False):
        for cand in stage1_v1[:12]:
            c = cand["code"]
            if is_code_voided_today(today_str, c):
                continue
            # Per-minute cache key so we never hammer m1 endpoint within the same minute
            m_key = (today_str, c, cur_hhmm)
            cached_m1 = _M1_CACHE.get(m_key)
            if cached_m1 is None:
                SCANNER_STATE["req_counts"]["m1_reqs"] += 1
                m1_bars = fetch_intraday_m1_ohlc(c, count=260, target_date=today_str, route_group="scanner")
                SCANNER_STATE["req_counts"]["minute_reqs"] += 1
                min_series = fetch_intraday_series(c, allow_demo_fallback=False)
                tracker = _STAGE1_TRACKERS.get((today_str, c)) or {}
                m1_res = verify_m1_stabilization(
                    m1_bars,
                    min_series,
                    now_dt,
                    effective_at_hhmm=tracker.get("effective_at_hhmm"),
                    invalid_price=tracker.get("invalid_price"),
                )
                _M1_CACHE[m_key] = m1_res
            else:
                m1_res = cached_m1

            if m1_res.get("voided"):
                record_daily_void(
                    today_str,
                    c,
                    "dynamic_post_effective_breach",
                    source="dynamic",
                    invalid_price=float((_STAGE1_TRACKERS.get((today_str, c)) or {}).get("invalid_price") or 0.0),
                    triggered_price=float(m1_res.get("triggered_price") or 0.0),
                    triggered_at=now_str,
                )
                continue

            if not m1_res.get("ok"):
                cand["stage2_status"] = "waiting_stabilize"
                cand["stage2_reason"] = m1_res.get("reason", "")
                continue

            cand["stage2_status"] = "stabilized"
            cand["stage2_reason"] = m1_res.get("reason", "")
            aud = audit_and_dispatch_candidate(
                rmap[c],
                cand,
                m1_res,
                now_dt,
                strategy_id=cand.get("v1_strategy_id") or "v1_ultrashort",
                effective_at_hhmm=cand.get("effective_at_hhmm"),
            )
            cand["audit_status"] = aud.get("status", "")
            cand["audit_reason"] = aud.get("reason", "")
            dispatched_results.append({"code": c, **aud})

    dur = round(time.perf_counter() - t0, 2)
    SCANNER_STATE["last_round_at"] = now_dt.strftime("%H:%M:%S")
    if valid_cnt > 0 and not rate_limited:
        SCANNER_STATE["last_success_at"] = now_dt.strftime("%H:%M:%S")
    SCANNER_STATE["last_duration_sec"] = dur
    SCANNER_STATE["effective_poll_sec"] = eff_poll
    SCANNER_STATE["coverage_pct"] = coverage_pct
    SCANNER_STATE["valid_count"] = valid_cnt
    SCANNER_STATE["suspended_count"] = susp_cnt
    SCANNER_STATE["missing_count"] = miss_cnt
    SCANNER_STATE["rate_limited"] = rate_limited
    SCANNER_STATE["degrade_reason"] = "；".join(degrade_reasons)
    SCANNER_STATE["stage1_candidates"] = stage1_v1[:30]
    SCANNER_STATE["tail_v2_previews"] = tail_v2[:20]
    mode_lbl = "正式推送已开启" if push_live else "工程观察模式(仅记录拟推送)"
    SCANNER_STATE["last_summary"] = (
        f"可达池 {len(codes)} 只｜有效 {valid_cnt} / 停牌 {susp_cnt} / 缺失 {miss_cnt}（覆盖 {coverage_pct:.1f}%，耗时 {dur:.2f}s）｜"
        f"阶段一命中 {len(stage1_v1)} 只｜{mode_lbl}"
    )

    return {
        **get_scanner_status(trade_date=today_str),
        "dispatched": dispatched_results,
    }


def get_scanner_status(trade_date: str | None = None) -> dict:
    t_date = trade_date or now_beijing().date().isoformat()
    disc_cfg = get_settings().get("discovery", {})
    is_shadow = not bool(disc_cfg.get("push_live_enabled", False))
    quota = get_quota_usage(t_date, include_shadow=is_shadow)
    reserved_cash, reserved_items = get_active_reserved_cash(t_date, include_shadow=is_shadow)
    events = list_opportunity_events(trade_date=t_date, limit=50)
    return {
        **SCANNER_STATE,
        "enabled": bool(disc_cfg.get("enabled", True)),
        "push_live_enabled": bool(disc_cfg.get("push_live_enabled", False)),
        "quota": {
            **quota,
            "daily_max": int(disc_cfg.get("daily_max_alerts", 3)),
            "morning_max": int(disc_cfg.get("morning_max_alerts", 2)),
            "afternoon_max": int(disc_cfg.get("afternoon_max_alerts", 2)),
        },
        "reserved_cash": reserved_cash,
        "reserved_items": reserved_items,
        "events": events,
        "route_diagnostics": get_route_diagnostics(),
    }


def start_scanner() -> dict:
    global _SCANNER_THREAD
    if SCANNER_STATE["running"]:
        return get_scanner_status()
    _SCANNER_STOP_EVENT.clear()
    SCANNER_STATE["running"] = True

    def _loop():
        while not _SCANNER_STOP_EVENT.is_set():
            try:
                if bool(get_settings().get("discovery", {}).get("enabled", True)):
                    run_discovery_round(force=False)
            except Exception as e:
                SCANNER_STATE["degrade_reason"] = f"扫描异常：{e}"
                SCANNER_STATE["last_summary"] = f"扫描异常：{e}"
            wait_sec = max(30, int(SCANNER_STATE.get("effective_poll_sec") or 60))
            _SCANNER_STOP_EVENT.wait(wait_sec)
        SCANNER_STATE["running"] = False

    _SCANNER_THREAD = threading.Thread(target=_loop, daemon=True, name="intraday-discovery-scanner")
    _SCANNER_THREAD.start()
    return get_scanner_status()


def stop_scanner() -> dict:
    """关闭发现模块：取消待发任务，但完整保留当日作废记录、已用额度与独立持仓风控"""
    _SCANNER_STOP_EVENT.set()
    SCANNER_STATE["running"] = False
    SCANNER_STATE["last_summary"] = "全市场盘中发现已暂停（当日作废、额度及持仓风控保持有效）"
    return get_scanner_status()


def auto_start_scanner_if_enabled() -> dict:
    if bool(get_settings().get("discovery", {}).get("enabled", True)):
        return start_scanner()
    return get_scanner_status()
