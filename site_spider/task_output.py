"""Locate a saved crawl by its exact scope or allocate a new task directory."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

from .scope import ScopePolicy
from .storage import SiteUrlStore


def saved_directory(root: Path, name: str) -> Path:
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError("非法任务目录名")
    folder = (root / name).resolve()
    if folder.parent != root.resolve() or (root / name).is_symlink():
        raise ValueError("非法任务目录")
    if not folder.is_dir():
        raise FileNotFoundError(f"未找到任务目录: {name}")
    return folder


def find_task_cache(root: Path, policy: ScopePolicy, selected: str = "") -> Path | None:
    if selected:
        folder = saved_directory(root, selected)
        db = folder / "site_urls.db"
        if not db.is_file() or db.is_symlink():
            raise ValueError("所选任务没有抓取缓存")
        store = SiteUrlStore(db)
        try:
            meta = store.get_all_meta()
        finally:
            store.close()
        req = meta.get("request") or {}
        saved = ScopePolicy.from_url(meta.get("entry_url", ""), meta.get("scope", ""), req.get("custom_subpath", ""))
        if (saved.entry_url != policy.entry_url or saved.scope != policy.scope or
                (policy.scope == "subpath" and saved.subpath_prefix != policy.subpath_prefix)):
            raise ValueError("所选历史任务与当前入口网址或抓取范围不匹配")
        return folder

    # Explicit CLI/API supplement and clear operations use the newest matching task.
    # Legacy host-only folders can be selected from history but may contain mixed scopes.
    candidates = root.glob(policy.task_folder_prefix() + "*")
    valid = (p for p in candidates if not p.is_symlink() and (p / "site_urls.db").is_file()
             and not (p / "site_urls.db").is_symlink())
    return max(valid, key=lambda p: p.name, default=None)


def open_task_directory(root: Path, policy: ScopePolicy, mode: str, selected: str) -> Path:
    root = root.resolve()
    if mode == "new" and selected:
        raise ValueError("新建任务不能指定历史缓存目录")
    if mode != "new":
        existing = find_task_cache(root, policy, selected)
        if existing is not None:
            return existing
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    folder = root / f"{policy.task_folder_prefix()}{stamp}-{uuid.uuid4().hex[:8]}"
    folder.mkdir(parents=True, exist_ok=False)
    return folder
