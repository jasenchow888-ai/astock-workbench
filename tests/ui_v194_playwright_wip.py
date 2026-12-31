import os
import sys
import csv
import json
import time
import shutil
import socket
import tempfile
import threading
import datetime as dt
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ART_DIR = Path(os.environ.get("ASTOCK_UI_ARTIFACTS", REPO / "docs" / "reports" / "v194"))
sys.path.insert(0, str(REPO))
BJ_TZ = dt.timezone(dt.timedelta(hours=8))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    ART_DIR.mkdir(parents=True, exist_ok=True)
    workspace = tempfile.TemporaryDirectory(prefix="v194_ui_test_")
    tmp = Path(workspace.name)

    def local_only(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] != "127.0.0.1":
            raise RuntimeError("UI fixture: no external network")
        if event == "socket.getaddrinfo" and args[0] not in ("127.0.0.1", "localhost"):
            raise RuntimeError("UI fixture: no external DNS")

    sys.addaudithook(local_only)
    (tmp / ".isolated").touch()
    os.environ["ASTOCK_TEST_ROOT"] = str(tmp)

    import app as main_app
    from backend import db, market_data, minute_archive, trajectory_engine, rolling_forecast, similarity_engine, forecast_scheduler

    # Initialize fresh isolated ledger cleanly
    main_app._on_startup()
    main_app.store.bind(fresh=True)
    main_app._on_startup()
    assert main_app.store.active, f"Store not active: {main_app.store.problem}"
    minute_archive.ensure_schema()
    trajectory_engine.ensure_schema()
    rolling_forecast.ensure_schema()

    # Seed universe & 80 days of daily kline for 603088
    data_dir = Path(market_data.LOCAL_DATA_DIR)
    data_dir.mkdir(parents=True, exist_ok=True)
    uni_path = Path(market_data.UNIVERSE_CSV)
    uni_path.parent.mkdir(parents=True, exist_ok=True)
    with open(uni_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["code", "name", "industry"])
        w.writeheader()
        w.writerow({"code": "603088", "name": "宁波精达", "industry": "通用设备"})
        w.writerow({"code": "600519", "name": "贵州茅台", "industry": "白酒"})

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
        vol = 35000 + (i % 9) * 3200
        rows.append({
            "date": d.strftime("%Y-%m-%d"),
            "open": o, "high": h, "low": l, "close": c,
            "volume": vol, "amount": round(vol * 100 * c, 2),
        })
        px = c
    with open(data_dir / "603088.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["date", "open", "high", "low", "close", "volume", "amount"])
        w.writeheader()
        w.writerows(rows)

    last_close = float(rows[-1]["close"])
    now_bj = dt.datetime(2026, 12, 30, 10, 40, 15, tzinfo=BJ_TZ)
    main_app.now_beijing = lambda: now_bj
    market_data.now_beijing = lambda: now_bj
    day = now_bj.strftime("%Y-%m-%d")
    y, mo, dd = now_bj.year, now_bj.month, now_bj.day

    # Seed 55 completed 1m bars via real minute_archive.archive_bars
    m1_bars = []
    p = round(last_close - 0.03, 2)
    for i in range(70):
        hh = 9 + (31 + i) // 60
        mm = (31 + i) % 60
        delta = 0.015 if i < 20 else (-0.008 if i < 32 else 0.012)
        o = p
        c = round(o + delta, 2)
        h = round(max(o, c) + 0.03, 2)
        l = round(min(o, c) - 0.02, 2)
        vol = 480 + (i % 7) * 90
        m1_bars.append({
            "time": f"{hh:02d}:{mm:02d}",
            "open": o, "high": h, "low": l, "close": c,
            "volume": vol, "amount": round(vol * 100 * c, 2),
            "complete": True,
        })
        p = c
    minute_archive.archive_bars("603088", day, m1_bars, source="tx_m1", bar_kind="minute_ohlc")
    minute_archive.record_monitor_window("603088", day, "09:31", expected_end_hhmm="10:25")

    db.upsert_watchlist({
        "code": "603088",
        "name": "宁波精达",
        "status": "focus",
        "buy_plan_price": round(last_close - 0.05, 2),
        "soft_stop_price": round(last_close - 0.45, 2),
        "hard_stop_price": round(last_close - 0.72, 2),
        "target_price": round(last_close + 1.15, 2),
    })

    # Generate REAL V0 & V1 via trajectory_engine and verify 3 nodes
    samples = similarity_engine.build_historical_samples({"603088": rows}, day)
    trajectory_engine.generate_v0(
        "603088", day, rows, samples,
        created_at=f"{day} 09:10:00",
        now_bj=dt.datetime(y, mo, dd, 9, 10, 0, tzinfo=BJ_TZ),
        market_level="yellow",
    )
    # A V1 arriving after 09:30 must retain the observation without error metrics.
    trajectory_engine.generate_v1(
        "603088", day, m1_bars[0]["open"], rows, samples,
        created_at=f"{day} 09:31:00",
        now_bj=dt.datetime(y, mo, dd, 9, 31, 0, tzinfo=BJ_TZ),
        quote_verified=True,
    )
    for t_str, bar_idx in [("09:30", 0), ("09:45", 14), ("10:15", 44)]:
        for ver in ("V0", "V1"):
            trajectory_engine.record_node_check(
                "603088", day, ver, t_str,
                actual_price=m1_bars[bar_idx]["close"],
                source_time=f"{day} {t_str}:00",
            )

    excluded = next(
        c for c in trajectory_engine.get_node_checks("603088", day, "V1")
        if c["node_time"] == "09:30"
    )
    assert excluded["status"] == "excluded"
    assert excluded["actual_price"] > 0 and excluded["error"] is None and excluded["rel_error_pct"] is None

    # Generate rolling predictions at 09:50 & 10:25 and verify 09:50 causally
    ob = {"bids": [{"vol": 2100}, {"vol": 1600}], "asks": [{"vol": 1200}, {"vol": 1100}]}
    rolling_forecast.generate_rolling_forecasts(
        "603088", day, m1_bars[:20],
        now_bj=dt.datetime(y, mo, dd, 9, 50, 5, tzinfo=BJ_TZ),
        support_level=round(last_close - 0.15, 2),
        resistance_level=round(last_close + 0.35, 2),
        orderbook=ob,
    )
    rolling_forecast.verify_pending_predictions(
        "603088", day, m1_bars,
        now_bj=dt.datetime(y, mo, dd, 10, 25, 5, tzinfo=BJ_TZ),
    )
    rolling_forecast.generate_rolling_forecasts(
        "603088", day, m1_bars,
        now_bj=dt.datetime(y, mo, dd, 10, 25, 10, tzinfo=BJ_TZ),
        support_level=round(last_close - 0.15, 2),
        resistance_level=round(last_close + 0.35, 2),
        orderbook=ob,
    )

    # Mock online network calls cleanly so zero external traffic occurs
    def fake_quotes(codes, **kwargs):
        out = {}
        for c in codes:
            c6 = str(c).zfill(6)
            out[c6] = {
                "code": c6, "name": "宁波精达" if c6 == "603088" else "测试股",
                "price": m1_bars[-1]["close"], "prev_close": last_close,
                "open": m1_bars[0]["open"], "high": max(b["high"] for b in m1_bars),
                "low": min(b["low"] for b in m1_bars),
                "pct": round((m1_bars[-1]["close"] / last_close - 1) * 100, 2),
                "volume": 48200,
                "amount": round(48200 * 100 * m1_bars[-1]["close"], 2),
                "turnover": 2.85, "vol_ratio": 1.32, "time": f"{day} 10:25:00",
                "source": "mock_isolated",
                "bids": [[round(m1_bars[-1]["close"] - 0.01 * (i + 1), 2), 180 + i * 35] for i in range(5)],
                "asks": [[round(m1_bars[-1]["close"] + 0.01 * i, 2), 140 + i * 25] for i in range(5)],
            }
        return out

    market_data._http_get = lambda *a, **kw: (_ for _ in ()).throw(OSError("isolated_offline"))
    market_data.fetch_realtime_quotes = fake_quotes
    market_data.fetch_sh_index_live = lambda **kw: {
        "price": 3368.42, "prev_close": 3355.10, "pct": 0.40,
        "time": f"{day} 10:25:00", "source": "mock_isolated",
    }
    market_data.fetch_intraday_timeline = lambda code, **kw: {
        "ok": True, "code": str(code).zfill(6), "prev_close": last_close,
        "points": [{"time": b["time"], "price": b["close"], "avg": round((b["high"] + b["low"]) / 2, 2), "vol": b["volume"]} for b in m1_bars],
    }
    forecast_scheduler.get_scheduler_status = lambda **kwargs: {
        "running": True,
        "last_m1_sync": f"{day} 10:25:02",
        "queue_status": {"capacity": 25, "active_count": 2, "queued_count": 0, "active": ["603088", "600519"], "queued": []},
    }
    main_app._today_bj = lambda: day
    main_app.fetch_realtime_quotes = fake_quotes

    import uvicorn
    port = free_port()
    config = uvicorn.Config(main_app.app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(50):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)

    from playwright.sync_api import sync_playwright
    errors = []
    console_errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960}, service_workers="block")
        page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(f"http://127.0.0.1:{port}/") else route.abort())
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

        page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
        page.locator("#nav-chart").click()
        page.wait_for_timeout(800)

        # Open 603088 cleanly via openStockChart
        page.evaluate("openStockChart('603088')")
        page.wait_for_function("state.currentDetail?.code === '603088'", timeout=8000)
        page.wait_for_timeout(1200)

        # Verify Tab 1 Forecast Canvas rendered non-empty pixels
        canvas_info = page.evaluate("""() => {
            const c = document.getElementById('forecastCanvas');
            if (!c) return {exists: false};
            const rect = c.getBoundingClientRect();
            const ctx = c.getContext('2d');
            const img = ctx.getImageData(0, 0, Math.min(c.width, 500), Math.min(c.height, 260)).data;
            let nonZero = 0;
            for (let i = 3; i < img.length; i += 4) if (img[i] > 0) nonZero++;
            return {exists: true, w: Math.round(rect.width), h: Math.round(rect.height), nonZero};
        }""")
        if not (canvas_info.get("exists") and canvas_info["w"] > 500 and canvas_info["nonZero"] > 200):
            body_txt = page.locator("#trajectoryBody").inner_text()
            raise AssertionError(f"Forecast canvas failed: {canvas_info}\npage_errors={errors}\nconsole_errors={console_errors}\ntrajectoryBody={body_txt[:400]}")

        page.get_by_role("button", name="V1 ✓", exact=True).click()
        canvas = page.locator("#forecastCanvas")
        canvas.hover(position={"x": 57, "y": 45})
        assert "不参与评分" in page.locator("#forecastHud").inner_text()
        assert "实际" in page.locator("#forecastHud").inner_text()
        assert "误差" not in page.locator("#forecastHud").inner_text()

        ss1 = ART_DIR / "v194_ui_chart_forecast_canvas.png"
        page.screenshot(path=str(ss1), full_page=True)

        # Verify all resolutions with archived complete minutes and actual chart data.
        for minute, count in [(1, 70), (3, 23), (15, 4), (30, 2), (60, 1), (5, 14)]:
            period = f"{minute}m"
            button = page.locator(f"button[data-period='{period}']")
            with page.expect_response(lambda response: "/minute-bars" in response.url and f"period={period}" in response.url) as reply:
                button.click()
            assert len(reply.value.json()["bars"]) == count, period
            page.wait_for_function(f"state.chartPeriod === '{period}' && state.chart.bars.length === {count}")
        with page.expect_response(lambda response: "/rolling-forecast/run" in response.url) as generated:
            page.get_by_role("button", name="更新 1/3/5/15/30分滚动预测").click()
        assert generated.value.json()["generated"] == 15
        page.wait_for_function("document.querySelector('#trajectoryBody').innerText.includes('15 条短周期预测')")

        # Switch to Tab 2 Coach
        page.click(".dock-tab[data-dock-tab='coach']")
        page.wait_for_timeout(400)
        assert page.locator("#dockPaneCoach").is_visible(), "Tab 2 Coach pane not visible"

        # Switch to Tab 3 Verification + Leaderboard
        page.click(".dock-tab[data-dock-tab='verify']")
        page.wait_for_timeout(600)
        assert page.locator("#dockPaneVerify").is_visible(), "Tab 3 Verify/Leaderboard pane not visible"
        verify_text = page.locator("#dockPaneVerify").inner_text()
        assert "区间命中" in verify_text or "区间偏离" in verify_text, verify_text[:600]
        excluded_row = page.locator("#dockPaneVerify tr").filter(has_text="V1 · 09:30")
        assert "不参与评分" in excluded_row.inner_text()
        assert "0.00%" not in excluded_row.inner_text()
        assert "模型排行榜" in verify_text, f"Leaderboard missing: {verify_text[:300]}"

        ss2 = ART_DIR / "v194_ui_leaderboard_verify.png"
        page.locator("#chartBottomDock").scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        page.screenshot(path=str(ss2), full_page=False)

        # Test UI State Persistence (Chapter 15) across 6s polling cycle
        buy_input = page.locator("#calcBuyPrice")
        buy_input.fill("9.88")
        buy_input.dispatch_event("input")
        has_details = page.evaluate("""() => {
            const d = document.querySelector('#page-chart details');
            if (d) { d.open = true; return true; }
            return false;
        }""")
        page.wait_for_timeout(6200)
        page.evaluate("refreshCurrentChartLive(true)")
        assert page.evaluate("state.chart.bars.length") == 14

        active_tab = page.evaluate("document.querySelector('.dock-tab.active')?.dataset.dockTab")
        active_period = page.evaluate("document.querySelector('.seg-btn[data-period].active')?.dataset.period")
        buy_val_after = buy_input.input_value()
        details_still_open = page.evaluate("(() => { const d = document.querySelector('#page-chart details'); return d ? d.open : true; })()")

        assert active_tab == "verify", f"Bottom dock tab snapped away during refresh! got {active_tab}"
        assert active_period == "5m", f"K-line period reset during refresh! got {active_period}"
        assert buy_val_after == "9.88", f"Calculator input overwritten during refresh! got {buy_val_after}"
        assert details_still_open is True, "Details panel auto-collapsed during refresh!"
        page.locator("button[data-period='1m']").click()
        page.wait_for_function("state.chart.bars.length === 70")
        viewport_before = page.evaluate("""() => {
            state.chart.visibleCount = 34;
            state.chart.offsetRight = 5;
            const y = window.scrollY;
            return [state.chart.visibleCount, state.chart.offsetRight, y];
        }""")
        page.evaluate("refreshCurrentChartLive(true)")
        assert page.evaluate("[state.chart.visibleCount, state.chart.offsetRight, window.scrollY]") == viewport_before
        tags = page.evaluate("""() => layoutPriceTags(
            Array.from({length: 12}, (_, index) => ({price: 10 + index / 100, bold:index === 11})),
            p => 55 + p / 100, 10, 106, 18)
            .filter(x => x.showTag).map(x => [x.tagY,x.bold,x.y])""")
        assert len(tags) == 6 and any(tag[1] for tag in tags)
        assert all(b[0] - a[0] >= 18 for a,b in zip(tags,tags[1:]))
        assert any(abs(tag[0]-tag[2]) > 2 for tag in tags)
        page.evaluate("document.getElementById('s_obs_daily_max_alerts').value = ''")
        page.locator("#nav-settings").click()
        page.wait_for_function("document.getElementById('s_obs_daily_max_alerts').value === '0'")
        preset = page.locator("#s_obs_daily_max_preset")
        preset.select_option("10")
        assert page.locator("#s_obs_daily_max_alerts").input_value() == "10"
        preset.select_option("custom")
        page.locator("#s_obs_daily_max_alerts").fill("13")
        with page.expect_response(lambda response: response.request.method == "PUT" and "/api/settings" in response.url) as saved:
            page.locator("#btnSaveNotifySettings").click()
        assert saved.value.ok
        page.reload(wait_until="networkidle")
        page.locator("#nav-settings").click()
        page.wait_for_function("document.getElementById('s_obs_daily_max_alerts').value === '13'")
        assert page.locator("#s_obs_daily_max_preset").input_value() == "custom"
        for name in ("dashboard", "screener", "journal", "operations", "settings"):
            page.locator(f"#nav-{name}").click()
            page.wait_for_function(f"document.getElementById('page-{name}').classList.contains('active')")
            page.screenshot(path=str(ART_DIR / f"isolated-{name}.png"))
        assert not errors, f"Uncaught page errors: {errors}"
        assert not console_errors, f"Console errors: {console_errors}"

        print(json.dumps({
            "ok": True,
            "canvas": canvas_info,
            "active_tab_after_6s": active_tab,
            "active_period_after_6s": active_period,
            "calc_buy_after_6s": buy_val_after,
            "has_details": has_details,
            "details_still_open": details_still_open,
            "page_errors": errors,
            "console_errors": console_errors,
            "screenshots": [str(ss1), str(ss2)],
        }, ensure_ascii=False, indent=2))
        browser.close()

    server.should_exit = True
    th.join(timeout=5)
    workspace.cleanup()


if __name__ == "__main__":
    main()
