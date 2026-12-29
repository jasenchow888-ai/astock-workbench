import unittest
import datetime as dt
from unittest.mock import patch
from tests import isolation, test_v172_regression as base
from backend import ledger as l, db

D = "2026-12-29"
OLD = "2026-12-28"
CODE = "600872"


class Ledger(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)
        t = patch.object(l, "now_beijing", return_value=dt.datetime(2026, 12, 31, 15))
        t.start()
        self.addCleanup(t.stop)

    def buy(self, day=OLD, p=19.31, q=200, fee=5.04, code=CODE, **kw):
        return db.create_trade(
            dict(code=code, shares=q, buy_date=day, buy_price=p, buy_fee=fee, **kw)
        )

    def sale(self, q=200, p=19.29, code=CODE, charge=6.97, day=D, key="sell_001"):
        return dict(
            code=code,
            shares=q,
            sell_date=day,
            sell_price=p,
            sell_fee=charge,
            execution_time="13:23:44",
            request_id=key,
        )

    def sell(self, s):
        r = l.sale(s)
        return l.sale(dict(s, preview_id=r["preview_id"]), True)

    def test_fifo(self):
        self.buy()
        self.buy(D, 19.17, execution_time="13:02:15")
        a = l.positions(D)[0]
        self.assertEqual((a["total"], a["sellable"], a["locked"]), (400, 200, 200))
        with self.assertRaisesRegex(ValueError, "T\\+1"):
            l.sale(self.sale(300))
        s = self.sale()
        r = self.sell(s)
        self.assertEqual(r, self.sell(s))
        self.assertEqual(round(r["cash_delta"] - 3839.04, 2), 11.99)
        a = l.positions(D, {CODE: dict(price=19.35, prev_close=19.31)})[0]
        self.assertEqual(
            [
                a[k]
                for k in (
                    "total",
                    "sellable",
                    "locked",
                    "realized",
                    "unrealized",
                    "total_pnl",
                )
            ],
            [200, 0, 200, -16.01, 30.96, 14.95],
        )
        for k, v in dict(raw=19.17, lot_cost=19.1952, diluted=19.27525).items():
            self.assertAlmostEqual(a[k], v)
        self.assertEqual(l.positions("2026-12-30")[0]["sellable"], 200)
        self.assertEqual(l.reverse_sale(r["sell_id"], True)["restore"], 200)
        self.assertEqual(l.positions(D)[0]["total"], 400)

    def test_partial_fee_and_reversal(self):
        self.buy(q=100, fee=5.01)
        self.buy(q=300, fee=5.02)
        a = self.sell(self.sale(q=200, charge=5.01))
        self.assertEqual([x["qty"] for x in a["allocations"]], [100, 100])
        self.assertEqual(sum(x["sell_fee"] for x in a["allocations"]), 501)
        b = l.positions(D)[0]
        self.assertFalse(b["review"])
        self.assertIsNone(b["total_pnl"])
        self.assertEqual(
            sum(x["buy_fee"] for x in a["allocations"])
            + l.cents(b["batches"][0]["buy_fee"]),
            1003,
        )
        l.reverse_sale(a["sell_id"], True)
        self.assertEqual(l.positions(D)[0]["total"], 400)

    def test_cycle_isolation(self):
        self.buy(code="002027", p=5.57, fee=5)
        self.buy(D, 5.51, fee=5, code="002027")
        r = l.positions(D, {"002027": dict(price=5.51)})[0]
        self.assertEqual(
            [r[k] for k in ("total", "sellable", "diluted", "breakeven", "total_pnl")],
            [400, 200, 5.565, 5.59, -22],
        )
        self.buy(p=13.44, code="002727", fee=5.03)
        self.buy(p=13.44, code="002727", account_id="other")
        self.buy(p=13.44, code="002727", account_type="paper")
        self.assertEqual(
            self.sell(self.sale(p=13.49, code="002727", charge=6.32))["realized"], -1.35
        )
        self.assertEqual(len(l.positions(D)), 2)
        self.assertEqual(len(l.positions(D, kind="paper")), 1)
        self.buy("2026-12-30", code="002727")
        self.assertEqual(
            next(
                r
                for r in l.positions("2026-12-30")
                if r["code"] == "002727" and r["account_id"] == "default"
            )["realized"],
            0,
        )

    def test_preview_invalidated_and_negative(self):
        self.buy(p=1, q=300)
        s = self.sale()
        t = l.sale(s)["preview_id"]
        self.buy(p=2, q=100)
        with self.assertRaises(ValueError):
            l.sale(dict(s, preview_id=t), True)
        self.sell(s)
        self.assertLess(l.positions(D)[0]["diluted"], 0)
        self.assertFalse(l.trading("2026-12-27"))
        self.assertFalse(l.trading("2028-01-03"))

    def test_import_and_cash(self):
        text = "账户别名,市场,代码,日期,时间,方向,价格,数量,总费用,成交编号\ndefault,SH,600101,2026-12-28,,买入,10,200,5,A\ndefault,SH,600101,2026-12-29,,卖出,11,100,6,B"
        t = l.broker_csv(text)
        self.assertEqual(l.positions(D), [])
        l.broker_csv(text, t["preview_id"])
        self.assertTrue(all(r["duplicate"] for r in l.broker_csv(text)["rows"]))
        self.assertEqual(l.positions(D)[0]["total"], 100)
        with self.assertRaises(ValueError):
            l.broker_csv(text.replace("11,100", "12,100"))
        for _ in range(2):
            l.cash_entry(dict(amount=23.45, day=D, request_id="entry_123"))
        self.assertEqual(
            db.ledger_cash(db.get_settings()["account"])["net_transfers"], 23.45
        )
