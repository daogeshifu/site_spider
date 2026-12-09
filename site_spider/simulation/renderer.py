"""Optional Chromium rendering with the same public-URL and robots rules as raw HTTP."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from urllib.parse import urljoin

from . import network
from .catalog import Agent
from .robots import RobotsPolicy
from .runner import inspect_html

LOG = logging.getLogger(__name__)
RESOURCE_LIMIT = 150
TOTAL_BYTES = 24 * 1024 * 1024


def capture(url: str, agent: Agent, policy: RobotsPolicy, timeout: float) -> dict:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"status": "skipped", "reason": "当前服务未安装 Playwright，原始抓取结果可正常查看。"}
    try:
        return asyncio.run(_capture(async_playwright, url, agent, policy, timeout))
    except Exception:
        LOG.exception("Chromium capture failed")
        return {"status": "failed", "reason": "Chromium 渲染中断，可查看本次原始抓取结果。"}


async def _capture(driver, url: str, agent: Agent, policy: RobotsPolicy, timeout: float) -> dict:
    from playwright.async_api import Error, TimeoutError as BrowserTimeout

    started = time.monotonic()
    issues: dict[str, list] = {"failed_resources": [], "page_errors": []}
    requests = 0
    total = 0
    budget_hit = False
    main_hops: list[dict] = []
    slots = asyncio.Semaphore(6)
    async with driver() as playwright:
        try:
            # Intercept page traffic below. Unhandled traffic (workers, popups, sockets)
            # has no direct network route. Never send browser traffic to a live proxy.
            browser = await playwright.chromium.launch(
                proxy={"server": "http://127.0.0.1:9", "bypass": "<-loopback>"},
                args=["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            )
        except Error:
            return {"status": "skipped", "reason": "Chromium 无法启动。请检查浏览器安装与运行权限。"}
        try:
            context = await browser.new_context(
                user_agent=agent.user_agent, is_mobile=agent.mobile, has_touch=agent.mobile,
                viewport={"width": 412, "height": 915} if agent.mobile else {"width": 1280, "height": 800},
                service_workers="block", accept_downloads=False,
            )
            page = await context.new_page()
            session = await context.new_cdp_session(page)
            main_id = (await session.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]

            async def intercept(event: dict):
                nonlocal requests, total, budget_hit
                request = event["request"]
                address = request["url"]
                request_id = event["requestId"]
                command = "Fetch.failRequest"
                payload = {"requestId": request_id, "errorReason": "BlockedByClient"}
                try:
                    requests += 1
                    if requests > RESOURCE_LIMIT or total >= TOTAL_BYTES:
                        budget_hit = True
                        raise network.FetchError("已达本次渲染的资源读取上限")
                    if request["method"] != "GET":
                        raise network.FetchError("模拟仅发送 GET 请求")
                    target = network.public_url(address)
                    async with slots:
                        remaining = timeout - (time.monotonic() - started)
                        if remaining <= 0:
                            raise network.FetchError("渲染等待超时")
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
                        response = await asyncio.to_thread(network.get, target, headers, min(remaining, timeout))
                    total += len(response.body)
                    if response.truncated:
                        budget_hit = True
                    if response.status in network.REDIRECTS and response.headers.get("location"):
                        network.public_url(urljoin(target, response.headers["location"]))
                    if event.get("resourceType") == "Document" and event.get("frameId") == main_id:
                        main_hops.append({"url": target, "status_code": response.status,
                                          "headers": response.request_headers,
                                          "response_headers": response.public_headers()})
                    # CDP pauses each HTTP redirect separately. Keep downstream status
                    # and headers, but the supplied bytes are already decompressed.
                    skip = {"transfer-encoding", "content-encoding", "content-length", "connection",
                            "set-cookie", "alt-svc", "proxy-authenticate"}
                    command = "Fetch.fulfillRequest"
                    payload = {"requestId": request_id, "responseCode": response.status,
                               "responseHeaders": [{"name": k, "value": v}
                                                   for k, v in response.headers.items() if k not in skip],
                               "body": base64.b64encode(response.body).decode("ascii")}
                except (ValueError, network.FetchError) as exc:
                    if len(issues["failed_resources"]) < 25:
                        issues["failed_resources"].append({"url": address, "reason": str(exc)})
                try:
                    await session.send(command, payload)
                except Error:
                    pass  # A completed or closed page may already have released this request.

            session.on("Fetch.requestPaused", intercept)
            await session.send("Fetch.enable", {"patterns": [{"urlPattern": "http://*"}, {"urlPattern": "https://*"}]})
            page.on("pageerror", lambda error: issues["page_errors"].append(str(error)[:500])
                    if len(issues["page_errors"]) < 20 else None)
            idle_timeout = False
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=min(timeout, 3) * 1000)
                except BrowserTimeout:
                    idle_timeout = True
            except Error:
                return {"status": "failed", "reason": "浏览器未能载入目标文档。", "diagnostics": issues,
                        "observed_responses": main_hops}
            if not main_hops:
                return {"status": "failed", "reason": "未记录到主文档响应。", "diagnostics": issues}
            html = await page.content()
            final = main_hops[-1]
            content = inspect_html(html, page.url)
            raw = html.encode("utf-8")
            elapsed = round((time.monotonic() - started) * 1000)
            chain = [{"from": hop["url"], "to": following["url"], "status_code": hop["status_code"]}
                     for hop, following in zip(main_hops, main_hops[1:]) if hop["status_code"] in network.REDIRECTS]
            verdict = "warning" if idle_timeout or budget_hit else "passed"
            return {
                "status": verdict if 200 <= final["status_code"] < 300 else "failed",
                "request": {**final, "requested_url": url, "final_url": page.url, "redirect_chain": chain,
                            "content_type": final["response_headers"].get("content-type", ""),
                            "render_time_ms": elapsed, "network_idle_timed_out": idle_timeout},
                "rendered_content": content, "diagnostics": issues,
                "rendered_html": {"html": raw[:network.BODY_LIMIT].decode("utf-8", "ignore"),
                                  "html_bytes": len(raw), "truncated": len(raw) > network.BODY_LIMIT},
            }
        finally:
            await browser.close()
