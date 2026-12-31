"""Registered daily model contest. The final segment opens once per output directory."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time

import duckdb
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.neighbors import KNeighborsRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .archive import cohort
from .daily import FEATURES, TARGETS, build_panel
from .metrics import paired_block_ci, score_rows, summarize
from .split import partition, terminal, walk_forward

PROTOCOL = "v110-daily-pilot-1"
MODELS = ("persistence", "momentum", "mean_reversion", "ridge", "knn", "median_trees")
MODEL_PARAMETERS = {
    "momentum": {"weight": 0.35, "window": 5, "cap": 0.035},
    "mean_reversion": {"weight": -0.18, "cap": 0.035},
    "ridge": {"alpha": 15},
    "knn": {"n_neighbors": 31, "weights": "distance", "n_jobs": 1},
    "median_trees": {
        "loss": "quantile",
        "quantile": 0.5,
        "max_iter": 60,
        "max_leaf_nodes": 12,
        "min_samples_leaf": 100,
        "random_state": 110,
    },
}
SELECTION_RULE = (
    "Lowest development date-weighted price MAE among candidates with coverage >= .70 "
    "and paired block CI upper bound < 0; otherwise retain persistence. Never select on final results."
)


def model_predictors(name, x_train, y_train, horizon):
    if name == "persistence":
        return lambda frame: np.zeros(len(frame))
    if name == "momentum":
        cfg = MODEL_PARAMETERS[name]
        return lambda frame: np.clip(
            frame["r5"].to_numpy() * cfg["weight"] * horizon / cfg["window"],
            -cfg["cap"],
            cfg["cap"],
        )
    if name == "mean_reversion":
        cfg = MODEL_PARAMETERS[name]
        return lambda frame: np.clip(
            frame["dist_ma10"].to_numpy() * cfg["weight"] * horizon**0.5,
            -cfg["cap"],
            cfg["cap"],
        )
    if name == "ridge":
        model = make_pipeline(StandardScaler(), Ridge(**MODEL_PARAMETERS[name]))
    elif name == "knn":
        model = make_pipeline(
            StandardScaler(), KNeighborsRegressor(**MODEL_PARAMETERS[name])
        )
    elif name == "median_trees":
        model = HistGradientBoostingRegressor(**MODEL_PARAMETERS[name])
    else:
        raise ValueError("unknown registered model")
    model.fit(x_train.loc[:, FEATURES], y_train)
    return lambda frame: model.predict(frame.loc[:, FEATURES])


def _eligible(frame, label):
    return frame.dropna(subset=[*FEATURES, label, "ref"]).loc[
        lambda data: data["ref"] > 0.01
    ]


def evaluate_folds(data, folds, label, horizon, models):
    out = {m: [] for m in models}
    trial_log = []
    eligible_decisions = valid_labels = 0
    key = f"end_{horizon}"
    for fold_no, fold in enumerate(folds, start=1):
        pool = partition(data, fold.test, key)
        eligible_decisions += int(pool["ref"].notna().sum())
        valid_labels += int(pool[label].notna().sum())
        train = _eligible(partition(data, fold.train, key), label)
        cal = _eligible(partition(data, fold.calibration, key), label)
        test = _eligible(pool, label)
        if (
            train["day"].nunique() < 90
            or cal["day"].nunique() < 20
            or test["day"].nunique() < 20
        ):
            trial_log.append(
                {
                    "fold": fold_no,
                    "dates": fold.labels(),
                    "status": "insufficient_rows",
                    "train": len(train),
                    "calibration": len(cal),
                    "test": len(test),
                }
            )
            continue
        v_thresh = cal.groupby("day")["market_vol20"].first().quantile(0.75)
        environment = np.where(
            test["market_vol20"] > v_thresh,
            "high_market_volatility",
            "other_market_volatility",
        )
        for model in models:
            began = time.perf_counter()
            predict = model_predictors(model, train, train[label], horizon)
            cal_residual = cal[label].to_numpy() - predict(cal)
            values = predict(test)
            scored = score_rows(
                test["day"],
                test["ref"].to_numpy(),
                test[label].to_numpy(),
                values,
                cal_residual,
                environment,
            )
            out[model].append(scored)
            trial_log.append(
                {
                    "fold": fold_no,
                    "model": model,
                    "dates": fold.labels(),
                    "train": len(train),
                    "calibration": len(cal),
                    "test": len(test),
                    "duration_sec": round(time.perf_counter() - began, 4),
                    "metrics": summarize(
                        scored, len(pool), strata=False, bootstrap=False
                    ),
                }
            )
    return (
        {
            m: summarize(
                pd.concat(v, ignore_index=True) if v else pd.DataFrame(),
                eligible_decisions,
            )
            for m, v in out.items()
        },
        trial_log,
        valid_labels,
    )


def event_study(data, holdout_start):
    """End-of-day near-low study fixed before evaluation. No executions asserted."""
    edge = pd.Timestamp(holdout_start)
    eligible = data[
        data["all_ma_known"]
        & data["prev_low_5"].notna()
        & data["ref"].notna()
        & data["volume_ratio"].notna()
    ].copy()
    distance = eligible["ref"] / eligible["prev_low_5"] - 1
    near = distance.between(0, 0.02)
    rising = eligible["any_ma_rising"]
    eligible["group"] = np.select(
        [near & rising & (eligible["volume_ratio"] <= 0.75), near & rising, near],
        [
            "near_low_rising_ma_low_volume",
            "near_low_rising_ma_other_volume",
            "near_low_no_rising_ma",
        ],
        default="outside_near_low",
    )
    out = {}
    for split_name, rows in (
        ("pre_holdout", eligible[eligible["day"] < edge]),
        ("holdout", eligible[eligible["day"] >= edge]),
    ):
        scores = []
        comparisons = []
        for horizon in (1, 2, 3):
            endpoint = rows[f"event_end_{horizon}"]
            candidate = rows[
                endpoint.notna()
                & (
                    (endpoint < edge)
                    if split_name == "pre_holdout"
                    else (endpoint >= edge)
                )
            ]
            for group, items in candidate.groupby("group"):
                valid = items.dropna(subset=[f"high_{horizon}", f"low_{horizon}"])
                exc = valid[f"high_{horizon}"] / valid["ref"] - 1
                adverse = valid[f"low_{horizon}"] / valid["ref"] - 1
                scores.append(
                    {
                        "days_ahead": horizon,
                        "group": group,
                        "observed": len(items),
                        "valid": len(valid),
                        "independent_dates": valid["day"].nunique(),
                        "touch_plus_1pct": float((exc >= 0.01).mean())
                        if len(valid)
                        else None,
                        "touch_plus_2pct": float((exc >= 0.02).mean())
                        if len(valid)
                        else None,
                        "median_adverse_excursion": float(adverse.median())
                        if len(valid)
                        else None,
                        "p10_adverse_excursion": float(adverse.quantile(0.10))
                        if len(valid)
                        else None,
                    }
                )
            valid = candidate.dropna(
                subset=[f"high_{horizon}", f"low_{horizon}"]
            ).copy()
            valid["touch"] = valid[f"high_{horizon}"] / valid["ref"] >= 1.01
            mean_by_day = valid.groupby(["day", "group"])["touch"].mean().unstack()
            groups = [
                "near_low_rising_ma_low_volume",
                "near_low_rising_ma_other_volume",
            ]
            paired = mean_by_day.reindex(columns=groups).dropna()
            difference = paired[groups[0]] - paired[groups[1]]
            comparisons.append(
                {
                    "days_ahead": horizon,
                    "reference": groups[1],
                    "compared": groups[0],
                    "matched_signal_days": len(difference),
                    "mean_same_day_difference": float(difference.mean())
                    if len(difference)
                    else None,
                    "block_ci_95": paired_block_ci(difference),
                }
            )
        out[split_name] = scores
        out[split_name + "_same_day_comparison"] = comparisons
    return out


def _dataset_signature(conn):
    digest = hashlib.sha256()
    for symbol, first, last, content in conn.execute(
        """SELECT DISTINCT symbol,start_date,end_date,response_sha256 FROM intake_log
           WHERE state='accepted' ORDER BY symbol,start_date,end_date,response_sha256"""
    ).fetchall():
        digest.update(f"{symbol},{first},{last},{content}\n".encode())
    return digest.hexdigest()


def select_model(metrics, *, label):
    if label in ("high_1d", "low_1d"):
        # These targets have a different asymmetry. Report the comparison; no promotion.
        return "persistence"
    candidates = [
        m
        for m in MODELS
        if m != "persistence"
        and metrics[m].get("interval_coverage", 0) >= 0.70
        and metrics[m].get("mae_change_ci_yuan")
        and metrics[m]["mae_change_ci_yuan"][1] < 0
    ]
    return (
        min(candidates, key=lambda m: metrics[m]["mae_yuan"])
        if candidates
        else "persistence"
    )


def save_json(path, value):
    pending = path.with_suffix(".tmp")
    pending.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False, default=int),
        encoding="utf-8",
    )
    pending.replace(path)


def _code_signature():
    package = Path(__file__).parent
    digest = hashlib.sha256()
    for name in ("daily.py", "split.py", "metrics.py", "experiment.py"):
        digest.update((package / name).read_bytes())
    return digest.hexdigest()


def run(database, manifest, output, targets, *, reveal_final=False):
    spec, _ = cohort(manifest)
    output.mkdir(parents=True, exist_ok=True)
    receipt = output / "final-opened.json"
    if receipt.exists():
        raise FileExistsError(
            "research directory already contains a final evaluation receipt"
        )
    with duckdb.connect(str(database), read_only=True) as conn:
        intake_counts = dict(
            conn.execute(
                "SELECT state, COUNT(*) FROM intake_log GROUP BY state"
            ).fetchall()
        )
        data = build_panel(conn, spec)
        fingerprint = _dataset_signature(conn)
    manifest_fingerprint = hashlib.sha256(Path(manifest).read_bytes()).hexdigest()
    code_fingerprint = _code_signature()
    development = output / "development.json"
    identity = dict(
        protocol=PROTOCOL,
        cohort=spec["cohort_id"],
        manifest_sha256=manifest_fingerprint,
        archive_sha256=fingerprint,
        code_sha256=code_fingerprint,
    )
    with threadpool_limits(limits=2):
        if not reveal_final:
            folds = walk_forward(data.sessions, spec["holdout_start"])
            if not folds:
                raise ValueError(
                    "archive does not support a development fold; no performance was estimated"
                )
            base = dict(
                **identity,
                intake=intake_counts,
                coverage=data.diagnostics,
                model_params=MODEL_PARAMETERS,
                development_folds=[f.labels() for f in folds],
                selection_rule=SELECTION_RULE,
                evaluation_utc=datetime.now(timezone.utc).isoformat(),
                research_only=True,
                targets={},
            )
            for target in targets:
                column, horizon = TARGETS[target]
                metrics, trials, labels = evaluate_folds(
                    data.data, folds, column, horizon, MODELS
                )
                winner = select_model(metrics, label=target)
                base["targets"][target] = dict(
                    development=metrics,
                    trials=trials,
                    selected_pre_holdout=winner,
                    valid_labels=labels,
                )
                print(
                    json.dumps(
                        {
                            "target": target,
                            "folds": len(folds),
                            "selected_pre_holdout": winner,
                        }
                    ),
                    flush=True,
                )
            save_json(development, base)
            return
        base = json.loads(development.read_text(encoding="utf-8"))
        if any(base.get(key) != value for key, value in identity.items()) or set(
            base["targets"]
        ) != set(targets):
            raise ValueError(
                "final evaluation must match the preserved development run"
            )
        fold = terminal(data.sessions, spec["holdout_start"])
        # Acquire an exclusive receipt BEFORE any final scoring. Failures are retained.
        frozen = {
            key: value["selected_pre_holdout"] for key, value in base["targets"].items()
        }
        with receipt.open("x", encoding="utf-8") as file:
            json.dump(
                dict(
                    **identity,
                    opened_utc=datetime.now(timezone.utc).isoformat(),
                    development_sha256=hashlib.sha256(
                        development.read_bytes()
                    ).hexdigest(),
                    dates=fold.labels(),
                    selected=frozen,
                ),
                file,
                indent=2,
            )
        finals = {}
        for target, winner in frozen.items():
            label, horizon = TARGETS[target]
            choices = tuple(dict.fromkeys(("persistence", winner)))
            metrics, trials, labels = evaluate_folds(
                data.data, [fold], label, horizon, choices
            )
            finals[target] = {
                "metrics": metrics,
                "trials": trials,
                "valid_labels": labels,
            }
        save_json(
            output / "final.json",
            dict(
                **identity,
                fold=fold.labels(),
                targets=finals,
                event_study=event_study(data.data, spec["holdout_start"]),
                research_only=True,
            ),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--targets", nargs="+", choices=TARGETS, default=list(TARGETS))
    parser.add_argument("--reveal-final", action="store_true")
    args = parser.parse_args()
    run(
        args.data_dir / "history.duckdb",
        args.manifest,
        args.output,
        args.targets,
        reveal_final=args.reveal_final,
    )


if __name__ == "__main__":
    main()
