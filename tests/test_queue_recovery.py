"""Offline regression tests for queue recovery, evidence retention and old cache views."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from site_spider.storage import SiteUrlStore


class QueueRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "test.db"
        self.store = SiteUrlStore(self.db)
        self.addCleanup(self.store.close)

    def add(self, path, *, status="pending", **fields):
        row = {
            "url": "https://example.org/" + path,
            "host": "example.org", "path": "/" + path, "depth": 1,
            "phase": "detail", "page_type": "detail", "url_pattern": "item/{id}",
            "priority": 60, **fields,
        }
        self.store.upsert_urls([row])
        if status:
            self.store.enqueue_many([row])
            self.store.mark_queue_status(row["url"], status)
        return row["url"]

    def test_latest_fetch_replaces_values_but_discovery_does_not(self):
        url = self.add(
            "item/1", status="done", title="First", canonical_url="https://example.org/item/",
            http_status=200, original_status=301, final_url="https://example.org/item/",
            redirect_chain=json.dumps([{"status_code": 301}]), js_status="warning", js_error="incomplete",
            rendered_title="Rendered", rendered_body_length=230, content_hash="abc", outlinks_count=11,
            is_crawled=1, content_type="text/html", page_type="list",
        )
        self.store.upsert_urls([{"url": url, "depth": 2, "page_type": "detail", "source": "nav", "title": "Menu"}])
        row = self.store.query_urls(crawl_state="redirected")["items"][0]
        self.assertEqual((row["title"], row["content_hash"], row["page_type"]), ("First", "abc", "list"))
        self.assertEqual(self.store.get_stats()["html_pages"], 1)
        self.assertEqual(self.store.get_stats()["redirect_urls"], 1)
        self.assertEqual(list(self.store.iter_rows("example.org", batch_size=1)), [row])
        self.assertEqual(list(self.store.iter_rows("other.example.org")), [])

        # The HTTP page no longer redirects and has lost its title, canonical and links.
        current = {"url": url, "depth": 1, "is_crawled": 1, "http_status": 200, "js_status": "off"}
        self.store.upsert_urls([current])
        row = self.store.fetch_all_rows()[0]
        self.assertEqual((row["title"], row["canonical_url"], row["outlinks_count"]), ("", "", 0))
        self.assertEqual(self.store.get_stats()["redirect_urls"], 0)
        self.assertEqual(self.store.query_urls(crawl_state="js_incomplete")["total"], 1)
        self.assertEqual(row["js_error"], "incomplete")
        self.store.upsert_urls([{**current, "js_status": "passed", "rendered_h1": "Updated"}])
        row = self.store.fetch_all_rows()[0]
        self.assertEqual((row["js_error"], row["rendered_h1"], row["rendered_body_length"]), ("", "Updated", 0))
        self.assertEqual(self.store.get_stats()["js_incomplete_pages"], 0)
        self.store.upsert_urls([{"url": url, "depth": 1, "is_crawled": -1, "error_msg": "timeout"}])
        self.assertEqual(self.store.query_urls(crawl_state="failed")["items"][0]["http_status"], 0)

    def test_deferred_refresh_does_not_starve_retries_or_unseen_urls(self):
        seed = self.add("", status="done", phase="structure", depth=0, is_crawled=1, http_status=200, priority=0)
        section = self.add("catalog", status="done", phase="structure", is_crawled=1, http_status=200, priority=10)
        found = self.add("item/1", status=None, source="adapter:forum", page_type="topic")
        interrupted = self.add("item/2", status="in_progress")
        retry = {self.add(f"item/{code}", status="done", is_crawled=-1, http_status=code) for code in (503, 429)}
        self.add("item/404", status="done", is_crawled=-1, http_status=404)
        js = {self.add("item/" + x, status="done", is_crawled=1, http_status=200, js_status=x)
              for x in ("warning", "failed", "skipped")}
        robots = self.add("item/3", status="skipped")
        sampled = self.add("item/4", status="skipped_pattern_limit")
        self.assertEqual(self.store.adapter_topic_urls(), {found})
        self.assertEqual(self.store.get_stats()["skipped_robots"], 1)
        self.assertEqual(self.store.query_urls(crawl_state="skipped")["total"], 1)
        self.assertEqual(self.store.query_urls(crawl_state="pending")["total"], 0)
        self.assertEqual(self.store.query_urls(crawl_state="unqueued")["total"], 1)

        info = self.store.prepare_supplement([seed])
        expected = {found, interrupted, robots, sampled} | retry | js
        self.assertEqual(info["retried_failed"], 2)
        self.assertEqual(info["pending_work"], len(expected))
        self.assertEqual(info["deferred_refresh"], 2)
        self.assertIsNone(self.store.pop_seed("https://example.org/missing"))
        self.assertEqual(self.store.pop_next_batch("structure", defer_refresh=True), [])
        self.assertTrue(self.store.pop_seed(seed)["already_crawled"])
        self.store.enqueue_many([{"url": section, "phase": "structure", "priority": 1}])
        batch = self.store.pop_next_batch(None, len(expected))
        self.assertEqual({item["url"] for item in batch}, expected)
        self.assertEqual({item["url"] for item in batch if item["retry_js"]}, js)
        self.assertEqual(self.store.pop_next_batch(None)[0]["url"], section)

    def test_page_seo_and_adapter_metadata_have_independent_lifetimes(self):
        url = self.add("post/1", source="adapter:forum", extra_json={"topic_id": 42}, status=None)
        page = {"url": url, "depth": 1, "http_status": 200, "is_crawled": 1, "content_type": "text/html"}
        self.store.upsert_urls([{**page, "extra_json": {"seo": {"h1": "Product"}}}])
        self.store.upsert_urls([{"url": url, "depth": 2, "extra_json": {"forum_id": 2}}])
        result = self.store.fetch_all_rows()[0]
        self.assertEqual(json.loads(result["extra_json"]), {"topic_id": 42, "forum_id": 2, "seo": {"h1": "Product"}})
        for change in ({}, {"content_type": "application/json"}, {"http_status": 0, "is_crawled": -1}):
            self.store.upsert_urls([{**page, "extra_json": {"seo": {"h1": "Updated"}}}])
            self.store.upsert_urls([{**page, **change}])
            self.assertEqual(json.loads(self.store.fetch_all_rows()[0]["extra_json"]), {"topic_id": 42, "forum_id": 2})
        self.add("post/2", is_crawled=1, http_status=0, source="adapter:forum", status=None)
        self.add("post/3", is_crawled=1, http_status=200, status="done")
        self.add("post/4", crawled_at="2026-01-01", status="pending")
        self.assertEqual(self.store.get_stats()["requested_urls"], 3)
        self.assertEqual(self.store.get_stats()["unqueued_urls"], 1)

    def test_adapter_hierarchy_survives_generic_crawls_and_accepts_new_names(self):
        url = self.add("details/42", l1="details", l2="{id}", l3="images", source="sitemap")
        self.store.upsert_urls([
            {"url": url, "source": "adapter:forum", "l1": "Produkte", "l2": "Telefon", "page_type": "topic"},
            {"url": url, "source": "detail_crawl", "l1": "details", "l2": "{id}", "http_status": 200,
             "is_crawled": 1, "page_type": "detail"},
            {"url": url, "source": "adapter:global", "l1": "", "l2": "Smartphones"},
        ])
        row = self.store.fetch_all_rows()[0]
        self.assertEqual((row["page_type"], row["l1"], row["l2"], row["l3"]),
                         ("topic", "Produkte", "Smartphones", "images"))

    def test_js_modes_recover_only_eligible_html_without_losing_evidence(self):
        success = {"status": "done", "is_crawled": 1, "http_status": 200, "content_type": "text/html"}
        section = self.add("help", phase="structure", page_type="section", js_status="failed", **success)
        failed = self.add("item/1", js_status="warning", **success)
        uncaptured = {self.add("item/2" + status, js_status=status, **success)
                      for status in ("", "not_needed", "off")}
        self.add("item/3", js_status="passed", **success)
        self.add("item/4", **{**success, "content_type": "application/json"})
        self.store.prepare_supplement([], retry_js_details=False)
        batch = self.store.pop_next_batch(None, 10)
        self.assertEqual([item["url"] for item in batch], [section])
        self.assertTrue(batch[0]["retry_js"])
        self.store.mark_queue_status(section, "done")
        self.store.prepare_supplement([], rerender_all=True)
        batch = self.store.pop_next_batch(None, 10)
        self.assertEqual({item["url"] for item in batch}, uncaptured | {section, failed})
        self.assertTrue(all(item["retry_js"] and item["already_crawled"] for item in batch))
        self.store.prepare_supplement([], retry_js=False)
        self.assertEqual(self.store.pop_next_batch("detail", 10), [])
        self.assertFalse(self.store.pop_next_batch("structure")[0]["retry_js"])
        self.assertEqual(self.store.get_stats()["js_incomplete_pages"], 2)

    def test_resume_respects_depth_and_mode_when_relaxed_or_tightened(self):
        deep = self.add("article/1", status=None, depth=6)
        section = self.add("info", depth=3, phase="structure", page_type="section")
        detail = self.add("article/2", depth=2)
        self.store.prepare_supplement([], max_depth=3, structure_max_depth=1, include_details=False)
        self.assertEqual(self.store.query_urls(crawl_state="unqueued")["total"], 3)
        self.assertEqual(self.store.pop_next_batch(None), [])
        self.store.prepare_supplement([], max_depth=4, structure_max_depth=1)
        self.assertEqual({r["skip_reason"] for r in self.store.query_urls(crawl_state="pending")["items"]}, {""})
        rows = self.store.pop_next_batch(None, 10)
        self.assertEqual({r["url"] for r in rows}, {section, detail})
        self.assertTrue(all(r["phase"] == "detail" for r in rows))
        self.assertEqual(self.store.query_urls(crawl_state="skipped_depth")["items"][0]["url"], deep)
        self.store.prepare_supplement([], max_depth=6, structure_max_depth=4)
        self.assertEqual({r["skip_reason"] for r in self.store.fetch_all_rows()}, {""})
        self.assertEqual(self.store.pop_next_batch("structure")[0]["url"], section)
        self.assertEqual({r["url"] for r in self.store.pop_next_batch(None, 10)}, {deep, detail})

    def test_bulk_skip_and_sample_counts_exclude_navigation_and_js_recovery(self):
        skipped = {self.add("item/" + kind, page_type=kind) for kind in ("topic", "detail", "other")}
        visited = self.add("item/previous", status="done", is_crawled=1, http_status=200, js_status="failed")
        self.add("catalog?page=3", status="done", is_crawled=1, http_status=200)
        self.add("catalog", status="done", page_type="list", is_crawled=1, http_status=200)
        pagination = {self.add("catalog?page=4"), self.add("next", source="pagination")}
        sections = {self.add("s/" + kind, page_type=kind) for kind in ("section", "static", "list", "home")}
        self.store.prepare_supplement([])
        self.assertEqual(self.store.count_crawled_details_by_pattern(), {"item/{id}": 1})
        self.assertEqual(self.store.skip_pending_pattern("item/{id}"), len(skipped))
        self.assertEqual(self.store.skip_pending_pattern("item/{id}"), 0)
        self.assertEqual(self.store.get_stats()["skipped_by_pattern_limit"], len(skipped))
        skipped_rows = self.store.query_urls(crawl_state="skipped_pattern_limit")["items"]
        self.assertEqual({r["url"] for r in skipped_rows}, skipped)
        self.assertTrue(all(r["skip_reason"] == "pattern_limit" for r in skipped_rows))
        batch = self.store.pop_next_batch(None, 30)
        self.assertEqual({r["url"] for r in batch}, {visited} | pagination | sections)
        self.assertEqual({r["url"] for r in batch if r["is_pagination"]}, pagination)

    def test_read_only_old_database_and_writable_pagination_migration(self):
        legacy = self.db.with_name("old.db")
        with sqlite3.connect(legacy) as conn:
            conn.executescript("""
                CREATE TABLE urls(
                    url TEXT PRIMARY KEY, host TEXT, path TEXT, depth INTEGER, phase TEXT,
                    page_type TEXT, l1 TEXT, l2 TEXT, l3 TEXT, url_pattern TEXT, title TEXT,
                    anchor_text TEXT, parent_url TEXT, http_status INTEGER, content_type TEXT,
                    outlinks_count INTEGER, lastmod TEXT, sources TEXT, extra_json TEXT,
                    is_crawled INTEGER, error_msg TEXT, first_seen_at TEXT, crawled_at TEXT
                );
                INSERT INTO urls VALUES ('https://example.org/catalog?page=2', 'example.org', '/catalog',
                    2,'detail','detail','catalog','','','catalog?page={val}','','','',0,'',0,'','nav','',0,'','','');
                CREATE TABLE crawl_queue(
                    url TEXT PRIMARY KEY, depth INTEGER, priority INTEGER, phase TEXT,
                    parent_url TEXT, anchor_text TEXT, status TEXT, updated_at TEXT
                );
                INSERT INTO crawl_queue SELECT url, depth, 60, phase, '', '', 'skipped_pattern_limit', '' FROM urls;
            """)
        conn.close()
        old = SiteUrlStore(legacy, read_only=True)
        self.addCleanup(old.close)
        self.assertEqual(old.get_stats()["skipped_by_pattern_limit"], 1)
        self.assertEqual(old.query_urls(crawl_state="js_incomplete")["total"], 0)
        self.assertEqual(old.fetch_all_rows()[0]["is_pagination"], 1)
        self.assertEqual(old.fetch_all_rows()[0]["canonical_url"], "")
        old.close()
        migrated = SiteUrlStore(legacy)
        self.addCleanup(migrated.close)
        migrated.prepare_supplement([])
        row = migrated.pop_next_batch(None)[0]
        self.assertTrue(row["is_pagination"])
        self.assertEqual(row["url_pattern"], "catalog?page={val}")
