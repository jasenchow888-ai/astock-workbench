"""Concurrent offline exercise. Quotes and minutes are fixtures, not a network benchmark."""

import datetime as dt
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tests import isolation
from tests.test_v173_business import Business, TRADE, db, monitor
from backend import forecast_scheduler, intraday_scanner, market_data as md, strategies
import app


def run():
    case = Business()
    case.setUp()
    clock = case.clock.replace(second=10)
    day = str(clock.date())
    codes = [f"600{i:03}" for i in range(701, 726)]
    for code in case.q:
        db.create_trade(dict(TRADE, code=code))
    q_template = next(iter(case.q.values()))
    quotes = {code: dict(q_template, code=code) for code in codes}
    all_codes = [f"600{i:03}" for i in range(1, 601)] + codes
    scan_quotes = {code: dict(q_template, code=code) for code in all_codes}
    bars = [
        dict(
            time=(clock - dt.timedelta(minutes=24 - i)).strftime("%H:%M"),
            close=10 + i * 0.01,
            open=10 + i * 0.01,
            high=10.05 + i * 0.01,
            low=9.95 + i * 0.01,
            volume=100,
            volume_unit="shares",
            trade_date=day,
            complete=True,
        )
        for i in range(25)
    ]
    timings = []
    barrier = threading.Barrier(6)

    def forecasts():
        barrier.wait(timeout=10)
        # No day history is supplied. The independent minute path must still work.
        first = forecast_scheduler.run_forecast_cycle(
            now_bj=clock,
            codes_override=codes,
            quotes_override=quotes,
            minutes_fetcher=lambda code: bars,
        )
        later = clock + dt.timedelta(minutes=6)
        next_bars = bars + [
            dict(bars[-1], time=(clock + dt.timedelta(minutes=i)).strftime("%H:%M"))
            for i in range(1, 7)
        ]
        second = forecast_scheduler.run_forecast_cycle(
            now_bj=later,
            codes_override=codes,
            quotes_override=quotes,
            minutes_fetcher=lambda code: next_bars,
        )
        assert first["actions"]["rolling_generated"] == 450, first  # 25 stocks * 3 families * 6 horizons (1/3/5/15/30/60m)
        assert second["actions"]["rolling_verified"] == 225, second
        return first["actions"], second["actions"]

    def scanner():
        barrier.wait(timeout=10)
        result = intraday_scanner.run_discovery_round(
            source="auto",
            now_bj=clock,
            universe_override={"reachable_map": dict.fromkeys(all_codes, {})},
        )
        assert result["reachable_count"] == 625, result
        return result

    def viewer():
        barrier.wait(timeout=10)
        for _ in range(8):
            assert app.api_v19_leaderboard()["horizons"]
            assert app.api_stock_minute_bars("600701", "5m", day)["period_min"] == 5

    def patrol():
        barrier.wait(timeout=10)
        for _ in range(35):
            start = time.perf_counter()
            monitor.evaluate_intraday_once(now_bj=clock)
            timings.append((time.perf_counter() - start) * 1000)
            assert sum(x["alert_type"] == "stop_loss" for x in db.list_alerts()) == 3

    market = dict(level="red", light="红灯", v1_eligible=False)
    try:
        with (
            patch.object(md, "load_index_bars", return_value=([], True)),
            patch.object(md, "load_stock_bars", return_value=([], True)),
            patch.object(app, "now_beijing", return_value=clock),
            patch.object(strategies, "get_shared_market_state", return_value=market),
            patch.object(monitor, "get_market_thermometer", return_value=market),
            patch.object(monitor, "fetch_realtime_quotes", return_value=case.q),
            patch.object(
                intraday_scanner, "get_market_thermometer", return_value=market
            ),
            patch.object(
                intraday_scanner,
                "fetch_live_quotes_strict",
                return_value={"quotes": scan_quotes, "suspended": []},
            ),
            patch.object(
                intraday_scanner,
                "evaluate_stage1_for_code",
                return_value={"status": "observation_no_match"},
            ),
            patch.object(monitor, "dispatch_external_notification") as sent,
            ThreadPoolExecutor(max_workers=6) as pool,
        ):
            results = [
                pool.submit(f)
                for f in (forecasts, scanner, viewer, viewer, viewer, patrol)
            ]
            actions = results[0].result(timeout=60)
            for future in results[1:]:
                future.result(timeout=60)
            sent.assert_not_called()
        print(
            "625 synthetic candidates, 25 simultaneous minute targets, 5 horizons, 3 concurrent readers."
        )
        print(actions)
        print(
            f"35 patrols, all 3 risk events, p50={statistics.median(timings):.1f} ms, "
            f"p95={sorted(timings)[33]:.1f} ms, max={max(timings):.1f} ms."
        )
    finally:
        case.doCleanups()


if __name__ == "__main__":
    run()
