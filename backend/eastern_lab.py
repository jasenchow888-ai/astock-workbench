"""v1.10.6 Eastern Numerology Quant Research Lab (东方象数量化实验室) — Strictly Isolated Experimental Module.

Architectural & Scientific Guarantees:
1. Completely isolated SQLite database (`eastern_lab.db` next to main DB); NEVER modifies official ledger tables
   or `backend/storage.py::VERSION = "1.8.0"`.
2. Default `formal_linkage_enabled = False` (hard-locked off until 4-stage promotion gates pass, including
   >= 100 independent real trading days forward validation and explicit user approval).
3. Strictly lower priority than holding hard-stop patrol: yields via `db.yield_if_patrol_active()` before
   every write and runs background jobs on a bounded single-worker executor with cancel/pause/timeout support.
4. Supports 7 competing models (`E0`–`E6`), all 19 forecast research tasks, intraday 5m/15m price timelines,
   full-day high/low price & time-window forecasts, 1–10 trading-day tables, custom target price & dual-barrier
   hit studies, immutable freeze + causal auto-verification, and plain-Chinese local/optional-AI explanation.
5. Zero fake accuracy: uncalibrated probabilities & insufficient samples are explicitly marked; pure numerology
   models NEVER fabricate stock prices from ticker digits; missed targets are NEVER deleted.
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

LAB_VERSION = "1.10.6-lab-v1"
FORWARD_PROTOCOL_ID = "eastern-forward-protocol-v1"
PROMOTION_MIN_TRADING_DAYS = 100
HL_TIE_RULE = "first_occurrence_minute"

# ==========================================================================================================
# 7 Competing Research Models (E0..E6)
# ==========================================================================================================
EASTERN_MODELS: dict[str, dict[str, Any]] = {
    "E0_random_seeded": {
        "id": "E0_random_seeded",
        "short": "E0",
        "name": "E0 · 固定种子随机对照",
        "category": "control",
        "version": "e0-rand-v1",
        "uses_financial_data": False,
        "uses_eastern_features": False,
        "formula_desc": "基于 (标的, 截点, 任务, 周期) SHA-256 固定种子的均匀随机方向与历史波动尺度的零技能对照基准。",
        "input_features": ["deterministic_seed(subject, cutoff, task, horizon)", "observable_atr_scale_only"],
    },
    "E1_calendar_control": {
        "id": "E1_calendar_control",
        "short": "E1",
        "name": "E1 · 普通日历与节气对照",
        "category": "control",
        "version": "e1-cal-v1",
        "uses_financial_data": False,
        "uses_eastern_features": False,
        "formula_desc": "仅使用星期、月份、节气序数与交易时段先验（不含梅花/八卦/奇门特征），检验术数是否优于普通日历效应。",
        "input_features": ["weekday", "month", "solar_term_idx", "session_bucket"],
    },
    "E2_meihua_only": {
        "id": "E2_meihua_only",
        "short": "E2",
        "name": "E2 · 梅花易数独立模型",
        "category": "eastern_pure",
        "version": f"e2-mh-{eeng.MEIHUA_RULE_VERSION}",
        "uses_financial_data": False,
        "uses_eastern_features": True,
        "formula_desc": "仅使用邵雍时间起卦法（本/互/变卦体用五行生克、动爻、季令旺衰与阴阳变化）线性映射；价格幅度仅在存在可观测历史波动时按波动尺度映射，绝不凭股票代码数字编造股价。",
        "input_features": list(eeng.compute_meihua("2027-01-05 09:15:00")["features"].keys()),
    },
    "E3_qimen_only": {
        "id": "E3_qimen_only",
        "short": "E3",
        "name": "E3 · 奇门遁甲独立模型",
        "category": "eastern_pure",
        "version": f"e3-qm-{eeng.QIMEN_RULE_VERSION}",
        "uses_financial_data": False,
        "uses_eastern_features": True,
        "formula_desc": "仅使用时家转盘奇门（拆补法定局）九宫、八门、九星、八神、日时干落宫生克、伏吟反吟与空亡特征。",
        "input_features": list(eeng.compute_qimen("2027-01-05 09:15:00")["features"].keys()),
    },
    "E4_eastern_combined": {
        "id": "E4_eastern_combined",
        "short": "E4",
        "name": "E4 · 梅花+先天八卦+奇门综合模型",
        "category": "eastern_combined",
        "version": "e4-comb-dedup-v1",
        "uses_financial_data": False,
        "uses_eastern_features": True,
        "formula_desc": "合并梅花易数、先天八卦正交特征（剔除共享上下卦避免重复计权）与奇门遁甲特征的纯象数综合研究模型。",
        "input_features": ["meihua_12", "xiantian_bagua_orthogonal_12_dedup", "qimen_20"],
    },
    "E5_financial_quant_baseline": {
        "id": "E5_financial_quant_baseline",
        "short": "E5",
        "name": "E5 · 纯金融量化基准",
        "category": "financial_baseline",
        "version": "e5-fin-quant-v1",
        "uses_financial_data": True,
        "uses_eastern_features": False,
        "formula_desc": "严格事前可观测金融特征（5/20日动量、MA20偏离、ATR波动、量比、距L5位置与历史高低点分布），不改动正式四日线模型。",
        "input_features": ["ret_1d", "ret_5d", "ret_20d", "ma20_gap", "atr14_pct", "vol_ratio5", "pos_l5_pct"],
    },
    "E6_fusion_financial_eastern": {
        "id": "E6_fusion_financial_eastern",
        "short": "E6",
        "name": "E6 · 金融量化+东方象数融合模型",
        "category": "fusion",
        "version": "e6-fusion-v1",
        "uses_financial_data": True,
        "uses_eastern_features": True,
        "formula_desc": "在 E5 金融量化基准基础上加入去重后的 E4 东方象数特征（岭回归收缩权重），严格检验相对 E5 是否存在稳定增量价值。",
        "input_features": ["e5_financial_7", "e4_eastern_dedup_44"],
    },
}

# ==========================================================================================================
# All 19 Fine-Grained Forecast Research Tasks (Section 16)
# ==========================================================================================================
TASK_CATALOG_19: list[dict[str, Any]] = [
    {"id": 1,  "key": "index_today_dir",          "name": "1. 大盘当日方向",                 "scope": "index",  "horizon_group": "intraday_daily"},
    {"id": 2,  "key": "index_multi_dir",          "name": "2. 大盘未来1/2/3/5/10日方向",      "scope": "index",  "horizon_group": "multi_day"},
    {"id": 3,  "key": "sector_strength",          "name": "3. 行业板块强弱",                 "scope": "sector", "horizon_group": "daily"},
    {"id": 4,  "key": "stock_today_open",         "name": "4. 个股当日开盘价",               "scope": "stock",  "horizon_group": "daily"},
    {"id": 5,  "key": "stock_today_close",        "name": "5. 个股当日收盘价",               "scope": "stock",  "horizon_group": "daily"},
    {"id": 6,  "key": "stock_today_high",         "name": "6. 个股当日最高价",               "scope": "stock",  "horizon_group": "daily"},
    {"id": 7,  "key": "stock_today_low",          "name": "7. 个股当日最低价",               "scope": "stock",  "horizon_group": "daily"},
    {"id": 8,  "key": "stock_next_1_10d_prices",  "name": "8. 个股未来1～10日逐日价格",       "scope": "stock",  "horizon_group": "multi_day"},
    {"id": 9,  "key": "intraday_minute_horizon",  "name": "9. 盘中1/3/5/15/30/60分钟走势",    "scope": "stock",  "horizon_group": "minute"},
    {"id": 10, "key": "trend_reversal_window",    "name": "10. 趋势转折方向及时间窗口",       "scope": "any",    "horizon_group": "multi_day"},
    {"id": 11, "key": "sr_breakout",              "name": "11. 支撑/压力突破",               "scope": "any",    "horizon_group": "daily"},
    {"id": 12, "key": "pullback_zone",            "name": "12. 回踩特定价格区域",             "scope": "any",    "horizon_group": "daily"},
    {"id": 13, "key": "volatility_amplitude",     "name": "13. 当日振幅及未来波动程度",       "scope": "any",    "horizon_group": "daily"},
    {"id": 14, "key": "next_day_gap",             "name": "14. 次日高开/低开/平开及幅度",     "scope": "any",    "horizon_group": "daily"},
    {"id": 15, "key": "five_day_low_special",     "name": "15. 五日低点触及/跌破/企稳/反弹",  "scope": "stock",  "horizon_group": "special"},
    {"id": 16, "key": "custom_target_price_hit",  "name": "16. 任意指定目标价位触及概率",     "scope": "any",    "horizon_group": "custom_target"},
    {"id": 17, "key": "intraday_hl_time_window",  "name": "17. 当日最高/最低价出现时间窗口",  "scope": "any",    "horizon_group": "intraday_hl"},
    {"id": 18, "key": "intraday_price_timeline",  "name": "18. 全天每5/15分钟价格时间轴",     "scope": "any",    "horizon_group": "timeline"},
    {"id": 19, "key": "multi_day_stage_hl",       "name": "19. 未来阶段最高/最低价及交易日",  "scope": "any",    "horizon_group": "multi_day"},
]
TASK_BY_KEY = {t["key"]: t for t in TASK_CATALOG_19}

KNOWN_INDICES: dict[str, dict[str, str]] = {
    "sh000001": {"code": "sh000001", "name": "上证指数", "subject_type": "index"},
    "sz399001": {"code": "sz399001", "name": "深证成指", "subject_type": "index"},
    "sh000300": {"code": "sh000300", "name": "沪深300", "subject_type": "index"},
    "sh000852": {"code": "sh000852", "name": "中证1000", "subject_type": "index"},
    "sz399006": {"code": "sz399006", "name": "创业板指", "subject_type": "index"},
}
INDEX_NAME_MAP = {
    "上证指数": "sh000001", "上证": "sh000001", "大盘": "sh000001", "000001.sh": "sh000001", "sh000001": "sh000001",
    "深证成指": "sz399001", "深成指": "sz399001", "399001": "sz399001", "sz399001": "sz399001",
    "沪深300": "sh000300", "000300": "sh000300", "sh000300": "sh000300",
    "中证1000": "sh000852", "000852": "sh000852", "sh000852": "sh000852",
    "创业板指": "sz399006", "创业板": "sz399006", "399006": "sz399006", "sz399006": "sz399006",
}

INTRADAY_HL_WINDOWS = (
    ("09:30-10:00", "早盘初段(09:30-10:00)"),
    ("10:00-10:30", "十点窗口(10:00-10:30)"),
    ("10:30-11:30", "上午中后段(10:30-11:30)"),
    ("13:00-14:00", "午后初段(13:00-14:00)"),
    ("14:00-15:00", "尾盘时段(14:00-15:00)"),
)

DEFAULT_LAB_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "paused": False,
    "formal_linkage_enabled": False,  # Hard-locked False in Phase 1
    "formal_linkage_locked_reason": "需完成历史回测+独立留出+至少100个独立真实交易日前向验证+显著优于随机/日历/金融基准并经人工批准后，方可在后续版本申请联动。",
    "enabled_models": {k: True for k in EASTERN_MODELS},
    "ai_explain_enabled": False,
    "auto_scope": {"indices": True, "holdings": True, "focus_stars": True, "lab_pool": True},
    "schedule": {
        "pre_market_hhmm": "09:15",
        "intraday_interval_min": 15,
        "lunch_hhmm": "12:05",
        "post_close_hhmm": "15:25",
    },
    "max_batch_subjects": 20,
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
_LAB_ACTIVE_JOBS: dict[str, dict[str, Any]] = {}


def lab_db_path() -> Path:
    """Resolve isolated eastern_lab.db strictly beside db.DB_PATH (inherits test temp dirs automatically)."""
    main_p = Path(str(db.DB_PATH))
    return main_p.parent / "eastern_lab.db"


@contextmanager
def get_lab_conn():
    """Open isolated eastern_lab.db connection with patrol yield and WAL mode."""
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
            generated_at TEXT NOT NULL,
            data_cutoff_at TEXT NOT NULL,
            target_date TEXT NOT NULL,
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
            payload_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending',
            verified_at TEXT NOT NULL DEFAULT '',
            actual_json TEXT NOT NULL DEFAULT '{}',
            metrics_json TEXT NOT NULL DEFAULT '{}'
        )""",
        "CREATE INDEX IF NOT EXISTS idx_elab_pred_lookup ON eastern_lab_predictions(subject_code, target_date, task_key, model_id)",
        "CREATE INDEX IF NOT EXISTS idx_elab_pred_status ON eastern_lab_predictions(status, target_date, cohort)",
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
        try:
            st = os.stat(p)
            _LAB_SCHEMA_READY.add((str(p), int(st.st_ino), int(st.st_ctime_ns)))
        except OSError:
            pass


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
                            continue  # Hard-locked False in Phase 1
                        if k == "enabled_models" and isinstance(v, dict):
                            for mk in EASTERN_MODELS:
                                if mk in v:
                                    out["enabled_models"][mk] = bool(v[mk])
                        elif k in out:
                            out[k] = v
            except Exception:
                pass
    out["formal_linkage_enabled"] = False
    out["lab_version"] = LAB_VERSION
    out["forward_protocol_id"] = FORWARD_PROTOCOL_ID
    out["promotion_min_trading_days"] = PROMOTION_MIN_TRADING_DAYS
    return out


def save_lab_settings(payload: dict[str, Any]) -> dict[str, Any]:
    ensure_lab_schema()
    if payload.get("formal_linkage_enabled"):
        raise ValueError("首期实验室禁止直接联动正式交易决策（须完成100+独立交易日前向验证并经人工批准）。")
    cur = get_lab_settings()
    if "enabled" in payload:
        cur["enabled"] = bool(payload["enabled"])
        if not cur["enabled"]:
            shutdown_lab_executor()
    if "paused" in payload:
        cur["paused"] = bool(payload["paused"])
    if "ai_explain_enabled" in payload:
        cur["ai_explain_enabled"] = bool(payload["ai_explain_enabled"])
    if isinstance(payload.get("enabled_models"), dict):
        for mk, mv in payload["enabled_models"].items():
            if mk in EASTERN_MODELS:
                cur["enabled_models"][mk] = bool(mv)
    if isinstance(payload.get("auto_scope"), dict):
        for sk in ("indices", "holdings", "focus_stars", "lab_pool"):
            if sk in payload["auto_scope"]:
                cur["auto_scope"][sk] = bool(payload["auto_scope"][sk])
    if isinstance(payload.get("schedule"), dict):
        for sk in ("pre_market_hhmm", "lunch_hhmm", "post_close_hhmm"):
            if sk in payload["schedule"]:
                cur["schedule"][sk] = str(payload["schedule"][sk])[:5]
        if "intraday_interval_min" in payload["schedule"]:
            iv = int(payload["schedule"]["intraday_interval_min"])
            cur["schedule"]["intraday_interval_min"] = max(5, min(60, iv))
    if "max_batch_subjects" in payload:
        cur["max_batch_subjects"] = max(1, min(50, int(payload["max_batch_subjects"])))
    cur["formal_linkage_enabled"] = False
    now_s = ecal.to_bj().strftime("%Y-%m-%d %H:%M:%S")
    with get_lab_conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO eastern_lab_settings (k, v_json, updated_at) VALUES ('config', ?, ?)",
            (json.dumps(cur, ensure_ascii=False), now_s),
        )
    return get_lab_settings()


def shutdown_lab_executor() -> None:
    """Release background worker resources cleanly when lab is disabled or paused."""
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
# Smart Subject Resolution & Auto-Fetch (Zero Fabrication!)
# ==========================================================================================================
def resolve_subject(query: str) -> dict[str, Any]:
    """Resolve user input (code, stock name, or index name) to canonical subject metadata."""
    q = str(query or "").strip()
    if not q:
        return dict(KNOWN_INDICES["sh000001"])
    ql = q.lower()
    if ql in INDEX_NAME_MAP:
        return dict(KNOWN_INDICES[INDEX_NAME_MAP[ql]])
    if q in INDEX_NAME_MAP:
        return dict(KNOWN_INDICES[INDEX_NAME_MAP[q]])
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
    # Name lookup in universe map
    umap = md.load_universe_map() or {}
    fmap = md.load_fundamentals_map() or {}
    for code, meta in umap.items():
        nm = str((meta or {}).get("name") or "")
        if nm and (nm == q or q in nm):
            sector = str((fmap.get(code) or {}).get("sector") or (meta or {}).get("sector") or "")
            return {"code": str(code).zfill(6), "name": nm, "subject_type": "stock", "sector": sector}
    # Sector fallback if user typed an industry name
    sectors = {str((v or {}).get("sector") or "") for v in fmap.values() if (v or {}).get("sector")}
    for sec in sectors:
        if q == sec or q in sec:
            return {"code": f"sector:{sec}", "name": f"{sec}板块", "subject_type": "sector", "sector": sec}
    raise ValueError(f"未能识别标的「{q}」，请输入6位股票代码、股票简称或指数名称（如 上证指数 / 沪深300 / 600519）")


def _next_trading_days(start_date: dt.date, count: int, *, include_start: bool = False) -> list[str]:
    """Compute exact future A-share trading days strictly using backend.ledger.trading."""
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


def fetch_subject_context(
    query: str,
    *,
    now_bj: dt.datetime | str | None = None,
    allow_remote: bool = False,
    bars_override: list[dict] | None = None,
    m1_override: list[dict] | None = None,
    quote_override: dict | None = None,
) -> dict[str, Any]:
    """Auto-gather lawful, observable market context + calendar + Eastern charts for any index/sector/stock."""
    t = ecal.to_bj(now_bj)
    subj = resolve_subject(query)
    code = subj["code"]
    stype = subj["subject_type"]
    today_s = t.date().isoformat()
    is_trading_today = bool(ledger.trading(today_s))

    bars: list[dict] = []
    price_basis = "unknown"
    bar_source = "none"
    is_demo = False

    if bars_override is not None:
        bars = [b for b in bars_override if str(b.get("date") or "")[:10] <= today_s]
        price_basis = str(bars[-1].get("price_basis") or "raw_unadjusted") if bars else "unknown"
        bar_source = str(bars[-1].get("source") or "test_fixture") if bars else "none"
    elif stype == "index":
        try:
            ib, idemo = md.load_index_bars()
            if ib and not idemo:
                bars = list(ib)
                price_basis = "index_raw"
                bar_source = "index_local_verified"
            else:
                is_demo = bool(idemo)
        except Exception:
            bars = []
    elif stype == "stock":
        ab_raw = md.load_stock_bars_for_ab_research(
            code, limit=160, now_bj=t, allow_remote_refresh=allow_remote, enqueue_async_backfill=False
        )
        if ab_raw.get("basis_provenance_verified") and ab_raw.get("bars"):
            bars = list(ab_raw["bars"])
            price_basis = "raw_unadjusted"
            bar_source = str(ab_raw.get("price_basis_source") or "raw_daily_cache")
        elif ab_raw.get("trend_bars") and not ab_raw.get("is_demo"):
            bars = list(ab_raw["trend_bars"])
            price_basis = str(ab_raw.get("trend_price_basis") or "unknown")
            bar_source = "local_trend_bars_unverified_raw"
        else:
            is_demo = bool(ab_raw.get("is_demo"))

    # Filter strictly causal completed bars (< today if before 15:05, <= today if >= 15:05)
    post_close = (t.hour, t.minute) >= (15, 5)
    obs_bars = [
        b for b in bars
        if str(b.get("date") or "")[:10] < today_s or (post_close and str(b.get("date") or "")[:10] == today_s)
    ]

    # Live quote (never fabricated!)
    quote: dict[str, Any] = {}
    if quote_override is not None:
        quote = dict(quote_override)
    elif allow_remote and stype == "stock":
        try:
            qm = md.fetch_realtime_quotes([code]) or {}
            cand = qm.get(code) or {}
            if cand and not cand.get("is_demo") and float(cand.get("price") or 0) > 0:
                quote = cand
        except Exception:
            quote = {}

    # Completed 1m bars
    m1_bars: list[dict] = []
    if m1_override is not None:
        m1_bars = list(m1_override)
    elif stype == "stock":
        try:
            m1_bars = ma.get_bars(code, today_s) or []
        except Exception:
            m1_bars = []

    # Compute observable financial indicators strictly from obs_bars (NEVER future bars!)
    fin = _compute_causal_financial_features(obs_bars, quote=quote)
    fmap = md.load_fundamentals_map() or {}
    fund_row = fmap.get(code) if stype == "stock" else None

    if obs_bars and len(obs_bars) >= 20 and not is_demo:
        dq = "verified_live" if quote.get("price") else ("verified_raw_cache" if price_basis in ("raw_unadjusted", "index_raw") else "degraded_unverified_raw_basis")
    elif obs_bars and len(obs_bars) >= 5 and not is_demo:
        dq = "degraded_short_history"
    else:
        dq = "insufficient_data"

    charts = eeng.compute_all_eastern_charts(t)
    return {
        "subject": subj,
        "bj_time": t.strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": today_s,
        "is_trading_day": is_trading_today,
        "data_quality_status": dq,
        "price_basis": price_basis,
        "bar_source": bar_source,
        "is_demo": is_demo,
        "observable_bar_count": len(obs_bars),
        "last_bar_date": str(obs_bars[-1]["date"])[:10] if obs_bars else "",
        "quote": quote,
        "m1_bar_count": len(m1_bars),
        "m1_bars": m1_bars,
        "financial": fin,
        "fundamentals_available": bool(fund_row),
        "fundamentals_as_of": str((fund_row or {}).get("report_date") or (fund_row or {}).get("updated_at") or ""),
        "charts": charts,
    }


def _compute_causal_financial_features(obs_bars: list[dict], *, quote: dict | None = None) -> dict[str, Any]:
    if not obs_bars:
        return {
            "ok": False, "ref_price": None, "prev_close": None, "atr14": None, "atr14_pct": None,
            "sigma_daily": None, "ret_1d": 0.0, "ret_5d": 0.0, "ret_20d": 0.0, "ma5": None, "ma20": None,
            "ma20_gap": 0.0, "vol_ratio5": 1.0, "l5": None, "pos_l5_pct": None,
            "support": None, "resistance": None,
        }
    closes = [float(b["close"]) for b in obs_bars if float(b.get("close") or 0) > 0]
    highs = [float(b.get("high") or b["close"]) for b in obs_bars]
    lows = [float(b.get("low") or b["close"]) for b in obs_bars]
    vols = [float(b.get("volume") or 0.0) for b in obs_bars]
    prev_close = closes[-1]
    live_px = float((quote or {}).get("price") or 0.0)
    ref_price = live_px if live_px > 0 else prev_close

    # Log-return volatility & ATR14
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
    avg_v5 = (sum(vols[-6:-1]) / 5.0) if len(vols) >= 6 else (sum(vols[-5:]) / max(1, len(vols[-5:])))
    vol_ratio5 = (vols[-1] / avg_v5) if avg_v5 > 0 else 1.0
    l5 = min(lows[-5:]) if len(lows) >= 5 else min(lows)
    pos_l5_pct = (ref_price / max(l5, 0.01) - 1.0) * 100.0
    support = round(min(lows[-10:]) if len(lows) >= 10 else l5, 2)
    resistance = round(max(highs[-20:]) if len(highs) >= 20 else max(highs), 2)

    return {
        "ok": True,
        "ref_price": round(ref_price, 3),
        "prev_close": round(prev_close, 3),
        "price_basis_ref": "live_price" if live_px > 0 else "prev_close",
        "atr14": round(atr14, 4),
        "atr14_pct": round(atr14_pct, 4),
        "sigma_daily": round(sigma_d, 4),
        "ret_1d": round(ret_1d, 5),
        "ret_5d": round(ret_5d, 5),
        "ret_20d": round(ret_20d, 5),
        "ma5": round(ma5, 3),
        "ma20": round(ma20, 3),
        "ma20_gap": round(ma20_gap, 5),
        "vol_ratio5": round(vol_ratio5, 3),
        "l5": round(l5, 3),
        "pos_l5_pct": round(pos_l5_pct, 3),
        "support": support,
        "resistance": resistance,
    }


# ==========================================================================================================
# Loaded Historical Backtest Priors (Read-Only from docs/reports/v1106/v1106_eastern_backtest_report.json)
# ==========================================================================================================
_BACKTEST_CACHE: dict[str, Any] | None = None


def load_backtest_report() -> dict[str, Any] | None:
    global _BACKTEST_CACHE
    p = Path(__file__).resolve().parent.parent / "docs" / "reports" / "v1106" / "v1106_eastern_backtest_report.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        _BACKTEST_CACHE = data
        return data
    except Exception:
        return None


# ==========================================================================================================
# Deterministic Model Scoring (E0..E6) — Strictly Transparent, Zero Ticker-Digit Fabrication!
# ==========================================================================================================
def _score_model_signal(
    model_id: str,
    ctx: dict[str, Any],
    *,
    task_key: str,
    horizon_days: int = 1,
) -> dict[str, Any]:
    """Produce a transparent, reproducible signal & scaled return estimate for one model (E0..E6).

    - Pure numerology models (E2/E3/E4) compute ONLY deterministic symbolic balance from the chart;
      they NEVER use stock code digits to generate stock prices!
    - Price conversion scales strictly by observable historical volatility (`sigma_daily`) when `financial.ok`
      is True; when observable bars are missing, price predictions return None with `status='insufficient_data'`.
    """
    fin = ctx["financial"]
    charts = ctx["charts"]
    cal = charts["calendar"]
    mh = charts["meihua"]
    bg = charts["bagua"]
    qm = charts["qimen"]
    code = ctx["subject"]["code"]
    cutoff = ctx["bj_time"]
    sigma = float(fin["sigma_daily"]) if fin.get("ok") and fin.get("sigma_daily") else None
    scale_h = math.sqrt(max(1.0, float(horizon_days)))

    # Small conservative drift magnitude (bounded <= 0.6 * sigma) so we never fabricate extreme returns
    raw_score = 0.0
    note = ""
    if model_id == "E0_random_seeded":
        seed_hex = hashlib.sha256(f"{code}|{cutoff}|{task_key}|{horizon_days}".encode("utf-8")).hexdigest()[:16]
        rng = random.Random(int(seed_hex, 16))
        raw_score = rng.uniform(-1.0, 1.0)
        note = f"固定随机种子对照 (seed={seed_hex[:8]})"
    elif model_id == "E1_calendar_control":
        wd = int(cal["weekday"])
        # Simple cyclic calendar encoding (weekday + solar-term phase), zero numerology
        phase = float(bg["orthogonal_features"]["bg_term_phase"])
        raw_score = max(-1.0, min(1.0, 0.25 * math.sin(2 * math.pi * wd / 5.0) + 0.25 * math.cos(2 * math.pi * phase)))
        note = f"普通日历特征对照（星期{wd + 1}，节气相位{phase:.2f}）"
    elif model_id == "E2_meihua_only":
        mf = mh["features"]
        raw_score = max(-1.0, min(1.0, (0.35 * mf["mh_rel_ben_score"] + 0.25 * mf["mh_rel_hu_score"] + 0.40 * mf["mh_rel_bian_score"] + 0.15 * mf["mh_ti_season_score"]) / 2.5))
        note = f"梅花易数({mh['ben_gua']['name']}→{mh['bian_gua']['name']}，{mh['relations']['bian']['label']})"
    elif model_id == "E3_qimen_only":
        qf = qm["features"]
        pen = -0.3 if (qf["qm_hour_palace_void"] or qf["qm_star_fanyin"]) else 0.0
        raw_score = max(-1.0, min(1.0, (0.35 * qf["qm_dh_rel_score"] + 0.30 * qf["qm_hour_door_score"] + 0.20 * qf["qm_hour_star_score"] + 0.15 * qf["qm_hour_deity_score"] + pen) / 2.5))
        note = f"奇门遁甲({qm['ju_label']}，日时{qm['day_hour_relation']['label']})"
    elif model_id == "E4_eastern_combined":
        s2 = _score_model_signal("E2_meihua_only", ctx, task_key=task_key, horizon_days=horizon_days)["raw_score"]
        s3 = _score_model_signal("E3_qimen_only", ctx, task_key=task_key, horizon_days=horizon_days)["raw_score"]
        # Orthogonal Bagua term ONLY (never double-counting Meihua base trigrams!)
        bf = bg["orthogonal_features"]
        s_bg = max(-1.0, min(1.0, 0.5 * bf["bg_yang_cycle_half"] * (bf["bg_day_trig_season"] / 2.0)))
        raw_score = max(-1.0, min(1.0, 0.42 * s2 + 0.43 * s3 + 0.15 * s_bg))
        note = "梅花+先天八卦(去重正交)+奇门综合特征"
    elif model_id == "E5_financial_quant_baseline":
        if not fin.get("ok"):
            return {"ok": False, "model_id": model_id, "raw_score": 0.0, "pred_ret": None, "direction": "unavailable", "note": "缺少可观测历史行情，金融基准不可用"}
        # Pure causal mean-reversion + trend balance (conservative shrinkage)
        mom_short = -0.35 * (fin["ret_1d"] / max(sigma or 0.02, 0.01))
        trend_med = 0.20 * (fin["ret_20d"] / max((sigma or 0.02) * 4.5, 0.03))
        ma_dev = -0.25 * (fin["ma20_gap"] / max((sigma or 0.02) * 3.0, 0.02))
        raw_score = max(-1.0, min(1.0, 0.5 * (mom_short + trend_med + ma_dev)))
        note = f"纯金融量化基准（MA20偏离{fin['ma20_gap']*100:+.2f}%，5日动量{fin['ret_5d']*100:+.2f}%）"
    elif model_id == "E6_fusion_financial_eastern":
        e5 = _score_model_signal("E5_financial_quant_baseline", ctx, task_key=task_key, horizon_days=horizon_days)
        if not e5["ok"]:
            return {"ok": False, "model_id": model_id, "raw_score": 0.0, "pred_ret": None, "direction": "unavailable", "note": "缺少可观测金融数据，融合模型不可用"}
        e4 = _score_model_signal("E4_eastern_combined", ctx, task_key=task_key, horizon_days=horizon_days)
        # Shrinkage fusion: 80% financial baseline + 20% deduplicated Eastern features
        raw_score = max(-1.0, min(1.0, 0.80 * e5["raw_score"] + 0.20 * e4["raw_score"]))
        note = "金融量化(80%)+去重东方象数(20%)研究融合"
    else:
        raise ValueError(f"未知实验模型: {model_id}")

    # Direction threshold: symmetric ±0.12 -> flat band so 3-class (up/flat/down) is well-defined
    if raw_score > 0.12:
        direction = "up"
    elif raw_score < -0.12:
        direction = "down"
    else:
        direction = "flat"

    pred_ret = round(raw_score * 0.35 * sigma * scale_h, 5) if sigma is not None else None
    return {
        "ok": True,
        "model_id": model_id,
        "raw_score": round(raw_score, 4),
        "pred_ret": pred_ret,
        "direction": direction,
        "note": note,
    }


def _session_group_for_time(t: dt.datetime) -> str:
    hm = (t.hour, t.minute)
    if hm < (9, 30):
        return "pre_market"
    if (11, 30) < hm < (13, 0):
        return "lunch"
    if hm >= (15, 0):
        return "post_close"
    return "intraday"


def _make_event_id(parts: list[Any]) -> str:
    raw = "|".join(str(x) for x in parts)
    return "elab_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


# ==========================================================================================================
# Intraday 5m/15m Timeline, Full-Day High/Low Time-Window, 1..10d Daily Table & Custom Target Price
# ==========================================================================================================
def build_intraday_timeline_and_hl(
    ctx: dict[str, Any],
    model_id: str,
    *,
    step_min: int = 15,
) -> dict[str, Any]:
    """Generate intraday 5m or 15m price timeline + full-day high/low price & time-window prediction."""
    step = 5 if int(step_min) == 5 else 15
    fin = ctx["financial"]
    if not fin.get("ok") or not fin.get("ref_price"):
        return {
            "ok": False,
            "status": "insufficient_data",
            "reason": "缺少可观测历史行情，拒绝凭空生成全天时间轴与高低点。",
            "nodes": [],
        }
    ref_p = float(fin["ref_price"])
    sigma = float(fin["sigma_daily"])
    sig = _score_model_signal(model_id, ctx, task_key="intraday_price_timeline", horizon_days=1)
    if not sig["ok"]:
        return {"ok": False, "status": "unavailable", "reason": sig["note"], "nodes": []}

    pred_close_ret = float(sig["pred_ret"] or 0.0)
    pred_close = round(ref_p * (1.0 + pred_close_ret), 2)
    # Typical intraday half-range from observable ATR14
    amp_half = max(0.005, float(fin["atr14_pct"]) * 0.55)
    pred_high = round(max(ref_p, pred_close) * (1.0 + amp_half * 0.7), 2)
    pred_low = round(min(ref_p, pred_close) * (1.0 - amp_half * 0.7), 2)

    # Deterministic expected high/low time windows driven by model score & Qimen/Bagua phase
    sc = float(sig["raw_score"])
    if sc > 0.25:
        low_win, high_win, high_first = "09:30-10:00", "14:00-15:00", False
    elif sc < -0.25:
        low_win, high_win, high_first = "14:00-15:00", "09:30-10:00", True
    elif sc >= 0:
        low_win, high_win, high_first = "10:00-10:30", "13:00-14:00", False
    else:
        low_win, high_win, high_first = "13:00-14:00", "10:00-10:30", True

    # Build 5m or 15m nodes across 09:30..11:30 & 13:00..15:00
    times: list[str] = []
    for h_start, m_start, h_end, m_end in ((9, 30, 11, 30), (13, 0, 15, 0)):
        cur = dt.datetime(2027, 1, 5, h_start, m_start) + dt.timedelta(minutes=step)
        end = dt.datetime(2027, 1, 5, h_end, m_end)
        while cur <= end:
            times.append(cur.strftime("%H:%M"))
            cur += dt.timedelta(minutes=step)

    # Map actual completed 1m bars if present for live overlay
    m1_map = {str(b.get("time") or "")[:5]: float(b["close"]) for b in (ctx.get("m1_bars") or []) if b.get("close")}
    nodes: list[dict[str, Any]] = []
    n = len(times)
    for idx, hhmm in enumerate(times):
        frac = (idx + 1) / float(max(1, n))
        # Smooth intraday path shape consistent with expected high/low order
        wave = math.sin(math.pi * frac) * (0.45 * amp_half * (1.0 if high_first else -1.0))
        node_ret = pred_close_ret * frac + wave * (1.0 - 0.5 * frac)
        p_mid = round(ref_p * (1.0 + node_ret), 2)
        band = round(ref_p * sigma * math.sqrt(frac) * 0.9, 2)
        act_p = m1_map.get(hhmm)
        err_yuan = round(act_p - p_mid, 3) if act_p is not None else None
        dir_ok = None
        if act_p is not None:
            dir_ok = ((act_p - ref_p) * (p_mid - ref_p) >= 0)
        nodes.append({
            "time": hhmm,
            "pred_price": p_mid,
            "band_low": round(max(0.01, p_mid - band), 2),
            "band_high": round(p_mid + band, 2),
            "pred_pct_vs_ref": round((p_mid / ref_p - 1.0) * 100.0, 2),
            "actual_price": round(act_p, 2) if act_p is not None else None,
            "error_yuan": err_yuan,
            "direction_hit": dir_ok,
        })

    return {
        "ok": True,
        "model_id": model_id,
        "step_min": step,
        "ref_price": ref_p,
        "price_basis_ref": fin["price_basis_ref"],
        "pred_open": round(ref_p * (1.0 + pred_close_ret * 0.25), 2),
        "pred_close": pred_close,
        "pred_high": pred_high,
        "pred_low": pred_low,
        "pred_amplitude_pct": round((pred_high - pred_low) / max(ref_p, 0.01) * 100.0, 2),
        "pred_high_window": high_win,
        "pred_low_window": low_win,
        "high_before_low": high_first,
        "hl_tie_rule": HL_TIE_RULE,
        "calibration_status": "uncalibrated_insufficient_sample",
        "band_note": "参考波幅带基于历史可观测波动估计，未经样本外共形校准前不得称为 80% 置信区间。",
        "nodes": nodes,
    }


def build_multi_day_1_10d_table(ctx: dict[str, Any], model_id: str) -> dict[str, Any]:
    """Generate strict trading-calendar 1..10 trading-day daily forecast table + stage high/low day."""
    fin = ctx["financial"]
    if not fin.get("ok") or not fin.get("ref_price"):
        return {"ok": False, "status": "insufficient_data", "rows": []}
    ref_p = float(fin["ref_price"])
    sigma = float(fin["sigma_daily"])
    t = ecal.to_bj(ctx["bj_time"])
    future_days = _next_trading_days(t.date(), 10, include_start=False)
    rows: list[dict[str, Any]] = []
    stage_high_p, stage_high_d = -1.0, ""
    stage_low_p, stage_low_d = 1e9, ""
    for h_idx, td in enumerate(future_days, start=1):
        sig = _score_model_signal(model_id, ctx, task_key="stock_next_1_10d_prices", horizon_days=h_idx)
        if not sig["ok"]:
            return {"ok": False, "status": "unavailable", "rows": []}
        ret = float(sig["pred_ret"] or 0.0)
        p_close = round(ref_p * (1.0 + ret), 2)
        half = round(ref_p * sigma * math.sqrt(h_idx) * 0.9, 2)
        p_lo = round(max(0.01, p_close - half), 2)
        p_hi = round(p_close + half, 2)
        if p_hi > stage_high_p:
            stage_high_p, stage_high_d = p_hi, td
        if p_lo < stage_low_p:
            stage_low_p, stage_low_d = p_lo, td
        rows.append({
            "horizon_day": h_idx,
            "target_date": td,
            "pred_direction": sig["direction"],
            "pred_close": p_close,
            "pred_low": p_lo,
            "pred_high": p_hi,
            "pred_pct_vs_ref": round((p_close / ref_p - 1.0) * 100.0, 2),
            "price_basis_ref": fin["price_basis_ref"],
            "time_granularity_note": "日级范围与阶段交易日窗口（远期不做无依据的分钟级精确时刻预测）" if h_idx >= 4 else "支持日级价格范围与重点时段观察",
        })
    return {
        "ok": True,
        "model_id": model_id,
        "ref_price": ref_p,
        "price_basis_ref": fin["price_basis_ref"],
        "stage_high_price": stage_high_p,
        "stage_high_likely_date": stage_high_d,
        "stage_low_price": stage_low_p,
        "stage_low_likely_date": stage_low_d,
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
    """Study custom target price touch & optional dual-barrier (take-profit vs stop-loss) order.

    STRICT SCIENTIFIC DISCIPLINE:
    - Touch != executable fill (limit-up/down & liquidity slippage apply).
    - Probabilities are explicitly marked `uncalibrated_insufficient_sample` unless verified forward samples >= 30.
    - When 1m bars cannot separate simultaneous stop/target hits, verification MUST mark `same_bar_unknown`.
    - Missed targets are permanently logged as `not_hit` (NEVER deleted).
    """
    fin = ctx["financial"]
    if not fin.get("ok") or not fin.get("ref_price"):
        return {"ok": False, "status": "insufficient_data", "reason": "缺少可观测历史行情与波动参数，无法进行目标价研究。"}
    tp = float(target_price)
    if tp <= 0:
        raise ValueError("目标价格必须大于 0")
    ref_p = float(fin["ref_price"])
    sigma = float(fin["sigma_daily"])
    h = max(1, min(10, int(horizon_days)))
    dist_pct = (tp / ref_p - 1.0) * 100.0
    z = abs(math.log(tp / ref_p)) / max(sigma * math.sqrt(h), 1e-4)
    # Reflection-principle Brownian first-passage reference (explicitly labeled theoretical/uncalibrated!)
    raw_ref_prob = max(0.01, min(0.99, math.erfc(z / math.sqrt(2.0))))
    sig = _score_model_signal(model_id, ctx, task_key="custom_target_price_hit", horizon_days=h)
    expected_window = "09:30-10:30" if abs(dist_pct) <= 1.5 else ("13:00-15:00" if h == 1 else f"未来第1~{min(h, 3)}交易日")

    dual_barrier = None
    if stop_price is not None and float(stop_price) > 0:
        sp = float(stop_price)
        d_up = abs(tp - ref_p)
        d_dn = abs(ref_p - sp)
        if d_up + d_dn > 0:
            # Classical symmetric random-walk Gambler's Ruin reference (clearly labeled uncalibrated!)
            tp_first_ref = round(d_dn / (d_up + d_dn), 4)
        else:
            tp_first_ref = 0.5
        dual_barrier = {
            "take_profit_price": round(tp, 2),
            "stop_loss_price": round(sp, 2),
            "tp_first_theoretical_ref": tp_first_ref,
            "sl_first_theoretical_ref": round(1.0 - tp_first_ref, 4),
            "calibration_status": "uncalibrated_theoretical_reference",
            "note": "理论随机游走触及先后参考，非实证胜率；若同一根分钟K线同时触及止盈与止损，核验必须标为 same_bar_unknown。",
        }

    return {
        "ok": True,
        "subject_code": ctx["subject"]["code"],
        "model_id": model_id,
        "ref_price": ref_p,
        "price_basis_ref": fin["price_basis_ref"],
        "target_price": round(tp, 2),
        "distance_pct": round(dist_pct, 2),
        "horizon_days": h,
        "target_dates": _next_trading_days(ecal.to_bj(ctx["bj_time"]).date(), h, include_start=False),
        "theoretical_touch_ref": round(raw_ref_prob, 4),
        "calibrated_hit_probability": None,  # NEVER claim calibrated probability without >=30 forward samples!
        "prob_calibrated": False,
        "calibration_status": "uncalibrated_insufficient_sample",
        "expected_first_touch_window": expected_window,
        "model_direction_bias": sig.get("direction", "flat"),
        "dual_barrier": dual_barrier,
        "warnings": [
            "价格触及不等于可成交（需考虑涨跌停封板、流动性、滑点及T+1约束）。",
            "当前缺乏足够样本外前向核验，仅展示理论波动参考，不提供所谓80%成功率保证。",
            "到期未触及将永久记为 not_hit，严禁删除失败记录。",
        ],
    }


# ==========================================================================================================
# Unified Prediction Generation, Immutable Freeze & Causal Auto-Verification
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
    allow_remote: bool = False,
    bars_override: list[dict] | None = None,
    m1_override: list[dict] | None = None,
    quote_override: dict | None = None,
    cohort: str = "forward_2027",
) -> dict[str, Any]:
    """Run all enabled models (E0..E6) for a subject, compute charts, 19-task summaries, timeline, 1-10d table,
    optional custom target study, optional immutable freeze, and plain-Chinese explanation.
    """
    cfg = get_lab_settings()
    if not cfg.get("enabled"):
        return {
            "ok": False,
            "status": "lab_disabled",
            "message": "东方象数量化实验室当前已关闭（关闭后不占用资源，不影响正式软件）。",
        }

    t = ecal.to_bj(now_bj)
    ctx = fetch_subject_context(
        query, now_bj=t, allow_remote=allow_remote,
        bars_override=bars_override, m1_override=m1_override, quote_override=quote_override,
    )
    h = max(1, min(10, int(horizon_days)))
    fin = ctx["financial"]
    enabled_models = [m for m in EASTERN_MODELS if cfg["enabled_models"].get(m, True)]
    target_dates = _next_trading_days(t.date(), h, include_start=(t.hour < 15 and ctx["is_trading_day"]))
    primary_target_date = target_dates[-1] if target_dates else t.date().isoformat()
    sess_group = _session_group_for_time(t)
    run_id = f"run_{t.strftime('%Y%m%d%H%M%S')}_{hashlib.sha256((ctx['subject']['code'] + str(time.time_ns())).encode()).hexdigest()[:8]}"

    model_rows: list[dict[str, Any]] = []
    frozen_ids: list[str] = []
    for mid in enabled_models:
        mmeta = EASTERN_MODELS[mid]
        sig = _score_model_signal(mid, ctx, task_key="stock_next_1_10d_prices" if h > 1 else "stock_today_close", horizon_days=h)
        ref_p = fin.get("ref_price")
        pred_p = round(ref_p * (1.0 + sig["pred_ret"]), 2) if (sig["ok"] and ref_p and sig["pred_ret"] is not None) else None
        sigma = float(fin["sigma_daily"]) if fin.get("sigma_daily") else 0.02
        half_band = round(ref_p * sigma * math.sqrt(h) * 0.9, 2) if ref_p else None
        p_lo = round(max(0.01, pred_p - half_band), 2) if (pred_p and half_band) else None
        p_hi = round(pred_p + half_band, 2) if (pred_p and half_band) else None
        pred_pct = round((pred_p / ref_p - 1.0) * 100.0, 2) if (pred_p and ref_p) else None

        row = {
            "model_id": mid,
            "short": mmeta["short"],
            "name": mmeta["name"],
            "category": mmeta["category"],
            "model_version": mmeta["version"],
            "ok": sig["ok"],
            "direction": sig["direction"],
            "raw_score": sig["raw_score"],
            "ref_price": ref_p,
            "price_basis_ref": fin.get("price_basis_ref", "prev_close"),
            "pred_price": pred_p,
            "pred_pct": pred_pct,
            "pred_low": p_lo,
            "pred_high": p_hi,
            "target_date": primary_target_date,
            "calibration_status": "uncalibrated_insufficient_sample",
            "evidence_status": "experimental_unverified",
            "note": sig["note"],
        }
        model_rows.append(row)

        if freeze and sig["ok"] and ctx["data_quality_status"] != "insufficient_data":
            task_key = "index_today_dir" if ctx["subject"]["subject_type"] == "index" else (
                "stock_today_close" if h == 1 else "stock_next_1_10d_prices"
            )
            ev_id = _make_event_id([
                FORWARD_PROTOCOL_ID, cohort, ctx["subject"]["code"], task_key,
                mid, mmeta["version"], sess_group, ctx["bj_time"][:16], primary_target_date, h,
            ])
            _insert_frozen_prediction({
                "event_id": ev_id,
                "run_id": run_id,
                "protocol_id": FORWARD_PROTOCOL_ID,
                "cohort": cohort,
                "subject_code": ctx["subject"]["code"],
                "subject_name": ctx["subject"]["name"],
                "subject_type": ctx["subject"]["subject_type"],
                "task_key": task_key,
                "model_id": mid,
                "model_version": mmeta["version"],
                "session_group": sess_group,
                "generated_at": ctx["bj_time"],
                "data_cutoff_at": ctx["bj_time"],
                "target_date": primary_target_date,
                "target_window": f"T+{h}",
                "horizon_label": f"T+{h}日",
                "price_basis_ref": fin.get("price_basis_ref", "prev_close"),
                "ref_price": ref_p,
                "pred_direction": sig["direction"],
                "pred_price": pred_p,
                "pred_pct": pred_pct,
                "pred_low": p_lo,
                "pred_high": p_hi,
                "pred_high_window": "",
                "pred_low_window": "",
                "target_hit_price": float(target_price) if target_price else None,
                "target_hit_prob": None,
                "prob_calibrated": 0,
                "calibration_status": "uncalibrated_insufficient_sample",
                "data_quality_status": ctx["data_quality_status"],
                "payload_json": json.dumps({"raw_score": sig["raw_score"], "note": sig["note"]}, ensure_ascii=False),
            })
            frozen_ids.append(ev_id)

    # Primary fusion or available model for timeline & 1..10d table
    primary_mid = "E6_fusion_financial_eastern" if "E6_fusion_financial_eastern" in enabled_models else (enabled_models[0] if enabled_models else "E5_financial_quant_baseline")
    timeline = build_intraday_timeline_and_hl(ctx, primary_mid, step_min=timeline_step_min)
    table_10d = build_multi_day_1_10d_table(ctx, primary_mid)
    custom_target = (
        evaluate_custom_target_price(ctx, target_price=target_price, horizon_days=h, stop_price=stop_price, model_id=primary_mid)
        if target_price and float(target_price) > 0 else None
    )

    # Freeze custom target task #16 if requested
    if freeze and custom_target and custom_target.get("ok"):
        ev_tp = _make_event_id([
            FORWARD_PROTOCOL_ID, cohort, ctx["subject"]["code"], "custom_target_price_hit",
            primary_mid, EASTERN_MODELS[primary_mid]["version"], sess_group, ctx["bj_time"][:16],
            primary_target_date, round(float(target_price), 2),
        ])
        _insert_frozen_prediction({
            "event_id": ev_tp,
            "run_id": run_id,
            "protocol_id": FORWARD_PROTOCOL_ID,
            "cohort": cohort,
            "subject_code": ctx["subject"]["code"],
            "subject_name": ctx["subject"]["name"],
            "subject_type": ctx["subject"]["subject_type"],
            "task_key": "custom_target_price_hit",
            "model_id": primary_mid,
            "model_version": EASTERN_MODELS[primary_mid]["version"],
            "session_group": sess_group,
            "generated_at": ctx["bj_time"],
            "data_cutoff_at": ctx["bj_time"],
            "target_date": primary_target_date,
            "target_window": custom_target["expected_first_touch_window"],
            "horizon_label": f"{h}日内触及{round(float(target_price), 2)}",
            "price_basis_ref": fin.get("price_basis_ref", "prev_close"),
            "ref_price": fin.get("ref_price"),
            "pred_direction": "up" if float(target_price) >= float(fin.get("ref_price") or 0) else "down",
            "pred_price": round(float(target_price), 2),
            "pred_pct": custom_target["distance_pct"],
            "pred_low": None,
            "pred_high": None,
            "pred_high_window": timeline.get("pred_high_window", ""),
            "pred_low_window": timeline.get("pred_low_window", ""),
            "target_hit_price": round(float(target_price), 2),
            "target_hit_prob": None,
            "prob_calibrated": 0,
            "calibration_status": "uncalibrated_insufficient_sample",
            "data_quality_status": ctx["data_quality_status"],
            "payload_json": json.dumps(custom_target, ensure_ascii=False),
        })
        frozen_ids.append(ev_tp)

    # Consensus summary across models (explicitly NOT a win probability!)
    dirs = [r["direction"] for r in model_rows if r["ok"]]
    up_n = dirs.count("up")
    down_n = dirs.count("down")
    flat_n = dirs.count("flat")

    explanation = build_plain_explanation(ctx, model_rows, timeline, custom_target)
    return {
        "ok": True,
        "lab_version": LAB_VERSION,
        "experimental_banner": "【未经实证的实验性研究模块】东方象数预测暂未证明具有稳定金融预测能力，已与正式选股/计划/风控完全隔离。",
        "formal_linkage_enabled": False,
        "run_id": run_id,
        "session_group": sess_group,
        "frozen_count": len(frozen_ids),
        "frozen_event_ids": frozen_ids,
        "subject": ctx["subject"],
        "bj_time": ctx["bj_time"],
        "data_quality_status": ctx["data_quality_status"],
        "price_basis": ctx["price_basis"],
        "bar_source": ctx["bar_source"],
        "financial": fin,
        "calendar": ctx["charts"]["calendar"],
        "meihua": ctx["charts"]["meihua"],
        "bagua": ctx["charts"]["bagua"],
        "qimen": ctx["charts"]["qimen"],
        "model_comparison": model_rows,
        "model_consensus": {
            "up_count": up_n, "down_count": down_n, "flat_count": flat_n,
            "note": "模型同向数量仅反映当前实验模型观点分布，绝不等同于真实上涨概率。",
        },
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
                task_key, model_id, model_version, session_group, generated_at, data_cutoff_at,
                target_date, target_window, horizon_label, price_basis_ref, ref_price,
                pred_direction, pred_price, pred_pct, pred_low, pred_high,
                pred_high_window, pred_low_window, target_hit_price, target_hit_prob,
                prob_calibrated, calibration_status, data_quality_status, payload_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rec["event_id"], rec["run_id"], rec["protocol_id"], rec["cohort"],
                rec["subject_code"], rec["subject_name"], rec["subject_type"],
                rec["task_key"], rec["model_id"], rec["model_version"], rec["session_group"],
                rec["generated_at"], rec["data_cutoff_at"], rec["target_date"],
                rec["target_window"], rec["horizon_label"], rec["price_basis_ref"],
                rec["ref_price"], rec["pred_direction"], rec["pred_price"], rec["pred_pct"],
                rec["pred_low"], rec["pred_high"], rec["pred_high_window"], rec["pred_low_window"],
                rec["target_hit_price"], rec["target_hit_prob"], int(rec["prob_calibrated"]),
                rec["calibration_status"], rec["data_quality_status"], rec["payload_json"],
            ),
        )
        return bool(cur.rowcount)


def verify_pending_lab_predictions(
    *,
    now_bj: dt.datetime | str | None = None,
    daily_bars_by_code: dict[str, list[dict]] | None = None,
    minute_bars_by_code_day: dict[tuple[str, str], list[dict]] | None = None,
) -> dict[str, Any]:
    """Causally verify matured eastern_lab_predictions (never mutating original frozen predictions!)."""
    ensure_lab_schema()
    t = ecal.to_bj(now_bj)
    today_s = t.date().isoformat()
    post_close = (t.hour, t.minute) >= (15, 5)
    verified_at = t.strftime("%Y-%m-%d %H:%M:%S")
    verified_n = 0
    missing_n = 0

    with get_lab_conn() as c:
        rows = c.execute(
            "SELECT * FROM eastern_lab_predictions WHERE status='pending' ORDER BY target_date ASC LIMIT 500"
        ).fetchall()
        for r in rows:
            d = dict(r)
            td = str(d["target_date"])
            if td > today_s or (td == today_s and not post_close):
                continue
            code = str(d["subject_code"])
            # Resolve actual daily bar on target_date
            actual_bar = None
            if daily_bars_by_code and code in daily_bars_by_code:
                actual_bar = next((b for b in daily_bars_by_code[code] if str(b.get("date"))[:10] == td), None)
            elif d["subject_type"] == "stock":
                ab_raw = md.load_stock_bars_for_ab_research(code, limit=60, now_bj=t, allow_remote_refresh=False, enqueue_async_backfill=False)
                if ab_raw.get("basis_provenance_verified"):
                    actual_bar = next((b for b in ab_raw["bars"] if str(b.get("date"))[:10] == td), None)
            if not actual_bar:
                missing_n += 1
                continue

            act_open = float(actual_bar.get("open") or 0)
            act_close = float(actual_bar.get("close") or 0)
            act_high = float(actual_bar.get("high") or act_close)
            act_low = float(actual_bar.get("low") or act_close)
            ref_p = float(d["ref_price"] or 0)
            act_ret = ((act_close / ref_p) - 1.0) if ref_p > 0 else 0.0
            act_dir = "up" if act_ret > 0.002 else ("down" if act_ret < -0.002 else "flat")

            # High/low minute time verification using fixed first-occurrence tie rule!
            m1_list = (minute_bars_by_code_day or {}).get((code, td))
            if m1_list is None and d["subject_type"] == "stock":
                try:
                    m1_list = ma.get_bars(code, td) or []
                except Exception:
                    m1_list = []
            high_time_first = ""
            low_time_first = ""
            if m1_list:
                mx = max(float(b.get("high") or b["close"]) for b in m1_list)
                mn = min(float(b.get("low") or b["close"]) for b in m1_list)
                high_time_first = next((str(b["time"])[:5] for b in m1_list if float(b.get("high") or b["close"]) >= mx - 1e-6), "")
                low_time_first = next((str(b["time"])[:5] for b in m1_list if float(b.get("low") or b["close"]) <= mn + 1e-6), "")

            # Custom target hit check (NEVER deletes missed target — marks 'not_hit'!)
            target_outcome = None
            if d["task_key"] == "custom_target_price_hit" and d["target_hit_price"]:
                tp = float(d["target_hit_price"])
                if act_low <= tp <= act_high:
                    target_outcome = "hit"
                else:
                    target_outcome = "not_hit"
                # Dual barrier check if stop_loss_price in payload
                try:
                    pl = json.loads(d["payload_json"] or "{}")
                    db_info = pl.get("dual_barrier") or {}
                    sp = float(db_info.get("stop_loss_price") or 0)
                    if sp > 0 and m1_list:
                        order = "neither"
                        for b in m1_list:
                            bh = float(b.get("high") or b["close"])
                            bl = float(b.get("low") or b["close"])
                            hit_tp = (bl <= tp <= bh) or (tp >= ref_p and bh >= tp) or (tp < ref_p and bl <= tp)
                            hit_sl = (bl <= sp)
                            if hit_tp and hit_sl:
                                order = "same_bar_unknown"
                                break
                            if hit_tp:
                                order = "tp_first"
                                break
                            if hit_sl:
                                order = "sl_first"
                                break
                        target_outcome = f"{target_outcome}:{order}"
                except Exception:
                    pass

            pred_p = float(d["pred_price"]) if d["pred_price"] is not None else None
            abs_err = round(abs(act_close - pred_p), 4) if pred_p is not None else None
            rel_err = round(abs_err / max(act_close, 0.01), 5) if abs_err is not None else None
            in_band = (
                bool(float(d["pred_low"]) <= act_close <= float(d["pred_high"]))
                if (d["pred_low"] is not None and d["pred_high"] is not None) else None
            )
            dir_hit = (str(d["pred_direction"]) == act_dir)

            actual_obj = {
                "date": td, "open": act_open, "high": act_high, "low": act_low, "close": act_close,
                "actual_ret": round(act_ret, 5), "actual_dir": act_dir,
                "high_time_first": high_time_first, "low_time_first": low_time_first,
                "hl_tie_rule": HL_TIE_RULE,
                "target_outcome": target_outcome,
            }
            metrics_obj = {
                "abs_err_yuan": abs_err,
                "rel_err": rel_err,
                "hit_001": (abs_err <= 0.01) if abs_err is not None else None,
                "hit_005": (abs_err <= 0.05) if abs_err is not None else None,
                "hit_010": (abs_err <= 0.10) if abs_err is not None else None,
                "dir_hit": dir_hit,
                "in_band": in_band,
            }
            c.execute(
                """UPDATE eastern_lab_predictions
                   SET status='verified', verified_at=?, actual_json=?, metrics_json=?
                   WHERE event_id=? AND status='pending'""",
                (verified_at, json.dumps(actual_obj, ensure_ascii=False), json.dumps(metrics_obj, ensure_ascii=False), d["event_id"]),
            )
            verified_n += 1

    return {"ok": True, "verified": verified_n, "missing_data_retry": missing_n, "verified_at": verified_at}


def get_forward_leaderboard(*, cohort: str = "forward_2027", task_key: str | None = None) -> dict[str, Any]:
    """Build real forward leaderboard grouped by independent trading days (strictly separated from 2021-2026 backtest)."""
    ensure_lab_schema()
    with get_lab_conn() as c:
        if task_key:
            rows = c.execute(
                "SELECT * FROM eastern_lab_predictions WHERE cohort=? AND task_key=? ORDER BY generated_at DESC",
                (cohort, task_key),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM eastern_lab_predictions WHERE cohort=? ORDER BY generated_at DESC",
                (cohort,),
            ).fetchall()
    all_rows = [dict(r) for r in rows]
    by_model: dict[str, list[dict]] = {m: [] for m in EASTERN_MODELS}
    for r in all_rows:
        by_model.setdefault(r["model_id"], []).append(r)

    board: list[dict[str, Any]] = []
    for mid, mmeta in EASTERN_MODELS.items():
        mrows = by_model.get(mid, [])
        ver = [x for x in mrows if x["status"] == "verified"]
        indep_days = sorted({x["target_date"] for x in ver})
        errs = []
        rel_errs = []
        dir_hits = []
        in_bands = []
        h005 = []
        h010 = []
        for x in ver:
            mt = json.loads(x.get("metrics_json") or "{}")
            if mt.get("abs_err_yuan") is not None:
                errs.append(float(mt["abs_err_yuan"]))
            if mt.get("rel_err") is not None:
                rel_errs.append(float(mt["rel_err"]))
            if mt.get("dir_hit") is not None:
                dir_hits.append(1.0 if mt["dir_hit"] else 0.0)
            if mt.get("in_band") is not None:
                in_bands.append(1.0 if mt["in_band"] else 0.0)
            if mt.get("hit_005") is not None:
                h005.append(1.0 if mt["hit_005"] else 0.0)
            if mt.get("hit_010") is not None:
                h010.append(1.0 if mt["hit_010"] else 0.0)

        n_days = len(indep_days)
        board.append({
            "model_id": mid,
            "short": mmeta["short"],
            "name": mmeta["name"],
            "category": mmeta["category"],
            "total_frozen": len(mrows),
            "pending_count": sum(1 for x in mrows if x["status"] == "pending"),
            "verified_count": len(ver),
            "independent_trading_days": n_days,
            "promotion_gate_days": PROMOTION_MIN_TRADING_DAYS,
            "promotion_ready": False,  # Requires >=100 independent trading days + formal statistical significance + user approval
            "evidence_status": "insufficient_forward_days" if n_days < PROMOTION_MIN_TRADING_DAYS else "eligible_for_review",
            "mae_yuan": round(sum(errs) / len(errs), 4) if errs else None,
            "rel_mae_pct": round((sum(rel_errs) / len(rel_errs)) * 100.0, 3) if rel_errs else None,
            "direction_acc_pct": round((sum(dir_hits) / len(dir_hits)) * 100.0, 2) if dir_hits else None,
            "band_coverage_pct": round((sum(in_bands) / len(in_bands)) * 100.0, 2) if in_bands else None,
            "hit_005_pct": round((sum(h005) / len(h005)) * 100.0, 2) if h005 else None,
            "hit_010_pct": round((sum(h010) / len(h010)) * 100.0, 2) if h010 else None,
        })

    return {
        "ok": True,
        "cohort": cohort,
        "protocol_id": FORWARD_PROTOCOL_ID,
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
    """Deterministic plain-Chinese explanation (works 100% locally without AI key; AI never fabricates numbers)."""
    subj = ctx["subject"]
    mh = ctx["charts"]["meihua"]
    qm = ctx["charts"]["qimen"]
    cal = ctx["charts"]["calendar"]
    e5 = next((r for r in model_rows if r["model_id"] == "E5_financial_quant_baseline"), None)
    e4 = next((r for r in model_rows if r["model_id"] == "E4_eastern_combined"), None)
    e6 = next((r for r in model_rows if r["model_id"] == "E6_fusion_financial_eastern"), None)

    bt = load_backtest_report()
    bt_note = "尚未加载历史回测成绩。"
    if bt and bt.get("headline_conclusion"):
        bt_note = str(bt["headline_conclusion"])

    agree_text = "模型意见存在分歧，请勿将任何单一实验模型视为交易信号。"
    if e5 and e4 and e5["ok"] and e4["ok"]:
        if e5["direction"] == e4["direction"]:
            agree_text = f"纯金融基准(E5)与纯象数综合(E4)当前方向一致（均为 {e5['direction']}），但同向不等于高胜率。"
        else:
            agree_text = f"纯金融基准(E5={e5['direction']})与纯象数综合(E4={e4['direction']})存在分歧，融合模型(E6={e6['direction'] if e6 else '-'})以金融特征为主。"

    summary_lines = [
        f"【研究对象】{subj['name']}（{subj['code']}）｜北京时间 {ctx['bj_time']}｜{cal['lunar']['lunar_str']}｜节气：{cal['solar_term']['current_term']}｜四柱：{cal['pillars']['year']} {cal['pillars']['month']} {cal['pillars']['day']} {cal['pillars']['hour']}。",
        f"【梅花易数】{mh['plain_summary']}",
        f"【奇门遁甲】{qm['plain_summary']}",
        f"【模型分歧】{agree_text}",
        f"【数据质量】当前行情口径 {ctx['price_basis']}（状态：{ctx['data_quality_status']}，可观测历史日线 {ctx['observable_bar_count']} 根）。",
        f"【历史回测证据】{bt_note}",
        "【风险边界】本模块属于实验研究，未接入正式交易策略，严禁作为直接下单依据。",
    ]
    if timeline.get("ok"):
        summary_lines.insert(
            4,
            f"【全天参考高低点】预计参考高点 {timeline['pred_high']}（时段 {timeline['pred_high_window']}）、参考低点 {timeline['pred_low']}（时段 {timeline['pred_low_window']}），未校准波幅带仅供参考。",
        )
    if custom_target and custom_target.get("ok"):
        summary_lines.insert(
            5,
            f"【自定义目标价】目标 {custom_target['target_price']}（距基准 {custom_target['distance_pct']:+.2f}%），理论波动触及参考 {custom_target['theoretical_touch_ref']*100:.1f}%（未校准，触及≠成交）。",
        )

    return {
        "mode": "deterministic_local",
        "ai_generated_numbers": False,
        "summary_text": "\n".join(summary_lines),
        "lines": summary_lines,
    }


def lab_overview_payload() -> dict[str, Any]:
    """Summary payload for Eastern Quant Lab UI initialization."""
    cfg = get_lab_settings()
    bt = load_backtest_report()
    fw = get_forward_leaderboard()
    return {
        "ok": True,
        "lab_version": LAB_VERSION,
        "settings": cfg,
        "models": list(EASTERN_MODELS.values()),
        "tasks_19": TASK_CATALOG_19,
        "indices": list(KNOWN_INDICES.values()),
        "watch_pool": list_watch_pool(),
        "forward_leaderboard": fw,
        "backtest_summary": bt,
        "promotion_stages": [
            {"stage": 1, "title": "历史回测与独立留出验证", "status": "completed_for_review" if bt else "pending"},
            {"stage": 2, "title": f"至少 {PROMOTION_MIN_TRADING_DAYS} 个独立真实交易日前向积累", "status": "pending_2027_live"},
            {"stage": 3, "title": "持续显著优于随机(E0)、普通日历(E1)及金融基准(E5)", "status": "unverified"},
            {"stage": 4, "title": "证明融合模型(E6)具有稳定增量价值并经人工批准", "status": "locked"},
        ],
    }
