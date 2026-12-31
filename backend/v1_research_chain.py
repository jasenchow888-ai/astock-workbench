"""P0-B: V1 5-day-low pullback research variant & unified 6-stage causal signal state machine.

Strictly research/observation overlay — NEVER relaxes official V1/V2.1/VCP/RPS gates,
hard-stop protection, T+1 rules, cash/position budgets, or red-light formal restrictions.
All features are strictly point-in-time (completed trading days / completed same-session 1m bars)
with explicit units, timestamps, and missing-data flags (zero lookahead, zero fabricated values).
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

from . import rolling_forecast

V1_5D_RESEARCH_ID = "v1_5d_low_research"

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
    "enable_vol_shrink_filter": False,  # soft/optional by default per PHASE1 evidence (not forced!)
    "vol_ratio_max": 0.85,
    "min_space_to_high_pct": 4.0,
    "max_ma20_bias_pct": 12.0,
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


def _finite_pos(val: Any) -> float | None:
    try:
        x = float(val)
        return x if math.isfinite(x) and x > 0 else None
    except (TypeError, ValueError):
        return None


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
) -> dict[str, Any]:
    """Compute strictly point-in-time V1 5-day-low features with explicit units & missingness.

    - L5(t) = min(L[t-5]..L[t-1]) strictly over prior 5 COMPLETED daily bars (excluding today).
    - Today's intraday low is reported separately as `today_low`.
    - Clearly distinguishes daily MA20 (日K黄线) vs intraday VWAP (分时黄线, verified only).
    - Same-window volume ratio compares ONLY intraday completed volume against historical same-time baseline;
      NEVER compares partial intraday volume to full-day volume.
    """
    missing: list[str] = []
    # Filter to strictly completed bars <= as_of_date (or excluding today_quote date if intraday)
    q_date = str((today_quote or {}).get("date") or "")[:10]
    clean: list[dict] = []
    for b in daily_bars or []:
        d = str(b.get("date") or "")[:10]
        if not d:
            continue
        if as_of_date and d > as_of_date:
            continue
        if q_date and d >= q_date:
            # Exclude today's uncompleted daily bar from completed L5 / MA series!
            continue
        c = _finite_pos(b.get("close"))
        h = _finite_pos(b.get("high"))
        l = _finite_pos(b.get("low"))
        o = _finite_pos(b.get("open"))
        if None in (c, h, l, o) or not (l <= min(o, c) <= max(o, c) <= h):
            continue
        clean.append({**b, "date": d, "open": o, "high": h, "low": l, "close": c})

    # Verify strictly ascending unique dates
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
            "missing_fields": ["daily_history"],
        }

    closes = [b["close"] for b in clean]
    lows = [b["low"] for b in clean]
    highs = [b["high"] for b in clean]
    vols = [float(b.get("volume") or 0.0) for b in clean]
    last_bar = clean[-1]
    last_date = last_bar["date"]

    # Reference price: live quote price if provided & valid, else latest completed close
    live_px = _finite_pos((today_quote or {}).get("price"))
    ref_price = live_px if live_px is not None else last_bar["close"]
    price_basis = "intraday_quote" if live_px is not None else "completed_daily_close"
    data_as_of = (
        f"{q_date} {(today_quote or {}).get('time', '')}".strip()
        if live_px is not None
        else last_date
    )

    # Prior 5 COMPLETED trading days low:
    # - When evaluating intraday (`live_px` present), `clean[-5:]` are literally [t-5..t-1].
    # - When evaluating at signal-day completed close (`live_px` absent), `clean[-6:-1]` are strictly [t-5..t-1] prior to t!
    l5_window = lows[-5:] if live_px is not None else lows[-6:-1]
    l5_dates = [b["date"] for b in (clean[-5:] if live_px is not None else clean[-6:-1])]
    l5 = round(min(l5_window), 4)
    d5_pct = round((ref_price / l5 - 1.0) * 100.0, 4)
    broken_l5 = ref_price < l5 - 1e-9

    today_low = _finite_pos((today_quote or {}).get("low"))
    if today_low is None and m1_bars:
        m_lows = [_finite_pos(b.get("low")) for b in m1_bars if b.get("complete") in (1, True)]
        m_lows = [x for x in m_lows if x is not None]
        if m_lows:
            today_low = min(m_lows)

    # MA5 / MA10 / MA20 / MA60 + 3-day slopes strictly from completed daily closes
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

    # Alignment summary
    if all(ma_vals[k] is not None for k in ("5", "10", "20")):
        if ma_vals["5"] >= ma_vals["10"] >= ma_vals["20"]:
            ma_alignment = "bullish"
        elif ma_vals["5"] <= ma_vals["10"] <= ma_vals["20"]:
            ma_alignment = "bearish"
        else:
            ma_alignment = "mixed"
    else:
        ma_alignment = "unknown"

    # Prior 60-day overhead high (excluding today)
    high60_window = highs[-60:] if live_px is not None else highs[-61:-1]
    high60 = round(max(high60_window), 4) if high60_window else None
    space_to_high60_pct = (
        round((high60 / ref_price - 1.0) * 100.0, 4) if high60 and ref_price > 0 else None
    )

    atr14 = _compute_atr14(clean)
    atrp14_pct = round(atr14 / ref_price * 100.0, 4) if atr14 and ref_price > 0 else None
    rsi14 = _compute_rsi14(closes)

    # Daily volume ratio vs prior 20 completed days (completed daily only)
    daily_vol_ratio: float | None = None
    if len(vols) >= 21 and vols[-1] > 0:
        avg20_v = sum(vols[-21:-1]) / 20.0
        if avg20_v > 0:
            daily_vol_ratio = round(vols[-1] / avg20_v, 4)
    if daily_vol_ratio is None:
        missing.append("daily_vol_ratio")

    # Intraday VWAP (yellow line on timeline — strictly separated from daily MA20!)
    vwap_info = {"vwap": None, "status": "unknown", "reason": "缺少真实已完成分钟线"}
    completed_m1 = [b for b in (m1_bars or []) if b.get("complete") in (1, True)]
    if completed_m1:
        # Support both share-unit and lot-unit via rolling_forecast verifier
        vwap_info = rolling_forecast.compute_vwap_verified(completed_m1, volume_in_lots=False)
        if vwap_info.get("status") != "verified":
            v_try = rolling_forecast.compute_vwap_verified(completed_m1, volume_in_lots=True)
            if v_try.get("status") == "verified":
                vwap_info = v_try
    if vwap_info.get("status") != "verified":
        missing.append("intraday_vwap")

    # Same-time-of-day intraday volume ratio (NEVER compare partial intraday vol to full-day vol!)
    same_window_vol_ratio: float | None = None
    if completed_m1 and historical_same_window_vol and historical_same_window_vol > 0:
        cur_m1_vol = sum(float(b.get("volume") or 0.0) for b in completed_m1)
        if cur_m1_vol > 0:
            same_window_vol_ratio = round(cur_m1_vol / float(historical_same_window_vol), 4)
    else:
        missing.append("same_window_vol_ratio")

    # Orderbook imbalance (ONLY when real bid/ask levels exist; caveat: resting orders can cancel)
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
    market_level: str = "unknown",
    is_st: bool = False,
    amt20_yi: float | None = None,
) -> dict[str, Any]:
    """4-layer transparent funnel: Hard Exclusions -> Configurable Filters -> Research Score -> Risk Final Audit."""
    cfg = {**DEFAULT_V1_5D_PARAMS, **(params or {})}
    as_of = features.get("data_as_of") or features.get("completed_last_date") or "--"

    # Layer 1: Hard exclusions (truly untradeable / broken structure / missing core data)
    hard_exclusions: list[dict[str, Any]] = []
    if is_st or "ST" in str(name or "").upper() or "退" in str(name or ""):
        hard_exclusions.append({"key": "st_or_delist", "label": "ST/退市风险股", "reason": "硬排除：不可交易或高退市风险"})
    if not features.get("ok"):
        hard_exclusions.append({"key": "missing_history", "label": "历史日线不足", "reason": features.get("reason", "数据缺失")})
    else:
        if features["ref_price"] > float(cfg["max_price"]):
            hard_exclusions.append({
                "key": "max_price",
                "label": "股价超上限",
                "reason": f"现价 {features['ref_price']:.2f} > {cfg['max_price']} 元",
            })
        if amt20_yi is not None and amt20_yi < float(cfg["min_amt20_yi"]):
            hard_exclusions.append({
                "key": "liquidity",
                "label": "日均成交额不足",
                "reason": f"20日均额 {amt20_yi:.2f}亿 < {cfg['min_amt20_yi']}亿",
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
            "risk_final_audit": {"formal_executable": False, "reasons": [x["reason"] for x in hard_exclusions]},
        }

    # Layer 2: Configurable research filters (each with value, unit, threshold, timestamp, pass/fail)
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

    # Layer 3: Non-blocking research ranking score (0..100, NOT a win probability!)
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

    # Layer 4: Independent risk final audit
    risk_reasons: list[str] = []
    if market_level == "red":
        risk_reasons.append("大盘红灯：正式入场受限，仅允许逆势观察（不占正式额度与资金）")
    elif market_level not in ("green", "yellow"):
        risk_reasons.append("大盘指数状态未确认：暂停正式入场")
    if ann_clean is False:
        risk_reasons.append("30天公告存在高危风险或未核查")
    elif ann_clean is None:
        risk_reasons.append("30天公告待核查")
    if sp is not None and sp < float(cfg["min_space_to_high60_pct"]):
        risk_reasons.append(f"距前60日高点空间仅 {sp:.2f}% (< {cfg['min_space_to_high60_pct']}%)")
    if plan:
        if not plan.get("risk_ok"):
            risk_reasons.append("硬止损扣费净亏超账户预算或无可买整手")
        if not plan.get("rr_ok"):
            risk_reasons.append(f"硬止损扣费盈亏比 {plan.get('exact_rr', 0):.2f} 低于门槛")
        if not plan.get("pos_ok"):
            risk_reasons.append("现金或仓位上限不足")
    else:
        risk_reasons.append("尚未执行仓位与费用终审")

    formal_ok = filters_passed and not risk_reasons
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
            "observation_allowed": filters_passed,
            "reasons": risk_reasons,
            "space_to_high60_pct": sp,
            "t_plus_1_note": "新买份额当日 T+1 锁定，跳空或跌停可能超出计划预算",
        },
    }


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
) -> dict[str, Any]:
    """Unified 6-stage signal state machine shared by full-market discovery and star watchlist.

    Stages: approaching -> pullback -> stabilizing -> condition_met_obs -> breakout_retest | voided.
    - Single price touch NEVER produces `stabilizing` or `condition_met_obs`.
    - Market RED light NEVER suppresses stock-level observation; it sets `formal_allowed=False` & `red_countertrend=True`.
    - Supports re-arming after `voided` when a fresh valid non-voided setup forms.
    """
    ts = now_bj.isoformat(timespec="seconds") if now_bj else str(features.get("data_as_of") or "")
    if not features.get("ok"):
        return {
            "stage": "voided",
            "stage_label": STAGE_MAP["voided"]["label"],
            "rank": STAGE_MAP["voided"]["rank"],
            "timestamp": ts,
            "price": None,
            "formal_allowed": False,
            "red_countertrend": market_level == "red",
            "evidence": [],
            "unmet_conditions": [features.get("reason", "日线数据缺失")],
            "can_escalate": False,
        }

    px = float(features["ref_price"])
    l5 = float(features["prior_l5"])
    d5 = float(features["d5_pct"])
    res_lvl = resistance or features.get("high60")
    evidence: list[str] = []
    unmet: list[str] = []

    # 1) Void checks first (causal invalidation order)
    if hard_stop and px <= float(hard_stop):
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"现价 {px:.2f} 跌破硬止损 {hard_stop:.2f}"])
    if features.get("broken_l5"):
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"现价 {px:.2f} 跌破前5完整交易日低点 {l5:.2f}"])
    if open_price and prev_close and prev_close > 0 and (open_price / prev_close - 1.0) * 100.0 > 3.0:
        return _stage_res("voided", ts, px, market_level, prior_stage, [], [f"高开超 3%（开 {open_price:.2f} vs 昨收 {prev_close:.2f}），低吸剧本自动作废"])

    # 2) Inspect completed same-session 1m bars for genuine multi-bar stabilization
    completed = [b for b in (m1_bars or []) if b.get("complete") in (1, True) and _finite_pos(b.get("close"))]
    # Keep only latest continuous session (AM <= 11:30 or PM >= 13:01) — never stitch across lunch!
    if completed:
        last_t = str(completed[-1].get("time") or "")
        if last_t >= "13:00":
            session_bars = [b for b in completed if str(b.get("time") or "") >= "13:00"]
        else:
            session_bars = [b for b in completed if str(b.get("time") or "") <= "11:30"]
    else:
        session_bars = []

    vwap = features.get("intraday_vwap")
    vwap_ok = features.get("intraday_vwap_status") == "verified" and vwap is not None
    stabilized_3bar = False
    if len(session_bars) >= 3:
        tail3 = session_bars[-3:]
        lows3 = [float(b["low"]) for b in tail3]
        closes3 = [float(b["close"]) for b in tail3]
        non_lower_lows = lows3[0] <= lows3[1] + 1e-9 and lows3[1] <= lows3[2] + 1e-9
        reclaimed_vwap = (closes3[-1] >= float(vwap)) if vwap_ok else False
        if non_lower_lows and closes3[-1] >= closes3[0] and reclaimed_vwap:
            stabilized_3bar = True
            evidence.append(f"本半场连续3根真实完成1m线低点未下移且收回VWAP({vwap:.2f})")
        else:
            if not non_lower_lows:
                unmet.append("近3根已完成分钟线仍有新低")
            if not vwap_ok:
                unmet.append("缺少真实累计成交额，短窗VWAP待核")
            elif not reclaimed_vwap:
                unmet.append(f"最新已完成1m收盘 {closes3[-1]:.2f} 未收回VWAP {vwap:.2f}")
    else:
        unmet.append(f"本半场已完成真实1m线不足3根（当前 {len(session_bars)} 根）")

    slopes = features.get("ma_slope_3d_pct") or {}
    ma_up = any((slopes.get(k) or -1) > 0 for k in ("5", "10", "20"))
    if ma_up:
        evidence.append("至少一条日线均线(MA5/10/20)3日斜率向上")
    else:
        unmet.append("MA5/10/20 三日斜率均未向上")

    # 3) Determine stage
    if res_lvl and px >= float(res_lvl) and stabilized_3bar:
        evidence.append(f"价格 {px:.2f} 突破或回踩确认压力位 {res_lvl:.2f}")
        return _stage_res("breakout_retest", ts, px, market_level, prior_stage, evidence, unmet)

    if d5 <= 3.5:
        evidence.append(f"距前5日低点 {l5:.2f} 仅 +{d5:.2f}%")
        if stabilized_3bar and ma_up:
            return _stage_res("condition_met_obs", ts, px, market_level, prior_stage, evidence, unmet)
        if stabilized_3bar:
            return _stage_res("stabilizing", ts, px, market_level, prior_stage, evidence, unmet)
        return _stage_res("pullback", ts, px, market_level, prior_stage, evidence, unmet)

    if d5 <= 6.0:
        evidence.append(f"接近前5日低点支撑区（距L5 +{d5:.2f}%）")
        return _stage_res("approaching", ts, px, market_level, prior_stage, evidence, unmet)

    unmet.append(f"距前5日低点 +{d5:.2f}%，尚未进入观察区")
    return _stage_res("approaching", ts, px, market_level, prior_stage, evidence, unmet)


def _stage_res(
    stage: str,
    ts: str,
    px: float,
    market_level: str,
    prior_stage: str | None,
    evidence: list[str],
    unmet: list[str],
) -> dict[str, Any]:
    info = STAGE_MAP[stage]
    prior_rank = STAGE_MAP.get(str(prior_stage or ""), {}).get("rank", 0)
    # Escalation allowed when rank rises OR re-arming after a prior voided cycle!
    can_escalate = (prior_stage == "voided" and stage != "voided") or (info["rank"] > prior_rank)
    red_ct = market_level == "red"
    formal_allowed = (
        stage in ("condition_met_obs", "breakout_retest")
        and market_level in ("green", "yellow")
    )
    if red_ct and stage in ("condition_met_obs", "breakout_retest"):
        unmet = list(unmet) + ["大盘红灯：仅作逆势观察提醒，正式入场受限且不占资金与额度"]
    elif market_level not in ("green", "yellow", "red"):
        unmet = list(unmet) + ["大盘状态未确认，不得冒充正式有效入场"]
    return {
        "stage": stage,
        "stage_label": info["label"],
        "rank": info["rank"],
        "timestamp": ts,
        "price": round(px, 2),
        "formal_allowed": formal_allowed,
        "red_countertrend": red_ct,
        "observation_active": stage != "voided",
        "evidence": evidence,
        "unmet_conditions": unmet,
        "can_escalate": can_escalate,
    }
