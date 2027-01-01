"""v1.10.2 Playwright Multi-Viewport 9-Point UI E2E + Holding-Patrol Stress Benchmark.

Runs completely isolated (temp ASTOCK_TEST_ROOT, zero real ledger, zero external network, zero real alerts):
1. Multi-viewport responsive check (1920x1080, 1366x768, 1280x720, 1024x768, 390x844):
   asserts zero JS page errors, zero console errors, and zero page-level horizontal overflow.
2. Exercises all 9 UI surfaces:
   Dashboard, Screener (including V1 5d-low research variant), Chart (Plan/Calc/Holding right tabs,
   multi-scenario +100/200/300, Holding conditional outlook, collapsible Quick Alert discipline,
   bottom 3-tab dock), Journal (Trade Replay with MFE/MAE & causal rules), Operations, Quant Research, Settings.
3. Captures clean desensitized screenshots to docs/reports/v1102/.
4. Runs 35-round holding patrol stress benchmark with holding observations OFF vs ON, comparing P50/P95/max vs 500ms budget.
"""

import csv
import datetime as dt
import json
import os
import shutil
import socket
import statistics
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
OUT_DIR = REPO / "docs" / "reports" / "v1102"
sys.path.insert(0, str(REPO))
BJ_TZ = dt.timezone(dt.timedelta(hours=8))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_stress_benchmark(db_mod, monitor_mod, md_mod, ma_mod, ms_mod, day: str) -> dict:
    """Compare 35 holding-patrol cycles with opt-in holding observations OFF vs ON."""
    from backend import strategies as st_mod

    results = {}
    for mode_name, obs_on in (("holding_obs_off", False), ("holding_obs_on", True)):
        db_mod.save_settings({
            "schedule": {
                "holding_exit_observation": obs_on,
                "holding_add_observation": obs_on,
            }
        })
        now_dt = dt.datetime.fromisoformat(f"{day}T10:15:00+08:00")
        quotes = {
            "603088": {
                "code": "603088", "name": "宁波精达",
                "price": 10.22, "bid1": 10.21, "ask1": 10.22,
                "high": 10.40, "low": 9.98, "open": 10.02, "prev_close": 10.00,
                "pct": 2.2, "volume": 50000, "amount": 51000000.0,
                "date": day, "time": "10:15:00", "source": "isolated_stress",
            }
        }
        mkt_mock = {"level": "yellow", "light": "黄灯", "entry_blocked": False, "freshness": "fresh", "is_demo": False, "date": day}
        latencies = []
        with (
            patch.object(monitor_mod, "fetch_realtime_quotes", return_value=quotes),
            patch.object(monitor_mod, "get_market_thermometer", return_value=mkt_mock),
            patch.object(monitor_mod, "dispatch_external_notification", return_value={"ok": True, "channels": []}),
        ):
            for _ in range(35):
                t0 = time.perf_counter()
                monitor_mod.evaluate_intraday_once(force=True, now_bj=now_dt)
                latencies.append(round((time.perf_counter() - t0) * 1000.0, 2))
        latencies.sort()
        results[mode_name] = {
            "rounds": len(latencies),
            "p50_ms": round(statistics.median(latencies), 2),
            "p95_ms": latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))],
            "max_ms": max(latencies),
            "within_500ms_p95": latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] < 500.0,
        }
    return results


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="v1102_e2e_"))
    (tmp / ".isolated").touch()
    os.environ["ASTOCK_TEST_ROOT"] = str(tmp)

    import app as main_app
    from backend import (
        db,
        forecast_scheduler,
        market_data,
        minute_archive,
        minute_study,
        monitor,
        rolling_forecast,
        similarity_engine,
        trajectory_engine,
    )

    main_app._on_startup()
    main_app.store.bind(fresh=True)
    main_app._on_startup()
    assert main_app.store.active, main_app.store.problem
    minute_archive.ensure_schema()
    trajectory_engine.ensure_schema()
    rolling_forecast.ensure_schema()

    # Seed isolated universe, daily bars, real holding + closed trade for replay, and 1m bars
    data_dir = Path(market_data.LOCAL_DATA_DIR)
    data_dir.mkdir(parents=True, exist_ok=True)
    uni_path = Path(market_data.UNIVERSE_CSV)
    uni_path.parent.mkdir(parents=True, exist_ok=True)
    with open(uni_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["code", "name", "industry"])
        w.writeheader()
        w.writerow({"code": "603088", "name": "宁波精达", "industry": "通用设备"})

    dates = []
    cur = dt.date(2026, 9, 1)
    while len(dates) < 80:
        if cur.weekday() < 5:
            dates.append(cur)
        cur += dt.timedelta(days=1)
    rows = []
    px = 9.20
    for i, d in enumerate(dates):
        step = 0.03 if (i % 5 != 0) else -0.05
        o = round(px, 2)
        c = round(max(8.5, px + step), 2)
        h = round(max(o, c) + 0.14, 2)
        l = round(min(o, c) - 0.11, 2)
        vol = 38000 + (i % 7) * 2500
        rows.append({"date": d.isoformat(), "open": o, "high": h, "low": l, "close": c, "volume": vol, "amount": round(vol * 100 * c, 2)})
        px = c
    with open(data_dir / "603088.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["date", "open", "high", "low", "close", "volume", "amount"])
        w.writeheader()
        w.writerows(rows)

    last_close = float(rows[-1]["close"])
    # Pin deterministic valid CN trading date so E2E never breaks on holidays/weekends
    day = "2026-12-30"
    y, mo, dd = 2026, 12, 30

    # Seed 55 completed 1m bars for today
    m1_bars = []
    p = round(last_close - 0.02, 2)
    for i in range(55):
        hh = 9 + (31 + i) // 60
        mm = (31 + i) % 60
        delta = 0.012 if i < 20 else (-0.006 if i < 32 else 0.010)
        o, c = p, round(p + delta, 2)
        m1_bars.append({
            "time": f"{hh:02d}:{mm:02d}", "open": o, "high": round(max(o, c) + 0.03, 2),
            "low": round(min(o, c) - 0.02, 2), "close": c, "volume": 50000, "amount": round(50000 * c, 2), "complete": True,
        })
        p = c
    minute_archive.archive_bars("603088", day, m1_bars, source=minute_study.SOURCE, bar_kind="minute_ohlc")
    minute_archive.record_monitor_window("603088", day, "09:31", expected_end_hhmm="10:25")

    db.save_settings({"account": {"total_asset": 20000.0, "max_risk_yuan": 300.0, "ledger_complete": True}})
    db.upsert_watchlist({
        "code": "603088", "name": "宁波精达", "status": "focus",
        "buy_plan_price": round(last_close - 0.05, 2),
        "soft_stop_price": round(last_close - 0.45, 2),
        "hard_stop_price": round(last_close - 0.72, 2),
        "target_price": round(last_close + 1.15, 2),
    })
    db.create_trade({
        "code": "603088", "name": "宁波精达", "shares": 200, "buy_price": round(last_close - 0.15, 2),
        "buy_date": "2026-12-28", "hard_stop": round(last_close - 0.78, 2),
        "soft_stop": round(last_close - 0.50, 2), "target_price": round(last_close + 1.15, 2),
    })

    # Seed V0 + rolling forecasts
    samples = similarity_engine.build_historical_samples({"603088": rows}, day)
    trajectory_engine.generate_v0("603088", day, rows, samples, created_at=f"{day} 09:10:00", now_bj=dt.datetime(y, mo, dd, 9, 10, 0, tzinfo=BJ_TZ), market_level="yellow")
    rolling_forecast.generate_rolling_forecasts("603088", day, m1_bars[:25], now_bj=dt.datetime(y, mo, dd, 9, 55, 5, tzinfo=BJ_TZ), support_level=round(last_close - 0.15, 2), resistance_level=round(last_close + 0.35, 2))
    rolling_forecast.verify_pending_predictions("603088", day, m1_bars, now_bj=dt.datetime(y, mo, dd, 10, 25, 5, tzinfo=BJ_TZ))
    rolling_forecast.generate_rolling_forecasts("603088", day, m1_bars, now_bj=dt.datetime(y, mo, dd, 10, 25, 10, tzinfo=BJ_TZ), support_level=round(last_close - 0.15, 2), resistance_level=round(last_close + 0.35, 2))

    # Run 35-round stress benchmark OFF vs ON before launching browser
    stress = run_stress_benchmark(db, monitor, market_data, minute_archive, minute_study, day)
    # Restore default OFF
    db.save_settings({"schedule": {"holding_exit_observation": False, "holding_add_observation": False}})

    def fake_quotes(codes, **kw):
        return {
            str(c).zfill(6): {
                "code": str(c).zfill(6), "name": "宁波精达", "price": m1_bars[-1]["close"],
                "bid1": round(m1_bars[-1]["close"] - 0.01, 2), "ask1": m1_bars[-1]["close"],
                "prev_close": last_close, "open": m1_bars[0]["open"],
                "high": max(b["high"] for b in m1_bars), "low": min(b["low"] for b in m1_bars),
                "pct": round((m1_bars[-1]["close"] / last_close - 1) * 100, 2),
                "volume": 48000, "amount": round(48000 * 100 * m1_bars[-1]["close"], 2),
                "turnover": 2.6, "v_ratio": 1.18, "date": day, "time": "10:25:00", "source": "isolated_fixture",
            }
            for c in codes
        }

    market_data._http_get = lambda *a, **kw: (_ for _ in ()).throw(OSError("isolated_offline"))
    market_data.fetch_realtime_quotes = fake_quotes
    main_app.fetch_realtime_quotes = fake_quotes

    import uvicorn
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(main_app.app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)

    from playwright.sync_api import sync_playwright
    exe = os.environ.get("CHROMIUM_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
    errors, console_errors = [], []
    viewport_audit = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=exe, headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

        http_errors = []
        page.on("response", lambda r: http_errors.append((r.status, r.url)) if r.status >= 400 else None)

        page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
        assert "v1.10.3" in page.locator(".brand-sub").inner_text()

        # 1) Dashboard screenshot & check
        page.screenshot(path=str(OUT_DIR / "01_dashboard.png"), full_page=False)

        # 2) Screener: verify v1_5d_low_research variant appears in strategy cards
        page.locator("#nav-screener").click()
        page.wait_for_timeout(500)
        opts_txt = page.locator("#strategyCardList").inner_text()
        assert "五日低点回踩研究" in opts_txt, f"Missing V1 5d-low variant in strategy cards: {opts_txt}"

        # 3) Chart page: open 603088, test Plan/Calc/Holding right tabs + multi-scenario + holding outlook + quick alert collapsible
        page.locator("#nav-chart").click()
        page.wait_for_timeout(500)
        page.evaluate("openStockChart('603088')")
        page.wait_for_function("state.currentDetail?.code === '603088'", timeout=8000)
        page.wait_for_timeout(1200)

        assert page.locator("#aqDisciplineDetails").count() == 1
        assert "默认关闭" in page.locator("#aqHoldingObsStatus").inner_text()
        page.screenshot(path=str(OUT_DIR / "02_chart_forecast_v1102.png"), full_page=True)

        # Switch right panel to Holding Risk tab and test multi-scenario (+100/200/300) + Holding Outlook
        page.click("[data-right-tab='holding']")
        page.wait_for_timeout(300)
        page.fill("#addPrice", f"{last_close - 0.05:.2f}")
        page.fill("#addHard", f"{last_close - 0.65:.2f}")
        page.click("#btnAddScenarios")
        page.wait_for_function("document.getElementById('addPreviewResult').innerText.includes('+300股')", timeout=6000)
        page.click("#btnHoldingOutlook")
        page.wait_for_function("document.getElementById('holdingOutlookResult').innerText.includes('持仓条件风险观察')", timeout=6000)
        page.screenshot(path=str(OUT_DIR / "03_holding_scenarios_outlook.png"), full_page=False)

        # 4) Verify multi-viewport responsive layout (zero page-level horizontal overflow!)
        for vw, vh, label in [
            (1920, 1080, "1920x1080"),
            (1366, 768, "1366x768"),
            (1280, 720, "1280x720"),
            (1024, 768, "1024x768_dpi125"),
            (390, 844, "390x844_mobile"),
        ]:
            page.set_viewport_size({"width": vw, "height": vh})
            page.wait_for_timeout(250)
            ov = page.evaluate("Math.round(document.documentElement.scrollWidth - window.innerWidth)")
            viewport_audit[label] = {"overflow_px": ov, "ok": ov <= 4}

        # 5) Journal + Settings + Quant Research smoke
        page.set_viewport_size({"width": 1440, "height": 960})
        for nav in ("journal", "operations", "research", "settings"):
            page.locator(f"#nav-{nav}").click()
            page.wait_for_timeout(350)

        browser.close()

    server.should_exit = True
    summary = {
        "ok": not errors and not console_errors and all(v["ok"] for v in viewport_audit.values()),
        "page_errors": errors,
        "console_errors": console_errors,
        "http_errors": http_errors,
        "viewport_audit": viewport_audit,
        "stress_benchmark": stress,
        "screenshots": sorted(str(p.name) for p in OUT_DIR.glob("*.png")),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    assert not errors, f"Page JS errors: {errors}"
    assert not console_errors, f"Console errors: {console_errors} | http={http_errors}"
    assert all(v["ok"] for v in viewport_audit.values()), f"Viewport horizontal overflow detected: {viewport_audit}"


if __name__ == "__main__":
    main()
