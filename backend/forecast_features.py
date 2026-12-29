"""Point-in-time daily evidence. No voting, orders, network or hidden imputation."""

from datetime import date
from math import isfinite
from statistics import fmean, pstdev
from .ledger import next_day, trading

VERSION = "daily-wilder-1"


def valid(x):
    return type(x) in (float, int) and isfinite(x)


def close_location(high, low, close):
    if (
        all(valid(x) for x in (high, low, close))
        and high > low > 0
        and low <= close <= high
    ):
        return (close - low) / (high - low)


def classify_gap(open_ticks, ref_ticks):
    if all(type(x) is int and x > 0 for x in (open_ticks, ref_ticks)):
        return (
            "up"
            if open_ticks > ref_ticks
            else "down"
            if open_ticks < ref_ticks
            else "flat"
        )


def wilder(seq, n):
    if len(seq) < n:
        return
    avg = fmean(seq[:n])
    for x in seq[n:]:
        avg += (x - avg) / n
    return avg


def confirmed(rows, cutoff):
    # Only a contiguous suffix of completed, valid candles. Never bridge unknown sessions.
    tail = []
    for b in rows:
        d = b.get("date", "")
        if d > cutoff:
            continue
        o, h, l, c = [b.get(k) for k in ("open", "high", "low", "close")]
        if (
            not trading(d)
            or not all(valid(x) and x > 0 for x in (o, h, l, c))
            or not l <= min(o, c) <= max(o, c) <= h
            or b.get("suspended")
            or b.get("is_demo")
            or b.get("complete") is False
            or not valid(b.get("volume"))
            or b["volume"] <= 0
        ):
            tail = []
            continue
        if tail and next_day(tail[-1]["date"]) != d:
            tail = []
        tail.append(b)
    return tail if tail and tail[-1]["date"] == cutoff else []


def features(rows, cutoff):
    bars = confirmed(rows, cutoff)
    if not bars:
        return {}
    b = bars[-1]
    c = [x["close"] for x in bars]
    out = dict(
        version=VERSION,
        date=cutoff,
        n=len(c),
        close=c[-1],
        prev=c[-2] if len(c) > 1 else None,
        location=close_location(b["high"], b["low"], c[-1]),
    )
    for k in ("high", "low", "open", "volume"):
        out[k] = b[k]
    diff = b["high"] - b["low"]
    if diff:
        out.update(
            body=abs(c[-1] - b["open"]) / diff,
            upper=(b["high"] - max(c[-1], b["open"])) / diff,
            lower=(min(c[-1], b["open"]) - b["low"]) / diff,
        )
    for n in (5, 10, 20, 60):
        if len(c) >= n:
            ma = fmean(c[-n:])
            out[f"ma{n}"] = ma
            out[f"distance{n}"] = c[-1] / ma - 1
            if len(c) > n:
                out[f"slope{n}"] = (c[-1] - c[-n - 1]) / n
    for n in (5, 10, 20, 55, 60):
        if len(c) > n:
            prior = bars[-n - 1 : -1]
            out[f"high{n}"] = max(x["high"] for x in prior)
            out[f"low{n}"] = min(x["low"] for x in prior)
    tr = [max(x["high"], p) - min(x["low"], p) for x, p in zip(bars[1:], c)]
    for n in (14, 20):
        out[f"atr{n}"] = wilder(tr, n)
    delta = [a - p for a, p in zip(c[1:], c)]
    if len(delta) >= 14:
        up = wilder([max(d, 0) for d in delta], 14)
        down = wilder([max(-d, 0) for d in delta], 14)
        out["rsi14"] = 100 * up / (up + down) if up + down else None
    if len(c) >= 20:
        m = out["ma20"]
        w = 2 * pstdev(c[-20:])
        out.update(
            boll_low=m - w,
            boll_high=m + w,
            width=2 * w / m,
            pct_b=(c[-1] - m + w) / (2 * w) if w else None,
        )
        if len(c) > 20:
            out["volume_ratio"] = b["volume"] / fmean(x["volume"] for x in bars[-21:-1])
    fast = slow = c[0]
    dea = hist = 0
    k = d = 50
    for i, x in enumerate(c):
        fast += (x - fast) * 2 / 13
        slow += (x - slow) * 2 / 27
        dif = fast - slow
        dea += (dif - dea) * 0.2
        previous, hist = hist, 2 * (dif - dea)
        if i >= 8:
            window = bars[i - 8 : i + 1]
            upper = max(y["high"] for y in window)
            lower = min(y["low"] for y in window)
            if upper > lower:
                k = (2 * k + 100 * (x - lower) / (upper - lower)) / 3
                d = (2 * d + k) / 3
                out.update(k=k, d=d, j=3 * k - 2 * d)
            else:
                out.update(k=None, d=None, j=None)
    if len(c) >= 35:
        out.update(dif=dif, dea=dea, macd=hist, macd_change=hist - previous)
    return out


def missing_states(f, bars):
    last = bars[-1] if bars else {}
    return dict(
        daily="已确认" if f else "日线缺失或未确认",
        volume="已确认" if last.get("volume") else "成交量缺失",
        macd="已计算" if f.get("macd") is not None else "MACD 样本不足",
        rsi="已计算" if f.get("rsi14") is not None else "RSI 样本不足",
        boll="已计算" if f.get("boll_high") is not None else "BOLL 样本不足",
        atr="已计算" if f.get("atr14") is not None else "ATR 样本不足",
        kdj="已计算" if f.get("k") is not None else "KDJ 样本不足",
    )


def weekly(bars, cutoff):
    done = confirmed(bars, cutoff)
    weeks = []
    current = None
    for bar in done:
        stamp = bar["date"]
        iso = date.fromisoformat(stamp).isocalendar()
        key = f"{iso[0]}-W{iso[1]:02d}"
        if current is None or current["key"] != key:
            if current:
                weeks.append(current)
            current = dict(
                key=key,
                start=stamp,
                end=stamp,
                open=bar["open"],
                high=bar["high"],
                low=bar["low"],
                close=bar["close"],
                volume=bar["volume"],
                complete=False,
            )
        else:
            current["end"] = stamp
            current["high"] = max(current["high"], bar["high"])
            current["low"] = min(current["low"], bar["low"])
            current["close"] = bar["close"]
            current["volume"] += bar["volume"]
    if current:
        current["complete"] = date.fromisoformat(current["end"]).weekday() == 4 or current["end"] != cutoff
        weeks.append(current)
    return weeks[-8:]


def coach(f, gate, blocks):
    facts = []

    def fact(key, text, caution, side="neutral"):
        if f.get(key) is not None:
            facts.append(
                dict(
                    key=key,
                    observed=f[key],
                    date=f["date"],
                    explanation=text,
                    caveat=caution,
                    orientation=side,
                )
            )

    trend = "未知"
    if "slope60" in f:
        up = f["close"] > f["ma20"] > f["ma60"] and f["slope20"] > 0
        down = f["close"] < f["ma20"] < f["ma60"] and f["slope20"] < 0
        trend = "偏强" if up else "偏弱" if down else "均线信号混合"
        fact(
            "ma20",
            f"收盘 {f['close']:.2f}，MA60 为 {f['ma60']:.2f}，MA20 日变化 {f['slope20']:+.3f}",
            "均线滞后，下一完整交易日再看能否站稳",
            "support" if up else "oppose" if down else "neutral",
        )
    fact(
        "location",
        "收盘在当天振幅中的位置，0 接近最低，1 接近最高",
        "单根影线不能确认反转",
    )
    fact(
        "high20",
        "此前 20 个交易日最高，观察上方抛压",
        "唐奇安通道与突破规则同源，不能重复加分",
    )
    fact("low5", "前五日最低，是结构参照", "跌势中低点可继续下移，等待真实分钟企稳")
    if f.get("volume_ratio") is not None:
        fact(
            "volume_ratio",
            "当日成交量 ÷ 此前 20 个完整交易日均量",
            "缩量也可能是交易清淡，不推断主力意图",
        )
    return dict(
        trend=trend,
        market=gate,
        facts=facts,
        reasons=blocks,
        next=[
            "偏强需回收均价且连续完整分钟企稳，再看公告与资金。",
            "横盘时继续观察量价，触带不等于成交。",
            "破位后核对当日作废记录，不以降止损恢复机会。",
        ],
        missing=["历史行业强弱", "点时公告", "分钟连续性待终审"],
    )
