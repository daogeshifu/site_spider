"""Evaluate each requested path against the selected profile's robots.txt."""

from __future__ import annotations

import re
from threading import Lock
from urllib.parse import quote, urljoin, urlsplit

from . import network
from .catalog import Agent


def _groups(text: str) -> dict[str, list[tuple[bool, str]]]:
    groups: dict[str, list[tuple[bool, str]]] = {}
    names: list[str] = []
    has_rules = False
    for line in text.splitlines():
        key, _, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent" and value:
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


def _verdict(groups: dict, token: str, url: str) -> dict:
    tokens = (name for name in groups if name != "*" and name in token.lower())
    matched = max(tokens, key=len, default="*")
    parsed = urlsplit(url)
    target = _path((parsed.path or "/") + ("?" + parsed.query if parsed.query else ""))
    best = (-1, True)
    for allow, raw in groups.get(matched, ()):
        pattern = _path(raw)
        if _matches(pattern, target):
            best = max(best, (len(pattern.rstrip("$").replace("*", "")), allow))
    return {"token": token, "matched": matched, "allowed": best[1]}


class RobotsPolicy:
    def __init__(self, agent: Agent, timeout: float):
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
