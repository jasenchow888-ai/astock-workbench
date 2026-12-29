"""Four-strategy research pipeline. Fixture runs never become live profit claims."""

from collections import defaultdict
from datetime import datetime

from backend.forecast_features import classify_gap
from backend.strategies import compute_indicators
from research.contract import validate_dataset
from research.replay import simulate

STRATEGIES = ("v1_ultrashort", "v2_slowbull", "minervini_vcp", "rps_leader_dip")
NOTE = "仅完成研究回放/验证流水线与夹具测试，尚无真实样本外盈利结论"


def _bars_until(rows, code, day):
    return [
        dict(
            date=r["date"],
            open=r["open"],
            high=r["high"],
            low=r["low"],
            close=r["close"],
            volume=r["volume"],
        )
        for r in rows
        if r["code"] == code and r["date"] <= day
    ]


def _match(strategy, ind, rps):
    close = ind["close"]
    vr = ind.get("v_ratio")
    if strategy == "v1_ultrashort":
        ma_ref = ind["ma10"]
        near = ma_ref > 0 and ma_ref * 0.982 <= close <= ma_ref * 1.03
        return vr is not None and ind["ma20"] >= ind["ma60"] * 0.98 and (near or vr <= 1.05)
    if strategy == "v2_slowbull":
        near = ind["ma10"] > 0 and ind["ma10"] * 0.982 <= close <= ind["ma10"] * 1.03
        mode_a = ind["ma20"] > ind["ma60"] and near and close >= ind["open"]
        hi20 = ind.get("hi20_prev")
        mode_b = hi20 is not None and close > hi20 and vr is not None and 1.2 <= vr <= 2.5
        return mode_a or mode_b
    if strategy == "minervini_vcp":
        return ind.get("vcp_ratio", 1) <= 0.85 and ind["ma20"] >= ind["ma60"]
    if strategy == "rps_leader_dip":
        return rps >= 70 and ind["ma10"] >= ind["ma20"] * 0.98
    return False


def generate_decisions(data, strategy):
    by_day = defaultdict(list)
    for bar in data["raw_prices"]:
        by_day[bar["date"]].append(bar)
    universe = {(u["code"], u["as_of"][:10]) for u in data["universe"]}
    decisions = []
    for day in sorted(by_day):
        scored = []
        for bar in by_day[day]:
            if universe and (bar["code"], day) not in universe and not any(
                u["code"] == bar["code"] and u["as_of"][:10] <= day for u in data["universe"]
            ):
                continue
            bars = _bars_until(data["raw_prices"], bar["code"], day)
            if len(bars) < 60:
                continue
            ind = compute_indicators(bars)
            scored.append((bar, ind))
        rets = sorted(x[1].get("ret60") or 0 for x in scored)
        for bar, ind in scored:
            rps = 50.0
            if rets:
                rps = round(100.0 * (sum(1 for x in rets if x <= (ind.get("ret60") or 0)) / len(rets)), 1)
            if not _match(strategy, ind, rps):
                continue
            decisions.append(
                dict(
                    strategy=strategy,
                    code=bar["code"],
                    day=day,
                    decision_time=day + " 14:49:00",
                    features_as_of=day + " 14:49:00",
                    close=bar["close"],
                    rps=rps,
                )
            )
    return decisions


def _quote_after(data, code, day, hhmm="09:56:00"):
    for row in data["minutes"]:
        if row.get("code") == code and row.get("date") == day and row.get("time", "") >= hhmm:
            return row
    return None


def decisions_to_events(data, decisions, cfg):
    events = []
    skipped = []
    for i, d in enumerate(decisions):
        nxt = None
        days = sorted({b["date"] for b in data["raw_prices"] if b["code"] == d["code"] and b["date"] > d["day"]})
        if days:
            nxt = days[0]
        quote = _quote_after(data, d["code"], nxt) if nxt else None
        if not quote or not quote.get("verified") or quote.get("bid_ticks") is None:
            skipped.append(dict(code=d["code"], day=d["day"], reason="次日盘口或分钟未核实"))
            continue
        close_ticks = int(round(d["close"] * 100))
        events.append(
            dict(
                id=f"{d['strategy']}-{d['code']}-{d['day']}-b",
                quote_time=nxt + " " + quote["time"],
                decision_time=d["decision_time"],
                features_as_of=d["features_as_of"],
                code=d["code"],
                side="buy",
                qty=100,
                verified=True,
                suspended=bool(quote.get("suspended")),
                limit_locked=bool(quote.get("limit_locked")),
                bid_ticks=quote["bid_ticks"],
                ask_ticks=quote["ask_ticks"],
                displayed_qty=quote.get("displayed_qty") or 0,
                hard_ticks=int(round(close_ticks * 0.925)),
                target_ticks=int(round(close_ticks * 1.10)),
                max_ticks=quote["ask_ticks"],
                final_pass=True,
            )
        )
    return events, skipped


def walk_forward_dates(days):
    days = sorted(set(days))
    if len(days) < 5:
        return dict(train=[], calibrate=[], test=[], purged=[])
    n = len(days)
    train, cal, test = days[: n // 2], days[n // 2 : (3 * n) // 4], days[(3 * n) // 4 :]
    purged = []
    if train and cal:
        purged.append(train[-1])
    if cal and test:
        purged.append(cal[-1])
    return dict(train=train, calibrate=cal, test=test, purged=purged)


def baseline_cash(cfg):
    return dict(name="现金对照", net_realized=0.0, cash=cfg["total_asset"], trades=0)


def stress(events, cfg, fee, trading):
    out = {}
    for slip in (1, 2, 3):
        out[f"slippage_{slip}"] = simulate(events, cfg, fee, trading, slippage_ticks=slip)
    return out


def calibration(data):
    labels = []
    refs = {(r["code"], r["day"]): r for r in data["corporate_actions"]}
    bars = {(b["code"], b["date"]): b for b in data["raw_prices"]}
    for (code, day), bar in bars.items():
        nxt = min((d for c, d in bars if c == code and d > day), default=None)
        if not nxt:
            continue
        action = refs.get((code, day)) or refs.get((code, nxt))
        ref = None
        if action and action.get("kind") != "none":
            ref = action.get("exchange_reference")
        elif bar.get("raw"):
            ref = int(round(bar["close"] * 100))
        label = classify_gap(int(round(bars[(code, nxt)]["open"] * 100)), ref)
        if label:
            labels.append(label)
    counts = {k: labels.count(k) for k in ("up", "flat", "down")}
    return dict(
        samples=len(labels),
        counts=counts,
        probability_status="unavailable",
        log_loss=None,
        brier=None,
        note="无校准模型时只保留已核实标签计数，不输出概率",
    )


def run_study(data, cfg, fee, trading):
    meta = validate_dataset(data)
    folds = walk_forward_dates(b["date"] for b in data["raw_prices"])
    strategies = {}
    for name in STRATEGIES:
        decisions = generate_decisions(data, name)
        events, skipped = decisions_to_events(data, decisions, cfg)
        replay = simulate(events, cfg, fee, trading) if events else dict(closed_sales=0, net_realized=0, rejected={}, remaining={})
        strategies[name] = dict(
            decisions=len(decisions),
            events=len(events),
            skipped=skipped,
            replay=replay,
            stress=stress(events, cfg, fee, trading) if events else {},
        )
    real_oos = meta["license"] == "authorized" and not meta["fixture"] and bool(folds["test"])
    return dict(
        contract=meta,
        folds=folds,
        strategies=strategies,
        baseline=baseline_cash(cfg),
        calibration=calibration(data),
        probability_status="unavailable",
        profit_conclusion="unavailable" if not real_oos else "pending_independent_review",
        note=NOTE if not real_oos else "已接入授权样本，仍须独立验收后才能讨论样本外结论",
        generated_at=datetime.now().isoformat(timespec="seconds"),
    )
