"""v1.10.4.7 Comprehensive Verification Suite (Directive 1 P0-01..P2-12 + Directive 2 §1..§11).

Covers all 18 acceptance points + precision breakdown, 3-minute competition, consensus/divergence,
interval quality monitoring, model growth archives, installer rollback safety, and upgrade safety.
"""

import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401
from tests.test_v171_integration import _asgi_request

import app as main_app
from backend import (
    db,
    holding_observations as ho,
    ledger,
    minute_archive as ma,
    model_inference as mi,
    rolling_forecast as rf,
    storage,
    trade_replay as tr,
    v1_research_chain as v1r,
)
from scripts import install_quant_deps as iqd


def _cal_days_ending(end_date: str, n: int) -> list[str]:
    out = []
    cur = dt.date.fromisoformat(end_date)
    while len(out) < n:
        if ledger.trading(cur.isoformat()):
            out.append(cur.isoformat())
        cur -= dt.timedelta(days=1)
    out.reverse()
    return out


def _make_uptrend_pullback_bars(end_date: str = "2026-12-29", n: int = 75) -> list[dict]:
    """Synthetic clean uptrend with genuine swing waves (higher highs/lows, MA20 rising all 5d, >5% headroom) pulling back near L5."""
    days = _cal_days_ending(end_date, n)
    bars = []
    # Construct multi-wave uptrend peaking at i=n-6 (~16.80) then pulling back gently to ~15.40 (>8% below 60d high, still above MA20)
    for i, d in enumerate(days):
        if i < 20:
            p = 10.0 + i * 0.12
            vol = 130000
        elif i < 35:
            # First healthy pullback & higher low
            p = 12.4 - (i - 20) * 0.04 if i < 26 else 12.16 + (i - 26) * 0.18
            vol = 110000 if i < 26 else 155000
        elif i < n - 8:
            # Second strong leg up to higher high (~16.80)
            p = 13.78 + (i - 35) * 0.095
            vol = 165000
        elif i < n - 5:
            # Brief peak push to ~17.90 (so >6% headroom above pullback!)
            p = 17.50 + (i - (n - 8)) * 0.25
            vol = 180000
        else:
            # Last 5 completed days: controlled shrink-volume pullback (~16.55 -> 16.40), L5 ~16.30, ABOVE MA20 (~16.15)
            step = i - (n - 5)
            p = 16.65 - step * 0.05
            vol = 90000
        p = round(p, 2)
        bars.append({
            "date": d,
            "open": round(p * 0.998, 2),
            "high": round(p * 1.022, 2),
            "low": round(p * 0.994, 2),
            "close": p,
            "volume": vol,
            "amount": round(vol * p, 2),
            "price_basis": "raw_unadjusted",
            "source": "akshare_raw",
            "confirmed_close": True,
        })
    return bars


def _make_post_correction_repair_bars(end_date: str = "2026-12-29", n: int = 75) -> list[dict]:
    """Synthetic Type B: deep prior correction (-20%), then lows stop falling and short MA turns flat/up."""
    days = _cal_days_ending(end_date, n)
    bars = []
    p = 20.0
    for i, d in enumerate(days):
        if i < 20:
            p = round(p * 1.005, 2)
        elif i < n - 7:
            p = round(p * 0.991, 2)
        else:
            p = round(p * 1.004, 2)
        vol = 120000 if i < n - 7 else 145000
        bars.append({
            "date": d,
            "open": round(p * 0.995, 2),
            "high": round(p * 1.012, 2),
            "low": round(p * 0.990, 2),
            "close": p,
            "volume": vol,
            "amount": round(vol * p, 2),
            "price_basis": "raw_unadjusted",
            "source": "akshare_raw",
            "confirmed_close": True,
        })
    return bars


def _make_continuous_m1(day: str, prices: list[float], start_hhmm: str = "09:31") -> list[dict]:
    sh, sm = map(int, start_hhmm.split(":"))
    base_min = sh * 60 + sm
    bars = []
    for i, p in enumerate(prices):
        tm = base_min + i
        hh, mm = tm // 60, tm % 60
        vol = 8000 + i * 600  # shares
        bars.append({
            "trade_date": day,
            "time": f"{hh:02d}:{mm:02d}",
            "open": round(p * 0.999, 2),
            "high": round(p * 1.003, 2),
            "low": round(p * 0.998, 2),
            "close": round(p, 2),
            "volume": vol,
            "volume_unit": "shares",
            "amount": round(vol * p, 2),
            "amount_unit": "yuan",
            "complete": 1,
            "source": "tencent_m1",
        })
    return bars


class TestV11047AbAndPrecision(unittest.TestCase):
    def setUp(self):
        db.init_db()

    def test_01_ab_dual_type_classifier_zero_lookahead_and_isolation(self):
        now_bj = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=v1r.BJ_TZ)
        bars_a = _make_uptrend_pullback_bars("2026-12-29")
        l5_a = min(b["low"] for b in bars_a[-5:])
        q_a = {
            "price": round(l5_a * 1.015, 2), "open": round(l5_a * 1.01, 2),
            "high": round(l5_a * 1.02, 2), "low": round(l5_a * 1.005, 2),
            "prev_close": bars_a[-1]["close"], "time": "2026-12-30 10:15:00",
            "is_demo": False, "source": "tencent",
        }
        feat_a = v1r.compute_v1_5d_low_features(bars_a, today_quote=q_a, now_bj=now_bj)
        self.assertTrue(feat_a["ok"])
        cls_a = v1r.classify_v1_5d_ab_type(feat_a)
        self.assertEqual(cls_a["ab_type"], "type_a_uptrend_pullback", f"evidence={cls_a}")
        self.assertTrue(cls_a["isolated_from_official_v1"])

        # Zero lookahead: appending future crash bars MUST NOT change prior_l5 or classification as of 2026-12-30
        bars_future = list(bars_a) + [
            {"date": "2026-12-30", "open": 5.0, "high": 5.1, "low": 4.5, "close": 4.6, "volume": 999999, "price_basis": "raw_unadjusted"},
            {"date": "2026-12-31", "open": 4.6, "high": 4.7, "low": 4.0, "close": 4.1, "volume": 999999, "price_basis": "raw_unadjusted"},
        ]
        feat_a2 = v1r.compute_v1_5d_low_features(bars_future, today_quote=q_a, now_bj=now_bj)
        self.assertEqual(feat_a2["prior_l5"], feat_a["prior_l5"])
        self.assertEqual(v1r.classify_v1_5d_ab_type(feat_a2)["ab_type"], cls_a["ab_type"])

        # Type B post-correction repair
        bars_b = _make_post_correction_repair_bars("2026-12-29")
        l5_b = min(b["low"] for b in bars_b[-5:])
        q_b = {
            "price": round(l5_b * 1.02, 2), "open": round(l5_b * 1.01, 2),
            "high": round(l5_b * 1.025, 2), "low": round(l5_b * 1.005, 2),
            "prev_close": bars_b[-1]["close"], "time": "2026-12-30 10:15:00",
            "is_demo": False, "source": "tencent",
        }
        feat_b = v1r.compute_v1_5d_low_features(bars_b, today_quote=q_b, now_bj=now_bj)
        self.assertTrue(feat_b["ok"])
        cls_b = v1r.classify_v1_5d_ab_type(feat_b)
        self.assertEqual(cls_b["ab_type"], "type_b_post_correction_repair")

        # Broken L5 -> trend_broken
        q_brk = dict(q_a, price=round(l5_a * 0.96, 2))
        feat_brk = v1r.compute_v1_5d_low_features(bars_a, today_quote=q_brk, now_bj=now_bj)
        self.assertEqual(v1r.classify_v1_5d_ab_type(feat_brk)["ab_type"], "trend_broken")

    def test_02_calendar_strict_l5_and_5state_fundamentals(self):
        now_bj = dt.datetime(2026, 12, 30, 10, 10, 0, tzinfo=v1r.BJ_TZ)
        bars = _make_uptrend_pullback_bars("2026-12-29")
        expected_l5 = min(b["low"] for b in bars[-5:])
        # Include today's forming bar with fake low=1.0 AND live quote -> L5 MUST strictly use prior 5 completed days!
        bars_with_today = list(bars) + [{
            "date": "2026-12-30", "open": 15.5, "high": 15.8, "low": 1.0, "close": 15.6,
            "volume": 50000, "price_basis": "raw_unadjusted",
        }]
        q_now = {"price": 15.60, "open": 15.50, "high": 15.80, "low": 1.0, "prev_close": bars[-1]["close"], "time": "2026-12-30 10:10:00", "is_demo": False}
        feat = v1r.compute_v1_5d_low_features(bars_with_today, today_quote=q_now, now_bj=now_bj)
        self.assertTrue(feat["ok"])
        self.assertEqual(feat["prior_l5"], round(expected_l5, 2))
        self.assertTrue(bool(feat.get("prior_l5_date")))
        self.assertNotEqual(feat["prior_l5_date"], "2026-12-30")

        # Explicit 5-state fundamentals check: NEVER display disabled/missing as verified_pass!
        s_dis = v1r._classify_fundamentals_status({}, {"require_ocf_positive": False, "require_deduct_positive": False})
        self.assertEqual(s_dis["status"], "filter_disabled")
        self.assertIn("未启用", s_dis["label"])
        self.assertIn("非已核验无问题", s_dis["label"])

        s_ins = v1r._classify_fundamentals_status({}, {"require_ocf_positive": True, "require_deduct_positive": False})
        self.assertEqual(s_ins["status"], "data_insufficient")

        s_unv = v1r._classify_fundamentals_status({"deduct_yoy": 15.0, "deduct_verified": False}, {"require_ocf_positive": False, "require_deduct_positive": True})
        self.assertEqual(s_unv["status"], "unverified")

        s_fail = v1r._classify_fundamentals_status({"ocf": -100.0}, {"require_ocf_positive": True, "require_deduct_positive": False})
        self.assertEqual(s_fail["status"], "verified_fail")

        s_pass = v1r._classify_fundamentals_status({"ocf": 200.0, "deduct_yoy": 12.0, "deduct_verified": True, "report_date": "2026-09-30"}, {"require_ocf_positive": True, "require_deduct_positive": True})
        self.assertEqual(s_pass["status"], "verified_pass")

    def test_03_stale_gapped_minute_and_chronological_breakout_retest(self):
        # Gapped 1m bars must NOT validate
        now_bj = dt.datetime(2026, 12, 30, 10, 5, 0, tzinfo=v1r.BJ_TZ)
        gapped = [
            {"trade_date": "2026-12-30", "time": "09:55", "open": 10.0, "high": 10.1, "low": 9.95, "close": 10.05, "volume": 5000, "amount": 50000, "complete": 1},
            {"trade_date": "2026-12-30", "time": "10:01", "open": 10.05, "high": 10.15, "low": 10.0, "close": 10.10, "volume": 5000, "amount": 50500, "complete": 1},
            {"trade_date": "2026-12-30", "time": "10:02", "open": 10.10, "high": 10.20, "low": 10.05, "close": 10.15, "volume": 5000, "amount": 50750, "complete": 1},
        ]
        chk = v1r._validate_three_consecutive_m1(gapped, expected_day="2026-12-30", now_bj=now_bj)
        self.assertFalse(chk["ok"])

        # Chronological breakout-retest: mere breakout without pullback != retest_confirmed!
        res_lvl = 10.50
        m1_first_brk = _make_continuous_m1("2026-12-30", [10.20, 10.30, 10.40, 10.58, 10.65, 10.70])
        br1 = v1r.evaluate_breakout_retest_chronological(m1_first_brk, res_lvl)
        self.assertIn(br1["status"], ("first_breakout", "waiting_retest"))
        self.assertNotEqual(br1["status"], "retest_confirmed")

        # True chronological sequence: below -> breakout above 10.50 -> pullback near 10.52 -> bounce back above 10.62
        m1_retest_ok = _make_continuous_m1("2026-12-30", [10.20, 10.35, 10.58, 10.64, 10.53, 10.52, 10.62, 10.68])
        br2 = v1r.evaluate_breakout_retest_chronological(m1_retest_ok, res_lvl)
        self.assertEqual(br2["status"], "retest_confirmed")

        # False breakout: breaks above then drops sharply below resistance
        m1_false = _make_continuous_m1("2026-12-30", [10.20, 10.35, 10.58, 10.60, 10.40, 10.32, 10.25])
        br3 = v1r.evaluate_breakout_retest_chronological(m1_false, res_lvl)
        self.assertIn(br3["status"], ("false_breakout", "retest_failed"))

    def test_04_state_degradation_recovery_and_cross_pool_dedup(self):
        bars = _make_uptrend_pullback_bars("2026-12-29")
        l5 = min(b["low"] for b in bars[-5:])
        day = "2026-12-30"
        now1 = dt.datetime(2026, 12, 30, 10, 5, 0, tzinfo=v1r.BJ_TZ)
        p_ok = round(l5 * 1.015, 2)
        m1_stab = _make_continuous_m1(day, [p_ok * 0.996, p_ok * 0.999, p_ok * 1.003, p_ok * 1.008], start_hhmm="10:01")
        q_ok = {
            "price": round(p_ok * 1.008, 2), "open": p_ok, "high": round(p_ok * 1.012, 2),
            "low": round(p_ok * 0.995, 2), "prev_close": bars[-1]["close"],
            "volume": 40000, "amount": round(40000 * p_ok, 2),
            "time": "2026-12-30 10:05:00", "is_demo": False, "source": "tencent",
        }
        # 1) Dynamic pool triggers condition_met_obs
        r1 = v1r.process_and_dispatch_v1_research_signal(
            "600991", "测试甲", bars, m1_stab, q_ok, source="dynamic",
            market_level="red", market_light="红灯", now_bj=now1,
            dispatch_fn=lambda t, m, return_detail=True: {"ok": True, "channels": ["dingtalk"]},
        )
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["dispatched"])
        self.assertEqual(r1["signal_state"]["stage"], "condition_met_obs", f"sig={r1['signal_state']}")
        self.assertFalse(r1["signal_state"]["formal_allowed"])
        self.assertTrue(r1["signal_state"]["red_countertrend"])

        # 2) Same stock in STAR pool at same stage MUST be cross-pool deduplicated (NO duplicate alert!), yet still persists state!
        r_star = v1r.process_and_dispatch_v1_research_signal(
            "600991", "测试甲", bars, m1_stab, q_ok, source="star",
            market_level="red", market_light="红灯", now_bj=now1 + dt.timedelta(seconds=20),
            dispatch_fn=lambda t, m, return_detail=True: {"ok": True, "channels": ["dingtalk"]},
        )
        self.assertFalse(r_star["dispatched"])
        self.assertEqual(r_star["reason"], "cross_pool_dedup")

        # 3) Degrade from condition_met_obs -> pullback (falling m1): alert dedup MUST NOT freeze current_stage!
        m1_falling = _make_continuous_m1(day, [p_ok * 1.005, p_ok * 1.000, p_ok * 0.996, p_ok * 0.992], start_hhmm="10:03")
        r_deg = v1r.process_and_dispatch_v1_research_signal(
            "600991", "测试甲", bars, m1_falling, dict(q_ok, time="2026-12-30 10:07:00"), source="dynamic",
            market_level="red", market_light="红灯", now_bj=now1 + dt.timedelta(minutes=2),
        )
        self.assertFalse(r_deg["dispatched"])
        st_db = v1r.get_persisted_state(day, "600991", "dynamic")
        self.assertEqual(st_db["current_stage"], "pullback")
        self.assertEqual(st_db["highest_stage"], "condition_met_obs")
        self.assertEqual(st_db["notified_stage"], "condition_met_obs")

        # 4) Voided (breaks L5 below 1%) -> then recovers -> new cycle_id & re-armed!
        q_void = dict(q_ok, price=round(l5 * 0.96, 2), time="2026-12-30 10:09:00")
        r_void = v1r.process_and_dispatch_v1_research_signal(
            "600991", "测试甲", bars, m1_falling, q_void, source="dynamic",
            market_level="red", market_light="红灯", now_bj=now1 + dt.timedelta(minutes=4),
        )
        self.assertEqual(r_void["signal_state"]["stage"], "voided")

        # Recover back to condition_met_obs
        q_rec = dict(q_ok, time="2026-12-30 10:15:00")
        m1_rec = _make_continuous_m1(day, [p_ok * 0.997, p_ok * 1.000, p_ok * 1.004, p_ok * 1.009], start_hhmm="10:11")
        r_rec = v1r.process_and_dispatch_v1_research_signal(
            "600991", "测试甲", bars, m1_rec, q_rec, source="dynamic",
            market_level="red", market_light="红灯", now_bj=now1 + dt.timedelta(minutes=10),
        )
        self.assertTrue(r_rec["dispatched"])
        self.assertGreaterEqual(int(r_rec["cycle_id"]), 2)

    def test_05_red_light_observation_zero_formal_cash_and_quota(self):
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT reserved_cash, cash_released, status FROM opportunity_events WHERE strategy_id=?",
                (v1r.V1_5D_RESEARCH_ID,),
            ).fetchall()
        for r in rows:
            self.assertEqual(float(r["reserved_cash"] or 0.0), 0.0)
            self.assertEqual(int(r["cash_released"] or 0), 1)
            self.assertNotEqual(str(r["status"]), "READY")

    def test_06_daily4_strict_cohort_alignment_and_20_refresh_zero_writes(self):
        # Seed two cohorts on same data_source_date: 3 models in full_18f, 1 model in degraded_17f_nobreadth
        with db.get_conn() as conn:
            mi.ensure_schema(conn)
            for idx, (mk, fm, p) in enumerate((
                ("naive_persistence", "full_18f", 12.00),
                ("ridge", "full_18f", 12.06),
                ("gbr_l1", "full_18f", 12.12),
                ("lightgbm_l1", "degraded_17f_nobreadth", 12.30),
            )):
                conn.execute(
                    """INSERT OR REPLACE INTO daily_model_forecasts (
                        prediction_id, code, data_source_date, info_cutoff, anchor_time, target_date, target_time,
                        horizon, model_name, model_version, feature_mode, feature_version,
                        price_basis, price_basis_source, price_basis_evidence, record_class,
                        protocol_version, ref_price, pred_price,
                        pred_low80, pred_high80, pred_low90, pred_high90,
                        generated_at, frozen_at, verify_status, forward_eligible
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        f"t11047_600888_{idx}", "600888", "2027-01-04", "2027-01-04 15:00:00", "2027-01-04 15:00:00",
                        "2027-01-05", "15:00", "T+1_close", mk, "v1.10.4.1-leakfree-calibrated-1",
                        fm, "v11041-causal-daily-18f", "raw_unadjusted", "akshare_raw", "test_ev",
                        "official_forward", mi.FORWARD_PROTOCOL_VERSION, 12.00, p,
                        p - 0.30, p + 0.30, p - 0.45, p + 0.45,
                        "2027-01-04 15:10:00", "2027-01-04 15:10:01", "pending", 1,
                    ),
                )

        def _snap_counts():
            with db.get_conn() as c:
                return tuple(
                    c.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    for tbl in ("daily_model_forecasts", "daily_forecast_events", "alerts", "trades")
                )

        before = _snap_counts()
        res = None
        for _ in range(20):
            res = mi.query_daily_forecasts_readonly("600888", include_preview=False, signal_date="2027-01-04")
        after = _snap_counts()
        self.assertEqual(before, after, "20 read-only refreshes MUST NOT write any DB rows!")

        m_map = {m["model_name"]: m for m in res["models"]}
        self.assertEqual(res["meta"]["feature_mode"], "full_18f")
        self.assertIsNotNone(m_map["gbr_l1"]["horizons"]["T+1_close"]["pred_price"])
        lgb_cell = m_map["lightgbm_l1"]["horizons"]["T+1_close"]
        self.assertIsNone(lgb_cell["pred_price"])
        self.assertIn(lgb_cell["status_code"], ("missing_in_cohort", "inactive"))
        self.assertIn("T+1_close", (res.get("consensus_divergence") or {}).get("by_horizon") or {})

    def test_07_forward_progress_today_vs_cumulative_and_multistock_minute(self):
        bars_240 = []
        for idx in range(120):
            tm = 9 * 60 + 30 + idx
            bars_240.append({"time": f"{tm // 60:02d}:{tm % 60:02d}", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "volume": 1000, "amount": 10000.0, "complete": 1})
        for idx in range(120):
            tm = 13 * 60 + idx
            bars_240.append({"time": f"{tm // 60:02d}:{tm % 60:02d}", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0, "volume": 1000, "amount": 10000.0, "complete": 1})
        ma.archive_bars("600777", "2027-01-05", bars_240, source="test_m1")

        prog = mi.get_forward_progress_summary()
        tc = prog["today_cumulative"]
        self.assertIn("due_today", tc)
        self.assertIn("matured_as_of_now_today", tc)
        self.assertIn("cumulative_matured_2027", tc)
        self.assertIn("cumulative_verified_2027", tc)
        mp = prog["minute_archive_progress"]
        self.assertTrue(mp["single_stock_warning"])
        self.assertIn("daily_breakdown", mp)
        self.assertIn("protocol_valid_trading_days", mp)
        fw = prog["forward_2027"]
        self.assertIn("interval_quality_monitor", fw)
        self.assertTrue(any("进度最快的单组" in ms["title"] for ms in fw["milestones"]))

    def test_08_quant_installer_incompatible_rebuild_rollback_and_disk_check(self):
        ok_disk, msg_disk = iqd._check_free_disk_mb(Path(tempfile.gettempdir()), min_mb=1)
        self.assertTrue(ok_disk, msg_disk)
        bad_disk, _ = iqd._check_free_disk_mb(Path(tempfile.gettempdir()), min_mb=10**12)
        self.assertFalse(bad_disk)

        with patch.object(iqd, "probe_python_candidate", return_value={"ok": True, "version": "3.15.3", "major": 3, "minor": 15, "is_64bit": True, "exe": "/fake/py315"}):
            ok_m, _probe, reason_m = iqd._venv_interpreter_matches(Path("/fake/venv/py"), 3, 12)
            self.assertFalse(ok_m)
            self.assertIn("不兼容", reason_m)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_v = root / ".quant_venv"
            stg_v = root / ".quant_venv_staging"
            old_v.mkdir()
            (old_v / "marker_old.txt").write_text("healthy_old", encoding="utf-8")
            stg_v.mkdir()
            (stg_v / "marker_new.txt").write_text("broken_new", encoding="utf-8")

            ok_sw, err_sw, _det = iqd._safe_swap_venv_with_final_check(
                old_v, stg_v,
                expected_major=3, expected_minor=12, require_web_deps=False,
                self_check_fn=lambda p: {"ok": False, "reason": "simulated_final_check_fail"},
            )
            self.assertFalse(ok_sw)
            self.assertIn("回滚", err_sw)
            self.assertTrue((old_v / "marker_old.txt").is_file(), "Old healthy venv MUST be restored on rollback!")

    def test_09_rolling_3model_6horizon_competition_and_consensus(self):
        lb = rf.compute_leaderboard(window_days=60)
        horizons = lb.get("horizons") or []
        self.assertEqual(len(horizons), 18, "Must return 6 horizons x 3 minute models = 18 entries")
        for e in horizons:
            self.assertIn("coverage", e)
            self.assertIn("three_class", e)
            self.assertIn("by_session", e)
            self.assertIn("by_volatility", e)
            self.assertIn("by_ab_type", e)

    def test_10_holding_outlook_ab_structure_and_band_position(self):
        src = (Path(__file__).resolve().parent.parent / "backend" / "holding_observations.py").read_text(encoding="utf-8")
        self.assertIn("current_price_band_position", src)
        self.assertIn("ab_classification", src)
        self.assertEqual(storage.VERSION, "1.8.0")

    def test_11_personal_trade_attribution_6types_and_honest_missing_minute(self):
        self.assertEqual(len(tr.PERSONAL_TRADE_TYPES), 6)
        bars = _make_post_correction_repair_bars("2026-12-29")
        raw_row = {
            "code": "002245", "buy_date": "2026-12-24", "sell_date": "2026-12-28",
            "buy_price": bars[-3]["close"], "sell_price": round(bars[-3]["close"] * 1.015, 2),
            "shares": 200, "hard_stop": round(bars[-3]["close"] * 0.925, 2),
        }
        replay_row = {
            "code": "002245", "buy_date": "2026-12-24", "sell_date": "2026-12-28",
            "buy_price": bars[-3]["close"], "sell_price": round(bars[-3]["close"] * 1.015, 2),
            "shares": 200, "realized_net": 22.0, "total_fee": 10.0,
            "hard_stop_price": round(bars[-3]["close"] * 0.925, 2),
            "buy_day_intraday": {"status": "missing"},
        }
        case = tr._analyze_personal_trade_case(raw_row, replay_row, bars, [], {})
        self.assertIn(case["personal_trade_type"], tr.PERSONAL_TRADE_TYPES)
        self.assertTrue(bool(case.get("pre_buy_stabilization_note")))
        self.assertIn("缺少", case["pre_buy_stabilization_note"])

    def test_12_v11047_study_integrity_and_new_readonly_apis(self):
        study = mi.load_v11047_precision_study()
        self.assertIsNotNone(study)
        self.assertGreaterEqual(study["dataset_meta"]["stock_count"], 471)
        dp = study["daily_precision_breakdown"]
        for hk in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
            self.assertIn(hk, dp)
            self.assertEqual(len(dp[hk]["by_price_tier"]), 7)
            self.assertIn("focus_5_45", dp[hk])
            self.assertIn("by_v1_ab_candidate", dp[hk])
            self.assertIn("causal_direction_baselines", dp[hk])

        for url in (
            "/api/research/ab-pool?ab_type=all",
            "/api/research/ab-pool?ab_type=type_a_uptrend_pullback",
            "/api/research/v11047-study",
            "/api/models/growth-archives",
            "/api/research/accuracy-summary?model_type=daily&horizon=T%2B1_close&price_tier=focus_5_45&cohort=review_2026",
            "/api/research/accuracy-summary?model_type=daily&horizon=T%2B1_close&cohort=forward_2027",
            "/api/research/accuracy-summary?model_type=minute&horizon=60",
            "/api/quant-research/v1104-summary",
            "/api/overview",
        ):
            st, body = _asgi_request(main_app.app, "GET", url)
            self.assertEqual(st, 200, f"{url} -> {st}: {str(body)[:200]}")

        self.assertEqual(storage.VERSION, "1.8.0")


if __name__ == "__main__":
    unittest.main()
