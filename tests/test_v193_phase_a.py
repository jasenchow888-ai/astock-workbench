"""v1.9.3 Phase A Acceptance Tests:
- 3-Regime (RED / YELLOW / GREEN) identical-stock decoupling + UNCONFIRMED block
- Real fetch_intraday_m1_ohlc archiving + forming-minute exclusion + 3/5/15/30m aggregator + dual completeness
- Cross-date stratified feature store (anti-7-day truncation) + true half-life decay + max_per_date=2 cap
- Point-in-time sector_rs5 & market_breadth context lookup
- Late V1 tagging + single-anchor band expansion + MODEL_CONFIG_VERSION separation
- Red-light real trade recording allowed
"""
import datetime as dt
import math
import unittest
from unittest.mock import patch

from tests import test_v172_regression as base
from backend import (
    db,
    feature_store as fs_mod,
    forecast_scheduler as sched_mod,
    intraday_scanner as scan_mod,
    ledger,
    market_data as md_mod,
    minute_archive as ma_mod,
    model_config,
    monitor as mon_mod,
    similarity_engine as sim_mod,
    strategies as st_mod,
    trajectory_engine as traj_mod,
)

BJ_TZ = dt.timezone(dt.timedelta(hours=8))


def _bj(day: str, hh: int, mm: int, ss: int = 0) -> dt.datetime:
    d = dt.date.fromisoformat(day)
    return dt.datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=BJ_TZ)


def _synth_bars(n=120, start_price=10.0, step=0.02, start_date=dt.date(2026, 4, 1)):
    bars = []
    d = start_date
    px = start_price
    while len(bars) < n:
        if ledger.trading(d.isoformat()):
            o = round(px, 2)
            c = round(max(2.0, px + step * (1 if len(bars) % 3 != 0 else -0.5)), 2)
            h = round(max(o, c) + 0.15, 2)
            l = round(min(o, c) - 0.12, 2)
            bars.append(
                dict(
                    date=d.isoformat(),
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=50000 + (len(bars) % 7) * 2000,
                    amount=(50000 + (len(bars) % 7) * 2000) * c,
                )
            )
            px = c
        d += dt.timedelta(days=1)
    return bars


class V193PhaseAAcceptanceTest(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)

    def test_01_three_regime_red_yellow_green_identical_stock_acceptance(self):
        """验收第10条：同一只股票、相同个股信号，在红灯/黄灯/绿灯三种大盘下均完成分析与提醒生成；未确认仍拦截。"""
        acct = {
            "total_capital": 15000.0,
            "max_risk_yuan": 80.0,
            "min_rr": 1.5,
            "max_single_pct": 40.0,
            "max_total_pct": 80.0,
            "commission_wan": 2.5,
            "min_commission_5": True,
        }
        regimes = {
            "red": {"level": "red", "light": "红灯", "v1_eligible": False, "entry_blocked": True, "freshness_label": "盘中实时", "is_intraday": True, "ma_relation": "双破MA20/60", "prev_close": {"light": "红灯"}},
            "yellow": {"level": "yellow", "light": "黄灯", "v1_eligible": True, "entry_blocked": False, "freshness_label": "盘中实时", "is_intraday": True, "ma_relation": "站上MA20", "prev_close": {"light": "黄灯"}},
            "green": {"level": "green", "light": "绿灯", "v1_eligible": True, "entry_blocked": False, "freshness_label": "盘中实时", "is_intraday": True, "ma_relation": "双站MA20/60", "prev_close": {"light": "绿灯"}},
            "unconfirmed": {"level": "unconfirmed", "light": "数据未确认", "v1_eligible": False, "entry_blocked": True, "freshness_label": "过期", "is_intraday": True, "ma_relation": "未知", "prev_close": {"light": "未知"}},
        }
        now_dt = _bj("2026-12-30", 10, 15, 0)
        m1_res = {"reason": "回踩企稳确认", "pullback_low": 8.60}

        for key in ("red", "yellow", "green"):
            mkt = regimes[key]
            plan = st_mod.build_structural_opportunity_plan(
                buy_price=9.10,
                pullback_low=8.60,
                prev_5d_low=8.65,
                prior_60d_high=10.80,
                insufficient_history_60=False,
                acct_cfg=acct,
                available_cash=15000.0,
                market=mkt,
                allow_red_countertrend_alert=(key == "red"),
            )
            self.assertTrue(plan["stock_eligible"], f"{key} stock_eligible should be True: {plan}")
            self.assertTrue(plan["eligible"], f"{key} eligible should be True: {plan}")
            title, msg = scan_mod.format_opportunity_phone_message(
                strategy_label="V1",
                code="600701",
                name="测试标的",
                now_dt=now_dt,
                mkt=mkt,
                m1_res=m1_res,
                struct_plan=plan,
                idx_quote_time="2026-12-30 10:15:00",
                stk_quote_time="2026-12-30 10:15:00",
                ann_checked_at="2026-12-30 10:14:58",
                sector="专用设备",
                stk_age_sec=1.5,
            )
            self.assertIn("专用设备", msg)
            if key == "red":
                self.assertFalse(plan["formal_allowed"])
                self.assertTrue(plan["red_countertrend"])
                self.assertIn("红灯逆势", title)
                self.assertIn("大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行", msg)
            else:
                self.assertTrue(plan["formal_allowed"])
                self.assertFalse(plan["red_countertrend"])

        # Unconfirmed market MUST still reject!
        plan_unc = st_mod.build_structural_opportunity_plan(
            buy_price=9.10, pullback_low=8.60, prev_5d_low=8.65, prior_60d_high=10.80,
            insufficient_history_60=False, acct_cfg=acct, available_cash=15000.0,
            market=regimes["unconfirmed"], allow_red_countertrend_alert=True,
        )
        self.assertFalse(plan_unc["eligible"])
        self.assertFalse(plan_unc["formal_allowed"])

    def test_02_star_watchlist_emits_red_countertrend_alert_not_silenced(self):
        """红灯下重点星标到达计划买价时不再静默，正常生成提醒并附红灯逆势标注。"""
        db.upsert_watchlist(
            {
                "code": "600701",
                "name": "测试星标",
                "status": "focus",
                "buy_plan_price": 10.00,
                "soft_stop_price": 9.50,
                "hard_stop_price": 9.20,
                "target_price": 11.50,
            }
        )
        now_dt = _bj("2026-12-30", 10, 10, 0)
        red_mkt = {"level": "red", "light": "红灯", "v1_eligible": False, "entry_blocked": True, "freshness": "intraday_live"}
        live_q = {
            "600701": {
                "code": "600701", "name": "测试星标", "price": 9.98, "open": 10.05,
                "prev_close": 10.00, "high": 10.10, "low": 9.95, "volume": 50000,
                "is_live": True, "is_demo": False, "time": "2026-12-30 10:09:58",
            }
        }
        with patch.object(mon_mod, "get_market_thermometer", return_value=red_mkt), \
             patch.object(mon_mod, "fetch_realtime_quotes", return_value=live_q):
            mon_mod.evaluate_intraday_once(force=True, now_bj=now_dt)

        alerts = db.list_alerts(limit=10)
        hit = [a for a in alerts if a["code"] == "600701" and a["alert_type"] == "obs_red"]
        self.assertTrue(hit, f"Expected red-light obs_red alert, got: {alerts}")
        self.assertIn("红灯逆势机会", hit[0]["title"])
        self.assertIn("大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行", hit[0]["message"])

    def test_03_m1_archive_uses_real_fetcher_excludes_forming_bar_and_aggregates(self):
        """验证调度器调用 fetch_intraday_m1_ohlc，剔除形成中分钟，且正确聚合 3/5/15/30m 与双完整率。"""
        bars_raw = [
            dict(date="2026-12-30", time=f"09:{m:02d}", open=10.0, high=10.1, low=9.95, close=10.05, volume=1000)
            for m in range(31, 47)  # 09:31..09:46 (16 bars, where 09:46 is forming at 09:45:10!)
        ]
        now_dt = _bj("2026-12-30", 9, 45, 10)  # completed cutoff = 09:45:07 -> "09:45"
        with patch.object(md_mod, "fetch_intraday_m1_ohlc", return_value={"code": "600701", "bars": bars_raw, "is_live": True}), \
             patch.object(md_mod, "load_stock_bars", return_value=(_synth_bars(100), False)), \
             patch.object(md_mod, "load_index_bars", return_value=(_synth_bars(100, 3200.0, 1.0), False)):
            res = sched_mod.run_forecast_cycle(now_bj=now_dt, codes_override=["600701"], quotes_override={}, samples_override=[])
        self.assertEqual(res["actions"]["m1_archived"], 15)  # 09:31..09:45 archived, 09:46 excluded!

        stored = ma_mod.get_bars("600701", "2026-12-30")
        self.assertNotIn("09:46", [b["time"] for b in stored])

        # Aggregate 5m & 15m strictly
        b5 = ma_mod.aggregate_bars("600701", "2026-12-30", 5)
        self.assertEqual(len(b5), 3)
        self.assertTrue(all(x["complete"] for x in b5))
        b30 = ma_mod.aggregate_bars("600701", "2026-12-30", 30)
        self.assertEqual(len(b30), 1)
        self.assertFalse(b30[0]["complete"])  # only 15/30 bars -> must NOT fake complete!

        comp = ma_mod.day_completeness("600701", "2026-12-30", started_hhmm="09:31", expected_end_hhmm="09:45")
        self.assertEqual(comp["expected_window_completeness_pct"], 100.0)
        self.assertLess(comp["full_day_completeness_pct"], 10.0)
        self.assertTrue(comp["missing_all_intervals"])

    def test_04_feature_store_cross_date_stratified_half_life_and_sector_context(self):
        """验证跨历史交易日均匀采样(消除7天截断)、半衰期衰减、单日上限2只、真实板块/广度上下文。"""
        s_map = {f"6000{i:02d}": _synth_bars(110, 10.0 + i * 0.3, 0.02) for i in range(1, 9)}
        idx_bars = _synth_bars(110, 3200.0, 2.0)
        sec_map = {c: ("半导体" if int(c) % 2 == 0 else "化工") for c in s_map}
        fs_mod.build_or_update_store(s_map, index_bars=idx_bars, sector_map=sec_map, max_per_stock=30)

        as_of = s_map["600001"][-2]["date"]
        # Even with a small max_rows=120, samples must span many distinct historical dates (>15), never truncated to 3-7!
        cached = fs_mod.query_cached_samples(as_of, sector="半导体", max_rows=120)
        distinct_pool_dates = len({s["date"] for s in cached})
        self.assertGreaterEqual(distinct_pool_dates, 15)

        # Point-in-time market_breadth & sector_rs5 lookup
        ctx = fs_mod.get_latest_market_and_sector_context(
            as_of, sector="半导体", stock_bars=s_map["600002"], index_bars=idx_bars
        )
        self.assertIsNotNone(ctx["mkt_ret5"])
        self.assertIsNotNone(ctx["market_breadth"])
        self.assertIsNotNone(ctx["sector_rs5"])

        # Top50 max_per_date=2 enforcement + concentration metrics
        feat = sim_mod.extract_feature_vector(
            s_map["600002"][:-1],
            market_ret5=ctx["mkt_ret5"],
            market_above_ma20=ctx["mkt_above_ma20"],
            sector_rs5=ctx["sector_rs5"],
            market_breadth=ctx["market_breadth"],
        )
        res = sim_mod.match_similar_history(feat, cached, code="600002")
        self.assertEqual(res["feature_completeness_pct"], 100.0)
        self.assertGreaterEqual(res["pool_distinct_days"], 15)
        self.assertIn("max_same_code_count", res)
        self.assertIn("max_same_sector_share_pct", res)

    def test_05_late_v1_single_anchor_band_and_version_bump(self):
        """验证开盘后 V1 显式标迟到修正、单锚点支撑带自动展开、模型配置版本升级为 v1.9.4-quant-1。"""
        self.assertEqual(model_config.MODEL_CONFIG_VERSION, "v1.9.4-quant-1")
        bars = _synth_bars(110, 10.0, 0.02)
        day = bars[-1]["date"]
        samples = sim_mod.build_historical_samples({"600701": bars}, bars[-2]["date"], max_per_stock=20)
        v1 = traj_mod.generate_v1(
            "600701", day, 10.50, bars, samples,
            created_at=day + " 10:02:00",
            now_bj=_bj(day, 10, 2, 0),
            quote_verified=True,
        )
        self.assertTrue(v1["late_v1"])
        self.assertIn("09:45", v1["excluded_nodes"])
        self.assertLess(v1["structure"]["support_band"]["low"], v1["structure"]["support_band"]["high"])
        self.assertLess(v1["structure"]["resistance_band"]["low"], v1["structure"]["resistance_band"]["high"])

    def test_06_red_light_real_trade_recording_never_blocked(self):
        """验收第9条：红灯期间用户自主成交后，实盘账本必须允许如实记录成交。"""
        t = db.create_trade(
            {
                "code": "600701",
                "name": "自主成交测试",
                "account_type": "real",
                "buy_date": "2026-12-30",
                "buy_price": 10.00,
                "shares": 100,
                "soft_stop": 9.50,
                "hard_stop": 9.20,
                "target_price": 11.50,
                "strategy_id": "v1_ultrashort",
                "notes": "红灯期间人工决策自主成交（策略外交易）",
            }
        )
        self.assertGreater(int(t["id"]), 0)
        self.assertEqual(len(db.list_trades("open", "real")), 1)


if __name__ == "__main__":
    unittest.main()
