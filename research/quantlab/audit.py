"""Read-only coverage and optional cross-provider OHLC comparison."""

import argparse
import json
from pathlib import Path

import duckdb


def inspect(database, comparison=None):
    with duckdb.connect(str(database), read_only=True) as conn:
        counts = conn.execute(
            """SELECT year(trade_date) AS year, source, count(*), count(DISTINCT symbol)
               FROM daily_bars GROUP BY ALL ORDER BY 1, 2"""
        ).fetchall()
        attempts = conn.execute(
            "SELECT state,details,count(*) FROM intake_log GROUP BY ALL ORDER BY 1,2"
        ).fetchall()
        result = {
            "yearly": [
                dict(year=y, source=s, bars=n, symbols=k) for y, s, n, k in counts
            ],
            "requests": [dict(state=s, detail=d, count=n) for s, d, n in attempts],
        }
        if comparison:
            filename = str(comparison.resolve(strict=True)).replace("'", "''")
            conn.execute(f"ATTACH '{filename}' AS comparison (READ_ONLY)")
            overlap, matches, volume_matches, examples = conn.execute(
                """WITH differences AS (
                       SELECT a.symbol, a.trade_date,
                           greatest(abs(a.open-b.open),abs(a.high-b.high),
                                    abs(a.low-b.low),abs(a.close-b.close)) AS diff,
                           abs(a.volume_lots-b.volume_lots) AS volume_diff
                       FROM daily_bars a JOIN comparison.daily_bars b USING(symbol,trade_date)
                       WHERE a.trade_date < DATE '2025-07-01'
                   )
                   SELECT count(*), count(*) FILTER (WHERE diff <= .005001),
                       count(*) FILTER (WHERE volume_diff <= .05),
                       count(DISTINCT symbol) FROM differences"""
            ).fetchone()
            result["pre_holdout_cross_source"] = dict(
                overlapping_bars=overlap,
                symbols=examples,
                ohlc_within_half_cent=matches,
                volume_within_five_hundredths_of_a_lot=volume_matches,
            )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument(
        "--comparison", type=Path, help="Optional separate archive file"
    )
    args = parser.parse_args()
    print(
        json.dumps(inspect(args.data_dir / "history.duckdb", args.comparison), indent=2)
    )


if __name__ == "__main__":
    main()
