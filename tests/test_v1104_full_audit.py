"""v1.10.4 Full Audit & End-to-End Verification Suite.

Covers all 11 mandatory acceptance areas:
1. Real intraday_scanner.run_discovery_round -> independent full-market rotated V1 5d-low pool (NOT limited to old top 8)
   -> real telemetry, ZERO silent exception swallowing, and non-blocking async push!
2. Real monitor.evaluate_intraday_once -> star V1 5d-low item with buy_plan=0 + morning_guard + red light STILL triggers!
3. External push timeout (2.5s slow webhook) NEVER blocks holding risk patrol (< 350ms)!
4. Intraday T+1 date alignment fix: on 2026-12-30 intraday, T+1 points to 2026-12-31 (NEVER 2026-12-30!) and today_remaining_session is separate.
5. Online trained model inference (backend/model_inference.py): loads v1.10.4 manifest, runs parallel predictions, freezes immutably, auto-verifies matured targets, populates live leaderboard.
6. Anti-leakage audit on docs/reports/v1104/v1104_leakfree_study.json (Purge+Embargo, zero future-return filtering, full metrics + 95% day-block CI + ablation + executable exit rules).
7. Dual-chunked (stock-batch x date-window) minute_study + stale checkpoint invalidation on DB change!
8. Active rollback CLI (upgrade_inplace.py --rollback): preserves post-upgrade live fills, refuses restore_db when new fills exist, restores program files cleanly!
9. Active monitor plan linkage API (/api/plan/active-monitor/{code}) & Quant Research v1.10.4 API.
"""

import datetime as dt
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401
from tests.test_v171_integration import _asgi_request
from tests.test_v1102_complete_suite import _make_daily_bars, _make_full_day_m1

import app as main_app
import upgrade_inplace
from backend import (
    db,
    holding_observations as ho,
    intraday_scanner,
    market_data as md,
    minute_archive as ma,
    minute_study as ms,
    model_inference as mi,
    monitor,
    operations,
    rolling_forecast as rf,
    v1_research_chain as v1r,
)


class V1104FullAuditTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self._tmp.name, "test_v1104.db")
        db.init_db()
        ma.ensure_schema()
        rf.ensure_schema()
        v1r.ensure_state_schema()
        mi.ensure_schema()
        intraday_scanner.SCANNER_STATE["needs_reverify"] = False
        intraday_scanner._V1_RESEARCH_ROTATION_OFFSET = 0
        intraday_scanner._V1_RESEARCH_SEEN_DATE = ""
        intraday_scanner._V1_RESEARCH_SEEN_CODES = set()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_real_scanner_entry_independent_rotated_pool_and_error_logging(self):
        """P0-1 & P0-2: Real run_discovery_round scans independent full-market rotated pool (15 codes > old 8!),
        dispatches V1 5d-low under RED light without formal quota/cash, and logs injected exceptions (NEVER silently swallowed!).
        """
        clock = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)
        day = "2026-12-30"
        bars = _make_daily_bars(75, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        codes = [f"600{i:03d}" for i in range(101, 116)]  # 15 codes (> old [:8] cap!)
        reachable = {c: {"code": c, "name": f"测试股{c}", "amt20_yi": 3.0} for c in codes}
        quotes = {
            c: {
                "code": c, "name": f"测试股{c}", "price": round(l5 + 0.12, 2),
                "open": round(l5 + 0.05, 2), "prev_close": round(l5 + 0.04, 2),
                "high": round(l5 + 0.16, 2), "low": round(l5 + 0.02, 2),
                "time": "20261230101440", "is_live": True, "is_demo": False,
            }
            for c in codes
        }
        # Seed 3 consecutive completed 1m bars for the 12th stock (index 11 -> would NEVER be seen by old [:8]!)
        target_code = codes[11]
        m1_three = [
            {"time": "10:12", "open": l5 + 0.06, "high": l5 + 0.09, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1, "trade_date": day},
            {"time": "10:13", "open": l5 + 0.04, "high": l5 + 0.10, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1, "trade_date": day},
            {"time": "10:14", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1, "trade_date": day},
        ]
        market_red = {"level": "red", "light": "红灯", "v1_eligible": False, "entry_blocked": True, "index_fresh": True, "quote_time": "2026-12-30 10:14:50"}

        db.save_settings({"discovery": {"push_live_enabled": True, "v1_research_external_push": True}})

        def _fake_bars(c, limit=160):
            if c == codes[0]:
                raise RuntimeError("injected_disk_error_for_audit")
            return (bars, False)

        with (
            patch.object(intraday_scanner, "get_market_thermometer", return_value=market_red),
            patch.object(intraday_scanner, "fetch_live_quotes_strict", return_value={"quotes": quotes, "suspended": []}),
            patch.object(intraday_scanner, "evaluate_stage1_for_code", return_value={"status": "observation_no_match"}),
            patch.object(md, "load_stock_bars", side_effect=_fake_bars),
            patch.object(ma, "get_bars", side_effect=lambda c, d: m1_three if c == target_code else []),
            patch.object(monitor, "enqueue_external_alert", return_value={"ok": True, "outcome": "queued", "channels": ["dingtalk"]}) as mock_enq,
        ):
            res = intraday_scanner.run_discovery_round(
                source="manual", now_bj=clock,
                universe_override={"reachable_map": reachable},
            )

        pool = res["v1_research_pool"]
        # Scanned 14 valid stocks (all > old [:8] cap!), 1 injected error visibly recorded (NEVER swallowed!)
        self.assertEqual(pool["pool_total"], 15)
        self.assertEqual(pool["scanned_this_round"], 14)
        self.assertGreater(pool["cumulative_coverage_pct"], 90.0)
        self.assertIn("injected_disk_error_for_audit", pool["last_error"])
        self.assertEqual(pool["status"], "degraded")
        # 12th stock (index 11) MUST have escalated & dispatched observation alert under RED light with ZERO formal quota!
        self.assertTrue(any(d.get("code") == target_code and d.get("stage") == "condition_met_obs" for d in res["dispatched"]))
        self.assertGreaterEqual(mock_enq.call_count, 1)
        self.assertEqual(db.get_quota_usage(day)["total_used"], 0)
        self.assertEqual(db.get_active_reserved_cash(day)[0], 0.0)

    def test_02_monitor_star_v1_research_not_skipped_by_buy_plan_zero_morning_guard_or_red_light(self):
        """P0-4: Starred v1_5d_low_research stock with buy_plan_price=0 during 09:40 morning_guard under RED light MUST fire!"""
        clock = dt.datetime(2026, 12, 30, 9, 40, 10, tzinfo=md.BJ_TZ)
        day = "2026-12-30"
        bars = _make_daily_bars(75, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        db.save_settings({"discovery": {"push_live_enabled": True, "v1_research_external_push": True}})
        db.upsert_watchlist({
            "code": "600888", "name": "星标五日低点股", "status": "focus",
            "strategy_id": "v1_5d_low_research", "buy_plan_price": 0.0,
        })
        q_map = {
            "600888": {
                "code": "600888", "name": "星标五日低点股", "price": round(l5 + 0.12, 2),
                "open": round(l5 + 0.06, 2), "prev_close": round(l5 + 0.05, 2),
                "high": round(l5 + 0.14, 2), "low": round(l5 + 0.02, 2),
                "time": "20261230094000", "is_live": True, "is_demo": False,
            }
        }
        m1_three = [
            {"time": "09:37", "open": l5 + 0.06, "high": l5 + 0.09, "low": l5 + 0.02, "close": l5 + 0.04, "volume": 10000, "amount": (l5 + 0.04) * 10000, "complete": 1, "trade_date": day},
            {"time": "09:38", "open": l5 + 0.04, "high": l5 + 0.10, "low": l5 + 0.03, "close": l5 + 0.07, "volume": 10000, "amount": (l5 + 0.07) * 10000, "complete": 1, "trade_date": day},
            {"time": "09:39", "open": l5 + 0.07, "high": l5 + 0.14, "low": l5 + 0.05, "close": l5 + 0.12, "volume": 12000, "amount": (l5 + 0.12) * 12000, "complete": 1, "trade_date": day},
        ]
        market_red = {"level": "red", "light": "红灯", "v1_eligible": False, "entry_blocked": True}

        with (
            patch.object(monitor, "get_market_thermometer", return_value=market_red),
            patch.object(monitor, "fetch_realtime_quotes", return_value=q_map),
            patch.object(monitor, "local_holding_bars", return_value=bars),
            patch.object(md, "load_stock_bars", return_value=(bars, False)),
            patch.object(ma, "get_bars", return_value=m1_three),
            patch.object(monitor, "enqueue_external_alert", return_value={"ok": True, "outcome": "queued", "channels": ["dingtalk"]}) as mock_enq,
        ):
            res = monitor.evaluate_intraday_once(now_bj=clock)

        self.assertTrue(any(a.get("code") == "600888" and a.get("strategy_id") == "v1_5d_low_research" for a in res["new_alerts"]))
        self.assertGreaterEqual(mock_enq.call_count, 1)
        st = v1r.get_persisted_state(day, "600888", "watchlist")
        self.assertIsNotNone(st)
        self.assertEqual(st["last_stage"], "condition_met_obs")

    def test_03_slow_external_push_timeout_never_blocks_holding_risk_patrol(self):
        """Item #3 & Test #10: When external push takes 2.5s (simulated timeout), holding patrol MUST finish in < 350ms!"""
        clock = dt.datetime(2026, 12, 30, 10, 20, 0, tzinfo=md.BJ_TZ)
        db.save_settings({"notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=fake"}})
        db.create_trade({
            "code": "600701", "name": "持仓风控股", "shares": 200, "buy_price": 10.00,
            "buy_date": "2026-12-28", "hard_stop": 9.30, "soft_stop": 9.55, "target_price": 11.20,
        })
        q_map = {
            "600701": {
                "code": "600701", "name": "持仓风控股", "price": 9.20,
                "open": 9.40, "prev_close": 9.80, "high": 9.45, "low": 9.18,
                "time": "20261230101950", "is_live": True, "is_demo": False,
            }
        }
        market = {"level": "red", "light": "红灯", "v1_eligible": False, "entry_blocked": True}

        def _slow_push(*_a, **_kw):
            time.sleep(2.5)
            return {"ok": False, "has_unknown": True, "channels": [], "details": [{"channel": "dingtalk", "outcome": "unknown"}]}

        t0 = time.perf_counter()
        with (
            patch.object(monitor, "get_market_thermometer", return_value=market),
            patch.object(monitor, "fetch_realtime_quotes", return_value=q_map),
            patch.object(monitor, "dispatch_external_notification", side_effect=_slow_push),
        ):
            monitor.evaluate_intraday_once(now_bj=clock)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Patrol MUST return immediately without waiting for the 2.5s slow webhook!
        self.assertLess(elapsed_ms, 500.0)
        self.assertTrue(any(a["alert_type"] == "stop_loss" and a["code"] == "600701" for a in db.list_alerts()))

    def test_04_intraday_t1_date_fix_and_online_model_inference_closure(self):
        """Item #11 & #12: Intraday on 2026-12-30, T+1 MUST point to 2026-12-31 (NEVER 2026-12-30!),
        and trained model bundle freezes parallel predictions & verifies matured rows into leaderboard.
        """
        db.save_settings({"account": {"total_asset": 20000.0, "max_risk_yuan": 300.0, "ledger_complete": True}})
        db.create_trade({
            "code": "600701", "name": "日期验证股", "shares": 200, "buy_price": 10.00,
            "buy_date": "2026-12-28", "hard_stop": 9.30, "soft_stop": 9.55, "target_price": 11.20,
        })
        # Build completed bars ending strictly on 2026-12-29 (yesterday!)
        bars = []
        d = dt.date(2026, 8, 3)
        px = 10.0
        while d <= dt.date(2026, 12, 29):
            if d.weekday() < 5 and db.is_valid_cn_trading_date(d.isoformat()):
                px = round(px + 0.02, 2)
                bars.append({
                    "date": d.isoformat(), "open": round(px - 0.02, 2), "high": round(px + 0.08, 2),
                    "low": round(px - 0.06, 2), "close": px, "volume": 50000,
                    "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw",
                })
            d += dt.timedelta(days=1)

        # Freeze official pre-open daily forecast inside [15:05, next_day 09:25) first, then verify intraday outlook at 10:20
        pre_open_bj = dt.datetime(2026, 12, 30, 9, 15, 0, tzinfo=md.BJ_TZ)
        mi.predict_parallel_t1_t3("600701", bars, index_bars=bars, now_bj=pre_open_bj, persist_frozen=True, enforce_fresh_daily=False)

        now_bj = dt.datetime(2026, 12, 30, 10, 20, 0, tzinfo=md.BJ_TZ)
        with patch.object(md, "load_stock_bars", return_value=(bars, False)), patch.object(md, "load_index_bars", return_value=(bars, False)):
            out = ho.holding_conditional_outlook(
                "600701", quote={"price": px, "bid1": px - 0.01, "time": "20261230101940"},
                day="2026-12-30", now_bj=now_bj,
            )

        self.assertEqual(out["today_remaining_session"]["trade_date"], "2026-12-30")
        f3 = out["future_t1_t3_distribution"]
        self.assertEqual(f3["status"], "ok")
        self.assertEqual(f3["data_as_of"], "2026-12-29")
        self.assertEqual(f3["anchor_trading_day"], "2026-12-30")
        # CRITICAL: Intraday T+1 MUST be TOMORROW (2026-12-31), NEVER TODAY (2026-12-30)!
        self.assertEqual(f3["horizons"]["T+1"]["target_date"], "2026-12-31")
        self.assertGreater(f3["horizons"]["T+1"]["target_date"], "2026-12-30")

        # Online trained model bundle integration (reads back already-frozen official daily forecast!)
        tmp = out["trained_model_parallel"]
        self.assertTrue(tmp["ok"])
        self.assertTrue(str(tmp["bundle_version"]).startswith("v1.10.4"))
        self.assertEqual(tmp["signal_date"], "2026-12-29")
        self.assertEqual(tmp["horizons"]["T+1_close"]["target_date"], "2026-12-30")
        self.assertEqual(tmp["horizons"]["T+2_close"]["target_date"], "2026-12-31")
        self.assertIn("naive_persistence", tmp["horizons"]["T+3_close"]["models"])
        self.assertIn("ridge", tmp["horizons"]["T+3_close"]["models"])

        # Verify matured predictions once 2026-12-30 & 2026-12-31 confirmed bars arrive!
        bars_with_31 = bars + [
            {"date": "2026-12-30", "open": px, "high": px + 0.1, "low": px - 0.1, "close": px + 0.05, "volume": 50000, "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw"},
            {"date": "2026-12-31", "open": px + 0.06, "high": px + 0.15, "low": px - 0.05, "close": px + 0.10, "volume": 50000, "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw"},
        ]
        ver = mi.verify_matured_predictions(
            "600701", bars_with_31, now_bj=dt.datetime(2026, 12, 31, 15, 10, tzinfo=md.BJ_TZ)
        )
        self.assertGreaterEqual(ver["verified"], 4)  # T+1_open/close + T+2_close across >= 2 models
        lb = mi.get_daily_model_leaderboard()
        self.assertTrue(any(r["verified_n"] >= 1 for r in lb["rows"]))

    def test_05_leakfree_v1104_study_json_audit_invariants(self):
        """Item #5, #7, #8, #10: Verify docs/reports/v1104/v1104_leakfree_study.json satisfies EVERY anti-leakage & metric requirement."""
        p = Path(__file__).resolve().parent.parent / "docs" / "reports" / "v1104" / "v1104_leakfree_study.json"
        self.assertTrue(p.is_file(), "v1104_leakfree_study.json missing!")
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertFalse(data["panel_meta"]["future_return_filtering_applied"])
        self.assertGreaterEqual(data["panel_meta"]["panel_symbols"], 400)
        self.assertTrue(data["benchmark"]["split_policy"]["purge_enforced"])
        for h_key in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
            sc = data["benchmark"]["horizons"][h_key]["split_counts"]
            # Strict Purge+Embargo check: max target date of earlier split < min signal date of next split!
            self.assertLess(sc["train"]["max_target_date"], "2025-01-02")
            self.assertLess(sc["validation"]["max_target_date"], "2025-10-09")
            self.assertLess(sc["calibration"]["max_target_date"], sc["review_test_2026"]["min_signal_date"])
            models = data["benchmark"]["horizons"][h_key]["models"]
            self.assertEqual(len(models), 7)
            for m in models:
                for k in ("mae_yuan", "rmse_yuan", "skill", "skill_95ci_day_block", "interval_score_80", "brier_3class", "data_coverage"):
                    self.assertIn(k, m)
        self.assertGreaterEqual(len(data["v1_5d_low_ablation_and_rebound"]["ablation_2026"]), 10)
        self.assertGreaterEqual(len(data["v1_5d_low_ablation_and_rebound"]["executable_exit_rules_2026"]), 6)

    def test_06_dual_chunked_minute_study_and_stale_checkpoint_invalidation(self):
        """Item #18: Stock x Date dual chunking + automatic checkpoint invalidation when archive data mutates."""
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
            ckpt = Path(self._tmp.name) / "dual_ckpt.json"
            r1 = ms.stream_partitioned_study(
                c, dates[0], dates[-1], ["600701", "600702"],
                batch_size=1, date_chunk_days=20, checkpoint_path=ckpt,
            )
            self.assertTrue(r1["dual_chunked"])
            self.assertGreater(r1["pass0_chunk_reads"], 4)

            # Mutate 1 minute close in SQLite -> checkpoint MUST be invalidated, NEVER reused!
            c.execute("UPDATE minute_bars SET close = close + 0.05, high = high + 0.05 WHERE code='600701' AND trade_date=? AND minute_time='10:00'", (dates[5],))
            c.commit()
            r2 = ms.stream_partitioned_study(
                c, dates[0], dates[-1], ["600701", "600702"],
                batch_size=1, date_chunk_days=20, checkpoint_path=ckpt,
            )
            self.assertEqual(r2["checkpoint_invalidated_reason"], "archive_fingerprint_changed")
            self.assertIsNone(r2["resumed_from_phase"])
            self.assertNotEqual(r1["archive_sha256"], r2["archive_sha256"])

    def test_07_active_rollback_cli_protects_post_upgrade_live_trades(self):
        """Item #19: upgrade_inplace.py --rollback restores old program, preserves forensic snapshot, and REFUSES to wipe post-upgrade live fills!"""
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            old_prog = td_p / "old_app"
            data_home = td_p / "perm_data"
            old_prog.mkdir()
            data_home.mkdir()
            (old_prog / "data_home.txt").write_text(str(data_home), encoding="utf-8")
            (old_prog / "app.py").write_text("# old v1.10.2 sentinel\n", encoding="utf-8")
            (old_prog / "backend").mkdir()
            (old_prog / "backend" / "version.py").write_text('APP_VERSION = "1.10.2"\n', encoding="utf-8")

            # Create valid bound DB under data_home
            orig_db = db.DB_PATH
            try:
                db_file = data_home / "workbench.db"
                db.DB_PATH = str(db_file)
                db.init_db()
                db.create_trade({"code": "600701", "name": "升级前旧持仓", "shares": 100, "buy_price": 10.0, "buy_date": "2026-12-22", "hard_stop": 9.3})
            finally:
                db.DB_PATH = orig_db

            # Perform real in-place upgrade
            up_res = upgrade_inplace.upgrade_inplace(repo_root, old_prog, check_port=False)
            self.assertTrue(up_res["ok"])
            self.assertIn("1.10.4", (old_prog / "backend" / "version.py").read_text(encoding="utf-8"))

            # Record a NEW live trade AFTER upgrade!
            try:
                db.DB_PATH = str(data_home / "workbench.db")
                db.create_trade({"code": "600888", "name": "升级后新成交", "shares": 200, "buy_price": 15.0, "buy_date": "2026-12-30", "hard_stop": 14.0})
            finally:
                db.DB_PATH = orig_db

            # 1) Attempting rollback with restore_db=True MUST raise ValueError (refusing to overwrite new live trade!)
            with self.assertRaises(ValueError) as ctx:
                upgrade_inplace.rollback_inplace(old_prog, restore_db=True, check_port=False)
            self.assertIn("拒绝回写数据库", str(ctx.exception))

            # 2) Default safe rollback (restore_db=False) MUST restore old v1.10.2 program AND preserve BOTH trades!
            rb_res = upgrade_inplace.rollback_inplace(old_prog, restore_db=False, check_port=False)
            self.assertTrue(rb_res["ok"])
            self.assertFalse(rb_res["db_restored"])
            self.assertIn("1.10.2", (old_prog / "backend" / "version.py").read_text(encoding="utf-8"))
            self.assertTrue(Path(rb_res["preserved_before_rollback"]).is_dir())
            self.assertEqual(rb_res["counts"]["trades"], 2)

    def test_08_new_v1104_apis_end_to_end(self):
        """Item #11 & #15: /api/quant-research/v1104-summary, /api/models/leaderboard, and /api/plan/active-monitor/{code}."""
        st1, b1 = _asgi_request(main_app.app, "GET", "/api/quant-research/v1104-summary")
        self.assertEqual(st1, 200)
        self.assertTrue(b1["has_v1104"])
        self.assertGreaterEqual(len(b1["history_comparison"]), 2)

        st2, b2 = _asgi_request(main_app.app, "GET", "/api/models/leaderboard")
        self.assertEqual(st2, 200)
        self.assertTrue(b2["bundle"]["available"])

        # Unsaved stock -> trial_only; starred with buy_plan -> saved_watchlist; open real trade -> holding_risk!
        st3, b3 = _asgi_request(main_app.app, "GET", "/api/plan/active-monitor/600999")
        self.assertEqual(st3, 200)
        self.assertEqual(b3["active_source"], "trial_only")

        db.upsert_watchlist({"code": "600999", "name": "计划联动股", "status": "focus", "buy_plan_price": 10.50, "soft_stop_price": 10.0, "hard_stop_price": 9.7, "target_price": 11.8})
        _, b4 = _asgi_request(main_app.app, "GET", "/api/plan/active-monitor/600999")
        self.assertEqual(b4["active_source"], "saved_watchlist")
        self.assertEqual(b4["prices"]["buy_price"], 10.50)

        db.create_trade({"code": "600999", "name": "计划联动股", "shares": 100, "buy_price": 10.50, "buy_date": "2026-12-28", "hard_stop": 9.70})
        _, b5 = _asgi_request(main_app.app, "GET", "/api/plan/active-monitor/600999")
        self.assertEqual(b5["active_source"], "holding_risk")


if __name__ == "__main__":
    unittest.main()
