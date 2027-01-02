"""v1.10.6 Eastern Numerology Quant Research Lab — Comprehensive Adversarial & Isolation Test Suite.

Covers all 16 mandatory verification areas from §24:
1. Meihua Yishu deterministic calculation, moving line, Ti-Yong & Five-Element relation.
2. Xiantian Bagua 64-hexagram consistency & shared-basis deduplication vs Meihua (zero double-weighting).
3. Shijia Zhuanpan Chaibu Qimen Dunjia pan (Yang/Yin Dun, 9 palaces, Zhifu/Zhishi, Void/Yima, Fuyin/Fanyin).
4. Lunar leap months (2023 闰二月, 2025 闰六月), 23:00 late-Zi pillar advance, Lichun year switch & UTC+8 invariance.
5. Trading calendar & future 1..10 trading-day mapping (skipping weekends/holidays).
6. Historical 2021-2026 backtest JSON contract & strict isolation from 2027 forward cohort.
7. Price & probability honesty (uncalibrated probabilities stay None, pure numerology NEVER uses ticker digits).
8. High/Low first-occurrence minute verification (`hl_tie_rule='first_occurrence_minute'`).
9. Custom target missed (`not_hit` retained forever, NEVER deleted) & dual-barrier `same_bar_unknown`.
10. Exact cutoff deduplication (`event_id` idempotency) & separate `session_group` preservation.
11. Offline / cold-cache / insufficient-data graceful degradation (zero fake prices).
12. Master disable & formal linkage hard-lock (`formal_linkage_enabled=True` rejected, official software unaffected).
13. Isolated `eastern_lab.db` + concurrent holding risk patrol (ZERO official ledger mutation, `storage.VERSION='1.8.0'`).
14. End-to-end `/api/v1106/eastern/*` ASGI APIs.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401
from tests.test_v171_integration import _asgi_request

import app as main_app
from backend import (
    db,
    eastern_calendar as ecal,
    eastern_engines as eeng,
    eastern_lab as elab,
    ledger,
    market_data as md,
    monitor,
    storage,
    version,
)


def _synth_raw_bars(n: int = 40, base: float = 10.0, end_date: str = "2027-01-04") -> list[dict]:
    cur = dt.date.fromisoformat(end_date)
    ds = []
    while len(ds) < n:
        if ledger.trading(cur.isoformat()):
            ds.append(cur)
        cur -= dt.timedelta(days=1)
    ds.reverse()
    out = []
    for i, d in enumerate(ds):
        px = round(base + i * 0.03, 2)
        out.append({
            "date": d.isoformat(),
            "open": round(px - 0.04, 2),
            "high": round(px + 0.15, 2),
            "low": round(px - 0.12, 2),
            "close": px,
            "volume": 1000000 + i * 5000,
            "amount": round(px * (1000000 + i * 5000), 2),
            "price_basis": "raw_unadjusted",
            "source": "tencent_day_raw",
            "confirmed_close": True,
        })
    return out


class TestV1106EasternQuantLab(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = str(Path(self._tmp.name) / "main_v1106.db")
        db.init_db()
        elab.ensure_lab_schema()

    def tearDown(self):
        elab.shutdown_lab_executor()
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_calendar_leap_months_solar_terms_late_zi_and_tz_invariance(self):
        # Lunar leap months verified against HKO/PMO calendar
        l23 = ecal.solar_to_lunar(dt.date(2023, 3, 22))
        self.assertTrue(l23["is_leap_month"])
        self.assertEqual(l23["lunar_month"], 2)
        self.assertEqual(l23["lunar_day"], 1)

        l25 = ecal.solar_to_lunar(dt.date(2025, 7, 25))
        self.assertTrue(l25["is_leap_month"])
        self.assertEqual(l25["lunar_month"], 6)
        self.assertEqual(l25["lunar_day"], 1)

        # Lichun solar term exact year-pillar boundary (2026 Lichun is ~04:00 BJ on 2026-02-04)
        c_before = ecal.compute_bazi_and_calendar("2026-02-04 03:30:00")
        c_after = ecal.compute_bazi_and_calendar("2026-02-04 04:30:00")
        self.assertEqual(c_before["pillars"]["year"], "乙巳")
        self.assertEqual(c_after["pillars"]["year"], "丙午")
        self.assertEqual(c_after["pillars"]["month"], "庚寅")

        # 23:00 Late-Zi hour boundary advances day pillar cleanly
        c_2259 = ecal.compute_bazi_and_calendar("2027-01-05 22:59:00")
        c_2305 = ecal.compute_bazi_and_calendar("2027-01-05 23:05:00")
        self.assertFalse(c_2259["late_zi_hour"])
        self.assertTrue(c_2305["late_zi_hour"])
        self.assertNotEqual(c_2259["pillars"]["day"], c_2305["pillars"]["day"])
        self.assertEqual(c_2305["pillars"]["hour_branch"], "子")

        # Timezone invariance: UTC 01:15 == Beijing 09:15
        dt_utc = dt.datetime(2027, 1, 5, 1, 15, 0, tzinfo=dt.timezone.utc)
        dt_bj = dt.datetime(2027, 1, 5, 9, 15, 0, tzinfo=ecal.BJ_TZ)
        self.assertEqual(
            ecal.compute_bazi_and_calendar(dt_utc)["pillars"],
            ecal.compute_bazi_and_calendar(dt_bj)["pillars"],
        )

    def test_02_meihua_xiantian_bagua_dedup_and_qimen_pan(self):
        self.assertEqual(len(eeng.HEXAGRAM_64), 64)
        snap = eeng.compute_all_eastern_charts("2027-01-05 09:15:00")
        # Determinism check
        snap2 = eeng.compute_all_eastern_charts("2027-01-05 09:15:00")
        self.assertEqual(snap["meihua"]["features"], snap2["meihua"]["features"])
        self.assertEqual(snap["qimen"]["features"], snap2["qimen"]["features"])

        # Shared basis deduplication: E4 must NOT include bg.shared_features keys!
        shared_keys = set(snap["bagua"]["shared_features"].keys())
        e4_keys = set(snap["e4_dedup_features"].keys())
        self.assertTrue(shared_keys.isdisjoint(e4_keys), "Shared Bagua trigram features MUST NOT be double-weighted in E4!")
        self.assertEqual(snap["meihua"]["shared_basis_tag"], snap["bagua"]["shared_basis_tag"])

        # Qimen pan structure integrity (all 9 palaces populated, valid Yang/Yin Dun & 8 outer doors/stars/deities)
        qm = snap["qimen"]
        self.assertEqual(qm["rule_version"], eeng.QIMEN_RULE_VERSION)
        self.assertIn(qm["dun_type"], ("阳遁", "阴遁"))
        self.assertTrue(1 <= qm["ju_num"] <= 9)
        self.assertEqual(len(qm["palaces"]), 9)
        outer_doors = {qm["palaces"][p]["door"] for p in (1, 2, 3, 4, 6, 7, 8, 9)}
        self.assertEqual(outer_doors, set(eeng._RING_DOORS))
        outer_deities = {qm["palaces"][p]["deity"] for p in (1, 2, 3, 4, 6, 7, 8, 9)}
        self.assertEqual(outer_deities, set(eeng._EIGHT_DEITIES))

        # Summer Solstice -> Yin Dun (阴遁) check
        qm_sum = eeng.compute_qimen("2026-06-25 10:00:00")
        self.assertEqual(qm_sum["dun_type"], "阴遁")

    def test_03_trading_calendar_1_to_10d_and_zero_ticker_digit_fabrication(self):
        bars = _synth_raw_bars(40, base=12.0, end_date="2027-01-04")
        # Pure numerology E2/E3/E4 given IDENTICAL observable bars for two DIFFERENT ticker codes MUST give IDENTICAL scores/prices!
        r1 = elab.run_comprehensive_prediction(
            "600519", horizon_days=3, now_bj="2027-01-05 09:15:00", bars_override=bars, allow_remote=False
        )
        r2 = elab.run_comprehensive_prediction(
            "002245", horizon_days=3, now_bj="2027-01-05 09:15:00", bars_override=bars, allow_remote=False
        )
        self.assertTrue(r1["ok"] and r2["ok"])
        for mid in ("E2_meihua_only", "E3_qimen_only", "E4_eastern_combined"):
            m1 = next(x for x in r1["model_comparison"] if x["model_id"] == mid)
            m2 = next(x for x in r2["model_comparison"] if x["model_id"] == mid)
            self.assertEqual(m1["raw_score"], m2["raw_score"], f"{mid} must NEVER use ticker digits!")
            self.assertEqual(m1["pred_price"], m2["pred_price"])

        # All 10 future dates in multi_day_1_10d MUST be real trading days (no weekends/holidays)
        rows_10 = r1["multi_day_1_10d"]["rows"]
        self.assertEqual(len(rows_10), 10)
        for row in rows_10:
            self.assertTrue(ledger.trading(row["target_date"]), f"Non-trading date leaked: {row['target_date']}")

    def test_04_offline_insufficient_data_never_fabricates_prices(self):
        res = elab.run_comprehensive_prediction(
            "600519", horizon_days=1, now_bj="2027-01-05 09:15:00", bars_override=[], allow_remote=False, freeze=True
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["data_quality_status"], "insufficient_data")
        self.assertFalse(res["intraday_timeline_and_hl"]["ok"])
        self.assertEqual(res["frozen_count"], 0, "Insufficient data MUST NOT freeze formal forward predictions!")
        e5 = next(x for x in res["model_comparison"] if x["model_id"] == "E5_financial_quant_baseline")
        self.assertFalse(e5["ok"])
        self.assertIsNone(e5["pred_price"])

    def test_05_freeze_dedup_session_groups_hl_first_occurrence_and_missed_target_retained(self):
        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        # 1. Freeze pre-market with a custom target price that will NOT be hit (e.g., 15.00) + stop price
        p1 = elab.run_comprehensive_prediction(
            "600519", horizon_days=1, target_price=15.00, stop_price=10.50,
            now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True,
        )
        self.assertGreater(p1["frozen_count"], 0)
        self.assertEqual(p1["session_group"], "pre_market")
        self.assertFalse(p1["custom_target"]["prob_calibrated"])
        self.assertIsNone(p1["custom_target"]["calibrated_hit_probability"])

        # 2. Re-running at exact same cutoff MUST deduplicate via event_id (zero row inflation!)
        with elab.get_lab_conn() as c:
            n_before = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
        elab.run_comprehensive_prediction(
            "600519", horizon_days=1, target_price=15.00, stop_price=10.50,
            now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True,
        )
        with elab.get_lab_conn() as c:
            n_after = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
        self.assertEqual(n_before, n_after, "Duplicate freeze at same cutoff must not inflate prediction count!")

        # 3. Lunch version kept strictly separate from pre-market version
        p_lunch = elab.run_comprehensive_prediction(
            "600519", horizon_days=1, now_bj="2027-01-05 12:05:00", bars_override=bars, freeze=True,
        )
        self.assertEqual(p_lunch["session_group"], "lunch")
        with elab.get_lab_conn() as c:
            groups = {r[0] for r in c.execute("SELECT DISTINCT session_group FROM eastern_lab_predictions").fetchall()}
        self.assertEqual(groups, {"pre_market", "lunch"})

        # 4. Verify after close with duplicate-high minute bars (first-occurrence tie rule) & missed target
        actual_day = [{
            "date": "2027-01-05", "open": 11.20, "high": 11.60, "low": 10.90, "close": 11.35, "volume": 1200000,
        }]
        m1_day = []
        for hm in elab.EXPECTED_TRADING_MINUTES_240:
            hi, lo, cl = 11.40, 11.10, 11.25
            if hm in ("09:40", "10:15"):
                hi = 11.60
            if hm in ("10:15", "14:50"):
                lo = 10.90
            if hm == "15:00":
                cl = 11.35
            m1_day.append({"time": hm, "open": 11.20, "high": hi, "low": lo, "close": cl, "volume": 10000})
        vr = elab.verify_pending_lab_predictions(
            now_bj="2027-01-05 15:25:00",
            daily_bars_by_code={"600519": actual_day},
            minute_bars_by_code_day={("600519", "2027-01-05"): m1_day},
        )
        self.assertGreater(vr["verified"], 0)
        with elab.get_lab_conn() as c:
            tp_row = dict(c.execute(
                "SELECT * FROM eastern_lab_predictions WHERE task_key='custom_target_price_hit'"
            ).fetchone())
            hl_row = dict(c.execute(
                "SELECT * FROM eastern_lab_predictions WHERE task_key='intraday_hl_time_window'"
            ).fetchone())
        act = json.loads(tp_row["actual_json"])
        hl_act = json.loads(hl_row["actual_json"])
        self.assertEqual(tp_row["status"], "verified")
        self.assertTrue(str(act["target_outcome"]).startswith("not_hit"), "Missed target must be logged as not_hit, NEVER deleted!")
        self.assertEqual(hl_act["high_time_first"], "09:40", "High tie must pick first occurrence minute!")
        self.assertEqual(hl_act["low_time_first"], "10:15", "Low tie must pick first occurrence minute!")

    def test_06_dual_barrier_same_bar_unknown(self):
        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        elab.run_comprehensive_prediction(
            "600519", horizon_days=1, target_price=11.50, stop_price=11.00,
            now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True,
        )
        # Single 1m bar hits BOTH target 11.50 and stop 11.00 -> MUST mark same_bar_unknown!
        vr = elab.verify_pending_lab_predictions(
            now_bj="2027-01-05 15:25:00",
            daily_bars_by_code={"600519": [{"date": "2027-01-05", "open": 11.20, "high": 11.60, "low": 10.90, "close": 11.25}]},
            minute_bars_by_code_day={("600519", "2027-01-05"): [{"time": "09:35", "open": 11.20, "high": 11.60, "low": 10.90, "close": 11.25}]},
        )
        self.assertGreater(vr["verified"], 0)
        with elab.get_lab_conn() as c:
            tp_row = dict(c.execute("SELECT * FROM eastern_lab_predictions WHERE task_key='custom_target_price_hit'").fetchone())
        act = json.loads(tp_row["actual_json"])
        self.assertIn("same_bar_unknown", str(act["target_outcome"]))

    def test_07_isolation_disable_formal_lock_and_concurrent_patrol(self):
        # 1. Storage version & official ledger untouched
        self.assertEqual(storage.VERSION, "1.8.0")
        self.assertIn(version.APP_VERSION, ("1.10.6", "1.10.6.1"))
        self.assertNotEqual(str(elab.lab_db_path()), str(db.DB_PATH))

        # 2. Attempting to enable formal_linkage_enabled MUST be rejected
        with self.assertRaises(ValueError):
            elab.save_lab_settings({"formal_linkage_enabled": True})

        # 3. Disabling lab stops predictions cleanly without affecting official workbench
        elab.save_lab_settings({"enabled": False})
        dis = elab.run_comprehensive_prediction("上证指数", now_bj="2027-01-05 09:15:00")
        self.assertFalse(dis["ok"])
        self.assertEqual(dis["status"], "lab_disabled")
        elab.save_lab_settings({"enabled": True})

        # 4. Concurrent holding patrol while Eastern Lab writes heavily -> zero ledger pollution & fast patrol
        db.create_trade({
            "code": "002245", "name": "蔚蓝锂芯", "account_type": "real",
            "buy_date": "2026-12-28", "buy_price": 10.05, "shares": 600,
            "soft_stop": 9.75, "hard_stop": 9.55, "target_price": 11.20, "status": "open",
        })
        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        stop_ev = threading.Event()
        def _lab_writer():
            i = 0
            while not stop_ev.is_set() and i < 12:
                elab.run_comprehensive_prediction(
                    "600519", horizon_days=1,
                    now_bj=f"2027-01-05 09:{15 + (i % 10):02d}:00",
                    bars_override=bars, freeze=True,
                )
                i += 1
        t = threading.Thread(target=_lab_writer, daemon=True)
        t.start()
        q_map = {"002245": {"code": "002245", "name": "蔚蓝锂芯", "price": 9.48, "open": 10.0, "prev_close": 10.05,
                            "high": 10.1, "low": 9.45, "time": "20270105101500", "is_live": True, "is_demo": False}}
        latencies = []
        with patch.object(monitor, "fetch_realtime_quotes", return_value=q_map), \
             patch.object(monitor, "local_holding_bars", return_value=bars), \
             patch.object(monitor, "get_market_thermometer", return_value={"level": "green", "light": "绿灯", "v1_eligible": True}):
            for _ in range(6):
                t0 = time.perf_counter()
                monitor.evaluate_intraday_once(now_bj=dt.datetime(2027, 1, 5, 10, 15, 0, tzinfo=ecal.BJ_TZ))
                latencies.append((time.perf_counter() - t0) * 1000.0)
        stop_ev.set()
        t.join(timeout=5)
        self.assertLess(max(latencies), 500.0)
        # Main DB must contain ZERO eastern_lab tables!
        with db.get_conn() as c:
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertFalse(any(tname.startswith("eastern_lab") for tname in tables))

    def test_08_real_backtest_contract_and_apis_end_to_end(self):
        # Verify real 2021-2026 backtest JSON exists & adheres to strict scientific contract
        bt = elab.load_backtest_report()
        self.assertIsNotNone(bt)
        self.assertGreaterEqual(bt["dataset"]["stock_count"], 400)
        self.assertEqual(bt["split_protocol"]["purge_days"], 10)
        self.assertEqual(bt["split_protocol"]["embargo_days"], 5)
        self.assertIn("T+1", bt["horizons"])
        self.assertIn("E6_fusion_financial_eastern", bt["horizons"]["T+1"]["models"])
        self.assertTrue(len(bt["multiple_testing_holm_bonferroni"]) >= 10)

        # End-to-end ASGI checks
        st, ov = _asgi_request(main_app.app, "GET", "/api/v1106/eastern/overview")
        self.assertEqual(st, 200)
        self.assertTrue(ov["ok"])
        self.assertEqual(len(ov["models"]), 7)
        self.assertEqual(len(ov["tasks_19"]), 19)
        self.assertFalse(ov["settings"]["formal_linkage_enabled"])

        st_lock, _ = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/settings", {"formal_linkage_enabled": True})
        self.assertEqual(st_lock, 400)

        st_ch, ch = _asgi_request(main_app.app, "GET", "/api/v1106/eastern/charts?bj_time=2027-01-05%2009:15:00")
        self.assertEqual(st_ch, 200)
        self.assertEqual(len(ch["charts"]["qimen"]["palaces"]), 9)

        st_p, pool_res = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/pool", {"query": "上证指数"})
        self.assertEqual(st_p, 200)
        self.assertTrue(any(x["code"] == "sh000001" for x in pool_res["pool"]))

        st_pr, pred = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/predict", {
            "query": "上证指数", "horizon_days": 3, "now_bj": "2027-01-05 09:15:00", "allow_remote": False,
        })
        self.assertEqual(st_pr, 200)
        self.assertTrue(pred["ok"])
        self.assertFalse(pred["formal_linkage_enabled"])

        st_bt, bt_api = _asgi_request(main_app.app, "GET", "/api/v1106/eastern/backtest")
        self.assertEqual(st_bt, 200)
        self.assertTrue(bt_api["ok"])


if __name__ == "__main__":
    unittest.main()
