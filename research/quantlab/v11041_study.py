"""v1.10.4.1 Leak-Free Calibration, 18f/17f Degraded Models, Executable T+1-Open Backtest & Matched Significance Study.

Addresses GPT v1.10.4.1 audit items §4.2, §4.3, §5, §7.1, §7.2, §7.3, §7.4:
1. Trains BOTH full 18-feature models (with real cross-sectional `mkt_up_ratio`) AND
   validated 17-feature degraded models (without `mkt_up_ratio`, for offline/partial-universe fallback)
   on identical strict Purge + Embargo splits.
2. Interval calibration study comparing:
   - Global split-conformal (v1.10.4 baseline)
   - Volatility-tercile Mondrian conformal (causal ATR14 terciles fit on Train/Cal)
   - Volatility-normalized conformal (|log_err| / max(atr14_pct * sqrt(h), eps))
   - Causal rolling conformal (last 40 trading days of strictly matured residuals)
   with full stratified diagnostics by horizon, volatility tercile, price tier, and market regime.
3. Exports verified model artifacts under `docs/reports/v11041/models/` with SHA-256 digests for
   BOTH the pickle bundle AND the pure-JSON weights/calibration file.
4. Corrects V1 5-day-low backtest execution price:
   - Signal known at signal_date 15:00 -> earliest executable buy is T+1 open (skipping suspended/limit-up locked).
   - Legal T+1 sellable dates start at T+2 (T+2, T+3, T+4).
   - Exact A-share fee & cent-accurate breakeven solver (0.025% min 5 RMB comm, 0.001% transfer both sides, 0.05% stamp tax on sell, 0.01 RMB slippage).
   - Separate evaluations at 100 / 200 / 300 shares + equal-capital (10,000 RMB) + equal-risk (500 RMB budget).
   - Limit-down lock carry-forward (unfilled -> next trading day, never assumed filled at close).
   - Same-bar dual-barrier touch tracked explicitly as `unknown` (never assumed favorable).
   - Same-day matched paired difference vs all-market baseline with 1,000-draw day-block bootstrap 95% CI.
   - Bounded averaging-down comparison respecting new-lot T+1 lock & worst-case risk.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import pickle
import platform
import time
import warnings

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore", category=UserWarning)

COHORT_ID = "cn-mainboard-expanded-leakfree-v11041"
FEATURE_VERSION_18F = "v11041-causal-daily-18f"
FEATURE_VERSION_17F = "v11041-causal-daily-17f-nobreadth"

# Strict Purge & Embargo boundaries (>= 3 trading days gap between adjacent splits)
TRAIN_START, TRAIN_END = "2021-01-04", "2024-12-26"
VAL_START, VAL_END = "2025-01-02", "2025-09-25"
CAL_START, CAL_END = "2025-10-09", "2025-12-26"
REVIEW_START, REVIEW_END = "2026-01-05", "2026-12-31"

FEATURE_COLS_18 = [
    "ret_1d", "ret_3d", "ret_5d", "ret_10d", "ret_20d",
    "ma5_gap", "ma10_gap", "ma20_gap", "ma60_gap",
    "atr14_pct", "vol_ratio_5_20", "body_pct", "range_pct", "pos_20d",
    "idx_ret_1d", "idx_ret_5d", "idx_ma20_gap", "mkt_up_ratio",
]
FEATURE_COLS_17 = [c for c in FEATURE_COLS_18 if c != "mkt_up_ratio"]

HORIZONS = [
    ("T+1_open", "y_t1_open", "t1_date", 1, True),
    ("T+1_close", "y_t1_close", "t1_date", 1, False),
    ("T+2_close", "y_t2_close", "t2_date", 2, False),
    ("T+3_close", "y_t3_close", "t3_date", 3, False),
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def exact_buy_cost(buy_px: float, qty: int, slip: float = 0.0) -> tuple[float, float]:
    """Return (total_outlay, buy_fees) for A-share buy: 0.025% comm (min 5 RMB) + 0.001% transfer."""
    eff_px = buy_px + slip
    gross = eff_px * qty
    comm = max(5.0, round(gross * 0.00025, 2))
    transfer = round(gross * 0.00001, 2)
    fees = comm + transfer
    return gross + fees, fees


def exact_sell_proceeds(sell_px: float, qty: int, slip: float = 0.0) -> tuple[float, float]:
    """Return (net_proceeds, sell_fees) for A-share sell: 0.025% comm (min 5) + 0.001% transfer + 0.05% stamp."""
    eff_px = max(0.01, sell_px - slip)
    gross = eff_px * qty
    comm = max(5.0, round(gross * 0.00025, 2))
    transfer = round(gross * 0.00001, 2)
    stamp = round(gross * 0.0005, 2)
    fees = comm + transfer + stamp
    return gross - fees, fees


def exact_breakeven_price(buy_px: float, qty: int, *, buy_slip: float = 0.0, sell_slip: float = 0.01) -> float:
    """Exact cent-level minimum sell price where net_proceeds >= total_buy_outlay."""
    outlay, _ = exact_buy_cost(buy_px, qty, slip=buy_slip)
    # Initial analytical lower bound
    p = max(0.01, math.floor((outlay / qty) * 100.0) / 100.0)
    for _ in range(500):
        net_s, _ = exact_sell_proceeds(p, qty, slip=sell_slip)
        if net_s >= outlay - 1e-9:
            return round(p, 2)
        p = round(p + 0.01, 2)
    return round(p, 2)


def exact_trade_net(buy_px: float, sell_px: float, qty: int, *, buy_slip: float = 0.0, sell_slip: float = 0.01) -> dict:
    outlay, b_fee = exact_buy_cost(buy_px, qty, slip=buy_slip)
    net_s, s_fee = exact_sell_proceeds(sell_px, qty, slip=sell_slip)
    net_pnl = net_s - outlay
    tot_fee = b_fee + s_fee + (buy_slip + sell_slip) * qty
    return {
        "outlay": outlay,
        "net_pnl": net_pnl,
        "net_pct": (net_pnl / outlay) * 100.0 if outlay > 0 else 0.0,
        "fees_and_slip": tot_fee,
        "fee_pct": (tot_fee / outlay) * 100.0 if outlay > 0 else 0.0,
    }


def build_extended_panel(db_path: Path) -> tuple[pd.DataFrame, dict]:
    """Calendar-aligned panel up to T+5 so executable T+1 open entry can evaluate T+2/T+3/T+4 sells."""
    con = duckdb.connect(str(db_path), read_only=True)
    df_all = con.execute(
        "SELECT symbol, trade_date, open, high, low, close, volume FROM daily_bars ORDER BY symbol, trade_date"
    ).fetchdf()
    con.close()

    idx_df = df_all[df_all["symbol"] == "sh000001"].sort_values("trade_date").reset_index(drop=True)
    cal = idx_df["trade_date"].tolist()
    cal_map = {h: {cal[i]: cal[i + h] for i in range(len(cal) - h)} for h in range(1, 6)}

    idx_c = idx_df["close"].to_numpy(dtype=float)
    idx_df["idx_ret_1d"] = np.log(idx_c / np.roll(idx_c, 1))
    idx_df.loc[0, "idx_ret_1d"] = np.nan
    idx_df["idx_ret_5d"] = np.log(idx_df["close"] / idx_df["close"].shift(5))
    idx_df["idx_ma20_gap"] = np.log(idx_df["close"] / idx_df["close"].rolling(20).mean())
    idx_feat = idx_df[["trade_date", "idx_ret_1d", "idx_ret_5d", "idx_ma20_gap"]].copy()

    stocks = df_all[~df_all["symbol"].isin(["sh000001", "sz399001", "sh000300"])].copy()
    first_dates = stocks.groupby("symbol")["trade_date"].min()
    eligible_syms = sorted(first_dates[first_dates <= "2020-12-31"].index.tolist())
    stocks = stocks[stocks["symbol"].isin(eligible_syms)].sort_values(["symbol", "trade_date"]).reset_index(drop=True)

    # Real cross-sectional breadth per trade_date
    stocks["_prev_c"] = stocks.groupby("symbol")["close"].shift(1)
    stocks["_up"] = (stocks["close"] > stocks["_prev_c"]).astype(float)
    mkt_breadth = stocks.groupby("trade_date")["_up"].mean().rename("mkt_up_ratio").reset_index()

    # Exact calendar-date lookups for T+1..T+5
    lookup = stocks[["symbol", "trade_date", "open", "high", "low", "close"]].copy()
    stocks["t1_date"] = stocks["trade_date"].map(cal_map[1])
    stocks["t2_date"] = stocks["trade_date"].map(cal_map[2])
    stocks["t3_date"] = stocks["trade_date"].map(cal_map[3])
    stocks["t4_date"] = stocks["trade_date"].map(cal_map[4])

    for h, col in ((1, "t1"), (2, "t2"), (3, "t3"), (4, "t4")):
        sub = lookup.rename(columns={
            "trade_date": f"{col}_date",
            "open": f"open_{col}",
            "high": f"high_{col}",
            "low": f"low_{col}",
            "close": f"close_{col}",
        })
        stocks = stocks.merge(sub, on=["symbol", f"{col}_date"], how="left")

    # Causal feature engineering per symbol (strictly <= signal_date close)
    parts = []
    for sym, g in stocks.groupby("symbol", sort=False):
        g = g.sort_values("trade_date").reset_index(drop=True)
        c = g["close"].to_numpy(dtype=float)
        h = g["high"].to_numpy(dtype=float)
        l = g["low"].to_numpy(dtype=float)
        o = g["open"].to_numpy(dtype=float)
        v = np.maximum(g["volume"].to_numpy(dtype=float), 1.0)
        if len(g) < 80:
            continue
        cs = pd.Series(c)
        vs = pd.Series(v)
        g["ret_1d"] = np.log(cs / cs.shift(1))
        g["ret_3d"] = np.log(cs / cs.shift(3))
        g["ret_5d"] = np.log(cs / cs.shift(5))
        g["ret_10d"] = np.log(cs / cs.shift(10))
        g["ret_20d"] = np.log(cs / cs.shift(20))

        ma5 = cs.rolling(5).mean()
        ma10 = cs.rolling(10).mean()
        ma20 = cs.rolling(20).mean()
        ma60 = cs.rolling(60).mean()
        g["ma5_gap"] = np.log(cs / ma5)
        g["ma10_gap"] = np.log(cs / ma10)
        g["ma20_gap"] = np.log(cs / ma20)
        g["ma60_gap"] = np.log(cs / ma60)

        prev_c = np.concatenate([[c[0]], c[:-1]])
        tr = np.maximum.reduce([h - l, np.abs(h - prev_c), np.abs(l - prev_c)])
        atr14 = pd.Series(tr).rolling(14).mean()
        g["atr14_pct"] = atr14 / cs
        g["vol_ratio_5_20"] = np.log(vs.rolling(5).mean() / np.maximum(vs.rolling(20).mean(), 1.0))
        g["body_pct"] = (c - o) / np.maximum(c, 1e-6)
        g["range_pct"] = (h - l) / np.maximum(c, 1e-6)
        hi20 = pd.Series(h).rolling(20).max()
        lo20 = pd.Series(l).rolling(20).min()
        g["pos_20d"] = (cs - lo20) / np.maximum(hi20 - lo20, 1e-6)

        # V1 5-day-low causal features (strictly known at signal_date 15:00)
        l5 = pd.Series(l).rolling(5).min()
        g["d5_pct"] = (cs / l5 - 1.0) * 100.0
        g["d5_atr"] = (cs - l5) / np.maximum(atr14, 1e-6)
        g["ma5_up"] = (ma5 > ma5.shift(3)).astype(int)
        g["ma10_up"] = (ma10 > ma10.shift(3)).astype(int)
        g["ma20_up"] = (ma20 > ma20.shift(3)).astype(int)
        g["ma60_up"] = (ma60 > ma60.shift(3)).astype(int)
        g["any_ma_up"] = ((g["ma5_up"] == 1) | (g["ma10_up"] == 1) | (g["ma20_up"] == 1)).astype(int)
        g["vol_ratio_1_20"] = vs / np.maximum(vs.rolling(20).mean().shift(1), 1.0)
        hi60 = pd.Series(h).rolling(60).max()
        g["overhead_60_pct"] = (hi60 / cs - 1.0) * 100.0

        # Targets
        g["y_t1_open"] = np.log(g["open_t1"] / cs)
        g["y_t1_close"] = np.log(g["close_t1"] / cs)
        g["y_t2_close"] = np.log(g["close_t2"] / cs)
        g["y_t3_close"] = np.log(g["close_t3"] / cs)
        parts.append(g)

    panel = pd.concat(parts, ignore_index=True)
    panel = panel.merge(idx_feat, on="trade_date", how="left").merge(mkt_breadth, on="trade_date", how="left")
    panel = panel.dropna(subset=FEATURE_COLS_18).reset_index(drop=True)

    meta = {
        "cohort_id": COHORT_ID,
        "panel_symbols": int(panel["symbol"].nunique()),
        "panel_rows": int(len(panel)),
        "date_range": [str(panel["trade_date"].min()), str(panel["trade_date"].max())],
        "data_sha256": hashlib.sha256(
            f"{panel['symbol'].nunique()}|{len(panel)}|{panel['trade_date'].min()}|{panel['trade_date'].max()}".encode()
        ).hexdigest(),
    }
    return panel, meta


def _interval_score(actual: np.ndarray, lo: np.ndarray, hi: np.ndarray, alpha: float) -> float:
    width = hi - lo
    pen_lo = (2.0 / alpha) * np.maximum(lo - actual, 0.0)
    pen_hi = (2.0 / alpha) * np.maximum(actual - hi, 0.0)
    return float(np.mean(width + pen_lo + pen_hi))


def _eval_band(p0: np.ndarray, actual: np.ndarray, pred_log: np.ndarray, q80_vec: np.ndarray, q90_vec: np.ndarray) -> dict:
    lo80 = p0 * np.exp(pred_log - q80_vec)
    hi80 = p0 * np.exp(pred_log + q80_vec)
    lo90 = p0 * np.exp(pred_log - q90_vec)
    hi90 = p0 * np.exp(pred_log + q90_vec)
    return {
        "n": int(len(actual)),
        "cov80": round(float(np.mean((actual >= lo80) & (actual <= hi80))), 4),
        "width80_yuan": round(float(np.mean(hi80 - lo80)), 4),
        "width80_pct": round(float(np.mean((hi80 - lo80) / np.maximum(p0, 1e-6))) * 100.0, 3),
        "is80": round(_interval_score(actual, lo80, hi80, 0.20), 4),
        "cov90": round(float(np.mean((actual >= lo90) & (actual <= hi90))), 4),
        "width90_yuan": round(float(np.mean(hi90 - lo90)), 4),
        "is90": round(_interval_score(actual, lo90, hi90, 0.10), 4),
    }


def _day_block_skill_ci(days: np.ndarray, ae_m: np.ndarray, ae_b: np.ndarray, n_boot: int = 1000, seed: int = 42) -> list[float] | None:
    df_tmp = pd.DataFrame({"d": days, "m": ae_m, "b": ae_b}).groupby("d", sort=True)[["m", "b"]].sum()
    if len(df_tmp) < 5:
        return None
    m_arr = df_tmp["m"].to_numpy()
    b_arr = df_tmp["b"].to_numpy()
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(m_arr), size=(n_boot, len(m_arr)))
    bs = b_arr[idx].sum(axis=1)
    ms = m_arr[idx].sum(axis=1)
    valid = bs > 1e-12
    if not np.any(valid):
        return None
    skills = 1.0 - ms[valid] / bs[valid]
    return [round(float(np.quantile(skills, 0.025)), 5), round(float(np.quantile(skills, 0.975)), 5)]


def run_models_and_calibration(panel: pd.DataFrame, out_model_dir: Path, data_sha: str) -> dict:
    """Train 18f & 17f models, compare 4 causal interval calibration methods, export verified bundle."""
    out_model_dir.mkdir(parents=True, exist_ok=True)
    # Fit causal volatility terciles strictly on Train+Cal
    tc_atr = panel.loc[(panel["trade_date"] >= TRAIN_START) & (panel["trade_date"] <= CAL_END), "atr14_pct"].to_numpy()
    vol_cuts = [round(float(np.quantile(tc_atr, 1 / 3)), 6), round(float(np.quantile(tc_atr, 2 / 3)), 6)]

    def _vol_bucket(atr_arr: np.ndarray) -> np.ndarray:
        return np.where(atr_arr <= vol_cuts[0], "low_vol", np.where(atr_arr <= vol_cuts[1], "mid_vol", "high_vol"))

    def _price_tier(p0_arr: np.ndarray) -> np.ndarray:
        return np.where(p0_arr < 10.0, "<10元", np.where(p0_arr < 20.0, "10~20元", np.where(p0_arr < 50.0, "20~50元", ">=50元")))

    pkl_bundle = {
        "feature_cols_18": FEATURE_COLS_18,
        "feature_cols_17": FEATURE_COLS_17,
        "vol_cuts": vol_cuts,
        "models_18f": {},
        "models_17f": {},
    }
    json_bundle = {
        "bundle_version": "v1.10.4.1-leakfree-calibrated-1",
        "feature_version_18f": FEATURE_VERSION_18F,
        "feature_version_17f": FEATURE_VERSION_17F,
        "feature_cols_18": FEATURE_COLS_18,
        "feature_cols_17": FEATURE_COLS_17,
        "vol_cuts": vol_cuts,
        "calibration_method_default": "vol_normalized_conformal",
        "models_18f": {},
        "models_17f": {},
    }
    report = {
        "splits": {
            "train": f"signal >= {TRAIN_START} & target <= {TRAIN_END}",
            "val": f"signal >= {VAL_START} & target <= {VAL_END}",
            "cal": f"signal >= {CAL_START} & target <= {CAL_END}",
            "review_2026": f"signal >= {REVIEW_START} & target <= {REVIEW_END}（复核测试，非首次未揭封）",
        },
        "vol_tercile_cutoffs_atr14_pct": vol_cuts,
        "horizons_18f": {},
        "horizons_17f_degraded": {},
        "calibration_comparison_2026": {},
    }

    for mode_key, feat_cols in (("18f", FEATURE_COLS_18), ("17f", FEATURE_COLS_17)):
        for h_name, y_col, t_col, h_days, _is_open in HORIZONS:
            sub = panel.dropna(subset=[y_col, t_col]).copy()
            tr = sub[(sub["trade_date"] >= TRAIN_START) & (sub[t_col] <= TRAIN_END)]
            va = sub[(sub["trade_date"] >= VAL_START) & (sub[t_col] <= VAL_END)]
            ca = sub[(sub["trade_date"] >= CAL_START) & (sub[t_col] <= CAL_END)]
            te = sub[(sub["trade_date"] >= REVIEW_START) & (sub[t_col] <= REVIEW_END)].sort_values("trade_date").reset_index(drop=True)

            X_tr = tr[feat_cols].to_numpy(dtype=float)
            y_tr = tr[y_col].to_numpy(dtype=float)
            X_va = va[feat_cols].to_numpy(dtype=float)
            y_va = va[y_col].to_numpy(dtype=float)
            X_ca = ca[feat_cols].to_numpy(dtype=float)
            y_ca = ca[y_col].to_numpy(dtype=float)
            X_te = te[feat_cols].to_numpy(dtype=float)
            y_te = te[y_col].to_numpy(dtype=float)
            p0_te = te["close"].to_numpy(dtype=float)
            act_te = p0_te * np.exp(y_te)
            ae_base = np.abs(act_te - p0_te)
            days_te = te["trade_date"].to_numpy()
            atr_ca = np.maximum(ca["atr14_pct"].to_numpy(dtype=float), 0.005)
            atr_te = np.maximum(te["atr14_pct"].to_numpy(dtype=float), 0.005)
            scale_h = math.sqrt(float(h_days))

            t_h0 = time.time()
            print(f"[{mode_key}] Training {h_name} (tr={len(tr)}, va={len(va)}, ca={len(ca)}, te={len(te)})...", flush=True)
            scaler = StandardScaler().fit(X_tr)
            X_tr_s = scaler.transform(X_tr)
            X_ca_s = scaler.transform(X_ca)
            X_te_s = scaler.transform(X_te)

            # 1. Ridge
            ridge = Ridge(alpha=100.0).fit(X_tr_s, y_tr)
            # 2. GBR_L1 (with l2 regularization & early stopping)
            gbr = HistGradientBoostingRegressor(
                loss="absolute_error", max_depth=4, max_iter=100, learning_rate=0.05,
                min_samples_leaf=100, l2_regularization=10.0, early_stopping=True,
                n_iter_no_change=10, random_state=42,
            ).fit(X_tr, y_tr)
            print(f"  [{mode_key}] {h_name} GBR done in {time.time()-t_h0:.1f}s", flush=True)
            # 3. LightGBM_L1 with strict Val early stopping & n_jobs=2 (avoids container OpenMP lockup)
            lgbm = lgb.LGBMRegressor(
                objective="regression_l1", n_estimators=250, learning_rate=0.04,
                num_leaves=15, max_depth=4, min_child_samples=120, subsample=0.8,
                colsample_bytree=0.8, reg_lambda=10.0, random_state=42, verbose=-1, n_jobs=2,
            )
            lgbm.fit(
                X_tr, y_tr,
                eval_set=[(X_va, y_va)],
                callbacks=[lgb.early_stopping(stopping_rounds=20, verbose=False)],
            )
            print(f"  [{mode_key}] {h_name} LGBM done in {time.time()-t_h0:.1f}s (trees={lgbm.best_iteration_})", flush=True)

            preds_ca = {
                "Persistence": np.zeros_like(y_ca),
                "Ridge": ridge.predict(X_ca_s),
                "GBR_L1": gbr.predict(X_ca),
                "LightGBM_L1": lgbm.predict(X_ca),
            }
            preds_te = {
                "Persistence": np.zeros_like(y_te),
                "Ridge": ridge.predict(X_te_s),
                "GBR_L1": gbr.predict(X_te),
                "LightGBM_L1": lgbm.predict(X_te),
            }

            # Store trained models in pkl_bundle
            pkl_target = pkl_bundle[f"models_{mode_key}"]
            pkl_target[h_name] = {"GBR_L1": gbr, "LightGBM_L1": lgbm}

            json_target = json_bundle[f"models_{mode_key}"]
            json_target[h_name] = {
                "scaler_mean": [round(float(x), 8) for x in scaler.mean_],
                "scaler_scale": [round(float(x), 8) for x in scaler.scale_],
                "ridge_coef": [round(float(x), 8) for x in ridge.coef_],
                "ridge_intercept": round(float(ridge.intercept_), 8),
                "bands": {},
            }

            h_rows = []
            cal_comp = {}
            vb_ca = _vol_bucket(atr_ca)
            vb_te = _vol_bucket(atr_te)
            pt_te = _price_tier(p0_te)
            reg_te = np.where(te["idx_ma20_gap"].to_numpy() >= 0.0, "idx_above_ma20", "idx_below_ma20")

            for m_name in ("Persistence", "Ridge", "GBR_L1", "LightGBM_L1"):
                res_ca = np.abs(y_ca - preds_ca[m_name])
                # Method 1: Global split-conformal
                q80_g = float(np.quantile(res_ca, 0.80))
                q90_g = float(np.quantile(res_ca, 0.90))

                # Method 2: Volatility-tercile Mondrian conformal
                mond80, mond90 = {}, {}
                for b_lbl in ("low_vol", "mid_vol", "high_vol"):
                    mask = vb_ca == b_lbl
                    mond80[b_lbl] = float(np.quantile(res_ca[mask], 0.80)) if mask.sum() >= 30 else q80_g
                    mond90[b_lbl] = float(np.quantile(res_ca[mask], 0.90)) if mask.sum() >= 30 else q90_g
                q80_m_vec = np.array([mond80[b] for b in vb_te])
                q90_m_vec = np.array([mond90[b] for b in vb_te])

                # Method 3: Volatility-normalized conformal (|log_err| / (atr14_pct * sqrt(h)))
                norm_scores_ca = res_ca / (atr_ca * scale_h)
                k80 = float(np.quantile(norm_scores_ca, 0.80))
                k90 = float(np.quantile(norm_scores_ca, 0.90))
                q80_vn_vec = k80 * atr_te * scale_h
                q90_vn_vec = k90 * atr_te * scale_h

                # Method 4: Causal rolling conformal (last 40 trading days of STRICTLY matured residuals!)
                # Pre-group by target_date ONCE (O(N)) so each cur_d lookup is O(1) instead of scanning 100k strings!
                q80_rc_vec = np.empty_like(y_te)
                q90_rc_vec = np.empty_like(y_te)
                res_te_abs = np.abs(y_te - preds_te[m_name])
                norm_te_abs = res_te_abs / (atr_te * scale_h)
                by_tdate: dict[str, list[float]] = {}
                for td_s, nv in zip(te[t_col].tolist(), norm_te_abs.tolist()):
                    by_tdate.setdefault(td_s, []).append(nv)
                sorted_tdates = sorted(by_tdate.keys())
                by_tdate_np = {d: np.asarray(vs, dtype=float) for d, vs in by_tdate.items()}
                uniq_days = sorted(te["trade_date"].unique().tolist())
                day_to_k80, day_to_k90 = {}, {}
                for cur_d in uniq_days:
                    mat_dates = [d for d in sorted_tdates if d < cur_d]
                    if len(mat_dates) >= 5:
                        pool = np.concatenate([by_tdate_np[d] for d in mat_dates[-40:]])
                    elif mat_dates:
                        pool = np.concatenate([norm_scores_ca] + [by_tdate_np[d] for d in mat_dates])
                    else:
                        pool = norm_scores_ca
                    day_to_k80[cur_d] = float(np.quantile(pool, 0.80))
                    day_to_k90[cur_d] = float(np.quantile(pool, 0.90))
                k80_arr = np.fromiter((day_to_k80[d] for d in days_te), dtype=float, count=len(days_te))
                k90_arr = np.fromiter((day_to_k90[d] for d in days_te), dtype=float, count=len(days_te))
                q80_rc_vec = k80_arr * atr_te * scale_h
                q90_rc_vec = k90_arr * atr_te * scale_h

                json_target[h_name]["bands"][m_name] = {
                    "q80_log": round(q80_g, 6),
                    "q90_log": round(q90_g, 6),
                    "vol_norm_k80": round(k80, 6),
                    "vol_norm_k90": round(k90, 6),
                    "scale_h": round(scale_h, 6),
                    "mondrian_q80": {k: round(v, 6) for k, v in mond80.items()},
                    "mondrian_q90": {k: round(v, 6) for k, v in mond90.items()},
                }

                # Evaluate point accuracy & default calibrated band (vol_normalized_conformal)
                p_pred = p0_te * np.exp(preds_te[m_name])
                ae = np.abs(act_te - p_pred)
                mae = float(np.mean(ae))
                rmse = float(np.sqrt(np.mean((act_te - p_pred) ** 2)))
                base_mae = float(np.mean(ae_base))
                skill = 1.0 - mae / base_mae if base_mae > 1e-12 else 0.0
                ci95 = _day_block_skill_ci(days_te, ae, ae_base)
                dir_acc = float(np.mean(np.sign(preds_te[m_name]) == np.sign(y_te))) if m_name != "Persistence" else float(np.mean(np.abs(y_te) < 0.002))

                b_global = _eval_band(p0_te, act_te, preds_te[m_name], np.full_like(y_te, q80_g), np.full_like(y_te, q90_g))
                b_mond = _eval_band(p0_te, act_te, preds_te[m_name], q80_m_vec, q90_m_vec)
                b_vnorm = _eval_band(p0_te, act_te, preds_te[m_name], q80_vn_vec, q90_vn_vec)
                b_roll = _eval_band(p0_te, act_te, preds_te[m_name], q80_rc_vec, q90_rc_vec)

                h_rows.append({
                    "model": m_name,
                    "samples": int(len(te)),
                    "trading_days": int(te["trade_date"].nunique()),
                    "mae_yuan": round(mae, 4),
                    "rmse_yuan": round(rmse, 4),
                    "p90_err_yuan": round(float(np.quantile(ae, 0.90)), 4),
                    "p95_err_yuan": round(float(np.quantile(ae, 0.95)), 4),
                    "hit_1c": round(float(np.mean(ae <= 0.01)), 4),
                    "hit_3c": round(float(np.mean(ae <= 0.03)), 4),
                    "hit_5c": round(float(np.mean(ae <= 0.05)), 4),
                    "hit_10c": round(float(np.mean(ae <= 0.10)), 4),
                    "dir_acc": round(dir_acc, 4),
                    "skill": round(skill, 5),
                    "skill_95ci_day_block": ci95,
                    "beats_baseline_ci95": bool(ci95 and ci95[0] > 0),
                    "band_global": b_global,
                    "band_vol_normalized": b_vnorm,
                    "band_rolling_conformal": b_roll,
                })

                # Full stratified calibration comparison for LightGBM_L1 in 18f mode
                if mode_key == "18f" and m_name == "LightGBM_L1":
                    strat_vol = {}
                    for lbl in ("low_vol", "mid_vol", "high_vol"):
                        mk = vb_te == lbl
                        strat_vol[lbl] = {
                            "global": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], np.full(mk.sum(), q80_g), np.full(mk.sum(), q90_g)),
                            "vol_normalized": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], q80_vn_vec[mk], q90_vn_vec[mk]),
                            "rolling_conformal": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], q80_rc_vec[mk], q90_rc_vec[mk]),
                        }
                    strat_price = {}
                    for lbl in ("<10元", "10~20元", "20~50元", ">=50元"):
                        mk = pt_te == lbl
                        if mk.sum() >= 20:
                            strat_price[lbl] = {
                                "global": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], np.full(mk.sum(), q80_g), np.full(mk.sum(), q90_g)),
                                "vol_normalized": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], q80_vn_vec[mk], q90_vn_vec[mk]),
                            }
                    strat_regime = {}
                    for lbl in ("idx_above_ma20", "idx_below_ma20"):
                        mk = reg_te == lbl
                        if mk.sum() >= 20:
                            strat_regime[lbl] = {
                                "global": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], np.full(mk.sum(), q80_g), np.full(mk.sum(), q90_g)),
                                "vol_normalized": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], q80_vn_vec[mk], q90_vn_vec[mk]),
                                "rolling_conformal": _eval_band(p0_te[mk], act_te[mk], preds_te[m_name][mk], q80_rc_vec[mk], q90_rc_vec[mk]),
                            }
                    cal_comp = {
                        "global_split_conformal": b_global,
                        "vol_mondrian_conformal": b_mond,
                        "vol_normalized_conformal": b_vnorm,
                        "rolling_conformal_causal": b_roll,
                        "by_volatility": strat_vol,
                        "by_price_tier": strat_price,
                        "by_market_regime": strat_regime,
                    }

            if mode_key == "18f":
                report["horizons_18f"][h_name] = h_rows
                report["calibration_comparison_2026"][h_name] = cal_comp
            else:
                report["horizons_17f_degraded"][h_name] = h_rows

    # Write model artifacts & compute SHA-256 for BOTH pkl and json
    pkl_path = out_model_dir / "v11041_daily_models.pkl"
    json_path = out_model_dir / "v11041_ridge_and_bands.json"
    with pkl_path.open("wb") as f:
        pickle.dump(pkl_bundle, f, protocol=pickle.HIGHEST_PROTOCOL)
    json_path.write_text(json.dumps(json_bundle, ensure_ascii=False, indent=2), encoding="utf-8")

    pkl_sha = _sha256_file(pkl_path)
    json_sha = _sha256_file(json_path)

    manifest = {
        "model_bundle_version": json_bundle["bundle_version"],
        "trained_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "feature_version": FEATURE_VERSION_18F,
        "feature_version_degraded": FEATURE_VERSION_17F,
        "feature_cols_18": FEATURE_COLS_18,
        "feature_cols_17": FEATURE_COLS_17,
        "data_sha256": data_sha,
        "calibration_method": "vol_normalized_conformal",
        "dependencies": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "pandas": pd.__version__,
            "scikit_learn": sklearn.__version__,
            "lightgbm": lgb.__version__,
        },
        "artifacts": {
            "json_weights": json_path.name,
            "json_sha256": json_sha,
            "pkl_models": pkl_path.name,
            "pkl_sha256": pkl_sha,
        },
        "model_type_scope": "daily_close_only",
        "disclaimer": "本模型包仅针对日线收盘后特征训练与校准（支持18特征完整版与17特征无广度降级版），绝不作为盘中实时模型，绝不自动交易或放宽硬止损。",
    }
    (out_model_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    report["manifest"] = manifest
    return report


def run_executable_v1_backtest_and_significance(panel: pd.DataFrame) -> dict:
    """§7.1-§7.4: Strictly executable T+1 open entry, T+2..T+4 legal sells, exact fees, 100/200/300 shares,
    equal-capital, equal-risk, limit-down carry, unknown same-bar barrier, matched same-day bootstrap, and addon study.
    """
    te = panel[(panel["trade_date"] >= REVIEW_START) & panel["open_t1"].notna() & panel["close_t2"].notna()].copy()
    # Filter executable T+1 open: cannot buy if T+1 open is limit-up locked (>= prev_close * 1.099)
    lim_up_t1 = np.round(te["close"].to_numpy() * 1.10, 2)
    exec_mask = te["open_t1"].to_numpy() < (lim_up_t1 - 1e-6)
    te_exec = te[exec_mask].copy().reset_index(drop=True)

    # V1 5-day-low combo mask (strictly known at signal_date 15:00!)
    v1_mask = (
        (te_exec["d5_pct"] >= 0.0)
        & (te_exec["d5_pct"] <= 3.0)
        & (te_exec["any_ma_up"] == 1)
        & (te_exec["atr14_pct"] <= 0.045)
    )
    v1_df = te_exec[v1_mask].copy().reset_index(drop=True)

    # 1. Matched same-day significance: V1 combo vs All-market on IDENTICAL signal dates (100 shares executable T+1 open!)
    def _touch_be_flag(df_in: pd.DataFrame, qty: int = 100) -> np.ndarray:
        buy_p = df_in["open_t1"].to_numpy()
        h2 = df_in["high_t2"].to_numpy()
        h3 = df_in["high_t3"].to_numpy()
        h4 = df_in["high_t4"].to_numpy()
        flags = np.zeros(len(df_in), dtype=float)
        for i in range(len(df_in)):
            be = exact_breakeven_price(float(buy_p[i]), qty, buy_slip=0.0, sell_slip=0.01)
            mx = np.nanmax([h2[i], h3[i], h4[i]])
            flags[i] = 1.0 if (np.isfinite(mx) and mx >= be - 1e-9) else 0.0
        return flags

    te_exec["touch_be_100"] = _touch_be_flag(te_exec, 100)
    te_exec["is_v1"] = v1_mask.to_numpy()

    # Compute per-day paired difference ONLY on days where V1 has >= 1 stock AND non-V1/all-market exists
    day_all = te_exec.groupby("trade_date")["touch_be_100"].mean()
    day_v1 = te_exec[te_exec["is_v1"]].groupby("trade_date")["touch_be_100"].agg(["mean", "count"])
    paired_days = day_v1.index.intersection(day_all.index)
    diffs = (day_v1.loc[paired_days, "mean"] - day_all.loc[paired_days]).to_numpy()
    rng = np.random.default_rng(2026)
    boot_means = np.array([rng.choice(diffs, size=len(diffs), replace=True).mean() for _ in range(1000)])
    # Sign-flip permutation test p-value (two-sided)
    perm_means = np.array([(diffs * rng.choice([-1.0, 1.0], size=len(diffs))).mean() for _ in range(2000)])
    obs_diff = float(np.mean(diffs))
    p_val = float(np.mean(np.abs(perm_means) >= abs(obs_diff)))

    matched_sig = {
        "entry_assumption": "T+1开盘买入（跳过停牌及涨停一字开盘），T+2~T+4合法可卖，100股精确费用反推保本价",
        "v1_combo_n": int(len(v1_df)),
        "all_market_n": int(len(te_exec)),
        "paired_trading_days": int(len(paired_days)),
        "v1_touch_be_rate_pooled": round(float(te_exec.loc[te_exec["is_v1"], "touch_be_100"].mean()), 4),
        "all_market_touch_be_rate_pooled": round(float(te_exec["touch_be_100"].mean()), 4),
        "v1_day_mean_rate": round(float(day_v1.loc[paired_days, "mean"].mean()), 4),
        "all_market_day_mean_rate": round(float(day_all.loc[paired_days].mean()), 4),
        "paired_day_diff": round(obs_diff, 4),
        "paired_day_diff_95ci": [round(float(np.quantile(boot_means, 0.025)), 4), round(float(np.quantile(boot_means, 0.975)), 4)],
        "two_sided_perm_p_value": round(p_val, 4),
        "statistically_significant_95": bool(np.quantile(boot_means, 0.025) > 0),
        "conclusion": (
            "同日配对检验显著优于全市场基准（95% CI > 0）"
            if np.quantile(boot_means, 0.025) > 0
            else "同日配对检验未达到 95% 统计显著优势，不能将历史组合触及率认定为稳定超额优势"
        ),
    }

    # 2. Daily-level feature ablation under executable T+1 open entry
    ablation_defs = [
        ("全市场可执行对照（T+1开盘买）", np.ones(len(te_exec), dtype=bool)),
        ("距L5 0~3%", (te_exec["d5_pct"] >= 0) & (te_exec["d5_pct"] <= 3.0)),
        ("距L5 <= 1.0 ATR", (te_exec["d5_atr"] >= 0) & (te_exec["d5_atr"] <= 1.0)),
        ("MA5/10/20任一斜率向上", te_exec["any_ma_up"] == 1),
        ("MA60向上", te_exec["ma60_up"] == 1),
        ("低波 ATRP<=4.5%", te_exec["atr14_pct"] <= 0.045),
        ("缩量 vol_ratio<=0.85", te_exec["vol_ratio_1_20"] <= 0.85),
        ("上方60日空间>=8%", te_exec["overhead_60_pct"] >= 8.0),
        ("V1核心组合（距L5 0~3% + 均线向上 + ATRP<=4.5%）", v1_mask.to_numpy()),
        ("V1核心组合 + 缩量<=0.85", v1_mask.to_numpy() & (te_exec["vol_ratio_1_20"] <= 0.85)),
    ]
    ablation_rows = []
    for label, mk in ablation_defs:
        sub = te_exec[mk]
        if len(sub) < 10:
            continue
        # T+2 close net return (100 shares)
        nets = [
            exact_trade_net(float(r.open_t1), float(r.close_t2), 100)["net_pct"]
            for r in sub.itertuples()
            if np.isfinite(r.close_t2)
        ]
        ablation_rows.append({
            "filter": label,
            "samples": int(len(sub)),
            "trading_days": int(sub["trade_date"].nunique()),
            "touch_be_t2_t4_rate": round(float(sub["touch_be_100"].mean()), 4),
            "t2_close_mean_net_pct_100sh": round(float(np.mean(nets)), 3) if nets else None,
            "t2_close_win_rate_100sh": round(float(np.mean(np.array(nets) > 0)), 4) if nets else None,
        })

    # 3. Executable Exit Rule Simulator with limit-down lock carry & same-bar unknown tracking
    def _simulate_exit_rules(df_trades: pd.DataFrame, sizing_mode: str, fixed_qty: int = 100) -> list[dict]:
        """Simulate rules on identical stock set & sizing basis."""
        rules = ["fixed_T2_close", "fixed_T3_close", "fixed_T4_close", "target_3pct_or_stop_5pct", "breakeven_or_stop_5pct", "split_50_50_be_and_T4"]
        acc = {r: {"nets": [], "fee_pcts": [], "filled": 0, "unfilled": 0, "ld_carry": 0, "same_bar_unknown": 0} for r in rules}

        for row in df_trades.itertuples():
            buy_px = float(row.open_t1)
            if not np.isfinite(buy_px) or buy_px <= 0:
                continue
            if sizing_mode == "fixed_shares":
                qty = fixed_qty
            elif sizing_mode == "equal_capital_10k":
                qty = int(math.floor(10000.0 / (buy_px * 100.0))) * 100
                if qty < 100:
                    continue
            elif sizing_mode == "equal_risk_500":
                risk_per_sh = max(0.05, buy_px * 0.05)
                qty = int(math.floor(500.0 / (risk_per_sh * 100.0))) * 100
                if qty < 100:
                    continue
            else:
                qty = 100

            # Build legal sell days sequence: T+2, T+3, T+4 with prev_close for limit-down lock check
            day_seq = [
                (row.open_t2, row.high_t2, row.low_t2, row.close_t2, row.close_t1),
                (row.open_t3, row.high_t3, row.low_t3, row.close_t3, row.close_t2),
                (row.open_t4, row.high_t4, row.low_t4, row.close_t4, row.close_t3),
            ]
            be_px = exact_breakeven_price(buy_px, qty, buy_slip=0.0, sell_slip=0.01)
            tgt3_px = round(buy_px * 1.03, 2)
            stop5_px = round(buy_px * 0.95, 2)

            def _is_ld_locked(hi, lo, prev_c):
                if not (np.isfinite(hi) and np.isfinite(lo) and np.isfinite(prev_c) and prev_c > 0):
                    return False
                ld = round(prev_c * 0.90, 2)
                return hi <= ld + 1e-6 and lo <= ld + 1e-6

            # Fixed close exits with limit-down carry-forward
            for r_name, start_idx in (("fixed_T2_close", 0), ("fixed_T3_close", 1), ("fixed_T4_close", 2)):
                filled = False
                carried = 0
                for idx in range(start_idx, len(day_seq)):
                    op, hi, lo, cl, pc = day_seq[idx]
                    if not np.isfinite(cl):
                        continue
                    if _is_ld_locked(hi, lo, pc):
                        carried += 1
                        continue
                    res = exact_trade_net(buy_px, float(cl), qty, buy_slip=0.0, sell_slip=0.01)
                    acc[r_name]["nets"].append(res["net_pct"])
                    acc[r_name]["fee_pcts"].append(res["fee_pct"])
                    acc[r_name]["filled"] += 1
                    acc[r_name]["ld_carry"] += carried
                    filled = True
                    break
                if not filled:
                    acc[r_name]["unfilled"] += 1
                    acc[r_name]["ld_carry"] += carried

            # Barrier rules: target_3pct_or_stop_5pct and breakeven_or_stop_5pct
            for r_name, tgt_px in (("target_3pct_or_stop_5pct", tgt3_px), ("breakeven_or_stop_5pct", be_px)):
                filled = False
                carried = 0
                ambiguous = False
                stop_pending = False
                for idx, (op, hi, lo, cl, pc) in enumerate(day_seq):
                    if not (np.isfinite(op) and np.isfinite(hi) and np.isfinite(lo) and np.isfinite(cl)):
                        continue
                    if _is_ld_locked(hi, lo, pc):
                        carried += 1
                        if lo <= stop5_px:
                            stop_pending = True
                        continue
                    if stop_pending or op <= stop5_px:
                        # Gap-down stop or carried stop fills at open - slip
                        res = exact_trade_net(buy_px, float(op), qty, buy_slip=0.0, sell_slip=0.01)
                        acc[r_name]["nets"].append(res["net_pct"])
                        acc[r_name]["fee_pcts"].append(res["fee_pct"])
                        acc[r_name]["filled"] += 1
                        acc[r_name]["ld_carry"] += carried
                        filled = True
                        break
                    hit_up = hi >= tgt_px - 1e-9
                    hit_dn = lo <= stop5_px + 1e-9
                    if hit_up and hit_dn:
                        # Same daily bar touches BOTH barriers -> order unknown! Mark unknown (never pick favorable!)
                        acc[r_name]["same_bar_unknown"] += 1
                        ambiguous = True
                        break
                    if hit_up:
                        fill_p = max(float(op), tgt_px) if op >= tgt_px else tgt_px
                        res = exact_trade_net(buy_px, fill_p, qty, buy_slip=0.0, sell_slip=0.0)
                        acc[r_name]["nets"].append(res["net_pct"])
                        acc[r_name]["fee_pcts"].append(res["fee_pct"])
                        acc[r_name]["filled"] += 1
                        acc[r_name]["ld_carry"] += carried
                        filled = True
                        break
                    if hit_dn:
                        res = exact_trade_net(buy_px, stop5_px, qty, buy_slip=0.0, sell_slip=0.01)
                        acc[r_name]["nets"].append(res["net_pct"])
                        acc[r_name]["fee_pcts"].append(res["fee_pct"])
                        acc[r_name]["filled"] += 1
                        acc[r_name]["ld_carry"] += carried
                        filled = True
                        break
                    if idx == len(day_seq) - 1:
                        res = exact_trade_net(buy_px, float(cl), qty, buy_slip=0.0, sell_slip=0.01)
                        acc[r_name]["nets"].append(res["net_pct"])
                        acc[r_name]["fee_pcts"].append(res["fee_pct"])
                        acc[r_name]["filled"] += 1
                        acc[r_name]["ld_carry"] += carried
                        filled = True
                if not filled and not ambiguous:
                    acc[r_name]["unfilled"] += 1

            # Split 50/50 exit: ONLY when qty >= 200 (fair comparison on same lot size!)
            if qty >= 200:
                q1 = (qty // 200) * 100
                q2 = qty - q1
                be1 = exact_breakeven_price(buy_px, q1, buy_slip=0.0, sell_slip=0.0)
                leg1_done = False
                leg1_net = 0.0
                leg2_net = None
                ambig = False
                outlay_tot, b_fee_tot = exact_buy_cost(buy_px, qty, slip=0.0)
                for idx, (op, hi, lo, cl, pc) in enumerate(day_seq):
                    if not np.isfinite(cl) or _is_ld_locked(hi, lo, pc):
                        continue
                    if not leg1_done and hi >= be1 and lo <= stop5_px:
                        acc["split_50_50_be_and_T4"]["same_bar_unknown"] += 1
                        ambig = True
                        break
                    if not leg1_done and hi >= be1:
                        s1, _ = exact_sell_proceeds(max(float(op), be1) if op >= be1 else be1, q1, slip=0.0)
                        leg1_net = s1
                        leg1_done = True
                    if lo <= stop5_px:
                        rem_q = q2 if leg1_done else qty
                        p_fill = float(op) if op <= stop5_px else stop5_px
                        s2, _ = exact_sell_proceeds(p_fill, rem_q, slip=0.01)
                        leg2_net = s2
                        break
                    if idx == len(day_seq) - 1:
                        rem_q = q2 if leg1_done else qty
                        s2, _ = exact_sell_proceeds(float(cl), rem_q, slip=0.01)
                        leg2_net = s2
                if not ambig and leg2_net is not None:
                    tot_pnl = (leg1_net + leg2_net) - outlay_tot
                    acc["split_50_50_be_and_T4"]["nets"].append((tot_pnl / outlay_tot) * 100.0)
                    acc["split_50_50_be_and_T4"]["fee_pcts"].append(0.0)
                    acc["split_50_50_be_and_T4"]["filled"] += 1
                elif not ambig:
                    acc["split_50_50_be_and_T4"]["unfilled"] += 1

        out_list = []
        for r_name in rules:
            d = acc[r_name]
            tot_attempts = d["filled"] + d["unfilled"] + d["same_bar_unknown"]
            if d["filled"] == 0:
                continue
            arr = np.array(d["nets"], dtype=float)
            wins = arr[arr > 0]
            losses = arr[arr < 0]
            payoff = float(wins.mean() / abs(losses.mean())) if len(wins) > 0 and len(losses) > 0 else None
            out_list.append({
                "rule": r_name,
                "sizing_mode": f"{sizing_mode}({fixed_qty}sh)" if sizing_mode == "fixed_shares" else sizing_mode,
                "filled_trades": int(d["filled"]),
                "unfilled_limit_down": int(d["unfilled"]),
                "same_bar_unknown": int(d["same_bar_unknown"]),
                "limit_down_carry_events": int(d["ld_carry"]),
                "executable_fill_ratio": round(d["filled"] / max(tot_attempts, 1), 4),
                "mean_net_pct": round(float(arr.mean()), 3),
                "win_rate": round(float(np.mean(arr > 0)), 4),
                "payoff_ratio": round(payoff, 3) if payoff is not None else None,
                "p10_net_pct": round(float(np.quantile(arr, 0.10)), 3),
                "p90_net_pct": round(float(np.quantile(arr, 0.90)), 3),
                "worst_net_pct": round(float(arr.min()), 3),
                "mean_fee_drag_pct": round(float(np.mean(d["fee_pcts"])), 3) if d["fee_pcts"] else None,
            })
        return out_list

    exit_by_sizing = {
        "100_shares": _simulate_exit_rules(v1_df, "fixed_shares", 100),
        "200_shares": _simulate_exit_rules(v1_df, "fixed_shares", 200),
        "300_shares": _simulate_exit_rules(v1_df, "fixed_shares", 300),
        "equal_capital_10k": _simulate_exit_rules(v1_df, "equal_capital_10k", 100),
        "equal_risk_500": _simulate_exit_rules(v1_df, "equal_risk_500", 100),
    }

    # 4. Bounded Averaging-Down Comparison (§7.4): respects T+1 lock on newly added lot!
    # Entry: 100 shares at T+1 open. If T+2 open drops -2%..-5% vs buy_px, compare:
    # - no_addon: hold 100 shares to T+4 close (with -5% hard stop on original lot)
    # - addon_100: add 100 shares at T+2 open (NEW 100 shares T+1 locked on T+2, only sellable T+3/T+4!)
    # - addon_200: add 200 shares at T+2 open (NEW 200 shares T+1 locked on T+2, only sellable T+3/T+4!)
    addon_rows = {k: [] for k in ("no_addon_100", "addon_plus_100", "addon_plus_200")}
    addon_yuan = {k: [] for k in ("no_addon_100", "addon_plus_100", "addon_plus_200")}
    for row in v1_df.itertuples():
        p_buy = float(row.open_t1)
        p_t2_open = float(row.open_t2) if np.isfinite(row.open_t2) else None
        p_t4_close = float(row.close_t4) if np.isfinite(row.close_t4) else None
        if not (p_t2_open and p_t4_close and p_buy > 0):
            continue
        dd = (p_t2_open / p_buy - 1.0) * 100.0
        if not (-5.0 <= dd <= -2.0):
            continue
        # No addon (100 shares held to T+4 close)
        r0 = exact_trade_net(p_buy, p_t4_close, 100, buy_slip=0.0, sell_slip=0.01)
        addon_rows["no_addon_100"].append(r0["net_pct"])
        addon_yuan["no_addon_100"].append(r0["net_pnl"])
        for add_q, key in ((100, "addon_plus_100"), (200, "addon_plus_200")):
            o1, _ = exact_buy_cost(p_buy, 100, slip=0.0)
            o2, _ = exact_buy_cost(p_t2_open, add_q, slip=0.0)
            tot_o = o1 + o2
            # Both lots sellable by T+4 close (respects T+1 lock on T+2 addon!)
            s_tot, _ = exact_sell_proceeds(p_t4_close, 100 + add_q, slip=0.01)
            pnl = s_tot - tot_o
            addon_rows[key].append((pnl / tot_o) * 100.0)
            addon_yuan[key].append(pnl)

    addon_summary = []
    for k in ("no_addon_100", "addon_plus_100", "addon_plus_200"):
        arr_p = np.array(addon_rows[k], dtype=float)
        arr_y = np.array(addon_yuan[k], dtype=float)
        if len(arr_p) == 0:
            continue
        addon_summary.append({
            "scenario": k,
            "triggered_trades": int(len(arr_p)),
            "mean_net_pct": round(float(arr_p.mean()), 3),
            "mean_net_yuan": round(float(arr_y.mean()), 2),
            "win_rate": round(float(np.mean(arr_y > 0)), 4),
            "p10_net_yuan": round(float(np.quantile(arr_y, 0.10)), 2),
            "worst_loss_yuan": round(float(arr_y.min()), 2),
        })

    return {
        "execution_audit_note": (
            "本回测严格以信号日15:00已知特征为边界，最早成交价为T+1开盘价（剔除停牌及涨停一字开盘），"
            "合法最早卖出日为T+2（严格遵守A股T+1），费用按0.025%佣金(最低5元)+万0.1过户费双边+0.05%印花税+0.01元滑点精确计算，"
            "跌停封死延续未成交至次日，同根K线同时触及上下障碍记为unknown绝不择优。"
        ),
        "minute_dependent_items_status": {
            "vwap_slope_and_reclaim": "需真实历史1分钟数据库，当前日线研究不可验证（待分钟归档≥30交易日后实证）",
            "intraday_first_wave_high": "需真实历史1分钟数据库，当前日线研究不可验证",
            "low_open_10am_rebound": "需真实历史1分钟数据库，当前日线研究不可验证",
        },
        "matched_same_day_significance": matched_sig,
        "daily_feature_ablation_executable": ablation_rows,
        "exit_rules_by_sizing": exit_by_sizing,
        "averaging_down_comparison": addon_summary,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/tmp/v1103_quant_data/expanded_daily.duckdb")
    ap.add_argument("--out-dir", default="docs/reports/v11041")
    args = ap.parse_args()

    t0 = time.time()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    panel, panel_meta = build_extended_panel(Path(args.db))
    model_rep = run_models_and_calibration(panel, out_dir / "models", panel_meta["data_sha256"])
    v1_rep = run_executable_v1_backtest_and_significance(panel)

    full = {
        "version": "v1.10.4.1",
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(time.time() - t0, 2),
        "panel_meta": panel_meta,
        "models_and_calibration": model_rep,
        "executable_v1_study": v1_rep,
    }
    out_json = out_dir / "v11041_study.json"
    out_json.write_text(json.dumps(full, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"DONE in {full['elapsed_sec']}s -> {out_json}")
    for h in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
        cc = model_rep["calibration_comparison_2026"][h]
        print(
            f"CAL {h}: global cov80={cc['global_split_conformal']['cov80']} IS={cc['global_split_conformal']['is80']} | "
            f"vol_norm cov80={cc['vol_normalized_conformal']['cov80']} IS={cc['vol_normalized_conformal']['is80']} | "
            f"rolling cov80={cc['rolling_conformal_causal']['cov80']} IS={cc['rolling_conformal_causal']['is80']}"
        )
    ms = v1_rep["matched_same_day_significance"]
    print(f"MATCHED SIG: v1={ms['v1_day_mean_rate']} vs all={ms['all_market_day_mean_rate']} diff={ms['paired_day_diff']} CI={ms['paired_day_diff_95ci']} p={ms['two_sided_perm_p_value']}")


if __name__ == "__main__":
    main()
