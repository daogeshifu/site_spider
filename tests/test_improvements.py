"""Regression tests for security hardening, sampling controls, SQLite read-only/aggregation, and UI controls."""

from __future__ import annotations

import csv
import gzip
import io
import json
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from site_spider.adapters import list_adapters
from site_spider.config import AppConfig
from site_spider.crawler import SiteCrawler
from site_spider.exporter import export_dataset_to_dir
from site_spider.http_client import HttpResponse, ResilientHttpClient
from site_spider.models import CrawlRequest
from site_spider.parser import parse_robots_txt, parse_sitemap_bytes
from site_spider.runtime import renderer
from site_spider.runtime.robots import MultiHostRobotsCache
from site_spider.scope import ScopePolicy, classify_url, normalize_url
from site_spider.storage import SiteUrlStore
from site_spider.task_manager import TaskManager
from site_spider.web.server import SpiderRequestHandler


def _call_handler(
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    cfg: AppConfig | None = None,
    manager: TaskManager | None = None,
) -> tuple[int, dict[str, str], bytes]:
    app_cfg = cfg or AppConfig()
    mgr = manager or TaskManager(app_cfg)
    data = b"" if payload is None else json.dumps(payload).encode("utf-8")
    req_headers = {"Host": "test", "Content-Length": str(len(data)), **(headers or {})}
    if payload is not None:
        req_headers.setdefault("Content-Type", "application/json")
    raw_head = f"{method} {path} HTTP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in req_headers.items()) + "\r\n"
    inp = io.BytesIO(raw_head.encode("utf-8") + data)
    out = io.BytesIO()
    client = SimpleNamespace(makefile=lambda *_: inp, sendall=out.write)
    srv = SimpleNamespace(app_config=app_cfg, manager=mgr)
    SpiderRequestHandler(client, ("test", 0), srv)
    head_bytes, body_bytes = out.getvalue().split(b"\r\n\r\n", 1)
    lines = head_bytes.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    resp_headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            resp_headers[k.strip().lower()] = v.strip()
    return status, resp_headers, body_bytes


class TestImprovements(unittest.TestCase):
    def test_stopping_state_prevents_double_stop_and_pause(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)
            req = CrawlRequest("https://example.org/", use_sitemap=False, discover_js_links=False, export_xlsx=False)
            crawler = SiteCrawler("stop-test", req, cfg)
            self.addCleanup(crawler.close)
            crawler._status = "running"

            r1 = crawler.stop()
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["status"], "stopping")
            self.assertEqual(crawler.snapshot().status, "stopping")

            # Second stop and pause/resume must be rejected cleanly while stopping
            r2 = crawler.stop()
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["status"], "stopping")

            rp = crawler.pause()
            self.assertFalse(rp["ok"])
            rr = crawler.resume()
            self.assertFalse(rr["ok"])

    def test_max_pages_below_50_honors_cap_strictly(self):
        origin = "https://example.org"
        links_html = "".join(f'<a href="/sec-{i}/">Section {i}</a>' for i in range(1, 35))
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)
            req = CrawlRequest(
                origin + "/",
                scope="root",
                crawl_mode="two_phase",
                max_pages=6,
                workers=4,
                delay=0,
                use_sitemap=False,
                discover_js_links=False,
                enable_site_adapters=False,
                export_xlsx=False,
            )
            crawler = SiteCrawler("cap-test", req, cfg)
            self.addCleanup(crawler.close)
            fetched: list[str] = []

            def fake_request(url, **kwargs):
                if url.endswith("/robots.txt"):
                    return HttpResponse(url, 404, "", b"", {})
                fetched.append(url)
                body = f"<html><head><title>{url}</title></head><body><nav>{links_html}</nav></body></html>"
                return HttpResponse(url, 200, "text/html", body.encode(), {"content-type": "text/html"})

            with patch.object(crawler.client, "request", side_effect=fake_request):
                snap = crawler.run_blocking()
            self.assertEqual(snap.status, "completed")
            self.assertLessEqual(len(fetched), 6, f"Exceeded max_pages=6: fetched {len(fetched)} pages")
            self.assertEqual(snap.crawled_pages, 6)

    def test_detail_per_pattern_sampling_and_supplement_expansion(self):
        origin = "https://example.org"
        blog_links = "".join(f'<a href="/blog/post-{i}.html">Post {i}</a>' for i in range(1, 13))
        prod_links = "".join(f'<a href="/products/item-{i}/">Item {i}</a>' for i in range(1, 11))
        home_html = f"<html><head><title>Home</title></head><body><nav><a href='/blog/'>Blog</a><a href='/products/'>Products</a></nav></body></html>"
        blog_html = f"<html><head><title>Blog</title></head><body>{blog_links}</body></html>"
        prod_html = f"<html><head><title>Products</title></head><body>{prod_links}</body></html>"

        self.assertEqual(CrawlRequest(origin + "/", crawl_mode="structure_only", detail_per_pattern=10).effective_detail_per_pattern(), 0)
        self.assertEqual(CrawlRequest(origin + "/", crawl_mode="sitemap_only", detail_per_pattern=10).effective_detail_per_pattern(), 0)
        self.assertEqual(CrawlRequest(origin + "/", crawl_mode="two_phase", detail_per_pattern=10).effective_detail_per_pattern(), 10)

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)

            def run_once(cache_mode: str, detail_limit: int, cache_dir: str = ""):
                req = CrawlRequest(
                    origin + "/",
                    scope="root",
                    crawl_mode="two_phase",
                    max_pages=200,
                    detail_per_pattern=detail_limit,
                    workers=2,
                    delay=0,
                    use_sitemap=False,
                    discover_js_links=False,
                    enable_site_adapters=False,
                    export_xlsx=False,
                    cache_mode=cache_mode,
                    cache_dir=cache_dir,
                )
                crawler = SiteCrawler("sample-test", req, cfg)
                fetched_details: list[str] = []

                def fake_request(url, **kwargs):
                    if url.endswith("/robots.txt"):
                        return HttpResponse(url, 404, "", b"", {})
                    path = urlsplit(url).path
                    if path == "/":
                        return HttpResponse(url, 200, "text/html", home_html.encode(), {"content-type": "text/html"})
                    if path == "/blog/":
                        return HttpResponse(url, 200, "text/html", blog_html.encode(), {"content-type": "text/html"})
                    if path == "/products/":
                        return HttpResponse(url, 200, "text/html", prod_html.encode(), {"content-type": "text/html"})
                    fetched_details.append(url)
                    return HttpResponse(url, 200, "text/html", f"<title>{path}</title>".encode(), {"content-type": "text/html"})

                try:
                    with patch.object(crawler.client, "request", side_effect=fake_request):
                        snap = crawler.run_blocking()
                    rows = crawler.store.fetch_all_rows()
                    return snap, fetched_details, rows
                finally:
                    crawler.close()

            # First run: sample 3 details per URL pattern
            snap1, fetched1, rows1 = run_once("new", detail_limit=3)
            self.assertEqual(snap1.status, "completed")
            crawled_blog1 = [r for r in rows1 if "/blog/post-" in r["url"] and r["is_crawled"] == 1]
            crawled_prod1 = [r for r in rows1 if "/products/item-" in r["url"] and r["is_crawled"] == 1]
            self.assertEqual(len(crawled_blog1), 3)
            self.assertEqual(len(crawled_prod1), 3)
            self.assertEqual(len(fetched1), 6)
            # All 22 detail URLs are still discovered in the database, with 16 skipped by pattern cap
            self.assertEqual(sum(1 for r in rows1 if "/blog/post-" in r["url"]), 12)
            self.assertEqual(sum(1 for r in rows1 if "/products/item-" in r["url"]), 10)
            self.assertEqual(snap1.skipped_by_pattern_limit, 16)

            # Supplement run raising detail_per_pattern from 3 -> 5 crawls exactly 2 more per template
            snap2, fetched2, rows2 = run_once("supplement", detail_limit=5, cache_dir=snap1.domain_dir_name)
            self.assertEqual(snap2.status, "completed")
            crawled_blog2 = [r for r in rows2 if "/blog/post-" in r["url"] and r["is_crawled"] == 1]
            crawled_prod2 = [r for r in rows2 if "/products/item-" in r["url"] and r["is_crawled"] == 1]
            self.assertEqual(len(crawled_blog2), 5)
            self.assertEqual(len(crawled_prod2), 5)
            self.assertEqual(len(fetched2), 4)

    def test_dynamic_segments_collapsed_in_l1_l2_l3_and_ipv6_normalize(self):
        pol = ScopePolicy.from_url("https://consumer.huawei.com/mx/community/", scope="subpath")
        c1 = classify_url("https://consumer.huawei.com/mx/community/details/topicId-10001/", pol, depth=2)
        c2 = classify_url("https://consumer.huawei.com/mx/community/details/topicId-20002/", pol, depth=2)
        self.assertEqual(c1["l1"], "details")
        self.assertEqual(c1["l2"], "topicId-{id}")
        self.assertEqual(c1["l2"], c2["l2"])

        # IPv6 netloc formatting & percent-encoding normalization
        self.assertEqual(normalize_url("http://[::1]:8080/docs/"), "http://[::1]:8080/docs/")
        self.assertEqual(normalize_url("https://example.org/中文/测试"), normalize_url("https://example.org/%e4%b8%ad%e6%96%87/%E6%B5%8B%E8%AF%95"))

    def test_ssrf_guard_blocks_private_network_and_bounded_gzip(self):
        self.assertTrue(AppConfig(app_host="127.0.0.1").effective_allow_private_network)
        self.assertFalse(AppConfig(app_host="0.0.0.0").effective_allow_private_network)
        self.assertTrue(AppConfig(app_host="0.0.0.0", allow_private_network=True).effective_allow_private_network)

        client = ResilientHttpClient("test-ua", retries=1, delay=0, allow_private_network=False)
        self.addCleanup(client.close)
        for blocked in ("http://127.0.0.1:8080/", "http://localhost/admin", "http://169.254.169.254/latest/meta-data/"):
            with self.assertRaises(RuntimeError):
                client.request(blocked)

        # DNS resolving to private IP is blocked too
        priv_records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.5", 80))]
        with patch.object(socket, "getaddrinfo", return_value=priv_records):
            with self.assertRaises(RuntimeError):
                client.request("http://internal.example.org/")

        # Bounded decompression prevents oversized gzip expansion
        bomb = gzip.compress(b"A" * 50_000)
        out = client._decompress(bomb, "gzip", max_bytes=1024)
        self.assertEqual(len(out), 1024)
        with patch("site_spider.parser.SITEMAP_MAX_BYTES", 512):
            with self.assertRaises(ValueError):
                parse_sitemap_bytes(bomb, "https://example.org/sitemap.xml.gz")

    def test_multihost_robots_and_crawl_delay(self):
        docs = {
            "https://a.example.org/robots.txt": (200, "User-agent: *\nDisallow: /secret*\nAllow: /secret/public$\nCrawl-delay: 1.5\nSitemap: /sm.xml\n"),
            "https://b.example.org/robots.txt": (200, "User-agent: *\nAllow: /secret/\nDisallow: /admin/\n"),
        }
        cache = MultiHostRobotsCache("SiteSpider/1.0", lambda u: docs.get(u, (404, "")))
        self.assertFalse(cache.can_fetch("https://a.example.org/secret/private"))
        self.assertTrue(cache.can_fetch("https://a.example.org/secret/public"))
        self.assertEqual(cache.crawl_delay("https://a.example.org/"), 1.5)
        # Separate host b.example.org uses its own rules!
        self.assertTrue(cache.can_fetch("https://b.example.org/secret/private"))
        self.assertFalse(cache.can_fetch("https://b.example.org/admin/panel"))

        rules, sitemaps = parse_robots_txt(docs["https://a.example.org/robots.txt"][1], "https://a.example.org/robots.txt")
        self.assertEqual(sitemaps, ["https://a.example.org/sm.xml"])
        self.assertFalse(rules.can_fetch("SiteSpider/1.0", "https://a.example.org/secret/x"))
        self.assertTrue(rules.can_fetch("SiteSpider/1.0", "https://a.example.org/secret/public"))

    def test_sitemap_external_host_not_discarded_after_two_misses(self):
        origin = "https://www.dahuatech.com"
        ext_origin = "https://www.dahuasecurity.com"
        index_xml = (
            '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(f"<sitemap><loc>{ext_origin}/sm-{i}.xml</loc></sitemap>" for i in range(1, 11))
            + "</sitemapindex>"
        )
        child_xml = f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{ext_origin}/en/page/</loc></url></urlset>'

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)
            req = CrawlRequest(origin + "/", scope="root", crawl_mode="sitemap_only", delay=0, discover_js_links=False, export_xlsx=False)
            crawler = SiteCrawler("prune-test", req, cfg)
            self.addCleanup(crawler.close)
            fetched_sitemaps: list[str] = []

            def fake_request(url, **kwargs):
                if url.endswith("/robots.txt"):
                    return HttpResponse(url, 200, "text/plain", f"Sitemap: {ext_origin}/sitemap.xml\n".encode(), {})
                if url == f"{ext_origin}/sitemap.xml":
                    return HttpResponse(url, 200, "application/xml", index_xml.encode(), {})
                if url.startswith(f"{ext_origin}/sm-"):
                    fetched_sitemaps.append(url)
                    return HttpResponse(url, 200, "application/xml", child_xml.encode(), {})
                return HttpResponse(url, 404, "", b"", {})

            with patch.object(crawler.client, "request", side_effect=fake_request):
                added = crawler._discover_robots_and_sitemaps()
            self.assertEqual(added, 0)
            # An external host may contain many countries. Two misses must not discard the remainder.
            self.assertEqual(len(fetched_sitemaps), 10)

    def test_js_render_modes_auto_vs_structure_only_vs_all(self):
        origin = "https://example.org"
        home_html = (
            "<html><head><title>Home</title></head><body>"
            "<nav><a href='/articles/1001/'>SSR Article</a><a href='/articles/1002/'>SPA Article</a></nav>"
            "<script src='/app.js'></script></body></html>"
        )
        ssr_detail_html = (
            "<html><head><title>SSR</title></head><body>"
            "<a href='/'>H</a><a href='/articles/1001/'>A</a><a href='/articles/1002/'>B</a><a href='/articles/1003/'>C</a>"
            "<script src='/analytics.js'></script></body></html>"
        )
        spa_detail_html = (
            "<html><head><title>SPA</title></head><body><div id='app'></div><script src='/bundle.js'></script></body></html>"
        )
        pages = {
            origin + "/": home_html,
            origin + "/articles/1001/": ssr_detail_html,
            origin + "/articles/1002/": spa_detail_html,
            origin + "/articles/1003/": ssr_detail_html,
        }

        def run_with_mode(mode: str) -> list[str]:
            rendered: list[str] = []
            with tempfile.TemporaryDirectory() as tmpdir:
                cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)
                req = CrawlRequest(
                    origin + "/",
                    scope="root",
                    crawl_mode="two_phase",
                    detail_per_pattern=10,
                    workers=1,
                    delay=0,
                    use_sitemap=False,
                    enable_site_adapters=False,
                    export_xlsx=False,
                    discover_js_links=True,
                    js_render_mode=mode,
                )
                crawler = SiteCrawler(f"js-{mode}", req, cfg)
                try:
                    def fake_fetch(url, **kwargs):
                        if url.endswith("/robots.txt"):
                            return HttpResponse(url, 404, "", b"", {})
                        return HttpResponse(url, 200, "text/html", pages[url].encode(), {"content-type": "text/html"})

                    def fake_capture(url, agent, policy, timeout, *, discovery):
                        rendered.append(url)
                        return {"status": "passed", "links": []}

                    with patch.object(crawler.client, "request", side_effect=fake_fetch), \
                         patch.object(renderer, "capture", side_effect=fake_capture):
                        crawler.run_blocking()
                finally:
                    crawler.close()
            return rendered

        auto_rendered = run_with_mode("auto")
        self.assertIn(origin + "/", auto_rendered)
        self.assertIn(origin + "/articles/1002/", auto_rendered)  # SPA detail rendered
        self.assertNotIn(origin + "/articles/1001/", auto_rendered)  # SSR detail with >= 3 links skipped!

        struct_rendered = run_with_mode("structure_only")
        self.assertEqual(struct_rendered, [origin + "/"])

        all_rendered = run_with_mode("all")
        self.assertEqual(set(all_rendered), set(pages.keys()))

    def test_readonly_history_query_sql_tree_and_delete_domain(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)
            mgr = TaskManager(cfg)
            folder = Path(tmpdir) / "example.org-docs"
            db_path = folder / "site_urls.db"
            store = SiteUrlStore(db_path)
            try:
                store.upsert_urls([
                    {"url": "https://example.org/docs/", "host": "example.org", "path": "/docs/", "phase": "structure", "page_type": "home", "l1": "首页", "title": "Docs Home", "is_crawled": 1, "http_status": 200, "canonical_url": "https://example.org/docs/"},
                    {"url": "https://example.org/docs/api/auth/", "host": "example.org", "path": "/docs/api/auth/", "phase": "detail", "page_type": "detail", "l1": "api", "l2": "auth", "url_pattern": "https://example.org/docs/api/auth/", "is_crawled": -1, "http_status": 500, "error_msg": "HTTP 500"},
                ])
                store.set_meta("entry_url", "https://example.org/docs/")
                store.set_meta("scope", "subpath")
            finally:
                store.close()

            # Read-only open works and SQL tree + crawl_state filtering work
            ov = mgr.get_domain_overview(folder.name)
            self.assertEqual(ov["tree"]["total_urls"], 2)
            self.assertEqual(ov["stats"]["failed_pages"], 1)
            failed = mgr.query_domain_urls(folder.name, crawl_state="failed")
            self.assertEqual(failed["total"], 1)
            self.assertEqual(failed["items"][0]["error_msg"], "HTTP 500")

            # Delete saved domain works cleanly
            mgr.delete_saved_domain(folder.name)
            self.assertFalse(folder.exists())

    def test_spreadsheet_formula_injection_sanitized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rows = [{
                "url": "https://example.org/p1",
                "host": "example.org",
                "path": "/p1",
                "depth": 1,
                "phase": "detail",
                "page_type": "detail",
                "l1": "blog",
                "l2": "",
                "l3": "",
                "url_pattern": "https://example.org/p1",
                "title": "=CMD|' /C calc'!A0",
                "anchor_text": "+SUM(A1:A2)",
                "parent_url": "https://example.org/",
                "canonical_url": "https://example.org/p1",
                "http_status": 200,
                "content_type": "text/html",
                "outlinks_count": 0,
                "lastmod": "",
                "sources": "detail_crawl",
                "extra_json": "",
                "is_crawled": 1,
                "error_msg": "",
                "first_seen_at": "2026-12-10T00:00:00Z",
                "crawled_at": "2026-12-10T00:00:01Z",
            }]
            res = export_dataset_to_dir(
                rows=rows,
                output_dir=Path(tmpdir),
                site_label="example.org",
                entry_url="https://example.org/",
                export_xlsx=True,
            )
            with (Path(tmpdir) / "urls.csv").open("r", encoding="utf-8-sig") as fh:
                parsed = list(csv.DictReader(fh))
            self.assertTrue(parsed[0]["title"].startswith("'="))
            self.assertTrue(parsed[0]["anchor_text"].startswith("'+"))
            self.assertEqual(parsed[0]["url"], "https://example.org/p1")

            if res["xlsx_generated"]:
                from openpyxl import load_workbook

                wb = load_workbook(Path(tmpdir) / res["xlsx_filename"])
                ws = wb["URL明细"]
                # Title column is column 13
                self.assertTrue(str(ws.cell(row=2, column=13).value).startswith("'="))

    def test_healthz_auth_streaming_head_and_ui_advanced_controls(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), app_auth_token="secret-token-123", export_xlsx=False)
            mgr = TaskManager(cfg)

            # 1. /healthz is always open and zero-I/O
            st, _, body = _call_handler("/healthz", cfg=cfg, manager=mgr)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["status"], "healthy")

            # 2. Protected API requires auth token
            st_unauth, _, body_unauth = _call_handler("/api/config", cfg=cfg, manager=mgr)
            self.assertEqual(st_unauth, 401)
            self.assertTrue(json.loads(body_unauth)["auth_required"])

            st_ok, _, body_ok = _call_handler(
                "/api/config",
                headers={"Authorization": "Bearer secret-token-123"},
                cfg=cfg,
                manager=mgr,
            )
            self.assertEqual(st_ok, 200)
            cfg_data = json.loads(body_ok)
            self.assertEqual(cfg_data["config"]["default_detail_per_pattern"], 10)
            self.assertGreaterEqual(len(cfg_data["adapters"]), 1)
            self.assertEqual(cfg_data["adapters"], list_adapters())

            # 3. Login endpoint sets HttpOnly cookie and grants access
            st_login, hdrs_login, _ = _call_handler(
                "/api/auth/login",
                method="POST",
                payload={"token": "secret-token-123"},
                cfg=cfg,
                manager=mgr,
            )
            self.assertEqual(st_login, 200)
            self.assertIn("site_spider_token=secret-token-123", hdrs_login.get("set-cookie", ""))

            st_cookie, _, _ = _call_handler(
                "/api/domains",
                headers={"Cookie": "site_spider_token=secret-token-123"},
                cfg=cfg,
                manager=mgr,
            )
            self.assertEqual(st_cookie, 200)

            # 4. HEAD download streams headers without body
            sample_dir = Path(tmpdir) / "example.org-root"
            sample_dir.mkdir(parents=True)
            (sample_dir / "urls.txt").write_text("https://example.org/\n", encoding="utf-8")
            st_head, hdrs_head, body_head = _call_handler(
                f"/api/domains/{sample_dir.name}/download/urls.txt",
                method="HEAD",
                headers={"X-API-Token": "secret-token-123"},
                cfg=cfg,
                manager=mgr,
            )
            self.assertEqual(st_head, 200)
            self.assertEqual(body_head, b"")
            self.assertEqual(int(hdrs_head["content-length"]), len(b"https://example.org/\n"))

            # 5. Landing HTML removes delay input and includes detailPerPattern defaulting to 10
            st_html, _, raw_html = _call_handler("/", cfg=cfg, manager=mgr)
            self.assertEqual(st_html, 200)
            html = raw_html.decode("utf-8")
            self.assertNotIn('id="delay"', html)
            self.assertNotIn("请求间隔（秒）", html)
            self.assertIn('id="detailPerPattern"', html)
            self.assertIn("详情页数量", html)
            self.assertIn('value="10"', html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
