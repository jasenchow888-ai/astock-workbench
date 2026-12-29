"""Portfolio, add-on and FIFO exit views. Read-only; never writes the ledger."""

from collections import defaultdict
from datetime import date

from . import db, ledger


def cash_trust(cfg=None):
    cfg = cfg or db.get_settings()["account"]
    cash = db.ledger_cash(cfg)
    snap = None
    try:
        with db.get_conn() as c:
            row = c.execute(
                "SELECT cash,frozen_cash,day,captured_at FROM broker_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            snap = dict(row) if row else None
    except Exception:
        snap = None
    label = "本地估算"
    if not cfg.get("ledger_complete") or not cash.get("verified") or cash.get("cash") is None:
        label = "资金待核"
    elif snap and cash.get("cash") is not None:
        broker = ledger.money(snap["cash"])
        if abs(broker - cash["cash"]) >= 0.01:
            label = "券商快照与本地不一致"
    return dict(
        label=label,
        verified=bool(cash.get("verified")),
        cash=cash.get("cash"),
        frozen_cash=cash.get("frozen_cash"),
        estimate=cash.get("estimate") or "local",
        broker_snapshot=None
        if not snap
        else dict(
            cash=ledger.money(snap["cash"]),
            frozen_cash=ledger.money(snap["frozen_cash"]),
            day=snap["day"],
            captured_at=snap["captured_at"],
        ),
        note="未接券商实时余额。比例仅在资金与估值都可信时显示。",
    )


_sector_cache = {"ts": 0.0, "fund": {}, "uni": {}}


def _sector(code):
    try:
        import time
        from .market_data import load_fundamentals_map, load_universe_map

        now = time.monotonic()
        if now - _sector_cache["ts"] > 30.0:
            _sector_cache["fund"] = load_fundamentals_map() or {}
            _sector_cache["uni"] = load_universe_map() or {}
            _sector_cache["ts"] = now
        fund = _sector_cache["fund"].get(code) or {}
        meta = _sector_cache["uni"].get(code) or {}
        return fund.get("sector") or meta.get("sector") or "行业未知"
    except Exception:
        return "行业未知"


def snapshot(day=None, quotes=None):
    day = day or ledger.now_beijing().date().isoformat()
    cfg = db.get_settings()["account"]
    trust = cash_trust(cfg)
    positions = ledger.positions(day, quotes)
    rows = []
    industry = defaultdict(lambda: dict(market_value=0.0, codes=[]))
    used = 0.0
    valuation_ok = True
    for pos in positions:
        quote = (quotes or {}).get(pos["code"]) or {}
        price = quote.get("price") if quote.get("price") else pos.get("price")
        mv = round(price * pos["total"], 2) if price else None
        if mv is None:
            valuation_ok = False
        else:
            used += mv
        sector = _sector(pos["code"])
        if mv is not None:
            industry[sector]["market_value"] += mv
            industry[sector]["codes"].append(pos["code"])
        rows.append(
            dict(
                code=pos["code"],
                name=pos.get("name"),
                sector=sector,
                total=pos["total"],
                sellable=pos["sellable"],
                locked=pos["locked"],
                frozen=pos.get("frozen") or 0,
                market_value=mv,
                diluted=pos["diluted"],
                hard=[b.get("hard_stop") for b in pos["batches"]],
            )
        )
    net = None
    if trust["cash"] is not None and valuation_ok:
        net = round(trust["cash"] + used, 2)
    for row in rows:
        row["weight"] = (
            round(100 * row["market_value"] / net, 2)
            if net and row["market_value"] is not None
            else None
        )
    industries = []
    for name, item in industry.items():
        weight = round(100 * item["market_value"] / net, 2) if net else None
        industries.append(
            dict(
                sector=name,
                market_value=round(item["market_value"], 2),
                weight=weight,
                codes=item["codes"],
                unknown=name == "行业未知",
            )
        )
    total_pct = round(100 * used / net, 2) if net else None
    warnings = []
    if trust["label"] != "本地估算":
        warnings.append(trust["label"])
    if not valuation_ok:
        warnings.append("持仓估值不完整，不显示仓位比例")
    if total_pct is not None and total_pct > float(cfg.get("max_total_pos_pct") or 80):
        warnings.append(f"总仓位 {total_pct}% 超过设定上限 {cfg.get('max_total_pos_pct')}%")
    for row in rows:
        cap = float(cfg.get("max_single_pos_pct") or 40)
        if row["weight"] is not None and row["weight"] > cap:
            warnings.append(f"{row['code']} 单股权重 {row['weight']}% 超过 {cap}%")
    for item in industries:
        if item["unknown"]:
            warnings.append("部分持仓行业未知，集中度待核")
        elif item["weight"] is not None and item["weight"] > 40:
            warnings.append(f"{item['sector']} 行业权重 {item['weight']}% 偏高")
    reserved, _ = db.get_active_reserved_cash(day)
    return dict(
        day=day,
        cash=trust,
        net_value=net,
        used_mv=round(used, 2) if valuation_ok else None,
        total_pct=total_pct,
        reserved=reserved,
        positions=rows,
        industries=industries,
        warnings=warnings,
        max_single_pos_pct=cfg.get("max_single_pos_pct"),
        max_total_pos_pct=cfg.get("max_total_pos_pct"),
        industry_cap_note="行业上限未单独配置时只提示，不擅自改正式门禁",
    )


def add_preview(code, shares, price, hard_stop=None, day=None):
    code = db.valid_code(code)
    day = day or ledger.now_beijing().date().isoformat()
    cfg = db.get_settings()["account"]
    trust = cash_trust(cfg)
    pos = next((p for p in ledger.positions(day) if p["code"] == code), None)
    qty = int(shares)
    px = float(price)
    if qty <= 0 or qty % 100:
        raise ValueError("加仓须为100股整手")
    buy_fee = ledger.money(ledger.fee(ledger.cents(px) * qty, False, cfg))
    spent = round(px * qty + buy_fee, 2)
    before_total = pos["total"] if pos else 0
    before_cost = pos["base"] if pos else 0
    after_total = before_total + qty
    after_cost = round(before_cost + spent, 2)
    hard = float(hard_stop or (pos["batches"][0]["hard_stop"] if pos else 0) or 0)
    before_risk = None
    after_risk = None
    if pos and hard:
        before_risk = round(
            sum(max(0, b["buy_price"] - hard) * b["shares"] for b in pos["batches"]), 2
        )
        after_risk = round(before_risk + max(0, px - hard) * qty, 2)
    blocked = []
    if trust["cash"] is None:
        blocked.append("CASH_OR_POSITION")
    elif spent > trust["cash"]:
        blocked.append("CASH_OR_POSITION")
    if pos and any(
        (b.get("hard_stop") or 0) and px <= b["hard_stop"] for b in pos["batches"]
    ):
        blocked.append("NO_AVERAGE_DOWN")
    return dict(
        code=code,
        executable=False,
        cash=trust,
        before=dict(
            total=before_total,
            diluted=None if not pos else pos["diluted"],
            sellable=0 if not pos else pos["sellable"],
            locked=0 if not pos else pos["locked"],
            risk=before_risk,
        ),
        after=dict(
            total=after_total,
            diluted=round(after_cost / after_total, 5),
            locked_new=qty,
            sellable=0 if not pos else pos["sellable"],
            risk=after_risk,
            cash_after=None if trust["cash"] is None else round(trust["cash"] - spent, 2),
        ),
        spent=spent,
        buy_fee=buy_fee,
        reasons=blocked or ["仅作加仓对照，不改真实持仓和原保护价"],
        note="红灯、破位或资金待核时不得把摊薄当成加仓理由。新买当日锁定。",
    )


def exit_preview(code, qty=None, day=None):
    code = db.valid_code(code)
    day = day or ledger.now_beijing().date().isoformat()
    cfg = db.get_settings()["account"]
    pos = next((p for p in ledger.positions(day) if p["code"] == code), None)
    if not pos:
        raise ValueError("当前无该证券持仓")
    sellable = pos["sellable"]
    want = sellable if qty is None else int(qty)
    lots = []
    left = want
    for batch in pos["batches"]:
        locked = batch["buy_date"] >= day or not ledger.trading(batch["buy_date"])
        take = 0 if locked else min(left, batch["shares"])
        lots.append(
            dict(
                id=batch["id"],
                qty=batch["shares"],
                buy_date=batch["buy_date"],
                locked=locked,
                fifo_take=take,
                hard=batch.get("hard_stop"),
                target=batch.get("target_price"),
                hold_days=batch.get("planned_hold_days"),
            )
        )
        left -= take
    price = pos.get("price")
    whole = split = None
    if price and want:
        whole = ledger.money(ledger.fee(ledger.cents(price) * want, True, cfg))
        half = want // 2
        if half >= 100 and want - half >= 100:
            split = ledger.money(
                ledger.fee(ledger.cents(price) * half, True, cfg)
                + ledger.fee(ledger.cents(price) * (want - half), True, cfg)
            )
    return dict(
        code=code,
        total=pos["total"],
        sellable=sellable,
        locked=pos["locked"],
        request=want,
        allowed=want <= sellable and left == 0,
        lots=lots,
        whole_fee=whole,
        split_fee=split,
        split_more_expensive=bool(split and whole and split > whole),
        note="卖出按 FIFO 可卖批次预览。锁定仓当日不可卖。费用对照避免为拆单增加最低佣金。",
    )


def expiry(day=None):
    day = day or ledger.now_beijing().date().isoformat()
    today = date.fromisoformat(day)
    out = []
    for trade in db.list_trades("open", "real"):
        planned = int(trade.get("planned_hold_days") or 0)
        if planned <= 0:
            continue
        try:
            held = (today - date.fromisoformat(trade["buy_date"])).days
        except Exception:
            continue
        if held >= planned:
            out.append(
                dict(
                    id=trade["id"],
                    code=trade["code"],
                    name=trade.get("name"),
                    buy_date=trade["buy_date"],
                    planned_hold_days=planned,
                    hold_days=held,
                    shares=trade["shares"],
                )
            )
    return out
