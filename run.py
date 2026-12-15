#!/usr/bin/env python3
"""
Site Spider 启动入口：
  1) 默认启动 Web HTML 界面：
     python3 run.py
     python3 run.py --port 8765 --open

  2) 命令行直接抓取模式（适合脚本/定时任务）：
     python3 run.py crawl https://example.com/docs/ --scope subpath --max-pages 500
"""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import webbrowser
from pathlib import Path

from site_spider.config import load_config
from site_spider.crawler import SiteCrawler
from site_spider.models import CrawlRequest
from site_spider.web.server import create_server


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.env) if args.env else None)
    if args.host:
        cfg.app_host = args.host
    if args.port:
        cfg.app_port = args.port

    server = create_server(cfg)
    url = f"http://{cfg.app_host}:{cfg.app_port}/"
    print("=" * 60)
    print("  Site Spider · 通用站点 URL 结构爬虫 Web 服务已启动")
    print("=" * 60)
    print(f"  访问地址  : {url}")
    print(f"  API 文档  : {url}api-doc")
    print(f"  健康检查  : {url}healthz")
    print(f"  配置文件  : {cfg.env_file}")
    print(f"  输出目录  : {cfg.output_dir}/<任务目录>/")
    print(f"  访问鉴权  : {'已启用 (APP_AUTH_TOKEN)' if cfg.app_auth_token else '未启用（本地模式）'}")
    print(f"  内网防护  : {'允许访问内网' if cfg.effective_allow_private_network else '已拦截内网/私网地址'}")
    print("  按 Ctrl+C 停止服务")
    print("=" * 60, flush=True)

    if args.open or cfg.auto_open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    def _handle_sigterm(signum: int, _frame: object) -> None:
        print(f"\n收到信号 {signum}，正在优雅关闭服务并保存活跃任务...", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭服务并保存活跃任务...", flush=True)
    finally:
        server.server_close()
        server.manager.shutdown(timeout=10.0)
    return 0


def _cmd_crawl(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.env) if args.env else None)
    if args.output_dir:
        cfg.output_dir = Path(args.output_dir).resolve()
    if args.no_verify_ssl:
        cfg.verify_ssl = False
    if args.proxy:
        cfg.http_proxy = args.proxy
        cfg.https_proxy = args.proxy

    crawl_mode = args.mode or cfg.default_crawl_mode
    if crawl_mode == "two_phase":
        detail_per_pattern = (
            args.detail_per_pattern
            if args.detail_per_pattern is not None
            else cfg.default_detail_per_pattern
        )
    else:
        detail_per_pattern = 0

    req = CrawlRequest(
        url=args.url,
        scope=args.scope or cfg.default_scope,
        custom_subpath=args.subpath or "",
        crawl_mode=crawl_mode,
        structure_max_depth=args.structure_depth if args.structure_depth is not None else cfg.structure_max_depth,
        max_depth=args.max_depth if args.max_depth is not None else cfg.default_max_depth,
        max_pages=cfg.default_max_pages if args.max_pages is None else max(0, args.max_pages),
        detail_per_pattern=max(0, detail_per_pattern),
        max_sitemaps=cfg.default_max_sitemaps if args.max_sitemaps is None else max(0, args.max_sitemaps),
        max_adapter_urls=cfg.default_max_adapter_urls if args.max_adapter_urls is None else max(0, args.max_adapter_urls),
        workers=args.workers if args.workers is not None else cfg.default_workers,
        delay=args.delay if args.delay is not None else cfg.default_delay,
        timeout=args.timeout if args.timeout is not None else cfg.default_timeout,
        retries=args.retries if args.retries is not None else cfg.default_retries,
        use_sitemap=not args.no_sitemap if args.no_sitemap else cfg.use_sitemap,
        respect_robots=cfg.respect_robots if args.respect_robots is None else args.respect_robots,
        discover_js_links=cfg.discover_js_links if args.js_links is None else args.js_links,
        js_render_mode=args.js_render_mode or cfg.js_render_mode,
        ignore_query_params=args.ignore_query or cfg.ignore_query_params,
        enable_site_adapters=not args.no_adapters if args.no_adapters else cfg.enable_site_adapters,
        split_subdomain_output=cfg.split_subdomain_output,
        export_xlsx=(not args.no_xlsx) and cfg.export_xlsx,
        cache_mode="clear" if args.reset else args.cache_mode,
        cache_dir=args.cache_dir,
        reset_progress=args.reset or (args.cache_mode == "clear"),
    )

    def _on_event(ev_type: str, data: dict) -> None:
        if ev_type == "log":
            print(f"[{data['timestamp']}] [{data['level']}] {data['message']}", flush=True)

    crawler = SiteCrawler(task_id="cli", req=req, app_config=cfg, on_event=_on_event)
    # Leave SQLite transactions and worker joins uninterrupted until final export.
    interrupt = False

    def request_stop(_signum: int, _frame: object) -> None:
        nonlocal interrupt
        interrupt = True

    handlers = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, request_stop)
    try:
        crawler.start()
        while not crawler.wait_finished(timeout=0.2):
            if interrupt:
                interrupt = False
                crawler.stop()
        snap = crawler.snapshot()
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        crawler.close()

    print("\n=== 抓取结果汇总 ===")
    print(f"  输出目录   : {snap.output_dir}")
    print(f"  总 URL 数  : {snap.discovered_urls} (主结构 {snap.structure_urls} / 详细 {snap.detail_urls})")
    print(f"  本轮访问   : {snap.requested_this_run} 页，结束原因 {snap.finish_reason}")
    print(f"  请求覆盖率 : {snap.coverage_pct:.2f}%（已请求 {snap.requested_urls} 条，含失败）")
    print(f"  累计成功   : {snap.crawled_pages} (HTML {snap.html_pages}，失败 {snap.failed_pages})")
    print(f"  未访问原因 : 未入队 {snap.unqueued_urls}，策略跳过 {snap.skipped_robots}，待抓 {snap.pending_structure + snap.pending_detail}")
    print(f"  页面证据   : 重定向 {snap.redirect_urls}，JS 未完成 {snap.js_incomplete_pages}")
    if snap.detail_per_pattern > 0:
        print(f"  详情抽样   : 每模板上限 {snap.detail_per_pattern} 条 (跳过 {snap.skipped_by_pattern_limit} 条)")
    print(f"  栏目层级   : L1={snap.l1_count}, L2={snap.l2_count}, L3={snap.l3_count}")
    print(f"  总耗时     : {snap.elapsed_seconds}s")
    if snap.error_message:
        print(snap.error_message, file=sys.stderr)
    return 1 if snap.status == "error" else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Site Spider - 通用站点 URL 结构爬虫（Web HTML 界面 + CLI）"
    )
    parser.add_argument("--env", default=None, help="指定 .env 配置文件路径（默认读取项目根目录 .env）")
    parser.add_argument("--host", default=None, help="Web 服务监听地址（覆盖 .env 中的 APP_HOST）")
    parser.add_argument("--port", type=int, default=None, help="Web 服务端口（覆盖 .env 中的 APP_PORT）")
    parser.add_argument("--open", action="store_true", help="启动 Web 服务后自动打开浏览器")

    subparsers = parser.add_subparsers(dest="command")

    p_crawl = subparsers.add_parser("crawl", help="通过命令行直接执行一次站点抓取")
    p_crawl.add_argument("url", help="目标站点 URL")
    p_crawl.add_argument(
        "--scope",
        choices=["root", "subdomain", "subpath"],
        default=None,
        help="抓取范围: root(根目录) | subdomain(二级域名) | subpath(子目录)",
    )
    p_crawl.add_argument("--subpath", default="", help="subpath 模式下手动指定子目录前缀")
    p_crawl.add_argument(
        "--mode",
        choices=["two_phase", "structure_only", "sitemap_only"],
        default=None,
        help="抓取模式: two_phase(先主结构再详细) | structure_only | sitemap_only",
    )
    p_crawl.add_argument("--structure-depth", type=int, default=None, help="阶段一主结构最大深度")
    p_crawl.add_argument("--max-depth", type=int, default=None, help="阶段二最大抓取深度")
    p_crawl.add_argument("--max-pages", type=int, default=None, help="最大抓取页面数 (0=不限)")
    p_crawl.add_argument(
        "--detail-per-pattern",
        type=int,
        default=None,
        help="two_phase 模式下每种泛化 URL 模板最多抓取的详情页数 (默认 10, 0=不限)",
    )
    p_crawl.add_argument("--max-sitemaps", type=int, default=None, help="每次扫描的 Sitemap 数量上限（默认 80，0 不限）")
    p_crawl.add_argument("--max-adapter-urls", type=int, default=None, help="接口累计发现的不同详情 URL 上限（默认 0 不限）")
    p_crawl.add_argument("--workers", type=int, default=None, help="并发线程数")
    p_crawl.add_argument("--delay", type=float, default=None, help="请求延时（秒）")
    p_crawl.add_argument("--timeout", type=int, default=None, help="请求超时（秒）")
    p_crawl.add_argument("--retries", type=int, default=None, help="失败重试次数")
    p_crawl.add_argument("--no-sitemap", action="store_true", help="禁用自动 Sitemap 解析")
    p_crawl.add_argument(
        "--js-links",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="渲染 JavaScript 并发现异步链接和分类卡片的跳转地址",
    )
    p_crawl.add_argument(
        "--js-render-mode",
        choices=["auto", "structure_only", "all", "off"],
        default=None,
        help="JS 渲染触发策略: auto(主结构、列表和动态页) | structure_only(仅主结构) | all(全部含脚本页) | off",
    )
    p_crawl.add_argument("--respect-robots", action=argparse.BooleanOptionalAction, default=None, help="严格遵守 robots.txt")
    p_crawl.add_argument("--ignore-query", action="store_true", help="忽略 URL 查询参数")
    p_crawl.add_argument("--no-adapters", action="store_true", help="禁用内置站点适配器")
    p_crawl.add_argument("--no-xlsx", action="store_true", help="跳过 Excel 报表生成")
    p_crawl.add_argument("--output-dir", default=None, help="覆盖输出根目录")
    p_crawl.add_argument("--proxy", default=None, help="覆盖 HTTP/HTTPS 代理地址")
    p_crawl.add_argument("--no-verify-ssl", action="store_true", help="跳过 SSL 证书校验")
    p_crawl.add_argument(
        "--cache-mode",
        choices=["new", "supplement", "clear"],
        default="supplement",
        help="缓存策略: new(独立任务) | supplement(补抓最近的匹配任务，默认) | clear(清空匹配任务后重抓)",
    )
    p_crawl.add_argument("--cache-dir", default="", help="指定要补抓或重抓的历史任务目录名")
    p_crawl.add_argument("--reset", action="store_true", help="等同于 --cache-mode clear，清空匹配任务的缓存后重抓")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "crawl":
        return _cmd_crawl(args)
    return _cmd_serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
