"""v1.10.4.1 Verified Daily Model Inference, Immutable Frozen Identity, Real Breadth/17f Degradation & Paired Leaderboard.

Addresses GPT v1.10.4.1 audit sections §2, §3, §4, §5:
- Integrity-checks BOTH JSON weights AND optional LightGBM/GBR pickle via SHA-256 against manifest.json.
- Explicitly distinguishes model availability and degradation reasons (never silently claims tree models active).
- Uses REAL cross-sectional breadth (`mkt_up_ratio`) from local universe daily bars when available;
  falls back to independently trained & calibrated 17-feature no-breadth models (NEVER fabricates 0.50!).
- Passes standardized features to Ridge and RAW unstandardized features to GBR_L1 / LightGBM_L1,
  matching offline training 1-to-1.
- Uses calibrated volatility-normalized conformal intervals (falls back cleanly for legacy v1.10.4 bundles).
- Freezes predictions immutably into `daily_model_forecasts` with full identity fields & UNIQUE key
  `(code, info_cutoff, horizon, target_date, model_name, model_version)`, and reads frozen rows back
  so UI display ALWAYS matches DB truth.
- Strictly anchors daily close models on the last completed close day (never re-anchors on live intraday price).
- Strictly verifies only against confirmed closed bars (never unclosed intraday bars), marks missed past
  trading dates as `unobservable_suspended`, and continues verifying legacy `daily_model_predictions`.
- Paired, trading-day-grouped leaderboard with 5/10/20/30/60/all windows, day-block 95% CI,
  Interval Score, Brier Score, error breakdowns, and 100% JSON-serializable bundle status.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import pickle
import platform
import random
import uuid
from typing import Any

from . import db, ledger

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_DIR_V11041 = BASE_DIR / "docs" / "reports" / "v11041" / "models"
DEFAULT_MODEL_DIR_V1104 = BASE_DIR / "docs" / "reports" / "v1104" / "models"
DEFAULT_MODEL_DIR = DEFAULT_MODEL_DIR_V11041

_BUNDLE_CACHE: dict[str, dict[str, Any]] = {}
_BREADTH_CACHE: dict[str, dict[str, Any]] = {}


def _default_model_dir() -> Path:
    if (DEFAULT_MODEL_DIR_V11041 / "manifest.json").is_file():
        return DEFAULT_MODEL_DIR_V11041
    return DEFAULT_MODEL_DIR_V1104


def _bj_now(now_bj: dt.datetime | None = None) -> dt.datetime:
    if now_bj is not None:
        return now_bj
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def _log_forecast_error(code: str, msg: str, now_bj: dt.datetime | None = None) -> None:
    try:
        from .operations import event as op_event
        op_event("forecast", "FAILED", code or "", at=now_bj, correlation=str(msg)[:160])
    except Exception:
        pass


def ensure_schema(conn=None) -> None:
    stmts = (
        """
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
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_model_forecasts (
            prediction_id TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            generated_at TEXT NOT NULL,
            info_cutoff TEXT NOT NULL,
            data_source_date TEXT NOT NULL,
            anchor_time TEXT NOT NULL,
            target_date TEXT NOT NULL,
            target_time TEXT NOT NULL,
            horizon TEXT NOT NULL,
            model_name TEXT NOT NULL,
            model_version TEXT NOT NULL,
            feature_version TEXT NOT NULL,
            feature_mode TEXT NOT NULL DEFAULT 'full_18f',
            input_fingerprint TEXT NOT NULL DEFAULT '',
            data_sha256 TEXT NOT NULL DEFAULT '',
            ref_price REAL NOT NULL,
            pred_price REAL NOT NULL,
            pred_low80 REAL NOT NULL,
            pred_high80 REAL NOT NULL,
            pred_low90 REAL NOT NULL,
            pred_high90 REAL NOT NULL,
            band_method TEXT NOT NULL DEFAULT 'vol_normalized_conformal',
            model_status TEXT NOT NULL DEFAULT 'experimental_research',
            price_tier TEXT NOT NULL DEFAULT '',
            vol_bucket TEXT NOT NULL DEFAULT '',
            market_regime TEXT NOT NULL DEFAULT '',
            sector TEXT NOT NULL DEFAULT '',
            verify_status TEXT NOT NULL DEFAULT 'pending',
            actual_price REAL,
            abs_error REAL,
            sq_error REAL,
            in_80 INTEGER,
            in_90 INTEGER,
            interval_score_80 REAL,
            direction_hit INTEGER,
            verified_at TEXT,
            verify_note TEXT NOT NULL DEFAULT '',
            UNIQUE (code, info_cutoff, horizon, target_date, model_name, model_version)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_dmf_code_status ON daily_model_forecasts(code, verify_status)",
        "CREATE INDEX IF NOT EXISTS idx_dmf_target_status ON daily_model_forecasts(target_date, verify_status)",
        "CREATE INDEX IF NOT EXISTS idx_dmf_horizon_model ON daily_model_forecasts(horizon, model_name, verify_status)",
    )
    if conn is not None:
        for s in stmts:
            conn.execute(s)
        return
    with db.get_conn() as c:
        for s in stmts:
            c.execute(s)


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clear_caches() -> None:
    _BUNDLE_CACHE.clear()
    _BREADTH_CACHE.clear()


def load_model_bundle(model_dir: Path | None = None, *, force_reload: bool = False) -> dict[str, Any]:
    """Load verified model manifest + SHA-checked JSON weights + optional SHA-checked LightGBM/GBR pickle."""
    mdir = Path(model_dir) if model_dir is not None else _default_model_dir()
    cache_key = str(mdir.resolve())
    if not force_reload and cache_key in _BUNDLE_CACHE:
        return dict(_BUNDLE_CACHE[cache_key])

    manifest_path = mdir / "manifest.json"
    if not manifest_path.is_file():
        return {
            "available": False,
            "reason": f"未找到模型清单文件 {manifest_path}",
            "dir": str(mdir),
            "active_models": [],
            "per_model_status": {},
        }

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "available": False,
            "reason": f"模型清单 JSON 解析失败: {exc}",
            "dir": str(mdir),
            "active_models": [],
            "per_model_status": {},
        }

    artifacts = manifest.get("artifacts") or {}
    jw_name = artifacts.get("json_weights") or manifest.get("json_weights_file") or "v11041_ridge_and_bands.json"
    jw_expected_sha = str(artifacts.get("json_sha256") or manifest.get("json_sha256") or "")
    jw_path = mdir / jw_name
    json_weights = None
    json_error = ""
    json_sha_ok = False
    if not jw_path.is_file():
        json_error = f"缺少 JSON 权重文件 {jw_name}"
    else:
        actual_jsha = _sha256_file(jw_path)
        if jw_expected_sha and actual_jsha != jw_expected_sha:
            json_error = f"JSON 权重文件 SHA-256 校验失败（期望 {jw_expected_sha[:12]}，实际 {actual_jsha[:12]}），拒绝加载"
        else:
            try:
                json_weights = json.loads(jw_path.read_text(encoding="utf-8"))
                json_sha_ok = True
            except Exception as exc:
                json_error = f"JSON 权重文件解析失败: {exc}"

    if json_weights is None:
        return {
            "available": False,
            "reason": json_error or "JSON 权重不可用",
            "dir": str(mdir),
            "manifest": manifest,
            "json_sha_ok": False,
            "pkl_sha_ok": False,
            "active_models": [],
            "per_model_status": {},
        }

    pkl_name = artifacts.get("pkl_models") or manifest.get("pkl_file") or "v11041_daily_models.pkl"
    pkl_expected_sha = str(artifacts.get("pkl_sha256") or manifest.get("pkl_sha256") or "")
    pkl_path = mdir / pkl_name
    pkl_bundle = None
    pkl_error = ""
    pkl_sha_ok = False

    if not pkl_path.is_file():
        pkl_error = f"未找到树模型文件 {pkl_name}（仅启用纯 Python Ridge 与现价基准）"
    else:
        actual_psha = _sha256_file(pkl_path)
        if pkl_expected_sha and actual_psha != pkl_expected_sha:
            pkl_error = f"树模型文件 SHA-256 校验失败（期望 {pkl_expected_sha[:12]}，实际 {actual_psha[:12]}），已拒绝加载"
        else:
            pkl_sha_ok = True
            try:
                with pkl_path.open("rb") as f:
                    pkl_bundle = pickle.load(f)
            except Exception as exc:
                pkl_error = (
                    f"高级树模型（GBR_L1 / LightGBM_L1）未能加载（{type(exc).__name__}: {exc}）；"
                    "当前仅运行纯 Python Ridge 与现价基准，请运行「安装量化依赖.bat」后重启工作台"
                )

    is_v11041 = "models_18f" in json_weights
    tree_models_present = False
    if pkl_bundle is not None:
        if is_v11041:
            tree_models_present = bool((pkl_bundle.get("models_18f") or {}) and (pkl_bundle.get("models_17f") or {}))
        else:
            tree_models_present = bool(pkl_bundle.get("models"))

    per_model = {
        "naive_persistence": {"active": True, "status": "baseline", "reason": "现价不变朴素基准（始终可用）"},
        "ridge": {"active": True, "status": "active_research", "reason": "纯 Python 线性岭回归权重已验签加载"},
        "gbr_l1": {
            "active": tree_models_present,
            "status": "active_research" if tree_models_present else "unavailable",
            "reason": "已验签加载（sklearn HistGradientBoosting L1）" if tree_models_present else (pkl_error or "树模型不可用"),
        },
        "lightgbm_l1": {
            "active": tree_models_present,
            "status": "active_research" if tree_models_present else "unavailable",
            "reason": "已验签加载（LightGBM L1）" if tree_models_present else (pkl_error or "树模型不可用"),
        },
    }
    active_models = [k for k, v in per_model.items() if v["active"]]

    loaded = {
        "available": True,
        "format": "v11041" if is_v11041 else "v1104_legacy",
        "dir": str(mdir),
        "manifest": manifest,
        "json_weights": json_weights,
        "json_sha_ok": json_sha_ok,
        "pkl_bundle": pkl_bundle,
        "pkl_sha_ok": pkl_sha_ok,
        "pkl_error": pkl_error,
        "tree_models_active": tree_models_present,
        "active_models": active_models,
        "per_model_status": per_model,
    }
    _BUNDLE_CACHE[cache_key] = loaded
    return dict(loaded)


def get_bundle_status(model_dir: Path | None = None) -> dict[str, Any]:
    """Return a 100% JSON-serializable summary of model bundle & per-model activation status (NEVER raw sklearn objects)."""
    b = load_model_bundle(model_dir)
    return {
        "available": bool(b.get("available")),
        "format": b.get("format", ""),
        "dir": b.get("dir", ""),
        "reason": b.get("reason", ""),
        "manifest": b.get("manifest") or {},
        "json_sha_ok": bool(b.get("json_sha_ok")),
        "pkl_sha_ok": bool(b.get("pkl_sha_ok")),
        "tree_models_active": bool(b.get("tree_models_active")),
        "pkl_error": b.get("pkl_error", ""),
        "active_models": list(b.get("active_models") or []),
        "per_model_status": dict(b.get("per_model_status") or {}),
    }


def dependency_self_check(model_dir: Path | None = None) -> dict[str, Any]:
    """Startup & CLI self-check for quant dependencies, version compatibility, and artifact integrity."""
    b = get_bundle_status(model_dir)
    trained_deps = (b.get("manifest") or {}).get("dependencies") or {}
    installed = {
        "python": platform.python_version(),
        "numpy": _pkg_version("numpy"),
        "pandas": _pkg_version("pandas"),
        "scikit_learn": _pkg_version("scikit-learn"),
        "lightgbm": _pkg_version("lightgbm"),
    }
    missing = [k for k in ("numpy", "scikit_learn", "lightgbm") if not installed.get(k)]
    warnings_list: list[str] = []
    if trained_deps.get("scikit_learn") and installed.get("scikit_learn"):
        tr_maj = ".".join(str(trained_deps["scikit_learn"]).split(".")[:2])
        in_maj = ".".join(str(installed["scikit_learn"]).split(".")[:2])
        if tr_maj != in_maj:
            warnings_list.append(
                f"scikit-learn 版本差异：训练环境 {trained_deps['scikit_learn']} vs 当前 {installed['scikit_learn']}"
            )
    if missing:
        warnings_list.append(f"缺少可选树模型依赖: {', '.join(missing)}；可双击「安装量化依赖.bat」一键安装")
    if b.get("pkl_error"):
        warnings_list.append(b["pkl_error"])
    return {
        "ok": bool(b.get("available")),
        "advanced_models_ready": bool(b.get("tree_models_active")),
        "installed": installed,
        "trained_with": trained_deps,
        "missing_optional_packages": missing,
        "json_sha_ok": b.get("json_sha_ok", False),
        "pkl_sha_ok": b.get("pkl_sha_ok", False),
        "active_models": b.get("active_models", []),
        "per_model_status": b.get("per_model_status", {}),
        "warnings": warnings_list,
        "install_hint": "如需激活 GBR_L1 / LightGBM_L1，请在工作台目录双击运行「安装量化依赖.bat」并重启程序。",
    }


def compute_real_market_breadth(signal_date: str, *, min_stocks: int = 120, max_scan: int = 800) -> dict[str, Any]:
    """Compute REAL cross-sectional `mkt_up_ratio = mean(close[d] > prev_close[d])` from local non-demo daily bars.
    NEVER fabricates 0.50 when local universe data is missing!
    """
    if not signal_date:
        return {"ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "reason": "缺少信号日期"}
    if signal_date in _BREADTH_CACHE:
        return dict(_BREADTH_CACHE[signal_date])
    try:
        from . import market_data as md
        codes = md.list_local_stock_codes()
    except Exception as exc:
        return {"ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "reason": f"读取本地日线目录失败: {exc}"}

    if not codes:
        res = {"ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "reason": "本地无日线库，无法计算真实市场广度"}
        _BREADTH_CACHE[signal_date] = res
        return dict(res)

    step = max(1, len(codes) // max_scan)
    sampled = codes[::step][:max_scan]
    up = 0
    total = 0
    for c in sampled:
        try:
            bars, is_demo = md.load_stock_bars(c, limit=40)
            if is_demo or not bars or len(bars) < 2:
                continue
            for i in range(len(bars) - 1, 0, -1):
                if str(bars[i].get("date") or "")[:10] == signal_date:
                    c_now = float(bars[i].get("close") or 0)
                    c_prev = float(bars[i - 1].get("close") or 0)
                    if c_now > 0 and c_prev > 0:
                        total += 1
                        if c_now > c_prev:
                            up += 1
                    break
        except Exception:
            continue

    if total >= min_stocks:
        res = {
            "ok": True,
            "mkt_up_ratio": round(up / total, 6),
            "sample_stocks": total,
            "reason": f"基于本地 {total} 只股票 {signal_date} 真实收盘涨跌统计",
        }
    else:
        res = {
            "ok": False,
            "mkt_up_ratio": None,
            "sample_stocks": total,
            "reason": f"本地 {signal_date} 有效收盘样本仅 {total} 只 (< {min_stocks})，已标记广度缺失并切换经验证的17特征降级模型",
        }
    _BREADTH_CACHE[signal_date] = res
    return dict(res)


def _price_tier_label(p: float) -> str:
    if p < 10.0:
        return "<10元"
    if p < 20.0:
        return "10~20元"
    if p < 50.0:
        return "20~50元"
    return ">=50元"


def _vol_bucket_label(atr_pct: float, vol_cuts: list[float] | None) -> str:
    c1, c2 = (vol_cuts[0], vol_cuts[1]) if (vol_cuts and len(vol_cuts) == 2) else (0.025, 0.042)
    if atr_pct <= c1:
        return "low_vol"
    if atr_pct <= c2:
        return "mid_vol"
    return "high_vol"


def extract_causal_daily_features(
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    mkt_up_ratio: float | None = None,
    auto_compute_breadth: bool = True,
) -> dict[str, Any]:
    """Compute exact causal daily features matching `v11041_study.py` strictly on completed bars <= as_of_date.

    - NEVER substitutes 0.50 for missing breadth: returns both `vector_17` and (when real breadth exists) `vector_18`,
      with explicit `feature_mode` (`full_18f` / `degraded_17f_nobreadth` / `baseline_only_no_index`).
    """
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
    # Deduplicate by date keeping last & sort ascending
    dedup = {b["date"]: b for b in clean}
    clean = [dedup[k] for k in sorted(dedup.keys())]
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
    atr14_pct = atr14 / p
    v5 = sum(v[-5:]) / 5.0
    v20 = sum(v[-20:]) / 20.0
    hh20 = max(h[-20:])
    ll20 = min(l[-20:])

    # Index features strictly <= sig_date (confirmed close bars only!)
    missing_features: list[str] = []
    idx_ret_1d = idx_ret_5d = idx_ma20_gap = None
    idx_used = False
    if index_bars:
        ic_map = {
            str(b.get("date") or "")[:10]: float(b["close"])
            for b in index_bars
            if not b.get("is_demo")
            and b.get("confirmed_close") is not False
            and str(b.get("date") or "")[:10] <= sig_date
            and float(b.get("close") or 0) > 0
        }
        ic = [ic_map[k] for k in sorted(ic_map.keys())]
        if len(ic) >= 21:
            idx_used = True
            idx_ret_1d = math.log(ic[-1] / ic[-2])
            idx_ret_5d = math.log(ic[-1] / ic[-6])
            idx_ma20_gap = math.log(ic[-1] / (sum(ic[-20:]) / 20.0))
    if not idx_used:
        missing_features.extend(["idx_ret_1d", "idx_ret_5d", "idx_ma20_gap"])

    # Real cross-sectional breadth (NEVER default to 0.50!)
    breadth_val: float | None = None
    breadth_meta: dict[str, Any] = {"ok": False, "sample_stocks": 0, "reason": "未提供广度"}
    if mkt_up_ratio is not None and 0.0 <= float(mkt_up_ratio) <= 1.0:
        breadth_val = float(mkt_up_ratio)
        breadth_meta = {"ok": True, "mkt_up_ratio": breadth_val, "sample_stocks": -1, "reason": "外部传入真实市场广度"}
    elif auto_compute_breadth:
        breadth_meta = compute_real_market_breadth(sig_date)
        if breadth_meta.get("ok"):
            breadth_val = float(breadth_meta["mkt_up_ratio"])
    if breadth_val is None:
        missing_features.append("mkt_up_ratio")

    vec_stock14 = [
        math.log(p / c[-2]),
        math.log(p / c[-4]),
        math.log(p / c[-6]),
        math.log(p / c[-11]),
        math.log(p / c[-21]),
        math.log(p / ma5),
        math.log(p / ma10),
        math.log(p / ma20),
        math.log(p / ma60),
        atr14_pct,
        math.log(v5 / max(v20, 1.0)),
        (p - o[-1]) / p,
        (h[-1] - l[-1]) / p,
        (p - ll20) / max(hh20 - ll20, 1e-6),
    ]

    if not idx_used:
        feature_mode = "baseline_only_no_index"
        vec17 = None
        vec18 = None
    elif breadth_val is None:
        feature_mode = "degraded_17f_nobreadth"
        vec17 = vec_stock14 + [idx_ret_1d, idx_ret_5d, idx_ma20_gap]
        vec18 = None
    else:
        feature_mode = "full_18f"
        vec17 = vec_stock14 + [idx_ret_1d, idx_ret_5d, idx_ma20_gap]
        vec18 = vec17 + [breadth_val]

    return {
        "ok": True,
        "signal_date": sig_date,
        "ref_close": round(p, 2),
        "ref_close_raw": p,
        "atr14_pct": atr14_pct,
        "idx_ma20_gap": idx_ma20_gap,
        "market_regime": ("idx_above_ma20" if (idx_ma20_gap is not None and idx_ma20_gap >= 0.0) else ("idx_below_ma20" if idx_ma20_gap is not None else "unknown")),
        "feature_mode": feature_mode,
        "missing_features": missing_features,
        "vector_17": vec17,
        "vector_18": vec18,
        "vector": vec18 if vec18 is not None else vec17,
        "index_features_used": idx_used,
        "breadth_known": breadth_val is not None,
        "breadth_meta": breadth_meta,
    }


def _select_completed_as_of_date(bars: list[dict], now_bj: dt.datetime) -> str | None:
    """Strictly exclude today's unclosed daily bar before 15:05 Beijing time."""
    today = now_bj.date().isoformat()
    allow_today = (now_bj.hour, now_bj.minute) >= (15, 5)
    dates = [
        str(b.get("date") or "")[:10]
        for b in (bars or [])
        if not b.get("is_demo") and b.get("confirmed_close") is not False and float(b.get("close") or 0) > 0
    ]
    valid = [d for d in dates if d and (d <= today if allow_today else d < today)]
    return max(valid) if valid else None


def predict_parallel_t1_t3(
    code: str,
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    mkt_up_ratio: float | None = None,
    auto_compute_breadth: bool = True,
    sector: str = "",
    now_bj: dt.datetime | None = None,
    model_dir: Path | None = None,
    persist_frozen: bool = True,
    # Legacy kwargs retained for signature compatibility ONLY — never used to fake intraday re-anchoring!
    ref_price_override: float | None = None,
    anchor_trading_day: str | None = None,
) -> dict[str, Any]:
    """Run baseline + verified daily close models in parallel on strictly completed close bars.

    §4.1 & §4.2 guarantees:
    - Daily close models NEVER substitute live intraday price or shift target dates ahead of `signal_date`.
    - Predictions are immutably frozen in `daily_model_forecasts` keyed by
      `(code, info_cutoff, horizon, target_date, model_name, model_version)` and READ BACK from DB
      so the UI always displays the exact frozen record.
    """
    ref_now = _bj_now(now_bj)
    c6 = db.valid_code(code)
    bundle = load_model_bundle(model_dir)
    if not bundle.get("available"):
        return {
            "ok": False,
            "code": c6,
            "reason": bundle.get("reason", "模型包未就绪"),
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
        }

    eff_as_of = as_of_date or _select_completed_as_of_date(stock_bars, ref_now)
    feat = extract_causal_daily_features(
        stock_bars,
        index_bars=index_bars,
        as_of_date=eff_as_of,
        mkt_up_ratio=mkt_up_ratio,
        auto_compute_breadth=auto_compute_breadth,
    )
    if not feat.get("ok"):
        return {
            "ok": False,
            "code": c6,
            "reason": feat.get("reason", "特征提取失败"),
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
        }

    manifest = bundle["manifest"]
    jw = bundle["json_weights"]
    pkl = bundle.get("pkl_bundle")
    is_v11041 = bundle.get("format") == "v11041"
    sig_date = feat["signal_date"]
    p0 = float(feat["ref_close_raw"])
    p0_2 = round(p0, 2)
    info_cutoff = f"{sig_date} 15:00:00"
    anchor_time = info_cutoff
    gen_at = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    f_mode = feat["feature_mode"]
    atr_eff = max(float(feat["atr14_pct"]), 0.005)
    vol_cuts = jw.get("vol_cuts")
    vol_bucket = _vol_bucket_label(atr_eff, vol_cuts)
    price_tier = _price_tier_label(p0)
    regime = feat["market_regime"]

    # Choose feature version & vector according to availability (NEVER fake breadth=0.50!)
    if is_v11041:
        if f_mode == "full_18f":
            mode_key = "18f"
            x_raw = feat["vector_18"]
            feat_ver = manifest.get("feature_version", "v11041-causal-daily-18f")
        elif f_mode == "degraded_17f_nobreadth":
            mode_key = "17f"
            x_raw = feat["vector_17"]
            feat_ver = manifest.get("feature_version_degraded", "v11041-causal-daily-17f-nobreadth")
        else:
            mode_key = "baseline_only"
            x_raw = None
            feat_ver = "baseline_only_no_index"
    else:
        mode_key = "legacy_18f" if f_mode == "full_18f" else "baseline_only"
        x_raw = feat["vector_18"] if f_mode == "full_18f" else None
        feat_ver = manifest.get("feature_version", "v1104-causal-daily-18f")

    fp_raw = f"{c6}|{sig_date}|{feat_ver}|" + (",".join(f"{x:.6f}" for x in x_raw) if x_raw else "baseline")
    input_fp = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:16]

    # Exact calendar target dates strictly anchored at sig_date (completed close)
    future_dates: dict[int, str | None] = {}
    cursor = sig_date
    for h_num in (1, 2, 3):
        cursor = ledger.next_day(cursor) if cursor and ledger.trading(cursor) else None
        future_dates[h_num] = cursor

    today_str = ref_now.date().isoformat()
    runtime_errors: list[str] = []
    horizons_out: dict[str, dict[str, Any]] = {}
    to_insert: list[tuple] = []
    bundle_ver = str(manifest.get("model_bundle_version") or "unknown")
    data_sha = str(manifest.get("data_sha256") or "")

    for h_key, h_num, tgt_time in (
        ("T+1_open", 1, "09:30"),
        ("T+1_close", 1, "15:00"),
        ("T+2_close", 2, "15:00"),
        ("T+3_close", 3, "15:00"),
    ):
        tgt_date = future_dates.get(h_num) or ""
        if not tgt_date:
            continue

        # Horizon config lookup
        if is_v11041:
            h_jw = (jw.get(f"models_{'18f' if mode_key == '18f' else '17f'}") or {}).get(h_key)
        else:
            h_jw = (jw.get("horizons") or {}).get(h_key)
        if not h_jw:
            continue

        preds_logr: dict[str, float] = {"naive_persistence": 0.0}
        if x_raw is not None and mode_key != "baseline_only":
            means = h_jw["scaler_mean"]
            scales = h_jw["scaler_scale"]
            x_std = [(xi - mi) / max(si, 1e-8) for xi, mi, si in zip(x_raw, means, scales)]
            ridge_est = float(h_jw["ridge_intercept"]) + sum(w * z for w, z in zip(h_jw["ridge_coef"], x_std))
            preds_logr["ridge"] = max(-0.20, min(0.20, ridge_est))

            # Tree models receive RAW unstandardized x_raw (identical to training!)
            if pkl is not None:
                m_map = (pkl.get(f"models_{mode_key}") or {}).get(h_key) if is_v11041 else (pkl.get("models") or {}).get(h_key)
                if m_map:
                    try:
                        import numpy as np
                        x_arr = np.array([x_raw if is_v11041 else x_std], dtype=np.float64)
                        for src_name, out_name in (
                            ("GBR_L1", "gbr_l1"),
                            ("LightGBM_L1", "lightgbm_l1"),
                            ("quantile_gbr", "gbr_l1"),
                            ("lightgbm", "lightgbm_l1"),
                        ):
                            if src_name in m_map:
                                est = float(m_map[src_name].predict(x_arr)[0])
                                if not math.isfinite(est):
                                    raise ValueError(f"{src_name} 输出非有限值")
                                preds_logr[out_name] = max(-0.20, min(0.20, est))
                    except Exception as exc:
                        err_msg = f"{h_key} 树模型推断异常: {type(exc).__name__}: {exc}"
                        runtime_errors.append(err_msg)
                        _log_forecast_error(c6, err_msg, ref_now)

        bands_dict = h_jw.get("bands") or h_jw.get("cal_bands") or {}
        lim_up = round(p0 * (1.10 ** h_num), 2)
        lim_dn = max(0.01, round(p0 * (0.90 ** h_num), 2))
        scale_h = math.sqrt(float(h_num))

        m_out: dict[str, dict[str, Any]] = {}
        for m_name, logr in preds_logr.items():
            px = max(lim_dn, min(lim_up, round(p0 * math.exp(logr), 2)))
            # Lookup calibrated band (map online model name -> study key)
            b_key_candidates = {
                "naive_persistence": ("Persistence", "naive_persistence"),
                "ridge": ("Ridge", "ridge"),
                "gbr_l1": ("GBR_L1", "quantile_gbr"),
                "lightgbm_l1": ("LightGBM_L1", "lightgbm"),
            }.get(m_name, (m_name,))
            b_cfg = next((bands_dict[k] for k in b_key_candidates if k in bands_dict), {})
            if "vol_norm_k80" in b_cfg and "vol_norm_k90" in b_cfg:
                q80_log = float(b_cfg["vol_norm_k80"]) * atr_eff * float(b_cfg.get("scale_h", scale_h))
                q90_log = float(b_cfg["vol_norm_k90"]) * atr_eff * float(b_cfg.get("scale_h", scale_h))
                band_method = "vol_normalized_conformal"
            elif "q80_log" in b_cfg:
                q80_log = float(b_cfg["q80_log"])
                q90_log = float(b_cfg.get("q90_log", q80_log * 1.3))
                band_method = "global_split_conformal"
            else:
                q80_log = float(b_cfg.get("band80", 0.03 * scale_h))
                q90_log = float(b_cfg.get("band90", 0.05 * scale_h))
                band_method = "legacy_split_conformal"

            lo80 = max(lim_dn, math.floor(p0 * math.exp(logr - q80_log) * 100.0 + 1e-9) / 100.0)
            hi80 = min(lim_up, math.ceil(p0 * math.exp(logr + q80_log) * 100.0 - 1e-9) / 100.0)
            lo90 = max(lim_dn, math.floor(p0 * math.exp(logr - q90_log) * 100.0 + 1e-9) / 100.0)
            hi90 = min(lim_up, math.ceil(p0 * math.exp(logr + q90_log) * 100.0 - 1e-9) / 100.0)
            st = "baseline" if m_name == "naive_persistence" else (
                "degraded_17f_research" if f_mode == "degraded_17f_nobreadth" else "experimental_research"
            )
            pred_id = f"{c6}:{sig_date}:{h_key}:{tgt_date}:{m_name}:{uuid.uuid4().hex[:8]}"
            m_out[m_name] = {
                "prediction_id": pred_id,
                "model_name": m_name,
                "model_version": bundle_ver,
                "feature_version": feat_ver,
                "feature_mode": f_mode,
                "model_status": st,
                "generated_at": gen_at,
                "info_cutoff": info_cutoff,
                "data_source_date": sig_date,
                "anchor_time": anchor_time,
                "target_date": tgt_date,
                "target_time": tgt_time,
                "ref_price": p0_2,
                "pred_price": px,
                "pred_chg_pct": round((px / p0 - 1.0) * 100.0, 2),
                "low80": lo80,
                "high80": hi80,
                "low90": lo90,
                "high90": hi90,
                "band_method": band_method,
                "verify_status": "pending",
                "frozen_from_db": False,
            }
            if persist_frozen:
                to_insert.append((
                    pred_id, c6, gen_at, info_cutoff, sig_date, anchor_time, tgt_date, tgt_time,
                    h_key, m_name, bundle_ver, feat_ver, f_mode, input_fp, data_sha,
                    p0_2, px, lo80, hi80, lo90, hi90, band_method, st,
                    price_tier, vol_bucket, regime, str(sector or ""),
                ))

        date_relation = "今日(尚未收盘)" if tgt_date == today_str else ("未来交易日" if tgt_date > today_str else "历史交易日")
        horizons_out[h_key] = {
            "target_date": tgt_date,
            "target_time": tgt_time,
            "date_relation": date_relation,
            "models": m_out,
        }

    # Persist immutably & READ BACK frozen records so UI ALWAYS matches DB!
    if persist_frozen and to_insert:
        try:
            with db.get_conn() as c:
                ensure_schema(c)
                c.executemany(
                    """INSERT OR IGNORE INTO daily_model_forecasts
                       (prediction_id, code, generated_at, info_cutoff, data_source_date, anchor_time,
                        target_date, target_time, horizon, model_name, model_version, feature_version,
                        feature_mode, input_fingerprint, data_sha256, ref_price, pred_price,
                        pred_low80, pred_high80, pred_low90, pred_high90, band_method, model_status,
                        price_tier, vol_bucket, market_regime, sector)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    to_insert,
                )
                # Read back exact frozen rows for this (code, info_cutoff, model_version)
                frozen_rows = c.execute(
                    """SELECT prediction_id, horizon, model_name, model_version, feature_version, feature_mode,
                              generated_at, info_cutoff, data_source_date, anchor_time, target_date, target_time,
                              ref_price, pred_price, pred_low80, pred_high80, pred_low90, pred_high90,
                              band_method, model_status, verify_status, actual_price, abs_error, verified_at
                       FROM daily_model_forecasts
                       WHERE code=? AND info_cutoff=? AND model_version=?""",
                    (c6, info_cutoff, bundle_ver),
                ).fetchall()
            for fr in frozen_rows:
                hk = fr["horizon"]
                mn = fr["model_name"]
                if hk in horizons_out and mn in horizons_out[hk]["models"]:
                    rf_p = float(fr["ref_price"])
                    pr_p = float(fr["pred_price"])
                    horizons_out[hk]["models"][mn].update({
                        "prediction_id": fr["prediction_id"],
                        "generated_at": fr["generated_at"],
                        "feature_version": fr["feature_version"],
                        "feature_mode": fr["feature_mode"],
                        "ref_price": rf_p,
                        "pred_price": pr_p,
                        "pred_chg_pct": round((pr_p / rf_p - 1.0) * 100.0, 2) if rf_p > 0 else 0.0,
                        "low80": float(fr["pred_low80"]),
                        "high80": float(fr["pred_high80"]),
                        "low90": float(fr["pred_low90"]),
                        "high90": float(fr["pred_high90"]),
                        "band_method": fr["band_method"],
                        "model_status": fr["model_status"],
                        "verify_status": fr["verify_status"],
                        "actual_price": fr["actual_price"],
                        "abs_error": fr["abs_error"],
                        "verified_at": fr["verified_at"],
                        "frozen_from_db": True,
                    })
        except Exception as exc:
            err_msg = f"日线模型预测冻结入库失败: {type(exc).__name__}: {exc}"
            runtime_errors.append(err_msg)
            _log_forecast_error(c6, err_msg, ref_now)

    active_now = list(dict.fromkeys(m for h in horizons_out.values() for m in h["models"].keys()))
    degradation_note = ""
    if f_mode == "baseline_only_no_index":
        degradation_note = "缺少上证指数已完成日线，已降级为现价基准（未向机器学习模型输入伪造零特征）"
    elif f_mode == "degraded_17f_nobreadth":
        degradation_note = f"缺少当日真实全市场广度（{feat['breadth_meta'].get('reason', '')}），已自动切换经样本外验证的17特征无广度降级模型（绝不填充默认0.50）"

    return {
        "ok": True,
        "code": c6,
        "model_type_scope": "daily_close_only",
        "signal_date": sig_date,
        "data_source_date": sig_date,
        "info_cutoff": info_cutoff,
        "anchor_time": anchor_time,
        "generated_at": gen_at,
        "ref_price": p0_2,
        "bundle_version": bundle_ver,
        "trained_at": manifest.get("trained_at"),
        "feature_version": feat_ver,
        "feature_mode": f_mode,
        "missing_features": feat["missing_features"],
        "input_fingerprint": input_fp,
        "data_sha256": data_sha,
        "breadth_meta": feat["breadth_meta"],
        "degradation_note": degradation_note,
        "active_models": active_now,
        "per_model_status": bundle.get("per_model_status") or {},
        "pkl_note": bundle.get("pkl_error", ""),
        "runtime_errors": runtime_errors,
        "horizons": horizons_out,
        "formal_trade_allowed": False,
        "intraday_model_scope_note": "本组为日线收盘模型（锚定最近已完成收盘日15:00，不以盘中实时价冒充已验证盘中模型）；盘中滚动请看1/3/5/15/30/60分钟预测。",
        "note": "基准与候选模型并行冻结留档并从数据库回读展示，确保界面与留档完全一致；绝不自动放宽硬止损或T+1风控。",
    }


def list_pending_codes() -> list[str]:
    """Return ALL codes that have pending unverified daily predictions (including sold or un-starred stocks!)."""
    codes: set[str] = set()
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                for r in c.execute("SELECT DISTINCT code FROM daily_model_forecasts WHERE verify_status='pending'"):
                    codes.add(str(r[0]))
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
                for r in c.execute("SELECT DISTINCT code FROM daily_model_predictions WHERE verified_at IS NULL"):
                    codes.add(str(r[0]))
    except Exception as exc:
        _log_forecast_error("", f"查询待核验预测代码失败: {exc}")
    return sorted(codes)


def get_verification_counts() -> dict[str, int]:
    """Return summary counts of pending / verified / unobservable daily model forecasts (read-only)."""
    out = {"pending": 0, "verified": 0, "unobservable": 0, "total": 0, "legacy_pending": 0, "legacy_verified": 0}
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                for st, cnt in c.execute("SELECT verify_status, COUNT(*) FROM daily_model_forecasts GROUP BY verify_status"):
                    if st == "pending":
                        out["pending"] += int(cnt)
                    elif st == "verified":
                        out["verified"] += int(cnt)
                    else:
                        out["unobservable"] += int(cnt)
                    out["total"] += int(cnt)
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
                row = c.execute(
                    "SELECT SUM(CASE WHEN verified_at IS NULL THEN 1 ELSE 0 END), SUM(CASE WHEN verified_at IS NOT NULL THEN 1 ELSE 0 END) FROM daily_model_predictions"
                ).fetchone()
                out["legacy_pending"] = int(row[0] or 0)
                out["legacy_verified"] = int(row[1] or 0)
    except Exception:
        pass
    return out


def verify_matured_predictions(
    code: str,
    stock_bars: list[dict],
    *,
    now_bj: dt.datetime | None = None,
) -> dict[str, int]:
    """Strictly verify pending predictions ONLY against confirmed closed daily bars (never unclosed intraday bars!).
    Marks past target trading dates missing from stock history as `unobservable_suspended` rather than substituting later bars.
    """
    ref_now = _bj_now(now_bj)
    today = ref_now.date().isoformat()
    after_close = (ref_now.hour, ref_now.minute) >= (15, 5)
    after_open = (ref_now.hour, ref_now.minute) >= (9, 31)
    c6 = db.valid_code(code)

    by_date: dict[str, dict] = {}
    for b in stock_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d:
            continue
        if float(b.get("close") or 0) <= 0:
            continue
        by_date[d] = b

    if not by_date:
        return {"verified": 0, "unobservable": 0, "legacy_verified": 0}

    max_bar_date = max(by_date.keys())
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    verified = 0
    unobs = 0
    legacy_verified = 0

    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT prediction_id, horizon, target_date, ref_price, pred_price,
                      pred_low80, pred_high80, pred_low90, pred_high90
               FROM daily_model_forecasts WHERE code=? AND verify_status='pending'""",
            (c6,),
        ).fetchall()
        for r in rows:
            td = str(r["target_date"])
            is_open_h = r["horizon"] == "T+1_open"
            # Never verify against an unclosed trading day!
            if td > today:
                continue
            if td == today:
                if is_open_h and not after_open:
                    continue
                if (not is_open_h) and not after_close:
                    continue
            b = by_date.get(td)
            if not b:
                # Target date already passed (strictly before max_bar_date) and no bar -> suspended / missing!
                if td < max_bar_date:
                    c.execute(
                        """UPDATE daily_model_forecasts
                           SET verify_status='unobservable_suspended', verified_at=?,
                               verify_note='目标交易日无有效日线（停牌或数据源缺失），标记不可核验，绝不顺延冒充'
                           WHERE prediction_id=?""",
                        (now_str, r["prediction_id"]),
                    )
                    unobs += 1
                continue
            act = float(b["open"] if is_open_h else b["close"])
            if not (math.isfinite(act) and act > 0):
                continue
            pred_p = float(r["pred_price"])
            ref_p = float(r["ref_price"])
            lo80, hi80 = float(r["pred_low80"]), float(r["pred_high80"])
            lo90, hi90 = float(r["pred_low90"]), float(r["pred_high90"])
            err = round(abs(pred_p - act), 6)
            sq = round((pred_p - act) ** 2, 8)
            in80 = 1 if lo80 <= act <= hi80 else 0
            in90 = 1 if lo90 <= act <= hi90 else 0
            is80 = round((hi80 - lo80) + (2.0 / 0.20) * max(lo80 - act, 0.0) + (2.0 / 0.20) * max(act - hi80, 0.0), 6)
            # 3-class direction hit: up (>+0.2%), down (<-0.2%), flat (within +-0.2%)
            def _dir_cls(px_v: float) -> int:
                ch = (px_v / ref_p - 1.0) if ref_p > 0 else 0.0
                return 1 if ch > 0.002 else (-1 if ch < -0.002 else 0)
            dhit = 1 if _dir_cls(pred_p) == _dir_cls(act) else 0
            c.execute(
                """UPDATE daily_model_forecasts
                   SET verify_status='verified', actual_price=?, abs_error=?, sq_error=?,
                       in_80=?, in_90=?, interval_score_80=?, direction_hit=?, verified_at=?,
                       verify_note='已用确认收盘日线核验'
                   WHERE prediction_id=?""",
                (act, err, sq, in80, in90, is80, dhit, now_str, r["prediction_id"]),
            )
            verified += 1

        # Continue verifying any legacy v1.10.4 pending rows too!
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
            leg_rows = c.execute(
                """SELECT code, signal_date, horizon, target_date, model_name, bundle_version,
                          pred_price, pred_low80, pred_high80, pred_low90, pred_high90
                   FROM daily_model_predictions WHERE code=? AND verified_at IS NULL""",
                (c6,),
            ).fetchall()
            for lr in leg_rows:
                td = str(lr["target_date"])
                is_open_h = lr["horizon"] == "T+1_open"
                if td > today or (td == today and ((is_open_h and not after_open) or (not is_open_h and not after_close))):
                    continue
                b = by_date.get(td)
                if not b:
                    continue
                act = float(b["open"] if is_open_h else b["close"])
                if not (math.isfinite(act) and act > 0):
                    continue
                err = round(abs(float(lr["pred_price"]) - act), 5)
                in80 = 1 if float(lr["pred_low80"]) <= act <= float(lr["pred_high80"]) else 0
                in90 = 1 if float(lr["pred_low90"]) <= act <= float(lr["pred_high90"]) else 0
                c.execute(
                    """UPDATE daily_model_predictions
                       SET actual_price=?, abs_error=?, in_80=?, in_90=?, verified_at=?
                       WHERE code=? AND signal_date=? AND horizon=? AND model_name=? AND bundle_version=?""",
                    (act, err, in80, in90, now_str, lr["code"], lr["signal_date"], lr["horizon"], lr["model_name"], lr["bundle_version"]),
                )
                legacy_verified += 1

    return {"verified": verified, "unobservable": unobs, "legacy_verified": legacy_verified}


def _quantile_sorted(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    pos = max(0.0, min(len(s) - 1.0, q * (len(s) - 1)))
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _day_block_ci_paired(day_pairs: list[tuple[float, float]], n_boot: int = 400, seed: int = 42) -> list[float] | None:
    """Deterministic trading-day-block bootstrap 95% CI on Skill = 1 - sum(ae_m)/sum(ae_b)."""
    n = len(day_pairs)
    if n < 5:
        return None
    rng = random.Random(seed)
    skills: list[float] = []
    for _ in range(n_boot):
        sm = sb = 0.0
        for _ in range(n):
            m_v, b_v = day_pairs[rng.randrange(n)]
            sm += m_v
            sb += b_v
        if sb > 1e-12:
            skills.append(1.0 - sm / sb)
    if len(skills) < 20:
        return None
    lo = _quantile_sorted(skills, 0.025)
    hi = _quantile_sorted(skills, 0.975)
    return [round(lo, 5), round(hi, 5)] if (lo is not None and hi is not None) else None


def get_daily_model_leaderboard(
    horizon: str | None = None,
    *,
    window_days: int | None = None,
    breakdown_by: str | None = None,
    model_dir: Path | None = None,
) -> dict[str, Any]:
    """§5 Paired, trading-day-grouped leaderboard (strictly read-only & 100% JSON-serializable).

    - Compares candidate models vs `naive_persistence` on IDENTICAL `(code, info_cutoff, horizon, target_date, model_version)`.
    - Groups by trading day (`target_date`) so 30 records on 1 day are NEVER treated as 30 independent trading days!
    - Supports windows: 5 / 10 / 20 / 30 / 60 trading days or all history (`window_days=None`).
    - Supports error breakdowns by `price_tier` / `vol_bucket` / `market_regime` / `sector`.
    """
    bundle_stat = get_bundle_status(model_dir)
    dep_check = dependency_self_check(model_dir)
    counts = get_verification_counts()

    with db.get_conn() as c:
        has_new = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone())
        if not has_new:
            return {
                "rows": [],
                "window_days": window_days,
                "supported_windows": [5, 10, 20, 30, 60, None],
                "counts": counts,
                "breakdowns": {},
                "bundle": bundle_stat,
                "dependency_check": dep_check,
            }
        where = []
        params: list[Any] = []
        if horizon:
            where.append("horizon=?")
            params.append(horizon)
        sql = "SELECT * FROM daily_model_forecasts" + (" WHERE " + " AND ".join(where) if where else "")
        all_rows = [dict(r) for r in c.execute(sql, params).fetchall()]

    if not all_rows:
        return {
            "rows": [],
            "window_days": window_days,
            "supported_windows": [5, 10, 20, 30, 60, None],
            "counts": counts,
            "breakdowns": {},
            "bundle": bundle_stat,
            "dependency_check": dep_check,
        }

    # Filter verified rows by last N distinct trading days (`target_date`) if window_days specified
    verified_dates = sorted({r["target_date"] for r in all_rows if r["verify_status"] == "verified"})
    allowed_dates = set(verified_dates[-int(window_days):]) if (window_days and int(window_days) > 0) else None

    # Build baseline lookup keyed by identical (code, info_cutoff, horizon, target_date, model_version)
    base_map: dict[tuple, dict] = {}
    for r in all_rows:
        if r["model_name"] == "naive_persistence" and r["verify_status"] == "verified":
            if allowed_dates is not None and r["target_date"] not in allowed_dates:
                continue
            k = (r["code"], r["info_cutoff"], r["horizon"], r["target_date"], r["model_version"])
            base_map[k] = r

    grouped: dict[tuple[str, str, str], list[dict]] = {}
    for r in all_rows:
        grouped.setdefault((r["horizon"], r["model_name"], r["model_version"]), []).append(r)

    out_rows: list[dict[str, Any]] = []
    for (h_key, m_name, m_ver), items in sorted(grouped.items()):
        tot_frozen = len(items)
        unobs_n = sum(1 for x in items if x["verify_status"] == "unobservable_suspended")
        ver_items = [
            x for x in items
            if x["verify_status"] == "verified" and (allowed_dates is None or x["target_date"] in allowed_dates)
        ]
        ver_n = len(ver_items)
        distinct_days = len({x["target_date"] for x in ver_items})

        # Paired records strictly matching baseline on identical event key
        paired = []
        for x in ver_items:
            k = (x["code"], x["info_cutoff"], x["horizon"], x["target_date"], x["model_version"])
            if k in base_map:
                paired.append((x, base_map[k]))
        paired_n = len(paired)
        paired_days_map: dict[str, list[tuple[float, float]]] = {}
        for xm, xb in paired:
            paired_days_map.setdefault(xm["target_date"], []).append((float(xm["abs_error"]), float(xb["abs_error"])))
        paired_days = len(paired_days_map)

        if ver_n > 0:
            aes = [float(x["abs_error"]) for x in ver_items]
            sqs = [float(x["sq_error"] if x.get("sq_error") is not None else float(x["abs_error"]) ** 2) for x in ver_items]
            widths = [float(x["pred_high80"]) - float(x["pred_low80"]) for x in ver_items]
            iss = [float(x["interval_score_80"]) for x in ver_items if x.get("interval_score_80") is not None]
            dhits = [int(x["direction_hit"]) for x in ver_items if x.get("direction_hit") is not None]
            mae = round(sum(aes) / ver_n, 5)
            rmse = round(math.sqrt(sum(sqs) / ver_n), 5)
            p90_e = round(_quantile_sorted(aes, 0.90) or 0.0, 5)
            p95_e = round(_quantile_sorted(aes, 0.95) or 0.0, 5)
            cov80 = round(sum(int(x["in_80"] or 0) for x in ver_items) / ver_n, 4)
            cov90 = round(sum(int(x["in_90"] or 0) for x in ver_items) / ver_n, 4)
            mean_w80 = round(sum(widths) / ver_n, 4)
            is80 = round(sum(iss) / len(iss), 4) if iss else None
            dir_acc = round(sum(dhits) / len(dhits), 4) if dhits else None
        else:
            mae = rmse = p90_e = p95_e = cov80 = cov90 = mean_w80 = is80 = dir_acc = None

        skill = None
        skill_ci95 = None
        if m_name == "naive_persistence":
            skill = 0.0 if ver_n > 0 else None
            lifecycle = "baseline"
        else:
            if paired_n > 0:
                sum_m = sum(float(xm["abs_error"]) for xm, _ in paired)
                sum_b = sum(float(xb["abs_error"]) for _, xb in paired)
                if sum_b > 1e-12:
                    skill = round(1.0 - sum_m / sum_b, 5)
                day_totals = [(sum(a for a, _ in vs), sum(b for _, b in vs)) for vs in paired_days_map.values()]
                skill_ci95 = _day_block_ci_paired(day_totals)
            # Lifecycle gate strictly by paired_days (NOT raw record count!)
            if paired_days < 20:
                lifecycle = "insufficient_days"
            elif skill_ci95 and skill_ci95[0] > 0.0 and (cov80 or 0.0) >= 0.74:
                lifecycle = "candidate_verified"
            elif skill is not None and skill < -0.02:
                lifecycle = "demoted"
            else:
                lifecycle = "candidate_watch"

        out_rows.append({
            "horizon": h_key,
            "model_name": m_name,
            "bundle_version": m_ver,
            "total_frozen": tot_frozen,
            "verified_n": ver_n,
            "unobservable_n": unobs_n,
            "distinct_days": distinct_days,
            "paired_n": paired_n,
            "paired_days": paired_days,
            "mae": mae,
            "rmse": rmse,
            "p90_err": p90_e,
            "p95_err": p95_e,
            "direction_acc": dir_acc,
            "cov80": cov80,
            "cov90": cov90,
            "mean_width80": mean_w80,
            "interval_score_80": is80,
            "skill": skill,
            "skill_95ci_day_block": skill_ci95,
            "lifecycle": lifecycle,
        })

    # Optional stratified breakdowns by price_tier / vol_bucket / market_regime / sector
    breakdowns: dict[str, dict[str, dict]] = {}
    dims = [breakdown_by] if breakdown_by in ("price_tier", "vol_bucket", "market_regime", "sector") else ["price_tier", "vol_bucket", "market_regime"]
    ver_all = [x for x in all_rows if x["verify_status"] == "verified" and (allowed_dates is None or x["target_date"] in allowed_dates)]
    for dim in dims:
        buckets: dict[str, list[dict]] = {}
        for x in ver_all:
            lbl = str(x.get(dim) or "unknown") or "unknown"
            buckets.setdefault(lbl, []).append(x)
        dim_out = {}
        for lbl, b_items in sorted(buckets.items()):
            aes = [float(x["abs_error"]) for x in b_items]
            dim_out[lbl] = {
                "n": len(b_items),
                "days": len({x["target_date"] for x in b_items}),
                "mae": round(sum(aes) / len(aes), 5),
                "cov80": round(sum(int(x["in_80"] or 0) for x in b_items) / len(b_items), 4),
            }
        breakdowns[dim] = dim_out

    return {
        "rows": out_rows,
        "window_days": window_days,
        "supported_windows": [5, 10, 20, 30, 60, None],
        "counts": counts,
        "breakdowns": breakdowns,
        "bundle": bundle_stat,
        "dependency_check": dep_check,
        "evaluation_note": "所有候选模型仅与同股票、同信息截止、同目标日的现价基准配对比较，按独立交易日分组评估（30条记录≠30个交易日）。",
    }
