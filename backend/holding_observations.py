"""Opt-in descriptive holding observations. No order, plan, or quota mutation."""
import datetime as dt
import math
from . import ledger, minute_study, rolling_forecast

def valid_px(x):
    try:
        x=float(x)
        return x if math.isfinite(x) and x>=.01 else None
    except (TypeError,ValueError):
        return None

def exit_observations(trade,bid,previous_bid,peak,cfg,*,locked=False):
    """Use bid rather than last trade; exclude the buy-day/T+1 observation."""
    bid=valid_px(bid)
    hard=valid_px(trade.get("hard_stop"))
    soft=valid_px(trade.get("soft_stop"))
    if locked or not bid or not hard or not soft or bid<=max(hard,soft):
        return []
    qty=int(trade["shares"])
    if qty<=0 or trade.get("buy_fee") is None:
        return []
    basis=ledger.cents(trade["buy_price"])*qty+ledger.cents(trade["buy_fee"])
    level=ledger.breakeven(qty,basis,cfg)
    old=valid_px(previous_bid)
    peak=valid_px(peak)
    events=[]
    if old and old<level<=bid:
        events.append(("holding_cost_recovered","持仓回本观察",f"买一 {bid:.2f} 已从估算净保本价下方回到 {level:.2f} 以上。"))
    if peak and old and peak>=level*1.01 and bid>=level and bid<=peak*.9925<old:
        events.append(("holding_peak_retreat","持仓冲高回落观察",f"今日已观测峰值 {peak:.2f}，买一 {bid:.2f} 回落超过0.75%，仍不低于估算保本 {level:.2f}。"))
    return events

def stabilization(bars,now,bid,ask):
    """Require six consecutive completed real same-session bars with verified volume units."""
    bid,ask=valid_px(bid),valid_px(ask)
    if not bid or not ask or ask<bid or len(bars)<6:
        return None
    day=now.date().isoformat()
    end=now.strftime("%H:%M")
    eligible=[b for b in bars if b.get("time","")<=end]
    rows=eligible[-6:]
    if len(rows)!=6:
        return None
    times=[b.get("time") for b in rows]
    if not any(all(t in s for t in times) and list(s[s.index(times[0]):s.index(times[0])+6])==times for s in minute_study.MINUTES_BY_SESSION):
        return None
    stamp=dt.datetime.combine(now.date(),dt.time.fromisoformat(times[-1]),tzinfo=now.tzinfo)
    if not 0<=(now-stamp).total_seconds()<=90:
        return None
    for b in rows:
        if b.get("complete")!=1 or b.get("source")!=minute_study.SOURCE or b.get("trade_date")!=day or b.get("is_demo"):
            return None
        values=[valid_px(b.get(k)) for k in ("open","high","low","close")]
        if not all(values) or not values[2]<=min(values[0],values[3])<=max(values[0],values[3])<=values[1]:
            return None
    closes=[float(b["close"]) for b in rows]
    lows=[float(b["low"]) for b in rows]
    if not (closes[-3]<closes[-2]<closes[-1] and lows[-3]<=lows[-2]<=lows[-1] and
            closes[-1]>=min(lows[:3])+.01-1e-9 and bid>=closes[-1] and ask<=closes[-1]*1.003):
        return None
    v=rolling_forecast.compute_vwap_verified(rows,volume_in_lots=False)
    if v["status"]!="verified" or closes[-1]<v["vwap"]:
        return None
    return {"vwap":v["vwap"],"last_close":closes[-1],"ask":ask,"last_minute":times[-1]}


def holding_conditional_outlook(
    code: str,
    *,
    quote: dict | None = None,
    day: str | None = None,
    account_type: str = "real",
) -> dict:
    """P0-C: Read-only post-entry holding conditional risk & barrier outlook (5/15/30m + 1-3d).

    - Separates last price vs bid1/ask1 (never promises bid1 fill without real depth).
    - Keeps every lot's hard protection immutable; never reports uncalibrated win probabilities.
    - Explicitly surfaces unmet conditions, data freshness, T+1 lock, and opt-in alert status.
    """
    from . import db, market_data, minute_archive, trajectory_engine, v1_research_chain as v1r

    c6 = db.valid_code(code)
    now = ledger.now_beijing()
    day = day or now.date().isoformat()
    settings = db.get_settings()
    acct = settings["account"]
    sch = settings.get("schedule") or {}

    quotes_map = {c6: quote} if isinstance(quote, dict) else {}
    positions = [p for p in ledger.positions(day, quotes_map) if p["code"] == c6]
    if not positions:
        return {
            "ok": False,
            "code": c6,
            "has_position": False,
            "note": "当前账本无该股持仓；仅持仓后展示持仓退出与条件风险观察。",
        }
    pos = positions[0]

    q = quote or {}
    last_px = valid_px(q.get("price"))
    bid1 = valid_px(q.get("bid1"))
    ask1 = valid_px(q.get("ask1"))
    day_high = valid_px(q.get("high"))
    day_low = valid_px(q.get("low"))
    ref_exit_px = bid1 or last_px

    # Fee-adjusted aggregate & lot-level metrics
    total_qty = int(pos["total"])
    total_basis_c = ledger.cents(pos["base"])
    agg_breakeven = ledger.breakeven(total_qty, total_basis_c, acct) if total_qty > 0 else None

    lots_out = []
    min_hard = None
    max_hard = None
    has_locked = False
    for b in pos["batches"]:
        qty = int(b["shares"])
        buy_fee_c = ledger.cents(b.get("buy_fee") or 0)
        basis_c = ledger.cents(b["buy_price"]) * qty + buy_fee_c
        lot_be = ledger.breakeven(qty, basis_c, acct) if qty > 0 else None
        hard = valid_px(b.get("hard_stop"))
        soft = valid_px(b.get("soft_stop"))
        target = valid_px(b.get("target_price"))
        locked = bool(b.get("locked") or (b.get("buy_date", "") >= day))
        if locked:
            has_locked = True
        if hard:
            min_hard = hard if min_hard is None else min(min_hard, hard)
            max_hard = hard if max_hard is None else max(max_hard, hard)

        # Conservative net PnL at bid1 (or last price if bid1 unavailable, clearly labeled)
        net_est = None
        if ref_exit_px and qty > 0:
            gross_c = ledger.cents(ref_exit_px) * qty
            net_est = ledger.money(gross_c - ledger.fee(gross_c, True, acct) - basis_c)

        # Hard-stop planned net loss & target net profit -> exact RR (N/A if denominator <= 0)
        hard_loss = None
        if hard and qty > 0:
            hg = ledger.cents(hard) * qty
            hard_loss = ledger.money(max(0, basis_c - hg + ledger.fee(hg, True, acct)))
        target_profit = None
        if target and qty > 0:
            tg = ledger.cents(target) * qty
            target_profit = ledger.money(tg - ledger.fee(tg, True, acct) - basis_c)
        exact_rr = (
            round(target_profit / hard_loss, 4)
            if (target_profit is not None and hard_loss is not None and hard_loss > 0)
            else None
        )

        # Intraday peak drawdown observation
        drawdown_pct = None
        if day_high and ref_exit_px and day_high > 0:
            drawdown_pct = round((ref_exit_px / day_high - 1.0) * 100.0, 3)

        lots_out.append({
            "trade_id": b.get("id"),
            "buy_date": b.get("buy_date"),
            "shares": qty,
            "buy_price": b.get("buy_price"),
            "breakeven": lot_be,
            "hard_stop": hard,
            "soft_stop": soft,
            "target_price": target,
            "locked": locked,
            "sellable_shares": 0 if locked else qty,
            "est_net_pnl": net_est,
            "est_price_basis": "bid1" if bid1 else ("last_price_no_depth" if last_px else "missing"),
            "hard_planned_loss": hard_loss,
            "target_net_profit": target_profit,
            "net_rr": exact_rr,
            "intraday_drawdown_pct": drawdown_pct,
        })

    # Pull daily structure, verified VWAP, rolling 5/15/30m & daily trajectory (read-only)
    raw_bars = market_data.load_stock_bars(c6)
    bars = raw_bars[0] if isinstance(raw_bars, tuple) else raw_bars
    m1_bars = minute_archive.get_bars(c6, day)
    v1_feat = v1r.compute_v1_5d_low_features(bars, today_quote=q if last_px else None, m1_bars=m1_bars)
    rolling_summ = rolling_forecast.get_stock_rolling_summary(c6, day)
    latest_roll = rolling_summ.get("latest_by_horizon") or {}
    short_horizons = {}
    for h in (5, 15, 30):
        item = latest_roll.get(h) or latest_roll.get(str(h))
        if item:
            short_horizons[str(h)] = {
                "horizon_min": h,
                "pred_price": item.get("pred_price"),
                "pred_low": item.get("pred_low"),
                "pred_high": item.get("pred_high"),
                "data_cutoff_time": item.get("data_cutoff_time"),
                "target_time": item.get("target_time"),
                "obstacle_outcome": item.get("obstacle_outcome"),
                "status": item.get("status"),
                "calibration_status": "research_uncalibrated",
            }
        else:
            short_horizons[str(h)] = {
                "horizon_min": h,
                "status": "unavailable",
                "reason": "缺少当日足够真实已完成1m K线",
            }

    versions = trajectory_engine.get_versions(c6, day)
    active_ver = versions.get("V2") or versions.get("V1") or versions.get("V0")
    day_1_3_outlook = {
        "has_daily_trajectory": bool(active_ver),
        "version": active_ver.get("version") if active_ver else None,
        "generated_at": active_ver.get("created_at") if active_ver else None,
        "credibility": (active_ver.get("similarity") or {}).get("credibility") if active_ver else "insufficient",
        "price_distribution": (active_ver.get("similarity") or {}).get("price_distribution") if active_ver else None,
        "support_band": (active_ver.get("structure") or {}).get("support_band") if active_ver else None,
        "resistance_band": (active_ver.get("structure") or {}).get("resistance_band") if active_ver else None,
        "note": "历史相似分布参考，未经未来实盘校准前不输出盈利概率，不替代原批次硬止损",
    }

    # Distance to barriers from current reference price
    barriers = {}
    if ref_exit_px:
        if agg_breakeven:
            barriers["to_breakeven_pct"] = round((agg_breakeven / ref_exit_px - 1.0) * 100.0, 3)
        if max_hard:
            barriers["to_strictest_hard_stop_pct"] = round((max_hard / ref_exit_px - 1.0) * 100.0, 3)

    events_notes = []
    if has_locked:
        events_notes.append("存在当日新买 T+1 锁定份额，盘中不可卖出（存在隔夜跳空风险）")
    if not bid1:
        events_notes.append("当前缺少实时买一盘口，估值按最新价参考，不承诺可按该价成交")
    if not sch.get("holding_exit_observation"):
        events_notes.append("持仓回本/冲高回落提醒当前默认关闭，可在「设置与 AI」中按需开启")
    if not sch.get("holding_add_observation"):
        events_notes.append("持仓企稳复核提醒当前默认关闭，可在「设置与 AI」中按需开启")

    return {
        "ok": True,
        "code": c6,
        "has_position": True,
        "account_type": account_type,
        "as_of": now.isoformat(timespec="seconds"),
        "quote": {
            "last_price": last_px,
            "bid1": bid1,
            "ask1": ask1,
            "day_high": day_high,
            "day_low": day_low,
            "source_time": q.get("time") or "",
            "depth_note": "已区分最新价与买一/卖一；缺真实盘口深度时不承诺按买一成交",
        },
        "aggregate": {
            "total_shares": total_qty,
            "sellable_shares": int(pos["sellable"]),
            "locked_shares": int(pos["locked"]),
            "diluted_cost": pos["diluted"],
            "breakeven": agg_breakeven,
            "strictest_hard_stop": max_hard,
            "lowest_hard_stop": min_hard,
        },
        "lots": lots_out,
        "barriers": barriers,
        "structure": {
            "prior_l5": v1_feat.get("prior_l5") if v1_feat.get("ok") else None,
            "daily_ma20": (v1_feat.get("ma") or {}).get("20") if v1_feat.get("ok") else None,
            "ma_direction": v1_feat.get("ma_direction") if v1_feat.get("ok") else {},
            "intraday_vwap": v1_feat.get("intraday_vwap") if v1_feat.get("ok") else None,
            "intraday_vwap_status": v1_feat.get("intraday_vwap_status") if v1_feat.get("ok") else "unknown",
        },
        "short_horizon_5_15_30m": short_horizons,
        "day_1_3_outlook": day_1_3_outlook,
        "opt_in_alerts": {
            "holding_exit_observation": bool(sch.get("holding_exit_observation")),
            "holding_add_observation": bool(sch.get("holding_add_observation")),
        },
        "audit_notes": events_notes,
        "observation_only": True,
        "disclaimer": "持仓条件风险观察仅呈现客观价位、费用、结构与未校准研究参考，不构成买卖或加仓指令，绝不放宽任何原批次硬保护。",
    }
