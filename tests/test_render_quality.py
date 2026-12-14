"""Offline regressions for browser discovery and partial-render reporting."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from site_spider.discovery import PageDiscovery
from site_spider.http_client import HttpResponse
from site_spider.runtime import network, renderer
from site_spider.simulation.catalog import Agent
from site_spider.simulation.runner import inspect_html

ENTRY = "https://example.org/de/offer/"
AGENT = Agent("Spider", "", "Spider")
SAMPLE = '<title>Page</title><link rel="canonical" href="canonical/"><body><h1>Offer</h1> Text</body>'
LINK = {"href": ENTRY + "extra/", "source": "rendered_link"}
SNAPSHOT = {"links": [LINK], "limits": []}


def discovery_for(html=SAMPLE):
    return PageDiscovery(HttpResponse(ENTRY, 200, "text/html", html.encode(), {"content-type": "text/html"}))


class RenderQualityTests(unittest.TestCase):
    def setUp(self):
        try:
            from playwright.async_api import Error, TimeoutError as BrowserTimeout
        except ImportError:
            self.skipTest("Playwright unavailable")
        self.error = Error
        self.timeout = BrowserTimeout
        self.discovery = discovery_for()
        self.browser = AsyncMock()
        context = self.browser.new_context.return_value
        context.on = MagicMock()
        session = context.new_cdp_session.return_value
        session.on = MagicMock()
        session.send.return_value = {"frameTree": {"frame": {"id": "main"}}}
        self.page = context.new_page.return_value
        self.page.on = MagicMock()
        self.page.url = ENTRY
        self.page.content.return_value = SAMPLE
        self.page.evaluate.return_value = SNAPSHOT
        self.page_error = None

        async def navigate(url, **kwargs):
            intercept = session.on.call_args.args[1]
            await intercept({"request": {"url": url, "method": "GET"}, "requestId": "1",
                             "resourceType": "Document", "frameId": "main"})
            if self.page_error:
                self.page.on.call_args.args[1](self.page_error)

        self.page.goto.side_effect = navigate

    def capture(self):
        return asyncio.run(renderer._capture_on_browser(self.browser, ENTRY, AGENT, None, 10, self.discovery))

    def test_content_is_from_before_any_probe(self):
        async def content():
            self.assertFalse(self.discovery.probing)
            return SAMPLE

        self.page.content.side_effect = content
        result = self.capture()
        self.assertTrue(self.discovery.probing)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["rendered_content"], inspect_html(SAMPLE, ENTRY))
        self.assertEqual(result["rendered_content"]["canonical"], ENTRY + "canonical/")

    def test_script_error_and_idle_timeout_are_not_a_clean_render(self):
        self.page_error = RuntimeError("catalog failed")
        self.page.wait_for_load_state.side_effect = [None, self.timeout("idle"), None]
        result = self.capture()
        self.assertEqual(result["status"], "warning")
        self.assertIn("网络空闲", result["reason"])
        self.assertIn("脚本执行异常", result["reason"])
        self.assertEqual(result["diagnostics"]["page_errors"], ["catalog failed"])
        self.assertEqual(result["links"], [LINK])

    def test_deadline_retains_the_first_scan(self):
        self.page.evaluate.side_effect = [SNAPSHOT, asyncio.TimeoutError()]
        result = self.capture()
        self.assertEqual(result["status"], "warning")
        self.assertIn("等待动态页面超时", result["reason"])
        self.assertEqual(result["links"], [LINK])
        self.assertNotIn("rendered_content", result)

    def test_interrupted_probe_keeps_previously_collected_evidence(self):
        self.page.wait_for_load_state.side_effect = [None, None, self.timeout("idle")]
        self.page.evaluate.side_effect = [SNAPSHOT, SNAPSHOT, SNAPSHOT, self.error("interrupted")]
        result = self.capture()
        self.assertEqual(result["status"], "warning")
        self.assertIn("滚动后等待网络空闲超时", result["reason"])
        self.assertIn("探测中断", result["reason"])
        self.assertEqual(result["links"], [LINK])
        self.assertEqual(result["rendered_content"]["h1"], "Offer")

    def test_reports_scan_limits_once(self):
        self.page.evaluate.return_value = {"links": [LINK], "limits": ["scroll", "cards", "pagination"]}
        result = self.capture()
        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["reason"].count("滚动等待超时"), 1)
        self.assertIn("卡片探测上限", result["reason"])
        self.assertIn("未展开的动态分页", result["reason"])

    def test_chromium_paging_and_mixed_cards_isolated_from_network(self):
        html = """<!doctype html>
        <title>Original</title>
        <link rel="alternate NeXt" href="?page=2"><link rel="canonical" href="canonical/">
        <main aria-busy="true"><h1>Offer</h1>
        <div data-link="OfferSubscribe"></div><div data-url="www.example.org/bad/"></div>
        <div data-link="/bad/?id=undefined"></div><div data-next-url="?page=3" data-prev-url="?page=1"></div>
        <a href="before/">Before</a><a rel="preview next-page" href="other/">Other</a>
        <div class="category-card" onclick="window.open('outer/')"><a href="help/">Help</a></div>
        <button class="load-more" id="more">More</button>
        <form><button class="load-more" onclick="window.open('bad/')">Submit</button></form>
        </main>
        <script>
        setTimeout(() => {
          document.title = 'Ready';
          document.querySelector('main').insertAdjacentHTML('beforeend',
            '<a href="late/">Late</a><a rel="PREV nofollow" href="before/">Previous</a>');
          document.querySelector('main').setAttribute('aria-busy', 'false');
        }, 2600);
        document.getElementById('more').onclick = function () {
          document.title = 'After probe';
          document.body.insertAdjacentHTML('beforeend','<a href="more/">Extra</a>');
          fetch('/must-not-send').catch(() => {});
          this.remove();
        };
        </script>"""
        with patch.object(network, "get") as get, patch.object(network, "request") as request:
            result = renderer.capture(ENTRY, AGENT, None, 10, discovery=discovery_for(html))
        if result["status"] == "skipped":
            self.skipTest(result["reason"])
        self.assertEqual(result["status"], "passed", result)
        sources = {link["href"]: link["source"] for link in result["links"]}
        self.assertEqual(sources, {
            **{ENTRY + suffix: "pagination" for suffix in ("?page=1", "?page=2", "?page=3", "before/")},
            **{ENTRY + suffix: "rendered_link" for suffix in ("help/", "late/", "more/", "other/")},
            ENTRY + "outer/": "card_navigation",
        })
        self.assertEqual(result["rendered_content"]["title"], "Ready")
        get.assert_not_called()
        request.assert_not_called()
