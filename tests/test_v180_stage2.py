import datetime as dt
import unittest
from unittest.mock import patch

from tests import isolation, test_v172_regression as base
from tests.test_v180_plan import candles
from backend import (
    db,
    ledger,
    portfolio_risk,
    trade_plan as tp,
    strategies,
    review,
    market_data as md,
    monitor,
)
from backend.forecast_features import missing_states, weekly, features, confirmed


DAY = "2026-12-29"


class Stage2(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)
        t = patch.object(ledger, "now_beijing", return_value=dt.datetime(2026, 12, 31, 15))
        t.start()
        self.addCleanup(t.stop)

    def test_cash_trust_and_concentration(self):
        db.save_settings({"account": {"ledger_complete": False, "total_asset": 7708}})
        trust = portfolio_risk.cash_trust()
        self.assertEqual(trust["label"], "资金待核")
        db.save_settings({"account": {"ledger_complete": True}})
        db.create_trade(dict(code="600872", shares=200, buy_date="2026-12-28", buy_price=19.31, buy_fee=5.04))
        snap = portfolio_risk.snapshot(DAY, {"600872": dict(price=19.35)})
        self.assertEqual(snap["positions"][0]["code"], "600872")
        self.assertTrue(snap["cash"]["label"] in ("本地估算", "券商快照与本地不一致", "资金待核"))
        self.assertIn("industry_cap_note", snap)

    def test_add_exit_and_expiry_do_not_write_ledger(self):
        db.save_settings({"account": {"ledger_complete": True, "total_asset": 20000}})
        db.create_trade(
            dict(
                code="600872",
                shares=200,
                buy_date="2026-12-28",
                buy_price=19.31,
                buy_fee=5.04,
                hard_stop=18.0,
                planned_hold_days=1,
            )
        )
        db.create_trade(
            dict(code="600872", shares=200, buy_date=DAY, buy_price=19.17, buy_fee=5.04, hard_stop=18.0)
        )
        before = [(t["id"], t["shares"], t["hard_stop"]) for t in db.list_trades("open", "real")]
        add = portfolio_risk.add_preview("600872", 100, 19.20, 18.0, DAY)
        self.assertFalse(add["executable"])
        self.assertEqual(add["after"]["locked_new"], 100)
        self.assertEqual(add["before"]["sellable"], 200)
        sell = portfolio_risk.exit_preview("600872", 200, DAY)
        self.assertTrue(sell["allowed"])
        self.assertEqual(sell["locked"], 200)
        self.assertEqual(sum(x["fifo_take"] for x in sell["lots"]), 200)
        due = portfolio_risk.expiry(DAY)
        self.assertTrue(any(x["code"] == "600872" for x in due))
        after = [(t["id"], t["shares"], t["hard_stop"]) for t in db.list_trades("open", "real")]
        self.assertEqual(before, after)

    def test_missing_weekly_and_history(self):
        rows = candles()
        f = features(rows, "2026-12-28")
        miss = missing_states(f, confirmed(rows, "2026-12-28"))
        self.assertEqual(miss["daily"], "已确认")
        self.assertEqual(missing_states({}, [])["volume"], "成交量缺失")
        weeks = weekly(rows, "2026-12-28")
        self.assertTrue(weeks)
        clock = dt.datetime(2026, 12, 29, 10, 26, 18, tzinfo=md.BJ_TZ)
        db.set_meta("kline_finalized_dates", {"600701": "2026-12-28"})
        quote = dict(
            code="600701",
            time="20261229102615",
            price=8.27,
            open=8.2,
            low=8.01,
            high=8.3,
            bid1=8.27,
            ask1=8.28,
            prev_close=8.2,
            volume=4000,
            amount=33000,
            is_live=True,
            is_demo=False,
        )
        market = dict(level="green", v1_eligible=True, live_quote=dict(quote), freshness="intraday_live")
        with (
            patch.object(md, "local_holding_bars", return_value=rows),
            patch.object(tp.st, "get_shared_market_state", return_value=market),
            patch.object(tp.quotes, "recent", return_value={"600701": quote}),
        ):
            view = tp.assessment("600701", clock)
        self.assertIn("missing", view)
        self.assertIn("weekly", view)
        hist = tp.history("600701")
        self.assertTrue(hist["records"])
        self.assertEqual(hist["records"][0]["body"]["code"], "600701")

    def test_scan_records_reject_reasons(self):
        result = strategies.run_strategy_scan("v1_ultrashort")
        self.assertIn("rejects", result)
        self.assertIn("reject_counts", result)
        self.assertIn("market_evidence", result)
        self.assertTrue(result["rejects"] or result["results"] or result["scanned_count"] >= 0)
        if result["rejects"]:
            self.assertTrue(result["rejects"][0]["first_block"])
            self.assertEqual(result["rejects"][0]["reason"], result["rejects"][0]["first_block"])

    def test_review_compares_manual_and_plan(self):
        now = dt.datetime(2026, 12, 29, 16, 30, tzinfo=md.BJ_TZ)
        tp.freeze(
            dict(
                plan_id="动态-对照",
                code="600701",
                trade_date=DAY,
                source="dynamic",
                shares=100,
                buy_price=8.28,
            )
        )
        db.create_trade(dict(code="600701", shares=200, buy_date=DAY, buy_price=8.28, buy_fee=5))
        review.generate(now)
        body = review.daily(DAY)["body"]
        self.assertTrue(body["plan_diffs"])
        kinds = {x["kind"] for x in body["plan_diffs"]}
        self.assertTrue(kinds & {"成交股数与计划不一致", "人工操作无对应计划", "有计划但当日无成交"})

    def test_patrol_still_independent_of_coach(self):
        db.create_trade(dict(code="600701", shares=100, buy_price=10, hard_stop=9.38, buy_date="2026-12-28"))
        quote = dict(
            code="600701",
            time="20261229102615",
            price=9.20,
            open=10,
            low=9.2,
            high=10,
            bid1=9.19,
            ask1=9.21,
            prev_close=10,
            volume=4000,
            amount=33000,
            is_live=True,
            is_demo=False,
        )
        clock = dt.datetime(2026, 12, 29, 10, 26, 18, tzinfo=md.BJ_TZ)
        with (
            patch.object(monitor, "fetch_realtime_quotes", return_value={"600701": quote}),
            patch.object(monitor, "get_market_thermometer", return_value=dict(level="red")),
            patch.object(monitor, "dispatch_external_notification") as send,
        ):
            monitor.evaluate_intraday_once(now_bj=clock)
            self.assertFalse(send.called)
        self.assertTrue(any(a["alert_type"] == "stop_loss" for a in db.list_alerts()))
