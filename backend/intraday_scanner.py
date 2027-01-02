"""v1.7.2 全市场盘中机会监控与实盘候选复核引擎（独立线程、独立限流、默认工程观察模式）

v1.7.2 核心加固（逐项闭环 GPT v1.7.1 复核单 1–6）：
1. 修复后台自动扫描 Lock.acquire(blocking=False) 取锁异常；严格区分自动与手动轮次/成功时间/连续失败与交易时段异常告警，禁止一次手动扫描遮盖自动失败。
2. 终审前先完成持仓估值等阻塞调用，提交前按当下时间重核严组时效、未来时钟偏差(>15s)、可交易状态（非停牌/开盘>0/成交量>0）、有效卖一价(ask1>0，禁用最新价替代)及最新价未跌破硬止损/作废线。
3. verify_m1_stabilization 分离「生效后连续无破位全覆盖核验（缺失降级 history_gap_unverified，支持复用持久化 verified_through_hhmm）」与「本半场连续 3 根企稳」，严检分时 date 非空且为当日、代码一致。
4. 配合 db.py / monitor.py 实现星标到价与动态候选发送前同交易日同代码 BEGIN IMMEDIATE 原子防重。
5. 配合 net.py / monitor.py 对非幂等通知 POST 读超时立即返回 unknown 且不换路重发。
6. 接入按日脱敏工程遥测 telemetry.py，支持收盘直接产出全天分时摘要、覆盖率分布、严宽组样本与持仓巡检 P95 对照。
"""
import datetime as dt
import math
import statistics
import threading
import time
import uuid
from typing import Callable

from backend.db import (
    add_alert, void_plan, real_cash_limit,
    get_active_discovery_plan,
    get_active_reserved_cash,
    get_quota_usage,
    get_settings,
    is_code_voided_today,
    list_active_discovery_plans,
    list_opportunity_events,
    list_strategies,
    record_daily_void,
    reserve_opportunity_event,
    update_active_discovery_plan_verified,
    update_opportunity_delivery,
    upsert_active_discovery_plan,
)
from backend.market_data import (
    BJ_TZ,
    evaluate_dual_freshness,
    fetch_intraday_m1_ohlc,
    fetch_intraday_series,
    fetch_live_quotes_strict,
    fetch_recent_announcements,
    is_quote_fresh_for_live,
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
from backend.telemetry import record_lifecycle_event, record_scanner_round

from .operations import event
_WORKER_LOCK=threading.Lock()
_ROUND_CONTEXT=threading.local()
_SCANNER_LOCK = threading.Lock()
_ROUND_RUN_LOCK = threading.Lock()
_SCANNER_STOP_EVENT = threading.Event()
_SCANNER_THREAD: threading.Thread | None = None

# Cache keyed by (trade_date, cache_fingerprint) so strategy or data updates auto-rebuild!
_UNIVERSE_CACHE: dict = {"key": "", "data": None}
_STAGE2_ROTATION_OFFSET: int = 0
_V1_RESEARCH_ROTATION_OFFSET: int = 0
_V1_RESEARCH_SEEN_DATE: str = ""
_V1_RESEARCH_SEEN_CODES: set[str] = set()
_V1_RESEARCH_AB_CACHE: dict[str, dict] = {}

SCANNER_STATE: dict = {
    "running": False,
    "thread_alive": False,
    "enabled": True,
    "push_live_enabled": False,
    "trade_date": "",
    "total_universe": 0,
    "full_universe_count": 0,
    "kline_complete_count": 0,
    "kline_missing_count": 0,
    "kline_complete_pct": 0.0,
    "reachable_count": 0,
    "pending_review_count": 0,
    "strategy_counts": {},
    "missing_fundamental_warnings": {},
    "last_round_at": "",
    "last_round_source": "",
    "last_success_at": "",
    "next_scan_at": "",
    "last_auto_round_at": "",
    "last_auto_success_at": "",
    "last_auto_error_at": "",
    "last_auto_error": "",
    "consecutive_auto_failures": 0,
    "auto_rounds_total": 0,
    "auto_success_total": 0,
    "auto_skipped_lock_busy": 0,
    "last_manual_round_at": "",
    "last_manual_success_at": "",
    "manual_rounds_total": 0,
    "auto_health": "not_started",
    "auto_health_message": "全市场盘中机会监控尚未启动",
    "session_phase": "closed",
    "last_duration_sec": 0.0,
    "effective_poll_sec": 60,
    "coverage_pct": 0.0,
    "valid_count": 0,
    "suspended_count": 0,
    "stale_count": 0,
    "missing_count": 0,
    "stage1_total_count": 0,
    "stage2_checked_count": 0,
    "stage2_backlog_count": 0,
    "stage2_rotation_offset": 0,
    "rate_limited": False,
    "degrade_reason": "",
    "last_summary": "全市场盘中机会监控尚未启动",
    "stage1_candidates": [],
    "tail_v2_previews": [],
    "v1_research_pool": {
        "pool_total": 0,
        "scanned_this_round": 0,
        "cumulative_scanned_today": 0,
        "cumulative_coverage_pct": 0.0,
        "rotation_offset": 0,
        "candidate_count": 0,
        "dispatched_this_round": 0,
        "last_success_at": "",
        "last_error": "",
        "last_error_at": "",
        "status": "not_started",
        "candidates": [],
    },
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


def invalidate_universe_cache() -> None:
    """策略参数变更或本地日线/财务数据更新后调用，确保下一轮自动重建可达池"""
    with _SCANNER_LOCK:
        _UNIVERSE_CACHE["key"] = ""
        _UNIVERSE_CACHE["data"] = None


def reset_scanner_runtime_state() -> None:
    """仅用于隔离测试或新交易日重置内存缓存（不清空 SQLite 持久化记录）"""
    global _STAGE2_ROTATION_OFFSET
    _SCANNER_STOP_EVENT.clear()
    with _SCANNER_LOCK:
        _UNIVERSE_CACHE["key"] = ""
        _UNIVERSE_CACHE["data"] = None
        _STAGE2_ROTATION_OFFSET = 0
        SCANNER_STATE["stage1_candidates"] = []
        SCANNER_STATE["tail_v2_previews"] = []
        SCANNER_STATE["stage1_total_count"] = 0
        SCANNER_STATE["stage2_checked_count"] = 0
        SCANNER_STATE["stage2_backlog_count"] = 0
        SCANNER_STATE["stage2_rotation_offset"] = 0
        SCANNER_STATE["stale_count"] = 0
        SCANNER_STATE["last_round_at"] = ""
        SCANNER_STATE["last_round_source"] = ""
        SCANNER_STATE["last_success_at"] = ""
        SCANNER_STATE["last_auto_round_at"] = ""
        SCANNER_STATE["last_auto_success_at"] = ""
        SCANNER_STATE["last_auto_error_at"] = ""
        SCANNER_STATE["last_auto_error"] = ""
        SCANNER_STATE["consecutive_auto_failures"] = 0
        SCANNER_STATE["auto_rounds_total"] = 0
        SCANNER_STATE["auto_success_total"] = 0
        SCANNER_STATE["auto_skipped_lock_busy"] = 0
        SCANNER_STATE["last_manual_round_at"] = ""
        SCANNER_STATE["last_manual_success_at"] = ""
        SCANNER_STATE["manual_rounds_total"] = 0
        SCANNER_STATE["degrade_reason"] = ""
        SCANNER_STATE["auto_health"] = "not_started"
        SCANNER_STATE["auto_health_message"] = "全市场盘中机会监控尚未启动"
        SCANNER_STATE["needs_reverify"] = False
        SCANNER_STATE["stop_timeout"] = False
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


def _block_fields(blocks):
    from backend.operations import first_and_all

    first, known, later = first_and_all(set(blocks))
    return dict(first_block=first, all_known_blocks=known, unknown_later=later)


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


def _observation_window_for_time(now_dt: dt.datetime) -> tuple[bool, str, str]:
    """Chapter 2.4 全天时段观察窗口（独立于正式入场窗，绝不冒充正式入场信号，午休与休市严格静默）"""
    mins = now_dt.hour * 60 + now_dt.minute
    if 9 * 60 + 15 <= mins < 9 * 60 + 30:
        return True, "auction_obs", "集合竞价观察(09:15–09:30)"
    if 9 * 60 + 30 <= mins < 9 * 60 + 55:
        return True, "morning_guard_obs", "早盘机会观察(09:30–09:55)"
    if 9 * 60 + 55 <= mins < 11 * 60 + 30:
        return True, "morning", "上午正常交易时段(09:55–11:30)"
    if 11 * 60 + 30 <= mins < 13 * 60:
        return False, "lunch", "午间休市（严禁使用旧行情冒充实时机会）"
    if 13 * 60 <= mins < 14 * 60 + 50:
        return True, "afternoon", "下午正常交易时段(13:00–14:50)"
    if 14 * 60 + 50 <= mins <= 15 * 60:
        return True, "tail_obs", "尾盘观察与次日候选(14:50–15:00)"
    return False, "closed", "休市时段"


def _hhmm_to_min(hhmm: str) -> int | None:
    try:
        s = str(hhmm or "").strip()
        if len(s) == 4 and s.isdigit():
            return int(s[:2]) * 60 + int(s[2:4])
        if len(s) >= 5 and s[2] == ":":
            return int(s[:2]) * 60 + int(s[3:5])
    except Exception:
        pass
    return None


def _min_to_hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _expected_trading_minutes_between(start_hhmm: str, end_hhmm: str) -> list[str]:
    """返回同一半场（上午 09:31..11:30 或下午 13:01..15:00）内闭区间的标准 1 分钟结束时间戳列表，绝不跨越午休拼接"""
    s_min = _hhmm_to_min(start_hhmm)
    e_min = _hhmm_to_min(end_hhmm)
    if s_min is None or e_min is None or e_min < s_min:
        return []
    if s_min <= 11 * 60 + 30 and e_min >= 13 * 60 + 1:
        return []
    return [_min_to_hhmm(m) for m in range(s_min, e_min + 1)]


def _expected_trading_minutes_full_day(start_hhmm: str, end_hhmm: str) -> list[str]:
    """返回全天有效连续交易分钟结束时间戳闭区间（上午 09:31..11:30 + 下午 13:01..15:00，自动跳过 11:31..13:00 午休）。
    专用于核查「计划生效至今」每一分钟是否完整覆盖、有无未证明的历史缺口。
    """
    s_min = _hhmm_to_min(start_hhmm)
    e_min = _hhmm_to_min(end_hhmm)
    if s_min is None or e_min is None or e_min < s_min:
        return []
    out: list[str] = []
    # Morning session: 09:31..11:30
    am_s = max(s_min, 9 * 60 + 31)
    am_e = min(e_min, 11 * 60 + 30)
    if am_s <= am_e:
        out.extend(_min_to_hhmm(m) for m in range(am_s, am_e + 1))
    # Afternoon session: 13:01..15:00
    pm_s = max(s_min, 13 * 60 + 1)
    pm_e = min(e_min, 15 * 60)
    if pm_s <= pm_e:
        out.extend(_min_to_hhmm(m) for m in range(pm_s, pm_e + 1))
    return out


def _next_trading_minute(hhmm: str) -> str | None:
    m = _hhmm_to_min(hhmm)
    if m is None:
        return None
    if m < 9 * 60 + 31:
        return "09:31"
    if m < 11 * 60 + 30:
        return _min_to_hhmm(m + 1)
    if m < 13 * 60 + 1:
        return "13:01"
    if m < 15 * 60:
        return _min_to_hhmm(m + 1)
    return None


def _expected_latest_completed_bar_min(now_bj: dt.datetime, settle_delay_sec: int) -> int | None:
    """给定当前北京时间与结算缓冲秒数，计算当前半场理论上最新已完成 1 分钟 K 线的结束分钟数"""
    eff_dt = now_bj - dt.timedelta(seconds=int(settle_delay_sec))
    hm = eff_dt.hour * 60 + eff_dt.minute
    # Clamp to active trading bar-end minutes: 09:31..11:30, 13:01..15:00
    if 9 * 60 + 31 <= hm <= 11 * 60 + 30:
        return hm
    if 11 * 60 + 30 < hm < 13 * 60 + 1:
        return 11 * 60 + 30
    if 13 * 60 + 1 <= hm <= 15 * 60:
        return hm
    if hm > 15 * 60:
        return 15 * 60
    return None


def _parse_effective_boundary(
    effective_at: str | None,
    effective_at_hhmm: str | None,
) -> tuple[str | None, str | None]:
    """解析计划生效边界（适配腾讯分钟线“结束时间”标签）：
    返回 (ambiguous_bar_hhmm, strict_post_start_hhmm)：
    - 若提供精确到秒的 effective_at（如 '2026-12-25 10:20:35'）：
      * 秒数 > 0：落于 (10:20, 10:21] 区间，因此 10:21 根为 mid-minute 歧义根，严格生效后从 10:22 起算；
      * 秒数 == 0：恰好落于 10:20 结束时刻，无歧义根，严格生效后从 10:21 起算；
    - 若仅提供分钟标签 effective_at_hhmm（如 '10:21'）：
      * 10:21 根视为 mid-minute 歧义根，严格生效后从 10:22 起算（兼容既有单测语义）。
    """
    if effective_at:
        s = str(effective_at).strip()
        time_part = s.split(" ")[-1] if " " in s else s
        parts = time_part.split(":")
        if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit() and parts[2][:2].isdigit():
            hh, mm, ss = int(parts[0]), int(parts[1]), int(parts[2][:2])
            base_m = hh * 60 + mm
            if ss == 0:
                return None, _min_to_hhmm(base_m + 1)
            amb_m = base_m + 1
            return _min_to_hhmm(amb_m), _min_to_hhmm(amb_m + 1)
    if effective_at_hhmm:
        m = _hhmm_to_min(effective_at_hhmm)
        if m is not None:
            return _min_to_hhmm(m), _min_to_hhmm(m + 1)
    return None, None


def verify_m1_stabilization(
    m1_bars: dict | list[dict],
    minute_series: dict | list[dict],
    now_bj: dt.datetime,
    *,
    code: str | None = None,
    effective_at: str | None = None,
    effective_at_hhmm: str | None = None,
    invalid_price: float | None = None,
    verified_through_hhmm: str | None = None,
    settle_delay_sec: int = 15,
    max_bar_lag_min: int = 2,
    rebound_pct: float = 0.3,
) -> dict:
    """阶段二核心纯函数：严格分离「计划生效后全区间无破位核验」与「本半场连续 3 根企稳 + 精确 VWAP 回收」。

    支持直接传入 fetch_intraday_m1_ohlc() 与 fetch_intraday_series() 的真实返回字典（也兼容纯 list 单测夹具）：
    1. 核验 is_live / rate_limited / code / 非空当日 date / has_exact_vwap，绝不用图表近似 vwap 替代 exact_vwap；
    2. 仅使用当日已完成 1 分钟 K 线（bar_end_dt + settle_delay_sec <= now_bj）；
    3. 核验跨全天（含跨午休）生效后破位：生效前低点不追溯，歧义根破位判 ambiguous_mid_minute 仅观察，
       生效后任一已完成根低点 <= invalid_price 一律判 voided=True 当日永久作废；
    4. 若计划已生效，按交易时段生成自生效起（或自已持久化连续核验水位 verified_through_hhmm 下一分钟起）
       至理论最新已完成分钟的全部应有分钟，核对首部/内部/尾部及午休前后缺口；存在未核验区间即降级观察
       并返回 status_code='history_gap_unverified'（绝不假设缺失分钟未破位）；
    5. 企稳三根必须在同一半场内连续（绝不跨 11:30–13:00 午休拼接），且末根收盘同时 >= pullback_low*(1+0.3%) 与同分钟精确 VWAP。
    """
    today_str = now_bj.date().isoformat()
    norm_code = str(code).zfill(6) if code else None

    # 1) Unpack and validate raw m1_bars payload
    if isinstance(m1_bars, dict):
        if m1_bars.get("rate_limited"):
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "rate_limited": True, "reason": "1分钟K线接口触发429限流"}
        if not m1_bars.get("is_live"):
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": f"1分钟K线非实时有效数据({m1_bars.get('error', '')})"}
        m1_code = str(m1_bars.get("code") or "").zfill(6) if m1_bars.get("code") else None
        if norm_code and m1_code and m1_code != norm_code:
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": f"1分钟K线代码错配({m1_code}!={norm_code})"}
        raw_bars = m1_bars.get("bars") or []
    elif isinstance(m1_bars, list):
        raw_bars = m1_bars
    else:
        return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": "1分钟K线数据结构无效"}

    # 2) Unpack and validate raw minute_series payload (STRICT non-empty today date, code match, exact_vwap!)
    strict_exact_vwap_only = False
    if isinstance(minute_series, dict):
        strict_exact_vwap_only = True
        if minute_series.get("rate_limited"):
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "rate_limited": True, "reason": "分时接口触发429限流"}
        if not minute_series.get("is_live"):
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": f"分时数据非实时有效({minute_series.get('error', '')})"}
        ms_code = str(minute_series.get("code") or "").zfill(6) if minute_series.get("code") else None
        if norm_code and ms_code and ms_code != norm_code:
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": f"分时数据代码错配({ms_code}!={norm_code})"}
        ms_date = str(minute_series.get("date") or "").strip()
        if (not ms_date) or (ms_date != today_str):
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": f"分时数据缺少有效交易日期或非当日(date={ms_date!r}, expected={today_str})"}
        if not minute_series.get("has_exact_vwap"):
            return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": "分时数据缺少交易所累计成交额，无法计算精确VWAP（禁用图表近似均价）"}
        raw_points = minute_series.get("points") or []
    elif isinstance(minute_series, list):
        raw_points = minute_series
    else:
        return {"ok": False, "voided": False, "ambiguous_mid_minute": False, "reason": "分时数据结构无效"}

    # 3) Normalize ALL today's completed bars (both morning & afternoon) for cross-lunch invalidation check
    all_completed_today: list[dict] = []
    for b in raw_bars:
        if not isinstance(b, dict):
            continue
        if str(b.get("date") or "") != today_str:
            continue
        raw_t = b.get("time") or b.get("hhmm") or ""
        t_min = _hhmm_to_min(raw_t)
        if t_min is None:
            continue
        hhmm = _min_to_hhmm(t_min)
        bh, bm = t_min // 60, t_min % 60
        bar_end_dt = dt.datetime(now_bj.year, now_bj.month, now_bj.day, bh, bm, 0, tzinfo=BJ_TZ)
        if bar_end_dt + dt.timedelta(seconds=int(settle_delay_sec)) > now_bj:
            continue
        try:
            lo = float(b["low"])
            cl = float(b["close"])
            hi = float(b["high"])
        except Exception:
            continue
        if lo <= 0 or hi < lo:
            continue
        all_completed_today.append({**b, "hhmm": hhmm, "time": hhmm, "_min": t_min, "low": lo, "close": cl, "high": hi})

    all_completed_today.sort(key=lambda x: x["_min"])
    present_all_set = {b["hhmm"] for b in all_completed_today}

    # 4) Cross-lunch post-effective invalidation check on ALL present bars BEFORE session filtering!
    amb_hhmm, post_start_hhmm = _parse_effective_boundary(effective_at, effective_at_hhmm)
    if invalid_price is not None and float(invalid_price) > 0 and (amb_hhmm or post_start_hhmm):
        inv_p = float(invalid_price)
        for b in all_completed_today:
            hhmm = b["hhmm"]
            if post_start_hhmm and hhmm >= post_start_hhmm:
                if b["low"] <= inv_p:
                    return {
                        "ok": False,
                        "voided": True,
                        "ambiguous_mid_minute": False,
                        "reason": f"生效后已完成分钟 {hhmm} 最低价 {b['low']:.2f} 跌破失效价 {inv_p:.2f}，当日作废",
                        "triggered_price": b["low"],
                        "triggered_hhmm": hhmm,
                        "completed_count": len(all_completed_today),
                        "m1_gap_count": 0,
                    }
            elif amb_hhmm and hhmm == amb_hhmm:
                if b["low"] <= inv_p:
                    return {
                        "ok": False,
                        "voided": False,
                        "ambiguous_mid_minute": True,
                        "reason": f"计划于 {amb_hhmm} 分钟中途生效且该分钟最低价 {b['low']:.2f} ≤ 失效价 {inv_p:.2f}，先后顺序无法证明，降级观察",
                        "completed_count": len(all_completed_today),
                        "m1_gap_count": 0,
                    }

    # 5) Separate check A: Since-effective continuous minute coverage (NO silent leading/internal/cross-lunch gaps!)
    exp_latest_min = _expected_latest_completed_bar_min(now_bj, settle_delay_sec)
    if amb_hhmm and amb_hhmm not in present_all_set and exp_latest_min is not None and _hhmm_to_min(amb_hhmm) <= exp_latest_min:
        return dict(ok=False, voided=False, ambiguous_mid_minute=True, status_code="history_gap_unverified",
                    reason=f"生效所在分钟 {amb_hhmm} 缺失，不能排除破位", m1_gap_count=1)
    new_verified_through = ""
    if post_start_hhmm and exp_latest_min is not None:
        exp_latest_hhmm = _min_to_hhmm(exp_latest_min)
        post_start_min = _hhmm_to_min(post_start_hhmm)
        if post_start_min is not None and post_start_min > exp_latest_min:
            return {
                "ok": False,
                "voided": False,
                "ambiguous_mid_minute": False,
                "reason": f"计划生效({post_start_hhmm}起)后本半场尚无已完成1分钟K线（禁用生效前旧K线代过）",
                "completed_count": len(all_completed_today),
                "m1_gap_count": 0,
            }
        # Reuse persisted continuous verified coverage if available and valid
        check_start_hhmm = post_start_hhmm
        if verified_through_hhmm and verified_through_hhmm >= post_start_hhmm:
            nxt = _next_trading_minute(verified_through_hhmm)
            if nxt and nxt <= exp_latest_hhmm:
                check_start_hhmm = nxt
            elif verified_through_hhmm >= exp_latest_hhmm:
                check_start_hhmm = ""
        if check_start_hhmm:
            expected_since_eff = _expected_trading_minutes_full_day(check_start_hhmm, exp_latest_hhmm)
            missing_since_eff = [m for m in expected_since_eff if m not in present_all_set]
            if missing_since_eff:
                return {
                    "ok": False,
                    "voided": False,
                    "ambiguous_mid_minute": False,
                    "status_code": "history_gap_unverified",
                    "reason": f"计划生效后存在未核验分钟缺口（缺失 {len(missing_since_eff)} 根：{missing_since_eff[0]}..{missing_since_eff[-1]}，history_gap_unverified），无法证明期间未破位，降级观察",
                    "completed_count": len(all_completed_today),
                    "m1_gap_count": len(missing_since_eff),
                    "missing_minutes_sample": missing_since_eff[:8],
                }
        new_verified_through = exp_latest_hhmm

    # 6) Filter to CURRENT trading session ONLY for stabilization confirmation (NEVER stitch across lunch!)
    now_min = now_bj.hour * 60 + now_bj.minute
    in_afternoon = now_min >= 13 * 60
    completed = [
        b for b in all_completed_today
        if (b["_min"] >= 13 * 60 if in_afternoon else b["_min"] <= 11 * 60 + 30)
    ]

    if len(completed) < 4:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "reason": f"本半场已完成1分钟K线不足4根({len(completed)}根)",
            "completed_count": len(completed),
            "m1_gap_count": 0,
            "verified_through_hhmm": new_verified_through,
        }

    # 7) Check latest completed bar freshness lag (e.g., at 10:41, last bar 10:25 is 15m stale -> REJECT!)
    if exp_latest_min is not None:
        last_bar_min = completed[-1]["_min"]
        lag_min = exp_latest_min - last_bar_min
        if lag_min > int(max_bar_lag_min):
            return {
                "ok": False,
                "voided": False,
                "ambiguous_mid_minute": False,
                "reason": f"1分钟K线末根滞后（末根 {completed[-1]['hhmm']}，距理论已完成根 {_min_to_hhmm(exp_latest_min)} 滞后 {lag_min} 分钟 > {max_bar_lag_min} 分钟）",
                "completed_count": len(completed),
                "m1_gap_count": lag_min,
            }

    # 8) Check minute continuity in recent 15 trading minutes (strictly no >=2 missing bars)
    recent = completed[-15:]
    expected_mins = _expected_trading_minutes_between(recent[0]["hhmm"], recent[-1]["hhmm"])
    present_set = {b["hhmm"] for b in recent}
    missing_mins = [m for m in expected_mins if m not in present_set]
    if not expected_mins or len(missing_mins) >= 2:
        return {
            "ok": False,
            "voided": False,
            "ambiguous_mid_minute": False,
            "status_code": "history_gap_unverified",
            "reason": f"1分钟K线缺口过多（近15根缺失 {len(missing_mins)} 根：{','.join(missing_mins[:4])}），未核验不放行",
            "completed_count": len(completed),
            "m1_gap_count": len(missing_mins),
        }

    # 9) Build exact minute -> cumulative VWAP map (STRICT exact_vwap, zero chart approximation!)
    vwap_map: dict[str, float] = {}
    for pt in raw_points:
        if not isinstance(pt, dict):
            continue
        t_min = _hhmm_to_min(pt.get("time") or pt.get("hhmm") or "")
        if t_min is None:
            continue
        t_lbl = _min_to_hhmm(t_min)
        if strict_exact_vwap_only or ("exact_vwap" in pt):
            ex_v = pt.get("exact_vwap")
            if ex_v is not None and float(ex_v) > 0:
                vwap_map[t_lbl] = float(ex_v)
        else:
            avg_v = pt.get("avg")
            if avg_v is not None and float(avg_v) > 0:
                vwap_map[t_lbl] = float(avg_v)

    # 10) Strict post-effective confirmation window (NEVER fall back to pre-effective old bars!)
    if post_start_hhmm:
        scan_bars = [b for b in completed if b["hhmm"] >= post_start_hhmm][-30:]
        if len(scan_bars) < 4:
            return {
                "ok": False,
                "voided": False,
                "ambiguous_mid_minute": False,
                "reason": f"计划生效({post_start_hhmm}起)后本半场仅完成 {len(scan_bars)} 根分钟线（需至少4根，禁用生效前旧K线代过）",
                "completed_count": len(completed),
                "m1_gap_count": len(missing_mins),
                "verified_through_hhmm": new_verified_through,
            }
    else:
        scan_bars = completed[-30:]

    # 11) Find pullback low and verify 3 consecutive completed bars strictly AFTER pullback_low bar
    low_val = float(scan_bars[0]["low"])
    low_idx = 0
    for idx in range(1, len(scan_bars)):
        cur_low = float(scan_bars[idx]["low"])
        if cur_low < low_val:
            low_val = cur_low
            low_idx = idx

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
            "verified_through_hhmm": new_verified_through,
        }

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
            "verified_through_hhmm": new_verified_through,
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
            "verified_through_hhmm": new_verified_through,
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
            "verified_through_hhmm": new_verified_through,
        }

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
            "verified_through_hhmm": new_verified_through,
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
            "verified_through_hhmm": new_verified_through,
        }

    return {
        "ok": True,
        "voided": False,
        "ambiguous_mid_minute": False,
        "reason": f"回踩低点 {low_val:.2f}({scan_bars[low_idx]['hhmm']}) 后连续 {bars_after_low} 根已完成分钟未破新低，{last_hhmm} 收 {last_close:.2f} 已收回同分钟精确分时均价 {vwap_at_bar:.3f}",
        "pullback_low": round(low_val, 2),
        "pullback_low_time": scan_bars[low_idx]["hhmm"],
        "last_bar_time": last_hhmm,
        "last_bar_close": round(last_close, 2),
        "vwap_at_bar": round(vwap_at_bar, 4),
        "confirm_bars_count": bars_after_low,
        "completed_count": len(completed),
        "m1_gap_count": len(missing_mins),
        "verified_through_hhmm": new_verified_through,
    }


def evaluate_stage1_for_code(
    pre: dict,
    q: dict,
    strategy_params: dict[str, dict],
    strategy_engines: dict[str, str],
    trade_date: str,
    now_str: str,
    *,
    now_bj: dt.datetime | None = None,
) -> dict:
    """用动态可达池预计算项 + 新鲜实时快照评估单只股票的阶段一命中状态（零经验剪枝、严格 AND）。
    严格先核验报价新鲜度（含交易日一致与午后须为午后价），过期数据绝不写入 daily_voids！
    """
    code = pre["code"]
    if not q or not q.get("is_live") or q.get("is_demo"):
        return {"status": "missing", "reason": "缺少有效实时快照"}
    if q.get("is_suspended"):
        return {"status": "suspended", "reason": "今日停牌/零成交"}

    # Strict quote freshness check BEFORE writing any daily_voids or evaluating patterns!
    if now_bj is not None or q.get("time"):
        check_dt = now_bj
        if check_dt is None:
            try:
                check_dt = dt.datetime.strptime(now_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
            except Exception:
                check_dt = now_beijing()
        if q.get("time"):
            q_ok, q_reason = is_quote_fresh_for_live(q, now_bj=check_dt, max_stale_seconds=60, require_afternoon_fresh=True)
            if not q_ok:
                return {"status": "stale", "reason": q_reason}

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

    # High-open strictly > 3% (integer cents) -> persist void IMMEDIATELY (only after freshness passed!)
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

    prev19_rets = pre.get("prev19_rets") or []
    if len(prev19_rets) >= 19 and prev_c_local > 0:
        r_today = price / prev_c_local - 1.0
        vol20_live = round(statistics.stdev([*prev19_rets[-19:], r_today]) * 100.0, 2)
    else:
        vol20_live = 0.0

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
    v1_pattern_upper = v1_pattern_lower = None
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
            if (
                ma20_live >= ma60_live * 0.98
                and near_ma
                and v_ratio_live is not None
                and v_ratio_live <= max_vr
            ):
                matched_v1 = True
                v1_strategy_id = sid
                v1_pattern_upper = math.floor(ma_ref * (1.0 + band)*100+1e-9)/100
                v1_pattern_lower = math.ceil(ma_ref*(1.0-band*0.6)*100-1e-9)/100
        elif et == "v2_slowbull":
            if ma20_live > ma60_live and near_ma and price >= open_p:
                if max_vr >= 99.0 or (v_ratio_live is not None and v_ratio_live <= max_vr):
                    matched_v2_tail = True
                    v2_strategy_id = sid

    template_checks: dict[str, dict] = {}
    for sid in pre.get("strategies") or []:
        try:
            template_checks[sid] = _template_live_check(
                strategy_engines.get(sid) or sid,
                strategy_params.get(sid) or {},
                pre,
                price=price, open_p=open_p, chg_pct=chg_pct, ma5=ma5_live, ma10=ma10_live, ma20=ma20_live,
                ma60=ma60_live, vol20=vol20_live, amt20=amt20_live_yi, turnover=turnover_live,
                v_ratio=v_ratio_live, dist_to_high=dist_to_high_pct,
            )
        except Exception as exc:  # never break the scan on a single template
            template_checks[sid] = {"passed": False, "failed": [f"模板检测异常:{type(exc).__name__}"], "pending": [], "realtime": "error"}

    return {
        "status": "ok",
        "code": code,
        "name": pre.get("name", code),
        "price": price,
        "low": float(q.get("low") or price),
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
        "ratio_limit": (strategy_params.get(v1_strategy_id) or {}).get("max_vol_ratio"),
        "v1_pattern_lower": v1_pattern_lower,
        "v1_pattern_upper": v1_pattern_upper,
        "matched_v2_tail": matched_v2_tail,
        "v2_strategy_id": v2_strategy_id,
        "template_checks": template_checks,
    }


def _template_live_check(
    engine: str,
    p: dict,
    pre: dict,
    *,
    price: float,
    open_p: float,
    chg_pct: float,
    ma5: float,
    ma10: float,
    ma20: float,
    ma60: float,
    vol20: float,
    amt20: float | None,
    turnover: float | None,
    v_ratio: float | None,
    dist_to_high: float | None,
) -> dict:
    """v1.10.5 §3.2: causal intraday template check.

    Uses ONLY live snapshot values + features computed from completed prior trading days (pre-market known).
    Conditions that can only be decided at the close are reported as ``pending`` — never marked as passed.
    Mirrors the daily-screen rules in strategies.run_strategy_scan without altering them.
    """
    failed: list[str] = []
    pending: list[str] = []
    passed: list[str] = []

    def chk(ok: bool | None, label: str, why: str) -> None:
        if ok is None:
            pending.append(f"{label}（{why}）")
        elif ok:
            passed.append(label)
        else:
            failed.append(f"{label}：{why}")

    chk(float(p.get("min_price", 0) or 0) <= price <= float(p.get("max_price", 9999) or 9999), "价格区间", f"现价{price:.2f}")
    chk(float(p.get("min_day_chg", -20)) <= chg_pct <= float(p.get("max_day_chg", 20)), "当日涨跌幅(盘中)", f"{chg_pct:.2f}%")
    if bool(p.get("require_above_ma60", True)):
        chk(price >= ma60, "站上MA60(盘中)", f"MA60 {ma60:.2f}")
    chk(vol20 <= float(p.get("max_vol20_pct", 100)), "20日波动上限(盘中)", f"{vol20:.2f}%")
    min_amt = float(p.get("min_amt20_yi", 0) or 0)
    if min_amt > 0:
        chk(None if amt20 is None else amt20 >= min_amt, "20日均额", "成交额缺失或未满19日真实额" if amt20 is None else f"{amt20:.2f}亿")
    min_turn = float(p.get("min_turnover", 0) or 0)
    max_turn = float(p.get("max_turnover", 100) or 100)
    if min_turn > 0 or max_turn < 100:
        chk(None if turnover is None else (min_turn <= turnover <= max_turn), "换手率(盘中累计)", "换手率缺失" if turnover is None else f"{turnover:.2f}%")
    min_dist = float(p.get("min_dist_to_high_pct", 0) or 0)
    if min_dist > 0:
        chk(None if dist_to_high is None else dist_to_high >= min_dist, "距前高空间", "已创新高或缺失" if dist_to_high is None else f"{dist_to_high:.2f}%")
    max_vr = float(p.get("max_vol_ratio", 100) or 100)
    if max_vr < 99.0:
        chk(None if v_ratio is None else v_ratio <= max_vr, "量比上限(盘中)", "量比缺失" if v_ratio is None else f"{v_ratio:.2f}")
    min_rps = float(p.get("min_rps", 0) or 0)
    if min_rps > 0:
        rps_prev = pre.get("rps_prev")
        chk(None if rps_prev is None else float(rps_prev) >= min_rps, "RPS(上一完整交易日排名)", "RPS缺失" if rps_prev is None else f"{float(rps_prev):.0f}")

    pb_ma = int(p.get("pullback_ma", 10))
    ma_ref = {5: ma5, 10: ma10, 20: ma20}.get(pb_ma, ma10)
    band = float(p.get("pullback_band_pct", 3.0)) / 100.0
    near_ma = ma_ref > 0 and (ma_ref * (1 - band * 0.6)) <= price <= (ma_ref * (1 + band))
    if engine == "v1_ultrashort":
        chk(ma20 >= ma60 * 0.98 and (near_ma or (v_ratio is not None and v_ratio <= 1.05)), "V1回踩形态(盘中)", f"MA{pb_ma} {ma_ref:.2f}")
        realtime = "intraday"
    elif engine == "v2_slowbull":
        chk(ma20 > ma60 and near_ma, "V2.1模式A回踩(盘中)", f"MA{pb_ma} {ma_ref:.2f}")
        pending.append("V2.1 收阳(收盘≥开盘)须尾盘/收盘确认")
        realtime = "intraday_with_close_confirm"
    elif engine == "minervini_vcp":
        vr_prev = pre.get("vcp_ratio_prev")
        chk(None if vr_prev is None else float(vr_prev) <= 0.85, "VCP收缩比(上一完整交易日)", "缺失" if vr_prev is None else f"{float(vr_prev):.2f}")
        chk(ma20 >= ma60, "MA20≥MA60(盘中)", f"{ma20:.2f}/{ma60:.2f}")
        realtime = "intraday_with_premarket_features"
    elif engine == "rps_leader_dip":
        chk(ma10 >= ma20 * 0.98, "RPS均线结构MA10≥MA20×0.98(盘中)", f"{ma10:.2f}/{ma20:.2f}")
        realtime = "intraday_with_premarket_features"
    elif engine == "v1_5d_low_research":
        realtime = "research_pool"
    else:
        chk(near_ma or (v_ratio is not None and v_ratio <= 1.2), "自定义回踩/缩量条件(盘中)", f"MA{pb_ma} {ma_ref:.2f}")
        realtime = "intraday"
    return {"passed": not failed, "all_passed": not failed and not pending,
            "passed_items": passed, "failed": failed, "pending": pending, "realtime": realtime}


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
    sector: str = "",
    stk_age_sec: float | None = None,
) -> tuple[str, str]:
    """统一机会提醒快照文案（含红黄绿灯两层解耦标识与全字段核对信息）"""
    p = struct_plan["plan"]
    prev_c = mkt.get("prev_close") or {}
    prev_l = prev_c.get("light") or "未知"
    today_l = mkt.get("light") or "未知"
    ma_rel = mkt.get("ma_relation") or ""
    fresh_lbl = "盘中未确认收盘" if mkt.get("is_intraday") else (mkt.get("freshness_label") or "")
    is_red = bool(struct_plan.get("red_countertrend")) or (mkt.get("level") == "red")
    formal_allowed = bool(struct_plan.get("formal_allowed", not is_red))
    formal_reason = str(struct_plan.get("formal_block_reason") or ("大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行。" if is_red else ""))

    if is_red:
        prefix = "【工程观察·红灯逆势｜" if is_shadow else "【红灯逆势机会｜"
    else:
        prefix = "【工程观察拟推送｜" if is_shadow else "【"
    title = f"{prefix}{strategy_label} 候选复核｜{name}({code})】"

    max_buy = struct_plan["max_buy_price"]
    min_buy = struct_plan.get("min_buy_price")
    rr_ceil = struct_plan["rr_fee_max_buy"]
    pat_ceil = struct_plan["pattern_upper_bound"]
    ceil_note = f"参考入场区间 {min_buy:.2f}–{max_buy:.2f} 元" if min_buy else f"最高允许买价 {max_buy:.2f} 元"
    ceil_note += f"（费用与盈亏比上限 {rr_ceil:.2f} 元"
    if pat_ceil is not None:
        ceil_note += f"，形态上沿 {pat_ceil:.2f} 元，取较低者"
    ceil_note += "）"

    delay_txt = f"延迟约 {stk_age_sec:.1f}s" if stk_age_sec is not None else "延迟待核"
    sec_txt = sector or "板块未知"
    formal_line = (
        "正式策略准入：允许人工复核执行（仍须核对券商行情与可用资金）。"
        if formal_allowed
        else f"正式策略准入：受限 —— {formal_reason or '大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行。'}"
    )

    lines = [
        f"{title} {now_dt.strftime('%H:%M:%S')} · 昨收{prev_l} / 今日{today_l}({ma_rel})，{fresh_lbl}",
        f"标的与板块：{name}({code}) ｜ 板块 {sec_txt} ｜ 现价/卖一 {struct_plan['buy_price']:.2f} 元（个股源时间 {stk_quote_time}，{delay_txt}；指数源时间 {idx_quote_time}）。",
        f"信号触发依据：{m1_res['reason']}。",
        f"试算仓位与风险：{struct_plan['buy_price']:.2f} 元 × {p['rec_shares']} 股（约 {p['buy_amt']:.2f} 元，往返费约 {p['total_fee']:.2f} 元）｜软止损 {struct_plan['soft_stop']:.2f} 元(60%)｜硬止损 {struct_plan['hard_stop']:.2f} 元(-{struct_plan['stop_width_pct']:.2f}%)｜目标 {struct_plan['target_price']:.2f} 元(前60日高×0.99)。",
        f"扣费盈亏比：硬止损计划净亏 {p['hard_net_loss']:.2f} 元｜目标净赚 {p['target_net_profit']:.2f} 元｜精确扣费净比 {p['exact_rr']:.4f}:1。",
        f"{ceil_note}。",
        formal_line,
        f"失效条件：盘中跌破 {struct_plan['hard_stop']:.2f} 元、超价高于 {max_buy:.2f} 元或过 14:50 即作废。",
        f"公告核验：近30天完整无高危（核验于 {ann_checked_at}）。",
        "风险提示：此为人工复核提醒，非交易指令；请以申万宏源最新行情和可用资金为准，T+1/跳空可能导致实际亏损超计划预算，最终是否交易由您自行决定。",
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


def _classify_dispatch_result(raw_res) -> tuple[str, list[str], str]:
    """统一解析 dispatch_external_notification(return_detail=True) 或测试 mock 返回值。
    返回 (delivery_outcome, accepted_channels, error_summary)，
    其中 delivery_outcome ∈ {'platform_accepted', 'unknown', 'failed'}。
    """
    if isinstance(raw_res, dict):
        accepted = list(raw_res.get("channels") or [])
        if accepted:
            return "platform_accepted", accepted, "; ".join(raw_res.get("errors") or [])
        details = raw_res.get("details") or []
        has_unknown = bool(raw_res.get("has_unknown")) or any(
            isinstance(d, dict) and d.get("outcome") == "unknown" for d in details
        )
        err_msg = "；".join(raw_res.get("errors") or [])
        if has_unknown:
            return "unknown", [], err_msg or "通知请求超时或连接中断，平台是否接收未知"
        return "failed", [], err_msg or "外部通知通道返回明确失败"
    if isinstance(raw_res, list):
        if raw_res:
            return "platform_accepted", list(raw_res), ""
        return "failed", [], "外部通知通道返回空列表"
    return "failed", [], "外部通知返回格式未知"


def _send_window_observation(signal_id, code, name, title, message, price, quote, market, bucket, clock):
    """Use the existing phone opt-in. The event has already been reserved as observation only."""
    now = clock()
    day = now.date().isoformat()
    discovery = get_settings()
    cfg = discovery.get("discovery", {})
    allowed, current_bucket, _ = _observation_window_for_time(now)
    quote_ok, _ = is_quote_fresh_for_live(quote, now_bj=now, max_stale_seconds=60)
    if not (allowed and current_bucket == bucket and signal_id.startswith(day + ":")
            and quote_ok and market.get("level") in {"green", "yellow", "red"}
            and cfg.get("enabled", True) and cfg.get("push_live_enabled", False)
            and _enabled_external_channels(discovery) and not is_code_voided_today(day, code)):
        return "local_only"
    # Preserve the reservation before transport. No retries after uncertain delivery.
    from backend.db import get_conn
    with get_conn() as connection:
        claimed = connection.execute(
            """UPDATE opportunity_events SET delivery_status='pending'
               WHERE signal_id=? AND status='window_obs_local' AND delivery_status='local_only'""",
            (signal_id,),
        )
        if claimed.rowcount != 1:
            return "already_reserved"
    try:
        result = dispatch_external_notification(title, message, return_detail=True)
        outcome, accepted, _ = _classify_dispatch_result(result)
    except Exception:
        outcome, accepted = "unknown", []
    update_opportunity_delivery(
        signal_id, status="window_obs_sent" if outcome == "platform_accepted" else "window_obs_local",
        delivery_status=outcome, payload_patch={"accepted_channels": accepted}, release_cash=True,
    )
    event("dynamic", {"platform_accepted": "PLATFORM_ACCEPTED", "unknown": "DELIVERY_UNKNOWN", "failed": "DELIVERY_FAILED"}[outcome],
          symbol=code, at=now)
    return outcome


_paused_plans = set()


def _invalidate(day, code, cand, price, stamp):
    key = (day, code, cand["plan_id"])
    _paused_plans.add(key)
    if not void_plan(*key, price, stamp):
        raise ValueError("计划版本已变化，停止核验")
    _paused_plans.discard(key)


def _quote_active(q, plan):
    raw = "".join(x for x in str(q.get("time") or "") if x.isdigit())
    start = "".join(x for x in str(plan.get("effective_at") or "") if x.isdigit())
    return len(raw) >= 14 and raw[:14] >= start[:14]


def _verify_current(day, code, cand, when, errors):
    SCANNER_STATE["req_counts"]["m1_reqs"] += 1
    bars = fetch_intraday_m1_ohlc(code, count=260, target_date=day, route_group="scanner", cache_ttl=0)
    SCANNER_STATE["req_counts"]["minute_reqs"] += 1
    points = fetch_intraday_series(code, route_group="scanner", allow_demo_fallback=False)
    for k, data, rows in (("m1", bars, "bars"), ("minute", points, "points")):
        if not data.get("is_live") or data.get("error") or not data.get(rows) or data.get("rate_limited"):
            errors[k] = errors.get(k, 0) + 1
            SCANNER_STATE["req_counts"]["failures"] += 1
    result = verify_m1_stabilization(
        bars, points, when, code=code, effective_at=cand["effective_at"],
        effective_at_hhmm=cand["effective_at_hhmm"], invalid_price=cand["invalid_price"],
        verified_through_hhmm=cand.get("verified_through_hhmm") or None)
    if result.get("voided"):
        _invalidate(day, code, cand, result.get("triggered_price"), when.strftime("%Y-%m-%d %H:%M:%S"))
    elif result.get("m1_gap_count") or "VWAP" in result.get("reason","") and not result.get("ok") and "缺" in result["reason"]:
        errors["minute_gap"] = errors.get("minute_gap",0) + 1
    return result


def _current_plan(day, code, cand, m1, when):
    if threading.current_thread() is _SCANNER_THREAD and _SCANNER_STOP_EVENT.is_set():
        return False
    if time.monotonic()>getattr(_ROUND_CONTEXT,"deadline",float("inf")):
        return False
    if is_code_voided_today(day,code) or day != when.date().isoformat():
        return False
    if not cand.get("plan_id"):
        return True
    active = get_active_discovery_plan(day,code)
    return bool(active and active["plan_id"] == cand["plan_id"] and active["status"] == "active"
                and (day,code,cand["plan_id"]) not in _paused_plans
                and _expected_latest_completed_bar_min(when,15) == _hhmm_to_min(m1.get("last_bar_time","")))



def audit_and_dispatch_candidate(
    pre: dict,
    stage1_res: dict,
    m1_res: dict,
    now_dt: dt.datetime | None = None,
    *,
    strategy_id: str = "v1_ultrashort",
    effective_at_hhmm: str | None = None,
    clock_fn: Callable[[], dt.datetime] | None = None,
    round_errors: dict | None = None,
) -> dict:
    """单次同源终审 + 方案 A 精确核算 + 耗时后二次时钟/双开关/报价复核 + SQLite 原子资金互斥 + 准确投递状态机。"""
    t_entry_mono = time.monotonic()

    def _current_time() -> dt.datetime:
        if clock_fn is not None:
            t = clock_fn()
            return t if t.tzinfo else t.replace(tzinfo=BJ_TZ)
        if now_dt is None:
            return now_beijing()
        # Support tests that advance now_beijing() during slow announcement calls!
        nb = now_beijing()
        if nb.date() == now_dt.date() and nb >= now_dt:
            return nb
        elapsed = max(0.0, time.monotonic() - t_entry_mono)
        return now_dt + dt.timedelta(seconds=elapsed)

    now_start = _current_time()
    code = pre["code"]
    name = pre.get("name", code)
    today_str = now_start.date().isoformat()
    settings = get_settings()
    acct_cfg = settings["account"]
    disc_cfg = settings.get("discovery", {})
    if not bool(disc_cfg.get("enabled", True)):
        return {"ok": False, "status": "cancelled", "reason": "盘中机会发现已关闭"}

    is_shadow = not bool(disc_cfg.get("push_live_enabled", False))
    stop_min_pct = float(disc_cfg.get("struct_stop_min_pct", 3.0))
    stop_max_pct = float(disc_cfg.get("struct_stop_max_pct", 7.5))
    soft_ratio = float(disc_cfg.get("soft_stop_ratio", 0.6))

    in_window, bucket, win_reason = _session_bucket_for_time(now_start)
    if not in_window:
        return {"ok": False, "status": "outside_window", "reason": win_reason}

    if is_code_voided_today(today_str, code):
        return {"ok": False, "status": "voided", "reason": "当日已触发作废纪律"}

    # 1) Complete 30-day announcement audit FIRST (on isolated scanner route_group!) so slow HTTP finishes BEFORE final quote snapshot!
    SCANNER_STATE["req_counts"]["ann_reqs"] += 1
    ann = fetch_recent_announcements(code, days=30, route_group="scanner")
    now_post_ann = _current_time()
    ann_checked_at = str((ann or {}).get("fetched_at") or now_post_ann.strftime("%H:%M:%S"))

    # 2) Post-announcement MANDATORY re-check of clock, window, BOTH switches, and daily voids!
    in_window_post, bucket_post, win_reason_post = _session_bucket_for_time(now_post_ann)
    if not in_window_post:
        return {"ok": False, "status": "outside_window", "reason": f"公告核验后已越过提醒窗口：{win_reason_post}"}

    settings = get_settings()
    acct_cfg = settings["account"]
    disc_cfg = settings.get("discovery", {})
    if not bool(disc_cfg.get("enabled", True)):
        return {"ok": False, "status": "cancelled", "reason": "终审期间盘中发现已关闭，取消后续动作"}
    # Re-read push_live_enabled dynamically! If user turned it OFF mid-flight, NEVER send externally!
    is_shadow = not bool(disc_cfg.get("push_live_enabled", False))
    bucket = bucket_post

    if is_code_voided_today(today_str, code):
        return {"ok": False, "status": "voided", "reason": "公告核验期间触发当日作废纪律"}

    # 2.5) Complete potentially slow local portfolio valuation BEFORE taking final fresh quote snapshot!
    used_mv, same_code_mv = get_real_portfolio_exposure(code_for_same=code)

    # 3) Single combined fresh final quote fetch AFTER slow announcement & portfolio exposure complete!
    SCANNER_STATE["req_counts"]["quote_batches"] += 1
    q_pack = fetch_live_quotes_strict([code], include_index=True, route_group="scanner", max_workers=1)
    if q_pack.get("rate_limited"):
        SCANNER_STATE["req_counts"]["failures"] += 1
        return {"ok": False, "status": "rate_limited", "reason": "终审报价触发限流"}
    idx_q = q_pack.get("index_quote")
    stk_q = (q_pack.get("quotes") or {}).get(code)
    now_final = _current_time()
    now_str = now_final.strftime("%Y-%m-%d %H:%M:%S")

    in_window_fin, bucket_fin, win_reason_fin = _session_bucket_for_time(now_final)
    if not in_window_fin:
        return {"ok": False, "status": "outside_window", "reason": f"终审报价后已越过提醒窗口：{win_reason_fin}"}
    bucket = bucket_fin

    # 4) Dual freshness gate on the fresh final snapshot (strict gates push; wide logged for comparison; rejects future clock skew > 15s)
    dual = evaluate_dual_freshness(idx_q, stk_q, now_bj=now_final)
    stage1_res["audit_dual"] = dual
    if not dual["strict_ok"]:
        _record_freshness_metrics(dual, code, now_final, "rejected_freshness")
        return {"ok": False, "status": "stale_quote", "reason": f"终审时效未过严组门槛：{dual['strict_reason']}", "dual": dual}

    if stage1_res.get("plan_id"):
        if not _quote_active(stk_q, stage1_res):
            return dict(ok=False,status="observed",reason="终审报价早于计划生效时间")
        price = float(stk_q.get("price") or 0)
        if (not stk_q.get("is_suspended") and float(stk_q.get("open") or 0) > 0
                and float(stk_q.get("volume") or 0) > 0 and 0 < price <= stage1_res["invalid_price"]):
            _invalidate(today_str,code,stage1_res,price,now_str)
            return dict(ok=False,status="voided",reason="可信终审价跌破计划失效线，当日作废")
        if _expected_latest_completed_bar_min(now_final,15) != _hhmm_to_min(m1_res["last_bar_time"]):
            m1_res = _verify_current(today_str, code, stage1_res, now_final,
                                     round_errors if round_errors is not None else {})
            if not m1_res["ok"]:
                return dict(ok=False,status="voided" if m1_res.get("voided") else "observed",reason=m1_res["reason"])
        if not _current_plan(today_str,code,stage1_res,m1_res,_current_time()):
            return dict(ok=False,status="observed",reason="计划或结算分钟变化，等待重新核验")
        if stage1_res.get("ratio_limit") and float(stk_q.get("v_ratio") or 0) > float(stage1_res["ratio_limit"]):
            stage1_res["comparison"] = "量比已超限（仅对照，未改变模板）"

    # 5) Live market light re-verification using this exact fresh index quote
    mkt = get_market_thermometer(
        now_bj=now_final,
        allow_live_fetch=False,
        max_stale_seconds=30,
        require_afternoon_fresh=True,
        live_index_quote=idx_q,
    )
    if now_dt is None:
        update_shared_market_state(mkt)

    is_red_market = (mkt.get("level") == "red")
    if (not mkt.get("v1_eligible", False)) and (not is_red_market):
        _record_freshness_metrics(dual, code, now_final, f"blocked_market_{mkt.get('level')}")
        return {
            "ok": False,
            "status": "market_blocked",
            "reason": f"大盘状态({mkt.get('light')}/{mkt.get('freshness_label')})未确认，暂停新入场提醒",
            "market": mkt,
        }

    # 6) Announcement completeness & risk gate
    if (not ann) or ann.get("status") != "clean" or (not bool(ann.get("complete", False))):
        _record_freshness_metrics(dual, code, now_final, "blocked_announcement")
        reason = f"公告排雷未通过或分页不完整({(ann or {}).get('summary', '拉取失败')})，仅本地观察"
        sig_id = f"{today_str}:{code}:ann_obs:{now_final.strftime('%H%M')}"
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

    # 7) Strict tradability + executable ask1 + latest price integrity guard (NEVER replace missing ask1 with last_p!)
    if bool(stk_q.get("is_suspended")):
        return {"ok": False, "status": "untradable", "reason": "终审拦截：标的处于停牌状态"}
    open_p = float(stk_q.get("open") or 0.0)
    if open_p <= 0.0:
        return {"ok": False, "status": "untradable", "reason": "终审拦截：当日开盘价无效/为零（非正常连续交易状态）"}
    if "volume" in stk_q and float(stk_q.get("volume") or 0.0) <= 0.0:
        return {"ok": False, "status": "untradable", "reason": "终审拦截：当日成交量为零（非正常可交易状态）"}
    raw_ask1 = stk_q.get("ask1")
    ask1 = float(raw_ask1 or 0.0)
    last_p = float(stk_q.get("price") or 0.0)
    if ask1 <= 0.0:
        return {"ok": False, "status": "no_ask1", "reason": "终审拦截：缺少有效卖一价(ask1)，禁止用最新成交价替代执行终审"}
    if last_p <= 0.0:
        return {"ok": False, "status": "invalid_price", "reason": "终审拦截：最新成交价无效"}
    plan_inv = float(stage1_res.get("invalid_price") or 0.0)
    if plan_inv > 0.0 and last_p <= plan_inv:
        return {"ok": False, "status": "voided", "reason": f"终审拦截：最新价 {last_p:.2f} 已跌破计划失效线 {plan_inv:.2f}"}
    ref_buy_price = round(ask1, 2)

    # 8) Structural Plan A evaluation (base cash check first, then atomic mutex inside SQLite BEGIN IMMEDIATE!)
    base_cash = real_cash_limit(acct_cfg)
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
        pattern_upper_bound=stage1_res.get("v1_pattern_upper"), pattern_lower_bound=stage1_res.get("v1_pattern_lower"),
        stop_min_pct=stop_min_pct,
        stop_max_pct=stop_max_pct,
        soft_ratio=soft_ratio,
        is_demo_data=False,
        allow_red_countertrend_alert=is_red_market,
    )

    if not base_struct["eligible"]:
        _record_freshness_metrics(dual, code, now_final, "observed_plan_rejected")
        sig_id = f"{today_str}:{code}:obs:{now_final.strftime('%H%M')}"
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

    # Latest trade price MUST NOT already be at or below structural hard_stop (even if ask1 is higher!)
    if float(base_struct.get("hard_stop") or 0.0) > 0.0 and last_p <= float(base_struct["hard_stop"]):
        return {
            "ok": False,
            "status": "price_broken",
            "reason": f"终审拦截：最新成交价 {last_p:.2f} 已跌破方案硬止损 {base_struct['hard_stop']:.2f}（即使卖一 {ask1:.2f} 仍高于止损也禁止触发）",
            "struct_plan": base_struct,
        }

    # Pre-check against currently reserved cash to size shares accurately if cash is partially occupied
    # P0-1: Red-light countertrend observations NEVER collide with or consume formal reserved_cash!
    final_struct = base_struct
    if (not is_red_market) and reserved_cash > 0:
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
            pattern_upper_bound=stage1_res.get("v1_pattern_upper"), pattern_lower_bound=stage1_res.get("v1_pattern_lower"),
            stop_min_pct=stop_min_pct,
            stop_max_pct=stop_max_pct,
            soft_ratio=soft_ratio,
            is_demo_data=False,
            allow_red_countertrend_alert=False,
        )
        if not eff_struct["eligible"]:
            _record_freshness_metrics(dual, code, now_final, "cash_conflict_standby")
            p_base = base_struct["plan"]
            need_cash = round(p_base["buy_amt"] + p_base["buy_fee"], 2)
            c_reason = f"共享可用资金互斥：本计划需 {need_cash:.2f} 元，今日未放弃候选已占位 {reserved_cash:.2f} 元，剩余可用约 {eff_cash:.2f} 元；暂列为互斥备选（低级观察），不推送正式入场。"
            _record_standby_event(
                today_str, code, name, strategy_id, bucket, ref_buy_price, base_struct, mkt, idx_q, stk_q, ann_checked_at, m1_res, c_reason, now_str
            )
            add_alert(code, name, "obs_pattern", f"【低级形态观察·资金互斥】{name}({code})", f"{name}({code}) 形态达标，但{c_reason}", ref_buy_price)
            return {"ok": False, "status": "cash_conflict_standby", "reason": c_reason, "struct_plan": base_struct, "low_level_observed": True}
        final_struct = eff_struct

    # 9) Format unified opportunity message from THIS single final audit snapshot
    p_fin = final_struct["plan"]
    worst=final_struct.get("ceiling_metrics") or p_fin
    need_cash_fin = round(worst["buy_amt"] + worst["buy_fee"], 2)
    idx_qt = str(idx_q.get("time") or "")
    stk_qt = str(stk_q.get("time") or "")
    strat_label = "V1" if "v1" in strategy_id else strategy_id
    sector_lbl = str(pre.get("sector") or "")
    title, msg = format_opportunity_phone_message(
        strategy_label=strat_label,
        code=code,
        name=name,
        now_dt=now_final,
        mkt=mkt,
        m1_res=m1_res,
        struct_plan=final_struct,
        idx_quote_time=idx_qt,
        stk_quote_time=stk_qt,
        ann_checked_at=ann_checked_at,
        is_shadow=is_shadow,
        sector=sector_lbl,
        stk_age_sec=dual.get("stk_age_sec"),
    )

    from backend.market_data import parse_quote_timestamp_bj
    source_times=[parse_quote_timestamp_bj(t) for t in (stk_qt,idx_qt)]
    expires=min([now_final.replace(hour=11 if now_final.hour<12 else 14,minute=30 if now_final.hour<12 else 50,second=0,microsecond=0)]+[t+dt.timedelta(seconds=30) for t in source_times if t])
    band=final_struct.get("min_buy_price")
    if band:
        if is_red_market:
            msg+=f"\n逆势观察参考 {stage1_res.get('plan_id') or '待核'} · 参考带 {band:.2f}–{final_struct['max_buy_price']:.2f} 元，试算占款 {need_cash_fin:.2f} 元（不占正式额度与资金），试算净亏 {worst['hard_net_loss']:.2f} 元。最迟 {expires:%H:%M:%S} 失效，变灯须重检，不自动升级为正式计划。"
        else:
            msg+=f"\n计划 {stage1_res.get('plan_id') or '待核'} · 参考带 {band:.2f}–{final_struct['max_buy_price']:.2f} 元，按上限占款 {need_cash_fin:.2f} 元，计划净亏 {worst['hard_net_loss']:.2f} 元。最迟 {expires:%H:%M:%S} 失效，超价或门禁变化立即作废。新仓 T+1 锁定，跳空可能超预算，仅供人工复核。"
    # 9.5) Pre-reservation freshness & window re-check against CURRENT clock (prevents post-quote stall from leaking!)
    now_pre_res = _current_time()
    in_win_res, _, win_res_reason = _session_bucket_for_time(now_pre_res)
    if not _current_plan(today_str,code,stage1_res,m1_res,now_pre_res):
        return dict(ok=False,status="observed",reason="占位前计划或结算分钟已变化")
    if not in_win_res:
        return {"ok": False, "status": "outside_window", "reason": f"占位前复核已过窗：{win_res_reason}"}
    dual_res = evaluate_dual_freshness(idx_q, stk_q, now_bj=now_pre_res)
    if not dual_res["strict_ok"]:
        _record_freshness_metrics(dual_res, code, now_pre_res, "rejected_pre_reserve_freshness")
        return {"ok": False, "status": "stale_quote", "reason": f"占位前报价已过严组时效：{dual_res['strict_reason']}", "dual": dual_res}

    # Check external channels BEFORE atomic reservation in live mode!
    enabled_chs = _enabled_external_channels(settings)
    local_only_live = (not is_shadow) and (len(enabled_chs) == 0)

    sig_id = f"{today_str}:{code}:{strategy_id}:{uuid.uuid4().hex[:8]}"
    formal_allowed_flag = bool(final_struct.get("formal_allowed", not is_red_market)) and (not is_red_market)
    red_ct_flag = bool(final_struct.get("red_countertrend", is_red_market)) or is_red_market
    formal_blk_reason = str(
        final_struct.get("formal_block_reason")
        or ("大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行。" if red_ct_flag else "")
    )
    init_status = (
        ("countertrend_shadow" if is_shadow else ("countertrend_local" if local_only_live else "countertrend_pending"))
        if red_ct_flag
        else ("shadow_ready" if is_shadow else ("local_only" if local_only_live else "pending"))
    )
    ev_payload = {
        "plan_id": stage1_res.get("plan_id"),
        "signal_id": sig_id,
        "trade_date": today_str,
        "code": code,
        "name": name,
        "strategy_id": strategy_id,
        "source": "dynamic",
        "session_bucket": bucket,
        "status": init_status,
        "delivery_status": "shadow" if is_shadow else ("local_only" if local_only_live else "pending"),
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
        "buy_amt": worst["buy_amt"],
        "reserved_cash": 0.0 if red_ct_flag else need_cash_fin,
        "cash_released": 1 if red_ct_flag else 0,
        "market_prev_light": (mkt.get("prev_close") or {}).get("light", ""),
        "market_today_light": mkt.get("light", ""),
        "idx_quote_time": idx_qt,
        "stk_quote_time": stk_qt,
        "ann_checked_at": ann_checked_at,
        "reason_text": m1_res.get("reason", ""),
        "reject_reason": "" if not local_only_live else "未配置任何外部手机通知通道，仅记录本地提醒（未标平台已接受）",
        "payload": {
            "title": title,
            "message": msg,
            "sector": sector_lbl,
            "formal_allowed": formal_allowed_flag,
            "red_countertrend": red_ct_flag,
            "formal_block_reason": formal_blk_reason,
            "observation_only": red_ct_flag,
            "trial_shares": p_fin["rec_shares"],
            "plan_id":stage1_res.get("plan_id"),"min_buy_price":band,"expires":expires.isoformat(),
            "ceiling_metrics":worst,
            "dual_freshness": dual_res,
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
    # 10) SINGLE ATOMIC BEGIN IMMEDIATE transaction!
    # P0-1: Red-light countertrend uses observation_mode=True (zero formal quota & zero formal cash!)
    if red_ct_flag:
        resv = reserve_opportunity_event(
            ev_payload,
            consume_quota=False,
            shadow_mode=is_shadow,
            check_cash_mutex=False,
            observation_mode=True,
        )
    else:
        resv = reserve_opportunity_event(ev_payload, consume_quota=True, shadow_mode=is_shadow, check_cash_mutex=True)
    if not resv.get("ok"):
        reason_code = resv.get("reason", "quota_blocked")
        if red_ct_flag:
            _record_freshness_metrics(dual_res, code, now_pre_res, f"obs_blocked_{reason_code}")
            return {"ok": False, "status": reason_code, "reason": resv.get("message", "观察去重或配额已满"), "formal_allowed": False, "red_countertrend": True}
        if reason_code == "cash_conflict_standby":
            _record_freshness_metrics(dual_res, code, now_pre_res, "cash_conflict_standby_atomic")
            c_reason = resv.get("message", "共享可用资金互斥")
            _record_standby_event(
                today_str, code, name, strategy_id, bucket, ref_buy_price, final_struct, mkt, idx_q, stk_q, ann_checked_at, m1_res, c_reason, now_str
            )
            add_alert(code, name, "obs_pattern", f"【低级形态观察·资金互斥】{name}({code})", f"{name}({code}) 形态达标，但{c_reason}", ref_buy_price)
            return {"ok": False, "status": "cash_conflict_standby", "reason": c_reason, "struct_plan": final_struct, "low_level_observed": True}
        _record_freshness_metrics(dual_res, code, now_pre_res, f"quota_blocked_{reason_code}")
        q_msg = resv.get("message", "额度已满")
        # P0-1: Even when formal quota is full, preserve low-level pattern observation (not blocking discovery!)
        if reason_code in ("daily_quota_full", "morning_quota_full", "afternoon_quota_full"):
            obs_sig = f"{today_str}:{code}:pattern_obs:{now_pre_res.strftime('%H%M')}"
            obs_ev = dict(
                ev_payload,
                signal_id=obs_sig,
                status="pattern_obs_shadow" if is_shadow else "pattern_obs_local",
                delivery_status="local_only",
                reserved_cash=0.0,
                cash_released=1,
                reject_reason=f"正式额度已满({q_msg})，降级为低级形态观察",
            )
            obs_resv = reserve_opportunity_event(obs_ev, consume_quota=False, check_cash_mutex=False, observation_mode=True)
            if obs_resv.get("ok"):
                add_alert(code, name, "obs_pattern", f"【低级形态观察·正式额度已满】{name}({code})", f"{name}({code}) 形态与风控均达标，但{q_msg}；已记入低级观察列表（不占正式额度与资金）。", ref_buy_price)
        return {"ok": False, "status": "quota_blocked", "reason": q_msg, "low_level_observed": reason_code in ("daily_quota_full", "morning_quota_full", "afternoon_quota_full")}

    if not _current_plan(today_str,code,stage1_res,m1_res,_current_time()):
        update_opportunity_delivery(sig_id,status="cancelled",delivery_status="cancelled",
                                    reject_reason="占位期间计划或分钟变化",release_cash=True)
        return dict(ok=False,status="cancelled",reason="占位期间计划或分钟变化")
    try:
        from backend.trade_plan import freeze
        freeze(
            dict(
                ev_payload,
                status="COUNTERTREND_OBSERVED" if red_ct_flag else "READY",
                formal_allowed=formal_allowed_flag,
                red_countertrend=red_ct_flag,
                formal_block_reason=formal_blk_reason,
                shares=0 if red_ct_flag else p_fin["rec_shares"],
                expires=expires.strftime("%Y-%m-%d %H:%M:%S"),
            )
        )
    except Exception:
        pass
    _record_freshness_metrics(
        dual_res,
        code,
        now_pre_res,
        init_status if red_ct_flag else ("shadow_ready" if is_shadow else ("local_only" if local_only_live else "live_dispatch")),
    )

    # Shadow / Engineering-Observe mode: NEVER push externally!
    if is_shadow:
        return {
            "ok": True,
            "status": "countertrend_shadow" if red_ct_flag else "shadow_ready",
            "formal_allowed": formal_allowed_flag,
            "red_countertrend": red_ct_flag,
            "signal_id": sig_id,
            "title": title,
            "message": msg,
            "struct_plan": final_struct,
            "dual": dual_res,
        }

    # No external phone channel configured -> NEVER mark platform_accepted!
    if local_only_live:
        add_alert(code, name, "obs_red" if red_ct_flag else "buy_hit", title, msg, ref_buy_price)
        return {
            "ok": True,
            "status": "countertrend_local" if red_ct_flag else "local_only",
            "delivery_status": "local_only",
            "formal_allowed": formal_allowed_flag,
            "red_countertrend": red_ct_flag,
            "signal_id": sig_id,
            "title": title,
            "message": msg,
            "struct_plan": final_struct,
        }

    # 11) FINAL PRE-SEND GATE right before external HTTP call (re-check clock, STRICT FRESHNESS, BOTH switches, and void!)
    now_pre_send = _current_time()
    latest_disc = get_settings().get("discovery", {})
    in_win_send, _, win_send_reason = _session_bucket_for_time(now_pre_send)
    dual_send = evaluate_dual_freshness(idx_q, stk_q, now_bj=now_pre_send)
    if (
        (not in_win_send)
        or (not dual_send["strict_ok"])
        or (not bool(latest_disc.get("enabled", True)))
        or (not bool(latest_disc.get("push_live_enabled", False)))
        or not _current_plan(today_str, code, stage1_res, m1_res, now_pre_send)
    ):
        if not in_win_send:
            cancel_reason = f"发送前复核拦截：已过窗({win_send_reason})"
        elif not dual_send["strict_ok"]:
            cancel_reason = f"发送前复核拦截：报价已过期或时钟异常({dual_send['strict_reason']})"
        else:
            cancel_reason = "发送前复核拦截：盘中发现或正式推手机开关已关闭，或标的已作废"
        update_opportunity_delivery(
            sig_id,
            status="cancelled",
            delivery_status="cancelled",
            reject_reason=cancel_reason,
            release_cash=True,
        )
        return {"ok": False, "status": "cancelled", "signal_id": sig_id, "reason": cancel_reason, "dual": dual_send}

    # 12) External network dispatch strictly OUTSIDE DB write transaction!
    try:
        raw_dispatch = dispatch_external_notification(title, msg, return_detail=True)
        outcome, accepted_chs, err_summary = _classify_dispatch_result(raw_dispatch)
        if outcome == "platform_accepted":
            acc_at = _current_time().strftime("%Y-%m-%d %H:%M:%S")
            add_alert(code, name, "obs_red" if red_ct_flag else "buy_hit", title, msg, ref_buy_price)
            sent_status = "countertrend_sent" if red_ct_flag else "sent"
            update_opportunity_delivery(
                sig_id,
                status=sent_status,
                delivery_status="platform_accepted",
                payload_patch={"platform_accepted_at": acc_at, "accepted_channels": accepted_chs},
            )
            return {
                "ok": True,
                "status": sent_status,
                "delivery_status": "platform_accepted",
                "formal_allowed": formal_allowed_flag,
                "red_countertrend": red_ct_flag,
                "accepted_channels": accepted_chs,
                "platform_accepted_at": acc_at,
                "signal_id": sig_id,
                "title": title,
                "message": msg,
                "struct_plan": final_struct,
            }
        if outcome == "unknown":
            # Timeout / connection reset -> KEEP quota & cash reserved so restart NEVER double-sends!
            unk_status = "countertrend_unknown" if red_ct_flag else "unknown"
            update_opportunity_delivery(
                sig_id,
                status=unk_status,
                delivery_status="unknown",
                reject_reason=f"发送超时或结果未知({err_summary})，保留占位防重启重复发送",
                release_cash=red_ct_flag,
                payload_patch={"unknown_at": _current_time().strftime("%Y-%m-%d %H:%M:%S")},
            )
            return {
                "ok": False,
                "status": unk_status,
                "delivery_status": "unknown",
                "formal_allowed": formal_allowed_flag,
                "red_countertrend": red_ct_flag,
                "signal_id": sig_id,
                "reason": err_summary,
            }
        # Explicit failure -> release quota & cash cleanly!
        update_opportunity_delivery(
            sig_id,
            status="failed",
            delivery_status="failed",
            reject_reason=f"外部通道明确拒绝/失败({err_summary})，已释放占位",
            release_cash=True,
        )
        return {
            "ok": False,
            "status": "failed",
            "delivery_status": "failed",
            "formal_allowed": formal_allowed_flag,
            "red_countertrend": red_ct_flag,
            "signal_id": sig_id,
            "reason": err_summary,
        }
    except Exception as e:
        unk_status = "countertrend_unknown" if red_ct_flag else "unknown"
        update_opportunity_delivery(
            sig_id,
            status=unk_status,
            delivery_status="unknown",
            reject_reason=f"发送异常/结果未知({e})，保留占位防重启重复发送",
            release_cash=red_ct_flag,
            payload_patch={"unknown_at": _current_time().strftime("%Y-%m-%d %H:%M:%S")},
        )
        return {"ok": False, "status": "unknown", "delivery_status": "unknown", "signal_id": sig_id, "reason": str(e)}


def _record_standby_event(
    today_str: str,
    code: str,
    name: str,
    strategy_id: str,
    bucket: str,
    ref_buy_price: float,
    struct_plan: dict,
    mkt: dict,
    idx_q: dict,
    stk_q: dict,
    ann_checked_at: str,
    m1_res: dict,
    c_reason: str,
    now_str: str,
) -> None:
    p_base = struct_plan["plan"]
    sig_id = f"{today_str}:{code}:standby:{uuid.uuid4().hex[:6]}"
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
            "max_buy_price": struct_plan["max_buy_price"],
            "soft_stop": struct_plan["soft_stop"],
            "hard_stop": struct_plan["hard_stop"],
            "target_price": struct_plan["target_price"],
            "invalid_price": struct_plan["hard_stop"],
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


def _universe_cache_fingerprint(trade_date: str) -> str:
    """结合交易日、策略完整参数哈希、股票池/财务文件 mtime_ns 与数据更新时间生成指纹，策略改参或数据更新后毫秒级自动重建可达池"""
    import hashlib as _hl
    import json as _json
    import os as _os
    from backend import market_data as _md

    settings = get_settings()
    data_d = str(settings.get("data", {}).get("last_update_date", ""))
    fund_d = str(settings.get("data", {}).get("last_fundamentals_date", ""))
    s_ids = ",".join(settings.get("discovery", {}).get("strategies") or ["v1_ultrashort", "v2_slowbull"])
    s_ids += "+" + ",".join((settings.get("monitor_templates") or {}).get("templates") or [])
    try:
        st_payload = [
            {
                "id": s["id"],
                "engine_id": s.get("engine_id", ""),
                "updated_at": s.get("updated_at", ""),
                "params": s.get("params", {}),
            }
            for s in list_strategies()
        ]
        st_sig = _hl.md5(_json.dumps(st_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
    except Exception:
        st_sig = ""
    f_sigs = []
    for p in (_md.UNIVERSE_CSV, _md.FUNDAMENTALS_CSV):
        try:
            st = _os.stat(p)
            f_sigs.append(f"{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            f_sigs.append("0")
    return f"{trade_date}|{data_d}|{fund_d}|{s_ids}|{st_sig}|{'/'.join(f_sigs)}"


def ensure_daily_universe(trade_date: str | None = None, *, force_rebuild: bool = False) -> dict:
    t_date = trade_date or now_beijing().date().isoformat()
    fp = _universe_cache_fingerprint(t_date)
    with _SCANNER_LOCK:
        if (not force_rebuild) and _UNIVERSE_CACHE["key"] == fp and _UNIVERSE_CACHE["data"] is not None:
            return _UNIVERSE_CACHE["data"]
    data = build_daily_reachable_universe(trade_date=t_date)
    with _SCANNER_LOCK:
        _UNIVERSE_CACHE["key"] = fp
        _UNIVERSE_CACHE["data"] = data
        SCANNER_STATE["trade_date"] = t_date
        SCANNER_STATE["total_universe"] = data["total_universe"]
        SCANNER_STATE["full_universe_count"] = data.get("full_universe_count", data["total_universe"])
        SCANNER_STATE["kline_complete_count"] = data.get("kline_complete_count", data["total_universe"])
        SCANNER_STATE["kline_missing_count"] = data.get("kline_missing_count", 0)
        SCANNER_STATE["kline_complete_pct"] = data.get("kline_complete_pct", 0.0)
        SCANNER_STATE["reachable_count"] = data["reachable_count"]
        SCANNER_STATE["pending_review_count"] = data["pending_review_count"]
        SCANNER_STATE["strategy_counts"] = data["strategy_counts"]
        SCANNER_STATE["missing_fundamental_warnings"] = data["missing_fundamental_warnings"]
    return data


def run_discovery_round(
    *,
    force: bool = False,
    source: str | None = None,
    now_bj: dt.datetime | None = None,
    universe_override: dict | None = None,
    stage2_batch_limit: int = 12,
) -> dict:
    """执行一轮全市场动态可达池扫描（自动轮询与手动扫一轮共享串行锁防并发重复分配）。
    完全独立于 monitor.py 持仓风控，单只异常绝不中断后续标的。
    """
    global _STAGE2_ROTATION_OFFSET
    round_source = source if source in ("auto", "manual") else ("manual" if force else "auto")
    acquired = (
        _ROUND_RUN_LOCK.acquire(timeout=15.0)
        if force
        else _ROUND_RUN_LOCK.acquire(blocking=False)
    )
    if not acquired:
        now_skip = now_bj or now_beijing()
        if round_source == "auto":
            SCANNER_STATE["auto_skipped_lock_busy"] = int(SCANNER_STATE.get("auto_skipped_lock_busy") or 0) + 1
            record_lifecycle_event("lock_busy_skip", now_bj=now_skip, detail="自动轮次遇锁忙跳过，无异常抛错")
        return {
            **get_scanner_status(trade_date=now_skip.date().isoformat()),
            "skipped_lock_busy": True,
            "round_source": round_source,
        }

    try:
        t0 = time.perf_counter()
        round_mono = time.monotonic()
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
            SCANNER_STATE["session_phase"] = "paused"
            SCANNER_STATE["last_summary"] = "全市场盘中发现已关闭（实盘持仓风控与当日作废/额度照常生效）"
            return get_scanner_status(trade_date=today_str)

        session = get_market_session_info(now_bj=now_dt)
        SCANNER_STATE["session_phase"] = "trading" if session["is_open"] else "closed"
        if (not force) and (not session["is_open"]):
            SCANNER_STATE["last_summary"] = f"{session['status']}，全市场机会扫描待机中"
            return get_scanner_status(trade_date=today_str)

        _ROUND_CONTEXT.deadline=time.monotonic()+55
        SCANNER_STATE["started_at"]=now_str
        SCANNER_STATE["in_progress"]=True
        univ = universe_override if universe_override is not None else ensure_daily_universe(today_str)
        rmap = univ.get("reachable_map") or {}
        codes = list(rmap.keys())
        SCANNER_STATE["full_universe_count"] = univ.get("full_universe_count", univ.get("total_universe", len(codes)))
        SCANNER_STATE["kline_complete_count"] = univ.get("kline_complete_count", len(codes))
        SCANNER_STATE["kline_missing_count"] = univ.get("kline_missing_count", 0)
        SCANNER_STATE["kline_complete_pct"] = univ.get("kline_complete_pct", 100.0 if codes else 0.0)
        SCANNER_STATE["reachable_count"] = len(codes)

        if not codes:
            dur_empty = round(time.perf_counter() - t0, 2)
            SCANNER_STATE["last_round_date"] = today_str
            SCANNER_STATE["last_round_at"] = now_dt.strftime("%H:%M:%S")
            SCANNER_STATE["last_round_source"] = round_source
            if round_source == "auto":
                SCANNER_STATE["consecutive_auto_failures"]+=1
                event("dynamic","UNIVERSE_DATA_MISSING",at=now_dt)
                SCANNER_STATE["last_auto_round_at"] = now_dt.strftime("%H:%M:%S")
                SCANNER_STATE["auto_rounds_total"] = int(SCANNER_STATE.get("auto_rounds_total") or 0) + 1
            else:
                SCANNER_STATE["last_manual_round_at"] = now_dt.strftime("%H:%M:%S")
                SCANNER_STATE["manual_rounds_total"] = int(SCANNER_STATE.get("manual_rounds_total") or 0) + 1
            SCANNER_STATE["last_duration_sec"] = dur_empty
            SCANNER_STATE["degrade_reason"] = "可达池为空（请确认本地日线/财务缓存已更新）"
            SCANNER_STATE["last_summary"] = SCANNER_STATE["degrade_reason"]
            record_scanner_round(
                now_bj=now_dt,
                source=round_source,
                ok=False,
                duration_ms=dur_empty * 1000.0,
                expected_interval_sec=int(SCANNER_STATE.get("effective_poll_sec") or 60),
                full_universe_count=int(SCANNER_STATE["full_universe_count"]),
                kline_complete_count=int(SCANNER_STATE["kline_complete_count"]),
                reachable_count=0,
                degrade_reason=SCANNER_STATE["degrade_reason"],
                session_phase="trading" if session["is_open"] else "closed",
            )
            return get_scanner_status(trade_date=today_str)

        # Batch fetch real-time snapshots over isolated scanner route_group (ZERO disk writes, ZERO demo fallback!)
        batch_size = 60
        num_batches = max(1, math.ceil(len(codes) / batch_size))
        SCANNER_STATE["req_counts"]["quote_batches"] += num_batches
        q_pack = fetch_live_quotes_strict(
            codes,
            include_index=True,
            max_workers=2,
            route_group="scanner",
        )
        quotes = q_pack.get("quotes") or {}
        idx_q = q_pack.get("index_quote")
        rate_limited = bool(q_pack.get("rate_limited"))

        # Refresh shared market state (with strict afternoon check!)
        mkt_live = get_market_thermometer(
            now_bj=now_dt,
            allow_live_fetch=False,
            max_stale_seconds=60,
            require_afternoon_fresh=True,
            live_index_quote=idx_q,
        )
        if now_bj is None:
            update_shared_market_state(mkt_live)

        valid_cnt = 0
        susp_cnt = 0
        stale_cnt = 0
        miss_cnt = 0
        stage1_v1: list[dict] = []
        tail_v2: list[dict] = []
        s1_map: dict[str, dict] = {}  # v1.10.5: fresh stage-1 results (template checks) for the research alert gate
        fresh_codes: set[str] = set()
        mins_now = now_dt.hour * 60 + now_dt.minute
        is_tail_preview = (14 * 60 + 40 <= mins_now < 14 * 60 + 50)
        cur_hhmm = now_dt.strftime("%H:%M")

        s_params = univ.get("strategy_params") or {}
        s_engines = univ.get("strategy_engines") or {}

        # Load persisted active discovery plans (survives restart, lunch, and red light!)
        active_plans_map = {p["code"]: p for p in list_active_discovery_plans(today_str, status="active")}

        for c in codes:
            q = quotes.get(c)
            if not q:
                miss_cnt += 1
                continue
            if q.get("is_suspended"):
                susp_cnt += 1
                continue

            # MANDATORY freshness gate BEFORE counting valid_cnt or writing daily_voids!
            q_ok, q_reason = is_quote_fresh_for_live(q, now_bj=now_dt, max_stale_seconds=60, require_afternoon_fresh=True)
            if not q_ok:
                stale_cnt += 1
                continue
            valid_cnt += 1
            fresh_codes.add(c)

            # Check persisted active plan invalidation even during red light / morning guard!
            ap = active_plans_map.get(c)
            if ap and float(ap.get("invalid_price") or 0) > 0:
                live_p = float(q.get("price") or 0)
                if _quote_active(q,ap) and 0 < live_p <= float(ap["invalid_price"]):
                    _invalidate(today_str,c,ap,live_p,now_str)
                    active_plans_map.pop(c, None)
                    continue

            s1 = evaluate_stage1_for_code(rmap[c], q, s_params, s_engines, today_str, now_str, now_bj=now_dt)
            if s1.get("status") != "ok":
                continue
            s1_map[c] = s1

            if s1["matched_v1"]:
                # Persist plan effective_at & structural invalid_price durably in SQLite (NEVER overwrite existing!)
                plan_rec = active_plans_map.get(c) or get_active_discovery_plan(today_str, c)
                if plan_rec is None:
                    inv_base = min(float(s1.get("low") or s1["price"]), float(rmap[c]["prev_5d_low"]))
                    inv_price = math.floor(inv_base * 0.99 * 100.0 + 1e-9) / 100.0
                    plan_rec = upsert_active_discovery_plan(
                        today_str,
                        c,
                        plan_id=f"{today_str}:{c}:{uuid.uuid4().hex[:6]}",
                        strategy_id=s1.get("v1_strategy_id") or "v1_ultrashort",
                        effective_at=now_str,
                        effective_hhmm=cur_hhmm,
                        invalid_price=inv_price,
                        pattern_upper_bound=float(s1.get("v1_pattern_upper") or 0.0),
                    )
                    active_plans_map[c] = plan_rec
                if plan_rec["status"] != "active" or (today_str,c,plan_rec["plan_id"]) in _paused_plans:
                    continue
                stage1_v1.append(
                    {
                        **s1,
                        "v1_pattern_upper":min(s1["v1_pattern_upper"],plan_rec.get("pattern_upper_bound") or s1["v1_pattern_upper"]) if s1.get("v1_pattern_upper") else plan_rec.get("pattern_upper_bound"),
                        "plan_id": plan_rec["plan_id"],
                        "effective_at": plan_rec["effective_at"],
                        "effective_at_hhmm": plan_rec["effective_hhmm"],
                        "invalid_price": float(plan_rec["invalid_price"]),
                        "verified_through_hhmm": str(plan_rec.get("verified_through_hhmm") or ""),
                    }
                )
            if s1["matched_v2_tail"] and is_tail_preview:
                tail_v2.append(s1)

        # Coverage & adaptive degradation (strictly based on fresh valid quotes!)
        active_den = max(1, len(codes) - susp_cnt)
        coverage_pct = round((valid_cnt / active_den) * 100.0, 1)
        degrade_reasons = []
        round_source_errors: dict[str, int] = {}
        if int(q_pack.get("batches_failed") or 0) > 0:
            round_source_errors["quote_snapshot"] = int(q_pack.get("batches_failed") or 0)
        if rate_limited:
            degrade_reasons.append("行情源触发 HTTP 429 限流，扫描已自动退避（持仓风控不受影响）")
        if coverage_pct < 85.0:
            degrade_reasons.append(
                f"本轮新鲜报价覆盖率仅 {coverage_pct:.1f}%（有效 {valid_cnt}/{active_den}，过期 {stale_cnt}，缺失 {miss_cnt}），暂停新机会推送"
            )
        if mkt_live.get("level") == "unconfirmed":
            degrade_reasons.append(f"大盘处于 {mkt_live.get('light')}（{mkt_live.get('freshness_label')}），暂停新入场提醒")
        elif mkt_live.get("level") == "red":
            degrade_reasons.append(f"大盘处于 {mkt_live.get('light')}（{mkt_live.get('freshness_label')}）：正式策略暂不放行，个股机会继续扫描与逆势观察提醒")

        base_poll = int(disc_cfg.get("tail_poll_seconds", 45) if mins_now >= 14 * 60 + 30 else disc_cfg.get("poll_seconds", 60))
        eff_poll = min(180, base_poll * 2) if (rate_limited or coverage_pct < 85.0) else base_poll

        # Stage 2 + Final Audit with round-robin rotation & per-stock exception isolation!
        stage1_v1.sort(key=lambda x: (x.get("v_ratio") if x.get("v_ratio") is not None else 99.0))
        total_s1 = len(stage1_v1)
        batch_n = max(1, int(stage2_batch_limit))
        if total_s1 > batch_n:
            off = _STAGE2_ROTATION_OFFSET % total_s1
            rotated = stage1_v1[off:] + stage1_v1[:off]
            stage2_slice = rotated[:batch_n]
            _STAGE2_ROTATION_OFFSET = (off + batch_n) % total_s1
            backlog_cnt = total_s1 - len(stage2_slice)
        else:
            stage2_slice = stage1_v1
            _STAGE2_ROTATION_OFFSET = 0
            backlog_cnt = 0

        in_win, _, _ = _session_bucket_for_time(now_dt)
        in_obs_win, obs_bucket, obs_win_lbl = _observation_window_for_time(now_dt)
        dispatched_results = []
        stage2_checked = 0
        samples = 0
        strict_ok_round = 0
        wide_ok_round = 0

        mkt_scannable = bool(mkt_live.get("v1_eligible", False)) or (mkt_live.get("level") == "red")
        if SCANNER_STATE.get("needs_reverify"):
            degrade_reasons.append("恢复后须重新核验行情、分钟、公告与时间窗")
            event("dynamic", "REVERIFY", at=now_dt)
        # Chapter 2.4: Outside formal window (auction 09:15-09:30, early morning 09:30-09:55, tail 14:50-15:00),
        # emit non-formal dynamic observation alerts (never consuming formal quota/cash, never during lunch/closed!)
        if (not in_win) and in_obs_win and (not rate_limited) and coverage_pct >= 85.0 and mkt_scannable and not SCANNER_STATE.get("needs_reverify"):
            obs_targets = stage2_slice[:8] if stage2_slice else tail_v2[:8]
            for cand in obs_targets:
                c = cand["code"]
                if is_code_voided_today(today_str, c):
                    continue
                is_red = mkt_live.get("level") == "red"
                # This path only has a stage-one scan. Time of day is not stabilisation evidence.
                ev_stage = "pullback_shrink" if cand.get("matched_v1") and obs_bucket != "auction_obs" else "approaching"
                quote = quotes[c]
                basis = (
                    f"V1 回踩区间内，量比 {cand['v_ratio']:.2f}"
                    if ev_stage == "pullback_shrink" and cand.get("v_ratio") is not None
                    else "初筛形态匹配，未确认企稳"
                )
                obs_sig = f"{today_str}:{c}:{obs_bucket}:{ev_stage}:{uuid.uuid4().hex[:8]}"
                obs_resv = reserve_opportunity_event(
                    {
                        "signal_id": obs_sig,
                        "trade_date": today_str,
                        "code": c,
                        "name": cand.get("name", c),
                        "strategy_id": cand.get("v1_strategy_id") or "v1_ultrashort",
                        "source": "dynamic",
                        "session_bucket": obs_bucket,
                        "status": "window_obs_local",
                        "delivery_status": "local_only",
                        "buy_price": float(cand.get("price") or 0.0),
                        "reserved_cash": 0.0,
                        "cash_released": 1,
                        "market_today_light": mkt_live.get("light", ""),
                        "stk_quote_time": str(quote.get("time") or ""),
                        "reason_text": f"{obs_win_lbl} · {basis}（非正式入场）",
                        "event_stage": ev_stage,
                        "payload": {
                            "event_stage": ev_stage,
                            "formal_allowed": False,
                            "red_countertrend": is_red,
                            "observation_window": obs_bucket,
                            "observation_only": True,
                        },
                        "created_at": now_str,
                    },
                    consume_quota=False,
                    check_cash_mutex=False,
                    observation_mode=True,
                )
                if obs_resv.get("ok"):
                    red_pfx = "【红灯逆势·" if is_red else "【"
                    name = cand.get("name", c)
                    price = float(cand.get("price") or 0)
                    title = f"{red_pfx}{obs_win_lbl}】{name}({c})"
                    message = (
                        f"{name}({c}) {price:.2f}元 · 行情 {quote.get('time') or '未知'}。{basis}。"
                        f"大盘{mkt_live.get('light') or mkt_live.get('level')}，未通过分钟/公告/资金终审，"
                        "费后盈亏比和仓位待核。仅观察，不占正式额度与资金。"
                    )
                    add_alert(c, name, f"obs_{obs_bucket}", title, message, price)
                    outcome = "local_only"
                    if now_bj is None and not _SCANNER_STOP_EVENT.is_set() and time.monotonic() < _ROUND_CONTEXT.deadline:
                        outcome = _send_window_observation(obs_sig, c, name, title, message, price, quote, mkt_live, obs_bucket, now_beijing)
                    dispatched_results.append(
                        {"code": c, "ok": True, "status": "window_obs_local", "delivery_status": outcome,
                         "formal_allowed": False, "observation_window": obs_bucket}
                    )

        # P0-1, P0-2 & v1.10.4.1 §6: Independent full-market rotated discovery pool for V1 5-day-low research!
        # - Independent enable & external-push switches (respecting push_live_enabled).
        # - Rotation offset advances ONLY by the number of `rot_batch` stocks ACTUALLY checked before deadline!
        # - Effective coverage counts ONLY stocks whose bars+quote+state-machine actually completed (`r_sig.ok`).
        # - Breaks minute-collection circular dependency: pre-screened candidates lacking 3 completed 1m bars
        #   are automatically registered into `forecast_scheduler`'s minute observation queue (below holdings/stars).
        global _V1_RESEARCH_ROTATION_OFFSET, _V1_RESEARCH_SEEN_DATE, _V1_RESEARCH_SEEN_CODES, _V1_RESEARCH_AB_CACHE
        if _V1_RESEARCH_SEEN_DATE != today_str:
            _V1_RESEARCH_SEEN_DATE = today_str
            _V1_RESEARCH_SEEN_CODES = set()
            _V1_RESEARCH_ROTATION_OFFSET = 0
            _V1_RESEARCH_AB_CACHE = {}

        v1r_enabled = bool(disc_cfg.get("v1_research_enabled", True))
        v1r_ext_push = bool(disc_cfg.get("v1_research_external_push", False))
        v1r_pool_all = sorted(rmap.keys())
        v1r_pool_total = len(v1r_pool_all)
        v1r_scanned = 0
        v1r_dispatched = 0
        v1r_active_cands: list[dict] = []
        v1r_need_m1_codes: list[str] = []
        v1r_err = ""
        v1r_err_at = ""
        v1r_is_lunch = (11 * 60 + 30) < mins_now < (13 * 60)

        if not v1r_enabled:
            v1r_status = "disabled"
        elif v1r_is_lunch:
            v1r_status = "idle_lunch"
        elif not session.get("is_open"):
            v1r_status = "idle_closed"
        elif rate_limited or coverage_pct < 85.0:
            v1r_status = "degraded"
        elif not mkt_scannable:
            v1r_status = "degraded"
        elif SCANNER_STATE.get("needs_reverify"):
            v1r_status = "starting"
        elif v1r_pool_total == 0:
            v1r_status = "idle_empty"
        else:
            v1r_status = "healthy"
            try:
                from . import forecast_scheduler as _fsched, market_data as _md, minute_archive as _ma, v1_research_chain as _v1r
                batch_limit = 60
                priority_codes = [x["code"] for x in stage2_slice if x.get("code") in rmap]
                rot_batch = []
                start_idx = _V1_RESEARCH_ROTATION_OFFSET % v1r_pool_total if v1r_pool_total > 0 else 0
                if v1r_pool_total > 0:
                    for step in range(min(batch_limit, v1r_pool_total)):
                        rot_batch.append(v1r_pool_all[(start_idx + step) % v1r_pool_total])
                rot_set = set(rot_batch)
                ordered_batch = list(dict.fromkeys(priority_codes + rot_batch))
                rot_advanced = 0
                strat_cfg_now = (settings.get("strategies") or {}).get("v1") or {}
                from . import monitor_templates as _mt
                mt_cfg = _mt.get_monitor_config(settings)
                try:
                    from .db import get_strategy as _get_strategy
                    _v1r_st = _get_strategy(_v1r.V1_5D_RESEARCH_ID) or {}
                except Exception:
                    _v1r_st = {}
                v1r_params = dict(_v1r_st.get("params") or {})
                mkt_level_now = str(mkt_live.get("level") or "unknown")

                def _make_gate(code_g: str, name_g: str, meta_g: dict):
                    def _gate(feat_g: dict) -> dict:
                        s1_g = s1_map.get(code_g)
                        funnel_g = _v1r.evaluate_v1_5d_low_funnel(
                            code_g, name_g, feat_g,
                            params=v1r_params, fundamentals=meta_g.get("fund") or None,
                            market_level=mkt_level_now,
                            is_st=("ST" in name_g.upper()),
                            amt20_yi=(s1_g or {}).get("amt20_yi") or meta_g.get("amt20_yi"),
                        )
                        g = _mt.evaluate_alert_gate(
                            code_g, name_g, meta=meta_g, s1=s1_g, funnel=funnel_g,
                            quote_fresh=code_g in fresh_codes, market_level=mkt_level_now, cfg=mt_cfg,
                        )
                        g["funnel_stage"] = funnel_g.get("stage_passed")
                        _GATE_CACHE[code_g] = g
                        return g
                    return _gate

                _GATE_CACHE: dict[str, dict] = {}

                for cc in ordered_batch:
                    if time.monotonic() > _ROUND_CONTEXT.deadline or (
                        threading.current_thread() is _SCANNER_THREAD and _SCANNER_STOP_EVENT.is_set()
                    ):
                        break
                    if cc in rot_set:
                        rot_advanced += 1
                    q_c = quotes.get(cc)
                    if not q_c or q_c.get("is_demo"):
                        continue
                    try:
                        ab_raw = _md.load_stock_bars_for_ab_research(
                            cc, limit=160, now_bj=now_dt, allow_remote_refresh=False, enqueue_async_backfill=True
                        )
                        if ab_raw.get("is_demo"):
                            continue
                        d_bars = ab_raw.get("bars") if ab_raw.get("basis_provenance_verified") else ab_raw.get("trend_bars")
                        if not d_bars or len(d_bars) < 23:
                            continue
                        meta_c = rmap.get(cc) or {}
                        c_name = str(meta_c.get("name") or q_c.get("name") or cc)
                        _m1_c = _ma.get_bars(cc, today_str)
                        r_sig = _v1r.process_and_dispatch_v1_research_signal(
                            cc, c_name, d_bars, _m1_c, q_c,
                            source="dynamic",
                            market_level=str(mkt_live.get("level") or "unknown"),
                            market_light=str(mkt_live.get("light") or ""),
                            now_bj=now_dt,
                            dispatch_fn=None,  # Async isolated research pool & switch-gated!
                            alert_gate_fn=_make_gate(cc, c_name, meta_c),
                            round_started_mono=round_mono,
                        )
                        if r_sig.get("ok"):
                            v1r_scanned += 1
                            _V1_RESEARCH_SEEN_CODES.add(cc)
                        sig_st = r_sig.get("signal_state") or {}
                        feat_st = r_sig.get("features") or {}
                        st_name = sig_st.get("stage")
                        ab_cls = sig_st.get("ab_classification") or {}
                        ab_type_c = str(sig_st.get("ab_type") or ab_cls.get("ab_type") or "insufficient_evidence")
                        ab_label_c = str(sig_st.get("ab_label") or ab_cls.get("ab_label") or ab_type_c)
                        in_pool = (
                            (st_name is not None and r_sig.get("reason") != "outside_watch_zone")
                            or ab_type_c in ("type_a_uptrend_pullback", "type_b_post_correction_repair", "mixed_pattern", "trend_broken")
                        )
                        if in_pool:
                            completed_m1_n = sum(1 for b in _m1_c if b.get("complete") in (1, True))
                            stab_ev = sig_st.get("stabilization_evidence") or {}
                            # v1.10.4.8 #4: Trigger minute backfill not only when count<3, but ALSO when
                            # existing bars are stale, gapped, off-session, or invalid-source (m1_valid is False)!
                            needs_m1 = (completed_m1_n < 3) or (not bool(stab_ev.get("m1_valid")))
                            if needs_m1 and st_name != "voided" and cc not in v1r_need_m1_codes:
                                v1r_need_m1_codes.append(cc)
                            gate_c = r_sig.get("gate") or _GATE_CACHE.get(cc)
                            if gate_c is None:
                                try:
                                    gate_c = _make_gate(cc, c_name, meta_c)(feat_st) if feat_st.get("ok") else None
                                except Exception:
                                    gate_c = None
                            fund_info = _v1r._classify_fundamentals_status(meta_c.get("fund") or meta_c.get("fundamentals"), {**_v1r.DEFAULT_V1_5D_PARAMS, **strat_cfg_now, **v1r_params})
                            trend_ev_list = list(ab_cls.get("evidence") or [])
                            if not trend_ev_list:
                                sw_s = feat_st.get("swing_structure_status") or ""
                                if sw_s:
                                    trend_ev_list.append(f"波段结构:{sw_s}")
                            stab_summary_parts = []
                            if stab_ev.get("m1_valid"):
                                stab_summary_parts.append(f"1m连续({stab_ev.get('m1_count', 0)}根)")
                                if stab_ev.get("reclaimed_vwap"):
                                    stab_summary_parts.append("收回VWAP")
                                if stab_ev.get("vwap_slope_improving"):
                                    stab_summary_parts.append("VWAP斜率改善")
                            else:
                                stab_summary_parts.append(str(stab_ev.get("m1_reason") or ("分钟数据不足" if needs_m1 else "待企稳")))
                            br_lbl = str(sig_st.get("breakout_retest_label") or "")
                            if br_lbl:
                                stab_summary_parts.append(f"突破:{br_lbl}")
                            unmet_top = (sig_st.get("unmet_conditions") or [])[:2]
                            formal_ok = bool(sig_st.get("formal_allowed"))
                            formal_summary = (
                                "正式放行通过"
                                if formal_ok
                                else ("大盘红灯：仅观察，不占资金/额度" if sig_st.get("red_countertrend") else ("；".join(unmet_top) or "未通过正式终审（仅观察）"))
                            )
                            item = {
                                "code": cc,
                                "name": c_name,
                                "ab_type": ab_type_c,
                                "ab_label": ab_label_c,
                                "ab_short": str(ab_cls.get("ab_short") or ab_label_c),
                                "stage": st_name or "approaching",
                                "stage_label": sig_st.get("stage_label", st_name or "接近买点"),
                                "price": sig_st.get("price"),
                                "prior_l5": feat_st.get("prior_l5"),
                                "prior_l5_date": feat_st.get("prior_l5_date") or "",
                                "d5_pct": feat_st.get("d5_pct"),
                                "l5_broken": bool(feat_st.get("l5_broken")),
                                "support_price": feat_st.get("effective_support") or feat_st.get("prior_l5"),
                                "resistance_price": feat_st.get("resistance_20d") or feat_st.get("high_20d"),
                                "trend_evidence": "；".join(trend_ev_list[:2]) or "证据不足",
                                "stabilization_evidence": " · ".join(stab_summary_parts),
                                "stabilized": st_name in ("stabilizing", "condition_met_obs", "breakout_retest"),
                                "breakout_retest_status": sig_st.get("breakout_retest_status", "insufficient_evidence"),
                                "breakout_retest_label": br_lbl,
                                "fundamentals_status": fund_info.get("status", "filter_disabled"),
                                "fundamentals_label": fund_info.get("label", "该条件未启用"),
                                "fundamentals_date": fund_info.get("data_date", ""),
                                "announcements_status": "待单独公告终审（动态巡检不替代公告排雷）",
                                "formal_allowed": formal_ok,
                                "formal_gate_summary": formal_summary,
                                "red_countertrend": bool(sig_st.get("red_countertrend")),
                                "waiting_minute_data": needs_m1,
                                "price_basis_status": feat_st.get("price_basis_status", "unknown"),
                                "updated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                                # v1.10.5 §3: eligibility gate evaluated before any alert could be created
                                "gate_event_class": (gate_c or {}).get("event_class") or "not_evaluated",
                                "gate_alert_mode": (gate_c or {}).get("alert_mode") or mt_cfg.get("alert_mode"),
                                "gate_failed": list((gate_c or {}).get("failed") or [])[:4],
                                "gate_pending": list((gate_c or {}).get("pending") or [])[:4],
                                "gate_templates": list(mt_cfg.get("templates") or []),
                                "config_fingerprint": mt_cfg.get("config_fingerprint", ""),
                                "research_cycle": r_sig.get("cycle_id"),
                                "dispatch_reason": r_sig.get("reason") or ("dispatched" if r_sig.get("dispatched") else ""),
                            }
                            _V1_RESEARCH_AB_CACHE[cc] = item
                            if st_name and st_name != "voided" and r_sig.get("reason") != "outside_watch_zone":
                                v1r_active_cands.append(item)
                        if r_sig.get("dispatched"):
                            v1r_dispatched += 1
                            dispatched_results.append({
                                "code": cc,
                                "ok": True,
                                "status": "v1_research_obs",
                                "strategy_id": _v1r.V1_5D_RESEARCH_ID,
                                "stage": st_name,
                                "ab_type": ab_type_c,
                                "formal_allowed": bool(sig_st.get("formal_allowed")),
                                "delivery_outcome": (r_sig.get("external_dispatch") or {}).get("outcome", "local_only"),
                            })
                    except Exception as stock_exc:
                        v1r_err = f"{cc}: {type(stock_exc).__name__}: {stock_exc}"
                        v1r_err_at = now_dt.strftime("%H:%M:%S")
                        round_source_errors["v1_research_stock_exception"] = round_source_errors.get("v1_research_stock_exception", 0) + 1
                        event("scanner", "FAILED", cc, at=now_dt, correlation=v1r_err[:120])

                # Advance rotation cursor strictly by stocks actually reached before deadline!
                if v1r_pool_total > 0 and rot_advanced > 0:
                    _V1_RESEARCH_ROTATION_OFFSET = (start_idx + rot_advanced) % v1r_pool_total
                # Feed pre-screened candidates lacking 1m bars into minute observation queue (below holdings/stars)
                if v1r_need_m1_codes:
                    _fsched.register_research_minute_candidates(v1r_need_m1_codes)
            except Exception as pool_exc:
                v1r_status = "error"
                v1r_err = f"{type(pool_exc).__name__}: {pool_exc}"
                v1r_err_at = now_dt.strftime("%H:%M:%S")
                round_source_errors["v1_research_pool_exception"] = 1
                event("scanner", "FAILED", at=now_dt, correlation=v1r_err[:120])

        if v1r_err and v1r_status == "healthy":
            v1r_status = "degraded"
        cum_cov = round(len(_V1_RESEARCH_SEEN_CODES) / v1r_pool_total * 100.0, 1) if v1r_pool_total > 0 else 0.0
        try:
            from . import forecast_scheduler as _fsched_q
            _qs = _fsched_q.get_scheduler_status(with_stats=False).get("queue_status") or {}
        except Exception:
            _qs = {}
        # Cap daily A/B cache at 120 freshest items
        if len(_V1_RESEARCH_AB_CACHE) > 120:
            sorted_ab_keys = sorted(
                _V1_RESEARCH_AB_CACHE.keys(),
                key=lambda k: str(_V1_RESEARCH_AB_CACHE[k].get("updated_at") or ""),
                reverse=True,
            )[:120]
            _V1_RESEARCH_AB_CACHE = {k: _V1_RESEARCH_AB_CACHE[k] for k in sorted_ab_keys}
        ab_snap = get_ab_observation_pool(ab_filter="all", today_str=today_str, include_scanner_meta=False)
        SCANNER_STATE["v1_research_pool"] = {
            "enabled": v1r_enabled,
            "external_push_enabled": v1r_ext_push,
            "push_live_enabled": bool(disc_cfg.get("push_live_enabled", False)),
            "pool_total": v1r_pool_total,
            "scanned_this_round": v1r_scanned,
            "cumulative_scanned_today": len(_V1_RESEARCH_SEEN_CODES),
            "cumulative_coverage_pct": cum_cov,
            "rotation_offset": _V1_RESEARCH_ROTATION_OFFSET,
            "candidate_count": len(v1r_active_cands),
            "waiting_minute_count": len(v1r_need_m1_codes),
            "minute_queue_capacity": int(_qs.get("capacity") or 25),
            "minute_queue_active": len(_qs.get("active_codes") or []),
            "minute_queue_queued": int(_qs.get("queued_count") or 0),
            "dispatched_this_round": v1r_dispatched,
            "last_success_at": now_dt.strftime("%H:%M:%S") if v1r_status in ("healthy", "degraded") and v1r_scanned > 0 else SCANNER_STATE.get("v1_research_pool", {}).get("last_success_at", ""),
            "last_error": v1r_err,
            "last_error_at": v1r_err_at,
            "status": v1r_status,
            "ab_counts": ab_snap.get("counts") or {},
            "candidates": v1r_active_cands[:25],
        }

        if (not rate_limited) and coverage_pct >= 85.0 and in_win and mkt_scannable and not SCANNER_STATE.get("needs_reverify"):
            for cand in stage2_slice:
                c = cand["code"]
                if time.monotonic()>_ROUND_CONTEXT.deadline or (threading.current_thread() is _SCANNER_THREAD and _SCANNER_STOP_EVENT.is_set()):
                    round_source_errors["stage2_exception"]=1
                    break
                SCANNER_STATE["progress_at"]=now_beijing().isoformat(timespec="seconds")
                stage2_checked += 1
                try:
                    if is_code_voided_today(today_str, c):
                        continue
                    m1_res = _verify_current(today_str, c, cand, now_dt, round_source_errors)
                    if m1_res.get("verified_through_hhmm") and (not m1_res.get("voided")):
                        try:
                            update_active_discovery_plan_verified(today_str, c, str(m1_res["verified_through_hhmm"]))
                        except Exception:
                            pass

                    if m1_res.get("voided"):
                        cand["stage2_status"] = "voided"
                        cand["stage2_reason"] = m1_res.get("reason", "")
                        continue

                    if not m1_res.get("ok"):
                        cand["stage2_status"] = m1_res.get("status_code") or "waiting_stabilize"
                        cand["stage2_reason"] = m1_res.get("reason", "")
                        continue

                    cand["stage2_status"] = "stabilized"
                    cand["stage2_reason"] = m1_res.get("reason", "")
                    aud = audit_and_dispatch_candidate(
                        rmap[c],
                        cand,
                        m1_res,
                        now_dt if now_bj is not None else None,
                        strategy_id=cand.get("v1_strategy_id") or "v1_ultrashort",
                        effective_at_hhmm=cand.get("effective_at_hhmm"),
                        round_errors=round_source_errors,
                    )
                    dual_info = aud.get("dual") or cand.pop("audit_dual", {})
                    samples += int(bool(dual_info))
                    if dual_info.get("strict_ok"):
                        strict_ok_round += 1
                    if dual_info.get("wide_ok"):
                        wide_ok_round += 1
                    cand["audit_status"] = aud.get("status", "")
                    cand["audit_reason"] = aud.get("reason", "")
                    dispatched_results.append({"code": c, **aud})
                except Exception as exc:
                    # Single-stock exception isolation: NEVER abort remaining candidates!
                    SCANNER_STATE["req_counts"]["failures"] += 1
                    round_source_errors["stage2_exception"] = round_source_errors.get("stage2_exception", 0) + 1
                    cand["stage2_status"] = "error"
                    cand["stage2_reason"] = f"单股核验异常：{exc}"
                    dispatched_results.append({"code": c, "ok": False, "status": "error", "reason": str(exc)})

        dur = round(time.perf_counter() - t0, 2)
        minute_failed = any(round_source_errors.get(k) for k in ("m1","minute","minute_gap","stage2_exception"))
        if minute_failed:
            degrade_reasons.append("分钟核验失败或数据不完整")
        round_ok = valid_cnt>0 and coverage_pct>=85 and not rate_limited and not minute_failed and time.monotonic()<=_ROUND_CONTEXT.deadline
        completed=now_bj or now_beijing()
        SCANNER_STATE["completed_at"]=completed.isoformat(timespec="seconds")
        now_hms = completed.strftime("%H:%M:%S")
        SCANNER_STATE["last_round_date"] = today_str
        SCANNER_STATE["last_round_at"] = now_hms
        SCANNER_STATE["last_round_source"] = round_source
        if round_ok:
            SCANNER_STATE["last_success_at"] = now_hms

        if round_source == "auto":
            SCANNER_STATE["last_auto_round_at"] = now_hms
            SCANNER_STATE["auto_rounds_total"] = int(SCANNER_STATE.get("auto_rounds_total") or 0) + 1
            if round_ok:
                prev_fail = int(SCANNER_STATE.get("consecutive_auto_failures") or 0)
                SCANNER_STATE["auto_success_time"]=completed.isoformat(timespec="seconds")
                SCANNER_STATE["last_auto_success_at"] = now_hms
                SCANNER_STATE["auto_success_total"] = int(SCANNER_STATE.get("auto_success_total") or 0) + 1
                SCANNER_STATE["consecutive_auto_failures"] = 0
                SCANNER_STATE["last_auto_error"] = ""
                SCANNER_STATE["needs_reverify"] = False
                if prev_fail > 0:
                    record_lifecycle_event("auto_recover", now_bj=now_dt, detail=f"连续失败 {prev_fail} 轮后自动扫描已恢复")
            else:
                SCANNER_STATE["consecutive_auto_failures"] = int(SCANNER_STATE.get("consecutive_auto_failures") or 0) + 1
                SCANNER_STATE["last_auto_error_at"] = now_hms
                SCANNER_STATE["last_auto_error"] = "；".join(degrade_reasons) or "本轮自动扫描无有效新鲜报价"
                record_lifecycle_event("auto_error", now_bj=now_dt, detail=SCANNER_STATE["last_auto_error"])
        else:
            # Manual scan NEVER masks auto-scan failures or overwrites last_auto_success_at!
            SCANNER_STATE["last_manual_round_at"] = now_hms
            SCANNER_STATE["manual_rounds_total"] = int(SCANNER_STATE.get("manual_rounds_total") or 0) + 1
            if round_ok:
                SCANNER_STATE["last_manual_success_at"] = now_hms

        SCANNER_STATE["last_duration_sec"] = dur
        SCANNER_STATE["effective_poll_sec"] = eff_poll
        SCANNER_STATE["coverage_pct"] = coverage_pct
        SCANNER_STATE["valid_count"] = valid_cnt
        SCANNER_STATE["suspended_count"] = susp_cnt
        SCANNER_STATE["stale_count"] = stale_cnt
        SCANNER_STATE["missing_count"] = miss_cnt
        SCANNER_STATE["stage1_total_count"] = total_s1
        SCANNER_STATE["stage2_checked_count"] = stage2_checked
        SCANNER_STATE["stage2_backlog_count"] = backlog_cnt
        SCANNER_STATE["stage2_rotation_offset"] = _STAGE2_ROTATION_OFFSET
        SCANNER_STATE["rate_limited"] = rate_limited
        SCANNER_STATE["degrade_reason"] = "；".join(degrade_reasons)
        SCANNER_STATE["stage1_candidates"] = stage1_v1[:30]
        SCANNER_STATE["tail_v2_previews"] = tail_v2[:20]
        if mkt_live.get("level") == "red":
            rs = SCANNER_STATE.setdefault(
                "red_regime_stats",
                {"date": today_str, "scanned": 0, "stage1": 0, "confirmed": 0, "alerted": 0, "failed": 0, "voided": 0},
            )
            if rs.get("date") != today_str:
                rs.update(date=today_str, scanned=0, stage1=0, confirmed=0, alerted=0, failed=0, voided=0)
            rs["scanned"] += valid_cnt
            rs["stage1"] += total_s1
            rs["confirmed"] += sum(1 for x in stage2_slice if x.get("stage2_status") == "stabilized")
            rs["voided"] += sum(1 for x in stage2_slice if x.get("stage2_status") == "voided")
            rs["alerted"] += sum(1 for r in dispatched_results if r.get("status") in ("sent", "local_only", "shadow_ready"))
            rs["failed"] += sum(1 for r in dispatched_results if r.get("status") in ("failed", "unknown", "error"))
        mode_lbl = "正式推送已开启(含红灯逆势观察)" if push_live else "工程观察模式(仅本地记录拟推送)"
        backlog_note = f"，积压轮转 {backlog_cnt} 只" if backlog_cnt > 0 else ""
        src_lbl = "自动" if round_source == "auto" else "手动"
        SCANNER_STATE["last_summary"] = (
            f"[{src_lbl}] 全池完整 {SCANNER_STATE['kline_complete_count']}/{SCANNER_STATE['full_universe_count']} ({SCANNER_STATE['kline_complete_pct']}%) ｜ "
            f"可达池 {len(codes)} 只：新鲜有效 {valid_cnt} / 停牌 {susp_cnt} / 过期 {stale_cnt} / 缺失 {miss_cnt}（覆盖 {coverage_pct:.1f}%，耗时 {dur:.2f}s）｜ "
            f"阶段一 {total_s1} 只（本轮核验 {stage2_checked} 只{backlog_note}）｜ {mode_lbl}"
        )

        blocks=[]
        if not push_live: blocks.append("SHADOW_ONLY")
        if not _enabled_external_channels(settings): blocks.append("CHANNEL_NOT_CONFIGURED")
        if rate_limited: blocks.append("RATE_LIMIT")
        if coverage_pct<85: blocks.append("LOW_COVERAGE")
        if not in_win: blocks.append("WINDOW_CLOSED")
        if mkt_live.get("level") == "unconfirmed": blocks.append("MARKET_UNCONFIRMED")
        elif mkt_live.get("level") == "red": blocks.append("RED_COUNTERTREND_OBS")
        if minute_failed: blocks.append("M1_MISSING")
        if backlog_cnt: blocks.append("BACKLOG")
        evaluated = in_win and mkt_scannable and round_ok
        if in_win and not evaluated: blocks.append("STAGE_SKIPPED")
        if not total_s1 and evaluated: blocks.append("NOT_IN_ENTRY_ZONE")
        distinct=dict(stage1=[x["code"] for x in stage1_v1],stabilized=[],passed=[])
        for x in stage2_slice:
            status=x.get("audit_status")
            if x.get("stage2_status")=="stabilized":
                distinct["stabilized"].append(x["code"])
            if status in ("sent","unknown","failed","local_only","shadow_ready"):
                distinct["passed"].append(x["code"])
            reason={"sent":"PLATFORM_ACCEPTED","shadow_ready":"SHADOW_ONLY","local_only":"LOCAL_ONLY","unknown":"DELIVERY_UNKNOWN","failed":"DELIVERY_FAILED","cash_conflict_standby":"CASH_OR_POSITION","quota_blocked":"QUOTA","observed":"ANN_INCOMPLETE","market_blocked":"MARKET_UNCONFIRMED","outside_window":"WINDOW_CLOSED","voided":"VOIDED","price_broken":"VOIDED","stale_quote":"QUOTE_STALE"}.get(status)
            if not reason and x.get("stage2_status"):
                reason="VOIDED" if x["stage2_status"]=="voided" else "WAIT_STABILIZE" if not status else "UNVERIFIED"
            if reason:
                blocks.append(reason)
                event("dynamic",reason,x["code"],manual=round_source=="manual",at=completed)
        for reason in set(blocks) or {"ROUND"}:
            event("dynamic",reason,manual=round_source=="manual",elapsed=dur*1000,at=completed)
        record_scanner_round(
            evaluation=dict(reasons=sorted(set(blocks)),evaluated=evaluated,distinct=distinct,
                            stabilized=len(distinct["stabilized"]),passed=len(distinct["passed"]),
                            **_block_fields(blocks)),
            now_bj=now_dt,
            source=round_source,
            ok=round_ok,
            duration_ms=dur * 1000.0,
            expected_interval_sec=eff_poll,
            full_universe_count=int(SCANNER_STATE["full_universe_count"]),
            kline_complete_count=int(SCANNER_STATE["kline_complete_count"]),
            reachable_count=len(codes),
            valid_count=valid_cnt,
            suspended_count=susp_cnt,
            stale_count=stale_cnt,
            missing_count=miss_cnt,
            coverage_pct=coverage_pct,
            stage1_total=total_s1,
            stage2_checked=stage2_checked,
            stage2_backlog=backlog_cnt,
            rate_limited=rate_limited,
            source_errors=round_source_errors,
            dual_samples=samples,
            strict_ok_cnt=strict_ok_round,
            wide_ok_cnt=wide_ok_round,
            degrade_reason=SCANNER_STATE["degrade_reason"],
            session_phase="trading" if session["is_open"] else "closed",
            dispatched_count=len([d for d in dispatched_results if d.get("ok")]),
        )

        return {
            **get_scanner_status(trade_date=today_str),
            "dispatched": dispatched_results,
            "round_source": round_source,
        }
    finally:
        SCANNER_STATE["in_progress"]=False
        _ROUND_CONTEXT.deadline=float("inf")
        _ROUND_RUN_LOCK.release()


def _compute_auto_health(enabled: bool, thread_alive: bool, now_dt: dt.datetime) -> tuple[str, str, str]:
    """区分：开关已启用、后台线程存活、交易时段连续失败告警与休市待机（绝不让手动成功遮盖自动失败）"""
    session = get_market_session_info(now_bj=now_dt)
    is_open = bool(session.get("is_open"))
    phase = "trading" if is_open else "closed"
    if not enabled:
        return "paused", "盘中发现开关已关闭（实盘持仓风控与当日作废/额度照常运行）", "paused"
    if not is_open:
        return "idle_closed", f"{session.get('status', '非交易时段')}·自动扫描待机中", phase
    # Trading session active AND enabled:
    if not thread_alive:
        return "error", "⚠ 交易时段后台自动扫描线程未运行，请重启或重新开启盘中发现！", phase
    consec_fail = int(SCANNER_STATE.get("consecutive_auto_failures") or 0)
    last_auto_err = str(SCANNER_STATE.get("last_auto_error") or "")
    if consec_fail >= 2:
        return "error", f"⚠ 自动扫描连续异常 {consec_fail} 轮：{last_auto_err or '请排查网络/数据源'}", phase
    if consec_fail == 1:
        return "degraded", f"自动扫描最近 1 轮异常（等待下轮自动恢复）：{last_auto_err}", phase
    stamp=SCANNER_STATE.get("auto_success_time")
    if stamp and SCANNER_STATE.get("last_auto_success_at"):
        last=dt.datetime.fromisoformat(stamp)
        if last.date()!=now_dt.date() or (last.hour<12<=now_dt.hour):
            return "starting","本交易段尚无自动成功记录",phase
        if (now_dt-last).total_seconds()>max(90,2*int(SCANNER_STATE.get("effective_poll_sec") or 60)):
            return "error","WORKER_STALLED 自动扫描超期，请检查进度",phase
        return "healthy", f"自动扫描正常（最近自动成功 {SCANNER_STATE['last_auto_success_at']}）", phase
    return "starting", "交易时段自动扫描线程已存活，等待首轮自动完成...", phase


def get_scanner_status(trade_date: str | None = None, *, now_bj: dt.datetime | None = None) -> dict:
    now_dt = now_bj or now_beijing()
    t_date = trade_date or now_dt.date().isoformat()
    settings = get_settings()
    disc_cfg = settings.get("discovery", {})
    enabled = bool(disc_cfg.get("enabled", True))
    push_live = bool(disc_cfg.get("push_live_enabled", False))
    thread_alive = bool(_SCANNER_THREAD is not None and _SCANNER_THREAD.is_alive())
    health, health_msg, phase = _compute_auto_health(enabled, thread_alive, now_dt)
    is_shadow = not push_live
    quota = get_quota_usage(t_date, include_shadow=is_shadow)
    reserved_cash, reserved_items = get_active_reserved_cash(t_date, include_shadow=is_shadow)
    events = list_opportunity_events(trade_date=t_date, limit=50)
    ext_chs = _enabled_external_channels(settings)
    return {
        **SCANNER_STATE,
        "enabled": enabled,
        "push_live_enabled": push_live,
        "running": bool(SCANNER_STATE.get("running", False)) and thread_alive,
        "thread_alive": thread_alive,
        "trade_date": t_date,
        "auto_health": health,
        "auto_health_message": health_msg,
        "session_phase": phase,
        "external_channels_configured": ext_chs,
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


def start_scanner(*,poll_wait_override=None):
    with _WORKER_LOCK:
        return _start_scanner(poll_wait_override=poll_wait_override)

def _start_scanner(*,poll_wait_override=None):
    global _SCANNER_THREAD
    if _SCANNER_THREAD is not None and _SCANNER_THREAD.is_alive():
        return get_scanner_status()
    _SCANNER_STOP_EVENT.clear()
    SCANNER_STATE["generation"]=SCANNER_STATE.get("generation",0)+1
    SCANNER_STATE["running"] = True
    SCANNER_STATE["needs_reverify"] = True
    SCANNER_STATE["stop_timeout"] = False
    record_lifecycle_event("scanner_start", detail="scanner generation start")

    def _loop():
        last_mono = time.monotonic()
        while not _SCANNER_STOP_EVENT.is_set():
            SCANNER_STATE["heartbeat"]=now_beijing().isoformat(timespec="seconds")
            started=time.monotonic()
            gap = started - last_mono
            last_mono = started
            if gap > max(90, 3 * int(SCANNER_STATE.get("effective_poll_sec") or 60)):
                SCANNER_STATE["needs_reverify"] = True
                record_lifecycle_event("wake", detail="suspend or stall recovered")
            try:
                if bool(get_settings().get("discovery", {}).get("enabled", True)):
                    run_discovery_round(force=False, source="auto")
            except Exception as e:
                now_err = now_beijing()
                err_txt = f"自动扫描异常：{type(e).__name__}"
                SCANNER_STATE["consecutive_auto_failures"] = int(SCANNER_STATE.get("consecutive_auto_failures") or 0) + 1
                SCANNER_STATE["last_auto_error_at"] = now_err.strftime("%H:%M:%S")
                SCANNER_STATE["last_auto_error"] = err_txt
                SCANNER_STATE["auto_rounds_total"] = int(SCANNER_STATE.get("auto_rounds_total") or 0) + 1
                SCANNER_STATE["degrade_reason"] = err_txt
                SCANNER_STATE["last_summary"] = err_txt
                record_lifecycle_event("auto_error", now_bj=now_err, detail=err_txt)
                record_scanner_round(
                    now_bj=now_err,
                    source="auto",
                    ok=False,
                    duration_ms=0.0,
                    expected_interval_sec=int(SCANNER_STATE.get("effective_poll_sec") or 60),
                    degrade_reason=err_txt,
                    session_phase="trading" if get_market_session_info(now_bj=now_err).get("is_open") else "closed",
                )
            if poll_wait_override is not None:
                wait_sec = max(0.05, float(poll_wait_override))
            else:
                wait_sec = max(30, int(SCANNER_STATE.get("effective_poll_sec") or 60))
            delay=max(.05,wait_sec-(time.monotonic()-started))
            nxt_iso=(now_beijing()+dt.timedelta(seconds=delay)).isoformat(timespec="seconds")
            SCANNER_STATE["next_at"]=nxt_iso
            SCANNER_STATE["next_scan_at"]=nxt_iso
            _SCANNER_STOP_EVENT.wait(delay)
        SCANNER_STATE["running"] = False

    _SCANNER_THREAD = threading.Thread(target=_loop, daemon=True, name="intraday-discovery-scanner")
    _SCANNER_THREAD.start()
    return get_scanner_status()


def stop_scanner() -> dict:
    """关闭发现模块：取消待发任务，但完整保留当日作废记录、已用额度与独立实盘持仓风控"""
    global _SCANNER_THREAD
    _SCANNER_STOP_EVENT.set()
    t = _SCANNER_THREAD
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=2.0)
    alive = bool(t is not None and t.is_alive())
    SCANNER_STATE["stop_timeout"] = alive
    SCANNER_STATE["running"] = alive
    SCANNER_STATE["last_summary"] = (
        "停止超时，旧扫描线程仍在退出，禁止重叠启动"
        if alive
        else "全市场盘中发现已暂停（当日作废、额度及实盘持仓风控照常有效）"
    )
    record_lifecycle_event("scanner_pause" if not alive else "scanner_stop", detail=SCANNER_STATE["last_summary"])
    return get_scanner_status()


def auto_start_scanner_if_enabled(*, poll_wait_override: float | None = None) -> dict:
    if bool(get_settings().get("discovery", {}).get("enabled", True)):
        return start_scanner(poll_wait_override=poll_wait_override)
    return get_scanner_status()


def get_ab_observation_pool(
    ab_filter: str = "all",
    today_str: str = "",
    *,
    include_scanner_meta: bool = True,
) -> dict:
    """P1-07: Strictly read-only A/B dual-type dynamic observation pool & daily counts.

    Merges in-memory daily rotated scanner hits (`_V1_RESEARCH_AB_CACHE`) with persisted
    SQLite `v1_research_signal_states` rows for `today_str` without issuing any DB writes.
    """
    from . import v1_research_chain as _v1r

    t_day = str(today_str or now_beijing().date().isoformat())
    merged: dict[str, dict] = {}

    # 1) Pull persisted today states from SQLite (read-only)
    try:
        persisted = _v1r.list_persisted_states(t_day)
    except Exception:
        persisted = []

    for row in persisted:
        cc = str(row.get("code") or "")
        if not cc:
            continue
        cur_st = str(row.get("current_stage") or row.get("last_stage") or "approaching")
        ab_t = str(row.get("ab_type") or "insufficient_evidence")
        ab_meta = _v1r.AB_TYPE_META.get(ab_t) or _v1r.AB_TYPE_META["insufficient_evidence"]
        br_s = str(row.get("breakout_status") or "insufficient_evidence")
        ev_list = row.get("evidence") or []
        unmet_list = row.get("unmet") or []
        formal_ok = bool(row.get("formal_allowed"))
        item = {
            "code": cc,
            "name": str(row.get("name") or cc),
            "source": str(row.get("source") or "dynamic"),
            "ab_type": ab_t,
            "ab_label": ab_meta["label"],
            "ab_short": ab_meta["short"],
            "stage": cur_st,
            "stage_label": (_v1r.STAGE_MAP.get(cur_st) or {}).get("label", cur_st),
            "highest_stage": str(row.get("highest_stage") or cur_st),
            "notified_stage": str(row.get("notified_stage") or ""),
            "event_id": str(row.get("event_id") or ""),
            "price": row.get("last_price"),
            "prior_l5": None,
            "prior_l5_date": "",
            "d5_pct": None,
            "l5_broken": cur_st == "voided",
            "support_price": None,
            "resistance_price": None,
            "trend_evidence": "；".join(ev_list[:2]) if ev_list else ab_meta["desc"],
            "stabilization_evidence": f"突破:{_v1r.BREAKOUT_RETEST_META.get(br_s, br_s)}",
            "stabilized": cur_st in ("stabilizing", "condition_met_obs", "breakout_retest"),
            "breakout_retest_status": br_s,
            "breakout_retest_label": _v1r.BREAKOUT_RETEST_META.get(br_s, br_s),
            "fundamentals_status": "filter_disabled",
            "fundamentals_label": _v1r.FUNDAMENTALS_STATUS_META["filter_disabled"],
            "fundamentals_date": "",
            "announcements_status": "待单独公告终审（动态巡检不替代公告排雷）",
            "formal_allowed": formal_ok,
            "formal_gate_summary": "正式放行通过" if formal_ok else ("；".join(unmet_list[:2]) or "仅观察，未通过正式终审"),
            "red_countertrend": any("红灯" in str(u) for u in unmet_list),
            "waiting_minute_data": any("分钟" in str(u) for u in unmet_list),
            "updated_at": str(row.get("updated_at") or ""),
        }
        prev = merged.get(cc)
        if prev is None or str(item["updated_at"]) >= str(prev.get("updated_at") or ""):
            merged[cc] = item

    # 2) Overlay richer live scanner cache from today
    if _V1_RESEARCH_SEEN_DATE == t_day:
        for cc, c_item in list(_V1_RESEARCH_AB_CACHE.items()):
            prev = merged.get(cc)
            if prev is None:
                merged[cc] = dict(c_item)
            else:
                # Merge richer live fields while preserving persisted highest_stage / notified_stage / event_id
                comb = dict(prev)
                comb.update(c_item)
                comb["highest_stage"] = prev.get("highest_stage") or comb.get("stage")
                comb["notified_stage"] = prev.get("notified_stage") or ""
                comb["event_id"] = prev.get("event_id") or ""
                merged[cc] = comb

    all_items = list(merged.values())
    all_items.sort(
        key=lambda x: (
            0 if x.get("ab_type") == "type_a_uptrend_pullback" else (
                1 if x.get("ab_type") == "type_b_post_correction_repair" else (
                    2 if x.get("ab_type") == "mixed_pattern" else 3
                )
            ),
            0 if x.get("stabilized") else 1,
            str(x.get("updated_at") or ""),
        )
    )

    counts = {
        "total": len(all_items),
        "type_a_count": sum(1 for x in all_items if x.get("ab_type") == "type_a_uptrend_pullback"),
        "type_b_count": sum(1 for x in all_items if x.get("ab_type") == "type_b_post_correction_repair"),
        "mixed_count": sum(1 for x in all_items if x.get("ab_type") == "mixed_pattern"),
        "waiting_stabilize_count": sum(
            1 for x in all_items
            if (not x.get("stabilized")) and x.get("stage") != "voided" and x.get("ab_type") != "trend_broken"
        ),
        "stabilized_today_count": sum(1 for x in all_items if x.get("stabilized")),
        "trend_broken_count": sum(1 for x in all_items if x.get("ab_type") == "trend_broken"),
        "voided_today_count": sum(1 for x in all_items if x.get("stage") == "voided"),
        "insufficient_count": sum(1 for x in all_items if x.get("ab_type") == "insufficient_evidence"),
    }

    flt = str(ab_filter or "all").strip().lower()
    if flt in ("all", ""):
        filtered = all_items
    elif flt in ("type_a", "type_a_uptrend_pullback"):
        filtered = [x for x in all_items if x.get("ab_type") == "type_a_uptrend_pullback"]
    elif flt in ("type_b", "type_b_post_correction_repair"):
        filtered = [x for x in all_items if x.get("ab_type") == "type_b_post_correction_repair"]
    elif flt in ("mixed", "mixed_pattern"):
        filtered = [x for x in all_items if x.get("ab_type") == "mixed_pattern"]
    elif flt == "waiting_stabilize":
        filtered = [
            x for x in all_items
            if (not x.get("stabilized")) and x.get("stage") != "voided" and x.get("ab_type") != "trend_broken"
        ]
    elif flt == "stabilized":
        filtered = [x for x in all_items if x.get("stabilized")]
    elif flt in ("trend_broken", "voided"):
        filtered = [x for x in all_items if x.get("ab_type") == "trend_broken" or x.get("stage") == "voided"]
    elif flt in ("insufficient", "insufficient_evidence"):
        filtered = [x for x in all_items if x.get("ab_type") == "insufficient_evidence"]
    else:
        filtered = all_items

    out = {
        "ok": True,
        "trade_date": t_day,
        "filter": flt or "all",
        "counts": counts,
        "items": filtered[:120],
        "isolation_note": "A/B双类型动态观察池完全独立于官方V1/V2.1正式策略与风控门禁；红/黄/绿灯均支持研究观察，绝不绕过正式限制或自动下单。",
    }
    if include_scanner_meta:
        v1p = SCANNER_STATE.get("v1_research_pool") or {}
        out["scanner"] = {
            "status": v1p.get("status", "not_started"),
            "enabled": bool(v1p.get("enabled", True)),
            "external_push_enabled": bool(v1p.get("external_push_enabled", False)),
            "pool_total": int(v1p.get("pool_total") or 0),
            "cumulative_scanned_today": int(v1p.get("cumulative_scanned_today") or 0),
            "cumulative_coverage_pct": float(v1p.get("cumulative_coverage_pct") or 0.0),
            "last_success_at": str(v1p.get("last_success_at") or ""),
            "waiting_minute_count": int(v1p.get("waiting_minute_count") or 0),
        }
    return out
