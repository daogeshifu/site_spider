#!/usr/bin/env python3
"""
Collect and persist all discoverable URLs under https://consumer.huawei.com/<site>/community/.

Zero third-party dependencies (Python 3 standard library only).

Why both Sitemap + Community API?
  - Official XML sitemap (`forum-sitemap.xml`) only exposes recent threads (~18.5k URLs on /en/community/).
  - The public Huawei Community backend API (`sgw-sg.c.huawei.com/forward/club/forum/`) exposes:
      * All categories, boards (forumId), and sub-boards (subForumsId)
      * All active board posts + Gallery posts (~68.5k topics)
      * Global site feed including legacy/archived boards (totalTopics ~80.5k)

Outputs (saved in --output-dir, default ./output):
  - huawei_community_urls.db : SQLite database with deduplication & crash-safe resume checkpoints
  - urls.txt                 : All unique URLs, one per line
  - urls.csv                 : Structured UTF-8-SIG CSV with metadata (Excel-friendly)
  - summary.json             : Aggregated statistics by page type, source, and forum

Examples:
  # Fast mode: official sitemaps + board/sub-board structural pages (~5s, ~18.5k URLs)
  python3 fetch_huawei_community_urls.py --mode sitemap

  # Active boards mode: sitemap + all visible boards & gallery (~1-2 min, ~68.5k URLs)
  python3 fetch_huawei_community_urls.py --mode forums

  # Full mode (default): sitemap + all visible boards + global API sweep (~2-3 min)
  python3 fetch_huawei_community_urls.py --mode full
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime as dt
import gzip
import http.client
import json
import math
import random
import re
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SGW_API_BASE_DEFAULT = "https://sgw-sg.c.huawei.com/forward/club/forum/"
SGW_APP_ID_DEFAULT = "5881CD5912A8D0AA39AEC96F2EC2388A"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
TOPIC_ID_RE = re.compile(r"topicId-(\d+)")
SGW_API_URL_RE = re.compile(
    r'<item[^>]+data-key=["\']sgwApiUrl["\'][^>]+data-value=["\']([^"\']*)["\']',
    re.IGNORECASE,
)
SGW_APP_ID_RE = re.compile(
    r'<item[^>]+data-key=["\']sgwAppId["\'][^>]+data-value=["\']([^"\']*)["\']',
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms_to_iso(raw_ms: Any) -> str:
    if raw_ms is None or raw_ms == "":
        return ""
    try:
        ts = int(raw_ms) / 1000.0
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OSError):
        return ""


def merge_sources(existing: str, incoming: str) -> str:
    parts = {s.strip() for s in (existing or "").split(",") if s.strip()}
    for s in (incoming or "").split(","):
        if s.strip():
            parts.add(s.strip())
    return ",".join(sorted(parts))


class UrlStore:
    """Thread-safe SQLite store with URL deduplication and resume checkpoints."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS urls (
                    url           TEXT PRIMARY KEY,
                    page_type     TEXT NOT NULL,
                    topic_id      INTEGER,
                    forum_id      TEXT DEFAULT '',
                    forum_name    TEXT DEFAULT '',
                    category_name TEXT DEFAULT '',
                    title         TEXT DEFAULT '',
                    created_at    TEXT DEFAULT '',
                    lastmod       TEXT DEFAULT '',
                    sources       TEXT DEFAULT '',
                    first_seen_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_urls_page_type ON urls(page_type);
                CREATE INDEX IF NOT EXISTS idx_urls_topic_id ON urls(topic_id);
                CREATE INDEX IF NOT EXISTS idx_urls_forum_id ON urls(forum_id);

                CREATE TABLE IF NOT EXISTS completed_tasks (
                    task_key     TEXT PRIMARY KEY,
                    completed_at TEXT NOT NULL,
                    item_count   INTEGER DEFAULT 0
                );
                """
            )
            self._conn.commit()

    def reset_progress(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM completed_tasks;")
            self._conn.commit()

    def is_done(self, task_key: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "SELECT 1 FROM completed_tasks WHERE task_key = ?;", (task_key,)
            )
            return cur.fetchone() is not None

    def mark_done(self, task_key: str, item_count: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO completed_tasks (task_key, completed_at, item_count)
                VALUES (?, ?, ?)
                ON CONFLICT(task_key) DO UPDATE SET
                    completed_at = excluded.completed_at,
                    item_count = excluded.item_count;
                """,
                (task_key, utc_now_iso(), item_count),
            )
            self._conn.commit()

    def upsert_many(self, rows: list[dict[str, Any]]) -> int:
        if not rows:
            return 0
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            inserted_or_updated = 0
            for r in rows:
                url = r["url"]
                existing = cur.execute(
                    "SELECT sources FROM urls WHERE url = ?;", (url,)
                ).fetchone()
                merged_src = merge_sources(existing[0] if existing else "", r.get("source", ""))
                cur.execute(
                    """
                    INSERT INTO urls (
                        url, page_type, topic_id, forum_id, forum_name,
                        category_name, title, created_at, lastmod, sources, first_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        page_type = CASE WHEN excluded.page_type != '' THEN excluded.page_type ELSE urls.page_type END,
                        topic_id = COALESCE(urls.topic_id, excluded.topic_id),
                        forum_id = CASE WHEN excluded.forum_id != '' THEN excluded.forum_id ELSE urls.forum_id END,
                        forum_name = CASE WHEN excluded.forum_name != '' THEN excluded.forum_name ELSE urls.forum_name END,
                        category_name = CASE WHEN excluded.category_name != '' THEN excluded.category_name ELSE urls.category_name END,
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE urls.title END,
                        created_at = CASE WHEN excluded.created_at != '' THEN excluded.created_at ELSE urls.created_at END,
                        lastmod = CASE WHEN excluded.lastmod != '' THEN excluded.lastmod ELSE urls.lastmod END,
                        sources = ?;
                    """,
                    (
                        url,
                        r.get("page_type", ""),
                        r.get("topic_id"),
                        str(r.get("forum_id") or ""),
                        str(r.get("forum_name") or ""),
                        str(r.get("category_name") or ""),
                        str(r.get("title") or ""),
                        str(r.get("created_at") or ""),
                        str(r.get("lastmod") or ""),
                        merged_src,
                        now,
                        merged_src,
                    ),
                )
                inserted_or_updated += 1
            self._conn.commit()
            return inserted_or_updated

    def count_urls(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM urls;").fetchone()
            return int(row[0]) if row else 0

    def export_all(self, output_dir: Path, extra_summary: dict[str, Any] | None = None) -> dict[str, Any]:
        output_dir.mkdir(parents=True, exist_ok=True)
        txt_path = output_dir / "urls.txt"
        csv_path = output_dir / "urls.csv"
        summary_path = output_dir / "summary.json"

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT url, page_type, topic_id, forum_id, forum_name,
                       category_name, title, created_at, lastmod, sources
                FROM urls
                ORDER BY page_type ASC, COALESCE(topic_id, 0) ASC, url ASC;
                """
            ).fetchall()

        with txt_path.open("w", encoding="utf-8", newline="\n") as f_txt:
            for row in rows:
                f_txt.write(row[0] + "\n")

        fieldnames = [
            "url",
            "page_type",
            "topic_id",
            "forum_id",
            "forum_name",
            "category_name",
            "title",
            "created_at",
            "lastmod",
            "sources",
        ]
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f_csv:
            writer = csv.writer(f_csv)
            writer.writerow(fieldnames)
            writer.writerows(rows)

        by_type: dict[str, int] = {}
        by_source: dict[str, int] = {}
        by_forum: dict[str, int] = {}
        topic_ids: list[int] = []
        for row in rows:
            _, page_type, topic_id, forum_id, forum_name, _, _, _, _, sources = row
            by_type[page_type] = by_type.get(page_type, 0) + 1
            for src in (sources or "").split(","):
                if src:
                    by_source[src] = by_source.get(src, 0) + 1
            if page_type == "topic":
                fk = f"{forum_id} ({forum_name})" if forum_name else (forum_id or "unknown")
                by_forum[fk] = by_forum.get(fk, 0) + 1
            if topic_id is not None:
                topic_ids.append(int(topic_id))

        summary: dict[str, Any] = {
            "exported_at": utc_now_iso(),
            "total_unique_urls": len(rows),
            "by_page_type": dict(sorted(by_type.items())),
            "by_source": dict(sorted(by_source.items())),
            "topic_id_min": min(topic_ids) if topic_ids else None,
            "topic_id_max": max(topic_ids) if topic_ids else None,
            "topics_by_forum": dict(sorted(by_forum.items(), key=lambda kv: -kv[1])),
            "files": {
                "sqlite": str(self.db_path),
                "txt": str(txt_path),
                "csv": str(csv_path),
                "summary": str(summary_path),
            },
        }
        if extra_summary:
            summary.update(extra_summary)

        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return summary

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class HuaweiCommunityClient:
    """Resilient HTTP client for Huawei Consumer Community sitemaps and SGW API."""

    def __init__(
        self,
        site: str = "en",
        timeout: int = 25,
        retries: int = 5,
        delay: float = 0.15,
        sgw_api_base: str | None = None,
    ) -> None:
        self.site = site.strip("/")
        self.api_site = self.site.replace("-", "").lower()
        if self.api_site == "worldwide":
            self.api_site = "en"
        self.community_base = f"https://consumer.huawei.com/{self.site}/community/"
        self.sgw_api_base = sgw_api_base.rstrip("/") + "/" if sgw_api_base else SGW_API_BASE_DEFAULT
        self.sgw_app_id = SGW_APP_ID_DEFAULT
        self.timeout = timeout
        self.retries = retries
        self.delay = delay
        self._ssl_ctx = ssl.create_default_context()

    def discover_gateway(self) -> tuple[str, str]:
        """Auto-detect regional SGW API base URL & App ID from the community homepage HTML."""
        try:
            raw = self._request_bytes(
                self.community_base,
                headers={"Accept": "text/html,application/xhtml+xml,*/*"},
            )
            html = raw.decode("utf-8", errors="replace")
            m_url = SGW_API_URL_RE.search(html)
            if m_url and m_url.group(1).strip():
                url = m_url.group(1).strip()
                if url.startswith("//"):
                    url = "https:" + url
                self.sgw_api_base = url.rstrip("/") + "/"
            m_app = SGW_APP_ID_RE.search(html)
            if m_app and m_app.group(1).strip():
                self.sgw_app_id = m_app.group(1).strip()
        except Exception as exc:
            print(
                f"  [warn] Could not auto-detect gateway from {self.community_base} ({exc}); "
                f"using {self.sgw_api_base}",
                file=sys.stderr,
                flush=True,
            )
        return self.sgw_api_base, self.sgw_app_id

    def _request_bytes(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
    ) -> bytes:
        req_headers = {
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "gzip",
        }
        if headers:
            req_headers.update(headers)

        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            if self.delay > 0:
                time.sleep(self.delay * random.uniform(0.7, 1.3))
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_ctx) as resp:
                    raw = resp.read()
                    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                        raw = gzip.decompress(raw)
                    return raw
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code in (400, 403, 404):
                    raise
                if attempt < self.retries:
                    backoff = min(20.0, (1.5 ** attempt) + random.uniform(0.2, 0.8))
                    print(f"  [retry {attempt}/{self.retries}] HTTP {exc.code} on {url}, sleeping {backoff:.1f}s", file=sys.stderr, flush=True)
                    time.sleep(backoff)
            except (
                urllib.error.URLError,
                ssl.SSLError,
                TimeoutError,
                http.client.HTTPException,
                ConnectionError,
                OSError,
            ) as exc:
                last_err = exc
                if attempt < self.retries:
                    backoff = min(20.0, (1.5 ** attempt) + random.uniform(0.2, 0.8))
                    print(f"  [retry {attempt}/{self.retries}] {type(exc).__name__} on {url}: {exc}, sleeping {backoff:.1f}s", file=sys.stderr, flush=True)
                    time.sleep(backoff)

        raise RuntimeError(f"Failed after {self.retries} attempts: {url} ({last_err})")

    def fetch_xml(self, url: str) -> ET.Element:
        raw = self._request_bytes(url, headers={"Accept": "application/xml,text/xml,*/*"})
        return ET.fromstring(raw)

    def post_api(
        self,
        endpoint: str,
        payload: dict[str, Any],
        required_key: str | None = None,
        require_non_null: bool = False,
    ) -> dict[str, Any]:
        body = {
            "site": self.api_site,
            "sgwAppId": self.sgw_app_id,
            **payload,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "request-source": "H5",
            "site": self.api_site,
            "SGW-APP-ID": self.sgw_app_id,
            "Origin": "https://consumer.huawei.com",
            "Referer": self.community_base,
        }
        url = self.sgw_api_base + endpoint
        encoded = json.dumps(body).encode("utf-8")
        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            raw = self._request_bytes(url, method="POST", headers=headers, data=encoded)
            data = json.loads(raw.decode("utf-8"))
            rc = data.get("resultCode")
            is_err_code = rc is not None and str(rc) not in ("0", "")
            missing_req = required_key is not None and (
                required_key not in data or (require_non_null and data.get(required_key) is None)
            )
            if not is_err_code and not missing_req:
                return data
            last_err = RuntimeError(
                f"API returned error/empty payload on {endpoint}: "
                f"resultCode={rc!r}, resultMsg={data.get('resultMsg')!r}, keys={list(data.keys())}"
            )
            if attempt < self.retries:
                backoff = min(20.0, (1.5 ** attempt) + random.uniform(0.3, 1.0))
                print(
                    f"  [api-retry {attempt}/{self.retries}] {last_err}, sleeping {backoff:.1f}s",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(backoff)
        raise RuntimeError(f"Failed after {self.retries} API attempts on {endpoint}: {last_err}")

    def topic_url(self, topic_id: int | str) -> str:
        return f"{self.community_base}details/topicId-{topic_id}/"


def collect_sitemaps(client: HuaweiCommunityClient, store: UrlStore) -> int:
    index_url = f"{client.community_base}forum-sitemap.xml"
    print(f"[1/4] Fetching sitemap index: {index_url}")
    root = client.fetch_xml(index_url)

    sub_sitemaps: list[str] = []
    for sm in root.findall(".//sm:sitemap", SITEMAP_NS) or root.findall(".//sitemap"):
        loc = sm.find("sm:loc", SITEMAP_NS)
        if loc is None:
            loc = sm.find("loc")
        if loc is not None and loc.text:
            sub_sitemaps.append(loc.text.strip())

    # If the root itself is already a urlset rather than sitemapindex
    if not sub_sitemaps:
        sub_sitemaps = [index_url]

    print(f"      Found {len(sub_sitemaps)} sub-sitemap(s).")
    total_found = 0
    for idx, sm_url in enumerate(sub_sitemaps, start=1):
        task_key = f"sitemap:{sm_url}"
        if store.is_done(task_key):
            print(f"      [{idx}/{len(sub_sitemaps)}] Already completed (skipping): {sm_url}")
            continue
        sm_root = client.fetch_xml(sm_url)
        rows: list[dict[str, Any]] = []
        for u in sm_root.findall(".//sm:url", SITEMAP_NS) or sm_root.findall(".//url"):
            loc = u.find("sm:loc", SITEMAP_NS)
            if loc is None:
                loc = u.find("loc")
            lm = u.find("sm:lastmod", SITEMAP_NS)
            if lm is None:
                lm = u.find("lastmod")
            if loc is None or not loc.text:
                continue
            url = loc.text.strip()
            m_tid = TOPIC_ID_RE.search(url)
            tid = int(m_tid.group(1)) if m_tid else None
            rows.append(
                {
                    "url": url,
                    "page_type": "topic" if tid is not None else "other",
                    "topic_id": tid,
                    "lastmod": lm.text.strip() if (lm is not None and lm.text) else "",
                    "source": "sitemap",
                }
            )
        store.upsert_many(rows)
        store.mark_done(task_key, len(rows))
        total_found += len(rows)
        print(f"      [{idx}/{len(sub_sitemaps)}] {sm_url} -> {len(rows)} URLs (store unique={store.count_urls()})")
    return total_found


def collect_structure(client: HuaweiCommunityClient, store: UrlStore) -> list[dict[str, Any]]:
    print(f"[2/4] Fetching board/category tree via category_forums/1 (site={client.api_site})")
    data = client.post_api("category_forums/1", {})
    categories = data.get("categoryList") or []

    rows: list[dict[str, Any]] = [
        {"url": client.community_base, "page_type": "home", "title": "HUAWEI Community Home", "source": "structure"},
        {"url": f"{client.community_base}terms/", "page_type": "static", "title": "Community Terms", "source": "structure"},
        {"url": f"{client.community_base}privacy/", "page_type": "static", "title": "Community Privacy", "source": "structure"},
    ]
    forums: list[dict[str, Any]] = []

    for cat in categories:
        cat_name = str(cat.get("categoryName") or "")
        cat_type = int(cat.get("categoryType") or 0)
        for forum in cat.get("forumList") or []:
            fid = str(forum.get("forumId") or "")
            fname = str(forum.get("forumName") or "")
            if not fid:
                continue
            if cat_type == 1:
                f_url = f"{client.community_base}gallery/forumId-{fid}/"
                p_type = "gallery"
            elif cat_type == 3:
                f_url = f"{client.community_base}hfa/?forumId={fid}"
                p_type = "hfa"
            else:
                f_url = f"{client.community_base}list/forumId-{fid}/"
                p_type = "forum"
            rows.append(
                {
                    "url": f_url,
                    "page_type": p_type,
                    "forum_id": fid,
                    "forum_name": fname,
                    "category_name": cat_name,
                    "title": fname,
                    "source": "category_api",
                }
            )
            forums.append(
                {
                    "forum_id": fid,
                    "forum_name": fname,
                    "category_name": cat_name,
                    "category_type": cat_type,
                }
            )
            for sf in forum.get("subForumList") or []:
                sfid = sf.get("subForumsId")
                sfname = str(sf.get("name") or "")
                if sfid is not None:
                    rows.append(
                        {
                            "url": f"{client.community_base}list/forumId-{fid}/subForumsId-{sfid}/",
                            "page_type": "subforum",
                            "forum_id": fid,
                            "forum_name": fname,
                            "category_name": cat_name,
                            "title": sfname,
                            "source": "category_api",
                        }
                    )

    store.upsert_many(rows)
    print(f"      Saved {len(rows)} structural URLs ({len(forums)} boards across {len(categories)} categories).")
    return forums


def topic_to_row(
    client: HuaweiCommunityClient,
    topic: dict[str, Any],
    source: str,
    forum_lookup: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    raw_tid = topic.get("topicId")
    if raw_tid is None:
        return None
    try:
        tid = int(raw_tid)
    except (ValueError, TypeError):
        return None
    fid = str(topic.get("forumId") or "")
    fmeta = forum_lookup.get(fid, {})
    return {
        "url": client.topic_url(tid),
        "page_type": "topic",
        "topic_id": tid,
        "forum_id": fid,
        "forum_name": str(topic.get("forumName") or fmeta.get("forum_name") or ""),
        "category_name": str(topic.get("categoryName") or fmeta.get("category_name") or ""),
        "title": str(topic.get("subject") or ""),
        "created_at": ms_to_iso(topic.get("createDate")),
        "source": source,
    }


def paginate_topics_task(
    client: HuaweiCommunityClient,
    store: UrlStore,
    task_prefix: str,
    base_payload: dict[str, Any],
    source_name: str,
    forum_lookup: dict[str, dict[str, Any]],
    page_size: int,
    workers: int,
    max_pages: int | None,
    label: str,
) -> dict[str, Any]:
    # Probe page 1 (or read totalTopics) to determine total pages
    first_res = client.post_api(
        "topics/1",
        {**base_payload, "pageIndex": 1, "pageSize": page_size, "sortMethod": 1},
        required_key="totalTopics",
    )
    total_topics = int(first_res.get("totalTopics") or 0)
    total_pages = max(1, math.ceil(total_topics / page_size)) if total_topics > 0 else 0
    if max_pages is not None:
        total_pages = min(total_pages, max_pages)

    first_key = f"{task_prefix}:ps={page_size}:p=1"
    if total_pages >= 1 and not store.is_done(first_key):
        first_rows = [
            r
            for t in (first_res.get("topics") or [])
            if (r := topic_to_row(client, t, source_name, forum_lookup)) is not None
        ]
        store.upsert_many(first_rows)
        store.mark_done(first_key, len(first_rows))

    pending_pages = [
        p for p in range(2, total_pages + 1) if not store.is_done(f"{task_prefix}:ps={page_size}:p={p}")
    ]
    print(
        f"      [{label}] api_total={total_topics}, total_pages={total_pages}, "
        f"pending_pages={len(pending_pages)}, store_unique={store.count_urls()}"
    )

    if not pending_pages:
        return {"label": label, "api_total": total_topics, "total_pages": total_pages, "fetched_pages": 0}

    completed = 0
    failed_pages: list[int] = []

    def fetch_page(page_idx: int) -> tuple[int, int]:
        res = client.post_api(
            "topics/1",
            {**base_payload, "pageIndex": page_idx, "pageSize": page_size, "sortMethod": 1},
            required_key="topics",
            require_non_null=(total_topics > 0),
        )
        topics = res.get("topics") or []
        rows = [
            r
            for t in topics
            if (r := topic_to_row(client, t, source_name, forum_lookup)) is not None
        ]
        store.upsert_many(rows)
        if rows or int(res.get("totalTopics") or 0) == 0:
            store.mark_done(f"{task_prefix}:ps={page_size}:p={page_idx}", len(rows))
        return page_idx, len(rows)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(fetch_page, p): p for p in pending_pages}
        try:
            for fut in concurrent.futures.as_completed(future_map):
                p = future_map[fut]
                try:
                    _, n_items = fut.result()
                    completed += 1
                    if completed % 10 == 0 or completed == len(pending_pages):
                        print(
                            f"      [{label}] progress {completed}/{len(pending_pages)} pages "
                            f"(last page {p}: {n_items} items, store_unique={store.count_urls()})"
                        )
                except Exception as exc:
                    failed_pages.append(p)
                    print(f"      [{label}] ERROR on page {p}: {exc}", file=sys.stderr)
        except KeyboardInterrupt:
            pool.shutdown(wait=False, cancel_futures=True)
            raise

    return {
        "label": label,
        "api_total": total_topics,
        "total_pages": total_pages,
        "fetched_pages": completed,
        "failed_pages": failed_pages,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect all discoverable URLs from Huawei Consumer Community and save to SQLite/CSV/TXT."
    )
    parser.add_argument(
        "--site",
        default="en",
        help="Site path code under consumer.huawei.com/<site>/community/ (default: en)",
    )
    parser.add_argument(
        "--mode",
        choices=["sitemap", "forums", "full"],
        default="full",
        help=(
            "Collection scope: "
            "'sitemap' = XML sitemaps + structural board URLs (~18.5k, ~5s); "
            "'forums' = sitemap + all visible boards & gallery (~68.5k, ~1-2 min); "
            "'full' = forums + global site feed sweep (~68k-80k, ~2-3 min, default)."
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "output",
        help="Directory for SQLite DB, urls.txt, urls.csv, and summary.json (default: ./output)",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=200,
        help="API pageSize per request (default: 200; verified supported by Huawei SGW API)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=5,
        help="Concurrent worker threads for API pagination (default: 5)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.15,
        help="Polite delay in seconds per request with random jitter (default: 0.15)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=25,
        help="HTTP request timeout in seconds (default: 25)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=5,
        help="Max retries per failed request (default: 5)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Optional cap on API pages per task (useful for quick smoke tests)",
    )
    parser.add_argument(
        "--sgw-api-base",
        default=None,
        help="Optional override for SGW API base URL (auto-detected from site homepage by default)",
    )
    parser.add_argument(
        "--reset-progress",
        action="store_true",
        help="Clear checkpoint table and re-fetch all pages (existing URLs remain deduplicated)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    started = time.time()

    output_dir: Path = args.output_dir
    db_path = output_dir / "huawei_community_urls.db"
    store = UrlStore(db_path)
    if args.reset_progress:
        print("Clearing saved checkpoints (--reset-progress)...")
        store.reset_progress()

    client = HuaweiCommunityClient(
        site=args.site,
        timeout=args.timeout,
        retries=args.retries,
        delay=args.delay,
        sgw_api_base=args.sgw_api_base,
    )
    if not args.sgw_api_base:
        gw, _ = client.discover_gateway()
        print(f"[0/4] Detected regional API gateway for site={args.site}: {gw}", flush=True)

    api_stats: list[dict[str, Any]] = []
    interrupted = False

    try:
        collect_sitemaps(client, store)
        forums = collect_structure(client, store)
        forum_lookup = {f["forum_id"]: f for f in forums}

        if args.mode in ("forums", "full"):
            print(f"[3/4] Paginating all {len(forums)} active boards (including Gallery)...")
            for idx, f in enumerate(forums, start=1):
                fid = f["forum_id"]
                fname = f["forum_name"]
                stat = paginate_topics_task(
                    client=client,
                    store=store,
                    task_prefix=f"forum:{args.site}:{fid}",
                    base_payload={"forumId": int(fid) if fid.isdigit() else fid},
                    source_name="forum_api",
                    forum_lookup=forum_lookup,
                    page_size=args.page_size,
                    workers=args.workers,
                    max_pages=args.max_pages,
                    label=f"forum {idx}/{len(forums)} {fid} {fname}",
                )
                api_stats.append(stat)
        else:
            print("[3/4] Skipping per-forum API pagination (--mode sitemap).")

        if args.mode == "full":
            print("[4/4] Sweeping global feeds (queryType=0 & queryType=3) for archived/unlisted board topics...")
            for qt in (0, 3):
                stat = paginate_topics_task(
                    client=client,
                    store=store,
                    task_prefix=f"global:{args.site}:qt={qt}",
                    base_payload={"queryType": qt},
                    source_name=f"global_qt{qt}_api",
                    forum_lookup=forum_lookup,
                    page_size=args.page_size,
                    workers=args.workers,
                    max_pages=args.max_pages,
                    label=f"global queryType={qt}",
                )
                api_stats.append(stat)
        else:
            print(f"[4/4] Skipping global sweep (--mode {args.mode}).")

    except KeyboardInterrupt:
        interrupted = True
        print("\nInterrupted by user! Exporting partial results collected so far...", file=sys.stderr)
    finally:
        elapsed = round(time.time() - started, 2)
        summary = store.export_all(
            output_dir,
            extra_summary={
                "site": args.site,
                "mode": args.mode,
                "interrupted": interrupted,
                "elapsed_seconds": elapsed,
                "api_task_stats": api_stats,
            },
        )
        store.close()

    print("\n=== DONE ===")
    print(f"Total unique URLs : {summary['total_unique_urls']}")
    print(f"By page type      : {summary['by_page_type']}")
    print(f"By source         : {summary['by_source']}")
    print(f"Elapsed           : {elapsed}s")
    print(f"Saved TXT         : {summary['files']['txt']}")
    print(f"Saved CSV         : {summary['files']['csv']}")
    print(f"Saved SQLite DB   : {summary['files']['sqlite']}")
    print(f"Saved Summary     : {summary['files']['summary']}")
    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
