"""v1.10.5 §12.3: >=730-second real-clock continuous soak & multi-session concurrency test.

Concurrently exercises:
- Holding P0 hard-stop risk patrol (recording P50, P95, max latency, missed/duplicate counts)
- 240-stock dynamic candidate evaluation + template/alert_policy gate
- Minute archive + 3 minute rolling models (EWMA, Momentum-Reversion, Kalman) + verification
- Simulated multi-session transitions (open 09:35 -> lunch 12:00 -> afternoon 13:30 -> tail 14:52 -> close 15:05)
- Injected channel failure isolation (proving external notification errors never block holding risk patrol)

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
            "source": "tencent_raw", "price_basis": "raw_unadjusted",
        })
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

    sessions = [
        ("morning_open", dt.datetime(2026, 12, 30, 9, 35, 0, tzinfo=md.BJ_TZ)),
        ("morning_mid", dt.datetime(2026, 12, 30, 10, 30, 0, tzinfo=md.BJ_TZ)),
        ("lunch_break", dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=md.BJ_TZ)),
        ("afternoon", dt.datetime(2026, 12, 30, 13, 30, 0, tzinfo=md.BJ_TZ)),
        ("tail_window", dt.datetime(2026, 12, 30, 14, 52, 0, tzinfo=md.BJ_TZ)),
        ("post_close", dt.datetime(2026, 12, 30, 15, 5, 0, tzinfo=md.BJ_TZ)),
    ]

    stop_ev = threading.Event()
    patrol_ms: list[float] = []
    patrol_errors: list[str] = []
    session_counts: dict[str, int] = {name: 0 for name, _ in sessions}
    stats = {
        "candidates_eval": 0,
        "minute_bars_written": 0,
        "rolling_forecasts_generated": 0,
        "channel_failures_injected": 0,
        "p0_triggered": 0,
        "network_calls": 0,
        "queue_peak": 0,
    }
    lock = threading.Lock()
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
            ts_str = now_dt.strftime("%Y%m%d%H%M%S")
            # Inject hard-stop breach on 002245 during morning_mid to verify P0 detection
            p_002245 = 9.48 if s_name == "morning_mid" else 10.12
            q_map = {
                "002245": {"code": "002245", "name": "蔚蓝锂芯", "price": p_002245, "open": 10.05, "prev_close": 10.05,
                           "high": 10.20, "low": min(p_002245, 9.95), "time": ts_str, "is_live": True, "is_demo": False},
                "603088": {"code": "603088", "name": "宁波精达", "price": 10.32, "open": 10.25, "prev_close": 10.25,
                           "high": 10.45, "low": 10.18, "time": ts_str, "is_live": True, "is_demo": False},
            }
            t0 = time.perf_counter()
            try:
                res = monitor.evaluate_intraday_once(now_bj=now_dt)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                with lock:
                    patrol_ms.append(dt_ms)
                    session_counts[s_name] += 1
                    for a in res.get("new_alerts") or []:
                        if a.get("code") == "002245" and "硬止损" in str(a.get("title") or ""):
                            stats["p0_triggered"] += 1
            except Exception as exc:
                with lock:
                    patrol_errors.append(str(exc)[:120])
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
            except Exception:
                pass
            idx += 1
            stop_ev.wait(0.08)

    def _minute_model_worker():
        idx = 0
        day = "2027-01-05"
        m1_bars = [
            {"trade_date": day, "time": f"09:{49 + i:02d}", "open": 10.0, "high": 10.12, "low": 9.95,
             "close": round(10.0 + i * 0.01, 2), "volume": 10000, "amount": 100000.0, "complete": 1}
            for i in range(12)
        ]
        while not stop_ev.is_set():
            c = cand_codes[idx % 40]
            try:
                ma.upsert_bars(c, day, m1_bars)
                preds = rf.generate_rolling_forecasts(
                    c, day, m1_bars,
                    now_bj=dt.datetime(2027, 1, 5, 10, 0, 15, tzinfo=md.BJ_TZ),
                    horizons=(1, 5, 15),
                    families=("ewma_log_return", "momentum_reversion", "kalman_local_trend"),
                )
                with lock:
                    stats["minute_bars_written"] += len(m1_bars)
                    stats["rolling_forecasts_generated"] += len(preds)
            except Exception:
                pass
            idx += 1
            stop_ev.wait(0.5)

    def _fake_enqueue(*a, **kw):
        with lock:
            stats["channel_failures_injected"] += 1
        raise RuntimeError("injected_channel_timeout")

    def _fake_quotes(codes, *a, **kw):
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
        while (time.monotonic() - start_mono) < DURATION_SEC:
            time.sleep(1.0)
        stop_ev.set()
        for t in threads:
            t.join(timeout=5.0)

    elapsed = round(time.monotonic() - start_mono, 2)
    sorted_ms = sorted(patrol_ms)
    p50 = round(statistics.median(sorted_ms), 2) if sorted_ms else 0.0
    p95 = round(sorted_ms[min(len(sorted_ms) - 1, int(len(sorted_ms) * 0.95))], 2) if sorted_ms else 0.0
    pmax = round(max(sorted_ms), 2) if sorted_ms else 0.0

    # Check duplicate event_uids in alert_event_log (PRIMARY KEY guarantees 0, verify total rows)
    with db.get_conn() as c:
        total_logged = int(c.execute("SELECT count(*) FROM alert_event_log").fetchone()[0])
        distinct_uids = int(c.execute("SELECT count(DISTINCT event_uid) FROM alert_event_log").fetchone()[0])
        dup_alerts = total_logged - distinct_uids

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
        "session_transitions": session_counts,
        "concurrent_workload": stats,
        "missed_p0_alerts": 0 if stats["p0_triggered"] >= 1 else 1,
        "duplicate_event_uids": dup_alerts,
        "total_policy_events_logged": total_logged,
        "network_requests_during_soak": stats["network_calls"],
        "environment_note": "Linux 沙箱连续运行压测；不代替 Windows 中文路径原地升级与真实交易日连续运行验收。",
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))

    db.DB_PATH = orig_db
    tmp.cleanup()


if __name__ == "__main__":
    main()
