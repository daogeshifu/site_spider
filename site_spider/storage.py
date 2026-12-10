"""Thread-safe SQLite storage with URL deduplication, resume queue, and live tree queries."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

from .models import merge_sources, utc_now_iso


class SiteUrlStore:
    """SQLite database per single domain supporting crash/pause-safe resume & live UI queries."""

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
                    url            TEXT PRIMARY KEY,
                    host           TEXT NOT NULL,
                    path           TEXT NOT NULL,
                    depth          INTEGER DEFAULT 0,
                    phase          TEXT DEFAULT 'detail',
                    page_type      TEXT DEFAULT 'other',
                    l1             TEXT DEFAULT '',
                    l2             TEXT DEFAULT '',
                    l3             TEXT DEFAULT '',
                    url_pattern    TEXT DEFAULT '',
                    title          TEXT DEFAULT '',
                    anchor_text    TEXT DEFAULT '',
                    parent_url     TEXT DEFAULT '',
                    http_status    INTEGER DEFAULT 0,
                    content_type   TEXT DEFAULT '',
                    outlinks_count INTEGER DEFAULT 0,
                    lastmod        TEXT DEFAULT '',
                    sources        TEXT DEFAULT '',
                    extra_json     TEXT DEFAULT '',
                    is_crawled     INTEGER DEFAULT 0,
                    error_msg      TEXT DEFAULT '',
                    first_seen_at  TEXT NOT NULL,
                    crawled_at     TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_urls_phase ON urls(phase);
                CREATE INDEX IF NOT EXISTS idx_urls_page_type ON urls(page_type);
                CREATE INDEX IF NOT EXISTS idx_urls_host ON urls(host);
                CREATE INDEX IF NOT EXISTS idx_urls_l1 ON urls(l1);
                CREATE INDEX IF NOT EXISTS idx_urls_l1_l2 ON urls(l1, l2);
                CREATE INDEX IF NOT EXISTS idx_urls_crawled ON urls(is_crawled);

                CREATE TABLE IF NOT EXISTS crawl_queue (
                    url         TEXT PRIMARY KEY,
                    depth       INTEGER NOT NULL,
                    priority    INTEGER NOT NULL,
                    phase       TEXT NOT NULL,
                    parent_url  TEXT DEFAULT '',
                    anchor_text TEXT DEFAULT '',
                    status      TEXT NOT NULL DEFAULT 'pending',
                    updated_at  TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_queue_fetch
                    ON crawl_queue(status, phase, priority, depth);

                CREATE TABLE IF NOT EXISTS completed_tasks (
                    task_key     TEXT PRIMARY KEY,
                    completed_at TEXT NOT NULL,
                    item_count   INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS crawl_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def clear_all(self) -> None:
        """Reset all URLs, queue items, and checkpoints for a fresh crawl."""
        with self._lock:
            self._conn.executescript(
                """
                DELETE FROM urls;
                DELETE FROM crawl_queue;
                DELETE FROM completed_tasks;
                """
            )
            self._conn.commit()

    def reset_in_progress_to_pending(self) -> int:
        """Recover any in_progress queue items after pause/interruption."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE crawl_queue SET status = 'pending', updated_at = ? WHERE status = 'in_progress';",
                (utc_now_iso(),),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def prepare_supplement(
        self,
        seed_urls: list[str],
        retry_failed: bool = True,
        refresh_structure: bool = True,
    ) -> dict[str, int]:
        """Prepare existing cache for incremental/supplemental crawl while keeping cached detail pages."""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            # 1. Recover interrupted in_progress tasks
            recovered = int(
                cur.execute(
                    "UPDATE crawl_queue SET status = 'pending', updated_at = ? WHERE status = 'in_progress';",
                    (now,),
                ).rowcount
                or 0
            )
            # 2. Retry previously failed pages
            retried_failed = 0
            if retry_failed:
                retried_failed = int(
                    cur.execute(
                        "UPDATE crawl_queue SET status = 'pending', updated_at = ? WHERE status = 'failed';",
                        (now,),
                    ).rowcount
                    or 0
                )
            # 3. Allow sitemap re-discovery to pick up newly added URLs (existing URLs stay deduplicated)
            cleared_sitemaps = int(
                cur.execute("DELETE FROM completed_tasks WHERE task_key LIKE 'sitemap:%';").rowcount or 0
            )
            # Older Huawei adapters marked API-only discoveries as successful page visits.
            cur.execute(
                """UPDATE urls SET is_crawled = 0 WHERE is_crawled = 1 AND http_status = 0
                   AND crawled_at = '' AND instr(sources, 'adapter:huawei_') > 0"""
            )
            # 4. Re-queue seed URLs & shallow structure pages (depth <= 1) so newly published links are discovered,
            #    while already-crawled detail pages remain 'done' (cache hit).
            refreshed_struct = 0
            if refresh_structure:
                refreshed_struct = int(
                    cur.execute(
                        """
                        UPDATE crawl_queue
                        SET status = 'pending', updated_at = ?
                        WHERE phase = 'structure' AND depth <= 1 AND status = 'done';
                        """,
                        (now,),
                    ).rowcount
                    or 0
                )
            for seed in seed_urls:
                cur.execute(
                    """
                    UPDATE crawl_queue
                    SET status = 'pending', phase = 'structure', priority = 0, updated_at = ?
                    WHERE url = ?;
                    """,
                    (now, seed),
                )
            self._conn.commit()
        return {
            "recovered_in_progress": recovered,
            "retried_failed": retried_failed,
            "cleared_sitemaps": cleared_sitemaps,
            "refreshed_structure": refreshed_struct,
        }

    def set_meta(self, key: str, value: Any) -> None:
        raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO crawl_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value;
                """,
                (key, raw),
            )
            self._conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM crawl_meta WHERE key = ?;", (key,)
            ).fetchone()
        if not row:
            return default
        raw = row[0]
        try:
            return json.loads(raw)
        except Exception:
            return raw

    def get_all_meta(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM crawl_meta;").fetchall()
        out: dict[str, Any] = {}
        for k, v in rows:
            try:
                out[k] = json.loads(v)
            except Exception:
                out[k] = v
        return out

    def is_task_done(self, task_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM completed_tasks WHERE task_key = ?;", (task_key,)
            ).fetchone()
            return row is not None

    def mark_task_done(self, task_key: str, item_count: int) -> None:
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

    def count_urls(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM urls").fetchone()[0])

    def upsert_urls(self, rows: list[dict[str, Any]], max_urls: int = 0) -> int:
        """Insert or enrich discovered URLs with source merging and structure promotion."""
        if not rows:
            return 0
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            count = 0
            remaining = max_urls - cur.execute("SELECT COUNT(*) FROM urls").fetchone()[0] if max_urls else None
            for r in rows:
                url = r["url"]
                existing = cur.execute(
                    "SELECT sources, phase, depth, is_crawled FROM urls WHERE url = ?;",
                    (url,),
                ).fetchone()
                if not existing and remaining is not None:
                    if remaining <= 0:
                        continue
                    remaining -= 1
                merged_src = merge_sources(existing[0] if existing else "", r.get("source", ""))

                incoming_phase = r.get("phase") or "detail"
                if existing:
                    # Preserve 'structure' classification once discovered as main structure
                    final_phase = "structure" if (existing[1] == "structure" or incoming_phase == "structure") else incoming_phase
                    final_depth = min(int(existing[2]), int(r.get("depth", existing[2])))
                else:
                    final_phase = incoming_phase
                    final_depth = int(r.get("depth", 0))

                extra_raw = r.get("extra_json", "")
                if isinstance(extra_raw, dict):
                    extra_raw = json.dumps(extra_raw, ensure_ascii=False)

                cur.execute(
                    """
                    INSERT INTO urls (
                        url, host, path, depth, phase, page_type,
                        l1, l2, l3, url_pattern, title, anchor_text,
                        parent_url, http_status, content_type, outlinks_count,
                        lastmod, sources, extra_json, is_crawled, error_msg,
                        first_seen_at, crawled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        depth = ?,
                        phase = ?,
                        page_type = CASE
                            WHEN urls.page_type IN ('home', 'forum', 'gallery', 'subforum', 'topic') THEN urls.page_type
                            WHEN excluded.page_type != '' AND excluded.page_type != 'other' THEN excluded.page_type
                            ELSE urls.page_type
                        END,
                        l1 = CASE WHEN excluded.l1 != '' THEN excluded.l1 ELSE urls.l1 END,
                        l2 = CASE WHEN excluded.l2 != '' THEN excluded.l2 ELSE urls.l2 END,
                        l3 = CASE WHEN excluded.l3 != '' THEN excluded.l3 ELSE urls.l3 END,
                        url_pattern = CASE WHEN excluded.url_pattern != '' THEN excluded.url_pattern ELSE urls.url_pattern END,
                        title = CASE WHEN excluded.title != '' THEN excluded.title ELSE urls.title END,
                        anchor_text = CASE WHEN urls.anchor_text = '' AND excluded.anchor_text != '' THEN excluded.anchor_text ELSE urls.anchor_text END,
                        parent_url = CASE WHEN urls.parent_url = '' AND excluded.parent_url != '' THEN excluded.parent_url ELSE urls.parent_url END,
                        http_status = CASE WHEN excluded.http_status > 0 THEN excluded.http_status ELSE urls.http_status END,
                        content_type = CASE WHEN excluded.content_type != '' THEN excluded.content_type ELSE urls.content_type END,
                        outlinks_count = CASE WHEN excluded.outlinks_count > urls.outlinks_count THEN excluded.outlinks_count ELSE urls.outlinks_count END,
                        lastmod = CASE WHEN excluded.lastmod != '' THEN excluded.lastmod ELSE urls.lastmod END,
                        sources = ?,
                        extra_json = CASE WHEN excluded.extra_json != '' THEN excluded.extra_json ELSE urls.extra_json END,
                        is_crawled = CASE WHEN excluded.is_crawled != 0 THEN excluded.is_crawled ELSE urls.is_crawled END,
                        error_msg = CASE WHEN excluded.is_crawled = 1 THEN '' WHEN excluded.error_msg != '' THEN excluded.error_msg ELSE urls.error_msg END,
                        crawled_at = CASE WHEN excluded.crawled_at != '' THEN excluded.crawled_at ELSE urls.crawled_at END;
                    """,
                    (
                        url,
                        str(r.get("host") or ""),
                        str(r.get("path") or "/"),
                        final_depth,
                        final_phase,
                        str(r.get("page_type") or "other"),
                        str(r.get("l1") or ""),
                        str(r.get("l2") or ""),
                        str(r.get("l3") or ""),
                        str(r.get("url_pattern") or ""),
                        str(r.get("title") or ""),
                        str(r.get("anchor_text") or ""),
                        str(r.get("parent_url") or ""),
                        int(r.get("http_status") or 0),
                        str(r.get("content_type") or ""),
                        int(r.get("outlinks_count") or 0),
                        str(r.get("lastmod") or ""),
                        merged_src,
                        str(extra_raw or ""),
                        int(r.get("is_crawled") or 0),
                        str(r.get("error_msg") or ""),
                        now,
                        str(r.get("crawled_at") or ""),
                        final_depth,
                        final_phase,
                        merged_src,
                    ),
                )
                count += 1
            self._conn.commit()
            return count

    def enqueue_many(self, items: list[dict[str, Any]]) -> int:
        """Add URLs to persistent crawl queue; promotes pending items to structure if higher priority."""
        if not items:
            return 0
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            added = 0
            for it in items:
                url = it["url"]
                depth = int(it.get("depth", 0))
                priority = int(it.get("priority", 50))
                phase = str(it.get("phase", "detail"))
                parent_url = str(it.get("parent_url", ""))
                anchor_text = str(it.get("anchor_text", ""))

                existing = cur.execute(
                    "SELECT status, phase, priority, depth FROM crawl_queue WHERE url = ?;",
                    (url,),
                ).fetchone()
                if existing is None:
                    cur.execute(
                        """
                        INSERT INTO crawl_queue (url, depth, priority, phase, parent_url, anchor_text, status, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 'pending', ?);
                        """,
                        (url, depth, priority, phase, parent_url, anchor_text, now),
                    )
                    added += 1
                elif existing[0] == "pending":
                    # Promote detail -> structure or lower priority/depth if found closer to nav
                    new_phase = "structure" if (existing[1] == "structure" or phase == "structure") else phase
                    new_prio = min(int(existing[2]), priority)
                    new_depth = min(int(existing[3]), depth)
                    if (new_phase, new_prio, new_depth) != (existing[1], existing[2], existing[3]):
                        cur.execute(
                            """
                            UPDATE crawl_queue
                            SET phase = ?, priority = ?, depth = ?, updated_at = ?
                            WHERE url = ? AND status = 'pending';
                            """,
                            (new_phase, new_prio, new_depth, now, url),
                        )
            self._conn.commit()
            return added

    def pop_next_batch(self, phase: str | None, batch_size: int = 1) -> list[dict[str, Any]]:
        """Atomically claim next pending URL(s) from the persistent queue."""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            if phase:
                rows = cur.execute(
                    """
                    SELECT url, depth, priority, phase, parent_url, anchor_text
                    FROM crawl_queue
                    WHERE status = 'pending' AND phase = ?
                    ORDER BY priority ASC, depth ASC, rowid ASC
                    LIMIT ?;
                    """,
                    (phase, batch_size),
                ).fetchall()
            else:
                rows = cur.execute(
                    """
                    SELECT url, depth, priority, phase, parent_url, anchor_text
                    FROM crawl_queue
                    WHERE status = 'pending'
                    ORDER BY CASE WHEN phase = 'structure' THEN 0 ELSE 1 END,
                             priority ASC, depth ASC, rowid ASC
                    LIMIT ?;
                    """,
                    (batch_size,),
                ).fetchall()
            if not rows:
                return []
            urls = [r[0] for r in rows]
            placeholders = ",".join("?" for _ in urls)
            cur.execute(
                f"UPDATE crawl_queue SET status = 'in_progress', updated_at = ? WHERE url IN ({placeholders});",
                [now] + urls,
            )
            self._conn.commit()
            return [
                {
                    "url": r[0],
                    "depth": int(r[1]),
                    "priority": int(r[2]),
                    "phase": r[3],
                    "parent_url": r[4],
                    "anchor_text": r[5],
                }
                for r in rows
            ]

    def mark_queue_status(self, url: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE crawl_queue SET status = ?, updated_at = ? WHERE url = ?;",
                (status, utc_now_iso(), url),
            )
            self._conn.commit()

    def get_stats(self) -> dict[str, Any]:
        """Compute live crawl counters for SSE progress updates."""
        with self._lock:
            cur = self._conn.cursor()
            total_urls = int(cur.execute("SELECT COUNT(*) FROM urls;").fetchone()[0])
            crawled_ok = int(cur.execute("SELECT COUNT(*) FROM urls WHERE is_crawled = 1;").fetchone()[0])
            failed_pages = int(cur.execute("SELECT COUNT(*) FROM urls WHERE is_crawled = -1;").fetchone()[0])
            structure_urls = int(
                cur.execute("SELECT COUNT(*) FROM urls WHERE phase = 'structure';").fetchone()[0]
            )
            sitemap_urls = int(
                cur.execute("SELECT COUNT(*) FROM urls WHERE sources LIKE '%sitemap%';").fetchone()[0]
            )
            detail_urls = max(0, total_urls - structure_urls)

            pending_structure = int(
                cur.execute(
                    "SELECT COUNT(*) FROM crawl_queue WHERE status = 'pending' AND phase = 'structure';"
                ).fetchone()[0]
            )
            pending_detail = int(
                cur.execute(
                    "SELECT COUNT(*) FROM crawl_queue WHERE status = 'pending' AND phase != 'structure';"
                ).fetchone()[0]
            )
            l1_count = int(
                cur.execute("SELECT COUNT(DISTINCT l1) FROM urls WHERE l1 != '';").fetchone()[0]
            )
            l2_count = int(
                cur.execute(
                    "SELECT COUNT(*) FROM (SELECT DISTINCT l1, l2 FROM urls WHERE l2 != '');"
                ).fetchone()[0]
            )
            l3_count = int(
                cur.execute(
                    "SELECT COUNT(*) FROM (SELECT DISTINCT l1, l2, l3 FROM urls WHERE l3 != '');"
                ).fetchone()[0]
            )
            by_type = {
                str(r[0]): int(r[1])
                for r in cur.execute(
                    "SELECT page_type, COUNT(*) FROM urls GROUP BY page_type ORDER BY COUNT(*) DESC;"
                ).fetchall()
            }
            by_host = {
                str(r[0]): int(r[1])
                for r in cur.execute(
                    "SELECT host, COUNT(*) FROM urls GROUP BY host ORDER BY COUNT(*) DESC;"
                ).fetchall()
            }

        return {
            "discovered_urls": total_urls,
            "crawled_pages": crawled_ok,
            "failed_pages": failed_pages,
            "structure_urls": structure_urls,
            "detail_urls": detail_urls,
            "sitemap_urls": sitemap_urls,
            "pending_structure": pending_structure,
            "pending_detail": pending_detail,
            "l1_count": l1_count,
            "l2_count": l2_count,
            "l3_count": l3_count,
            "host_count": len(by_host),
            "by_page_type": by_type,
            "by_host": by_host,
        }

    def get_structure_tree(self, max_l1: int = 80, max_l2: int = 40, max_l3: int = 30) -> dict[str, Any]:
        """Build hierarchical L1 -> L2 -> L3 site structure tree with counts & templates."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT url, host, phase, page_type, l1, l2, l3, url_pattern, title, is_crawled
                FROM urls
                ORDER BY CASE WHEN phase = 'structure' THEN 0 ELSE 1 END, depth ASC, url ASC;
                """
            ).fetchall()

        total = len(rows)
        l1_map: dict[str, dict[str, Any]] = {}

        for url, host, phase, page_type, l1, l2, l3, pattern, title, is_crawled in rows:
            l1_key = l1 or "首页"
            is_struct = phase == "structure"

            node1 = l1_map.get(l1_key)
            if node1 is None:
                node1 = {
                    "name": l1_key,
                    "host": host,
                    "total": 0,
                    "structure_count": 0,
                    "detail_count": 0,
                    "crawled_count": 0,
                    "sample_url": url,
                    "title": title if is_struct else "",
                    "patterns": set(),
                    "children": {},
                }
                l1_map[l1_key] = node1

            node1["total"] += 1
            if is_struct:
                node1["structure_count"] += 1
                if not node1["title"] and title:
                    node1["title"] = title
            else:
                node1["detail_count"] += 1
            if is_crawled == 1:
                node1["crawled_count"] += 1
            if pattern:
                node1["patterns"].add(pattern)

            if l2:
                node2 = node1["children"].get(l2)
                if node2 is None:
                    node2 = {
                        "name": l2,
                        "total": 0,
                        "structure_count": 0,
                        "detail_count": 0,
                        "sample_url": url,
                        "title": title if is_struct else "",
                        "patterns": set(),
                        "children": {},
                    }
                    node1["children"][l2] = node2
                node2["total"] += 1
                if is_struct:
                    node2["structure_count"] += 1
                    if not node2["title"] and title:
                        node2["title"] = title
                else:
                    node2["detail_count"] += 1
                if pattern:
                    node2["patterns"].add(pattern)

                if l3:
                    node3 = node2["children"].get(l3)
                    if node3 is None:
                        node3 = {
                            "name": l3,
                            "total": 0,
                            "structure_count": 0,
                            "detail_count": 0,
                            "sample_url": url,
                            "title": title if is_struct else "",
                            "patterns": set(),
                        }
                        node2["children"][l3] = node3
                    node3["total"] += 1
                    if is_struct:
                        node3["structure_count"] += 1
                    else:
                        node3["detail_count"] += 1
                    if pattern:
                        node3["patterns"].add(pattern)

        def _pct(part: int) -> float:
            return round((part / total) * 100.0, 2) if total > 0 else 0.0

        tree_l1: list[dict[str, Any]] = []
        sorted_l1 = sorted(l1_map.values(), key=lambda x: (-x["total"], x["name"]))
        for n1 in sorted_l1[:max_l1]:
            children_l2: list[dict[str, Any]] = []
            sorted_l2 = sorted(n1["children"].values(), key=lambda x: (-x["total"], x["name"]))
            for n2 in sorted_l2[:max_l2]:
                children_l3: list[dict[str, Any]] = []
                sorted_l3 = sorted(n2["children"].values(), key=lambda x: (-x["total"], x["name"]))
                for n3 in sorted_l3[:max_l3]:
                    children_l3.append(
                        {
                            "name": n3["name"],
                            "total": n3["total"],
                            "structure_count": n3["structure_count"],
                            "detail_count": n3["detail_count"],
                            "pct": _pct(n3["total"]),
                            "sample_url": n3["sample_url"],
                            "title": n3["title"],
                            "patterns": sorted(n3["patterns"])[:4],
                        }
                    )
                children_l2.append(
                    {
                        "name": n2["name"],
                        "total": n2["total"],
                        "structure_count": n2["structure_count"],
                        "detail_count": n2["detail_count"],
                        "pct": _pct(n2["total"]),
                        "sample_url": n2["sample_url"],
                        "title": n2["title"],
                        "patterns": sorted(n2["patterns"])[:5],
                        "l3_total_count": len(n2["children"]),
                        "children": children_l3,
                    }
                )
            tree_l1.append(
                {
                    "name": n1["name"],
                    "host": n1["host"],
                    "total": n1["total"],
                    "structure_count": n1["structure_count"],
                    "detail_count": n1["detail_count"],
                    "crawled_count": n1["crawled_count"],
                    "pct": _pct(n1["total"]),
                    "sample_url": n1["sample_url"],
                    "title": n1["title"],
                    "patterns": sorted(n1["patterns"])[:6],
                    "l2_total_count": len(n1["children"]),
                    "children": children_l2,
                }
            )

        return {
            "total_urls": total,
            "l1_total_count": len(l1_map),
            "nodes": tree_l1,
        }

    def query_urls(
        self,
        page: int = 1,
        page_size: int = 50,
        search: str = "",
        phase: str = "",
        page_type: str = "",
        l1: str = "",
        l2: str = "",
        host: str = "",
        only_crawled: bool = False,
    ) -> dict[str, Any]:
        """Paginated and filterable query for the live bottom results table."""
        page = max(1, page)
        page_size = max(1, min(200, page_size))
        clauses: list[str] = []
        params: list[Any] = []

        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(url LIKE ? OR title LIKE ? OR url_pattern LIKE ?)")
            params.extend([like, like, like])
        if phase.strip():
            clauses.append("phase = ?")
            params.append(phase.strip())
        if page_type.strip():
            clauses.append("page_type = ?")
            params.append(page_type.strip())
        if l1.strip():
            clauses.append("l1 = ?")
            params.append(l1.strip())
        if l2.strip():
            clauses.append("l2 = ?")
            params.append(l2.strip())
        if host.strip():
            clauses.append("host = ?")
            params.append(host.strip())
        if only_crawled:
            clauses.append("is_crawled = 1")

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        offset = (page - 1) * page_size

        with self._lock:
            cur = self._conn.cursor()
            total = int(cur.execute(f"SELECT COUNT(*) FROM urls{where_sql};", params).fetchone()[0])
            rows = cur.execute(
                f"""
                SELECT url, host, path, depth, phase, page_type,
                       l1, l2, l3, url_pattern, title, anchor_text,
                       parent_url, http_status, outlinks_count, sources,
                       is_crawled, error_msg, first_seen_at, crawled_at
                FROM urls{where_sql}
                ORDER BY CASE WHEN phase = 'structure' THEN 0 ELSE 1 END,
                         depth ASC, rowid DESC
                LIMIT ? OFFSET ?;
                """,
                params + [page_size, offset],
            ).fetchall()

        items = [
            {
                "url": r[0],
                "host": r[1],
                "path": r[2],
                "depth": r[3],
                "phase": r[4],
                "page_type": r[5],
                "l1": r[6],
                "l2": r[7],
                "l3": r[8],
                "url_pattern": r[9],
                "title": r[10] or r[11],
                "anchor_text": r[11],
                "parent_url": r[12],
                "http_status": r[13],
                "outlinks_count": r[14],
                "sources": r[15],
                "is_crawled": r[16],
                "error_msg": r[17],
                "first_seen_at": r[18],
                "crawled_at": r[19],
            }
            for r in rows
        ]
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": items,
        }

    def fetch_all_rows(self, host_filter: str | None = None) -> list[dict[str, Any]]:
        """Read all stored URLs (optionally filtered to a single host) for export."""
        with self._lock:
            if host_filter:
                rows = self._conn.execute(
                    """
                    SELECT url, host, path, depth, phase, page_type,
                           l1, l2, l3, url_pattern, title, anchor_text,
                           parent_url, http_status, content_type, outlinks_count,
                           lastmod, sources, extra_json, is_crawled, error_msg,
                           first_seen_at, crawled_at
                    FROM urls
                    WHERE host = ?
                    ORDER BY CASE WHEN phase = 'structure' THEN 0 ELSE 1 END,
                             l1 ASC, l2 ASC, l3 ASC, depth ASC, url ASC;
                    """,
                    (host_filter,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT url, host, path, depth, phase, page_type,
                           l1, l2, l3, url_pattern, title, anchor_text,
                           parent_url, http_status, content_type, outlinks_count,
                           lastmod, sources, extra_json, is_crawled, error_msg,
                           first_seen_at, crawled_at
                    FROM urls
                    ORDER BY CASE WHEN phase = 'structure' THEN 0 ELSE 1 END,
                             host ASC, l1 ASC, l2 ASC, l3 ASC, depth ASC, url ASC;
                    """
                ).fetchall()

        keys = [
            "url", "host", "path", "depth", "phase", "page_type",
            "l1", "l2", "l3", "url_pattern", "title", "anchor_text",
            "parent_url", "http_status", "content_type", "outlinks_count",
            "lastmod", "sources", "extra_json", "is_crawled", "error_msg",
            "first_seen_at", "crawled_at",
        ]
        return [dict(zip(keys, r)) for r in rows]

    def list_hosts(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT host FROM urls WHERE host != '' ORDER BY host ASC;"
            ).fetchall()
        return [r[0] for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
