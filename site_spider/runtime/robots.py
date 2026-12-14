"""RFC 9309-compliant robots.txt parser and multi-host policy cache."""

from __future__ import annotations

import re
from threading import Lock
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit

from ..http_client import CrawlStoppedError
from . import network


def _parse_robots_document(text: str, robots_url: str = "") -> tuple[dict[str, list[tuple[bool, str]]], dict[str, float], list[str]]:
    groups: dict[str, list[tuple[bool, str]]] = {}
    delays: dict[str, float] = {}
    sitemaps: list[str] = []
    seen_sitemaps: set[str] = set()
    names: list[str] = []
    has_rules = False

    for line in text.lstrip("\ufeff").splitlines():
        raw_clean = line.partition("#")[0].strip()
        if not raw_clean or ":" not in raw_clean:
            continue
        key, _, value = raw_clean.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "sitemap" and value:
            resolved = urljoin(robots_url, value) if robots_url else value
            if resolved not in seen_sitemaps:
                seen_sitemaps.add(resolved)
                sitemaps.append(resolved)
        elif key == "user-agent" and value:
            if has_rules:
                names = []
                has_rules = False
            names.append(value.lower())
            groups.setdefault(value.lower(), [])
        elif key in ("allow", "disallow"):
            has_rules = True
            if value:
                for name in names:
                    groups[name].append((key == "allow", value))
        elif key == "crawl-delay" and value:
            has_rules = True
            try:
                sec = float(value)
                if 0.0 <= sec <= 60.0:
                    for name in names:
                        delays[name] = sec
            except ValueError:
                pass
    return groups, delays, sitemaps


def _groups(text: str) -> dict[str, list[tuple[bool, str]]]:
    groups, _, _ = _parse_robots_document(text)
    return groups


def _path(value: str) -> str:
    def decode(match: re.Match) -> str:
        ch = chr(int(match[1], 16))
        return ch if ch.isascii() and (ch.isalnum() or ch in "-._~") else match[0].upper()

    return quote(re.sub(r"%([\da-fA-F]{2})", decode, value), safe="/%*$?=&;:+,@!()-._~")


def _matches(value: str, target: str) -> bool:
    # Only '*' and a trailing '$' are special. Match in linear pieces so remote
    # rules never become executable regular expressions.
    anchored = value.endswith("$")
    pieces = value.removesuffix("$").split("*")
    if len(pieces) == 1:
        return target == pieces[0] if anchored else target.startswith(pieces[0])
    if not target.startswith(pieces[0]):
        return False
    start = len(pieces[0])
    if anchored:
        if not target.endswith(pieces[-1]):
            return False
        end = len(target) - len(pieces[-1])
        pieces = pieces[:-1]
    else:
        end = len(target)
    for piece in pieces[1:]:
        index = target.find(piece, start, end)
        if index < 0:
            return False
        start = index + len(piece)
    return start <= end


def _match_group(groups: dict[str, Any], token: str) -> str:
    low = (token or "*").lower()
    tokens = (name for name in groups if name != "*" and name in low)
    return max(tokens, key=len, default="*")


def _verdict(groups: dict, token: str, url: str) -> dict:
    matched = _match_group(groups, token)
    parsed = urlsplit(url)
    target = _path((parsed.path or "/") + ("?" + parsed.query if parsed.query else ""))
    best = (-1, True)
    for allow, raw in groups.get(matched, ()):
        pattern = _path(raw)
        if _matches(pattern, target):
            best = max(best, (len(pattern.rstrip("$").replace("*", "")), allow))
    return {"token": token, "matched": matched, "allowed": best[1]}


class RobotsRules:
    """Compiled RFC 9309 robots.txt rules with stdlib-compatible can_fetch() & crawl_delay()."""

    def __init__(self, text: str, robots_url: str = "") -> None:
        self.robots_url = robots_url
        self.groups, self.delays, self.sitemaps = _parse_robots_document(text, robots_url)

    def can_fetch(self, user_agent: str, url: str) -> bool:
        return bool(_verdict(self.groups, user_agent or "*", url)["allowed"])

    def crawl_delay(self, user_agent: str) -> float | None:
        matched = _match_group(self.groups, user_agent or "*")
        if matched in self.delays:
            return self.delays[matched]
        return self.delays.get("*")


class MultiHostRobotsCache:
    """Thread-safe per-origin RFC 9309 robots.txt cache for multi-subdomain crawlers."""

    def __init__(
        self,
        user_agent: str,
        fetcher: Callable[[str], tuple[int, str]],
    ) -> None:
        self.user_agent = user_agent
        self._fetcher = fetcher
        self._lock = Lock()
        self._rules_by_origin: dict[str, RobotsRules | None] = {}
        self._load_locks: dict[str, Lock] = {}

    def load_origin(self, origin: str) -> tuple[RobotsRules | None, list[str]]:
        clean_origin = origin.rstrip("/")
        with self._lock:
            load_lock = self._load_locks.setdefault(clean_origin, Lock())

        # Serialize only the first fetch for this origin, not unrelated hosts.
        with load_lock:
            with self._lock:
                if clean_origin in self._rules_by_origin:
                    cached = self._rules_by_origin[clean_origin]
                    return cached, list(cached.sitemaps) if cached else []

            robots_url = f"{clean_origin}/robots.txt"
            rules: RobotsRules | None = None
            try:
                status, body_text = self._fetcher(robots_url)
                if 200 <= status < 300 and status != 206:
                    rules = RobotsRules(body_text, robots_url)
                elif not (400 <= status < 500 and status not in (408, 429)):
                    # Unreachable, throttled or only partially read. Deny this
                    # check and leave the origin uncached so a later check retries.
                    return RobotsRules("User-agent: *\nDisallow: /", robots_url), []
            except CrawlStoppedError:
                raise
            except Exception:
                return RobotsRules("User-agent: *\nDisallow: /", robots_url), []

            with self._lock:
                self._rules_by_origin[clean_origin] = rules
            return rules, list(rules.sitemaps) if rules else []

    def can_fetch(self, url: str) -> bool:
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return True
        origin = f"{parts.scheme}://{parts.netloc}"
        rules, _ = self.load_origin(origin)
        if rules is None:
            return True
        return rules.can_fetch(self.user_agent, url)

    def crawl_delay(self, url: str) -> float | None:
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return None
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock:
            rules = self._rules_by_origin.get(origin)
        if rules is None:
            return None
        return rules.crawl_delay(self.user_agent)


class RobotsPolicy:
    def __init__(self, agent: Any, timeout: float):
        self.agent = agent
        self.timeout = timeout
        self._documents: dict[str, tuple[dict, dict]] = {}
        self._lock = Lock()

    def _load(self, url: str) -> tuple[dict, dict]:
        evidence = {"url": url, "allowed": None, "status_code": None}
        current = url
        try:
            for _ in range(6):
                response = network.get(current, self.agent.headers(robots=True), self.timeout, 512_000)
                evidence.update(status_code=response.status, request_headers=response.request_headers)
                location = response.headers.get("location")
                if response.status in network.REDIRECTS and location:
                    current = network.public_url(urljoin(current, location))
                    continue
                if response.status in (404, 410):
                    return {**evidence, "allowed": True, "detail": "未发现 robots.txt 路径限制。"}, {}
                if 200 <= response.status < 300 and response.status != 206 and not response.truncated:
                    return {**evidence, "allowed": True}, _groups(response.text())
                evidence["detail"] = f"robots.txt 仅返回部分规则或不可用（HTTP {response.status}）。"
                return evidence, {}
            evidence["detail"] = "robots.txt 重定向次数过多。"
        except (ValueError, network.FetchError) as exc:
            evidence["detail"] = f"无法读取 robots.txt：{exc}"
        return evidence, {}

    def inspect(self, target: str) -> dict:
        parts = urlsplit(target)
        url = f"{parts.scheme}://{parts.netloc}/robots.txt"
        with self._lock:
            if url not in self._documents:
                self._documents[url] = self._load(url)
            evidence, groups = self._documents[url]
        result = {**evidence, "target": target, "token": self.agent.token}
        if evidence["allowed"] is None:
            return result
        result.update(_verdict(groups, self.agent.token, target))
        if "detail" not in result:
            verb = "允许" if result["allowed"] else "禁止"
            result["detail"] = f"匹配 {result['matched']} 规则，{verb}抓取当前路径。"
        if self.agent.usage_token:
            result["content_use"] = _verdict(groups, self.agent.usage_token, target)
        return result
