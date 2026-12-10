"""Thread-safe SQLite storage with URL deduplication, resume queue, read-only history inspection, and SQL tree aggregation."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

from .models import merge_sources, utc_now_iso
from .scope import ScopePolicy

_PROTECTED_PAGE_TYPES = ("home", "forum", "gallery", "subforum", "topic")
_CHUNK_SIZE = 400


class SiteUrlStore:
    """SQLite database per task supporting crash/pause-safe resume, read-only inspection, and fast live queries."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self.read_only = read_only
        self._lock = threading.Lock()
        self._closed = False
        self._stats_dirty = True
        self._stats_cache: dict[str, Any] | None = None

        if read_only:
            self._conn = sqlite3.connect(
                db_path.resolve().as_uri() + "?mode=ro",
                uri=True,
                check_same_thread=False,
                timeout=15.0,
            )
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._url_columns = self._inspect_columns("urls")
            self._queue_columns = self._inspect_columns("crawl_queue")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=15.0)
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._init_schema()
            self._url_columns = self._inspect_columns("urls")
            self._queue_columns = self._inspect_columns("crawl_queue")

    def _inspect_columns(self, table: str) -> set[str]:
        try:
            rows = self._conn.execute(f"PRAGMA table_info({table});").fetchall()
            return {str(r[1]) for r in rows}
        except sqlite3.OperationalError:
            return set()

    def _mark_dirty(self) -> None:
        self._stats_dirty = True
        self._stats_cache = None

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
                    canonical_url  TEXT DEFAULT '',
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
                CREATE INDEX IF NOT EXISTS idx_urls_l1_l2_l3 ON urls(l1, l2, l3);
                CREATE INDEX IF NOT EXISTS idx_urls_crawled ON urls(is_crawled);
                CREATE INDEX IF NOT EXISTS idx_urls_pattern ON urls(url_pattern);

                CREATE TABLE IF NOT EXISTS crawl_queue (
                    url         TEXT PRIMARY KEY,
                    depth       INTEGER NOT NULL,
                    priority    INTEGER NOT NULL,
                    phase       TEXT NOT NULL,
                    parent_url  TEXT DEFAULT '',
                    anchor_text TEXT DEFAULT '',
                    url_pattern TEXT DEFAULT '',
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
            # Smooth migration for older databases
            url_cols = self._inspect_columns("urls")
            if "canonical_url" not in url_cols:
                self._conn.execute("ALTER TABLE urls ADD COLUMN canonical_url TEXT DEFAULT '';")
            queue_cols = self._inspect_columns("crawl_queue")
            if "url_pattern" not in queue_cols:
                self._conn.execute("ALTER TABLE crawl_queue ADD COLUMN url_pattern TEXT DEFAULT '';")
            self._conn.commit()
            self._mark_dirty()

    def import_legacy_subpath(self, root: Path, policy: ScopePolicy) -> int:
        """Copy only this scope's URLs and queue from one consistent read-only snapshot."""
        legacy = root / policy.domain_dir_name
        source_db = legacy / "site_urls.db"
        if (
            policy.scope != "subpath"
            or legacy.is_symlink()
            or source_db.is_symlink()
            or not source_db.is_file()
            or source_db.resolve() == self.db_path.resolve()
        ):
            return 0
        with self._lock, closing(sqlite3.connect(source_db.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            src.create_function("in_scope", 1, policy.allows)
            src.execute("BEGIN")
            with self._conn:
                for table in ("urls", "crawl_queue"):
                    columns = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
                    names = ", ".join(
                        r[1] for r in self._conn.execute(f"PRAGMA table_info({table})") if r[1] in columns
                    )
                    rows = src.execute(f"SELECT {names} FROM {table} WHERE in_scope(url)")
                    placeholders = ", ".join("?" for _ in rows.description)
                    self._conn.executemany(f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({placeholders})", rows)
                self._conn.execute("UPDATE crawl_queue SET status = 'pending' WHERE status = 'in_progress'")
            self._mark_dirty()
            return int(self._conn.execute("SELECT COUNT(*) FROM urls").fetchone()[0])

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
            self._mark_dirty()

    def reset_in_progress_to_pending(self) -> int:
        """Recover any in_progress queue items after pause/interruption."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE crawl_queue SET status = 'pending', updated_at = ? WHERE status = 'in_progress';",
                (utc_now_iso(),),
            )
            self._conn.commit()
            self._mark_dirty()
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
            # 1. Recover interrupted in_progress tasks & previously pattern-capped items
            recovered = int(
                cur.execute(
                    "UPDATE crawl_queue SET status = 'pending', updated_at = ? "
                    "WHERE status IN ('in_progress', 'skipped_pattern_limit');",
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
            # Repair legacy adapter rows that marked API-only discoveries as crawled without an HTTP fetch.
            cur.execute(
                """UPDATE urls SET is_crawled = 0 WHERE is_crawled = 1 AND http_status = 0
                   AND crawled_at = '' AND instr(sources, 'adapter:') > 0"""
            )
            # 4. Re-queue seed URLs & shallow structure pages (depth <= 1) so newly published links are discovered.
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
            self._mark_dirty()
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
            try:
                row = self._conn.execute(
                    "SELECT value FROM crawl_meta WHERE key = ?;", (key,)
                ).fetchone()
            except sqlite3.OperationalError:
                return default
        if not row:
            return default
        raw = row[0]
        try:
            return json.loads(raw)
        except Exception:
            return raw

    def get_all_meta(self) -> dict[str, Any]:
        with self._lock:
            try:
                rows = self._conn.execute("SELECT key, value FROM crawl_meta;").fetchall()
            except sqlite3.OperationalError:
                return {}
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

    def count_crawled_details_by_pattern(self) -> dict[str, int]:
        """Count already-crawled detail pages grouped by generalized url_pattern."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT url_pattern, COUNT(*)
                FROM urls
                WHERE phase != 'structure' AND is_crawled = 1 AND url_pattern != ''
                GROUP BY url_pattern;
                """
            ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def upsert_urls(self, rows: list[dict[str, Any]], max_urls: int = 0) -> int:
        """Batch-insert or enrich discovered URLs with source merging and structure promotion."""
        if not rows:
            return 0
        now = utc_now_iso()
        protected_sql = ", ".join(f"'{t}'" for t in _PROTECTED_PAGE_TYPES)
        with self._lock:
            cur = self._conn.cursor()
            existing_map: dict[str, tuple[str, str, int, int]] = {}
            unique_urls = list(dict.fromkeys(r["url"] for r in rows))
            for i in range(0, len(unique_urls), _CHUNK_SIZE):
                chunk = unique_urls[i : i + _CHUNK_SIZE]
                ph = ",".join("?" for _ in chunk)
                for row in cur.execute(
                    f"SELECT url, sources, phase, depth, is_crawled FROM urls WHERE url IN ({ph});",
                    chunk,
                ).fetchall():
                    existing_map[str(row[0])] = (str(row[1] or ""), str(row[2] or "detail"), int(row[3] or 0), int(row[4] or 0))

            remaining = max_urls - int(cur.execute("SELECT COUNT(*) FROM urls").fetchone()[0]) if max_urls else None
            count = 0
            params_batch: list[tuple[Any, ...]] = []
            for r in rows:
                url = r["url"]
                existing = existing_map.get(url)
                if existing is None and remaining is not None:
                    if remaining <= 0:
                        continue
                    remaining -= 1
                merged_src = merge_sources(existing[0] if existing else "", r.get("source", ""))

                incoming_phase = r.get("phase") or "detail"
                if existing is not None:
                    final_phase = "structure" if (existing[1] == "structure" or incoming_phase == "structure") else incoming_phase
                    final_depth = min(existing[2], int(r.get("depth", existing[2])))
                else:
                    final_phase = incoming_phase
                    final_depth = int(r.get("depth", 0))

                # Keep in-batch state coherent when the same URL appears multiple times in rows
                existing_map[url] = (merged_src, final_phase, final_depth, int(r.get("is_crawled") or (existing[3] if existing else 0)))

                extra_raw = r.get("extra_json", "")
                if isinstance(extra_raw, dict):
                    extra_raw = json.dumps(extra_raw, ensure_ascii=False)

                params_batch.append(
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
                        str(r.get("canonical_url") or ""),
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
                    )
                )
                count += 1

            if params_batch:
                cur.executemany(
                    f"""
                    INSERT INTO urls (
                        url, host, path, depth, phase, page_type,
                        l1, l2, l3, url_pattern, title, anchor_text,
                        parent_url, canonical_url, http_status, content_type, outlinks_count,
                        lastmod, sources, extra_json, is_crawled, error_msg,
                        first_seen_at, crawled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url) DO UPDATE SET
                        depth = ?,
                        phase = ?,
                        page_type = CASE
                            WHEN urls.page_type IN ({protected_sql}) THEN urls.page_type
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
                        canonical_url = CASE WHEN excluded.canonical_url != '' THEN excluded.canonical_url ELSE urls.canonical_url END,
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
                    params_batch,
                )
            self._conn.commit()
            self._mark_dirty()
            return count

    def enqueue_many(self, items: list[dict[str, Any]]) -> int:
        """Batch-add URLs to persistent crawl queue; promotes pending items to structure if higher priority."""
        if not items:
            return 0
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing_map: dict[str, tuple[str, str, int, int, str]] = {}
            unique_urls = list(dict.fromkeys(it["url"] for it in items))
            for i in range(0, len(unique_urls), _CHUNK_SIZE):
                chunk = unique_urls[i : i + _CHUNK_SIZE]
                ph = ",".join("?" for _ in chunk)
                for row in cur.execute(
                    f"SELECT url, status, phase, priority, depth, url_pattern FROM crawl_queue WHERE url IN ({ph});",
                    chunk,
                ).fetchall():
                    existing_map[str(row[0])] = (
                        str(row[1]),
                        str(row[2]),
                        int(row[3]),
                        int(row[4]),
                        str(row[5] or ""),
                    )

            added = 0
            to_insert: list[tuple[Any, ...]] = []
            to_update: list[tuple[Any, ...]] = []

            for it in items:
                url = it["url"]
                depth = int(it.get("depth", 0))
                priority = int(it.get("priority", 50))
                phase = str(it.get("phase", "detail"))
                parent_url = str(it.get("parent_url", ""))
                anchor_text = str(it.get("anchor_text", ""))
                url_pattern = str(it.get("url_pattern", ""))

                existing = existing_map.get(url)
                if existing is None:
                    to_insert.append((url, depth, priority, phase, parent_url, anchor_text, url_pattern, now))
                    existing_map[url] = ("pending", phase, priority, depth, url_pattern)
                    added += 1
                elif existing[0] == "pending":
                    new_phase = "structure" if (existing[1] == "structure" or phase == "structure") else phase
                    new_prio = min(existing[2], priority)
                    new_depth = min(existing[3], depth)
                    new_pat = existing[4] or url_pattern
                    if (new_phase, new_prio, new_depth, new_pat) != (existing[1], existing[2], existing[3], existing[4]):
                        to_update.append((new_phase, new_prio, new_depth, new_pat, now, url))
                        existing_map[url] = ("pending", new_phase, new_prio, new_depth, new_pat)

            if to_insert:
                cur.executemany(
                    """
                    INSERT OR IGNORE INTO crawl_queue
                        (url, depth, priority, phase, parent_url, anchor_text, url_pattern, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?);
                    """,
                    to_insert,
                )
            if to_update:
                cur.executemany(
                    """
                    UPDATE crawl_queue
                    SET phase = ?, priority = ?, depth = ?, url_pattern = ?, updated_at = ?
                    WHERE url = ? AND status = 'pending';
                    """,
                    to_update,
                )
            self._conn.commit()
            self._mark_dirty()
            return added

    def pop_next_batch(self, phase: str | None, batch_size: int = 1) -> list[dict[str, Any]]:
        """Atomically claim next pending URL(s) from the persistent queue."""
        now = utc_now_iso()
        has_pat = "url_pattern" in self._queue_columns
        pat_col = "url_pattern" if has_pat else "''"
        with self._lock:
            cur = self._conn.cursor()
            if phase:
                rows = cur.execute(
                    f"""
                    SELECT url, depth, priority, phase, parent_url, anchor_text, {pat_col}
                    FROM crawl_queue
                    WHERE status = 'pending' AND phase = ?
                    ORDER BY priority ASC, depth ASC, rowid ASC
                    LIMIT ?;
                    """,
                    (phase, batch_size),
                ).fetchall()
            else:
                rows = cur.execute(
                    f"""
                    SELECT url, depth, priority, phase, parent_url, anchor_text, {pat_col}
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
            self._mark_dirty()
            return [
                {
                    "url": r[0],
                    "depth": int(r[1]),
                    "priority": int(r[2]),
                    "phase": r[3],
                    "parent_url": r[4],
                    "anchor_text": r[5],
                    "url_pattern": str(r[6] or ""),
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
            self._mark_dirty()

    def get_stats(self) -> dict[str, Any]:
        """Compute live crawl counters using compact SQL aggregations with write-invalidated caching."""
        with self._lock:
            if not self._stats_dirty and self._stats_cache is not None:
                return {
                    **self._stats_cache,
                    "by_page_type": dict(self._stats_cache["by_page_type"]),
                    "by_host": dict(self._stats_cache["by_host"]),
                }
            cur = self._conn.cursor()
            url_row = cur.execute(
                """
                SELECT
                    COUNT(*),
                    COALESCE(SUM(CASE WHEN is_crawled = 1 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN is_crawled = -1 THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN phase = 'structure' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN instr(sources, 'sitemap') > 0 THEN 1 ELSE 0 END), 0)
                FROM urls;
                """
            ).fetchone()
            total_urls = int(url_row[0] or 0)
            crawled_ok = int(url_row[1] or 0)
            failed_pages = int(url_row[2] or 0)
            structure_urls = int(url_row[3] or 0)
            sitemap_urls = int(url_row[4] or 0)
            detail_urls = max(0, total_urls - structure_urls)

            q_row = cur.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'pending' AND phase = 'structure' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status = 'pending' AND phase != 'structure' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN status = 'skipped_pattern_limit' THEN 1 ELSE 0 END), 0)
                FROM crawl_queue;
                """
            ).fetchone()
            pending_structure = int(q_row[0] or 0)
            pending_detail = int(q_row[1] or 0)
            skipped_pattern_limit = int(q_row[2] or 0)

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

            result = {
                "discovered_urls": total_urls,
                "crawled_pages": crawled_ok,
                "failed_pages": failed_pages,
                "structure_urls": structure_urls,
                "detail_urls": detail_urls,
                "sitemap_urls": sitemap_urls,
                "pending_structure": pending_structure,
                "pending_detail": pending_detail,
                "skipped_by_pattern_limit": skipped_pattern_limit,
                "l1_count": l1_count,
                "l2_count": l2_count,
                "l3_count": l3_count,
                "host_count": len(by_host),
                "by_page_type": by_type,
                "by_host": by_host,
            }
            self._stats_cache = result
            self._stats_dirty = False
            return {
                **result,
                "by_page_type": dict(by_type),
                "by_host": dict(by_host),
            }

    def get_structure_tree(self, max_l1: int = 80, max_l2: int = 40, max_l3: int = 30) -> dict[str, Any]:
        """Build hierarchical L1 -> L2 -> L3 tree using SQL-side GROUP BY instead of loading all rows."""
        with self._lock:
            cur = self._conn.cursor()
            agg_rows = cur.execute(
                """
                SELECT
                    CASE WHEN l1 = '' THEN '首页' ELSE l1 END AS l1_key,
                    l2,
                    l3,
                    COUNT(*) AS total_cnt,
                    SUM(CASE WHEN phase = 'structure' THEN 1 ELSE 0 END) AS struct_cnt,
                    SUM(CASE WHEN is_crawled = 1 THEN 1 ELSE 0 END) AS crawled_cnt,
                    MIN(host) AS sample_host,
                    MIN(CASE WHEN phase = 'structure' THEN url ELSE NULL END) AS struct_url,
                    MIN(url) AS any_url,
                    MIN(CASE WHEN phase = 'structure' AND title != '' THEN title ELSE NULL END) AS struct_title
                FROM urls
                GROUP BY l1_key, l2, l3;
                """
            ).fetchall()

            pattern_rows = cur.execute(
                """
                SELECT
                    CASE WHEN l1 = '' THEN '首页' ELSE l1 END AS l1_key,
                    l2,
                    l3,
                    url_pattern
                FROM urls
                WHERE url_pattern != ''
                GROUP BY l1_key, l2, l3, url_pattern;
                """
            ).fetchall()

        total = 0
        l1_map: dict[str, dict[str, Any]] = {}

        for l1_key, l2, l3, cnt, struct_cnt, crawled_cnt, host, struct_url, any_url, struct_title in agg_rows:
            cnt = int(cnt or 0)
            struct_cnt = int(struct_cnt or 0)
            detail_cnt = max(0, cnt - struct_cnt)
            crawled_cnt = int(crawled_cnt or 0)
            sample_url = struct_url or any_url or ""
            title = struct_title or ""
            total += cnt

            node1 = l1_map.get(l1_key)
            if node1 is None:
                node1 = {
                    "name": l1_key,
                    "host": host or "",
                    "total": 0,
                    "structure_count": 0,
                    "detail_count": 0,
                    "crawled_count": 0,
                    "sample_url": sample_url,
                    "has_struct_url": bool(struct_url),
                    "title": title,
                    "patterns": set(),
                    "children": {},
                }
                l1_map[l1_key] = node1

            node1["total"] += cnt
            node1["structure_count"] += struct_cnt
            node1["detail_count"] += detail_cnt
            node1["crawled_count"] += crawled_cnt
            if struct_url and not node1["has_struct_url"]:
                node1["sample_url"] = struct_url
                node1["has_struct_url"] = True
            if not node1["title"] and title:
                node1["title"] = title

            if l2:
                node2 = node1["children"].get(l2)
                if node2 is None:
                    node2 = {
                        "name": l2,
                        "total": 0,
                        "structure_count": 0,
                        "detail_count": 0,
                        "sample_url": sample_url,
                        "has_struct_url": bool(struct_url),
                        "title": title,
                        "patterns": set(),
                        "children": {},
                    }
                    node1["children"][l2] = node2
                node2["total"] += cnt
                node2["structure_count"] += struct_cnt
                node2["detail_count"] += detail_cnt
                if struct_url and not node2["has_struct_url"]:
                    node2["sample_url"] = struct_url
                    node2["has_struct_url"] = True
                if not node2["title"] and title:
                    node2["title"] = title

                if l3:
                    node3 = node2["children"].get(l3)
                    if node3 is None:
                        node3 = {
                            "name": l3,
                            "total": 0,
                            "structure_count": 0,
                            "detail_count": 0,
                            "sample_url": sample_url,
                            "title": title,
                            "patterns": set(),
                        }
                        node2["children"][l3] = node3
                    node3["total"] += cnt
                    node3["structure_count"] += struct_cnt
                    node3["detail_count"] += detail_cnt

        for l1_key, l2, l3, pat in pattern_rows:
            node1 = l1_map.get(l1_key)
            if node1 is None:
                continue
            if len(node1["patterns"]) < 12:
                node1["patterns"].add(pat)
            if l2 and l2 in node1["children"]:
                node2 = node1["children"][l2]
                if len(node2["patterns"]) < 10:
                    node2["patterns"].add(pat)
                if l3 and l3 in node2["children"]:
                    node3 = node2["children"][l3]
                    if len(node3["patterns"]) < 8:
                        node3["patterns"].add(pat)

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
        l3: str = "",
        host: str = "",
        only_crawled: bool = False,
        crawl_state: str = "",
    ) -> dict[str, Any]:
        """Paginated and filterable query for the live bottom results table."""
        page = max(1, page)
        page_size = max(1, min(200, page_size))
        clauses: list[str] = []
        params: list[Any] = []

        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(url LIKE ? OR title LIKE ? OR url_pattern LIKE ? OR error_msg LIKE ?)")
            params.extend([like, like, like, like])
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
        if l3.strip():
            clauses.append("l3 = ?")
            params.append(l3.strip())
        if host.strip():
            clauses.append("host = ?")
            params.append(host.strip())
        state_val = crawl_state.strip().lower()
        if only_crawled or state_val == "crawled":
            clauses.append("is_crawled = 1")
        elif state_val == "failed":
            clauses.append("(is_crawled = -1 OR http_status >= 400)")
        elif state_val == "pending":
            clauses.append("is_crawled = 0")

        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        offset = (page - 1) * page_size
        canon_col = "canonical_url" if "canonical_url" in self._url_columns else "''"

        with self._lock:
            cur = self._conn.cursor()
            total = int(cur.execute(f"SELECT COUNT(*) FROM urls{where_sql};", params).fetchone()[0])
            rows = cur.execute(
                f"""
                SELECT url, host, path, depth, phase, page_type,
                       l1, l2, l3, url_pattern, title, anchor_text,
                       parent_url, {canon_col}, http_status, outlinks_count, sources,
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
                "canonical_url": r[13],
                "http_status": r[14],
                "outlinks_count": r[15],
                "sources": r[16],
                "is_crawled": r[17],
                "error_msg": r[18],
                "first_seen_at": r[19],
                "crawled_at": r[20],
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
        canon_col = "canonical_url" if "canonical_url" in self._url_columns else "''"
        with self._lock:
            if host_filter:
                rows = self._conn.execute(
                    f"""
                    SELECT url, host, path, depth, phase, page_type,
                           l1, l2, l3, url_pattern, title, anchor_text,
                           parent_url, {canon_col}, http_status, content_type, outlinks_count,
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
                    f"""
                    SELECT url, host, path, depth, phase, page_type,
                           l1, l2, l3, url_pattern, title, anchor_text,
                           parent_url, {canon_col}, http_status, content_type, outlinks_count,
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
            "parent_url", "canonical_url", "http_status", "content_type", "outlinks_count",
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
            if self._closed:
                return
            self._closed = True
            self._conn.close()
