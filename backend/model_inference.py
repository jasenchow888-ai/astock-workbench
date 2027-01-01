"""v1.10.4 Verified Model Inference, Parallel Frozen Tracking, and Live Leaderboard.

Bridges offline leak-free quantitative research (docs/reports/v1104/models/) into the live
workbench WITHOUT ever allowing unverified models to relax hard stops, T+1, or cash limits:
- Loads `manifest.json` + pure-Python `v1104_ridge_and_bands.json` (zero extra deps required)
  AND optional `v1104_daily_models.pkl` (LightGBM / Quantile GBR when lightgbm+sklearn installed).
- Runs `naive_persistence` (baseline) and candidate models (`ridge`, plus `quantile_gbr`/`lightgbm`
  when available) in parallel on strictly completed daily bars.
- Freezes predictions immutably into SQLite `daily_model_predictions` (`INSERT OR IGNORE`,
  NEVER overwriting an existing frozen prediction!).
- Auto-verifies matured predictions against real completed daily bars & computes a live
  model leaderboard with explicit lifecycle states (`baseline` / `experimental` / `candidate` / `demoted`).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import pickle
from typing import Any

from . import db, ledger

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_DIR = BASE_DIR / "docs" / "reports" / "v1104" / "models"

_CACHE: dict[str, Any] = {"dir": None, "manifest": None, "json_weights": None, "pkl_bundle": None, "pkl_error": ""}


def ensure_schema(conn=None) -> None:
    sql = """
    CREATE TABLE IF NOT EXISTS daily_model_predictions (
        code TEXT NOT NULL,
        signal_date TEXT NOT NULL,
        horizon TEXT NOT NULL,
        target_date TEXT NOT NULL,
        model_name TEXT NOT NULL,
        bundle_version TEXT NOT NULL,
        feature_version TEXT NOT NULL,
        data_sha256 TEXT NOT NULL DEFAULT '',
        ref_price REAL NOT NULL,
        pred_price REAL NOT NULL,
        pred_low80 REAL NOT NULL,
        pred_high80 REAL NOT NULL,
        pred_low90 REAL NOT NULL,
        pred_high90 REAL NOT NULL,
        model_status TEXT NOT NULL DEFAULT 'experimental',
        frozen_at TEXT NOT NULL,
        actual_price REAL,
        abs_error REAL,
        in_80 INTEGER,
        in_90 INTEGER,
        verified_at TEXT,
        PRIMARY KEY (code, signal_date, horizon, model_name, bundle_version)
    )
    """
    if conn is not None:
        conn.execute(sql)
        return
    with db.get_conn() as c:
        c.execute(sql)


def load_model_bundle(model_dir: Path | None = None) -> dict[str, Any]:
    """Load verified model manifest + pure-JSON weights + optional LightGBM/GBR pickle."""
    mdir = Path(model_dir or DEFAULT_MODEL_DIR)
    if _CACHE["dir"] == str(mdir) and _CACHE["manifest"] is not None:
        return dict(_CACHE)

    manifest_path = mdir / "manifest.json"
    if not manifest_path.is_file():
        return {"available": False, "reason": "尚未导出已验证模型包", "dir": str(mdir)}

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    jw_path = mdir / manifest.get("json_weights_file", "v1104_ridge_and_bands.json")
    json_weights = json.loads(jw_path.read_text(encoding="utf-8")) if jw_path.is_file() else None

    pkl_bundle = None
    pkl_error = ""
    pkl_path = mdir / manifest.get("pkl_file", "v1104_daily_models.pkl")
    if pkl_path.is_file():
        actual_sha = hashlib.sha256(pkl_path.read_bytes()).hexdigest()
        expected_sha = str(manifest.get("pkl_sha256") or "")
        if expected_sha and actual_sha != expected_sha:
            pkl_error = "模型二进制哈希校验不匹配，拒绝加载"
        else:
            try:
                with pkl_path.open("rb") as f:
                    pkl_bundle = pickle.load(f)
            except Exception as exc:
                pkl_error = f"可选高级树模型未在当前 Python 环境激活（{type(exc).__name__}），已自动回退纯 Python Ridge/基准模型"

    loaded = {
        "available": True,
        "dir": str(mdir),
        "manifest": manifest,
        "json_weights": json_weights,
        "pkl_bundle": pkl_bundle,
        "pkl_error": pkl_error,
        "active_models": (
            ["naive_persistence", "ridge", "quantile_gbr", "lightgbm"]
            if pkl_bundle is not None
            else ["naive_persistence", "ridge"]
        ),
    }
    _CACHE.update(loaded)
    return dict(loaded)


def extract_causal_daily_features(
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    mkt_up_ratio: float | None = None,
) -> dict[str, Any]:
    """Compute the exact 18 causal daily features matching `v1104-causal-daily-18f` strictly on completed bars <= as_of_date."""
    clean = []
    for b in stock_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d or (as_of_date and d > as_of_date):
            continue
        try:
            o, h, l, c = (float(b[k]) for k in ("open", "high", "low", "close"))
            v = max(1.0, float(b.get("volume") or 0.0))
        except (TypeError, ValueError, KeyError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c)):
            continue
        clean.append({"date": d, "open": o, "high": h, "low": l, "close": c, "volume": v})
    clean.sort(key=lambda x: x["date"])
    if len(clean) < 62:
        return {"ok": False, "reason": f"已完成历史日线不足({len(clean)}/62)"}

    c = [b["close"] for b in clean]
    o = [b["open"] for b in clean]
    h = [b["high"] for b in clean]
    l = [b["low"] for b in clean]
    v = [b["volume"] for b in clean]
    p = c[-1]
    sig_date = clean[-1]["date"]

    ma5 = sum(c[-5:]) / 5.0
    ma10 = sum(c[-10:]) / 10.0
    ma20 = sum(c[-20:]) / 20.0
    ma60 = sum(c[-60:]) / 60.0
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(len(clean) - 14, len(clean))]
    atr14 = sum(trs) / 14.0
    v5 = sum(v[-5:]) / 5.0
    v20 = sum(v[-20:]) / 20.0
    hh20 = max(h[-20:])
    ll20 = min(l[-20:])

    # Index features strictly <= sig_date
    idx_ret_1d, idx_ret_5d, idx_ma20_gap = 0.0, 0.0, 0.0
    idx_used = False
    if index_bars:
        ic = [float(b["close"]) for b in index_bars if str(b.get("date") or "")[:10] <= sig_date and float(b.get("close") or 0) > 0]
        if len(ic) >= 21:
            idx_used = True
            idx_ret_1d = math.log(ic[-1] / ic[-2])
            idx_ret_5d = math.log(ic[-1] / ic[-6])
            idx_ma20_gap = math.log(ic[-1] / (sum(ic[-20:]) / 20.0))

    breadth = float(mkt_up_ratio) if (mkt_up_ratio is not None and 0.0 <= float(mkt_up_ratio) <= 1.0) else 0.50

    vec = [
        math.log(p / c[-2]),
        math.log(p / c[-4]),
        math.log(p / c[-6]),
        math.log(p / c[-11]),
        math.log(p / c[-21]),
        math.log(p / ma5),
        math.log(p / ma10),
        math.log(p / ma20),
        math.log(p / ma60),
        atr14 / p,
        math.log(v5 / max(v20, 1.0)),
        (p - o[-1]) / p,
        (h[-1] - l[-1]) / p,
        (p - ll20) / max(hh20 - ll20, 0.01),
        idx_ret_1d,
        idx_ret_5d,
        idx_ma20_gap,
        breadth,
    ]
    return {
        "ok": True,
        "signal_date": sig_date,
        "ref_close": round(p, 2),
        "vector": vec,
        "index_features_used": idx_used,
        "breadth_known": mkt_up_ratio is not None,
    }


def predict_parallel_t1_t3(
    code: str,
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    ref_price_override: float | None = None,
    anchor_trading_day: str | None = None,
    model_dir: Path | None = None,
    persist_frozen: bool = True,
) -> dict[str, Any]:
    """Run baseline (`naive_persistence`) + re-verified candidate models in parallel for future T+1/T+2/T+3.

    Strictly aligns target dates to future trading days AFTER `anchor_trading_day` (default: signal_date)
    so intraday T+1 NEVER points to today!
    """
    bundle = load_model_bundle(model_dir)
    if not bundle.get("available"):
        return {"ok": False, "reason": bundle.get("reason", "模型未就绪"), "models": {}}

    feat = extract_causal_daily_features(stock_bars, index_bars=index_bars, as_of_date=as_of_date)
    if not feat.get("ok"):
        return {"ok": False, "reason": feat.get("reason"), "models": {}}

    manifest = bundle["manifest"]
    jw = bundle.get("json_weights") or {}
    pkl = bundle.get("pkl_bundle")
    sig_date = feat["signal_date"]
    anchor_day = anchor_trading_day or sig_date
    p0 = float(ref_price_override) if (ref_price_override and float(ref_price_override) > 0) else feat["ref_close"]
    x_raw = feat["vector"]

    # Map exact future trading days strictly AFTER anchor_day!
    future_dates = {}
    cursor = anchor_day
    for h_num in (1, 2, 3):
        cursor = ledger.next_day(cursor) if cursor and ledger.trading(cursor) else None
        future_dates[h_num] = cursor

    horizons_out: dict[str, dict[str, Any]] = {}
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    to_persist = []

    for h_key, h_num in (("T+1_open", 1), ("T+1_close", 1), ("T+2_close", 2), ("T+3_close", 3)):
        h_jw = (jw.get("horizons") or {}).get(h_key)
        if not h_jw:
            continue
        means = h_jw["scaler_mean"]
        scales = h_jw["scaler_scale"]
        x_std = [(xi - mi) / max(si, 1e-8) for xi, mi, si in zip(x_raw, means, scales)]
        bands = h_jw.get("cal_bands") or {}
        tgt_date = future_dates.get(h_num) or ""

        # Compute log-return predictions across active models
        preds_logr: dict[str, float] = {"naive_persistence": 0.0}
        ridge_est = float(h_jw["ridge_intercept"]) + sum(w * z for w, z in zip(h_jw["ridge_coef"], x_std))
        preds_logr["ridge"] = max(-0.20, min(0.20, ridge_est))

        if pkl is not None and h_key in (pkl.get("models") or {}):
            try:
                import numpy as np
                x_arr = np.array([x_std], dtype=np.float64)
                m_dict = pkl["models"][h_key]
                for m_name in ("quantile_gbr", "lightgbm"):
                    if m_name in m_dict:
                        est = float(m_dict[m_name].predict(x_arr)[0])
                        preds_logr[m_name] = max(-0.20, min(0.20, est))
            except Exception:
                pass

        lim_up = round(p0 * (1.10 ** h_num), 2)
        lim_dn = max(0.01, round(p0 * (0.90 ** h_num), 2))
        m_out = {}
        for m_name, logr in preds_logr.items():
            px = max(lim_dn, min(lim_up, round(p0 * math.exp(logr), 2)))
            b80 = float((bands.get(m_name) or {}).get("band80", 0.03))
            b90 = float((bands.get(m_name) or {}).get("band90", 0.05))
            lo80 = max(lim_dn, math.floor(px * math.exp(-b80) * 100 + 1e-9) / 100.0)
            hi80 = min(lim_up, math.ceil(px * math.exp(b80) * 100 - 1e-9) / 100.0)
            lo90 = max(lim_dn, math.floor(px * math.exp(-b90) * 100 + 1e-9) / 100.0)
            hi90 = min(lim_up, math.ceil(px * math.exp(b90) * 100 - 1e-9) / 100.0)
            st = "baseline" if m_name == "naive_persistence" else "experimental_research"
            m_out[m_name] = {
                "model_name": m_name,
                "model_status": st,
                "pred_price": px,
                "pred_chg_pct": round((px / p0 - 1.0) * 100.0, 2),
                "low80": lo80, "high80": hi80,
                "low90": lo90, "high90": hi90,
                "target_date": tgt_date,
            }
            if persist_frozen and tgt_date:
                to_persist.append((
                    db.valid_code(code), sig_date, h_key, tgt_date, m_name,
                    manifest["model_bundle_version"], manifest["feature_version"],
                    manifest.get("data_sha256", ""), p0, px, lo80, hi80, lo90, hi90, st, now_str,
                ))
        horizons_out[h_key] = {"target_date": tgt_date, "models": m_out}

    if persist_frozen and to_persist:
        try:
            with db.get_conn() as c:
                ensure_schema(c)
                c.executemany(
                    """INSERT OR IGNORE INTO daily_model_predictions
                       (code, signal_date, horizon, target_date, model_name, bundle_version,
                        feature_version, data_sha256, ref_price, pred_price, pred_low80, pred_high80,
                        pred_low90, pred_high90, model_status, frozen_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    to_persist,
                )
        except Exception:
            pass

    return {
        "ok": True,
        "code": db.valid_code(code),
        "signal_date": sig_date,
        "anchor_trading_day": anchor_day,
        "ref_price": round(p0, 2),
        "bundle_version": manifest["model_bundle_version"],
        "trained_at": manifest.get("trained_at"),
        "feature_version": manifest["feature_version"],
        "data_sha256": manifest.get("data_sha256", ""),
        "active_models": bundle["active_models"],
        "pkl_note": bundle.get("pkl_error", ""),
        "horizons": horizons_out,
        "formal_trade_allowed": False,
        "note": "基准与已验证候选模型并行预测并不可变冻结留档；仅作研究对照，绝不自动放宽硬止损或T+1风控。",
    }


def verify_matured_predictions(code: str, stock_bars: list[dict]) -> dict[str, int]:
    """Match frozen pending predictions against completed daily bars once target_date is realized."""
    c6 = db.valid_code(code)
    by_date = {
        str(b.get("date") or "")[:10]: b
        for b in (stock_bars or [])
        if not b.get("is_demo") and b.get("confirmed_close") is not False and float(b.get("close") or 0) > 0
    }
    if not by_date:
        return {"verified": 0}
    now_str = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    updated = 0
    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT code, signal_date, horizon, target_date, model_name, bundle_version,
                      pred_price, pred_low80, pred_high80, pred_low90, pred_high90
               FROM daily_model_predictions WHERE code=? AND verified_at IS NULL""",
            (c6,),
        ).fetchall()
        for r in rows:
            b = by_date.get(r["target_date"])
            if not b:
                continue
            act = float(b["open"] if r["horizon"] == "T+1_open" else b["close"])
            if not (math.isfinite(act) and act > 0):
                continue
            err = round(abs(float(r["pred_price"]) - act), 5)
            in80 = 1 if float(r["pred_low80"]) <= act <= float(r["pred_high80"]) else 0
            in90 = 1 if float(r["pred_low90"]) <= act <= float(r["pred_high90"]) else 0
            c.execute(
                """UPDATE daily_model_predictions
                   SET actual_price=?, abs_error=?, in_80=?, in_90=?, verified_at=?
                   WHERE code=? AND signal_date=? AND horizon=? AND model_name=? AND bundle_version=?""",
                (act, err, in80, in90, now_str, r["code"], r["signal_date"], r["horizon"], r["model_name"], r["bundle_version"]),
            )
            updated += 1
    return {"verified": updated}


def get_daily_model_leaderboard(horizon: str | None = None) -> dict[str, Any]:
    """Compute live forward leaderboard with explicit lifecycle promotion/demotion status (strictly read-only)."""
    with db.get_conn() as c:
        tbl_exists = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'"
        ).fetchone()
        if not tbl_exists:
            return {"rows": [], "bundle": load_model_bundle()}
        sql = """SELECT horizon, model_name, bundle_version,
                        COUNT(*) AS total_frozen,
                        SUM(CASE WHEN verified_at IS NOT NULL THEN 1 ELSE 0 END) AS verified_n,
                        AVG(abs_error) AS mae,
                        AVG(in_80) AS cov80,
                        AVG(in_90) AS cov90
                 FROM daily_model_predictions"""
        params: list[Any] = []
        if horizon:
            sql += " WHERE horizon=?"
            params.append(horizon)
        sql += " GROUP BY horizon, model_name, bundle_version ORDER BY horizon, mae ASC"
        rows = [dict(r) for r in c.execute(sql, params).fetchall()]

    # Attach Skill vs naive_persistence per horizon & lifecycle gate
    base_mae = {
        (r["horizon"], r["bundle_version"]): float(r["mae"])
        for r in rows
        if r["model_name"] == "naive_persistence" and r["mae"] is not None
    }
    for r in rows:
        b = base_mae.get((r["horizon"], r["bundle_version"]))
        ver = int(r["verified_n"] or 0)
        if r["model_name"] == "naive_persistence":
            r["skill"] = 0.0 if b else None
            r["lifecycle"] = "baseline"
        else:
            r["skill"] = round(1.0 - float(r["mae"]) / b, 5) if (b and b > 1e-12 and r["mae"] is not None) else None
            if ver < 30:
                r["lifecycle"] = "experimental"
            elif r["skill"] is not None and r["skill"] > 0.005 and (r["cov80"] or 0) >= 0.72:
                r["lifecycle"] = "candidate_verified"
            elif r["skill"] is not None and r["skill"] < -0.02:
                r["lifecycle"] = "demoted"
            else:
                r["lifecycle"] = "candidate_watch"
    return {"rows": rows, "bundle": load_model_bundle()}
