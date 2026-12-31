"""Local minute bar & quote snapshot archive with strict OHLC validation & revision tracking (Section 5).

Strictly distinguishes true minute OHLC bars ('minute_ohlc') from polled quote snapshots
('quote_snapshot'), never fabricates missing O/H/L as complete, allows verified complete bars
to safely revise prior incomplete bars with revision notes, and computes per-(code, date) completeness.
"""

from math import isfinite
from statistics import fmean

from . import db, ledger

_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS minute_bars (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        minute_time TEXT NOT NULL,
        bar_kind TEXT NOT NULL DEFAULT 'minute_ohlc',
        open REAL,
        high REAL,
        low REAL,
        close REAL,
        volume REAL,
        amount REAL,
        source TEXT NOT NULL DEFAULT '',
        source_time TEXT NOT NULL DEFAULT '',
        complete INTEGER NOT NULL DEFAULT 1,
        revised INTEGER NOT NULL DEFAULT 0,
        revision_note TEXT NOT NULL DEFAULT '',
        saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (code, trade_date, minute_time, bar_kind)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_minute_bars_date_code ON minute_bars(trade_date, code)",
)


def _ensure_columns(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(minute_bars)").fetchall()}
    if "revised" not in cols:
        conn.execute("ALTER TABLE minute_bars ADD COLUMN revised INTEGER NOT NULL DEFAULT 0")
    if "revision_note" not in cols:
        conn.execute("ALTER TABLE minute_bars ADD COLUMN revision_note TEXT NOT NULL DEFAULT ''")


def ensure_schema(conn=None):
    if conn is not None:
        for sql in _SCHEMA_SQL:
            conn.execute(sql)
        _ensure_columns(conn)
        return
    with db.get_conn() as c:
        for sql in _SCHEMA_SQL:
            c.execute(sql)
        _ensure_columns(c)


def _is_valid_trading_minute(hhmm: str) -> bool:
    if len(hhmm) != 5 or hhmm[2] != ":":
        return False
    try:
        h, m = int(hhmm[:2]), int(hhmm[3:5])
    except ValueError:
        return False
    mins = h * 60 + m
    return (9 * 60 + 30 <= mins <= 11 * 60 + 30) or (13 * 60 <= mins <= 15 * 60)


def _valid_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(float(x)) and float(x) > 0


def archive_bars(
    code: str,
    trade_date: str,
    rows: list[dict],
    *,
    source: str = "tencent_m1",
    bar_kind: str = "minute_ohlc",
) -> dict:
    """Persist real minute bars or quote snapshots with OHLC & trading-time validation.

    - For 'minute_ohlc': missing O/H/L is NEVER filled with close and marked complete=1;
      invalid OHLC (high < low or high < max(open, close)) is rejected.
    - A verified complete bar (complete=1) may safely revise a previously saved incomplete bar (complete=0).
    """
    if bar_kind not in ("minute_ohlc", "quote_snapshot"):
        raise ValueError("bar_kind 必须为 minute_ohlc 或 quote_snapshot")
    if not ledger.trading(trade_date):
        return {"code": code, "trade_date": trade_date, "inserted": 0, "revised": 0, "rejected": len(rows or []), "bar_kind": bar_kind}
    code = db.valid_code(code)
    inserted = revised = rejected = 0
    if not rows:
        return {"code": code, "trade_date": trade_date, "inserted": 0, "revised": 0, "rejected": 0, "bar_kind": bar_kind}

    with db.get_conn() as c:
        ensure_schema(c)
        for r in rows:
            mt = str(r.get("time") or r.get("minute_time") or "")[:5]
            if not _is_valid_trading_minute(mt):
                rejected += 1
                continue
            if bar_kind == "minute_ohlc":
                o, h, l, cl = r.get("open"), r.get("high"), r.get("low"), r.get("close")
                has_full_ohlc = all(_valid_num(x) for x in (o, h, l, cl))
                if not has_full_ohlc:
                    # Never fabricate missing O/H/L as complete!
                    if _valid_num(cl):
                        complete_flag = 0
                        o_v = float(o) if _valid_num(o) else None
                        h_v = float(h) if _valid_num(h) else None
                        l_v = float(l) if _valid_num(l) else None
                        cl_v = float(cl)
                    else:
                        rejected += 1
                        continue
                else:
                    o_v, h_v, l_v, cl_v = float(o), float(h), float(l), float(cl)
                    if h_v < max(o_v, cl_v) or l_v > min(o_v, cl_v) or h_v < l_v:
                        rejected += 1
                        continue
                    complete_flag = 1 if r.get("complete", True) else 0
            else:
                px = r.get("price", r.get("close"))
                if not _valid_num(px):
                    rejected += 1
                    continue
                o_v = h_v = l_v = cl_v = float(px)
                complete_flag = 0

            existing = c.execute(
                "SELECT complete FROM minute_bars WHERE code=? AND trade_date=? AND minute_time=? AND bar_kind=?",
                (code, trade_date, mt, bar_kind),
            ).fetchone()
            if existing is None:
                c.execute(
                    """INSERT INTO minute_bars
                       (code, trade_date, minute_time, bar_kind, open, high, low, close, volume, amount,
                        source, source_time, complete, revised, revision_note)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,'')""",
                    (
                        code, trade_date, mt, bar_kind, o_v, h_v, l_v, cl_v,
                        float(r.get("volume") or 0.0), float(r.get("amount") or 0.0),
                        source, str(r.get("source_time") or r.get("time") or ""), complete_flag,
                    ),
                )
                inserted += 1
            elif existing[0] == 0 and complete_flag == 1 and bar_kind == "minute_ohlc":
                # Safely upgrade incomplete bar with verified complete OHLC & keep revision note
                c.execute(
                    """UPDATE minute_bars
                       SET open=?, high=?, low=?, close=?, volume=?, amount=?, source=?, source_time=?,
                           complete=1, revised=1, revision_note=?, saved_at=CURRENT_TIMESTAMP
                       WHERE code=? AND trade_date=? AND minute_time=? AND bar_kind=?""",
                    (
                        o_v, h_v, l_v, cl_v, float(r.get("volume") or 0.0), float(r.get("amount") or 0.0),
                        source, str(r.get("source_time") or r.get("time") or ""),
                        f"已用完整分钟K线({source})修订未完成记录",
                        code, trade_date, mt, bar_kind,
                    ),
                )
                revised += 1
    return {
        "code": code,
        "trade_date": trade_date,
        "inserted": inserted,
        "revised": revised,
        "rejected": rejected,
        "bar_kind": bar_kind,
    }


def get_bars(code: str, trade_date: str, bar_kind: str = "minute_ohlc") -> list[dict]:
    code = db.valid_code(code)
    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT minute_time, open, high, low, close, volume, amount, source, source_time, complete, revised, revision_note
               FROM minute_bars
               WHERE code=? AND trade_date=? AND bar_kind=?
               ORDER BY minute_time ASC""",
            (code, trade_date, bar_kind),
        ).fetchall()
    return [
        dict(
            time=r[0], open=r[1], high=r[2], low=r[3], close=r[4],
            volume=r[5], amount=r[6], source=r[7], source_time=r[8],
            complete=bool(r[9]), revised=bool(r[10]), revision_note=r[11],
        )
        for r in rows
    ]


def _all_trading_minutes() -> list[str]:
    out: list[str] = []
    for h in range(9, 12):
        for m in range(60):
            t = h * 60 + m
            if 9 * 60 + 31 <= t <= 11 * 60 + 30:
                out.append(f"{h:02d}:{m:02d}")
    for h in range(13, 16):
        for m in range(60):
            t = h * 60 + m
            if 13 * 60 + 1 <= t <= 15 * 60:
                out.append(f"{h:02d}:{m:02d}")
    return out


_TRADING_MINUTES_240 = _all_trading_minutes()


def _compress_intervals(times: list[str]) -> list[str]:
    if not times:
        return []
    idx_map = {t: i for i, t in enumerate(_TRADING_MINUTES_240)}
    ordered = sorted([t for t in times if t in idx_map], key=lambda t: idx_map[t])
    if not ordered:
        return []
    ranges: list[str] = []
    start = prev = ordered[0]
    for cur in ordered[1:]:
        if idx_map[cur] == idx_map[prev] + 1:
            prev = cur
        else:
            ranges.append(start if start == prev else f"{start}~{prev}")
            start = prev = cur
    ranges.append(start if start == prev else f"{start}~{prev}")
    return ranges


def aggregate_bars(code: str, trade_date: str, period_min: int) -> list[dict]:
    """Strictly aggregate completed 1m OHLC bars into 3/5/15/30m bars (never interpolates missing minutes)."""
    if period_min not in (3, 5, 15, 30):
        raise ValueError("仅支持从真实 1 分钟聚合 3/5/15/30 分钟 K 线")
    bars_1m = {b["time"]: b for b in get_bars(code, trade_date, "minute_ohlc") if b["complete"]}
    if not bars_1m:
        return []
    out: list[dict] = []
    # Morning session: 120 mins (09:31..11:30), Afternoon session: 120 mins (13:01..15:00)
    sessions = (_TRADING_MINUTES_240[:120], _TRADING_MINUTES_240[120:])
    for sess in sessions:
        for i in range(0, len(sess), period_min):
            win = sess[i : i + period_min]
            present = [bars_1m[t] for t in win if t in bars_1m]
            if not present:
                continue
            is_full = len(present) == len(win)
            amts = [b["amount"] for b in present if b.get("amount") is not None]
            out.append(
                {
                    "time": win[-1],
                    "start_time": win[0],
                    "end_time": win[-1],
                    "open": present[0]["open"],
                    "high": max(b["high"] for b in present),
                    "low": min(b["low"] for b in present),
                    "close": present[-1]["close"],
                    "volume": sum(int(b.get("volume") or 0) for b in present),
                    "amount": round(sum(float(a) for a in amts), 2) if len(amts) == len(present) else None,
                    "bars_count": len(present),
                    "expected_bars": len(win),
                    "complete": is_full,
                }
            )
    return out


def day_completeness(
    code: str,
    trade_date: str,
    *,
    started_hhmm: str = "09:31",
    expected_end_hhmm: str = "15:00",
    reason: str = "",
) -> dict:
    bars = get_bars(code, trade_date, "minute_ohlc")
    complete_set = {b["time"] for b in bars if b["complete"]}
    complete_n = len(complete_set)
    incomplete_n = len(bars) - complete_n
    missing_all = [t for t in _TRADING_MINUTES_240 if t not in complete_set]
    expected_win = [t for t in _TRADING_MINUTES_240 if started_hhmm <= t <= expected_end_hhmm]
    exp_complete = sum(1 for t in expected_win if t in complete_set)
    missing_win = [t for t in expected_win if t not in complete_set]
    return {
        "code": db.valid_code(code),
        "trade_date": trade_date,
        "complete_bars": complete_n,
        "incomplete_bars": incomplete_n,
        "missing_bars": max(0, 240 - complete_n),
        "completeness_pct": round(100.0 * min(240, complete_n) / 240.0, 1),
        "full_day_completeness_pct": round(100.0 * min(240, complete_n) / 240.0, 1),
        "expected_window": f"{started_hhmm}~{expected_end_hhmm}",
        "expected_bars": len(expected_win),
        "expected_complete_bars": exp_complete,
        "expected_window_completeness_pct": round(100.0 * exp_complete / max(1, len(expected_win)), 1),
        "missing_intervals": _compress_intervals(missing_win)[:12],
        "missing_all_intervals": _compress_intervals(missing_all)[:12],
        "missing_reason": reason or ("午间/盘中部分时段未采集或停牌" if missing_all else ""),
    }


def archive_stats() -> dict:
    """Summarize stored local minute archive coverage, completeness, and strict training readiness."""
    try:
        with db.get_conn() as c:
            ensure_schema(c)
            row = c.execute(
                """SELECT COUNT(*), COUNT(DISTINCT trade_date), COUNT(DISTINCT code),
                          MIN(trade_date), MAX(trade_date), MAX(saved_at),
                          SUM(CASE WHEN complete=1 THEN 1 ELSE 0 END),
                          SUM(CASE WHEN complete=0 THEN 1 ELSE 0 END)
                   FROM minute_bars WHERE bar_kind='minute_ohlc'"""
            ).fetchone()
            snap_cnt = c.execute(
                "SELECT COUNT(*) FROM minute_bars WHERE bar_kind='quote_snapshot'"
            ).fetchone()[0]
            pair_rows = c.execute(
                """SELECT code, trade_date, SUM(CASE WHEN complete=1 THEN 1 ELSE 0 END)
                   FROM minute_bars WHERE bar_kind='minute_ohlc'
                   GROUP BY code, trade_date"""
            ).fetchall()
        days = int(row[1] or 0)
        syms = int(row[2] or 0)
        avg_comp = round(fmean(min(100.0, 100.0 * int(r[2] or 0) / 240.0) for r in pair_rows), 1) if pair_rows else 0.0
        # Section 5: Do NOT mark ready just because 30 distinct dates exist — require >=90% completeness & >=5 symbols!
        ready = days >= 30 and syms >= 5 and avg_comp >= 90.0
        return {
            "minute_bars": int(row[0] or 0),
            "complete_bars": int(row[6] or 0),
            "incomplete_bars": int(row[7] or 0),
            "trading_days": days,
            "symbols": syms,
            "first_date": row[3],
            "last_date": row[4],
            "last_updated": row[5],
            "avg_completeness_pct": avg_comp,
            "quote_snapshots": int(snap_cnt or 0),
            "ready_for_minute_knn": ready,
            "readiness_note": (
                "已满足分钟路径研究入门门槛（≥30交易日且完整率≥90%）"
                if ready
                else f"暂未达分钟模型训练门槛（当前 {days}/30 交易日，{syms}/5 只股票，平均完整率 {avg_comp}%）"
            ),
        }
    except Exception:
        return {
            "minute_bars": 0, "complete_bars": 0, "incomplete_bars": 0,
            "trading_days": 0, "symbols": 0, "first_date": None, "last_date": None,
            "last_updated": None, "avg_completeness_pct": 0.0, "quote_snapshots": 0,
            "ready_for_minute_knn": False, "readiness_note": "分钟库尚未初始化",
        }
