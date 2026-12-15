"""OpenAPI description shared by /api-doc and API clients. No deployment data."""

from __future__ import annotations

from typing import Any

from ..config import AppConfig
from ..simulation.catalog import BY_ID, list_platforms

CRAWL, SIMULATE, HISTORY, SERVICE = "站点爬取", "爬虫模拟", "历史与导出", "服务信息"
JSON = "application/json"
URL = "https://example.com/"
TASK_ID, DOMAIN = "ab12cd34ef", "example.com-root"
PATH_PARAMS = {
    "task_id": ("启动任务返回的 `task.task_id`，仅在服务保留该任务期间有效。", TASK_ID),
    "domain": ("任务目录名，取 `task.domain_dir_name` 或 `domains[].domain`，不要传完整路径。", DOMAIN),
    "filename": ("取 `files[].name`，含子目录时将整个文件名编码为一个路径段。", "urls.csv"),
}
ERRORS = {
    400: "请求格式、参数或缓存范围不正确。",
    401: "需要认证，请提供有效的访问令牌",
    404: "任务、历史目录或文件不存在。",
    409: "任务并发已达上限或目标目录正在使用。",
    429: "当前爬虫模拟请求较多，请稍候重试。",
    500: "服务内部错误，请查看 error 信息。",
}


def _field(kind: str, description: str, **options: Any) -> dict:
    return {"type": kind, "description": description, **options}


def _body(properties: dict, example: dict, *required: str) -> dict:
    schema = {"type": "object", "properties": properties, "required": list(required)}
    return {"required": True, "content": {JSON: {"schema": schema, "example": example}}}


def _crawl_inputs(cfg: AppConfig) -> tuple[dict, dict]:
    scope = {
        "url": _field("string", "入口网址，支持 HTTP 和 HTTPS。省略协议时使用 HTTPS。", minLength=1),
        "scope": _field("string", "root 限当前主机，subdomain 含主域和子域，subpath 限当前主机的指定目录。",
                        enum=["root", "subdomain", "subpath"], default=cfg.default_scope),
        "custom_subpath": _field("string", "子目录前缀，如 /de/offer/。留空时从入口路径推导。"),
        "ignore_query_params": _field("boolean", "去掉全部查询参数后去重，可能合并分页或筛选页。",
                                      default=cfg.ignore_query_params),
        "cache_mode": _field("string", "启动任务时，new 独立新建，supplement 续抓，clear 清空匹配目录的缓存和旧报表后重抓。",
                             enum=["new", "supplement", "clear"], default="new"),
        "cache_dir": _field("string", "续抓或清空的历史目录名。省略时自动匹配最近的同范围任务，未找到则新建。new 时请省略。"),
    }
    crawl = {
        **scope,
        "crawl_mode": _field("string", "two_phase 先结构后详情。structure_only 和 sitemap_only 均跳过详情阶段，仍可请求入口和结构页。",
                             enum=["two_phase", "structure_only", "sitemap_only"], default=cfg.default_crawl_mode),
        "structure_max_depth": _field("integer", "结构页最大深度。", default=cfg.structure_max_depth, minimum=1, maximum=6),
        "max_depth": _field("integer", "最大抓取深度，入口为第 0 层。", default=cfg.default_max_depth, minimum=1, maximum=15),
        "max_pages": _field("integer", "本轮页面请求上限，不限制发现的 URL 数。0 不限。", default=cfg.default_max_pages, minimum=0),
        "detail_per_pattern": _field("integer", "两阶段模式下，每个 URL 模板的详情页抽样上限。0 不限。",
                                     default=cfg.default_detail_per_pattern, minimum=0),
        "use_sitemap": _field("boolean", "从 Sitemap 发现链接。", default=cfg.use_sitemap),
        "max_sitemaps": _field("integer", "本轮最多尝试的 Sitemap 文件数。0 不限。", default=cfg.default_max_sitemaps, minimum=0),
        "enable_site_adapters": _field("boolean", "启用匹配站点的专用适配器。", default=cfg.enable_site_adapters),
        "max_adapter_urls": _field("integer", "适配器收集详情 URL 的上限。0 不限。", default=cfg.default_max_adapter_urls, minimum=0),
        "workers": _field("integer", "并发抓取线程数。", default=cfg.default_workers, minimum=1, maximum=32),
        "delay": _field("number", "同一主机的请求间隔，单位为秒。", default=cfg.default_delay, minimum=0),
        "timeout": _field("integer", "单次请求超时秒数。", default=cfg.default_timeout, minimum=3, maximum=120),
        "retries": _field("integer", "最大尝试次数，含首次请求。", default=cfg.default_retries, minimum=1, maximum=10),
        "respect_robots": _field("boolean", "遵守 robots.txt 抓取规则。", default=cfg.respect_robots),
        "discover_js_links": _field("boolean", "启用渲染后链接发现。设为 false 时强制关闭渲染。", default=cfg.discover_js_links),
        "js_render_mode": _field("string", "对含脚本页面自动判断、仅渲染结构页、全部渲染或关闭。渲染需 Playwright 和 Chromium。",
                                 enum=["auto", "structure_only", "all", "off"], default=cfg.js_render_mode),
        "split_subdomain_output": _field("boolean", "subdomain 模式下按主机另存报告。", default=cfg.split_subdomain_output),
        "export_xlsx": _field("boolean", "额外生成 Excel，依赖 openpyxl。", default=cfg.export_xlsx),
        "reset_progress": _field("boolean", "旧版兼容字段。未指定有效 cache_mode 时，true 等同于 clear。", deprecated=True, default=False),
    }
    return scope, crawl


def _url_filters() -> list[dict]:
    fields = {
        "page": _field("integer", "页码。", minimum=1, default=1),
        "page_size": _field("integer", "每页条数。", minimum=1, maximum=200, default=50),
        "search": _field("string", "模糊匹配 URL、标题、URL 模板或错误信息。"),
        "phase": _field("string", "抓取阶段。", enum=["structure", "detail"]),
        "page_type": _field("string", "页面类型，如 home、section、list、detail、static。"),
        "host": _field("string", "精确匹配主机名，如 example.com。"),
        **{f"l{i}": _field("string", f"精确匹配第 {i} 级栏目名称。") for i in (1, 2, 3)},
        "crawl_state": _field("string", "requested 含已尝试的 URL，crawled 仅已抓取，failed 为失败，还可按队列、跳过原因、渲染或跳转筛选。", enum=[
            "requested", "crawled", "failed", "pending", "in_progress", "unqueued",
            "skipped_pattern_limit", "skipped", "skipped_depth", "skipped_mode", "js_incomplete", "redirected",
        ]),
        "only_crawled": _field("boolean", "仅返回已成功抓取的页面。设为 true 时覆盖 crawl_state。", default=False),
    }
    return [
        {"in": "query", "name": name, "required": False, "description": field["description"], "schema": field}
        for name, field in fields.items()
    ]


def _object(**properties: dict) -> dict:
    return {"type": "object", "properties": properties}


def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def _array(item: dict) -> dict:
    return {"type": "array", "items": item}


def _schemas() -> dict:
    string, integer, boolean, number = ({"type": kind} for kind in ("string", "integer", "boolean", "number"))
    files = _array(_ref("File"))
    node = _object(name=string, total=integer, sample_url=string, children=_array(_ref("TreeNode")))
    return {
        "Error": _object(ok=boolean, error=string, auth_required=boolean),
        "File": _object(name=string, size_bytes=integer),
        "Task": _object(
            task_id=string, url=string, scope=string, domain_dir_name=string, phase=string, phase_label=string,
            status={**string, "enum": ["idle", "running", "pausing", "paused", "stopping", "completed", "stopped", "error"]},
            progress_pct={**number, "nullable": True}, coverage_pct=number, finish_reason=string, error_message=string,
            discovered_urls=integer, requested_this_run=integer, requested_urls=integer, crawled_pages=integer,
            failed_pages=integer, js_incomplete_pages=integer, exported_files=files,
        ),
        "Log": _object(timestamp=string, level=string, message=string),
        "TreeNode": node,
        "Tree": _object(total_urls=integer, l1_total_count=integer, nodes=_array(_ref("TreeNode"))),
        "UrlPage": _object(ok=boolean, page=integer, page_size=integer, total=integer, items=_array(_object(
            url=string, title=string, host=string, phase=string, page_type=string, http_status=integer,
            queue_status=string, js_status=string, error_msg=string, final_url=string, canonical_url=string,
            l1=string, l2=string, l3=string, is_crawled=integer,
        ))),
        "Export": _object(output_dir=string, files=files, summary=_object(), xlsx_generated=boolean,
                          xlsx_filename=string, split_domain_dirs=_array(string)),
        "Domain": _object(domain=string, entry_url=string, scope=string, has_db=boolean,
                          total_unique_urls=integer, files=files, legacy_subpath_folder=boolean),
        "Platform": _object(id=string, name=string, group=string, identity=string, default_agent=string,
                            supports_dual=boolean, agents=_array(_object(id=string, purpose=string,
                                                                       device=string, supports_render=boolean))),
        "Variant": _object(platform=string, url=string, mode={**string, "enum": ["single"]}, agent_id=string,
                           agent=string, device=string, identity=string, render=_object(status=string, reason=string),
                           spider=_object(status=string, reason=string, robots=_object(allowed={**boolean, "nullable": True}),
                                          request=_object(status_code=integer, final_url=string, response_time_ms=integer),
                                          content=_object(title=string, canonical=string, body_text_length=integer))),
        "Dual": _object(platform=string, url=string, mode={**string, "enum": ["dual"]}, agent_id=string,
                        variants=_array(_ref("Variant")), comparison=_object(differences=_array(string))),
    }


def openapi_spec() -> dict:
    """Build a self-contained spec with inline input schemas for the request editor."""
    cfg = AppConfig()
    scope, crawl = _crawl_inputs(cfg)
    schemas = _schemas()
    schemas["NullableTask"] = {**schemas["Task"], "nullable": True}
    paths: dict[str, dict] = {}

    def add(tag: str, name: str, method: str, path: str, title: str, description: str, returns: str,
            example: Any, *, body: dict | None = None, query: list | None = None, errors: tuple = (),
            media: str = JSON, schema: dict | None = None, **fields: dict) -> None:
        params = []
        for key, (label, sample) in PATH_PARAMS.items():
            if "{" + key + "}" in path:
                params.append({"in": "path", "name": key, "description": label, "required": True,
                               "schema": {"type": "string"}, "example": sample})
        success = {"schema": schema or _object(ok={"type": "boolean"}, **fields)}
        if example is not None:
            success["example"] = {"ok": True, **example} if media == JSON else example
        responses = {"200": {"description": returns, "content": {media: success}}}
        operation = {"operationId": name, "tags": [tag], "summary": title, "description": description,
                     "parameters": params + (query or []), "responses": responses}
        if name == "health":
            operation["security"] = []
        else:
            for code in sorted((*errors, 401, 500)):
                error = {"ok": False, "error": ERRORS[code]}
                if code == 401:
                    error["auth_required"] = True
                responses[str(code)] = {"description": ERRORS[code], "content": {
                    JSON: {"schema": _ref("Error"), "example": error},
                }}
        if body:
            operation["requestBody"] = body
        paths[path] = {method: operation}

    task_path = "/api/tasks/{task_id}/"
    history_path = "/api/domains/{domain}/"
    task = {"task_id": TASK_ID, "url": URL, "domain_dir_name": DOMAIN, "status": "running", "phase": "structure"}
    files = [{"name": "urls.csv", "size_bytes": 1260}]
    export = {"files": files, "xlsx_generated": False, "xlsx_filename": "", "split_domain_dirs": []}
    tree = {"total_urls": 1, "l1_total_count": 1, "nodes": [{"name": "首页", "total": 1, "sample_url": URL, "children": []}]}
    urls = {"page": 1, "page_size": 50, "total": 1, "items": [
        {"url": URL, "title": "Example Domain", "phase": "structure", "page_type": "home", "http_status": 200},
    ]}
    url_result = "`total` 是匹配总数，`page` 和 `page_size` 为实际分页。`items` 包含地址、标题、HTTP 状态、队列状态、渲染状态和错误信息。"
    logs = _array(_ref("Log"))
    string = {"type": "string"}

    add(CRAWL, "previewScope", "post", "/api/preview-scope", "预览抓取范围",
        "先确认抓取边界与输出目录。传 `cache_mode=supplement` 可检查已有缓存。预览不会启动任务或清理数据。",
        "`preview` 包含规范化地址、路径前缀、各范围规则和预估目录。`cache_info.exists` 表示匹配到了有数据的缓存。",
        {"preview": {"normalized_url": URL, "subpath_prefix": "/", "domain_dir_name": DOMAIN,
                     "scopes": {"root": {"rule": URL + "*", "seed": URL}}, "cache_info": {"exists": False}}},
        body=_body(scope, {"url": URL, "scope": "root"}, "url"), errors=(400, 404),
        preview=_object(normalized_url=string, subpath_prefix=string, domain_dir_name=string,
                        scopes=_object(), cache_info=_object(exists={"type": "boolean"}, domain=string)))
    add(CRAWL, "startTask", "post", "/api/tasks/start", "启动抓取任务",
        "异步启动抓取。默认新建独立目录。续抓用 `supplement`，清空重抓用 `clear`，旧缓存和报表会被清除。暂停中的任务也占并发名额。",
        "`task.task_id` 用于查进度与控制任务。请保存 `task.domain_dir_name`，服务重启后可用它查询历史结果。",
        {"task": task}, task=_ref("Task"), errors=(400, 404, 409),
        body=_body(crawl, {"url": URL, "scope": "root", "max_pages": 10, "cache_mode": "new"}, "url"))
    add(CRAWL, "activeTask", "get", "/api/tasks/active", "最近任务",
        "查看服务最近启动的任务，它可能已经结束。并发时请用任务 ID 分别查询。",
        "有记录时返回任务快照和最近 250 条日志。无记录时 `task` 为 null，`logs` 为空数组。",
        {"task": task, "logs": []}, task=_ref("NullableTask"), logs=logs)
    add(CRAWL, "taskStatus", "get", task_path + "status", "查询任务进度",
        "按任务 ID 轮询，直到 `task.status` 为 completed、stopped 或 error。completed 也可能只完成部分抓取。",
        "`finish_reason` 标明结束原因，如 exhausted、page_limit、partial，失败时查看 `error_message`。"
        "`progress_pct` 可能为 null，`coverage_pct` 是累计请求 URL 数占已发现 URL 数的百分比。`logs` 最多 250 条。",
        {"task": {**task, "discovered_urls": 10, "requested_this_run": 3, "coverage_pct": 30, "progress_pct": 30},
         "logs": [{"timestamp": "10:00:00", "level": "INFO", "message": "开始抓取"}]},
        task=_ref("Task"), logs=logs, errors=(404,))
    add(CRAWL, "taskUrls", "get", task_path + "urls", "查询任务 URL",
        "分页查看当前任务已发现的 URL。可组合多个筛选条件，抓取期间结果会变化。", url_result,
        urls, schema=_ref("UrlPage"), query=_url_filters(), errors=(404,))
    add(CRAWL, "taskTree", "get", task_path + "tree", "查看站点结构",
        "按三级栏目组织已发现的 URL。每级最多展示 80、40、30 个节点。",
        "`tree.total_urls` 和 `l1_total_count` 分别为 URL 与一级栏目总数。展开 `nodes[].children` 获取子栏目。",
        {"tree": tree}, tree=_ref("Tree"), errors=(404,))
    add(CRAWL, "taskStream", "get", task_path + "stream", "订阅任务事件",
        "通过 SSE 持续接收进度，任务进入终态后服务关闭连接。使用原生 EventSource 时请复用登录 Cookie，并在终态调用 close()。",
        "先推送 `snapshot`（任务对象）和 `logs_init`（最多 200 条日志），后续事件为 `log` 或 `snapshot`。每个 data 字段均为 JSON。",
        'event: snapshot\ndata: {"task_id":"ab12cd34ef","status":"running"}\n\nevent: logs_init\ndata: {"logs":[]}\n\n',
        media="text/event-stream", schema=string, errors=(404,))
    for action, title, note, status, message in (
        ("pause", "暂停任务", "等待当前请求安全落盘，由 pausing 进入 paused。", "pausing", "正在暂停..."),
        ("resume", "恢复任务", "继续处于 pausing 或 paused 状态的任务。", "running", "已恢复抓取"),
        ("stop", "停止任务", "停止后会导出已抓取数据。若需继续，请用 supplement 重新启动。", "stopping", "正在停止并导出..."),
    ):
        add(CRAWL, action + "Task", "post", task_path + action, title, note,
            "检查 `ok` 判断指令是否被接受，状态不允许时 HTTP 200 也可返回 false。`message` 解释原因，`task` 为当前快照。",
            {"status": status, "message": message, "task": {**task, "status": status}},
            status=string, message=string, task=_ref("Task"), errors=(404,))
    add(CRAWL, "exportTask", "post", task_path + "export", "导出当前结果",
        "立即将当前快照导出到任务目录。抓取结束时也会自动导出。",
        "`export.files` 是可下载文件列表，`xlsx_generated` 表示 Excel 是否生成。`task` 含最新任务快照。",
        {"task": task, "export": export}, task=_ref("Task"), export=_ref("Export"), errors=(404,))

    add(SIMULATE, "platforms", "get", "/api/crawler/platforms", "查询平台与爬虫",
        "列出可以模拟的搜索、AI 和社媒平台，供选择平台与抓取标识。",
        "`platforms[].id` 用作 platform，`agents[].id` 用作 agent。`default_agent` 为默认标识，"
        "`supports_dual` 表示支持双端对比，`supports_render` 表示该标识支持渲染。",
        {"platforms": [next(item for item in list_platforms() if item["id"] == "openai")]}, platforms=_array(_ref("Platform")))
    add(SIMULATE, "simulate", "post", "/api/crawler/test", "模拟爬虫访问",
        "同步模拟一次公开页面访问，按 robots.txt 判断能否抓取。双端示例可用 `platform=google` 和 `agent=both`。模拟结果不代表平台实际收录。",
        "单端看 `result.spider.status`（passed、failed、skipped）及 robots、request、content，支持渲染时另有 render。"
        "双端看 `result.variants`（桌面、移动）及 `comparison`。`ok=true` 仅表示模拟已执行。",
        {"result": {"platform": "openai", "url": URL, "mode": "single", "agent_id": "OAI-SearchBot", "agent": "OAI-SearchBot",
                    "spider": {"status": "passed", "robots": {"allowed": True}, "request": {"status_code": 200, "final_url": URL},
                               "content": {"title": "Example Domain"}}}},
        result={"oneOf": [_ref("Variant"), _ref("Dual")]}, errors=(400, 429),
        body=_body({
            "url": _field("string", "不含账号密码的公开 HTTP 或 HTTPS 网页地址。", minLength=1, maxLength=8192),
            "platform": _field("string", "平台 ID，从平台列表获取。", enum=list(BY_ID)),
            "agent": _field("string", "该平台的抓取标识，省略时使用默认值。支持双端的平台还可填 desktop、mobile 或 both。"),
        }, {"url": URL, "platform": "openai", "agent": "OAI-SearchBot"}, "url", "platform"))

    add(HISTORY, "domains", "get", "/api/domains", "查询历史目录",
        "按目录修改时间倒序列出已保存的任务，包括同一域名下的多个抓取范围。",
        "`domains[].domain` 为目录名，`has_db` 表示有缓存数据库，`files` 为主目录文件。统计来自最近导出的摘要。",
        {"domains": [{"domain": DOMAIN, "entry_url": URL, "scope": "root", "has_db": True, "files": files}]},
        domains=_array(_ref("Domain")))
    add(HISTORY, "domainOverview", "get", history_path + "overview", "查看历史结果",
        "读取任务目录中的报告、数据库统计和文件清单。",
        "`summary` 为最近导出的摘要，`stats`、`tree` 和 `meta` 来自缓存数据库。`files` 包括子域目录的文件。",
        {"domain": DOMAIN, "summary": {"total_unique_urls": 1}, "stats": {"discovered_urls": 1},
         "tree": tree, "meta": {"entry_url": URL}, "files": files},
        domain=string, summary=_object(), stats=_object(), tree=_ref("Tree"), meta=_object(),
        files=_array(_ref("File")), output_dir=string, legacy_subpath_folder={"type": "boolean"}, errors=(400, 404))
    add(HISTORY, "domainUrls", "get", history_path + "urls", "查询历史 URL",
        "按任务目录查询缓存数据库，支持与实时任务相同的分页和筛选条件。", url_result,
        urls, schema=_ref("UrlPage"), query=_url_filters(), errors=(400, 404))
    add(HISTORY, "regenerateSummary", "post", history_path + "regenerate-summary", "重新生成报告",
        "从缓存数据库重新生成报告，覆盖同名导出文件，无需重新抓取。旧版混合子目录归档可能不支持。",
        "`export.files` 包含本次导出的文件，`xlsx_generated` 和 `xlsx_filename` 表示 Excel 生成状态与文件名。",
        {"export": export}, export=_ref("Export"), errors=(400, 404))
    add(HISTORY, "download", "get", history_path + "download/{filename}", "下载结果文件",
        "使用历史概览或导出响应中的文件名下载单个文件。子目录分隔符 / 应编码为 %2F。",
        "成功时返回附件，实际 Content-Type 由文件类型决定。文件名见 Content-Disposition。出错时返回 JSON。",
        None, schema={"type": "string", "format": "binary"}, media="application/octet-stream", errors=(400, 404))

    add(SERVICE, "config", "get", "/api/config", "读取服务配置",
        "获取当前实例的真实默认参数、适配器与任务信息。部署配置可覆盖文档所示内置默认值。",
        "`config` 包含默认抓取参数和认证开关，`adapters` 为可用适配器。另返回最近任务 `active_task` 与目录列表 `domains`。",
        {"config": {"default_scope": cfg.default_scope, "default_max_pages": cfg.default_max_pages,
                    "max_concurrent_tasks": cfg.max_concurrent_tasks}, "adapters": [], "active_task": None, "domains": []},
        config=_object(), adapters=_array(_object(name=string, display_name=string)),
        active_task=_ref("NullableTask"), domains=_array(_ref("Domain")), scoped_task_folders={"type": "boolean"})
    add(SERVICE, "health", "get", "/api/health", "健康检查",
        "无需认证。用于检查 HTTP 服务是否可达，不会访问目标网站。",
        "`status` 为 healthy 表示服务正在响应。", {"status": "healthy"}, status=string)

    return {
        "openapi": "3.0.3",
        "info": {"title": "Site Spider API", "version": "1.0",
                 "description": "站点爬取和爬虫模拟。服务配置 APP_AUTH_TOKEN 时需要认证。参数默认值为内置值，实际值见 /api/config。"},
        "servers": [{"url": "/"}],
        "tags": [{"name": tag} for tag in (CRAWL, SIMULATE, HISTORY, SERVICE)],
        "paths": paths,
        "security": [{"BearerAuth": []}, {"ApiToken": []}, {"SessionCookie": []}],
        "components": {
            "securitySchemes": {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
                "ApiToken": {"type": "apiKey", "in": "header", "name": "X-API-Token"},
                "SessionCookie": {"type": "apiKey", "in": "cookie", "name": "site_spider_token"},
            },
            "schemas": schemas,
        },
    }
