"""v1.9.3.1 GPT Cross-Audit Patch Regression Tests (P0-1 through P0-6)."""

import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401 - ensures isolated test root

from backend import (
    db,
    feature_store as fs_mod,
    forecast_scheduler as sched_mod,
    intraday_scanner as scan_mod,
    market_data as md_mod,
    minute_archive as ma_mod,
    monitor as mon_mod,
    storage as storage_mod,
    trade_plan as tp_mod,
)
import upgrade_inplace


def _bj(date_str: str, h: int, m: int, s: int = 0) -> dt.datetime:
    y, mo, d = [int(x) for x in date_str.split("-")]
    return dt.datetime(y, mo, d, h, m, s, tzinfo=md_mod.BJ_TZ)


def _synth_bars(n: int = 90, base: float = 10.0) -> list[dict]:
    bars = []
    cur = dt.date(2026, 7, 1)
    p = base
    while len(bars) < n:
        if cur.weekday() < 5:
            p = round(p + 0.02, 2)
            bars.append(
                {
                    "date": cur.isoformat(),
                    "open": round(p - 0.05, 2),
                    "high": round(p + 0.15, 2),
                    "low": round(p - 0.15, 2),
                    "close": p,
                    "volume": 200000,
                    "amount": round(200000 * p, 2),
                }
            )
        cur += dt.timedelta(days=1)
    return bars


class V1931AuditPatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = os.path.join(self._tmp.name, "test_v1931.db")
        db.init_db()
        mon_mod._RECENT_ALERT_KEYS.clear()
        scan_mod.reset_scanner_runtime_state()
        sched_mod._SCHED_STATE["last_fs_auto_day"] = ""
        sched_mod._SCHED_STATE["last_fs_auto_success_day"] = ""
        sched_mod._SCHED_STATE["fs_retry_day"] = ""
        sched_mod._SCHED_STATE["fs_retry_count"] = 0
        sched_mod._SCHED_STATE["fs_last_attempt_ts"] = 0.0
        sched_mod._SCHED_STATE["m1_errors"] = []

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_p0_1_and_p0_2_red_isolation_zero_cash_zero_quota_countertrend_plan_and_light_flip_reverify(self):
        """P0-1 & P0-2: 红灯观察不占正式额度、不占正式资金、不写 READY、变灯不自动升级而须完整重检。"""
        day = "2026-12-30"
        now_red = _bj(day, 10, 20, 0)
        now_green = _bj(day, 10, 20, 10)  # still within 30s expiry of red observation!
        pre = {
            "code": "600701",
            "name": "逆势测",
            "sector": "专用设备",
            "prev_5d_low": 8.65,
            "prior_60d_high": 10.80,
            "insufficient_history_60": False,
        }
        stage1 = {"v1_pattern_upper": 9.40, "v1_pattern_lower": 8.85}
        m1_res = {"ok": True, "pullback_low": 8.60, "last_bar_time": "10:19", "reason": "回踩后3根完整分钟线未破低点"}
        red_mkt = {
            "level": "red", "light": "红灯", "v1_eligible": False, "entry_blocked": True,
            "freshness": "intraday_live", "is_intraday": True, "ma_relation": "跌破MA20与MA60",
            "prev_close": {"light": "红灯"},
        }
        green_mkt = {
            "level": "green", "light": "绿灯", "v1_eligible": True, "entry_blocked": False,
            "freshness": "intraday_live", "is_intraday": True, "ma_relation": "站上MA20与MA60",
            "prev_close": {"light": "红灯"},
        }
        clean_ann = {"status": "clean", "complete": True, "has_risk": False, "total": 0, "items": [], "fetched_at": "10:19:55", "summary": "无高危"}
        q_red = {
            "rate_limited": False,
            "index_quote": {"code": "000001", "price": 3100.0, "is_live": True, "is_demo": False, "time": "20261230101958"},
            "quotes": {
                "600701": {
                    "code": "600701", "name": "逆势测", "price": 9.10, "ask1": 9.10, "bid1": 9.09,
                    "open": 9.05, "high": 9.15, "low": 8.95, "prev_close": 9.00, "volume": 50000,
                    "is_live": True, "is_demo": False, "is_suspended": False, "time": "20261230101958",
                }
            },
        }
        q_green = {
            "rate_limited": False,
            "index_quote": {"code": "000001", "price": 3350.0, "is_live": True, "is_demo": False, "time": "20261230102008"},
            "quotes": {
                "600701": {
                    **q_red["quotes"]["600701"],
                    "time": "20261230102008",
                }
            },
        }

        # 1) Audit under RED light (shadow mode)
        with patch.object(scan_mod, "fetch_recent_announcements", return_value=clean_ann), \
             patch.object(scan_mod, "fetch_live_quotes_strict", return_value=q_red), \
             patch.object(scan_mod, "get_market_thermometer", return_value=red_mkt), \
             patch.object(scan_mod, "get_real_portfolio_exposure", return_value=(0.0, 0.0)):
            r_red = scan_mod.audit_and_dispatch_candidate(pre, stage1, m1_res, now_dt=now_red, strategy_id="v1_ultrashort")

        self.assertTrue(r_red["ok"])
        self.assertEqual(r_red["status"], "countertrend_shadow")
        self.assertFalse(r_red["formal_allowed"])
        self.assertTrue(r_red["red_countertrend"])
        # Zero formal quota & zero formal reserved cash consumed!
        q_usage = db.get_quota_usage(day, include_shadow=True)
        self.assertEqual(q_usage["total_used"], 0)
        self.assertEqual(q_usage["observation_used"], 1)
        res_cash, res_items = db.get_active_reserved_cash(day, include_shadow=True)
        self.assertEqual(res_cash, 0.0)
        self.assertEqual(res_items, [])

        # Persisted trade_plan_version MUST be COUNTERTREND_OBSERVED, formal_allowed=False, shares=0 (NEVER READY!)
        frozen = tp_mod.current_version("600701", day)
        self.assertIsNotNone(frozen)
        self.assertEqual(frozen["status"], "COUNTERTREND_OBSERVED")
        self.assertFalse(frozen["formal_allowed"])
        self.assertTrue(frozen["red_countertrend"])
        self.assertEqual(frozen["shares"], 0)

        # 2) Flip market RED -> GREEN: assessment() MUST NOT auto-upgrade old COUNTERTREND_OBSERVED!
        with patch.object(tp_mod.st, "get_shared_market_state", return_value={**green_mkt, "live_quote": q_green["index_quote"]}), \
             patch.object(tp_mod.quotes, "recent", return_value={"600701": q_green["quotes"]["600701"]}):
            assess = tp_mod.assessment("600701", now=now_green)
        self.assertFalse(assess["executable"])
        self.assertEqual(assess["formal_shares"], 0)
        self.assertTrue(assess["reverify_required"])
        self.assertIn("REVERIFY_REQUIRED", assess["reasons"])

        # 3) Full fresh re-audit under GREEN light succeeds & creates a brand-new READY formal plan!
        with patch.object(scan_mod, "fetch_recent_announcements", return_value=clean_ann), \
             patch.object(scan_mod, "fetch_live_quotes_strict", return_value=q_green), \
             patch.object(scan_mod, "get_market_thermometer", return_value=green_mkt), \
             patch.object(scan_mod, "get_real_portfolio_exposure", return_value=(0.0, 0.0)):
            r_green = scan_mod.audit_and_dispatch_candidate(pre, stage1, m1_res, now_dt=now_green, strategy_id="v1_ultrashort")
        self.assertTrue(r_green["ok"])
        self.assertEqual(r_green["status"], "shadow_ready")
        self.assertTrue(r_green["formal_allowed"])
        self.assertFalse(r_green["red_countertrend"])
        frozen2 = tp_mod.current_version("600701", day)
        self.assertEqual(frozen2["status"], "READY")
        self.assertTrue(frozen2["formal_allowed"])
        self.assertGreater(frozen2["shares"], 0)

    def test_p0_3_protection_window_observations_and_lunch_silence(self):
        """P0-3: 09:25竞价观察、09:30-09:55早盘观察、14:50后尾盘观察独立播报且不冒充正式入场；午休严格静默。"""
        day = "2026-12-30"
        db.upsert_watchlist(
            {
                "code": "600702", "name": "时段观察测", "status": "focus",
                "buy_plan_price": 10.00, "soft_stop_price": 9.50,
                "hard_stop_price": 9.20, "target_price": 11.50,
            }
        )
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        ok_push = {"ok": True, "partial_ok": True, "channels": [], "errors": [], "details": []}

        def _run_at(h, m, q_hhmmss):
            t = _bj(day, h, m, 0)
            q = {
                "600702": {
                    "code": "600702", "name": "时段观察测", "price": 9.95, "open": 10.00,
                    "high": 10.02, "low": 9.90, "prev_close": 10.00, "volume": 10000,
                    "is_live": True, "is_demo": False, "time": f"20261230{q_hhmmss}",
                }
            }
            with patch.object(mon_mod, "get_market_thermometer", return_value=green_mkt), \
                 patch.object(mon_mod, "fetch_realtime_quotes", return_value=q), \
                 patch.object(mon_mod, "dispatch_external_notification", return_value=ok_push):
                return mon_mod.evaluate_intraday_once(force=True, now_bj=t)

        r_auc = _run_at(9, 27, "092655")
        self.assertTrue(any(a["alert_type"] == "obs_auction" for a in r_auc["new_alerts"]))
        self.assertFalse(any(a["alert_type"] == "buy_hit" for a in r_auc["new_alerts"]))

        r_morn = _run_at(9, 42, "094155")
        self.assertTrue(any(a["alert_type"] == "obs_morning" for a in r_morn["new_alerts"]))
        self.assertFalse(any(a["alert_type"] == "buy_hit" for a in r_morn["new_alerts"]))

        # Lunch break MUST remain silent even with force=True!
        r_lunch = _run_at(12, 15, "112958")
        self.assertEqual(r_lunch["new_alerts"], [])

        # Formal window 10:05 fires formal buy_hit cleanly (not blocked by earlier observation alerts!)
        r_formal = _run_at(10, 5, "100455")
        self.assertTrue(any(a["alert_type"] == "buy_hit" for a in r_formal["new_alerts"]))

        # Tail window 14:53 fires obs_tail (not buy_hit!)
        mon_mod._RECENT_ALERT_KEYS.clear()
        r_tail = _run_at(14, 53, "145255")
        self.assertTrue(any(a["alert_type"] == "obs_tail" for a in r_tail["new_alerts"]))
        self.assertFalse(any(a["alert_type"] == "buy_hit" for a in r_tail["new_alerts"]))

    def test_p0_4_null_amount_vs_zero_cumulative_diff_real_window_and_m1_error_logging(self):
        """P0-4: 缺失成交额存NULL、真0存0.0、聚合不造伪完整成交额、未来分钟不计故障、采集异常记日志。"""
        day = "2026-12-30"
        rows = [
            {"time": "09:31", "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.05, "volume": 100, "amount": 0.0},
            {"time": "09:32", "open": 10.05, "high": 10.1, "low": 10.0, "close": 10.08, "volume": 100, "amount": None},
            {"time": "09:33", "open": 10.08, "high": 10.12, "low": 10.0, "close": 10.10, "volume": 100, "amount": 10100.0},
            {"time": "09:34", "open": 10.10, "high": 10.15, "low": 10.05, "close": 10.12, "volume": 100, "amount": 10120.0},
            {"time": "09:35", "open": 10.12, "high": 10.16, "low": 10.10, "close": 10.14, "volume": 100, "amount": 10140.0},
        ]
        ma_mod.archive_bars("600703", day, rows)
        stored = ma_mod.get_bars("600703", day)
        self.assertEqual(stored[0]["amount"], 0.0)
        self.assertIsNone(stored[1]["amount"])  # Missing amount MUST stay NULL, never 0.0!

        agg5 = ma_mod.aggregate_bars("600703", day, 5)
        self.assertEqual(len(agg5), 1)
        self.assertTrue(agg5[0]["complete"])
        self.assertFalse(agg5[0]["amount_complete"])
        self.assertIsNone(agg5[0]["amount"])  # Never emit partial fake amount!

        # Cumulative amount differencing
        cum_rows = [
            {"date": day, "time": "09:31", "cum_amount": 5000.0},
            {"date": day, "time": "09:32", "cum_amount": 8500.0},
            {"date": "2026-12-29", "time": "09:33", "cum_amount": 9000.0},  # date mismatch -> must stay None
        ]
        derived = ma_mod.derive_amount_from_cumulative(cum_rows, day)
        self.assertEqual(derived[0]["amount"], 5000.0)
        self.assertEqual(derived[1]["amount"], 3500.0)
        self.assertIsNone(derived[2].get("amount"))

        # Future minutes MUST NOT count as collection faults!
        ma_mod.record_monitor_window("600703", day, "09:31", expected_end_hhmm="15:00")
        comp = ma_mod.day_completeness("600703", day, now_bj=_bj(day, 9, 35, 10))
        self.assertEqual(comp["expected_bars"], 5)
        self.assertEqual(comp["expected_window_completeness_pct"], 100.0)
        self.assertEqual(comp["missing_intervals"], [])
        self.assertGreater(comp["future_bars_excluded"], 200)

        # Minute fetch exception MUST be recorded in scheduler error log (not silent pass!)
        def _boom(_code):
            raise RuntimeError("模拟分钟接口超时")

        with patch.object(md_mod, "load_stock_bars", return_value=(_synth_bars(80), False)), \
             patch.object(md_mod, "load_index_bars", return_value=(_synth_bars(80, 3200.0), False)):
            sched_mod.run_forecast_cycle(
                now_bj=_bj(day, 10, 10, 0),
                codes_override=["600703"],
                quotes_override={},
                samples_override=[],
                minutes_fetcher=_boom,
            )
        self.assertTrue(any("模拟分钟接口超时" in e["error"] for e in sched_mod._SCHED_STATE["m1_errors"]))

    def test_p0_5_empty_targets_postclose_feature_store_and_retry_after_failure(self):
        """P0-5: 空持仓/空盯盘池时 15:45 后仍执行全市场特征库更新；失败后有限重试直到成功。"""
        day = "2026-12-30"
        bars = _synth_bars(80)
        call_cnt = {"n": 0}

        def _flaky_build(s_map, index_bars=None, sector_map=None):
            call_cnt["n"] += 1
            if call_cnt["n"] == 1:
                raise RuntimeError("首次写库临时忙")
            return {"inserted": 10}

        with patch.object(md_mod, "list_local_stock_codes", return_value=["600701"]), \
             patch.object(md_mod, "load_stock_bars", return_value=(bars, False)), \
             patch.object(md_mod, "load_index_bars", return_value=(_synth_bars(80, 3200.0), False)), \
             patch.object(fs_mod, "build_or_update_store", side_effect=_flaky_build):
            # 1) Empty targets (no holdings, no watchlist) at 15:50 -> triggers & fails first time
            r1 = sched_mod.run_forecast_cycle(
                now_bj=_bj(day, 15, 50, 0), codes_override=[], sync_feature_store=True, fs_retry_backoff_sec=0.0
            )
            self.assertEqual(r1["actions"]["feature_store_auto"], 1)
            self.assertEqual(call_cnt["n"], 1)
            self.assertNotEqual(sched_mod._SCHED_STATE["last_fs_auto_success_day"], day)

            # 2) Second attempt retries and succeeds!
            r2 = sched_mod.run_forecast_cycle(
                now_bj=_bj(day, 15, 53, 0), codes_override=[], sync_feature_store=True, fs_retry_backoff_sec=0.0
            )
            self.assertEqual(r2["actions"]["feature_store_auto"], 1)
            self.assertEqual(call_cnt["n"], 2)
            self.assertEqual(sched_mod._SCHED_STATE["last_fs_auto_success_day"], day)

            # 3) Third attempt after success does NOT re-run same day!
            r3 = sched_mod.run_forecast_cycle(
                now_bj=_bj(day, 16, 0, 0), codes_override=[], sync_feature_store=True, fs_retry_backoff_sec=0.0
            )
            self.assertEqual(r3["actions"]["feature_store_auto"], 0)
            self.assertEqual(call_cnt["n"], 2)

    def test_p0_6_upgrade_data_home_parity_dual_db_rejection_hash_check_and_forensic_rollback(self):
        """P0-6: 路径解析与主程序完全一致、双库拒绝盲选、账本ID+内容SHA256校验、异常回滚先保全现场。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "new_v1931"
            dst = root / "old_app"
            d_txt = root / "from_txt"
            d_env = root / "from_env"
            for p in (src, dst, d_txt, d_env):
                p.mkdir()
            (dst / "data_home.txt").write_text(str(d_txt), encoding="utf-8")

            # 1) ASTOCK_DATA_HOME overrides data_home.txt identically in storage.py and upgrade_inplace.py
            with patch.dict(os.environ, {"ASTOCK_DATA_HOME": str(d_env)}):
                self.assertEqual(
                    storage_mod.resolve_data_home(dst, ignore_test_root=True),
                    upgrade_inplace._resolve_data_home(dst),
                )
                self.assertEqual(upgrade_inplace._resolve_data_home(dst), d_env.resolve())

            # 2) Ambiguous dual workbench.db (root AND storage/) MUST be refused!
            (d_txt / "workbench.db").write_bytes(b"root")
            (d_txt / "storage").mkdir()
            (d_txt / "storage" / "workbench.db").write_bytes(b"sub")
            with self.assertRaises(ValueError) as ctx:
                upgrade_inplace._locate_active_db(d_txt)
            self.assertIn("禁止盲选", str(ctx.exception))
            (d_txt / "storage" / "workbench.db").unlink()
            (d_txt / "workbench.db").unlink()

            # 3) Silent row mutation (same row count!) MUST be caught by SHA-256 hash & preserve failed state before restore!
            (src / "app.py").write_text("# v1.9.3.1\n", encoding="utf-8")
            (dst / "app.py").write_text("# v1.9.3\n", encoding="utf-8")
            live_db = d_txt / "workbench.db"
            with sqlite3.connect(str(live_db)) as c:
                c.execute("CREATE TABLE ledger_identity (id TEXT)")
                c.execute("INSERT INTO ledger_identity VALUES ('11111111222233334444555566667777')")
                c.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY, code TEXT, buy_price REAL)")
                c.execute("INSERT INTO trades VALUES (1, '600701', 10.50)")
                c.commit()

            def _tamper_schema(conn):
                conn.execute("UPDATE trades SET buy_price = 99.99 WHERE id = 1")
                conn.commit()

            with patch.object(fs_mod, "ensure_schema", side_effect=_tamper_schema):
                with self.assertRaises(RuntimeError) as ctx2:
                    upgrade_inplace.upgrade_inplace(src, dst)
            self.assertIn("内容哈希发生变化", str(ctx2.exception))
            self.assertIn("异常现场已先保全", str(ctx2.exception))

            # Verify original clean DB was restored AND mutated forensic DB was preserved!
            with sqlite3.connect(str(live_db)) as c:
                price_restored = c.execute("SELECT buy_price FROM trades WHERE id = 1").fetchone()[0]
            self.assertEqual(price_restored, 10.50)
            preserved_dbs = list((d_txt / "backups").rglob("failed_state_preserved/workbench.db"))
            self.assertEqual(len(preserved_dbs), 1)
            with sqlite3.connect(str(preserved_dbs[0])) as c:
                price_preserved = c.execute("SELECT buy_price FROM trades WHERE id = 1").fetchone()[0]
            self.assertEqual(price_preserved, 99.99)


if __name__ == "__main__":
    unittest.main()
