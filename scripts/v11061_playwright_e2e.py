"""v1.10.6.1 Playwright Desktop (1440x900) + Mobile (390x844) E2E Verification."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tests import test_v172_regression as _base  # noqa: F401
import app as main_app
from backend import alert_policy, db, eastern_lab as elab, eastern_scheduler as esched, v1_research_chain as v1r

OUT_DIR = REPO / "docs" / "reports" / "v11061" / "screenshots"
REPORT_PATH = REPO / "docs" / "reports" / "v11061" / "e2e_playwright_report.json"
ARTIFACT_DIR = Path("/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/dda571e6-641e-4821-94e7-61fdc78ac51f")
PORT = 8797
BASE_URL = f"http://127.0.0.1:{PORT}"


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = tempfile.TemporaryDirectory()
    orig_db = db.DB_PATH
    db.DB_PATH = str(Path(tmp_dir.name) / "e2e_v11061.db")
    db.init_db()
    with db.get_conn() as _c:
        db_id = db.identity(_c)
        main_app.store.data["id"] = db_id
    main_app.store.active = True
    v1r.ensure_state_schema()
    alert_policy.ensure_schema()
    elab.ensure_lab_schema()
    esched.stop_scheduler()

    cfg = uvicorn.Config(main_app.app, host="127.0.0.1", port=PORT, log_level="warning")
    srv = uvicorn.Server(cfg)
    srv.install_signal_handlers = lambda: None
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()

    page_errors: list[str] = []
    console_errors: list[str] = []
    checks: dict[str, bool] = {}
    screenshots: list[str] = []
    try:
        t0 = time.monotonic()
        while not getattr(srv, "started", False):
            if time.monotonic() - t0 > 20.0:
                raise RuntimeError("Server did not become ready in time")
            time.sleep(0.1)
        db.DB_PATH = str(Path(tmp_dir.name) / "e2e_v11061.db")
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
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector('[data-page="eastern"]', timeout=15000)
            page.wait_for_timeout(1000)
            checks["title_has_v11061"] = "1.10.6.1" in page.title()

            # Navigate to Eastern Quant Lab
            page.click('[data-page="eastern"]')
            page.wait_for_selector("#btnElabRun", timeout=15000)
            page.wait_for_timeout(800)
            banner_txt = page.locator("#easternLabRoot").inner_text()
            checks["banner_has_v11061_and_sha"] = ("v1.10.6.1" in banner_txt) and ("3450860ce513" in banner_txt)

            # 1. Run prediction on sh000001
            page.click("#btnElabRun")
            page.wait_for_timeout(1200)
            body_txt = page.locator("#easternLabBody").inner_text()
            checks["comprehensive_7models_rendered"] = ("E0～E6" in body_txt) and ("盘中" in body_txt)

            # 2. Tab 4: Full-day curve vs intraday 5/15/30/60m rolling separation
            page.click('[data-elab-tab="intraday_hl"]')
            page.wait_for_timeout(600)
            t4_txt = page.locator("#easternLabBody").inner_text()
            checks["tab4_separates_fullday_and_rolling"] = ("盘前全天走势参考曲线" in t4_txt) and ("5 / 15 / 30 / 60 分钟真实滚动预测" in t4_txt)

            # 3. Tab 10: Scheduler control panel + 5 scope checkboxes
            page.click('[data-elab-tab="pool"]')
            page.wait_for_timeout(600)
            checks["tab10_scheduler_buttons"] = (
                page.locator("#btnElabSchedStart").count() == 1
                and page.locator("#btnElabSchedPause").count() == 1
                and page.locator("#btnElabSchedStop").count() == 1
                and page.locator("#btnElabSchedTick").count() == 1
            )
            page.click("#btnElabSchedStart")
            page.wait_for_timeout(600)
            page.click("#btnElabSchedPause")
            page.wait_for_timeout(600)
            page.click("#btnElabSchedStop")
            page.wait_for_timeout(600)
            p1 = OUT_DIR / "01_v11061_scheduler_and_pool.png"
            page.screenshot(path=str(p1), full_page=False)
            screenshots.append(str(p1.relative_to(REPO)))

            # 4. Tab 11: Dual-control parity backtest + standalone index backtest
            page.click('[data-elab-tab="backtest"]')
            page.wait_for_timeout(600)
            t11_txt = page.locator("#easternLabBody").inner_text()
            checks["tab11_dual_holm_and_index_backtest"] = (
                ("相对E5 Skill" in t11_txt)
                and ("相对E1日历 Skill" in t11_txt)
                and ("独立大盘指数日线方向回测" in t11_txt)
                and ("数据完整性审计" in t11_txt)
            )
            p2 = OUT_DIR / "02_v11061_parity_and_index_backtest.png"
            page.screenshot(path=str(p2), full_page=False)
            screenshots.append(str(p2.relative_to(REPO)))

            # 5. Tab 12: Multi-dimensional forward leaderboard (8 filters)
            page.click('[data-elab-tab="forward"]')
            page.wait_for_timeout(700)
            checks["tab12_multidim_filters"] = (
                page.locator("#elabLbTask").count() == 1
                and page.locator("#elabLbHorizon").count() == 1
                and page.locator("#elabLbSession").count() == 1
                and page.locator("#elabLbPriceTier").count() == 1
                and page.locator("#elabLbRegime").count() == 1
                and page.locator("#elabLbAb").count() == 1
            )
            page.select_option("#elabLbHorizon", "T+1")
            page.wait_for_timeout(600)
            p3 = OUT_DIR / "03_v11061_multidim_leaderboard.png"
            page.screenshot(path=str(p3), full_page=False)
            screenshots.append(str(p3.relative_to(REPO)))

            # 6. Tab 13: 19-task full audit matrix
            page.click('[data-elab-tab="competition"]')
            page.wait_for_timeout(600)
            checks["tab13_19_tasks_matrix"] = page.locator("#easternLabBody table").nth(1).locator("tbody tr").count() == 19

            # 7. Tab 14: Settings + Lab DB hot backup button
            page.click('[data-elab-tab="settings"]')
            page.wait_for_timeout(600)
            checks["tab14_backup_btn"] = page.locator("#btnElabBackup").count() == 1
            page.click("#btnElabBackup")
            page.wait_for_timeout(800)
            checks["tab14_backup_succeeded_ui"] = "最近热备份" in page.locator("#easternLabBody").inner_text()

            # 8. Mobile viewport (390x844)
            m_ctx = browser.new_context(viewport={"width": 390, "height": 844})
            m_page = m_ctx.new_page()
            m_page.on("pageerror", lambda err: page_errors.append(f"[mobile] {err}"))
            m_page.goto(BASE_URL, wait_until="domcontentloaded", timeout=20000)
            m_page.wait_for_selector('[data-page="eastern"]', timeout=15000)
            m_page.click('[data-page="eastern"]')
            m_page.wait_for_selector("#btnElabRun", timeout=15000)
            m_page.wait_for_timeout(800)
            checks["mobile_v11061_loaded"] = "1.10.6.1" in m_page.title() and "v1.10.6.1" in m_page.locator("#easternLabRoot").inner_text()
            p4 = OUT_DIR / "04_v11061_mobile_390x844.png"
            m_page.screenshot(path=str(p4), full_page=False)
            screenshots.append(str(p4.relative_to(REPO)))

            browser.close()
    finally:
        esched.stop_scheduler()
        srv.should_exit = True
        th.join(timeout=5)
        db.DB_PATH = orig_db
        tmp_dir.cleanup()

    if ARTIFACT_DIR.exists():
        for name in ("01_v11061_scheduler_and_pool.png", "02_v11061_parity_and_index_backtest.png", "03_v11061_multidim_leaderboard.png", "04_v11061_mobile_390x844.png"):
            src = OUT_DIR / name
            if src.exists():
                shutil.copy2(src, ARTIFACT_DIR / name)

    report = {
        "ok": all(checks.values()) and len(page_errors) == 0,
        "checks": checks,
        "page_errors": page_errors,
        "console_errors": console_errors[:10],
        "screenshots": screenshots,
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
