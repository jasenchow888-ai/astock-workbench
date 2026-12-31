"""Historical daily similarity matching & ATR-normalized next-day distribution (Chapters 7, 8, 9).

Strict point-in-time rules:
- Standardization parameters (mean, std) are computed ONLY from history strictly before as_of_day.
- Candidate samples must have their next trading day strictly <= as_of_day so labels are known.
- Quality gates (Top 50, >= 10 distinct dates, ESS >= 25, distance threshold) are enforced;
  below threshold returns credibility='low'/'insufficient' and never claims reliable probability.
"""

from math import exp, isfinite, sqrt
from statistics import fmean

from . import indicators as ind_mod
from .model_config import QUANTILE_CONFIG, SCORE_WEIGHTS, SIMILARITY_CONFIG


# Feature names grouped into the 6 Chapter 8.3 groups (equal normalized weight within each group)
FEATURE_GROUPS = {
    "trend_ma": ("bias5", "bias10", "bias20", "bias60", "slope20", "ret5", "ret20"),
    "volatility": ("atrp", "amplitude_pct", "boll_bw"),
    "volume_turnover": ("rel_vol5", "rel_vol20"),
    "candle_clv": ("clv", "body_ratio", "upper_shadow", "lower_shadow", "chg_pct"),
    "market": ("mkt_ret5", "mkt_above_ma20", "mkt_breadth"),
    "sector": ("sector_rs5",),
}


def _flat_feature_weights() -> dict[str, float]:
    gw = SIMILARITY_CONFIG["group_weights"]
    weights = {}
    for grp, keys in FEATURE_GROUPS.items():
        w = float(gw.get(grp, 0.0))
        if keys and w > 0:
            per = w / len(keys)
            for k in keys:
                weights[k] = per
    total = sum(weights.values()) or 1.0
    return {k: v / total for k, v in weights.items()}


def extract_feature_vector(
    bars: list[dict],
    *,
    market_ret5: float | None = None,
    market_above_ma20: float | None = None,
    sector_rs5: float | None = None,
    market_breadth: float | None = None,
) -> dict | None:
    """Extract Chapter 8.1 feature vector at the last bar of `bars`."""
    if len(bars) < SIMILARITY_CONFIG["min_history_bars"]:
        return None
    snap = ind_mod.compute_all(bars)
    atr20 = snap.get("atr20")
    if not atr20 or atr20 <= 0 or not snap.get("close"):
        return None
    ma_bias = snap["ma_bias"]
    ma_slopes = snap["ma_slopes"]
    candle = snap["candle"]
    rets = snap["returns"]
    boll = snap.get("boll") or {}
    vec = {
        "bias5": ma_bias.get("bias5"),
        "bias10": ma_bias.get("bias10"),
        "bias20": ma_bias.get("bias20"),
        "bias60": ma_bias.get("bias60"),
        "slope20": ma_slopes.get("slope20"),
        "ret5": rets.get("ret5"),
        "ret20": rets.get("ret20"),
        "atrp": snap.get("atrp"),
        "amplitude_pct": candle.get("amplitude_pct"),
        "boll_bw": boll.get("bandwidth"),
        "rel_vol5": snap.get("rel_vol5"),
        "rel_vol20": snap.get("rel_vol20"),
        "clv": candle.get("clv"),
        "body_ratio": candle.get("body_ratio"),
        "upper_shadow": candle.get("upper_shadow"),
        "lower_shadow": candle.get("lower_shadow"),
        "chg_pct": candle.get("chg_pct"),
        "mkt_ret5": market_ret5,
        "mkt_above_ma20": market_above_ma20,
        "mkt_breadth": market_breadth,
        "sector_rs5": sector_rs5,
    }
    return {
        "date": snap["date"],
        "close": float(snap["close"]),
        "atr20": float(atr20),
        "vector": vec,
        "indicators": snap,
    }


def _weighted_quantile(values: list[float], weights: list[float], q: float) -> float:
    pairs = sorted(zip(values, weights), key=lambda x: x[0])
    total = sum(w for _, w in pairs)
    if total <= 0:
        return pairs[len(pairs) // 2][0]
    acc = 0.0
    for val, w in pairs:
        acc += w
        if acc / total >= q:
            return val
    return pairs[-1][0]


def resolve_limit_bounds(
    code: str,
    ref_close: float,
    *,
    name: str = "",
    limit_up: float | None = None,
    limit_down: float | None = None,
) -> tuple[float, float, float]:
    """Return (limit_down, limit_up, limit_pct) respecting security board & ST rules."""
    if limit_up and limit_down and limit_up > limit_down > 0:
        pct = round((limit_up / ref_close) - 1.0, 4) if ref_close > 0 else 0.10
        return round(float(limit_down), 2), round(float(limit_up), 2), pct
    c = str(code or "")
    nm = str(name or "").upper()
    if "ST" in nm:
        pct = 0.05
    elif c.startswith(("300", "301", "688", "689")):
        pct = 0.20
    elif c.startswith(("8", "4", "92")):
        pct = 0.30
    else:
        pct = 0.10
    return round(ref_close * (1.0 - pct), 2), round(ref_close * (1.0 + pct), 2), pct


def _round_and_clip(
    price: float,
    ref_close: float,
    limit_pct: float = 0.10,
    *,
    limit_down: float | None = None,
    limit_up: float | None = None,
) -> tuple[float, bool]:
    lo = limit_down if limit_down is not None else round(ref_close * (1.0 - limit_pct), 2)
    hi = limit_up if limit_up is not None else round(ref_close * (1.0 + limit_pct), 2)
    p = round(price, 2)
    if p < lo:
        return lo, True
    if p > hi:
        return hi, True
    return p, False


def build_historical_samples(
    stock_bars_map: dict[str, list[dict]],
    as_of_day: str,
    *,
    max_per_stock: int = 35,
    market_map: dict[str, tuple[float, float]] | None = None,
) -> list[dict]:
    """Build point-in-time historical samples whose next trading day is strictly <= as_of_day."""
    samples = []
    min_bars = SIMILARITY_CONFIG["min_history_bars"]
    for code, bars in stock_bars_map.items():
        valid = [b for b in bars if str(b.get("date", "")) <= as_of_day]
        if len(valid) < min_bars + 2:
            continue
        # Sample evenly up to max_per_stock historical anchor days where next_day <= as_of_day
        start_idx = min_bars
        end_idx = len(valid) - 1  # valid[i+1] is next trading day, still <= as_of_day
        indices = list(range(start_idx, end_idx))
        if len(indices) > max_per_stock:
            step = max(1, len(indices) // max_per_stock)
            indices = indices[::step][-max_per_stock:]
        for i in indices:
            cur_bar = valid[i]
            nxt_bar = valid[i + 1]
            if str(nxt_bar["date"]) > as_of_day:
                continue
            mkt_r5, mkt_ab = (market_map or {}).get(cur_bar["date"], (None, None))
            feat = extract_feature_vector(
                valid[: i + 1],
                market_ret5=mkt_r5,
                market_above_ma20=mkt_ab,
            )
            if not feat:
                continue
            c_i = feat["close"]
            a_i = feat["atr20"]
            o_n = float(nxt_bar["open"])
            h_n = float(nxt_bar["high"])
            l_n = float(nxt_bar["low"])
            c_n = float(nxt_bar["close"])
            if min(o_n, h_n, l_n, c_n) <= 0:
                continue
            samples.append(
                {
                    "code": code,
                    "date": feat["date"],
                    "next_date": nxt_bar["date"],
                    "close": c_i,
                    "atr20": a_i,
                    "vector": feat["vector"],
                    "g_i": (o_n - c_i) / a_i,
                    "u_i": (h_n - o_n) / a_i,
                    "l_i": (l_n - o_n) / a_i,
                    "r_i": (c_n - o_n) / a_i,
                    "next_open": o_n,
                    "ref_close": c_i,
                }
            )
    return samples


def match_similar_history(
    target_feat: dict,
    samples: list[dict],
    *,
    actual_open: float | None = None,
    limit_pct: float = 0.10,
    code: str = "",
    name: str = "",
    limit_up: float | None = None,
    limit_down: float | None = None,
) -> dict:
    """Match Top-K similar historical trading days & compute ATR-normalized next-day distributions.

    When `actual_open` is provided (V1 post-auction), ActualGap = (O_actual - C_0) / A_0 is
    included in distance matching and H*/L*/C* are anchored directly on `actual_open`.
    """
    cfg = SIMILARITY_CONFIG
    qcfg = QUANTILE_CONFIG
    as_of_day = target_feat["date"]
    # Strictly filter out any sample whose outcome day exceeds target as_of_day
    eligible = [s for s in samples if s["next_date"] <= as_of_day]
    if not eligible:
        return _insufficient_result(target_feat, "缺少预测日期之前的历史样本")

    f_weights = _flat_feature_weights()
    t_vec = target_feat["vector"]
    active_keys = [k for k, w in f_weights.items() if w > 0 and t_vec.get(k) is not None and isfinite(float(t_vec[k]))]
    if not active_keys:
        return _insufficient_result(target_feat, "当前股票特征不足")

    # Point-in-time standardization parameters computed ONLY over eligible historical samples
    means = {}
    stds = {}
    for k in active_keys:
        vals = [float(s["vector"][k]) for s in eligible if s["vector"].get(k) is not None and isfinite(float(s["vector"][k]))]
        if len(vals) < 5:
            continue
        mu = fmean(vals)
        var = sum((x - mu) ** 2 for x in vals) / len(vals)
        sd = sqrt(var)
        means[k] = mu
        stds[k] = sd if sd > 1e-9 else 1.0

    usable_keys = list(means.keys())
    if not usable_keys:
        return _insufficient_result(target_feat, "历史样本特征不足以标准化")

    # Track active vs missing feature groups transparently (Section 2)
    usable_set = set(usable_keys)
    active_groups = [g for g, ks in FEATURE_GROUPS.items() if any(k in usable_set for k in ks)]
    missing_groups = [g for g in FEATURE_GROUPS if g not in active_groups]
    raw_w_sum = sum(f_weights[k] for k in usable_keys)
    feature_completeness_pct = round(raw_w_sum * 100.0, 1)

    # Optional V1 ActualGap feature
    actual_gap = None
    gap_mean = 0.0
    gap_std = 1.0
    if actual_open is not None and actual_open > 0:
        actual_gap = (float(actual_open) - target_feat["close"]) / target_feat["atr20"]
        g_vals = [float(s["g_i"]) for s in eligible]
        gap_mean = fmean(g_vals)
        g_var = sum((x - gap_mean) ** 2 for x in g_vals) / len(g_vals)
        gap_std = sqrt(g_var) if g_var > 1e-12 else 1.0

    norm_w = {k: f_weights[k] / raw_w_sum for k in usable_keys}

    scored = []
    h_bw = float(cfg["bandwidth_h"])
    max_dist = float(cfg["max_distance_threshold"])
    for s in eligible:
        sq_sum = 0.0
        w_used = 0.0
        for k in usable_keys:
            sv = s["vector"].get(k)
            if sv is None or not isfinite(float(sv)):
                continue
            zt = (float(t_vec[k]) - means[k]) / stds[k]
            zs = (float(sv) - means[k]) / stds[k]
            sq_sum += norm_w[k] * ((zt - zs) ** 2)
            w_used += norm_w[k]
        if w_used < 0.5:
            continue
        # Penalize missing features so incomplete samples never look artificially closer
        sq_sum = (sq_sum / w_used) + 0.35 * max(0.0, 1.0 - w_used * raw_w_sum)
        if actual_gap is not None:
            zg_t = (actual_gap - gap_mean) / gap_std
            zg_s = (float(s["g_i"]) - gap_mean) / gap_std
            sq_sum = 0.75 * sq_sum + 0.25 * ((zg_t - zg_s) ** 2)
        dist = sqrt(sq_sum)
        if dist <= max_dist:
            a_i = exp(-(dist ** 2) / (2.0 * (h_bw ** 2)))
            scored.append((dist, a_i, s))

    scored.sort(key=lambda x: x[0])

    # GPT Section 1: Enforce max_per_date cap to prevent single-day herding + true half-life time decay
    max_per_date = int(cfg.get("max_per_date", 2))
    top_k = int(cfg["top_k"])
    top = []
    date_counts: dict[str, int] = {}
    for item in scored:
        d_key = str(item[2].get("date") or "")
        if date_counts.get(d_key, 0) >= max_per_date:
            continue
        date_counts[d_key] = date_counts.get(d_key, 0) + 1
        top.append(item)
        if len(top) >= top_k:
            break

    if not top:
        return _insufficient_result(target_feat, "无满足相似度门槛的历史样本")

    # Apply true half-life decay: w_time = exp(-ln(2) * age_days / half_life)
    from math import log as _mlog
    import datetime as _dt
    half_life = float(cfg.get("time_decay_half_life_days", 120.0))
    ref_day_str = str(target_feat.get("date") or "")
    try:
        ref_dt_obj = _dt.date.fromisoformat(ref_day_str) if ref_day_str else None
    except Exception:
        ref_dt_obj = None

    decayed_top = []
    for dist, a_base, s in top:
        w_time = 1.0
        if ref_dt_obj is not None and half_life > 0:
            try:
                s_dt = _dt.date.fromisoformat(str(s.get("date") or ""))
                age_cal = max(0, (ref_dt_obj - s_dt).days)
                # Convert calendar days to approx trading days (~5/7)
                age_td = age_cal * (5.0 / 7.0)
                w_time = exp(-_mlog(2.0) * age_td / half_life)
            except Exception:
                w_time = 1.0
        decayed_top.append((dist, a_base * w_time, s))
    top = decayed_top

    a_list = [x[1] for x in top]
    a_sum = sum(a_list) or 1.0
    p_list = [a / a_sum for a in a_list]
    ess = (a_sum ** 2) / (sum(a * a for a in a_list) or 1.0)
    distinct_days = len({x[2]["date"] for x in top})
    distinct_codes = len({x[2]["code"] for x in top})
    avg_dist = fmean(x[0] for x in top)

    # Concentration diagnostics (GPT Section 1)
    code_freq: dict[str, int] = {}
    sec_freq: dict[str, int] = {}
    for _, _, s in top:
        code_freq[s["code"]] = code_freq.get(s["code"], 0) + 1
        sk = str(s.get("sector") or "未知")
        sec_freq[sk] = sec_freq.get(sk, 0) + 1
    max_same_code = max(code_freq.values()) if code_freq else 0
    max_same_sector_share = round(100.0 * max(sec_freq.values()) / len(top), 1) if sec_freq else 0.0
    pool_distinct_days = len({s["date"] for s in eligible})

    # Quality gate check (Chapter 8.4)
    meets_gate = (
        len(top) >= min(25, top_k)
        and distinct_days >= int(cfg["min_distinct_days"])
        and ess >= float(cfg["min_ess"])
    )
    credibility = "research_ok" if meets_gate else "low"
    miss_note = f"；缺失维度：{','.join(missing_groups)}" if missing_groups else ""
    credibility_note = (
        f"历史相似样本统计估计（{len(top)}样本 / {distinct_days}交易日 / ESS {ess:.1f} / 维度完整度 {feature_completeness_pct}%{miss_note}）"
        if meets_gate
        else f"低可信度（仅 {len(top)} 样本 / {distinct_days} 交易日 / ESS {ess:.1f} / 维度完整度 {feature_completeness_pct}%{miss_note}，不作为可靠概率）"
    )

    # Chapter 8.5: Next-day open up / flat / down empirical distribution
    p_up = sum(p for p, (_, _, s) in zip(p_list, top) if round(s["next_open"], 2) > round(s["ref_close"], 2))
    p_down = sum(p for p, (_, _, s) in zip(p_list, top) if round(s["next_open"], 2) < round(s["ref_close"], 2))
    p_flat = max(0.0, 1.0 - p_up - p_down)

    # Historical base-rate frequency baseline over all eligible samples (Section 6)
    n_elig = len(eligible)
    base_up = sum(1 for s in eligible if round(s["next_open"], 2) > round(s["ref_close"], 2)) / n_elig
    base_down = sum(1 for s in eligible if round(s["next_open"], 2) < round(s["ref_close"], 2)) / n_elig
    base_flat = max(0.0, 1.0 - base_up - base_down)

    # Chapter 9.2 & 9.3: ATR-normalized price distribution mapped to current stock
    c0 = float(target_feat["close"])
    a0 = float(target_feat["atr20"])
    lim_dn, lim_up, resolved_pct = resolve_limit_bounds(
        code, c0, name=name, limit_up=limit_up, limit_down=limit_down
    )
    o_stars, h_stars, l_stars, c_stars = [], [], [], []
    for _, _, s in top:
        o_star = float(actual_open) if actual_open is not None else (c0 + a0 * s["g_i"])
        o_stars.append(o_star)
        h_stars.append(o_star + a0 * s["u_i"])
        l_stars.append(o_star + a0 * s["l_i"])
        c_stars.append(o_star + a0 * s["r_i"])

    clip_notes = []

    def dist_quantiles(vals, label):
        p10, c1 = _round_and_clip(_weighted_quantile(vals, p_list, qcfg["lower"]), c0, resolved_pct, limit_down=lim_dn, limit_up=lim_up)
        p50, c2 = _round_and_clip(_weighted_quantile(vals, p_list, qcfg["median"]), c0, resolved_pct, limit_down=lim_dn, limit_up=lim_up)
        p90, c3 = _round_and_clip(_weighted_quantile(vals, p_list, qcfg["upper"]), c0, resolved_pct, limit_down=lim_dn, limit_up=lim_up)
        if c1 or c2 or c3:
            clip_notes.append(f"{label}已按证券涨跌停范围({lim_dn:.2f}~{lim_up:.2f})裁剪")
        return {"p10": p10, "p50": p50, "p90": p90}

    price_dist = {
        "open": (
            {"p10": round(float(actual_open), 2), "p50": round(float(actual_open), 2), "p90": round(float(actual_open), 2)}
            if actual_open is not None
            else dist_quantiles(o_stars, "开盘价")
        ),
        "high": dist_quantiles(h_stars, "最高价"),
        "low": dist_quantiles(l_stars, "最低价"),
        "close": dist_quantiles(c_stars, "收盘价"),
    }

    return {
        "credibility": credibility,
        "meets_gate": meets_gate,
        "credibility_note": credibility_note,
        "sample_count": len(top),
        "distinct_days": distinct_days,
        "distinct_codes": distinct_codes,
        "pool_size": n_elig,
        "pool_distinct_days": pool_distinct_days,
        "max_same_code_count": max_same_code,
        "max_same_sector_share_pct": max_same_sector_share,
        "ess": round(ess, 2),
        "avg_distance": round(avg_dist, 4),
        "active_feature_groups": active_groups,
        "missing_feature_groups": missing_groups,
        "feature_completeness_pct": feature_completeness_pct,
        "limit_bounds": {"limit_down": lim_dn, "limit_up": lim_up, "limit_pct": resolved_pct},
        "base_rate_open": {"up": round(base_up, 4), "flat": round(base_flat, 4), "down": round(base_down, 4)},
        "open_probabilities": (
            None
            if actual_open is not None
            else {
                "up": round(p_up, 4),
                "flat": round(p_flat, 4),
                "down": round(p_down, 4),
                "status": "empirical_uncalibrated" if meets_gate else "low_credibility_uncalibrated",
                "note": "历史相似样本统计估计，未经样本外校准前不作为实盘胜率保证",
            }
        ),
        "price_distribution": price_dist,
        "clip_notes": clip_notes,
        "top_samples": [
            {
                "code": s["code"],
                "date": s["date"],
                "next_date": s["next_date"],
                "distance": round(d, 4),
                "weight": round(p, 4),
                "g_atr": round(s["g_i"], 3),
                "r_atr": round(s["r_i"], 3),
            }
            for (d, _, s), p in zip(top[:10], p_list[:10])
        ],
    }


def _insufficient_result(target_feat: dict, reason: str) -> dict:
    c0 = float(target_feat.get("close") or 0.0)
    a0 = float(target_feat.get("atr20") or 0.0)
    lo = round(max(0.01, c0 - a0), 2) if c0 and a0 else c0
    hi = round(c0 + a0, 2) if c0 and a0 else c0
    return {
        "credibility": "insufficient",
        "meets_gate": False,
        "credibility_note": f"数据不足：{reason}（以下仅为 ATR 参考区间，不输出概率）",
        "sample_count": 0,
        "distinct_days": 0,
        "distinct_codes": 0,
        "ess": 0.0,
        "avg_distance": None,
        "open_probabilities": None,
        "price_distribution": {
            "open": {"p10": round(c0 - 0.3 * a0, 2), "p50": round(c0, 2), "p90": round(c0 + 0.3 * a0, 2)} if c0 else None,
            "high": {"p10": round(c0, 2), "p50": round(c0 + 0.6 * a0, 2), "p90": hi} if c0 else None,
            "low": {"p10": lo, "p50": round(c0 - 0.6 * a0, 2), "p90": round(c0, 2)} if c0 else None,
            "close": {"p10": lo, "p50": round(c0, 2), "p90": hi} if c0 else None,
        },
        "clip_notes": [],
        "top_samples": [],
    }


def research_composite_score(
    *,
    market_level: str,
    sector_rs: float | None,
    indicators: dict,
    rr_ratio: float | None,
    ann_clean: bool | None,
    executable: bool,
) -> dict:
    """Chapter 7.3 7-dimension composite condition score (0-100). NEVER a probability."""
    s_market = {"green": 85.0, "yellow": 55.0, "red": 15.0}.get(market_level, 30.0)
    s_sector = 50.0 if sector_rs is None else max(0.0, min(100.0, 50.0 + sector_rs * 500.0))

    ma = indicators.get("ma") or {}
    c = float(indicators.get("close") or 0.0)
    trend_pts = 50.0
    if ma.get("ma20") and ma.get("ma60"):
        trend_pts += 20.0 if ma["ma20"] >= ma["ma60"] else -20.0
    if ma.get("ma20") and c:
        trend_pts += 15.0 if c >= ma["ma20"] else -15.0
    macd_meta = indicators.get("macd_meta") or {}
    if macd_meta.get("cross") == "golden":
        trend_pts += 10.0
    elif macd_meta.get("cross") == "death":
        trend_pts -= 10.0
    s_trend = max(0.0, min(100.0, trend_pts))

    rv5 = indicators.get("rel_vol5")
    clv = (indicators.get("candle") or {}).get("clv", 0.5)
    s_vp = max(0.0, min(100.0, 50.0 + (clv - 0.5) * 40.0 + (10.0 if rv5 and 0.6 <= rv5 <= 1.2 else 0.0)))

    s_rr = 50.0 if rr_ratio is None else max(0.0, min(100.0, rr_ratio * 45.0))
    s_news = 80.0 if ann_clean is True else (20.0 if ann_clean is False else 40.0)
    s_exec = 85.0 if executable else 25.0

    sub = {
        "market": round(s_market, 1),
        "sector": round(s_sector, 1),
        "trend": round(s_trend, 1),
        "volume_price": round(s_vp, 1),
        "levels_rr": round(s_rr, 1),
        "fundamental_news": round(s_news, 1),
        "execution": round(s_exec, 1),
    }
    total = sum(SCORE_WEIGHTS[k] * sub[k] for k in SCORE_WEIGHTS)
    return {
        "score": round(total, 1),
        "sub_scores": sub,
        "weights": dict(SCORE_WEIGHTS),
        "note": "仅表示条件匹配度评分（0-100），不代表上涨概率；硬性风控独立否决",
    }
