"""v1.9.4 Integrated Quant Suite Acceptance Tests (Chapters 2, 3, 4, 5, 6, 7, 8, 12, 17)."""

import datetime as dt
import os
import tempfile
import threading
import unittest

from tests import test_v172_regression as _base  # noqa: F401 - ensures isolated test root

import app as main_app
from backend import (
    db,
    intraday_scanner as scan_mod,
    market_data as md_mod,
    minute_archive as ma_mod,
    rolling_forecast as rf_mod,
)
from tests.test_v171_integration import _asgi_request


def _bj(date_str: str, h: int, m: int, s: int = 0) -> dt.datetime:
    y, mo, d = [int(x) for x in date_str.split("-")]
    return dt.datetime(y, mo, d, h, m, s, tzinfo=md_mod.BJ_TZ)


class V194QuantSuiteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self._tmp.name, "test_v194.db")
        db.init_db()
        rf_mod.ensure_schema()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_unlimited_default_obs_quota_custom_cap_overflow_and_state_escalation(self):
        """Chapter 2.2 & 2.3: 默认观察配额不限(0)、自定义上限记溢出、状态升级/失效重武装不受同级去重拦截。"""
        day = "2026-12-30"
        # 1) Default obs_daily_max_alerts == 0 allows 10 distinct observation alerts & consumes 0 formal quota/cash!
        for i in range(10):
            c = f"6001{i:02d}"
            r = db.reserve_opportunity_event(
                {
                    "signal_id": f"{day}:{c}:obs1",
                    "trade_date": day,
                    "code": c,
                    "name": f"观察股{i}",
                    "status": "countertrend_local",
                    "delivery_status": "local_only",
                    "event_stage": "approaching",
                    "payload": {"event_stage": "approaching"},
                },
                observation_mode=True,
            )
            self.assertTrue(r["ok"], f"Default unlimited quota failed on #{i}: {r}")
        q = db.get_quota_usage(day, include_shadow=True)
        self.assertEqual(q["total_used"], 0)
        self.assertEqual(q["observation_used"], 10)
        self.assertEqual(db.get_active_reserved_cash(day, include_shadow=True)[0], 0.0)

        # 2) State escalation on same stock: approaching(10) -> duplicate blocked, stabilized(30) allowed, voided(90) resets -> approaching allowed!
        r_dup = db.reserve_opportunity_event(
            {
                "signal_id": f"{day}:600100:obs_dup",
                "trade_date": day,
                "code": "600100",
                "status": "countertrend_local",
                "event_stage": "approaching",
                "payload": {"event_stage": "approaching"},
            },
            observation_mode=True,
        )
        self.assertFalse(r_dup["ok"])
        self.assertEqual(r_dup["reason"], "obs_per_code_dedup")

        r_esc = db.reserve_opportunity_event(
            {
                "signal_id": f"{day}:600100:obs_esc",
                "trade_date": day,
                "code": "600100",
                "status": "countertrend_local",
                "event_stage": "stabilized",
                "payload": {"event_stage": "stabilized"},
            },
            observation_mode=True,
        )
        self.assertTrue(r_esc["ok"], f"Escalation approaching->stabilized should pass: {r_esc}")

        r_void = db.reserve_opportunity_event(
            {
                "signal_id": f"{day}:600100:obs_void",
                "trade_date": day,
                "code": "600100",
                "status": "countertrend_local",
                "event_stage": "voided",
                "payload": {"event_stage": "voided"},
            },
            observation_mode=True,
        )
        self.assertTrue(r_void["ok"])

        r_rearm = db.reserve_opportunity_event(
            {
                "signal_id": f"{day}:600100:obs_rearm",
                "trade_date": day,
                "code": "600100",
                "status": "countertrend_local",
                "event_stage": "approaching",
                "payload": {"event_stage": "approaching"},
            },
            observation_mode=True,
        )
        self.assertTrue(r_rearm["ok"], "Fresh valid signal after voided MUST be allowed!")

        # 3) Custom cap = 2 on a fresh day records overflow candidate in opportunity_events!
        db.save_settings({"discovery": {"obs_daily_max_alerts": 2}})
        day2 = "2026-12-31"
        for idx, c in enumerate(("600201", "600202", "600203")):
            res = db.reserve_opportunity_event(
                {
                    "signal_id": f"{day2}:{c}:obs",
                    "trade_date": day2,
                    "code": c,
                    "status": "countertrend_local",
                    "event_stage": "entry_ready",
                    "payload": {"event_stage": "entry_ready"},
                },
                observation_mode=True,
            )
            if idx < 2:
                self.assertTrue(res["ok"])
            else:
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], "obs_quota_full")
                self.assertTrue(res["overflow_recorded"])
        evs = db.list_opportunity_events(day2)
        self.assertTrue(any(e["code"] == "600203" and e["status"] == "obs_quota_overflow" for e in evs))

    def test_02_rolling_1_3_5_15_30m_causal_forecast_cross_lunch_and_obstacle_hit_order(self):
        """Chapter 4.2, 4.3, 5, 6, 7: 1/3/5/15/30分独立预测、跨午休标记不可混评、先触压/支/同根未知、基准0误差不现inf。"""
        day = "2026-12-30"
        # Build 40 completed 1m bars from 09:31 to 10:10
        bars = []
        px = 10.00
        for i in range(40):
            hh = 9 + (31 + i) // 60
            mm = (31 + i) % 60
            px = round(10.00 + (i * 0.01 if i < 15 else 0.15 - (i - 15) * 0.005), 2)
            bars.append(
                {
                    "time": f"{hh:02d}:{mm:02d}",
                    "open": px,
                    "high": round(px + 0.03, 2),
                    "low": round(px - 0.03, 2),
                    "close": px,
                    "volume": 500,
                    "amount": round(500 * 100 * px, 2),
                    "complete": True,
                }
            )
        # Force 09:42 candle to touch BOTH resistance (10.16) and support (9.95) in same 1m bar!
        bars[11]["high"] = 10.20
        bars[11]["low"] = 9.90

        ob = {"bids": [{"vol": 300}, {"vol": 200}], "asks": [{"vol": 100}, {"vol": 150}]}
        # Generate forecasts strictly at cutoff 09:40 (using ONLY first 10 bars -> zero lookahead!)
        gen = rf_mod.generate_rolling_forecasts(
            "600701", day, bars[:10], now_bj=_bj(day, 9, 40, 5),
            support_level=9.95, resistance_level=10.16, orderbook=ob,
        )
        self.assertEqual(len(gen), 5)
        self.assertEqual([g["horizon_min"] for g in gen], [1, 3, 5, 15, 30])
        self.assertIsNotNone(gen[0]["vwap"])
        self.assertGreater(gen[0]["obi"], 0)
        # 1m/3m are experimental_micro; 5/15/30m are intraday_rolling
        self.assertEqual(gen[0]["tier"], "experimental_micro")
        self.assertEqual(gen[2]["tier"], "intraday_rolling")

        # Cross-lunch forecast at 11:25 -> 15m/30m MUST be marked cross-session unverifiable!
        lunch_bars = [{"time": "11:24", "open": 10.0, "high": 10.02, "low": 9.98, "close": 10.0, "volume": 100, "amount": 100000.0, "complete": True},
                      {"time": "11:25", "open": 10.0, "high": 10.02, "low": 9.98, "close": 10.01, "volume": 100, "amount": 100100.0, "complete": True}]
        gen_lunch = rf_mod.generate_rolling_forecasts("600701", day, lunch_bars, now_bj=_bj(day, 11, 25, 5))
        by_h_lunch = {g["horizon_min"]: g for g in gen_lunch}
        self.assertEqual(by_h_lunch[5]["is_cross_session"], 0)
        self.assertEqual(by_h_lunch[15]["is_cross_session"], 1)
        self.assertEqual(by_h_lunch[15]["status"], "unverifiable")

        # Verify all 5 forecasts once bars up to 10:10 arrive!
        ver = rf_mod.verify_pending_predictions("600701", day, bars, now_bj=_bj(day, 10, 10, 5))
        self.assertEqual(ver["verified"], 5)

        summ = rf_mod.get_stock_rolling_summary("600701", day)
        # On 3m horizon (09:40 -> 09:43), 09:42 touched BOTH R and S in the same 1m bar -> both_same_bar_unknown!
        h3 = next(r for r in summ["history"] if r["horizon_min"] == 3 and r["data_cutoff_time"] == "09:40")
        self.assertEqual(h3["obstacle_outcome"], "both_same_bar_unknown")

        # Baseline MAE == 0 edge case: flat price -> skill MUST be None & baseline_zero_error=True (no ZeroDivision/inf!)
        flat_bars = [
            {"time": f"13:{m:02d}", "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 100, "amount": 100000.0, "complete": True}
            for m in range(1, 10)
        ]
        rf_mod.generate_rolling_forecasts("600702", day, flat_bars[:3], now_bj=_bj(day, 13, 3, 5), horizons=(1,))
        rf_mod.verify_pending_predictions("600702", day, flat_bars, now_bj=_bj(day, 13, 9, 5))
        lb_flat = rf_mod.compute_leaderboard(code="600702")
        h1_lb = next(x for x in lb_flat["horizons"] if x["horizon_min"] == 1)
        self.assertTrue(h1_lb["baseline_zero_error"])
        self.assertIsNone(h1_lb["skill"])

    def test_03_multi_horizon_leaderboard_registry_and_objective_deviation_attribution(self):
        """Chapter 5.6, 7.3 & 8: 未训练模型保持 data_insufficient；偏差归因客观、不明原因标未知绝不臆测主力。"""
        lb = rf_mod.compute_leaderboard(window_days=20)
        reg = {m["model_id"]: m for m in lb["registry"]}
        for ext_id in ("kalman_trend_ext", "minute_knn_ext", "quantile_reg_ext", "lightgbm_ext"):
            self.assertEqual(reg[ext_id]["status"], "data_insufficient")

        # Deviation with no observable macro/volume/level driver -> MUST say unknown, NEVER '主力洗盘'!
        dev_unk = rf_mod.analyze_deviation(actual_price=9.50, pred_price=10.00, pred_low=9.85, pred_high=10.15)
        self.assertTrue(dev_unk["deviated"])
        self.assertIn("未知", dev_unk["summary"])
        self.assertNotIn("主力吸筹", dev_unk["summary"].replace("严禁主观臆测主力吸筹、洗盘或出货", ""))

        # Deviation with clear drivers -> lists factual drivers!
        dev_drv = rf_mod.analyze_deviation(
            actual_price=9.40, pred_price=10.00, pred_low=9.85, pred_high=10.15,
            market_chg_pct=-1.5, v_ratio=2.8, invalidation_price=9.50, quote_age_sec=45.0,
        )
        self.assertEqual(dev_drv["severity"], "high")
        self.assertIn("大盘同步大幅波动", dev_drv["summary"])
        self.assertIn("跌破原剧本失效位", dev_drv["summary"])

    def test_04_minute_1_to_60m_aggregation_priority_queue_and_v194_apis(self):
        """Chapter 3.1, 3.2 & APIs: 1/3/5/15/30/60m 严格聚合、容量队列优先级、新 API 全链路通过。"""
        day = "2026-12-30"
        bars = [
            {"time": f"{9 + (31 + i)//60:02d}:{(31 + i)%60:02d}", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.05, "volume": 100, "amount": 100500.0}
            for i in range(60)
        ]
        ma_mod.archive_bars("600701", day, bars)
        for pm, exp_n in ((1, 60), (3, 20), (5, 12), (15, 4), (30, 2), (60, 1)):
            agg = ma_mod.aggregate_bars("600701", day, pm)
            self.assertEqual(len(agg), exp_n)
            self.assertTrue(all(x["complete"] and x["amount_complete"] for x in agg))

        # Priority queue capacity limit test
        q = ma_mod.prioritize_minute_targets(
            holdings=["600001", "600002"],
            stars=["600003"],
            active_view=["600004"],
            dynamic_cands=["600005", "600006"],
            capacity=4,
        )
        self.assertEqual(q["active_codes"], ["600001", "600002", "600003", "600004"])
        self.assertEqual(q["queued_codes"], ["600005", "600006"])
        self.assertTrue(q["capacity_limited"])

        # ASGI end-to-end tests for all new v1.9.4 endpoints
        st1, b1 = _asgi_request(main_app.app, "GET", f"/api/stocks/600701/minute-bars?period=15m&trade_date={day}")
        self.assertEqual(st1, 200)
        self.assertEqual(len(b1["bars"]), 4)

        st2, b2 = _asgi_request(main_app.app, "POST", "/api/stocks/600701/rolling-forecast/run", {"trade_date": day, "research": True, "as_of": "10:30:05"})
        self.assertEqual(st2, 200)
        self.assertTrue(b2["ok"])
        self.assertEqual(b2["generated"], 18)
        self.assertEqual(b2["run_mode"], "research")

        st3, b3 = _asgi_request(main_app.app, "GET", f"/api/stocks/600701/trajectory?trade_date={day}")
        self.assertEqual(st3, 200)
        self.assertEqual(len(b3["real_m1_bars"]), 60)
        self.assertIn("rolling", b3)
        self.assertIn("deviation", b3)
        self.assertIn("leaderboard", b3)

        st4, b4 = _asgi_request(main_app.app, "GET", "/api/v19/leaderboard?window_days=20")
        self.assertEqual(st4, 200)
        self.assertEqual(len(b4["horizons"]), 18)

    def test_05_concurrent_db_writes_and_full_day_dynamic_observation_windows(self):
        """Chapter 2.4 & 17: 全天观察时段判断(含午休禁假行情) + 多线程 SQLite 并发写库无锁冲突。"""
        day = "2026-12-30"
        self.assertEqual(scan_mod._observation_window_for_time(_bj(day, 9, 20))[0:2], (True, "auction_obs"))
        self.assertEqual(scan_mod._observation_window_for_time(_bj(day, 9, 40))[0:2], (True, "morning_guard_obs"))
        self.assertEqual(scan_mod._observation_window_for_time(_bj(day, 12, 0))[0:2], (False, "lunch"))
        self.assertEqual(scan_mod._observation_window_for_time(_bj(day, 14, 55))[0:2], (True, "tail_obs"))
        self.assertEqual(scan_mod._observation_window_for_time(_bj(day, 20, 0))[0:2], (False, "closed"))

        # Concurrent DB write stress test (minute archive + rolling forecast + observation event)
        errors = []
        bars = [{"time": f"09:{m:02d}", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.02, "volume": 100, "amount": 100200.0, "complete": True} for m in range(31, 41)]

        def _worker(idx: int):
            try:
                c = f"6008{idx:02d}"
                ma_mod.archive_bars(c, day, bars)
                rf_mod.generate_rolling_forecasts(c, day, bars, now_bj=_bj(day, 9, 40, 5))
                db.reserve_opportunity_event(
                    {"signal_id": f"{day}:{c}:conc", "trade_date": day, "code": c, "status": "countertrend_local", "event_stage": "approaching", "payload": {"event_stage": "approaching"}},
                    observation_mode=True,
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [], f"Concurrent DB write errors: {errors}")


if __name__ == "__main__":
    unittest.main()
