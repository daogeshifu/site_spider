<div align="center">

# Site Spider

**轻量、零强依赖的通用站点 URL 结构爬虫**

先探 Sitemap 与导航主结构，再沿分支并发抓取详情页；内置实时 Web 工作台、断点续传、增量缓存与单域名可视化报表导出。

![Python](https://img.shields.io/badge/Python-3.9%2B-2563EB?style=flat-square&logo=python&logoColor=white)
![Core](https://img.shields.io/badge/Core-Zero%20Dependencies-0D9488?style=flat-square)
![Interface](https://img.shields.io/badge/Interface-Web%20UI%20%2B%20CLI-4F46E5?style=flat-square)
![Version](https://img.shields.io/badge/Version-v1.0.0-334155?style=flat-square)

[核心能力](#核心能力) · [抓取策略](#抓取流程与策略) · [快速开始](#快速开始) · [使用指南](#使用指南) · [输出产物](#输出产物) · [项目结构](#项目结构)

</div>

---

## 核心能力

- **两阶段结构化爬取**：优先解析 `robots.txt` / Sitemap 与站内导航构建 `L1 → L2 → L3` 主结构树，再沿分支并发抓取分页与详情页，自动归纳泛化 URL 模板（如 `/blog/{year}/{slug}.html`）。
- **实时 Web 控制台**：基于 SSE 实时推送进度、目录结构树、URL 明细与运行日志，随时支持 **暂停抓取 / 断点续传 / 停止并导出**。
- **增量缓存与重抓**：从历史记录选择具体任务后，支持 **基于缓存补充抓取 (`supplement`)** 跳过已抓页并合并生成新汇总表，或 **清空重抓 (`clear`)**。
- **可视化多格式报表**：按抓取任务独立目录输出，内置含仪表盘与图表的 3-Sheet Excel、CSV、TXT、JSON 及 SQLite 持久化数据库。
- **零强依赖 & 可扩展**：Web 服务、爬虫引擎、解析器与存储完全基于 Python 3.9+ 标准库运行；内置站点适配器机制（如自动识别 `consumer.huawei.com/<site>/community/` 调用 SGW API 补全）。

---

## 抓取流程与策略

```mermaid
flowchart LR
    P0["Phase 0 · 入口探测与 Sitemap"] --> P1["Phase 1 · 导航主结构 L1-L3"]
    P1 --> P2["Phase 2 · 并发详情与模板归纳"]
    P2 --> OUT["SQLite 持久化 & 单域名报表导出"]
```

### 抓取范围 (`scope`)

| 模式 | 参数值 | 抓取边界 | 输出行为 |
| :--- | :--- | :--- | :--- |
| **根目录** | `root` | 当前主机根路径 `/` 起抓整站，不跨子域名 | 输出至独立任务目录 |
| **跨子域名** | `subdomain` | 覆盖同主域及全部二级/多级子域名（`*.example.com`） | 支持按子域名自动拆分独立文件夹 |
| **子目录** | `subpath` | 严格限定在入口或自定义路径前缀下（如 `/docs/`） | 仅保留该路径前缀内 URL 与结构 |

### 运行模式与缓存策略

- **抓取模式 (`--mode`)**：`two_phase`（先主结构再详细，默认）｜`structure_only`（仅抓主结构）｜`sitemap_only`（Sitemap + 主结构）
- **缓存策略 (`--cache-mode`)**：`supplement`（保留匹配任务的缓存、续跑队列、重扫新增并重建汇总表，工作台和 CLI 默认）｜`clear`（清空匹配任务的库与旧报表，从零重抓）｜`new`（新建独立任务）

---

## 快速开始

### 1. 安装可选依赖（Excel 导出与 JavaScript 渲染）

```bash
python3 -m pip install -r requirements.txt
```

> [!TIP]
> 核心爬虫、Web 工作台及 CSV / TXT / JSON 导出完全基于 **Python 3.9+ 标准库**，不安装任何第三方依赖也可直接启动。安装 `openpyxl` 后自动启用带图表的 Excel 导出。

### 2. 启动 Web 工作台

```bash
# 方式一：后台部署脚本启动（推荐，自动初始化 .env 并通过 /healthz 做健康检查）
./deploy.sh start

# 方式二：前台直接运行并自动打开浏览器
python3 run.py --open
```

> 兼容提示：旧版 `./desploy.sh` 命令仍保留并自动转发至 `./deploy.sh`。

启动后访问 **`http://127.0.0.1:8765/`** 即可在界面输入目标 URL、预览匹配规则与输出路径，并实时监控抓取过程。

---

## 使用指南

### 全站抓取的 JS 链接发现与详情页抽样

「高级设置」内置了以下核心控制项：

- **详情页数量（按 URL 模板抽样）**：在「先抓主结构，再抓详情 (`two_phase`)」模式下，默认对每种泛化 URL 模板（如 `/blog/{year}/{slug}.html`）最多抓取 `10` 条代表详情页（填 `0` 表示不限制）；切换为「仅抓主结构」或「Sitemap 与主结构入口」时自动置为 `0` 并置灰提示「不适用」。请求礼貌间隔默认固定为 `0.2s`（并自动支持 `Retry-After` 与 `Crawl-delay` 自适应退避，如需调整可通过 `.env` 的 `DEFAULT_DELAY` 或 CLI `--delay` 设置）。
- **发现 JS 异步链接与分类卡片（默认开启）**：爬虫先从 HTML 组件配置中提取分类卡片跳转地址，再按 **JS 渲染策略**（默认 `auto`：覆盖全部主结构页 + SPA/低静态链接动态页；也可切换为 `structure_only` 仅主结构或 `all` 全部含脚本页）复用单 Chromium 会话执行页面脚本并探测卡片导航。URL 明细来源列分别用 `component_link`、`rendered_link` 和 `card_navigation` 标记。

例如在入口填写 `https://consumer.huawei.com/de/offer/`，选择「子目录」后，路径前缀会自动填入 `/de/offer/`，也可以手动修改。在「缓存策略」中可选择「续抓」「清空重抓」或「新建任务」。CLI 可用 `--detail-per-pattern`、`--js-links` / `--no-js-links`、`--js-render-mode` 覆盖默认值。浏览器不可用时，爬虫仍会抓取 HTML 和组件配置中可识别的链接，运行概览会单独显示 JS 未完整渲染的页数。

### 单页爬虫模拟

顶部导航的 **爬虫模拟** 打开 `/crawler-test`。可按平台名、爬虫标识或用途筛选 18 个平台，也可从「抓取结果 → URL 明细」直接带入网页地址。选择抓取用途后，服务先检查目标路径的 robots.txt，再展示 HTTP 状态、正文、请求头、重定向和原始响应。请求使用当前服务的网络出口。

谷歌、百度和必应同时支持 **PC 桌面端**与 **MB 移动端**（可单端模拟或双端并行对比差异），并可对比执行 JavaScript 前后的正文字符、H1 数量和站内链接。安装上述依赖后，使用启动服务的同一 Python 环境安装 Chromium。

```bash
python3 -m playwright install chromium
```

原始 HTTP 抓取仅需 Python 标准库。渲染运行时不可用时，结果页会显示原因并保留原始抓取证据。

### 服务部署管理 (`deploy.sh`)

#### Docker 线上部署（推荐）

内置 [`Dockerfile`](Dockerfile) 与 [`docker-compose.yml`](docker-compose.yml)，以非特权用户 `spider` 运行，默认打包 `openpyxl` 与 Playwright Chromium Headless Shell，通过零 I/O 的 `/healthz` 接口做健康检查，自动挂载 `output/` 持久化抓取数据与 SQLite 缓存：

| 命令 | 说明 |
| :--- | :--- |
| `./deploy.sh docker start` | 构建镜像并后台启动容器（自动初始化 `.env` 与 `output/` 并执行 `/healthz` 健康检查） |
| `./deploy.sh docker restart` | 代码或 `.env` 更新后重建镜像并强制重启容器（利用层缓存，仅改业务代码秒级更新；加 `--no-build` 可跳过构建） |
| `./deploy.sh docker deploy [branch]` | 一键线上发布：拉取最新 Git 代码 → 重建镜像 → 重启容器（别名 `update`） |
| `./deploy.sh docker status` | 查看容器运行状态、端口映射、镜像信息与 HTTP 健康检查 |
| `./deploy.sh docker logs [n]` | 查看最近 `n` 行或实时跟踪容器日志 |
| `./deploy.sh docker stop` / `down` | 停止容器，或停止并移除容器与网络（保留宿主机 `output/` 数据） |
| `./deploy.sh docker build [--no-cache]` | 单独构建或无缓存重建镜像 |

> [!TIP]
> 如服务器内存较小或不需要 JS 渲染对比，可通过 `INSTALL_PLAYWRIGHT=false ./deploy.sh docker start` 构建轻量镜像；公网线上部署建议在 `.env` 中配置 `APP_AUTH_TOKEN` 启用访问鉴权（非本机监听时默认自动开启 SSRF 内网地址拦截）。

#### 宿主机直接进程部署

| 命令 | 说明 |
| :--- | :--- |
| `./deploy.sh start` | 后台启动服务（缺少 `.env` 时自动从 `.env.example` 生成） |
| `./deploy.sh status` | 查看进程 PID、运行时长与 `/healthz` 健康状态 |
| `./deploy.sh restart` / `stop` | 重启或优雅停止服务（自动保存活跃任务并释放浏览器） |
| `./deploy.sh pull [branch]` | 拉取最新 Git 代码 |
| `./deploy.sh deploy [branch]` | 一键发布：拉取代码 → 更新依赖（`INSTALL_DEPS=1`）→ 重启服务 |
| `./deploy.sh logs [n]` | 查看最近 `n` 行或实时跟踪服务日志 |

### 命令行模式 (`run.py crawl`)

适合定时任务、批处理与 CI 脚本：

```bash
# 子目录模式（默认基于缓存增量补充）
python3 run.py crawl https://docs.python.org/3/tutorial/ --scope subpath --max-pages 200

# 根目录整站抓取（清空历史缓存从零重抓）
python3 run.py crawl https://example.com/ --scope root --max-pages 500 --reset

# 跨子域名抓取（自动按单个子域名拆分导出）
python3 run.py crawl https://example.com/ --scope subdomain --workers 8 --max-pages 1000
```

<details>
<summary><strong>展开查看常用 CLI 参数与 .env 核心配置</strong></summary>

#### 常用 CLI 参数

| 参数 | 说明 |
| :--- | :--- |
| `--scope` | 抓取范围：`root` \| `subdomain` \| `subpath` |
| `--subpath` | `subpath` 模式下手动指定路径前缀 |
| `--mode` | 抓取模式：`two_phase` \| `structure_only` \| `sitemap_only` |
| `--structure-depth` / `--max-depth` | 阶段一主结构最大深度 / 阶段二全量最大深度 |
| `--max-pages` / `--detail-per-pattern` | 最大抓取页面数（`0` 不限）/ `two_phase` 模式每模板详情页抽样上限（默认 `10`，`0` 不限） |
| `--workers` / `--delay` | 并发线程数 / 请求礼貌延时（秒，默认 `0.2`） |
| `--js-links` / `--js-render-mode` | 启停 JS 发现 / 渲染策略 `auto` \| `structure_only` \| `all` \| `off` |
| `--cache-mode` / `--reset` | 缓存策略 `new` \| `supplement` \| `clear`（`--reset` 等同于 `clear`） |
| `--no-sitemap` / `--respect-robots` | 禁用 Sitemap 解析 / 严格遵守多主机 `robots.txt` 与 `Crawl-delay` |
| `--ignore-query` / `--no-adapters` | 忽略查询参数 / 禁用内置站点适配器 |
| `--output-dir` / `--proxy` / `--no-verify-ssl` | 覆盖输出目录 / HTTP(S) 代理 / 跳过 SSL 校验 |

#### `.env` 核心配置（完整字段见 [`.env.example`](.env.example)）

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `APP_HOST` / `APP_PORT` | `127.0.0.1` / `8765` | Web 服务监听地址与端口 |
| `APP_AUTH_TOKEN` | 空 | 可选访问令牌（非空时启用接口鉴权与登录验证） |
| `ALLOW_PRIVATE_NETWORK` | `auto` | 主爬虫内网防护（本机监听放行，`0.0.0.0` 默认拦截） |
| `OUTPUT_DIR` | `./output` | 抓取结果根目录 |
| `SPLIT_SUBDOMAIN_OUTPUT` | `true` | 跨子域名模式按单个域名拆分输出文件夹 |
| `EXPORT_XLSX` | `true` | 生成多 Sheet 图表 Excel（需安装 `openpyxl`） |
| `DEFAULT_SCOPE` / `DEFAULT_CRAWL_MODE` | `subpath` / `two_phase` | Web 界面与 CLI 的默认范围及模式 |
| `DEFAULT_DETAIL_PER_PATTERN` | `10` | `two_phase` 模式下每种 URL 模板默认抽样详情数 |
| `JS_RENDER_MODE` | `auto` | JS 渲染策略（`auto` \| `structure_only` \| `all` \| `off`） |
| `DEFAULT_WORKERS` / `DEFAULT_DELAY` | `6` / `0.2` | 默认并发数与礼貌请求间隔（秒） |
| `HTTP_PROXY` / `HTTPS_PROXY` | 空 | 可选 HTTP/HTTPS 代理地址 |

</details>

---

## 输出产物

子目录按域名与完整有效路径分开存放，如 `output/consumer.huawei.com-mx-community/`、`output/consumer.huawei.com-de-community/` 和 `output/consumer.huawei.com-de-offer/`。同一范围选择「新建任务」可创建带唯一后缀的新目录。首次「续抓」支持从旧域名库复制范围内的 URL 与队列；「清空重抓」只清理匹配的独立任务。历史记录中的旧域名归档仍可下载。跨子域名导出的分站报表保存在任务内的 `subdomains/<host>/`。旧版域名目录仍可从历史记录打开。

CLI 使用 `--cache-mode new` 新建任务，使用 `--cache-dir <任务目录名>` 指定补抓或重抓的任务。CLI 的增量或重抓模式省略目录时，子目录模式按协议、主机和有效路径前缀匹配，选取最近的匹配任务。

| 文件 | 格式 | 说明 |
| :--- | :--- | :--- |
| `<site>_summary.xlsx` | Excel | **3-Sheet 可视化报告**：`概览仪表盘`（KPI 卡片 + 环形图 / 水平堆积条形图 / 深度柱状图）、`栏目结构汇总`、`URL明细`（含状态标签与超链接） |
| `summary.csv` | CSV | UTF-8-SIG 全站概览 + 一/二/三级栏目汇总 + URL 明细 |
| `urls.csv` | CSV | 全量结构化 URL 明细表 |
| `urls.txt` | TXT | 去重后的纯文本 URL 列表 |
| `summary.json` | JSON | 结构化统计摘要 |
| `structure_tree.json` | JSON | 主结构目录树数据 |
| `site_urls.db` | SQLite | 持久化 URL 数据库与断点续传队列 |
| `crawl.log` | Log | 完整任务运行日志 |

---

## 项目结构

```text
site_spider/
├── run.py                      # 统一启动入口（Web 工作台 & CLI，支持优雅停机）
├── deploy.sh                   # 宿主机与 Docker 双模式部署脚本（desploy.sh 保留兼容转发）
├── Dockerfile                  # 生产镜像构建文件（非 root 用户 + /healthz 健康检查）
├── docker-compose.yml          # Docker Compose 服务编排、卷挂载与健康检查
├── pyproject.toml              # 项目元数据与 Ruff Lint 规范
├── .env.example                # 环境配置模板
├── requirements.txt            # 可选增强依赖（openpyxl、Playwright）
├── legacy/                     # 早期独立脚本归档目录
├── tests/                      # 单元、回归与端到端测试套件
│   ├── test_site_spider.py
│   ├── test_crawler_simulation.py
│   ├── test_link_discovery.py
│   ├── test_huawei_community.py
│   └── test_improvements.py
└── site_spider/                # 核心 Python 包
    ├── config.py               # .env 配置加载与 AppConfig
    ├── models.py               # 请求参数与实时状态快照模型
    ├── scope.py                # URL 规范化、范围判定、模板提取与动态段折叠
    ├── http_client.py          # Keep-Alive 弹性 HTTP 客户端（SSRF 防护 / 有界解压 / Retry-After）
    ├── parser.py               # HTML 导航与组件解析、RFC robots 与有界 Sitemap 解析
    ├── discovery.py / .js      # 隔离浏览器 JS 链接与分类卡片导航发现
    ├── storage.py              # 线程安全 SQLite（只读历史模式、批量写入、SQL 结构树聚合）
    ├── task_output.py          # 独立任务目录解析与历史缓存匹配
    ├── crawler.py              # 两阶段可暂停通用爬虫引擎（按模板详情抽样、分级 JS 渲染）
    ├── exporter.py             # 单域名流式报表与图表 Excel 导出器（防公式注入）
    ├── task_manager.py         # 任务调度、SSE 广播、历史目录管理与优雅停机
    ├── runtime/                # 共享安全网络、RFC 9309 robots 与可复用 Chromium 会话
    │   ├── network.py
    │   ├── robots.py
    │   └── renderer.py
    ├── adapters/               # 站点适配器抽象基类、注册表与内置实现
    │   ├── base.py
    │   └── huawei_community.py
    ├── simulation/             # 18 平台单页爬虫模拟与双端差异对比引擎
    │   ├── catalog.py
    │   └── runner.py
    └── web/                    # 多线程流式 HTTP / REST API / SSE / 可选鉴权服务
        ├── server.py
        ├── crawler_views.py
        ├── templates/
        └── static/
```

### 运行测试

```bash
python3 -m unittest discover -s tests -v
```
