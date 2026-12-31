"""Persistent, append-only daily research archive and bounded Tencent intake."""

import argparse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import duckdb

SOURCE = "tencent_fqkline_unadjusted"
ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
INDEX_CALENDAR = "sh000001"
DAILY_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_bars (
    symbol VARCHAR, trade_date DATE, open DOUBLE NOT NULL, high DOUBLE NOT NULL,
    low DOUBLE NOT NULL, close DOUBLE NOT NULL, volume_lots DOUBLE NOT NULL,
    source VARCHAR NOT NULL, response_sha256 VARCHAR NOT NULL,
    PRIMARY KEY (symbol, trade_date),
    CHECK (low > 0 AND low <= open AND low <= close AND high >= open AND high >= close AND volume_lots >= 0)
)
"""
CHUNK_SCHEMA = """
CREATE TABLE IF NOT EXISTS intake_log (
    symbol VARCHAR, start_date DATE, end_date DATE, fetched_at TIMESTAMPTZ,
    state VARCHAR NOT NULL, rows_seen INTEGER NOT NULL, response_sha256 VARCHAR,
    details VARCHAR NOT NULL,
    PRIMARY KEY (symbol, start_date, end_date, fetched_at)
)
"""


class SourceError(RuntimeError):
    """Provider result could not be accepted."""


def parse_day_response(raw, symbol, start, end, *, limit=600):
    obj = json.loads(raw)
    if obj.get("code") != 0:
        raise SourceError("provider reported unsuccessful response")
    node = (obj.get("data") or {}).get(symbol) or {}
    rows = node.get("day")
    if not isinstance(rows, list) or not rows:
        raise SourceError("no unadjusted daily records")
    if limit is not None and len(rows) >= limit:
        raise SourceError("response reached the page cap")
    result = []
    observed = set()
    for item in rows:
        if not isinstance(item, list) or len(item) < 6:
            raise SourceError("unexpected daily candle layout")
        day = date.fromisoformat(item[0])
        if not start <= day <= end or day in observed:
            raise SourceError("out-of-window or duplicate date")
        opening, close, high, low, volume = (Decimal(str(v)) for v in item[1:6])
        if not all(v.is_finite() for v in (opening, close, high, low, volume)):
            raise SourceError("non-finite candle value")
        if not (
            0 < low <= min(opening, close) <= max(opening, close) <= high
            and volume >= 0
        ):
            raise SourceError("invalid daily candle")
        result.append(
            (
                symbol,
                day,
                float(opening),
                float(high),
                float(low),
                float(close),
                float(volume),
            )
        )
        observed.add(day)
    return sorted(result, key=lambda row: row[1])


def windows(start, end):
    """Use at most one calendar year per request, below the 600-row cap."""
    while start <= end:
        stop = min(end, date(start.year, 12, 31))
        yield start, stop
        start = stop + timedelta(days=1)


def cohort(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    symbols = list(
        dict.fromkeys(
            [*data["indices"], *data["primary_codes"], *data["diagnostic_codes"]]
        )
    )
    if (
        INDEX_CALENDAR not in data["indices"]
        or not data["primary_codes"]
        or any(not re.fullmatch(r"(sh|sz)[0-9]{6}", s) for s in symbols)
        or set(data["primary_codes"]) & set(data["diagnostic_codes"])
        or set(data["indices"])
        & (set(data["primary_codes"]) | set(data["diagnostic_codes"]))
    ):
        raise ValueError("invalid predefined cohort")
    return data, symbols


def read_remote(symbol, start, end):
    query = urlencode({"param": f"{symbol},day,{start},{end},600,"})
    request = Request(
        f"{ENDPOINT}?{query}", headers={"User-Agent": "AStockWorkbench-Research/1.10"}
    )
    with urlopen(request, timeout=9) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise SourceError("daily response exceeds size limit")
    return raw


def run(
    database,
    manifest,
    *,
    max_requests,
    minimum_delay,
    pause_file,
    remote=read_remote,
    parser=parse_day_response,
    source=SOURCE,
    single_window=False,
):
    spec, symbols = cohort(manifest)
    if max_requests < 1 or minimum_delay < 0.25:
        raise ValueError("request budget and minimum pacing are required")
    start = date.fromisoformat(spec["warmup_start"])
    end = date.fromisoformat(spec["end"])
    budget = max_requests
    accepted = failed = 0
    run_started = datetime.now(timezone.utc)
    periods = [(start, end)] if single_window else windows(start, end)
    Path(database).parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(database)) as conn:
        conn.execute(DAILY_SCHEMA)
        conn.execute(CHUNK_SCHEMA)
        # One writer. A completed chunk and its receipt commit in the same transaction.
        recorded_sources = conn.execute(
            "SELECT DISTINCT source FROM daily_bars"
        ).fetchall()
        if recorded_sources and recorded_sources != [(source,)]:
            raise ValueError(
                "choose a separate research directory for this data source"
            )
        consecutive_transport_errors = 0
        for first, last in periods:
            for symbol in symbols:
                if budget <= 0 or Path(pause_file).exists():
                    return dict(
                        accepted=accepted, failed=failed, stopped="paused_or_budget"
                    )
                receipt = conn.execute(
                    """SELECT 1 FROM intake_log
                       WHERE symbol=? AND start_date=? AND end_date=? AND state='accepted'""",
                    (symbol, first, last),
                ).fetchone()
                if receipt:
                    continue
                budget -= 1
                stamp = datetime.now(timezone.utc)
                digest = None
                retry_after = None
                try:
                    raw = remote(symbol, first, last)
                    digest = hashlib.sha256(raw).hexdigest()
                    rows = parser(raw, symbol, first, last)
                except HTTPError as exc:
                    rows = []
                    state = "http_error"
                    detail = str(exc.code)
                    if exc.code in (403, 429):
                        retry_after = exc.headers.get("Retry-After")
                except (
                    URLError,
                    TimeoutError,
                    OSError,
                    ValueError,
                    ArithmeticError,
                    SourceError,
                    TypeError,
                ) as exc:
                    rows = []
                    state, detail = "rejected", type(exc).__name__
                else:
                    state, detail = "accepted", ""
                conn.execute("BEGIN")
                try:
                    if state == "accepted":
                        old = conn.execute(
                            """SELECT symbol,trade_date,open,high,low,close,volume_lots
                               FROM daily_bars WHERE symbol=? AND trade_date BETWEEN ? AND ?""",
                            (symbol, first, last),
                        ).fetchall()
                        known = {row[1]: row for row in rows}
                        if any(known.get(row[1]) != row for row in old):
                            state, detail = (
                                "conflict",
                                "source differs from frozen history",
                            )
                        else:
                            conn.execute(
                                """INSERT INTO daily_bars
                                   SELECT unnest(?::VARCHAR[]), unnest(?::DATE[]),
                                          unnest(?::DOUBLE[]), unnest(?::DOUBLE[]),
                                          unnest(?::DOUBLE[]), unnest(?::DOUBLE[]),
                                          unnest(?::DOUBLE[]), ?, ?
                                   ON CONFLICT DO NOTHING""",
                                [
                                    *(list(column) for column in zip(*rows)),
                                    source,
                                    digest,
                                ],
                            )
                    conn.execute(
                        "INSERT INTO intake_log VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (symbol, first, last, stamp, state, len(rows), digest, detail),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                accepted += state == "accepted"
                failed += state != "accepted"
                if (accepted + failed) % 25 == 0:
                    print(
                        json.dumps(
                            {
                                "completed_attempts": accepted + failed,
                                "accepted": accepted,
                                "failed": failed,
                            }
                        ),
                        flush=True,
                    )
                if state == "http_error" and detail in ("403", "429"):
                    return dict(
                        accepted=accepted,
                        failed=failed,
                        stopped=f"http_{detail}",
                        retry_after=retry_after,
                    )
                is_transport_error = state == "http_error" or detail in {
                    "URLError",
                    "TimeoutError",
                    "OSError",
                }
                consecutive_transport_errors = (
                    consecutive_transport_errors + 1 if is_transport_error else 0
                )
                if consecutive_transport_errors >= 8:
                    return dict(
                        accepted=accepted,
                        failed=failed,
                        stopped="consecutive_transport_errors",
                    )
                time.sleep(minimum_delay)
        conn.execute("CHECKPOINT")
    return dict(
        accepted=accepted,
        failed=failed,
        stopped="complete",
        started_at=run_started.isoformat(),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir", type=Path, required=True, help="User-selected research directory"
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--max-requests", type=int, default=45)
    parser.add_argument("--delay", type=float, default=0.4)
    args = parser.parse_args()
    print(
        json.dumps(
            run(
                args.data_dir / "history.duckdb",
                args.manifest,
                max_requests=args.max_requests,
                minimum_delay=args.delay,
                pause_file=args.data_dir / "PAUSE",
            )
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
