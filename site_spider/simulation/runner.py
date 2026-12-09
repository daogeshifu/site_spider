"""Collect raw HTTP evidence, then render eligible search-engine profiles."""

from __future__ import annotations

import time
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

from ..parser import parse_html_page
from . import network
from .catalog import BY_ID, Agent
from .robots import RobotsPolicy


class _BodyText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip: list[str] = []
        self.words: list[str] = []
        self.h1_count = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("head", "title", "script", "style", "noscript", "template", "svg"):
            self.skip.append(tag)
        elif tag == "body":
            self.skip.clear()
        elif tag == "h1" and not self.skip:
            self.h1_count += 1

    def handle_endtag(self, tag):
        if tag in self.skip:
            del self.skip[self.skip.index(tag):]

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.words.append(data.strip())


def inspect_html(html: str, url: str) -> dict:
    page = parse_html_page(html, url)
    body = _BodyText()
    body.feed(html)
    body.close()
    text = " ".join(" ".join(body.words).split())
    host = urlsplit(url).hostname
    internal = set()
    for link in page.links:
        try:
            target = urldefrag(urljoin(page.base_href, link.href)).url
            if urlsplit(target).hostname == host:
                internal.add(target)
        except ValueError:
            continue
    return {"title": page.title, "h1": page.h1, "canonical": page.canonical_url,
            "body_text_length": len(text), "body_text_preview": text[:500],
            "h1_count": body.h1_count, "internal_link_count": len(internal)}


def _spider(url: str, agent: Agent, policy: RobotsPolicy, timeout: float) -> dict:
    hops: list[dict] = []
    observed: list[dict] = []
    rules = {}
    current = url
    started = time.monotonic()
    try:
        for _ in range(6):
            rules = policy.inspect(current)
            if rules["allowed"] is not True:
                return {"status": "skipped", "robots": rules, "reason": rules["detail"],
                        "observed_responses": observed}
            response = network.get(current, agent.headers(), timeout)
            fields = response.public_headers()
            observed.append({"url": current, "status_code": response.status, "headers": response.request_headers,
                             "response_headers": fields})
            location = response.headers.get("location")
            if response.status in network.REDIRECTS and location:
                target = network.public_url(urljoin(current, location))
                hops.append({"from": current, "to": target, "status_code": response.status})
                current = target
                continue
            mime = response.content_type.partition(";")[0].strip().lower()
            is_html = mime in ("text/html", "application/xhtml+xml")
            textual = is_html or mime.startswith("text/") or mime.endswith(("json", "xml", "javascript"))
            source = response.text() if textual else None
            result = {
                "status": "passed" if 200 <= response.status < 300 else "failed",
                "request": {"requested_url": url, "final_url": current, "status_code": response.status,
                            "headers": response.request_headers, "response_headers": fields, "redirect_chain": hops,
                            "response_time_ms": round((time.monotonic() - started) * 1000),
                            "size_bytes": len(response.body), "content_type": response.content_type,
                            "retry_after": fields.get("retry-after")},
                "robots": rules, "is_html": is_html, "raw_html": source, "truncated": response.truncated,
            }
            if is_html:
                try:
                    result["content"] = inspect_html(source or "", current)
                except (AssertionError, ValueError):
                    result["content_note"] = "页面标记无法完整解析，可展开查看原始 HTML。"
            return result
        raise network.FetchError("网页重定向次数过多。")
    except (network.FetchError, ValueError) as exc:
        return {"status": "failed", "reason": str(exc), "robots": rules, "observed_responses": observed}


def simulate(url: str, platform_id: str, token: str | None = None, timeout: float = 20) -> dict:
    platform = BY_ID.get(platform_id)
    if platform is None:
        raise ValueError("未知的爬虫平台。")
    agent = platform.agent(token)
    if agent is None:
        raise ValueError("当前平台不支持该抓取标识。")
    target = network.public_url(url)
    policy = RobotsPolicy(agent, timeout)
    spider = _spider(target, agent, policy, timeout)
    result = {"platform": platform.id, "agent": agent.token, "identity": platform.identity,
              "url": target, "spider": spider}
    if platform.render is None:
        return result
    request = spider.get("request", {})
    if request.get("status_code") != 200 or not spider.get("is_html"):
        result["render"] = {"status": "skipped", "reason": "渲染需要抓取阶段取得 HTTP 200 的 HTML 响应。"}
        return result
    from .renderer import capture

    render_agent = platform.render
    render_policy = policy if render_agent == agent else RobotsPolicy(render_agent, timeout)
    final_url = request["final_url"]
    rules = render_policy.inspect(final_url)
    if rules["allowed"] is True:
        render = capture(final_url, render_agent, render_policy, timeout)
        if "rendered_content" in render and "content" in spider:
            delta = render["rendered_content"]["body_text_length"] - spider["content"]["body_text_length"]
            render["comparison"] = {"body_text_delta": delta, "initial_truncated": spider["truncated"]}
    else:
        render = {"status": "skipped", "reason": rules["detail"]}
    result["render"] = {**render, "robots": rules}
    return result
