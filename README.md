# Site Spider · 通用站点 URL 结构爬虫

基于原有华为消费者社区专项爬虫脚本（`fetch_huawei_community_urls.py` & `generate_site_summary.py`）抽象升级而成的**通用站点 URL 结构爬虫项目**。

支持在 Web HTML 界面输入任意站点 URL，先自动探测 Sitemap 与**站点主结构（导航、一级/二级/三级目录）**，再顺着主结构递归抓取所有**详细 URL**；底部通过 SSE 实时刷新进度、结构树、URL 明细与运行日志；支持**中途暂停 / 断点继续 / 停止并导出**；所有结果统一输出至**单域名对应的独立文件夹**。

---

## 核心特性

1. **两阶段爬取架构**：
   - **阶段 0（入口探测 & Sitemap）**：自动识别跳转主机、读取 `robots.txt` 与递归解析 XML / `.xml.gz` Sitemap。
   - **阶段 1（先爬主结构）**：优先提取 `<nav>` / `<header>` / 栏目导航与浅层目录页，实时构建 `一级栏目 → 二级栏目 → 三级栏目` 主结构树。
   - **阶段 2（再爬详细 URL）**：顺着主结构各分支并发抓取列表分页与内容详情 URL，自动提取泛化 URL 结构模板（如 `/details/topicId-{id}/`、`/blog/{year}/{slug}.html`）。
   - **内置站点适配器扩展**：自动识别 `consumer.huawei.com/<site>/community/`，无缝复用原脚本的 SGW API 能力，其余站点全部走通用引擎。
2. **三种抓取范围可选**（输入 URL 后界面实时预览匹配规则与输出路径）：
   - **根目录模式 (`root`)**：从当前主机根路径 `/` 起爬整站，不跨其他子域名。
   - **二级域名模式 (`subdomain`)**：自动覆盖同主域及其所有二级/多级子域名（`*.example.com`），并支持按单个子域名自动拆分输出文件夹。
   - **子目录模式 (`subpath`)**：严格限制在当前（或自定义）子目录路径前缀下（如 `/de/community/`）。
3. **中途暂停 / 恢复 / 断点续传**：
   - 抓取中可随时点击 **「暂停抓取」**，在途请求安全落盘并立即导出当前阶段快照报表；
   - 点击 **「继续抓取」** 从 SQLite 持久化队列无缝续跑；
   - 点击 **「停止并导出」** 立即结束并输出全量报表。
4. **已爬取站点缓存策略选择**：
   - 输入任意已爬取过的域名时自动检测历史缓存并展示缓存数量，可选择：
     - **基于缓存补充抓取并生成新汇总表格 (`supplement`)**：保留历史缓存 URL，跳过已抓详情页，自动续跑队列、重试失败页、重扫入口与 Sitemap 发现新增链接，并合并生成全新的 `<域名/url>_summary.xlsx`；
     - **清除缓存重新抓取 (`clear`)**：彻底清空该域名历史数据库与旧报表，从零完整重爬。
   - 在历史域名查看界面也支持一键「基于缓存补充抓取」「清除缓存重新抓取」或「重新生成带图表 Excel」。
5. **单域名文件夹独立导出（带图表美化 Excel）**：
   - 自动输出到 `output/<domain>/`（如 `output/consumer.huawei.com/`）：
     - `<域名/url>_summary.xlsx`：三 Sheet 视觉优化 Excel 报告（`概览仪表盘` 含 5 项 KPI 卡片 + 环形图/水平堆积条形图/垂直柱状图、`栏目结构汇总`、`URL明细` 含状态标签与超链接）
     - `summary.csv`：全站概览 + 一/二/三级栏目汇总 + URL 明细（UTF-8-SIG）
     - `urls.csv`：全量结构化 URL 明细
     - `urls.txt`：去重纯文本 URL 列表
     - `summary.json` & `structure_tree.json`：统计与树形结构 JSON
     - `site_urls.db`：SQLite 数据库（支持断点续传与补充抓取）
     - `crawl.log`：完整运行日志
6. **零强依赖启动**：核心 Web 服务、爬虫、HTML/XML 解析、SQLite 存储与 `.env` 加载均基于 Python 3.9+ 标准库实现；安装 `openpyxl` 后自动启用带图表的 `<域名/url>_summary.xlsx` 导出。

---

## Python 目录结构

```text
site_spider/
├── .env                          # 实际生效环境配置（开箱即用）
├── .env.example                  # 环境配置模板与字段说明
├── requirements.txt              # 可选增强依赖（openpyxl）
├── run.py                        # 统一启动入口（默认启动 Web 界面，也支持 CLI）
├── output/                       # 抓取输出根目录（自动按单域名建文件夹）
│   └── <domain>/                 # 如 output/example.com/
│       ├── site_urls.db          # SQLite 数据库与断点队列
│       ├── summary.xlsx          # 多 Sheet Excel 汇总与明细
│       ├── summary.csv           # 汇总 + 明细 CSV
│       ├── urls.csv              # URL 明细 CSV
│       ├── urls.txt              # 纯文本去重 URL
│       ├── summary.json          # 汇总统计 JSON
│       ├── structure_tree.json   # 主结构目录树 JSON
│       └── crawl.log             # 运行日志
└── site_spider/                  # 核心 Python 包
    ├── __init__.py
    ├── config.py                 # .env 配置文件加载与 AppConfig
    ├── models.py                 # 请求参数、日志与实时状态快照模型
    ├── scope.py                  # URL 规范化、根目录/二级域名/子目录范围判定、层级与模板提取
    ├── http_client.py            # 弹性 HTTP 客户端（重试、退避、gzip、代理、可中断暂停休眠）
    ├── parser.py                 # HTML 导航/链接提取、robots.txt 与递归 Sitemap 解析
    ├── storage.py                # 线程安全 SQLite 存储、持久化队列与实时结构树查询
    ├── crawler.py                # 两阶段可暂停通用爬虫核心引擎
    ├── exporter.py               # 单域名文件夹多格式报告导出器
    ├── task_manager.py           # 任务调度、SSE 实时广播与历史单域名目录管理
    ├── adapters/                 # 站点特化适配器插件目录
    │   ├── __init__.py
    │   └── huawei_community.py   # 华为消费者社区 SGW API 适配器
    └── web/                      # Web 服务与入口 HTML 界面
        ├── __init__.py
        ├── server.py             # 多线程 HTTP / REST API / SSE 实时推送服务
        ├── templates/
        │   └── index.html        # 入口 HTML 界面
        └── static/
            ├── style.css         # 界面样式
            └── app.js            # 前端实时刷新、暂停控制、结构树与筛选逻辑
```

---

## 快速启动

### 1. 配置 `.env`（可选）

可复制 `.env.example` 为 `.env` 按需修改端口、默认范围、并发线程数、代理、输出目录等配置（直接运行 `./desploy.sh start` 时若不存在 `.env` 会自动从 `.env.example` 生成）。

### 2. 安装可选依赖（用于导出 `.xlsx`）

```bash
python3 -m pip install -r requirements.txt
```

> 若暂不安装，核心 Web 界面、爬虫与 `summary.csv / urls.csv / urls.txt / summary.json` 导出仍可零依赖直接运行。

### 3. 启动 Web HTML 界面

方式一：使用部署管理脚本 `desploy.sh`（推荐，支持后台运行、拉取代码与一键重启）：

```bash
./desploy.sh start             # 后台启动（自动检测 .env 并进行 HTTP 健康检查）
./desploy.sh status            # 查看 PID、运行时长与健康状态
./desploy.sh restart           # 重启服务
./desploy.sh stop              # 优雅停止服务
./desploy.sh pull [branch]     # 拉取最新 Git 代码
./desploy.sh deploy [branch]   # 一键发布：拉取代码 -> 更新依赖 -> 重启服务
./desploy.sh logs [n]          # 查看/实时跟踪服务日志
```

方式二：前台直接启动：

```bash
python3 run.py
# 启动后访问 http://127.0.0.1:8765/
# 或自动打开浏览器：
python3 run.py --open
```

### 4. 命令行模式（可选）

```bash
# 子目录模式抓取
python3 run.py crawl https://docs.python.org/3/tutorial/ --scope subpath --max-pages 200

# 根目录模式抓取
python3 run.py crawl https://example.com/blog/ --scope root --max-pages 500

# 二级域名模式抓取（自动按单域名拆分导出）
python3 run.py crawl https://example.com/ --scope subdomain --max-pages 1000
```
