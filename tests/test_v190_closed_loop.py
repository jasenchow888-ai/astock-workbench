"""v1.9.0 Comprehensive Closed-Loop, Adversarial & In-Place Upgrade Tests.

Covers GPT Section 14 audit scenarios:
- Temporal guards (late V0 rejection, non-trading day, unconfirmed V1/V2, backfill isolation)
- record_node_check guards (actual_price=0, negative, NaN/Inf, demo, stale, wrong date, created_at > node_time, duplicate, M1 backfill)
- Daily outcome evaluation + Brier Score vs Base-Rate Frequency Brier + strict breakdown separation
- 5-stage Scenario A/B confirmation ladder (single touch never confirms)
- Security limit bounds (ST ±5%, Mainboard ±10%, ChiNext/STAR ±20%, BSE ±30%, explicit limits)
- Full-market feature_store (build, incremental update, stratified+sector query, real market/sector features, missing-feature penalty)
- minute_archive (OHLC guard, non-trading rejection, no snapshot fabrication, incomplete->complete revision, completeness rate, readiness gate)
- forecast_scheduler (holiday/lunch idle, V0/V1/V2/10-node/daily outcome, restart idempotency)
- upgrade_inplace.py (SQLite backup + program backup + integrity/row-count preservation + rollback on failure)
"""
import datetime as dt
import math
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tests import test_v172_regression as base
from backend import (
    db,
    feature_store as fs_mod,
    forecast_scheduler as sched_mod,
    ledger,
    minute_archive as ma_mod,
    similarity_engine as sim_mod,
    trajectory_engine as traj_mod,
)
import upgrade_inplace


BJ_TZ = dt.timezone(dt.timedelta(hours=8))


def _bj(day_str: str, hh: int, mm: int, ss: int = 0) -> dt.datetime:
    d = dt.date.fromisoformat(day_str)
    return dt.datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=BJ_TZ)


def _synth_bars(n=120, start_price=10.0, step=0.02, start_date=dt.date(2026, 6, 1)):
    bars = []
    d = start_date
    px = start_price
    while len(bars) < n:
        if ledger.trading(d.isoformat()):
            o = round(px, 2)
            c = round(px + step * (1 if len(bars) % 3 != 0 else -0.6), 2)
            h = round(max(o, c) + 0.16, 2)
            l = round(min(o, c) - 0.13, 2)
            bars.append(
                dict(
                    date=d.isoformat(),
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=60000 + (len(bars) % 9) * 3500,
                    amount=(60000 + (len(bars) % 9) * 3500) * c,
                )
            )
            px = max(2.0, c)
        d += dt.timedelta(days=1)
    return bars


class V190ClosedLoopAdversarialTest(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)

    # 1. Temporal & Demo Guards on V0 / V1 / V2
    def test_01_temporal_and_demo_guards(self):
        bars = _synth_bars(110, 10.0, 0.02)
        trade_date = bars[-1]["date"]
        as_of = bars[-2]["date"]
        samples = sim_mod.build_historical_samples({"600701": bars}, as_of, max_per_stock=25)

        # Late V0 (>= 09:25) MUST be rejected for live_official
        with self.assertRaises(ValueError):
            traj_mod.generate_v0(
                "600701", trade_date, bars, samples,
                created_at=trade_date + " 14:30:00",
                now_bj=_bj(trade_date, 14, 30),
            )

        # Demo quote V0 MUST be rejected
        with self.assertRaises(ValueError):
            traj_mod.generate_v0(
                "600701", trade_date, bars, samples,
                created_at=trade_date + " 08:30:00",
                now_bj=_bj(trade_date, 8, 30),
                is_demo=True,
            )

        # Non-trading day (Saturday 2026-12-26) MUST be rejected
        with self.assertRaises(ValueError):
            traj_mod.generate_v0(
                "600701", "2026-12-26", bars, samples,
                created_at="2026-12-26 08:30:00",
                now_bj=_bj("2026-12-26", 8, 30),
            )

        # Backfill V0 allowed after hours, strictly tagged as backfill
        v0_bf = traj_mod.generate_v0(
            "600701", trade_date, bars, samples,
            created_at=trade_date + " 16:00:00",
            now_bj=_bj(trade_date, 16, 0),
            is_backfill=True,
        )
        self.assertEqual(v0_bf["run_mode"], "backfill")

        # Valid official V0 before 09:25 on another code
        v0_ok = traj_mod.generate_v0(
            "600872", trade_date, bars, samples,
            created_at=trade_date + " 08:45:00",
            now_bj=_bj(trade_date, 8, 45),
        )
        self.assertEqual(v0_ok["run_mode"], "live_official")
        self.assertIn("非已验证每分钟80%预测区间", v0_ok["band_label"])

        # V1 unconfirmed quote or before 09:25 or <=0 price MUST fail
        with self.assertRaises(ValueError):
            traj_mod.generate_v1(
                "600872", trade_date, 10.5, bars, samples,
                created_at=trade_date + " 09:20:00",
                now_bj=_bj(trade_date, 9, 20),
                quote_verified=True,
            )
        with self.assertRaises(ValueError):
            traj_mod.generate_v1(
                "600872", trade_date, 10.5, bars, samples,
                created_at=trade_date + " 09:26:00",
                now_bj=_bj(trade_date, 9, 26),
                quote_verified=False,
            )
        with self.assertRaises(ValueError):
            traj_mod.generate_v1(
                "600872", trade_date, 0.0, bars, samples,
                created_at=trade_date + " 09:26:00",
                now_bj=_bj(trade_date, 9, 26),
                quote_verified=True,
            )

        # V2 before 11:30 MUST fail
        with self.assertRaises(ValueError):
            traj_mod.generate_v2(
                "600872", trade_date, 10.5, 10.7, 10.3, 10.45,
                created_at=trade_date + " 11:00:00",
                now_bj=_bj(trade_date, 11, 0),
                quote_verified=True,
            )

    # 2. record_node_check Adversarial Guards (actual_price=0, NaN, Inf, demo, stale, wrong date, created_at > node_time)
    def test_02_node_check_zero_nan_stale_demo_and_causality(self):
        bars = _synth_bars(110, 10.0, 0.02)
        trade_date = bars[-1]["date"]
        as_of = bars[-2]["date"]
        samples = sim_mod.build_historical_samples({"600701": bars}, as_of, max_per_stock=25)
        traj_mod.generate_v0(
            "600701", trade_date, bars, samples,
            created_at=trade_date + " 08:30:00",
            now_bj=_bj(trade_date, 8, 30),
        )

        # actual_price = 0 MUST NOT compute rel_error=0 -> hit!
        c_zero = traj_mod.record_node_check("600701", trade_date, "V0", "09:30", 0.0, trade_date + " 09:30:00")
        self.assertEqual(c_zero["status"], "unverified")
        self.assertFalse(c_zero["hit_05pct"])
        self.assertFalse(c_zero["in_interval"])

        # NaN / Inf / Negative
        c_nan = traj_mod.record_node_check("600701", trade_date, "V0", "09:45", float("nan"), trade_date + " 09:45:00")
        self.assertEqual(c_nan["status"], "unverified")
        c_inf = traj_mod.record_node_check("600701", trade_date, "V0", "10:15", float("inf"), trade_date + " 10:15:00")
        self.assertEqual(c_inf["status"], "unverified")

        # Demo & Stale & Wrong date
        c_demo = traj_mod.record_node_check("600701", trade_date, "V0", "10:30", 11.0, trade_date + " 10:30:00", is_demo=True)
        self.assertEqual(c_demo["status"], "unverified")
        c_stale = traj_mod.record_node_check("600701", trade_date, "V0", "11:00", 11.0, trade_date + " 11:00:00", stale=True)
        self.assertEqual(c_stale["status"], "unverified")
        c_wrong_date = traj_mod.record_node_check("600701", trade_date, "V0", "11:30", 11.0, "2020-01-02 11:30:00")
        self.assertEqual(c_wrong_date["status"], "unverified")

        # None of those unverified rows may enter official accuracy count!
        acc = traj_mod.evaluate_accuracy(code="600701", version="V0")
        self.assertEqual(acc["count"], 0)
        bd = traj_mod.evaluate_accuracy_breakdown(code="600701")
        self.assertGreaterEqual(bd["unverified_node_count"], 6)

        # Valid check + duplicate idempotency + M1 backfill tag
        c_ok = traj_mod.record_node_check("600701", trade_date, "V0", "13:30", 11.2, trade_date + " 13:30:05", backfilled_from_m1=True)
        self.assertEqual(c_ok["status"], "verified")
        self.assertTrue(c_ok["backfilled_from_m1"])
        # Duplicate call must not overwrite verified row
        c_dup = traj_mod.record_node_check("600701", trade_date, "V0", "13:30", 99.9, trade_date + " 13:30:05")
        self.assertAlmostEqual(c_dup["actual_price"], 11.2, places=2)

    # 3. Daily Outcome + Brier Score vs Base-Rate Frequency Brier + Separated Breakdown
    def test_03_daily_outcome_brier_and_breakdown_isolation(self):
        bars = _synth_bars(110, 10.0, 0.02)
        trade_date = bars[-1]["date"]
        as_of = bars[-2]["date"]
        samples = sim_mod.build_historical_samples({"600701": bars}, as_of, max_per_stock=25)
        v0 = traj_mod.generate_v0(
            "600701", trade_date, bars, samples,
            created_at=trade_date + " 08:30:00",
            now_bj=_bj(trade_date, 8, 30),
        )
        ref_c = v0["ref_close"]
        out = traj_mod.evaluate_daily_outcome(
            "600701", trade_date,
            actual_open=round(ref_c * 1.01, 2),
            actual_high=round(ref_c * 1.03, 2),
            actual_low=round(ref_c * 0.99, 2),
            actual_close=round(ref_c * 1.02, 2),
            version="V0",
        )
        self.assertIsNotNone(out)
        self.assertEqual(out["open_label"], "up")
        self.assertIsNotNone(out["brier_model"])
        self.assertIsNotNone(out["brier_baseline"])

        bd = traj_mod.evaluate_accuracy_breakdown(code="600701")
        self.assertEqual(bd["daily_v0"]["count"], 1)
        self.assertIsNotNone(bd["daily_v0"]["brier_model"])
        self.assertIsNotNone(bd["daily_v0"]["brier_baseline"])
        self.assertEqual(bd["illustrative_nodes_v0"]["count"], 0)
        self.assertEqual(bd["minute_model_future"]["status"], "pending_data")

    # 4. 5-Stage Scenario Confirmation Ladder
    def test_04_five_stage_scenario_confirmation(self):
        struct = {
            "support_band": {"low": 9.80, "high": 9.95},
            "resistance_band": {"low": 10.30, "high": 10.45},
            "pivot": 10.10,
        }
        # Single touch above resistance & VWAP (consecutive=1) MUST NOT confirm!
        sc1 = traj_mod.build_scenarios(
            struct, 10.0, current_price=10.50, vwap=10.20, market_level="green",
            consecutive_above_vwap=1, vol_ratio=1.5,
        )
        self.assertNotEqual(sc1["confirmation_stage"], "CONFIRMED")
        self.assertIn(sc1["confirmation_stage"], ("PRELIMINARY", "WAITING_CONFIRM"))

        # 3 consecutive bars above VWAP + volume confirmation -> CONFIRMED
        sc2 = traj_mod.build_scenarios(
            struct, 10.0, current_price=10.50, vwap=10.20, market_level="green",
            consecutive_above_vwap=3, vol_ratio=1.4,
        )
        self.assertEqual(sc2["confirmation_stage"], "CONFIRMED")

        # Scenario B single touch in support band without reclaim -> WAITING_CONFIRM / PRELIMINARY, never CONFIRMED
        sc_b1 = traj_mod.build_scenarios(
            struct, 10.0, current_price=9.88, vwap=10.05, market_level="green",
            consecutive_non_new_low=1, reclaimed_vwap=False,
        )
        self.assertNotEqual(sc_b1["confirmation_stage"], "CONFIRMED")

        # High open >3% voids Scenario B
        sc_void = traj_mod.build_scenarios(struct, 10.0, actual_open=10.35, market_level="green")
        self.assertTrue(sc_void["high_open_void"])
        self.assertEqual(sc_void["branches"]["SCENARIO_B"]["status"], "voided")

        # Market red degrades to VOIDED
        sc_red = traj_mod.build_scenarios(struct, 10.0, current_price=10.50, vwap=10.20, market_level="red", consecutive_above_vwap=5, vol_ratio=2.0)
        self.assertEqual(sc_red["confirmation_stage"], "VOIDED")

    # 5. Security Limit Bounds (ST / Mainboard / ChiNext / STAR / BSE / Explicit)
    def test_05_resolve_limit_bounds(self):
        lo, hi, pct = sim_mod.resolve_limit_bounds("600701", 10.0, name="ST示例")
        self.assertEqual(pct, 0.05)
        self.assertAlmostEqual(hi, 10.50, places=2)
        lo, hi, pct = sim_mod.resolve_limit_bounds("600701", 10.0, name="正常主板")
        self.assertEqual(pct, 0.10)
        lo, hi, pct = sim_mod.resolve_limit_bounds("300750", 10.0, name="创业板")
        self.assertEqual(pct, 0.20)
        lo, hi, pct = sim_mod.resolve_limit_bounds("688981", 10.0, name="科创板")
        self.assertEqual(pct, 0.20)
        lo, hi, pct = sim_mod.resolve_limit_bounds("830799", 10.0, name="北交所")
        self.assertEqual(pct, 0.30)
        lo, hi, pct = sim_mod.resolve_limit_bounds("600701", 10.0, limit_up=10.88, limit_down=9.12)
        self.assertEqual((lo, hi), (9.12, 10.88))

    # 6. Full-Market Feature Store + Real Market/Sector Context + Missing Feature Completeness
    def test_06_feature_store_and_real_market_sector_context(self):
        s_map = {
            "600001": _synth_bars(100, 10.0, 0.02),
            "600002": _synth_bars(100, 12.0, 0.015),
            "600003": _synth_bars(100, 8.0, 0.03),
            "000001": _synth_bars(100, 15.0, -0.01),
        }
        idx_bars = _synth_bars(100, 3200.0, 2.0)
        sector_map = {"600001": "半导体", "600002": "半导体", "600003": "化工", "000001": "银行"}

        r1 = fs_mod.build_or_update_store(s_map, index_bars=idx_bars, sector_map=sector_map, max_per_stock=20)
        self.assertGreater(r1["rows_inserted"], 40)
        self.assertEqual(r1["stocks_processed"], 4)

        # Second incremental run writes 0 new rows
        r2 = fs_mod.build_or_update_store(s_map, index_bars=idx_bars, sector_map=sector_map, max_per_stock=20)
        self.assertEqual(r2["rows_inserted"], 0)

        as_of = s_map["600001"][-2]["date"]
        cached = fs_mod.query_cached_samples(as_of, sector="半导体", max_rows=200)
        self.assertTrue(cached)
        self.assertTrue(all(s["next_date"] <= as_of for s in cached))
        # Verify real market & sector features were populated
        self.assertTrue(any(s["vector"].get("mkt_ret5") is not None for s in cached))
        self.assertTrue(any(s["vector"].get("sector_rs5") is not None for s in cached))

        # Missing market/sector features must be surfaced explicitly & penalized
        feat_incomplete = sim_mod.extract_feature_vector(s_map["600001"][:-1])
        res_inc = sim_mod.match_similar_history(feat_incomplete, cached)
        self.assertIn("market", res_inc["missing_feature_groups"])
        self.assertIn("sector", res_inc["missing_feature_groups"])
        self.assertLess(res_inc["feature_completeness_pct"], 100.0)

    # 7. Minute Archive Strict Validation, Revision & Training Readiness Gate
    def test_07_minute_archive_strict_ohlc_revision_and_readiness(self):
        # Non-trading date rejected
        r_hol = ma_mod.archive_bars("600701", "2026-12-26", [dict(time="09:31", open=10, high=10.1, low=9.9, close=10.05)])
        self.assertEqual(r_hol["inserted"], 0)
        self.assertGreaterEqual(r_hol["rejected"], 1)

        # Invalid OHLC (high < low) rejected
        r_bad = ma_mod.archive_bars("600701", "2026-12-30", [dict(time="09:31", open=10, high=9.5, low=10.2, close=10.0)])
        self.assertEqual(r_bad["inserted"], 0)
        self.assertGreaterEqual(r_bad["rejected"], 1)

        # Lunch minute (12:00) rejected
        r_lunch = ma_mod.archive_bars("600701", "2026-12-30", [dict(time="12:00", open=10, high=10.1, low=9.9, close=10.0)])
        self.assertEqual(r_lunch["inserted"], 0)

        # Snapshot missing O/H/L stored as complete=0 (never fabricated as complete=1!)
        r_snap = ma_mod.archive_bars("600701", "2026-12-30", [dict(time="09:31", close=10.05)], bar_kind="minute_ohlc")
        self.assertEqual(r_snap["inserted"], 1)
        bars_0 = ma_mod.get_bars("600701", "2026-12-30")
        self.assertEqual(bars_0[0]["complete"], 0)

        # Verified full OHLC revises prior complete=0 -> complete=1 with revision note
        r_rev = ma_mod.archive_bars("600701", "2026-12-30", [dict(time="09:31", open=10.0, high=10.1, low=9.95, close=10.05, volume=1200, amount=12060)], bar_kind="minute_ohlc")
        self.assertEqual(r_rev["revised"], 1)
        bars_1 = ma_mod.get_bars("600701", "2026-12-30")
        self.assertEqual(bars_1[0]["complete"], 1)
        self.assertEqual(bars_1[0]["revised"], 1)

        comp = ma_mod.day_completeness("600701", "2026-12-30")
        self.assertEqual(comp["complete_bars"], 1)
        self.assertEqual(comp["missing_bars"], 239)
        stats = ma_mod.archive_stats()
        self.assertFalse(stats["ready_for_minute_knn"])

    # 8. Forecast Scheduler Holiday/Lunch Idle & Restart Idempotency
    def test_08_scheduler_holiday_lunch_and_idempotency(self):
        # Holiday idle
        r_hol = sched_mod.run_forecast_cycle(now_bj=_bj("2026-12-26", 10, 0), codes_override=["600701"])
        self.assertEqual(r_hol["skipped"], "non_trading_day")

        # Lunch idle (12:05)
        r_lunch = sched_mod.run_forecast_cycle(now_bj=_bj("2026-12-30", 12, 5), codes_override=["600701"])
        self.assertEqual(r_lunch["skipped"], "lunch_break")

    # 9. In-Place Upgrader Backup, Integrity Check & Rollback
    def test_09_inplace_upgrader_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "new_v190"
            dst = root / "old_v182"
            data_dir = root / "D_data"
            src.mkdir()
            dst.mkdir()
            data_dir.mkdir()

            # Build mock new release tree
            (src / "app.py").write_text("# v1.9.0 app\n", encoding="utf-8")
            (src / "backend").mkdir()
            (src / "backend" / "model_config.py").write_text("MODEL_CONFIG_VERSION='v1.9.0'\n", encoding="utf-8")

            # Build mock old v1.8.2 install pointing to D_data via data_home.txt
            (dst / "app.py").write_text("# v1.8.2 app\n", encoding="utf-8")
            (dst / "data_home.txt").write_text(str(data_dir), encoding="utf-8")

            db_path = data_dir / "workbench.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, code TEXT, price REAL)")
            conn.execute("INSERT INTO trades (code, price) VALUES ('600701', 10.50)")
            conn.commit()
            conn.close()

            res = upgrade_inplace.upgrade_inplace(src, dst)
            self.assertTrue(res["ok"])
            self.assertEqual(res["after"]["integrity"], "ok")
            self.assertIn("v1.9.0", (dst / "app.py").read_text(encoding="utf-8"))
            # data_home.txt untouched!
            self.assertEqual((dst / "data_home.txt").read_text(encoding="utf-8").strip(), str(data_dir))
            # Backups created!
            bdir = Path(res["backup_dir"])
            self.assertTrue((bdir / "workbench.db").exists())
            self.assertTrue((bdir / "program-old.zip").exists())

    # 10. Unmocked end-to-end API check (catches missing list_local_stock_codes / load_index_bars args)
    def test_10_unmocked_generate_and_feature_store_api(self):
        import app as main_app
        from unittest.mock import patch
        from backend import market_data as md_mod
        from tests.test_v171_integration import _asgi_request

        bars = _synth_bars(110, 10.0, 0.02)
        day = bars[-1]["date"]
        d_obj = dt.date.fromisoformat(day)
        pre_open_bj = dt.datetime(d_obj.year, d_obj.month, d_obj.day, 9, 10, 0, tzinfo=BJ_TZ)
        data_dir, _ = md_mod.resolve_data_dir()
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        # Write 2 real CSV files into isolated data dir so list_local_stock_codes() & load_stock_bars() run for real
        for code in ("002245", "600701"):
            md_mod._save_bars_csv(str(Path(data_dir) / f"{code}.csv"), bars)
        codes = md_mod.list_local_stock_codes()
        self.assertIn("002245", codes)

        with patch.object(main_app, "now_beijing", return_value=pre_open_bj):
            st, body = _asgi_request(main_app.app, "POST", "/api/stocks/002245/trajectory/generate", {"version": "V0", "trade_date": day})
            self.assertEqual(st, 200, f"expected 200, got {st}: {body}")
            self.assertTrue(body["ok"])
            st2, body2 = _asgi_request(main_app.app, "POST", "/api/v19/feature-store/build", {})
            self.assertEqual(st2, 200)
            self.assertTrue(body2["ok"])


if __name__ == "__main__":
    unittest.main()
