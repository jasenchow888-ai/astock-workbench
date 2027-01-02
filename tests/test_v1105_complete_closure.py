"""v1.10.5 complete closure & §12.2 counterexample test suite.

Covers:
1. Low-price / non-qualifying stock touching 5d-low MUST NOT emit quality opportunity alert (§3.1)
2. Qualified candidate early observation -> stabilization upgrade -> voided revoke (§5.1, §5.3)
3. 2nd & 3rd independent re-pullback cycles re-alert; normal chop / short bounce does NOT duplicate (§5.2)
4. Unlimited research alerts do NOT consume formal trade quota or cash; quick modes never alter account/strategy;
   disabling dynamic push or research alerts NEVER stops P0 holding hard-stop monitoring; idempotent event_uid (§4)
5. Scientific calculator one-click fill, multi-scenario comparison, research vs official budget isolation,
   infeasible plan never forces 100 shares, expired/stale alert re-verification, zero ledger mutation (§6)
6. Existing holding no longer passing screener still gets P0 hard-stop risk patrol; channel failure never blocks risk (§7)
7. Cache-only daily bar loader (`allow_remote_refresh=False`) never calls `fetch_tencent_daily_bars` (§8.4-1)
8. Causal provenance: slow write crossing cutoff (`persisted_at > cutoff`), explicit caller without time evidence,
   and legacy state missing timestamps are all excluded from strict pre-cutoff scoring (§8.4-2/3/4/5)
9. Premarket readiness, funnel report, prep schedule (non-overwriting), alert review stats, why-no-alert & ASGI APIs (§2, §9, §10)
10. Hard red-line invariants: storage.VERSION == '1.8.0', APP_VERSION == '1.10.5'
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_v172_regression as _base  # noqa: F401

import app as main_app
from backend import (
    alert_policy,
    db,
    intraday_scanner,
    market_data as md,
    monitor,
    monitor_templates,
    rolling_forecast as rf,
    storage,
    v1_research_chain as v1r,
    v1105_workbench as wb,
    version,
)


def _asgi_request(asgi_app, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    qs = b""
    pure_path = path
    if "?" in path:
        pure_path, q = path.split("?", 1)
        qs = q.encode("utf-8")

    async def _run():
        sent = False
        status = 500
        chunks: list[bytes] = []

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            nonlocal status
            if msg["type"] == "http.response.start":
                status = int(msg["status"])
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body") or b"")

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": pure_path,
            "raw_path": pure_path.encode("utf-8"),
            "query_string": qs,
            "headers": [(b"content-type", b"application/json")] if body is not None else [],
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8765),
        }
        await asgi_app(scope, receive, send)
        raw = b"".join(chunks).decode("utf-8", errors="replace")
        try:
            return status, json.loads(raw)
        except Exception:
            return status, {"raw": raw}

    return asyncio.run(_run())


def _make_daily_bars(n: int = 80, base: float = 10.0, end_date: str = "2026-12-29") -> list[dict]:
    d = dt.date.fromisoformat(end_date)
    dates: list[dt.date] = []
    cur = d
    while len(dates) < n:
        if cur.weekday() < 5:
            dates.append(cur)
        cur -= dt.timedelta(days=1)
    dates.reverse()
    out = []
    px = base
    for i, dd in enumerate(dates):
        # Gentle uptrend with a small pullback on the last 5 days
        if i < n - 5:
            px = round(base + i * 0.03, 2)
        else:
            px = round(base + (n - 6) * 0.03 - (i - (n - 6)) * 0.05, 2)
        out.append({
            "date": dd.isoformat(),
            "open": round(px - 0.04, 2),
            "high": round(px + 0.18, 2),
            "low": round(px - 0.15, 2),
            "close": px,
            "volume": 2000000,
            "amount": round(px * 2000000, 2),
            "source": "tencent_raw",
            "price_basis": "raw_unadjusted",
        })
    return out


def _make_m1(day: str, prices: list[tuple[str, float, float, float]]) -> list[dict]:
    return [
        {
            "trade_date": day,
            "time": t,
            "open": round(c - 0.02, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": 10000,
            "amount": round(c * 10000, 2),
            "complete": 1,
        }
        for (t, l, h, c) in prices
    ]


class TestV1105CompleteClosure(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = db.DB_PATH
        db.DB_PATH = str(Path(self._tmp.name) / "test_v1105.db")
        db.init_db()
        v1r.ensure_state_schema()
        alert_policy.ensure_schema()
        rf.ensure_schema()
        if hasattr(monitor, "_COOLDOWN"):
            monitor._COOLDOWN.clear()

    def tearDown(self):
        db.DB_PATH = self._orig_db
        self._tmp.cleanup()

    # 1. Red-line invariants
    def test_01_red_line_invariants(self):
        self.assertEqual(storage.VERSION, "1.8.0")
        self.assertIn(version.APP_VERSION, ("1.10.5", "1.10.6", "1.10.6.1"))

    # 2. §3.1 Low-price non-qualifying stock MUST NOT emit quality opportunity alert
    def test_02_non_qualifying_low_stock_blocked_before_alert(self):
        day = "2026-12-30"
        now = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)
        bars = _make_daily_bars(80, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        q = {
            "code": "600101", "name": "ST劣质股", "price": round(l5 + 0.08, 2),
            "open": round(l5 + 0.04, 2), "prev_close": round(l5 + 0.03, 2),
            "high": round(l5 + 0.12, 2), "low": round(l5 + 0.01, 2),
            "time": "20261230101440", "is_live": True, "is_demo": False,
        }
        cfg = monitor_templates.save_monitor_config({"templates": ["v1_5d_low_research"], "match": "any", "alert_mode": "strict"})

        def _gate(feat):
            funnel = v1r.evaluate_v1_5d_low_funnel("600101", "ST劣质股", feat, is_st=True, amt20_yi=0.2)
            return monitor_templates.evaluate_alert_gate(
                "600101", "ST劣质股", meta={"name": "ST劣质股"}, s1=None, funnel=funnel,
                quote_fresh=True, market_level="green", cfg=cfg,
            )

        res = v1r.process_and_dispatch_v1_research_signal(
            "600101", "ST劣质股", bars, [], q, source="dynamic", market_level="green", now_bj=now, alert_gate_fn=_gate,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["dispatched"])
        self.assertEqual(res["reason"], "gate_not_qualified")
        self.assertEqual(res["gate"]["event_class"], "pattern_only")
        self.assertEqual(len(db.list_alerts(50)), 0)

    # 3. §5.1 & §5.3 Early observation -> stabilization upgrade -> voided revoke
    def test_03_early_observation_upgrade_and_revoke(self):
        day = "2026-12-30"
        bars = _make_daily_bars(80, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        cfg = monitor_templates.save_monitor_config({"templates": ["v1_5d_low_research"], "match": "any", "alert_mode": "strict"})

        def _qual_gate(feat):
            funnel = v1r.evaluate_v1_5d_low_funnel("600202", "合格股", feat, is_st=False, amt20_yi=3.5)
            return monitor_templates.evaluate_alert_gate(
                "600202", "合格股", meta={"name": "合格股"}, s1={"amt20_yi": 3.5}, funnel=funnel,
                quote_fresh=True, market_level="green", cfg=cfg,
            )

        # Step 1: Early observation (no 1m bars yet -> pullback/approaching)
        t1 = dt.datetime(2026, 12, 30, 10, 0, 0, tzinfo=md.BJ_TZ)
        q1 = {"code": "600202", "name": "合格股", "price": round(l5 + 0.10, 2), "open": round(l5 + 0.08, 2),
              "prev_close": round(l5 + 0.05, 2), "high": round(l5 + 0.15, 2), "low": round(l5 + 0.02, 2),
              "time": "20261230095950", "is_live": True, "is_demo": False}
        r1 = v1r.process_and_dispatch_v1_research_signal(
            "600202", "合格股", bars, [], q1, source="dynamic", market_level="green", now_bj=t1, alert_gate_fn=_qual_gate,
        )
        self.assertTrue(r1["dispatched"])
        self.assertIn("仅供观察，尚非买入信号", r1["message"])
        self.assertIn("距L5", r1["message"])

        # Step 2: 3 consecutive 1m bars -> stabilization upgrade!
        t2 = dt.datetime(2026, 12, 30, 10, 10, 0, tzinfo=md.BJ_TZ)
        q2 = {**q1, "price": round(l5 + 0.12, 2), "time": "20261230100950"}
        m1 = _make_m1(day, [
            ("10:07", l5 + 0.02, l5 + 0.08, l5 + 0.04),
            ("10:08", l5 + 0.03, l5 + 0.10, l5 + 0.07),
            ("10:09", l5 + 0.05, l5 + 0.14, l5 + 0.12),
        ])
        r2 = v1r.process_and_dispatch_v1_research_signal(
            "600202", "合格股", bars, m1, q2, source="dynamic", market_level="green", now_bj=t2, alert_gate_fn=_qual_gate,
        )
        self.assertTrue(r2["dispatched"])
        self.assertIn(r2["signal_state"]["stage"], ("stabilizing", "condition_met_obs", "breakout_retest"))

        # Step 3: Breaks L5 / hard stop -> voided revoke!
        t3 = dt.datetime(2026, 12, 30, 10, 20, 0, tzinfo=md.BJ_TZ)
        q3 = {**q1, "price": round(l5 - 0.50, 2), "low": round(l5 - 0.55, 2), "time": "20261230101950"}
        r3 = v1r.process_and_dispatch_v1_research_signal(
            "600202", "合格股", bars, m1, q3, source="dynamic", market_level="green", now_bj=t3,
            hard_stop=round(l5 - 0.10, 2), alert_gate_fn=_qual_gate,
        )
        self.assertTrue(r3["dispatched"])
        self.assertEqual(r3["signal_state"]["stage"], "voided")
        self.assertIn("机会撤销", r3["title"])

    # 4. §5.2 2nd & 3rd independent re-pullback cycles + chop debounce
    def test_04_multi_cycle_re_pullback_and_chop_debounce(self):
        bars = _make_daily_bars(80, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        ccfg = {"enabled": True, "zone_max_pct": 3.5, "leave_margin_pct": 1.5, "min_gap_min": 10}

        def _q(px, hhmmss):
            return {"code": "600303", "name": "多周期股", "price": round(px, 2), "open": round(l5 + 0.05, 2),
                    "prev_close": round(l5 + 0.04, 2), "high": round(max(px, l5 + 0.1), 2), "low": round(l5 + 0.01, 2),
                    "time": f"20261230{hhmmss}", "is_live": True, "is_demo": False}

        # Cycle 1 enter zone (+1.0%)
        r1 = v1r.process_and_dispatch_v1_research_signal(
            "600303", "多周期股", bars, [], _q(l5 * 1.01, "094000"),
            now_bj=dt.datetime(2026, 12, 30, 9, 40, 10, tzinfo=md.BJ_TZ), cycle_cfg=ccfg,
        )
        self.assertTrue(r1["dispatched"])
        self.assertEqual(r1["cycle_id"], 1)

        # Normal chop inside zone (+1.4%, 2 min later) -> NO duplicate!
        r_chop = v1r.process_and_dispatch_v1_research_signal(
            "600303", "多周期股", bars, [], _q(l5 * 1.014, "094200"),
            now_bj=dt.datetime(2026, 12, 30, 9, 42, 10, tzinfo=md.BJ_TZ), cycle_cfg=ccfg,
        )
        self.assertFalse(r_chop["dispatched"])
        self.assertEqual(r_chop["cycle_id"], 1)

        # Leave zone (+6.5% >= 3.5+1.5=5.0%) at 09:50 -> zone_state='left'
        r_left = v1r.process_and_dispatch_v1_research_signal(
            "600303", "多周期股", bars, [], _q(l5 * 1.065, "095000"),
            now_bj=dt.datetime(2026, 12, 30, 9, 50, 10, tzinfo=md.BJ_TZ), cycle_cfg=ccfg,
        )
        self.assertFalse(r_left["dispatched"])
        self.assertEqual(r_left["zone_state"], "left")

        # Return to zone at 10:05 (15 min >= 10 min) -> Cycle #2 fires!
        r2 = v1r.process_and_dispatch_v1_research_signal(
            "600303", "多周期股", bars, [], _q(l5 * 1.012, "100500"),
            now_bj=dt.datetime(2026, 12, 30, 10, 5, 10, tzinfo=md.BJ_TZ), cycle_cfg=ccfg,
        )
        self.assertTrue(r2["dispatched"])
        self.assertEqual(r2["cycle_id"], 2)

        # Leave again at 10:20, return at 10:35 -> Cycle #3 fires!
        v1r.process_and_dispatch_v1_research_signal(
            "600303", "多周期股", bars, [], _q(l5 * 1.07, "102000"),
            now_bj=dt.datetime(2026, 12, 30, 10, 20, 10, tzinfo=md.BJ_TZ), cycle_cfg=ccfg,
        )
        r3 = v1r.process_and_dispatch_v1_research_signal(
            "600303", "多周期股", bars, [], _q(l5 * 1.011, "103500"),
            now_bj=dt.datetime(2026, 12, 30, 10, 35, 10, tzinfo=md.BJ_TZ), cycle_cfg=ccfg,
        )
        self.assertTrue(r3["dispatched"])
        self.assertEqual(r3["cycle_id"], 3)
        # Formal quota untouched!
        self.assertEqual(db.get_quota_usage("2026-12-30")["total_used"], 0)

    # 5. §4 Unlimited research limits != formal quota; P0 never stopped; idempotent event_uid
    def test_05_alert_policy_p0_invariant_and_idempotency(self):
        before_acct = dict(db.get_settings()["account"])
        # Switch quick mode to holding_focus -> research alerts muted, account untouched
        alert_policy.save_policy({"mode": "holding_focus", "apply_quick_mode": True})
        self.assertEqual(db.get_settings()["account"], before_acct)

        # Attempt to downgrade P0 must raise ValueError
        with self.assertRaises(ValueError):
            alert_policy.save_policy({"mode": "custom", "rules": {"hard_stop": {"priority": "P2"}}})

        # Even with dynamic push disabled and holding_focus active, P0 hard_stop MUST deliver local + in_app
        db.save_settings({"discovery": {"push_live_enabled": False, "v1_research_external_push": False}})
        now = dt.datetime(2026, 12, 30, 10, 30, 0, tzinfo=md.BJ_TZ)
        d1 = alert_policy.decide_and_log("hard_stop", code="002245", event_uid="p0:002245:1", now=now, enabled_external=[])
        self.assertEqual(d1["decision"], "deliver")
        self.assertTrue(d1["local_record"])
        self.assertTrue(d1["in_app"])
        self.assertEqual(d1["priority"], "P0")

        # Exact same event_uid after restart/retry -> duplicate (never re-sent)
        d2 = alert_policy.decide_and_log("hard_stop", code="002245", event_uid="p0:002245:1", now=now, enabled_external=[])
        self.assertEqual(d2["decision"], "duplicate")

    # 6. §6 Calculator one-click fill, multi-scenario, budget isolation, expiry check, zero ledger mutation
    def test_06_calculator_plan_expiry_isolation_and_no_ledger_mutation(self):
        bars = _make_daily_bars(80, 10.0)
        l5 = min(b["low"] for b in bars[-5:])
        now = dt.datetime(2026, 12, 30, 10, 30, 0, tzinfo=md.BJ_TZ)
        q = {"code": "600404", "name": "计算器股", "price": round(l5 + 0.15, 2), "open": round(l5 + 0.10, 2),
             "prev_close": round(l5 + 0.08, 2), "high": round(l5 + 0.20, 2), "low": round(l5 + 0.05, 2),
             "time": "20261230102950", "is_live": True, "is_demo": False}
        before_acct = dict(db.get_settings()["account"])
        before_trades = db.list_trades("open", "real")

        with patch.object(md, "load_stock_bars", return_value=(bars, False)), \
             patch.object(md, "fetch_realtime_quotes", return_value={"600404": q}):
            # Expired alert (2 hours old) + research trial budget (200 vs official 80)
            res = wb.build_calculator_plan({
                "code": "600404", "entry_source": "alert", "alert_id": 99,
                "expected_code": "600404", "alert_created_at": "2026-12-30 08:00:00",
                "alert_market_level": "green", "trial_max_risk_yuan": 200,
            }, now_bj=now)

        self.assertTrue(res["ok"])
        self.assertTrue(res["non_mutating"])
        self.assertTrue(res["verification"]["expired"])
        self.assertFalse(res["plan"]["feasible_formal"])
        self.assertEqual(res["plan"]["rec_shares"], 0)  # never force 100 shares on expired/infeasible plan
        self.assertEqual(res["budget_isolation"]["official_max_risk_yuan"], float(before_acct["max_risk_yuan"]))
        self.assertEqual(res["budget_isolation"]["trial_max_risk_yuan"], 200.0)
        self.assertTrue(len(res["scenarios"]) >= 5)
        # Strict price separation present
        sep = res["prices_strictly_separated"]
        self.assertIn("structural_ref", sep)
        self.assertIn("forecast_ref", sep)
        self.assertIn("planned_trade", sep)
        self.assertIn("actual_fills", sep)
        # Ledger & settings completely untouched
        self.assertEqual(db.get_settings()["account"], before_acct)
        self.assertEqual(db.list_trades("open", "real"), before_trades)

    # 7. §7 Holding no longer meeting screener still monitored; channel failure never blocks risk
    def test_07_holding_hard_stop_independent_of_screener_and_channel_error(self):
        db.create_trade({
            "code": "002245", "name": "蔚蓝锂芯", "account_type": "real",
            "buy_date": "2026-12-28", "buy_price": 10.05, "shares": 600,
            "soft_stop": 9.75, "hard_stop": 9.55, "target_price": 11.20,
            "strategy_id": "v1_ultrashort", "status": "open",
        })
        # Turn off dynamic discovery & external research push
        db.save_settings({"discovery": {"enabled": False, "push_live_enabled": False, "v1_research_external_push": False}})
        now = dt.datetime(2026, 12, 30, 10, 15, 0, tzinfo=md.BJ_TZ)
        q_map = {
            "002245": {
                "code": "002245", "name": "蔚蓝锂芯", "price": 9.40, "open": 9.80, "prev_close": 9.90,
                "high": 9.85, "low": 9.38, "time": "20261230101450", "is_live": True, "is_demo": False,
            }
        }
        bars = _make_daily_bars(60, 10.0)
        with patch.object(monitor, "fetch_realtime_quotes", return_value=q_map), \
             patch.object(monitor, "local_holding_bars", return_value=bars), \
             patch.object(monitor, "get_market_thermometer", return_value={"level": "red", "light": "红灯", "v1_eligible": False}), \
             patch.object(monitor, "_enabled_external_channels", return_value=["dingtalk"]), \
             patch.object(monitor, "_enqueue", side_effect=RuntimeError("channel_timeout")):
            res = monitor.evaluate_intraday_once(now_bj=now)
        self.assertTrue(any(a.get("code") == "002245" and "硬止损" in (a.get("title") or "") for a in res["new_alerts"]))

    # 8. §8.4-1 Cache-only daily bars NEVER call fetch_tencent_daily_bars
    def test_08_cache_only_never_calls_remote_network(self):
        before = md.CACHE_ONLY_STATS["calls"]
        with patch.object(md, "resolve_data_dir", return_value=(self._tmp.name, True)), \
             patch.object(md, "fetch_tencent_daily_bars", side_effect=AssertionError("MUST NOT CALL NETWORK")) as mock_net:
            res = md.load_stock_bars_for_ab_research(
                "600999", limit=60, now_bj=dt.datetime(2026, 12, 30, 10, 0, tzinfo=md.BJ_TZ),
                allow_remote_refresh=False, enqueue_async_backfill=False,
            )
        self.assertEqual(mock_net.call_count, 0)
        self.assertGreater(md.CACHE_ONLY_STATS["calls"], before)
        self.assertFalse(res["basis_provenance_verified"])

    # 9. §8.4-2/3/4/5 Causal provenance: slow write, explicit no-time, legacy missing timestamps
    def test_09_causal_provenance_counterexamples(self):
        td = "2027-01-05"
        m1 = _make_m1(td, [(f"09:{49 + i:02d}", 9.9, 10.1, 10.0 + i * 0.01) for i in range(12)])
        now_1000 = dt.datetime(2027, 1, 5, 10, 0, 15, tzinfo=md.BJ_TZ)

        # (a) Explicit caller WITHOUT time evidence -> unclassified_explicit_no_time_evidence
        p_no_ev = rf.generate_rolling_forecasts(
            "600501", td, m1, now_bj=now_1000, horizons=(5,), families=("ewma_log_return",),
            cutoff_ab_type="type_a_uptrend_pullback",
        )
        self.assertEqual(p_no_ev[0]["cutoff_ab_type"], "unclassified")
        self.assertEqual(p_no_ev[0]["cutoff_ab_provenance"], "unclassified_explicit_no_time_evidence")

        # (b) Explicit caller WITH valid pre-cutoff time evidence -> explicit_caller_time_verified
        p_ev_ok = rf.generate_rolling_forecasts(
            "600502", td, m1, now_bj=now_1000, horizons=(5,), families=("ewma_log_return",),
            cutoff_ab_type="type_a_uptrend_pullback", cutoff_ab_evidence_at="2027-01-05 09:58:30",
        )
        self.assertEqual(p_ev_ok[0]["cutoff_ab_type"], "type_a_uptrend_pullback")
        self.assertEqual(p_ev_ok[0]["cutoff_ab_provenance"], "explicit_caller_time_verified")
        self.assertEqual(p_ev_ok[0]["cutoff_ab_ts"], "2027-01-05 09:58:30")

        # (c) Slow request crossing cutoff: recorded_at=09:59:50 (round start) BUT persisted_at=10:00:05 (> 10:00:00!)
        v1r.save_persisted_state(
            td, "600503", "dynamic",
            stage="pullback", rank=20, cycle_id=1, price=10.0, formal_allowed=False,
            evidence=["slow_write"], updated_at="2027-01-05 09:59:50",
            ab_type="type_a_uptrend_pullback", state_changed_at="2027-01-05 09:59:50",
            persisted_at="2027-01-05 10:00:05",
        )
        p_slow = rf.generate_rolling_forecasts("600503", td, m1, now_bj=now_1000, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(p_slow[0]["cutoff_ab_type"], "unclassified")
        self.assertEqual(p_slow[0]["cutoff_ab_provenance"], "unclassified_post_cutoff_mutated")

        # (d) Legacy state row with empty ab_updated_at/persisted_at -> MUST NOT be state_verified
        with db.get_conn() as c:
            c.execute(
                """INSERT INTO v1_research_signal_states
                   (trade_date, code, source, last_stage, last_rank, cycle_id, last_price, formal_allowed,
                    evidence_json, updated_at, current_stage, current_rank, ab_type, state_changed_at, ab_updated_at, persisted_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (td, "600504", "dynamic", "pullback", 20, 1, 10.0, 0, "[]", "2027-01-05 09:55:00",
                 "pullback", 20, "type_a_uptrend_pullback", "2027-01-05 09:55:00", "", ""),
            )
        p_leg = rf.generate_rolling_forecasts("600504", td, m1, now_bj=now_1000, horizons=(5,), families=("ewma_log_return",))
        self.assertEqual(p_leg[0]["cutoff_ab_type"], "unclassified")
        self.assertEqual(p_leg[0]["cutoff_ab_provenance"], "unclassified_legacy_missing_timestamp")

    # 10. §2, §9, §10.2 ASGI end-to-end APIs
    def test_10_v1105_apis_end_to_end(self):
        st, body = _asgi_request(main_app.app, "GET", "/api/v1105/monitor_templates")
        self.assertEqual(st, 200)
        self.assertIn("config", body)

        st, body = _asgi_request(main_app.app, "POST", "/api/v1105/monitor_templates",
                                 {"templates": ["v1_5d_low_research", "v1_ultrashort"], "match": "any", "alert_mode": "basic_pattern"})
        self.assertEqual(st, 200)
        self.assertEqual(body["config"]["alert_mode"], "basic_pattern")

        st, body = _asgi_request(main_app.app, "GET", "/api/v1105/alert_policy")
        self.assertEqual(st, 200)
        self.assertIn("catalog", body)

        st, body = _asgi_request(main_app.app, "POST", "/api/v1105/alert_policy", {"mode": "selected", "apply_quick_mode": True})
        self.assertEqual(st, 200)
        self.assertEqual(body["policy"]["mode"], "selected")

        st, body = _asgi_request(main_app.app, "GET", "/api/v1105/prep_schedule")
        self.assertEqual(st, 200)
        self.assertEqual(body["premarket_start_time"], "09:00")

        st, body = _asgi_request(main_app.app, "POST", "/api/v1105/prep_schedule", {"premarket_start_time": "08:50"})
        self.assertEqual(st, 200)
        self.assertEqual(body["schedule"]["premarket_start_time"], "08:50")

        st, body = _asgi_request(main_app.app, "GET", "/api/v1105/premarket/readiness")
        self.assertEqual(st, 200)
        self.assertEqual(len(body["items"]), 8)

        st, body = _asgi_request(main_app.app, "GET", "/api/v1105/premarket/funnel_report")
        self.assertEqual(st, 200)
        self.assertIn("zero_candidate_reason", body)

        st, body = _asgi_request(main_app.app, "GET", "/api/v1105/alert_stats")
        self.assertEqual(st, 200)
        self.assertTrue(body["frozen_2027_protocol_unchanged"])

        st, body = _asgi_request(main_app.app, "GET", "/api/v1105/health/why_no_alert")
        self.assertEqual(st, 200)
        self.assertTrue(len(body["reasons"]) >= 1)

        # User mark endpoint on an alert
        al = db.add_alert("600519", "贵州茅台", "obs_research", "测试提醒", "正文", 1500.0)
        st, body = _asgi_request(main_app.app, "POST", f"/api/alerts/{al['id']}/mark", {"mark": "watch"})
        self.assertEqual(st, 200)
        st, alerts_body = _asgi_request(main_app.app, "GET", "/api/alerts?history=true")
        self.assertEqual(st, 200)
        matched = [a for a in alerts_body["alerts"] if a["id"] == al["id"]]
        self.assertEqual(matched[0]["user_mark"], "watch")

    def test_11_per_stock_override_and_p0_invariant(self):
        """Section 5: Per-stock alert rule override vs inherit global; P0 hard_stop can NEVER be muted per stock."""
        alert_policy.save_policy({
            "mode": "custom",
            "rules": {"research_approaching": {"in_app": True, "dingtalk": True, "local_record": True}},
            "stock_overrides": {
                "600519": {
                    "inherit": False,
                    "rules": {
                        "research_approaching": {"in_app": False, "dingtalk": False, "local_record": False},
                        "hard_stop": {"in_app": False, "dingtalk": False, "local_record": False},
                    },
                },
                "000001": {"inherit": True, "rules": {"research_approaching": {"in_app": False, "dingtalk": False}}},
            },
        })
        now = dt.datetime(2027, 1, 5, 10, 15, 0, tzinfo=md.BJ_TZ)
        # 600519 non-critical research_approaching muted by per-stock override (inherit=False)
        d_muted = alert_policy.decide_and_log(
            "research_approaching", code="600519", event_uid="ov:600519:l5", now=now, enabled_external=["dingtalk"]
        )
        self.assertEqual(d_muted["decision"], "suppressed")
        # 000001 has inherit=True -> inherits global research_approaching (deliver!)
        d_inh = alert_policy.decide_and_log(
            "research_approaching", code="000001", event_uid="ov:000001:l5", now=now, enabled_external=["dingtalk"]
        )
        self.assertEqual(d_inh["decision"], "deliver")
        # 600519 P0 hard_stop CANNOT be muted even with per-stock override!
        d_p0 = alert_policy.decide_and_log(
            "hard_stop", code="600519", event_uid="ov:600519:p0", now=now, enabled_external=["dingtalk"]
        )
        self.assertEqual(d_p0["priority"], "P0")
        self.assertTrue(d_p0["in_app"])
        self.assertTrue(d_p0["local_record"])
        self.assertNotEqual(d_p0["decision"], "suppressed")

    def test_12_multi_strategy_funnel_union_and_intersection(self):
        """Section 3.5: Multi-strategy premarket funnel deduplication, union, and intersection."""
        db.save_scan_history("v1_ultrashort", "V1超短", "2027-01-05", "green", [
            {"code": "600519", "name": "贵州茅台"}, {"code": "002245", "name": "蔚蓝锂芯"},
        ])
        db.save_scan_history("v2_slowbull", "V2.1慢牛", "2027-01-05", "green", [
            {"code": "002245", "name": "蔚蓝锂芯"}, {"code": "603088", "name": "宁波精达"},
        ])
        st_u, body_u = _asgi_request(
            main_app.app, "GET", "/api/v1105/premarket/funnel_report?strategy_ids=v1_ultrashort,v2_slowbull&set_mode=union"
        )
        self.assertEqual(st_u, 200)
        self.assertEqual(body_u["union_count"], 3)
        self.assertEqual(body_u["intersection_count"], 1)
        self.assertEqual(len(body_u["candidates"]), 3)

        st_i, body_i = _asgi_request(
            main_app.app, "GET", "/api/v1105/premarket/funnel_report?strategy_ids=v1_ultrashort,v2_slowbull&set_mode=intersection"
        )
        self.assertEqual(st_i, 200)
        self.assertEqual(len(body_i["candidates"]), 1)
        self.assertEqual(body_i["candidates"][0]["code"], "002245")
        self.assertEqual(set(body_i["candidates"][0]["matched_strategies"]), {"v1_ultrashort", "v2_slowbull"})

    def test_13_v0_trajectory_non_trading_day_and_insufficient_data_no_http_500(self):
        """Section 3.9: V0 premarket trajectory entry returns clean explicit status (NEVER HTTP 500) on non-trading day or insufficient bars."""
        # Non-trading Saturday 2027-01-02
        st_wk, body_wk = _asgi_request(
            main_app.app, "POST", "/api/stocks/600519/trajectory/generate",
            {"version": "V0", "trade_date": "2027-01-02"},
        )
        self.assertNotEqual(st_wk, 500)
        self.assertEqual(st_wk, 200)
        self.assertFalse(body_wk["ok"])
        self.assertIn(body_wk["status"], ("rejected_by_guard", "runtime_error"))
        self.assertTrue(bool(body_wk["message"]))

        # Insufficient bars on a real trading day
        with patch.object(md, "load_stock_bars", return_value=([], False)):
            st_emp, body_emp = _asgi_request(
                main_app.app, "POST", "/api/stocks/600519/trajectory/generate",
                {"version": "V0", "trade_date": "2027-01-05"},
            )
        self.assertNotEqual(st_emp, 500)
        self.assertEqual(st_emp, 200)
        self.assertFalse(body_emp["ok"])
        self.assertTrue(bool(body_emp["message"]))


if __name__ == "__main__":
    unittest.main()
