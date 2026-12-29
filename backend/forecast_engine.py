"""Evidence-mode next-day assessment. Probabilities stay closed without calibration."""

from .forecast_features import classify_gap, close_location, features, confirmed
from . import db, ledger, portfolio_risk


MIN_VALIDATED = 60
MIN_DAYS = 20


def ticks(price):
    if price is None:
        return None
    return int(round(float(price) * 100))


def overnight_counts(rows):
    labels = []
    for row in rows:
        if not row.get("verified_raw"):
            continue
        ref = row.get("exchange_reference") if row.get("corporate_action") else row.get("prior_close_ticks")
        if row.get("corporate_action") and not row.get("exchange_reference"):
            continue
        label = classify_gap(row.get("open_ticks"), ref)
        if label:
            labels.append(label)
    return {k: labels.count(k) for k in ("up", "flat", "down")} | {"samples": len(labels)}


def evaluate(code, now=None, bars=None, minutes=None, raw_history=None):
    from .market_data import local_holding_bars, now_beijing, latest_cn_trading_date

    now = now or now_beijing()
    day = str(now.date())
    bars = bars if bars is not None else local_holding_bars(code, 180)
    final = db.get_meta("kline_finalized_dates", {}).get(code)
    expected = str(latest_cn_trading_date(now.date(), include_today=now.hour >= 15))
    cutoff = min(expected, final or expected)
    done = confirmed(bars, cutoff) if cutoff else []
    feat = features(bars, cutoff) if done else {}
    target = ledger.next_day(cutoff) if cutoff else None
    counts = overnight_counts(raw_history or [])
    validation = db_validation()
    probability_status = "unavailable"
    probabilities = None
    if (
        validation["validated_samples"] >= MIN_VALIDATED
        and validation["distinct_days"] >= MIN_DAYS
        and validation.get("calibrated")
    ):
        probability_status = "validated_model"
    cash = portfolio_risk.cash_trust()
    last = done[-1] if done else {}
    support, oppose = [], []
    if feat.get("ma20") and feat.get("close"):
        (support if feat["close"] >= feat["ma20"] else oppose).append(
            dict(name="收盘相对MA20", value=feat["close"], ref=feat["ma20"], as_of=cutoff)
        )
    if feat.get("location") is not None:
        (support if feat["location"] >= 0.5 else oppose).append(
            dict(name="收盘位置", value=round(feat["location"], 3), as_of=cutoff)
        )
    return dict(
        code=code,
        day=cutoff,
        target=target,
        as_of=now.isoformat(timespec="seconds"),
        reference=feat.get("close"),
        probability_status=probability_status,
        probabilities=probabilities,
        probability_note="暂无可靠概率",
        historical_counts=counts if counts["samples"] else None,
        historical_note="仅展示已核实原始开盘计数，不是预测概率" if counts["samples"] else "缺少已核实原始隔夜样本",
        factors=dict(support=support[:3], oppose=oppose[:3]),
        levels=dict(
            close=feat.get("close"),
            high20=feat.get("high20"),
            low5=feat.get("low5"),
            location=close_location(last.get("high"), last.get("low"), last.get("close")) if last else None,
        ),
        cash=cash,
        overnight_risk="新仓 T+1 锁定，跳空和跌停可能超过计划预算",
        validation=validation,
        minutes_known=bool(minutes),
        ai_required=False,
    )


def db_validation():
    from .review import validation

    base = validation()
    labeled = 0
    days = set()
    try:
        with db.get_conn() as c:
            rows = c.execute(
                "SELECT day,result FROM forecast_outcomes WHERE result IS NOT NULL"
            ).fetchall()
        import json

        for day, raw in rows:
            item = json.loads(raw)
            if item.get("label") in ("up", "flat", "down"):
                labeled += 1
                days.add(day)
    except Exception:
        pass
    base.update(
        validated_samples=labeled,
        distinct_days=len(days),
        calibrated=False,
        probability_status="unavailable",
        min_samples=MIN_VALIDATED,
        min_days=MIN_DAYS,
    )
    return base


def morning_outcome(open_price, ref_price, minutes, corporate_action=False, exchange_reference=None):
    ref = exchange_reference if corporate_action else ref_price
    label = classify_gap(ticks(open_price), ticks(ref))
    at_0945 = None
    high = low = None
    if minutes:
        window = [m for m in minutes if "09:30" <= str(m.get("time", ""))[:5] <= "09:45"]
        exact = [
            m for m in window
            if str(m.get("time", ""))[:5] == "09:45" and m.get("complete", True)
        ]
        if exact:
            at_0945 = exact[-1].get("close") or exact[-1].get("price")
        if window:
            highs = [m.get("high") for m in window if m.get("high") is not None]
            lows = [m.get("low") for m in window if m.get("low") is not None]
            high = max(highs) if highs else None
            low = min(lows) if lows else None
    return dict(
        open=open_price,
        reference=ref,
        label=label if open_price and ref else None,
        at_0945=at_0945,
        morning_high=high,
        morning_low=low,
        reason=None
        if label
        else ("除权参考未知" if corporate_action and not exchange_reference else "开盘或参考价未知"),
    )
