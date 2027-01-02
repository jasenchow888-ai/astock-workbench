"""v1.10.6 Real 2021-2026 Historical Backtest & Statistical Validation for Eastern Numerology Quant Lab.

Compares all 7 models (E0..E6) on the real A-share DuckDB daily dataset (/tmp/v1103_quant_data/expanded_daily.duckdb):
  - E0_random_seeded           : fixed-seed random control
  - E1_calendar_control        : weekday + month + solar-term cyclic control
  - E2_meihua_only             : Meihua Yishu pure features (rule_version='shaoyong-time-v1')
  - E3_qimen_only              : Shijia Zhuanpan Chaibu Qimen pure features (rule_version='shijia-zhuanpan-chaibu-v1')
  - E4_eastern_combined        : Meihua + orthogonal Xiantian Bagua (dedup) + Qimen combined
  - E5_financial_quant_baseline: strict causal financial quant baseline
  - E6_fusion_financial_eastern: E5 financial + deduplicated E4 Eastern fusion

Strict Anti-Leakage & Statistical Rigor:
  - Exact exchange trading calendar mapping (derived from sh000001 index trading dates; missing stock dates stay NaN!)
  - Chronological split with 10-trading-day Purge + 5-trading-day Embargo:
      Train: 2021-01-04..2023-12-15 | Calib/Val: 2024-01-08..2024-12-13 | Historical Review Holdout: 2025-01-06..2026-12-31
  - Explicit acknowledgment: 2026 has been previously examined -> labeled 'historical_review_holdout_2025_2026' (NEVER 'unsealed 2027 test').
  - Day-block bootstrap 95% CI (resampling independent trading days) + Holm-Bonferroni multiple-testing correction.
  - Reports ALL positive and negative/null results honestly (zero cherry-picking, zero hiding of failed models).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.preprocessing import StandardScaler

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from backend import eastern_calendar as ecal, eastern_engines as eeng

DUCKDB_PATH = Path("/tmp/v1103_quant_data/expanded_daily.duckdb")
OUT_DIR = REPO / "docs" / "reports" / "v1106"
OUT_JSON = OUT_DIR / "v1106_eastern_backtest_report.json"
OUT_MD = OUT_DIR / "V1106_EASTERN_BACKTEST_REPORT.md"

HORIZONS = (1, 2, 3, 5, 10)
FLAT_THRESH = 0.003  # Symmetric +/-0.30% flat band for 3-class direction


def _build_date_eastern_table(trade_dates: list[str]) -> pd.DataFrame:
    """Compute strictly pre-market (09:15:00 Beijing Time) calendar + Meihua + Bagua + Qimen features per trading day."""
    rows = []
    term_names = [s[0] for s in ecal.SOLAR_TERMS_SPEC]
    for td in trade_dates:
        snap = eeng.compute_all_eastern_charts(f"{td} 09:15:00")
        cal = snap["calendar"]
        wd = int(cal["weekday"])
        m = int(td[5:7])
        term = cal["solar_term"]["current_term"]
        t_idx = term_names.index(term) if term in term_names else 0
        rec = {
            "trade_date": td,
            "cal_wd_sin": math.sin(2 * math.pi * wd / 5.0),
            "cal_wd_cos": math.cos(2 * math.pi * wd / 5.0),
            "cal_m_sin": math.sin(2 * math.pi * m / 12.0),
            "cal_m_cos": math.cos(2 * math.pi * m / 12.0),
            "cal_term_sin": math.sin(2 * math.pi * t_idx / 24.0),
            "cal_term_cos": math.cos(2 * math.pi * t_idx / 24.0),
        }
        rec.update(snap["meihua"]["features"])
        rec.update(snap["bagua"]["orthogonal_features"])
        rec.update(snap["qimen"]["features"])
        rows.append(rec)
    return pd.DataFrame(rows)


def _three_class(r: np.ndarray) -> np.ndarray:
    # 0=down, 1=flat, 2=up
    out = np.ones(len(r), dtype=int)
    out[r > FLAT_THRESH] = 2
    out[r < -FLAT_THRESH] = 0
    return out


def _classification_metrics(y_true: np.ndarray, y_pred: np.ndarray, proba: np.ndarray | None = None) -> dict:
    acc = float(np.mean(y_true == y_pred)) if len(y_true) else 0.0
    per_cls = {}
    recalls = []
    for cid, cname in ((0, "down"), (1, "flat"), (2, "up")):
        tp = int(np.sum((y_true == cid) & (y_pred == cid)))
        fp = int(np.sum((y_true != cid) & (y_pred == cid)))
        fn = int(np.sum((y_true == cid) & (y_pred != cid)))
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        per_cls[cname] = {"precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4), "support": int(tp + fn)}
        recalls.append(rec)
    bal_acc = float(np.mean(recalls))
    brier = None
    if proba is not None and len(y_true) == len(proba):
        onehot = np.zeros((len(y_true), 3), dtype=float)
        onehot[np.arange(len(y_true)), y_true] = 1.0
        brier = round(float(np.mean(np.sum((proba - onehot) ** 2, axis=1))), 5)
    return {
        "direction_acc_pct": round(acc * 100.0, 2),
        "balanced_acc_pct": round(bal_acc * 100.0, 2),
        "per_class": per_cls,
        "brier_score": brier,
    }


def _day_block_skill_ci(
    dates: np.ndarray,
    err_model: np.ndarray,
    err_ref: np.ndarray,
    *,
    n_boot: int = 400,
    seed: int = 20270102,
) -> dict:
    """Day-block bootstrap 95% CI and two-sided empirical p-value for MAE skill = 1 - MAE_model / MAE_ref."""
    df_tmp = pd.DataFrame({"d": dates, "em": err_model, "er": err_ref})
    g = df_tmp.groupby("d", sort=True)[["em", "er"]].mean()
    m_arr = g["em"].to_numpy(dtype=float)
    r_arr = g["er"].to_numpy(dtype=float)
    n_days = len(m_arr)
    if n_days < 5 or float(np.sum(r_arr)) <= 0:
        return {"skill_pct": 0.0, "ci95_low_pct": 0.0, "ci95_high_pct": 0.0, "p_value_two_sided": 1.0, "independent_days": n_days}
    point_skill = (1.0 - float(np.mean(m_arr)) / float(np.mean(r_arr))) * 100.0
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n_days, size=(n_boot, n_days))
    bm = m_arr[idx].mean(axis=1)
    br = r_arr[idx].mean(axis=1)
    bskill = (1.0 - bm / np.maximum(br, 1e-12)) * 100.0
    lo, hi = np.percentile(bskill, [2.5, 97.5])
    # Two-sided empirical bootstrap p-value against null skill == 0
    p_pos = float(np.mean(bskill <= 0.0))
    p_neg = float(np.mean(bskill >= 0.0))
    p_val = min(1.0, 2.0 * min(p_pos, p_neg))
    return {
        "skill_pct": round(point_skill, 4),
        "ci95_low_pct": round(float(lo), 4),
        "ci95_high_pct": round(float(hi), 4),
        "p_value_two_sided": round(p_val, 5),
        "independent_days": n_days,
    }


def _holm_bonferroni(pvals: list[float]) -> list[float]:
    m = len(pvals)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: pvals[i])
    adj = [1.0] * m
    running_max = 0.0
    for rank, orig_i in enumerate(order):
        val = min(1.0, pvals[orig_i] * (m - rank))
        running_max = max(running_max, val)
        adj[orig_i] = round(running_max, 5)
    return adj


def main() -> None:
    t0 = time.perf_counter()
    con = duckdb.connect(str(DUCKDB_PATH), read_only=True)

    # 1. Exact exchange trading calendar from sh000001
    cal_df = con.execute(
        "SELECT DISTINCT trade_date FROM daily_bars WHERE symbol='sh000001' AND trade_date >= '2020-10-09' ORDER BY trade_date"
    ).df()
    cal_dates = [str(d)[:10] for d in cal_df["trade_date"].tolist()]
    date_to_idx = {d: i for i, d in enumerate(cal_dates)}
    cal_map_next = {
        h: {cal_dates[i]: cal_dates[i + h] for i in range(len(cal_dates) - h)}
        for h in HORIZONS
    }

    # 2. Load real stock bars (exclude index symbols sh000001/sz399001 from cross-section; keep sh000001 separately)
    df_all = con.execute(
        """SELECT symbol, trade_date, open, high, low, close, volume
           FROM daily_bars
           WHERE trade_date >= '2020-10-09' AND trade_date <= '2026-12-31'
           ORDER BY symbol, trade_date"""
    ).df()
    con.close()

    df_all["trade_date"] = df_all["trade_date"].astype(str).str.slice(0, 10)
    idx_df = df_all[df_all["symbol"] == "sh000001"].copy().sort_values("trade_date")
    idx_df["mkt_ret20"] = idx_df["close"].pct_change(20)
    idx_df["mkt_regime"] = np.where(idx_df["mkt_ret20"] > 0.03, "bull", np.where(idx_df["mkt_ret20"] < -0.03, "bear", "sideways"))
    mkt_regime_map = dict(zip(idx_df["trade_date"], idx_df["mkt_regime"]))

    # Filter to A-share stocks (exclude indices)
    stocks_df = df_all[~df_all["symbol"].isin(["sh000001", "sz399001", "sh000300", "sh000852", "sz399006"])].copy()
    n_stocks = int(stocks_df["symbol"].nunique())

    # 3. Compute causal financial features per stock (strictly <= trade_date!) + exact calendar target mapping
    stocks_df = stocks_df.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
    g = stocks_df.groupby("symbol", sort=False)
    stocks_df["prev_close"] = g["close"].shift(1)
    stocks_df["ret_1d"] = stocks_df["close"] / stocks_df["prev_close"] - 1.0
    stocks_df["ret_5d"] = stocks_df["close"] / g["close"].shift(5) - 1.0
    stocks_df["ret_20d"] = stocks_df["close"] / g["close"].shift(20) - 1.0
    stocks_df["ma20"] = g["close"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    stocks_df["ma20_gap"] = stocks_df["close"] / stocks_df["ma20"] - 1.0
    tr = np.maximum(
        stocks_df["high"] - stocks_df["low"],
        np.maximum((stocks_df["high"] - stocks_df["prev_close"]).abs(), (stocks_df["low"] - stocks_df["prev_close"]).abs()),
    )
    stocks_df["tr"] = tr
    stocks_df["atr14"] = stocks_df.groupby("symbol", sort=False)["tr"].transform(lambda s: s.rolling(14, min_periods=14).mean())
    stocks_df["atr14_pct"] = stocks_df["atr14"] / np.maximum(stocks_df["close"], 0.01)
    stocks_df["vol_ma5"] = g["volume"].transform(lambda s: s.rolling(5, min_periods=5).mean())
    stocks_df["vol_ratio5"] = np.clip(stocks_df["volume"] / np.maximum(stocks_df["vol_ma5"], 1.0), 0.1, 10.0)
    stocks_df["l5_prior"] = g["low"].transform(lambda s: s.shift(1).rolling(5, min_periods=5).min())
    stocks_df["pos_l5_pct"] = (stocks_df["close"] / np.maximum(stocks_df["l5_prior"], 0.01) - 1.0)
    stocks_df["is_near_l5"] = (stocks_df["pos_l5_pct"] >= 0.0) & (stocks_df["pos_l5_pct"] <= 0.03)

    # Exact calendar-mapped future targets (NEVER shift(-k) across missing/suspended dates!)
    lookup_close = stocks_df.set_index(["symbol", "trade_date"])[["open", "high", "low", "close"]]
    for h in HORIZONS:
        td_col = f"target_date_t{h}"
        stocks_df[td_col] = stocks_df["trade_date"].map(cal_map_next[h])
        mi = pd.MultiIndex.from_arrays([stocks_df["symbol"], stocks_df[td_col]])
        fut_close = lookup_close["close"].reindex(mi).to_numpy()
        stocks_df[f"fut_close_t{h}"] = fut_close
        stocks_df[f"y_ret_t{h}"] = fut_close / stocks_df["close"].to_numpy() - 1.0
        if h == 1:
            stocks_df["fut_open_t1"] = lookup_close["open"].reindex(mi).to_numpy()
            stocks_df["fut_high_t1"] = lookup_close["high"].reindex(mi).to_numpy()
            stocks_df["fut_low_t1"] = lookup_close["low"].reindex(mi).to_numpy()

    # Keep 2021-01-01..2026-12-31 with valid causal features
    fin_cols = ["ret_1d", "ret_5d", "ret_20d", "ma20_gap", "atr14_pct", "vol_ratio5", "pos_l5_pct"]
    panel = stocks_df[(stocks_df["trade_date"] >= "2021-01-01") & (stocks_df["trade_date"] <= "2026-12-31")].copy()
    panel = panel.dropna(subset=fin_cols + ["close"]).reset_index(drop=True)
    panel["mkt_regime"] = panel["trade_date"].map(mkt_regime_map).fillna("sideways")

    # 4. Pre-compute deterministic Eastern features for every unique trading day (only ~1,455 days -> fast!)
    unique_dates = sorted(panel["trade_date"].unique().tolist())
    eastern_df = _build_date_eastern_table(unique_dates)
    panel = panel.merge(eastern_df, on="trade_date", how="left")

    cal_cols = ["cal_wd_sin", "cal_wd_cos", "cal_m_sin", "cal_m_cos", "cal_term_sin", "cal_term_cos"]
    mh_cols = [c for c in eastern_df.columns if c.startswith("mh_")]
    bg_cols = [c for c in eastern_df.columns if c.startswith("bg_")]
    qm_cols = [c for c in eastern_df.columns if c.startswith("qm_")]
    e4_cols = mh_cols + bg_cols + qm_cols  # Strictly deduplicated (bg_cols are orthogonal_features ONLY!)
    e6_cols = fin_cols + e4_cols

    model_feature_sets = {
        "E0_random_seeded": [],
        "E1_calendar_control": cal_cols,
        "E2_meihua_only": mh_cols,
        "E3_qimen_only": qm_cols,
        "E4_eastern_combined": e4_cols,
        "E5_financial_quant_baseline": fin_cols,
        "E6_fusion_financial_eastern": e6_cols,
    }

    # Strict Purge+Embargo boundaries (ensures ALL target_date_t10 mature inside each split!)
    train_mask_base = (panel["trade_date"] >= "2021-01-01") & (panel["trade_date"] <= "2023-12-15")
    val_mask_base = (panel["trade_date"] >= "2024-01-08") & (panel["trade_date"] <= "2024-12-13")
    test_mask_base = (panel["trade_date"] >= "2025-01-06") & (panel["trade_date"] <= "2026-12-31")

    horizon_results = {}
    all_raw_pvals: list[tuple[str, int, str, float]] = []  # (model_id, h, ref_name, pval)

    # Also compute price-tier & regime & L5 breakdowns on T+1 holdout
    t1_breakdowns: dict[str, dict] = {}

    for h in HORIZONS:
        y_col = f"y_ret_t{h}"
        td_col = f"target_date_t{h}"
        valid_h = panel[y_col].notna() & panel[td_col].notna()
        # Enforce target maturity inside split boundary (ZERO cross-split target leakage!)
        tr_df = panel[train_mask_base & valid_h & (panel[td_col] <= "2023-12-29")].copy()
        va_df = panel[val_mask_base & valid_h & (panel[td_col] <= "2024-12-31")].copy()
        te_df = panel[test_mask_base & valid_h & (panel[td_col] <= "2026-12-31")].copy()

        # Clip extreme outlier returns in training fit only (NEVER drop test samples!)
        y_tr_reg = np.clip(tr_df[y_col].to_numpy(dtype=float), -0.30, 0.30)
        y_va_reg = va_df[y_col].to_numpy(dtype=float)
        y_te_reg = te_df[y_col].to_numpy(dtype=float)
        y_tr_cls = _three_class(tr_df[y_col].to_numpy(dtype=float))
        y_te_cls = _three_class(y_te_reg)

        close_te = te_df["close"].to_numpy(dtype=float)
        actual_te = te_df[f"fut_close_t{h}"].to_numpy(dtype=float)
        close_va = va_df["close"].to_numpy(dtype=float)
        actual_va = va_df[f"fut_close_t{h}"].to_numpy(dtype=float)
        dates_te = te_df["trade_date"].to_numpy()
        indep_test_days = int(te_df["trade_date"].nunique())

        # Naive persistence (0% return) & E5 reference errors for skill computation
        naive_err_yuan = np.abs(actual_te - close_te)
        model_preds_err: dict[str, np.ndarray] = {}
        model_preds_price: dict[str, np.ndarray] = {}
        model_preds_cls: dict[str, np.ndarray] = {}
        h_models: dict[str, dict] = {}

        # Subsample training rows deterministically if huge for LogisticRegression speed (keep Ridge on 100% rows!)
        rng_sub = np.random.default_rng(42 + h)
        cls_sub_idx = rng_sub.choice(len(tr_df), size=min(80000, len(tr_df)), replace=False)

        for mid, cols in model_feature_sets.items():
            if mid == "E0_random_seeded":
                rng_e0 = np.random.default_rng(20270100 + h)
                sigma_te = np.clip(te_df["atr14_pct"].to_numpy(dtype=float) * 0.6, 0.005, 0.06)
                pred_ret_te = rng_e0.normal(0.0, sigma_te * math.sqrt(h) * 0.25)
                pred_ret_va = np.zeros(len(va_df), dtype=float)
                proba_te = np.full((len(te_df), 3), 1.0 / 3.0)
                pred_cls_te = rng_e0.integers(0, 3, size=len(te_df))
            else:
                scaler = StandardScaler()
                X_tr = scaler.fit_transform(tr_df[cols].to_numpy(dtype=float))
                X_va = scaler.transform(va_df[cols].to_numpy(dtype=float))
                X_te = scaler.transform(te_df[cols].to_numpy(dtype=float))

                reg = Ridge(alpha=100.0)
                reg.fit(X_tr, y_tr_reg)
                pred_ret_va = np.clip(reg.predict(X_va), -0.25, 0.25)
                pred_ret_te = np.clip(reg.predict(X_te), -0.25, 0.25)

                clf = LogisticRegression(C=0.2, max_iter=200)
                clf.fit(X_tr[cls_sub_idx], y_tr_cls[cls_sub_idx])
                proba_te = clf.predict_proba(X_te)
                pred_cls_te = clf.predict(X_te)

            pred_p_va = close_va * (1.0 + pred_ret_va)
            pred_p_te = close_te * (1.0 + pred_ret_te)

            # Conformal 80% interval calibrated STRICTLY on Val/Calib set (normalized by atr14_pct)
            scale_va = np.maximum(close_va * va_df["atr14_pct"].to_numpy(dtype=float) * math.sqrt(h), 0.02)
            scale_te = np.maximum(close_te * te_df["atr14_pct"].to_numpy(dtype=float) * math.sqrt(h), 0.02)
            q80 = float(np.quantile(np.abs(actual_va - pred_p_va) / scale_va, 0.80))
            half_w_te = q80 * scale_te
            in_80 = (actual_te >= (pred_p_te - half_w_te)) & (actual_te <= (pred_p_te + half_w_te))
            width_pct = float(np.mean((2.0 * half_w_te) / np.maximum(close_te, 0.01)) * 100.0)

            abs_err = np.abs(actual_te - pred_p_te)
            rel_err = abs_err / np.maximum(actual_te, 0.01)
            cls_m = _classification_metrics(y_te_cls, pred_cls_te, proba_te)

            model_preds_err[mid] = abs_err
            model_preds_price[mid] = pred_p_te
            model_preds_cls[mid] = pred_cls_te

            # High/low price error reference on T+1 using calibrated atr14 range around pred_p_te
            hl_mae = None
            if h == 1:
                act_hi = te_df["fut_high_t1"].to_numpy(dtype=float)
                act_lo = te_df["fut_low_t1"].to_numpy(dtype=float)
                hi_scale = float(np.median((va_df["fut_high_t1"] - close_va) / np.maximum(va_df["atr14"], 0.01)))
                lo_scale = float(np.median((close_va - va_df["fut_low_t1"]) / np.maximum(va_df["atr14"], 0.01)))
                pred_hi = np.maximum(pred_p_te, close_te + hi_scale * te_df["atr14"].to_numpy(dtype=float))
                pred_lo = np.minimum(pred_p_te, close_te - lo_scale * te_df["atr14"].to_numpy(dtype=float))
                hl_mae = {
                    "high_mae_yuan": round(float(np.mean(np.abs(act_hi - pred_hi))), 4),
                    "low_mae_yuan": round(float(np.mean(np.abs(act_lo - pred_lo))), 4),
                }

            h_models[mid] = {
                "n_train": int(len(tr_df)),
                "n_val": int(len(va_df)),
                "n_test": int(len(te_df)),
                "independent_test_days": indep_test_days,
                "coverage_rate_pct": round(len(te_df) / max(1, int(test_mask_base.sum())) * 100.0, 2),
                "mae_yuan": round(float(np.mean(abs_err)), 4),
                "rmse_yuan": round(float(math.sqrt(np.mean(abs_err ** 2))), 4),
                "rel_mae_pct": round(float(np.mean(rel_err) * 100.0), 3),
                "hit_001_pct": round(float(np.mean(abs_err <= 0.01) * 100.0), 2),
                "hit_005_pct": round(float(np.mean(abs_err <= 0.05) * 100.0), 2),
                "hit_010_pct": round(float(np.mean(abs_err <= 0.10) * 100.0), 2),
                "interval80_coverage_pct": round(float(np.mean(in_80) * 100.0), 2),
                "interval80_mean_width_pct": round(width_pct, 2),
                "hl_price_error": hl_mae,
                **cls_m,
            }

        # Paired day-block skill comparisons vs Naive, E0, E1, and E5!
        e5_err = model_preds_err["E5_financial_quant_baseline"]
        e1_err = model_preds_err["E1_calendar_control"]
        for mid in model_feature_sets:
            sk_naive = _day_block_skill_ci(dates_te, model_preds_err[mid], naive_err_yuan, seed=1000 + h)
            sk_e5 = _day_block_skill_ci(dates_te, model_preds_err[mid], e5_err, seed=2000 + h)
            sk_e1 = _day_block_skill_ci(dates_te, model_preds_err[mid], e1_err, seed=3000 + h)
            h_models[mid]["skill_vs_naive"] = sk_naive
            h_models[mid]["skill_vs_e5_financial"] = sk_e5
            h_models[mid]["skill_vs_e1_calendar"] = sk_e1
            if mid != "E5_financial_quant_baseline":
                all_raw_pvals.append((mid, h, "vs_e5", sk_e5["p_value_two_sided"]))

        horizon_results[f"T+{h}"] = {
            "horizon_days": h,
            "n_test_samples": int(len(te_df)),
            "independent_test_days": indep_test_days,
            "naive_mae_yuan": round(float(np.mean(naive_err_yuan)), 4),
            "models": h_models,
        }

        # Detailed T+1 breakdowns (price tier, market regime, 5-day-low subset)
        if h == 1:
            tiers = [
                ("<5元", close_te < 5.0),
                ("5~10元", (close_te >= 5.0) & (close_te < 10.0)),
                ("10~20元", (close_te >= 10.0) & (close_te < 20.0)),
                ("20~45元", (close_te >= 20.0) & (close_te < 45.0)),
                (">=45元", close_te >= 45.0),
            ]
            t1_breakdowns["by_price_tier"] = {}
            for label, msk in tiers:
                if int(np.sum(msk)) < 20:
                    continue
                t1_breakdowns["by_price_tier"][label] = {
                    "n": int(np.sum(msk)),
                    "E4_mae": round(float(np.mean(model_preds_err["E4_eastern_combined"][msk])), 4),
                    "E5_mae": round(float(np.mean(model_preds_err["E5_financial_quant_baseline"][msk])), 4),
                    "E6_mae": round(float(np.mean(model_preds_err["E6_fusion_financial_eastern"][msk])), 4),
                    "E6_dir_acc_pct": round(float(np.mean(model_preds_cls["E6_fusion_financial_eastern"][msk] == y_te_cls[msk]) * 100.0), 2),
                }
            t1_breakdowns["by_market_regime"] = {}
            reg_arr = te_df["mkt_regime"].to_numpy()
            for reg_name in ("bull", "sideways", "bear"):
                msk = (reg_arr == reg_name)
                if int(np.sum(msk)) < 20:
                    continue
                t1_breakdowns["by_market_regime"][reg_name] = {
                    "n": int(np.sum(msk)),
                    "E4_mae": round(float(np.mean(model_preds_err["E4_eastern_combined"][msk])), 4),
                    "E5_mae": round(float(np.mean(model_preds_err["E5_financial_quant_baseline"][msk])), 4),
                    "E6_mae": round(float(np.mean(model_preds_err["E6_fusion_financial_eastern"][msk])), 4),
                }
            l5_msk = te_df["is_near_l5"].to_numpy(dtype=bool)
            t1_breakdowns["five_day_low_subset"] = {
                "n_near_l5": int(np.sum(l5_msk)),
                "n_other": int(np.sum(~l5_msk)),
                "near_l5_E4_mae": round(float(np.mean(model_preds_err["E4_eastern_combined"][l5_msk])), 4) if np.any(l5_msk) else None,
                "near_l5_E5_mae": round(float(np.mean(model_preds_err["E5_financial_quant_baseline"][l5_msk])), 4) if np.any(l5_msk) else None,
                "near_l5_E6_mae": round(float(np.mean(model_preds_err["E6_fusion_financial_eastern"][l5_msk])), 4) if np.any(l5_msk) else None,
            }

    # Holm-Bonferroni multiple-testing correction across all model x horizon comparisons vs E5
    adj_pvals = _holm_bonferroni([x[3] for x in all_raw_pvals])
    mt_table = []
    any_eastern_beats_e5_sig = False
    for (mid, h, ref_name, raw_p), adj_p in zip(all_raw_pvals, adj_pvals):
        sk = horizon_results[f"T+{h}"]["models"][mid]["skill_vs_e5_financial"]
        sig_better = bool(sk["skill_pct"] > 0 and sk["ci95_low_pct"] > 0 and adj_p < 0.05)
        if mid in ("E2_meihua_only", "E3_qimen_only", "E4_eastern_combined", "E6_fusion_financial_eastern") and sig_better:
            any_eastern_beats_e5_sig = True
        horizon_results[f"T+{h}"]["models"][mid]["skill_vs_e5_financial"]["holm_bonferroni_p"] = adj_p
        horizon_results[f"T+{h}"]["models"][mid]["skill_vs_e5_financial"]["significant_beat_e5"] = sig_better
        mt_table.append({
            "model_id": mid, "horizon": f"T+{h}", "skill_vs_e5_pct": sk["skill_pct"],
            "ci95": [sk["ci95_low_pct"], sk["ci95_high_pct"]],
            "raw_p": raw_p, "holm_bonferroni_p": adj_p, "significant_beat_e5": sig_better,
        })

    t1_e4 = horizon_results["T+1"]["models"]["E4_eastern_combined"]
    t1_e5 = horizon_results["T+1"]["models"]["E5_financial_quant_baseline"]
    t1_e6 = horizon_results["T+1"]["models"]["E6_fusion_financial_eastern"]

    if any_eastern_beats_e5_sig:
        headline = (
            f"2025-2026 历史复核留出集（{horizon_results['T+1']['independent_test_days']}个独立交易日，{n_stocks}只主板股）显示："
            f"部分周期出现经 Holm-Bonferroni 校正的边际差异，但仍须经 2027 年至少100个真实交易日独立前向验证，暂不具备正式联动资格。"
        )
    else:
        headline = (
            f"2025-2026 历史复核留出集（{horizon_results['T+1']['independent_test_days']}个独立交易日，{n_stocks}只主板股）实证结论："
            f"T+1 阶段 E4 纯象数 MAE={t1_e4['mae_yuan']}元、E5 纯金融基准 MAE={t1_e5['mae_yuan']}元、E6 融合 MAE={t1_e6['mae_yuan']}元（相对 E5 Skill={t1_e6['skill_vs_e5_financial']['skill_pct']:+.3f}%）；"
            f"经按日分块自助法与 Holm-Bonferroni 多重检验校正后，尚未发现东方象数或融合模型在任何周期持续显著战胜纯金融基准 E5，正式交易联动继续严格锁闭。"
        )

    report = {
        "report_version": "v1.10.6-eastern-backtest-v1",
        "generated_at_bj": ecal.to_bj().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "dataset": {
            "source_db": str(DUCKDB_PATH),
            "stock_count": n_stocks,
            "total_panel_rows": int(len(panel)),
            "date_range": [unique_dates[0], unique_dates[-1]],
            "minute_history_status": "historical_minute_insufficient_honestly_reported",
            "minute_history_note": "本地尚未拥有多年授权历史1分钟库，本次 2021-2026 实证基于真实日线数据库；分钟高低点时间误差与5/15/30分钟命中率将在 2027 真实交易日分钟归档中前向核验，绝不编造历史分钟数据。",
        },
        "split_protocol": {
            "train": "2021-01-01 .. 2023-12-15 (target_date <= 2023-12-29)",
            "calib_val": "2024-01-08 .. 2024-12-13 (target_date <= 2024-12-31)",
            "holdout_label": "historical_review_holdout_2025_2026 (2025-01-06 .. 2026-12-31; 2026已复核过，不冒充全新未揭封2027终测)",
            "purge_days": 10,
            "embargo_days": 5,
            "flat_band_pct": FLAT_THRESH * 100.0,
            "calendar_alignment": "exact_sh000001_exchange_calendar_no_shift_skip",
        },
        "engine_versions": {
            "calendar": ecal.GANZHI_RULE_VERSION,
            "solar_terms": ecal.SOLAR_TERM_ALGO_VERSION,
            "meihua": eeng.MEIHUA_RULE_VERSION,
            "bagua": eeng.BAGUA_RULE_VERSION,
            "qimen": eeng.QIMEN_RULE_VERSION,
        },
        "any_eastern_significantly_beats_e5": any_eastern_beats_e5_sig,
        "headline_conclusion": headline,
        "horizons": horizon_results,
        "t1_breakdowns": t1_breakdowns,
        "multiple_testing_holm_bonferroni": mt_table,
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Write concise human-readable Markdown report
    md_lines = [
        "# v1.10.6 东方象数量化实验室 · 2021–2026 真实历史回测与多重检验实证报告",
        "",
        f"> **核心实证结论（如实汇报，绝不美化）**：{headline}",
        "",
        f"- **样本范围**：{n_stocks} 只主板股，{len(panel):,} 条真实日线（{unique_dates[0]} ～ {unique_dates[-1]}），严格按 `sh000001` 交易所日历映射目标日。",
        f"- **防泄漏切分**：Train `2021-01-01..2023-12-15` ｜ Calib/Val `2024-01-08..2024-12-13` ｜ 历史复核留出集 `2025-01-06..2026-12-31`（10日 Purge + 5日 Embargo；2026 已复核，不冒充 2027 终测）。",
        "- **分钟历史诚实声明**：本地暂无多年授权 1 分钟历史库，不伪造分钟行情；分钟时间误差与 5/15/30m 命中率随 2027 实盘前向积累核验。",
        "",
        "## 一、T+1 历史复核留出集 7 模型横向对照（E0–E6）",
        "",
        "| 模型 | MAE(元) | RMSE(元) | 相对MAE% | 0.05/0.10元命中% | 方向总准% | 均衡准% | Brier | 80%区间覆盖%(均宽%) | 相对E5 Skill% [95%CI] | Holm校正p | 显著优于E5? |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for mid in model_feature_sets:
        m = horizon_results["T+1"]["models"][mid]
        sk = m["skill_vs_e5_financial"]
        hb_p = sk.get("holm_bonferroni_p", "-")
        sig_s = "是" if sk.get("significant_beat_e5") else "否"
        md_lines.append(
            f"| {mid} | {m['mae_yuan']:.4f} | {m['rmse_yuan']:.4f} | {m['rel_mae_pct']:.3f}% | "
            f"{m['hit_005_pct']:.1f}/{m['hit_010_pct']:.1f}% | {m['direction_acc_pct']:.2f}% | "
            f"{m['balanced_acc_pct']:.2f}% | {m['brier_score']} | "
            f"{m['interval80_coverage_pct']:.1f}% ({m['interval80_mean_width_pct']:.2f}%) | "
            f"{sk['skill_pct']:+.3f}% [{sk['ci95_low_pct']:+.3f}, {sk['ci95_high_pct']:+.3f}] | {hb_p} | {sig_s} |"
        )
    md_lines += [
        "",
        "## 二、多周期汇总（T+1 / T+2 / T+3 / T+5 / T+10）E4 vs E5 vs E6",
        "",
        "| 周期 | 独立交易日 | 样本数 | 现价基准MAE | E4纯象数MAE | E5纯金融MAE | E6融合MAE | E6相对E5 Skill% | Holm校正p |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for h in HORIZONS:
        hr = horizon_results[f"T+{h}"]
        m4, m5, m6 = hr["models"]["E4_eastern_combined"], hr["models"]["E5_financial_quant_baseline"], hr["models"]["E6_fusion_financial_eastern"]
        sk6 = m6["skill_vs_e5_financial"]
        md_lines.append(
            f"| T+{h} | {hr['independent_test_days']} | {hr['n_test_samples']:,} | {hr['naive_mae_yuan']:.4f} | "
            f"{m4['mae_yuan']:.4f} | {m5['mae_yuan']:.4f} | {m6['mae_yuan']:.4f} | {sk6['skill_pct']:+.3f}% | {sk6.get('holm_bonferroni_p', '-')} |"
        )
    OUT_MD.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"BACKTEST_DONE in {report['elapsed_sec']}s -> {OUT_JSON}")
    print("HEADLINE:", headline)


if __name__ == "__main__":
    main()
