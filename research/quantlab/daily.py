"""Build decision-time aligned daily features and distinct, future-only targets."""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .archive import INDEX_CALENDAR

FEATURES = (
    "r1",
    "r5",
    "r20",
    "vol20",
    "gap",
    "log_range",
    "location",
    "dist_ma10",
    "slope_ma5",
    "volume_ratio",
    "market_r5",
    "market_vol20",
)
TARGETS = {
    "open_1d": ("log_open_1d", 1),
    "close_1d": ("log_close_1d", 1),
    "close_3d": ("log_close_3d", 3),
    "high_1d": ("log_high_1d", 1),
    "low_1d": ("log_low_1d", 1),
}


@dataclass
class Panel:
    data: pd.DataFrame
    sessions: list[pd.Timestamp]
    diagnostics: dict


def _read(conn, symbol):
    result = conn.execute(
        """SELECT trade_date, open, high, low, close, volume_lots
           FROM daily_bars WHERE symbol=? ORDER BY trade_date""",
        (symbol,),
    ).df()
    return result.set_index("trade_date").sort_index()


def build_panel(conn, spec):
    calendar = _read(conn, INDEX_CALENDAR)
    if calendar.empty:
        raise ValueError("the reference index has no archived sessions")
    market_return = np.log(calendar["close"] / calendar["close"].shift())
    market = pd.DataFrame(
        {
            "market_r5": np.log(calendar["close"] / calendar["close"].shift(5)),
            "market_vol20": market_return.rolling(20).std(),
        }
    )
    freeze = pd.Timestamp(spec["eligibility_date"])
    start = pd.Timestamp(spec["start"])
    stop = pd.Timestamp(spec["end"])
    sessions = calendar.index[(calendar.index >= start) & (calendar.index <= stop)]
    if not len(sessions):
        raise ValueError("no index sessions in the analysis period")
    archived = int(conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0])
    diagnostic = {
        "archive_bars": archived,
        "archive_by_source": [
            {
                "source": source,
                "rows": count,
                "symbols": symbols,
                "first": str(first),
                "last": str(last),
            }
            for source, count, symbols, first, last in conn.execute(
                "SELECT source,count(*),count(DISTINCT symbol),min(trade_date),max(trade_date) "
                "FROM daily_bars GROUP BY source ORDER BY source"
            ).fetchall()
        ],
        "calendar_sessions": int(len(sessions)),
        "calendar_first": sessions[0].date().isoformat(),
        "calendar_last": sessions[-1].date().isoformat(),
        "calendar_source": INDEX_CALENDAR,
        "registered_codes": len(spec["primary_codes"]),
        "eligible_codes": [],
        "not_observed_at_freeze": [],
        "no_completed_history": [],
        "coverage_by_symbol": {},
    }
    parts = []
    for symbol in spec["primary_codes"]:
        raw = _read(conn, symbol)
        if freeze not in raw.index or not raw.at[freeze, "volume_lots"] > 0:
            diagnostic["not_observed_at_freeze"].append(symbol)
            continue
        diagnostic["eligible_codes"].append(symbol)
        # Reindex against exchange dates. A missing or zero-volume bar breaks a run.
        series = raw.reindex(calendar.index)
        active = series["volume_lots"] > 0
        diagnostic["coverage_by_symbol"][symbol] = {
            "positive_volume": int(active.loc[start:stop].sum()),
            "expected_reference_sessions": int(len(sessions)),
        }
        o, high, low, close, volume = (
            series[k].where(active)
            for k in ("open", "high", "low", "close", "volume_lots")
        )
        frame = pd.DataFrame(index=calendar.index)
        frame["symbol"] = symbol
        frame["ref"] = close
        frame["r1"] = np.log(close / close.shift())
        frame["r5"] = np.log(close / close.shift(5))
        frame["r20"] = np.log(close / close.shift(20))
        frame["vol20"] = frame["r1"].rolling(20).std()
        frame["gap"] = np.log(o / close.shift())
        frame["log_range"] = np.log(high / low)
        frame["location"] = (close - low) / (high - low).where(high > low)
        avg = {n: close.rolling(n).mean() for n in (5, 10, 20)}
        frame["dist_ma10"] = np.log(close / avg[10])
        frame["slope_ma5"] = np.log(avg[5] / avg[5].shift())
        frame["volume_ratio"] = volume / volume.shift().rolling(20).mean()
        frame = frame.join(market)

        # The target dates are computed from the same exchange calendar for all securities.
        # Missing intervening candles invalidate h-day targets. No next-available skipping.
        future_date = pd.Series(calendar.index, index=calendar.index)
        complete = pd.concat(
            [active.shift(-lag, fill_value=False) for lag in (1, 2, 3)], axis=1
        ).all(axis=1)
        frame["end_1"] = future_date.shift(-1)
        frame["end_3"] = future_date.shift(-3)
        frame["log_open_1d"] = np.log(o.shift(-1) / close)
        frame["log_close_1d"] = np.log(close.shift(-1) / close)
        frame["log_close_3d"] = np.log(close.shift(-3).where(complete) / close)
        frame["log_high_1d"] = np.log(high.shift(-1) / close)
        frame["log_low_1d"] = np.log(low.shift(-1) / close)
        frame["prev_low_5"] = low.shift().rolling(5).min()
        frame["any_ma_rising"] = pd.concat(
            [v > v.shift() for v in avg.values()], axis=1
        ).any(axis=1)
        frame["all_ma_known"] = avg[20].notna() & avg[20].shift().notna()
        # A separate event study can inspect future touches. No fill or path-order inference.
        for horizon in (1, 2, 3):
            future_valid = pd.concat(
                [active.shift(-i, fill_value=False) for i in range(1, horizon + 1)],
                axis=1,
            ).all(axis=1)
            key = f"event_end_{horizon}"
            frame[key] = future_date.shift(-horizon)
            frame[f"high_{horizon}"] = (
                pd.concat([high.shift(-i) for i in range(1, horizon + 1)], axis=1)
                .max(axis=1)
                .where(future_valid)
            )
            frame[f"low_{horizon}"] = (
                pd.concat([low.shift(-i) for i in range(1, horizon + 1)], axis=1)
                .min(axis=1)
                .where(future_valid)
            )
        filtered = frame.loc[start:stop]
        if filtered["ref"].notna().sum() == 0:
            diagnostic["no_completed_history"].append(symbol)
        parts.append(filtered.reset_index().rename(columns={"trade_date": "day"}))
    if not parts:
        raise ValueError("no archived equity passes the pre-registered freeze date")
    return Panel(
        pd.concat(parts, ignore_index=True).replace([np.inf, -np.inf], np.nan),
        list(sessions),
        diagnostic,
    )
