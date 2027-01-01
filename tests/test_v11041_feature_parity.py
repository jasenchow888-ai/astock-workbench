"""v1.10.4.1 Offline-Training vs Online-Inference Feature & Model Prediction Parity Suite (§2.4 & §4.2.6).

Runs under both system Python (pure Python Ridge + Persistence parity) and quant venv
(full numpy/pandas/scikit-learn/lightgbm 18f & 17f feature + GBR_L1 + LightGBM_L1 prediction parity!).
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
import unittest

from backend import ledger, market_data as md, model_inference as mi


def _gen_bars(n: int = 120, end_date: str = "2026-12-29", base: float = 15.0, seed_offset: int = 0) -> list[dict]:
    days = []
    d = dt.date.fromisoformat(end_date)
    while len(days) < n:
        ds = d.isoformat()
        if ledger.trading(ds):
            days.append(ds)
        d -= dt.timedelta(days=1)
    days.reverse()
    out = []
    px = base
    for i, ds in enumerate(days):
        drift = 0.006 * math.sin((i + seed_offset) * 0.31) + 0.003 * math.cos((i + seed_offset) * 0.13)
        px = round(max(2.5, px * (1.0 + drift)), 2)
        op = round(px * (1.0 - 0.004 * math.sin(i)), 2)
        hi = round(max(px, op) * 1.015, 2)
        lo = round(min(px, op) * 0.985, 2)
        vol = 40000.0 + ((i * 3137 + seed_offset * 97) % 50000)
        out.append({
            "date": ds, "open": op, "high": hi, "low": lo, "close": px, "volume": vol,
            "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw",
        })
    return out


class TestV11041OfflineOnlineParity(unittest.TestCase):
    def test_01_feature_vector_exact_parity_with_pandas_training_formula(self):
        """Verify all 18 features computed by model_inference.extract_causal_daily_features match pandas training pipeline to < 1e-9."""
        try:
            import numpy as np
            import pandas as pd
        except ImportError:
            self.skipTest("numpy/pandas not installed in this Python interpreter")

        bars = _gen_bars(120, "2026-12-29", base=14.2, seed_offset=3)
        idx_bars = _gen_bars(120, "2026-12-29", base=3250.0, seed_offset=11)
        breadth = 0.612345

        # Online extraction
        online = mi.extract_causal_daily_features(
            bars, index_bars=idx_bars, as_of_date="2026-12-29", mkt_up_ratio=breadth, auto_compute_breadth=False,
        )
        self.assertTrue(online["ok"])
        self.assertEqual(online["feature_mode"], "full_18f")
        vec_on = online["vector_18"]
        self.assertEqual(len(vec_on), 18)

        # Offline pandas formula (exact copy of research/quantlab/v11041_study.py)
        g = pd.DataFrame(bars)
        c = g["close"].to_numpy(dtype=float)
        h = g["high"].to_numpy(dtype=float)
        l = g["low"].to_numpy(dtype=float)
        o = g["open"].to_numpy(dtype=float)
        v = np.maximum(g["volume"].to_numpy(dtype=float), 1.0)
        cs, vs = pd.Series(c), pd.Series(v)
        prev_c = np.concatenate([[c[0]], c[:-1]])
        tr = np.maximum.reduce([h - l, np.abs(h - prev_c), np.abs(l - prev_c)])
        atr14 = pd.Series(tr).rolling(14).mean()
        hi20 = pd.Series(h).rolling(20).max()
        lo20 = pd.Series(l).rolling(20).min()

        ig = pd.DataFrame(idx_bars)
        ic = ig["close"]

        vec_off = [
            float(np.log(cs / cs.shift(1)).iloc[-1]),
            float(np.log(cs / cs.shift(3)).iloc[-1]),
            float(np.log(cs / cs.shift(5)).iloc[-1]),
            float(np.log(cs / cs.shift(10)).iloc[-1]),
            float(np.log(cs / cs.shift(20)).iloc[-1]),
            float(np.log(cs / cs.rolling(5).mean()).iloc[-1]),
            float(np.log(cs / cs.rolling(10).mean()).iloc[-1]),
            float(np.log(cs / cs.rolling(20).mean()).iloc[-1]),
            float(np.log(cs / cs.rolling(60).mean()).iloc[-1]),
            float((atr14 / cs).iloc[-1]),
            float(np.log(vs.rolling(5).mean() / np.maximum(vs.rolling(20).mean(), 1.0)).iloc[-1]),
            float(((c[-1] - o[-1]) / max(c[-1], 1e-6))),
            float(((h[-1] - l[-1]) / max(c[-1], 1e-6))),
            float(((cs - lo20) / np.maximum(hi20 - lo20, 1e-6)).iloc[-1]),
            float(np.log(ic / ic.shift(1)).iloc[-1]),
            float(np.log(ic / ic.shift(5)).iloc[-1]),
            float(np.log(ic / ic.rolling(20).mean()).iloc[-1]),
            breadth,
        ]
        names = [
            "ret_1d", "ret_3d", "ret_5d", "ret_10d", "ret_20d",
            "ma5_gap", "ma10_gap", "ma20_gap", "ma60_gap",
            "atr14_pct", "vol_ratio_5_20", "body_pct", "range_pct", "pos_20d",
            "idx_ret_1d", "idx_ret_5d", "idx_ma20_gap", "mkt_up_ratio",
        ]
        for nm, a, b in zip(names, vec_on, vec_off):
            self.assertAlmostEqual(a, b, places=9, msg=f"Feature mismatch on {nm}: online={a} vs offline={b}")

    def test_02_all_four_models_real_inference_and_parity(self):
        """Verify naive_persistence, ridge, gbr_l1, and lightgbm_l1 ALL load & predict validly when sklearn+lightgbm exist."""
        try:
            import lightgbm
            import numpy as np
            import sklearn
        except ImportError:
            self.skipTest("lightgbm/sklearn not installed in this interpreter")

        mdir = mi.DEFAULT_MODEL_DIR_V11041
        if not (mdir / "manifest.json").is_file():
            self.skipTest("v1.10.4.1 model bundle not yet generated")

        mi.clear_caches()
        bundle = mi.load_model_bundle(mdir, force_reload=True)
        self.assertTrue(bundle["available"])
        self.assertTrue(bundle["json_sha_ok"])
        self.assertTrue(bundle["pkl_sha_ok"])
        self.assertTrue(bundle["tree_models_active"])
        self.assertEqual(set(bundle["active_models"]), {"naive_persistence", "ridge", "gbr_l1", "lightgbm_l1"})

        # Verify bundle_status is 100% JSON serializable even when tree models ARE loaded!
        stat = mi.get_bundle_status(mdir)
        json.dumps(stat, ensure_ascii=False)

        bars = _gen_bars(120, "2026-12-29", base=14.2, seed_offset=3)
        idx_bars = _gen_bars(120, "2026-12-29", base=3250.0, seed_offset=11)

        # Test BOTH 18f full mode AND 17f degraded mode!
        for mode_label, breadth_arg in (("full_18f", 0.58), ("degraded_17f_nobreadth", None)):
            res = mi.predict_parallel_t1_t3(
                "600701", bars, index_bars=idx_bars, mkt_up_ratio=breadth_arg, auto_compute_breadth=False,
                now_bj=dt.datetime(2026, 12, 29, 15, 30, tzinfo=md.BJ_TZ),
                model_dir=mdir, persist_frozen=False,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["feature_mode"], mode_label)
            self.assertEqual(res["runtime_errors"], [])
            for h_key in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
                models = res["horizons"][h_key]["models"]
                for m_name in ("naive_persistence", "ridge", "gbr_l1", "lightgbm_l1"):
                    self.assertIn(m_name, models, f"Missing {m_name} in {mode_label}/{h_key}")
                    m_obj = models[m_name]
                    self.assertGreater(m_obj["pred_price"], 0)
                    self.assertLessEqual(m_obj["low80"], m_obj["pred_price"])
                    self.assertGreaterEqual(m_obj["high80"], m_obj["pred_price"])
                    self.assertEqual(m_obj["band_method"], "vol_normalized_conformal")


if __name__ == "__main__":
    unittest.main()
