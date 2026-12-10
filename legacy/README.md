# Legacy Scripts Archive

此目录归档了项目演进早期的独立脚本，核心功能均已重构并整合至 `site_spider/` 主包：

- `fetch_huawei_community_urls.py` → 已迁移为 [`site_spider/adapters/huawei_community.py`](../site_spider/adapters/huawei_community.py)（通过 `BaseSiteAdapter` 注册表自动生效）。
- `generate_site_summary.py` → 已重构为通用多格式图表导出器 [`site_spider/exporter.py`](../site_spider/exporter.py)。

日常抓取与报表导出请统一使用项目根目录的 `run.py`（Web 工作台或 `python3 run.py crawl ...`）。
