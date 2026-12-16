(() => {
  "use strict";

  const state = {
    config: null,
    initializing: false,
    starting: false,
    taskId: null,
    taskStatus: "idle",
    latestSnapshot: null,
    viewingDomain: null, // when browsing historical domain folder
    viewingDomainOverview: null,
    historyRequest: null,
    sse: null,
    pollTimer: null,
    refreshTimer: null,
    activeTab: "tree",
    resultSource: "",
    results: { tree: {}, urls: {} },
    page: 1,
    pageSize: 50,
    totalUrls: 0,
    logEntries: [],
    expandedL1: new Set(),
    previewTimer: null,
    previewRequest: null,
    manualSubpath: false,
    scopedTaskFolders: false,
    previewCacheDir: "",
    savedDetailPerPattern: 10,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  const els = {
    authBanner: $("authBanner"),
    authTokenInput: $("authTokenInput"),
    btnAuthLogin: $("btnAuthLogin"),

    targetUrl: $("targetUrl"),
    customSubpath: $("customSubpath"),
    customSubpathWrap: $("customSubpathWrap"),
    crawlMode: $("crawlMode"),
    structureMaxDepth: $("structureMaxDepth"),
    maxDepth: $("maxDepth"),
    maxPages: $("maxPages"),
    maxSitemaps: $("maxSitemaps"),
    maxAdapterUrls: $("maxAdapterUrls"),
    btnSample: $("btnSample"),
    btnVerify: $("btnVerify"),
    detailPerPatternField: $("detailPerPatternField"),
    detailPerPattern: $("detailPerPattern"),
    detailPerPatternHint: $("detailPerPatternHint"),
    workers: $("workers"),
    settingsSummary: $("settingsSummary"),
    useSitemap: $("useSitemap"),
    discoverJsLinks: $("discoverJsLinks"),
    jsRenderMode: $("jsRenderMode"),
    ignoreQuery: $("ignoreQuery"),
    respectRobots: $("respectRobots"),
    enableAdapters: $("enableAdapters"),
    adapterSwitchText: $("adapterSwitchText"),
    splitSubdomains: $("splitSubdomains"),

    historyActionBar: $("historyActionBar"),
    historyActionTitle: $("historyActionTitle"),
    historyActionDesc: $("historyActionDesc"),
    btnHistorySupplement: $("btnHistorySupplement"),
    btnHistoryClearRecrawl: $("btnHistoryClearRecrawl"),
    btnHistoryRegenExcel: $("btnHistoryRegenExcel"),
    btnHistoryDelete: $("btnHistoryDelete"),

    resultDownloadBanner: $("resultDownloadBanner"),
    resultDownloadTitle: $("resultDownloadTitle"),
    resultDownloadMeta: $("resultDownloadMeta"),
    btnDownloadXlsx: $("btnDownloadXlsx"),
    btnDownloadXlsxLabel: $("btnDownloadXlsxLabel"),
    btnDownloadCsv: $("btnDownloadCsv"),
    btnJumpToFiles: $("btnJumpToFiles"),

    btnStart: $("btnStart"),
    btnPauseResume: $("btnPauseResume"),
    btnPauseResumeLabel: $("btnPauseResumeLabel"),
    btnStop: $("btnStop"),
    btnExportNow: $("btnExportNow"),
    btnReturnToTask: $("btnReturnToTask"),
    btnManualRefresh: $("btnManualRefresh"),
    autoRefreshResults: $("autoRefreshResults"),
    autoScrollLog: $("autoScrollLog"),
    logLevelFilter: $("logLevelFilter"),
    logSearchInput: $("logSearchInput"),

    domainHistorySelect: $("domainHistorySelect"),
    globalStatusBadge: $("globalStatusBadge"),
    globalStatusText: $("globalStatusText"),
    toastBanner: $("toastBanner"),
    outputFolderPath: $("outputFolderPath"),
    urlMetaStrip: $("urlMetaStrip"),
    metaHost: $("metaHost"),
    metaRegDomain: $("metaRegDomain"),
    metaSubpath: $("metaSubpath"),
    rulePreviewRoot: $("rulePreviewRoot"),
    rulePreviewSubdomain: $("rulePreviewSubdomain"),
    rulePreviewSubpath: $("rulePreviewSubpath"),

    liveStreamBadge: $("liveStreamBadge"),
    adapterBadge: $("adapterBadge"),
    viewingDomainTag: $("viewingDomainTag"),
    phaseLabelText: $("phaseLabelText"),
    phaseContextText: $("phaseContextText"),
    progressPctText: $("progressPctText"),
    progressTrack: $("progressTrack"),
    progressFill: $("progressFill"),
    currentUrlText: $("currentUrlText"),

    kpiDiscovered: $("kpiDiscovered"),
    kpiSitemapSub: $("kpiSitemapSub"),
    kpiCrawled: $("kpiCrawled"),
    kpiFailedSub: $("kpiFailedSub"),
    kpiStructure: $("kpiStructure"),
    kpiLevelsSub: $("kpiLevelsSub"),
    kpiDetail: $("kpiDetail"),
    kpiHostsSub: $("kpiHostsSub"),
    kpiPending: $("kpiPending"),
    kpiPendingSub: $("kpiPendingSub"),
    kpiSpeed: $("kpiSpeed"),
    kpiElapsedSub: $("kpiElapsedSub"),

    tabUrlCount: $("tabUrlCount"),
    tabLogCount: $("tabLogCount"),
    tabFileCount: $("tabFileCount"),
    structureTreeContainer: $("structureTreeContainer"),
    urlsTableBody: $("urlsTableBody"),
    logConsole: $("logConsole"),
    logHint: $("logHint"),
    exportDirFullPath: $("exportDirFullPath"),
    splitDomainsNotice: $("splitDomainsNotice"),
    filesGrid: $("filesGrid"),

    filterSearch: $("filterSearch"),
    filterCrawlState: $("filterCrawlState"),
    filterPhase: $("filterPhase"),
    filterPageType: $("filterPageType"),
    filterL1: $("filterL1"),
    filterL2: $("filterL2"),
    btnFilterClear: $("btnFilterClear"),
    paginationInfo: $("paginationInfo"),
    pageIndicator: $("pageIndicator"),
    btnPrevPage: $("btnPrevPage"),
    btnNextPage: $("btnNextPage"),
    btnExpandAll: $("btnExpandAll"),
    btnCollapseAll: $("btnCollapseAll"),
  };

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  }

  function formatNumber(n) {
    return Number(n || 0).toLocaleString("zh-CN");
  }

  function syncDetailPerPatternField() {
    const isTwoPhase = els.crawlMode.value === "two_phase";
    if (isTwoPhase) {
      els.detailPerPattern.disabled = false;
      els.detailPerPatternField.classList.remove("is-disabled");
      els.detailPerPatternHint.textContent = "每模板，0 为不限";
      els.detailPerPattern.value = String(state.savedDetailPerPattern);
    } else {
      if (!els.detailPerPattern.disabled) {
        const cur = Number(els.detailPerPattern.value);
        if (!Number.isNaN(cur) && cur >= 0) {
          state.savedDetailPerPattern = cur;
        }
      }
      els.detailPerPattern.value = "0";
      els.detailPerPattern.disabled = true;
      els.detailPerPatternField.classList.add("is-disabled");
      els.detailPerPatternHint.textContent = "不适用";
    }
    updateSettingsSummary();
  }

  function syncJsRenderModeField() {
    const enabled = els.discoverJsLinks.checked;
    els.jsRenderMode.disabled = !enabled;
  }

  function syncDiscoveryLimits() {
    els.maxSitemaps.disabled = !els.useSitemap.checked;
    els.maxAdapterUrls.disabled = !els.enableAdapters.checked || els.crawlMode.value !== "two_phase";
    $("queryWarning").classList.toggle("hidden", !els.ignoreQuery.checked);
  }

  function applySamplingPreset(limit) {
    els.crawlMode.value = "two_phase";
    state.savedDetailPerPattern = limit;
    syncDetailPerPatternField();
  }

  function updateSettingsSummary() {
    const pages = Number(els.maxPages.value || 0);
    const limit = pages ? `每次 ${formatNumber(pages)} 页` : "不限页数";
    const parts = [limit];
    const twoPhase = els.crawlMode.value === "two_phase";
    const dpp = els.detailPerPattern.valueAsNumber;
    els.btnSample.setAttribute("aria-pressed", String(twoPhase && dpp === 10));
    els.btnVerify.setAttribute("aria-pressed", String(twoPhase && dpp === 0));
    if (twoPhase) {
      parts.push(dpp === 0 ? "逐页验证" : `详情 ${formatNumber(dpp)}/模板`);
    } else {
      parts.push(els.crawlMode.value === "structure_only" ? "仅主结构" : "Sitemap 与主结构");
    }
    syncDiscoveryLimits();
    parts.push(`${els.workers.value || 6} 线程`);
    els.settingsSummary.textContent = parts.join(" · ");
  }

  function showToast(msg, type = "info", duration = 4500) {
    els.toastBanner.textContent = msg;
    els.toastBanner.className = `toast toast-${type}`;
    if (duration > 0) {
      clearTimeout(showToast._timer);
      showToast._timer = setTimeout(() => {
        els.toastBanner.classList.add("hidden");
      }, duration);
    }
  }

  async function apiFetch(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
    if (resp.status === 401 && data.auth_required) {
      els.authBanner.classList.remove("hidden");
      throw new Error(data.error || "需要输入访问令牌进行认证");
    }
    if (!resp.ok || data.ok === false) {
      const error = new Error(data.error || data.message || `请求失败 (${resp.status})`);
      error.status = resp.status;
      throw error;
    }
    return data;
  }

  // ---------------- Scope Selector & Live Preview ----------------

  function getSelectedScope() {
    const checked = document.querySelector('input[name="crawlScope"]:checked');
    return checked ? checked.value : "subpath";
  }

  function setSelectedScope(scopeVal) {
    document.querySelectorAll(".scope-card").forEach((card) => {
      const val = card.dataset.scope;
      const radio = card.querySelector('input[type="radio"]');
      const active = val === scopeVal;
      card.classList.toggle("selected", active);
      if (radio) radio.checked = active;
    });
    els.customSubpathWrap.classList.toggle("hidden", scopeVal !== "subpath");
    scheduleScopePreview();
  }

  function customSubpathOverride() {
    return getSelectedScope() === "subpath" && state.manualSubpath ? els.customSubpath.value.trim() : "";
  }

  function selectedCacheMode() {
    return document.querySelector('input[name="cacheMode"]:checked').value;
  }

  function renderResultDownloadBanner(domainName, files, opts = {}) {
    const list = files || [];
    const preferred = opts.preferredXlsx || "";
    let xlsxFile = preferred ? list.find((f) => f.name === preferred) : null;
    if (!xlsxFile) {
      xlsxFile = list.find((f) => f.name && f.name.endsWith("summary.xlsx"));
    }
    const csvFile = list.find((f) => f.name === "summary.csv");

    if (!domainName || !xlsxFile) {
      els.resultDownloadBanner.classList.add("hidden");
      return;
    }

    const dlXlsxUrl = `/api/domains/${encodeURIComponent(domainName)}/download/${encodeURIComponent(xlsxFile.name)}`;
    els.btnDownloadXlsx.href = dlXlsxUrl;
    els.btnDownloadXlsx.setAttribute("download", xlsxFile.name);
    els.btnDownloadXlsxLabel.textContent = "下载 Excel";
    els.btnDownloadXlsx.title = xlsxFile.name;

    if (csvFile) {
      const dlCsvUrl = `/api/domains/${encodeURIComponent(domainName)}/download/${encodeURIComponent(csvFile.name)}`;
      els.btnDownloadCsv.href = dlCsvUrl;
      els.btnDownloadCsv.setAttribute("download", csvFile.name);
      els.btnDownloadCsv.classList.remove("hidden");
    } else {
      els.btnDownloadCsv.classList.add("hidden");
    }

    const status = opts.status || "completed";
    const isRunning = ["running", "pausing", "stopping"].includes(status);
    els.resultDownloadBanner.classList.toggle("is-preview", isRunning);

    if (status === "completed") {
      els.resultDownloadTitle.textContent = [FINISH_LABELS[opts.finishReason], "汇总报告已生成"].filter(Boolean).join(" · ");
    } else if (status === "error") {
      els.resultDownloadTitle.textContent = "任务异常，仅显示此前生成的报告";
    } else if (status === "paused") {
      els.resultDownloadTitle.textContent = "已暂停，当前进度报告可下载";
    } else if (status === "stopped") {
      els.resultDownloadTitle.textContent = "已停止，当前进度报告可下载";
    } else if (status === "history") {
      els.resultDownloadTitle.textContent = "历史汇总报告";
    } else {
      els.resultDownloadTitle.textContent = "阶段报告可下载，抓取完成后更新";
    }

    const sizeTxt = xlsxFile.size_bytes ? `大小 ${formatBytes(xlsxFile.size_bytes)} · ` : "";
    const countTxt = opts.totalUrls ? `共 ${formatNumber(opts.totalUrls)} 条去重 URL · ` : "";
    els.resultDownloadMeta.textContent = `${countTxt}${sizeTxt}${xlsxFile.name}`;
    els.resultDownloadBanner.classList.remove("hidden");
  }

  function setTargetError(message = "") {
    $("targetUrlError").textContent = message;
    $("targetUrlError").hidden = !message;
    if (message) els.targetUrl.setAttribute("aria-invalid", "true");
    else els.targetUrl.removeAttribute("aria-invalid");
  }

  function scheduleScopePreview() {
    clearTimeout(state.previewTimer);
    state.previewRequest = null;
    els.urlMetaStrip.classList.add("hidden");
    setTargetError();
    state.previewCacheDir = "";
    if (state.scopedTaskFolders) $("cacheStatus").textContent = "";
    state.previewTimer = setTimeout(updateScopePreview, 180);
  }

  async function updateScopePreview() {
    const request = state.previewRequest = Symbol();
    const rawUrl = els.targetUrl.value.trim();
    if (!rawUrl) {
      els.urlMetaStrip.classList.add("hidden");
      els.outputFolderPath.textContent = "输入网址后显示保存路径";
      return;
    }
    try {
      const scope = getSelectedScope();
      const custom_subpath = customSubpathOverride();
      const cache_mode = selectedCacheMode();
      const ignore_query_params = els.ignoreQuery.checked;
      const res = await apiFetch("/api/preview-scope", {
        method: "POST",
        body: JSON.stringify({ url: rawUrl, scope, custom_subpath, cache_mode, ignore_query_params }),
      });
      if (state.previewRequest !== request || rawUrl !== els.targetUrl.value.trim() || scope !== getSelectedScope() ||
          custom_subpath !== customSubpathOverride() || cache_mode !== selectedCacheMode() ||
          ignore_query_params !== els.ignoreQuery.checked) return;
      const p = res.preview;
      if (scope === "subpath" && !state.manualSubpath) els.customSubpath.value = p.subpath_prefix;
      if (!state.scopedTaskFolders) return;
      state.previewCacheDir = p.cache_info?.exists ? p.cache_info.domain : "";
      els.urlMetaStrip.classList.remove("hidden");
      els.metaHost.textContent = p.entry_host;
      els.metaRegDomain.textContent = p.registrable_domain;
      els.metaSubpath.textContent = p.subpath_prefix;
      els.outputFolderPath.textContent = `output/${p.domain_dir_name}/${p.xlsx_filename || "summary.xlsx"}`;
      if (p.cache_info?.exists) {
        const action = cache_mode === "clear" ? "将清空" : "将续抓";
        $("cacheStatus").textContent = `${action} ${p.domain_dir_name}（已发现 ${formatNumber(p.cache_info.discovered_urls)} 条 URL）`;
      } else {
        $("cacheStatus").textContent = cache_mode === "supplement"
          ? "首次续抓会从旧缓存中恢复本范围已有的 URL。" : "将从空缓存开始。";
      }

      els.rulePreviewRoot.textContent = p.scopes.root.rule;
      els.rulePreviewSubdomain.textContent = p.scopes.subdomain.rule;
      els.rulePreviewSubpath.textContent = p.scopes.subpath.rule;
    } catch (err) {
      if (state.previewRequest !== request || els.targetUrl.value.trim() !== rawUrl) return;
      els.urlMetaStrip.classList.add("hidden");
      if (err.status === 400) setTargetError(err.message);
      else if (state.scopedTaskFolders && els.authBanner.classList.contains("hidden")) {
        $("cacheStatus").textContent = "暂时无法预览抓取范围，请检查网络后重试。";
      }
    }
  }

  // ---------------- Status & Control Buttons ----------------

  const STATUS_TEXT_MAP = {
    idle: "待开始",
    running: "抓取中",
    pausing: "正在暂停...",
    paused: "已暂停",
    stopping: "正在停止...",
    completed: "已完成",
    stopped: "已停止",
    error: "执行出错",
  };

  const FINISH_LABELS = {
    exhausted: "本次队列已处理完",
    page_limit: "已达本次访问页数上限",
    adapter_limit: "已达接口发现上限",
    sitemap_limit: "已达 Sitemap 文件上限",
    structure_only: "主结构抓取结束",
    sitemap_only: "Sitemap 与主结构入口抓取结束",
    stopped: "已手动停止",
    partial: "抓取结束，部分页面未完全验证",
    error: "任务执行出错",
    export_error: "报告导出失败",
  };

  function isLimited(reason) {
    return ["page_limit", "adapter_limit", "sitemap_limit", "partial"].includes(reason);
  }

  function describeRun(run) {
    const parts = [];
    if (run.requested_this_run != null) {
      const limit = run.max_pages > 0 ? ` / ${formatNumber(run.max_pages)}` : "";
      parts.push(`本次访问 ${formatNumber(run.requested_this_run)}${limit} 页`);
    }
    if (run.remaining_sitemaps) parts.push(`剩余 ${formatNumber(run.remaining_sitemaps)} 份 Sitemap`);
    if (run.adapter_limit_reached && run.finish_reason !== "adapter_limit") parts.push("接口已达上限");
    return parts.join(" · ");
  }

  function updateControlButtons(status) {
    state.taskStatus = status || "idle";
    syncResultSource();
    const inHistory = Boolean(state.viewingDomain);
    const limited = state.taskStatus === "completed" && isLimited(state.latestSnapshot?.finish_reason);
    els.globalStatusBadge.className = `status-badge status-${inHistory ? "history" : limited ? "partial" : state.taskStatus}`;
    els.globalStatusText.textContent = inHistory ? "历史记录" : limited ? "部分完成" : (STATUS_TEXT_MAP[state.taskStatus] || state.taskStatus);

    const isActive = ["running", "pausing", "paused", "stopping"].includes(state.taskStatus);
    const isStopping = state.taskStatus === "stopping";
    const busy = state.initializing || state.starting;
    els.btnStart.disabled = busy || isActive || !state.scopedTaskFolders;
    els.btnStart.setAttribute("aria-busy", String(busy));
    $("btnStartLabel").textContent = state.initializing ? "加载中" : state.starting ? "启动中" : "开始抓取";
    const hasCache = state.viewingDomainOverview?.files?.some((file) => file.name === "site_urls.db");
    els.btnHistorySupplement.disabled = busy || isActive || !hasCache || !state.scopedTaskFolders;
    els.btnHistoryClearRecrawl.disabled = busy || isActive || !hasCache || !state.scopedTaskFolders;
    els.btnHistoryRegenExcel.disabled = !hasCache || state.viewingDomainOverview?.legacy_subpath_folder;
    const isViewingActiveDir = isActive && state.latestSnapshot?.domain_dir_name === state.viewingDomain;
    els.btnHistoryDelete.disabled = !state.viewingDomain || isViewingActiveDir;

    els.btnPauseResume.classList.toggle("hidden", !isActive || inHistory);
    els.btnStop.classList.toggle("hidden", !isActive || inHistory);
    els.btnExportNow.classList.toggle("hidden", !state.taskId || inHistory || isStopping);
    els.btnReturnToTask.classList.toggle("hidden", !inHistory);
    if (inHistory) els.btnReturnToTask.textContent = state.latestSnapshot ? "返回当前任务" : "退出历史记录";
    els.liveStreamBadge.classList.toggle("hidden", inHistory || state.taskStatus !== "running");
    if (inHistory) return;

    els.btnStop.disabled = isStopping;
    els.btnStop.textContent = isStopping ? "正在停止并导出..." : "停止并导出";

    if (isStopping) {
      els.btnPauseResume.className = "btn btn-warning";
      els.btnPauseResumeLabel.textContent = "暂停抓取";
      els.btnPauseResume.disabled = true;
    } else if (state.taskStatus === "paused") {
      els.btnPauseResume.className = "btn btn-success";
      els.btnPauseResumeLabel.textContent = "继续抓取";
      els.btnPauseResume.disabled = false;
    } else if (state.taskStatus === "pausing") {
      els.btnPauseResume.className = "btn btn-warning";
      els.btnPauseResumeLabel.textContent = "正在暂停...";
      els.btnPauseResume.disabled = true;
    } else if (state.taskStatus === "running") {
      els.btnPauseResume.className = "btn btn-warning";
      els.btnPauseResumeLabel.textContent = "暂停抓取";
      els.btnPauseResume.disabled = false;
    }
  }

  function updateStepper(phase, status, crawlMode) {
    const order = ["sitemap", "structure", "detail", "exporting"];
    const phaseIdx = phase === "init" ? 0 : phase === "done" ? 4 : order.indexOf(phase);
    document.querySelectorAll("#phaseStepper .step").forEach((el, idx) => {
      el.classList.remove("active", "done");
      el.removeAttribute("aria-current");
      el.hidden = el.dataset.phase === "detail" && ["structure_only", "sitemap_only"].includes(crawlMode);
      if (["stopped", "error"].includes(status)) return;
      if (status === "completed" || phase === "done" || idx < phaseIdx) {
        el.classList.add("done");
      } else if (idx === phaseIdx && ["running", "pausing", "paused", "stopping"].includes(status)) {
        el.classList.add("active");
        el.setAttribute("aria-current", "step");
      }
    });
  }

  function updateProgress(percent) {
    els.progressTrack.hidden = percent == null;
    els.progressPctText.parentElement.hidden = percent == null;
    if (percent == null) {
      els.progressPctText.textContent = "—";
      els.progressFill.style.transform = "scaleX(0)";
      els.progressTrack.removeAttribute("aria-valuenow");
      els.progressTrack.setAttribute("aria-valuetext", "此快照未记录进度");
      return;
    }
    const value = Math.min(100, Math.max(0, Number(percent) || 0));
    els.progressPctText.textContent = `${Number(value.toFixed(1))}%`;
    els.progressFill.style.transform = `scaleX(${value / 100})`;
    els.progressTrack.setAttribute("aria-valuenow", String(value));
    els.progressTrack.removeAttribute("aria-valuetext");
  }

  function renderStats(stats, history = false) {
    const added = stats.cache_mode === "supplement" && stats.cached_before_urls > 0
      ? ` · 缓存 ${formatNumber(stats.cached_before_urls)} / 新增 ${formatNumber(stats.newly_added_urls)}` : "";
    const total = stats.discovered_urls ?? stats.total_unique_urls;
    els.tabUrlCount.textContent = els.kpiDiscovered.textContent = formatNumber(total);
    const coverage = stats.coverage_pct ?? (stats.requested_urls != null && total > 0
      ? 100 * stats.requested_urls / total : null);
    const coverageText = $("kpiCoverage");
    coverageText.hidden = !Number.isFinite(coverage) || !total;
    coverageText.textContent = coverageText.hidden ? "" : `请求覆盖率 ${Number(coverage.toFixed(2))}%（含失败）`;
    els.kpiSitemapSub.textContent = `Sitemap ${formatNumber(stats.sitemap_urls)}${added}`;
    els.kpiCrawled.textContent = formatNumber(stats.crawled_pages);
    els.kpiStructure.textContent = formatNumber(stats.structure_urls);
    els.kpiLevelsSub.textContent = [1, 2, 3].map(n => `L${n} ${formatNumber(stats[`l${n}_count`])}`).join(" · ");
    els.kpiDetail.textContent = formatNumber(stats.detail_urls);
    els.kpiHostsSub.textContent = `域名 ${formatNumber(stats.host_count)}`;
    els.kpiPending.textContent = formatNumber((stats.pending_structure || 0) + (stats.pending_detail || 0));
    els.kpiPendingSub.textContent = `结构 ${formatNumber(stats.pending_structure)} · 详情 ${formatNumber(stats.pending_detail)}`;
    els.kpiSpeed.textContent = history ? "—" : `${Number(stats.pages_per_sec || 0).toFixed(1)}/s`;
    els.kpiElapsedSub.textContent = history && stats.elapsed_seconds == null
      ? "历史快照" : `耗时 ${Number(stats.elapsed_seconds || 0).toFixed(1)}s`;
    const parts = [];
    if (stats.html_pages != null) parts.push(`HTML ${formatNumber(stats.html_pages)}`);
    if (stats.failed_pages != null) parts.push(`失败 ${formatNumber(stats.failed_pages)}`);
    els.kpiFailedSub.textContent = parts.join(" · ");
    const counts = {
      countUnqueued: stats.unqueued_urls,
      countSampled: stats.skipped_by_pattern_limit,
      countRobots: stats.skipped_robots,
      countJsIncomplete: stats.js_incomplete_pages,
      countRedirects: stats.redirect_urls,
    };
    for (const [id, count] of Object.entries(counts)) {
      $(id).textContent = formatNumber(count);
      $(id).parentElement.hidden = !count;
    }
    $("crawlBreakdown").classList.toggle("hidden", !Object.values(counts).some(Boolean));
  }

  function snapshotDataKey(snap) {
    if (!snap) return "";
    return [snap.task_id, snap.discovered_urls, snap.crawled_pages, snap.failed_pages, snap.status,
      snap.pending_structure, snap.pending_detail, snap.js_incomplete_pages, snap.skipped_by_pattern_limit,
      snap.unqueued_urls, snap.skipped_robots, snap.redirect_urls, snap.requested_this_run].join(":");
  }

  function renderSnapshot(snap, selectTask = false) {
    if (!snap) return;
    state.latestSnapshot = snap;
    state.taskId = snap.task_id;
    if (selectTask) {
      setHistoryRequest(null);
      state.viewingDomain = null;
      state.viewingDomainOverview = null;
      els.domainHistorySelect.value = "";
    }
    updateControlButtons(snap.status);
    if (state.viewingDomain) return;
    els.historyActionBar.classList.add("hidden");
    els.logHint.textContent = "按时间查看抓取、暂停和导出事件。";
    if (snap.status === "completed" && isLimited(snap.finish_reason)) {
      updateStepper("", "", snap.crawl_mode);
    } else {
      updateStepper(snap.phase, snap.status, snap.crawl_mode);
    }

    els.viewingDomainTag.classList.remove("hidden");
    els.viewingDomainTag.textContent = `output/${snap.domain_dir_name}/`;

    if (snap.adapter_name) {
      els.adapterBadge.classList.remove("hidden");
      els.adapterBadge.textContent = `适配器: ${snap.adapter_name}`;
    } else {
      els.adapterBadge.classList.add("hidden");
    }

    const pausedHint = snap.status === "paused" ? "（已暂停，可随时继续）" : snap.status === "stopping" ? "（正在收尾导出…）" : "";
    const cacheHint = snap.cache_mode === "new" ? "独立任务" : snap.cache_mode === "clear" ? "清除缓存重抓" : "基于缓存补充";
    const sampleHint = snap.crawl_mode === "two_phase"
      ? (snap.detail_per_pattern > 0 ? `详情 ${snap.detail_per_pattern}/模板` : "逐页验证") : "";
    const ended = ["stopped", "completed", "error"].includes(snap.status);
    els.phaseLabelText.textContent = ended
      ? FINISH_LABELS[snap.finish_reason] || STATUS_TEXT_MAP[snap.status]
      : `${snap.phase_label}${pausedHint}`;
    els.phaseContextText.textContent = [describeRun(snap), cacheHint, sampleHint, snap.scope_description].filter(Boolean).join(" · ");
    updateProgress(ended && isLimited(snap.finish_reason) ? null : snap.progress_pct);
    els.currentUrlText.textContent = snap.current_url || "-";

    renderStats(snap);
    els.exportDirFullPath.textContent = snap.output_dir || "-";
    renderFiles(snap.domain_dir_name, snap.exported_files || [], snap.split_domain_dirs || []);
    renderResultDownloadBanner(snap.domain_dir_name, snap.exported_files || [], {
      status: snap.status,
      finishReason: snap.finish_reason,
      preferredXlsx: snap.xlsx_filename,
      totalUrls: snap.discovered_urls,
    });

    showMonitorNotice(snap.status === "error" ? snap.error_message || "抓取失败，请查看运行日志。" : "");
  }

  function showMonitorNotice(message) {
    const notice = $("monitorNotice");
    if (notice.textContent !== message) notice.textContent = message;
    notice.hidden = !message;
  }

  // ---------------- Logs Rendering & Filtering ----------------

  function matchesLogFilter(entry) {
    const mode = els.logLevelFilter.value || "all";
    const lvl = (entry.level || "INFO").toUpperCase();
    if (mode === "warn_error" && lvl !== "WARN" && lvl !== "ERROR") return false;
    if (mode === "stage" && lvl !== "STAGE" && lvl !== "SUCCESS") return false;
    const kw = (els.logSearchInput.value || "").trim().toLowerCase();
    if (kw && !`${entry.timestamp} ${lvl} ${entry.message}`.toLowerCase().includes(kw)) return false;
    return true;
  }

  function createLogNode(entry) {
    const div = document.createElement("div");
    const lvl = entry.level || "INFO";
    div.className = `log-line log-${lvl}`;
    div.innerHTML = `<span class="log-ts">[${escapeHtml(entry.timestamp)}]</span><span>[${escapeHtml(lvl)}] ${escapeHtml(entry.message)}</span>`;
    return div;
  }

  function renderFilteredLogs() {
    els.logConsole.innerHTML = "";
    const filtered = state.logEntries.filter(matchesLogFilter);
    if (filtered.length === 0) {
      const empty = document.createElement("div");
      empty.className = "log-line log-INFO log-empty";
      empty.textContent = state.logEntries.length ? "当前筛选条件下无匹配日志。" : "暂无运行日志。";
      els.logConsole.appendChild(empty);
      return;
    }
    const frag = document.createDocumentFragment();
    filtered.slice(-500).forEach((entry) => frag.appendChild(createLogNode(entry)));
    els.logConsole.appendChild(frag);
    if (els.autoScrollLog.checked) {
      els.logConsole.scrollTop = els.logConsole.scrollHeight;
    }
  }

  function resetLogs() {
    state.logEntries = [];
    els.logConsole.innerHTML = "";
    els.tabLogCount.textContent = "0";
  }

  function appendLogEntry(entry) {
    state.logEntries.push(entry);
    if (state.logEntries.length > 600) {
      state.logEntries.shift();
    }
    els.tabLogCount.textContent = String(state.logEntries.length);
    if (!matchesLogFilter(entry)) {
      if (state.logEntries.length === 1) renderFilteredLogs();
      return;
    }
    els.logConsole.querySelector(".log-empty")?.remove();
    els.logConsole.appendChild(createLogNode(entry));
    if (els.logConsole.children.length > 500) {
      els.logConsole.removeChild(els.logConsole.firstChild);
    }
    if (els.autoScrollLog.checked) {
      els.logConsole.scrollTop = els.logConsole.scrollHeight;
    }
  }

  // ---------------- Structure Tree Rendering ----------------

  function renderStructureTree(tree) {
    const container = els.structureTreeContainer;
    if (state.viewingDomain) {
      // Saved overviews include the tree before the first refresh.
      state.results.tree.key = state.resultSource;
      state.results.tree.query = "";
    }
    if (!tree || !tree.nodes || tree.nodes.length === 0) {
      renderStructureTree._lastTree = tree;
      const waiting = !state.viewingDomain && ["running", "pausing"].includes(state.taskStatus);
      container.innerHTML = `<div class="empty-state">${waiting ? "正在发现站点栏目…" : "本次抓取暂无栏目结构，可在 URL 明细中查看已发现的页面。"}</div>`;
      return;
    }

    const htmlParts = tree.nodes.map((l1) => {
      const isExpanded = state.expandedL1.has(l1.name);
      const hasChildren = l1.children && l1.children.length > 0;
      const toggle = hasChildren
        ? `<button type="button" class="tree-toggle tree-disclosure" aria-expanded="${isExpanded}" aria-label="${isExpanded ? "折叠" : "展开"} ${escapeHtml(l1.name)}"><svg class="icon" aria-hidden="true"><use href="/static/icons.svg#chevron-right"></use></svg></button>`
        : '<span class="tree-toggle" aria-hidden="true"><svg class="icon"><use href="/static/icons.svg#folder"></use></svg></span>';
      const patterns = (l1.patterns || []).slice(0, 2).join(" | ");

      let childrenHtml = "";
      if (hasChildren && isExpanded) {
        const l2Html = l1.children
          .map((l2) => {
            let l3Html = "";
            if (l2.children && l2.children.length > 0) {
              l3Html =
                `<div class="tree-l3-list">` +
                l2.children
                  .map(
                    (l3) => `
                  <div class="tree-l3-row">
                    <strong>${escapeHtml(l3.name)}</strong>
                    <span class="tree-counts">总 ${l3.total} (结构 ${l3.structure_count} / 详细 ${l3.detail_count}) · ${l3.pct}%</span>
                    <span class="tree-pattern">${escapeHtml((l3.patterns || [])[0] || l3.sample_url)}</span>
                  </div>`
                  )
                  .join("") +
                `</div>`;
            }
            return `
              <div class="tree-l2-item">
                <div class="tree-row">
                  <span class="tree-name">${escapeHtml(l2.name)}</span>
                  <div class="tree-bar-wrap"><div class="tree-bar-fill" style="width:${Math.min(100, l2.pct)}%"></div></div>
                  <span class="tree-counts">总 ${formatNumber(l2.total)} (结构 ${l2.structure_count} / 详细 ${l2.detail_count}) · ${l2.pct}%</span>
                  <span class="tree-pattern" title="${escapeHtml((l2.patterns || []).join(" | "))}">${escapeHtml((l2.patterns || [])[0] || "")}</span>
                  <button class="tree-filter-btn" type="button" data-filter-l1="${escapeHtml(l1.name)}" data-filter-l2="${escapeHtml(l2.name)}">查看明细</button>
                </div>
                ${l3Html}
              </div>`;
          })
          .join("");
        childrenHtml = `<div class="tree-children">${l2Html}</div>`;
      }

      return `
        <div class="tree-node tree-l1">
          <div class="tree-row" data-toggle-l1="${escapeHtml(l1.name)}">
            ${toggle}
            <span class="tree-name">${escapeHtml(l1.name)}</span>
            <div class="tree-bar-wrap"><div class="tree-bar-fill" style="width:${Math.min(100, l1.pct)}%"></div></div>
            <span class="tree-counts">
              总 <strong>${formatNumber(l1.total)}</strong>
              (结构 ${formatNumber(l1.structure_count)} / 详细 ${formatNumber(l1.detail_count)}) · ${l1.pct}%
            </span>
            <span class="tree-pattern" title="${escapeHtml(patterns)}">${escapeHtml(patterns || l1.sample_url)}</span>
            <button class="tree-filter-btn" type="button" data-filter-l1="${escapeHtml(l1.name)}">查看明细</button>
          </div>
          ${childrenHtml}
        </div>`;
    });

    container.innerHTML = htmlParts.join("");

    container.querySelectorAll("[data-toggle-l1]").forEach((row) => {
      row.addEventListener("click", (e) => {
        if (!row.querySelector(".tree-disclosure") || e.target.closest("[data-filter-l1]")) return;
        const name = row.dataset.toggleL1;
        if (state.expandedL1.has(name)) {
          state.expandedL1.delete(name);
        } else {
          state.expandedL1.add(name);
        }
        const restoreFocus = row.contains(document.activeElement);
        renderStructureTree(tree);
        if (restoreFocus) {
          container.querySelector(`[data-toggle-l1="${CSS.escape(name)}"] .tree-disclosure`)?.focus();
        }
      });
    });

    container.querySelectorAll("[data-filter-l1]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        els.filterL1.value = btn.dataset.filterL1 || "";
        els.filterL2.value = btn.dataset.filterL2 || "";
        state.page = 1;
        switchTab("urls");
        refreshUrlsTable(true);
      });
    });

    renderStructureTree._lastTree = tree;
  }

  // ---------------- URLs Table Rendering ----------------

  const QUEUE_LABELS = {
    pending: "队列待抓", in_progress: "抓取中", unqueued: "未入队", skipped: "robots 跳过",
    skipped_pattern_limit: "抽样跳过", skipped_depth: "超过深度", skipped_mode: "模式跳过",
  };
  const SKIP_REASONS = {
    robots: "robots.txt 访问限制", pattern_limit: "已达详情页模板抽样上限",
    depth_limit: "超过抓取深度", mode: "当前模式不访问此类页面", out_of_scope: "超出抓取范围",
  };
  const JS_LABELS = {
    passed: "渲染成功", failed: "渲染失败", warning: "渲染不完整",
    skipped: "未能渲染", off: "已关闭", no_script: "未检测到脚本", not_needed: "无需渲染",
  };

  function renderUrlState(item) {
    let queue = QUEUE_LABELS[item.queue_status];
    if (item.queue_status === "unqueued" && item.is_crawled) queue = "";
    if (item.skip_reason === "out_of_scope") queue = "范围限制";
    const status = Number(item.http_status);
    const original = Number(item.original_status);
    const labels = [];
    const failed = item.is_crawled === -1 || status >= 400 || item.queue_status === "failed";
    if (queue) labels.push(`<span class="pill pill-pending">${escapeHtml(queue)}</span>`);
    if (status || failed) {
      const prefix = original >= 300 && original < 400 && original !== status ? `${original} → ` : "";
      const kind = failed ? "err" : status >= 300 ? "warn" : "ok";
      const label = queue ? "上次 " : "";
      labels.push(`<span class="pill pill-${kind}">${label}${prefix}${status || "ERR"}</span>`);
    } else if (!queue) {
      labels.push(`<span class="pill pill-pending">${item.is_crawled === 1 ? "API" : "仅发现"}</span>`);
    }
    if (["failed", "warning", "skipped"].includes(item.js_status)) {
      labels.push(`<span class="pill pill-warn">JS ${JS_LABELS[item.js_status]}</span>`);
    }
    return labels.join("");
  }

  function decodeJson(value) {
    if (!value || typeof value !== "string") return value;
    try { return JSON.parse(value); } catch (_) { return null; }
  }

  function renderUrlEvidence(item, expanded) {
    const rows = [];
    const add = (name, value) => {
      if (value == null || value === "") return;
      rows.push(`<dt>${escapeHtml(name)}</dt><dd>${escapeHtml(value)}</dd>`);
    };
    add("来源页", item.parent_url);
    add("内容类型", item.content_type);
    add("首次响应", item.original_status || "");
    const hops = decodeJson(item.redirect_chain);
    if (Array.isArray(hops)) {
      for (const hop of hops) {
        if (hop?.to) add(`跳转 ${hop.status_code || ""}`, hop.to);
      }
    }
    if (item.final_url && item.final_url !== item.url) add("最终地址", item.final_url);
    add("Canonical", item.canonical_url);
    const seo = decodeJson(item.extra_json)?.seo;
    add("原始 H1", seo?.h1);
    add("页面描述", seo?.description);
    add("Meta robots", seo?.meta_robots);
    if (Array.isArray(seo?.schema_types)) add("Schema 类型", seo.schema_types.join("、"));
    if (Array.isArray(seo?.hreflang)) {
      for (const alternate of seo.hreflang) {
        if (alternate?.href) add(`hreflang ${alternate.lang || ""}`, alternate.href);
      }
    }
    add("JS 状态", JS_LABELS[item.js_status] || item.js_status);
    add("JS 异常", item.js_error);
    add("渲染后标题", item.rendered_title);
    add("渲染后 H1", item.rendered_h1);
    add("渲染后规范页", item.rendered_canonical);
    if (item.rendered_body_length || ["passed", "warning"].includes(item.js_status)) {
      add("渲染后正文", `${formatNumber(item.rendered_body_length)} 字符`);
    }
    add("正文指纹", item.content_hash);
    if (!rows.length) return "";
    return `<details class="url-evidence" data-url="${escapeHtml(item.url)}"${expanded ? " open" : ""}>
      <summary>抓取详情</summary><dl>${rows.join("")}</dl></details>`;
  }

  function renderUrlsTable(data) {
    state.totalUrls = data.total || 0;
    const items = data.items || [];
    const totalPages = Math.max(1, Math.ceil(state.totalUrls / state.pageSize));
    if (state.page > totalPages) state.page = totalPages;

    els.paginationInfo.textContent = `筛选命中 ${formatNumber(state.totalUrls)} 条 URL`;
    els.pageIndicator.textContent = `第 ${state.page} / ${totalPages} 页`;
    els.btnPrevPage.disabled = state.page <= 1;
    els.btnNextPage.disabled = state.page >= totalPages;

    if (items.length === 0) {
      const filtered = [els.filterSearch, els.filterCrawlState, els.filterPhase, els.filterPageType, els.filterL1, els.filterL2]
        .some(field => field.value.trim());
      els.urlsTableBody.innerHTML = `<tr><td colspan="7" class="empty-cell">${filtered ? "没有匹配的 URL，请调整或重置筛选条件。" : "尚未发现 URL。"}</td></tr>`;
      return;
    }

    const openRows = new Set(Array.from(els.urlsTableBody.querySelectorAll("details[open]"), el => el.dataset.url));
    els.urlsTableBody.innerHTML = items
      .map((item) => {
        const phaseCls = item.phase === "structure" ? "pill-structure" : "pill-detail";
        const phaseTxt = item.phase === "structure" ? "主结构" : "详情阶段";
        const levels = [item.l1, item.l2, item.l3].filter(Boolean).join(" / ") || "-";
        const reason = SKIP_REASONS[item.skip_reason] || item.skip_reason;
        const errBlock = item.error_msg ? `<div class="url-cell-err">${escapeHtml(item.error_msg)}</div>` : "";
        return `
          <tr>
            <td>
              <a class="url-cell-link" href="${escapeHtml(item.url)}" target="_blank" rel="noopener">${escapeHtml(item.url)}</a>
              ${item.title ? `<div class="url-cell-title">${escapeHtml(item.title)}</div>` : ""}
              ${reason ? `<div class="url-cell-title">${escapeHtml(reason)}</div>` : ""}
              ${errBlock}
              <div><a class="url-simulate" href="/crawler-test?url=${encodeURIComponent(item.url)}">爬虫模拟</a></div>
              ${renderUrlEvidence(item, openRows.has(item.url))}
            </td>
            <td data-label="状态"><div class="url-status">${renderUrlState(item)}</div></td>
            <td data-label="阶段"><span class="pill ${phaseCls}">${phaseTxt}</span></td>
            <td data-label="类型"><span class="pill pill-type">${item.is_pagination ? "分页" : escapeHtml(item.page_type)}</span></td>
            <td data-label="栏目">${escapeHtml(levels)}</td>
            <td data-label="深度">${item.depth}</td>
            <td data-label="来源"><code>${escapeHtml(item.sources || "-")}</code></td>
          </tr>`;
      })
      .join("");
  }

  // ---------------- Export Files Rendering ----------------

  const FILE_DESC = {
    "summary.csv": "全站概览 + 一/二/三级栏目汇总 + URL 明细 (UTF-8-SIG)",
    "urls.csv": "结构化全量 URL 数据表 (含层级、状态、标题、Canonical、错误)",
    "urls.txt": "纯文本去重 URL 列表（每行一个）",
    "summary.json": "结构化 JSON 统计汇总元数据",
    "structure_tree.json": "站点一级/二级/三级主结构树 JSON",
    "site_urls.db": "SQLite 持久化数据库（含断点续传队列）",
    "crawl.log": "完整抓取过程运行日志",
  };

  function describeFile(fname) {
    if (fname.endsWith("summary.xlsx")) {
      return "可视化三 Sheet 汇总 Excel（概览仪表盘+图表 / 栏目结构汇总 / URL明细）";
    }
    return FILE_DESC[fname] || "导出文件";
  }

  function renderFiles(domainName, files, splitDirs = []) {
    els.tabFileCount.textContent = String(files.length);

    if (splitDirs && splitDirs.length > 0) {
      els.splitDomainsNotice.classList.remove("hidden");
      els.splitDomainsNotice.textContent = `已按单域名额外拆分导出 ${splitDirs.length} 个独立目录：${splitDirs.join(", ")}`;
    } else {
      els.splitDomainsNotice.classList.add("hidden");
    }

    if (!domainName || !files || files.length === 0) {
      els.filesGrid.innerHTML = `<div class="empty-state">${state.viewingDomain ? "这条历史记录暂无导出文件。" : "任务暂停或完成后会生成报告，也可选择「立即导出」。"}</div>`;
      return;
    }

    els.filesGrid.innerHTML = files
      .map((f) => {
        const dlUrl = `/api/domains/${encodeURIComponent(domainName)}/download/${encodeURIComponent(f.name)}`;
        const isXlsx = f.name.endsWith("summary.xlsx");
        return `
          <div class="file-card${isXlsx ? " file-card-xlsx" : ""}">
            <div>
              <div class="file-name">${escapeHtml(f.name)}</div>
              <div class="file-meta">${escapeHtml(describeFile(f.name))} · ${formatBytes(f.size_bytes)}</div>
            </div>
            <a class="btn ${isXlsx ? "btn-primary" : "btn-secondary"} btn-sm" href="${dlUrl}" download>下载</a>
          </div>`;
      })
      .join("");
  }

  // ---------------- Data Refresh (Active Tab & Dirty-Key Throttled) ----------------

  function showResultError() {
    const message = state.results[state.activeTab]?.error;
    $("resultsError").hidden = !message;
    $("resultsErrorText").textContent = message || "";
  }

  function syncResultSource() {
    const source = state.viewingDomain ? `domain:${state.viewingDomain}` : state.taskId || "";
    if (source === state.resultSource) return;
    state.resultSource = source;
    // Switching tasks invalidates pending requests, even if we switch straight back.
    state.results = { tree: {}, urls: {} };
    renderStructureTree._lastTree = null;
    els.structureTreeContainer.removeAttribute("aria-busy");
    els.urlsTableBody.removeAttribute("aria-busy");
    state.page = 1;
    state.totalUrls = 0;
    els.paginationInfo.textContent = "共 0 条";
    els.pageIndicator.textContent = "第 1 / 1 页";
    els.btnPrevPage.disabled = els.btnNextPage.disabled = true;
    showResultError();
  }

  function resultPlaceholder(tab, message) {
    if (tab === "tree") {
      els.structureTreeContainer.innerHTML = `<div class="empty-state">${message}</div>`;
    } else {
      els.urlsTableBody.innerHTML = `<tr><td colspan="7" class="empty-cell">${message}</td></tr>`;
      els.btnPrevPage.disabled = els.btnNextPage.disabled = true;
      els.pageIndicator.textContent = "";
      els.paginationInfo.textContent = "";
    }
  }

  async function refreshResult(tab, force, query = "") {
    const domain = state.viewingDomain;
    if (!domain && !state.taskId) return;
    const view = state.results[tab];
    const isTree = tab === "tree";
    const key = domain ? state.resultSource : snapshotDataKey(state.latestSnapshot);
    const sameQuery = view.query === query;
    if (!force && sameQuery && (view.request || (!domain && !view.error && view.key === key))) return;

    const request = Symbol();
    view.request = request;
    const isCurrent = () => state.results[tab] === view && view.request === request;
    const target = isTree ? els.structureTreeContainer : els.urlsTableBody;
    const label = isTree ? "结构树" : "URL 明细";
    const endpoint = domain
      ? `/api/domains/${encodeURIComponent(domain)}/${isTree ? "overview" : "urls"}`
      : `/api/tasks/${encodeURIComponent(state.taskId)}/${tab}`;

    // Preserve existing rows and disclosure state on background refreshes only.
    if (!sameQuery) view.key = null;
    view.query = query;
    if (!view.key) resultPlaceholder(tab, `正在加载${label}…`);
    target.setAttribute("aria-busy", "true");
    if (force) {
      view.error = "";
      showResultError();
    }
    try {
      const res = await apiFetch(endpoint + query);
      if (!isCurrent()) return;
      if (isTree) {
        renderStructureTree(res.tree);
      } else {
        const last = Math.max(1, Math.ceil(res.total / state.pageSize));
        if (state.page > last) {
          state.page = last;
          return refreshUrlsTable(true);
        }
        renderUrlsTable(res);
      }
      view.key = key;
      view.error = "";
    } catch (err) {
      if (!isCurrent()) return;
      if (!view.key) resultPlaceholder(tab, `暂时无法显示${label}。`);
      view.error = `${label}${view.key ? "刷新失败，仍显示上次结果" : "加载失败"}。${err.message}`;
    } finally {
      if (isCurrent()) {
        view.request = null;
        target.removeAttribute("aria-busy");
        showResultError();
      }
    }
  }

  function refreshTree(force = false) {
    return refreshResult("tree", force);
  }

  function refreshUrlsTable(force = false) {
    const params = new URLSearchParams({
      page: String(state.page),
      page_size: String(state.pageSize),
      search: els.filterSearch.value.trim(),
      crawl_state: els.filterCrawlState.value,
      phase: els.filterPhase.value,
      page_type: els.filterPageType.value,
      l1: els.filterL1.value.trim(),
      l2: els.filterL2.value.trim(),
    });
    return refreshResult("urls", force, `?${params}`);
  }

  const scopeLabels = { root: "根目录", subdomain: "跨子域名", subpath: "子目录" };

  function renderRecentTasks(domains) {
    // The same most-recent-first list feeds the full history selector.
    $("recentTasks").innerHTML = domains.slice(0, 4).map((task) => {
      const name = (task.entry_url || task.domain).replace(/^https?:\/\//i, "");
      const date = Date.parse(task.exported_at);
      const time = Number.isNaN(date) ? "" : new Date(date).toLocaleString("zh-CN", {
        year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
      });
      const detail = [task.legacy_subpath_folder ? "旧域名归档" : scopeLabels[task.scope], time].filter(Boolean);
      return `<button type="button" data-domain="${escapeHtml(task.domain)}" title="${escapeHtml(task.domain)}">
        <svg class="icon" aria-hidden="true"><use href="/static/icons.svg#globe"/></svg>
        <span class="recent-identity"><strong>${escapeHtml(name)}</strong><small>${escapeHtml(detail.join(" · ") || task.domain)}</small></span>
        <span class="recent-count">${task.exported_at || task.total_unique_urls ? formatNumber(task.total_unique_urls) + " URL" : "未导出"}</span>
        <svg class="icon" aria-hidden="true"><use href="/static/icons.svg#chevron-right"/></svg>
      </button>`;
    }).join("");
    $("recentMessage").textContent = domains.length ? "" : "还没有任务，首次抓取后可在这里查看报告。";
    $("retryHistory").hidden = true;
  }

  async function refreshDomainHistory() {
    $("retryHistory").disabled = true;
    try {
      const res = await apiFetch("/api/domains");
      renderRecentTasks(res.domains);
      const currentVal = els.domainHistorySelect.value;
      els.domainHistorySelect.innerHTML =
        `<option value="">历史任务（${res.domains.length}）</option>` +
        res.domains
          .map(
            (d) =>
              `<option value="${escapeHtml(d.domain)}">${d.legacy_subpath_folder ? "旧域名归档 · " : ""}${escapeHtml(d.entry_url || d.domain)} · ${escapeHtml(d.exported_at || d.domain)} · ${formatNumber(d.total_unique_urls)} URLs</option>`
          )
          .join("");
      if (currentVal && res.domains.some((d) => d.domain === currentVal)) {
        els.domainHistorySelect.value = currentVal;
      } else {
        els.domainHistorySelect.value = "";
      }
    } catch (_) {
      if (!$("recentTasks").childElementCount) {
        $("recentMessage").textContent = "无法读取历史任务。";
        $("retryHistory").hidden = false;
      }
    } finally {
      $("retryHistory").disabled = false;
    }
  }

  // ---------------- SSE Real-Time Connection ----------------

  function disconnectStream() {
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    clearInterval(state.pollTimer);
    state.pollTimer = null;
    clearInterval(state.refreshTimer);
  }

  function connectTaskStream(taskId) {
    disconnectStream();
    state.taskId = taskId;

    // Only refresh the currently visible result tab when counts actually change
    state.refreshTimer = setInterval(() => {
      if (!els.autoRefreshResults.checked || state.viewingDomain) return;
      if (!["running", "pausing", "stopping"].includes(state.taskStatus)) return;
      if (state.activeTab === "tree") {
        refreshTree(false);
      } else if (state.activeTab === "urls") {
        refreshUrlsTable(false);
      }
    }, 2200);

    if (window.EventSource) {
      const es = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/stream`);
      state.sse = es;

      es.addEventListener("snapshot", (ev) => {
        if (state.sse !== es) return;
        const snap = JSON.parse(ev.data);
        renderSnapshot(snap);
        if (["completed", "stopped", "error"].includes(snap.status)) {
          refreshTree(true);
          refreshUrlsTable(true);
          refreshDomainHistory();
          updateScopePreview();
          disconnectStream();
        }
      });

      es.addEventListener("logs_init", (ev) => {
        if (state.taskId !== taskId) return;
        const payload = JSON.parse(ev.data);
        resetLogs();
        (payload.logs || []).forEach((item) => state.logEntries.push(item));
        els.tabLogCount.textContent = String(state.logEntries.length);
        renderFilteredLogs();
      });

      es.addEventListener("log", (ev) => {
        if (state.taskId === taskId) appendLogEntry(JSON.parse(ev.data));
      });

      es.onerror = () => {
        if (state.sse !== es) return;
        if (["completed", "stopped", "error"].includes(state.taskStatus)) {
          disconnectStream();
          return;
        }
        es.close();
        state.sse = null;
        startFallbackPolling(taskId);
      };
    } else {
      startFallbackPolling(taskId);
    }
  }

  function startFallbackPolling(taskId) {
    clearInterval(state.pollTimer);
    const timer = setInterval(async () => {
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}/status`);
        if (state.pollTimer !== timer || state.taskId !== taskId) return;
        renderSnapshot(res.task);
        if (["completed", "stopped", "error"].includes(res.task.status)) {
          refreshTree(true);
          refreshUrlsTable(true);
          refreshDomainHistory();
          updateScopePreview();
          disconnectStream();
        }
      } catch (_) {
        if (state.pollTimer === timer && state.taskId === taskId && !state.viewingDomain) {
          showMonitorNotice("进度同步中断，正在重连。下方显示的是上次同步的数据。");
        }
      }
    }, 1500);
    state.pollTimer = timer;
  }

  // ---------------- Task Actions ----------------

  async function handleStart(cacheMode = selectedCacheMode(), cacheDir = "") {
    if (els.btnStart.disabled || !state.scopedTaskFolders) return;
    const url = els.targetUrl.value.trim();
    if (!url) {
      setTargetError("请先输入目标网址。");
      els.targetUrl.focus();
      return;
    }

    for (const field of document.querySelectorAll(".params-grid input[type=number]:enabled")) {
      if (field.value === "" || !field.checkValidity() || !Number.isSafeInteger(field.valueAsNumber)) {
        $("advancedSettings").open = true;
        field.focus();
        showToast(`请为「${field.labels[0].firstChild.textContent.trim()}」填写有效整数`, "error");
        return;
      }
    }
    const crawlMode = els.crawlMode.value;
    const detailPerPattern = crawlMode === "two_phase" ? Math.max(0, Number(els.detailPerPattern.value || 0)) : 0;

    const payload = {
      url,
      scope: getSelectedScope(),
      custom_subpath: getSelectedScope() === "subpath" ? els.customSubpath.value.trim() : "",
      cache_dir: cacheDir || (cacheMode !== "new" ? state.previewCacheDir : ""),
      crawl_mode: crawlMode,
      structure_max_depth: Number(els.structureMaxDepth.value || 2),
      max_depth: Number(els.maxDepth.value || 5),
      max_pages: Number(els.maxPages.value || 0),
      max_sitemaps: Number(els.maxSitemaps.value || 80),
      max_adapter_urls: Number(els.maxAdapterUrls.value || 0),
      detail_per_pattern: detailPerPattern,
      workers: Number(els.workers.value || 6),
      delay: state.config?.default_delay ?? 0.2,
      use_sitemap: els.useSitemap.checked,
      discover_js_links: els.discoverJsLinks.checked,
      js_render_mode: els.discoverJsLinks.checked ? els.jsRenderMode.value : "off",
      ignore_query_params: els.ignoreQuery.checked,
      respect_robots: els.respectRobots.checked,
      enable_site_adapters: els.enableAdapters.checked,
      split_subdomain_output: els.splitSubdomains.checked,
      cache_mode: cacheMode,
      reset_progress: cacheMode === "clear",
    };

    try {
      state.starting = true;
      updateControlButtons(state.taskStatus);
      setTargetError();
      const res = await apiFetch("/api/tasks/start", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      resetLogs();
      state.expandedL1.clear();
      renderSnapshot(res.task, true);
      connectTaskStream(res.task.task_id);
      refreshTree(true);
      refreshUrlsTable(true);
      showToast("已开始抓取。", "success", 2200);
    } catch (err) {
      if (err.status === 400 && url === els.targetUrl.value.trim()) {
        setTargetError(err.message);
        els.targetUrl.focus();
      } else {
        showToast(err.message, "error", 6000);
      }
    } finally {
      state.starting = false;
      updateControlButtons(state.taskStatus);
    }
  }

  async function handlePauseOrResume() {
    if (!state.taskId || state.taskStatus === "stopping") return;
    try {
      if (state.taskStatus === "paused") {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.taskId)}/resume`, { method: "POST" });
        renderSnapshot(res.task);
        showToast("已继续抓取任务", "success");
      } else if (state.taskStatus === "running") {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.taskId)}/pause`, { method: "POST" });
        renderSnapshot(res.task);
        showToast("已发送暂停指令，正在安全暂停并保存当前进度...", "info");
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  async function handleStop() {
    if (!state.taskId || state.taskStatus === "stopping") return;
    try {
      els.btnStop.disabled = true;
      const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.taskId)}/stop`, { method: "POST" });
      renderSnapshot(res.task);
      showToast("正在停止并导出已采集的全部结果...", "info");
    } catch (err) {
      updateControlButtons(state.taskStatus);
      showToast(err.message, "error");
    }
  }

  async function handleExportNow() {
    if (!state.taskId) return;
    try {
      els.btnExportNow.disabled = true;
      const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.taskId)}/export`, { method: "POST" });
      renderSnapshot(res.task);
      refreshDomainHistory();
      switchTab("files");
      showToast(`已成功导出报表至 ${res.export.output_dir}`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      els.btnExportNow.disabled = false;
    }
  }

  function setHistoryRequest(request) {
    state.historyRequest = request;
    if (request) els.domainHistorySelect.setAttribute("aria-busy", "true");
    else els.domainHistorySelect.removeAttribute("aria-busy");
  }

  async function loadSavedDomain(domain) {
    if (!domain) return;
    const request = Symbol();
    setHistoryRequest(request);
    const isCurrent = () => request === state.historyRequest && els.domainHistorySelect.value === domain;
    try {
      const res = await apiFetch(`/api/domains/${encodeURIComponent(domain)}/overview`);
      if (!isCurrent()) return;
      state.viewingDomain = domain;
      state.viewingDomainOverview = res;
      state.page = 1;
      state.expandedL1.clear();

      const st = res.stats || {};
      const sum = res.summary || {};
      const meta = res.meta || {};
      const entryUrl = meta.entry_url || sum.entry_url || `https://${domain}/`;
      const savedScope = meta.scope || sum.scope || "root";
      const total = st.discovered_urls ?? sum.total_unique_urls ?? 0;
      updateControlButtons(state.taskStatus);
      els.adapterBadge.classList.toggle("hidden", !sum.adapter_name);
      els.adapterBadge.textContent = sum.adapter_name ? `适配器: ${sum.adapter_name}` : "";
      els.logHint.textContent = "历史站点的完整日志可在「导出文件」中下载 crawl.log。此处显示当前任务的实时日志。";

      showMonitorNotice("");
      els.historyActionBar.classList.remove("hidden");
      els.historyActionTitle.textContent = `已爬取站点：${domain}（缓存 ${formatNumber(total)} 条 URL）`;
      els.historyActionDesc.textContent = res.legacy_subpath_folder
        ? `${entryUrl} · 旧域名归档，续抓和重抓将使用对应的子目录任务。`
        : `${entryUrl} · ${scopeLabels[savedScope] || savedScope}`;

      els.viewingDomainTag.classList.remove("hidden");
      els.viewingDomainTag.textContent = `output/${domain}/`;
      // A resumed task may have newer database metadata than its last exported report.
      const finish = meta.finish_reason ?? sum.finish_reason;
      const lastStatus = meta.last_status || sum.export_reason;
      const completed = lastStatus === "completed" && ["exhausted", "structure_only", "sitemap_only"].includes(finish);
      const historyStatus = FINISH_LABELS[finish] || ({ stopped: "已手动停止", paused: "已暂停", error: "任务执行出错" })[lastStatus];
      els.phaseLabelText.textContent = ["历史快照", historyStatus].filter(Boolean).join(" · ");
      const run = { ...sum, ...meta.request, ...meta };
      els.phaseContextText.textContent = [describeRun(run), `output/${domain}/`].filter(Boolean).join(" · ");
      updateProgress(completed ? 100 : null);
      updateStepper(completed ? "done" : "", completed ? "completed" : "", run.crawl_mode);
      els.currentUrlText.textContent = entryUrl;

      renderStats(st.discovered_urls == null ? sum : { ...sum, ...st, coverage_pct: st.coverage_pct }, true);
      els.exportDirFullPath.textContent = res.output_dir;

      renderStructureTree(res.tree);
      renderFiles(domain, res.files || []);
      renderResultDownloadBanner(domain, res.files || [], {
        status: "history",
        preferredXlsx: sum.xlsx_filename || "",
        totalUrls: total,
      });
      await refreshUrlsTable(true);
      return isCurrent();
    } catch (err) {
      if (!isCurrent()) return;
      els.domainHistorySelect.value = state.viewingDomain || "";
      showToast(`无法打开历史任务。${err.message}`, "error");
    } finally {
      if (request === state.historyRequest) setHistoryRequest(null);
    }
  }

  function returnToCurrentTask() {
    setHistoryRequest(null);
    if (!state.latestSnapshot) {
      state.viewingDomain = null;
      state.viewingDomainOverview = null;
      els.domainHistorySelect.value = "";
      els.historyActionBar.classList.add("hidden");
      els.resultDownloadBanner.classList.add("hidden");
      els.viewingDomainTag.classList.add("hidden");
      els.structureTreeContainer.innerHTML = '<div class="empty-state">开始抓取或打开历史任务，即可查看站点结构。</div>';
      els.urlsTableBody.innerHTML = '<tr><td colspan="7" class="empty-cell">暂无 URL 数据</td></tr>';
      els.filesGrid.innerHTML = '<div class="empty-state">任务暂停、完成或手动导出后，可在这里下载文件。</div>';
      els.phaseLabelText.textContent = "等待抓取任务";
      els.phaseContextText.textContent = "";
      els.currentUrlText.textContent = "—";
      els.exportDirFullPath.textContent = "—";
      els.splitDomainsNotice.classList.add("hidden");
      els.logHint.textContent = "按时间查看抓取、暂停和导出事件。";
      els.adapterBadge.classList.add("hidden");
      updateProgress(0);
      updateStepper("", "idle");
      renderStats({ failed_pages: 0 });
      els.tabFileCount.textContent = "0";
      updateControlButtons("idle");
      return;
    }
    state.page = 1;
    state.expandedL1.clear();
    renderSnapshot(state.latestSnapshot, true);
    refreshTree(true);
    refreshUrlsTable(true);
  }

  async function triggerHistoryCrawl(cacheMode) {
    const ov = state.viewingDomainOverview;
    if (!ov) return;
    const sum = ov.summary || {};
    const meta = ov.meta || {};
    const entryUrl = meta.entry_url || sum.entry_url || `https://${ov.domain}/`;
    const savedScope = meta.scope || sum.scope || "root";

    els.targetUrl.value = entryUrl;
    if (typeof meta.request?.ignore_query_params === "boolean") {
      els.ignoreQuery.checked = meta.request.ignore_query_params;
    } else if (entryUrl.includes("?")) {
      els.ignoreQuery.checked = false;
    }
    syncDiscoveryLimits();
    setSelectedScope(savedScope);
    const savedPrefix = meta.request?.custom_subpath || "";
    state.manualSubpath = Boolean(savedPrefix);
    els.customSubpath.value = savedPrefix || sum.subpath_prefix || "";
    await handleStart(cacheMode, ov.domain);
  }

  async function handleHistoryRegenExcel() {
    const domain = state.viewingDomain;
    if (!domain) return;
    try {
      els.btnHistoryRegenExcel.disabled = true;
      const res = await apiFetch(`/api/domains/${encodeURIComponent(domain)}/regenerate-summary`, { method: "POST" });
      await loadSavedDomain(domain);
      await refreshDomainHistory();
      switchTab("files");
      showToast(`已重新生成带图表汇总表格：${res.export.xlsx_filename || "summary.csv"}`, "success", 5000);
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      els.btnHistoryRegenExcel.disabled = false;
    }
  }

  function confirmHistoryDeletion(domain) {
    const dialog = $("confirmDialog");
    const directory = `output/${domain}/`;
    if (typeof dialog.showModal !== "function") {
      return window.confirm(`确认永久删除历史任务目录 ${directory} 及其全部数据库和导出报告？此操作不可撤销。`);
    }
    $("confirmDirectory").textContent = directory;
    dialog.returnValue = "";
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "delete"), { once: true });
      dialog.showModal();
    });
  }

  async function handleHistoryDelete() {
    const domain = state.viewingDomain;
    if (!domain) return;
    if (!(await confirmHistoryDeletion(domain)) || state.viewingDomain !== domain || els.btnHistoryDelete.disabled) return;
    try {
      els.btnHistoryDelete.disabled = true;
      await apiFetch(`/api/domains/${encodeURIComponent(domain)}`, { method: "DELETE" });
      if (state.latestSnapshot?.domain_dir_name === domain) {
        state.latestSnapshot = null;
        state.taskId = null;
      }
      await refreshDomainHistory();
      returnToCurrentTask();
      updateScopePreview();
      showToast(`已删除历史任务目录 output/${domain}/`, "success");
    } catch (err) {
      showToast(err.message, "error");
      updateControlButtons(state.taskStatus);
    }
  }

  async function handleAuthLogin() {
    if (els.btnAuthLogin.disabled) return;
    const token = (els.authTokenInput.value || "").trim();
    if (!token) {
      showToast("请输入访问令牌", "error");
      els.authTokenInput.focus();
      return;
    }
    try {
      els.btnAuthLogin.disabled = true;
      await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      els.authTokenInput.value = "";
      els.authBanner.classList.add("hidden");
      showToast("身份验证成功", "success");
      await loadInitialData();
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      els.btnAuthLogin.disabled = false;
    }
  }

  // ---------------- Tabs & Event Bindings ----------------

  function switchTab(tabName) {
    state.activeTab = tabName;
    showResultError();
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const selected = btn.dataset.tab === tabName;
      btn.classList.toggle("active", selected);
      btn.setAttribute("aria-selected", String(selected));
      btn.tabIndex = selected ? 0 : -1;
      if (selected) btn.focus();
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      const selected = panel.id === `tab-${tabName}`;
      panel.classList.toggle("active", selected);
      panel.hidden = !selected;
    });
    if (tabName === "tree") {
      refreshTree(false);
    } else if (tabName === "urls") {
      refreshUrlsTable(false);
    }
  }

  function bindEvents() {
    $("btnRetryInit").addEventListener("click", loadInitialData);
    $("btnRetryResults").addEventListener("click", () => {
      if (state.activeTab === "tree") refreshTree(true);
      if (state.activeTab === "urls") refreshUrlsTable(true);
    });
    els.btnAuthLogin.addEventListener("click", handleAuthLogin);
    els.authTokenInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") handleAuthLogin();
    });

    document.querySelectorAll('input[name="crawlScope"]').forEach((radio) => {
      radio.addEventListener("change", () => setSelectedScope(radio.value));
    });

    els.crawlMode.addEventListener("change", syncDetailPerPatternField);
    els.btnSample.addEventListener("click", () => applySamplingPreset(10));
    els.btnVerify.addEventListener("click", () => applySamplingPreset(0));
    for (const field of [els.useSitemap, els.enableAdapters, els.ignoreQuery]) {
      field.addEventListener("change", syncDiscoveryLimits);
    }
    els.ignoreQuery.addEventListener("change", scheduleScopePreview);
    els.detailPerPattern.addEventListener("input", () => {
      if (!els.detailPerPattern.disabled) {
        const val = Number(els.detailPerPattern.value);
        if (!Number.isNaN(val) && val >= 0) {
          state.savedDetailPerPattern = val;
        }
      }
      updateSettingsSummary();
    });
    els.discoverJsLinks.addEventListener("change", syncJsRenderModeField);
    els.workers.addEventListener("input", updateSettingsSummary);
    document.querySelectorAll('input[name="cacheMode"]').forEach((radio) => {
      radio.addEventListener("change", scheduleScopePreview);
    });
    els.maxPages.addEventListener("input", updateSettingsSummary);

    // History quick action buttons
    els.btnHistorySupplement.addEventListener("click", () => triggerHistoryCrawl("supplement"));
    els.btnHistoryClearRecrawl.addEventListener("click", () => triggerHistoryCrawl("clear"));
    els.btnHistoryRegenExcel.addEventListener("click", handleHistoryRegenExcel);
    els.btnHistoryDelete.addEventListener("click", handleHistoryDelete);
    els.btnJumpToFiles.addEventListener("click", () => switchTab("files"));

    els.targetUrl.addEventListener("input", () => {
      state.manualSubpath = false;
      els.customSubpath.value = "";
      els.urlMetaStrip.classList.add("hidden");
      els.outputFolderPath.textContent = "输入网址后显示保存路径";
      scheduleScopePreview();
    });
    els.targetUrl.addEventListener("keydown", (e) => {
      if (e.key === "Enter") handleStart();
    });
    els.customSubpath.addEventListener("input", () => {
      state.manualSubpath = Boolean(els.customSubpath.value.trim());
      scheduleScopePreview();
    });

    els.btnStart.addEventListener("click", () => handleStart());
    els.btnPauseResume.addEventListener("click", handlePauseOrResume);
    els.btnStop.addEventListener("click", handleStop);
    els.btnExportNow.addEventListener("click", handleExportNow);
    els.btnReturnToTask.addEventListener("click", () => {
      returnToCurrentTask();
      if (!state.latestSnapshot) els.targetUrl.focus();
    });
    els.btnManualRefresh.addEventListener("click", async () => {
      els.btnManualRefresh.disabled = true;
      els.btnManualRefresh.setAttribute("aria-busy", "true");
      try {
        await Promise.all([refreshTree(true), refreshUrlsTable(true), refreshDomainHistory()]);
      } finally {
        els.btnManualRefresh.removeAttribute("aria-busy");
        els.btnManualRefresh.disabled = false;
      }
    });

    $("retryHistory").addEventListener("click", refreshDomainHistory);
    $("recentTasks").addEventListener("click", (event) => {
      const row = event.target.closest("button[data-domain]");
      if (!row) return;
      els.domainHistorySelect.value = row.dataset.domain;
      els.domainHistorySelect.dispatchEvent(new Event("change"));
    });
    els.domainHistorySelect.addEventListener("change", async () => {
      const dom = els.domainHistorySelect.value;
      if (!dom) {
        returnToCurrentTask();
        return;
      }
      if (await loadSavedDomain(dom)) {
        $("liveResultSection").focus({ preventScroll: true });
        $("liveResultSection").scrollIntoView({ block: "start" });
      }
    });

    // Tabs
    const tabs = [...document.querySelectorAll(".tab-btn")];
    tabs.forEach((btn, index) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
      btn.addEventListener("keydown", (event) => {
        const destinations = {
          ArrowRight: (index + 1) % tabs.length,
          ArrowLeft: (index + tabs.length - 1) % tabs.length,
          Home: 0,
          End: tabs.length - 1,
        };
        if (!(event.key in destinations)) return;
        event.preventDefault();
        switchTab(tabs[destinations[event.key]].dataset.tab);
      });
    });

    // Tree expand/collapse
    els.btnExpandAll.addEventListener("click", () => {
      const t = renderStructureTree._lastTree;
      if (!t || !t.nodes) return;
      t.nodes.forEach((n) => state.expandedL1.add(n.name));
      renderStructureTree(t);
    });
    els.btnCollapseAll.addEventListener("click", () => {
      state.expandedL1.clear();
      if (renderStructureTree._lastTree) renderStructureTree(renderStructureTree._lastTree);
    });

    // Table filters
    let filterDebounce = null;
    const onFilterChange = () => {
      clearTimeout(filterDebounce);
      filterDebounce = setTimeout(() => {
        state.page = 1;
        refreshUrlsTable(true);
      }, 220);
    };
    els.filterSearch.addEventListener("input", onFilterChange);
    els.filterL1.addEventListener("input", onFilterChange);
    els.filterL2.addEventListener("input", onFilterChange);
    els.filterCrawlState.addEventListener("change", () => {
      state.page = 1;
      refreshUrlsTable(true);
    });
    els.filterPhase.addEventListener("change", () => {
      state.page = 1;
      refreshUrlsTable(true);
    });
    els.filterPageType.addEventListener("change", () => {
      state.page = 1;
      refreshUrlsTable(true);
    });
    function clearFilters() {
      clearTimeout(filterDebounce);
      els.filterSearch.value = "";
      els.filterCrawlState.value = "";
      els.filterPhase.value = "";
      els.filterPageType.value = "";
      els.filterL1.value = "";
      els.filterL2.value = "";
      state.page = 1;
    }
    els.btnFilterClear.addEventListener("click", () => {
      clearFilters();
      refreshUrlsTable(true);
    });
    document.querySelectorAll("[data-crawl-filter]").forEach((button) => {
      button.addEventListener("click", () => {
        clearFilters();
        els.filterCrawlState.value = button.dataset.crawlFilter;
        switchTab("urls");
        $("liveResultSection").scrollIntoView({ block: "start" });
      });
    });

    els.btnPrevPage.addEventListener("click", () => {
      if (state.page > 1) {
        state.page -= 1;
        refreshUrlsTable(true);
      }
    });
    els.btnNextPage.addEventListener("click", () => {
      const totalPages = Math.max(1, Math.ceil(state.totalUrls / state.pageSize));
      if (state.page < totalPages) {
        state.page += 1;
        refreshUrlsTable(true);
      }
    });

    // Log filters
    els.logLevelFilter.addEventListener("change", renderFilteredLogs);
    els.logSearchInput.addEventListener("input", renderFilteredLogs);
  }

  // ---------------- Boot ----------------

  async function loadInitialData() {
    if (state.initializing) return;
    state.initializing = true;
    $("initError").hidden = true;
    updateControlButtons(state.taskStatus);
    try {
      const data = await apiFetch("/api/config");
      const cfg = data.config;
      state.config = cfg;
      state.scopedTaskFolders = data.scoped_task_folders === true;
      els.authBanner.classList.add("hidden");
      if (!state.scopedTaskFolders) {
        $("cacheStatus").textContent = "当前服务仍使用旧目录规则。请先结束当前任务，在项目目录执行 ./deploy.sh restart 后刷新。";
      }
      updateControlButtons(state.taskStatus);

      // Apply .env defaults
      setSelectedScope(cfg.default_scope || "subpath");
      els.crawlMode.value = cfg.default_crawl_mode || "two_phase";
      els.structureMaxDepth.value = cfg.structure_max_depth ?? 2;
      els.maxDepth.value = cfg.default_max_depth ?? 5;
      els.maxPages.value = cfg.default_max_pages ?? 2000;
      els.maxSitemaps.value = cfg.default_max_sitemaps ?? cfg.max_sitemaps ?? 80;
      els.maxAdapterUrls.value = cfg.default_max_adapter_urls ?? cfg.max_adapter_urls ?? 0;
      state.savedDetailPerPattern = cfg.default_detail_per_pattern ?? 10;
      els.workers.value = cfg.default_workers ?? 6;
      syncDetailPerPatternField();

      els.useSitemap.checked = Boolean(cfg.use_sitemap);
      els.discoverJsLinks.checked = cfg.discover_js_links !== false;
      const modeOpt = ["auto", "structure_only", "all"].includes(cfg.js_render_mode) ? cfg.js_render_mode : "auto";
      els.jsRenderMode.value = modeOpt;
      syncJsRenderModeField();

      els.ignoreQuery.checked = Boolean(cfg.ignore_query_params);
      els.respectRobots.checked = cfg.respect_robots !== false;
      els.enableAdapters.checked = Boolean(cfg.enable_site_adapters);
      els.splitSubdomains.checked = Boolean(cfg.split_subdomain_output);
      syncDiscoveryLimits();

      if (Array.isArray(data.adapters) && data.adapters.length > 0) {
        const names = data.adapters.map((a) => a.display_name || a.name).join("、");
        els.adapterSwitchText.textContent = `启用内置站点适配器（${names}）`;
      }

      await refreshDomainHistory();

      if (data.active_task) {
        els.targetUrl.value = data.active_task.url || "";
        els.customSubpath.value = data.active_task.scope === "subpath" ? data.active_task.subpath_prefix || "" : "";
        state.manualSubpath = Boolean(els.customSubpath.value);
        setSelectedScope(data.active_task.scope || cfg.default_scope);
        renderSnapshot(data.active_task);
        connectTaskStream(data.active_task.task_id);
        refreshTree(true);
        refreshUrlsTable(true);
      }
    } catch (err) {
      state.scopedTaskFolders = false;
      if (els.authBanner.classList.contains("hidden")) {
        $("initErrorText").textContent = `无法加载抓取配置。${err.message}`;
        $("initError").hidden = false;
      }
    } finally {
      if (!els.authBanner.classList.contains("hidden") || !$("initError").hidden) {
        $("recentMessage").textContent = !els.authBanner.classList.contains("hidden")
          ? "验证令牌后可访问历史记录。" : "暂时无法读取历史记录。";
      }
      state.initializing = false;
      updateControlButtons(state.taskStatus);
    }
  }

  function init() {
    bindEvents();
    loadInitialData();
  }

  init();
})();
