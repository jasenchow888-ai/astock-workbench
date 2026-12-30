"""Unified technical indicator engine (Chapter 5 single source of truth).

All screener, monitor, similarity, trajectory, and coach modules share these exact
point-in-time formulas with zero look-ahead bias.
"""

from math import isfinite, sqrt
from statistics import fmean

from .model_config import INDICATOR_CONFIG


def _ok(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(x)


def sma_series(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    acc = 0.0
    for i, v in enumerate(values):
        acc += v
        if i >= n:
            acc -= values[i - n]
        out.append(round(acc / n, 4) if i >= n - 1 else None)
    return out


def ema_series(values: list[float], n: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (n + 1.0)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(alpha * float(v) + (1.0 - alpha) * out[-1])
    return out


def wilder_smooth(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < n or n <= 0:
        return out
    prev = sum(values[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(values)):
        prev = ((n - 1) * prev + values[i]) / n
        out[i] = prev
    return out


def compute_macd(closes: list[float]) -> dict:
    fast = INDICATOR_CONFIG["macd_fast"]
    slow = INDICATOR_CONFIG["macd_slow"]
    sig = INDICATOR_CONFIG["macd_signal"]
    if len(closes) < slow:
        return {
            "dif": [],
            "dea": [],
            "hist": [],
            "latest": None,
            "cross": "none",
            "zero_axis": "unknown",
            "divergence": "none",
        }
    e_fast = ema_series(closes, fast)
    e_slow = ema_series(closes, slow)
    dif = [round(a - b, 4) for a, b in zip(e_fast, e_slow)]
    dea = [round(x, 4) for x in ema_series(dif, sig)]
    hist = [round(2.0 * (a - b), 4) for a, b in zip(dif, dea)]
    cross = "none"
    if len(dif) >= 2:
        if dif[-2] <= dea[-2] and dif[-1] > dea[-1]:
            cross = "golden"
        elif dif[-2] >= dea[-2] and dif[-1] < dea[-1]:
            cross = "death"
    zero_axis = "above" if dif[-1] > 0 else ("below" if dif[-1] < 0 else "at_zero")

    # Confirmed local-extremum divergence only (uses bars up to index -2 so latest pivot is confirmed)
    divergence = "none"
    if len(closes) >= 20:
        lo_pivots = [
            i for i in range(2, len(closes) - 1)
            if closes[i] <= closes[i - 1] and closes[i] <= closes[i + 1]
        ]
        hi_pivots = [
            i for i in range(2, len(closes) - 1)
            if closes[i] >= closes[i - 1] and closes[i] >= closes[i + 1]
        ]
        if len(lo_pivots) >= 2:
            p1, p2 = lo_pivots[-2], lo_pivots[-1]
            if closes[p2] < closes[p1] and dif[p2] > dif[p1]:
                divergence = "bullish_confirmed"
        if divergence == "none" and len(hi_pivots) >= 2:
            p1, p2 = hi_pivots[-2], hi_pivots[-1]
            if closes[p2] > closes[p1] and dif[p2] < dif[p1]:
                divergence = "bearish_confirmed"

    return {
        "dif": dif,
        "dea": dea,
        "hist": hist,
        "latest": {"dif": dif[-1], "dea": dea[-1], "hist": hist[-1]},
        "cross": cross,
        "zero_axis": zero_axis,
        "divergence": divergence,
    }


def compute_rsi(closes: list[float], n: int) -> float | None:
    if len(closes) <= n:
        return None
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, len(closes))]
    avg_g = wilder_smooth(gains, n)[-1]
    avg_l = wilder_smooth(losses, n)[-1]
    if avg_g is None or avg_l is None:
        return None
    if avg_l == 0.0:
        return 100.0 if avg_g > 0 else 50.0
    rs = avg_g / avg_l
    return round(100.0 - 100.0 / (1.0 + rs), 2)


def compute_kdj(bars: list[dict], n: int | None = None) -> dict | None:
    n = n or INDICATOR_CONFIG["kdj_n"]
    if len(bars) < n:
        return None
    k = d = 50.0
    for i in range(n - 1, len(bars)):
        window = bars[i - n + 1 : i + 1]
        llv = min(float(b["low"]) for b in window)
        hhv = max(float(b["high"]) for b in window)
        c = float(bars[i]["close"])
        rsv = 50.0 if hhv <= llv else 100.0 * (c - llv) / (hhv - llv)
        k = (2.0 / 3.0) * k + (1.0 / 3.0) * rsv
        d = (2.0 / 3.0) * d + (1.0 / 3.0) * k
    j = 3.0 * k - 2.0 * d
    return {"k": round(k, 2), "d": round(d, 2), "j": round(j, 2)}


def compute_boll(closes: list[float], n: int | None = None, k: float | None = None) -> dict | None:
    n = n or INDICATOR_CONFIG["boll_n"]
    k = k or INDICATOR_CONFIG["boll_k"]
    if len(closes) < n:
        return None
    win = closes[-n:]
    mb = fmean(win)
    var = sum((x - mb) ** 2 for x in win) / n
    sd = sqrt(var)
    up = mb + k * sd
    dn = mb - k * sd
    bw = (up - dn) / mb if mb > 0 else 0.0
    pct_b = (closes[-1] - dn) / (up - dn) if up > dn else 0.5
    return {
        "mb": round(mb, 4),
        "up": round(up, 4),
        "dn": round(dn, 4),
        "bandwidth": round(bw, 4),
        "pct_b": round(pct_b, 4),
    }


def compute_atr(bars: list[dict], n: int | None = None) -> dict:
    n = n or INDICATOR_CONFIG["atr_n"]
    if len(bars) < n + 1:
        return {"atr": None, "atrp": None}
    trs = []
    for i in range(1, len(bars)):
        h = float(bars[i]["high"])
        l = float(bars[i]["low"])
        pc = float(bars[i - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    smoothed = wilder_smooth(trs, n)[-1]
    c = float(bars[-1]["close"])
    if smoothed is None or c <= 0:
        return {"atr": None, "atrp": None}
    return {"atr": round(smoothed, 4), "atrp": round(smoothed / c, 4)}


def compute_donchian(bars: list[dict], n: int) -> dict | None:
    """Strict Donchian channel over the prior N complete bars (excludes current bar)."""
    if len(bars) < n + 1:
        return None
    prior = bars[-(n + 1) : -1]
    hi = max(float(b["high"]) for b in prior)
    lo = min(float(b["low"]) for b in prior)
    return {"upper": round(hi, 4), "lower": round(lo, 4), "mid": round((hi + lo) / 2.0, 4)}


def compute_vwap(points: list[dict]) -> dict:
    """Compute intraday VWAP from minute bars/points. Marks estimated if amount missing."""
    total_amt = 0.0
    total_vol = 0.0
    has_real_amt = True
    for pt in points or []:
        vol = float(pt.get("volume") or 0.0)
        if vol <= 0:
            continue
        amt = pt.get("amount")
        if _ok(amt) and amt > 0:
            total_amt += float(amt)
            total_vol += vol
        else:
            has_real_amt = False
            h = float(pt.get("high") or pt.get("price") or pt.get("close") or 0.0)
            l = float(pt.get("low") or pt.get("price") or pt.get("close") or 0.0)
            c = float(pt.get("close") or pt.get("price") or 0.0)
            tp = (h + l + c) / 3.0 if h and l and c else c
            total_amt += tp * vol
            total_vol += vol
    if total_vol <= 0:
        return {"vwap": None, "estimated": True}
    vwap = total_amt / total_vol
    # Guard against lot (100 shares) vs share unit mismatch: if vwap is ~100x price, normalize
    ref_px = next((float(p.get("close") or p.get("price") or 0) for p in reversed(points or []) if p.get("close") or p.get("price")), 0.0)
    if ref_px > 0 and vwap > ref_px * 20:
        vwap /= 100.0
    return {"vwap": round(vwap, 4), "estimated": not has_real_amt}


def compute_candle_geometry(bar: dict, prev_close: float | None = None) -> dict:
    o = float(bar["open"])
    h = float(bar["high"])
    l = float(bar["low"])
    c = float(bar["close"])
    rng = h - l
    if rng > 0:
        clv = (c - l) / rng
        body = abs(c - o) / rng
        upper = (h - max(o, c)) / rng
        lower = (min(o, c) - l) / rng
    else:
        clv = 0.5
        body = 0.0
        upper = 0.0
        lower = 0.0
    ref = prev_close if _ok(prev_close) and prev_close > 0 else o
    chg_pct = ((c - ref) / ref * 100.0) if ref > 0 else 0.0
    amp_pct = (rng / ref * 100.0) if ref > 0 else 0.0
    return {
        "clv": round(clv, 4),
        "body_ratio": round(body, 4),
        "upper_shadow": round(upper, 4),
        "lower_shadow": round(lower, 4),
        "chg_pct": round(chg_pct, 3),
        "amplitude_pct": round(amp_pct, 3),
    }


def compute_all(bars: list[dict]) -> dict:
    """Compute complete unified indicator snapshot at the final bar of `bars`."""
    if not bars:
        return {}
    closes = [float(b["close"]) for b in bars]
    vols = [float(b.get("volume") or 0.0) for b in bars]
    c = closes[-1]
    prev_c = closes[-2] if len(closes) >= 2 else None

    ma_vals = {}
    ma_slopes = {}
    ma_bias = {}
    k_slope = INDICATOR_CONFIG["ma_slope_lookback"]
    for n in INDICATOR_CONFIG["ma_periods"]:
        series = sma_series(closes, n)
        cur = series[-1]
        ma_vals[f"ma{n}"] = cur
        ma_bias[f"bias{n}"] = round((c - cur) / cur, 4) if cur and cur > 0 else None
        if cur and len(series) > k_slope and series[-1 - k_slope]:
            prev_ma = series[-1 - k_slope]
            ma_slopes[f"slope{n}"] = round((cur - prev_ma) / prev_ma, 4) if prev_ma > 0 else None
        else:
            ma_slopes[f"slope{n}"] = None

    macd = compute_macd(closes)
    rsis = {f"rsi{n}": compute_rsi(closes, n) for n in INDICATOR_CONFIG["rsi_periods"]}
    kdj = compute_kdj(bars)
    boll = compute_boll(closes)
    atr = compute_atr(bars)
    donchian = {f"d{n}": compute_donchian(bars, n) for n in INDICATOR_CONFIG["donchian_periods"]}
    candle = compute_candle_geometry(bars[-1], prev_c)

    # Multi-horizon returns
    rets = {}
    for horizon in (3, 5, 10, 20):
        if len(closes) > horizon and closes[-1 - horizon] > 0:
            rets[f"ret{horizon}"] = round((c - closes[-1 - horizon]) / closes[-1 - horizon], 4)
        else:
            rets[f"ret{horizon}"] = None

    # Relative volume (against prior 5 & 20 bars, excluding current)
    rel_vol5 = None
    if len(vols) >= 6:
        avg5 = fmean(vols[-6:-1])
        rel_vol5 = round(vols[-1] / avg5, 3) if avg5 > 0 else None
    rel_vol20 = None
    if len(vols) >= 21:
        avg20 = fmean(vols[-21:-1])
        rel_vol20 = round(vols[-1] / avg20, 3) if avg20 > 0 else None

    return {
        "date": bars[-1].get("date"),
        "close": c,
        "ma": ma_vals,
        "ma_slopes": ma_slopes,
        "ma_bias": ma_bias,
        "macd": macd["latest"],
        "macd_meta": {
            "cross": macd["cross"],
            "zero_axis": macd["zero_axis"],
            "divergence": macd["divergence"],
        },
        "rsi": rsis,
        "kdj": kdj,
        "boll": boll,
        "atr20": atr["atr"],
        "atrp": atr["atrp"],
        "donchian": donchian,
        "candle": candle,
        "returns": rets,
        "rel_vol5": rel_vol5,
        "rel_vol20": rel_vol20,
    }


def compute_chart_series(bars: list[dict]) -> dict:
    """Return aligned per-bar MA5/10/20/30/60, VMA5/10, and MACD arrays for chart.js."""
    closes = [float(b["close"]) for b in bars]
    vols = [float(b.get("volume") or 0.0) for b in bars]
    macd = compute_macd(closes)
    return {
        "ma": {
            "ma5": sma_series(closes, 5),
            "ma10": sma_series(closes, 10),
            "ma20": sma_series(closes, 20),
            "ma30": sma_series(closes, 30),
            "ma60": sma_series(closes, 60),
            "vma5": sma_series(vols, 5),
            "vma10": sma_series(vols, 10),
        },
        "macd": {
            "dif": macd["dif"],
            "dea": macd["dea"],
            "hist": macd["hist"],
        },
    }
