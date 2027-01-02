"""Local minute bar & quote snapshot archive with strict OHLC validation & revision tracking (Section 5).

Strictly distinguishes true minute OHLC bars ('minute_ohlc') from polled quote snapshots
('quote_snapshot'), never fabricates missing O/H/L as complete, allows verified complete bars
to safely revise prior incomplete bars with revision notes, and computes per-(code, date) completeness.
"""

import datetime as dt
from math import isfinite
from statistics import fmean

from . import db, ledger
from .market_data import BJ_TZ, parse_quote_timestamp_bj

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
    """CREATE TABLE IF NOT EXISTS minute_monitor_windows (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        started_hhmm TEXT NOT NULL,
        expected_end_hhmm TEXT NOT NULL DEFAULT '15:00',
        status TEXT NOT NULL DEFAULT 'active',
        note TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (code, trade_date)
    )""",
)


def _ensure_columns(conn):
    additions = {
        "revised": "INTEGER NOT NULL DEFAULT 0",
        "revision_note": "TEXT NOT NULL DEFAULT ''",
        "volume_unit": "TEXT",
        "amount_unit": "TEXT",
    }
    cols = {r[1] for r in conn.execute("PRAGMA table_info(minute_bars)")}
    if additions.keys() <= cols:
        return
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(minute_bars)")}
    for name in additions.keys() - cols:
        conn.execute(f"ALTER TABLE minute_bars ADD COLUMN {name} {additions[name]}")


_MA_SCHEMA_READY: set[tuple] = set()


def ensure_schema(conn=None):
    if conn is not None:
        for sql in _SCHEMA_SQL:
            conn.execute(sql)
        _ensure_columns(conn)
        return
    key = db.schema_cache_key()
    if key[2] and key in _MA_SCHEMA_READY:
        return
    with db.get_conn() as c:
        for sql in _SCHEMA_SQL:
            c.execute(sql)
        _ensure_columns(c)
    key_after = db.schema_cache_key()
    if key_after[2]:
        _MA_SCHEMA_READY.add(key_after)


def _is_valid_trading_minute(hhmm: str) -> bool:
    if len(hhmm) != 5 or hhmm[2] != ":" or not (hhmm[:2] + hhmm[3:]).isdigit():
        return False
    try:
        h, m = int(hhmm[:2]), int(hhmm[3:5])
    except ValueError:
        return False
    if m > 59:
        return False
    mins = h * 60 + m
    return (9 * 60 + 30 <= mins <= 11 * 60 + 30) or (13 * 60 <= mins <= 15 * 60)


def _valid_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(float(x)) and float(x) > 0


def _opt_nonneg_num(x) -> float | None:
    """Distinguish missing/unknown (None) from genuine zero (0.0)."""
    if x is None or x == "" or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not isfinite(v) or v < 0.0:
        return None
    return v


def derive_amount_from_cumulative(rows: list[dict], trade_date: str) -> list[dict]:
    """Derive per-minute amount from verified monotonic cumulative amounts (never fabricates on date/time mismatch)."""
    out: list[dict] = []
    prev_cum: float | None = None
    prev_t = ""
    prev_source = None
    for r in rows or []:
        item = dict(r)
        r_date = str(item.get("date") or item.get("trade_date") or trade_date)[:10]
        mt = str(item.get("time") or item.get("minute_time") or "")[:5]
        cum = _opt_nonneg_num(item.get("cum_amount"))
        if item.get("amount") is None and cum is not None:
            if r_date == trade_date and _is_valid_trading_minute(mt) and (not prev_t or mt > prev_t):
                if prev_cum is None:
                    if mt in ("09:30", "09:31"):
                        item["amount"] = round(cum, 2)
                elif (cum >= prev_cum and prev_source == item.get("source")
                      and mt in _TRADING_MINUTES_240 and prev_t in _TRADING_MINUTES_240
                      and _TRADING_MINUTES_240.index(mt) - _TRADING_MINUTES_240.index(prev_t) == 1
                      and not (prev_t == "11:30" and mt == "13:01")):
                    item["amount"] = round(cum - prev_cum, 2)
                prev_cum = cum
                prev_t = mt
            else:
                prev_cum = None
                prev_t = ""
        elif cum is not None and r_date == trade_date and _is_valid_trading_minute(mt):
            prev_cum = cum
            prev_t = mt
        prev_source = item.get("source")
        out.append(item)
    return out


def record_monitor_window(
    code: str,
    trade_date: str,
    started_hhmm: str,
    *,
    expected_end_hhmm: str = "15:00",
    status: str = "active",
    note: str = "",
) -> dict:
    """Persist per-(code, trade_date) monitoring start/end window & exception status (keeps earliest start)."""
    code = db.valid_code(code)
    st_hhmm = str(started_hhmm or "09:31")[:5]
    end_hhmm = str(expected_end_hhmm or "15:00")[:5]
    with db.get_conn() as c:
        ensure_schema(c)
        prev = c.execute(
            "SELECT started_hhmm, expected_end_hhmm, status, note FROM minute_monitor_windows WHERE code=? AND trade_date=?",
            (code, trade_date),
        ).fetchone()
        if prev:
            kept_start = min(str(prev[0]), st_hhmm) if _is_valid_trading_minute(str(prev[0])) else st_hhmm
            c.execute(
                """UPDATE minute_monitor_windows
                   SET started_hhmm=?, expected_end_hhmm=?, status=?, note=?, updated_at=CURRENT_TIMESTAMP
                   WHERE code=? AND trade_date=?""",
                (kept_start, end_hhmm, status, note, code, trade_date),
            )
            st_hhmm = kept_start
        else:
            c.execute(
                """INSERT INTO minute_monitor_windows (code, trade_date, started_hhmm, expected_end_hhmm, status, note)
                   VALUES (?,?,?,?,?,?)""",
                (code, trade_date, st_hhmm, end_hhmm, status, note),
            )
    return {
        "code": code,
        "trade_date": trade_date,
        "started_hhmm": st_hhmm,
        "expected_end_hhmm": end_hhmm,
        "status": status,
        "note": note,
    }


def get_monitor_window(code: str, trade_date: str) -> dict | None:
    code = db.valid_code(code)
    with db.get_conn() as c:
        ensure_schema(c)
        row = c.execute(
            "SELECT started_hhmm, expected_end_hhmm, status, note FROM minute_monitor_windows WHERE code=? AND trade_date=?",
            (code, trade_date),
        ).fetchone()
    if not row:
        return None
    return {
        "started_hhmm": str(row[0]),
        "expected_end_hhmm": str(row[1]),
        "status": str(row[2]),
        "note": str(row[3] or ""),
    }


def archive_bars(
    code: str,
    trade_date: str,
    rows: list[dict],
    *,
    source: str = "tencent_m1",
    bar_kind: str = "minute_ohlc",
    as_of: dt.datetime | None = None,
) -> dict:
    """Persist real minute bars or quote snapshots with OHLC & trading-time validation.

    - For 'minute_ohlc': missing O/H/L is NEVER filled with close and marked complete=1;
      invalid OHLC (high < low or high < max(open, close)) is rejected.
    - Missing amount/volume is stored as NULL (never coerced to 0.0); true 0.0 stays 0.0.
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

    norm_rows = derive_amount_from_cumulative(rows, trade_date)
    db.yield_if_patrol_active(max_wait=0.05)
    with db.get_conn() as c:
        ensure_schema(c)
        for r in norm_rows:
            mt = str(r.get("time") or r.get("minute_time") or "")[:5]
            stamp = r.get("source_time") or r.get("ts")
            source_dt = parse_quote_timestamp_bj(str(stamp)) if stamp and len(str(stamp)) >= 12 else None
            if (not _is_valid_trading_minute(mt)
                or any(r.get(key) not in (None, "", trade_date) for key in ("date", "trade_date"))
                or (source_dt is not None and source_dt.date().isoformat() != trade_date)
                or (as_of is not None and f"{trade_date} {mt}:00" > as_of.astimezone(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"))
                or r.get("is_demo") or r.get("suspended")):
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

            vol_v = _opt_nonneg_num(r.get("volume"))
            amt_v = _opt_nonneg_num(r.get("amount"))
            volume_unit = r.get("volume_unit") or ("shares" if source == "tencent_m1" else None)
            amount_unit = r.get("amount_unit") or ("yuan" if source == "tencent_m1" and amt_v is not None else None)
            if volume_unit not in {"shares", "lots", None} or amount_unit not in {"yuan", None}:
                rejected += 1
                continue

            existing = c.execute(
                "SELECT complete FROM minute_bars WHERE code=? AND trade_date=? AND minute_time=? AND bar_kind=?",
                (code, trade_date, mt, bar_kind),
            ).fetchone()
            if existing is None:
                c.execute(
                    """INSERT INTO minute_bars
                       (code, trade_date, minute_time, bar_kind, open, high, low, close, volume, amount,
                        source, source_time, complete, revised, revision_note, volume_unit, amount_unit)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,'',?,?)""",
                    (
                        code, trade_date, mt, bar_kind, o_v, h_v, l_v, cl_v,
                        vol_v, amt_v,
                        source, str(r.get("source_time") or r.get("time") or ""), complete_flag, volume_unit, amount_unit,
                    ),
                )
                inserted += 1
            elif existing[0] == 0 and complete_flag == 1 and bar_kind == "minute_ohlc":
                # Safely upgrade incomplete bar with verified complete OHLC & keep revision note
                c.execute(
                    """UPDATE minute_bars
                       SET open=?, high=?, low=?, close=?, volume=?, amount=?, source=?, source_time=?,
                           complete=1, revised=1, revision_note=?, volume_unit=?, amount_unit=?, saved_at=CURRENT_TIMESTAMP
                       WHERE code=? AND trade_date=? AND minute_time=? AND bar_kind=?""",
                    (
                        o_v, h_v, l_v, cl_v, vol_v, amt_v,
                        source, str(r.get("source_time") or r.get("time") or ""),
                        f"已用完整分钟K线({source})修订未完成记录", volume_unit, amount_unit,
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
            """SELECT minute_time, open, high, low, close, volume, amount, source, source_time, complete, revised, revision_note, volume_unit, amount_unit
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
            volume_unit=r[12] or ("shares" if r[7] == "tencent_m1" else None),
            amount_unit=r[13] or ("yuan" if r[7] == "tencent_m1" and r[6] is not None else None),
            trade_date=trade_date, bar_kind=bar_kind,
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


def aggregate_bars(
    code: str, trade_date: str, period_min: int, *, eligible_minutes: set[str] | None = None,
) -> list[dict]:
    """Strictly aggregate completed 1m OHLC bars into 1/3/5/15/30/60m bars (never interpolates missing minutes or amounts)."""
    if period_min not in (1, 3, 5, 15, 30, 60):
        raise ValueError("仅支持从真实 1 分钟聚合 1/3/5/15/30/60 分钟 K 线")
    bars_1m = {b["time"]: b for b in get_bars(code, trade_date, "minute_ohlc") if b["complete"] and (eligible_minutes is None or b["time"] in eligible_minutes)}
    if not bars_1m:
        return []
    if period_min == 1:
        return [
            {
                "time": t,
                "start_time": t,
                "end_time": t,
                "open": bars_1m[t]["open"],
                "high": bars_1m[t]["high"],
                "low": bars_1m[t]["low"],
                "close": bars_1m[t]["close"],
                "volume": bars_1m[t]["volume"],
                "amount": bars_1m[t]["amount"],
                "source": bars_1m[t]["source"],
                "volume_unit": bars_1m[t].get("volume_unit"),
                "amount_unit": bars_1m[t].get("amount_unit"),
                "volume_complete": bars_1m[t]["volume"] is not None,
                "amount_complete": bars_1m[t]["amount"] is not None,
                "bars_count": 1,
                "expected_bars": 1,
                "complete": True,
            }
            for t in _TRADING_MINUTES_240
            if t in bars_1m
        ]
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
            vols = [b["volume"] for b in present if b.get("volume") is not None]
            sources = {b["source"] for b in present}
            volume_units = {b.get("volume_unit") for b in present}
            amount_units = {b.get("amount_unit") for b in present}
            amt_complete = len(amts) == len(present) and len(amount_units) == 1
            vol_complete = len(vols) == len(present) and len(volume_units) == 1
            out.append(
                {
                    "time": win[-1],
                    "start_time": win[0],
                    "end_time": win[-1],
                    "open": present[0]["open"],
                    "high": max(b["high"] for b in present),
                    "low": min(b["low"] for b in present),
                    "close": present[-1]["close"],
                    "volume": sum(int(v) for v in vols) if vol_complete else None,
                    "amount": round(sum(float(a) for a in amts), 2) if amt_complete else None,
                    "volume_complete": vol_complete,
                    "source": next(iter(sources)) if len(sources) == 1 else "mixed",
                    "volume_unit": next(iter(volume_units)) if vol_complete else None,
                    "amount_unit": next(iter(amount_units)) if amt_complete else None,
                    "amount_complete": amt_complete,
                    "bars_count": len(present),
                    "expected_bars": len(win),
                    "complete": is_full,
                }
            )
    return out


def prioritize_minute_targets(
    holdings: list[str],
    stars: list[str],
    active_view: list[str],
    dynamic_cands: list[str],
    *,
    capacity: int = 25,
) -> dict:
    """Chapter 3.2: Priority queue for real 1m archiving under free-source capacity limits.
    Returns active targets + explicitly queued/overflow codes with reason (never silently pretends all are live!).
    """
    cap = max(1, int(capacity))
    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tier, group in (
        ("holding", holdings or []),
        ("star", stars or []),
        ("viewing", active_view or []),
        ("dynamic", dynamic_cands or []),
    ):
        for raw in group:
            c = str(raw or "").strip().zfill(6)
            if len(c) == 6 and c.isdigit() and c not in seen:
                seen.add(c)
                ordered.append((c, tier))
    active = ordered[:cap]
    queued = ordered[cap:]
    return {
        "capacity": cap,
        "active_codes": [c for c, _ in active],
        "active_tiers": {c: t for c, t in active},
        "queued_codes": [c for c, _ in queued],
        "queued_count": len(queued),
        "capacity_limited": len(queued) > 0,
        "status_note": (
            f"已达免费分钟源容量上限({cap}只)，另有 {len(queued)} 只在排队降级等待（持仓/星标优先）"
            if queued
            else f"分钟采集容量充裕（{len(active)}/{cap} 只）"
        ),
    }


def day_completeness(
    code: str,
    trade_date: str,
    *,
    started_hhmm: str | None = None,
    expected_end_hhmm: str | None = None,
    now_bj=None,
    reason: str = "",
) -> dict:
    """Compute dual-metric completeness (full-day 240-bar vs real expected monitoring window).
    Never counts future minutes that haven't occurred yet as collection faults!
    """
    code = db.valid_code(code)
    win_meta = get_monitor_window(code, trade_date)
    st_hhmm = started_hhmm or (win_meta["started_hhmm"] if win_meta else "09:31")
    end_hhmm = expected_end_hhmm or (win_meta["expected_end_hhmm"] if win_meta else "15:00")
    mon_status = win_meta["status"] if win_meta else "active"
    mon_note = win_meta["note"] if win_meta else ""

    # Clamp effective end against current Beijing clock on the same trade_date (never count future bars!)
    effective_end = end_hhmm
    future_excluded = 0
    if now_bj is not None and str(now_bj.date()) == trade_date:
        import datetime as _dt
        eff_dt = now_bj - _dt.timedelta(seconds=3)
        cur_hhmm = eff_dt.strftime("%H:%M")
        if cur_hhmm < "09:31":
            effective_end = "00:00"
        elif "11:30" < cur_hhmm < "13:01":
            effective_end = min(end_hhmm, "11:30")
        else:
            effective_end = min(end_hhmm, cur_hhmm)
        future_excluded = sum(1 for t in _TRADING_MINUTES_240 if t > effective_end)

    bars = get_bars(code, trade_date, "minute_ohlc")
    complete_set = {b["time"] for b in bars if b["complete"]}
    complete_n = len(complete_set)
    regular_complete_n = len(complete_set.intersection(_TRADING_MINUTES_240))
    incomplete_n = len(bars) - complete_n
    missing_all = [t for t in _TRADING_MINUTES_240 if t not in complete_set]
    expected_win = (
        [t for t in _TRADING_MINUTES_240 if st_hhmm <= t <= effective_end]
        if effective_end >= st_hhmm
        else []
    )
    exp_complete = sum(1 for t in expected_win if t in complete_set)
    missing_win = [t for t in expected_win if t not in complete_set]
    exp_pct = round(100.0 * exp_complete / len(expected_win), 1) if expected_win else None

    if reason:
        eff_reason = reason
    elif mon_status == "suspended":
        eff_reason = mon_note or "标的停牌，当日无连续分钟成交"
    elif not expected_win:
        eff_reason = "尚未进入应采集时段（未发生分钟不计入缺失）"
    elif missing_win:
        eff_reason = mon_note or "应采集时段内存在缺失（可能临时加入、断线或数据源限流）"
    elif missing_all and future_excluded > 0:
        eff_reason = "盘中采集正常（未发生未来分钟已自动排除）"
    elif missing_all:
        eff_reason = mon_note or f"从 {st_hhmm} 起加入监控，此前时段非采集故障"
    else:
        eff_reason = ""

    return {
        "code": code,
        "trade_date": trade_date,
        "monitor_status": mon_status,
        "started_hhmm": st_hhmm,
        "effective_end_hhmm": effective_end,
        "future_bars_excluded": future_excluded,
        "complete_bars": complete_n,
        "incomplete_bars": incomplete_n,
        "regular_complete_bars": regular_complete_n,
        "extra_complete_bars": complete_n - regular_complete_n,
        "missing_bars": 240 - regular_complete_n,
        "completeness_pct": round(100.0 * regular_complete_n / 240.0, 1),
        "full_day_completeness_pct": round(100.0 * regular_complete_n / 240.0, 1),
        "expected_window": f"{st_hhmm}~{effective_end}" if expected_win else "尚未开始",
        "expected_bars": len(expected_win),
        "expected_complete_bars": exp_complete,
        "expected_window_completeness_pct": exp_pct,
        "missing_intervals": _compress_intervals(missing_win)[:12],
        "missing_all_intervals": _compress_intervals(missing_all)[:12],
        "missing_reason": eff_reason,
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
