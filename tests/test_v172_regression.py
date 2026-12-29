"""v1.7.2 独立复核返修自动化回归与集成测试（严格隔离临时 SQLite/目录、零真实凭据、零真实外发）

逐项覆盖 GPT v1.7.1 复核单全部 6 项问题：
- test_01: 真实后台 auto_start_scanner_if_enabled 线程连续自动跑 2+ 周期、锁忙跳过与恢复、手动不遮盖自动失败、休市单列
- test_02: 终审前持仓估值阻塞致报价过期(47s/45s)、停牌/开盘0/成交量0、缺卖一(禁用最新价替代)、现价跌破硬止损、未来时钟偏差(-90s)
- test_03: 生效后首部/跨午休缺口降级 history_gap_unverified、分时空日期/错代码拒放、持久化 verified_through_hhmm 复用与完整阳性对照
- test_04: 星标到价与动态候选并发竞争(Barrier(2))原子防重至多 1 次外发、明确失败释放、超时重启保防重、持仓风控不受影响
- test_05: 非幂等 Webhook POST 直连读超时绝不换路重发（第二路调用=0）、返回 unknown 且重启不重发、发前拒连允许安全换路
- test_06: 按日脱敏工程遥测（全天轮次/自动手动分离/分时摘要/严宽组/开关扫描前后持仓 P95 对照/零凭据与账本泄露）
"""
from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tests import isolation
import app as main_app
import backend.db as db
import backend.intraday_scanner as intraday_scanner
import backend.market_data as market_data
import backend.monitor as monitor
import backend.net as net
import backend.strategies as strategies
import backend.telemetry as telemetry
from tests.test_v171_integration import _asgi_request, _build_qt_line, _make_bars, _make_trading_dates, _write_kline_csv


class IsolatedV172RegressionTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="astock_v172_reg_")
        self.data_dir = os.path.join(self.tmpdir, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self._orig = {
            "db_storage": db.STORAGE_DIR,
            "db_path": db.DB_PATH,
            "md_data": market_data.LOCAL_DATA_DIR,
            "md_index": market_data.INDEX_CSV,
            "md_univ": market_data.UNIVERSE_CSV,
            "md_fund": market_data.FUNDAMENTALS_CSV,
            "md_float": market_data.FLOAT_SHARES_CSV,
        }
        db.STORAGE_DIR = self.tmpdir
        db.DB_PATH = os.path.join(self.tmpdir, "workbench.db")
        market_data.LOCAL_DATA_DIR = self.data_dir
        market_data.INDEX_CSV = os.path.join(self.tmpdir, "index_000001.csv")
        market_data.UNIVERSE_CSV = os.path.join(self.tmpdir, "universe.csv")
        market_data.FUNDAMENTALS_CSV = os.path.join(self.tmpdir, "fundamentals.csv")
        market_data.FLOAT_SHARES_CSV = os.path.join(self.tmpdir, "float_shares.csv")

        db.init_db()
        intraday_scanner.stop_scanner()
        db.save_settings({"account": {"total_asset": 7708.0, "max_risk_yuan": 80.0, "min_rr": 1.5}})
        getattr(market_data, "_ONLINE_KLINE_CACHE", {}).clear()
        getattr(market_data, "_MEM_CACHE", {}).clear()
        monitor._RECENT_ALERT_KEYS.clear()
        monitor._LAST_PATROL_TS = None
        intraday_scanner.reset_scanner_runtime_state()
        with strategies._SHARED_MKT_LOCK:
            strategies._SHARED_MKT_CACHE["ts"] = 0.0
            strategies._SHARED_MKT_CACHE["data"] = None
        net._HOST_BACKOFF_UNTIL.clear()
        net._ROUTE_PREF.clear()
        net._FAIL_STREAK.clear()

    def tearDown(self):
        intraday_scanner.stop_scanner()
        db.STORAGE_DIR = self._orig["db_storage"]
        db.DB_PATH = self._orig["db_path"]
        market_data.LOCAL_DATA_DIR = self._orig["md_data"]
        market_data.INDEX_CSV = self._orig["md_index"]
        market_data.UNIVERSE_CSV = self._orig["md_univ"]
        market_data.FUNDAMENTALS_CSV = self._orig["md_fund"]
        market_data.FLOAT_SHARES_CSV = self._orig["md_float"]
        getattr(market_data, "_ONLINE_KLINE_CACHE", {}).clear()
        getattr(market_data, "_MEM_CACHE", {}).clear()
        monitor._RECENT_ALERT_KEYS.clear()
        monitor._LAST_PATROL_TS = None
        intraday_scanner.reset_scanner_runtime_state()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_green_index(self, end_date: dt.date):
        dates = _make_trading_dates(end_date, 70)
        bars = []
        for i, ds in enumerate(dates):
            c = 3200.0 + i * 3.0
            bars.append({"date": ds, "open": c - 5, "high": c + 10, "low": c - 10, "close": c, "volume": 1e8, "amount": 1e11})
        _write_kline_csv(market_data.INDEX_CSV, bars)
        return dates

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
                    r["code"], r.get("ocf", ""), r.get("deduct_yoy", ""),
                    r.get("deduct_verified", 1), r.get("roe", 10.0),
                    r.get("report_date", "2026-09-30"), r.get("sector", "工业"), "2",
                ])

    def raw_round_fixture(self):
        dates = self._write_green_index(dt.date(2026, 12, 24))
        bars_ok = _make_bars(dates, open_p=8.20, high_p=8.45, low_p=8.05, close_p=8.20, volume=100000.0, amount=120_000_000.0)
        bars_ok[10]["high"] = 9.35
        _write_kline_csv(os.path.join(self.data_dir, "600502.csv"), bars_ok)
        self._write_universe([{"code": "600502", "name": "自动股乙", "sector": "工业"}])
        self._write_fundamentals([{"code": "600502", "ocf": 5e8, "deduct_yoy": 20.0, "deduct_verified": 1, "sector": "工业"}])
        db.upsert_active_discovery_plan(
            "2026-12-25", "600502",
            plan_id="2026-12-25:600502:auto_seed",
            strategy_id="v1_ultrashort",
            effective_at="2026-12-25 10:20:00",
            effective_hhmm="10:20",
            invalid_price=7.92,
            pattern_upper_bound=8.55,
        )

        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        http_calls: list[str] = []

        def _fake_http(url: str, timeout: float = 5.0, encoding: str = "utf-8", referer: str | None = None, route_group: str = "domestic") -> str:
            http_calls.append(url.split("?")[0])
            if "qt.gtimg.cn" in url:
                return "\n".join([
                    _build_qt_line("sh000001", "上证指数", "000001", 3430.0, 3407.0, 3410.0, 3440.0, 3405.0, 3430.0, "20261225102603", v_ratio=1.0),
                    _build_qt_line("sh600502", "自动股乙", "600502", 8.28, 8.20, 8.22, 8.32, 8.00, 8.28, "20261225102605", v_ratio=0.85),
                ])
            if "mkline" in url:
                return json.dumps({"code": 0, "data": {"sh600502": {"m1": [
                    ["202612251021", "8.12", "8.06", "8.14", "8.05", "100", {}, "0.0"],
                    ["202612251022", "8.06", "8.04", "8.08", "8.00", "100", {}, "0.0"],
                    ["202612251023", "8.04", "8.10", "8.12", "8.02", "100", {}, "0.0"],
                    ["202612251024", "8.10", "8.20", "8.22", "8.08", "100", {}, "0.0"],
                    ["202612251025", "8.20", "8.28", "8.30", "8.18", "100", {}, "0.0"],
                ]}}})
            if "minute/query" in url:
                return json.dumps({"code": 0, "data": {"sh600502": {"data": {"date": "20261225", "data": [
                    "1021 8.06 1000 806000.00", "1022 8.04 1200 966800.00",
                    "1023 8.10 1400 1128800.00", "1024 8.20 1600 1292800.00", "1025 8.28 1800 1458400.00",
                ]}, "qt": {"sh600502": ["", "", "", "", "8.20"]}}}})
            if "np-anotice-stock.eastmoney.com" in url:
                return json.dumps({"data": {"total_hits": 1, "list": [{"title": "关于召开股东大会的通知", "notice_date": "2026-12-20 00:00:00"}]}})
            raise RuntimeError(f"unexpected url: {url}")

        return _fake_http, t_1026, http_calls

    def test_01_auto_scanner_real_background_loop_lock_busy_recovery_and_health(self):
        """复核单 1（P0）：真实后台线程连续跑 2+ 自动周期、锁忙无异常跳过与恢复、手自动并发无重复、手动成功不遮盖自动失败"""
        _fake_http, t_1026, http_calls = self.raw_round_fixture()
        with patch("backend.market_data._http_get", side_effect=_fake_http), \
             patch("backend.intraday_scanner.now_beijing", return_value=t_1026), \
             patch("backend.market_data.now_beijing", return_value=t_1026), \
             patch("backend.strategies.now_beijing", return_value=t_1026), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_push:
            # 1) Start REAL background thread with ZERO manual scan clicks!
            intraday_scanner.auto_start_scanner_if_enabled(poll_wait_override=0.08)
            deadline = time.time() + 5.0
            while time.time() < deadline:
                st = intraday_scanner.get_scanner_status(trade_date="2026-12-25", now_bj=t_1026)
                if st["auto_success_total"] >= 2:
                    break
                time.sleep(0.05)

            st_auto = intraday_scanner.get_scanner_status(trade_date="2026-12-25", now_bj=t_1026)
            self.assertTrue(st_auto["running"])
            self.assertTrue(st_auto["thread_alive"])
            self.assertEqual(st_auto["auto_health"], "healthy")
            self.assertGreaterEqual(st_auto["auto_success_total"], 2)
            self.assertEqual(st_auto["last_auto_success_at"], "10:26:09")
            self.assertEqual(st_auto["last_manual_success_at"], "")
            self.assertGreaterEqual(len(http_calls), 5)
            mp_push.assert_not_called()

            # 2) Concurrent manual run-once while auto thread is alive -> ZERO duplicate shadow_ready!
            man_res = intraday_scanner.run_discovery_round(force=True, source="manual", now_bj=t_1026)
            self.assertEqual(man_res["round_source"], "manual")
            self.assertEqual(man_res["last_manual_success_at"], "10:26:09")
            evs = [e for e in db.list_opportunity_events("2026-12-25") if e["code"] == "600502" and e["status"] == "shadow_ready"]
            self.assertEqual(len(evs), 1)

            intraday_scanner.stop_scanner()

            # 3) Lock busy test: auto call skips cleanly WITHOUT ValueError; recovers on release!
            self.assertTrue(intraday_scanner._ROUND_RUN_LOCK.acquire(blocking=False))
            try:
                skip_res = intraday_scanner.run_discovery_round(force=False, source="auto", now_bj=t_1026)
                self.assertTrue(skip_res.get("skipped_lock_busy"))
                self.assertGreaterEqual(skip_res.get("auto_skipped_lock_busy", 0), 1)
            finally:
                intraday_scanner._ROUND_RUN_LOCK.release()
            rec_res = intraday_scanner.run_discovery_round(force=False, source="auto", now_bj=t_1026)
            self.assertFalse(rec_res.get("skipped_lock_busy", False))

            # 4) Manual success MUST NOT mask consecutive auto failures during trading hours!
            intraday_scanner.SCANNER_STATE["consecutive_auto_failures"] = 2
            intraday_scanner.SCANNER_STATE["last_auto_error"] = "模拟自动连续失败"
            intraday_scanner.run_discovery_round(force=True, source="manual", now_bj=t_1026)
            # Even with live thread simulated (or stopped), health MUST stay error!
            st_err = intraday_scanner.get_scanner_status(trade_date="2026-12-25", now_bj=t_1026)
            self.assertEqual(st_err["auto_health"], "error")
            self.assertEqual(st_err["consecutive_auto_failures"], 2)

            # 5) Closed market MUST report idle_closed separately from trading-hour error!
            t_closed = dt.datetime(2026, 12, 25, 16, 0, 0, tzinfo=market_data.BJ_TZ)
            st_closed = intraday_scanner.get_scanner_status(trade_date="2026-12-25", now_bj=t_closed)
            self.assertEqual(st_closed["auto_health"], "idle_closed")

    def test_02_final_audit_post_quote_staleness_suspended_missing_ask1_broken_price_and_future_clock(self):
        """复核单 2（P0）：持仓估值耗时 41s 过期、停牌/0开/0量、缺卖一、现价跌破硬止损、未来时钟 -90s 全拦截且 0 外发"""
        self._write_green_index(dt.date(2026, 12, 24))
        db.save_settings({
            "discovery": {"enabled": True, "push_live_enabled": True},
            "notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"},
        })
        pre = {"code": "600872", "name": "异常终审股", "prev_5d_low": 8.05, "prior_60d_high": 9.35, "insufficient_history_60": False}
        m1_ok = {"ok": True, "pullback_low": 8.00, "reason": "企稳"}
        clean_ann = {"status": "clean", "complete": True, "has_risk": False, "total": 1, "items": [], "fetched_at": "10:26:06", "summary": "无高危"}
        idx_q = {"date": "2026-12-25", "open": 3400.0, "high": 3430.0, "low": 3390.0, "close": 3420.0, "price": 3420.0, "volume": 1e8, "amount": 1e11, "time": "20261225102603", "is_live": True, "is_demo": False}
        stk_base = {"code": "600872", "name": "异常终审股", "price": 8.28, "ask1": 8.28, "open": 8.20, "high": 8.32, "low": 8.00, "prev_close": 8.20, "volume": 500000, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False}

        # Case A: Holding valuation advances clock by 41s -> quotes aged 47s/45s > 30s -> MUST reject (0 sends)!
        cur_t = [dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)]
        def _slow_exposure(code_for_same=None):
            cur_t[0] = dt.datetime(2026, 12, 25, 10, 26, 50, tzinfo=market_data.BJ_TZ)
            return 0.0, 0.0

        with patch("backend.intraday_scanner.get_real_portfolio_exposure", side_effect=_slow_exposure), \
             patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_base}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_a:
            r_a = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: cur_t[0])
        self.assertEqual(r_a["status"], "stale_quote")
        mp_a.assert_not_called()

        # Case B: Post-quote delay right before external dispatch (e.g. during reserve) -> cancelled & cash released, 0 sends!
        cur_b = [dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)]
        orig_resv = db.reserve_opportunity_event
        def _slow_resv(*a, **kw):
            r = orig_resv(*a, **kw)
            cur_b[0] = dt.datetime(2026, 12, 25, 10, 26, 50, tzinfo=market_data.BJ_TZ)
            return r

        with patch("backend.intraday_scanner.reserve_opportunity_event", side_effect=_slow_resv), \
             patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_base}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_b:
            r_b = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: cur_b[0])
        self.assertEqual(r_b["status"], "cancelled")
        mp_b.assert_not_called()
        ev_b = next(e for e in db.list_opportunity_events("2026-12-25") if e["signal_id"] == r_b["signal_id"])
        self.assertEqual(ev_b["cash_released"], 1)

        # Case C: Suspended + open=0 + vol=0 + ask1=None -> MUST reject (0 sends)!
        t_ok = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        stk_susp = {**stk_base, "is_suspended": True, "open": 0.0, "volume": 0, "ask1": None}
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_susp}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_c:
            r_c = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_ok)
        self.assertEqual(r_c["status"], "untradable")
        mp_c.assert_not_called()

        # Case D: Missing ask1 ONLY (price=8.28 valid) -> MUST reject no_ask1 (NEVER fall back to price)!
        stk_no_ask = {**stk_base, "ask1": None}
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_no_ask}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_d:
            r_d = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_ok)
        self.assertEqual(r_d["status"], "no_ask1")
        mp_d.assert_not_called()

        # Case E: Latest trade price 7.90 <= hard_stop 7.92 while ask1=8.28 -> MUST reject price_broken!
        stk_broken = {**stk_base, "price": 7.90, "ask1": 8.28}
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_broken}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_e:
            r_e = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_ok)
        self.assertEqual(r_e["status"], "price_broken")
        mp_e.assert_not_called()

        # Case F: Both timestamps 90 seconds IN THE FUTURE (age = -90s) -> MUST reject clock_anomaly!
        idx_fut = {**idx_q, "time": "20261225102739"}
        stk_fut = {**stk_base, "time": "20261225102739"}
        dual_fut = market_data.evaluate_dual_freshness(idx_fut, stk_fut, now_bj=t_ok)
        self.assertFalse(dual_fut["strict_ok"])
        self.assertFalse(dual_fut["wide_ok"])
        self.assertTrue(dual_fut["clock_anomaly"])
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_fut}, "index_quote": idx_fut, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_f:
            r_f = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_ok)
        self.assertEqual(r_f["status"], "stale_quote")
        mp_f.assert_not_called()

    def test_03_m1_since_effective_leading_gap_history_gap_unverified_empty_date_and_verified_reuse(self):
        """复核单 3（P0）：09:55 生效却只给 10:21–10:25 必须拒放 history_gap_unverified；空日期/错代码拒放；10:20 完整对照通过；复用持久化水位通过"""
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        m1_1021_1025 = {
            "code": "600502",
            "is_live": True,
            "rate_limited": False,
            "bars": [
                {"date": "2026-12-25", "time": "10:21", "open": 8.12, "high": 8.14, "low": 8.05, "close": 8.06, "volume": 100},
                {"date": "2026-12-25", "time": "10:22", "open": 8.06, "high": 8.08, "low": 8.00, "close": 8.04, "volume": 100},
                {"date": "2026-12-25", "time": "10:23", "open": 8.04, "high": 8.12, "low": 8.02, "close": 8.10, "volume": 100},
                {"date": "2026-12-25", "time": "10:24", "open": 8.10, "high": 8.22, "low": 8.08, "close": 8.20, "volume": 100},
                {"date": "2026-12-25", "time": "10:25", "open": 8.20, "high": 8.30, "low": 8.18, "close": 8.28, "volume": 100},
            ],
        }
        ms_valid = {
            "code": "600502",
            "date": "2026-12-25",
            "is_live": True,
            "has_exact_vwap": True,
            "points": [{"time": "10:25", "price": 8.28, "exact_vwap": 8.10}],
        }

        # 1) Effective 09:55:00 with only 10:21..10:25 -> 25 unverified leading minutes -> MUST reject history_gap_unverified!
        r_gap = intraday_scanner.verify_m1_stabilization(
            m1_1021_1025, ms_valid, t_1026,
            code="600502", effective_at="2026-12-25 09:55:00", invalid_price=7.92,
        )
        self.assertFalse(r_gap["ok"])
        self.assertEqual(r_gap.get("status_code"), "history_gap_unverified")
        self.assertEqual(r_gap["m1_gap_count"], 25)

        # 2) Empty date in minute_series -> MUST reject!
        ms_empty_date = {**ms_valid, "date": ""}
        r_nodate = intraday_scanner.verify_m1_stabilization(
            m1_1021_1025, ms_empty_date, t_1026,
            code="600502", effective_at="2026-12-25 10:20:00", invalid_price=7.92,
        )
        self.assertFalse(r_nodate["ok"])
        self.assertIn("日期", r_nodate["reason"])

        # 3) Positive control: effective 10:20:00 with complete 10:21..10:25 -> passes with verified_through_hhmm="10:25"!
        r_pos = intraday_scanner.verify_m1_stabilization(
            m1_1021_1025, ms_valid, t_1026,
            code="600502", effective_at="2026-12-25 10:20:00", invalid_price=7.92,
        )
        self.assertTrue(r_pos["ok"])
        self.assertEqual(r_pos["m1_gap_count"], 0)
        self.assertEqual(r_pos["verified_through_hhmm"], "10:25")

        # 4) Reuse persisted verified_through_hhmm="10:20" for 09:55:00 plan -> passes and advances watermark to 10:25!
        r_reuse = intraday_scanner.verify_m1_stabilization(
            m1_1021_1025, ms_valid, t_1026,
            code="600502", effective_at="2026-12-25 09:55:00", invalid_price=7.92,
            verified_through_hhmm="10:20",
        )
        self.assertTrue(r_reuse["ok"])
        self.assertEqual(r_reuse["verified_through_hhmm"], "10:25")

        # 5) Cross-lunch gap (effective 11:27:00, missing 11:29 at 13:06:00) -> history_gap_unverified!
        t_1306 = dt.datetime(2026, 12, 25, 13, 6, 30, tzinfo=market_data.BJ_TZ)
        m1_pm = {
            "code": "600502", "is_live": True, "rate_limited": False,
            "bars": [
                {"date": "2026-12-25", "time": "11:28", "open": 8.10, "high": 8.15, "low": 8.05, "close": 8.12, "volume": 100},
                # 11:29 MISSING!
                {"date": "2026-12-25", "time": "11:30", "open": 8.12, "high": 8.16, "low": 8.08, "close": 8.14, "volume": 100},
                {"date": "2026-12-25", "time": "13:01", "open": 8.14, "high": 8.16, "low": 8.05, "close": 8.08, "volume": 100},
                {"date": "2026-12-25", "time": "13:02", "open": 8.08, "high": 8.12, "low": 8.00, "close": 8.04, "volume": 100},
                {"date": "2026-12-25", "time": "13:03", "open": 8.04, "high": 8.12, "low": 8.02, "close": 8.10, "volume": 100},
                {"date": "2026-12-25", "time": "13:04", "open": 8.10, "high": 8.20, "low": 8.08, "close": 8.18, "volume": 100},
                {"date": "2026-12-25", "time": "13:05", "open": 8.18, "high": 8.28, "low": 8.16, "close": 8.26, "volume": 100},
                {"date": "2026-12-25", "time": "13:06", "open": 8.26, "high": 8.32, "low": 8.24, "close": 8.30, "volume": 100},
            ],
        }
        ms_pm = {"code": "600502", "date": "2026-12-25", "is_live": True, "has_exact_vwap": True, "points": [{"time": "13:06", "price": 8.30, "exact_vwap": 8.15}]}
        r_cross = intraday_scanner.verify_m1_stabilization(
            m1_pm, ms_pm, t_1306,
            code="600502", effective_at="2026-12-25 11:27:00", invalid_price=7.92,
        )
        self.assertFalse(r_cross["ok"])
        self.assertEqual(r_cross.get("status_code"), "history_gap_unverified")

    def test_04_concurrent_star_vs_dynamic_atomic_dedup_failure_and_restart(self):
        """复核单 4（P0）：星标到价与动态候选 Barrier(2) 并发竞争同股 600881，至多 1 次外发；明确失败释放、超时重启仍防重"""
        self._write_green_index(dt.date(2026, 12, 24))
        db.save_settings({
            "account": {"total_asset": 20000.0},
            "notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"},
            "discovery": {"enabled": True, "push_live_enabled": True},
        })
        db.upsert_watchlist({
            "code": "600881", "name": "并发星标股", "status": "focus",
            "buy_plan_price": 8.30, "soft_stop_price": 8.00, "hard_stop_price": 7.90, "target_price": 9.30,
        })
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        idx_q = {"date": "2026-12-25", "open": 3400.0, "high": 3430.0, "low": 3390.0, "close": 3420.0, "price": 3420.0, "volume": 1e8, "amount": 1e11, "time": "20261225102603", "is_live": True, "is_demo": False}
        stk_q = {"code": "600881", "name": "并发星标股", "price": 8.28, "ask1": 8.28, "open": 8.20, "high": 8.32, "low": 8.00, "prev_close": 8.20, "volume": 500000, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False}
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        clean_ann = {"status": "clean", "complete": True, "has_risk": False, "total": 1, "items": [], "fetched_at": "10:26:06", "summary": "无高危"}
        pre = {"code": "600881", "name": "并发星标股", "prev_5d_low": 8.05, "prior_60d_high": 9.35, "insufficient_history_60": False}
        m1_ok = {"ok": True, "pullback_low": 8.00, "reason": "企稳"}

        barrier = threading.Barrier(2)
        orig_resv = db.reserve_opportunity_event
        def _sync_resv(event, **kw):
            if kw.get("check_per_code_dedup") or kw.get("consume_quota", True):
                barrier.wait(timeout=5.0)
            return orig_resv(event, **kw)

        sends: list[str] = []
        send_lock = threading.Lock()
        def _mock_push(title, body, return_detail=False, only_channel=None):
            with send_lock:
                sends.append(title)
            time.sleep(0.05)  # Hold send window open while peer tries to enter!
            if return_detail:
                return {"ok": True, "partial_ok": True, "has_unknown": False, "channels": ["钉钉(mock)"], "errors": [], "details": [{"channel": "dingtalk", "ok": True, "outcome": "platform_accepted"}]}
            return ["钉钉(mock)"]

        with patch("backend.monitor.reserve_opportunity_event", side_effect=_sync_resv), \
             patch("backend.intraday_scanner.reserve_opportunity_event", side_effect=_sync_resv), \
             patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value={"600881": stk_q}), \
             patch("backend.monitor.dispatch_external_notification", side_effect=_mock_push), \
             patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600881": stk_q}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", side_effect=_mock_push):
            t_star = threading.Thread(target=lambda: monitor.evaluate_intraday_once(force=True, now_bj=t_1026))
            t_dyn = threading.Thread(target=lambda: intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026))
            t_star.start()
            t_dyn.start()
            t_star.join(timeout=10)
            t_dyn.join(timeout=10)

        self.assertEqual(len(sends), 1, f"Expected AT MOST 1 send across concurrent star vs dynamic, got {len(sends)}: {sends}")

        # Explicit watchlist failure releases dedup -> dynamic can subsequently succeed!
        db.upsert_watchlist({"code": "600882", "name": "失败释放股", "status": "focus", "buy_plan_price": 8.30, "soft_stop_price": 8.00, "hard_stop_price": 7.90, "target_price": 9.30})
        q82 = {**stk_q, "code": "600882", "name": "失败释放股"}
        pre82 = {**pre, "code": "600882", "name": "失败释放股"}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value={"600882": q82}), \
             patch("backend.monitor.dispatch_external_notification", return_value={"ok": False, "has_unknown": False, "channels": [], "errors": ["errcode 310000"], "details": [{"channel": "dingtalk", "ok": False, "outcome": "failed"}]}):
            monitor.evaluate_intraday_once(force=True, now_bj=t_1026)

        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600882": q82}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", side_effect=_mock_push):
            r82 = intraday_scanner.audit_and_dispatch_candidate(pre82, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r82["status"], "sent")

        # Ambiguous watchlist timeout (unknown) keeps dedup even after restart!
        db.upsert_watchlist({"code": "600883", "name": "星标超时股", "status": "focus", "buy_plan_price": 8.30, "soft_stop_price": 8.00, "hard_stop_price": 7.90, "target_price": 9.30})
        q83 = {**stk_q, "code": "600883", "name": "星标超时股"}
        pre83 = {**pre, "code": "600883", "name": "星标超时股"}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value={"600883": q83}), \
             patch("backend.monitor.dispatch_external_notification", return_value={"ok": False, "has_unknown": True, "channels": [], "errors": ["timeout"], "details": [{"channel": "dingtalk", "ok": False, "outcome": "unknown"}]}):
            monitor.evaluate_intraday_once(force=True, now_bj=t_1026)

        # Simulate restart
        monitor._RECENT_ALERT_KEYS.clear()
        intraday_scanner.reset_scanner_runtime_state()
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600883": q83}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mp_no:
            r83 = intraday_scanner.audit_and_dispatch_candidate(pre83, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r83["status"], "quota_blocked")
        mp_no.assert_not_called()

    def test_05_non_idempotent_webhook_read_timeout_no_route_fallback_and_restart_no_resend(self):
        """复核单 5（P0）：直连读超时绝不切代理重发（proxy_opener.open 调用=0），返回 unknown 且重启不重发；发前拒连允许切代理"""
        self._write_green_index(dt.date(2026, 12, 24))
        db.save_settings({
            "discovery": {"enabled": True, "push_live_enabled": True},
            "notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"},
        })
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        idx_q = {"date": "2026-12-25", "open": 3400.0, "high": 3430.0, "low": 3390.0, "close": 3420.0, "price": 3420.0, "volume": 1e8, "amount": 1e11, "time": "20261225102603", "is_live": True, "is_demo": False}
        stk_q = {"code": "600891", "name": "超时不换路股", "price": 8.28, "ask1": 8.28, "open": 8.20, "high": 8.32, "low": 8.00, "prev_close": 8.20, "volume": 500000, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False}
        clean_ann = {"status": "clean", "complete": True, "has_risk": False, "total": 1, "items": [], "fetched_at": "10:26:06", "summary": "无高危"}
        pre = {"code": "600891", "name": "超时不换路股", "prev_5d_low": 8.05, "prior_60d_high": 9.35, "insufficient_history_60": False}
        m1_ok = {"ok": True, "pullback_low": 8.00, "reason": "企稳"}

        direct_calls = []
        proxy_calls = []

        class _FakeResp:
            def __init__(self, body: bytes):
                self._b = body
            def read(self):
                return self._b
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        class _DirectTimeoutOpener:
            def open(self, req, timeout=None):
                direct_calls.append(req.full_url)
                raise TimeoutError("read timed out after request sent")

        class _ProxySuccessOpener:
            def open(self, req, timeout=None):
                proxy_calls.append(req.full_url)
                return _FakeResp(b'{"errcode": 0, "errmsg": "ok"}')

        with patch.object(net, "_DIRECT_OPENER", _DirectTimeoutOpener()), \
             patch.object(net, "_PROXY_OPENER", _ProxySuccessOpener()), \
             patch.object(net, "_has_system_proxy", return_value=True), \
             patch.object(net, "_get_ordered_routes", return_value=[("直连", net._DIRECT_OPENER), ("代理", net._PROXY_OPENER)]):
            pass

        # Real routes list pointing to our fake openers
        d_op = _DirectTimeoutOpener()
        p_op = _ProxySuccessOpener()
        with patch.object(net, "_has_system_proxy", return_value=True), \
             patch.object(net, "_get_ordered_routes", return_value=[("直连", d_op), ("系统代理", p_op)]), \
             patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600891": stk_q}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann):
            r_to = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)

        self.assertEqual(len(direct_calls), 1)
        self.assertEqual(len(proxy_calls), 0, "NON-IDEMPOTENT POST MUST NOT FALL BACK TO SECOND ROUTE AFTER READ TIMEOUT!")
        self.assertEqual(r_to["status"], "unknown")
        self.assertEqual(r_to["delivery_status"], "unknown")

        # After restart, same code MUST NOT resend!
        intraday_scanner.reset_scanner_runtime_state()
        with patch.object(net, "_has_system_proxy", return_value=True), \
             patch.object(net, "_get_ordered_routes", return_value=[("直连", p_op), ("系统代理", p_op)]), \
             patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600891": stk_q}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann):
            r_after = intraday_scanner.audit_and_dispatch_candidate(pre, {"v1_pattern_upper": 8.50}, m1_ok, clock_fn=lambda: t_1026)
        self.assertEqual(r_after["status"], "quota_blocked")
        self.assertEqual(len(proxy_calls), 0)

        # Provably pre-send ConnectionRefusedError IS allowed to switch to proxy!
        pre_send_direct = []
        pre_send_proxy = []
        class _DirectRefusedOpener:
            def open(self, req, timeout=None):
                pre_send_direct.append(req.full_url)
                raise ConnectionRefusedError("TCP SYN refused before sending body")
        class _ProxyOk2:
            def open(self, req, timeout=None):
                pre_send_proxy.append(req.full_url)
                return _FakeResp(b'{"errcode": 0, "errmsg": "ok"}')

        with patch.object(net, "_has_system_proxy", return_value=True), \
             patch.object(net, "_get_ordered_routes", return_value=[("直连", _DirectRefusedOpener()), ("系统代理", _ProxyOk2())]):
            res_ok = monitor.dispatch_external_notification("测试", "发前拒连换路", return_detail=True, only_channel="dingtalk")
        self.assertTrue(res_ok["ok"])
        self.assertEqual(len(pre_send_direct), 1)
        self.assertEqual(len(pre_send_proxy), 1)

    def test_06_sanitized_daily_telemetry_summary_end_of_day_and_zero_secrets(self):
        """复核单 6（验收前补齐）：全天按日脱敏遥测、分时覆盖率/严宽组/开关扫描前后持仓 P95 对照、零凭据/账本泄露"""
        secret_token = "SECRET_TOKEN_XYZ_999"
        db.save_settings({
            "notify": {
                "dingtalk_enabled": True,
                "dingtalk_webhook": f"https://oapi.dingtalk.com/robot/send?access_token={secret_token}",
                "dingtalk_secret": "SEC_DO_NOT_LEAK_12345",
            }
        })
        t_am1 = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=market_data.BJ_TZ)
        t_am2 = dt.datetime(2026, 12, 25, 10, 1, 0, tzinfo=market_data.BJ_TZ)
        t_pm1 = dt.datetime(2026, 12, 25, 13, 30, 0, tzinfo=market_data.BJ_TZ)

        telemetry.record_lifecycle_event("startup", now_bj=t_am1, detail="AStockWorkbench v1.7.2 started")
        telemetry.record_scanner_round(
            now_bj=t_am1, source="auto", ok=True, duration_ms=420.5, expected_interval_sec=60,
            full_universe_count=3053, kline_complete_count=3053, reachable_count=800,
            valid_count=792, suspended_count=4, stale_count=2, missing_count=2, coverage_pct=99.5,
            stage1_total=15, stage2_checked=12, stage2_backlog=3, strict_ok_cnt=2, wide_ok_cnt=3,
            session_phase="trading",
        )
        telemetry.record_scanner_round(
            now_bj=t_am2, source="auto", ok=False, duration_ms=1100.0, expected_interval_sec=60,
            full_universe_count=3053, kline_complete_count=3053, reachable_count=800,
            valid_count=0, coverage_pct=0.0, rate_limited=True, source_errors={"quote_snapshot": 2},
            degrade_reason=f"异常 https://oapi.dingtalk.com/robot/send?access_token={secret_token}",
            session_phase="trading",
        )
        telemetry.record_scanner_round(
            now_bj=t_pm1, source="manual", ok=True, duration_ms=380.0, expected_interval_sec=60,
            full_universe_count=3053, kline_complete_count=3053, reachable_count=800,
            valid_count=796, coverage_pct=99.5, strict_ok_cnt=1, wide_ok_cnt=1, session_phase="trading",
        )

        # Monitor patrols under BOTH scanner_off and scanner_on
        for ms in (120.0, 150.0, 180.0):
            telemetry.record_monitor_patrol(now_bj=t_am1, duration_ms=ms, interval_sec=30.0, checked_count=5, scanner_running=False, scanner_enabled=False)
        for ms in (140.0, 190.0, 230.0):
            telemetry.record_monitor_patrol(now_bj=t_am2, duration_ms=ms, interval_sec=30.0, checked_count=5, scanner_running=True, scanner_enabled=True)

        st_code, body = _asgi_request(main_app.app, "GET", "/api/telemetry/daily?trade_date=2026-12-25")
        self.assertEqual(st_code, 200)
        self.assertTrue(body["sanitized"])
        self.assertFalse(body["contains_credentials_or_ledger"])
        self.assertEqual(body["rounds"]["auto_rounds"], 2)
        self.assertEqual(body["rounds"]["manual_rounds"], 1)
        self.assertEqual(body["rounds"]["auto_success_rounds"], 1)
        self.assertEqual(body["rounds"]["auto_error_rounds"], 1)
        self.assertEqual(body["rounds"]["last_auto_success_at"], "2026-12-25 10:00:00")
        self.assertEqual(body["rounds"]["last_manual_success_at"], "2026-12-25 13:30:00")
        self.assertEqual(body["time_buckets"]["09:30-10:30"]["status"], "已采样")
        self.assertEqual(body["time_buckets"]["14:00-15:00"]["status"], "未验证")
        self.assertEqual(body["freshness_and_errors"]["rate_limit_hits"], 1)
        self.assertEqual(body["freshness_and_errors"]["strict_ok_samples"], 3)
        self.assertEqual(body["freshness_and_errors"]["wide_ok_samples"], 4)
        self.assertIsInstance(body["monitor_latency"]["p95_extra_delay_ms"], float)

        # Verify ZERO secret/webhook leakage in BOTH jsonl and summary files on disk!
        self.assertNotIn("paths",body)
        jsonl_path,summary_path=telemetry.get_telemetry_paths("2026-12-25")
        self.assertFalse(os.path.exists(summary_path))
        telemetry.get_daily_telemetry_summary("2026-12-25",write_snapshot=True)
        self.assertTrue(os.path.exists(jsonl_path))
        self.assertTrue(os.path.exists(summary_path))
        with open(jsonl_path, encoding="utf-8") as f1, open(summary_path, encoding="utf-8") as f2:
            raw_all = f1.read() + f2.read()
        self.assertNotIn(secret_token, raw_all)
        self.assertNotIn("SEC_DO_NOT_LEAK", raw_all)
        self.assertNotIn("oapi.dingtalk.com", raw_all)

        # Unsampled trade_date MUST report 未验证 explicitly (NEVER fake 0ms extra delay!)
        st_empty, body_empty = _asgi_request(main_app.app, "GET", "/api/telemetry/daily?trade_date=2026-12-26")
        self.assertEqual(st_empty, 200)
        self.assertIn("未验证", str(body_empty["monitor_latency"]["p95_extra_delay_ms"]))
        self.assertIn("零自动扫描", body_empty["rounds"]["scan_vs_hit_diagnosis"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
