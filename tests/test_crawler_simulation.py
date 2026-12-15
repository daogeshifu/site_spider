"""Exercise the real HTTP routes and evidence contract with a deterministic origin."""

import gzip
import io
import json
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from xml.etree.ElementTree import fromstring

from site_spider.config import AppConfig
from site_spider.simulation import network
from site_spider.simulation.catalog import BY_ID
from site_spider.simulation.runner import simulate
from site_spider.web.server import SpiderRequestHandler


HTML = "<html><head><title>产品目录</title></head><body><h1>产品目录</h1><a href='/one'>产品一</a></body></html>"
RULES = "User-agent: *\nDisallow: /private*\nAllow: /private/help$\nUser-agent: Google-Extended\nDisallow: /"


def origin(url, headers, timeout, limit=network.BODY_LIMIT):
    path = urlsplit(url).path
    status, mime, body, fields = 200, "text/html; charset=utf-8", HTML, {}
    if path == "/robots.txt":
        mime, body = "text/plain", RULES
    elif path == "/moved":
        status, fields, body = 302, {"location": "/private/a"}, ""
    elif path == "/limited":
        status, fields = 429, {"retry-after": "45"}
    elif path == "/part":
        status = 206
    elif path == "/image":
        mime, body = "image/png", "PNG"
    return network.Response(url, status, mime, body.encode(), {"content-type": mime, **fields}, headers, False)


def call_route(path, payload=None):
    method = "GET" if payload is None else "POST"
    data = b"" if payload is None else json.dumps(payload).encode()
    head = f"{method} {path} HTTP/1.0\r\nHost: test\r\nContent-Length: {len(data)}\r\n\r\n".encode()
    input_stream = io.BytesIO(head + data)
    output_stream = io.BytesIO()
    client = SimpleNamespace(makefile=lambda *_: input_stream, sendall=output_stream.write)
    SpiderRequestHandler(client, ("test", 0), SimpleNamespace(app_config=AppConfig()))
    head, body = output_stream.getvalue().split(b"\r\n\r\n", 1)
    return int(head.split(b" ", 2)[1]), body.decode()


class TestCrawlerSimulation(unittest.TestCase):
    def test_shared_navigation(self):
        for path, current in (
            ("/", "站点爬取"), ("/index.html", "站点爬取"),
            ("/crawler-test", "爬虫模拟"), ("/crawler-test/openai", "爬虫模拟"),
            ("/api-doc", "API 文档"), ("/api-doc/", "API 文档"),
        ):
            with self.subTest(path=path):
                status, page = call_route(path)
                self.assertEqual(status, 200)
                nav = fromstring(page[page.index("<nav "):page.index("</nav>") + len("</nav>")])
                links = [("".join(a.itertext()).strip(), a) for a in nav.findall("a")]
                home = "#workspace" if current == "站点爬取" else "/"
                self.assertEqual([(label, a.get("href")) for label, a in links], [
                    ("站点审计", "http://101.33.118.104:8023/"), ("站点爬取", home),
                    ("爬虫模拟", "/crawler-test"), ("API 文档", "/api-doc"),
                ])
                self.assertEqual([label for label, a in links if a.get("aria-current") == "page"], [current])
                audit = links[0][1]
                self.assertEqual(audit.get("target"), "_blank")
                self.assertIn("noopener", audit.get("rel", "").split())
                if current == "站点爬取":
                    for anchor in ("workspace", "crawl-config", "liveResultSection"):
                        self.assertIn(f'id="{anchor}"', page)

    def test_menu_catalog_and_all_profile_routes(self):
        status, catalog = call_route("/crawler-test?url=https%3A%2F%2Fexample.org%2F")
        self.assertEqual(status, 200)
        self.assertEqual(catalog.count('class="platform-link"'), len(BY_ID))
        for slug, platform in BY_ID.items():
            path = "/crawler-test/" + slug
            self.assertIn(path + "?url=https%3A%2F%2Fexample.org%2F", catalog)
            status, page = call_route(path)
            self.assertEqual(status, 200)
            self.assertEqual('id="panel-render"' in page, platform.render is not None)
            self.assertIn(platform.agents[0].token, page)
        self.assertEqual(call_route("/crawler-test/missing")[0], 404)
        page = call_route("/crawler-test/openai?agent=GPTBot&url=https%3A%2F%2Fexample.org%2Fdoc")[1]
        self.assertIn('<option value="GPTBot" selected', page)
        self.assertIn('value="https://example.org/doc"', page)

    def test_http_reader_uses_public_endpoint_and_bounds_decompression(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        compressed = gzip.compress(b"abcdef" * 500)
        header = f"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: {len(compressed)}\r\n\r\n"
        right.sendall(header.encode() + compressed)
        endpoint = ("93.184.216.34", 8080)
        records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", endpoint)]
        with patch.object(socket, "getaddrinfo", return_value=records), \
             patch.object(socket, "create_connection", return_value=left) as connect:
            response = network.get("http://example.org:8080/doc", {"User-Agent": "GPTBot"}, 5, 100)
        connect.assert_called_once_with(endpoint, 5)
        self.assertEqual(len(response.body), 100)
        self.assertTrue(response.truncated)
        sent = right.recv(4096)
        self.assertIn(b"GET /doc HTTP/1.1", sent)
        self.assertIn(b"Host: example.org:8080", sent)

    @patch.object(network, "get", side_effect=origin)
    def test_selected_identity_and_actual_content(self, fetch):
        status, body = call_route("/api/crawler/test", {"url": "example.org", "platform": "openai", "agent": "GPTBot"})
        self.assertEqual(status, 200)
        result = json.loads(body)["result"]
        self.assertNotIn("render", result)
        self.assertEqual(result["agent"], "GPTBot")
        self.assertEqual(result["spider"]["content"]["title"], "产品目录")
        self.assertEqual(result["spider"]["content"]["internal_link_count"], 1)
        self.assertEqual(result["spider"]["raw_html"], HTML)
        self.assertIn("GPTBot", fetch.call_args.args[1]["User-Agent"])
        simulate("example.org/part", "openai", "OAI-SearchBot")
        self.assertIn("robots.txt", fetch.call_args_list[-2].args[1]["User-Agent"])
        self.assertNotIn("robots.txt", fetch.call_args.args[1]["User-Agent"])
        slack = simulate("example.org/part", "slack")
        self.assertEqual(slack["spider"]["request"]["status_code"], 206)
        self.assertIn("Range", fetch.call_args.args[1])

    @patch.object(network, "get", side_effect=origin)
    def test_rules_checked_before_redirect_and_separate_content_permission(self, fetch):
        result = simulate("example.org/moved", "google")
        self.assertEqual(result["spider"]["status"], "skipped")
        self.assertFalse(result["spider"]["robots"]["allowed"])
        self.assertEqual(result["spider"]["observed_responses"][0]["status_code"], 302)
        self.assertEqual(result["render"]["status"], "skipped")
        self.assertEqual([urlsplit(c.args[0]).path for c in fetch.call_args_list], ["/robots.txt", "/moved"])
        allowed = simulate("example.org/private/help", "gemini")["spider"]["robots"]
        self.assertTrue(allowed["allowed"])
        self.assertFalse(allowed["content_use"]["allowed"])

    @patch.object(network, "get", side_effect=origin)
    def test_http_error_and_non_html_skip_render(self, fetch):
        limited = simulate("example.org/limited", "bing")
        self.assertEqual(limited["spider"]["request"]["retry_after"], "45")
        self.assertEqual(limited["spider"]["status"], "failed")
        self.assertEqual(limited["render"]["status"], "skipped")
        binary = simulate("example.org/image", "baidu")
        self.assertIsNone(binary["spider"]["raw_html"])
        self.assertEqual(binary["render"]["status"], "skipped")

    @patch.object(network, "get", side_effect=origin)
    def test_chromium_result_and_unavailable_runtime_preserve_raw(self, fetch):
        rendered = {"status": "passed", "rendered_content": {"body_text_length": 120}}
        with patch("site_spider.simulation.renderer.capture", return_value=rendered) as capture:
            result = simulate("example.org", "baidu")
            self.assertEqual(capture.call_args.args[1].token, "Baiduspider-render")
            self.assertEqual(result["render"]["comparison"]["body_text_delta"],
                             120 - result["spider"]["content"]["body_text_length"])
        with patch("site_spider.simulation.renderer.capture", return_value={"status": "skipped", "reason": "运行时不可用"}):
            result = simulate("example.org", "google")
            self.assertEqual(result["spider"]["status"], "passed")
            self.assertEqual(result["render"]["status"], "skipped")

    def test_installed_chromium_executes_page_script(self):
        def with_script(url, headers, timeout, limit=network.BODY_LIMIT):
            response = origin(url, headers, timeout, limit)
            path = urlsplit(url).path
            if path == "/doc":
                response.body = HTML.replace("</body>", '<script src="/render.js"></script></body>').encode()
            elif path == "/render.js":
                response.headers["content-type"] = "text/javascript"
                response.body = b'document.title = "Rendered"; document.body.append(document.createElement("h1"));'
            return response

        with patch.object(network, "get", side_effect=with_script):
            result = simulate("https://example.org/doc", "google")
        render = result["render"]
        if render["status"] == "skipped":
            self.skipTest(render["reason"])
        self.assertEqual(render["status"], "passed")
        self.assertEqual(result["spider"]["content"]["h1_count"], 1)
        self.assertEqual(render["rendered_content"]["h1_count"], 2)
        self.assertEqual(render["rendered_content"]["title"], "Rendered")
        self.assertIn("Rendered", render["rendered_html"]["html"])

    @patch.object(network, "get", side_effect=network.FetchError("连接超时"))
    def test_uncertain_policy_stops_before_fetch(self, fetch):
        result = simulate("example.org", "openai")["spider"]
        self.assertIsNone(result["robots"]["allowed"])
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(fetch.call_count, 1)

    @patch.object(network, "get")
    def test_invalid_input_does_not_make_requests(self, fetch):
        for payload in ({"platform": "unknown", "url": "example.org"},
                        {"platform": "openai", "agent": "wrong", "url": "example.org"},
                        {"platform": "openai", "agent": "both", "url": "example.org"},
                        {"platform": "google", "url": "http://localhost/"},
                        {"platform": "bing", "url": "file:///test"}):
            self.assertEqual(call_route("/api/crawler/test", payload)[0], 400)
        fetch.assert_not_called()

    def test_dual_device_profiles_for_google_bing_baidu(self):
        status, catalog = call_route("/crawler-test")
        self.assertEqual(status, 200)
        self.assertEqual(catalog.count("PC / MB 双端"), 3)

        for slug, token in (("google", "Googlebot"), ("bing", "bingbot"), ("baidu", "Baiduspider")):
            platform = BY_ID[slug]
            self.assertTrue(platform.has_dual_device)
            desktop, mobile = platform.dual_agents()
            self.assertEqual(desktop.token, token)
            self.assertEqual(mobile.token, token)
            self.assertFalse(desktop.mobile)
            self.assertTrue(mobile.mobile)
            self.assertNotIn("Mobile", desktop.user_agent)
            self.assertIn("Mobile", mobile.user_agent)
            self.assertEqual(desktop.viewport, {"width": 1280, "height": 800})
            self.assertEqual(mobile.viewport, {"width": 412, "height": 915})
            self.assertIs(platform.agent("pc"), desktop)
            self.assertIs(platform.agent("mb"), mobile)
            self.assertIs(platform.agent(desktop.id), desktop)
            self.assertIs(platform.agent(mobile.id), mobile)
            self.assertIsNotNone(platform.agent(token))

            pc_render = platform.render_for(desktop)
            mb_render = platform.render_for(mobile)
            self.assertFalse(pc_render.mobile)
            self.assertTrue(mb_render.mobile)
            self.assertNotIn("Mobile", pc_render.user_agent)
            self.assertIn("Mobile", mb_render.user_agent)

            status, default_page = call_route(f"/crawler-test/{slug}")
            self.assertEqual(status, 200)
            self.assertIn('<option value="both" selected', default_page)
            self.assertIn(f'value="{desktop.id}"', default_page)
            self.assertIn(f'value="{mobile.id}"', default_page)

            status, pc_page = call_route(f"/crawler-test/{slug}?agent={desktop.id}")
            self.assertEqual(status, 200)
            self.assertIn(f'<option value="{desktop.id}" selected', pc_page)

    def test_dual_mode_simulation_and_difference_detection(self):
        pc_html = (
            "<html><head><title>桌面版目录</title><link rel='canonical' href='https://example.org/adaptive'></head>"
            "<body><h1>桌面主标题</h1><p>桌面端展示完整产品介绍与参数表格</p>"
            "<a href='/a'>A</a><a href='/b'>B</a></body></html>"
        )
        mb_html = (
            "<html><head><title>移动版目录</title><link rel='canonical' href='https://example.org/adaptive'></head>"
            "<body><h1>移动主标题</h1><h1>补充标题</h1><p>移动端精简正文</p><a href='/a'>A</a></body></html>"
        )

        def adaptive_origin(url, headers, timeout, limit=network.BODY_LIMIT):
            path = urlsplit(url).path
            if path == "/robots.txt":
                return network.Response(url, 200, "text/plain", b"User-agent: *\nAllow: /\n",
                                        {"content-type": "text/plain"}, headers, False)
            is_mobile_ua = "Mobile" in headers.get("User-Agent", "")
            body = mb_html if is_mobile_ua else pc_html
            return network.Response(url, 200, "text/html; charset=utf-8", body.encode(),
                                    {"content-type": "text/html; charset=utf-8"}, headers, False)

        for slug in ("google", "bing", "baidu"):
            rendered_agents = []

            def fake_capture(url, render_agent, policy, timeout):
                rendered_agents.append((render_agent.device, render_agent.token, render_agent.mobile, render_agent.user_agent))
                return {"status": "skipped", "reason": "测试跳过渲染"}

            with patch.object(network, "get", side_effect=adaptive_origin), \
                 patch("site_spider.simulation.renderer.capture", side_effect=fake_capture):
                status, body = call_route("/api/crawler/test", {"url": "example.org/adaptive", "platform": slug, "agent": "both"})

            self.assertEqual(status, 200)
            result = json.loads(body)["result"]
            self.assertEqual(result["mode"], "dual")
            self.assertEqual([v["device"] for v in result["variants"]], ["desktop", "mobile"])
            pc_variant, mb_variant = result["variants"]
            self.assertEqual(pc_variant["spider"]["content"]["title"], "桌面版目录")
            self.assertEqual(mb_variant["spider"]["content"]["title"], "移动版目录")
            self.assertNotIn("Mobile", pc_variant["spider"]["request"]["headers"]["User-Agent"])
            self.assertIn("Mobile", mb_variant["spider"]["request"]["headers"]["User-Agent"])

            comp = result["comparison"]
            self.assertTrue(comp["same_spider_status"])
            self.assertTrue(comp["same_status_code"])
            self.assertTrue(comp["same_canonical"])
            self.assertFalse(comp["same_title"])
            self.assertEqual(comp["h1_delta"], 1)
            self.assertEqual(comp["internal_link_delta"], -1)
            self.assertLess(comp["body_text_delta"], 0)
            self.assertIn("页面标题不同", comp["differences"])
            self.assertIn("H1 数量不同", comp["differences"])

            by_device = {entry[0]: entry for entry in rendered_agents}
            self.assertFalse(by_device["desktop"][2])
            self.assertTrue(by_device["mobile"][2])
            if slug == "baidu":
                self.assertEqual(by_device["desktop"][1], "Baiduspider-render")
                self.assertEqual(by_device["mobile"][1], "Baiduspider-render")
                self.assertIn("iPhone", by_device["mobile"][3])

    def test_dual_mode_chromium_renders_desktop_and_mobile_viewports(self):
        def viewport_origin(url, headers, timeout, limit=network.BODY_LIMIT):
            path = urlsplit(url).path
            if path == "/robots.txt":
                return network.Response(url, 200, "text/plain", b"User-agent: *\nAllow: /\n",
                                        {"content-type": "text/plain"}, headers, False)
            html = (
                "<html><head><meta name='viewport' content='width=device-width, initial-scale=1'>"
                "<title>Initial</title></head><body><h1>Demo</h1>"
                "<script>document.title = 'vw:' + window.innerWidth;</script></body></html>"
            )
            return network.Response(url, 200, "text/html; charset=utf-8", html.encode(),
                                    {"content-type": "text/html; charset=utf-8"}, headers, False)

        with patch.object(network, "get", side_effect=viewport_origin):
            result = simulate("https://example.org/vw", "google", "both")
        pc, mb = result["variants"]
        if pc["render"]["status"] == "skipped":
            self.skipTest(pc["render"]["reason"])
        self.assertEqual(pc["render"]["status"], "passed")
        self.assertEqual(mb["render"]["status"], "passed")
        self.assertEqual(pc["render"]["rendered_content"]["title"], "vw:1280")
        self.assertEqual(mb["render"]["rendered_content"]["title"], "vw:412")
        self.assertFalse(result["comparison"]["same_title"])
        self.assertEqual(result["comparison"]["content_basis"], "rendered")

    def test_fake_ip_policy_and_ssrf_boundaries(self):
        self.assertTrue(AppConfig(app_host="127.0.0.1").effective_simulation_allow_fake_ip)
        self.assertTrue(AppConfig(app_host="localhost").effective_simulation_allow_fake_ip)
        self.assertFalse(AppConfig(app_host="0.0.0.0").effective_simulation_allow_fake_ip)
        self.assertFalse(AppConfig(app_host="127.0.0.1", simulation_allow_fake_ip=False).effective_simulation_allow_fake_ip)
        self.assertTrue(AppConfig(app_host="0.0.0.0", simulation_allow_fake_ip=True).effective_simulation_allow_fake_ip)

        # Literal Fake-IP URLs are always rejected even when allow_fake_ip=True.
        with self.assertRaises(ValueError):
            network.public_url("http://198.18.0.125/")

        fake_records = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("198.18.0.125", 80))]
        # Default strict mode blocks Fake-IP.
        with patch.object(socket, "getaddrinfo", return_value=fake_records):
            with self.assertRaises(network.FetchError):
                network.get("http://example.org/doc", {"User-Agent": "Googlebot"}, 5)

        # When allow_fake_ip=True, a public domain resolved to Fake-IP connects cleanly.
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        right.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")
        with patch.object(socket, "getaddrinfo", return_value=fake_records), \
             patch.object(socket, "create_connection", return_value=left) as connect, \
             network.use_options(allow_fake_ip=True):
            resp = network.get("http://example.org/doc", {"User-Agent": "Googlebot"}, 5)
        connect.assert_called_once_with(("198.18.0.125", 80), 5)
        self.assertEqual(resp.body, b"ok")

        # True private/loopback/metadata IPs remain strictly blocked even with allow_fake_ip=True.
        for blocked_ip in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "::1", "fe80::1"):
            family = socket.AF_INET6 if ":" in blocked_ip else socket.AF_INET
            endpoint = (blocked_ip, 80, 0, 0) if family == socket.AF_INET6 else (blocked_ip, 80)
            records = [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", endpoint)]
            with patch.object(socket, "getaddrinfo", return_value=records), \
                 network.use_options(allow_fake_ip=True):
                with self.assertRaises(network.FetchError, msg=f"Should block {blocked_ip}"):
                    network.get("http://example.org/doc", {"User-Agent": "Googlebot"}, 5)

    def test_dual_mode_propagates_network_options_to_workers(self):
        seen_flags = []

        def fake_get(url, headers, timeout, limit=network.BODY_LIMIT):
            seen_flags.append(network._OPTIONS.get().allow_fake_ip)
            return origin(url, headers, timeout, limit)

        with patch.object(network, "get", side_effect=fake_get), \
             patch("site_spider.simulation.renderer.capture", return_value={"status": "skipped", "reason": "skip"}):
            result = simulate("https://example.org/", "google", "both", allow_fake_ip=True)
        self.assertEqual(result["mode"], "dual")
        self.assertTrue(seen_flags and all(seen_flags))
