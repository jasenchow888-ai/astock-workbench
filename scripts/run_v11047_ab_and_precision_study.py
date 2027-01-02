"""v1.10.4.7 Empirical Study Runner (P1-08 & Part II §1-§5).

Strictly read-only against existing frozen v1.10.4.1 models (ZERO retraining, ZERO threshold tuning on test results!).
Uses the existing 471-stock DuckDB historical archive (/tmp/v1103_quant_data/expanded_daily.duckdb) to generate:
  docs/reports/v11047/v11047_ab_and_precision_study.json

Covers:
  1. P1-08: Pre-registered A/B dual-type 5-day-low empirical comparison (2026 historical review, NOT first unsealed test!)
     with exact China A-share fees (100/200/300 sh, equal-capital, equal-risk), T+1 next-open execution + slippage,
     limit-up/down unfillable checks, same-bar dual-barrier 'unknown' order, and day-blocked Bootstrap 95% CI.
     Minute-level stabilization groups are explicitly marked as daily-proxy / pending_real_minute_data (30d/50d).
  2. Part II §1: 471-stock 4-model x 4-target precision breakdown (MAE, RMSE, MedAE, P90/P95, 0.01..0.50 yuan hits,
     0.25%..3% relative hits, direction acc, 80%/90% cov & width, IS80, Skill + day-blocked 95% CI).
  3. Part II §2: 7 pre-registered signal-time price tiers (<5, 5~10, 10~15, 15~20, 20~30, 30~45, >=45) + 5~45 focus tier.
  4. Part II §3: Market environments (red/yellow/green, bull/range/bear, low/mid/high vol, strong/neutral/weak RS,
     plus explicitly separated post-hoc T+1 open-gap attribution).
  5. Part II §4: 3-class Up/Flat/Down validation (+/-0.3% flat band): Precision, Recall, F1, Confusion Matrix,
     Balanced Accuracy vs naive_persistence, historical_majority_class, and simple_trend_continuation.
  6. Part II §5: Forecast precision specifically on V1 / Type A / Type B / near-L5-no-stab vs same-day control stocks.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import pickle
import random
import sys
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

DUCKDB_PATH = Path("/tmp/v1103_quant_data/expanded_daily.duckdb")
MODEL_DIR = REPO / "docs" / "reports" / "v11041" / "models"
OUT_PATH = REPO / "docs" / "reports" / "v11047" / "v11047_ab_and_precision_study.json"

FLAT_BAND_PCT = 0.30  # Unified 3-class threshold: > +0.30% up, < -0.30% down, [-0.30%, +0.30%] flat
BOOTSTRAP_REPS = 300
REVIEW_START = "2026-01-01"
REVIEW_END = "2026-12-31"

PRICE_TIERS = [
    ("<5元", 0.0, 5.0),
    ("5~10元", 5.0, 10.0),
    ("10~15元", 10.0, 15.0),
    ("15~20元", 15.0, 20.0),
    ("20~30元", 20.0, 30.0),
    ("30~45元", 30.0, 45.0),
    (">=45元", 45.0, 1e9),
]


def _round(v: Any, nd: int = 4) -> float | None:
    if v is None:
        return None
    try:
        x = float(v)
        return round(x, nd) if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _exact_roundtrip_fee(buy_px: float, sell_px: float, shares: int) -> float:
    """Exact China A-share fees: 0.025% commission (min 5 yuan each side), 0.05% sell stamp tax, 0.001% transfer both sides."""
    buy_amt = buy_px * shares
    sell_amt = sell_px * shares
    comm_b = max(5.0, buy_amt * 0.00025)
    comm_s = max(5.0, sell_amt * 0.00025)
    stamp_s = sell_amt * 0.0005
    xfer = (buy_amt + sell_amt) * 0.00001
    return comm_b + comm_s + stamp_s + xfer


def _exact_breakeven_price(buy_px: float, shares: int, slip: float = 0.01) -> float:
    """Exact breakeven sell price covering buy/sell min-5 yuan commission + stamp duty + transfer + 2-way slippage."""
    eff_buy = buy_px + slip
    buy_amt = eff_buy * shares
    buy_fee = max(5.0, buy_amt * 0.00025) + buy_amt * 0.00001
    lo, hi = eff_buy, eff_buy * 1.15
    for _ in range(30):
        mid = 0.5 * (lo + hi)
        eff_sell = max(0.01, mid - slip)
        net = eff_sell * shares - (max(5.0, eff_sell * shares * 0.00025) + eff_sell * shares * 0.00051) - (buy_amt + buy_fee)
        if net >= 0:
            hi = mid
        else:
            lo = mid
    return round(hi, 4)


def _day_block_bootstrap_ci(day_vals: dict[str, list[float]], reps: int = BOOTSTRAP_REPS, seed: int = 20270102) -> list[float] | None:
    days = sorted(day_vals.keys())
    if len(days) < 5:
        return None
    rng = random.Random(seed)
    day_means = [float(np.mean(day_vals[d])) for d in days]
    n_d = len(day_means)
    samples = []
    for _ in range(reps):
        pick = [day_means[rng.randrange(n_d)] for _ in range(n_d)]
        samples.append(sum(pick) / n_d)
    samples.sort()
    lo = samples[int(0.025 * reps)]
    hi = samples[min(reps - 1, int(0.975 * reps))]
    return [round(lo, 4), round(hi, 4)]


def _day_block_skill_ci(day_pairs: dict[str, list[tuple[float, float]]], reps: int = BOOTSTRAP_REPS, seed: int = 20270102) -> list[float] | None:
    days = sorted(day_pairs.keys())
    if len(days) < 5:
        return None
    rng = random.Random(seed)
    # Pre-aggregate per-day (sum_model_err, sum_base_err)
    day_sums = [(sum(a for a, _ in day_pairs[d]), sum(b for _, b in day_pairs[d])) for d in days]
    n_d = len(day_sums)
    skills = []
    for _ in range(reps):
        sm = sb = 0.0
        for _i in range(n_d):
            m_s, b_s = day_sums[rng.randrange(n_d)]
            sm += m_s
            sb += b_s
        if sb > 1e-12:
            skills.append((1.0 - sm / sb) * 100.0)
    if len(skills) < 10:
        return None
    skills.sort()
    return [round(skills[int(0.025 * len(skills))], 3), round(skills[min(len(skills) - 1, int(0.975 * len(skills)))], 3)]


def _three_class_label(ret_pct: np.ndarray) -> np.ndarray:
    # 0 = down (< -0.3%), 1 = flat ([-0.3%, +0.3%]), 2 = up (> +0.3%)
    out = np.ones(len(ret_pct), dtype=np.int32)
    out[ret_pct < -FLAT_BAND_PCT] = 0
    out[ret_pct > FLAT_BAND_PCT] = 2
    return out


def _compute_3class_metrics(y_true_ret: np.ndarray, y_pred_ret: np.ndarray) -> dict[str, Any]:
    n = len(y_true_ret)
    if n == 0:
        return {"n": 0}
    yt = _three_class_label(y_true_ret)
    yp = _three_class_label(y_pred_ret)
    names = ["down", "flat", "up"]
    cm = np.zeros((3, 3), dtype=np.int64)
    for a, b in zip(yt, yp):
        cm[a, b] += 1
    per_cls = {}
    recalls = []
    for idx, nm in enumerate(names):
        tp = int(cm[idx, idx])
        fp = int(cm[:, idx].sum() - tp)
        fn = int(cm[idx, :].sum() - tp)
        sup = int(cm[idx, :].sum())
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        if sup > 0:
            recalls.append(rec)
        per_cls[nm] = {
            "support": sup,
            "predicted_n": tp + fp,
            "precision_pct": round(prec * 100.0, 2),
            "recall_pct": round(rec * 100.0, 2),
            "f1_pct": round(f1 * 100.0, 2),
        }
    overall_acc = float((yt == yp).mean()) * 100.0
    bal_acc = float(np.mean(recalls)) * 100.0 if recalls else 0.0
    return {
        "n": int(n),
        "flat_band_pct": FLAT_BAND_PCT,
        "overall_accuracy_pct": round(overall_acc, 2),
        "balanced_accuracy_pct": round(bal_acc, 2),
        "per_class": per_cls,
        "confusion_matrix": {
            "labels": names,
            "rows_actual_cols_pred": cm.tolist(),
        },
        "caveat": "三分类(+/-0.3%平盘带)基准不等于50%，且方向命中率不等同于扣费交易胜率。",
    }


def _precision_metrics_for_slice(
    sub_dates: np.ndarray,
    anchor: np.ndarray,
    actual: np.ndarray,
    pred: np.ndarray,
    lo80: np.ndarray,
    hi80: np.ndarray,
    lo90: np.ndarray,
    hi90: np.ndarray,
    base_err: np.ndarray,
    *,
    is_baseline: bool = False,
) -> dict[str, Any]:
    n = len(actual)
    if n == 0:
        return {"n": 0, "distinct_days": 0, "evidence_status": "data_insufficient"}
    abs_e = np.abs(actual - pred)
    rel_e = abs_e / np.maximum(actual, 1e-6) * 100.0
    mae = float(np.mean(abs_e))
    rmse = float(math.sqrt(np.mean((actual - pred) ** 2)))
    medae = float(np.median(abs_e))
    p90 = float(np.quantile(abs_e, 0.90))
    p95 = float(np.quantile(abs_e, 0.95))

    in80 = (actual >= lo80) & (actual <= hi80)
    in90 = (actual >= lo90) & (actual <= hi90)
    w80 = hi80 - lo80
    w90 = hi90 - lo90
    is80 = w80 + (2.0 / 0.20) * (np.maximum(0.0, lo80 - actual) + np.maximum(0.0, actual - hi80))

    act_ret = (actual / np.maximum(anchor, 1e-6) - 1.0) * 100.0
    pred_ret = (pred / np.maximum(anchor, 1e-6) - 1.0) * 100.0
    dir_ok = float(np.mean((act_ret * pred_ret >= 0.0) & ~((pred_ret == 0.0) & (np.abs(act_ret) > FLAT_BAND_PCT)))) * 100.0
    three_cls = _compute_3class_metrics(act_ret, pred_ret)

    base_sum = float(np.sum(base_err))
    skill = 0.0 if is_baseline else (round((1.0 - float(np.sum(abs_e)) / base_sum) * 100.0, 3) if base_sum > 1e-12 else None)

    day_pairs: dict[str, list[tuple[float, float]]] = {}
    for d, e1, e0 in zip(sub_dates, abs_e, base_err):
        day_pairs.setdefault(str(d), []).append((float(e1), float(e0)))
    distinct_days = len(day_pairs)
    skill_ci = None if is_baseline else _day_block_skill_ci(day_pairs)

    beats_base = bool((not is_baseline) and skill is not None and skill > 0 and skill_ci is not None and skill_ci[0] > 0)
    if distinct_days < 20:
        ev_st = "evidence_insufficient"
    elif is_baseline:
        ev_st = "baseline"
    elif beats_base:
        ev_st = "statistically_better_than_baseline"
    elif skill is not None and skill_ci is not None and skill_ci[1] < 0:
        ev_st = "statistically_worse_than_baseline"
    else:
        ev_st = "no_significant_edge_over_baseline"

    return {
        "n": int(n),
        "distinct_days": int(distinct_days),
        "mae_yuan": round(mae, 4),
        "rmse_yuan": round(rmse, 4),
        "medae_yuan": round(medae, 4),
        "mean_rel_err_pct": round(float(np.mean(rel_e)), 3),
        "p90_err_yuan": round(p90, 4),
        "p95_err_yuan": round(p95, 4),
        "hit_yuan": {
            "0.01": round(float(np.mean(abs_e <= 0.01)) * 100.0, 2),
            "0.03": round(float(np.mean(abs_e <= 0.03)) * 100.0, 2),
            "0.05": round(float(np.mean(abs_e <= 0.05)) * 100.0, 2),
            "0.10": round(float(np.mean(abs_e <= 0.10)) * 100.0, 2),
            "0.20": round(float(np.mean(abs_e <= 0.20)) * 100.0, 2),
            "0.50": round(float(np.mean(abs_e <= 0.50)) * 100.0, 2),
        },
        "hit_rel_pct": {
            "0.25": round(float(np.mean(rel_e <= 0.25)) * 100.0, 2),
            "0.50": round(float(np.mean(rel_e <= 0.50)) * 100.0, 2),
            "1.00": round(float(np.mean(rel_e <= 1.00)) * 100.0, 2),
            "2.00": round(float(np.mean(rel_e <= 2.00)) * 100.0, 2),
            "3.00": round(float(np.mean(rel_e <= 3.00)) * 100.0, 2),
        },
        "direction_acc_pct": round(dir_ok, 2),
        "three_class": three_cls,
        "cov80_pct": round(float(np.mean(in80)) * 100.0, 2),
        "cov90_pct": round(float(np.mean(in90)) * 100.0, 2),
        "mean_width80_yuan": round(float(np.mean(w80)), 4),
        "mean_width90_yuan": round(float(np.mean(w90)), 4),
        "mean_width80_pct": round(float(np.mean(w80 / np.maximum(anchor, 1e-6)) * 100.0), 3),
        "interval_score_80": round(float(np.mean(is80)), 4),
        "skill_pct": skill,
        "skill_ci95_pct": skill_ci,
        "beats_baseline_95ci": beats_base,
        "evidence_status": ev_st,
    }


def _build_panel_and_features() -> pd.DataFrame:
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    df = con.execute(
        "SELECT symbol, trade_date, open, high, low, close, volume FROM daily_bars ORDER BY symbol, trade_date"
    ).fetchdf()
    con.close()

    # Separate index (sh000001) from stocks
    idx_df = df[df["symbol"] == "sh000001"].sort_values("trade_date").reset_index(drop=True)
    stk_df = df[df["symbol"] != "sh000001"].copy()

    idx_df["idx_ret_1d"] = np.log(idx_df["close"] / idx_df["close"].shift(1))
    idx_df["idx_ret_5d"] = np.log(idx_df["close"] / idx_df["close"].shift(5))
    idx_df["idx_ma20"] = idx_df["close"].rolling(20).mean()
    idx_df["idx_ma20_gap"] = np.log(idx_df["close"] / idx_df["idx_ma20"])
    idx_df["idx_ma20_slope5"] = (idx_df["idx_ma20"] / idx_df["idx_ma20"].shift(5) - 1.0)

    # Market breadth strictly on signal day (causal close-of-day breadth)
    stk_df = stk_df.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
    stk_df["prev_close"] = stk_df.groupby("symbol")["close"].shift(1)
    stk_df["is_up"] = (stk_df["close"] > stk_df["prev_close"]).astype(float)
    breadth = stk_df.groupby("trade_date")["is_up"].mean().rename("mkt_up_ratio").reset_index()

    idx_merge = idx_df[["trade_date", "idx_ret_1d", "idx_ret_5d", "idx_ma20_gap", "idx_ma20_slope5"]].merge(
        breadth, on="trade_date", how="left"
    )
    # Market light & trend regime (strictly signal-time known!)
    def _light(r):
        if pd.isna(r["idx_ma20_gap"]) or pd.isna(r["mkt_up_ratio"]):
            return "unknown"
        if r["idx_ma20_gap"] < -0.01 and r["mkt_up_ratio"] < 0.42:
            return "red"
        if r["idx_ma20_gap"] > 0.005 and r["mkt_up_ratio"] >= 0.50:
            return "green"
        return "yellow"

    def _trend(r):
        if pd.isna(r["idx_ma20_slope5"]) or pd.isna(r["idx_ma20_gap"]):
            return "unknown"
        if r["idx_ma20_gap"] > 0.008 and r["idx_ma20_slope5"] > 0.003:
            return "uptrend"
        if r["idx_ma20_gap"] < -0.008 and r["idx_ma20_slope5"] < -0.003:
            return "downtrend"
        return "sideways"

    idx_merge["market_light"] = idx_merge.apply(_light, axis=1)
    idx_merge["market_trend"] = idx_merge.apply(_trend, axis=1)

    # Compute strictly causal per-stock features matching v1.10.4.1 manifest 18 features + A/B classification features
    parts = []
    for sym, g in stk_df.groupby("symbol", sort=False):
        g = g.sort_values("trade_date").reset_index(drop=True)
        if len(g) < 70:
            continue
        c = g["close"].to_numpy(dtype=float)
        o = g["open"].to_numpy(dtype=float)
        h = g["high"].to_numpy(dtype=float)
        l = g["low"].to_numpy(dtype=float)
        v = np.maximum(1.0, g["volume"].to_numpy(dtype=float))
        s_c = pd.Series(c)
        s_h = pd.Series(h)
        s_l = pd.Series(l)
        s_v = pd.Series(v)

        g["ret_1d"] = np.log(s_c / s_c.shift(1))
        g["ret_3d"] = np.log(s_c / s_c.shift(3))
        g["ret_5d"] = np.log(s_c / s_c.shift(5))
        g["ret_10d"] = np.log(s_c / s_c.shift(10))
        g["ret_20d"] = np.log(s_c / s_c.shift(20))

        ma5 = s_c.rolling(5).mean()
        ma10 = s_c.rolling(10).mean()
        ma20 = s_c.rolling(20).mean()
        ma60 = s_c.rolling(60).mean()
        g["ma5"] = ma5
        g["ma10"] = ma10
        g["ma20"] = ma20
        g["ma60"] = ma60
        g["ma5_gap"] = np.log(s_c / ma5)
        g["ma10_gap"] = np.log(s_c / ma10)
        g["ma20_gap"] = np.log(s_c / ma20)
        g["ma60_gap"] = np.log(s_c / ma60)

        g["ma5_slope3"] = (ma5 / ma5.shift(3) - 1.0) * 100.0
        g["ma10_slope3"] = (ma10 / ma10.shift(3) - 1.0) * 100.0
        g["ma20_slope3"] = (ma20 / ma20.shift(3) - 1.0) * 100.0
        g["ma60_slope3"] = (ma60 / ma60.shift(3) - 1.0) * 100.0
        g["ma20_up_days5"] = (ma20 > ma20.shift(1)).astype(int).rolling(5).sum()

        tr = pd.concat([(s_h - s_l), (s_h - s_c.shift(1)).abs(), (s_l - s_c.shift(1)).abs()], axis=1).max(axis=1)
        g["atr14_pct"] = tr.rolling(14).mean() / s_c
        g["vol_ratio_5_20"] = np.log(s_v.rolling(5).mean() / np.maximum(s_v.rolling(20).mean(), 1.0))
        g["daily_vol_ratio"] = s_v / s_v.shift(1).rolling(20).mean().replace(0, np.nan)
        g["body_pct"] = (s_c - pd.Series(o)) / np.maximum(s_c, 1e-6)
        g["range_pct"] = (s_h - s_l) / np.maximum(s_c, 1e-6)
        h20 = s_h.rolling(20).max()
        l20 = s_l.rolling(20).min()
        g["pos_20d"] = (s_c - l20) / np.maximum(h20 - l20, 1e-6)

        # Strictly prior 5 completed trading days L5 (excludes signal bar's own low!)
        l5_prior = s_l.shift(1).rolling(5).min()
        g["prior_l5"] = l5_prior
        g["d5_pct"] = (s_c / l5_prior - 1.0) * 100.0
        g["broken_l5"] = s_c < l5_prior
        h60_prior = s_h.shift(1).rolling(60).max()
        g["space_high60_pct"] = (h60_prior / s_c - 1.0) * 100.0
        g["dd60_pct"] = (s_c / h60_prior - 1.0) * 100.0
        g["dd20_pct"] = (s_c / h20.shift(1) - 1.0) * 100.0
        g["prior_10_low"] = s_l.shift(10).rolling(10).min()
        g["recent_10_low"] = s_l.rolling(10).min()
        g["higher_lows"] = g["recent_10_low"] >= g["prior_10_low"] * 0.995
        g["amt20_approx_yi"] = (s_c * s_v * 100.0).rolling(20).mean() / 1e8  # volume in lots * 100 shares

        # Future labels for evaluation ONLY (strictly shift(-k), never used as input!)
        g["t1_open"] = pd.Series(o).shift(-1)
        g["t1_high"] = s_h.shift(-1)
        g["t1_low"] = s_l.shift(-1)
        g["t1_close"] = s_c.shift(-1)
        g["t2_high"] = s_h.shift(-2)
        g["t2_low"] = s_l.shift(-2)
        g["t2_close"] = s_c.shift(-2)
        g["t3_high"] = s_h.shift(-3)
        g["t3_low"] = s_l.shift(-3)
        g["t3_close"] = s_c.shift(-3)
        g["t5_close"] = s_c.shift(-5)
        g["t1_date"] = g["trade_date"].shift(-1)
        g["t3_date"] = g["trade_date"].shift(-3)
        parts.append(g)

    panel = pd.concat(parts, ignore_index=True)
    panel = panel.merge(idx_merge, on="trade_date", how="left")
    panel["rel_rs5"] = panel["ret_5d"] - panel["idx_ret_5d"]
    return panel


def _classify_ab_vectorized(df: pd.DataFrame) -> pd.Series:
    """Exact vectorized equivalent of pre-registered v1.10.4.7 A/B rules (zero future fields)."""
    d5 = df["d5_pct"]
    broken = df["broken_l5"]
    ma20_up = (df["ma20_slope3"] > 0.02) & (df["ma20_up_days5"] >= 3)
    ma10_ge_20 = df["ma10"] >= df["ma20"] * 0.995
    above_ma20 = df["close"] >= df["ma20"] * 0.985
    ma60_ok = df["ma60_slope3"].isna() | (df["ma60_slope3"] >= -0.05)
    space_ok = df["space_high60_pct"].isna() | (df["space_high60_pct"] >= 4.0)
    high_vol_brk = (df["ret_1d"] <= -0.025) & (df["daily_vol_ratio"] >= 1.35)

    type_a = (
        (~broken) & (~high_vol_brk) & (d5 >= 0.0) & (d5 <= 4.0)
        & ma20_up & (ma10_ge_20 | above_ma20) & ma60_ok & df["higher_lows"] & space_ok
    )
    prior_corr = (df["dd60_pct"] <= -8.0) | (df["dd20_pct"] <= -6.0) | (df["close"] < df["ma20"] * 0.995) | (df["ma20_slope3"] <= 0.02)
    lows_stop = (~broken) & (df["higher_lows"] | (d5 <= 3.5))
    short_turn = (df["ma5_slope3"] >= -0.05) | (df["ma10_slope3"] >= -0.05)
    reclaim_ma5 = df["close"] >= df["ma5"] * 0.99
    type_b = (~type_a) & (~broken) & (~high_vol_brk) & (d5 >= 0.0) & (d5 <= 4.5) & prior_corr & lows_stop & short_turn & reclaim_ma5

    loose_any = (df["ma5_slope3"] > 0) | (df["ma10_slope3"] > 0) | (df["ma20_slope3"] > 0)
    out = pd.Series("insufficient_evidence", index=df.index)
    out[broken | high_vol_brk] = "trend_broken"
    out[(~broken) & (~high_vol_brk) & (d5 >= 0.0) & (d5 <= 4.5) & (loose_any | lows_stop)] = "mixed_pattern"
    out[type_b] = "type_b_post_correction_repair"
    out[type_a] = "type_a_uptrend_pullback"
    return out


def _evaluate_ab_trading_group(sub: pd.DataFrame, *, shares: int = 200, slip: float = 0.01, stop_pct: float = 0.075, target_pct: float = 0.03) -> dict[str, Any]:
    """Strictly causal next-open execution simulation (T+1 open buy, T+2..T+5 legal T+1 sell) with fees, limit-up/down, dual-barrier unknown."""
    if len(sub) == 0:
        return {"sample_n": 0, "distinct_trade_days": 0}
    # Filter executable T+1 open (cannot buy if T+1 opens locked at +9.8% limit-up or missing!)
    valid = sub.dropna(subset=["t1_open", "t1_close", "t2_close", "t3_close", "t1_high", "t1_low", "t2_high", "t2_low", "t3_high", "t3_low"]).copy()
    valid = valid[(valid["t1_open"] > 0) & (valid["close"] > 0)]
    limit_up_skip = int(((valid["t1_open"] / valid["close"] - 1.0) >= 0.098).sum())
    exec_df = valid[(valid["t1_open"] / valid["close"] - 1.0) < 0.098].copy()
    if len(exec_df) == 0:
        return {"sample_n": 0, "distinct_trade_days": 0, "limit_up_unfillable_n": limit_up_skip}

    t1_rets, t2_rets, t3_rets, t5_rets = [], [], [], []
    day_t3_map: dict[str, list[float]] = {}
    day_be_map: dict[str, list[float]] = {}
    be_hits = hit_1 = hit_2 = hit_3 = 0
    mfe_list, mae_list = [], []
    tgt_first = stp_first = unk_both = neither = 0
    limit_dn_blocks = 0

    for r in exec_df.itertuples(index=False):
        buy_px = float(r.t1_open)
        eff_buy = buy_px + slip
        be_px = _exact_breakeven_price(buy_px, shares, slip=slip)
        stop_px = round(buy_px * (1.0 - stop_pct), 4)
        tgt_px = round(buy_px * (1.0 + target_pct), 4)

        def _net_pct(sell_raw: float) -> float:
            eff_s = max(0.01, sell_raw - slip)
            fee = _exact_roundtrip_fee(eff_buy, eff_s, shares)
            cost = eff_buy * shares + max(5.0, eff_buy * shares * 0.00025) + eff_buy * shares * 0.00001
            gross_pnl = (eff_s - eff_buy) * shares
            net_pnl = gross_pnl - fee
            return (net_pnl / max(cost, 1e-6)) * 100.0

        # T+1 is buy day -> cannot sell on T+1 (A-share T+1!), track T+1 close as mark-to-market only;
        # legal sellable days are T+2, T+3, T+5!
        r1 = _net_pct(float(r.t1_close))
        r2 = _net_pct(float(r.t2_close))
        r3 = _net_pct(float(r.t3_close))
        t1_rets.append(r1)
        t2_rets.append(r2)
        t3_rets.append(r3)
        if pd.notna(r.t5_close) and float(r.t5_close) > 0:
            t5_rets.append(_net_pct(float(r.t5_close)))
        day_t3_map.setdefault(str(r.trade_date), []).append(r3)

        # Legal sellable high/low on T+2 and T+3 (daily bars — same-bar dual touch marked UNKNOWN!)
        sell_bars = [(float(r.t2_high), float(r.t2_low), float(r.t1_close)), (float(r.t3_high), float(r.t3_low), float(r.t2_close))]
        max_hi = max(b[0] for b in sell_bars)
        min_lo = min(b[1] for b in sell_bars)
        mfe_list.append((max_hi / eff_buy - 1.0) * 100.0)
        mae_list.append((min_lo / eff_buy - 1.0) * 100.0)
        hit_be = 1 if max_hi >= be_px else 0
        be_hits += hit_be
        day_be_map.setdefault(str(r.trade_date), []).append(float(hit_be) * 100.0)
        if max_hi >= be_px * 1.01:
            hit_1 += 1
        if max_hi >= be_px * 1.02:
            hit_2 += 1
        if max_hi >= be_px * 1.03:
            hit_3 += 1

        outcome = "neither"
        for bh, bl, pc in sell_bars:
            if pc > 0 and bh <= pc * 0.902:
                limit_dn_blocks += 1
                continue  # Limit-down locked: cannot sell
            hit_t = bh >= tgt_px
            hit_s = bl <= stop_px
            if hit_t and hit_s:
                outcome = "unknown"
                break
            if hit_t:
                outcome = "target"
                break
            if hit_s:
                outcome = "stop"
                break
        if outcome == "target":
            tgt_first += 1
        elif outcome == "stop":
            stp_first += 1
        elif outcome == "unknown":
            unk_both += 1
        else:
            neither += 1

    n_e = len(exec_df)
    arr3 = np.array(t3_rets, dtype=float)
    wins = arr3[arr3 > 0]
    losses = arr3[arr3 < 0]
    rr = round(float(np.mean(wins)) / abs(float(np.mean(losses))), 3) if (len(wins) > 0 and len(losses) > 0) else None
    # Cumulative daily equity curve max drawdown (equal-weight per day)
    daily_eq = [float(np.mean(day_t3_map[d])) / 100.0 for d in sorted(day_t3_map.keys())]
    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for dr in daily_eq:
        eq *= (1.0 + dr * 0.25)  # 25% slot sizing proxy
        peak = max(peak, eq)
        max_dd = min(max_dd, (eq / peak - 1.0) * 100.0)

    # Sizing sensitivity (100/200/300 sh, equal-capital 10k, equal-risk 300 yuan) on T+3 net mean
    sizing = {}
    for sh_lbl, sh_n in (("100股", 100), ("200股", 200), ("300股", 300)):
        vals_s = []
        for r in exec_df.itertuples(index=False):
            eb = float(r.t1_open) + slip
            es = max(0.01, float(r.t3_close) - slip)
            f = _exact_roundtrip_fee(eb, es, sh_n)
            cost = eb * sh_n + max(5.0, eb * sh_n * 0.00025)
            vals_s.append(((es - eb) * sh_n - f) / max(cost, 1e-6) * 100.0)
        sizing[sh_lbl] = {"t3_mean_net_pct": round(float(np.mean(vals_s)), 3), "t3_win_rate_pct": round(float(np.mean(np.array(vals_s) > 0)) * 100.0, 2)}

    # Equal-capital (10,000 yuan rounded down to 100-share lots) & equal-risk (300 yuan / 7.5% stop)
    eq_cap_vals, eq_risk_vals = [], []
    for r in exec_df.itertuples(index=False):
        eb = float(r.t1_open) + slip
        es = max(0.01, float(r.t3_close) - slip)
        sh_cap = max(100, int(10000.0 / (eb * 100.0)) * 100)
        sh_rsk = max(100, int(300.0 / max(eb * stop_pct * 100.0, 1e-6)) * 100)
        for sh_x, bucket in ((sh_cap, eq_cap_vals), (sh_rsk, eq_risk_vals)):
            f = _exact_roundtrip_fee(eb, es, sh_x)
            cost = eb * sh_x + max(5.0, eb * sh_x * 0.00025)
            bucket.append(((es - eb) * sh_x - f) / max(cost, 1e-6) * 100.0)
    sizing["等资金(1万元)"] = {"t3_mean_net_pct": round(float(np.mean(eq_cap_vals)), 3)}
    sizing["等风险预算(300元)"] = {"t3_mean_net_pct": round(float(np.mean(eq_risk_vals)), 3)}

    return {
        "sample_n": int(n_e),
        "raw_signal_n": int(len(sub)),
        "distinct_trade_days": int(len(day_t3_map)),
        "data_coverage_pct": round(100.0 * n_e / max(len(sub), 1), 2),
        "limit_up_unfillable_n": limit_up_skip,
        "limit_down_locked_events": limit_dn_blocks,
        "t1_mtm_mean_net_pct": round(float(np.mean(t1_rets)), 3),
        "t2_sell_mean_net_pct": round(float(np.mean(t2_rets)), 3),
        "t3_sell_mean_net_pct": round(float(np.mean(arr3)), 3),
        "t3_sell_median_net_pct": round(float(np.median(arr3)), 3),
        "t5_sell_mean_net_pct": round(float(np.mean(t5_rets)), 3) if t5_rets else None,
        "t3_win_rate_pct": round(float(np.mean(arr3 > 0)) * 100.0, 2),
        "t3_profit_loss_ratio": rr,
        "t3_p05_tail_loss_pct": round(float(np.quantile(arr3, 0.05)), 3),
        "approx_max_drawdown_pct": round(max_dd, 2),
        "t3_mean_net_ci95_pct": _day_block_bootstrap_ci(day_t3_map),
        "breakeven_touch_pct": round(100.0 * be_hits / n_e, 2),
        "breakeven_touch_ci95_pct": _day_block_bootstrap_ci(day_be_map),
        "touch_net_1pct": round(100.0 * hit_1 / n_e, 2),
        "touch_net_2pct": round(100.0 * hit_2 / n_e, 2),
        "touch_net_3pct": round(100.0 * hit_3 / n_e, 2),
        "mfe_mean_pct": round(float(np.mean(mfe_list)), 3),
        "mae_mean_pct": round(float(np.mean(mae_list)), 3),
        "first_barrier": {
            "target_3pct_first_pct": round(100.0 * tgt_first / n_e, 2),
            "stop_7_5pct_first_pct": round(100.0 * stp_first / n_e, 2),
            "same_bar_unknown_pct": round(100.0 * unk_both / n_e, 2),
            "neither_pct": round(100.0 * neither / n_e, 2),
        },
        "sizing_sensitivity": sizing,
    }


def main() -> None:
    print("[v1.10.4.7 Study] Loading 471-stock DuckDB panel...", flush=True)
    panel = _build_panel_and_features()
    panel["ab_type"] = _classify_ab_vectorized(panel)

    # Filter 2026 historical review window (explicitly NOT first unsealed test!)
    rev = panel[(panel["trade_date"] >= REVIEW_START) & (panel["trade_date"] <= REVIEW_END)].copy()
    rev["price_tier"] = "other"
    for lbl, lo, hi in PRICE_TIERS:
        rev.loc[(rev["close"] >= lo) & (rev["close"] < hi), "price_tier"] = lbl
    rev["in_5_45"] = (rev["close"] >= 5.0) & (rev["close"] < 45.0)

    # Signal-time volatility bucket (tertiles computed causally within pre-2026 history!)
    pre26 = panel[panel["trade_date"] < REVIEW_START]["atr14_pct"].dropna()
    q33, q67 = float(pre26.quantile(0.333)), float(pre26.quantile(0.667))
    rev["vol_bucket"] = np.where(rev["atr14_pct"] <= q33, "low_vol", np.where(rev["atr14_pct"] <= q67, "mid_vol", "high_vol"))
    rev["rs_bucket"] = np.where(rev["rel_rs5"] > 0.015, "strong_rs", np.where(rev["rel_rs5"] < -0.015, "weak_rs", "neutral_rs"))
    # Post-hoc open gap attribution (EXPLICITLY labeled post-hoc, NEVER an online input!)
    open_gap = (rev["t1_open"] / np.maximum(rev["close"], 1e-6) - 1.0) * 100.0
    rev["posthoc_open_gap"] = np.where(open_gap > 0.5, "high_open", np.where(open_gap < -0.5, "low_open", "flat_open"))

    # ---- PART 1 (P1-08): A/B Dual-Type Empirical Comparison ----
    print("[v1.10.4.7 Study] Running P1-08 A/B dual-type empirical comparison...", flush=True)
    tradable_mask = (rev["close"] <= 45.0) & (rev["amt20_approx_yi"] >= 0.5) & rev["prior_l5"].notna()
    base_pool = rev[tradable_mask].copy()
    loose_v1_mask = (~base_pool["broken_l5"]) & (base_pool["d5_pct"] >= 0.0) & (base_pool["d5_pct"] <= 3.5) & (
        (base_pool["ma5_slope3"] > 0) | (base_pool["ma10_slope3"] > 0) | (base_pool["ma20_slope3"] > 0)
    )
    near_l5_no_stab_mask = (~base_pool["broken_l5"]) & (base_pool["d5_pct"] >= 0.0) & (base_pool["d5_pct"] <= 3.5) & (base_pool["body_pct"] <= 0.0)
    # Daily-bar close-above-open rebound proxy (STRICTLY labeled as daily proxy, NOT real 1m stabilization!)
    daily_stab_proxy = (base_pool["body_pct"] > 0.002) & (base_pool["close"] >= base_pool["ma5"] * 0.995)

    ab_groups_spec = [
        ("raw_v1_5d_low", "原始五日低点宽松条件(ma_up=any)", base_pool[loose_v1_mask], "daily_historical_review_2026"),
        ("type_a_uptrend_pullback", "A型·上涨趋势完整五日低点回踩", base_pool[base_pool["ab_type"] == "type_a_uptrend_pullback"], "daily_historical_review_2026"),
        ("type_b_post_correction_repair", "B型·调整后五日低点企稳修复", base_pool[base_pool["ab_type"] == "type_b_post_correction_repair"], "daily_historical_review_2026"),
        ("type_a_plus_daily_proxy", "A型+日线企稳代理（待真实1m分钟30/50日验证）", base_pool[(base_pool["ab_type"] == "type_a_uptrend_pullback") & daily_stab_proxy], "daily_proxy_pending_real_m1"),
        ("type_b_plus_daily_proxy", "B型+日线企稳代理（待真实1m分钟30/50日验证）", base_pool[(base_pool["ab_type"] == "type_b_post_correction_repair") & daily_stab_proxy], "daily_proxy_pending_real_m1"),
        ("near_l5_no_stabilize", "单纯接近五日低点但无企稳确认", base_pool[near_l5_no_stab_mask], "daily_historical_review_2026"),
        ("market_control_same_day", "同日可交易主板对照组", base_pool, "daily_historical_review_2026"),
    ]
    ab_results = {}
    for gkey, glbl, gdf, gscope in ab_groups_spec:
        st = _evaluate_ab_trading_group(gdf)
        st["label"] = glbl
        st["evidence_scope"] = gscope
        ab_results[gkey] = st

    # ---- PART 2 (Part II §1-§5): Frozen 4-Model Deep Precision Breakdown ----
    print("[v1.10.4.7 Study] Loading FROZEN v1.10.4.1 4-model bundle (ZERO retraining)...", flush=True)
    man = json.loads((MODEL_DIR / "manifest.json").read_text(encoding="utf-8"))
    jdata = json.loads((MODEL_DIR / man["artifacts"]["json_weights"]).read_text(encoding="utf-8"))
    with open(MODEL_DIR / man["artifacts"]["pkl_models"], "rb") as f:
        pdata = pickle.load(f)

    fcols18 = list(man["feature_cols_18"])
    eval_df = rev.dropna(subset=fcols18 + ["t1_open", "t1_close", "t2_close", "t3_close"]).copy()
    X18 = eval_df[fcols18].to_numpy(dtype=np.float64)
    atr_arr = np.maximum(eval_df["atr14_pct"].to_numpy(dtype=np.float64), 0.005)
    anchor_arr = eval_df["close"].to_numpy(dtype=np.float64)
    dates_arr = eval_df["trade_date"].to_numpy()
    ret5_arr = eval_df["ret_5d"].to_numpy(dtype=np.float64) * 100.0

    # Historical pre-2026 majority class per horizon for causal 3-class baseline comparison (§4)
    pre_eval = panel[panel["trade_date"] < REVIEW_START].dropna(subset=["close", "t1_open", "t1_close", "t2_close", "t3_close"])
    horizons_map = {
        "T+1_open": "t1_open",
        "T+1_close": "t1_close",
        "T+2_close": "t2_close",
        "T+3_close": "t3_close",
    }

    # Build candidate group masks on eval_df for §5
    eval_loose_v1 = (~eval_df["broken_l5"]) & (eval_df["d5_pct"] >= 0.0) & (eval_df["d5_pct"] <= 3.5) & (
        (eval_df["ma5_slope3"] > 0) | (eval_df["ma10_slope3"] > 0) | (eval_df["ma20_slope3"] > 0)
    )
    eval_daily_stab = (eval_df["body_pct"] > 0.002) & (eval_df["close"] >= eval_df["ma5"] * 0.995)
    eval_cand_masks = {
        "official_v1_candidate": eval_loose_v1.to_numpy(),
        "type_a_uptrend_pullback": (eval_df["ab_type"] == "type_a_uptrend_pullback").to_numpy(),
        "type_b_post_correction_repair": (eval_df["ab_type"] == "type_b_post_correction_repair").to_numpy(),
        "type_a_plus_daily_proxy": ((eval_df["ab_type"] == "type_a_uptrend_pullback") & eval_daily_stab).to_numpy(),
        "type_b_plus_daily_proxy": ((eval_df["ab_type"] == "type_b_post_correction_repair") & eval_daily_stab).to_numpy(),
        "near_l5_no_stabilize": ((~eval_df["broken_l5"]) & (eval_df["d5_pct"] >= 0.0) & (eval_df["d5_pct"] <= 3.5) & (eval_df["body_pct"] <= 0.0)).to_numpy(),
        "same_day_control_stocks": np.ones(len(eval_df), dtype=bool),
    }

    precision_by_horizon: dict[str, Any] = {}
    for h_key, col_y in horizons_map.items():
        print(f"  [Precision] Evaluating frozen 4 models on {h_key} (n={len(eval_df)})...", flush=True)
        y_act = eval_df[col_y].to_numpy(dtype=np.float64)
        base_err = np.abs(y_act - anchor_arr)

        # Causal majority class from pre-2026
        pre_ret = (pre_eval[col_y].to_numpy() / np.maximum(pre_eval["close"].to_numpy(), 1e-6) - 1.0) * 100.0
        pre_cls = _three_class_label(pre_ret)
        maj_cls = int(np.bincount(pre_cls, minlength=3).argmax())
        maj_ret_val = -1.0 if maj_cls == 0 else (1.0 if maj_cls == 2 else 0.0)

        h_j = (jdata.get("models_18f") or {}).get(h_key) or {}
        h_p = (pdata.get("models_18f") or {}).get(h_key) or {}
        bands_map = h_j.get("bands") or {}
        band_key_map = {
            "naive_persistence": "Persistence",
            "ridge": "Ridge",
            "gbr_l1": "GBR_L1",
            "lightgbm_l1": "LightGBM_L1",
        }

        # Standardize for Ridge (exact parity with model_inference.py)
        mean18 = np.array(h_j.get("scaler_mean") or np.zeros(18), dtype=np.float64)
        std18 = np.maximum(np.array(h_j.get("scaler_scale") or np.ones(18), dtype=np.float64), 1e-9)
        coef18 = np.array(h_j.get("ridge_coef") or np.zeros(18), dtype=np.float64)
        inter18 = float(h_j.get("ridge_intercept") or 0.0)
        X18_z = (X18 - mean18) / std18

        preds_ret: dict[str, np.ndarray] = {
            "naive_persistence": np.zeros(len(eval_df), dtype=np.float64),
            "ridge": X18_z @ coef18 + inter18,
            "gbr_l1": h_p["GBR_L1"].predict(X18).astype(np.float64),
            "lightgbm_l1": h_p["LightGBM_L1"].predict(X18).astype(np.float64),
        }

        h_out: dict[str, Any] = {
            "overall": {},
            "by_price_tier": {},
            "focus_5_45": {},
            "by_market_light": {},
            "by_market_trend": {},
            "by_volatility": {},
            "by_relative_strength": {},
            "posthoc_open_gap_attribution": {},
            "by_v1_ab_candidate": {},
            "causal_direction_baselines": {
                "naive_persistence_all_flat": _compute_3class_metrics((y_act / anchor_arr - 1.0) * 100.0, np.zeros(len(eval_df))),
                "historical_majority_class": _compute_3class_metrics((y_act / anchor_arr - 1.0) * 100.0, np.full(len(eval_df), maj_ret_val)),
                "simple_trend_continuation_ret5d": _compute_3class_metrics((y_act / anchor_arr - 1.0) * 100.0, ret5_arr),
            },
        }

        for m_name, pr_log in preds_ret.items():
            pred_px = anchor_arr * np.exp(np.clip(pr_log, -0.30, 0.30))
            bm = bands_map.get(band_key_map[m_name]) or bands_map.get("Persistence") or {}
            k80 = float(bm.get("vol_norm_k80", 1.2))
            k90 = float(bm.get("vol_norm_k90", 1.6))
            sc_h = float(bm.get("scale_h", 1.0))
            vol_s = np.maximum(atr_arr, 0.005) * sc_h
            lo80 = anchor_arr * np.exp(pr_log - k80 * vol_s)
            hi80 = anchor_arr * np.exp(pr_log + k80 * vol_s)
            lo90 = anchor_arr * np.exp(pr_log - k90 * vol_s)
            hi90 = anchor_arr * np.exp(pr_log + k90 * vol_s)
            is_b = (m_name == "naive_persistence")

            def _run_mask(mask_bool: np.ndarray) -> dict[str, Any]:
                return _precision_metrics_for_slice(
                    dates_arr[mask_bool], anchor_arr[mask_bool], y_act[mask_bool],
                    pred_px[mask_bool], lo80[mask_bool], hi80[mask_bool], lo90[mask_bool], hi90[mask_bool],
                    base_err[mask_bool], is_baseline=is_b,
                )

            h_out["overall"][m_name] = _run_mask(np.ones(len(eval_df), dtype=bool))
            h_out["focus_5_45"][m_name] = _run_mask(eval_df["in_5_45"].to_numpy())

            for lbl, _, _ in PRICE_TIERS:
                h_out["by_price_tier"].setdefault(lbl, {})[m_name] = _run_mask((eval_df["price_tier"] == lbl).to_numpy())
            for ml in ("red", "yellow", "green"):
                h_out["by_market_light"].setdefault(ml, {})[m_name] = _run_mask((eval_df["market_light"] == ml).to_numpy())
            for mt in ("uptrend", "sideways", "downtrend"):
                h_out["by_market_trend"].setdefault(mt, {})[m_name] = _run_mask((eval_df["market_trend"] == mt).to_numpy())
            for vb in ("low_vol", "mid_vol", "high_vol"):
                h_out["by_volatility"].setdefault(vb, {})[m_name] = _run_mask((eval_df["vol_bucket"] == vb).to_numpy())
            for rb in ("strong_rs", "neutral_rs", "weak_rs"):
                h_out["by_relative_strength"].setdefault(rb, {})[m_name] = _run_mask((eval_df["rs_bucket"] == rb).to_numpy())
            for og in ("high_open", "flat_open", "low_open"):
                h_out["posthoc_open_gap_attribution"].setdefault(og, {})[m_name] = _run_mask((eval_df["posthoc_open_gap"] == og).to_numpy())
            for ck, cmask in eval_cand_masks.items():
                h_out["by_v1_ab_candidate"].setdefault(ck, {})[m_name] = _run_mask(cmask)

        precision_by_horizon[h_key] = h_out

    report = {
        "report_version": "v1.10.4.7-ab-and-precision-r1",
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "cohort_disclosure": "2026历史复核（非首次未揭封测试；仅使用既有冻结模型包，零重训、零按测试集调参）",
        "protocol_status": {
            "forward_2027_protocol": "2027-forward-protocol-v1 (frozen, unchanged)",
            "minute_research_status": "pending_real_minute_data (30d explore / 50d holdout; 绝不编造历史分钟回测)",
            "model_retraining": False,
        },
        "dataset_meta": {
            "source_duckdb": str(DUCKDB_PATH.name),
            "stock_count": int(panel["symbol"].nunique() - 1),
            "total_panel_rows": int(len(panel)),
            "review_2026_rows": int(len(eval_df)),
            "review_2026_days": int(eval_df["trade_date"].nunique()),
            "model_bundle_version": man.get("model_bundle_version"),
            "json_sha256": (man.get("artifacts") or {}).get("json_sha256"),
            "pkl_sha256": (man.get("artifacts") or {}).get("pkl_sha256"),
        },
        "ab_dual_type_study": {
            "spec_version": "v1.10.4.7-ab-pre-reg-v1",
            "execution_assumptions": {
                "entry": "T+1开盘买入（涨停>=+9.8%跳过不可成交）+ 0.01元滑点",
                "sell_rule": "严格遵守A股T+1（T+2/T+3/T+5可卖），跌停封死不成交，同根日K双触止盈止损标为顺序未知",
                "fees": "佣金0.025%最低5元/边 + 卖出印花税0.05% + 过户费0.001%/边",
                "caveats": [
                    "存在历史幸存者偏差（471只主板现存标的）与多重假说检验风险",
                    "A型/B型加企稳组因缺少多年真实1分钟库仅展示日线代理口径，真实分钟企稳待30/50完整交易日积累验证",
                    "所有研究分类严格隔离于官方V1/V2.1正式策略与硬止损纪律",
                ],
            },
            "groups": ab_results,
        },
        "daily_precision_breakdown": precision_by_horizon,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[v1.10.4.7 Study] Saved {OUT_PATH} ({OUT_PATH.stat().st_size:,} bytes)", flush=True)
    # Print concise executive summary
    print("\n=== A/B Dual-Type Summary (2026 Historical Review, 200sh T+1 Open -> T+3 Close) ===")
    for k, v in ab_results.items():
        print(f"  {k:32s} n={v.get('sample_n',0):6d} days={v.get('distinct_trade_days',0):3d} t3_net={v.get('t3_sell_mean_net_pct')}% CI={v.get('t3_mean_net_ci95_pct')} be_touch={v.get('breakeven_touch_pct')}%")
    print("\n=== Frozen 4-Model Precision Summary (2026 Review, Focus 5~45 Yuan, T+1_close & T+3_close) ===")
    for hk in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
        print(f"  [{hk} · 5~45元]")
        for mk, mv in precision_by_horizon[hk]["focus_5_45"].items():
            print(f"    {mk:18s} MAE={mv['mae_yuan']}元({mv['mean_rel_err_pct']}%) Skill={mv['skill_pct']}% CI={mv['skill_ci95_pct']} cov80={mv['cov80_pct']}% balAcc={mv['three_class']['balanced_accuracy_pct']}% [{mv['evidence_status']}]")


if __name__ == "__main__":
    main()
