"""Run with python -m tests.browser_v173. Playwright uses intercepted requests only."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
from urllib.parse import urlparse
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from tests import isolation
from tests.test_v171_integration import _asgi_request
import app
from backend import db, market_data

ROOT = Path(__file__).resolve().parents[1]


def run():
    with (
        sync_playwright() as p,
        ThreadPoolExecutor(1) as pool,
        patch.object(market_data, "_http_get", side_effect=OSError("offline")),
        patch.object(
            app,
            "dispatch_external_notification",
            return_value={"ok": True, "channels": ["模拟"]},
        ) as sends,
    ):
        app._on_startup()
        browser = p.chromium.launch(
            executable_path=shutil.which("chromium"), headless=True
        )
        context = browser.new_context(service_workers="block")
        errors = []
        responses = []
        disconnected = [False]

        def route_local(route):
            req = route.request
            url = urlparse(req.url)
            if url.hostname != "127.0.0.1":
                return route.abort()
            if url.path == "/":
                return route.fulfill(path=app.serve_index().path)
            if url.path.startswith("/static/"):
                return route.fulfill(path=ROOT / url.path.lstrip("/"))
            if url.path.startswith("/api/"):
                if disconnected[0] and url.path == "/api/alerts":
                    return route.abort()
                data = json.loads(req.post_data) if req.post_data else None
                code, result = pool.submit(
                    _asgi_request,
                    app.app,
                    req.method,
                    url.path + ("?" + url.query if url.query else ""),
                    data,
                ).result()
                responses.append((url.path, code))
                return route.fulfill(status=code, json=result)
            route.abort()

        context.route("**/*", route_local)

        def open_tab():
            page = context.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto("http://127.0.0.1:8765/")
            return page

        page = open_tab()
        page.on("dialog", lambda x: x.accept())
        page.locator("#fresh").click()
        page.wait_for_function(
            "document.getElementById('result').innerText.includes('操作完成')"
        )
        assert not app.store.active
        assert (
            pool.submit(_asgi_request, app.app, "POST", "/api/trades", {}).result()[0]
            == 503
        )
        app._on_startup()
        assert app.store.active, app.store.problem
        db.create_trade(
            dict(code="600701", name="合成", shares=100, buy_price=10, hard_stop=9.38)
        )
        db.upsert_watchlist(
            dict(
                code="600701",
                name="合成",
                status="focus",
                buy_plan_price=10,
                hard_stop_price=9.25,
            )
        )
        page.reload()
        second = open_tab()
        for tab in (page, second):
            tab.wait_for_function("state.overview && _lastKnownAlertId===0")
            tab.evaluate(
                "window.heard=[];window.deliverLocalAlert=a=>heard.push(a.id);void 0"
            )
        db.add_alert("600701", "合成", "info", "首条", "模拟")
        page.evaluate("pollAlertsQuietly()")
        assert page.evaluate("heard") == [1]
        disconnected[0] = True
        page.evaluate("pollAlertsQuietly()")
        disconnected[0] = False
        for n in range(102):
            db.add_alert(
                "600701", "合成", "stop_loss" if n == 101 else "info", "风险", "模拟"
            )
        page.evaluate("Promise.all([pollAlertsQuietly(),pollAlertsQuietly()])")
        second.evaluate("pollAlertsQuietly()")
        assert page.evaluate("heard") == [1, 103, *range(2, 103)]
        assert second.evaluate("heard") == []
        second.close()
        with db.get_conn() as c:
            c.execute("DELETE FROM alerts WHERE id > 1")
            c.execute("UPDATE sqlite_sequence SET seq=1 WHERE name='alerts'")
        app.store.data["revision"] = "restored-test"
        page.evaluate("pollAlertsQuietly()")
        assert page.evaluate("_lastKnownAlertId") == 1
        db.add_alert("600701", "合成", "info", "恢复后新增", "模拟")
        page.evaluate("pollAlertsQuietly()")
        assert page.evaluate("heard.at(-1)") == 2
        print(
            "alerts: first, overlap, reconnect, two pages, risk priority, two tabs, recovery OK"
        )
        for tab in ("screener", "journal", "settings", "dashboard", "chart"):
            page.locator("#nav-" + tab).click()
            page.wait_for_timeout(220)
            assert (
                page.locator(".page-view.active").get_attribute("id") == "page-" + tab
            )
        page.evaluate("openStockChart('600701')")
        page.wait_for_function("state.currentDetail?.code==='600701'")
        assert page.locator("#calcHardStop").input_value() == "9.38"
        page.wait_for_function("document.getElementById('planCard').innerText.includes('600701')")
        import os
        if os.environ.get("ASTOCK_CAPTURE_FIXTURE"):
            location=ROOT/"docs/reports/v180"
            location.mkdir(exist_ok=True)
            page.screenshot(path=str(location/"chart-fixture.png"))
            page.locator("#nav-operations").click()
            page.wait_for_function("document.getElementById('dailyExplanation').innerText.includes('分钟')")
            page.screenshot(path=str(location/"operations-fixture.png"))
            page.locator("#nav-chart").click()
            page.evaluate("openStockChart('600701')")
            page.wait_for_function("state.currentDetail?.code==='600701'")
        page.locator("#calcHardStop").fill("9.45")
        page.wait_for_timeout(750)
        assert (
            db.list_trades()[0]["hard_stop"] == 9.38
            and db.list_watchlist()[0]["hard_stop_price"] == 9.25
        )
        page.locator("#updatePosition").click()
        page.wait_for_function("state.selectedTrade?.hard_stop===9.45")
        assert (
            db.list_trades()[0]["hard_stop"] == 9.45
            and db.list_watchlist()[0]["hard_stop_price"] == 9.25
        )
        print("five views, isolated trial and explicit ID-based risk edit OK")
        page.locator("#nav-settings").click()
        page.wait_for_timeout(300)
        page.locator("#s_dingtalk_webhook").fill(
            "https://oapi.dingtalk.com/robot/send?access_token=FAKE"
        )
        page.evaluate("testSingleNotify('dingtalk')")
        assert (
            sends.call_count == 1
            and sends.call_args.kwargs["only_channel"] == "dingtalk"
        )
        assert not db.get_settings()["notify"]["dingtalk_webhook"]
        assert not errors, errors
        assert not [r for r in responses if r[1] >= 500], responses
        print(
            "first install, recovery gate, test-without-saving OK; page errors:", errors
        )
        browser.close()


if __name__ == "__main__":
    run()
