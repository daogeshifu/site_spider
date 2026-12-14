"""Regression tests for evidence, coverage, and per-host reporting."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from site_spider.exporter import export_dataset_to_dir, export_store
from site_spider.storage import SiteUrlStore

ORIGIN = "https://example.org/"


def _row(path, **overrides):
    return {
        "url": ORIGIN + path, "host": "example.org", "path": "/" + path,
        "phase": "detail", "page_type": "detail", "depth": 1,
        "l1": "blog", "l2": "", "l3": "", "url_pattern": "blog/{id}",
        "title": "Static", "anchor_text": "", "parent_url": ORIGIN, "sources": "sitemap",
        "http_status": 0, "is_crawled": 0, **overrides,
    }


class TestEvidenceExport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.jump = [{"from": ORIGIN + "old", "to": ORIGIN + "new", "status_code": 301}]
        self.seo = {
            "h1": "Original H1", "description": "=Example Description", "meta_robots": "index, follow",
            "hreflang": [{"lang": "de", "href": ORIGIN + "de/"}], "schema_types": ["Product", "FAQPage"],
        }
        html = dict(is_crawled=1, http_status=200, content_type="text/html", queue_status="done", content_hash="abc")
        self.rows = [
            _row("old", **html, original_status=301, final_url=ORIGIN + "new", redirect_chain=json.dumps(self.jump),
                 js_status="warning", js_error="JS issue", rendered_title="=SUM(1,2)", rendered_h1="Rendered H1",
                 rendered_canonical=ORIGIN + "new", rendered_body_length=375, is_pagination=0,
                 extra_json=json.dumps({"seo": self.seo, "topic_id": 42})),
            _row("new", **html, js_status="passed"),
            _row("s1", is_crawled=1, http_status=200, content_type="application/pdf", queue_status="done"),
            _row("s2", is_crawled=-1, http_status=404, content_type="text/html", queue_status="done"),
            _row("s3", is_crawled=-1, queue_status="failed", error_msg="Timed out"),
            _row("s4", queue_status="skipped_pattern_limit"),
            _row("s5", queue_status="skipped_depth"),
            _row("s6", queue_status="skipped", skip_reason="robots.txt"),
            _row("s7", queue_status="pending", is_pagination=1),
            _row("s8", queue_status="unqueued"),
        ]

    def export(self, rows, xlsx=False):
        return export_dataset_to_dir(
            rows, self.folder, "example.org", ORIGIN, export_xlsx=xlsx,
            extra_meta={"finish_reason": "page_limit", "skipped_by_pattern_limit": 999, "js_incomplete_pages": 999},
        )

    def read_csv(self, name):
        with (self.folder / name).open(encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))

    def test_coverage_and_redirect_evidence(self):
        self.export(self.rows)
        summary = json.loads((self.folder / "summary.json").read_text(encoding="utf-8"))
        for key, expected in {
            "total_unique_urls": 10, "requested_urls": 5, "response_urls": 4, "unrequested_urls": 5,
            "crawled_pages": 3, "html_pages": 2, "failed_pages": 2,
            "redirect_urls": 1, "duplicate_content_groups": 1, "duplicate_content_urls": 2,
            "skipped_by_pattern_limit": 1, "unqueued_urls": 2, "skipped_robots": 1, "js_incomplete_pages": 1,
        }.items():
            self.assertEqual(summary[key], expected, key)
        self.assertEqual(sum(summary["by_queue_status"].values()), 10)
        self.assertEqual(summary["by_http_status"]["已请求但无响应"], 1)
        self.assertEqual(summary["by_http_status"]["未抓取(仅发现)"], 5)
        self.assertEqual(summary["finish_reason"], "page_limit")
        self.assertEqual(summary["coverage_pct"], 50.0)
        records = self.read_csv("urls.csv")
        self.assertEqual(json.loads(records[0]["redirect_chain"]), self.jump)
        self.assertEqual(records[0]["final_url"], ORIGIN + "new")
        self.assertEqual(records[0]["original_status"], "301")
        self.assertEqual(records[0]["http_status"], "200")
        self.assertEqual(records[0]["js_status"], "warning")
        self.assertEqual(records[0]["rendered_title"], "'=SUM(1,2)")
        self.assertEqual(records[0]["same_content_urls"], "2")
        self.assertEqual(records[0]["content_hash"], "abc")
        self.assertEqual(records[0]["seo_source"], "raw_html")
        self.assertEqual(records[0]["h1"], self.seo["h1"])
        self.assertEqual(records[0]["meta_robots"], self.seo["meta_robots"])
        self.assertEqual(json.loads(records[0]["schema_types"]), self.seo["schema_types"])
        self.assertEqual(json.loads(records[0]["hreflang"]), self.seo["hreflang"])
        self.assertEqual(records[0]["description"], "'=Example Description")
        self.assertEqual(records[6]["queue_status"], "skipped_depth")
        self.assertIn("深度", records[6]["skip_reason"])
        self.assertEqual(records[7]["skip_reason"], "robots.txt")
        self.assertEqual(records[8]["is_pagination"], "1")
        report = self.read_csv("summary.csv")
        detail = [r for r in report if r["区块"] == "详情-URL明细"]
        self.assertEqual(detail[0]["JS渲染状态"], "不完整")
        self.assertEqual(detail[0]["渲染后H1"], "Rendered H1")
        self.assertEqual(detail[0]["原始H1"], "Original H1")
        self.assertEqual(detail[0]["SEO字段来源"], "原始 HTML")
        self.assertEqual(detail[5]["队列状态"], "模板抽样跳过")
        self.assertTrue(any(summary["finish_reason_label"] in r["标题/说明"] for r in report))

    def test_workbook_preserves_columns_and_uses_numeric_metrics(self):
        result = self.export(self.rows, xlsx=True)
        if not result["xlsx_generated"]:
            self.skipTest("openpyxl unavailable")
        from openpyxl import load_workbook
        book = load_workbook(self.folder / result["xlsx_filename"])
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, ["概览仪表盘", "栏目结构汇总", "URL明细"])
        dash = book["概览仪表盘"]
        self.assertEqual(len(dash._charts), 3)
        self.assertEqual([dash[f"{c}5"].value for c in "ACGIL"], [10, 5, 3, 2, 5])
        self.assertIn("达到页面访问上限", dash["A7"].value)
        details = book["URL明细"]
        self.assertEqual(details["M2"].value, "Static")
        self.assertEqual(details.max_row, len(self.rows) + 1)
        by_name = {cell.value: details.cell(2, cell.column).value for cell in details[1]}
        self.assertEqual(by_name["原始HTTP状态"], 301)
        self.assertEqual(by_name["HTTP状态"], 200)
        self.assertEqual(by_name["渲染后标题"], "'=SUM(1,2)")
        self.assertEqual(by_name["渲染后正文字数"], 375)
        self.assertEqual(by_name["同指纹URL数"], 2)
        self.assertEqual(by_name["Hreflang"], "de → " + ORIGIN + "de/")
        self.assertEqual(by_name["Schema 类型"], "Product | FAQPage")
        self.assertEqual(by_name["Meta Description"], "'=Example Description")
        self.assertEqual(by_name["Meta Robots"], "index, follow")

    def test_malformed_legacy_seo_payloads_and_rounded_coverage(self):
        bad = _row("bad", is_crawled=1, http_status=200, content_type="text/html", extra_json="{")
        stale = _row("stale", is_crawled=-1, http_status=410, extra_json={"seo": self.seo})
        result = self.export([bad, stale, _row("pending")])
        self.assertEqual(result["summary"]["coverage_pct"], 66.67)
        self.assertTrue(all(not r["seo_source"] and not r["h1"] for r in self.read_csv("urls.csv")))

    def test_split_reports_have_host_specific_metrics(self):
        store = Mock()
        store.fetch_all_rows.return_value = [self.rows[0], _row("other", host="other.org", url="https://other.org/")]
        store.list_hosts.return_value = ["example.org", "other.org"]
        store.get_structure_tree.return_value = {}
        export_store(store, self.folder, "example.org", ORIGIN,
                     {"js_incomplete_pages": 1, "newly_added_urls": 2}, export_xlsx=False)
        split = json.loads((self.folder / "subdomains/other.org/summary.json").read_text(encoding="utf-8"))
        self.assertEqual(split["js_incomplete_pages"], 0)
        self.assertEqual(split["unqueued_urls"], 1)
        self.assertNotIn("newly_added_urls", split)

    def test_empty_and_legacy_reports(self):
        empty = self.export([])["summary"]
        self.assertEqual(empty["coverage_pct"], 0.0)
        self.assertEqual(empty["requested_urls"], 0)
        self.assertEqual(empty["unqueued_urls"], 0)
        old = self.export([_row("blog", http_status=200, is_crawled=1),
                           _row("topic", is_crawled=1, sources="adapter:huawei_forum_api")])["summary"]
        self.assertEqual(old["total_unique_urls"], 2)
        self.assertEqual(old["requested_urls"], 1)
        self.assertEqual(old["crawled_pages"], 1)
        self.assertEqual(old["html_pages"], 0)
        self.assertEqual(old["redirect_urls"], 0)

    def test_saved_queue_evidence_matches_live_counters(self):
        store = SiteUrlStore(self.folder / "site_urls.db")
        self.addCleanup(store.close)
        store.upsert_urls(self.rows)
        store.enqueue_many([r for r in self.rows if r["queue_status"] != "unqueued"])
        for row in self.rows:
            if row["queue_status"] != "unqueued":
                store.mark_queue_status(row["url"], row["queue_status"])
        saved = export_store(store, self.folder, "example.org", ORIGIN, export_xlsx=False)["summary"]
        stats = store.get_stats()
        for key in ("html_pages", "js_incomplete_pages", "redirect_urls", "skipped_by_pattern_limit",
                    "unqueued_urls", "skipped_robots", "failed_pages", "crawled_pages"):
            self.assertEqual(saved[key], stats[key], key)
        records = {r["url"]: r for r in self.read_csv("urls.csv")}
        self.assertEqual(records[ORIGIN + "old"]["rendered_h1"], "Rendered H1")
        self.assertEqual(records[ORIGIN + "s5"]["queue_status"], "skipped_depth")
