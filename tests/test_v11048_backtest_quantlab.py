"""v1.10.4.8 Quantlab Backtest Math Tests (requires pandas/numpy/duckdb in .quant_venv or venv_quantlab).

Verifies:
  1. Real T+3 limit-down carryover rolls forward to T+4 fillable day (never fakes T+3 close!).
  2. All-locked / unobserved T+3..T+10 marks unsettled_exit_count=1 (never fakes T+3 close!).
  3. High-priced stocks exceeding 10,000-yuan equal-capital or 150-yuan equal-risk budget
     are rejected via untradable_budget_n (NEVER forced to 100 shares!).
  4. Same-day paired difference test correctly distinguishes significant edge vs zero-mean noise.
  5. Period-appropriate stamp duty (0.10% before 2023-08-28 vs 0.05% on/after 2023-08-28).
  6. Unified 3-class flat threshold (+/-0.30%) treats actual and predicted symmetrically.
"""

import unittest

try:
    import numpy as np
    import pandas as pd
    import duckdb  # noqa: F401
    _HAS_QUANT = True
except ImportError:
    _HAS_QUANT = False


@unittest.skipUnless(_HAS_QUANT, "requires pandas/numpy/duckdb quant environment")
class TestV11048BacktestQuantlab(unittest.TestCase):
    def test_limit_down_carryover_unsettled_and_budget_rejection(self):
        from scripts import run_v11048_calendar_strict_study as s48

        row_carry = {
            "trade_date": "2026-06-01",
            "close": 10.0,
            "t1_open": 10.0,
            "t1_close": 10.0,
            "t2_high": 10.1,
            "t2_low": 9.8,
            "t2_close": 10.0,
            "t3_prev_close": 10.0,
            "t3_high": 9.00,  # locked limit-down!
            "t3_low": 9.00,
            "t3_close": 9.00,
            "t3_date": "2026-06-04",
            "t4_prev_close": 9.00,
            "t4_high": 9.30,  # fillable!
            "t4_close": 9.20,
            "t4_date": "2026-06-05",
        }
        row_unsettled = dict(row_carry, trade_date="2026-06-02", t4_high=8.10, t4_close=8.10)
        for k in range(5, 11):
            row_carry[f"t{k}_prev_close"] = 9.0
            row_carry[f"t{k}_high"] = 9.5
            row_carry[f"t{k}_close"] = 9.5
            row_carry[f"t{k}_date"] = f"2026-06-{k+2:02d}"
            row_unsettled[f"t{k}_prev_close"] = 10.0
            row_unsettled[f"t{k}_high"] = 9.00
            row_unsettled[f"t{k}_close"] = 9.00
            row_unsettled[f"t{k}_date"] = f"2026-06-{k+2:02d}"

        st200, _ = s48._simulate_sizing_regime(pd.DataFrame([row_carry, row_unsettled]), sizing_mode="200_shares")
        self.assertEqual(st200["filled_trades"], 1)
        self.assertEqual(st200["limit_down_carry_events"], 1)
        self.assertEqual(st200["unsettled_exit_count"], 1)
        # Exit at 9.20 vs buy 10.00 -> ~ -8.7% (NOT -10.7% from fake T+3 close 9.00!)
        self.assertGreater(st200["t3_mean_net_pct"], -9.5)
        self.assertLess(st200["t3_mean_net_pct"], -8.0)

        # Expensive stock (120 yuan) MUST be rejected under both 10k equal-capital and 150-yuan equal-risk!
        row_exp = dict(row_carry, t1_open=120.0, t3_prev_close=120.0, t3_high=122.0, t3_close=121.0)
        st_cap, _ = s48._simulate_sizing_regime(pd.DataFrame([row_exp]), sizing_mode="equal_capital_10k")
        st_rsk, _ = s48._simulate_sizing_regime(pd.DataFrame([row_exp]), sizing_mode="equal_risk_150")
        self.assertEqual(st_cap["filled_trades"], 0)
        self.assertEqual(st_cap["untradable_budget_n"], 1)
        self.assertEqual(st_rsk["filled_trades"], 0)
        self.assertEqual(st_rsk["untradable_budget_n"], 1)

    def test_paired_diff_period_stamp_duty_and_symmetric_3class(self):
        from scripts import run_v11048_calendar_strict_study as s48

        day_a = {f"2026-06-{d:02d}": [1.5] for d in range(1, 21)}
        day_b = {f"2026-06-{d:02d}": [0.5] for d in range(1, 21)}
        pt_sig = s48._same_day_paired_diff_test(day_a, day_b)
        self.assertEqual(pt_sig["matched_days"], 20)
        self.assertAlmostEqual(pt_sig["mean_diff_pct"], 1.0, places=3)
        self.assertTrue(pt_sig["significant_95ci"])
        self.assertLess(pt_sig["perm_p_value"], 0.01)

        day_noise_a = {f"2026-06-{d:02d}": [1.0 if d % 2 == 0 else -1.0] for d in range(1, 21)}
        day_noise_b = {f"2026-06-{d:02d}": [0.0] for d in range(1, 21)}
        pt_ns = s48._same_day_paired_diff_test(day_noise_a, day_noise_b)
        self.assertFalse(pt_ns["significant_95ci"])

        # Stamp duty regime change: 2023-08-25 (0.10%) vs 2023-08-28 (0.05%)
        fee_old = s48._exact_roundtrip_fee(20.0, 20.0, 1000, "2023-08-25")
        fee_new = s48._exact_roundtrip_fee(20.0, 20.0, 1000, "2023-08-28")
        self.assertAlmostEqual(fee_old - fee_new, 20.0 * 1000 * 0.0005, places=4)

        # Symmetric +/-0.30% 3-class threshold for BOTH actual and predicted
        m3 = s48._compute_3class_metrics(np.array([-0.5, 0.2, 0.5]), np.array([-0.4, -0.2, 0.4]))
        self.assertEqual(m3["overall_accuracy_pct"], 100.0)
        self.assertEqual(m3["balanced_accuracy_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
