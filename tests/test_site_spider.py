"""Comprehensive unit & end-to-end tests for Site Spider (scope, parser, two-phase crawl, pause/resume, web API & SSE)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from site_spider.config import AppConfig, load_config
from site_spider.crawler import SiteCrawler
from site_spider.exporter import build_summary_xlsx_name
from site_spider.http_client import HttpResponse
from site_spider.models import CrawlRequest
from site_spider.parser import parse_html_page, parse_robots_txt, parse_sitemap_bytes
from site_spider.scope import ScopePolicy, classify_url, extract_registrable_domain
from site_spider.task_manager import TaskManager
from site_spider.web.server import create_server


class MockSiteHandler(BaseHTTPRequestHandler):
    """Local multi-level mock site with robots.txt, sitemap, main nav, subdirs, and detail pages."""

    slow_delay = 0.03
    extra_blog_post = False

    def log_message(self, format, *args):  # noqa: A002
        return

    def _reply(self, body: str, content_type: str = "text/html; charset=utf-8", status: int = 200) -> None:
        if self.slow_delay > 0:
            time.sleep(self.slow_delay)
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        host = self.headers.get("Host", "127.0.0.1")
        origin = f"http://{host}"
        p = self.path.split("?", 1)[0]

        if p == "/robots.txt":
            self._reply(f"User-agent: *\nAllow: /\nSitemap: {origin}/sitemap.xml\n", "text/plain")
            return
        if p == "/sitemap.xml":
            xml = f"""<?xml version="1.0" encoding="UTF-8"?>
            <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
              <url><loc>{origin}/</loc></url>
              <url><loc>{origin}/blog/</loc></url>
              <url><loc>{origin}/blog/tech/post-101.html</loc></url>
              <url><loc>{origin}/docs/</loc></url>
              <url><loc>{origin}/docs/api/auth/</loc></url>
            </urlset>"""
            self._reply(xml, "application/xml")
            return

        pages = {
            "/": """
                <html><head><title>Mock Site Home</title></head><body>
                  <header><nav>
                    <a href="/products/">Products</a>
                    <a href="/blog/">Blog</a>
                    <a href="/docs/">Docs</a>
                    <a href="/about/">About Us</a>
                  </nav></header>
                  <main>
                    <a href="/products/item-100/">Hot Item 100</a>
                    <a href="https://external.example.org/out">External Out</a>
                    <a href="/assets/logo.png">Logo</a>
                  </main>
                </body></html>
            """,
            "/products/": """
                <html><head><title>Products Directory</title></head><body>
                  <nav><a href="/products/phones/">Phones</a><a href="/products/laptops/">Laptops</a></nav>
                  <a href="/products/item-100/">Item 100</a>
                  <a href="/products/item-101/">Item 101</a>
                  <a href="/products/item-102/">Item 102</a>
                </body></html>
            """,
            "/products/phones/": """
                <html><head><title>Phones</title></head><body>
                  <a href="/products/phones/p-201/">Phone 201</a>
                  <a href="/products/phones/p-202/">Phone 202</a>
                </body></html>
            """,
            "/products/laptops/": """
                <html><head><title>Laptops</title></head><body>
                  <a href="/products/laptops/l-301/">Laptop 301</a>
                </body></html>
            """,
            "/blog/": """
                <html><head><title>Blog Home</title></head><body>
                  <nav><a href="/blog/tech/">Tech</a><a href="/blog/life/">Life</a></nav>
                  <a href="/blog/tech/post-101.html">Post 101</a>
                  <a href="/blog/tech/post-102.html">Post 102</a>
                  <a href="/blog/life/post-201.html">Life Post 201</a>
                </body></html>
            """,
            "/blog/tech/": f"""
                <html><head><title>Tech Blog</title></head><body>
                  <a href="/blog/tech/post-101.html">Post 101</a>
                  <a href="/blog/tech/post-102.html">Post 102</a>
                  <a href="/blog/tech/post-103.html">Post 103</a>
                  {'<a href="/blog/tech/post-999.html">New Post 999</a>' if self.extra_blog_post else ''}
                </body></html>
            """,
            "/blog/life/": """
                <html><head><title>Life Blog</title></head><body>
                  <a href="/blog/life/post-201.html">Life Post 201</a>
                </body></html>
            """,
            "/docs/": """
                <html><head><title>Docs</title></head><body>
                  <nav><a href="/docs/api/">API Docs</a></nav>
                </body></html>
            """,
            "/docs/api/": """
                <html><head><title>API Reference</title></head><body>
                  <a href="/docs/api/auth/">Auth Guide</a>
                  <a href="/docs/api/endpoints/">Endpoints</a>
                </body></html>
            """,
            "/about/": "<html><head><title>About</title></head><body><p>About page</p></body></html>",
        }
        if p in pages:
            self._reply(pages[p])
            return
        if any(p.startswith(prefix) for prefix in ("/products/", "/blog/", "/docs/")):
            self._reply(f"<html><head><title>Detail {p}</title></head><body><h1>{p}</h1></body></html>")
            return
        self._reply("Not Found", status=404)


class TestScopeAndParser(unittest.TestCase):
    def test_registrable_domain(self):
        self.assertEqual(extract_registrable_domain("consumer.huawei.com"), "huawei.com")
        self.assertEqual(extract_registrable_domain("news.sina.com.cn"), "sina.com.cn")
        self.assertEqual(extract_registrable_domain("docs.python.org"), "python.org")
        self.assertEqual(extract_registrable_domain("127.0.0.1"), "127.0.0.1")

    def test_scope_modes(self):
        # Root mode: allows all paths on same host, rejects other subdomains
        p_root = ScopePolicy.from_url("https://consumer.huawei.com/de/community/", scope="root")
        self.assertEqual(p_root.domain_dir_name, "consumer.huawei.com")
        self.assertEqual(p_root.seed_urls[0], "https://consumer.huawei.com/")
        self.assertTrue(p_root.allows("https://consumer.huawei.com/en/phones/"))
        self.assertFalse(p_root.allows("https://developer.huawei.com/en/"))

        # Subdomain mode: allows apex and all subdomains under huawei.com
        p_sub = ScopePolicy.from_url("https://consumer.huawei.com/de/community/", scope="subdomain")
        self.assertEqual(p_sub.domain_dir_name, "huawei.com")
        self.assertTrue(p_sub.allows("https://developer.huawei.com/en/"))
        self.assertTrue(p_sub.allows("https://huawei.com/"))
        self.assertFalse(p_sub.allows("https://otherdomain.com/"))

        # Subpath mode: strict segment-boundary prefix
        p_path = ScopePolicy.from_url("https://consumer.huawei.com/de/community/", scope="subpath")
        self.assertEqual(p_path.domain_dir_name, "consumer.huawei.com")
        self.assertTrue(p_path.allows("https://consumer.huawei.com/de/community/details/topicId-123/"))
        self.assertFalse(p_path.allows("https://consumer.huawei.com/de/community-extra/"))
        self.assertFalse(p_path.allows("https://consumer.huawei.com/en/community/"))

    def test_classify_url_and_patterns(self):
        pol = ScopePolicy.from_url("https://consumer.huawei.com/de/community/", scope="subpath")
        c_topic = classify_url(
            "https://consumer.huawei.com/de/community/details/topicId-98765/",
            pol,
            depth=2,
            in_nav=False,
        )
        self.assertEqual(c_topic["page_type"], "detail")
        self.assertIn("topicId-{id}", c_topic["url_pattern"])
        self.assertFalse(c_topic["is_structure"])

        c_nav = classify_url(
            "https://consumer.huawei.com/de/community/phones/",
            pol,
            depth=1,
            in_nav=True,
        )
        self.assertEqual(c_nav["page_type"], "section")
        self.assertTrue(c_nav["is_structure"])

    def test_html_and_sitemap_parser(self):
        html = """
        <html><head><title>Demo</title></head><body>
          <nav><a href="/docs/">Docs</a></nav>
          <main><a href="/docs/item-1.html">Item 1</a></main>
        </body></html>
        """
        parsed = parse_html_page(html, "https://example.com/")
        self.assertEqual(parsed.best_title, "Demo")
        self.assertEqual(len(parsed.links), 2)
        self.assertTrue(parsed.links[0].in_nav)
        self.assertFalse(parsed.links[1].in_nav)

        rp, sitemaps = parse_robots_txt("User-agent: *\nSitemap: /sitemap.xml\n", "https://example.com/robots.txt")
        self.assertEqual(sitemaps, ["https://example.com/sitemap.xml"])
        self.assertTrue(rp.can_fetch("*", "https://example.com/docs/"))

        sm = parse_sitemap_bytes(
            b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://example.com/a</loc></url></urlset>'
        )
        self.assertEqual(sm["kind"], "urlset")
        self.assertEqual(len(sm["urls"]), 1)

    def test_env_loader(self):
        cfg = load_config()
        self.assertGreater(cfg.app_port, 0)
        self.assertIn(cfg.default_scope, ("root", "subdomain", "subpath"))

    def test_xlsx_filename_format(self):
        self.assertEqual(
            build_summary_xlsx_name("consumer.huawei.com", "https://consumer.huawei.com/de/community/", "subpath"),
            "consumer.huawei.com_de_community_summary.xlsx",
        )
        self.assertEqual(
            build_summary_xlsx_name("consumer.huawei.com", "https://consumer.huawei.com/de/community/", "root"),
            "consumer.huawei.com_summary.xlsx",
        )
        self.assertEqual(
            build_summary_xlsx_name("huawei.com", "https://consumer.huawei.com/de/community/", "subdomain"),
            "huawei.com_summary.xlsx",
        )


class TestIndependentTaskOutput(unittest.TestCase):
    def test_split_exports_stay_with_the_parent_task(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)
            manager = TaskManager(cfg)
            req = CrawlRequest("https://example.com/", scope="subdomain", export_xlsx=False)
            crawler = SiteCrawler("split", req, cfg)
            try:
                hosts = ["a.example.com", "b.example.com"]
                crawler.store.upsert_urls([{"url": f"https://{host}/", "host": host} for host in hosts])
                files = crawler.export_snapshot()["files"]
                folder = crawler.output_dir.name
                for host in hosts:
                    name = f"subdomains/{host}/urls.txt"
                    self.assertIn(name, [item["name"] for item in files])
                    self.assertIn(name, [item["name"] for item in manager.get_domain_overview(folder)["files"]])
                    self.assertEqual(manager.resolve_download_file(folder, name).read_text().strip(), f"https://{host}/")
                    self.assertFalse((Path(tmpdir) / host).exists())
            finally:
                crawler.close()

    def test_new_tasks_and_targeted_history_operations(self):
        host = "https://consumer.huawei.com"
        offer = host + "/de/offer/"
        community = host + "/de/community/"
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(output_dir=Path(tmpdir), export_xlsx=False)
            manager = TaskManager(cfg)

            def crawl(url, **options):
                req = CrawlRequest(url, use_sitemap=False, enable_site_adapters=False, discover_js_links=False,
                                   export_xlsx=False, workers=1, delay=0, **options)
                crawler = SiteCrawler("test", req, cfg)
                try:
                    with patch.object(crawler.client, "request", return_value=HttpResponse(
                        url, 200, "text/html", b"<title>Test</title>", {}
                    )):
                        snap = crawler.run_blocking()
                    self.assertEqual(snap.status, "completed", snap.error_message)
                    return snap
                finally:
                    crawler.close()

            first = crawl(offer)
            other = crawl(community)
            repeat = crawl(offer)
            names = {first.domain_dir_name, other.domain_dir_name, repeat.domain_dir_name}
            self.assertEqual(len(names), 3)
            self.assertEqual(names, {item["domain"] for item in manager.list_saved_domains()})
            self.assertEqual(repeat.cached_before_urls, 0)
            self.assertEqual(crawl(offer, cache_mode="supplement", cache_dir=first.domain_dir_name).cached_before_urls, 1)
            community_export = manager.resolve_download_file(other.domain_dir_name, "urls.txt")
            self.assertEqual(community_export.read_text().splitlines(), [community])
            with self.assertRaises(ValueError):
                crawl(offer, cache_mode="clear", cache_dir=other.domain_dir_name)
            reset = crawl(offer, cache_mode="clear", cache_dir=first.domain_dir_name)
            self.assertEqual(reset.output_dir, first.output_dir)
            self.assertEqual(reset.cached_before_urls, 0)
            self.assertEqual(community_export.read_text().splitlines(), [community])
            self.assertEqual(manager.get_domain_overview(repeat.domain_dir_name)["meta"]["cache_mode"], "new")

            # Host-only archives remain accessible after a service restart.
            archive = Path(tmpdir) / "consumer.huawei.com"
            Path(other.output_dir).rename(archive)
            self.assertEqual(manager.get_domain_overview(archive.name)["summary"]["entry_url"], community)
            # Simulate an old host-wide database containing an unrelated page AND queue item.
            from site_spider.storage import SiteUrlStore
            legacy = SiteUrlStore(archive / "site_urls.db")
            try:
                legacy.upsert_urls([{"url": offer, "host": "consumer.huawei.com", "path": "/de/offer/"}])
                legacy.enqueue_many([{"url": offer, "phase": "structure", "depth": 0, "priority": 0}])
            finally:
                legacy.close()
            separate = crawl(community, cache_mode="supplement")
            self.assertEqual(separate.cached_before_urls, 1)
            self.assertEqual(crawl(community, cache_mode="supplement", cache_dir=archive.name).output_dir, separate.output_dir)
            self.assertEqual(crawl(community, cache_mode="clear", cache_dir=archive.name).output_dir, separate.output_dir)
            self.assertEqual(manager.get_domain_overview(archive.name)["stats"]["discovered_urls"], 2)
            mx = crawl(host + "/mx/community/", cache_mode="supplement")
            self.assertEqual(mx.cached_before_urls, 0)
            self.assertEqual(mx.domain_dir_name, "consumer.huawei.com-mx-community")
            self.assertEqual(separate.domain_dir_name, "consumer.huawei.com-de-community")
            self.assertEqual(first.domain_dir_name, "consumer.huawei.com-de-offer")


class TestEndToEndServerAndPauseResume(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock_server = ThreadingHTTPServer(("127.0.0.1", 0), MockSiteHandler)
        cls.mock_port = cls.mock_server.server_address[1]
        cls.mock_thread = threading.Thread(target=cls.mock_server.serve_forever, daemon=True)
        cls.mock_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.mock_server.shutdown()
        cls.mock_server.server_close()

    def _http_json(self, base: str, path: str, method: str = "GET", payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_subpath_crawl_pause_resume_and_exports(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(
                app_host="127.0.0.1",
                app_port=0,
                output_dir=Path(tmpdir),
                default_delay=0.05,
                default_workers=2,
            )
            mgr = TaskManager(cfg)
            web_srv = create_server(cfg, mgr)
            web_port = web_srv.server_address[1]
            web_thread = threading.Thread(target=web_srv.serve_forever, daemon=True)
            web_thread.start()
            web_base = f"http://127.0.0.1:{web_port}"
            target_blog = f"http://127.0.0.1:{self.mock_port}/blog/"

            try:
                # 1. Check HTML landing page
                with urllib.request.urlopen(f"{web_base}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn("Site Spider", html)
                    self.assertIn("暂停抓取", html)

                # 2. Preview scope API
                prev = self._http_json(
                    web_base,
                    "/api/preview-scope",
                    method="POST",
                    payload={"url": target_blog, "scope": "subpath"},
                )
                self.assertEqual(prev["preview"]["subpath_prefix"], "/blog/")

                # 3. Start crawl in subpath mode
                start_res = self._http_json(
                    web_base,
                    "/api/tasks/start",
                    method="POST",
                    payload={
                        "url": target_blog,
                        "scope": "subpath",
                        "crawl_mode": "two_phase",
                        "workers": 2,
                        "delay": 0.08,
                        "max_pages": 100,
                    },
                )
                expected_domain_dir = start_res["task"]["domain_dir_name"]
                task_id = start_res["task"]["task_id"]

                # 4. Pause mid-flight!
                time.sleep(0.18)
                pause_res = self._http_json(web_base, f"/api/tasks/{task_id}/pause", method="POST")
                self.assertIn(pause_res["task"]["status"], ("pausing", "paused", "completed"))

                # Wait briefly to observe paused state if not already completed
                for _ in range(25):
                    st = self._http_json(web_base, f"/api/tasks/{task_id}/status")["task"]
                    if st["status"] in ("paused", "completed"):
                        break
                    time.sleep(0.1)

                if st["status"] == "paused":
                    # Verify paused export already generated files
                    self.assertTrue((Path(tmpdir) / expected_domain_dir / "summary.csv").exists())
                    # Resume!
                    res_resume = self._http_json(web_base, f"/api/tasks/{task_id}/resume", method="POST")
                    self.assertEqual(res_resume["task"]["status"], "running")

                # 5. Wait for completion
                final_task = None
                for _ in range(100):
                    st = self._http_json(web_base, f"/api/tasks/{task_id}/status")["task"]
                    if st["status"] == "completed":
                        final_task = st
                        break
                    time.sleep(0.15)
                self.assertIsNotNone(final_task, "Task did not complete in time")

                # Verify strictly scoped to /blog/ (no /products/ or /docs/ leaked!)
                urls_res = self._http_json(web_base, f"/api/tasks/{task_id}/urls?page=1&page_size=100")
                collected_urls = [u["url"] for u in urls_res["items"]]
                self.assertGreaterEqual(len(collected_urls), 6)
                for u in collected_urls:
                    self.assertIn("/blog/", u, f"Out-of-subpath URL leaked: {u}")

                # Verify main structure tree populated
                tree_res = self._http_json(web_base, f"/api/tasks/{task_id}/tree")["tree"]
                self.assertGreater(len(tree_res["nodes"]), 0)

                # Verify single-domain output directory files
                dom_dir = Path(tmpdir) / expected_domain_dir
                for fname in ("site_urls.db", "urls.txt", "urls.csv", "summary.csv", "summary.json", "structure_tree.json"):
                    self.assertTrue((dom_dir / fname).exists(), f"Missing exported file: {fname}")

                # Verify download endpoint works
                with urllib.request.urlopen(
                    f"{web_base}/api/domains/{expected_domain_dir}/download/urls.txt", timeout=5
                ) as dl:
                    content = dl.read().decode("utf-8")
                    self.assertIn("/blog/tech/post-103.html", content)

                # Verify root mode starting from /blog/ climbs to root / and collects /products/ & /docs/!
                root_start = self._http_json(
                    web_base,
                    "/api/tasks/start",
                    method="POST",
                    payload={
                        "url": target_blog,
                        "scope": "root",
                        "crawl_mode": "two_phase",
                        "workers": 3,
                        "delay": 0.02,
                        "max_pages": 100,
                        "reset_progress": True,
                    },
                )
                root_tid = root_start["task"]["task_id"]
                for _ in range(100):
                    st = self._http_json(web_base, f"/api/tasks/{root_tid}/status")["task"]
                    if st["status"] == "completed":
                        break
                    time.sleep(0.12)
                self.assertEqual(st["status"], "completed")
                root_urls = [
                    u["url"] for u in self._http_json(web_base, f"/api/tasks/{root_tid}/urls?page_size=200")["items"]
                ]
                self.assertTrue(any("/products/phones/p-201/" in u for u in root_urls))
                self.assertTrue(any("/docs/api/auth/" in u for u in root_urls))
                self.assertTrue(any("/blog/tech/post-103.html" in u for u in root_urls))
                self.assertFalse(any("external.example.org" in u for u in root_urls))
                self.assertFalse(any("logo.png" in u for u in root_urls))

                # Verify SSE stream emits snapshot + logs and closes cleanly on terminal status
                sse_events: list[str] = []
                with urllib.request.urlopen(f"{web_base}/api/tasks/{root_tid}/stream", timeout=5) as sse_resp:
                    for raw_line in sse_resp:
                        line = raw_line.decode("utf-8").strip()
                        if line.startswith("event:"):
                            sse_events.append(line.split(":", 1)[1].strip())
                self.assertIn("snapshot", sse_events)
                self.assertIn("logs_init", sse_events)
            finally:
                web_srv.shutdown()
                web_srv.server_close()

    def test_cache_supplement_vs_clear_and_charted_xlsx(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = AppConfig(
                app_host="127.0.0.1",
                app_port=0,
                output_dir=Path(tmpdir),
                default_delay=0.01,
                default_workers=2,
            )
            mgr = TaskManager(cfg)
            web_srv = create_server(cfg, mgr)
            web_port = web_srv.server_address[1]
            threading.Thread(target=web_srv.serve_forever, daemon=True).start()
            web_base = f"http://127.0.0.1:{web_port}"
            target_blog = f"http://127.0.0.1:{self.mock_port}/blog/"
            expected_xlsx = f"127.0.0.1_{self.mock_port}_blog_summary.xlsx"

            def wait_done(tid: str) -> dict:
                for _ in range(100):
                    st = self._http_json(web_base, f"/api/tasks/{tid}/status")["task"]
                    if st["status"] == "completed":
                        return st
                    time.sleep(0.08)
                self.fail(f"Task {tid} timed out")

            MockSiteHandler.extra_blog_post = False
            try:
                # 1. Initial crawl -> builds cache & <domain_url>_summary.xlsx
                r1 = self._http_json(
                    web_base,
                    "/api/tasks/start",
                    method="POST",
                    payload={"url": target_blog, "scope": "subpath", "delay": 0.01, "cache_mode": "supplement"},
                )
                t1 = wait_done(r1["task"]["task_id"])
                domain_dir = Path(t1["output_dir"])
                self.assertEqual(t1["xlsx_filename"], expected_xlsx)
                base_count = t1["discovered_urls"]
                self.assertGreaterEqual(base_count, 6)

                # Verify preview detects existing cache!
                prev = self._http_json(
                    web_base,
                    "/api/preview-scope",
                    method="POST",
                    payload={"url": target_blog, "scope": "subpath", "cache_mode": "supplement"},
                )["preview"]
                self.assertTrue(prev["cache_info"]["exists"])
                self.assertEqual(prev["cache_info"]["discovered_urls"], base_count)
                self.assertEqual(prev["xlsx_filename"], expected_xlsx)

                # 2. Publish a NEW article on the mock server and run SUPPLEMENT mode
                MockSiteHandler.extra_blog_post = True
                r2 = self._http_json(
                    web_base,
                    "/api/tasks/start",
                    method="POST",
                    payload={"url": target_blog, "scope": "subpath", "delay": 0.01, "cache_mode": "supplement"},
                )
                t2 = wait_done(r2["task"]["task_id"])
                self.assertEqual(t2["cache_mode"], "supplement")
                self.assertEqual(t2["cached_before_urls"], base_count)
                self.assertGreaterEqual(t2["newly_added_urls"], 1)
                self.assertEqual(t2["discovered_urls"], base_count + 1)

                urls_after_sup = [
                    u["url"] for u in self._http_json(web_base, f"/api/tasks/{t2['task_id']}/urls?page_size=100")["items"]
                ]
                self.assertTrue(any("post-999.html" in u for u in urls_after_sup))

                # Verify styled + charted Excel workbook if openpyxl is installed
                xlsx_path = domain_dir / expected_xlsx
                try:
                    from openpyxl import load_workbook

                    self.assertTrue(xlsx_path.exists(), f"Missing {xlsx_path}")
                    wb = load_workbook(xlsx_path)
                    self.assertEqual(wb.sheetnames, ["概览仪表盘", "栏目结构汇总", "URL明细"])
                    ws_dash = wb["概览仪表盘"]
                    self.assertEqual(len(ws_dash._charts), 3, "Expected Doughnut + Stacked Bar + Column charts")
                    self.assertEqual(wb["URL明细"].max_row - 1, base_count + 1)
                except ImportError:
                    pass

                # 3. Verify regenerate-summary API works directly from cache
                regen = self._http_json(
                    web_base,
                    f"/api/domains/{domain_dir.name}/regenerate-summary",
                    method="POST",
                )
                self.assertTrue(regen["ok"])

                # 4. Remove the extra post and run CLEAR cache mode -> wipes old cache completely
                MockSiteHandler.extra_blog_post = False
                r3 = self._http_json(
                    web_base,
                    "/api/tasks/start",
                    method="POST",
                    payload={"url": target_blog, "scope": "subpath", "delay": 0.01, "cache_mode": "clear"},
                )
                t3 = wait_done(r3["task"]["task_id"])
                self.assertEqual(t3["cache_mode"], "clear")
                self.assertEqual(t3["cached_before_urls"], 0)
                self.assertEqual(t3["discovered_urls"], base_count)
                urls_after_clear = [
                    u["url"] for u in self._http_json(web_base, f"/api/tasks/{t3['task_id']}/urls?page_size=100")["items"]
                ]
                self.assertFalse(any("post-999.html" in u for u in urls_after_clear))
            finally:
                MockSiteHandler.extra_blog_post = False
                web_srv.shutdown()
                web_srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
