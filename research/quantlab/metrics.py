"""Price-space scoring on shared rows, with uncertainty aggregated by session."""

import math

import numpy as np
import pandas as pd

ALPHA = 0.20
PRICE_THRESHOLDS = (0.30, 0.15, 0.10, 0.05, 0.03, 0.01)
REL_THRESHOLDS = (0.0025, 0.005, 0.01)
TICK_HALF = 0.005


def directions(price, ref):
    change = np.asarray(price) - np.asarray(ref)
    return np.where(change > TICK_HALF, 2, np.where(change < -TICK_HALF, 0, 1))


def forecast_intervals_and_probs(pred, ref, cal_residuals, *, alpha=ALPHA):
    """Residual distribution is frozen using the calibration segment only."""
    low_resid, high_resid = np.quantile(cal_residuals, [alpha / 2, 1 - alpha / 2])
    if not np.all(np.isfinite([low_resid, high_resid])):
        raise ValueError("invalid calibration residuals")
    lo = ref * np.exp(pred + min(0, low_resid))
    hi = ref * np.exp(pred + max(0, high_resid))
    ranks = np.sort(cal_residuals)
    down_limit = np.log(1 - TICK_HALF / ref) - pred
    up_limit = np.log(1 + TICK_HALF / ref) - pred
    # Add one count per class to avoid unearned certainty.
    down = (np.searchsorted(ranks, down_limit, side="left") + 1) / (len(ranks) + 3)
    up = (len(ranks) - np.searchsorted(ranks, up_limit, side="right") + 1) / (
        len(ranks) + 3
    )
    return lo, hi, np.column_stack((down, 1 - down - up, up))


def score_rows(day, ref, actual_log, predicted_log, cal_residuals, environment):
    actual = ref * np.exp(actual_log)
    predicted = ref * np.exp(predicted_log)
    lo, hi, prob = forecast_intervals_and_probs(predicted_log, ref, cal_residuals)
    error = np.abs(predicted - actual)
    actual_dir = directions(actual, ref)
    direction = directions(predicted, ref)
    brier = np.sum((prob - np.eye(3)[actual_dir]) ** 2, axis=1)
    return pd.DataFrame(
        {
            "day": np.asarray(day),
            "actual": actual,
            "error": error,
            "base_error": np.abs(ref - actual),
            "relative_error": error / actual,
            "covered": (lo <= actual) & (actual <= hi),
            "width": hi - lo,
            "relative_width": (hi - lo) / ref,
            "interval_score": (hi - lo)
            + 2 / ALPHA * (np.maximum(lo - actual, 0) + np.maximum(actual - hi, 0)),
            "actual_dir": actual_dir,
            "direction": direction,
            "brier": brier,
            "environment": environment,
        }
    )


def paired_block_ci(per_day, reps=500, length=5):
    """Moving blocks of session averages, paired by decision date."""
    values = np.asarray(per_day, dtype=float)
    if len(values) < 30:
        return None
    samples = np.random.default_rng(110).integers(
        0, len(values) - length + 1, (reps, math.ceil(len(values) / length))
    )
    offsets = (samples[:, :, None] + np.arange(length)).reshape(reps, -1)[
        :, : len(values)
    ]
    return [float(v) for v in np.quantile(values[offsets].mean(axis=1), [0.025, 0.975])]


def summarize(rows, opportunities, *, strata=True, bootstrap=True):
    if rows.empty:
        return {"predictions": 0, "valid_days": 0, "opportunities": opportunities}
    per_day = rows.groupby("day", sort=True)[["error", "base_error"]].mean()
    mae = float(per_day["error"].mean())
    base = float(per_day["base_error"].mean())
    matches = rows["direction"].eq(rows["actual_dir"])
    recall = matches.groupby(rows["actual_dir"]).mean()
    result = {
        "predictions": len(rows),
        "valid_days": len(per_day),
        "opportunities": opportunities,
        "predictable_fraction": len(rows) / opportunities if opportunities else None,
        "mae_yuan": mae,
        "baseline_mae_yuan": base,
        "mae_change_ci_yuan": paired_block_ci(per_day["error"] - per_day["base_error"])
        if bootstrap
        else None,
        "rmse_yuan": float(
            np.sqrt(rows["error"].pow(2).groupby(rows["day"]).mean().mean())
        ),
        "relative_mae": float(rows["relative_error"].mean()),
        "interval_coverage": float(rows["covered"].mean()),
        "mean_width_yuan": float(rows["width"].mean()),
        "mean_relative_width": float(rows["relative_width"].mean()),
        "interval_score_yuan": float(rows["interval_score"].mean()),
        "skill": (1 - mae / base) if base > 0 else None,
        "direction_accuracy": float(matches.mean()),
        "balanced_direction_accuracy": float(recall.mean())
        if len(recall) == 3
        else None,
        "direction_label_counts": {
            str(int(k)): int(v) for k, v in rows["actual_dir"].value_counts().items()
        },
        "brier_three_class": float(rows["brier"].mean()),
        "error_quantiles_yuan": {
            f"P{int(p * 100)}": float(rows["error"].quantile(p))
            for p in (0.5, 0.9, 0.95)
        },
        "hit_yuan": {
            f"{t:.2f}": float((rows["error"] <= t + 1e-10).mean())
            for t in PRICE_THRESHOLDS
        },
        "hit_relative": {
            str(t): float((rows["relative_error"] <= t).mean()) for t in REL_THRESHOLDS
        },
    }
    if strata:
        result["market_context"] = {
            str(k): summarize(sub, len(sub), strata=False, bootstrap=False)
            for k, sub in rows.groupby("environment")
        }
    return result
