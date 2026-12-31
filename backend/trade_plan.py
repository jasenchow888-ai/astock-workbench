"""Read-only assessment. Only scanner final audit can produce a live entry."""

import hashlib
from statistics import fmean
from . import db, ledger, quotes, market_data as md, strategies as st
from .forecast_features import features, confirmed, coach, missing_states, weekly
from . import portfolio_risk
from .intraday_scanner import _session_bucket_for_time


def version(data):
    return hashlib.sha256(ledger.dump(data).encode()).hexdigest()[:16]


def _ensure_plan_columns(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(trade_plan_versions)").fetchall()}
    if not cols:
        return
    if "formal_allowed" not in cols:
        conn.execute("ALTER TABLE trade_plan_versions ADD COLUMN formal_allowed INTEGER NOT NULL DEFAULT 1")
    if "red_countertrend" not in cols:
        conn.execute("ALTER TABLE trade_plan_versions ADD COLUMN red_countertrend INTEGER NOT NULL DEFAULT 0")
    if "formal_block_reason" not in cols:
        conn.execute("ALTER TABLE trade_plan_versions ADD COLUMN formal_block_reason TEXT NOT NULL DEFAULT ''")


def ensure_schema(conn=None):
    if conn is not None:
        _ensure_plan_columns(conn)
        return
    with db.get_conn() as c:
        _ensure_plan_columns(c)


def freeze(payload):
    """Persist an immutable plan version shared by stars, dynamic candidates and alerts.
    P0-2: Red-light / non-formal observations MUST persist as COUNTERTREND_OBSERVED (or OBSERVED)
    with formal_allowed=0 and formal shares=0, NEVER status='READY'.
    """
    day = payload["trade_date"]
    code = db.valid_code(payload["code"])
    p_inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    red_ct = bool(payload.get("red_countertrend", p_inner.get("red_countertrend", False)))
    formal_allowed = bool(payload.get("formal_allowed", p_inner.get("formal_allowed", not red_ct)))
    if red_ct:
        formal_allowed = False
    formal_block_reason = str(
        payload.get("formal_block_reason")
        or p_inner.get("formal_block_reason")
        or ("大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行。" if red_ct else "")
    )
    raw_status = str(payload.get("status") or ("COUNTERTREND_OBSERVED" if red_ct else "READY"))
    if (not formal_allowed) or red_ct:
        if raw_status in ("READY", "SENT", "pending", "shadow_ready"):
            raw_status = "COUNTERTREND_OBSERVED" if red_ct else "OBSERVED"
    stored_shares = 0 if ((not formal_allowed) or red_ct) else int(payload.get("shares") or 0)
    plan_id = payload.get("plan_id") or (("逆势观察-" if red_ct else "计划-") + version([code, day, payload.get("source"), raw_status]))
    fingerprint = version(
        [
            code,
            day,
            payload.get("source"),
            raw_status,
            formal_allowed,
            red_ct,
            stored_shares,
            payload.get("buy_price"),
            payload.get("max_buy_price"),
            payload.get("hard_stop"),
            payload.get("target_price"),
        ]
    )
    with db.get_conn() as c:
        _ensure_plan_columns(c)
        last = c.execute(
            "SELECT MAX(version) FROM trade_plan_versions WHERE plan_id=?", (plan_id,)
        ).fetchone()[0]
        ver = int(last or 0) + 1
        c.execute(
            """INSERT INTO trade_plan_versions
               (plan_id,version,code,trade_date,source,status,shares,buy_price,max_buy,hard_stop,target,fingerprint,expires,created,
                formal_allowed,red_countertrend,formal_block_reason)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                plan_id,
                ver,
                code,
                day,
                payload.get("source") or "dynamic",
                raw_status,
                stored_shares,
                None if payload.get("buy_price") is None else ledger.cents(payload["buy_price"]),
                None if payload.get("max_buy_price") is None else ledger.cents(payload["max_buy_price"]),
                None if payload.get("hard_stop") is None else ledger.cents(payload["hard_stop"]),
                None if payload.get("target_price") is None else ledger.cents(payload["target_price"]),
                fingerprint,
                payload.get("expires"),
                payload.get("created") or md.now_beijing().strftime("%Y-%m-%d %H:%M:%S"),
                1 if formal_allowed else 0,
                1 if red_ct else 0,
                formal_block_reason,
            ),
        )
    return dict(
        plan_id=plan_id,
        version=ver,
        status=raw_status,
        fingerprint=fingerprint,
        shares=stored_shares,
        formal_allowed=formal_allowed,
        red_countertrend=red_ct,
        formal_block_reason=formal_block_reason,
    )


def current_version(code, day, now=None):
    try:
        with db.get_conn() as c:
            _ensure_plan_columns(c)
            row = c.execute(
                """SELECT * FROM trade_plan_versions WHERE code=? AND trade_date=?
                   ORDER BY created DESC, rowid DESC LIMIT 1""",
                (code, day),
            ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    d = dict(row)
    d["formal_allowed"] = bool(d.get("formal_allowed", 1)) and not bool(d.get("red_countertrend", 0))
    d["red_countertrend"] = bool(d.get("red_countertrend", 0))
    d["formal_block_reason"] = str(d.get("formal_block_reason") or "")
    return d


def revoke(plan_id, ver, status):
    with db.get_conn() as c:
        c.execute(
            "UPDATE trade_plan_versions SET status=? WHERE plan_id=? AND version=? AND status NOT IN ('VOIDED','EXPIRED','PLAN_CHANGED')",
            (status, plan_id, ver),
        )


def _is_expired(expires_raw, now):
    if not expires_raw:
        return False
    try:
        ts = datetime.fromisoformat(str(expires_raw).replace(" ", "T"))
        if ts.tzinfo is not None:
            ts = ts.astimezone(md.BJ_TZ).replace(tzinfo=None)
        cur = now.astimezone(md.BJ_TZ).replace(tzinfo=None) if getattr(now, "tzinfo", None) else now
        return cur > ts
    except Exception:
        norm = str(expires_raw).replace("T", " ")[:19]
        return bool(norm) and now.strftime("%Y-%m-%d %H:%M:%S") > norm


def watch_changed(code, frozen):
    if (frozen.get("source") or "") != "star":
        return False
    item = next((w for w in db.list_watchlist() if w["code"] == code), None)
    if not item:
        return False
    checks = (
        ("buy_plan_price", "buy_price"),
        ("hard_stop_price", "hard_stop"),
        ("target_price", "target"),
    )
    for w_key, f_key in checks:
        f_val = frozen.get(f_key)
        w_raw = float(item.get(w_key) or 0)
        if f_val and w_raw and ledger.cents(w_raw) != f_val:
            return True
    return False


def t_trial(pos, p, cfg):
    q = ledger.quantity(p["shares"])
    if q % 100 or q > pos["sellable"]:
        raise ValueError("须使用已有可卖底仓，回补为100股整手")
    b, s = [ledger.cents(db.valid_price(p[k])) for k in ("buy", "sell")]
    friction = ledger.cents(db.valid_price(p.get("slippage", 0), True))
    minimum = ledger.cents(db.valid_price(p.get("minimum", 0), True))
    if min(b, s) <= 0:
        raise ValueError("买卖价格无效")
    bf = ledger.fee(b * q, False, cfg)
    sf = ledger.fee(s * q, True, cfg)
    spent = b * q + bf
    received = s * q - sf
    diff = received - spent - friction
    limit = ledger.breakeven(q, spent + friction + max(1, minimum), cfg)
    return dict(
        qty=q,
        buy_fee=ledger.money(bf),
        sell_fee=ledger.money(sf),
        improvement=ledger.money(diff),
        min_gap=round(limit - ledger.money(b), 2),
        diluted=ledger.money(ledger.cents(pos["base"]) - diff) / pos["total"],
        locked=pos["locked"] + q,
        buy_first_cash=ledger.money(spent),
        sell_first_cash=ledger.money(max(0, spent - received)),
        only_buy=pos["total"] + q,
        only_sell=pos["total"] - q,
        executable=False,
    )


def holding(pos, q, cfg, day, fresh):
    qty = pos["sellable"]
    bid = q.get("bid1") if fresh else None
    flows = []
    for t in pos["batches"]:
        lock = (
            t["buy_date"] >= day
            or not ledger.trading(t["buy_date"])
            or not ledger.trading(day)
        )
        price = q.get("price") if fresh else None
        hard = t.get("hard_stop") or 0
        target = t.get("target_price") or 0
        status = (
            "报价待核"
            if not price
            else "触及硬止损"
            if price <= hard
            else "触及目标"
            if target and price >= target
            else "进入软保护区，待尾盘确认"
            if price <= (t.get("soft_stop") or 0)
            else "持有观察"
        )
        flows.append(
            dict(
                id=t["id"],
                qty=t["shares"],
                price=t["buy_price"],
                hard=hard,
                soft=t.get("soft_stop"),
                target=target,
                locked=lock,
                peak=t.get("peak_price"),
                status=status,
                unlock=ledger.next_day(t["buy_date"]),
            )
        )
    receipts = None
    if bid and bid > 0 and qty:
        gross = qty * ledger.cents(bid)
        receipts = ledger.money(gross - ledger.fee(gross, True, cfg))
    return {
        k: pos[k]
        for k in (
            "account_id",
            "total",
            "sellable",
            "locked",
            "lot_cost",
            "diluted",
            "breakeven",
            "realized",
            "base",
        )
    } | dict(lots=flows, bid_proceeds=receipts)


def assessment(code, now=None):
    code = db.valid_code(code)
    now = now or md.now_beijing()
    day = str(now.date())
    final = db.get_meta("kline_finalized_dates", {}).get(code)
    expected = str(md.latest_cn_trading_date(now.date(), include_today=now.hour >= 15))
    rows = md.local_holding_bars(code, 180)
    cutoff = min(expected, final or expected)
    bars = confirmed(rows, cutoff)
    f = features(bars, cutoff)
    market = st.get_shared_market_state(max_age_sec=12, allow_live_fetch=False)
    gate = market.get("level") or "unconfirmed"
    cfg = db.get_settings()["account"]
    account = db.ledger_cash(cfg)
    inventory = db.list_trades("open", "real")
    qmap = quotes.recent({code} | {t["code"] for t in inventory}, 86400)
    q = qmap.get(code, {})
    source = md.parse_quote_timestamp_bj(q.get("time"))
    age = round((now - source).total_seconds(), 2) if source else None

    def current(item):
        return bool(
            item
            and md.is_quote_fresh_for_live(
                item, now, max_stale_seconds=30, allow_post_close=True
            )[0]
        )

    fresh = current(q) and 0 <= age <= 30
    held = (
        [
            holding(r, q, cfg, day, fresh)
            for r in ledger.positions(day)
            if r["code"] == code
        ]
        if any(t["code"] == code for t in inventory)
        else []
    )
    valuation = all(current(qmap.get(t["code"])) for t in inventory)
    used = (
        sum(qmap[t["code"]]["price"] * t["shares"] for t in inventory)
        if valuation
        else None
    )
    reserved, items = db.get_active_reserved_cash(day)
    cash = (
        round(max(0, account["cash"] - reserved), 2)
        if account["verified"] and valuation
        else None
    )
    void = db.is_code_voided_today(day, code)
    window = ledger.trading(day) and _session_bucket_for_time(now)[0]
    blocks = []
    if void:
        blocks.append("VOIDED")
    if held:
        blocks.append("HOLDING")
    if not window:
        blocks.append("WINDOW_CLOSED")
    if gate == "red":
        blocks.append("MARKET_RED")
    elif (
        gate not in ("green", "yellow")
        or market.get("freshness") != "intraday_live"
        or not market.get("v1_eligible")
        or not md.is_quote_fresh_for_live(
            market.get("live_quote"), now, max_stale_seconds=30
        )[0]
    ):
        blocks.append("MARKET_UNCONFIRMED")
    if not fresh:
        blocks.append("QUOTE_STALE")
    ask = q.get("ask1")
    if not ask or not q.get("bid1") or q["bid1"] > ask or not q.get("volume"):
        blocks.append("NO_BOOK")
    if cash is None or cash <= 0:
        blocks.append("CASH_OR_POSITION")
    if not f or len(bars) < 60 or final != expected:
        blocks.append("HISTORY")
    active = db.get_active_discovery_plan(day, code)
    params = (db.get_strategy("v1_ultrashort") or {}).get("params", {})
    n = int(params.get("pullback_ma", 10))
    band = float(params.get("pullback_band_pct", 3)) / 100
    zone = plan = None
    after = final == day and now.hour >= 15
    if len(bars) >= 60 and n in (5, 10, 20):
        ma = fmean(b["close"] for b in bars[-n:])
        floor = ma * (1 - 0.6 * band)
        cap = ma * (1 + band)
        if active and active.get("pattern_upper_bound") and not after:
            cap = min(cap, active["pattern_upper_bound"])
        lo = min(b["low"] for b in bars[-5:])
        hi = max(b["high"] for b in bars[-60:])
        zone = dict(ma=ma, n=n, low=lo, high=hi, floor=floor, cap=cap)
        if fresh and not after and q.get("prev_close") != f["close"]:
            blocks.append("REFERENCE")
        if (
            fresh
            and ask
            and ask > 0
            and not after
            and not held
            and "HISTORY" not in blocks
            and "REFERENCE" not in blocks
        ):
            if ask > cap:
                blocks.append("OVER_PRICE")
            if ask < floor:
                blocks.append("WAIT_ZONE")
            if q.get("low") and cash is not None:
                plan = st.build_structural_opportunity_plan(
                    ask,
                    q["low"],
                    lo,
                    hi,
                    False,
                    cfg,
                    used_mv=(used or 0) + reserved,
                    available_cash=cash,
                    pattern_lower_bound=floor,
                    pattern_upper_bound=cap,
                    market=market,
                )
                if not plan["eligible"]:
                    blocks.append("NO_LOT")
    frozen = current_version(code, day, now)
    formal = 0
    plan_status = None
    dynamic_ready = False
    frozen_formal_allowed = True
    frozen_red_ct = False
    frozen_block_reason = ""
    reverify_required = False
    if frozen:
        plan_status = frozen["status"]
        frozen_red_ct = bool(frozen.get("red_countertrend", False)) or (plan_status == "COUNTERTREND_OBSERVED")
        frozen_formal_allowed = bool(frozen.get("formal_allowed", True)) and not frozen_red_ct
        frozen_block_reason = str(frozen.get("formal_block_reason") or "")
        if frozen["status"] in ("READY", "SENT", "OBSERVED", "COUNTERTREND_OBSERVED", "DELIVERY_UNKNOWN") and not held:
            if _is_expired(frozen.get("expires"), now):
                revoke(frozen["plan_id"], frozen["version"], "EXPIRED")
                blocks.append("EXPIRED")
                plan_status = "EXPIRED"
            elif watch_changed(code, frozen):
                revoke(frozen["plan_id"], frozen["version"], "PLAN_CHANGED")
                blocks.append("PLAN_CHANGED")
                plan_status = "PLAN_CHANGED"
            elif frozen_red_ct or not frozen_formal_allowed or plan_status == "COUNTERTREND_OBSERVED":
                # P0-2: Countertrend / non-formal observation NEVER holds formal shares and NEVER auto-upgrades on light flip!
                formal = 0
                dynamic_ready = False
                if gate in ("green", "yellow"):
                    reverify_required = True
                    blocks.append("REVERIFY_REQUIRED")
            else:
                formal = int(frozen["shares"] or 0)
                if frozen["status"] == "READY" and formal > 0 and (frozen.get("source") or "") == "dynamic":
                    dynamic_ready = True
    if not held and not dynamic_ready:
        blocks.extend(["M1_UNVERIFIED", "ANN_INCOMPLETE"])
    # A preserved audit is shown separately. Never revive an old notification on refresh.
    audit = next(
        (
            x
            for x in db.list_opportunity_events(day)
            if x["code"] == code and x.get("payload", {}).get("expires")
        ),
        None,
    )
    if audit:
        audit = {
            k: audit.get(k)
            for k in (
                "status",
                "created_at",
                "buy_price",
                "shares",
                "max_buy_price",
                "hard_stop",
                "target_price",
                "payload",
            )
        }
    revision = version([inventory, cash, items, cfg])
    identity = (
        frozen["plan_id"]
        if frozen
        else (active.get("plan_id") if active and not after else None)
    )
    eff_formal_allowed = bool(gate in ("green", "yellow") and frozen_formal_allowed and not frozen_red_ct and not reverify_required)
    result = dict(
        code=code,
        plan_id=identity or "观察-" + version([code, cutoff, zone]),
        source_time=q.get("time"),
        received_at=q.get("received_at"),
        age=age,
        fresh=fresh,
        price=q.get("price"),
        ask=ask,
        bid=q.get("bid1"),
        vwap=q.get("vwap") if q.get("amount") and q.get("volume") else None,
        trade_date=day,
        as_of=now.isoformat(timespec="seconds"),
        ledger_revision=revision,
        phase="HOLDING"
        if held
        else "VOIDED"
        if void
        else "COUNTERTREND_OBSERVED"
        if (frozen_red_ct and not held)
        else "PREPLAN"
        if not window
        else "BLOCKED"
        if len(blocks) > 2
        else "WAIT_STABILIZE",
        cash=cash,
        reserved=reserved,
        used=used,
        budget=cfg["max_risk_yuan"],
        min_rr=cfg["min_rr"],
        holdings=held,
        structure=zone,
        plan=plan,
        formal_shares=formal,
        plan_version=None if not frozen else frozen["version"],
        plan_status=plan_status,
        formal_allowed=eff_formal_allowed,
        red_countertrend=bool(frozen_red_ct or gate == "red"),
        formal_block_reason=frozen_block_reason or ("大盘红灯，逆势机会观察，正式策略暂不放行。" if gate == "red" else ("变灯后须重检行情/资金/公告，旧观察不得自动升级" if reverify_required else "")),
        reverify_required=reverify_required,
        last_audit=audit,
        executable=bool(formal and not blocks and frozen and frozen["status"] == "READY" and frozen_formal_allowed and not frozen_red_ct),
        features=f,
        confirmed_close=final == expected and bool(f),
        coach=coach(f, gate, blocks),
        next_day=ledger.next_day(day),
        reasons=blocks,
        missing=missing_states(f, bars),
        weekly=weekly(rows, cutoff),
        cash_trust=portfolio_risk.cash_trust(cfg),
        portfolio=portfolio_risk.snapshot(day),
        expiry=portfolio_risk.expiry(day),
        exit_plan=portfolio_risk.exit_preview(code, day=day) if held else None,
        add_preview=None,
    )
    if held and q.get("ask1") and cash is not None:
        try:
            result["add_preview"] = portfolio_risk.add_preview(
                code, 100, q["ask1"], day=day
            )
        except ValueError:
            result["add_preview"] = None
    result["snapshot_id"] = version(
        {k: v for k, v in result.items() if k not in ("age", "as_of")}
    )
    remember(result)
    return result


_last_remembered = {}


def remember(result):
    if not result.get("snapshot_id") or not result.get("code"):
        return
    code = result["code"]
    snap_id = result["snapshot_id"]
    now_mono = time.monotonic()
    prev = _last_remembered.get(code)
    if prev and prev[0] == snap_id and now_mono - prev[1] < 30.0:
        return
    _last_remembered[code] = (snap_id, now_mono)
    try:
        with db.get_conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO coach_snapshots VALUES(?,?,?,?)",
                (
                    code,
                    result.get("as_of") or "",
                    snap_id,
                    ledger.dump(
                        {
                            k: result.get(k)
                            for k in (
                                "code",
                                "as_of",
                                "plan_id",
                                "plan_version",
                                "formal_shares",
                                "phase",
                                "reasons",
                                "price",
                                "missing",
                                "coach",
                            )
                        }
                    ),
                ),
            )
            c.execute(
                """DELETE FROM coach_snapshots WHERE code=? AND snapshot_id NOT IN (
                    SELECT snapshot_id FROM coach_snapshots WHERE code=? ORDER BY as_of DESC LIMIT 30)""",
                (code, code),
            )
    except Exception:
        pass


def history(code, as_of=""):
    code = db.valid_code(code)
    with db.get_conn() as c:
        if as_of:
            row = c.execute(
                "SELECT body FROM coach_snapshots WHERE code=? AND as_of<=? ORDER BY as_of DESC LIMIT 1",
                (code, as_of),
            ).fetchone()
            return dict(code=code, mode="history", record=None if not row else __import__("json").loads(row[0]))
        rows = c.execute(
            "SELECT as_of,snapshot_id,body FROM coach_snapshots WHERE code=? ORDER BY as_of DESC LIMIT 30",
            (code,),
        ).fetchall()
    return dict(
        code=code,
        mode="live",
        records=[dict(as_of=r[0], snapshot_id=r[1], body=__import__("json").loads(r[2])) for r in rows],
    )


# A read only returns a published assessment. Pages share work for the same security.
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading
import time

_publish_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="plan-preview")
_published = OrderedDict()
_pending = set()


def request_snapshot(code):
    code = db.valid_code(code)
    with _publish_lock:
        cached = _published.get(code)
        if cached and time.monotonic() - cached[0] < 2:
            return {"status": "cached", "code": code}
        if code in _pending:
            return {"status": "queued", "code": code}
        if len(_pending) >= 12:
            raise ValueError("计划任务繁忙，请稍后刷新")
        _pending.add(code)

    def calculate():
        try:
            data = assessment(code)
        except Exception:
            data = {"status": "failed", "code": code}
        finally:
            with _publish_lock:
                _published[code] = (time.monotonic(), data)
                _published.move_to_end(code)
                if len(_published) > 128:
                    _published.popitem(last=False)
                _pending.discard(code)

    _pool.submit(calculate)
    return {"status": "queued", "code": code}


def published(code):
    code = db.valid_code(code)
    with _publish_lock:
        item = _published.get(code)
        if code in _pending or not item:
            return {"status": "waiting", "code": code}
        age = time.monotonic() - item[0]
        data = item[1]
        if age > 15 or (data.get("fresh") and age + data["age"] > 30):
            return {
                "status": "stale",
                "code": code,
                "source_time": data.get("source_time"),
            }
        return dict(data, cache_age_sec=round(age, 2))
