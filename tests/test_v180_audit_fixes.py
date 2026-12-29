import datetime as dt
import unittest
from unittest.mock import patch

from tests import isolation, test_v172_regression as base
from tests.test_v180_plan import candles
from backend import db, ledger, trade_plan as tp, market_data as md, monitor, net
from backend.forecast_features import weekly
from backend.forecast_engine import evaluate, morning_outcome
from research.study import (
    generate_decisions,
    decisions_to_events,
    walk_forward_dates,
    run_study,
)
from research.replay import simulate


DAY = "2026-12-29"


class AuditFixes(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)
        t = patch.object(ledger, "now_beijing", return_value=dt.datetime(2026, 12, 31, 15))
        t.start()
        self.addCleanup(t.stop)
        db.save_settings({"account": {"ledger_complete": True, "total_asset": 7708.0}})

    def test_dynamic_plan_ready_executable_expiry_and_watchlist_isolation(self):
        clock = dt.datetime(2026, 12, 29, 10, 26, 18, tzinfo=md.BJ_TZ)
        rows = candles()
        rows[-30]["high"] = 9.80
        last_close = rows[-1]["close"]
        db.set_meta("kline_finalized_dates", {"600701": "2026-12-28"})
        quote = dict(
            code="600701",
            time="20261229102615",
            price=last_close,
            open=last_close,
            low=round(last_close - 0.1, 2),
            high=round(last_close + 0.1, 2),
            bid1=round(last_close - 0.01, 2),
            ask1=last_close,
            prev_close=last_close,
            volume=4000,
            amount=33000,
            is_live=True,
            is_demo=False,
        )
        market = dict(level="green", v1_eligible=True, live_quote=dict(quote), freshness="intraday_live")
        tp.freeze(
            dict(
                plan_id="动态-audit-1",
                code="600701",
                trade_date=DAY,
                source="dynamic",
                status="READY",
                shares=100,
                buy_price=last_close,
                max_buy_price=round(last_close + 0.05, 2),
                hard_stop=round(last_close * 0.95, 2),
                target_price=round(9.80 * 0.99, 2),
                expires="2026-12-29T10:30:00+08:00",
            )
        )
        # Different watchlist buy_plan_price must NOT revoke a dynamic plan
        db.upsert_watchlist(dict(code="600701", status="focus", buy_plan_price=7.50, hard_stop_price=7.10))
        with (
            patch.object(md, "local_holding_bars", return_value=rows),
            patch.object(tp.st, "get_shared_market_state", return_value=market),
            patch.object(tp.quotes, "recent", return_value={"600701": quote}),
        ):
            view = tp.assessment("600701", clock)
            self.assertEqual(view["formal_shares"], 100)
            self.assertNotIn("M1_UNVERIFIED", view["reasons"])
            self.assertNotIn("ANN_INCOMPLETE", view["reasons"])
            self.assertNotIn("PLAN_CHANGED", view["reasons"])
            self.assertTrue(view["executable"])
            # Timezone-aware ISO expires must expire after 10:30:00
            expired = tp.assessment("600701", clock.replace(minute=31))
            self.assertEqual(expired["formal_shares"], 0)
            self.assertIn("EXPIRED", expired["reasons"])

    def test_star_plan_invalidated_by_stop_or_target_change(self):
        clock = dt.datetime(2026, 12, 29, 10, 26, 18, tzinfo=md.BJ_TZ)
        rows = candles()
        last_close = rows[-1]["close"]
        db.set_meta("kline_finalized_dates", {"600701": "2026-12-28"})
        quote = dict(
            code="600701",
            time="20261229102615",
            price=last_close,
            open=last_close,
            low=round(last_close - 0.1, 2),
            high=round(last_close + 0.1, 2),
            bid1=round(last_close - 0.01, 2),
            ask1=last_close,
            prev_close=last_close,
            volume=4000,
            amount=33000,
            is_live=True,
            is_demo=False,
        )
        market = dict(level="green", v1_eligible=True, live_quote=dict(quote), freshness="intraday_live")
        tp.freeze(
            dict(
                plan_id="星标-audit-1",
                code="600701",
                trade_date=DAY,
                source="star",
                status="READY",
                shares=100,
                buy_price=8.28,
                hard_stop=7.92,
                target_price=9.26,
                expires="2026-12-29 14:50:00",
            )
        )
        # Same buy_plan_price, changed hard_stop_price -> must revoke star plan
        db.upsert_watchlist(dict(code="600701", status="focus", buy_plan_price=8.28, hard_stop_price=7.50, target_price=9.26))
        with (
            patch.object(md, "local_holding_bars", return_value=rows),
            patch.object(tp.st, "get_shared_market_state", return_value=market),
            patch.object(tp.quotes, "recent", return_value={"600701": quote}),
        ):
            changed = tp.assessment("600701", clock)
            self.assertEqual(changed["formal_shares"], 0)
            self.assertIn("PLAN_CHANGED", changed["reasons"])

    def test_corporate_split_adjusts_stops_and_prevents_false_stop_loss(self):
        db.create_trade(
            dict(
                code="600872",
                shares=100,
                buy_date="2026-12-28",
                buy_price=20.00,
                buy_fee=5.00,
                soft_stop=19.10,
                hard_stop=18.50,
                target_price=22.00,
            )
        )
        ledger.apply_corporate_action(
            dict(code="600872", day=DAY, kind="split", qty_num=2, qty_den=1, request_id="split_audit_1"),
            True,
        )
        t = [x for x in db.list_trades("open", "real") if x["code"] == "600872"][0]
        self.assertEqual(t["shares"], 200)
        self.assertEqual(t["buy_price"], 10.0)
        self.assertEqual(t["hard_stop"], 9.25)
        self.assertEqual(t["soft_stop"], 9.55)
        self.assertEqual(t["target_price"], 11.0)
        # Patrol at normal post-split price 10.00 must NOT trigger stop_loss
        quote = dict(
            code="600872",
            time="20261229102615",
            price=10.00,
            open=10.00,
            low=9.95,
            high=10.05,
            bid1=9.99,
            ask1=10.01,
            prev_close=10.00,
            volume=4000,
            amount=40000,
            is_live=True,
            is_demo=False,
        )
        clock = dt.datetime(2026, 12, 29, 10, 26, 18, tzinfo=md.BJ_TZ)
        with (
            patch.object(monitor, "fetch_realtime_quotes", return_value={"600872": quote}),
            patch.object(monitor, "get_market_thermometer", return_value=dict(level="green")),
            patch.object(monitor, "dispatch_external_notification"),
        ):
            monitor.evaluate_intraday_once(now_bj=clock)
        self.assertFalse(any(a["alert_type"] == "stop_loss" for a in db.list_alerts()))

    def test_net_session_fallback_without_requests(self):
        class DummyOpener:
            mapped_proxies = {"https": "http://127.0.0.1:12345"}

        with patch.object(net, "_requests_mod", None):
            net._expire_sessions()
            s = net._session("overseas", "系统代理", DummyOpener())
            self.assertFalse(s.trust_env)
            self.assertEqual(s.proxies["https"], "http://127.0.0.1:12345")

    def test_weekly_uses_iso_calendar_week_and_exact_0945(self):
        w_bars = [
            dict(date="2026-12-07", open=10.0, high=11.0, low=9.5, close=10.5, volume=100),
            dict(date="2026-12-08", open=10.5, high=11.2, low=10.0, close=10.8, volume=120),
            dict(date="2026-12-09", open=10.8, high=11.3, low=10.2, close=10.9, volume=110),
            dict(date="2026-12-10", open=10.9, high=11.4, low=10.4, close=11.0, volume=130),
            dict(date="2026-12-11", open=11.0, high=11.5, low=10.5, close=11.1, volume=140),
            dict(date="2026-12-14", open=11.1, high=11.6, low=10.8, close=11.2, volume=150),
        ]
        weeks = weekly(w_bars, "2026-12-14")
        self.assertEqual(len(weeks), 2)
        self.assertEqual(weeks[0]["key"], "2026-W50")
        self.assertEqual(weeks[0]["start"], "2026-12-07")
        self.assertEqual(weeks[0]["end"], "2026-12-11")
        self.assertEqual(weeks[1]["key"], "2026-W51")

        # Missing 09:45 minute must NOT silently substitute 09:32
        mo = morning_outcome(10.1, 10.0, [dict(time="09:32", close=10.25, high=10.30, low=10.05, complete=True)])
        self.assertIsNone(mo["at_0945"])

        # Intraday evaluate() without finalized date must use previous trading day
        clock = dt.datetime(2026, 12, 29, 10, 30, tzinfo=md.BJ_TZ)
        ev = evaluate("600701", clock, candles(until="2026-12-29"))
        self.assertEqual(ev["day"], "2026-12-28")

    def test_research_study_causal_exits_announcements_and_purged_folds(self):
        bars = []
        day = dt.date(2026, 9, 1)
        price = 7.0
        while len({b["date"] for b in bars}) < 75:
            if ledger.trading(day.isoformat()):
                bars.append(
                    dict(
                        date=day.isoformat(),
                        code="600701",
                        open=price,
                        high=round(price + 0.1, 2),
                        low=round(price - 0.1, 2),
                        close=price,
                        volume=50000,
                        as_of=day.isoformat(),
                        raw=True,
                    )
                )
                price = round(price + 0.01, 2)
            day += dt.timedelta(days=1)
        days = sorted({b["date"] for b in bars})
        folds = walk_forward_dates(days)
        self.assertFalse(set(folds["purged"]) & set(folds["train"]))
        self.assertFalse(set(folds["purged"]) & set(folds["calibrate"]))

        # Build verified buy + exit minutes for the last few days
        minutes = []
        for idx, d in enumerate(days[-8:]):
            base_ticks = int(round(bars[len(bars) - 8 + idx]["close"] * 100))
            bid = int(round(base_ticks * 1.12)) if idx == 7 else base_ticks - 1
            ask = bid + 1
            minutes.append(
                dict(
                    code="600701",
                    date=d,
                    time="09:56:00",
                    bid_ticks=bid,
                    ask_ticks=ask,
                    displayed_qty=400,
                    verified=True,
                )
            )
        data = dict(
            license="fixture",
            raw_prices=bars,
            corporate_actions=[dict(code="600701", day=days[10], kind="none")],
            universe=[dict(code="600701", as_of=days[0])],
            announcements=[],
            minutes=minutes,
        )
        decs = generate_decisions(data, "v1_ultrashort")
        self.assertTrue(decs)
        self.assertTrue(all(d["decision_time"].endswith(" 15:00:00") for d in decs))
        sim_cfg = dict(db.DEFAULT_SETTINGS["account"], max_risk_yuan=100.0, min_rr=0.8)
        events, _ = decisions_to_events(data, decs[-6:-5], sim_cfg, max_hold_days=5)
        self.assertTrue(any(e["side"] == "sell" for e in events))
        sim = simulate(events, sim_cfg, ledger.fee, ledger.trading)
        self.assertGreaterEqual(sim["closed_sales"], 1)

        # Risk announcement within 30 days must block decisions on those days
        data_risk = dict(data, announcements=[dict(code="600701", date=days[-10], title="股东减持计划公告")])
        blocked_decs = generate_decisions(data_risk, "v1_ultrashort", allowed_days={days[-5]})
        self.assertEqual(blocked_decs, [])

        rep = run_study(data, db.DEFAULT_SETTINGS["account"], ledger.fee, ledger.trading)
        self.assertEqual(rep["profit_conclusion"], "unavailable")
        self.assertIn("oos_replay", rep["strategies"]["v1_ultrashort"])
