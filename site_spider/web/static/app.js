(() => {
  "use strict";

  const state = {
    config: null,
    taskId: null,
    taskStatus: "idle",
    viewingDomain: null, // when browsing historical domain folder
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
    useSitemap: $("useSitemap"),
    ignoreQuery: $("ignoreQuery"),
    respectRobots: $("respectRobots"),
    enableAdapters: $("enableAdapters"),
    splitSubdomains: $("splitSubdomains"),
    resetProgress: $("resetProgress"),

    btnStart: $("btnStart"),
    btnPauseResume: $("btnPauseResume"),
    btnPauseResumeLabel: $("btnPauseResumeLabel"),
    btnStop: $("btnStop"),
    btnExportNow: $("btnExportNow"),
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
    progressPctText: $("progressPctText"),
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

  function scheduleScopePreview() {
    clearTimeout(state.previewTimer);
    state.previewTimer = setTimeout(updateScopePreview, 180);
  }

  async function updateScopePreview() {
    const rawUrl = els.targetUrl.value.trim();
    if (!rawUrl) {
      els.urlMetaStrip.classList.add("hidden");
      els.outputFolderPath.textContent = "output/<domain>/";
      els.rulePreviewRoot.textContent = "规则：输入 URL 后自动预览";
      els.rulePreviewSubdomain.textContent = "规则：输入 URL 后自动预览";
      els.rulePreviewSubpath.textContent = "规则：输入 URL 后自动预览";
      return;
    }
    try {
      const scope = getSelectedScope();
      const custom_subpath = els.customSubpath.value.trim();
      const res = await apiFetch("/api/preview-scope", {
        method: "POST",
        body: JSON.stringify({ url: rawUrl, scope, custom_subpath }),
      });
      const p = res.preview;
      els.urlMetaStrip.classList.remove("hidden");
      els.metaHost.textContent = p.entry_host;
      els.metaRegDomain.textContent = p.registrable_domain;
      els.metaSubpath.textContent = p.subpath_prefix;
      els.outputFolderPath.textContent = `output/${p.domain_dir_name}/`;

      els.rulePreviewRoot.textContent = `规则：${p.scopes.root.rule}  →  output/${p.scopes.root.output_folder}/`;
      els.rulePreviewSubdomain.textContent = `规则：${p.scopes.subdomain.rule}  →  output/${p.scopes.subdomain.output_folder}/`;
      els.rulePreviewSubpath.textContent = `规则：${p.scopes.subpath.rule}  →  output/${p.scopes.subpath.output_folder}/`;
    } catch (_) {
      // Ignore incomplete URL typing
    }
  }

  // ---------------- Status & Control Buttons ----------------

  const STATUS_TEXT_MAP = {
    idle: "待命中",
    running: "抓取中",
    pausing: "正在暂停...",
    paused: "已暂停",
    completed: "已完成",
    stopped: "已停止",
    error: "执行出错",
  };

  function updateControlButtons(status) {
    state.taskStatus = status || "idle";
    els.globalStatusBadge.className = `status-badge status-${state.taskStatus}`;
    els.globalStatusText.textContent = STATUS_TEXT_MAP[state.taskStatus] || state.taskStatus;

    const isActive = ["running", "pausing", "paused"].includes(state.taskStatus);
    els.btnStart.disabled = isActive;
    els.btnPauseResume.classList.toggle("hidden", !isActive);
    els.btnStop.classList.toggle("hidden", !isActive);
    els.btnExportNow.classList.toggle("hidden", !state.taskId);

    if (state.taskStatus === "paused") {
      els.btnPauseResume.className = "btn btn-success";
      els.btnPauseResumeLabel.textContent = "▶ 继续抓取";
      els.btnPauseResume.disabled = false;
    } else if (state.taskStatus === "pausing") {
      els.btnPauseResume.className = "btn btn-warning";
      els.btnPauseResumeLabel.textContent = "正在暂停...";
      els.btnPauseResume.disabled = true;
    } else if (state.taskStatus === "running") {
      els.btnPauseResume.className = "btn btn-warning";
      els.btnPauseResumeLabel.textContent = "⏸ 暂停抓取";
      els.btnPauseResume.disabled = false;
    }

    els.liveStreamBadge.classList.toggle("hidden", state.taskStatus !== "running");
  }

  function updateStepper(phase, status) {
    const order = ["sitemap", "structure", "detail", "exporting"];
    const phaseIdx = phase === "init" ? 0 : phase === "done" ? 4 : order.indexOf(phase);
    document.querySelectorAll("#phaseStepper .step").forEach((el, idx) => {
      el.classList.remove("active", "done");
      if (status === "completed" || phase === "done" || idx < phaseIdx) {
        el.classList.add("done");
      } else if (idx === phaseIdx && ["running", "pausing", "paused"].includes(status)) {
        el.classList.add("active");
      }
    });
  }

  function renderSnapshot(snap) {
    if (!snap) return;
    state.viewingDomain = null;
    updateControlButtons(snap.status);
    updateStepper(snap.phase, snap.status);

    els.viewingDomainTag.classList.remove("hidden");
    els.viewingDomainTag.textContent = `output/${snap.domain_dir_name}/`;
    els.outputFolderPath.textContent = `output/${snap.domain_dir_name}/`;

    if (snap.adapter_name) {
      els.adapterBadge.classList.remove("hidden");
      els.adapterBadge.textContent = `适配器: ${snap.adapter_name}`;
    } else {
      els.adapterBadge.classList.add("hidden");
    }

    const pausedHint = snap.status === "paused" ? "（已暂停，可随时继续）" : "";
    els.phaseLabelText.textContent = `${snap.phase_label}${pausedHint} · ${snap.scope_description}`;
    els.progressPctText.textContent = `${Number(snap.progress_pct || 0).toFixed(1)}%`;
    els.progressFill.style.width = `${Math.min(100, Math.max(0, Number(snap.progress_pct || 0)))}%`;
    els.currentUrlText.textContent = snap.current_url || "-";

    els.kpiDiscovered.textContent = formatNumber(snap.discovered_urls);
    els.kpiSitemapSub.textContent = `Sitemap: ${formatNumber(snap.sitemap_urls)}`;
    els.kpiCrawled.textContent = formatNumber(snap.crawled_pages);
    els.kpiFailedSub.textContent = `失败: ${formatNumber(snap.failed_pages)}`;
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
      container.innerHTML = `<div class="empty-state">暂无结构树数据，抓取开始后会自动刷新展示一级/二级/三级目录结构。</div>`;
      return;
    }

    const htmlParts = tree.nodes.map((l1) => {
      const isExpanded = state.expandedL1.has(l1.name);
      const hasChildren = l1.children && l1.children.length > 0;
      const toggleChar = hasChildren ? (isExpanded ? "▼" : "▶") : "•";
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
                    <span>└ <strong>${escapeHtml(l3.name)}</strong></span>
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
            <span class="tree-toggle">${toggleChar}</span>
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
        if (e.target.closest("[data-filter-l1]")) return;
        const name = row.dataset.toggleL1;
        if (state.expandedL1.has(name)) {
          state.expandedL1.delete(name);
        } else {
          state.expandedL1.add(name);
        }
        renderStructureTree(tree);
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
            <td><span class="pill ${phaseCls}">${phaseTxt}</span></td>
            <td><span class="pill pill-type">${escapeHtml(item.page_type)}</span></td>
            <td>${escapeHtml(levels)}</td>
            <td>
              <a class="url-cell-link" href="${escapeHtml(item.url)}" target="_blank" rel="noopener">${escapeHtml(item.url)}</a>
              ${item.title ? `<div class="url-cell-title">${escapeHtml(item.title)}</div>` : ""}
            </td>
            <td>${statusHtml}</td>
            <td>${item.depth}</td>
            <td><code>${escapeHtml(item.sources || "-")}</code></td>
          </tr>`;
      })
      .join("");
  }

  // ---------------- Export Files Rendering ----------------

  const FILE_DESC = {
    "summary.xlsx": "多 Sheet 样式化 Excel 汇总 + URL 明细报表",
    "summary.csv": "全站概览 + 一/二/三级栏目汇总 + URL 明细 (UTF-8-SIG)",
    "urls.csv": "结构化全量 URL 数据表 (含层级、状态、标题)",
    "urls.txt": "纯文本去重 URL 列表（每行一个）",
    "summary.json": "结构化 JSON 统计汇总元数据",
    "structure_tree.json": "站点一级/二级/三级主结构树 JSON",
    "site_urls.db": "SQLite 持久化数据库（含断点续传队列）",
    "crawl.log": "完整抓取过程运行日志",
  };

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
        return `
          <div class="file-card">
            <div>
              <div class="file-name">${escapeHtml(f.name)}</div>
              <div class="file-meta">${escapeHtml(FILE_DESC[f.name] || "导出文件")} · ${formatBytes(f.size_bytes)}</div>
            </div>
            <a class="btn btn-secondary btn-sm" href="${dlUrl}" download>下载</a>
          </div>`;
      })
      .join("");
  }

  // ---------------- Data Refresh (Live Task or Saved Domain) ----------------

  async function refreshTree() {
    try {
      if (state.viewingDomain) {
        const res = await apiFetch(`/api/domains/${encodeURIComponent(state.viewingDomain)}/overview`);
        renderStructureTree(res.tree);
      } else if (state.taskId) {
        const res = await apiFetch(`/api/tasks/${encodeURIComponent(state.taskId)}/tree`);
        renderStructureTree(res.tree);
      }
    } catch (_) {
      // silent during transient refresh
    }
  }

  async function refreshUrlsTable() {
    const params = new URLSearchParams({
      page: String(state.page),
      page_size: String(state.pageSize),
      search: els.filterSearch.value.trim(),
      phase: els.filterPhase.value,
      page_type: els.filterPageType.value,
      l1: els.filterL1.value.trim(),
    });
    try {
      let res;
      if (state.viewingDomain) {
        res = await apiFetch(`/api/domains/${encodeURIComponent(state.viewingDomain)}/urls?${params}`);
      } else if (state.taskId) {
        res = await apiFetch(`/api/tasks/${encodeURIComponent(state.taskId)}/urls?${params}`);
      } else {
        return;
      }
      renderUrlsTable(res);
    } catch (_) {
      // silent
    }
  }

  async function refreshDomainHistory() {
    try {
      const res = await apiFetch("/api/domains");
      const currentVal = els.domainHistorySelect.value;
      els.domainHistorySelect.innerHTML =
        `<option value="">-- 选择已抓取域名查看 (${res.domains.length}) --</option>` +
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
          disconnectStream();
        }
      } catch (_) {
        // ignore transient poll error
      }
    }, 1200);
  }

  // ---------------- Task Actions ----------------

  async function handleStart() {
    const url = els.targetUrl.value.trim();
    if (!url) {
      showToast("请先输入目标网站 URL", "error");
      els.targetUrl.focus();
      return;
    }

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
      ignore_query_params: els.ignoreQuery.checked,
      respect_robots: els.respectRobots.checked,
      enable_site_adapters: els.enableAdapters.checked,
      split_subdomain_output: els.splitSubdomains.checked,
      reset_progress: els.resetProgress.checked,
    };

    try {
      els.btnStart.disabled = true;
      resetLogs();
      state.page = 1;
      state.expandedL1.clear();
      const res = await apiFetch("/api/tasks/start", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      renderSnapshot(res.task);
      connectTaskStream(res.task.task_id);
      refreshTree();
      refreshUrlsTable();
      showToast(`任务已启动！输出目录：output/${res.task.domain_dir_name}/`, "success");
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
      state.viewingDomain = domain;
      state.page = 1;
      state.expandedL1.clear();

      const st = res.stats || {};
      const sum = res.summary || {};

      els.viewingDomainTag.classList.remove("hidden");
      els.viewingDomainTag.textContent = `历史查看: output/${domain}/`;
      els.phaseLabelText.textContent = `正在查看历史单域名目录：output/${domain}/ ${sum.entry_url ? `(${sum.entry_url})` : ""}`;
      els.progressPctText.textContent = "100%";
      els.progressFill.style.width = "100%";
      els.currentUrlText.textContent = sum.entry_url || "-";

      els.kpiDiscovered.textContent = formatNumber(st.discovered_urls || sum.total_unique_urls || 0);
      els.kpiSitemapSub.textContent = `Sitemap: ${formatNumber(st.sitemap_urls || 0)}`;
      els.kpiCrawled.textContent = formatNumber(st.crawled_pages || sum.crawled_pages || 0);
      els.kpiFailedSub.textContent = `失败: ${formatNumber(st.failed_pages || 0)}`;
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
      await refreshUrlsTable();
      showToast(`已加载单域名目录 output/${domain}/`, "info", 3000);
    } catch (err) {
      showToast(err.message, "error");
    }
  }

  // ---------------- Tabs & Event Bindings ----------------

  function switchTab(tabName) {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
  }

  function bindEvents() {
    // Scope cards
    document.querySelectorAll(".scope-card").forEach((card) => {
      card.addEventListener("click", (e) => {
        if (e.target === els.customSubpath) return;
        setSelectedScope(card.dataset.scope);
      });
    });

    els.targetUrl.addEventListener("input", scheduleScopePreview);
    els.targetUrl.addEventListener("keydown", (e) => {
      if (e.key === "Enter") handleStart();
    });
    els.customSubpath.addEventListener("input", scheduleScopePreview);

    els.btnStart.addEventListener("click", handleStart);
    els.btnPauseResume.addEventListener("click", handlePauseOrResume);
    els.btnStop.addEventListener("click", handleStop);
    els.btnExportNow.addEventListener("click", handleExportNow);
    els.btnManualRefresh.addEventListener("click", () => {
      refreshTree();
      refreshUrlsTable();
      refreshDomainHistory();
    });

    els.domainHistorySelect.addEventListener("change", () => {
      const dom = els.domainHistorySelect.value;
      if (dom) loadSavedDomain(dom);
    });

    // Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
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
      els.useSitemap.checked = Boolean(cfg.use_sitemap);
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
