"""v1.10.6.1 Eastern Numerology Quant Research Lab (东方象数量化实验室) — Consistency, Causality & Isolation Closure.

Key v1.10.6.1 Guarantees:
1. Exact Train–Online Parity: loads SHA-256 verified JSON model bundle (`eastern_models_bundle_v11061.json`)
   and runs identical pure-Python StandardScaler + Ridge + softmax(LogisticRegression) + Calib q80 conformal
   intervals (<1e-9 parity with offline sklearn backtest, zero sklearn runtime dependency!). Any rule-only
   fallback uses a distinct independent `rule-fallback-v1` version and NEVER cites trained-bundle accuracy.
2. Independent Index & Sector Data Entry: independently loads `sh000001`, `sz399001`, `sz399006`, `sh000300`,
   `sh000852` (NEVER substitutes `sh000001` for another index!) with independent index & sector verification.
3. Strict Server-Clock Causality: external API freeze for `forward_2027` strictly rejects client-supplied
   historical `now_bj`; separates `generated_at`, `data_cutoff_at`, `target_date`/`target_time`, `verified_at`;
   rejects demo/stale/suspended/unverified-basis/insufficient data before freezing; `frozen_count` equals
   exact inserted row count (`cur.rowcount`).
4. Complete 19-Task Matrix: true causal intraday rolling minute forecasts (5/15/30/60m) strictly separated
   from full-day reference curves; complete-day (>=235 unique trading minutes) High/Low time-window verification
   with 5/15/30/60m time hit & joint price+time hit; full-window multi-day custom target verification distinguishing
   `hit`, `not_hit`, `pending_unmatured`, `insufficient_data`, and `same_bar_unknown`.
5. Multi-Dimensional 7-Model Independent Leaderboard: slices by model_version, task_key, subject, horizon,
   session_group, price_tier, market_regime, ab_type; never mixes tasks/horizons; counts 100-day promotion
   gate strictly by distinct `signal_trade_date`; includes paired 7-model stats, day-block 95% CI, and Holm-Bonferroni.
6. Isolated `eastern_lab.db` with online SQLite backup/restore + SHA-256 verification; zero mutation of
   official ledger (`storage.VERSION = "1.8.0"`); `formal_linkage_enabled` hard-locked False.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import random
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import (
    db,
    eastern_calendar as ecal,
    eastern_engines as eeng,
    ledger,
    market_data as md,
    minute_archive as ma,
)

LAB_VERSION = "1.10.6.1-lab-v2"
FORWARD_PROTOCOL_ID = "eastern-forward-protocol-v1"
PROMOTION_MIN_TRADING_DAYS = 100
HL_TIE_RULE = "first_occurrence_minute"
FLAT_THRESH = 0.003
COMPLETE_MINUTE_DAY_MIN_BARS = 235
EXPECTED_TRADING_MINUTES_240: tuple[str, ...] = tuple(
    [f"{(9 * 60 + 31 + i) // 60:02d}:{(9 * 60 + 31 + i) % 60:02d}" for i in range(120)]
    + [f"{(13 * 60 + 1 + i) // 60:02d}:{(13 * 60 + 1 + i) % 60:02d}" for i in range(120)]
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BUNDLE_PATH = REPO_ROOT / "docs" / "reports" / "v11061" / "eastern_models_bundle_v11061.json"
PARITY_REPORT_PATH = REPO_ROOT / "docs" / "reports" / "v11061" / "v11061_eastern_parity_report.json"
LEGACY_BACKTEST_PATH = REPO_ROOT / "docs" / "reports" / "v1106" / "v1106_eastern_backtest_report.json"

EASTERN_MODELS: dict[str, dict[str, Any]] = {
    "E0_random_seeded": {
        "id": "E0_random_seeded", "short": "E0", "name": "E0 · 固定种子随机对照",
        "category": "control", "version": "v1.10.6.1-e0-rand-v1",
        "uses_financial_data": False, "uses_eastern_features": False,
        "formula_desc": "基于 (标的, 截点, 任务, 周期) SHA-256 固定种子的零技能对照基准。",
        "input_features": ["deterministic_seed", "observable_atr_scale_only"],
    },
    "E1_calendar_control": {
        "id": "E1_calendar_control", "short": "E1", "name": "E1 · 普通日历与节气对照",
        "category": "control", "version": "v1.10.6.1-trained-bundle-v1:E1_calendar_control",
        "uses_financial_data": False, "uses_eastern_features": False,
        "formula_desc": "与历史回测完全一致的 StandardScaler+Ridge+LogisticRegression（仅含星期/月份/节气周期特征，不含术数）。",
        "input_features": ["cal_wd_sin", "cal_wd_cos", "cal_m_sin", "cal_m_cos", "cal_term_sin", "cal_term_cos"],
    },
    "E2_meihua_only": {
        "id": "E2_meihua_only", "short": "E2", "name": "E2 · 梅花易数独立模型",
        "category": "eastern_pure", "version": "v1.10.6.1-trained-bundle-v1:E2_meihua_only",
        "uses_financial_data": False, "uses_eastern_features": True,
        "formula_desc": "与历史回测同权重的梅花易数（shaoyong-time-v1）12维特征训练模型；绝不凭股票代码数字编造股价。",
        "input_features": list(eeng.compute_meihua("2027-01-05 09:15:00")["features"].keys()),
    },
    "E3_qimen_only": {
        "id": "E3_qimen_only", "short": "E3", "name": "E3 · 奇门遁甲独立模型",
        "category": "eastern_pure", "version": "v1.10.6.1-trained-bundle-v1:E3_qimen_only",
        "uses_financial_data": False, "uses_eastern_features": True,
        "formula_desc": "与历史回测同权重的时家转盘拆补奇门（shijia-zhuanpan-chaibu-v1）20维特征训练模型。",
        "input_features": list(eeng.compute_qimen("2027-01-05 09:15:00")["features"].keys()),
    },
    "E4_eastern_combined": {
        "id": "E4_eastern_combined", "short": "E4", "name": "E4 · 梅花+先天八卦+奇门综合模型",
        "category": "eastern_combined", "version": "v1.10.6.1-trained-bundle-v1:E4_eastern_combined",
        "uses_financial_data": False, "uses_eastern_features": True,
        "formula_desc": "与历史回测同权重的去重44维东方象数综合模型（梅花12+先天八卦正交12+奇门20，零重复计权）。",
        "input_features": ["meihua_12", "xiantian_bagua_orthogonal_12_dedup", "qimen_20"],
    },
    "E5_financial_quant_baseline": {
        "id": "E5_financial_quant_baseline", "short": "E5", "name": "E5 · 纯金融量化基准",
        "category": "financial_baseline", "version": "v1.10.6.1-trained-bundle-v1:E5_financial_quant_baseline",
        "uses_financial_data": True, "uses_eastern_features": False,
        "formula_desc": "与历史回测同权重的7维事前金融特征训练模型（不改动原有正式四日线模型）。",
        "input_features": ["ret_1d", "ret_5d", "ret_20d", "ma20_gap", "atr14_pct", "vol_ratio5", "pos_l5_pct"],
    },
    "E6_fusion_financial_eastern": {
        "id": "E6_fusion_financial_eastern", "short": "E6", "name": "E6 · 金融量化+东方象数融合模型",
        "category": "fusion", "version": "v1.10.6.1-trained-bundle-v1:E6_fusion_financial_eastern",
        "uses_financial_data": True, "uses_eastern_features": True,
        "formula_desc": "与历史回测同权重的51维融合训练模型（E5金融7维+E4去重象数44维），严格检验相对E5与E1的增量价值。",
        "input_features": ["e5_financial_7", "e4_eastern_dedup_44"],
    },
}

# All 19 Fine-Grained Research Tasks with Explicit Implementation, Freeze, Verify, Stats & UI Audit Matrix (§4)
TASK_CATALOG_19: list[dict[str, Any]] = [
    {"id": 1,  "key": "index_today_dir",          "name": "1. 大盘当日方向与涨跌幅",         "scope": "index",  "horizon_group": "daily",         "mode": "trained_bundle_verified",       "data_entry": "independent_index_loader", "freeze": True, "verify": True, "stats": True, "ui_tab": "index_sector"},
    {"id": 2,  "key": "index_multi_dir",          "name": "2. 大盘未来1/2/3/5/10日方向",     "scope": "index",  "horizon_group": "multi_day",     "mode": "trained_bundle_verified",       "data_entry": "independent_index_loader", "freeze": True, "verify": True, "stats": True, "ui_tab": "index_sector"},
    {"id": 3,  "key": "sector_strength",          "name": "3. 行业板块强弱",                 "scope": "sector", "horizon_group": "daily",         "mode": "data_gated_honest",             "data_entry": "sector_constituents_raw",  "freeze": True, "verify": True, "stats": True, "ui_tab": "index_sector"},
    {"id": 4,  "key": "stock_today_open",         "name": "4. 个股当日开盘价",               "scope": "stock",  "horizon_group": "daily",         "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "stock"},
    {"id": 5,  "key": "stock_today_close",        "name": "5. 个股当日收盘价",               "scope": "stock",  "horizon_group": "daily",         "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "stock"},
    {"id": 6,  "key": "stock_today_high",         "name": "6. 个股当日最高价",               "scope": "stock",  "horizon_group": "daily",         "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "intraday_hl"},
    {"id": 7,  "key": "stock_today_low",          "name": "7. 个股当日最低价",               "scope": "stock",  "horizon_group": "daily",         "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "intraday_hl"},
    {"id": 8,  "key": "stock_next_1_10d_prices",  "name": "8. 个股未来1～10日逐日价格",      "scope": "stock",  "horizon_group": "multi_day",     "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "multi_day"},
    {"id": 9,  "key": "intraday_minute_horizon",  "name": "9. 盘中5/15/30/60分钟滚动预测",   "scope": "stock",  "horizon_group": "minute_rolling","mode": "experimental_deduction_verified","data_entry": "completed_m1_bars_strict", "freeze": True, "verify": True, "stats": True, "ui_tab": "intraday_hl"},
    {"id": 10, "key": "trend_reversal_window",    "name": "10. 日内/多日趋势转折窗口",       "scope": "any",    "horizon_group": "experimental",  "mode": "experimental_deduction_verified","data_entry": "ab_verified_raw_plus_m1",  "freeze": True, "verify": True, "stats": True, "ui_tab": "intraday_hl"},
    {"id": 11, "key": "sr_breakout",              "name": "11. 支撑/压力突破",               "scope": "any",    "horizon_group": "daily",         "mode": "experimental_deduction_verified","data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "comprehensive"},
    {"id": 12, "key": "pullback_zone",            "name": "12. 回踩特定价格区域",            "scope": "any",    "horizon_group": "daily",         "mode": "experimental_deduction_verified","data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "comprehensive"},
    {"id": 13, "key": "volatility_amplitude",     "name": "13. 当日振幅及波动价格区间",      "scope": "any",    "horizon_group": "daily",         "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "intraday_hl"},
    {"id": 14, "key": "next_day_gap",             "name": "14. 次日高开/低开/平开及幅度",    "scope": "any",    "horizon_group": "daily",         "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "comprehensive"},
    {"id": 15, "key": "five_day_low_special",     "name": "15. 五日低点触及/跌破/企稳/反弹", "scope": "stock",  "horizon_group": "special",       "mode": "experimental_deduction_verified","data_entry": "ab_verified_raw_plus_m1",  "freeze": True, "verify": True, "stats": True, "ui_tab": "comprehensive"},
    {"id": 16, "key": "custom_target_price_hit",  "name": "16. 多日自定义目标价触及与首触时刻","scope": "any",   "horizon_group": "custom_target", "mode": "experimental_deduction_verified","data_entry": "multi_day_raw_plus_m1",    "freeze": True, "verify": True, "stats": True, "ui_tab": "custom_target"},
    {"id": 17, "key": "intraday_hl_time_window",  "name": "17. 最高/最低价首次出现时间窗口", "scope": "any",    "horizon_group": "intraday_hl",   "mode": "experimental_deduction_verified","data_entry": "complete_m1_235_required", "freeze": True, "verify": True, "stats": True, "ui_tab": "intraday_hl"},
    {"id": 18, "key": "intraday_price_timeline",  "name": "18. 全天5/15分钟推演曲线(非滚动)","scope": "any",    "horizon_group": "reference_curve","mode": "experimental_reference_curve",  "data_entry": "ab_verified_raw_plus_m1",  "freeze": True, "verify": True, "stats": True, "ui_tab": "intraday_hl"},
    {"id": 19, "key": "multi_day_stage_hl",       "name": "19. 未来阶段最高/最低价及交易日", "scope": "any",    "horizon_group": "multi_day",     "mode": "trained_bundle_verified",       "data_entry": "ab_verified_raw_daily",    "freeze": True, "verify": True, "stats": True, "ui_tab": "multi_day"},
]
TASK_BY_KEY = {t["key"]: t for t in TASK_CATALOG_19}

KNOWN_INDICES: dict[str, dict[str, str]] = {
    "sh000001": {"code": "sh000001", "name": "上证指数", "subject_type": "index"},
    "sz399001": {"code": "sz399001", "name": "深证成指", "subject_type": "index"},
    "sz399006": {"code": "sz399006", "name": "创业板指", "subject_type": "index"},
    "sh000300": {"code": "sh000300", "name": "沪深300", "subject_type": "index"},
    "sh000852": {"code": "sh000852", "name": "中证1000", "subject_type": "index"},
}
INDEX_NAME_MAP = {
    "上证指数": "sh000001", "上证": "sh000001", "大盘": "sh000001", "000001.sh": "sh000001", "sh000001": "sh000001",
    "深证成指": "sz399001", "深成指": "sz399001", "399001": "sz399001", "sz399001": "sz399001",
    "创业板指": "sz399006", "创业板": "sz399006", "399006": "sz399006", "sz399006": "sz399006",
    "沪深300": "sh000300", "000300": "sh000300", "sh000300": "sh000300",
    "中证1000": "sh000852", "000852": "sh000852", "sh000852": "sh000852",
}

HL_WINDOW_BOUNDS_MIN: dict[str, tuple[int, int]] = {
    "09:30-10:00": (9 * 60 + 30, 10 * 60 + 0),
    "10:00-10:30": (10 * 60 + 0, 10 * 60 + 30),
    "10:30-11:30": (10 * 60 + 30, 11 * 60 + 30),
    "13:00-14:00": (13 * 60 + 0, 14 * 60 + 0),
    "14:00-15:00": (14 * 60 + 0, 15 * 60 + 0),
}

DEFAULT_LAB_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "paused": False,
    "formal_linkage_enabled": False,  # Hard-locked False
    "formal_linkage_locked_reason": "需完成历史回测+独立留出+至少100个独立预测交易日前向验证+显著优于随机/日历/金融基准并经人工批准后，方可在后续版本申请联动。",
    "enabled_models": {k: True for k in EASTERN_MODELS},
    "ai_explain_enabled": False,
    "auto_scope": {
        "indices": True,
        "holdings": True,
        "focus_stars": True,
        "formal_candidates": True,
        "lab_pool": True,
    },
    "schedule": {
        "pre_market_hhmm": "09:12",
        "post_open_hhmm": "09:33",
        "intraday_interval_min": 15,
        "lunch_hhmm": "12:05",
        "post_close_hhmm": "15:20",
    },
    "max_batch_subjects": 25,
    "task_timeout_sec": 30,
    "qimen_school": eeng.QIMEN_RULE_VERSION,
    "meihua_school": eeng.MEIHUA_RULE_VERSION,
    "bagua_school": eeng.BAGUA_RULE_VERSION,
}

# ==========================================================================================================
# Isolated Database Layer (eastern_lab.db — ZERO mutation of official ledger DB!)
# ==========================================================================================================
_LAB_LOCK = threading.Lock()
_LAB_SCHEMA_READY: set[tuple[str, int, int]] = set()
_LAB_EXECUTOR: ThreadPoolExecutor | None = None
_LAB_CANCEL_EVENT = threading.Event()
_BUNDLE_CACHE: dict[str, Any] | None = None


def lab_db_path() -> Path:
    main_p = Path(str(db.DB_PATH))
    return main_p.parent / "eastern_lab.db"


@contextmanager
def get_lab_conn():
    db.yield_if_patrol_active(max_wait=0.05)
    p = lab_db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=4000")
    except Exception:
        pass
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_lab_columns(c: sqlite3.Connection) -> None:
    cols = {r[1] for r in c.execute("PRAGMA table_info(eastern_lab_predictions)").fetchall()}
    additions = {
        "signal_trade_date": "TEXT NOT NULL DEFAULT ''",
        "target_time": "TEXT NOT NULL DEFAULT ''",
        "price_tier": "TEXT NOT NULL DEFAULT 'unknown'",
        "market_regime": "TEXT NOT NULL DEFAULT 'unknown'",
        "ab_type_at_cutoff": "TEXT NOT NULL DEFAULT 'unclassified'",
        "prediction_kind": "TEXT NOT NULL DEFAULT 'daily_trained'",
        "bundle_sha256": "TEXT NOT NULL DEFAULT ''",
    }
    for col, ddl in additions.items():
        if col not in cols:
            c.execute(f"ALTER TABLE eastern_lab_predictions ADD COLUMN {col} {ddl}")


def ensure_lab_schema(conn=None) -> None:
    stmts = (
        """CREATE TABLE IF NOT EXISTS eastern_lab_settings (
            k TEXT PRIMARY KEY,
            v_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS eastern_lab_watch_pool (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            subject_type TEXT NOT NULL DEFAULT 'stock',
            added_at TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS eastern_lab_predictions (
            event_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            protocol_id TEXT NOT NULL,
            cohort TEXT NOT NULL DEFAULT 'forward_2027',
            subject_code TEXT NOT NULL,
            subject_name TEXT NOT NULL DEFAULT '',
            subject_type TEXT NOT NULL DEFAULT 'stock',
            task_key TEXT NOT NULL,
            model_id TEXT NOT NULL,
            model_version TEXT NOT NULL,
            session_group TEXT NOT NULL DEFAULT 'pre_market',
            signal_trade_date TEXT NOT NULL DEFAULT '',
            generated_at TEXT NOT NULL,
            data_cutoff_at TEXT NOT NULL,
            target_date TEXT NOT NULL,
            target_time TEXT NOT NULL DEFAULT '',
            target_window TEXT NOT NULL DEFAULT '',
            horizon_label TEXT NOT NULL DEFAULT '',
            price_basis_ref TEXT NOT NULL DEFAULT 'prev_close',
            ref_price REAL,
            pred_direction TEXT NOT NULL DEFAULT 'flat',
            pred_price REAL,
            pred_pct REAL,
            pred_low REAL,
            pred_high REAL,
            pred_high_window TEXT NOT NULL DEFAULT '',
            pred_low_window TEXT NOT NULL DEFAULT '',
            target_hit_price REAL,
            target_hit_prob REAL,
            prob_calibrated INTEGER NOT NULL DEFAULT 0,
            calibration_status TEXT NOT NULL DEFAULT 'uncalibrated_insufficient_sample',
            data_quality_status TEXT NOT NULL DEFAULT 'verified',
            price_tier TEXT NOT NULL DEFAULT 'unknown',
            market_regime TEXT NOT NULL DEFAULT 'unknown',
            ab_type_at_cutoff TEXT NOT NULL DEFAULT 'unclassified',
            prediction_kind TEXT NOT NULL DEFAULT 'daily_trained',
            bundle_sha256 TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            verified_at TEXT NOT NULL DEFAULT '',
            actual_json TEXT NOT NULL DEFAULT '{}',
            metrics_json TEXT NOT NULL DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS idx_elab_pred_lookup ON eastern_lab_predictions(subject_code, target_date, task_key, model_id)",
        "CREATE INDEX IF NOT EXISTS idx_elab_pred_status ON eastern_lab_predictions(status, target_date, cohort)",
        """CREATE TABLE IF NOT EXISTS eastern_scheduler_runs (
            run_key TEXT PRIMARY KEY,
            trade_date TEXT NOT NULL,
            slot_name TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL DEFAULT '',
            subjects_count INTEGER NOT NULL DEFAULT 0,
            frozen_count INTEGER NOT NULL DEFAULT 0,
            verified_count INTEGER NOT NULL DEFAULT 0,
            missed_reason TEXT NOT NULL DEFAULT '',
            error_msg TEXT NOT NULL DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS eastern_lab_backtest_runs (
            run_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            dataset_desc TEXT NOT NULL,
            report_json TEXT NOT NULL
        )""",
    )
    if conn is not None:
        for s in stmts:
            conn.execute(s)
        _ensure_lab_columns(conn)
        return
    p = lab_db_path()
    try:
        st = os.stat(p)
        k = (str(p), int(st.st_ino), int(st.st_ctime_ns))
    except OSError:
        k = (str(p), 0, 0)
    if k[1] and k in _LAB_SCHEMA_READY:
        return
    with _LAB_LOCK:
        with get_lab_conn() as c:
            for s in stmts:
                c.execute(s)
            _ensure_lab_columns(c)
        try:
            st = os.stat(p)
            _LAB_SCHEMA_READY.add((str(p), int(st.st_ino), int(st.st_ctime_ns)))
        except OSError:
            pass


# ==========================================================================================================
# Online Backup & Safe Restore of Isolated Lab DB (Section 10)
# ==========================================================================================================
def _file_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def backup_lab_db(backup_dir: str | Path | None = None, *, prefix: str = "eastern_lab_backup") -> dict[str, Any]:
    """Create an online consistent SQLite snapshot of eastern_lab.db with SHA-256 checksum."""
    ensure_lab_schema()
    src = lab_db_path()
    bdir = Path(backup_dir) if backup_dir else (src.parent / "eastern_lab_backups")
    bdir.mkdir(parents=True, exist_ok=True)
    ts = ecal.to_bj().strftime("%Y%m%d_%H%M%S_%f")
    dst = bdir / f"{prefix}_{ts}.db"
    with get_lab_conn() as src_c:
        dst_c = sqlite3.connect(str(dst))
        try:
            src_c.backup(dst_c)
            dst_c.commit()
        finally:
            dst_c.close()
    sha = _file_sha256(dst)
    with sqlite3.connect(str(dst)) as chk:
        ok_int = chk.execute("PRAGMA integrity_check").fetchone()[0]
        pred_n = int(chk.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
    if str(ok_int).lower() != "ok":
        raise RuntimeError(f"实验室备份完整性校验失败: {ok_int}")
    meta = {
        "ok": True, "backup_path": str(dst), "sha256": sha,
        "integrity": ok_int, "prediction_rows": pred_n,
        "created_at": ecal.to_bj().strftime("%Y-%m-%d %H:%M:%S"),
    }
    (dst.with_suffix(".json")).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def restore_lab_db(backup_path: str | Path, *, expected_sha256: str | None = None) -> dict[str, Any]:
    """Verify backup integrity/SHA-256, preserve current lab DB snapshot first, then safely restore."""
    src_bak = Path(backup_path)
    if not src_bak.is_file():
        raise ValueError(f"备份文件不存在: {src_bak}")
    actual_sha = _file_sha256(src_bak)
    if expected_sha256 and actual_sha != expected_sha256:
        raise ValueError(f"备份文件 SHA-256 校验不匹配 ({actual_sha[:12]} != {expected_sha256[:12]})")
    with sqlite3.connect(str(src_bak)) as chk:
        ok_int = chk.execute("PRAGMA integrity_check").fetchone()[0]
        if str(ok_int).lower() != "ok":
            raise ValueError(f"备份文件损坏: {ok_int}")
        bak_preds = int(chk.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])

    # Protect current lab DB under a distinct prefix before overwriting!
    pre_protect = backup_lab_db(prefix="eastern_lab_pre_restore") if lab_db_path().is_file() else None
    dst = lab_db_path()
    with sqlite3.connect(str(src_bak)) as s_c:
        with sqlite3.connect(str(dst)) as d_c:
            s_c.backup(d_c)
            d_c.commit()
            try:
                d_c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
    _LAB_SCHEMA_READY.clear()
    ensure_lab_schema()
    return {
        "ok": True,
        "restored_from": str(src_bak),
        "restored_sha256": actual_sha,
        "restored_prediction_rows": bak_preds,
        "pre_restore_snapshot": pre_protect["backup_path"] if pre_protect else "",
    }


# ==========================================================================================================
# Settings & Pool Management
# ==========================================================================================================
def get_lab_settings() -> dict[str, Any]:
    ensure_lab_schema()
    out = json.loads(json.dumps(DEFAULT_LAB_SETTINGS))
    with get_lab_conn() as c:
        row = c.execute("SELECT v_json FROM eastern_lab_settings WHERE k='config'").fetchone()
        if row:
            try:
                saved = json.loads(row[0])
                if isinstance(saved, dict):
                    for k, v in saved.items():
                        if k == "formal_linkage_enabled":
                            continue
                        if k == "enabled_models" and isinstance(v, dict):
                            for mk in EASTERN_MODELS:
                                if mk in v:
                                    out["enabled_models"][mk] = bool(v[mk])
                        elif k == "auto_scope" and isinstance(v, dict):
                            for sk in out["auto_scope"]:
                                if sk in v:
                                    out["auto_scope"][sk] = bool(v[sk])
                        elif k == "schedule" and isinstance(v, dict):
                            for sk in out["schedule"]:
                                if sk in v:
                                    out["schedule"][sk] = v[sk]
                        elif k in out:
                            out[k] = v
            except Exception:
                pass
    out["formal_linkage_enabled"] = False
    out["lab_version"] = LAB_VERSION
    out["forward_protocol_id"] = FORWARD_PROTOCOL_ID
    out["promotion_min_trading_days"] = PROMOTION_MIN_TRADING_DAYS
    bundle = load_trained_bundle()
    out["bundle_loaded"] = bundle is not None
    out["bundle_version"] = bundle["bundle_version"] if bundle else "unavailable"
    out["bundle_sha256"] = bundle["bundle_sha256"] if bundle else ""
    return out


def save_lab_settings(payload: dict[str, Any]) -> dict[str, Any]:
    ensure_lab_schema()
    if payload.get("formal_linkage_enabled"):
        raise ValueError("首期实验室禁止直接联动正式交易决策（须完成100+独立预测交易日前向验证并经人工批准）。")
    cur = get_lab_settings()
    if "enabled" in payload:
        cur["enabled"] = bool(payload["enabled"])
        if not cur["enabled"]:
            shutdown_lab_executor()
            try:
                from . import eastern_scheduler as _es
                _es.stop_scheduler()
            except Exception:
                pass
    if "paused" in payload:
        cur["paused"] = bool(payload["paused"])
    if "ai_explain_enabled" in payload:
        cur["ai_explain_enabled"] = bool(payload["ai_explain_enabled"])
    if isinstance(payload.get("enabled_models"), dict):
        for mk, mv in payload["enabled_models"].items():
            if mk in EASTERN_MODELS:
                cur["enabled_models"][mk] = bool(mv)
    if isinstance(payload.get("auto_scope"), dict):
        for sk in ("indices", "holdings", "focus_stars", "formal_candidates", "lab_pool"):
            if sk in payload["auto_scope"]:
                cur["auto_scope"][sk] = bool(payload["auto_scope"][sk])
    if isinstance(payload.get("schedule"), dict):
        for sk in ("pre_market_hhmm", "post_open_hhmm", "lunch_hhmm", "post_close_hhmm"):
            if sk in payload["schedule"]:
                cur["schedule"][sk] = str(payload["schedule"][sk])[:5]
        if "intraday_interval_min" in payload["schedule"]:
            cur["schedule"]["intraday_interval_min"] = max(5, min(60, int(payload["schedule"]["intraday_interval_min"])))
    if "max_batch_subjects" in payload:
        cur["max_batch_subjects"] = max(1, min(60, int(payload["max_batch_subjects"])))
    cur["formal_linkage_enabled"] = False
    now_s = ecal.to_bj().strftime("%Y-%m-%d %H:%M:%S")
    with get_lab_conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO eastern_lab_settings (k, v_json, updated_at) VALUES ('config', ?, ?)",
            (json.dumps(cur, ensure_ascii=False), now_s),
        )
    return get_lab_settings()


def shutdown_lab_executor() -> None:
    global _LAB_EXECUTOR
    _LAB_CANCEL_EVENT.set()
    ex = _LAB_EXECUTOR
    _LAB_EXECUTOR = None
    if ex is not None:
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


def list_watch_pool() -> list[dict[str, Any]]:
    ensure_lab_schema()
    with get_lab_conn() as c:
        rows = c.execute("SELECT code, name, subject_type, added_at, note FROM eastern_lab_watch_pool ORDER BY added_at DESC").fetchall()
        return [dict(r) for r in rows]


def add_to_watch_pool(query: str, note: str = "") -> dict[str, Any]:
    ensure_lab_schema()
    subj = resolve_subject(query)
    now_s = ecal.to_bj().strftime("%Y-%m-%d %H:%M:%S")
    with get_lab_conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO eastern_lab_watch_pool (code, name, subject_type, added_at, note) VALUES (?,?,?,?,?)",
            (subj["code"], subj["name"], subj["subject_type"], now_s, str(note or "")[:120]),
        )
    return subj


def remove_from_watch_pool(code: str) -> dict[str, Any]:
    ensure_lab_schema()
    with get_lab_conn() as c:
        c.execute("DELETE FROM eastern_lab_watch_pool WHERE code=?", (str(code).strip(),))
    return {"ok": True, "code": code}


# ==========================================================================================================
# Exact Trained Model Bundle Loader & Pure-Python Parity Inference (Section 2)
# ==========================================================================================================
def load_trained_bundle(*, force_reload: bool = False) -> dict[str, Any] | None:
    """Load SHA-256 verified trained JSON model bundle for exact offline-online parity."""
    global _BUNDLE_CACHE
    if _BUNDLE_CACHE is not None and not force_reload:
        return _BUNDLE_CACHE
    if not BUNDLE_PATH.is_file():
        return None
    try:
        raw = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))
        claimed_sha = str(raw.get("bundle_sha256") or "")
        core = {k: v for k, v in raw.items() if k != "bundle_sha256"}
        actual_sha = hashlib.sha256(json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        if not claimed_sha or actual_sha != claimed_sha:
            raise ValueError(f"eastern model bundle SHA-256 mismatch ({actual_sha[:12]} != {claimed_sha[:12]})")
        _BUNDLE_CACHE = raw
        return raw
    except Exception:
        return None


def extract_online_feature_map(ctx: dict[str, Any]) -> dict[str, float]:
    """Build exact feature dictionary matching scripts/run_v11061_eastern_parity_backtest.py."""
    fin = ctx["financial"]
    charts = ctx["charts"]
    cal = charts["calendar"]
    td = str(cal["solar_date"])
    wd = int(cal["weekday"])
    m = int(td[5:7])
    term_names = [s[0] for s in ecal.SOLAR_TERMS_SPEC]
    t_idx = term_names.index(cal["solar_term"]["current_term"]) if cal["solar_term"]["current_term"] in term_names else 0

    fmap: dict[str, float] = {
        "cal_wd_sin": math.sin(2 * math.pi * wd / 5.0),
        "cal_wd_cos": math.cos(2 * math.pi * wd / 5.0),
        "cal_m_sin": math.sin(2 * math.pi * m / 12.0),
        "cal_m_cos": math.cos(2 * math.pi * m / 12.0),
        "cal_term_sin": math.sin(2 * math.pi * t_idx / 24.0),
        "cal_term_cos": math.cos(2 * math.pi * t_idx / 24.0),
    }
    fmap.update({k: float(v) for k, v in charts["meihua"]["features"].items()})
    fmap.update({k: float(v) for k, v in charts["bagua"]["orthogonal_features"].items()})
    fmap.update({k: float(v) for k, v in charts["qimen"]["features"].items()})
    if fin.get("ok"):
        fmap.update({
            "ret_1d": float(fin["ret_1d"]),
            "ret_5d": float(fin["ret_5d"]),
            "ret_20d": float(fin["ret_20d"]),
            "ma20_gap": float(fin["ma20_gap"]),
            "atr14_pct": float(fin["atr14_pct"]),
            "vol_ratio5": float(fin["vol_ratio5"]),
            "pos_l5_pct": float(fin["pos_l5_pct_ratio"]),
        })
    return fmap


def _closest_trained_horizon(h: int) -> int:
    supported = (1, 2, 3, 5, 10)
    return min(supported, key=lambda x: (abs(x - h), x))


def infer_trained_model_exact(
    model_id: str,
    horizon_days: int,
    feature_map: dict[str, float],
    *,
    ref_price: float | None,
    atr14_pct: float | None,
    bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure-Python exact inference matching sklearn StandardScaler + Ridge + LogisticRegression + Calib q80."""
    b = bundle if bundle is not None else load_trained_bundle()
    h_key = f"T+{_closest_trained_horizon(horizon_days)}"
    if b is None or model_id not in (b.get("models") or {}) or h_key not in b["models"][model_id]:
        return {"ok": False, "reason": "trained_bundle_missing", "model_version": f"unavailable:{model_id}"}
    spec = b["models"][model_id][h_key]
    fnames = spec["feature_names"]
    missing = [fn for fn in fnames if fn not in feature_map or feature_map[fn] is None or not math.isfinite(float(feature_map[fn]))]
    if missing:
        return {"ok": False, "reason": f"missing_features:{','.join(missing[:4])}", "model_version": spec["model_version"]}

    means = spec["scaler_mean"]
    scales = spec["scaler_scale"]
    z = [(float(feature_map[fn]) - float(means[i])) / (float(scales[i]) if abs(float(scales[i])) > 1e-12 else 1.0) for i, fn in enumerate(fnames)]

    # Exact Ridge dot product + clip
    raw_ret = float(spec["ridge_intercept"]) + sum(float(spec["ridge_coef"][i]) * z[i] for i in range(len(z)))
    clip_r = float(spec.get("clip_ret", 0.25))
    pred_ret = max(-clip_r, min(clip_r, raw_ret))

    # Exact Multinomial LogisticRegression softmax
    logits = [
        float(spec["logreg_intercept"][c_i]) + sum(float(spec["logreg_coef"][c_i][j]) * z[j] for j in range(len(z)))
        for c_i in range(len(spec["logreg_classes"]))
    ]
    max_l = max(logits)
    exps = [math.exp(v - max_l) for v in logits]
    s_exp = sum(exps)
    proba = [e / s_exp for e in exps]
    best_i = max(range(len(proba)), key=lambda i: proba[i])
    pred_cls = int(spec["logreg_classes"][best_i])
    dir_map = {0: "down", 1: "flat", 2: "up"}
    direction = dir_map.get(pred_cls, "flat")

    pred_price = None
    pred_low80 = None
    pred_high80 = None
    if ref_price is not None and ref_price > 0:
        pred_price = float(ref_price) * (1.0 + pred_ret)
        if atr14_pct is not None and atr14_pct > 0:
            scale = max(float(ref_price) * float(atr14_pct) * math.sqrt(float(spec["horizon_days"])), 0.02)
            hw = float(spec["q80"]) * scale
            pred_low80 = pred_price - hw
            pred_high80 = pred_price + hw

    return {
        "ok": True,
        "model_id": model_id,
        "model_version": spec["model_version"],
        "bundle_sha256": str(b.get("bundle_sha256") or ""),
        "trained_horizon": int(spec["horizon_days"]),
        "pred_ret": pred_ret,
        "pred_price": pred_price,
        "pred_low80": pred_low80,
        "pred_high80": pred_high80,
        "proba_3class": proba,
        "pred_class": pred_cls,
        "direction": direction,
        "q80": float(spec["q80"]),
        "hi_scale": spec.get("hi_scale"),
        "lo_scale": spec.get("lo_scale"),
        "flat_thresh": float(spec.get("flat_thresh", FLAT_THRESH)),
    }


# ==========================================================================================================
# Independent Index, Sector & Stock Loaders (Section 6 — NEVER substitute sh000001 for other indices!)
# ==========================================================================================================
def resolve_subject(query: str) -> dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        return dict(KNOWN_INDICES["sh000001"])
    ql = q.lower()
    if ql in INDEX_NAME_MAP:
        return dict(KNOWN_INDICES[INDEX_NAME_MAP[ql]])
    if q in INDEX_NAME_MAP:
        return dict(KNOWN_INDICES[INDEX_NAME_MAP[q]])
    if q.startswith(("sector:", "板块:", "板块：")):
        sec = q.replace("：", ":", 1).split(":", 1)[1].strip()
        return {"code": f"sector:{sec}", "name": f"{sec}板块", "subject_type": "sector", "sector": sec}
    digits = "".join(ch for ch in q if ch.isdigit())
    if len(digits) == 6:
        if digits == "000300":
            return dict(KNOWN_INDICES["sh000300"])
        if digits == "000852":
            return dict(KNOWN_INDICES["sh000852"])
        if digits == "399001":
            return dict(KNOWN_INDICES["sz399001"])
        if digits == "399006":
            return dict(KNOWN_INDICES["sz399006"])
        umap = md.load_universe_map() or {}
        fmap = md.load_fundamentals_map() or {}
        name = str((umap.get(digits) or {}).get("name") or (fmap.get(digits) or {}).get("name") or digits)
        sector = str((fmap.get(digits) or {}).get("sector") or (umap.get(digits) or {}).get("sector") or "")
        return {"code": digits, "name": name, "subject_type": "stock", "sector": sector}
    umap = md.load_universe_map() or {}
    fmap = md.load_fundamentals_map() or {}
    for code, meta in umap.items():
        nm = str((meta or {}).get("name") or "")
        if nm and (nm == q or q in nm):
            sector = str((fmap.get(code) or {}).get("sector") or (meta or {}).get("sector") or "")
            return {"code": str(code).zfill(6), "name": nm, "subject_type": "stock", "sector": sector}
    sectors = {str((v or {}).get("sector") or "") for v in fmap.values() if (v or {}).get("sector")}
    for sec in sectors:
        if q == sec or q in sec:
            return {"code": f"sector:{sec}", "name": f"{sec}板块", "subject_type": "sector", "sector": sec}
    raise ValueError(f"未能识别标的「{q}」，请输入6位股票代码、简称或指数名称（上证指数/深证成指/创业板指/沪深300）")


def _fetch_tencent_index_daily(symbol: str, count: int = 160) -> list[dict]:
    """Fetch specific index daily bars directly from Tencent raw kline endpoint."""
    import urllib.request
    sym = symbol.lower()
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{int(count)},"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4.0) as r:
            obj = json.loads(r.read().decode("utf-8", errors="ignore"))
        node = (obj.get("data") or {}).get(sym) or {}
        rows = node.get("day") or []
        out = []
        for row in rows:
            if len(row) >= 6:
                out.append({
                    "date": str(row[0])[:10],
                    "open": float(row[1]), "close": float(row[2]),
                    "high": float(row[3]), "low": float(row[4]),
                    "volume": float(row[5]),
                    "price_basis": "index_raw", "source": f"tencent_index_raw:{sym}",
                    "confirmed_close": True,
                })
        return out
    except Exception:
        return []


def load_specific_index_bars(
    index_code: str,
    *,
    limit: int = 160,
    allow_remote: bool = False,
) -> dict[str, Any]:
    """Section 6: Independently load the EXACT requested index. NEVER substitutes sh000001 for other indices!"""
    sym = str(index_code).strip().lower()
    if sym not in KNOWN_INDICES:
        return {"ok": False, "bars": [], "source": "none", "price_basis": "unknown", "reason": f"未支持的指数代码 {sym}"}
    name = KNOWN_INDICES[sym]["name"]

    # 1. Check dedicated local index CSV files (e.g. sh000001.csv, sz399001.csv, sz399006.csv, sh000300.csv)
    data_dir, has_real = md.resolve_data_dir()
    candidate_paths: list[Path] = []
    if has_real:
        dpath = Path(data_dir)
        candidate_paths.extend([
            dpath / f"{sym}.csv",
            dpath / f"index_{sym}.csv",
            dpath / "indices" / f"{sym}.csv",
        ])
        if sym == "sh000001":
            candidate_paths.append(dpath / "000001.SH.csv")
    for p in candidate_paths:
        if p.is_file():
            bars = md._read_csv_bars(str(p))
            if bars:
                for b in bars:
                    b.setdefault("price_basis", "index_raw")
                    b.setdefault("source", f"local_index_csv:{sym}")
                return {"ok": True, "bars": bars[-limit:], "source": f"local_index_csv:{sym}", "price_basis": "index_raw", "reason": ""}

    # 2. For sh000001 ONLY, existing md.load_index_bars() specifically loads sh000001
    if sym == "sh000001":
        try:
            ib, idemo = md.load_index_bars()
            if ib and not idemo:
                return {"ok": True, "bars": list(ib)[-limit:], "source": "index_local_sh000001", "price_basis": "index_raw", "reason": ""}
        except Exception:
            pass

    # 3. Optional remote fetch for the EXACT requested index (never falls back to sh000001!)
    if allow_remote:
        live = _fetch_tencent_index_daily(sym, count=limit)
        if live:
            return {"ok": True, "bars": live[-limit:], "source": f"tencent_index_raw:{sym}", "price_basis": "index_raw", "reason": ""}

    return {
        "ok": False,
        "bars": [],
        "source": "none",
        "price_basis": "unknown",
        "reason": f"缺少 {name}({sym}) 真实独立行情（绝不用上证指数替代）",
    }


def _load_sector_proxy_bars(sector: str, *, now_bj: dt.datetime, limit: int = 60) -> dict[str, Any]:
    """Build honest sector equal-weight index proxy ONLY if >=3 verified constituent raw daily stocks exist."""
    fmap = md.load_fundamentals_map() or {}
    members = [c for c, v in fmap.items() if str((v or {}).get("sector") or "") == sector][:15]
    if len(members) < 3:
        return {"ok": False, "bars": [], "member_count": len(members), "reason": f"板块「{sector}」本地有效成分股不足3只（当前{len(members)}只），暂无可靠预测"}
    date_rets: dict[str, list[float]] = {}
    used = 0
    for c in members:
        ab = md.load_stock_bars_for_ab_research(c, limit=limit + 1, now_bj=now_bj, allow_remote_refresh=False, enqueue_async_backfill=False)
        if not (ab.get("basis_provenance_verified") and ab.get("bars") and len(ab["bars"]) >= 22):
            continue
        used += 1
        bl = ab["bars"]
        for i in range(1, len(bl)):
            c0, c1 = float(bl[i - 1]["close"]), float(bl[i]["close"])
            if c0 > 0 and c1 > 0:
                date_rets.setdefault(str(bl[i]["date"])[:10], []).append(c1 / c0 - 1.0)
    if used < 3 or len(date_rets) < 20:
        return {"ok": False, "bars": [], "member_count": used, "reason": f"板块「{sector}」已证实原始日线成分股不足3只（当前{used}只），暂无可靠预测"}
    # Synthesize equal-weight cumulative index strictly from verified member returns
    lvl = 1000.0
    out = []
    for ds in sorted(date_rets.keys())[-limit:]:
        rs = date_rets[ds]
        r_avg = sum(rs) / len(rs)
        prev_lvl = lvl
        lvl = round(lvl * (1.0 + r_avg), 3)
        out.append({
            "date": ds, "open": prev_lvl, "high": max(prev_lvl, lvl), "low": min(prev_lvl, lvl),
            "close": lvl, "volume": float(len(rs) * 100000), "price_basis": "sector_equal_weight_raw_proxy",
            "source": f"sector_proxy:{sector}:{used}stocks", "confirmed_close": True,
        })
    return {"ok": True, "bars": out, "member_count": used, "reason": ""}


def _next_trading_days(start_date: dt.date, count: int, *, include_start: bool = False) -> list[str]:
    out: list[str] = []
    cur = start_date if include_start else (start_date + dt.timedelta(days=1))
    guard = 0
    while len(out) < count and guard < count * 5 + 30:
        ds = cur.isoformat()
        if ledger.trading(ds):
            out.append(ds)
        cur += dt.timedelta(days=1)
        guard += 1
    return out


def _prev_completed_trading_day(t: dt.datetime) -> str:
    post_close = (t.hour, t.minute) >= (15, 5)
    cur = t.date() if (post_close and ledger.trading(t.date().isoformat())) else (t.date() - dt.timedelta(days=1))
    for _ in range(20):
        if ledger.trading(cur.isoformat()):
            return cur.isoformat()
        cur -= dt.timedelta(days=1)
    return cur.isoformat()


def _price_tier_for_price(p: float | None, subject_type: str) -> str:
    if subject_type != "stock" or p is None or p <= 0:
        return subject_type
    if p < 5.0:
        return "<5元"
    if p < 10.0:
        return "5~10元"
    if p < 20.0:
        return "10~20元"
    if p < 45.0:
        return "20~45元"
    return ">=45元"


def fetch_subject_context(
    query: str,
    *,
    now_bj: dt.datetime | str | None = None,
    allow_remote: bool = False,
    bars_override: list[dict] | None = None,
    m1_override: list[dict] | None = None,
    quote_override: dict | None = None,
) -> dict[str, Any]:
    """Gather strictly causal observable market context + calendar + Eastern charts with explicit quality checks."""
    t = ecal.to_bj(now_bj)
    subj = resolve_subject(query)
    code = subj["code"]
    stype = subj["subject_type"]
    today_s = t.date().isoformat()
    is_trading_today = bool(ledger.trading(today_s))
    expected_last_bar = _prev_completed_trading_day(t)

    bars: list[dict] = []
    price_basis = "unknown"
    bar_source = "none"
    is_demo = False
    dq_reason = ""
    basis_verified = False

    if bars_override is not None:
        bars = [b for b in bars_override if str(b.get("date") or "")[:10] <= today_s]
        if bars:
            is_demo = any(bool(b.get("is_demo")) for b in bars[-5:])
            price_basis = str(bars[-1].get("price_basis") or "unknown")
            bar_source = str(bars[-1].get("source") or "override")
            basis_verified = (not is_demo) and (price_basis in ("raw_unadjusted", "index_raw", "sector_equal_weight_raw_proxy"))
    elif stype == "index":
        idx_res = load_specific_index_bars(code, limit=160, allow_remote=allow_remote)
        bars = idx_res["bars"]
        price_basis = idx_res["price_basis"]
        bar_source = idx_res["source"]
        basis_verified = bool(idx_res["ok"])
        dq_reason = idx_res["reason"]
    elif stype == "sector":
        sec_res = _load_sector_proxy_bars(subj.get("sector") or code.replace("sector:", ""), now_bj=t)
        bars = sec_res["bars"]
        price_basis = "sector_equal_weight_raw_proxy" if sec_res["ok"] else "unknown"
        bar_source = f"sector_proxy:{sec_res.get('member_count', 0)}"
        basis_verified = bool(sec_res["ok"])
        dq_reason = sec_res["reason"]
    elif stype == "stock":
        ab_raw = md.load_stock_bars_for_ab_research(
            code, limit=160, now_bj=t, allow_remote_refresh=allow_remote, enqueue_async_backfill=False
        )
        if ab_raw.get("basis_provenance_verified") and ab_raw.get("bars"):
            bars = list(ab_raw["bars"])
            price_basis = "raw_unadjusted"
            bar_source = str(ab_raw.get("price_basis_source") or "raw_daily_cache")
            basis_verified = True
        elif ab_raw.get("trend_bars") and not ab_raw.get("is_demo"):
            bars = list(ab_raw["trend_bars"])
            price_basis = str(ab_raw.get("trend_price_basis") or "unknown")
            bar_source = "local_trend_bars_unverified_raw"
            basis_verified = False
            dq_reason = "仅含未证实原始口径日线，禁止冻结正式前向预测"
        else:
            is_demo = bool(ab_raw.get("is_demo"))
            dq_reason = str(ab_raw.get("reason") or "缺少可信原始日线")

    # Strictly causal bars ONLY (< today if before 15:05, <= today if >= 15:05)
    post_close = (t.hour, t.minute) >= (15, 5)
    obs_bars = [
        b for b in bars
        if (str(b.get("date") or "")[:10] < today_s or (post_close and str(b.get("date") or "")[:10] == today_s))
        and not b.get("is_demo")
    ]
    last_bar_date = str(obs_bars[-1]["date"])[:10] if obs_bars else ""
    is_suspended = bool(obs_bars and float(obs_bars[-1].get("volume") or 0.0) <= 0.0)
    is_stale = bool(obs_bars and last_bar_date < expected_last_bar)

    quote: dict[str, Any] = {}
    if quote_override is not None:
        if quote_override.get("is_demo"):
            is_demo = True
            dq_reason = "演示行情禁止参与正式前向冻结"
        else:
            quote = dict(quote_override)
    elif allow_remote and stype == "stock":
        try:
            qm = md.fetch_realtime_quotes([code]) or {}
            cand = qm.get(code) or {}
            if cand and cand.get("is_demo"):
                is_demo = True
                dq_reason = "实时接口返回演示行情，禁止参与正式前向冻结"
            elif cand and float(cand.get("price") or 0) > 0:
                quote = cand
        except Exception:
            quote = {}

    # Strictly causal completed 1m bars ONLY (<= current minute cutoff!)
    cutoff_hhmm = t.strftime("%H:%M")
    raw_m1: list[dict] = []
    if m1_override is not None:
        raw_m1 = list(m1_override)
    elif stype == "stock":
        try:
            raw_m1 = ma.get_bars(code, today_s) or []
        except Exception:
            raw_m1 = []
    m1_bars = [
        b for b in raw_m1
        if str(b.get("time") or "")[:5] <= cutoff_hhmm
        and not b.get("is_demo")
        and int(b.get("complete", 1)) == 1
        and float(b.get("close") or 0) > 0
    ]

    fin = _compute_causal_financial_features(obs_bars, quote=quote)
    # Determine strict data_quality_status (Section 5 item 5)
    if is_demo:
        dq = "demo_rejected"
    elif stype == "index" and not basis_verified:
        dq = "index_data_missing"
    elif stype == "sector" and not basis_verified:
        dq = "no_reliable_prediction"
    elif not obs_bars or len(obs_bars) < 21:
        dq = "insufficient_data"
    elif not basis_verified:
        dq = "unverified_price_basis"
    elif is_suspended:
        dq = "suspended_or_zero_volume"
    elif is_stale:
        dq = "stale_data"
    else:
        dq = "verified_live" if quote.get("price") else "verified_raw_cache"

    # Observable data cutoff timestamp (never later than t!)
    if m1_bars:
        data_cutoff_at = f"{today_s} {str(m1_bars[-1]['time'])[:5]}:00"
    elif last_bar_date:
        data_cutoff_at = f"{last_bar_date} 15:00:00"
    else:
        data_cutoff_at = t.strftime("%Y-%m-%d %H:%M:%S")
    if data_cutoff_at > t.strftime("%Y-%m-%d %H:%M:%S"):
        data_cutoff_at = t.strftime("%Y-%m-%d %H:%M:%S")

    # Market regime & cutoff A/B tag for leaderboard slicing
    mkt_regime = "unknown"
    try:
        sh_res = load_specific_index_bars("sh000001", limit=30, allow_remote=False)
        sh_obs = [b for b in sh_res["bars"] if str(b.get("date") or "")[:10] <= last_bar_date] if last_bar_date else sh_res["bars"]
        if len(sh_obs) >= 21:
            r20 = float(sh_obs[-1]["close"]) / float(sh_obs[-21]["close"]) - 1.0
            mkt_regime = "bull" if r20 > 0.03 else ("bear" if r20 < -0.03 else "sideways")
    except Exception:
        pass

    ab_type = "unclassified"
    if stype == "stock":
        try:
            with db.get_conn() as c_main:
                sr = c_main.execute(
                    """SELECT ab_type FROM v1_research_ab_snapshots
                       WHERE trade_date=? AND code=? AND persisted_at <= ?
                       ORDER BY persisted_at DESC, id DESC LIMIT 1""",
                    (today_s, code, t.strftime("%Y-%m-%d %H:%M:%S")),
                ).fetchone()
                if sr and sr[0]:
                    ab_type = str(sr[0])
        except Exception:
            pass

    charts = eeng.compute_all_eastern_charts(t)
    return {
        "subject": subj,
        "bj_time": t.strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": today_s,
        "is_trading_day": is_trading_today,
        "expected_last_bar": expected_last_bar,
        "data_cutoff_at": data_cutoff_at,
        "data_quality_status": dq,
        "data_quality_reason": dq_reason,
        "freeze_eligible": dq in ("verified_live", "verified_raw_cache"),
        "price_basis": price_basis,
        "basis_verified": basis_verified,
        "bar_source": bar_source,
        "is_demo": is_demo,
        "observable_bar_count": len(obs_bars),
        "last_bar_date": last_bar_date,
        "quote": quote,
        "m1_bar_count": len(m1_bars),
        "m1_bars": m1_bars,
        "financial": fin,
        "price_tier": _price_tier_for_price(fin.get("ref_price"), stype),
        "market_regime": mkt_regime,
        "ab_type_at_cutoff": ab_type,
        "charts": charts,
    }


def _compute_causal_financial_features(obs_bars: list[dict], *, quote: dict | None = None) -> dict[str, Any]:
    if not obs_bars:
        return {
            "ok": False, "ref_price": None, "prev_close": None, "atr14": None, "atr14_pct": None,
            "sigma_daily": None, "ret_1d": 0.0, "ret_5d": 0.0, "ret_20d": 0.0, "ma5": None, "ma20": None,
            "ma20_gap": 0.0, "vol_ratio5": 1.0, "l5": None, "pos_l5_pct": None, "pos_l5_pct_ratio": 0.0,
            "support": None, "resistance": None,
        }
    closes = [float(b["close"]) for b in obs_bars if float(b.get("close") or 0) > 0]
    highs = [float(b.get("high") or b["close"]) for b in obs_bars]
    lows = [float(b.get("low") or b["close"]) for b in obs_bars]
    vols = [float(b.get("volume") or 0.0) for b in obs_bars]
    prev_close = closes[-1]
    live_px = float((quote or {}).get("price") or 0.0)
    ref_price = live_px if live_px > 0 else prev_close

    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0 and closes[i] > 0]
    sigma_d = math.sqrt(sum(r * r for r in rets[-20:]) / max(1, len(rets[-20:]))) if rets else 0.018
    sigma_d = max(0.004, min(0.08, sigma_d))
    trs = []
    for i in range(max(1, len(obs_bars) - 14), len(obs_bars)):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        trs.append(tr)
    atr14 = (sum(trs) / len(trs)) if trs else (prev_close * 0.025)
    atr14_pct = atr14 / max(prev_close, 0.01)

    ret_1d = (closes[-1] / closes[-2] - 1.0) if len(closes) >= 2 else 0.0
    ret_5d = (closes[-1] / closes[-6] - 1.0) if len(closes) >= 6 else 0.0
    ret_20d = (closes[-1] / closes[-21] - 1.0) if len(closes) >= 21 else 0.0
    ma5 = sum(closes[-5:]) / min(5, len(closes))
    ma20 = sum(closes[-20:]) / min(20, len(closes))
    ma20_gap = (prev_close / max(ma20, 0.01)) - 1.0
    # Match exact offline backtest formula: vol_ma5 = rolling(5).mean() including current bar, clipped [0.1, 10.0]
    v5 = sum(vols[-5:]) / max(1, len(vols[-5:]))
    vol_ratio5 = max(0.1, min(10.0, vols[-1] / max(v5, 1.0)))
    # Match exact offline backtest formula: l5_prior = shift(1).rolling(5).min()
    prior_lows = lows[-6:-1] if len(lows) >= 6 else lows[:-1] or lows
    l5 = min(prior_lows)
    pos_l5_ratio = prev_close / max(l5, 0.01) - 1.0
    support = round(min(lows[-10:]) if len(lows) >= 10 else l5, 2)
    resistance = round(max(highs[-20:]) if len(highs) >= 20 else max(highs), 2)

    return {
        "ok": True,
        "ref_price": round(ref_price, 3),
        "prev_close": round(prev_close, 3),
        "price_basis_ref": "live_price" if live_px > 0 else "prev_close",
        "atr14": round(atr14, 4),
        "atr14_pct": round(atr14_pct, 6),
        "sigma_daily": round(sigma_d, 5),
        "ret_1d": ret_1d,
        "ret_5d": ret_5d,
        "ret_20d": ret_20d,
        "ma5": round(ma5, 3),
        "ma20": round(ma20, 3),
        "ma20_gap": ma20_gap,
        "vol_ratio5": vol_ratio5,
        "l5": round(l5, 3),
        "pos_l5_pct": round(pos_l5_ratio * 100.0, 3),
        "pos_l5_pct_ratio": pos_l5_ratio,
        "support": support,
        "resistance": resistance,
    }


def load_backtest_report() -> dict[str, Any] | None:
    """Load v1.10.6.1 unified parity backtest report (preserving v1.10.6 original report as reference)."""
    for p in (PARITY_REPORT_PATH, LEGACY_BACKTEST_PATH):
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    dia = data.get("data_integrity_audit")
                    if isinstance(dia, dict) and "dataset" not in data:
                        data["dataset"] = {
                            "stock_count": dia.get("stock_count", 0),
                            "total_panel_rows": dia.get("usable_panel_rows", dia.get("actual_stock_rows_2021_2026", 0)),
                            "date_range": ["2021-01-04", "2026-12-31"],
                            "minute_history_note": dia.get("minute_history_note", ""),
                        }
                    if "multiple_testing_vs_e5" in data and "multiple_testing_holm_bonferroni" not in data:
                        data["multiple_testing_holm_bonferroni"] = data["multiple_testing_vs_e5"]
                    if "split_protocol" in data and "holdout_label" not in data["split_protocol"]:
                        data["split_protocol"]["holdout_label"] = data["split_protocol"].get("holdout", "")
                    data["legacy_v1106_report_preserved"] = LEGACY_BACKTEST_PATH.is_file()
                return data
            except Exception:
                continue
    return None


# ==========================================================================================================
# Unified E0..E6 Model Scoring (Trained JSON Bundle Primary — Exact Train/Online Parity!)
# ==========================================================================================================
def _score_model_unified(
    model_id: str,
    ctx: dict[str, Any],
    *,
    task_key: str,
    horizon_days: int = 1,
) -> dict[str, Any]:
    fin = ctx["financial"]
    code = ctx["subject"]["code"]
    cutoff = ctx["data_cutoff_at"]
    ref_p = fin.get("prev_close") if fin.get("ok") else None
    atr_pct = fin.get("atr14_pct") if fin.get("ok") else None

    if model_id == "E0_random_seeded":
        seed_hex = hashlib.sha256(f"{code}|{cutoff}|{task_key}|{horizon_days}".encode("utf-8")).hexdigest()[:16]
        rng = random.Random(int(seed_hex, 16))
        sigma = max(0.005, min(0.06, float(atr_pct or 0.02) * 0.6))
        pred_ret = rng.gauss(0.0, sigma * math.sqrt(max(1, horizon_days)) * 0.25) if fin.get("ok") else None
        direction = rng.choice(["down", "flat", "up"])
        pred_p = round(float(ref_p) * (1.0 + pred_ret), 3) if (ref_p and pred_ret is not None) else None
        hw = round(float(ref_p) * float(atr_pct or 0.02) * math.sqrt(horizon_days) * 1.25, 3) if ref_p else None
        return {
            "ok": bool(fin.get("ok")),
            "model_id": model_id,
            "model_version": EASTERN_MODELS[model_id]["version"],
            "bundle_sha256": "",
            "raw_score": round(pred_ret or 0.0, 5),
            "pred_ret": pred_ret,
            "pred_price": pred_p,
            "pred_low80": round(max(0.01, pred_p - hw), 3) if (pred_p and hw) else None,
            "pred_high80": round(pred_p + hw, 3) if (pred_p and hw) else None,
            "proba_3class": [1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0],
            "direction": direction,
            "calibration_status": "random_control_reference",
            "note": f"固定随机种子对照 (seed={seed_hex[:8]})",
        }

    # Trained JSON bundle exact inference (identical weights/scalers/q80 as offline backtest!)
    fmap = extract_online_feature_map(ctx)
    inf = infer_trained_model_exact(model_id, horizon_days, fmap, ref_price=ref_p, atr14_pct=atr_pct)
    if inf.get("ok"):
        return {
            "ok": True,
            "model_id": model_id,
            "model_version": inf["model_version"],
            "bundle_sha256": inf["bundle_sha256"],
            "raw_score": round(float(inf["pred_ret"]), 5),
            "pred_ret": float(inf["pred_ret"]),
            "pred_price": round(float(inf["pred_price"]), 3) if inf["pred_price"] is not None else None,
            "pred_low80": round(max(0.01, float(inf["pred_low80"])), 3) if inf["pred_low80"] is not None else None,
            "pred_high80": round(float(inf["pred_high80"]), 3) if inf["pred_high80"] is not None else None,
            "proba_3class": [round(float(x), 4) for x in inf["proba_3class"]],
            "direction": inf["direction"],
            "hi_scale": inf.get("hi_scale"),
            "lo_scale": inf.get("lo_scale"),
            "calibration_status": "calib_2024_conformal_q80_historical_only",
            "note": f"训练同权重在线推理（包 {inf['bundle_sha256'][:8]}，T+{inf['trained_horizon']}）",
        }

    # Missing financial features or bundle -> honestly unavailable (NEVER silently substitute hand-crafted rule weights and cite trained accuracy!)
    return {
        "ok": False,
        "model_id": model_id,
        "model_version": inf.get("model_version", f"unavailable:{model_id}"),
        "bundle_sha256": "",
        "raw_score": 0.0,
        "pred_ret": None,
        "pred_price": None,
        "pred_low80": None,
        "pred_high80": None,
        "proba_3class": None,
        "direction": "unavailable",
        "calibration_status": "unavailable",
        "note": f"无法执行同权重推理：{inf.get('reason', '缺少特征或模型包')}",
    }


def _session_group_for_time(t: dt.datetime) -> str:
    hm = (t.hour, t.minute)
    if hm < (9, 30):
        return "pre_market"
    if (9, 30) <= hm <= (9, 45):
        return "post_open"
    if (11, 30) < hm < (13, 0):
        return "lunch"
    if hm >= (15, 0):
        return "post_close"
    return "intraday"


def _make_event_id(parts: list[Any]) -> str:
    return "elab_" + hashlib.sha256("|".join(str(x) for x in parts).encode("utf-8")).hexdigest()[:24]


# ==========================================================================================================
# True Causal Intraday Minute Rolling Forecasts (5/15/30/60m) — Strictly Separated from Full-Day Curve (§4)
# ==========================================================================================================
def _advance_trading_minute(hhmm: str, delta_min: int) -> tuple[str, bool]:
    """Advance HH:MM strictly within A-share continuous trading minutes (09:30-11:30, 13:00-15:00)."""
    h, m = int(hhmm[:2]), int(hhmm[3:5])
    cur = h * 60 + m
    rem = int(delta_min)
    crossed_lunch = False
    while rem > 0:
        cur += 1
        if cur == 11 * 60 + 31:
            cur = 13 * 60 + 1
            crossed_lunch = True
        if cur > 15 * 60:
            return ("15:00", True)
        rem -= 1
    return (f"{cur // 60:02d}:{cur % 60:02d}", crossed_lunch)


def run_intraday_minute_rolling(
    ctx: dict[str, Any],
    *,
    horizons_min: tuple[int, ...] = (5, 15, 30, 60),
    freeze: bool = False,
    run_id: str = "",
    cohort: str = "forward_2027",
) -> dict[str, Any]:
    """Task #9: True causal intraday 5/15/30/60m rolling forecasts using ONLY completed 1m bars <= cutoff."""
    m1 = ctx.get("m1_bars") or []
    if len(m1) < 3:
        return {
            "ok": False,
            "prediction_kind": "intraday_minute_rolling",
            "status": "insufficient_completed_m1_bars",
            "reason": f"截点 {ctx['bj_time']} 前已完成有效1分钟线仅 {len(m1)} 根（至少需要3根），禁止生成分钟滚动预测。",
            "forecasts": [],
            "frozen_count": 0,
        }
    last_bar = m1[-1]
    cutoff_hhmm = str(last_bar["time"])[:5]
    ref_p = float(last_bar["close"])
    closes = [float(b["close"]) for b in m1]
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0 and closes[i] > 0]
    sigma_1m = math.sqrt(sum(r * r for r in rets[-20:]) / max(1, len(rets[-20:]))) if rets else 0.0012
    sigma_1m = max(0.0004, min(0.015, sigma_1m))
    # Short-horizon observable momentum + Eastern chart bias (experimental deduction)
    mom_3m = (closes[-1] / closes[-3] - 1.0) if len(closes) >= 3 else 0.0
    qm_bias = float(ctx["charts"]["qimen"]["features"].get("qm_dh_rel_score", 0.0)) * 0.0002

    out_rows = []
    frozen_n = 0
    gen_at = ecal.to_bj(ctx["bj_time"]).strftime("%Y-%m-%d %H:%M:%S")
    data_cut = f"{ctx['trade_date']} {cutoff_hhmm}:00"
    for hm in horizons_min:
        tgt_hhmm, crossed = _advance_trading_minute(cutoff_hhmm, hm)
        # Conservative damped drift + volatility band
        drift = max(-0.02, min(0.02, 0.20 * mom_3m + qm_bias)) * math.sqrt(hm / 5.0)
        pred_p = round(ref_p * (1.0 + drift), 3)
        band = round(ref_p * sigma_1m * math.sqrt(hm) * 1.28, 3)
        direction = "up" if drift > 0.001 else ("down" if drift < -0.001 else "flat")
        row = {
            "horizon_min": hm,
            "horizon_label": f"{hm}m",
            "cutoff_time": cutoff_hhmm,
            "target_time": tgt_hhmm,
            "crosses_session": crossed,
            "ref_price": ref_p,
            "pred_price": pred_p,
            "pred_low": round(max(0.01, pred_p - band), 3),
            "pred_high": round(pred_p + band, 3),
            "pred_pct": round((pred_p / ref_p - 1.0) * 100.0, 3),
            "direction": direction,
            "prediction_kind": "intraday_minute_rolling",
            "calibration_status": "experimental_deduction_uncalibrated",
        }
        out_rows.append(row)
        if freeze and ctx["freeze_eligible"] and not crossed:
            ev_id = _make_event_id([
                FORWARD_PROTOCOL_ID, cohort, ctx["subject"]["code"], "intraday_minute_horizon",
                "E6_fusion_financial_eastern", "v1.10.6.1-minute-exp-v1", "intraday", data_cut, ctx["trade_date"], f"{hm}m",
            ])
            if _insert_frozen_prediction({
                "event_id": ev_id, "run_id": run_id or "manual", "protocol_id": FORWARD_PROTOCOL_ID,
                "cohort": cohort, "subject_code": ctx["subject"]["code"], "subject_name": ctx["subject"]["name"],
                "subject_type": ctx["subject"]["subject_type"], "task_key": "intraday_minute_horizon",
                "model_id": "E6_fusion_financial_eastern", "model_version": "v1.10.6.1-minute-exp-v1",
                "session_group": "intraday", "signal_trade_date": ctx["trade_date"],
                "generated_at": gen_at, "data_cutoff_at": data_cut,
                "target_date": ctx["trade_date"], "target_time": tgt_hhmm,
                "target_window": f"{cutoff_hhmm}->{tgt_hhmm}", "horizon_label": f"{hm}m",
                "price_basis_ref": "completed_m1_close", "ref_price": ref_p,
                "pred_direction": direction, "pred_price": pred_p, "pred_pct": row["pred_pct"],
                "pred_low": row["pred_low"], "pred_high": row["pred_high"],
                "pred_high_window": "", "pred_low_window": "",
                "target_hit_price": None, "target_hit_prob": None, "prob_calibrated": 0,
                "calibration_status": "experimental_deduction_uncalibrated",
                "data_quality_status": ctx["data_quality_status"],
                "price_tier": ctx["price_tier"], "market_regime": ctx["market_regime"],
                "ab_type_at_cutoff": ctx["ab_type_at_cutoff"],
                "prediction_kind": "intraday_minute_rolling", "bundle_sha256": "",
                "payload_json": json.dumps(row, ensure_ascii=False),
            }):
                frozen_n += 1

    return {
        "ok": True,
        "prediction_kind": "intraday_minute_rolling",
        "cutoff_time": cutoff_hhmm,
        "anchor_minute": cutoff_hhmm,
        "anchor_price": ref_p,
        "completed_m1_count": len(m1),
        "completed_bar_count": len(m1),
        "forecasts": out_rows,
        "frozen_count": frozen_n,
    }


# ==========================================================================================================
# Full-Day Reference Curve (Distinct from Rolling!), High/Low Windows, 1..10d Table & Custom Target
# ==========================================================================================================
def build_intraday_timeline_and_hl(
    ctx: dict[str, Any],
    model_id: str,
    *,
    step_min: int = 15,
) -> dict[str, Any]:
    step = 5 if int(step_min) == 5 else 15
    fin = ctx["financial"]
    if not fin.get("ok") or not fin.get("prev_close"):
        return {
            "ok": False, "prediction_kind": "full_day_reference_curve",
            "status": "insufficient_data", "reason": "缺少可观测历史行情，拒绝凭空生成全天参考曲线与高低点。", "nodes": [],
        }
    ref_p = float(fin["prev_close"])
    atr14 = float(fin["atr14"] or ref_p * 0.02)
    sig = _score_model_unified(model_id, ctx, task_key="stock_today_close", horizon_days=1)
    if not sig["ok"]:
        return {"ok": False, "prediction_kind": "full_day_reference_curve", "status": "unavailable", "reason": sig["note"], "nodes": []}

    pred_close = float(sig["pred_price"] or ref_p)
    pred_ret = float(sig["pred_ret"] or 0.0)
    hi_sc = float(sig.get("hi_scale") or 0.65)
    lo_sc = float(sig.get("lo_scale") or 0.65)
    pred_high = round(max(ref_p, pred_close, ref_p + hi_sc * atr14), 2)
    pred_low = round(max(0.01, min(ref_p, pred_close, ref_p - lo_sc * atr14)), 2)
    pred_open = round(ref_p * (1.0 + pred_ret * 0.25), 2)

    if pred_ret > 0.002:
        low_win, high_win, high_first = "09:30-10:00", "14:00-15:00", False
    elif pred_ret < -0.002:
        low_win, high_win, high_first = "14:00-15:00", "09:30-10:00", True
    elif pred_ret >= 0:
        low_win, high_win, high_first = "10:00-10:30", "13:00-14:00", False
    else:
        low_win, high_win, high_first = "13:00-14:00", "10:00-10:30", True

    times: list[str] = []
    for h_s, m_s, h_e, m_e in ((9, 30, 11, 30), (13, 0, 15, 0)):
        cur = dt.datetime(2027, 1, 5, h_s, m_s) + dt.timedelta(minutes=step)
        end = dt.datetime(2027, 1, 5, h_e, m_e)
        while cur <= end:
            times.append(cur.strftime("%H:%M"))
            cur += dt.timedelta(minutes=step)

    m1_map = {str(b.get("time") or "")[:5]: float(b["close"]) for b in (ctx.get("m1_bars") or []) if b.get("close")}
    sigma = float(fin["sigma_daily"])
    amp_half = max(0.004, (pred_high - pred_low) / max(2.0 * ref_p, 0.02))
    nodes = []
    n = len(times)
    for idx, hhmm in enumerate(times):
        frac = (idx + 1) / float(max(1, n))
        wave = math.sin(math.pi * frac) * (0.45 * amp_half * (1.0 if high_first else -1.0))
        p_mid = round(ref_p * (1.0 + pred_ret * frac + wave * (1.0 - 0.5 * frac)), 2)
        band = round(ref_p * sigma * math.sqrt(frac) * 0.9, 2)
        act_p = m1_map.get(hhmm)
        nodes.append({
            "time": hhmm, "pred_price": p_mid,
            "band_low": round(max(0.01, p_mid - band), 2), "band_high": round(p_mid + band, 2),
            "pred_pct_vs_ref": round((p_mid / ref_p - 1.0) * 100.0, 2),
            "actual_price": round(act_p, 2) if act_p is not None else None,
            "error_yuan": round(act_p - p_mid, 3) if act_p is not None else None,
            "direction_hit": ((act_p - ref_p) * (p_mid - ref_p) >= 0) if act_p is not None else None,
        })

    return {
        "ok": True,
        "prediction_kind": "full_day_reference_curve",
        "curve_disclaimer": "全天参考推演曲线（实验性推演），与盘中5/15/30/60分钟真实滚动预测严格区分。",
        "model_id": model_id,
        "model_version": sig["model_version"],
        "step_min": step,
        "ref_price": ref_p,
        "price_basis_ref": "prev_close",
        "pred_open": pred_open,
        "pred_close": round(pred_close, 2),
        "pred_high": pred_high,
        "pred_low": pred_low,
        "pred_amplitude_pct": round((pred_high - pred_low) / max(ref_p, 0.01) * 100.0, 2),
        "pred_high_window": high_win,
        "pred_low_window": low_win,
        "high_before_low": high_first,
        "hl_tie_rule": HL_TIE_RULE,
        "calibration_status": sig["calibration_status"],
        "nodes": nodes,
    }


def build_multi_day_1_10d_table(ctx: dict[str, Any], model_id: str) -> dict[str, Any]:
    fin = ctx["financial"]
    if not fin.get("ok") or not fin.get("prev_close"):
        return {"ok": False, "status": "insufficient_data", "rows": []}
    ref_p = float(fin["prev_close"])
    t = ecal.to_bj(ctx["bj_time"])
    future_days = _next_trading_days(t.date(), 10, include_start=False)
    rows = []
    stage_high_p, stage_high_d = -1.0, ""
    stage_low_p, stage_low_d = 1e9, ""
    for h_idx, td in enumerate(future_days, start=1):
        sig = _score_model_unified(model_id, ctx, task_key="stock_next_1_10d_prices", horizon_days=h_idx)
        if not sig["ok"] or sig["pred_price"] is None:
            return {"ok": False, "status": "unavailable", "rows": []}
        p_close = round(float(sig["pred_price"]), 2)
        p_lo = round(float(sig["pred_low80"]), 2) if sig["pred_low80"] else round(p_close * 0.97, 2)
        p_hi = round(float(sig["pred_high80"]), 2) if sig["pred_high80"] else round(p_close * 1.03, 2)
        if p_hi > stage_high_p:
            stage_high_p, stage_high_d = p_hi, td
        if p_lo < stage_low_p:
            stage_low_p, stage_low_d = p_lo, td
        rows.append({
            "horizon_day": h_idx, "target_date": td, "pred_direction": sig["direction"],
            "pred_close": p_close, "pred_low": p_lo, "pred_high": p_hi,
            "pred_pct_vs_ref": round((p_close / ref_p - 1.0) * 100.0, 2),
            "price_basis_ref": "prev_close", "model_version": sig["model_version"],
            "time_granularity_note": "日级范围与阶段交易日窗口（远期不做无依据的分钟级时刻预测）" if h_idx >= 4 else "支持日级价格范围观察",
        })
    return {
        "ok": True, "model_id": model_id, "ref_price": ref_p, "price_basis_ref": "prev_close",
        "stage_high_price": stage_high_p, "stage_high_likely_date": stage_high_d,
        "stage_low_price": stage_low_p, "stage_low_likely_date": stage_low_d,
        "rows": rows,
    }


def evaluate_custom_target_price(
    ctx: dict[str, Any],
    *,
    target_price: float,
    horizon_days: int = 3,
    stop_price: float | None = None,
    model_id: str = "E6_fusion_financial_eastern",
) -> dict[str, Any]:
    fin = ctx["financial"]
    if not fin.get("ok") or not fin.get("ref_price"):
        return {"ok": False, "status": "insufficient_data", "reason": "缺少可观测历史行情，无法进行目标价研究。"}
    tp = float(target_price)
    if tp <= 0:
        raise ValueError("目标价格必须大于 0")
    ref_p = float(fin["ref_price"])
    sigma = float(fin["sigma_daily"])
    h = max(1, min(10, int(horizon_days)))
    t = ecal.to_bj(ctx["bj_time"])
    include_today = (t.hour < 15 and ctx["is_trading_day"])
    target_dates = _next_trading_days(t.date(), h, include_start=include_today)
    dist_pct = (tp / ref_p - 1.0) * 100.0
    z = abs(math.log(tp / ref_p)) / max(sigma * math.sqrt(h), 1e-4)
    raw_ref_prob = max(0.01, min(0.99, math.erfc(z / math.sqrt(2.0))))
    sig = _score_model_unified(model_id, ctx, task_key="custom_target_price_hit", horizon_days=h)

    dual_barrier = None
    if stop_price is not None and float(stop_price) > 0:
        sp = float(stop_price)
        d_up, d_dn = abs(tp - ref_p), abs(ref_p - sp)
        tp_first_ref = round(d_dn / (d_up + d_dn), 4) if (d_up + d_dn) > 0 else 0.5
        dual_barrier = {
            "take_profit_price": round(tp, 2), "stop_loss_price": round(sp, 2),
            "tp_first_theoretical_ref": tp_first_ref, "sl_first_theoretical_ref": round(1.0 - tp_first_ref, 4),
            "calibration_status": "uncalibrated_theoretical_reference",
            "note": "理论随机游走触及先后参考，非实证胜率；同根分钟双触止盈止损标 same_bar_unknown。",
        }

    return {
        "ok": True, "subject_code": ctx["subject"]["code"], "model_id": model_id,
        "ref_price": ref_p, "price_basis_ref": fin["price_basis_ref"],
        "target_price": round(tp, 2), "distance_pct": round(dist_pct, 2),
        "horizon_days": h, "target_dates": target_dates,
        "theoretical_touch_ref": round(raw_ref_prob, 4),
        "calibrated_hit_probability": None, "prob_calibrated": False,
        "calibration_status": "uncalibrated_insufficient_sample",
        "expected_first_touch_window": "09:30-10:30" if abs(dist_pct) <= 1.5 else (f"未来第1~{h}交易日" if h > 1 else "13:00-15:00"),
        "model_direction_bias": sig.get("direction", "unavailable"),
        "dual_barrier": dual_barrier,
        "warnings": [
            "多日目标价核验将遍历窗口内全部交易日（缺数据记为 insufficient_data，绝不误判为未触及）。",
            "价格触及不等于可成交（涨跌停、流动性、滑点及T+1约束）。",
            "到期未触及永久记为 not_hit，严禁删除失败记录。",
        ],
    }


# ==========================================================================================================
# Unified Comprehensive Prediction, Strict Freeze & Multi-Task Lifecycle
# ==========================================================================================================
def run_comprehensive_prediction(
    query: str,
    *,
    horizon_days: int = 1,
    target_price: float | None = None,
    stop_price: float | None = None,
    timeline_step_min: int = 15,
    freeze: bool = False,
    now_bj: dt.datetime | str | None = None,
    allow_custom_clock: bool = True,
    allow_remote: bool = False,
    bars_override: list[dict] | None = None,
    m1_override: list[dict] | None = None,
    quote_override: dict | None = None,
    cohort: str = "forward_2027",
    extra_tasks: bool = False,
) -> dict[str, Any]:
    """Run all enabled models (E0..E6) with exact trained-bundle parity, strict server-clock causality,
    19-task support, intraday rolling forecasts, full-day curve, 1-10d table, and exact DB rowcount reporting.
    """
    cfg = get_lab_settings()
    if not cfg.get("enabled"):
        return {"ok": False, "status": "lab_disabled", "message": "东方象数量化实验室当前已关闭（关闭后零资源占用，不影响正式软件）。"}

    # Section 5 items 1 & 2: External HTTP freeze into forward_2027 MUST use server real Beijing time!
    if freeze and cohort == "forward_2027" and now_bj is not None and not allow_custom_clock:
        raise ValueError("正式前向预测禁止通过外部API指定历史生成时间（必须使用服务器真实北京时间）")
    t = ecal.to_bj(now_bj) if (now_bj is not None and allow_custom_clock) else ecal.to_bj()
    actual_gen_time = t.strftime("%Y-%m-%d %H:%M:%S")

    ctx = fetch_subject_context(
        query, now_bj=t, allow_remote=allow_remote,
        bars_override=bars_override, m1_override=m1_override, quote_override=quote_override,
    )
    h = max(1, min(10, int(horizon_days)))
    fin = ctx["financial"]
    enabled_models = [m for m in EASTERN_MODELS if cfg["enabled_models"].get(m, True)]
    include_today = (t.hour < 15 and ctx["is_trading_day"])
    target_dates = _next_trading_days(t.date(), h, include_start=include_today)
    primary_target_date = target_dates[-1] if target_dates else t.date().isoformat()
    sess_group = _session_group_for_time(t)
    run_id = f"run_{t.strftime('%Y%m%d%H%M%S')}_{hashlib.sha256((ctx['subject']['code'] + str(time.time_ns())).encode()).hexdigest()[:8]}"

    model_rows: list[dict[str, Any]] = []
    frozen_ids: list[str] = []
    freeze_skipped_reason = "" if ctx["freeze_eligible"] else f"数据质量未通过冻结门禁({ctx['data_quality_status']}: {ctx['data_quality_reason']})"

    primary_task = (
        "index_today_dir" if (ctx["subject"]["subject_type"] == "index" and h == 1) else
        "index_multi_dir" if (ctx["subject"]["subject_type"] == "index" and h > 1) else
        "sector_strength" if ctx["subject"]["subject_type"] == "sector" else
        "stock_today_close" if h == 1 else "stock_next_1_10d_prices"
    )

    for mid in enabled_models:
        mmeta = EASTERN_MODELS[mid]
        sig = _score_model_unified(mid, ctx, task_key=primary_task, horizon_days=h)
        ref_p = fin.get("prev_close")
        pred_p = sig.get("pred_price")
        pred_pct = round((pred_p / ref_p - 1.0) * 100.0, 2) if (pred_p and ref_p) else None

        row = {
            "model_id": mid, "short": mmeta["short"], "name": mmeta["name"], "category": mmeta["category"],
            "model_version": sig["model_version"], "bundle_sha256": sig.get("bundle_sha256", ""),
            "ok": sig["ok"], "direction": sig["direction"], "raw_score": sig["raw_score"],
            "proba_3class": sig.get("proba_3class"),
            "ref_price": ref_p, "price_basis_ref": "prev_close",
            "pred_price": round(pred_p, 2) if pred_p is not None else None,
            "pred_pct": pred_pct,
            "pred_low": round(sig["pred_low80"], 2) if sig.get("pred_low80") is not None else None,
            "pred_high": round(sig["pred_high80"], 2) if sig.get("pred_high80") is not None else None,
            "target_date": primary_target_date,
            "calibration_status": sig["calibration_status"],
            "evidence_status": "historical_backtest_parity_unverified_2027",
            "note": sig["note"],
        }
        model_rows.append(row)

        if freeze and ctx["freeze_eligible"] and sig["ok"]:
            ev_id = _make_event_id([
                FORWARD_PROTOCOL_ID, cohort, ctx["subject"]["code"], primary_task,
                mid, sig["model_version"], sess_group, ctx["trade_date"], ctx["data_cutoff_at"], primary_target_date, h,
            ])
            inserted = _insert_frozen_prediction({
                "event_id": ev_id, "run_id": run_id, "protocol_id": FORWARD_PROTOCOL_ID, "cohort": cohort,
                "subject_code": ctx["subject"]["code"], "subject_name": ctx["subject"]["name"],
                "subject_type": ctx["subject"]["subject_type"], "task_key": primary_task,
                "model_id": mid, "model_version": sig["model_version"], "session_group": sess_group,
                "signal_trade_date": ctx["trade_date"], "generated_at": actual_gen_time,
                "data_cutoff_at": ctx["data_cutoff_at"], "target_date": primary_target_date, "target_time": "",
                "target_window": f"T+{h}", "horizon_label": f"T+{h}",
                "price_basis_ref": "prev_close", "ref_price": ref_p,
                "pred_direction": sig["direction"], "pred_price": pred_p, "pred_pct": pred_pct,
                "pred_low": sig.get("pred_low80"), "pred_high": sig.get("pred_high80"),
                "pred_high_window": "", "pred_low_window": "",
                "target_hit_price": None, "target_hit_prob": None, "prob_calibrated": 0,
                "calibration_status": sig["calibration_status"], "data_quality_status": ctx["data_quality_status"],
                "price_tier": ctx["price_tier"], "market_regime": ctx["market_regime"],
                "ab_type_at_cutoff": ctx["ab_type_at_cutoff"],
                "prediction_kind": "daily_trained", "bundle_sha256": sig.get("bundle_sha256", ""),
                "payload_json": json.dumps({"proba_3class": sig.get("proba_3class"), "note": sig["note"]}, ensure_ascii=False),
            })
            if inserted:
                frozen_ids.append(ev_id)

    primary_mid = "E6_fusion_financial_eastern" if "E6_fusion_financial_eastern" in enabled_models else (enabled_models[0] if enabled_models else "E5_financial_quant_baseline")
    timeline = build_intraday_timeline_and_hl(ctx, primary_mid, step_min=timeline_step_min)
    table_10d = build_multi_day_1_10d_table(ctx, primary_mid)
    minute_rolling = run_intraday_minute_rolling(ctx, freeze=(freeze and extra_tasks), run_id=run_id, cohort=cohort)
    custom_target = (
        evaluate_custom_target_price(ctx, target_price=target_price, horizon_days=h, stop_price=stop_price, model_id=primary_mid)
        if target_price and float(target_price) > 0 else None
    )

    # Freeze HL time-window & O/H/L tasks when requested (extra_tasks or stock daily)
    if freeze and ctx["freeze_eligible"] and timeline.get("ok"):
        ev_hl = _make_event_id([
            FORWARD_PROTOCOL_ID, cohort, ctx["subject"]["code"], "intraday_hl_time_window",
            primary_mid, timeline["model_version"], sess_group, ctx["trade_date"], ctx["data_cutoff_at"], primary_target_date,
        ])
        if _insert_frozen_prediction({
            "event_id": ev_hl, "run_id": run_id, "protocol_id": FORWARD_PROTOCOL_ID, "cohort": cohort,
            "subject_code": ctx["subject"]["code"], "subject_name": ctx["subject"]["name"],
            "subject_type": ctx["subject"]["subject_type"], "task_key": "intraday_hl_time_window",
            "model_id": primary_mid, "model_version": timeline["model_version"], "session_group": sess_group,
            "signal_trade_date": ctx["trade_date"], "generated_at": actual_gen_time,
            "data_cutoff_at": ctx["data_cutoff_at"], "target_date": primary_target_date, "target_time": "",
            "target_window": f"H:{timeline['pred_high_window']}|L:{timeline['pred_low_window']}",
            "horizon_label": "T+1", "price_basis_ref": "prev_close", "ref_price": timeline["ref_price"],
            "pred_direction": "up" if timeline["pred_close"] >= timeline["ref_price"] else "down",
            "pred_price": timeline["pred_close"], "pred_pct": round((timeline["pred_close"] / timeline["ref_price"] - 1.0) * 100.0, 2),
            "pred_low": timeline["pred_low"], "pred_high": timeline["pred_high"],
            "pred_high_window": timeline["pred_high_window"], "pred_low_window": timeline["pred_low_window"],
            "target_hit_price": None, "target_hit_prob": None, "prob_calibrated": 0,
            "calibration_status": timeline["calibration_status"], "data_quality_status": ctx["data_quality_status"],
            "price_tier": ctx["price_tier"], "market_regime": ctx["market_regime"],
            "ab_type_at_cutoff": ctx["ab_type_at_cutoff"],
            "prediction_kind": "full_day_reference_curve", "bundle_sha256": "",
            "payload_json": json.dumps({
                "pred_open": timeline["pred_open"], "pred_high": timeline["pred_high"],
                "pred_low": timeline["pred_low"], "pred_close": timeline["pred_close"],
                "pred_high_window": timeline["pred_high_window"], "pred_low_window": timeline["pred_low_window"],
                "high_before_low": timeline["high_before_low"],
            }, ensure_ascii=False),
        }):
            frozen_ids.append(ev_hl)

        if extra_tasks and ctx["subject"]["subject_type"] == "stock":
            # Also freeze dedicated open/high/low/gap/L5 experimental tasks for full 19-task tracking
            for tkey, pval in (
                ("stock_today_open", timeline["pred_open"]),
                ("stock_today_high", timeline["pred_high"]),
                ("stock_today_low", timeline["pred_low"]),
                ("volatility_amplitude", timeline["pred_amplitude_pct"]),
                ("five_day_low_special", fin.get("l5")),
            ):
                ev_ex = _make_event_id([
                    FORWARD_PROTOCOL_ID, cohort, ctx["subject"]["code"], tkey,
                    primary_mid, timeline["model_version"], sess_group, ctx["trade_date"], ctx["data_cutoff_at"], primary_target_date,
                ])
                if _insert_frozen_prediction({
                    "event_id": ev_ex, "run_id": run_id, "protocol_id": FORWARD_PROTOCOL_ID, "cohort": cohort,
                    "subject_code": ctx["subject"]["code"], "subject_name": ctx["subject"]["name"],
                    "subject_type": ctx["subject"]["subject_type"], "task_key": tkey,
                    "model_id": primary_mid, "model_version": timeline["model_version"], "session_group": sess_group,
                    "signal_trade_date": ctx["trade_date"], "generated_at": actual_gen_time,
                    "data_cutoff_at": ctx["data_cutoff_at"], "target_date": primary_target_date, "target_time": "",
                    "target_window": "T+1", "horizon_label": "T+1", "price_basis_ref": "prev_close",
                    "ref_price": timeline["ref_price"], "pred_direction": "flat", "pred_price": pval,
                    "pred_pct": None, "pred_low": timeline["pred_low"], "pred_high": timeline["pred_high"],
                    "pred_high_window": "", "pred_low_window": "", "target_hit_price": None, "target_hit_prob": None,
                    "prob_calibrated": 0, "calibration_status": "experimental_deduction_uncalibrated",
                    "data_quality_status": ctx["data_quality_status"], "price_tier": ctx["price_tier"],
                    "market_regime": ctx["market_regime"], "ab_type_at_cutoff": ctx["ab_type_at_cutoff"],
                    "prediction_kind": "daily_trained", "bundle_sha256": "",
                    "payload_json": json.dumps({"l5": fin.get("l5"), "support": fin.get("support"), "resistance": fin.get("resistance")}, ensure_ascii=False),
                }):
                    frozen_ids.append(ev_ex)

    if freeze and ctx["freeze_eligible"] and custom_target and custom_target.get("ok"):
        ev_tp = _make_event_id([
            FORWARD_PROTOCOL_ID, cohort, ctx["subject"]["code"], "custom_target_price_hit",
            primary_mid, EASTERN_MODELS[primary_mid]["version"], sess_group, ctx["trade_date"],
            ctx["data_cutoff_at"], primary_target_date, round(float(target_price), 2), h,
        ])
        if _insert_frozen_prediction({
            "event_id": ev_tp, "run_id": run_id, "protocol_id": FORWARD_PROTOCOL_ID, "cohort": cohort,
            "subject_code": ctx["subject"]["code"], "subject_name": ctx["subject"]["name"],
            "subject_type": ctx["subject"]["subject_type"], "task_key": "custom_target_price_hit",
            "model_id": primary_mid, "model_version": EASTERN_MODELS[primary_mid]["version"], "session_group": sess_group,
            "signal_trade_date": ctx["trade_date"], "generated_at": actual_gen_time,
            "data_cutoff_at": ctx["data_cutoff_at"], "target_date": primary_target_date, "target_time": "",
            "target_window": custom_target["expected_first_touch_window"],
            "horizon_label": f"{h}日目标价", "price_basis_ref": fin.get("price_basis_ref", "prev_close"),
            "ref_price": fin.get("ref_price"),
            "pred_direction": "up" if float(target_price) >= float(fin.get("ref_price") or 0) else "down",
            "pred_price": round(float(target_price), 2), "pred_pct": custom_target["distance_pct"],
            "pred_low": None, "pred_high": None, "pred_high_window": "", "pred_low_window": "",
            "target_hit_price": round(float(target_price), 2), "target_hit_prob": None, "prob_calibrated": 0,
            "calibration_status": "uncalibrated_insufficient_sample", "data_quality_status": ctx["data_quality_status"],
            "price_tier": ctx["price_tier"], "market_regime": ctx["market_regime"],
            "ab_type_at_cutoff": ctx["ab_type_at_cutoff"],
            "prediction_kind": "custom_target_study", "bundle_sha256": "",
            "payload_json": json.dumps(custom_target, ensure_ascii=False),
        }):
            frozen_ids.append(ev_tp)

    dirs = [r["direction"] for r in model_rows if r["ok"]]
    explanation = build_plain_explanation(ctx, model_rows, timeline, custom_target)
    return {
        "ok": True,
        "lab_version": LAB_VERSION,
        "experimental_banner": "【未经实证的实验性研究模块】v1.10.6.1 已实现离线回测与在线推理同权重一致；东方象数暂未证明显著优于纯金融基准，继续严格与正式交易隔离。",
        "formal_linkage_enabled": False,
        "run_id": run_id,
        "session_group": sess_group,
        "generated_at": actual_gen_time,
        "data_cutoff_at": ctx["data_cutoff_at"],
        "freeze_eligible": ctx["freeze_eligible"],
        "freeze_skipped_reason": freeze_skipped_reason,
        "frozen_count": len(frozen_ids) + int(minute_rolling.get("frozen_count", 0)),
        "frozen_event_ids": frozen_ids,
        "subject": ctx["subject"],
        "bj_time": ctx["bj_time"],
        "data_quality_status": ctx["data_quality_status"],
        "data_quality_reason": ctx["data_quality_reason"],
        "price_basis": ctx["price_basis"],
        "bar_source": ctx["bar_source"],
        "financial": fin,
        "calendar": ctx["charts"]["calendar"],
        "meihua": ctx["charts"]["meihua"],
        "bagua": ctx["charts"]["bagua"],
        "qimen": ctx["charts"]["qimen"],
        "model_comparison": model_rows,
        "model_consensus": {
            "up_count": dirs.count("up"), "down_count": dirs.count("down"), "flat_count": dirs.count("flat"),
            "note": "模型同向数量仅反映观点分布，绝不等同于真实上涨概率。",
        },
        "intraday_minute_rolling": minute_rolling,
        "intraday_timeline_and_hl": timeline,
        "multi_day_1_10d": table_10d,
        "custom_target": custom_target,
        "task_catalog_count": len(TASK_CATALOG_19),
        "explanation": explanation,
    }


def _insert_frozen_prediction(rec: dict[str, Any]) -> bool:
    ensure_lab_schema()
    with get_lab_conn() as c:
        cur = c.execute(
            """INSERT OR IGNORE INTO eastern_lab_predictions (
                event_id, run_id, protocol_id, cohort, subject_code, subject_name, subject_type,
                task_key, model_id, model_version, session_group, signal_trade_date,
                generated_at, data_cutoff_at, target_date, target_time, target_window, horizon_label,
                price_basis_ref, ref_price, pred_direction, pred_price, pred_pct, pred_low, pred_high,
                pred_high_window, pred_low_window, target_hit_price, target_hit_prob,
                prob_calibrated, calibration_status, data_quality_status,
                price_tier, market_regime, ab_type_at_cutoff, prediction_kind, bundle_sha256, payload_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rec["event_id"], rec["run_id"], rec["protocol_id"], rec["cohort"],
                rec["subject_code"], rec["subject_name"], rec["subject_type"],
                rec["task_key"], rec["model_id"], rec["model_version"], rec["session_group"],
                rec["signal_trade_date"], rec["generated_at"], rec["data_cutoff_at"],
                rec["target_date"], rec["target_time"], rec["target_window"], rec["horizon_label"],
                rec["price_basis_ref"], rec["ref_price"], rec["pred_direction"], rec["pred_price"],
                rec["pred_pct"], rec["pred_low"], rec["pred_high"], rec["pred_high_window"],
                rec["pred_low_window"], rec["target_hit_price"], rec["target_hit_prob"],
                int(rec["prob_calibrated"]), rec["calibration_status"], rec["data_quality_status"],
                rec["price_tier"], rec["market_regime"], rec["ab_type_at_cutoff"],
                rec["prediction_kind"], rec["bundle_sha256"], rec["payload_json"],
            ),
        )
        return bool(cur.rowcount)


# ==========================================================================================================
# Complete Verification: Independent Index/Sector/Stock, Complete-Day HL Time Error & Full-Window Target (§6 & §7)
# ==========================================================================================================
def _hhmm_to_minutes(hhmm: str) -> int | None:
    if not hhmm or len(hhmm) < 5 or hhmm[2] != ":":
        return None
    try:
        return int(hhmm[:2]) * 60 + int(hhmm[3:5])
    except ValueError:
        return None


def _time_error_to_window_min(actual_hhmm: str, window_label: str) -> int | None:
    m_act = _hhmm_to_minutes(actual_hhmm)
    bounds = HL_WINDOW_BOUNDS_MIN.get(window_label)
    if m_act is None or not bounds:
        return None
    lo, hi = bounds
    if lo <= m_act <= hi:
        return 0
    return min(abs(m_act - lo), abs(m_act - hi))


def _is_complete_trading_m1(m1_list: list[dict]) -> list[dict]:
    """Filter to valid trading-session 1m bars and confirm complete trading-day coverage (>=235 unique minutes)."""
    seen: dict[str, dict] = {}
    for b in m1_list or []:
        if b.get("is_demo") or int(b.get("complete", 1)) != 1:
            continue
        hhmm = str(b.get("time") or "")[:5]
        m = _hhmm_to_minutes(hhmm)
        if m is None:
            continue
        if (9 * 60 + 31 <= m <= 11 * 60 + 30) or (13 * 60 + 1 <= m <= 15 * 60):
            if float(b.get("close") or 0) > 0:
                seen[hhmm] = b
    if len(seen) < COMPLETE_MINUTE_DAY_MIN_BARS:
        return []
    return [seen[k] for k in sorted(seen.keys())]


def _resolve_daily_bar_for_code_date(
    code: str,
    stype: str,
    td: str,
    now_t: dt.datetime,
    daily_bars_by_code: dict[str, list[dict]] | None,
) -> dict | None:
    if daily_bars_by_code and code in daily_bars_by_code:
        return next((b for b in daily_bars_by_code[code] if str(b.get("date"))[:10] == td and not b.get("is_demo")), None)
    if stype == "index":
        res = load_specific_index_bars(code, limit=90, allow_remote=False)
        if res["ok"]:
            return next((b for b in res["bars"] if str(b.get("date"))[:10] == td), None)
        return None
    if stype == "sector":
        sec = code.replace("sector:", "")
        res = _load_sector_proxy_bars(sec, now_bj=now_t, limit=60)
        if res["ok"]:
            return next((b for b in res["bars"] if str(b.get("date"))[:10] == td), None)
        return None
    ab_raw = md.load_stock_bars_for_ab_research(code, limit=90, now_bj=now_t, allow_remote_refresh=False, enqueue_async_backfill=False)
    if ab_raw.get("basis_provenance_verified"):
        return next((b for b in ab_raw["bars"] if str(b.get("date"))[:10] == td), None)
    return None


def verify_pending_lab_predictions(
    *,
    now_bj: dt.datetime | str | None = None,
    daily_bars_by_code: dict[str, list[dict]] | None = None,
    minute_bars_by_code_day: dict[tuple[str, str], list[dict]] | None = None,
) -> dict[str, Any]:
    """Causally verify matured eastern_lab_predictions (stocks, indices, sectors, 5-60m rolling, HL time, multi-day targets)."""
    ensure_lab_schema()
    t = ecal.to_bj(now_bj)
    today_s = t.date().isoformat()
    now_hhmm = t.strftime("%H:%M")
    post_close = (t.hour, t.minute) >= (15, 5)
    verified_at = t.strftime("%Y-%m-%d %H:%M:%S")
    verified_n = 0
    missing_n = 0
    pending_unmatured_n = 0

    with get_lab_conn() as c:
        rows = c.execute(
            "SELECT * FROM eastern_lab_predictions WHERE status='pending' ORDER BY target_date ASC LIMIT 800"
        ).fetchall()
        for r in rows:
            d = dict(r)
            td = str(d["target_date"])
            code = str(d["subject_code"])
            stype = str(d["subject_type"])
            tkey = str(d["task_key"])

            # --- Branch A: True Intraday Minute Rolling Verification (Task #9) ---
            if tkey == "intraday_minute_horizon" and d.get("target_time"):
                tgt_hhmm = str(d["target_time"])[:5]
                if td > today_s or (td == today_s and now_hhmm <= tgt_hhmm):
                    pending_unmatured_n += 1
                    continue
                m1_raw = (minute_bars_by_code_day or {}).get((code, td))
                if m1_raw is None and stype == "stock":
                    try:
                        m1_raw = ma.get_bars(code, td) or []
                    except Exception:
                        m1_raw = []
                tgt_bar = next((b for b in (m1_raw or []) if str(b.get("time") or "")[:5] == tgt_hhmm and int(b.get("complete", 1)) == 1), None)
                if not tgt_bar:
                    missing_n += 1
                    continue
                act_c = float(tgt_bar["close"])
                ref_p = float(d["ref_price"] or 0)
                act_ret = (act_c / ref_p - 1.0) if ref_p > 0 else 0.0
                act_dir = "up" if act_ret > 0.001 else ("down" if act_ret < -0.001 else "flat")
                pred_p = float(d["pred_price"]) if d["pred_price"] is not None else None
                abs_err = round(abs(act_c - pred_p), 4) if pred_p is not None else None
                in_band = bool(float(d["pred_low"]) <= act_c <= float(d["pred_high"])) if (d["pred_low"] and d["pred_high"]) else None
                c.execute(
                    "UPDATE eastern_lab_predictions SET status='verified', verified_at=?, actual_json=?, metrics_json=? WHERE event_id=? AND status='pending'",
                    (
                        verified_at,
                        json.dumps({"date": td, "time": tgt_hhmm, "close": act_c, "actual_ret": round(act_ret, 5), "actual_dir": act_dir}, ensure_ascii=False),
                        json.dumps({
                            "abs_err_yuan": abs_err, "rel_err": round(abs_err / max(act_c, 0.01), 5) if abs_err is not None else None,
                            "dir_hit": (str(d["pred_direction"]) == act_dir), "in_band": in_band,
                            "pred_dir": d["pred_direction"], "actual_dir": act_dir,
                        }, ensure_ascii=False),
                        d["event_id"],
                    ),
                )
                verified_n += 1
                continue

            # --- Branch B: Multi-Day Custom Target Verification across ALL target_dates (Section 7) ---
            if tkey == "custom_target_price_hit" and d.get("target_hit_price"):
                pl = json.loads(d["payload_json"] or "{}")
                t_dates = list(pl.get("target_dates") or [td])
                tp = float(d["target_hit_price"])
                ref_p = float(d["ref_price"] or 0)
                db_info = pl.get("dual_barrier") or {}
                sp = float(db_info.get("stop_loss_price") or 0)

                hit_date = ""
                hit_time = ""
                barrier_order = ""
                any_missing = False
                any_unmatured = False

                for day_i in t_dates:
                    if day_i > today_s or (day_i == today_s and not post_close):
                        any_unmatured = True
                        break
                    bar_i = _resolve_daily_bar_for_code_date(code, stype, day_i, t, daily_bars_by_code)
                    if not bar_i:
                        any_missing = True
                        continue
                    bh, bl = float(bar_i.get("high") or bar_i["close"]), float(bar_i.get("low") or bar_i["close"])
                    day_hit_tp = (bl <= tp <= bh) or (tp >= ref_p and bh >= tp) or (tp < ref_p and bl <= tp)
                    day_hit_sl = bool(sp > 0 and bl <= sp)

                    if day_hit_tp or day_hit_sl:
                        m1_day = (minute_bars_by_code_day or {}).get((code, day_i))
                        if m1_day is None and stype == "stock":
                            try:
                                m1_day = ma.get_bars(code, day_i) or []
                            except Exception:
                                m1_day = []
                        if sp > 0 and m1_day:
                            for mb in m1_day:
                                mh, ml = float(mb.get("high") or mb["close"]), float(mb.get("low") or mb["close"])
                                h_tp = (ml <= tp <= mh) or (tp >= ref_p and mh >= tp) or (tp < ref_p and ml <= tp)
                                h_sl = (ml <= sp)
                                if h_tp and h_sl:
                                    barrier_order = "same_bar_unknown"
                                    hit_date = day_i
                                    hit_time = str(mb.get("time") or "")[:5]
                                    break
                                if h_tp:
                                    barrier_order = "tp_first"
                                    hit_date = day_i
                                    hit_time = str(mb.get("time") or "")[:5]
                                    break
                                if h_sl:
                                    barrier_order = "sl_first"
                                    hit_date = day_i
                                    hit_time = str(mb.get("time") or "")[:5]
                                    break
                        elif day_hit_tp:
                            hit_date = day_i
                            if m1_day:
                                hit_time = next((str(mb["time"])[:5] for mb in m1_day if float(mb.get("low") or mb["close"]) <= tp <= float(mb.get("high") or mb["close"])), "")
                            barrier_order = "tp_first" if not day_hit_sl else "same_day_no_m1_unknown"
                        else:
                            hit_date = day_i
                            barrier_order = "sl_first"
                        if hit_date:
                            break

                if barrier_order == "same_bar_unknown":
                    outcome = "same_bar_unknown"
                    new_status = "verified"
                elif hit_date and barrier_order in ("tp_first", "same_day_no_m1_unknown", ""):
                    outcome = "hit" if barrier_order != "same_day_no_m1_unknown" else "hit:same_day_unknown"
                    new_status = "verified"
                elif hit_date and barrier_order == "sl_first":
                    outcome = "not_hit:sl_first"
                    new_status = "verified"
                elif any_unmatured:
                    pending_unmatured_n += 1
                    continue  # Still waiting for remaining trading days in the window!
                elif any_missing:
                    # NEVER mark missing trading-day data as not_hit!
                    outcome = "insufficient_data"
                    missing_n += 1
                    c.execute(
                        "UPDATE eastern_lab_predictions SET actual_json=? WHERE event_id=? AND status='pending'",
                        (json.dumps({"target_outcome": outcome, "target_dates": t_dates, "note": "窗口内存在缺失交易日，不得误判为未触及"}, ensure_ascii=False), d["event_id"]),
                    )
                    continue
                else:
                    outcome = "not_hit"
                    new_status = "verified"

                c.execute(
                    "UPDATE eastern_lab_predictions SET status=?, verified_at=?, actual_json=?, metrics_json=? WHERE event_id=? AND status='pending'",
                    (
                        new_status, verified_at,
                        json.dumps({
                            "target_dates": t_dates, "target_outcome": outcome,
                            "first_hit_date": hit_date, "first_hit_time": hit_time,
                            "barrier_order": barrier_order,
                        }, ensure_ascii=False),
                        json.dumps({"target_hit": outcome == "hit", "target_outcome": outcome}, ensure_ascii=False),
                        d["event_id"],
                    ),
                )
                verified_n += 1
                continue

            # --- Branch C: Daily Stock / Index / Sector + Complete-Day High/Low Time Verification ---
            if td > today_s or (td == today_s and not post_close):
                pending_unmatured_n += 1
                continue
            actual_bar = _resolve_daily_bar_for_code_date(code, stype, td, t, daily_bars_by_code)
            if not actual_bar:
                missing_n += 1
                continue

            act_open = float(actual_bar.get("open") or 0)
            act_close = float(actual_bar.get("close") or 0)
            act_high = float(actual_bar.get("high") or act_close)
            act_low = float(actual_bar.get("low") or act_close)
            ref_p = float(d["ref_price"] or 0)
            act_ret = ((act_close / ref_p) - 1.0) if ref_p > 0 else 0.0
            act_dir = "up" if act_ret > FLAT_THRESH else ("down" if act_ret < -FLAT_THRESH else "flat")

            # Complete-day (>=235 unique trading minutes) check for High/Low first-occurrence times!
            m1_raw = (minute_bars_by_code_day or {}).get((code, td))
            if m1_raw is None and stype == "stock":
                try:
                    m1_raw = ma.get_bars(code, td) or []
                except Exception:
                    m1_raw = []
            m1_complete = _is_complete_trading_m1(m1_raw or [])
            hl_minute_status = "complete_day_verified" if m1_complete else ("partial_minute_bars_unverified" if m1_raw else "no_minute_bars")
            high_time_first = ""
            low_time_first = ""
            hi_t_err = None
            lo_t_err = None
            if m1_complete:
                mx = max(float(b.get("high") or b["close"]) for b in m1_complete)
                mn = min(float(b.get("low") or b["close"]) for b in m1_complete)
                high_time_first = next((str(b["time"])[:5] for b in m1_complete if float(b.get("high") or b["close"]) >= mx - 1e-6), "")
                low_time_first = next((str(b["time"])[:5] for b in m1_complete if float(b.get("low") or b["close"]) <= mn + 1e-6), "")
                if d.get("pred_high_window"):
                    hi_t_err = _time_error_to_window_min(high_time_first, str(d["pred_high_window"]))
                if d.get("pred_low_window"):
                    lo_t_err = _time_error_to_window_min(low_time_first, str(d["pred_low_window"]))

            # Target actual value depends on task_key (open/high/low/close)
            target_act_val = (
                act_open if tkey == "stock_today_open" else
                act_high if tkey == "stock_today_high" else
                act_low if tkey == "stock_today_low" else act_close
            )
            pred_p = float(d["pred_price"]) if d["pred_price"] is not None else None
            abs_err = round(abs(target_act_val - pred_p), 4) if pred_p is not None else None
            rel_err = round(abs_err / max(target_act_val, 0.01), 5) if abs_err is not None else None
            in_band = (
                bool(float(d["pred_low"]) <= act_close <= float(d["pred_high"]))
                if (d["pred_low"] is not None and d["pred_high"] is not None) else None
            )
            band_width_pct = (
                round((float(d["pred_high"]) - float(d["pred_low"])) / max(ref_p, 0.01) * 100.0, 3)
                if (d["pred_low"] is not None and d["pred_high"] is not None and ref_p > 0) else None
            )
            dir_hit = (str(d["pred_direction"]) == act_dir)

            hi_px_err = round(abs(act_high - float(d["pred_high"])), 4) if d.get("pred_high") else None
            lo_px_err = round(abs(act_low - float(d["pred_low"])), 4) if d.get("pred_low") else None
            hi_joint = bool(hi_t_err is not None and hi_t_err <= 15 and hi_px_err is not None and hi_px_err <= max(0.10, act_high * 0.01)) if hi_t_err is not None else None
            lo_joint = bool(lo_t_err is not None and lo_t_err <= 15 and lo_px_err is not None and lo_px_err <= max(0.10, act_low * 0.01)) if lo_t_err is not None else None

            actual_obj = {
                "date": td, "open": act_open, "high": act_high, "low": act_low, "close": act_close,
                "actual_ret": round(act_ret, 5), "actual_dir": act_dir,
                "hl_minute_status": hl_minute_status, "m1_valid_count": len(m1_complete),
                "high_time_first": high_time_first, "low_time_first": low_time_first,
                "hl_tie_rule": HL_TIE_RULE,
            }
            metrics_obj = {
                "abs_err_yuan": abs_err, "rel_err": rel_err,
                "hit_001": (abs_err <= 0.01) if abs_err is not None else None,
                "hit_005": (abs_err <= 0.05) if abs_err is not None else None,
                "hit_010": (abs_err <= 0.10) if abs_err is not None else None,
                "dir_hit": dir_hit, "pred_dir": str(d["pred_direction"]), "actual_dir": act_dir,
                "in_band": in_band, "band_width_pct": band_width_pct,
                "high_abs_err_yuan": hi_px_err, "low_abs_err_yuan": lo_px_err,
                "high_time_err_min": hi_t_err, "low_time_err_min": lo_t_err,
                "high_time_hit_5m": (hi_t_err <= 5) if hi_t_err is not None else None,
                "high_time_hit_15m": (hi_t_err <= 15) if hi_t_err is not None else None,
                "high_time_hit_30m": (hi_t_err <= 30) if hi_t_err is not None else None,
                "high_time_hit_60m": (hi_t_err <= 60) if hi_t_err is not None else None,
                "low_time_hit_5m": (lo_t_err <= 5) if lo_t_err is not None else None,
                "low_time_hit_15m": (lo_t_err <= 15) if lo_t_err is not None else None,
                "low_time_hit_30m": (lo_t_err <= 30) if lo_t_err is not None else None,
                "low_time_hit_60m": (lo_t_err <= 60) if lo_t_err is not None else None,
                "high_joint_hit": hi_joint, "low_joint_hit": lo_joint,
            }
            c.execute(
                "UPDATE eastern_lab_predictions SET status='verified', verified_at=?, actual_json=?, metrics_json=? WHERE event_id=? AND status='pending'",
                (verified_at, json.dumps(actual_obj, ensure_ascii=False), json.dumps(metrics_obj, ensure_ascii=False), d["event_id"]),
            )
            verified_n += 1

    return {
        "ok": True, "verified": verified_n, "missing_data_retry": missing_n,
        "pending_unmatured": pending_unmatured_n, "verified_at": verified_at,
    }


# ==========================================================================================================
# Multi-Dimensional 7-Model Independent Leaderboard (Section 8)
# ==========================================================================================================
def _bootstrap_day_ci(day_vals: list[float], *, n_boot: int = 200, seed: int = 20270601) -> list[float] | None:
    n = len(day_vals)
    if n < 5:
        return None
    rng = random.Random(seed)
    means = sorted(sum(day_vals[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    return [round(means[int(0.025 * n_boot)], 4), round(means[int(0.975 * n_boot)], 4)]


def get_forward_leaderboard(
    *,
    cohort: str = "forward_2027",
    task_key: str | None = None,
    subject_code: str | None = None,
    horizon_label: str | None = None,
    session_group: str | None = None,
    price_tier: str | None = None,
    market_regime: str | None = None,
    ab_type: str | None = None,
    model_version: str | None = None,
) -> dict[str, Any]:
    """Multi-dimensional 7-model independent leaderboard with strict signal-day counting & paired comparisons."""
    ensure_lab_schema()
    where = ["cohort=?"]
    params: list[Any] = [cohort]
    for col, val in (
        ("task_key", task_key), ("subject_code", subject_code), ("horizon_label", horizon_label),
        ("session_group", session_group), ("price_tier", price_tier), ("market_regime", market_regime),
        ("ab_type_at_cutoff", ab_type), ("model_version", model_version),
    ):
        if val and val != "all":
            where.append(f"{col}=?")
            params.append(val)

    with get_lab_conn() as c:
        rows = c.execute(
            f"SELECT * FROM eastern_lab_predictions WHERE {' AND '.join(where)} ORDER BY generated_at DESC",
            tuple(params),
        ).fetchall()
    all_rows = [dict(r) for r in rows]

    # Paired 7-model event detection: exact same (subject, signal_day, cutoff, task, horizon, target_date)
    event_groups: dict[tuple, dict[str, dict]] = {}
    for r in all_rows:
        if r["status"] != "verified":
            continue
        gk = (r["subject_code"], r["signal_trade_date"] or r["generated_at"][:10], r["data_cutoff_at"], r["task_key"], r["horizon_label"], r["target_date"])
        event_groups.setdefault(gk, {})[r["model_id"]] = r
    paired_keys = {gk for gk, m in event_groups.items() if len(m) == len(EASTERN_MODELS)}

    by_model: dict[str, list[dict]] = {m: [] for m in EASTERN_MODELS}
    for r in all_rows:
        by_model.setdefault(r["model_id"], []).append(r)

    board: list[dict[str, Any]] = []
    for mid, mmeta in EASTERN_MODELS.items():
        mrows = by_model.get(mid, [])
        ver = [x for x in mrows if x["status"] == "verified"]
        # STRICT 100-day rule (§8): count distinct signal_trade_date (NOT target_date, preventing 1-day multi-horizon inflation!)
        indep_pred_days = sorted({(x.get("signal_trade_date") or str(x["generated_at"])[:10]) for x in ver})
        n_days = len(indep_pred_days)

        errs, sq_errs, rel_errs, in_bands, widths = [], [], [], [], []
        hi_t_errs, lo_t_errs, t_hit_15, tgt_hits = [], [], [], []
        day_err_map: dict[str, list[float]] = {}
        cls_pairs: list[tuple[str, str]] = []
        paired_errs: list[float] = []

        for x in ver:
            mt = json.loads(x.get("metrics_json") or "{}")
            sday = x.get("signal_trade_date") or str(x["generated_at"])[:10]
            if mt.get("abs_err_yuan") is not None:
                e = float(mt["abs_err_yuan"])
                errs.append(e)
                sq_errs.append(e * e)
                day_err_map.setdefault(sday, []).append(e)
                gk = (x["subject_code"], sday, x["data_cutoff_at"], x["task_key"], x["horizon_label"], x["target_date"])
                if gk in paired_keys:
                    paired_errs.append(e)
            if mt.get("rel_err") is not None:
                rel_errs.append(float(mt["rel_err"]))
            if mt.get("in_band") is not None:
                in_bands.append(1.0 if mt["in_band"] else 0.0)
            if mt.get("band_width_pct") is not None:
                widths.append(float(mt["band_width_pct"]))
            if mt.get("pred_dir") and mt.get("actual_dir"):
                cls_pairs.append((str(mt["pred_dir"]), str(mt["actual_dir"])))
            if mt.get("high_time_err_min") is not None:
                hi_t_errs.append(float(mt["high_time_err_min"]))
            if mt.get("low_time_err_min") is not None:
                lo_t_errs.append(float(mt["low_time_err_min"]))
            if mt.get("high_time_hit_15m") is not None:
                t_hit_15.append(1.0 if mt["high_time_hit_15m"] else 0.0)
            if mt.get("target_hit") is not None:
                tgt_hits.append(1.0 if mt["target_hit"] else 0.0)

        # 3-class Precision/Recall + Balanced Acc
        per_class = {}
        recalls = []
        dir_acc = None
        bal_acc = None
        if cls_pairs:
            dir_acc = round(sum(1 for p, a in cls_pairs if p == a) / len(cls_pairs) * 100.0, 2)
            for cname in ("up", "flat", "down"):
                tp = sum(1 for p, a in cls_pairs if p == cname and a == cname)
                fp = sum(1 for p, a in cls_pairs if p == cname and a != cname)
                fn = sum(1 for p, a in cls_pairs if p != cname and a == cname)
                prec = round(tp / (tp + fp), 4) if (tp + fp) else 0.0
                rec = round(tp / (tp + fn), 4) if (tp + fn) else 0.0
                per_class[cname] = {"precision": prec, "recall": rec, "support": tp + fn}
                recalls.append(rec)
            bal_acc = round(sum(recalls) / 3.0 * 100.0, 2)

        day_means = [sum(v) / len(v) for _, v in sorted(day_err_map.items())]
        board.append({
            "model_id": mid, "short": mmeta["short"], "name": mmeta["name"], "category": mmeta["category"],
            "model_version": mmeta["version"],
            "total_frozen": len(mrows),
            "pending_count": sum(1 for x in mrows if x["status"] == "pending"),
            "verified_count": len(ver),
            "paired_7model_count": len(paired_errs),
            "paired_mae_yuan": round(sum(paired_errs) / len(paired_errs), 4) if paired_errs else None,
            "independent_trading_days": n_days,
            "independent_prediction_days": n_days,
            "promotion_gate_days": PROMOTION_MIN_TRADING_DAYS,
            "promotion_ready": False,
            "evidence_status": "insufficient_forward_days" if n_days < PROMOTION_MIN_TRADING_DAYS else "eligible_for_review",
            "mae_yuan": round(sum(errs) / len(errs), 4) if errs else None,
            "mae_day_block_ci95": _bootstrap_day_ci(day_means),
            "rmse_yuan": round(math.sqrt(sum(sq_errs) / len(sq_errs)), 4) if sq_errs else None,
            "rel_mae_pct": round((sum(rel_errs) / len(rel_errs)) * 100.0, 3) if rel_errs else None,
            "direction_acc_pct": dir_acc,
            "balanced_acc_pct": bal_acc,
            "per_class": per_class,
            "band_coverage_pct": round(sum(in_bands) / len(in_bands) * 100.0, 2) if in_bands else None,
            "band_mean_width_pct": round(sum(widths) / len(widths), 2) if widths else None,
            "hl_high_time_mae_min": round(sum(hi_t_errs) / len(hi_t_errs), 1) if hi_t_errs else None,
            "hl_low_time_mae_min": round(sum(lo_t_errs) / len(lo_t_errs), 1) if lo_t_errs else None,
            "hl_time_hit_15m_pct": round(sum(t_hit_15) / len(t_hit_15) * 100.0, 1) if t_hit_15 else None,
            "target_hit_rate_pct": round(sum(tgt_hits) / len(tgt_hits) * 100.0, 1) if tgt_hits else None,
        })

    return {
        "ok": True, "cohort": cohort, "protocol_id": FORWARD_PROTOCOL_ID,
        "filters_applied": {
            "task_key": task_key or "all", "subject_code": subject_code or "all",
            "horizon_label": horizon_label or "all", "session_group": session_group or "all",
            "price_tier": price_tier or "all", "market_regime": market_regime or "all",
            "ab_type": ab_type or "all", "model_version": model_version or "all",
        },
        "paired_7model_events": len(paired_keys),
        "promotion_min_trading_days": PROMOTION_MIN_TRADING_DAYS,
        "formal_linkage_enabled": False,
        "total_frozen": len(all_rows),
        "models": board,
        "recent_records": all_rows[:50],
    }


def build_plain_explanation(
    ctx: dict[str, Any],
    model_rows: list[dict[str, Any]],
    timeline: dict[str, Any],
    custom_target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    subj = ctx["subject"]
    mh = ctx["charts"]["meihua"]
    qm = ctx["charts"]["qimen"]
    cal = ctx["charts"]["calendar"]
    e5 = next((r for r in model_rows if r["model_id"] == "E5_financial_quant_baseline"), None)
    e4 = next((r for r in model_rows if r["model_id"] == "E4_eastern_combined"), None)
    e6 = next((r for r in model_rows if r["model_id"] == "E6_fusion_financial_eastern"), None)
    bt = load_backtest_report()
    bt_note = str(bt["headline_conclusion"]) if (bt and bt.get("headline_conclusion")) else "尚未加载历史回测成绩。"

    agree_text = "部分模型因数据不足暂不可用，请勿凭空推断方向。"
    if e5 and e4 and e5["ok"] and e4["ok"]:
        if e5["direction"] == e4["direction"]:
            agree_text = f"纯金融基准(E5)与纯象数综合(E4)方向一致（均为 {e5['direction']}），同向不等于高胜率。"
        else:
            agree_text = f"纯金融基准(E5={e5['direction']})与纯象数综合(E4={e4['direction']})存在分歧，融合模型(E6={e6['direction'] if e6 else '-'})已严格使用训练同权重推理。"

    summary_lines = [
        f"【研究对象】{subj['name']}（{subj['code']}）｜北京时间 {ctx['bj_time']}｜数据截点 {ctx['data_cutoff_at']}｜{cal['lunar']['lunar_str']}｜节气：{cal['solar_term']['current_term']}｜四柱：{cal['pillars']['year']} {cal['pillars']['month']} {cal['pillars']['day']} {cal['pillars']['hour']}。",
        f"【梅花易数】{mh['plain_summary']}",
        f"【奇门遁甲】{qm['plain_summary']}",
        f"【模型分歧】{agree_text}",
        f"【数据质量】口径 {ctx['price_basis']}｜状态 {ctx['data_quality_status']}｜可冻结={ctx['freeze_eligible']}｜可观测日线 {ctx['observable_bar_count']} 根。",
        f"【历史回测证据】{bt_note}",
        "【风险边界】本模块为独立实验研究，严禁直接联动正式交易策略或自动下单。",
    ]
    if timeline.get("ok"):
        summary_lines.insert(4, f"【全天参考推演】参考高点 {timeline['pred_high']}（{timeline['pred_high_window']}）、参考低点 {timeline['pred_low']}（{timeline['pred_low_window']}）；此为全天推演曲线，非盘中滚动预测。")
    if custom_target and custom_target.get("ok"):
        summary_lines.insert(5, f"【多日目标价】目标 {custom_target['target_price']}（{custom_target['distance_pct']:+.2f}%），理论参考 {custom_target['theoretical_touch_ref']*100:.1f}%（未校准，触及≠成交）。")

    return {"mode": "deterministic_local", "ai_generated_numbers": False, "summary_text": "\n".join(summary_lines), "lines": summary_lines}


def lab_overview_payload() -> dict[str, Any]:
    cfg = get_lab_settings()
    bt = load_backtest_report()
    fw = get_forward_leaderboard()
    bundle = load_trained_bundle()
    try:
        from . import eastern_scheduler as _es
        sched = _es.get_scheduler_status()
    except Exception:
        sched = {"running": False}
    return {
        "ok": True,
        "lab_version": LAB_VERSION,
        "trained_bundle": {
            "loaded": bundle is not None,
            "bundle_version": (bundle or {}).get("bundle_version", ""),
            "bundle_sha256": (bundle or {}).get("bundle_sha256", ""),
            "horizons": (bundle or {}).get("horizons", []),
        },
        "settings": cfg,
        "scheduler": sched,
        "models": list(EASTERN_MODELS.values()),
        "tasks_19": TASK_CATALOG_19,
        "indices": list(KNOWN_INDICES.values()),
        "watch_pool": list_watch_pool(),
        "forward_leaderboard": fw,
        "backtest_summary": bt,
        "promotion_stages": [
            {"stage": 1, "title": "离线/在线同权重历史回测与独立留出验证", "status": "completed_for_review" if bt else "pending"},
            {"stage": 2, "title": f"至少 {PROMOTION_MIN_TRADING_DAYS} 个独立预测交易日前向积累", "status": "pending_2027_live"},
            {"stage": 3, "title": "持续显著优于随机(E0)、普通日历(E1)及金融基准(E5)", "status": "unverified"},
            {"stage": 4, "title": "证明融合模型(E6)具有稳定增量价值并经人工批准", "status": "locked"},
        ],
    }
