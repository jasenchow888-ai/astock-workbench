"""A股选股与盯盘工作台 v1.7.0 全量隔离回归测试（覆盖 GPT v0.4 验收稿全部核心条款）

铁律：
- 100% 离线隔离：全部使用临时 SQLite、临时目录、虚拟行情/分钟K线/公告与模拟推送；
- 严禁读取或修改真实 storage/、真实账本、邮箱授权码或 Webhook，严禁发出真实网络请求。
"""
import csv
import datetime as dt
import os
import shutil
import statistics
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests import isolation
import app as main_app
from backend import db, intraday_scanner, market_data, monitor, net, strategies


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
    open_p: float = 10.0,
    high_p: float = 10.10,
    low_p: float = 9.90,
    close_p: float = 10.0,
    volume: float = 100000.0,
    amount: float | None = 100_000_000.0,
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
            w.writerow([b["date"], b["open"], b["high"], b["low"], b["close"], b["volume"], "" if b.get("amount") is None else b["amount"]])


class IsolatedV170TestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="astock_v170_test_")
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

        # Hard offline network guard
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

    def _write_index(self, end_date: dt.date, closes: list[float] | None = None):
        n = len(closes) if closes else 70
        dates = _make_trading_dates(end_date, n)
        bars = []
        for i, ds in enumerate(dates):
            c = closes[i] if closes else (3200.0 + i * 3.0)
            bars.append({"date": ds, "open": c - 5, "high": c + 10, "low": c - 10, "close": c, "volume": 1e8, "amount": 1e11})
        _write_kline_csv(market_data.INDEX_CSV, bars)
        return dates


class TestV170CoreRules(IsolatedV170TestCase):
    def test_01_gpt_sec2_exact_one_cent_ceiling_and_plan_a_structural_rules(self):
        """验证 GPT v0.4 第 2 节逐分边界（8.28 / 8.35 / 8.36）与方案 A 结构止损 3%~7.5% 及前高约束"""
        acct = db.get_settings()["account"]

        # Exact 1-cent boundary from GPT Section 2: hard=7.92, target=9.26, 100 shares
        m828 = strategies._eval_lot_metrics(8.28, 8.06, 7.92, 9.26, 100, 2.5, True, 1.5, 80.0)
        m835 = strategies._eval_lot_metrics(8.35, 8.09, 7.92, 9.26, 100, 2.5, True, 1.5, 80.0)
        m836 = strategies._eval_lot_metrics(8.36, 8.10, 7.92, 9.26, 100, 2.5, True, 1.5, 80.0)
        self.assertAlmostEqual(m828["hard_net_loss"], 46.41, places=2)
        self.assertAlmostEqual(m828["target_net_profit"], 87.52, places=2)
        self.assertAlmostEqual(m828["exact_rr"], 1.8858, places=4)
        self.assertTrue(m828["risk_ok"] and m828["rr_ok"])

        self.assertAlmostEqual(m835["hard_net_loss"], 53.41, places=2)
        self.assertAlmostEqual(m835["target_net_profit"], 80.52, places=2)
        self.assertAlmostEqual(m835["exact_rr"], 1.5076, places=4)
        self.assertTrue(m835["risk_ok"] and m835["rr_ok"])

        self.assertAlmostEqual(m836["hard_net_loss"], 54.41, places=2)
        self.assertAlmostEqual(m836["target_net_profit"], 79.52, places=2)
        self.assertAlmostEqual(m836["exact_rr"], 1.4615, places=4)
        self.assertTrue(m836["risk_ok"])
        self.assertFalse(m836["rr_ok"])

        # Ceiling finder MUST return exact 8.35, and min(8.35, pattern_upper=8.32) == 8.32!
        ceil = strategies.compute_max_buy_price_ceiling(7.92, 9.26, 100, acct, available_cash=7708.0)
        self.assertAlmostEqual(ceil["rr_fee_max_buy"], 8.35, places=2)
        self.assertAlmostEqual(ceil["max_buy_price"], 8.35, places=2)
        ceil_pat = strategies.compute_max_buy_price_ceiling(7.92, 9.26, 100, acct, available_cash=7708.0, pattern_upper_bound=8.329)
        self.assertAlmostEqual(ceil_pat["max_buy_price"], 8.32, places=2)

        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False}

        # Valid Plan A: pullback_low=8.00, prev_5d_low=8.05 -> floor(8.00*0.99)=7.92; prior_60d_high=9.35 -> round(9.35*0.99)=9.26
        sp_ok = strategies.build_structural_opportunity_plan(
            buy_price=8.28,
            pullback_low=8.00,
            prev_5d_low=8.05,
            prior_60d_high=9.35,
            insufficient_history_60=False,
            acct_cfg=acct,
            available_cash=7708.0,
            market=green_mkt,
        )
        self.assertTrue(sp_ok["eligible"])
        self.assertAlmostEqual(sp_ok["hard_stop"], 7.92, places=2)
        self.assertAlmostEqual(sp_ok["target_price"], 9.26, places=2)
        self.assertAlmostEqual(sp_ok["max_buy_price"], 8.35, places=2)
        self.assertAlmostEqual(sp_ok["stop_width_pct"], 4.35, places=2)

        # Too narrow (<3.0%): pullback_low=8.20 -> hard=8.11 -> width=2.05% -> MUST reject, NEVER stretch to 3%!
        sp_narrow = strategies.build_structural_opportunity_plan(
            buy_price=8.28,
            pullback_low=8.20,
            prev_5d_low=8.22,
            prior_60d_high=9.35,
            insufficient_history_60=False,
            acct_cfg=acct,
            available_cash=7708.0,
            market=green_mkt,
        )
        self.assertFalse(sp_narrow["eligible"])
        self.assertIn("过窄", sp_narrow["reject_reason"])
        self.assertAlmostEqual(sp_narrow["hard_stop"], 8.11, places=2)

        # Too wide (>7.5%): pullback_low=7.60 -> hard=7.52 -> width=9.18% -> MUST reject!
        sp_wide = strategies.build_structural_opportunity_plan(
            buy_price=8.28,
            pullback_low=7.60,
            prev_5d_low=7.65,
            prior_60d_high=9.35,
            insufficient_history_60=False,
            acct_cfg=acct,
            available_cash=7708.0,
            market=green_mkt,
        )
        self.assertFalse(sp_wide["eligible"])
        self.assertIn("过宽", sp_wide["reject_reason"])

        # Missing/insufficient 60d history or no overhead high -> observe only!
        sp_no_hi = strategies.build_structural_opportunity_plan(
            buy_price=8.28,
            pullback_low=8.00,
            prev_5d_low=8.05,
            prior_60d_high=8.25,
            insufficient_history_60=False,
            acct_cfg=acct,
            available_cash=7708.0,
            market=green_mkt,
        )
        self.assertFalse(sp_no_hi["eligible"])
        sp_short = strategies.build_structural_opportunity_plan(
            buy_price=8.28,
            pullback_low=8.00,
            prev_5d_low=8.05,
            prior_60d_high=9.35,
            insufficient_history_60=True,
            acct_cfg=acct,
            available_cash=7708.0,
            market=green_mkt,
        )
        self.assertFalse(sp_short["eligible"])

    def test_02_dual_ma_light_cross_day_matrix_and_1302_afternoon_freshness(self):
        """验证双均线红黄绿灯、跨日 V1/V2.1 矩阵、13:02 拒收上午旧价与严/宽双组时效对照"""
        # Construct 60 prior closes where MA60 > MA20 (downtrend rebound): first 40 days 3500, last 20 days 3200
        # MA60 ≈ 3400, MA20 = 3200. Yesterday close = 3150 (RED: below both MA20 & MA60)
        closes = [3500.0] * 40 + [3200.0] * 19 + [3150.0]
        self._write_index(dt.date(2026, 12, 24), closes=closes)
        t_fri_1030 = dt.datetime(2026, 12, 25, 10, 30, 0, tzinfo=market_data.BJ_TZ)

        # Today intraday rebounds to 3260 -> above MA20 (~3200) but BELOW MA60 (~3396) -> MUST be YELLOW (not green!)
        live_idx_yellow = {
            "date": "2026-12-25",
            "open": 3180.0,
            "high": 3270.0,
            "low": 3170.0,
            "close": 3260.0,
            "price": 3260.0,
            "volume": 1e8,
            "amount": 1e11,
            "time": "20261225102950",
            "is_live": True,
            "is_demo": False,
        }
        mkt_y = strategies.get_market_thermometer(now_bj=t_fri_1030, allow_live_fetch=False, live_index_quote=live_idx_yellow)
        self.assertEqual(mkt_y["level"], "yellow")
        self.assertIn("站上MA20但压在MA60下方", mkt_y["ma_relation"])
        self.assertEqual(mkt_y["prev_close"]["level"], "red")
        self.assertTrue(mkt_y["v1_eligible"])
        self.assertFalse(mkt_y["v2_eligible"])

        # Yesterday GREEN, today intraday YELLOW -> V1 eligible, V2.1 MUST be observe-only (v2_eligible=False)!
        rising = [3200.0 + i * 2.0 for i in range(60)]
        self._write_index(dt.date(2026, 12, 24), closes=rising)
        # MA20 ≈ 3300, MA60 ≈ 3260. Live 3280 -> below MA20, above MA60 -> YELLOW!
        live_idx_y2 = {**live_idx_yellow, "close": 3280.0, "price": 3280.0}
        mkt_gy = strategies.get_market_thermometer(now_bj=t_fri_1030, allow_live_fetch=False, live_index_quote=live_idx_y2)
        self.assertEqual(mkt_gy["prev_close"]["level"], "green")
        self.assertEqual(mkt_gy["level"], "yellow")
        self.assertIn("跌破MA20但守住MA60", mkt_gy["ma_relation"])
        self.assertTrue(mkt_gy["v1_eligible"])
        self.assertFalse(mkt_gy["v2_eligible"])

        # Yesterday GREEN, today intraday GREEN -> V1 eligible AND V2.1 can review prev-day plan
        live_idx_gg = {**live_idx_yellow, "close": 3350.0, "price": 3350.0}
        mkt_gg = strategies.get_market_thermometer(now_bj=t_fri_1030, allow_live_fetch=False, live_index_quote=live_idx_gg)
        self.assertEqual(mkt_gg["level"], "green")
        self.assertTrue(mkt_gg["v1_eligible"])
        self.assertTrue(mkt_gg["v2_eligible"])

        # 13:02 afternoon check receiving 11:29 morning quote -> MUST be rejected as unconfirmed!
        t_fri_1302 = dt.datetime(2026, 12, 25, 13, 2, 0, tzinfo=market_data.BJ_TZ)
        morning_q = {**live_idx_gg, "time": "20261225112955"}
        mkt_1302 = strategies.get_market_thermometer(
            now_bj=t_fri_1302,
            allow_live_fetch=False,
            max_stale_seconds=30,
            require_afternoon_fresh=True,
            live_index_quote=morning_q,
        )
        self.assertEqual(mkt_1302["level"], "unconfirmed")
        self.assertTrue(mkt_1302["entry_blocked"])

        # Dual freshness strict vs wide comparison: idx_age=10s, stk_age=45s, skew=35s -> strict FAIL, wide PASS!
        idx_q_10s = {"price": 3350.0, "is_live": True, "is_demo": False, "time": "20261225102950"}
        stk_q_45s = {"price": 8.28, "is_live": True, "is_demo": False, "time": "20261225102915"}
        dual = market_data.evaluate_dual_freshness(idx_q_10s, stk_q_45s, now_bj=t_fri_1030)
        self.assertFalse(dual["strict_ok"])
        self.assertTrue(dual["wide_ok"])
        self.assertAlmostEqual(dual["skew_sec"], 35.0, places=1)

    def test_03_b_lite_lossless_parity_amt20_vol20_rounding_and_ex_rights(self):
        """验证无损预筛与全量等价：amt20 5倍反例、vol20 2.403656%舍入边界、V1∪V2.1独立并集、除权与短历史隔离"""
        dates = _make_trading_dates(dt.date(2026, 12, 24), 65)

        # Stock A: GPT's amt20 counterexample (prior 19 days = 0.80526亿/day -> sum=15.30亿, today = 5.10亿 -> live amt20 = 1.02亿 >= 1.0亿!)
        bars_a = _make_bars(dates, open_p=8.30, high_p=8.45, low_p=8.10, close_p=8.35, volume=90000.0, amount=80_526_315.79)
        bars_a[10]["high"] = 9.50
        _write_kline_csv(os.path.join(self.data_dir, "600101.csv"), bars_a)

        # Stock B: GPT's EXACT vol20 rounding boundary!
        # Prior 45 closes = 6.60 (so MA60 < MA20 < 6.80), last 20 closes = (6.80, 6.97) * 9 + [6.80, 6.80], today = 6.80
        # -> lb=2.403656%, round=2.40 <= 2.40 (V2.1 max_vol20_pct=2.40!)
        bars_b = _make_bars(dates, open_p=6.60, high_p=6.65, low_p=6.55, close_p=6.60, volume=100000.0, amount=150_000_000.0)
        pattern_20 = [6.80, 6.97] * 9 + [6.80, 6.80]
        for idx, cl in enumerate(pattern_20):
            bars_b[-20 + idx]["close"] = cl
            bars_b[-20 + idx]["open"] = cl
            bars_b[-20 + idx]["high"] = max(cl, 6.98)
            bars_b[-20 + idx]["low"] = min(cl, 6.79)
        bars_b[10]["high"] = 8.20
        _write_kline_csv(os.path.join(self.data_dir, "600102.csv"), bars_b)

        # Stock C: Short history (<60 bars) -> MUST go to pending_review, NEVER silently pass!
        _write_kline_csv(os.path.join(self.data_dir, "600103.csv"), _make_bars(dates[-25:]))

        self._write_universe([
            {"code": "600101", "name": "放量反例", "sector": "工业"},
            {"code": "600102", "name": "波动边界", "sector": "工业"},
            {"code": "600103", "name": "次新不足", "sector": "工业"},
        ])
        # Stock A has verified fundamentals (passes V1); Stock B has NO fundamentals (fails V1, MUST STILL enter via V2.1!)
        self._write_fundamentals([
            {"code": "600101", "ocf": 5e8, "deduct_yoy": 18.0, "deduct_verified": 1, "sector": "工业"},
        ])

        univ = strategies.build_daily_reachable_universe(strategy_ids=["v1_ultrashort", "v2_slowbull"], trade_date="2026-12-25")
        self.assertIn("600101", univ["reachable_map"])
        self.assertIn("600102", univ["reachable_map"])  # Exact vol20 2.403656% NOT mis-pruned!
        self.assertNotIn("600103", univ["reachable_map"])
        self.assertEqual(univ["pending_review_count"], 1)
        self.assertIn("v1_ultrashort", univ["reachable_map"]["600101"]["strategies"])
        self.assertIn("v2_slowbull", univ["reachable_map"]["600102"]["strategies"])
        self.assertNotIn("v1_ultrashort", univ["reachable_map"]["600102"]["strategies"])

        # Live Stage 1 evaluation on Stock A with today amount = 5.10亿 -> amt20_live = 1.02亿 >= 1.0亿!
        q_a = {
            "code": "600101",
            "price": 8.35,
            "open": 8.32,
            "prev_close": 8.35,
            "amount": 510_000_000.0,
            "v_ratio": 0.90,
            "turnover": 2.5,
            "is_live": True,
            "is_demo": False,
            "is_suspended": False,
        }
        s1_a = intraday_scanner.evaluate_stage1_for_code(
            univ["reachable_map"]["600101"],
            q_a,
            univ["strategy_params"],
            univ["strategy_engines"],
            "2026-12-25",
            "2026-12-25 10:26:00",
        )
        self.assertEqual(s1_a["status"], "ok")
        self.assertAlmostEqual(s1_a["amt20_yi"], 1.02, places=2)
        self.assertTrue(s1_a["matched_v1"])

        # Live Stage 1 on Stock B (vol20_live == 2.40 <= 2.40) -> matches V2.1 tail!
        q_b = {
            "code": "600102",
            "price": 6.80,
            "open": 6.80,
            "prev_close": 6.80,
            "amount": 150_000_000.0,
            "v_ratio": 0.88,
            "turnover": 2.0,
            "is_live": True,
            "is_demo": False,
            "is_suspended": False,
        }
        s1_b = intraday_scanner.evaluate_stage1_for_code(
            univ["reachable_map"]["600102"],
            q_b,
            univ["strategy_params"],
            univ["strategy_engines"],
            "2026-12-25",
            "2026-12-25 14:45:00",
        )
        self.assertAlmostEqual(s1_b["vol20_pct"], 2.40, places=2)
        self.assertTrue(s1_b["matched_v2_tail"])

        # Ex-rights check: prev_close_quote deviates >2% from local CSV prev_close -> rejected as ex_rights!
        q_ex = {**q_a, "prev_close": 7.00, "price": 7.05, "open": 7.00}
        s1_ex = intraday_scanner.evaluate_stage1_for_code(
            univ["reachable_map"]["600101"],
            q_ex,
            univ["strategy_params"],
            univ["strategy_engines"],
            "2026-12-25",
            "2026-12-25 10:26:00",
        )
        self.assertEqual(s1_ex["status"], "ex_rights")

    def test_04_m1_stabilization_exact_vwap_gaps_lunch_and_mid_minute_effective_at(self):
        """验证真实 1 分钟 K 线企稳、同分钟精确 VWAP、缺失分钟拒放、午休不拼接与分钟中途生效防错判"""
        now_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        # Completed bars up to 10:25 (10:26 bar is within 15s settle buffer -> excluded!)
        # 10:22 is pullback low (8.00); 10:23, 10:24, 10:25 are 3 consecutive completed bars >= 8.00; 10:25 closes 8.28 >= 8.00*1.003 and >= VWAP 8.20
        m1_bars = [
            {"date": "2026-12-25", "hhmm": "10:20", "open": 8.15, "high": 8.18, "low": 8.10, "close": 8.12, "volume": 100},
            {"date": "2026-12-25", "hhmm": "10:21", "open": 8.12, "high": 8.14, "low": 8.05, "close": 8.06, "volume": 100},
            {"date": "2026-12-25", "hhmm": "10:22", "open": 8.06, "high": 8.08, "low": 8.00, "close": 8.04, "volume": 100},
            {"date": "2026-12-25", "hhmm": "10:23", "open": 8.04, "high": 8.12, "low": 8.02, "close": 8.10, "volume": 100},
            {"date": "2026-12-25", "hhmm": "10:24", "open": 8.10, "high": 8.22, "low": 8.08, "close": 8.20, "volume": 100},
            {"date": "2026-12-25", "hhmm": "10:25", "open": 8.20, "high": 8.30, "low": 8.18, "close": 8.28, "volume": 100},
            # In-progress 10:26 bar (must be ignored at 10:26:09!)
            {"date": "2026-12-25", "hhmm": "10:26", "open": 8.28, "high": 8.28, "low": 7.50, "close": 7.60, "volume": 50},
        ]
        min_series = [{"time": f"10:{m:02d}", "price": 8.20, "avg": 8.20, "vol": 100} for m in range(20, 27)]

        res_ok = intraday_scanner.verify_m1_stabilization(m1_bars, min_series, now_1026)
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["last_bar_time"], "10:25")
        self.assertAlmostEqual(res_ok["pullback_low"], 8.00, places=2)

        # Missing >= 2 bars in recent window -> MUST reject!
        m1_gap = [b for b in m1_bars if b["hhmm"] not in ("10:21", "10:22")]
        res_gap = intraday_scanner.verify_m1_stabilization(m1_gap, min_series, now_1026)
        self.assertFalse(res_gap["ok"])
        self.assertIn("缺口", res_gap["reason"])

        # Missing exact VWAP for 10:25 -> MUST reject!
        min_no_vwap = [p for p in min_series if p["time"] != "10:25"]
        res_nov = intraday_scanner.verify_m1_stabilization(m1_bars, min_no_vwap, now_1026)
        self.assertFalse(res_nov["ok"])
        self.assertIn("VWAP", res_nov["reason"])

        # Mid-minute effective_at ambiguity: effective_at="10:22", invalid_price=8.02 (10:22 low=8.00 <= 8.02) -> ambiguous_mid_minute!
        res_amb = intraday_scanner.verify_m1_stabilization(
            m1_bars, min_series, now_1026, effective_at_hhmm="10:22", invalid_price=8.02
        )
        self.assertFalse(res_amb["ok"])
        self.assertTrue(res_amb["ambiguous_mid_minute"])
        self.assertFalse(res_amb["voided"])

        # Post-effective breach: effective_at="10:21", invalid_price=8.02 (10:22 low=8.00 <= 8.02) -> voided=True!
        res_void = intraday_scanner.verify_m1_stabilization(
            m1_bars, min_series, now_1026, effective_at_hhmm="10:21", invalid_price=8.02
        )
        self.assertFalse(res_void["ok"])
        self.assertTrue(res_void["voided"])

        # Pre-effective low does NOT retroactively void a later dynamic plan (continuous 10:17..10:19 with 10:18 dip=7.80, effective_at=10:20)
        m1_with_early = [
            {"date": "2026-12-25", "hhmm": "10:17", "open": 8.05, "high": 8.06, "low": 7.98, "close": 8.00, "volume": 100},
            {"date": "2026-12-25", "hhmm": "10:18", "open": 8.00, "high": 8.00, "low": 7.80, "close": 7.92, "volume": 100},
            {"date": "2026-12-25", "hhmm": "10:19", "open": 7.92, "high": 8.15, "low": 7.92, "close": 8.15, "volume": 100},
            *m1_bars,
        ]
        res_no_retro = intraday_scanner.verify_m1_stabilization(
            m1_with_early, min_series, now_1026, effective_at_hhmm="10:20", invalid_price=7.95
        )
        self.assertTrue(res_no_retro["ok"])

        # Afternoon 13:02 MUST NOT stitch morning 11:29/11:30 bars!
        t_1303 = dt.datetime(2026, 12, 25, 13, 3, 20, tzinfo=market_data.BJ_TZ)
        m1_lunch = [
            {"date": "2026-12-25", "hhmm": "11:29", "open": 8.05, "high": 8.08, "low": 8.00, "close": 8.05, "volume": 100},
            {"date": "2026-12-25", "hhmm": "11:30", "open": 8.05, "high": 8.12, "low": 8.04, "close": 8.10, "volume": 100},
            {"date": "2026-12-25", "hhmm": "13:01", "open": 8.10, "high": 8.20, "low": 8.08, "close": 8.18, "volume": 100},
            {"date": "2026-12-25", "hhmm": "13:02", "open": 8.18, "high": 8.28, "low": 8.15, "close": 8.25, "volume": 100},
        ]
        res_lunch = intraday_scanner.verify_m1_stabilization(
            m1_lunch, [{"time": "13:02", "price": 8.25, "avg": 8.10, "vol": 100}], t_1303
        )
        self.assertFalse(res_lunch["ok"])

    def test_05_red_light_void_persistence_morning_guard_and_focus_dedup(self):
        """验证红灯破位持久化防重启复活、09:40早盘保护静默与10:00复核、14:51截止与同股去重"""
        db.upsert_watchlist(
            {
                "code": "600801",
                "name": "红灯破位测",
                "status": "focus",
                "buy_plan_price": 10.00,
                "soft_stop_price": 9.55,
                "hard_stop_price": 9.25,
                "target_price": 11.00,
            }
        )
        db.upsert_watchlist(
            {
                "code": "600802",
                "name": "早盘保护测",
                "status": "focus",
                "buy_plan_price": 10.00,
                "soft_stop_price": 9.55,
                "hard_stop_price": 9.25,
                "target_price": 11.00,
            }
        )
        red_mkt = {"level": "red", "light": "红灯", "entry_blocked": True, "freshness": "intraday_live", "is_demo": False}
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        ok_push = {"ok": True, "partial_ok": True, "channels": [], "errors": [], "details": []}

        # 1) 09:40 under RED light: 600801 breaches soft_stop 9.40 -> MUST persist void in daily_voids!
        t_0940 = dt.datetime(2026, 12, 25, 9, 40, 0, tzinfo=market_data.BJ_TZ)
        q_0940 = {
            "600801": {"code": "600801", "price": 9.40, "open": 9.95, "high": 9.98, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225093950"},
            "600802": {"code": "600802", "price": 9.95, "open": 10.00, "high": 10.02, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225093950"},
        }
        with patch("backend.monitor.get_market_thermometer", return_value=red_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_0940), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_0940 = monitor.evaluate_intraday_once(force=True, now_bj=t_0940)
        self.assertIsNotNone(db.is_code_voided_today("2026-12-25", "600801", reasons=("soft_stop",)))
        # P0-3: 09:40 morning guard NEVER fires formal buy_hit; only independent obs_morning observation + void info!
        self.assertEqual([a for a in r_0940["new_alerts"] if a["alert_type"] == "buy_hit"], [])
        self.assertTrue(any(a["code"] == "600801" and a["alert_type"] == "info" and "作废" in a["title"] for a in r_0940["new_alerts"]))
        self.assertTrue(any(a["code"] == "600802" and a["alert_type"] == "obs_morning" for a in r_0940["new_alerts"]))

        # 2) Simulate restart (clear in-memory delivery keys) + GREEN light at 09:45 (still morning_guard!) -> NO formal buy_hit!
        monitor._RECENT_ALERT_KEYS.clear()
        t_0945 = dt.datetime(2026, 12, 25, 9, 45, 0, tzinfo=market_data.BJ_TZ)
        q_rebound = {
            "600801": {"code": "600801", "price": 9.95, "open": 9.95, "high": 10.00, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225094450"},
            "600802": {"code": "600802", "price": 9.95, "open": 10.00, "high": 10.02, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225094450"},
        }
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_rebound), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_0945 = monitor.evaluate_intraday_once(force=True, now_bj=t_0945)
        self.assertEqual([a for a in r_0945["new_alerts"] if a["alert_type"] == "buy_hit"], [])
        self.assertEqual([a for a in r_0945["new_alerts"] if a["code"] == "600801"], [])

        # 3) 10:00 under GREEN light: 600801 STILL voided (persisted!), 600802 NOW alerts formal buy_hit!
        t_1000 = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=market_data.BJ_TZ)
        q_1000 = {
            "600801": {**q_rebound["600801"], "time": "20261225095950"},
            "600802": {**q_rebound["600802"], "time": "20261225095950"},
        }
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_1000), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_1000 = monitor.evaluate_intraday_once(force=True, now_bj=t_1000)
        codes_1000 = [a["code"] for a in r_1000["new_alerts"] if a["alert_type"] == "buy_hit"]
        self.assertNotIn("600801", codes_1000)
        self.assertIn("600802", codes_1000)

        # 4) 14:51 cutoff: NO formal buy_hit, only independent obs_tail observation!
        db.upsert_watchlist({"code": "600803", "name": "尾盘截止测", "status": "focus", "buy_plan_price": 10.0, "soft_stop_price": 9.55, "hard_stop_price": 9.25, "target_price": 11.0})
        t_1451 = dt.datetime(2026, 12, 25, 14, 51, 0, tzinfo=market_data.BJ_TZ)
        q_1451 = {"600803": {"code": "600803", "price": 9.95, "open": 10.0, "high": 10.02, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225145050"}}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_1451), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_1451 = monitor.evaluate_intraday_once(force=True, now_bj=t_1451)
        self.assertNotIn("600803", [a["code"] for a in r_1451["new_alerts"] if a["alert_type"] == "buy_hit"])
        self.assertTrue(any(a["code"] == "600803" and a["alert_type"] == "obs_tail" for a in r_1451["new_alerts"]))

    def test_06_429_isolation_holding_p95_latency_and_toggle_off_preserves_state(self):
        """验证 429 隔离不污染 domestic、持仓巡检 P95 增量 ≤ 0.5s、关闭发现保留作废/额度且持仓风控照常"""
        # 1) HTTP 429 on scanner route_group MUST NOT contaminate domestic route_group!
        net.record_host_429("qt.gtimg.cn", route_group="scanner", retry_after_header="45")
        self.assertGreater(net.get_host_backoff_remaining("qt.gtimg.cn", route_group="scanner"), 0.0)
        self.assertEqual(net.get_host_backoff_remaining("qt.gtimg.cn", route_group="domestic"), 0.0)
        self.assertNotEqual(net._ROUTE_PREF.get("domestic"), "proxy")

        # 2) Holding P95 latency delta with scanner running concurrently vs baseline (target <= 0.5s)
        db.create_trade(
            {
                "account_type": "real",
                "code": "600901",
                "name": "持仓延迟测",
                "buy_date": "2026-12-23",
                "buy_price": 10.0,
                "shares": 100,
                "soft_stop": 9.55,
                "hard_stop": 9.25,
                "target_price": 11.0,
            }
        )
        t_1030 = dt.datetime(2026, 12, 25, 10, 30, 0, tzinfo=market_data.BJ_TZ)
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        q_ok = {"600901": {"code": "600901", "price": 10.10, "open": 10.0, "high": 10.15, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225102950"}}

        def _measure_holding_runs(n: int = 20) -> list[float]:
            lat = []
            for _ in range(n):
                t0 = time.perf_counter()
                with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
                     patch("backend.monitor.fetch_realtime_quotes", return_value=q_ok):
                    monitor.evaluate_intraday_once(force=True, now_bj=t_1030)
                lat.append(time.perf_counter() - t0)
            lat.sort()
            return lat

        base_lat = _measure_holding_runs(20)
        p95_base = base_lat[int(0.95 * len(base_lat)) - 1]

        # Run a background scanner load concurrently (independent lock!)
        stop_bg = threading.Event()
        def _bg_scanner_work():
            while not stop_bg.is_set():
                time.sleep(0.005)
                intraday_scanner.get_scanner_status(trade_date="2026-12-25")

        th = threading.Thread(target=_bg_scanner_work, daemon=True)
        th.start()
        try:
            conc_lat = _measure_holding_runs(20)
        finally:
            stop_bg.set()
            th.join(timeout=2)
        p95_conc = conc_lat[int(0.95 * len(conc_lat)) - 1]
        self.assertLessEqual(p95_conc - p95_base, 0.5)

        # 3) Toggle discovery OFF via API -> preserves daily_voids & quotas, real holding hard stop STILL fires!
        db.record_daily_void("2026-12-25", "600999", "high_open", source="dynamic")
        res_off = main_app.api_discovery_toggle({"enabled": False})
        self.assertFalse(res_off["enabled"])
        self.assertIsNotNone(db.is_code_voided_today("2026-12-25", "600999"))

        q_crash = {"600901": {"code": "600901", "price": 9.10, "open": 9.8, "high": 9.9, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225102950"}}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_crash), \
             patch("backend.monitor.dispatch_external_notification", return_value=[]):
            res_hold = monitor.evaluate_intraday_once(force=True, now_bj=t_1030)
        self.assertTrue(any(a["code"] == "600901" and a["alert_type"] == "stop_loss" for a in res_hold["new_alerts"]))

    def test_07_end_to_end_shadow_live_quotas_cash_mutex_and_incomplete_ann(self):
        """验证默认工程观察模式、完整手机文案、不完整公告拦、共享资金互斥、2+1/1+2/0+2 原子额度、发送超时防重与历史补录"""
        # Default push_live_enabled MUST be False (never auto-unlocked!)
        self.assertFalse(db.get_settings()["discovery"]["push_live_enabled"])

        # Prepare green/yellow index for 2026-12-24
        self._write_index(dt.date(2026, 12, 24))
        t_1026 = dt.datetime(2026, 12, 25, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        idx_q = {"date": "2026-12-25", "open": 3400.0, "high": 3430.0, "low": 3390.0, "close": 3420.0, "price": 3420.0, "volume": 1e8, "amount": 1e11, "time": "20261225102603", "is_live": True, "is_demo": False}
        stk_q = {"code": "600872", "name": "示例股", "price": 8.28, "ask1": 8.28, "open": 8.20, "high": 8.32, "low": 8.00, "prev_close": 8.20, "time": "20261225102605", "is_live": True, "is_demo": False, "is_suspended": False}

        pre = {
            "code": "600872",
            "name": "示例股",
            "prev_5d_low": 8.05,
            "prior_60d_high": 9.35,
            "insufficient_history_60": False,
        }
        stage1 = {"v1_pattern_upper": 8.50}
        m1_ok = {"ok": True, "pullback_low": 8.00, "reason": "回踩后3根完整分钟线未破低点，已收回同分钟分时均价"}
        clean_ann = {"status": "clean", "complete": True, "has_risk": False, "total": 2, "items": [], "summary": "无高危"}
        incomp_ann = {"status": "incomplete", "complete": False, "has_risk": False, "total": 30, "items": [], "summary": "分页未拉全"}

        # 1) Incomplete announcement -> downgraded to observed, NEVER pushed!
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_q}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=incomp_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mock_push:
            r_incomp = intraday_scanner.audit_and_dispatch_candidate(pre, stage1, m1_ok, t_1026)
        self.assertEqual(r_incomp["status"], "observed")
        mock_push.assert_not_called()

        # 2) Clean announcement under default shadow mode -> records shadow_ready with full GPT Section 2 message, ZERO external push, ZERO trade writes!
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600872": stk_q}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification") as mock_push:
            r_sh = intraday_scanner.audit_and_dispatch_candidate(pre, stage1, m1_ok, t_1026)
        self.assertTrue(r_sh["ok"])
        self.assertEqual(r_sh["status"], "shadow_ready")
        mock_push.assert_not_called()
        self.assertEqual(len(db.list_trades()), 0)  # NEVER auto-writes real or paper ledger!
        msg = r_sh["message"]
        for expected_tok in ("600872", "8.28", "8.35", "7.92", "9.26", "46.41", "87.52", "1.8858", "102603", "102605", "申万宏源"):
            self.assertIn(expected_tok, msg)

        # 3) Shared-cash mutual exclusion: 3,000 cash, two ~1,800 candidates -> #1 pushes, #2 is cash_conflict_standby!
        intraday_scanner.reset_scanner_runtime_state()
        db.save_settings({
            "account": {"total_asset": 3000.0, "max_single_pos_pct": 80.0, "max_total_pos_pct": 100.0, "max_risk_yuan": 200.0},
            "notify": {"dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"},
            "discovery": {"push_live_enabled": True},
        })
        # Candidate 1 (18.00 * 100 = 1800, hard=17.00, target=20.20)
        pre1 = {"code": "600201", "name": "资金甲", "prev_5d_low": 17.20, "prior_60d_high": 20.40, "insufficient_history_60": False}
        q1 = {**stk_q, "code": "600201", "price": 18.00, "ask1": 18.00}
        m1_1 = {"ok": True, "pullback_low": 17.20, "reason": "企稳甲"}
        pre2 = {"code": "600202", "name": "资金乙", "prev_5d_low": 17.20, "prior_60d_high": 20.40, "insufficient_history_60": False}
        q2 = {**stk_q, "code": "600202", "price": 18.00, "ask1": 18.00}
        m1_2 = {"ok": True, "pullback_low": 17.20, "reason": "企稳乙"}

        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600201": q1}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", return_value=["钉钉"]) as mp1:
            res_c1 = intraday_scanner.audit_and_dispatch_candidate(pre1, {"v1_pattern_upper": 18.50}, m1_1, t_1026)
        self.assertEqual(res_c1["status"], "sent")
        mp1.assert_called_once()

        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600202": q2}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", return_value=["钉钉"]) as mp2:
            res_c2 = intraday_scanner.audit_and_dispatch_candidate(pre2, {"v1_pattern_upper": 18.50}, m1_2, t_1026)
        self.assertEqual(res_c2["status"], "cash_conflict_standby")
        mp2.assert_not_called()

        # Dismiss Candidate 1 via API -> releases reserved cash -> Candidate 2 now passes!
        main_app.api_discovery_dismiss(res_c1["signal_id"])
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600202": q2}, "index_quote": idx_q, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", return_value=["钉钉"]) as mp2_ok:
            res_c2_ok = intraday_scanner.audit_and_dispatch_candidate(pre2, {"v1_pattern_upper": 18.50}, m1_2, t_1026)
        self.assertEqual(res_c2_ok["status"], "sent")
        mp2_ok.assert_called_once()

        # 4) Atomic quota tests: 2+1, per-code<=1, 0+2 on a fresh date, send failure releases quota, timeout keeps unknown!
        # Current day (2026-12-25) already used 2 morning slots (600201, 600202) -> 3rd morning MUST fail!
        q_m3 = db.reserve_opportunity_event({"signal_id": "m3", "trade_date": "2026-12-25", "code": "600203", "session_bucket": "morning"}, consume_quota=True)
        self.assertFalse(q_m3["ok"])
        self.assertEqual(q_m3["reason"], "morning_quota_full")
        # Duplicate code 600201 in afternoon -> per_code_daily_limit!
        q_dup = db.reserve_opportunity_event({"signal_id": "dup", "trade_date": "2026-12-25", "code": "600201", "session_bucket": "afternoon"}, consume_quota=True)
        self.assertFalse(q_dup["ok"])
        self.assertEqual(q_dup["reason"], "per_code_daily_limit")
        # 1st afternoon slot (total=3) succeeds; 2nd afternoon slot (total=4) hits daily_quota_full (2+1 verified!)
        q_a1 = db.reserve_opportunity_event({"signal_id": "a1", "trade_date": "2026-12-25", "code": "600203", "session_bucket": "afternoon"}, consume_quota=True)
        self.assertTrue(q_a1["ok"])
        q_a2 = db.reserve_opportunity_event({"signal_id": "a2", "trade_date": "2026-12-25", "code": "600204", "session_bucket": "afternoon"}, consume_quota=True)
        self.assertFalse(q_a2["ok"])
        self.assertEqual(q_a2["reason"], "daily_quota_full")

        # Fresh day 2026-12-28: 0 morning + 2 afternoon -> 3rd afternoon hits afternoon_quota_full (0+2 verified!)
        for idx_c in ("600301", "600302"):
            self.assertTrue(db.reserve_opportunity_event({"signal_id": f"pm_{idx_c}", "trade_date": "2026-12-28", "code": idx_c, "session_bucket": "afternoon"}, consume_quota=True)["ok"])
        q_pm3 = db.reserve_opportunity_event({"signal_id": "pm_3", "trade_date": "2026-12-28", "code": "600303", "session_bucket": "afternoon"}, consume_quota=True)
        self.assertFalse(q_pm3["ok"])
        self.assertEqual(q_pm3["reason"], "afternoon_quota_full")

        # Timeout exception during push -> status="unknown" keeps quota occupied (prevents duplicate send on restart!)
        db.save_settings({"account": {"total_asset": 20000.0}})
        t_mon = dt.datetime(2026, 12, 29, 10, 26, 9, tzinfo=market_data.BJ_TZ)
        idx_mon = {**idx_q, "date": "2026-12-29", "time": "20261229102603"}
        q_mon = {**q1, "code": "600401", "time": "20261229102605"}
        pre_mon = {**pre1, "code": "600401"}
        self._write_index(dt.date(2026, 12, 28))
        with patch("backend.intraday_scanner.fetch_live_quotes_strict", return_value={"quotes": {"600401": q_mon}, "index_quote": idx_mon, "rate_limited": False}), \
             patch("backend.intraday_scanner.fetch_recent_announcements", return_value=clean_ann), \
             patch("backend.intraday_scanner.dispatch_external_notification", side_effect=TimeoutError("webhook timeout")):
            r_to = intraday_scanner.audit_and_dispatch_candidate(pre_mon, {"v1_pattern_upper": 18.50}, m1_1, t_mon, clock_fn=lambda: t_mon)
        self.assertEqual(r_to["status"], "unknown")
        self.assertIn("600401", db.get_quota_usage("2026-12-29")["occupied_codes"])

        # 5) Historical backfill via /api/trades gets market_level='unknown_historical'
        hist_tr = main_app.api_create_trade({
            "account_type": "real",
            "code": "600872",
            "name": "历史补录",
            "buy_date": "2026-01-15",
            "buy_price": 15.0,
            "shares": 100,
        })
        self.assertEqual(hist_tr["trade"]["market_level"], "unknown_historical")


if __name__ == "__main__":
    unittest.main(verbosity=2)
