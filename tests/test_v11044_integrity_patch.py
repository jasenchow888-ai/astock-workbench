"""v1.10.4.4 Data-Integrity Patch — Dedicated Regression Suite.

Tests BOTH required fixes thoroughly:
1. Legacy CSV price-basis compatibility:
   - Legacy CSVs without `price_basis` MUST be tagged `unknown` (NEVER `raw_unadjusted`).
   - Legacy Tencent QFQ CSVs are identified by metadata/schema (`legacy_tencent_qfq_csv`).
   - Unconfirmed basis triggers raw unadjusted fetch persisted ONLY into independent `raw_daily_cache`,
     NEVER overwriting user's legacy CSV history; `confirmed_close`, `source`, `price_basis` are persisted.
   - All daily forecast entries (including `holding_observations.holding_conditional_outlook`) route
     through the unified raw-price validation entry (`load_stock_bars_for_forecast`).
   - Legacy DB upgrade preserves original historical predictions verbatim while tagging unverified
     `price_basis` rows as `pending_audit_unverified_basis` and excluding them from strict forward scores.
2. Forecast coverage event deduplication:
   - Separates `scheduler_run_count`, `total_attempt_count`, and unique `expected_events`.
   - Deterministic event identity `(protocol, code, signal_date, horizon, target_date, model_name)`.
   - Repeated scheduler runs & read-backs do NOT inflate `expected_events`.
   - Late forecasts (`late_only`) NEVER become `frozen` on subsequent read-back.
   - Failed -> Frozen recovery updates the same unique event without double-counting.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from tests import isolation  # noqa: F401  (MUST be first for isolated test DB!)

from backend import db, forecast_scheduler as fsched, holding_observations as ho, market_data as md, model_inference as mi, storage
import upgrade_inplace


def _trading_days_ending(end_date: str, n: int) -> list[str]:
    d = dt.date.fromisoformat(end_date)
    out: list[str] = []
    while len(out) < n:
        if d.weekday() < 5 and db.is_valid_cn_trading_date(d.isoformat()):
            out.append(d.isoformat())
        d -= dt.timedelta(days=1)
    out.reverse()
    return out


def _make_raw_bars(n: int = 80, end_date: str = "2027-01-05", base: float = 12.0) -> list[dict]:
    days = _trading_days_ending(end_date, n)
    bars = []
    px = base
    for i, ds in enumerate(days):
        px = round(px * (1.0 + (0.004 if i % 3 != 0 else -0.003)), 2)
        bars.append({
            "date": ds,
            "open": round(px * 0.996, 2),
            "high": round(px * 1.015, 2),
            "low": round(px * 0.985, 2),
            "close": px,
            "volume": 80000 + i * 200,
            "amount": round((80000 + i * 200) * px, 2),
            "turnover": 1.25,
            "confirmed_close": True,
            "price_basis": md.PRICE_BASIS_RAW,
            "source": "tencent_day_raw",
        })
    return bars


def _write_legacy_9col_csv(path: Path, bars: list[dict]) -> str:
    """Write exact historical v1.6.2..v1.10.4.2 9-column CSV (NO price_basis/source/confirmed_close)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["date", "open", "high", "low", "close", "volume", "amount", "turnover", "amount_estimated"],
            extrasaction="ignore",
        )
        w.writeheader()
        for b in bars:
            w.writerow({
                "date": b["date"], "open": b["open"], "high": b["high"], "low": b["low"],
                "close": b["close"], "volume": b["volume"], "amount": b["amount"],
                "turnover": b.get("turnover", 1.2), "amount_estimated": "0",
            })
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_legacy_6col_csv(path: Path, bars: list[dict]) -> str:
    """Write minimal 6-column legacy CSV without price_basis."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "open", "high", "low", "close", "volume"], extrasaction="ignore")
        w.writeheader()
        for b in bars:
            w.writerow({k: b[k] for k in ("date", "open", "high", "low", "close", "volume")})
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestV11044IntegrityPatch(unittest.TestCase):
    def setUp(self):
        db.init_db()
        mi.ensure_schema()
        mi.clear_caches()
        md._MEM_CACHE.clear()
        md._FORECAST_DAILY_REFRESH_TS.clear()
        raw_dir = Path(md._raw_daily_cache_dir())
        if raw_dir.exists():
            shutil.rmtree(raw_dir)
        with db.get_conn() as c:
            for tbl in (
                "daily_model_forecasts", "daily_forecast_audit", "daily_forecast_events",
                "daily_forecast_scheduler_runs", "daily_model_predictions",
            ):
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                    c.execute(f"DELETE FROM {tbl}")
            c.commit()

    # ------------------------------------------------------------------
    # Item 1A: Legacy CSV -> unknown basis, legacy Tencent QFQ id, independent raw cache
    # ------------------------------------------------------------------
    def test_01_legacy_csv_unknown_basis_tencent_qfq_id_and_independent_raw_cache(self):
        bars_qfq_like = _make_raw_bars(80, "2026-12-30", base=11.5)
        bars_true_raw = _make_raw_bars(80, "2026-12-30", base=12.5)
        now_post = dt.datetime(2026, 12, 30, 15, 30, 0, tzinfo=md.BJ_TZ)

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            p_951 = data_dir / "600951.csv"
            p_952 = data_dir / "600952.csv"
            sha_951_before = _write_legacy_9col_csv(p_951, bars_qfq_like)
            _write_legacy_6col_csv(p_952, bars_qfq_like)

            # 1) Legacy 9-col CSV (Tencent schema) -> price_basis MUST be 'unknown', source='legacy_tencent_qfq_csv'
            read_951 = md._read_csv_bars(str(p_951))
            self.assertEqual(len(read_951), 80)
            self.assertTrue(all(b["price_basis"] == md.PRICE_BASIS_UNKNOWN for b in read_951))
            self.assertEqual(read_951[-1]["source"], "legacy_tencent_qfq_csv")
            self.assertTrue(read_951[-1].get("legacy_qfq_suspected"))
            self.assertIsNone(read_951[-1]["confirmed_close"])

            # 2) Legacy 6-col CSV -> price_basis MUST be 'unknown', source='legacy_csv_unknown'
            read_952 = md._read_csv_bars(str(p_952))
            self.assertTrue(all(b["price_basis"] == md.PRICE_BASIS_UNKNOWN for b in read_952))
            self.assertEqual(read_952[-1]["source"], "legacy_csv_unknown")

            # 3) Direct predict / verify on unknown-basis legacy CSV bars MUST be rejected!
            r_unk = mi.predict_parallel_t1_t3("600951", read_951, now_bj=now_post)
            self.assertFalse(r_unk["ok"])
            self.assertEqual(r_unk["reason_code"], "unknown_price_basis")

            # 4) load_stock_bars_for_forecast without remote refresh -> rejects unknown_basis (NEVER defaults raw!)
            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)):
                meta_no_ref = md.load_stock_bars_for_forecast("600951", now_bj=now_post, allow_remote_refresh=False)
            self.assertFalse(meta_no_ref["ok"])
            self.assertEqual(meta_no_ref["status"], "unknown_basis")
            self.assertEqual(meta_no_ref["price_basis"], md.PRICE_BASIS_UNKNOWN)

            # 5) With remote refresh -> fetches confirmed raw bars into INDEPENDENT raw_daily_cache;
            #    legacy CSV on disk MUST remain bit-for-bit untouched!
            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)), \
                 patch.object(md, "fetch_tencent_raw_daily_bars", return_value=bars_true_raw):
                meta_ref = md.load_stock_bars_for_forecast("600951", now_bj=now_post, allow_remote_refresh=True)
            self.assertTrue(meta_ref["ok"])
            self.assertTrue(meta_ref["fresh"])
            self.assertEqual(meta_ref["price_basis"], md.PRICE_BASIS_RAW)
            self.assertEqual(meta_ref["status"], "refreshed_live")

            # Verify user's legacy CSV was NOT overwritten!
            sha_951_after = hashlib.sha256(p_951.read_bytes()).hexdigest()
            self.assertEqual(sha_951_before, sha_951_after, "User's legacy CSV MUST NEVER be overwritten!")

            # Verify independent raw cache persisted price_basis, source, and confirmed_close!
            cache_p = Path(md._raw_daily_cache_path("600951"))
            self.assertTrue(cache_p.is_file(), "Independent raw_daily_cache file must be created!")
            cached_bars = md._read_csv_bars(str(cache_p))
            self.assertEqual(cached_bars[-1]["price_basis"], md.PRICE_BASIS_RAW)
            self.assertEqual(cached_bars[-1]["source"], "tencent_day_raw")
            self.assertIs(cached_bars[-1]["confirmed_close"], True)

            # 6) Next call with allow_remote_refresh=False hits independent raw_daily_cache cleanly!
            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)):
                meta_cached = md.load_stock_bars_for_forecast("600951", now_bj=now_post, allow_remote_refresh=False)
            self.assertTrue(meta_cached["ok"])
            self.assertTrue(meta_cached["fresh"])
            self.assertEqual(meta_cached["source"], "raw_daily_cache")
            self.assertEqual(meta_cached["price_basis"], md.PRICE_BASIS_RAW)

    # ------------------------------------------------------------------
    # Item 1B: holding_conditional_outlook uses unified raw validation entry
    # ------------------------------------------------------------------
    def test_02_holding_conditional_outlook_uses_unified_raw_entry(self):
        # Create an open real position for 600953
        db.create_trade({
            "account_type": "real", "code": "600953", "name": "持仓口径测试",
            "strategy": "V1", "buy_date": "2026-12-25", "buy_price": 12.0,
            "shares": 200, "soft_stop": 11.4, "hard_stop": 11.0, "target_price": 13.0,
        })
        bars_raw = _make_raw_bars(80, "2026-12-29", base=12.0)
        q = {"code": "600953", "price": 12.15, "bid1": 12.14, "ask1": 12.15, "open": 12.05, "high": 12.25, "low": 11.98, "is_live": True, "time": "20261230101500"}
        now_dt = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            _write_legacy_9col_csv(data_dir / "600953.csv", bars_raw)

            # Case A: Legacy CSV (unknown basis) + raw fetch returns empty -> holding outlook MUST NOT run daily model on unknown CSV!
            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)), \
                 patch.object(md, "fetch_tencent_raw_daily_bars", return_value=[]):
                out_blocked = ho.holding_conditional_outlook("600953", quote=q, account_type="real", day="2026-12-30", now_bj=now_dt)
            self.assertTrue(out_blocked["ok"])
            self.assertFalse(out_blocked["trained_model_parallel"]["ok"])
            self.assertEqual(out_blocked["trained_model_parallel"]["reason_code"], "unknown_basis")

            # Case B: Raw fetch returns confirmed raw bars -> holding outlook runs cleanly with raw_unadjusted metadata!
            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)), \
                 patch.object(md, "fetch_tencent_raw_daily_bars", return_value=bars_raw), \
                 patch.object(md, "load_index_bars", return_value=(bars_raw, False)):
                out_ok = ho.holding_conditional_outlook("600953", quote=q, account_type="real", day="2026-12-30", now_bj=now_dt)
            self.assertTrue(out_ok["ok"])
            self.assertTrue(out_ok["trained_model_parallel"]["ok"])
            self.assertEqual(out_ok["trained_model_parallel"]["data_freshness"]["price_basis"], md.PRICE_BASIS_RAW)

    # ------------------------------------------------------------------
    # Item 1C: Legacy DB upgrade preserves originals & marks unverified basis pending_audit
    # ------------------------------------------------------------------
    def test_03_legacy_db_upgrade_marks_unverified_basis_pending_audit(self):
        self.assertEqual(storage.VERSION, "1.8.0")
        hashed_names = {t[0] for t in upgrade_inplace.HASHED_TABLES}
        self.assertIn("daily_forecast_scheduler_runs", hashed_names)
        self.assertIn("daily_forecast_scheduler_runs", upgrade_inplace.EXPECTED_POST_UPGRADE_TABLES)

        # Simulate a real pre-v1.10.4.3 daily_model_forecasts table WITHOUT price_basis column!
        with db.get_conn() as c:
            c.execute("DROP TABLE IF EXISTS daily_model_forecasts")
            c.execute(
                """CREATE TABLE daily_model_forecasts (
                    prediction_id TEXT PRIMARY KEY,
                    code TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    info_cutoff TEXT NOT NULL,
                    data_source_date TEXT NOT NULL,
                    anchor_time TEXT NOT NULL,
                    target_date TEXT NOT NULL,
                    target_time TEXT NOT NULL,
                    horizon TEXT NOT NULL,
                    model_name TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    feature_version TEXT NOT NULL,
                    feature_mode TEXT NOT NULL DEFAULT 'full_18f',
                    input_fingerprint TEXT NOT NULL DEFAULT '',
                    data_sha256 TEXT NOT NULL DEFAULT '',
                    ref_price REAL NOT NULL,
                    pred_price REAL NOT NULL,
                    pred_low80 REAL NOT NULL,
                    pred_high80 REAL NOT NULL,
                    pred_low90 REAL NOT NULL,
                    pred_high90 REAL NOT NULL,
                    band_method TEXT NOT NULL DEFAULT 'vol_normalized_conformal',
                    model_status TEXT NOT NULL DEFAULT 'experimental_research',
                    verify_status TEXT NOT NULL DEFAULT 'pending',
                    actual_price REAL,
                    abs_error REAL,
                    sq_error REAL,
                    in_80 INTEGER,
                    in_90 INTEGER,
                    interval_score_80 REAL,
                    direction_hit INTEGER,
                    verified_at TEXT,
                    verify_note TEXT NOT NULL DEFAULT ''
                )"""
            )
            c.execute(
                """INSERT INTO daily_model_forecasts (
                    prediction_id, code, generated_at, info_cutoff, data_source_date, anchor_time,
                    target_date, target_time, horizon, model_name, model_version, feature_version,
                    ref_price, pred_price, pred_low80, pred_high80, pred_low90, pred_high90,
                    verify_status, actual_price, abs_error, sq_error, in_80, in_90, interval_score_80, direction_hit, verified_at
                ) VALUES (
                    'legacy_pred_1', '600955', '2026-12-29 15:30:00', '2026-12-29 15:00:00', '2026-12-29',
                    '2026-12-29 15:00:00', '2026-12-30', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041-18f',
                    12.00, 12.34, 11.70, 12.90, 11.50, 13.10,
                    'verified', 12.40, 0.06, 0.0036, 1, 1, 1.2, 1, '2026-12-30 15:20:00'
                )"""
            )
            c.commit()

        try:
            # Run schema migration + audit!
            mi.ensure_schema()
            aud = mi.audit_existing_forecasts()
            self.assertEqual(aud["basis_pending_audit"], 1)

            with db.get_conn() as c:
                row = dict(c.execute("SELECT * FROM daily_model_forecasts WHERE prediction_id='legacy_pred_1'").fetchone())
                aud_row = dict(c.execute("SELECT * FROM daily_forecast_audit WHERE prediction_id='legacy_pred_1'").fetchone())
            # Original record preserved verbatim, migrated price_basis == 'unknown'!
            self.assertEqual(row["pred_price"], 12.34)
            self.assertEqual(row["actual_price"], 12.40)
            self.assertEqual(row["price_basis"], md.PRICE_BASIS_UNKNOWN)
            self.assertEqual(aud_row["audit_status"], "pending_audit_unverified_basis")

            # Strict leaderboard MUST exclude this unverified-basis historical record!
            lb = mi.get_daily_model_leaderboard()
            self.assertEqual(lb["rows"], [])
            self.assertEqual(lb["excluded_counts"]["pending_audit_unverified_basis"], 1)
            self.assertEqual(lb["coverage_summary"]["pending_audit_unverified_basis_count"], 1)
        finally:
            with db.get_conn() as c:
                c.execute("DROP TABLE IF EXISTS daily_model_forecasts")
                c.commit()
            mi.ensure_schema()

    # ------------------------------------------------------------------
    # Item 2: Coverage event deduplication, late never promoted, failure -> recovery
    # ------------------------------------------------------------------
    def test_04_coverage_event_deduplication_late_guard_and_failure_recovery(self):
        bars_05 = _make_raw_bars(80, "2027-01-05", base=14.0)
        bars_04 = bars_05[:-1]
        active_models = list(mi.get_bundle_status().get("active_models") or ["naive_persistence", "ridge"])
        per_stock_events = 4 * len(active_models)  # 4 horizons * active models

        # 4A. Official freeze window: run scheduler 3 TIMES on same stock 600960!
        #     expected_events MUST stay 1x (per_stock_events), while scheduler_run_count == 3 and total_attempt_count == 3x!
        t_freeze = dt.datetime(2027, 1, 5, 15, 20, 0, tzinfo=md.BJ_TZ)
        with patch.object(md, "load_stock_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={}):
            for _ in range(3):
                fsched.run_forecast_cycle(
                    codes_override=["600960"], quotes_override={}, samples_override=[], now_bj=t_freeze,
                )

        lb_a = mi.get_daily_model_leaderboard(cohort="forward_2027")
        cov_a = lb_a["coverage_summary"]
        self.assertEqual(cov_a["scheduler_run_count"], 3, "Scheduler run count MUST be tracked separately!")
        self.assertEqual(cov_a["expected_events"], per_stock_events, "Repeated patrols MUST NOT inflate expected_events!")
        self.assertEqual(cov_a["frozen_events"], per_stock_events)
        self.assertEqual(cov_a["total_attempt_count"], 3 * per_stock_events)
        self.assertEqual(cov_a["actual_forecast_coverage_pct"], 100.0)

        # 4B. Late forecast on 600961 (10:15 AM after 09:25 deadline): run scheduler 3 TIMES!
        #     Subsequent DB read-backs MUST NEVER turn late_only into frozen_events!
        with db.get_conn() as c:
            c.execute("DELETE FROM daily_forecast_events")
            c.execute("DELETE FROM daily_forecast_scheduler_runs")
            c.commit()
        t_late = dt.datetime(2027, 1, 6, 10, 15, 0, tzinfo=md.BJ_TZ)
        with patch.object(md, "load_stock_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={}):
            for _ in range(3):
                fsched.run_forecast_cycle(
                    codes_override=["600961"], quotes_override={}, samples_override=[], now_bj=t_late,
                )

        lb_b = mi.get_daily_model_leaderboard(cohort="forward_2027")
        cov_b = lb_b["coverage_summary"]
        self.assertEqual(cov_b["scheduler_run_count"], 3)
        self.assertEqual(cov_b["expected_events"], per_stock_events)
        self.assertEqual(cov_b["frozen_events"], 0, "Late forecasts MUST NEVER become frozen on read-back!")
        self.assertEqual(cov_b["late_events"], 3 * len(active_models))        # T+1_close, T+2_close, T+3_close
        self.assertEqual(cov_b["expired_rejected_events"], len(active_models))  # T+1_open (09:30 passed)
        self.assertEqual(cov_b["actual_forecast_coverage_pct"], 0.0)

        # 4C. Failure -> Recovery on 600962: cycle 1 stale/missing data, cycle 2 fresh raw bars arrive!
        #     MUST transition failed_missing_data -> frozen on the SAME unique event without double-counting!
        with db.get_conn() as c:
            c.execute("DELETE FROM daily_forecast_events")
            c.execute("DELETE FROM daily_forecast_scheduler_runs")
            c.commit()
        md._FORECAST_DAILY_REFRESH_TS.clear()
        with patch.object(md, "load_stock_bars", return_value=(bars_04, False)), \
             patch.object(md, "fetch_tencent_raw_daily_bars", return_value=[]), \
             patch.object(md, "load_index_bars", return_value=(bars_04, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={}):
            fsched.run_forecast_cycle(
                codes_override=["600962"], quotes_override={}, samples_override=[], now_bj=t_freeze,
            )
        cov_c1 = mi.get_daily_model_leaderboard(cohort="forward_2027")["coverage_summary"]
        self.assertEqual(cov_c1["expected_events"], per_stock_events)
        self.assertEqual(cov_c1["failed_missing_data"], per_stock_events)
        self.assertEqual(cov_c1["frozen_events"], 0)
        self.assertEqual(cov_c1["scheduler_run_count"], 1)

        # Now real fresh bars arrive on cycle 2 -> transitions same unique events to frozen!
        with patch.object(md, "load_stock_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={}):
            fsched.run_forecast_cycle(
                codes_override=["600962"], quotes_override={}, samples_override=[], now_bj=t_freeze,
            )
        cov_c2 = mi.get_daily_model_leaderboard(cohort="forward_2027")["coverage_summary"]
        self.assertEqual(cov_c2["scheduler_run_count"], 2)
        self.assertEqual(cov_c2["expected_events"], per_stock_events, "Failure->Success recovery MUST NOT double-count!")
        self.assertEqual(cov_c2["frozen_events"], per_stock_events)
        self.assertEqual(cov_c2["failed_missing_data"], 0)
        self.assertEqual(cov_c2["recovered_from_failure_events"], per_stock_events)
        self.assertEqual(cov_c2["total_attempt_count"], 2 * per_stock_events)
        self.assertEqual(cov_c2["actual_forecast_coverage_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
