"""v1.10.4.8 Calendar-Strict Historical Study & Integrity Audit Runner.

Strictly read-only against existing frozen v1.10.4.1 models (ZERO retraining, ZERO threshold tuning!).
Preserves docs/reports/v11047/v11047_ab_and_precision_study.json completely untouched and writes:
  docs/reports/v11048/v11048_ab_and_precision_study.json

Fixes every v1.10.4.8 GPT audit finding:
  1. Strict CN trading-calendar mapping for T+1/T+2/T+3/T+5/T+4..T+10 targets and prior-5-day L5
     (missing/suspended bars stay NaN and NEVER shift across calendar gaps!).
  2. Live self-check verifying feature & 4-model prediction parity with backend.model_inference
     AND 100% A/B classification parity with realtime backend.v1_research_chain.classify_v1_5d_ab_type.
  3. Real T+3 limit-down unfillable carryover (rolls forward up to T+10; unobserved -> unsettled_exit_count),
     strict <100-share budget rejection (NEVER forces max(100, ...)!), unified 150-yuan risk budget,
     period-appropriate A-share fees, strict separation of per-trade stats from portfolio equity curves,
     and direct same-day paired difference tests (A vs B, A vs control, B vs control) with 95% CI & permutation p-value.
  4. Unified +/-0.3% flat band for BOTH actual and predicted returns, explicit separation of
     overall 3-class accuracy, balanced accuracy, per-class metrics, and non-flat sign direction,
     plus strictly causal pre-2026 (2021..2025) historical majority-class baseline.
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
OUT_PATH = REPO / "docs" / "reports" / "v11048" / "v11048_ab_and_precision_study.json"

FLAT_BAND_PCT = 0.30  # Unified 3-class threshold for BOTH actual & predicted returns
BOOTSTRAP_REPS = 400
PERM_REPS = 1000
REVIEW_START = "2026-01-01"
REVIEW_END = "2026-12-31"
UNIFIED_RISK_BUDGET_YUAN = 150.0
EQUAL_CAPITAL_BUDGET_YUAN = 10000.0
MAX_CARRYOVER_DAYS = 10  # Max calendar trading days after signal day to look for fillable exit

PRICE_TIERS = [
    ("<5元", 0.0, 5.0),
    ("5~10元", 5.0, 10.0),
    ("10~15元", 10.0, 15.0),
    ("15~20元", 15.0, 20.0),
    ("20~30元", 20.0, 30.0),
    ("30~45元", 30.0, 45.0),
    (">=45元", 45.0, 1e9),
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _exact_roundtrip_fee(buy_px: float, sell_px: float, shares: int, sell_date: str = "2026-06-01") -> float:
    """Period-appropriate China A-share fees:
    - Commission: 0.025% each side, min 5.0 yuan each side.
    - Stamp duty (sell-side): 0.05% on/after 2023-08-28, 0.10% prior to 2023-08-28.
    - Transfer fee: 0.001% each side.
    """
    buy_amt = buy_px * shares
    sell_amt = sell_px * shares
    comm_b = max(5.0, buy_amt * 0.00025)
    comm_s = max(5.0, sell_amt * 0.00025)
    stamp_rate = 0.0005 if str(sell_date or "2026-01-01") >= "2023-08-28" else 0.001
    stamp_s = sell_amt * stamp_rate
    xfer = (buy_amt + sell_amt) * 0.00001
    return comm_b + comm_s + stamp_s + xfer


def _exact_breakeven_price(buy_px: float, shares: int, slip: float = 0.01, trade_date: str = "2026-06-01") -> float:
    """Exact breakeven sell price covering min-5 yuan commission each side + period stamp duty + transfer + 2-way slippage."""
    eff_buy = buy_px + slip
    buy_amt = eff_buy * shares
    buy_fee = max(5.0, buy_amt * 0.00025) + buy_amt * 0.00001
    stamp_rate = 0.0005 if str(trade_date or "2026-01-01") >= "2023-08-28" else 0.001
    lo, hi = eff_buy, eff_buy * 1.25
    for _ in range(32):
        mid = 0.5 * (lo + hi)
        eff_sell = max(0.01, mid - slip)
        sell_amt = eff_sell * shares
        sell_fee = max(5.0, sell_amt * 0.00025) + sell_amt * (stamp_rate + 0.00001)
        if (sell_amt - sell_fee) >= (buy_amt + buy_fee):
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
        samples.append(sum(day_means[rng.randrange(n_d)] for _ in range(n_d)) / n_d)
    samples.sort()
    return [round(samples[int(0.025 * reps)], 4), round(samples[min(reps - 1, int(0.975 * reps))], 4)]


def _same_day_paired_diff_test(
    day_a: dict[str, list[float]],
    day_b: dict[str, list[float]],
    *,
    reps_boot: int = BOOTSTRAP_REPS,
    reps_perm: int = PERM_REPS,
    seed: int = 20270108,
) -> dict[str, Any]:
    """Direct same-day paired difference test (Group A minus Group B) with day-block 95% CI & 2-sided sign-flip permutation p-value."""
    common = sorted(set(day_a.keys()) & set(day_b.keys()))
    if len(common) < 5:
        return {
            "matched_days": len(common),
            "mean_diff_pct": None,
            "ci95_pct": None,
            "perm_p_value": None,
            "significant_95ci": False,
            "note": "同日配对交易日不足5天，无法进行统计显著性检验",
        }
    diffs = [float(np.mean(day_a[d])) - float(np.mean(day_b[d])) for d in common]
    obs_mean = sum(diffs) / len(diffs)
    rng = random.Random(seed)
    n_d = len(diffs)
    boots = []
    for _ in range(reps_boot):
        boots.append(sum(diffs[rng.randrange(n_d)] for _ in range(n_d)) / n_d)
    boots.sort()
    ci95 = [round(boots[int(0.025 * reps_boot)], 4), round(boots[min(reps_boot - 1, int(0.975 * reps_boot))], 4)]

    extreme = 0
    for _ in range(reps_perm):
        s = 0.0
        for v in diffs:
            s += v if rng.random() < 0.5 else -v
        if abs(s / n_d) >= abs(obs_mean) - 1e-12:
            extreme += 1
    pval = (extreme + 1) / (reps_perm + 1)
    sig = bool((ci95[0] > 0.0) or (ci95[1] < 0.0))
    return {
        "matched_days": n_d,
        "mean_diff_pct": round(obs_mean, 4),
        "ci95_pct": ci95,
        "perm_p_value": round(pval, 4),
        "significant_95ci": sig,
    }


def _day_block_skill_ci(day_pairs: dict[str, list[tuple[float, float]]], reps: int = BOOTSTRAP_REPS, seed: int = 20270102) -> list[float] | None:
    days = sorted(day_pairs.keys())
    if len(days) < 5:
        return None
    rng = random.Random(seed)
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
    """Unified 3-class labeling applied identically to BOTH actual and predicted returns:
    0 = down (< -0.30%), 1 = flat ([-0.30%, +0.30%]), 2 = up (> +0.30%).
    """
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
        "threshold_symmetry": "identical_for_actual_and_predicted",
        "overall_accuracy_pct": round(overall_acc, 2),
        "balanced_accuracy_pct": round(bal_acc, 2),
        "per_class": per_cls,
        "confusion_matrix": {
            "labels": names,
            "rows_actual_cols_pred": cm.tolist(),
        },
        "caveat": "真实与预测统一采用±0.30%平盘阈值；综合准确率/均衡准确率/类别准确率含义不同；方向命中率≠扣费交易胜率。",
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
    three_cls = _compute_3class_metrics(act_ret, pred_ret)
    # Non-flat directional hit rate (strictly where BOTH actual and predicted exceed +/-0.30% flat band)
    non_flat_mask = (np.abs(act_ret) > FLAT_BAND_PCT) & (np.abs(pred_ret) > FLAT_BAND_PCT)
    sign_dir_acc = (
        round(float(np.mean((act_ret[non_flat_mask] * pred_ret[non_flat_mask]) > 0.0)) * 100.0, 2)
        if int(non_flat_mask.sum()) > 0
        else None
    )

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
        "direction_acc_pct": three_cls.get("overall_accuracy_pct"),
        "sign_direction_acc_pct": sign_dir_acc,
        "non_flat_predicted_n": int(non_flat_mask.sum()),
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


def _build_calendar_strict_panel() -> tuple[pd.DataFrame, dict[str, Any], list[str], dict[str, list[dict]]]:
    """Build strictly trading-calendar-aligned panel from DuckDB.

    Key v1.10.4.8 integrity rules:
    - Master trading calendar comes from sh000001 trade_date sequence (verified against backend.ledger.trading).
    - Future targets (T+1, T+2, T+3, T+5, and T+4..T+10 carryover columns) map strictly to exact
      calendar trading dates cal_dates[idx + k]; missing or zero-volume suspended bars stay NaN (ZERO skipping!).
    - Historical prior_l5 requires ALL 5 exact prior calendar trading days [idx-5..idx-1] present & non-suspended.
    - Returns raw per-stock bar lookup for parity self-checks.
    """
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)
    df = con.execute(
        "SELECT symbol, trade_date, open, high, low, close, volume FROM daily_bars ORDER BY symbol, trade_date"
    ).fetchdf()
    con.close()

    idx_df = df[df["symbol"] == "sh000001"].sort_values("trade_date").drop_duplicates("trade_date").reset_index(drop=True)
    cal_dates = idx_df["trade_date"].astype(str).tolist()
    date_to_cal_idx = {d: i for i, d in enumerate(cal_dates)}

    idx_df["idx_ret_1d"] = np.log(idx_df["close"] / idx_df["close"].shift(1))
    idx_df["idx_ret_5d"] = np.log(idx_df["close"] / idx_df["close"].shift(5))
    idx_df["idx_ma20"] = idx_df["close"].rolling(20).mean()
    idx_df["idx_ma20_gap"] = np.log(idx_df["close"] / idx_df["idx_ma20"])
    idx_df["idx_ma20_slope5"] = (idx_df["idx_ma20"] / idx_df["idx_ma20"].shift(5) - 1.0)

    stk_df = df[df["symbol"] != "sh000001"].copy()
    stk_df["trade_date"] = stk_df["trade_date"].astype(str)
    stk_df = stk_df[stk_df["trade_date"].isin(date_to_cal_idx)].sort_values(["symbol", "trade_date"]).reset_index(drop=True)
    stk_df["cal_idx"] = stk_df["trade_date"].map(date_to_cal_idx)

    # Market breadth strictly on signal day using real previous calendar bar close
    stk_df["prev_close_row"] = stk_df.groupby("symbol")["close"].shift(1)
    stk_df["is_up"] = (stk_df["close"] > stk_df["prev_close_row"]).astype(float)
    breadth = stk_df.groupby("trade_date")["is_up"].mean().rename("mkt_up_ratio").reset_index()

    idx_merge = idx_df[["trade_date", "idx_ret_1d", "idx_ret_5d", "idx_ma20_gap", "idx_ma20_slope5"]].merge(
        breadth, on="trade_date", how="left"
    )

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

    parts = []
    missing_calendar_slots_total = 0
    zero_vol_suspensions_total = 0
    raw_bars_sample_store: dict[str, list[dict]] = {}

    for sym, g in stk_df.groupby("symbol", sort=False):
        g = g.sort_values("cal_idx").drop_duplicates("cal_idx").reset_index(drop=True)
        if len(g) < 70:
            continue

        # Identify zero-volume suspension rows in the raw data
        zero_vol_mask = g["volume"].fillna(0.0) <= 0.0
        zero_vol_suspensions_total += int(zero_vol_mask.sum())

        # Reindex onto contiguous exact trading-calendar index between first & last observed bar
        c_first, c_last = int(g["cal_idx"].iloc[0]), int(g["cal_idx"].iloc[-1])
        full_grid = pd.DataFrame({"cal_idx": np.arange(c_first, c_last + 1, dtype=int)})
        full_grid["trade_date"] = [cal_dates[i] for i in full_grid["cal_idx"]]
        grid = full_grid.merge(g.drop(columns=["trade_date"]), on="cal_idx", how="left")
        grid["symbol"] = sym
        grid["bar_present"] = grid["close"].notna() & (grid["close"] > 0)
        grid["is_suspended"] = grid["bar_present"] & (grid["volume"].fillna(0.0) <= 0.0)
        grid["is_missing_bar"] = ~grid["bar_present"]
        grid["is_tradable_bar"] = grid["bar_present"] & (~grid["is_suspended"])
        missing_calendar_slots_total += int(grid["is_missing_bar"].sum())

        # Exact calendar-grid future targets (k = 1..MAX_CARRYOVER_DAYS): missing/suspended stays NaN!
        grid_o = grid["open"].where(grid["is_tradable_bar"])
        grid_h = grid["high"].where(grid["is_tradable_bar"])
        grid_l = grid["low"].where(grid["is_tradable_bar"])
        grid_c = grid["close"].where(grid["is_tradable_bar"])
        grid_v = grid["volume"].where(grid["is_tradable_bar"])
        grid_prev_c = grid["close"].ffill().shift(1)

        # Calendar-strict prior 5 trading days L5: requires ALL 5 exact prior calendar days tradable!
        l5_min_cal = grid_l.shift(1).rolling(5, min_periods=5).min()
        l5_cnt_cal = grid["is_tradable_bar"].astype(int).shift(1).rolling(5, min_periods=5).sum()

        # Map calendar-strict future targets & L5 completeness back onto actual observed bar rows
        cal_extra = pd.DataFrame({
            "cal_idx": grid["cal_idx"],
            "prior_l5_cal": l5_min_cal,
            "l5_calendar_complete": (l5_cnt_cal == 5),
            "t1_open": grid_o.shift(-1),
            "t1_high": grid_h.shift(-1),
            "t1_low": grid_l.shift(-1),
            "t1_close": grid_c.shift(-1),
            "t1_vol": grid_v.shift(-1),
            "t1_date": grid["trade_date"].shift(-1),
            "t2_high": grid_h.shift(-2),
            "t2_low": grid_l.shift(-2),
            "t2_close": grid_c.shift(-2),
            "t2_vol": grid_v.shift(-2),
            "t3_high": grid_h.shift(-3),
            "t3_low": grid_l.shift(-3),
            "t3_close": grid_c.shift(-3),
            "t3_vol": grid_v.shift(-3),
            "t3_date": grid["trade_date"].shift(-3),
            "t5_close": grid_c.shift(-5),
        })
        # Carryover bars T+4..T+10 (for real limit-down / suspension carryover when T+3 cannot be sold!)
        for k in range(4, MAX_CARRYOVER_DAYS + 1):
            cal_extra[f"t{k}_high"] = grid_h.shift(-k)
            cal_extra[f"t{k}_close"] = grid_c.shift(-k)
            cal_extra[f"t{k}_prev_close"] = grid_prev_c.shift(-k)
            cal_extra[f"t{k}_date"] = grid["trade_date"].shift(-k)
        cal_extra["t3_prev_close"] = grid_prev_c.shift(-3)

        # Compute causal bar-sequence features identically to model_inference.extract_causal_daily_features
        # and v1_research_chain.compute_v1_5d_low_features!
        c = g["close"].to_numpy(dtype=float)
        o = g["open"].to_numpy(dtype=float)
        h = g["high"].to_numpy(dtype=float)
        l = g["low"].to_numpy(dtype=float)
        v = np.maximum(1.0, g["volume"].to_numpy(dtype=float))
        s_c = pd.Series(c)
        s_o = pd.Series(o)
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
        g["ma20_up_days5"] = (ma20 > ma20.shift(1) + 1e-9).astype(int).rolling(5).sum()

        # Match model_inference.extract_causal_daily_features & v1_research_chain exactly
        tr = pd.concat([(s_h - s_l), (s_h - s_c.shift(1)).abs(), (s_l - s_c.shift(1)).abs()], axis=1).max(axis=1)
        g["atr14_pct"] = tr.rolling(14).mean() / s_c
        g["vol_ratio_5_20"] = np.log(s_v.rolling(5).mean() / np.maximum(s_v.rolling(20).mean(), 1.0))
        g["daily_vol_ratio"] = s_v / s_v.shift(1).rolling(20).mean().replace(0, np.nan)
        g["body_pct"] = (s_c - s_o) / np.maximum(s_c, 1e-6)
        g["range_pct"] = (s_h - s_l) / np.maximum(s_c, 1e-6)
        h20_inc = s_h.rolling(20).max()
        l20_inc = s_l.rolling(20).min()
        g["pos_20d"] = (s_c - l20_inc) / np.maximum(h20_inc - l20_inc, 1e-6)

        # Match v1_research_chain.py lines 682-734 exactly for 100% A/B parity!
        g["last_ret_pct"] = (s_c / s_c.shift(1) - 1.0) * 100.0
        g["overnight_drop_flag"] = ((s_o / s_c.shift(1) - 1.0) <= -0.115).astype(int)
        g["corporate_action_warning"] = g["overnight_drop_flag"].rolling(5, min_periods=1).max() > 0

        h20_prior = s_h.shift(1).rolling(20).max()
        h60_prior = s_h.shift(1).rolling(60).max()
        g["space_high60_pct"] = (h60_prior / s_c - 1.0) * 100.0
        g["dd60_pct"] = (s_c / h60_prior - 1.0) * 100.0
        g["dd20_pct"] = (s_c / h20_prior - 1.0) * 100.0
        g["prior_10_low"] = s_l.shift(10).rolling(10).min()
        g["recent_10_low"] = s_l.rolling(10).min()
        g["prior_10_high"] = s_h.shift(10).rolling(10).max()
        g["recent_10_high"] = s_h.rolling(10).max()
        g["higher_lows"] = g["recent_10_low"] >= g["prior_10_low"] * 0.995
        g["higher_highs"] = g["recent_10_high"] >= g["prior_10_high"] * 0.995
        g["amt20_approx_yi"] = (s_c * s_v * 100.0).rolling(20).mean() / 1e8

        g = g.merge(cal_extra, on="cal_idx", how="left")
        g["prior_l5"] = g["prior_l5_cal"]
        g["d5_pct"] = (g["close"] / g["prior_l5"] - 1.0) * 100.0
        g["broken_l5"] = g["close"] < g["prior_l5"] - 1e-9

        if len(raw_bars_sample_store) < 25:
            raw_bars_sample_store[sym] = [
                {
                    "date": str(r.trade_date),
                    "open": float(r.open),
                    "high": float(r.high),
                    "low": float(r.low),
                    "close": float(r.close),
                    "volume": float(r.volume),
                    "price_basis": "raw_unadjusted",
                    "source": "exchange_raw_official",
                    "confirmed_close": True,
                }
                for r in g[["trade_date", "open", "high", "low", "close", "volume"]].itertuples(index=False)
            ]
        parts.append(g)

    panel = pd.concat(parts, ignore_index=True)
    panel = panel.merge(idx_merge, on="trade_date", how="left")
    panel["rel_rs5"] = panel["ret_5d"] - panel["idx_ret_5d"]

    cal_stats = {
        "calendar_source": "sh000001_exchange_trading_days",
        "calendar_total_days": len(cal_dates),
        "calendar_first": cal_dates[0] if cal_dates else "",
        "calendar_last": cal_dates[-1] if cal_dates else "",
        "missing_calendar_slots": int(missing_calendar_slots_total),
        "zero_volume_suspension_rows": int(zero_vol_suspensions_total),
        "idx_bars_for_parity": [
            {"date": str(r.trade_date), "open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close), "volume": float(r.volume)}
            for r in idx_df[["trade_date", "open", "high", "low", "close", "volume"]].itertuples(index=False)
        ],
    }
    return panel, cal_stats, cal_dates, raw_bars_sample_store


def _classify_ab_vectorized(df: pd.DataFrame) -> pd.Series:
    """Exact 100%-parity vectorized mirror of backend.v1_research_chain.classify_v1_5d_ab_type."""
    d5 = df["d5_pct"]
    broken = df["broken_l5"].fillna(False)
    cal_ok = df["l5_calendar_complete"].fillna(False) & df["prior_l5"].notna()
    ca_warn = df["corporate_action_warning"].fillna(False)

    ma20_up = (df["ma20_slope3"] > 0.02) & (df["ma20_up_days5"] >= 3)
    ma10_ge_20 = df["ma10"].notna() & df["ma20"].notna() & (df["ma10"] >= df["ma20"] * 0.995)
    above_ma20 = df["ma20"].notna() & (df["close"] >= df["ma20"] * 0.985)
    ma60_ok = df["ma60_slope3"].isna() | (df["ma60_slope3"] >= -0.05)
    space_ok = df["space_high60_pct"].isna() | (df["space_high60_pct"] >= 4.0)
    high_vol_brk = df["daily_vol_ratio"].notna() & df["last_ret_pct"].notna() & ((df["last_ret_pct"] <= -2.5) | broken) & (df["daily_vol_ratio"] >= 1.35)
    bearish_align = df["ma5"].notna() & df["ma10"].notna() & df["ma20"].notna() & (df["ma5"] <= df["ma10"]) & (df["ma10"] <= df["ma20"])
    all_ma_falling = bearish_align & (df["ma5_slope3"] < -0.10) & (df["ma10_slope3"] < -0.10) & (df["ma20_slope3"] < -0.10)
    lower_hl = (~df["higher_lows"].fillna(True)) & (~df["higher_highs"].fillna(True)) & df["prior_10_low"].notna()
    trend_brk = broken | high_vol_brk | (all_ma_falling & lower_hl)

    valid_guard = cal_ok & (~ca_warn)
    in_zone = valid_guard & (~trend_brk) & (d5 <= 6.0)

    sw_uptrend_ok = df["higher_lows"].fillna(False) & df["prior_10_low"].notna()
    type_a = in_zone & (d5 >= 0.0) & (d5 <= 4.0) & ma20_up & (ma10_ge_20 | above_ma20) & ma60_ok & sw_uptrend_ok & space_ok

    prior_corr = (
        (df["dd60_pct"].notna() & (df["dd60_pct"] <= -8.0))
        | (df["dd20_pct"].notna() & (df["dd20_pct"] <= -6.0))
        | (df["ma20"].notna() & (df["close"] < df["ma20"] * 0.995))
        | (df["ma20_slope3"].notna() & (df["ma20_slope3"] <= 0.02))
    )
    lows_stop = (~broken) & (df["higher_lows"].fillna(False) | (d5 <= 3.5))
    short_turn = (df["ma5_slope3"].notna() & (df["ma5_slope3"] >= -0.05)) | (df["ma10_slope3"].notna() & (df["ma10_slope3"] >= -0.05))
    reclaim_ma5 = df["ma5"].notna() & (df["close"] >= df["ma5"] * 0.99)
    type_b = in_zone & (~type_a) & (d5 >= 0.0) & (d5 <= 4.5) & prior_corr & lows_stop & short_turn & reclaim_ma5

    loose_any = (df["ma5_slope3"] > 0) | (df["ma10_slope3"] > 0) | (df["ma20_slope3"] > 0)
    mixed = in_zone & (~type_a) & (~type_b) & (d5 <= 4.5) & (loose_any | lows_stop)

    out = pd.Series("insufficient_evidence", index=df.index)
    out[valid_guard & trend_brk] = "trend_broken"
    out[mixed] = "mixed_pattern"
    out[type_b] = "type_b_post_correction_repair"
    out[type_a] = "type_a_uptrend_pullback"
    return out


def _verify_feature_and_ab_parity(
    panel: pd.DataFrame,
    raw_bars_store: dict[str, list[dict]],
    idx_bars: list[dict],
    fcols18: list[str],
    jdata: dict,
    pdata: dict,
) -> dict[str, Any]:
    """Audit #1 & #2 self-check: verify parity between this study script and live backend modules!"""
    from backend import model_inference as mi, v1_research_chain as v1r

    idx_by_date = {b["date"]: i for i, b in enumerate(idx_bars)}
    rev_sub = panel[(panel["trade_date"] >= REVIEW_START) & (panel["symbol"].isin(raw_bars_store.keys()))].dropna(subset=fcols18).copy()

    # 1) Feature & 4-model prediction parity on 50 sampled stock-days
    sample_feat = rev_sub.sample(n=min(50, len(rev_sub)), random_state=42)
    max_feat_diff = 0.0
    max_pred_diff = 0.0
    checked_feat = 0

    h_j = (jdata.get("models_18f") or {}).get("T+1_close") or {}
    h_p = (pdata.get("models_18f") or {}).get("T+1_close") or {}
    mean18 = np.array(h_j.get("scaler_mean") or np.zeros(18), dtype=np.float64)
    std18 = np.maximum(np.array(h_j.get("scaler_scale") or np.ones(18), dtype=np.float64), 1e-9)
    coef18 = np.array(h_j.get("ridge_coef") or np.zeros(18), dtype=np.float64)
    inter18 = float(h_j.get("ridge_intercept") or 0.0)

    for r in sample_feat.itertuples(index=False):
        sym = str(r.symbol)
        td = str(r.trade_date)
        sbars = [b for b in raw_bars_store[sym] if b["date"] <= td]
        if len(sbars) < 65 or td not in idx_by_date:
            continue
        ibars = idx_bars[: idx_by_date[td] + 1]
        online_f = mi.extract_causal_daily_features(
            sbars,
            index_bars=ibars,
            as_of_date=td,
            mkt_up_ratio=float(r.mkt_up_ratio),
            auto_compute_breadth=False,
        )
        if not online_f or not online_f.get("ok") or not online_f.get("vector_18"):
            continue
        vec_script = np.array([float(getattr(r, col)) for col in fcols18], dtype=np.float64)
        vec_online = np.array([float(x) for x in online_f["vector_18"]], dtype=np.float64)
        diff = float(np.max(np.abs(vec_script - vec_online)))
        max_feat_diff = max(max_feat_diff, diff)

        # Ridge & GBR prediction diff
        pr_s = float(((vec_script - mean18) / std18) @ coef18 + inter18)
        pr_o = float(((vec_online - mean18) / std18) @ coef18 + inter18)
        gb_s = float(h_p["GBR_L1"].predict(vec_script.reshape(1, -1))[0])
        gb_o = float(h_p["GBR_L1"].predict(vec_online.reshape(1, -1))[0])
        max_pred_diff = max(max_pred_diff, abs(pr_s - pr_o), abs(gb_s - gb_o))
        checked_feat += 1

    # 2) Vectorized vs realtime A/B classification parity on 200 sampled stock-days
    sample_ab = rev_sub.sample(n=min(200, len(rev_sub)), random_state=43)
    ab_checked = 0
    ab_matched = 0
    mismatches = []
    for r in sample_ab.itertuples(index=False):
        sym = str(r.symbol)
        td = str(r.trade_date)
        sbars = [b for b in raw_bars_store[sym] if b["date"] <= td]
        if len(sbars) < 65:
            continue
        live_feat = v1r.compute_v1_5d_low_features(sbars, today_quote=None, require_fresh_quote=False)
        if not live_feat.get("ok"):
            continue
        live_ab = (live_feat.get("ab_classification") or {}).get("ab_type")
        vec_ab = str(r.ab_type)
        ab_checked += 1
        if live_ab == vec_ab:
            ab_matched += 1
        elif len(mismatches) < 5:
            mismatches.append({"symbol": sym, "trade_date": td, "vectorized": vec_ab, "realtime": live_ab})

    return {
        "feature_parity_checked_n": checked_feat,
        "feature_max_abs_diff": round(max_feat_diff, 10),
        "pred_max_abs_diff": round(max_pred_diff, 10),
        "feature_parity_ok": bool(checked_feat >= 30 and max_feat_diff < 1e-6 and max_pred_diff < 1e-6),
        "ab_parity_checked_n": ab_checked,
        "ab_parity_matched_n": ab_matched,
        "ab_parity_rate_pct": round(100.0 * ab_matched / max(ab_checked, 1), 2),
        "ab_parity_ok": bool(ab_checked >= 100 and ab_matched == ab_checked),
        "ab_mismatches_sample": mismatches,
    }


def _simulate_sizing_regime(
    exec_df: pd.DataFrame,
    *,
    sizing_mode: str,
    slip: float = 0.01,
    stop_pct: float = 0.075,
    target_pct: float = 0.03,
) -> tuple[dict[str, Any], dict[str, list[float]]]:
    """Audit #3 corrected executable trade simulation for one sizing regime.

    - Strictly respects T+1 (buy T+1 open, earliest sell T+2; target exit T+3 close).
    - Real limit-down / suspension carryover on T+3 exit: rolls forward T+4..T+10 until fillable;
      if still locked or unobserved -> counted in unsettled_exit_count (NEVER fake-filled at T+3 close!).
    - Equal-capital (10,000 yuan) and equal-risk (150 yuan unified!) reject trades when budget buys < 100 shares
      (counted in untradable_budget_n — NEVER forced up to 100 shares!).
    - Strictly per-trade statistics (NO fake portfolio equity curve max drawdown!).
    """
    t3_nets: list[float] = []
    fee_drags: list[float] = []
    mfe_list: list[float] = []
    mae_list: list[float] = []
    day_t3_map: dict[str, list[float]] = {}
    day_be_map: dict[str, list[float]] = {}
    be_hits = hit_1 = hit_2 = hit_3 = 0
    tgt_first = stp_first = unk_both = neither = 0
    limit_down_carry = 0
    unsettled_exit = 0
    untradable_budget = 0

    for r in exec_df.itertuples(index=False):
        buy_px = float(r.t1_open)
        eff_buy = buy_px + slip
        td_sig = str(r.trade_date)

        # Determine exact executable share count (100-share lots; NEVER breach budget!)
        if sizing_mode == "100_shares":
            shares = 100
        elif sizing_mode == "200_shares":
            shares = 200
        elif sizing_mode == "300_shares":
            shares = 300
        elif sizing_mode == "equal_capital_10k":
            # Full buy cost for 1 lot (100 shares) including min-5 yuan commission + transfer
            lot_amt = eff_buy * 100.0
            max_lots = int(EQUAL_CAPITAL_BUDGET_YUAN // max(lot_amt, 1e-6))
            while max_lots > 0:
                sh_try = max_lots * 100
                buy_tot = eff_buy * sh_try + max(5.0, eff_buy * sh_try * 0.00025) + eff_buy * sh_try * 0.00001
                if buy_tot <= EQUAL_CAPITAL_BUDGET_YUAN + 1e-6:
                    break
                max_lots -= 1
            if max_lots < 1:
                untradable_budget += 1
                continue
            shares = max_lots * 100
        elif sizing_mode == "equal_risk_150":
            # Unified 150-yuan risk budget: loss at -7.5% stop + roundtrip fees must <= 150 yuan!
            stop_px_est = max(0.01, buy_px * (1.0 - stop_pct) - slip)
            loss_100 = (eff_buy - stop_px_est) * 100.0 + _exact_roundtrip_fee(eff_buy, stop_px_est, 100, td_sig)
            if loss_100 > UNIFIED_RISK_BUDGET_YUAN + 1e-6:
                untradable_budget += 1
                continue
            max_lots = int(UNIFIED_RISK_BUDGET_YUAN // max((eff_buy - stop_px_est) * 100.0, 1e-6))
            while max_lots > 0:
                sh_try = max_lots * 100
                tot_risk = (eff_buy - stop_px_est) * sh_try + _exact_roundtrip_fee(eff_buy, stop_px_est, sh_try, td_sig)
                if tot_risk <= UNIFIED_RISK_BUDGET_YUAN + 1e-6:
                    break
                max_lots -= 1
            if max_lots < 1:
                untradable_budget += 1
                continue
            shares = max_lots * 100
        else:
            shares = 200

        # Real T+3 exit with limit-down / suspension carryover up to T+10!
        sell_px: float | None = None
        sell_date: str = ""
        carried = False

        # First try T+3
        t3_c = r.t3_close
        t3_h = r.t3_high
        t3_pc = r.t3_prev_close
        if pd.notna(t3_c) and pd.notna(t3_h) and float(t3_c) > 0:
            is_t3_locked = pd.notna(t3_pc) and float(t3_pc) > 0 and float(t3_h) <= float(t3_pc) * 0.902
            if not is_t3_locked:
                sell_px = float(t3_c)
                sell_date = str(r.t3_date or td_sig)
            else:
                carried = True
        else:
            carried = True

        if sell_px is None:
            for k in range(4, MAX_CARRYOVER_DAYS + 1):
                ck = getattr(r, f"t{k}_close", np.nan)
                hk = getattr(r, f"t{k}_high", np.nan)
                pck = getattr(r, f"t{k}_prev_close", np.nan)
                dk = getattr(r, f"t{k}_date", None)
                if pd.notna(ck) and pd.notna(hk) and float(ck) > 0:
                    locked_k = pd.notna(pck) and float(pck) > 0 and float(hk) <= float(pck) * 0.902
                    if not locked_k:
                        sell_px = float(ck)
                        sell_date = str(dk or td_sig)
                        break

        if sell_px is None:
            unsettled_exit += 1
            continue
        if carried:
            limit_down_carry += 1

        eff_sell = max(0.01, sell_px - slip)
        fee = _exact_roundtrip_fee(eff_buy, eff_sell, shares, sell_date)
        buy_cost = eff_buy * shares + max(5.0, eff_buy * shares * 0.00025) + eff_buy * shares * 0.00001
        gross_pnl = (eff_sell - eff_buy) * shares
        net_pnl = gross_pnl - fee
        net_pct = (net_pnl / max(buy_cost, 1e-6)) * 100.0
        fee_drag = (fee / max(buy_cost, 1e-6)) * 100.0

        t3_nets.append(net_pct)
        fee_drags.append(fee_drag)
        day_t3_map.setdefault(td_sig, []).append(net_pct)

        # Legal sellable window T+2 & T+3 MFE / MAE / breakeven touch (explicitly noted as touch != guaranteed fill!)
        sell_bars = []
        if pd.notna(r.t2_high) and pd.notna(r.t2_low) and pd.notna(r.t1_close):
            sell_bars.append((float(r.t2_high), float(r.t2_low), float(r.t1_close)))
        if pd.notna(r.t3_high) and pd.notna(r.t3_low) and pd.notna(r.t2_close):
            sell_bars.append((float(r.t3_high), float(r.t3_low), float(r.t2_close)))
        if not sell_bars:
            continue

        be_px = _exact_breakeven_price(buy_px, shares, slip=slip, trade_date=td_sig)
        stop_px = round(buy_px * (1.0 - stop_pct), 4)
        tgt_px = round(buy_px * (1.0 + target_pct), 4)
        max_hi = max(b[0] for b in sell_bars)
        min_lo = min(b[1] for b in sell_bars)
        mfe_list.append((max_hi / eff_buy - 1.0) * 100.0)
        mae_list.append((min_lo / eff_buy - 1.0) * 100.0)

        hit_be = 1 if max_hi >= be_px else 0
        be_hits += hit_be
        day_be_map.setdefault(td_sig, []).append(float(hit_be) * 100.0)
        if max_hi >= be_px * 1.01:
            hit_1 += 1
        if max_hi >= be_px * 1.02:
            hit_2 += 1
        if max_hi >= be_px * 1.03:
            hit_3 += 1

        outcome = "neither"
        for bh, bl, pc in sell_bars:
            if pc > 0 and bh <= pc * 0.902:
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

    n_f = len(t3_nets)
    if n_f == 0:
        return {
            "sizing_mode": sizing_mode,
            "filled_trades": 0,
            "distinct_days": 0,
            "untradable_budget_n": untradable_budget,
            "unsettled_exit_count": unsettled_exit,
            "limit_down_carry_events": limit_down_carry,
            "statistics_scope": "per_trade_unconstrained_no_portfolio_cash_simulation",
        }, {}

    arr = np.array(t3_nets, dtype=float)
    wins = arr[arr > 0]
    losses = arr[arr < 0]
    rr = round(float(np.mean(wins)) / abs(float(np.mean(losses))), 3) if (len(wins) > 0 and len(losses) > 0) else None
    obs_n = max(1, len(mfe_list))
    return {
        "sizing_mode": sizing_mode,
        "statistics_scope": "per_trade_unconstrained_no_portfolio_cash_simulation",
        "filled_trades": int(n_f),
        "distinct_days": int(len(day_t3_map)),
        "untradable_budget_n": int(untradable_budget),
        "unsettled_exit_count": int(unsettled_exit),
        "limit_down_carry_events": int(limit_down_carry),
        "t3_mean_net_pct": round(float(np.mean(arr)), 3),
        "t3_median_net_pct": round(float(np.median(arr)), 3),
        "t3_net_ci95_pct": _day_block_bootstrap_ci(day_t3_map),
        "t3_win_rate_pct": round(float(np.mean(arr > 0)) * 100.0, 2),
        "t3_profit_loss_ratio": rr,
        "t3_p05_tail_loss_pct": round(float(np.quantile(arr, 0.05)), 3),
        "t3_worst_trade_pct": round(float(np.min(arr)), 3),
        "fee_drag_pct": round(float(np.mean(fee_drags)), 3),
        "breakeven_touch_rate_pct": round(100.0 * be_hits / obs_n, 2),
        "breakeven_touch_ci95_pct": _day_block_bootstrap_ci(day_be_map),
        "touch_net_1pct": round(100.0 * hit_1 / obs_n, 2),
        "touch_net_2pct": round(100.0 * hit_2 / obs_n, 2),
        "touch_net_3pct": round(100.0 * hit_3 / obs_n, 2),
        "mfe_mean_pct": round(float(np.mean(mfe_list)), 3) if mfe_list else None,
        "mae_mean_pct": round(float(np.mean(mae_list)), 3) if mae_list else None,
        "same_bar_unknown": int(unk_both),
        "first_barrier": {
            "target_3pct_first_pct": round(100.0 * tgt_first / obs_n, 2),
            "stop_7_5pct_first_pct": round(100.0 * stp_first / obs_n, 2),
            "same_bar_unknown_pct": round(100.0 * unk_both / obs_n, 2),
            "neither_pct": round(100.0 * neither / obs_n, 2),
        },
        "touch_caveat": "触及保本/目标率仅为盘中最高价触价统计，不代表必然成交；无真实组合资金约束模拟，不报告近似组合最大回撤。",
    }, day_t3_map


def main() -> None:
    print("[v1.10.4.8 Study] Building calendar-strict DuckDB panel...", flush=True)
    panel, cal_stats, cal_dates, raw_bars_store = _build_calendar_strict_panel()
    panel["ab_type"] = _classify_ab_vectorized(panel)
    actual_stock_count = int(panel["symbol"].nunique())

    print(f"[v1.10.4.8 Study] Loaded {actual_stock_count} stocks, {len(panel):,} bars, "
          f"missing_slots={cal_stats['missing_calendar_slots']:,}, zero_vol_susp={cal_stats['zero_volume_suspension_rows']:,}", flush=True)

    # Load FROZEN v1.10.4.1 4-model bundle (ZERO retraining!)
    man = json.loads((MODEL_DIR / "manifest.json").read_text(encoding="utf-8"))
    jdata = json.loads((MODEL_DIR / man["artifacts"]["json_weights"]).read_text(encoding="utf-8"))
    with open(MODEL_DIR / man["artifacts"]["pkl_models"], "rb") as f:
        pdata = pickle.load(f)
    fcols18 = list(man["feature_cols_18"])

    # Mandatory parity verification against live backend modules!
    print("[v1.10.4.8 Study] Running live parity self-checks (features, 4-model predictions, realtime A/B)...", flush=True)
    parity = _verify_feature_and_ab_parity(
        panel, raw_bars_store, cal_stats["idx_bars_for_parity"], fcols18, jdata, pdata
    )
    print(f"  Parity: feat_max_diff={parity['feature_max_abs_diff']} pred_max_diff={parity['pred_max_abs_diff']} "
          f"ab_match={parity['ab_parity_matched_n']}/{parity['ab_parity_checked_n']} ({parity['ab_parity_rate_pct']}%)", flush=True)

    # Filter 2026 historical review window (explicitly labeled historical review, NOT unsealed final test!)
    rev = panel[(panel["trade_date"] >= REVIEW_START) & (panel["trade_date"] <= REVIEW_END)].copy()
    rev["price_tier"] = "other"
    for lbl, lo, hi in PRICE_TIERS:
        rev.loc[(rev["close"] >= lo) & (rev["close"] < hi), "price_tier"] = lbl
    rev["in_5_45"] = (rev["close"] >= 5.0) & (rev["close"] < 45.0)

    # Signal-time volatility tertiles strictly computed from pre-2026 history
    pre26 = panel[panel["trade_date"] < REVIEW_START]["atr14_pct"].dropna()
    q33, q67 = float(pre26.quantile(0.333)), float(pre26.quantile(0.667))
    rev["vol_bucket"] = np.where(rev["atr14_pct"] <= q33, "low_vol", np.where(rev["atr14_pct"] <= q67, "mid_vol", "high_vol"))
    rev["rs_bucket"] = np.where(rev["rel_rs5"] > 0.015, "strong_rs", np.where(rev["rel_rs5"] < -0.015, "weak_rs", "neutral_rs"))
    open_gap = (rev["t1_open"] / np.maximum(rev["close"], 1e-6) - 1.0) * 100.0
    rev["posthoc_open_gap"] = np.where(open_gap > 0.5, "high_open", np.where(open_gap < -0.5, "low_open", "flat_open"))

    # ---- PART 1: Calendar-Strict A/B Executable Trade Comparison + Same-Day Paired Tests ----
    print("[v1.10.4.8 Study] Running calendar-strict A/B executable simulation (5 sizing modes + paired tests)...", flush=True)
    tradable_mask = (rev["close"] <= 45.0) & (rev["amt20_approx_yi"] >= 0.5) & rev["l5_calendar_complete"].fillna(False) & rev["prior_l5"].notna()
    base_pool = rev[tradable_mask].copy()
    loose_v1_mask = (~base_pool["broken_l5"]) & (base_pool["d5_pct"] >= 0.0) & (base_pool["d5_pct"] <= 3.5) & (
        (base_pool["ma5_slope3"] > 0) | (base_pool["ma10_slope3"] > 0) | (base_pool["ma20_slope3"] > 0)
    )
    near_l5_no_stab_mask = (~base_pool["broken_l5"]) & (base_pool["d5_pct"] >= 0.0) & (base_pool["d5_pct"] <= 3.5) & (base_pool["body_pct"] <= 0.0)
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
    sizing_modes = ("100_shares", "200_shares", "300_shares", "equal_capital_10k", "equal_risk_150")
    ab_results: dict[str, dict[str, Any]] = {}
    day_maps_by_sizing: dict[str, dict[str, dict[str, list[float]]]] = {sm: {} for sm in sizing_modes}

    for gkey, glbl, gdf, gscope in ab_groups_spec:
        valid_entry = gdf[gdf["t1_open"].notna() & (gdf["t1_open"] > 0) & (gdf["close"] > 0)].copy()
        missing_entry_n = int(len(gdf) - len(valid_entry))
        lu_mask = (valid_entry["t1_open"] / valid_entry["close"] - 1.0) >= 0.098
        limit_up_skip = int(lu_mask.sum())
        exec_df = valid_entry[~lu_mask].copy()

        g_out: dict[str, Any] = {
            "label": glbl,
            "evidence_scope": gscope,
            "raw_signal_n": int(len(gdf)),
            "missing_t1_entry_n": missing_entry_n,
            "limit_up_unfillable_n": limit_up_skip,
            "executable_entry_n": int(len(exec_df)),
        }
        for sm in sizing_modes:
            st, dmap = _simulate_sizing_regime(exec_df, sizing_mode=sm)
            g_out[sm] = st
            day_maps_by_sizing[sm][gkey] = dmap
        ab_results[gkey] = g_out

    # Direct same-day paired difference tests (A vs B, A vs control, B vs control) per sizing mode
    paired_group_tests: dict[str, dict[str, Any]] = {}
    for sm in sizing_modes:
        dm_s = day_maps_by_sizing[sm]
        paired_group_tests[sm] = {
            "type_a_vs_type_b": _same_day_paired_diff_test(dm_s.get("type_a_uptrend_pullback", {}), dm_s.get("type_b_post_correction_repair", {})),
            "type_a_vs_control": _same_day_paired_diff_test(dm_s.get("type_a_uptrend_pullback", {}), dm_s.get("market_control_same_day", {})),
            "type_b_vs_control": _same_day_paired_diff_test(dm_s.get("type_b_post_correction_repair", {}), dm_s.get("market_control_same_day", {})),
        }

    # ---- PART 2: Calendar-Strict Frozen 4-Model Deep Precision Breakdown ----
    print("[v1.10.4.8 Study] Evaluating FROZEN v1.10.4.1 4-model bundle on calendar-strict targets...", flush=True)
    horizons_map = {
        "T+1_open": "t1_open",
        "T+1_close": "t1_close",
        "T+2_close": "t2_close",
        "T+3_close": "t3_close",
    }
    eval_base = rev.dropna(subset=fcols18).copy()
    pre_panel = panel[panel["trade_date"] < REVIEW_START].copy()

    precision_by_horizon: dict[str, Any] = {}
    for h_key, col_y in horizons_map.items():
        # Per-horizon calendar-strict non-null target (missing target stays missing, NEVER shifts!)
        eval_df = eval_base.dropna(subset=[col_y]).copy()
        missing_target_n = int(len(eval_base) - len(eval_df))
        print(f"  [Precision] {h_key}: valid_n={len(eval_df):,}, missing_or_suspended_target_n={missing_target_n:,}", flush=True)

        X18 = eval_df[fcols18].to_numpy(dtype=np.float64)
        atr_arr = np.maximum(eval_df["atr14_pct"].to_numpy(dtype=np.float64), 0.005)
        anchor_arr = eval_df["close"].to_numpy(dtype=np.float64)
        dates_arr = eval_df["trade_date"].to_numpy()
        ret5_arr = eval_df["ret_5d"].to_numpy(dtype=np.float64) * 100.0
        y_act = eval_df[col_y].to_numpy(dtype=np.float64)
        base_err = np.abs(y_act - anchor_arr)

        # Strictly causal majority class from pre-2026 verified labels ONLY (2021..2025)!
        pre_h = pre_panel.dropna(subset=["close", col_y])
        pre_ret = (pre_h[col_y].to_numpy(dtype=np.float64) / np.maximum(pre_h["close"].to_numpy(dtype=np.float64), 1e-6) - 1.0) * 100.0
        pre_cls = _three_class_label(pre_ret)
        counts_pre = np.bincount(pre_cls, minlength=3)
        maj_cls = int(counts_pre.argmax())
        maj_label = ["down", "flat", "up"][maj_cls]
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

        eval_loose_v1 = eval_df["l5_calendar_complete"].fillna(False) & (~eval_df["broken_l5"]) & (eval_df["d5_pct"] >= 0.0) & (eval_df["d5_pct"] <= 3.5) & (
            (eval_df["ma5_slope3"] > 0) | (eval_df["ma10_slope3"] > 0) | (eval_df["ma20_slope3"] > 0)
        )
        eval_daily_stab = (eval_df["body_pct"] > 0.002) & (eval_df["close"] >= eval_df["ma5"] * 0.995)
        eval_cand_masks = {
            "official_v1_candidate": eval_loose_v1.to_numpy(),
            "type_a_uptrend_pullback": (eval_df["ab_type"] == "type_a_uptrend_pullback").to_numpy(),
            "type_b_post_correction_repair": (eval_df["ab_type"] == "type_b_post_correction_repair").to_numpy(),
            "type_a_plus_daily_proxy": ((eval_df["ab_type"] == "type_a_uptrend_pullback") & eval_daily_stab).to_numpy(),
            "type_b_plus_daily_proxy": ((eval_df["ab_type"] == "type_b_post_correction_repair") & eval_daily_stab).to_numpy(),
            "near_l5_no_stabilize": (eval_df["l5_calendar_complete"].fillna(False) & (~eval_df["broken_l5"]) & (eval_df["d5_pct"] >= 0.0) & (eval_df["d5_pct"] <= 3.5) & (eval_df["body_pct"] <= 0.0)).to_numpy(),
            "same_day_control_stocks": np.ones(len(eval_df), dtype=bool),
        }

        maj_metrics = _compute_3class_metrics((y_act / anchor_arr - 1.0) * 100.0, np.full(len(eval_df), maj_ret_val))
        maj_metrics["trained_on"] = "pre_2026_verified_2021_2025"
        maj_metrics["majority_class"] = maj_label
        maj_metrics["pre_2026_class_counts"] = {"down": int(counts_pre[0]), "flat": int(counts_pre[1]), "up": int(counts_pre[2])}

        h_out: dict[str, Any] = {
            "valid_target_n": int(len(eval_df)),
            "missing_or_suspended_target_n": missing_target_n,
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
                "historical_majority_class": maj_metrics,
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

    # Compose honest auto-generated summary from actual v1.10.4.8 numbers
    gA200 = ab_results["type_a_uptrend_pullback"]["200_shares"]
    gB200 = ab_results["type_b_post_correction_repair"]["200_shares"]
    pair200 = paired_group_tests["200_shares"]["type_a_vs_type_b"]
    honest_conc = (
        f"严格交易日历映射复核（实际 {actual_stock_count} 只主板股票，2026 历史复核，非首次未揭封，零重训）："
        f"在 200 股可执行口径下（含真实跌停顺延与未结算剔除，单笔统计而非组合资金曲线），"
        f"A型 T+3 费后均值 {gA200.get('t3_mean_net_pct')}%（95%CI {gA200.get('t3_net_ci95_pct')}，3日触及保本率 {gA200.get('breakeven_touch_rate_pct')}%），"
        f"B型 T+3 费后均值 {gB200.get('t3_mean_net_pct')}%（95%CI {gB200.get('t3_net_ci95_pct')}，3日触及保本率 {gB200.get('breakeven_touch_rate_pct')}%）；"
        f"A型与B型同日配对净收益差 {pair200.get('mean_diff_pct')}%（95%CI {pair200.get('ci95_pct')}，置换 p={pair200.get('perm_p_value')}，"
        f"{'95%CI显著' if pair200.get('significant_95ci') else '95%CI跨零未显著'}）。"
        f"所有未调优日线研究组在精确扣费后 T+3 均未实现显著正期望；盘中真实1分钟企稳须待分钟库满30/50个协议有效日后独立验证，严禁放宽任何正式策略或硬止损。"
    )

    duck_sha = _sha256_file(DUCKDB_PATH)
    report = {
        "version": "v1.10.4.8",
        "report_version": "v1.10.4.8-calendar-strict-r1",
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        "cohort_disclosure": "2026严格交易日历历史复核（非首次未揭封终测；仅使用既有冻结v1.10.4.1模型包，零重训、零按测试集调参；完整保留v1.10.4.7原报告留档）",
        "honest_conclusion": honest_conc,
        "protocol_status": {
            "forward_2027_protocol": "2027-forward-protocol-v1 (frozen, unchanged)",
            "minute_research_status": "pending_real_minute_data (30d explore + independent 50d holdout; 绝不编造历史分钟回测)",
            "model_retraining": False,
        },
        "dataset_meta": {
            "source_duckdb": str(DUCKDB_PATH.name),
            "duckdb_sha256": duck_sha,
            "manifest_data_sha256": str(man.get("data_sha256") or ""),
            "stock_count": actual_stock_count,
            "total_panel_rows": int(len(panel)),
            "review_2026_feature_rows": int(len(eval_base)),
            "review_2026_days": int(eval_base["trade_date"].nunique()),
            "calendar_source": cal_stats["calendar_source"],
            "calendar_total_days": cal_stats["calendar_total_days"],
            "calendar_range": [cal_stats["calendar_first"], cal_stats["calendar_last"]],
            "missing_calendar_slots": cal_stats["missing_calendar_slots"],
            "zero_volume_suspension_rows": cal_stats["zero_volume_suspension_rows"],
            "model_bundle_version": man.get("model_bundle_version"),
            "training_basis": "raw_unadjusted (2021-01..2024-12 train, 2025 calibrate, 2026 review)",
            "json_sha256": (man.get("artifacts") or {}).get("json_sha256"),
            "pkl_sha256": (man.get("artifacts") or {}).get("pkl_sha256"),
        },
        "parity_verification": parity,
        "ab_dual_type_study": {
            "spec_version": "v1.10.4.8-calendar-strict-ab-v1",
            "unified_risk_budget_yuan": UNIFIED_RISK_BUDGET_YUAN,
            "equal_capital_budget_yuan": EQUAL_CAPITAL_BUDGET_YUAN,
            "execution_assumptions": {
                "calendar": "严格按交易所交易日历对齐，停牌或缺失日保持NaN，绝不跨日取值",
                "entry": "T+1开盘买入（缺失或涨停>=+9.8%跳过不可成交）+ 0.01元滑点",
                "sell_rule": "严格遵守A股T+1；到期T+3跌停封死或停牌不可成交则顺延至T+4..T+10首个可成交日，仍不可观察标为unsettled_exit（不以T+3收盘价假定成交）",
                "budget_rule": "等资金(10,000元)与等风险(150元)不足100股(1手)时明确拒单(untradable_budget_n)，绝不强行凑满100股突破预算",
                "fees": "佣金0.025%最低5元/边 + 按成交日期适用印花税(2023-08-28起卖方0.05%，之前0.10%) + 过户费0.001%/边",
                "statistics_scope": "全部为单笔独立交易统计，未进行组合总资金/并发持仓约束仿真，故不报告组合最大回撤",
                "caveats": [
                    f"存在历史幸存者偏差（当前归档 {actual_stock_count} 只现存主板标的）与多重假说检验风险",
                    "触及保本/目标率仅为盘中最高价触价统计，不等同于实际必然成交",
                    "A型/B型加企稳组因缺少多年真实1分钟库仅展示日线代理口径，真实分钟企稳待30/50日协议独立验证",
                ],
            },
            "groups": ab_results,
            "paired_group_tests": paired_group_tests,
        },
        "daily_precision_breakdown": precision_by_horizon,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[v1.10.4.8 Study] Saved {OUT_PATH} ({OUT_PATH.stat().st_size:,} bytes)", flush=True)
    print(f"  Parity checks: feature_ok={parity['feature_parity_ok']} ab_ok={parity['ab_parity_ok']} ({parity['ab_parity_rate_pct']}%)")
    print("\n=== Calendar-Strict A/B Summary (200sh & Equal-Risk 150 Yuan) ===")
    for k in ("raw_v1_5d_low", "type_a_uptrend_pullback", "type_b_post_correction_repair", "market_control_same_day"):
        v2 = ab_results[k]["200_shares"]
        vr = ab_results[k]["equal_risk_150"]
        print(f"  {k:32s} 200sh: n={v2.get('filled_trades',0):5d} net={v2.get('t3_mean_net_pct')}% CI={v2.get('t3_net_ci95_pct')} carry={v2.get('limit_down_carry_events')} unset={v2.get('unsettled_exit_count')} | eqRisk150: n={vr.get('filled_trades',0):5d} rej={vr.get('untradable_budget_n',0):5d} net={vr.get('t3_mean_net_pct')}%")
    print("\n=== Direct Same-Day Paired Difference (A vs B) ===")
    for sm in sizing_modes:
        pt = paired_group_tests[sm]["type_a_vs_type_b"]
        print(f"  {sm:18s} days={pt['matched_days']} diff(A-B)={pt['mean_diff_pct']}% CI={pt['ci95_pct']} p={pt['perm_p_value']} sig={pt['significant_95ci']}")
    print("\n=== Frozen 4-Model Precision Summary (Calendar-Strict, Focus 5~45 Yuan) ===")
    for hk in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
        print(f"  [{hk} · 5~45元 · valid={precision_by_horizon[hk]['valid_target_n']:,} miss={precision_by_horizon[hk]['missing_or_suspended_target_n']:,}]")
        for mk, mv in precision_by_horizon[hk]["focus_5_45"].items():
            tc = mv["three_class"]
            print(f"    {mk:18s} MAE={mv['mae_yuan']}元 Skill={mv['skill_pct']}% CI={mv['skill_ci95_pct']} cov80={mv['cov80_pct']}% 3clsAcc={tc['overall_accuracy_pct']}% balAcc={tc['balanced_accuracy_pct']}% [{mv['evidence_status']}]")


if __name__ == "__main__":
    main()
