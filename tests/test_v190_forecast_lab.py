import datetime as dt
import unittest
from unittest.mock import patch

from tests import isolation, test_v172_regression as base
from tests.test_v171_integration import _asgi_request
import app
from backend import (
    db,
    indicators as ind_mod,
    ledger,
    minute_archive,
    model_config,
    similarity_engine as sim_mod,
    trajectory_engine as traj_mod,
)


def _synth_bars(n=120, start_price=10.0, step=0.02, start_date=dt.date(2026, 6, 1)):
    bars = []
    d = start_date
    px = start_price
    while len(bars) < n:
        if ledger.trading(d.isoformat()):
            o = round(px, 2)
            c = round(px + step, 2)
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
            px = max(2.0, c)
        d += dt.timedelta(days=1)
    return bars


class V190ForecastLabTest(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)

    def test_model_config_centralized_and_normalized(self):
        snap = model_config.config_snapshot()
        self.assertEqual(snap["version"], model_config.MODEL_CONFIG_VERSION)
        self.assertEqual(len(snap["fingerprint"]), 16)
        self.assertAlmostEqual(sum(snap["score_weights"].values()), 1.0, places=6)
        self.assertAlmostEqual(sum(snap["similarity_config"]["group_weights"].values()), 1.0, places=6)
        self.assertEqual(len(snap["verification_nodes"]), 10)
        self.assertEqual(snap["chart_colors"]["ma30"], "#1d4ed8")
        self.assertEqual(snap["chart_colors"]["macd_dif"], "#f97316")

    def test_unified_indicators_and_no_donchian_lookahead(self):
        bars = _synth_bars(80, 10.0, 0.03)
        # Spike the final bar high to 99.0: Donchian MUST exclude current bar!
        bars[-1]["high"] = 99.0
        snap = ind_mod.compute_all(bars)
        self.assertIsNotNone(snap["ma"]["ma30"])
        self.assertIsNotNone(snap["ma"]["ma60"])
        self.assertIsNotNone(snap["atr20"])
        self.assertIsNotNone(snap["rsi"]["rsi14"])
        self.assertIsNotNone(snap["kdj"])
        self.assertIsNotNone(snap["boll"])
        self.assertLess(snap["donchian"]["d20"]["upper"], 50.0)
        # Flat bar H == L must not divide by zero
        geom = ind_mod.compute_candle_geometry(dict(open=10.0, high=10.0, low=10.0, close=10.0), 10.0)
        self.assertEqual(geom["clv"], 0.5)
        # VWAP lot/share unit guard
        vw = ind_mod.compute_vwap([dict(close=10.0, volume=100, amount=100000)])
        self.assertAlmostEqual(vw["vwap"], 10.0, places=2)

    def test_similarity_no_lookahead_and_credibility_gate(self):
        b1 = _synth_bars(110, 10.0, 0.02)
        b2 = _synth_bars(110, 15.0, 0.01)
        as_of = b1[-2]["date"]
        samples = sim_mod.build_historical_samples({"600701": b1, "600872": b2}, as_of, max_per_stock=30)
        self.assertTrue(samples)
        self.assertTrue(all(s["next_date"] <= as_of for s in samples))
        feat = sim_mod.extract_feature_vector(b1[:-1])
        res = sim_mod.match_similar_history(feat, samples)
        self.assertIn(res["credibility"], ("research_ok", "low"))
        self.assertIsNotNone(res["price_distribution"]["close"]["p50"])
        op = res["open_probabilities"]
        self.assertAlmostEqual(op["up"] + op["flat"] + op["down"], 1.0, places=3)
        # V1 with actual_open suppresses open_probabilities and anchors open at actual_open
        res_v1 = sim_mod.match_similar_history(feat, samples, actual_open=12.50)
        self.assertIsNone(res_v1["open_probabilities"])
        self.assertEqual(res_v1["price_distribution"]["open"]["p50"], 12.50)

    def test_immutable_v0_v1_v2_10node_verify_and_naive_baseline(self):
        bars = _synth_bars(110, 10.0, 0.02)
        trade_date = bars[-1]["date"]
        as_of = bars[-2]["date"]
        samples = sim_mod.build_historical_samples({"600701": bars}, as_of, max_per_stock=30)

        v0 = traj_mod.generate_v0("600701", trade_date, bars, samples, created_at=trade_date + " 08:30:00", market_level="green")
        self.assertEqual(v0["version"], "V0")
        self.assertEqual(len(v0["trajectory"]), 10)
        # Calling generate_v0 again must NOT overwrite original V0!
        v0_again = traj_mod.generate_v0("600701", trade_date, bars, samples, created_at=trade_date + " 09:00:00", market_level="red")
        self.assertEqual(v0_again["created_at"], v0["created_at"])

        # V1 with >3% high open must void Scenario B without shifting historical support
        high_open = round(v0["ref_close"] * 1.045, 2)
        v1 = traj_mod.generate_v1("600701", trade_date, high_open, bars, samples, created_at=trade_date + " 09:25:05", market_level="green")
        self.assertTrue(v1["scenarios"]["high_open_void"])
        self.assertEqual(v1["scenarios"]["branches"]["SCENARIO_B"]["status"], "voided")
        self.assertEqual(v1["structure"]["support_band"], v0["structure"]["support_band"])

        # V2 midday revision
        v2 = traj_mod.generate_v2("600701", trade_date, high_open - 0.05, high_open + 0.1, high_open - 0.15, high_open, created_at=trade_date + " 11:30:05")
        self.assertEqual(v2["version"], "V2")

        # Node checks: V1 09:30 is excluded_known=True, V1 09:45 is counted
        ck_open = traj_mod.record_node_check("600701", trade_date, "V1", "09:30", high_open, trade_date + " 09:30:00")
        self.assertTrue(ck_open["excluded_known"])
        ck_0945 = traj_mod.record_node_check("600701", trade_date, "V1", "09:45", high_open + 0.05, trade_date + " 09:45:00")
        self.assertFalse(ck_0945["excluded_known"])
        acc = traj_mod.evaluate_accuracy(code="600701", version="V1")
        self.assertEqual(acc["count"], 1)
        self.assertIsNotNone(acc["interval_score"])
        self.assertGreater(traj_mod.brier_score({"up": 0.7, "flat": 0.1, "down": 0.2}, "up"), 0.0)

        # T+1 gap stress test & sanitized export
        stress = traj_mod.gap_stress_test(10.0, 100)
        self.assertEqual(len(stress), 4)
        exp = traj_mod.export_sanitized_analysis("600701", trade_date)
        self.assertTrue(exp["json"]["redacted"])
        self.assertIn("V0", exp["markdown"])

    def test_minute_archive_dedup_and_kind_isolation(self):
        r1 = minute_archive.archive_bars(
            "600701",
            "2026-12-30",
            [dict(time="09:31", open=10.0, high=10.1, low=9.9, close=10.05, volume=1000, amount=10050)],
            bar_kind="minute_ohlc",
        )
        self.assertEqual(r1["inserted"], 1)
        r2 = minute_archive.archive_bars(
            "600701",
            "2026-12-30",
            [dict(time="09:31", open=10.0, high=10.1, low=9.9, close=10.05, volume=1000, amount=10050)],
            bar_kind="minute_ohlc",
        )
        self.assertEqual(r2["inserted"], 0)
        minute_archive.archive_bars("600701", "2026-12-30", [dict(time="09:31", price=10.06)], bar_kind="quote_snapshot")
        stats = minute_archive.archive_stats()
        self.assertEqual(stats["minute_bars"], 1)
        self.assertEqual(stats["quote_snapshots"], 1)
        self.assertFalse(stats["ready_for_minute_knn"])

    def test_v19_api_endpoints(self):
        code, body = _asgi_request(app.app, "GET", "/api/v19/config")
        self.assertEqual(code, 200)
        self.assertEqual(body["model_config"]["version"], model_config.MODEL_CONFIG_VERSION)

        bars = _synth_bars(110, 10.0, 0.02)
        day = bars[-1]["date"]
        d_obj = dt.date.fromisoformat(day)
        pre_open_bj = dt.datetime(d_obj.year, d_obj.month, d_obj.day, 8, 45, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        from backend import market_data as md_mod
        with patch.object(md_mod, "load_stock_bars", return_value=(bars, False)), \
             patch.object(app, "now_beijing", return_value=pre_open_bj), \
             patch.object(app, "_load_similarity_corpus", return_value=sim_mod.build_historical_samples({"600701": bars}, bars[-2]["date"], max_per_stock=20)):
            c1, b1 = _asgi_request(app.app, "POST", "/api/stocks/600701/trajectory/generate", {"version": "V0", "trade_date": day})
            self.assertEqual(c1, 200)
            self.assertTrue(b1["ok"])
            c2, b2 = _asgi_request(app.app, "GET", f"/api/stocks/600701/trajectory?trade_date={day}")
            self.assertEqual(c2, 200)
            self.assertIn("V0", b2["versions"])
            c3, b3 = _asgi_request(app.app, "GET", f"/api/stocks/600701/trajectory/export?trade_date={day}")
            self.assertEqual(c3, 200)
            self.assertIn("V0", b3["markdown"])
