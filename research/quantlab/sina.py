"""Alternate daily source. Archive separately to avoid silently mixing price series."""

import argparse
from datetime import date
import json
from pathlib import Path
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .archive import SourceError, parse_day_response, run

SOURCE = "sina_daily_raw"
ENDPOINT = "https://quotes.sina.cn/cn/api/jsonp_v2.php"
MAX_BYTES = 2_000_000


def fetch(symbol, first, last):
    query = urlencode({"symbol": symbol, "scale": 240, "ma": "no", "datalen": 1970})
    prefix = f"{ENDPOINT}/var%20KLC_KL_{symbol}=/CN_MarketDataService.getKLineData"
    request = Request(
        f"{prefix}?{query}", headers={"User-Agent": "AStockWorkbench-Research/1.10"}
    )
    with urlopen(request, timeout=9) as response:
        payload = response.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise SourceError("daily response exceeds size limit")
    return payload


def parse(payload, symbol, first, last):
    pattern = rf"\s*var\s+KLC_KL_{symbol}\s*=\s*\((.*)\)\s*;?\s*"
    text = payload.decode("utf-8")
    # Provider prepends a script guard in a comment. Nothing is evaluated.
    text = re.sub(r"^/\*[^\n]*?\*/\s*", "", text, count=1)
    match = re.fullmatch(pattern, text, flags=re.DOTALL)
    if match is None:
        raise SourceError("unexpected daily response wrapper")
    data = json.loads(match[1])
    if not isinstance(data, list):
        raise SourceError("missing daily history")
    rows = []
    for item in data:
        if not isinstance(item, dict):
            raise SourceError("unexpected daily candle layout")
        day = date.fromisoformat(item.get("day", ""))
        if first <= day <= last:
            # Convert provider shares to the archive unit, 100 shares per lot.
            rows.append(
                [item.get(k) for k in ("day", "open", "close", "high", "low")]
                + [str(float(item.get("volume", "nan")) / 100)]
            )
    envelope = json.dumps({"code": 0, "data": {symbol: {"day": rows}}})
    return parse_day_response(envelope, symbol, first, last, limit=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--max-requests", type=int, default=25)
    parser.add_argument("--delay", type=float, default=0.6)
    args = parser.parse_args()
    print(
        json.dumps(
            run(
                args.data_dir / "history.duckdb",
                args.manifest,
                max_requests=args.max_requests,
                minimum_delay=args.delay,
                pause_file=args.data_dir / "PAUSE",
                remote=fetch,
                parser=parse,
                source=SOURCE,
                single_window=True,
            )
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
