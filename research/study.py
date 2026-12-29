"""Four-strategy research pipeline. Fixture runs never become live profit claims."""

from collections import defaultdict
from datetime import datetime

from backend.forecast_features import classify_gap
from backend.strategies import compute_indicators
from research.contract import validate_dataset
from research.replay import simulate

STRATEGIES = ("v1_ultrashort", "v2_slowbull", "minervini_vcp", "rps_leader_dip")
NOTE = "仅完成研究回放/验证流水线与夹具测试，尚无真实样本外盈利结论"


def _bars_until(rows, code, day, actions=None):
    raw_bars = [
        dict(
            date=r["date"],
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=float(r["volume"]),
        )
        for r in rows
        if r["code"] == code and r["date"] <= day
    ]
    if not actions or not raw_bars:
        return raw_bars
    # Point-in-time backward adjustment: only apply corporate actions on or before decision day
    # to bars strictly before each action's ex-date, never using future corporate actions.
    relevant = [
        a for a in actions
        if a.get("code") == code and a.get("day", "") <= day and a.get("kind") in ("bonus", "split")
    ]
    if not relevant:
        return raw_bars
    adjusted = []
    for bar in raw_bars:
        factor = 1.0
        for act in relevant:
            if bar["date"] < act["day"]:
                num = float(act.get("qty_num") or 0)
                den = float(act.get("qty_den") or 1)
                if den > 0 and num > 0:
                    if act["kind"] == "bonus":
                        factor *= den / (den + num)
                    elif act["kind"] == "split":
                        factor *= den / num
        adjusted.append(
            dict(
                date=bar["date"],
                open=round(bar["open"] * factor, 4),
                high=round(bar["high"] * factor, 4),
                low=round(bar["low"] * factor, 4),
                close=round(bar["close"] * factor, 4),
                volume=bar["volume"] / factor if factor > 0 else bar["volume"],
            )
        )
    return adjusted


_RISK_ANN_WORDS = ("减持", "立案", "问询", "ST", "退市", "违规", "处罚", "亏损", "质押")


def _has_announcement_risk(announcements, code, day):
    if not announcements:
        return False
    cur = datetime.fromisoformat(day).date()
    for a in announcements:
        if a.get("code") != code:
            continue
        ad = str(a.get("date") or a.get("as_of") or "")[:10]
        if not ad or ad > day:
            continue
        try:
            delta = (cur - datetime.fromisoformat(ad).date()).days
        except Exception:
            continue
        if 0 <= delta <= 30:
            title = str(a.get("title") or "")
            if a.get("risk") or any(w in title for w in _RISK_ANN_WORDS):
                return True
    return False


def _match(strategy, ind, rps):
    close = ind["close"]
    vr = ind.get("v_ratio")
    if strategy == "v1_ultrashort":
        ma_ref = ind["ma10"]
        near = ma_ref > 0 and ma_ref * 0.982 <= close <= ma_ref * 1.03
        return vr is not None and ind["ma20"] >= ind["ma60"] * 0.98 and (near or vr <= 1.05)
    if strategy == "v2_slowbull":
        near = ind["ma20"] > 0 and ind["ma20"] * 0.982 <= close <= ind["ma20"] * 1.03
        mode_a = ind["ma20"] > ind["ma60"] and near and close >= ind["open"]
        hi20 = ind.get("hi20_prev")
        mode_b = hi20 is not None and close > hi20 and vr is not None and 1.2 <= vr <= 2.5
        return mode_a or mode_b
    if strategy == "minervini_vcp":
        return ind.get("vcp_ratio", 1) <= 0.85 and ind["ma20"] >= ind["ma60"]
    if strategy == "rps_leader_dip":
        return rps >= 70 and ind["ma10"] >= ind["ma20"] * 0.98
    return False


def generate_decisions(data, strategy, allowed_days=None):
    by_day = defaultdict(list)
    for bar in data["raw_prices"]:
        by_day[bar["date"]].append(bar)
    universe = {(u["code"], u["as_of"][:10]) for u in data["universe"]}
    actions = data.get("corporate_actions") or []
    announcements = data.get("announcements") or []
    decisions = []
    for day in sorted(by_day):
        if allowed_days is not None and day not in allowed_days:
            continue
        scored = []
        for bar in by_day[day]:
            if universe and (bar["code"], day) not in universe and not any(
                u["code"] == bar["code"] and u["as_of"][:10] <= day for u in data["universe"]
            ):
                continue
            if _has_announcement_risk(announcements, bar["code"], day):
                continue
            bars = _bars_until(data["raw_prices"], bar["code"], day, actions=actions)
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
                    decision_time=day + " 15:00:00",
                    features_as_of=day + " 15:00:00",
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


def decisions_to_events(data, decisions, cfg, *, max_hold_days=5):
    events = []
    skipped = []
    for i, d in enumerate(decisions):
        days = sorted({b["date"] for b in data["raw_prices"] if b["code"] == d["code"] and b["date"] > d["day"]})
        nxt = days[0] if days else None
        quote = _quote_after(data, d["code"], nxt) if nxt else None
        if not quote or not quote.get("verified") or quote.get("bid_ticks") is None:
            skipped.append(dict(code=d["code"], day=d["day"], reason="次日盘口或分钟未核实"))
            continue
        close_ticks = int(round(d["close"] * 100))
        hard_ticks = int(round(close_ticks * 0.925))
        target_ticks = int(round(close_ticks * 1.10))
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
                hard_ticks=hard_ticks,
                target_ticks=target_ticks,
                max_ticks=min(target_ticks - 1, quote["ask_ticks"] + 5),
                final_pass=True,
            )
        )
        # Generate T+1 exit event on subsequent trading days when stop/target/max_hold is reached
        for hold_idx, exit_day in enumerate(days[1 : 1 + max_hold_days], start=1):
            eq = _quote_after(data, d["code"], exit_day, "09:35:00")
            if not eq or not eq.get("verified") or eq.get("bid_ticks") is None:
                continue
            bid = eq["bid_ticks"]
            if bid <= hard_ticks or bid >= target_ticks or hold_idx == max_hold_days:
                events.append(
                    dict(
                        id=f"{d['strategy']}-{d['code']}-{d['day']}-s-{exit_day}",
                        quote_time=exit_day + " " + eq["time"],
                        decision_time=nxt + " 15:00:00",
                        features_as_of=nxt + " 15:00:00",
                        code=d["code"],
                        side="sell",
                        qty=100,
                        verified=True,
                        suspended=bool(eq.get("suspended")),
                        limit_locked=bool(eq.get("limit_locked")),
                        bid_ticks=bid,
                        ask_ticks=eq["ask_ticks"],
                        displayed_qty=eq.get("displayed_qty") or 0,
                        hard_ticks=hard_ticks,
                        target_ticks=target_ticks,
                        max_ticks=eq["ask_ticks"],
                        final_pass=True,
                    )
                )
                break
    events.sort(key=lambda e: (e["quote_time"], e["id"]))
    return events, skipped


def walk_forward_dates(days):
    days = sorted(set(days))
    if len(days) < 5:
        return dict(train=[], calibrate=[], test=[], purged=[])
    n = len(days)
    raw_train = days[: n // 2]
    raw_cal = days[n // 2 : (3 * n) // 4]
    test = days[(3 * n) // 4 :]
    purged = []
    if len(raw_train) > 1 and raw_cal:
        purged.append(raw_train[-1])
        train = raw_train[:-1]
    else:
        train = raw_train
    if len(raw_cal) > 1 and test:
        purged.append(raw_cal[-1])
        cal = raw_cal[:-1]
    else:
        cal = raw_cal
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
        oos_decisions = generate_decisions(data, name, allowed_days=set(folds["test"])) if folds["test"] else []
        oos_events, oos_skipped = decisions_to_events(data, oos_decisions, cfg)
        oos_replay = simulate(oos_events, cfg, fee, trading) if oos_events else dict(closed_sales=0, net_realized=0, rejected={}, remaining={})
        strategies[name] = dict(
            decisions=len(decisions),
            events=len(events),
            skipped=skipped,
            replay=replay,
            oos_decisions=len(oos_decisions),
            oos_events=len(oos_events),
            oos_skipped=oos_skipped,
            oos_replay=oos_replay,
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
