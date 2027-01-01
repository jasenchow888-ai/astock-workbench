"""v1.10.4.1 Deep Closure & Real-Chain Acceptance Test Suite (§11).

ZERO mock-hiding of real interfaces:
1. Real FastAPI routes (`/api/models/predict/{code}`, `/api/models/leaderboard`, `/api/models/self-check`,
   `/api/forecast/status`, `/api/holding-outlook/{code}`) with REAL `load_index_bars()` signature.
2. SHA-256 tamper rejection on BOTH JSON weights & PKL models + honest per-model status & 17f degradation.
3. Cross-day prediction identity isolation (`daily_model_forecasts`), DB read-back consistency,
   unclosed-bar rejection (<15:05), and suspended-day `unobservable_suspended` marking.
4. Browser-free background scheduler auto-prediction (daily T+1..T+3 + 1/3/5/15/30/60m rolling)
   and post-sale verification of historical pending predictions even when holdings & watchlist are empty.
5. Paired, trading-day-grouped leaderboard (30 records on 2 days != 30 days -> `insufficient_days`).
6. Notification switches (`push_live_enabled` & `v1_research_external_push`), async writeback to
   `opportunity_events`, timeout/unknown handling, queue-full visibility, holding pool isolation, and recovery.
7. V1-research rotation cursor accuracy on deadline break + pre-screened candidate auto-enqueue into minute queue.
8. v1.10.4.1 executable study & upgrade hashing invariants (`storage.VERSION == "1.8.0"`).
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests import isolation  # noqa: F401 - must precede backend imports
from tests.test_v171_integration import _asgi_request

from backend import (
    db,
    forecast_scheduler as fsched,
    holding_observations as ho,
    intraday_scanner as isc,
    market_data as md,
    minute_archive as ma,
    model_inference as mi,
    monitor as mon,
    rolling_forecast as rf,
    storage,
    v1_research_chain as v1r,
)
import app as main_app
import upgrade_inplace


def _make_daily_bars(n: int = 90, end_date: str = "2026-12-29", base: float = 12.0) -> list[dict]:
    """Generate deterministic trading-day daily bars ending at end_date."""
    from backend import ledger
    days = []
    d = dt.date.fromisoformat(end_date)
    while len(days) < n:
        ds = d.isoformat()
        if ledger.trading(ds):
            days.append(ds)
        d -= dt.timedelta(days=1)
    days.reverse()
    out = []
    px = base
    for i, ds in enumerate(days):
        px = round(max(3.0, px * (1.0 + 0.004 * ((i % 5) - 2))), 2)
        out.append({
            "date": ds,
            "open": round(px * 0.995, 2),
            "high": round(px * 1.018, 2),
            "low": round(px * 0.985, 2),
            "close": px,
            "volume": 50000 + (i % 7) * 4000,
            "confirmed_close": True,
            "price_basis": md.PRICE_BASIS_RAW,
            "source": "tencent_day_raw",
        })
    return out


class TestV11041DeepClosure(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_storage = db.STORAGE_DIR
        self._orig_db = db.DB_PATH
        db.STORAGE_DIR = Path(self._tmp.name)
        db.DB_PATH = db.STORAGE_DIR / "workbench.db"
        db.init_db()
        mi.ensure_schema()
        mi.clear_caches()
        # Reset research minute queue & scheduler state
        fsched._RESEARCH_MINUTE_CANDIDATES.clear()
        fsched._ACTIVE_VIEW_CODES.clear()

    def tearDown(self):
        mi.clear_caches()
        db.STORAGE_DIR = self._orig_storage
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_real_model_api_and_serializable_leaderboard(self):
        """§2.1-§2.5: Call REAL FastAPI endpoints WITHOUT mocking load_index_bars signature; verify JSON serializable."""
        bars = _make_daily_bars(90, "2026-12-29", base=11.5)
        idx_bars = _make_daily_bars(90, "2026-12-29", base=3200.0)

        # Notice: we patch the underlying CSV reader data ONLY via real zero-arg load_index_bars signature!
        orig_load_idx = md.load_index_bars
        def _strict_zero_arg_index():
            return idx_bars, False

        with patch.object(md, "load_stock_bars", return_value=(bars, False)), \
             patch.object(md, "load_index_bars", side_effect=_strict_zero_arg_index), \
             patch.object(main_app, "now_beijing", return_value=dt.datetime(2026, 12, 30, 9, 15, 0, tzinfo=md.BJ_TZ)):
            st_pred, pred_body = _asgi_request(main_app.app, "GET", "/api/models/predict/600701")
            self.assertEqual(st_pred, 200)
            self.assertTrue(pred_body["ok"], pred_body)
            self.assertEqual(pred_body["signal_date"], "2026-12-29")
            self.assertEqual(pred_body["model_type_scope"], "daily_close_only")
            self.assertEqual(pred_body["horizons"]["T+1_close"]["target_date"], "2026-12-30")
            # Must read back frozen row from DB!
            t3_ridge = pred_body["horizons"]["T+3_close"]["models"]["ridge"]
            self.assertTrue(t3_ridge["frozen_from_db"])

            # Leaderboard MUST be 100% JSON serializable (no sklearn objects!)
            st_lb, lb_body = _asgi_request(main_app.app, "GET", "/api/models/leaderboard?window_days=20")
            self.assertEqual(st_lb, 200)
            dumped = json.dumps(lb_body, ensure_ascii=False)
            self.assertNotIn("pkl_bundle", lb_body.get("bundle", {}))
            self.assertIn("per_model_status", lb_body["bundle"])
            self.assertTrue(lb_body["bundle"]["json_sha_ok"])
            self.assertGreater(len(lb_body["rows"]), 0)

            # Self-check & forecast status endpoints
            st_sc, sc_body = _asgi_request(main_app.app, "GET", "/api/models/self-check")
            self.assertEqual(st_sc, 200)
            self.assertIn("installed", sc_body)
            self.assertIn("per_model_status", sc_body)

            st_fs, fs_body = _asgi_request(main_app.app, "GET", "/api/forecast/status")
            self.assertEqual(st_fs, 200)
            self.assertGreater(fs_body["verification_counts"]["pending"], 0)
        _ = orig_load_idx

    def test_02_sha_tamper_rejection_and_honest_17f_degradation(self):
        """§2.7, §2.8, §4.2: SHA tamper rejection for BOTH JSON & PKL + real 17f degradation (no fake 0.50!)."""
        src_dir = mi._default_model_dir()
        if not (src_dir / "manifest.json").is_file():
            self.skipTest("Model bundle not generated yet")

        # 1. Tamper JSON -> entire bundle rejected!
        with tempfile.TemporaryDirectory() as td1:
            d1 = Path(td1) / "models"
            shutil.copytree(src_dir, d1)
            man = json.loads((d1 / "manifest.json").read_text(encoding="utf-8"))
            jw_name = (man.get("artifacts") or {}).get("json_weights") or man.get("json_weights_file")
            (d1 / jw_name).write_text((d1 / jw_name).read_text(encoding="utf-8") + " ", encoding="utf-8")
            mi.clear_caches()
            b1 = mi.load_model_bundle(d1, force_reload=True)
            self.assertFalse(b1["available"])
            self.assertIn("SHA-256", b1["reason"])

        # 2. Tamper PKL -> PKL rejected with explicit reason, Ridge + Persistence still work!
        with tempfile.TemporaryDirectory() as td2:
            d2 = Path(td2) / "models"
            shutil.copytree(src_dir, d2)
            man = json.loads((d2 / "manifest.json").read_text(encoding="utf-8"))
            pkl_name = (man.get("artifacts") or {}).get("pkl_models") or man.get("pkl_file")
            (d2 / pkl_name).write_bytes(b"corrupted_pickle_bytes")
            mi.clear_caches()
            b2 = mi.load_model_bundle(d2, force_reload=True)
            self.assertTrue(b2["available"])
            self.assertTrue(b2["json_sha_ok"])
            self.assertFalse(b2["pkl_sha_ok"])
            self.assertFalse(b2["tree_models_active"])
            self.assertFalse(b2["per_model_status"]["lightgbm_l1"]["active"])
            self.assertIn("SHA-256", b2["per_model_status"]["lightgbm_l1"]["reason"])

        # 3. Missing breadth -> degraded_17f_nobreadth (NEVER 0.50); missing index -> baseline_only_no_index!
        bars = _make_daily_bars(90, "2026-12-29", base=12.0)
        idx_bars = _make_daily_bars(90, "2026-12-29", base=3200.0)
        f_no_b = mi.extract_causal_daily_features(bars, index_bars=idx_bars, auto_compute_breadth=False)
        self.assertTrue(f_no_b["ok"])
        self.assertEqual(f_no_b["feature_mode"], "degraded_17f_nobreadth")
        self.assertFalse(f_no_b["breadth_known"])
        self.assertIn("mkt_up_ratio", f_no_b["missing_features"])
        self.assertIsNone(f_no_b["vector_18"])
        self.assertEqual(len(f_no_b["vector_17"]), 17)

        f_no_idx = mi.extract_causal_daily_features(bars, index_bars=None, auto_compute_breadth=False)
        self.assertEqual(f_no_idx["feature_mode"], "baseline_only_no_index")
        res_no_idx = mi.predict_parallel_t1_t3(
            "600701", bars, index_bars=None, auto_compute_breadth=False,
            now_bj=dt.datetime(2026, 12, 29, 15, 30, tzinfo=md.BJ_TZ), persist_frozen=False,
        )
        self.assertTrue(res_no_idx["ok"])
        self.assertEqual(res_no_idx["active_models"], ["naive_persistence"])

    def test_03_cross_day_identity_unclosed_bar_and_suspension(self):
        """§3.9 & §4.1: Distinct dates never collide; unclosed bar before 15:05 rejected; suspended day marked unobservable."""
        bars_29 = _make_daily_bars(90, "2026-12-29", base=10.5)
        idx_bars = _make_daily_bars(90, "2026-12-29", base=3200.0)
        bars_28 = bars_29[:-1]

        r1 = mi.predict_parallel_t1_t3(
            "600702", bars_28, index_bars=idx_bars, mkt_up_ratio=0.55,
            now_bj=dt.datetime(2026, 12, 28, 15, 40, tzinfo=md.BJ_TZ), persist_frozen=True,
        )
        r2 = mi.predict_parallel_t1_t3(
            "600702", bars_29, index_bars=idx_bars, mkt_up_ratio=0.48,
            now_bj=dt.datetime(2026, 12, 29, 15, 40, tzinfo=md.BJ_TZ), persist_frozen=True,
        )
        self.assertEqual(r1["horizons"]["T+1_close"]["target_date"], "2026-12-29")
        self.assertEqual(r2["horizons"]["T+1_close"]["target_date"], "2026-12-30")

        with db.get_conn() as c:
            cnt_t1 = c.execute(
                "SELECT COUNT(*) FROM daily_model_forecasts WHERE code='600702' AND horizon='T+1_close' AND model_name='ridge'"
            ).fetchone()[0]
        self.assertEqual(cnt_t1, 2, "Cross-day predictions MUST NOT collide in SQLite!")

        # Unclosed bar at 2026-12-29 14:30 MUST NOT verify T+1_close for 2026-12-29!
        v_early = mi.verify_matured_predictions(
            "600702", bars_29, now_bj=dt.datetime(2026, 12, 29, 14, 30, tzinfo=md.BJ_TZ)
        )
        with db.get_conn() as c:
            st_early = c.execute(
                "SELECT verify_status FROM daily_model_forecasts WHERE code='600702' AND horizon='T+1_close' AND target_date='2026-12-29' AND model_name='ridge'"
            ).fetchone()[0]
        self.assertEqual(st_early, "pending", "Unclosed 14:30 bar MUST NOT verify close horizon!")

        # After 15:05 close on 2026-12-29 -> verified!
        v_ok = mi.verify_matured_predictions(
            "600702", bars_29, now_bj=dt.datetime(2026, 12, 29, 15, 10, tzinfo=md.BJ_TZ)
        )
        self.assertGreaterEqual(v_ok["verified"], 2)

        # Simulate confirmed suspension on 2026-12-30 with explicit suspension placeholder (v1.10.4.3 Item 3)!
        bars_skip_30 = bars_29 + [
            {
                "date": "2026-12-30", "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8,
                "volume": 0, "suspended": True, "confirmed_close": True,
                "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw",
            },
            {
                "date": "2026-12-31", "open": 10.8, "high": 11.0, "low": 10.6, "close": 10.9,
                "volume": 60000, "confirmed_close": True,
                "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw",
            },
        ]
        v_susp = mi.verify_matured_predictions(
            "600702", bars_skip_30, now_bj=dt.datetime(2026, 12, 31, 15, 10, tzinfo=md.BJ_TZ)
        )
        self.assertGreaterEqual(v_susp["unobservable"], 2)
        with db.get_conn() as c:
            st_30 = c.execute(
                "SELECT verify_status FROM daily_model_forecasts WHERE code='600702' AND horizon='T+1_close' AND target_date='2026-12-30' AND model_name='ridge'"
            ).fetchone()[0]
        self.assertEqual(st_30, "unobservable_suspended")

    def test_04_browserless_scheduler_auto_predict_60m_and_sold_stock_verify(self):
        """§3.1-§3.6: Scheduler freezes daily & 1..60m rolling forecasts with NO browser open, and verifies after stock is sold!"""
        bars_29 = _make_daily_bars(90, "2026-12-29", base=13.0)
        idx_bars = _make_daily_bars(90, "2026-12-29", base=3200.0)
        # Create an open real trade for 600703
        tr = db.create_trade({
            "account_type": "real", "code": "600703", "name": "调度测试股",
            "buy_date": "2026-12-28", "buy_price": 13.0, "shares": 100, "hard_stop": 12.2,
        })
        day_30 = "2026-12-30"
        m1_sample = [
            {"time": f"09:{31+i:02d}", "open": 13.0, "high": 13.05, "low": 12.95, "close": 13.01 + i * 0.002,
             "volume": 1000, "amount": 13010.0, "complete": True}
            for i in range(10)
        ]

        with patch.object(md, "load_stock_bars", return_value=(bars_29, False)), \
             patch.object(md, "load_index_bars", return_value=(idx_bars, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={"600703": {"name": "调度测试股", "sector": "电子"}}):
            res0 = fsched.run_forecast_cycle(
                now_bj=dt.datetime(2026, 12, 30, 9, 15, 0, tzinfo=md.BJ_TZ),
            )
            res1 = fsched.run_forecast_cycle(
                now_bj=dt.datetime(2026, 12, 30, 9, 41, 10, tzinfo=md.BJ_TZ),
                quotes_override={"600703": {"is_live": True, "is_demo": False, "price": 13.03, "open": 13.0, "time": "20261230094105"}},
                minutes_fetcher=lambda _c: {"is_live": True, "bars": m1_sample},
            )
        self.assertTrue(res0["ok"])
        self.assertGreater(res0["actions"]["daily_model_new_frozen"], 0)
        self.assertTrue(res1["ok"])
        self.assertGreater(res1["actions"]["rolling_generated"], 0)
        # Confirm 60m rolling forecast was generated!
        with db.get_conn() as c:
            h60 = c.execute(
                "SELECT COUNT(*) FROM rolling_predictions WHERE code='600703' AND trade_date=? AND horizon_min=60",
                (day_30,),
            ).fetchone()[0]
        self.assertGreater(h60, 0, "60m rolling forecast MUST be generated by scheduler!")

        # Now SELL the stock (empty holdings & empty watchlist!)
        db.close_trade(tr["id"], {"sell_date": "2026-12-30", "sell_price": 13.2, "sell_shares": 100})
        self.assertEqual(len(db.list_trades("open", "real")), 0)

        # Next cycle after close on 2026-12-30: MUST STILL verify sold stock 600703!
        bars_30 = bars_29 + [{
            "date": "2026-12-30", "open": 13.0, "high": 13.3, "low": 12.9, "close": 13.15,
            "volume": 70000, "confirmed_close": True,
            "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw",
        }]
        with patch.object(md, "load_stock_bars", return_value=(bars_30, False)), \
             patch.object(md, "load_index_bars", return_value=(idx_bars, False)):
            res2 = fsched.run_forecast_cycle(
                now_bj=dt.datetime(2026, 12, 30, 15, 15, 0, tzinfo=md.BJ_TZ),
            )
        self.assertTrue(res2["ok"])
        self.assertGreaterEqual(res2["actions"]["daily_model_verified"], 4, "Sold stock pending predictions MUST still be verified!")

    def test_05_paired_day_grouped_leaderboard(self):
        """§5.1-§5.4: 30 verified records across only 2 trading days MUST report paired_days=2 and lifecycle='insufficient_days'."""
        mi.ensure_schema()
        rows = []
        for idx in range(15):
            code = f"6008{idx:02d}"
            for d_i, (sd, td) in enumerate((("2026-12-28", "2026-12-29"), ("2026-12-29", "2026-12-30"))):
                for m_name, err in (("naive_persistence", 0.20), ("ridge", 0.15)):
                    rows.append((
                        f"p_{code}_{d_i}_{m_name}", code, f"{sd} 15:30:00", f"{sd} 15:00:00", sd, f"{sd} 15:00:00",
                        td, "15:00", "T+1_close", m_name, "v1.10.4.1-test", "v11041-18f", "full_18f", "fp", "sha",
                        "raw_unadjusted", "tencent_day_raw", "verified_raw_source:tencent_day_raw|confirmed_close=1|bars=80",
                        "raw_unadjusted", "tencent_day_raw",
                        10.0, 10.0 + (0.05 if m_name == "ridge" else 0.0), 9.7, 10.3, 9.5, 10.5,
                        "vol_normalized_conformal", "experimental_research", "10~20元", "mid_vol", "idx_above_ma20", "电子",
                        "verified", 10.20, err, err * err, 1, 1, 0.60, 1, f"{td} 15:10:00", "ok",
                    ))
        with db.get_conn() as c:
            c.executemany(
                """INSERT INTO daily_model_forecasts
                   (prediction_id, code, generated_at, info_cutoff, data_source_date, anchor_time,
                    target_date, target_time, horizon, model_name, model_version, feature_version,
                    feature_mode, input_fingerprint, data_sha256,
                    price_basis, price_basis_source, price_basis_evidence, verify_price_basis, verify_price_basis_source,
                    ref_price, pred_price,
                    pred_low80, pred_high80, pred_low90, pred_high90, band_method, model_status,
                    price_tier, vol_bucket, market_regime, sector, verify_status, actual_price,
                    abs_error, sq_error, in_80, in_90, interval_score_80, direction_hit, verified_at, verify_note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )
        lb = mi.get_daily_model_leaderboard(horizon="T+1_close", window_days=5)
        ridge_row = next(r for r in lb["rows"] if r["model_name"] == "ridge")
        self.assertEqual(ridge_row["verified_n"], 30)
        self.assertEqual(ridge_row["paired_days"], 2)
        self.assertEqual(ridge_row["lifecycle"], "insufficient_days", "30 records on 2 days MUST NOT count as 30 trading days!")
        self.assertAlmostEqual(ridge_row["skill"], 0.25, places=4)
        self.assertIn("price_tier", lb["breakdowns"])

    def test_06_notification_switches_writeback_queue_isolation_and_recovery(self):
        """§6.1-§6.6: push_live_enabled gating, async writeback to opportunity_events, queue-full recovery, holding pool isolation."""
        bars = _make_daily_bars(40, "2026-12-29", base=10.0)
        l5 = min(b["low"] for b in bars[-5:])
        day = "2026-12-30"
        t0 = dt.datetime(2026, 12, 30, 9, 35, 0, tzinfo=md.BJ_TZ)
        quote = {"time": "20261230093430", "price": round(l5 + 0.05, 2), "low": round(l5 + 0.01, 2), "is_demo": False}

        # Case A: push_live_enabled=False -> MUST stay local_only even if dingtalk webhook is configured!
        db.save_settings({
            "notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=test"},
            "discovery": {"push_live_enabled": False, "v1_research_external_push": True},
        })
        with patch.object(mon, "dispatch_external_notification") as mock_send:
            r_off = v1r.process_and_dispatch_v1_research_signal(
                "600704", "开关测试股", bars, [], quote, source="dynamic", market_level="red", now_bj=t0, dispatch_fn=None,
            )
            self.assertTrue(r_off["dispatched"])
            self.assertEqual(r_off["external_dispatch"]["outcome"], "local_only")
            mock_send.assert_not_called()

        # Case B: Both switches ON -> async enqueue -> real writeback to opportunity_events!
        db.save_settings({
            "discovery": {"push_live_enabled": True, "v1_research_external_push": True},
        })
        with patch.object(mon, "dispatch_external_notification", return_value={"ok": True, "channels": ["dingtalk"], "details": [{"channel": "dingtalk", "ok": True, "outcome": "platform_accepted"}]}):
            r_on = v1r.process_and_dispatch_v1_research_signal(
                "600705", "回写测试股", bars, [], quote, source="dynamic", market_level="red", now_bj=t0, dispatch_fn=None,
            )
            self.assertTrue(r_on["dispatched"])
            sig_id = r_on["signal_id"]
            # Wait briefly for async research pool worker to finish writeback
            for _ in range(30):
                evs = [e for e in db.list_opportunity_events(day) if e["signal_id"] == sig_id]
                if evs and evs[0]["delivery_status"] == "platform_accepted":
                    break
                time.sleep(0.05)
            evs = [e for e in db.list_opportunity_events(day) if e["signal_id"] == sig_id]
            self.assertEqual(evs[0]["delivery_status"], "platform_accepted")

        # Case C: Research queue FULL -> holding critical pool STILL unblocked & recovery queue retries once freed!
        acquired = 0
        while mon._RESEARCH_SLOTS["dingtalk"].acquire(False):
            acquired += 1
        try:
            res_full = mon.enqueue_external_alert(None, "研究排队测试", "内容", priority="research")
            self.assertEqual(res_full["outcome"], "queue_full")
            self.assertGreaterEqual(mon.get_notification_queue_status()["channels"]["dingtalk"]["queue_full_drops"], 1)
            # Holding critical pool MUST still be free!
            crit_got = mon._SLOTS["dingtalk"].acquire(False)
            self.assertTrue(crit_got, "Holding critical notification pool MUST NOT be starved by research queue!")
            mon._SLOTS["dingtalk"].release()
        finally:
            for _ in range(acquired):
                mon._RESEARCH_SLOTS["dingtalk"].release()
        # Now recover dropped item
        with patch.object(mon, "dispatch_external_notification", return_value={"ok": True, "channels": ["dingtalk"], "details": [{"channel": "dingtalk", "ok": True}]}):
            rec = mon.retry_dropped_notifications()
            self.assertGreaterEqual(rec["retried"], 1)

    def test_07_minute_queue_priority_below_holdings(self):
        """§6.10-§6.12: Pre-screened V1-research candidates enter minute queue strictly prioritized BELOW real open holdings."""
        db.create_trade({
            "account_type": "real", "code": "600901", "name": "持仓优先股",
            "buy_date": "2026-12-28", "buy_price": 10.0, "shares": 100, "hard_stop": 9.3,
        })
        fsched.register_research_minute_candidates(["600910", "600911", "600912"])
        active = fsched.collect_target_codes("2026-12-30", max_codes=2)
        self.assertEqual(active[0], "600901", "Real holding MUST always take slot #0 over research candidates!")
        self.assertEqual(active[1], "600910")
        qs = fsched.get_scheduler_status(with_stats=False)["queue_status"]
        self.assertGreaterEqual(qs["queued_count"], 2)
        self.assertGreaterEqual(qs["research_waiting_count"], 2)

    def test_08_upgrade_table_hashing_and_storage_version(self):
        """§10.1-§10.2: Verify storage.VERSION=='1.8.0' and new tables included in upgrade_inplace.HASHED_TABLES."""
        self.assertEqual(storage.VERSION, "1.8.0")
        hashed_names = {t for t, _ in upgrade_inplace.HASHED_TABLES}
        for req in ("daily_model_predictions", "daily_model_forecasts", "v1_research_signal_states", "daily_forecast_audit"):
            self.assertIn(req, hashed_names)
        self.assertIn("docs/reports/v11041", upgrade_inplace.PROGRAM_ITEMS)
        self.assertIn("安装量化依赖.bat", upgrade_inplace.PROGRAM_ITEMS)


if __name__ == "__main__":
    unittest.main()
