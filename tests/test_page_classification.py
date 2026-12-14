"""Offline regression tests for pagination, static evidence and URL identity."""

import hashlib
import json
import unittest

from site_spider.parser import MAX_HREFLANG, MAX_ROBOTS_DIRECTIVES, MAX_SCHEMA_CHARS, MAX_SCHEMA_TYPES, parse_html_page
from site_spider.scope import (
    ScopePolicy,
    classify_url,
    is_pagination_url,
    normalize_entry_url,
    normalize_url,
)

BASE = "https://store.test/de/"


class TestPageClassification(unittest.TestCase):
    def test_pagination_precedes_detail_hints_and_navigation(self):
        policy = ScopePolicy.from_url(BASE)
        for path in (
            "products/?page=11", "articles/?PAGE_INDEX=12", "category/?p=3",
            "posts/?pageNumber=11", "products/?from=25", "list/?offset=50",
            "posts/?cursor=abc", "products/?page%5Bnumber%5D=4",
            "products/page/12/", "posts/page-2.html", "catalog/PAGE_11", "blog/page2/",
        ):
            with self.subTest(path=path):
                url = BASE + path
                self.assertTrue(is_pagination_url(url))
                info = classify_url(url, policy, depth=1, in_nav=True)
                self.assertEqual(info["page_type"], "list")
                self.assertTrue(info["is_pagination"])
                self.assertFalse(info["is_structure"])
        for path in ("p/123/", "news/page-builder/", "products/item-11/?from=homepage", "index/?pageSize=12"):
            with self.subTest(path=path):
                self.assertFalse(is_pagination_url(BASE + path))

    def test_depth_controls_phase_but_preserves_semantics(self):
        policy = ScopePolicy.from_url(BASE)
        for path, kind in (("support/", "static"), ("catalog/", "list"), ("phones/", "section")):
            with self.subTest(path=path):
                self.assertTrue(classify_url(BASE + path, policy, depth=1, structure_max_depth=1)["is_structure"])
                deep = classify_url(BASE + path, policy, depth=3, in_nav=True, structure_max_depth=1)
                self.assertFalse(deep["is_structure"])
                self.assertEqual(deep["page_type"], kind)

    def test_dynamic_directory_names_and_category_ids_do_not_trigger_detail_sampling(self):
        policy = ScopePolicy.from_url(BASE + "2026/")
        for path in ("category/456/", "collections/best-outdoor-sports-gear/", "list/forumId-42/"):
            with self.subTest(path=path):
                row = classify_url(policy.entry_url + path, policy, depth=1)
                self.assertEqual(row["page_type"], "list")
                self.assertTrue(row["is_structure"])
        self.assertEqual(classify_url(policy.entry_url + "store/", policy)["page_type"], "section")
        self.assertEqual(classify_url(policy.entry_url + "products/123/", policy)["page_type"], "detail")

    def test_seeds_match_discoveries_and_keep_meaningful_query(self):
        raw = "STORE.TEST:443/de//sale/%2e%2e/phones/?ref=x&from=25&utm_medium=blog#top"
        filters = ("utm_medium",)
        key = "https://store.test/de/phones/?from=25&ref=x"
        policy = ScopePolicy.from_url(raw, strip_query_params=filters)
        self.assertEqual(policy.seed_urls, [key])
        self.assertEqual(normalize_url("https://" + raw, strip_query_params=filters), key)
        self.assertEqual(normalize_entry_url(raw, ignore_query=True), "https://store.test/de/phones/")
        self.assertIn("utm_medium=blog", normalize_entry_url(raw))
        self.assertNotEqual(normalize_url(BASE + "?from=0"), normalize_url(BASE + "?from=25"))
        self.assertNotEqual(normalize_url(BASE + "?k=z&k=a"), normalize_url(BASE + "?k=a&k=z"))
        self.assertFalse(policy.allows(normalize_url(key.split("?")[0] + "%2E%2E/other/")))
        translated = ScopePolicy.from_url(BASE, custom_subpath="/中文/")
        self.assertEqual(translated.seed_urls, ["https://store.test/%E4%B8%AD%E6%96%87/"])
        self.assertEqual(ScopePolicy.from_url("https://[::1]/").registrable_domain, "::1")

    def test_static_pagination_metadata_without_javascript(self):
        html = """
        <link rel="canonical" href="/de/">
        <link rel="NEXT" href="?page=4">
        <link rel="prev" href="/de/earlier/">
        <div data-next-url="/de/more/" data-prev-url="?cursor=old"></div>
        <link rel="alternate" href="/other/">
        <a href="/de/newer/" rel="nofollow NeXt">More</a>
        <a href="/de/latest/" rel="preview">Latest</a>
        """
        page = parse_html_page(html, BASE)
        self.assertEqual(page.canonical_url, BASE)
        self.assertEqual([x.href for x in page.links], [
            "?page=4", "/de/earlier/", "/de/more/", "?cursor=old", "/de/newer/", "/de/latest/",
        ])
        self.assertTrue(all(x.source == "pagination" for x in page.links[:-1]))
        self.assertEqual((page.links[-2].anchor_text, page.links[-1].source), ("More", ""))

    def test_components_exclude_action_names_hosts_and_placeholders(self):
        html = """
        <div data-link="OfferSubscribe" data-url="store.test"
             data-href="www.store.test/de/sale/" data-next-url="?cursor=undefined"></div>
        <div data-link="/offer/share?inviteId=undefined" data-url="/de/{id}/"
             data-href="/de/%7Bslug%7D/" data-link-url="javascript:open('/foo')"></div>
        <div data-value='{"items":[{"linkUrl":"consumer.huawei.com"},{"jumpUrl":"/de/offer/"}]}'></div>
        <div data-link="index.html" data-url="sale/" data-target-url="//store.test/de/new/"></div>
        <a href="store.test">genuine relative link</a>
        """
        page = parse_html_page(html, BASE, discover_components=True)
        self.assertEqual(
            {item.href for item in page.links if item.source == "component_link"},
            {"/de/offer/", "index.html", "sale/", "//store.test/de/new/"},
        )
        self.assertEqual([item.href for item in page.links if not item.source], ["store.test"])
        self.assertFalse(any(item.source == "pagination" for item in page.links))

    def test_hash_ignores_chrome_scripts_and_hidden_text(self):
        content = "这一段是商品的公开介绍，包含型号和适用范围。" * 5
        page = parse_html_page(
            f"""<head><title>ignored</title></head><nav>nav</nav>
            <div class="footer-links">help</div>
            <div aria-hidden="true">hidden</div><div hidden>hidden</div>
            <div style="display: none">hidden</div>
            <main><p>{content}</p><span>More   details</span></main>
            <script>analytics()</script><footer>footer</footer>""",
            BASE,
        )
        expected = hashlib.sha256((content + " More details").encode()).hexdigest()
        self.assertEqual(page.content_hash, expected)
        self.assertEqual(parse_html_page(f"<p>{content} More\n details</p>", BASE).content_hash, expected)
        self.assertNotEqual(parse_html_page(f"<p>{content} Other details</p>", BASE).content_hash, expected)
        self.assertEqual(parse_html_page(f"<nav>{content}</nav>Loading...", BASE).content_hash, "")

    def test_schema_hints_preserve_list_priority_and_tolerate_invalid_json(self):
        def parse(raw):
            return parse_html_page(f'<script type="application/ld+json">{raw}</script>', BASE)

        self.assertEqual(parse('{"@type":"Product"}').page_type_hint, "detail")
        graph = '{"@graph":[{"@type":"WebPage","mainEntity":{"@type":"https://schema.org/Article"}}]}'
        self.assertEqual(parse(graph).page_type_hint, "detail")
        page = parse('[{"@type":"ItemList"},{"@type":["Product","Thing"]}]')
        self.assertEqual(page.page_type_hint, "list")
        self.assertFalse(page.has_javascript)
        self.assertEqual(parse('{"@type":"WebPage","related":{"@type":"Product"}}').page_type_hint, "")
        self.assertEqual(parse("{broken").page_type_hint, "")

    def test_static_seo_evidence_dedupes_aliases_without_queuing_other_locales(self):
        html = """
        <head><meta name="robots" content="noindex, follow">
        <meta name=" ROBOTS " content="NOINDEX, max-snippet:50">
        <meta name="googlebot" content="nofollow">
        <link rel="ALTERNATE" hreflang="de-DE" href="watch/">
        <link rel="alternate" hreflang="DE-de" href="https://store.test/offers/watch/">
        <link rel="alternate" hreflang="x-default" href="//global.test/watch/">
        <link rel="alternate" hreflang="fr" href="https://[bad">
        <link rel="alternate" hreflang="es" href="javascript:void(0)">
        <link rel="alternate" href="/languages/">
        <base href="/offers/">
        <script type="application/ld+json">{broken</script>
        <script type="APPLICATION/LD+JSON; charset=utf-8">
          {"@context":{"prop":{"@type":"ContextDefinition"}}, "@graph":[
            {"@type":"https://schema.org/Product","offers":{"@type":"Offer"}},
            {"@type":["Product","Thing"]}]}
        </script>
        <script type="application/ld+json">{"@type":"schema:BreadcrumbList"}</script></head>
        """
        page = parse_html_page(html, BASE)
        self.assertEqual(page.meta_robots, "noindex, follow, max-snippet:50")
        self.assertEqual(page.hreflang, [
            {"lang": "de-DE", "href": "https://store.test/offers/watch/"},
            {"lang": "x-default", "href": "https://global.test/watch/"},
        ])
        self.assertFalse(page.links)
        self.assertEqual(page.schema_types, ["Product", "Offer", "Thing", "BreadcrumbList"])
        self.assertEqual(page.page_type_hint, "detail")

    def test_seo_evidence_is_bounded_and_bad_json_does_not_discard_page_content(self):
        markup = "".join(f'<link rel="alternate" hreflang="en" href="/{i}/">' for i in range(MAX_HREFLANG + 5))
        markup += "".join(f'<meta name="robots" content="flag{i}">' for i in range(MAX_ROBOTS_DIRECTIVES + 5))
        oversized = json.dumps({"@type": "Product", "data": "a" * MAX_SCHEMA_CHARS})
        markup += f'<script type="application/ld+json">{oversized}</script>'
        types = json.dumps({"@type": [f"Type{i}" for i in range(MAX_SCHEMA_TYPES + 5)]})
        markup += f'<script type="application/ld+json">{types}</script><h1>Still here</h1>'
        page = parse_html_page(markup, BASE)
        self.assertEqual(len(page.hreflang), MAX_HREFLANG)
        self.assertEqual(len(page.meta_robots.split(", ")), MAX_ROBOTS_DIRECTIVES)
        self.assertEqual(len(page.schema_types), MAX_SCHEMA_TYPES)
        self.assertNotIn("Product", page.schema_types)
        self.assertEqual(page.page_type_hint, "")
        self.assertEqual(page.h1, "Still here")
        blank = parse_html_page("", BASE)
        self.assertEqual((blank.meta_robots, blank.hreflang, blank.schema_types), ("", [], []))

    def test_invalid_base_does_not_drop_other_discoveries(self):
        page = parse_html_page(
            '<base href="https://[bad"><link rel="canonical" href="https://[bad"><a href="sale/">Sale</a>', BASE
        )
        self.assertEqual(page.base_href, BASE)
        self.assertEqual(page.canonical_url, "")
        self.assertEqual([item.href for item in page.links], ["sale/"])


if __name__ == "__main__":
    unittest.main()
