"""Optional site adapter ported from fetch_huawei_community_urls.py for consumer.huawei.com/<site>/community/."""

from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any, Callable
from urllib.parse import urlsplit

from ..http_client import CrawlStoppedError, ResilientHttpClient
from ..scope import ScopePolicy
from ..storage import SiteUrlStore

SGW_API_BASE_DEFAULT = "https://sgw-sg.c.huawei.com/forward/club/forum/"
SGW_APP_ID_DEFAULT = "5881CD5912A8D0AA39AEC96F2EC2388A"
HUAWEI_COMMUNITY_RE = re.compile(r"^/([^/]+)/community(?:/|$)", re.IGNORECASE)
SGW_API_URL_RE = re.compile(
    r'<item[^>]+data-key=["\']sgwApiUrl["\'][^>]+data-value=["\']([^"\']*)["\']',
    re.IGNORECASE,
)
SGW_APP_ID_RE = re.compile(
    r'<item[^>]+data-key=["\']sgwAppId["\'][^>]+data-value=["\']([^"\']*)["\']',
    re.IGNORECASE,
)


def _ms_to_iso(raw_ms: Any) -> str:
    if raw_ms is None or raw_ms == "":
        return ""
    try:
        ts = int(raw_ms) / 1000.0
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OSError):
        return ""


class HuaweiCommunityAdapter:
    """Detects Huawei Consumer Community URLs and enriches structure + detail URLs via SGW API."""

    name = "huawei_community"

    def __init__(self, site: str, policy: ScopePolicy, client: ResilientHttpClient) -> None:
        self.site = site.strip("/")
        self.api_site = self.site.replace("-", "").lower()
        if self.api_site == "worldwide":
            self.api_site = "en"
        self.policy = policy
        self.client = client
        self.community_base = f"https://consumer.huawei.com/{self.site}/community/"
        self.sgw_api_base = SGW_API_BASE_DEFAULT
        self.sgw_app_id = SGW_APP_ID_DEFAULT
        self.forums: list[dict[str, Any]] = []

    @classmethod
    def match(cls, policy: ScopePolicy, client: ResilientHttpClient) -> "HuaweiCommunityAdapter | None":
        if policy.entry_host != "consumer.huawei.com":
            return None
        parts = urlsplit(policy.entry_url)
        m = HUAWEI_COMMUNITY_RE.match(parts.path or "")
        if not m:
            return None
        return cls(site=m.group(1), policy=policy, client=client)

    def discover_gateway(self, homepage_html: str = "") -> tuple[str, str]:
        html = homepage_html
        if not html:
            try:
                resp = self.client.request(self.community_base)
                html = resp.text()
            except CrawlStoppedError:
                raise
            except Exception:
                return self.sgw_api_base, self.sgw_app_id

        m_url = SGW_API_URL_RE.search(html)
        if m_url and m_url.group(1).strip():
            url = m_url.group(1).strip()
            if url.startswith("//"):
                url = "https:" + url
            self.sgw_api_base = url.rstrip("/") + "/"
        m_app = SGW_APP_ID_RE.search(html)
        if m_app and m_app.group(1).strip():
            self.sgw_app_id = m_app.group(1).strip()
        return self.sgw_api_base, self.sgw_app_id

    def _post_api(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {
            "site": self.api_site,
            "sgwAppId": self.sgw_app_id,
            **payload,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "request-source": "H5",
            "site": self.api_site,
            "SGW-APP-ID": self.sgw_app_id,
            "Origin": "https://consumer.huawei.com",
            "Referer": self.community_base,
        }
        url = self.sgw_api_base + endpoint
        return self.client.get_json(url, method="POST", payload=body, headers=headers)

    def extra_sitemaps(self) -> list[str]:
        return [f"{self.community_base}forum-sitemap.xml"]

    def collect_structure(
        self,
        store: SiteUrlStore,
        log: Callable[[str, str], None],
        on_progress: Callable[[str], None],
        homepage_html: str = "",
    ) -> int:
        """Phase 1 enrichment: collect category -> forum/gallery -> subforum tree via SGW API."""
        gw, _ = self.discover_gateway(homepage_html=homepage_html)
        log("STAGE", f"[Huawei 适配器] 自动识别区域网关 {gw}，正在拉取社区栏目树 (category_forums/1)...")

        try:
            data = self._post_api("category_forums/1", {})
        except CrawlStoppedError:
            raise
        except Exception as exc:
            log("WARN", f"[Huawei 适配器] 拉取栏目树失败，将回退到通用爬取: {exc}")
            return 0

        categories = data.get("categoryList") or []
        base_pat = f"https://consumer.huawei.com/{self.site}/community"
        rows: list[dict[str, Any]] = [
            {
                "url": self.community_base,
                "host": "consumer.huawei.com",
                "path": f"/{self.site}/community/",
                "depth": 0,
                "phase": "structure",
                "page_type": "home",
                "l1": "首页",
                "l2": "",
                "l3": "",
                "url_pattern": f"{base_pat}/",
                "title": "HUAWEI Community Home",
                "source": "adapter:huawei_structure",
                "is_crawled": 1,
            },
            {
                "url": f"{self.community_base}terms/",
                "host": "consumer.huawei.com",
                "path": f"/{self.site}/community/terms/",
                "depth": 1,
                "phase": "structure",
                "page_type": "static",
                "l1": "首页与规则静态页",
                "l2": "terms",
                "l3": "",
                "url_pattern": f"{base_pat}/terms/",
                "title": "Community Terms",
                "source": "adapter:huawei_structure",
                "is_crawled": 1,
            },
            {
                "url": f"{self.community_base}privacy/",
                "host": "consumer.huawei.com",
                "path": f"/{self.site}/community/privacy/",
                "depth": 1,
                "phase": "structure",
                "page_type": "static",
                "l1": "首页与规则静态页",
                "l2": "privacy",
                "l3": "",
                "url_pattern": f"{base_pat}/privacy/",
                "title": "Community Privacy",
                "source": "adapter:huawei_structure",
                "is_crawled": 1,
            },
        ]

        forums: list[dict[str, Any]] = []
        for cat in categories:
            cat_name = str(cat.get("categoryName") or "未分类")
            cat_type = int(cat.get("categoryType") or 0)
            for forum in cat.get("forumList") or []:
                fid = str(forum.get("forumId") or "")
                fname = str(forum.get("forumName") or f"forum-{fid}")
                if not fid:
                    continue
                if cat_type == 1:
                    f_url = f"{self.community_base}gallery/forumId-{fid}/"
                    p_type = "gallery"
                    f_pat = f"{base_pat}/gallery/forumId-{{id}}/"
                elif cat_type == 3:
                    f_url = f"{self.community_base}hfa/?forumId={fid}"
                    p_type = "hfa"
                    f_pat = f"{base_pat}/hfa/?forumId={{val}}"
                else:
                    f_url = f"{self.community_base}list/forumId-{fid}/"
                    p_type = "forum"
                    f_pat = f"{base_pat}/list/forumId-{{id}}/"

                if self.policy.allows(f_url):
                    rows.append(
                        {
                            "url": f_url,
                            "host": "consumer.huawei.com",
                            "path": urlsplit(f_url).path,
                            "depth": 1,
                            "phase": "structure",
                            "page_type": p_type,
                            "l1": cat_name,
                            "l2": fname,
                            "l3": "",
                            "url_pattern": f_pat,
                            "title": fname,
                            "parent_url": self.community_base,
                            "source": "adapter:huawei_category_api",
                            "extra_json": {"forum_id": fid, "category_type": cat_type},
                            "is_crawled": 1,
                        }
                    )
                    forums.append(
                        {
                            "forum_id": fid,
                            "forum_name": fname,
                            "category_name": cat_name,
                            "category_type": cat_type,
                            "url": f_url,
                        }
                    )

                for sf in forum.get("subForumList") or []:
                    sfid = sf.get("subForumsId")
                    sfname = str(sf.get("name") or "")
                    if sfid is None:
                        continue
                    sf_url = f"{self.community_base}list/forumId-{fid}/subForumsId-{sfid}/"
                    if self.policy.allows(sf_url):
                        rows.append(
                            {
                                "url": sf_url,
                                "host": "consumer.huawei.com",
                                "path": urlsplit(sf_url).path,
                                "depth": 2,
                                "phase": "structure",
                                "page_type": "subforum",
                                "l1": cat_name,
                                "l2": fname,
                                "l3": sfname or f"subForum-{sfid}",
                                "url_pattern": f"{base_pat}/list/forumId-{{id}}/subForumsId-{{id}}/",
                                "title": sfname,
                                "parent_url": f_url,
                                "source": "adapter:huawei_category_api",
                                "extra_json": {"forum_id": fid, "subforum_id": str(sfid)},
                                "is_crawled": 1,
                            }
                        )

        self.forums = forums
        store.upsert_urls(rows)
        on_progress(self.community_base)
        log(
            "SUCCESS",
            f"[Huawei 适配器] 主结构拉取完成：{len(categories)} 个一级分类，{len(forums)} 个二级版块，共 {len(rows)} 条结构 URL。",
        )
        return len(rows)

    def collect_details(
        self,
        store: SiteUrlStore,
        max_urls: int,
        log: Callable[[str, str], None],
        on_progress: Callable[[str], None],
        pause_check: Callable[[], None],
        should_stop: Callable[[], bool],
    ) -> int:
        """Phase 2 enrichment: paginate topics under each discovered forum (pause/stop safe)."""
        if not self.forums:
            return 0

        page_size = 200
        base_pat = f"https://consumer.huawei.com/{self.site}/community/details/topicId-{{id}}/"
        total_collected = 0
        log("STAGE", f"[Huawei 适配器] 开始顺着 {len(self.forums)} 个主结构版块拉取帖子详情 URL...")

        for idx, forum in enumerate(self.forums, start=1):
            if should_stop():
                break
            pause_check()
            if max_urls > 0 and store.get_stats()["discovered_urls"] >= max_urls:
                log("INFO", f"[Huawei 适配器] 已达到最大 URL 限制 ({max_urls})，停止继续翻页。")
                break

            fid = forum["forum_id"]
            fname = forum["forum_name"]
            cat_name = forum["category_name"]
            fid_val: int | str = int(fid) if fid.isdigit() else fid

            try:
                first_res = self._post_api(
                    "topics/1",
                    {"forumId": fid_val, "pageIndex": 1, "pageSize": page_size, "sortMethod": 1},
                )
            except CrawlStoppedError:
                raise
            except Exception as exc:
                log("WARN", f"[Huawei 适配器] 版块 {fname}({fid}) 第1页失败: {exc}")
                continue

            total_topics = int(first_res.get("totalTopics") or 0)
            total_pages = max(1, math.ceil(total_topics / page_size)) if total_topics > 0 else 0
            log(
                "INFO",
                f"[Huawei 适配器] [{idx}/{len(self.forums)}] {cat_name} > {fname}: 约 {total_topics} 条帖子 ({total_pages} 页)",
            )

            for p in range(1, total_pages + 1):
                if should_stop():
                    break
                pause_check()
                if max_urls > 0 and store.get_stats()["discovered_urls"] >= max_urls:
                    break

                task_key = f"huawei:{self.site}:forum:{fid}:p={p}"
                if store.is_task_done(task_key):
                    continue

                if p == 1:
                    res = first_res
                else:
                    try:
                        res = self._post_api(
                            "topics/1",
                            {"forumId": fid_val, "pageIndex": p, "pageSize": page_size, "sortMethod": 1},
                        )
                    except CrawlStoppedError:
                        raise
                    except Exception as exc:
                        log("WARN", f"[Huawei 适配器] 版块 {fname}({fid}) 第 {p} 页失败: {exc}")
                        continue

                topics = res.get("topics") or []
                rows: list[dict[str, Any]] = []
                for t in topics:
                    tid = t.get("topicId")
                    if tid is None:
                        continue
                    t_url = f"{self.community_base}details/topicId-{tid}/"
                    if not self.policy.allows(t_url):
                        continue
                    rows.append(
                        {
                            "url": t_url,
                            "host": "consumer.huawei.com",
                            "path": f"/{self.site}/community/details/topicId-{tid}/",
                            "depth": 3,
                            "phase": "detail",
                            "page_type": "topic",
                            "l1": cat_name,
                            "l2": fname,
                            "l3": "",
                            "url_pattern": base_pat,
                            "title": str(t.get("subject") or ""),
                            "parent_url": forum["url"],
                            "lastmod": _ms_to_iso(t.get("createDate")),
                            "source": "adapter:huawei_forum_api",
                            "extra_json": {"forum_id": fid, "topic_id": tid},
                            "is_crawled": 1,
                        }
                    )
                if rows:
                    store.upsert_urls(rows)
                    total_collected += len(rows)
                store.mark_task_done(task_key, len(rows))
                on_progress(f"{forum['url']} (page {p}/{total_pages})")

        return total_collected
