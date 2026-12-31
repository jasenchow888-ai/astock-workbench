"""Offline walk-forward evaluation of minute forecasters on a verified archival copy.

Run with an isolated backup and optional research dependencies. No network, writes
to the archive, model activation, or use of serialized model objects.
"""

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import sqlite3
from statistics import fmean

MIN_BARS_PER_DAY = 216
MIN_TRAIN_DAYS = 30
MIN_CALIBRATION_DAYS = 10
MIN_TEST_DAYS = 5
HORIZONS = (1, 3, 5, 15, 30)
FEATURES = (
    "return_1",
    "return_3",
    "return_5",
    "return_15",
    "range_pct",
    "close_location",
)


def minute_index(text):
    hour, minute = map(int, text.split(":"))
    return hour * 60 + minute


def examples(rows, horizon):
    by_session = defaultdict(dict)
    for code, day, minute, opening, high, low, close in rows:
        try:
            t = minute_index(minute)
            values = [float(p) for p in (opening, high, low, close)]
        except (ValueError, TypeError):
            continue
        if not (571 <= t <= 690 or 781 <= t <= 900) or not all(
            math.isfinite(x) and x > 0 for x in values
        ):
            continue
        if (
            not values[2]
            <= min(values[0], values[3])
            <= max(values[0], values[3])
            <= values[1]
        ):
            continue
        by_session[code, day, t <= 690][t] = values
    by_stock_day = defaultdict(int)
    for (code, day, _), points in by_session.items():
        by_stock_day[code, day] += len(points)
    result = []
    for (code, day, _), points in sorted(by_session.items()):
        if by_stock_day[code, day] < MIN_BARS_PER_DAY:
            continue
        # Sample non-overlapping forecast targets within each code/session.
        for t in range(min(points) + 15, max(points) + 1 - horizon, horizon):
            if not all(m in points for m in range(t - 15, t + horizon + 1)):
                continue
            opening, high, low, close = points[t]
            change = [math.log(close / points[t - lag][3]) for lag in (1, 3, 5, 15)]
            location = (close - low) / (high - low) if high > low else 0.5
            result.append(
                (
                    day,
                    code,
                    t,
                    change + [(high - low) / opening, location],
                    math.log(points[t + horizon][3] / close),
                )
            )
    return sorted(result)


def load(path):
    with sqlite3.connect(
        path.resolve(strict=True).as_uri() + "?mode=ro", uri=True
    ) as db:
        return db.execute("""SELECT code,trade_date,minute_time,open,high,low,close
            FROM minute_bars WHERE complete=1 AND bar_kind='minute_ohlc' AND source='tencent_m1'
            ORDER BY trade_date,code,minute_time""").fetchall()


def _estimators(include_lightgbm):
    from sklearn.linear_model import Ridge, QuantileRegressor
    from sklearn.neighbors import KNeighborsRegressor
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    models = {
        "ridge": make_pipeline(StandardScaler(), Ridge(alpha=1.0)),
        "minute_knn": make_pipeline(
            StandardScaler(), KNeighborsRegressor(n_neighbors=20, weights="distance")
        ),
        "quantile_median": make_pipeline(
            StandardScaler(), QuantileRegressor(quantile=0.5, alpha=0.01)
        ),
    }
    if include_lightgbm:
        from lightgbm import LGBMRegressor

        models["lightgbm"] = LGBMRegressor(
            n_estimators=100, num_leaves=15, random_state=194, n_jobs=1, verbosity=-1
        )
    return models


def evaluate(rows, horizon, *, include_lightgbm=False, estimators=None):
    if horizon not in HORIZONS:
        raise ValueError("Unsupported horizon")
    samples = examples(rows, horizon)
    by_day = defaultdict(list)
    for day, _, _, features, realised in samples:
        by_day[day].append((features, realised))
    days = sorted(by_day)
    minimum = MIN_TRAIN_DAYS + MIN_CALIBRATION_DAYS + MIN_TEST_DAYS
    if len(days) < minimum:
        return {
            "status": "data_insufficient",
            "days": len(days),
            "minimum_days": minimum,
            "horizon": horizon,
        }
    import numpy as np

    def arrays(segment):
        points = [p for d in segment for p in by_day[d]]
        return np.asarray([p[0] for p in points]), np.asarray([p[1] for p in points])

    results = defaultdict(list)
    folds = []
    first_test = MIN_TRAIN_DAYS + MIN_CALIBRATION_DAYS
    for start in range(first_test, len(days) - MIN_TEST_DAYS + 1, MIN_TEST_DAYS):
        train = days[: start - MIN_CALIBRATION_DAYS]
        calibration = days[start - MIN_CALIBRATION_DAYS : start]
        test = days[start : start + MIN_TEST_DAYS]
        x_train, y_train = arrays(train)
        x_cal, y_cal = arrays(calibration)
        models = estimators() if estimators else _estimators(include_lightgbm)
        models = {"persistence": None, **models}
        folds.append(
            dict(
                train_end=train[-1],
                calibration_start=calibration[0],
                calibration_end=calibration[-1],
                test_start=test[0],
                test_end=test[-1],
            )
        )
        for name, model in models.items():
            if model is not None:
                model.fit(x_train, y_train)
            cal_pred = (
                model.predict(x_cal) if model is not None else np.zeros(len(x_cal))
            )
            lo, hi = np.quantile(y_cal - cal_pred, [0.10, 0.90])
            for day in test:
                x, y = arrays([day])
                predicted = model.predict(x) if model is not None else np.zeros(len(x))
                error = np.abs(predicted - y)
                lower, upper = predicted + lo, predicted + hi
                interval = (
                    upper
                    - lower
                    + 10 * (np.maximum(lower - y, 0) + np.maximum(y - upper, 0))
                )
                results[name].append(
                    dict(
                        day=day,
                        samples=len(y),
                        mae=float(error.mean()),
                        mse=float(np.mean(error**2)),
                        baseline=float(np.abs(y).mean()),
                        coverage=float(np.mean((lower <= y) & (y <= upper))),
                        width=float(hi - lo),
                        interval_score=float(interval.mean()),
                    )
                )
    scores = {}
    for name, measured in results.items():
        mae = fmean(r["mae"] for r in measured)
        baseline = fmean(r["baseline"] for r in measured)
        scores[name] = dict(
            days=len(measured),
            samples=sum(r["samples"] for r in measured),
            mae=mae,
            rmse=math.sqrt(fmean(r["mse"] for r in measured)),
            baseline_mae=baseline,
            skill=None if baseline == 0 else 1 - mae / baseline,
            coverage=fmean(r["coverage"] for r in measured),
            interval_width=fmean(r["width"] for r in measured),
            interval_score=fmean(r["interval_score"] for r in measured),
        )
    return dict(
        status="research_only",
        horizon=horizon,
        folds=folds,
        features=FEATURES,
        scores=scores,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive_copy", type=Path)
    parser.add_argument("--horizon", type=int, choices=HORIZONS, default=15)
    parser.add_argument("--lightgbm", action="store_true")
    args = parser.parse_args()
    print(
        json.dumps(
            evaluate(
                load(args.archive_copy), args.horizon, include_lightgbm=args.lightgbm
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
