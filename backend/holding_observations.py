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
