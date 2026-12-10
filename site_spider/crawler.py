"""Two-phase pausable universal site URL crawler engine."""

from __future__ import annotations

import concurrent.futures
import shutil
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from .adapters import HuaweiCommunityAdapter
from .config import AppConfig
from .discovery import AssetCache, PageDiscovery
from .exporter import build_summary_xlsx_name, export_store
from .http_client import CrawlStoppedError, HttpResponse, ResilientHttpClient
from .models import CrawlRequest, LogEntry, TaskSnapshot, local_now_hms, utc_now_iso
from .parser import ExtractedLink, guess_default_sitemaps, parse_html_page, parse_robots_txt, parse_sitemap_bytes
from .scope import ScopePolicy, classify_url, normalize_url
from .simulation import network, renderer
from .simulation.catalog import Agent
from .simulation.robots import RobotsPolicy
from .storage import SiteUrlStore
from .task_output import open_task_directory

PHASE_LABELS = {
    "init": "初始化与入口探测",
    "sitemap": "Sitemap 自动发现",
    "structure": "阶段一：抓取站点主结构",
    "detail": "阶段二：顺着主结构抓取详细 URL",
    "exporting": "阶段三：汇总统计与单域名导出",
    "done": "抓取完成",
}


class SiteCrawler:
    """Executes a single two-phase crawl job with thread-safe Pause/Resume/Stop and live callbacks."""

    def __init__(
        self,
        task_id: str,
        req: CrawlRequest,
        app_config: AppConfig,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.task_id = task_id
        self.req = req
        self.app_config = app_config
        self.on_event = on_event

        self.policy = ScopePolicy.from_url(
            raw_url=req.url,
            scope=req.scope,
            custom_subpath=req.custom_subpath,
            exclude_extensions=app_config.exclude_extensions,
        )
        self._cache_mode = req.effective_cache_mode()
        self.output_dir = open_task_directory(app_config.output_dir, self.policy, self._cache_mode, req.cache_dir)
        self.log_file_path: Path = self.output_dir / "crawl.log"
        self.store = SiteUrlStore(self.output_dir / "site_urls.db")

        # Pause / Resume / Stop primitives
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._pause_requested = threading.Event()
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._export_lock = threading.Lock()

        # Live runtime tracking
        self._xlsx_filename = build_summary_xlsx_name(
            site_label=self.policy.domain_dir_name,
            entry_url=self.policy.entry_url,
            scope=self.policy.scope,
        )
        self._cached_before_urls = 0
        self._status = "idle"
        self._phase = "init"
        self._current_url = self.policy.entry_url
        self._adapter_name = ""
        self._error_message = ""
        self._started_mono = 0.0
        self._paused_accum_sec = 0.0
        self._pause_started_mono: float | None = None
        self._started_at = ""
        self._finished_at = ""
        self._active_workers = 0
        self._crawled_this_run = 0
        self._exported_files: list[dict[str, Any]] = []
        self._split_domain_dirs: list[str] = []
        self._logs: deque[LogEntry] = deque(maxlen=600)
        self._last_emit_mono = 0.0
        self._robots: RobotFileParser | None = None
        self._thread: threading.Thread | None = None

        self._render_slots = threading.BoundedSemaphore(min(3, max(req.workers, 1)))
        self._render_unavailable = threading.Event()
        self._render_session = renderer.BrowserSession()
        self._render_asset_cache = AssetCache()
        self._rendered_urls: set[str] = set()
        self._incomplete_js_urls: set[str] = set()
        self._render_agent = Agent(app_config.user_agent, "站点链接发现", app_config.user_agent,
                                   page_headers=(("Accept-Language", app_config.accept_language),))
        self._render_robots = RobotsPolicy(self._render_agent, req.timeout) if req.respect_robots else None

        self.client = ResilientHttpClient(
            user_agent=app_config.user_agent,
            accept_language=app_config.accept_language,
            timeout=req.timeout,
            retries=req.retries,
            delay=req.delay,
            verify_ssl=app_config.verify_ssl,
            http_proxy=app_config.http_proxy,
            https_proxy=app_config.https_proxy,
            pause_check=self._wait_if_paused,
            stop_event=self._stop_event,
        )

    # ---------------- Logging & Event Emission ----------------

    def log(self, level: str, message: str) -> None:
        entry = LogEntry(timestamp=local_now_hms(), level=level, message=message)
        with self._state_lock:
            self._logs.append(entry)
        try:
            with self.log_file_path.open("a", encoding="utf-8") as f:
                f.write(f"[{entry.timestamp}] [{entry.level}] {entry.message}\n")
        except Exception:
            pass
        if self.on_event:
            self.on_event("log", entry.to_dict())

    def get_logs(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._state_lock:
            items = list(self._logs)[-limit:]
        return [e.to_dict() for e in items]

    def _active_elapsed_seconds(self) -> float:
        if self._started_mono <= 0:
            return 0.0
        now = time.monotonic()
        paused_extra = (now - self._pause_started_mono) if self._pause_started_mono else 0.0
        return max(0.0, now - self._started_mono - self._paused_accum_sec - paused_extra)

    def snapshot(self) -> TaskSnapshot:
        stats = self.store.get_stats()
        with self._state_lock:
            status = self._status
            phase = self._phase
            current_url = self._current_url
            adapter_name = self._adapter_name
            js_incomplete = len(self._incomplete_js_urls)
            error_msg = self._error_message
            started_at = self._started_at
            finished_at = self._finished_at
            elapsed = round(self._active_elapsed_seconds(), 1)
            crawled_run = self._crawled_this_run
            exported_files = list(self._exported_files)
            split_dirs = list(self._split_domain_dirs)

        pending_total = stats["pending_structure"] + stats["pending_detail"]
        crawled_total = stats["crawled_pages"] + stats["failed_pages"]
        if status in ("completed", "stopped"):
            pct = 100.0 if status == "completed" else round(
                min(99.0, (crawled_total / max(1, crawled_total + pending_total)) * 100.0), 1
            )
        elif self.req.max_pages > 0:
            denom = min(self.req.max_pages, max(1, crawled_total + pending_total))
            pct = round(min(99.0, (crawled_total / max(1, denom)) * 100.0), 1)
        else:
            denom = max(1, crawled_total + pending_total)
            pct = round(min(99.0, (crawled_total / denom) * 100.0), 1)

        speed = round(crawled_run / elapsed, 2) if elapsed >= 0.5 else 0.0

        return TaskSnapshot(
            task_id=self.task_id,
            url=self.policy.entry_url,
            scope=self.policy.scope,
            scope_description=self.policy.description,
            crawl_mode=self.req.crawl_mode,
            cache_mode=self._cache_mode,
            domain_dir_name=self.output_dir.name,
            subpath_prefix=self.policy.subpath_prefix,
            output_dir=str(self.output_dir),
            xlsx_filename=self._xlsx_filename,
            status=status,
            phase=phase,
            phase_label=PHASE_LABELS.get(phase, phase),
            current_url=current_url,
            adapter_name=adapter_name,
            cached_before_urls=self._cached_before_urls,
            newly_added_urls=max(0, stats["discovered_urls"] - self._cached_before_urls),
            discovered_urls=stats["discovered_urls"],
            crawled_pages=stats["crawled_pages"],
            structure_urls=stats["structure_urls"],
            detail_urls=stats["detail_urls"],
            sitemap_urls=stats["sitemap_urls"],
            pending_structure=stats["pending_structure"],
            pending_detail=stats["pending_detail"],
            failed_pages=stats["failed_pages"],
            l1_count=stats["l1_count"],
            l2_count=stats["l2_count"],
            l3_count=stats["l3_count"],
            host_count=stats["host_count"],
            max_pages=self.req.max_pages,
            progress_pct=pct,
            pages_per_sec=speed,
            elapsed_seconds=elapsed,
            started_at=started_at,
            finished_at=finished_at,
            error_message=error_msg,
            js_incomplete_pages=js_incomplete,
            by_page_type=stats["by_page_type"],
            by_host=stats["by_host"],
            exported_files=exported_files,
            split_domain_dirs=split_dirs,
        )

    def _emit_snapshot(self, force: bool = False) -> None:
        if not self.on_event:
            return
        now = time.monotonic()
        if not force and (now - self._last_emit_mono) < 0.35:
            return
        self._last_emit_mono = now
        self.on_event("snapshot", self.snapshot().to_dict())

    def _set_phase(self, phase: str) -> None:
        with self._state_lock:
            self._phase = phase
        self._emit_snapshot(force=True)

    # ---------------- Pause / Resume / Stop Controls ----------------

    def start(self) -> None:
        with self._state_lock:
            if self._status in ("running", "pausing", "paused"):
                return
            self._status = "running"
            self._started_mono = time.monotonic()
            self._started_at = utc_now_iso()
        self._thread = threading.Thread(target=self._run, name=f"crawler-{self.task_id}", daemon=True)
        self._thread.start()

    def run_blocking(self) -> TaskSnapshot:
        """Run synchronously (used by CLI mode)."""
        with self._state_lock:
            self._status = "running"
            self._started_mono = time.monotonic()
            self._started_at = utc_now_iso()
        self._run()
        return self.snapshot()

    def pause(self) -> dict[str, Any]:
        with self._state_lock:
            if self._status != "running":
                return {"ok": False, "status": self._status, "message": "当前任务未处于运行状态"}
            self._status = "pausing"
            self._pause_started_mono = time.monotonic()
            self._pause_requested.set()
            self._resume_event.clear()
        self.log("WARN", "⏸ 已收到暂停指令，正在等待当前请求安全落盘并暂停...")
        self._emit_snapshot(force=True)
        # Background thread transitions pausing -> paused and writes snapshot export once paused
        threading.Thread(target=self._finalize_pause_snapshot, daemon=True).start()
        return {"ok": True, "status": "pausing", "message": "正在暂停..."}

    def _finalize_pause_snapshot(self) -> None:
        # Wait briefly for in-flight HTTP calls to enter pause barrier
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self._stop_event.is_set() or not self._pause_requested.is_set():
                return
            with self._state_lock:
                if self._active_workers <= 0:
                    break
            time.sleep(0.15)
        if self._stop_event.is_set() or not self._pause_requested.is_set():
            return
        self.export_snapshot(reason="paused")
        with self._state_lock:
            if self._stop_event.is_set() or not self._pause_requested.is_set():
                return
            if self._status == "pausing":
                self._status = "paused"
        self.log("SUCCESS", f"⏸ 任务已暂停，当前阶段结果已导出至 {self.output_dir}，可随时点击「继续抓取」。")
        self._emit_snapshot(force=True)

    def resume(self) -> dict[str, Any]:
        with self._state_lock:
            if self._status not in ("paused", "pausing"):
                return {"ok": False, "status": self._status, "message": "当前任务未处于暂停状态"}
            if self._pause_started_mono is not None:
                self._paused_accum_sec += max(0.0, time.monotonic() - self._pause_started_mono)
                self._pause_started_mono = None
            self._status = "running"
            self._pause_requested.clear()
            self._resume_event.set()
        self.log("STAGE", "▶ 任务已恢复，继续顺着断点抓取...")
        self._emit_snapshot(force=True)
        return {"ok": True, "status": "running", "message": "已恢复抓取"}

    def stop(self) -> dict[str, Any]:
        with self._state_lock:
            if self._status in ("completed", "stopped", "error", "idle"):
                return {"ok": False, "status": self._status, "message": "当前任务已结束"}
            self._stop_event.set()
            self._pause_requested.clear()
            self._resume_event.set()
        self.log("WARN", "⏹ 已收到停止指令，正在安全收尾并导出已抓取数据...")
        self._emit_snapshot(force=True)
        return {"ok": True, "status": "stopping", "message": "正在停止并导出..."}

    def _wait_if_paused(self) -> None:
        if self._stop_event.is_set():
            raise CrawlStoppedError("Task stopped")
        if not self._pause_requested.is_set():
            return
        while self._pause_requested.is_set() and not self._stop_event.is_set():
            self._resume_event.wait(timeout=0.25)
        if self._stop_event.is_set():
            raise CrawlStoppedError("Task stopped")

    def export_snapshot(self, reason: str = "manual") -> dict[str, Any]:
        """Thread-safe on-demand or automatic export to output/<domain>/."""
        with self._export_lock:
            cur_total = self.store.get_stats()["discovered_urls"]
            with self._state_lock:
                js_incomplete = len(self._incomplete_js_urls)
            extra_meta = {
                "js_incomplete_pages": js_incomplete,
                "task_id": self.task_id,
                "scope": self.policy.scope,
                "scope_description": self.policy.description,
                "crawl_mode": self.req.crawl_mode,
                "cache_mode": self._cache_mode,
                "cached_before_urls": self._cached_before_urls,
                "newly_added_urls": max(0, cur_total - self._cached_before_urls),
                "domain_dir_name": self.output_dir.name,
                "subpath_prefix": self.policy.subpath_prefix,
                "adapter_name": self._adapter_name,
                "export_reason": reason,
                "elapsed_seconds": round(self._active_elapsed_seconds(), 2),
            }
            res = export_store(
                store=self.store,
                primary_output_dir=self.output_dir,
                site_label=self.policy.domain_dir_name,
                entry_url=self.policy.entry_url,
                extra_meta=extra_meta,
                export_xlsx=self.req.export_xlsx,
                split_subdomains=(self.policy.scope == "subdomain" and self.req.split_subdomain_output),
            )
            with self._state_lock:
                self._exported_files = res["files"]
                self._split_domain_dirs = res.get("split_domain_dirs", [])
                if res.get("xlsx_filename"):
                    self._xlsx_filename = res["xlsx_filename"]
            self._emit_snapshot(force=True)
            return res

    # ---------------- Helper Methods ----------------

    def _can_fetch_robots(self, url: str) -> bool:
        if not self.req.respect_robots or self._robots is None:
            return True
        try:
            return self._robots.can_fetch(self.app_config.user_agent, url)
        except Exception:
            return True

    def _record_and_enqueue(
        self,
        url: str,
        depth: int,
        parent_url: str,
        anchor_text: str,
        in_nav: bool,
        source: str,
        lastmod: str = "",
        force_phase: str | None = None,
        enqueue: bool = True,
    ) -> dict[str, Any]:
        info = classify_url(
            url=url,
            policy=self.policy,
            depth=depth,
            in_nav=in_nav,
            structure_max_depth=self.req.structure_max_depth,
        )
        phase = force_phase or ("structure" if info["is_structure"] else "detail")
        if depth == 0:
            phase = "structure"
            prio = 0
        elif phase == "structure":
            prio = 10 if in_nav else (15 if info["page_type"] in ("home", "section") else 25)
        else:
            prio = 45 if info["page_type"] == "list" else 60

        row = {
            "url": url,
            "host": info["host"],
            "path": info["path"],
            "depth": depth,
            "phase": phase,
            "page_type": info["page_type"],
            "l1": info["l1"],
            "l2": info["l2"],
            "l3": info["l3"],
            "url_pattern": info["url_pattern"],
            "anchor_text": anchor_text,
            "parent_url": parent_url,
            "lastmod": lastmod,
            "source": source,
        }
        self.store.upsert_urls([row])
        if enqueue and depth <= self.req.max_depth:
            self.store.enqueue_many(
                [
                    {
                        "url": url,
                        "depth": depth,
                        "priority": prio,
                        "phase": phase,
                        "parent_url": parent_url,
                        "anchor_text": anchor_text,
                    }
                ]
            )
        return row

    def _discover_rendered_links(self, response: HttpResponse) -> list[ExtractedLink]:
        with self._render_slots:
            self._wait_if_paused()
            if self._render_unavailable.is_set():
                with self._state_lock:
                    self._incomplete_js_urls.add(response.url)
                return []
            cfg = self.app_config
            with (
                network.use_options(
                    allow_fake_ip=cfg.effective_simulation_allow_fake_ip,
                    http_proxy=cfg.http_proxy,
                    https_proxy=cfg.https_proxy,
                ),
                renderer.use_session(self._render_session),
            ):
                result = renderer.capture(
                    response.url,
                    self._render_agent,
                    self._render_robots,
                    self.req.timeout,
                    discovery=PageDiscovery(response, asset_cache=self._render_asset_cache),
                )
            self._wait_if_paused()
            if result["status"] != "passed":
                with self._state_lock:
                    self._incomplete_js_urls.add(response.url)
            if result["status"] == "skipped":
                if not self._render_unavailable.is_set():
                    self._render_unavailable.set()
                    self.log("WARN", f"JS 链接发现不可用，本次继续静态抓取。{result['reason']}")
            elif result["status"] == "failed":
                self.log("WARN", f"JS 链接发现未完成 ({response.url})：{result['reason']}")
            elif result["status"] == "warning":
                self.log("WARN", f"JS 链接发现不完整 ({response.url})：{result['reason']}。")
            links = []
            for row in result.get("links", []):
                if not isinstance(row, dict) or not isinstance(row.get("href"), str):
                    continue
                source = row.get("source")
                if source in ("rendered_link", "card_navigation") and len(row["href"]) <= 8192:
                    links.append(ExtractedLink(row["href"], str(row.get("anchor_text", ""))[:160],
                                               in_nav=bool(row.get("in_nav")), source=source))
            return links

    def _fetch_and_process_item(self, item: dict[str, Any], phase_mode: str) -> None:
        url = item["url"]
        depth = item["depth"]
        parent_url = item["parent_url"]
        anchor_text = item["anchor_text"]

        if not self._can_fetch_robots(url):
            self.store.mark_queue_status(url, "skipped")
            return

        with self._state_lock:
            self._current_url = url
        self._emit_snapshot()

        try:
            resp = self.client.request(url, allow_non_2xx=True)
        except CrawlStoppedError:
            self.store.mark_queue_status(url, "pending")
            raise
        except Exception as exc:
            self.store.upsert_urls(
                [
                    {
                        "url": url,
                        "host": (urlsplit(url).hostname or "").lower(),
                        "path": urlsplit(url).path or "/",
                        "depth": depth,
                        "phase": item["phase"],
                        "is_crawled": -1,
                        "error_msg": str(exc)[:300],
                        "crawled_at": utc_now_iso(),
                        "source": "crawl_error",
                    }
                ]
            )
            self.store.mark_queue_status(url, "failed")
            with self._state_lock:
                self._crawled_this_run += 1
            self._emit_snapshot()
            return

        final_url = normalize_url(
            resp.url,
            ignore_query=self.req.ignore_query_params,
            strip_query_params=self.app_config.strip_query_params,
        ) or url

        # Handle entry redirect host aliasing (e.g. example.com -> www.example.com)
        if depth == 0 and final_url != url:
            self.policy.register_redirect_host(final_url)

        is_html = "html" in resp.content_type.lower() or "xhtml" in resp.content_type.lower() or (
            resp.content_type == "" and b"<html" in resp.body[:2048].lower()
        )

        title = ""
        extracted_links_count = 0
        url_rows_to_upsert: list[dict[str, Any]] = []
        queue_items_to_add: list[dict[str, Any]] = []

        if 200 <= resp.status < 400 and is_html and resp.body:
            html_text = resp.text()
            parsed = parse_html_page(html_text, final_url, discover_components=self.req.discover_js_links)
            title = parsed.best_title
            if self.req.discover_js_links and parsed.has_javascript and self.policy.allows(final_url):
                should_render = False
                with self._state_lock:
                    if final_url not in self._rendered_urls:
                        self._rendered_urls.add(final_url)
                        should_render = True
                if should_render:
                    parsed.links.extend(self._discover_rendered_links(resp))

            seen_on_page: set[str] = set()
            next_depth = depth + 1

            for link in parsed.links:
                norm_link = normalize_url(
                    link.href,
                    base_url=parsed.base_href,
                    ignore_query=self.req.ignore_query_params,
                    strip_query_params=self.app_config.strip_query_params,
                )
                if not norm_link or norm_link in seen_on_page:
                    continue
                if not self.policy.allows(norm_link):
                    continue
                seen_on_page.add(norm_link)
                extracted_links_count += 1

                l_info = classify_url(
                    url=norm_link,
                    policy=self.policy,
                    depth=next_depth,
                    in_nav=link.in_nav,
                    structure_max_depth=self.req.structure_max_depth,
                )
                link_phase = "structure" if l_info["is_structure"] else "detail"
                if link_phase == "structure":
                    prio = 10 if link.in_nav else (15 if l_info["page_type"] in ("home", "section") else 25)
                else:
                    prio = 45 if l_info["page_type"] == "list" else 60

                url_rows_to_upsert.append(
                    {
                        "url": norm_link,
                        "host": l_info["host"],
                        "path": l_info["path"],
                        "depth": next_depth,
                        "phase": link_phase,
                        "page_type": l_info["page_type"],
                        "l1": l_info["l1"],
                        "l2": l_info["l2"],
                        "l3": l_info["l3"],
                        "url_pattern": l_info["url_pattern"],
                        "anchor_text": link.anchor_text,
                        "parent_url": final_url,
                        "source": link.source or ("nav" if link.in_nav else f"{phase_mode}_crawl"),
                    }
                )

                # Decide queueing depth bounds
                should_enqueue = False
                if link_phase == "structure" and next_depth <= self.req.structure_max_depth:
                    should_enqueue = True
                elif next_depth <= self.req.max_depth:
                    should_enqueue = True

                if should_enqueue:
                    queue_items_to_add.append(
                        {
                            "url": norm_link,
                            "depth": next_depth,
                            "priority": prio,
                            "phase": link_phase,
                            "parent_url": final_url,
                            "anchor_text": link.anchor_text,
                        }
                    )

            component_count = sum(row["source"] == "component_link" for row in url_rows_to_upsert)
            if component_count:
                self.log("INFO", f"组件配置补充发现 {component_count} 个范围内链接：{final_url}")
            js_count = sum(row["source"] in ("rendered_link", "card_navigation") for row in url_rows_to_upsert)
            if js_count:
                self.log("INFO", f"JS 补充发现 {js_count} 个目录范围内链接：{final_url}")

        # Record the crawled page itself
        self_info = classify_url(
            url=url,
            policy=self.policy,
            depth=depth,
            in_nav=(item["phase"] == "structure"),
            structure_max_depth=self.req.structure_max_depth,
        )
        self_row = {
            "url": url,
            "host": self_info["host"],
            "path": self_info["path"],
            "depth": depth,
            "phase": item["phase"],
            "page_type": self_info["page_type"],
            "l1": self_info["l1"],
            "l2": self_info["l2"],
            "l3": self_info["l3"],
            "url_pattern": self_info["url_pattern"],
            "title": title,
            "anchor_text": anchor_text,
            "parent_url": parent_url,
            "http_status": resp.status,
            "content_type": resp.content_type.split(";", 1)[0].strip(),
            "outlinks_count": extracted_links_count,
            "source": "structure_crawl" if phase_mode == "structure" else "detail_crawl",
            "is_crawled": 1 if 200 <= resp.status < 400 else -1,
            "error_msg": "" if 200 <= resp.status < 400 else f"HTTP {resp.status}",
            "crawled_at": utc_now_iso(),
        }
        url_rows_to_upsert.insert(0, self_row)
        self.store.upsert_urls(url_rows_to_upsert)
        if queue_items_to_add:
            self.store.enqueue_many(queue_items_to_add)
        self.store.mark_queue_status(url, "done")

        with self._state_lock:
            self._crawled_this_run += 1
        self._emit_snapshot()

    def _discover_robots_and_sitemaps(self, extra_sitemaps: list[str] | None = None) -> int:
        self._set_phase("sitemap")
        origin = f"{self.policy.scheme}://{self.policy.entry_netloc}"
        robots_url = f"{origin}/robots.txt"
        sitemap_candidates: list[str] = []

        self.log("INFO", f"正在检查 robots.txt: {robots_url}")
        try:
            self._wait_if_paused()
            resp = self.client.request(robots_url, allow_non_2xx=True)
            if 200 <= resp.status < 300 and resp.body:
                rp, declared_sitemaps = parse_robots_txt(resp.text(), robots_url)
                self._robots = rp
                sitemap_candidates.extend(declared_sitemaps)
                if declared_sitemaps:
                    self.log("INFO", f"从 robots.txt 发现 {len(declared_sitemaps)} 个 Sitemap 入口。")
        except CrawlStoppedError:
            raise
        except Exception as exc:
            self.log("WARN", f"读取 robots.txt 跳过 ({exc})")

        if not self.req.use_sitemap:
            return 0

        for sm in (extra_sitemaps or []):
            if sm not in sitemap_candidates:
                sitemap_candidates.insert(0, sm)
        guessed_fallback_added = False
        if not sitemap_candidates:
            guessed_fallback_added = True
            sitemap_candidates.extend(
                guess_default_sitemaps(self.policy.entry_url, self.policy.subpath_prefix)
            )

        visited_sitemaps: set[str] = set()
        queue_sm: deque[str] = deque(sitemap_candidates)
        total_urls_added = 0
        max_sitemaps = 80

        while len(visited_sitemaps) < max_sitemaps:
            if not queue_sm:
                if total_urls_added == 0 and not guessed_fallback_added:
                    guessed_fallback_added = True
                    for cand in guess_default_sitemaps(self.policy.entry_url, self.policy.subpath_prefix):
                        if cand not in visited_sitemaps:
                            queue_sm.append(cand)
                if not queue_sm:
                    break
            if self._stop_event.is_set():
                raise CrawlStoppedError("Task stopped")
            self._wait_if_paused()

            sm_url = queue_sm.popleft()
            if sm_url in visited_sitemaps:
                continue
            visited_sitemaps.add(sm_url)

            task_key = f"sitemap:{sm_url}"
            if self.store.is_task_done(task_key):
                self.log("INFO", f"Sitemap 已完成（断点跳过）: {sm_url}")
                continue

            with self._state_lock:
                self._current_url = sm_url
            self._emit_snapshot()

            try:
                resp = self.client.request(
                    sm_url,
                    headers={"Accept": "application/xml,text/xml,*/*"},
                    allow_non_2xx=True,
                )
            except CrawlStoppedError:
                raise
            except Exception as exc:
                self.log("WARN", f"拉取 Sitemap 失败 ({sm_url}): {exc}")
                continue

            if resp.status >= 400 or not resp.body:
                continue

            try:
                parsed = parse_sitemap_bytes(resp.body, sm_url)
            except Exception:
                continue

            if parsed["kind"] == "sitemapindex":
                sub_list = parsed["sub_sitemaps"]
                self.log("INFO", f"发现 Sitemap 索引 {sm_url}，包含 {len(sub_list)} 个子 Sitemap")
                for sub_url in sub_list:
                    if sub_url not in visited_sitemaps:
                        queue_sm.append(sub_url)
                self.store.mark_task_done(task_key, len(sub_list))
            else:
                url_rows: list[dict[str, Any]] = []
                queue_items: list[dict[str, Any]] = []
                for entry in parsed["urls"]:
                    norm = normalize_url(
                        entry["url"],
                        ignore_query=self.req.ignore_query_params,
                        strip_query_params=self.app_config.strip_query_params,
                    )
                    if not norm or not self.policy.allows(norm):
                        continue
                    info = classify_url(
                        url=norm,
                        policy=self.policy,
                        depth=1,
                        in_nav=False,
                        structure_max_depth=self.req.structure_max_depth,
                    )
                    phase = "structure" if info["is_structure"] else "detail"
                    url_rows.append(
                        {
                            "url": norm,
                            "host": info["host"],
                            "path": info["path"],
                            "depth": 1 if phase == "structure" else 2,
                            "phase": phase,
                            "page_type": info["page_type"],
                            "l1": info["l1"],
                            "l2": info["l2"],
                            "l3": info["l3"],
                            "url_pattern": info["url_pattern"],
                            "lastmod": entry.get("lastmod", ""),
                            "source": "sitemap",
                        }
                    )
                    # Enqueue structural sitemap URLs so Phase 1 grabs their titles & child links;
                    # enqueue detail URLs for Phase 2 in two_phase mode.
                    if phase == "structure" or self.req.crawl_mode == "two_phase":
                        queue_items.append(
                            {
                                "url": norm,
                                "depth": 1 if phase == "structure" else 2,
                                "priority": 20 if phase == "structure" else 65,
                                "phase": phase,
                                "parent_url": sm_url,
                                "anchor_text": "",
                            }
                        )

                if url_rows:
                    self.store.upsert_urls(url_rows)
                    if queue_items:
                        self.store.enqueue_many(queue_items)
                    total_urls_added += len(url_rows)
                    self.log("INFO", f"解析 Sitemap {sm_url} -> 符合当前范围 {len(url_rows)} 条 URL")
                self.store.mark_task_done(task_key, len(url_rows))
                self._emit_snapshot(force=True)

        if total_urls_added > 0:
            self.log("SUCCESS", f"Sitemap 阶段完成：共收集范围内 URL {total_urls_added} 条。")
        else:
            self.log("INFO", "未发现范围内可用的 Sitemap，将直接基于页面链接抓取主结构与详细 URL。")
        return total_urls_added

    def _drain_phase(self, phase_filter: str | None, phase_name: str, max_pages_cap: int) -> None:
        """Multi-threaded BFS queue drainer with exact in_flight synchronization and pause/stop safety."""
        cond = threading.Condition()
        in_flight = 0
        workers = max(1, min(32, self.req.workers))

        def _hit_page_limit() -> bool:
            if max_pages_cap <= 0:
                return False
            with self._state_lock:
                return self._crawled_this_run >= max_pages_cap

        def worker_loop() -> None:
            nonlocal in_flight
            while True:
                if self._stop_event.is_set():
                    return
                try:
                    self._wait_if_paused()
                except CrawlStoppedError:
                    return

                if _hit_page_limit():
                    with cond:
                        cond.notify_all()
                    return

                item: dict[str, Any] | None = None
                with cond:
                    while True:
                        if self._stop_event.is_set():
                            return
                        if self._pause_requested.is_set():
                            break
                        if _hit_page_limit():
                            cond.notify_all()
                            return
                        batch = self.store.pop_next_batch(phase_filter, batch_size=1)
                        if batch:
                            item = batch[0]
                            in_flight += 1
                            break
                        if in_flight == 0:
                            cond.notify_all()
                            return
                        cond.wait(timeout=0.3)

                if item is None:
                    # Woke up due to pause request; loop back to pause barrier
                    continue

                with self._state_lock:
                    self._active_workers += 1
                try:
                    self._fetch_and_process_item(item, phase_mode=phase_name)
                except CrawlStoppedError:
                    return
                except Exception as exc:
                    self.log("WARN", f"处理页面异常 ({item['url']}): {exc}")
                    self.store.mark_queue_status(item["url"], "failed")
                finally:
                    with self._state_lock:
                        self._active_workers = max(0, self._active_workers - 1)
                    with cond:
                        in_flight = max(0, in_flight - 1)
                        cond.notify_all()

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker_loop) for _ in range(workers)]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    fut.result()
                except CrawlStoppedError:
                    pass
                except Exception as exc:
                    self.log("ERROR", f"工作线程异常: {exc}")

    # ---------------- Main Crawl Pipeline ----------------

    def _run(self) -> None:
        stopped_by_user = False
        try:
            self._set_phase("init")
            self.log("STAGE", f"启动抓取任务：{self.policy.entry_url}")
            self.log("INFO", f"抓取范围：{self.policy.description}")
            self.log("INFO", f"输出目录：{self.output_dir}")

            if self._cache_mode == "clear":
                self.log("WARN", "正在清空本任务的缓存与旧报表...")
                self.store.clear_all()
                self._cached_before_urls = 0
                split_dir = self.output_dir / "subdomains"
                if split_dir.is_dir() and not split_dir.is_symlink():
                    shutil.rmtree(split_dir)
                for old_file in list(self.output_dir.iterdir()):
                    if old_file.is_file() and (
                        old_file.name in ("urls.txt", "urls.csv", "summary.csv", "summary.json", "structure_tree.json")
                        or old_file.name.endswith("summary.xlsx")
                    ):
                        try:
                            old_file.unlink()
                        except Exception:
                            pass
            else:
                self._cached_before_urls = self.store.get_stats()["discovered_urls"]
                if self._cached_before_urls > 0:
                    prep = self.store.prepare_supplement(
                        seed_urls=self.policy.seed_urls,
                        retry_failed=True,
                        refresh_structure=True,
                    )
                    self.log(
                        "STAGE",
                        f"已选择「基于缓存补充抓取」：命中历史缓存 {self._cached_before_urls} 条 URL"
                        f"（恢复在途 {prep['recovered_in_progress']}、重试失败 {prep['retried_failed']}、"
                        f"重扫主结构入口 {prep['refreshed_structure']}），已缓存详细页自动跳过，完成后生成新汇总表 {self._xlsx_filename}。",
                    )
                else:
                    self.store.reset_in_progress_to_pending()
                    self.log("INFO", f"本任务从空缓存开始抓取，报告将保存为 {self._xlsx_filename}。")

            self.store.set_meta("entry_url", self.policy.entry_url)
            self.store.set_meta("scope", self.policy.scope)
            self.store.set_meta("scope_description", self.policy.description)
            self.store.set_meta("domain_dir_name", self.output_dir.name)
            self.store.set_meta("cache_mode", self._cache_mode)
            self.store.set_meta("request", self.req.to_dict())

            # Optional Site Adapter detection (e.g. Huawei Community)
            adapter: HuaweiCommunityAdapter | None = None
            if self.req.enable_site_adapters:
                adapter = HuaweiCommunityAdapter.match(self.policy, self.client)
                if adapter is not None:
                    with self._state_lock:
                        self._adapter_name = adapter.name
                    self.log(
                        "STAGE",
                        f"已自动匹配站点适配器 [{adapter.name}]，将结合官方 API 与通用引擎补全结构与详情。",
                    )

            # Seed entry URLs into structure phase
            for seed in self.policy.seed_urls:
                self._record_and_enqueue(
                    url=seed,
                    depth=0,
                    parent_url="",
                    anchor_text="入口页",
                    in_nav=True,
                    source="seed",
                    force_phase="structure",
                    enqueue=True,
                )

            # Probe entry page first (handles canonical redirects like http->https or apex->www before sitemap/BFS)
            homepage_html = ""
            if self._crawled_this_run == 0:
                seed_batch = self.store.pop_next_batch("structure", batch_size=1)
                if seed_batch:
                    with self._state_lock:
                        self._active_workers += 1
                    try:
                        # Capture homepage HTML for adapter if needed
                        if adapter is not None:
                            try:
                                probe_resp = self.client.request(seed_batch[0]["url"], allow_non_2xx=True)
                                if 200 <= probe_resp.status < 400:
                                    homepage_html = probe_resp.text()
                            except CrawlStoppedError:
                                raise
                            except Exception:
                                pass
                        self._fetch_and_process_item(seed_batch[0], phase_mode="structure")
                    finally:
                        with self._state_lock:
                            self._active_workers = max(0, self._active_workers - 1)

            # Phase 0.5: Robots & Sitemap discovery
            extra_sitemaps = adapter.extra_sitemaps() if adapter is not None else []
            self._discover_robots_and_sitemaps(extra_sitemaps=extra_sitemaps)

            # Phase 1: Main Structure Crawl (先爬主结构)
            self._set_phase("structure")
            self.log(
                "STAGE",
                f"阶段一：开始抓取站点主结构（导航、一级/二级/三级栏目，最大主结构深度={self.req.structure_max_depth}）...",
            )
            if adapter is not None:
                adapter.collect_structure(
                    store=self.store,
                    log=self.log,
                    on_progress=lambda u: self._update_current_url(u),
                    homepage_html=homepage_html,
                )

            structure_cap = self.req.max_pages if self.req.crawl_mode == "structure_only" else (
                max(50, int(self.req.max_pages * 0.45)) if self.req.max_pages > 0 else 0
            )
            self._drain_phase(phase_filter="structure", phase_name="structure", max_pages_cap=structure_cap)

            st_after_p1 = self.store.get_stats()
            self.log(
                "SUCCESS",
                f"主结构抓取完成：发现一级栏目 {st_after_p1['l1_count']} 个、"
                f"二级栏目 {st_after_p1['l2_count']} 个、三级栏目 {st_after_p1['l3_count']} 个，"
                f"结构页 {st_after_p1['structure_urls']} 条，待抓详细队列 {st_after_p1['pending_detail']} 条。",
            )
            # Intermediate snapshot so user can see structure files immediately
            self.export_snapshot(reason="after_structure")

            # Phase 2: Deep Detail Crawl under Main Structure (顺着爬主结构下的详细 URL)
            if self.req.crawl_mode == "two_phase" and not self._stop_event.is_set():
                self._set_phase("detail")
                self.log(
                    "STAGE",
                    f"阶段二：开始顺着主结构递归抓取详细 URL（最大深度={self.req.max_depth}，最大页数={self.req.max_pages or '不限'}）...",
                )
                if adapter is not None:
                    adapter.collect_details(
                        store=self.store,
                        max_urls=self.req.max_pages,
                        log=self.log,
                        on_progress=lambda u: self._update_current_url(u),
                        pause_check=self._wait_if_paused,
                        should_stop=self._stop_event.is_set,
                    )
                if not self._stop_event.is_set():
                    self._drain_phase(
                        phase_filter=None,
                        phase_name="detail",
                        max_pages_cap=self.req.max_pages,
                    )
            else:
                self.log("INFO", f"当前模式为 {self.req.crawl_mode}，跳过阶段二深度页面抓取。")

        except CrawlStoppedError:
            stopped_by_user = True
            self.log("WARN", "任务已按指令中止，正在整理并导出截至目前的全部结果...")
        except Exception as exc:
            with self._state_lock:
                self._status = "error"
                self._error_message = str(exc)
            self.log("ERROR", f"抓取任务发生未预期错误: {exc}")
            self._emit_snapshot(force=True)
            return
        finally:
            self._render_session.close()

        # Phase 3: Final Export to Single-Domain Folder
        self._set_phase("exporting")
        self.store.reset_in_progress_to_pending()
        res = self.export_snapshot(reason="stopped" if stopped_by_user else "completed")
        st_final = self.store.get_stats()

        with self._state_lock:
            self._finished_at = utc_now_iso()
            self._phase = "done"
            self._status = "stopped" if stopped_by_user else "completed"

        self.store.set_meta("last_status", self._status)
        self.store.set_meta("last_finished_at", self._finished_at)

        split_note = ""
        if res.get("split_domain_dirs"):
            split_note = f"；并已按单域名拆分导出 {len(res['split_domain_dirs'])} 个独立子域文件夹"
        added_note = (
            f"（缓存原有 {self._cached_before_urls}，本次补充 +{max(0, st_final['discovered_urls'] - self._cached_before_urls)}）"
            if self._cache_mode == "supplement" and self._cached_before_urls > 0
            else ""
        )
        xlsx_note = f"，Excel 报告：{res['xlsx_filename']}" if res.get("xlsx_filename") else ""
        self.log(
            "SUCCESS",
            f"全部导出完成！共去重 URL {st_final['discovered_urls']} 条{added_note}"
            f"（主结构 {st_final['structure_urls']} / 详细 {st_final['detail_urls']}），"
            f"输出目录：{self.output_dir}{xlsx_note}{split_note}",
        )
        self._emit_snapshot(force=True)

    def _update_current_url(self, url: str) -> None:
        with self._state_lock:
            self._current_url = url
        self._emit_snapshot()

    def wait_finished(self) -> None:
        if self._thread is not None:
            self._thread.join()

    def close(self) -> None:
        try:
            self._render_session.close()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
