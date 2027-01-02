"""v1.10.4.3 Small-Scope Data Integrity Hotfix — Dedicated 6-Item Regression Suite.

Covers every single item from the v1.10.4.3 hotfix specification:
1. True forecast generation & freeze timestamps (strict 15:05..09:25 window, per-forecast actual timestamps,
   pre-write re-check on 09:24->09:26 and 14:59->15:01 crossings, model_available_at, audit exclusion).
2. Strict raw unadjusted vs adjusted (qfq/hfq) price isolation, ex-dividend/corporate-action flagging,
   prohibiting <2.5% overlap diff from passing as same basis, and post-close cache isolation.
3. Suspension vs missing-data classification (removing td < max_bar_date as standalone suspension proof;
   keeping missing_data_retry until real data arrives and auto-verifies).
4. Strictly isolated online causal rolling conformal calibration (model_version, feature_mode,
   protocol_version, verified_at < current_freeze_at, >=40 valid days per model, paired fixed baseline).
5. Window-matched forward coverage statistics (all 7 metrics in identical date window) and strict
   2027 formal forward vs 2026 historical review cohort separation.
6. Windows `.quant_venv` readiness marker (.quant_ready.json) & safe fallback when interrupted/broken,
   plus storage.py::VERSION == '1.8.0' and upgrade_inplace protection of daily_forecast_events.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests import isolation  # noqa: F401  (MUST be first for isolated test DB!)

from backend import db, forecast_scheduler as fsched, ledger, market_data as md, model_inference as mi, storage
import app as main_app
from scripts import install_quant_deps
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


def _make_raw_bars(n: int = 80, end_date: str = "2026-12-30", base: float = 12.0) -> list[dict]:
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
            "confirmed_close": True,
            "price_basis": md.PRICE_BASIS_RAW,
            "source": "tencent_day_raw",
        })
    return bars


def _asgi_get(app_obj, path: str) -> tuple[int, dict]:
    if "?" in path:
        raw_p, qs = path.split("?", 1)
    else:
        raw_p, qs = path, ""
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": raw_p, "raw_path": raw_p.encode(),
        "query_string": qs.encode(), "headers": [], "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 8765),
    }
    status_box = {}
    chunks = []

    async def recv():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            status_box["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    asyncio.run(app_obj(scope, recv, send))
    raw = b"".join(chunks).decode("utf-8")
    return status_box.get("status", 500), json.loads(raw) if raw else {}


class TestV11043DataIntegrity(unittest.TestCase):
    def setUp(self):
        db.init_db()
        mi.ensure_schema()
        mi.clear_caches()
        md._MEM_CACHE.clear()
        md._FORECAST_DAILY_REFRESH_TS.clear()
        with db.get_conn() as c:
            for tbl in ("daily_model_forecasts", "daily_forecast_audit", "daily_forecast_events", "daily_model_predictions"):
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                    c.execute(f"DELETE FROM {tbl}")
            c.commit()

    # ------------------------------------------------------------------
    # Item 1: True generation & freeze timestamps, 15:05..09:25 gate,
    #         09:24->09:26 & 14:59->15:01 boundary crossings, model_available_at
    # ------------------------------------------------------------------
    def test_01_item1_true_timestamps_freeze_window_and_boundary_crossings(self):
        # 1a. Strict 15:05:00 start of freeze window (15:02 MUST be rejected as pre_freeze_unconfirmed!)
        rc_1502, elig_1502, _ = mi.classify_forecast_timeliness(
            "2026-12-29", "2026-12-29 15:02:00", "2026-12-30", "15:00",
            horizon="T+1_close", info_cutoff="2026-12-29 15:00:00",
        )
        self.assertEqual(rc_1502, "pre_freeze_unconfirmed")
        self.assertFalse(elig_1502)

        rc_1505, elig_1505, _ = mi.classify_forecast_timeliness(
            "2026-12-29", "2026-12-29 15:05:00", "2026-12-30", "15:00",
            horizon="T+1_close", info_cutoff="2026-12-29 15:00:00",
        )
        self.assertEqual(rc_1505, "official_forward")
        self.assertTrue(elig_1505)

        # 1b. Horizon/target_date mismatch rejected
        rc_bad_h, elig_bad_h, _ = mi.classify_forecast_timeliness(
            "2026-12-29", "2026-12-29 16:00:00", "2026-12-31", "15:00",
            horizon="T+1_close", info_cutoff="2026-12-29 15:00:00",
        )
        self.assertEqual(rc_bad_h, "invalid_clock")
        self.assertFalse(elig_bad_h)

        # 1c. 2027 forecast generated before model_available_at MUST be rejected!
        rc_pre_m, elig_pre_m, _ = mi.classify_forecast_timeliness(
            "2027-01-04", "2027-01-04 16:00:00", "2027-01-05", "15:00",
            horizon="T+1_close", info_cutoff="2027-01-04 15:00:00",
            model_available_at="2027-01-06 08:00:00",
        )
        self.assertEqual(rc_pre_m, "pre_model_available")
        self.assertFalse(elig_pre_m)

        bars = _make_raw_bars(80, "2026-12-29", base=12.0)

        # 1d. Task crossing 09:24 -> 09:26 between generation and SQLite write!
        #     ref_now + 4 horizon generations happen at 09:24:30, then SQLite writes happen at 09:26:10!
        ticks_0924_to_0926 = iter([
            dt.datetime(2026, 12, 30, 9, 24, 10, tzinfo=md.BJ_TZ),  # ref_now
            dt.datetime(2026, 12, 30, 9, 24, 20, tzinfo=md.BJ_TZ),  # T+1_open gen
            dt.datetime(2026, 12, 30, 9, 24, 30, tzinfo=md.BJ_TZ),  # T+1_close gen
            dt.datetime(2026, 12, 30, 9, 24, 40, tzinfo=md.BJ_TZ),  # T+2_close gen
            dt.datetime(2026, 12, 30, 9, 24, 50, tzinfo=md.BJ_TZ),  # T+3_close gen
        ])
        post_0926 = dt.datetime(2026, 12, 30, 9, 26, 10, tzinfo=md.BJ_TZ)

        def _clk_0924_0926():
            return next(ticks_0924_to_0926, post_0926)

        res_cross_open = mi.predict_parallel_t1_t3(
            "600901", bars, index_bars=bars, mkt_up_ratio=0.55,
            clock_fn=_clk_0924_0926, persist_frozen=True,
        )
        self.assertTrue(res_cross_open["ok"])
        self.assertGreater(res_cross_open["late_forecast_count"], 0)
        with db.get_conn() as c:
            rows_901 = [dict(r) for r in c.execute(
                "SELECT generated_at, frozen_at, record_class, forward_eligible FROM daily_model_forecasts WHERE code='600901'"
            ).fetchall()]
        self.assertGreater(len(rows_901), 0)
        for r in rows_901:
            self.assertEqual(r["frozen_at"], "2026-12-30 09:26:10", "MUST store actual SQLite freeze time, NOT batch start!")
            self.assertEqual(r["record_class"], "late_forecast", "Crossing 09:25 before write MUST reclassify as late_forecast!")
            self.assertEqual(int(r["forward_eligible"]), 0)

        # 1e. Task crossing 14:59 -> 15:01 right before SQLite write!
        #     T+1_close (target 15:00) generated at 14:59:40, write happens at 15:01:05 -> MUST BE DROPPED!
        ticks_1459_to_1501 = iter([
            dt.datetime(2026, 12, 30, 14, 59, 10, tzinfo=md.BJ_TZ),  # ref_now
            dt.datetime(2026, 12, 30, 14, 59, 20, tzinfo=md.BJ_TZ),  # T+1_open (already expired at gen)
            dt.datetime(2026, 12, 30, 14, 59, 30, tzinfo=md.BJ_TZ),  # T+1_close (14:59 < 15:00 at gen!)
            dt.datetime(2026, 12, 30, 14, 59, 40, tzinfo=md.BJ_TZ),  # T+2_close
            dt.datetime(2026, 12, 30, 14, 59, 50, tzinfo=md.BJ_TZ),  # T+3_close
        ])
        post_1501 = dt.datetime(2026, 12, 30, 15, 1, 5, tzinfo=md.BJ_TZ)

        def _clk_1459_1501():
            return next(ticks_1459_to_1501, post_1501)

        res_cross_close = mi.predict_parallel_t1_t3(
            "600902", bars, index_bars=bars, mkt_up_ratio=0.55,
            clock_fn=_clk_1459_1501, persist_frozen=True,
        )
        self.assertGreater(res_cross_close["expired_rejected_count"], 0)
        self.assertEqual(res_cross_close["horizons"]["T+1_close"]["models"], {})
        with db.get_conn() as c:
            cnt_t1_close = c.execute(
                "SELECT COUNT(*) FROM daily_model_forecasts WHERE code='600902' AND horizon='T+1_close'"
            ).fetchone()[0]
        self.assertEqual(cnt_t1_close, 0, "T+1_close crossing 15:00 before write MUST NOT be written to SQLite!")

        # 1f. Scheduler passes live per-stock clock_fn (second stock gets later timestamp than batch start!)
        sched_clock_vals = [
            dt.datetime(2026, 12, 30, 9, 10, 0, tzinfo=md.BJ_TZ),   # cycle start
            dt.datetime(2026, 12, 30, 9, 10, 5, tzinfo=md.BJ_TZ),   # audit
            dt.datetime(2026, 12, 30, 9, 10, 15, tzinfo=md.BJ_TZ),  # stock 1 load
        ]
        sched_counter = {"i": 0}

        def _sched_clk():
            i = sched_counter["i"]
            sched_counter["i"] += 1
            if i < len(sched_clock_vals):
                return sched_clock_vals[i]
            return dt.datetime(2026, 12, 30, 9, 12, min(59, i), tzinfo=md.BJ_TZ)

        with patch.object(md, "load_stock_bars", return_value=(bars, False)), \
             patch.object(md, "load_index_bars", return_value=(bars, False)), \
             patch.object(md, "load_fundamentals_map", return_value={}), \
             patch.object(md, "load_universe_map", return_value={}):
            fsched.run_forecast_cycle(
                codes_override=["600903"], quotes_override={}, samples_override=[], clock_fn=_sched_clk,
            )
        with db.get_conn() as c:
            row_903 = c.execute(
                "SELECT generated_at, frozen_at FROM daily_model_forecasts WHERE code='600903' LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(row_903)
        self.assertNotEqual(row_903["frozen_at"], "2026-12-30 09:10:00", "Scheduler MUST NOT substitute round start time for freeze time!")

    # ------------------------------------------------------------------
    # Item 2: Strict raw vs adjusted isolation, ex-dividend, post-close cache
    # ------------------------------------------------------------------
    def test_02_item2_raw_vs_qfq_isolation_ex_dividend_and_postclose_cache(self):
        raw_bars = _make_raw_bars(80, "2026-12-30", base=20.0)
        # 2a. Explicit qfq tag MUST be rejected EVEN WHEN overlap diff is 0.0% (well below old 2.5%!)
        qfq_same_px = [dict(b, price_basis=md.PRICE_BASIS_QFQ, source="tencent_day_qfq") for b in raw_bars[-15:]]
        chk_qfq = md.validate_price_basis_compatibility(raw_bars[:-2], qfq_same_px, required_basis=md.PRICE_BASIS_RAW)
        self.assertFalse(chk_qfq["compatible"], "QFQ bars MUST be rejected even at 0.0% overlap diff!")
        self.assertEqual(chk_qfq["status"], "basis_mismatch")

        # 2b. Untagged overlap diff of 1.2% (< old 2.5%!) MUST be rejected & flagged corporate_action_detected!
        recalc_1p2 = [
            dict(b, close=round(b["close"] * 0.988, 2), open=round(b["open"] * 0.988, 2))
            for b in raw_bars[-15:]
        ]
        chk_1p2 = md.validate_price_basis_compatibility(raw_bars[:-2], recalc_1p2, required_basis=md.PRICE_BASIS_RAW)
        self.assertFalse(chk_1p2["compatible"], "1.2% overlap shift (<2.5%) MUST NOT be treated as identical basis!")
        self.assertTrue(chk_1p2["corporate_action_detected"])

        # 2c. Post-close (15:10) fetch MUST NOT reuse pre-close (14:55) cached unconfirmed daily bar!
        payload_1455 = json.dumps({"data": {"sh600910": {"day": [["2026-12-30", "20.00", "20.10", "20.20", "19.90", "1000"]]}}})
        payload_1510 = json.dumps({"data": {"sh600910": {"day": [["2026-12-30", "20.00", "20.55", "20.60", "19.90", "1500"]]}}})
        http_calls = {"n": 0}

        def _fake_http(url, *args, **kwargs):
            http_calls["n"] += 1
            self.assertNotIn(",qfq", url, "Raw daily fetch MUST NOT request qfq!")
            return payload_1455 if http_calls["n"] == 1 else payload_1510

        with patch.object(md, "_http_get", side_effect=_fake_http):
            b_pre = md.fetch_tencent_raw_daily_bars("600910", count=10, now_bj=dt.datetime(2026, 12, 30, 14, 55, 0, tzinfo=md.BJ_TZ))
            b_post = md.fetch_tencent_raw_daily_bars("600910", count=10, now_bj=dt.datetime(2026, 12, 30, 15, 10, 0, tzinfo=md.BJ_TZ))
        self.assertEqual(http_calls["n"], 2, "Post-close fetch MUST bypass pre-close cache phase!")
        self.assertEqual(b_pre[-1]["close"], 20.10)
        self.assertFalse(b_pre[-1]["confirmed_close"])
        self.assertEqual(b_post[-1]["close"], 20.55)
        self.assertTrue(b_post[-1]["confirmed_close"])
        self.assertEqual(b_post[-1]["price_basis"], md.PRICE_BASIS_RAW)

        # 2d. Predict rejects qfq input; verify rejects qfq verification bars & flags ex-dividend day
        res_qfq = mi.predict_parallel_t1_t3("600911", qfq_same_px, now_bj=dt.datetime(2026, 12, 30, 15, 30, 0, tzinfo=md.BJ_TZ))
        self.assertFalse(res_qfq["ok"])
        self.assertEqual(res_qfq["reason_code"], "basis_mismatch")

        bars_29 = raw_bars[:-1]
        mi.predict_parallel_t1_t3(
            "600912", bars_29, index_bars=bars_29, mkt_up_ratio=0.52,
            now_bj=dt.datetime(2026, 12, 29, 15, 30, 0, tzinfo=md.BJ_TZ), persist_frozen=True,
        )
        # Attempt verification with QFQ bars -> MUST refuse!
        ver_qfq = mi.verify_matured_predictions(
            "600912", qfq_same_px, now_bj=dt.datetime(2026, 12, 30, 15, 20, 0, tzinfo=md.BJ_TZ)
        )
        self.assertEqual(ver_qfq["verified"], 0)
        self.assertGreater(ver_qfq["basis_mismatch_rejected"], 0)

        # Attempt verification with ex_dividend=True on target day -> unobservable_corporate_action!
        bars_exdiv = list(bars_29) + [dict(raw_bars[-1], ex_dividend=True)]
        ver_exdiv = mi.verify_matured_predictions(
            "600912", bars_exdiv, now_bj=dt.datetime(2026, 12, 30, 15, 20, 0, tzinfo=md.BJ_TZ)
        )
        self.assertEqual(ver_exdiv["verified"], 0)
        self.assertGreater(ver_exdiv["corporate_action"], 0)

    # ------------------------------------------------------------------
    # Item 3: Suspension vs missing_data_retry (NO td < max_bar_date false suspension!)
    # ------------------------------------------------------------------
    def test_03_item3_missing_date_not_falsely_suspended_and_auto_recovers(self):
        bars_31 = _make_raw_bars(82, "2026-12-31", base=15.0)
        bars_28 = [b for b in bars_31 if b["date"] <= "2026-12-28"]
        bar_29 = next(b for b in bars_31 if b["date"] == "2026-12-29")
        bar_30 = next(b for b in bars_31 if b["date"] == "2026-12-30")
        bar_31 = next(b for b in bars_31 if b["date"] == "2026-12-31")

        # Freeze on 2026-12-28 (T+1 target = 2026-12-29)
        mi.predict_parallel_t1_t3(
            "600920", bars_28, index_bars=bars_28, mkt_up_ratio=0.50,
            now_bj=dt.datetime(2026, 12, 28, 15, 30, 0, tzinfo=md.BJ_TZ), persist_frozen=True,
        )
        # Feed bars WITH 2026-12-30 & 2026-12-31 present, but 2026-12-29 MISSING (and NO suspension evidence!)
        bars_gap = bars_28 + [bar_30, bar_31]
        ver_gap = mi.verify_matured_predictions(
            "600920", bars_gap, now_bj=dt.datetime(2026, 12, 31, 15, 30, 0, tzinfo=md.BJ_TZ)
        )
        self.assertEqual(ver_gap["unobservable"], 0, "Missing target_date with later bars MUST NOT be marked suspended!")
        self.assertGreater(ver_gap["missing_data_retry"], 0)
        with db.get_conn() as c:
            st_29 = {
                r[0] for r in c.execute(
                    "SELECT verify_status FROM daily_model_forecasts WHERE code='600920' AND target_date='2026-12-29'"
                ).fetchall()
            }
        self.assertEqual(st_29, {"missing_data_retry"})

        # Now real bar for 2026-12-29 arrives -> MUST automatically verify!
        ver_backfill = mi.verify_matured_predictions(
            "600920", bars_28 + [bar_29, bar_30, bar_31],
            now_bj=dt.datetime(2026, 12, 31, 16, 0, 0, tzinfo=md.BJ_TZ),
        )
        self.assertGreaterEqual(ver_backfill["verified_official"], 4)

        # Explicit suspension evidence -> unobservable_suspended!
        mi.predict_parallel_t1_t3(
            "600921", bars_28, index_bars=bars_28, mkt_up_ratio=0.50,
            now_bj=dt.datetime(2026, 12, 28, 15, 30, 0, tzinfo=md.BJ_TZ), persist_frozen=True,
        )
        ver_susp = mi.verify_matured_predictions(
            "600921", bars_gap, explicit_suspended_dates={"2026-12-29"},
            now_bj=dt.datetime(2026, 12, 31, 15, 30, 0, tzinfo=md.BJ_TZ),
        )
        self.assertGreater(ver_susp["unobservable"], 0)

    # ------------------------------------------------------------------
    # Item 4: Online rolling conformal sample isolation & fixed baseline pairing
    # ------------------------------------------------------------------
    def test_04_item4_rolling_conformal_isolation_and_fixed_baseline_comparison(self):
        days = _trading_days_ending("2026-12-30", 60)
        cur_sig = days[-2]  # 2026-12-29
        cur_freeze = dt.datetime.strptime(f"{cur_sig} 15:30:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=md.BJ_TZ)

        def _ins_row(c, pid, code, sd, td, m_name, m_ver, f_mode, rc, fwd, ver_at, proto=mi.FORWARD_PROTOCOL_VERSION):
            c.execute(
                """INSERT INTO daily_model_forecasts (
                    prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                    target_date, target_time, horizon, model_name, model_version, feature_version,
                    feature_mode, protocol_version,
                    price_basis, price_basis_source, price_basis_evidence, verify_price_basis, verify_price_basis_source,
                    input_fingerprint, data_sha256, ref_price, pred_price,
                    pred_low80, pred_high80, pred_low90, pred_high90,
                    fixed_low80, fixed_high80, fixed_low90, fixed_high90,
                    band_method, model_status, atr14_pct,
                    verify_status, actual_price, abs_error, sq_error, in_80, in_90, interval_score_80,
                    fixed_in_80, fixed_in_90, fixed_interval_score_80, direction_hit,
                    verified_at, record_class, forward_eligible
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    pid, code, f"{sd} 15:20:00", f"{sd} 15:21:00", f"{sd} 15:00:00", sd, f"{sd} 15:00:00",
                    td, "15:00", "T+1_close", m_name, m_ver, "v11041", f_mode, proto,
                    "raw_unadjusted", "tencent_day_raw", "verified_raw_source:tencent_day_raw|confirmed_close=1|bars=80",
                    "raw_unadjusted", "tencent_day_raw",
                    "fp", "sha", 10.0, 10.05, 9.75, 10.35, 9.55, 10.55,
                    9.70, 10.30, 9.50, 10.50, "vol_normalized_conformal", "experimental_research", 0.02,
                    "verified", 10.10, 0.05, 0.0025, 1, 1, 0.60, 1, 1, 0.60, 1,
                    ver_at, rc, fwd,
                ),
            )

        bundle_ver = str(mi.load_model_bundle()["manifest"]["model_bundle_version"])
        with db.get_conn() as c:
            # 30 valid full_18f current-bundle days (< 40!)
            for i in range(30):
                _ins_row(c, f"v18_{i}", "600930", days[i], days[i + 1], "ridge", bundle_ver, "full_18f",
                         "official_forward", 1, f"{days[i + 1]} 15:10:00")
            # 25 valid degraded_17f_nobreadth current-bundle days (different feature mode!)
            for i in range(25):
                _ins_row(c, f"v17_{i}", "600931", days[i], days[i + 1], "ridge", bundle_ver, "degraded_17f_nobreadth",
                         "official_forward", 1, f"{days[i + 1]} 15:10:00")
            # 25 valid full_18f OLD model_version days (different model_version!)
            for i in range(25):
                _ins_row(c, f"vold_{i}", "600932", days[i], days[i + 1], "ridge", "v1.10.4.0-old", "full_18f",
                         "official_forward", 1, f"{days[i + 1]} 15:10:00")
            # 25 research_backfill days (non-forward!)
            for i in range(25):
                _ins_row(c, f"vbf_{i}", "600933", days[i], days[i + 1], "ridge", bundle_ver, "full_18f",
                         "research_backfill", 0, f"{days[i + 1]} 15:10:00")
            # 15 full_18f current-bundle days verified AFTER cur_freeze (future verification!)
            for i in range(30, 45):
                _ins_row(c, f"vlatever_{i}", "600934", days[i], days[i + 1], "ridge", bundle_ver, "full_18f",
                         "official_forward", 1, f"{cur_sig} 16:30:00")
            c.commit()

        # MUST return None: only 30 isolated causal days exist for (bundle_ver, full_18f)!
        rc_none = mi._compute_causal_rolling_conformal_k(
            "T+1_close", "ridge", cur_sig, 1,
            model_version=bundle_ver, feature_mode="full_18f",
            protocol_version=mi.FORWARD_PROTOCOL_VERSION, current_freeze_at=cur_freeze,
        )
        self.assertIsNone(rc_none, "MUST NOT mix 17f / old version / backfill / future-verified residuals!")

        # Add 12 genuinely prior (verified_at < cur_freeze) valid full_18f current-bundle days (total 42 >= 40!)
        with db.get_conn() as c:
            for i in range(30, 42):
                _ins_row(c, f"v18_ok_{i}", "600935", days[i], days[i + 1], "ridge", bundle_ver, "full_18f",
                         "official_forward", 1, f"{days[i + 1]} 15:10:00")
            c.commit()

        rc_ok = mi._compute_causal_rolling_conformal_k(
            "T+1_close", "ridge", cur_sig, 1,
            model_version=bundle_ver, feature_mode="full_18f",
            protocol_version=mi.FORWARD_PROTOCOL_VERSION, current_freeze_at=cur_freeze,
        )
        self.assertIsNotNone(rc_ok)
        self.assertEqual(rc_ok["calibration_days"], mi.ROLLING_CONFORMAL_WINDOW_DAYS)
        self.assertLess(rc_ok["calibration_max_verified_at"], cur_freeze.strftime("%Y-%m-%d %H:%M:%S"))

        # Meanwhile degraded_17f_nobreadth (still only 25 days) MUST remain None!
        rc_17 = mi._compute_causal_rolling_conformal_k(
            "T+1_close", "ridge", cur_sig, 1,
            model_version=bundle_ver, feature_mode="degraded_17f_nobreadth",
            protocol_version=mi.FORWARD_PROTOCOL_VERSION, current_freeze_at=cur_freeze,
        )
        self.assertIsNone(rc_17)

        # Predict & verify with rolling conformal active -> BOTH fixed and rolling bands stored & scored!
        bars = _make_raw_bars(80, cur_sig, base=10.0)
        res_p = mi.predict_parallel_t1_t3(
            "600936", bars, index_bars=bars, mkt_up_ratio=0.55,
            now_bj=cur_freeze, persist_frozen=True,
        )
        m_ridge = res_p["horizons"]["T+1_close"]["models"]["ridge"]
        self.assertEqual(m_ridge["band_method"], "online_causal_rolling_conformal")
        self.assertIn("fixed_low80", m_ridge)
        self.assertIn("fixed_high80", m_ridge)
        bars_next = bars + [dict(bars[-1], date=days[-1], close=round(bars[-1]["close"] * 1.005, 2))]
        mi.verify_matured_predictions("600936", bars_next, now_bj=dt.datetime.strptime(f"{days[-1]} 15:30:00", "%Y-%m-%d %H:%M:%S").replace(tzinfo=md.BJ_TZ))
        lb = mi.get_daily_model_leaderboard(horizon="T+1_close", feature_mode="full_18f")
        r_row = next(x for x in lb["rows"] if x["model_name"] == "ridge" and x["bundle_version"] == bundle_ver)
        self.assertIsNotNone(r_row["fixed_cov80"])
        self.assertIsNotNone(r_row["fixed_interval_score_80"])
        self.assertGreaterEqual(r_row["rolling_n"], 1)
        self.assertIsNotNone(r_row["rolling_cov80"])
        self.assertIsNotNone(r_row["rolling_interval_score_80"])

    # ------------------------------------------------------------------
    # Item 5: Window-matched coverage statistics & 2027 vs 2026 separation
    # ------------------------------------------------------------------
    def test_05_item5_window_matched_coverage_and_2027_vs_2026_cohorts(self):
        # 10 trading days in Dec 2026 (historical_2026) + 4 trading days in Jan 2027 (forward_2027)
        d26 = _trading_days_ending("2026-12-31", 11)
        d27 = ["2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"]
        ev_str = "verified_raw_source:tencent_day_raw|confirmed_close=1|bars=80"
        with db.get_conn() as c:
            # 10 verified days in 2026
            for i in range(10):
                sd, td = d26[i], d26[i + 1]
                for mn in ("naive_persistence", "ridge"):
                    c.execute(
                        """INSERT INTO daily_model_forecasts (
                            prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                            target_date, target_time, horizon, model_name, model_version, feature_version, feature_mode,
                            price_basis, price_basis_source, price_basis_evidence, verify_price_basis, verify_price_basis_source,
                            ref_price, pred_price, pred_low80, pred_high80, pred_low90, pred_high90,
                            verify_status, actual_price, abs_error, sq_error, in_80, in_90, interval_score_80,
                            direction_hit, verified_at, record_class, forward_eligible
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            f"c26_{i}_{mn}", "600940", f"{sd} 15:20:00", f"{sd} 15:20:05", f"{sd} 15:00:00", sd, f"{sd} 15:00:00",
                            td, "15:00", "T+1_close", mn, "v1.10.4.1", "v11041", "full_18f",
                            "raw_unadjusted", "tencent_day_raw", ev_str, "raw_unadjusted", "tencent_day_raw",
                            10.0, 10.02, 9.8, 10.2, 9.6, 10.4,
                            "verified", 10.05, 0.03, 0.0009, 1, 1, 0.4, 1, f"{td} 15:15:00", "official_forward", 1,
                        ),
                    )
            # 3 verified + 1 missing_data_retry + 1 suspended + 1 late in 2027
            for i in range(3):
                sd, td = d27[i], d27[i + 1]
                for mn in ("naive_persistence", "ridge"):
                    c.execute(
                        """INSERT INTO daily_model_forecasts (
                            prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                            target_date, target_time, horizon, model_name, model_version, feature_version, feature_mode,
                            model_available_at,
                            price_basis, price_basis_source, price_basis_evidence, verify_price_basis, verify_price_basis_source,
                            ref_price, pred_price, pred_low80, pred_high80, pred_low90, pred_high90,
                            verify_status, actual_price, abs_error, sq_error, in_80, in_90, interval_score_80,
                            direction_hit, verified_at, record_class, forward_eligible
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            f"c27_{i}_{mn}", "600941", f"{sd} 15:20:00", f"{sd} 15:20:05", f"{sd} 15:00:00", sd, f"{sd} 15:00:00",
                            td, "15:00", "T+1_close", mn, "v1.10.4.1", "v11041", "full_18f", "2027-01-01 07:30:00",
                            "raw_unadjusted", "tencent_day_raw", ev_str, "raw_unadjusted", "tencent_day_raw",
                            10.0, 10.02, 9.8, 10.2, 9.6, 10.4,
                            "verified", 10.05, 0.03, 0.0009, 1, 1, 0.4, 1, f"{td} 15:15:00", "official_forward", 1,
                        ),
                    )
            # Add missing_data_retry, unobservable_suspended, and late_forecast in 2027
            c.execute(
                f"""INSERT INTO daily_model_forecasts (
                    prediction_id, code, generated_at, frozen_at, info_cutoff, data_source_date, anchor_time,
                    target_date, target_time, horizon, model_name, model_version, feature_version, feature_mode,
                    model_available_at, price_basis, price_basis_source, price_basis_evidence,
                    ref_price, pred_price, pred_low80, pred_high80, pred_low90, pred_high90,
                    verify_status, record_class, forward_eligible
                ) VALUES
                  ('c27_retry', '600942', '2027-01-06 15:20:00', '2027-01-06 15:20:05', '2027-01-06 15:00:00', '2027-01-06',
                   '2027-01-06 15:00:00', '2027-01-07', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041', 'full_18f',
                   '2027-01-01 07:30:00', 'raw_unadjusted', 'tencent_day_raw', '{ev_str}',
                   10.0, 10.02, 9.8, 10.2, 9.6, 10.4, 'missing_data_retry', 'official_forward', 1),
                  ('c27_susp', '600943', '2027-01-06 15:20:00', '2027-01-06 15:20:05', '2027-01-06 15:00:00', '2027-01-06',
                   '2027-01-06 15:00:00', '2027-01-07', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041', 'full_18f',
                   '2027-01-01 07:30:00', 'raw_unadjusted', 'tencent_day_raw', '{ev_str}',
                   10.0, 10.02, 9.8, 10.2, 9.6, 10.4, 'unobservable_suspended', 'official_forward', 1),
                  ('c27_late', '600944', '2027-01-07 10:00:00', '2027-01-07 10:00:05', '2027-01-06 15:00:00', '2027-01-06',
                   '2027-01-06 15:00:00', '2027-01-07', '15:00', 'T+1_close', 'ridge', 'v1.10.4.1', 'v11041', 'full_18f',
                   '2027-01-01 07:30:00', 'raw_unadjusted', 'tencent_day_raw', '{ev_str}',
                   10.0, 10.02, 9.8, 10.2, 9.6, 10.4, 'pending', 'late_forecast', 0)"""
            )
            c.commit()

        # Record scheduler events in 2027
        mi.record_forecast_event("600941", "frozen", signal_date="2027-01-06", target_date="2027-01-07", new_frozen_count=2)
        mi.record_forecast_event("600945", "failed_missing_data", signal_date="2027-01-06", target_date="2027-01-07")
        mi.record_forecast_event("600946", "failed_missing_model", signal_date="2027-01-06", target_date="2027-01-07")
        mi.record_forecast_event("600947", "failed_write_error", signal_date="2027-01-06", target_date="2027-01-07", write_failed_count=2)

        # 5a. Window matching check on 2026 cohort: window_days=5 -> total_frozen MUST equal 5 (NOT 10!)
        lb26_w5 = mi.get_daily_model_leaderboard(window_days=5, cohort="historical_2026")
        r26 = next(x for x in lb26_w5["rows"] if x["model_name"] == "ridge")
        self.assertEqual(r26["total_frozen"], 5, "Denominator total_frozen MUST use the EXACT same 5-day window as numerator!")
        self.assertEqual(r26["verified_n"], 5)

        # 5b. 2027 cohort check: all 7 coverage metrics populated & separated from 2026!
        lb27 = mi.get_daily_model_leaderboard(cohort="forward_2027")
        cov27 = lb27["coverage_summary"]
        self.assertEqual(cov27["expected_events"], 4)
        self.assertEqual(cov27["frozen_events"], 1)
        self.assertEqual(cov27["failed_missing_data"], 1)
        self.assertEqual(cov27["failed_missing_model"], 1)
        self.assertEqual(cov27["failed_write_error"], 1)
        self.assertEqual(cov27["verified_success"], 6)
        self.assertEqual(cov27["missing_data_retry_count"], 1)
        self.assertEqual(cov27["matured_verifiable"], 7)
        self.assertEqual(cov27["suspended_count"], 1)
        self.assertEqual(cov27["excluded_late_or_backfill"], 1)
        self.assertEqual(lb27["cohorts_summary"]["forward_2027"]["verified_n"], 6)
        self.assertEqual(lb27["cohorts_summary"]["historical_2026"]["verified_n"], 20)

        # 5c. HTTP API supports ?cohort=forward_2027
        st, body = _asgi_get(main_app.app, "/api/models/leaderboard?cohort=forward_2027")
        self.assertEqual(st, 200)
        self.assertEqual(body["cohort"], "forward_2027")
        self.assertIn("coverage_summary", body)
        self.assertIn("cohorts_summary", body)

    # ------------------------------------------------------------------
    # Item 6: Windows .quant_venv readiness marker & safe fallback + storage invariants
    # ------------------------------------------------------------------
    def test_06_item6_windows_venv_readiness_fallback_and_storage_invariants(self):
        repo = Path(__file__).resolve().parent.parent
        # 6a. Storage version invariant & upgrade_inplace table protection
        self.assertEqual(storage.VERSION, "1.8.0")
        hashed_names = {t[0] for t in upgrade_inplace.HASHED_TABLES}
        self.assertIn("daily_forecast_events", hashed_names)
        self.assertIn("daily_forecast_events", upgrade_inplace.EXPECTED_POST_UPGRADE_TABLES)

        # 6b. 启动炒股工作台.bat MUST verify .quant_ready.json + --verify-launcher and fall back to python/py
        bat = (repo / "启动炒股工作台.bat").read_text(encoding="utf-8")
        self.assertIn(".quant_ready.json", bat)
        self.assertIn("--verify-launcher", bat)
        self.assertIn("Falling back to system Python", bat)

        # 6c. Interrupted/unverified .quant_venv (no .quant_ready.json) -> MUST be rejected!
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / ".quant_venv"
            vpy = install_quant_deps._venv_python(vdir)
            vpy.parent.mkdir(parents=True, exist_ok=True)
            vpy.symlink_to(sys.executable)

            r_no_marker = install_quant_deps.verify_quant_venv_for_launcher(vdir)
            self.assertFalse(r_no_marker["usable"])
            self.assertEqual(r_no_marker["reason_code"], "marker_missing")

            # Mismatched manifest SHA -> MUST be rejected!
            install_quant_deps.write_ready_marker(vdir, {
                "ready": True, "all_four_executed": True, "manifest_sha256": "deadbeef",
            })
            r_bad_sha = install_quant_deps.verify_quant_venv_for_launcher(vdir)
            self.assertFalse(r_bad_sha["usable"])
            self.assertEqual(r_bad_sha["reason_code"], "manifest_changed")

            # Matching manifest SHA but missing quant deps (system python has no sklearn/lightgbm) -> venv_broken!
            install_quant_deps.write_ready_marker(vdir, {
                "ready": True, "all_four_executed": True,
                "manifest_sha256": install_quant_deps._manifest_sha256(),
            })
            r_broken = install_quant_deps.verify_quant_venv_for_launcher(vdir)
            self.assertFalse(r_broken["usable"])
            self.assertEqual(r_broken["reason_code"], "venv_broken")


if __name__ == "__main__":
    unittest.main()
