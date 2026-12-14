"""Two-phase pausable universal site URL crawler engine."""

from __future__ import annotations

import concurrent.futures
import hashlib
import re
import shutil
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .adapters import BaseSiteAdapter, match_adapter
from .config import AppConfig
from .discovery import AssetCache, PageDiscovery
from .exporter import build_summary_xlsx_name, export_store
from .http_client import CrawlStoppedError, HttpResponse, ResilientHttpClient
from .models import CrawlRequest, LogEntry, TaskSnapshot, local_now_hms, utc_now_iso
from .parser import (
    ExtractedLink,
    ParsedPage,
    guess_default_sitemaps,
    parse_html_page,
    parse_sitemap_bytes,
)
from .runtime import network, renderer
from .runtime.robots import MultiHostRobotsCache, RobotsPolicy
from .scope import ScopePolicy, classify_url, normalize_url
from .simulation.catalog import Agent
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
            ignore_query=req.ignore_query_params,
            strip_query_params=app_config.strip_query_params,
        )
        self._cache_mode = req.effective_cache_mode()
        self._detail_per_pattern = req.effective_detail_per_pattern()
        self._js_render_mode = req.effective_js_render_mode()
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
        self._finished_mono = 0.0
        self._paused_accum_sec = 0.0
        self._pause_started_mono: float | None = None
        self._started_at = ""
        self._finished_at = ""
        self._active_workers = 0
        self._crawled_this_run = 0
        self._detail_pattern_counts: dict[str, int] = {}
        self._sampling = threading.Condition(self._state_lock)
        self._reserved_patterns: dict[str, int] = {}
        self._finish_reason = ""
        self._remaining_sitemaps = 0
        self._sitemap_limit_reached = False
        self._adapter_limit_reached = False
        self._discovery_incomplete = False
        self._pending_work = 0
        self._seen_pagination: set[tuple[str, str, bytes]] = set()
        self._exported_files: list[dict[str, Any]] = []
        self._split_domain_dirs: list[str] = []
        self._logs: deque[LogEntry] = deque(maxlen=600)
        self._last_emit_mono = 0.0
        self._thread: threading.Thread | None = None

        self._render_slots = threading.BoundedSemaphore(min(3, max(req.workers, 1)))
        self._render_unavailable = threading.Event()
        self._render_session = renderer.BrowserSession()
        self._render_asset_cache = AssetCache()
        self._render_results: dict[str, concurrent.futures.Future] = {}
        self._browser_error = ""
        self._render_agent = Agent(
            app_config.user_agent,
            "站点链接发现",
            app_config.user_agent,
            page_headers=(("Accept-Language", app_config.accept_language),),
        )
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
            allow_private_network=app_config.effective_allow_private_network,
            allow_fake_ip=app_config.effective_simulation_allow_fake_ip,
            pause_check=self._wait_if_paused,
            stop_event=self._stop_event,
            redirect_guard=self._guard_redirect,
        )
        self._robots_cache = MultiHostRobotsCache(
            user_agent=app_config.user_agent,
            fetcher=self._fetch_robots_text,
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
        now = self._finished_mono or time.monotonic()
        paused_extra = (now - self._pause_started_mono) if self._pause_started_mono else 0.0
        return max(0.0, now - self._started_mono - self._paused_accum_sec - paused_extra)

    def snapshot(self) -> TaskSnapshot:
        stats = self.store.get_stats()
        with self._state_lock:
            status = self._status
            phase = self._phase
            current_url = self._current_url
            adapter_name = self._adapter_name
            finish_reason = self._finish_reason
            error_msg = self._error_message
            started_at = self._started_at
            finished_at = self._finished_at
            elapsed = round(self._active_elapsed_seconds(), 1)
            crawled_run = self._crawled_this_run
            exported_files = list(self._exported_files)
            split_dirs = list(self._split_domain_dirs)

        pending_total = stats["pending_structure"] + stats["pending_detail"]
        # Cached successes are not work performed in this run.
        crawled_total = crawled_run
        requested = stats["requested_urls"]
        coverage = round(100 * requested / max(1, stats["discovered_urls"]), 2)
        if status == "completed":
            pct = 100.0 if finish_reason in ("exhausted", "structure_only", "sitemap_only") else None
        elif status == "stopped":
            pct = round(min(99.0, 100 * crawled_total / max(1, crawled_total + pending_total)), 1)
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
            js_incomplete_pages=stats["js_incomplete_pages"],
            skipped_by_pattern_limit=stats["skipped_by_pattern_limit"],
            unqueued_urls=stats["unqueued_urls"],
            skipped_robots=stats["skipped_robots"],
            html_pages=stats["html_pages"],
            redirect_urls=stats["redirect_urls"],
            requested_this_run=crawled_run,
            requested_urls=requested,
            coverage_pct=coverage,
            finish_reason=finish_reason,
            remaining_sitemaps=self._remaining_sitemaps,
            sitemap_limit_reached=self._sitemap_limit_reached,
            adapter_limit_reached=self._adapter_limit_reached,
            l1_count=stats["l1_count"],
            l2_count=stats["l2_count"],
            l3_count=stats["l3_count"],
            host_count=stats["host_count"],
            max_pages=self.req.max_pages,
            detail_per_pattern=self._detail_per_pattern,
            progress_pct=pct,
            pages_per_sec=speed,
            elapsed_seconds=elapsed,
            started_at=started_at,
            finished_at=finished_at,
            error_message=error_msg,
            by_page_type=stats["by_page_type"],
            by_host=stats["by_host"],
            exported_files=exported_files,
            split_domain_dirs=split_dirs,
        )

    def _emit_snapshot(self, force: bool = False) -> None:
        if not self.on_event:
            return
        now = time.monotonic()
        with self._state_lock:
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
            if self._status in ("running", "pausing", "paused", "stopping"):
                return
            self._status = "running"
            self._started_mono = time.monotonic()
            self._started_at = utc_now_iso()
        self._thread = threading.Thread(target=self._run, name=f"crawler-{self.task_id}", daemon=True)
        self._thread.start()

    def run_blocking(self) -> TaskSnapshot:
        """Run synchronously and return a snapshot after final export."""
        with self._state_lock:
            self._status = "running"
            self._started_mono = time.monotonic()
            self._started_at = utc_now_iso()
        self._run()
        return self.snapshot()

    def pause(self) -> dict[str, Any]:
        with self._state_lock:
            if self._stop_event.is_set() or self._status == "stopping":
                return {"ok": False, "status": self._status, "message": "任务正在停止，无法暂停"}
            if self._status != "running":
                return {"ok": False, "status": self._status, "message": "当前任务未处于运行状态"}
            self._status = "pausing"
            self._pause_started_mono = time.monotonic()
            self._pause_requested.set()
            self._resume_event.clear()
        self.log("WARN", "⏸ 已收到暂停指令，正在等待当前请求安全落盘并暂停...")
        self._emit_snapshot(force=True)
        threading.Thread(target=self._finalize_pause_snapshot, daemon=True).start()
        return {"ok": True, "status": "pausing", "message": "正在暂停..."}

    def _finalize_pause_snapshot(self) -> None:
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
        try:
            self.export_snapshot(reason="paused")
        except Exception as exc:
            self.log("ERROR", f"暂停快照导出失败，仍可继续抓取：{exc}")
            with self._state_lock:
                if self._status == "pausing":
                    self._status = "paused"
            self._emit_snapshot(force=True)
            return
        with self._state_lock:
            if self._stop_event.is_set() or not self._pause_requested.is_set():
                return
            if self._status == "pausing":
                self._status = "paused"
        self.log("SUCCESS", f"⏸ 任务已暂停，当前阶段结果已导出至 {self.output_dir}，可随时点击「继续抓取」。")
        self._emit_snapshot(force=True)

    def resume(self) -> dict[str, Any]:
        with self._state_lock:
            if self._stop_event.is_set() or self._status == "stopping":
                return {"ok": False, "status": self._status, "message": "任务正在停止，无法恢复"}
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
            if self._phase in ("exporting", "done"):
                return {"ok": False, "status": self._status, "message": "抓取已结束，正在整理结果"}
            if self._status == "stopping":
                return {"ok": False, "status": "stopping", "message": "任务正在停止并导出，请稍候..."}
            if self._status in ("completed", "stopped", "error", "idle"):
                return {"ok": False, "status": self._status, "message": "当前任务已结束"}
            self._status = "stopping"
            self._stop_event.set()
            self._sampling.notify_all()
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
        """Thread-safe on-demand or automatic export to output/<task>/."""
        with self._export_lock:
            stats = self.store.get_stats()
            cur_total = stats["discovered_urls"]
            extra_meta = {
                "finish_reason": self._finish_reason,
                "requested_this_run": self._crawled_this_run,
                "remaining_sitemaps": self._remaining_sitemaps,
                "sitemap_limit_reached": self._sitemap_limit_reached,
                "adapter_limit_reached": self._adapter_limit_reached,
                "max_pages": self.req.max_pages,
                "max_sitemaps": self.req.max_sitemaps,
                "max_adapter_urls": self.req.max_adapter_urls,
                "js_incomplete_pages": stats["js_incomplete_pages"],
                "detail_per_pattern": self._detail_per_pattern,
                "skipped_by_pattern_limit": stats["skipped_by_pattern_limit"],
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

    def _fetch_robots_text(self, robots_url: str) -> tuple[int, str]:
        self._wait_if_paused()
        resp = self.client.request(robots_url, allow_non_2xx=True)
        if resp.truncated:
            return 206, ""
        return resp.status, (resp.text() if 200 <= resp.status < 300 and resp.body else "")

    def _can_fetch_robots(self, url: str) -> bool:
        if not self.req.respect_robots:
            return True
        try:
            allowed = self._robots_cache.can_fetch(url)
            delay = self._robots_cache.crawl_delay(url)
            if delay is not None and delay > 0:
                host = (urlsplit(url).hostname or "").lower()
                self.client.set_host_min_delay(host, delay)
            return allowed
        except CrawlStoppedError:
            raise
        except Exception as exc:
            self.log("WARN", f"无法确认 robots.txt 权限，暂缓访问 {url}（{exc}）")
            return False

    def _normalize(self, raw: str, base_url: str | None = None) -> str | None:
        return normalize_url(raw, base_url, self.req.ignore_query_params, self.app_config.strip_query_params)

    def _guard_redirect(self, current: str, target: str) -> str:
        # Check the actual redirect target (including its query) before each request.
        normalized = normalize_url(target)
        if not normalized:
            return "无效重定向地址"
        if not self.policy.allows(normalized):
            # Permit the initial host's canonical alias only, keeping directory boundaries.
            tentative = replace(self.policy, accepted_hosts=self.policy.accepted_hosts.copy())
            if current in self.policy.seed_urls or urlsplit(current).hostname == urlsplit(normalized).hostname:
                tentative.register_redirect_host(normalized)
            if not tentative.allows(normalized):
                return "重定向超出抓取范围"
        if not self._can_fetch_robots(target):
            return "robots.txt 未允许访问重定向目标"
        return ""

    def _reserve_detail_pattern_slot(self, pattern: str) -> bool:
        # Pending attempts must not permanently consume slots when a request fails.
        with self._sampling:
            while True:
                if self._stop_event.is_set():
                    raise CrawlStoppedError("Task stopped")
                done = self._detail_pattern_counts.get(pattern, 0)
                if done >= self._detail_per_pattern:
                    return False
                active = self._reserved_patterns.get(pattern, 0)
                if done + active < self._detail_per_pattern:
                    self._reserved_patterns[pattern] = active + 1
                    return True
                self._sampling.wait(timeout=0.3)

    def _finish_sample(self, pattern: str, success: bool) -> None:
        with self._sampling:
            self._reserved_patterns[pattern] -= 1
            count = self._detail_pattern_counts.get(pattern, 0) + int(success)
            self._detail_pattern_counts[pattern] = count
            self._sampling.notify_all()
        if success and count >= self._detail_per_pattern:
            self.store.skip_pending_pattern(pattern)

    def _should_render_js(
        self,
        parsed: ParsedPage,
        item_phase: str,
        static_in_scope_links: int,
    ) -> bool:
        if not parsed.has_javascript:
            return False
        mode = self._js_render_mode
        if mode == "off":
            return False
        if mode == "all":
            return True
        if mode == "structure_only":
            return item_phase == "structure"
        # mode == "auto": render all main structure pages, plus detail pages that look JS-driven/SPA
        if item_phase == "structure":
            return True
        if parsed.has_spa_shell:
            return True
        return static_in_scope_links < 3

    def _candidate(
        self, url: str, depth: int, source: str, *, parent_url: str = "",
        anchor_text: str = "", in_nav: bool = False, lastmod: str = "",
    ) -> dict[str, Any]:
        info = classify_url(url, self.policy, depth, in_nav, self.req.structure_max_depth)
        if source == "pagination":
            info.update(is_pagination=True, page_type="list", is_structure=False)
        structure = info.pop("is_structure")
        phase = "structure" if depth == 0 or structure else "detail"
        return dict(info, url=url, depth=depth, phase=phase, source=source,
                    parent_url=parent_url, anchor_text=anchor_text, in_nav=in_nav, lastmod=lastmod)

    def _ingest_candidates(self, rows: list[dict[str, Any]]) -> int:
        """Record candidates even when a budget or the requested mode prevents fetching."""
        accepted, queue = [], []
        for row in rows:
            if row["source"].startswith("adapter:"):
                url = self._normalize(row["url"])
                if not url or not self.policy.allows(url):
                    continue
                row["url"] = url
            depth = row["depth"]
            if depth > self.req.structure_max_depth:
                row["phase"] = "detail"
            accepted.append(row)
            if depth > self.req.max_depth:
                row["skip_reason"] = "depth_limit"
                continue
            if row["phase"] != "structure" and self.req.crawl_mode != "two_phase":
                row["skip_reason"] = "mode"
                continue
            if depth == 0:
                priority = 0
            elif row["phase"] == "structure":
                priority = 10 if row.get("in_nav") else 15
            elif row.get("is_pagination") or row["page_type"] in ("list", "section", "forum", "gallery", "subforum"):
                priority = 30
            else:
                priority = 60 if row["source"] != "sitemap" else 65
            queue.append(dict(row, priority=priority))
        written = self.store.upsert_urls(accepted)
        if queue:
            self.store.enqueue_many(queue)
        return written

    def _capture_rendered_page(self, response: HttpResponse) -> dict[str, Any]:
        """One capture per final URL, including concurrent redirect aliases."""
        with self._state_lock:
            existing = self._render_results.get(response.url)
            if existing is None:
                future = concurrent.futures.Future()
                self._render_results[response.url] = future
        if existing is not None:
            return existing.result()
        try:
            with self._render_slots:
                self._wait_if_paused()
                if self._render_unavailable.is_set():
                    result = {"status": "skipped", "reason": self._browser_error}
                else:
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
                            response.url, self._render_agent, self._render_robots, self.req.timeout,
                            discovery=PageDiscovery(response, asset_cache=self._render_asset_cache),
                        )
            self._wait_if_paused()
        except CrawlStoppedError as exc:
            future.set_exception(exc)
            raise
        except Exception as exc:
            # A renderer failure must never discard links from the original HTML.
            result = {"status": "failed", "reason": str(exc)[:500]}
        status, reason = result.get("status"), result.get("reason", "")
        if status == "skipped":
            with self._state_lock:
                first_warning = not self._render_unavailable.is_set()
                self._browser_error = reason
                self._render_unavailable.set()
            if first_warning:
                self.log("WARN", f"JS 链接发现不可用，本次继续静态抓取。{reason}")
        elif status != "passed":
            self.log("WARN", f"JS 链接发现未完成 ({response.url})：{reason}")
        # Retain only compact evidence for aliases, not a copy of every page's links.
        future.set_result({key: result[key] for key in ("status", "reason", "rendered_content") if key in result})
        return result

    def _parse_document(
        self, item: dict[str, Any], resp: HttpResponse, final_url: str, phase_mode: str, row: dict[str, Any],
    ) -> tuple[str, list[dict[str, Any]]]:
        html = resp.text()
        parsed = parse_html_page(html, final_url, discover_components=self.req.discover_js_links)
        if parsed.page_type_hint and not item.get("is_pagination") and item["depth"] > 0:
            row["page_type"] = parsed.page_type_hint
        row.update(title=parsed.best_title, canonical_url=parsed.canonical_url, content_hash=parsed.content_hash)
        row["extra_json"] = {"seo": {
            "h1": parsed.h1,
            "description": parsed.description,
            "meta_robots": parsed.meta_robots,
            "hreflang": parsed.hreflang,
            "schema_types": parsed.schema_types,
        }}
        links: dict[str, ExtractedLink] = {}

        def add(link: ExtractedLink) -> None:
            target = self._normalize(link.href, parsed.base_href)
            if target and self.policy.allows(target):
                if target not in links or link.source == "pagination":
                    links[target] = link

        for link in parsed.links:
            add(link)
        # Repeated menu links and a self-link say little about whether the page has loaded.
        meaningful = sum(url != final_url and not link.in_nav and not link.in_footer for url, link in links.items())
        retry_js = item.get("retry_js") and self._js_render_mode in ("auto", "all")
        list_page = self._js_render_mode == "auto" and row["page_type"] == "list"
        if parsed.has_javascript and (retry_js or list_page or self._should_render_js(parsed, item["phase"], meaningful)):
            result = self._capture_rendered_page(resp)
            evidence = result.get("rendered_content") or {}
            row.update(
                js_status=result.get("status", "failed"),
                js_error=str(result.get("reason", ""))[:500],
                rendered_title=evidence.get("title", ""),
                rendered_canonical=evidence.get("canonical", ""),
                rendered_h1=evidence.get("h1", ""),
                rendered_body_length=evidence.get("body_text_length", 0),
            )
            for candidate in result.get("links", []):
                if not isinstance(candidate, dict):
                    continue
                href, source = candidate.get("href"), candidate.get("source")
                if source in ("rendered_link", "card_navigation", "pagination") and isinstance(href, str) and len(href) <= 8192:
                    add(ExtractedLink(href, str(candidate.get("anchor_text", ""))[:160],
                                      in_nav=bool(candidate.get("in_nav")), source=source))
        elif not parsed.has_javascript:
            row["js_status"] = "no_script"
        elif item.get("retry_js"):
            row["js_status"] = ""  # Retain unresolved evidence if the new mode excludes this page.
        else:
            row["js_status"] = "off" if self._js_render_mode == "off" else "not_needed"

        candidates = []
        for target, link in links.items():
            source = link.source or ("nav" if link.in_nav else f"{phase_mode}_crawl")
            candidate = self._candidate(target, item["depth"] + 1, source, parent_url=final_url,
                                        anchor_text=link.anchor_text, in_nav=link.in_nav)
            # Sibling pages in one pagination chain should not exhaust click depth.
            if item.get("is_pagination") and candidate["is_pagination"] and (
                source == "pagination" or candidate["url_pattern"] == row["url_pattern"]
            ):
                candidate["depth"] = item["depth"]
            candidates.append(candidate)

        row["outlinks_count"] = len(candidates)
        if item.get("is_pagination") and any(c["is_pagination"] for c in candidates):
            # Do not follow an endless "next" series serving the same result set.
            child_urls = sorted(c["url"] for c in candidates if not c["is_pagination"])
            digest = hashlib.sha256("\n".join(child_urls).encode()).digest()
            signature = (row["url_pattern"], parsed.content_hash, digest)
            with self._state_lock:
                repeated = signature in self._seen_pagination
                self._seen_pagination.add(signature)
            if repeated:
                # Return to the normal depth limit when the list stops yielding results.
                for child in candidates:
                    if child["is_pagination"]:
                        child["depth"] = item["depth"] + 1
                self.log("INFO", f"分页内容重复，恢复常规深度限制：{final_url}")
        for label, sources in (("组件配置", {"component_link"}), ("JS", {"rendered_link", "card_navigation"})):
            count = sum(c["source"] in sources for c in candidates)
            if count:
                self.log("INFO", f"{label} 补充发现 {count} 个范围内链接：{final_url}")
        return html, candidates

    def _fetch_and_process_item(self, item: dict[str, Any], phase_mode: str) -> str:
        url, depth, phase = item["url"], item["depth"], item["phase"]
        if depth > self.req.max_depth or (self.req.crawl_mode != "two_phase" and depth > self.req.structure_max_depth):
            self.store.mark_queue_status(url, "skipped_depth")
            return ""
        info = classify_url(url, self.policy, depth, phase == "structure", self.req.structure_max_depth)
        if item.get("is_pagination"):
            info.update(is_pagination=True, page_type="list")
        page_type = item.get("page_type") or info["page_type"]
        pattern = item.get("url_pattern") or info["url_pattern"]
        sample = (self._detail_per_pattern > 0 and phase != "structure" and pattern
                  and page_type in ("detail", "topic", "other") and not info["is_pagination"]
                  and not item.get("already_crawled") and not item.get("retry_js"))
        if sample and not self._reserve_detail_pattern_slot(pattern):
            self.store.mark_queue_status(url, "skipped_pattern_limit")
            return ""

        success = False
        try:
            self._wait_if_paused()
            if not self.policy.allows(url):
                self.store.mark_queue_status(url, "skipped_depth", "out_of_scope")
                return ""
            if not self._can_fetch_robots(url):
                self.store.mark_queue_status(url, "skipped")
                return ""
            with self._state_lock:
                self._current_url = url
            self._emit_snapshot()
            row = dict(info, url=url, depth=depth, phase=phase, page_type=page_type, url_pattern=pattern,
                       anchor_text=item.get("anchor_text", ""), parent_url=item.get("parent_url", ""),
                       source=f"{phase_mode}_crawl", is_crawled=-1)
            try:
                resp = self.client.request(url, allow_non_2xx=True, skip_binary_body=True)
            except CrawlStoppedError:
                raise
            except Exception as exc:
                row.update(source="crawl_error", error_msg=str(exc)[:500], crawled_at=utc_now_iso())
                self.store.upsert_urls([row])
                self.store.mark_queue_status(url, "failed")
                return ""
            finally:
                with self._state_lock:
                    self._crawled_this_run += 1

            final_url = self._normalize(resp.url) or url
            if depth == 0 and final_url != url and not resp.redirect_blocked_reason:
                with self._state_lock:
                    self.policy.register_redirect_host(final_url)
            error = resp.redirect_blocked_reason
            if not error and not self.policy.allows(final_url):
                error = f"重定向超出抓取范围: {final_url[:220]}"
            if not error and not 200 <= resp.status < 300:
                error = f"HTTP {resp.status}"
            mime = resp.content_type.partition(";")[0].strip().lower()
            is_html = "html" in mime or (not mime and b"<html" in resp.body[:2048].lower())
            if not mime and is_html:
                mime = "text/html"
            if resp.truncated:
                error = "响应体超过读取上限，内容不完整"
            row.update(
                original_status=resp.redirect_chain[0]["status_code"] if resp.redirect_chain else resp.status,
                final_url=resp.url,
                redirect_chain=resp.redirect_chain,
                http_status=resp.status, content_type=mime, is_crawled=-1 if error else 1,
                error_msg=error, crawled_at=utc_now_iso(),
            )
            html, candidates = "", []
            if is_html and resp.body and (not error or (resp.truncated and 200 <= resp.status < 300
                                                        and self.policy.allows(final_url))):
                html, candidates = self._parse_document(item, resp, final_url, phase_mode, row)
            self.store.upsert_urls([row])
            self._ingest_candidates(candidates)
            retryable = (resp.status in (408, 425, 429) or resp.status >= 500 or resp.truncated
                         or bool(resp.redirect_blocked_reason))
            self.store.mark_queue_status(url, "failed" if retryable else "done")
            success = not error and row["page_type"] in ("detail", "topic", "other")
            return html
        except CrawlStoppedError:
            self.store.mark_queue_status(url, "pending")
            raise
        finally:
            if sample:
                self._finish_sample(pattern, success)
            self._emit_snapshot()

    def _discover_robots_and_sitemaps(self, extra_sitemaps: list[str] | None = None) -> int:
        if not self.req.use_sitemap:
            return 0  # Page and adapter requests check robots independently.
        self._set_phase("sitemap")
        origin = f"{self.policy.scheme}://{self.policy.entry_netloc}"
        robots_url = f"{origin}/robots.txt"
        sitemap_candidates: list[str] = []

        self.log("INFO", f"正在检查 robots.txt: {robots_url}")
        try:
            self._wait_if_paused()
            rules, declared_sitemaps = self._robots_cache.load_origin(origin)
            if rules is not None:
                delay = rules.crawl_delay(self.app_config.user_agent)
                if delay is not None and delay > 0 and self.req.respect_robots:
                    self.client.set_host_min_delay(self.policy.entry_host, delay)
                    self.log("INFO", f"遵守 robots.txt Crawl-delay={delay}s ({self.policy.entry_host})")
            sitemap_candidates.extend(declared_sitemaps)
            if declared_sitemaps:
                self.log("INFO", f"从 robots.txt 发现 {len(declared_sitemaps)} 个 Sitemap 入口。")
        except CrawlStoppedError:
            raise
        except Exception as exc:
            self.log("WARN", f"读取 robots.txt 跳过 ({exc})")

        # Finish a capped or interrupted scan before starting a fresh index scan.
        backlog = self.store.get_meta("pending_sitemaps") if self._cache_mode == "supplement" else None
        paths = set(re.findall(r"[a-z0-9]+", self.policy.subpath_prefix.lower()))

        def priority(url: str) -> int:
            return -len(paths.intersection(re.findall(r"[a-z0-9]+", urlsplit(url).path.lower())))

        guessed = guess_default_sitemaps(self.policy.entry_url, self.policy.subpath_prefix)
        visited = set(self.store.get_meta("visited_sitemaps") or []) if backlog else set()
        queue_sm: deque[str] = deque()
        scheduled = set(visited)

        def schedule(urls: list[str], base_url: str) -> None:
            new = []
            for raw in urls:
                url = normalize_url(raw, base_url=base_url)
                if url and url not in scheduled:
                    scheduled.add(url)
                    new.append(url)
            queue_sm.extend(sorted(new, key=priority))

        if backlog:
            schedule(backlog, origin + "/")
            fallback = bool(self.store.get_meta("sitemap_fallback_pending"))
        else:
            schedule([*(extra_sitemaps or []), *sitemap_candidates], origin + "/")
            if self.policy.scope == "subpath":
                # Probe regional paths too, after any explicitly declared indexes.
                schedule(guessed[:-2], origin + "/")
            fallback = True
        total_urls_added = 0
        attempts = 0
        current = ""
        try:
            while queue_sm or fallback:
                if not queue_sm:
                    fallback = False
                    if total_urls_added == 0:
                        schedule(guessed, origin + "/")
                    if not queue_sm:
                        break
                if self.req.max_sitemaps > 0 and attempts >= self.req.max_sitemaps:
                    self._sitemap_limit_reached = True
                    break
                current = ""
                self._wait_if_paused()
                current = queue_sm.popleft()
                self._update_current_url(current)
                attempts += 1
                visited.add(current)
                if not self._can_fetch_robots(current):
                    self.log("WARN", f"robots.txt 未允许读取 Sitemap，跳过 {current}")
                    self._discovery_incomplete = True
                    continue
                try:
                    resp = self.client.request(
                        current, headers={"Accept": "application/xml,text/xml,*/*"},
                        allow_non_2xx=True, max_bytes=32 * 1024 * 1024, redirect_allowed=self._can_fetch_robots,
                    )
                    if resp.redirect_blocked_reason:
                        raise ValueError(resp.redirect_blocked_reason)
                    if resp.status in (404, 410) and current in guessed:
                        continue
                    if resp.status >= 400 or not resp.body or resp.truncated:
                        raise ValueError(f"HTTP {resp.status}，响应为空、异常或被截断")
                    parsed = parse_sitemap_bytes(resp.body, current)
                except CrawlStoppedError:
                    raise
                except Exception as exc:
                    self.log("WARN", f"读取 Sitemap 失败 ({current})：{exc}")
                    self._discovery_incomplete = True
                    continue
                if parsed["kind"] == "sitemapindex":
                    schedule(parsed["sub_sitemaps"], resp.url)
                    self.log("INFO", f"解析 Sitemap 索引 {current}，待处理 {len(queue_sm)} 份。")
                    continue

                rows = []
                hits = 0
                for entry in parsed["urls"]:
                    url = self._normalize(entry["url"], resp.url)
                    if url and self.policy.allows(url):
                        rows.append(self._candidate(url, 1, "sitemap", parent_url=current,
                                                    lastmod=entry.get("lastmod", "")))
                    if len(rows) >= 500:
                        self._wait_if_paused()
                        hits += self._ingest_candidates(rows)
                        rows.clear()
                hits += self._ingest_candidates(rows)
                total_urls_added += hits
                self.log("INFO", f"解析 Sitemap {current}，命中范围内 {hits} 条 URL。")
                self._emit_snapshot()
        except CrawlStoppedError:
            if current:
                visited.discard(current)
                queue_sm.appendleft(current)
            raise
        finally:
            self._remaining_sitemaps = len(queue_sm)
            self.store.set_meta("sitemap_fallback_pending", bool(queue_sm and fallback and not total_urls_added))
            self.store.set_meta("pending_sitemaps", list(queue_sm))
            self.store.set_meta("visited_sitemaps", sorted(visited) if queue_sm else [])

        if self._sitemap_limit_reached:
            self.log("WARN", f"本轮已检查 {attempts} 份 Sitemap，剩余 {len(queue_sm)} 份已保存，续抓时优先处理。")
        self.log("INFO", f"Sitemap 阶段命中 {total_urls_added} 条地址，重复项按 URL 合并。")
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
                return (self._crawled_this_run + in_flight) >= max_pages_cap

        def worker_loop() -> None:
            nonlocal in_flight
            while True:
                if self._stop_event.is_set():
                    return
                try:
                    self._wait_if_paused()
                except CrawlStoppedError:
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
                        batch = self.store.pop_next_batch(
                            phase_filter, batch_size=1,
                            defer_refresh=bool(phase_filter and self._pending_work and self.req.crawl_mode == "two_phase"),
                        )
                        if batch:
                            item = batch[0]
                            in_flight += 1
                            break
                        if in_flight == 0:
                            cond.notify_all()
                            return
                        cond.wait(timeout=0.3)

                if item is None:
                    continue

                with self._state_lock:
                    self._active_workers += 1
                try:
                    self._fetch_and_process_item(item, phase_mode=phase_name)
                except CrawlStoppedError:
                    return
                except Exception as exc:
                    self._discovery_incomplete = True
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
                    raise RuntimeError(f"工作线程异常: {exc}") from exc
        self._wait_if_paused()

    # ---------------- Main Crawl Pipeline ----------------

    def _run(self) -> None:
        try:
            self._crawl()
        except CrawlStoppedError:
            self._stop_event.set()
            self.log("WARN", "任务已按指令中止，正在整理并导出已抓取结果。")
        except Exception as exc:
            self._fail_task(exc, "error")
            return
        finally:
            self._render_session.close()
            self.client.close()
            self._render_results.clear()
            self._seen_pagination.clear()

        try:
            self._finalize()
        except Exception as exc:
            self._fail_task(exc, "export_error")

    def _fail_task(self, exc: Exception, reason: str) -> None:
        with self._state_lock:
            self._status = "error"
            self._finished_mono = time.monotonic()
            self._finished_at = utc_now_iso()
            self._finish_reason = reason
            self._error_message = str(exc)
        self.log("ERROR", f"任务失败（{reason}）：{exc}")
        try:
            self.store.reset_in_progress_to_pending()
            self.store.set_meta("last_status", "error")
            self.store.set_meta("last_finished_at", self._finished_at)
            self.store.set_meta("finish_reason", reason)
            self._emit_snapshot(force=True)
        except Exception as recovery_error:
            self.log("ERROR", f"保存失败状态时出错：{recovery_error}")

    def _crawl(self) -> None:
        self._set_phase("init")
        self.log("STAGE", f"启动抓取任务：{self.policy.entry_url}")
        self.log("INFO", f"抓取范围：{self.policy.description}")
        self.log("INFO", f"输出目录：{self.output_dir}")
        if self.req.crawl_mode == "two_phase" and self._detail_per_pattern > 0:
            self.log("INFO", f"详情页抽样上限：每种泛化 URL 模板最多抓取 {self._detail_per_pattern} 条详情页。")

        if self._cache_mode == "supplement" and self.policy.scope == "subpath" and (
            not self.store.get_meta("entry_url") or self.store.get_meta("refresh_legacy_snapshot")
        ):
            imported = self.store.import_legacy_subpath(self.app_config.output_dir, self.policy)
            if imported:
                self.log("INFO", f"从旧域名缓存恢复了 {self.policy.subpath_prefix} 范围的 {imported} 条 URL。")
        self.store.set_meta("refresh_legacy_snapshot", False)
        if self._cache_mode == "clear":
            self.log("WARN", "正在清空本任务的缓存与旧报表...")
            self.store.clear_all()
            self.store.set_meta("pending_sitemaps", [])
            self.store.set_meta("visited_sitemaps", [])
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
                    max_depth=self.req.max_depth,
                    retry_js=self._js_render_mode != "off",
                    retry_js_details=self._js_render_mode in ("auto", "all"),
                    rerender_all=self._js_render_mode == "all",
                    include_details=self.req.crawl_mode == "two_phase",
                    structure_max_depth=self.req.structure_max_depth,
                )
                self._pending_work = prep["pending_work"]
                self.log(
                    "STAGE",
                    f"已选择「基于缓存补充抓取」：命中历史缓存 {self._cached_before_urls} 条 URL"
                    f"（恢复在途 {prep['recovered_in_progress']}、重试失败 {prep['retried_failed']}、"
                    f"补渲染 {prep['retried_js']}、回填队列 {prep['backfilled']}、刷新入口 {prep['refreshed_structure']}）。",
                )
            else:
                self.store.reset_in_progress_to_pending()
                self.log("INFO", f"本任务从空缓存开始抓取，报告将保存为 {self._xlsx_filename}。")

        # Restore already-crawled per-pattern detail counts (matters for supplement/resume)
        with self._state_lock:
            self._detail_pattern_counts = self.store.count_crawled_details_by_pattern()

        self.store.set_meta("entry_url", self.policy.entry_url)
        self.store.set_meta("scope", self.policy.scope)
        self.store.set_meta("scope_description", self.policy.description)
        self.store.set_meta("domain_dir_name", self.output_dir.name)
        self.store.set_meta("cache_mode", self._cache_mode)
        self.store.set_meta("request", self.req.to_dict())
        self.store.set_meta("last_status", "running")
        self.store.set_meta("finish_reason", "")

        # Optional Site Adapter detection via registry
        adapter: BaseSiteAdapter | None = None
        if self.req.enable_site_adapters:
            adapter = match_adapter(self.policy, self.client)
            if adapter is not None:
                with self._state_lock:
                    self._adapter_name = adapter.name
                adapter.ingest = self._ingest_candidates
                adapter.can_fetch = self._can_fetch_robots
                if self._cache_mode == "supplement":
                    adapter.on_prepare_supplement(self.store)
                self.log(
                    "STAGE",
                    f"已自动匹配站点适配器 [{adapter.display_name or adapter.name}]，将结合官方接口与通用引擎补全结构与详情。",
                )

        seeds = self.policy.seed_urls
        self._ingest_candidates([self._candidate(seed, 0, "seed", anchor_text="入口页", in_nav=True)
                                 for seed in seeds])
        # When the entire budget is one request, an already visited seed must
        # not prevent the remaining queue from advancing on every supplement.
        homepage_html = ""
        if not (self._pending_work and self.req.max_pages == 1):
            seed = self.store.pop_seed(seeds[0])
            if seed:
                with self._state_lock:
                    self._active_workers += 1
                try:
                    homepage_html = self._fetch_and_process_item(seed, phase_mode="structure")
                finally:
                    with self._state_lock:
                        self._active_workers -= 1
        self._wait_if_paused()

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

        structure_cap = self.req.max_pages
        if structure_cap > 0 and self.req.crawl_mode == "two_phase":
            structure_cap = max(1, int(structure_cap * 0.45))

        self._drain_phase(phase_filter="structure", phase_name="structure", max_pages_cap=structure_cap)

        st_after_p1 = self.store.get_stats()
        self.log(
            "SUCCESS",
            f"主结构抓取完成：发现一级栏目 {st_after_p1['l1_count']} 个、"
            f"二级栏目 {st_after_p1['l2_count']} 个、三级栏目 {st_after_p1['l3_count']} 个，"
            f"结构页 {st_after_p1['structure_urls']} 条，待抓详细队列 {st_after_p1['pending_detail']} 条。",
        )
        if self.req.crawl_mode == "two_phase":
            self.export_snapshot(reason="after_structure")
            self._wait_if_paused()

        # Phase 2: Deep Detail Crawl under Main Structure (顺着爬主结构下的详细 URL)
        if self.req.crawl_mode == "two_phase" and not self._stop_event.is_set():
            self._set_phase("detail")
            pat_desc = f"，每模板抽样={self._detail_per_pattern}" if self._detail_per_pattern > 0 else "，每模板不限"
            self.log(
                "STAGE",
                f"阶段二：开始顺着主结构递归抓取详细 URL（最大深度={self.req.max_depth}，最大页数={self.req.max_pages or '不限'}{pat_desc}）...",
            )
            if adapter is not None:
                adapter.collect_details(
                    store=self.store,
                    max_urls=self.req.max_adapter_urls,
                    log=self.log,
                    on_progress=lambda u: self._update_current_url(u),
                    pause_check=self._wait_if_paused,
                    should_stop=self._stop_event.is_set,
                )
                self._adapter_limit_reached = adapter.limit_reached
            if self._detail_per_pattern:
                for pattern, count in self._detail_pattern_counts.items():
                    if count >= self._detail_per_pattern:
                        self.store.skip_pending_pattern(pattern)
            if self.req.max_pages > 1 and st_after_p1["pending_structure"]:
                # Reserve some of a finite budget for lists and detail pages,
                # then let both queues use any leftover slots.
                self._drain_phase("detail", "detail", max(2, int(self.req.max_pages * 0.8)))
            if not self._stop_event.is_set():
                self._drain_phase(
                    phase_filter=None,
                    phase_name="detail",
                    max_pages_cap=self.req.max_pages,
                )
        else:
            self.log("INFO", f"当前模式为 {self.req.crawl_mode}，跳过阶段二深度页面抓取。")

        if adapter is not None and adapter.incomplete:
            self._discovery_incomplete = True

    def _completion_reason(self, stats: dict[str, Any]) -> str:
        if self._stop_event.is_set():
            return "stopped"
        if self.req.max_pages and self._crawled_this_run >= self.req.max_pages and (
            stats["pending_structure"] or stats["pending_detail"]
        ):
            return "page_limit"
        if self._sitemap_limit_reached:
            return "sitemap_limit"
        if self._adapter_limit_reached:
            return "adapter_limit"
        if (self._discovery_incomplete or stats["js_incomplete_pages"] or stats["failed_pages"]
                or stats["pending_structure"] or stats["pending_detail"] or stats["skipped_robots"]):
            return "partial"
        if self.req.crawl_mode != "two_phase":
            return self.req.crawl_mode
        if stats["unqueued_urls"] or stats["skipped_by_pattern_limit"]:
            return "partial"
        return "exhausted"

    def _finalize(self) -> None:
        self._set_phase("exporting")
        self.store.reset_in_progress_to_pending()
        stats = self.store.get_stats()
        self._finish_reason = self._completion_reason(stats)
        status = "stopped" if self._finish_reason == "stopped" else "completed"
        for key, value in {
            "finish_reason": self._finish_reason,
            "requested_this_run": self._crawled_this_run,
            "adapter_limit_reached": self._adapter_limit_reached,
            "sitemap_limit_reached": self._sitemap_limit_reached,
        }.items():
            self.store.set_meta(key, value)
        self.export_snapshot(reason=status)
        finished_at = utc_now_iso()
        self.store.set_meta("last_status", status)
        self.store.set_meta("last_finished_at", finished_at)
        with self._state_lock:
            self._finished_mono = time.monotonic()
            self._finished_at = finished_at
            self._phase = "done"
            self._status = status
        self.log(
            "SUCCESS" if self._finish_reason == "exhausted" else "INFO",
            f"已导出（{self._finish_reason}）。发现 {stats['discovered_urls']} 条，"
            f"本轮访问 {self._crawled_this_run} 页，累计成功 HTML {stats['html_pages']} 页，"
            f"模板抽样跳过 {stats['skipped_by_pattern_limit']} 条，未入队 {stats['unqueued_urls']} 条。",
        )
        self._emit_snapshot(force=True)

    def _update_current_url(self, url: str) -> None:
        with self._state_lock:
            self._current_url = url
        self._emit_snapshot()

    def wait_finished(self, timeout: float | None = None) -> bool:
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass
        try:
            self._render_session.close()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
