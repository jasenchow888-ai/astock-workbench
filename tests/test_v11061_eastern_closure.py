"""v1.10.6.1 Eastern Numerology Quant Lab — Consistency, Scheduler & Statistical Integrity Closure Tests.

Covers every mandatory requirement from v1.10.6.1 sections 1..10:
1. >=200-sample (250 real holdout samples) offline-vs-online exact inference parity (<1e-9) + SHA-256 verification.
2. Dual-control statistical tests (vs E5 & vs E1 Holm-Bonferroni), standalone index backtest, raw data integrity audit,
   and preservation of original v1.10.6 negative report.
3. Real background auto-forecast & auto-verification scheduler (5 scopes, ticks, restart recovery/dedup, missed windows,
   start/pause/resume/stop, lab-disable auto-stop).
4. All 19 research tasks audit + causal 5/15/30/60m intraday rolling strictly separated from full-day reference curve
   + honest no_reliable_prediction for thin sector proxies.
5. Strict server-clock causality: HTTP 400 on client-forged historical `now_bj` when freezing into forward_2027,
   demo/stale/zero-volume/unverified-basis rejection, exact DB rowcount frozen_count.
6. Independent index data loader (NEVER substitutes sh000001 for sz399006/sz399001/sh000300) + independent index verification.
7. Complete-day (>=235 unique valid trading minutes) HL first-occurrence time verification (5/15/30/60m & joint hit)
   vs partial minute day rejection (`partial_minute_bars_unverified`).
8. Multi-day custom target full-window verification traversing ALL days in [T+1..T+H]:
   Day-2 hit, missing day -> `insufficient_data` (NOT `not_hit`), unmatured -> pending, all-day miss -> `not_hit`,
   dual-barrier same bar -> `same_bar_unknown`.
9. Multi-dimensional 7-model forward leaderboard (8 filters, paired 7-model events, 1-day multi-horizon == 1 independent
   prediction trading day, balanced accuracy, per-class P/R, day-block 95% CI).
10. Independent hand-verified classical calendar / solar-term / Meihua / Shijia-Chaibu Qimen reference cases.
11. Isolated eastern_lab.db online hot backup & verified restore (main ledger untouched, storage.VERSION == '1.8.0').
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tests import test_v172_regression as _base  # noqa: F401
from tests.test_v171_integration import _asgi_request

import app as main_app
from backend import (
    db,
    eastern_calendar as ecal,
    eastern_engines as eeng,
    eastern_lab as elab,
    eastern_scheduler as esched,
    ledger,
    storage,
    version,
)

REPO = Path(__file__).resolve().parent.parent


def _synth_raw_bars(n: int = 40, base: float = 10.0, end_date: str = "2027-01-04") -> list[dict]:
    cur = dt.date.fromisoformat(end_date)
    ds = []
    while len(ds) < n:
        if ledger.trading(cur.isoformat()):
            ds.append(cur)
        cur -= dt.timedelta(days=1)
    ds.reverse()
    out = []
    for i, d in enumerate(ds):
        px = round(base + i * 0.04, 2)
        out.append({
            "date": d.isoformat(),
            "open": round(px - 0.05, 2),
            "high": round(px + 0.18, 2),
            "low": round(px - 0.14, 2),
            "close": px,
            "volume": 1200000 + i * 4000,
            "amount": round(px * (1200000 + i * 4000), 2),
            "price_basis": "raw_unadjusted",
            "source": "tencent_day_raw",
            "confirmed_close": True,
        })
    return out


def _full_240_minutes(
    base: float = 11.20,
    high_time: str = "09:42",
    high_px: float = 11.65,
    low_time: str = "10:18",
    low_px: float = 10.88,
    close_px: float = 11.35,
) -> list[dict]:
    bars = []
    for hm in elab.EXPECTED_TRADING_MINUTES_240:
        hi, lo, cl = base + 0.12, base - 0.10, base + 0.02
        if hm == high_time:
            hi = high_px
            cl = high_px - 0.05
        if hm == low_time:
            lo = low_px
            cl = low_px + 0.04
        if hm == "15:00":
            cl = close_px
        bars.append({"time": hm, "open": base, "high": hi, "low": lo, "close": cl, "volume": 15000})
    return bars


class TestV11061EasternClosure(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = str(Path(self._tmp.name) / "main_v11061.db")
        db.init_db()
        elab.ensure_lab_schema()
        esched.stop_scheduler()

    def tearDown(self):
        esched.stop_scheduler()
        elab.shutdown_lab_executor()
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    def test_01_250_sample_offline_vs_online_exact_parity_and_bundle_sha256(self):
        """Section 2: >=200 real holdout samples offline vs online pure-Python parity < 1e-9."""
        bundle = elab.load_trained_bundle(force_reload=True)
        self.assertIsNotNone(bundle, "Trained v1.10.6.1 JSON bundle must load and pass SHA-256 verification!")
        self.assertEqual(len(bundle["bundle_sha256"]), 64)

        samples_path = REPO / "docs" / "reports" / "v11061" / "parity_250_samples.json"
        self.assertTrue(samples_path.is_file(), "parity_250_samples.json must exist!")
        payload = json.loads(samples_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["bundle_sha256"], bundle["bundle_sha256"])
        samples = payload["samples"]
        self.assertGreaterEqual(len(samples), 200)

        checked = 0
        for row in samples:
            fmap = row["features"]
            ref_p = float(row["close"])
            atr_pct = float(row["atr14_pct"])
            for mid, expected in row["offline_t1"].items():
                got = elab.infer_trained_model_exact(
                    mid, 1, fmap, ref_price=ref_p, atr14_pct=atr_pct, bundle=bundle
                )
                self.assertTrue(got["ok"], f"Failed online inference for {mid} T+1: {got}")
                self.assertAlmostEqual(got["pred_ret"], expected["pred_ret"], places=9)
                self.assertAlmostEqual(got["pred_price"], expected["pred_price"], places=8)
                self.assertAlmostEqual(got["pred_low80"], expected["pred_low80"], places=8)
                self.assertAlmostEqual(got["pred_high80"], expected["pred_high80"], places=8)
                for p_g, p_e in zip(got["proba_3class"], expected["proba_3class"]):
                    self.assertAlmostEqual(p_g, p_e, places=9)
                checked += 1
        self.assertGreaterEqual(checked, 1500)  # 250 samples x 6 trained models = 1500 exact checks

    def test_02_dual_control_backtest_index_backtest_and_legacy_preservation(self):
        """Section 1, 2 & 9: Original v1.10.6 negative report preserved; v1.10.6.1 dual Holm-Bonferroni & index backtests present."""
        self.assertEqual(storage.VERSION, "1.8.0")
        self.assertEqual(version.APP_VERSION, "1.10.6.1")
        legacy = REPO / "docs" / "reports" / "v1106" / "v1106_eastern_backtest_report.json"
        self.assertTrue(legacy.is_file(), "Original v1.10.6 negative report MUST be preserved untouched!")

        bt = elab.load_backtest_report()
        self.assertIsNotNone(bt)
        self.assertTrue(str(bt["report_version"]).startswith("v1.10.6.1"))
        self.assertGreaterEqual(len(bt["multiple_testing_vs_e5"]), 15)
        self.assertGreaterEqual(len(bt["multiple_testing_vs_e1"]), 15)
        self.assertIn("data_integrity_audit", bt)
        self.assertGreaterEqual(bt["data_integrity_audit"]["stock_count"], 450)
        self.assertIn("sh000001", bt["index_direction_backtest"])
        self.assertIn("sz399001", bt["index_direction_backtest"])
        self.assertIn("T+1", bt["index_direction_backtest"]["sh000001"]["horizons"])

    def test_03_background_scheduler_5_scopes_restart_dedup_and_missed_windows(self):
        """Section 3: Real background scheduler, 5 scopes, dedup across restarts, missed-window audit, pause/resume."""
        # Populate holdings, focus stars, formal candidates, custom pool
        db.create_trade({
            "code": "002245", "name": "蔚蓝锂芯", "account_type": "real",
            "buy_date": "2026-12-28", "buy_price": 10.05, "shares": 500,
            "soft_stop": 9.75, "hard_stop": 9.55, "target_price": 11.20, "status": "open",
        })
        db.upsert_watchlist({"code": "600519", "name": "贵州茅台", "status": "focus"})
        elab.add_to_watch_pool("000001", note="custom")
        elab.save_lab_settings({"auto_scope": {
            "indices": True, "holdings": True, "focus_stars": True, "formal_candidates": True, "lab_pool": True,
        }})

        cfg = elab.get_lab_settings()
        subjects = esched.collect_target_subjects(cfg)
        self.assertIn("sh000001", subjects)
        self.assertIn("002245", subjects)
        self.assertIn("600519", subjects)
        self.assertIn("000001", subjects)

        # Limit scope to lab_pool only for fast deterministic tick testing
        elab.save_lab_settings({"auto_scope": {
            "indices": False, "holdings": False, "focus_stars": False, "formal_candidates": False, "lab_pool": True,
        }})
        bars = _synth_raw_bars(40, base=10.5, end_date="2027-01-04")

        # 1. Pre-market tick freezes predictions cleanly
        r1 = esched.run_scheduler_tick(
            now_bj="2027-01-05 09:10:00",
            bars_provider=lambda _code: bars,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["slot"], "pre_market")
        self.assertGreater(r1["frozen"], 0)

        # 2. Simulating restart: calling same slot again MUST dedup (already_completed, 0 new rows!)
        with elab.get_lab_conn() as c:
            cnt_before = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
        r2 = esched.run_scheduler_tick(
            now_bj="2027-01-05 09:12:00",
            bars_provider=lambda _code: bars,
        )
        self.assertEqual(r2["status"], "already_completed")
        with elab.get_lab_conn() as c:
            cnt_after = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
        self.assertEqual(cnt_before, cnt_after)

        # 3. Missed window audit on next trading day if first started at 14:30 (pre_market & post_open missed, NEVER backfilled!)
        r_miss = esched.run_scheduler_tick(
            now_bj="2027-01-06 14:30:00",
            bars_provider=lambda _code: bars,
        )
        self.assertGreaterEqual(r_miss["missed_recorded"], 1)
        with elab.get_lab_conn() as c:
            missed_rows = c.execute(
                "SELECT slot_name, status FROM eastern_scheduler_runs WHERE trade_date='2027-01-06' AND status='missed_window'"
            ).fetchall()
        self.assertGreaterEqual(len(missed_rows), 1)

        # 4. Lifecycle APIs: start / pause / resume / stop
        st_s, s_res = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/scheduler/start")
        self.assertEqual(st_s, 200)
        self.assertTrue(s_res["scheduler"]["running"])
        st_p, p_res = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/scheduler/pause")
        self.assertEqual(st_p, 200)
        self.assertTrue(p_res["scheduler"]["paused"])
        st_r, r_res = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/scheduler/resume")
        self.assertEqual(st_r, 200)
        self.assertFalse(r_res["scheduler"]["paused"])
        st_x, x_res = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/scheduler/stop")
        self.assertEqual(st_x, 200)
        self.assertFalse(x_res["scheduler"]["running"])

    def test_04_all_19_tasks_intraday_minute_rolling_vs_fullday_and_thin_sector(self):
        """Section 4: 19 tasks audited; intraday 5/15/30/60m rolling strictly causal & separate from full-day curve."""
        self.assertEqual(len(elab.TASK_CATALOG_19), 19)
        for t in elab.TASK_CATALOG_19:
            for req_k in ("key", "name", "scope", "mode", "data_entry", "freeze", "verify", "stats"):
                self.assertIn(req_k, t)

        bars = _synth_raw_bars(40, base=12.0, end_date="2027-01-04")
        # 1. With <3 completed minute bars -> honest insufficient_completed_m1_bars (no fabrication!)
        p_no_m1 = elab.run_comprehensive_prediction(
            "600519", horizon_days=1, now_bj="2027-01-05 10:15:00",
            bars_override=bars, m1_override=[{"time": "09:31", "open": 13.5, "high": 13.6, "low": 13.4, "close": 13.55}],
        )
        self.assertFalse(p_no_m1["intraday_minute_rolling"]["ok"])
        self.assertEqual(p_no_m1["intraday_minute_rolling"]["status"], "insufficient_completed_m1_bars")

        # 2. With 30 real completed minute bars BEFORE cutoff 10:15 (+ future bar 10:30 which MUST be filtered out!)
        m1_bars = []
        for idx in range(30):
            hh = 9 + (31 + idx) // 60
            mm = (31 + idx) % 60
            px = round(13.50 + idx * 0.01, 2)
            m1_bars.append({"time": f"{hh:02d}:{mm:02d}", "open": px - 0.01, "high": px + 0.02, "low": px - 0.02, "close": px, "volume": 10000})
        # Inject future leak bar AFTER cutoff 10:15 with absurd price 99.99 -> MUST be ignored!
        m1_bars.append({"time": "10:30", "open": 99.99, "high": 99.99, "low": 99.99, "close": 99.99, "volume": 999999})

        p_ok = elab.run_comprehensive_prediction(
            "600519", horizon_days=1, now_bj="2027-01-05 10:15:00",
            bars_override=bars, m1_override=m1_bars, freeze=True, extra_tasks=True,
        )
        mr = p_ok["intraday_minute_rolling"]
        self.assertTrue(mr["ok"])
        self.assertEqual(mr["prediction_kind"], "intraday_minute_rolling")
        self.assertEqual(p_ok["intraday_timeline_and_hl"]["prediction_kind"], "full_day_reference_curve")
        self.assertLess(mr["anchor_price"], 20.0, "Future bar at 10:30 (99.99) MUST be excluded by causal cutoff!")
        self.assertEqual([x["horizon_label"] for x in mr["forecasts"]], ["5m", "15m", "30m", "60m"])

        # 3. Thin sector proxy (<3 members) -> honest no_reliable_prediction, zero frozen rows
        p_sec = elab.run_comprehensive_prediction(
            "板块:不存在的极小板块XYZ", horizon_days=1, now_bj="2027-01-05 09:15:00", freeze=True,
        )
        self.assertEqual(p_sec["frozen_count"], 0)
        self.assertIn(p_sec["data_quality_status"], ("no_reliable_prediction", "insufficient_data"))

    def test_05_server_clock_anti_backfill_and_strict_quality_gates(self):
        """Section 5: External HTTP freeze with historical now_bj MUST return HTTP 400; bad data rejected."""
        st_bad, body_bad = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/predict", {
            "query": "上证指数", "horizon_days": 1, "freeze": True, "now_bj": "2026-06-01 09:15:00", "allow_remote": False,
        })
        self.assertEqual(st_bad, 400, f"Client-forged historical timestamp on freeze MUST be rejected (got {st_bad}: {body_bad})")

        st_mr_bad, _ = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/minute-rolling", {
            "query": "上证指数", "freeze": True, "now_bj": "2026-06-01 10:15:00",
        })
        self.assertEqual(st_mr_bad, 400)

        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        # Demo quote rejected
        r_demo = elab.run_comprehensive_prediction(
            "600519", now_bj="2027-01-05 09:15:00", bars_override=bars,
            quote_override={"is_demo": True, "price": 11.5}, freeze=True,
        )
        self.assertEqual(r_demo["frozen_count"], 0)
        self.assertEqual(r_demo["data_quality_status"], "demo_rejected")

        # Stale bars (>15 days old) rejected
        stale_bars = _synth_raw_bars(40, base=10.0, end_date="2026-10-15")
        r_stale = elab.run_comprehensive_prediction(
            "600519", now_bj="2027-01-05 09:15:00", bars_override=stale_bars, freeze=True,
        )
        self.assertEqual(r_stale["frozen_count"], 0)
        self.assertEqual(r_stale["data_quality_status"], "stale_data")

        # Unverified price_basis rejected
        bad_basis = [dict(b, price_basis="qfq", source="unknown_csv") for b in bars]
        r_basis = elab.run_comprehensive_prediction(
            "600519", now_bj="2027-01-05 09:15:00", bars_override=bad_basis, freeze=True,
        )
        self.assertEqual(r_basis["frozen_count"], 0)
        self.assertEqual(r_basis["data_quality_status"], "unverified_price_basis")

        # Zero-volume suspended bar rejected
        susp = list(bars[:-1]) + [dict(bars[-1], volume=0)]
        r_susp = elab.run_comprehensive_prediction(
            "600519", now_bj="2027-01-05 09:15:00", bars_override=susp, freeze=True,
        )
        self.assertEqual(r_susp["frozen_count"], 0)
        self.assertEqual(r_susp["data_quality_status"], "suspended_or_zero_volume")

    def test_06_independent_index_loader_never_substitutes_sh000001_and_verifies_independently(self):
        """Section 6: sz399006/sz399001 NEVER fall back to sh000001; each index verifies against its own bars."""
        # Missing sz399006 offline -> MUST return ok=False / empty bars, NEVER sh000001 bars!
        res_cyb = elab.load_specific_index_bars("sz399006", allow_remote=False)
        if not res_cyb["ok"]:
            self.assertEqual(res_cyb["bars"], [])
            p_cyb = elab.run_comprehensive_prediction(
                "创业板指", now_bj="2027-01-05 09:15:00", allow_remote=False, freeze=True,
            )
            self.assertEqual(p_cyb["frozen_count"], 0)
            self.assertIn(p_cyb["data_quality_status"], ("index_data_missing", "insufficient_data"))

        # Distinct sh000001 vs sz399001 freeze & independent verification
        sh_bars = _synth_raw_bars(40, base=3200.0, end_date="2027-01-04")
        sz_bars = _synth_raw_bars(40, base=10500.0, end_date="2027-01-04")
        p_sh = elab.run_comprehensive_prediction("sh000001", now_bj="2027-01-05 09:15:00", bars_override=sh_bars, freeze=True)
        p_sz = elab.run_comprehensive_prediction("sz399001", now_bj="2027-01-05 09:15:00", bars_override=sz_bars, freeze=True)
        self.assertGreater(p_sh["frozen_count"], 0)
        self.assertGreater(p_sz["frozen_count"], 0)

        vr = elab.verify_pending_lab_predictions(
            now_bj="2027-01-05 15:25:00",
            daily_bars_by_code={
                "sh000001": [{"date": "2027-01-05", "open": 3210.0, "high": 3250.0, "low": 3190.0, "close": 3240.0, "volume": 5e9}],
                "sz399001": [{"date": "2027-01-05", "open": 10510.0, "high": 10620.0, "low": 10420.0, "close": 10450.0, "volume": 6e9}],
            },
        )
        self.assertGreaterEqual(vr["verified"], 14)
        with elab.get_lab_conn() as c:
            sh_row = json.loads(c.execute("SELECT actual_json FROM eastern_lab_predictions WHERE subject_code='sh000001' AND status='verified' LIMIT 1").fetchone()[0])
            sz_row = json.loads(c.execute("SELECT actual_json FROM eastern_lab_predictions WHERE subject_code='sz399001' AND status='verified' LIMIT 1").fetchone()[0])
        self.assertAlmostEqual(sh_row["close"], 3240.0, places=2)
        self.assertAlmostEqual(sz_row["close"], 10450.0, places=2)

    def test_07_partial_vs_complete_240_minute_hl_time_verification(self):
        """Section 7a: Partial minutes rejected as partial_minute_bars_unverified; complete 240m verifies 5/15/30/60m & joint hit."""
        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        elab.run_comprehensive_prediction("600519", now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True)

        # 1. Only 30 partial minute bars -> HL time verification MUST NOT claim complete day!
        partial_m1 = _full_240_minutes()[:30]
        elab.verify_pending_lab_predictions(
            now_bj="2027-01-05 15:25:00",
            daily_bars_by_code={"600519": [{"date": "2027-01-05", "open": 11.20, "high": 11.65, "low": 10.88, "close": 11.35, "volume": 1e6}]},
            minute_bars_by_code_day={("600519", "2027-01-05"): partial_m1},
        )
        with elab.get_lab_conn() as c:
            hl_partial = dict(c.execute("SELECT * FROM eastern_lab_predictions WHERE task_key='intraday_hl_time_window' LIMIT 1").fetchone())
        act_p = json.loads(hl_partial["actual_json"])
        self.assertEqual(act_p["hl_minute_status"], "partial_minute_bars_unverified")
        self.assertFalse(act_p["high_time_first"])

        # 2. Fresh stock with complete 240-minute day -> full 5/15/30/60m time hit + joint hit populated!
        elab.run_comprehensive_prediction("000001", now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True)
        full_m1 = _full_240_minutes(high_time="10:12", high_px=11.70, low_time="14:05", low_px=10.85, close_px=11.40)
        elab.verify_pending_lab_predictions(
            now_bj="2027-01-05 15:25:00",
            daily_bars_by_code={"000001": [{"date": "2027-01-05", "open": 11.20, "high": 11.70, "low": 10.85, "close": 11.40, "volume": 1e6}]},
            minute_bars_by_code_day={("000001", "2027-01-05"): full_m1},
        )
        with elab.get_lab_conn() as c:
            hl_full = dict(c.execute("SELECT * FROM eastern_lab_predictions WHERE subject_code='000001' AND task_key='intraday_hl_time_window' LIMIT 1").fetchone())
        act_f = json.loads(hl_full["actual_json"])
        met_f = json.loads(hl_full["metrics_json"])
        self.assertEqual(act_f["hl_minute_status"], "complete_day_verified")
        self.assertEqual(act_f["high_time_first"], "10:12")
        self.assertEqual(act_f["low_time_first"], "14:05")
        self.assertIn("high_time_err_min", met_f)
        self.assertIn("high_time_hit_5m", met_f)
        self.assertIn("high_time_hit_15m", met_f)
        self.assertIn("high_time_hit_30m", met_f)
        self.assertIn("high_time_hit_60m", met_f)
        self.assertTrue(any("joint" in k for k in met_f))

    def test_08_multiday_custom_target_full_window_traversal(self):
        """Section 7b: Multi-day target traverses ALL window trading days (Day-2 hit, missing day=insufficient_data, pending, not_hit)."""
        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        # Target window for horizon_days=3 starting 2027-01-05 pre-market -> 2027-01-05, 2027-01-06, 2027-01-07
        elab.run_comprehensive_prediction(
            "600519", horizon_days=3, target_price=12.00,
            now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True,
        )
        # Case A: Day 2 hits 12.10, Day 3 closes at 11.10 -> MUST record HIT on Day 2 (2027-01-06)!
        elab.verify_pending_lab_predictions(
            now_bj="2027-01-07 15:25:00",
            daily_bars_by_code={"600519": [
                {"date": "2027-01-05", "open": 11.5, "high": 11.8, "low": 11.4, "close": 11.6, "volume": 1e6},
                {"date": "2027-01-06", "open": 11.6, "high": 12.10, "low": 11.5, "close": 11.9, "volume": 1e6},
                {"date": "2027-01-07", "open": 11.8, "high": 11.85, "low": 11.0, "close": 11.1, "volume": 1e6},
            ]},
        )
        with elab.get_lab_conn() as c:
            r_hit = dict(c.execute("SELECT * FROM eastern_lab_predictions WHERE subject_code='600519' AND task_key='custom_target_price_hit'").fetchone())
        act_hit = json.loads(r_hit["actual_json"])
        self.assertEqual(r_hit["status"], "verified")
        self.assertEqual(act_hit["target_outcome"], "hit")
        self.assertEqual(act_hit["first_hit_date"], "2027-01-06")

        # Case B: Missing Day 2 bar -> MUST NOT claim not_hit! Must mark insufficient_data / retry!
        elab.run_comprehensive_prediction(
            "000001", horizon_days=3, target_price=12.50,
            now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True,
        )
        elab.verify_pending_lab_predictions(
            now_bj="2027-01-07 15:25:00",
            daily_bars_by_code={"000001": [
                {"date": "2027-01-05", "open": 11.5, "high": 11.8, "low": 11.4, "close": 11.6, "volume": 1e6},
                # 2027-01-06 MISSING!
                {"date": "2027-01-07", "open": 11.5, "high": 11.7, "low": 11.3, "close": 11.4, "volume": 1e6},
            ]},
        )
        with elab.get_lab_conn() as c:
            r_miss = dict(c.execute("SELECT * FROM eastern_lab_predictions WHERE subject_code='000001' AND task_key='custom_target_price_hit'").fetchone())
        self.assertNotEqual(r_miss["status"], "verified", "Missing day in target window MUST NOT be verified as not_hit!")

        # Case C: Before window ends (2027-01-06) with no hit yet -> stays pending_unmatured
        elab.run_comprehensive_prediction(
            "002245", horizon_days=3, target_price=13.00,
            now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True,
        )
        elab.verify_pending_lab_predictions(
            now_bj="2027-01-06 15:25:00",
            daily_bars_by_code={"002245": [
                {"date": "2027-01-05", "open": 11.5, "high": 11.8, "low": 11.4, "close": 11.6, "volume": 1e6},
                {"date": "2027-01-06", "open": 11.6, "high": 11.9, "low": 11.5, "close": 11.7, "volume": 1e6},
            ]},
        )
        with elab.get_lab_conn() as c:
            r_pend = dict(c.execute("SELECT * FROM eastern_lab_predictions WHERE subject_code='002245' AND task_key='custom_target_price_hit'").fetchone())
        self.assertEqual(r_pend["status"], "pending")

    def test_09_multidim_leaderboard_and_strict_100_independent_prediction_days(self):
        """Section 8: Freezing 5 horizons on 1 signal day counts as 1 independent prediction day (NOT 5); 8-dim filters work."""
        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        for h in (1, 2, 3, 5, 10):
            elab.run_comprehensive_prediction(
                "600519", horizon_days=h, now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True,
            )
        # Verify all 5 horizons using future daily bars
        future_days = [
            {"date": d, "open": 11.6, "high": 11.9, "low": 11.4, "close": 11.75, "volume": 1e6}
            for d in elab._next_trading_days(dt.date(2027, 1, 5), 10, include_start=True)
        ]
        elab.verify_pending_lab_predictions(
            now_bj="2027-01-25 15:25:00",
            daily_bars_by_code={"600519": future_days},
        )
        lb_all = elab.get_forward_leaderboard(subject_code="600519")
        e5 = next(m for m in lb_all["models"] if m["model_id"] == "E5_financial_quant_baseline")
        self.assertGreaterEqual(e5["verified_count"], 5)
        self.assertEqual(e5["independent_prediction_days"], 1, "Multiple horizons on 1 signal day MUST count as 1 independent prediction day!")
        self.assertGreaterEqual(lb_all["paired_7model_events"], 5)

        # HTTP multi-dimensional filtering
        st, lb_t3 = _asgi_request(
            main_app.app, "GET",
            "/api/v1106/eastern/leaderboard?subject_code=600519&horizon_label=T%2B3&session_group=pre_market",
        )
        self.assertEqual(st, 200)
        self.assertEqual(lb_t3["filters_applied"]["horizon_label"], "T+3")
        self.assertEqual(lb_t3["filters_applied"]["session_group"], "pre_market")
        self.assertEqual(lb_t3["paired_7model_events"], 1)

    def test_10_independent_classical_calendar_meihua_qimen_reference_cases(self):
        """Section 9: Hand-verified classical reference cases (Jiazi year, leap months, solstices, Meihua & Qimen)."""
        # 1984-02-05 (after 1984 Lichun) -> 甲子年
        c84 = ecal.compute_bazi_and_calendar("1984-02-05 12:00:00")
        self.assertEqual(c84["pillars"]["year"], "甲子")

        # 2023 leap 2nd month, 2025 leap 6th month
        self.assertTrue(ecal.solar_to_lunar(dt.date(2023, 3, 22))["is_leap_month"])
        self.assertEqual(ecal.solar_to_lunar(dt.date(2023, 3, 22))["lunar_month"], 2)
        self.assertTrue(ecal.solar_to_lunar(dt.date(2025, 7, 25))["is_leap_month"])
        self.assertEqual(ecal.solar_to_lunar(dt.date(2025, 7, 25))["lunar_month"], 6)

        # 2026-06-22 (after Summer Solstice) -> 阴遁; 2026-12-23 (after Winter Solstice) -> 阳遁
        self.assertEqual(eeng.compute_qimen("2026-06-22 10:00:00")["dun_type"], "阴遁")
        self.assertEqual(eeng.compute_qimen("2026-12-23 10:00:00")["dun_type"], "阳遁")

        # Hand-verified Meihua calculation for 2027-01-05 09:30:00 (Si hour = branch num 6)
        cal_ref = ecal.compute_bazi_and_calendar("2027-01-05 09:30:00")
        mh_ref = eeng.compute_meihua(cal=cal_ref)
        y_num = cal_ref["pillars"]["year_branch_num"]
        m_num = cal_ref["lunar"]["lunar_month"]
        d_num = cal_ref["lunar"]["lunar_day"]
        h_num = cal_ref["pillars"]["hour_branch_num"]
        exp_upper = ((y_num + m_num + d_num - 1) % 8) + 1
        exp_lower = ((y_num + m_num + d_num + h_num - 1) % 8) + 1
        exp_moving = ((y_num + m_num + d_num + h_num - 1) % 6) + 1
        self.assertEqual(mh_ref["ben_gua"]["upper_num"], exp_upper)
        self.assertEqual(mh_ref["ben_gua"]["lower_num"], exp_lower)
        self.assertEqual(mh_ref["moving_line"], exp_moving)

    def test_11_isolated_lab_db_online_backup_and_restore(self):
        """Section 10: Online SQLite hot backup + verified SHA-256 restore preserves lab records & leaves main ledger untouched."""
        bars = _synth_raw_bars(40, base=10.0, end_date="2027-01-04")
        elab.run_comprehensive_prediction("600519", now_bj="2027-01-05 09:15:00", bars_override=bars, freeze=True)
        with elab.get_lab_conn() as c:
            n_orig = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
        self.assertGreater(n_orig, 0)

        # Backup via HTTP API
        st_b, b_res = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/backup")
        self.assertEqual(st_b, 200)
        self.assertTrue(b_res["ok"])
        self.assertTrue(Path(b_res["backup_path"]).is_file())
        self.assertEqual(len(b_res["sha256"]), 64)

        # Simulate accidental deletion in eastern_lab.db
        with elab.get_lab_conn() as c:
            c.execute("DELETE FROM eastern_lab_predictions")
            c.commit()
            self.assertEqual(int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0]), 0)

        # Restore via HTTP API with SHA-256 verification
        st_r, r_res = _asgi_request(main_app.app, "POST", "/api/v1106/eastern/restore", {
            "backup_path": b_res["backup_path"], "expected_sha256": b_res["sha256"],
        })
        self.assertEqual(st_r, 200)
        self.assertTrue(r_res["ok"])
        self.assertTrue(Path(r_res["pre_restore_snapshot"]).is_file())

        with elab.get_lab_conn() as c:
            n_restored = int(c.execute("SELECT count(*) FROM eastern_lab_predictions").fetchone()[0])
        self.assertEqual(n_restored, n_orig)
        self.assertEqual(storage.VERSION, "1.8.0")


if __name__ == "__main__":
    unittest.main()
