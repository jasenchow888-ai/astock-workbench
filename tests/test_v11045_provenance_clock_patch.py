"""v1.10.4.5 Dedicated Regression Suite (2 Data-Integrity Supplementary Fixes):

1. Audit historical forecasts & market-data caches that v1.10.4.3 defaulted to `raw_unadjusted`:
   - Cannot trust a bare `price_basis='raw_unadjusted'` label without traceable source & evidence.
   - Unverified historical forecasts (including v1.10.4.3 verified & pending rows) are tagged
     `pending_audit_unverified_basis`, excluded from strict forward leaderboard AND online rolling conformal,
     while ALL original rows/numbers/verification results are preserved verbatim (never overwritten/deleted/recomputed).
   - Unverified market-data CSVs & legacy `raw_daily_cache` files lacking verified raw source/confirmed_close
     are rejected as `unverified_basis_source`, audited non-destructively, and NEVER overwritten when
     re-fetching verified raw bars into `raw_daily_cache_verified`.
2. Fix `holding_observations.holding_conditional_outlook` fixed `now_bj` + `persist_frozen=True` bug:
   - Holding observation panel uses live `clock_fn` and strictly read-only frozen lookup (`persist_frozen=False`,
     `read_existing_frozen=True`), so page refreshes NEVER write extra official forecasts into SQLite.
   - Unified live `clock_fn` + pre-write SQLite timestamp recheck across ALL official write entries
     (`predict_parallel_t1_t3`, `forecast_scheduler.run_forecast_cycle`, `/api/models/predict/{code}`),
     explicitly tested across the `09:25:00` freeze cutoff (`09:24 -> 09:25+`).
"""
import asyncio
import csv
import datetime as dt
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import isolation  # noqa: F401  (MUST be first for isolated test DB!)

import app as main_app
from backend import (
    db,
    forecast_scheduler as fsched,
    holding_observations as ho,
    ledger,
    market_data as md,
    model_inference as mi,
    storage,
)


def _trading_days_ending(end_date: str, n: int) -> list[str]:
    d = dt.date.fromisoformat(end_date)
    out = []
    while len(out) < n:
        ds = d.isoformat()
        if ledger.trading(ds):
            out.append(ds)
        d -= dt.timedelta(days=1)
    out.reverse()
    return out


def _make_verified_raw_bars(n: int = 80, end_date: str = "2027-01-05", base: float = 12.0) -> list[dict]:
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


def _write_unverified_raw_label_csv(path: Path, bars: list[dict], *, source_val: str = "", include_confirmed_close: bool = True) -> str:
    """Write a v1.10.4.3-style CSV carrying `price_basis=raw_unadjusted` WITHOUT verified raw source provenance."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["date", "open", "high", "low", "close", "volume", "amount", "turnover", "amount_estimated", "price_basis", "source"]
    if include_confirmed_close:
        cols.append("confirmed_close")
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for b in bars:
            row = {
                "date": b["date"],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
                "amount": b.get("amount", ""),
                "turnover": b.get("turnover", ""),
                "amount_estimated": "0",
                "price_basis": "raw_unadjusted",
                "source": source_val,
            }
            if include_confirmed_close:
                row["confirmed_close"] = "1"
            w.writerow(row)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _asgi_get(app_obj, path: str) -> tuple[int, dict]:
    if "?" in path:
        raw_p, qs = path.split("?", 1)
    else:
        raw_p, qs = path, ""
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": raw_p, "raw_path": raw_p.encode(),
        "query_string": qs.encode(), "headers": [],
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    asyncio.run(app_obj(scope, receive, send))
    st = next((m["status"] for m in sent if m["type"] == "http.response.start"), 500)
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return st, json.loads(raw.decode("utf-8")) if raw else {}


class TestV11045ProvenanceClockPatch(unittest.TestCase):
    def setUp(self):
        db.init_db()
        mi.ensure_schema()
        md._FORECAST_DAILY_REFRESH_TS.clear()
        md._MEM_CACHE.clear()
        with db.get_conn() as c:
            for tbl in (
                "daily_model_forecasts", "daily_forecast_audit", "daily_forecast_events",
                "daily_forecast_scheduler_runs", "watchlist",
            ):
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                    c.execute(f"DELETE FROM {tbl}")
            c.commit()
        for cdir in (md._raw_daily_cache_dir(), md._raw_daily_cache_verified_dir()):
            if os.path.isdir(cdir):
                for fn in os.listdir(cdir):
                    if fn.startswith("60096"):
                        try:
                            os.remove(os.path.join(cdir, fn))
                        except OSError:
                            pass

    # ------------------------------------------------------------------
    # Item 1A: Audit v1.10.4.3 default-tagged `raw_unadjusted` forecasts
    # ------------------------------------------------------------------
    def test_01_audit_v11043_default_raw_unadjusted_forecasts_non_destructive(self):
        self.assertEqual(storage.VERSION, "1.8.0")

        # 1) Simulate a real v1.10.4.3 DB table BEFORE v1.10.4.5 provenance columns existed:
        #    price_basis='raw_unadjusted' and verify_price_basis='raw_unadjusted' were written/defaulted
        #    WITHOUT price_basis_source, price_basis_evidence, or verify_price_basis_source!
        with db.get_conn() as c:
            c.execute("DROP TABLE IF EXISTS daily_model_forecasts")
            c.execute(
                """CREATE TABLE daily_model_forecasts (
                    prediction_id TEXT PRIMARY KEY,
                    code TEXT NOT NULL,
                    generated_at TEXT NOT NULL,
                    frozen_at TEXT NOT NULL DEFAULT '',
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
                    protocol_version TEXT NOT NULL DEFAULT '2027-forward-protocol-v1',
                    model_available_at TEXT NOT NULL DEFAULT '',
                    price_basis TEXT NOT NULL DEFAULT 'raw_unadjusted',
                    verify_price_basis TEXT NOT NULL DEFAULT '',
                    corporate_action_flag INTEGER NOT NULL DEFAULT 0,
                    input_fingerprint TEXT NOT NULL DEFAULT '',
                    data_sha256 TEXT NOT NULL DEFAULT '',
                    ref_price REAL NOT NULL,
                    pred_price REAL NOT NULL,
                    pred_low80 REAL NOT NULL,
                    pred_high80 REAL NOT NULL,
                    pred_low90 REAL NOT NULL,
                    pred_high90 REAL NOT NULL,
                    fixed_low80 REAL,
                    fixed_high80 REAL,
                    fixed_low90 REAL,
                    fixed_high90 REAL,
                    band_method TEXT NOT NULL DEFAULT 'vol_normalized_conformal',
                    model_status TEXT NOT NULL DEFAULT 'experimental_research',
                    price_tier TEXT NOT NULL DEFAULT '',
                    vol_bucket TEXT NOT NULL DEFAULT '',
                    market_regime TEXT NOT NULL DEFAULT '',
                    sector TEXT NOT NULL DEFAULT '',
                    verify_status TEXT NOT NULL DEFAULT 'pending',
                    actual_price REAL,
                    abs_error REAL,
                    sq_error REAL,
                    in_80 INTEGER,
                    in_90 INTEGER,
                    interval_score_80 REAL,
                    fixed_in_80 INTEGER,
                    fixed_in_90 INTEGER,
                    fixed_interval_score_80 REAL,
                    direction_hit INTEGER,
                    verified_at TEXT,
                    verify_note TEXT NOT NULL DEFAULT '',
                    record_class TEXT NOT NULL DEFAULT 'official_forward',
                    forward_eligible INTEGER NOT NULL DEFAULT 1,
                    audit_status TEXT NOT NULL DEFAULT 'clean',
                    audit_reason TEXT NOT NULL DEFAULT '',
                    atr14_pct REAL
                )"""
            )
            # Row A: v1.10.4.3 verified row with bare price_basis='raw_unadjusted' & verify_price_basis='raw_unadjusted'
            c.execute(
                """INSERT INTO daily_model_forecasts (
                    prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                    target_date, target_time, horizon, model_name, model_version, feature_version, feature_mode,
                    model_available_at, price_basis, verify_price_basis, ref_price, pred_price,
                    pred_low80, pred_high80, pred_low90, pred_high90, verify_status, actual_price,
                    abs_error, sq_error, in_80, in_90, interval_score_80, direction_hit, verified_at,
                    record_class, forward_eligible, atr14_pct
                ) VALUES (
                    'v11043_verified_bare', '600960', '2027-01-04 15:20:00', '2027-01-04 15:20:05',
                    '2027-01-04 15:00:00', '2027-01-04', '2027-01-04 15:00:00',
                    '2027-01-05', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041', 'full_18f',
                    '2027-01-01 07:30:00', 'raw_unadjusted', 'raw_unadjusted', 12.00, 12.18,
                    11.60, 12.60, 11.40, 12.80, 'verified', 12.25,
                    0.07, 0.0049, 1, 1, 1.0, 1, '2027-01-05 15:15:00',
                    'official_forward', 1, 0.02
                )"""
            )
            # Row B: v1.10.4.3 pending row with bare price_basis='raw_unadjusted'
            c.execute(
                """INSERT INTO daily_model_forecasts (
                    prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                    target_date, target_time, horizon, model_name, model_version, feature_version, feature_mode,
                    model_available_at, price_basis, ref_price, pred_price,
                    pred_low80, pred_high80, pred_low90, pred_high90, verify_status,
                    record_class, forward_eligible, atr14_pct
                ) VALUES (
                    'v11043_pending_bare', '600960', '2027-01-05 15:20:00', '2027-01-05 15:20:05',
                    '2027-01-05 15:00:00', '2027-01-05', '2027-01-05 15:00:00',
                    '2027-01-06', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041', 'full_18f',
                    '2027-01-01 07:30:00', 'raw_unadjusted', 12.25, 12.40,
                    11.80, 12.90, 11.60, 13.10, 'pending',
                    'official_forward', 1, 0.02
                )"""
            )
            c.commit()

        try:
            # 2) Run v1.10.4.5 schema migration + non-destructive audit!
            mi.ensure_schema()
            # Also add Row C: raw_unadjusted with untraceable source='local_csv', and Row D: truly verified v1.10.4.5 pair
            with db.get_conn() as c:
                c.execute(
                    """INSERT INTO daily_model_forecasts (
                        prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                        target_date, target_time, horizon, model_name, model_version, feature_version, feature_mode,
                        model_available_at, price_basis, price_basis_source, price_basis_evidence,
                        verify_price_basis, verify_price_basis_source, ref_price, pred_price,
                        pred_low80, pred_high80, pred_low90, pred_high90, verify_status, actual_price,
                        abs_error, sq_error, in_80, in_90, interval_score_80, direction_hit, verified_at,
                        record_class, forward_eligible, atr14_pct
                    ) VALUES
                      ('v11043_local_csv_src', '600960', '2027-01-04 15:20:00', '2027-01-04 15:20:05',
                       '2027-01-04 15:00:00', '2027-01-04', '2027-01-04 15:00:00',
                       '2027-01-05', '15:00', 'T+1_close', 'naive_persistence', 'v1.10.4.1', 'v11041', 'full_18f',
                       '2027-01-01 07:30:00', 'raw_unadjusted', 'local_csv', '',
                       'raw_unadjusted', '', 12.00, 12.00,
                       11.60, 12.40, 11.40, 12.60, 'verified', 12.25,
                       0.25, 0.0625, 1, 1, 0.8, 0, '2027-01-05 15:15:00',
                       'official_forward', 1, 0.02),
                      ('v11045_verified_base', '600968', '2027-01-04 15:20:00', '2027-01-04 15:20:05',
                       '2027-01-04 15:00:00', '2027-01-04', '2027-01-04 15:00:00',
                       '2027-01-05', '15:00', 'T+1_close', 'naive_persistence', 'v1.10.4.1', 'v11041', 'full_18f',
                       '2027-01-01 07:30:00', 'raw_unadjusted', 'tencent_day_raw', 'verified_raw_source:tencent_day_raw|confirmed_close=1|bars=80',
                       'raw_unadjusted', 'tencent_day_raw', 15.00, 15.00,
                       14.50, 15.50, 14.30, 15.70, 'verified', 15.10,
                       0.10, 0.01, 1, 1, 1.0, 0, '2027-01-05 15:15:00',
                       'official_forward', 1, 0.02),
                      ('v11045_verified_ridge', '600968', '2027-01-04 15:20:00', '2027-01-04 15:20:05',
                       '2027-01-04 15:00:00', '2027-01-04', '2027-01-04 15:00:00',
                       '2027-01-05', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041', 'full_18f',
                       '2027-01-01 07:30:00', 'raw_unadjusted', 'tencent_day_raw', 'verified_raw_source:tencent_day_raw|confirmed_close=1|bars=80',
                       'raw_unadjusted', 'tencent_day_raw', 15.00, 15.08,
                       14.60, 15.55, 14.40, 15.75, 'verified', 15.10,
                       0.02, 0.0004, 1, 1, 0.95, 1, '2027-01-05 15:15:00',
                       'official_forward', 1, 0.02)"""
                )
                c.commit()

            aud = mi.audit_existing_forecasts()
            self.assertEqual(aud["basis_pending_audit"], 3, "All 3 unverified bare/local_csv raw_unadjusted rows MUST be flagged pending_audit!")

            with db.get_conn() as c:
                row_a = dict(c.execute("SELECT * FROM daily_model_forecasts WHERE prediction_id='v11043_verified_bare'").fetchone())
                aud_map = {
                    r[0]: r[1] for r in c.execute("SELECT prediction_id, audit_status FROM daily_forecast_audit").fetchall()
                }
            # Original forecast & verification numbers MUST be preserved verbatim (no overwrite/delete/recompute)!
            self.assertEqual(row_a["pred_price"], 12.18)
            self.assertEqual(row_a["actual_price"], 12.25)
            self.assertEqual(row_a["abs_error"], 0.07)
            self.assertEqual(row_a["price_basis"], "raw_unadjusted")
            self.assertEqual(aud_map.get("v11043_verified_bare"), "pending_audit_unverified_basis")
            self.assertEqual(aud_map.get("v11043_pending_bare"), "pending_audit_unverified_basis")
            self.assertEqual(aud_map.get("v11043_local_csv_src"), "pending_audit_unverified_basis")
            self.assertNotIn("v11045_verified_ridge", aud_map)

            # Strict leaderboard MUST exclude all 3 unverified rows and score ONLY the verified v1.10.4.5 pair!
            lb = mi.get_daily_model_leaderboard(cohort="forward_2027")
            self.assertEqual(lb["excluded_counts"]["pending_audit_unverified_basis"], 3)
            self.assertEqual(lb["coverage_summary"]["pending_audit_unverified_basis_count"], 3)
            ridge_rows = [r for r in lb["rows"] if r["model_name"] == "ridge"]
            self.assertEqual(len(ridge_rows), 1)
            self.assertEqual(ridge_rows[0]["verified_n"], 1, "Only the provenance-verified row may enter strict leaderboard!")

            # When v1.10.4.3 pending row B matures and gets verified with real raw bars,
            # it MUST stay pending_audit_unverified_basis (forward_eligible=0), NEVER promoted to clean!
            bars_06 = _make_verified_raw_bars(82, "2027-01-06", base=12.0)
            ver_b = mi.verify_matured_predictions(
                "600960", bars_06, now_bj=dt.datetime(2027, 1, 6, 15, 20, 0, tzinfo=md.BJ_TZ),
            )
            self.assertEqual(ver_b["verified"], 1)
            self.assertEqual(ver_b["verified_official"], 0, "Legacy unverified-input row MUST NOT count as verified_official!")
            with db.get_conn() as c:
                row_b = dict(c.execute("SELECT * FROM daily_model_forecasts WHERE prediction_id='v11043_pending_bare'").fetchone())
            self.assertEqual(row_b["audit_status"], "pending_audit_unverified_basis")
            self.assertEqual(int(row_b["forward_eligible"]), 0)
            self.assertEqual(row_b["verify_price_basis_source"], "tencent_day_raw")
        finally:
            with db.get_conn() as c:
                c.execute("DROP TABLE IF EXISTS daily_model_forecasts")
                c.commit()
            mi.ensure_schema()

    # ------------------------------------------------------------------
    # Item 1B: Audit v1.10.4.3 unverified `raw_unadjusted` market-data caches
    # ------------------------------------------------------------------
    def test_02_audit_v11043_unverified_raw_market_data_caches_non_destructive(self):
        bars_old = _make_verified_raw_bars(80, "2027-01-05", base=11.0)
        bars_true_raw = _make_verified_raw_bars(80, "2027-01-05", base=13.5)
        now_post = dt.datetime(2027, 1, 5, 15, 30, 0, tzinfo=md.BJ_TZ)

        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            p_empty_src = data_dir / "600961.csv"
            p_local_src = data_dir / "600962.csv"
            sha_61_before = _write_unverified_raw_label_csv(p_empty_src, bars_old, source_val="")
            sha_62_before = _write_unverified_raw_label_csv(p_local_src, bars_old, source_val="local_csv")

            # Also plant an unverified v1.10.4.3 cache file inside raw_daily_cache/600961.csv!
            unver_cache_p = Path(md._raw_daily_cache_path("600961"))
            sha_cache_before = _write_unverified_raw_label_csv(unver_cache_p, bars_old, source_val="local_csv", include_confirmed_close=False)

            # 1) _read_csv_bars & assess_bars_raw_provenance MUST NOT trust bare raw_unadjusted labels!
            read_61 = md._read_csv_bars(str(p_empty_src))
            self.assertEqual(read_61[-1]["price_basis"], md.PRICE_BASIS_RAW)
            self.assertEqual(read_61[-1]["source"], "unverified_csv_raw_label")
            self.assertFalse(read_61[-1]["basis_provenance_verified"])
            self.assertEqual(read_61[-1]["basis_audit_status"], "pending_audit_unverified_basis")
            prov_61 = md.assess_bars_raw_provenance(read_61)
            self.assertFalse(prov_61["verified"])
            self.assertEqual(prov_61["status"], "unverified_basis_source")

            read_62 = md._read_csv_bars(str(p_local_src))
            prov_62 = md.assess_bars_raw_provenance(read_62)
            self.assertFalse(prov_62["verified"])
            self.assertEqual(prov_62["status"], "unverified_basis_source")

            # 2) Non-destructive cache audit reports all 3 unverified raw_unadjusted files!
            aud_cache = md.audit_market_data_caches(data_dir=str(data_dir))
            self.assertGreaterEqual(aud_cache["pending_audit_raw_label_count"], 3)

            # 3) _read_raw_daily_cache MUST reject the unverified legacy raw_daily_cache/600961.csv!
            self.assertEqual(md._read_raw_daily_cache("600961"), [])

            # 4) Direct predict / verify & load_stock_bars_for_forecast(allow_remote_refresh=False) MUST reject!
            r_pred = mi.predict_parallel_t1_t3("600961", read_61, now_bj=now_post)
            self.assertFalse(r_pred["ok"])
            self.assertEqual(r_pred["reason_code"], "unverified_basis_source")

            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)):
                meta_no_ref = md.load_stock_bars_for_forecast("600961", now_bj=now_post, allow_remote_refresh=False)
            self.assertFalse(meta_no_ref["ok"])
            self.assertEqual(meta_no_ref["status"], "unverified_basis_source")
            self.assertFalse(meta_no_ref["basis_provenance_verified"])

            # 5) With remote refresh returning confirmed tencent_day_raw bars:
            #    - MUST succeed with verified provenance!
            #    - MUST preserve BOTH user's original CSV AND unverified raw_daily_cache/600961.csv bit-for-bit untouched!
            #    - Writes verified bars into secondary raw_daily_cache_verified/600961.csv!
            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)), \
                 patch.object(md, "fetch_tencent_raw_daily_bars", return_value=bars_true_raw):
                meta_ref = md.load_stock_bars_for_forecast("600961", now_bj=now_post, allow_remote_refresh=True)
            self.assertTrue(meta_ref["ok"])
            self.assertTrue(meta_ref["fresh"])
            self.assertTrue(meta_ref["basis_provenance_verified"])
            self.assertEqual(meta_ref["price_basis_source"], "tencent_day_raw")

            self.assertEqual(hashlib.sha256(p_empty_src.read_bytes()).hexdigest(), sha_61_before, "Original CSV MUST NOT be overwritten!")
            self.assertEqual(hashlib.sha256(p_local_src.read_bytes()).hexdigest(), sha_62_before, "Original local_csv MUST NOT be overwritten!")
            self.assertEqual(hashlib.sha256(unver_cache_p.read_bytes()).hexdigest(), sha_cache_before, "Unverified raw_daily_cache file MUST NOT be overwritten!")
            ver_cache_p = Path(md._raw_daily_cache_verified_path("600961"))
            self.assertTrue(ver_cache_p.is_file(), "Verified raw bars must be persisted in isolated raw_daily_cache_verified!")

            # 6) Next read-only load hits verified cache cleanly!
            with patch.object(md, "resolve_data_dir", return_value=(str(data_dir), True)):
                meta_hit = md.load_stock_bars_for_forecast("600961", now_bj=now_post, allow_remote_refresh=False)
            self.assertTrue(meta_hit["ok"])
            self.assertTrue(meta_hit["basis_provenance_verified"])
            self.assertEqual(meta_hit["price_basis_source"], "tencent_day_raw")

    # ------------------------------------------------------------------
    # Item 2A: Holding observation panel read-only & never writes on refresh
    # ------------------------------------------------------------------
    def test_03_holding_panel_read_only_frozen_first_no_writes_on_refresh(self):
        bars_05 = _make_verified_raw_bars(80, "2027-01-05", base=14.0)
        for c_code in ("600965", "600966"):
            db.create_trade({
                "account_type": "real", "code": c_code, "name": f"持仓只读_{c_code}",
                "strategy": "V1", "buy_date": "2027-01-04", "buy_price": 14.0,
                "shares": 200, "soft_stop": 13.3, "hard_stop": 13.0, "target_price": 15.0,
            })

        # Case A: 600965 ALREADY has official forecasts frozen at 09:15 by scheduler!
        pre_open = dt.datetime(2027, 1, 6, 9, 15, 0, tzinfo=md.BJ_TZ)
        frz = mi.predict_parallel_t1_t3(
            "600965", bars_05, index_bars=bars_05, mkt_up_ratio=0.52,
            clock_fn=lambda: pre_open, persist_frozen=True,
        )
        self.assertTrue(frz["ok"])
        self.assertGreater(frz["new_frozen_count"], 0)
        with db.get_conn() as c:
            cnt_65_before = c.execute("SELECT COUNT(*) FROM daily_model_forecasts WHERE code='600965'").fetchone()[0]

        q65 = {"code": "600965", "price": 14.10, "bid1": 14.09, "ask1": 14.10, "open": 14.05, "high": 14.20, "low": 13.95, "is_live": True, "time": "20270106101500"}
        now_1015 = dt.datetime(2027, 1, 6, 10, 15, 0, tzinfo=md.BJ_TZ)
        with patch.object(md, "load_stock_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_05, False)):
            for _ in range(3):
                out65 = ho.holding_conditional_outlook(
                    "600965", quote=q65, account_type="real", day="2027-01-06", clock_fn=lambda: now_1015,
                )
                tmp65 = out65["trained_model_parallel"]
                self.assertTrue(tmp65["ok"])
                self.assertTrue(tmp65["read_only_panel"])
                self.assertEqual(tmp65["new_frozen_count"], 0)
                self.assertGreater(tmp65["reused_frozen_count"], 0)
                for h_obj in tmp65["horizons"].values():
                    self.assertEqual(h_obj["record_class"], "official_forward")
                    for m_obj in h_obj["models"].values():
                        self.assertTrue(m_obj["frozen_from_db"])
                        self.assertEqual(m_obj["frozen_at"], "2027-01-06 09:15:00")
        with db.get_conn() as c:
            cnt_65_after = c.execute("SELECT COUNT(*) FROM daily_model_forecasts WHERE code='600965'").fetchone()[0]
        self.assertEqual(cnt_65_before, cnt_65_after, "Refreshing holding panel MUST NOT add extra DB rows!")

        # Case B: 600966 has NO frozen forecasts in DB yet; refreshing 3 times (including crossing 09:24 -> 09:26!)
        #         MUST NEVER write ANY official forecast row to SQLite!
        ticks_cross = iter([
            dt.datetime(2027, 1, 6, 9, 24, 40, tzinfo=md.BJ_TZ),
            dt.datetime(2027, 1, 6, 9, 24, 50, tzinfo=md.BJ_TZ),
            dt.datetime(2027, 1, 6, 9, 25, 10, tzinfo=md.BJ_TZ),
        ])
        after_cut = dt.datetime(2027, 1, 6, 9, 25, 30, tzinfo=md.BJ_TZ)
        q66 = dict(q65, code="600966", time="20270106092440")
        with patch.object(md, "load_stock_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_05, False)):
            for _ in range(3):
                out66 = ho.holding_conditional_outlook(
                    "600966", quote=q66, account_type="real", day="2027-01-06",
                    clock_fn=lambda: next(ticks_cross, after_cut),
                )
                tmp66 = out66["trained_model_parallel"]
                self.assertTrue(tmp66["ok"])
                self.assertTrue(tmp66["read_only_panel"])
                self.assertFalse(tmp66["persist_frozen"])
                self.assertEqual(tmp66["new_frozen_count"], 0)
        with db.get_conn() as c:
            cnt_66 = c.execute("SELECT COUNT(*) FROM daily_model_forecasts WHERE code='600966'").fetchone()[0]
        self.assertEqual(cnt_66, 0, "Holding panel refresh on unfrozen stock MUST write ZERO rows to SQLite!")

    # ------------------------------------------------------------------
    # Item 2B: Unified live clock_fn & pre-write 09:25 cutoff across ALL official write entries
    # ------------------------------------------------------------------
    def test_04_unified_live_clock_recheck_crossing_0925_cutoff_all_write_entries(self):
        bars_05 = _make_verified_raw_bars(80, "2027-01-05", base=16.0)

        # (a) Direct predict_parallel_t1_t3 crossing 09:24:45 -> 09:25:10 right before SQLite write!
        ticks_direct = iter([
            dt.datetime(2027, 1, 6, 9, 24, 30, tzinfo=md.BJ_TZ),  # ref_now
            dt.datetime(2027, 1, 6, 9, 24, 35, tzinfo=md.BJ_TZ),  # T+1_open gen
            dt.datetime(2027, 1, 6, 9, 24, 40, tzinfo=md.BJ_TZ),  # T+1_close gen
            dt.datetime(2027, 1, 6, 9, 24, 45, tzinfo=md.BJ_TZ),  # T+2_close gen
            dt.datetime(2027, 1, 6, 9, 24, 50, tzinfo=md.BJ_TZ),  # T+3_close gen
        ])
        write_092510 = dt.datetime(2027, 1, 6, 9, 25, 10, tzinfo=md.BJ_TZ)
        res_dir = mi.predict_parallel_t1_t3(
            "600967", bars_05, index_bars=bars_05, mkt_up_ratio=0.52,
            clock_fn=lambda: next(ticks_direct, write_092510), persist_frozen=True,
        )
        self.assertTrue(res_dir["ok"])
        self.assertGreater(res_dir["late_forecast_count"], 0)
        for h_obj in res_dir["horizons"].values():
            self.assertEqual(h_obj["record_class"], "late_forecast")
            self.assertFalse(h_obj["forward_eligible"])
            for m_obj in h_obj["models"].values():
                self.assertEqual(m_obj["frozen_at"], "2027-01-06 09:25:10")
                self.assertEqual(m_obj["record_class"], "late_forecast")
                self.assertFalse(m_obj["forward_eligible"])
        with db.get_conn() as c:
            rows_67 = [dict(r) for r in c.execute("SELECT * FROM daily_model_forecasts WHERE code='600967'").fetchall()]
            aud_67 = {r[0]: r[1] for r in c.execute("SELECT prediction_id, audit_status FROM daily_forecast_audit").fetchall()}
        self.assertGreater(len(rows_67), 0)
        for r in rows_67:
            self.assertEqual(r["frozen_at"], "2027-01-06 09:25:10")
            self.assertEqual(r["record_class"], "late_forecast")
            self.assertEqual(int(r["forward_eligible"]), 0)
            self.assertEqual(aud_67.get(r["prediction_id"]), "excluded_late_forecast")

        # (b) Scheduler run_forecast_cycle crossing 09:24:50 -> 09:25:15 via live clock_fn!
        sched_calls = {"n": 0}
        def _sched_cross_clock():
            sched_calls["n"] += 1
            # First few calls (cycle start, audit, load, gen) are before 09:25; SQLite write crosses 09:25:15!
            if sched_calls["n"] <= 9:
                return dt.datetime(2027, 1, 6, 9, 24, 40 + min(15, sched_calls["n"]), tzinfo=md.BJ_TZ)
            return dt.datetime(2027, 1, 6, 9, 25, 15, tzinfo=md.BJ_TZ)

        with patch.object(md, "load_stock_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={}):
            fsched.run_forecast_cycle(
                codes_override=["600968"], quotes_override={}, samples_override=[], clock_fn=_sched_cross_clock,
            )
        with db.get_conn() as c:
            rows_68 = [dict(r) for r in c.execute("SELECT * FROM daily_model_forecasts WHERE code='600968'").fetchall()]
            ev_68 = {r[0] for r in c.execute("SELECT outcome FROM daily_forecast_events WHERE code='600968'").fetchall()}
        self.assertGreater(len(rows_68), 0)
        for r in rows_68:
            self.assertEqual(r["frozen_at"], "2027-01-06 09:25:15")
            self.assertEqual(r["record_class"], "late_forecast")
            self.assertEqual(int(r["forward_eligible"]), 0)
        self.assertEqual(ev_68, {"late_only"}, "Crossing 09:25 in scheduler MUST record late_only, NEVER frozen!")

        # (c) FastAPI GET /api/models/predict/600969 crossing 09:24:40 -> 09:25:20 via live clock_fn=now_beijing!
        api_calls = {"n": 0}
        def _api_cross_clock():
            api_calls["n"] += 1
            if api_calls["n"] <= 7:
                return dt.datetime(2027, 1, 6, 9, 24, 35 + api_calls["n"], tzinfo=md.BJ_TZ)
            return dt.datetime(2027, 1, 6, 9, 25, 20, tzinfo=md.BJ_TZ)

        with patch.object(main_app, "now_beijing", side_effect=_api_cross_clock), \
             patch.object(md, "load_stock_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_05, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={}):
            st_api, body_api = _asgi_get(main_app.app, "/api/models/predict/600969")
        self.assertEqual(st_api, 200)
        self.assertTrue(body_api["ok"])
        with db.get_conn() as c:
            rows_69 = [dict(r) for r in c.execute("SELECT * FROM daily_model_forecasts WHERE code='600969'").fetchall()]
        self.assertGreater(len(rows_69), 0)
        for r in rows_69:
            self.assertEqual(r["frozen_at"], "2027-01-06 09:25:20")
            self.assertEqual(r["record_class"], "late_forecast")
            self.assertEqual(int(r["forward_eligible"]), 0)

        # None of these crossed-09:25 rows may ever enter strict forward leaderboard!
        lb = mi.get_daily_model_leaderboard(cohort="forward_2027")
        self.assertEqual(lb["rows"], [])
        self.assertEqual(lb["cohorts_summary"]["forward_2027"]["frozen_n"], 0)


if __name__ == "__main__":
    unittest.main()
