"""HTML structural link parser, robots.txt reader, and recursive XML Sitemap parser."""

from __future__ import annotations

import hashlib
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
BODY_SKIP_TAGS = NAV_TAGS | FOOTER_TAGS | {
    "head", "title", "script", "style", "template", "noscript", "svg", "canvas",
}
BODY_CHROME_RE = re.compile(r"(?:^|[\s_-])(?:nav|navbar|navigation|menu|breadcrumb|footer)(?:$|[\s_-])", re.I)
HIDDEN_STYLE_RE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)
MIN_HASH_TEXT_LENGTH = 80
MAX_SCHEMA_CHARS = 256 * 1024
MAX_SCHEMA_TYPES = 64
MAX_HREFLANG = 256
MAX_ROBOTS_DIRECTIVES = 32
LIST_SCHEMA_TYPES = {"itemlist", "collectionpage", "searchresultspage"}
DETAIL_SCHEMA_TYPES = {
    "product", "productgroup", "article", "newsarticle", "blogposting", "techarticle", "discussionforumposting",
}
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
BARE_DOMAIN_RE = re.compile(r"^(?:[a-z0-9_-]+\.)+[a-z]{2,63}(?::\d+)?(?:[/?#]|$)", re.I)
COMPONENT_PLACEHOLDER_RE = re.compile(
    r"[\s{}<>]|%7[bd]|(?:^|[=/])(?:undefined|null)(?=[/?&#]|$)", re.I
)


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
    content_hash: str = ""
    page_type_hint: str = ""
    meta_robots: str = ""
    hreflang: list[dict[str, str]] = field(default_factory=list)
    schema_types: list[str] = field(default_factory=list)

    @property
    def best_title(self) -> str:
        return (self.title or self.h1 or "").strip()


def _is_generic_nav_url(value: str) -> bool:
    cleaned = value.strip()
    low = cleaned.lower()
    if not (low.startswith("http://") or low.startswith("https://") or low.startswith("/")):
        return False
    return not any(marker in low for marker in _ASSET_PATH_MARKERS)


def _is_component_url(value: str) -> bool:
    """Filter CMS action names and unexpanded fields, preserving genuine anchors separately."""
    if len(value) > 8192 or not any(marker in value for marker in ("/", ".", "?")):
        return False
    if COMPONENT_PLACEHOLDER_RE.search(value) or value.startswith(("#", "[")):
        return False
    # A bare host would otherwise be joined to the current path as a subfolder.
    # Keep plain relative file names such as "index.html" and "item.php?id=3".
    if BARE_DOMAIN_RE.match(value) and not re.match(r"^[^/?#]+\.(?:s?html?|php|aspx?|jsp)(?:[?#]|$)", value, re.I):
        return False
    return not re.match(r"^(?!https?://)[a-z][a-z0-9+.-]*:", value, re.I)


def _schema_page_type(raw: str, types: dict[str, str]) -> str:
    """Collect JSON-LD types, using only page-level entities to classify the document."""
    if len(raw) > MAX_SCHEMA_CHARS:
        return ""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    nodes = [(data, True)]
    hint = ""
    while nodes:
        node, page_level = nodes.pop()
        if isinstance(node, list):
            nodes.extend((item, page_level) for item in reversed(node) if isinstance(item, (dict, list)))
            continue
        if not isinstance(node, dict):
            continue
        kinds = node.get("@type")
        for item in (kinds if isinstance(kinds, list) else [kinds]):
            if not isinstance(item, str):
                continue
            name = item.strip().rstrip("/").rsplit("/", 1)[-1].removeprefix("schema:")
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9:_-]{0,79}", name):
                continue
            kind = name.lower()
            if len(types) < MAX_SCHEMA_TYPES:
                types.setdefault(kind, name)
            if page_level and kind in LIST_SCHEMA_TYPES:
                hint = "list"
            elif page_level and kind in DETAIL_SCHEMA_TYPES and not hint:
                hint = "detail"
        for key, child in reversed(node.items()):
            if key not in ("@context", "@type") and isinstance(child, (dict, list)):
                nodes.append((child, page_level and key in ("@graph", "mainEntity")))
    return hint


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
        self.page_type_hint = ""
        self.schema_types: dict[str, str] = {}
        self.robots_directives: dict[str, str] = {}
        self.alternates: dict[tuple[str, str], str] = {}
        self._in_schema = False
        self._body_hash = hashlib.sha256()
        self._body_length = 0
        self._body_skip_depth = 0

        self._in_title = False
        self._in_h1 = False
        self._h1_captured = False
        self._nav_depth = 0
        self._footer_depth = 0
        self._stack: list[tuple[str, bool, bool, bool]] = []  # (tag, is_nav, is_footer, skip_body)

        self._current_a_href: str | None = None
        self._current_a_nav = False
        self._current_a_footer = False
        self._current_a_source = ""
        self._current_a_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}

        for attr in ("data-next-url", "data-prev-url"):
            value = attr_map.get(attr, "").strip()
            if value and _is_component_url(value):
                self.links.append(ExtractedLink(value, source="pagination"))
        if self.discover_components:
            for href, label in _component_links(t, attr_map):
                href = href.strip()
                if _is_component_url(href):
                    self.component_links.append(ExtractedLink(
                        href, label[:160], in_nav=self._nav_depth > 0, in_footer=self._footer_depth > 0,
                        source="component_link",
                    ))

        if t == "script":
            kind = attr_map.get("type", "").lower().split(";")[0].strip()
            self._in_schema = kind == "application/ld+json"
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
            rel = attr_map.get("rel", "").lower().split()
            href = attr_map.get("href", "").strip()
            if "canonical" in rel and not self.canonical_url:
                self.canonical_url = href
            lang = attr_map.get("hreflang", "").strip()
            if ("alternate" in rel and 0 < len(lang) <= 64 and 0 < len(href) <= 2048
                    and len(self.alternates) < MAX_HREFLANG):
                self.alternates.setdefault((lang.lower(), href), lang)
            if href and ("next" in rel or "prev" in rel):
                self.links.append(ExtractedLink(href, source="pagination"))
        elif t == "meta":
            name = attr_map.get("name", "").strip().lower()
            if name == "description" and not self.description:
                self.description = attr_map.get("content", "").strip()
            elif name == "robots":
                content = attr_map.get("content", "")[:4096]
                for value in re.split(r",(?=\s*[a-zA-Z])", content):
                    if len(self.robots_directives) >= MAX_ROBOTS_DIRECTIVES:
                        break
                    directive = " ".join(value.split())
                    if 0 < len(directive) <= 256:
                        self.robots_directives.setdefault(directive.lower(), directive)
        elif t == "title":
            self._in_title = True
        elif t == "h1" and not self._h1_captured:
            self._in_h1 = True
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self._current_a_href = href
                rel = attr_map.get("rel", "").lower().split()
                self._current_a_source = "pagination" if "next" in rel or "prev" in rel else ""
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
        skip_body = (
            t in BODY_SKIP_TAGS
            or role in {"navigation", "menu", "contentinfo", "banner"}
            or (bool(cls_id.strip()) and BODY_CHROME_RE.search(cls_id) is not None)
            or "hidden" in attr_map
            or attr_map.get("aria-hidden", "").lower() == "true"
            or bool("style" in attr_map and HIDDEN_STYLE_RE.search(attr_map["style"]))
        )
        if skip_body:
            self._body_skip_depth += 1
        self._stack.append((t, is_nav, is_footer, skip_body))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script":
            self._in_schema = False
        elif t == "title":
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
                    source=self._current_a_source,
                )
            )
            self._current_a_href = None
            self._current_a_text = []

        # Pop matching tag (tolerant to malformed/unclosed HTML)
        for idx in range(len(self._stack) - 1, -1, -1):
            st_tag = self._stack[idx][0]
            if st_tag == t:
                for _, pn, pf, skipped in self._stack[idx:]:
                    if pn:
                        self._nav_depth = max(0, self._nav_depth - 1)
                    if pf:
                        self._footer_depth = max(0, self._footer_depth - 1)
                    if skipped:
                        self._body_skip_depth -= 1
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_schema:
            hint = _schema_page_type(data, self.schema_types)
            if hint and self.page_type_hint != "list":
                self.page_type_hint = hint
        if self._body_skip_depth == 0:
            text = " ".join(data.split())
            if text:
                if self._body_length:
                    self._body_hash.update(b" ")
                self._body_hash.update(text.encode("utf-8", "replace"))
                self._body_length += len(text)
        if self._in_title:
            self.title_parts.append(data)
        if self._in_h1:
            self.h1_parts.append(data)
        if self._current_a_href is not None:
            self._current_a_text.append(data)

    @property
    def content_hash(self) -> str:
        # Empty JS shells and tiny boilerplate snippets don't establish duplicate content.
        return self._body_hash.hexdigest() if self._body_length >= MIN_HASH_TEXT_LENGTH else ""

    def hreflang(self, base_href: str) -> list[dict[str, str]]:
        """Resolve once the document's base URL is known, without queuing alternate markets."""
        result: dict[tuple[str, str], dict[str, str]] = {}
        for (key, href), lang in self.alternates.items():
            try:
                target = urljoin(base_href, href)
                parts = urlsplit(target)
                if len(target) > 2048 or parts.scheme not in ("http", "https") or not parts.hostname:
                    continue
            except ValueError:
                continue
            result.setdefault((key, target), {"lang": lang, "href": target})
        return list(result.values())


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
    try:
        base_href = urljoin(page_url, parser.base_href) if parser.base_href else page_url
    except ValueError:
        base_href = page_url
    try:
        canonical = urljoin(base_href, parser.canonical_url) if parser.canonical_url else ""
    except ValueError:
        canonical = ""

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
        content_hash=parser.content_hash,
        page_type_hint=parser.page_type_hint,
        meta_robots=", ".join(parser.robots_directives.values()),
        hreflang=parser.hreflang(base_href),
        schema_types=list(parser.schema_types.values()),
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
