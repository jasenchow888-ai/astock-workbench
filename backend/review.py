"""Close evidence, independent outcomes and once-per-trade-day digest."""

import datetime as dt
import json
import queue
import uuid
import threading
import time
from collections import Counter, OrderedDict
from . import (
    db,
    ledger,
    operations,
    market_data as md,
    monitor,
    telemetry,
    strategies as st,
)
from .forecast_features import features, VERSION, classify_gap, confirmed
from .storage import store

jobs = queue.Queue(8)
progress = OrderedDict()
lock = threading.Lock()
state = {"label": "等候 16:30", "forecast": "待命"}


def submit(codes):
    if not isinstance(codes, list) or not 1 <= len(codes) <= 30:
        raise ValueError("一次只能更新 1–30 个代码")
    codes = list(dict.fromkeys(db.valid_code(c) for c in codes))
    key = uuid.uuid4().hex
    with lock:
        if jobs.full():
            raise ValueError("任务队列已满")
        progress[key] = dict(status="queued", count=len(codes))
        while len(progress) > 50:
            progress.popitem(last=False)
        jobs.put_nowait((key, codes))
    return dict(id=key)


def save(code, now, bars, final):
    day = str(now.date())
    target = ledger.next_day(day)
    if not target or not ledger.trading(day) or final != day or now.hour < 15:
        return False
    f = features(bars, day)
    if not f:
        return False
    obj = dict(
        day=day,
        target=target,
        close=f["close"],
        version=VERSION,
        features=f,
        as_of=now.isoformat(timespec="seconds"),
        probability_status="unavailable",
        source="本地已确认日线，复权口径待核",
        reference=None,
    )
    with db.get_conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO forecast_records VALUES(?,?,?,?,?,?)",
            (code, day, target, VERSION, obj["as_of"], ledger.dump(obj)),
        )
    return True


def settle(code, now, bars, final):
    # Historical CSV may be adjusted. Retain observed prices, never treat them as certified raw gaps.
    today = str(now.date())
    with db.get_conn() as c:
        pending = c.execute(
            """SELECT day,target,version FROM forecast_records
          LEFT JOIN forecast_outcomes USING(code,day,version) WHERE code=? AND result IS NULL AND target<=?""",
            (code, final or ""),
        ).fetchall()
        for day, target, version in pending:
            if target > today or (target == today and now.hour < 15):
                continue
            done = confirmed(bars, target)
            if not done:
                continue
            b = done[-1]
            value = dict(
                date=target,
                open=b["open"],
                close=b["close"],
                label=None,
                at_0945=None,
                reason="复权及除权参考未核实，未计入命中",
            )
            c.execute(
                "INSERT OR IGNORE INTO forecast_outcomes VALUES(?,?,?,?)",
                (code, day, version, ledger.dump(value)),
            )


def read(code, as_of=""):
    with db.get_conn() as c:
        r = c.execute(
            """SELECT snapshot,result FROM forecast_records LEFT JOIN forecast_outcomes USING(code,day,version)
            WHERE code=? AND version=? AND as_of<=? ORDER BY day DESC LIMIT 1""",
            (code, VERSION, as_of or "9999"),
        ).fetchone()
    return dict(
        code=code,
        record=json.loads(r[0]) if r else None,
        outcome=json.loads(r[1]) if r and r[1] and not as_of else None,
        probability_status="unavailable",
        reason="缺少原始价与公司行动核验及样本外校准",
    )


def validation():
    with db.get_conn() as c:
        counts = c.execute(
            "SELECT COUNT(*),COUNT(DISTINCT day),COUNT(result) FROM forecast_records LEFT JOIN forecast_outcomes USING(code,day,version) WHERE version=?",
            (VERSION,),
        ).fetchone()
    return dict(
        version=VERSION,
        records=counts[0],
        distinct_days=counts[1],
        outcomes=counts[2],
        validated_samples=0,
        probability_status="unavailable",
        accuracy=None,
        log_loss=None,
        brier=None,
    )


def verified_counts(rows):
    # Explicit provenance contract for independently supplied, verified historical opens.
    labels = []
    seen = set()
    for r in sorted(rows, key=lambda r: r["date"]):
        if (
            not r.get("verified_raw")
            or not ledger.trading(r["date"])
            or r.get("suspended")
            or r.get("volume", 0) <= 0
            or r.get("abnormal")
            or r["date"] in seen
        ):
            continue
        ref = (
            r.get("exchange_reference")
            if r.get("corporate_action")
            else r.get("prior_close_ticks")
            if r.get("corporate_action") is False
            else None
        )
        label = classify_gap(r.get("open_ticks"), ref)
        if label:
            seen.add(r["date"])
            labels.append(label)
    return {
        n: dict(Counter(labels[-n:]), samples=len(labels[-n:])) for n in (20, 60, 120)
    }


def process(codes, now):
    final = db.get_meta("kline_finalized_dates", {}) or {}
    saved = 0
    for code in codes:
        bars = md.local_holding_bars(code, 180)
        settle(code, now, bars, final.get(code))
        saved += int(save(code, now, bars, final.get(code)))
    return saved


def daily(day):
    with db.get_conn() as c:
        row = c.execute("SELECT body FROM daily_reviews WHERE day=?", (day,)).fetchone()
        channels = dict(
            c.execute("SELECT channel,status FROM review_delivery WHERE day=?", (day,))
        )
    return dict(day=day, body=json.loads(row[0]) if row else None, channels=channels)


def generate(now):
    day = str(now.date())
    if not ledger.trading(day) or (now.hour, now.minute) < (16, 30):
        return
    if daily(day)["body"]:
        state["label"] = day + " 已生成"
        return
    summary = telemetry.get_daily_telemetry_summary(day, write_snapshot=False)
    rounds = summary["rounds"]
    assess = (
        rounds["scan_vs_hit_diagnosis"]
        if rounds["auto_rounds"]
        else "自动轮次未采集，原因未知"
    )
    scan = db.get_latest_scan() or {}
    selected = scan.get("results", []) if scan.get("scan_date") == day else []
    positions = ledger.positions(day)
    codes = list(
        dict.fromkeys(
            [p["code"] for p in positions]
            + [x["code"] for x in selected]
            + [x["code"] for x in db.list_watchlist("focus")]
        )
    )[:60]
    saved = process(codes, now)
    status = st.get_shared_market_state(allow_live_fetch=False)
    scene = (
        status.get("light")
        if status.get("date") == day and status.get("freshness") == "confirmed_close"
        else "收盘待核"
    )
    reasons = summary["coverage"]["reason_counts"]
    phone = f"{day} 收盘复盘 · 大盘 {scene}。自动 {rounds['auto_rounds']} 轮，{assess}。近期筛选 {len(selected)} 只，当日收盘证据 {saved} 份。概率待验证，请在本机核对风险与行情。"
    with db.get_conn() as c:
        manual = c.execute(
            "SELECT COUNT(*) FROM current_fills WHERE account_type='real' AND day=?",
            (day,),
        ).fetchone()[0]
        rows = []
        for p in positions:
            row = read(p["code"])["record"]
            mark = (
                round(row["close"] * p["total"] - p["base"], 2)
                if row and row["day"] == day
                else None
            )
            rows.append(
                dict(
                    code=p["code"],
                    locked=p["locked"],
                    pnl=mark,
                    hard=[x["hard_stop"] for x in p["batches"]],
                )
            )
        plans = []
        diffs = []
        try:
            plans = [
                dict(r)
                for r in c.execute(
                    "SELECT plan_id,version,code,source,status,shares,buy_price FROM trade_plan_versions WHERE trade_date=?",
                    (day,),
                )
            ]
            fills = [
                dict(r)
                for r in c.execute(
                    "SELECT code,side,qty,price,origin FROM current_fills WHERE account_type='real' AND day=?",
                    (day,),
                )
            ]
            planned = {p["code"]: p for p in plans}
            for fill in fills:
                plan = planned.get(fill["code"])
                if not plan:
                    diffs.append(dict(code=fill["code"], kind="人工操作无对应计划", fill=fill))
                elif fill["side"] == "buy" and plan.get("shares") and fill["qty"] != plan["shares"]:
                    diffs.append(
                        dict(
                            code=fill["code"],
                            kind="成交股数与计划不一致",
                            plan_shares=plan["shares"],
                            fill_qty=fill["qty"],
                        )
                    )
            for plan in plans:
                if plan["code"] not in {f["code"] for f in fills}:
                    diffs.append(dict(code=plan["code"], kind="有计划但当日无成交", plan_id=plan["plan_id"]))
        except Exception:
            diffs = [dict(kind="计划对照待核")]
        body = dict(
            summary=phone,
            reasons=reasons,
            positions=rows,
            executions=manual,
            delivery=summary["delivery_summary"],
            unobserved_seconds=summary["coverage"]["expected_seconds"]
            - summary["coverage"]["effective_seconds"],
            plans=plans,
            plan_diffs=diffs,
            next="复核最新公告、均价与完整分钟。行业扩散、策略期望、次日概率待核。",
        )
        if not c.execute(
            "INSERT OR IGNORE INTO daily_reviews VALUES(?,?,?)",
            (day, ledger.dump(body), now.isoformat()),
        ).rowcount:
            return
    state["label"] = day + " 已生成"
    operations.event("report", "REPORT", at=now)
    cfg = db.get_settings()
    if cfg["schedule"].get("report_push") is not True:
        return
    for channel in monitor._enabled_external_channels(cfg):
        with db.get_conn() as c:
            if not c.execute(
                "INSERT OR IGNORE INTO review_delivery VALUES(?,?,'unknown')",
                (day, channel),
            ).rowcount:
                continue
        outcome = "unknown"
        try:
            current = db.get_settings()
            if current["schedule"].get(
                "report_push"
            ) is not True or channel not in monitor._enabled_external_channels(current):
                continue
            detail = monitor.dispatch_external_notification(
                "工作台收盘复盘",
                phone,
                return_detail=True,
                only_channel=channel,
                temporary=current["notify"],
            )
            outcome = (
                "platform_accepted"
                if detail.get("ok")
                else "unknown"
                if detail.get("has_unknown")
                else "failed"
            )
        except Exception:
            pass
        with db.get_conn() as c:
            c.execute(
                "UPDATE review_delivery SET status=? WHERE day=? AND channel=?",
                (outcome, day, channel),
            )
        operations.event(
            "report",
            {
                "platform_accepted": "PLATFORM_ACCEPTED",
                "unknown": "DELIVERY_UNKNOWN",
                "failed": "DELIVERY_FAILED",
            }[outcome],
        )


def worker():
    due = 0
    while store.active:
        try:
            if time.monotonic() >= due:
                due = time.monotonic() + 45
                now = md.now_beijing()
                if ledger.trading(str(now.date())) and now.hour >= 15:
                    with db.get_conn() as c:
                        pending = [
                            r[0]
                            for r in c.execute(
                                """SELECT DISTINCT code FROM forecast_records LEFT JOIN forecast_outcomes USING(code,day,version)
                            WHERE result IS NULL AND target<=? ORDER BY target DESC LIMIT 100""",
                                (str(now.date()),),
                            )
                        ]
                    if pending:
                        dates = db.get_meta("kline_finalized_dates", {})
                        for code in pending:
                            settle(
                                code,
                                now,
                                md.local_holding_bars(code, 180),
                                dates.get(code),
                            )
                    generate(now)
                else:
                    state["label"] = (
                        "等候 16:30" if ledger.trading(str(now.date())) else "休市"
                    )
            key, codes = jobs.get(timeout=2)
        except queue.Empty:
            continue
        except Exception:
            operations.event("report", "FAILED")
            state["label"] = "任务异常"
            time.sleep(3)
            continue
        state["forecast"] = "核验中"
        try:
            progress[key] = dict(status="done", saved=process(codes, md.now_beijing()))
        except Exception:
            progress[key] = dict(status="failed")
        finally:
            jobs.task_done()
            state["forecast"] = "待命"
