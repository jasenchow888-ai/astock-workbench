"""Execution facts use integer cents. trades remains the compatible per-lot projection."""

import datetime as dt
import hashlib
import json
import re
import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from collections import defaultdict
from . import db
from .market_data import now_beijing

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS forecast_records(code TEXT,day TEXT,target TEXT,version TEXT,as_of TEXT,snapshot TEXT,PRIMARY KEY(code,day,version))""",
    """CREATE TABLE IF NOT EXISTS forecast_outcomes(code TEXT,day TEXT,version TEXT,result TEXT,PRIMARY KEY(code,day,version),
        FOREIGN KEY(code,day,version) REFERENCES forecast_records(code,day,version))""",
    """CREATE TABLE IF NOT EXISTS daily_reviews(day TEXT PRIMARY KEY,body TEXT,created_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS review_delivery(day TEXT,channel TEXT,status TEXT,PRIMARY KEY(day,channel))""",
    """CREATE TABLE IF NOT EXISTS fills (
 id INTEGER PRIMARY KEY, account_type TEXT NOT NULL, account TEXT NOT NULL, market TEXT NOT NULL,
 code TEXT NOT NULL, day TEXT NOT NULL, clock TEXT NOT NULL, side TEXT NOT NULL,
 qty INTEGER NOT NULL CHECK(qty>0), price INTEGER NOT NULL, fee INTEGER NOT NULL,
 basis TEXT NOT NULL, origin TEXT, strategy TEXT, legacy_id INTEGER, note TEXT, broker_id TEXT,
 request TEXT UNIQUE, created TEXT DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS broker_fill ON fills(account_type,account,market,day,broker_id) WHERE broker_id<>''""",
    """CREATE TABLE IF NOT EXISTS lots(trade_id INTEGER PRIMARY KEY,buy_id INTEGER NOT NULL REFERENCES fills(id),remaining INTEGER NOT NULL, fee INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS allocations(sell_id INTEGER REFERENCES fills(id),buy_id INTEGER REFERENCES fills(id),
 qty INTEGER, cost INTEGER, fee INTEGER, realized INTEGER, closed_id INTEGER, PRIMARY KEY(sell_id,buy_id))""",
    """CREATE TABLE IF NOT EXISTS cashflows(id INTEGER PRIMARY KEY, account_type TEXT, account TEXT,day TEXT,kind TEXT,cents INTEGER,fill_id INTEGER UNIQUE REFERENCES fills(id),request TEXT UNIQUE)""",
    """CREATE TABLE IF NOT EXISTS ledger_audit(id INTEGER PRIMARY KEY, action TEXT, prior TEXT, result TEXT, request TEXT UNIQUE, created TEXT DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS reversals(fill_id INTEGER PRIMARY KEY REFERENCES fills(id), audit_id INTEGER REFERENCES ledger_audit(id))""",
    """CREATE TABLE IF NOT EXISTS ledger_review(id INTEGER PRIMARY KEY,trade_id INTEGER,issue TEXT, resolved INTEGER DEFAULT 0)""",
    """CREATE VIEW IF NOT EXISTS current_fills AS SELECT * FROM fills WHERE id NOT IN (SELECT fill_id FROM reversals)""",
)


def cents(x):
    n = Decimal(str(x))
    if not n.is_finite():
        raise ValueError("非有效金额")
    return int((n * 100).to_integral_value(rounding=ROUND_HALF_UP))


def money(n):
    return n / 100 if n is not None else None


def fee(value, sale, cfg):
    return cents(
        db.calc_a_share_fee(
            money(value), sale, cfg["commission_wan"], cfg["min_commission_5"]
        )
    )


def breakeven(q, base, cfg):
    if not q:
        return None
    low, high = 1, max(1, (base + 1000) // q + 1)
    while high * q - fee(high * q, True, cfg) < base:
        high *= 2
    while low < high:
        mid = (low + high) // 2
        if mid * q - fee(mid * q, True, cfg) >= base:
            high = mid
        else:
            low = mid + 1
    return money(low)


def trading(day):
    return str(day)[:4] in {"2025", "2026", "2027"} and db.is_valid_cn_trading_date(day)


def next_day(day):
    d = dt.date.fromisoformat(day)
    for i in range(1, 25):
        candidate = (d + dt.timedelta(days=i)).isoformat()
        if trading(candidate):
            return candidate
    return None


def dump(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def account(p):
    acct = str(p.get("account_id") or "default")
    if not re.fullmatch(r"[\w-]{1,32}", acct):
        raise ValueError("请用本地账户别名")
    return acct


def clock(p):
    t = p.get("execution_time") or ""
    if t and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d:[0-5]\d", t):
        raise ValueError("成交时间用 HH:MM:SS，未知留空")
    return t


def audit(c, action, prior, result, key=None):
    return c.execute(
        "INSERT INTO ledger_audit(action,prior,result,request) VALUES(?,?,?,?)",
        (action, dump(prior), dump(result), key),
    ).lastrowid


def fill(c, r, side, p, basis):
    buy = side == "buy"
    qty = r["shares"]
    price = cents(r[side + "_price"])
    charge = cents(r[side + "_fee"])
    day = r[side + "_date"]
    acct = account(p)
    market = "SH" if r["code"].startswith("6") else "SZ"
    broker = str(p.get("broker_execution_id") or "").strip()
    if p.get("market") and p["market"] != market:
        raise ValueError("市场与证券代码不一致")
    try:
        fid = c.execute(
            """INSERT INTO fills(account_type,account,market,code,day,clock,side,qty,price,fee,basis,origin,strategy,legacy_id,note,broker_id,request)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                r["account_type"],
                acct,
                market,
                r["code"],
                day,
                clock(p),
                side,
                qty,
                price,
                charge,
                basis,
                p.get("origin", "待核实"),
                r.get("strategy_id", ""),
                r.get("id"),
                r.get(side + "_reason", ""),
                broker,
                p.get("request_id") or None,
            ),
        ).lastrowid
    except sqlite3.IntegrityError as exc:
        raise ValueError("成交编号或请求号重复，请核对原记录") from exc
    amount = (-1 if buy else 1) * qty * price - charge
    c.execute(
        "INSERT INTO cashflows(account_type,account,day,kind,cents,fill_id) VALUES(?,?,?,?,?,?)",
        (r["account_type"], acct, day, side, amount, fid),
    )
    if buy:
        c.execute("INSERT INTO lots VALUES(?,?,?,?)", (r["id"], fid, qty, charge))
    return fid


def record_buy(c, r, p):
    basis = "confirmed" if p.get("buy_fee") is not None else "estimated"
    if not trading(r["buy_date"]):
        c.execute(
            "INSERT INTO ledger_review(trade_id,issue) VALUES(?,?)",
            (r["id"], "买入日历待核"),
        )
    return fill(c, dict(r), "buy", p, basis)


def migrate(c):
    for sql in SCHEMA:
        c.execute(sql)
    for (
        row
    ) in c.execute("""SELECT * FROM trades WHERE id NOT IN (SELECT trade_id FROM lots)
           AND id NOT IN (SELECT closed_id FROM allocations) ORDER BY id""").fetchall():
        r = dict(row)
        bid = fill(c, r, "buy", {}, "legacy")
        issue = None
        if not trading(r["buy_date"]):
            issue = "买入交易日待核"
        if r["status"] == "closed":
            sid = fill(c, r, "sell", {}, "legacy")
            cost = cents(r["buy_price"]) * r["shares"] + cents(r["buy_fee"])
            realized = (
                cents(r["sell_price"]) * r["shares"] - cents(r["sell_fee"]) - cost
            )
            c.execute("UPDATE lots SET remaining=0,fee=0 WHERE trade_id=?", (r["id"],))
            c.execute(
                "INSERT INTO allocations VALUES(?,?,?,?,?,?,?)",
                (sid, bid, r["shares"], cost, cents(r["sell_fee"]), realized, r["id"]),
            )
            if (
                not trading(r["sell_date"])
                or r["sell_date"] <= r["buy_date"]
                or realized != cents(r["net_pnl"])
            ):
                issue = "历史日期或已实现净额待核"
        if issue:
            c.execute(
                "INSERT INTO ledger_review(trade_id,issue) VALUES(?,?)",
                (r["id"], issue),
            )


def archive(c, ids, action):
    if not ids:
        return
    aid = audit(c, action, ids, {})
    c.executemany("INSERT INTO reversals VALUES(?,?)", [(i, aid) for i in ids])


def retire_legacy(c, trade_id=None):
    if trade_id is None:
        archive(
            c, [r[0] for r in c.execute("SELECT id FROM current_fills")], "JSON替换"
        )
        c.execute("DELETE FROM lots")
        c.execute("DELETE FROM trade_requests")
        c.execute("UPDATE ledger_review SET resolved=1")
        return
    ids = [
        r[0]
        for r in c.execute(
            "SELECT id FROM current_fills WHERE legacy_id=?", (trade_id,)
        )
    ]
    if (
        not ids
        or c.execute(
            "SELECT 1 FROM allocations WHERE closed_id=? OR buy_id IN (SELECT buy_id FROM lots WHERE trade_id=?)",
            (trade_id, trade_id),
        ).fetchone()
    ):
        raise ValueError("已有卖出分配，请先冲销对应卖出记录")
    archive(c, ids, "撤销买入")
    c.execute("DELETE FROM lots WHERE trade_id=?", (trade_id,))
    c.execute("UPDATE ledger_review SET resolved=1 WHERE trade_id=?", (trade_id,))


def _portion(total, qty, remaining):
    return total if qty == remaining else total * qty // remaining


def quantity(x):
    if not re.fullmatch("[1-9][0-9]{0,8}", str(x)):
        raise ValueError("成交股数无效")
    return int(x)


def sell(c, p, cfg, *, commit=False, specific=None):
    day = str(p.get("sell_date") or now_beijing().date())
    if not trading(day) or day > now_beijing().date().isoformat():
        raise ValueError("卖出日期须为已到达的已知交易日")
    code = db.valid_code(p.get("code"))
    acct = account(p)
    kind = p.get("account_type", "real")
    qty = quantity(p.get("shares"))
    price = cents(db.valid_price(p.get("sell_price")))
    if price <= 0 or Decimal(str(p["sell_price"])) * 100 != price:
        raise ValueError("价格应使用有效分档")
    cost_fee = p.get("sell_fee")
    charge = (
        fee(price * qty, True, cfg)
        if cost_fee is None
        else cents(db.valid_price(cost_fee, True))
    )
    if cost_fee is not None and Decimal(str(cost_fee)) * 100 != charge:
        raise ValueError("费用最多两位小数")
    clock(p)
    key = p.get("request_id")
    fingerprint = dump({k: v for k, v in p.items() if k != "preview_id"})
    if key:
        prior = c.execute(
            "SELECT prior,result FROM ledger_audit WHERE request=?", (key,)
        ).fetchone()
        if prior:
            if json.loads(prior[0])["payload"] != fingerprint:
                raise ValueError("请求号与原记录不一致")
            return json.loads(prior[1])
    lots = [
        dict(x)
        for x in c.execute(
            """SELECT t.*,l.buy_id,l.fee,f.clock FROM trades t JOIN lots l ON t.id=l.trade_id JOIN current_fills f ON l.buy_id=f.id
    WHERE t.status='open' AND t.account_type=? AND f.account=? AND t.code=? AND t.buy_date<=? AND l.remaining>0
    ORDER BY t.buy_date,f.clock,t.id""",
            (kind, acct, code, day),
        )
    ]
    allowed = [r for r in lots if r["buy_date"] < day and trading(r["buy_date"])]
    available = sum(r["shares"] for r in allowed)
    if specific is not None:
        allowed = [r for r in allowed if r["id"] == specific]
    if qty > sum(r["shares"] for r in allowed):
        raise ValueError(
            f"T+1 可卖数量不足，当日可卖 {available} 股。请核对成交日期和历史流水"
        )
    if qty % 100 and qty % 100 != available % 100:
        raise ValueError("零股余量须一次卖出")
    if (
        specific is None
        and c.execute(
            """SELECT 1 FROM current_fills WHERE account_type=? AND account=? AND code=? AND side='sell'
                AND (day>? OR (day=? AND clock>? AND ?<>''))""",
            (kind, acct, code, day, day, clock(p), clock(p)),
        ).fetchone()
    ):
        raise ValueError("存在更晚卖出记录，请先逐笔核对分配顺序")
    left, fees = qty, charge
    allocations = []
    for r in allowed:
        take = min(left, r["shares"])
        bf = _portion(r["fee"], take, r["shares"])
        sf = _portion(fees, take, left)
        cost = cents(r["buy_price"]) * take + bf
        net = price * take - sf - cost
        allocations.append(
            dict(
                trade_id=r["id"],
                buy_id=r["buy_id"],
                qty=take,
                buy_fee=bf,
                sell_fee=sf,
                cost=cost,
                realized=net,
            )
        )
        fees -= sf
        left -= take
        if not left:
            break
    revision = hashlib.sha256(
        dump(
            [
                fingerprint,
                charge,
                allocations,
                [(r["buy_id"], r["shares"], r["fee"]) for r in lots],
            ]
        ).encode()
    ).hexdigest()
    result = dict(
        code=code,
        day=day,
        allocations=allocations,
        sell_fee=money(charge),
        estimated=cost_fee is None,
        realized=money(sum(a["realized"] for a in allocations)),
        cash_delta=money(price * qty - charge),
        total=sum(r["shares"] for r in lots) - qty,
        available=available - qty,
        preview_id=revision,
    )
    if not commit:
        return result
    if specific is None and (not key or p.get("preview_id") != revision):
        raise ValueError("请先预览，或账本已变化，请重新核对")
    sid = fill(
        c,
        dict(
            code=code,
            sell_price=money(price),
            shares=qty,
            sell_date=day,
            sell_fee=money(charge),
            account_type=kind,
            sell_reason=p.get("sell_reason", ""),
        ),
        "sell",
        p,
        "estimated" if cost_fee is None else "confirmed",
    )
    result["sell_id"] = sid
    stamp = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
    for a, r in zip(allocations, allowed):
        tid = r["id"]
        take = a["qty"]
        remain = r["shares"] - take
        c.execute(
            "UPDATE lots SET remaining=?,fee=? WHERE trade_id=?",
            (remain, r["fee"] - a["buy_fee"], tid),
        )
        if remain:
            c.execute(
                "UPDATE trades SET shares=?,buy_fee=?,updated_at=? WHERE id=?",
                (remain, money(r["fee"] - a["buy_fee"]), stamp, tid),
            )
            fields = [
                x[1] for x in c.execute("PRAGMA table_info(trades)") if x[1] != "id"
            ]
            values = dict(r, shares=take, buy_fee=money(a["buy_fee"]))
            tid = c.execute(
                f"INSERT INTO trades ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                [values[k] for k in fields],
            ).lastrowid
        c.execute(
            """UPDATE trades SET status='closed',sell_date=?,sell_price=?,sell_fee=?,sell_reason=?,net_pnl=?,
            net_pnl_pct=?,review_note=?,updated_at=? WHERE id=?""",
            (
                day,
                money(price),
                money(a["sell_fee"]),
                p.get("sell_reason", ""),
                money(a["realized"]),
                round(100 * a["realized"] / a["cost"], 2),
                p.get("review_note", r["review_note"]),
                stamp,
                tid,
            ),
        )
        c.execute(
            "INSERT INTO allocations VALUES(?,?,?,?,?,?,?)",
            (sid, a["buy_id"], take, a["cost"], a["sell_fee"], a["realized"], tid),
        )
    audit(
        c,
        "卖出",
        dict(payload=fingerprint, lots=allowed[: len(allocations)]),
        result,
        key,
    )
    db._reconcile_watchlist_holdings_conn(c, stamp)
    return result


def sale(payload, commit=False):
    cfg = db.get_settings()["account"]
    with db.get_conn() as c:
        c.execute("BEGIN IMMEDIATE" if commit else "BEGIN")
        return sell(c, payload, cfg, commit=commit)


def reverse_sale(sid, confirm=False):
    with db.get_conn() as c:
        c.execute("BEGIN IMMEDIATE" if confirm else "BEGIN")
        row = c.execute(
            "SELECT * FROM current_fills WHERE id=? AND side='sell'", (sid,)
        ).fetchone()
        if not row:
            raise ValueError("找不到有效卖出记录")
        if c.execute(
            "SELECT 1 FROM current_fills WHERE code=? AND account=? AND account_type=? AND id>?",
            (row["code"], row["account"], row["account_type"], sid),
        ).fetchone():
            raise ValueError("请按录入逆序更正")
        history = c.execute(
            """SELECT prior FROM ledger_audit WHERE action='卖出' AND json_extract(result,'$.sell_id')=?""",
            (sid,),
        ).fetchone()
        if not history:
            raise ValueError("旧版成交请保留原件，核对后再导入")
        originals = json.loads(history[0])["lots"]
        diff = dict(
            code=row["code"],
            restore=row["qty"],
            cash_delta=money(row["fee"] - row["qty"] * row["price"]),
        )
        if confirm:
            for r in originals:
                link = c.execute(
                    "SELECT closed_id FROM allocations WHERE sell_id=? AND buy_id=?",
                    (sid, r["buy_id"]),
                ).fetchone()
                if link[0] != r["id"]:
                    c.execute("DELETE FROM trades WHERE id=?", (link[0],))
                c.execute(
                    """UPDATE trades SET shares=?,buy_fee=?,status='open',sell_date='',sell_price=0,sell_fee=0,
                    sell_reason='',net_pnl=0,net_pnl_pct=0,review_note=? WHERE id=?""",
                    (r["shares"], r["buy_fee"], r["review_note"], r["id"]),
                )
                c.execute(
                    "UPDATE lots SET remaining=?,fee=? WHERE trade_id=?",
                    (r["shares"], r["fee"], r["id"]),
                )
            archive(c, [sid], "冲销卖出")
        return diff


def positions(day=None, quotes=None, kind="real"):
    day = day or now_beijing().date().isoformat()
    cfg = db.get_settings()["account"]
    grouped = defaultdict(list)
    with db.get_conn() as c:
        c.execute("BEGIN")
        rows = c.execute(
            """SELECT f.*,COALESCE((SELECT SUM(realized) FROM allocations WHERE sell_id=f.id),0) AS realized
        FROM current_fills f WHERE account_type=? AND day<=? ORDER BY day,clock,id""",
            (kind, day),
        )
        for row in rows:
            grouped[(row["account"], row["market"], row["code"])].append(dict(row))
        lots = {
            r["id"]: dict(r)
            for r in c.execute(
                "SELECT * FROM trades WHERE status='open' AND account_type=?", (kind,)
            )
        }
    out = []
    for (acct, market, code), records in grouped.items():
        unknown = {r["day"] for r in records if not r["clock"]}
        records.sort(
            key=lambda r: (r["day"], "" if r["day"] in unknown else r["clock"], r["id"])
        )
        q = base = realized = 0
        cycle = []
        for row in records:
            if not q:
                cycle = []
                base = realized = 0
            sign = 1 if row["side"] == "buy" else -1
            q += sign * row["qty"]
            base += sign * row["qty"] * row["price"] + row["fee"]
            realized += row["realized"]
            cycle.append(row)
        if q <= 0:
            continue
        batches = [
            lots[r["legacy_id"]]
            for r in records
            if r["side"] == "buy" and r["legacy_id"] in lots
        ]
        if sum(t["shares"] for t in batches) != q:
            raise ValueError("批次余额与成交流水不一致，请核对日期")
        available = sum(
            t["shares"]
            for t in batches
            if t["buy_date"] < day and trading(t["buy_date"]) and trading(day)
        )
        raw = sum(t["shares"] * cents(t["buy_price"]) for t in batches)
        cost = raw + sum(cents(t["buy_fee"]) for t in batches)
        quote = (quotes or {}).get(code) or {}
        price = cents(quote["price"]) if quote.get("price") else None
        previous = cents(quote["prev_close"]) if quote.get("prev_close") else None
        delta = sum(
            (1 if r["side"] == "buy" else -1) * r["qty"]
            for r in cycle
            if r["day"] == day
        )
        paid = sum(
            (1 if r["side"] == "buy" else -1) * r["qty"] * r["price"] + r["fee"]
            for r in cycle
            if r["day"] == day
        )
        out.append(
            dict(
                account_id=acct,
                market=market,
                code=code,
                name=batches[0]["name"],
                total=q,
                sellable=available,
                locked=q - available,
                raw=money(raw) / q,
                lot_cost=money(cost) / q,
                diluted=money(base) / q,
                base=money(base),
                realized=money(realized),
                unrealized=money(q * price - cost) if price else None,
                total_pnl=money(q * price - base) if price else None,
                today_pnl=money(q * price - (q - delta) * previous - paid)
                if price and previous
                else None,
                breakeven=breakeven(q, base, cfg),
                price=money(price),
                batches=batches,
                cycle=cycle,
                sell_fee=money(fee(q * price, True, cfg)) if price else None,
                review=cost - realized != base,
            )
        )
    return out


def cash_entry(p):
    value = cents(p["amount"])
    day = str(p.get("day", ""))
    if (
        not p.get("request_id")
        or not value
        or not day
        or dt.date.fromisoformat(day) > now_beijing().date()
    ):
        raise ValueError("核对日期和金额，入金为正，出金为负")
    with db.get_conn() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            """INSERT OR IGNORE INTO cashflows(account_type,account,day,kind,cents,request)
            VALUES('real','default',?,'transfer',?,?)""",
            (day, value, p["request_id"]),
        )
        if tuple(
            c.execute(
                "SELECT day,cents FROM cashflows WHERE request=?", (p["request_id"],)
            ).fetchone()
        ) != (day, value):
            raise ValueError("请求号已使用")
        return dict(ok=True)


def broker_csv(text, confirmation=None):
    """Explicit local column mapping. Validate and preview using a rolled-back write transaction."""
    import csv, io

    if not isinstance(text, str) or len(text) > 1_000_000:
        raise ValueError("文件过大")
    csv_rows = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    required = {
        "账户别名",
        "市场",
        "代码",
        "日期",
        "时间",
        "方向",
        "价格",
        "数量",
        "总费用",
        "成交编号",
    }
    if not csv_rows.fieldnames or not required.issubset(csv_rows.fieldnames):
        raise ValueError("字段缺失，请按示例映射交割单列名")
    rows = list(csv_rows)
    if not 1 <= len(rows) <= 500:
        raise ValueError("每次预览 1–500 笔已结算成交")
    cfg = db.get_settings()["account"]
    with db.get_conn() as c:
        c.execute("BEGIN IMMEDIATE")
        result = []
        for row in rows:
            day = row["日期"]
            if not trading(day) or day > now_beijing().date().isoformat():
                raise ValueError("成交日期待核")
            code = db.valid_code(row["代码"])
            if row["市场"] not in ("SH", "SZ") or not row["账户别名"]:
                raise ValueError("市场或账户别名待核")
            broker = row["成交编号"].strip()
            if not broker or row["方向"] not in ("买入", "卖出"):
                raise ValueError("须有成交编号和买卖方向")
            qty = quantity(row["数量"])
            price = db.valid_price(row["价格"])
            charge = db.valid_price(row["总费用"], True)
            if cents(price) != Decimal(str(price)) * 100:
                raise ValueError("价格分档异常")
            side = "buy" if row["方向"] == "买入" else "sell"
            p = dict(
                account_id=row["账户别名"],
                account_type="real",
                code=code,
                market=row["市场"],
                shares=qty,
                execution_time=row["时间"],
                broker_execution_id=broker,
                origin="交割单",
                strategy_id="unverified",
                strategy_name="待核实",
            )
            old = c.execute(
                "SELECT side,code,qty,price,fee FROM current_fills WHERE account=? AND market=? AND day=? AND broker_id=?",
                (p["account_id"], p["market"], day, broker),
            ).fetchone()
            if old and tuple(old) != (side, code, qty, cents(price), cents(charge)):
                raise ValueError("相同成交编号存在差异，请核对")
            result.append(
                dict(
                    day=day,
                    code=code,
                    side=side,
                    qty=qty,
                    price=price,
                    fee=charge,
                    duplicate=bool(old),
                )
            )
            if old:
                continue
            if side == "buy":
                db.create_trade(
                    dict(p, buy_date=day, buy_price=price, buy_fee=charge), connection=c
                )
            else:
                p.update(
                    sell_date=day,
                    sell_price=price,
                    sell_fee=charge,
                    request_id="csv_" + hashlib.sha256(dump(p).encode()).hexdigest(),
                )
                plan = sell(c, p, cfg)
                result[-1]["allocations"] = plan["allocations"]
                sell(c, dict(p, preview_id=plan["preview_id"]), cfg, commit=True)
        token = hashlib.sha256(dump([text, result]).encode()).hexdigest()
        if not confirmation:
            c.rollback()
        elif confirmation != token:
            raise ValueError("流水或分配变化，请重新预览")
        else:
            audit(c, "交割单导入", {}, result)
        return dict(rows=result, preview_id=token)
