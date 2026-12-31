import importlib.util
import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

QUANT_EXTRAS = all(
    importlib.util.find_spec(name) for name in ("duckdb", "numpy", "pandas", "sklearn")
)

if QUANT_EXTRAS:
    import duckdb
    import numpy as np
    import pandas as pd

    from research.quantlab.archive import (
        DAILY_SCHEMA,
        SourceError,
        parse_day_response,
        run,
    )
    from research.quantlab.daily import FEATURES, build_panel
    from research.quantlab.export import export
    from research.quantlab.metrics import forecast_intervals_and_probs, score_rows
    from research.quantlab.sina import parse
    from research.quantlab.split import partition, terminal, walk_forward


@unittest.skipUnless(QUANT_EXTRAS, "requires research/quantlab/requirements.txt")
class QuantLabTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.database = self.directory / "history.duckdb"
        self.spec = {
            "primary_codes": ["sh600000"],
            "indices": ["sh000001"],
            "diagnostic_codes": [],
            "warmup_start": "2020-12-01",
            "eligibility_date": "2020-12-31",
            "start": "2021-01-01",
            "end": "2025-12-31",
        }
        self.manifest = self.directory / "cohort.json"
        self.manifest.write_text(json.dumps(self.spec), encoding="utf-8")

    def test_tencent_candle_validation(self):
        day = date(2020, 12, 31)
        symbol = "sh600000"
        bar = ["2020-12-31", "9", "10", "10.5", "8.5", "100"]
        for file in (
            {"qfqday": [bar]},
            {"day": [bar, bar]},
            {"day": [bar[:3] + ["8"] + bar[4:]]},
            {"day": [bar[:5] + ["NaN"]]},
        ):
            with self.subTest(file=file), self.assertRaises(SourceError):
                parse_day_response(
                    json.dumps({"code": 0, "data": {symbol: file}}), symbol, day, day
                )
        self.assertEqual(
            parse_day_response(
                json.dumps({"code": 0, "data": {symbol: {"day": [bar]}}}),
                symbol,
                day,
                day,
            )[0][2:],
            (9, 10.5, 8.5, 10, 100),
        )

    def test_sina_strict_wrapper_and_requested_window(self):
        candles = [
            {
                "day": day,
                "open": "9",
                "close": "10",
                "high": "11",
                "low": "8",
                "volume": "4351",
            }
            for day in ("2020-12-31", "2021-01-04")
        ]
        payload = (
            "/*<script>location.href='//sina.com';</script>*/\n"
            "var KLC_KL_sh600000=(" + json.dumps(candles) + ");"
        ).encode()
        day = date(2020, 12, 31)
        self.assertEqual(
            parse(payload, "sh600000", day, day),
            [("sh600000", day, 9, 11, 8, 10, 43.51)],
        )
        with self.assertRaises(SourceError):
            parse(payload, "sh600001", day, day)

    def test_archive_resumes_and_preserves_source_isolation(self):
        calls = []

        def quote(symbol, first, last):
            calls.append(symbol)
            bar = [first.isoformat(), 9, 10, 11, 8, 100]
            return json.dumps({"code": 0, "data": {symbol: {"day": [bar]}}}).encode()

        args = dict(
            max_requests=1,
            minimum_delay=0.25,
            pause_file=self.directory / "PAUSE",
            remote=quote,
        )
        run(self.database, self.manifest, **args)
        run(self.database, self.manifest, **args)
        self.assertEqual(calls, ["sh000001", "sh600000"])
        with self.assertRaises(ValueError):
            run(self.database, self.manifest, **args, source="another_provider")
        destination = self.directory / "parquet"
        self.assertEqual(export(self.database, destination), 2)
        self.assertEqual(
            len(list(destination.glob("period=1d/year=2020/symbol=*/*.parquet"))), 2
        )
        with self.assertRaises(FileExistsError):
            export(self.database, destination)

    def test_features_use_only_observable_rows_and_no_gap_skipping(self):
        sessions = pd.bdate_range("2020-12-01", "2021-03-01")
        decision = pd.Timestamp("2021-02-01")
        with duckdb.connect() as conn:
            conn.execute(DAILY_SCHEMA)
            rows = [
                (symbol, day.date(), 10, 11, 9, 10, 100, "test", "fixture")
                for symbol in ["sh000001", "sh600000"]
                for day in sessions
            ]
            conn.executemany(
                "INSERT INTO daily_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
            )
            before = build_panel(conn, self.spec).data.set_index("day").loc[decision]
            conn.execute(
                "UPDATE daily_bars SET close=11 WHERE trade_date > ?", [decision.date()]
            )
            conn.execute(
                "DELETE FROM daily_bars WHERE symbol='sh600000' AND trade_date='2021-02-02'"
            )
            after = build_panel(conn, self.spec).data.set_index("day").loc[decision]
        pd.testing.assert_series_equal(
            before.loc[list(FEATURES)], after.loc[list(FEATURES)]
        )
        self.assertTrue(pd.isna(after["log_close_3d"]))
        self.assertTrue(pd.isna(after["log_open_1d"]))
        self.assertEqual(after["end_3"], pd.Timestamp("2021-02-04"))

    def test_date_purge_and_holdout(self):
        sessions = pd.bdate_range("2021-01-01", "2025-12-31")
        holdout = "2025-07-01"
        fold = walk_forward(sessions, holdout)[0]
        self.assertGreater(
            sessions.get_loc(fold.calibration[0]) - sessions.get_loc(fold.train[-1]), 3
        )
        self.assertGreater(
            sessions.get_loc(fold.test[0]) - sessions.get_loc(fold.calibration[-1]), 3
        )
        frame = pd.DataFrame(
            {
                "day": [fold.train[-1]] * 2,
                "end_3": [fold.train[-1], fold.calibration[0]],
            }
        )
        self.assertEqual(len(partition(frame, fold.train, "end_3")), 1)
        self.assertEqual(terminal(sessions, holdout).test[0], pd.Timestamp(holdout))
        with self.assertRaises(ValueError):
            terminal(sessions[:-1], holdout)

    def test_coverage_alone_does_not_reward_wider_intervals(self):
        now = pd.to_datetime(["2024-01-02"])
        refs = np.array([10.0])
        pred, truth = np.array([0.0]), np.array([0.0])
        a = score_rows(
            now, refs, truth, pred, np.linspace(-0.015, 0.015, 100), ["test"]
        )
        b = score_rows(now, refs, truth, pred, np.linspace(-0.05, 0.05, 100), ["test"])
        self.assertTrue(a["covered"].iat[0] and b["covered"].iat[0])
        self.assertLess(a["interval_score"].iat[0], b["interval_score"].iat[0])
        _, _, prob = forecast_intervals_and_probs(
            pred, refs, np.linspace(-0.05, 0.05, 100)
        )
        np.testing.assert_allclose(prob.sum(axis=1), 1)
        self.assertTrue((prob > 0).all())
