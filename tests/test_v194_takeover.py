import datetime as dt
import unittest

from tests import isolation
from tests import test_v194_quant_suite as fixtures
from backend import (
    db,
    rolling_forecast as rf,
    rolling_models,
    minute_archive as archive,
)
from backend.market_data import BJ_TZ


class RollingCausality(unittest.TestCase):
    day = "2026-12-30"

    def setUp(self):
        fixture = fixtures.V194QuantSuiteTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)

    def now(self, hhmm, seconds=5):
        return dt.datetime.fromisoformat(f"{self.day}T{hhmm}:{seconds:02}").replace(
            tzinfo=BJ_TZ
        )

    def bars(self):
        return [
            dict(
                time=(self.now("09:31") + dt.timedelta(minutes=i)).strftime("%H:%M"),
                open=10 + i * 0.01,
                close=10 + i * 0.01,
                high=10.05 + i * 0.01,
                low=9.95 + i * 0.01,
                volume=100,
                amount=1000 + i,
                complete=True,
                trade_date=self.day,
            )
            for i in range(65)
        ]

    def test_future_late_duplicate_and_model_identity(self):
        rows = self.bars()
        args = dict(now_bj=self.now("10:00"), horizons=(1,))
        gen = rf.generate_rolling_forecasts(
            "600501", self.day, rows, families=tuple(rolling_models.MODELS), **args
        )
        self.assertEqual(len(gen), 3)
        self.assertEqual({r["data_cutoff_time"] for r in gen}, {"10:00"})
        self.assertNotEqual(gen[1]["pred_return"], 0)
        self.assertNotEqual(gen[2]["pred_return"], 0)
        self.assertEqual(gen[0]["pred_return"], 0)
        self.assertEqual(
            rf.generate_rolling_forecasts("600501", self.day, rows, **args), []
        )
        changed = rf.generate_rolling_forecasts(
            "600501", self.day, rows, ewma_lambda=0.90, **args
        )
        self.assertNotEqual(
            changed[0]["config_fingerprint"], gen[0]["config_fingerprint"]
        )
        self.assertEqual(
            rf.generate_rolling_forecasts(
                "600502", self.day, rows[:30], now_bj=self.now("10:02")
            ),
            [],
        )
        self.assertEqual(
            rf.generate_rolling_forecasts("600502", "2026-12-29", rows, **args), []
        )
        early = rf.generate_rolling_forecasts(
            "600503", self.day, rows, now_bj=self.now("10:00", 1), horizons=(1, 3)
        )
        self.assertEqual(
            [(r["data_cutoff_time"], r["horizon_min"]) for r in early], [("09:59", 3)]
        )

    def test_missing_window_only_verifies_target_and_research_excluded(self):
        rows = self.bars()
        for code, mode in (("600501", "live"), ("600502", "research")):
            rf.generate_rolling_forecasts(
                code,
                self.day,
                rows,
                now_bj=self.now("10:00"),
                horizons=(5,),
                run_mode=mode,
            )
            subset = [r for r in rows if r["time"] != "10:02"]
            result = rf.verify_pending_predictions(
                code, self.day, subset, now_bj=self.now("10:05")
            )
            self.assertEqual(result["verified"], 1)
            rec = rf.get_stock_rolling_summary(code, self.day)["history"][0]
            self.assertIsNotNone(rec["actual_price"])
            self.assertIsNone(rec["actual_high"])
            self.assertEqual(rec["obstacle_outcome"], "unknown_missing_minutes")
        score = next(
            x for x in rf.compute_leaderboard()["horizons"] if x["horizon_min"] == 5
        )
        self.assertEqual(score["verified_samples"], 1)

    def test_source_unit_and_date(self):
        row = dict(
            self.bars()[0],
            amount=1000,
            volume=100,
            volume_unit="shares",
            amount_unit="yuan",
        )
        bad = dict(row, date="2026-12-29")
        self.assertEqual(
            archive.archive_bars(
                "600501", self.day, [bad, row], as_of=self.now("09:31")
            )["inserted"],
            1,
        )
        stored = archive.get_bars("600501", self.day)
        self.assertEqual(rf.compute_vwap_verified(stored)["vwap"], 10)
        self.assertIsNone(
            rf.compute_vwap_verified([dict(stored[0], volume_unit=None)])["vwap"]
        )

    def test_issue_time_rechecked_after_wait(self):
        rows = self.bars()
        result = rf.generate_rolling_forecasts(
            "600501",
            self.day,
            rows,
            horizons=(1, 3),
            now_bj=self.now("10:00"),
            clock_fn=lambda: self.now("10:01", 0),
        )
        self.assertEqual([x["horizon_min"] for x in result], [3])
        self.assertEqual(result[0]["issued_at"], self.day + " 10:01:00")

    def test_window_observation_channels_do_not_consume_cash(self):
        from unittest.mock import patch
        from backend import intraday_scanner as scanner

        code = "600701"
        signal = f"{self.day}:{code}:observation"
        cfg = {"discovery": {"enabled": True, "push_live_enabled": True}}
        now = self.now("09:40")
        quote = {"price": 10, "is_live": True, "time": now.strftime("%Y%m%d%H%M%S")}
        event = dict(
            signal_id=signal,
            trade_date=self.day,
            code=code,
            status="window_obs_local",
            delivery_status="local_only",
            event_stage="approaching",
        )
        self.assertTrue(
            db.reserve_opportunity_event(
                event, observation_mode=True, consume_quota=False
            )["ok"]
        )
        with (
            patch.object(scanner, "get_settings", return_value=cfg),
            patch.object(
                scanner, "_enabled_external_channels", return_value=["dingtalk"]
            ),
            patch.object(
                scanner,
                "dispatch_external_notification",
                return_value={"channels": ["fixture"]},
            ) as send,
        ):
            data = (
                signal,
                code,
                "测试",
                "测试",
                "仅观察",
                10,
                quote,
                {"level": "red"},
                "morning_guard_obs",
            )
            self.assertEqual(
                scanner._send_window_observation(*data, lambda: self.now("12:00")),
                "local_only",
            )
            self.assertEqual(
                scanner._send_window_observation(*data, lambda: self.now("09:42")),
                "local_only",
            )
            send.assert_not_called()
            self.assertEqual(
                scanner._send_window_observation(*data, lambda: now),
                "platform_accepted",
            )
            self.assertEqual(
                scanner._send_window_observation(*data, lambda: now), "already_reserved"
            )
            send.assert_called_once()
        self.assertEqual(db.get_quota_usage(self.day)["total_used"], 0)
        self.assertEqual(db.get_active_reserved_cash(self.day)[0], 0)
        self.assertEqual(
            db.list_opportunity_events(self.day)[0]["delivery_status"],
            "platform_accepted",
        )

    def test_additive_upgrade_preserves_old_column_hash(self):
        from pathlib import Path
        import sqlite3
        import tempfile
        from upgrade_inplace import _db_stats

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "isolated.db"
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "CREATE TABLE rolling_predictions(pred_id TEXT PRIMARY KEY, pred_price REAL)"
                )
                connection.execute(
                    "INSERT INTO rolling_predictions VALUES ('frozen',9.87)"
                )
            before = _db_stats(path)
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "ALTER TABLE rolling_predictions ADD COLUMN run_mode TEXT DEFAULT 'legacy'"
                )
            after = _db_stats(path, before["columns"])
            self.assertEqual(before["hashes"], after["hashes"])
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE rolling_predictions SET pred_price=9.99")
            self.assertNotEqual(
                before["hashes"], _db_stats(path, before["columns"])["hashes"]
            )

    def test_expiry_converts_timezone_before_comparison(self):
        from backend.trade_plan import _is_expired

        expires = self.day + "T02:05:00+00:00"
        self.assertFalse(_is_expired(expires, self.now("10:04")))
        self.assertTrue(_is_expired(expires, self.now("10:05", 0)))
        self.assertTrue(_is_expired("unknown", self.now("10:05")))

    def test_inplace_upgrade_adds_fields_without_mutating_legacy_prediction_or_minutes(
        self,
    ):
        from pathlib import Path
        import sqlite3
        import tempfile
        from upgrade_inplace import upgrade_inplace

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, old, data = [root / name for name in ("source", "old", "data")]
            for folder in (source, old, data):
                folder.mkdir()
            (source / "app.py").write_text("# candidate", encoding="utf-8")
            (old / "app.py").write_text("# old", encoding="utf-8")
            (old / "data_home.txt").write_text(str(data), encoding="utf-8")
            with sqlite3.connect(data / "workbench.db") as connection:
                connection.execute(rf._SCHEMA_SQL[0])
                connection.execute(archive._SCHEMA_SQL[0])
                connection.execute(
                    """INSERT INTO rolling_predictions(
                    pred_id,code,trade_date,horizon_min,model_version,issued_at,data_cutoff_time,
                    target_time,ref_price,pred_price,pred_low,pred_high
                ) VALUES('old','600701',?,5,'old',?,'10:00','10:05',10,10,9.9,10.1)""",
                    (self.day, self.day + " 10:00:05"),
                )
                connection.execute(
                    """INSERT INTO minute_bars(code,trade_date,minute_time,open,high,low,close)
                    VALUES('600701',?,'10:00',10,10.01,9.99,10)""",
                    (self.day,),
                )
            report = upgrade_inplace(source, old)
            for table in ("minute_bars", "rolling_predictions"):
                self.assertEqual(
                    report["before"]["hashes"][table], report["after"]["hashes"][table]
                )
                self.assertEqual(report["after"]["counts"][table], 1)
            self.assertEqual((old / "app.py").read_text(), "# candidate")
