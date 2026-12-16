"""Optional browser review. Run `python -m tests.workspace_review` with Playwright Chromium installed."""

import json
import tempfile
import threading
from contextlib import closing
from pathlib import Path

from playwright.sync_api import Page, expect, sync_playwright

from site_spider.config import AppConfig
from site_spider.storage import SiteUrlStore
from site_spider.web.server import create_server


def seed_history(root: Path) -> None:
    """Only write to the review server's temporary output directory."""
    folder = root / "example.com-docs"
    folder.mkdir()
    entry = "https://example.com/docs/"
    summary = {
        "entry_url": entry,
        "scope": "subpath",
        "exported_at": "2026-12-16T00:00:00Z",
        "total_unique_urls": 3,
        "export_reason": "completed",
        "finish_reason": "exhausted",
    }
    (folder / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    with closing(SiteUrlStore(folder / "site_urls.db")) as store:
        store.upsert_urls([
            {
                "url": entry + path,
                "host": "example.com",
                "path": "/docs/" + path,
                "l1": "docs",
                "l2": path.split("/")[0],
                "source": "sitemap",
                "title": title,
                "phase": "structure" if not path else "detail",
                "page_type": "section" if not path else "detail",
                "is_crawled": 1 if code == 200 else -1,
                "http_status": code,
            }
            for path, title, code in [
                ("", "文档", 200),
                ("guide/" + "a" * 90, "快速入门", 200),
                ("reference/archive", "已下线页面", 404),
            ]
        ])


def review(page: Page, url: str, images: Path, width: int) -> None:
    def capture(name: str, *, full: bool = True) -> None:
        page.screenshot(path=images / f"{width}-{name}.png", full_page=full, animations="disabled")
        if page.locator("html").evaluate("el => el.scrollWidth > el.clientWidth"):
            raise AssertionError(f"{width}/{name} 页面超出视口")
        for link in page.locator(".top-navigation a").all():
            expect(link).to_be_in_viewport(ratio=0.99)

    page.goto(url)
    expect(page.locator("#btnStart")).to_be_enabled()
    expect(page.locator("#recentTasks button")).to_have_count(1)
    capture("home")
    page.locator("#btnStart").click()
    expect(page.locator("#targetUrlError")).to_be_visible()
    capture("validation")
    page.locator("#targetUrl").fill("https://example.com/docs/")
    expect(page.locator("#urlMetaStrip")).to_be_visible()
    page.locator("#advancedSettings summary").click()
    capture("settings")
    page.locator("#advancedSettings summary").click()
    page.locator("#recentTasks button").click()
    expect(page.locator(".tree-row")).to_have_count(1)
    capture("report")
    page.locator("#view-urls").click()
    expect(page.locator(".url-cell-link")).to_have_count(3)
    capture("urls")
    page.locator("#filterSearch").fill("no-such-url")
    expect(page.locator("#urlsTableBody .empty-cell")).to_be_visible()
    expect(page.locator("#urlsTableBody")).not_to_have_attribute("aria-busy", "true")
    capture("empty")
    page.locator("#btnHistoryDelete").click()
    expect(page.locator("#confirmCancel")).to_be_focused()
    capture("dialog", full=False)
    page.keyboard.press("Escape")
    expect(page.locator("#confirmDialog")).not_to_be_visible()
    expect(page.locator("#historyActionBar")).to_be_visible()


def main() -> None:
    images = Path("output/.workspace-review")
    images.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        seed_history(Path(tmp))
        cfg = AppConfig(app_host="127.0.0.1", app_port=0, output_dir=Path(tmp))
        with create_server(cfg) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch()
                    for width, height in [(1440, 900), (820, 1000), (390, 844), (320, 640)]:
                        page = browser.new_page(viewport={"width": width, "height": height}, locale="zh-CN")
                        review(page, f"http://127.0.0.1:{server.server_port}/", images, width)
                        page.close()
                    browser.close()
            finally:
                server.shutdown()
                thread.join()
                server.manager.shutdown(timeout=2)
    print(images.resolve())


if __name__ == "__main__":
    main()
