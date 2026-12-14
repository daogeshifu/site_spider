"""Exercise the real HTTP redirect loop, robots, crawler storage and exports without sockets."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from site_spider.config import AppConfig
from site_spider.crawler import SiteCrawler
from site_spider.http_client import HttpResponse
from site_spider.models import CrawlRequest

ORIGIN = "https://example.org"
WWW = "https://www.example.org"
OLD = ORIGIN + "/de/old"
NEW = ORIGIN + "/de/new/"


def moved(url: str, location: str, status: int = 301) -> HttpResponse:
    return HttpResponse(url, status, "text/html", b'<a href="/de/ignored">Ignored</a>', {"location": location})


def page(url: str, body: str) -> HttpResponse:
    return HttpResponse(url, 200, "text/html; charset=utf-8", body.encode(), {})


class RedirectIntegrationTests(unittest.TestCase):
    def crawl(self, routes, *, entry=OLD, rules="User-agent: *\nAllow: /"):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = AppConfig(output_dir=Path(temp.name), export_xlsx=False)
        req = CrawlRequest(
            entry, scope="subpath", custom_subpath="/de/", respect_robots=True,
            discover_js_links=False, enable_site_adapters=False, use_sitemap=False,
            export_xlsx=False, workers=1, max_pages=8, retries=1, delay=0,
        )
        self.crawler = SiteCrawler("offline", req, config)
        self.addCleanup(self.crawler.close)
        self.calls = []
        unexpected = []

        def fetch(url, *args, **kwargs):
            self.calls.append(url)
            if url in (ORIGIN + "/robots.txt", WWW + "/robots.txt"):
                return HttpResponse(url, 200, "text/plain", rules.encode(), {})
            if url not in routes:
                unexpected.append(url)
                raise AssertionError(f"Unplanned request: {url}")
            result = routes[url]
            if isinstance(result, Exception):
                raise result
            return result

        with patch.object(self.crawler.client, "_single_hop", side_effect=fetch):
            self.snapshot = self.crawler.run_blocking()
        self.assertEqual(unexpected, [])
        self.assertEqual(self.snapshot.status, "completed", self.snapshot.error_message)
        self.rows = {row["url"]: row for row in self.crawler.store.fetch_all_rows()}
        folder = self.crawler.output_dir
        self.summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
        with (folder / "urls.csv").open(encoding="utf-8-sig", newline="") as report:
            self.csv_rows = {row["url"]: row for row in csv.DictReader(report)}
        return self.rows[entry]

    def test_301_keeps_both_statuses_and_resolves_links_against_landing_page(self):
        child = NEW + "child"
        row = self.crawl({
            OLD: moved(OLD, "new/"),
            NEW: page(NEW, '<title>Landing</title><a href="child">More</a>'),
            child: page(child, "<title>Child</title>"),
        })
        self.assertEqual(self.calls, [ORIGIN + "/robots.txt", OLD, NEW, child])
        self.assertEqual((row["original_status"], row["http_status"]), (301, 200))
        self.assertEqual((row["final_url"], row["title"], row["is_crawled"]), (NEW, "Landing", 1))
        self.assertEqual(self.rows[child]["parent_url"], NEW)
        chain = [{"from": OLD, "to": NEW, "status_code": 301}]
        self.assertEqual(json.loads(row["redirect_chain"]), chain)
        self.assertEqual(json.loads(self.csv_rows[OLD]["redirect_chain"]), chain)
        self.assertEqual(self.csv_rows[OLD]["original_status"], "301")
        self.assertEqual(self.csv_rows[OLD]["http_status"], "200")
        self.assertEqual(self.csv_rows[OLD]["final_url"], NEW)
        self.assertEqual(self.summary["redirect_urls"], 1)
        self.assertEqual(self.snapshot.html_pages, 2)
        self.assertEqual(self.crawler.store.query_urls(crawl_state="redirected")["total"], 1)

    def test_robots_blocks_second_hop_before_it_is_fetched(self):
        intermediate = ORIGIN + "/de/middle"
        row = self.crawl(
            {OLD: moved(OLD, intermediate), intermediate: moved(intermediate, NEW, 302)},
            rules="User-agent: *\nDisallow: /de/new/",
        )
        self.assertEqual(self.calls, [ORIGIN + "/robots.txt", OLD, intermediate])
        self.assertIn("robots", row["error_msg"].lower())
        self.assertEqual((row["original_status"], row["http_status"]), (301, 302))
        self.assertEqual(row["is_crawled"], -1)
        self.assertEqual(json.loads(row["redirect_chain"])[1], {"from": intermediate, "to": NEW, "status_code": 302})
        self.assertEqual(self.summary["html_pages"], 0)

    def test_scope_rejection_precedes_even_the_other_hosts_robots_request(self):
        for target in (ORIGIN + "/fr/new", "https://other.example.net/de/new/"):
            with self.subTest(target=target):
                row = self.crawl({OLD: moved(OLD, target)})
                self.assertEqual(self.calls, [ORIGIN + "/robots.txt", OLD])
                self.assertIn("范围", row["error_msg"])
                self.assertEqual(row["is_crawled"], -1)
                self.assertEqual(json.loads(row["redirect_chain"])[0]["to"], target)
                self.assertEqual(self.snapshot.html_pages, 0)

    def test_entry_alias_can_continue_on_www_and_discover_children(self):
        entry, alias, landing = ORIGIN + "/de/", WWW + "/de/", WWW + "/de/home/"
        child = landing + "news"
        row = self.crawl({
            entry: moved(entry, alias),
            alias: moved(alias, "home/", 308),
            landing: page(landing, '<a href="news">News</a>'),
            child: page(child, "<title>Article</title>"),
        }, entry=entry)
        self.assertEqual(self.calls, [ORIGIN + "/robots.txt", entry, WWW + "/robots.txt", alias, landing, child])
        self.assertEqual(row["final_url"], landing)
        self.assertEqual([step["status_code"] for step in json.loads(row["redirect_chain"])], [301, 308])
        self.assertEqual(self.rows[child]["is_crawled"], 1)

    def test_www_alias_still_enforces_robots_and_subdirectory_on_next_hop(self):
        entry, alias = ORIGIN + "/de/", WWW + "/de/"
        for target, reason in ((WWW + "/de/private", "robots"), (WWW + "/fr/home/", "范围")):
            with self.subTest(target=target):
                row = self.crawl(
                    {entry: moved(entry, alias), alias: moved(alias, target, 302)},
                    entry=entry, rules="User-agent: *\nDisallow: /de/private",
                )
                self.assertEqual(self.calls, [ORIGIN + "/robots.txt", entry, WWW + "/robots.txt", alias])
                self.assertEqual(row["is_crawled"], -1)
                self.assertIn(reason, row["error_msg"].lower())
                self.assertEqual(json.loads(row["redirect_chain"])[1]["to"], target)

    def test_network_failure_and_non_html_are_not_html_pages(self):
        for response, status in (
            (TimeoutError("offline timeout"), 0),
            (HttpResponse(OLD, 200, "application/json", b'{"ok":true}', {}), 200),
        ):
            with self.subTest(status=status):
                row = self.crawl({OLD: response})
                self.assertEqual(row["http_status"], status)
                self.assertEqual(self.snapshot.html_pages, 0)
                self.assertEqual(self.summary["html_pages"], 0)
                self.assertEqual(self.summary["requested_urls"], 1)
                self.assertEqual(self.summary["response_urls"], int(status != 0))
                self.assertEqual(self.summary["failed_pages"], int(status == 0))

    def test_timeout_after_redirect_keeps_301_evidence_without_html_success(self):
        row = self.crawl({OLD: moved(OLD, NEW), NEW: TimeoutError("offline timeout")})
        self.assertEqual(self.calls, [ORIGIN + "/robots.txt", OLD, NEW])
        self.assertEqual(row["original_status"], 301)
        self.assertIn("timeout", row["error_msg"])
        self.assertEqual(json.loads(row["redirect_chain"])[0]["to"], NEW)
        self.assertEqual(row["is_crawled"], -1)
        self.assertEqual(self.summary["html_pages"], 0)
