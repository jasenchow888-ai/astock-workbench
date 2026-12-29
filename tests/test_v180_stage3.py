import datetime as dt
import unittest
from unittest.mock import patch

from tests import isolation, test_v172_regression as base
from tests.test_v180_plan import candles
from backend import db, ledger, review, market_data as md
from backend.forecast_engine import evaluate, morning_outcome, overnight_counts
from backend.forecast_features import classify_gap
from research.contract import validate_dataset
from research.study import run_study, walk_forward_dates, NOTE


def fixture_dataset():
    bars = []
    day = dt.date(2026, 9, 1)
    price = 10.0
    while len({b["date"] for b in bars}) < 70:
        if ledger.trading(day.isoformat()):
            bars.append(
                dict(
                    date=day.isoformat(),
                    code="600701",
                    open=price,
                    high=price + 0.2,
                    low=price - 0.2,
                    close=price,
                    volume=50000,
                    as_of=day.isoformat(),
                    raw=True,
                )
            )
            price = round(price + 0.01, 2)
        day += dt.timedelta(days=1)
    days = sorted({b["date"] for b in bars})
    return dict(
        license="fixture",
        raw_prices=bars,
        corporate_actions=[dict(code="600701", day=days[10], kind="none")],
        universe=[dict(code="600701", as_of=days[0])],
        announcements=[],
        minutes=[
            dict(
                code="600701",
                date=days[-1],
                time="09:56:00",
                bid_ticks=int(round(bars[-1]["close"] * 100)) - 1,
                ask_ticks=int(round(bars[-1]["close"] * 100)),
                displayed_qty=400,
                verified=True,
            )
        ],
    )


class Stage3(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)

    def test_contract_rejects_missing_and_unlicensed(self):
        with self.assertRaisesRegex(ValueError, "缺少字段"):
            validate_dataset({"license": "fixture"})
        data = fixture_dataset()
        data["license"] = "unknown"
        with self.assertRaisesRegex(ValueError, "无权限"):
            validate_dataset(data)
        data = fixture_dataset()
        data["raw_prices"][0]["raw"] = False
        with self.assertRaisesRegex(ValueError, "非原始价"):
            validate_dataset(data)

    def test_study_pipeline_has_no_profit_claim(self):
        data = fixture_dataset()
        report = run_study(data, db.DEFAULT_SETTINGS["account"], ledger.fee, ledger.trading)
        self.assertEqual(report["profit_conclusion"], "unavailable")
        self.assertEqual(report["probability_status"], "unavailable")
        self.assertEqual(report["note"], NOTE)
        self.assertEqual(set(report["strategies"]), {"v1_ultrashort", "v2_slowbull", "minervini_vcp", "rps_leader_dip"})
        self.assertEqual(report["baseline"]["net_realized"], 0.0)
        self.assertIsNone(report["calibration"]["brier"])
        folds = walk_forward_dates(b["date"] for b in data["raw_prices"])
        self.assertTrue(folds["train"] and folds["test"])
        self.assertTrue(set(folds["purged"]))

    def test_gap_labels_and_unknown_reference(self):
        self.assertEqual(
            [classify_gap(x, 1935) for x in (1936, 1935, 1934, None)],
            ["up", "flat", "down", None],
        )
        unknown = morning_outcome(19.36, 19.35, None, corporate_action=True, exchange_reference=None)
        self.assertIsNone(unknown["label"])
        self.assertEqual(unknown["reason"], "除权参考未知")
        known = morning_outcome(
            19.36,
            19.35,
            [dict(time="09:45", close=19.40, high=19.42, low=19.30, complete=True)],
        )
        self.assertEqual(known["label"], "up")
        self.assertEqual(known["at_0945"], 19.40)
        counts = overnight_counts(
            [
                dict(verified_raw=True, open_ticks=1936, prior_close_ticks=1935, corporate_action=False),
                dict(verified_raw=False, open_ticks=1900, prior_close_ticks=1935, corporate_action=False),
            ]
        )
        self.assertEqual(counts["samples"], 1)

    def test_forecast_stays_evidence_mode_and_settles_without_fake_label(self):
        now = dt.datetime(2026, 12, 29, 16, 30, tzinfo=md.BJ_TZ)
        rows = candles(until="2026-12-29")
        self.assertTrue(review.save("600701", now, rows, "2026-12-29"))
        view = evaluate("600701", now, rows)
        self.assertEqual(view["probability_status"], "unavailable")
        self.assertIsNone(view["probabilities"])
        self.assertEqual(view["probability_note"], "暂无可靠概率")
        self.assertFalse(view["ai_required"])
        nxt = dt.datetime(2026, 12, 30, 10, 0, tzinfo=md.BJ_TZ)
        review.settle(
            "600701",
            nxt,
            candles(until="2026-12-30"),
            "2026-12-30",
            minutes=[dict(time="09:45", close=8.21, high=8.25, low=8.18, complete=True)],
        )
        outcome = review.read("600701")["outcome"]
        self.assertIsNotNone(outcome)
        self.assertIsNone(outcome["label"])
        self.assertEqual(outcome["at_0945"], 8.21)
        self.assertIn("未核实", outcome["reason"])
        verified = review.read("600701")
        self.assertEqual(verified["probability_status"], "unavailable")
        self.assertGreaterEqual(review.validation()["records"], 1)
