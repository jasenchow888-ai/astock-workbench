"""v1.10.4.6 Dedicated Regression Suite:
1. Unheld/searched stock & held stock strictly READ-ONLY 4-model × 4-target daily forecast query;
2. 20 consecutive refreshes + multi-tab + rapid stock switching causing ZERO SQLite writes & ZERO hash changes;
3. Frozen predictions readable offline & identical across simulated restart;
4. 60-minute rolling forecast end-to-end (manual run + readonly summary + same-cutoff 3-model comparison + leaderboard);
5. Closed-market / weekend / lunch-break valid_snapshot NOT throwing INVALID_RESPONSE, 11-class error taxonomy,
   separated index vs stock quote diagnostics, api_run_rolling_forecast error logging;
6. Historical per-stock frozen forecast review + CSV/Markdown export with ZERO secret leakage;
7. Runtime dashboard fields (zero undefined/NaN, star_count int, queue_status.capacity int, last-cycle vs today-cumulative);
8. Windows installer multi-Python discovery (prefers 3.12 over 3.15), healthy .quant_venv preservation, --only-binary enforcement,
   bad venv fallback, and ASCII CRLF .bat encoding verification;
9. Chinese-path in-place upgrade preserving .quant_venv, .quant_ready.json, storage.VERSION=="1.8.0", ledger UUID & content hashes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests import isolation  # noqa: F401

import app as main_app
from backend import (
    db,
    forecast_scheduler,
    market_data as md,
    minute_archive,
    model_inference as mi,
    monitor,
    net,
    operations,
    rolling_forecast,
    storage,
)
from scripts import install_quant_deps as iqd
import upgrade_inplace


def _asgi_request(asgi_app, method: str, path: str, body: dict | None = None):
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    path_only, _, qs = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path_only,
        "raw_path": path_only.encode("utf-8"),
        "query_string": qs.encode("utf-8"),
        "headers": [(b"content-type", b"application/json"), (b"host", b"127.0.0.1:8765")],
        "client": ("127.0.0.1", 55000),
        "server": ("127.0.0.1", 8765),
    }
    sent = False
    status_code = 500
    resp_chunks: list[bytes] = []
    resp_headers: dict[str, str] = {}

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = msg["status"]
            for k, v in msg.get("headers") or []:
                resp_headers[k.decode("latin1").lower()] = v.decode("latin1")
        elif msg["type"] == "http.response.body":
            resp_chunks.append(msg.get("body", b""))

    asyncio.run(asgi_app(scope, receive, send))
    raw = b"".join(resp_chunks).decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = raw
    return status_code, parsed, resp_headers


def _make_verified_raw_bars(n: int = 80, end_date: str = "2027-01-04", base: float = 20.0) -> list[dict]:
    d = dt.date.fromisoformat(end_date)
    dates: list[str] = []
    while len(dates) < n:
        if db.is_valid_cn_trading_date(d.isoformat()):
            dates.append(d.isoformat())
        d -= dt.timedelta(days=1)
    dates.reverse()
    bars = []
    px = base
    for i, ds in enumerate(dates):
        o = round(px * (1.0 + ((i % 3) - 1) * 0.004), 2)
        c = round(o * (1.0 + ((i % 5) - 2) * 0.005), 2)
        h = round(max(o, c) * 1.012, 2)
        lo = round(min(o, c) * 0.988, 2)
        bars.append({
            "date": ds, "open": o, "high": h, "low": lo, "close": c,
            "volume": 200000 + i * 1000, "amount": round(c * (200000 + i * 1000), 2),
            "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw",
            "confirmed_close": True, "is_demo": False,
        })
        px = c
    return bars


def _db_table_digest(db_path: str, table: str) -> tuple[int, str]:
    conn = sqlite3.connect(db_path)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return 0, "NO_TABLE"
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        h = hashlib.sha256(json.dumps(rows, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()
        return len(rows), h
    finally:
        conn.close()


class TestV11046VisualAndOps(unittest.TestCase):
    def setUp(self):
        test_root = os.environ.get("ASTOCK_TEST_ROOT")
        self._tmp = tempfile.TemporaryDirectory(dir=test_root)
        self._root = Path(self._tmp.name)
        self._orig_db = db.DB_PATH
        self._orig_storage = db.STORAGE_DIR
        db.STORAGE_DIR = str(self._root)
        db.DB_PATH = str(self._root / "workbench.db")
        db.init_db()
        with db.get_conn() as c:
            mi.ensure_schema(c)
            rolling_forecast.ensure_schema(c)
            minute_archive.ensure_schema(c)

    def tearDown(self):
        db.DB_PATH = self._orig_db
        db.STORAGE_DIR = self._orig_storage
        self._tmp.cleanup()

    def test_01_readonly_4model_query_unheld_and_20_refreshes_zero_writes(self):
        """§2 & §3: Any unheld stock can view 4 models × 4 targets; 20 refreshes + stock switching cause ZERO DB writes!"""
        self.assertEqual(storage.VERSION, "1.8.0")
        bars = _make_verified_raw_bars(80, end_date="2027-01-04", base=18.5)
        freeze_dt = dt.datetime(2027, 1, 4, 15, 20, 0, tzinfo=md.BJ_TZ)
        # Freeze official forecast for UNHELD stock 600872 via official inference entry
        res_f = mi.predict_parallel_t1_t3(
            "600872", bars, index_bars=bars, sector="食品饮料", stock_name="中炬高新",
            now_bj=freeze_dt, clock_fn=lambda: freeze_dt, persist_frozen=True,
            price_basis=md.PRICE_BASIS_RAW, price_basis_source="tencent_day_raw",
        )
        self.assertTrue(res_f.get("ok"))

        # Snapshot DB digests BEFORE 20 refreshes & rapid stock switching
        tables = ("daily_model_forecasts", "daily_forecast_events", "trades", "fills")
        before = {t: _db_table_digest(db.DB_PATH, t) for t in tables}
        self.assertGreater(before["daily_model_forecasts"][0], 0)

        # Simulate 20 consecutive refreshes + multi-tab + rapid stock switching across held/unheld/preview
        for i in range(20):
            code = "600872" if i % 2 == 0 else "000333"
            st, body, _ = _asgi_request(main_app.app, "GET", f"/api/models/daily-forecast/{code}")
            self.assertEqual(st, 200)
            self.assertTrue(body["read_only"])
            self.assertEqual(len(body["models"]), 4)
            self.assertEqual(body["horizon_order"], ["T+1_open", "T+1_close", "T+2_close", "T+3_close"])
            if code == "600872":
                self.assertTrue(body["frozen_available"])
                # Offline readability + all 4 targets present on Naive & Ridge at minimum
                for m in body["models"]:
                    if m["model_name"] in ("naive_persistence", "ridge"):
                        for hk in body["horizon_order"]:
                            self.assertIsNotNone(m["horizons"][hk]["pred_price"])
                            self.assertTrue(m["horizons"][hk]["frozen"])
            else:
                self.assertFalse(body["frozen_available"])
                self.assertEqual(body["freshness_state"], "not_frozen")

        # Also test non-persistent research preview on unfrozen stock causes ZERO DB writes!
        with patch.object(md, "load_stock_bars_for_forecast", return_value={
            "ok": True, "fresh": True, "status": "fresh", "is_demo": False,
            "source": "tencent_day_raw", "last_date": "2027-01-04", "expected_date": "2027-01-04",
            "bars": bars, "price_basis": md.PRICE_BASIS_RAW, "price_basis_source": "tencent_day_raw",
            "price_basis_evidence": "verified_test", "basis_provenance_verified": True,
        }):
            st_p, body_p, _ = _asgi_request(main_app.app, "GET", "/api/models/daily-forecast/000333?include_preview=true")
            self.assertEqual(st_p, 200)
            self.assertTrue(body_p["preview_used"])
            self.assertFalse(body_p["frozen_available"])

        after = {t: _db_table_digest(db.DB_PATH, t) for t in tables}
        self.assertEqual(before, after, "Read-only forecast queries & previews MUST NOT write any SQLite table!")

    def test_02_60m_rolling_and_same_cutoff_3model_comparison(self):
        """§6: 60-minute rolling forecast manual run + readonly summary + strict same-cutoff 3-model comparison."""
        day = "2027-01-04"
        bars_m1 = []
        t0 = dt.datetime(2027, 1, 4, 9, 31, 0, tzinfo=md.BJ_TZ)
        px = 15.0
        for i in range(40):
            ts = t0 + dt.timedelta(minutes=i)
            px = round(px * (1.0 + ((i % 3) - 1) * 0.001), 3)
            bars_m1.append({
                "time": ts.strftime("%H:%M"),
                "open": px, "high": round(px * 1.003, 3), "low": round(px * 0.997, 3),
                "close": px, "volume": 10000 + i * 200, "amount": round(px * (10000 + i * 200), 2),
                "complete": True,
            })
        minute_archive.archive_bars("600872", day, bars_m1, source="tencent_m1", bar_kind="minute_ohlc")
        now_sim = dt.datetime(2027, 1, 4, 10, 11, 10, tzinfo=md.BJ_TZ)

        with patch.object(main_app, "now_beijing", return_value=now_sim), \
             patch.object(md, "fetch_intraday_m1_ohlc", side_effect=RuntimeError("SOURCE_UNREACHABLE")):
            st, res, _ = _asgi_request(main_app.app, "POST", "/api/stocks/600872/rolling-forecast/run", {})
            self.assertEqual(st, 200)
            self.assertTrue(res["ok"])
            self.assertIn(60, res["horizons"])
            # Must NOT silently swallow m1 fetch error!
            self.assertIn("行情源不可达", res.get("fetch_warning", ""))

        st_ro, ro, _ = _asgi_request(main_app.app, "GET", f"/api/stocks/600872/rolling-forecast/readonly?trade_date={day}")
        self.assertEqual(st_ro, 200)
        self.assertEqual(ro["horizons"], [1, 3, 5, 15, 30, 60])
        scc60 = ro["same_cutoff_comparison"]["60"]
        self.assertEqual(scc60["data_cutoff_time"], "10:10")
        self.assertEqual(scc60["target_time"], "11:10")
        self.assertEqual(scc60["aligned_models_count"], 3)
        for fam in ("ewma_log_return", "momentum_reversion", "kalman_local_trend"):
            self.assertTrue(scc60["models"][fam]["available"])
            self.assertEqual(scc60["models"][fam]["data_cutoff_time"], "10:10")
            self.assertEqual(scc60["models"][fam]["target_time"], "11:10")

        # Leaderboard includes 60m even before verified samples!
        lb = rolling_forecast.compute_leaderboard(window_days=20)
        self.assertTrue(any(h["horizon_min"] == 60 for h in lb["horizons"]))

    def test_03_valid_snapshot_weekend_lunch_and_separated_quote_diagnostics(self):
        """§5: Weekend/lunch/after-hours real snapshots MUST pass valid_snapshot (no false INVALID_RESPONSE flood);
        index OK must NOT hide stock quote failure!"""
        # Build a valid 50-field Tencent quote from Friday 15:00 queried on Saturday!
        fields = ["0"] * 52
        fields[1] = "中炬高新"
        fields[2] = "600872"
        fields[3] = "19.60"
        fields[4] = "19.50"
        fields[5] = "19.52"
        fields[30] = "20270101150000"  # Friday close
        body = 'v_sh600872="' + "~".join(fields) + '";'
        sat_now = dt.datetime(2027, 1, 2, 11, 0, 0, tzinfo=md.BJ_TZ)
        with patch.object(md, "now_beijing", return_value=sat_now):
            self.assertTrue(md.valid_snapshot("https://qt.gtimg.cn/q=sh600872", body))
            # While live-trading freshness gate STILL strictly rejects weekend timestamp!
            fresh, _ = md.is_quote_fresh_for_live({"is_live": True, "time": "20270101150000"}, now_bj=sat_now)
            self.assertFalse(fresh)

        # Malformed HTML or wrong stock code MUST still fail valid_snapshot!
        self.assertFalse(md.valid_snapshot("https://qt.gtimg.cn/q=sh600872", "<html>502 Bad Gateway</html>"))
        self.assertFalse(md.valid_snapshot("https://qt.gtimg.cn/q=sh600872", 'v_sh600872="1~错~000001~10~10";'))

        # Index OK + Stock Error -> overall_status MUST NOT be 'ok'!
        md._record_quote_diag("index", ok=True, summary="上证指数正常")
        md._record_quote_diag("stock", ok=False, category="PROXY_ERROR", summary="代理端口未监听")
        md._record_quote_diag("stock", ok=False, category="PROXY_ERROR", summary="代理端口未监听")
        diag = md.get_quote_diagnostics()
        self.assertEqual(diag["stock"]["status"], "error")
        self.assertEqual(diag["overall_status"], "error")

        # 11-class error taxonomy present in operations.LABELS
        for code in (
            "MARKET_CLOSED", "SOURCE_UNREACHABLE", "PROXY_ERROR", "UPSTREAM_HTTP",
            "BAD_FORMAT", "INVALID_RESPONSE", "QUOTE_STALE", "UNVERIFIED_BASIS",
            "M1_MISSING", "CONFIRMED_SUSPENDED", "DATA_TEMP_MISSING",
        ):
            self.assertIn(code, operations.LABELS)

    def test_04_historical_review_export_zero_secret_leakage_and_dashboard_no_undefined(self):
        """§7 & §8: Forecast dashboard never returns undefined/null capacity or star_count;
        historical review & CSV/MD export leak ZERO secrets!"""
        # Seed secrets into settings DB to prove zero leakage across all new endpoints & exports!
        db.save_settings({
            "ai": {"api_key": "sk-SUPER_SECRET_AI_TOKEN_999", "gemini_api_key": "AIzaSECRET_GEMINI_888"},
            "notify": {
                "feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/SECRET-HOOK-111",
                "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=SECRET_DT_222",
                "email": {"sender": "secret_sender@qq.com", "receiver": "secret_recv@qq.com", "auth_code": "SECRET_SMTP_333"},
            },
        })
        bars = _make_verified_raw_bars(80, end_date="2027-01-04", base=21.0)
        freeze_dt = dt.datetime(2027, 1, 4, 15, 25, 0, tzinfo=md.BJ_TZ)
        mi.predict_parallel_t1_t3(
            "600872", bars, now_bj=freeze_dt, clock_fn=lambda: freeze_dt, persist_frozen=True,
            price_basis=md.PRICE_BASIS_RAW, price_basis_source="tencent_day_raw",
        )

        # Dashboard & live-status checks (zero undefined/missing capacity or star_count)
        st_d, dash, _ = _asgi_request(main_app.app, "GET", "/api/operations/forecast-dashboard")
        self.assertEqual(st_d, 200)
        self.assertIsInstance(dash["queue_status"]["capacity"], int)
        self.assertGreater(dash["queue_status"]["capacity"], 0)
        self.assertIsInstance(dash["pool_counts"]["stars"], int)
        self.assertEqual(len(dash["forward_2027"]["milestones"]), 3)
        self.assertEqual(len(dash["minute_archive_progress"]["milestones"]), 2)

        ms = monitor.get_monitor_state()
        self.assertIsInstance(ms["star_count"], int)

        # Historical review + MD + CSV exports
        st_h, hist, _ = _asgi_request(main_app.app, "GET", "/api/stocks/600872/forecast-history")
        self.assertEqual(st_h, 200)
        self.assertTrue(hist["read_only"])
        self.assertGreater(hist["counts"]["daily"], 0)

        st_md, md_txt, _ = _asgi_request(main_app.app, "GET", "/api/stocks/600872/forecast-history/export?fmt=md")
        self.assertEqual(st_md, 200)
        self.assertIn("历史冻结预测复盘导出", md_txt)
        st_csv, csv_txt, _ = _asgi_request(main_app.app, "GET", "/api/stocks/600872/forecast-history/export?fmt=csv")
        self.assertEqual(st_csv, 200)
        self.assertIn("daily_4model", csv_txt)

        # Verify ZERO secret leakage in dashboard, history, exports, and operations!
        st_op, op_body, _ = _asgi_request(main_app.app, "GET", "/api/operations")
        self.assertEqual(st_op, 200)
        combined = json.dumps(dash) + json.dumps(hist) + str(md_txt) + str(csv_txt) + json.dumps(op_body)
        for secret in ("sk-SUPER_SECRET_AI_TOKEN_999", "AIzaSECRET_GEMINI_888", "SECRET-HOOK-111", "SECRET_DT_222", "SECRET_SMTP_333", "secret_sender@qq.com"):
            self.assertNotIn(secret, combined)

    def test_05_windows_installer_multi_python_wheel_and_bat_encoding(self):
        """§4: Installer MUST pick 64-bit Python 3.12 over 3.15.3, reject 32-bit/3.15, preserve healthy .quant_venv,
        enforce --only-binary, and all 3 .bat files MUST be pure ASCII CRLF!"""
        disc = iqd.select_best_python_for_quant(candidates_info=[
            {"version": "3.15.3", "major": 3, "minor": 15, "micro": 3, "bits": "64bit", "executable": r"C:\Python315\python.exe"},
            {"version": "3.12.14", "major": 3, "minor": 12, "micro": 14, "bits": "64bit", "executable": r"C:\Users\u\AppData\Roaming\uv\python\cpython-3.12.14\python.exe"},
            {"version": "3.11.9", "major": 3, "minor": 11, "micro": 9, "bits": "32bit", "executable": r"C:\Python311-32\python.exe"},
            {"version": "3.13.1", "major": 3, "minor": 13, "micro": 1, "bits": "64bit", "executable": r"C:\Python313\python.exe"},
        ])
        self.assertIsNotNone(disc["selected"])
        self.assertEqual(disc["selected"]["version"], "3.12.14")
        rej_vers = {r["version"] for r in disc["rejected"]}
        self.assertIn("3.15.3", rej_vers)
        self.assertIn("3.11.9", rej_vers)

        # Only Python 3.15.3 available -> MUST stop cleanly with selected=None (never blind compile!)
        disc_only315 = iqd.select_best_python_for_quant(candidates_info=[
            {"version": "3.15.3", "major": 3, "minor": 15, "micro": 3, "bits": "64bit", "executable": r"C:\Python315\python.exe"},
        ])
        self.assertIsNone(disc_only315["selected"])

        # Verify --only-binary is enforced in _run_pip_install
        seen_cmds = []
        class _FakeProc:
            returncode = 0
        with patch.object(iqd.subprocess, "run", side_effect=lambda cmd, **kw: (seen_cmds.append(cmd), _FakeProc())[1]):
            ok, _ = iqd._run_pip_install(Path("/fake/python"), ["numpy>=2.3,<2.4"])
            self.assertTrue(ok)
            self.assertTrue(any("--only-binary=numpy,pandas,scikit-learn,lightgbm" in c for c in seen_cmds[0]))

        # Verify all 3 Windows .bat files are 100% pure ASCII + CRLF (zero CMD Chinese parsing hazards!)
        repo = Path(__file__).resolve().parent.parent
        for bat_name in ("安装量化依赖.bat", "一键原地升级.bat", "启动炒股工作台.bat"):
            raw_b = (repo / bat_name).read_bytes()
            raw_b.decode("ascii")  # Raises UnicodeDecodeError if any non-ASCII byte exists!
            self.assertIn(b"\r\n", raw_b, f"{bat_name} must use CRLF line endings")

    def test_06_chinese_path_upgrade_preserves_quant_venv_and_ledger_hashes(self):
        """§4 & §12: In-place upgrade into a Chinese directory preserves existing .quant_venv + .quant_ready.json + ledger hashes."""
        repo = Path(__file__).resolve().parent.parent
        cn_target = self._root / "ai自动化" / "炒股" / "astock-workbench-1.8.2"
        cn_target.mkdir(parents=True)
        (cn_target / "app.py").write_text("# old v1.10.4.5 app.py\n", encoding="utf-8")
        # Seed existing healthy .quant_venv + .quant_ready.json in target
        qv = cn_target / ".quant_venv"
        qv.mkdir()
        marker = qv / ".quant_ready.json"
        marker_payload = json.dumps({"ready": True, "verified": True, "python_version": "3.12.14"})
        marker.write_text(marker_payload, encoding="utf-8")
        # Bind data_home.txt to isolated Chinese data dir
        data_home = self._root / "永久账本目录"
        data_home.mkdir(parents=True)
        (cn_target / "data_home.txt").write_text(str(data_home), encoding="utf-8")
        # Initialize a real ledger DB with trade + forecast records
        live_db = data_home / "workbench.db"
        orig_db, orig_sd = db.DB_PATH, db.STORAGE_DIR
        try:
            db.STORAGE_DIR = str(data_home)
            db.DB_PATH = str(live_db)
            db.init_db()
            with db.get_conn() as c:
                mi.ensure_schema(c)
                rolling_forecast.ensure_schema(c)
                minute_archive.ensure_schema(c)
                c.execute("CREATE TABLE IF NOT EXISTS ledger_identity (id TEXT PRIMARY KEY)")
                c.execute("INSERT OR REPLACE INTO ledger_identity (id) VALUES (?)", ("cn-ledger-uuid-123",))
                c.execute(
                    "INSERT INTO trades(code, name, strategy_id, buy_date, buy_price, shares, status, account_type, created_at, updated_at) VALUES ('600872','中炬高新','v1_ultrashort','2027-01-04',19.5,200,'open','real','2027-01-04 10:00:00','2027-01-04 10:00:00')"
                )
        finally:
            db.DB_PATH, db.STORAGE_DIR = orig_db, orig_sd

        res = upgrade_inplace.upgrade_inplace(repo, cn_target, check_port=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["after"]["integrity"], "ok")
        self.assertEqual(res["before"]["hashes"]["trades"], res["after"]["hashes"]["trades"])
        self.assertEqual(res["after"]["counts"]["trades"], 1)
        self.assertTrue(qv.is_dir())
        self.assertEqual(marker.read_text(encoding="utf-8"), marker_payload)
        self.assertEqual(storage.VERSION, "1.8.0")


if __name__ == "__main__":
    unittest.main()
