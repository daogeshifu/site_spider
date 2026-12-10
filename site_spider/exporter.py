"""Single-domain exporter generating <domain_url>_summary.xlsx (with charts), summary.csv, urls.csv, urls.txt & JSONs."""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .models import utc_now_iso
from .scope import sanitize_domain_dirname
from .storage import SiteUrlStore

ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_PURE_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?%?$")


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


def _build_hierarchy_rollups(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_source: dict[str, int] = defaultdict(int)
    by_host: dict[str, int] = defaultdict(int)
    by_status: dict[str, int] = defaultdict(int)
    by_depth: dict[int, dict[str, int]] = defaultdict(lambda: {"total": 0, "struct": 0, "detail": 0})

    l1_map: dict[str, dict[str, Any]] = {}
    l2_map: dict[tuple[str, str], dict[str, Any]] = {}
    l3_map: dict[tuple[str, str, str], dict[str, Any]] = {}

    for r in rows:
        pt = r["page_type"] or "other"
        by_type[pt].append(r)
        by_host[r["host"] or "unknown"] += 1
        st_key = str(r["http_status"]) if r["http_status"] else "未抓取(仅发现)"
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

    return {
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
                "标题/说明": "站点去重 URL 全量统计概览（主结构 + 详细 URL + Sitemap）",
                "来源": "+".join(rollups["by_source"].keys()),
            }
        )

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
    crawled_ok = sum(1 for r in rows if r["is_crawled"] == 1)
    failed_cnt = sum(1 for r in rows if r["is_crawled"] == -1)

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

    cache_mode = meta.get("cache_mode", "supplement")
    cache_zh = "清除缓存重新抓取" if cache_mode == "clear" else "基于缓存补充抓取"
    newly_added = meta.get("newly_added_urls")
    cached_before = meta.get("cached_before_urls")
    cache_note = (
        f"{cache_zh}（原缓存 {cached_before:,} / 新增 +{newly_added:,}）"
        if cache_mode == "supplement" and cached_before
        else cache_zh
    )
    scope_desc = meta.get("scope_description") or meta.get("scope") or "全站"
    exported_local = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    ws_dash.merge_cells("A2:M2")
    ws_dash["A2"] = _clean_excel_val(
        f"  入口 URL: {entry_url}   |   范围: {scope_desc}   |   策略: {cache_note}   |   生成时间: {exported_local}"
    )
    ws_dash["A2"].font = font_sub
    ws_dash["A2"].fill = fill_sub
    ws_dash["A2"].alignment = align_left
    ws_dash.row_dimensions[2].height = 22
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
    ws_dash.row_dimensions[7].height = 12

    host_cnt = len(rollups["by_host"])
    elapsed = meta.get("elapsed_seconds")
    elapsed_txt = f"耗时 {elapsed}s" if elapsed is not None else "快照汇总"

    draw_kpi_card(
        1, 2, "总去重 URL 数", total,
        f"涉及 {host_cnt} 个域名" + (f" · 本次+{newly_added:,}" if newly_added else ""),
        accent_top,
    )
    draw_kpi_card(
        3, 5, "主结构 URL", total_struct,
        f"占比 {_fmt_pct(total_struct, total)} · 导航/栏目入口",
        accent_indigo,
    )
    draw_kpi_card(
        7, 8, "详细内容 URL", total_detail,
        f"占比 {_fmt_pct(total_detail, total)}",
        accent_teal,
    )
    draw_kpi_card(
        9, 11, "栏目层级 (L1 / L2 / L3)", f"{len(l1_list)} / {len(l2_list)} / {len(l3_list)}",
        "一级 / 二级 / 三级栏目数",
        accent_amber,
        num_fmt=None,
    )
    draw_kpi_card(
        12, 13, "已成功抓取", crawled_ok,
        f"失败 {failed_cnt} · {elapsed_txt}",
        accent_emerald,
    )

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
    block_a_row = 8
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
    block_b_row = max(a_end + 4, 24)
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
    ]
    ws_det.append(det_headers)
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
        ws_det.append(
            [
                idx_d,
                _clean_excel_val(r["host"]),
                _clean_excel_val(r["l1"]),
                _clean_excel_val(r["l2"]),
                _clean_excel_val(r["l3"]),
                phase_zh,
                _clean_excel_val(r["page_type"]),
                int(r["depth"]),
                status_val,
                _clean_excel_val(r["url_pattern"]),
                _clean_excel_val(r["url"]),
                _clean_excel_val(r.get("canonical_url") or ""),
                _clean_excel_val(r["title"] or r["anchor_text"]),
                _clean_excel_val(r["sources"]),
                _clean_excel_val(r["parent_url"]),
                _clean_excel_val(r.get("error_msg") or ""),
            ]
        )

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
                if 200 <= status_val < 400:
                    c_st.fill = fill_ok
                    c_st.font = font_ok_pill
                elif status_val >= 400:
                    c_st.fill = fill_err
                    c_st.font = font_err_pill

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
    csv_fields = [
        "url", "host", "path", "phase", "page_type", "l1", "l2", "l3",
        "url_pattern", "depth", "http_status", "title", "anchor_text",
        "parent_url", "canonical_url", "outlinks_count", "lastmod", "sources",
        "is_crawled", "error_msg", "crawled_at",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f_csv:
        writer = csv.DictWriter(f_csv, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow(_sanitize_csv_row(r))

    # 3. Rollups & summary.csv
    rollups = _build_hierarchy_rollups(rows)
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
    crawled_count = sum(1 for r in rows if r["is_crawled"] == 1)
    summary_payload: dict[str, Any] = {
        "site_label": site_label,
        "entry_url": entry_url,
        "exported_at": utc_now_iso(),
        "xlsx_filename": xlsx_name if xlsx_ok else "",
        "total_unique_urls": total,
        "crawled_pages": crawled_count,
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
    if extra_meta:
        summary_payload.update(extra_meta)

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
            split = export_dataset_to_dir(
                rows=host_rows,
                output_dir=host_dir,
                site_label=host,
                entry_url=host_rows[0]["url"],
                extra_meta={
                    **(extra_meta or {}),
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
