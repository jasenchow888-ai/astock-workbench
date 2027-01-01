"""P0-1/2/3: V1 5-day-low pullback research variant, strict point-in-time validation,
layered final audit, and end-to-end persistent 6-stage signal state machine + dispatch.

Strictly research/observation overlay — NEVER replaces official V1/V2.1/VCP/RPS,
never relaxes hard-stop protection, T+1 rules, cash/position budgets, or red-light formal gates.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import uuid
from typing import Any

from . import db, rolling_forecast

V1_5D_RESEARCH_ID = "v1_5d_low_research"
BJ_TZ = dt.timezone(dt.timedelta(hours=8))

DEFAULT_V1_5D_PARAMS: dict[str, Any] = {
    "max_price": 45.0,
    "min_amt20_yi": 1.0,
    "exclude_broken_l5": True,
    "d5_min_pct": 0.0,       # P >= L5 (not broken)
    "d5_max_pct": 3.5,       # within +3.5% above prior 5-completed-day low
    "ma_up_mode": "any",     # 'any' (MA5/10/20 >=1 rising) | 'ma20' | 'ma10' | 'ma5' | 'off'
    "atrp_max_pct": 8.0,
    "rsi_min": 25.0,
    "rsi_max": 75.0,
    "enable_vol_shrink_filter": False,  # soft/optional per PHASE1 evidence
    "vol_ratio_max": 0.85,
    "min_space_to_high60_pct": 4.0,
    "max_ma20_bias_pct": 12.0,
    "require_ocf_positive": False,
    "require_deduct_positive": False,
}

SIGNAL_STAGES: tuple[dict[str, Any], ...] = (
    {"id": "approaching", "label": "接近条件", "rank": 10},
    {"id": "pullback", "label": "回踩支撑区", "rank": 20},
    {"id": "stabilizing", "label": "连续确认/企稳", "rank": 30},
    {"id": "condition_met_obs", "label": "条件满足观察", "rank": 40},
    {"id": "breakout_retest", "label": "突破/回踩确认", "rank": 50},
    {"id": "voided", "label": "条件作废", "rank": 90},
)
STAGE_MAP = {s["id"]: s for s in SIGNAL_STAGES}


def ensure_state_schema(conn=None) -> None:
    """Additive table for persistent V1-research 6-stage signal states (zero impact on storage VERSION)."""
    sql = """
    CREATE TABLE IF NOT EXISTS v1_research_signal_states (
        trade_date TEXT NOT NULL,
        code TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'dynamic',
        last_stage TEXT NOT NULL DEFAULT '',
        last_rank INTEGER NOT NULL DEFAULT 0,
        cycle_id INTEGER NOT NULL DEFAULT 1,
        last_price REAL,
        formal_allowed INTEGER NOT NULL DEFAULT 0,
        evidence_json TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (trade_date, code, source)
    )
    """
    if conn is not None:
        conn.execute(sql)
        return
    with db.get_conn() as c:
        c.execute(sql)


def get_persisted_state(trade_date: str, code: str, source: str = "dynamic") -> dict[str, Any] | None:
    ensure_state_schema()
    with db.get_conn() as c:
        row = c.execute(
            """SELECT trade_date, code, source, last_stage, last_rank, cycle_id,
                      last_price, formal_allowed, evidence_json, updated_at
               FROM v1_research_signal_states WHERE trade_date=? AND code=? AND source=?""",
            (trade_date, code, source),
        ).fetchone()
        return dict(row) if row else None


def save_persisted_state(
    trade_date: str,
    code: str,
    source: str,
    *,
    stage: str,
    rank: int,
    cycle_id: int,
    price: float | None,
    formal_allowed: bool,
    evidence: list[str],
    updated_at: str,
) -> None:
    ensure_state_schema()
    with db.get_conn() as c:
        c.execute(
            """INSERT OR REPLACE INTO v1_research_signal_states
               (trade_date, code, source, last_stage, last_rank, cycle_id,
                last_price, formal_allowed, evidence_json, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                trade_date, code, source, stage, int(rank), int(cycle_id),
                price, 1 if formal_allowed else 0,
                json.dumps(evidence, ensure_ascii=False), updated_at,
            ),
        )


def _finite_pos(val: Any) -> float | None:
    try:
        x = float(val)
        return x if math.isfinite(x) and x > 0 else None
    except (TypeError, ValueError):
        return None


def parse_quote_point_in_time(
    today_quote: dict | None,
    *,
    now_bj: dt.datetime | None = None,
    max_age_sec: float = 180.0,
) -> dict[str, Any]:
    """P0-2: Normalize Tencent (YYYYMMDDHHMMSS), ISO (YYYY-MM-DD HH:MM:SS), and date+HH:MM:SS quote timestamps.

    Explicitly rejects demo data (`is_demo=True`), malformed timestamps, cross-day quotes, and stale quotes.
    """
    if not today_quote or not isinstance(today_quote, dict):
        return {"present": False, "valid": False, "is_demo": False, "fresh": False, "reason": "未提供实时报价"}
    if today_quote.get("is_demo"):
        return {"present": True, "valid": False, "is_demo": True, "fresh": False, "reason": "拒绝演示数据参与实时研判"}

    raw_time = str(today_quote.get("time") or "").strip()
    raw_date = str(today_quote.get("date") or "").strip()[:10]
    parsed_dt: dt.datetime | None = None
    norm_date = ""
    norm_time = ""

    # Format 1: Tencent compact 14-digit YYYYMMDDHHMMSS (e.g. "20261230101500")
    m14 = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", raw_time)
    if m14:
        y, mo, d, hh, mm, ss = (int(x) for x in m14.groups())
        try:
            parsed_dt = dt.datetime(y, mo, d, hh, mm, ss, tzinfo=BJ_TZ)
            norm_date = f"{y:04d}-{mo:02d}-{d:02d}"
            norm_time = f"{hh:02d}:{mm:02d}:{ss:02d}"
        except ValueError:
            parsed_dt = None

    # Format 2: ISO datetime "YYYY-MM-DD HH:MM:SS" or "YYYY-MM-DDTHH:MM:SS"
    if parsed_dt is None:
        m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)", raw_time)
        if m_iso:
            norm_date = m_iso.group(1)
            t_part = m_iso.group(2)
            if len(t_part) == 5:
                t_part += ":00"
            norm_time = t_part
            try:
                parsed_dt = dt.datetime.fromisoformat(f"{norm_date}T{norm_time}+08:00")
            except ValueError:
                parsed_dt = None

    # Format 3: separate date="YYYY-MM-DD" + time="HH:MM:SS" (or "HH:MM")
    if parsed_dt is None and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        norm_date = raw_date
        if re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", raw_time):
            norm_time = raw_time if len(raw_time) == 8 else raw_time + ":00"
            try:
                parsed_dt = dt.datetime.fromisoformat(f"{norm_date}T{norm_time}+08:00")
            except ValueError:
                parsed_dt = None

    if parsed_dt is None:
        return {
            "present": True, "valid": False, "is_demo": False, "fresh": False,
            "quote_date": norm_date, "quote_time": norm_time, "quote_dt": None, "age_sec": None,
            "reason": f"实时报价时间格式无效({raw_date} {raw_time})".strip(),
        }

    age_sec: float | None = None
    fresh = True
    reason = ""
    if now_bj is not None:
        ref_now = now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)
        if norm_date != ref_now.date().isoformat():
            fresh = False
            reason = f"报价日期({norm_date})与当前交易日({ref_now.date().isoformat()})不一致"
        else:
            age_sec = round((ref_now - parsed_dt).total_seconds(), 2)
            if age_sec < -30.0:
                fresh = False
                reason = f"报价时间超前系统时间({age_sec}s)，拒判"
            elif age_sec > max_age_sec:
                fresh = False
                reason = f"报价已过期({age_sec:.0f}s > {max_age_sec:.0f}s)"

    return {
        "present": True,
        "valid": True,
        "is_demo": False,
        "fresh": fresh,
        "quote_date": norm_date,
        "quote_time": norm_time,
        "quote_dt": parsed_dt,
        "age_sec": age_sec,
        "reason": reason,
    }


def _compute_atr14(bars: list[dict]) -> float | None:
    if len(bars) < 15:
        return None
    trs = []
    for i in range(len(bars) - 14, len(bars)):
        h = _finite_pos(bars[i].get("high"))
        l = _finite_pos(bars[i].get("low"))
        pc = _finite_pos(bars[i - 1].get("close"))
        if h is None or l is None or pc is None:
            return None
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return round(sum(trs) / len(trs), 4) if trs else None


def _compute_rsi14(closes: list[float]) -> float | None:
    if len(closes) < 15:
        return None
    gains, losses = [], []
    for i in range(len(closes) - 14, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(0.0, d))
        losses.append(max(0.0, -d))
    ag = sum(gains) / 14.0
    al = sum(losses) / 14.0
    if al <= 1e-12:
        return 100.0 if ag > 0 else 50.0
    rs = ag / al
    return round(100.0 - 100.0 / (1.0 + rs), 2)


def compute_v1_5d_low_features(
    daily_bars: list[dict],
    *,
    today_quote: dict | None = None,
    m1_bars: list[dict] | None = None,
    historical_same_window_vol: float | None = None,
    orderbook: dict | None = None,
    sector_rs5: float | None = None,
    market_ret5: float | None = None,
    as_of_date: str | None = None,
    now_bj: dt.datetime | None = None,
    require_fresh_quote: bool = False,
    is_demo_daily: bool = False,
) -> dict[str, Any]:
    """Compute strictly point-in-time V1 5-day-low features with explicit units & missingness.

    P0-2 guarantees:
    - Normalizes Tencent 14-digit & ISO quote timestamps; rejects demo & stale quotes when required.
    - Explicitly excludes uncompleted same-day daily bars (bar_date >= quote_date or unconfirmed close).
    - L5(t) = min(L[t-5]..L[t-1]) strictly over prior 5 COMPLETED trading days; today_low shown separately.
    """
    if is_demo_daily:
        return {"ok": False, "reason": "拒绝演示日线数据参与实盘研判", "missing_fields": ["real_daily_history"]}

    q_meta = parse_quote_point_in_time(today_quote, now_bj=now_bj)
    if today_quote is not None:
        if q_meta["is_demo"]:
            return {"ok": False, "reason": q_meta["reason"], "quote_meta": q_meta, "missing_fields": ["real_quote"]}
        if require_fresh_quote and (not q_meta["valid"] or not q_meta["fresh"]):
            return {"ok": False, "reason": q_meta["reason"] or "实时报价无效或过期", "quote_meta": q_meta, "missing_fields": ["fresh_quote"]}

    missing: list[str] = []
    q_date = q_meta.get("quote_date") or ""
    # If intraday (now_bj before 15:05) and no q_date, still exclude today's uncompleted daily bar!
    exclude_from_date = q_date
    if not exclude_from_date and now_bj is not None:
        ref_now = now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)
        if (ref_now.hour, ref_now.minute) < (15, 5):
            exclude_from_date = ref_now.date().isoformat()

    clean: list[dict] = []
    for b in daily_bars or []:
        if b.get("is_demo") or b.get("confirmed_close") is False:
            continue
        d = str(b.get("date") or "")[:10]
        if not d:
            continue
        if as_of_date and d > as_of_date:
            continue
        if exclude_from_date and d >= exclude_from_date:
            continue
        c = _finite_pos(b.get("close"))
        h = _finite_pos(b.get("high"))
        l = _finite_pos(b.get("low"))
        o = _finite_pos(b.get("open"))
        if None in (c, h, l, o) or not (l <= min(o, c) <= max(o, c) <= h):
            continue
        clean.append({**b, "date": d, "open": o, "high": h, "low": l, "close": c})

    clean.sort(key=lambda x: x["date"])
    dedup: list[dict] = []
    for b in clean:
        if not dedup or dedup[-1]["date"] != b["date"]:
            dedup.append(b)
    clean = dedup

    if len(clean) < 23:
        return {
            "ok": False,
            "reason": f"已完成历史日线不足({len(clean)}/23根)",
            "completed_bar_count": len(clean),
            "quote_meta": q_meta,
            "missing_fields": ["daily_history"],
        }

    closes = [b["close"] for b in clean]
    lows = [b["low"] for b in clean]
    highs = [b["high"] for b in clean]
    vols = [float(b.get("volume") or 0.0) for b in clean]
    last_bar = clean[-1]
    last_date = last_bar["date"]

    use_live = q_meta["valid"] and (q_meta["fresh"] or not require_fresh_quote)
    live_px = _finite_pos((today_quote or {}).get("price")) if use_live else None
    ref_price = live_px if live_px is not None else last_bar["close"]
    price_basis = "intraday_quote" if live_px is not None else "completed_daily_close"
    data_as_of = (
        f"{q_meta['quote_date']} {q_meta['quote_time']}".strip()
        if live_px is not None
        else last_date
    )

    l5_window = lows[-5:] if live_px is not None else lows[-6:-1]
    l5_dates = [b["date"] for b in (clean[-5:] if live_px is not None else clean[-6:-1])]
    l5 = round(min(l5_window), 4)
    d5_pct = round((ref_price / l5 - 1.0) * 100.0, 4)
    broken_l5 = ref_price < l5 - 1e-9

    today_low = _finite_pos((today_quote or {}).get("low")) if use_live else None
    if today_low is None and m1_bars:
        m_lows = [
            _finite_pos(b.get("low"))
            for b in m1_bars
            if b.get("complete") in (1, True) and not b.get("is_demo")
            and (not q_date or not b.get("trade_date") or str(b.get("trade_date"))[:10] == q_date)
        ]
        m_lows = [x for x in m_lows if x is not None]
        if m_lows:
            today_low = min(m_lows)

    ma_vals: dict[str, float | None] = {}
    ma_slopes_3d: dict[str, float | None] = {}
    ma_bias_pct: dict[str, float | None] = {}
    ma_direction: dict[str, str] = {}
    for n in (5, 10, 20, 60):
        key = str(n)
        if len(closes) >= n:
            cur_ma = sum(closes[-n:]) / n
            ma_vals[key] = round(cur_ma, 4)
            ma_bias_pct[key] = round((ref_price / cur_ma - 1.0) * 100.0, 4)
            if len(closes) >= n + 3:
                prev_ma = sum(closes[-n - 3 : -3]) / n
                sl = round((cur_ma / prev_ma - 1.0) * 100.0, 5) if prev_ma > 0 else None
                ma_slopes_3d[key] = sl
                if sl is None:
                    ma_direction[key] = "unknown"
                elif sl > 0.02:
                    ma_direction[key] = "up"
                elif sl < -0.02:
                    ma_direction[key] = "down"
                else:
                    ma_direction[key] = "flat"
            else:
                ma_slopes_3d[key] = None
                ma_direction[key] = "unknown"
                missing.append(f"ma{n}_slope_3d")
        else:
            ma_vals[key] = None
            ma_slopes_3d[key] = None
            ma_bias_pct[key] = None
            ma_direction[key] = "unknown"
            missing.append(f"ma{n}")

    if all(ma_vals[k] is not None for k in ("5", "10", "20")):
        if ma_vals["5"] >= ma_vals["10"] >= ma_vals["20"]:
            ma_alignment = "bullish"
        elif ma_vals["5"] <= ma_vals["10"] <= ma_vals["20"]:
            ma_alignment = "bearish"
        else:
            ma_alignment = "mixed"
    else:
        ma_alignment = "unknown"

    high60_window = highs[-60:] if live_px is not None else highs[-61:-1]
    high60 = round(max(high60_window), 4) if high60_window else None
    space_to_high60_pct = (
        round((high60 / ref_price - 1.0) * 100.0, 4) if high60 and ref_price > 0 else None
    )

    atr14 = _compute_atr14(clean)
    atrp14_pct = round(atr14 / ref_price * 100.0, 4) if atr14 and ref_price > 0 else None
    rsi14 = _compute_rsi14(closes)

    daily_vol_ratio: float | None = None
    if len(vols) >= 21 and vols[-1] > 0:
        avg20_v = sum(vols[-21:-1]) / 20.0
        if avg20_v > 0:
            daily_vol_ratio = round(vols[-1] / avg20_v, 4)
    if daily_vol_ratio is None:
        missing.append("daily_vol_ratio")

    # Verified intraday VWAP strictly on same-day completed real 1m bars
    vwap_info = {"vwap": None, "status": "unknown", "reason": "缺少真实已完成分钟线"}
    completed_m1 = [
        b for b in (m1_bars or [])
        if b.get("complete") in (1, True) and not b.get("is_demo")
        and (not q_date or not b.get("trade_date") or str(b.get("trade_date"))[:10] == q_date)
    ]
    if completed_m1:
        vwap_info = rolling_forecast.compute_vwap_verified(completed_m1, volume_in_lots=False)
        if vwap_info.get("status") != "verified":
            v_try = rolling_forecast.compute_vwap_verified(completed_m1, volume_in_lots=True)
            if v_try.get("status") == "verified":
                vwap_info = v_try
    if vwap_info.get("status") != "verified":
        missing.append("intraday_vwap")

    same_window_vol_ratio: float | None = None
    if completed_m1 and historical_same_window_vol and historical_same_window_vol > 0:
        cur_m1_vol = sum(float(b.get("volume") or 0.0) for b in completed_m1)
        if cur_m1_vol > 0:
            same_window_vol_ratio = round(cur_m1_vol / float(historical_same_window_vol), 4)
    else:
        missing.append("same_window_vol_ratio")

    obi: float | None = None
    if orderbook:
        obi = rolling_forecast.compute_orderbook_imbalance(orderbook)
    if obi is None:
        missing.append("orderbook_obi")

    if sector_rs5 is None:
        missing.append("sector_rs5")
    if market_ret5 is None:
        missing.append("market_ret5")

    return {
        "ok": True,
        "completed_bar_count": len(clean),
        "completed_last_date": last_date,
        "data_as_of": data_as_of,
        "quote_date": q_date,
        "quote_meta": q_meta,
        "price_basis": price_basis,
        "ref_price": round(ref_price, 4),
        "prior_l5": l5,
        "prior_l5_dates": l5_dates,
        "today_low": today_low,
        "d5_pct": d5_pct,
        "broken_l5": broken_l5,
        "ma": ma_vals,
        "ma_slope_3d_pct": ma_slopes_3d,
        "ma_bias_pct": ma_bias_pct,
        "ma_direction": ma_direction,
        "ma_alignment": ma_alignment,
        "yellow_line_disambiguation": {
            "daily_ma20": ma_vals.get("20"),
            "intraday_vwap": vwap_info.get("vwap"),
            "intraday_vwap_status": vwap_info.get("status"),
            "note": "日K黄线为 MA20，分时图黄线为当日累计均价 VWAP，两者口径完全不同，已分别计算与验证",
        },
        "high60": high60,
        "space_to_high60_pct": space_to_high60_pct,
        "atr14": atr14,
        "atrp14_pct": atrp14_pct,
        "rsi14": rsi14,
        "daily_vol_ratio": daily_vol_ratio,
        "same_window_vol_ratio": same_window_vol_ratio,
        "intraday_vwap": vwap_info.get("vwap"),
        "intraday_vwap_status": vwap_info.get("status"),
        "obi": obi,
        "obi_caveat": "盘口挂单可随时撤单，仅作客观状态特征，不解释为确定买方意图",
        "sector_rs5": sector_rs5,
        "market_ret5": market_ret5,
        "missing_fields": sorted(set(missing)),
    }


def evaluate_v1_5d_low_funnel(
    code: str,
    name: str,
    features: dict[str, Any],
    *,
    params: dict[str, Any] | None = None,
    plan: dict[str, Any] | None = None,
    ann_clean: bool | None = None,
    fundamentals: dict[str, Any] | None = None,
    market_level: str = "unknown",
    is_st: bool = False,
    amt20_yi: float | None = None,
) -> dict[str, Any]:
    """P0-3: Layered judgment: Hard Exclusions -> Configurable Filters -> Research Score -> Independent Final Audit."""
    cfg = {**DEFAULT_V1_5D_PARAMS, **(params or {})}
    as_of = features.get("data_as_of") or features.get("completed_last_date") or "--"

    hard_exclusions: list[dict[str, Any]] = []
    if is_st or "ST" in str(name or "").upper() or "退" in str(name or ""):
        hard_exclusions.append({"key": "st_or_delist", "label": "ST/退市风险股", "reason": "硬排除：不可交易或高退市风险"})
    if not features.get("ok"):
        hard_exclusions.append({"key": "missing_history", "label": "历史日线不足或数据异常", "reason": features.get("reason", "数据缺失")})
    else:
        if features["ref_price"] > float(cfg["max_price"]):
            hard_exclusions.append({
                "key": "max_price",
                "label": "股价超上限",
                "reason": f"现价 {features['ref_price']:.2f} > {cfg['max_price']} 元",
            })
        if amt20_yi is None or amt20_yi < float(cfg["min_amt20_yi"]):
            hard_exclusions.append({
                "key": "liquidity",
                "label": "日均成交额不足或缺失",
                "reason": "20日均额缺失" if amt20_yi is None else f"20日均额 {amt20_yi:.2f}亿 < {cfg['min_amt20_yi']}亿",
            })
        if cfg.get("exclude_broken_l5", True) and features.get("broken_l5"):
            hard_exclusions.append({
                "key": "broken_l5",
                "label": "已跌破前5日低点",
                "reason": f"参考价 {features['ref_price']:.2f} < 前5完整交易日低点 {features['prior_l5']:.2f}（跌穿支撑不视作优质低吸）",
            })

    if hard_exclusions:
        return {
            "code": code,
            "name": name,
            "stage_passed": "excluded_hard",
            "hard_exclusions": hard_exclusions,
            "configurable_filters": [],
            "research_score": 0.0,
            "score_breakdown": {},
            "risk_final_audit": {
                "formal_executable": False,
                "formal_allowed": False,
                "observation_allowed": False,
                "layers": {"hard_ok": False},
                "reasons": [x["reason"] for x in hard_exclusions],
            },
        }

    filters: list[dict[str, Any]] = []
    d5 = features["d5_pct"]
    d5_ok = float(cfg["d5_min_pct"]) <= d5 <= float(cfg["d5_max_pct"])
    filters.append({
        "key": "d5_near_low",
        "label": "距前5完整交易日低点距离",
        "enabled": True,
        "value": d5,
        "unit": "%",
        "threshold": f"{cfg['d5_min_pct']}~{cfg['d5_max_pct']}%",
        "data_as_of": as_of,
        "passed": d5_ok,
        "reason": "" if d5_ok else f"距前5日低点 {d5:.2f}% 超出 [{cfg['d5_min_pct']}%, {cfg['d5_max_pct']}%]",
    })

    slopes = features.get("ma_slope_3d_pct") or {}
    ma_mode = str(cfg.get("ma_up_mode") or "any")
    if ma_mode != "off":
        if ma_mode == "any":
            s_vals = [slopes.get(k) for k in ("5", "10", "20") if slopes.get(k) is not None]
            ma_ok = any(x > 0 for x in s_vals)
            ma_val = max(s_vals) if s_vals else None
        else:
            k = ma_mode.replace("ma", "")
            ma_val = slopes.get(k)
            ma_ok = ma_val is not None and ma_val > 0
        filters.append({
            "key": "ma_slope_up",
            "label": f"均线3日斜率向上({ma_mode})",
            "enabled": True,
            "value": ma_val,
            "unit": "%",
            "threshold": "> 0%",
            "data_as_of": features["completed_last_date"],
            "passed": ma_ok,
            "reason": "" if ma_ok else f"均线3日斜率未向上（MA5={slopes.get('5')}, MA10={slopes.get('10')}, MA20={slopes.get('20')}）",
        })

    atrp = features.get("atrp14_pct")
    atrp_ok = atrp is not None and atrp <= float(cfg["atrp_max_pct"])
    filters.append({
        "key": "atrp_cap",
        "label": "ATR相对波幅(ATRP14)",
        "enabled": True,
        "value": atrp,
        "unit": "%",
        "threshold": f"<= {cfg['atrp_max_pct']}%",
        "data_as_of": features["completed_last_date"],
        "passed": atrp_ok,
        "reason": "" if atrp_ok else ("ATRP14缺失" if atrp is None else f"ATRP14 {atrp:.2f}% > {cfg['atrp_max_pct']}%"),
    })

    if cfg.get("enable_vol_shrink_filter"):
        vr = features.get("daily_vol_ratio")
        vr_ok = vr is not None and vr <= float(cfg["vol_ratio_max"])
        filters.append({
            "key": "vol_shrink",
            "label": "缩量条件（可选研究项，非已证实规律）",
            "enabled": True,
            "value": vr,
            "unit": "倍",
            "threshold": f"<= {cfg['vol_ratio_max']}",
            "data_as_of": features["completed_last_date"],
            "passed": vr_ok,
            "reason": "" if vr_ok else ("量比缺失" if vr is None else f"量比 {vr:.2f} > {cfg['vol_ratio_max']}"),
        })

    filters_passed = all(f["passed"] for f in filters if f["enabled"])

    score_bd: dict[str, float] = {}
    score_bd["near_l5"] = round(max(0.0, 30.0 - max(0.0, d5) * 6.0), 1) if not features["broken_l5"] else 0.0
    pos_slopes = sum(1 for k in ("5", "10", "20") if (slopes.get(k) or -1) > 0)
    score_bd["ma_trend"] = round(pos_slopes * 8.0 + (6.0 if features["ma_alignment"] == "bullish" else 0.0), 1)
    sp = features.get("space_to_high60_pct")
    score_bd["overhead_space"] = round(min(20.0, max(0.0, (sp or 0.0) * 1.5)), 1)
    rsi = features.get("rsi14")
    score_bd["rsi_balance"] = 12.0 if (rsi is not None and 35 <= rsi <= 60) else (6.0 if rsi is not None and 25 <= rsi <= 70 else 0.0)
    srs = features.get("sector_rs5")
    score_bd["sector_rs"] = round(min(8.0, max(0.0, 4.0 + (srs or 0.0))), 1) if srs is not None else 0.0
    total_score = round(min(100.0, sum(score_bd.values())), 1)

    # Layer 4: Independent layered final audit (fundamentals, announcements, liquidity, freshness, market, plan/cash risk)
    fund = fundamentals or {}
    layers = {
        "pattern_ok": filters_passed,
        "quote_fresh_ok": (not features.get("quote_meta", {}).get("present")) or bool(features.get("quote_meta", {}).get("fresh")),
        "market_formal_ok": market_level in ("green", "yellow"),
        "fundamentals_ok": True,
        "announcements_ok": ann_clean is True,
        "liquidity_ok": amt20_yi is not None and amt20_yi >= float(cfg["min_amt20_yi"]),
        "plan_risk_ok": False,
    }
    risk_reasons: list[str] = []
    if not layers["quote_fresh_ok"]:
        risk_reasons.append(features.get("quote_meta", {}).get("reason") or "实时行情过期或无效")
    if market_level == "red":
        risk_reasons.append("大盘红灯：正式入场受限，仅允许逆势观察（不占正式额度与资金）")
    elif market_level not in ("green", "yellow"):
        risk_reasons.append("大盘指数状态未确认：暂停正式入场")
    if cfg.get("require_ocf_positive") and (fund.get("ocf") is None or float(fund.get("ocf") or 0) <= 0):
        layers["fundamentals_ok"] = False
        risk_reasons.append("经营现金流为负或缺失")
    if cfg.get("require_deduct_positive") and (not fund.get("deduct_verified") or fund.get("deduct_yoy") is None or float(fund.get("deduct_yoy") or 0) <= 0):
        layers["fundamentals_ok"] = False
        risk_reasons.append("已核验扣非同比未达正值或缺失")
    if ann_clean is False:
        risk_reasons.append("30天公告存在高危风险或拉取失败")
    elif ann_clean is None:
        risk_reasons.append("30天公告待核查（未核查不得正式放行）")
    if sp is not None and sp < float(cfg["min_space_to_high60_pct"]):
        risk_reasons.append(f"距前60日高点空间仅 {sp:.2f}% (< {cfg['min_space_to_high60_pct']}%)")
    if plan:
        plan_ok = bool(plan.get("executable")) and int(plan.get("rec_shares") or 0) >= 100 and bool(plan.get("risk_ok")) and bool(plan.get("rr_ok")) and bool(plan.get("pos_ok"))
        layers["plan_risk_ok"] = plan_ok
        if not plan.get("risk_ok"):
            risk_reasons.append("硬止损扣费净亏超账户预算或无可买整手")
        if not plan.get("rr_ok"):
            risk_reasons.append(f"硬止损扣费盈亏比 {plan.get('exact_rr', 0):.2f} 低于门槛")
        if not plan.get("pos_ok"):
            risk_reasons.append("现金或仓位上限不足")
        if not plan.get("executable") and not any("预算" in r or "盈亏比" in r or "现金" in r for r in risk_reasons):
            risk_reasons.append("仓位风控终审未放行")
    else:
        risk_reasons.append("尚未执行仓位与费用终审")

    formal_ok = all(layers.values()) and not risk_reasons
    return {
        "code": code,
        "name": name,
        "stage_passed": "formal_ready" if formal_ok else ("research_candidate" if filters_passed else "filtered_out"),
        "hard_exclusions": [],
        "configurable_filters": filters,
        "research_score": total_score,
        "score_breakdown": score_bd,
        "score_note": "研究排序分（0-100），仅用于样本对比与优先排序，绝不代表胜率或盈利概率",
        "risk_final_audit": {
            "formal_executable": formal_ok,
            "formal_allowed": formal_ok,
            "observation_allowed": filters_passed,
            "layers": layers,
            "reasons": risk_reasons,
            "space_to_high60_pct": sp,
            "t_plus_1_note": "新买份额当日 T+1 锁定，跳空或跌停可能超出计划预算",
        },
    }


def _hhmm_to_min(hhmm: str) -> int | None:
    if not hhmm or not re.fullmatch(r"\d{2}:\d{2}", str(hhmm).strip()):
        return None
    h, m = int(hhmm[:2]), int(hhmm[3:5])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def _validate_three_consecutive_m1(
    m1_bars: list[dict] | None,
    *,
    expected_day: str,
    now_bj: dt.datetime | None = None,
    max_stale_sec: float = 180.0,
) -> dict[str, Any]:
    """P0-2: Strictly validate last 3 completed 1m bars for date, 1-minute continuity,
    single trading session (never crossing lunch), non-demo integrity, and freshness.
    """
    valid: list[tuple[int, dict]] = []
    for b in m1_bars or []:
        if b.get("is_demo") or b.get("complete") not in (1, True):
            continue
        t_day = str(b.get("trade_date") or "")[:10]
        if expected_day and t_day and t_day != expected_day:
            continue
        t_str = str(b.get("time") or b.get("minute_time") or "")[:5]
        mins = _hhmm_to_min(t_str)
        if mins is None:
            continue
        # Only valid CN continuous trading minutes: 09:31..11:30 or 13:01..15:00
        in_am = (9 * 60 + 31) <= mins <= (11 * 60 + 30)
        in_pm = (13 * 60 + 1) <= mins <= (15 * 60)
        if not (in_am or in_pm):
            continue
        o, h, l, c = (_finite_pos(b.get(k)) for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c) or not (l <= min(o, c) <= max(o, c) <= h):
            continue
        valid.append((mins, {**b, "time": t_str, "open": o, "high": h, "low": l, "close": c}))

    # Deduplicate by minute & sort ascending
    by_min = {m: b for m, b in valid}
    ordered = sorted(by_min.items(), key=lambda x: x[0])
    if len(ordered) < 3:
        return {"ok": False, "reason": f"本半场有效已完成1m线不足3根（当前 {len(ordered)} 根）", "bars": []}

    # Keep latest trading session only (AM or PM, never stitch across lunch!)
    last_min = ordered[-1][0]
    if last_min >= 13 * 60 + 1:
        sess = [(m, b) for m, b in ordered if m >= 13 * 60 + 1]
    else:
        sess = [(m, b) for m, b in ordered if m <= 11 * 60 + 30]
    if len(sess) < 3:
        return {"ok": False, "reason": f"本半场已完成1m线不足3根（当前 {len(sess)} 根）", "bars": []}

    tail3 = sess[-3:]
    m0, m1, m2 = tail3[0][0], tail3[1][0], tail3[2][0]
    if (m1 - m0) != 1 or (m2 - m1) != 1:
        times_txt = ",".join(x[1]["time"] for x in tail3)
        return {"ok": False, "reason": f"近3根分钟线时间不连续(缺分钟：{times_txt})，不得视为连续企稳", "bars": []}

    # Freshness check against now_bj (reject stale historical minutes!)
    if now_bj is not None and expected_day:
        ref_now = now_bj if now_bj.tzinfo is not None else now_bj.replace(tzinfo=BJ_TZ)
        last_hh, last_mm = divmod(m2, 60)
        try:
            last_dt = dt.datetime.fromisoformat(f"{expected_day}T{last_hh:02d}:{last_mm:02d}:00+08:00")
            age = (ref_now - last_dt).total_seconds()
            if age < -60.0:
                return {"ok": False, "reason": f"分钟时间戳({tail3[-1][1]['time']})超前当前时间，拒判", "bars": []}
            if age > max_stale_sec:
                return {"ok": False, "reason": f"最新分钟线({tail3[-1][1]['time']})已过期 {age:.0f}s (>{max_stale_sec:.0f}s)", "bars": []}
        except ValueError:
            return {"ok": False, "reason": "分钟交易日期无效", "bars": []}

    return {"ok": True, "reason": "", "bars": [x[1] for x in tail3]}


def evaluate_signal_state_machine(
    features: dict[str, Any],
    m1_bars: list[dict] | None,
    *,
    hard_stop: float | None = None,
    target_price: float | None = None,
    resistance: float | None = None,
    open_price: float | None = None,
    prev_close: float | None = None,
    market_level: str = "unknown",
    prior_stage: str | None = None,
    now_bj: dt.datetime | None = None,
    final_audit: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Unified 6-stage signal state machine with strict minute continuity & layered final audit.

    P0-3 invariant: `formal_allowed` NEVER becomes True from market green/yellow + technical pattern alone!
    It ONLY becomes True when an independent `final_audit` (announcements + fundamentals + liquidity +
    quote freshness + plan/cash risk + market formal gate) explicitly passes ALL layers!
    """
    ts = now_bj.isoformat(timespec="seconds") if now_bj else str(features.get("data_as_of") or "")
    expected_day = (
        features.get("quote_date")
        or (now_bj.date().isoformat() if now_bj else "")
    )
    if not features.get("ok"):
        return _stage_res("voided", ts, None, market_level, prior_stage, [], [features.get("reason", "日线或行情数据无效")], final_audit)

    px = float(features["ref_price"])
    l5 = float(features["prior_l5"])
    d5 = float(features["d5_pct"])
    res_lvl = resistance or features.get("high60")
    evidence: list[str] = []
    unmet: list[str] = []

    if hard_stop and px <= float(hard_stop):
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"现价 {px:.2f} 跌破硬止损 {hard_stop:.2f}"], final_audit)
    if features.get("broken_l5"):
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"现价 {px:.2f} 跌破前5完整交易日低点 {l5:.2f}"], final_audit)
    if open_price and prev_close and prev_close > 0 and (open_price / prev_close - 1.0) * 100.0 > 3.0:
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"高开超 3%（开 {open_price:.2f} vs 昨收 {prev_close:.2f}），低吸剧本自动作废"], final_audit)

    # P0-2: Strict 3-bar consecutive minute check (date, 1-min continuity, same session, complete, fresh)
    m1_chk = _validate_three_consecutive_m1(m1_bars, expected_day=expected_day, now_bj=now_bj)
    vwap = features.get("intraday_vwap")
    vwap_ok = features.get("intraday_vwap_status") == "verified" and vwap is not None
    stabilized_3bar = False
    if m1_chk["ok"]:
        tail3 = m1_chk["bars"]
        lows3 = [float(b["low"]) for b in tail3]
        closes3 = [float(b["close"]) for b in tail3]
        non_lower_lows = lows3[0] <= lows3[1] + 1e-9 and lows3[1] <= lows3[2] + 1e-9
        reclaimed_vwap = (closes3[-1] >= float(vwap)) if vwap_ok else False
        if non_lower_lows and closes3[-1] >= closes3[0] and reclaimed_vwap:
            stabilized_3bar = True
            evidence.append(f"本半场连续3根无缺口完成1m线({tail3[0]['time']}~{tail3[-1]['time']})低点未下移且收回VWAP({vwap:.2f})")
        else:
            if not non_lower_lows:
                unmet.append("近3根连续完成分钟线仍有新低")
            if not vwap_ok:
                unmet.append("缺少真实累计成交额，短窗VWAP待核")
            elif not reclaimed_vwap:
                unmet.append(f"最新完成1m收盘 {closes3[-1]:.2f} 未收回VWAP {vwap:.2f}")
    else:
        unmet.append(m1_chk["reason"])

    slopes = features.get("ma_slope_3d_pct") or {}
    ma_up = any((slopes.get(k) or -1) > 0 for k in ("5", "10", "20"))
    if ma_up:
        evidence.append("至少一条日线均线(MA5/10/20)3日斜率向上")
    else:
        unmet.append("MA5/10/20 三日斜率均未向上")

    if res_lvl and px >= float(res_lvl) and stabilized_3bar:
        evidence.append(f"价格 {px:.2f} 突破或回踩确认压力位 {res_lvl:.2f}")
        return _stage_res("breakout_retest", ts, px, market_level, prior_stage, evidence, unmet, final_audit)

    if d5 <= 3.5:
        evidence.append(f"距前5日低点 {l5:.2f} 仅 +{d5:.2f}%")
        if stabilized_3bar and ma_up:
            return _stage_res("condition_met_obs", ts, px, market_level, prior_stage, evidence, unmet, final_audit)
        if stabilized_3bar:
            return _stage_res("stabilizing", ts, px, market_level, prior_stage, evidence, unmet, final_audit)
        return _stage_res("pullback", ts, px, market_level, prior_stage, evidence, unmet, final_audit)

    if d5 <= 6.0:
        evidence.append(f"接近前5日低点支撑区（距L5 +{d5:.2f}%）")
        return _stage_res("approaching", ts, px, market_level, prior_stage, evidence, unmet, final_audit)

    unmet.append(f"距前5日低点 +{d5:.2f}%，尚未进入观察区")
    return _stage_res("approaching", ts, px, market_level, prior_stage, evidence, unmet, final_audit)


def _stage_res(
    stage: str,
    ts: str,
    px: float | None,
    market_level: str,
    prior_stage: str | None,
    evidence: list[str],
    unmet: list[str],
    final_audit: dict[str, Any] | None,
) -> dict[str, Any]:
    info = STAGE_MAP[stage]
    prior_rank = STAGE_MAP.get(str(prior_stage or ""), {}).get("rank", 0)
    can_escalate = (prior_stage == "voided" and stage != "voided") or (info["rank"] > prior_rank)
    red_ct = market_level == "red"
    tech_met = stage in ("condition_met_obs", "breakout_retest")
    unmet_list = list(unmet)

    # P0-3: State machine ALONE NEVER grants formal_allowed=True!
    # Requires explicit independent final_audit with ALL layers verified.
    audit_layers = (final_audit or {}).get("layers") if isinstance(final_audit, dict) else None
    if not final_audit:
        formal_allowed = False
        if tech_met:
            unmet_list.append("尚未完成独立公告/基本面/资金风控终审（状态机不单独放行正式入场）")
    else:
        formal_allowed = bool(
            tech_met
            and market_level in ("green", "yellow")
            and final_audit.get("formal_allowed") is True
            and final_audit.get("formal_executable") is True
        )
        for r in final_audit.get("reasons") or []:
            if r not in unmet_list:
                unmet_list.append(r)

    if red_ct and tech_met and not any("红灯" in u for u in unmet_list):
        unmet_list.append("大盘红灯：仅作逆势观察提醒，正式入场受限且不占资金与额度")
    elif market_level not in ("green", "yellow", "red") and not any("未确认" in u for u in unmet_list):
        unmet_list.append("大盘状态未确认，不得冒充正式有效入场")

    return {
        "stage": stage,
        "stage_label": info["label"],
        "rank": info["rank"],
        "timestamp": ts,
        "price": round(px, 2) if px is not None else None,
        "technical_setup_met": tech_met,
        "formal_allowed": formal_allowed,
        "red_countertrend": red_ct,
        "observation_active": stage != "voided",
        "evidence": evidence,
        "unmet_conditions": unmet_list,
        "layered_audit": audit_layers or {},
        "can_escalate": can_escalate,
    }


def process_and_dispatch_v1_research_signal(
    code: str,
    name: str,
    daily_bars: list[dict],
    m1_bars: list[dict] | None,
    quote: dict | None,
    *,
    source: str = "dynamic",
    market_level: str = "unknown",
    market_light: str = "",
    hard_stop: float | None = None,
    target_price: float | None = None,
    final_audit: dict[str, Any] | None = None,
    now_bj: dt.datetime | None = None,
    dispatch_fn=None,
) -> dict[str, Any]:
    """P0-1: End-to-end stateful 6-stage signal evaluation -> persistence -> escalation/re-arming ->
    opportunity_events observation reservation (zero formal cash/quota!) -> local alert (popup/TTS)
    -> external notification dispatch (DingTalk/Feishu/Email).
    """
    ref_now = now_bj or dt.datetime.now(BJ_TZ)
    trade_date = ref_now.date().isoformat()
    now_str = ref_now.strftime("%Y-%m-%d %H:%M:%S")

    # Never emit live signals during lunch break (11:30 < t < 13:00)
    mins = ref_now.hour * 60 + ref_now.minute
    if (11 * 60 + 30) < mins < (13 * 60):
        return {"ok": False, "dispatched": False, "reason": "lunch_break"}

    # Strict point-in-time check (reject demo / stale quote!)
    feat = compute_v1_5d_low_features(
        daily_bars, today_quote=quote, m1_bars=m1_bars,
        now_bj=ref_now, require_fresh_quote=True,
    )
    if not feat.get("ok"):
        return {"ok": False, "dispatched": False, "reason": feat.get("reason", "data_invalid"), "features": feat}

    prev = get_persisted_state(trade_date, code, source)
    prior_stage = prev["last_stage"] if prev else None
    cycle_id = int(prev["cycle_id"]) if prev else 1

    sig = evaluate_signal_state_machine(
        feat, m1_bars,
        hard_stop=hard_stop,
        target_price=target_price,
        open_price=_finite_pos((quote or {}).get("open")),
        prev_close=_finite_pos((quote or {}).get("prev_close")),
        market_level=market_level,
        prior_stage=prior_stage,
        now_bj=ref_now,
        final_audit=final_audit,
    )
    stage = sig["stage"]
    rank = sig["rank"]

    # Skip pure non-interesting approaching unless already inside observation zone (d5 <= 6%)
    if stage == "approaching" and float(feat.get("d5_pct") or 99.0) > 6.0:
        return {"ok": True, "dispatched": False, "reason": "outside_watch_zone", "signal_state": sig}

    # Check whether stage actually changed / escalated / voided / re-armed after voided
    if prior_stage == stage:
        return {"ok": True, "dispatched": False, "reason": "same_stage_dedup", "signal_state": sig}
    if stage != "voided" and not sig["can_escalate"]:
        return {"ok": True, "dispatched": False, "reason": "lower_or_equal_stage_dedup", "signal_state": sig}

    new_cycle = cycle_id + 1 if (prior_stage == "voided" and stage != "voided") else cycle_id

    # Map to observation reservation stage (strictly non-formal: zero formal cash, zero formal quota!)
    stage_map_ev = {
        "approaching": "approaching",
        "pullback": "pullback_shrink",
        "stabilizing": "stabilized",
        "condition_met_obs": "red_countertrend" if sig["red_countertrend"] else "entry_ready",
        "breakout_retest": "breakout_retest",
        "voided": "voided",
    }
    ev_stage = stage_map_ev.get(stage, "approaching")
    sig_id = f"{trade_date}:{code}:v1_5d:{source}:c{new_cycle}:{ev_stage}:{uuid.uuid4().hex[:6]}"
    is_red = sig["red_countertrend"]

    resv = db.reserve_opportunity_event(
        {
            "signal_id": sig_id,
            "trade_date": trade_date,
            "code": code,
            "name": name,
            "strategy_id": V1_5D_RESEARCH_ID,
            "source": source,
            "session_bucket": "afternoon" if mins >= 13 * 60 else "morning",
            "status": "countertrend_local" if is_red else "pattern_obs_local",
            "delivery_status": "local_only",
            "buy_price": float(sig["price"] or 0.0),
            "hard_stop": float(hard_stop or 0.0),
            "target_price": float(target_price or 0.0),
            "reserved_cash": 0.0,
            "cash_released": 1,
            "market_today_light": market_light or market_level,
            "stk_quote_time": str(feat.get("data_as_of") or ""),
            "reason_text": f"V1五日低点研究·{sig['stage_label']}（不替代官方V1，正式放行={'是' if sig['formal_allowed'] else '否'}）",
            "event_stage": ev_stage,
            "payload": {
                "event_stage": ev_stage,
                "v1_research_stage": stage,
                "cycle_id": new_cycle,
                "formal_allowed": sig["formal_allowed"],
                "red_countertrend": is_red,
                "observation_only": True,
                "evidence": sig["evidence"],
                "unmet_conditions": sig["unmet_conditions"],
            },
            "created_at": now_str,
        },
        consume_quota=False,
        check_cash_mutex=False,
        observation_mode=True,
    )
    if not resv.get("ok"):
        return {"ok": True, "dispatched": False, "reason": resv.get("reason", "obs_dedup"), "signal_state": sig, "reservation": resv}

    # Persist state transition in SQLite so restarts preserve cycle & stage!
    save_persisted_state(
        trade_date, code, source,
        stage=stage, rank=rank, cycle_id=new_cycle,
        price=sig["price"], formal_allowed=sig["formal_allowed"],
        evidence=sig["evidence"], updated_at=now_str,
    )

    # Local alert (drives desktop popup & TTS voice in browser!)
    red_tag = "【红灯逆势·V1五日低点研究】" if is_red else "【V1五日低点研究·观察】"
    title = f"{red_tag}{sig['stage_label']} · {name}({code})"
    ev_txt = "；".join(sig["evidence"]) if sig["evidence"] else "状态变更"
    unmet_txt = "；".join(sig["unmet_conditions"][:2]) if sig["unmet_conditions"] else "无"
    msg = (
        f"{name}({code}) 现价 {sig['price']:.2f} 元（前5日低 {feat['prior_l5']:.2f}，距L5 +{feat['d5_pct']:.2f}%）。"
        f"阶段：{sig['stage_label']}（周期#{new_cycle}）。依据：{ev_txt}。"
        f"正式放行：{'是' if sig['formal_allowed'] else '否'}；待核/限制：{unmet_txt}。不占正式额度与资金，不替代官方V1。"
    )
    alert_type = "obs_void" if stage == "voided" else ("obs_red" if is_red else "obs_research")
    alert_row = db.add_alert(code, name, alert_type, title, msg, float(sig["price"] or 0.0))
    alert_id = int(alert_row["id"]) if isinstance(alert_row, dict) and alert_row.get("id") else None

    # §6.1-§6.2: Respect independent V1-research external push switch AND global dynamic `push_live_enabled` switch!
    # Never push externally when dynamic mobile push is turned OFF!
    ext_res: dict[str, Any] = {"ok": False, "outcome": "local_only", "skipped": True, "reason": ""}
    try:
        if dispatch_fn is None:
            settings_now = db.get_settings()
            disc_cfg = settings_now.get("discovery") or {}
            v1r_ext_on = bool(disc_cfg.get("v1_research_external_push", False))
            dyn_live_on = bool(disc_cfg.get("push_live_enabled", False))
            if source == "dynamic" and not dyn_live_on:
                ext_res = {
                    "ok": False,
                    "outcome": "local_only",
                    "skipped": True,
                    "reason": "动态手机推送总开关(push_live_enabled)已关闭，新研究链路严禁越权外发",
                }
            elif not v1r_ext_on:
                ext_res = {
                    "ok": False,
                    "outcome": "local_only",
                    "skipped": True,
                    "reason": "五日低点研究独立外部推送开关(v1_research_external_push)未开启，仅本地提醒",
                }
            else:
                from . import monitor as _mon
                enq = _mon.enqueue_external_alert(
                    alert_id, title, msg, sig_id=sig_id, is_red=is_red, priority="research",
                )
                ext_res = {k: v for k, v in enq.items() if k != "futures"}
        else:
            raw_res = dispatch_fn(title, msg, return_detail=True)
            if isinstance(raw_res, dict):
                has_unk = bool(raw_res.get("has_unknown"))
                chs = list(raw_res.get("channels") or [])
                ok_push = bool(raw_res.get("ok") or chs)
                if has_unk:
                    outcome = "unknown"
                elif ok_push:
                    outcome = "platform_accepted"
                elif raw_res.get("details"):
                    outcome = "failed"
                else:
                    outcome = "local_only"
                ext_res = {"ok": ok_push, "outcome": outcome, "channels": chs, "raw": raw_res}
            elif isinstance(raw_res, list):
                outcome = "platform_accepted" if raw_res else "local_only"
                ext_res = {"ok": bool(raw_res), "outcome": outcome, "channels": raw_res}
            else:
                ext_res = {"ok": False, "outcome": "local_only"}
            if ext_res["outcome"] == "platform_accepted":
                db.update_opportunity_delivery(
                    sig_id,
                    status="countertrend_sent" if is_red else "pattern_obs_sent",
                    delivery_status="platform_accepted",
                )
            elif ext_res["outcome"] == "unknown":
                db.update_opportunity_delivery(
                    sig_id,
                    status="countertrend_unknown" if is_red else "unknown",
                    delivery_status="unknown",
                    reject_reason="外部通知超时或结果未知（保留防重占位，不视为手机已送达）",
                )
            elif ext_res["outcome"] == "failed":
                db.update_opportunity_delivery(
                    sig_id,
                    status="failed",
                    delivery_status="failed",
                    reject_reason="外部通知发送失败",
                )
    except Exception as exc:
        from .operations import event as _op_event
        _op_event("notification", "DELIVERY_FAILED", code, correlation=str(exc)[:120])
        ext_res = {"ok": False, "outcome": "failed", "error": str(exc)}

    return {
        "ok": True,
        "dispatched": True,
        "signal_id": sig_id,
        "alert_id": alert_id,
        "cycle_id": new_cycle,
        "title": title,
        "message": msg,
        "signal_state": sig,
        "external_dispatch": ext_res,
    }
