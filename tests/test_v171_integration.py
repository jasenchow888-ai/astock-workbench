"""A股选股与盯盘工作台 v1.7.1 全链路集成回归测试（逐项覆盖 GPT v1.7.0 复核单 01–07 及第三节）

严格隔离：全部使用临时 SQLite、临时日线目录、模拟原始 HTTP 响应、模拟时钟与模拟通知通道；
绝不触碰真实 storage/、真实账本、凭据或发出真实外网请求。
"""
import asyncio
import csv
import datetime as dt
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests import isolation
import app as main_app
from backend import db, intraday_scanner, market_data, monitor, net, strategies


def _asgi_request(asgi_app, method: str, path: str, json_body: dict | None = None) -> tuple[int, dict]:
    """Zero-dependency real FastAPI ASGI request runner (exercises full routing, validation, and middleware)."""
    raw_body = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    headers = [(b"host", b"127.0.0.1:8765")]
    if json_body is not None:
        headers.append((b"content-type", b"application/json"))
    req_path, _, req_qs = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": req_path,
        "raw_path": req_path.encode("utf-8"),
        "query_string": req_qs.encode("utf-8"),
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8765),
    }
    sent_body = False
    status_code = 0
    chunks: list[bytes] = []

    async def _run():
        nonlocal sent_body, status_code
        done = asyncio.Event()

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    done.set()

        await asgi_app(scope, receive, send)

    asyncio.run(_run())
    body_bytes = b"".join(chunks)
    try:
        parsed = json.loads(body_bytes.decode("utf-8"))
    except Exception:
        parsed = {"raw": body_bytes.decode("utf-8", errors="ignore")}
    return status_code, parsed


def _make_trading_dates(end_date: dt.date, count: int) -> list[str]:
    out = []
    d = end_date
    while len(out) < count:
        if db.is_valid_cn_trading_date(d.isoformat()):
            out.append(d.isoformat())
        d -= dt.timedelta(days=1)
    out.reverse()
    return out


def _make_bars(
    dates: list[str],
    open_p: float = 8.30,
    high_p: float = 8.45,
    low_p: float = 8.05,
    close_p: float = 8.30,
    volume: float = 100000.0,
    amount: float = 120_000_000.0,
) -> list[dict]:
    return [
        {
            "date": ds,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "volume": volume,
            "amount": amount,
        }
        for ds in dates
    ]


def _write_kline_csv(path: str, bars: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "open", "high", "low", "close", "volume", "amount"])
        for b in bars:
            w.writerow([b["date"], b["open"], b["high"], b["low"], b["close"], b["volume"], b["amount"]])


def _build_qt_line(
    sym: str,
    name: str,
    code: str,
    price: float,
    prev_close: float,
    open_p: float,
    high_p: float,
    low_p: float,
    ask1: float,
    ts_str: str,
    vol_hand: float = 12000.0,
    amt_wan: float = 15000.0,
    turnover: float = 2.1,
    v_ratio: float = 0.85,
) -> str:
    parts = ["0"] * 52
    parts[0] = "1"
    parts[1] = name
    parts[2] = code
    parts[3] = f"{price:.2f}"
    parts[4] = f"{prev_close:.2f}"
    parts[5] = f"{open_p:.2f}"
    parts[6] = f"{vol_hand:.0f}"
    parts[9] = f"{price - 0.01:.2f}"
    parts[19] = f"{ask1:.2f}"
    parts[30] = ts_str
    parts[31] = f"{price - prev_close:.2f}"
    parts[32] = f"{((price / prev_close) - 1.0) * 100.0:.2f}" if prev_close > 0 else "0.00"
    parts[33] = f"{high_p:.2f}"
    parts[34] = f"{low_p:.2f}"
    parts[37] = f"{amt_wan:.2f}"
    parts[38] = f"{turnover:.2f}"
    parts[49] = f"{v_ratio:.2f}"
    return f'v_{sym}="{"~".join(parts)}";'


class IsolatedV171IntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="astock_v171_int_")
        self.storage_dir = os.path.join(self.tmpdir, "storage")
        self.data_dir = os.path.join(self.storage_dir, "data")
        os.makedirs(self.data_dir, exist_ok=True)

        self._orig = {
            "db_storage": db.STORAGE_DIR,
            "db_path": db.DB_PATH,
            "md_data": market_data.LOCAL_DATA_DIR,
            "md_idx": market_data.INDEX_CSV,
            "md_univ": market_data.UNIVERSE_CSV,
            "md_fund": market_data.FUNDAMENTALS_CSV,
            "md_float": market_data.FLOAT_SHARES_CSV,
        }
        db.STORAGE_DIR = self.storage_dir
        db.DB_PATH = os.path.join(self.storage_dir, "workbench.db")
        market_data.LOCAL_DATA_DIR = self.data_dir
        market_data.INDEX_CSV = os.path.join(self.storage_dir, "index_000001.csv")
        market_data.UNIVERSE_CSV = os.path.join(self.storage_dir, "universe.csv")
        market_data.FUNDAMENTALS_CSV = os.path.join(self.storage_dir, "fundamentals.csv")
        market_data.FLOAT_SHARES_CSV = os.path.join(self.storage_dir, "float_shares.csv")

        getattr(market_data, "_ONLINE_KLINE_CACHE", {}).clear()
        getattr(market_data, "_MEM_CACHE", {}).clear()
        monitor._RECENT_ALERT_KEYS.clear()
        monitor.MONITOR_STATE["holding_quote_fail_streak"] = {}
        intraday_scanner.reset_scanner_runtime_state()
        strategies._SHARED_MKT_CACHE["ts"] = 0.0
        strategies._SHARED_MKT_CACHE["data"] = None
        net._HOST_BACKOFF_UNTIL.clear()
        net._ROUTE_PREF.clear()
        net._FAIL_STREAK.clear()

        db.init_db()
        db.save_settings(
            {
                "account": {
                    "total_asset": 7708.0,
                    "max_risk_yuan": 80.0,
                    "min_rr": 1.5,
                    "commission_wan": 2.5,
                    "min_commission_5": True,
                    "max_single_pos_pct": 40.0,
                    "max_total_pos_pct": 80.0,
                    "soft_stop_pct": 4.5,
                    "hard_stop_pct": 7.5,
                    "target_pct": 10.0,
                    "default_hold_days": 20,
                }
            }
        )

        self._p_net = patch("backend.net.smart_get", side_effect=RuntimeError("offline test guard"))
        self._p_md = patch("backend.market_data.smart_get", side_effect=RuntimeError("offline test guard"))
        self._p_net.start()
        self._p_md.start()

    def tearDown(self):
        self._p_net.stop()
        self._p_md.stop()
        db.STORAGE_DIR = self._orig["db_storage"]
        db.DB_PATH = self._orig["db_path"]
        market_data.LOCAL_DATA_DIR = self._orig["md_data"]
        market_data.INDEX_CSV = self._orig["md_idx"]
        market_data.UNIVERSE_CSV = self._orig["md_univ"]
        market_data.FUNDAMENTALS_CSV = self._orig["md_fund"]
        market_data.FLOAT_SHARES_CSV = self._orig["md_float"]
        getattr(market_data, "_ONLINE_KLINE_CACHE", {}).clear()
        getattr(market_data, "_MEM_CACHE", {}).clear()
        monitor._RECENT_ALERT_KEYS.clear()
        intraday_scanner.reset_scanner_runtime_state()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_universe(self, rows: list[dict]):
        with open(market_data.UNIVERSE_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["code", "name", "ex", "sector"])
            for r in rows:
                w.writerow([r["code"], r["name"], r.get("ex", "sh"), r.get("sector", "工业")])

    def _write_fundamentals(self, rows: list[dict]):
        with open(market_data.FUNDAMENTALS_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["code", "ocf", "deduct_yoy", "deduct_verified", "roe", "report_date", "sector", "schema_ver"])
            for r in rows:
                w.writerow([
                    r["code"],
                    r.get("ocf", ""),
                    r.get("deduct_yoy", ""),
                    r.get("deduct_verified", 1),
                    r.get("roe", 10.0),
                    r.get("report_date", "2026-09-30"),
                    r.get("sector", "工业"),
                    "2",
                ])

    def _write_green_index(self, end_date: dt.date):
        dates = _make_trading_dates(end_date, 70)
        bars = []
        for i, ds in enumerate(dates):
            c = 3200.0 + i * 3.0
            bars.append({"date": ds, "open": c - 5, "high": c + 10, "low": c - 10, "close": c, "volume": 1e8, "amount": 1e11})
        _write_kline_csv(market_data.INDEX_CSV, bars)
        return dates

    def test_01_live_status_200_zero_network_toggle_guards_and_static_ui_contracts(self):
        """复核单 01：/api/live-status 200 只读零外网、不延长旧报价寿命、无通道禁开正式推送、重启回读一致、前端关键符号与动态页签完整"""
        self._write_green_index(dt.date(2026, 12, 24))

        # OpenAPI and live status agree on the application version
        oa_st, oa_body = _asgi_request(main_app.app, "GET", "/openapi.json")
        self.assertEqual(oa_st, 200)
        self.assertEqual(oa_body["info"]["version"], "1.10.4.3")

        # /api/live-status MUST return 200 with ZERO outbound HTTP calls!
        ls_st, body = _asgi_request(main_app.app, "GET", "/api/live-status")
        self.assertEqual(ls_st, 200)
        self.assertEqual(body["version"], "1.10.4.3")
        self.assertIn("market", body)
        self.assertIn("discovery", body)
        self.assertFalse(body["discovery"]["push_live_enabled"])

        # Stale cached intraday quote MUST NOT have its lifetime extended by read-only /api/live-status!
        old_live_mkt = {
            "level": "green",
            "light": "绿灯",
            "freshness": "intraday_live",
            "live_quote": {
                "code": "000001",
                "price": 3400.0,
                "open": 3390.0,
                "prev_close": 3380.0,
                "time": "20261224101500",
                "is_live": True,
                "is_demo": False,
            },
            "is_confirmed": True,
            "is_intraday": True,
            "entry_blocked": False,
        }
        strategies.update_shared_market_state(old_live_mkt)
        t_open = dt.datetime(2026, 12, 25, 10, 26, 0, tzinfo=market_data.BJ_TZ)
        m_read = strategies.get_shared_market_state(max_age_sec=60.0, now_bj=t_open, allow_live_fetch=False)
        self.assertNotEqual(m_read.get("freshness"), "intraday_live")
        self.assertTrue(m_read.get("entry_blocked"))

        # Same-moment same-source check between /api/live-status and /api/overview
        ov_st, ov_body = _asgi_request(main_app.app, "GET", "/api/overview")
        self.assertEqual(ov_st, 200)
        self.assertEqual(ov_body["market"]["level"], body["market"]["level"])
        self.assertEqual(ov_body["market"]["date"], body["market"]["date"])
        self.assertIn("discovery", ov_body)

        # Toggling push_live_enabled=True WITHOUT any configured phone channel MUST fail with 400!
        bad_st, _ = _asgi_request(main_app.app, "POST", "/api/discovery/toggle", {"push_live_enabled": True})
        self.assertEqual(bad_st, 400)
        _, ds_body = _asgi_request(main_app.app, "GET", "/api/discovery/status")
        self.assertFalse(ds_body["push_live_enabled"])

        # Configure DingTalk channel -> toggle push_live_enabled=True succeeds and persists across restart!
        db.save_settings({"notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"}})
        ok_st, ok_body = _asgi_request(main_app.app, "POST", "/api/discovery/toggle", {"push_live_enabled": True})
        self.assertEqual(ok_st, 200)
        self.assertTrue(ok_body["push_live_enabled"])
        # Simulate backend restart
        intraday_scanner.reset_scanner_runtime_state()
        _, ds_after_restart = _asgi_request(main_app.app, "GET", "/api/discovery/status")
        self.assertTrue(ds_after_restart["push_live_enabled"])
        # Turn back off
        off_st, off_body = _asgi_request(main_app.app, "POST", "/api/discovery/toggle", {"push_live_enabled": False})
        self.assertEqual(off_st, 200)
        self.assertFalse(off_body["push_live_enabled"])

        # Static UI contract check (prevents accidental parallel-edit regression)
        with open(os.path.join(db.BASE_DIR, "static/index.html"), encoding="utf-8") as fh:
            html_txt = fh.read()
        with open(os.path.join(db.BASE_DIR, "static/js/app.js"), encoding="utf-8") as fj:
            js_txt = fj.read()
        self.assertIn('data-wtab="dynamic"', html_txt)
        self.assertIn('id="chkDiscEnabled" type="checkbox" disabled', html_txt)
        self.assertIn('id="chkDiscPushLive" type="checkbox" disabled', html_txt)
        self.assertIn("function renderMarketHeader(", js_txt)
        self.assertIn("function renderDiscoveryStatusBar(", js_txt)
        self.assertIn("function setDiscoveryUnknown(", js_txt)

    def test_02_raw_http_end_to_end_v1_stage1_stage2_to_shadow_ready_and_fault_isolation(self):
        """复核单 02：从原始 _http_get 响应完整跑通 阶段一 -> 真实解析器 m1 + minute -> 终审 -> shadow_ready，且首只异常不拦第二只、全程走 scanner 通道"""
        dates = self._write_green_index(dt.date(2026, 12, 24))
        # Two V1 candidates: 600501 (will inject malformed m1 JSON!) and 600502 (valid full pipeline!)
        bars_ok = _make_bars(dates, open_p=8.20, high_p=8.45, low_p=8.05, close_p=8.20, volume=100000.0, amount=120_000_000.0)
        bars_ok[10]["high"] = 9.35  # prior_60d_high = 9.35 -> target = round(9.35*0.99, 2) = 9.26
        _write_kline_csv(os.path.join(self.data_dir, "600501.csv"), bars_ok)
        _write_kline_csv(os.path.join(self.data_dir, "600502.csv"), bars_ok)
        self._write_universe([
            {"code": "600501", "name": "异常股甲", "sector": "工业"},
            {"code": "600502", "name": "正常股乙", "sector": "工业"},
        ])
        self._write_fundamentals([
            {"code": "600501", "ocf": 5e8, "deduct_yoy": 20.0, "deduct_verified": 1, "sector": "工业"},
            {"code": "600502", "ocf": 5e8, "deduct_yoy": 20.0, "deduct_verified": 1, "sector": "工业"},
        ])

        # Pre-seed persisted active plan at 10:20:00 for 600502 (as if Stage 1 detected it at 10:20)
        db.upsert_active_discovery_plan(
            "2026-12-25",
            "600502",
            plan_id="2026-12-25:600502:seed",
            strategy_id="v1_ultrashort",
            effective_at="2026-12-25 10:20:00",
            effective_hhmm="10:20",
            invalid_price=7.92,
            pattern_upper_bound=8.55,
        )

        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        route_groups_seen: list[tuple[str, str]] = []

        def _fake_http_get(url: str, timeout: float = 5.0, encoding: str = "utf-8", referer: str | None = None, route_group: str = "domestic") -> str:
            route_groups_seen.append((url, route_group))
            if "qt.gtimg.cn" in url:
                lines = [
                    _build_qt_line("sh000001", "上证指数", "000001", 3430.0, 3407.0, 3410.0, 3440.0, 3405.0, 3430.0, "20261225102603", v_ratio=1.0),
                    _build_qt_line("sh600501", "异常股甲", "600501", 8.28, 8.20, 8.22, 8.32, 8.00, 8.28, "20261225102605", v_ratio=0.80),
                    _build_qt_line("sh600502", "正常股乙", "600502", 8.28, 8.20, 8.22, 8.32, 8.00, 8.28, "20261225102605", v_ratio=0.85),
                ]
                return "\n".join(lines)
            if "mkline" in url:
                if "sh600501" in url:
                    return "{MALFORMED_JSON"  # Fault on stock #1 -> MUST NOT abort stock #2!
                # Raw Tencent m1 format: [YYYYMMDDHHMM, open, close, high, low, vol_hands, {}, bp]
                m1_raw = [
                    ["202612251021", "8.12", "8.06", "8.14", "8.05", "100", {}, "0.0"],
                    ["202612251022", "8.06", "8.04", "8.08", "8.00", "100", {}, "0.0"],
                    ["202612251023", "8.04", "8.10", "8.12", "8.02", "100", {}, "0.0"],
                    ["202612251024", "8.10", "8.20", "8.22", "8.08", "100", {}, "0.0"],
                    ["202612251025", "8.20", "8.28", "8.30", "8.18", "100", {}, "0.0"],
                ]
                return json.dumps({"code": 0, "data": {"sh600502": {"m1": m1_raw}}})
            if "minute/query" in url:
                # 4-column lines: "HHMM price cum_vol_hands cum_amt_yuan" (parts[3] = 4th column exact cum_amt)
                pts = [
                    "1021 8.06 1000 806000.00",
                    "1022 8.04 1200 966800.00",
                    "1023 8.10 1400 1128800.00",
                    "1024 8.20 1600 1292800.00",
                    "1025 8.28 1800 1458400.00",  # exact_vwap = 1458400 / 180000 = 8.1022 <= 8.28!
                ]
                return json.dumps({"code": 0, "data": {"sh600502": {"data": {"date": "20261225", "data": pts}, "qt": {"sh600502": ["", "", "", "", "8.30"]}}}})
            if "np-anotice-stock.eastmoney.com" in url:
                return json.dumps({"data": {"total_hits": 1, "list": [{"title": "关于召开年度股东大会的通知", "notice_date": "2026-12-20 00:00:00"}]}})
            raise RuntimeError(f"unexpected url: {url}")

        with patch("backend.market_data._http_get", side_effect=_fake_http_get), \
             patch("backend.intraday_scanner.now_beijing", return_value=t_1026), \
             patch("backend.market_data.now_beijing", return_value=t_1026), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mock_push:
            res = intraday_scanner.run_discovery_round(force=True, now_bj=t_1026)

        mock_push.assert_not_called()  # Default shadow mode -> ZERO external sends!
        self.assertTrue(len(route_groups_seen) >= 4)
        self.assertTrue(all(rg == "scanner" for _, rg in route_groups_seen), f"Expected all scanner route_group, got: {route_groups_seen}")

        events = db.list_opportunity_events(trade_date="2026-12-25")
        ev_502 = [e for e in events if e["code"] == "600502" and e["status"] == "shadow_ready"]
        self.assertEqual(len(ev_502), 1, f"Expected shadow_ready for 600502, got events={events}, dispatched={res.get('dispatched')}")
        self.assertAlmostEqual(ev_502[0]["buy_price"], 8.28, places=2)
        self.assertAlmostEqual(ev_502[0]["max_buy_price"], 8.35, places=2)
        self.assertAlmostEqual(ev_502[0]["hard_stop"], 7.92, places=2)
        self.assertAlmostEqual(ev_502[0]["target_price"], 9.26, places=2)

        # Also verify missing exact cumulative amount (3-column minute line) is REJECTED (no approx VWAP fallback!)
        no_amt_payload = {
            "code": "600502",
            "date": "2026-12-25",
            "has_exact_vwap": False,
            "is_live": True,
            "points": [{"time": "10:25", "price": 8.28, "vwap": 8.10, "exact_vwap": None}],
        }
        m1_valid_dict = {
            "code": "600502",
            "is_live": True,
            "rate_limited": False,
            "bars": [
                {"date": "2026-12-25", "time": "10:21", "open": 8.12, "high": 8.14, "low": 8.05, "close": 8.06, "volume": 10000},
                {"date": "2026-12-25", "time": "10:22", "open": 8.06, "high": 8.08, "low": 8.00, "close": 8.04, "volume": 10000},
                {"date": "2026-12-25", "time": "10:23", "open": 8.04, "high": 8.12, "low": 8.02, "close": 8.10, "volume": 10000},
                {"date": "2026-12-25", "time": "10:24", "open": 8.10, "high": 8.22, "low": 8.08, "close": 8.20, "volume": 10000},
                {"date": "2026-12-25", "time": "10:25", "open": 8.20, "high": 8.30, "low": 8.18, "close": 8.28, "volume": 10000},
            ],
        }
        r_no_exact = intraday_scanner.verify_m1_stabilization(m1_valid_dict, no_amt_payload, t_1026, code="600502")
        self.assertFalse(r_no_exact["ok"])
        self.assertIn("精确VWAP", r_no_exact["reason"])

    def test_03_stale_yesterday_quote_and_1302_morning_quote_blocked_everywhere(self):
        """复核单 03：昨日旧价不计覆盖率不写当日作废；13:02 收到 11:29 上午价对自选与持仓均拒绝触发"""
        dates = self._write_green_index(dt.date(2026, 12, 24))
        bars = _make_bars(dates, open_p=8.20, high_p=8.35, low_p=8.00, close_p=8.20)
        bars[10]["high"] = 9.35
        _write_kline_csv(os.path.join(self.data_dir, "600601.csv"), bars)
        self._write_universe([{"code": "600601", "name": "旧价测", "sector": "工业"}])
        self._write_fundamentals([{"code": "600601", "ocf": 5e8, "deduct_yoy": 20.0, "deduct_verified": 1, "sector": "工业"}])

        # 1) On Dec 25 10:26, quote timestamp is Dec 24 10:15 with open 8.51 (>3% above 8.20)
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 0, tzinfo=market_data.BJ_TZ)
        stale_q_pack = {
            "quotes": {
                "600601": {
                    "code": "600601",
                    "price": 8.50,
                    "open": 8.51,
                    "prev_close": 8.20,
                    "high": 8.55,
                    "low": 8.40,
                    "amount": 120_000_000.0,
                    "v_ratio": 0.90,
                    "turnover": 2.0,
                    "time": "20261224101500",
                    "is_live": True,
                    "is_demo": False,
                    "is_suspended": False,
                }
            },
            "index_quote": {"price": 3430.0, "open": 3410.0, "high": 3440.0, "low": 3405.0, "close": 3430.0, "date": "2026-12-25", "time": "20261225102555", "is_live": True, "is_demo": False},
            "rate_limited": False,
        }
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value=stale_q_pack):
            r_stale = intraday_scanner.run_discovery_round(force=True, now_bj=t_1026)
        self.assertEqual(r_stale["valid_count"], 0)
        self.assertEqual(r_stale["stale_count"], 1)
        self.assertEqual(r_stale["coverage_pct"], 0.0)
        self.assertEqual(db.list_daily_voids("2026-12-25", "600601"), [])

        # 2) At 13:02, valid green market, 11:29 morning quotes on BOTH focus star & real holding MUST be rejected!
        db.upsert_watchlist({"code": "600602", "name": "午后星标", "status": "focus", "buy_plan_price": 10.0, "soft_stop_price": 9.55, "hard_stop_price": 9.25, "target_price": 11.0})
        db.create_trade({"account_type": "real", "code": "600603", "name": "午后持仓", "buy_date": "2026-12-23", "buy_price": 20.0, "shares": 100, "soft_stop": 19.10, "hard_stop": 18.50, "target_price": 22.0})
        t_1302 = dt.datetime(2026, 12, 25, 13, 2, 0, tzinfo=market_data.BJ_TZ)
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        morning_quotes = {
            "600602": {"code": "600602", "price": 9.95, "open": 10.0, "high": 10.05, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225112950"},
            "600603": {"code": "600603", "price": 18.00, "open": 19.50, "high": 19.60, "prev_close": 20.0, "is_live": True, "is_demo": False, "time": "20261225112950"},
        }
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=morning_quotes), \
             patch("backend.monitor.dispatch_external_notification", return_value=[]):
            r_1302 = monitor.evaluate_intraday_once(force=True, now_bj=t_1302)
        self.assertEqual(r_1302["new_alerts"], [])
        self.assertIn("600602", r_1302["quote_warnings"])
        self.assertIn("600603", r_1302["quote_warnings"])
        self.assertTrue(r_1302["holding_protection_degraded"])

    def test_04_persistent_plan_cross_lunch_breach_stale_last_bar_and_no_pre_effective_pass(self):
        """复核单 04：禁止拿生效前旧K线凑数、禁止末根滞后放行、跨午休+重启破位永久作废、秒级生效边界"""
        m1_1021_1025 = [
            {"date": "2026-12-25", "time": "10:21", "open": 8.12, "high": 8.14, "low": 8.05, "close": 8.06, "volume": 100},
            {"date": "2026-12-25", "time": "10:22", "open": 8.06, "high": 8.08, "low": 8.00, "close": 8.04, "volume": 100},
            {"date": "2026-12-25", "time": "10:23", "open": 8.04, "high": 8.12, "low": 8.02, "close": 8.10, "volume": 100},
            {"date": "2026-12-25", "time": "10:24", "open": 8.10, "high": 8.22, "low": 8.08, "close": 8.20, "volume": 100},
            {"date": "2026-12-25", "time": "10:25", "open": 8.20, "high": 8.30, "low": 8.18, "close": 8.28, "volume": 100},
        ]
        ms_1025 = [{"time": f"10:{m:02d}", "price": 8.28, "exact_vwap": 8.15} for m in range(21, 26)]

        # 1) Plan becomes effective at 10:26:05 -> MUST NOT pass using old 10:21..10:25 bars!
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        r_pre = intraday_scanner.verify_m1_stabilization(
            m1_1021_1025, ms_1025, t_1026, effective_at="2026-12-25 10:26:05", invalid_price=7.92
        )
        self.assertFalse(r_pre["ok"])
        self.assertIn("禁用生效前旧K线", r_pre["reason"])

        # 2) Clock advances to 10:41:00 while last bar is still 10:25 -> MUST reject as stale last bar!
        t_1041 = dt.datetime(2026, 12, 25, 10, 41, 0, tzinfo=market_data.BJ_TZ)
        r_lag = intraday_scanner.verify_m1_stabilization(m1_1021_1025, ms_1025, t_1041)
        self.assertFalse(r_lag["ok"])
        self.assertIn("滞后", r_lag["reason"])

        # 3) Second-level effective_at="2026-12-25 10:20:35": bar 10:21 (covers 10:20..10:21) low=7.95 <= 8.02 -> ambiguous_mid_minute!
        m1_mid = [
            {"date": "2026-12-25", "time": "10:20", "open": 8.15, "high": 8.18, "low": 7.90, "close": 8.12, "volume": 100},
            {"date": "2026-12-25", "time": "10:21", "open": 8.12, "high": 8.14, "low": 7.95, "close": 8.06, "volume": 100},
            *m1_1021_1025[1:],
        ]
        r_mid = intraday_scanner.verify_m1_stabilization(
            m1_mid, ms_1025, t_1026, effective_at="2026-12-25 10:20:35", invalid_price=8.02
        )
        self.assertFalse(r_mid["ok"])
        self.assertTrue(r_mid["ambiguous_mid_minute"])
        self.assertFalse(r_mid["voided"])

        # 4) Cross-lunch invalidation + restart persistence: morning plan 10:20 breaks invalid_price at 11:15, rebounds in afternoon 13:01..13:06 -> MUST return voided=True!
        db.upsert_active_discovery_plan(
            "2026-12-25", "600701", plan_id="p_lunch", strategy_id="v1_ultrashort",
            effective_at="2026-12-25 10:20:00", effective_hhmm="10:20", invalid_price=8.02
        )
        # Simulate restart: clear RAM and reload from SQLite
        intraday_scanner.reset_scanner_runtime_state()
        reloaded_plan = db.get_active_discovery_plan("2026-12-25", "600701")
        self.assertIsNotNone(reloaded_plan)
        self.assertAlmostEqual(reloaded_plan["invalid_price"], 8.02, places=2)

        t_1307 = dt.datetime(2026, 12, 25, 13, 7, 20, tzinfo=market_data.BJ_TZ)
        m1_cross_lunch = [
            {"date": "2026-12-25", "time": "11:15", "open": 8.05, "high": 8.06, "low": 7.95, "close": 7.98, "volume": 100},
            {"date": "2026-12-25", "time": "13:02", "open": 8.15, "high": 8.18, "low": 8.10, "close": 8.12, "volume": 100},
            {"date": "2026-12-25", "time": "13:03", "open": 8.12, "high": 8.20, "low": 8.11, "close": 8.18, "volume": 100},
            {"date": "2026-12-25", "time": "13:04", "open": 8.18, "high": 8.24, "low": 8.16, "close": 8.22, "volume": 100},
            {"date": "2026-12-25", "time": "13:05", "open": 8.22, "high": 8.28, "low": 8.20, "close": 8.26, "volume": 100},
            {"date": "2026-12-25", "time": "13:06", "open": 8.26, "high": 8.32, "low": 8.24, "close": 8.30, "volume": 100},
        ]
        ms_pm = [{"time": f"13:0{m}", "price": 8.30, "exact_vwap": 8.15} for m in range(2, 7)]
        r_lunch_void = intraday_scanner.verify_m1_stabilization(
            m1_cross_lunch, ms_pm, t_1307,
            effective_at=reloaded_plan["effective_at"],
            invalid_price=reloaded_plan["invalid_price"],
        )
        self.assertFalse(r_lunch_void["ok"])
        self.assertTrue(r_lunch_void["voided"])

    def test_05_post_announcement_clock_cutoff_1450_and_midflight_push_live_off(self):
        """复核单 05：14:49:55 启动后公告耗时 41s 跨过 14:50 不外发；公告期间关闭 push_live_enabled 不外发"""
        self._write_green_index(dt.date(2026, 12, 24))
        db.save_settings({
            "notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"},
            "discovery": {"push_live_enabled": True},
        })
        pre = {"code": "600872", "name": "耗时测", "prev_5d_low": 8.05, "prior_60d_high": 9.35, "insufficient_history_60": False}
        stage1 = {"v1_pattern_upper": 8.50}
        m1_ok = {"ok": True, "pullback_low": 8.00, "reason": "企稳"}

        # Case A: Clock starts at 14:49:55, announcement advances clock +41s to 14:50:36 -> MUST abort with 0 sends!
        clock_box = [dt.datetime(2026, 12, 25, 14, 49, 55, tzinfo=market_data.BJ_TZ)]
        def _slow_ann(*args, **kwargs):
            clock_box[0] = dt.datetime(2026, 12, 25, 14, 50, 36, tzinfo=market_data.BJ_TZ)
            return {"status": "clean", "complete": True, "has_risk": False, "total": 1, "items": [], "fetched_at": "14:50:35", "summary": "无高危"}

        with patch("backend.intraday_scanner.fetch_recent_announcements", side_effect=_slow_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mock_push:
            r_late = intraday_scanner.audit_and_dispatch_candidate(pre, stage1, m1_ok, clock_fn=lambda: clock_box[0])
        self.assertEqual(r_late["status"], "outside_window")
        mock_push.assert_not_called()

        # Case B: During announcement at 10:26, user disables push_live_enabled -> MUST NOT send externally!
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 5, tzinfo=market_data.BJ_TZ)
        idx_q = {"date": "2026-12-25", "open": 3400.0, "high": 3430.0, "low": 3390.0, "close": 3420.0, "price": 3420.0, "volume": 1e8, "amount": 1e11, "time": "20261225102603", "is_live": True, "is_demo": False}
        stk_q = {"code": "600872", "name": "耗时测", "price": 8.28, "ask1": 8.28, "open": 8.20, "high": 8.32, "low": 8.00, "prev_close": 8.20, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False}

        def _ann_turns_off_live(*args, **kwargs):
            db.save_settings({"discovery": {"push_live_enabled": False}})
            return {"status": "clean", "complete": True, "has_risk": False, "total": 1, "items": [], "fetched_at": "10:12:00", "from_cache": True, "summary": "无高危"}

        with patch("backend.intraday_scanner.fetch_recent_announcements", side_effect=_ann_turns_off_live), \
             patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_q}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mock_push:
            r_off = intraday_scanner.audit_and_dispatch_candidate(pre, stage1, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r_off["status"], "shadow_ready")
        mock_push.assert_not_called()
        # Original cached announcement fetched_at preserved in message!
        self.assertIn("10:12:00", r_off["message"])

    def test_06_no_channel_local_only_and_dingtalk_timeout_records_unknown_not_failed(self):
        """复核单 06：无外部通道记 local_only（绝不记 platform_accepted）；底层 _post_json_smart 超时记 unknown 并保占位"""
        self._write_green_index(dt.date(2026, 12, 24))
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        idx_q = {"date": "2026-12-25", "open": 3400.0, "high": 3430.0, "low": 3390.0, "close": 3420.0, "price": 3420.0, "volume": 1e8, "amount": 1e11, "time": "20261225102603", "is_live": True, "is_demo": False}
        stk_q = {"code": "600881", "name": "通道测甲", "price": 8.28, "ask1": 8.28, "open": 8.20, "high": 8.32, "low": 8.00, "prev_close": 8.20, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False}
        pre = {"code": "600881", "name": "通道测甲", "prev_5d_low": 8.05, "prior_60d_high": 9.35, "insufficient_history_60": False}
        m1_ok = {"ok": True, "pullback_low": 8.00, "reason": "企稳"}
        clean_ann = {"status": "clean", "complete": True, "has_risk": False, "total": 1, "items": [], "fetched_at": "10:26:06", "summary": "无高危"}

        # 1) push_live_enabled=True in DB but ALL external channels disabled -> MUST record local_only (NOT platform_accepted!)
        db.save_settings({"discovery": {"push_live_enabled": True}, "notify": {"dingtalk_enabled": False, "feishu_enabled": False, "email": {"enabled": False}}})
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600881": stk_q}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann):
            r_loc = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r_loc["status"], "local_only")
        self.assertEqual(r_loc["delivery_status"], "local_only")
        row_loc = next(e for e in db.list_opportunity_events("2026-12-25") if e["signal_id"] == r_loc["signal_id"])
        self.assertEqual(row_loc["status"], "local_only")
        self.assertEqual(row_loc["delivery_status"], "local_only")

        # 2) Real dispatch_external_notification + TimeoutError inside _post_json_smart -> MUST record unknown & keep quota occupied!
        db.save_settings({"notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"}})
        pre2 = {**pre, "code": "600882", "name": "超时测乙"}
        q2 = {**stk_q, "code": "600882", "name": "超时测乙"}
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600882": q2}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.monitor._post_json_smart", side_effect=TimeoutError("read timed out")):
            r_to = intraday_scanner.audit_and_dispatch_candidate(pre2, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r_to["status"], "unknown")
        self.assertEqual(r_to["delivery_status"], "unknown")
        row_to = next(e for e in db.list_opportunity_events("2026-12-25") if e["signal_id"] == r_to["signal_id"])
        self.assertEqual(row_to["delivery_status"], "unknown")
        self.assertEqual(row_to["cash_released"], 0)
        self.assertIn("600882", db.get_quota_usage("2026-12-25")["occupied_codes"])
        # Restart after unknown response -> MUST NOT resend!
        intraday_scanner.reset_scanner_runtime_state()
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600882": q2}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.monitor._post_json_smart") as mp_no_resend:
            r_after_restart = intraday_scanner.audit_and_dispatch_candidate(pre2, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r_after_restart["status"], "quota_blocked")
        mp_no_resend.assert_not_called()

        # 3) Explicit DingTalk errcode=310000 -> MUST record failed & release cash/quota!
        pre3 = {**pre, "code": "600883", "name": "拒收测丙"}
        q3 = {**stk_q, "code": "600883", "name": "拒收测丙"}
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600883": q3}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.monitor._post_json_smart", return_value=({"errcode": 310000, "errmsg": "keywords not in content"}, "直连")):
            r_fail = intraday_scanner.audit_and_dispatch_candidate(pre3, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r_fail["status"], "failed")
        row_fail = next(e for e in db.list_opportunity_events("2026-12-25") if e["signal_id"] == r_fail["signal_id"])
        self.assertEqual(row_fail["cash_released"], 1)
        self.assertNotIn("600883", db.get_quota_usage("2026-12-25")["occupied_codes"])

    def test_07_concurrent_barrier2_cash_mutex_and_bidirectional_star_dynamic_dedup(self):
        """复核单 07 + 第三节：并发原子互斥+释放重审、星标/动态双向去重、关闭动态发现不影响持仓风控、策略变更自动重建宇宙缓存"""
        dates = self._write_green_index(dt.date(2026, 12, 24))
        db.save_settings({
            "account": {"total_asset": 3000.0, "max_single_pos_pct": 80.0, "max_total_pos_pct": 100.0, "max_risk_yuan": 200.0},
            "notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"},
            "discovery": {"push_live_enabled": True},
        })
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        idx_q = {"date": "2026-12-25", "open": 3400.0, "high": 3430.0, "low": 3390.0, "close": 3420.0, "price": 3420.0, "volume": 1e8, "amount": 1e11, "time": "20261225102603", "is_live": True, "is_demo": False}
        clean_ann = {"status": "clean", "complete": True, "has_risk": False, "total": 1, "items": [], "fetched_at": "10:26:06", "summary": "无高危"}

        pre_a = {"code": "600911", "name": "并发甲", "prev_5d_low": 17.20, "prior_60d_high": 20.40, "insufficient_history_60": False}
        pre_b = {"code": "600912", "name": "并发乙", "prev_5d_low": 17.20, "prior_60d_high": 20.40, "insufficient_history_60": False}
        q_map = {
            "600911": {"code": "600911", "name": "并发甲", "price": 18.00, "ask1": 18.00, "open": 17.90, "high": 18.10, "low": 17.20, "prev_close": 17.90, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False},
            "600912": {"code": "600912", "name": "并发乙", "price": 18.00, "ask1": 18.00, "open": 17.90, "high": 18.10, "low": 17.20, "prev_close": 17.90, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False},
        }
        m1_ok = {"ok": True, "pullback_low": 17.20, "reason": "并发企稳"}

        barrier = threading.Barrier(2)
        orig_reserve = db.reserve_opportunity_event
        def _sync_reserve(event, **kwargs):
            if kwargs.get("consume_quota", True):
                barrier.wait(timeout=5.0)
            return orig_reserve(event, **kwargs)

        send_calls: list[str] = []
        def _mock_dispatch(title, msg, return_detail=False, only_channel=None):
            send_calls.append(title)
            return {"ok": True, "partial_ok": True, "has_unknown": False, "channels": ["钉钉(mock)"], "errors": [], "details": [{"channel": "dingtalk", "ok": True, "outcome": "platform_accepted"}]}

        results: list[dict] = []
        def _worker(pre_item):
            r = intraday_scanner.audit_and_dispatch_candidate(pre_item, {"v1_pattern_upper": 18.50}, m1_ok, clock_fn=lambda: t_1026)
            results.append(r)

        def _fake_quotes(codes, **kwargs):
            c = codes[0]
            return {"quotes": {c: q_map[c]}, "index_quote": idx_q, "rate_limited": False}

        with patch("backend.intraday_scanner.reserve_opportunity_event", side_effect=_sync_reserve), \
             patch("backend.intraday_scanner.fetch_live_quotes_strict", side_effect=_fake_quotes), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", side_effect=_mock_dispatch):
            t1 = threading.Thread(target=_worker, args=(pre_a,))
            t2 = threading.Thread(target=_worker, args=(pre_b,))
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

        statuses = sorted(r["status"] for r in results)
        self.assertEqual(statuses, ["cash_conflict_standby", "sent"], f"Barrier(2) race failed! results={results}")
        self.assertEqual(len(send_calls), 1)
        tot_reserved, _ = db.get_active_reserved_cash("2026-12-25")
        self.assertLessEqual(tot_reserved, 3000.0)
        # v1.8 holds the cap (18.18), not just the last ask (18.00).
        self.assertAlmostEqual(tot_reserved, 1823.02, places=2)
        self.assertGreater(tot_reserved,1805.02)

        # Release winner's cash -> standby candidate now passes on re-eval!
        winner = next(r for r in results if r["status"] == "sent")
        winner_code = winner["signal_id"].split(":")[1]
        standby_code = "600912" if winner_code == "600911" else "600911"
        standby_pre = pre_b if standby_code == "600912" else pre_a
        self.assertTrue(db.dismiss_opportunity_event(winner["signal_id"]))
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", side_effect=_fake_quotes), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", side_effect=_mock_dispatch):
            r_retry = intraday_scanner.audit_and_dispatch_candidate(standby_pre, {"v1_pattern_upper": 18.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r_retry["status"], "sent")
        self.assertEqual(len(send_calls), 2)

        # Dynamic-first -> manual star dedup: standby_code was just dynamically notified, so manual focus MUST skip buy_hit!
        db.upsert_watchlist({"code": standby_code, "name": "动态先到", "status": "focus", "buy_plan_price": 18.0, "soft_stop_price": 17.50, "hard_stop_price": 17.0, "target_price": 20.0})
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        q_dyn_first = {standby_code: {"code": standby_code, "price": 17.95, "open": 17.95, "high": 18.05, "prev_close": 18.0, "is_live": True, "is_demo": False, "time": "20261225102610"}}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_dyn_first), \
             patch("backend.monitor.dispatch_external_notification") as mp_wl_skip:
            res_wl_skip = monitor.evaluate_intraday_once(force=True, now_bj=t_1026)
        self.assertFalse(any(a["code"] == standby_code and a["alert_type"] == "buy_hit" for a in res_wl_skip["new_alerts"]))
        mp_wl_skip.assert_not_called()

        # Star-first -> dynamic dedup: watchlist notifies 600913 buy_hit first, then dynamic MUST skip 600913!
        db.save_settings({"account": {"total_asset": 20000.0}})
        db.upsert_watchlist({"code": "600913", "name": "星标先到", "status": "focus", "buy_plan_price": 10.0, "soft_stop_price": 9.55, "hard_stop_price": 9.25, "target_price": 11.0})
        q_wl = {"600913": {"code": "600913", "price": 9.95, "open": 10.0, "high": 10.05, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225102600"}}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_wl), \
             patch("backend.monitor.dispatch_external_notification", return_value=["钉钉"]):
            monitor.evaluate_intraday_once(force=True, now_bj=t_1026)

        pre_wl = {"code": "600913", "name": "星标先到", "prev_5d_low": 8.05, "prior_60d_high": 9.35, "insufficient_history_60": False}
        q_dyn = {"code": "600913", "name": "星标先到", "price": 8.28, "ask1": 8.28, "open": 8.20, "high": 8.32, "low": 8.00, "prev_close": 8.20, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False}
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600913": q_dyn}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_dup:
            r_dup = intraday_scanner.audit_and_dispatch_candidate(pre_wl, {"v1_pattern_upper": 8.50}, {"ok": True, "pullback_low": 8.00, "reason": "企稳"}, clock_fn=lambda: t_1026)
        self.assertEqual(r_dup["status"], "quota_blocked")
        mp_dup.assert_not_called()

        # Disabling dynamic discovery MUST NOT affect real-holding hard-stop risk monitoring!
        db.save_settings({"discovery": {"enabled": False, "push_live_enabled": False}})
        db.create_trade({
            "code": "600914", "name": "持仓不中断", "account_type": "real", "strategy_id": "v2_1",
            "buy_date": "2026-12-21", "buy_price": 10.0, "shares": 100,
            "soft_stop": 9.55, "hard_stop": 9.25, "target_price": 11.20,
        })
        q_hold = {"600914": {"code": "600914", "price": 9.20, "open": 9.60, "high": 9.65, "prev_close": 9.70, "is_live": True, "is_demo": False, "time": "20261225102620"}}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_hold), \
             patch("backend.monitor.dispatch_external_notification", return_value=["钉钉"]) as mp_hold:
            res_hold = monitor.evaluate_intraday_once(force=True, now_bj=t_1026)
        self.assertTrue(any(a["code"] == "600914" and a["alert_type"] == "stop_loss" and "硬止损" in a["title"] for a in res_hold["new_alerts"]))
        self.assertTrue(mp_hold.called)

        # Universe denominator includes universe.csv missing CSVs + cache auto-invalidates on strategy edit!
        bars_u = _make_bars(dates, open_p=8.30, high_p=8.45, low_p=8.05, close_p=8.30, volume=100000.0, amount=120_000_000.0)
        _write_kline_csv(os.path.join(self.data_dir, "600915.csv"), bars_u)
        self._write_universe([
            {"code": "600915", "name": "有日线", "sector": "工业"},
            {"code": "600916", "name": "缺日线", "sector": "工业"},
        ])
        self._write_fundamentals([
            {"code": "600915", "ocf": 5e8, "deduct_yoy": 20.0, "deduct_verified": 1, "sector": "工业"},
            {"code": "600916", "ocf": 5e8, "deduct_yoy": 20.0, "deduct_verified": 1, "sector": "工业"},
        ])
        u1 = intraday_scanner.ensure_daily_universe("2026-12-25")
        self.assertEqual(u1["full_universe_count"], 2)
        self.assertEqual(u1["kline_complete_count"], 1)
        self.assertEqual(u1["kline_missing_count"], 1)
        self.assertAlmostEqual(u1["kline_complete_pct"], 50.0, places=1)
        self.assertIn("600915", u1["reachable_map"])
        # Update strategy max_price below 8.30 -> fingerprint changes -> cache auto-rebuilds without manual restart!
        for sid in ("v1_ultrashort", "v2_slowbull"):
            tpl = db.get_strategy(sid)
            tpl["params"]["max_price"] = 5.0
            db.save_strategy(tpl)
        u2 = intraday_scanner.ensure_daily_universe("2026-12-25")
        self.assertEqual(len(u2["reachable_map"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
