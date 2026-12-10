#!/usr/bin/env python3
"""
Generate a comprehensive `summary.csv` site link analysis report from a collected
Huawei Community SQLite database (`huawei_community_urls.db`).

The output CSV (UTF-8-SIG, Excel-ready) contains unified columns with two major parts:
  1. 汇总 (Summary):
     - 汇总-全站概览 : Total unique URLs and breakdown by page type & URL pattern
     - 汇总-一级栏目 : Level-1 category rollup (URL count, topic count, structure count, URL patterns)
     - 汇总-二级栏目 : Level-2 forum/gallery rollup (URL count, topic count, L3 subforum count, URL patterns)
     - 汇总-三级栏目 : Level-3 sub-forum rollup (queries Huawei API `subForumIds` for exact topic counts & mapping)
  2. 详情 (Details):
     - 详情-URL明细  : Every single collected URL with L1/L2/L3 labels, URL pattern, IDs, title, created_at, source

Usage:
  python3 generate_site_summary.py --site de --output-dir ./output_de
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from fetch_huawei_community_urls import HuaweiCommunityClient, utc_now_iso

SUBFORUM_URL_RE = re.compile(r"/list/forumId-(\d+)/subForumsId-(\d+)/?")
ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def clean_excel_val(val: Any) -> Any:
    if isinstance(val, str):
        return ILLEGAL_XML_RE.sub("", val)
    return val


def fmt_pct(part: int, total: int) -> str:
    if total <= 0:
        return "0.00%"
    return f"{(part / total) * 100:.2f}%"


def url_pattern_for(site: str, page_type: str) -> str:
    base = f"https://consumer.huawei.com/{site}/community"
    mapping = {
        "home": f"{base}/",
        "static": f"{base}/{{terms|privacy}}/",
        "forum": f"{base}/list/forumId-{{forumId}}/",
        "gallery": f"{base}/gallery/forumId-{{forumId}}/",
        "hfa": f"{base}/hfa/?forumId={{forumId}}",
        "subforum": f"{base}/list/forumId-{{forumId}}/subForumsId-{{subForumsId}}/",
        "topic": f"{base}/details/topicId-{{topicId}}/",
        "legacy_forum": f"{base}/details/topicId-{{topicId}}/",
    }
    return mapping.get(page_type, f"{base}/...")


def init_subforum_cache(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS subforum_stats (
            forum_id       TEXT NOT NULL,
            subforum_id    TEXT NOT NULL,
            subforum_name  TEXT DEFAULT '',
            api_total      INTEGER DEFAULT 0,
            fetched_topics INTEGER DEFAULT 0,
            updated_at     TEXT NOT NULL,
            PRIMARY KEY (forum_id, subforum_id)
        );

        CREATE TABLE IF NOT EXISTS subforum_topic_map (
            forum_id    TEXT NOT NULL,
            subforum_id TEXT NOT NULL,
            topic_id    INTEGER NOT NULL,
            PRIMARY KEY (forum_id, subforum_id, topic_id)
        );
        CREATE INDEX IF NOT EXISTS idx_stm_topic_id ON subforum_topic_map(topic_id);
        """
    )
    conn.commit()


def fetch_subforum_mappings(
    conn: sqlite3.Connection,
    site: str,
    delay: float,
    timeout: int,
    retries: int,
    refresh: bool,
) -> None:
    init_subforum_cache(conn)
    subforums = conn.execute(
        """
        SELECT category_name, forum_id, forum_name, title, url
        FROM urls
        WHERE page_type = 'subforum'
        ORDER BY category_name, CAST(forum_id AS INTEGER), url;
        """
    ).fetchall()
    if not subforums:
        print("No level-3 subforums found in DB; skipping subforum API query.")
        return

    parsed_sfs: list[tuple[str, str, str, str, str, str]] = []
    for cat_name, fid, fname, sf_name, sf_url in subforums:
        m = SUBFORUM_URL_RE.search(sf_url)
        sfid = m.group(2) if m else ""
        if sfid:
            parsed_sfs.append((cat_name, str(fid), fname, sfid, sf_name, sf_url))

    cached = {
        (r[0], r[1])
        for r in conn.execute("SELECT forum_id, subforum_id FROM subforum_stats;").fetchall()
    }
    pending = [sf for sf in parsed_sfs if refresh or (sf[1], sf[3]) not in cached]
    if not pending:
        print(f"All {len(parsed_sfs)} level-3 subforums already cached in DB.")
        return

    client = HuaweiCommunityClient(site=site, timeout=timeout, retries=retries, delay=delay)
    gw, _ = client.discover_gateway()
    print(f"Querying {len(pending)}/{len(parsed_sfs)} level-3 subforums via {gw} ...", flush=True)

    page_size = 200
    for idx, (cat_name, fid, fname, sfid, sf_name, _sf_url) in enumerate(pending, start=1):
        fid_val: int | str = int(fid) if fid.isdigit() else fid
        sfid_val: int | str = int(sfid) if sfid.isdigit() else sfid
        res1 = client.post_api(
            "topics/1",
            {
                "forumId": fid_val,
                "subForumIds": [sfid_val],
                "pageIndex": 1,
                "pageSize": page_size,
                "sortMethod": 1,
                "queryType": 0,
            },
            required_key="totalTopics",
        )
        api_total = int(res1.get("totalTopics") or 0)
        total_pages = max(1, math.ceil(api_total / page_size)) if api_total > 0 else 0
        topic_ids: set[int] = set()
        for t in res1.get("topics") or []:
            if t.get("topicId") is not None:
                topic_ids.add(int(t["topicId"]))

        for page_idx in range(2, total_pages + 1):
            res_p = client.post_api(
                "topics/1",
                {
                    "forumId": fid_val,
                    "subForumIds": [sfid_val],
                    "pageIndex": page_idx,
                    "pageSize": page_size,
                    "sortMethod": 1,
                    "queryType": 0,
                },
                required_key="topics",
                require_non_null=True,
            )
            for t in res_p.get("topics") or []:
                if t.get("topicId") is not None:
                    topic_ids.add(int(t["topicId"]))

        conn.execute(
            "DELETE FROM subforum_topic_map WHERE forum_id = ? AND subforum_id = ?;",
            (fid, sfid),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO subforum_topic_map (forum_id, subforum_id, topic_id) VALUES (?, ?, ?);",
            [(fid, sfid, tid) for tid in sorted(topic_ids)],
        )
        conn.execute(
            """
            INSERT INTO subforum_stats (forum_id, subforum_id, subforum_name, api_total, fetched_topics, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(forum_id, subforum_id) DO UPDATE SET
                subforum_name = excluded.subforum_name,
                api_total = excluded.api_total,
                fetched_topics = excluded.fetched_topics,
                updated_at = excluded.updated_at;
            """,
            (fid, sfid, sf_name, api_total, len(topic_ids), utc_now_iso()),
        )
        conn.commit()
        print(
            f"  [{idx}/{len(pending)}] {cat_name} > {fname} ({fid}) > {sf_name} (subForumsId={sfid}): "
            f"api_total={api_total}, mapped_topics={len(topic_ids)}",
            flush=True,
        )


def build_summary_csv(conn: sqlite3.Connection, site: str, out_csv: Path) -> dict[str, Any]:
    init_subforum_cache(conn)

    all_rows = conn.execute(
        """
        SELECT url, page_type, topic_id, forum_id, forum_name,
               category_name, title, created_at, lastmod, sources
        FROM urls
        ORDER BY
            CASE page_type
                WHEN 'home' THEN 1
                WHEN 'static' THEN 2
                WHEN 'forum' THEN 3
                WHEN 'gallery' THEN 4
                WHEN 'hfa' THEN 5
                WHEN 'subforum' THEN 6
                WHEN 'topic' THEN 7
                ELSE 8
            END,
            category_name ASC,
            CAST(NULLIF(forum_id, '') AS INTEGER) ASC,
            COALESCE(topic_id, 0) ASC,
            url ASC;
        """
    ).fetchall()

    total_urls = len(all_rows)

    # Load L3 subforum metadata & topic->subforums map
    sf_meta: dict[tuple[str, str], dict[str, Any]] = {}
    for cat_name, fid, fname, sf_name, sf_url in conn.execute(
        """
        SELECT category_name, forum_id, forum_name, title, url
        FROM urls
        WHERE page_type = 'subforum'
        ORDER BY category_name, CAST(forum_id AS INTEGER), url;
        """
    ).fetchall():
        m = SUBFORUM_URL_RE.search(sf_url)
        sfid = m.group(2) if m else ""
        sf_meta[(str(fid), sfid)] = {
            "category_name": cat_name,
            "forum_id": str(fid),
            "forum_name": fname,
            "subforum_id": sfid,
            "subforum_name": sf_name,
            "url": sf_url,
            "topic_ids": set(),
            "api_total": 0,
        }

    for fid, sfid, _name, api_total, _fetched in conn.execute(
        "SELECT forum_id, subforum_id, subforum_name, api_total, fetched_topics FROM subforum_stats;"
    ).fetchall():
        key = (str(fid), str(sfid))
        if key in sf_meta:
            sf_meta[key]["api_total"] = int(api_total or 0)

    topic_to_sfs: dict[int, list[tuple[str, str]]] = defaultdict(list)
    existing_topic_ids = {int(r[2]) for r in all_rows if r[1] == "topic" and r[2] is not None}
    for fid, sfid, tid in conn.execute(
        "SELECT forum_id, subforum_id, topic_id FROM subforum_topic_map ORDER BY CAST(subforum_id AS INTEGER);"
    ).fetchall():
        key = (str(fid), str(sfid))
        if key in sf_meta and int(tid) in existing_topic_ids:
            sf_meta[key]["topic_ids"].add(int(tid))
            topic_to_sfs[int(tid)].append((sfid, sf_meta[key]["subforum_name"]))

    # Index forums (L2) and categories (L1)
    forums_info: dict[str, dict[str, Any]] = {}
    cats_info: dict[str, dict[str, Any]] = {}
    by_page_type: dict[str, list[tuple[Any, ...]]] = defaultdict(list)

    for row in all_rows:
        url, ptype, tid, fid, fname, cname, title, created_at, lastmod, sources = row
        by_page_type[ptype].append(row)
        if ptype in ("forum", "gallery", "hfa"):
            forums_info[str(fid)] = {
                "category_name": cname,
                "forum_id": str(fid),
                "forum_name": fname,
                "page_type": ptype,
                "url": url,
                "subforums": [],
                "topic_ids": [],
                "struct_count": 1,
                "dates": [],
            }
            cats_info.setdefault(
                cname,
                {
                    "category_name": cname,
                    "forum_ids": [],
                    "subforum_count": 0,
                    "topic_count": 0,
                    "struct_count": 0,
                    "url_patterns": set(),
                    "sample_url": url,
                },
            )
            cats_info[cname]["forum_ids"].append(str(fid))
            cats_info[cname]["struct_count"] += 1
            cats_info[cname]["url_patterns"].add(url_pattern_for(site, ptype))

    for (fid, sfid), info in sf_meta.items():
        if fid in forums_info:
            forums_info[fid]["subforums"].append(info)
            forums_info[fid]["struct_count"] += 1
            cname = forums_info[fid]["category_name"]
            cats_info[cname]["subforum_count"] += 1
            cats_info[cname]["struct_count"] += 1
            cats_info[cname]["url_patterns"].add(url_pattern_for(site, "subforum"))

    for row in all_rows:
        url, ptype, tid, fid, fname, cname, title, created_at, lastmod, sources = row
        if ptype == "topic":
            sfid_key = str(fid or "")
            if sfid_key not in forums_info:
                bucket_fid = sfid_key if sfid_key else "unclassified"
                bucket_fname = (
                    f"{fname} (归档/未列出版块)"
                    if fname
                    else (
                        f"历史/未列出版块 forumId-{sfid_key}"
                        if sfid_key
                        else "未归类帖子（仅Sitemap等）"
                    )
                )
                bucket_cat = "历史/未列出版块"
                if bucket_fid not in forums_info:
                    forums_info[bucket_fid] = {
                        "category_name": bucket_cat,
                        "forum_id": sfid_key,
                        "forum_name": bucket_fname,
                        "page_type": "legacy_forum",
                        "url": (
                            f"https://consumer.huawei.com/{site}/community/list/forumId-{sfid_key}/"
                            if sfid_key
                            else f"https://consumer.huawei.com/{site}/community/"
                        ),
                        "subforums": [],
                        "topic_ids": [],
                        "struct_count": 0,
                        "dates": [],
                    }
                    cats_info.setdefault(
                        bucket_cat,
                        {
                            "category_name": bucket_cat,
                            "forum_ids": [],
                            "subforum_count": 0,
                            "topic_count": 0,
                            "struct_count": 0,
                            "url_patterns": set(),
                            "sample_url": url,
                        },
                    )
                    cats_info[bucket_cat]["forum_ids"].append(bucket_fid)
                sfid_key = bucket_fid

            forums_info[sfid_key]["topic_ids"].append(int(tid))
            if created_at:
                forums_info[sfid_key]["dates"].append(created_at)
            c = forums_info[sfid_key]["category_name"]
            cats_info[c]["topic_count"] += 1
            cats_info[c]["url_patterns"].add(url_pattern_for(site, "topic"))

    # Compose unified CSV rows
    fieldnames = [
        "区块",
        "层级",
        "一级栏目",
        "二级栏目",
        "三级栏目",
        "页面类型",
        "栏目下URL总数",
        "帖子详情页数",
        "结构页数",
        "下级栏目数",
        "占比",
        "URL结构模板",
        "URL",
        "forumId",
        "subForumsId",
        "topicId",
        "标题/说明",
        "创建时间",
        "来源",
    ]

    csv_rows: list[dict[str, Any]] = []

    # 1. 汇总-全站概览
    total_topics = len(by_page_type["topic"])
    total_struct = total_urls - total_topics
    all_tids = [int(r[2]) for r in by_page_type["topic"] if r[2] is not None]
    csv_rows.append(
        {
            "区块": "汇总-全站概览",
            "层级": "全站",
            "一级栏目": f"全站合计（{len(cats_info)}个1级栏目）",
            "二级栏目": f"{len(forums_info)}个2级版块",
            "三级栏目": f"{len(sf_meta)}个3级子版块",
            "页面类型": "ALL",
            "栏目下URL总数": total_urls,
            "帖子详情页数": total_topics,
            "结构页数": total_struct,
            "下级栏目数": len(cats_info),
            "占比": "100.00%",
            "URL结构模板": f"https://consumer.huawei.com/{site}/community/...",
            "URL": f"https://consumer.huawei.com/{site}/community/",
            "forumId": "",
            "subForumsId": "",
            "topicId": f"{min(all_tids)}~{max(all_tids)}" if all_tids else "",
            "标题/说明": "站点全部去重URL总览（Sitemap + 全部版块API + 全局API）",
            "创建时间": "",
            "来源": "sitemap+category_api+forum_api+global_qt0_api",
        }
    )

    ptype_labels = [
        ("home", "首页", "全站入口页"),
        ("static", "静态页", "社区条款与隐私政策页"),
        ("forum", "2级讨论版块页", "普通讨论区版块列表页"),
        ("gallery", "2级图库版块页", "摄影图库列表页"),
        ("subforum", "3级子版块页", "二级版块下的细分筛选子版块页"),
        ("topic", "帖子详情页", "具体主题帖/图库作品详情页"),
    ]
    for pt, pt_zh, desc in ptype_labels:
        items = by_page_type.get(pt, [])
        if not items:
            continue
        is_topic = pt == "topic"
        csv_rows.append(
            {
                "区块": "汇总-全站概览",
                "层级": "按页面类型",
                "一级栏目": "",
                "二级栏目": "",
                "三级栏目": "",
                "页面类型": f"{pt} ({pt_zh})",
                "栏目下URL总数": len(items),
                "帖子详情页数": len(items) if is_topic else 0,
                "结构页数": 0 if is_topic else len(items),
                "下级栏目数": "",
                "占比": fmt_pct(len(items), total_urls),
                "URL结构模板": url_pattern_for(site, pt),
                "URL": items[0][0],
                "forumId": "",
                "subForumsId": "",
                "topicId": f"{min(all_tids)}~{max(all_tids)}" if is_topic and all_tids else "",
                "标题/说明": desc,
                "创建时间": "",
                "来源": "",
            }
        )

    # 2. 汇总-一级栏目
    home_static_rows = by_page_type.get("home", []) + by_page_type.get("static", [])
    if home_static_rows:
        csv_rows.append(
            {
                "区块": "汇总-一级栏目",
                "层级": "1级栏目",
                "一级栏目": "首页与规则静态页",
                "二级栏目": "",
                "三级栏目": "",
                "页面类型": "home+static",
                "栏目下URL总数": len(home_static_rows),
                "帖子详情页数": 0,
                "结构页数": len(home_static_rows),
                "下级栏目数": 0,
                "占比": fmt_pct(len(home_static_rows), total_urls),
                "URL结构模板": f"{url_pattern_for(site, 'home')} | {url_pattern_for(site, 'static')}",
                "URL": f"https://consumer.huawei.com/{site}/community/",
                "forumId": "",
                "subForumsId": "",
                "topicId": "",
                "标题/说明": "包含 community 首页、terms、privacy",
                "创建时间": "",
                "来源": "structure",
            }
        )

    sorted_cats = sorted(
        cats_info.values(),
        key=lambda c: -(c["topic_count"] + c["struct_count"]),
    )
    for c in sorted_cats:
        c_total = c["topic_count"] + c["struct_count"]
        c_fids = sorted(c["forum_ids"], key=lambda x: int(x) if x.isdigit() else 0)
        csv_rows.append(
            {
                "区块": "汇总-一级栏目",
                "层级": "1级栏目",
                "一级栏目": c["category_name"],
                "二级栏目": f"含{len(c_fids)}个2级版块",
                "三级栏目": f"含{c['subforum_count']}个3级子版块",
                "页面类型": "category",
                "栏目下URL总数": c_total,
                "帖子详情页数": c["topic_count"],
                "结构页数": c["struct_count"],
                "下级栏目数": len(c_fids),
                "占比": fmt_pct(c_total, total_urls),
                "URL结构模板": " | ".join(sorted(c["url_patterns"])),
                "URL": c["sample_url"],
                "forumId": ",".join(c_fids),
                "subForumsId": "",
                "topicId": "",
                "标题/说明": f"1级栏目汇总（含下属{len(c_fids)}个2级版块、{c['subforum_count']}个3级子版块及全部帖子）",
                "创建时间": "",
                "来源": "category_api+forum_api+global_qt0_api",
            }
        )

    # 3. 汇总-二级栏目
    sorted_forums = sorted(
        forums_info.values(),
        key=lambda f: (
            -(len(f["topic_ids"]) + f["struct_count"]),
            f["category_name"],
            int(f["forum_id"]) if f["forum_id"].isdigit() else 0,
        ),
    )
    for f in sorted_forums:
        f_topics = len(f["topic_ids"])
        f_total = f_topics + f["struct_count"]
        f_sfs = f["subforums"]
        patterns = [url_pattern_for(site, f["page_type"])]
        if f_sfs:
            patterns.append(url_pattern_for(site, "subforum"))
        if f_topics:
            patterns.append(url_pattern_for(site, "topic"))
        tid_range = f"{min(f['topic_ids'])}~{max(f['topic_ids'])}" if f["topic_ids"] else ""
        date_range = f"{min(f['dates'])[:10]}~{max(f['dates'])[:10]}" if f["dates"] else ""
        # Count how many of this forum's topics have at least one L3 subforum mapping
        mapped_in_l3 = sum(1 for tid in f["topic_ids"] if tid in topic_to_sfs)
        note = (
            f"下含{len(f_sfs)}个3级子版块（其中{mapped_in_l3}条帖子归属3级子版块，{f_topics - mapped_in_l3}条未打3级标签）"
            if f_sfs
            else "无3级子版块"
        )
        csv_rows.append(
            {
                "区块": "汇总-二级栏目",
                "层级": "2级栏目",
                "一级栏目": f["category_name"],
                "二级栏目": f["forum_name"],
                "三级栏目": f"含{len(f_sfs)}个3级子版块" if f_sfs else "-",
                "页面类型": f["page_type"],
                "栏目下URL总数": f_total,
                "帖子详情页数": f_topics,
                "结构页数": f["struct_count"],
                "下级栏目数": len(f_sfs),
                "占比": fmt_pct(f_total, total_urls),
                "URL结构模板": " | ".join(patterns),
                "URL": f["url"],
                "forumId": f["forum_id"],
                "subForumsId": ",".join(
                    str(sf["subforum_id"])
                    for sf in sorted(f_sfs, key=lambda s: int(s["subforum_id"]) if s["subforum_id"].isdigit() else 0)
                ),
                "topicId": tid_range,
                "标题/说明": note,
                "创建时间": date_range,
                "来源": "category_api+forum_api+global_qt0_api",
            }
        )

    # 4. 汇总-三级栏目
    sorted_sfs = sorted(
        sf_meta.values(),
        key=lambda s: (
            s["category_name"],
            -(len(forums_info.get(s["forum_id"], {}).get("topic_ids", []))),
            -len(s["topic_ids"]),
            int(s["subforum_id"]) if s["subforum_id"].isdigit() else 0,
        ),
    )
    for sf in sorted_sfs:
        sf_topics = len(sf["topic_ids"])
        sf_total = sf_topics + 1  # 1 subforum list page + its matched topics
        tid_range = f"{min(sf['topic_ids'])}~{max(sf['topic_ids'])}" if sf["topic_ids"] else ""
        note = (
            f"API实时筛选 totalTopics={sf['api_total']}（与已入库帖子交集={sf_topics}；注：3级子版块为2级版块下的标签筛选视图，同一帖子可归属0个或1个以上子版块）"
        )
        csv_rows.append(
            {
                "区块": "汇总-三级栏目",
                "层级": "3级栏目",
                "一级栏目": sf["category_name"],
                "二级栏目": sf["forum_name"],
                "三级栏目": sf["subforum_name"],
                "页面类型": "subforum",
                "栏目下URL总数": sf_total,
                "帖子详情页数": sf_topics,
                "结构页数": 1,
                "下级栏目数": 0,
                "占比": fmt_pct(sf_total, total_urls),
                "URL结构模板": f"{url_pattern_for(site, 'subforum')} | {url_pattern_for(site, 'topic')}",
                "URL": sf["url"],
                "forumId": sf["forum_id"],
                "subForumsId": sf["subforum_id"],
                "topicId": tid_range,
                "标题/说明": note,
                "创建时间": "",
                "来源": "category_api+subforum_api",
            }
        )

    # 5. 详情-URL明细
    for row in all_rows:
        url, ptype, tid, fid, fname, cname, title, created_at, lastmod, sources = row
        is_topic = ptype == "topic"
        l1 = cname if cname else ("首页与规则静态页" if ptype in ("home", "static") else "")
        l2 = fname
        if is_topic and not l1:
            bkey = str(fid or "") if str(fid or "") in forums_info else "unclassified"
            if bkey in forums_info:
                l1 = forums_info[bkey]["category_name"]
                l2 = l2 or forums_info[bkey]["forum_name"]
        l3 = ""
        sfid_str = ""
        if ptype == "subforum":
            l3 = title
            m = SUBFORUM_URL_RE.search(url)
            sfid_str = m.group(2) if m else ""
        elif is_topic and tid is not None and int(tid) in topic_to_sfs:
            sfs_for_tid = topic_to_sfs[int(tid)]
            sfid_str = "|".join(x[0] for x in sfs_for_tid)
            l3 = "|".join(x[1] for x in sfs_for_tid)

        csv_rows.append(
            {
                "区块": "详情-URL明细",
                "层级": "页面明细",
                "一级栏目": l1,
                "二级栏目": l2,
                "三级栏目": l3,
                "页面类型": ptype,
                "栏目下URL总数": 1,
                "帖子详情页数": 1 if is_topic else 0,
                "结构页数": 0 if is_topic else 1,
                "下级栏目数": "",
                "占比": "",
                "URL结构模板": url_pattern_for(site, ptype),
                "URL": url,
                "forumId": fid,
                "subForumsId": sfid_str,
                "topicId": tid if tid is not None else "",
                "标题/说明": title,
                "创建时间": created_at,
                "来源": sources,
            }
        )

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f_out:
        writer = csv.DictWriter(f_out, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)

    summary_rows_count = len(csv_rows) - total_urls

    # Also build styled multi-sheet Excel workbook (`summary.xlsx`) with:
    #   Sheet 1: 汇总统计
    #   Sheet 2: URL详情
    out_xlsx = out_csv.with_suffix(".xlsx")
    xlsx_generated = False
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        wb = Workbook()

        # Styles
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

        # ---------------- Sheet 1: 汇总统计 ----------------
        ws_sum = wb.active
        ws_sum.title = "汇总统计"
        ws_sum.views.sheetView[0].showGridLines = True

        # Top banner
        ws_sum.merge_cells("A1:N1")
        ws_sum["A1"] = f"HUAWEI Community (/{site}/community/) 站点链接汇总统计分析"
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
            sec_cell = ws_sum.cell(row=cur_row, column=1, value=clean_excel_val(title_text))
            sec_cell.font = font_sec
            sec_cell.fill = fill_sec
            sec_cell.alignment = Alignment(horizontal="left", vertical="center", indent=1)
            ws_sum.row_dimensions[cur_row].height = 22
            cur_row += 1

            for col_i, h in enumerate(headers, start=1):
                c = ws_sum.cell(row=cur_row, column=col_i, value=clean_excel_val(h))
                c.font = font_hdr
                c.fill = fill_hdr
                c.alignment = align_center if col_i in (int_cols | center_cols) else align_left
                c.border = border_cell
            ws_sum.row_dimensions[cur_row].height = 22
            cur_row += 1

            for idx_r, row_vals in enumerate(data_rows):
                is_last_bold = bold_last and (idx_r == len(data_rows) - 1)
                for col_i, val in enumerate(row_vals, start=1):
                    c = ws_sum.cell(row=cur_row, column=col_i, value=clean_excel_val(val))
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
        for pt, pt_zh, desc in ptype_labels:
            items = by_page_type.get(pt, [])
            if not items:
                continue
            overview_rows.append(
                [
                    f"{pt} ({pt_zh})",
                    desc,
                    len(items),
                    fmt_pct(len(items), total_urls),
                    url_pattern_for(site, pt),
                    items[0][0],
                ]
            )
        overview_rows.append(
            [
                "全站合计",
                f"{len(cats_info)} 个1级栏目 / {len(forums_info)} 个2级版块 / {len(sf_meta)} 个3级子版块",
                total_urls,
                "100.00%",
                f"https://consumer.huawei.com/{site}/community/...",
                f"https://consumer.huawei.com/{site}/community/",
            ]
        )
        write_section(
            "一、全站概览（按页面类型与 URL 结构）",
            ["页面类型", "说明", "URL数量", "占比", "URL结构模板", "示例URL"],
            overview_rows,
            int_cols={3},
            center_cols={4},
            bold_last=True,
        )

        # Block 2: 1级栏目汇总
        l1_table_rows: list[list[Any]] = []
        for c in sorted_cats:
            c_total = c["topic_count"] + c["struct_count"]
            l1_table_rows.append(
                [
                    c["category_name"],
                    len(c["forum_ids"]),
                    c["subforum_count"],
                    c_total,
                    c["topic_count"],
                    c["struct_count"],
                    fmt_pct(c_total, total_urls),
                    " | ".join(sorted(c["url_patterns"])),
                    c["sample_url"],
                ]
            )
        if home_static_rows:
            l1_table_rows.append(
                [
                    "首页与规则静态页",
                    0,
                    0,
                    len(home_static_rows),
                    0,
                    len(home_static_rows),
                    fmt_pct(len(home_static_rows), total_urls),
                    f"{url_pattern_for(site, 'home')} | {url_pattern_for(site, 'static')}",
                    f"https://consumer.huawei.com/{site}/community/",
                ]
            )
        l1_table_rows.append(
            [
                "合计",
                len(forums_info),
                len(sf_meta),
                total_urls,
                total_topics,
                total_struct,
                "100.00%",
                f"共 {len([p for p, _, _ in ptype_labels if by_page_type.get(p)])} 类 URL 结构模板",
                f"https://consumer.huawei.com/{site}/community/",
            ]
        )
        write_section(
            "二、1级栏目汇总",
            [
                "一级栏目",
                "2级版块数",
                "3级子版块数",
                "栏目下URL总数",
                "帖子详情页数",
                "结构页数",
                "占比",
                "URL结构模板",
                "代表URL",
            ],
            l1_table_rows,
            int_cols={2, 3, 4, 5, 6},
            center_cols={7},
            bold_last=True,
        )

        # Block 3: 2级栏目汇总
        l2_table_rows: list[list[Any]] = []
        for f in sorted_forums:
            f_topics = len(f["topic_ids"])
            f_total = f_topics + f["struct_count"]
            f_sfs = f["subforums"]
            patterns = [url_pattern_for(site, f["page_type"])]
            if f_sfs:
                patterns.append(url_pattern_for(site, "subforum"))
            if f_topics:
                patterns.append(url_pattern_for(site, "topic"))
            tid_range = f"{min(f['topic_ids'])}~{max(f['topic_ids'])}" if f["topic_ids"] else ""
            date_range = f"{min(f['dates'])[:10]}~{max(f['dates'])[:10]}" if f["dates"] else ""
            mapped_in_l3 = sum(1 for tid in f["topic_ids"] if tid in topic_to_sfs)
            note = (
                f"{mapped_in_l3}条归属3级子版块，{f_topics - mapped_in_l3}条无3级标签"
                if f_sfs
                else "无3级子版块"
            )
            l2_table_rows.append(
                [
                    f["category_name"],
                    f["forum_name"],
                    f["page_type"],
                    f["forum_id"],
                    len(f_sfs),
                    f_total,
                    f_topics,
                    f["struct_count"],
                    fmt_pct(f_total, total_urls),
                    " | ".join(patterns),
                    f["url"],
                    tid_range,
                    date_range,
                    note,
                ]
            )
        l2_table_rows.append(
            [
                "合计（不含3条首页/静态页）",
                f"共{len(sorted_forums)}个2级版块",
                "",
                "",
                len(sf_meta),
                total_urls - len(home_static_rows),
                total_topics,
                total_struct - len(home_static_rows),
                fmt_pct(total_urls - len(home_static_rows), total_urls),
                "",
                "",
                "",
                "",
                "",
            ]
        )
        write_section(
            "三、2级栏目汇总（版块与图库）",
            [
                "一级栏目",
                "二级栏目",
                "页面类型",
                "forumId",
                "3级子版块数",
                "栏目下URL总数",
                "帖子详情页数",
                "结构页数",
                "占比",
                "URL结构模板",
                "版块入口URL",
                "topicId范围",
                "时间范围",
                "说明",
            ],
            l2_table_rows,
            int_cols={5, 6, 7, 8},
            center_cols={3, 4, 9, 12, 13},
            bold_last=True,
        )

        # Block 4: 3级栏目汇总
        l3_table_rows: list[list[Any]] = []
        for sf in sorted_sfs:
            sf_topics = len(sf["topic_ids"])
            sf_total = sf_topics + 1
            tid_range = f"{min(sf['topic_ids'])}~{max(sf['topic_ids'])}" if sf["topic_ids"] else ""
            l3_table_rows.append(
                [
                    sf["category_name"],
                    sf["forum_name"],
                    sf["subforum_name"],
                    sf["forum_id"],
                    sf["subforum_id"],
                    sf_total,
                    sf_topics,
                    1,
                    fmt_pct(sf_total, total_urls),
                    f"{url_pattern_for(site, 'subforum')} | {url_pattern_for(site, 'topic')}",
                    sf["url"],
                    tid_range,
                    f"API实时筛选 totalTopics={sf['api_total']}（注：3级子版块为2级版块下的筛选标签视图，未打标签帖子仅归属2级）",
                ]
            )
        write_section(
            "四、3级栏目汇总（子版块精确统计）",
            [
                "一级栏目",
                "二级栏目",
                "三级栏目",
                "forumId",
                "subForumsId",
                "栏目下URL总数",
                "帖子详情页数",
                "结构页数",
                "占比",
                "URL结构模板",
                "子版块入口URL",
                "topicId范围",
                "说明",
            ],
            l3_table_rows,
            int_cols={6, 7, 8},
            center_cols={4, 5, 9, 12},
            bold_last=False,
        )

        # Set readable column widths on Sheet 1
        sum_widths = {
            1: 22, 2: 26, 3: 24, 4: 15, 5: 15, 6: 16, 7: 15,
            8: 14, 9: 14, 10: 56, 11: 56, 12: 18, 13: 24, 14: 36,
        }
        for col_i, w in sum_widths.items():
            ws_sum.column_dimensions[get_column_letter(col_i)].width = w

        # ---------------- Sheet 2: URL详情 ----------------
        ws_det = wb.create_sheet(title="URL详情")
        ws_det.views.sheetView[0].showGridLines = True
        det_headers = [
            "序号",
            "一级栏目",
            "二级栏目",
            "三级栏目",
            "页面类型",
            "URL结构模板",
            "URL",
            "forumId",
            "subForumsId",
            "topicId",
            "标题",
            "创建时间",
            "来源",
        ]
        ws_det.append(det_headers)
        for col_i in range(1, len(det_headers) + 1):
            c = ws_det.cell(row=1, column=col_i)
            c.font = font_hdr
            c.fill = fill_hdr
            c.alignment = align_center if col_i in (1, 5, 8, 9, 10, 12) else align_left
            c.border = border_cell
        ws_det.row_dimensions[1].height = 22

        for idx_d, row in enumerate(all_rows, start=1):
            url, ptype, tid, fid, fname, cname, title, created_at, lastmod, sources = row
            is_topic = ptype == "topic"
            l1 = cname if cname else ("首页与规则静态页" if ptype in ("home", "static") else "")
            l2 = fname
            if is_topic and not l1:
                bkey = str(fid or "") if str(fid or "") in forums_info else "unclassified"
                if bkey in forums_info:
                    l1 = forums_info[bkey]["category_name"]
                    l2 = l2 or forums_info[bkey]["forum_name"]
            if is_topic and not l1:
                bkey = str(fid or "") if str(fid or "") in forums_info else "unclassified"
                if bkey in forums_info:
                    l1 = forums_info[bkey]["category_name"]
                    l2 = l2 or forums_info[bkey]["forum_name"]
            l3 = ""
            sfid_str = ""
            if ptype == "subforum":
                l3 = title
                m = SUBFORUM_URL_RE.search(url)
                sfid_str = m.group(2) if m else ""
            elif is_topic and tid is not None and int(tid) in topic_to_sfs:
                sfs_for_tid = topic_to_sfs[int(tid)]
                sfid_str = "|".join(x[0] for x in sfs_for_tid)
                l3 = "|".join(x[1] for x in sfs_for_tid)

            ws_det.append(
                [
                    idx_d,
                    clean_excel_val(l1),
                    clean_excel_val(l2),
                    clean_excel_val(l3),
                    clean_excel_val(ptype),
                    clean_excel_val(url_pattern_for(site, ptype)),
                    clean_excel_val(url),
                    clean_excel_val(fid),
                    clean_excel_val(sfid_str),
                    int(tid) if tid is not None else "",
                    clean_excel_val(title),
                    clean_excel_val(created_at),
                    clean_excel_val(sources),
                ]
            )

        ws_det.freeze_panes = "A2"
        ws_det.auto_filter.ref = f"A1:{get_column_letter(len(det_headers))}{len(all_rows) + 1}"
        det_widths = {
            1: 9, 2: 16, 3: 24, 4: 24, 5: 12, 6: 54,
            7: 62, 8: 11, 9: 13, 10: 11, 11: 48, 12: 20, 13: 26,
        }
        for col_i, w in det_widths.items():
            ws_det.column_dimensions[get_column_letter(col_i)].width = w

        wb.save(str(out_xlsx))
        xlsx_generated = True
    except ImportError:
        print("  [warn] openpyxl not installed; skipping summary.xlsx export.", file=sys.stderr)

    return {
        "out_csv": str(out_csv),
        "out_xlsx": str(out_xlsx) if xlsx_generated else None,
        "total_csv_rows": len(csv_rows),
        "summary_rows": summary_rows_count,
        "detail_rows": total_urls,
        "l1_count": len(cats_info),
        "l2_count": len(forums_info),
        "l3_count": len(sf_meta),
        "topics_mapped_to_l3": len(topic_to_sfs),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate summary.csv (Summary + Details across L1/L2/L3) for Huawei Community."
    )
    parser.add_argument("--site", default="de", help="Site code (default: de)")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "output_de",
        help="Directory containing huawei_community_urls.db (default: ./output_de)",
    )
    parser.add_argument(
        "--skip-subforum-api",
        action="store_true",
        help="Do not query API for L3 subforum topic counts; use cached DB data only",
    )
    parser.add_argument(
        "--refresh-subforums",
        action="store_true",
        help="Re-query all L3 subforums from API even if already cached",
    )
    parser.add_argument("--delay", type=float, default=0.35, help="Request delay seconds (default: 0.35)")
    parser.add_argument("--timeout", type=int, default=25, help="Request timeout seconds (default: 25)")
    parser.add_argument("--retries", type=int, default=5, help="Max retries (default: 5)")
    args = parser.parse_args()

    db_path = args.output_dir / "huawei_community_urls.db"
    if not db_path.exists():
        print(f"ERROR: Database not found: {db_path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(str(db_path))
    try:
        if not args.skip_subforum_api:
            fetch_subforum_mappings(
                conn=conn,
                site=args.site,
                delay=args.delay,
                timeout=args.timeout,
                retries=args.retries,
                refresh=args.refresh_subforums,
            )
        out_csv = args.output_dir / "summary.csv"
        stats = build_summary_csv(conn, args.site, out_csv)
    finally:
        conn.close()

    print("\n=== SUMMARY.CSV GENERATED ===")
    for k, v in stats.items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
