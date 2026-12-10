"""Zero-dependency multi-threaded HTTP server providing the HTML UI, REST API, and SSE real-time stream."""

from __future__ import annotations

import json
import mimetypes
import queue
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..exporter import build_summary_xlsx_name
from ..models import CrawlRequest
from ..scope import ScopePolicy
from ..simulation.catalog import BY_ID
from ..simulation.runner import simulate
from ..task_manager import TaskManager
from ..task_output import find_task_cache
from .crawler_views import crawler_page

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


class SpiderHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], app_config: AppConfig, manager: TaskManager) -> None:
        self.app_config = app_config
        self.manager = manager
        super().__init__(server_address, SpiderRequestHandler)


class SpiderRequestHandler(BaseHTTPRequestHandler):
    server: SpiderHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.app_config.app_debug:
            super().log_message(format, *args)

    # ---------------- Response Helpers ----------------

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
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
            raise ValueError(f"JSON 请求体格式错误: {exc}")

    def _serve_file(self, path: Path, as_attachment: bool = False) -> None:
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

        data = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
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
        self.wfile.write(data)

    # ---------------- GET Routing ----------------

    def do_GET(self) -> None:  # noqa: N802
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
            # UI & Static assets
            if path in ("/", "/index.html"):
                self._serve_file(TEMPLATES_DIR / "index.html")
                return
            if path.rstrip("/") == "/crawler-test" or path.startswith("/crawler-test/"):
                slug = path.rstrip("/")[len("/crawler-test"):].lstrip("/")
                if slug and slug not in BY_ID:
                    self._send_error_json(404, "未找到该爬虫平台")
                    return
                body = crawler_page(BY_ID.get(slug), q_str("url")[:8192], q_str("agent")).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
                return
            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                if ".." in rel or rel.startswith("/"):
                    self._send_error_json(400, "非法静态文件路径")
                    return
                self._serve_file(STATIC_DIR / rel)
                return

            # Config & Domains
            if path == "/api/config":
                self._send_json(
                    {
                        "ok": True,
                        "config": self.server.app_config.to_public_dict(),
                        "active_task": self.server.manager.get_active_snapshot(),
                        "domains": self.server.manager.list_saved_domains(),
                    }
                )
                return

            if path == "/api/domains":
                self._send_json({"ok": True, "domains": self.server.manager.list_saved_domains()})
                return

            if path == "/api/tasks/active":
                task = self.server.manager.get_task()
                if not task:
                    self._send_json({"ok": True, "task": None, "logs": []})
                    return
                self._send_json({"ok": True, "task": task.snapshot().to_dict(), "logs": task.get_logs(250)})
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
                        }
                    )
                    return
                if action == "tree":
                    self._send_json({"ok": True, "tree": task.store.get_structure_tree()})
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
                        host=q_str("host"),
                        only_crawled=q_bool("only_crawled"),
                    )
                    self._send_json({"ok": True, **res})
                    return
                if action == "stream":
                    self._handle_sse(task_id)
                    return

            # /api/domains/<domain>/overview | urls | download/<filename>
            if len(parts) >= 4 and parts[0] == "api" and parts[1] == "domains":
                domain = parts[2]
                action = parts[3]
                if action == "overview" and len(parts) == 4:
                    data = self.server.manager.get_domain_overview(domain)
                    self._send_json({"ok": True, **data})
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
                        host=q_str("host"),
                        only_crawled=q_bool("only_crawled"),
                    )
                    self._send_json({"ok": True, **res})
                    return
                if action == "download" and len(parts) == 5:
                    fpath = self.server.manager.resolve_download_file(domain, parts[4])
                    self._serve_file(fpath, as_attachment=True)
                    return

            self._send_error_json(404, f"未知路由: {path}")
        except FileNotFoundError as exc:
            self._send_error_json(404, str(exc))
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except Exception as exc:
            self._send_error_json(500, f"服务内部错误: {exc}")

    # ---------------- POST Routing ----------------

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/") if p]

        try:
            body = self._read_json_body()

            if path == "/api/crawler/test":
                cfg = self.server.app_config
                result = simulate(
                    str(body.get("url") or ""),
                    str(body.get("platform") or ""),
                    str(body["agent"]) if body.get("agent") is not None else None,
                    timeout=min(60, cfg.default_timeout),
                    allow_fake_ip=cfg.effective_simulation_allow_fake_ip,
                    http_proxy=cfg.http_proxy,
                    https_proxy=cfg.https_proxy,
                )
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
                )
                preview = policy.preview_dict()
                preview["output_root"] = str(self.server.app_config.output_dir)
                preview["xlsx_filename"] = build_summary_xlsx_name(
                    site_label=policy.domain_dir_name,
                    entry_url=policy.entry_url,
                    scope=policy.scope,
                )
                # A preview must never allocate a folder or open another task's cache.
                root = self.server.app_config.output_dir
                selected = str(body.get("cache_dir") or "")
                cached = None
                if selected or body.get("cache_mode") in ("clear", "supplement"):
                    cached = find_task_cache(root, policy, selected)
                if cached:
                    preview["domain_dir_name"] = cached.name
                    preview["scopes"][policy.scope]["output_folder"] = cached.name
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

                req = CrawlRequest(
                    url=url,
                    scope=str(body.get("scope") or cfg.default_scope),
                    custom_subpath=str(body.get("custom_subpath") or ""),
                    crawl_mode=str(body.get("crawl_mode") or cfg.default_crawl_mode),
                    structure_max_depth=max(1, min(6, int(body.get("structure_max_depth", cfg.structure_max_depth)))),
                    max_depth=max(1, min(15, int(body.get("max_depth", cfg.default_max_depth)))),
                    max_pages=max(0, int(body.get("max_pages", cfg.default_max_pages))),
                    workers=max(1, min(32, int(body.get("workers", cfg.default_workers)))),
                    delay=max(0.0, float(body.get("delay", cfg.default_delay))),
                    timeout=max(3, min(120, int(body.get("timeout", cfg.default_timeout)))),
                    retries=max(1, min(10, int(body.get("retries", cfg.default_retries)))),
                    use_sitemap=bool(body.get("use_sitemap", cfg.use_sitemap)),
                    discover_js_links=bool(body.get("discover_js_links", cfg.discover_js_links)),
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

            if len(parts) == 4 and parts[0] == "api" and parts[1] == "domains" and parts[3] == "regenerate-summary":
                domain = parts[2]
                res = self.server.manager.regenerate_domain_summary(domain)
                self._send_json({"ok": True, "export": res})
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

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        sub_q = self.server.manager.subscribe(task_id)
        try:
            # Send initial snapshot + recent logs immediately on connect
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
                    # Periodic heartbeat + live snapshot refresh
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
        frame = f"event: {event_name}\ndata: {payload}\n\n".encode("utf-8")
        self.wfile.write(frame)
        self.wfile.flush()


def create_server(app_config: AppConfig, manager: TaskManager | None = None) -> SpiderHTTPServer:
    mgr = manager or TaskManager(app_config)
    return SpiderHTTPServer((app_config.app_host, app_config.app_port), app_config, mgr)
