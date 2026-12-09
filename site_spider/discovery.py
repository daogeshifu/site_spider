"""Collect rendered links and the destinations of navigation cards in a disposable browser."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from urllib.parse import urlsplit

from .http_client import HttpResponse
from .scope import extract_registrable_domain
from .simulation import network

INIT_SCRIPT = Path(__file__).with_suffix(".js")


class PageDiscovery:
    def __init__(self, document: HttpResponse):
        self.document = document
        self.probing = False
        self.links: list[dict] = []
        self.navigation_urls: set[str] = set()
        self.failed_resources: set[str] = set()

    def allows_page_data(self, address: str) -> bool:
        """Some storefronts load their public category data using same-site JSON POSTs."""
        host = urlsplit(address).hostname or ""
        origin = urlsplit(self.document.url).hostname or ""
        return extract_registrable_domain(host) == extract_registrable_domain(origin)

    def observe_navigation(self, request):
        # A popup's first request may arrive before Chromium attaches a frame to it.
        if not self.probing or request.method != "GET" or not request.is_navigation_request():
            return
        from playwright.async_api import Error
        try:
            if request.frame.parent_frame is not None:
                return
        except Error:
            pass  # Popups may not have an attached frame yet.
        self.navigation_urls.add(request.url)

    async def load_resource(self, url: str, request: dict, resource_type: str, headers: dict,
                            timeout: float, is_main: bool) -> network.Response:
        if self.probing:
            raise network.FetchError("卡片探测期间不发送资源请求")
        if is_main:
            # Render the exact HTTP response that the crawler just parsed.
            doc = self.document
            return network.Response(url, doc.status, doc.content_type, doc.body, doc.headers, headers, False)
        method = request["method"]
        limit = 8 * 1024 * 1024
        if method == "GET":
            return await asyncio.to_thread(network.get, url, headers, timeout, limit)
        if method not in ("POST", "OPTIONS") or not self.allows_page_data(url):
            raise network.FetchError("跳过非页面数据请求")
        if resource_type not in ("XHR", "Fetch", "Preflight"):
            raise network.FetchError("跳过非页面数据请求")
        for name, value in request.get("headers", {}).items():
            if name.lower() in ("content-type", "access-control-request-method", "access-control-request-headers"):
                headers[name.title()] = value
        body = request.get("postData", "").encode()
        if not body and request.get("postDataEntries"):
            chunks = [entry.get("bytes", "") for entry in request["postDataEntries"]]
            if sum(map(len, chunks)) > 172_000:
                raise network.FetchError("页面数据请求超出读取范围")
            body = b"".join(base64.b64decode(chunk, validate=True) for chunk in chunks)
        if len(body) > 128_000 or (request.get("hasPostData") and not body):
            raise network.FetchError("页面数据请求超出读取范围")
        return await asyncio.to_thread(network.request, url, headers, timeout, limit,
                                       method=method, body=body or None)

    async def collect(self, page, timeout: float) -> list[dict]:
        from playwright.async_api import Error, TimeoutError as BrowserTimeout

        # Keep collected anchors even if an old-style navigation replaces the document.
        wait_ms = max(300, min(9000, int(timeout * 650)))
        self.links = await page.evaluate("ms => window.__siteSpiderDiscovery.collect(ms)", wait_ms)
        # Scrolling can start one more batch of script or catalogue requests.
        try:
            await page.wait_for_load_state("networkidle", timeout=min(2500, int(timeout * 150)))
        except BrowserTimeout:
            pass
        self.probing = True
        try:
            self.links = await page.evaluate("ms => window.__siteSpiderDiscovery.probe(ms)",
                                             max(300, min(4500, int(timeout * 300))))
        except Error:
            pass
        return self.result_links()

    def result_links(self) -> list[dict]:
        return self.links + [{"href": url, "source": "card_navigation", "in_nav": True}
                             for url in sorted(self.navigation_urls)]
