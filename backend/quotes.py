"""Bounded L1 publication. Never block a patrol on a chart request."""

from collections import OrderedDict
import threading, time
from . import market_data as md

_lock = threading.Lock()
_books = OrderedDict()
_quotes = OrderedDict()
_pending = {}


def publish(rows):
    now = time.monotonic()
    stamp = md.now_beijing().isoformat(timespec="milliseconds")
    with _lock:
        for c, q in rows.items():
            ts = md.parse_quote_timestamp_bj(q.get("time"))
            if (
                not ts
                or not q.get("is_live")
                or q.get("is_demo")
                or q.get("code") != c
                or not q.get("price")
            ):
                continue
            if c in _quotes and _quotes[c][1] >= ts:
                continue
            _quotes[c] = (now, ts, dict(q, received_at=stamp))
            _quotes.move_to_end(c)
        while len(_quotes) > 4096:
            _quotes.popitem(last=False)


def recent(codes, age=6):
    with _lock:
        return {
            c: dict(_quotes[c][2])
            for c in codes
            if c in _quotes and time.monotonic() - _quotes[c][0] <= age
        }


def book(code):
    with _lock:
        if code in _books and time.monotonic() - _books[code][0] < 6:
            return _books[code][1]
        other = _pending.get(code)
        if not other:
            if len(_pending) >= 12:
                raise ValueError("盘口任务繁忙")
            _pending[code] = threading.Event()
    if other:
        other.wait(7)
        with _lock:
            if code in _books:
                return _books[code][1]
        raise ValueError("盘口暂不可用")
    try:
        data = md.fetch_orderbook_and_ticks(code)
        if data.get("is_live"):
            q = data["quote"]
            publish({code: dict(q, is_live=True, time=q["date"] + " " + q["time"])})
        with _lock:
            _books[code] = (time.monotonic(), data)
            _books.move_to_end(code)
            if len(_books) > 128:
                _books.popitem(last=False)
        return data
    finally:
        with _lock:
            _pending.pop(code).set()
