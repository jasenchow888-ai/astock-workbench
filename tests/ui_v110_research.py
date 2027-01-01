"""Loopback-only Chromium smoke test. Use --screenshot to save the isolated result view."""

import argparse
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse


def run(screenshot=None):
    with tempfile.TemporaryDirectory(prefix="astock-research-ui-") as work:
        root = Path(work)
        (root / ".isolated").touch()
        os.environ["ASTOCK_TEST_ROOT"] = str(root)

        def local_only(event, args):
            if (
                event == "socket.connect"
                and isinstance(args[1], tuple)
                and args[1][0] != "127.0.0.1"
            ):
                raise RuntimeError("UI test requires loopback")
            if event == "socket.getaddrinfo" and args[0] not in (
                "127.0.0.1",
                "localhost",
            ):
                raise RuntimeError("UI test requires local DNS")

        sys.addaudithook(local_only)
        import app
        import uvicorn
        from playwright.sync_api import expect, sync_playwright

        app.store.acquire()
        app.store.bind(fresh=True)
        app._on_startup()
        if not app.store.active:
            raise RuntimeError("isolated ledger not active")

        def ledger_snapshot():
            uri = (app.store.root / "workbench.db").as_uri() + "?mode=ro"
            with sqlite3.connect(uri, uri=True) as db:
                return list(db.iterdump())

        before = ledger_snapshot()
        listener = socket.create_server(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        server = uvicorn.Server(
            uvicorn.Config(app.app, lifespan="off", log_level="error")
        )
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started

        try:
            with sync_playwright() as playwright:
                import shutil
                browser = playwright.chromium.launch(
                    executable_path=os.environ.get("CHROMIUM_BIN")
                    or shutil.which("chromium")
                    or shutil.which("google-chrome"),
                    args=["--no-sandbox"],
                )
                page = browser.new_page(
                    viewport={"width": 1440, "height": 1050}, device_scale_factor=1
                )
                page.route(
                    "**/*",
                    lambda route: (
                        route.continue_()
                        if urlparse(route.request.url).netloc == f"127.0.0.1:{port}"
                        else route.abort()
                    ),
                )
                faults = []
                research_requests = []
                page.on("pageerror", lambda error: faults.append(str(error)))
                page.on(
                    "request",
                    lambda request: (
                        research_requests.append(request.method)
                        if "/api/quant-research/" in request.url
                        else None
                    ),
                )
                page.goto(origin)
                expect(page.locator(".brand-sub")).to_contain_text("v1.10.4")
                assert not research_requests, (
                    "report should only load after opening the research tab"
                )
                page.get_by_role("button", name="量化研究中心").click()
                expect(page.locator("#researchSource")).to_have_text("内置日线样本")
                expect(page.locator("#researchFacts")).to_contain_text("69,426")
                expect(page.locator("#researchRange")).to_contain_text(
                    "2025-07-01 至 2025-12-31"
                )
                expect(page.locator("#researchModels")).to_contain_text("0.0578")
                expect(page.locator("#researchComparison")).to_contain_text("44.66%")
                expect(page.locator("#researchReset")).to_be_hidden()
                if screenshot:
                    page.screenshot(
                        path=screenshot, full_page=True, animations="disabled"
                    )

                page.locator("#researchThreshold").select_option("0.05")
                expect(page.locator("#researchModels")).to_contain_text("≤ 0.05 元")
                expect(page.locator("#researchComparison")).to_contain_text("76.29%")
                page.locator("#researchTarget").select_option("close_3d")
                expect(page.locator("#researchModels")).to_contain_text("0.3053")
                page.locator("#researchStage").select_option("development")
                expect(page.locator("#researchModels tbody tr")).to_have_count(6)
                expect(page.locator("#researchRange")).to_contain_text("13 个前推窗口")
                page.locator("#researchHorizon").select_option("1")
                expect(page.locator("#researchEventsNote")).to_contain_text("115")

                expect(page.locator("#v1104ResearchCard")).to_contain_text("471")
                before_import_reqs = len(research_requests)
                assert before_import_reqs == 5, (
                    f"expected 5 initial research requests (3 v1.10 + 1 v1.10.4 summary + 1 v1.10.4.2 minute-protocol), got {before_import_reqs}"
                )
                files = app.RESEARCH_REPORT_DIR
                import_control = page.locator("#researchImport")
                import_control.set_input_files(files / "development.json")
                expect(page.locator("#researchSource")).to_have_text("本地研究结果")
                expect(page.locator("#researchStage")).to_have_value("development")
                expect(page.locator("#researchEventsNote")).to_contain_text(
                    "打开独立终测结果"
                )
                names = ["development.json", "final.json", "final-opened.json"]
                inputs = [files / name for name in names]
                import_control.set_input_files(inputs)
                expect(page.locator("#researchStage")).to_have_value("final")
                expect(page.locator("#researchModels")).to_contain_text("0.0578")
                assert len(research_requests) == before_import_reqs, (
                    "local import made a research API request"
                )

                receipt = json.loads(inputs[2].read_text())
                receipt["development_sha256"] = "0" * 64
                tampered = root / names[2]
                tampered.write_text(json.dumps(receipt), encoding="utf-8")
                import_control.set_input_files([*inputs[:2], tampered])
                expect(page.locator("#researchStatus")).to_contain_text("校验值不一致")
                expect(page.locator("#researchModels")).to_contain_text("0.0578")
                page.locator("#researchReset").click()
                expect(page.locator("#researchSource")).to_have_text("内置日线样本")
                expect(page.locator("#researchStatus")).to_have_text("")
                page.set_viewport_size({"width": 390, "height": 844})
                expect(page.get_by_role("button", name="量化研究中心")).to_be_visible()
                expect(page.locator("#researchResults")).to_be_visible()
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                )
                with page.expect_download() as downloaded:
                    page.get_by_role("link", name="下载内置验收报告").click()
                assert downloaded.value.suggested_filename == "v1.10.0-研究验收报告.md"
                assert research_requests == ["GET"] * 9, research_requests
                assert not faults, faults
                browser.close()

            assert ledger_snapshot() == before, (
                "the isolated ledger changed while viewing research"
            )
            print(
                "Research navigation, filters, real metrics, local import, receipt checks, mobile layout and ledger isolation passed"
            )
        finally:
            server.should_exit = True
            thread.join(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshot", type=Path)
    run(parser.parse_args().screenshot)
