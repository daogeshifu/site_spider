"""Offline crawl lifecycle tests using real queues, parsing, exports and temporary caches."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from site_spider.adapters.huawei_community import HuaweiCommunityAdapter
from site_spider.config import AppConfig
from site_spider.crawler import SiteCrawler
from site_spider.http_client import HttpResponse
from site_spider.models import CrawlRequest

ROOT = "https://shop.test/"


class CrawlCoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = AppConfig(output_dir=Path(temp.name), export_xlsx=False)
        self.pages = {}
        self.calls = []

    def fetch(self, url, **kwargs):
        self.calls.append(url)
        body = self.pages.get(url)
        if callable(body):
            body = body()
        if isinstance(body, HttpResponse):
            return body
        if not body:
            return HttpResponse(url, 404, "", b"", {})
        path = urlsplit(url).path
        mime = "text/plain" if path == "/robots.txt" else "application/xml" if path.endswith(".xml") else "text/html"
        return HttpResponse(url, 200, mime, body.encode(), {})

    def crawl(self, url=ROOT, **options):
        defaults = dict(use_sitemap=False, export_xlsx=False, delay=0, workers=4, cache_mode="supplement")
        self.crawler = SiteCrawler("test", CrawlRequest(url, **{**defaults, **options}), self.cfg)
        self.calls.clear()
        try:
            with patch.object(self.crawler.client, "request", side_effect=self.fetch):
                snap = self.crawler.run_blocking()
            self.rows = {r["url"]: r for r in self.crawler.store.fetch_all_rows()}
            self.reason = self.crawler.store.get_meta("finish_reason")
        finally:
            self.crawler.close()
        self.assertEqual(snap.finish_reason, self.reason)
        return snap

    def test_follow_list_chain_then_expand_only_skipped_products(self):
        self.pages[ROOT] = '<a href="?page=1">catalog</a>'
        for page in range(1, 13):
            next_page = f'<link rel="next" href="?page={page + 1}">' if page < 12 else ""
            self.pages[f"{ROOT}?page={page}"] = next_page + f'<a href="/product/{page}/">Product {page}</a>'
            self.pages[f"{ROOT}product/{page}/"] = f"<h1>Product {page}</h1>"
        first = self.crawl(max_depth=2)
        self.assertEqual((first.discovered_urls, first.requested_urls, first.skipped_by_pattern_limit), (25, 23, 2))
        self.assertEqual(first.coverage_pct, 92.0)
        self.assertEqual(first.finish_reason, "partial")
        self.assertIsNone(first.progress_pct)
        self.assertEqual(sum(r["is_pagination"] and r["is_crawled"] == 1 for r in self.rows.values()), 12)
        second = self.crawl(max_depth=2, detail_per_pattern=0)
        self.assertEqual(second.finish_reason, "exhausted")
        self.assertEqual((second.requested_urls, second.coverage_pct), (25, 100.0))
        self.assertEqual(sum("/product/" in u for u in self.calls), 2)

    def test_one_page_budget_advances_even_when_entry_refresh_is_due(self):
        self.pages[ROOT] = '<a href="/product/1/">A</a><a href="/product/2/">B</a>'
        self.pages[ROOT + "product/1/"] = self.pages[ROOT + "product/2/"] = "<p>Details</p>"
        for expected in (1, 2, 3):
            snap = self.crawl(max_pages=1)
            self.assertEqual(snap.requested_this_run, 1)
            self.assertEqual(snap.requested_urls, expected)
            if expected < 3:
                self.assertEqual(snap.finish_reason, "page_limit")
                self.assertIsNone(snap.progress_pct)
        self.assertEqual(snap.coverage_pct, 100)
        self.assertEqual(self.crawl(max_pages=1).finish_reason, "exhausted")

    def test_one_page_budget_is_not_consumed_repeatedly_by_broken_entry_js(self):
        self.pages[ROOT] = '<script src="app.js"></script><a href="/product/1/">Product</a>'
        self.pages[ROOT + "product/1/"] = "<p>OK</p>"
        with patch("site_spider.crawler.renderer.capture", return_value={"status": "failed", "reason": "timeout"}):
            self.assertEqual(self.crawl(max_pages=1).requested_urls, 1)
            second = self.crawl(max_pages=1)
            self.assertIn(ROOT + "product/1/", self.calls)
            self.assertEqual((second.requested_urls, second.js_incomplete_pages), (2, 1))

    def test_transient_error_retries_without_using_success_slot(self):
        a, b = ROOT + "product/1/", ROOT + "product/2/"
        self.pages.update({ROOT: '<a href="/product/1/">A</a><a href="/product/2/">B</a>',
                           a: HttpResponse(a, 503, "text/html", b"Down", {}), b: "<title>OK</title>"})
        snap = self.crawl(detail_per_pattern=1, workers=1)
        self.assertEqual((snap.failed_pages, snap.html_pages, snap.skipped_by_pattern_limit), (1, 2, 0))
        self.assertEqual(snap.coverage_pct, 100)
        self.assertEqual(snap.finish_reason, "partial")
        self.pages[a] = "<title>Restored</title>"
        retry = self.crawl(detail_per_pattern=0)
        self.assertEqual((retry.failed_pages, retry.html_pages), (0, 3))
        self.assertEqual(self.rows[a]["error_msg"], "")
        self.assertNotIn(b, self.calls)

    def test_js_failure_retains_static_links_then_supplement_recovers_rendered_links_and_seo(self):
        product = ROOT + "product/1/"
        self.pages.update({
            ROOT: '<a href="/product/1/">Open</a>',
            product: '<title>Source</title><h1>Original</h1><meta name="description" content="Desc">'
                     '<meta name="robots" content="noindex"><link rel="alternate" hreflang="de" href="/de/">'
                     '<script type="application/ld+json">{"@type":"Product"}</script>'
                     '<script src="app.js"></script><a href="/static/">Static</a>',
            ROOT + "static/": "<p>Static content</p>", ROOT + "bonus/": "<p>New content</p>",
        })
        with patch("site_spider.crawler.renderer.capture", side_effect=TimeoutError("render timed out")):
            first = self.crawl()
        self.assertEqual((first.js_incomplete_pages, first.html_pages), (1, 3))
        self.assertIn("render timed out", self.rows[product]["js_error"])
        self.assertEqual(self.rows[product]["js_status"], "failed")
        capture = {"status": "passed", "links": [{"href": "/bonus/", "source": "rendered_link"}],
                   "rendered_content": {"title": "Rendered", "h1": "New title", "body_text_length": 445}}
        with patch("site_spider.crawler.renderer.capture", return_value=capture):
            second = self.crawl()
        self.assertEqual((second.js_incomplete_pages, second.html_pages), (0, 4))
        row = self.rows[product]
        self.assertEqual((row["js_status"], row["js_error"], row["rendered_body_length"]), ("passed", "", 445))
        self.assertEqual((row["title"], row["rendered_title"]), ("Source", "Rendered"))
        seo = json.loads(row["extra_json"])["seo"]
        self.assertEqual((seo["h1"], seo["description"], seo["meta_robots"]), ("Original", "Desc", "noindex"))
        self.assertEqual(seo["hreflang"], [{"lang": "de", "href": ROOT + "de/"}])
        self.assertIn("Product", seo["schema_types"])
        self.assertIn("rendered_link", self.rows[ROOT + "bonus/"]["sources"])

    def test_huawei_api_topics_are_queued_and_have_independent_discovery_budget(self):
        entry = "https://consumer.huawei.com/mx/community/"
        a, b = (entry + f"details/topicId-{i}/" for i in (1, 2))
        self.pages.update({entry: "<title>Community</title>", a: "<h1>A</h1>", b: "<h1>B</h1>",
                           entry + "terms/": "<h1>Terms</h1>", entry + "privacy/": "<h1>Privacy</h1>"})

        def api(adapter, endpoint, payload):
            if endpoint == "category_forums/1":
                return {"categoryList": []}
            return {"totalTopics": 2, "topics": [{"topicId": i, "categoryName": "Photos"} for i in (1, 2)]}

        with patch.object(HuaweiCommunityAdapter, "_post_api", api):
            first = self.crawl(entry, max_adapter_urls=1, detail_per_pattern=0)
            self.assertEqual(first.finish_reason, "adapter_limit")
            self.assertEqual((first.requested_urls, first.unqueued_urls), (4, 0))
            self.assertNotIn(b, self.rows)
            second = self.crawl(entry, max_pages=1, max_adapter_urls=0, detail_per_pattern=0)
            self.assertEqual((second.discovered_urls, second.pending_detail, second.unqueued_urls), (5, 1, 0))
            third = self.crawl(entry, max_adapter_urls=0, detail_per_pattern=0)
        self.assertEqual((third.requested_urls, third.html_pages), (5, 5))
        self.assertEqual(self.rows[b]["l1"], "Photos")
        info = json.loads(self.rows[b]["extra_json"])
        self.assertEqual((info["topic_id"], info["seo"]["h1"]), (2, "B"))

    def test_cross_origin_sitemap_scan_resumes_and_finds_third_region(self):
        cdn = "https://cdn.test/"
        self.pages.update({
            ROOT: "<title>Entry</title>", ROOT + "robots.txt": f"Sitemap: {cdn}index.xml",
            cdn + "index.xml": "<sitemapindex>" + "".join(
                f"<sitemap><loc>{cdn}{n}.xml</loc></sitemap>" for n in range(3)) + "</sitemapindex>",
            ROOT + "de/": "<title>DE</title>",
        })
        for i, page in enumerate(("https://other.test/uk/", "https://other.test/fr/", ROOT + "de/")):
            self.pages[f"{cdn}{i}.xml"] = f"<urlset><url><loc>{page}</loc></url></urlset>"
        first = self.crawl(use_sitemap=True, max_sitemaps=2)
        self.assertEqual((first.finish_reason, first.remaining_sitemaps), ("sitemap_limit", 2))
        second = self.crawl(use_sitemap=True, max_sitemaps=2)
        self.assertEqual((second.finish_reason, second.remaining_sitemaps), ("exhausted", 0))
        self.assertNotIn(cdn + "index.xml", self.calls)
        self.assertIn("sitemap", self.rows[ROOT + "de/"]["sources"])
        self.assertEqual(second.html_pages, 2)

    def test_when_rendering_is_enabled_old_detail_pages_are_checked_once(self):
        product = ROOT + "product/1/"
        self.pages.update({ROOT: '<a href="/product/1/">Product</a>', product: '<script src="app.js"></script>'})
        first = self.crawl(js_render_mode="off")
        self.assertEqual((first.html_pages, self.rows[product]["js_status"]), (2, "off"))
        with patch("site_spider.crawler.renderer.capture", return_value={"status": "passed"}) as capture:
            self.crawl(js_render_mode="all")
            self.assertEqual(self.rows[product]["js_status"], "passed")
            self.crawl(js_render_mode="all")
            capture.assert_called_once()
        self.assertNotIn(product, self.calls)

    def test_sitemap_budget_of_one_retains_root_fallback_for_nested_scopes(self):
        entry = ROOT + "de/offer/"
        self.pages.update({entry: "<title>Offer</title>", entry + "phones/": "<title>Phones</title>",
                           ROOT + "sitemap.xml": f"<urlset><url><loc>{entry}phones/</loc></url></urlset>"})
        attempted = []
        for _ in range(4):
            snap = self.crawl(entry, use_sitemap=True, max_sitemaps=1)
            attempted.extend(url for url in self.calls if url.endswith(".xml"))
            if not snap.remaining_sitemaps:
                break
        self.assertEqual((snap.finish_reason, snap.discovered_urls), ("exhausted", 2))
        self.assertEqual(len(attempted), len(set(attempted)))
        self.assertEqual(len(attempted), 4)

    def test_stop_preserves_queue_and_subsequent_run_finishes(self):
        def stop():
            self.crawler.stop()
            return "<title>First</title>"

        self.pages.update({ROOT: '<a href="/one/">A</a><a href="/two/">B</a>',
                           ROOT + "one/": stop, ROOT + "two/": stop})
        snap = self.crawl(workers=1)
        self.assertEqual((snap.status, snap.finish_reason), ("stopped", "stopped"))
        self.assertLess(snap.progress_pct, 100)
        self.assertGreater(snap.pending_structure + snap.pending_detail, 0)
        self.pages[ROOT + "one/"] = self.pages[ROOT + "two/"] = "<p>OK</p>"
        self.assertEqual(self.crawl().html_pages, 3)

    def test_export_error_never_reported_as_success(self):
        self.pages[ROOT] = "<p>OK</p>"
        with patch.object(SiteCrawler, "export_snapshot", side_effect=OSError("disk full")):
            snap = self.crawl(crawl_mode="structure_only")
        self.assertEqual((snap.status, snap.finish_reason), ("error", "export_error"))
        self.assertIn("disk full", snap.error_message)
