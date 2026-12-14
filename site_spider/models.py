"""Core data structures for crawl configuration, URL records, and live progress."""

from __future__ import annotations

import datetime as dt
from dataclasses import asdict, dataclass, field
from typing import Any


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_now_hms() -> str:
    return dt.datetime.now().strftime("%H:%M:%S")


def merge_sources(existing: str, incoming: str) -> str:
    parts = {s.strip() for s in (existing or "").split(",") if s.strip()}
    for item in (incoming or "").split(","):
        if item.strip():
            parts.add(item.strip())
    return ",".join(sorted(parts))


@dataclass
class CrawlRequest:
    """Parameters for starting a crawl job (from Web UI or CLI)."""

    url: str
    scope: str = "subpath"  # root | subdomain | subpath
    custom_subpath: str = ""
    crawl_mode: str = "two_phase"  # two_phase | structure_only | sitemap_only
    structure_max_depth: int = 2
    max_depth: int = 5
    max_pages: int = 2000  # 0 = unlimited
    detail_per_pattern: int = 10  # In two_phase mode, max detail pages crawled per URL pattern (0 = unlimited)
    workers: int = 6
    delay: float = 0.2
    timeout: int = 20
    retries: int = 3
    use_sitemap: bool = True
    respect_robots: bool = True
    ignore_query_params: bool = False
    enable_site_adapters: bool = True
    split_subdomain_output: bool = True
    export_xlsx: bool = True
    cache_mode: str = "new"  # new | supplement | clear
    reset_progress: bool = False  # backward-compatible alias for cache_mode="clear"
    discover_js_links: bool = True
    js_render_mode: str = "auto"  # auto | structure_only | all | off
    cache_dir: str = ""
    max_sitemaps: int = 80
    max_adapter_urls: int = 0

    def effective_cache_mode(self) -> str:
        if self.reset_progress or self.cache_mode == "clear":
            return "clear"
        return self.cache_mode

    def effective_detail_per_pattern(self) -> int:
        if self.crawl_mode != "two_phase":
            return 0
        return max(0, int(self.detail_per_pattern or 0))

    def effective_js_render_mode(self) -> str:
        if not self.discover_js_links:
            return "off"
        mode = (self.js_render_mode or "auto").strip().lower()
        return mode if mode in ("auto", "structure_only", "all", "off") else "auto"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LogEntry:
    timestamp: str
    level: str  # INFO | STAGE | WARN | ERROR | SUCCESS
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "level": self.level,
            "message": self.message,
        }


@dataclass
class TaskSnapshot:
    """Real-time task progress state pushed to the UI via SSE / polling."""

    task_id: str
    url: str
    scope: str
    scope_description: str
    crawl_mode: str
    cache_mode: str
    domain_dir_name: str
    output_dir: str
    subpath_prefix: str = ""
    xlsx_filename: str = ""
    status: str = "idle"  # idle | running | pausing | paused | stopping | completed | stopped | error
    phase: str = "init"  # init | sitemap | structure | detail | exporting | done
    phase_label: str = "准备中"
    current_url: str = ""
    adapter_name: str = ""

    cached_before_urls: int = 0
    newly_added_urls: int = 0
    discovered_urls: int = 0
    crawled_pages: int = 0
    structure_urls: int = 0
    detail_urls: int = 0
    sitemap_urls: int = 0
    pending_structure: int = 0
    pending_detail: int = 0
    failed_pages: int = 0
    js_incomplete_pages: int = 0
    skipped_by_pattern_limit: int = 0
    unqueued_urls: int = 0
    skipped_robots: int = 0
    html_pages: int = 0
    redirect_urls: int = 0
    requested_this_run: int = 0
    requested_urls: int = 0
    coverage_pct: float = 0.0
    finish_reason: str = ""
    remaining_sitemaps: int = 0
    adapter_limit_reached: bool = False
    sitemap_limit_reached: bool = False
    l1_count: int = 0
    l2_count: int = 0
    l3_count: int = 0
    host_count: int = 0

    max_pages: int = 2000
    detail_per_pattern: int = 10
    progress_pct: float | None = 0.0
    pages_per_sec: float = 0.0
    elapsed_seconds: float = 0.0
    started_at: str = ""
    finished_at: str = ""
    error_message: str = ""

    by_page_type: dict[str, int] = field(default_factory=dict)
    by_host: dict[str, int] = field(default_factory=dict)
    exported_files: list[dict[str, Any]] = field(default_factory=list)
    split_domain_dirs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
