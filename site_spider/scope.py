"""URL normalization, scope enforcement (root / subdomain / subpath), and structure classification."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

# Common multi-part public suffixes so we don't require external tldextract.
MULTI_PART_TLDS = {
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn", "mil.cn",
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "ltd.uk",
    "co.jp", "ne.jp", "or.jp", "go.jp", "ac.jp", "ed.jp", "gr.jp",
    "com.hk", "org.hk", "edu.hk", "gov.hk", "net.hk",
    "com.tw", "org.tw", "edu.tw", "gov.tw", "net.tw",
    "com.au", "net.au", "org.au", "edu.au", "gov.au",
    "com.sg", "org.sg", "edu.sg", "gov.sg",
    "com.br", "org.br", "net.br", "gov.br",
    "co.kr", "or.kr", "go.kr", "ac.kr",
    "co.in", "org.in", "net.in", "gov.in", "ac.in",
    "com.mx", "org.mx", "gob.mx",
    "com.tr", "org.tr", "gov.tr",
    "co.nz", "org.nz", "govt.nz",
    "co.za", "org.za", "gov.za",
    "com.my", "org.my", "gov.my",
    "com.vn", "org.vn", "gov.vn",
    "com.ph", "org.ph", "gov.ph",
    "com.ar", "org.ar", "gob.ar",
    "com.es", "org.es", "gob.es",
    "com.ua", "org.ua", "gov.ua",
    "co.id", "or.id", "go.id", "ac.id",
    "co.th", "or.th", "go.th", "ac.th",
    "eu.org", "github.io", "gitlab.io", "pages.dev", "vercel.app", "netlify.app",
}

FILE_LIKE_RE = re.compile(r"\.[a-z0-9]{1,6}$", re.IGNORECASE)
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
HEX_HASH_RE = re.compile(r"^[0-9a-f]{16,}$", re.IGNORECASE)
DATE_SEG_RE = re.compile(r"^(19|20)\d{2}([-_/]?(0[1-9]|1[0-2])([-_/]?(0[1-9]|[12]\d|3[01]))?)?$")
PREFIX_ID_RE = re.compile(r"^([a-zA-Z_]{1,24}[-_])(\d+)(\.[a-z0-9]{1,5})?$")
NUM_WITH_EXT_RE = re.compile(r"^(\d+)(\.[a-z0-9]{1,5})$", re.IGNORECASE)
PAGINATION_PATH_RE = re.compile(
    r"(?:^|/)(?:pages?|paged|pg)[/_-]?\d+(?:\.(?:s?html?|php|aspx?))?/?$", re.IGNORECASE
)
PAGINATION_QUERY_KEYS = {
    "page", "paged", "p", "pg", "pageno", "pagenum", "pagenumber", "pageindex",
    "currentpage", "offset", "cursor", "nextcursor", "prevcursor", "pagetoken",
    "page[number]", "page[offset]", "page[after]", "page[before]", "page[cursor]",
}

STATIC_HINTS = {
    "terms", "privacy", "legal", "about", "about-us", "contact", "contact-us",
    "faq", "help", "support", "cookies", "cookie-policy", "disclaimer",
    "copyright", "imprint", "sitemap", "accessibility", "security",
    "terms-of-use", "privacy-policy", "license",
}
LIST_HINTS = {
    "list", "lists", "category", "categories", "cat", "tag", "tags", "forum",
    "forums", "board", "boards", "gallery", "archive", "archives", "index",
    "catalog", "catalogue", "directory", "channel", "channels", "topics",
    "collection", "collections", "search", "explore", "latest", "recent",
    "popular", "trending", "all",
}
TAXONOMY_PATHS = {"category", "categories", "tag", "tags", "collection", "collections"}
FORUM_INDEX_RE = re.compile(r"^(?:forumid|subforumsid|categoryid)[-_]\d+$", re.I)
DETAIL_HINTS = {
    "detail", "details", "article", "articles", "post", "posts", "topic",
    "thread", "threads", "item", "items", "product", "products", "p", "dp",
    "news", "story", "stories", "entry", "view", "show", "read", "doc",
    "question", "questions", "answer", "answers", "issue", "issues", "pull",
}


def is_ip_or_local(host: str) -> bool:
    if not host:
        return True
    h = host.strip("[]").lower()
    if h == "localhost" or "." not in h:
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def extract_registrable_domain(host: str) -> str:
    """Return registrable apex domain (e.g. consumer.huawei.com -> huawei.com)."""
    clean = host.strip().lower().rstrip(".")
    if clean.startswith("["):
        clean = clean[1:].split("]", 1)[0]
    elif clean.count(":") == 1:
        clean = clean.split(":", 1)[0]
    if is_ip_or_local(clean):
        return clean
    parts = [p for p in clean.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    last_two = ".".join(parts[-2:])
    if last_two in MULTI_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last_two


def sanitize_domain_dirname(host: str) -> str:
    """Convert host[:port] into a safe single-domain folder name."""
    name = host.strip().lower().rstrip(".")
    name = name.replace(":", "_")
    name = re.sub(r"[^a-z0-9._-]", "_", name)
    name = re.sub(r"_+", "_", name).strip("._")
    return name or "unknown_domain"


def extract_subpath_prefix(path: str) -> str:
    """Compute a clean directory prefix from an entry URL path."""
    if not path or path == "/":
        return "/"
    cleaned = re.sub(r"/{2,}", "/", path)
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if cleaned.endswith("/"):
        return cleaned
    last_seg = cleaned.rsplit("/", 1)[-1]
    # If the entry URL points to a file like /docs/index.html, use parent directory /docs/
    if FILE_LIKE_RE.search(last_seg) and "." in last_seg:
        parent = cleaned.rsplit("/", 1)[0]
        return (parent + "/") if parent else "/"
    return cleaned + "/"


def _format_netloc(host: str, port: int | None) -> str:
    formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{formatted_host}:{port}" if port else formatted_host


def _canonicalize_path_encoding(path: str) -> str:
    """Normalize percent-encoding casing and encode non-ASCII chars consistently."""
    if not path:
        return "/"
    # Decode unreserved ASCII chars & normalize hex uppercase, encode non-ASCII as UTF-8
    def _norm_pct(match: re.Match) -> str:
        code = int(match.group(1), 16)
        ch = chr(code)
        if code < 128 and (ch.isalnum() or ch in "-._~"):
            return ch
        return f"%{code:02X}"

    cleaned = re.sub(r"%([0-9a-fA-F]{2})", _norm_pct, path)
    return quote(cleaned, safe="/%:@!$&'()*+,;=-._~")


def normalize_entry_url(
    raw_url: str,
    *,
    ignore_query: bool = False,
    strip_query_params: tuple[str, ...] = (),
) -> str:
    """Use the same canonical URL key for seeds and discovered links."""
    text = (raw_url or "").strip()
    if not text:
        raise ValueError("URL 不能为空")
    if text.startswith("//"):
        text = "https:" + text
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text):
        text = "https://" + text
    scheme = urlsplit(text).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"仅支持 http / https URL，当前协议: {scheme}")
    url = normalize_url(text, ignore_query=ignore_query, strip_query_params=strip_query_params)
    if not url:
        raise ValueError(f"无法解析有效域名: {raw_url}")
    return url


def normalize_url(
    raw_url: str,
    base_url: str | None = None,
    ignore_query: bool = False,
    strip_query_params: tuple[str, ...] = (),
) -> str | None:
    """Resolve relative links and canonicalize URL for deduplication."""
    if not raw_url:
        return None
    href = raw_url.strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:", "blob:", "about:")):
        return None
    try:
        resolved = urljoin(base_url, href) if base_url else href
        parts = urlsplit(resolved)
    except ValueError:
        return None

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if not parts.hostname:
        return None

    host = parts.hostname.lower()
    try:
        port = parts.port
    except ValueError:
        return None
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = _format_netloc(host, port)

    # Decode unreserved escapes before resolving dot segments so that an
    # encoded ".." cannot be mistaken for a child of the requested directory.
    path = _canonicalize_path_encoding(parts.path)
    path = re.sub(r"/{2,}", "/", path)
    # Normalize dot segments if any remained
    if "/./" in path or "/../" in path or path.endswith(("/.", "/..")):
        segs: list[str] = []
        for seg in path.split("/"):
            if seg == "" or seg == ".":
                continue
            if seg == "..":
                if segs:
                    segs.pop()
            else:
                segs.append(seg)
        trailing = "/" if (path.endswith("/") or path.endswith(("/.", "/.."))) and segs else ""
        path = "/" + "/".join(segs) + trailing

    query = ""
    if not ignore_query and parts.query:
        strip_set = {p.lower() for p in strip_query_params}
        pairs = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in strip_set
        ]
        if pairs:
            # Preserve the order of repeated parameters such as ordered filters.
            pairs.sort(key=lambda kv: kv[0])
            query = urlencode(pairs, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


@dataclass
class ScopePolicy:
    """Defines allowed URLs and single-domain output folder for root / subdomain / subpath modes."""

    entry_url: str
    scope: str  # root | subdomain | subpath
    scheme: str
    entry_host: str
    entry_netloc: str
    registrable_domain: str
    subpath_prefix: str
    exclude_extensions: tuple[str, ...] = ()
    accepted_hosts: set[str] = field(default_factory=set)

    @classmethod
    def from_url(
        cls,
        raw_url: str,
        scope: str = "subpath",
        custom_subpath: str = "",
        exclude_extensions: tuple[str, ...] = (),
        *,
        ignore_query: bool = False,
        strip_query_params: tuple[str, ...] = (),
    ) -> "ScopePolicy":
        normalized = normalize_entry_url(
            raw_url, ignore_query=ignore_query, strip_query_params=strip_query_params
        )
        parts = urlsplit(normalized)
        host = (parts.hostname or "").lower()
        netloc = parts.netloc.lower()
        reg_domain = extract_registrable_domain(host)
        scope_clean = (scope or "subpath").strip().lower()
        if scope_clean not in ("root", "subdomain", "subpath"):
            scope_clean = "subpath"

        if custom_subpath and custom_subpath.strip():
            prefix = extract_subpath_prefix(_canonicalize_path_encoding(custom_subpath.strip()))
        else:
            prefix = extract_subpath_prefix(parts.path)

        accepted = {host}
        return cls(
            entry_url=normalized,
            scope=scope_clean,
            scheme=parts.scheme,
            entry_host=host,
            entry_netloc=netloc,
            registrable_domain=reg_domain,
            subpath_prefix=prefix,
            exclude_extensions=tuple(e.lower() for e in exclude_extensions),
            accepted_hosts=accepted,
        )

    def register_redirect_host(self, redirected_url: str) -> None:
        """Accept canonical host redirects (e.g., example.com -> www.example.com) within same domain."""
        parts = urlsplit(redirected_url)
        new_host = (parts.hostname or "").lower()
        if not new_host:
            return
        if extract_registrable_domain(new_host) == self.registrable_domain:
            self.accepted_hosts.add(new_host)
            if self.entry_host == self.registrable_domain and new_host == f"www.{self.registrable_domain}":
                self.entry_host = new_host
                self.entry_netloc = parts.netloc.lower()

    @property
    def root_url(self) -> str:
        return f"{self.scheme}://{self.entry_netloc}/"

    @property
    def seed_urls(self) -> list[str]:
        if self.scope == "root":
            seeds = [self.root_url]
            if self.entry_url.rstrip("/") != self.root_url.rstrip("/"):
                seeds.append(self.entry_url)
            return seeds
        if self.scope == "subdomain":
            seeds = [self.entry_url]
            if self.root_url.rstrip("/") != self.entry_url.rstrip("/"):
                seeds.append(self.root_url)
            return seeds
        if self.allows(self.entry_url):
            return [self.entry_url]
        return [self.root_url.rstrip("/") + self.subpath_prefix]

    @property
    def domain_dir_name(self) -> str:
        """Single-domain output folder name under OUTPUT_DIR/."""
        if self.scope == "subdomain":
            return sanitize_domain_dirname(self.registrable_domain)
        return sanitize_domain_dirname(self.entry_netloc)

    def task_folder_name(self, scope: str | None = None) -> str:
        scope = scope or self.scope
        host = self.registrable_domain if scope == "subdomain" else self.entry_netloc
        path = self.subpath_prefix.strip("/") if scope == "subpath" else scope
        label = re.sub(r"[^a-zA-Z0-9_-]+", "-", path).strip("-") or "subpath"
        return f"{sanitize_domain_dirname(host)[:100]}-{label[:80]}"

    def cache_identity(self) -> tuple[str, ...]:
        if self.scope == "subpath":
            return self.scope, self.scheme, self.entry_netloc, self.subpath_prefix
        return self.scope, self.entry_url

    def task_folder_prefix(self, scope: str | None = None) -> str:
        scope = scope or self.scope
        host = self.registrable_domain if scope == "subdomain" else self.entry_netloc
        prefix = self.subpath_prefix if scope == "subpath" else ""
        label = re.sub(r"[^A-Za-z0-9_-]+", "_", prefix).strip("_") or scope
        identity = json.dumps([self.entry_url, scope, prefix], ensure_ascii=False)
        key = hashlib.sha256(identity.encode()).hexdigest()[:12]
        return f"{sanitize_domain_dirname(host)[:80]}_{label[:48]}--{key}-"

    @property
    def description(self) -> str:
        if self.scope == "root":
            return f"根目录模式：{self.scheme}://{self.entry_netloc}/ 全站路径（不含其他子域名）"
        if self.scope == "subdomain":
            return f"二级域名模式：{self.registrable_domain} 及全部二级/子域名 (*.{self.registrable_domain})"
        return f"子目录模式：{self.scheme}://{self.entry_netloc}{self.subpath_prefix}*"

    def is_excluded_extension(self, path: str) -> bool:
        if not self.exclude_extensions:
            return False
        low = path.lower().rstrip("/")
        return any(low.endswith(ext) for ext in self.exclude_extensions)

    def allows(self, url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return False
        host = (parts.hostname or "").lower()
        if not host:
            return False
        path = parts.path or "/"
        if self.is_excluded_extension(path):
            return False

        if self.scope == "subdomain":
            return host == self.registrable_domain or host.endswith("." + self.registrable_domain)

        if host not in self.accepted_hosts:
            return False

        if self.scope == "root":
            return True

        # subpath mode: segment-boundary prefix match
        prefix = self.subpath_prefix
        if prefix == "/":
            return True
        prefix_no_slash = prefix.rstrip("/")
        if path == prefix_no_slash or path == prefix or path.startswith(prefix):
            return True
        return False

    def preview_dict(self) -> dict[str, Any]:
        return {
            "normalized_url": self.entry_url,
            "entry_host": self.entry_host,
            "entry_netloc": self.entry_netloc,
            "registrable_domain": self.registrable_domain,
            "subpath_prefix": self.subpath_prefix,
            "domain_dir_name": self.task_folder_name(),
            "scopes": {
                "root": {
                    "label": "根目录",
                    "rule": f"{self.scheme}://{self.entry_netloc}/*",
                    "seed": self.root_url,
                    "output_folder": self.task_folder_name("root"),
                },
                "subdomain": {
                    "label": "二级域名",
                    "rule": f"*.{self.registrable_domain}/* (含 {self.registrable_domain})",
                    "seed": self.entry_url,
                    "output_folder": self.task_folder_name("subdomain"),
                },
                "subpath": {
                    "label": "子目录",
                    "rule": f"{self.scheme}://{self.entry_netloc}{self.subpath_prefix}*",
                    "seed": self.entry_url,
                    "output_folder": self.task_folder_name("subpath"),
                },
            },
        }


def _generalize_segment(seg: str, idx: int, total: int) -> tuple[str, bool]:
    """Turn dynamic path segment into template token and report if it looks dynamic."""
    if not seg:
        return "", False
    low = seg.lower()
    if seg.isdigit():
        if len(seg) == 4 and (seg.startswith("19") or seg.startswith("20")):
            return "{year}", True
        return "{id}", True
    if UUID_RE.match(seg):
        return "{uuid}", True
    if HEX_HASH_RE.match(seg):
        return "{hash}", True
    if DATE_SEG_RE.match(seg):
        return "{date}", True
    m_pref = PREFIX_ID_RE.match(seg)
    if m_pref:
        ext = m_pref.group(3) or ""
        return f"{m_pref.group(1)}{{id}}{ext}", True
    m_num_ext = NUM_WITH_EXT_RE.match(seg)
    if m_num_ext:
        return f"{{id}}{m_num_ext.group(2)}", True

    # Long article-like slug or file slug at deeper path
    is_last = idx == total - 1
    if is_last and "." in seg:
        stem, ext = seg.rsplit(".", 1)
        if ext.lower() in ("html", "htm", "shtml", "php", "aspx", "jsp"):
            if stem.lower() in ("index", "default", "home"):
                return seg, False
            if len(stem) >= 18 or stem.count("-") >= 2 or re.search(r"\d{3,}", stem):
                return f"{{slug}}.{ext.lower()}", True
    if is_last and (seg.count("-") >= 3 or (len(seg) >= 28 and ("-" in seg or "_" in seg))):
        return "{slug}", True
    if low in STATIC_HINTS or low in LIST_HINTS or low in DETAIL_HINTS:
        return seg, False
    return seg, False


def _is_pagination(path: str, query_pairs: list[tuple[str, str]]) -> bool:
    if PAGINATION_PATH_RE.search(path):
        return True
    for key, value in query_pairs:
        name = key.lower().replace("_", "").replace("-", "")
        if name in PAGINATION_QUERY_KEYS:
            return True
        # "from" is also common attribution metadata, e.g. ?from=homepage.
        if name in {"start", "from", "startindex", "firstresult"} and value.isdecimal():
            return True
    return False


def is_pagination_url(url: str) -> bool:
    """Recognize pagination in both fresh discoveries and legacy queue rows."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return _is_pagination(parts.path, parse_qsl(parts.query, keep_blank_values=True))


def classify_url(
    url: str,
    policy: ScopePolicy,
    depth: int = 0,
    in_nav: bool = False,
    structure_max_depth: int = 2,
) -> dict[str, Any]:
    """Extract L1/L2/L3 hierarchy, generalized URL pattern, page_type, and structural flag."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    query = parts.query

    # Compute segments relative to subpath prefix (for subpath mode) or host root
    rel_path = path
    if policy.scope == "subpath" and policy.subpath_prefix != "/":
        pref = policy.subpath_prefix.rstrip("/")
        if rel_path.startswith(pref):
            rel_path = rel_path[len(pref):] or "/"
    segments = [s for s in rel_path.split("/") if s]

    # Build generalized URL template across full path
    full_segments = [s for s in path.split("/") if s]
    pattern_segs = [_generalize_segment(seg, i, len(full_segments))[0] for i, seg in enumerate(full_segments)]

    trailing = "/" if path.endswith("/") and pattern_segs else ""
    base_pattern = f"{parts.scheme}://{parts.netloc}/" + "/".join(pattern_segs) + trailing
    query_pairs = parse_qsl(query, keep_blank_values=True) if query else []
    if query_pairs:
        q_keys = sorted({k for k, _ in query_pairs})
        if q_keys:
            base_pattern += "?" + "&".join(f"{k}={{val}}" for k in q_keys)

    # Collapse dynamic path segments (IDs, UUIDs, slugs, hashes) before labeling L1/L2/L3
    # so thousands of article/topic IDs don't explode the section hierarchy.
    rel_labels = pattern_segs[len(full_segments) - len(segments):]
    has_dynamic_seg = rel_labels != segments

    # Extract L1 / L2 / L3 hierarchy labels
    if policy.scope == "subdomain" and host != policy.entry_host:
        # In multi-subdomain crawls, include subdomain clearly in hierarchy
        l1 = host
        l2 = rel_labels[0] if len(rel_labels) >= 1 else "首页"
        l3 = rel_labels[1] if len(rel_labels) >= 2 else ""
    else:
        if not rel_labels:
            l1 = "首页"
            l2 = ""
            l3 = ""
        else:
            l1 = rel_labels[0]
            l2 = rel_labels[1] if len(rel_labels) >= 2 else ""
            l3 = rel_labels[2] if len(rel_labels) >= 3 else ""

    # Determine page_type
    low_segs = [s.lower() for s in segments]
    last_low = low_segs[-1] if low_segs else ""
    last_stem = last_low.rsplit(".", 1)[0] if "." in last_low else last_low
    is_pagination = _is_pagination(path, query_pairs)
    # Pagination is a navigation surface even under /products/ and /posts/.
    # Its path often contains numbers that otherwise match detail templates.
    if is_pagination:
        page_type = "list"
    elif not segments and not query:
        page_type = "home"
    elif last_stem in STATIC_HINTS and len(segments) <= 2:
        page_type = "static"
    elif (
        last_low in LIST_HINTS
        or (len(low_segs) >= 2 and low_segs[-2] in TAXONOMY_PATHS and "." not in last_low)
        or FORUM_INDEX_RE.match(last_low)
    ):
        # Numeric category IDs and long collection slugs also lead to listings.
        page_type = "list"
    elif any(s in DETAIL_HINTS for s in low_segs[:-1]) or has_dynamic_seg:
        page_type = "detail"
    elif any(s in LIST_HINTS for s in low_segs):
        page_type = "list"
    elif len(segments) <= 2 and not has_dynamic_seg:
        page_type = "section"
    else:
        page_type = "detail"

    # Preserve the page type below the structural depth limit. The caller
    # still uses in_nav to prioritize links within the structure queue.
    is_structure = (
        depth <= structure_max_depth
        and not is_pagination
        and page_type in ("home", "section", "static", "list")
    )

    return {
        "host": host,
        "path": path,
        "l1": l1,
        "l2": l2,
        "l3": l3,
        "url_pattern": base_pattern,
        "page_type": page_type,
        "is_structure": is_structure,
        "is_pagination": is_pagination,
    }
