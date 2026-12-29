import datetime as dt
from unittest.mock import patch
import unittest
from tests import isolation, test_v172_regression as base
from backend import (
    ledger,
    db,
    monitor,
    trade_plan as tp,
    strategies as st,
    market_data as md,
    quotes,
)
from backend.forecast_features import features, close_location, classify_gap

DAY = "2026-12-29"


def candles(n=90, until="2026-12-28", constant=False):
    rows = []
    day = dt.date.fromisoformat(until)
    while len(rows) < n:
        if ledger.trading(day.isoformat()):
            close = 8.2 if constant else round(8.27 - len(rows) * 0.001, 2)
            rows.insert(
                0,
                dict(
                    date=str(day),
                    open=close,
                    close=close,
                    high=close if constant else close + 0.2,
                    low=close if constant else close - 0.2,
                    volume=50000,
                ),
            )
        day -= dt.timedelta(days=1)
    return rows


class Evidence(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.cfg = db.get_settings()["account"]
        self.clock = dt.datetime(2026, 12, 29, 10, 26, 18, tzinfo=md.BJ_TZ)
        self.quote = dict(
            code="600701",
            time="20261229102615",
            price=8.27,
            open=8.2,
            low=8.01,
            high=8.3,
            bid1=8.27,
            ask1=8.28,
            prev_close=8.27,
            volume=4000,
            amount=33000,
            is_live=True,
            is_demo=False,
        )
        self.market = dict(
            level="green",
            v1_eligible=True,
            live_quote=dict(self.quote),
            freshness="intraday_live",
        )
        with quotes._lock:
            quotes._quotes.clear()
        self.addCleanup(quotes._quotes.clear)

    def test_candle(self):
        self.assertEqual(round(close_location(19.67, 19.12, 19.35) * 100, 1), 41.8)
        self.assertEqual(round(close_location(5.61, 5.50, 5.51) * 100, 1), 9.1)
        self.assertIsNone(close_location(1, 1, 1))
        self.assertIsNone(close_location(1, 0, float("nan")))
        self.assertEqual(
            [classify_gap(x, 1935) for x in (1936, 1935, 1934, None, 0)],
            ["up", "flat", "down", None, None],
        )
        rows = candles(constant=True)
        r = features(rows, "2026-12-28")
        self.assertEqual(
            (r["atr14"], r["rsi14"], r["j"], r["pct_b"], r["macd"]),
            (0, None, None, None, 0),
        )
        rows[-1].update(high=10, close=10)
        r = features(rows, "2026-12-28")
        self.assertEqual(r["high20"], 8.2)
        self.assertEqual(r["rsi14"], 100)
        self.assertAlmostEqual(r["atr14"], 1.8 / 14)
        self.assertAlmostEqual(r["macd"], 2 * 0.8 * (2 / 13 - 2 / 27) * 1.8)
        rows.append(dict(rows[-1], date=DAY, close=2))
        self.assertEqual(r, features(rows, "2026-12-28"))
        del rows[-4]
        self.assertNotIn("ma5", features(rows, "2026-12-28"))

    def test_money(self):
        args = dict(
            buy_price=8.28,
            pullback_low=8.01,
            prev_5d_low=8.0,
            prior_60d_high=9.35,
            insufficient_history_60=False,
            acct_cfg=self.cfg,
            available_cash=7700,
            market=self.market,
            pattern_lower_bound=8.25,
        )

        def trial(**kw):
            return st.build_structural_opportunity_plan(**(args | kw))

        r = trial(pattern_upper_bound=8.329)
        self.assertEqual((r["min_buy_price"], r["max_buy_price"]), (8.25, 8.32))
        self.assertEqual(
            [
                r["plan"][k]
                for k in (
                    "rec_shares",
                    "hard_net_loss",
                    "target_net_profit",
                    "exact_rr",
                )
            ],
            [100, 46.41, 87.52, 1.8858],
        )
        for price in (8.24, 8.36, 8.01, 8.75):
            self.assertFalse(trial(buy_price=price)["eligible"])
        for price in range(825, 836):
            self.assertTrue(trial(buy_price=price / 100)["eligible"])
        self.assertFalse(trial(available_cash=800)["eligible"])
        self.assertFalse(
            st.calculate_position_plan(
                8.28, 8.1, 7.92, 9.26, self.cfg, custom_shares=200, market=self.market
            )["risk_ok"]
        )

    def test_phase(self):
        rows = candles()
        rows[42]["high"] = 9.35
        rows[-2]["low"] = 8.0
        db.set_meta("kline_finalized_dates", {"600701": "2026-12-28"})
        quotes.publish({"600701": self.quote})
        quotes.publish({"600701": dict(self.quote, time="20261229101010", price=77)})
        with (
            patch.object(md, "local_holding_bars", return_value=rows),
            patch.object(st, "get_shared_market_state", return_value=self.market),
        ):
            r = tp.assessment("600701", self.clock)
            self.assertEqual(r["price"], 8.27)
            self.assertEqual(r["phase"], "WAIT_STABILIZE", r)
            self.assertEqual(r["formal_shares"], 0)
            for h, m in [(8, 30), (9, 25), (9, 40), (11, 30), (12, 10), (14, 51)]:
                self.assertIn(
                    "WINDOW_CLOSED",
                    tp.assessment("600701", self.clock.replace(hour=h, minute=m))[
                        "reasons"
                    ],
                )
            db.record_daily_void(DAY, "600701", "soft_stop")
            self.assertEqual(tp.assessment("600701", self.clock)["phase"], "VOIDED")
            self.assertFalse(db.list_trades())

    def test_t_trial(self):
        p = dict(total=400, base=7706.08, sellable=200, locked=200)
        r = tp.t_trial(p, dict(shares=200, buy=19.17, sell=19.29), self.cfg)
        self.assertEqual((r["only_sell"], r["only_buy"], r["locked"]), (200, 600, 400))
        with self.assertRaises(ValueError):
            tp.t_trial(p, dict(shares=300, buy=19, sell=20), self.cfg)

    def test_group(self):
        for d in (DAY, "2026-12-28"):
            db.create_trade(
                dict(
                    code="600701", buy_price=10, buy_date=d, hard_stop=9.29, shares=200
                )
            )
        with (
            patch.object(
                monitor, "fetch_realtime_quotes", return_value={"600701": self.quote}
            ),
            patch.object(
                monitor, "get_market_thermometer", return_value=dict(level="red")
            ),
            patch.object(monitor, "dispatch_external_notification") as send,
        ):
            monitor.evaluate_intraday_once(now_bj=self.clock)
            self.assertFalse(send.called)
        risk = [a for a in db.list_alerts() if a["alert_type"] == "stop_loss"]
        self.assertEqual(len(risk), 1)
        self.assertIn("锁定", risk[0]["message"])
        self.assertIn("可卖 200", risk[0]["message"])
