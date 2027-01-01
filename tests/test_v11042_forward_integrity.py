"""v1.10.4.2 GPT Cross-Audit Stability & 2027 Forward-Integrity Dedicated Test Suite.

Covers P0-1..P0-6, P1-7..P1-10, P2-11..P2-13, and P3-14 multi-day browserless /
restart-recovery / concurrent holding-patrol-under-load invariants.
"""
from tests import isolation  # noqa: F401 - MUST be imported first for full DB/network isolation

import asyncio
import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app as main_app
import upgrade_inplace
from backend import (
    db,
    forecast_scheduler as fsched,
    holding_observations as ho,
    ledger,
    market_data as md,
    model_inference as mi,
    rolling_forecast as rf,
    storage,
    v1_research_chain as v1r,
)
from scripts import install_quant_deps


def _asgi_request(asgi_app, method: str, path: str, body: dict | None = None):
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    q_path, _, query = path.partition("?")
    headers = [(b"host", b"127.0.0.1:8765")]
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": q_path,
        "raw_path": q_path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8765),
    }
    sent = []
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    asyncio.run(asgi_app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(payload.decode("utf-8")) if payload else None


def _make_daily_bars(n: int, end_day: str, base: float = 12.0, step: float = 0.015) -> list[dict]:
    dates = []
    d = dt.date.fromisoformat(end_day)
    while len(dates) < n:
        ds = d.isoformat()
        if d.weekday() < 5 and db.is_valid_cn_trading_date(ds):
            dates.append(ds)
        d -= dt.timedelta(days=1)
    dates.reverse()
    out = []
    px = base
    for i, ds in enumerate(dates):
        px = round(max(1.0, px + step * (1 if i % 3 else -0.6)), 2)
        out.append({
            "date": ds,
            "open": round(px - 0.03, 2),
            "high": round(px + 0.09, 2),
            "low": round(px - 0.08, 2),
            "close": px,
            "volume": 50000 + i * 200,
            "confirmed_close": True,
            "price_basis": md.PRICE_BASIS_RAW,
            "source": "tencent_day_raw",
        })
    return out


class TestV11042ForwardIntegrity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_storage = db.STORAGE_DIR
        self._orig_db = db.DB_PATH
        db.STORAGE_DIR = self._tmp.name
        db.DB_PATH = os.path.join(self._tmp.name, "workbench.db")
        db.init_db()
        mi.ensure_schema()
        mi.clear_caches()
        md._FORECAST_DAILY_REFRESH_TS.clear()
        fsched._ACTIVE_VIEW_CODES.clear()
        fsched._RESEARCH_MINUTE_CANDIDATES.clear()

    def tearDown(self):
        mi.clear_caches()
        md._FORECAST_DAILY_REFRESH_TS.clear()
        db.STORAGE_DIR = self._orig_storage
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # P0-1: Strict anti-backfill & freeze-window enforcement
    # ------------------------------------------------------------------
    def test_01_p01_reject_1430_postclose_nextday_audit_and_sold_stock(self):
        """P0-1: 14:30 add, post-close backfill, next-day startup, mid-day model activation,
        non-destructive audit of legacy late rows, sold-stock verification, and rolling leaderboard gate."""
        bars_29 = _make_daily_bars(90, "2026-12-29", base=11.0)
        idx_29 = _make_daily_bars(90, "2026-12-29", base=3200.0)
        bars_30 = bars_29 + [{
            "date": "2026-12-30", "open": 11.4, "high": 11.7, "low": 11.2, "close": 11.55,
            "volume": 65000, "confirmed_close": True,
            "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw",
        }]

        # 1) 14:30 on 2026-12-30 adding stock 600801 (signal_date=2026-12-29):
        #    T+1_open (2026-12-30 09:30) MUST be rejected as expired_target; T+1..T+3_close MUST be late_forecast!
        res_1430 = mi.predict_parallel_t1_t3(
            "600801", bars_29, index_bars=idx_29,
            now_bj=dt.datetime(2026, 12, 30, 14, 30, 0, tzinfo=md.BJ_TZ),
            persist_frozen=True, enforce_fresh_daily=False,
        )
        self.assertTrue(res_1430["ok"])
        self.assertGreater(res_1430["expired_rejected_count"], 0, "14:30 MUST reject expired 09:30 T+1_open!")
        self.assertEqual(res_1430["horizons"]["T+1_open"]["record_class"], "expired_target")
        self.assertEqual(res_1430["horizons"]["T+1_open"]["models"], {})
        self.assertGreater(res_1430["late_forecast_count"], 0, "14:30 remaining horizons MUST be marked late_forecast!")
        self.assertEqual(res_1430["horizons"]["T+1_close"]["record_class"], "late_forecast")
        self.assertFalse(res_1430["horizons"]["T+1_close"]["forward_eligible"])

        # Verify matured on 2026-12-30 15:15 -> MUST NOT enter formal leaderboard!
        ver_late = mi.verify_matured_predictions(
            "600801", bars_30, now_bj=dt.datetime(2026, 12, 30, 15, 15, 0, tzinfo=md.BJ_TZ)
        )
        self.assertGreater(ver_late["verified"], 0)
        self.assertEqual(ver_late["verified_official"], 0, "Late forecasts MUST NEVER count as official verified!")
        lb_late = mi.get_daily_model_leaderboard()
        self.assertEqual(len(lb_late["rows"]), 0, "Late forecasts MUST be excluded from official leaderboard!")
        self.assertGreater(lb_late["excluded_counts"].get("late_forecast", 0), 0)

        # 2) Post-close 15:35 on 2026-12-30 with stale 2026-12-29 bars: MUST refuse fabricating today's close score!
        res_post = mi.predict_parallel_t1_t3(
            "600802", bars_29, index_bars=idx_29,
            now_bj=dt.datetime(2026, 12, 30, 15, 35, 0, tzinfo=md.BJ_TZ),
            persist_frozen=True, enforce_fresh_daily=False,
        )
        self.assertEqual(res_post["horizons"]["T+1_open"]["record_class"], "expired_target")
        self.assertEqual(res_post["horizons"]["T+1_close"]["record_class"], "expired_target")
        self.assertEqual(res_post["horizons"]["T+1_close"]["models"], {})

        # 3) Next-day startup (2026-12-31 09:10) with 2026-12-29 bars -> backfill / expired, zero official_forward!
        res_next = mi.predict_parallel_t1_t3(
            "600803", bars_29, index_bars=idx_29,
            now_bj=dt.datetime(2026, 12, 31, 9, 10, 0, tzinfo=md.BJ_TZ),
            persist_frozen=True, enforce_fresh_daily=False, run_mode="research_backfill",
        )
        for hk in ("T+1_open", "T+1_close", "T+2_close", "T+3_close"):
            self.assertFalse(res_next["horizons"][hk].get("forward_eligible", False))

        # 4) Legitimate official freeze at 2026-12-29 15:30 -> sold stock still verifies & enters leaderboard!
        tr = db.create_trade({
            "account_type": "real", "code": "600804", "name": "正窗测试",
            "buy_date": "2026-12-28", "buy_price": 11.0, "shares": 100, "hard_stop": 10.2,
        })
        res_ok = mi.predict_parallel_t1_t3(
            "600804", bars_29, index_bars=idx_29,
            now_bj=dt.datetime(2026, 12, 29, 15, 30, 0, tzinfo=md.BJ_TZ),
            persist_frozen=True, enforce_fresh_daily=False,
        )
        self.assertGreater(res_ok["new_frozen_count"], 0)
        self.assertEqual(res_ok["horizons"]["T+1_close"]["record_class"], "official_forward")
        self.assertTrue(res_ok["horizons"]["T+1_close"]["forward_eligible"])
        # Sell stock BEFORE maturity -> pending forecast MUST STILL be verified!
        db.close_trade(tr["id"], {"sell_date": "2026-12-30", "sell_price": 11.5, "sell_shares": 100})
        self.assertIn("600804", mi.list_pending_codes())
        ver_ok = mi.verify_matured_predictions(
            "600804", bars_30, now_bj=dt.datetime(2026, 12, 30, 15, 15, 0, tzinfo=md.BJ_TZ)
        )
        self.assertGreaterEqual(ver_ok["verified_official"], 4)
        lb_ok = mi.get_daily_model_leaderboard()
        self.assertTrue(any(r["verified_n"] >= 1 for r in lb_ok["rows"]))

        # 5) Non-destructive audit of pre-existing suspicious DB row (generated_at=14:30 mistakenly marked official_forward)
        with db.get_conn() as c:
            c.execute(
                """INSERT INTO daily_model_forecasts (
                    prediction_id, code, generated_at, info_cutoff, data_source_date, anchor_time,
                    target_date, target_time, horizon, model_name, model_version, feature_version,
                    feature_mode, input_fingerprint, data_sha256, ref_price, pred_price,
                    pred_low80, pred_high80, pred_low90, pred_high90, band_method, model_status,
                    verify_status, actual_price, abs_error, sq_error, in_80, in_90, interval_score_80, direction_hit,
                    verified_at, record_class, forward_eligible
                ) VALUES (
                    'suspicious_legacy_1', '600805', '2026-12-30 14:30:00', '2026-12-29 15:00:00', '2026-12-29',
                    '2026-12-29 15:00:00', '2026-12-30', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041-18f',
                    'full_18f', 'fp', 'sha', 10.0, 10.1, 9.8, 10.4, 9.6, 10.6, 'vol_normalized_conformal',
                    'experimental_research', 'verified', 10.1, 0.0, 0.0, 1, 1, 0.6, 1, '2026-12-30 15:10:00',
                    'official_forward', 1
                )"""
            )
            c.commit()
        aud = mi.audit_existing_forecasts()
        self.assertGreaterEqual(aud["newly_audited"], 1)
        with db.get_conn() as c:
            row = c.execute(
                "SELECT record_class, forward_eligible, audit_status FROM daily_model_forecasts WHERE prediction_id='suspicious_legacy_1'"
            ).fetchone()
            audit_cnt = c.execute(
                "SELECT COUNT(*) FROM daily_forecast_audit WHERE prediction_id='suspicious_legacy_1'"
            ).fetchone()[0]
        self.assertIsNotNone(row, "Audited row MUST be preserved verbatim, never deleted or overwritten!")
        self.assertEqual(audit_cnt, 1)
        # Verify leaderboard excludes the audited row via daily_forecast_audit!
        lb_aud = mi.get_daily_model_leaderboard()
        self.assertGreaterEqual(lb_aud["excluded_counts"]["audited_table"], 1)

        # 6) Rolling forecast leaderboard independently rejects out-of-window rows (issued_at > target_at)
        rf.ensure_schema()
        with db.get_conn() as c:
            c.execute(
                """INSERT INTO rolling_predictions (
                    pred_id, code, trade_date, horizon_min, tier, model_name, model_version,
                    issued_at, data_cutoff_time, target_time, ref_price, pred_price, pred_low, pred_high,
                    run_mode, status, actual_price, abs_error, baseline_abs_error, in_band
                ) VALUES (
                    'bad_roll_1', '600806', '2026-12-30', 5, 'intraday_rolling', 'ewma_log_return', 'v1',
                    '2026-12-30 14:55:00', '10:00', '10:05', 10.0, 10.05, 9.95, 10.15,
                    'live', 'verified', 10.05, 0.0, 0.05, 1
                )"""
            )
            c.commit()
        rlb = rf.compute_leaderboard(window_days=30, code="600806")
        h5_rows = [x for x in rlb["horizons"] if x.get("horizon_min") == 5]
        self.assertTrue(len(h5_rows) >= 1)
        self.assertTrue(all(int(x.get("sample_count", 0)) == 0 for x in h5_rows), f"Rolling leaderboard MUST exclude post-target rows: {h5_rows}")

    # ------------------------------------------------------------------
    # P0-2: Daily bar freshness, adjustment basis mismatch, suspension vs retry
    # ------------------------------------------------------------------
    def test_02_p02_stale_daily_refresh_basis_mismatch_suspension_and_retry(self):
        """P0-2: Stale local CSV triggers rate-limited refresh; failed refresh -> stale_data;
        >2.5% basis mismatch rejected; temporary missing -> missing_data_retry -> later verified;
        confirmed suspension -> unobservable_suspended."""
        bars_28 = _make_daily_bars(80, "2026-12-28", base=15.0)
        bars_30 = bars_28 + [
            {"date": "2026-12-29", "open": 15.2, "high": 15.4, "low": 15.0, "close": 15.3, "volume": 60000, "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw"},
            {"date": "2026-12-30", "open": 15.3, "high": 15.6, "low": 15.2, "close": 15.5, "volume": 65000, "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw"},
        ]
        now_30_post = dt.datetime(2026, 12, 30, 15, 30, 0, tzinfo=md.BJ_TZ)

        # Case A: remote returns empty -> source_error, predict_parallel refuses pretending today's prediction!
        with patch.object(md, "load_stock_bars", return_value=(bars_28, False)), \
             patch.object(md, "fetch_tencent_daily_bars", return_value=[]):
            meta = md.load_stock_bars_for_forecast("600811", now_bj=now_30_post, allow_remote_refresh=True)
        self.assertFalse(meta["fresh"])
        self.assertEqual(meta["status"], "source_error")
        self.assertEqual(meta["expected_date"], "2026-12-30")
        res_stale = mi.predict_parallel_t1_t3(
            "600811", meta["bars"], now_bj=now_30_post, persist_frozen=True, enforce_fresh_daily=True
        )
        self.assertFalse(res_stale["ok"])
        self.assertEqual(res_stale["reason_code"], "stale_data")

        # Case B: remote returns conflicting adjustment basis (>10% discrepancy on overlapping dates) -> rejected!
        md._FORECAST_DAILY_REFRESH_TS.clear()
        bad_remote = [dict(r, close=round(r["close"] * 0.70, 2), open=round(r["open"] * 0.70, 2),
                           high=round(r["high"] * 0.70, 2), low=round(r["low"] * 0.70, 2)) for r in bars_30[-15:]]
        with patch.object(md, "load_stock_bars", return_value=(bars_28, False)), \
             patch.object(md, "fetch_tencent_daily_bars", return_value=bad_remote):
            meta_bad = md.load_stock_bars_for_forecast("600811", now_bj=now_30_post, allow_remote_refresh=True)
        self.assertFalse(meta_bad["fresh"])
        self.assertEqual(meta_bad["status"], "basis_mismatch")

        # Case C: remote returns basis-consistent fresh bars -> refreshed_live!
        md._FORECAST_DAILY_REFRESH_TS.clear()
        with patch.object(md, "load_stock_bars", return_value=(bars_28, False)), \
             patch.object(md, "fetch_tencent_daily_bars", return_value=bars_30[-15:]):
            meta_ok = md.load_stock_bars_for_forecast("600811", now_bj=now_30_post, allow_remote_refresh=True)
        self.assertTrue(meta_ok["fresh"])
        self.assertEqual(meta_ok["status"], "refreshed_live")
        self.assertEqual(meta_ok["bars"][-1]["date"], "2026-12-30")

        # Case D: Demo data strictly rejected (on stock with no verified raw cache)!
        with patch.object(md, "load_stock_bars", return_value=(bars_30, True)):
            meta_demo = md.load_stock_bars_for_forecast("600819", now_bj=now_30_post, allow_remote_refresh=False)
        self.assertFalse(meta_demo["fresh"])
        self.assertEqual(meta_demo["status"], "demo_rejected")

        # Case E: Missing bar on target_date -> missing_data_retry (still pending!) -> later arrives -> verified!
        mi.predict_parallel_t1_t3(
            "600812", bars_28, index_bars=bars_28, now_bj=dt.datetime(2026, 12, 28, 15, 30, 0, tzinfo=md.BJ_TZ),
            persist_frozen=True, enforce_fresh_daily=False,
        )
        ver_miss = mi.verify_matured_predictions(
            "600812", bars_28, now_bj=dt.datetime(2026, 12, 29, 15, 20, 0, tzinfo=md.BJ_TZ)
        )
        self.assertGreater(ver_miss["missing_data_retry"], 0)
        self.assertIn("600812", mi.list_pending_codes(), "missing_data_retry MUST stay eligible for re-verification!")
        # Real bar arrives later -> verified cleanly!
        ver_recover = mi.verify_matured_predictions(
            "600812", bars_30, now_bj=dt.datetime(2026, 12, 29, 16, 0, 0, tzinfo=md.BJ_TZ)
        )
        self.assertGreaterEqual(ver_recover["verified_official"], 4)

        # Case F: Confirmed suspension (volume=0 bar) -> unobservable_suspended (distinct from missing_data_retry)
        mi.predict_parallel_t1_t3(
            "600813", bars_28, index_bars=bars_28, now_bj=dt.datetime(2026, 12, 28, 15, 30, 0, tzinfo=md.BJ_TZ),
            persist_frozen=True, enforce_fresh_daily=False,
        )
        bars_susp = bars_28 + [{"date": "2026-12-29", "open": 15.0, "high": 15.0, "low": 15.0, "close": 15.0, "volume": 0, "suspended": True}]
        ver_susp = mi.verify_matured_predictions(
            "600813", bars_susp, now_bj=dt.datetime(2026, 12, 29, 15, 20, 0, tzinfo=md.BJ_TZ)
        )
        self.assertGreater(ver_susp["unobservable"], 0)

    # ------------------------------------------------------------------
    # P0-3: Windows quant installer, version locks & untrusted PKL guard
    # ------------------------------------------------------------------
    def test_03_p03_windows_installer_bat_safety_and_untrusted_pkl_guard(self):
        """P0-3: No unquoted CMD '>' in 安装量化依赖.bat; manifest-locked specs; untrusted PKL rejected."""
        repo = Path(__file__).resolve().parent.parent
        bat = (repo / "安装量化依赖.bat").read_text(encoding="utf-8")
        for line in bat.splitlines():
            low = line.strip().lower()
            if "pip install" in low:
                self.assertNotIn(">=", low, "安装量化依赖.bat MUST NOT run raw unquoted pip install with >=!")
        self.assertIn("install_quant_deps.py", bat)

        # Manifest-locked minor-version specs (safe against major/minor pickle ABI drift)
        specs, _manifest = install_quant_deps.build_locked_specs()
        self.assertTrue(any("scikit-learn>=1.8." in s and "<1.9.0" in s for s in specs), specs)
        self.assertTrue(any("lightgbm>=4.7." in s and "<4.8.0" in s for s in specs), specs)

        # Untrusted PKL guard: tamper manifest artifacts.pkl_sha256 -> load_model_bundle MUST refuse PKL!
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src_dir = repo / "docs" / "reports" / "v11041" / "models"
            for fn in ("manifest.json", "v11041_ridge_and_bands.json", "v11041_daily_models.pkl"):
                (td_p / fn).write_bytes((src_dir / fn).read_bytes())
            man = json.loads((td_p / "manifest.json").read_text(encoding="utf-8"))
            man["artifacts"]["pkl_sha256"] = "0" * 64
            (td_p / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
            mi.clear_caches()
            b = mi.load_model_bundle(model_dir=td_p, force_reload=True)
            self.assertFalse(b["pkl_sha_ok"])
            self.assertIsNone(b["pkl_bundle"], "Tampered PKL MUST NEVER be loaded!")
        mi.clear_caches()

        # Self-check reports truthful smoke status for all 4 models
        sc = mi.dependency_self_check(run_smoke_predict=True)
        self.assertTrue(sc["smoke_predict"]["ok"])
        self.assertIn("naive_persistence", sc["smoke_predict"]["models_executed"])
        self.assertIn("ridge", sc["smoke_predict"]["models_executed"])
        for m in ("naive_persistence", "ridge", "gbr_l1", "lightgbm_l1"):
            self.assertIn(m, sc["per_model_status"])

    # ------------------------------------------------------------------
    # P0-4: Upgrade from v1.10.4.1 table name fix, missing-table error & rollback
    # ------------------------------------------------------------------
    def test_04_p04_upgrade_from_v11041_hashing_missing_table_and_rollback(self):
        """P0-4: Verify v1_research_signal_states hashed before/after, missing core table raises explicit error,
        and active rollback preserves post-upgrade trades safely."""
        repo = Path(__file__).resolve().parent.parent
        self.assertEqual(storage.VERSION, "1.8.0")
        hashed_names = {t for t, _ in upgrade_inplace.HASHED_TABLES}
        self.assertIn("v1_research_signal_states", hashed_names)
        self.assertNotIn("v1_research_signal_state", hashed_names)
        self.assertIn("daily_forecast_audit", hashed_names)
        self.assertIn("scripts", upgrade_inplace.PROGRAM_ITEMS)

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            old_app = td_p / "old_v11041"
            data_home = td_p / "user_data"
            old_app.mkdir()
            data_home.mkdir()
            (old_app / "app.py").write_text("# old v1.10.4.1\n", encoding="utf-8")
            (old_app / "data_home.txt").write_text(str(data_home), encoding="utf-8")
            (data_home / "storage_meta.json").write_text(json.dumps({"ledger_id": "lid-v11041-test", "version": "1.8.0"}), encoding="utf-8")

            old_db = data_home / "workbench.db"
            orig_s, orig_d = db.STORAGE_DIR, db.DB_PATH
            try:
                db.STORAGE_DIR, db.DB_PATH = str(data_home), str(old_db)
                db.init_db()
                v1r.ensure_state_schema()
                mi.ensure_schema()
                db.create_trade({
                    "account_type": "real", "code": "600820", "name": "升级验证",
                    "buy_date": "2026-12-28", "buy_price": 10.0, "shares": 100, "hard_stop": 9.3,
                })
                with db.get_conn() as c:
                    c.execute(
                        "INSERT INTO v1_research_signal_states(trade_date, code, source, last_stage, last_rank, cycle_id, last_price, formal_allowed, updated_at) VALUES('2026-12-30','600820','dynamic','NEAR_L5',2,1,10.05,0,'2026-12-30 10:00:00')"
                    )
                    c.commit()
            finally:
                db.STORAGE_DIR, db.DB_PATH = orig_s, orig_d

            # 1) Normal upgrade from v1.10.4.1 -> v1.10.4.2 MUST hash v1_research_signal_states & preserve all rows!
            rep = upgrade_inplace.upgrade_inplace(repo, old_app)
            self.assertTrue(rep["ok"])
            self.assertIn("v1_research_signal_states", rep["before"]["hashes"])
            self.assertEqual(rep["before"]["hashes"]["v1_research_signal_states"], rep["after"]["hashes"]["v1_research_signal_states"])
            self.assertIn("daily_forecast_audit", rep["after"]["counts"])
            self.assertTrue((old_app / "scripts" / "install_quant_deps.py").is_file())

            # 2) Missing expected core table MUST raise explicit error (no silent skip!)
            with sqlite3.connect(str(old_db)) as c:
                c.execute("DROP TABLE watchlist")
                c.commit()
            with self.assertRaises(RuntimeError) as ctx:
                upgrade_inplace.upgrade_inplace(repo, old_app)
            self.assertIn("预期核心表缺失", str(ctx.exception))

            # 3) Active rollback refuses wiping post-upgrade live trade when restore_db=True, AND program-only rollback preserves it cleanly!
            with sqlite3.connect(str(old_db)) as c:
                c.execute("INSERT INTO trades(account_type, code, name, buy_date, buy_price, shares, status, created_at, updated_at) VALUES('real','600821','新成交','2026-12-31',20.0,100,'open','2026-12-31 10:00:00','2026-12-31 10:00:00')")
                c.commit()
            with self.assertRaises(ValueError):
                upgrade_inplace.rollback_inplace(old_app, backup_dir=Path(rep["backup_dir"]), restore_db=True, check_port=False)
            rb = upgrade_inplace.rollback_inplace(old_app, backup_dir=Path(rep["backup_dir"]), restore_db=False, check_port=False)
            self.assertTrue(rb["ok"])
            self.assertTrue(Path(rb["preserved_before_rollback"]).is_dir())
            self.assertTrue(any("trades" in s for s in rb["post_upgrade_live_records_preserved"]))

    # ------------------------------------------------------------------
    # P0-5: All 5 research switches round-trip & UI presence + hard-stop isolation
    # ------------------------------------------------------------------
    def test_05_p05_five_research_switches_and_hard_stop_isolation(self):
        """P0-5: All 5 switches persist via /api/settings, exist in static/index.html,
        and turning them off NEVER weakens holding hard-stop protection."""
        st_put, put_body = _asgi_request(main_app.app, "PUT", "/api/settings", {
            "discovery": {"v1_research_enabled": False, "v1_research_external_push": True},
            "schedule": {
                "v1_research_signal_watch": True,
                "holding_exit_observation": True,
                "holding_add_observation": False,
            },
        })
        self.assertEqual(st_put, 200)
        self.assertFalse(put_body["settings"]["discovery"]["v1_research_enabled"])
        self.assertTrue(put_body["settings"]["discovery"]["v1_research_external_push"])
        self.assertTrue(put_body["settings"]["schedule"]["v1_research_signal_watch"])
        self.assertTrue(put_body["settings"]["schedule"]["holding_exit_observation"])
        self.assertFalse(put_body["settings"]["schedule"]["holding_add_observation"])

        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text(encoding="utf-8")
        for el_id in (
            "s_v1_research_enabled",
            "s_v1_research_signal_watch",
            "s_v1_research_external_push",
            "s_holding_exit_observation",
            "s_holding_add_observation",
            "researchSwitchSummaryBox",
        ):
            self.assertIn(f'id="{el_id}"', html)

        # Turning off ALL 5 research switches MUST NOT weaken hard-stop isolation!
        db.save_settings({
            "discovery": {"v1_research_enabled": False, "v1_research_external_push": False},
            "schedule": {"v1_research_signal_watch": False, "holding_exit_observation": False, "holding_add_observation": False},
        })
        tr = {"shares": 100, "buy_price": 10.0, "buy_fee": 5.0, "hard_stop": 9.3, "soft_stop": 9.6}
        self.assertEqual(ho.exit_observations(tr, 9.20, 9.40, 10.10, db.get_settings()["account"]), [])

    # ------------------------------------------------------------------
    # P0-6: Truthful scheduler counters (new vs reused) & write-failure degradation
    # ------------------------------------------------------------------
    def test_06_p06_truthful_scheduler_counters_and_write_failure_degraded(self):
        """P0-6: Run 1 reports new_frozen > 0 & reused == 0; Run 2 reports new_frozen == 0 & reused > 0;
        DB write failure sets write_failed > 0 and state_label == 'degraded'."""
        bars_29 = _make_daily_bars(90, "2026-12-29", base=12.5)
        idx_29 = _make_daily_bars(90, "2026-12-29", base=3200.0)
        db.create_trade({
            "account_type": "real", "code": "600830", "name": "计数校验",
            "buy_date": "2026-12-28", "buy_price": 12.5, "shares": 100, "hard_stop": 11.6,
        })
        pre_open = dt.datetime(2026, 12, 30, 9, 15, 0, tzinfo=md.BJ_TZ)

        with patch.object(md, "load_stock_bars", return_value=(bars_29, False)), \
             patch.object(md, "load_index_bars", return_value=(idx_29, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={"600830": {"name": "计数校验", "sector": "消费"}}):
            r1 = fsched.run_forecast_cycle(now_bj=pre_open)
            r2 = fsched.run_forecast_cycle(now_bj=pre_open)

        self.assertGreater(r1["actions"]["daily_model_new_frozen"], 0)
        self.assertEqual(r1["actions"]["daily_model_reused_frozen"], 0)
        self.assertEqual(r2["actions"]["daily_model_new_frozen"], 0, "Re-read rows MUST NOT inflate new_frozen!")
        self.assertGreater(r2["actions"]["daily_model_reused_frozen"], 0)

        # Inject write failure -> MUST mark degraded and count daily_model_write_failed!
        fake_fail = {
            "ok": False, "new_frozen_count": 0, "reused_frozen_count": 0,
            "expired_rejected_count": 0, "late_forecast_count": 0, "write_failed_count": 4,
            "per_model_status": {"ridge": {"active": True}},
        }
        with patch.object(md, "load_stock_bars", return_value=(bars_29, False)), \
             patch.object(md, "load_index_bars", return_value=(idx_29, False)), \
             patch.object(mi, "predict_parallel_t1_t3", return_value=fake_fail):
            r_err = fsched.run_forecast_cycle(now_bj=pre_open)
        self.assertEqual(r_err["actions"]["daily_model_write_failed"], 4)
        st = fsched.get_scheduler_status(with_stats=False)
        self.assertEqual(st["state_label"], "degraded")

    # ------------------------------------------------------------------
    # P1-7, P1-8, P1-9, P1-10: Feature-mode split, breadth, dynamic limit, online causal conformal
    # ------------------------------------------------------------------
    def test_07_p1_feature_mode_breadth_limits_and_causal_rolling_conformal(self):
        """P1-7..10: Separate full_18f vs degraded_17f_nobreadth; 20d/30d lifecycle gates;
        transparent breadth never caches negative; dynamic price limits; online causal rolling conformal >=40d."""
        # 1) Dynamic price limits
        self.assertAlmostEqual(mi._price_limit_pct("600519", "贵州茅台"), 0.10)
        self.assertAlmostEqual(mi._price_limit_pct("300750", "宁德时代"), 0.20)
        self.assertAlmostEqual(mi._price_limit_pct("688981", "中芯国际"), 0.20)
        self.assertAlmostEqual(mi._price_limit_pct("830799", "北交测试"), 0.30)
        self.assertAlmostEqual(mi._price_limit_pct("600001", "*ST测试"), 0.05)

        # 2) Transparent market breadth MUST NOT cache insufficient (ok=False) results
        mi.clear_caches()
        with patch.object(md, "list_local_stock_codes", return_value=[]):
            b_fail = mi.compute_real_market_breadth("2026-12-29")
            self.assertFalse(b_fail["ok"])
            self.assertIn("coverage_pct", b_fail)
            self.assertNotIn("2026-12-29", mi._BREADTH_CACHE, "Insufficient breadth MUST NOT be cached!")

        # 3) Online causal rolling conformal activates ONLY at >= 40 strictly prior matured trading days
        dates_50 = []
        d = dt.date(2026, 12, 28)
        while len(dates_50) < 46:
            if d.weekday() < 5 and db.is_valid_cn_trading_date(d.isoformat()):
                dates_50.append(d.isoformat())
            d -= dt.timedelta(days=1)
        dates_50.reverse()

        ev_str = "verified_raw_source:tencent_day_raw|confirmed_close=1|bars=80"
        with db.get_conn() as c:
            for idx_d in range(25):
                sd = dates_50[idx_d]
                td = dates_50[idx_d + 1]
                for code_s, fm in (("600840", "full_18f"), ("600841", "degraded_17f_nobreadth")):
                    for m_name in ("naive_persistence", "ridge"):
                        c.execute(
                            """INSERT INTO daily_model_forecasts (
                                prediction_id, code, generated_at, info_cutoff, data_source_date, anchor_time,
                                target_date, target_time, horizon, model_name, model_version, feature_version,
                                feature_mode, price_basis, price_basis_source, price_basis_evidence,
                                verify_price_basis, verify_price_basis_source,
                                input_fingerprint, data_sha256, ref_price, pred_price,
                                pred_low80, pred_high80, pred_low90, pred_high90, band_method, model_status, atr14_pct,
                                verify_status, actual_price, abs_error, sq_error, in_80, in_90, interval_score_80, direction_hit,
                                verified_at, record_class, forward_eligible
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                f"rc_{idx_d}_{code_s}_{m_name}_{fm}", code_s, f"{sd} 15:30:00", f"{sd} 15:00:00", sd,
                                f"{sd} 15:00:00", td, "15:00", "T+1_close", m_name, "v1.10.4.1", "v11041-18f",
                                fm, "raw_unadjusted", "tencent_day_raw", ev_str, "raw_unadjusted", "tencent_day_raw",
                                "fp", "sha", 10.0, 10.05 if m_name == "ridge" else 10.0,
                                9.7, 10.3, 9.5, 10.5, "vol_normalized_conformal", "experimental_research", 0.02,
                                "verified", 10.10, 0.05 if m_name == "ridge" else 0.10, 0.0025, 1, 1, 0.6, 1,
                                f"{td} 15:10:00", "official_forward", 1,
                            ),
                        )
            c.commit()

        # At 25 days: rolling conformal NOT ready yet, leaderboard separates full_18f vs degraded_17f_nobreadth, lifecycle == preliminary_watch!
        self.assertIsNone(mi._compute_causal_rolling_conformal_k("T+1_close", "ridge", "2026-12-29", 1))
        lb25 = mi.get_daily_model_leaderboard(window_days=60)
        modes = {r["feature_mode"] for r in lb25["rows"]}
        self.assertEqual(modes, {"full_18f", "degraded_17f_nobreadth"})
        ridge_full = next(r for r in lb25["rows"] if r["model_name"] == "ridge" and r["feature_mode"] == "full_18f")
        self.assertEqual(ridge_full["paired_days"], 25)
        self.assertEqual(ridge_full["lifecycle"], "preliminary_watch")
        self.assertIn("hit_1c", ridge_full)
        self.assertIn("rel_hit_025", ridge_full)
        self.assertIn("prediction_coverage_pct", ridge_full)

        # Add 18 more strictly prior matured days (total 43 >= 40!) -> rolling conformal MUST activate, lifecycle == candidate_verified!
        with db.get_conn() as c:
            for idx_d in range(25, 43):
                sd = dates_50[idx_d]
                td = dates_50[idx_d + 1]
                for m_name in ("naive_persistence", "ridge"):
                    c.execute(
                        """INSERT INTO daily_model_forecasts (
                            prediction_id, code, generated_at, info_cutoff, data_source_date, anchor_time,
                            target_date, target_time, horizon, model_name, model_version, feature_version,
                            feature_mode, price_basis, price_basis_source, price_basis_evidence,
                            verify_price_basis, verify_price_basis_source,
                            input_fingerprint, data_sha256, ref_price, pred_price,
                            pred_low80, pred_high80, pred_low90, pred_high90, band_method, model_status, atr14_pct,
                            verify_status, actual_price, abs_error, sq_error, in_80, in_90, interval_score_80, direction_hit,
                            verified_at, record_class, forward_eligible
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            f"rc_{idx_d}_600840_{m_name}_full_18f", "600840", f"{sd} 15:30:00", f"{sd} 15:00:00", sd,
                            f"{sd} 15:00:00", td, "15:00", "T+1_close", m_name, "v1.10.4.1", "v11041-18f",
                            "full_18f", "raw_unadjusted", "tencent_day_raw", ev_str, "raw_unadjusted", "tencent_day_raw",
                            "fp", "sha", 10.0, 10.05 if m_name == "ridge" else 10.0,
                            9.7, 10.3, 9.5, 10.5, "vol_normalized_conformal", "experimental_research", 0.02,
                            "verified", 10.10, 0.05 if m_name == "ridge" else 0.10, 0.0025, 1, 1, 0.6, 1,
                            f"{td} 15:10:00", "official_forward", 1,
                        ),
                    )
            c.commit()

        rc_info = mi._compute_causal_rolling_conformal_k("T+1_close", "ridge", "2026-12-29", 1)
        self.assertIsNotNone(rc_info, "Causal rolling conformal MUST activate once >=40 prior matured days exist!")
        self.assertEqual(rc_info["band_method"], "online_causal_rolling_conformal")
        self.assertGreaterEqual(rc_info["calibration_days"], 40)
        self.assertLess(rc_info["calibration_cutoff"], "2026-12-29")

        lb43 = mi.get_daily_model_leaderboard(window_days=60, feature_mode="full_18f")
        ridge_43 = next(r for r in lb43["rows"] if r["model_name"] == "ridge")
        self.assertEqual(ridge_43["lifecycle"], "candidate_verified")

    # ------------------------------------------------------------------
    # P2-11, P2-12, P2-13: Personal replay, 60m holding card, minute protocol
    # ------------------------------------------------------------------
    def test_08_p2_personal_replay_holding_60m_card_and_minute_protocol(self):
        """P2-11..13: One-click personal replay with buy-day float gain/loss & missing-minute honesty,
        holding outlook 5/15/30/60m + trend + invalidation, and pre-registered minute protocol."""
        tr = db.create_trade({
            "account_type": "real", "code": "600850", "name": "复盘验证",
            "buy_date": "2026-12-22", "buy_price": 10.0, "shares": 100, "hard_stop": 9.3,
        })
        db.close_trade(tr["id"], {"sell_date": "2026-12-23", "sell_price": 10.5, "sell_shares": 100})
        st_rep, rep = _asgi_request(main_app.app, "GET", "/api/journal/personal-replay?account_type=real&since_date=2026-12-15")
        self.assertEqual(st_rep, 200)
        self.assertEqual(rep["since_date"], "2026-12-15")
        self.assertEqual(rep["allocation_count"], 1)
        self.assertEqual(rep["rows"][0]["buy_day_intraday"]["status"], "minute_data_missing")
        self.assertIn("fee_to_gross_profit_pct", rep["personal_summary"])
        self.assertIn("buy_day_minute_missing_count", rep["personal_summary"])

        # 2) P2-12: Holding outlook card with 5/15/30/60m, diluted cost, soft stop, trend & invalidation
        bars_29 = _make_daily_bars(90, "2026-12-29", base=10.0)
        db.create_trade({
            "account_type": "real", "code": "600851", "name": "持仓卡片",
            "buy_date": "2026-12-28", "buy_price": 10.2, "shares": 200, "hard_stop": 9.5, "soft_stop": 9.8,
        })
        with patch.object(md, "load_stock_bars", return_value=(bars_29, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_29, False)):
            out = ho.holding_conditional_outlook(
                "600851", quote={"price": 10.5, "bid1": 10.49, "ask1": 10.51, "time": "20261230101500"},
                day="2026-12-30", account_type="real",
                now_bj=dt.datetime(2026, 12, 30, 10, 15, 30, tzinfo=md.BJ_TZ),
            )
        self.assertTrue(out["ok"])
        for h in ("5", "15", "30", "60"):
            self.assertIn(h, out["short_horizon_5_15_30_60m"])
        self.assertIn("trend_status", out["structure"])
        self.assertIn("invalidation_condition", out["structure"])
        self.assertEqual(out["aggregate"]["strictest_soft_stop"], 9.8)

        # Paper ledger isolation check on same stock
        out_paper = ho.holding_conditional_outlook("600851", account_type="paper")
        self.assertFalse(out_paper["has_position"])

        # 3) P2-13: Minute playbook protocol endpoint honestly marks pending_real_minute_data when < 30 days
        st_mp, mp = _asgi_request(main_app.app, "GET", "/api/quant-research/minute-protocol")
        self.assertEqual(st_mp, 200)
        self.assertEqual(len(mp["hypotheses"]), 8)
        self.assertEqual(mp["readiness_status"], "pending_real_minute_data")
        self.assertIn("real_trade_sample", mp["evidence_separation_rules"])
        self.assertIn("strategy_backtest", mp["evidence_separation_rules"])
        self.assertIn("historical_price_touch_stats", mp["evidence_separation_rules"])

    # ------------------------------------------------------------------
    # P3-14: Multi-day browserless run, restart recovery & holding patrol under load
    # ------------------------------------------------------------------
    def test_09_p3_multiday_browserless_restart_recovery_and_patrol_under_load(self):
        """P3-14: 3 consecutive trading days with NO browser open, simulated process restart
        between days, and concurrent background research load alongside fast holding patrol."""
        bars_25 = _make_daily_bars(85, "2026-12-25", base=14.0)
        bars_28 = bars_25 + [{"date": "2026-12-28", "open": 14.3, "high": 14.6, "low": 14.1, "close": 14.45, "volume": 62000, "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw"}]
        bars_29 = bars_28 + [{"date": "2026-12-29", "open": 14.5, "high": 14.8, "low": 14.3, "close": 14.65, "volume": 68000, "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw"}]
        bars_30 = bars_29 + [{"date": "2026-12-30", "open": 14.7, "high": 15.0, "low": 14.5, "close": 14.85, "volume": 72000, "confirmed_close": True, "price_basis": md.PRICE_BASIS_RAW, "source": "tencent_day_raw"}]

        db.create_trade({
            "account_type": "real", "code": "600860", "name": "多日长跑",
            "buy_date": "2026-12-25", "buy_price": 14.2, "shares": 100, "hard_stop": 13.2,
        })

        # Day 1 (2026-12-28): pre-open freeze (signal=2026-12-25) -> post-close verify + freeze next (signal=2026-12-28)!
        with patch.object(md, "load_stock_bars", return_value=(bars_25, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_25, False)):
            d1_pre = fsched.run_forecast_cycle(now_bj=dt.datetime(2026, 12, 28, 9, 15, 0, tzinfo=md.BJ_TZ))
        self.assertGreater(d1_pre["actions"]["daily_model_new_frozen"], 0)
        mi.clear_caches()
        with patch.object(md, "load_stock_bars", return_value=(bars_28, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_28, False)):
            d1_post = fsched.run_forecast_cycle(now_bj=dt.datetime(2026, 12, 28, 15, 15, 0, tzinfo=md.BJ_TZ))
        self.assertGreaterEqual(d1_post["actions"]["daily_model_verified"], 4)
        self.assertGreater(d1_post["actions"]["daily_model_new_frozen"], 0, "15:15 close window freezes next day!")

        # Day 2 (2026-12-29) after simulated restart: 09:15 reuses 15:15 frozen rows truthfully without double counting!
        mi.clear_caches()
        with patch.object(md, "load_stock_bars", return_value=(bars_28, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_28, False)):
            d2_pre = fsched.run_forecast_cycle(now_bj=dt.datetime(2026, 12, 29, 9, 15, 0, tzinfo=md.BJ_TZ))
        self.assertEqual(d2_pre["actions"]["daily_model_new_frozen"], 0)
        self.assertGreater(d2_pre["actions"]["daily_model_reused_frozen"], 0)
        with patch.object(md, "load_stock_bars", return_value=(bars_29, False)), \
             patch.object(md, "load_index_bars", return_value=(bars_29, False)):
            d2_post = fsched.run_forecast_cycle(now_bj=dt.datetime(2026, 12, 29, 15, 15, 0, tzinfo=md.BJ_TZ))
        self.assertGreaterEqual(d2_post["actions"]["daily_model_verified"], 6)

        # Day 3 (2026-12-30) after restart + concurrent background forecast load while holding patrol runs!
        patrol_latencies = []
        stop_bg = threading.Event()

        def _bg_load():
            while not stop_bg.is_set():
                mi.get_verification_counts()
                mi.get_daily_model_leaderboard(window_days=30)
                time.sleep(0.01)

        t_bg = threading.Thread(target=_bg_load, daemon=True)
        t_bg.start()
        try:
            with patch.object(md, "load_stock_bars", return_value=(bars_30, False)), \
                 patch.object(md, "load_index_bars", return_value=(bars_30, False)):
                for _ in range(15):
                    t0 = time.perf_counter()
                    pos = ledger.positions("2026-12-30", {"600860": {"price": 13.10, "bid1": 13.09}}, kind="real")
                    patrol_latencies.append((time.perf_counter() - t0) * 1000.0)
                    self.assertEqual(len(pos), 1)
                d3_post = fsched.run_forecast_cycle(now_bj=dt.datetime(2026, 12, 30, 15, 15, 0, tzinfo=md.BJ_TZ))
        finally:
            stop_bg.set()
            t_bg.join(timeout=3.0)

        self.assertGreaterEqual(d3_post["actions"]["daily_model_verified"], 6)
        self.assertLess(max(patrol_latencies), 200.0, f"Holding patrol blocked by background load: max={max(patrol_latencies):.1f}ms")
        lb = mi.get_daily_model_leaderboard(window_days=30)
        self.assertTrue(any(r["paired_days"] >= 2 for r in lb["rows"]), lb["rows"])


if __name__ == "__main__":
    unittest.main()
