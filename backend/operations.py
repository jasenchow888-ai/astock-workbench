"""Local, bounded operational log. No free-form payloads, URLs or exception text."""

from collections import Counter
from datetime import date, datetime
import json
import queue
import re
import sqlite3
import threading
import uuid
from pathlib import Path

from . import db
from .storage import TEST, VERSION, store
from .market_data import now_beijing

LABELS = {
    "NETWORK_ERROR": "网络连接异常",
    "PROXY_CHANGED": "网络配置更新",
    "TIMEOUT": "网络超时",
    "INVALID_RESPONSE": "响应校验失败",
    "UPSTREAM_HTTP": "数据源响应异常",
    "NO_AUTO_ROUNDS": "未采集到自动轮次",
    "WORKER_STALLED": "后台停顿",
    "LOCAL_API_ERROR": "本地接口异常",
    "USER_DISABLED": "手动关闭",
    "WINDOW_CLOSED": "非入场时段",
    "MARKET_RED": "红灯限制新仓",
    "MARKET_UNCONFIRMED": "市场未确认或策略受限",
    "UNIVERSE_DATA_MISSING": "缺少可达池数据",
    "QUOTE_STALE": "行情过期或缺失",
    "LOW_COVERAGE": "有效覆盖不足",
    "RATE_LIMIT": "上游限流",
    "M1_MISSING": "分钟核验缺失",
    "NOT_IN_ENTRY_ZONE": "未进入形态区间",
    "WAIT_STABILIZE": "未确认企稳",
    "VOIDED": "计划当日作废",
    "ANN_INCOMPLETE": "公告未核全",
    "ANN_RISK": "公告风险",
    "STOP_TOO_WIDE": "保护距离不符",
    "RR_BELOW_MIN": "费后净比不足",
    "RISK_BUDGET": "风险超限",
    "CASH_OR_POSITION": "资金或仓位不足",
    "DEDUP": "重复占位",
    "QUOTA": "额度已满",
    "SHADOW_ONLY": "工程观察，正式外发关闭",
    "CHANNEL_NOT_CONFIGURED": "通道未配置",
    "QUEUED": "已排队",
    "PLATFORM_ACCEPTED": "平台接受",
    "DELIVERY_FAILED": "投递失败",
    "DELIVERY_UNKNOWN": "投递结果未知",
    "OBSERVED": "仅到价观察",
    "LOCAL_ONLY": "本地生成",
    "UNVERIFIED": "未核验",
    "ROUND": "扫描完成",
    "PATROL": "持仓巡检",
    "REPORT": "收盘复盘",
    "READY": "终审通过",
    "OK": "成功",
    "FAILED": "失败",
    "START": "启动",
    "STOP": "停止",
    "RECOVERED": "已恢复",
    "STAGE_SKIPPED": "跳过二阶段",
    "BACKLOG": "积压待核",
    "NO_HISTORY": "缺少历史资料",
    "UPDATE": "行情更新",
    "SETTING": "设置修改",
    "PROTECTION": "调整保护",
    "TRADE": "记录成交",
    "WATCH": "自选调整",
    "MIGRATE": "账本迁移",
    "BACKUP": "备份",
    "SCAN": "筛股",
    "MONITOR": "监控开关",
    "IMPORT": "导入",
    "REVIEW": "待核对",
}
_queue = queue.Queue(1024)
_worker = None
_lock = threading.Lock()
lost = 0


def _path():
    return Path(db.STORAGE_DIR) / "operations.sqlite"


def _write(entries):
    if not TEST:
        store.verify()
    conn = sqlite3.connect(_path(), timeout=0.25)
    try:
        with conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY, ts TEXT, source TEXT, job TEXT, reason TEXT, severity TEXT,
                symbol TEXT, duration REAL, version TEXT, correlation TEXT)""")
            conn.execute("CREATE INDEX IF NOT EXISTS by_time ON events(ts,id)")
            conn.executemany(
                "INSERT INTO events VALUES (NULL,?,?,?,?,?,?,?,?,?)", entries
            )
            conn.execute(
                "DELETE FROM events WHERE ts < date(?, '-90 days') OR id <= (SELECT MAX(id)-80000 FROM events)",
                (entries[-1][0],),
            )
    finally:
        conn.close()


def _run():
    global lost
    while True:
        rows = [_queue.get()]
        while len(rows) < 100 and not _queue.empty():
            rows.append(_queue.get_nowait())
        try:
            _write(rows)
        except Exception:
            lost += len(rows)


def event(
    job, reason, symbol="", *, manual=False, elapsed=None, at=None, correlation=None
):
    global _worker, lost
    if not store.active and not TEST:
        return
    if reason not in LABELS:
        reason = "UNVERIFIED"
    if job not in {
        "dynamic",
        "star",
        "holding",
        "report",
        "network",
        "scanner",
        "domestic",
        "notification",
        "overseas",
        "app",
        "ledger",
        "forecast",
        "email",
        "feishu",
        "dingtalk",
        "health",
        "upstream",
    }:
        job = "app"
    error = reason in {
        "WORKER_STALLED",
        "LOCAL_API_ERROR",
        "QUOTE_STALE",
        "RATE_LIMIT",
        "M1_MISSING",
        "FAILED",
        "LOW_COVERAGE",
        "DELIVERY_FAILED",
        "DELIVERY_UNKNOWN",
        "NETWORK_ERROR",
        "TIMEOUT",
        "INVALID_RESPONSE",
        "UPSTREAM_HTTP",
    }
    row = (
        (at or now_beijing()).strftime("%Y-%m-%d %H:%M:%S"),
        "manual" if manual else "auto",
        job,
        reason,
        "error"
        if error
        else "alert"
        if reason in ("PLATFORM_ACCEPTED", "LOCAL_ONLY", "QUEUED", "OBSERVED")
        else "info",
        symbol if re.fullmatch("[0-9]{6}", str(symbol)) else "",
        elapsed,
        VERSION,
        correlation or uuid.uuid4().hex,
    )
    try:
        if TEST:
            _write([row])
            return
        with _lock:
            if not _worker or not _worker.is_alive():
                _worker = threading.Thread(
                    target=_run, daemon=True, name="operation-log"
                )
                _worker.start()
        _queue.put_nowait(row)
    except Exception:
        lost += 1


def records(day, source="", symbol="", severity="", reason="", page=0, *, export=False):
    day = date.fromisoformat(day).isoformat()
    if not _path().exists():
        return []
    conn = sqlite3.connect(_path().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    conn.row_factory = sqlite3.Row
    try:
        where = ["ts>=?", "ts<=?"]
        args = [day, day + " 23:59:59"]
        for name, value in [
            ("source", source),
            ("symbol", symbol),
            ("severity", severity),
            ("reason", reason),
        ]:
            if value:
                where.append(name + "=?")
                args.append(value)
        cols = "ts,source,job,reason,severity,duration,version" if export else "*"
        rows = conn.execute(
            "SELECT "
            + cols
            + " FROM events WHERE "
            + " AND ".join(where)
            + " ORDER BY ts DESC,id DESC LIMIT ? OFFSET ?",
            [*args, 80000 if export else 50, 50 * max(0, page)],
        )
        return [dict(r) for r in rows]
    finally:
        conn.close()


def audit_action(path, method, success):
    if method not in ("POST", "PUT", "DELETE") or not path.startswith("/api/"):
        return
    part = path.split("/")[2]
    action = {
        "trades": "PROTECTION" if method == "PUT" else "TRADE",
        "settings": "SETTING",
        "scan": "SCAN",
        "data": "UPDATE",
        "discovery": "MONITOR" if path.endswith("toggle") else "SCAN",
        "monitor": "MONITOR",
        "watchlist": "WATCH",
        "strategies": "SETTING",
        "backup": "IMPORT",
        "storage": "MIGRATE" if path.endswith("bind") else "BACKUP",
        "notify": "REVIEW",
        "schedule": "SETTING",
        "ledger": "TRADE",
        "reports": "REPORT",
        "forecast": "UPDATE",
        "trade-plans": "WATCH",
    }.get(part)
    if action and not path.endswith(("/preview", "/evaluate")):
        event("app", action if success else "FAILED", manual=True)


def coverage(rows, day, regular, tail):
    """Count slots once. Missing records have unknown cause, including start/end gaps."""
    day = date.fromisoformat(day).isoformat()
    slots = {}
    reasons = Counter()
    funnel = Counter()
    symbols = {}
    if db.is_valid_cn_trading_date(day):
        for start, stop, step in (
            (570, 690, regular),
            (780, 870, regular),
            (870, 900, tail),
        ):
            for sec in range(start * 60, stop * 60, step):
                slots[sec] = [min(step, stop * 60 - sec), False, False, False]
    for r in rows:
        ts = datetime.fromisoformat(r["ts"])
        sec = ts.hour * 3600 + ts.minute * 60 + ts.second
        matched = next((v for k, v in slots.items() if k <= sec < k + v[0]), None)
        codes = set(r.get("reasons") or []) & LABELS.keys()
        if r.get("rate_limited"):
            codes.add("RATE_LIMIT")
        if not r.get("reachable_count"):
            codes.add("UNIVERSE_DATA_MISSING")
        elif r.get("coverage_pct", 0) < 85:
            codes.add("LOW_COVERAGE")
        if "reasons" not in r:
            codes.add("UNVERIFIED")
        reasons.update(codes)
        if matched:
            matched[1] = True
            matched[2] |= bool(r.get("ok") and r.get("coverage_pct", 0) >= 85)
            matched[3] |= bool(
                matched[2] and r.get("evaluated") and not r.get("stage2_backlog")
            )
        for k in (
            "stage1_total",
            "stage2_checked",
            "stabilized",
            "passed",
            "dispatched_count",
        ):
            funnel[k] += int(r.get(k, 0))
        for k, values in r.get("distinct", {}).items():
            if k in ("stage1", "stabilized", "passed"):
                symbols.setdefault(k, set()).update(values)
    if not rows:
        reasons["NO_AUTO_ROUNDS"] = 1
    gaps = []
    for sec, (length, seen, valid, evaluated) in slots.items():
        if valid:
            continue
        state = "异常" if seen else "未采集"
        if gaps and gaps[-1][1] == sec and gaps[-1][2] == state:
            gaps[-1][1] += length
        else:
            gaps.append([sec, sec + length, state])

    def fmt(sec):
        return f"{sec // 3600:02d}:{sec // 60 % 60:02d}:{sec % 60:02d}"

    return dict(
        expected_seconds=sum(v[0] for v in slots.values()),
        observed_seconds=sum(v[0] for v in slots.values() if v[1]),
        effective_seconds=sum(v[0] for v in slots.values() if v[2]),
        evaluated_seconds=sum(v[0] for v in slots.values() if v[3]),
        missing=[[fmt(a), fmt(b), state] for a, b, state in gaps],
        reason_counts=dict(reasons),
        funnel=dict(funnel),
        distinct={k: len(v) for k, v in symbols.items()},
    )
