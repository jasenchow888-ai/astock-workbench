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
    """Read-only comparison. Preserve every existing lot's own hard protection."""
    import math
    code = db.valid_code(code)
    day = day or ledger.now_beijing().date().isoformat()
    cfg = db.get_settings()["account"]
    trust = cash_trust(cfg)
    positions = [p for p in ledger.positions(day) if p["code"] == code]
    if len(positions) > 1:
        raise ValueError("同一股票存在多个账户持仓，请先按账户核对，禁止合并试算")
    pos = positions[0] if positions else None
    raw_qty = float(shares)
    if not math.isfinite(raw_qty) or not 0 < raw_qty <= 100000000 or raw_qty % 100:
        raise ValueError("加仓须为有效的100股整手")
    qty = int(raw_qty)
    if qty <= 0 or qty % 100:
        raise ValueError("加仓须为100股整手")
    px = db.valid_price(price)
    if not math.isfinite(px) or px <= 0 or abs(px * 100 - ledger.cents(px)) > 1e-6:
        raise ValueError("新增价格须为有效的分位报价")
    hard = float(hard_stop if hard_stop is not None else (pos["batches"][0]["hard_stop"] if pos else 0) or 0)
    if not math.isfinite(hard) or hard <= 0 or hard >= px:
        raise ValueError("新增批次硬保护价必须大于零且低于新增价格")
    if abs(hard * 100 - ledger.cents(hard)) > 1e-6:
        raise ValueError("硬保护价须精确到分")
    px_c, hard_c = ledger.cents(px), ledger.cents(hard)
    buy_fee_c = ledger.fee(px_c * qty, False, cfg)
    spent_c = px_c * qty + buy_fee_c
    before_total = pos["total"] if pos else 0
    before_cost_c = ledger.cents(pos["base"]) if pos else 0
    after_total = before_total + qty
    after_cost_c = before_cost_c + spent_c

    def lot_loss(b):
        stop = b.get("hard_stop")
        if not stop or float(stop) <= 0:
            return None
        q = b["shares"]
        gross = ledger.cents(stop) * q
        basis = ledger.cents(b["buy_price"]) * q + ledger.cents(b["buy_fee"])
        return max(0, basis - gross + ledger.fee(gross, True, cfg))

    losses = [lot_loss(b) for b in pos["batches"]] if pos else []
    before_risk_c = sum(losses) if all(x is not None for x in losses) else None
    new_gross = hard_c * qty
    add_risk_c = max(0, spent_c - new_gross + ledger.fee(new_gross, True, cfg))
    after_risk_c = None if before_risk_c is None else before_risk_c + add_risk_c
    reserved, _ = db.get_active_reserved_cash(day)
    blocked = []
    if not pos:
        blocked.append("当前无该证券实盘持仓；此结果仅为新增仓位试算")
    if not trust["verified"] or trust["cash"] is None or trust["label"] != "本地估算":
        blocked.append("资金未核或与券商快照不一致")
    elif ledger.money(spent_c) + reserved > trust["cash"]:
        blocked.append("可用现金（扣除正式占位）不足")
    if pos and any((b.get("hard_stop") or 0) and px <= float(b["hard_stop"]) for b in pos["batches"]):
        blocked.append("拟新增价已触及原批次硬保护，不以摊薄为理由")
    if after_risk_c is None:
        blocked.append("原批次保护价缺失，整仓风险待核")
    elif after_risk_c > ledger.cents(cfg.get("max_risk_yuan") or 0):
        blocked.append("合计计划净亏超过账户单笔风险预算，需复核")
    if (px - hard) / px * 100 > float(cfg.get("hard_stop_pct") or 7.5) + 1e-9:
        blocked.append("新增保护距离超过已设置硬保护比例")
    return dict(
        code=code, executable=False, constraints_passed=not blocked, cash=trust,
        before=dict(total=before_total, diluted=None if not pos else pos["diluted"],
                    breakeven=None if not pos else pos["breakeven"],
                    sellable=0 if not pos else pos["sellable"],
                    locked=0 if not pos else pos["locked"], risk=ledger.money(before_risk_c)),
        after=dict(total=after_total, diluted=round(ledger.money(after_cost_c) / after_total, 5),
                   breakeven=ledger.breakeven(after_total, after_cost_c, cfg),
                   locked_new=qty, locked=qty + (pos["locked"] if pos else 0),
                   sellable=0 if not pos else pos["sellable"], risk=ledger.money(after_risk_c),
                   cash_after=None if trust["cash"] is None else round(trust["cash"] - ledger.money(spent_c), 2)),
        spent=ledger.money(spent_c), buy_fee=ledger.money(buy_fee_c),
        incremental_risk=ledger.money(add_risk_c),
        reasons=blocked or ["仅作风险对照，未执行行情、公告、总仓位终审"],
        note="各原批次保护价不变；净亏按各批次单独卖出扣费估计。新买当日锁定，跳空或跌停实际损失可能更大。试算不是加仓信号。",
    )


def add_scenarios_preview(code, price, hard_stop=None, quantities=(100, 200, 300), day=None):
    """P0-C: Read-only multi-scenario comparison (0 baseline vs +100/+200/+300 or custom shares).

    Never mutates ledger, never loosens any existing lot's hard stop, never treats lower avg cost as approval.
    """
    code = db.valid_code(code)
    day = day or ledger.now_beijing().date().isoformat()
    scenarios = []
    baseline = None
    for q in quantities:
        try:
            res = add_preview(code, int(q), price, hard_stop=hard_stop, day=day)
            if baseline is None:
                baseline = res["before"]
            scenarios.append({
                "add_shares": int(q),
                "ok": True,
                "constraints_passed": res["constraints_passed"],
                "after_total": res["after"]["total"],
                "after_diluted": res["after"]["diluted"],
                "after_breakeven": res["after"]["breakeven"],
                "after_locked": res["after"]["locked"],
                "after_risk": res["after"]["risk"],
                "incremental_risk": res["incremental_risk"],
                "spent": res["spent"],
                "buy_fee": res["buy_fee"],
                "cash_after": res["after"]["cash_after"],
                "reasons": res["reasons"],
            })
        except Exception as exc:
            scenarios.append({
                "add_shares": int(q),
                "ok": False,
                "constraints_passed": False,
                "reasons": [str(exc)],
            })
    return {
        "code": code,
        "day": day,
        "price": price,
        "hard_stop": hard_stop,
        "baseline_no_add": baseline,
        "scenarios": scenarios,
        "executable": False,
        "observation_only": True,
        "note": "多情景只读对照（0股基线 vs +100/+200/+300股）；各原批次硬保护绝不放宽，新增股当日T+1锁定，不构成加仓建议。",
    }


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
