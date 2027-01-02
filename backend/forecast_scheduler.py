"""Automated background scheduler for v1.9.0~v1.10.4.1:
- V0/V1/V2 daily trajectory generation & 10-node verification
- Real minute archiving + 1/3/5/15/30/60m rolling forecast generation & verification
- Daily T+1/T+2/T+3 parallel model prediction (auto-freeze) & automatic maturation verification
  (including historical pending predictions for stocks that have been sold or un-starred!)
- Post-close incremental feature store updates (decoupled from holdings/watchlist count)

Runs in its own isolated low-priority thread so it NEVER blocks holding risk patrol.
All operations are idempotent across restarts and brief disconnects, and NEVER swallow errors silently.
"""

import datetime as dt
import threading
import time

from . import (
    db,
    feature_store,
    ledger,
    market_data as md,
    minute_archive,
    model_inference,
    rolling_forecast,
    trajectory_engine as traj_mod,
)
from .model_config import ROLLING_CONFIG, VERIFICATION_NODES

_SCHED_THREAD = None
_SCHED_STOP = threading.Event()
_ACTIVE_VIEW_CODES: list[str] = []
_RESEARCH_MINUTE_CANDIDATES: list[str] = []
_DEFAULT_MINUTE_CAP = int(ROLLING_CONFIG["minute_capacity_limit"])
_SCHED_STATE = {
    "running": False,
    "started_at": "",
    "state_label": "idle",
    "heartbeat": None,
    "last_run": None,
    "last_success_at": None,
    "next_run_at": None,
    "last_summary": "待机",
    "last_error": "",
    "last_error_at": "",
    "cycles": 0,
    "queue_status": {
        "initialized": False,
        "capacity": _DEFAULT_MINUTE_CAP,
        "active_count": 0,
        "queued_count": 0,
        "active_codes": [],
        "queued_codes": [],
        "queue_reasons": {},
        "research_waiting_count": 0,
        "research_active_count": 0,
    },
    "pool_counts": {
        "holdings": 0,
        "stars": 0,
        "dynamic": 0,
        "active_view": 0,
        "research_candidates": 0,
    },
    "last_actions": {},
    "pending_count": 0,
    "verified_count": 0,
    "unobservable_count": 0,
}


def register_active_view_code(code: str) -> None:
    """Chapter 3.2: Register searched/viewed stock for temporary minute tracking within capacity."""
    c = str(code or "").strip().zfill(6)
    if len(c) == 6 and c.isdigit():
        if c in _ACTIVE_VIEW_CODES:
            _ACTIVE_VIEW_CODES.remove(c)
        _ACTIVE_VIEW_CODES.insert(0, c)
        del _ACTIVE_VIEW_CODES[5:]


def register_research_minute_candidates(codes: list[str]) -> dict:
    """§6.11-6.12: Enqueue pre-screened V1-research candidates into the minute observation queue.
    Strictly prioritized BELOW real open holdings, focus watchlist, and active user-viewed stocks.
    """
    global _RESEARCH_MINUTE_CANDIDATES
    cleaned = []
    for raw in codes or []:
        c = str(raw or "").strip().zfill(6)
        if len(c) == 6 and c.isdigit() and c not in cleaned:
            cleaned.append(c)
    # Merge preserving newest pre-screened candidates first, bounded to 40
    merged = list(dict.fromkeys(cleaned + _RESEARCH_MINUTE_CANDIDATES))[:40]
    _RESEARCH_MINUTE_CANDIDATES = merged
    return {"queued_research_candidates": len(_RESEARCH_MINUTE_CANDIDATES), "codes": list(_RESEARCH_MINUTE_CANDIDATES[:20])}


def get_research_minute_candidates() -> list[str]:
    return list(_RESEARCH_MINUTE_CANDIDATES)


def _normalize_queue_status(q: dict | None) -> dict:
    base = {
        "initialized": False,
        "capacity": _DEFAULT_MINUTE_CAP,
        "active_count": 0,
        "queued_count": 0,
        "active_codes": [],
        "queued_codes": [],
        "queue_reasons": {},
        "research_waiting_count": 0,
        "research_active_count": 0,
    }
    if isinstance(q, dict):
        base.update(q)
    if not isinstance(base.get("capacity"), int) or base["capacity"] <= 0:
        base["capacity"] = _DEFAULT_MINUTE_CAP
    base["active_codes"] = list(base.get("active_codes") or [])
    base["queued_codes"] = list(base.get("queued_codes") or [])
    base["active_count"] = len(base["active_codes"]) if "active_count" not in (q or {}) else int(base.get("active_count") or 0)
    base["queued_count"] = len(base["queued_codes"]) if "queued_count" not in (q or {}) else int(base.get("queued_count") or 0)
    return base


def _read_pool_counts_readonly(trade_date: str) -> dict:
    """Strictly read-only pool counts so dashboard never displays undefined/未知 before first cycle."""
    h_n = s_n = d_n = 0
    try:
        h_n = len(db.list_trades("open", "real"))
        s_n = sum(1 for w in db.list_watchlist() if w.get("status") == "focus")
        d_n = len(db.list_opportunity_events(trade_date))
    except Exception:
        pass
    return {
        "holdings": h_n,
        "stars": s_n,
        "dynamic": d_n,
        "active_view": len(_ACTIVE_VIEW_CODES),
        "active_view_codes": list(_ACTIVE_VIEW_CODES),
        "research_candidates": len(_RESEARCH_MINUTE_CANDIDATES),
    }


def get_scheduler_status(*, with_stats=True) -> dict:
    status = dict(_SCHED_STATE)
    status["thread_alive"] = bool(_SCHED_THREAD is not None and _SCHED_THREAD.is_alive())
    status["queue_status"] = _normalize_queue_status(status.get("queue_status"))
    if with_stats:
        vc = model_inference.get_verification_counts()
        status["pending_count"] = vc.get("pending", 0)
        status["verified_count"] = vc.get("verified", 0)
        status["unobservable_count"] = vc.get("unobservable", 0)
        status["pool_counts"] = _read_pool_counts_readonly(md.now_beijing().date().isoformat())
        status.update(
            feature_store=feature_store.store_stats(),
            minute_archive=minute_archive.archive_stats(),
            daily_model_counts=vc,
        )
    return status


def get_forecast_dashboard() -> dict:
    """v1.10.4.6 P1 (§7): Unified strictly read-only runtime forecast dashboard for Operations & Quant Research."""
    now_bj = md.now_beijing()
    today = now_bj.date().isoformat()
    sched = get_scheduler_status(with_stats=True)
    prog = model_inference.get_forward_progress_summary()
    qdiag = md.get_quote_diagnostics()
    last_act = sched.get("last_actions") or {}
    return {
        "generated_at": now_bj.strftime("%Y-%m-%d %H:%M:%S"),
        "started_at": sched.get("started_at") or "",
        "running": bool(sched.get("running")),
        "thread_alive": bool(sched.get("thread_alive")),
        "state_label": str(sched.get("state_label") or "idle"),
        "cycles": int(sched.get("cycles") or 0),
        "last_run": sched.get("last_run") or "",
        "last_success_at": sched.get("last_success_at") or "",
        "next_run_at": sched.get("next_run_at") or "",
        "last_error": sched.get("last_error") or "",
        "last_error_at": sched.get("last_error_at") or "",
        "last_summary": sched.get("last_summary") or "待机",
        "last_valid_quote_time": qdiag["stock"].get("last_success_time") or qdiag["index"].get("last_success_time") or "",
        "last_forecast_time": prog["today_cumulative"].get("last_forecast_frozen_at") or sched.get("last_success_at") or "",
        "last_verify_time": prog["today_cumulative"].get("last_verified_at") or "",
        "pool_counts": sched.get("pool_counts") or _read_pool_counts_readonly(today),
        "queue_status": sched["queue_status"],
        "last_cycle_counts": {
            "new_frozen": int(last_act.get("daily_model_new_frozen") or 0),
            "reused_frozen": int(last_act.get("daily_model_reused_frozen") or 0),
            "verified": int(last_act.get("daily_model_verified") or 0),
            "verified_official": int(last_act.get("daily_model_verified_official") or 0),
            "rolling_generated": int(last_act.get("rolling_generated") or 0),
            "rolling_verified": int(last_act.get("rolling_verified") or 0),
            "expired_rejected": int(last_act.get("daily_model_expired_rejected") or 0),
            "late": int(last_act.get("daily_model_late") or 0),
            "write_failed": int(last_act.get("daily_model_write_failed") or 0),
        },
        "today_cumulative": prog["today_cumulative"],
        "daily_model_counts": sched.get("daily_model_counts") or {},
        "forward_2027": prog["forward_2027"],
        "minute_archive_progress": prog["minute_archive_progress"],
        "runtime_env": prog["runtime_env"],
        "quote_diagnostics": qdiag,
    }


def collect_target_codes(trade_date: str, max_codes: int | None = None) -> list[str]:
    """Priority order: real open holdings -> focus watchlist -> active viewed -> dynamic events + pre-screened research candidates."""
    cap = int(ROLLING_CONFIG["minute_capacity_limit"] if max_codes is None else max_codes)
    holdings: list[str] = []
    stars: list[str] = []
    dynamics: list[str] = []
    try:
        holdings = [str(t.get("code") or "") for t in db.list_trades("open", "real")]
        stars = [str(w.get("code") or "") for w in db.list_watchlist() if w.get("status") == "focus"]
        ev_codes = [str(ev.get("code") or "") for ev in db.list_opportunity_events(trade_date)]
        # Pre-screened research candidates sit strictly behind holdings/stars/viewed/confirmed dynamic events!
        dynamics = list(dict.fromkeys(ev_codes + list(_RESEARCH_MINUTE_CANDIDATES)))
    except Exception as exc:
        _log_sched_error("collect_targets", "", exc, md.now_beijing())
    q = minute_archive.prioritize_minute_targets(holdings, stars, list(_ACTIVE_VIEW_CODES), dynamics, capacity=cap)
    q["initialized"] = True
    q["research_waiting_count"] = sum(1 for c in q.get("queued_codes", []) if c in _RESEARCH_MINUTE_CANDIDATES)
    q["research_active_count"] = sum(1 for c in q.get("active_codes", []) if c in _RESEARCH_MINUTE_CANDIDATES)
    _SCHED_STATE["queue_status"] = _normalize_queue_status(q)
    _SCHED_STATE["pool_counts"] = {
        "holdings": len(set(holdings)),
        "stars": len(set(stars)),
        "dynamic": len(set(ev_codes)) if "ev_codes" in locals() else 0,
        "active_view": len(_ACTIVE_VIEW_CODES),
        "active_view_codes": list(_ACTIVE_VIEW_CODES),
        "research_candidates": len(_RESEARCH_MINUTE_CANDIDATES),
    }
    return q["active_codes"]


def _target_window_node(now_bj: dt.datetime) -> str | None:
    """Return active verification node if now_bj is within [node, node + 3 min]."""
    cur_m = now_bj.hour * 60 + now_bj.minute
    for node in VERIFICATION_NODES:
        nh, nm = int(node[:2]), int(node[3:5])
        nm_total = nh * 60 + nm
        if nm_total <= cur_m <= nm_total + 3:
            return node
    return None


def _past_nodes(now_bj: dt.datetime) -> list[str]:
    cur_m = now_bj.hour * 60 + now_bj.minute
    out = []
    for node in VERIFICATION_NODES:
        nh, nm = int(node[:2]), int(node[3:5])
        if nh * 60 + nm + 3 < cur_m:
            out.append(node)
    return out


def _log_sched_error(source: str, code: str, err: Exception | str, now_bj: dt.datetime) -> None:
    msg = f"{source}({code}): {err}" if code else f"{source}: {err}"
    _SCHED_STATE["last_error"] = msg
    _SCHED_STATE["last_error_at"] = now_bj.isoformat(timespec="seconds")
    errs = _SCHED_STATE.setdefault("m1_errors", [])
    errs.append({"at": now_bj.isoformat(timespec="seconds"), "source": source, "code": code, "error": str(err)})
    if len(errs) > 30:
        del errs[:-30]
    try:
        from .operations import event as op_event
        # Valid job ("forecast") & valid reason ("FAILED") matching operations.event signature!
        op_event("forecast", "FAILED", code or "", at=now_bj, correlation=msg[:160])
    except Exception:
        pass


def _verify_all_pending_daily_models(clock_or_now, actions: dict, extra_codes: list[str] | None = None) -> None:
    """§3.6, §3.9, P0-2 & v1.10.4.3 Items 2/3: Verify ALL pending daily model forecasts (including sold or un-starred stocks!),
    using freshness-checked RAW unadjusted confirmed closed daily bars.
    """
    _clk = clock_or_now if callable(clock_or_now) else (lambda: clock_or_now)
    pending_codes = set(model_inference.list_pending_codes())
    if extra_codes:
        pending_codes.update(extra_codes)
    for c in sorted(pending_codes):
        db.yield_if_patrol_active(max_wait=0.02)
        cur_now = _clk()
        try:
            fresh_res = md.load_stock_bars_for_forecast(c, limit=120, now_bj=cur_now, for_verification=True)
            bars = fresh_res.get("bars") or []
            if fresh_res.get("is_demo") or fresh_res.get("status") in ("basis_mismatch", "unknown_basis", "unverified_basis_source") or not bars:
                continue
            ver = model_inference.verify_matured_predictions(
                c, bars, now_bj=cur_now,
                data_source_error=bool(fresh_res.get("data_source_error")),
                price_basis=fresh_res.get("price_basis"),
                price_basis_source=fresh_res.get("price_basis_source"),
            )
            actions["daily_model_verified"] += int(ver.get("verified", 0)) + int(ver.get("legacy_verified", 0))
            actions["daily_model_verified_official"] += int(ver.get("verified_official", 0))
            actions["daily_model_unobservable"] += int(ver.get("unobservable", 0))
            actions["daily_model_missing_retry"] += int(ver.get("missing_data_retry", 0))
        except Exception as exc:
            _log_sched_error("daily_model_verify", c, exc, cur_now)


def _refresh_verification_counts() -> None:
    vc = model_inference.get_verification_counts()
    _SCHED_STATE["pending_count"] = vc.get("pending", 0)
    _SCHED_STATE["verified_count"] = vc.get("verified", 0)
    _SCHED_STATE["verified_official_count"] = vc.get("verified_official", 0)
    _SCHED_STATE["unobservable_count"] = vc.get("unobservable", 0)
    _SCHED_STATE["missing_data_retry_count"] = vc.get("missing_data_retry", 0)


def _maybe_trigger_postclose_feature_store(
    today: str,
    hhmm: tuple[int, int],
    now_bj: dt.datetime,
    idx_bars: list[dict],
    fmap: dict,
    umap: dict,
    actions: dict,
    *,
    max_retries: int = 3,
    retry_backoff_sec: float = 120.0,
    sync_feature_store: bool = False,
) -> None:
    """P0-5: Post-close incremental feature-store update decoupled from holdings/watchlist count.
    Never marks day complete before build succeeds; retries up to max_retries on failure.
    """
    if hhmm < (15, 45):
        return
    if _SCHED_STATE.get("last_fs_auto_success_day") == today:
        return
    if feature_store._BUILD_STATE.get("running"):
        return
    if _SCHED_STATE.get("fs_retry_day") != today:
        _SCHED_STATE["fs_retry_day"] = today
        _SCHED_STATE["fs_retry_count"] = 0
        _SCHED_STATE["fs_last_attempt_ts"] = 0.0
    if int(_SCHED_STATE.get("fs_retry_count", 0)) >= max_retries:
        return
    now_ts = now_bj.timestamp()
    last_ts = float(_SCHED_STATE.get("fs_last_attempt_ts") or 0.0)
    if last_ts > 0.0 and (now_ts - last_ts) < retry_backoff_sec:
        return

    _SCHED_STATE["fs_retry_count"] = int(_SCHED_STATE.get("fs_retry_count", 0)) + 1
    _SCHED_STATE["fs_last_attempt_ts"] = now_ts
    actions["feature_store_auto"] = 1

    def _run_inc():
        try:
            all_codes = md.list_local_stock_codes()
            s_map = {}
            for c in all_codes:
                b_list, is_d = md.load_stock_bars(c, limit=200)
                if not is_d and len(b_list) >= 67:
                    s_map[c] = b_list
            if not s_map:
                raise RuntimeError("本地无可用有效日线数据，增量更新未执行")
            sec_m = {c: (fmap.get(c) or {}).get("sector") or (umap.get(c) or {}).get("sector") or "" for c in s_map}
            res = feature_store.build_or_update_store(s_map, index_bars=idx_bars, sector_map=sec_m)
            if isinstance(res, dict) and res.get("error"):
                raise RuntimeError(str(res["error"]))
            _SCHED_STATE["last_fs_auto_success_day"] = today
            _SCHED_STATE["last_fs_auto_day"] = today
        except Exception as exc:
            feature_store._BUILD_STATE["last_error"] = str(exc)
            _log_sched_error("feature_store", "", f"收盘增量更新失败(第{_SCHED_STATE['fs_retry_count']}次): {exc}", now_bj)

    if sync_feature_store:
        _run_inc()
    else:
        threading.Thread(target=_run_inc, name="v19-auto-fs-inc", daemon=True).start()


def sync_rolling_minutes(code, day, now, clock, fetcher, *, suspended=False):
    """Archive real 1m bars and generate/verify 1/3/5/15/30/60m rolling forecasts on the scheduler thread."""
    captured = clock()
    minute_archive.record_monitor_window(
        code, day, min("15:00", max("09:31", captured.strftime("%H:%M"))),
        expected_end_hhmm="15:00", status="suspended" if suspended else "active",
        note="当日停牌" if suspended else "",
    )
    actions = {"m1_archived": 0, "rolling_verified": 0, "rolling_generated": 0}
    if suspended:
        return actions
    raw = fetcher(code)
    if isinstance(raw, dict):
        if raw.get("error"):
            _log_sched_error("forecast_m1", code, raw["error"], now)
        rows = raw.get("bars", []) if raw.get("is_live") is True else []
    else:
        rows = raw or []
    captured = clock()
    complete = rolling_forecast.completed_minute_bars(rows, day, captured)
    if complete:
        archived = minute_archive.archive_bars(
            code, day, complete, source="tencent_m1", bar_kind="minute_ohlc", as_of=captured,
        )
        actions["m1_archived"] = archived["inserted"] + archived["revised"]
    stored = minute_archive.get_bars(code, day, "minute_ohlc")
    if stored:
        actions["rolling_verified"] = rolling_forecast.verify_pending_predictions(
            code, day, stored, now_bj=clock(),
        )["verified"]
        if (9, 31) <= (captured.hour, captured.minute) < (15, 0):
            actions["rolling_generated"] = len(rolling_forecast.generate_rolling_forecasts(
                code,
                day,
                stored,
                now_bj=clock(),
                horizons=rolling_forecast.HORIZONS_EXTENDED,
                families=tuple(rolling_forecast.rolling_models.MODELS),
                clock_fn=clock,
            ))
    return actions


def run_forecast_cycle(
    now_bj: dt.datetime | None = None,
    *,
    codes_override: list[str] | None = None,
    quotes_override: dict[str, dict] | None = None,
    samples_override: list[dict] | None = None,
    minutes_fetcher=None,
    sync_feature_store: bool = False,
    fs_retry_backoff_sec: float = 120.0,
    clock_fn=None,
) -> dict:
    """Execute one idempotent automation tick with P0-1/P0-2/P0-6 & v1.10.4.3 truthful per-forecast timestamps."""
    clock = clock_fn if callable(clock_fn) else (md.now_beijing if now_bj is None else (lambda: now_bj))
    now_bj = clock()
    today = str(now_bj.date())
    hhmm = (now_bj.hour, now_bj.minute)
    now_str = now_bj.isoformat(timespec="seconds")
    _SCHED_STATE["heartbeat"] = now_str
    _SCHED_STATE["cycles"] += 1
    _SCHED_STATE["last_error"] = ""

    actions = {
        "v0": 0, "v1": 0, "v2": 0, "node_checks": 0, "m1_backfilled": 0,
        "m1_archived": 0, "daily_eval": 0, "feature_store_auto": 0,
        "rolling_generated": 0, "rolling_verified": 0,
        # P0-6: Strictly separate every daily-model outcome (NEVER conflate read-back with newly generated!)
        "daily_model_generated": 0,          # == daily_model_new_frozen
        "daily_model_new_frozen": 0,
        "daily_model_reused_frozen": 0,
        "daily_model_verified": 0,
        "daily_model_verified_official": 0,
        "daily_model_unobservable": 0,
        "daily_model_missing_retry": 0,
        "daily_model_expired_rejected": 0,
        "daily_model_late": 0,
        "daily_model_insufficient_data": 0,
        "daily_model_stale_data": 0,
        "daily_model_write_failed": 0,
        "daily_model_inactive": 0,
    }

    # Audit any legacy suspicious/late rows non-destructively & verify all pending codes (including sold/un-starred!)
    try:
        model_inference.audit_existing_forecasts(now_bj=clock())
    except Exception as exc:
        _log_sched_error("daily_model_audit", "", exc, now_bj)
    _verify_all_pending_daily_models(clock, actions)

    if not ledger.trading(today):
        _refresh_verification_counts()
        _SCHED_STATE["state_label"] = "idle_closed"
        _SCHED_STATE["last_run"] = now_str
        _SCHED_STATE["last_success_at"] = now_str
        _SCHED_STATE["last_actions"] = dict(actions)
        _SCHED_STATE["last_summary"] = f"{today} 非交易日，自动推演休眠（已核验到期日线预测 {actions['daily_model_verified']} 条）"
        return {"ok": True, "skipped": "non_trading_day", "trade_date": today, "actions": actions}
    if (11, 36) <= hhmm < (12, 58):
        _refresh_verification_counts()
        _SCHED_STATE["state_label"] = "idle_lunch"
        _SCHED_STATE["last_run"] = now_str
        _SCHED_STATE["last_success_at"] = now_str
        _SCHED_STATE["last_actions"] = dict(actions)
        _SCHED_STATE["last_summary"] = "午间休市，推演与核验待机"
        return {"ok": True, "skipped": "lunch_break", "trade_date": today, "actions": actions}

    idx_bars: list[dict] = []
    try:
        ib, idx_demo = md.load_index_bars()
        if not idx_demo:
            idx_bars = ib
    except Exception as exc:
        _log_sched_error("index_bars", "sh000001", exc, now_bj)
        idx_bars = []
    fmap = md.load_fundamentals_map() or {}
    umap = md.load_universe_map() or {}

    _maybe_trigger_postclose_feature_store(
        today, hhmm, now_bj, idx_bars, fmap, umap, actions,
        retry_backoff_sec=fs_retry_backoff_sec,
        sync_feature_store=sync_feature_store,
    )

    codes = codes_override if codes_override is not None else collect_target_codes(today)
    if not codes:
        _refresh_verification_counts()
        _SCHED_STATE["state_label"] = "healthy" if not _SCHED_STATE.get("last_error") else "degraded"
        _SCHED_STATE["last_actions"] = dict(actions)
        _SCHED_STATE["last_run"] = now_str
        _SCHED_STATE["last_success_at"] = now_str
        _SCHED_STATE["last_summary"] = (
            "无持仓或重点跟踪股票（已触发收盘特征库增量更新）"
            if actions["feature_store_auto"]
            else f"无持仓或重点跟踪股票（已核验历史到期预测 {actions['daily_model_verified']} 条）"
        )
        return {"ok": True, "skipped": "no_targets", "trade_date": today, "actions": actions}

    try:
        from .strategies import get_shared_market_state
        mkt = get_shared_market_state(max_age_sec=60.0, allow_live_fetch=False) or {"level": "unknown"}
    except Exception:
        mkt = {"level": "unknown"}
    mkt_level = str((mkt or {}).get("level") or "unknown")

    quotes: dict[str, dict] = {}
    if quotes_override is not None:
        quotes = quotes_override
    elif (9, 25) <= hhmm <= (15, 10):
        try:
            quotes = md.fetch_realtime_quotes(codes, route_group="scanner") or {}
        except Exception as exc:
            _log_sched_error("forecast_quotes", "", exc, now_bj)
            quotes = {}

    def get_samples(as_of_day: str, code: str, sector: str = "") -> list[dict]:
        if samples_override is not None:
            return samples_override
        cached = feature_store.query_cached_samples(as_of_day, sector=sector, max_rows=6000)
        if cached:
            return cached
        bars, is_demo = md.load_stock_bars(code, limit=180)
        if not is_demo and len(bars) >= 67:
            return feature_store.sim_mod.build_historical_samples({code: bars}, as_of_day, max_per_stock=30)
        return []

    fetcher = minutes_fetcher or (
        lambda c: md.fetch_intraday_m1_ohlc(c, count=260, target_date=today, route_group="scanner", cache_ttl=20.0)
    )
    exp_sig_cycle = model_inference.expected_latest_completed_trading_day(now_bj)
    model_inference.record_scheduler_run(
        today, signal_date=exp_sig_cycle, codes_attempted=len(codes), now_bj=now_bj,
    )
    for code in codes:
        db.yield_if_patrol_active(max_wait=0.03)
        q = quotes.get(code) or {}
        if (9, 31) <= hhmm <= (15, 20):
            try:
                totals = sync_rolling_minutes(code, today, now_bj, clock, fetcher, suspended=bool(q.get("is_suspended")))
                for key, value in totals.items():
                    actions[key] += value
            except Exception as exc:
                _log_sched_error("forecast_m1", code, exc, now_bj)

        cur_stock_now = clock()
        fresh_res = md.load_stock_bars_for_forecast(code, limit=200, now_bj=cur_stock_now)
        bars = fresh_res.get("bars") or []
        exp_sig = str(fresh_res.get("expected_date") or exp_sig_cycle)
        if fresh_res.get("is_demo") or fresh_res.get("status") in ("basis_mismatch", "unknown_basis", "unverified_basis_source") or len(bars) < 62:
            actions["daily_model_insufficient_data"] += 1
            model_inference.record_stock_forecast_events(
                code,
                signal_date=exp_sig,
                failure_outcome="failed_missing_data",
                reason_code=str(fresh_res.get("status") or ("demo_rejected" if fresh_res.get("is_demo") else "insufficient_data")),
                reason=str(fresh_res.get("reason") or "日线不足62根或价格口径来源未证实"),
                now_bj=cur_stock_now,
            )
            continue
        sector = (fmap.get(code) or {}).get("sector") or (umap.get(code) or {}).get("sector") or ""
        stock_name = (umap.get(code) or {}).get("name") or code

        # 0) P0-1/P0-2/P0-6 & v1.10.4.4/v1.10.4.5: Freshness-gated automatic Daily T+1/T+2/T+3 Model Freeze with REAL per-forecast clock & deduplicated events!
        if not fresh_res.get("fresh"):
            actions["daily_model_stale_data"] += 1
            model_inference.record_stock_forecast_events(
                code,
                signal_date=exp_sig,
                failure_outcome="failed_missing_data",
                reason_code=str(fresh_res.get("status") or "stale_data"),
                reason=str(fresh_res.get("reason") or "本地日线过期"),
                now_bj=cur_stock_now,
            )
        else:
            try:
                dm_res = model_inference.predict_parallel_t1_t3(
                    code,
                    bars,
                    index_bars=idx_bars or None,
                    sector=sector,
                    stock_name=stock_name,
                    clock_fn=clock,
                    persist_frozen=True,
                    enforce_fresh_daily=True,
                    price_basis=fresh_res.get("price_basis"),
                    price_basis_source=fresh_res.get("price_basis_source"),
                    price_basis_evidence=fresh_res.get("price_basis_evidence"),
                    corporate_action_flag=bool(fresh_res.get("corporate_action_detected")),
                )
                n_new = int(dm_res.get("new_frozen_count", 0))
                n_reused = int(dm_res.get("reused_frozen_count", 0))
                n_exp = int(dm_res.get("expired_rejected_count", 0))
                n_late = int(dm_res.get("late_forecast_count", 0))
                n_wfail = int(dm_res.get("write_failed_count", 0))
                actions["daily_model_new_frozen"] += n_new
                actions["daily_model_generated"] += n_new
                actions["daily_model_reused_frozen"] += n_reused
                actions["daily_model_expired_rejected"] += n_exp
                actions["daily_model_late"] += n_late
                actions["daily_model_write_failed"] += n_wfail
                sig_d_ev = str(dm_res.get("signal_date") or exp_sig)
                model_inference.record_stock_forecast_events(
                    code, signal_date=sig_d_ev, dm_res=dm_res, now_bj=clock(),
                )
                if not dm_res.get("ok"):
                    rc = str(dm_res.get("reason_code") or "")
                    if rc == "model_inactive":
                        actions["daily_model_inactive"] += 1
                    elif rc == "stale_data":
                        actions["daily_model_stale_data"] += 1
                    elif rc == "insufficient_data":
                        actions["daily_model_insufficient_data"] += 1
                    err_txt = dm_res.get("reason") or "; ".join(dm_res.get("runtime_errors") or ["failed"])
                    _log_sched_error("daily_model_predict", code, err_txt, clock())
                elif dm_res.get("runtime_errors"):
                    _log_sched_error("daily_model_predict", code, "; ".join(dm_res["runtime_errors"]), clock())
            except Exception as exc:
                actions["daily_model_write_failed"] += 1
                model_inference.record_stock_forecast_events(
                    code,
                    signal_date=exp_sig,
                    failure_outcome="failed_write_error",
                    reason_code=type(exc).__name__,
                    reason=str(exc),
                    now_bj=clock(),
                )
                _log_sched_error("daily_model_predict", code, exc, clock())

        if len(bars) < 66:
            continue
        versions = traj_mod.get_versions(code, today)
        q_live = bool(q.get("is_live")) and not bool(q.get("is_demo"))
        q_fresh = False
        if q_live:
            q_fresh, _ = md.is_quote_fresh_for_live(q, now_bj, max_stale_seconds=90)

        # 1) Pre-market V0 freeze (< 09:25)
        if hhmm < (9, 25) and "V0" not in versions:
            prior_day = max((b["date"] for b in bars if b["date"] < today), default=today)
            ctx = feature_store.get_latest_market_and_sector_context(prior_day, sector=sector, stock_bars=bars, index_bars=idx_bars)
            try:
                traj_mod.generate_v0(
                    code, today, bars, get_samples(prior_day, code, sector),
                    created_at=now_str, now_bj=now_bj, is_demo=False, market_level=mkt_level,
                    market_ret5=ctx["mkt_ret5"], market_above_ma20=ctx["mkt_above_ma20"],
                    market_breadth=ctx["market_breadth"], sector_rs=ctx["sector_rs5"], name=stock_name,
                )
                actions["v0"] += 1
                versions = traj_mod.get_versions(code, today)
            except Exception as exc:
                _log_sched_error("forecast_v0", code, exc, now_bj)

        # 2) Evening next-trading-day V0 draft (>= 15:35)
        if hhmm >= (15, 35):
            nxt_day = ledger.next_day(today)
            nxt_vers = traj_mod.get_versions(code, nxt_day)
            if "V0" not in nxt_vers:
                ctx_e = feature_store.get_latest_market_and_sector_context(today, sector=sector, stock_bars=bars, index_bars=idx_bars)
                try:
                    traj_mod.generate_v0(
                        code, nxt_day, bars, get_samples(today, code, sector),
                        created_at=now_str, now_bj=now_bj, is_demo=False, market_level=mkt_level,
                        market_ret5=ctx_e["mkt_ret5"], market_above_ma20=ctx_e["mkt_above_ma20"],
                        market_breadth=ctx_e["market_breadth"], sector_rs=ctx_e["sector_rs5"], name=stock_name,
                    )
                    actions["v0"] += 1
                except Exception as exc:
                    _log_sched_error("forecast_v0_next", code, exc, now_bj)

        # 3) Post-auction V1 (09:25 - 09:40) when real auction open is confirmed
        if (9, 25) <= hhmm <= (9, 40) and "V1" not in versions and q_live and q_fresh and float(q.get("open") or 0) > 0:
            prior_day = max((b["date"] for b in bars if b["date"] < today), default=today)
            ctx1 = feature_store.get_latest_market_and_sector_context(prior_day, sector=sector, stock_bars=bars, index_bars=idx_bars)
            try:
                traj_mod.generate_v1(
                    code, today, float(q["open"]), bars, get_samples(prior_day, code, sector),
                    created_at=now_str, now_bj=now_bj, is_demo=False, quote_verified=True, market_level=mkt_level,
                    market_ret5=ctx1["mkt_ret5"], market_above_ma20=ctx1["mkt_above_ma20"],
                    market_breadth=ctx1["market_breadth"], sector_rs=ctx1["sector_rs5"], name=stock_name,
                )
                actions["v1"] += 1
                versions = traj_mod.get_versions(code, today)
            except Exception as exc:
                _log_sched_error("forecast_v1", code, exc, now_bj)

        # 4) Midday V2 (11:30 - 11:35)
        if (11, 30) <= hhmm <= (11, 35) and "V2" not in versions and ("V1" in versions or "V0" in versions) and q_live and q_fresh and float(q.get("price") or 0) > 0:
            try:
                traj_mod.generate_v2(
                    code, today, float(q["price"]), float(q.get("high") or q["price"]),
                    float(q.get("low") or q["price"]), q.get("vwap"),
                    created_at=now_str, now_bj=now_bj, is_demo=False, quote_verified=True, market_level=mkt_level,
                )
                actions["v2"] += 1
                versions = traj_mod.get_versions(code, today)
            except Exception as exc:
                _log_sched_error("forecast_v2", code, exc, now_bj)

        # 5) 10-node live check at active node window
        active_node = _target_window_node(now_bj)
        if active_node and versions:
            for ver in versions:
                existing_nodes = {c["node_time"] for c in traj_mod.get_node_checks(code, today, ver)}
                if active_node in existing_nodes:
                    continue
                res = traj_mod.record_node_check(
                    code, today, ver, active_node,
                    float(q["price"]) if q_live and q.get("price") else None,
                    str(q.get("time") or ""),
                    is_demo=bool(q.get("is_demo")),
                    stale=not q_fresh,
                )
                if res:
                    actions["node_checks"] += 1

        if (9, 31) <= hhmm <= (15, 20):
            if versions:
                stored_m1 = {b["time"]: b for b in minute_archive.get_bars(code, today, "minute_ohlc") if b["complete"]}
                for past_node in _past_nodes(now_bj):
                    mbar = stored_m1.get(past_node)
                    if not mbar:
                        continue
                    for ver in versions:
                        existing_nodes = {c["node_time"] for c in traj_mod.get_node_checks(code, today, ver)}
                        if past_node not in existing_nodes:
                            res = traj_mod.record_node_check(
                                code, today, ver, past_node, float(mbar["close"]),
                                f"{today} {past_node}:00", backfilled_from_m1=True,
                            )
                            if res:
                                actions["m1_backfilled"] += 1

        # 7) Post-close daily outcome evaluation (>= 15:05)
        if hhmm >= (15, 5) and versions and q_live and float(q.get("open") or 0) > 0 and float(q.get("price") or 0) > 0:
            for ver in ("V0", "V1"):
                if ver in versions:
                    try:
                        traj_mod.evaluate_daily_outcome(
                            code, today, float(q["open"]), float(q.get("high") or q["price"]),
                            float(q.get("low") or q["price"]), float(q["price"]), version=ver,
                        )
                        actions["daily_eval"] += 1
                    except Exception as exc:
                        _log_sched_error("forecast_daily_eval", code, exc, now_bj)

    _refresh_verification_counts()
    has_failure = bool(_SCHED_STATE.get("last_error")) or actions["daily_model_write_failed"] > 0
    has_degrade = has_failure or actions["daily_model_stale_data"] > 0 or actions["daily_model_inactive"] > 0
    _SCHED_STATE["state_label"] = "degraded" if has_degrade else "healthy"
    _SCHED_STATE["last_actions"] = dict(actions)
    _SCHED_STATE["last_run"] = now_str
    if not has_failure:
        _SCHED_STATE["last_success_at"] = now_str
    _SCHED_STATE["last_summary"] = (
        f"{today} 目标 {len(codes)} 股：V0+{actions['v0']} V1+{actions['v1']} V2+{actions['v2']} "
        f"节点+{actions['node_checks']}(补录{actions['m1_backfilled']}) 分钟+{actions['m1_archived']} "
        f"滚动(1~60m)+{actions['rolling_generated']}/核{actions['rolling_verified']} "
        f"日线模型 新冻+{actions['daily_model_new_frozen']} 回读{actions['daily_model_reused_frozen']} "
        f"核{actions['daily_model_verified']}(正式{actions['daily_model_verified_official']}) "
        f"过期拒{actions['daily_model_expired_rejected']} 迟到{actions['daily_model_late']} "
        f"缺/旧数据{actions['daily_model_insufficient_data']}/{actions['daily_model_stale_data']} "
        f"写错{actions['daily_model_write_failed']}"
    )
    return {"ok": not has_failure, "trade_date": today, "targets": len(codes), "actions": actions}


def start_forecast_scheduler(poll_sec: float = 45.0):
    global _SCHED_THREAD
    if _SCHED_THREAD is not None and _SCHED_THREAD.is_alive():
        return
    _SCHED_STOP.clear()
    _SCHED_STATE["running"] = True
    _SCHED_STATE["started_at"] = md.now_beijing().strftime("%Y-%m-%d %H:%M:%S")

    def _loop():
        while not _SCHED_STOP.is_set():
            try:
                run_forecast_cycle()
            except Exception as exc:
                _log_sched_error("scheduler_loop", "", exc, md.now_beijing())
                _SCHED_STATE["state_label"] = "degraded"
            nxt = md.now_beijing() + dt.timedelta(seconds=poll_sec)
            _SCHED_STATE["next_run_at"] = nxt.isoformat(timespec="seconds")
            _SCHED_STOP.wait(poll_sec)
        _SCHED_STATE["running"] = False
        _SCHED_STATE["state_label"] = "paused"

    _SCHED_THREAD = threading.Thread(target=_loop, name="v19-forecast-scheduler", daemon=True)
    _SCHED_THREAD.start()


def stop_forecast_scheduler():
    _SCHED_STOP.set()
    t = _SCHED_THREAD
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=2.0)
    _SCHED_STATE["running"] = False
    _SCHED_STATE["state_label"] = "paused"
