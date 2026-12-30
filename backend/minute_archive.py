"""Local minute bar & quote snapshot archive (Chapter 21).

Strictly distinguishes true minute OHLC bars ('minute_ohlc') from polled quote snapshots
('quote_snapshot'), prevents duplicate writes via primary key, and tracks daily completeness.
"""

from . import db

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS minute_bars (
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
    saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (code, trade_date, minute_time, bar_kind)
)
"""

_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_minute_bars_date_code ON minute_bars(trade_date, code)"


def ensure_schema(conn=None):
    if conn is not None:
        conn.execute(_SCHEMA_SQL)
        conn.execute(_INDEX_SQL)
        return
    with db.get_conn() as c:
        c.execute(_SCHEMA_SQL)
        c.execute(_INDEX_SQL)


def archive_bars(
    code: str,
    trade_date: str,
    rows: list[dict],
    *,
    source: str = "tencent_m1",
    bar_kind: str = "minute_ohlc",
) -> dict:
    """Persist real minute bars or quote snapshots idempotently (no duplicate writes)."""
    if bar_kind not in ("minute_ohlc", "quote_snapshot"):
        raise ValueError("bar_kind 必须为 minute_ohlc 或 quote_snapshot")
    code = db.valid_code(code)
    inserted = 0
    if not rows:
        return {"code": code, "trade_date": trade_date, "inserted": 0, "bar_kind": bar_kind}
    with db.get_conn() as c:
        ensure_schema(c)
        for r in rows:
            mt = str(r.get("time") or r.get("minute_time") or "")[:5]
            if len(mt) != 5 or ":" not in mt:
                continue
            o = r.get("open", r.get("price"))
            h = r.get("high", r.get("price"))
            l = r.get("low", r.get("price"))
            cl = r.get("close", r.get("price"))
            if cl is None:
                continue
            cur = c.execute(
                """INSERT OR IGNORE INTO minute_bars
                   (code, trade_date, minute_time, bar_kind, open, high, low, close, volume, amount, source, source_time, complete)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    code,
                    trade_date,
                    mt,
                    bar_kind,
                    float(o) if o is not None else float(cl),
                    float(h) if h is not None else float(cl),
                    float(l) if l is not None else float(cl),
                    float(cl),
                    float(r.get("volume") or 0.0),
                    float(r.get("amount") or 0.0),
                    source,
                    str(r.get("source_time") or r.get("time") or ""),
                    1 if r.get("complete", True) else 0,
                ),
            )
            inserted += int(cur.rowcount or 0)
    return {"code": code, "trade_date": trade_date, "inserted": inserted, "bar_kind": bar_kind}


def get_bars(code: str, trade_date: str, bar_kind: str = "minute_ohlc") -> list[dict]:
    code = db.valid_code(code)
    with db.get_conn() as c:
        ensure_schema(c)
        rows = c.execute(
            """SELECT minute_time, open, high, low, close, volume, amount, source, source_time, complete
               FROM minute_bars
               WHERE code=? AND trade_date=? AND bar_kind=?
               ORDER BY minute_time ASC""",
            (code, trade_date, bar_kind),
        ).fetchall()
    return [
        dict(
            time=r[0],
            open=r[1],
            high=r[2],
            low=r[3],
            close=r[4],
            volume=r[5],
            amount=r[6],
            source=r[7],
            source_time=r[8],
            complete=bool(r[9]),
        )
        for r in rows
    ]


def archive_stats() -> dict:
    """Summarize stored local minute archive coverage (days, symbols, total bars)."""
    try:
        with db.get_conn() as c:
            ensure_schema(c)
            row = c.execute(
                """SELECT COUNT(*), COUNT(DISTINCT trade_date), COUNT(DISTINCT code),
                          MIN(trade_date), MAX(trade_date)
                   FROM minute_bars WHERE bar_kind='minute_ohlc'"""
            ).fetchone()
            snap_cnt = c.execute(
                "SELECT COUNT(*) FROM minute_bars WHERE bar_kind='quote_snapshot'"
            ).fetchone()[0]
        return {
            "minute_bars": int(row[0] or 0),
            "trading_days": int(row[1] or 0),
            "symbols": int(row[2] or 0),
            "first_date": row[3],
            "last_date": row[4],
            "quote_snapshots": int(snap_cnt or 0),
            "ready_for_minute_knn": int(row[1] or 0) >= 30,
        }
    except Exception:
        return {
            "minute_bars": 0,
            "trading_days": 0,
            "symbols": 0,
            "first_date": None,
            "last_date": None,
            "quote_snapshots": 0,
            "ready_for_minute_knn": False,
        }
