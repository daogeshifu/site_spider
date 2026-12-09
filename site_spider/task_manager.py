"""Task scheduler, SSE event broadcaster, and historical domain output folder inspector."""

from __future__ import annotations

import json
import queue
import threading
import uuid
from pathlib import Path
from typing import Any

from .config import AppConfig
from .crawler import SiteCrawler
from .models import CrawlRequest
from .storage import SiteUrlStore


class TaskManager:
    """Manages active/recent crawl jobs, SSE subscribers, and saved single-domain output directories."""

    def __init__(self, app_config: AppConfig) -> None:
        self.app_config = app_config
        self.app_config.output_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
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

    def start_task(self, req: CrawlRequest) -> dict[str, Any]:
        with self._lock:
            # Prevent two concurrent jobs hammering the exact same domain DB
            if self._active_task_id and self._active_task_id in self._tasks:
                prev = self._tasks[self._active_task_id]
                snap = prev.snapshot()
                if snap.status in ("running", "pausing", "paused"):
                    raise RuntimeError(
                        f"当前已有进行中或暂停的任务 ({snap.domain_dir_name}, 状态: {snap.status})，请先停止该任务后再启动新任务。"
                    )

        task_id = uuid.uuid4().hex[:10]
        crawler = SiteCrawler(
            task_id=task_id,
            req=req,
            app_config=self.app_config,
            on_event=lambda et, data: self._broadcast(task_id, et, data),
        )
        with self._lock:
            # Close old finished task DB handles if same domain to avoid lingering open handles
            for old_id, old_crawler in list(self._tasks.items()):
                if old_crawler.output_dir == crawler.output_dir:
                    old_snap = old_crawler.snapshot()
                    if old_snap.status in ("completed", "stopped", "error", "idle"):
                        old_crawler.close()
                        del self._tasks[old_id]
            self._tasks[task_id] = crawler
            self._active_task_id = task_id

        crawler.start()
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

    # ---------------- Saved Single-Domain Folders Inspection ----------------

    def list_saved_domains(self) -> list[dict[str, Any]]:
        """List all single-domain folders under OUTPUT_DIR/ with summary stats."""
        root = self.app_config.output_dir
        if not root.exists():
            return []
        domains: list[dict[str, Any]] = []
        for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not child.is_dir() or child.name.startswith("."):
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

            for fname in (
                "summary.xlsx",
                "summary.csv",
                "urls.csv",
                "urls.txt",
                "summary.json",
                "structure_tree.json",
                "site_urls.db",
                "crawl.log",
            ):
                fpath = child / fname
                if fpath.exists():
                    info["files"].append(
                        {
                            "name": fname,
                            "size_bytes": fpath.stat().st_size,
                        }
                    )
            domains.append(info)
        return domains

    def _safe_domain_dir(self, domain: str) -> Path:
        if not domain or "/" in domain or "\\" in domain or ".." in domain:
            raise ValueError("非法域名目录名")
        target = (self.app_config.output_dir / domain).resolve()
        if target.parent != self.app_config.output_dir.resolve():
            raise ValueError("非法路径访问")
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"未找到域名输出目录: {domain}")
        return target

    def get_domain_overview(self, domain: str) -> dict[str, Any]:
        d_dir = self._safe_domain_dir(domain)
        db_path = d_dir / "site_urls.db"
        summary_path = d_dir / "summary.json"
        files = []
        for fname in (
            "summary.xlsx", "summary.csv", "urls.csv", "urls.txt",
            "summary.json", "structure_tree.json", "site_urls.db", "crawl.log",
        ):
            fp = d_dir / fname
            if fp.exists():
                files.append({"name": fname, "size_bytes": fp.stat().st_size})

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
            # Reuse active crawler store if currently running on this folder
            active = self.get_task()
            if active and active.output_dir.resolve() == d_dir.resolve():
                stats = active.store.get_stats()
                tree = active.store.get_structure_tree()
                meta = active.store.get_all_meta()
            else:
                store = SiteUrlStore(db_path)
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
            "stats": stats,
            "tree": tree,
            "meta": meta,
            "files": files,
        }

    def query_domain_urls(self, domain: str, **kwargs: Any) -> dict[str, Any]:
        d_dir = self._safe_domain_dir(domain)
        db_path = d_dir / "site_urls.db"
        if not db_path.exists():
            return {"total": 0, "page": 1, "page_size": 50, "items": []}
        active = self.get_task()
        if active and active.output_dir.resolve() == d_dir.resolve():
            return active.store.query_urls(**kwargs)
        store = SiteUrlStore(db_path)
        try:
            return store.query_urls(**kwargs)
        finally:
            store.close()

    def resolve_download_file(self, domain: str, filename: str) -> Path:
        d_dir = self._safe_domain_dir(domain)
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            raise ValueError("非法文件名")
        target = (d_dir / filename).resolve()
        if target.parent != d_dir.resolve() or not target.is_file():
            raise FileNotFoundError(f"文件不存在: {filename}")
        return target
