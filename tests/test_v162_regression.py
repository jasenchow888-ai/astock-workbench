"""
Sanitized, fully isolated regression test suite for astock-workbench v1.6.2.

Safety guarantees:
- Uses temporary directories, temporary SQLite DB, synthetic CSVs, fake credentials,
  and mocked network/push layers.
- Never reads or writes real user storage, real credentials, or external messaging APIs.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tests import isolation
import app as main_app
from backend import ai_service, db, market_data, monitor, strategies


def _write_kline_csv(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fieldnames = ["date", "open", "high", "low", "close", "volume", "amount"]
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})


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
    volume: float = 200000.0,
    amount: float | None = 200_000_000.0,
) -> list[dict]:
    bars = []
    for d in dates:
        bars.append(
            {
                "date": d,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "volume": volume,
                "amount": amount,
                "amount_estimated": amount is None,
            }
        )
    return bars


class IsolatedWorkbenchTestCase(unittest.TestCase):
    """Base test case isolating SQLite DB, local data cache, and network/push calls."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="astock_v162_test_")
        self.storage_dir = os.path.join(self.tmp_dir, "storage")
        self.data_dir = os.path.join(self.storage_dir, "data")
        os.makedirs(self.data_dir, exist_ok=True)

        self._orig_db_storage = db.STORAGE_DIR
        self._orig_db_path = db.DB_PATH
        self._orig_md_storage = market_data.STORAGE_DIR
        self._orig_local_data_dir = market_data.LOCAL_DATA_DIR
        self._orig_universe_csv = market_data.UNIVERSE_CSV
        self._orig_fund_csv = market_data.FUNDAMENTALS_CSV
        self._orig_float_csv = market_data.FLOAT_SHARES_CSV
        self._orig_index_csv = market_data.INDEX_CSV
        self._orig_find_v2_dirs = market_data._find_v2_dirs
        self._net_patcher = patch("backend.net.smart_get", side_effect=RuntimeError("offline test guard"))
        self._md_net_patcher = patch("backend.market_data.smart_get", side_effect=RuntimeError("offline test guard"))
        self._net_patcher.start()
        self._md_net_patcher.start()

        db.STORAGE_DIR = self.storage_dir
        db.DB_PATH = os.path.join(self.storage_dir, "workbench.db")
        market_data.STORAGE_DIR = self.storage_dir
        market_data.LOCAL_DATA_DIR = self.data_dir
        market_data.UNIVERSE_CSV = os.path.join(self.storage_dir, "universe.csv")
        market_data.FUNDAMENTALS_CSV = os.path.join(self.storage_dir, "fundamentals_cache.csv")
        market_data.FLOAT_SHARES_CSV = os.path.join(self.storage_dir, "float_shares_cache.csv")
        market_data.INDEX_CSV = os.path.join(self.storage_dir, "sh000001.csv")
        market_data._find_v2_dirs = lambda: []
        market_data._MEM_CACHE.clear()
        monitor._RECENT_ALERT_KEYS.clear()

        db.init_db()
        # Standard GPT test parameters (7,708 asset, 80 budget, 1.5 RR, 2.5 wan, min 5)
        db.save_settings(
            {
                "account": {
                    "total_asset": 7708.0,
                    "max_risk_yuan": 80.0,
                    "min_rr": 1.5,
                    "commission_wan": 2.5,
                    "min_commission_5": True,
                    "soft_stop_pct": 4.5,
                    "hard_stop_pct": 7.5,
                    "target_pct": 10.0,
                    "max_single_pos_pct": 40.0,
                    "max_total_pos_pct": 80.0,
                }
            }
        )

    def tearDown(self) -> None:
        self._md_net_patcher.stop()
        self._net_patcher.stop()
        market_data._MEM_CACHE.clear()
        monitor._RECENT_ALERT_KEYS.clear()
        db.STORAGE_DIR = self._orig_db_storage
        db.DB_PATH = self._orig_db_path
        market_data.STORAGE_DIR = self._orig_md_storage
        market_data.LOCAL_DATA_DIR = self._orig_local_data_dir
        market_data.UNIVERSE_CSV = self._orig_universe_csv
        market_data.FUNDAMENTALS_CSV = self._orig_fund_csv
        market_data.FLOAT_SHARES_CSV = self._orig_float_csv
        market_data.INDEX_CSV = self._orig_index_csv
        market_data._find_v2_dirs = self._orig_find_v2_dirs
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _write_green_index(self, end_date: dt.date | None = None) -> list[str]:
        end_d = end_date or market_data.latest_cn_trading_date()
        dates = _make_trading_dates(end_d, 70)
        rows = []
        for i, d in enumerate(dates):
            c = 3100.0 + i * 5.0  # Rising steadily -> close > MA20 > MA60 -> green
            rows.append(
                {
                    "date": d,
                    "open": c - 2.0,
                    "high": c + 5.0,
                    "low": c - 5.0,
                    "close": c,
                    "volume": 300000000.0,
                    "amount": 400000000000.0,
                }
            )
        _write_kline_csv(market_data.INDEX_CSV, rows)
        return dates

    def _write_universe(self, items: list[dict]) -> None:
        with open(market_data.UNIVERSE_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["code", "name", "ex", "sector"])
            w.writeheader()
            for it in items:
                row = {"ex": "sh" if str(it["code"]).startswith("6") else "sz", **it}
                w.writerow(row)

    def _write_fundamentals_v2(self, rows: list[dict]) -> None:
        cols = [
            "code",
            "ocf",
            "deduct_yoy",
            "deduct_profit",
            "deduct_prev_profit",
            "net_profit_yoy",
            "roe",
            "report_date",
            "deduct_verified",
            "sector",
        ]
        with open(market_data.FUNDAMENTALS_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k, "") for k in cols})

    def _write_float_shares(self, mapping: dict[str, float]) -> None:
        with open(market_data.FLOAT_SHARES_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["code", "float_shares"])
            for code, fs in mapping.items():
                w.writerow([code, fs])


class TestSection2AndCalculator(IsolatedWorkbenchTestCase):
    """Covers GPT Section 2 (5 numerical samples) + 01, 02, Q1, Q7."""

    def test_section2_five_exact_samples_across_all_surfaces(self):
        acct = db.get_settings()["account"]
        # (buy, soft, hard, target, exp_hard_loss, exp_profit, exp_risk_ok, exp_rr_ok, exp_rec_shares)
        cases = [
            (15.00, 14.32, 13.88, 16.50, 122.72, 139.15, False, False, 0),
            (20.00, 19.10, 18.50, 22.00, 160.96, 188.86, False, False, 0),
            (9.20, 8.79, 8.51, 10.12, 79.44, 81.47, True, False, 100),
            (9.20, 8.79, 8.51, 10.50, 79.44, 119.45, True, True, 100),
            (9.13, 8.72, 8.45, 10.41, 78.44, 117.46, True, False, 100),
        ]
        green_mkt = {
            "level": "green",
            "light": "绿灯",
            "close": 3400.0,
            "ma20": 3300.0,
            "ma60": 3200.0,
            "freshness_label": "已确认收盘",
            "entry_blocked": False,
            "advice": "绿灯正常",
        }
        for buy, soft, hard, target, exp_loss, exp_profit, exp_risk, exp_rr, exp_rec in cases:
            with self.subTest(buy=buy, target=target):
                p = strategies.calculate_position_plan(
                    buy_price=buy,
                    soft_stop=soft,
                    hard_stop=hard,
                    target_price=target,
                    acct_cfg=acct,
                    used_mv=0.0,
                    market=green_mkt,
                    same_code_mv=0.0,
                    available_cash=7708.0,
                )
                self.assertAlmostEqual(p["hard_net_loss"], exp_loss, places=2)
                self.assertAlmostEqual(p["target_net_profit"], exp_profit, places=2)
                self.assertEqual(p["risk_ok"], exp_risk)
                self.assertEqual(p["rr_ok"], exp_rr)
                self.assertEqual(p["rec_shares"], exp_rec)
                self.assertEqual(p["executable"], exp_risk and exp_rr)

                # Special check for sample 5: 117.46 < 1.5 * 78.44 (117.66), displays 1.50 yet MUST reject!
                if buy == 9.13:
                    self.assertEqual(p["net_rr"], 1.5)
                    self.assertLess(p["exact_rr"], 1.5)
                    self.assertFalse(p["rr_ok"])
                    self.assertFalse(p["executable"])
                    self.assertIn("精确", p["verdict"])

                # When rec_shares == 0, 1-lot trial metrics must be shown (not 0-loss pass!)
                if exp_rec == 0:
                    self.assertTrue(p["is_trial_one_lot"])
                    self.assertEqual(p["trial_shares"], 100)
                    self.assertGreater(p["hard_net_loss"], 80.0)
                    self.assertFalse(p["executable"])

                # Health lights consistency
                lights = strategies.build_health_lights(
                    code="600872",
                    ind={"dist_to_high_pct": 12.0, "has_overhead_resistance": True, "resistance": 25.0, "close": buy, "chg_pct": 0.5, "ma20": buy, "ma60": buy * 0.95},
                    fund={"ocf": 1e8, "deduct_yoy": 15.0, "deduct_verified": True, "report_date": "2026-09-30"},
                    plan=p,
                    market=green_mkt,
                    ann=None,
                )
                rr_light = next(x for x in lights if x["key"] == "rr")
                if exp_risk and exp_rr:
                    self.assertEqual(rr_light["color"], "green")
                elif not exp_risk:
                    self.assertEqual(rr_light["color"], "red")
                else:
                    self.assertEqual(rr_light["color"], "yellow")

                # API /api/calculator/evaluate consistency
                with patch("app.get_market_thermometer", return_value=green_mkt), \
                     patch("app.get_real_portfolio_exposure", return_value=(0.0, 0.0)):
                    api_res = main_app.api_calc_eval(
                        {
                            "buy_price": buy,
                            "soft_stop": soft,
                            "hard_stop": hard,
                            "target_price": target,
                            "used_mv": 0.0,
                            "used_mv_loaded": True,
                        }
                    )
                self.assertEqual(api_res["rec_shares"], exp_rec)
                self.assertEqual(api_res["risk_ok"], exp_risk)
                self.assertEqual(api_res["rr_ok"], exp_rr)

                # AI plan critique consistency (includes hard_net_loss, max_risk_yuan, exact_rr)
                det_stub = {
                    "code": "600872",
                    "name": "测试股",
                    "sector": "食品",
                    "indicators": {"close": buy, "chg_pct": 0.5, "vol20_pct": 1.8, "turnover": 2.0, "v_ratio": 1.1, "rps": 75, "dist_to_high_pct": 10.0, "has_overhead_resistance": True, "resistance": 25.0},
                }
                with patch("backend.ai_service.get_stock_detail", return_value=det_stub), \
                     patch("backend.ai_service.get_market_thermometer", return_value=green_mkt):
                    ai_res = ai_service.ai_plan_critique({"code": "600872", **p, "max_risk_yuan": 80.0})
                self.assertIn(f"{exp_loss}", ai_res["prompt"])
                self.assertIn("80", ai_res["prompt"])
                self.assertIn(f"{p['exact_rr']:.4f}", ai_res["prompt"])

    def test_02_and_q7_invalid_inputs_caps_cash_and_reverse_buy(self):
        acct = db.get_settings()["account"]
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False}

        # Explicit 0 / invalid ordering / non-lot shares must NOT silently default
        bad_zero = strategies.calculate_position_plan(0, 9.0, 8.5, 11.0, acct, used_mv=0.0, market=green_mkt)
        self.assertFalse(bad_zero["prices_valid"])
        self.assertEqual(bad_zero["rec_shares"], 0)
        self.assertFalse(bad_zero["executable"])

        bad_order = strategies.calculate_position_plan(10.0, 9.0, 9.5, 11.0, acct, used_mv=0.0, market=green_mkt)
        self.assertFalse(bad_order["prices_valid"])
        self.assertEqual(bad_order["rec_shares"], 0)

        non_lot = strategies.calculate_position_plan(9.20, 8.79, 8.51, 10.50, acct, custom_shares=150, used_mv=0.0, market=green_mkt)
        self.assertFalse(non_lot["shares_valid"])
        self.assertFalse(non_lot["executable"])

        # Remaining total-position cap < 1 lot -> rec_shares == 0
        # Total cap = 7708 * 0.8 = 6166.4; used_mv = 5500 -> left 666.4 < 920
        cap_fail = strategies.calculate_position_plan(9.20, 8.79, 8.51, 10.50, acct, used_mv=5500.0, market=green_mkt, available_cash=2208.0)
        self.assertEqual(cap_fail["rec_shares"], 0)
        self.assertFalse(cap_fail["pos_ok"])
        self.assertFalse(cap_fail["executable"])

        # Same-code anti-split-order cap: single cap = 7708 * 0.4 = 3083.2; existing same_code_mv = 2500 -> left 583.2 < 920
        split_fail = strategies.calculate_position_plan(
            9.20, 8.79, 8.51, 10.50, acct, used_mv=2500.0, market=green_mkt, same_code_mv=2500.0, available_cash=5208.0
        )
        self.assertEqual(split_fail["rec_shares"], 0)
        self.assertFalse(split_fail["pos_ok"])

        # Buy amount + buy fee > available cash (buy=920, fee=5.09 -> 925.09 > 922.00)
        cash_fail = strategies.calculate_position_plan(
            9.20, 8.79, 8.51, 10.50, acct, used_mv=0.0, market=green_mkt, available_cash=922.0
        )
        self.assertEqual(cash_fail["rec_shares"], 0)
        self.assertFalse(cash_fail["cash_ok"])
        self.assertFalse(cash_fail["executable"])

        # Unloaded position state or demo data must block execution
        unloaded = strategies.calculate_position_plan(
            9.20, 8.79, 8.51, 10.50, acct, used_mv=0.0, market=green_mkt, used_mv_loaded=False
        )
        self.assertFalse(unloaded["executable"])
        demo_plan = strategies.calculate_position_plan(
            9.20, 8.79, 8.51, 10.50, acct, used_mv=0.0, market=green_mkt, is_demo_data=True
        )
        self.assertFalse(demo_plan["executable"])

        # Reverse ideal_buy_price re-verified with exact fees/caps
        p_a = strategies.calculate_position_plan(15.00, 14.32, 13.88, 16.50, acct, used_mv=0.0, market=green_mkt, available_cash=7708.0)
        self.assertIsNotNone(p_a["ideal_buy_price"])
        recheck = strategies.calculate_position_plan(
            p_a["ideal_buy_price"],
            min(14.32, round(p_a["ideal_buy_price"] - 0.01, 2)),
            13.88,
            16.50,
            acct,
            custom_shares=p_a["ideal_buy_shares"],
            used_mv=0.0,
            market=green_mkt,
            available_cash=7708.0,
        )
        self.assertTrue(recheck["risk_ok"])
        self.assertTrue(recheck["rr_ok"])
        self.assertTrue(recheck["pos_ok"])
        self.assertTrue(recheck["cash_ok"])
        self.assertGreaterEqual(recheck["rec_shares"], 100)


class TestResistanceAndIndicators(IsolatedWorkbenchTestCase):
    """Covers 05 and Q3."""

    def test_05_real_prior_60d_resistance_no_108_inflation(self):
        dates = _make_trading_dates(dt.date(2026, 12, 25), 65)

        # Case 1: 1.0% below prior high (high=10.10, close=10.00) -> MUST return 10.10 and 1.0%, NOT 10.80 / 8%!
        bars_1pct = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0)
        ind1 = strategies.compute_indicators(bars_1pct)
        self.assertAlmostEqual(ind1["resistance"], 10.10, places=2)
        self.assertAlmostEqual(ind1["dist_to_high_pct"], 1.0, places=2)
        self.assertTrue(ind1["has_overhead_resistance"])
        self.assertFalse(ind1["is_breakout_close"])

        # Case 2: 1.5% below prior high
        bars_15 = _make_bars(dates, open_p=10.0, high_p=10.15, low_p=9.90, close_p=10.0)
        ind15 = strategies.compute_indicators(bars_15)
        self.assertAlmostEqual(ind15["resistance"], 10.15, places=2)
        self.assertAlmostEqual(ind15["dist_to_high_pct"], 1.5, places=2)

        # Case 3: >1.5% (3.0%) below prior high
        bars_3 = _make_bars(dates, open_p=10.0, high_p=10.30, low_p=9.90, close_p=10.0)
        ind3 = strategies.compute_indicators(bars_3)
        self.assertAlmostEqual(ind3["resistance"], 10.30, places=2)
        self.assertAlmostEqual(ind3["dist_to_high_pct"], 3.0, places=2)

        # Case 4: Today's high MUST be excluded from prior-60d high -> intraday pierce & pullback
        bars_pierce = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0)
        bars_pierce[-1]["high"] = 10.60
        bars_pierce[-1]["close"] = 10.05
        ind_p = strategies.compute_indicators(bars_pierce)
        self.assertAlmostEqual(ind_p["resistance"], 10.10, places=2)
        self.assertTrue(ind_p["is_intraday_pierce"])
        self.assertFalse(ind_p["is_breakout_close"])

        # Case 5: Breakout close above prior 60d high -> dist_to_high_pct is None, no overhead resistance
        bars_brk = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0)
        bars_brk[-1]["high"] = 10.50
        bars_brk[-1]["close"] = 10.40
        ind_b = strategies.compute_indicators(bars_brk)
        self.assertAlmostEqual(ind_b["resistance"], 10.10, places=2)
        self.assertTrue(ind_b["is_breakout_close"])
        self.assertFalse(ind_b["has_overhead_resistance"])
        self.assertIsNone(ind_b["dist_to_high_pct"])

        # Case 6: Exact tie (close == prior high)
        bars_tie = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0)
        bars_tie[-1]["close"] = 10.10
        ind_t = strategies.compute_indicators(bars_tie)
        self.assertTrue(ind_t["is_at_high"])
        self.assertEqual(ind_t["dist_to_high_pct"], 0.0)

        # Case 7: Insufficient history (< 60 prior bars)
        ind_short = strategies.compute_indicators(bars_1pct[-25:])
        self.assertTrue(ind_short["insufficient_history_60"])
        self.assertEqual(ind_short["hist_days_for_high"], 24)

    def test_05_default_target_does_not_inflate_by_far_resistance(self):
        dates = self._write_green_index(dt.date(2026, 12, 25))
        bars = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0)
        # Put a far historical peak at 20.00 (100% above close)
        bars[15]["high"] = 20.00
        _write_kline_csv(os.path.join(self.data_dir, "600872.csv"), bars)
        self._write_universe([{"code": "600872", "name": "中炬高新", "sector": "食品"}])

        with patch("backend.strategies.fetch_realtime_quotes", return_value={}), \
             patch("backend.market_data.fetch_tencent_index_quote", return_value=None):
            det = strategies.get_stock_detail("600872")
        # Default target_pct = 10% -> target MUST be 11.00, NOT 20.00 * 0.99 = 19.80!
        self.assertAlmostEqual(det["plan"]["target_price"], 11.00, places=2)
        self.assertAlmostEqual(det["indicators"]["resistance"], 20.00, places=2)

    def test_q3_zero_avg_volume_and_missing_amount_return_none(self):
        dates = _make_trading_dates(dt.date(2026, 12, 25), 65)
        bars = _make_bars(dates, volume=0.0, amount=None)
        bars[-1]["volume"] = 1000.0
        ind = strategies.compute_indicators(bars)
        self.assertIsNone(ind["v_ratio"])
        self.assertEqual(ind["v_ratio_source"], "missing")
        self.assertIsNone(ind["amt20_yi"])


class TestStrategiesAndData(IsolatedWorkbenchTestCase):
    """Covers 06, 07, 08, Q2, Q4."""

    def test_06_save_as_inherits_engine_for_all_four_builtins_and_persists(self):
        dates = self._write_green_index(dt.date(2026, 12, 25))
        bars = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0, volume=200000.0, amount=200_000_000.0)
        _write_kline_csv(os.path.join(self.data_dir, "600001.csv"), bars)
        self._write_universe([{"code": "600001", "name": "测试一", "sector": "机械"}])
        self._write_fundamentals_v2(
            [
                {
                    "code": "600001",
                    "sector": "机械",
                    "ocf": 5e8,
                    "deduct_yoy": 25.0,
                    "deduct_verified": 1,
                    "deduct_profit": 2e8,
                    "net_profit_yoy": 22.0,
                    "roe": 12.0,
                    "report_date": "2026-09-30",
                }
            ]
        )
        self._write_float_shares({"600001": 10_000_000})

        green_mkt = {"date": "2026-12-25", "level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "confirmed_close", "is_demo": False}
        with patch("backend.strategies.get_market_thermometer", return_value=green_mkt):
            for builtin_id in ("v1_ultrashort", "v2_slowbull", "minervini_vcp", "rps_leader_dip"):
                orig = db.get_strategy(builtin_id)
                copy1 = db.save_strategy(
                    {
                        "name": f"{builtin_id}_副本1",
                        "source_strategy_id": builtin_id,
                        "params": dict(orig["params"]),
                    }
                )
                self.assertEqual(copy1["engine_type"], builtin_id)

                # Edit copy1 & Save-As copy2 -> must still inherit engine_type!
                copy1_edited = db.save_strategy(
                    {
                        "id": copy1["id"],
                        "name": copy1["name"],
                        "params": dict(orig["params"]),
                    }
                )
                self.assertEqual(copy1_edited["engine_type"], builtin_id)
                copy2 = db.save_strategy(
                    {
                        "name": f"{builtin_id}_副本2",
                        "source_strategy_id": copy1["id"],
                        "params": dict(orig["params"]),
                    }
                )
                self.assertEqual(copy2["engine_type"], builtin_id)

                r_orig = strategies.run_strategy_scan(builtin_id)
                r_copy = strategies.run_strategy_scan(copy2["id"])
                self.assertEqual(
                    [(x["code"], x["pattern_tag"], x["score"]) for x in r_orig["results"]],
                    [(x["code"], x["pattern_tag"], x["score"]) for x in r_copy["results"]],
                )
                if builtin_id == "v2_slowbull":
                    # Flat bar must match 0 on both builtin V2.1 and its copy!
                    self.assertEqual(r_orig["matched_count"], 0)
                    self.assertEqual(r_copy["matched_count"], 0)

        # Backup export -> import must preserve engine_type
        bak = db.export_backup()
        db.import_backup(bak)
        restored = db.get_strategy(copy2["id"])
        self.assertEqual(restored["engine_type"], "rps_leader_dip")

    def test_07_near_ma_5_10_20_exact_mapping(self):
        dates = self._write_green_index(dt.date(2026, 12, 25))
        # Build bars where MA5 == 10.00 (0% away), MA10 == 9.70 (+3.1% away), MA20 == 9.55 (+4.7% away, within bias cap),
        # and v_ratio = 1.10 (does NOT trigger V1 <=1.05 bypass)
        bars = []
        for i, d in enumerate(dates):
            c = 9.40 if i < len(dates) - 5 else 10.00
            vol = 200000.0 if i < len(dates) - 1 else 220000.0  # v_ratio = 1.10
            bars.append(
                {
                    "date": d,
                    "open": c,
                    "high": c * 1.008,
                    "low": c * 0.992,
                    "close": c,
                    "volume": vol,
                    "amount": 200_000_000.0,
                }
            )
        bars[15]["high"] = 11.50
        _write_kline_csv(os.path.join(self.data_dir, "600005.csv"), bars)
        self._write_universe([{"code": "600005", "name": "均线测", "sector": "电子"}])
        self._write_fundamentals_v2(
            [
                {
                    "code": "600005",
                    "sector": "电子",
                    "ocf": 5e8,
                    "deduct_yoy": 20.0,
                    "deduct_verified": 1,
                    "report_date": "2026-09-30",
                }
            ]
        )
        self._write_float_shares({"600005": 10_000_000})

        green_mkt = {"date": "2026-12-25", "level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "confirmed_close", "is_demo": False}
        v1 = db.get_strategy("v1_ultrashort")
        p5 = dict(v1["params"])
        p5["pullback_ma"] = 5
        p5["pullback_band_pct"] = 2.0
        p5["max_vol_ratio"] = 1.15
        p5["min_amt20_yi"] = 0.01
        p5["max_vol20_pct"] = 20.0
        with patch("backend.strategies.get_market_thermometer", return_value=green_mkt):
            r5 = strategies.run_strategy_scan("v1_ultrashort", override_params=p5)
            p10 = {**p5, "pullback_ma": 10}
            r10 = strategies.run_strategy_scan("v1_ultrashort", override_params=p10)
            p20 = {**p5, "pullback_ma": 20}
            r20 = strategies.run_strategy_scan("v1_ultrashort", override_params=p20)

        self.assertEqual(r5["matched_count"], 1)
        self.assertEqual(r10["matched_count"], 0)
        self.assertEqual(r20["matched_count"], 0)

    def test_08_and_q2_fundamentals_empty_unverified_and_v21_unaffected(self):
        dates = self._write_green_index(dt.date(2026, 12, 25))
        bars = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0, volume=200000.0, amount=200_000_000.0)
        bars[15]["high"] = 11.50
        bars[-1]["volume"] = 180000.0
        _write_kline_csv(os.path.join(self.data_dir, "600008.csv"), bars)
        self._write_universe([{"code": "600008", "name": "财报测", "sector": "化工"}])
        self._write_float_shares({"600008": 10_000_000})

        green_mkt = {"date": "2026-12-25", "level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "confirmed_close", "is_demo": False}
        with patch("backend.strategies.get_market_thermometer", return_value=green_mkt):
            # 1) Completely empty fundamentals -> V1 (requires positive OCF & deduct_yoy>=10) MUST return 0 with data_warning!
            r_empty = strategies.run_strategy_scan("v1_ultrashort")
            self.assertEqual(r_empty["matched_count"], 0)
            self.assertTrue(r_empty["data_warning"])
            self.assertEqual(r_empty["missing_fundamentals"], 1)

            # 2) Legacy v1 CSV (SJLTZ in deduct_yoy, no deduct_verified column) MUST NOT be treated as verified!
            with open(market_data.FUNDAMENTALS_CSV, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["code", "ocf", "deduct_yoy", "pe", "sector"])
                w.writerow(["600008", "500000000", "35.0", "15.0", "化工"])
            fmap = market_data.load_fundamentals_map()
            self.assertIsNone(fmap["600008"]["deduct_yoy"])
            self.assertFalse(fmap["600008"]["deduct_verified"])
            r_legacy = strategies.run_strategy_scan("v1_ultrashort")
            self.assertEqual(r_legacy["matched_count"], 0)

            # 3) Verified real zero value (deduct_yoy=0.0): blocked when min=10, passes when min=0!
            self._write_fundamentals_v2(
                [
                    {
                        "code": "600008",
                        "sector": "化工",
                        "ocf": 5e8,
                        "deduct_yoy": 0.0,
                        "deduct_verified": 1,
                        "report_date": "2026-09-30",
                    }
                ]
            )
            r_zero_blocked = strategies.run_strategy_scan("v1_ultrashort")
            self.assertEqual(r_zero_blocked["matched_count"], 0)
            v1_p = dict(db.get_strategy("v1_ultrashort")["params"])
            v1_p["min_deduct_profit_yoy"] = 0.0
            r_zero_pass = strategies.run_strategy_scan("v1_ultrashort", override_params=v1_p)
            self.assertEqual(r_zero_pass["matched_count"], 1)

    def test_q2_and_q4_partial_datacenter_does_not_overwrite_universe_and_inventory_checks_validity(self):
        self._write_universe([{"code": "600001", "name": "有效股", "sector": "工业"}])
        self._write_fundamentals_v2(
            [
                {
                    "code": "600001",
                    "sector": "工业",
                    "ocf": 1e8,
                    "deduct_yoy": 12.0,
                    "deduct_verified": 1,
                    "report_date": "2026-09-30",
                }
            ]
        )
        # Simulate incomplete datacenter fetch -> _persist_fundamentals_and_universe must NOT overwrite!
        market_data._persist_fundamentals_and_universe({"ok": False, "universe_complete": False, "merged": {}})
        self.assertIn("600001", market_data.load_universe_map())
        self.assertTrue(market_data.load_fundamentals_map()["600001"]["deduct_verified"])

        # Partial disclosure (universe_complete=False) must NOT overwrite universe.csv even if merged has 1 item
        market_data._persist_fundamentals_and_universe(
            {
                "ok": True,
                "universe_complete": False,
                "merged": {
                    "600001": {
                        "code": "600001",
                        "name": "有效股",
                        "ex": "sh",
                        "sector": "工业",
                        "ocf": 1e8,
                        "deduct_yoy": 12.0,
                        "deduct_verified": "1",
                        "report_date": "2026-09-30",
                    }
                },
            }
        )
        self.assertIn("600001", market_data.load_universe_map())

        # Inventory checks: 1 valid fresh file (>=25 bars), 1 empty/invalid file, 1 residual out-of-universe file
        dates = _make_trading_dates(market_data.latest_cn_trading_date(), 30)
        _write_kline_csv(os.path.join(self.data_dir, "600001.csv"), _make_bars(dates))
        self._write_universe(
            [
                {"code": "600001", "name": "有效股", "sector": "工业"},
                {"code": "600002", "name": "空文件", "sector": "工业"},
            ]
        )
        with open(os.path.join(self.data_dir, "600002.csv"), "w", encoding="utf-8") as f:
            f.write("date,open,high,low,close,volume,amount\n")
        # Residual delisted/ST code outside universe
        _write_kline_csv(os.path.join(self.data_dir, "600999.csv"), _make_bars(dates))

        inv = market_data.get_data_inventory()
        self.assertEqual(inv["universe_count"], 2)
        self.assertEqual(inv["kline_count"], 1)
        self.assertEqual(inv["invalid_kline_count"], 1)
        self.assertEqual(inv["residual_kline_count"], 1)
        self.assertEqual(inv["deduct_verified_count"], 1)


class TestMonitorQuotesAndAlerts(IsolatedWorkbenchTestCase):
    """Covers 03, 04, 10, Q5, Q6, and 4-A."""

    def test_03_quote_freshness_timestamp_and_demo_offline_never_trigger_or_consume_cooldown(self):
        # Trading time: Friday 2026-12-25 14:45:00 BJ
        t_1445 = dt.datetime(2026, 12, 25, 14, 45, 0, tzinfo=market_data.BJ_TZ)
        # 1) Frozen 10:30 quote at 14:45 -> REJECTED!
        ok, reason = market_data.is_quote_fresh_for_live(
            {"price": 18.0, "is_live": True, "is_demo": False, "time": "20261225103000"},
            now_bj=t_1445,
        )
        self.assertFalse(ok)
        self.assertIn("冻结", reason)

        # 2) Future timestamp -> REJECTED!
        ok_f, reason_f = market_data.is_quote_fresh_for_live(
            {"price": 18.0, "is_live": True, "is_demo": False, "time": "20261225151000"},
            now_bj=t_1445,
        )
        self.assertFalse(ok_f)
        self.assertIn("晚于当前北京时间", reason_f)

        # 3) Lunch break (12:00 BJ with 11:29:50 quote) -> ACCEPTED!
        t_lunch = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=market_data.BJ_TZ)
        ok_l, _ = market_data.is_quote_fresh_for_live(
            {"price": 18.0, "is_live": True, "is_demo": False, "time": "20261225112950"},
            now_bj=t_lunch,
        )
        self.assertTrue(ok_l)

        # 4) Offline/demo quote on holding A while holding B has valid quote ->
        #    A must NOT alert & must NOT consume cooldown; B MUST alert; when A recovers, A MUST alert on first tick!
        self._write_green_index(dt.date(2026, 12, 25))
        db.save_settings({"notify": {"cooldown_mode": "daily", "dingtalk_enabled": True, "dingtalk_webhook": "https://fake.example/dt"}})
        t_a = db.create_trade(
            {
                "account_type": "real",
                "code": "600100",
                "name": "测试A",
                "buy_date": "2026-12-23",
                "buy_price": 20.0,
                "shares": 100,
                "soft_stop": 19.10,
                "hard_stop": 18.50,
                "target_price": 22.0,
            }
        )
        db.create_trade(
            {
                "account_type": "real",
                "code": "600200",
                "name": "测试B",
                "buy_date": "2026-12-23",
                "buy_price": 10.0,
                "shares": 100,
                "soft_stop": 9.55,
                "hard_stop": 9.25,
                "target_price": 11.0,
            }
        )
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False, "close": 3400.0, "ma20": 3300.0, "ma60": 3200.0, "date": "2026-12-25", "session": {"status": "盘中", "morning_guard": False}}
        quotes_tick1 = {
            "600100": {"code": "600100", "price": 15.0, "open": 15.0, "high": 15.0, "prev_close": 15.0, "is_live": False, "is_demo": True, "time": "2026-12-25"},
            "600200": {"code": "600200", "price": 9.10, "open": 9.80, "high": 9.90, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225144430"},
        }
        ok_push = {"ok": True, "partial_ok": True, "channels": ["钉钉(mock)"], "errors": [], "details": [{"channel": "dingtalk", "ok": True, "message": "ok"}]}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=quotes_tick1), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            res1 = monitor.evaluate_intraday_once(force=True, now_bj=t_1445)
        codes_alerted_1 = [a["code"] for a in res1["new_alerts"]]
        self.assertNotIn("600100", codes_alerted_1)
        self.assertIn("600200", codes_alerted_1)
        self.assertTrue(any("600100" in w for w in res1["quote_warnings"]))

        # Overview must also NOT treat demo quote as valid hard stop
        with patch("app.get_market_thermometer", return_value=green_mkt), \
             patch("app.fetch_realtime_quotes", return_value=quotes_tick1), \
             patch("backend.market_data.now_beijing", return_value=t_1445):
            ov = main_app.api_overview()
        h_a = next(h for h in ov["holdings"] if h["id"] == t_a["id"])
        self.assertFalse(h_a["quote_valid"])
        self.assertFalse(h_a["q4"]["hit_hard_stop"])

        # Tick 2: 600100 recovers with valid live quote 18.40 -> MUST alert immediately (cooldown was NOT consumed!)
        quotes_tick2 = {
            "600100": {"code": "600100", "price": 18.40, "open": 19.50, "high": 19.60, "prev_close": 20.0, "is_live": True, "is_demo": False, "time": "20261225144450"},
            "600200": {"code": "600200", "price": 9.10, "open": 9.80, "high": 9.90, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225144450"},
        }
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=quotes_tick2), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            res2 = monitor.evaluate_intraday_once(force=True, now_bj=t_1445)
        codes_alerted_2 = [a["code"] for a in res2["new_alerts"]]
        self.assertIn("600100", codes_alerted_2)
        self.assertNotIn("600200", codes_alerted_2)  # Already cooled down

    def test_04_index_freshness_stale_prev_close_and_intraday_merge_once(self):
        # 1) Stale 2020 index CSV (all 3200) -> MUST be unconfirmed & entry_blocked, NOT green!
        stale_dates = _make_trading_dates(dt.date(2020, 6, 30), 65)
        _write_kline_csv(market_data.INDEX_CSV, _make_bars(stale_dates, close_p=3200.0, open_p=3200.0, high_p=3200.0, low_p=3200.0))
        t_fri_1445 = dt.datetime(2026, 12, 25, 14, 45, 0, tzinfo=market_data.BJ_TZ)
        with patch("backend.market_data.fetch_tencent_index_quote", return_value=None), \
             patch("backend.market_data.fetch_tencent_index_bars", return_value=[]):
            mkt_stale = strategies.get_market_thermometer(now_bj=t_fri_1445)
        self.assertEqual(mkt_stale["level"], "unconfirmed")
        self.assertTrue(mkt_stale["entry_blocked"])
        self.assertEqual(mkt_stale["freshness"], "stale")

        # 2) Prev-day close (2026-12-24) during Friday 14:45 with live quote down -> prev_close cannot prove Friday 14:45 -> unconfirmed!
        self._write_green_index(dt.date(2026, 12, 24))
        with patch("backend.market_data.fetch_tencent_index_quote", return_value=None), \
             patch("backend.market_data.fetch_tencent_index_bars", return_value=[]):
            mkt_prev = strategies.get_market_thermometer(now_bj=t_fri_1445)
        self.assertEqual(mkt_prev["level"], "unconfirmed")
        self.assertTrue(mkt_prev["entry_blocked"])
        self.assertEqual(mkt_prev["freshness"], "prev_close")

        # 3) Yesterday green, today live drops below MA20 & MA60 -> red & today merged ONCE!
        live_red_q = {
            "date": "2026-12-25",
            "open": 3100.0,
            "high": 3120.0,
            "low": 3000.0,
            "close": 3050.0,
            "price": 3050.0,
            "volume": 1e8,
            "amount": 1e11,
            "time": "20261225144450",
            "is_live": True,
            "is_demo": False,
        }
        with patch("backend.market_data.fetch_tencent_index_quote", return_value=live_red_q):
            idx_bars, idx_demo, idx_meta = market_data.load_index_bars_with_status(now_bj=t_fri_1445)
            mkt_live_red = strategies.get_market_thermometer(now_bj=t_fri_1445)
        self.assertEqual(idx_meta["freshness"], "intraday_live")
        self.assertFalse(idx_demo)
        self.assertEqual(sum(1 for b in idx_bars if b["date"] == "2026-12-25"), 1)
        self.assertEqual(mkt_live_red["level"], "red")
        self.assertTrue(mkt_live_red["entry_blocked"])

        # 4) Weekend (Saturday 2026-12-26) with Friday 2026-12-25 confirmed close -> green!
        self._write_green_index(dt.date(2026, 12, 25))
        t_sat = dt.datetime(2026, 12, 26, 10, 0, 0, tzinfo=market_data.BJ_TZ)
        mkt_sat = strategies.get_market_thermometer(now_bj=t_sat)
        self.assertEqual(mkt_sat["freshness"], "confirmed_close")
        self.assertEqual(mkt_sat["level"], "green")
        self.assertFalse(mkt_sat["entry_blocked"])

        # 5) Index anomaly (unconfirmed) must NOT block valid holding hard-stop alert!
        db.create_trade(
            {
                "account_type": "real",
                "code": "600300",
                "name": "维维测试",
                "buy_date": "2026-12-23",
                "buy_price": 10.0,
                "shares": 100,
                "soft_stop": 9.55,
                "hard_stop": 9.25,
                "target_price": 11.0,
            }
        )
        unconf_mkt = {"level": "unconfirmed", "light": "未确认", "entry_blocked": True, "freshness": "stale", "is_demo": False}
        valid_q = {"600300": {"code": "600300", "price": 9.10, "open": 9.50, "high": 9.60, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225144450"}}
        ok_push = {"ok": True, "partial_ok": True, "channels": [], "errors": [], "details": []}
        with patch("backend.monitor.get_market_thermometer", return_value=unconf_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=valid_q), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            res_idx_fail = monitor.evaluate_intraday_once(force=True, now_bj=t_fri_1445)
        self.assertTrue(any(a["code"] == "600300" and a["alert_type"] == "stop_loss" for a in res_idx_fail["new_alerts"]))

    def test_q5_trailing_stop_shields_buy_day_high_today_and_risk_priority(self):
        dates = _make_trading_dates(dt.date(2026, 12, 25), 20)
        bars = _make_bars(dates, open_p=10.0, high_p=10.10, low_p=9.90, close_p=10.0)
        # Morning spike on buy day 2026-12-25 up to 10.70, afternoon buy at 10.00, post-buy price 10.10
        bars[-1]["high"] = 10.70
        _write_kline_csv(os.path.join(self.data_dir, "600500.csv"), bars)

        trade = db.create_trade(
            {
                "account_type": "real",
                "code": "600500",
                "name": "移盈测",
                "buy_date": "2026-12-25",
                "buy_price": 10.0,
                "shares": 100,
                "soft_stop": 9.55,
                "hard_stop": 9.25,
                "target_price": 11.0,
            }
        )
        ma5_1, peak_1 = monitor._calc_holding_trail_metrics(
            code="600500",
            buy_date="2026-12-25",
            live_price=10.10,
            high_today=10.70,
            today_str="2026-12-25",
            peak_price_db=0.0,
            trade_id=trade["id"],
        )
        self.assertLess(peak_1, 10.60)  # Must NOT arm +6% from pre-buy morning spike 10.70!
        self.assertAlmostEqual(peak_1, 10.10, places=2)

        # Post-buy price rises to 10.65 -> arms +6% and persists peak_price across restart!
        ma5_2, peak_2 = monitor._calc_holding_trail_metrics(
            code="600500",
            buy_date="2026-12-25",
            live_price=10.65,
            high_today=10.70,
            today_str="2026-12-25",
            peak_price_db=peak_1,
            trade_id=trade["id"],
        )
        self.assertGreaterEqual(peak_2, 10.60)
        reloaded = next(t for t in db.list_trades(account_type="real") if t["id"] == trade["id"])
        self.assertAlmostEqual(reloaded["peak_price"], 10.65, places=2)

        # Risk-first priority: if hard stop & trail_armed + below MA5 happen together, ONLY hard_stop alerts!
        t_1450 = dt.datetime(2026, 12, 28, 14, 50, 0, tzinfo=market_data.BJ_TZ)
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        q_crash = {"600500": {"code": "600500", "price": 9.10, "open": 9.90, "high": 10.80, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261228144940"}}
        ok_push = {"ok": True, "partial_ok": True, "channels": [], "errors": [], "details": []}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_crash), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            res_prio = monitor.evaluate_intraday_once(force=True, now_bj=t_1450)
        types_500 = [a["alert_type"] for a in res_prio["new_alerts"] if a["code"] == "600500"]
        self.assertEqual(types_500, ["stop_loss"])

    def test_q6_and_4a_high_open_cents_near_zero_soft_void_and_red_silence(self):
        # Exact integer-cent >3% check: 10.00 -> 10.30 is NOT >3%; 19.98 -> 20.58 IS >3%
        self.assertFalse(monitor._is_high_open_gt_3pct(10.30, 10.00))
        self.assertTrue(monitor._is_high_open_gt_3pct(20.58, 19.98))

        # near_alert_pct = 0 disables buy_near and persists cleanly
        db.save_settings({"schedule": {"near_alert_pct": 0.0}})
        self.assertEqual(db.get_settings()["schedule"]["near_alert_pct"], 0.0)

        db.upsert_watchlist(
            {
                "code": "600600",
                "name": "自选测",
                "status": "focus",
                "buy_plan_price": 10.00,
                "soft_stop_price": 9.55,
                "hard_stop_price": 9.25,
                "target_price": 11.00,
            }
        )
        t_1030 = dt.datetime(2026, 12, 25, 10, 30, 0, tzinfo=market_data.BJ_TZ)
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
        red_mkt = {"level": "red", "light": "红灯", "entry_blocked": True, "freshness": "intraday_live", "is_demo": False}
        ok_push = {"ok": True, "partial_ok": True, "channels": [], "errors": [], "details": []}

        # 1) near_alert_pct = 0 -> price 10.03 (0.3% above 10.00) must NOT fire buy_near
        q_near = {"600600": {"code": "600600", "price": 10.03, "open": 10.05, "high": 10.08, "prev_close": 10.00, "is_live": True, "is_demo": False, "time": "20261225102940"}}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_near), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_near0 = monitor.evaluate_intraday_once(force=True, now_bj=t_1030)
        self.assertEqual([a for a in r_near0["new_alerts"] if a["code"] == "600600"], [])

        # 2) v1.9.3 red-light decoupling: unconfirmed market silences, red light emits countertrend observation buy_hit with explicit disclaimer!
        q_hit = {"600600": {"code": "600600", "price": 9.95, "open": 10.00, "high": 10.02, "prev_close": 10.00, "is_live": True, "is_demo": False, "time": "20261225102950"}}
        unc_mkt = {"level": "unconfirmed", "light": "数据未确认", "entry_blocked": True, "freshness": "stale", "is_demo": False}
        with patch("backend.monitor.get_market_thermometer", return_value=unc_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_hit), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_unc = monitor.evaluate_intraday_once(force=True, now_bj=t_1030)
        self.assertEqual([a for a in r_unc["new_alerts"] if a["code"] == "600600"], [])

        with patch("backend.monitor.get_market_thermometer", return_value=red_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_hit), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_red = monitor.evaluate_intraday_once(force=True, now_bj=t_1030)
        red_600 = [a for a in r_red["new_alerts"] if a["code"] == "600600"]
        self.assertEqual(len(red_600), 1)
        self.assertIn("红灯逆势机会", red_600[0]["title"])
        self.assertIn("大盘红灯，个股策略条件满足，逆势机会观察，正式策略暂不放行", red_600[0]["message"])

        # 3) Soft-stop breach on watchlist voids buy_hit for rest of day even after rebound!
        q_below_soft = {"600600": {"code": "600600", "price": 9.40, "open": 10.00, "high": 10.00, "prev_close": 10.00, "is_live": True, "is_demo": False, "time": "20261225102950"}}
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_below_soft), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_void = monitor.evaluate_intraday_once(force=True, now_bj=t_1030)
        void_600 = [a for a in r_void["new_alerts"] if a["code"] == "600600"]
        self.assertTrue(all(a["alert_type"] == "info" and "作废" in a["title"] for a in void_600))

        # Rebound back to 9.95 later the same day -> STILL voided, no buy_hit!
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q_hit), \
             patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
            r_rebound = monitor.evaluate_intraday_once(force=True, now_bj=t_1030)
        self.assertEqual([a for a in r_rebound["new_alerts"] if a["code"] == "600600"], [])

    def test_10_push_retry_partial_success_all_disabled_and_market_light_retry(self):
        db.save_settings(
            {
                "notify": {
                    "cooldown_mode": "daily",
                    "dingtalk_enabled": True,
                    "dingtalk_webhook": "https://fake.example/dt",
                    "feishu_enabled": True,
                    "feishu_webhook": "https://fake.example/fs",
                }
            }
        )
        db.create_trade(
            {
                "account_type": "real",
                "code": "600700",
                "name": "重试测",
                "buy_date": "2026-12-23",
                "buy_price": 20.0,
                "shares": 100,
                "soft_stop": 19.10,
                "hard_stop": 18.50,
                "target_price": 22.0,
            }
        )
        t1 = dt.datetime(2026, 12, 25, 14, 0, 0, tzinfo=market_data.BJ_TZ)
        t2 = dt.datetime(2026, 12, 25, 14, 2, 0, tzinfo=market_data.BJ_TZ)
        t3 = dt.datetime(2026, 12, 25, 14, 4, 0, tzinfo=market_data.BJ_TZ)
        green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False, "close": 3400.0, "ma20": 3300.0, "ma60": 3200.0, "date": "2026-12-25"}
        q1 = {"600700": {"code": "600700", "price": 18.40, "open": 19.50, "high": 19.60, "prev_close": 20.0, "is_live": True, "is_demo": False, "time": "20261225135950"}}
        q2 = {"600700": {"code": "600700", "price": 18.38, "open": 19.50, "high": 19.60, "prev_close": 20.0, "is_live": True, "is_demo": False, "time": "20261225140150"}}
        q3 = {"600700": {"code": "600700", "price": 18.35, "open": 19.50, "high": 19.60, "prev_close": 20.0, "is_live": True, "is_demo": False, "time": "20261225140350"}}

        calls = []

        def fake_dispatch(title, body, return_detail=False, only_channel=None):
            calls.append(only_channel)
            if only_channel == "dingtalk":
                return ["钉钉"] if not return_detail else {"ok": True, "channels": ["钉钉"], "errors": [], "details": []}
            if only_channel == "feishu":
                if calls.count("feishu") == 1:
                    return [] if not return_detail else {"ok": False, "channels": [], "errors": ["timeout"], "details": []}
                return ["飞书"] if not return_detail else {"ok": True, "channels": ["飞书"], "errors": [], "details": []}
            return []

        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q1), \
             patch("backend.monitor.dispatch_external_notification", side_effect=fake_dispatch):
            r1 = monitor.evaluate_intraday_once(force=True, now_bj=t1)
        self.assertEqual(len(r1["new_alerts"]), 1)
        self.assertEqual(calls.count("dingtalk"), 1)
        self.assertEqual(calls.count("feishu"), 1)

        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q2), \
             patch("backend.monitor.dispatch_external_notification", side_effect=fake_dispatch):
            r2 = monitor.evaluate_intraday_once(force=True, now_bj=t2)
        # MUST retry ONLY feishu, NOT re-spam dingtalk, and NOT create duplicate local alert!
        self.assertEqual(calls.count("dingtalk"), 1)
        self.assertEqual(calls.count("feishu"), 2)
        self.assertEqual(len(r2["new_alerts"]), 0)
        self.assertEqual(len([a for a in db.list_alerts() if a["code"] == "600700"]), 1)

        # Tick 3: Fully delivered -> no more sends!
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q3), \
             patch("backend.monitor.dispatch_external_notification", side_effect=fake_dispatch):
            monitor.evaluate_intraday_once(force=True, now_bj=t3)
        self.assertEqual(calls.count("dingtalk"), 1)
        self.assertEqual(calls.count("feishu"), 2)

        # Market light transition retry when initial push fails (even when next tick stays red!)
        db.set_meta("last_market_light_level", "green")
        red_mkt = {"level": "red", "light": "红灯", "entry_blocked": True, "freshness": "intraday_live", "is_demo": False, "close": 3100.0, "ma20": 3300.0, "ma60": 3200.0, "date": "2026-12-25"}
        ml_calls = []

        def fake_ml_dispatch(title, body, return_detail=False, only_channel=None):
            ml_calls.append(only_channel)
            if len(ml_calls) <= 2:
                return []
            return [only_channel]

        with patch("backend.monitor.get_market_thermometer", return_value=red_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q2), \
             patch("backend.monitor.dispatch_external_notification", side_effect=fake_ml_dispatch):
            monitor.evaluate_intraday_once(force=True, now_bj=t2)
        with patch("backend.monitor.get_market_thermometer", return_value=red_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q3), \
             patch("backend.monitor.dispatch_external_notification", side_effect=fake_ml_dispatch):
            monitor.evaluate_intraday_once(force=True, now_bj=t3)
        self.assertEqual(len(ml_calls), 4)  # 2 channels failed on tick 1 -> both retried on tick 2!

        # All external channels disabled -> settled immediately, no retry loop
        db.save_settings({"notify": {"dingtalk_enabled": False, "feishu_enabled": False, "email": {"enabled": False}}})
        db.set_meta("last_market_light_level", "red")
        no_ext_calls = []
        with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
             patch("backend.monitor.fetch_realtime_quotes", return_value=q3), \
             patch("backend.monitor.dispatch_external_notification", side_effect=lambda *a, **k: no_ext_calls.append(a) or {"ok": False, "channels": [], "errors": [], "details": []}):
            monitor.evaluate_intraday_once(force=True, now_bj=t3)
            monitor.evaluate_intraday_once(force=True, now_bj=t3 + dt.timedelta(minutes=2))
        self.assertEqual(len(no_ext_calls), 0)


class TestAnnouncementsPagination(IsolatedWorkbenchTestCase):
    """Covers 11 (26/31 items, multi-page, dedup, duplicate page, page-2 failure)."""

    def _make_ann_page(self, items: list[dict], total_hits: int) -> str:
        return json.dumps({"data": {"total_hits": total_hits, "list": items}}, ensure_ascii=False)

    def test_11_26_and_31_items_and_incomplete_failures(self):
        today = market_data.now_beijing().date()
        d_str = today.isoformat()

        # Case A: 26 items within 30d, only #26 has "减持" -> status=risk, #26 MUST be in items & AI prompt!
        items_26 = [
            {"art_code": f"A{i}", "title": f"常规公告第{i}条", "notice_date": f"{d_str} 09:00:00"}
            for i in range(1, 26)
        ] + [{"art_code": "A26", "title": "股东减持股份计划公告", "notice_date": f"{d_str} 08:00:00"}]

        with patch("backend.market_data._http_get", return_value=self._make_ann_page(items_26, 26)):
            r26 = market_data.fetch_recent_announcements("600872", days=30, force_refresh=True)
        self.assertEqual(r26["status"], "risk")
        self.assertTrue(r26["complete"])
        self.assertEqual(r26["total"], 26)
        self.assertEqual(len(r26["items"]), 26)
        self.assertTrue(any("减持" in x["title"] for x in r26["items"]))

        det_stub = {
            "code": "600872",
            "name": "中炬高新",
            "sector": "食品",
            "indicators": {"close": 19.0, "chg_pct": 0.5, "turnover": 1.2, "v_ratio": 0.9, "rps": 60, "dist_to_high_pct": 12.0, "has_overhead_resistance": True, "resistance": 21.5},
            "fundamentals": {"ocf": 1e8, "deduct_yoy": 45.7, "deduct_verified": True, "roe": 12.0, "report_date": "2026-09-30"},
            "announcements": r26,
        }
        with patch("backend.ai_service.get_stock_detail", return_value=det_stub):
            ai26 = ai_service.ai_risk_check("600872")
        self.assertIn("股东减持股份计划公告", ai26["prompt"])

        # Case B: 31 items across 2 pages, only #31 has "减持" -> MUST paginate and detect risk!
        p1 = [
            {"art_code": f"B{i}", "title": f"常规公告第{i}条", "notice_date": f"{d_str} 09:00:00"}
            for i in range(1, 31)
        ]
        p2 = [{"art_code": "B31", "title": "控股股东减持预披露公告", "notice_date": f"{d_str} 08:00:00"}]

        def mock_pages(url, **kwargs):
            if "page_index=2" in url:
                return self._make_ann_page(p2, 31)
            return self._make_ann_page(p1, 31)

        with patch("backend.market_data._http_get", side_effect=mock_pages):
            r31 = market_data.fetch_recent_announcements("600872", days=30, force_refresh=True)
        self.assertEqual(r31["status"], "risk")
        self.assertTrue(r31["complete"])
        self.assertEqual(r31["total"], 31)
        self.assertEqual(r31["pages_fetched"], 2)
        self.assertTrue(any("控股股东减持预披露公告" in x["title"] for x in r31["risk_items"]))

        # Case C: Page 2 network failure (no risk on page 1) -> status="incomplete", NEVER "clean"!
        def mock_p2_fail(url, **kwargs):
            if "page_index=2" in url:
                raise RuntimeError("connection reset")
            return self._make_ann_page(p1, 31)

        with patch("backend.market_data._http_get", side_effect=mock_p2_fail):
            r_inc = market_data.fetch_recent_announcements("600872", days=30, force_refresh=True)
        self.assertEqual(r_inc["status"], "incomplete")
        self.assertFalse(r_inc["complete"])

        # Case D: Page 1 has risk AND Page 2 fails -> status="risk_incomplete" (preserves hits + incomplete!)
        p1_risk = list(p1)
        p1_risk[0] = {"art_code": "B1", "title": "部分股份质押公告", "notice_date": f"{d_str} 10:00:00"}

        def mock_p2_fail_with_risk(url, **kwargs):
            if "page_index=2" in url:
                raise RuntimeError("timeout")
            return self._make_ann_page(p1_risk, 31)

        with patch("backend.market_data._http_get", side_effect=mock_p2_fail_with_risk):
            r_ri = market_data.fetch_recent_announcements("600872", days=30, force_refresh=True)
        self.assertEqual(r_ri["status"], "risk_incomplete")
        self.assertFalse(r_ri["complete"])
        self.assertEqual(r_ri["risk_count"], 1)

        # Case E: Duplicate page returned on page 2 -> stops safely and marks incomplete!
        with patch("backend.market_data._http_get", return_value=self._make_ann_page(p1, 60)):
            r_dup = market_data.fetch_recent_announcements("600872", days=30, force_refresh=True)
        self.assertEqual(r_dup["status"], "incomplete")
        self.assertFalse(r_dup["complete"])


class TestLedgerBackupAndLegacyBug(IsolatedWorkbenchTestCase):
    """Covers 09, 12, Q8, and the newly discovered legacy-holdings auto-reimport + ghost watchlist holding bug."""

    def test_09_and_12_paper_t1_atomic_close_v1_batch_and_ai_journal_truncation(self):
        # 1) Weekend / holiday buy rejected for paper
        with self.assertRaises(ValueError):
            db.create_trade({"account_type": "paper", "code": "600872", "buy_date": "2026-12-26", "buy_price": 10.0, "shares": 100})

        # 2) Valid paper buy on 2026-12-24
        t = db.create_trade(
            {
                "account_type": "paper",
                "code": "600872",
                "name": "中炬高新",
                "strategy_id": "v1_ultrashort",
                "strategy_name": "V1 超短",
                "buy_date": "2026-12-24",
                "buy_price": 10.0,
                "shares": 100,
                "market_level": "green",
            }
        )
        # Same-day close rejected (T+1)!
        with self.assertRaises(ValueError):
            db.close_trade(t["id"], {"sell_date": "2026-12-24", "sell_price": 10.5})
        # Reversed date rejected!
        with self.assertRaises(ValueError):
            db.close_trade(t["id"], {"sell_date": "2026-12-23", "sell_price": 10.5})
        # Weekend sell rejected for paper!
        with self.assertRaises(ValueError):
            db.close_trade(t["id"], {"sell_date": "2026-12-26", "sell_price": 10.5})
        # Next valid trading day (2026-12-25) succeeds!
        closed = db.close_trade(t["id"], {"sell_date": "2026-12-25", "sell_price": 10.8})
        self.assertEqual(closed["status"], "closed")
        # Duplicate close atomically rejected!
        with self.assertRaises(ValueError):
            db.close_trade(t["id"], {"sell_date": "2026-12-28", "sell_price": 10.9})

        # 3) V1 validation batching: create 1 red-light V1, 1 V2.1 paper, plus 29 more closed + 11 open to test AI truncation (12)
        t_red = db.create_trade(
            {
                "account_type": "paper",
                "code": "600872",
                "strategy_id": "v1_ultrashort",
                "buy_date": "2026-12-23",
                "buy_price": 10.0,
                "shares": 100,
                "market_level": "red",
            }
        )
        db.close_trade(t_red["id"], {"sell_date": "2026-12-24", "sell_price": 10.2})

        t_v2 = db.create_trade(
            {
                "account_type": "paper",
                "code": "600872",
                "strategy_id": "v2_lowvol",
                "buy_date": "2026-12-23",
                "buy_price": 10.0,
                "shares": 100,
                "market_level": "green",
            }
        )
        db.close_trade(t_v2["id"], {"sell_date": "2026-12-24", "sell_price": 10.3})

        # Bump paper asset temporarily so we can open 11 simultaneous paper positions for truncation test
        db.save_settings({"account": {"total_asset": 200000.0}})
        for i in range(29):
            tx = db.create_trade(
                {
                    "account_type": "paper",
                    "code": f"600{100 + i:03d}",
                    "strategy_id": "v1_ultrashort",
                    "buy_date": "2026-12-23",
                    "buy_price": 10.0,
                    "shares": 100,
                    "market_level": "green",
                }
            )
            db.close_trade(tx["id"], {"sell_date": "2026-12-24", "sell_price": 10.5})
        for i in range(11):
            db.create_trade(
                {
                    "account_type": "paper",
                    "code": f"601{100 + i:03d}",
                    "strategy_id": "v1_ultrashort",
                    "buy_date": "2026-12-25",
                    "buy_price": 10.0,
                    "shares": 100,
                    "market_level": "green",
                }
            )

        api_t = main_app.api_list_trades(account_type="paper")
        v1v = api_t["v1_validation"]
        self.assertEqual(v1v["valid_closed"], 30)  # 1 initial + 29 valid green V1
        self.assertEqual(v1v["red_light_closed"], 1)
        self.assertEqual(v1v["other_strategy_closed"], 1)
        self.assertEqual(api_t["stats"]["closed_count"], 32)
        self.assertEqual(api_t["stats"]["open_count"], 11)

        # AI journal review: must show FULL summary (32 closed / 11 open) AND explicit truncation notice (30 / 10)
        ai_rev = ai_service.ai_journal_review(account_type="paper")
        self.assertIn("已平仓 32 笔", ai_rev["prompt"])
        self.assertIn("持仓中 11 笔", ai_rev["prompt"])
        self.assertIn("严禁仅按展开明细推算全量胜率", ai_rev["prompt"])
        self.assertIn("仅展开最近 30 笔已平仓与 10 笔持仓明细", ai_rev["prompt"])

    def test_legacy_holdings_not_reimported_and_ghost_watchlist_holding_cleaned(self):
        legacy_dir = os.path.join(os.path.dirname(self.tmp_dir), "fake_v2_sibling_for_test")
        os.makedirs(legacy_dir, exist_ok=True)
        try:
            with open(os.path.join(legacy_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "holdings": [
                            {"code": "600888", "name": "旧项目持仓", "buy_price": 12.0, "shares": 100, "soft_stop": 11.4, "hard_stop": 11.0}
                        ]
                    },
                    f,
                )
            # Re-run init_db with empty trades -> MUST NOT auto-import sibling holdings!
            db.init_db()
            self.assertEqual(len(db.list_trades(account_type="real")), 0)

            # Create 1 real trade -> watchlist becomes holding; delete_trade -> watchlist demoted to watch!
            tr = db.create_trade(
                {
                    "account_type": "real",
                    "code": "600888",
                    "name": "测试实盘",
                    "buy_date": "2026-12-24",
                    "buy_price": 12.0,
                    "shares": 100,
                }
            )
            wl_before = next(w for w in db.list_watchlist() if w["code"] == "600888")
            self.assertEqual(wl_before["status"], "holding")

            db.delete_trade(tr["id"])
            wl_after = next(w for w in db.list_watchlist() if w["code"] == "600888")
            self.assertEqual(wl_after["status"], "watch")

            # Restart init_db -> STILL 0 real trades!
            db.init_db()
            self.assertEqual(len(db.list_trades(account_type="real")), 0)

            # Even if a ghost watchlist row has status="holding" without an open trade, monitor MUST NOT alert as holding!
            db.upsert_watchlist({"code": "600999", "name": "幽灵持仓", "status": "holding", "hard_stop_price": 15.0})
            t_1445 = dt.datetime(2026, 12, 25, 14, 45, 0, tzinfo=market_data.BJ_TZ)
            green_mkt = {"level": "green", "light": "绿灯", "entry_blocked": False, "freshness": "intraday_live", "is_demo": False}
            q_ghost = {"600999": {"code": "600999", "price": 10.0, "open": 10.0, "high": 10.0, "prev_close": 10.0, "is_live": True, "is_demo": False, "time": "20261225144450"}}
            ok_push = {"ok": True, "partial_ok": True, "channels": [], "errors": [], "details": []}
            with patch("backend.monitor.get_market_thermometer", return_value=green_mkt), \
                 patch("backend.monitor.fetch_realtime_quotes", return_value=q_ghost), \
                 patch("backend.monitor.dispatch_external_notification", return_value=ok_push):
                res_g = monitor.evaluate_intraday_once(force=True, now_bj=t_1445)
            self.assertEqual([a for a in res_g["new_alerts"] if a["code"] == "600999"], [])
        finally:
            shutil.rmtree(legacy_dir, ignore_errors=True)

    def test_q8_backup_redaction_secret_preservation_empty_trades_legacy_and_atomic_rollback(self):
        # Populate fake secrets & 1 real + 1 paper trade
        db.save_settings(
            {
                "ai": {"api_key": "sk-fake-local-key", "gemini_api_key": "gem-fake-local"},
                "notify": {
                    "dingtalk_webhook": "https://oapi.dingtalk.com/robot/send?access_token=FAKE_TOKEN",
                    "dingtalk_secret": "SEC_FAKE_DT",
                    "feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/FAKE_HOOK",
                    "feishu_secret": "SEC_FAKE_FS",
                    "email": {"enabled": True, "sender": "fake@qq.com", "auth_code": "FAKE_AUTH_16", "receiver": "fake@qq.com"},
                },
            }
        )
        db.create_trade({"account_type": "real", "code": "600111", "name": "实盘股", "buy_date": "2026-12-24", "buy_price": 10.0, "shares": 100})
        db.create_trade({"account_type": "paper", "code": "600222", "name": "模拟股", "buy_date": "2026-12-24", "buy_price": 10.0, "shares": 100})

        # 1) Default export MUST redact all secrets!
        bak = db.export_backup()
        self.assertTrue(bak["secrets_redacted"])
        raw_str = json.dumps(bak, ensure_ascii=False)
        for secret in ("sk-fake-local-key", "gem-fake-local", "FAKE_TOKEN", "SEC_FAKE_DT", "FAKE_HOOK", "SEC_FAKE_FS", "FAKE_AUTH_16"):
            self.assertNotIn(secret, raw_str)

        # 2) Restoring redacted backup MUST preserve existing local secrets!
        db.import_backup(bak)
        s_after = db.get_settings()
        self.assertEqual(s_after["ai"]["api_key"], "sk-fake-local-key")
        self.assertEqual(s_after["notify"]["dingtalk_secret"], "SEC_FAKE_DT")
        self.assertEqual(s_after["notify"]["email"]["auth_code"], "FAKE_AUTH_16")

        # 3) Double import is idempotent & keeps real/paper counts exact
        db.import_backup(bak)
        self.assertEqual(len(db.list_trades(account_type="real")), 1)
        self.assertEqual(len(db.list_trades(account_type="paper")), 1)

        # 4) Omitted trades preserves existing trades
        bak_no_trades = {k: v for k, v in bak.items() if k != "trades"}
        db.import_backup(bak_no_trades)
        self.assertEqual(len(db.list_trades(account_type="real")), 1)
        self.assertEqual(len(db.list_trades(account_type="paper")), 1)

        # 5) Bad payload mid-import rolls back atomically (existing trades untouched!)
        bad_bak = dict(bak)
        bad_bak["trades"] = [
            {"account_type": "real", "code": "600111", "buy_date": "2026-12-24", "buy_price": 10.0, "shares": 100},
            {"account_type": "invalid_ledger", "code": "600333", "buy_date": "2026-12-24", "buy_price": 10.0, "shares": 100},
        ]
        with self.assertRaises(ValueError):
            db.import_backup(bad_bak)
        self.assertEqual(len(db.list_trades(account_type="real")), 1)
        self.assertEqual(len(db.list_trades(account_type="paper")), 1)

        # 6) Legacy trade missing account_type MUST be rejected unless explicitly chosen!
        legacy_bak = dict(bak)
        legacy_bak["trades"] = [{"code": "600444", "name": "旧版无账户", "buy_date": "2026-12-24", "buy_price": 10.0, "shares": 100}]
        with self.assertRaises(ValueError):
            db.import_backup(legacy_bak)
        # Explicit legacy_account_type="paper" succeeds cleanly into paper!
        db.import_backup(legacy_bak, legacy_account_type="paper")
        self.assertEqual(len(db.list_trades(account_type="real")), 0)
        self.assertEqual(len(db.list_trades(account_type="paper")), 1)

        # 7) Explicit empty trades=[] clears trades AND stays empty after init_db() restart + watchlist reconciled!
        empty_bak = dict(bak)
        empty_bak["trades"] = []
        db.import_backup(empty_bak)
        db.init_db()
        self.assertEqual(len(db.list_trades(account_type="real")), 0)
        self.assertEqual(len(db.list_trades(account_type="paper")), 0)
        self.assertFalse(any(w["status"] == "holding" for w in db.list_watchlist()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
