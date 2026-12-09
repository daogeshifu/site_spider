"""Exercise the real HTTP routes and evidence contract with a deterministic origin."""

import gzip
import io
import json
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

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
    def test_menu_catalog_and_all_profile_routes(self):
        self.assertIn('href="/crawler-test"', call_route("/")[1])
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
                        {"platform": "google", "url": "http://localhost/"},
                        {"platform": "bing", "url": "file:///test"}):
            self.assertEqual(call_route("/api/crawler/test", payload)[0], 400)
        fetch.assert_not_called()
