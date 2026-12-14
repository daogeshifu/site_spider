"""Optional site adapter ported from fetch_huawei_community_urls.py for consumer.huawei.com/<site>/community/."""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
from typing import Any, Callable
from urllib.parse import urlsplit

from ..http_client import CrawlStoppedError, ResilientHttpClient
from ..scope import ScopePolicy
from ..storage import SiteUrlStore
from .base import BaseSiteAdapter, register_adapter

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


@register_adapter
class HuaweiCommunityAdapter(BaseSiteAdapter):
    """Detects Huawei Consumer Community URLs and enriches structure + detail URLs via SGW API."""

    name = "huawei_community"
    display_name = "华为消费者社区"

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
        parts = urlsplit(policy.seed_urls[0] if policy.scope == "subpath" else policy.entry_url)
        m = HUAWEI_COMMUNITY_RE.match(parts.path or "")
        if not m:
            return None
        return cls(site=m.group(1), policy=policy, client=client)

    def discover_gateway(self, homepage_html: str = "") -> tuple[str, str]:
        html = homepage_html
        # An integrated crawl already schedules the homepage within its HTTP budget.
        # Never issue a hidden second page request when it failed or was deferred.
        if not html and self.ingest is None:
            if self.can_fetch and not self.can_fetch(self.community_base):
                return self.sgw_api_base, self.sgw_app_id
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
        if self.can_fetch and not self.can_fetch(url):
            raise ValueError("robots.txt 未允许访问该接口")

        def validate(data: dict[str, Any]) -> None:
            if data.get("resultCode") not in (None, 0, "0", ""):
                raise ValueError(f"SGW resultCode={data['resultCode']}: {data.get('resultMsg', '')}")
            if endpoint == "category_forums/1":
                if not isinstance(data.get("categoryList"), list):
                    raise ValueError("SGW 缺少栏目列表 categoryList")
                return
            topics = data.get("topics")
            if payload["pageIndex"] == 1:
                total = str(data.get("totalTopics"))
                if not total.isascii() or not total.isdecimal():
                    raise ValueError("SGW 首页缺少有效帖子总数 totalTopics")
                if int(total) == 0 and topics == []:
                    return
                if int(total) == 0:
                    raise ValueError("SGW 零总数与帖子列表不一致")
            if not isinstance(topics, list) or not topics:
                raise ValueError("SGW 应有帖子但分页为空")
            for topic in topics:
                tid = str(topic.get("topicId", "")) if isinstance(topic, dict) else ""
                if not tid.isascii() or not tid.isdecimal():
                    raise ValueError("SGW 帖子缺少有效 topicId")

        return self.client.get_json(
            url, method="POST", payload=body, headers=headers, validate=validate, redirect_allowed=self.can_fetch,
        )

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
            self.incomplete = True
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
                            }
                        )

        self.forums = forums
        rows = [row for row in rows if self.policy.allows(row["url"])]
        self.publish(store, rows)
        on_progress(self.community_base)
        log(
            "SUCCESS",
            f"[Huawei 适配器] 主结构拉取完成：{len(categories)} 个一级分类，{len(forums)} 个二级版块，共 {len(rows)} 条结构 URL。",
        )
        return len(rows)

    def _topic_rows(
        self,
        topics: list[dict[str, Any]],
        forum_lookup: dict[str, dict[str, Any]],
        default_fid: str,
        source: str,
    ) -> list[dict[str, Any]]:
        rows = []
        for topic in topics:
            tid = topic["topicId"]
            url = f"{self.community_base}details/topicId-{tid}/"
            if not self.policy.allows(url):
                continue
            fid = str(topic.get("forumId") or default_fid)
            forum = forum_lookup.get(fid, {})
            rows.append({
                "url": url,
                "host": "consumer.huawei.com",
                "path": urlsplit(url).path,
                "depth": 3,
                "phase": "detail",
                "page_type": "topic",
                "l1": forum.get("category_name") or topic.get("categoryName") or "",
                "l2": forum.get("forum_name") or topic.get("forumName") or "",
                "url_pattern": self.community_base + "details/topicId-{id}/",
                "title": str(topic.get("subject") or ""),
                "parent_url": forum.get("url") or self.community_base,
                "lastmod": _ms_to_iso(topic.get("createDate")),
                "source": source,
                "extra_json": {"forum_id": fid, "topic_id": tid},
            })
        return rows

    def collect_details(
        self,
        store: SiteUrlStore,
        max_urls: int,
        log: Callable[[str, str], None],
        on_progress: Callable[[str], None],
        pause_check: Callable[[], None],
        should_stop: Callable[[], bool],
    ) -> int:
        """Collect board and site-wide feeds, checkpointing only complete, valid pages."""
        page_size = 200
        forums = {f["forum_id"]: f for f in self.forums}
        feeds = []
        for fid, forum in forums.items():
            feeds.append((
                {"forumId": int(fid) if fid.isdigit() else fid},
                f"forum:{fid}", f"{forum['forum_name']} ({fid})", "adapter:huawei_forum_api",
            ))
        if self.policy.allows(self.community_base):
            for qt in (0, 3):
                feeds.append((
                    {"queryType": qt}, f"global:{qt}", f"全站列表 queryType={qt}",
                    f"adapter:huawei_global_qt{qt}_api",
                ))

        # The API candidate cap is independent from the HTTP page budget and
        # from URLs found only via HTML or sitemaps. Only load this set if capped.
        known = store.adapter_topic_urls() if max_urls else set()
        self.limit_reached = False
        collected = 0
        failed_pages = 0
        for query, feed_key, label, source in feeds:
            page = 1
            pages = 1
            checkpoint = ""
            while page <= pages:
                pause_check()
                if should_stop():
                    raise CrawlStoppedError("Task stopped")
                if max_urls and len(known) >= max_urls:
                    self.limit_reached = True
                    log("INFO", f"[Huawei 适配器] 已达接口详情 URL 上限 {max_urls}，保留未完成的分页。")
                    return collected

                if page > 1 and store.is_task_done(f"{checkpoint}:p={page}"):
                    page += 1
                    continue
                on_progress(f"{label} (page {page}/{pages})")
                try:
                    res = self._post_api(
                        "topics/1",
                        {**query, "pageIndex": page, "pageSize": page_size, "sortMethod": 1},
                    )
                except CrawlStoppedError:
                    raise
                except Exception as exc:
                    failed_pages += 1
                    self.incomplete = True
                    log("WARN", f"[Huawei 适配器] {label} 第 {page} 页失败，保留待补抓：{exc}")
                    page += 1
                    continue

                topics = res["topics"]
                if page == 1:
                    total = int(res["totalTopics"])
                    pages = math.ceil(total / page_size)
                    log("INFO", f"[Huawei 适配器] {label}：接口报告 {total} 条帖子（{pages} 页）")
                    # A changed first page or total shifts page boundaries in the live feed.
                    first_ids = ",".join(str(t["topicId"]) for t in topics)
                    signature = hashlib.sha256(first_ids.encode()).hexdigest()[:16]
                    checkpoint = f"huawei:{self.site}:{feed_key}:ps={page_size}:total={total}:{signature}"
                rows = self._topic_rows(topics, forums, str(query.get("forumId", "")), source)
                if max_urls:
                    selected = []
                    for row in rows:
                        if row["url"] not in known and len(known) >= max_urls:
                            self.limit_reached = True
                            continue
                        known.add(row["url"])
                        selected.append(row)
                    rows = selected
                written = self.publish(store, rows)
                collected += written
                if topics and written == len(topics):
                    store.mark_task_done(f"{checkpoint}:p={page}", written)
                page += 1

        if failed_pages:
            log("WARN", f"[Huawei 适配器] {failed_pages} 个列表请求未完成，可基于缓存补抓。")
        return collected
