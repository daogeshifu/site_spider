"""Offline checks for crawl limits, redirects, host scheduling and robots handling."""

from __future__ import annotations

import gzip
import io
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from site_spider.config import AppConfig, load_config
from site_spider.http_client import CrawlStoppedError, HttpResponse, ResilientHttpClient
from site_spider.runtime.network import Response
from site_spider.runtime.robots import MultiHostRobotsCache
from site_spider.scope import normalize_url

ORIGIN = "https://example.org"


def redirect(path: str, status: int, location: str) -> HttpResponse:
    return HttpResponse(ORIGIN + path, status, "text/html", b"", {"location": location})


class HttpPolicyTests(unittest.TestCase):
    def setUp(self):
        self.client = ResilientHttpClient("SiteSpider", retries=1, delay=0)
        self.addCleanup(self.client.close)

    def test_each_page_hop_checked_before_fetch_and_blocked_chain_kept(self):
        guard = Mock(side_effect=["", "robots 拒绝"])
        self.client.redirect_guard = guard
        first = redirect("/old", 301, "next")
        second = redirect("/next", 302, "/private#top")
        with patch.object(self.client, "_single_hop", side_effect=[first, second]) as hop:
            result = self.client.request(ORIGIN + "/old", skip_binary_body=True)
        self.assertEqual([c.args[0] for c in hop.call_args_list], [first.url, second.url])
        self.assertEqual(guard.call_args_list, [
            call(first.url, second.url), call(second.url, ORIGIN + "/private"),
        ])
        self.assertEqual(result.url, second.url)
        self.assertEqual(result.status, 302)
        self.assertEqual(result.redirect_blocked_reason, "robots 拒绝")
        self.assertEqual(result.redirect_chain, [
            {"from": first.url, "to": second.url, "status_code": 301},
            {"from": second.url, "to": ORIGIN + "/private", "status_code": 302},
        ])

    def test_robots_discovery_does_not_recursively_invoke_page_guard(self):
        self.client.redirect_guard = Mock(return_value="not a page")
        first = redirect("/robots.txt", 307, "/rules")
        final = HttpResponse(ORIGIN + "/rules", 200, "text/plain", b"User-agent: *", {})
        with patch.object(self.client, "_single_hop", side_effect=[first, final]):
            result = self.client.request(first.url)
        self.client.redirect_guard.assert_not_called()
        self.assertEqual(result.status, 200)
        self.assertEqual(result.redirect_chain, [{"from": first.url, "to": final.url, "status_code": 307}])
        self.assertEqual(result.redirect_blocked_reason, "")

    def test_api_redirect_checks_target_without_restricting_it_to_page_scope(self):
        check = Mock(return_value=False)
        self.client.redirect_guard = Mock(return_value="page scope")
        moved = redirect("/feed", 307, "https://cdn.test/private")
        with patch.object(self.client, "_single_hop", return_value=moved) as hop:
            with self.assertRaisesRegex(ValueError, "robots.txt"):
                self.client.get_json(moved.url, redirect_allowed=check)
        self.client.redirect_guard.assert_not_called()
        check.assert_called_once_with("https://cdn.test/private")
        hop.assert_called_once()

    def test_successful_and_unreachable_landing_pages_keep_the_chain(self):
        self.client.redirect_guard = Mock(return_value="")
        for landing in (HttpResponse(ORIGIN + "/new", 200, "text/html", b"ok", {}), TimeoutError("timeout")):
            first = redirect("/old", 301, "/new")
            with self.subTest(landing=landing), patch.object(self.client, "_single_hop", side_effect=[first, landing]):
                result = self.client.request(first.url, skip_binary_body=True)
                self.assertEqual(result.redirect_chain, [{"from": first.url, "to": ORIGIN + "/new", "status_code": 301}])
                if isinstance(landing, Exception):
                    self.assertIn("timeout", result.redirect_blocked_reason)
                    self.assertEqual(result.status, 301)
                else:
                    self.assertEqual(result.redirect_blocked_reason, "")
                    self.assertEqual(result.status, 200)
                    self.assertEqual(result.url, ORIGIN + "/new")

    def test_redirect_cycles_invalid_targets_and_hop_limit_keep_evidence(self):
        cases = [
            ([redirect("/0", 301, "/1"), redirect("/1", 308, "/0#again")], "循环"),
            ([redirect("/0", 302, "https://[bad")], "无效"),
            ([redirect("/0", 302, "")], "缺少"),
            ([redirect(f"/{i}", 302, f"/{i + 1}") for i in range(7)], "次数过多"),
        ]
        for hops, explanation in cases:
            with self.subTest(reason=explanation), patch.object(self.client, "_single_hop", side_effect=hops) as hop:
                result = self.client.request(ORIGIN + "/0", skip_binary_body=True)
                self.assertEqual(hop.call_count, len(hops))
                self.assertEqual(len(result.redirect_chain), len(hops))
                self.assertIn(explanation, result.redirect_blocked_reason)

    def test_body_limits_and_simulator_constructor_compatibility(self):
        for wire, encoding, expected in [
            (b"a" * 129, "", True),
            (gzip.compress(b"a" * 500), "gzip", True),
            (gzip.compress(b"a" * 128), "gzip", False),
            (b"a" * 128, "", False),
        ]:
            with self.subTest(encoding=encoding, expected=expected):
                body, truncated = self.client._read_body(io.BytesIO(wire), encoding, 128)
                self.assertEqual(body, b"a" * 128)
                self.assertIs(truncated, expected)
        result = Response(ORIGIN, 200, "text/html", b"", {}, {"User-Agent": "test"}, False)
        self.assertEqual(result.request_headers, {"User-Agent": "test"})
        self.assertIs(result.truncated, False)
        self.assertEqual(result.redirect_chain, [])

    def test_host_slots_rechecked_on_wake_and_separate_for_each_host(self):
        clock = [0.0]

        def advance(seconds):
            clock[0] += seconds

        with patch("site_spider.http_client.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.client, "_sleep_interruptible", side_effect=advance):
            self.client._wait_host_budget("example.org")
            self.client.set_host_min_delay("EXAMPLE.ORG", 2)
            slots = []
            for _ in range(6):
                self.client._wait_host_budget("example.org")
                slots.append(clock[0])
            self.assertEqual(slots, [2, 4, 6, 8, 10, 12])
            self.client.note_host_backoff("example.org", 5)
            self.client._wait_host_budget("other.org")
            self.assertEqual(clock[0], 12)
            self.client._wait_host_budget("example.org")
            self.assertEqual(clock[0], 17)

        # Another worker receives Retry-After during our first sleep.
        def delayed_wakeup(seconds):
            if clock[0] == 17:
                self.client.note_host_backoff("example.org", 8)
            advance(seconds)

        with patch("site_spider.http_client.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.client, "_sleep_interruptible", side_effect=delayed_wakeup):
            self.client._wait_host_budget("example.org")
            self.assertEqual(clock[0], 25)


class RobotsPolicyTests(unittest.TestCase):
    def test_unreachable_or_partial_rules_deny_then_retry(self):
        for error in [(503, ""), (429, ""), (206, "User-agent: *\nAllow: /"), TimeoutError()]:
            with self.subTest(error=error):
                fetch = Mock(side_effect=[error, (200, "\ufeffUser-agent: *\nDisallow: /private")])
                cache = MultiHostRobotsCache("SiteSpider", fetch)
                self.assertFalse(cache.can_fetch(ORIGIN + "/public"))
                self.assertTrue(cache.can_fetch(ORIGIN + "/public"))
                self.assertFalse(cache.can_fetch(ORIGIN + "/private"))
                self.assertEqual(fetch.call_count, 2)

    def test_absent_file_is_cached_and_stop_is_propagated(self):
        fetch = Mock(return_value=(404, ""))
        cache = MultiHostRobotsCache("SiteSpider", fetch)
        self.assertTrue(cache.can_fetch(ORIGIN + "/one"))
        self.assertTrue(cache.can_fetch(ORIGIN + "/two"))
        fetch.assert_called_once_with(ORIGIN + "/robots.txt")
        fetch.side_effect = CrawlStoppedError()
        with self.assertRaises(CrawlStoppedError):
            cache.can_fetch("https://other.org/")

    def test_defaults_and_explicit_environment_overrides(self):
        missing = Path(__file__).parent / "missing-test-config.env"
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_config(missing)
            self.assertTrue(cfg.respect_robots)
            self.assertEqual(cfg.default_max_sitemaps, 80)
            self.assertEqual(cfg.default_max_adapter_urls, 0)
            self.assertEqual(cfg.strip_query_params, AppConfig().strip_query_params)
            self.assertEqual(
                normalize_url(ORIGIN + "/?from=25&ref=x&utm_medium=test", strip_query_params=cfg.strip_query_params),
                ORIGIN + "/?from=25&ref=x",
            )
        with patch.dict(os.environ, {
            "RESPECT_ROBOTS": "false", "STRIP_QUERY_PARAMS": "from,ref",
            "DEFAULT_MAX_SITEMAPS": "0", "DEFAULT_MAX_ADAPTER_URLS": "25",
        }, clear=True):
            cfg = load_config(missing)
            self.assertFalse(cfg.respect_robots)
            self.assertEqual(cfg.strip_query_params, ("from", "ref"))
            self.assertEqual(cfg.to_public_dict()["default_max_sitemaps"], 0)
            self.assertEqual(cfg.to_public_dict()["default_max_adapter_urls"], 25)
