import contextlib
import datetime as dt
import json
import unittest
from unittest.mock import patch
from tests import isolation, test_v172_regression as base
from tests.test_v171_integration import _build_qt_line
from backend import db, market_data, strategies, intraday_scanner as scan, telemetry


class Replay(unittest.TestCase):
    def replay(self, case):
        fixture = base.IsolatedV172RegressionTest()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fake, now, calls = fixture.raw_round_fixture()
        clock = [now]
        day, code = "2026-12-25", "600502"
        if case == "C":
            with db.get_conn() as c:
                c.execute(
                    "UPDATE active_discovery_plans SET effective_at='2026-12-25 10:20:09'"
                )
        counts = [0, 0]

        def http(url, *args, **kw):
            if "qt.gtimg.cn" in url:
                counts[0] += 1
                if case == "D":
                    ts = clock[0].strftime("%Y%m%d%H%M%S")
                    return (
                        fake(url)
                        .replace("20261225102603", ts)
                        .replace("20261225102605", ts)
                    )
                if case in ("A", "ratio") and counts[0] == 2:
                    last = 7.90 if case == "A" else 8.28
                    return (
                        fake(url).splitlines()[0]
                        + "\n"
                        + _build_qt_line(
                            "sh600502",
                            "合成",
                            code,
                            last,
                            8.20,
                            8.22,
                            8.32,
                            min(last, 8.0),
                            8.28,
                            "20261225102608",
                            v_ratio=2.60 if case == "ratio" else 0.85,
                        )
                    )
            if "mkline" in url:
                counts[1] += 1
                if case == "D":
                    raise OSError("m1 unavailable")
                raw = json.loads(fake(url))
                bars = raw["data"]["sh600502"]["m1"]
                if case == "C":
                    bars.pop(0)
                if case.startswith("B") and case != "B_missing":
                    bars.append(
                        [
                            "202612251026",
                            "8.28",
                            "8.28",
                            "8.30",
                            "8.18" if case == "B_ok" else "7.90",
                            "100",
                            {},
                            "0.0",
                        ]
                    )
                return json.dumps(raw)
            if "minute/query" in url:
                if case == "D":
                    raise OSError("minute unavailable")
                if case == "B_ok":
                    raw = json.loads(fake(url))
                    raw["data"]["sh600502"]["data"]["data"].append(
                        "1026 8.28 2000 1624000.00"
                    )
                    return json.dumps(raw)
            if "np-anotice" in url and case.startswith("B"):
                clock[0] = now.replace(second={"B14": 14, "B15": 15}.get(case, 20))
            return fake(url, *args, **kw)

        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(market_data, "_http_get", side_effect=http)
            )
            for mod in (scan, market_data, strategies):
                stack.enter_context(
                    patch.object(mod, "now_beijing", side_effect=lambda: clock[0])
                )
            send = stack.enter_context(
                patch.object(scan, "dispatch_external_notification")
            )
            if case == "D":
                for minute in (20, 21):
                    clock[0] = now.replace(minute=minute)
                    scan.run_discovery_round(source="auto")
                summary = telemetry.get_daily_telemetry_summary(day)
                self.assertIn("分钟", summary["rounds"]["scan_vs_hit_diagnosis"])
                self.assertGreater(summary["rounds"]["expected_auto_rounds"], 2)
                self.assertEqual(summary["rounds"]["auto_success_rounds"], 0)
                self.assertEqual(
                    summary["outages_and_restarts"]["longest_outage_sec"], 0
                )
            else:
                result = scan.run_discovery_round(source="auto")
                if case == "A":
                    clock[0] = now.replace(second=12)
                    scan.run_discovery_round(source="manual", force=True)
                    scan.reset_scanner_runtime_state()
                    scan.run_discovery_round(source="auto")
                if case in ("A", "B", "B15"):
                    self.assertTrue(db.is_code_voided_today(day, code))
                    self.assertEqual(
                        db.get_active_discovery_plan(day, code)["status"], "voided"
                    )
                if case == "C":
                    self.assertEqual(
                        result["stage1_candidates"][0]["stage2_status"],
                        "history_gap_unverified",
                    )
                if case == "ratio":
                    self.assertIn(
                        "量比已超限", result["stage1_candidates"][0]["comparison"]
                    )
                hits = [
                    r
                    for r in db.list_opportunity_events(day)
                    if r["status"] == "shadow_ready"
                ]
                self.assertEqual(
                    len(hits), int(case in ("B_ok", "B14", "control", "ratio"))
                )
                if case in ("B_ok", "B", "B15", "B_missing"):
                    self.assertGreaterEqual(counts[1], 2)
            send.assert_not_called()

    def test_a_breach(self):
        self.replay("A")

    def test_b_cross(self):
        self.replay("B")

    def test_b_before(self):
        self.replay("B14")

    def test_b_boundary(self):
        self.replay("B15")

    def test_b_missing(self):
        self.replay("B_missing")

    def test_b_fresh(self):
        self.replay("B_ok")

    def test_c_gap(self):
        self.replay("C")

    def test_d_outage(self):
        self.replay("D")

    def test_control(self):
        self.replay("control")

    def test_strategy_comparison_only(self):
        self.replay("ratio")
