"""Collect raw HTTP evidence, then render eligible search-engine profiles."""

from __future__ import annotations

import contextvars
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

from ..parser import parse_html_page
from ..runtime import network
from ..runtime.robots import RobotsPolicy
from .catalog import BY_ID, Agent, Platform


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


def _effective_content(variant: dict) -> tuple[dict | None, str]:
    render = variant.get("render") or {}
    if render.get("status") in ("passed", "warning") and "rendered_content" in render:
        return render["rendered_content"], "rendered"
    spider = variant.get("spider") or {}
    if "content" in spider:
        return spider["content"], "raw"
    return None, ""


def _status_code(variant: dict) -> int | None:
    spider = variant.get("spider") or {}
    if "request" in spider and spider["request"].get("status_code") is not None:
        return spider["request"]["status_code"]
    observed = spider.get("observed_responses") or []
    return observed[-1].get("status_code") if observed else None


def _final_url(variant: dict) -> str | None:
    render = variant.get("render") or {}
    if render.get("status") in ("passed", "warning") and render.get("request", {}).get("final_url"):
        return render["request"]["final_url"]
    spider = variant.get("spider") or {}
    return spider.get("request", {}).get("final_url")


def _compare_variants(desktop: dict, mobile: dict) -> dict:
    pc_spider, mb_spider = desktop["spider"], mobile["spider"]
    pc_code, mb_code = _status_code(desktop), _status_code(mobile)
    pc_url, mb_url = _final_url(desktop), _final_url(mobile)
    pc_allowed = (pc_spider.get("robots") or {}).get("allowed")
    mb_allowed = (mb_spider.get("robots") or {}).get("allowed")
    pc_content, pc_basis = _effective_content(desktop)
    mb_content, mb_basis = _effective_content(mobile)

    same_spider_status = pc_spider.get("status") == mb_spider.get("status")
    same_status_code = None if (pc_code is None and mb_code is None) else pc_code == mb_code
    same_robots = pc_allowed == mb_allowed
    same_final_url = None if (not pc_url or not mb_url) else pc_url == mb_url
    same_title = None
    same_canonical = None
    body_text_delta = None
    h1_delta = None
    internal_link_delta = None

    if pc_content and mb_content:
        same_title = (pc_content.get("title") or "") == (mb_content.get("title") or "")
        pc_canon = pc_content.get("canonical") or ""
        mb_canon = mb_content.get("canonical") or ""
        if pc_canon or mb_canon:
            same_canonical = pc_canon == mb_canon
        body_text_delta = mb_content["body_text_length"] - pc_content["body_text_length"]
        h1_delta = mb_content["h1_count"] - pc_content["h1_count"]
        internal_link_delta = mb_content["internal_link_count"] - pc_content["internal_link_count"]

    differences: list[str] = []
    if not same_spider_status:
        differences.append("抓取状态不同")
    if same_status_code is False:
        differences.append("HTTP 状态码不同")
    if not same_robots:
        differences.append("robots.txt 策略不同")
    if same_final_url is False:
        differences.append("最终访问地址不同")
    if same_title is False:
        differences.append("页面标题不同")
    if same_canonical is False:
        differences.append("Canonical 指向不同")
    if h1_delta:
        differences.append("H1 数量不同")
    if body_text_delta:
        differences.append("正文字符数存在差异")
    if internal_link_delta:
        differences.append("站内链接数存在差异")

    if pc_basis and mb_basis:
        content_basis = pc_basis if pc_basis == mb_basis else "mixed"
    else:
        content_basis = pc_basis or mb_basis

    return {
        "content_basis": content_basis,
        "same_spider_status": same_spider_status,
        "same_status_code": same_status_code,
        "same_robots": same_robots,
        "same_final_url": same_final_url,
        "same_title": same_title,
        "same_canonical": same_canonical,
        "body_text_delta": body_text_delta,
        "h1_delta": h1_delta,
        "internal_link_delta": internal_link_delta,
        "differences": differences,
    }


def _simulate_agent(target: str, platform: Platform, agent: Agent, timeout: float) -> dict:
    policy = RobotsPolicy(agent, timeout)
    spider = _spider(target, agent, policy, timeout)
    render_agent = platform.render_for(agent)
    result = {
        "platform": platform.id,
        "mode": "single",
        "agent": agent.token,
        "agent_id": agent.id,
        "device": agent.device,
        "device_label": agent.device_label,
        "purpose": agent.purpose,
        "viewport": agent.viewport if render_agent is not None else None,
        "preset_headers": agent.headers(),
        "identity": platform.identity,
        "url": target,
        "spider": spider,
    }
    if render_agent is None:
        return result
    result["render_agent"] = render_agent.token
    result["render_preset_headers"] = {"User-Agent": render_agent.user_agent}
    request = spider.get("request", {})
    if request.get("status_code") != 200 or not spider.get("is_html"):
        result["render"] = {"status": "skipped", "reason": "渲染需要抓取阶段取得 HTTP 200 的 HTML 响应。"}
        return result
    from . import renderer as _renderer

    render_policy = policy if render_agent == agent else RobotsPolicy(render_agent, timeout)
    final_url = request["final_url"]
    rules = render_policy.inspect(final_url)
    if rules["allowed"] is True:
        if _renderer.current_session() is None:
            with _renderer.use_session(_renderer.get_shared_simulation_session()):
                render = _renderer.capture(final_url, render_agent, render_policy, timeout)
        else:
            render = _renderer.capture(final_url, render_agent, render_policy, timeout)
        if "rendered_content" in render and "content" in spider:
            delta = render["rendered_content"]["body_text_length"] - spider["content"]["body_text_length"]
            render["comparison"] = {"body_text_delta": delta, "initial_truncated": spider["truncated"]}
    else:
        render = {"status": "skipped", "reason": rules["detail"]}
    result["render"] = {**render, "robots": rules}
    return result


def simulate(
    url: str,
    platform_id: str,
    token: str | None = None,
    timeout: float = 20,
    *,
    allow_fake_ip: bool | None = None,
    http_proxy: str | None = None,
    https_proxy: str | None = None,
) -> dict:
    platform = BY_ID.get(platform_id)
    if platform is None:
        raise ValueError("未知的爬虫平台。")
    with network.use_options(allow_fake_ip=allow_fake_ip, http_proxy=http_proxy, https_proxy=https_proxy):
        if token is not None and token.strip().lower() in ("both", "all", "dual"):
            pair = platform.dual_agents()
            if pair is None:
                raise ValueError("当前平台不支持 PC 与移动双端同时模拟。")
            target = network.public_url(url)
            desktop_agent, mobile_agent = pair
            pc_ctx = contextvars.copy_context()
            mb_ctx = contextvars.copy_context()
            with ThreadPoolExecutor(max_workers=2) as pool:
                pc_future = pool.submit(pc_ctx.run, _simulate_agent, target, platform, desktop_agent, timeout)
                mb_future = pool.submit(mb_ctx.run, _simulate_agent, target, platform, mobile_agent, timeout)
                desktop_result = pc_future.result()
                mobile_result = mb_future.result()
            return {
                "platform": platform.id,
                "mode": "dual",
                "agent": platform.agents[0].token,
                "agent_id": "both",
                "identity": platform.identity,
                "url": target,
                "variants": [desktop_result, mobile_result],
                "comparison": _compare_variants(desktop_result, mobile_result),
            }
        agent = platform.agent(token)
        if agent is None:
            raise ValueError("当前平台不支持该抓取标识。")
        target = network.public_url(url)
        return _simulate_agent(target, platform, agent, timeout)
