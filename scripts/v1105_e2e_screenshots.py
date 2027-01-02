"""v1.10.5 §12.1 Playwright E2E & multi-viewport screenshot verification."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tests import test_v172_regression as _base  # noqa: F401
import app as main_app
from backend import alert_policy, db, v1_research_chain as v1r

OUT_DIR = REPO / "docs" / "reports" / "v1105" / "screenshots"
REPORT_PATH = REPO / "docs" / "reports" / "v1105" / "e2e_playwright_report.json"
ARTIFACT_DIR = Path("/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/852e1a3d-7e51-4aa6-b6e3-44a285e9077f")
PORT = 8799
BASE_URL = f"http://127.0.0.1:{PORT}"


import socket


def _wait_ready(timeout_sec: float = 15.0) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_sec:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=1.0):
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("Server did not become ready in time")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = tempfile.TemporaryDirectory()
    orig_db = db.DB_PATH
    db.DB_PATH = str(Path(tmp_dir.name) / "e2e_v1105.db")
    db.init_db()
    with db.get_conn() as _c:
        db_id = db.identity(_c)
        main_app.store.data["id"] = db_id
    main_app.store.active = True
    v1r.ensure_state_schema()
    alert_policy.ensure_schema()

    cfg = uvicorn.Config(main_app.app, host="127.0.0.1", port=PORT, log_level="warning")
    srv = uvicorn.Server(cfg)
    srv.install_signal_handlers = lambda: None
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()

    page_errors: list[str] = []
    checks: dict[str, bool] = {}
    screenshots: list[str] = []
    try:
        t0 = time.monotonic()
        while not getattr(srv, "started", False):
            if time.monotonic() - t0 > 20.0:
                raise RuntimeError("Server did not become ready in time")
            time.sleep(0.1)
        db.DB_PATH = str(Path(tmp_dir.name) / "e2e_v1105.db")
        main_app.store.data["id"] = db_id
        main_app.store.verify = lambda: None
        main_app.store.active = True
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path="/usr/bin/google-chrome",
                headless=True,
                args=["--no-sandbox", "--no-proxy-server"],
            )
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector("#nav-settings", timeout=15000)
            page.wait_for_timeout(1200)
            checks["title_has_v1105"] = "1.10.5" in page.title()

            # 1. Settings page: Monitor Templates + P0-P4 Policy Table + Prep Schedule
            page.click("#nav-settings")
            page.wait_for_timeout(1200)
            checks["settings_monitor_templates_rendered"] = page.locator("#btnSaveV1105Mt").count() == 1
            checks["settings_p0_p4_table_rendered"] = page.locator("#v1105AlertPolicyBox tbody tr").count() >= 15
            checks["settings_prep_schedule_rendered"] = page.locator("#btnSavePrepSched").count() == 1
            page.locator('[data-qmode="selected"]').click()
            page.wait_for_timeout(700)
            p1 = OUT_DIR / "01_settings_p0_p4_templates.png"
            page.locator("#v1105AlertPolicyBox").scroll_into_view_if_needed()
            page.screenshot(path=str(p1), full_page=False)
            screenshots.append(str(p1.relative_to(REPO)))

            # 2. Operations / Health page: Why-no-alert + Premarket 8-item check + Alert Review
            page.click('[data-page="operations"]')
            page.wait_for_timeout(1200)
            checks["ops_why_no_alert_rendered"] = page.locator("#v1105WhyNoAlertBox li").count() >= 1
            checks["ops_premarket_8_items"] = page.locator("#v1105PremarketReadyBox tbody tr").count() == 8
            checks["ops_alert_review_rendered"] = "v1.10.5-alert-review-1" in (page.locator("#v1105AlertReviewBox").inner_text() or "")
            p2 = OUT_DIR / "02_operations_health_readiness.png"
            page.locator("#v1105HealthDiagCard").scroll_into_view_if_needed()
            page.screenshot(path=str(p2), full_page=False)
            screenshots.append(str(p2.relative_to(REPO)))

            # 3. Chart page: Unified One-Click Calculator Fill + Multi-Scenario Table
            page.click('[data-page="chart"]')
            page.wait_for_timeout(1200)
            page.evaluate("window.v1105FillCalculator('600519', {entry_source: 'e2e_test', force_fill: true})")
            page.wait_for_timeout(1800)
            checks["calc_oneclick_rendered"] = page.locator("#v1105CalcPlanBox table tbody tr").count() >= 4
            p3 = OUT_DIR / "03_chart_oneclick_calculator.png"
            page.locator("#btnV1105FillPlan").scroll_into_view_if_needed()
            page.screenshot(path=str(p3), full_page=False)
            screenshots.append(str(p3.relative_to(REPO)))

            # 4. Mobile viewport (390x844)
            m_ctx = browser.new_context(viewport={"width": 390, "height": 844})
            m_page = m_ctx.new_page()
            m_page.on("pageerror", lambda err: page_errors.append(f"[mobile] {err}"))
            m_page.goto(BASE_URL, wait_until="domcontentloaded", timeout=20000)
            m_page.wait_for_timeout(1200)
            p4 = OUT_DIR / "04_mobile_viewport_390x844.png"
            m_page.screenshot(path=str(p4), full_page=False)
            screenshots.append(str(p4.relative_to(REPO)))
            checks["mobile_viewport_loaded"] = "1.10.5" in m_page.title()

            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=5)
        db.DB_PATH = orig_db
        tmp_dir.cleanup()

    if ARTIFACT_DIR.exists():
        for name in ("01_settings_p0_p4_templates.png", "02_operations_health_readiness.png", "03_chart_oneclick_calculator.png"):
            src = OUT_DIR / name
            if src.exists():
                shutil.copy2(src, ARTIFACT_DIR / f"v1105_{name}")

    report = {
        "ok": all(checks.values()) and len(page_errors) == 0,
        "checks": checks,
        "page_errors": page_errors,
        "screenshots": screenshots,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
