"""v1.10.4.8 Quant Integrity Hotfix — Adversarial Counter-Example Verification Suite.

Targets EVERY concrete audit defect identified in the v1.10.4.7 GPT audit:
  1. Strict CN trading calendar mapping (gaps/suspensions never shift T+1/T+3 or L5; parity verified).
  2. Realtime L5 anchored to real signal trading date, exact L5 touch (d5_pct==0.0 != 99.0),
     strict raw price_basis & source provenance + ex-div warning -> insufficient_evidence.
  3. Executable trade simulation: real T+3 limit-down carryover / unsettled_exit, strict <100-share
     budget rejection (equal_capital_10k & unified equal_risk_150), same-day paired A vs B test.
  4. Minute archive valid-day protocol: exact 240 canonical session minutes, off-session/demo/future
     exclusion, mandatory pre-recorded target pool, single-stock excluded from protocol_valid_trading_days,
     strictly disjoint exploration (30d) vs holdout (50d), and scanner backfill on invalid m1 bars.
  5. Rolling minute leaderboard: immutable frozen cutoff_ab_type (zero post-hoc mutation!), legacy
     missing-cutoff rows isolated, forward_2027 excludes 2026, 4-tuple denominator isolation,
     comparable 3-model event intersection, and 95% CI significance gating.
  6. Accuracy summary API: minute uncalibrated ref band never populates cov80_pct/width80_yuan,
     window_days=0 is never truncated to 60, honest filter_support, unified 3-class flat threshold,
     strictly causal pre-2026 majority baseline, storage.VERSION == '1.8.0', and v1.10.4.7 preserved.
"""

import datetime as dt
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tests import test_v172_regression as _base  # noqa: F401
from tests.test_v171_integration import _asgi_request

import app as main_app
from backend import (
    db,
    ledger,
    minute_archive as ma,
    model_inference as mi,
    rolling_forecast as rf,
    storage,
    v1_research_chain as v1r,
)
from backend.version import APP_VERSION

REPO = Path(__file__).resolve().parents[1]


def _cal_days_ending(end_date: str, n: int) -> list[str]:
    out = []
    cur = dt.date.fromisoformat(end_date)
    while len(out) < n:
        if ledger.trading(cur.isoformat()):
            out.append(cur.isoformat())
        cur -= dt.timedelta(days=1)
    out.reverse()
    return out


def _make_clean_uptrend_bars(end_date: str = "2026-12-29", n: int = 75, *, basis="raw_unadjusted", source="tencent_day_raw") -> list[dict]:
    days = _cal_days_ending(end_date, n)
    bars = []
    for i, d in enumerate(days):
        if i < 20:
            p, vol = 10.0 + i * 0.12, 130000
        elif i < 35:
            p = 12.4 - (i - 20) * 0.04 if i < 26 else 12.16 + (i - 26) * 0.18
            vol = 110000 if i < 26 else 155000
        elif i < n - 8:
            p, vol = 13.78 + (i - 35) * 0.095, 165000
        elif i < n - 5:
            p, vol = 17.50 + (i - (n - 8)) * 0.25, 180000
        else:
            step = i - (n - 5)
            p, vol = 16.65 - step * 0.05, 90000
        p = round(p, 2)
        bar = {
            "date": d,
            "open": round(p * 0.998, 2),
            "high": round(p * 1.022, 2),
            "low": round(p * 0.994, 2),
            "close": p,
            "volume": vol,
            "amount": round(vol * p, 2),
            "confirmed_close": True,
        }
        if basis is not None:
            bar["price_basis"] = basis
        if source is not None:
            bar["source"] = source
        bars.append(bar)
    return bars


class TestV11048QuantIntegrity(unittest.TestCase):
    def setUp(self):
        self._orig_db = db.DB_PATH
        self._td = tempfile.TemporaryDirectory()
        db.DB_PATH = str(Path(self._td.name) / "v11048_test.db")
        db.init_db()
        rf._BOARD_CACHE.clear()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        rf._BOARD_CACHE.clear()
        self._td.cleanup()

    # ---------- Item 1 & 7: Report Integrity, Version & Preservation ----------
    def test_01_version_storage_and_report_preservation(self):
        self.assertIn(APP_VERSION, ("1.10.4.8", "1.10.4.9", "1.10.5", "1.10.6", "1.10.6.1"))
        self.assertEqual(storage.VERSION, "1.8.0")
        p47 = REPO / "docs" / "reports" / "v11047" / "v11047_ab_and_precision_study.json"
        p48 = REPO / "docs" / "reports" / "v11048" / "v11048_ab_and_precision_study.json"
        self.assertTrue(p47.is_file(), "v1.10.4.7 archived report MUST remain untouched!")
        self.assertTrue(p48.is_file(), "v1.10.4.8 calendar-strict report MUST exist!")
        d48 = json.loads(p48.read_text(encoding="utf-8"))
        self.assertEqual(d48["version"], "v1.10.4.8")
        self.assertIn("2026", d48["cohort_disclosure"])
        self.assertIn("非首次未揭封", d48["cohort_disclosure"])
        self.assertTrue(d48["parity_verification"]["feature_parity_ok"])
        self.assertTrue(d48["parity_verification"]["ab_parity_ok"])
        self.assertEqual(d48["parity_verification"]["ab_parity_rate_pct"], 100.0)
        self.assertEqual(d48["ab_dual_type_study"]["unified_risk_budget_yuan"], 150.0)
        # Ensure per-trade scope disclaimer and NO fake portfolio max drawdown field
        g_a = d48["ab_dual_type_study"]["groups"]["type_a_uptrend_pullback"]["200_shares"]
        self.assertEqual(g_a["statistics_scope"], "per_trade_unconstrained_no_portfolio_cash_simulation")
        self.assertNotIn("approx_max_drawdown_pct", g_a)
        # Ensure direct A vs B paired test exists
        pt = d48["ab_dual_type_study"]["paired_group_tests"]["200_shares"]["type_a_vs_type_b"]
        self.assertGreater(pt["matched_days"], 50)
        self.assertIn("perm_p_value", pt)
        # Ensure strictly causal pre-2026 majority baseline & unified flat threshold
        t1 = d48["daily_precision_breakdown"]["T+1_close"]
        self.assertEqual(t1["causal_direction_baselines"]["historical_majority_class"]["trained_on"], "pre_2026_verified_2021_2025")
        self.assertEqual(t1["overall"]["ridge"]["three_class"]["threshold_symmetry"], "identical_for_actual_and_predicted")

    # ---------- Item 2: Realtime L5 Calendar Anchor, d5_pct==0.0, Strict Price Basis ----------
    def test_02_l5_anchored_to_real_signal_date_catches_missing_recent_days(self):
        # Local bars end on 2026-12-25, but realtime quote is on 2026-12-30 (missing 2026-12-28 & 2026-12-29!)
        bars_stale = _make_clean_uptrend_bars(end_date="2026-12-25", n=75)
        now_bj = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=v1r.BJ_TZ)
        quote = {"time": "20261230101430", "price": 16.50, "low": 16.40, "open": 16.45, "prev_close": 16.45}
        feat = v1r.compute_v1_5d_low_features(bars_stale, today_quote=quote, now_bj=now_bj)
        self.assertTrue(feat["ok"])
        self.assertEqual(feat["signal_date"], "2026-12-30")
        self.assertFalse(feat["l5_calendar_complete"], "Missing recent trading days MUST fail L5 calendar completeness!")
        self.assertIn("2026-12-29", feat["l5_calendar_missing_dates"])
        self.assertEqual(feat["ab_classification"]["ab_type"], "insufficient_evidence")

    def test_03_exact_l5_touch_d5_pct_zero_not_treated_as_99(self):
        bars = _make_clean_uptrend_bars(end_date="2026-12-29", n=75)
        l5_val = min(b["low"] for b in bars[-5:])
        now_bj = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=v1r.BJ_TZ)
        quote = {"time": "20261230101430", "price": l5_val, "low": l5_val, "open": l5_val + 0.05, "prev_close": bars[-1]["close"]}
        feat = v1r.compute_v1_5d_low_features(bars, today_quote=quote, now_bj=now_bj)
        self.assertTrue(feat["ok"])
        self.assertEqual(feat["d5_pct"], 0.0)
        self.assertFalse(feat["broken_l5"])
        self.assertEqual(feat["ab_classification"]["ab_type"], "type_a_uptrend_pullback", "Exact L5 touch (0.0%) MUST NOT fall into 99.0% outside_watch_zone!")
        res = v1r.process_and_dispatch_v1_research_signal("600519", "Test", bars, [], quote, now_bj=now_bj)
        self.assertTrue(res["ok"])
        self.assertNotEqual(res.get("reason"), "outside_watch_zone")

    def test_04_unverified_basis_source_qfq_and_exdiv_return_insufficient_evidence(self):
        now_bj = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=v1r.BJ_TZ)
        for label, basis, src in [
            ("missing_basis", None, "tencent_day_raw"),
            ("unknown_source", "raw_unadjusted", "unknown"),
            ("empty_source", "raw_unadjusted", ""),
            ("uniform_qfq", "qfq", "tencent_qfq"),
        ]:
            bars = _make_clean_uptrend_bars(end_date="2026-12-29", n=75, basis=basis, source=src)
            l5_val = min(b["low"] for b in bars[-5:])
            quote = {"time": "20261230101430", "price": l5_val + 0.05, "low": l5_val, "open": l5_val + 0.05, "prev_close": bars[-1]["close"]}
            feat = v1r.compute_v1_5d_low_features(bars, today_quote=quote, now_bj=now_bj)
            self.assertFalse(feat["raw_price_verified"], f"{label} MUST NOT be raw_price_verified!")
            self.assertEqual(feat["ab_classification"]["ab_type"], "insufficient_evidence", f"{label} MUST yield insufficient_evidence!")

        # Ex-dividend / corporate action sharp overnight gap (-15% valid OHLC) -> insufficient_evidence
        bars_ex = _make_clean_uptrend_bars(end_date="2026-12-29", n=75)
        ex_p = round(bars_ex[-3]["close"] * 0.85, 2)
        bars_ex[-2]["open"] = ex_p
        bars_ex[-2]["low"] = round(ex_p * 0.99, 2)
        bars_ex[-2]["high"] = round(ex_p * 1.01, 2)
        bars_ex[-2]["close"] = ex_p
        l5_val = min(b["low"] for b in bars_ex[-5:])
        quote = {"time": "20261230101430", "price": l5_val + 0.05, "low": l5_val, "open": l5_val + 0.05, "prev_close": bars_ex[-1]["close"]}
        feat_ex = v1r.compute_v1_5d_low_features(bars_ex, today_quote=quote, now_bj=now_bj)
        self.assertTrue(feat_ex["corporate_action_warning"])
        self.assertEqual(feat_ex["ab_classification"]["ab_type"], "insufficient_evidence")

    # ---------- Item 3: Executable Backtest Report Contract (pandas unit tests in test_v11048_backtest_quantlab.py) ----------
    def test_05_backtest_report_carryover_budget_rejection_and_paired_test_contract(self):
        d48 = json.loads((REPO / "docs" / "reports" / "v11048" / "v11048_ab_and_precision_study.json").read_text(encoding="utf-8"))
        ab = d48["ab_dual_type_study"]
        self.assertEqual(ab["unified_risk_budget_yuan"], 150.0)
        self.assertEqual(ab["equal_capital_budget_yuan"], 10000.0)
        ctrl = ab["groups"]["market_control_same_day"]
        # Real limit-down carryover and unsettled exits MUST be tracked & non-zero on full 474-stock 2026 panel
        self.assertGreater(ctrl["200_shares"]["limit_down_carry_events"], 0)
        self.assertGreater(ctrl["200_shares"]["unsettled_exit_count"], 0)
        # Budget rejection (<100 shares) MUST reject expensive stocks instead of forcing 100 shares
        self.assertGreater(ctrl["equal_risk_150"]["untradable_budget_n"], 1000)
        # Direct same-day paired tests MUST exist for every sizing mode
        for sm in ("100_shares", "200_shares", "300_shares", "equal_capital_10k", "equal_risk_150"):
            pt = ab["paired_group_tests"][sm]["type_a_vs_type_b"]
            self.assertGreater(pt["matched_days"], 100)
            self.assertIsNotNone(pt["ci95_pct"])
            self.assertIsNotNone(pt["perm_p_value"])

    # ---------- Item 4: Minute Archive Valid-Day Protocol & Disjoint Phases ----------
    def test_06_minute_archive_strict_240_prerecorded_target_and_disjoint_phases(self):
        ma.ensure_schema()
        mins_240 = list(ma._TRADING_MINUTES_240)
        self.assertEqual(len(mins_240), 240)

        # Day 1: Single stock with 240 canonical bars, NO minute_monitor_windows -> NOT protocol_valid!
        # Day 2: 3 stocks with minute_monitor_windows, but off-session '12:00' + 'demo' source -> NOT protocol_valid!
        # Days 3..37 (35 trading days): 3 stocks pre-recorded in minute_monitor_windows & all 240 canonical bars
        #   -> protocol_valid_trading_days=35, exploration_valid_days=30, holdout_valid_days=5 (strictly disjoint!)
        days_37 = _cal_days_ending("2026-12-30", 37)
        d_single = days_37[0]
        d_bad = days_37[1]
        d_good_35 = days_37[2:]

        with db.get_conn() as c:
            c.executemany(
                "INSERT INTO minute_bars (code, trade_date, minute_time, open, high, low, close, volume, amount, source, complete, bar_kind) VALUES (?,?,?,?,?,?,?,?,?,?,1,'minute_ohlc')",
                [("600519", d_single, m, 10.0, 10.1, 9.9, 10.0, 1000, 10000.0, "tencent") for m in mins_240],
            )
            for cd in ("600519", "000001", "600036"):
                c.execute(
                    "INSERT INTO minute_monitor_windows (code, trade_date, started_hhmm, expected_end_hhmm) VALUES (?,?,?,?)",
                    (cd, d_bad, "09:31", "15:00"),
                )
                bad_mins = mins_240[:-1] + ["12:00"]
                src = "demo" if cd == "600036" else "tencent"
                c.executemany(
                    "INSERT INTO minute_bars (code, trade_date, minute_time, open, high, low, close, volume, amount, source, complete, bar_kind) VALUES (?,?,?,?,?,?,?,?,?,?,1,'minute_ohlc')",
                    [(cd, d_bad, m, 10.0, 10.1, 9.9, 10.0, 1000, 10000.0, src) for m in bad_mins],
                )
            win_rows = []
            bar_rows = []
            for td in d_good_35:
                for cd in ("600519", "000001", "600036"):
                    win_rows.append((cd, td, "09:31", "15:00"))
                    for m in mins_240:
                        bar_rows.append((cd, td, m, 10.0, 10.1, 9.9, 10.0, 1000, 10000.0, "tencent"))
            c.executemany(
                "INSERT INTO minute_monitor_windows (code, trade_date, started_hhmm, expected_end_hhmm) VALUES (?,?,?,?)",
                win_rows,
            )
            c.executemany(
                "INSERT INTO minute_bars (code, trade_date, minute_time, open, high, low, close, volume, amount, source, complete, bar_kind) VALUES (?,?,?,?,?,?,?,?,?,?,1,'minute_ohlc')",
                bar_rows,
            )

        prog = mi.get_forward_progress_summary()
        mp = prog["minute_archive_progress"]
        self.assertEqual(mp["protocol_valid_trading_days"], 35)
        self.assertEqual(mp["exploration_valid_days"], 30, "Exploration phase capped at first 30 valid days!")
        self.assertEqual(mp["holdout_valid_days"], 5, "Holdout phase MUST strictly exclude the first 30 exploration days!")
        self.assertEqual(mp["missing_target_pool_days"], 1)
        self.assertGreater(mp["excluded_invalid_minute_rows"], 0)
        scanner_src = (REPO / "backend" / "intraday_scanner.py").read_text(encoding="utf-8")
        self.assertIn('needs_m1 = (completed_m1_n < 3) or (not bool(stab_ev.get("m1_valid")))', scanner_src)

    # ---------- Item 5: Rolling Minute Leaderboard Causality, Cohort & 4-Tuple Isolation ----------
    def test_07_rolling_leaderboard_causality_cohort_4tuple_and_comparable_pairing(self):
        rf.ensure_schema()
        v1r.ensure_state_schema()
        with db.get_conn() as c:
            # 1) Insert a verified 2027 prediction with frozen cutoff_ab_type = type_a, AND a legacy row with empty cutoff_ab_type
            #    AND a 2026 row (which MUST be excluded from cohort='forward_2027')
            #    AND a second config_fingerprint row (whose denominator MUST stay isolated!)
            rows = [
                # Event E1 (2027-01-05 10:00->10:05): ALL 3 models present (comparable & causally proved!)
                ("p_ewma_1", "600519", "2027-01-05", 5, "intraday_rolling", "ewma_5m@v1@fpA@live", "v1.9.4-rolling-2",
                 "2027-01-05 10:00:10", "10:00", "10:05", 10.0, 0.0, 10.0, 9.9, 10.1, 0.002, "morning", "flat",
                 "ewma_log_return", "live", "fpA", "type_a_uptrend_pullback", "2027-01-05 09:59:30", "snapshot_verified", "verified", 0, 10.05, 0.05, 0.005, 0.05, 1, 0, 0.2),
                ("p_mom_1", "600519", "2027-01-05", 5, "intraday_rolling", "mom_5m@v1@fpA@live", "v1.9.4-rolling-2",
                 "2027-01-05 10:00:10", "10:00", "10:05", 10.0, 0.003, 10.03, 9.93, 10.13, 0.002, "morning", "up",
                 "momentum_reversion", "live", "fpA", "type_a_uptrend_pullback", "2027-01-05 09:59:30", "snapshot_verified", "verified", 0, 10.05, 0.02, 0.002, 0.05, 1, 1, 0.2),
                ("p_kal_1", "600519", "2027-01-05", 5, "intraday_rolling", "kal_5m@v1@fpA@live", "v1.9.4-rolling-2",
                 "2027-01-05 10:00:10", "10:00", "10:05", 10.0, 0.002, 10.02, 9.92, 10.12, 0.002, "morning", "up",
                 "kalman_local_trend", "live", "fpA", "type_a_uptrend_pullback", "2027-01-05 09:59:30", "snapshot_verified", "verified", 0, 10.05, 0.03, 0.003, 0.05, 1, 1, 0.2),
                # Event E2 (2027-01-06 10:10->10:15): ONLY ewma (legacy missing cutoff_ab_type='') -> NOT comparable, NOT in causal type_a!
                ("p_ewma_leg", "600519", "2027-01-06", 5, "intraday_rolling", "ewma_5m@v1@fpA@live", "v1.9.4-rolling-2",
                 "2027-01-06 10:10:10", "10:10", "10:15", 10.0, 0.0, 10.0, 9.9, 10.1, 0.002, "morning", "flat",
                 "ewma_log_return", "live", "fpA", "", "", "", "verified", 0, 10.04, 0.04, 0.004, 0.04, 1, 0, 0.2),
                # Different fingerprint fpB pending row -> MUST NOT inflate fpA's generated_total!
                ("p_ewma_fpB", "600519", "2027-01-06", 5, "intraday_rolling", "ewma_5m@v1@fpB@live", "v1.9.4-rolling-2",
                 "2027-01-06 10:20:10", "10:20", "10:25", 10.0, 0.0, 10.0, 9.9, 10.1, 0.002, "morning", "flat",
                 "ewma_log_return", "live", "fpB", "", "", "", "pending", 0, None, None, None, None, None, None, None),
                # 2026 row -> MUST be excluded from cohort='forward_2027'!
                ("p_ewma_2026", "600519", "2026-12-30", 5, "intraday_rolling", "ewma_5m@v1@fpA@live", "v1.9.4-rolling-2",
                 "2026-12-30 10:00:10", "10:00", "10:05", 10.0, 0.0, 10.0, 9.9, 10.1, 0.002, "morning", "flat",
                 "ewma_log_return", "live", "fpA", "type_a_uptrend_pullback", "2026-12-30 09:59:00", "snapshot_verified", "verified", 0, 10.05, 0.05, 0.005, 0.05, 1, 0, 0.2),
            ]
            c.executemany(
                """INSERT INTO rolling_predictions (
                    pred_id, code, trade_date, horizon_min, tier, model_name, model_version,
                    issued_at, data_cutoff_time, target_time, ref_price, pred_return, pred_price,
                    pred_low, pred_high, ewma_vol, session_bucket, direction,
                    model_family, run_mode, config_fingerprint, cutoff_ab_type, cutoff_ab_ts, cutoff_ab_provenance, status, is_cross_session,
                    actual_price, abs_error, rel_error, baseline_abs_error, in_band, direction_hit, interval_score
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )
            # Mutate v1_research_signal_states AFTER cutoff to type_b for 2027-01-05 and type_a for legacy 2027-01-06!
            c.execute(
                """INSERT INTO v1_research_signal_states
                   (trade_date, code, source, last_stage, last_rank, current_stage, current_rank, ab_type, state_changed_at, updated_at)
                   VALUES ('2027-01-05','600519','dynamic','entry_ready',4,'entry_ready',4,'type_b_post_correction_repair','2027-01-05 14:50:00','2027-01-05 14:50:00')"""
            )
            c.execute(
                """INSERT INTO v1_research_signal_states
                   (trade_date, code, source, last_stage, last_rank, current_stage, current_rank, ab_type, state_changed_at, updated_at)
                   VALUES ('2027-01-06','600519','dynamic','entry_ready',4,'entry_ready',4,'type_a_uptrend_pullback','2027-01-06 14:50:00','2027-01-06 14:50:00')"""
            )

        lb27 = rf.compute_leaderboard(window_days=None, cohort="forward_2027")
        self.assertEqual(lb27["window_days"], "all")
        self.assertEqual(lb27["cohort"], "forward_2027")
        ewma_fpA = next(e for e in lb27["horizons"] if e["horizon_min"] == 5 and e["model_family"] == "ewma_log_return" and e["config_fingerprint"] == "fpA")
        # 2026 row excluded -> only 2 verified samples in 2027 (E1 + E2), NOT 3!
        self.assertEqual(ewma_fpA["verified_samples"], 2)
        # fpB pending row isolated -> fpA generated_total == 2, NOT 3!
        self.assertEqual(ewma_fpA["coverage"]["generated_total"], 2)
        # Causal cutoff_ab_type preserved (type_a=1, NOT mutated to type_b; legacy E2 isolated under unclassified_or_legacy!)
        self.assertEqual(ewma_fpA["by_ab_type"]["type_a_uptrend_pullback"]["n"], 1)
        self.assertNotIn("type_b_post_correction_repair", ewma_fpA["by_ab_type"])
        self.assertEqual(ewma_fpA["by_ab_type"]["unclassified_or_legacy_no_cutoff_ab"]["n"], 1)
        # Comparable 3-model event intersection: ONLY E1 has all 3 models -> paired_events_n == 1!
        self.assertEqual(lb27["comparable_comparison"]["5"]["paired_events_n"], 1)

    # ---------- Item 6: Accuracy Summary API Unit & Filter Integrity ----------
    def test_08_accuracy_summary_minute_units_window_all_and_daily_review(self):
        # 1) Minute accuracy summary with window_days=0 MUST return window_days="all", cov80_pct=None, width80_yuan=None!
        st, body_m = _asgi_request(
            main_app.app,
            "GET",
            "/api/research/accuracy-summary?model_type=minute&horizon=5&window_days=0&cohort=forward_2027",
        )
        self.assertEqual(st, 200)
        self.assertEqual(body_m["window_days"], "all", "window_days=0 MUST NOT be truncated to 60!")
        self.assertFalse(body_m["filter_support"]["price_tier"]["supported"])
        self.assertGreater(len(body_m["rows"]), 0)
        for row in body_m["rows"]:
            self.assertTrue(row["is_uncalibrated_ref_band"])
            self.assertIsNone(row["cov80_pct"], "Uncalibrated minute band MUST NOT populate cov80_pct!")
            self.assertIsNone(row["width80_yuan"], "Percentage band width MUST NOT populate width80_yuan!")
            self.assertIn("ref_band_hit_pct", row)
            self.assertIn("ref_band_width_pct", row)

        # 2) Daily 2026 review uses v1.10.4.8 calendar-strict report with unified 3-class & causal majority baseline
        st2, body_d = _asgi_request(
            main_app.app,
            "GET",
            "/api/research/accuracy-summary?model_type=daily&cohort=review_2026&horizon=T+1_close&price_tier=focus_5_45",
        )
        self.assertEqual(st2, 200)
        self.assertEqual(body_d["study_version"], "v1.10.4.8")
        self.assertEqual(len(body_d["rows"]), 4)
        self.assertEqual(
            body_d["causal_direction_baselines"]["historical_majority_class"]["trained_on"],
            "pre_2026_verified_2021_2025",
        )
        for r in body_d["rows"]:
            self.assertIsNotNone(r["three_class_overall_acc_pct"])
            self.assertIsNotNone(r["balanced_acc_pct"])

        # 3) Both /api/research/v11048-study and archived /api/research/v11047-study serve cleanly
        st48, b48 = _asgi_request(main_app.app, "GET", "/api/research/v11048-study")
        st47, b47 = _asgi_request(main_app.app, "GET", "/api/research/v11047-study")
        self.assertEqual(st48, 200)
        self.assertEqual(st47, 200)
        self.assertEqual(b48["version"], "v1.10.4.8")
        self.assertIn("v1.10.4.7", b47["report_version"])


if __name__ == "__main__":
    unittest.main()
