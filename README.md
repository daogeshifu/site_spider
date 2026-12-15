<div align="center">

# Site Spider

**轻量、零强依赖的通用站点 URL 结构爬虫**

先检查访问规则和入口页，再从 Sitemap、站内导航、JS 页面与站点接口发现 URL。支持分阶段抓取、断点续传和按任务导出报告。

![Python](https://img.shields.io/badge/Python-3.10%2B-2563EB?style=flat-square&logo=python&logoColor=white)
![Core](https://img.shields.io/badge/Core-Zero%20Dependencies-0D9488?style=flat-square)
![Interface](https://img.shields.io/badge/Interface-Web%20UI%20%2B%20CLI-4F46E5?style=flat-square)
![Version](https://img.shields.io/badge/Version-v1.1.0-334155?style=flat-square)

[核心能力](#核心能力) · [抓取策略](#抓取流程与策略) · [快速开始](#快速开始) · [使用指南](#使用指南) · [输出产物](#输出产物) · [项目结构](#项目结构)

</div>

---

## 核心能力

- **两阶段结构化爬取**：解析 `robots.txt`、Sitemap 与站内导航，构建 `L1 → L2 → L3` 主结构树，再沿分支并发抓取分页与详情页，自动归纳泛化 URL 模板（如 `/blog/{year}/{slug}.html`）。
- **实时 Web 控制台**：基于 SSE 实时推送进度、目录结构树、URL 明细与运行日志，随时支持 **暂停抓取 / 断点续传 / 停止并导出**。
- **增量缓存与重抓**：从历史记录选择具体任务后，支持 **基于缓存补充抓取 (`supplement`)** 优先补抓未处理的地址并刷新入口，合并生成新汇总表，或 **清空重抓 (`clear`)**。
- **可视化多格式报表**：按抓取任务独立目录输出，内置含仪表盘与图表的 3-Sheet Excel、CSV、TXT、JSON 及 SQLite 持久化数据库。
- **零强依赖 & 可扩展**：Web 服务、爬虫引擎、解析器与存储完全基于 Python 3.10+ 标准库运行；内置站点适配器机制（如自动识别 `consumer.huawei.com/<site>/community/` 调用 SGW API 补全）。

---

## 抓取流程与策略

```mermaid
flowchart TD
    A["入口与访问规则"] --> B["原始 HTML 与组件"]
    B --> C["按需渲染和分页探测"]
    A --> D["Sitemap 与站点接口"]
    B --> E["范围检查和 URL 去重"]
    C --> E
    D --> E
    E --> F{"当前策略能否访问"}
    F -->|可以| G["结构、列表与详情队列"]
    F -->|受限| H["记录未访问原因"]
    G --> I["HTTP 请求与状态记录"]
    I -->|有效 HTML| B
    I --> J["统计与导出"]
    H --> J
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
> 核心爬虫、Web 工作台及 CSV / TXT / JSON 导出完全基于 **Python 3.10+ 标准库**，不安装任何第三方依赖也可直接启动。安装 `openpyxl` 后自动启用带图表的 Excel 导出。

### 2. 启动 Web 工作台

```bash
# 方式一：后台部署脚本启动（推荐，自动初始化 .env 并通过 /healthz 做健康检查）
./deploy.sh start

# 方式二：前台直接运行并自动打开浏览器
python3 run.py --open
```

启动后访问 **`http://127.0.0.1:8765/`** 即可在界面输入目标 URL、预览匹配规则与输出路径，并实时监控抓取过程。

### 3. API 接入与在线调试

在顶部打开 [API 文档](http://127.0.0.1:8765/api-doc)，或将 [OpenAPI 规范](http://127.0.0.1:8765/openapi.json) 导入接口客户端。文档和工作台共用同一进程、端口与认证配置。文档和接口定义可公开读取，业务接口沿用 `APP_AUTH_TOKEN`。已启用认证时，点击「设置 Token」或在调用时传入 `X-API-Token` 或 `Authorization: Bearer <token>`。调试令牌只保留在当前页面，复制命令后需自行替换占位符。

- [站点爬取](http://127.0.0.1:8765/api-doc#startTask) 是异步任务。可先调用 `POST /api/preview-scope` 核对范围，再调用 `POST /api/tasks/start`。示例按新建任务、最多请求 10 页设置。发送请求会实际抓取目标网站。
- 保存返回的 `task.task_id`，用 `GET /api/tasks/{task_id}/status` 轮询或订阅 `GET /api/tasks/{task_id}/stream`。终态为 `completed`、`stopped` 或 `error`。再看 `finish_reason` 判断有无达到上限或部分完成的情况。
- 使用 `GET /api/tasks/{task_id}/urls` 获取分页明细。服务重启后，使用 `task.domain_dir_name` 作为 `{domain}` 查询 `GET /api/domains/{domain}/overview`，从 `files[].name` 选取文件下载。同一站点可能有多个历史任务目录。
- [单页爬虫模拟](http://127.0.0.1:8765/api-doc#simulate) 同步返回结果。`GET /api/crawler/platforms` 给出平台 ID、默认标识与可选标识。调用 `POST /api/crawler/test` 时传 `url`、`platform` 和可选的 `agent`。仅支持双端的平台可用 `agent=both`，此时从 `result.variants` 逐端读取 `spider.status`，并查看 `result.comparison`。

---

## 使用指南

### 选择抽样或逐页验证

工作台的「高级设置」提供两种快捷设置，均使用两阶段抓取。默认保留每模板 10 页的抽样上限。

| 任务 | 建议设置 | 如何判断结果 |
| --- | --- | --- |
| 快速盘点站点结构 | 快速盘点 · 每模板 10 页 | 确认发现的 URL 和栏目分布。抽样跳过的地址没有获得本轮页面证据 |
| 排查漏抓、导出页面核验结果 | 逐页验证 · 不抽样，`detail_per_pattern=0` | 结合请求覆盖率、成功 HTML、失败、待抓和 JS 未完成数量判断覆盖情况 |
| 只看指定目录 | 选择子目录，核对预览中的路径前缀 | 例如 `/de/offer/` 与 `/mx/community/` 在不同任务目录中续抓 |

详情抽样按模板累计已成功访问的详情数。列表及分页不参与抽样。连续同类分页可沿用当前深度，检测到重复结果集后恢复普通深度限制。访问上限、深度、范围和 robots 仍然有效。

**三个上限互相独立**，均可填 0 表示不设该项上限。

- `max_pages` 默认 2,000，限制每轮实际尝试的页面数，包含入口刷新和失败页面。重试、跳转、资源、Sitemap 与接口请求不会逐次扣减该额度。
- `max_sitemaps` 默认 80，限制每轮检查的 Sitemap 文件数。达到上限会保存剩余清单，续抓优先处理清单。
- `max_adapter_urls` 默认 0，限制华为社区接口累计发现的不同帖子 URL 数。需要继续发现时应上调此值或设为 0。接口发现的帖子进入与其他来源相同的页面队列。

### 补抓历史任务

先在「高级设置」选择抽样方式和每轮访问上限，再选中目标历史任务，点击「增量补抓」。也可以在顶部输入网址，选择相同范围和「续抓」后开始。续抓保留历史 URL，恢复中断的队列，补入旧库未入队的地址，重新评估抽样与深度限制，重试临时 HTTP 错误和符合当前渲染策略的 JS 失败页。旧记录中没有的字段需要重新访问才会生成。要完整刷新所有历史证据，可选择「新建任务」保留原有结果。

```bash
# 续抓指定子目录，分批核验已发现的页面
python3 run.py crawl https://consumer.huawei.com/mx/community/ --scope subpath \
  --cache-mode supplement --detail-per-pattern 0 --max-pages 2000 --max-sitemaps 80
```

### JS 链接发现与报告口径

默认先解析 HTML、导航、组件地址和分页标记。JS 的 `auto` 策略对含脚本的主结构、列表、SPA 外壳和有效静态内链较少的页面进行渲染。可以选择 `structure_only`、`all`（所有含脚本的 HTML 页）或 `off`。切换到 `all` 后会安排补查未渲染的历史 HTML。只探测明确的向前分页和加载更多控件，次数有上限。浏览器不可用时保留原始 HTML 结果，并记录 JS 状态和原因。

- 请求覆盖率 `coverage_pct` 为累计尝试请求过的不同 URL 数除以已发现的不同 URL 数，包含失败。100% 仍可能有错误页、非 HTML 或 JS 缺失，也无法证明站内所有 URL 都已被发现。
- `status` 反映任务是否仍在运行，`finish_reason` 区分队列耗尽、策略或预算限制、部分完成、手动停止与错误。有限额或部分完成时 `progress_pct` 返回 `null`。手动停止保留队列并导出当前数据。
- 明细分别记录初始状态码、最终地址与状态码、重定向链、来源、跳过原因、原始 HTML 的 Canonical、H1、Description、Meta Robots、hreflang、JSON-LD 类型与内容指纹。JS 渲染后的标题、Canonical、H1 和正文长度单独保留。

### 单页爬虫模拟

顶部导航的 **爬虫模拟** 打开 `/crawler-test`。可按平台名、爬虫标识或用途筛选 18 个平台，也可从「抓取结果 → URL 明细」直接带入网页地址。选择抓取用途后，服务先检查目标路径的 robots.txt，再展示 HTTP 状态、正文、请求头、重定向和原始响应。请求使用当前服务的网络出口。

谷歌、百度和必应同时支持 **PC 桌面端**与 **MB 移动端**（可单端模拟或双端并行对比差异），并可对比执行 JavaScript 前后的正文字符、H1 数量和站内链接。安装上述依赖后，使用启动服务的同一 Python 环境安装 Chromium。

```bash
python3 -m playwright install chromium
```

原始 HTTP 抓取仅需 Python 标准库。渲染运行时不可用时，结果页会显示原因并保留原始抓取证据。

### 服务部署管理 (`deploy.sh`)

#### 线上更新

在服务器项目根目录按现有部署方式选择一行执行。以下命令假设线上使用 `main` 分支，更新前请先将代码推送到远程仓库。

| 部署方式 | 拉取代码、更新并检查状态 |
| :--- | :--- |
| Docker Compose | `./deploy.sh docker deploy main && ./deploy.sh docker status` |
| 宿主机 Python 进程 | `./deploy.sh deploy main && ./deploy.sh status` |

`deploy` 会执行 `git pull --ff-only`。单独执行 `restart` 默认只使用服务器已有的代码。更新后确认健康检查为 `OK`。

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
| `--max-sitemaps` / `--max-adapter-urls` | 每轮 Sitemap 文件上限 / 接口累计详情 URL 上限 |
| `--workers` / `--delay` | 并发线程数 / 请求礼貌延时（秒，默认 `0.2`） |
| `--js-links` / `--js-render-mode` | 启停 JS 发现 / 渲染策略 `auto` \| `structure_only` \| `all` \| `off` |
| `--cache-mode` / `--reset` | 缓存策略 `new` \| `supplement` \| `clear`（`--reset` 等同于 `clear`） |
| `--no-sitemap` / `--respect-robots` / `--no-respect-robots` | 禁用 Sitemap 解析 / 启用或关闭 robots 规则与 Crawl-delay，默认启用规则 |
| `--ignore-query` / `--no-adapters` | 忽略查询参数 / 禁用内置站点适配器 |
| `--output-dir` / `--proxy` / `--no-verify-ssl` | 覆盖输出目录 / HTTP(S) 代理 / 跳过 SSL 校验 |

已有部署会继续使用原有环境变量。升级后请核对 `RESPECT_ROBOTS=true`，并从 `STRIP_QUERY_PARAMS` 中移除可能承载业务参数的 `from` 与 `ref`，重启服务后生效。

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
| `DEFAULT_MAX_SITEMAPS` / `DEFAULT_MAX_ADAPTER_URLS` | `80` / `0` | Sitemap 文件与接口发现的上限 |
| `RESPECT_ROBOTS` | `true` | 遵守 robots 规则和 Crawl-delay |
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
├── deploy.sh                   # 宿主机与 Docker 双模式部署脚本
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
        ├── api_doc.py          # /api-doc 在线调试及 /openapi.json 共用的接口定义
        ├── crawler_views.py
        ├── templates/
        └── static/
```

### 运行测试

```bash
python3 -m unittest discover -s tests -v
```
