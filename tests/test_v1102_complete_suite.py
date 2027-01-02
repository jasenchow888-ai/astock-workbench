"""v1.10.2 Complete Relay Acceptance Tests (P0-B, P0-C, P1-A, P1-B, and API integration)."""

import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401 - isolated test root
from tests.test_v171_integration import _asgi_request

import app as main_app
from backend import (
    db,
    holding_observations as ho,
    ledger,
    market_data as md,
    minute_archive as ma,
    minute_study as ms,
    portfolio_risk as pr,
    rolling_forecast as rf,
    trade_replay as tr,
    v1_research_chain as v1r,
)


def _make_daily_bars(n: int = 75, start_price: float = 10.0, *, break_l5: bool = False):
    bars = []
    d = dt.date(2026, 8, 3)
    px = start_price
    while len(bars) < n:
        if d.weekday() < 5:
            # Gentle rising trend with small pullback on last 3 days
            if len(bars) < n - 3:
                px = round(px + 0.04, 2)
            elif len(bars) == n - 1 and break_l5:
                px = round(px - 1.20, 2)
            else:
                px = round(px - 0.02, 2)
            o = round(px - 0.02, 2)
            h = round(px + 0.12, 2)
            l = round(max(0.5, px - 0.08), 2)
            bars.append({
                "date": d.isoformat(),
                "open": o, "high": h, "low": l, "close": px,
                "volume": 40000, "amount": round(40000 * 100 * px, 2),
                "price_basis": "raw_unadjusted",
                "source": "tencent_day_raw",
                "confirmed_close": True,
            })
        d += dt.timedelta(days=1)
    return bars


def _make_full_day_m1(day: str, base_price: float = 10.0, *, touch_high: float | None = None, touch_low: float | None = None, same_bar_both: bool = False):
    rows = []
    px = base_price
    for idx, t in enumerate(ms.MINUTES):
        delta = 0.01 if (idx % 6 < 3) else -0.01
        o = round(px, 2)
        c = round(max(0.5, o + delta), 2)
        h = round(max(o, c) + 0.03, 2)
        l = round(max(0.5, min(o, c) - 0.03), 2)
        if same_bar_both and idx == 15:
            h = max(h, touch_high or (base_price + 0.5))
            l = min(l, touch_low or (base_price - 0.5))
        else:
            if touch_high is not None and idx == 20:
                h = max(h, touch_high)
            if touch_low is not None and idx == 35:
                l = min(l, touch_low)
        rows.append({
            "time": t, "open": o, "high": h, "low": l, "close": c,
            "volume": 50000, "amount": round(50000 * c, 2),
            "complete": 1, "source": ms.SOURCE, "trade_date": day, "bar_kind": "minute_ohlc",
        })
        px = c
    return rows


class V1102CompleteSuiteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self._tmp.name, "test_v1102.db")
        db.init_db()
        ma.ensure_schema()
        rf.ensure_schema()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_v1_5d_low_causal_features_broken_l5_and_yellow_line_disambiguation(self):
        """P0-B: L5 strictly excludes today; broken L5 excluded; daily MA20 vs intraday VWAP disambiguated; missing vol/amount -> unknown."""
        bars = _make_daily_bars(75, 10.0, break_l5=False)
        next_day = "2026-12-30"
        # Include a same-day uncompleted bar that MUST be excluded when today_quote is passed!
        bars_with_today = bars + [{
            "date": next_day, "open": 12.8, "high": 12.9, "low": 8.00, "close": 12.85, "volume": 1000, "amount": 1285000.0,
        }]
        m1_no_amt = [
            {"time": "09:31", "open": 12.80, "high": 12.85, "low": 12.78, "close": 12.82, "volume": 10000, "amount": None, "complete": 1},
            {"time": "09:32", "open": 12.82, "high": 12.86, "low": 12.80, "close": 12.84, "volume": 10000, "amount": None, "complete": 1},
        ]
        feat = v1r.compute_v1_5d_low_features(
            bars_with_today,
            today_quote={"date": next_day, "time": "09:33:00", "price": 12.84, "low": 12.75},
            m1_bars=m1_no_amt,
        )
        self.assertTrue(feat["ok"])
        # L5 MUST come strictly from completed bars[-5:], NEVER from today's 8.00 bar!
        expected_l5 = min(b["low"] for b in bars[-5:])
        self.assertAlmostEqual(feat["prior_l5"], expected_l5, places=4)
        self.assertEqual(feat["today_low"], 12.75)
        self.assertFalse(feat["broken_l5"])
        # Yellow line disambiguation: MA20 present, intraday VWAP MUST be unknown because amount is None!
        yl = feat["yellow_line_disambiguation"]
        self.assertIsNotNone(yl["daily_ma20"])
        self.assertIsNone(yl["intraday_vwap"])
        self.assertNotEqual(yl["intraday_vwap_status"], "verified")
        # Same-window volume ratio missing when no historical same-window baseline
        self.assertIsNone(feat["same_window_vol_ratio"])
        self.assertIn("same_window_vol_ratio", feat["missing_fields"])

        # Broken L5 MUST be caught by hard exclusion in 4-layer funnel!
        bars_broken = _make_daily_bars(75, 10.0, break_l5=True)
        feat_broken = v1r.compute_v1_5d_low_features(bars_broken)
        self.assertTrue(feat_broken["broken_l5"])
        funnel_broken = v1r.evaluate_v1_5d_low_funnel("600701", "测试股", feat_broken, market_level="green")
        self.assertEqual(funnel_broken["stage_passed"], "excluded_hard")
        self.assertTrue(any(x["key"] == "broken_l5" for x in funnel_broken["hard_exclusions"]))

    def test_02_v1_5d_low_4layer_funnel_6stage_state_machine_and_zero_db_mutation(self):
        """P0-B: Single touch != stabilized; 3-bar + VWAP -> condition_met_obs; RED keeps obs; virtual strategy preserves DB table."""
        # Verify strategies SQLite table still has only original 4 rows while list_strategies exposes virtual research variant!
        with db.get_conn() as c:
            db_ids = {r[0] for r in c.execute("SELECT id FROM strategies").fetchall()}
        self.assertNotIn("v1_5d_low_research", db_ids)
        listed_ids = {s["id"] for s in db.list_strategies()}
        self.assertIn("v1_5d_low_research", listed_ids)

        bars = _make_daily_bars(75, 10.0, break_l5=False)
        day = "2026-12-30"
        l5 = min(b["low"] for b in bars[-5:])
        # Only 1 bar -> MUST NOT claim stabilizing!
        m1_one = [{"time": "09:31", "open": l5 + 0.05, "high": l5 + 0.10, "low": l5 + 0.03, "close": l5 + 0.08, "volume": 10000, "amount": (l5 + 0.08) * 10000, "complete": 1}]
        feat1 = v1r.compute_v1_5d_low_features(bars, today_quote={"date": day, "time": "09:31:00", "price": l5 + 0.08}, m1_bars=m1_one)
        st1 = v1r.evaluate_signal_state_machine(feat1, m1_one, market_level="green")
        self.assertEqual(st1["stage"], "pullback")
        self.assertFalse(st1["formal_allowed"])

        # 3 completed same-session bars with non-lower lows & reclaiming VWAP under RED market -> condition_met_obs + red_countertrend!
        m1_three = [
            {"time": "09:31", "open": l5 + 0.06, "high": l5 + 0.09, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1},
            {"time": "09:32", "open": l5 + 0.04, "high": l5 + 0.10, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1},
            {"time": "09:33", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1},
        ]
        feat3 = v1r.compute_v1_5d_low_features(bars, today_quote={"date": day, "time": "09:33:00", "price": l5 + 0.12}, m1_bars=m1_three)
        st_red = v1r.evaluate_signal_state_machine(feat3, m1_three, market_level="red", prior_stage="pullback")
        self.assertEqual(st_red["stage"], "condition_met_obs")
        self.assertTrue(st_red["red_countertrend"])
        self.assertFalse(st_red["formal_allowed"])
        self.assertTrue(st_red["observation_active"])
        self.assertTrue(st_red["can_escalate"])

        # Re-arming after voided MUST be allowed when fresh valid setup appears; P0-3 requires independent final_audit for formal_allowed!
        st_rearm_no_audit = v1r.evaluate_signal_state_machine(feat3, m1_three, market_level="green", prior_stage="voided")
        self.assertTrue(st_rearm_no_audit["can_escalate"])
        self.assertFalse(st_rearm_no_audit["formal_allowed"])
        st_rearm_audited = v1r.evaluate_signal_state_machine(
            feat3, m1_three, market_level="green", prior_stage="voided",
            final_audit={"formal_allowed": True, "formal_executable": True},
        )
        self.assertTrue(st_rearm_audited["can_escalate"])
        self.assertTrue(st_rearm_audited["formal_allowed"])

    def test_03_holding_conditional_outlook_and_multi_scenario_add_preview(self):
        """P0-C: Holding outlook separates bid1/last, keeps lots immutable; multi-scenario 0/+100/+200/+300 rejects <= hard stop."""
        db.save_settings({"account": {"total_asset": 20000.0, "max_risk_yuan": 300.0, "ledger_complete": True}})
        db.create_trade({
            "code": "600701", "name": "测试持仓", "shares": 200, "buy_price": 10.00,
            "buy_date": "2026-12-28", "hard_stop": 9.30, "soft_stop": 9.55, "target_price": 11.20,
        })
        outlook = ho.holding_conditional_outlook(
            "600701",
            quote={"price": 10.18, "bid1": 10.17, "ask1": 10.18, "high": 10.35, "low": 9.95, "time": "10:15:00"},
            day="2026-12-30",
        )
        self.assertTrue(outlook["ok"])
        self.assertTrue(outlook["has_position"])
        self.assertTrue(outlook["observation_only"])
        self.assertEqual(outlook["aggregate"]["total_shares"], 200)
        self.assertEqual(outlook["lots"][0]["est_price_basis"], "bid1")
        self.assertGreater(outlook["aggregate"]["breakeven"], 10.00)
        # Opt-in alerts MUST remain OFF by default!
        self.assertFalse(outlook["opt_in_alerts"]["holding_exit_observation"])
        self.assertFalse(outlook["opt_in_alerts"]["holding_add_observation"])

        # Multi-scenario +100 / +200 / +300 comparison
        sc = pr.add_scenarios_preview("600701", price=10.10, hard_stop=9.50, quantities=(100, 200, 300), day="2026-12-30")
        self.assertFalse(sc["executable"])
        self.assertEqual(len(sc["scenarios"]), 3)
        self.assertEqual(sc["baseline_no_add"]["total"], 200)
        self.assertEqual([x["after_total"] for x in sc["scenarios"]], [300, 400, 500])

        # Price <= existing hard_stop (9.30) MUST be flagged as blocked ("不以摊薄为理由")!
        sc_bad = pr.add_scenarios_preview("600701", price=9.20, hard_stop=8.80, quantities=(100,), day="2026-12-30")
        self.assertFalse(sc_bad["scenarios"][0]["constraints_passed"])
        self.assertTrue(any("硬保护" in r for r in sc_bad["scenarios"][0]["reasons"]))

    def test_04_streaming_partitioned_minute_study_60m_and_barrier_path(self):
        """P1-A: Streaming multi-batch study + P50/P90/P95/rel_mae/0.5% hit + 60m + causal barrier first-hit."""
        # Barrier first-hit tests
        day = "2026-12-28"
        b_up = _make_full_day_m1(day, 10.0, touch_high=10.50, touch_low=9.40)
        self.assertEqual(ms.evaluate_barrier_path(b_up, 10.45, 9.45)["outcome"], "hit_upper_first")
        b_same = _make_full_day_m1(day, 10.0, touch_high=10.50, touch_low=9.40, same_bar_both=True)
        self.assertEqual(ms.evaluate_barrier_path(b_same, 10.45, 9.45)["outcome"], "both_same_bar_unknown")

        # Build 52 complete trading days across 2 stocks in SQLite & run streaming study with batch_size=1 + include_60m=True!
        dates = []
        cur = dt.date(2026, 9, 1)
        while len(dates) < 52:
            if cur.weekday() < 5:
                dates.append(cur.isoformat())
            cur += dt.timedelta(days=1)

        with db.get_conn() as c:
            for code_idx, code in enumerate(("600701", "600702")):
                for d_idx, d_str in enumerate(dates):
                    bars = _make_full_day_m1(d_str, 10.0 + code_idx + d_idx * 0.02)
                    c.executemany(
                        """INSERT OR REPLACE INTO minute_bars
                           (code,trade_date,minute_time,open,high,low,close,volume,amount,complete,source,bar_kind,saved_at)
                           VALUES (?,?,?,?,?,?,?,?,?,1,?,'minute_ohlc','2026-12-30')""",
                        [(code, d_str, b["time"], b["open"], b["high"], b["low"], b["close"], b["volume"], b["amount"], ms.SOURCE) for b in bars],
                    )
            c.row_factory = sqlite3.Row
            res = ms.stream_partitioned_study(c, dates[0], dates[-1], ["600701", "600702"], batch_size=1, include_60m=True)

        self.assertTrue(res["streaming_partitioned"])
        self.assertEqual(res["batches"], 2)
        self.assertEqual(res["status"], "retrospective_holdout")
        self.assertEqual(res["accepted_stock_days"], 104)
        self.assertIn("60", res["horizons"])
        h5_rows = res["horizons"]["5"]["results"]
        self.assertTrue(len(h5_rows) > 0)
        sample_m = h5_rows[0]
        for k in ("rel_mae_pct", "p50_abs_err", "p90_abs_err", "p95_abs_err", "hit_rel_05pct", "lifecycle_status"):
            self.assertIn(k, sample_m)
        self.assertEqual(next(x["lifecycle_status"] for x in h5_rows if x["model"] == "persistence"), "baseline")
        self.assertEqual(next(x["lifecycle_status"] for x in h5_rows if x["model"] == "ridge"), "candidate")

    def test_05_trade_replay_p1b_mfe_mae_causal_peak_windows_and_exit_rules(self):
        """P1-B: MFE/MAE, causal opening first-wave local peak, 10:00 window, first-hit barrier, and causal exit-rule simulation."""
        cfg = db.get_settings()["account"]
        qty = 200
        buy_px_c = ledger.cents(10.00)
        buy_fee_c = ledger.fee(buy_px_c * qty, False, cfg)
        cost_c = buy_px_c * qty + buy_fee_c
        sell_px_c = ledger.cents(9.80)
        sell_gross_c = sell_px_c * qty
        realized_c = sell_gross_c - ledger.fee(sell_gross_c, True, cfg) - cost_c

        row = {
            "code": "600701", "buy_day": "2026-12-22", "sell_day": "2026-12-23", "sell_clock": "09:40:00",
            "qty": qty, "cost": cost_c, "realized": realized_c,
            "buy_price": buy_px_c, "sell_price": sell_px_c, "buy_id": 1, "sell_id": 2, "fee_basis": "verified",
        }
        days = ["2026-12-23", "2026-12-24", "2026-12-25"]
        day_bars = {
            "2026-12-23": _make_full_day_m1("2026-12-23", 9.85, touch_high=10.15),
            "2026-12-24": _make_full_day_m1("2026-12-24", 10.05, touch_high=10.30),
            "2026-12-25": _make_full_day_m1("2026-12-25", 10.10, touch_high=10.35),
        }
        rep = tr.replay_allocation(row, days, day_bars, cfg, hard_stop=9.25, slippage_yuan=0.01)
        self.assertEqual(rep["status"], "complete")
        self.assertIsNotNone(rep["mfe_net_estimate"])
        self.assertIsNotNone(rep["mae_net_estimate"])
        self.assertEqual(rep["first_barrier_outcome"], "hit_breakeven_first")
        self.assertIn("hold_t1_close", rep["rule_simulations"])
        self.assertIn("stop_or_breakeven_limit_t3", rep["rule_simulations"])
        self.assertIn("morning_first_60m", rep["days"][0]["window_touches"])
        self.assertIn("ten_oclock_window", rep["days"][0]["window_touches"])
        self.assertIn("afternoon_tail", rep["days"][0]["window_touches"])
        self.assertIsNotNone(rep["days"][0]["first_wave_local_peak"])

    def test_06_new_apis_end_to_end(self):
        """End-to-end ASGI checks for /api/v1-research/signal-state, /api/portfolio/holding-outlook, /api/portfolio/add-scenarios."""
        db.save_settings({"account": {"total_asset": 20000.0, "max_risk_yuan": 300.0, "ledger_complete": True}})
        db.create_trade({
            "code": "600701", "name": "测试股", "shares": 200, "buy_price": 10.00,
            "buy_date": "2026-12-28", "hard_stop": 9.30, "soft_stop": 9.55, "target_price": 11.20,
        })
        bars = _make_daily_bars(75, 10.0, break_l5=False)
        with patch.object(md, "load_stock_bars", return_value=(bars, False)):
            st1, b1 = _asgi_request(main_app.app, "GET", "/api/v1-research/signal-state/600701")
            self.assertEqual(st1, 200)
            self.assertTrue(b1["features"]["ok"])
            self.assertIn("stage", b1["signal_state"])

            st2, b2 = _asgi_request(main_app.app, "GET", "/api/portfolio/holding-outlook/600701")
            self.assertEqual(st2, 200)
            self.assertTrue(b2["ok"])
            self.assertEqual(b2["aggregate"]["total_shares"], 200)

        st3, b3 = _asgi_request(main_app.app, "POST", "/api/portfolio/add-scenarios", {
            "code": "600701", "price": 10.10, "hard_stop": 9.50, "quantities": [100, 200, 300],
        })
        self.assertEqual(st3, 200)
        self.assertEqual(len(b3["scenarios"]), 3)


if __name__ == "__main__":
    unittest.main()
