"""Export partitioned daily Parquet to a new directory on the selected data disk."""

import argparse
from pathlib import Path

import duckdb


def export(database, destination):
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError("choose a new destination directory")
    with duckdb.connect(str(database), read_only=True) as conn:
        return conn.execute(
            """COPY (SELECT *, '1d' AS period, year(trade_date) AS year FROM daily_bars)
               TO ? (FORMAT PARQUET, COMPRESSION ZSTD, PARTITION_BY (period, year, symbol))""",
            (str(destination),),
        ).fetchone()[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(export(args.data_dir / "history.duckdb", args.output))


if __name__ == "__main__":
    main()
