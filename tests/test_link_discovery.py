"""Regression cases for the offer directory: delayed anchors and click-only category cards."""
import asyncio
import base64
import html
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

from site_spider.config import AppConfig
from site_spider.crawler import SiteCrawler
from site_spider.discovery import AssetCache, PageDiscovery, SkippedResourceError
from site_spider.http_client import HttpResponse
from site_spider.models import CrawlRequest
from site_spider.parser import guess_default_sitemaps, parse_html_page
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
    def test_slow_deferred_script_keeps_links_from_committed_document(self):
        try:
            from playwright.async_api import TimeoutError as BrowserTimeout
        except ImportError:
            self.skipTest("Playwright unavailable")
        driver = MagicMock()
        browser = AsyncMock()
        driver.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
        context = browser.new_context.return_value
        context.on = MagicMock()
        session = context.new_cdp_session.return_value
        session.on = MagicMock()
        session.send.return_value = {"frameTree": {"frame": {"id": "main"}}}
        page = context.new_page.return_value
        page.on = MagicMock()
        async def navigate(url, *, wait_until, timeout):
            self.assertEqual(wait_until, "commit")
            intercept = session.on.call_args.args[1]
            await intercept({"request": {"url": url, "method": "GET"}, "requestId": "1",
                             "resourceType": "Document", "frameId": "main"})
        page.goto.side_effect = navigate
        page.wait_for_load_state.side_effect = [BrowserTimeout("deferred script"), None]
        links = [{"href": ENTRY + "routers/", "source": "rendered_link"}]
        discovery = PageDiscovery(response(ENTRY, HTML))
        with patch.object(discovery, "collect", new=AsyncMock(return_value=links)):
            result = asyncio.run(renderer._capture(driver, ENTRY, Agent("Spider", "", "Spider"),
                                                   None, 5, discovery))
        self.assertEqual(result["status"], "warning", result)
        self.assertIn("DOMContentLoaded", result["reason"])
        self.assertEqual(result["links"], links)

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
            req = CrawlRequest(ENTRY, cache_mode="supplement", use_sitemap=False, enable_site_adapters=False, export_xlsx=False,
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
        config = {"props": {"moduleData": {"productCategoryList": [
            {"title": "Routers", "linkUrl": "routers/", "imageUrl": "/de/offer/image/"},
            {"title": "Phones", "linkUrl": "/de/offer/phones/"},
            {"title": "Subscribe", "linkUrl": "OfferSubscribe"},
            {"title": "Watches", "linkUrl": "/de/wearables/"},
        ]}}}
        cards = f'<item data-value="{html.escape(json.dumps(config))}"></item>'
        cards += '<item data-value="{broken"></item>'
        cards += '<input type="hidden" id="tradeInPageLink" value="/de/offer/trade-in/">'
        self.assertFalse(parse_html_page(cards, ENTRY).links)
        with tempfile.TemporaryDirectory() as out:
            cfg = AppConfig(output_dir=Path(out), export_xlsx=False)
            crawler = SiteCrawler("test", CrawlRequest(ENTRY, use_sitemap=False, export_xlsx=False), cfg)
            self.addCleanup(crawler.close)
            def fetch(url, **kwargs):
                if urlsplit(url).path.endswith("robots.txt"):
                    return HttpResponse(url, 404, "", b"", {})
                if url == ENTRY:
                    return response(url, HTML + cards)
                return response(url, "<script></script>")
            with patch.object(crawler.client, "request", side_effect=fetch), patch.object(
                renderer, "capture", return_value={"status": "skipped", "reason": "Chromium unavailable"}
            ) as capture:
                result = crawler.run_blocking()
            capture.assert_called_once()
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.js_incomplete_pages, 4)
            rows = {row["url"]: row for row in crawler.store.fetch_all_rows()}
            self.assertEqual(set(rows), {ENTRY, ENTRY + "phones/", ENTRY + "routers/", ENTRY + "trade-in/"})
            for suffix in ("routers/", "trade-in/"):
                self.assertIn("component_link", rows[ENTRY + suffix]["sources"])
                self.assertEqual(rows[ENTRY + suffix]["is_crawled"], 1)
            self.assertEqual(sum("Chromium unavailable" in log["message"] for log in crawler.get_logs()), 1)

    def test_same_site_custom_headers_and_skipped_cross_site_posts(self):
        discovery = PageDiscovery(response(ENTRY, HTML))
        get_req = {"method": "GET", "headers": {"sgw-app-id": "APP-123", "x-requested-with": "XMLHttpRequest", "cookie": "sid=abc"}}
        post_req = {
            "method": "POST",
            "hasPostData": True,
            "headers": {"content-type": "application/json", "tcsrftoken": "tok-1", "sgw-app-id": "APP-123"},
            "postData": '{"ok":1}',
        }
        fake_resp = network.Response(ORIGIN + "/api", 200, "application/json", b"{}", {}, {}, False)
        with patch.object(network, "get", return_value=fake_resp) as mock_get, \
             patch.object(network, "request", return_value=fake_resp) as mock_req:
            # Same-site GET preserves custom headers and cookies
            asyncio.run(discovery.load_resource("https://api.example.org/info", get_req, "XHR", {}, 5, False))
            sent_get = mock_get.call_args.args[1]
            self.assertEqual(sent_get["sgw-app-id"], "APP-123")
            self.assertEqual(sent_get["X-Requested-With"], "XMLHttpRequest")
            self.assertEqual(sent_get["Cookie"], "sid=abc")

            # Cross-site GET does NOT leak custom app headers or cookies
            asyncio.run(discovery.load_resource("https://cdn.other.net/app.js", get_req, "Script", {}, 5, False))
            sent_cross = mock_get.call_args.args[1]
            self.assertNotIn("sgw-app-id", sent_cross)
            self.assertNotIn("Cookie", sent_cross)

            # Same-site POST preserves custom headers
            asyncio.run(discovery.load_resource("https://api.example.org/data", post_req, "XHR", {}, 5, False))
            sent_post = mock_req.call_args.args[1]
            self.assertEqual(sent_post["Content-Type"], "application/json")
            self.assertEqual(sent_post["tcsrftoken"], "tok-1")
            self.assertEqual(sent_post["sgw-app-id"], "APP-123")

            # Cross-site POST raises SkippedResourceError (subclass of FetchError, not a page failure)
            with self.assertRaises(SkippedResourceError):
                asyncio.run(discovery.load_resource("https://analytics.other.net/collect", post_req, "XHR", {}, 5, False))

    def test_extended_component_links_and_ancestor_sitemaps(self):
        cfg = {
            "items": [
                {"title": "Multipass", "jumpLink": "/de/offer/multipass/", "imageUrl": "/de/offer/dam/pic.png"},
                {"title": "Black Friday", "appLink": "/de/offer/huawei-black-friday/"},
                {"title": "Activity", "activityUrl": "/de/offer/activity/"},
                {"title": "Generic Nav", "url": "/de/offer/special/"},
                {"title": "DAM Asset", "url": "/dam/content/dam/de/offer/banner.png"},
                {
                    "title": "Privacy",
                    "privacyContent": '<p>Read <a href="https://example.org/de/offer/trade-in/privacy/">Privacy</a></p>',
                },
            ]
        }
        snippet = (
            f'<div data-value="{html.escape(json.dumps(cfg))}" data-pc-href="/de/offer/pc-only/"></div>'
        )
        parsed = parse_html_page(snippet, ENTRY, discover_components=True)
        hrefs = {link.href for link in parsed.links}
        self.assertIn("/de/offer/multipass/", hrefs)
        self.assertIn("/de/offer/huawei-black-friday/", hrefs)
        self.assertIn("/de/offer/activity/", hrefs)
        self.assertIn("/de/offer/special/", hrefs)
        self.assertIn("https://example.org/de/offer/trade-in/privacy/", hrefs)
        self.assertIn("/de/offer/pc-only/", hrefs)
        self.assertNotIn("/de/offer/dam/pic.png", hrefs)
        self.assertNotIn("/dam/content/dam/de/offer/banner.png", hrefs)

        candidates = guess_default_sitemaps("https://consumer.huawei.com/de/offer/", "/de/offer/")
        self.assertEqual(candidates, [
            "https://consumer.huawei.com/de/offer/sitemap.xml",
            "https://consumer.huawei.com/de/sitemap.xml",
            "https://consumer.huawei.com/sitemap.xml",
            "https://consumer.huawei.com/sitemap_index.xml",
        ])

    def test_asset_cache_and_browser_session_reuse_with_custom_headers_and_shadow_dom(self):
        page_html = """<!doctype html><base href="/de/offer/">
        <div id="host"></div>
        <div data-pc-href="/de/offer/from-attr/">PC</div>
        <div class="card-container temp-activity" style="cursor:pointer" id="act">Activity Card</div>
        <script src="/de/offer/bundle.js"></script>
        <script>
          const root = document.getElementById('host').attachShadow({mode: 'open'});
          root.innerHTML = '<a href="/de/offer/in-shadow/">Shadow Link</a>';
          document.getElementById('act').onclick = () => {
            const a = document.createElement('a');
            a.href = '/de/offer/via-anchor-click/';
            a.click();
          };
          fetch('/api/catalog', {headers: {'SGW-APP-ID': 'DE-123'}}).then(r => r.json()).then(d => {
            const a = document.createElement('a');
            a.href = d.next;
            a.textContent = 'API Link';
            document.body.appendChild(a);
          });
          // Cross-site analytics POST should be skipped cleanly without marking page incomplete.
          fetch('https://analytics.other.net/ping', {method: 'POST', body: '{}'}).catch(() => {});
        </script>"""
        seen_calls = []

        def fake_get(url, headers, timeout, limit=network.BODY_LIMIT):
            seen_calls.append((url, dict(headers), network.current_options().allow_fake_ip))
            path = urlsplit(url).path
            if path == "/de/offer/bundle.js":
                return network.Response(url, 200, "application/javascript", b"window.__loaded = true;",
                                        {"content-type": "application/javascript"}, headers, False)
            if path == "/api/catalog":
                if headers.get("SGW-APP-ID") != "DE-123":
                    return network.Response(url, 500, "application/json", b'{"err":"missing header"}',
                                            {"content-type": "application/json"}, headers, False)
                return network.Response(url, 200, "application/json", b'{"next":"/de/offer/from-api/"}',
                                        {"content-type": "application/json"}, headers, False)
            return network.Response(url, 404, "text/plain", b"", {}, headers, False)

        cache = AssetCache()
        session = renderer.BrowserSession()
        self.addCleanup(session.close)
        with patch.object(network, "get", side_effect=fake_get), \
             network.use_options(allow_fake_ip=True), \
             renderer.use_session(session):
            r1 = renderer.capture(ENTRY, Agent("Spider", "", "Spider"), None, 10,
                                  discovery=PageDiscovery(response(ENTRY, page_html), asset_cache=cache))
            if r1["status"] == "skipped":
                self.skipTest(r1["reason"])
            self.assertEqual(r1["status"], "passed", r1)
            hrefs = {row["href"] for row in r1["links"]}
            self.assertIn(ENTRY + "from-attr/", hrefs)
            self.assertIn(ENTRY + "in-shadow/", hrefs)
            self.assertIn(ENTRY + "via-anchor-click/", hrefs)
            self.assertIn(ENTRY + "from-api/", hrefs)
            self.assertTrue(all(flag for _, _, flag in seen_calls))

            # Second capture reuses Chromium session AND serves bundle.js from AssetCache!
            bundle_before = sum(1 for u, _, _ in seen_calls if u.endswith("/bundle.js"))
            r2 = renderer.capture(ENTRY + "p2/", Agent("Spider", "", "Spider"), None, 10,
                                  discovery=PageDiscovery(response(ENTRY + "p2/", page_html), asset_cache=cache))
            self.assertEqual(r2["status"], "passed", r2)
            bundle_after = sum(1 for u, _, _ in seen_calls if u.endswith("/bundle.js"))
            self.assertEqual(bundle_before, 1)
            self.assertEqual(bundle_after, 1)

    def test_redirect_alias_is_not_js_rendered_twice(self):
        with tempfile.TemporaryDirectory() as out:
            cfg = AppConfig(output_dir=Path(out), export_xlsx=False)
            crawler = SiteCrawler("test", CrawlRequest(ENTRY, use_sitemap=False, export_xlsx=False, workers=1), cfg)
            self.addCleanup(crawler.close)

            def fetch(url, **kwargs):
                if urlsplit(url).path.endswith("robots.txt"):
                    return HttpResponse(url, 404, "", b"", {})
                if url == ENTRY:
                    return response(ENTRY, '<a href="/de/offer/old-campaign/">Old</a><script></script>')
                # Redirects back to ENTRY
                return response(ENTRY, '<a href="/de/offer/old-campaign/">Old</a><script></script>')

            with patch.object(crawler.client, "request", side_effect=fetch), \
                 patch.object(renderer, "capture", return_value={"status": "passed", "links": []}) as cap:
                result = crawler.run_blocking()
            self.assertEqual(result.status, "completed")
            cap.assert_called_once()
