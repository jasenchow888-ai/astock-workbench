import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import isolation, test_v172_regression as base
from backend import (
    db,
    ledger,
    operations,
    trade_plan as tp,
    intraday_scanner as scanner,
    storage,
    net,
    market_data as md,
)
from tests.test_v171_integration import _asgi_request
import app


DAY = "2026-12-29"
CODE = "600872"


class Stage1(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)
        t = patch.object(ledger, "now_beijing", return_value=dt.datetime(2026, 12, 31, 15))
        t.start()
        self.addCleanup(t.stop)
        db.save_settings({"account": {"ledger_complete": True, "total_asset": 7708.0}})

    def test_first_block_pause_and_source_funnel(self):
        first, known, later = operations.first_and_all(
            {"MARKET_RED", "LOW_COVERAGE", "SHADOW_ONLY"}
        )
        self.assertEqual(first, "MARKET_RED")
        self.assertEqual(known[0], "MARKET_RED")
        self.assertTrue(later)
        report = operations.coverage(
            [],
            DAY,
            60,
            45,
            lifecycle=[{"event": "startup", "ts": DAY + " 09:00:00"}],
            events=[{"job": "dynamic", "reason": "MARKET_RED"}, {"job": "star", "reason": "OBSERVED"}],
            paused=True,
        )
        self.assertGreater(report["paused_seconds"], 0)
        self.assertIn("PAUSED", report["reason_counts"])
        self.assertEqual(report["funnel_by_source"]["dynamic"]["MARKET_RED"], 1)
        idle = operations.coverage([], DAY, 60, 45)
        self.assertGreater(idle["not_running_seconds"], 0)
        self.assertIn("NOT_RUNNING", idle["reason_counts"])

    def test_reverify_and_stop_does_not_overlap(self):
        scanner.reset_scanner_runtime_state()
        scanner.SCANNER_STATE["needs_reverify"] = True
        with patch.object(scanner, "ensure_daily_universe", return_value={"reachable_map": {}}):
            scanner.run_discovery_round(
                force=True,
                source="manual",
                now_bj=dt.datetime(2026, 12, 29, 10, 26, tzinfo=md.BJ_TZ),
                universe_override={"reachable_map": {}},
            )
        self.assertTrue(scanner.SCANNER_STATE.get("needs_reverify"))
        scanner.start_scanner(poll_wait_override=0.05)
        self.addCleanup(scanner.stop_scanner)
        alive = scanner._SCANNER_THREAD
        scanner.stop_scanner()
        if alive is not None:
            self.assertFalse(alive.is_alive() and scanner._SCANNER_THREAD is not alive)

    def test_slow_read_respects_deadline(self):
        class Slow:
            status_code = 200
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=None):
                raise TimeoutError("slow read")

            def iter_content(self, n):
                raise TimeoutError("slow read")

        with patch.object(net, "_get_ordered_routes", return_value=[("直连", Slow())]):
            with self.assertRaises(RuntimeError):
                net.smart_get("https://fixture.invalid", timeout=0.2, route_group="scanner")

    def test_phone_pending_not_claimed_as_received(self):
        db.add_alert(CODE, "合成", "buy_hit", "复核", "模拟", 8.28)
        with db.get_conn() as c:
            c.execute(
                "INSERT INTO alert_delivery VALUES(1,'email','platform_accepted')"
            )
        code, body = _asgi_request(app.app, "GET", "/api/alerts?history=true")
        self.assertEqual(code, 200)
        alert = body["alerts"][0]
        self.assertEqual(alert["delivery"]["email"], "platform_accepted")
        self.assertEqual(alert["phone"]["email"], "pending_confirmation")
        code, body = _asgi_request(app.app, "POST", "/api/alerts/1/received", {})
        self.assertEqual(code, 200)
        self.assertEqual(body["phone"], "user_confirmed")

    def test_broker_snapshot_freeze_corporate_and_odd_lot(self):
        db.create_trade(dict(code=CODE, shares=200, buy_date="2026-12-28", buy_price=19.31, buy_fee=5.04))
        snap = ledger.broker_snapshot(
            dict(cash=1, frozen_cash=0, day=DAY, request_id="snap_1")
        )
        self.assertFalse(snap["matched"])
        self.assertIn("不会自动改账", snap["note"])
        ledger.freeze_hold(dict(code=CODE, qty=100, cash=0, request_id="frz_1"), True)
        pos = ledger.positions(DAY)[0]
        self.assertEqual(pos["frozen"], 100)
        self.assertEqual(pos["sellable"], 100)
        with self.assertRaisesRegex(ValueError, "可卖"):
            ledger.sale(dict(code=CODE, shares=200, sell_date=DAY, sell_price=19.29, sell_fee=6.97, request_id="sell_frz"))
        before = ledger.positions(DAY)[0]["total"]
        bonus = ledger.apply_corporate_action(
            dict(code=CODE, day=DAY, kind="bonus", qty_num=1, qty_den=10, request_id="bonus_1"),
            True,
        )
        self.assertEqual(bonus["after"], before + before // 10)
        self.assertEqual(ledger.positions(DAY)[0]["total"], bonus["after"])
        db.create_trade(dict(code="600101", shares=250, buy_date="2026-12-28", buy_price=10, buy_fee=5))
        with self.assertRaisesRegex(ValueError, "零股"):
            ledger.sale(dict(code="600101", shares=120, sell_date=DAY, sell_price=10.1, request_id="odd"))
        ledger.cash_entry(dict(amount=12.3, day=DAY, request_id="cash_other", account_id="other"))
        self.assertEqual(
            db.ledger_cash(db.get_settings()["account"])["net_transfers"], 0
        )

    def test_json_is_not_full_backup_and_telemetry_excluded(self):
        bak = db.export_backup()
        self.assertEqual(bak["backup_kind"], "json_partial")
        self.assertFalse(bak["full_backup"])
        self.assertFalse(bak["includes_fills"])
        root = Path(db.STORAGE_DIR)
        (root / "telemetry").mkdir(exist_ok=True)
        (root / "telemetry" / "telemetry_2026-12-29.jsonl").write_text("{}\n")
        names = [p.name for p in storage.files(root)]
        self.assertNotIn("telemetry_2026-12-29.jsonl", names)

    def test_formal_plan_shares_expiry_and_manual_change(self):
        frozen = tp.freeze(
            dict(
                plan_id="动态-1",
                code="600701",
                trade_date=DAY,
                source="dynamic",
                status="READY",
                shares=100,
                buy_price=8.28,
                max_buy_price=8.32,
                hard_stop=7.92,
                target_price=9.26,
                expires="2026-12-29 10:27:00",
            )
        )
        self.assertEqual(frozen["shares"], 100)
        clock = dt.datetime(2026, 12, 29, 10, 26, 18, tzinfo=md.BJ_TZ)
        rows = []
        day = dt.date(2026, 12, 28)
        while len(rows) < 90:
            if ledger.trading(day.isoformat()):
                rows.insert(0, dict(date=str(day), open=8.2, close=8.2, high=8.4, low=8.0, volume=50000))
            day -= dt.timedelta(days=1)
        db.set_meta("kline_finalized_dates", {"600701": "2026-12-28"})
        quote = dict(code="600701", time="20261229102615", price=8.27, open=8.2, low=8.01, high=8.3,
                     bid1=8.27, ask1=8.28, prev_close=8.2, volume=4000, amount=33000, is_live=True, is_demo=False)
        market = dict(level="green", v1_eligible=True, live_quote=dict(quote), freshness="intraday_live")
        with (
            patch.object(md, "local_holding_bars", return_value=rows),
            patch.object(tp.st, "get_shared_market_state", return_value=market),
            patch.object(tp.quotes, "recent", return_value={"600701": quote}),
        ):
            view = tp.assessment("600701", clock)
            self.assertEqual(view["formal_shares"], 100)
            self.assertEqual(view["plan_id"], "动态-1")
            later = tp.assessment("600701", clock.replace(minute=28))
            self.assertEqual(later["formal_shares"], 0)
            self.assertIn("EXPIRED", later["reasons"])
        tp.freeze(
            dict(
                plan_id="星标-1",
                code="600701",
                trade_date=DAY,
                source="star",
                status="READY",
                shares=100,
                buy_price=8.28,
                expires="2026-12-29 14:50:00",
            )
        )
        db.upsert_watchlist(dict(code="600701", status="focus", buy_plan_price=8.10, hard_stop_price=7.9))
        with (
            patch.object(md, "local_holding_bars", return_value=rows),
            patch.object(tp.st, "get_shared_market_state", return_value=market),
            patch.object(tp.quotes, "recent", return_value={"600701": quote}),
        ):
            changed = tp.assessment("600701", clock)
            self.assertEqual(changed["formal_shares"], 0)
            self.assertIn("PLAN_CHANGED", changed["reasons"])
