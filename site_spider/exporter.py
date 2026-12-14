"""Single-domain exporter generating <domain_url>_summary.xlsx (with charts), summary.csv, urls.csv, urls.txt & JSONs."""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import utc_now_iso
from .scope import sanitize_domain_dirname
from .storage import SiteUrlStore

ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_PURE_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?%?$")

# Append to existing columns so saved Excel formulas and CSV consumers keep working.
_EVIDENCE_COLUMNS = (
    ("queue_status", "队列状态", 18),
    ("skip_reason", "未请求或跳过原因", 36),
    ("content_type", "响应类型", 24),
    ("is_pagination", "是否分页", 12),
    ("original_status", "原始HTTP状态", 16),
    ("final_url", "最终访问URL", 52),
    ("redirect_chain", "重定向链", 60),
    ("js_status", "JS渲染状态", 16),
    ("js_error", "JS异常原因", 42),
    ("rendered_title", "渲染后标题", 36),
    ("rendered_canonical", "渲染后Canonical", 42),
    ("rendered_h1", "渲染后H1", 36),
    ("rendered_body_length", "渲染后正文字数", 18),
    ("content_hash", "正文指纹", 68),
    ("same_content_urls", "同指纹URL数", 17),
    ("seo_source", "SEO字段来源", 18),
    ("h1", "原始H1", 38),
    ("description", "Meta Description", 58),
    ("meta_robots", "Meta Robots", 26),
    ("hreflang", "Hreflang", 64),
    ("schema_types", "Schema 类型", 32),
)
_QUEUE_LABELS = {
    "unqueued": "未入队", "pending": "待处理", "in_progress": "处理中",
    "done": "处理结束", "failed": "失败", "skipped": "robots 限制",
    "skipped_pattern_limit": "模板抽样跳过", "skipped_depth": "超出深度",
    "skipped_mode": "模式限制", "unknown": "无队列记录",
}
_SKIP_LABELS = {
    "robots": "robots 限制", "pattern_limit": "达到每模板抽样上限",
    "depth_limit": "超过抓取深度", "mode": "当前模式不抓取此页",
    "out_of_scope": "不在抓取范围内",
}
_JS_LABELS = {
    "passed": "成功", "failed": "失败", "skipped": "未能渲染", "warning": "不完整",
    "off": "已关闭", "no_script": "未检测到脚本", "not_needed": "无需渲染",
}
_FINISH_LABELS = {
    "exhausted": "当前队列已处理完", "page_limit": "达到页面访问上限",
    "stopped": "用户停止", "structure_only": "仅抓主结构", "sitemap_only": "地图及主结构入口",
    "adapter_limit": "达到接口发现上限", "sitemap_limit": "达到站点地图上限",
    "completed": "本轮结束", "paused": "暂停时导出", "after_structure": "主结构阶段快照",
    "manual": "手动导出", "manual_regenerate": "手动重建报告",
    "regenerate_from_cache": "历史缓存快照", "legacy_snapshot": "旧版缓存快照",
    "partial": "部分完成", "export_error": "导出失败",
}


def _queue_status(row: dict[str, Any]) -> str:
    return row.get("queue_status") or ("unknown" if _requested(row) else "unqueued")


def _requested(row: dict[str, Any]) -> bool:
    # Early adapters reported a successful crawl without ever attempting HTTP.
    return bool(row["http_status"] or row.get("crawled_at") or row["is_crawled"] == -1)


def _html_success(row: dict[str, Any]) -> bool:
    return row["is_crawled"] == 1 and bool(row["http_status"]) and "html" in (row.get("content_type") or "").lower()


def _fingerprint(row: dict[str, Any]) -> str:
    if _html_success(row):
        return row.get("content_hash") or ""
    return ""


def _seo_evidence(row: dict[str, Any], display: bool) -> dict[str, str]:
    """Read SEO hints only from successful HTML, allowing legacy adapter-only payloads."""
    extra = row.get("extra_json")
    if not extra or not _html_success(row):
        return {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (ValueError, RecursionError):
            return {}
    seo = extra.get("seo") if isinstance(extra, dict) else None
    if not isinstance(seo, dict):
        return {}
    alternates = seo.get("hreflang")
    alternates = [v for v in alternates if isinstance(v, dict)] if isinstance(alternates, list) else []
    types = seo.get("schema_types")
    types = [t for t in types if isinstance(t, str)] if isinstance(types, list) else []
    return {
        "seo_source": "原始 HTML" if display else "raw_html",
        "h1": str(seo.get("h1") or ""),
        "description": str(seo.get("description") or ""),
        "meta_robots": str(seo.get("meta_robots") or ""),
        "hreflang": (
            " | ".join(f"{v.get('lang', '')} → {v.get('href', '')}" for v in alternates)
            if display else json.dumps(alternates, ensure_ascii=False)
        ),
        "schema_types": " | ".join(types) if display else json.dumps(types, ensure_ascii=False),
    }


def _evidence(row: dict[str, Any], hashes: Counter[str], *, display: bool) -> dict[str, Any]:
    """Keep machine-readable names in urls.csv and translated labels in both human reports."""
    values = {key: row.get(key, "") for key, _, _ in _EVIDENCE_COLUMNS}
    values.update(_seo_evidence(row, display))
    status = _queue_status(row)
    values["queue_status"] = status
    if not values["skip_reason"] and not _requested(row):
        values["skip_reason"] = {
            "unqueued": "仅发现，未入队", "pending": "排队等待处理", "skipped": "robots 限制",
            "skipped_depth": "超过抓取深度", "skipped_mode": "当前模式不抓取此页",
            "skipped_pattern_limit": "达到每模板抽样上限",
        }.get(status, "")
    values["same_content_urls"] = hashes[_fingerprint(row)] or ""
    if isinstance(values["redirect_chain"], list):
        values["redirect_chain"] = json.dumps(values["redirect_chain"], ensure_ascii=False)
    if display:
        values["queue_status"] = "范围限制" if values["skip_reason"] == "out_of_scope" else _QUEUE_LABELS.get(status, status)
        values["skip_reason"] = _SKIP_LABELS.get(values["skip_reason"], values["skip_reason"])
        values["original_status"] = values["original_status"] or ""
        values["js_status"] = _JS_LABELS.get(values["js_status"], values["js_status"])
        if not values["js_status"] and _html_success(row):
            values["js_status"] = "未记录"
        if row.get("js_status") not in ("passed", "warning") and not values["rendered_body_length"]:
            values["rendered_body_length"] = ""
        if values["is_pagination"] in (0, 1):
            values["is_pagination"] = "是" if values["is_pagination"] else "否"
        if values["redirect_chain"] == "[]":
            values["redirect_chain"] = ""
        return {label: values[key] for key, label, _ in _EVIDENCE_COLUMNS}
    return values


def _coverage_lines(metrics: dict[str, Any], meta: dict[str, Any]) -> list[str]:
    notes = [metrics["finish_reason_label"]]
    if meta.get("requested_this_run") is not None:
        budget = f" / {meta['max_pages']:,}" if meta.get("max_pages") else ""
        notes.append(f"本轮请求 {meta['requested_this_run']:,}{budget} 页")
    if meta.get("remaining_sitemaps"):
        notes.append(f"待查地图 {meta['remaining_sitemaps']:,} 份")
    if meta.get("adapter_limit_reached") and meta.get("finish_reason") != "adapter_limit":
        notes.append("接口发现已达上限")
    if metrics["js_unrecorded_html"]:
        notes.append(f"{metrics['js_unrecorded_html']:,} 页 HTML 未记录 JS 状态")
    return [
        f"导出说明  {'    ·    '.join(notes)}    ·    按去重 URL 统计，含历史缓存。已请求包括网络失败。",
        f"调度情况  未入队（含深度和模式限制） {metrics['unqueued_urls']:,}    ·    "
        f"模板抽样跳过 {metrics['skipped_by_pattern_limit']:,}    ·    robots 限制 {metrics['skipped_robots']:,}"
        f"    ·    待处理 {metrics['by_queue_status'].get('pending', 0):,}",
        f"独立指标  重定向 {metrics['redirect_urls']:,}    ·    JS 未完整渲染 {metrics['js_incomplete_pages']:,}"
        f"    ·    正文指纹相同 {metrics['duplicate_content_groups']:,} 组，涉及 {metrics['duplicate_content_urls']:,} 个 URL。各项可能重叠。",
    ]


def _safe_spreadsheet_str(text: str) -> str:
    cleaned = ILLEGAL_XML_RE.sub("", text)
    if not cleaned or cleaned == "-":
        return cleaned
    stripped = cleaned.lstrip()
    if stripped and stripped[0] in _FORMULA_PREFIXES and not _PURE_NUMBER_RE.match(stripped):
        return "'" + cleaned
    return cleaned


def _clean_excel_val(val: Any) -> Any:
    if isinstance(val, str):
        return _safe_spreadsheet_str(val)
    return val


def _sanitize_csv_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (_safe_spreadsheet_str(v) if isinstance(v, str) else v)
        for k, v in row.items()
    }

PAGE_TYPE_LABELS = {
    "home": ("首页", "站点或目录入口首页"),
    "section": ("栏目/频道页", "站点主结构一级/二级目录导航页"),
    "list": ("列表/分页页", "文章列表、分类汇总、分页视图页"),
    "forum": ("版块列表页", "社区讨论版块入口页"),
    "gallery": ("图库版块页", "社区图库版块入口页"),
    "hfa": ("专题版块页", "特殊活动/专题版块页"),
    "subforum": ("子版块页", "二级版块下细分筛选子版块页"),
    "static": ("静态说明页", "条款、隐私、关于、帮助等静态页"),
    "detail": ("内容详情页", "具体文章、产品、文档等详情页面"),
    "topic": ("帖子详情页", "具体主题帖/作品详情页"),
    "other": ("其他页面", "其他类型可访问 URL"),
}

CHART_PALETTE = [
    "2563EB",  # Ocean Blue
    "0D9488",  # Teal
    "4F46E5",  # Indigo
    "F59E0B",  # Amber
    "10B981",  # Emerald
    "8B5CF6",  # Violet
    "EC4899",  # Pink
    "64748B",  # Slate
    "06B6D4",  # Cyan
    "EA580C",  # Orange
]


def _fmt_pct(part: int, total: int) -> str:
    if total <= 0:
        return "0.00%"
    return f"{(part / total) * 100:.2f}%"


def _ratio(part: int, total: int) -> float:
    return (part / total) if total > 0 else 0.0


def build_summary_xlsx_name(site_label: str, entry_url: str = "", scope: str = "") -> str:
    """Build `<domain_or_url>_summary.xlsx` filename (filesystem & HTTP safe)."""
    raw = ""
    if entry_url:
        parts = urlsplit(entry_url)
        netloc = (parts.netloc or site_label or "").lower().replace(":", "_")
        path = (parts.path or "").strip("/")
        if scope == "subpath" and path:
            raw = f"{netloc}_{path}"
        elif scope == "subdomain" and site_label:
            raw = site_label.lower().replace(":", "_")
        else:
            raw = netloc or site_label
    else:
        raw = site_label

    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw or "")
    slug = re.sub(r"_+", "_", slug).strip("._")
    if len(slug) > 80:
        slug = slug[:80].rstrip("._")
    slug = slug or "site"
    return f"{slug}_summary.xlsx"


def _file_info(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "name": path.name,
        "path": str(path),
        "size_bytes": stat.st_size,
        "updated_at": dt.datetime.fromtimestamp(stat.st_mtime, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _build_hierarchy_rollups(rows: list[dict[str, Any]], meta: dict[str, Any]) -> dict[str, Any]:
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_source: dict[str, int] = defaultdict(int)
    by_host: dict[str, int] = defaultdict(int)
    by_status: dict[str, int] = defaultdict(int)
    by_queue: Counter[str] = Counter()
    by_js: Counter[str] = Counter()
    hashes: Counter[str] = Counter()
    unqueued = requested = responded = success = failed = html = redirects = js_unknown = 0
    by_depth: dict[int, dict[str, int]] = defaultdict(lambda: {"total": 0, "struct": 0, "detail": 0})

    l1_map: dict[str, dict[str, Any]] = {}
    l2_map: dict[tuple[str, str], dict[str, Any]] = {}
    l3_map: dict[tuple[str, str, str], dict[str, Any]] = {}

    for r in rows:
        pt = r["page_type"] or "other"
        by_type[pt].append(r)
        by_host[r["host"] or "unknown"] += 1
        status = r["http_status"] or 0
        attempted = _requested(r)
        requested += int(attempted)
        responded += int(bool(status))
        success += int(r["is_crawled"] == 1 and bool(status))
        failed += int(r["is_crawled"] == -1)
        if _html_success(r):
            html += 1
            js_unknown += int(not r.get("js_status"))
        queue = _queue_status(r)
        by_queue[queue] += 1
        unqueued += int(not attempted and queue in ("unqueued", "skipped_depth", "skipped_mode"))
        by_js[r.get("js_status") or "unrecorded"] += 1
        if digest := _fingerprint(r):
            hashes[digest] += 1
        if (
            r.get("original_status") in (301, 302, 303, 307, 308)
            or (r.get("redirect_chain") and r["redirect_chain"] != "[]")
            or (r.get("final_url") and r["final_url"] != r["url"])
        ):
            redirects += 1
        st_key = str(status) if status else ("已请求但无响应" if attempted else "未抓取(仅发现)")
        by_status[st_key] += 1
        for src in (r["sources"] or "").split(","):
            if src.strip():
                by_source[src.strip()] += 1

        is_struct = r["phase"] == "structure"
        depth = int(r.get("depth") or 0)
        by_depth[depth]["total"] += 1
        if is_struct:
            by_depth[depth]["struct"] += 1
        else:
            by_depth[depth]["detail"] += 1

        l1 = r["l1"] or "首页"
        l2 = r["l2"] or ""
        l3 = r["l3"] or ""

        n1 = l1_map.setdefault(
            l1,
            {
                "l1": l1,
                "total": 0,
                "struct_count": 0,
                "detail_count": 0,
                "l2_set": set(),
                "l3_set": set(),
                "patterns": set(),
                "sample_url": r["url"],
            },
        )
        n1["total"] += 1
        if is_struct:
            n1["struct_count"] += 1
        else:
            n1["detail_count"] += 1
        if r["url_pattern"]:
            n1["patterns"].add(r["url_pattern"])
        if l2:
            n1["l2_set"].add(l2)
            n2 = l2_map.setdefault(
                (l1, l2),
                {
                    "l1": l1,
                    "l2": l2,
                    "total": 0,
                    "struct_count": 0,
                    "detail_count": 0,
                    "l3_set": set(),
                    "patterns": set(),
                    "sample_url": r["url"],
                },
            )
            n2["total"] += 1
            if is_struct:
                n2["struct_count"] += 1
            else:
                n2["detail_count"] += 1
            if r["url_pattern"]:
                n2["patterns"].add(r["url_pattern"])
            if l3:
                n1["l3_set"].add((l2, l3))
                n2["l3_set"].add(l3)
                n3 = l3_map.setdefault(
                    (l1, l2, l3),
                    {
                        "l1": l1,
                        "l2": l2,
                        "l3": l3,
                        "total": 0,
                        "struct_count": 0,
                        "detail_count": 0,
                        "patterns": set(),
                        "sample_url": r["url"],
                    },
                )
                n3["total"] += 1
                if is_struct:
                    n3["struct_count"] += 1
                else:
                    n3["detail_count"] += 1
                if r["url_pattern"]:
                    n3["patterns"].add(r["url_pattern"])

    reason = meta.get("finish_reason") or meta.get("export_reason") or "未记录结束原因"
    metrics = {
        "finish_reason_label": _FINISH_LABELS.get(reason, reason),
        "requested_urls": requested,
        "coverage_pct": round(_ratio(requested, len(rows)) * 100, 2),
        "response_urls": responded,
        "unrequested_urls": len(rows) - requested,
        "crawled_pages": success,
        "failed_pages": failed,
        "html_pages": html,
        "unqueued_urls": unqueued,
        "skipped_by_pattern_limit": by_queue["skipped_pattern_limit"],
        "skipped_robots": by_queue["skipped"],
        "js_incomplete_pages": sum(by_js[k] for k in ("failed", "warning", "skipped")),
        "js_unrecorded_html": js_unknown,
        "redirect_urls": redirects,
        "duplicate_content_groups": sum(1 for n in hashes.values() if n > 1),
        "duplicate_content_urls": sum(n for n in hashes.values() if n > 1),
        "by_queue_status": dict(by_queue),
        "by_js_status": dict(by_js),
    }
    return {
        "metrics": metrics,
        "coverage_lines": _coverage_lines(metrics, meta),
        "hashes": hashes,
        "by_type": by_type,
        "by_source": dict(sorted(by_source.items(), key=lambda kv: -kv[1])),
        "by_host": dict(sorted(by_host.items(), key=lambda kv: -kv[1])),
        "by_status": dict(sorted(by_status.items())),
        "by_depth": dict(sorted(by_depth.items())),
        "l1_list": sorted(l1_map.values(), key=lambda x: (-x["total"], x["l1"])),
        "l2_list": sorted(l2_map.values(), key=lambda x: (-x["total"], x["l1"], x["l2"])),
        "l3_list": sorted(l3_map.values(), key=lambda x: (-x["total"], x["l1"], x["l2"], x["l3"])),
    }


def _write_summary_csv(
    out_csv: Path,
    site_label: str,
    entry_url: str,
    rows: list[dict[str, Any]],
    rollups: dict[str, Any],
) -> None:
    total = len(rows)
    total_struct = sum(1 for r in rows if r["phase"] == "structure")
    total_detail = total - total_struct
    l1_list = rollups["l1_list"]
    l2_list = rollups["l2_list"]
    l3_list = rollups["l3_list"]
    by_type = rollups["by_type"]

    fieldnames = [
        "区块",
        "层级",
        "域名",
        "一级栏目",
        "二级栏目",
        "三级栏目",
        "阶段",
        "页面类型",
        "栏目下URL总数",
        "结构页数",
        "详细页数",
        "下级栏目数",
        "占比",
        "URL结构模板",
        "URL",
        "HTTP状态",
        "深度",
        "标题/说明",
        "来源",
        *(label for _, label, _ in _EVIDENCE_COLUMNS),
    ]

    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()

        def emit(row: dict[str, Any]) -> None:
            writer.writerow(_sanitize_csv_row(row))

        emit(
            {
                "区块": "汇总-全站概览",
                "层级": "全站",
                "域名": site_label,
                "一级栏目": f"共 {len(l1_list)} 个一级栏目",
                "二级栏目": f"共 {len(l2_list)} 个二级栏目",
                "三级栏目": f"共 {len(l3_list)} 个三级栏目",
                "阶段": "ALL",
                "页面类型": "ALL",
                "栏目下URL总数": total,
                "结构页数": total_struct,
                "详细页数": total_detail,
                "下级栏目数": len(l1_list),
                "占比": "100.00%",
                "URL结构模板": f"{entry_url.rstrip('/')}/...",
                "URL": entry_url,
                "HTTP状态": "",
                "深度": "",
                "标题/说明": "已发现的去重 URL 清单，多个来源可能指向同一地址。",
                "来源": "+".join(rollups["by_source"].keys()),
            }
        )

        metrics = rollups["metrics"]
        for note in rollups["coverage_lines"]:
            emit({"区块": "汇总-抓取情况", "域名": site_label, "标题/说明": note})
        for key, label in (
            ("requested_urls", "已请求"), ("response_urls", "收到 HTTP 响应"),
            ("crawled_pages", "成功抓取"), ("html_pages", "成功 HTML"),
            ("failed_pages", "抓取失败"), ("unrequested_urls", "未请求"),
        ):
            emit({"区块": "汇总-抓取情况", "域名": site_label, "层级": label,
                  "栏目下URL总数": metrics[key], "占比": _fmt_pct(metrics[key], total)})

        for pt, items in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
            zh_name, desc = PAGE_TYPE_LABELS.get(pt, (pt, "网页 URL"))
            st_cnt = sum(1 for x in items if x["phase"] == "structure")
            dt_cnt = len(items) - st_cnt
            sample_patterns = sorted({x["url_pattern"] for x in items if x["url_pattern"]})[:3]
            emit(
                {
                    "区块": "汇总-全站概览",
                    "层级": "按页面类型",
                    "域名": site_label,
                    "一级栏目": "",
                    "二级栏目": "",
                    "三级栏目": "",
                    "阶段": "mixed",
                    "页面类型": f"{pt} ({zh_name})",
                    "栏目下URL总数": len(items),
                    "结构页数": st_cnt,
                    "详细页数": dt_cnt,
                    "下级栏目数": "",
                    "占比": _fmt_pct(len(items), total),
                    "URL结构模板": " | ".join(sample_patterns),
                    "URL": items[0]["url"],
                    "HTTP状态": "",
                    "深度": "",
                    "标题/说明": desc,
                    "来源": "",
                }
            )

        for c in l1_list:
            emit(
                {
                    "区块": "汇总-一级栏目",
                    "层级": "1级栏目",
                    "域名": site_label,
                    "一级栏目": c["l1"],
                    "二级栏目": f"含 {len(c['l2_set'])} 个二级栏目",
                    "三级栏目": f"含 {len(c['l3_set'])} 个三级栏目",
                    "阶段": "structure",
                    "页面类型": "L1",
                    "栏目下URL总数": c["total"],
                    "结构页数": c["struct_count"],
                    "详细页数": c["detail_count"],
                    "下级栏目数": len(c["l2_set"]),
                    "占比": _fmt_pct(c["total"], total),
                    "URL结构模板": " | ".join(sorted(c["patterns"])[:4]),
                    "URL": c["sample_url"],
                    "HTTP状态": "",
                    "深度": 1,
                    "标题/说明": f"一级栏目汇总（结构页 {c['struct_count']} / 详细页 {c['detail_count']}）",
                    "来源": "",
                }
            )

        for c in l2_list:
            emit(
                {
                    "区块": "汇总-二级栏目",
                    "层级": "2级栏目",
                    "域名": site_label,
                    "一级栏目": c["l1"],
                    "二级栏目": c["l2"],
                    "三级栏目": f"含 {len(c['l3_set'])} 个三级栏目" if c["l3_set"] else "-",
                    "阶段": "structure",
                    "页面类型": "L2",
                    "栏目下URL总数": c["total"],
                    "结构页数": c["struct_count"],
                    "详细页数": c["detail_count"],
                    "下级栏目数": len(c["l3_set"]),
                    "占比": _fmt_pct(c["total"], total),
                    "URL结构模板": " | ".join(sorted(c["patterns"])[:3]),
                    "URL": c["sample_url"],
                    "HTTP状态": "",
                    "深度": 2,
                    "标题/说明": f"二级栏目汇总（结构页 {c['struct_count']} / 详细页 {c['detail_count']}）",
                    "来源": "",
                }
            )

        for c in l3_list[:500]:
            emit(
                {
                    "区块": "汇总-三级栏目",
                    "层级": "3级栏目",
                    "域名": site_label,
                    "一级栏目": c["l1"],
                    "二级栏目": c["l2"],
                    "三级栏目": c["l3"],
                    "阶段": "structure",
                    "页面类型": "L3",
                    "栏目下URL总数": c["total"],
                    "结构页数": c["struct_count"],
                    "详细页数": c["detail_count"],
                    "下级栏目数": 0,
                    "占比": _fmt_pct(c["total"], total),
                    "URL结构模板": " | ".join(sorted(c["patterns"])[:3]),
                    "URL": c["sample_url"],
                    "HTTP状态": "",
                    "深度": 3,
                    "标题/说明": f"三级栏目汇总（结构页 {c['struct_count']} / 详细页 {c['detail_count']}）",
                    "来源": "",
                }
            )

        for r in rows:
            is_struct = r["phase"] == "structure"
            emit(
                {
                    "区块": "详情-URL明细",
                    "层级": "页面明细",
                    "域名": r["host"],
                    "一级栏目": r["l1"],
                    "二级栏目": r["l2"],
                    "三级栏目": r["l3"],
                    "阶段": r["phase"],
                    "页面类型": r["page_type"],
                    "栏目下URL总数": 1,
                    "结构页数": 1 if is_struct else 0,
                    "详细页数": 0 if is_struct else 1,
                    "下级栏目数": "",
                    "占比": "",
                    "URL结构模板": r["url_pattern"],
                    "URL": r["url"],
                    "HTTP状态": r["http_status"] or "",
                    "深度": r["depth"],
                    "标题/说明": r["title"] or r["anchor_text"],
                    "来源": r["sources"],
                    **_evidence(r, rollups["hashes"], display=True),
                }
            )


def _write_summary_xlsx(
    out_xlsx: Path,
    site_label: str,
    entry_url: str,
    rows: list[dict[str, Any]],
    rollups: dict[str, Any],
    extra_meta: dict[str, Any] | None = None,
) -> bool:
    """Build executive-grade 3-sheet styled Excel workbook with native charts.

    Sheets:
      1. 概览仪表盘  : KPI cards + compact summary tables paired with Doughnut / Stacked Bar / Column charts
      2. 栏目结构汇总 : Clean L1 / L2 / L3 structured tables with numeric percentages & URL templates
      3. URL明细     : Filterable full URL inventory with color-coded stage/status pills & safe hyperlinks
    """
    try:
        from openpyxl import Workbook
        from openpyxl.chart import BarChart, DoughnutChart, Reference
        from openpyxl.chart.label import DataLabelList
        from openpyxl.chart.series import DataPoint
        from openpyxl.comments import Comment
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return False

    wb = Workbook()
    meta = extra_meta or {}

    # ---------------- Design System ----------------
    FONT_FAMILY = "Microsoft YaHei"
    font_banner = Font(name=FONT_FAMILY, size=15, bold=True, color="FFFFFF")
    font_sub = Font(name=FONT_FAMILY, size=9.5, color="334155")
    font_kpi_label = Font(name=FONT_FAMILY, size=9.5, bold=True, color="475569")
    font_kpi_val = Font(name=FONT_FAMILY, size=18, bold=True, color="0F172A")
    font_kpi_sub = Font(name=FONT_FAMILY, size=8.5, color="64748B")
    font_sec = Font(name=FONT_FAMILY, size=11, bold=True, color="1B365D")
    font_hdr = Font(name=FONT_FAMILY, size=10, bold=True, color="FFFFFF")
    font_body = Font(name=FONT_FAMILY, size=9.5, color="1E293B")
    font_bold = Font(name=FONT_FAMILY, size=9.5, bold=True, color="0F172A")
    font_link = Font(name=FONT_FAMILY, size=9.5, color="2563EB", underline="single")
    font_struct_pill = Font(name=FONT_FAMILY, size=9, bold=True, color="3730A3")
    font_detail_pill = Font(name=FONT_FAMILY, size=9, bold=True, color="115E59")
    font_ok_pill = Font(name=FONT_FAMILY, size=9, bold=True, color="166534")
    font_err_pill = Font(name=FONT_FAMILY, size=9, bold=True, color="991B1B")

    fill_banner = PatternFill("solid", fgColor="1B365D")
    fill_sub = PatternFill("solid", fgColor="EFF6FF")
    fill_kpi = PatternFill("solid", fgColor="F8FAFC")
    fill_sec = PatternFill("solid", fgColor="E8F0FE")
    fill_hdr = PatternFill("solid", fgColor="2B547E")
    fill_zebra = PatternFill("solid", fgColor="F8FAFC")
    fill_total = PatternFill("solid", fgColor="E2ECF8")
    fill_struct = PatternFill("solid", fgColor="E0E7FF")
    fill_detail = PatternFill("solid", fgColor="CCFBF1")
    fill_ok = PatternFill("solid", fgColor="DCFCE7")
    fill_err = PatternFill("solid", fgColor="FEE2E2")
    fill_warning = PatternFill("solid", fgColor="FEF3C7")

    thin_hair = Side(style="thin", color="CBD5E1")
    accent_top = Side(style="medium", color="2563EB")
    accent_indigo = Side(style="medium", color="4F46E5")
    accent_teal = Side(style="medium", color="0D9488")
    accent_emerald = Side(style="medium", color="10B981")
    accent_amber = Side(style="medium", color="F59E0B")
    sec_bottom = Side(style="medium", color="2B547E")

    border_cell = Border(left=thin_hair, right=thin_hair, top=thin_hair, bottom=thin_hair)
    border_total = Border(left=thin_hair, right=thin_hair, top=Side(style="thin", color="64748B"), bottom=Side(style="medium", color="1B365D"))

    align_left = Alignment(horizontal="left", vertical="center")
    align_left_wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)
    align_right = Alignment(horizontal="right", vertical="center")
    align_center = Alignment(horizontal="center", vertical="center")

    total = len(rows)
    total_struct = sum(1 for r in rows if r["phase"] == "structure")
    total_detail = total - total_struct
    metrics = rollups["metrics"]

    by_type = rollups["by_type"]
    by_depth = rollups["by_depth"]
    l1_list = rollups["l1_list"]
    l2_list = rollups["l2_list"]
    l3_list = rollups["l3_list"]

    # ==========================================================================
    # Sheet 1: 概览仪表盘 (KPI Cards + Tables + 3 Native Excel Charts)
    # ==========================================================================
    ws_dash = wb.active
    ws_dash.title = "概览仪表盘"
    ws_dash.views.sheetView[0].showGridLines = False

    # Column widths: A:E left tables, F spacer gutter, G:M chart canvas
    dash_widths = {
        1: 24, 2: 12, 3: 11, 4: 11, 5: 10,
        6: 3,
        7: 12, 8: 12, 9: 12, 10: 12, 11: 12, 12: 12, 13: 12,
    }
    for col_i, w in dash_widths.items():
        ws_dash.column_dimensions[get_column_letter(col_i)].width = w

    # Banner
    ws_dash.merge_cells("A1:M1")
    ws_dash["A1"] = _clean_excel_val(f"  站点 URL 结构分析报告  ·  {site_label}")
    ws_dash["A1"].font = font_banner
    ws_dash["A1"].fill = fill_banner
    ws_dash["A1"].alignment = align_left
    ws_dash.row_dimensions[1].height = 34

    cache_mode = meta.get("cache_mode")
    cache_zh = {"clear": "清空重抓", "supplement": "续抓", "new": "新建任务"}.get(cache_mode, "历史快照")
    newly_added = meta.get("newly_added_urls")
    cached_before = meta.get("cached_before_urls")
    cache_note = (
        f"{cache_zh}（原缓存 {cached_before:,} / 新增 +{newly_added:,}）"
        if cache_mode == "supplement" and cached_before and newly_added is not None
        else cache_zh
    )
    scope_desc = meta.get("scope_description") or meta.get("scope") or "全站"
    exported_local = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    ws_dash.merge_cells("A2:M2")
    ws_dash["A2"] = _clean_excel_val(
        f"  入口 {entry_url}    ·    范围 {scope_desc}    ·    {cache_note}    ·    生成于 {exported_local}"
    )
    ws_dash["A2"].font = font_sub
    ws_dash["A2"].fill = fill_sub
    ws_dash["A2"].alignment = align_left_wrap
    ws_dash.row_dimensions[2].height = 34
    ws_dash.row_dimensions[3].height = 10

    # 5 KPI Cards (Rows 4-6)
    def draw_kpi_card(
        start_col: int,
        end_col: int,
        label: str,
        value: Any,
        sub_text: str,
        top_side: Side,
        num_fmt: str | None = "#,##0",
    ) -> None:
        sc = get_column_letter(start_col)
        ec = get_column_letter(end_col)
        ws_dash.merge_cells(f"{sc}4:{ec}4")
        ws_dash.merge_cells(f"{sc}5:{ec}5")
        ws_dash.merge_cells(f"{sc}6:{ec}6")

        c_lbl = ws_dash.cell(row=4, column=start_col, value=_clean_excel_val(label))
        c_lbl.font = font_kpi_label
        c_lbl.alignment = align_center

        c_val = ws_dash.cell(row=5, column=start_col, value=_clean_excel_val(value))
        c_val.font = font_kpi_val
        c_val.alignment = align_center
        if num_fmt and isinstance(value, (int, float)):
            c_val.number_format = num_fmt

        c_sub = ws_dash.cell(row=6, column=start_col, value=_clean_excel_val(sub_text))
        c_sub.font = font_kpi_sub
        c_sub.alignment = align_center

        for r_idx in (4, 5, 6):
            for c_idx in range(start_col, end_col + 1):
                cell = ws_dash.cell(row=r_idx, column=c_idx)
                cell.fill = fill_kpi
                cell.border = Border(
                    top=top_side if r_idx == 4 else None,
                    bottom=thin_hair if r_idx == 6 else None,
                    left=thin_hair if c_idx == start_col else None,
                    right=thin_hair if c_idx == end_col else None,
                )

    ws_dash.row_dimensions[4].height = 20
    ws_dash.row_dimensions[5].height = 30
    ws_dash.row_dimensions[6].height = 18
    draw_kpi_card(
        1, 2, "已发现 URL", total,
        f"主结构 {total_struct:,} · 详细页 {total_detail:,}",
        accent_top,
    )
    draw_kpi_card(
        3, 5, "已请求 URL", metrics["requested_urls"],
        f"覆盖 {metrics['coverage_pct']:.2f}% · 响应 {metrics['response_urls']:,}",
        accent_indigo,
    )
    draw_kpi_card(
        7, 8, "成功抓取", metrics["crawled_pages"],
        f"另有 {metrics['failed_pages']:,} 条失败",
        accent_teal,
    )
    draw_kpi_card(
        9, 11, "成功 HTML", metrics["html_pages"],
        f"占已发现 URL 的 {_fmt_pct(metrics['html_pages'], total)}",
        accent_emerald,
    )
    draw_kpi_card(
        12, 13, "未请求 URL", metrics["unrequested_urls"],
        f"其中未入队 {metrics['unqueued_urls']:,}",
        accent_amber,
    )
    for i, note in enumerate(rollups["coverage_lines"], start=7):
        ws_dash.merge_cells(f"A{i}:M{i}")
        note_cell = ws_dash.cell(row=i, column=1, value=_clean_excel_val(f"  {note}"))
        note_cell.font = font_sec if i == 7 else font_body
        note_cell.fill = fill_sec if i == 7 else fill_zebra
        note_cell.alignment = align_left_wrap
        ws_dash.row_dimensions[i].height = 26

    def write_dash_table(
        start_row: int,
        title: str,
        headers: list[str],
        data_rows: list[list[Any]],
        include_total: list[Any] | None = None,
    ) -> tuple[int, int]:
        """Write compact 5-column table in A:E and return (data_start_row, data_end_row)."""
        ws_dash.merge_cells(f"A{start_row}:E{start_row}")
        t_cell = ws_dash.cell(row=start_row, column=1, value=_clean_excel_val(f"  {title}"))
        t_cell.font = font_sec
        t_cell.fill = fill_sec
        t_cell.alignment = align_left
        for ci in range(1, 6):
            ws_dash.cell(row=start_row, column=ci).fill = fill_sec
            ws_dash.cell(row=start_row, column=ci).border = Border(bottom=sec_bottom)
        ws_dash.row_dimensions[start_row].height = 24

        hdr_row = start_row + 1
        for ci, h in enumerate(headers, start=1):
            c = ws_dash.cell(row=hdr_row, column=ci, value=_clean_excel_val(h))
            c.font = font_hdr
            c.fill = fill_hdr
            c.alignment = align_left if ci == 1 else align_center
            c.border = border_cell
        ws_dash.row_dimensions[hdr_row].height = 23

        data_start = hdr_row + 1
        cur = data_start
        for idx_r, r_vals in enumerate(data_rows):
            for ci, val in enumerate(r_vals, start=1):
                c = ws_dash.cell(row=cur, column=ci, value=_clean_excel_val(val))
                c.font = font_body
                c.border = border_cell
                if idx_r % 2 == 1:
                    c.fill = fill_zebra
                if ci == 1:
                    c.alignment = align_left
                elif ci == 5:
                    c.alignment = align_center
                    c.number_format = "0.0%"
                else:
                    c.alignment = align_right
                    if isinstance(val, int):
                        c.number_format = "#,##0"
            ws_dash.row_dimensions[cur].height = 21
            cur += 1
        data_end = cur - 1

        if include_total is not None:
            for ci, val in enumerate(include_total, start=1):
                c = ws_dash.cell(row=cur, column=ci, value=_clean_excel_val(val))
                c.font = font_bold
                c.fill = fill_total
                c.border = border_total
                if ci == 1:
                    c.alignment = align_left
                elif ci == 5:
                    c.alignment = align_center
                    c.number_format = "0.0%"
                else:
                    c.alignment = align_right
                    if isinstance(val, int):
                        c.number_format = "#,##0"
            ws_dash.row_dimensions[cur].height = 22

        return data_start, data_end

    # ---------------- Block A: 页面类型分布 + DoughnutChart ----------------
    block_a_row = 11
    type_table_rows: list[list[Any]] = []
    for pt, items in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        zh_name, _ = PAGE_TYPE_LABELS.get(pt, (pt, ""))
        st_cnt = sum(1 for x in items if x["phase"] == "structure")
        dt_cnt = len(items) - st_cnt
        type_table_rows.append([f"{zh_name} ({pt})", len(items), st_cnt, dt_cnt, _ratio(len(items), total)])

    a_start, a_end = write_dash_table(
        block_a_row,
        "一、页面类型分布",
        ["页面类型", "URL总数", "主结构", "详细页", "占比"],
        type_table_rows,
        include_total=["全站合计", total, total_struct, total_detail, 1.0 if total > 0 else 0.0],
    )

    if a_end >= a_start and total > 0:
        pie = DoughnutChart()
        pie.title = "页面类型 URL 占比分布"
        pie.style = 10
        pie.holeSize = 52
        pie.width = 16.5
        pie.height = 8.4
        pie.legend.position = "r"

        data_ref = Reference(ws_dash, min_col=2, min_row=a_start - 1, max_row=a_end)
        cats_ref = Reference(ws_dash, min_col=1, min_row=a_start, max_row=a_end)
        pie.add_data(data_ref, titles_from_data=True)
        pie.set_categories(cats_ref)

        series = pie.series[0]
        series.dLbls = DataLabelList()
        series.dLbls.showPercent = True
        series.dLbls.showVal = False
        series.dLbls.showCatName = False
        series.dLbls.showSerName = False
        for i in range(a_end - a_start + 1):
            pt_style = DataPoint(idx=i)
            pt_style.graphicalProperties.solidFill = CHART_PALETTE[i % len(CHART_PALETTE)]
            series.data_points.append(pt_style)

        ws_dash.add_chart(pie, f"G{block_a_row}")

    # ---------------- Block B: Top 10 一级栏目 + Horizontal Stacked BarChart ----------------
    block_b_row = max(a_end + 4, block_a_row + 16)
    top_l1 = l1_list[:10]
    l1_dash_rows = [
        [c["l1"], c["total"], c["struct_count"], c["detail_count"], _ratio(c["total"], total)]
        for c in top_l1
    ]
    top_l1_total = sum(c["total"] for c in top_l1)
    top_l1_struct = sum(c["struct_count"] for c in top_l1)
    top_l1_detail = sum(c["detail_count"] for c in top_l1)

    b_start, b_end = write_dash_table(
        block_b_row,
        f"二、Top {len(top_l1)} 一级栏目 URL 构成",
        ["一级栏目", "URL总数", "主结构", "详细页", "占比"],
        l1_dash_rows,
        include_total=[
            f"Top {len(top_l1)} 合计",
            top_l1_total,
            top_l1_struct,
            top_l1_detail,
            _ratio(top_l1_total, total),
        ],
    )

    if b_end >= b_start and total > 0:
        bar_l1 = BarChart()
        bar_l1.type = "bar"
        bar_l1.grouping = "stacked"
        bar_l1.overlap = 100
        bar_l1.style = 10
        bar_l1.title = f"Top {len(top_l1)} 一级栏目构成（主结构 vs 详细页）"
        bar_l1.y_axis.scaling.orientation = "maxMin"
        bar_l1.x_axis.title = "URL 数量"
        bar_l1.legend.position = "t"
        bar_l1.width = 16.5
        bar_l1.height = 9.4

        data_ref = Reference(ws_dash, min_col=3, max_col=4, min_row=b_start - 1, max_row=b_end)
        cats_ref = Reference(ws_dash, min_col=1, min_row=b_start, max_row=b_end)
        bar_l1.add_data(data_ref, titles_from_data=True)
        bar_l1.set_categories(cats_ref)

        if len(bar_l1.series) >= 1:
            bar_l1.series[0].graphicalProperties.solidFill = "4F46E5"  # Indigo for structure
        if len(bar_l1.series) >= 2:
            bar_l1.series[1].graphicalProperties.solidFill = "14B8A6"  # Teal for detail

        ws_dash.add_chart(bar_l1, f"G{block_b_row}")

    # ---------------- Block C: URL 层级深度分布 + Vertical Column Chart ----------------
    block_c_row = max(b_end + 4, block_b_row + 18)
    depth_rows = [
        [f"Depth {d}", cnt["total"], cnt["struct"], cnt["detail"], _ratio(cnt["total"], total)]
        for d, cnt in sorted(by_depth.items())
    ]
    c_start, c_end = write_dash_table(
        block_c_row,
        "三、URL 抓取深度分布",
        ["抓取深度", "URL总数", "主结构", "详细页", "占比"],
        depth_rows,
        include_total=["合计", total, total_struct, total_detail, 1.0 if total > 0 else 0.0],
    )

    if c_end >= c_start and total > 0:
        col_chart = BarChart()
        col_chart.type = "col"
        col_chart.grouping = "clustered"
        col_chart.style = 10
        col_chart.title = "各深度层级 URL 数量分布"
        col_chart.y_axis.title = "URL 数量"
        col_chart.legend = None
        col_chart.width = 16.5
        col_chart.height = 8.2

        data_ref = Reference(ws_dash, min_col=2, min_row=c_start - 1, max_row=c_end)
        cats_ref = Reference(ws_dash, min_col=1, min_row=c_start, max_row=c_end)
        col_chart.add_data(data_ref, titles_from_data=True)
        col_chart.set_categories(cats_ref)
        col_chart.series[0].graphicalProperties.solidFill = "2563EB"
        col_chart.series[0].dLbls = DataLabelList()
        col_chart.series[0].dLbls.showVal = True

        ws_dash.add_chart(col_chart, f"G{block_c_row}")

    # ==========================================================================
    # Sheet 2: 栏目结构汇总 (Clean L1 / L2 / L3 Hierarchical Tables)
    # ==========================================================================
    ws_sum = wb.create_sheet(title="栏目结构汇总")
    ws_sum.views.sheetView[0].showGridLines = True

    ws_sum.merge_cells("A1:I1")
    ws_sum["A1"] = _clean_excel_val(f"  栏目结构层级汇总  ·  {site_label}")
    ws_sum["A1"].font = font_banner
    ws_sum["A1"].fill = fill_banner
    ws_sum["A1"].alignment = align_left
    ws_sum.row_dimensions[1].height = 30

    cur_row = 3

    def write_summary_section(
        title_text: str,
        headers: list[str],
        data_rows: list[list[Any]],
        int_cols: set[int],
        pct_cols: set[int],
        bold_last: bool = False,
    ) -> None:
        nonlocal cur_row
        end_col = get_column_letter(len(headers))
        ws_sum.merge_cells(f"A{cur_row}:{end_col}{cur_row}")
        sc = ws_sum.cell(row=cur_row, column=1, value=_clean_excel_val(f"  {title_text}"))
        sc.font = font_sec
        sc.fill = fill_sec
        sc.alignment = align_left
        for ci in range(1, len(headers) + 1):
            ws_sum.cell(row=cur_row, column=ci).fill = fill_sec
            ws_sum.cell(row=cur_row, column=ci).border = Border(bottom=sec_bottom)
        ws_sum.row_dimensions[cur_row].height = 24
        cur_row += 1

        for ci, h in enumerate(headers, start=1):
            c = ws_sum.cell(row=cur_row, column=ci, value=_clean_excel_val(h))
            c.font = font_hdr
            c.fill = fill_hdr
            c.alignment = align_center if ci in (int_cols | pct_cols) else align_left
            c.border = border_cell
        ws_sum.row_dimensions[cur_row].height = 24
        cur_row += 1

        for idx_r, row_vals in enumerate(data_rows):
            is_last = bold_last and (idx_r == len(data_rows) - 1)
            for ci, val in enumerate(row_vals, start=1):
                c = ws_sum.cell(row=cur_row, column=ci, value=_clean_excel_val(val))
                c.font = font_bold if is_last else font_body
                c.border = border_total if is_last else border_cell
                if is_last:
                    c.fill = fill_total
                elif idx_r % 2 == 1:
                    c.fill = fill_zebra
                if ci in int_cols:
                    c.alignment = align_right
                    if isinstance(val, int):
                        c.number_format = "#,##0"
                elif ci in pct_cols:
                    c.alignment = align_center
                    if isinstance(val, (int, float)):
                        c.number_format = "0.00%"
                else:
                    c.alignment = align_left
            ws_sum.row_dimensions[cur_row].height = 21
            cur_row += 1
        cur_row += 2

    # L1 Table
    l1_rows: list[list[Any]] = [
        [
            c["l1"],
            len(c["l2_set"]),
            len(c["l3_set"]),
            c["total"],
            c["struct_count"],
            c["detail_count"],
            _ratio(c["total"], total),
            " | ".join(sorted(c["patterns"])[:3]),
            c["sample_url"],
        ]
        for c in l1_list
    ]
    l1_rows.append(
        [
            "全站合计",
            len(l2_list),
            len(l3_list),
            total,
            total_struct,
            total_detail,
            1.0 if total > 0 else 0.0,
            f"共 {len(l1_list)} 个一级栏目",
            entry_url,
        ]
    )
    write_summary_section(
        f"一、一级栏目汇总（共 {len(l1_list)} 个）",
        ["一级栏目", "二级栏目数", "三级栏目数", "URL总数", "结构页数", "详细页数", "占比", "URL结构模板", "代表URL"],
        l1_rows,
        int_cols={2, 3, 4, 5, 6},
        pct_cols={7},
        bold_last=True,
    )

    # L2 Table
    if l2_list:
        l2_rows: list[list[Any]] = [
            [
                c["l1"],
                c["l2"],
                len(c["l3_set"]),
                c["total"],
                c["struct_count"],
                c["detail_count"],
                _ratio(c["total"], total),
                " | ".join(sorted(c["patterns"])[:3]),
                c["sample_url"],
            ]
            for c in l2_list[:250]
        ]
        write_summary_section(
            f"二、二级栏目汇总（展示前 {min(len(l2_list), 250)} / 共 {len(l2_list)} 个）",
            ["一级栏目", "二级栏目", "三级栏目数", "URL总数", "结构页数", "详细页数", "占比", "URL结构模板", "代表URL"],
            l2_rows,
            int_cols={3, 4, 5, 6},
            pct_cols={7},
            bold_last=False,
        )

    # L3 Table
    if l3_list:
        l3_rows: list[list[Any]] = [
            [
                c["l1"],
                c["l2"],
                c["l3"],
                c["total"],
                c["struct_count"],
                c["detail_count"],
                _ratio(c["total"], total),
                " | ".join(sorted(c["patterns"])[:2]),
                c["sample_url"],
            ]
            for c in l3_list[:250]
        ]
        write_summary_section(
            f"三、三级栏目汇总（展示前 {min(len(l3_list), 250)} / 共 {len(l3_list)} 个）",
            ["一级栏目", "二级栏目", "三级栏目", "URL总数", "结构页数", "详细页数", "占比", "URL结构模板", "代表URL"],
            l3_rows,
            int_cols={4, 5, 6},
            pct_cols={7},
            bold_last=False,
        )

    sum_widths = {1: 22, 2: 22, 3: 18, 4: 13, 5: 13, 6: 13, 7: 11, 8: 44, 9: 52}
    for col_i, width in sum_widths.items():
        ws_sum.column_dimensions[get_column_letter(col_i)].width = width

    # ==========================================================================
    # Sheet 3: URL明细 (Styled Filterable Inventory)
    # ==========================================================================
    ws_det = wb.create_sheet(title="URL明细")
    ws_det.views.sheetView[0].showGridLines = True
    det_headers = [
        "序号", "域名", "一级栏目", "二级栏目", "三级栏目",
        "阶段", "页面类型", "深度", "HTTP状态",
        "URL结构模板", "URL", "Canonical", "页面标题", "发现来源", "父级URL", "错误信息",
        *(label for _, label, _ in _EVIDENCE_COLUMNS),
    ]
    ws_det.append(det_headers)
    column = {label: i for i, label in enumerate(det_headers, 1)}
    for label, explanation in {
        "HTTP状态": "最后一次收到的 HTTP 状态。跳转被策略阻止时，保留跳转响应状态。",
        "原始HTTP状态": "首次响应状态。旧记录缺失时留空。",
        "队列状态": "调度进度与 HTTP 结果分别记录。处理结束的请求也可能返回 404。",
        "同指纹URL数": "成功 HTML 中相同正文指纹的 URL 数，含当前地址。请结合跳转链和 Canonical 复核。",
        "SEO字段来源": "本列之后的 SEO 字段由原始 HTML 提取。来源为空表示缺少提取记录。浏览器结果请查看渲染后各列。",
    }.items():
        ws_det.cell(row=1, column=column[label]).comment = Comment(explanation, "Site Spider")
    for col_i in range(1, len(det_headers) + 1):
        c = ws_det.cell(row=1, column=col_i)
        c.font = font_hdr
        c.fill = fill_hdr
        c.alignment = align_center if col_i in (1, 6, 7, 8, 9) else align_left
        c.border = border_cell
    ws_det.row_dimensions[1].height = 25

    enable_hyperlinks = len(rows) <= 5000  # Avoid Excel's 65,530 hyperlink limit on huge crawls
    enable_row_styles = len(rows) <= 15000

    for idx_d, r in enumerate(rows, start=1):
        phase_zh = "主结构" if r["phase"] == "structure" else "详细页"
        status_val: Any = int(r["http_status"]) if r["http_status"] else ""
        # Sparse evidence columns avoid instantiating many blank cells in large inventories.
        detail = [
            idx_d, r["host"], r["l1"], r["l2"], r["l3"], phase_zh, r["page_type"],
            int(r["depth"]), status_val, r["url_pattern"], r["url"], r.get("canonical_url"),
            r["title"] or r["anchor_text"], r["sources"], r["parent_url"], r.get("error_msg"),
            *_evidence(r, rollups["hashes"], display=True).values(),
        ]
        sparse = {i: _clean_excel_val(val) for i, val in enumerate(detail, 1) if val is not None and val != ""}
        ws_det.append(sparse)

        excel_row = idx_d + 1
        if enable_row_styles:
            ws_det.row_dimensions[excel_row].height = 20
            is_zebra = idx_d % 2 == 0
            for ci in range(1, len(det_headers) + 1):
                cell = ws_det.cell(row=excel_row, column=ci)
                cell.font = font_body
                cell.border = border_cell
                if is_zebra:
                    cell.fill = fill_zebra
                if ci in (1, 6, 7, 8, 9):
                    cell.alignment = align_center
                else:
                    cell.alignment = align_left

            # Phase badge styling
            c_phase = ws_det.cell(row=excel_row, column=6)
            if r["phase"] == "structure":
                c_phase.fill = fill_struct
                c_phase.font = font_struct_pill
            else:
                c_phase.fill = fill_detail
                c_phase.font = font_detail_pill

            # HTTP status pill styling
            c_st = ws_det.cell(row=excel_row, column=9)
            if isinstance(status_val, int):
                if 200 <= status_val < 300 and r["is_crawled"] == 1:
                    c_st.fill = fill_ok
                    c_st.font = font_ok_pill
                elif status_val >= 400 or r["is_crawled"] == -1:
                    c_st.fill = fill_err
                    c_st.font = font_err_pill
            if r.get("js_status") in ("failed", "skipped", "warning"):
                ws_det.cell(row=excel_row, column=column["JS渲染状态"]).fill = fill_warning
            if r.get("original_status") in (301, 302, 303, 307, 308):
                ws_det.cell(row=excel_row, column=column["原始HTTP状态"]).fill = fill_warning
            if rollups["hashes"][_fingerprint(r)] > 1:
                ws_det.cell(row=excel_row, column=column["同指纹URL数"]).fill = fill_warning

            if enable_hyperlinks and r["url"].startswith(("http://", "https://")):
                c_url = ws_det.cell(row=excel_row, column=11)
                c_url.hyperlink = r["url"]
                c_url.font = font_link

    ws_det.freeze_panes = "A2"
    ws_det.auto_filter.ref = f"A1:{get_column_letter(len(det_headers))}{len(rows) + 1}"
    det_widths = {
        1: 8, 2: 22, 3: 18, 4: 18, 5: 18, 6: 11, 7: 11,
        8: 8, 9: 11, 10: 42, 11: 56, 12: 42, 13: 36, 14: 22, 15: 40, 16: 32,
    }
    det_widths.update({i: width for i, (_, _, width) in enumerate(_EVIDENCE_COLUMNS, 17)})
    for col_i, width in det_widths.items():
        ws_det.column_dimensions[get_column_letter(col_i)].width = width

    wb.save(str(out_xlsx))
    return True


def export_dataset_to_dir(
    rows: list[dict[str, Any]],
    output_dir: Path,
    site_label: str,
    entry_url: str,
    extra_meta: dict[str, Any] | None = None,
    tree_data: dict[str, Any] | None = None,
    export_xlsx: bool = True,
) -> dict[str, Any]:
    """Write all report files into a single domain folder using `<domain_url>_summary.xlsx`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    scope = str((extra_meta or {}).get("scope") or "")
    xlsx_name = build_summary_xlsx_name(site_label=site_label, entry_url=entry_url, scope=scope)

    txt_path = output_dir / "urls.txt"
    csv_path = output_dir / "urls.csv"
    summary_csv_path = output_dir / "summary.csv"
    summary_json_path = output_dir / "summary.json"
    tree_json_path = output_dir / "structure_tree.json"
    summary_xlsx_path = output_dir / xlsx_name

    # 1. urls.txt
    with txt_path.open("w", encoding="utf-8", newline="\n") as f_txt:
        for r in rows:
            f_txt.write(r["url"] + "\n")

    # 2. urls.csv
    rollups = _build_hierarchy_rollups(rows, extra_meta or {})
    csv_fields = [
        "url", "host", "path", "phase", "page_type", "l1", "l2", "l3",
        "url_pattern", "depth", "http_status", "title", "anchor_text",
        "parent_url", "canonical_url", "outlinks_count", "lastmod", "sources",
        "is_crawled", "error_msg", "crawled_at",
        *(key for key, _, _ in _EVIDENCE_COLUMNS),
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f_csv:
        writer = csv.DictWriter(f_csv, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(_sanitize_csv_row({**r, **_evidence(r, rollups["hashes"], display=False)}))

    # 3. Rollups & summary.csv
    _write_summary_csv(summary_csv_path, site_label, entry_url, rows, rollups)

    # 4. <domain_url>_summary.xlsx (optional if openpyxl installed)
    xlsx_ok = False
    if export_xlsx:
        xlsx_ok = _write_summary_xlsx(
            summary_xlsx_path,
            site_label=site_label,
            entry_url=entry_url,
            rows=rows,
            rollups=rollups,
            extra_meta=extra_meta,
        )

    # 5. structure_tree.json
    if tree_data is not None:
        tree_json_path.write_text(
            json.dumps(tree_data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # 6. summary.json
    total = len(rows)
    struct_count = sum(1 for r in rows if r["phase"] == "structure")
    summary_payload: dict[str, Any] = {
        **(extra_meta or {}),
        **rollups["metrics"],
        "site_label": site_label,
        "entry_url": entry_url,
        "exported_at": utc_now_iso(),
        "xlsx_filename": xlsx_name if xlsx_ok else "",
        "total_unique_urls": total,
        "structure_urls": struct_count,
        "detail_urls": total - struct_count,
        "l1_count": len(rollups["l1_list"]),
        "l2_count": len(rollups["l2_list"]),
        "l3_count": len(rollups["l3_list"]),
        "by_page_type": {k: len(v) for k, v in sorted(rollups["by_type"].items(), key=lambda kv: -len(kv[1]))},
        "by_source": rollups["by_source"],
        "by_host": rollups["by_host"],
        "by_http_status": rollups["by_status"],
        "by_depth": {str(k): v["total"] for k, v in rollups["by_depth"].items()},
        "top_l1_sections": [
            {
                "l1": c["l1"],
                "total": c["total"],
                "structure_count": c["struct_count"],
                "detail_count": c["detail_count"],
                "sample_url": c["sample_url"],
            }
            for c in rollups["l1_list"][:50]
        ],
        "files": {
            "txt": str(txt_path),
            "csv": str(csv_path),
            "summary_csv": str(summary_csv_path),
            "summary_json": str(summary_json_path),
            "summary_xlsx": str(summary_xlsx_path) if xlsx_ok else None,
            "structure_tree": str(tree_json_path) if tree_json_path.exists() else None,
        },
    }
    summary_json_path.write_text(
        json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    exported_files: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    candidates: list[Path | None] = [
        summary_xlsx_path if xlsx_ok else None,
        summary_csv_path,
        csv_path,
        txt_path,
        summary_json_path,
        tree_json_path if tree_json_path.exists() else None,
        output_dir / "site_urls.db",
        output_dir / "crawl.log",
    ]
    for candidate in candidates:
        if candidate is not None and candidate.exists() and candidate.name not in seen_names:
            seen_names.add(candidate.name)
            exported_files.append(_file_info(candidate))

    return {
        "output_dir": str(output_dir),
        "xlsx_filename": xlsx_name if xlsx_ok else "",
        "summary": summary_payload,
        "files": exported_files,
        "xlsx_generated": xlsx_ok,
    }


def export_store(
    store: SiteUrlStore,
    primary_output_dir: Path,
    site_label: str,
    entry_url: str,
    extra_meta: dict[str, Any] | None = None,
    export_xlsx: bool = True,
    split_subdomains: bool = True,
) -> dict[str, Any]:
    """Export primary domain folder and (when multi-host) split per single domain folder."""
    all_rows = store.fetch_all_rows()
    tree_data = store.get_structure_tree()
    primary_res = export_dataset_to_dir(
        rows=all_rows,
        output_dir=primary_output_dir,
        site_label=site_label,
        entry_url=entry_url,
        extra_meta=extra_meta,
        tree_data=tree_data,
        export_xlsx=export_xlsx,
    )

    split_dirs: list[str] = []
    hosts = store.list_hosts()
    if split_subdomains and len(hosts) > 1:
        for host in hosts:
            host_dir_name = sanitize_domain_dirname(host)
            host_dir = primary_output_dir / "subdomains" / host_dir_name
            host_rows = [r for r in all_rows if r["host"] == host]
            if not host_rows:
                continue
            # Cached and newly added counts belong to the whole task, not each host.
            host_meta = {
                k: v for k, v in (extra_meta or {}).items()
                if k not in ("cached_before_urls", "newly_added_urls", "scope_description", "requested_this_run")
            }
            split = export_dataset_to_dir(
                rows=host_rows,
                output_dir=host_dir,
                site_label=host,
                entry_url=host_rows[0]["url"],
                extra_meta={
                    **host_meta,
                    "scope": "root",
                    "split_from_parent_dir": str(primary_output_dir),
                    "single_domain_host": host,
                },
                tree_data=None,
                export_xlsx=export_xlsx,
            )
            relative_dir = host_dir.relative_to(primary_output_dir).as_posix()
            split_dirs.append(relative_dir)
            for item in split["files"]:
                primary_res["files"].append({**item, "name": f"{relative_dir}/{item['name']}"})

    primary_res["split_domain_dirs"] = split_dirs
    return primary_res
