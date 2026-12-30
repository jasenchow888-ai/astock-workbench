"""Immutable V0/V1/V2 trajectory engine, 3-scenario branching, 10-node verification,
Naive Baseline evaluation (MAE/RMSE/MAPE/Skill/IntervalScore/Brier), T+1 gap stress test,
and zero-secret analysis export (Chapters 10, 11, 12, 13, 14.5, 24).
"""

import json
from math import sqrt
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
        PRIMARY KEY (code, trade_date, version)
    )""",
    """CREATE TABLE IF NOT EXISTS forecast_node_checks (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        version TEXT NOT NULL,
        node_time TEXT NOT NULL,
        pred_price REAL NOT NULL,
        actual_price REAL NOT NULL,
        lower_bound REAL NOT NULL,
        upper_bound REAL NOT NULL,
        naive_price REAL NOT NULL,
        atr20 REAL NOT NULL,
        source_time TEXT NOT NULL,
        error REAL NOT NULL,
        abs_error REAL NOT NULL,
        rel_error_pct REAL NOT NULL,
        atr_error REAL NOT NULL,
        in_interval INTEGER NOT NULL,
        hit_05pct INTEGER NOT NULL,
        hit_025atr INTEGER NOT NULL,
        scenario TEXT NOT NULL DEFAULT '',
        excluded_known INTEGER NOT NULL DEFAULT 0,
        checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (code, trade_date, version, node_time)
    )""",
)


def ensure_schema(conn=None):
    if conn is not None:
        for sql in _SCHEMA_SQL:
            conn.execute(sql)
        return
    with db.get_conn() as c:
        for sql in _SCHEMA_SQL:
            c.execute(sql)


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


def build_linear_trajectory(start_price: float, end_price: float, lower_day: float, upper_day: float, start_hhmm: str = "09:30") -> list[dict]:
    """Chapter 10.1 daily linear baseline illustrative trajectory across the 10 fixed nodes."""
    start_elapsed = elapsed_trading_minutes(start_hhmm)
    total_rem = max(1, STRUCTURE_CONFIG["total_trading_minutes"] - start_elapsed)
    pts = []
    for node in VERIFICATION_NODES:
        el = elapsed_trading_minutes(node)
        if el < start_elapsed:
            continue
        frac = (el - start_elapsed) / total_rem
        pred = round(start_price + (end_price - start_price) * frac, 2)
        # Expanding uncertainty band from start to full day range
        half_lo = (start_price - lower_day) * (0.35 + 0.65 * sqrt(max(frac, 0.05)))
        half_hi = (upper_day - start_price) * (0.35 + 0.65 * sqrt(max(frac, 0.05)))
        lo = round(min(pred, start_price - max(0.0, half_lo)), 2)
        hi = round(max(pred, start_price + max(0.0, half_hi)), 2)
        pts.append({"time": node, "pred": pred, "low": lo, "high": hi, "frac": round(frac, 4)})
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
            return {"low": round(fallback_low, 2), "high": round(fallback_high, 2), "sources": ["ATR参考"]}
        anchor = items[0][0]
        grp = [x for x in items if abs(x[0] - anchor) <= tol]
        return {
            "low": round(min(x[0] for x in grp), 2),
            "high": round(max(x[0] for x in grp), 2),
            "sources": list(dict.fromkeys(x[1] for x in grp))[:4],
        }

    sup_band = cluster_nearest(supports, c - 0.8 * atr, c - 0.4 * atr)
    res_band = cluster_nearest(resists, c + 0.4 * atr, c + 0.8 * atr)
    pivot = round((sup_band["high"] + res_band["low"]) / 2.0, 2)
    return {
        "support_band": sup_band,
        "pivot": pivot,
        "resistance_band": res_band,
        "atr20": round(atr, 4),
        "note": "支撑/压力带按 0.15×ATR 聚类，仅作参考结构，不保证反转",
    }


def build_scenarios(structure: dict, ref_close: float, *, actual_open: float | None = None, current_price: float | None = None, vwap: float | None = None, market_level: str = "unknown") -> dict:
    """Chapter 10.3–10.5 three branching intraday scenarios + wait-confirm state."""
    sup_lo = structure["support_band"]["low"]
    sup_hi = structure["support_band"]["high"]
    res_lo = structure["resistance_band"]["low"]
    res_hi = structure["resistance_band"]["high"]
    void_high = round(ref_close * (1.0 + STRUCTURE_CONFIG["high_open_void_pct"] / 100.0), 2)

    high_open_void = actual_open is not None and actual_open > void_high
    active = "WAIT_CONFIRM"
    active_reason = "盘前待开盘验证"
    if high_open_void:
        active = "SCENARIO_C"
        active_reason = f"实际开盘 {actual_open:.2f} 高开超 3%（>{void_high:.2f}），低吸剧本 B 自动作废"
    elif market_level == "red":
        active = "SCENARIO_C"
        active_reason = "大盘红灯，新开仓剧本受限，仅防守观察"
    elif current_price is not None:
        if current_price < sup_lo:
            active = "SCENARIO_C"
            active_reason = f"现价 {current_price:.2f} 跌破下方防守区 {sup_lo:.2f}"
        elif vwap and current_price >= vwap and current_price >= res_lo:
            active = "SCENARIO_A"
            active_reason = f"现价 {current_price:.2f} 站稳均价 {vwap:.2f} 并逼近/突破压力区 {res_lo:.2f}"
        elif sup_lo <= current_price <= sup_hi:
            active = "SCENARIO_B"
            active_reason = f"现价 {current_price:.2f} 进入回踩支撑带 {sup_lo:.2f}-{sup_hi:.2f}，等待企稳确认"
        else:
            active = "WAIT_CONFIRM"
            active_reason = f"现价 {current_price:.2f} 处于中枢震荡区，等待明确信号"

    return {
        "active": active,
        "active_reason": active_reason,
        "high_open_void": high_open_void,
        "void_high_open_price": void_high,
        "branches": {
            "SCENARIO_A": {
                "name": "剧本 A · 强势走势",
                "status": "active" if active == "SCENARIO_A" else "standby",
                "condition": f"站稳分时均价 VWAP 上方，放量冲击压力带 {res_lo:.2f}–{res_hi:.2f}",
                "action": "持仓可看高一线保护利润；未买不盲目追高",
            },
            "SCENARIO_B": {
                "name": "剧本 B · 回踩企稳",
                "status": "voided" if high_open_void else ("active" if active == "SCENARIO_B" else "standby"),
                "condition": f"回踩支撑带 {sup_lo:.2f}–{sup_hi:.2f} 不破、缩量企稳并收回均价",
                "action": "高开>3%自动作废；须等企稳且大盘/盈亏比/公告全通过才可参考",
            },
            "SCENARIO_C": {
                "name": "剧本 C · 走弱或作废",
                "status": "active" if active == "SCENARIO_C" else "standby",
                "condition": f"高开超 3%（>{void_high:.2f}）冲高回落、跌破支撑 {sup_lo:.2f} 或大盘转红",
                "action": "新买点作废；已有持仓按原硬止损与尾盘软止损纪律执行，绝不放宽硬止损",
            },
        },
        "note": "剧本仅表示条件匹配状态，未经历史分钟校准前不作为概率",
    }


def _save_immutable_version(code: str, trade_date: str, version: str, data_cutoff: str, naive_baseline: float, trajectory_kind: str, body: dict, created_at: str) -> dict:
    """Persist immutable V0/V1/V2 forecast version via INSERT OR IGNORE (never overwrites)."""
    code = db.valid_code(code)
    cfg = config_snapshot()
    body = dict(body, version=version, config_version=cfg["version"], config_fingerprint=cfg["fingerprint"], created_at=created_at)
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
               (code, trade_date, version, config_version, config_fingerprint, created_at, data_cutoff, naive_baseline, trajectory_kind, body_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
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
            ),
        )
    return body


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
    market_level: str = "unknown",
    sector_rs: float | None = None,
    rr_ratio: float | None = None,
    ann_clean: bool | None = None,
    executable: bool = False,
) -> dict:
    """Generate immutable V0 pre-market forecast using only bars strictly before trade_date."""
    code = db.valid_code(code)
    prior = [b for b in bars if str(b.get("date", "")) < trade_date]
    if not prior:
        raise ValueError("缺少交易日之前的历史日线，无法生成 V0")
    feat = sim_mod.extract_feature_vector(prior)
    if not feat:
        raise ValueError("历史日线不足 65 根，无法生成 V0")
    sim_res = sim_mod.match_similar_history(feat, samples)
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
    body = {
        "code": code,
        "trade_date": trade_date,
        "ref_close": feat["close"],
        "atr20": feat["atr20"],
        "naive_baseline": feat["close"],
        "trajectory_kind": "daily_linear_baseline",
        "trajectory_note": "基于日线相似分布生成的示意性线性参考轨迹，非分钟级精准预测模型",
        "similarity": sim_res,
        "structure": structure,
        "scenarios": scenarios,
        "research_score": score,
        "trajectory": traj,
    }
    return _save_immutable_version(code, trade_date, "V0", feat["date"], feat["close"], "daily_linear_baseline", body, created_at)


def generate_v1(
    code: str,
    trade_date: str,
    actual_open: float,
    bars: list[dict],
    samples: list[dict],
    *,
    created_at: str,
    market_level: str = "unknown",
) -> dict:
    """Generate immutable V1 (09:25 post-auction) forecast anchored on real actual_open.

    Never overwrites V0; never shifts historical support/hard-stop mechanically;
    excludes known 09:30 open from V1 accuracy scoring.
    """
    if not actual_open or actual_open <= 0:
        raise ValueError("集合竞价开盘价无效，暂缓生成 V1")
    code = db.valid_code(code)
    prior = [b for b in bars if str(b.get("date", "")) < trade_date]
    feat = sim_mod.extract_feature_vector(prior)
    if not feat:
        raise ValueError("历史日线不足，无法生成 V1")
    sim_res = sim_mod.match_similar_history(feat, samples, actual_open=float(actual_open))
    pd = sim_res["price_distribution"]
    # Keep historical structure unshifted (Chapter 11.2 rule)
    structure = build_price_structure(prior, feat["indicators"])
    scenarios = build_scenarios(structure, feat["close"], actual_open=float(actual_open), market_level=market_level)
    c_pred = pd["close"]["p50"]
    traj = build_linear_trajectory(float(actual_open), c_pred, pd["low"]["p10"], pd["high"]["p90"], start_hhmm="09:30")
    actual_gap_atr = round((float(actual_open) - feat["close"]) / feat["atr20"], 4)
    body = {
        "code": code,
        "trade_date": trade_date,
        "ref_close": feat["close"],
        "actual_open": round(float(actual_open), 2),
        "actual_gap_atr": actual_gap_atr,
        "atr20": feat["atr20"],
        "naive_baseline": round(float(actual_open), 2),
        "excluded_nodes": ["09:30"],
        "trajectory_kind": "daily_linear_baseline_v1",
        "trajectory_note": "09:25 竞价后以真实开盘价重新匹配历史跳空样本；已知 09:30 开盘价不计入 V1 预测命中率",
        "similarity": sim_res,
        "structure": structure,
        "scenarios": scenarios,
        "trajectory": traj,
    }
    return _save_immutable_version(code, trade_date, "V1", trade_date + " 09:25:00", float(actual_open), "daily_linear_baseline_v1", body, created_at)


def generate_v2(
    code: str,
    trade_date: str,
    midday_price: float,
    morning_high: float,
    morning_low: float,
    morning_vwap: float | None,
    *,
    created_at: str,
    market_level: str = "unknown",
) -> dict:
    """Generate immutable V2 (11:30 midday) observation revision anchored on midday_price."""
    if not midday_price or midday_price <= 0:
        raise ValueError("11:30 午盘价格无效，暂缓生成 V2")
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
        "trajectory_note": "无历史分钟库前以 11:30 价格为朴素基准、连接 V1 参考收盘价，仅作午后观察路径",
        "structure": structure,
        "scenarios": scenarios,
        "trajectory": traj,
    }
    return _save_immutable_version(code, trade_date, "V2", trade_date + " 11:30:00", float(midday_price), "midday_illustrative_path", body, created_at)


def record_node_check(
    code: str,
    trade_date: str,
    version: str,
    node_time: str,
    actual_price: float,
    source_time: str,
    *,
    scenario: str = "",
) -> dict | None:
    """Record immutable verification at one of the 10 fixed intraday nodes (Chapter 12)."""
    if node_time not in VERIFICATION_NODES:
        raise ValueError(f"核验节点 {node_time} 不在固定 10 节点列表中")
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
    act = float(actual_price)
    atr = float(vdata.get("atr20") or 1.0)
    naive = float(vdata.get("naive_baseline") or pred)
    err = round(act - pred, 4)
    ae = round(abs(err), 4)
    re_pct = round((ae / act) * 100.0, 4) if act > 0 else 0.0
    atr_err = round(ae / atr, 4) if atr > 0 else 0.0
    in_int = 1 if lo <= act <= hi else 0
    hit_05 = 1 if re_pct <= float(HIT_THRESHOLDS["rel_error_pct"]) else 0
    hit_atr = 1 if atr_err <= float(HIT_THRESHOLDS["atr_error_ratio"]) else 0
    excluded = 1 if node_time in (vdata.get("excluded_nodes") or []) else 0

    with db.get_conn() as c:
        ensure_schema(c)
        c.execute(
            """INSERT OR IGNORE INTO forecast_node_checks
               (code, trade_date, version, node_time, pred_price, actual_price, lower_bound, upper_bound,
                naive_price, atr20, source_time, error, abs_error, rel_error_pct, atr_error,
                in_interval, hit_05pct, hit_025atr, scenario, excluded_known)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                code, trade_date, version, node_time, pred, act, lo, hi,
                naive, atr, str(source_time), err, ae, re_pct, atr_err,
                in_int, hit_05, hit_atr, scenario, excluded,
            ),
        )
    return {
        "code": code,
        "trade_date": trade_date,
        "version": version,
        "node_time": node_time,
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


def evaluate_accuracy(code: str | None = None, version: str | None = None) -> dict:
    """Chapter 13 evaluation against Naive Baseline (MAE/RMSE/MAPE/Skill/Coverage/IntervalScore)."""
    with db.get_conn() as c:
        ensure_schema(c)
        q = "SELECT * FROM forecast_node_checks WHERE excluded_known=0"
        args = []
        if code:
            q += " AND code=?"
            args.append(db.valid_code(code))
        if version:
            q += " AND version=?"
            args.append(version)
        rows = [dict(r) for r in c.execute(q, args).fetchall()]
    if not rows:
        return {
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
            "note": "尚无有效节点核验记录（已知开盘/午盘节点已自动排除）",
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
        "note": "Skill > 0 表示误差低于“假设价格不变”的朴素基准；模拟路径核验不代表分钟模型成绩",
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
    acc = evaluate_accuracy(code=code)
    payload = {
        "code": code,
        "trade_date": trade_date,
        "config_version": MODEL_CONFIG_VERSION,
        "versions": versions,
        "node_checks": checks,
        "accuracy_vs_baseline": acc,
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
        lines.append(f"\n## {vk}（{v.get('trajectory_kind')}）")
        lines.append(f"- 支撑带：{st.get('support_band')} ｜ 中枢：{st.get('pivot')} ｜ 压力带：{st.get('resistance_band')}")
        lines.append(f"- 当前剧本：{sc.get('active')}（{sc.get('active_reason')}）")
        sim = v.get("similarity") or {}
        if sim:
            lines.append(f"- 相似样本可信度：{sim.get('credibility')}（{sim.get('credibility_note')}）")
    if acc["count"]:
        lines.append(f"\n## 节点核验统计（共 {acc['count']} 节点）")
        lines.append(f"- MAE: {acc['mae']} ｜ 朴素基准 MAE: {acc['baseline_mae']} ｜ Skill: {acc['skill']}")
        lines.append(f"- 区间覆盖率: {acc['coverage_pct']}% ｜ 平均宽度: {acc['avg_width']} ｜ IntervalScore: {acc['interval_score']}")
    return {"json": payload, "markdown": "\n".join(lines)}
