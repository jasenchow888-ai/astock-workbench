"""Automated background scheduler for v1.9.0 V0/V1/V2 generation, 10-node verification,
real minute archiving, and incremental feature store updates (Sections 1, 4, 5).

Runs in its own isolated low-priority thread so it NEVER blocks holding risk patrol.
All operations are idempotent across restarts and brief disconnects.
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
    operations,
    rolling_forecast,
    trajectory_engine as traj_mod,
)
from .model_config import ROLLING_CONFIG, VERIFICATION_NODES

_SCHED_THREAD = None
_SCHED_STOP = threading.Event()
_ACTIVE_VIEW_CODES: list[str] = []
_SCHED_STATE = {
    "running": False,
    "heartbeat": None,
    "last_run": None,
    "last_summary": "待机",
    "last_error": "",
    "cycles": 0,
    "queue_status": {},
}


def register_active_view_code(code: str) -> None:
    """Chapter 3.2 & GPT Section 3: Register any searched/viewed stock for temporary minute tracking within capacity."""
    c = str(code or "").strip().zfill(6)
    if len(c) == 6 and c.isdigit():
        if c in _ACTIVE_VIEW_CODES:
            _ACTIVE_VIEW_CODES.remove(c)
        _ACTIVE_VIEW_CODES.insert(0, c)
        del _ACTIVE_VIEW_CODES[5:]


def get_scheduler_status() -> dict:
    return {
        **dict(_SCHED_STATE),
        "feature_store": feature_store.store_stats(),
        "minute_archive": minute_archive.archive_stats(),
    }


def collect_target_codes(trade_date: str, max_codes: int | None = None) -> list[str]:
    """Priority order: real open holdings -> focus watchlist -> active user-viewed stock -> dynamic candidates."""
    cap = int(ROLLING_CONFIG["minute_capacity_limit"] if max_codes is None else max_codes)
    holdings: list[str] = []
    stars: list[str] = []
    dynamics: list[str] = []
    try:
        holdings = [str(t.get("code") or "") for t in db.list_trades("open", "real")]
        stars = [str(w.get("code") or "") for w in db.list_watchlist() if w.get("status") == "focus"]
        dynamics = [str(ev.get("code") or "") for ev in db.list_opportunity_events(trade_date)]
    except Exception:
        pass
    q = minute_archive.prioritize_minute_targets(holdings, stars, list(_ACTIVE_VIEW_CODES), dynamics, capacity=cap)
    _SCHED_STATE["queue_status"] = q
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
    msg = f"{code}: {err}" if code else str(err)
    _SCHED_STATE["last_error"] = msg
    errs = _SCHED_STATE.setdefault("m1_errors", [])
    errs.append({"at": now_bj.isoformat(timespec="seconds"), "source": source, "code": code, "error": str(err)})
    if len(errs) > 30:
        del errs[:-30]
    try:
        from .operations import event as op_event
        op_event(source, "SCHEDULER_ERROR", code or None, str(err)[:160], at=now_bj)
    except Exception:
        pass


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


def run_forecast_cycle(
    now_bj: dt.datetime | None = None,
    *,
    codes_override: list[str] | None = None,
    quotes_override: dict[str, dict] | None = None,
    samples_override: list[dict] | None = None,
    minutes_fetcher=None,
    sync_feature_store: bool = False,
    fs_retry_backoff_sec: float = 120.0,
) -> dict:
    """Execute one idempotent automation tick for V0/V1/V2, 10-node checks, minute archive, and post-close feature store."""
    now_bj = now_bj or md.now_beijing()
    today = str(now_bj.date())
    hhmm = (now_bj.hour, now_bj.minute)
    now_str = now_bj.isoformat(timespec="seconds")
    _SCHED_STATE["heartbeat"] = now_str
    _SCHED_STATE["cycles"] += 1

    # Non-trading days or lunch break: cleanly idle without fake errors
    if not ledger.trading(today):
        _SCHED_STATE["last_summary"] = f"{today} 非交易日，自动推演休眠"
        return {"ok": True, "skipped": "non_trading_day", "trade_date": today}
    if (11, 36) <= hhmm < (12, 58):
        _SCHED_STATE["last_summary"] = "午间休市，推演与核验待机"
        return {"ok": True, "skipped": "lunch_break", "trade_date": today}

    idx_bars: list[dict] = []
    try:
        ib, idx_demo = md.load_index_bars()
        if not idx_demo:
            idx_bars = ib
    except Exception:
        idx_bars = []
    fmap = md.load_fundamentals_map() or {}
    umap = md.load_universe_map() or {}
    actions = {"v0": 0, "v1": 0, "v2": 0, "node_checks": 0, "m1_backfilled": 0, "m1_archived": 0, "daily_eval": 0, "feature_store_auto": 0}

    # P0-5: Post-close automatic incremental feature-store update runs EVEN IF holdings & watchlist are empty!
    _maybe_trigger_postclose_feature_store(
        today, hhmm, now_bj, idx_bars, fmap, umap, actions,
        retry_backoff_sec=fs_retry_backoff_sec,
        sync_feature_store=sync_feature_store,
    )

    codes = codes_override if codes_override is not None else collect_target_codes(today)
    if not codes:
        _SCHED_STATE["last_run"] = now_str
        _SCHED_STATE["last_summary"] = (
            "无持仓或重点跟踪股票（已触发收盘特征库增量更新）"
            if actions["feature_store_auto"]
            else "无持仓或重点跟踪股票"
        )
        return {"ok": True, "skipped": "no_targets", "trade_date": today, "actions": actions}

    try:
        from .strategies import get_shared_market_state
        mkt = get_shared_market_state(max_age_sec=60.0, allow_live_fetch=False) or {"level": "unknown"}
    except Exception:
        mkt = {"level": "unknown"}
    mkt_level = str((mkt or {}).get("level") or "unknown")

    # Fetch live quotes once for all targets if intraday
    quotes: dict[str, dict] = {}
    if quotes_override is not None:
        quotes = quotes_override
    elif (9, 25) <= hhmm <= (15, 10):
        try:
            quotes = md.fetch_realtime_quotes(codes) or {}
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

    def _completed_hhmm(dt_bj: dt.datetime) -> str:
        eff = dt_bj - dt.timedelta(seconds=3)
        return eff.strftime("%H:%M")

    completed_cutoff = _completed_hhmm(now_bj)

    for code in codes:
        bars, is_demo_bars = md.load_stock_bars(code, limit=200)
        if is_demo_bars or len(bars) < 66:
            continue
        sector = (fmap.get(code) or {}).get("sector") or (umap.get(code) or {}).get("sector") or ""
        stock_name = (umap.get(code) or {}).get("name") or code
        versions = traj_mod.get_versions(code, today)
        q = quotes.get(code) or {}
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

        # 6) Archive REAL completed 1m OHLC bars via fetch_intraday_m1_ohlc & backfill missed nodes
        if (9, 31) <= hhmm <= (15, 20):
            try:
                is_susp = bool(q.get("is_suspended"))
                start_tag = min("15:00", max("09:31", completed_cutoff))
                minute_archive.record_monitor_window(
                    code, today, start_tag,
                    expected_end_hhmm="15:00",
                    status="suspended" if is_susp else "active",
                    note="当日停牌" if is_susp else "",
                )
            except Exception as exc:
                _log_sched_error("forecast_m1_window", code, exc, now_bj)
            fetcher = minutes_fetcher or (
                lambda c: md.fetch_intraday_m1_ohlc(c, count=260, target_date=today, route_group="scanner", cache_ttl=20.0)
            )
            try:
                m1_raw = fetcher(code)
                if isinstance(m1_raw, dict):
                    if m1_raw.get("error"):
                        _log_sched_error("forecast_m1", code, m1_raw.get("error"), now_bj)
                    m1_list = m1_raw.get("bars", []) if m1_raw.get("is_live", True) else []
                else:
                    m1_list = m1_raw or []
                # Strictly exclude any in-progress/forming minute beyond completed_cutoff!
                completed_bars = [
                    b for b in m1_list
                    if str(b.get("time") or "") and (hhmm >= (15, 1) or str(b["time"]) <= completed_cutoff)
                ]
                if completed_bars:
                    ar = minute_archive.archive_bars(code, today, completed_bars, source="tencent_m1", bar_kind="minute_ohlc")
                    actions["m1_archived"] += ar["inserted"] + ar["revised"]
                    # Chapter 4.2 & 4.3: Verify pending rolling predictions & generate new 1/3/5/15/30m forecasts on completed 1m bars
                    try:
                        all_today_m1 = [b for b in minute_archive.get_bars(code, today, "minute_ohlc") if b["complete"]]
                        if all_today_m1:
                            rolling_forecast.verify_pending_predictions(code, today, all_today_m1, now_bj=now_bj)
                            if (9, 31) <= hhmm <= (14, 59):
                                rolling_forecast.generate_rolling_forecasts(code, today, all_today_m1, now_bj=now_bj)
                    except Exception as rf_exc:
                        _log_sched_error("rolling_forecast", code, rf_exc, now_bj)
            except Exception as exc:
                _log_sched_error("forecast_m1", code, exc, now_bj)

            # Backfill any missed past nodes from verified complete local minute_bars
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

    _SCHED_STATE["last_run"] = now_str
    _SCHED_STATE["last_summary"] = (
        f"{today} 目标 {len(codes)} 股：V0+{actions['v0']} V1+{actions['v1']} V2+{actions['v2']} "
        f"节点+{actions['node_checks']}(补录{actions['m1_backfilled']}) 分钟+{actions['m1_archived']}"
    )
    return {"ok": True, "trade_date": today, "targets": len(codes), "actions": actions}


def start_forecast_scheduler(poll_sec: float = 45.0):
    global _SCHED_THREAD
    if _SCHED_THREAD is not None and _SCHED_THREAD.is_alive():
        return
    _SCHED_STOP.clear()
    _SCHED_STATE["running"] = True

    def _loop():
        while not _SCHED_STOP.is_set():
            try:
                run_forecast_cycle()
            except Exception as exc:
                _SCHED_STATE["last_error"] = str(exc)
            _SCHED_STOP.wait(poll_sec)
        _SCHED_STATE["running"] = False

    _SCHED_THREAD = threading.Thread(target=_loop, name="v19-forecast-scheduler", daemon=True)
    _SCHED_THREAD.start()


def stop_forecast_scheduler():
    _SCHED_STOP.set()
    t = _SCHED_THREAD
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=2.0)
    _SCHED_STATE["running"] = False
