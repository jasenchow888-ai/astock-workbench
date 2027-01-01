"""v1.10.3 GPT Cross-Audit Fix & End-to-End Verification Suite (P0-1..6, P1-7..8, P1-11, P2-16)."""

import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401 - isolated test root
from tests.test_v171_integration import _asgi_request
from tests.test_v1102_complete_suite import _make_daily_bars, _make_full_day_m1

import app as main_app
from backend import (
    db,
    holding_observations as ho,
    intraday_scanner,
    ledger,
    market_data as md,
    minute_archive as ma,
    minute_study as ms,
    monitor,
    rolling_forecast as rf,
    strategies,
    trade_replay as tr,
    v1_research_chain as v1r,
)


class V1103AuditFixesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self._tmp.name, "test_v1103.db")
        db.init_db()
        ma.ensure_schema()
        rf.ensure_schema()
        v1r.ensure_state_schema()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_tencent_quote_format_demo_rejection_and_uncompleted_daily_bar_exclusion(self):
        """P0-2: Real Tencent 14-digit YYYYMMDDHHMMSS normalized; demo/stale rejected; uncompleted daily bar excluded."""
        now_bj = dt.datetime(2026, 12, 30, 10, 5, 20, tzinfo=md.BJ_TZ)
        # 1) Tencent 14-digit timestamp format
        parsed = v1r.parse_quote_point_in_time(
            {"code": "600701", "price": 10.50, "time": "20261230100500", "is_demo": False},
            now_bj=now_bj,
        )
        self.assertTrue(parsed["valid"])
        self.assertTrue(parsed["fresh"])
        self.assertEqual(parsed["quote_date"], "2026-12-30")
        self.assertEqual(parsed["quote_time"], "10:05:00")
        self.assertLessEqual(parsed["age_sec"], 30.0)

        # 2) Demo quote MUST be rejected
        demo_q = v1r.parse_quote_point_in_time(
            {"code": "600701", "price": 10.50, "time": "20261230100500", "is_demo": True},
            now_bj=now_bj,
        )
        self.assertFalse(demo_q["valid"])
        self.assertTrue(demo_q["is_demo"])

        # 3) Stale quote (>180s old) MUST be marked not fresh
        stale_q = v1r.parse_quote_point_in_time(
            {"code": "600701", "price": 10.50, "time": "20261230095800", "is_demo": False},
            now_bj=now_bj,
        )
        self.assertTrue(stale_q["valid"])
        self.assertFalse(stale_q["fresh"])
        self.assertIn("过期", stale_q["reason"])

        # 4) Uncompleted today's daily bar MUST be excluded when using Tencent 14-digit time
        bars = _make_daily_bars(75, 10.0)
        bars_with_today = bars + [{
            "date": "2026-12-30", "open": 12.80, "high": 12.90, "low": 7.50, "close": 12.85,
            "volume": 5000, "amount": 6400000.0,
        }]
        feat = v1r.compute_v1_5d_low_features(
            bars_with_today,
            today_quote={"price": 12.84, "low": 12.75, "time": "20261230100500", "is_demo": False},
            now_bj=now_bj,
            require_fresh_quote=True,
        )
        self.assertTrue(feat["ok"])
        self.assertAlmostEqual(feat["prior_l5"], min(b["low"] for b in bars[-5:]), places=4)
        self.assertFalse(feat["broken_l5"])

        # 5) Demo daily bars MUST be rejected
        feat_demo = v1r.compute_v1_5d_low_features(bars, is_demo_daily=True, now_bj=now_bj)
        self.assertFalse(feat_demo["ok"])
        self.assertIn("演示", feat_demo["reason"])

    def test_02_non_consecutive_and_stale_m1_bars_rejected_from_stabilization(self):
        """P0-2: Missing 1m gap (09:31, 09:33, 09:34), cross-lunch, incomplete, or stale 1m bars MUST NOT count as stabilized."""
        bars = _make_daily_bars(75, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        day = "2026-12-30"
        now_bj = dt.datetime(2026, 12, 30, 9, 35, 10, tzinfo=md.BJ_TZ)
        quote = {"time": "20261230093500", "price": l5 + 0.12, "low": l5 + 0.02, "is_demo": False}

        # Non-consecutive minutes: 09:31 -> 09:33 -> 09:34 (missing 09:32!)
        m1_gap = [
            {"trade_date": day, "time": "09:31", "open": l5 + 0.05, "high": l5 + 0.08, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1},
            {"trade_date": day, "time": "09:33", "open": l5 + 0.04, "high": l5 + 0.09, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1},
            {"trade_date": day, "time": "09:34", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1},
        ]
        feat_gap = v1r.compute_v1_5d_low_features(bars, today_quote=quote, m1_bars=m1_gap, now_bj=now_bj)
        st_gap = v1r.evaluate_signal_state_machine(feat_gap, m1_gap, market_level="green", now_bj=now_bj)
        self.assertNotIn(st_gap["stage"], ("stabilizing", "condition_met_obs"))
        self.assertTrue(any("不连续" in u for u in st_gap["unmet_conditions"]))

        # Cross-lunch bars (11:29, 11:30, 13:01) MUST NOT count as same-session 3-bar stabilization
        now_pm = dt.datetime(2026, 12, 30, 13, 2, 0, tzinfo=md.BJ_TZ)
        m1_lunch = [
            {"trade_date": day, "time": "11:29", "open": l5 + 0.05, "high": l5 + 0.08, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1},
            {"trade_date": day, "time": "11:30", "open": l5 + 0.04, "high": l5 + 0.09, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1},
            {"trade_date": day, "time": "13:01", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1},
        ]
        feat_lunch = v1r.compute_v1_5d_low_features(bars, today_quote={"time": "20261230130130", "price": l5 + 0.12, "low": l5 + 0.02}, m1_bars=m1_lunch, now_bj=now_pm)
        st_lunch = v1r.evaluate_signal_state_machine(feat_lunch, m1_lunch, market_level="green", now_bj=now_pm)
        self.assertNotIn(st_lunch["stage"], ("stabilizing", "condition_met_obs"))
        self.assertTrue(any("本半场" in u for u in st_lunch["unmet_conditions"]))

    def test_03_layered_final_audit_and_consistent_formal_gate(self):
        """P0-3: Pattern+green alone NEVER sets formal_allowed=True; requires independent final_audit (ann+fund+plan)."""
        bars = _make_daily_bars(75, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        day = "2026-12-30"
        now_bj = dt.datetime(2026, 12, 30, 9, 34, 0, tzinfo=md.BJ_TZ)
        m1_ok = [
            {"trade_date": day, "time": "09:31", "open": l5 + 0.06, "high": l5 + 0.09, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1},
            {"trade_date": day, "time": "09:32", "open": l5 + 0.04, "high": l5 + 0.10, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1},
            {"trade_date": day, "time": "09:33", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1},
        ]
        feat = v1r.compute_v1_5d_low_features(bars, today_quote={"time": "20261230093330", "price": l5 + 0.12, "low": l5 + 0.02}, m1_bars=m1_ok, now_bj=now_bj)

        # Without final_audit -> MUST be formal_allowed=False even on green light!
        st_no = v1r.evaluate_signal_state_machine(feat, m1_ok, market_level="green", now_bj=now_bj)
        self.assertEqual(st_no["stage"], "condition_met_obs")
        self.assertFalse(st_no["formal_allowed"])

        good_plan = {"executable": True, "rec_shares": 100, "risk_ok": True, "rr_ok": True, "pos_ok": True, "exact_rr": 1.8}
        # With failed/unchecked announcement -> MUST stay formal_allowed=False!
        fn_fail = v1r.evaluate_v1_5d_low_funnel(
            "600701", "测试股", feat, market_level="green",
            ann_clean=False, plan=good_plan, amt20_yi=3.0,
        )
        self.assertFalse(fn_fail["risk_final_audit"]["formal_allowed"])
        self.assertEqual(fn_fail["stage_passed"], "research_candidate")
        self.assertFalse(fn_fail["risk_final_audit"]["layers"]["announcements_ok"])

        # With clean announcement + passing plan + liquidity -> formal_allowed=True!
        fn_ok = v1r.evaluate_v1_5d_low_funnel(
            "600701", "测试股", feat, market_level="green",
            ann_clean=True, plan=good_plan, amt20_yi=3.0,
            params={"min_space_to_high60_pct": 0.0},
        )
        self.assertTrue(fn_ok["risk_final_audit"]["formal_allowed"])
        self.assertEqual(fn_ok["stage_passed"], "formal_ready")

    def test_04_end_to_end_6stage_escalation_persistence_void_rearm_and_mock_push(self):
        """P0-1: Real end-to-end persistence -> escalation -> mock desktop+external push -> dedup -> void -> cycle #2 re-arm (zero formal cash/quota)."""
        bars = _make_daily_bars(75, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        day = "2026-12-30"
        t1 = dt.datetime(2026, 12, 30, 9, 34, 0, tzinfo=md.BJ_TZ)
        m1_pullback = [
            {"trade_date": day, "time": "09:31", "open": l5 + 0.06, "high": l5 + 0.09, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1},
        ]
        m1_met = [
            {"trade_date": day, "time": "09:31", "open": l5 + 0.06, "high": l5 + 0.09, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1},
            {"trade_date": day, "time": "09:32", "open": l5 + 0.04, "high": l5 + 0.10, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1},
            {"trade_date": day, "time": "09:33", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1},
        ]
        sent_msgs = []
        def _fake_push(title, msg, **_kw):
            sent_msgs.append((title, msg))
            return {"ok": True, "channels": ["dingtalk"]}

        # Step A: Pullback -> persisted & dispatched as observation event
        res_a = v1r.process_and_dispatch_v1_research_signal(
            "600701", "测试研究股", bars, m1_pullback,
            {"time": "20261230093130", "price": l5 + 0.04, "low": l5 + 0.02, "is_demo": False},
            market_level="red", source="dynamic",
            now_bj=dt.datetime(2026, 12, 30, 9, 32, 0, tzinfo=md.BJ_TZ),
            dispatch_fn=_fake_push,
        )
        self.assertTrue(res_a["ok"])
        self.assertTrue(res_a["dispatched"])
        self.assertEqual(res_a["signal_state"]["stage"], "pullback")
        self.assertEqual(len(sent_msgs), 1)

        # Step B: Escalate to condition_met_obs under RED light -> MUST fire alert + mock external push, ZERO formal cash/quota!
        res_b = v1r.process_and_dispatch_v1_research_signal(
            "600701", "测试研究股", bars, m1_met,
            {"time": "20261230093330", "price": l5 + 0.12, "low": l5 + 0.02, "is_demo": False},
            market_level="red", source="dynamic", now_bj=t1, dispatch_fn=_fake_push,
        )
        self.assertEqual(res_b["signal_state"]["stage"], "condition_met_obs")
        self.assertTrue(res_b["dispatched"])
        self.assertEqual(len(sent_msgs), 2)
        self.assertEqual(res_b["cycle_id"], 1)
        q_stat = db.get_quota_usage(day)
        self.assertEqual(q_stat["total_used"], 0)
        self.assertGreaterEqual(q_stat["observation_used"], 2)
        self.assertEqual(db.get_active_reserved_cash(day)[0], 0.0)
        self.assertGreaterEqual(len(db.list_alerts()), 2)

        # Step C: Repeat same stage -> deduped (NO duplicate push!)
        res_c = v1r.process_and_dispatch_v1_research_signal(
            "600701", "测试研究股", bars, m1_met,
            {"time": "20261230093350", "price": l5 + 0.12, "low": l5 + 0.02, "is_demo": False},
            market_level="red", source="dynamic", now_bj=t1, dispatch_fn=_fake_push,
        )
        self.assertFalse(res_c["dispatched"])
        self.assertEqual(res_c["reason"], "same_stage_dedup")
        self.assertEqual(len(sent_msgs), 2)

        # Step D: Break L5 -> transitions to voided + notifies voiding!
        t2 = dt.datetime(2026, 12, 30, 9, 40, 0, tzinfo=md.BJ_TZ)
        res_d = v1r.process_and_dispatch_v1_research_signal(
            "600701", "测试研究股", bars, m1_met,
            {"time": "20261230093930", "price": l5 - 0.50, "low": l5 - 0.55, "is_demo": False},
            market_level="red", source="dynamic", now_bj=t2, dispatch_fn=_fake_push,
        )
        self.assertEqual(res_d["signal_state"]["stage"], "voided")
        self.assertTrue(res_d["dispatched"])
        self.assertEqual(len(sent_msgs), 3)

        # Step E: Fresh valid setup after voided -> re-arms as cycle #2 and notifies!
        t3 = dt.datetime(2026, 12, 30, 10, 5, 0, tzinfo=md.BJ_TZ)
        m1_rearm = [
            {"trade_date": day, "time": "10:02", "open": l5 + 0.05, "high": l5 + 0.08, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1},
            {"trade_date": day, "time": "10:03", "open": l5 + 0.04, "high": l5 + 0.09, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1},
            {"trade_date": day, "time": "10:04", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1},
        ]
        res_e = v1r.process_and_dispatch_v1_research_signal(
            "600701", "测试研究股", bars, m1_rearm,
            {"time": "20261230100430", "price": l5 + 0.12, "low": l5 + 0.02, "is_demo": False},
            market_level="red", source="dynamic", now_bj=t3, dispatch_fn=_fake_push,
        )
        self.assertEqual(res_e["signal_state"]["stage"], "condition_met_obs")
        self.assertEqual(res_e["cycle_id"], 2)
        self.assertTrue(res_e["dispatched"])
        self.assertEqual(len(sent_msgs), 4)

    def test_05_same_stock_real_and_paper_holding_isolation(self):
        """P0-4: Same code held in BOTH real (200sh @ 10.00) and paper (500sh @ 12.00) MUST stay 100% isolated."""
        db.save_settings({"account": {"total_asset": 50000.0, "max_risk_yuan": 500.0, "ledger_complete": True}})
        db.create_trade({
            "code": "600701", "name": "双账本股", "shares": 200, "buy_price": 10.00,
            "buy_date": "2026-12-28", "hard_stop": 9.30, "account_type": "real",
        })
        db.create_trade({
            "code": "600701", "name": "双账本股", "shares": 500, "buy_price": 12.00,
            "buy_date": "2026-12-28", "hard_stop": 11.10, "account_type": "paper",
        })
        q = {"price": 10.50, "bid1": 10.49, "ask1": 10.50, "high": 10.60, "low": 10.20, "time": "20261230101500"}
        out_real = ho.holding_conditional_outlook("600701", quote=q, account_type="real", day="2026-12-30")
        out_paper = ho.holding_conditional_outlook("600701", quote=q, account_type="paper", day="2026-12-30")

        self.assertEqual(out_real["account_type"], "real")
        self.assertEqual(out_real["aggregate"]["total_shares"], 200)
        self.assertEqual(out_paper["account_type"], "paper")
        self.assertEqual(out_paper["aggregate"]["total_shares"], 500)
        self.assertNotAlmostEqual(out_real["aggregate"]["diluted_cost"], out_paper["aggregate"]["diluted_cost"], places=2)

    def test_06_holding_outlook_filters_expired_backfill_cross_session_and_computes_true_t1_t3(self):
        """P0-5 & P0-6: Reject expired/backfill/cross-session 5/15/30m rows; compute true causal T+1/T+2/T+3 distribution."""
        db.save_settings({"account": {"total_asset": 20000.0, "max_risk_yuan": 300.0, "ledger_complete": True}})
        db.create_trade({
            "code": "600701", "name": "测试股", "shares": 200, "buy_price": 10.00,
            "buy_date": "2026-12-28", "hard_stop": 9.30,
        })
        now_bj = dt.datetime(2026, 12, 30, 10, 20, 0, tzinfo=md.BJ_TZ)
        with db.get_conn() as c:
            # 5m: valid fresh live forecast (target 10:25 > 10:20, cutoff 10:20)
            c.execute(
                """INSERT INTO rolling_predictions
                   (pred_id,code,trade_date,horizon_min,model_name,model_version,model_family,run_mode,issued_at,data_cutoff_time,target_time,
                    ref_price,pred_price,pred_low,pred_high,status)
                   VALUES ('p5','600701','2026-12-30',5,'ewma_log_return','v1','ewma_log_return','live','2026-12-30 10:20:02','10:20','10:25',
                    10.10,10.12,10.04,10.20,'pending')"""
            )
            # 15m: EXPIRED (target 10:15 < 10:20) -> MUST be filtered out!
            c.execute(
                """INSERT INTO rolling_predictions
                   (pred_id,code,trade_date,horizon_min,model_name,model_version,model_family,run_mode,issued_at,data_cutoff_time,target_time,
                    ref_price,pred_price,pred_low,pred_high,status)
                   VALUES ('p15','600701','2026-12-30',15,'ewma_log_return','v1','ewma_log_return','live','2026-12-30 10:00:02','10:00','10:15',
                    10.10,10.15,10.02,10.28,'pending')"""
            )
            # 30m: BACKFILL (run_mode='backfill') -> MUST be filtered out!
            c.execute(
                """INSERT INTO rolling_predictions
                   (pred_id,code,trade_date,horizon_min,model_name,model_version,model_family,run_mode,issued_at,data_cutoff_time,target_time,
                    ref_price,pred_price,pred_low,pred_high,status)
                   VALUES ('p30','600701','2026-12-30',30,'ewma_log_return','v1','ewma_log_return','backfill','2026-12-30 10:19:00','10:19','10:49',
                    10.10,10.18,10.00,10.35,'pending')"""
            )

        # Case A: Sufficient completed daily bars (90 bars) -> genuine T+1/T+2/T+3 quantiles computed!
        bars_90 = _make_daily_bars(90, 10.0)
        with patch.object(md, "load_stock_bars", return_value=(bars_90, False)):
            out = ho.holding_conditional_outlook(
                "600701", quote={"price": 10.10, "bid1": 10.09, "time": "20261230102000"},
                day="2026-12-30", now_bj=now_bj,
            )
        win = out["short_horizon_5_15_30m"]
        self.assertEqual(win["5"]["status"], "active_research")
        self.assertEqual(win["5"]["generated_at"], "2026-12-30 10:20:02")
        self.assertEqual(win["5"]["target_time"], "10:25")
        self.assertEqual(win["15"]["status"], "expired_or_filtered")
        self.assertIn("过期", win["15"]["invalidation_reason"])
        self.assertEqual(win["30"]["status"], "expired_or_filtered")
        self.assertIn("run_mode=backfill", win["30"]["invalidation_reason"])

        t13 = out["future_t1_t3_distribution"]
        self.assertEqual(t13["status"], "ok")
        for h_key in ("T+1", "T+2", "T+3"):
            self.assertIn(h_key, t13["horizons"])
            self.assertLessEqual(t13["horizons"][h_key]["p10"], t13["horizons"][h_key]["p50"])
            self.assertLessEqual(t13["horizons"][h_key]["p50"], t13["horizons"][h_key]["p90"])

        # Case B: Insufficient daily bars (<35 bars) -> MUST return data_insufficient / unknown, NEVER fabricate!
        bars_short = _make_daily_bars(20, 10.0)
        with patch.object(md, "load_stock_bars", return_value=(bars_short, False)):
            out_short = ho.holding_conditional_outlook(
                "600701", quote={"price": 10.10, "bid1": 10.09, "time": "20261230102000"},
                day="2026-12-30", now_bj=now_bj,
            )
        self.assertEqual(out_short["future_t1_t3_distribution"]["status"], "data_insufficient")
        self.assertIsNone(out_short["future_t1_t3_distribution"]["horizons"]["T+1"])

    def test_07_trade_replay_gap_definitions_frozen_vs_assumed_stop_and_limit_down_unfillable(self):
        """P1-7 & P1-8: Separate gap_vs_prev_close vs gap_vs_breakeven, explicit assumed stop flag, gap-below-stop open fill, and limit-down unfillable lock."""
        cfg = db.get_settings()["account"]
        qty = 200
        buy_px_c = ledger.cents(10.00)
        cost_c = buy_px_c * qty + ledger.fee(buy_px_c * qty, False, cfg)
        sell_px_c = ledger.cents(9.20)
        realized_c = sell_px_c * qty - ledger.fee(sell_px_c * qty, True, cfg) - cost_c
        row = {
            "code": "600701", "buy_day": "2026-12-22", "sell_day": "2026-12-23", "sell_clock": "09:40:00",
            "qty": qty, "cost": cost_c, "realized": realized_c,
            "buy_price": buy_px_c, "sell_price": sell_px_c, "buy_id": 1, "sell_id": 2, "fee_basis": "verified",
        }
        days = ["2026-12-23", "2026-12-24", "2026-12-25"]

        # Scenario 1: Gap down BELOW hard stop (stop=9.40, T+1 opens at 9.10 with prev_close=9.90 -> limit_down=8.91 -> NOT locked, MUST fill at <= 9.09, NOT 9.39!)
        d1_gap = _make_full_day_m1("2026-12-23", 9.10)
        d2 = _make_full_day_m1("2026-12-24", 9.15)
        d3 = _make_full_day_m1("2026-12-25", 9.20)
        rep_gap = tr.replay_allocation(
            row, days, {"2026-12-23": d1_gap, "2026-12-24": d2, "2026-12-25": d3}, cfg,
            hard_stop=9.40, hard_stop_source="frozen_lot",
            prev_closes={"2026-12-23": 9.90, "2026-12-24": d1_gap[-1]["close"], "2026-12-25": d2[-1]["close"]},
            slippage_yuan=0.01,
        )
        self.assertFalse(rep_gap["hard_stop_assumed"])
        self.assertAlmostEqual(rep_gap["days"][0]["gap_vs_prev_close_pct"], round((9.10 / 9.90 - 1) * 100, 3), places=2)
        self.assertIsNotNone(rep_gap["days"][0]["gap_vs_breakeven_pct"])
        self.assertNotEqual(rep_gap["days"][0]["gap_vs_prev_close_pct"], rep_gap["days"][0]["gap_vs_breakeven_pct"])
        sim_be = rep_gap["rule_simulations"]["stop_or_breakeven_limit_t3"]
        self.assertEqual(sim_be["exit_status"], "filled_gap_below_stop")
        self.assertLessEqual(sim_be["exit_price"], 9.09)

        # Scenario 2: Missing original hard_stop -> MUST flag hard_stop_assumed=True!
        rep_assumed = tr.replay_allocation(row, days, {"2026-12-23": d1_gap, "2026-12-24": d2, "2026-12-25": d3}, cfg)
        self.assertTrue(rep_assumed["hard_stop_assumed"])
        self.assertEqual(rep_assumed["hard_stop_source"], "assumed_account_default")

        # Scenario 3: Limit-down locked ALL day on T+1 (prev_close=10.00, limit_down=9.00, every bar O=H=L=C=9.00), opens at 8.50 on T+2 -> MUST defer exit to T+2!
        locked_bars = [
            {"time": t, "open": 9.00, "high": 9.00, "low": 9.00, "close": 9.00, "volume": 1000, "amount": 9000.0,
             "complete": 1, "source": ms.SOURCE, "trade_date": "2026-12-23", "bar_kind": "minute_ohlc"}
            for t in ms.MINUTES
        ]
        d2_open = _make_full_day_m1("2026-12-24", 8.50)
        d3_open = _make_full_day_m1("2026-12-25", 8.60)
        rep_lock = tr.replay_allocation(
            row, days, {"2026-12-23": locked_bars, "2026-12-24": d2_open, "2026-12-25": d3_open}, cfg,
            hard_stop=9.30, prev_closes={"2026-12-23": 10.00}, slippage_yuan=0.01,
        )
        self.assertEqual(rep_lock["days"][0]["limit_down_locked_bars"], 240)
        self.assertTrue(rep_lock["rule_simulations"]["hold_t1_close"]["limit_down_blocked"])
        sim_lock = rep_lock["rule_simulations"]["stop_or_breakeven_limit_t3"]
        self.assertEqual(sim_lock["exit_status"], "filled_after_limit_down_lock")
        self.assertEqual(sim_lock["limit_down_locked_bars"], 240)
        self.assertLessEqual(sim_lock["exit_price"], 8.49)

    def test_08_bounded_streaming_minute_study_matches_in_memory_and_resumes_checkpoint(self):
        """P1-11: Streaming Ridge/calibration/eval matches in-memory study() AND resumes cleanly from JSON checkpoint."""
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
            sessions, _ = ms.read_sessions(c, dates[0], dates[-1], ["600701", "600702"])
            ref_res = ms.study(sessions, include_60m=False)
            ckpt_file = Path(self._tmp.name) / "stream_ckpt.json"
            stream_res = ms.stream_partitioned_study(
                c, dates[0], dates[-1], ["600701", "600702"],
                batch_size=1, max_quantile_samples=50000, checkpoint_path=ckpt_file,
            )
            # Second run using existing checkpoint MUST resume from phase2_bands and produce identical metrics!
            resumed_res = ms.stream_partitioned_study(
                c, dates[0], dates[-1], ["600701", "600702"],
                batch_size=1, max_quantile_samples=50000, checkpoint_path=ckpt_file,
            )

        self.assertTrue(stream_res["bounded_memory"])
        self.assertTrue(ckpt_file.is_file())
        self.assertEqual(resumed_res["resumed_from_phase"], "phase2_bands")
        # Compare Ridge 5m MAE between in-memory study() and bounded-memory streaming!
        ref_ridge = next(x for x in ref_res["horizons"]["5"]["results"] if x["model"] == "ridge" and x["target_coverage"] == 0.8)
        str_ridge = next(x for x in stream_res["horizons"]["5"]["results"] if x["model"] == "ridge" and x["target_coverage"] == 0.8)
        res_ridge = next(x for x in resumed_res["horizons"]["5"]["results"] if x["model"] == "ridge" and x["target_coverage"] == 0.8)
        self.assertAlmostEqual(ref_ridge["mae"], str_ridge["mae"], places=8)
        self.assertAlmostEqual(str_ridge["mae"], res_ridge["mae"], places=8)
        self.assertAlmostEqual(ref_ridge["residual_quantile"], str_ridge["residual_quantile"], places=8)
        # Ensure ewma_drift family is present
        self.assertTrue(any(x["model"] == "ewma_drift" for x in stream_res["horizons"]["5"]["results"]))


if __name__ == "__main__":
    unittest.main()
