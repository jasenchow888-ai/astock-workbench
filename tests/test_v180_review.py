from tests import isolation, test_v172_regression as base
from tests.test_v180_plan import candles
import unittest
import datetime as dt
from unittest.mock import patch
from backend import db, review, market_data as md


class Reviews(unittest.TestCase):
    def setUp(self):
        fixture = base.IsolatedV172RegressionTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.now = dt.datetime(2026, 12, 29, 16, 30, tzinfo=md.BJ_TZ)

    def test_immutable(self):
        r = candles(until="2026-12-29")
        self.assertFalse(
            review.save("600701", self.now.replace(hour=14), r, "2026-12-29")
        )
        self.assertTrue(review.save("600701", self.now, r, "2026-12-29"))
        prev = review.read("600701")["record"]
        r[-1]["high"] += 2
        review.save("600701", self.now, r, "2026-12-29")
        after = self.now + dt.timedelta(days=1)
        bars = candles(until="2026-12-30")
        review.settle("600701", after, bars, "2026-12-30")
        self.assertEqual(prev, review.read("600701")["record"])
        self.assertIsNotNone(review.read("600701")["outcome"])
        self.assertIsNone(review.read("600701", as_of=self.now.isoformat())["outcome"])
        self.assertEqual(review.validation()["validated_samples"], 0)

    def test_review_once(self):
        db.save_settings({"schedule": {"report_push": True}})
        with (
            patch.object(
                review.monitor, "_enabled_external_channels", return_value=["dingtalk"]
            ),
            patch.object(
                review.monitor,
                "dispatch_external_notification",
                return_value={"has_unknown": True},
            ) as recorder,
        ):
            review.generate(self.now.replace(minute=29))
            self.assertIsNone(review.daily("2026-12-29")["body"])
            review.generate(self.now)
            review.generate(self.now)
            recorder.assert_called_once()
        self.assertEqual(
            review.daily("2026-12-29")["channels"], {"dingtalk": "unknown"}
        )

    def test_observations(self):
        rows = [
            dict(
                date=c["date"],
                verified_raw=True,
                volume=1,
                open_ticks=1935 + i,
                prior_close_ticks=1935,
                corporate_action=False,
            )
            for c, i in zip(candles(20), [1] * 3 + [0] * 4 + [-1] * 13)
        ]
        self.assertEqual(
            review.verified_counts(rows)[20], dict(up=3, flat=4, down=13, samples=20)
        )
        rows[-1]["corporate_action"] = True
        self.assertEqual(review.verified_counts(rows)[20]["samples"], 19)
