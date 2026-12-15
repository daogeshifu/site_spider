"""Public reference pages and authenticated APIs, exercised without network sockets."""

import io
import json
import re
import tempfile
import unittest
from dataclasses import fields
from http.client import parse_headers
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from site_spider.config import AppConfig
from site_spider.http_client import HttpResponse, ResilientHttpClient
from site_spider.models import CrawlRequest
from site_spider.runtime import network
from site_spider.simulation.catalog import BY_ID
from site_spider.task_manager import TaskManager
from site_spider.web.api_doc import openapi_spec
from site_spider.web.server import SpiderRequestHandler


def request_api(path="/api/crawler/platforms", method="GET", *, secret="", authorization="", manager=None, payload=None):
    body = json.dumps(payload).encode() if payload is not None else b""
    request = f"{method} {path} HTTP/1.0\r\nHost: test\r\n"
    if authorization:
        request += f"Authorization: {authorization}\r\n"
    request += f"Content-Length: {len(body)}\r\n\r\n"
    incoming = io.BytesIO(request.encode() + body)
    outgoing = io.BytesIO()
    client = SimpleNamespace(makefile=lambda *_: incoming, sendall=outgoing.write)
    server = SimpleNamespace(app_config=manager.app_config if manager else AppConfig(app_auth_token=secret), manager=manager)
    SpiderRequestHandler(client, ("test", 0), server)
    outgoing.seek(0)
    status = int(outgoing.readline().split()[1])
    return status, parse_headers(outgoing), outgoing.read()


class TestCrawlerCatalogAPI(unittest.TestCase):
    def test_catalog_matches_simulation_defaults_and_choices(self):
        status, headers, body = request_api()
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "application/json")
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual([row["id"] for row in payload["platforms"]], list(BY_ID))
        for row in payload["platforms"]:
            platform = BY_ID[row["id"]]
            with self.subTest(platform=platform.id):
                self.assertEqual(row["name"], platform.name)
                self.assertEqual(row["group"], platform.group)
                self.assertEqual(row["identity"], platform.identity)
                self.assertEqual(row["default_agent"], platform.agent(None).id)
                self.assertEqual(row["supports_dual"], platform.dual_agents() is not None)
                self.assertEqual([item["id"] for item in row["agents"]], [a.id for a in platform.agents])
                for item in row["agents"]:
                    agent = platform.agent(item["id"])
                    self.assertEqual(item["purpose"], agent.purpose)
                    self.assertEqual(item["device"], agent.device)
                    self.assertEqual(item["supports_render"], platform.render_for(agent) is not None)
                    self.assertNotIn("page_headers", item)
                    self.assertNotIn("user_agent", item)

    def test_catalog_honors_auth_and_head(self):
        for auth, expected in (("", 401), ("Bearer wrong", 401), ("Bearer catalog-secret", 200)):
            with self.subTest(auth=auth):
                status, headers, body = request_api(secret="catalog-secret", authorization=auth)
                self.assertEqual(status, expected)
                self.assertNotIn(b"catalog-secret", body)
                if status == 401:
                    self.assertTrue(json.loads(body)["auth_required"])
                else:
                    self.assertTrue(json.loads(body)["platforms"])
                head_status, head_headers, head_body = request_api(method="HEAD", secret="catalog-secret", authorization=auth)
                self.assertEqual(head_status, status)
                self.assertEqual(head_headers["Content-Length"], str(len(body)))
                self.assertEqual(head_headers["Content-Type"], headers["Content-Type"])
                self.assertEqual(head_body, b"")


class TestApiDocs(unittest.TestCase):
    def test_public_docs_and_assets_with_protected_api(self):
        for path in ("/api-doc", "/api-doc/", "/openapi.json", "/static/api-doc.css", "/static/api-doc.js"):
            with self.subTest(path=path):
                status, headers, body = request_api(path, secret="private-for-test")
                self.assertEqual(status, 200)
                self.assertNotIn(b"private-for-test", body)
                self.assertTrue(body)
                head_status, head_headers, head = request_api(path, "HEAD", secret="private-for-test")
                self.assertEqual(head_status, 200)
                self.assertEqual(head_headers["Content-Length"], str(len(body)))
                self.assertEqual(head, b"")
                if path.startswith("/api-doc"):
                    self.assertEqual(headers.get_content_type(), "text/html")
                    for key in ("/api/tasks/start", "/api/crawler/test", "/static/api-doc.js", "/openapi.json"):
                        self.assertIn(key, body.decode())
        for path, methods in openapi_spec()["paths"].items():
            for method in methods:
                status, _, _ = request_api(path, method.upper(), secret="private-for-test")
                self.assertEqual(status, 200 if path == "/api/health" else 401, path)

    def test_spec_matches_models_and_route_parameters(self):
        _, _, body = request_api("/openapi.json")
        spec = json.loads(body)
        paths = spec["paths"]
        ids = set()
        for path, methods in paths.items():
            for operation in methods.values():
                self.assertNotIn(operation["operationId"], ids)
                ids.add(operation["operationId"])
                self.assertEqual(set(re.findall(r"\{(\w+)\}", path)), {
                    param["name"] for param in operation["parameters"] if param["in"] == "path" and param["required"]
                })
                response = operation["responses"]["200"]
                self.assertTrue(response["description"])
                if "application/json" in response["content"]:
                    self.assertTrue(response["content"]["application/json"]["example"]["ok"])
        self.assertIn("text/event-stream", paths["/api/tasks/{task_id}/stream"]["get"]["responses"]["200"]["content"])
        self.assertNotIn("/api/domains/{domain}/delete", paths)
        for component in re.findall(r'"#/components/schemas/(\w+)"', body.decode()):
            self.assertIn(component, spec["components"]["schemas"])
        crawl = paths["/api/tasks/start"]["post"]["requestBody"]["content"]["application/json"]
        self.assertEqual(set(crawl["schema"]["properties"]), {f.name for f in fields(CrawlRequest)})
        self.assertEqual(crawl["example"]["cache_mode"], "new")
        sim = paths["/api/crawler/test"]["post"]["requestBody"]["content"]["application/json"]
        self.assertEqual(sim["schema"]["properties"]["platform"]["enum"], list(BY_ID))

    def test_documented_examples_against_handlers(self):
        def example(path):
            return openapi_spec()["paths"][path]["post"]["requestBody"]["content"]["application/json"]["example"]

        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(AppConfig(
                output_dir=Path(tmp), use_sitemap=False, discover_js_links=False, export_xlsx=False, default_delay=0,
            ))
            try:
                def call(path, *, post=False):
                    status, _, data = request_api(path, "POST" if post else "GET", manager=manager,
                                                  payload=example(path) if post else None)
                    self.assertEqual(status, 200, data)
                    return json.loads(data)

                preview = call("/api/preview-scope", post=True)["preview"]
                self.assertFalse(preview["cache_info"]["exists"])
                page = HttpResponse("https://example.com/", 200, "text/html", b"<h1>Example</h1>", {})
                with patch.object(ResilientHttpClient, "request", return_value=page):
                    task = call("/api/tasks/start", post=True)["task"]
                    key = task["task_id"]
                    manager.get_task(key).wait_finished(timeout=5)
                self.assertEqual(call(f"/api/tasks/{key}/status")["task"]["status"], "completed")
                self.assertEqual(call(f"/api/tasks/{key}/urls")["total"], 1)
                directory = task["domain_dir_name"]
                files = call(f"/api/domains/{directory}/overview")["files"]
                self.assertIn("urls.csv", [item["name"] for item in files])
                status, headers, csv = request_api(f"/api/domains/{directory}/download/urls.csv", manager=manager)
                self.assertEqual(status, 200)
                self.assertIn("attachment", headers["Content-Disposition"])
                self.assertIn(b"https://example.com/", csv)

                with patch.object(network, "get", return_value=network.Response(
                    page.url, 200, page.content_type, page.body, {}, {}, False,
                )):
                    result = call("/api/crawler/test", post=True)["result"]
                self.assertEqual(result["agent_id"], "OAI-SearchBot")
                self.assertEqual(result["spider"]["status"], "passed")
            finally:
                manager.shutdown()
