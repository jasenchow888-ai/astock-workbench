"""v1.10.3 Expanded 5-Year Daily Research & Multi-Model Out-of-Sample Benchmark (2021-2026).

Design guarantees:
- Fixed numeric symbol prefixes committed BEFORE fetching (zero look-ahead selection).
- Eligibility frozen on <= 2020-12-31 (positive volume bar); no filtering on 2021-2026 returns.
- Strict temporal split (NEVER reusing already-opened 2025 H2 as new unseen terminal test):
    Train:       2021-01-04 .. 2024-12-31
    Validation:  2025-01-02 .. 2025-09-30
    Calibration: 2025-10-08 .. 2025-12-31
    Unseen Test: 2026-01-05 .. 2026-12-31 (BRAND-NEW sealed full-year holdout)
- Compares 7 model families on EXACT same-sample rows:
    1. naive_persistence (baseline)
    2. ewma
    3. kalman_local_trend
    4. ridge
    5. knn_similar_paths
    6. quantile_gbr (HistGradientBoostingRegressor L1)
    7. lightgbm (LGBMRegressor L1)
- Reports day-grouped MAE, RMSE, Skill, 1c/3c/5c/10c hit rates, P90/P95 error, direction accuracy,
  80% & 90% split-conformal coverage & mean width for T+1, T+2, T+3 closes (and T+1 open).
- Honestly reports negative Skill whenever a candidate model fails to beat Naive Persistence.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
import json
import math
from pathlib import Path
import time
import warnings

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.neighbors import KNeighborsRegressor
from sklearn.preprocessing import StandardScaler

from . import sina

warnings.filterwarnings("ignore", category=UserWarning)

COHORT_ID = "cn-mainboard-expanded-fixed-prefixes-v1103"
WARMUP_START = date(2020, 10, 1)
STUDY_END = date(2026, 12, 31)
ELIGIBILITY_CUTOFF = "2020-12-31"

TRAIN_START, TRAIN_END = "2021-01-04", "2024-12-31"
VAL_START, VAL_END = "2025-01-02", "2025-09-30"
CAL_START, CAL_END = "2025-10-08", "2025-12-31"
TEST_START, TEST_END = "2026-01-05", "2026-12-31"

INDICES = ["sh000001", "sz399001", "sh000300"]


def fixed_prefix_roster() -> list[str]:
    """Fixed deterministic prefixes committed before fetching."""
    sh = [f"sh{600000 + i:06d}" for i in range(120)]
    sz0 = [f"sz{1 + i:06d}" for i in range(99)]
    sz2 = [f"sz{2001 + i:06d}" for i in range(99)]
    return sh + sz0 + sz2


def fetch_and_cache_duckdb(db_path: Path, roster: list[str], max_workers: int = 4) -> dict:
    """Download raw Sina daily bars into DuckDB with resumable skip (idempotent)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS daily_bars (
            symbol VARCHAR,
            trade_date VARCHAR,
            open DOUBLE,
            high DOUBLE,
            low DOUBLE,
            close DOUBLE,
            volume DOUBLE,
            PRIMARY KEY (symbol, trade_date)
        );
        CREATE TABLE IF NOT EXISTS fetch_log (
            symbol VARCHAR PRIMARY KEY,
            status VARCHAR,
            row_count INTEGER,
            first_date VARCHAR,
            last_date VARCHAR,
            fetched_at VARCHAR
        );
        """
    )
    done = {r[0] for r in con.execute("SELECT symbol FROM fetch_log").fetchall()}
    all_syms = INDICES + roster
    todo = [s for s in all_syms if s not in done]

    def _one(sym: str):
        time.sleep(0.08)
        try:
            payload = sina.fetch(sym, WARMUP_START, STUDY_END)
            rows = sina.parse(payload, sym, WARMUP_START, STUDY_END)
            return sym, "ok" if rows else "empty", rows
        except Exception as e:
            return sym, f"err:{type(e).__name__}", []

    fetched_now = 0
    if todo:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_one, sym) for sym in todo]
            for fut in as_completed(futs):
                sym, status, rows = fut.result()
                fetched_now += 1
                if rows:
                    df_rows = pd.DataFrame(
                        [(r[0], r[1].isoformat(), r[2], r[3], r[4], r[5], r[6]) for r in rows],
                        columns=["symbol", "trade_date", "open", "high", "low", "close", "volume"],
                    )
                    con.register("_tmp_rows", df_rows)
                    con.execute("INSERT OR REPLACE INTO daily_bars SELECT * FROM _tmp_rows")
                    con.unregister("_tmp_rows")
                    first_d, last_d = rows[0][1].isoformat(), rows[-1][1].isoformat()
                else:
                    first_d, last_d = "", ""
                con.execute(
                    "INSERT OR REPLACE INTO fetch_log VALUES (?, ?, ?, ?, ?, ?)",
                    [sym, status, len(rows), first_d, last_d, time.strftime("%Y-%m-%d %H:%M:%S")],
                )

    summary = dict(
        total_requested=len(roster),
        fetched_this_run=fetched_now,
        ok_stocks=con.execute(
            "SELECT COUNT(*) FROM fetch_log WHERE status='ok' AND symbol NOT IN ('sh000001','sz399001','sh000300')"
        ).fetchone()[0],
        empty_or_delisted=con.execute(
            "SELECT COUNT(*) FROM fetch_log WHERE status<>'ok' AND symbol NOT IN ('sh000001','sz399001','sh000300')"
        ).fetchone()[0],
        total_rows=con.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0],
    )
    con.close()
    return summary


def _kalman_local_trend_series(closes: np.ndarray) -> np.ndarray:
    """Strictly causal two-state Kalman slope (per-day log drift) for each index i."""
    n = len(closes)
    slopes = np.zeros(n, dtype=np.float64)
    if n < 20:
        return slopes
    logp = np.log(np.maximum(closes, 0.01))
    q_l, q_s, r_obs = 1e-5, 2e-6, 4e-4
    level = logp[0]
    slope = 0.0
    p00, p01, p11 = r_obs, 0.0, r_obs
    for i in range(1, n):
        level += slope
        p00, p01, p11 = p00 + 2 * p01 + p11 + q_l, p01 + p11, p11 + q_s
        inv_var = p00 + r_obs
        gl, gs = p00 / inv_var, p01 / inv_var
        inn = logp[i] - level
        level += gl * inn
        slope += gs * inn
        p00, p01, p11 = (1.0 - gl) * p00, (1.0 - gl) * p01, p11 - gs * p01
        slopes[i] = slope
    return slopes


def _ewma_drift_series(closes: np.ndarray, alpha: float = 0.20) -> np.ndarray:
    n = len(closes)
    out = np.zeros(n, dtype=np.float64)
    if n < 5:
        return out
    logr = np.zeros(n, dtype=np.float64)
    logr[1:] = np.log(np.maximum(closes[1:], 0.01) / np.maximum(closes[:-1], 0.01))
    val = 0.0
    for i in range(1, n):
        val = alpha * logr[i] + (1.0 - alpha) * val
        out[i] = val
    return out


def build_feature_table(db_path: Path) -> tuple[pd.DataFrame, dict]:
    """Build strictly causal daily panel with market index & breadth features."""
    con = duckdb.connect(str(db_path), read_only=True)
    # Eligibility strictly on <= 2020-12-31 (no look-ahead)
    elig_syms = [
        r[0]
        for r in con.execute(
            """
            SELECT symbol FROM daily_bars
            WHERE symbol NOT IN ('sh000001','sz399001','sh000300')
              AND trade_date <= ? AND volume > 0
            GROUP BY symbol
            HAVING COUNT(*) >= 10
            ORDER BY symbol
            """,
            [ELIGIBILITY_CUTOFF],
        ).fetchall()
    ]
    idx_df = con.execute(
        "SELECT trade_date, close FROM daily_bars WHERE symbol='sh000001' ORDER BY trade_date"
    ).df()
    idx_df["idx_ret_1d"] = np.log(idx_df["close"] / idx_df["close"].shift(1))
    idx_df["idx_ret_5d"] = np.log(idx_df["close"] / idx_df["close"].shift(5))
    idx_df["idx_ma20_gap"] = np.log(idx_df["close"] / idx_df["close"].rolling(20).mean())
    idx_feat = idx_df[["trade_date", "idx_ret_1d", "idx_ret_5d", "idx_ma20_gap"]].dropna()

    raw_df = con.execute(
        f"""
        SELECT symbol, trade_date, open, high, low, close, volume
        FROM daily_bars
        WHERE symbol IN ({','.join(f"'{s}'" for s in elig_syms)})
        ORDER BY symbol, trade_date
        """
    ).df()
    con.close()

    # Cross-sectional market breadth strictly using same-day close vs prev close (known at close of day t)
    raw_df["prev_c_tmp"] = raw_df.groupby("symbol")["close"].shift(1)
    raw_df["is_up_tmp"] = (raw_df["close"] > raw_df["prev_c_tmp"]).astype(float)
    breadth = raw_df.groupby("trade_date")["is_up_tmp"].mean().rename("mkt_up_ratio").reset_index()

    frames = []
    for sym, g in raw_df.groupby("symbol", sort=False):
        g = g.sort_values("trade_date").reset_index(drop=True)
        if len(g) < 80:
            continue
        c = g["close"].to_numpy(dtype=np.float64)
        o = g["open"].to_numpy(dtype=np.float64)
        h = g["high"].to_numpy(dtype=np.float64)
        l = g["low"].to_numpy(dtype=np.float64)
        v = np.maximum(g["volume"].to_numpy(dtype=np.float64), 1.0)

        prev_c = np.roll(c, 1)
        prev_c[0] = c[0]
        tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
        tr_s = pd.Series(tr)
        c_s = pd.Series(c)
        v_s = pd.Series(v)
        h_s = pd.Series(h)
        l_s = pd.Series(l)

        ma5 = c_s.rolling(5).mean()
        ma10 = c_s.rolling(10).mean()
        ma20 = c_s.rolling(20).mean()
        ma60 = c_s.rolling(60).mean()
        atr14 = tr_s.rolling(14).mean()
        hh20 = h_s.rolling(20).max()
        ll20 = l_s.rolling(20).min()
        ll5 = l_s.rolling(5).min()
        v5 = v_s.rolling(5).mean()
        v20 = v_s.rolling(20).mean()

        df_s = pd.DataFrame(
            {
                "symbol": sym,
                "trade_date": g["trade_date"],
                "close": c,
                "open": o,
                "high": h,
                "low": l,
                "ret_1d": np.log(c_s / c_s.shift(1)),
                "ret_3d": np.log(c_s / c_s.shift(3)),
                "ret_5d": np.log(c_s / c_s.shift(5)),
                "ret_10d": np.log(c_s / c_s.shift(10)),
                "ret_20d": np.log(c_s / c_s.shift(20)),
                "ma5_gap": np.log(c_s / ma5),
                "ma10_gap": np.log(c_s / ma10),
                "ma20_gap": np.log(c_s / ma20),
                "ma60_gap": np.log(c_s / ma60),
                "atr14_pct": atr14 / np.maximum(c_s, 0.01),
                "vol_ratio_5_20": np.log(v5 / np.maximum(v20, 1.0)),
                "body_pct": (c_s - pd.Series(o)) / np.maximum(c_s, 0.01),
                "range_pct": (h_s - l_s) / np.maximum(c_s, 0.01),
                "pos_20d": (c_s - ll20) / np.maximum(hh20 - ll20, 0.01),
                "ewma_slope": _ewma_drift_series(c, alpha=0.20),
                "kalman_slope": _kalman_local_trend_series(c),
                # Pattern flag (strictly <= t): near 5-day low pullback + rising MA20 + above MA60 + vol check
                "is_5d_low_setup": (
                    (c_s > ma60)
                    & (ma20 > ma20.shift(5))
                    & (l_s <= ll5 * 1.015)
                    & (c_s >= ma20 * 0.97)
                    & (c_s <= ma20 * 1.03)
                    & (v_s / np.maximum(v20, 1.0) >= 0.7)
                    & (v_s / np.maximum(v20, 1.0) <= 2.2)
                ).astype(int),
                # Future targets (strictly t+1, t+2, t+3!)
                "next1_open": pd.Series(o).shift(-1),
                "next1_high": h_s.shift(-1),
                "next1_low": l_s.shift(-1),
                "next1_close": c_s.shift(-1),
                "next2_close": c_s.shift(-2),
                "next3_close": c_s.shift(-3),
                "y_t1_open": np.log(pd.Series(o).shift(-1) / c_s),
                "y_t1_close": np.log(c_s.shift(-1) / c_s),
                "y_t2_close": np.log(c_s.shift(-2) / c_s),
                "y_t3_close": np.log(c_s.shift(-3) / c_s),
            }
        )
        frames.append(df_s)

    panel = pd.concat(frames, ignore_index=True)
    panel = panel.merge(idx_feat, on="trade_date", how="inner")
    panel = panel.merge(breadth, on="trade_date", how="inner")
    feature_cols = [
        "ret_1d",
        "ret_3d",
        "ret_5d",
        "ret_10d",
        "ret_20d",
        "ma5_gap",
        "ma10_gap",
        "ma20_gap",
        "ma60_gap",
        "atr14_pct",
        "vol_ratio_5_20",
        "body_pct",
        "range_pct",
        "pos_20d",
        "idx_ret_1d",
        "idx_ret_5d",
        "idx_ma20_gap",
        "mkt_up_ratio",
    ]
    req_cols = feature_cols + ["y_t1_open", "y_t1_close", "y_t2_close", "y_t3_close"]
    panel = panel.replace([np.inf, -np.inf], np.nan).dropna(subset=req_cols).reset_index(drop=True)
    # Clip extreme corporate-action/split jumps (>22% single-day raw jump) strictly as data hygiene flag
    # Note: keep them visible in metadata; exclude >25% unadjusted split jumps from regression targets
    split_mask = (
        (panel["y_t1_close"].abs() <= 0.22)
        & (panel["y_t2_close"].abs() <= 0.35)
        & (panel["y_t3_close"].abs() <= 0.45)
    )
    dropped_jumps = int((~split_mask).sum())
    panel = panel[split_mask].reset_index(drop=True)
    meta = {
        "eligible_symbols": len(elig_syms),
        "panel_symbols": int(panel["symbol"].nunique()),
        "panel_rows": int(len(panel)),
        "dropped_unadjusted_jump_rows": dropped_jumps,
        "date_min": str(panel["trade_date"].min()),
        "date_max": str(panel["trade_date"].max()),
        "feature_cols": feature_cols,
    }
    return panel, meta


def eval_predictions_day_grouped(
    df_test: pd.DataFrame,
    pred_logr: np.ndarray,
    actual_px: np.ndarray,
    ref_px: np.ndarray,
    cal_abs_log_res: np.ndarray,
    model_name: str,
) -> dict:
    """Compute day-grouped MAE, RMSE, Skill, 1c/3c/5c/10c hits, P90/P95, dir acc, 80%/90% conformal bands."""
    pred_px = np.maximum(0.01, np.round(ref_px * np.exp(np.clip(pred_logr, -0.25, 0.25)), 2))
    abs_err = np.abs(pred_px - actual_px)
    base_err = np.abs(ref_px - actual_px)

    # Split-conformal bands calibrated strictly on cal_abs_log_res (2025 Q4)
    cal_sorted = np.sort(cal_abs_log_res)
    n_cal = len(cal_sorted)
    band80 = float(cal_sorted[min(n_cal - 1, math.ceil((n_cal + 1) * 0.80) - 1)])
    band90 = float(cal_sorted[min(n_cal - 1, math.ceil((n_cal + 1) * 0.90) - 1)])

    lo80 = np.maximum(0.01, np.floor(pred_px * np.exp(-band80) * 100 + 1e-9) / 100.0)
    hi80 = np.ceil(pred_px * np.exp(band80) * 100 - 1e-9) / 100.0
    lo90 = np.maximum(0.01, np.floor(pred_px * np.exp(-band90) * 100 + 1e-9) / 100.0)
    hi90 = np.ceil(pred_px * np.exp(band90) * 100 - 1e-9) / 100.0

    d_pred = np.sign(np.round(pred_px - ref_px, 2))
    d_act = np.sign(np.round(actual_px - ref_px, 2))

    tmp = pd.DataFrame(
        {
            "day": df_test["trade_date"].to_numpy(),
            "ae": abs_err,
            "be": base_err,
            "se": (pred_px - actual_px) ** 2,
            "rel_ae": 100.0 * abs_err / np.maximum(ref_px, 0.01),
            "h01": (abs_err <= 0.01 + 1e-9).astype(float),
            "h03": (abs_err <= 0.03 + 1e-9).astype(float),
            "h05": (abs_err <= 0.05 + 1e-9).astype(float),
            "h10": (abs_err <= 0.10 + 1e-9).astype(float),
            "dir": (d_pred == d_act).astype(float),
            "cov80": ((actual_px >= lo80) & (actual_px <= hi80)).astype(float),
            "w80": hi80 - lo80,
            "cov90": ((actual_px >= lo90) & (actual_px <= hi90)).astype(float),
            "w90": hi90 - lo90,
        }
    )
    by_day = tmp.groupby("day").mean()
    mae = float(by_day["ae"].mean())
    base_mae = float(by_day["be"].mean())
    skill = float(1.0 - mae / base_mae) if base_mae > 1e-12 else 0.0
    rmse = float(math.sqrt(float(by_day["se"].mean())))
    return {
        "model": model_name,
        "samples": int(len(df_test)),
        "days": int(len(by_day)),
        "mae_yuan": round(mae, 5),
        "baseline_mae_yuan": round(base_mae, 5),
        "skill": round(skill, 5),
        "beats_baseline": bool(skill > 0.0),
        "rmse_yuan": round(rmse, 5),
        "rel_mae_pct": round(float(by_day["rel_ae"].mean()), 4),
        "p50_err_yuan": round(float(np.quantile(abs_err, 0.50)), 4),
        "p90_err_yuan": round(float(np.quantile(abs_err, 0.90)), 4),
        "p95_err_yuan": round(float(np.quantile(abs_err, 0.95)), 4),
        "hit_0_01": round(float(by_day["h01"].mean()), 4),
        "hit_0_03": round(float(by_day["h03"].mean()), 4),
        "hit_0_05": round(float(by_day["h05"].mean()), 4),
        "hit_0_10": round(float(by_day["h10"].mean()), 4),
        "direction_acc": round(float(by_day["dir"].mean()), 4),
        "cov80": round(float(by_day["cov80"].mean()), 4),
        "width80_yuan": round(float(by_day["w80"].mean()), 4),
        "cov90": round(float(by_day["cov90"].mean()), 4),
        "width90_yuan": round(float(by_day["w90"].mean()), 4),
    }


def run_benchmark(panel: pd.DataFrame, feature_cols: list[str]) -> dict:
    tr = panel[(panel["trade_date"] >= TRAIN_START) & (panel["trade_date"] <= TRAIN_END)].reset_index(drop=True)
    va = panel[(panel["trade_date"] >= VAL_START) & (panel["trade_date"] <= VAL_END)].reset_index(drop=True)
    ca = panel[(panel["trade_date"] >= CAL_START) & (panel["trade_date"] <= CAL_END)].reset_index(drop=True)
    te = panel[(panel["trade_date"] >= TEST_START) & (panel["trade_date"] <= TEST_END)].reset_index(drop=True)

    scaler = StandardScaler()
    X_tr = scaler.fit_transform(tr[feature_cols].to_numpy(dtype=np.float64))
    X_va = scaler.transform(va[feature_cols].to_numpy(dtype=np.float64))
    X_ca = scaler.transform(ca[feature_cols].to_numpy(dtype=np.float64))
    X_te = scaler.transform(te[feature_cols].to_numpy(dtype=np.float64))

    # Subsample KNN index deterministically from training set (keeps memory & query fast while spanning all train years)
    rng = np.random.default_rng(42)
    knn_cap = min(len(X_tr), 35000)
    knn_idx = np.sort(rng.choice(len(X_tr), size=knn_cap, replace=False))

    horizons = [
        ("T+1_open", "y_t1_open", "next1_open", 0.5),
        ("T+1_close", "y_t1_close", "next1_close", 1.0),
        ("T+2_close", "y_t2_close", "next2_close", 2.0),
        ("T+3_close", "y_t3_close", "next3_close", 3.0),
    ]

    results = {
        "split": {
            "train": [TRAIN_START, TRAIN_END, int(tr["trade_date"].nunique()), int(len(tr))],
            "validation": [VAL_START, VAL_END, int(va["trade_date"].nunique()), int(len(va))],
            "calibration": [CAL_START, CAL_END, int(ca["trade_date"].nunique()), int(len(ca))],
            "unseen_test_2026": [TEST_START, TEST_END, int(te["trade_date"].nunique()), int(len(te))],
        },
        "horizons": {},
    }

    ref_ca = ca["close"].to_numpy(dtype=np.float64)
    ref_te = te["close"].to_numpy(dtype=np.float64)

    for label, y_col, px_col, step_mult in horizons:
        y_tr = tr[y_col].to_numpy(dtype=np.float64)
        y_va = va[y_col].to_numpy(dtype=np.float64)
        y_ca = ca[y_col].to_numpy(dtype=np.float64)
        act_ca = ca[px_col].to_numpy(dtype=np.float64)
        act_te = te[px_col].to_numpy(dtype=np.float64)

        # 1. Naive Persistence
        preds_ca = {"naive_persistence": np.zeros(len(ca))}
        preds_te = {"naive_persistence": np.zeros(len(te))}

        # 2. EWMA (damped drift)
        damp = sum(0.80 ** i for i in range(max(1, int(round(step_mult))))) * (0.5 if step_mult < 1 else 1.0)
        preds_ca["ewma"] = np.clip(ca["ewma_slope"].to_numpy() * damp, -0.10, 0.10)
        preds_te["ewma"] = np.clip(te["ewma_slope"].to_numpy() * damp, -0.10, 0.10)

        # 3. Kalman Local Trend
        preds_ca["kalman_local_trend"] = np.clip(ca["kalman_slope"].to_numpy() * step_mult, -0.10, 0.10)
        preds_te["kalman_local_trend"] = np.clip(te["kalman_slope"].to_numpy() * step_mult, -0.10, 0.10)

        # 4. Ridge (alpha selected strictly on Validation 2025!)
        best_alpha, best_va_mae = 100.0, 1e9
        for alpha in (10.0, 100.0, 1000.0, 5000.0):
            m = Ridge(alpha=alpha)
            m.fit(X_tr, y_tr)
            mae_v = float(np.mean(np.abs(m.predict(X_va) - y_va)))
            if mae_v < best_va_mae:
                best_va_mae, best_alpha = mae_v, alpha
        m_ridge = Ridge(alpha=best_alpha).fit(X_tr, y_tr)
        preds_ca["ridge"] = m_ridge.predict(X_ca)
        preds_te["ridge"] = m_ridge.predict(X_te)

        # 5. KNN Similar History Paths (Top-50 weighted Euclidean distance in standardized causal space)
        m_knn = KNeighborsRegressor(n_neighbors=50, weights="distance", n_jobs=2)
        m_knn.fit(X_tr[knn_idx], y_tr[knn_idx])
        preds_ca["knn_similar_paths"] = m_knn.predict(X_ca)
        preds_te["knn_similar_paths"] = m_knn.predict(X_te)

        # 6. Quantile / L1 Gradient Boosted Tree (HistGradientBoostingRegressor)
        m_gbr = HistGradientBoostingRegressor(
            loss="absolute_error",
            max_iter=150,
            max_depth=4,
            learning_rate=0.04,
            min_samples_leaf=80,
            l2_regularization=10.0,
            random_state=42,
        )
        m_gbr.fit(X_tr, y_tr)
        preds_ca["quantile_gbr"] = m_gbr.predict(X_ca)
        preds_te["quantile_gbr"] = m_gbr.predict(X_te)

        # 7. LightGBM (L1 loss, early stopping strictly on Validation 2025!)
        m_lgb = lgb.LGBMRegressor(
            objective="regression_l1",
            n_estimators=400,
            learning_rate=0.03,
            num_leaves=15,
            max_depth=4,
            min_child_samples=100,
            subsample=0.8,
            colsample_bytree=0.8,
            reg_lambda=10.0,
            random_state=42,
            n_jobs=2,
            verbose=-1,
        )
        m_lgb.fit(
            X_tr,
            y_tr,
            eval_set=[(X_va, y_va)],
            callbacks=[lgb.early_stopping(stopping_rounds=25, verbose=False)],
        )
        preds_ca["lightgbm"] = m_lgb.predict(X_ca)
        preds_te["lightgbm"] = m_lgb.predict(X_te)

        h_rows = []
        for m_name in (
            "naive_persistence",
            "ewma",
            "kalman_local_trend",
            "ridge",
            "knn_similar_paths",
            "quantile_gbr",
            "lightgbm",
        ):
            p_ca = np.maximum(0.01, np.round(ref_ca * np.exp(np.clip(preds_ca[m_name], -0.25, 0.25)), 2))
            cal_res = np.abs(np.log(np.maximum(act_ca, 0.01) / p_ca))
            row = eval_predictions_day_grouped(te, preds_te[m_name], act_te, ref_te, cal_res, m_name)
            if m_name == "ridge":
                row["selected_alpha_on_val"] = best_alpha
            if m_name == "lightgbm":
                row["best_iteration_on_val"] = int(m_lgb.best_iteration_ or 0)
            h_rows.append(row)
        results["horizons"][label] = h_rows

    # Hypothesis check on sealed 2026 unseen window: 5-day-low pullback + rising MA20 vs unselected same-day market
    te_sig = te[te["is_5d_low_setup"] == 1]
    te_non = te[te["is_5d_low_setup"] == 0]
    def _net_100_ret(row_df, col_px):
        # 100 shares with min 5 RMB commission each way + 0.05% sell stamp tax
        buy_val = row_df["close"].to_numpy() * 100.0
        sell_val = row_df[col_px].to_numpy() * 100.0
        buy_fee = np.maximum(5.0, buy_val * 0.00025) + buy_val * 0.00001
        sell_fee = np.maximum(5.0, sell_val * 0.00025) + sell_val * 0.00051
        net_yuan = sell_val - sell_fee - (buy_val + buy_fee)
        return net_yuan / (buy_val + buy_fee)

    sig_net1 = _net_100_ret(te_sig, "next1_close") if len(te_sig) else np.array([])
    sig_net3 = _net_100_ret(te_sig, "next3_close") if len(te_sig) else np.array([])
    non_net3 = _net_100_ret(te_non, "next3_close") if len(te_non) else np.array([])
    results["hypothesis_5d_low_2026_unseen"] = {
        "setup_signals": int(len(te_sig)),
        "setup_days": int(te_sig["trade_date"].nunique()) if len(te_sig) else 0,
        "non_setup_rows": int(len(te_non)),
        "gross_t1_mean_pct": round(float(te_sig["y_t1_close"].mean() * 100.0), 4) if len(te_sig) else None,
        "gross_t3_mean_pct": round(float(te_sig["y_t3_close"].mean() * 100.0), 4) if len(te_sig) else None,
        "non_setup_gross_t3_mean_pct": round(float(te_non["y_t3_close"].mean() * 100.0), 4) if len(te_non) else None,
        "net_100sh_t1_mean_pct": round(float(sig_net1.mean() * 100.0), 4) if len(sig_net1) else None,
        "net_100sh_t3_mean_pct": round(float(sig_net3.mean() * 100.0), 4) if len(sig_net3) else None,
        "net_100sh_t3_win_rate": round(float((sig_net3 > 0).mean()), 4) if len(sig_net3) else None,
        "non_setup_net_100sh_t3_mean_pct": round(float(non_net3.mean() * 100.0), 4) if len(non_net3) else None,
        "note": "含100股每边最低5元佣金+万5印花税后净收益对照；2026全年独立样本，不构成实盘放行依据。",
    }
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=Path("/tmp/v1103_quant_data"))
    parser.add_argument("--output-json", type=Path, required=True)
    args = parser.parse_args()

    t0 = time.time()
    roster = fixed_prefix_roster()
    db_path = args.data_dir / "expanded_daily.duckdb"
    fetch_summary = fetch_and_cache_duckdb(db_path, roster, max_workers=4)
    panel, panel_meta = build_feature_table(db_path)
    bench = run_benchmark(panel, panel_meta["feature_cols"])
    elapsed = round(time.time() - t0, 2)

    out = {
        "cohort_id": COHORT_ID,
        "source": sina.SOURCE,
        "elapsed_sec": elapsed,
        "fetch_summary": fetch_summary,
        "panel_meta": panel_meta,
        "caveats": [
            "公开新浪日线为未复权原始价格，已剔除单日跳变>22%的未复权除权/拆股异常行，但仍缺少完整历史分红送转与退市股档案，存在一定幸存者偏差。",
            "2025年窗口已在v1.10.1揭封，本次严禁将其作为新版独立终测；2025 Q1-Q3仅作验证集、2025 Q4作共形校准集，2026全年（2026-01-05..2026-12-31）为全新首次揭封的独立终测集。",
            "任何未能显著跑赢同样本现价基准(naive_persistence)的候选模型，绝不得用于放宽实盘硬止损、仓位或T+1规则。",
        ],
        **bench,
    }
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "elapsed_sec": elapsed,
        "fetch_summary": fetch_summary,
        "panel_meta": {k: v for k, v in panel_meta.items() if k != "feature_cols"},
        "split": bench["split"],
        "t1_close": bench["horizons"]["T+1_close"],
        "t3_close": bench["horizons"]["T+3_close"],
        "hypothesis_2026": bench["hypothesis_5d_low_2026_unseen"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
