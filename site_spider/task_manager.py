"""Task scheduler, SSE event broadcaster, read-only historical inspector, and graceful shutdown."""

from __future__ import annotations

import json
import queue
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

from .config import AppConfig
from .crawler import SiteCrawler
from .exporter import export_store
from .models import CrawlRequest
from .runtime.renderer import close_shared_simulation_session
from .scope import ScopePolicy
from .storage import SiteUrlStore
from .task_output import saved_directory

_ACTIVE_STATUSES = ("running", "pausing", "paused", "stopping")


def _collect_domain_files(d_dir: Path) -> list[dict[str, Any]]:
    """List export files in a single-domain folder with *_summary.xlsx prioritized first."""
    files: list[dict[str, Any]] = []
    seen: set[str] = set()

    xlsx_candidates = sorted(
        [p for p in d_dir.iterdir() if p.is_file() and p.name.endswith("summary.xlsx")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for fp in xlsx_candidates:
        seen.add(fp.name)
        files.append({"name": fp.name, "size_bytes": fp.stat().st_size})

    for fname in (
        "summary.csv",
        "urls.csv",
        "urls.txt",
        "summary.json",
        "structure_tree.json",
        "site_urls.db",
        "crawl.log",
    ):
        fp = d_dir / fname
        if fp.is_file() and fname not in seen:
            seen.add(fname)
            files.append({"name": fname, "size_bytes": fp.stat().st_size})
    return files


def _collect_task_files(folder: Path) -> list[dict[str, Any]]:
    files = _collect_domain_files(folder)
    for sub in sorted((folder / "subdomains").glob("*")):
        if sub.is_dir() and not sub.is_symlink():
            for item in _collect_domain_files(sub):
                files.append({**item, "name": f"subdomains/{sub.name}/{item['name']}"})
    return files


def _legacy_subpath_folder(name: str, metadata: dict[str, Any]) -> bool:
    if metadata.get("scope") != "subpath" or not metadata.get("entry_url"):
        return False
    return ScopePolicy.from_url(metadata["entry_url"], "subpath").domain_dir_name == name


class TaskManager:
    """Manages active/recent crawl jobs, SSE subscribers, and saved single-domain output directories."""

    def __init__(self, app_config: AppConfig) -> None:
        self.app_config = app_config
        self.app_config.output_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._tasks: dict[str, SiteCrawler] = {}
        self._active_task_id: str | None = None
        self._subscribers: dict[str, list[queue.Queue[dict[str, Any]]]] = {}

    def _broadcast(self, task_id: str, event_type: str, payload: dict[str, Any]) -> None:
        msg = {"event": event_type, "data": payload}
        with self._lock:
            subs = list(self._subscribers.get(task_id, []))
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except Exception:
                    pass

    def subscribe(self, task_id: str) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=200)
        with self._lock:
            self._subscribers.setdefault(task_id, []).append(q)
        return q

    def unsubscribe(self, task_id: str, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            subs = self._subscribers.get(task_id)
            if subs and q in subs:
                subs.remove(q)

    def _find_live_task_for_dir(self, target_dir: Path) -> SiteCrawler | None:
        resolved = target_dir.resolve()
        with self._lock:
            tasks = list(self._tasks.values())
        for task in reversed(tasks):
            if task.output_dir.resolve() == resolved:
                return task
        return None

    def _active_tasks(self) -> list[SiteCrawler]:
        with self._lock:
            tasks = list(self._tasks.values())
        live: list[SiteCrawler] = []
        for t in tasks:
            try:
                if t.snapshot().status in _ACTIVE_STATUSES:
                    live.append(t)
            except Exception:
                pass
        return live

    def start_task(self, req: CrawlRequest) -> dict[str, Any]:
        with self._start_lock:
            active_list = self._active_tasks()
            max_conc = max(1, int(self.app_config.max_concurrent_tasks or 1))
            if len(active_list) >= max_conc:
                snap = active_list[-1].snapshot()
                raise RuntimeError(
                    f"当前已有进行中或暂停的任务 ({snap.domain_dir_name}, 状态: {snap.status})，请先停止该任务后再启动新任务。"
                )

            previous = self.get_task()
            if previous and previous not in active_list:
                previous.wait_finished(timeout=10)

            task_id = uuid.uuid4().hex[:10]
            crawler = SiteCrawler(
                task_id=task_id,
                req=req,
                app_config=self.app_config,
                on_event=lambda et, data: self._broadcast(task_id, et, data),
            )
            # Prevent two concurrent jobs from writing to the exact same output directory
            for live in active_list:
                if live.output_dir.resolve() == crawler.output_dir.resolve():
                    crawler.close()
                    raise RuntimeError(f"任务目录 {crawler.output_dir.name} 正在被其他任务使用，请勿重复启动。")

            to_close: list[SiteCrawler] = []
            with self._lock:
                for old_id, old in list(self._tasks.items()):
                    if old in active_list:
                        continue
                    has_subs = bool(self._subscribers.get(old_id))
                    same_dir = old.output_dir.resolve() == crawler.output_dir.resolve()
                    if same_dir or (len(self._tasks) >= 8 and not has_subs):
                        del self._tasks[old_id]
                        to_close.append(old)
                self._tasks[task_id] = crawler
                self._active_task_id = task_id
                crawler.start()

            for old in to_close:
                old.wait_finished(timeout=5)
                old.close()

            return crawler.snapshot().to_dict()

    def get_task(self, task_id: str | None = None) -> SiteCrawler | None:
        with self._lock:
            tid = task_id or self._active_task_id
            if not tid:
                return None
            return self._tasks.get(tid)

    def get_active_snapshot(self) -> dict[str, Any] | None:
        task = self.get_task()
        if not task:
            return None
        return task.snapshot().to_dict()

    def shutdown(self, timeout: float = 10.0) -> None:
        """Gracefully stop active crawl jobs, export progress, and release browser/DB resources."""
        with self._lock:
            tasks = list(self._tasks.values())
        for task in tasks:
            try:
                snap = task.snapshot()
                if snap.status in _ACTIVE_STATUSES:
                    task.stop()
            except Exception:
                pass
        deadline = timeout / max(1, len(tasks)) if tasks else 0.0
        for task in tasks:
            try:
                task.wait_finished(timeout=max(1.0, deadline))
            except Exception:
                pass
            try:
                task.close()
            except Exception:
                pass
        close_shared_simulation_session()

    # ---------------- Saved Single-Domain Folders Inspection ----------------

    def list_saved_domains(self) -> list[dict[str, Any]]:
        """List all single-domain folders under OUTPUT_DIR/ with summary stats."""
        root = self.app_config.output_dir
        if not root.exists():
            return []
        domains: list[dict[str, Any]] = []
        for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not child.is_dir() or child.is_symlink() or child.name.startswith("."):
                continue
            summary_file = child / "summary.json"
            db_file = child / "site_urls.db"
            if not summary_file.exists() and not db_file.exists():
                continue

            info: dict[str, Any] = {
                "domain": child.name,
                "output_dir": str(child),
                "has_db": db_file.exists(),
                "total_unique_urls": 0,
                "structure_urls": 0,
                "detail_urls": 0,
                "entry_url": "",
                "scope": "",
                "exported_at": "",
                "files": [],
            }
            if summary_file.exists():
                try:
                    data = json.loads(summary_file.read_text(encoding="utf-8"))
                    info["total_unique_urls"] = int(data.get("total_unique_urls") or 0)
                    info["structure_urls"] = int(data.get("structure_urls") or 0)
                    info["detail_urls"] = int(data.get("detail_urls") or 0)
                    info["entry_url"] = str(data.get("entry_url") or "")
                    info["scope"] = str(data.get("scope") or "")
                    info["exported_at"] = str(data.get("exported_at") or "")
                except Exception:
                    pass

            info["legacy_subpath_folder"] = _legacy_subpath_folder(child.name, info)
            info["files"] = _collect_domain_files(child)
            domains.append(info)
        return domains

    def inspect_domain_cache(self, domain: str) -> dict[str, Any]:
        """Inspect whether a domain folder already has cached crawl data without writing to disk."""
        empty: dict[str, Any] = {
            "exists": False,
            "domain": domain,
            "discovered_urls": 0,
            "crawled_pages": 0,
            "failed_pages": 0,
            "structure_urls": 0,
            "detail_urls": 0,
            "pending_structure": 0,
            "pending_detail": 0,
            "last_status": "",
            "last_finished_at": "",
            "last_entry_url": "",
            "last_scope": "",
            "xlsx_files": [],
        }
        try:
            d_dir = saved_directory(self.app_config.output_dir, domain)
        except (ValueError, FileNotFoundError):
            return empty
        db_path = d_dir / "site_urls.db"
        if not db_path.is_file():
            return empty

        live = self._find_live_task_for_dir(d_dir)
        if live is not None:
            stats = live.store.get_stats()
            meta = live.store.get_all_meta()
        else:
            store = SiteUrlStore(db_path, read_only=True)
            try:
                stats = store.get_stats()
                meta = store.get_all_meta()
            finally:
                store.close()

        if stats.get("discovered_urls", 0) <= 0:
            return empty

        files = _collect_domain_files(d_dir)
        xlsx_files = [f["name"] for f in files if f["name"].endswith("summary.xlsx")]
        return {
            "exists": True,
            "domain": domain,
            "discovered_urls": stats["discovered_urls"],
            "crawled_pages": stats["crawled_pages"],
            "failed_pages": stats["failed_pages"],
            "structure_urls": stats["structure_urls"],
            "detail_urls": stats["detail_urls"],
            "pending_structure": stats["pending_structure"],
            "pending_detail": stats["pending_detail"],
            "last_status": str(meta.get("last_status") or ""),
            "last_finished_at": str(meta.get("last_finished_at") or ""),
            "last_entry_url": str(meta.get("entry_url") or ""),
            "last_scope": str(meta.get("scope") or ""),
            "xlsx_files": xlsx_files,
        }

    def regenerate_domain_summary(self, domain: str) -> dict[str, Any]:
        """Re-export all summary reports (including styled+charted <domain>_summary.xlsx) from cached DB."""
        d_dir = saved_directory(self.app_config.output_dir, domain)
        db_path = d_dir / "site_urls.db"
        if not db_path.is_file():
            raise FileNotFoundError(f"未找到缓存数据库: {db_path}")

        live = self._find_live_task_for_dir(d_dir)
        if live is not None:
            return live.export_snapshot(reason="manual_regenerate")

        store = SiteUrlStore(db_path, read_only=True)
        try:
            meta = store.get_all_meta()
            if _legacy_subpath_folder(domain, meta):
                raise ValueError("该目录是旧域名归档。请在对应子目录任务中重新生成报告。")
            entry_url = str(meta.get("entry_url") or f"https://{domain}/")
            scope = str(meta.get("scope") or "root")
            res = export_store(
                store=store,
                primary_output_dir=d_dir,
                site_label=ScopePolicy.from_url(entry_url, scope).domain_dir_name,
                entry_url=entry_url,
                extra_meta={
                    "scope": scope,
                    "scope_description": str(meta.get("scope_description") or scope),
                    "cache_mode": "supplement",
                    "export_reason": "regenerate_from_cache",
                    "finish_reason": meta.get("finish_reason", ""),
                    "remaining_sitemaps": len(meta.get("pending_sitemaps") or []),
                    "detail_per_pattern": (meta.get("request") or {}).get("detail_per_pattern", 0),
                    "requested_this_run": meta.get("requested_this_run", 0),
                    "adapter_limit_reached": meta.get("adapter_limit_reached", False),
                    "sitemap_limit_reached": meta.get("sitemap_limit_reached", False),
                },
                export_xlsx=self.app_config.export_xlsx,
                split_subdomains=(scope == "subdomain" and self.app_config.split_subdomain_output),
            )
            return res
        finally:
            store.close()

    def delete_saved_domain(self, domain: str) -> dict[str, Any]:
        """Safely delete a saved task folder if no active task is currently using it."""
        d_dir = saved_directory(self.app_config.output_dir, domain)
        for live in self._active_tasks():
            if live.output_dir.resolve() == d_dir.resolve():
                raise RuntimeError(f"任务目录 {domain} 正在运行或暂停中，请先停止该任务后再删除。")

        to_close: list[SiteCrawler] = []
        with self._lock:
            for tid, task in list(self._tasks.items()):
                if task.output_dir.resolve() == d_dir.resolve():
                    del self._tasks[tid]
                    if self._active_task_id == tid:
                        self._active_task_id = None
                    to_close.append(task)
        for task in to_close:
            task.wait_finished(timeout=5)
            task.close()

        shutil.rmtree(d_dir)
        return {"deleted": domain}

    def get_domain_overview(self, domain: str) -> dict[str, Any]:
        d_dir = saved_directory(self.app_config.output_dir, domain)
        db_path = d_dir / "site_urls.db"
        summary_path = d_dir / "summary.json"
        files = _collect_task_files(d_dir)

        summary_data: dict[str, Any] = {}
        if summary_path.exists():
            try:
                summary_data = json.loads(summary_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        stats: dict[str, Any] = {}
        tree: dict[str, Any] = {"total_urls": 0, "l1_total_count": 0, "nodes": []}
        meta: dict[str, Any] = {}
        if db_path.exists():
            live = self._find_live_task_for_dir(d_dir)
            if live is not None:
                stats = live.store.get_stats()
                tree = live.store.get_structure_tree()
                meta = live.store.get_all_meta()
            else:
                store = SiteUrlStore(db_path, read_only=True)
                try:
                    stats = store.get_stats()
                    tree = store.get_structure_tree()
                    meta = store.get_all_meta()
                finally:
                    store.close()

        return {
            "domain": domain,
            "output_dir": str(d_dir),
            "summary": summary_data,
            "legacy_subpath_folder": _legacy_subpath_folder(domain, meta or summary_data),
            "stats": stats,
            "tree": tree,
            "meta": meta,
            "files": files,
        }

    def query_domain_urls(self, domain: str, **kwargs: Any) -> dict[str, Any]:
        d_dir = saved_directory(self.app_config.output_dir, domain)
        db_path = d_dir / "site_urls.db"
        if not db_path.exists():
            return {"total": 0, "page": 1, "page_size": 50, "items": []}
        live = self._find_live_task_for_dir(d_dir)
        if live is not None:
            return live.store.query_urls(**kwargs)
        store = SiteUrlStore(db_path, read_only=True)
        try:
            return store.query_urls(**kwargs)
        finally:
            store.close()

    def resolve_download_file(self, domain: str, filename: str) -> Path:
        d_dir = saved_directory(self.app_config.output_dir, domain)
        parts = filename.split("/")
        if (len(parts) != 1 and not (len(parts) == 3 and parts[0] == "subdomains")) or any(
            not part or part in (".", "..") or "\\" in part for part in parts
        ):
            raise ValueError("非法文件名")
        target = (d_dir / filename).resolve()
        if target != d_dir / filename or not target.is_file():
            raise FileNotFoundError(f"文件不存在: {filename}")
        return target
