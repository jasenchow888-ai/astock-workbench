import unittest
from tests import isolation
from backend import db, ledger
from research.replay import simulate


class Replay(unittest.TestCase):
    def test_t1_and_purge(self):
        cfg = db.DEFAULT_SETTINGS["account"]
        buy = dict(
            id="a",
            quote_time="2026-12-28 10:20:00",
            decision_time="2026-12-28 10:19:58",
            features_as_of="2026-12-28 10:19:00",
            code="600123",
            side="buy",
            qty=100,
            verified=True,
            suspended=False,
            limit_locked=False,
            bid_ticks=827,
            ask_ticks=828,
            displayed_qty=400,
            hard_ticks=792,
            target_ticks=926,
            max_ticks=832,
            final_pass=True,
        )
        sell = dict(buy, id="b", side="sell", quote_time="2026-12-28 14:00:00")
        s2 = dict(
            sell, id="c", quote_time="2026-12-29 09:56:00", bid_ticks=920, ask_ticks=921
        )
        r = simulate([buy, sell, s2], cfg, ledger.fee, ledger.trading)
        self.assertEqual(r["closed_sales"], 1)
        self.assertEqual(r["remaining"], {})
        self.assertEqual(r["rejected"], {"T+1或持仓不足": 1})
        self.assertAlmostEqual(r["cash"] - cfg["total_asset"], r["net_realized"])
        with self.assertRaises(ValueError):
            simulate(
                [dict(buy, features_as_of="2027-01-01")],
                cfg,
                ledger.fee,
                ledger.trading,
            )
