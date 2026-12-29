from tests import isolation
import datetime as dt
from email.utils import format_datetime
import json, time, unittest
from unittest.mock import patch, MagicMock
import app
from backend import net, operations, intraday_scanner as scanner, monitor, market_data
from tests.test_v171_integration import _asgi_request
from tests import test_v172_regression as base


class Runtime(unittest.TestCase):
    def setUp(self):
        f = base.IsolatedV172RegressionTest()
        f.setUp()
        self.addCleanup(f.tearDown)
        net.reset_host_backoff()
        self.addCleanup(net.reset_host_backoff)
        self.now = dt.datetime(2026, 12, 29, 10, 15, tzinfo=market_data.BJ_TZ)

    def test_proxy_generation_loopback_and_refresh(self):
        with (
            patch("urllib.request.getproxies") as config,
            patch("urllib.request.proxy_bypass", return_value=False),
        ):
            for port in (0, 11111, 0, 22222):
                config.return_value = (
                    {"https": f"http://127.0.0.1:{port}"} if port else {}
                )
                routes = net._get_ordered_routes("overseas", "https://fixture.invalid")
                self.assertEqual(len(routes), 1 + bool(port))
                if port:
                    self.assertIn(str(port), routes[0][1].mapped_proxies["https"])
                    session = net._session("overseas", "系统代理", routes[0][1])
                    self.assertIn(str(port), session.proxies["https"])
                    self.assertFalse(session.trust_env)
                self.assertEqual(
                    len(net._get_ordered_routes("overseas", "http://127.0.0.1")), 1
                )
            with patch("urllib.request.proxy_bypass", return_value=True):
                self.assertEqual(
                    len(net._get_ordered_routes("domestic", "https://fixture.invalid")),
                    1,
                )

    def test_get_post_errors(self):
        for use_requests in (False, True):
            a, b = MagicMock(), MagicMock()
            for obj, raw in [(a, b"<html>proxy"), (b, b'{"price":23}')]:
                obj.open.return_value.__enter__.return_value.read.return_value = raw
                resp = obj.get.return_value.__enter__.return_value
                resp.status_code = 200
                resp.iter_content.return_value = [raw]
            with (
                patch.object(
                    net,
                    "_get_ordered_routes",
                    return_value=[("直连", a), ("系统代理", b)],
                ),
                patch.object(net, "_requests_mod", use_requests or None),
                patch.object(net, "_session", side_effect=[a, b]),
            ):
                self.assertIn(
                    "price",
                    net.smart_get(
                        "https://fixture.invalid",
                        validator=lambda text: "price" in text,
                    ),
                )
        for error in [
            TimeoutError(),
            net.urllib.error.HTTPError("https://fixture.invalid", 504, "", {}, None),
        ]:
            a, b = MagicMock(), MagicMock()
            a.open.side_effect = error
            with (
                patch.object(
                    net,
                    "_get_ordered_routes",
                    return_value=[("直连", a), ("系统代理", b)],
                ),
                self.assertRaises(net.AmbiguousDeliveryError),
            ):
                net.smart_post_json("https://fixture.invalid", {})
            b.open.assert_not_called()

    def test_429(self):
        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=800)
        self.assertGreater(
            net.record_host_429(
                "fixture", "scanner", format_datetime(future, usegmt=True)
            ),
            798,
        )
        self.assertEqual(net.record_host_429("second", "scanner", "720"), 720)
        with self.assertRaises(net.RateLimitError):
            net.smart_get("https://fixture", route_group="scanner")

    def test_status_no_sql_health_and_export_privacy(self):
        with patch("sqlite3.connect", side_effect=AssertionError):
            self.assertEqual(_asgi_request(app.app, "GET", "/api/healthz")[0], 200)
        operations.event("email", "https://x?token=PRIVATE", "SECRET", at=self.now)
        operations.event("star", "QUOTE_STALE", "600123", at=self.now)
        out = app.export_diagnostics("2026-12-29").body.decode()
        for bad in ["PRIVATE", "600123", "SECRET", "/tmp/", "@", "http:"]:
            self.assertNotIn(bad, out)
        self.assertIn("NO_AUTO_ROUNDS", out)

    def test_health_age_and_lunch(self):
        with patch.dict(
            scanner.SCANNER_STATE,
            dict(
                last_auto_success_at="10:00:00",
                auto_success_time=self.now.replace(minute=0).isoformat(),
                consecutive_auto_failures=0,
            ),
        ):
            self.assertEqual(
                scanner._compute_auto_health(True, True, self.now)[0], "error"
            )
            self.assertEqual(
                scanner._compute_auto_health(True, True, self.now.replace(hour=12))[0],
                "idle_closed",
            )
            self.assertEqual(
                scanner._compute_auto_health(True, True, self.now.replace(hour=13))[0],
                "starting",
            )
        report = operations.coverage(
            [
                dict(
                    ts="2026-12-29 10:15:00",
                    ok=True,
                    reachable_count=573,
                    coverage_pct=0.17,
                )
            ],
            "2026-12-29",
            60,
            45,
        )
        self.assertEqual(report["expected_seconds"], 14400)
        self.assertEqual(report["effective_seconds"], 0)
        self.assertIn("LOW_COVERAGE", report["reason_counts"])
