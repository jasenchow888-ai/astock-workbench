"""Private, read-only FIFO execution review against raw, complete local minute sessions."""
from collections import Counter
import datetime as dt

from . import db, ledger, minute_study


def _net_at(px,qty,basis,cfg):
    gross=ledger.cents(px)*qty
    return gross-ledger.fee(gross,True,cfg)-basis


def _touch(rows, level):
    match=next((r for r in rows if r["high"]>=level),None)
    return match["time"] if match else None


def replay_allocation(row, days, day_bars, cfg, *, corporate=False, incomplete_review=False):
    """Observe the three legal post-buy dates, never claim a fill at a historical high."""
    r=dict(row)
    qty,basis=r["qty"],r["cost"]
    if qty<=0 or basis<=0:
        raise ValueError("成交数量或成本无效")
    break_even=ledger.breakeven(qty,basis,cfg)
    actual=ledger.money(r["realized"])
    result=dict(code=r["code"],buy_date=r["buy_day"],sell_date=r["sell_day"],
                shares=qty,buy_price=ledger.money(r["buy_price"]),sell_price=ledger.money(r["sell_price"]),
                realized_net=actual,breakeven_estimate=break_even,buy_id=r["buy_id"],sell_id=r["sell_id"],
                fee_basis=r.get("fee_basis"),status="data_insufficient",days=[],first_touch=None,
                after_sell_touch=None,same_day_after_sell_touch=None,same_day_after_sell_status="unknown",all_three_touch=None)
    if corporate or incomplete_review:
        result["status"]="ledger_review_required"
        result["reason"]="涉及公司行动、未核成交或非有效 T+1 成交，暂停价格路径比较"
        return result
    verified=0
    known_first=None
    for i,day in enumerate(days,1):
        bars=minute_study.validate_day(day_bars.get(day,[]),day) if day else None
        if bars is None:
            result["days"].append(dict(day=day,offset=i,status="missing_or_incomplete",touch=None))
            continue
        verified+=1
        high=max(b["high"] for b in bars)
        low=min(b["low"] for b in bars)
        t=_touch(bars,break_even)
        result["days"].append(dict(day=day,offset=i,status="complete",high=high,low=low,
             high_time=next(b["time"] for b in bars if b["high"]==high),first_touch_time=t,
             touch=bool(t),high_net_estimate=ledger.money(_net_at(high,qty,basis,cfg)),
             low_net_estimate=ledger.money(_net_at(low,qty,basis,cfg))))
        if t and known_first is None and all(x["status"]=="complete" for x in result["days"]):
            known_first=f"{day} {t}"
        if day==r["sell_day"]:
            # An end-labelled minute may contain trades before the fill. Discard its
            # entire minute and the following partial minute, never infer order within a bar.
            try:
                clock=dt.time.fromisoformat(r.get("sell_clock",""))
                cutoff=clock.hour*60+clock.minute+1
                continuous=(570<=clock.hour*60+clock.minute<690 or 780<=clock.hour*60+clock.minute<900)
                later=[b for b in bars if int(b["time"][:2])*60+int(b["time"][3:])>cutoff]
                if continuous and later:
                    result["same_day_after_sell_touch"]=_touch(later,break_even)
                    result["same_day_after_sell_status"]="verified"
            except (TypeError,ValueError):
                pass
        if result["after_sell_touch"] is None and r["sell_day"]<day and t:
            # Strictly later date; not ambiguous inside an unknown sale-minute.
            result["after_sell_touch"]=f"{day} {t}"
    result["first_touch"]=known_first
    result["covered_days"]=verified
    if len(days)==3 and verified==3:
        result["status"]="complete"
        result["all_three_touch"]=any(x["touch"] for x in result["days"])
    elif any(x.get("touch") is True for x in result["days"]):
        result["observed_touch_partial"]=True
    return result


def review(*,limit=100,account_type="real",now=None):
    if account_type not in ("real","paper"):
        raise ValueError("账本类型无效")
    limit=min(200,max(1,int(limit)))
    now=now or ledger.now_beijing()
    today=now.date().isoformat()
    cfg=db.get_settings()["account"]
    out=[]
    with db.get_conn() as c:
        # Single read snapshot; no network, writes, or schema changes.
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        # No fallback to trades projections: each economic lot uses actual allocated cost and realized result.
        sales=[dict(r) for r in c.execute("""SELECT a.buy_id,a.sell_id,a.qty,a.cost,a.realized,a.closed_id,
                   b.code,b.day AS buy_day,b.price AS buy_price,b.basis AS fee_basis,
                   s.day AS sell_day,s.clock AS sell_clock,s.price AS sell_price,b.account,b.account_type
            FROM allocations a JOIN current_fills b ON b.id=a.buy_id JOIN current_fills s ON s.id=a.sell_id
            WHERE b.account_type=? AND b.side='buy' AND s.side='sell'
             AND b.account=s.account AND b.code=s.code AND b.account_type=s.account_type
            ORDER BY b.day DESC,a.sell_id DESC,a.buy_id DESC LIMIT ?""",(account_type,limit))]
        has_minutes=bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='minute_bars'").fetchone())
        cache={}
        for row in sales:
            days=[]
            last=row["buy_day"]
            for _ in range(3):
                last=ledger.next_day(last) if last and ledger.trading(last) else None
                days.append(last)
            end=max([d for d in days if d] or [row["sell_day"]])
            corp=bool(c.execute("""SELECT 1 FROM corporate_actions
                WHERE account_type=? AND account=? AND code=? AND day BETWEEN ? AND ? LIMIT 1""",
                (account_type,row["account"],row["code"],row["buy_day"],end)).fetchone())
            unsolved=bool(c.execute("""SELECT 1 FROM ledger_review WHERE resolved=0 AND
                trade_id IN (SELECT legacy_id FROM current_fills WHERE id IN (?,?)) LIMIT 1""",
                (row["buy_id"],row["sell_id"])).fetchone())
            invalid=unsolved or not ledger.trading(row["buy_day"]) or not ledger.trading(row["sell_day"]) or row["sell_day"]<=row["buy_day"]
            data={}
            for day in days:
                if not day or day>today or (day==today and (now.hour,now.minute)<(15,5)) or not has_minutes:
                    continue
                key=(row["code"],day)
                if key not in cache:
                    cache[key]=[dict(r) for r in c.execute("""SELECT minute_time AS time,open,high,low,close,complete,source,trade_date,bar_kind
                        FROM minute_bars WHERE code=? AND trade_date=? AND bar_kind='minute_ohlc'""",key)
                        if r["time"] in minute_study.MINUTE_SET]
                data[day]=cache[key]
            out.append(replay_allocation(row,days,data,cfg,corporate=corp,incomplete_review=invalid))
    complete=[r for r in out if r["status"]=="complete"]
    touched=sum(r["all_three_touch"] is True for r in complete)
    return dict(account_type=account_type,allocation_count=len(out),complete_count=len(complete),
                incomplete_count=len(out)-len(complete),touch_count=touched,
                touch_rate=None if not complete else touched/len(complete),
                independent_buy_dates=len({r["buy_date"] for r in complete}),
                distinct_buys=len({r["buy_id"] for r in complete}),
                status_counts=dict(Counter(r["status"] for r in out)),rows=out,
                note="同一买入被分批卖出时可有多条 FIFO 分配，不能当独立交易样本。仅统计买入次日起连续三个已归档完整交易日；收益按现有费率估算，真实净盈亏取成交分配。触价不保证成交，卖出后行情是反事实观察，不代表卖错；当日卖出时刻缺失或同根分钟内的先后均不猜测。未登记公司行动仍可能影响比较。")
