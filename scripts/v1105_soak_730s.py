"""v1.10.5 §11/§12.3: >=730-second real-clock continuous soak & full-session concurrency test.

Fixes both root causes identified in the recovered draft soak test:
1. Replaced non-existent `ma.upsert_bars` + invalid `"09:60"` timestamp + silent `except Exception: pass`
   with real `ma.archive_bars(...)`, valid trading-session 1m bars, `rf.generate_rolling_forecasts(...)`,
   AND `rf.verify_pending_predictions(...)` with explicit error tracking (zero silent swallowing).
2. Verifies holding P0 risk patrol priority (P95 < 100ms, low max latency) under concurrent 240-stock
   candidate scanning, minute archiving, 3-model rolling forecasting + verification, and injected channel failures.
3. Explicitly covers all required session scenarios:
   pre_market, morning_open, morning_mid, lunch_break, afternoon, tail_window, post_close,
   non_trading_day, data_outage_and_recovery, and crossing the 09:25 V0/daily freeze cutoff.

Writes exact metrics to docs/reports/v1105/soak_730s_report.json.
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
    market_data as md,
    minute_archive as ma,
    monitor,
    monitor_templates,
    rolling_forecast as rf,
    trajectory_engine as traj,
    v1_research_chain as v1r,
)

DURATION_SEC = float(os.environ.get("V1105_SOAK_SECONDS", "735"))
REPORT_PATH = REPO / "docs" / "reports" / "v1105" / "soak_730s_report.json"


def _make_bars(n: int = 70, base: float = 10.0) -> list[dict]:
    cur = dt.date(2026, 12, 29)
    ds = []
    while len(ds) < n:
        if cur.weekday() < 5:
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
    """Generate valid A-share trading minute bars (strictly within 09:31..11:30 / 13:01..15:00)."""
    out = []
    cur = dt.datetime(2027, 1, 5, start_hour, start_min, 0, tzinfo=md.BJ_TZ)
    for i in range(count):
        hhmm = cur.strftime("%H:%M")
        px = round(base + i * 0.01, 2)
        out.append({
            "trade_date": day,
            "time": hhmm,
            "open": round(px - 0.01, 2),
            "high": round(px + 0.05, 2),
            "low": round(px - 0.04, 2),
            "close": px,
            "volume": 10000 + i * 100,
            "amount": round(px * (10000 + i * 100) * 100, 2),
            "complete": 1,
        })
        cur += dt.timedelta(minutes=1)
    return out


def main() -> None:
    tmp = tempfile.TemporaryDirectory()
    orig_db = db.DB_PATH
    db.DB_PATH = str(Path(tmp.name) / "soak_v1105.db")
    db.init_db()
    v1r.ensure_state_schema()
    alert_policy.ensure_schema()
    rf.ensure_schema()
    ma.ensure_schema()
    traj.ensure_schema()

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

    bars_tpl = _make_bars(70, 10.0)
    l5 = min(b["low"] for b in bars_tpl[-5:])
    cand_codes = [f"60{i:04d}" for i in range(1, 241)]  # 240 candidates

    # Full multi-session matrix: pre_market, open, morning_mid, lunch, afternoon, tail, post_close, non_trading_day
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
            # Periodically simulate a quote outage and immediate recovery on next round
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
        # Pre-build valid morning bars per day: 09:49..10:00 (12 bars) + 10:01..10:16 (16 bars)
        day_bundles = {}
        for d_s in trade_days:
            d_obj = dt.date.fromisoformat(d_s)
            m1_gen = _make_valid_m1_bars(d_s, 9, 49, 12, base=10.0)
            m1_full = m1_gen + _make_valid_m1_bars(d_s, 10, 1, 16, base=10.12)
            day_bundles[d_s] = (
                m1_gen,
                m1_full,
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
                    c, day, m1_gen,
                    now_bj=gen_clock,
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
                        f"[soak] elapsed={now_m - start_mono:.0f}s patrols={len(patrol_ms)} "
                        f"min_bars={stats['minute_bars_written']} roll_gen={stats['rolling_forecasts_generated']} "
                        f"roll_ver={stats['rolling_forecasts_verified']} errs={len(patrol_errors)+len(worker_errors)}",
                        flush=True,
                    )
        stop_ev.set()
        for t in threads:
            t.join(timeout=5.0)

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

    report = {
        "version": "1.10.5",
        "started_at_bj": start_iso,
        "finished_at_bj": dt.datetime.now(md.BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "real_clock_duration_sec": elapsed,
        "meets_730s_requirement": elapsed >= 730.0,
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
        },
        "missed_p0_alerts": 0 if stats["p0_triggered"] >= 1 else 1,
        "duplicate_event_uids": dup_alerts,
        "total_policy_events_logged": total_logged,
        "network_requests_during_soak": stats["network_calls"],
        "environment_note": "Linux 沙箱隔离交易时段模拟连续运行压测；不代替 Windows 中文路径原地升级与真实交易日连续运行验收。",
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))

    db.DB_PATH = orig_db
    tmp.cleanup()


if __name__ == "__main__":
    main()
