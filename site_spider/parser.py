"""HTML structural link parser, robots.txt reader, and recursive XML Sitemap parser."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from .runtime.network import bounded_decompress
from .runtime.robots import RobotsRules

SITEMAP_MAX_BYTES = 32 * 1024 * 1024
SPA_MOUNT_IDS = {"app", "root", "__next", "__nuxt", "gatsby-focus-wrapper", "svelte"}

NAV_TAGS = {"nav", "header", "menu"}
FOOTER_TAGS = {"footer"}
NAV_HINT_RE = re.compile(
    r"(^|[\s_-])(nav|navbar|navigation|menu|menubar|header|topbar|sidebar|sidenav|breadcrumb|category|categories|channel|tabs)($|[\s_-])",
    re.IGNORECASE,
)
WHITESPACE_RE = re.compile(r"\s+")
SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
COMPONENT_LINK_FIELDS = {
    "linkurl", "jumpurl", "jumplink", "jumpapplink", "weblink", "applink",
    "imagelink", "href", "pchref", "mobilehref", "activityurl", "targeturl",
    "redirecturl", "pageurl", "pagelink", "detailurl", "moreurl",
    "ctaurl", "ctalink", "btnurl", "buttonurl", "bannerlink", "bannerurl",
    "cardurl", "cardlink",
}
GENERIC_COMPONENT_LINK_FIELDS = {"url", "link"}
DIRECT_LINK_DATA_ATTRS = {
    "data-href", "data-url", "data-link", "data-link-url",
    "data-pc-href", "data-mobile-href", "data-jump-url", "data-jump-link", "data-target-url",
}
EMBEDDED_ANCHOR_RE = re.compile(r"""<a\b[^>]*?\bhref\s*=\s*["']([^"'<>]+)["']""", re.IGNORECASE)
_ASSET_PATH_MARKERS = ("/dam/", "/content/dam/", "/assets/", "/static/", "/images/", "/img/")


@dataclass
class ExtractedLink:
    href: str
    anchor_text: str = ""
    in_nav: bool = False
    in_footer: bool = False
    source: str = ""


@dataclass
class ParsedPage:
    title: str = ""
    h1: str = ""
    description: str = ""
    canonical_url: str = ""
    base_href: str = ""
    links: list[ExtractedLink] = field(default_factory=list)
    has_javascript: bool = False
    script_count: int = 0
    has_spa_shell: bool = False

    @property
    def best_title(self) -> str:
        return (self.title or self.h1 or "").strip()


def _is_generic_nav_url(value: str) -> bool:
    cleaned = value.strip()
    low = cleaned.lower()
    if not (low.startswith("http://") or low.startswith("https://") or low.startswith("/")):
        return False
    return not any(marker in low for marker in _ASSET_PATH_MARKERS)


def _component_links(tag: str, attrs: dict[str, str]) -> Iterator[tuple[str, str]]:
    """Read explicit navigation fields from HTML-decoded component attributes."""
    if tag == "input" and attrs.get("type", "").lower() == "hidden":
        name = (attrs.get("id") or attrs.get("name") or "").lower()
        if name.endswith(("pagelink", "pageurl")):
            yield attrs.get("value", ""), ""
    for key, raw in attrs.items():
        if not key.startswith("data-") or len(raw) > 2_000_000:
            continue
        value = raw.lstrip()
        if key in DIRECT_LINK_DATA_ATTRS and value and not value.startswith(("{", "[")):
            if not re.match(r"^(?:true|false|null|undefined)$", value.strip(), re.I):
                label = attrs.get("aria-label") or attrs.get("title") or ""
                yield value, label
            continue
        if not value.startswith(("{", "[")):
            continue
        try:
            nodes = [json.loads(value)]
        except (ValueError, RecursionError):
            continue
        while nodes:
            node = nodes.pop()
            if isinstance(node, list):
                nodes.extend(reversed(node))
            elif isinstance(node, dict):
                label = node.get("title") or node.get("label") or node.get("name") or ""
                label_str = label if isinstance(label, str) else ""
                for field, child in node.items():
                    if isinstance(child, (dict, list)):
                        nodes.append(child)
                    elif isinstance(child, str) and child:
                        low_field = field.lower()
                        if low_field in COMPONENT_LINK_FIELDS:
                            yield child, label_str
                        elif low_field in GENERIC_COMPONENT_LINK_FIELDS and _is_generic_nav_url(child):
                            yield child, label_str
                        elif "<a" in child.lower() and "href" in child.lower():
                            for match in EMBEDDED_ANCHOR_RE.finditer(child):
                                yield match.group(1), label_str


class _StructureHTMLParser(HTMLParser):
    """Fast, fault-tolerant stdlib HTMLParser that distinguishes navigation links from body links."""

    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self, discover_components: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.discover_components = discover_components
        self.component_links: list[ExtractedLink] = []
        self.title_parts: list[str] = []
        self.h1_parts: list[str] = []
        self.description: str = ""
        self.canonical_url: str = ""
        self.base_href: str = ""
        self.links: list[ExtractedLink] = []
        self.has_javascript = False
        self.script_count = 0
        self.has_spa_shell = False

        self._in_title = False
        self._in_h1 = False
        self._h1_captured = False
        self._nav_depth = 0
        self._footer_depth = 0
        self._stack: list[tuple[str, bool, bool]] = []  # (tag, is_nav, is_footer)

        self._current_a_href: str | None = None
        self._current_a_nav = False
        self._current_a_footer = False
        self._current_a_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}

        if self.discover_components:
            for href, label in _component_links(t, attr_map):
                href = href.strip()
                # A bare CMS action name (e.g. OfferSubscribe) needs browser evidence.
                if len(href) > 8192 or not any(marker in href for marker in ("/", ".", "?")):
                    continue
                if not re.search(r"[\s{}<>]", href):
                    self.component_links.append(ExtractedLink(
                        href, label[:160], in_nav=self._nav_depth > 0, in_footer=self._footer_depth > 0,
                        source="component_link",
                    ))

        if t == "script":
            kind = attr_map.get("type", "").lower().split(";")[0].strip()
            if not kind or kind == "module" or "javascript" in kind or "ecmascript" in kind:
                self.has_javascript = True
                self.script_count += 1
        elif "onclick" in attr_map or attr_map.get("href", "").lower().startswith("javascript:"):
            self.has_javascript = True

        el_id = attr_map.get("id", "").strip().lower()
        if el_id in SPA_MOUNT_IDS or "data-reactroot" in attr_map or "ng-app" in attr_map or "data-v-app" in attr_map:
            self.has_spa_shell = True

        if t == "base" and not self.base_href:
            href = attr_map.get("href", "").strip()
            if href:
                self.base_href = href
        elif t == "link":
            rel = attr_map.get("rel", "").lower()
            if "canonical" in rel.split() and not self.canonical_url:
                self.canonical_url = attr_map.get("href", "").strip()
        elif t == "meta":
            name = attr_map.get("name", "").lower()
            if name == "description" and not self.description:
                self.description = attr_map.get("content", "").strip()
        elif t == "title":
            self._in_title = True
        elif t == "h1" and not self._h1_captured:
            self._in_h1 = True
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self._current_a_href = href
                self._current_a_nav = self._nav_depth > 0
                self._current_a_footer = self._footer_depth > 0
                self._current_a_text = []
                # Use aria-label / title as fallback anchor text
                aria = attr_map.get("aria-label", "").strip() or attr_map.get("title", "").strip()
                if aria:
                    self._current_a_text.append(aria)
        elif t == "area":
            href = attr_map.get("href", "").strip()
            if href:
                self.links.append(
                    ExtractedLink(
                        href=href,
                        anchor_text=attr_map.get("alt", "").strip(),
                        in_nav=self._nav_depth > 0,
                        in_footer=self._footer_depth > 0,
                    )
                )

        if t in self.VOID_TAGS:
            return

        role = attr_map.get("role", "").lower()
        cls_id = f"{attr_map.get('class', '')} {attr_map.get('id', '')}"
        is_nav = t in NAV_TAGS or role == "navigation" or bool(NAV_HINT_RE.search(cls_id))
        is_footer = t in FOOTER_TAGS or role == "contentinfo"
        if is_nav:
            self._nav_depth += 1
        if is_footer:
            self._footer_depth += 1
        self._stack.append((t, is_nav, is_footer))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
        elif t == "h1" and self._in_h1:
            self._in_h1 = False
            self._h1_captured = True
        elif t == "a" and self._current_a_href is not None:
            anchor = WHITESPACE_RE.sub(" ", " ".join(self._current_a_text)).strip()
            self.links.append(
                ExtractedLink(
                    href=self._current_a_href,
                    anchor_text=anchor[:160],
                    in_nav=self._current_a_nav,
                    in_footer=self._current_a_footer,
                )
            )
            self._current_a_href = None
            self._current_a_text = []

        # Pop matching tag (tolerant to malformed/unclosed HTML)
        for idx in range(len(self._stack) - 1, -1, -1):
            st_tag, is_nav, is_footer = self._stack[idx]
            if st_tag == t:
                for _, pn, pf in self._stack[idx:]:
                    if pn:
                        self._nav_depth = max(0, self._nav_depth - 1)
                    if pf:
                        self._footer_depth = max(0, self._footer_depth - 1)
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        if self._current_a_href is not None:
            self._current_a_text.append(data)


def parse_html_page(html: str, page_url: str, *, discover_components: bool = False) -> ParsedPage:
    """Parse title, canonical, and links (preserving navigation hints) from HTML."""
    parser = _StructureHTMLParser(discover_components)
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass

    title = WHITESPACE_RE.sub(" ", "".join(parser.title_parts)).strip()[:300]
    h1 = WHITESPACE_RE.sub(" ", "".join(parser.h1_parts)).strip()[:300]
    desc = WHITESPACE_RE.sub(" ", parser.description).strip()[:500]
    base_href = urljoin(page_url, parser.base_href) if parser.base_href else page_url
    canonical = urljoin(base_href, parser.canonical_url) if parser.canonical_url else ""

    return ParsedPage(
        title=title,
        h1=h1,
        description=desc,
        canonical_url=canonical,
        base_href=base_href,
        links=parser.links + parser.component_links,
        has_javascript=parser.has_javascript,
        script_count=parser.script_count,
        has_spa_shell=parser.has_spa_shell,
    )


def parse_robots_txt(robots_text: str, robots_url: str) -> tuple[RobotsRules, list[str]]:
    """Parse robots.txt using shared RFC 9309 rules and extract declared Sitemap URLs."""
    rules = RobotsRules(robots_text, robots_url)
    return rules, list(rules.sitemaps)


def parse_sitemap_bytes(raw_bytes: bytes, source_url: str = "") -> dict[str, Any]:
    """Parse XML (or .xml.gz) sitemap into either sub_sitemaps or url entries with bounded decompression."""
    payload = raw_bytes
    if source_url.lower().endswith(".gz") or payload[:2] == b"\x1f\x8b":
        try:
            payload, truncated = bounded_decompress(payload, "gzip", SITEMAP_MAX_BYTES)
            if truncated:
                raise ValueError(f"Sitemap 解压后超过大小限制 ({SITEMAP_MAX_BYTES} bytes)")
        except ValueError:
            raise
        except Exception:
            pass
    elif len(payload) > SITEMAP_MAX_BYTES:
        raise ValueError(f"Sitemap 体积超过限制 ({SITEMAP_MAX_BYTES} bytes)")

    # Strip UTF-8 BOM or leading whitespace before XML declaration
    payload = payload.lstrip(b"\xef\xbb\xbf \t\r\n")
    root = ET.fromstring(payload)

    def _local_tag(el: ET.Element) -> str:
        return el.tag.rsplit("}", 1)[-1].lower() if "}" in el.tag else el.tag.lower()

    sub_sitemaps: list[str] = []
    urls: list[dict[str, str]] = []

    root_name = _local_tag(root)
    if root_name == "sitemapindex":
        for child in root:
            if _local_tag(child) != "sitemap":
                continue
            loc_text = ""
            for field_el in child:
                if _local_tag(field_el) == "loc" and field_el.text:
                    loc_text = field_el.text.strip()
                    break
            if loc_text:
                sub_sitemaps.append(loc_text)
    elif root_name == "urlset":
        for child in root:
            if _local_tag(child) != "url":
                continue
            loc_text = ""
            lastmod_text = ""
            for field_el in child:
                ft = _local_tag(field_el)
                if ft == "loc" and field_el.text:
                    loc_text = field_el.text.strip()
                elif ft == "lastmod" and field_el.text:
                    lastmod_text = field_el.text.strip()
            if loc_text:
                urls.append({"url": loc_text, "lastmod": lastmod_text})
    else:
        # Fallback: search anywhere in XML for <sitemap> or <url>
        for sm in root.findall(".//sm:sitemap", SITEMAP_NS) or root.findall(".//sitemap"):
            loc = sm.find("sm:loc", SITEMAP_NS)
            if loc is None:
                loc = sm.find("loc")
            if loc is not None and loc.text:
                sub_sitemaps.append(loc.text.strip())
        if not sub_sitemaps:
            for u in root.findall(".//sm:url", SITEMAP_NS) or root.findall(".//url"):
                loc = u.find("sm:loc", SITEMAP_NS)
                if loc is None:
                    loc = u.find("loc")
                lm = u.find("sm:lastmod", SITEMAP_NS)
                if lm is None:
                    lm = u.find("lastmod")
                if loc is not None and loc.text:
                    urls.append(
                        {
                            "url": loc.text.strip(),
                            "lastmod": lm.text.strip() if (lm is not None and lm.text) else "",
                        }
                    )

    return {
        "kind": "sitemapindex" if sub_sitemaps else "urlset",
        "sub_sitemaps": sub_sitemaps,
        "urls": urls,
    }


def guess_default_sitemaps(entry_url: str, subpath_prefix: str = "/") -> list[str]:
    """Candidate sitemap URLs to check if robots.txt doesn't declare any (including ancestor paths)."""
    parts = urlsplit(entry_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(url: str) -> None:
        if url not in seen:
            seen.add(url)
            candidates.append(url)

    path_ref = subpath_prefix if (subpath_prefix and subpath_prefix != "/") else (parts.path or "/")
    segs = [s for s in path_ref.strip("/").split("/") if s]
    # Probe from the deepest directory prefix up to parent directories (e.g. /de/offer/ -> /de/).
    for depth in range(len(segs), 0, -1):
        prefix = "/" + "/".join(segs[:depth])
        _add(f"{origin}{prefix}/sitemap.xml")

    _add(f"{origin}/sitemap.xml")
    _add(f"{origin}/sitemap_index.xml")
    return candidates
