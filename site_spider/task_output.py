"""Resolve crawl output by effective scope, including folders from earlier releases."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .scope import ScopePolicy


def saved_directory(root: Path, name: str) -> Path:
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("非法任务目录名")
    folder = (root / name).resolve()
    if folder.parent != root.resolve() or (root / name).is_symlink():
        raise ValueError("非法任务目录")
    if not folder.is_dir():
        raise FileNotFoundError(f"未找到任务目录: {name}")
    return folder


def _matches(folder: Path, policy: ScopePolicy) -> bool:
    db = folder / "site_urls.db"
    if folder.is_symlink() or db.is_symlink() or not db.is_file():
        return False
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        meta = dict(conn.execute("SELECT key, value FROM crawl_meta WHERE key IN ('request','entry_url','scope')"))
    if not meta.get("entry_url") or not meta.get("scope"):
        return False
    request = json.loads(meta.get("request", "{}"))
    saved = ScopePolicy.from_url(meta["entry_url"], meta["scope"], request.get("custom_subpath", ""))
    return saved.cache_identity() == policy.cache_identity()


def find_task_cache(root: Path, policy: ScopePolicy, selected: str = "") -> Path | None:
    if selected:
        folder = saved_directory(root, selected)
        if not _matches(folder, policy):
            raise ValueError("所选历史任务与当前网址或抓取范围不匹配")
        if folder.name != policy.domain_dir_name or policy.scope != "subpath":
            return folder
        # Old host-only caches can contain multiple country/section queues.
        # Resume and clear in the isolated directory even when launched from history.

    base = policy.task_folder_name()
    candidates = [root / base, *root.glob(base + "--*")]
    # Previous releases used host_path--hash-timestamp-id.
    legacy_prefix = policy.task_folder_prefix().rsplit("--", 1)[0]
    candidates.extend(root.glob(legacy_prefix + "--*"))
    candidates = [p for p in candidates if p.is_dir() and not p.is_symlink()]
    def creation_time(p: Path) -> tuple[float, str]:
        stat = p.stat()
        return getattr(stat, "st_birthtime", stat.st_ctime), p.name

    return next((p for p in sorted(candidates, key=creation_time, reverse=True) if _matches(p, policy)), None)


def preview_new_folder(root: Path, policy: ScopePolicy) -> str:
    name = policy.task_folder_name()
    return name + "--<任务编号>" if (root / name).exists() or (root / name).is_symlink() else name


def open_task_directory(root: Path, policy: ScopePolicy, mode: str, selected: str) -> Path:
    root = root.resolve()
    if mode == "new" and selected:
        raise ValueError("新建任务不能指定历史缓存目录")
    if mode != "new":
        existing = find_task_cache(root, policy, selected)
        if existing is not None:
            return existing
    base = root / policy.task_folder_name()
    try:
        base.mkdir(parents=True, exist_ok=False)
        return base
    except FileExistsError:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        folder = root / f"{base.name}--{stamp}-{uuid.uuid4().hex[:8]}"
        folder.mkdir(exist_ok=False)
        return folder
