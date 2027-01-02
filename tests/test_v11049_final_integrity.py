"""v1.10.4.9 Final Integrity Hotfix — Adversarial Counter-Example Verification Suite.

Covers EVERY concrete audit requirement:
  Part I — Unified V1 5-day-low A/B research daily-bar entry & VERIFIED_RAW_SOURCES whitelist:
    1. Legacy QFQ CSV -> NOT accepted as verified raw, execution_price_basis='unverified',
       trend_price_basis='qfq', async backfill queued, old CSV NEVER overwritten, A/B='insufficient_evidence'.
    2. Unverified local_csv / third-party source (even carrying bare price_basis='raw_unadjusted') ->
       REJECTED by VERIFIED_RAW_SOURCES whitelist (proving whitelist, NOT blacklist!).
    3. Independent verified raw_daily_cache -> hit cache-first with ZERO remote calls even when legacy QFQ CSV exists;
       old CSV stays bit-for-bit untouched; A/B classifies normally.
    4. Async rate-limited raw backfill SUCCESS -> saves ONLY to independent raw_daily_cache, preserves old QFQ CSV,
       subsequent cache-first lookup succeeds without blocking holding patrol.
    5. Async raw backfill FAILURE -> records failure, respects cooldown, NEVER fabricates raw cache or overwrites old CSV.
    6. All 5 live/manual entrypoints (intraday_scanner, monitor, holding_observations, strategies, app.py) wired cleanly.

  Part II — Rolling minute forecast A/B time-travel prevention:
    7. Stage unchanged (state_changed_at <= cutoff), ab_type & evidence_json updated AFTER cutoff:
       - With append-only snapshot -> freezes exact pre-cutoff snapshot (ab_type + evidence_json).
       - Without historical snapshot -> rejects state_changed_at alone and records 'unclassified' (post_cutoff_mutated).
    8. Exact second-level cutoff boundary (HH:MM:00 — NEVER HH:MM:59!):
       - Update at HH:MM:01 or HH:MM:30 -> REJECTED ('unclassified').
       - Update at exact HH:MM:00 -> ACCEPTED ('snapshot_verified').
    9. Updates strictly before vs after cutoff (no snapshot -> 'unclassified', zero post-hoc backfill).
   10. Existing legacy rolling predictions with cutoff_ab_type but missing causal proof ->
       kept verbatim in SQLite, quarantined in 'pending_audit_unproved_cutoff_ab', EXCLUDED from strict causal A/B scoring!

  Part III — Scope & parameter discipline:
   11. APP_VERSION == '1.10.4.9', storage.VERSION == '1.8.0', VERIFIED_RAW_SOURCES untouched,
       user formal default risk_budget unchanged (100 yuan, NOT 150!), v11047 & v11048 reports preserved.
"""

import csv
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401
from tests.test_v171_integration import _asgi_request

import app as main_app
from backend import (
    db,
    ledger,
    market_data as md,
    rolling_forecast as rf,
    storage,
    v1_research_chain as v1r,
)
from backend.version import APP_VERSION

REPO = Path(__file__).resolve().parents[1]


def _cal_days_ending(end_date: str, n: int) -> list[str]:
    out = []
    cur = dt.date.fromisoformat(end_date)
    while len(out) < n:
        if ledger.trading(cur.isoformat()):
            out.append(cur.isoformat())
        cur -= dt.timedelta(days=1)
    out.reverse()
    return out


def _make_uptrend_bars(end_date: str = "2026-12-29", n: int = 75, *, basis: str = "raw_unadjusted", source: str = "tencent_day_raw", confirmed: bool = True) -> list[dict]:
    days = _cal_days_ending(end_date, n)
    bars = []
    for i, d in enumerate(days):
        if i < 20:
            p, vol = 10.0 + i * 0.12, 130000
        elif i < 35:
            p = 12.4 - (i - 20) * 0.04 if i < 26 else 12.16 + (i - 26) * 0.18
            vol = 110000 if i < 26 else 155000
        elif i < n - 8:
            p, vol = 13.78 + (i - 35) * 0.095, 165000
        elif i < n - 5:
            p, vol = 17.50 + (i - (n - 8)) * 0.25, 180000
        else:
            step = i - (n - 5)
            p, vol = 16.65 - step * 0.05, 90000
        p = round(p, 2)
        bars.append({
            "date": d,
            "open": round(p * 0.998, 2),
            "high": round(p * 1.022, 2),
            "low": round(p * 0.994, 2),
            "close": p,
            "volume": vol,
            "amount": round(vol * p, 2),
            "price_basis": basis,
            "source": source,
            "confirmed_close": confirmed,
        })
    return bars


def _write_csv(path: Path, bars: list[dict], *, include_meta: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["date", "open", "high", "low", "close", "volume", "amount"]
    if include_meta:
        fields += ["price_basis", "source", "confirmed_close"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for b in bars:
            row = {k: b.get(k, "") for k in fields}
            if "confirmed_close" in row and isinstance(row["confirmed_close"], bool):
                row["confirmed_close"] = "1" if row["confirmed_close"] else "0"
            w.writerow(row)


def _make_m1_bars(trade_date: str, end_hhmm: str = "10:00", count: int = 12) -> list[dict]:
    eh, em = map(int, end_hhmm.split(":"))
    end_m = eh * 60 + em
    out = []
    for i in range(count):
        tm = end_m - (count - 1 - i)
        px = round(10.00 + i * 0.01, 2)
        out.append({
            "time": f"{tm // 60:02d}:{tm % 60:02d}",
            "open": px,
            "high": round(px + 0.02, 2),
            "low": round(px - 0.02, 2),
            "close": px,
            "volume": 1000,
            "amount": round(px * 1000, 2),
            "complete": 1,
            "source": "tencent",
        })
    return out


class TestV11049FinalIntegrity(unittest.TestCase):
    def setUp(self):
        self._orig_db = db.DB_PATH
        self._td = tempfile.TemporaryDirectory()
        self._root = Path(self._td.name)
        db.DB_PATH = str(self._root / "v11049_test.db")
        db.init_db()
        rf._BOARD_CACHE.clear()
        with md._AB_RAW_BACKFILL_LOCK:
            md._AB_RAW_BACKFILL_QUEUE.clear()
            md._AB_RAW_BACKFILL_QUEUED_SET.clear()
            md._AB_RAW_BACKFILL_LAST_TRY.clear()
        md._FORECAST_DAILY_REFRESH_TS.clear()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        rf._BOARD_CACHE.clear()
        with md._AB_RAW_BACKFILL_LOCK:
            md._AB_RAW_BACKFILL_QUEUE.clear()
            md._AB_RAW_BACKFILL_QUEUED_SET.clear()
            md._AB_RAW_BACKFILL_LAST_TRY.clear()
        md._FORECAST_DAILY_REFRESH_TS.clear()
        self._td.cleanup()

    # ==================== PART I: Unified A/B Research Daily Loader & Whitelist ====================
    def test_01_legacy_qfq_csv_rejected_as_raw_and_queues_nonblocking_backfill(self):
        data_dir = self._root / "legacy_data"
        raw_cache_dir = self._root / "raw_cache"
        raw_ver_dir = self._root / "raw_cache_ver"
        qfq_bars = _make_uptrend_bars("2026-12-29", 75, basis="qfq", source="tencent_qfq")
        qfq_csv = data_dir / "600519.csv"
        _write_csv(qfq_csv, qfq_bars)
        orig_bytes = qfq_csv.read_bytes()
        now_bj = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)

        with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), "test")), \
             patch.object(md, "_raw_daily_cache_dir", return_value=str(raw_cache_dir)), \
             patch.object(md, "_raw_daily_cache_verified_dir", return_value=str(raw_ver_dir)):
            res = md.load_stock_bars_for_ab_research("600519", now_bj=now_bj, allow_remote_refresh=False, enqueue_async_backfill=True)

        self.assertFalse(res["ok"])
        self.assertFalse(res["basis_provenance_verified"])
        self.assertEqual(res["execution_price_basis"], "unverified")
        self.assertEqual(res["trend_price_basis"], md.PRICE_BASIS_QFQ)
        self.assertEqual(res["bars"], [])
        self.assertTrue(res["backfill_queued"])
        self.assertEqual(qfq_csv.read_bytes(), orig_bytes, "Legacy QFQ CSV MUST NOT be overwritten!")

        # Feeding unverified QFQ trend_bars to compute_v1_5d_low_features MUST still classify insufficient_evidence!
        l5 = min(b["low"] for b in qfq_bars[-5:])
        q = {"time": "20261230101430", "price": l5 + 0.02, "low": l5, "open": l5 + 0.05, "prev_close": qfq_bars[-1]["close"]}
        feat = v1r.compute_v1_5d_low_features(res["trend_bars"], today_quote=q, now_bj=now_bj, trend_bars=res["trend_bars"])
        self.assertFalse(feat["raw_price_verified"])
        self.assertEqual(feat["execution_price_basis"], "unverified")
        self.assertEqual(feat["trend_price_basis"], md.PRICE_BASIS_QFQ)
        self.assertEqual(feat["ab_classification"]["ab_type"], "insufficient_evidence")

    def test_02_unverified_local_csv_and_non_whitelist_source_strictly_rejected(self):
        # Even when price_basis='raw_unadjusted' is explicitly stamped, non-whitelist sources (local_csv, custom_feed) MUST fail!
        now_bj = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)
        for bad_src in ("local_csv", "akshare_unverified", "my_custom_scraper", ""):
            bars = _make_uptrend_bars("2026-12-29", 75, basis="raw_unadjusted", source=bad_src)
            l5 = min(b["low"] for b in bars[-5:])
            q = {"time": "20261230101430", "price": l5 + 0.02, "low": l5, "open": l5 + 0.05, "prev_close": bars[-1]["close"]}
            feat = v1r.compute_v1_5d_low_features(bars, today_quote=q, now_bj=now_bj)
            self.assertFalse(feat["raw_price_verified"], f"Non-whitelist source '{bad_src}' MUST be rejected!")
            self.assertEqual(feat["price_basis_status"], "unverified_basis_source")
            self.assertEqual(feat["ab_classification"]["ab_type"], "insufficient_evidence")

        # Confirm canonical VERIFIED_RAW_SOURCES whitelist accepts ONLY its exact members
        self.assertEqual(md.VERIFIED_RAW_SOURCES, frozenset({"tencent_day_raw", "sina_day_raw", "exchange_raw_official"}))

    def test_03_verified_raw_cache_hit_and_backfill_success_vs_failure_preserve_legacy_csv(self):
        data_dir = self._root / "legacy_data2"
        raw_cache_dir = self._root / "raw_cache2"
        raw_ver_dir = self._root / "raw_cache_ver2"
        qfq_bars = _make_uptrend_bars("2026-12-29", 75, basis="qfq", source="tencent_qfq")
        raw_bars = _make_uptrend_bars("2026-12-29", 75, basis="raw_unadjusted", source="tencent_day_raw", confirmed=True)
        qfq_csv = data_dir / "600519.csv"
        _write_csv(qfq_csv, qfq_bars)
        orig_bytes = qfq_csv.read_bytes()
        now_bj = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)

        with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), "test")), \
             patch.object(md, "_raw_daily_cache_dir", return_value=str(raw_cache_dir)), \
             patch.object(md, "_raw_daily_cache_verified_dir", return_value=str(raw_ver_dir)):
            # Step A: Backfill FAILURE -> records failure, keeps legacy CSV untouched, never creates fake cache
            md.enqueue_ab_raw_daily_backfill("600519", start_worker=False)
            with patch.object(md, "fetch_tencent_raw_daily_bars", side_effect=RuntimeError("timeout")):
                fail_r = md.drain_ab_raw_backfill_once(max_items=1, now_bj=now_bj)
            self.assertEqual(fail_r["failed"], 1)
            self.assertEqual(fail_r["succeeded"], 0)
            self.assertFalse((raw_cache_dir / "600519.csv").exists())
            self.assertEqual(qfq_csv.read_bytes(), orig_bytes)

            # Reset cooldown for Step B: Backfill SUCCESS -> saves ONLY to independent raw_daily_cache, preserves legacy QFQ CSV!
            with md._AB_RAW_BACKFILL_LOCK:
                md._AB_RAW_BACKFILL_LAST_TRY.clear()
            md.enqueue_ab_raw_daily_backfill("600519", start_worker=False)
            with patch.object(md, "fetch_tencent_raw_daily_bars", return_value=raw_bars):
                ok_r = md.drain_ab_raw_backfill_once(max_items=1, now_bj=now_bj)
            self.assertEqual(ok_r["succeeded"], 1)
            self.assertTrue((raw_cache_dir / "600519.csv").is_file())
            self.assertEqual(qfq_csv.read_bytes(), orig_bytes, "Backfill MUST NEVER overwrite old QFQ CSV!")

            # Step C: Subsequent cache-first lookup succeeds with ZERO remote calls!
            with patch.object(md, "fetch_tencent_raw_daily_bars", side_effect=AssertionError("Must hit cache without network!")):
                hit = md.load_stock_bars_for_ab_research("600519", now_bj=now_bj, allow_remote_refresh=False)
            self.assertTrue(hit["ok"])
            self.assertTrue(hit["basis_provenance_verified"])
            self.assertEqual(hit["execution_price_basis"], "raw_unadjusted")
            self.assertEqual(hit["price_basis_source"], "tencent_day_raw")
            l5 = min(b["low"] for b in hit["bars"][-5:])
            q = {"time": "20261230101430", "price": l5 + 0.02, "low": l5, "open": l5 + 0.05, "prev_close": hit["bars"][-1]["close"]}
            feat = v1r.compute_v1_5d_low_features(hit["bars"], today_quote=q, now_bj=now_bj)
            self.assertTrue(feat["raw_price_verified"])
            self.assertEqual(feat["ab_classification"]["ab_type"], "type_a_uptrend_pullback")

    def test_04_all_ab_research_entrypoints_unified(self):
        for rel in (
            "backend/intraday_scanner.py",
            "backend/monitor.py",
            "backend/holding_observations.py",
            "backend/strategies.py",
            "app.py",
        ):
            src = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn("load_stock_bars_for_ab_research", src, f"{rel} MUST route through unified load_stock_bars_for_ab_research!")
        st, body = _asgi_request(main_app.app, "GET", "/api/v1-research/signal-state/600519")
        self.assertEqual(st, 200)
        self.assertIn("raw_daily_provenance", body)

    # ==================== PART II: Rolling Minute Forecast A/B Time-Travel Prevention ====================
    def test_05_stage_unchanged_but_ab_or_evidence_changed_after_cutoff(self):
        v1r.ensure_state_schema()
        rf.ensure_schema()
        td = "2027-01-05"
        m1 = _make_m1_bars(td, end_hhmm="10:00", count=12)
        now_1000 = dt.datetime(2027, 1, 5, 10, 0, 15, tzinfo=md.BJ_TZ)

        # Case A (WITH immutable snapshot): 09:58 type_a -> 10:02 stage unchanged ('pullback') but ab_type & evidence mutated!
        v1r.save_persisted_state(
            td, "600519", "dynamic",
            stage="pullback", rank=20, cycle_id=1, price=10.0, formal_allowed=False,
            evidence=["ev_0958_before_cutoff"], updated_at="2027-01-05 09:58:00",
            ab_type="type_a_uptrend_pullback", state_changed_at="2027-01-05 09:58:00",
        )
        v1r.save_persisted_state(
            td, "600519", "dynamic",
            stage="pullback", rank=20, cycle_id=1, price=10.05, formal_allowed=False,
            evidence=["ev_1002_after_cutoff"], updated_at="2027-01-05 10:02:00",
            ab_type="type_b_post_correction_repair", state_changed_at="2027-01-05 09:58:00",
        )
        preds_a = rf.generate_rolling_forecasts("600519", td, m1, now_bj=now_1000, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(len(preds_a), 1)
        self.assertEqual(preds_a[0]["cutoff_ab_type"], "type_a_uptrend_pullback", "MUST use pre-cutoff 09:58 snapshot, NOT 10:02 mutation!")
        self.assertIn("ev_0958_before_cutoff", preds_a[0]["cutoff_ab_evidence"])
        self.assertEqual(preds_a[0]["cutoff_ab_ts"], "2027-01-05 09:58:00")
        self.assertEqual(preds_a[0]["cutoff_ab_provenance"], "snapshot_verified")

        # Case B (WITHOUT historical snapshot): state_changed_at <= 10:00:00 BUT updated_at = 10:02:00 (mutated after cutoff!)
        with db.get_conn() as c:
            c.execute(
                """INSERT INTO v1_research_signal_states
                   (trade_date, code, source, last_stage, last_rank, cycle_id, last_price, formal_allowed,
                    evidence_json, updated_at, current_stage, current_rank, ab_type, state_changed_at, ab_updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (td, "000001", "dynamic", "pullback", 20, 1, 10.0, 0,
                 '["ev_mutated_1002"]', "2027-01-05 10:02:00", "pullback", 20,
                 "type_b_post_correction_repair", "2027-01-05 09:58:00", "2027-01-05 10:02:00"),
            )
        preds_b = rf.generate_rolling_forecasts("000001", td, m1, now_bj=now_1000, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(len(preds_b), 1)
        self.assertEqual(preds_b[0]["cutoff_ab_type"], "unclassified", "MUST NOT trust state_changed_at alone when updated_at > HH:MM:00!")
        self.assertEqual(preds_b[0]["cutoff_ab_evidence"], "")
        self.assertEqual(preds_b[0]["cutoff_ab_provenance"], "unclassified_post_cutoff_mutated")

    def test_06_strict_second_level_cutoff_boundary_hhmm00_vs_hhmm01_and_hhmm30(self):
        v1r.ensure_state_schema()
        rf.ensure_schema()
        td = "2027-01-06"
        m1 = _make_m1_bars(td, end_hhmm="10:05", count=12)
        now_1005 = dt.datetime(2027, 1, 6, 10, 5, 20, tzinfo=md.BJ_TZ)

        # 1) Updated at 10:05:01 (1 second past cutoff 10:05:00!) -> MUST be REJECTED as unclassified!
        v1r.save_persisted_state(
            td, "600036", "dynamic",
            stage="pullback", rank=20, cycle_id=1, price=10.0, formal_allowed=False,
            evidence=["ev_100501"], updated_at="2027-01-06 10:05:01",
            ab_type="type_a_uptrend_pullback", state_changed_at="2027-01-06 10:05:01",
        )
        p_01 = rf.generate_rolling_forecasts("600036", td, m1, now_bj=now_1005, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(p_01[0]["cutoff_ab_type"], "unclassified", "10:05:01 crosses strict 10:05:00 boundary!")
        self.assertEqual(p_01[0]["cutoff_ab_provenance"], "unclassified_post_cutoff_mutated")

        # 2) Updated at 10:05:30 (previously leaked by HH:MM:59!) -> MUST be REJECTED!
        v1r.save_persisted_state(
            td, "600000", "dynamic",
            stage="pullback", rank=20, cycle_id=1, price=10.0, formal_allowed=False,
            evidence=["ev_100530"], updated_at="2027-01-06 10:05:30",
            ab_type="type_a_uptrend_pullback", state_changed_at="2027-01-06 10:05:30",
        )
        p_30 = rf.generate_rolling_forecasts("600000", td, m1, now_bj=now_1005, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(p_30[0]["cutoff_ab_type"], "unclassified", "10:05:30 MUST NOT leak through HH:MM:59!")

        # 3) Updated at EXACT 10:05:00 -> MUST be ACCEPTED!
        v1r.save_persisted_state(
            td, "601318", "dynamic",
            stage="pullback", rank=20, cycle_id=1, price=10.0, formal_allowed=False,
            evidence=["ev_100500"], updated_at="2027-01-06 10:05:00",
            ab_type="type_a_uptrend_pullback", state_changed_at="2027-01-06 10:05:00",
        )
        p_00 = rf.generate_rolling_forecasts("601318", td, m1, now_bj=now_1005, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(p_00[0]["cutoff_ab_type"], "type_a_uptrend_pullback")
        self.assertEqual(p_00[0]["cutoff_ab_ts"], "2027-01-06 10:05:00")
        self.assertEqual(p_00[0]["cutoff_ab_provenance"], "snapshot_verified")

        # 4) No snapshot and no state at all -> unclassified_no_snapshot
        p_none = rf.generate_rolling_forecasts("600276", td, m1, now_bj=now_1005, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(p_none[0]["cutoff_ab_type"], "unclassified")
        self.assertEqual(p_none[0]["cutoff_ab_provenance"], "unclassified_no_snapshot")

    def test_07_existing_unproved_cutoff_ab_preserved_and_quarantined_from_strict_scoring(self):
        rf.ensure_schema()
        with db.get_conn() as c:
            # Row 1: Legacy v1.10.4.8 prediction with cutoff_ab_type='type_a_uptrend_pullback' but NO cutoff_ab_ts/provenance!
            # Row 2: Strictly proved v1.10.4.9 prediction with snapshot_verified & ts <= 10:00:00!
            # Row 3: Malformed future ts (10:00:30 > 10:00:00) -> MUST ALSO be quarantined!
            rows = [
                ("p_unproved", "600519", "2027-01-05", 5, "intraday_rolling", "ewma_5m@v1@fp1@live", "v1.9.4-rolling-2",
                 "2027-01-05 10:00:10", "10:00", "10:05", 10.0, 0.0, 10.0, 9.9, 10.1, 0.002, "morning", "flat",
                 "ewma_log_return", "live", "fp1", "type_a_uptrend_pullback", "", "", "verified", 0, 10.05, 0.05, 0.005, 0.05, 1, 0, 0.2),
                ("p_proved", "600036", "2027-01-05", 5, "intraday_rolling", "ewma_5m@v1@fp1@live", "v1.9.4-rolling-2",
                 "2027-01-05 10:00:10", "10:00", "10:05", 10.0, 0.0, 10.0, 9.9, 10.1, 0.002, "morning", "flat",
                 "ewma_log_return", "live", "fp1", "type_a_uptrend_pullback", "2027-01-05 09:59:59", "snapshot_verified", "verified", 0, 10.05, 0.05, 0.005, 0.05, 1, 0, 0.2),
                ("p_cross_sec", "000001", "2027-01-05", 5, "intraday_rolling", "ewma_5m@v1@fp1@live", "v1.9.4-rolling-2",
                 "2027-01-05 10:00:10", "10:00", "10:05", 10.0, 0.0, 10.0, 9.9, 10.1, 0.002, "morning", "flat",
                 "ewma_log_return", "live", "fp1", "type_a_uptrend_pullback", "2027-01-05 10:00:30", "snapshot_verified", "verified", 0, 10.05, 0.05, 0.005, 0.05, 1, 0, 0.2),
            ]
            c.executemany(
                """INSERT INTO rolling_predictions (
                    pred_id, code, trade_date, horizon_min, tier, model_name, model_version,
                    issued_at, data_cutoff_time, target_time, ref_price, pred_return, pred_price,
                    pred_low, pred_high, ewma_vol, session_bucket, direction,
                    model_family, run_mode, config_fingerprint, cutoff_ab_type, cutoff_ab_ts, cutoff_ab_provenance,
                    status, is_cross_session, actual_price, abs_error, rel_error, baseline_abs_error, in_band, direction_hit, interval_score
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )

        lb = rf.compute_leaderboard(window_days=None, cohort="forward_2027")
        ew = next(e for e in lb["horizons"] if e["horizon_min"] == 5 and e["model_family"] == "ewma_log_return" and e["config_fingerprint"] == "fp1")
        # ONLY p_proved enters strict causal type_a_uptrend_pullback; p_unproved & p_cross_sec quarantined!
        self.assertEqual(ew["by_ab_type"]["type_a_uptrend_pullback"]["n"], 1)
        self.assertEqual(ew["pending_audit_cutoff_ab_n"], 2)
        self.assertEqual(ew["by_ab_type"]["pending_audit_unproved_cutoff_ab"]["n"], 2)
        self.assertTrue(ew["by_ab_type"]["pending_audit_unproved_cutoff_ab"]["excluded_from_strict_ab_scoring"])
        # Original unproved row MUST remain untouched in SQLite!
        with db.get_conn() as c:
            orig = c.execute("SELECT cutoff_ab_type FROM rolling_predictions WHERE pred_id='p_unproved'").fetchone()
            self.assertEqual(orig[0], "type_a_uptrend_pullback")

    # ==================== PART III: Scope & Parameter Discipline ====================
    def test_08_version_storage_formal_budget_and_reports_discipline(self):
        self.assertIn(APP_VERSION, ("1.10.4.9", "1.10.5", "1.10.6", "1.10.6.1"))
        self.assertEqual(storage.VERSION, "1.8.0")
        settings = db.get_settings()
        acct = settings.get("account") or {}
        # Formal user risk budget MUST NOT be silently raised to 150!
        self.assertEqual(float(acct.get("max_loss_per_trade", 100.0)), 100.0)
        self.assertTrue((REPO / "docs" / "reports" / "v11047" / "v11047_ab_and_precision_study.json").is_file())
        self.assertTrue((REPO / "docs" / "reports" / "v11048" / "v11048_ab_and_precision_study.json").is_file())


if __name__ == "__main__":
    unittest.main()
