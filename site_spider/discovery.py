"""Collect rendered links and the destinations of navigation cards in a disposable browser."""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

from .http_client import HttpResponse
from .runtime import network
from .scope import extract_registrable_domain
from .simulation.runner import inspect_html

INIT_SCRIPT = Path(__file__).with_suffix(".js")

_SKIP_REQUEST_HEADERS = {
    "host",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "proxy-authorization",
    "proxy-connection",
    "content-length",
    "accept-encoding",
    "user-agent",
}
_STANDARD_TITLE_HEADERS = {
    "accept",
    "accept-language",
    "access-control-request-headers",
    "access-control-request-method",
    "content-type",
    "cookie",
    "origin",
    "range",
    "referer",
    "x-requested-with",
}
_CACHEABLE_RESOURCE_TYPES = {"Script", "Stylesheet"}
_DISCOVERY_LIMITS = {
    "scroll": "滚动等待超时，页面尚未稳定",
    "cards": "已达卡片探测上限",
    "links": "已达动态链接数量上限",
    "pagination": "仍有未展开的动态分页",
}


class SkippedResourceError(network.FetchError):
    """Resource intentionally skipped by discovery rules (not a page failure)."""


class AssetCache:
    """Thread-safe bounded LRU cache for static JS/CSS assets shared across a crawl run."""

    def __init__(
        self,
        max_entries: int = 400,
        max_bytes: int = 48 * 1024 * 1024,
        max_item_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.max_item_bytes = max_item_bytes
        self._lock = threading.Lock()
        self._items: OrderedDict[str, network.Response] = OrderedDict()
        self._total_bytes = 0

    def get(self, url: str) -> network.Response | None:
        with self._lock:
            cached = self._items.get(url)
            if cached is None:
                return None
            self._items.move_to_end(url)
            return cached

    def put(self, url: str, response: network.Response) -> None:
        if response.status != 200 or response.truncated:
            return
        size = len(response.body)
        if size > self.max_item_bytes:
            return
        cache_control = response.headers.get("cache-control", "").lower()
        if "no-store" in cache_control or "set-cookie" in response.headers:
            return
        with self._lock:
            existing = self._items.pop(url, None)
            if existing is not None:
                self._total_bytes -= len(existing.body)
            while self._items and (
                len(self._items) >= self.max_entries or self._total_bytes + size > self.max_bytes
            ):
                _, evicted = self._items.popitem(last=False)
                self._total_bytes -= len(evicted.body)
            self._items[url] = response
            self._total_bytes += size


def _merge_request_headers(
    base_headers: dict[str, str],
    raw_headers: dict[str, str],
    *,
    allow_custom: bool,
) -> dict[str, str]:
    merged = dict(base_headers)
    lower_keys = {k.lower(): k for k in merged}
    for name, value in raw_headers.items():
        if not name or value is None:
            continue
        lower = name.lower()
        if lower in _SKIP_REQUEST_HEADERS or lower.startswith(":") or lower.startswith("sec-"):
            continue
        if not allow_custom and lower not in ("content-type", "access-control-request-method", "access-control-request-headers", "x-requested-with"):
            continue
        existing = lower_keys.get(lower)
        if existing and existing != name:
            merged.pop(existing, None)
        canonical = name.title() if lower in _STANDARD_TITLE_HEADERS else name
        merged[canonical] = value
        lower_keys[lower] = canonical
    return merged


class PageDiscovery:
    def __init__(self, document: HttpResponse, *, asset_cache: AssetCache | None = None):
        self.document = document
        self.asset_cache = asset_cache
        self.probing = False
        self.links: list[dict] = []
        self.navigation_urls: set[str] = set()
        self.failed_resources: set[str] = set()
        self.warnings: list[str] = []
        self.rendered_content: dict | None = None

    def allows_page_data(self, address: str) -> bool:
        """Some storefronts load their public category data using same-site JSON POSTs."""
        host = urlsplit(address).hostname or ""
        origin = urlsplit(self.document.url).hostname or ""
        return extract_registrable_domain(host) == extract_registrable_domain(origin)

    def get_cached_resource(self, url: str, method: str, resource_type: str) -> network.Response | None:
        if self.asset_cache is None or method != "GET" or resource_type not in _CACHEABLE_RESOURCE_TYPES:
            return None
        return self.asset_cache.get(url)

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
            raise SkippedResourceError("卡片探测期间不发送资源请求")
        if is_main:
            # Render the exact HTTP response that the crawler just parsed.
            doc = self.document
            return network.Response(url, doc.status, doc.content_type, doc.body, doc.headers, headers, False)
        method = request["method"]
        limit = 8 * 1024 * 1024
        same_site = self.allows_page_data(url)
        raw_req_headers = request.get("headers") or {}
        if method == "GET":
            cached = self.get_cached_resource(url, method, resource_type)
            if cached is not None:
                return cached
            req_headers = _merge_request_headers(headers, raw_req_headers, allow_custom=same_site)
            started = time.monotonic()
            try:
                resp = await asyncio.to_thread(network.get, url, req_headers, timeout, limit)
            except network.FetchError:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 2.0 or self.probing:
                    raise
                await asyncio.sleep(0.1)
                if self.probing:
                    raise SkippedResourceError("卡片探测期间不重试资源请求") from None
                resp = await asyncio.to_thread(network.get, url, req_headers, remaining, limit)
            if self.asset_cache is not None and resource_type in _CACHEABLE_RESOURCE_TYPES:
                self.asset_cache.put(url, resp)
            return resp
        if method not in ("POST", "OPTIONS") or not same_site:
            raise SkippedResourceError("跳过非页面数据请求")
        allowed_types = ("XHR", "Fetch", "Preflight", "Other") if method == "OPTIONS" else ("XHR", "Fetch", "Preflight")
        if resource_type not in allowed_types:
            raise SkippedResourceError("跳过非页面数据请求")
        req_headers = _merge_request_headers(headers, raw_req_headers, allow_custom=True)
        body = request.get("postData", "").encode()
        if not body and request.get("postDataEntries"):
            chunks = [entry.get("bytes", "") for entry in request["postDataEntries"]]
            if sum(map(len, chunks)) > 172_000:
                raise network.FetchError("页面数据请求超出读取范围")
            body = b"".join(base64.b64decode(chunk, validate=True) for chunk in chunks)
        if len(body) > 128_000 or (request.get("hasPostData") and not body):
            raise network.FetchError("页面数据请求超出读取范围")
        return await asyncio.to_thread(network.request, url, req_headers, timeout, limit,
                                       method=method, body=body or None)

    def _snapshot(self, data: dict) -> None:
        if not isinstance(data, dict) or not isinstance(data.get("links"), list):
            self.warnings.append("动态链接快照不可用")
            return
        self.links = data["links"]
        for limit in _DISCOVERY_LIMITS:
            if limit in (data.get("limits") or []):
                self.warnings.append(_DISCOVERY_LIMITS[limit])

    async def collect(self, page, timeout: float) -> list[dict]:
        from playwright.async_api import Error, TimeoutError as BrowserTimeout

        # Save the initial scan even if the subsequent scroll never returns.
        wait_ms = max(300, min(9000, int(timeout * 650)))
        try:
            self._snapshot(await page.evaluate("() => window.__siteSpiderDiscovery.scan()"))
            self._snapshot(await page.evaluate("ms => window.__siteSpiderDiscovery.collect(ms)", wait_ms))
        except Error:
            self.warnings.append("动态页面滚动扫描中断")
        # Scrolling can start one more batch of script or catalogue requests.
        try:
            await page.wait_for_load_state("networkidle", timeout=min(1500, max(400, int(timeout * 100))))
        except BrowserTimeout:
            self.warnings.append("滚动后等待网络空闲超时")
        except Error:
            self.warnings.append("滚动后页面加载中断")
        try:
            self._snapshot(await page.evaluate("() => window.__siteSpiderDiscovery.scan()"))
        except Error:
            self.warnings.append("滚动后链接扫描中断")
        # Capture title, canonical and text BEFORE any simulated navigation
        # mutates the DOM. Use the same parser as the single-page simulator.
        try:
            html = await page.content()
            if len(html) <= 8 * 1024 * 1024:
                self.rendered_content = await asyncio.to_thread(inspect_html, html, page.url)
            else:
                self.warnings.append("页面 DOM 超出内容分析上限")
        except (Error, ValueError, AssertionError):
            self.warnings.append("未能解析渲染后页面内容")
        self.probing = True
        try:
            self._snapshot(await page.evaluate(
                "ms => window.__siteSpiderDiscovery.probe(ms)", max(300, min(3200, int(timeout * 200)))
            ))
        except Error:
            self.warnings.append("卡片或分页探测中断")
        return self.result_links()

    def result_links(self) -> list[dict]:
        return self.links + [{"href": url, "source": "card_navigation", "in_nav": True}
                             for url in sorted(self.navigation_urls)]
