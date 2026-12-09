"""Single-domain exporter generating urls.txt, urls.csv, summary.json, summary.csv, summary.xlsx & structure_tree.json."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from .models import utc_now_iso
from .scope import sanitize_domain_dirname
from .storage import SiteUrlStore

ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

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


def _clean_excel_val(val: Any) -> Any:
    if isinstance(val, str):
        return ILLEGAL_XML_RE.sub("", val)
    return val


def _fmt_pct(part: int, total: int) -> str:
    if total <= 0:
        return "0.00%"
    return f"{(part / total) * 100:.2f}%"


def _file_info(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "name": path.name,
        "path": str(path),
        "size_bytes": stat.st_size,
        "updated_at": utc_now_iso(),
    }


def _build_hierarchy_rollups(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_source: dict[str, int] = defaultdict(int)
    by_host: dict[str, int] = defaultdict(int)
    by_status: dict[str, int] = defaultdict(int)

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

    csv_rows: list[dict[str, Any]] = []

    # 1. 汇总-全站概览
    csv_rows.append(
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
        csv_rows.append(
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

    # 2. 汇总-一级栏目
    for c in l1_list:
        csv_rows.append(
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

    # 3. 汇总-二级栏目
    for c in l2_list:
        csv_rows.append(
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

    # 4. 汇总-三级栏目
    for c in l3_list[:500]:
        csv_rows.append(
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

    # 5. 详情-URL明细
    for r in rows:
        is_struct = r["phase"] == "structure"
        csv_rows.append(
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

    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)


def _write_summary_xlsx(
    out_xlsx: Path,
    site_label: str,
    entry_url: str,
    rows: list[dict[str, Any]],
    rollups: dict[str, Any],
) -> bool:
    """Build styled multi-sheet Excel workbook (Sheet 1: 汇总统计, Sheet 2: URL详情)."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return False

    wb = Workbook()

    font_title = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    font_sec = Font(name="Calibri", size=11, bold=True, color="1F3864")
    font_hdr = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    font_body = Font(name="Calibri", size=10, color="1F2937")
    font_bold = Font(name="Calibri", size=10, bold=True, color="111827")

    fill_title = PatternFill("solid", fgColor="1F3864")
    fill_sec = PatternFill("solid", fgColor="D9E1F2")
    fill_hdr = PatternFill("solid", fgColor="2F5597")
    fill_zebra = PatternFill("solid", fgColor="F7F9FC")
    fill_total = PatternFill("solid", fgColor="EDF2F7")

    thin_side = Side(style="thin", color="D1D5DB")
    border_cell = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    align_left = Alignment(horizontal="left", vertical="center")
    align_right = Alignment(horizontal="right", vertical="center")
    align_center = Alignment(horizontal="center", vertical="center")

    total = len(rows)
    total_struct = sum(1 for r in rows if r["phase"] == "structure")
    total_detail = total - total_struct
    by_type = rollups["by_type"]
    l1_list = rollups["l1_list"]
    l2_list = rollups["l2_list"]
    l3_list = rollups["l3_list"]

    # ---------------- Sheet 1: 汇总统计 ----------------
    ws_sum = wb.active
    ws_sum.title = "汇总统计"
    ws_sum.views.sheetView[0].showGridLines = True

    ws_sum.merge_cells("A1:J1")
    ws_sum["A1"] = f"站点 URL 结构抓取汇总统计报告 — {site_label}"
    ws_sum["A1"].font = font_title
    ws_sum["A1"].fill = fill_title
    ws_sum["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_sum.row_dimensions[1].height = 28

    cur_row = 3

    def write_section(
        title_text: str,
        headers: list[str],
        data_rows: list[list[Any]],
        int_cols: set[int],
        center_cols: set[int] | None = None,
        bold_last: bool = False,
    ) -> None:
        nonlocal cur_row
        center_cols = center_cols or set()
        end_col = get_column_letter(len(headers))
        ws_sum.merge_cells(f"A{cur_row}:{end_col}{cur_row}")
        sec_cell = ws_sum.cell(row=cur_row, column=1, value=_clean_excel_val(title_text))
        sec_cell.font = font_sec
        sec_cell.fill = fill_sec
        sec_cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws_sum.row_dimensions[cur_row].height = 22
        cur_row += 1

        for col_i, h in enumerate(headers, start=1):
            c = ws_sum.cell(row=cur_row, column=col_i, value=_clean_excel_val(h))
            c.font = font_hdr
            c.fill = fill_hdr
            c.alignment = align_center if col_i in (int_cols | center_cols) else align_left
            c.border = border_cell
        ws_sum.row_dimensions[cur_row].height = 22
        cur_row += 1

        for idx_r, row_vals in enumerate(data_rows):
            is_last_bold = bold_last and (idx_r == len(data_rows) - 1)
            for col_i, val in enumerate(row_vals, start=1):
                c = ws_sum.cell(row=cur_row, column=col_i, value=_clean_excel_val(val))
                c.font = font_bold if is_last_bold else font_body
                c.border = border_cell
                if is_last_bold:
                    c.fill = fill_total
                elif idx_r % 2 == 1:
                    c.fill = fill_zebra
                if col_i in int_cols:
                    c.alignment = align_right
                    if isinstance(val, int):
                        c.number_format = "#,##0"
                elif col_i in center_cols:
                    c.alignment = align_center
                else:
                    c.alignment = align_left
            ws_sum.row_dimensions[cur_row].height = 19
            cur_row += 1
        cur_row += 1

    # Block 1: 全站概览
    overview_rows: list[list[Any]] = []
    for pt, items in sorted(by_type.items(), key=lambda kv: -len(kv[1])):
        zh_name, desc = PAGE_TYPE_LABELS.get(pt, (pt, "网页 URL"))
        st_cnt = sum(1 for x in items if x["phase"] == "structure")
        dt_cnt = len(items) - st_cnt
        pats = sorted({x["url_pattern"] for x in items if x["url_pattern"]})[:3]
        overview_rows.append(
            [
                f"{pt} ({zh_name})",
                desc,
                len(items),
                st_cnt,
                dt_cnt,
                _fmt_pct(len(items), total),
                " | ".join(pats),
                items[0]["url"],
            ]
        )
    overview_rows.append(
        [
            "全站合计",
            f"{len(l1_list)} 个一级栏目 / {len(l2_list)} 个二级栏目 / {len(l3_list)} 个三级栏目",
            total,
            total_struct,
            total_detail,
            "100.00%",
            f"{entry_url.rstrip('/')}/...",
            entry_url,
        ]
    )
    write_section(
        "一、全站概览（按页面类型与 URL 结构）",
        ["页面类型", "说明", "URL总数", "主结构页数", "详细页数", "占比", "URL结构模板", "示例URL"],
        overview_rows,
        int_cols={3, 4, 5},
        center_cols={6},
        bold_last=True,
    )

    # Block 2: 一级栏目汇总
    l1_rows: list[list[Any]] = []
    for c in l1_list:
        l1_rows.append(
            [
                c["l1"],
                len(c["l2_set"]),
                len(c["l3_set"]),
                c["total"],
                c["struct_count"],
                c["detail_count"],
                _fmt_pct(c["total"], total),
                " | ".join(sorted(c["patterns"])[:3]),
                c["sample_url"],
            ]
        )
    l1_rows.append(
        [
            "合计",
            len(l2_list),
            len(l3_list),
            total,
            total_struct,
            total_detail,
            "100.00%",
            f"共 {len(l1_list)} 个一级栏目",
            entry_url,
        ]
    )
    write_section(
        "二、一级栏目汇总",
        ["一级栏目", "二级栏目数", "三级栏目数", "URL总数", "结构页数", "详细页数", "占比", "URL结构模板", "代表URL"],
        l1_rows,
        int_cols={2, 3, 4, 5, 6},
        center_cols={7},
        bold_last=True,
    )

    # Block 3: 二级栏目汇总 (top 250)
    if l2_list:
        l2_rows: list[list[Any]] = []
        for c in l2_list[:250]:
            l2_rows.append(
                [
                    c["l1"],
                    c["l2"],
                    len(c["l3_set"]),
                    c["total"],
                    c["struct_count"],
                    c["detail_count"],
                    _fmt_pct(c["total"], total),
                    " | ".join(sorted(c["patterns"])[:3]),
                    c["sample_url"],
                ]
            )
        write_section(
            f"三、二级栏目汇总（展示前 {min(len(l2_list), 250)} / 共 {len(l2_list)} 个）",
            ["一级栏目", "二级栏目", "三级栏目数", "URL总数", "结构页数", "详细页数", "占比", "URL结构模板", "代表URL"],
            l2_rows,
            int_cols={3, 4, 5, 6},
            center_cols={7},
            bold_last=False,
        )

    # Block 4: 三级栏目汇总 (top 250)
    if l3_list:
        l3_rows: list[list[Any]] = []
        for c in l3_list[:250]:
            l3_rows.append(
                [
                    c["l1"],
                    c["l2"],
                    c["l3"],
                    c["total"],
                    c["struct_count"],
                    c["detail_count"],
                    _fmt_pct(c["total"], total),
                    " | ".join(sorted(c["patterns"])[:2]),
                    c["sample_url"],
                ]
            )
        write_section(
            f"四、三级栏目汇总（展示前 {min(len(l3_list), 250)} / 共 {len(l3_list)} 个）",
            ["一级栏目", "二级栏目", "三级栏目", "URL总数", "结构页数", "详细页数", "占比", "URL结构模板", "代表URL"],
            l3_rows,
            int_cols={4, 5, 6},
            center_cols={7},
            bold_last=False,
        )

    sum_widths = {1: 22, 2: 24, 3: 20, 4: 14, 5: 14, 6: 14, 7: 14, 8: 46, 9: 54, 10: 24}
    for col_i, width in sum_widths.items():
        ws_sum.column_dimensions[get_column_letter(col_i)].width = width

    # ---------------- Sheet 2: URL详情 ----------------
    ws_det = wb.create_sheet(title="URL详情")
    ws_det.views.sheetView[0].showGridLines = True
    det_headers = [
        "序号", "域名", "一级栏目", "二级栏目", "三级栏目",
        "阶段", "页面类型", "深度", "HTTP状态",
        "URL结构模板", "URL", "标题", "来源", "父级URL",
    ]
    ws_det.append(det_headers)
    for col_i in range(1, len(det_headers) + 1):
        c = ws_det.cell(row=1, column=col_i)
        c.font = font_hdr
        c.fill = fill_hdr
        c.alignment = align_center if col_i in (1, 6, 7, 8, 9) else align_left
        c.border = border_cell
    ws_det.row_dimensions[1].height = 22

    for idx_d, r in enumerate(rows, start=1):
        ws_det.append(
            [
                idx_d,
                _clean_excel_val(r["host"]),
                _clean_excel_val(r["l1"]),
                _clean_excel_val(r["l2"]),
                _clean_excel_val(r["l3"]),
                _clean_excel_val(r["phase"]),
                _clean_excel_val(r["page_type"]),
                int(r["depth"]),
                int(r["http_status"]) if r["http_status"] else "",
                _clean_excel_val(r["url_pattern"]),
                _clean_excel_val(r["url"]),
                _clean_excel_val(r["title"] or r["anchor_text"]),
                _clean_excel_val(r["sources"]),
                _clean_excel_val(r["parent_url"]),
            ]
        )

    ws_det.freeze_panes = "A2"
    ws_det.auto_filter.ref = f"A1:{get_column_letter(len(det_headers))}{len(rows) + 1}"
    det_widths = {
        1: 8, 2: 24, 3: 18, 4: 20, 5: 20, 6: 12, 7: 12,
        8: 8, 9: 11, 10: 46, 11: 58, 12: 40, 13: 24, 14: 44,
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
    """Write all report files into a single domain folder."""
    output_dir.mkdir(parents=True, exist_ok=True)
    txt_path = output_dir / "urls.txt"
    csv_path = output_dir / "urls.csv"
    summary_csv_path = output_dir / "summary.csv"
    summary_json_path = output_dir / "summary.json"
    tree_json_path = output_dir / "structure_tree.json"
    summary_xlsx_path = output_dir / "summary.xlsx"

    # 1. urls.txt
    with txt_path.open("w", encoding="utf-8", newline="\n") as f_txt:
        for r in rows:
            f_txt.write(r["url"] + "\n")

    # 2. urls.csv
    csv_fields = [
        "url", "host", "path", "phase", "page_type", "l1", "l2", "l3",
        "url_pattern", "depth", "http_status", "title", "anchor_text",
        "parent_url", "outlinks_count", "lastmod", "sources", "is_crawled", "crawled_at",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f_csv:
        writer = csv.DictWriter(f_csv, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    # 3. Rollups & summary.csv
    rollups = _build_hierarchy_rollups(rows)
    _write_summary_csv(summary_csv_path, site_label, entry_url, rows, rollups)

    # 4. summary.xlsx (optional if openpyxl installed)
    xlsx_ok = False
    if export_xlsx:
        xlsx_ok = _write_summary_xlsx(summary_xlsx_path, site_label, entry_url, rows, rollups)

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
    for candidate in (
        summary_xlsx_path if xlsx_ok else None,
        summary_csv_path,
        csv_path,
        txt_path,
        summary_json_path,
        tree_json_path if tree_json_path.exists() else None,
        output_dir / "site_urls.db",
    ):
        if candidate is not None and candidate.exists():
            exported_files.append(_file_info(candidate))

    return {
        "output_dir": str(output_dir),
        "summary": summary_payload,
        "files": exported_files,
        "xlsx_generated": xlsx_ok,
    }


def export_store(
    store: SiteUrlStore,
    primary_output_dir: Path,
    base_output_root: Path,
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
            host_dir = base_output_root / host_dir_name
            if host_dir.resolve() == primary_output_dir.resolve():
                continue
            host_rows = [r for r in all_rows if r["host"] == host]
            if not host_rows:
                continue
            export_dataset_to_dir(
                rows=host_rows,
                output_dir=host_dir,
                site_label=host,
                entry_url=host_rows[0]["url"],
                extra_meta={
                    **(extra_meta or {}),
                    "split_from_parent_dir": str(primary_output_dir),
                    "single_domain_host": host,
                },
                tree_data=None,
                export_xlsx=export_xlsx,
            )
            split_dirs.append(host_dir_name)

    primary_res["split_domain_dirs"] = split_dirs
    return primary_res
