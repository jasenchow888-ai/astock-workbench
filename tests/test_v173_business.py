import datetime as dt
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests import isolation, test_v172_regression as base
from tests.test_v171_integration import _asgi_request
import app
from backend import db, monitor, strategies, market_data as md

DAY = "2026-12-25"
TRADE = dict(
    code="600701",
    name="合成",
    buy_price=10,
    shares=100,
    hard_stop=9.25,
    buy_date="2026-12-23",
)
WEBHOOK = "https://oapi.dingtalk.com/robot/send?access_token=FAKE_TEST_TOKEN"


class Business(unittest.TestCase):
    def setUp(self):
        fixture = base.IsolatedV172RegressionTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.clock = dt.datetime(2026, 12, 25, 14, 2, tzinfo=md.BJ_TZ)
        self.q = {
            str(600701 + i): dict(
                price=9.1,
                open=10,
                prev_close=10,
                high=10,
                is_live=True,
                is_demo=False,
                time="20261225140155",
            )
            for i in range(3)
        }

    def test_three_stars_and_batches(self):
        for code in self.q:
            db.create_trade(dict(TRADE, code=code))
            db.upsert_watchlist(
                dict(code=code, name="合成", status="focus", hard_stop_price=9.25)
            )
        db.init_db()
        self.assertEqual(len(db.list_watchlist("holding")), 3)
        self.assertEqual(len(db.list_watchlist("focus")), 3)
        batch = db.create_trade(TRADE)
        db.update_trade_note(batch["id"], dict(hard_stop=9.38))
        db.create_trade(dict(TRADE, account_type="paper"))
        self.assertEqual(len(db.list_watchlist("holding")), 4)
        with patch.object(app, "fetch_realtime_quotes", return_value=self.q):
            items = app.api_get_watchlist()["items"]
            self.assertEqual(
                next(w for w in items if w.get("trade_id") == batch["id"])[
                    "hard_stop_price"
                ],
                9.38,
            )
        self.assertEqual(db.list_watchlist("focus")[-1]["hard_stop_price"], 9.25)
        db.remove_watchlist("600701")
        self.assertEqual(len(db.list_watchlist("holding")), 4)
        db.close_trade(batch["id"], dict(sell_price=11, sell_date=DAY))
        others = [w for w in db.list_watchlist("holding") if w["code"] == "600701"]
        self.assertEqual(len(others), 1)
        db.close_trade(others[0]["id"], dict(sell_price=11, sell_date=DAY))
        self.assertFalse(
            any(w["code"] == "600701" for w in db.list_watchlist("holding"))
        )

    def test_raw_validation_and_concurrent_retry(self):
        for k, values in {
            "code": ["", None, "000000", "0", "6000101", "1Q", "-1"],
            "buy_price": [0, -1, float("inf"), float("nan")],
            "shares": [-2, 0, 1.2, "3.4", True],
            "hard_stop": [-1],
            "buy_fee": [-1],
        }.items():
            for value in values:
                with self.assertRaises(ValueError):
                    db.create_trade(dict(TRADE, **{k: value}))
        self.assertEqual(len(db.list_trades()), 0)
        payload = dict(TRADE, request_id="request-01", shares=1000)
        with ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(db.create_trade, [payload] * 4))
        self.assertEqual(len({t["id"] for t in rows}), 1)
        self.assertEqual(len(db.list_trades()), 1)
        self.assertIn("超预算", rows[0]["budget_warning"])
        self.assertEqual(db.find_request("request-01")["id"], rows[0]["id"])
        with self.assertRaises(ValueError):
            db.create_trade(dict(payload, shares=100))

    def test_cash_and_quotes(self):
        cfg = db.save_settings({"account": {"total_asset": 7700}})["account"]
        db.create_trade(dict(TRADE, buy_price=19.16, shares=400, buy_fee=15.08))
        self.assertIsNone(db.ledger_cash(cfg)["cash"])
        cfg = db.save_settings({"account": {"ledger_complete": True}})["account"]
        self.assertEqual(db.ledger_cash(cfg)["cash"], 20.92)
        with (
            patch.object(app, "get_shared_market_state", return_value={}),
            patch.object(app, "now_beijing", return_value=self.clock),
        ):
            with patch.object(
                app,
                "fetch_realtime_quotes",
                return_value={"600701": dict(self.q["600701"], price=19.31)},
            ):
                data = app.api_overview()
                self.assertEqual(data["used_mv"], 7724)
                self.assertEqual(data["ledger"]["cash"], 20.92)
                self.assertEqual(data["ledger"]["net_value"], 7744.92)
            with patch.object(app, "fetch_realtime_quotes", return_value={}):
                data = app.api_overview()
                self.assertIsNone(data["holdings"][0]["unrealized_pnl"])
                self.assertIsNone(data["ledger"]["net_value"])
        self.assertEqual(db.ledger_cash(dict(cfg, net_transfers=-10))["cash"], 10.92)

    def test_exact_breakeven_and_close(self):
        acct = db.get_settings()["account"]
        plan = strategies.calculate_position_plan(
            9.2,
            8.79,
            8.51,
            10.5,
            acct,
            custom_shares=100,
            market={"level": "green", "entry_blocked": False},
        )
        for offset, expected in [(0, True), (-0.01, False)]:
            amount = round((plan["breakeven"] + offset) * 100, 2)
            self.assertEqual(
                amount - db.calc_a_share_fee(amount, True) >= plan["total_cash_needed"],
                expected,
            )
        market = dict(date=DAY, freshness="confirmed_close")
        self.assertFalse(strategies.confirmed_bar(DAY, market, None, False))
        self.assertFalse(strategies.confirmed_bar("2026-12-24", market, DAY, False))
        self.assertTrue(strategies.confirmed_bar(DAY, market, DAY, False))
        self.assertTrue(
            app.market_display({}, self.clock.replace(hour=15))["close_pending"]
        )

    def test_alert_cursor_and_read_race(self):
        db.add_alert("600701", "合成", "info", "一", "消息")
        items = app.api_list_alerts(after=0)
        db.add_alert("600701", "合成", "stop_loss", "二", "消息")
        app.api_read_all_alerts(dict(ids=[a["id"] for a in items["alerts"]]))
        self.assertEqual(app.api_list_alerts(after=1)["unread"], 1)
        self.assertEqual(len(app.api_list_alerts(after=1)["alerts"]), 1)

    def test_legacy_and_empty_backup(self):
        body = dict(trades=[TRADE])

        def send(data):
            return _asgi_request(app.app, "POST", "/api/backup/import", data)[0]

        self.assertEqual(send(body), 400)
        for key in ("legacy_account_type", "_legacy_account_type"):
            self.assertEqual(send(dict(body, **{key: "paper"})), 200)
            self.assertEqual(len(db.list_trades(account_type="real")), 0)
            self.assertEqual(len(db.list_trades(account_type="paper")), 1)
        self.assertEqual(send({"trades": []}), 400)
        self.assertEqual(len(db.list_trades()), 1)

    def test_missing_daily_amount(self):
        bars = [
            dict(date=DAY, open=10, close=10, high=11, low=9, amount=None, volume=100)
        ]
        for period in ("week", "month"):
            self.assertIsNone(md._aggregate_period_bars(bars, period)[0]["amount"])

    def test_temporary_channel_and_redaction(self):
        old = db.get_settings()
        with patch.object(
            monitor, "_post_json_smart", side_effect=TimeoutError(WEBHOOK)
        ) as mocked:
            result = app.api_notify_test(
                dict(
                    channel="dingtalk",
                    notify=dict(dingtalk_webhook=WEBHOOK, feishu_webhook="irrelevant"),
                )
            )
            self.assertTrue(result["has_unknown"])
            self.assertNotIn("FAKE_TEST_TOKEN", json.dumps(result))
            mocked.assert_called_once()
        self.assertEqual(db.get_settings(), old)
        with self.assertRaises(app.HTTPException):
            app.api_save_settings(
                {"notify": {"dingtalk_webhook": "wrong@example.invalid"}}
            )
        cfg = app.api_save_settings({"notify": {"dingtalk_webhook": WEBHOOK}})
        self.assertNotIn("FAKE_TEST_TOKEN", json.dumps(cfg))
        for value in ("", "[REDACTED]"):
            app.api_save_settings({"notify": {"dingtalk_webhook": value}})
            self.assertEqual(db.get_settings()["notify"]["dingtalk_webhook"], WEBHOOK)
        app.api_save_settings({"clear_fields": ["notify.dingtalk_webhook"]})
        self.assertEqual(db.get_settings()["notify"]["dingtalk_webhook"], "")

    def test_route_success_dedup_and_restart(self):
        db.create_trade(TRADE)
        db.save_settings(
            {
                "notify": dict(
                    dingtalk_webhook=WEBHOOK,
                    dingtalk_enabled=True,
                    cooldown_mode="daily",
                )
            }
        )
        with (
            patch.object(
                monitor, "get_market_thermometer", return_value={"level": "red"}
            ),
            patch.object(monitor, "fetch_realtime_quotes", return_value=self.q),
            patch.object(
                monitor, "_post_json_smart", return_value=({"errcode": 0}, "直连")
            ) as mocked,
        ):
            for m in (2, 4, 6):
                self.q["600701"]["time"] = f"20261225140{m}00"
                monitor.evaluate_intraday_once(
                    force=True, now_bj=self.clock.replace(minute=m)
                )
                monitor._RECENT_ALERT_KEYS.clear()
            self.assertEqual(len(db.list_alerts()), 1)
            mocked.assert_called_once()
            self.assertEqual(
                monitor.delivery_results(1), dict(dingtalk="platform_accepted")
            )

    def test_slow_channels_and_index(self):
        for code in self.q:
            db.create_trade(dict(TRADE, code=code))
        db.save_settings(
            {
                "notify": dict(
                    dingtalk_webhook=WEBHOOK,
                    dingtalk_enabled=True,
                    email=dict(
                        enabled=True,
                        sender="fake@example.invalid",
                        receiver="fake@example.invalid",
                        auth_code="mock",
                    ),
                )
            }
        )
        seen = []
        start = time.monotonic()

        def delay(*args, **kw):
            seen.append((time.monotonic() - start, len(db.list_alerts())))
            time.sleep(0.20)
            if "now_bj" in kw:
                raise TimeoutError("index timeout")
            return {"has_unknown": True}

        with (
            patch.object(monitor, "get_market_thermometer", side_effect=delay),
            patch.object(monitor, "fetch_realtime_quotes", return_value=self.q),
            patch.object(monitor, "dispatch_external_notification", side_effect=delay),
        ):
            monitor.evaluate_intraday_once(now_bj=self.clock)
            time.sleep(0.45)
        self.assertEqual(len(seen), 7)
        self.assertEqual(min(n for _, n in seen), 3)
        self.assertEqual(set(monitor.delivery_results(1).values()), {"unknown"})
        print(
            "all 3 local stops before index and send, first slow call at %.3fs"
            % min(t for t, _ in seen)
        )
