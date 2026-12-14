"""Optional Chromium rendering with public-URL, robots, and reusable session management."""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextvars
import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Any
from urllib.parse import urljoin

from ..discovery import INIT_SCRIPT, PageDiscovery, SkippedResourceError
from ..simulation.runner import inspect_html
from . import network
from .robots import RobotsPolicy

LOG = logging.getLogger(__name__)
RESOURCE_LIMIT = 150
TOTAL_BYTES = 24 * 1024 * 1024
DISCOVERY_RESOURCE_LIMIT = 400
DISCOVERY_INTERCEPT_LIMIT = 800
DISCOVERY_TOTAL_BYTES = 64 * 1024 * 1024
MAX_SCREENSHOT_BYTES = 512 * 1024

_BASE_LAUNCH_ARGS = ["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
_LAUNCH_PROXY = {"server": "http://127.0.0.1:9", "bypass": "<-loopback>"}


def _launch_args() -> list[str]:
    args = list(_BASE_LAUNCH_ARGS)
    if os.environ.get("CHROMIUM_NO_SANDBOX", "").strip().lower() in ("1", "true", "yes", "on"):
        args.append("--no-sandbox")
    return args


class BrowserSession:
    """Reusable single-Chromium session on a background asyncio loop for multi-page discovery & simulation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._playwright = None
        self._browser = None
        self._browser_lock: asyncio.Lock | None = None
        self._unavailable_reason: str | None = None
        self._closed = False

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._browser_lock = asyncio.Lock()
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._closed:
                raise RuntimeError("BrowserSession is closed")
            if self._thread is None:
                self._ready.clear()
                self._thread = threading.Thread(
                    target=self._run_loop, name="site-spider-chromium", daemon=True
                )
                self._thread.start()
        self._ready.wait(timeout=10)
        if self._loop is None:
            raise RuntimeError("Failed to start browser event loop")
        return self._loop

    async def _ensure_browser(self):
        from playwright.async_api import Error, async_playwright

        assert self._browser_lock is not None
        async with self._browser_lock:
            if self._unavailable_reason is not None:
                return None, self._unavailable_reason
            if self._browser is not None and self._browser.is_connected():
                return self._browser, None
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._playwright is None:
                self._playwright = await async_playwright().start()
            try:
                # Intercept page traffic below. Unhandled traffic (workers, popups, sockets)
                # has no direct network route. Never send browser traffic to a live proxy.
                self._browser = await self._playwright.chromium.launch(
                    proxy=_LAUNCH_PROXY,
                    args=_launch_args(),
                )
            except Error:
                self._unavailable_reason = "Chromium 无法启动。请检查浏览器安装与运行权限。"
                return None, self._unavailable_reason
            return self._browser, None

    async def _capture_task(
        self,
        url: str,
        agent: Any,
        policy: RobotsPolicy | None,
        timeout: float,
        discovery: PageDiscovery | None,
        net_opts: network.NetworkOptions,
    ) -> dict:
        browser, reason = await self._ensure_browser()
        if browser is None:
            return {"status": "skipped", "reason": reason or "Chromium 无法启动。请检查浏览器安装与运行权限。"}
        with network.use_options(
            allow_fake_ip=net_opts.allow_fake_ip,
            http_proxy=net_opts.http_proxy,
            https_proxy=net_opts.https_proxy,
        ):
            return await _capture_on_browser(browser, url, agent, policy, timeout, discovery)

    def capture(
        self,
        url: str,
        agent: Any,
        policy: RobotsPolicy | None,
        timeout: float,
        *,
        discovery: PageDiscovery | None = None,
    ) -> dict:
        try:
            import playwright.async_api  # noqa: F401
        except ImportError:
            return {"status": "skipped", "reason": "当前服务未安装 Playwright，原始抓取结果可正常查看。"}
        if self._unavailable_reason is not None:
            return {"status": "skipped", "reason": self._unavailable_reason}
        net_opts = network.current_options()
        fut = None
        try:
            loop = self._ensure_loop()
            fut = asyncio.run_coroutine_threadsafe(
                self._capture_task(url, agent, policy, timeout, discovery, net_opts),
                loop,
            )
            max_wait = max(float(timeout), 25.0) * 2.5 + 20.0
            return fut.result(timeout=max_wait)
        except Exception:
            if fut is not None and not fut.done():
                fut.cancel()
            LOG.exception("Chromium capture failed")
            return {"status": "failed", "reason": "Chromium 渲染中断，可查看本次原始抓取结果。"}

    async def _shutdown(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
            thread = self._thread
        if loop is not None and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
                fut.result(timeout=10)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)


_SHARED_SIM_LOCK = threading.Lock()
_SHARED_SIM_SESSION: BrowserSession | None = None


def get_shared_simulation_session() -> BrowserSession:
    """Return a lazily initialized process-wide BrowserSession for crawler simulation."""
    global _SHARED_SIM_SESSION
    with _SHARED_SIM_LOCK:
        if _SHARED_SIM_SESSION is None or _SHARED_SIM_SESSION._closed:
            _SHARED_SIM_SESSION = BrowserSession()
        return _SHARED_SIM_SESSION


def close_shared_simulation_session() -> None:
    """Cleanly terminate the shared simulation Chromium session on server shutdown."""
    global _SHARED_SIM_SESSION
    with _SHARED_SIM_LOCK:
        session = _SHARED_SIM_SESSION
        _SHARED_SIM_SESSION = None
    if session is not None:
        session.close()


atexit.register(close_shared_simulation_session)


_SESSION: contextvars.ContextVar[BrowserSession | None] = contextvars.ContextVar(
    "site_spider_renderer_session",
    default=None,
)


def current_session() -> BrowserSession | None:
    return _SESSION.get()


@contextmanager
def use_session(session: BrowserSession | None):
    token = _SESSION.set(session)
    try:
        yield session
    finally:
        _SESSION.reset(token)


def capture(
    url: str,
    agent: Any,
    policy: RobotsPolicy | None,
    timeout: float,
    *,
    discovery: PageDiscovery | None = None,
) -> dict:
    session = _SESSION.get()
    if session is not None:
        return session.capture(url, agent, policy, timeout, discovery=discovery)
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"status": "skipped", "reason": "当前服务未安装 Playwright，原始抓取结果可正常查看。"}
    try:
        return asyncio.run(_capture(async_playwright, url, agent, policy, timeout, discovery))
    except Exception:
        LOG.exception("Chromium capture failed")
        return {"status": "failed", "reason": "Chromium 渲染中断，可查看本次原始抓取结果。"}


async def _capture(
    driver,
    url: str,
    agent: Any,
    policy: RobotsPolicy | None,
    timeout: float,
    discovery: PageDiscovery | None,
) -> dict:
    from playwright.async_api import Error

    async with driver() as playwright:
        try:
            # Intercept page traffic below. Unhandled traffic (workers, popups, sockets)
            # has no direct network route. Never send browser traffic to a live proxy.
            browser = await playwright.chromium.launch(
                proxy=_LAUNCH_PROXY,
                args=_launch_args(),
            )
        except Error:
            return {"status": "skipped", "reason": "Chromium 无法启动。请检查浏览器安装与运行权限。"}
        try:
            return await _capture_on_browser(browser, url, agent, policy, timeout, discovery)
        finally:
            await browser.close()


async def _capture_on_browser(
    browser,
    url: str,
    agent: Any,
    policy: RobotsPolicy | None,
    timeout: float,
    discovery: PageDiscovery | None,
) -> dict:
    from playwright.async_api import Error, TimeoutError as BrowserTimeout

    issues: dict[str, list] = {"failed_resources": [], "page_errors": []}
    requests = 0
    intercepted = 0
    total = 0
    budget_hit = False
    main_hops: list[dict] = []
    resource_limit = DISCOVERY_RESOURCE_LIMIT if discovery else RESOURCE_LIMIT
    intercept_limit = DISCOVERY_INTERCEPT_LIMIT if discovery else RESOURCE_LIMIT
    byte_limit = DISCOVERY_TOTAL_BYTES if discovery else TOTAL_BYTES
    slots = asyncio.Semaphore(12 if discovery else 6)

    context = await browser.new_context(
        user_agent=agent.user_agent,
        is_mobile=agent.mobile,
        has_touch=agent.mobile,
        viewport={"width": 412, "height": 915} if agent.mobile else {"width": 1280, "height": 800},
        service_workers="block",
        accept_downloads=False,
    )
    try:
        if discovery:
            await context.add_init_script(path=INIT_SCRIPT)
            context.on("request", discovery.observe_navigation)
        page = await context.new_page()
        session = await context.new_cdp_session(page)
        main_id = (await session.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]

        started = time.monotonic()
        # In discovery mode, scrolling & lazy-loaded APIs run after initial load.
        subresource_deadline = started + (max(float(timeout), 25.0) + 12.0 if discovery else float(timeout))

        def _fulfill_payload(request_id: str, response: network.Response) -> dict:
            # CDP pauses each HTTP redirect separately. Keep downstream status
            # and headers, but the supplied bytes are already decompressed.
            skip = {
                "transfer-encoding",
                "content-encoding",
                "content-length",
                "connection",
                "alt-svc",
                "proxy-authenticate",
            }
            if not discovery:
                skip.add("set-cookie")
            raw_headers = response.raw_headers or tuple(response.headers.items())
            return {
                "requestId": request_id,
                "responseCode": response.status,
                "responseHeaders": [{"name": k, "value": v} for k, v in raw_headers if k.lower() not in skip],
                "body": base64.b64encode(response.body).decode("ascii"),
            }

        async def intercept(event: dict):
            nonlocal requests, intercepted, total, budget_hit
            request = event["request"]
            address = request["url"]
            request_id = event["requestId"]
            resource_type = event.get("resourceType")
            command = "Fetch.failRequest"
            payload = {"requestId": request_id, "errorReason": "BlockedByClient"}
            try:
                is_main = resource_type == "Document" and event.get("frameId") == main_id
                method = request["method"]
                if not discovery and method != "GET":
                    raise network.FetchError("模拟仅发送 GET 请求")
                if discovery and (discovery.probing or (is_main and main_hops)):
                    if is_main:
                        if method == "GET":
                            discovery.navigation_urls.add(address)
                        # A 204 leaves the original document intact for subsequent card probes.
                        await session.send("Fetch.fulfillRequest", {"requestId": request_id, "responseCode": 204})
                        return
                    raise SkippedResourceError("卡片探测期间不发送资源请求")
                if discovery and resource_type in ("Image", "Font", "Media"):
                    # Let image load callbacks run without spending the script/data budget on artwork.
                    if resource_type == "Image":
                        await session.send("Fetch.fulfillRequest", {
                            "requestId": request_id,
                            "responseCode": 200,
                            "responseHeaders": [{"name": "Content-Type", "value": "image/gif"}],
                            "body": "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==",
                        })
                        return
                    raise SkippedResourceError("跳过字体及媒体资源")

                intercepted += 1
                if intercepted > intercept_limit:
                    budget_hit = True
                    raise network.FetchError("已达本次渲染的资源读取上限")

                target = address if discovery and is_main else network.public_url(address)
                cached = discovery.get_cached_resource(target, method, resource_type) if (discovery and not is_main) else None
                if cached is not None:
                    if policy:
                        rules = await asyncio.to_thread(policy.inspect, target)
                        if rules["allowed"] is not True:
                            raise network.FetchError(rules["detail"])
                    command = "Fetch.fulfillRequest"
                    payload = _fulfill_payload(request_id, cached)
                else:
                    requests += 1
                    if requests > resource_limit or total >= byte_limit:
                        budget_hit = True
                        raise network.FetchError("已达本次渲染的资源读取上限")
                    async with slots:
                        remaining = subresource_deadline - time.monotonic()
                        if remaining <= 0:
                            raise network.FetchError("渲染等待超时")
                        req_timeout = min(12.0, remaining) if (discovery and not is_main) else remaining
                        if policy:
                            rules = await asyncio.to_thread(policy.inspect, target)
                            if rules["allowed"] is not True:
                                raise network.FetchError(rules["detail"])
                        headers = agent.headers()
                        for name, value in request.get("headers", {}).items():
                            lower = name.lower()
                            if lower in ("accept", "range", "origin", "referer") or (
                                lower == "accept-language" and agent.token != "Googlebot"
                            ):
                                headers[name.title()] = value
                        if discovery:
                            response = await discovery.load_resource(
                                target, request, resource_type, headers, req_timeout, is_main
                            )
                        else:
                            response = await asyncio.to_thread(network.get, target, headers, req_timeout)
                    total += len(response.body)
                    if response.truncated:
                        budget_hit = True
                    if discovery and response.status >= 400 and resource_type in ("Script", "Fetch", "XHR"):
                        discovery.failed_resources.add(address)
                    if response.status in network.REDIRECTS and response.headers.get("location"):
                        network.public_url(urljoin(target, response.headers["location"]))
                    if is_main:
                        main_hops.append({
                            "url": target,
                            "status_code": response.status,
                            "headers": response.request_headers,
                            "response_headers": response.public_headers(),
                        })
                    command = "Fetch.fulfillRequest"
                    payload = _fulfill_payload(request_id, response)
            except (ValueError, network.FetchError) as exc:
                is_skipped = isinstance(exc, SkippedResourceError)
                if discovery and not is_skipped and not discovery.probing and resource_type in ("Script", "Fetch", "XHR"):
                    discovery.failed_resources.add(address)
                if not is_skipped and len(issues["failed_resources"]) < 25:
                    issues["failed_resources"].append({"url": address, "reason": str(exc)})
            try:
                await session.send(command, payload)
            except Error:
                pass  # A completed or closed page may already have released this request.

        session.on("Fetch.requestPaused", intercept)
        await session.send("Fetch.enable", {"patterns": [{"urlPattern": "http://*"}, {"urlPattern": "https://*"}]})
        page.on(
            "pageerror",
            lambda error: issues["page_errors"].append(str(error)[:500]) if len(issues["page_errors"]) < 20 else None,
        )
        idle_timeout = False
        dom_timeout = False
        try:
            await page.goto(url, wait_until="commit", timeout=timeout * 1000)
            # Deferred scripts may still be loading after a successful main response.
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=timeout * 1000)
            except BrowserTimeout:
                dom_timeout = True
            idle_wait_sec = min(float(timeout), 3.0)
            try:
                await page.wait_for_load_state("networkidle", timeout=idle_wait_sec * 1000)
            except BrowserTimeout:
                idle_timeout = True
        except Error as exc:
            detail = str(exc).splitlines()[0][:240]
            return {
                "status": "failed",
                "reason": f"浏览器主文档导航失败（{detail}）",
                "diagnostics": issues,
                "observed_responses": main_hops,
            }
        if not main_hops:
            return {"status": "failed", "reason": "未记录到主文档响应。", "diagnostics": issues}
        if discovery:
            reasons = []
            try:
                collect_limit = max(float(timeout), 15.0) + 4.0
                links = await asyncio.wait_for(discovery.collect(page, timeout), collect_limit)
            except asyncio.TimeoutError:
                reasons.append("等待动态页面超时")
                links = discovery.result_links()
            except Error:
                reasons.append("动态链接扫描中断")
                links = discovery.result_links()
            if dom_timeout:
                reasons.append("等待 DOMContentLoaded 超时，已使用当前 DOM")
            if idle_timeout:
                reasons.append("等待网络空闲超时")
            if issues["page_errors"]:
                reasons.append(f"{len(issues['page_errors'])} 个页面脚本执行异常")
            if budget_hit:
                reasons.append("部分资源超出读取上限")
            if discovery.failed_resources:
                reasons.append(f"{len(discovery.failed_resources)} 个脚本或数据请求未成功")
            reasons.extend(discovery.warnings)
            result = {
                "status": "warning" if reasons else "passed",
                "links": links,
                "diagnostics": issues,
            }
            if discovery.rendered_content is not None:
                result["rendered_content"] = discovery.rendered_content
            if reasons:
                result["reason"] = "，".join(dict.fromkeys(reasons))
            return result

        html = await page.content()
        screenshot_data_url = ""
        try:
            shot_bytes = await page.screenshot(type="jpeg", quality=60, full_page=False, timeout=4000)
            if isinstance(shot_bytes, (bytes, bytearray)) and 0 < len(shot_bytes) <= MAX_SCREENSHOT_BYTES:
                screenshot_data_url = "data:image/jpeg;base64," + base64.b64encode(shot_bytes).decode("ascii")
        except Exception:
            screenshot_data_url = ""

        final = main_hops[-1]
        content = inspect_html(html, page.url)
        raw = html.encode("utf-8")
        elapsed = round((time.monotonic() - started) * 1000)
        chain = [
            {"from": hop["url"], "to": following["url"], "status_code": hop["status_code"]}
            for hop, following in zip(main_hops, main_hops[1:])
            if hop["status_code"] in network.REDIRECTS
        ]
        verdict = "warning" if dom_timeout or idle_timeout or budget_hit else "passed"
        result: dict[str, Any] = {
            "status": verdict if 200 <= final["status_code"] < 300 else "failed",
            "request": {
                **final,
                "requested_url": url,
                "final_url": page.url,
                "redirect_chain": chain,
                "content_type": final["response_headers"].get("content-type", ""),
                "render_time_ms": elapsed,
                "network_idle_timed_out": idle_timeout,
                "dom_content_loaded_timed_out": dom_timeout,
            },
            "rendered_content": content,
            "diagnostics": issues,
            "rendered_html": {
                "html": raw[:network.BODY_LIMIT].decode("utf-8", "ignore"),
                "html_bytes": len(raw),
                "truncated": len(raw) > network.BODY_LIMIT,
            },
        }
        if screenshot_data_url:
            result["screenshot_data_url"] = screenshot_data_url
        return result
    finally:
        try:
            await context.close()
        except Exception:
            pass
