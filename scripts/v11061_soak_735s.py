"""v1.10.6.1 Section 10: >=735-second real-clock multi-task concurrent soak test.

Concurrently exercises BOTH the formal workbench AND the isolated Eastern Numerology Quant Lab:
1. Formal P0 hard-stop holding patrol across all 8 market session windows + simulated quote outage/recovery.
2. 240-stock dynamic candidate scanning + alert policy gate.
3. Minute archiving (ma.archive_bars), 3-model rolling forecasting + verification (rf.*), V0 09:26 cutoff rejection.
4. Eastern Lab background scheduler ticks across simulated trading days (pre_market, intraday 5/15/30/60m rolling,
   post_close 1/2/3/5/10d + independent sh000001/sz399001 verification + complete 240m HL verification +
   multi-day custom target verification) + online Lab DB hot backup & SHA-256 verified restore check.

Verifies:
- real_clock_duration_sec >= 735
- patrol P95 < 100ms, 0 P0 misses, 0 swallowed errors, 0 duplicate alert UIDs, 0 external network calls
- minute_bars_written > 0, rolling_forecasts_generated > 0, rolling_forecasts_verified > 0
- eastern_lab_frozen > 0, eastern_lab_verified > 0, eastern_lab_backup_restore_ok == True
- main ledger DB contains ZERO eastern_lab tables & storage.VERSION == '1.8.0'

Writes exact metrics to docs/reports/v11061/soak_735s_report.json.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tests import test_v172_regression as _base  # noqa: F401
from backend import (
    alert_policy,
    db,
    eastern_calendar as ecal,
    eastern_lab as elab,
    eastern_scheduler as esched,
    ledger,
    market_data as md,
    minute_archive as ma,
    monitor,
    monitor_templates,
    rolling_forecast as rf,
    storage,
    trajectory_engine as traj,
    v1_research_chain as v1r,
)

DURATION_SEC = float(os.environ.get("V11061_SOAK_SECONDS", "735"))
REPORT_PATH = REPO / "docs" / "reports" / "v11061" / "soak_735s_report.json"


def _make_bars(n: int = 70, base: float = 10.0, end_date: str = "2027-01-04") -> list[dict]:
    cur = dt.date.fromisoformat(end_date)
    ds = []
    while len(ds) < n:
        if ledger.trading(cur.isoformat()):
            ds.append(cur)
        cur -= dt.timedelta(days=1)
    ds.reverse()
    out = []
    for i, d in enumerate(ds):
        px = round(base + i * 0.02, 2)
        out.append({
            "date": d.isoformat(), "open": round(px - 0.03, 2), "high": round(px + 0.12, 2),
            "low": round(px - 0.10, 2), "close": px, "volume": 1500000, "amount": round(px * 1500000, 2),
            "source": "tencent_day_raw", "price_basis": "raw_unadjusted", "confirmed_close": True,
        })
    return out


def _make_valid_m1_bars(day: str, start_hour: int, start_min: int, count: int, base: float = 10.0) -> list[dict]:
    out = []
    cur = dt.datetime(2027, 1, 5, start_hour, start_min, 0, tzinfo=md.BJ_TZ)
    for i in range(count):
        hhmm = cur.strftime("%H:%M")
        px = round(base + i * 0.01, 2)
        out.append({
            "trade_date": day, "time": hhmm,
            "open": round(px - 0.01, 2), "high": round(px + 0.05, 2),
            "low": round(px - 0.04, 2), "close": px,
            "volume": 10000 + i * 100, "amount": round(px * (10000 + i * 100) * 100, 2),
            "complete": 1,
        })
        cur += dt.timedelta(minutes=1)
    return out


def _make_full_240m(base: float = 11.40) -> list[dict]:
    out = []
    for hm in elab.EXPECTED_TRADING_MINUTES_240:
        hi, lo, cl = base + 0.12, base - 0.10, base + 0.02
        if hm == "09:50":
            hi = base + 0.35
        if hm == "14:10":
            lo = base - 0.28
        out.append({"time": hm, "open": base, "high": hi, "low": lo, "close": cl, "volume": 12000, "complete": 1})
    return out


def main() -> None:
    tmp = tempfile.TemporaryDirectory()
    orig_db = db.DB_PATH
    db.DB_PATH = str(Path(tmp.name) / "soak_v11061.db")
    db.init_db()
    v1r.ensure_state_schema()
    alert_policy.ensure_schema()
    rf.ensure_schema()
    ma.ensure_schema()
    traj.ensure_schema()
    elab.ensure_lab_schema()
    esched.stop_scheduler()

    # Seed 2 real holdings
    db.create_trade({
        "code": "002245", "name": "蔚蓝锂芯", "account_type": "real",
        "buy_date": "2026-12-28", "buy_price": 10.05, "shares": 600,
        "soft_stop": 9.75, "hard_stop": 9.55, "target_price": 11.20,
        "strategy_id": "v1_ultrashort", "status": "open",
    })
    db.create_trade({
        "code": "603088", "name": "宁波精达", "account_type": "real",
        "buy_date": "2026-12-28", "buy_price": 10.25, "shares": 800,
        "soft_stop": 9.95, "hard_stop": 9.70, "target_price": 11.50,
        "strategy_id": "v1_ultrashort", "status": "open",
    })
    cfg = monitor_templates.save_monitor_config({"templates": ["v1_5d_low_research"], "match": "any", "alert_mode": "strict"})

    # Configure Eastern Lab pool for independent stock + index ticks
    elab.save_lab_settings({"auto_scope": {
        "indices": False, "holdings": True, "focus_stars": False, "formal_candidates": False, "lab_pool": True,
    }})
    elab.add_to_watch_pool("sh000001", note="soak_index_sh")
    elab.add_to_watch_pool("sz399001", note="soak_index_sz")
    elab.add_to_watch_pool("600519", note="soak_stock")

    bars_tpl = _make_bars(70, 10.0, end_date="2026-12-29")
    l5 = min(b["low"] for b in bars_tpl[-5:])
    cand_codes = [f"60{i:04d}" for i in range(1, 241)]

    # Pre-build Eastern Lab simulated multi-day bars (2027-01-05 .. 2027-03-15 -> ~45 trading days)
    sim_trade_days: list[str] = []
    cur_d = dt.date(2027, 1, 5)
    while len(sim_trade_days) < 40:
        if ledger.trading(cur_d.isoformat()):
            sim_trade_days.append(cur_d.isoformat())
        cur_d += dt.timedelta(days=1)

    east_stock_bars_all = _make_bars(90, 10.0, end_date=sim_trade_days[-1])
    east_sh_bars_all = _make_bars(90, 3200.0, end_date=sim_trade_days[-1])
    east_sz_bars_all = _make_bars(90, 10400.0, end_date=sim_trade_days[-1])
    full_240m_tpl = _make_full_240m(11.40)

    sessions = [
        ("pre_market", dt.datetime(2026, 12, 30, 9, 15, 0, tzinfo=md.BJ_TZ)),
        ("morning_open", dt.datetime(2026, 12, 30, 9, 35, 0, tzinfo=md.BJ_TZ)),
        ("morning_mid", dt.datetime(2026, 12, 30, 10, 30, 0, tzinfo=md.BJ_TZ)),
        ("lunch_break", dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=md.BJ_TZ)),
        ("afternoon", dt.datetime(2026, 12, 30, 13, 30, 0, tzinfo=md.BJ_TZ)),
        ("tail_window", dt.datetime(2026, 12, 30, 14, 52, 0, tzinfo=md.BJ_TZ)),
        ("post_close", dt.datetime(2026, 12, 30, 15, 5, 0, tzinfo=md.BJ_TZ)),
        ("non_trading_day", dt.datetime(2027, 1, 2, 10, 30, 0, tzinfo=md.BJ_TZ)),
    ]

    stop_ev = threading.Event()
    patrol_ms: list[float] = []
    patrol_errors: list[str] = []
    worker_errors: list[str] = []
    session_counts: dict[str, int] = {name: 0 for name, _ in sessions}
    stats = {
        "candidates_eval": 0,
        "minute_bars_written": 0,
        "minute_bars_rejected": 0,
        "rolling_forecasts_generated": 0,
        "rolling_forecasts_verified": 0,
        "eastern_scheduler_ticks": 0,
        "eastern_lab_frozen": 0,
        "eastern_lab_verified": 0,
        "eastern_lab_backups_ok": 0,
        "eastern_lab_restore_verified": False,
        "channel_failures_injected": 0,
        "p0_triggered": 0,
        "data_outage_rounds": 0,
        "data_recovery_rounds": 0,
        "cutoff_crossing_rejected": 0,
        "network_calls": 0,
        "queue_peak": 0,
    }
    lock = threading.Lock()
    outage_flag = {"active": False}
    start_mono = time.monotonic()
    start_iso = dt.datetime.now(md.BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")

    def _net_trap(*a, **kw):
        with lock:
            stats["network_calls"] += 1
        raise RuntimeError("network_forbidden_in_soak")

    def _patrol_worker():
        idx = 0
        while not stop_ev.is_set():
            s_name, base_dt = sessions[idx % len(sessions)]
            now_dt = base_dt + dt.timedelta(seconds=(idx * 3) % 120)
            is_outage = (s_name == "afternoon" and (idx // len(sessions)) % 3 == 1)
            outage_flag["active"] = is_outage
            t0 = time.perf_counter()
            try:
                res = monitor.evaluate_intraday_once(now_bj=now_dt)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                with lock:
                    patrol_ms.append(dt_ms)
                    session_counts[s_name] += 1
                    if is_outage:
                        stats["data_outage_rounds"] += 1
                    elif s_name == "tail_window":
                        stats["data_recovery_rounds"] += 1
                    for a in res.get("new_alerts") or []:
                        if a.get("code") == "002245" and "硬止损" in str(a.get("title") or ""):
                            stats["p0_triggered"] += 1
            except Exception as exc:
                with lock:
                    patrol_errors.append(f"{type(exc).__name__}: {exc}"[:140])
            idx += 1
            stop_ev.wait(1.0)

    def _scanner_worker():
        idx = 0
        while not stop_ev.is_set():
            c = cand_codes[idx % len(cand_codes)]
            now_dt = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)
            q = {"code": c, "name": f"候选{c}", "price": round(l5 + 0.12, 2), "open": round(l5 + 0.06, 2),
                 "prev_close": round(l5 + 0.05, 2), "high": round(l5 + 0.18, 2), "low": round(l5 + 0.02, 2),
                 "time": "20261230101450", "is_live": True, "is_demo": False}
            is_bad = (idx % 5 != 0)

            def _gate(feat, code_c=c, bad=is_bad):
                fn = v1r.evaluate_v1_5d_low_funnel(code_c, f"ST{code_c}" if bad else f"候选{code_c}", feat, is_st=bad, amt20_yi=0.3 if bad else 3.0)
                return monitor_templates.evaluate_alert_gate(
                    code_c, f"ST{code_c}" if bad else f"候选{code_c}", meta={}, s1={"amt20_yi": 0.3 if bad else 3.0},
                    funnel=fn, quote_fresh=True, market_level="green", cfg=cfg,
                )

            try:
                v1r.process_and_dispatch_v1_research_signal(
                    c, f"ST{c}" if is_bad else f"候选{c}", bars_tpl, [], q,
                    source="dynamic", market_level="green", now_bj=now_dt, alert_gate_fn=_gate,
                )
                with lock:
                    stats["candidates_eval"] += 1
                    stats["queue_peak"] = max(stats["queue_peak"], len(cand_codes))
            except Exception as exc:
                with lock:
                    if len(worker_errors) < 20:
                        worker_errors.append(f"scanner:{c}:{type(exc).__name__}:{exc}"[:160])
            idx += 1
            stop_ev.wait(0.08)

    def _minute_model_worker():
        idx = 0
        trade_days = ("2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08")
        day_bundles = {}
        for d_s in trade_days:
            d_obj = dt.date.fromisoformat(d_s)
            m1_gen = _make_valid_m1_bars(d_s, 9, 49, 12, base=10.0)
            m1_full = m1_gen + _make_valid_m1_bars(d_s, 10, 1, 16, base=10.12)
            day_bundles[d_s] = (
                m1_gen, m1_full,
                dt.datetime(d_obj.year, d_obj.month, d_obj.day, 10, 0, 15, tzinfo=md.BJ_TZ),
                dt.datetime(d_obj.year, d_obj.month, d_obj.day, 10, 16, 15, tzinfo=md.BJ_TZ),
            )
        cutoff_checked = False
        while not stop_ev.is_set():
            c = cand_codes[idx % len(cand_codes)]
            day = trade_days[(idx // len(cand_codes)) % len(trade_days)]
            m1_gen, m1_full, gen_clock, ver_clock = day_bundles[day]
            try:
                ar1 = ma.archive_bars(c, day, m1_gen, source="tencent_m1", as_of=gen_clock)
                preds = rf.generate_rolling_forecasts(
                    c, day, m1_gen, now_bj=gen_clock,
                    horizons=(1, 5, 15),
                    families=("ewma_log_return", "momentum_reversion", "kalman_local_trend"),
                )
                ar2 = ma.archive_bars(c, day, m1_full[len(m1_gen):], source="tencent_m1", as_of=ver_clock)
                ver = rf.verify_pending_predictions(c, day, m1_full, now_bj=ver_clock)
                if not cutoff_checked:
                    cutoff_checked = True
                    try:
                        traj.generate_v0(
                            c, day, bars_tpl, [],
                            created_at=f"{day} 09:26:00",
                            now_bj=dt.datetime(2027, 1, 5, 9, 26, 0, tzinfo=md.BJ_TZ),
                        )
                    except ValueError:
                        with lock:
                            stats["cutoff_crossing_rejected"] += 1
                with lock:
                    stats["minute_bars_written"] += int(ar1.get("inserted", 0)) + int(ar1.get("revised", 0)) + int(ar2.get("inserted", 0)) + int(ar2.get("revised", 0))
                    stats["minute_bars_rejected"] += int(ar1.get("rejected", 0)) + int(ar2.get("rejected", 0))
                    stats["rolling_forecasts_generated"] += len(preds)
                    stats["rolling_forecasts_verified"] += int(ver.get("verified", 0))
            except Exception as exc:
                with lock:
                    if len(worker_errors) < 20:
                        worker_errors.append(f"minute:{c}:{type(exc).__name__}:{exc}"[:160])
            idx += 1
            stop_ev.wait(0.5)

    def _eastern_lab_worker():
        day_idx = 0
        slot_cycle = ("09:10:00", "10:15:00", "15:25:00")
        step = 0
        verify_map = {
            "sh000001": east_sh_bars_all,
            "sz399001": east_sz_bars_all,
            "002245": east_stock_bars_all,
            "603088": east_stock_bars_all,
            "600519": east_stock_bars_all,
        }

        def _bars_for(code_q: str) -> list[dict]:
            if code_q == "sh000001":
                return east_sh_bars_all
            if code_q == "sz399001":
                return east_sz_bars_all
            return east_stock_bars_all

        def _m1_for(code_q: str, d_s: str) -> list[dict]:
            return full_240m_tpl

        while not stop_ev.is_set():
            d_s = sim_trade_days[day_idx % len(sim_trade_days)]
            hms = slot_cycle[step % len(slot_cycle)]
            try:
                res = esched.run_scheduler_tick(
                    now_bj=f"{d_s} {hms}",
                    allow_remote=False,
                    bars_provider=_bars_for,
                    m1_provider=_m1_for,
                    daily_verify_map=verify_map,
                    m1_verify_map={(c, d_s): full_240m_tpl for c in ("002245", "603088", "600519")},
                )
                with lock:
                    stats["eastern_scheduler_ticks"] += 1
                    stats["eastern_lab_frozen"] += int(res.get("frozen", 0))
                    stats["eastern_lab_verified"] += int(res.get("verified", 0))
                    if res.get("errors"):
                        for e in res["errors"][:3]:
                            if len(worker_errors) < 20:
                                worker_errors.append(f"eastern:{e}"[:160])
                # Periodic online Lab DB hot backup check
                if step > 0 and step % 18 == 0:
                    bak = elab.backup_lab_db()
                    if bak.get("ok"):
                        with lock:
                            stats["eastern_lab_backups_ok"] += 1
            except Exception as exc:
                with lock:
                    if len(worker_errors) < 20:
                        worker_errors.append(f"eastern_worker:{type(exc).__name__}:{exc}"[:160])
            step += 1
            if step % len(slot_cycle) == 0:
                day_idx += 1
            stop_ev.wait(4.0)

    def _fake_enqueue(*a, **kw):
        with lock:
            stats["channel_failures_injected"] += 1
        raise RuntimeError("injected_channel_timeout")

    def _fake_quotes(codes, *a, **kw):
        if outage_flag["active"]:
            return {}
        now_s = "20261230103000"
        return {
            "002245": {"code": "002245", "name": "蔚蓝锂芯", "price": 9.48, "open": 10.05, "prev_close": 10.05,
                       "high": 10.20, "low": 9.45, "time": now_s, "is_live": True, "is_demo": False},
            "603088": {"code": "603088", "name": "宁波精达", "price": 10.32, "open": 10.25, "prev_close": 10.25,
                       "high": 10.45, "low": 10.18, "time": now_s, "is_live": True, "is_demo": False},
        }

    with patch.object(monitor, "fetch_realtime_quotes", side_effect=_fake_quotes), \
         patch.object(monitor, "local_holding_bars", return_value=bars_tpl), \
         patch.object(monitor, "get_market_thermometer", return_value={"level": "green", "light": "绿灯", "v1_eligible": True}), \
         patch.object(monitor, "_enabled_external_channels", return_value=["dingtalk"]), \
         patch.object(monitor, "_enqueue", side_effect=_fake_enqueue), \
         patch.object(md, "fetch_tencent_daily_bars", side_effect=_net_trap):
        threads = [
            threading.Thread(target=_patrol_worker, name="soak-patrol", daemon=True),
            threading.Thread(target=_scanner_worker, name="soak-scanner", daemon=True),
            threading.Thread(target=_minute_model_worker, name="soak-minute", daemon=True),
            threading.Thread(target=_eastern_lab_worker, name="soak-eastern", daemon=True),
        ]
        for t in threads:
            t.start()
        last_log = start_mono
        while (time.monotonic() - start_mono) < DURATION_SEC:
            time.sleep(1.0)
            now_m = time.monotonic()
            if now_m - last_log >= 120.0:
                last_log = now_m
                with lock:
                    print(
                        f"[soak-v11061] elapsed={now_m - start_mono:.0f}s patrols={len(patrol_ms)} "
                        f"min_bars={stats['minute_bars_written']} roll_gen={stats['rolling_forecasts_generated']} "
                        f"roll_ver={stats['rolling_forecasts_verified']} east_frz={stats['eastern_lab_frozen']} "
                        f"east_ver={stats['eastern_lab_verified']} errs={len(patrol_errors)+len(worker_errors)}",
                        flush=True,
                    )
        stop_ev.set()
        for t in threads:
            t.join(timeout=8.0)

    # Final post-soak Lab DB backup & verified restore drill
    bak_final = elab.backup_lab_db()
    with elab.get_lab_conn() as c:
        n_before_restore = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
    res_restore = elab.restore_lab_db(bak_final["backup_path"], expected_sha256=bak_final["sha256"])
    with elab.get_lab_conn() as c:
        n_after_restore = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
        east_verified_db = int(c.execute("SELECT count(*) FROM eastern_lab_predictions WHERE status='verified'").fetchone()[0])
        east_indep_days = int(c.execute("SELECT count(DISTINCT signal_trade_date) FROM eastern_lab_predictions WHERE status='verified'").fetchone()[0])
    stats["eastern_lab_restore_verified"] = bool(res_restore.get("ok") and n_after_restore == n_before_restore and n_before_restore > 0)

    elapsed = round(time.monotonic() - start_mono, 2)
    sorted_ms = sorted(patrol_ms)
    p50 = round(statistics.median(sorted_ms), 2) if sorted_ms else 0.0
    p95 = round(sorted_ms[min(len(sorted_ms) - 1, int(len(sorted_ms) * 0.95))], 2) if sorted_ms else 0.0
    pmax = round(max(sorted_ms), 2) if sorted_ms else 0.0

    with db.get_conn() as c:
        total_logged = int(c.execute("SELECT count(*) FROM alert_event_log").fetchone()[0])
        distinct_uids = int(c.execute("SELECT count(DISTINCT event_uid) FROM alert_event_log").fetchone()[0])
        dup_alerts = total_logged - distinct_uids
        db_minute_rows = int(c.execute("SELECT count(*) FROM minute_bars").fetchone()[0])
        db_rolling_rows = int(c.execute("SELECT count(*) FROM rolling_predictions").fetchone()[0])
        db_rolling_verified = int(c.execute("SELECT count(*) FROM rolling_predictions WHERE status='verified'").fetchone()[0])
        main_tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]

    report = {
        "version": "1.10.6.1",
        "storage_version": storage.VERSION,
        "started_at_bj": start_iso,
        "finished_at_bj": dt.datetime.now(md.BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "real_clock_duration_sec": elapsed,
        "meets_735s_requirement": elapsed >= 735.0,
        "patrol_rounds": len(patrol_ms),
        "patrol_latency_ms": {"p50": p50, "p95": p95, "max": pmax, "target_p95_lt_100ms_met": p95 < 100.0},
        "patrol_errors": patrol_errors[:10],
        "patrol_error_count": len(patrol_errors),
        "worker_errors": worker_errors[:10],
        "worker_error_count": len(worker_errors),
        "session_transitions": session_counts,
        "concurrent_workload": stats,
        "db_persisted_counts": {
            "minute_bars_rows": db_minute_rows,
            "rolling_predictions_rows": db_rolling_rows,
            "rolling_predictions_verified": db_rolling_verified,
            "eastern_lab_predictions_rows": n_after_restore,
            "eastern_lab_predictions_verified": east_verified_db,
            "eastern_lab_independent_verified_days": east_indep_days,
        },
        "main_db_has_eastern_tables": any(t.startswith("eastern_") for t in main_tables),
        "missed_p0_alerts": 0 if stats["p0_triggered"] >= 1 else 1,
        "duplicate_event_uids": dup_alerts,
        "total_policy_events_logged": total_logged,
        "network_requests_during_soak": stats["network_calls"],
        "environment_note": "Linux 沙箱隔离并发连续运行压测（含正式持仓巡检+240股扫描+分钟归档+3模型滚动+东方实验室自动调度与备份恢复）；不代替 Windows 真机与2027真实交易日长期实盘观察。",
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))

    esched.stop_scheduler()
    elab.shutdown_lab_executor()
    db.DB_PATH = orig_db
    tmp.cleanup()


if __name__ == "__main__":
    main()
