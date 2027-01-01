"""v1.10.4.2 Verified Daily Model Inference, Strict Forward Time-Admissibility,
Real Breadth Scope, Online Causal Rolling Conformal, and Paired Feature-Isolated Leaderboard.

Addresses GPT v1.10.4.2 audit items P0-1, P0-6, P1-7, P1-8, P1-9, P1-10:
- Strict Beijing-time + CN trading-calendar admissibility gate at GENERATION, VERIFICATION, and LEADERBOARD:
  - Pre-declared official daily-close freeze window: [signal_date 15:05:00, next_trading_day(signal_date) 09:25:00).
  - Expired targets (generated_at >= target_date target_time): REJECTED at generation, never written as forward.
  - Missed freeze window (09:25 <= generated_at < target_dt): tagged `late_forecast` (`forward_eligible=0`),
    never admitted into the official forward leaderboard.
  - Historical backfill: tagged `research_backfill` (`forward_eligible=0`), never admitted into forward scoring.
  - Suspicious/late pre-existing rows are NEVER deleted or overwritten; they are audited into `daily_forecast_audit`
    and excluded from formal scoring.
- Transparent market breadth: tracks exact scope, valid/total stock counts, coverage %, and NEVER caches missing/insufficient results.
- Dynamic exchange-aware price limits (10% mainboard / 20% ChiNext & STAR / 30% BSE / 5% ST).
- Online causal rolling conformal calibration: uses ONLY strictly matured (`target_date < signal_date`) official verified
  residuals when >= 40 distinct matured trading days exist; otherwise uses fixed `vol_normalized_conformal` baseline,
  recording exact calibration method, cutoff, sample count, day count, and version on every frozen row.
- Feature-mode-isolated (`full_18f` vs `degraded_17f_nobreadth`) paired leaderboard with 20-day preliminary watch &
  30-day candidate evaluation gate, full 2027 forward protocol metrics (1c/3c/5c/10c, 0.25%/0.5%/1%/2% rel hits,
  MAE/RMSE/P90/P95/Dir/Cov80/Width80/IS80/Skill+95%CI/prediction coverage), and 100% JSON-serializable status.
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

FORWARD_PROTOCOL_VERSION = "2027-forward-protocol-v1"
ROLLING_CONFORMAL_MIN_DAYS = 40
ROLLING_CONFORMAL_WINDOW_DAYS = 40
BJ_TZ = dt.timezone(dt.timedelta(hours=8))

_BUNDLE_CACHE: dict[str, dict[str, Any]] = {}
_BREADTH_CACHE: dict[str, dict[str, Any]] = {}


def _default_model_dir() -> Path:
    if (DEFAULT_MODEL_DIR_V11041 / "manifest.json").is_file():
        return DEFAULT_MODEL_DIR_V11041
    return DEFAULT_MODEL_DIR_V1104


def _bj_now(now_bj: dt.datetime | None = None) -> dt.datetime:
    if now_bj is None:
        return dt.datetime.now(BJ_TZ)
    return now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)


def _parse_bj_ts(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    s = str(raw).strip().replace("T", " ")[:19]
    if len(s) == 16:
        s += ":00"
    try:
        return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
    except ValueError:
        return None


def _log_forecast_error(code: str, msg: str, now_bj: dt.datetime | None = None) -> None:
    try:
        from .operations import event as op_event
        op_event("forecast", "FAILED", code or "", at=now_bj, correlation=str(msg)[:160])
    except Exception:
        pass


def _price_limit_pct(code: str, name: str = "") -> float:
    """Exchange-aware A-share daily price limit (not blindly hardcoded to 10% for all stocks)."""
    c6 = "".join(ch for ch in str(code or "") if ch.isdigit())[-6:]
    nm = str(name or "").upper()
    if "ST" in nm or "*ST" in nm:
        return 0.05
    if c6.startswith(("300", "301", "688", "689")):
        return 0.20
    if c6.startswith(("8", "43", "92")):
        return 0.30
    return 0.10


def classify_forecast_timeliness(
    signal_date: str,
    generated_at: str | dt.datetime,
    target_date: str,
    target_time: str,
    *,
    run_mode: str = "live",
) -> tuple[str, bool, str]:
    """Authoritative P0-1 time-admissibility gate shared by generation, verification, and leaderboard.

    Pre-declared official daily-close freeze window for `signal_date`:
      [signal_date 15:05:00, next_trading_day(signal_date) 09:25:00) Beijing time.

    Returns: `(record_class, forward_eligible, audit_reason)`.
    `record_class` is one of:
      - `official_forward`: generated inside official freeze window & before target -> eligible for formal forward leaderboard.
      - `late_forecast`: missed 09:25 pre-open freeze window, still strictly before target -> saved for observation ONLY, excluded from leaderboard.
      - `expired_target`: generated at or after target_date target_time -> REJECTED at generation, excluded from scoring.
      - `research_backfill`: explicit historical backfill -> excluded from formal forward leaderboard.
      - `invalid_clock`: missing/malformed timestamps, non-trading signal/target date, or generated before signal_date 15:00 close.
    """
    if run_mode == "research_backfill":
        return ("research_backfill", False, "历史研究回填(research_backfill)，不得计入正式前向排行榜")

    gen_dt = _bj_now(generated_at) if isinstance(generated_at, dt.datetime) else _parse_bj_ts(generated_at)
    if gen_dt is None:
        return ("invalid_clock", False, "生成时间戳格式无效")
    if not signal_date or not target_date or not ledger.trading(signal_date) or not ledger.trading(target_date):
        return ("invalid_clock", False, f"信号日({signal_date})或目标日({target_date})非有效A股交易日")

    t_hhmm = str(target_time or "15:00").strip()
    if len(t_hhmm) == 5:
        t_hhmm += ":00"
    target_dt = _parse_bj_ts(f"{target_date} {t_hhmm}")
    close_dt = _parse_bj_ts(f"{signal_date} 15:00:00")
    if target_dt is None or close_dt is None:
        return ("invalid_clock", False, "目标时刻或收盘截止时刻无效")

    if gen_dt < close_dt:
        return ("invalid_clock", False, f"生成时间({gen_dt.strftime('%Y-%m-%d %H:%M:%S')})早于信号日收盘({signal_date} 15:00:00)")
    if gen_dt >= target_dt:
        return ("expired_target", False, f"目标时刻({target_date} {t_hhmm})已过，禁止事后补造前向预测")

    nxt_td = ledger.next_day(signal_date)
    freeze_deadline = _parse_bj_ts(f"{nxt_td} 09:25:00") if nxt_td else target_dt
    if freeze_deadline is not None and gen_dt >= freeze_deadline:
        return (
            "late_forecast",
            False,
            f"错过预声明冻结窗口({signal_date} 15:05 ~ {nxt_td} 09:25前)，标注为迟到记录(late_forecast)且排除正式前向评分",
        )
    return ("official_forward", True, "")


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
            record_class TEXT NOT NULL DEFAULT 'official_forward',
            forward_eligible INTEGER NOT NULL DEFAULT 1,
            audit_status TEXT NOT NULL DEFAULT 'clean',
            audit_reason TEXT NOT NULL DEFAULT '',
            atr14_pct REAL,
            calibration_cutoff TEXT NOT NULL DEFAULT '',
            calibration_sample_n INTEGER NOT NULL DEFAULT 0,
            calibration_days INTEGER NOT NULL DEFAULT 0,
            calibration_version TEXT NOT NULL DEFAULT '',
            UNIQUE (code, info_cutoff, horizon, target_date, model_name, model_version)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_forecast_audit (
            prediction_id TEXT PRIMARY KEY,
            audit_status TEXT NOT NULL,
            reason TEXT NOT NULL,
            audited_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_dmf_code_status ON daily_model_forecasts(code, verify_status)",
        "CREATE INDEX IF NOT EXISTS idx_dmf_target_status ON daily_model_forecasts(target_date, verify_status)",
        "CREATE INDEX IF NOT EXISTS idx_dmf_horizon_model ON daily_model_forecasts(horizon, model_name, verify_status)",
    )
    extra_cols = (
        ("record_class", "TEXT NOT NULL DEFAULT 'official_forward'"),
        ("forward_eligible", "INTEGER NOT NULL DEFAULT 1"),
        ("audit_status", "TEXT NOT NULL DEFAULT 'clean'"),
        ("audit_reason", "TEXT NOT NULL DEFAULT ''"),
        ("atr14_pct", "REAL"),
        ("calibration_cutoff", "TEXT NOT NULL DEFAULT ''"),
        ("calibration_sample_n", "INTEGER NOT NULL DEFAULT 0"),
        ("calibration_days", "INTEGER NOT NULL DEFAULT 0"),
        ("calibration_version", "TEXT NOT NULL DEFAULT ''"),
    )

    def _apply(c):
        for s in stmts:
            c.execute(s)
        existing_cols = {r[1] for r in c.execute("PRAGMA table_info(daily_model_forecasts)")}
        for col_name, col_def in extra_cols:
            if col_name not in existing_cols:
                c.execute(f"ALTER TABLE daily_model_forecasts ADD COLUMN {col_name} {col_def}")

    if conn is not None:
        _apply(conn)
        return
    with db.get_conn() as c:
        _apply(c)


def audit_existing_forecasts(conn=None, *, now_bj: dt.datetime | None = None) -> dict[str, int]:
    """P0-1.7: Non-destructively audit pre-existing rows in `daily_model_forecasts` into `daily_forecast_audit`.
    NEVER deletes or mutates original prediction numbers/timestamps!
    """
    ts = _bj_now(now_bj).strftime("%Y-%m-%d %H:%M:%S")
    flagged = 0

    def _run(c):
        nonlocal flagged
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
            return
        ensure_schema(c)
        rows = c.execute(
            """SELECT f.prediction_id, f.data_source_date, f.generated_at, f.target_date, f.target_time, f.record_class
               FROM daily_model_forecasts f
               LEFT JOIN daily_forecast_audit a ON a.prediction_id = f.prediction_id
               WHERE a.prediction_id IS NULL"""
        ).fetchall()
        to_audit = []
        for r in rows:
            rc_saved = str(r["record_class"] or "official_forward")
            run_m = "research_backfill" if rc_saved == "research_backfill" else "live"
            rc, elig, reason = classify_forecast_timeliness(
                str(r["data_source_date"]), str(r["generated_at"]),
                str(r["target_date"]), str(r["target_time"]),
                run_mode=run_m,
            )
            if not elig:
                to_audit.append((r["prediction_id"], f"excluded_{rc}", reason, ts))
        if to_audit:
            c.executemany(
                "INSERT OR IGNORE INTO daily_forecast_audit(prediction_id, audit_status, reason, audited_at) VALUES (?,?,?,?)",
                to_audit,
            )
            flagged = len(to_audit)

    if conn is not None:
        _run(conn)
    else:
        with db.get_conn() as c:
            _run(c)
    return {"newly_audited": flagged}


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
    """Load verified model manifest + SHA-checked JSON weights + optional SHA-checked LightGBM/GBR pickle.
    NEVER loads an unverified PKL whose SHA-256 is missing or mismatched!
    """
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
    elif not pkl_expected_sha:
        pkl_error = "manifest 缺少 PKL SHA-256 摘要，拒绝加载来源不明的 PKL 文件"
    else:
        actual_psha = _sha256_file(pkl_path)
        if actual_psha != pkl_expected_sha:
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
    """Return a 100% JSON-serializable summary of model bundle & per-model activation status."""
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


def dependency_self_check(model_dir: Path | None = None, *, run_smoke_predict: bool = False) -> dict[str, Any]:
    """Startup & CLI self-check: Python/arch, manifest-locked dependency compatibility, SHA integrity, and optional live 4-model smoke test."""
    import sys
    b = get_bundle_status(model_dir)
    trained_deps = (b.get("manifest") or {}).get("dependencies") or {}
    installed = {
        "python": platform.python_version(),
        "python_executable": sys.executable,
        "arch": platform.machine(),
        "bits": platform.architecture()[0],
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
                f"scikit-learn 次版本不一致（训练 {trained_deps['scikit_learn']} vs 当前 {installed['scikit_learn']}），PKL 反序列化可能失败"
            )
    if missing:
        warnings_list.append(f"缺少可选树模型依赖: {', '.join(missing)}；可双击「安装量化依赖.bat」一键安装隔离环境")
    if b.get("pkl_error"):
        warnings_list.append(b["pkl_error"])

    smoke_result = None
    if run_smoke_predict and b.get("available"):
        # Build minimal deterministic synthetic bars ONLY for in-memory smoke verification (persist_frozen=False!)
        days = []
        d_cur = dt.date(2026, 12, 29)
        while len(days) < 80:
            ds = d_cur.isoformat()
            if ledger.trading(ds):
                days.append(ds)
            d_cur -= dt.timedelta(days=1)
        days.reverse()
        s_bars = [{"date": ds, "open": 10.0, "high": 10.2, "low": 9.8, "close": round(10.0 + 0.01 * (i % 5), 2), "volume": 50000.0, "confirmed_close": True} for i, ds in enumerate(days)]
        i_bars = [{"date": ds, "open": 3200.0, "high": 3220.0, "low": 3180.0, "close": round(3200.0 + 2.0 * (i % 5), 2), "volume": 1e8, "confirmed_close": True} for i, ds in enumerate(days)]
        try:
            sm = predict_parallel_t1_t3(
                "600000", s_bars, index_bars=i_bars, mkt_up_ratio=0.52, auto_compute_breadth=False,
                now_bj=dt.datetime(2026, 12, 29, 15, 30, 0, tzinfo=BJ_TZ),
                model_dir=model_dir, persist_frozen=False,
            )
            t3_models = list(((sm.get("horizons") or {}).get("T+3_close") or {}).get("models", {}).keys())
            smoke_result = {
                "ok": bool(sm.get("ok")) and not sm.get("runtime_errors"),
                "models_executed": t3_models,
                "all_four_executed": set(t3_models) == {"naive_persistence", "ridge", "gbr_l1", "lightgbm_l1"},
                "runtime_errors": sm.get("runtime_errors") or [],
            }
        except Exception as exc:
            smoke_result = {"ok": False, "models_executed": [], "all_four_executed": False, "error": f"{type(exc).__name__}: {exc}"}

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
        "smoke_predict": smoke_result,
        "warnings": warnings_list,
        "install_hint": "如需激活 GBR_L1 / LightGBM_L1，请在工作台目录双击运行「安装量化依赖.bat」并在独立隔离环境中安装锁定版本，然后重启工作台。",
    }


def compute_real_market_breadth(
    signal_date: str,
    *,
    min_stocks: int = 120,
    min_coverage_pct: float = 50.0,
    now_bj: dt.datetime | None = None,
) -> dict[str, Any]:
    """P1-8: Compute transparent real cross-sectional breadth (`mkt_up_ratio`) from local non-demo daily CSVs.

    - Scans ALL local stock CSVs (no hidden 800-stock silent truncation) and explicitly reports
      `total_local_stocks`, `valid_stocks`, `coverage_pct`, `scope_label`, `sampling_method`, `data_date`.
    - NEVER labels a partial local subset as full-market breadth.
    - NEVER permanently caches missing, stale, or insufficient results so newly synced CSVs take effect immediately!
    """
    if not signal_date:
        return {
            "ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "total_local_stocks": 0,
            "coverage_pct": 0.0, "scope_label": "missing", "sampling_method": "none",
            "data_date": "", "reason": "缺少信号日期",
        }
    ref_now = _bj_now(now_bj)
    today_str = ref_now.date().isoformat()
    can_cache_positive = (signal_date < today_str) or (signal_date == today_str and (ref_now.hour, ref_now.minute) >= (15, 30))

    cached = _BREADTH_CACHE.get(signal_date)
    if cached and cached.get("ok") and can_cache_positive:
        return dict(cached)

    try:
        from . import market_data as md
        codes = md.list_local_stock_codes()
    except Exception as exc:
        return {
            "ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "total_local_stocks": 0,
            "coverage_pct": 0.0, "scope_label": "error", "sampling_method": "none",
            "data_date": signal_date, "reason": f"读取本地日线目录失败: {exc}",
        }

    total_local = len(codes)
    if total_local == 0:
        return {
            "ok": False, "mkt_up_ratio": None, "sample_stocks": 0, "total_local_stocks": 0,
            "coverage_pct": 0.0, "scope_label": "empty_local_dir", "sampling_method": "full_local_scan",
            "data_date": signal_date, "reason": "本地无日线库，无法计算真实横截面广度（已切换17特征降级模型）",
        }

    up = 0
    valid_n = 0
    for c in codes:
        try:
            bars, is_demo = md.load_stock_bars(c, limit=15)
            if is_demo or not bars or len(bars) < 2:
                continue
            for i in range(len(bars) - 1, 0, -1):
                if str(bars[i].get("date") or "")[:10] == signal_date:
                    if bars[i].get("confirmed_close") is False:
                        break
                    c_now = float(bars[i].get("close") or 0)
                    c_prev = float(bars[i - 1].get("close") or 0)
                    if c_now > 0 and c_prev > 0:
                        valid_n += 1
                        if c_now > c_prev:
                            up += 1
                    break
        except Exception:
            continue

    cov_pct = round(100.0 * valid_n / total_local, 2) if total_local > 0 else 0.0
    scope_label = "local_mainboard_cohort" if total_local >= 400 else "local_partial_universe"
    if valid_n >= min_stocks and cov_pct >= min_coverage_pct:
        res = {
            "ok": True,
            "mkt_up_ratio": round(up / valid_n, 6),
            "sample_stocks": valid_n,
            "total_local_stocks": total_local,
            "coverage_pct": cov_pct,
            "scope_label": scope_label,
            "sampling_method": "full_local_scan",
            "data_date": signal_date,
            "reason": f"本地股票池({scope_label}) {signal_date} 真实收盘统计：{valid_n}/{total_local} 只（覆盖 {cov_pct}%，非交易所全A宣称）",
        }
        if can_cache_positive:
            _BREADTH_CACHE[signal_date] = dict(res)
        return res

    # NEVER cache negative/insufficient results!
    return {
        "ok": False,
        "mkt_up_ratio": None,
        "sample_stocks": valid_n,
        "total_local_stocks": total_local,
        "coverage_pct": cov_pct,
        "scope_label": scope_label,
        "sampling_method": "full_local_scan",
        "data_date": signal_date,
        "reason": f"本地 {signal_date} 有效收盘样本 {valid_n}/{total_local} 只（覆盖 {cov_pct}%，未达门槛 {min_stocks} 只且 ≥{min_coverage_pct}%），已切换17特征降级模型且不缓存失败状态",
    }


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


def _compute_causal_rolling_conformal_k(
    horizon: str,
    model_name: str,
    signal_date: str,
    h_num: int,
    *,
    min_days: int = ROLLING_CONFORMAL_MIN_DAYS,
    window_days: int = ROLLING_CONFORMAL_WINDOW_DAYS,
) -> dict[str, Any] | None:
    """P1-9: Online causal rolling conformal calibration using ONLY strictly matured (`target_date < signal_date`)
    official forward verified residuals from the last `window_days` distinct trading days.
    Returns None when distinct matured trading days < `min_days` (40) -> falls back to fixed vol-normalized conformal.
    """
    scale_h = math.sqrt(float(h_num))
    try:
        with db.get_conn() as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                return None
            ensure_schema(c)
            rows = c.execute(
                """SELECT f.target_date, f.pred_price, f.actual_price, f.atr14_pct, f.ref_price,
                          f.pred_high80, f.pred_low80
                   FROM daily_model_forecasts f
                   LEFT JOIN daily_forecast_audit a ON a.prediction_id = f.prediction_id
                   WHERE f.horizon=? AND f.model_name=? AND f.verify_status='verified'
                     AND f.record_class='official_forward' AND f.forward_eligible=1
                     AND a.prediction_id IS NULL
                     AND f.target_date < ?
                     AND f.actual_price IS NOT NULL AND f.actual_price > 0
                     AND f.pred_price > 0
                   ORDER BY f.target_date DESC""",
                (horizon, model_name, signal_date),
            ).fetchall()
    except Exception:
        return None

    if not rows:
        return None
    by_day: dict[str, list[float]] = {}
    for r in rows:
        td = str(r["target_date"])
        if len(by_day) >= window_days and td not in by_day:
            break
        act = float(r["actual_price"])
        pred = float(r["pred_price"])
        atr_val = float(r["atr14_pct"]) if (r["atr14_pct"] is not None and float(r["atr14_pct"]) > 0) else 0.025
        atr_eff = max(atr_val, 0.005)
        norm_err = abs(math.log(act / pred)) / (atr_eff * scale_h)
        if math.isfinite(norm_err):
            by_day.setdefault(td, []).append(norm_err)

    distinct_days = len(by_day)
    if distinct_days < min_days:
        return None
    scores = [s for vs in by_day.values() for s in vs]
    if len(scores) < min_days:
        return None
    k80 = _quantile_sorted(scores, 0.80)
    k90 = _quantile_sorted(scores, 0.90)
    if k80 is None or k90 is None:
        return None
    return {
        "k80": round(float(k80), 6),
        "k90": round(float(k90), 6),
        "band_method": "online_causal_rolling_conformal",
        "calibration_cutoff": max(by_day.keys()),
        "calibration_sample_n": len(scores),
        "calibration_days": distinct_days,
        "calibration_version": f"causal-rolling-{window_days}d-v1",
    }


def extract_causal_daily_features(
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    mkt_up_ratio: float | None = None,
    auto_compute_breadth: bool = True,
    now_bj: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compute exact causal daily features matching `v11041_study.py` strictly on completed bars <= as_of_date.
    NEVER substitutes 0.50 for missing breadth!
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
    dedup = {b["date"]: b for b in clean}
    clean = [dedup[k] for k in sorted(dedup.keys())]
    if len(clean) < 62:
        return {"ok": False, "reason_code": "insufficient_data", "reason": f"已完成历史日线不足({len(clean)}/62)"}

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

    breadth_val: float | None = None
    breadth_meta: dict[str, Any] = {"ok": False, "sample_stocks": 0, "total_local_stocks": 0, "coverage_pct": 0.0, "scope_label": "missing", "reason": "未提供广度"}
    if mkt_up_ratio is not None and 0.0 <= float(mkt_up_ratio) <= 1.0:
        breadth_val = float(mkt_up_ratio)
        breadth_meta = {"ok": True, "mkt_up_ratio": breadth_val, "sample_stocks": -1, "scope_label": "caller_supplied", "data_date": sig_date, "reason": "外部传入真实市场广度"}
    elif auto_compute_breadth:
        breadth_meta = compute_real_market_breadth(sig_date, now_bj=now_bj)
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


def expected_latest_completed_trading_day(now_bj: dt.datetime | None = None) -> str:
    """Authoritative latest CN trading day whose 15:00 close is already completed as of `now_bj`."""
    ref_now = _bj_now(now_bj)
    today = ref_now.date().isoformat()
    if ledger.trading(today) and (ref_now.hour, ref_now.minute) >= (15, 5):
        return today
    d = ref_now.date() - dt.timedelta(days=1)
    for _ in range(30):
        ds = d.isoformat()
        if ledger.trading(ds):
            return ds
        d -= dt.timedelta(days=1)
    return today


def predict_parallel_t1_t3(
    code: str,
    stock_bars: list[dict],
    *,
    index_bars: list[dict] | None = None,
    as_of_date: str | None = None,
    mkt_up_ratio: float | None = None,
    auto_compute_breadth: bool = True,
    sector: str = "",
    stock_name: str = "",
    now_bj: dt.datetime | None = None,
    model_dir: Path | None = None,
    persist_frozen: bool = True,
    run_mode: str = "live",
    use_online_rolling_conformal: bool = True,
    enforce_fresh_daily: bool = False,
    # Legacy kwargs retained for signature compatibility ONLY — never used to fake intraday re-anchoring!
    ref_price_override: float | None = None,
    anchor_trading_day: str | None = None,
) -> dict[str, Any]:
    """Run baseline + verified daily close models with strict P0-1 time admissibility & P0-6 truthful counters.

    - Expired targets (`now_bj >= target_date target_time`) are REJECTED (never inserted as new forward predictions!).
    - Missed pre-open freeze window (`next_day(signal_date) 09:25 <= now_bj < target_dt`) are tagged
      `record_class='late_forecast'`, `forward_eligible=0` (observation-only, NEVER admitted into official forward leaderboard!).
    - `persist_frozen=True` reports exact `new_frozen_count`, `reused_frozen_count`, `expired_rejected_count`,
      `late_forecast_count`, and `write_failed_count` (never conflating DB read-back with newly generated predictions!).
    """
    ref_now = _bj_now(now_bj)
    c6 = db.valid_code(code)
    bundle = load_model_bundle(model_dir)
    if not bundle.get("available"):
        return {
            "ok": False,
            "code": c6,
            "reason_code": "model_inactive",
            "reason": bundle.get("reason", "模型包未就绪"),
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
            "new_frozen_count": 0,
            "reused_frozen_count": 0,
            "expired_rejected_count": 0,
            "write_failed_count": 0,
        }

    eff_as_of = as_of_date or _select_completed_as_of_date(stock_bars, ref_now)
    feat = extract_causal_daily_features(
        stock_bars,
        index_bars=index_bars,
        as_of_date=eff_as_of,
        mkt_up_ratio=mkt_up_ratio,
        auto_compute_breadth=auto_compute_breadth,
        now_bj=ref_now,
    )
    if not feat.get("ok"):
        return {
            "ok": False,
            "code": c6,
            "reason_code": feat.get("reason_code", "insufficient_data"),
            "reason": feat.get("reason", "特征提取失败"),
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
            "new_frozen_count": 0,
            "reused_frozen_count": 0,
            "expired_rejected_count": 0,
            "write_failed_count": 0,
        }

    sig_date = feat["signal_date"]
    exp_latest = expected_latest_completed_trading_day(ref_now)
    if enforce_fresh_daily and run_mode == "live" and sig_date < exp_latest:
        return {
            "ok": False,
            "code": c6,
            "reason_code": "stale_data",
            "reason": f"本地日线已过期（最新 {sig_date} < 应完成交易日 {exp_latest}），拒绝冒充今日最新预测",
            "signal_date": sig_date,
            "expected_latest_date": exp_latest,
            "bundle_status": get_bundle_status(model_dir),
            "horizons": {},
            "new_frozen_count": 0,
            "reused_frozen_count": 0,
            "expired_rejected_count": 0,
            "write_failed_count": 0,
        }

    manifest = bundle["manifest"]
    jw = bundle["json_weights"]
    pkl = bundle.get("pkl_bundle")
    is_v11041 = bundle.get("format") == "v11041"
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
    lim_pct = _price_limit_pct(c6, stock_name)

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

    expired_rejected_count = 0
    late_forecast_count = 0

    # Pre-load any already-frozen records for this (code, info_cutoff, model_version) so we NEVER re-create expired rows,
    # while still honestly returning legitimately pre-frozen rows (e.g. frozen at 09:15, viewed at 14:30)!
    existing_frozen: dict[tuple[str, str, str], dict] = {}
    if persist_frozen:
        try:
            with db.get_conn() as c:
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                    ensure_schema(c)
                    for fr in c.execute(
                        """SELECT * FROM daily_model_forecasts
                           WHERE code=? AND info_cutoff=? AND model_version=?""",
                        (c6, info_cutoff, bundle_ver),
                    ).fetchall():
                        d_fr = dict(fr)
                        existing_frozen[(d_fr["horizon"], d_fr["target_date"], d_fr["model_name"])] = d_fr
        except Exception as exc:
            err_msg = f"读取已有冻结预测失败: {type(exc).__name__}: {exc}"
            runtime_errors.append(err_msg)
            _log_forecast_error(c6, err_msg, ref_now)

    reused_frozen_count = 0

    for h_key, h_num, tgt_time in (
        ("T+1_open", 1, "09:30"),
        ("T+1_close", 1, "15:00"),
        ("T+2_close", 2, "15:00"),
        ("T+3_close", 3, "15:00"),
    ):
        tgt_date = future_dates.get(h_num) or ""
        if not tgt_date:
            continue

        if is_v11041:
            h_jw = (jw.get(f"models_{'18f' if mode_key == '18f' else '17f'}") or {}).get(h_key)
        else:
            h_jw = (jw.get("horizons") or {}).get(h_key)
        if not h_jw:
            continue

        # Check timeliness BEFORE creating any new prediction for this horizon!
        rec_class, fwd_elig, time_reason = classify_forecast_timeliness(
            sig_date, ref_now, tgt_date, tgt_time, run_mode=run_mode,
        )

        preds_logr: dict[str, float] = {"naive_persistence": 0.0}
        if x_raw is not None and mode_key != "baseline_only":
            means = h_jw["scaler_mean"]
            scales = h_jw["scaler_scale"]
            x_std = [(xi - mi) / max(si, 1e-8) for xi, mi, si in zip(x_raw, means, scales)]
            ridge_est = float(h_jw["ridge_intercept"]) + sum(w * z for w, z in zip(h_jw["ridge_coef"], x_std))
            preds_logr["ridge"] = max(-0.30, min(0.30, ridge_est))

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
                                preds_logr[out_name] = max(-0.30, min(0.30, est))
                    except Exception as exc:
                        err_msg = f"{h_key} 树模型推断异常: {type(exc).__name__}: {exc}"
                        runtime_errors.append(err_msg)
                        _log_forecast_error(c6, err_msg, ref_now)

        bands_dict = h_jw.get("bands") or h_jw.get("cal_bands") or {}
        lim_up = round(p0 * ((1.0 + lim_pct) ** h_num), 2)
        lim_dn = max(0.01, round(p0 * ((1.0 - lim_pct) ** h_num), 2))
        scale_h = math.sqrt(float(h_num))

        m_out: dict[str, dict[str, Any]] = {}
        horizon_rejected: list[str] = []

        for m_name, logr in preds_logr.items():
            # 1. If ALREADY validly frozen in DB, ALWAYS return the exact frozen DB record (never overwrite or re-create)!
            ex = existing_frozen.get((h_key, tgt_date, m_name))
            if ex is not None:
                reused_frozen_count += 1
                rf_p = float(ex["ref_price"])
                pr_p = float(ex["pred_price"])
                m_out[m_name] = {
                    "prediction_id": ex["prediction_id"],
                    "model_name": m_name,
                    "model_version": ex["model_version"],
                    "feature_version": ex["feature_version"],
                    "feature_mode": ex["feature_mode"],
                    "model_status": ex["model_status"],
                    "generated_at": ex["generated_at"],
                    "info_cutoff": ex["info_cutoff"],
                    "data_source_date": ex["data_source_date"],
                    "anchor_time": ex["anchor_time"],
                    "target_date": ex["target_date"],
                    "target_time": ex["target_time"],
                    "ref_price": rf_p,
                    "pred_price": pr_p,
                    "pred_chg_pct": round((pr_p / rf_p - 1.0) * 100.0, 2) if rf_p > 0 else 0.0,
                    "low80": float(ex["pred_low80"]),
                    "high80": float(ex["pred_high80"]),
                    "low90": float(ex["pred_low90"]),
                    "high90": float(ex["pred_high90"]),
                    "band_method": ex["band_method"],
                    "calibration_cutoff": ex.get("calibration_cutoff") or "",
                    "calibration_sample_n": int(ex.get("calibration_sample_n") or 0),
                    "calibration_days": int(ex.get("calibration_days") or 0),
                    "calibration_version": ex.get("calibration_version") or "",
                    "record_class": ex.get("record_class") or "official_forward",
                    "forward_eligible": bool(ex.get("forward_eligible", 1)),
                    "verify_status": ex["verify_status"],
                    "actual_price": ex.get("actual_price"),
                    "abs_error": ex.get("abs_error"),
                    "verified_at": ex.get("verified_at"),
                    "frozen_from_db": True,
                }
                continue

            # 2. P0-1 HARD GATE: Expired target or invalid clock -> REJECT new prediction creation!
            #    (Protects against 14:30 adding a stock creating 09:30 forecast, post-close fabricating close forecast,
            #     or mid-day model activation back-creating expired sibling predictions!)
            if rec_class in ("expired_target", "invalid_clock"):
                expired_rejected_count += 1
                horizon_rejected.append(f"{m_name}: {time_reason}")
                continue

            if rec_class == "late_forecast":
                late_forecast_count += 1

            px = max(lim_dn, min(lim_up, round(p0 * math.exp(logr), 2)))
            b_key_candidates = {
                "naive_persistence": ("Persistence", "naive_persistence"),
                "ridge": ("Ridge", "ridge"),
                "gbr_l1": ("GBR_L1", "quantile_gbr"),
                "lightgbm_l1": ("LightGBM_L1", "lightgbm"),
            }.get(m_name, (m_name,))
            b_cfg = next((bands_dict[k] for k in b_key_candidates if k in bands_dict), {})

            # P1-9: Online causal rolling conformal (>= 40 matured distinct days) vs fixed vol-normalized baseline
            rc_cal = (
                _compute_causal_rolling_conformal_k(h_key, m_name, sig_date, h_num)
                if (use_online_rolling_conformal and run_mode == "live")
                else None
            )
            if rc_cal is not None:
                q80_log = float(rc_cal["k80"]) * atr_eff * scale_h
                q90_log = float(rc_cal["k90"]) * atr_eff * scale_h
                band_method = rc_cal["band_method"]
                cal_cutoff = rc_cal["calibration_cutoff"]
                cal_n = int(rc_cal["calibration_sample_n"])
                cal_days = int(rc_cal["calibration_days"])
                cal_ver = rc_cal["calibration_version"]
            elif "vol_norm_k80" in b_cfg and "vol_norm_k90" in b_cfg:
                q80_log = float(b_cfg["vol_norm_k80"]) * atr_eff * float(b_cfg.get("scale_h", scale_h))
                q90_log = float(b_cfg["vol_norm_k90"]) * atr_eff * float(b_cfg.get("scale_h", scale_h))
                band_method = "vol_normalized_conformal"
                cal_cutoff = "2025-12-26"
                cal_n = 24000
                cal_days = 55
                cal_ver = "v11041-fixed-volnorm"
            elif "q80_log" in b_cfg:
                q80_log = float(b_cfg["q80_log"])
                q90_log = float(b_cfg.get("q90_log", q80_log * 1.3))
                band_method = "global_split_conformal"
                cal_cutoff = "2025-12-26"
                cal_n = 24000
                cal_days = 55
                cal_ver = "v11041-fixed-global"
            else:
                q80_log = float(b_cfg.get("band80", 0.03 * scale_h))
                q90_log = float(b_cfg.get("band90", 0.05 * scale_h))
                band_method = "legacy_split_conformal"
                cal_cutoff = "2025-12-26"
                cal_n = 0
                cal_days = 0
                cal_ver = "v1104-legacy"

            lo80 = max(lim_dn, math.floor(p0 * math.exp(logr - q80_log) * 100.0 + 1e-9) / 100.0)
            hi80 = min(lim_up, math.ceil(p0 * math.exp(logr + q80_log) * 100.0 - 1e-9) / 100.0)
            lo90 = max(lim_dn, math.floor(p0 * math.exp(logr - q90_log) * 100.0 + 1e-9) / 100.0)
            hi90 = min(lim_up, math.ceil(p0 * math.exp(logr + q90_log) * 100.0 - 1e-9) / 100.0)
            st = "baseline" if m_name == "naive_persistence" else (
                "degraded_17f_research" if f_mode == "degraded_17f_nobreadth" else "experimental_research"
            )
            audit_st = "clean" if fwd_elig else f"excluded_{rec_class}"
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
                "calibration_cutoff": cal_cutoff,
                "calibration_sample_n": cal_n,
                "calibration_days": cal_days,
                "calibration_version": cal_ver,
                "record_class": rec_class,
                "forward_eligible": fwd_elig,
                "audit_status": audit_st,
                "audit_reason": time_reason,
                "verify_status": "pending",
                "frozen_from_db": False,
            }
            if persist_frozen:
                to_insert.append((
                    pred_id, c6, gen_at, info_cutoff, sig_date, anchor_time, tgt_date, tgt_time,
                    h_key, m_name, bundle_ver, feat_ver, f_mode, input_fp, data_sha,
                    p0_2, px, lo80, hi80, lo90, hi90, band_method, st,
                    price_tier, vol_bucket, regime, str(sector or ""),
                    rec_class, 1 if fwd_elig else 0, audit_st, time_reason,
                    round(float(feat["atr14_pct"]), 6), cal_cutoff, cal_n, cal_days, cal_ver,
                ))

        date_relation = "今日(尚未收盘)" if tgt_date == today_str else ("未来交易日" if tgt_date > today_str else "历史交易日")
        horizons_out[h_key] = {
            "target_date": tgt_date,
            "target_time": tgt_time,
            "date_relation": date_relation,
            "record_class": rec_class,
            "forward_eligible": fwd_elig,
            "rejected_models": horizon_rejected,
            "models": m_out,
        }

    new_frozen_count = 0
    write_failed_count = 0
    if persist_frozen and to_insert:
        try:
            with db.get_conn() as c:
                ensure_schema(c)
                for row_t in to_insert:
                    rc_ins = c.execute(
                        """INSERT OR IGNORE INTO daily_model_forecasts
                           (prediction_id, code, generated_at, info_cutoff, data_source_date, anchor_time,
                            target_date, target_time, horizon, model_name, model_version, feature_version,
                            feature_mode, input_fingerprint, data_sha256, ref_price, pred_price,
                            pred_low80, pred_high80, pred_low90, pred_high90, band_method, model_status,
                            price_tier, vol_bucket, market_regime, sector,
                            record_class, forward_eligible, audit_status, audit_reason,
                            atr14_pct, calibration_cutoff, calibration_sample_n, calibration_days, calibration_version)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        row_t,
                    ).rowcount
                    if rc_ins == 1:
                        new_frozen_count += 1
                    else:
                        reused_frozen_count += 1
                # Read back exact frozen rows so UI ALWAYS matches DB!
                frozen_rows = c.execute(
                    """SELECT * FROM daily_model_forecasts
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
                        "record_class": fr["record_class"],
                        "forward_eligible": bool(fr["forward_eligible"]),
                        "verify_status": fr["verify_status"],
                        "actual_price": fr["actual_price"],
                        "abs_error": fr["abs_error"],
                        "verified_at": fr["verified_at"],
                        "frozen_from_db": True,
                    })
        except Exception as exc:
            write_failed_count = len(to_insert)
            err_msg = f"日线模型预测冻结入库失败: {type(exc).__name__}: {exc}"
            runtime_errors.append(err_msg)
            _log_forecast_error(c6, err_msg, ref_now)

    active_now = list(dict.fromkeys(m for h in horizons_out.values() for m in h["models"].keys()))
    degradation_note = ""
    if f_mode == "baseline_only_no_index":
        degradation_note = "缺少上证指数已完成日线，已降级为现价基准（未向机器学习模型输入伪造零特征）"
    elif f_mode == "degraded_17f_nobreadth":
        degradation_note = f"缺少当日有效本地横截面广度（{feat['breadth_meta'].get('reason', '')}），已自动切换经样本外验证的17特征无广度降级模型（绝不填充默认0.50）"

    ok_flag = write_failed_count == 0
    return {
        "ok": ok_flag,
        "code": c6,
        "model_type_scope": "daily_close_only",
        "protocol_version": FORWARD_PROTOCOL_VERSION,
        "signal_date": sig_date,
        "data_source_date": sig_date,
        "info_cutoff": info_cutoff,
        "anchor_time": anchor_time,
        "generated_at": gen_at,
        "ref_price": p0_2,
        "price_limit_pct": lim_pct,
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
        "new_frozen_count": new_frozen_count,
        "reused_frozen_count": reused_frozen_count,
        "expired_rejected_count": expired_rejected_count,
        "late_forecast_count": late_forecast_count,
        "write_failed_count": write_failed_count,
        "horizons": horizons_out,
        "formal_trade_allowed": False,
        "intraday_model_scope_note": "本组为日线收盘模型（预声明冻结窗口为收盘15:05至次一交易日09:25前；迟到记录与过期目标绝不进入正式前向评分）。",
        "note": "基准与候选模型并行冻结留档并从数据库回读展示；绝不自动放宽硬止损或T+1风控。",
    }


def list_pending_codes() -> list[str]:
    """Return ALL codes with pending or temporarily-missing-data daily predictions (including sold or un-starred stocks!)."""
    codes: set[str] = set()
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                for r in c.execute(
                    "SELECT DISTINCT code FROM daily_model_forecasts WHERE verify_status IN ('pending', 'missing_data_retry')"
                ):
                    codes.add(str(r[0]))
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_predictions'").fetchone():
                for r in c.execute("SELECT DISTINCT code FROM daily_model_predictions WHERE verified_at IS NULL"):
                    codes.add(str(r[0]))
    except Exception as exc:
        _log_forecast_error("", f"查询待核验预测代码失败: {exc}")
    return sorted(codes)


def get_verification_counts() -> dict[str, int]:
    """Return summary counts of pending / verified / unobservable / missing_retry / late / audited forecasts (read-only)."""
    out = {
        "pending": 0, "verified": 0, "verified_official": 0, "verified_late_excluded": 0,
        "unobservable": 0, "missing_data_retry": 0, "total": 0,
        "legacy_pending": 0, "legacy_verified": 0,
    }
    try:
        with db.get_conn() as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone():
                cols = {r[1] for r in c.execute("PRAGMA table_info(daily_model_forecasts)")}
                has_rc = "record_class" in cols and "forward_eligible" in cols
                rc_expr = "record_class, forward_eligible" if has_rc else "'official_forward', 1"
                for row in c.execute(
                    f"SELECT verify_status, {rc_expr}, COUNT(*) FROM daily_model_forecasts GROUP BY 1, 2, 3"
                ):
                    st, rc, elig, cnt = row[0], row[1], int(row[2] or 0), int(row[3] or 0)
                    out["total"] += cnt
                    if st == "pending":
                        out["pending"] += cnt
                    elif st == "missing_data_retry":
                        out["missing_data_retry"] += cnt
                        out["pending"] += cnt
                    elif st == "verified":
                        out["verified"] += cnt
                        if rc == "official_forward" and elig == 1:
                            out["verified_official"] += cnt
                        else:
                            out["verified_late_excluded"] += cnt
                    else:
                        out["unobservable"] += cnt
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
    data_source_error: bool = False,
) -> dict[str, int]:
    """P0-1.6 & P0-2: Strictly verify pending predictions ONLY against confirmed closed daily bars.

    - Independently audits time-admissibility on every row before verification (`classify_forecast_timeliness`):
      late/backfill/expired rows are tagged in `daily_forecast_audit` and NEVER promoted to official forward scores!
    - Cleanly separates:
      1. Confirmed suspension (`td < max_bar_date` with real non-demo bars existing strictly AFTER `td`) -> `unobservable_suspended`.
      2. Temporarily missing / stale local data (`td > max_bar_date` or `data_source_error=True`) -> `missing_data_retry`
         so once real data is later refreshed, it automatically re-verifies!
    """
    ref_now = _bj_now(now_bj)
    today = ref_now.date().isoformat()
    after_close = (ref_now.hour, ref_now.minute) >= (15, 5)
    after_open = (ref_now.hour, ref_now.minute) >= (9, 31)
    c6 = db.valid_code(code)

    by_date: dict[str, dict] = {}
    suspended_dates: set[str] = set()
    for b in stock_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d:
            continue
        if b.get("suspended") or (b.get("volume") is not None and float(b.get("volume") or 0) <= 0):
            suspended_dates.add(d)
            continue
        if float(b.get("close") or 0) <= 0:
            continue
        by_date[d] = b

    if not by_date and not suspended_dates:
        return {"verified": 0, "verified_official": 0, "unobservable": 0, "missing_data_retry": 0, "audited_excluded": 0, "legacy_verified": 0}

    max_bar_date = max(by_date.keys()) if by_date else ""
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")
    verified = 0
    verified_official = 0
    unobs = 0
    missing_retry = 0
    audited_excluded = 0
    legacy_verified = 0

    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT prediction_id, horizon, data_source_date, generated_at, target_date, target_time,
                      ref_price, pred_price, pred_low80, pred_high80, pred_low90, pred_high90,
                      record_class, forward_eligible, verify_status
               FROM daily_model_forecasts
               WHERE code=? AND verify_status IN ('pending', 'missing_data_retry')""",
            (c6,),
        ).fetchall()
        for r in rows:
            td = str(r["target_date"])
            is_open_h = r["horizon"] == "T+1_open"

            # Independent P0-1 time-admissibility check at verification entry!
            rc_saved = str(r["record_class"] or "official_forward")
            run_m = "research_backfill" if rc_saved == "research_backfill" else "live"
            rc_chk, elig_chk, time_reason = classify_forecast_timeliness(
                str(r["data_source_date"]), str(r["generated_at"]),
                td, str(r["target_time"]), run_mode=run_m,
            )
            if not elig_chk:
                c.execute(
                    "INSERT OR IGNORE INTO daily_forecast_audit(prediction_id, audit_status, reason, audited_at) VALUES (?,?,?,?)",
                    (r["prediction_id"], f"excluded_{rc_chk}", time_reason, now_str),
                )
                audited_excluded += 1

            # Never verify against an unclosed trading day!
            if td > today:
                continue
            if td == today:
                if is_open_h and not after_open:
                    continue
                if (not is_open_h) and not after_close:
                    continue

            b = by_date.get(td)
            if (td in suspended_dates) or not b:
                # Distinguish confirmed suspension (explicit suspended/zero-volume bar OR real bars exist strictly AFTER td)
                # vs temporarily stale/missing local data!
                if (td in suspended_dates) or ((not data_source_error) and max_bar_date and td < max_bar_date):
                    c.execute(
                        """UPDATE daily_model_forecasts
                           SET verify_status='unobservable_suspended', verified_at=?,
                               verify_note='目标交易日停牌或无有效成交（已确认停牌），标记不可核验，绝不顺延冒充'
                           WHERE prediction_id=?""",
                        (now_str, r["prediction_id"]),
                    )
                    unobs += 1
                elif r["verify_status"] != "missing_data_retry":
                    c.execute(
                        """UPDATE daily_model_forecasts
                           SET verify_status='missing_data_retry',
                               verify_note='本地日线尚未同步至目标日或数据源暂异常，待真实数据补齐后重新核验'
                           WHERE prediction_id=?""",
                        (r["prediction_id"],),
                    )
                    missing_retry += 1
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

            def _dir_cls(px_v: float) -> int:
                ch = (px_v / ref_p - 1.0) if ref_p > 0 else 0.0
                return 1 if ch > 0.002 else (-1 if ch < -0.002 else 0)

            dhit = 1 if _dir_cls(pred_p) == _dir_cls(act) else 0
            note = "已用确认收盘日线核验（正式前向有效）" if elig_chk else f"已核验但已排除正式排行榜（{time_reason}）"
            c.execute(
                """UPDATE daily_model_forecasts
                   SET verify_status='verified', actual_price=?, abs_error=?, sq_error=?,
                       in_80=?, in_90=?, interval_score_80=?, direction_hit=?, verified_at=?,
                       verify_note=?, audit_status=?, audit_reason=?, forward_eligible=?
                   WHERE prediction_id=?""",
                (
                    act, err, sq, in80, in90, is80, dhit, now_str, note,
                    "clean" if elig_chk else f"excluded_{rc_chk}",
                    "" if elig_chk else time_reason,
                    1 if elig_chk else 0,
                    r["prediction_id"],
                ),
            )
            verified += 1
            if elig_chk:
                verified_official += 1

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

    return {
        "verified": verified,
        "verified_official": verified_official,
        "unobservable": unobs,
        "missing_data_retry": missing_retry,
        "audited_excluded": audited_excluded,
        "legacy_verified": legacy_verified,
    }


def _day_block_ci_paired(day_pairs: list[tuple[float, float]], n_boot: int = 400, seed: int = 42) -> list[float] | None:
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
    feature_mode: str | None = None,
    model_dir: Path | None = None,
) -> dict[str, Any]:
    """P0-1.6 + P1-7 + P1-10: Strictly read-only, time-audited, feature-mode-isolated, paired day-grouped leaderboard.

    - Independently re-verifies every row's time admissibility (`classify_forecast_timeliness`);
      late_forecast / research_backfill / expired_target / audited rows NEVER enter formal scoring!
    - Separates `full_18f` and `degraded_17f_nobreadth` cleanly (never mixes feature versions!).
    - Lifecycle gates: `<20` paired days -> `insufficient_days`; `20..29` -> `preliminary_watch`;
      `>=30` paired days -> `candidate_verified` / `candidate_watch` / `demoted`.
    """
    bundle_stat = get_bundle_status(model_dir)
    dep_check = dependency_self_check(model_dir)
    counts = get_verification_counts()

    with db.get_conn() as c:
        has_new = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_model_forecasts'").fetchone())
        if not has_new:
            return {
                "protocol_version": FORWARD_PROTOCOL_VERSION,
                "rows": [],
                "excluded_counts": {"late_forecast": 0, "research_backfill": 0, "expired_target": 0, "invalid_clock": 0, "audited_table": 0},
                "window_days": window_days,
                "supported_windows": [5, 10, 20, 30, 60, None],
                "counts": counts,
                "breakdowns": {},
                "bundle": bundle_stat,
                "dependency_check": dep_check,
            }
        has_audit_tbl = bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_forecast_audit'").fetchone())
        audited_ids = (
            {r[0] for r in c.execute("SELECT prediction_id FROM daily_forecast_audit").fetchall()}
            if has_audit_tbl
            else set()
        )
        where = []
        params: list[Any] = []
        if horizon:
            where.append("horizon=?")
            params.append(horizon)
        if feature_mode:
            where.append("feature_mode=?")
            params.append(feature_mode)
        sql = "SELECT * FROM daily_model_forecasts" + (" WHERE " + " AND ".join(where) if where else "")
        raw_rows = [dict(r) for r in c.execute(sql, params).fetchall()]

    excluded_counts = {"late_forecast": 0, "research_backfill": 0, "expired_target": 0, "invalid_clock": 0, "audited_table": 0}
    eligible_rows: list[dict] = []
    for r in raw_rows:
        rc_saved = str(r.get("record_class") or "official_forward")
        if int(r.get("forward_eligible", 1) or 0) != 1 or rc_saved != "official_forward":
            excluded_counts[rc_saved if rc_saved in excluded_counts else "late_forecast"] += 1
            continue
        if r["prediction_id"] in audited_ids:
            excluded_counts["audited_table"] += 1
            continue
        # Independent re-verification of timestamps at leaderboard read time (P0-1.6)!
        rc_chk, elig_chk, _ = classify_forecast_timeliness(
            str(r.get("data_source_date") or ""), str(r.get("generated_at") or ""),
            str(r.get("target_date") or ""), str(r.get("target_time") or "15:00"),
            run_mode="live",
        )
        if not elig_chk:
            excluded_counts[rc_chk if rc_chk in excluded_counts else "invalid_clock"] += 1
            continue
        eligible_rows.append(r)

    if not eligible_rows:
        return {
            "protocol_version": FORWARD_PROTOCOL_VERSION,
            "rows": [],
            "excluded_counts": excluded_counts,
            "window_days": window_days,
            "supported_windows": [5, 10, 20, 30, 60, None],
            "counts": counts,
            "breakdowns": {},
            "bundle": bundle_stat,
            "dependency_check": dep_check,
        }

    verified_dates = sorted({r["target_date"] for r in eligible_rows if r["verify_status"] == "verified"})
    allowed_dates = set(verified_dates[-int(window_days):]) if (window_days and int(window_days) > 0) else None

    # Pair strictly on identical (code, info_cutoff, horizon, target_date, model_version, feature_mode)!
    base_map: dict[tuple, dict] = {}
    for r in eligible_rows:
        if r["model_name"] == "naive_persistence" and r["verify_status"] == "verified":
            if allowed_dates is not None and r["target_date"] not in allowed_dates:
                continue
            k = (r["code"], r["info_cutoff"], r["horizon"], r["target_date"], r["model_version"], r.get("feature_mode") or "full_18f")
            base_map[k] = r

    # P1-7: Separate groups strictly by (horizon, model_name, model_version, feature_mode)!
    grouped: dict[tuple[str, str, str, str], list[dict]] = {}
    for r in eligible_rows:
        fm = str(r.get("feature_mode") or "full_18f")
        grouped.setdefault((r["horizon"], r["model_name"], r["model_version"], fm), []).append(r)

    out_rows: list[dict[str, Any]] = []
    for (h_key, m_name, m_ver, f_mode), items in sorted(grouped.items()):
        tot_frozen = len(items)
        unobs_n = sum(1 for x in items if x["verify_status"] == "unobservable_suspended")
        retry_n = sum(1 for x in items if x["verify_status"] == "missing_data_retry")
        ver_items = [
            x for x in items
            if x["verify_status"] == "verified" and (allowed_dates is None or x["target_date"] in allowed_dates)
        ]
        ver_n = len(ver_items)
        distinct_days = len({x["target_date"] for x in ver_items})
        matured_total = ver_n + unobs_n + retry_n
        pred_cov_pct = round(100.0 * ver_n / matured_total, 2) if matured_total > 0 else None

        paired = []
        for x in ver_items:
            k = (x["code"], x["info_cutoff"], x["horizon"], x["target_date"], x["model_version"], str(x.get("feature_mode") or "full_18f"))
            if k in base_map:
                paired.append((x, base_map[k]))
        paired_n = len(paired)
        paired_days_map: dict[str, list[tuple[float, float]]] = {}
        for xm, xb in paired:
            paired_days_map.setdefault(xm["target_date"], []).append((float(xm["abs_error"]), float(xb["abs_error"])))
        paired_days = len(paired_days_map)

        if ver_n > 0:
            aes = [float(x["abs_error"]) for x in ver_items]
            rels = [float(x["abs_error"]) / max(float(x["actual_price"]), 1e-6) for x in ver_items if x.get("actual_price")]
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
            hit_1c = round(sum(1 for e in aes if e <= 0.01 + 1e-9) / ver_n, 4)
            hit_3c = round(sum(1 for e in aes if e <= 0.03 + 1e-9) / ver_n, 4)
            hit_5c = round(sum(1 for e in aes if e <= 0.05 + 1e-9) / ver_n, 4)
            hit_10c = round(sum(1 for e in aes if e <= 0.10 + 1e-9) / ver_n, 4)
            rel_025 = round(sum(1 for r in rels if r <= 0.0025) / len(rels), 4) if rels else None
            rel_050 = round(sum(1 for r in rels if r <= 0.0050) / len(rels), 4) if rels else None
            rel_100 = round(sum(1 for r in rels if r <= 0.0100) / len(rels), 4) if rels else None
            rel_200 = round(sum(1 for r in rels if r <= 0.0200) / len(rels), 4) if rels else None
        else:
            mae = rmse = p90_e = p95_e = cov80 = cov90 = mean_w80 = is80 = dir_acc = None
            hit_1c = hit_3c = hit_5c = hit_10c = rel_025 = rel_050 = rel_100 = rel_200 = None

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
            # P1-7: 20 trading days = preliminary watch; >= 30 paired trading days for formal candidate evaluation!
            if paired_days < 20:
                lifecycle = "insufficient_days"
            elif paired_days < 30:
                lifecycle = "preliminary_watch"
            elif skill_ci95 and skill_ci95[0] > 0.0 and (cov80 or 0.0) >= 0.74:
                lifecycle = "candidate_verified"
            elif skill is not None and skill < -0.02:
                lifecycle = "demoted"
            else:
                lifecycle = "candidate_watch"

        band_methods = sorted({str(x.get("band_method") or "") for x in ver_items if x.get("band_method")})
        out_rows.append({
            "horizon": h_key,
            "model_name": m_name,
            "bundle_version": m_ver,
            "feature_mode": f_mode,
            "band_methods": band_methods,
            "total_frozen": tot_frozen,
            "verified_n": ver_n,
            "unobservable_n": unobs_n,
            "missing_retry_n": retry_n,
            "prediction_coverage_pct": pred_cov_pct,
            "distinct_days": distinct_days,
            "paired_n": paired_n,
            "paired_days": paired_days,
            "mae": mae,
            "rmse": rmse,
            "p90_err": p90_e,
            "p95_err": p95_e,
            "hit_1c": hit_1c,
            "hit_3c": hit_3c,
            "hit_5c": hit_5c,
            "hit_10c": hit_10c,
            "rel_hit_025": rel_025,
            "rel_hit_050": rel_050,
            "rel_hit_100": rel_100,
            "rel_hit_200": rel_200,
            "direction_acc": dir_acc,
            "cov80": cov80,
            "cov90": cov90,
            "mean_width80": mean_w80,
            "interval_score_80": is80,
            "skill": skill,
            "skill_95ci_day_block": skill_ci95,
            "lifecycle": lifecycle,
        })

    breakdowns: dict[str, dict[str, dict]] = {}
    dims = [breakdown_by] if breakdown_by in ("price_tier", "vol_bucket", "market_regime", "sector") else ["price_tier", "vol_bucket", "market_regime", "sector"]
    ver_all = [x for x in eligible_rows if x["verify_status"] == "verified" and (allowed_dates is None or x["target_date"] in allowed_dates)]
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
        "protocol_version": FORWARD_PROTOCOL_VERSION,
        "rows": out_rows,
        "excluded_counts": excluded_counts,
        "window_days": window_days,
        "supported_windows": [5, 10, 20, 30, 60, None],
        "counts": counts,
        "breakdowns": breakdowns,
        "bundle": bundle_stat,
        "dependency_check": dep_check,
        "evaluation_note": (
            "严格执行2027前向协议：按特征模式(full_18f/degraded_17f)独立分组并同口径配对现价基准；"
            "迟到记录、历史回填与过期目标自动排除；20交易日仅作初步观察，≥30独立配对交易日才允许候选评价，绝不自动改写正式策略。"
        ),
    }
