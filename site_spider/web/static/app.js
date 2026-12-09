(() => {
  "use strict";

  const state = {
    config: null,
    taskId: null,
    taskStatus: "idle",
    latestSnapshot: null,
    viewingDomain: null, // when browsing historical domain folder
    viewingDomainOverview: null,
    sse: null,
    pollTimer: null,
    refreshTimer: null,
    page: 1,
    pageSize: 50,
    totalUrls: 0,
    logCount: 0,
    expandedL1: new Set(),
    previewTimer: null,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  const els = {
    targetUrl: $("targetUrl"),
    customSubpath: $("customSubpath"),
    customSubpathWrap: $("customSubpathWrap"),
    crawlMode: $("crawlMode"),
    structureMaxDepth: $("structureMaxDepth"),
    maxDepth: $("maxDepth"),
    maxPages: $("maxPages"),
    workers: $("workers"),
    delay: $("delay"),
    settingsSummary: $("settingsSummary"),
    useSitemap: $("useSitemap"),
    discoverJsLinks: $("discoverJsLinks"),
    ignoreQuery: $("ignoreQuery"),
    respectRobots: $("respectRobots"),
    enableAdapters: $("enableAdapters"),
    splitSubdomains: $("splitSubdomains"),

    cacheStrategySection: $("cacheStrategySection"),
    cacheDetectBadge: $("cacheDetectBadge"),
    btnCacheQuickDownload: $("btnCacheQuickDownload"),
    historyActionBar: $("historyActionBar"),
    historyActionTitle: $("historyActionTitle"),
    historyActionDesc: $("historyActionDesc"),
    btnHistorySupplement: $("btnHistorySupplement"),
    btnHistoryClearRecrawl: $("btnHistoryClearRecrawl"),
    btnHistoryRegenExcel: $("btnHistoryRegenExcel"),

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
    filterPhase: $("filterPhase"),
    filterPageType: $("filterPageType"),
    filterL1: $("filterL1"),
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

  function updateSettingsSummary() {
    const pages = Number(els.maxPages.value || 0);
    const limit = pages ? `${formatNumber(pages)} 页` : "不限页数";
    els.settingsSummary.textContent = `${limit} · ${els.workers.value || 6} 线程`;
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
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || data.message || `请求失败 (${resp.status})`);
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

  function getSelectedCacheMode() {
    const checked = document.querySelector('input[name="cacheMode"]:checked');
    return checked ? checked.value : "supplement";
  }

  function setSelectedCacheMode(modeVal) {
    document.querySelectorAll(".cache-card").forEach((card) => {
      const val = card.dataset.cacheMode;
      const radio = card.querySelector('input[type="radio"]');
      const active = val === modeVal;
      card.classList.toggle("selected", active);
      if (radio) radio.checked = active;
    });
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
    const isRunning = status === "running" || status === "pausing";
    els.resultDownloadBanner.classList.toggle("is-preview", isRunning);

    if (status === "completed") {
      els.resultDownloadTitle.textContent = "抓取完成，汇总报告已生成";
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

  function renderCacheDetection(cacheInfo, preferredXlsx = "") {
    if (!cacheInfo || !cacheInfo.exists) {
      els.cacheStrategySection.classList.remove("has-cache");
      els.cacheDetectBadge.className = "cache-badge cache-badge-none";
      els.cacheDetectBadge.textContent = cacheInfo ? "未发现域名缓存" : "";
      els.btnCacheQuickDownload.classList.add("hidden");
      return;
    }
    els.cacheStrategySection.classList.add("has-cache");
    els.cacheDetectBadge.className = "cache-badge cache-badge-hit";
    const pending = (cacheInfo.pending_structure || 0) + (cacheInfo.pending_detail || 0);
    const pendingTxt = pending > 0 ? ` · 待抓队列 ${formatNumber(pending)}` : "";
    els.cacheDetectBadge.textContent =
      `已缓存 ${formatNumber(cacheInfo.discovered_urls)} 条 · 已抓 ${formatNumber(cacheInfo.crawled_pages)} 页${pendingTxt}`;

    const xlsxList = cacheInfo.xlsx_files || [];
    const matchedXlsx = (preferredXlsx && xlsxList.includes(preferredXlsx)) ? preferredXlsx : xlsxList[0];
    if (matchedXlsx) {
      const dlUrl = `/api/domains/${encodeURIComponent(cacheInfo.domain)}/download/${encodeURIComponent(matchedXlsx)}`;
      els.btnCacheQuickDownload.href = dlUrl;
      els.btnCacheQuickDownload.setAttribute("download", matchedXlsx);
      els.btnCacheQuickDownload.textContent = "下载已有 Excel";
      els.btnCacheQuickDownload.title = matchedXlsx;
      els.btnCacheQuickDownload.classList.remove("hidden");
    } else {
      els.btnCacheQuickDownload.classList.add("hidden");
    }
  }

  function scheduleScopePreview() {
    clearTimeout(state.previewTimer);
    state.previewTimer = setTimeout(updateScopePreview, 180);
  }

  async function updateScopePreview() {
    const rawUrl = els.targetUrl.value.trim();
    if (!rawUrl) {
      els.urlMetaStrip.classList.add("hidden");
      els.outputFolderPath.textContent = "output/<domain>/<domain>_summary.xlsx";
      renderCacheDetection(null);
      return;
    }
    try {
      const scope = getSelectedScope();
      const custom_subpath = els.customSubpath.value.trim();
      const res = await apiFetch("/api/preview-scope", {
        method: "POST",
        body: JSON.stringify({ url: rawUrl, scope, custom_subpath }),
      });
      if (rawUrl !== els.targetUrl.value.trim() || scope !== getSelectedScope() ||
          custom_subpath !== els.customSubpath.value.trim()) return;
      const p = res.preview;
      els.urlMetaStrip.classList.remove("hidden");
      els.metaHost.textContent = p.entry_host;
      els.metaRegDomain.textContent = p.registrable_domain;
      els.metaSubpath.textContent = p.subpath_prefix;
      els.outputFolderPath.textContent = `output/${p.domain_dir_name}/${p.xlsx_filename || "summary.xlsx"}`;

      els.rulePreviewRoot.textContent = `${p.scopes.root.rule} → output/${p.scopes.root.output_folder}/`;
      els.rulePreviewSubdomain.textContent = `${p.scopes.subdomain.rule} → output/${p.scopes.subdomain.output_folder}/`;
      els.rulePreviewSubpath.textContent = `${p.scopes.subpath.rule} → output/${p.scopes.subpath.output_folder}/`;
      renderCacheDetection(p.cache_info, p.xlsx_filename || "");
    } catch (_) {
      // Ignore incomplete URL typing
    }
  }

  // ---------------- Status & Control Buttons ----------------

  const STATUS_TEXT_MAP = {
    idle: "待开始",
    running: "抓取中",
    pausing: "正在暂停...",
    paused: "已暂停",
    completed: "已完成",
    stopped: "已停止",
    error: "执行出错",
  };

  function updateControlButtons(status) {
    state.taskStatus = status || "idle";
    const inHistory = Boolean(state.viewingDomain);
    els.globalStatusBadge.className = `status-badge status-${inHistory ? "history" : state.taskStatus}`;
    els.globalStatusText.textContent = inHistory ? "历史记录" : (STATUS_TEXT_MAP[state.taskStatus] || state.taskStatus);

    const isActive = ["running", "pausing", "paused"].includes(state.taskStatus);
    els.btnStart.disabled = isActive;
    els.btnHistorySupplement.disabled = isActive;
    els.btnHistoryClearRecrawl.disabled = isActive;
    els.btnPauseResume.classList.toggle("hidden", !isActive || inHistory);
    els.btnStop.classList.toggle("hidden", !isActive || inHistory);
    els.btnExportNow.classList.toggle("hidden", !state.taskId || inHistory);
    els.btnReturnToTask.classList.toggle("hidden", !inHistory || !state.latestSnapshot);
    els.liveStreamBadge.classList.toggle("hidden", inHistory || state.taskStatus !== "running");
    if (inHistory) return;

    if (state.taskStatus === "paused") {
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

  function updateStepper(phase, status) {
    const order = ["sitemap", "structure", "detail", "exporting"];
    const phaseIdx = phase === "init" ? 0 : phase === "done" ? 4 : order.indexOf(phase);
    document.querySelectorAll("#phaseStepper .step").forEach((el, idx) => {
      el.classList.remove("active", "done");
      el.removeAttribute("aria-current");
      if (status === "completed" || phase === "done" || idx < phaseIdx) {
        el.classList.add("done");
      } else if (idx === phaseIdx && ["running", "pausing", "paused"].includes(status)) {
        el.classList.add("active");
        el.setAttribute("aria-current", "step");
      }
    });
  }

  function updateProgress(percent) {
    if (percent == null) {
      els.progressPctText.textContent = "—";
      els.progressFill.style.width = "0%";
      els.progressTrack.removeAttribute("aria-valuenow");
      els.progressTrack.setAttribute("aria-valuetext", "此快照未记录进度");
      return;
    }
    const value = Math.min(100, Math.max(0, Number(percent) || 0));
    els.progressPctText.textContent = `${Number(value.toFixed(1))}%`;
    els.progressFill.style.width = `${value}%`;
    els.progressTrack.setAttribute("aria-valuenow", String(value));
    els.progressTrack.removeAttribute("aria-valuetext");
  }

  function fetchStatusText(failed, incomplete) {
    return `抓取失败 ${formatNumber(failed || 0)}` + (incomplete ? ` · JS 未完整渲染 ${formatNumber(incomplete)} 页` : "");
  }

  function renderSnapshot(snap, selectTask = false) {
    if (!snap) return;
    state.latestSnapshot = snap;
    state.taskId = snap.task_id;
    if (selectTask) {
      state.viewingDomain = null;
      state.viewingDomainOverview = null;
      els.domainHistorySelect.value = "";
    }
    updateControlButtons(snap.status);
    if (state.viewingDomain) return;
    els.historyActionBar.classList.add("hidden");
    els.logHint.textContent = "按时间查看抓取、暂停和导出事件。";
    updateStepper(snap.phase, snap.status);

    els.viewingDomainTag.classList.remove("hidden");
    els.viewingDomainTag.textContent = `output/${snap.domain_dir_name}/`;
    els.outputFolderPath.textContent = `output/${snap.domain_dir_name}/${snap.xlsx_filename || "summary.xlsx"}`;

    if (snap.adapter_name) {
      els.adapterBadge.classList.remove("hidden");
      els.adapterBadge.textContent = `适配器: ${snap.adapter_name}`;
    } else {
      els.adapterBadge.classList.add("hidden");
    }

    const pausedHint = snap.status === "paused" ? "（已暂停，可随时继续）" : "";
    const cacheHint = snap.cache_mode === "clear" ? "清除缓存重抓" : "基于缓存补充";
    els.phaseLabelText.textContent = `${snap.phase_label}${pausedHint}`;
    els.phaseContextText.textContent = [cacheHint, snap.scope_description].filter(Boolean).join(" · ");
    updateProgress(snap.progress_pct);
    els.currentUrlText.textContent = snap.current_url || "-";

    els.kpiDiscovered.textContent = formatNumber(snap.discovered_urls);
    const addedTxt =
      snap.cache_mode === "supplement" && snap.cached_before_urls > 0
        ? ` · 缓存 ${formatNumber(snap.cached_before_urls)} / 新增 +${formatNumber(snap.newly_added_urls)}`
        : "";
    els.kpiSitemapSub.textContent = `Sitemap: ${formatNumber(snap.sitemap_urls)}${addedTxt}`;
    els.kpiCrawled.textContent = formatNumber(snap.crawled_pages);
    els.kpiFailedSub.textContent = fetchStatusText(snap.failed_pages, snap.js_incomplete_pages);
    els.kpiStructure.textContent = formatNumber(snap.structure_urls);
    els.kpiLevelsSub.textContent = `L1: ${snap.l1_count} · L2: ${snap.l2_count} · L3: ${snap.l3_count}`;
    els.kpiDetail.textContent = formatNumber(snap.detail_urls);
    els.kpiHostsSub.textContent = `域名数: ${snap.host_count}`;
    const pendingTotal = (snap.pending_structure || 0) + (snap.pending_detail || 0);
    els.kpiPending.textContent = formatNumber(pendingTotal);
    els.kpiPendingSub.textContent = `结构: ${snap.pending_structure} · 详细: ${snap.pending_detail}`;
    els.kpiSpeed.textContent = `${Number(snap.pages_per_sec || 0).toFixed(1)}/s`;
    els.kpiElapsedSub.textContent = `耗时: ${Number(snap.elapsed_seconds || 0).toFixed(1)}s`;

    els.tabUrlCount.textContent = formatNumber(snap.discovered_urls);
    els.exportDirFullPath.textContent = snap.output_dir || "-";
    renderFiles(snap.domain_dir_name, snap.exported_files || [], snap.split_domain_dirs || []);
    renderResultDownloadBanner(snap.domain_dir_name, snap.exported_files || [], {
      status: snap.status,
      preferredXlsx: snap.xlsx_filename,
      totalUrls: snap.discovered_urls,
    });

    if (snap.status === "error" && snap.error_message) {
      showToast(`抓取发生错误：${snap.error_message}`, "error", 8000);
    }
  }

  // ---------------- Logs Rendering ----------------

  function resetLogs() {
    els.logConsole.innerHTML = "";
    state.logCount = 0;
    els.tabLogCount.textContent = "0";
  }

  function appendLogEntry(entry) {
    const div = document.createElement("div");
    const lvl = entry.level || "INFO";
    div.className = `log-line log-${lvl}`;
    div.innerHTML = `<span class="log-ts">[${escapeHtml(entry.timestamp)}]</span><span>[${escapeHtml(lvl)}] ${escapeHtml(entry.message)}</span>`;
    els.logConsole.appendChild(div);
    state.logCount += 1;
    els.tabLogCount.textContent = String(state.logCount);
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
    if (!tree || !tree.nodes || tree.nodes.length === 0) {
      renderStructureTree._lastTree = tree;
      container.innerHTML = '<div class="empty-state">开始抓取或选择历史站点后，可查看栏目结构。</div>';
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

    // Bind toggle & filter events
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
        els.filterL1.value = btn.dataset.filterL1;
        state.page = 1;
        switchTab("urls");
        refreshUrlsTable();
      });
    });

    renderStructureTree._lastTree = tree;
  }

  // ---------------- URLs Table Rendering ----------------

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
      els.urlsTableBody.innerHTML = `<tr><td colspan="7" class="empty-cell">当前条件下暂无 URL 记录</td></tr>`;
      return;
    }

    els.urlsTableBody.innerHTML = items
      .map((item) => {
        const phaseCls = item.phase === "structure" ? "pill-structure" : "pill-detail";
        const phaseTxt = item.phase === "structure" ? "主结构" : "详细页";
        const levels = [item.l1, item.l2, item.l3].filter(Boolean).join(" / ") || "-";
        let statusHtml = `<span class="pill pill-pending">待抓</span>`;
        if (item.http_status >= 200 && item.http_status < 400) {
          statusHtml = `<span class="pill pill-ok">${item.http_status}</span>`;
        } else if (item.http_status >= 400 || item.is_crawled === -1) {
          statusHtml = `<span class="pill pill-err">${item.http_status || "ERR"}</span>`;
        } else if (item.is_crawled === 1) {
          statusHtml = `<span class="pill pill-ok">API</span>`;
        }
        return `
          <tr>
            <td>
              <a class="url-cell-link" href="${escapeHtml(item.url)}" target="_blank" rel="noopener">${escapeHtml(item.url)}</a>
              ${item.title ? `<div class="url-cell-title">${escapeHtml(item.title)}</div>` : ""}
              <a class="url-simulate" href="/crawler-test?url=${encodeURIComponent(item.url)}">爬虫模拟</a>
            </td>
            <td>${statusHtml}</td>
            <td><span class="pill ${phaseCls}">${phaseTxt}</span></td>
            <td><span class="pill pill-type">${escapeHtml(item.page_type)}</span></td>
            <td>${escapeHtml(levels)}</td>
            <td>${item.depth}</td>
            <td><code>${escapeHtml(item.sources || "-")}</code></td>
          </tr>`;
      })
      .join("");
  }

  // ---------------- Export Files Rendering ----------------

  const FILE_DESC = {
    "summary.csv": "全站概览 + 一/二/三级栏目汇总 + URL 明细 (UTF-8-SIG)",
    "urls.csv": "结构化全量 URL 数据表 (含层级、状态、标题)",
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
      els.filesGrid.innerHTML = `<div class="empty-state">暂无可下载报表文件；任务暂停、点击「立即导出」或完成后将自动生成。</div>`;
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

  // ---------------- Data Refresh (Live Task or Saved Domain) ----------------

  async function refreshTree() {
    const domain = state.viewingDomain;
    const taskId = state.taskId;
    if (!domain && !taskId) return;
    try {
      const res = await apiFetch(domain
        ? `/api/domains/${encodeURIComponent(domain)}/overview`
        : `/api/tasks/${encodeURIComponent(taskId)}/tree`);
      if (domain === state.viewingDomain && taskId === state.taskId) {
        renderStructureTree(res.tree);
      }
    } catch (_) {
      // silent during transient refresh
    }
  }

  async function refreshUrlsTable() {
    const domain = state.viewingDomain;
    const taskId = state.taskId;
    if (!domain && !taskId) return;
    const page = state.page;
    const params = new URLSearchParams({
      page: String(page),
      page_size: String(state.pageSize),
      search: els.filterSearch.value.trim(),
      phase: els.filterPhase.value,
      page_type: els.filterPageType.value,
      l1: els.filterL1.value.trim(),
    });
    try {
      const res = await apiFetch(domain
        ? `/api/domains/${encodeURIComponent(domain)}/urls?${params}`
        : `/api/tasks/${encodeURIComponent(taskId)}/urls?${params}`);
      if (domain === state.viewingDomain && taskId === state.taskId && page === state.page) {
        renderUrlsTable(res);
      }
    } catch (_) {
      // silent
    }
  }

  async function refreshDomainHistory() {
    try {
      const res = await apiFetch("/api/domains");
      const currentVal = els.domainHistorySelect.value;
      els.domainHistorySelect.innerHTML =
        `<option value="">选择历史站点（${res.domains.length}）</option>` +
        res.domains
          .map(
            (d) =>
              `<option value="${escapeHtml(d.domain)}">${escapeHtml(d.domain)} (${formatNumber(d.total_unique_urls)} URLs)</option>`
          )
          .join("");
      if (currentVal) els.domainHistorySelect.value = currentVal;
    } catch (_) {
      // ignore
    }
  }

  // ---------------- SSE Real-Time Connection ----------------

  function disconnectStream() {
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
    clearInterval(state.pollTimer);
    clearInterval(state.refreshTimer);
  }

  function connectTaskStream(taskId) {
    disconnectStream();
    state.taskId = taskId;

    // Periodic refresh of structure tree & paginated URL table while task is active
    state.refreshTimer = setInterval(() => {
      if (!els.autoRefreshResults.checked) return;
      if (["running", "pausing"].includes(state.taskStatus)) {
        refreshTree();
        refreshUrlsTable();
      }
    }, 1800);

    if (window.EventSource) {
      const es = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/stream`);
      state.sse = es;

      es.addEventListener("snapshot", (ev) => {
        const snap = JSON.parse(ev.data);
        renderSnapshot(snap);
        if (["completed", "stopped", "error"].includes(snap.status)) {
          refreshTree();
          refreshUrlsTable();
          refreshDomainHistory();
          updateScopePreview();
          disconnectStream();
        }
      });

      es.addEventListener("logs_init", (ev) => {
        const payload = JSON.parse(ev.data);
        resetLogs();
        (payload.logs || []).forEach(appendLogEntry);
      });

      es.addEventListener("log", (ev) => {
        appendLogEntry(JSON.parse(ev.data));
      });

      es.onerror = () => {
        if (["completed", "stopped", "error"].includes(state.taskStatus)) {
          disconnectStream();
          return;
        }
        // Fallback polling if SSE connection drops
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
    state.pollTimer = setInterval(async () => {
      try {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}/status`);
        renderSnapshot(res.task);
        if (["completed", "stopped", "error"].includes(res.task.status)) {
          refreshTree();
          refreshUrlsTable();
          refreshDomainHistory();
          updateScopePreview();
          disconnectStream();
        }
      } catch (_) {
        // ignore transient poll error
      }
    }, 1200);
  }

  // ---------------- Task Actions ----------------

  async function handleStart() {
    if (els.btnStart.disabled) return;
    const url = els.targetUrl.value.trim();
    if (!url) {
      showToast("请先输入目标网站 URL", "error");
      els.targetUrl.focus();
      return;
    }

    const cacheMode = getSelectedCacheMode();
    const payload = {
      url,
      scope: getSelectedScope(),
      custom_subpath: els.customSubpath.value.trim(),
      crawl_mode: els.crawlMode.value,
      structure_max_depth: Number(els.structureMaxDepth.value || 2),
      max_depth: Number(els.maxDepth.value || 5),
      max_pages: Number(els.maxPages.value || 0),
      workers: Number(els.workers.value || 6),
      delay: Number(els.delay.value || 0.2),
      use_sitemap: els.useSitemap.checked,
      discover_js_links: els.discoverJsLinks.checked,
      ignore_query_params: els.ignoreQuery.checked,
      respect_robots: els.respectRobots.checked,
      enable_site_adapters: els.enableAdapters.checked,
      split_subdomain_output: els.splitSubdomains.checked,
      cache_mode: cacheMode,
      reset_progress: cacheMode === "clear",
    };

    try {
      els.btnStart.disabled = true;
      els.resultDownloadBanner.classList.add("hidden");
      resetLogs();
      state.page = 1;
      state.expandedL1.clear();
      const res = await apiFetch("/api/tasks/start", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      renderSnapshot(res.task, true);
      connectTaskStream(res.task.task_id);
      refreshTree();
      refreshUrlsTable();
      const modeZh = cacheMode === "clear" ? "清除缓存重抓" : "基于缓存补充抓取";
      showToast(`任务已启动（${modeZh}）！报告：output/${res.task.domain_dir_name}/${res.task.xlsx_filename || ""}`, "success");
    } catch (err) {
      els.btnStart.disabled = false;
      showToast(err.message, "error", 6000);
    }
  }

  async function handlePauseOrResume() {
    if (!state.taskId) return;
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
    if (!state.taskId) return;
    try {
      const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.taskId)}/stop`, { method: "POST" });
      renderSnapshot(res.task);
      showToast("正在停止并导出已采集的全部结果...", "info");
    } catch (err) {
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

  async function loadSavedDomain(domain) {
    if (!domain) return;
    try {
      const res = await apiFetch(`/api/domains/${encodeURIComponent(domain)}/overview`);
      if (els.domainHistorySelect.value !== domain) return;
      state.viewingDomain = domain;
      state.viewingDomainOverview = res;
      state.page = 1;
      state.expandedL1.clear();

      const st = res.stats || {};
      const sum = res.summary || {};
      const meta = res.meta || {};
      const entryUrl = sum.entry_url || meta.entry_url || `https://${domain}/`;
      const savedScope = sum.scope || meta.scope || "root";
      updateControlButtons(state.taskStatus);
      els.adapterBadge.classList.toggle("hidden", !sum.adapter_name);
      els.adapterBadge.textContent = sum.adapter_name ? `适配器: ${sum.adapter_name}` : "";
      els.logHint.textContent = "历史站点的完整日志可在「导出文件」中下载 crawl.log。此处显示当前任务的实时日志。";

      // Show history quick-action bar for Supplement / Clear-Recrawl / Regenerate Excel
      els.historyActionBar.classList.remove("hidden");
      els.historyActionTitle.textContent = `已爬取站点：${domain}（缓存 ${formatNumber(st.discovered_urls || sum.total_unique_urls || 0)} 条 URL）`;
      const scopeLabels = { root: "根目录", subdomain: "跨子域名", subpath: "子目录" };
      els.historyActionDesc.textContent = `${entryUrl} · ${scopeLabels[savedScope] || savedScope}`;

      els.viewingDomainTag.classList.remove("hidden");
      els.viewingDomainTag.textContent = `output/${domain}/`;
      els.phaseLabelText.textContent = "历史快照";
      els.phaseContextText.textContent = `output/${domain}/`;
      const completed = sum.export_reason === "completed";
      updateProgress(completed ? 100 : null);
      updateStepper(completed ? "done" : "", completed ? "completed" : "");
      els.currentUrlText.textContent = entryUrl;

      els.kpiDiscovered.textContent = formatNumber(st.discovered_urls || sum.total_unique_urls || 0);
      els.kpiSitemapSub.textContent = `Sitemap: ${formatNumber(st.sitemap_urls || 0)}`;
      els.kpiCrawled.textContent = formatNumber(st.crawled_pages || sum.crawled_pages || 0);
      els.kpiFailedSub.textContent = fetchStatusText(st.failed_pages, sum.js_incomplete_pages);
      els.kpiStructure.textContent = formatNumber(st.structure_urls || sum.structure_urls || 0);
      els.kpiLevelsSub.textContent = `L1: ${st.l1_count || sum.l1_count || 0} · L2: ${st.l2_count || sum.l2_count || 0} · L3: ${st.l3_count || sum.l3_count || 0}`;
      els.kpiDetail.textContent = formatNumber(st.detail_urls || sum.detail_urls || 0);
      els.kpiHostsSub.textContent = `域名数: ${st.host_count || 1}`;
      els.kpiPending.textContent = formatNumber((st.pending_structure || 0) + (st.pending_detail || 0));
      els.kpiPendingSub.textContent = `结构: ${st.pending_structure || 0} · 详细: ${st.pending_detail || 0}`;
      els.kpiSpeed.textContent = "-";
      els.kpiElapsedSub.textContent = sum.elapsed_seconds ? `耗时: ${sum.elapsed_seconds}s` : "历史快照";

      els.tabUrlCount.textContent = formatNumber(st.discovered_urls || sum.total_unique_urls || 0);
      els.exportDirFullPath.textContent = res.output_dir;

      renderStructureTree(res.tree);
      renderFiles(domain, res.files || []);
      renderResultDownloadBanner(domain, res.files || [], {
        status: "history",
        preferredXlsx: sum.xlsx_filename || "",
        totalUrls: st.discovered_urls || sum.total_unique_urls || 0,
      });
      await refreshUrlsTable();
      showToast(`已加载单域名目录 output/${domain}/`, "info", 3000);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  function returnToCurrentTask() {
    if (!state.latestSnapshot) {
      els.domainHistorySelect.value = state.viewingDomain || "";
      return;
    }
    state.page = 1;
    state.expandedL1.clear();
    renderSnapshot(state.latestSnapshot, true);
    refreshTree();
    refreshUrlsTable();
  }

  async function triggerHistoryCrawl(cacheMode) {
    const ov = state.viewingDomainOverview;
    if (!ov) return;
    const sum = ov.summary || {};
    const meta = ov.meta || {};
    const entryUrl = sum.entry_url || meta.entry_url || `https://${ov.domain}/`;
    const savedScope = sum.scope || meta.scope || "root";

    els.targetUrl.value = entryUrl;
    setSelectedScope(savedScope);
    setSelectedCacheMode(cacheMode);
    await updateScopePreview();
    await handleStart();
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

  // ---------------- Tabs & Event Bindings ----------------

  function switchTab(tabName) {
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
  }

  function bindEvents() {
    document.querySelectorAll('input[name="crawlScope"]').forEach((radio) => {
      radio.addEventListener("change", () => setSelectedScope(radio.value));
    });

    // Cache strategy cards
    document.querySelectorAll('input[name="cacheMode"]').forEach((radio) => {
      radio.addEventListener("change", () => setSelectedCacheMode(radio.value));
    });
    els.workers.addEventListener("input", updateSettingsSummary);
    els.maxPages.addEventListener("input", updateSettingsSummary);

    // History quick action buttons
    els.btnHistorySupplement.addEventListener("click", () => triggerHistoryCrawl("supplement"));
    els.btnHistoryClearRecrawl.addEventListener("click", () => triggerHistoryCrawl("clear"));
    els.btnHistoryRegenExcel.addEventListener("click", handleHistoryRegenExcel);
    els.btnJumpToFiles.addEventListener("click", () => switchTab("files"));

    els.targetUrl.addEventListener("input", scheduleScopePreview);
    els.targetUrl.addEventListener("keydown", (e) => {
      if (e.key === "Enter") handleStart();
    });
    els.customSubpath.addEventListener("input", scheduleScopePreview);

    els.btnStart.addEventListener("click", handleStart);
    els.btnPauseResume.addEventListener("click", handlePauseOrResume);
    els.btnStop.addEventListener("click", handleStop);
    els.btnExportNow.addEventListener("click", handleExportNow);
    els.btnReturnToTask.addEventListener("click", returnToCurrentTask);
    els.btnManualRefresh.addEventListener("click", () => {
      refreshTree();
      refreshUrlsTable();
      refreshDomainHistory();
    });

    els.domainHistorySelect.addEventListener("change", async () => {
      const dom = els.domainHistorySelect.value;
      if (!dom) {
        returnToCurrentTask();
        return;
      }
      await loadSavedDomain(dom);
      if (state.viewingDomain === dom) $("liveResultSection").scrollIntoView({ block: "start" });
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
        refreshUrlsTable();
      }, 220);
    };
    els.filterSearch.addEventListener("input", onFilterChange);
    els.filterL1.addEventListener("input", onFilterChange);
    els.filterPhase.addEventListener("change", () => {
      state.page = 1;
      refreshUrlsTable();
    });
    els.filterPageType.addEventListener("change", () => {
      state.page = 1;
      refreshUrlsTable();
    });
    els.btnFilterClear.addEventListener("click", () => {
      els.filterSearch.value = "";
      els.filterPhase.value = "";
      els.filterPageType.value = "";
      els.filterL1.value = "";
      state.page = 1;
      refreshUrlsTable();
    });

    els.btnPrevPage.addEventListener("click", () => {
      if (state.page > 1) {
        state.page -= 1;
        refreshUrlsTable();
      }
    });
    els.btnNextPage.addEventListener("click", () => {
      const totalPages = Math.max(1, Math.ceil(state.totalUrls / state.pageSize));
      if (state.page < totalPages) {
        state.page += 1;
        refreshUrlsTable();
      }
    });
  }

  // ---------------- Boot ----------------

  async function init() {
    bindEvents();
    try {
      const data = await apiFetch("/api/config");
      const cfg = data.config;
      state.config = cfg;

      // Apply .env defaults
      setSelectedScope(cfg.default_scope || "subpath");
      els.crawlMode.value = cfg.default_crawl_mode || "two_phase";
      els.structureMaxDepth.value = cfg.structure_max_depth ?? 2;
      els.maxDepth.value = cfg.default_max_depth ?? 5;
      els.maxPages.value = cfg.default_max_pages ?? 2000;
      els.workers.value = cfg.default_workers ?? 6;
      els.delay.value = cfg.default_delay ?? 0.2;
      updateSettingsSummary();
      els.useSitemap.checked = Boolean(cfg.use_sitemap);
      els.discoverJsLinks.checked = cfg.discover_js_links !== false;
      els.ignoreQuery.checked = Boolean(cfg.ignore_query_params);
      els.respectRobots.checked = Boolean(cfg.respect_robots);
      els.enableAdapters.checked = Boolean(cfg.enable_site_adapters);
      els.splitSubdomains.checked = Boolean(cfg.split_subdomain_output);

      // Populate saved domain history
      await refreshDomainHistory();

      // Re-attach to active task if page was refreshed mid-crawl
      if (data.active_task) {
        els.targetUrl.value = data.active_task.url || "";
        setSelectedScope(data.active_task.scope || cfg.default_scope);
        renderSnapshot(data.active_task);
        connectTaskStream(data.active_task.task_id);
        refreshTree();
        refreshUrlsTable();
      }
    } catch (err) {
      showToast(`初始化配置失败：${err.message}`, "error");
    }
  }

  init();
})();
