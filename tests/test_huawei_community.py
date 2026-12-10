"""Regression coverage for incomplete Huawei Community API pages and supplemental crawls."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from site_spider.adapters.huawei_community import HuaweiCommunityAdapter
from site_spider.http_client import HttpResponse, ResilientHttpClient
from site_spider.scope import ScopePolicy
from site_spider.storage import SiteUrlStore


class HuaweiCommunityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = SiteUrlStore(Path(tmp.name) / "urls.db")
        self.addCleanup(self.store.close)
        self.client = ResilientHttpClient("test", retries=2, delay=0)
        self.base = "https://consumer.huawei.com/de/community/"
        self.adapter = HuaweiCommunityAdapter.match(ScopePolicy.from_url(self.base, scope="subpath"), self.client)
        self.warn = []
        self.calls = []
        self.pages = {}

        def request(url, **kwargs):
            payload = json.loads(kwargs["data"])
            self.assertEqual(payload["site"], "de")
            feed = payload.get("forumId", payload.get("queryType"))
            key = (feed, payload["pageIndex"])
            self.calls.append(key)
            responses = self.pages[key]
            data = responses.pop(0) if len(responses) > 1 else responses[0]
            return HttpResponse(url, 200, "application/json", json.dumps(data).encode(), {})

        for name, impl in [("request", request), ("_sleep_interruptible", lambda seconds: None)]:
            mock = patch.object(self.client, name, impl)
            mock.start()
            self.addCleanup(mock.stop)

    def collect(self, limit=0):
        self.adapter.collect_details(
            self.store, limit, lambda level, msg: self.warn.append((level, msg)),
            lambda _: None, lambda: None, lambda: False,
        )

    @staticmethod
    def page(total, ids):
        return {"resultCode": "0", "totalTopics": total, "topics": [
            {"topicId": i, "forumId": 42, "subject": f"Photo {i}"} for i in ids
        ]}

    def test_global_feed_retries_and_recovers_an_empty_cached_page(self):
        self.adapter.forums = [{"forum_id": "42", "forum_name": "Fotografie",
                                "category_name": "Fotogalerie", "url": self.base + "gallery/forumId-42/"}]
        self.pages = {
            (42, 1): [{"resultCode": 500}, self.page(201, range(1, 201))],
            (42, 2): [self.page(201, [])],
            (0, 1): [{"topics": []}, self.page(2, [1, 999])],
            (3, 1): [self.page(0, [])],
        }
        self.store.mark_task_done("huawei:de:forum:42:p=2", 0)
        self.collect()
        self.assertEqual(self.calls.count((42, 2)), 2)
        self.assertTrue(any("第 2 页失败" in msg for level, msg in self.warn))
        self.assertEqual(self.store.count_urls(), 201)
        rows = {r["url"]: r for r in self.store.fetch_all_rows()}
        shared = rows[self.base + "details/topicId-1/"]
        self.assertIn("adapter:huawei_forum_api", shared["sources"])
        self.assertIn("adapter:huawei_global_qt0_api", shared["sources"])
        self.assertEqual(rows[self.base + "details/topicId-999/"]["l1"], "Fotogalerie")
        self.assertEqual(shared["is_crawled"], 0)

        self.pages[42, 2] = [self.page(201, [201])]
        self.collect()
        self.collect()
        self.assertEqual(self.store.count_urls(), 202)
        self.assertEqual(self.calls.count((42, 2)), 3)

    def test_budget_resume_and_gallery_without_structure(self):
        self.pages = {(0, 1): [self.page(4, [1, 2, 3, 4])], (3, 1): [self.page(0, [])]}
        self.collect(limit=2)
        self.assertEqual(self.store.count_urls(), 2)
        self.assertNotIn((3, 1), self.calls)
        self.collect(limit=10)
        self.assertEqual(self.store.count_urls(), 4)

    def test_repair_only_api_only_successes_from_old_cache(self):
        for tid, status in [(1, 0), (2, 200)]:
            self.store.upsert_urls([{
                "url": self.base + f"details/topicId-{tid}/", "is_crawled": 1,
                "http_status": status, "source": "adapter:huawei_forum_api",
            }])
        self.store.prepare_supplement([self.base])
        flags = {r["http_status"]: r["is_crawled"] for r in self.store.fetch_all_rows()}
        self.assertEqual(flags, {0: 0, 200: 1})
