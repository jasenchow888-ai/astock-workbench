"""Run in a separate Python process for each version. All I/O uses temporary data."""

import sys, time, threading, statistics
from unittest.mock import patch
from tests.test_v173_business import Business, TRADE, db, monitor


def run():
    case = Business()
    case.setUp()
    for code in case.q:
        db.create_trade(dict(TRADE, code=code))
    end = threading.Event()

    def load():
        while not end.is_set():
            db.list_trades("open", "real")
            db.get_latest_scan()
            end.wait(0.01)

    def coach():
        from backend import trade_plan, review

        while not end.is_set():
            trade_plan.assessment("600701", case.clock)
            review.process(["600701"], case.clock)
            end.wait(0.01)

    workers = [threading.Thread(target=load) for i in range(3)]
    if "--coach" in sys.argv:
        workers.append(threading.Thread(target=coach))
    for t in workers:
        t.start()
    durations = []
    counts = []
    try:
        with (
            patch.object(monitor, "fetch_realtime_quotes", return_value=case.q),
            patch.object(
                monitor, "get_market_thermometer", return_value=dict(level="red")
            ),
        ):
            for _ in range(35):
                start = time.perf_counter()
                monitor.evaluate_intraday_once(now_bj=case.clock)
                durations.append(1000 * (time.perf_counter() - start))
                counts.append(
                    sum(x["alert_type"] == "stop_loss" for x in db.list_alerts())
                )
        assert set(counts) == {3}, counts
        xs = sorted(durations)
        print(
            f"35 patrols; three risk events present throughout; P50={statistics.median(xs):.1f}ms P95={xs[33]:.1f}ms max={max(xs):.1f}ms"
        )
    finally:
        end.set()
        for t in workers:
            t.join()
        case.doCleanups()


if __name__ == "__main__":
    run()
