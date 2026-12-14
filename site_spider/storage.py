"""Thread-safe SQLite storage with URL deduplication, resume queue, read-only history inspection, and SQL tree aggregation."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from .models import merge_sources, utc_now_iso
from .scope import ScopePolicy, is_pagination_url

_PROTECTED_PAGE_TYPES = ("home", "forum", "gallery", "subforum", "topic")
_CHUNK_SIZE = 400
_BASE_FIELDS = (
    "url", "host", "path", "depth", "phase", "page_type", "l1", "l2", "l3", "url_pattern",
    "title", "anchor_text", "parent_url", "http_status", "content_type", "outlinks_count",
    "lastmod", "sources", "extra_json", "is_crawled", "error_msg", "first_seen_at", "crawled_at",
)
# One set of defaults for migration, new writes, and read-only views of old databases.
_ADDED_FIELDS = {
    "canonical_url": "", "original_status": 0, "final_url": "", "redirect_chain": "[]",
    "js_status": "", "js_error": "", "rendered_title": "", "rendered_canonical": "",
    "rendered_h1": "", "rendered_body_length": 0, "content_hash": "", "skip_reason": "",
    "is_pagination": 0,
}
_FIELDS = (*_BASE_FIELDS, *_ADDED_FIELDS)
_FETCH_FIELDS = (
    "http_status", "content_type", "outlinks_count", "error_msg", "crawled_at",
    *(key for key in _ADDED_FIELDS if key not in ("skip_reason", "is_pagination")),
)
_JS_INCOMPLETE = "('failed', 'warning', 'skipped')"
_SKIP_REASONS = {
    "skipped": "robots", "skipped_pattern_limit": "pattern_limit",
    "skipped_depth": "depth_limit", "skipped_mode": "mode",
}
_REQUESTED = "(u.http_status != 0 OR u.crawled_at != '' OR u.is_crawled = -1)"
_UNQUEUED = f"NOT {_REQUESTED} AND (q.status IS NULL OR q.status IN ('skipped_depth', 'skipped_mode'))"
_SAMPLEABLE = "u.phase = 'detail' AND u.page_type IN ('detail', 'topic', 'other')"


def _merge_extra_json(old: str, new: str, fetched: int) -> str:
    """Preserve adapter metadata independently of the most recent page's SEO data."""
    if not new and (not fetched or not old):
        return old
    try:
        previous = json.loads(old or "{}")
        incoming = json.loads(new or "{}")
    except (TypeError, ValueError):
        return new or old
    if not isinstance(previous, dict) or not isinstance(incoming, dict):
        return new or old
    if fetched:
        previous.pop("seo", None)
    else:
        incoming.pop("seo", None)
    previous.update(incoming)
    return json.dumps(previous, ensure_ascii=False) if previous else ""


def _upsert_statement() -> str:
    latest = []
    for key in ("l1", "l2", "l3"):
        # Forum names describe the actual category. Keep each adapter level
        # independently, falling back to a URL segment when the API omitted it.
        latest.append(f"""{key} = CASE
            WHEN excluded.{key} = '' THEN urls.{key}
            WHEN urls.{key} = '' OR instr(excluded.sources, 'adapter:') > 0 THEN excluded.{key}
            WHEN instr(urls.sources, 'adapter:') > 0 THEN urls.{key}
            ELSE excluded.{key} END""")
    for key in _FETCH_FIELDS:
        replace = "excluded.is_crawled != 0"
        if key.startswith(("js_", "rendered_")):
            # A static-only retry does not resolve an earlier JS error.
            replace += f" AND (excluded.js_status NOT IN ('', 'off', 'not_needed') OR urls.js_status NOT IN {_JS_INCOMPLETE})"
        latest.append(f"{key} = CASE WHEN {replace} THEN excluded.{key} ELSE urls.{key} END")
    return f"""
        INSERT INTO urls ({", ".join(_FIELDS)}) VALUES ({", ".join("?" for _ in _FIELDS)})
        ON CONFLICT(url) DO UPDATE SET
            depth = CASE WHEN ? THEN MIN(urls.depth, excluded.depth) ELSE urls.depth END,
            phase = CASE WHEN urls.phase = 'structure' THEN urls.phase ELSE excluded.phase END,
            page_type = CASE
                WHEN urls.page_type IN {_PROTECTED_PAGE_TYPES} OR excluded.page_type = 'other'
                     OR (urls.is_crawled = 1 AND excluded.is_crawled = 0
                         AND excluded.page_type NOT IN {_PROTECTED_PAGE_TYPES}) THEN urls.page_type
                ELSE excluded.page_type END,
            url_pattern = COALESCE(NULLIF(excluded.url_pattern, ''), urls.url_pattern),
            title = CASE WHEN excluded.is_crawled != 0 OR (urls.is_crawled = 0 AND excluded.title != '')
                         THEN excluded.title ELSE urls.title END,
            anchor_text = COALESCE(NULLIF(urls.anchor_text, ''), excluded.anchor_text),
            parent_url = COALESCE(NULLIF(urls.parent_url, ''), excluded.parent_url),
            lastmod = COALESCE(NULLIF(excluded.lastmod, ''), urls.lastmod),
            sources = merge_sources(urls.sources, excluded.sources),
            extra_json = merge_extra_json(urls.extra_json, excluded.extra_json, excluded.is_crawled),
            is_crawled = COALESCE(NULLIF(excluded.is_crawled, 0), urls.is_crawled),
            is_pagination = MAX(urls.is_pagination, excluded.is_pagination),
            skip_reason = CASE WHEN excluded.is_crawled != 0 THEN excluded.skip_reason ELSE urls.skip_reason END,
            {", ".join(latest)}
    """


_UPSERT_SQL = _upsert_statement()


class SiteUrlStore:
    """SQLite database per task supporting crash/pause-safe resume, read-only inspection, and fast live queries."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self.read_only = read_only
        self._lock = threading.Lock()
        self._closed = False
        self._stats_dirty = True
        self._stats_cache: dict[str, Any] | None = None
        self._retry_js = False
        self._retry_js_details = True
        self._rerender_all = False
        self._resume_limits: tuple[int, int, bool] | None = None

        if read_only:
            self._conn = sqlite3.connect(
                db_path.resolve().as_uri() + "?mode=ro",
                uri=True,
                check_same_thread=False,
                timeout=15.0,
            )
            self._conn.execute("PRAGMA busy_timeout=15000;")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=15.0)
            self._conn.execute("PRAGMA busy_timeout=15000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.create_function("is_pagination_url", 1, is_pagination_url, deterministic=True)
        self._conn.create_function("merge_sources", 2, merge_sources, deterministic=True)
        self._conn.create_function("merge_extra_json", 3, _merge_extra_json, deterministic=True)
        if not read_only:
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
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                url_cols = self._inspect_columns("urls")
                for key, default in _ADDED_FIELDS.items():
                    if key not in url_cols:
                        typ = "INTEGER" if isinstance(default, int) else "TEXT"
                        self._conn.execute(f"ALTER TABLE urls ADD COLUMN {key} {typ} DEFAULT {default!r}")
                if "is_pagination" not in url_cols:
                    self._conn.execute("UPDATE urls SET is_pagination = is_pagination_url(url)")
                queue_cols = self._inspect_columns("crawl_queue")
                if "url_pattern" not in queue_cols:
                    self._conn.execute("ALTER TABLE crawl_queue ADD COLUMN url_pattern TEXT DEFAULT '';")
                if "refresh" not in queue_cols:
                    self._conn.execute("ALTER TABLE crawl_queue ADD COLUMN refresh INTEGER NOT NULL DEFAULT 0")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_queue_work ON crawl_queue(status, refresh, priority, depth)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_queue_phase_work ON crawl_queue(status, phase, refresh, priority, depth)"
                )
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
                    if table == "urls" and "is_pagination" not in columns:
                        self._conn.execute("UPDATE urls SET is_pagination = 1 WHERE is_pagination_url(url)")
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

    def _js_retry_condition(self, prefix: str = "") -> str:
        """Use the same eligibility rule for queue recovery, priority and claims."""
        if not self._retry_js:
            return "0"
        conditions = [f"{prefix}js_status IN {_JS_INCOMPLETE}"]
        if self._rerender_all:
            conditions.append(
                f"({prefix}is_crawled = 1 AND {prefix}content_type LIKE '%html%'"
                f" AND {prefix}js_status IN ('', 'off', 'not_needed'))"
            )
        expression = "(" + " OR ".join(conditions) + ")"
        if not self._retry_js_details:
            expression += f" AND {prefix}phase = 'structure'"
            if self._resume_limits:
                expression += f" AND {prefix}depth <= {int(self._resume_limits[1])}"
        return f"({expression})"

    def prepare_supplement(
        self,
        seed_urls: list[str],
        retry_failed: bool = True,
        refresh_structure: bool = True,
        max_depth: int = 5,
        retry_js: bool = True,
        include_details: bool = True,
        structure_max_depth: int = 2,
        retry_js_details: bool = True,
        rerender_all: bool = False,
    ) -> dict[str, int]:
        """Recover unfinished work before scheduling low-priority, already visited entry pages."""
        now = utc_now_iso()
        with self._lock, self._conn:
            self._retry_js = retry_js
            self._retry_js_details = retry_js_details
            self._rerender_all = rerender_all
            self._resume_limits = max_depth, structure_max_depth, include_details
            retry_render = self._js_retry_condition()
            cur = self._conn.cursor()
            cleared = cur.execute("DELETE FROM completed_tasks WHERE task_key LIKE 'sitemap:%'").rowcount
            # Older adapters sometimes counted API-only URLs as visited.
            cur.execute(
                """UPDATE urls SET is_crawled = 0 WHERE is_crawled = 1 AND http_status = 0
                   AND crawled_at = '' AND instr(sources, 'adapter:') > 0"""
            )
            recovered = cur.execute(
                """UPDATE crawl_queue SET status = 'pending', updated_at = ?
                   WHERE status = 'in_progress'""", (now,)
            ).rowcount
            # Reconsider samples, robots exclusions and previous limits under this run's policy.
            cur.execute(
                """UPDATE crawl_queue SET status = 'pending', updated_at = ?
                   WHERE status IN ('skipped_pattern_limit', 'skipped', 'skipped_depth', 'skipped_mode')
                      OR (status = 'done' AND url IN (SELECT url FROM urls WHERE is_crawled = 0))""",
                (now,),
            )
            retried = 0
            if retry_failed:
                retried = cur.execute(
                    """UPDATE crawl_queue SET status = 'pending', updated_at = ?
                       WHERE status = 'failed' OR (status = 'done' AND url IN (
                           SELECT url FROM urls WHERE is_crawled = -1 AND (http_status IN (408, 425, 429) OR http_status >= 500)
                       ))""", (now,)
                ).rowcount

            # Backfill discoveries that never reached the queue, including interrupted writes.
            backfilled = cur.execute(
                f"""INSERT OR IGNORE INTO crawl_queue
                        (url, depth, priority, phase, parent_url, anchor_text, url_pattern, status, updated_at)
                    SELECT url, depth,
                           CASE WHEN phase = 'structure' THEN 20
                                WHEN page_type = 'list' OR is_pagination THEN 45 ELSE 60 END,
                           phase, parent_url, anchor_text, url_pattern, 'pending', ?
                    FROM urls WHERE is_crawled = 0
                        OR (? AND is_crawled = -1 AND (http_status IN (0, 408, 425, 429) OR http_status >= 500))
                        OR {retry_render}""",
                (now, retry_failed),
            ).rowcount
            js_retries = 0
            if retry_js:
                js_retries = cur.execute(
                    f"""UPDATE crawl_queue SET status = 'pending', updated_at = ?
                        WHERE status = 'done' AND url IN (
                            SELECT url FROM urls WHERE {retry_render}
                        )""", (now,)
                ).rowcount
            refreshed = 0
            if refresh_structure:
                refreshed = cur.execute(
                    """UPDATE crawl_queue SET status = 'pending', updated_at = ?
                       WHERE phase = 'structure' AND depth <= 1 AND status = 'done'
                       AND url IN (SELECT url FROM urls WHERE is_crawled = 1)""", (now,)
                ).rowcount
            cur.executemany(
                """UPDATE crawl_queue SET status = 'pending', phase = 'structure', priority = 0,
                       depth = 0, updated_at = ? WHERE url = ?""", [(now, seed) for seed in seed_urls]
            )
            # Restore structural entry points if a later run raises the structure depth.
            cur.execute(
                """UPDATE crawl_queue SET phase = 'detail', priority = 30
                   WHERE status = 'pending' AND depth > 0
                   AND url IN (SELECT url FROM urls WHERE is_pagination = 1)"""
            )
            cur.execute(
                """UPDATE urls SET page_type = 'list', phase = 'detail'
                   WHERE is_pagination = 1 AND depth > 0 AND (phase != 'detail' OR page_type != 'list')"""
            )
            cur.execute(
                """UPDATE crawl_queue SET phase = 'structure', priority = 20
                   WHERE status = 'pending' AND phase = 'detail' AND depth <= ? AND url IN (
                       SELECT url FROM urls WHERE page_type IN ('section', 'home', 'static', 'list', 'forum', 'gallery', 'subforum')
                       AND is_pagination = 0
                   )""", (min(structure_max_depth, max_depth),)
            )
            cur.execute(
                """UPDATE urls SET phase = 'structure' WHERE phase != 'structure' AND url IN (
                       SELECT url FROM crawl_queue WHERE status = 'pending' AND phase = 'structure'
                   )"""
            )
            # The structure limit bounds stage one only. Deeper sections can still
            # be fetched in stage two, without being sampled as detail pages.
            if include_details:
                cur.execute(
                    """UPDATE crawl_queue SET phase = 'detail', priority = 45
                       WHERE status = 'pending' AND phase = 'structure' AND depth > ? AND depth <= ?""",
                    (structure_max_depth, max_depth),
                )
                cur.execute(
                    """UPDATE urls SET phase = 'detail' WHERE phase = 'structure' AND url IN (
                           SELECT url FROM crawl_queue WHERE status = 'pending' AND phase = 'detail'
                           AND depth > ? AND depth <= ?
                       )""", (structure_max_depth, max_depth)
                )
            # Drop leftover render-only retries from a prior run when rendering
            # is disabled for that page now. Preserve the previous JS evidence.
            cur.execute(
                f"""UPDATE crawl_queue SET status = 'done'
                    WHERE status = 'pending' AND phase = 'detail' AND url IN (
                        SELECT url FROM urls WHERE is_crawled = 1 AND NOT {retry_render}
                    )"""
            )
            # Preserve the indexed queue order across rediscovery. New URLs come
            # before retries (1), then routine refreshes (2). A failing, high
            # priority seed must not monopolize a one-page budget on every run.
            cur.execute(
                f"""UPDATE crawl_queue SET refresh = CASE
                        WHEN url IN (SELECT url FROM urls WHERE is_crawled = 0) THEN 0
                        WHEN url IN (SELECT url FROM urls WHERE is_crawled = 1 AND NOT {retry_render}) THEN 2
                        ELSE 1 END
                    WHERE status = 'pending'"""
            )
            cur.execute(
                """UPDATE crawl_queue SET status = 'skipped_depth'
                   WHERE status = 'pending' AND (depth > ? OR (phase = 'structure' AND depth > ?))""",
                (max_depth, structure_max_depth),
            )
            if not include_details:
                cur.execute(
                    """UPDATE crawl_queue SET status = 'skipped_mode'
                       WHERE status = 'pending' AND phase != 'structure'"""
                )
            for status, reason in [("pending", ""), ("skipped_depth", "depth_limit"), ("skipped_mode", "mode")]:
                cur.execute(
                    """UPDATE urls SET skip_reason = ? WHERE skip_reason != ?
                       AND url IN (SELECT url FROM crawl_queue WHERE status = ?)""", (reason, reason, status)
                )
            pending, deferred = cur.execute(
                """SELECT COUNT(CASE WHEN refresh < 2 THEN 1 END), COUNT(CASE WHEN refresh = 2 THEN 1 END)
                   FROM crawl_queue WHERE status = 'pending'"""
            ).fetchone()
            self._mark_dirty()
        return {
            "recovered_in_progress": recovered,
            "retried_failed": retried,
            "cleared_sitemaps": cleared,
            "refreshed_structure": refreshed,
            "retried_js": js_retries,
            "backfilled": backfilled,
            "pending_work": pending,
            "deferred_refresh": deferred,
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

    def adapter_topic_urls(self) -> set[str]:
        with self._lock:
            return {
                row[0] for row in self._conn.execute(
                    "SELECT url FROM urls WHERE page_type = 'topic' AND instr(sources, 'adapter:') > 0"
                )
            }

    def count_crawled_details_by_pattern(self) -> dict[str, int]:
        """Only genuinely sampled detail pages consume the persistent template budget."""
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT url_pattern, COUNT(*) FROM urls u
                    WHERE {_SAMPLEABLE} AND is_crawled = 1 AND url_pattern != ''
                    AND {self._url_field("is_pagination")} = 0
                    GROUP BY url_pattern"""
            ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def upsert_urls(self, rows: list[dict[str, Any]], max_urls: int = 0) -> int:
        """Merge discoveries; a fetch replaces its complete previous observation, including zeros."""
        if not rows:
            return 0
        now = utc_now_iso()
        with self._lock, self._conn:
            cur = self._conn.cursor()
            if max_urls:
                remaining = max(0, max_urls - cur.execute("SELECT COUNT(*) FROM urls").fetchone()[0])
                candidates = list(dict.fromkeys(r["url"] for r in rows))
                known: set[str] = set()
                for i in range(0, len(candidates), _CHUNK_SIZE):
                    chunk = candidates[i:i + _CHUNK_SIZE]
                    slots = ",".join("?" for _ in chunk)
                    known.update(x[0] for x in cur.execute(f"SELECT url FROM urls WHERE url IN ({slots})", chunk))
                for url in candidates:
                    if not remaining:
                        break
                    if url not in known:
                        known.add(url)
                        remaining -= 1
                rows = [r for r in rows if r["url"] in known]

            def prepare(r: dict[str, Any]) -> tuple[Any, ...]:
                item = {**_ADDED_FIELDS, **r}
                item["sources"] = merge_sources("", r.get("source", ""))
                item["first_seen_at"] = now
                item["phase"] = r.get("phase") or "detail"
                item["page_type"] = r.get("page_type") or "other"
                item["path"] = r.get("path") or "/"
                item["is_pagination"] = int(bool(
                    r.get("is_pagination") or r.get("source") == "pagination" or is_pagination_url(r["url"])
                ))
                for key in ("extra_json", "redirect_chain"):
                    if isinstance(item.get(key), (list, dict)):
                        item[key] = json.dumps(item[key], ensure_ascii=False)
                if item.get("extra_json") and '"seo"' in item["extra_json"] and (
                    r.get("is_crawled") == -1 or "html" not in (r.get("content_type") or "").lower()
                ):
                    item["extra_json"] = _merge_extra_json("", item["extra_json"], 0)
                for key in ("depth", "http_status", "outlinks_count", "is_crawled", "original_status", "rendered_body_length"):
                    item[key] = int(item.get(key) or 0)
                return (*("" if item.get(key) is None else item[key] for key in _FIELDS), "depth" in r)

            cur.executemany(_UPSERT_SQL, (prepare(row) for row in rows))
            self._mark_dirty()
            return len(rows)

    def enqueue_many(self, items: list[dict[str, Any]]) -> int:
        """Batch-add URLs to persistent crawl queue; promotes pending items to structure if higher priority."""
        if not items:
            return 0
        now = utc_now_iso()
        with self._lock, self._conn:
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
                if self._resume_limits:
                    max_depth, structure_depth, include_details = self._resume_limits
                    if depth > max_depth:
                        continue
                    if depth > structure_depth:
                        phase = "detail"
                    if phase != "structure" and not include_details:
                        continue
                parent_url = str(it.get("parent_url", ""))
                anchor_text = str(it.get("anchor_text", ""))
                url_pattern = str(it.get("url_pattern", ""))

                existing = existing_map.get(url)
                if existing is None:
                    to_insert.append((url, depth, priority, phase, parent_url, anchor_text, url_pattern, now))
                    existing_map[url] = ("pending", phase, priority, depth, url_pattern)
                    added += 1
                elif existing[0] in ("pending", "skipped_depth", "skipped_mode"):
                    promote = phase == "structure" or (existing[0] == "pending" and existing[1] == "structure")
                    new_phase = "structure" if promote else phase
                    new_prio = min(existing[2], priority)
                    new_depth = min(existing[3], depth)
                    new_pat = existing[4] or url_pattern
                    if existing[0] != "pending" or (new_phase, new_prio, new_depth, new_pat) != (existing[1], existing[2], existing[3], existing[4]):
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
                    SET phase = ?, priority = ?, depth = ?, url_pattern = ?, updated_at = ?, status = 'pending'
                    WHERE url = ? AND status IN ('pending', 'skipped_depth', 'skipped_mode');
                    """,
                    to_update,
                )
            if to_insert or to_update:
                cur.executemany(
                    "UPDATE urls SET skip_reason = '' WHERE url = ? AND skip_reason != ''",
                    [(row[0],) for row in to_insert] + [(row[-1],) for row in to_update],
                )
            self._mark_dirty()
            return added

    def pop_seed(self, url: str) -> dict[str, Any] | None:
        """Fetch only the requested seed. Never substitute another queue item."""
        rows = self._claim_pending("q.url = ?", [url], 1)
        return rows[0] if rows else None

    def pop_next_batch(
        self, phase: str | None, batch_size: int = 1, *, defer_refresh: bool = False
    ) -> list[dict[str, Any]]:
        clauses = []
        params = []
        if phase:
            clauses.append("q.phase = ?")
            params.append(phase)
        if defer_refresh:
            # A phase-limited pass must not spend the remaining budget on a
            # retry while a different phase still has never-requested pages.
            clauses.append("q.refresh = 0")
        return self._claim_pending(" AND ".join(clauses) or "1", params, batch_size)

    def _claim_pending(self, where: str, params: list[str], batch_size: int) -> list[dict[str, Any]]:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            rows = self._conn.execute(
                f"""SELECT q.url, q.depth, q.priority, q.phase, q.parent_url, q.anchor_text,
                           COALESCE(NULLIF(q.url_pattern, ''), u.url_pattern, ''), u.is_pagination, u.page_type,
                           {self._js_retry_condition("u.")}, u.is_crawled = 1, q.refresh
                    FROM crawl_queue q LEFT JOIN urls u ON u.url = q.url
                    WHERE q.status = 'pending' AND {where}
                    ORDER BY q.refresh, q.priority, q.depth, q.rowid LIMIT ?""",
                [*params, max(0, batch_size)],
            ).fetchall()
            if not rows:
                return []
            now = utc_now_iso()
            self._conn.executemany(
                "UPDATE crawl_queue SET status = 'in_progress', updated_at = ? WHERE url = ?",
                [(now, row[0]) for row in rows],
            )
            self._mark_dirty()
            return [
                {
                    "url": r[0], "depth": int(r[1]), "priority": int(r[2]), "phase": r[3],
                    "parent_url": r[4], "anchor_text": r[5], "url_pattern": r[6],
                    "is_pagination": bool(r[7]) if r[7] is not None else is_pagination_url(r[0]),
                    "page_type": r[8] or "other", "retry_js": self._retry_js and bool(r[9]),
                    "already_crawled": bool(r[10]), "refresh": r[11] == 2,
                }
                for r in rows
            ]

    def skip_pending_pattern(self, pattern: str) -> int:
        """Skip a confirmed full pattern in one transaction, preserving list pages and JS retries."""
        if not pattern:
            return 0
        with self._lock, self._conn:
            changed = self._conn.execute(
                f"""UPDATE crawl_queue SET status = 'skipped_pattern_limit', updated_at = ?
                    WHERE status = 'pending' AND phase = 'detail' AND url IN (
                        SELECT u.url FROM urls u WHERE u.url_pattern = ? AND {_SAMPLEABLE}
                        AND u.is_crawled != 1 AND u.is_pagination = 0
                        AND u.js_status NOT IN {_JS_INCOMPLETE}
                    )""", (utc_now_iso(), pattern)
            ).rowcount
            if changed:
                self._conn.execute(
                    """UPDATE urls SET skip_reason = 'pattern_limit'
                       WHERE url_pattern = ? AND EXISTS (
                           SELECT 1 FROM crawl_queue q WHERE q.url = urls.url AND q.status = 'skipped_pattern_limit'
                       )""", (pattern,)
                )
                self._mark_dirty()
            return changed

    def mark_queue_status(self, url: str, status: str, skip_reason: str | None = None) -> None:
        reason = _SKIP_REASONS.get(status, "") if skip_reason is None else skip_reason
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE crawl_queue SET status = ?, updated_at = ? WHERE url = ?;",
                (status, utc_now_iso(), url),
            )
            self._conn.execute(
                "UPDATE urls SET skip_reason = ? WHERE url = ? AND skip_reason != ?", (reason, url, reason)
            )
            self._mark_dirty()

    def _url_field(self, name: str) -> str:
        if name in self._url_columns:
            return f"u.{name}"
        if name == "is_pagination":
            return "is_pagination_url(u.url)"
        return repr(_ADDED_FIELDS.get(name, ""))

    @property
    def _joined_tables(self) -> str:
        if "status" not in self._queue_columns:
            return "urls u LEFT JOIN (SELECT NULL AS status) q ON 0"
        return "urls u LEFT JOIN crawl_queue q ON q.url = u.url"

    @property
    def _select_columns(self) -> str:
        columns = [f"{self._url_field(key)} AS {key}" for key in _FIELDS]
        columns.append("COALESCE(q.status, 'unqueued') AS queue_status")
        return ", ".join(columns)

    @property
    def _is_redirect(self) -> str:
        return (
            f"({self._url_field('original_status')} IN (301,302,303,307,308)"
            f" OR {self._url_field('redirect_chain')} NOT IN ('', '[]')"
            f" OR {self._url_field('final_url')} NOT IN ('', u.url))"
        )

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
            counts = cur.execute(
                f"""SELECT COUNT(*) AS discovered_urls,
                    COUNT(CASE WHEN {_REQUESTED} THEN 1 END) AS requested_urls,
                    COUNT(CASE WHEN u.is_crawled = 1 AND u.http_status != 0 THEN 1 END) AS crawled_pages,
                    COUNT(CASE WHEN u.is_crawled = -1 THEN 1 END) AS failed_pages,
                    COUNT(CASE WHEN u.phase = 'structure' THEN 1 END) AS structure_urls,
                    COUNT(CASE WHEN instr(u.sources, 'sitemap') > 0 THEN 1 END) AS sitemap_urls,
                    COUNT(CASE WHEN {_UNQUEUED} THEN 1 END) AS unqueued_urls,
                    COUNT(CASE WHEN q.status = 'skipped' THEN 1 END) AS skipped_robots,
                    COUNT(CASE WHEN {self._url_field('js_status')} IN {_JS_INCOMPLETE} THEN 1 END) AS js_incomplete_pages,
                    COUNT(CASE WHEN u.is_crawled = 1 AND u.http_status != 0 AND u.content_type LIKE '%html%' THEN 1 END) AS html_pages,
                    COUNT(CASE WHEN {self._is_redirect} THEN 1 END) AS redirect_urls,
                    COUNT(CASE WHEN q.status = 'skipped_pattern_limit' THEN 1 END) AS skipped_by_pattern_limit
                    FROM {self._joined_tables}"""
            ).fetchone()
            summary = dict(zip((column[0] for column in cur.description), counts))
            summary["detail_urls"] = summary["discovered_urls"] - summary["structure_urls"]
            pending = {}
            if "status" in self._queue_columns:
                pending = dict(cur.execute(
                    "SELECT phase, COUNT(*) FROM crawl_queue WHERE status = 'pending' GROUP BY phase"
                ))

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
                **summary,
                "pending_structure": pending.get("structure", 0),
                "pending_detail": pending.get("detail", 0),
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
            clauses.append("(u.url LIKE ? OR u.title LIKE ? OR u.url_pattern LIKE ? OR u.error_msg LIKE ?)")
            params.extend([f"%{search.strip()}%"] * 4)
        for key, value in (("phase", phase), ("page_type", page_type), ("l1", l1),
                           ("l2", l2), ("l3", l3), ("host", host)):
            if value.strip():
                clauses.append(f"u.{key} = ?")
                params.append(value.strip())
        filters = {
            "requested": _REQUESTED,
            "crawled": "u.is_crawled = 1 AND u.http_status != 0",
            "failed": "(u.is_crawled = -1 OR u.http_status >= 400)",
            "pending": "q.status = 'pending'",
            "in_progress": "q.status = 'in_progress'",
            "unqueued": f"({_UNQUEUED})",
            "skipped_pattern_limit": "q.status = 'skipped_pattern_limit'",
            "skipped": "q.status = 'skipped'",
            "skipped_depth": "q.status = 'skipped_depth'",
            "skipped_mode": "q.status = 'skipped_mode'",
            "js_incomplete": f"{self._url_field('js_status')} IN {_JS_INCOMPLETE}",
            "redirected": self._is_redirect,
        }
        state = "crawled" if only_crawled else crawl_state.strip().lower()
        if state in filters:
            clauses.append(filters[state])

        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        source = f"FROM {self._joined_tables}{where}"
        with self._lock:
            cur = self._conn.cursor()
            total = int(cur.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0])
            rows = cur.execute(
                f"""SELECT {self._select_columns} {source}
                    ORDER BY CASE WHEN u.phase = 'structure' THEN 0 ELSE 1 END, u.depth, u.rowid DESC
                    LIMIT ? OFFSET ?""",
                params + [page_size, (page - 1) * page_size],
            ).fetchall()
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": [dict(zip((*_FIELDS, "queue_status"), row)) for row in rows],
        }

    def iter_rows(self, host_filter: str | None = None, batch_size: int = 1000) -> Iterator[dict[str, Any]]:
        """Stream a consistent export snapshot without holding the crawler's write lock."""
        where = "WHERE u.host = ?" if host_filter else ""
        params = (host_filter,) if host_filter else ()
        sql = f"""SELECT {self._select_columns} FROM {self._joined_tables} {where}
                  ORDER BY CASE WHEN u.phase = 'structure' THEN 0 ELSE 1 END,
                           u.host, u.l1, u.l2, u.l3, u.depth, u.url"""
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=15.0)) as conn:
            conn.create_function("is_pagination_url", 1, is_pagination_url, deterministic=True)
            cursor = conn.execute(sql, params)
            keys = (*_FIELDS, "queue_status")
            while batch := cursor.fetchmany(max(1, batch_size)):
                for row in batch:
                    yield dict(zip(keys, row))

    iter_all_rows = iter_rows

    def fetch_all_rows(self, host_filter: str | None = None) -> list[dict[str, Any]]:
        """Read all stored URLs for callers that require a materialized collection."""
        return list(self.iter_rows(host_filter))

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
