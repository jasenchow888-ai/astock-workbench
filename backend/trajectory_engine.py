"""Immutable V0/V1/V2 trajectory engine, 5-stage scenario confirmation, strict 10-node
verification, separated Naive-Baseline & Brier Score evaluation, T+1 gap stress test,
and zero-secret analysis export (Chapters 10-14, 24 & Final Audit Sections 3, 6, 7, 8).
"""

import datetime as dt
import json
from math import isfinite, sqrt
from statistics import fmean

from . import db, indicators as ind_mod, ledger, similarity_engine as sim_mod
from .model_config import (
    GAP_STRESS_SCENARIOS,
    HIT_THRESHOLDS,
    MODEL_CONFIG_VERSION,
    QUANTILE_CONFIG,
    STRUCTURE_CONFIG,
    VERIFICATION_NODES,
    config_snapshot,
)

_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS forecast_versions (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        version TEXT NOT NULL,
        config_version TEXT NOT NULL,
        config_fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        data_cutoff TEXT NOT NULL,
        naive_baseline REAL NOT NULL,
        trajectory_kind TEXT NOT NULL,
        body_json TEXT NOT NULL,
        run_mode TEXT NOT NULL DEFAULT 'live_official',
        PRIMARY KEY (code, trade_date, version)
    )""",
    """CREATE TABLE IF NOT EXISTS forecast_node_checks (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        version TEXT NOT NULL,
        node_time TEXT NOT NULL,
        pred_price REAL NOT NULL,
        actual_price REAL,
        lower_bound REAL NOT NULL,
        upper_bound REAL NOT NULL,
        naive_price REAL NOT NULL,
        atr20 REAL NOT NULL,
        source_time TEXT NOT NULL,
        error REAL,
        abs_error REAL,
        rel_error_pct REAL,
        atr_error REAL,
        in_interval INTEGER NOT NULL DEFAULT 0,
        hit_05pct INTEGER NOT NULL DEFAULT 0,
        hit_025atr INTEGER NOT NULL DEFAULT 0,
        scenario TEXT NOT NULL DEFAULT '',
        excluded_known INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'verified',
        unverified_reason TEXT NOT NULL DEFAULT '',
        run_mode TEXT NOT NULL DEFAULT 'live_official',
        backfilled_from_m1 INTEGER NOT NULL DEFAULT 0,
        checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (code, trade_date, version, node_time)
    )""",
    """CREATE TABLE IF NOT EXISTS forecast_daily_outcomes (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        version TEXT NOT NULL,
        run_mode TEXT NOT NULL DEFAULT 'live_official',
        ref_close REAL NOT NULL,
        actual_open REAL NOT NULL,
        actual_high REAL NOT NULL,
        actual_low REAL NOT NULL,
        actual_close REAL NOT NULL,
        open_label TEXT NOT NULL,
        brier_model REAL,
        brier_baseline REAL,
        dir_hit INTEGER,
        open_ae REAL,
        close_ae REAL,
        high_ae REAL,
        low_ae REAL,
        naive_close_ae REAL,
        in_close_interval INTEGER NOT NULL DEFAULT 0,
        evaluated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (code, trade_date, version)
    )""",
)


def _ensure_columns(conn):
    """Safely add new v1.9.0 columns if an earlier dev DB already had the tables."""
    migrations = [
        ("forecast_versions", "run_mode", "TEXT NOT NULL DEFAULT 'live_official'"),
        ("forecast_node_checks", "status", "TEXT NOT NULL DEFAULT 'verified'"),
        ("forecast_node_checks", "unverified_reason", "TEXT NOT NULL DEFAULT ''"),
        ("forecast_node_checks", "run_mode", "TEXT NOT NULL DEFAULT 'live_official'"),
        ("forecast_node_checks", "backfilled_from_m1", "INTEGER NOT NULL DEFAULT 0"),
    ]
    for tbl, col, ddl in migrations:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")


def ensure_schema(conn=None):
    if conn is not None:
        for sql in _SCHEMA_SQL:
            conn.execute(sql)
        _ensure_columns(conn)
        return
    with db.get_conn() as c:
        for sql in _SCHEMA_SQL:
            c.execute(sql)
        _ensure_columns(c)


def _parse_bj_dt(ts_or_dt) -> dt.datetime | None:
    if isinstance(ts_or_dt, dt.datetime):
        return ts_or_dt.replace(tzinfo=None)
    if not ts_or_dt:
        return None
    s = str(ts_or_dt).strip().replace("T", " ")
    # Normalize compact 14-digit YYYYMMDDHHMMSS format
    if len(s) == 14 and s.isdigit():
        s = f"{s[:4]}-{s[4:6]}-{s[6:8]} {s[8:10]}:{s[10:12]}:{s[12:14]}"
    try:
        parsed = dt.datetime.fromisoformat(s[:19])
        return parsed.replace(tzinfo=None)
    except Exception:
        return None


def elapsed_trading_minutes(hhmm: str) -> int:
    """Elapsed valid A-share trading minutes from 09:30 (lunch 11:30-13:00 excluded; total 240)."""
    h, m = int(hhmm[:2]), int(hhmm[3:5])
    mins = h * 60 + m
    if mins <= 9 * 60 + 30:
        return 0
    if mins <= 11 * 60 + 30:
        return mins - (9 * 60 + 30)
    if mins < 13 * 60:
        return 120
    if mins <= 15 * 60:
        return 120 + (mins - 13 * 60)
    return 240


def build_linear_trajectory(
    start_price: float,
    end_price: float,
    lower_day: float,
    upper_day: float,
    start_hhmm: str = "09:30",
) -> list[dict]:
    """Chapter 10.1 daily linear baseline illustrative trajectory + reference channel."""
    start_elapsed = elapsed_trading_minutes(start_hhmm)
    total_rem = max(1, STRUCTURE_CONFIG["total_trading_minutes"] - start_elapsed)
    pts = []
    for node in VERIFICATION_NODES:
        el = elapsed_trading_minutes(node)
        if el < start_elapsed:
            continue
        frac = (el - start_elapsed) / total_rem
        pred = round(start_price + (end_price - start_price) * frac, 2)
        half_lo = (start_price - lower_day) * (0.35 + 0.65 * sqrt(max(frac, 0.05)))
        half_hi = (upper_day - start_price) * (0.35 + 0.65 * sqrt(max(frac, 0.05)))
        lo = round(min(pred, start_price - max(0.0, half_lo)), 2)
        hi = round(max(pred, start_price + max(0.0, half_hi)), 2)
        pts.append(
            {
                "time": node,
                "pred": pred,
                "low": lo,
                "high": hi,
                "frac": round(frac, 4),
                "band_kind": "illustrative_reference_channel",
            }
        )
    return pts


def build_price_structure(bars: list[dict], ind: dict) -> dict:
    """Chapter 10.2 3-tier price structure (Support Band / Pivot / Resistance Band) via ATR clustering."""
    c = float(ind["close"])
    atr = float(ind.get("atr20") or max(0.05, c * 0.02))
    tol = atr * float(STRUCTURE_CONFIG["cluster_atr_tol"])
    ma = ind.get("ma") or {}
    don = ind.get("donchian") or {}
    last = bars[-1]

    candidates = []
    for key in ("ma5", "ma10", "ma20", "ma30", "ma60"):
        if ma.get(key):
            candidates.append((float(ma[key]), key.upper()))
    if don.get("d10"):
        candidates.append((float(don["d10"]["lower"]), "近10日低点"))
        candidates.append((float(don["d10"]["upper"]), "近10日高点"))
    if don.get("d20"):
        candidates.append((float(don["d20"]["upper"]), "前20日高点"))
    if don.get("d60"):
        candidates.append((float(don["d60"]["upper"]), "前60日真实高点"))
    if len(bars) >= 5:
        candidates.append((min(float(b["low"]) for b in bars[-5:]), "近5日低点"))
    candidates.append((float(last["low"]), "前日低点"))
    candidates.append((float(last["high"]), "前日高点"))

    supports = sorted([x for x in candidates if x[0] < c], key=lambda x: x[0], reverse=True)
    resists = sorted([x for x in candidates if x[0] > c], key=lambda x: x[0])

    def cluster_nearest(items, fallback_low, fallback_high):
        if not items:
            return {"low": round(fallback_low, 2), "high": round(fallback_high, 2), "sources": ["ATR参考"], "single_anchor_expanded": False}
        anchor = items[0][0]
        grp = [x for x in items if abs(x[0] - anchor) <= tol]
        lo = round(min(x[0] for x in grp), 2)
        hi = round(max(x[0] for x in grp), 2)
        expanded = False
        if hi - lo < 0.01:
            pad = round(max(0.02, 0.10 * atr), 2)
            lo = round(max(0.01, anchor - pad), 2)
            hi = round(anchor + pad, 2)
            expanded = True
        return {
            "low": lo,
            "high": hi,
            "anchor": round(anchor, 2),
            "sources": list(dict.fromkeys(x[1] for x in grp))[:4],
            "single_anchor_expanded": expanded,
        }

    sup_band = cluster_nearest(supports, c - 0.8 * atr, c - 0.4 * atr)
    res_band = cluster_nearest(resists, c + 0.4 * atr, c + 0.8 * atr)
    pivot = round((sup_band["high"] + res_band["low"]) / 2.0, 2)
    return {
        "support_band": sup_band,
        "pivot": pivot,
        "resistance_band": res_band,
        "atr20": round(atr, 4),
        "note": "支撑/压力带按 0.15×ATR 聚类（单锚点自动按 ±0.10×ATR 展开），仅作参考结构，不保证反转",
    }


def build_scenarios(
    structure: dict,
    ref_close: float,
    *,
    actual_open: float | None = None,
    current_price: float | None = None,
    vwap: float | None = None,
    market_level: str = "unknown",
    consecutive_above_vwap: int = 0,
    consecutive_non_new_low: int = 0,
    vol_ratio: float | None = None,
    reclaimed_vwap: bool = False,
    data_valid: bool = True,
) -> dict:
    """Section 8: 5-stage confirmation ladder (APPROACHING -> PRELIMINARY -> WAITING_CONFIRM -> CONFIRMED / VOIDED).

    Single price touch NEVER produces CONFIRMED; existing hard stop / T+1 / market red rules stay independent.
    """
    sup_lo = structure["support_band"]["low"]
    sup_hi = structure["support_band"]["high"]
    res_lo = structure["resistance_band"]["low"]
    res_hi = structure["resistance_band"]["high"]
    void_high = round(ref_close * (1.0 + STRUCTURE_CONFIG["high_open_void_pct"] / 100.0), 2)

    high_open_void = actual_open is not None and actual_open > void_high
    active = "WAIT_CONFIRM"
    stage = "WAITING_CONFIRM"
    active_reason = "盘前待开盘验证"

    if not data_valid:
        active = "SCENARIO_C"
        stage = "VOIDED"
        active_reason = "行情或公告数据未确认，降级为研究观察"
    elif high_open_void:
        active = "SCENARIO_C"
        stage = "VOIDED"
        active_reason = f"实际开盘 {actual_open:.2f} 高开超 3%（>{void_high:.2f}），低吸剧本 B 自动作废"
    elif market_level == "red":
        active = "SCENARIO_C"
        stage = "VOIDED"
        active_reason = "大盘红灯，新开仓剧本受限，仅防守观察"
    elif current_price is not None:
        if current_price < sup_lo:
            active = "SCENARIO_C"
            stage = "VOIDED"
            active_reason = f"现价 {current_price:.2f} 跌破下方防守区 {sup_lo:.2f}"
        elif vwap and current_price >= vwap and current_price >= res_lo:
            active = "SCENARIO_A"
            if consecutive_above_vwap >= 3 and (vol_ratio is not None and vol_ratio >= 1.2) and current_price >= res_hi:
                stage = "CONFIRMED"
                active_reason = f"连续 {consecutive_above_vwap} 根站稳均价 {vwap:.2f} 且放量(量比 {vol_ratio:.2f})突破压力带"
            elif consecutive_above_vwap >= 2:
                stage = "WAITING_CONFIRM"
                active_reason = f"已连续 {consecutive_above_vwap} 根位于均价上方，等待放量与连续确认"
            else:
                stage = "PRELIMINARY"
                active_reason = f"单次触及均价 {vwap:.2f} 及压力区 {res_lo:.2f}，尚未证明站稳放量突破"
        elif sup_lo <= current_price <= sup_hi * 1.005:
            active = "SCENARIO_B"
            if consecutive_non_new_low >= 3 and reclaimed_vwap:
                stage = "CONFIRMED"
                active_reason = f"支撑带 {sup_lo:.2f}-{sup_hi:.2f} 连续 {consecutive_non_new_low} 根不创新低并收回均价"
            elif consecutive_non_new_low >= 1:
                stage = "WAITING_CONFIRM"
                active_reason = f"进入支撑带，已观察 {consecutive_non_new_low} 根未创新低，继续等待企稳确认"
            elif current_price <= sup_hi:
                stage = "PRELIMINARY"
                active_reason = f"现价 {current_price:.2f} 刚进入支撑带 {sup_lo:.2f}-{sup_hi:.2f}（进入支撑≠已企稳）"
            else:
                stage = "APPROACHING"
                active_reason = f"现价 {current_price:.2f} 接近支撑带上沿 {sup_hi:.2f}"
        else:
            active = "WAIT_CONFIRM"
            stage = "APPROACHING" if abs(current_price - sup_hi) / max(0.01, current_price) <= 0.01 else "WAITING_CONFIRM"
            active_reason = f"现价 {current_price:.2f} 处于中枢震荡区，等待明确连续确认"

    return {
        "active": active,
        "confirmation_stage": stage,
        "active_reason": active_reason,
        "high_open_void": high_open_void,
        "void_high_open_price": void_high,
        "branches": {
            "SCENARIO_A": {
                "name": "剧本 A · 强势走势",
                "status": "active" if active == "SCENARIO_A" else "standby",
                "stage": stage if active == "SCENARIO_A" else "APPROACHING",
                "condition": f"需连续 ≥3 根站稳 VWAP 且量比 ≥1.2 突破压力带 {res_lo:.2f}–{res_hi:.2f}",
                "action": "单次高于 VWAP 不算站稳；持仓看高一线，未买不盲目追高",
            },
            "SCENARIO_B": {
                "name": "剧本 B · 回踩企稳",
                "status": "voided" if high_open_void else ("active" if active == "SCENARIO_B" else "standby"),
                "stage": "VOIDED" if high_open_void else (stage if active == "SCENARIO_B" else "APPROACHING"),
                "condition": f"回踩支撑带 {sup_lo:.2f}–{sup_hi:.2f} 且连续 ≥3 根不破低并收回 VWAP",
                "action": "进入支撑不等于企稳；须大盘/硬止损/盈亏比/公告全通过才可参考",
            },
            "SCENARIO_C": {
                "name": "剧本 C · 走弱或作废",
                "status": "active" if active == "SCENARIO_C" else "standby",
                "stage": "VOIDED" if active == "SCENARIO_C" else "STANDBY",
                "condition": f"高开超 3%（>{void_high:.2f}）、跌破支撑 {sup_lo:.2f}、大盘转红或数据异常",
                "action": "新买点作废；持仓严格执行既有硬止损与尾盘软止损，绝不放宽",
            },
        },
        "note": "剧本仅表示多阶段条件匹配状态，未经历史分钟校准前不作为概率，不替代独立风控",
    }


def _save_immutable_version(
    code: str,
    trade_date: str,
    version: str,
    data_cutoff: str,
    naive_baseline: float,
    trajectory_kind: str,
    body: dict,
    created_at: str,
    *,
    run_mode: str = "live_official",
) -> dict:
    """Persist immutable V0/V1/V2 forecast version via INSERT OR IGNORE (never overwrites)."""
    code = db.valid_code(code)
    cfg = config_snapshot()
    body = dict(
        body,
        version=version,
        run_mode=run_mode,
        config_version=cfg["version"],
        config_fingerprint=cfg["fingerprint"],
        created_at=created_at,
    )
    with db.get_conn() as c:
        ensure_schema(c)
        existing = c.execute(
            "SELECT body_json FROM forecast_versions WHERE code=? AND trade_date=? AND version=?",
            (code, trade_date, version),
        ).fetchone()
        if existing:
            return json.loads(existing[0])
        c.execute(
            """INSERT OR IGNORE INTO forecast_versions
               (code, trade_date, version, config_version, config_fingerprint, created_at,
                data_cutoff, naive_baseline, trajectory_kind, body_json, run_mode)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                code,
                trade_date,
                version,
                cfg["version"],
                cfg["fingerprint"],
                created_at,
                data_cutoff,
                float(naive_baseline),
                trajectory_kind,
                json.dumps(body, ensure_ascii=False),
                run_mode,
            ),
        )
    return body


def describe_frozen_deviation(version: dict, day: str, actual: dict | None, *, vwap=None) -> dict:
    """Descriptive same-time comparison. No scoring and no retroactive look-ahead."""
    from backend.rolling_forecast import analyze_deviation
    unavailable = {"deviated": False, "severity": "none", "factors": [], "reassess_needed": False}
    if not actual or not actual.get("complete", True):
        return dict(unavailable, summary="缺少真实已完成分钟数据，偏差待核。")
    if version.get("run_mode") == "backfill" or version.get("is_backfill"):
        return dict(unavailable, summary="研究补算不可作为当时预测偏差；不计正式成绩。")
    created = _parse_bj_dt(version.get("created_at"))
    observed = _parse_bj_dt(day + "T" + actual["time"][:5] + ":00")
    if created is None or observed is None or created >= observed:
        return dict(unavailable, summary="实际分钟不晚于预测冻结时间，禁止事后将其视为预测命中。")
    points = sorted(version.get("trajectory") or [], key=lambda p:p["time"])
    t = actual["time"][:5]
    prior = [p for p in points if p["time"] <= t]
    later = [p for p in points if p["time"] >= t]
    if not prior or not later:
        return dict(unavailable, summary="当前实际时点不在该版本参考路径内，偏差待核。")
    lo, hi = prior[-1], later[0]
    def minutes(hhmm):
        return int(hhmm[:2])*60 + int(hhmm[3:5])
    # compress the lunch break to the actual trading-minute axis.
    def axis(hhmm):
        m = minutes(hhmm)
        return m - 90 if m >= 13*60 else m
    span = axis(hi["time"]) - axis(lo["time"])
    weight = (axis(t) - axis(lo["time"])) / span if span > 0 else 0
    def interp(key):
        a,b = lo.get(key),hi.get(key)
        return None if a is None or b is None else a+(b-a)*weight
    struct = version.get("structure") or {}
    result = analyze_deviation(actual_price=float(actual["close"]),pred_price=interp("pred"),
        pred_low=interp("low"),pred_high=interp("high"),vwap=vwap,
        support=(struct.get("support_band") or {}).get("low"),
        resistance=(struct.get("resistance_band") or {}).get("high"))
    result["summary"] = f"{version.get('version','全天')} · {t} 同时点参考（非新增核验成绩）："+result["summary"]
    return result


def get_versions(code: str, trade_date: str) -> dict[str, dict]:
    code = db.valid_code(code)
    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            "SELECT version, body_json FROM forecast_versions WHERE code=? AND trade_date=? ORDER BY version ASC",
            (code, trade_date),
        ).fetchall()
    return {r[0]: json.loads(r[1]) for r in rows}


def generate_v0(
    code: str,
    trade_date: str,
    bars: list[dict],
    samples: list[dict],
    *,
    created_at: str,
    now_bj: dt.datetime | None = None,
    is_demo: bool = False,
    is_backfill: bool = False,
    market_level: str = "unknown",
    market_ret5: float | None = None,
    market_above_ma20: float | None = None,
    market_breadth: float | None = None,
    sector_rs: float | None = None,
    rr_ratio: float | None = None,
    ann_clean: bool | None = None,
    executable: bool = False,
    name: str = "",
) -> dict:
    """Generate immutable V0 pre-market forecast strictly BEFORE trade_date 09:25:00."""
    code = db.valid_code(code)
    if not ledger.trading(trade_date):
        raise ValueError(f"{trade_date} 不是有效 A 股交易日，禁止生成 V0")
    if is_demo and not is_backfill:
        raise ValueError("禁止使用演示行情生成正式 V0 预测")

    check_dt = _parse_bj_dt(now_bj or created_at)
    cutoff_open = dt.datetime.fromisoformat(f"{trade_date} 09:25:00")
    if not is_backfill and check_dt is not None and check_dt >= cutoff_open:
        raise ValueError(f"当前时间 {check_dt} 已晚于 {trade_date} 09:25 竞价截止，禁止补生成正式 V0")

    prior = [b for b in bars if str(b.get("date", "")) < trade_date]
    if not prior:
        raise ValueError("缺少交易日之前的历史日线，无法生成 V0")
    feat = sim_mod.extract_feature_vector(
        prior,
        market_ret5=market_ret5,
        market_above_ma20=market_above_ma20,
        sector_rs5=sector_rs,
        market_breadth=market_breadth,
    )
    if not feat:
        raise ValueError("历史日线不足 65 根，无法生成 V0")
    sim_res = sim_mod.match_similar_history(feat, samples, code=code, name=name)
    pd = sim_res["price_distribution"]
    structure = build_price_structure(prior, feat["indicators"])
    scenarios = build_scenarios(structure, feat["close"], market_level=market_level)
    score = sim_mod.research_composite_score(
        market_level=market_level,
        sector_rs=sector_rs,
        indicators=feat["indicators"],
        rr_ratio=rr_ratio,
        ann_clean=ann_clean,
        executable=executable,
    )
    o_pred = pd["open"]["p50"]
    c_pred = pd["close"]["p50"]
    traj = build_linear_trajectory(o_pred, c_pred, pd["low"]["p10"], pd["high"]["p90"], start_hhmm="09:30")
    run_mode = "backfill" if is_backfill else "live_official"
    body = {
        "code": code,
        "trade_date": trade_date,
        "ref_close": feat["close"],
        "atr20": feat["atr20"],
        "naive_baseline": feat["close"],
        "trajectory_kind": "daily_linear_baseline",
        "band_label": "模拟参考通道（基于日线分位数扩张，非已验证每分钟80%预测区间）",
        "trajectory_note": "基于日线相似分布生成的示意性线性参考轨迹，非分钟级精准预测模型",
        "similarity": sim_res,
        "structure": structure,
        "scenarios": scenarios,
        "research_score": score,
        "trajectory": traj,
    }
    return _save_immutable_version(
        code, trade_date, "V0", feat["date"], feat["close"], "daily_linear_baseline", body, created_at, run_mode=run_mode
    )


def generate_v1(
    code: str,
    trade_date: str,
    actual_open: float,
    bars: list[dict],
    samples: list[dict],
    *,
    created_at: str,
    now_bj: dt.datetime | None = None,
    is_demo: bool = False,
    quote_verified: bool = True,
    is_backfill: bool = False,
    market_level: str = "unknown",
    market_ret5: float | None = None,
    market_above_ma20: float | None = None,
    market_breadth: float | None = None,
    sector_rs: float | None = None,
    name: str = "",
    limit_up: float | None = None,
    limit_down: float | None = None,
) -> dict:
    """Generate immutable V1 (09:25 post-auction) forecast anchored on real verified actual_open."""
    if not ledger.trading(trade_date):
        raise ValueError(f"{trade_date} 不是有效 A 股交易日，禁止生成 V1")
    if is_demo and not is_backfill:
        raise ValueError("禁止使用演示行情生成正式 V1 预测")
    if not quote_verified and not is_backfill:
        raise ValueError("集合竞价结果尚未确认，暂缓生成 V1")
    if not isinstance(actual_open, (int, float)) or not isfinite(float(actual_open)) or float(actual_open) <= 0:
        raise ValueError("集合竞价开盘价无效，暂缓生成 V1")

    check_dt = _parse_bj_dt(now_bj or created_at)
    open_start = dt.datetime.fromisoformat(f"{trade_date} 09:25:00")
    close_end = dt.datetime.fromisoformat(f"{trade_date} 15:00:00")
    if not is_backfill and check_dt is not None and not (open_start <= check_dt < close_end):
        raise ValueError(f"当前时间 {check_dt} 不在 {trade_date} 09:25-15:00 有效区间，禁止生成正式 V1")

    code = db.valid_code(code)
    prior = [b for b in bars if str(b.get("date", "")) < trade_date]
    feat = sim_mod.extract_feature_vector(
        prior,
        market_ret5=market_ret5,
        market_above_ma20=market_above_ma20,
        sector_rs5=sector_rs,
        market_breadth=market_breadth,
    )
    if not feat:
        raise ValueError("历史日线不足，无法生成 V1")
    sim_res = sim_mod.match_similar_history(
        feat, samples, actual_open=float(actual_open), code=code, name=name, limit_up=limit_up, limit_down=limit_down
    )
    pd = sim_res["price_distribution"]
    structure = build_price_structure(prior, feat["indicators"])
    scenarios = build_scenarios(structure, feat["close"], actual_open=float(actual_open), market_level=market_level)
    c_pred = pd["close"]["p50"]
    traj = build_linear_trajectory(float(actual_open), c_pred, pd["low"]["p10"], pd["high"]["p90"], start_hhmm="09:30")
    actual_gap_atr = round((float(actual_open) - feat["close"]) / feat["atr20"], 4)
    run_mode = "backfill" if is_backfill else "live_official"
    auction_end = dt.datetime.fromisoformat(f"{trade_date} 09:30:00")
    is_late_v1 = (not is_backfill) and (check_dt is not None) and (check_dt >= auction_end)
    excluded_nodes = ["09:30"]
    if check_dt is not None:
        for node in VERIFICATION_NODES:
            ndt = dt.datetime.fromisoformat(f"{trade_date} {node}:00")
            if check_dt >= ndt and node not in excluded_nodes:
                excluded_nodes.append(node)
    body = {
        "code": code,
        "trade_date": trade_date,
        "ref_close": feat["close"],
        "actual_open": round(float(actual_open), 2),
        "actual_gap_atr": actual_gap_atr,
        "atr20": feat["atr20"],
        "naive_baseline": round(float(actual_open), 2),
        "excluded_nodes": excluded_nodes,
        "late_v1": bool(is_late_v1),
        "trajectory_kind": "daily_linear_baseline_v1",
        "band_label": "模拟参考通道（09:25 竞价后日线分位数参考带）",
        "trajectory_note": (
            "迟到修正 V1（开盘后生成，已自动排除生成前所有已发生节点，不冒充盘前正式竞价预测）"
            if is_late_v1
            else "09:25 竞价后以真实开盘价重新匹配历史跳空样本；已知 09:30 开盘价不计入 V1 预测命中率"
        ),
        "similarity": sim_res,
        "structure": structure,
        "scenarios": scenarios,
        "trajectory": traj,
    }
    return _save_immutable_version(
        code, trade_date, "V1", trade_date + " 09:25:00", float(actual_open), "daily_linear_baseline_v1", body, created_at, run_mode=run_mode
    )


def generate_v2(
    code: str,
    trade_date: str,
    midday_price: float,
    morning_high: float,
    morning_low: float,
    morning_vwap: float | None,
    *,
    created_at: str,
    now_bj: dt.datetime | None = None,
    is_demo: bool = False,
    quote_verified: bool = True,
    is_backfill: bool = False,
    market_level: str = "unknown",
) -> dict:
    """Generate immutable V2 (11:30 midday) observation revision anchored on verified midday_price."""
    if not ledger.trading(trade_date):
        raise ValueError(f"{trade_date} 不是有效 A 股交易日，禁止生成 V2")
    if is_demo and not is_backfill:
        raise ValueError("禁止使用演示行情生成正式 V2 预测")
    if not quote_verified and not is_backfill:
        raise ValueError("午盘行情未确认，暂缓生成 V2")
    if not isinstance(midday_price, (int, float)) or not isfinite(float(midday_price)) or float(midday_price) <= 0:
        raise ValueError("11:30 午盘价格无效，暂缓生成 V2")

    check_dt = _parse_bj_dt(now_bj or created_at)
    mid_start = dt.datetime.fromisoformat(f"{trade_date} 11:30:00")
    close_end = dt.datetime.fromisoformat(f"{trade_date} 15:00:00")
    if not is_backfill and check_dt is not None and not (mid_start <= check_dt < close_end):
        raise ValueError(f"当前时间 {check_dt} 不在 {trade_date} 11:30-15:00 有效区间，禁止生成正式 V2")

    code = db.valid_code(code)
    versions = get_versions(code, trade_date)
    base = versions.get("V1") or versions.get("V0")
    if not base:
        raise ValueError("需先有 V0 或 V1 才能生成 V2")
    v1_close = base["similarity"]["price_distribution"]["close"]["p50"]
    lo_day = min(float(morning_low), base["similarity"]["price_distribution"]["low"]["p10"])
    hi_day = max(float(morning_high), base["similarity"]["price_distribution"]["high"]["p90"])
    structure = base["structure"]
    scenarios = build_scenarios(
        structure,
        base["ref_close"],
        actual_open=base.get("actual_open"),
        current_price=float(midday_price),
        vwap=morning_vwap,
        market_level=market_level,
    )
    traj = build_linear_trajectory(float(midday_price), float(v1_close), lo_day, hi_day, start_hhmm="11:30")
    run_mode = "backfill" if is_backfill else "live_official"
    body = {
        "code": code,
        "trade_date": trade_date,
        "ref_close": base["ref_close"],
        "atr20": base["atr20"],
        "midday_price": round(float(midday_price), 2),
        "morning_high": round(float(morning_high), 2),
        "morning_low": round(float(morning_low), 2),
        "morning_vwap": round(float(morning_vwap), 3) if morning_vwap else None,
        "v1_reference_close": v1_close,
        "naive_baseline": round(float(midday_price), 2),
        "excluded_nodes": ["09:30", "09:45", "10:15", "10:30", "11:00", "11:30"],
        "trajectory_kind": "midday_illustrative_path",
        "band_label": "午后示意参考通道（无历史分钟库前仅作观察路径）",
        "trajectory_note": "无历史分钟库前以 11:30 价格为朴素基准、连接 V1 参考收盘价，仅作午后观察路径",
        "structure": structure,
        "scenarios": scenarios,
        "trajectory": traj,
    }
    return _save_immutable_version(
        code, trade_date, "V2", trade_date + " 11:30:00", float(midday_price), "midday_illustrative_path", body, created_at, run_mode=run_mode
    )


def record_node_check(
    code: str,
    trade_date: str,
    version: str,
    node_time: str,
    actual_price: float | None,
    source_time: str,
    *,
    scenario: str = "",
    is_demo: bool = False,
    stale: bool = False,
    max_source_skew_sec: int = 300,
    backfilled_from_m1: bool = False,
) -> dict | None:
    """Record immutable verification at one of the 10 fixed nodes with strict Section 3 guards.

    Never scores 0/NaN/Inf/demo/stale/wrong-date quotes or predictions generated AFTER node_time!
    """
    if node_time not in VERIFICATION_NODES:
        raise ValueError(f"核验节点 {node_time} 不在固定 10 节点列表中")
    if not ledger.trading(trade_date):
        raise ValueError(f"{trade_date} 不是有效 A 股交易日")
    code = db.valid_code(code)
    versions = get_versions(code, trade_date)
    vdata = versions.get(version)
    if not vdata:
        return None
    pt = next((p for p in vdata.get("trajectory") or [] if p["time"] == node_time), None)
    if not pt:
        return None

    pred = float(pt["pred"])
    lo = float(pt["low"])
    hi = float(pt["high"])
    atr = float(vdata.get("atr20") or 1.0)
    naive = float(vdata.get("naive_baseline") or pred)
    run_mode = str(vdata.get("run_mode") or "live_official")
    node_dt = dt.datetime.fromisoformat(f"{trade_date} {node_time}:00")

    # Validate data quality & causality
    unverified_reason = ""
    if is_demo:
        unverified_reason = "演示行情禁止计入核验"
    elif stale:
        unverified_reason = "行情过期，标记未核验"
    elif actual_price is None or not isinstance(actual_price, (int, float)) or not isfinite(float(actual_price)) or float(actual_price) <= 0:
        unverified_reason = "实际价格无效（<=0 或非有限数）"
    else:
        src_dt = _parse_bj_dt(source_time)
        if src_dt is None:
            unverified_reason = "行情源时间缺失或格式无效"
        elif src_dt.date().isoformat() != trade_date:
            unverified_reason = f"行情日期 {src_dt.date()} 与交易日 {trade_date} 不一致"
        elif not backfilled_from_m1 and abs((src_dt - node_dt).total_seconds()) > max_source_skew_sec:
            unverified_reason = f"行情源时间 {src_dt} 偏离核验节点 {node_time} 超限"

    # Check prediction causality: version created AFTER node_time must NEVER score this node
    created_dt = _parse_bj_dt(vdata.get("created_at"))
    excluded = 1 if node_time in (vdata.get("excluded_nodes") or []) else 0
    if created_dt is not None and created_dt > node_dt:
        excluded = 1
        if not unverified_reason:
            unverified_reason = "预测生成时间晚于核验节点，排除计分"

    if unverified_reason:
        status = "excluded" if excluded and "预测生成时间" in unverified_reason else "unverified"
        with db.get_conn() as c:
            ensure_schema(c)
            c.execute(
                """INSERT OR IGNORE INTO forecast_node_checks
                   (code, trade_date, version, node_time, pred_price, actual_price, lower_bound, upper_bound,
                    naive_price, atr20, source_time, error, abs_error, rel_error_pct, atr_error,
                    in_interval, hit_05pct, hit_025atr, scenario, excluded_known, status, unverified_reason,
                    run_mode, backfilled_from_m1)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    code, trade_date, version, node_time, pred,
                    float(actual_price) if isinstance(actual_price, (int, float)) and isfinite(float(actual_price)) and float(actual_price) > 0 else None,
                    lo, hi, naive, atr, str(source_time or ""), None, None, None, None,
                    0, 0, 0, scenario, 1, status, unverified_reason, run_mode, 1 if backfilled_from_m1 else 0,
                ),
            )
        return {
            "code": code,
            "trade_date": trade_date,
            "version": version,
            "node_time": node_time,
            "status": status,
            "unverified_reason": unverified_reason,
            "excluded_known": True,
            "in_interval": False,
            "hit_05pct": False,
            "hit_025atr": False,
            "backfilled_from_m1": bool(backfilled_from_m1),
        }

    act = float(actual_price)
    err = round(act - pred, 4)
    ae = round(abs(err), 4)
    re_pct = round((ae / act) * 100.0, 4)
    atr_err = round(ae / atr, 4) if atr > 0 else 0.0
    in_int = 1 if lo <= act <= hi else 0
    hit_05 = 1 if re_pct <= float(HIT_THRESHOLDS["rel_error_pct"]) else 0
    hit_atr = 1 if atr_err <= float(HIT_THRESHOLDS["atr_error_ratio"]) else 0

    with db.get_conn() as c:
        ensure_schema(c)
        cur = c.execute(
            """INSERT OR IGNORE INTO forecast_node_checks
               (code, trade_date, version, node_time, pred_price, actual_price, lower_bound, upper_bound,
                naive_price, atr20, source_time, error, abs_error, rel_error_pct, atr_error,
                in_interval, hit_05pct, hit_025atr, scenario, excluded_known, status, unverified_reason,
                run_mode, backfilled_from_m1)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                code, trade_date, version, node_time, pred, act, lo, hi,
                naive, atr, str(source_time), err, ae, re_pct, atr_err,
                in_int, hit_05, hit_atr, scenario, excluded, "verified", "",
                run_mode, 1 if backfilled_from_m1 else 0,
            ),
        )
        if cur.rowcount == 0:
            row = c.execute(
                """SELECT * FROM forecast_node_checks
                   WHERE code=? AND trade_date=? AND version=? AND node_time=?""",
                (code, trade_date, version, node_time),
            ).fetchone()
            if row:
                r = dict(row)
                r["in_interval"] = bool(r.get("in_interval"))
                r["hit_05pct"] = bool(r.get("hit_05pct"))
                r["hit_025atr"] = bool(r.get("hit_025atr"))
                r["excluded_known"] = bool(r.get("excluded_known"))
                r["backfilled_from_m1"] = bool(r.get("backfilled_from_m1"))
                return r
    return {
        "code": code,
        "trade_date": trade_date,
        "version": version,
        "node_time": node_time,
        "status": "verified",
        "unverified_reason": "",
        "pred_price": pred,
        "actual_price": act,
        "lower_bound": lo,
        "upper_bound": hi,
        "error": err,
        "abs_error": ae,
        "rel_error_pct": re_pct,
        "atr_error": atr_err,
        "in_interval": bool(in_int),
        "hit_05pct": bool(hit_05),
        "hit_025atr": bool(hit_atr),
        "excluded_known": bool(excluded),
        "backfilled_from_m1": bool(backfilled_from_m1),
    }


def evaluate_daily_outcome(
    code: str,
    trade_date: str,
    actual_open: float,
    actual_high: float,
    actual_low: float,
    actual_close: float,
    *,
    version: str = "V0",
) -> dict | None:
    """Section 6: Formally score daily Open/High/Low/Close + Brier Score vs class-frequency baseline."""
    if min(actual_open, actual_high, actual_low, actual_close) <= 0:
        raise ValueError("收盘 OHLC 无效")
    code = db.valid_code(code)
    vdata = get_versions(code, trade_date).get(version)
    if not vdata:
        return None
    sim = vdata.get("similarity") or {}
    pd = sim.get("price_distribution") or {}
    if not pd.get("close"):
        return None
    ref_close = float(vdata["ref_close"])
    naive = float(vdata["naive_baseline"])
    open_label = "up" if round(actual_open, 2) > round(ref_close, 2) else ("down" if round(actual_open, 2) < round(ref_close, 2) else "flat")
    op = sim.get("open_probabilities")
    base_op = sim.get("base_rate_open")
    b_model = brier_score(op, open_label) if op else None
    b_base = brier_score(base_op, open_label) if base_op else None
    dir_hit = None
    if op:
        pred_top = max(("up", "flat", "down"), key=lambda k: float(op.get(k, 0.0)))
        dir_hit = 1 if pred_top == open_label else 0
    open_ae = round(abs(actual_open - float(pd["open"]["p50"])), 4) if version == "V0" else None
    close_ae = round(abs(actual_close - float(pd["close"]["p50"])), 4)
    high_ae = round(abs(actual_high - float(pd["high"]["p50"])), 4)
    low_ae = round(abs(actual_low - float(pd["low"]["p50"])), 4)
    naive_close_ae = round(abs(actual_close - naive), 4)
    in_close = 1 if float(pd["close"]["p10"]) <= actual_close <= float(pd["close"]["p90"]) else 0
    run_mode = str(vdata.get("run_mode") or "live_official")
    with db.get_conn() as c:
        ensure_schema(c)
        c.execute(
            """INSERT OR IGNORE INTO forecast_daily_outcomes
               (code, trade_date, version, run_mode, ref_close, actual_open, actual_high, actual_low, actual_close,
                open_label, brier_model, brier_baseline, dir_hit, open_ae, close_ae, high_ae, low_ae,
                naive_close_ae, in_close_interval)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                code, trade_date, version, run_mode, ref_close, actual_open, actual_high, actual_low, actual_close,
                open_label, b_model, b_base, dir_hit, open_ae, close_ae, high_ae, low_ae,
                naive_close_ae, in_close,
            ),
        )
    return {
        "code": code,
        "trade_date": trade_date,
        "version": version,
        "open_label": open_label,
        "brier_model": b_model,
        "brier_baseline": b_base,
        "dir_hit": dir_hit,
        "close_ae": close_ae,
        "naive_close_ae": naive_close_ae,
        "in_close_interval": bool(in_close),
    }


def get_node_checks(code: str, trade_date: str, version: str | None = None) -> list[dict]:
    code = db.valid_code(code)
    with db.get_conn() as c:
        ensure_schema(c)
        if version:
            rows = c.execute(
                """SELECT * FROM forecast_node_checks
                   WHERE code=? AND trade_date=? AND version=? ORDER BY node_time ASC""",
                (code, trade_date, version),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT * FROM forecast_node_checks
                   WHERE code=? AND trade_date=? ORDER BY version ASC, node_time ASC""",
                (code, trade_date),
            ).fetchall()
    return [dict(r) for r in rows]


def interval_score(lower: float, upper: float, actual: float, alpha: float | None = None) -> float:
    """Chapter 13.3 proper Interval Score (lower is better; penalizes wide bands AND misses)."""
    a = alpha if alpha is not None else float(QUANTILE_CONFIG["alpha"])
    penalty = (2.0 / a) * max(lower - actual, 0.0) + (2.0 / a) * max(actual - upper, 0.0)
    return round((upper - lower) + penalty, 4)


def brier_score(probs: dict[str, float], actual_label: str) -> float:
    """Chapter 13.4 multi-class Brier Score over ('up', 'flat', 'down')."""
    total = 0.0
    for k in ("up", "flat", "down"):
        y = 1.0 if actual_label == k else 0.0
        p = float(probs.get(k, 0.0))
        total += (p - y) ** 2
    return round(total, 6)


def _summarize_node_rows(rows: list[dict], label: str) -> dict:
    if not rows:
        return {
            "label": label,
            "count": 0,
            "mae": None,
            "rmse": None,
            "mape_pct": None,
            "baseline_mae": None,
            "skill": None,
            "coverage_pct": None,
            "avg_width": None,
            "interval_score": None,
            "hit_05pct_rate": None,
            "hit_025atr_rate": None,
        }
    aes = [float(r["abs_error"]) for r in rows]
    sq_errs = [float(r["error"]) ** 2 for r in rows]
    res = [float(r["rel_error_pct"]) for r in rows]
    base_aes = [abs(float(r["actual_price"]) - float(r["naive_price"])) for r in rows]
    widths = [float(r["upper_bound"]) - float(r["lower_bound"]) for r in rows]
    iscores = [interval_score(float(r["lower_bound"]), float(r["upper_bound"]), float(r["actual_price"])) for r in rows]
    mae = fmean(aes)
    base_mae = fmean(base_aes)
    skill = round(1.0 - mae / base_mae, 4) if base_mae > 1e-9 else None
    return {
        "label": label,
        "count": len(rows),
        "mae": round(mae, 4),
        "rmse": round(sqrt(fmean(sq_errs)), 4),
        "mape_pct": round(fmean(res), 3),
        "baseline_mae": round(base_mae, 4),
        "skill": skill,
        "coverage_pct": round(100.0 * sum(r["in_interval"] for r in rows) / len(rows), 1),
        "avg_width": round(fmean(widths), 4),
        "interval_score": round(fmean(iscores), 4),
        "hit_05pct_rate": round(100.0 * sum(r["hit_05pct"] for r in rows) / len(rows), 1),
        "hit_025atr_rate": round(100.0 * sum(r["hit_025atr"] for r in rows) / len(rows), 1),
    }


def evaluate_accuracy(code: str | None = None, version: str | None = None, *, run_mode: str = "live_official") -> dict:
    """Evaluate verified official node checks (excludes unverified, known-excluded, and backfill)."""
    with db.get_conn() as c:
        ensure_schema(c)
        q = "SELECT * FROM forecast_node_checks WHERE excluded_known=0 AND status='verified' AND run_mode=?"
        args: list = [run_mode]
        if code:
            q += " AND code=?"
            args.append(db.valid_code(code))
        if version:
            q += " AND version=?"
            args.append(version)
        rows = [dict(r) for r in c.execute(q, args).fetchall()]
    res = _summarize_node_rows(rows, f"{version or 'ALL'} 示意路径核验（{run_mode}）")
    res["note"] = "仅统计有效官方节点（已排除演示/零价/过期/已知开盘及历史补算）；示意轨迹核验不代表分钟模型成绩"
    return res


def evaluate_accuracy_breakdown(code: str | None = None) -> dict:
    """Section 6: Strictly separated statistics per version, daily OHLC/Brier, and backfill."""
    with db.get_conn() as c:
        ensure_schema(c)
        where = " WHERE code=?" if code else ""
        args = [db.valid_code(code)] if code else []
        n_rows = [dict(r) for r in c.execute(f"SELECT * FROM forecast_node_checks{where}", args).fetchall()]
        d_rows = [dict(r) for r in c.execute(f"SELECT * FROM forecast_daily_outcomes{where}", args).fetchall()]

    def filt_nodes(ver, mode="live_official"):
        return [r for r in n_rows if r["version"] == ver and r["run_mode"] == mode and r["status"] == "verified" and not r["excluded_known"]]

    def summarize_daily(ver, mode="live_official"):
        sub = [r for r in d_rows if r["version"] == ver and r["run_mode"] == mode]
        if not sub:
            return {"count": 0, "brier_model": None, "brier_baseline": None, "dir_hit_pct": None, "close_mae": None, "naive_close_mae": None, "close_skill": None, "close_coverage_pct": None}
        bm = [r["brier_model"] for r in sub if r["brier_model"] is not None]
        bb = [r["brier_baseline"] for r in sub if r["brier_baseline"] is not None]
        dh = [r["dir_hit"] for r in sub if r["dir_hit"] is not None]
        c_mae = fmean(r["close_ae"] for r in sub)
        n_mae = fmean(r["naive_close_ae"] for r in sub)
        return {
            "count": len(sub),
            "brier_model": round(fmean(bm), 4) if bm else None,
            "brier_baseline": round(fmean(bb), 4) if bb else None,
            "dir_hit_pct": round(100.0 * fmean(dh), 1) if dh else None,
            "close_mae": round(c_mae, 4),
            "naive_close_mae": round(n_mae, 4),
            "close_skill": round(1.0 - c_mae / n_mae, 4) if n_mae > 1e-9 else None,
            "close_coverage_pct": round(100.0 * fmean(r["in_close_interval"] for r in sub), 1),
        }

    return {
        "daily_v0": summarize_daily("V0", "live_official"),
        "daily_v1": summarize_daily("V1", "live_official"),
        "illustrative_nodes_v0": _summarize_node_rows(filt_nodes("V0", "live_official"), "V0 盘前示意轨迹（不混算）"),
        "illustrative_nodes_v1": _summarize_node_rows(filt_nodes("V1", "live_official"), "V1 竞价后示意轨迹（已排除09:30）"),
        "illustrative_nodes_v2": _summarize_node_rows(filt_nodes("V2", "live_official"), "V2 午盘观察路径（仅午后节点）"),
        "backfill_nodes": _summarize_node_rows([r for r in n_rows if r["run_mode"] == "backfill" and r["status"] == "verified" and not r["excluded_known"]], "历史补算/回放（独立统计）"),
        "unverified_node_count": sum(1 for r in n_rows if r["status"] == "unverified"),
        "minute_model_future": {"count": 0, "status": "pending_data", "note": "待本地分钟库满 30-60 有效高完整度交易日后训练"},
    }


def gap_stress_test(buy_price: float, shares: int, cfg: dict | None = None) -> list[dict]:
    """Chapter 14.5 T+1 overnight gap stress scenarios (-1% / -3% / -5% / -10%)."""
    if not buy_price or buy_price <= 0 or not shares or shares <= 0:
        return []
    cfg = cfg or db.get_settings()["account"]
    buy_gross = ledger.cents(buy_price) * shares
    buy_fee = ledger.fee(buy_gross, False, cfg)
    buy_cost = buy_gross + buy_fee
    out = []
    for label, pct in GAP_STRESS_SCENARIOS:
        px = round(buy_price * (1.0 + pct), 2)
        sell_gross = ledger.cents(px) * shares
        sell_fee = ledger.fee(sell_gross, True, cfg)
        net_loss = round((buy_cost - (sell_gross - sell_fee)) / 100.0, 2)
        out.append(
            {
                "scenario": label,
                "price": px,
                "net_loss": net_loss,
                "exceeds_budget": net_loss > float(cfg.get("max_risk_yuan") or 80.0),
            }
        )
    return out


def export_sanitized_analysis(code: str, trade_date: str) -> dict:
    """Chapter 24 zero-secret Markdown & JSON export for external AI review (no credentials)."""
    code = db.valid_code(code)
    versions = get_versions(code, trade_date)
    checks = get_node_checks(code, trade_date)
    breakdown = evaluate_accuracy_breakdown(code=code)
    payload = {
        "code": code,
        "trade_date": trade_date,
        "config_version": MODEL_CONFIG_VERSION,
        "versions": versions,
        "node_checks": checks,
        "accuracy_breakdown": breakdown,
        "redacted": True,
    }
    lines = [
        f"# {code} 走势推演与核验资料（{trade_date} · 脱敏）",
        f"- 模型配置版本：`{MODEL_CONFIG_VERSION}`",
        f"- 已冻结版本：{', '.join(sorted(versions.keys())) or '无'}",
    ]
    for vk in ("V0", "V1", "V2"):
        v = versions.get(vk)
        if not v:
            continue
        st = v.get("structure") or {}
        sc = v.get("scenarios") or {}
        lines.append(f"\n## {vk}（{v.get('trajectory_kind')} · {v.get('run_mode', 'live_official')}）")
        lines.append(f"- 支撑带：{st.get('support_band')} ｜ 中枢：{st.get('pivot')} ｜ 压力带：{st.get('resistance_band')}")
        lines.append(f"- 当前剧本：{sc.get('active')} / 阶段：{sc.get('confirmation_stage')}（{sc.get('active_reason')}）")
        sim = v.get("similarity") or {}
        if sim:
            lines.append(f"- 相似样本可信度：{sim.get('credibility')}（{sim.get('credibility_note')}）")
    return {"json": payload, "markdown": "\n".join(lines)}
