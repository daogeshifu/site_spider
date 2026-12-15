"""Zero-dependency multi-threaded HTTP server providing HTML UI, REST API, SSE stream, auth, and streaming downloads."""

from __future__ import annotations

import hmac
import json
import mimetypes
import queue
import shutil
import threading
import urllib.parse
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..adapters import list_adapters
from ..config import AppConfig
from ..exporter import build_summary_xlsx_name
from ..models import CrawlRequest
from ..scope import ScopePolicy
from ..simulation.catalog import BY_ID, list_platforms
from ..simulation.runner import simulate
from ..task_manager import TaskManager
from ..task_output import find_task_cache, preview_new_folder
from .api_doc import openapi_spec
from .crawler_views import crawler_page
from .views import render_page

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
_AUTH_COOKIE_NAME = "site_spider_token"
_STREAM_CHUNK_BYTES = 64 * 1024


class SpiderHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], app_config: AppConfig, manager: TaskManager) -> None:
        self.app_config = app_config
        self.manager = manager
        self.simulation_sem = threading.BoundedSemaphore(max(1, int(app_config.simulation_max_concurrency or 4)))
        self._conn_sem = threading.BoundedSemaphore(64)
        super().__init__(server_address, SpiderRequestHandler)

    def process_request_thread(self, request, client_address) -> None:
        if not self._conn_sem.acquire(timeout=5.0):
            try:
                request.close()
            except Exception:
                pass
            return
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


class SpiderRequestHandler(BaseHTTPRequestHandler):
    server: SpiderHTTPServer

    def setup(self) -> None:
        super().setup()
        setter = getattr(self.connection, "settimeout", None)
        if callable(setter):
            try:
                setter(30.0)
            except Exception:
                pass

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.app_config.app_debug:
            super().log_message(format, *args)

    # ---------------- Auth Helpers ----------------

    def _extract_token(self, qs: dict[str, list[str]]) -> tuple[str, bool]:
        """Return (token, from_query) from Authorization header, X-API-Token, cookie, or query string."""
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip(), False
        hdr_tok = (self.headers.get("X-API-Token") or "").strip()
        if hdr_tok:
            return hdr_tok, False
        raw_cookie = self.headers.get("Cookie") or ""
        if raw_cookie:
            cookie: SimpleCookie = SimpleCookie()
            try:
                cookie.load(raw_cookie)
                morsel = cookie.get(_AUTH_COOKIE_NAME)
                if morsel and morsel.value:
                    return morsel.value.strip(), False
            except Exception:
                pass
        q_vals = qs.get("token")
        if q_vals and q_vals[0].strip():
            return q_vals[0].strip(), True
        return "", False

    def _require_auth(self, qs: dict[str, list[str]]) -> bool:
        expected = (getattr(self.server.app_config, "app_auth_token", "") or "").strip()
        if not expected:
            return True
        provided, _ = self._extract_token(qs)
        if provided and hmac.compare_digest(provided, expected):
            return True
        self._send_json(
            {"ok": False, "error": "需要认证，请提供有效的访问令牌", "auth_required": True},
            status=401,
            head_only=self.command == "HEAD",
        )
        return False

    # ---------------- Response Helpers ----------------

    def _send_json(
        self,
        payload: Any,
        status: int = 200,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status=status)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 2 * 1024 * 1024))
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            raise ValueError(f"JSON 请求体格式错误: {exc}") from exc

    def _send_html(self, page: str, *, head_only: bool) -> None:
        body = page.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _serve_file(self, path: Path, as_attachment: bool = False, head_only: bool = False) -> None:
        if not path.is_file():
            self._send_error_json(404, "文件不存在")
            return
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            if path.suffix == ".js":
                ctype = "application/javascript"
            elif path.suffix == ".css":
                ctype = "text/css"
            elif path.suffix == ".json":
                ctype = "application/json"
            elif path.suffix == ".csv":
                ctype = "text/csv"
            elif path.suffix == ".xlsx":
                ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            else:
                ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"

        file_size = path.stat().st_size
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(file_size))
        if as_attachment:
            encoded_name = urllib.parse.quote(path.name)
            self.send_header(
                "Content-Disposition",
                f"attachment; filename=\"{path.name}\"; filename*=UTF-8''{encoded_name}",
            )
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if head_only:
            return
        with path.open("rb") as fh:
            shutil.copyfileobj(fh, self.wfile, length=_STREAM_CHUNK_BYTES)

    # ---------------- HEAD / GET / DELETE / POST Routing ----------------

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get(head_only=True)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get(head_only=False)

    def _handle_get(self, *, head_only: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        def q_str(key: str, default: str = "") -> str:
            vals = qs.get(key)
            return vals[0] if vals else default

        def q_int(key: str, default: int) -> int:
            try:
                return int(q_str(key, str(default)))
            except ValueError:
                return default

        def q_bool(key: str) -> bool:
            return q_str(key, "").lower() in ("1", "true", "yes", "on")

        try:
            # Zero-I/O health endpoint (always accessible for container healthchecks)
            if path in ("/healthz", "/api/health"):
                self._send_json({"ok": True, "status": "healthy"}, head_only=head_only)
                return

            # UI & Static assets
            if path in ("/", "/index.html"):
                self._send_html(render_page("index.html"), head_only=head_only)
                return
            if path in ("/api-doc", "/api-doc/"):
                self._send_html(render_page("api-doc.html"), head_only=head_only)
                return
            if path == "/openapi.json":
                self._send_json(openapi_spec(), head_only=head_only)
                return
            if path.rstrip("/") == "/crawler-test" or path.startswith("/crawler-test/"):
                slug = path.rstrip("/")[len("/crawler-test"):].lstrip("/")
                if slug and slug not in BY_ID:
                    self._send_error_json(404, "未找到该爬虫平台")
                    return
                page = crawler_page(BY_ID.get(slug), q_str("url")[:8192], q_str("agent"))
                self._send_html(page, head_only=head_only)
                return
            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                if ".." in rel or rel.startswith("/"):
                    self._send_error_json(400, "非法静态文件路径")
                    return
                self._serve_file(STATIC_DIR / rel, head_only=head_only)
                return

            if not self._require_auth(qs):
                return

            if path == "/api/crawler/platforms":
                self._send_json({"ok": True, "platforms": list_platforms()}, head_only=head_only)
                return

            # Config & Domains
            if path == "/api/config":
                self._send_json(
                    {
                        "ok": True,
                        "config": self.server.app_config.to_public_dict(),
                        "adapters": list_adapters(),
                        "scoped_task_folders": True,
                        "active_task": self.server.manager.get_active_snapshot(),
                        "domains": self.server.manager.list_saved_domains(),
                    },
                    head_only=head_only,
                )
                return

            if path == "/api/domains":
                self._send_json(
                    {"ok": True, "domains": self.server.manager.list_saved_domains()},
                    head_only=head_only,
                )
                return

            if path == "/api/tasks/active":
                task = self.server.manager.get_task()
                if not task:
                    self._send_json({"ok": True, "task": None, "logs": []}, head_only=head_only)
                    return
                self._send_json(
                    {"ok": True, "task": task.snapshot().to_dict(), "logs": task.get_logs(250)},
                    head_only=head_only,
                )
                return

            # /api/tasks/<task_id>/<action>
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks":
                task_id, action = parts[2], parts[3]
                task = self.server.manager.get_task(task_id)
                if not task:
                    self._send_error_json(404, f"任务不存在: {task_id}")
                    return

                if action == "status":
                    self._send_json(
                        {
                            "ok": True,
                            "task": task.snapshot().to_dict(),
                            "logs": task.get_logs(250),
                        },
                        head_only=head_only,
                    )
                    return
                if action == "tree":
                    self._send_json({"ok": True, "tree": task.store.get_structure_tree()}, head_only=head_only)
                    return
                if action == "urls":
                    res = task.store.query_urls(
                        page=q_int("page", 1),
                        page_size=q_int("page_size", 50),
                        search=q_str("search"),
                        phase=q_str("phase"),
                        page_type=q_str("page_type"),
                        l1=q_str("l1"),
                        l2=q_str("l2"),
                        l3=q_str("l3"),
                        host=q_str("host"),
                        only_crawled=q_bool("only_crawled"),
                        crawl_state=q_str("crawl_state"),
                    )
                    self._send_json({"ok": True, **res}, head_only=head_only)
                    return
                if action == "stream" and not head_only:
                    self._handle_sse(task_id)
                    return

            # /api/domains/<domain>/overview | urls | download/<filename>
            if len(parts) >= 4 and parts[0] == "api" and parts[1] == "domains":
                domain = parts[2]
                action = parts[3]
                if action == "overview" and len(parts) == 4:
                    data = self.server.manager.get_domain_overview(domain)
                    self._send_json({"ok": True, **data}, head_only=head_only)
                    return
                if action == "urls" and len(parts) == 4:
                    res = self.server.manager.query_domain_urls(
                        domain,
                        page=q_int("page", 1),
                        page_size=q_int("page_size", 50),
                        search=q_str("search"),
                        phase=q_str("phase"),
                        page_type=q_str("page_type"),
                        l1=q_str("l1"),
                        l2=q_str("l2"),
                        l3=q_str("l3"),
                        host=q_str("host"),
                        only_crawled=q_bool("only_crawled"),
                        crawl_state=q_str("crawl_state"),
                    )
                    self._send_json({"ok": True, **res}, head_only=head_only)
                    return
                if action == "download" and len(parts) == 5:
                    fpath = self.server.manager.resolve_download_file(domain, parts[4])
                    self._serve_file(fpath, as_attachment=True, head_only=head_only)
                    return

            self._send_error_json(404, f"未知路由: {path}")
        except FileNotFoundError as exc:
            self._send_error_json(404, str(exc))
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except Exception as exc:
            self._send_error_json(500, f"服务内部错误: {exc}")

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]
        try:
            if not self._require_auth(qs):
                return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "domains":
                res = self.server.manager.delete_saved_domain(parts[2])
                self._send_json({"ok": True, **res})
                return
            self._send_error_json(404, f"未知接口: {path}")
        except FileNotFoundError as exc:
            self._send_error_json(404, str(exc))
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except RuntimeError as exc:
            self._send_error_json(409, str(exc))
        except Exception as exc:
            self._send_error_json(500, f"删除失败: {exc}")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]

        try:
            body = self._read_json_body()

            # Optional cookie login endpoint when APP_AUTH_TOKEN is enabled
            if path == "/api/auth/login":
                expected = (getattr(self.server.app_config, "app_auth_token", "") or "").strip()
                if not expected:
                    self._send_json({"ok": True, "auth_required": False})
                    return
                provided = str(body.get("token") or "").strip()
                if provided and hmac.compare_digest(provided, expected):
                    self._send_json(
                        {"ok": True, "auth_required": True},
                        extra_headers={
                            "Set-Cookie": f"{_AUTH_COOKIE_NAME}={provided}; HttpOnly; SameSite=Lax; Path=/"
                        },
                    )
                    return
                self._send_error_json(401, "访问令牌无效")
                return

            if not self._require_auth(qs):
                return

            if path == "/api/crawler/test":
                cfg = self.server.app_config
                sim_sem = getattr(self.server, "simulation_sem", None)
                acquired = True
                if sim_sem is not None:
                    acquired = sim_sem.acquire(timeout=3.0)
                if not acquired:
                    self._send_error_json(429, "当前爬虫模拟请求较多，请稍候重试。")
                    return
                try:
                    result = simulate(
                        str(body.get("url") or ""),
                        str(body.get("platform") or ""),
                        str(body["agent"]) if body.get("agent") is not None else None,
                        timeout=min(60, cfg.default_timeout),
                        allow_fake_ip=cfg.effective_simulation_allow_fake_ip,
                        http_proxy=cfg.http_proxy,
                        https_proxy=cfg.https_proxy,
                    )
                finally:
                    if sim_sem is not None:
                        sim_sem.release()
                self._send_json({"ok": True, "result": result})
                return

            if path == "/api/preview-scope":
                raw_url = str(body.get("url") or "").strip()
                scope = str(body.get("scope") or self.server.app_config.default_scope)
                custom_subpath = str(body.get("custom_subpath") or "")
                policy = ScopePolicy.from_url(
                    raw_url=raw_url,
                    scope=scope,
                    custom_subpath=custom_subpath,
                    exclude_extensions=self.server.app_config.exclude_extensions,
                    ignore_query=bool(body.get("ignore_query_params", self.server.app_config.ignore_query_params)),
                    strip_query_params=self.server.app_config.strip_query_params,
                )
                preview = policy.preview_dict()
                preview["output_root"] = str(self.server.app_config.output_dir)
                preview["xlsx_filename"] = build_summary_xlsx_name(
                    site_label=policy.domain_dir_name,
                    entry_url=policy.entry_url,
                    scope=policy.scope,
                )
                root = self.server.app_config.output_dir
                selected = str(body.get("cache_dir") or "")
                cached = None
                if selected or body.get("cache_mode") in ("clear", "supplement"):
                    cached = find_task_cache(root, policy, selected)
                preview["domain_dir_name"] = cached.name if cached else preview_new_folder(root, policy)
                preview["scopes"][policy.scope]["output_folder"] = preview["domain_dir_name"]
                preview["cache_info"] = self.server.manager.inspect_domain_cache(cached.name if cached else "")
                self._send_json({"ok": True, "preview": preview})
                return

            if path == "/api/tasks/start":
                cfg = self.server.app_config
                url = str(body.get("url") or "").strip()
                if not url:
                    self._send_error_json(400, "请输入要抓取的目标 URL")
                    return
                raw_cache_mode = str(body.get("cache_mode") or "").strip().lower()
                reset_flag = bool(body.get("reset_progress", False))
                if raw_cache_mode not in ("new", "supplement", "clear"):
                    raw_cache_mode = "clear" if reset_flag else "new"

                crawl_mode = str(body.get("crawl_mode") or cfg.default_crawl_mode)
                if crawl_mode not in ("two_phase", "structure_only", "sitemap_only"):
                    crawl_mode = cfg.default_crawl_mode

                if crawl_mode == "two_phase":
                    raw_dpp = body.get("detail_per_pattern")
                    detail_per_pattern = max(
                        0,
                        int(cfg.default_detail_per_pattern if raw_dpp is None or raw_dpp == "" else raw_dpp),
                    )
                else:
                    detail_per_pattern = 0

                raw_delay = body.get("delay")
                delay_val = max(0.0, float(cfg.default_delay if raw_delay is None or raw_delay == "" else raw_delay))

                raw_js_mode = str(body.get("js_render_mode") or cfg.js_render_mode).strip().lower()
                if raw_js_mode not in ("auto", "structure_only", "all", "off"):
                    raw_js_mode = cfg.js_render_mode

                req = CrawlRequest(
                    url=url,
                    scope=str(body.get("scope") or cfg.default_scope),
                    custom_subpath=str(body.get("custom_subpath") or ""),
                    crawl_mode=crawl_mode,
                    structure_max_depth=max(1, min(6, int(body.get("structure_max_depth", cfg.structure_max_depth)))),
                    max_depth=max(1, min(15, int(body.get("max_depth", cfg.default_max_depth)))),
                    max_pages=max(0, int(body.get("max_pages", cfg.default_max_pages))),
                    detail_per_pattern=detail_per_pattern,
                    max_sitemaps=max(0, int(body.get("max_sitemaps", cfg.default_max_sitemaps))),
                    max_adapter_urls=max(0, int(body.get("max_adapter_urls", cfg.default_max_adapter_urls))),
                    workers=max(1, min(32, int(body.get("workers", cfg.default_workers)))),
                    delay=delay_val,
                    timeout=max(3, min(120, int(body.get("timeout", cfg.default_timeout)))),
                    retries=max(1, min(10, int(body.get("retries", cfg.default_retries)))),
                    use_sitemap=bool(body.get("use_sitemap", cfg.use_sitemap)),
                    discover_js_links=bool(body.get("discover_js_links", cfg.discover_js_links)),
                    js_render_mode=raw_js_mode,
                    respect_robots=bool(body.get("respect_robots", cfg.respect_robots)),
                    ignore_query_params=bool(body.get("ignore_query_params", cfg.ignore_query_params)),
                    enable_site_adapters=bool(body.get("enable_site_adapters", cfg.enable_site_adapters)),
                    split_subdomain_output=bool(body.get("split_subdomain_output", cfg.split_subdomain_output)),
                    export_xlsx=bool(body.get("export_xlsx", cfg.export_xlsx)),
                    cache_mode=raw_cache_mode,
                    cache_dir=str(body.get("cache_dir") or ""),
                    reset_progress=(raw_cache_mode == "clear"),
                )
                snap = self.server.manager.start_task(req)
                self._send_json({"ok": True, "task": snap})
                return

            if len(parts) == 4 and parts[0] == "api" and parts[1] == "domains":
                domain, action = parts[2], parts[3]
                if action == "regenerate-summary":
                    res = self.server.manager.regenerate_domain_summary(domain)
                    self._send_json({"ok": True, "export": res})
                    return
                if action == "delete":
                    res = self.server.manager.delete_saved_domain(domain)
                    self._send_json({"ok": True, **res})
                    return

            if len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks":
                task_id, action = parts[2], parts[3]
                task = self.server.manager.get_task(task_id)
                if not task:
                    self._send_error_json(404, f"任务不存在: {task_id}")
                    return

                if action == "pause":
                    res = task.pause()
                    self._send_json({"ok": res["ok"], **res, "task": task.snapshot().to_dict()})
                    return
                if action == "resume":
                    res = task.resume()
                    self._send_json({"ok": res["ok"], **res, "task": task.snapshot().to_dict()})
                    return
                if action == "stop":
                    res = task.stop()
                    self._send_json({"ok": res["ok"], **res, "task": task.snapshot().to_dict()})
                    return
                if action == "export":
                    res = task.export_snapshot(reason="manual")
                    self._send_json({"ok": True, "export": res, "task": task.snapshot().to_dict()})
                    return

            self._send_error_json(404, f"未知接口: {path}")
        except FileNotFoundError as exc:
            self._send_error_json(404, str(exc))
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except RuntimeError as exc:
            self._send_error_json(409, str(exc))
        except Exception as exc:
            self._send_error_json(500, f"请求处理失败: {exc}")

    # ---------------- Server-Sent Events (SSE) ----------------

    def _handle_sse(self, task_id: str) -> None:
        task = self.server.manager.get_task(task_id)
        if not task:
            self._send_error_json(404, "任务不存在")
            return

        # Clear read timeout for long-lived SSE stream
        setter = getattr(self.connection, "settimeout", None)
        if callable(setter):
            try:
                setter(None)
            except Exception:
                pass

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        sub_q = self.server.manager.subscribe(task_id)
        try:
            init_snap = task.snapshot().to_dict()
            self._write_sse("snapshot", init_snap)
            self._write_sse("logs_init", {"logs": task.get_logs(200)})
            if init_snap.get("status") in ("completed", "stopped", "error"):
                return

            while True:
                try:
                    msg = sub_q.get(timeout=1.5)
                    self._write_sse(msg["event"], msg["data"])
                    if msg["event"] == "snapshot" and msg["data"].get("status") in ("completed", "stopped", "error"):
                        break
                except queue.Empty:
                    cur = task.snapshot().to_dict()
                    self._write_sse("snapshot", cur)
                    if cur.get("status") in ("completed", "stopped", "error"):
                        break
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.manager.unsubscribe(task_id, sub_q)

    def _write_sse(self, event_name: str, data: Any) -> None:
        payload = json.dumps(data, ensure_ascii=False)
        frame = f"event: {event_name}\ndata: {payload}\n\n".encode()
        self.wfile.write(frame)
        self.wfile.flush()


def create_server(app_config: AppConfig, manager: TaskManager | None = None) -> SpiderHTTPServer:
    mgr = manager or TaskManager(app_config)
    return SpiderHTTPServer((app_config.app_host, app_config.app_port), app_config, mgr)
