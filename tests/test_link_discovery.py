"""Regression cases for the offer directory: delayed anchors and click-only category cards."""
import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from site_spider.config import AppConfig
from site_spider.crawler import SiteCrawler
from site_spider.discovery import PageDiscovery
from site_spider.http_client import HttpResponse
from site_spider.models import CrawlRequest
from site_spider.simulation import network, renderer
from site_spider.simulation.catalog import Agent

ORIGIN = "https://example.org"
ENTRY = ORIGIN + "/de/offer/"
HTML = """<!doctype html><base href="/de/offer/">
<nav><a href="phones/">Phones</a></nav>
<div class="swiper-slide"><div class="category-title"><div class="view-list-title">Routers</div></div></div>
<div role="link" id="member">Member</div><div class="category-card" id="audio">Audio</div>
<form><div class="category-card" id="submit">Submit</div></form>
<script>
document.querySelector('.category-title').onclick = () => window.open('routers/', '_blank');
document.querySelector('#member').onclick = () => history.pushState({}, '', 'member/');
document.querySelector('#audio').onclick = () => location.assign('audio/');
document.querySelector('#submit').onclick = () => window.open('bad/');
setTimeout(() => {
    const link = document.createElement('a');
    link.href = 'healthhub/'; link.textContent = 'Health';
    document.body.append(link);
}, 1100);
</script>"""


def response(url, html):
    return HttpResponse(url, 200, "text/html", html.encode(), {"content-type": "text/html"})


class TestLinkDiscovery(unittest.TestCase):
    def test_chromium_delayed_anchor_and_three_navigation_mechanisms(self):
        result = renderer.capture(ENTRY, Agent("Spider", "", "Spider"), None, 10,
                                  discovery=PageDiscovery(response(ENTRY, HTML)))
        if result["status"] == "skipped":
            self.skipTest(result["reason"])
        self.assertIn(result["status"], ("passed", "warning"), result)
        links = {row["href"]: row["source"] for row in result["links"]}
        self.assertEqual(links, {
            ENTRY + "phones/": "rendered_link",
            ENTRY + "healthhub/": "rendered_link",
            ENTRY + "routers/": "card_navigation",
            ENTRY + "member/": "card_navigation",
            ENTRY + "audio/": "card_navigation",
        })

    def test_category_data_transport_and_click_isolation(self):
        discovery = PageDiscovery(response(ENTRY, HTML))
        body = b'{"category":"routers"}'
        request = {"method": "POST", "hasPostData": True, "headers": {"content-type": "application/json"},
                   "postDataEntries": [{"bytes": base64.b64encode(body).decode()}]}
        def load(url, method=request):
            return asyncio.run(discovery.load_resource(url, method, "XHR", {}, 2, False))
        with patch.object(network, "request") as send:
            load(ORIGIN + "/catalogue")
            self.assertEqual(send.call_args.kwargs, {"method": "POST", "body": body})
            self.assertEqual(send.call_args.args[1]["Content-Type"], "application/json")
            with self.assertRaises(network.FetchError):
                load("https://other.example.net/catalogue")
            discovery.probing = True
            with self.assertRaises(network.FetchError):
                load(ORIGIN + "/catalogue")
            send.assert_called_once()

    def test_supplement_queue_scope_dedup_and_recursive_render(self):
        pages = {
            ENTRY: HTML,
            ENTRY + "phones/": "<title>Phones</title>",
            ENTRY + "routers/": "<script src='/category.js'></script>",
            ENTRY + "routers/mesh/": "<title>Mesh</title>",
            ENTRY + "healthhub/": "<title>Health Hub</title>",
        }
        def fetch(url, **kwargs):
            if url == ORIGIN + "/robots.txt":
                return HttpResponse(url, 200, "text/plain", b"User-agent: *\nAllow: /", {})
            return response(url, pages[url])

        def capture(url, agent, policy, timeout, *, discovery):
            self.assertEqual(discovery.document.body, pages[url].encode())
            if url.endswith("routers/"):
                return {"status": "passed", "links": [{"href": ENTRY + "routers/mesh/", "source": "rendered_link"}]}
            return {"status": "passed", "links": [
                {"href": ENTRY + "routers/", "source": "card_navigation", "in_nav": True, "anchor_text": "Routers"},
                {"href": ENTRY + "routers/?utm_source=menu", "source": "rendered_link"},
                {"href": ENTRY + "healthhub/", "source": "rendered_link"},
                {"href": ORIGIN + "/de/wearables/watch/buy/", "source": "card_navigation"},
            ]}

        with tempfile.TemporaryDirectory() as out, patch.object(renderer, "capture", side_effect=capture) as render:
            cfg = AppConfig(output_dir=Path(out), export_xlsx=False)
            req = CrawlRequest(ENTRY, use_sitemap=False, enable_site_adapters=False, export_xlsx=False,
                               workers=2, delay=0, discover_js_links=False)
            for enabled in (False, True):
                req.discover_js_links = enabled
                crawler = SiteCrawler("test", req, cfg)
                try:
                    with patch.object(crawler.client, "request", side_effect=fetch):
                        status = crawler.run_blocking()
                    self.assertEqual(status.status, "completed", status.error_message)
                    rows = {row["url"]: row for row in crawler.store.fetch_all_rows()}
                    if not enabled:
                        self.assertEqual(set(rows), {ENTRY, ENTRY + "phones/"})
                        render.assert_not_called()
                    else:
                        self.assertEqual(set(rows), set(pages))
                        self.assertTrue(all(row["is_crawled"] == 1 for row in rows.values()))
                        self.assertIn("card_navigation", rows[ENTRY + "routers/"]["sources"])
                        self.assertIn("rendered_link", rows[ENTRY + "healthhub/"]["sources"])
                        self.assertEqual(rows[ENTRY + "routers/mesh/"]["parent_url"], ENTRY + "routers/")
                finally:
                    crawler.close()

    def test_missing_browser_preserves_static_links_and_warns_once(self):
        with tempfile.TemporaryDirectory() as out:
            cfg = AppConfig(output_dir=Path(out), export_xlsx=False)
            crawler = SiteCrawler("test", CrawlRequest(ENTRY, use_sitemap=False, export_xlsx=False), cfg)
            self.addCleanup(crawler.close)
            def fetch(url, **kwargs):
                if urlsplit(url).path.endswith("robots.txt"):
                    return HttpResponse(url, 404, "", b"", {})
                return response(url, HTML)
            with patch.object(crawler.client, "request", side_effect=fetch), patch.object(
                renderer, "capture", return_value={"status": "skipped", "reason": "Chromium unavailable"}
            ) as capture:
                result = crawler.run_blocking()
            capture.assert_called_once()
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.discovered_urls, 2)
            self.assertEqual(sum("Chromium unavailable" in log["message"] for log in crawler.get_logs()), 1)
