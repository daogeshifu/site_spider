import { drawStage, friendlyHint, node, outcome } from './crawler-evidence.js';

const byId = (id) => document.getElementById(id);
const numbers = new Intl.NumberFormat('zh-CN');

function initCatalog() {
  const search = byId('platform-search');
  const renderOnly = byId('render-only');
  const filters = [...document.querySelectorAll('.group-filter')];
  const sections = [...document.querySelectorAll('.platform-group')];
  let group = '';

  function filter(remember = true) {
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    let total = 0;
    for (const section of sections) {
      let visible = 0;
      for (const row of section.querySelectorAll('li')) {
        const matches = (!group || section.dataset.category === group)
          && (!renderOnly.checked || row.dataset.render === '1')
          && terms.every(term => row.dataset.search.toLowerCase().includes(term));
        row.hidden = !matches;
        if (matches) {
          visible++;
          const agents = JSON.parse(row.dataset.agents);
          const isDual = row.dataset.dual === '1';
          if (agents.length > 1) {
            const link = row.querySelector('a');
            const url = new URL(link.href);
            if (isDual) {
              const wantPc = terms.some(t => ['pc', 'desktop', '桌面'].includes(t));
              const wantMb = terms.some(t => ['mb', 'mobile', '移动'].includes(t));
              const target = wantPc && !wantMb
                ? agents.find(([id]) => id.endsWith('-desktop'))
                : wantMb && !wantPc
                  ? agents.find(([id]) => id.endsWith('-mobile'))
                  : null;
              if (target) url.searchParams.set('agent', target[0]);
              else url.searchParams.delete('agent');
            } else {
              const match = agents.find(([id, , token]) => terms.includes((token || id).toLowerCase()) || terms.includes(id.toLowerCase()))
                || agents.find(([id, purpose, token]) => terms.some(term => (id + ' ' + (token || '') + ' ' + purpose).toLowerCase().includes(term)));
              const picked = match || agents[0];
              row.querySelector('code').textContent = picked[2] || picked[0];
              if (picked[0] === agents[0][0]) url.searchParams.delete('agent');
              else url.searchParams.set('agent', picked[0]);
            }
            link.href = url.pathname + url.search;
          }
        }
      }
      section.hidden = !visible;
      section.querySelector('.group-total').textContent = visible;
      total += visible;
    }
    filters.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.group === group)));
    byId('match-count').textContent = total + ' 个平台';
    byId('no-matches').hidden = total > 0;
    if (remember) history.replaceState({ group, search: search.value, render: renderOnly.checked }, '');
  }

  for (const button of filters) {
    button.addEventListener('click', () => { group = button.dataset.group; filter(); });
  }
  search.addEventListener('input', () => filter());
  renderOnly.addEventListener('change', () => filter());
  byId('clear-filters').addEventListener('click', () => {
    group = '';
    search.value = '';
    renderOnly.checked = false;
    filter();
    search.focus();
  });
  function restore() {
    const saved = history.state;
    if (saved && typeof saved.search === 'string') {
      group = saved.group;
      search.value = saved.search;
      renderOnly.checked = saved.render;
    }
    filter(false);
  }
  restore();
  window.addEventListener('pageshow', () => requestAnimationFrame(restore));
}

function selectStage(tabs, selected) {
  for (const tab of tabs) {
    const active = tab === selected;
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    byId(tab.getAttribute('aria-controls')).hidden = !active;
  }
}

function metric(label, value) {
  const item = node('div');
  item.append(node('dt', label), node('dd', value ?? '—'));
  return item;
}

function setBanner(box, text, hint = '', tone = 'warn') {
  if (!text) {
    box.replaceChildren();
    box.hidden = true;
    delete box.dataset.tone;
    return;
  }
  box.dataset.tone = tone;
  const parts = [node('p', text)];
  if (hint) parts.push(node('small', hint, 'message-hint'));
  box.replaceChildren(...parts);
  box.hidden = false;
}

function drawComparison(spider, render) {
  const baseline = spider.content;
  const after = render?.rendered_content;
  const comparable = baseline && after && ['passed', 'warning'].includes(render.status);
  byId('comparison').hidden = !comparable;
  if (!comparable) return;
  const rows = [];
  for (const [key, label] of [['body_text_length', '正文字符'], ['h1_count', 'H1 数量'], ['internal_link_count', '站内链接']]) {
    const delta = after[key] - baseline[key];
    const row = node('tr');
    const th = node('th', label);
    th.scope = 'row';
    row.append(th, node('td', numbers.format(baseline[key])), node('td', numbers.format(after[key])),
      node('td', (delta > 0 ? '+' : '') + numbers.format(delta), delta ? 'changed' : 'unchanged'));
    rows.push(row);
  }
  byId('comparison-body').replaceChildren(...rows);
  const note = byId('comparison-note');
  const notes = [];
  if (spider.truncated) notes.push('原始 HTML 已截断，对比使用本次读到的内容。');
  if (render.status === 'warning') notes.push('渲染未完全结束，对比使用本次取得的 DOM。');
  note.textContent = notes.join(' ');
  note.hidden = !notes.length;
}

function variantOutcome(variant) {
  const [rawState, rawLabel] = outcome(variant.spider, false);
  const render = variant.render;
  if (!render) return [rawState, rawLabel];
  const [, renderLabel] = outcome(render, true);
  if (rawState === 'success' && render.status !== 'passed') {
    return ['warning', rawLabel + ' · ' + renderLabel];
  }
  return [rawState, rawLabel];
}

function effectiveContent(variant) {
  const render = variant.render;
  if (render && ['passed', 'warning'].includes(render.status) && render.rendered_content) {
    return { content: render.rendered_content, raw: variant.spider.content, rendered: true };
  }
  return { content: variant.spider.content || null, raw: variant.spider.content || null, rendered: false };
}

function statusPill(state, label) {
  const el = node('span', label, 'mini-pill');
  el.dataset.state = state;
  return el;
}

function diffCell(kind, text) {
  const td = node('td', null, 'diff-cell');
  const pill = node('span', text, 'diff-tag');
  pill.dataset.kind = kind;
  td.append(pill);
  return td;
}

function httpSummary(variant) {
  const req = variant.spider.request;
  const last = variant.spider.observed_responses?.at(-1);
  const code = req?.status_code ?? last?.status_code;
  if (code == null) return '—';
  const hops = req?.redirect_chain || [];
  if (!hops.length) return String(code);
  const chain = [...hops.map(h => h.status_code), code].join(' → ');
  return chain;
}

function robotsSummary(variant) {
  const allowed = variant.spider.robots?.allowed;
  if (allowed == null) return ['skipped', '待确认'];
  return allowed ? ['success', '允许抓取'] : ['error', '禁止抓取'];
}

function finalUrlOf(variant) {
  if (variant.render && ['passed', 'warning'].includes(variant.render.status) && variant.render.request?.final_url) {
    return variant.render.request.final_url;
  }
  return variant.spider.request?.final_url || '';
}

function formatMetricCell(rawVal, effVal, isRendered) {
  if (effVal == null && rawVal == null) return '—';
  if (isRendered && rawVal != null && effVal != null && rawVal !== effVal) {
    return `${numbers.format(rawVal)} → ${numbers.format(effVal)}`;
  }
  return numbers.format(effVal ?? rawVal);
}

function formatTiming(variant) {
  const s = variant.spider.request?.response_time_ms;
  const r = variant.render?.request?.render_time_ms;
  const parts = [];
  if (s != null) parts.push(`抓取 ${numbers.format(s)} ms`);
  if (r != null) parts.push(`渲染 ${numbers.format(r)} ms`);
  return parts.length ? parts.join(' · ') : '—';
}

function formatDeltaTag(delta, unit = '') {
  if (delta == null) return diffCell('muted', '—');
  if (delta === 0) return diffCell('same', '一致');
  return diffCell('changed', `MB ${delta > 0 ? '+' : ''}${numbers.format(delta)}${unit}`);
}

function drawDualComparison(pc, mb, comparison) {
  const section = byId('dual-comparison');
  const tbody = byId('dual-comparison-body');
  const parity = byId('dual-parity');
  const basis = byId('dual-basis');
  const rows = [];

  function addRow(label, pcNode, mbNode, verdictNode) {
    const tr = node('tr');
    const th = node('th', label);
    th.scope = 'row';
    const tdPc = node('td');
    const tdMb = node('td');
    if (typeof pcNode === 'string') tdPc.textContent = pcNode;
    else tdPc.append(pcNode);
    if (typeof mbNode === 'string') tdMb.textContent = mbNode;
    else tdMb.append(mbNode);
    tr.append(th, tdPc, tdMb, verdictNode);
    rows.push(tr);
  }

  const [pcRawState, pcRawLabel] = outcome(pc.spider, false);
  const [mbRawState, mbRawLabel] = outcome(mb.spider, false);
  const rawVerdict = !comparison.same_spider_status
    ? diffCell('changed', '状态不同')
    : pcRawState === 'success'
      ? diffCell('same', '均已完成')
      : diffCell('muted', '同为' + pcRawLabel);
  addRow('原始抓取', statusPill(pcRawState, pcRawLabel), statusPill(mbRawState, mbRawLabel), rawVerdict);

  const pcCode = pc.spider.request?.status_code ?? pc.spider.observed_responses?.at(-1)?.status_code;
  const mbCode = mb.spider.request?.status_code ?? mb.spider.observed_responses?.at(-1)?.status_code;
  const codeVerdict = pcCode == null && mbCode == null
    ? diffCell('muted', '未请求')
    : diffCell(comparison.same_status_code ? 'same' : 'changed', comparison.same_status_code ? '一致' : '状态不同');
  addRow('HTTP 状态', httpSummary(pc), httpSummary(mb), codeVerdict);

  const [pcRobState, pcRobLabel] = robotsSummary(pc);
  const [mbRobState, mbRobLabel] = robotsSummary(mb);
  const robVerdict = !comparison.same_robots
    ? diffCell('changed', '策略不同')
    : pcRobState === 'success'
      ? diffCell('same', '均允许')
      : diffCell('muted', '同为' + pcRobLabel);
  addRow('robots.txt', statusPill(pcRobState, pcRobLabel), statusPill(mbRobState, mbRobLabel), robVerdict);

  if (pc.render || mb.render) {
    const [pcRenState, pcRenLabel] = pc.render ? outcome(pc.render, true) : ['skipped', '未启用'];
    const [mbRenState, mbRenLabel] = mb.render ? outcome(mb.render, true) : ['skipped', '未启用'];
    const sameRender = pc.render?.status === mb.render?.status;
    const renderVerdict = !sameRender
      ? diffCell('changed', '状态不同')
      : pcRenState === 'success'
        ? diffCell('same', '均已完成')
        : diffCell('muted', '同为' + pcRenLabel);
    addRow('JavaScript 渲染', statusPill(pcRenState, pcRenLabel), statusPill(mbRenState, mbRenLabel), renderVerdict);
  }

  const pcUrl = finalUrlOf(pc);
  const mbUrl = finalUrlOf(mb);
  if (pcUrl || mbUrl) {
    const urlCell = (val) => {
      const span = node('span', val || '—', 'mono-wrap');
      return span;
    };
    const urlVerdict = pcUrl && mbUrl
      ? diffCell(comparison.same_final_url ? 'same' : 'changed', comparison.same_final_url ? '同址响应' : '独立跳转')
      : diffCell('muted', '—');
    addRow('最终地址', urlCell(pcUrl), urlCell(mbUrl), urlVerdict);
  }

  const pcEff = effectiveContent(pc);
  const mbEff = effectiveContent(mb);
  if (pcEff.content || mbEff.content) {
    const titleVerdict = pcEff.content && mbEff.content
      ? diffCell(comparison.same_title ? 'same' : 'changed', comparison.same_title ? '一致' : '标题不同')
      : diffCell('muted', '—');
    addRow(
      '页面标题',
      node('span', pcEff.content?.title || '—', 'text-wrap'),
      node('span', mbEff.content?.title || '—', 'text-wrap'),
      titleVerdict,
    );

    addRow(
      '正文字符',
      node('span', formatMetricCell(pcEff.raw?.body_text_length, pcEff.content?.body_text_length, pcEff.rendered), 'mono-num'),
      node('span', formatMetricCell(mbEff.raw?.body_text_length, mbEff.content?.body_text_length, mbEff.rendered), 'mono-num'),
      formatDeltaTag(comparison.body_text_delta),
    );

    addRow(
      'H1 数量',
      node('span', formatMetricCell(pcEff.raw?.h1_count, pcEff.content?.h1_count, pcEff.rendered), 'mono-num'),
      node('span', formatMetricCell(mbEff.raw?.h1_count, mbEff.content?.h1_count, mbEff.rendered), 'mono-num'),
      formatDeltaTag(comparison.h1_delta),
    );

    addRow(
      '站内链接',
      node('span', formatMetricCell(pcEff.raw?.internal_link_count, pcEff.content?.internal_link_count, pcEff.rendered), 'mono-num'),
      node('span', formatMetricCell(mbEff.raw?.internal_link_count, mbEff.content?.internal_link_count, mbEff.rendered), 'mono-num'),
      formatDeltaTag(comparison.internal_link_delta),
    );

    const pcCanon = pcEff.content?.canonical || '';
    const mbCanon = mbEff.content?.canonical || '';
    if (pcCanon || mbCanon) {
      const canonVerdict = comparison.same_canonical == null
        ? diffCell('muted', '—')
        : diffCell(comparison.same_canonical ? 'same' : 'changed', comparison.same_canonical ? '一致' : '指向不同');
      addRow('Canonical', node('span', pcCanon || '—', 'mono-wrap'), node('span', mbCanon || '—', 'mono-wrap'), canonVerdict);
    }
  }

  const pcTimeText = formatTiming(pc);
  const mbTimeText = formatTiming(mb);
  if (pcTimeText !== '—' || mbTimeText !== '—') {
    const pcMs = pc.spider.request?.response_time_ms;
    const mbMs = mb.spider.request?.response_time_ms;
    const timeDelta = pcMs != null && mbMs != null ? mbMs - pcMs : null;
    addRow(
      '响应耗时',
      node('span', pcTimeText, 'mono-num'),
      node('span', mbTimeText, 'mono-num'),
      timeDelta == null
        ? diffCell('muted', '—')
        : diffCell('muted', `抓取差 ${timeDelta > 0 ? '+' : ''}${numbers.format(timeDelta)} ms`),
    );
  }

  tbody.replaceChildren(...rows);

  const basisMap = {
    rendered: '内容指标优先基于 PC / 移动各自 JavaScript 渲染后的 DOM 对比（存在变化时以「原始 → 渲染」展示）。',
    raw: '内容指标基于双端原始 HTML 响应对比。',
    mixed: '仅单端完成 JavaScript 渲染，另一端采用原始 HTML 参与对比。',
  };
  basis.textContent = basisMap[comparison.content_basis] || '';
  basis.hidden = !basis.textContent;

  const bothFailedOrSkipped = pcRawState !== 'success' && mbRawState !== 'success';
  if (bothFailedOrSkipped) {
    parity.dataset.state = pcRawState === 'error' || mbRawState === 'error' ? 'error' : 'skipped';
    parity.textContent = pcRawState === 'skipped' && mbRawState === 'skipped' ? '双端均已跳过' : '双端未取得正文';
  } else if (comparison.differences.length) {
    parity.dataset.state = 'warning';
    parity.textContent = `发现 ${comparison.differences.length} 项双端差异`;
  } else {
    parity.dataset.state = 'success';
    parity.textContent = '双端结果一致';
  }

  section.hidden = false;
}

function initProfile() {
  const form = byId('simulation-form');
  const input = byId('test-url');
  const agent = byId('agent-select');
  const run = byId('run-test');
  const tabs = [...document.querySelectorAll('.evidence-tabs [role=tab]:not([hidden])')];
  let request = null;

  function targetLink(path, token = '') {
    const url = new URL(path, window.location.origin);
    if (input.value.trim()) url.searchParams.set('url', input.value.trim());
    if (token && token !== 'both') url.searchParams.set('agent', token);
    return url.pathname + url.search;
  }

  function setState(style, label) {
    byId('result-status').dataset.state = style;
    byId('result-status').textContent = label;
  }

  function pending(active) {
    run.disabled = active;
    run.querySelector('span').textContent = active ? '模拟中…' : '开始模拟';
    byId('simulation-results').setAttribute('aria-busy', String(active));
  }

  function clear() {
    request?.abort();
    request = null;
    pending(false);
    const isDual = agent.selectedOptions[0]?.dataset.mode === 'dual';
    byId('form-error').hidden = true;
    input.removeAttribute('aria-invalid');
    byId('result-body').hidden = true;
    byId('result-target').hidden = true;
    byId('dual-comparison').hidden = true;
    byId('device-switcher').hidden = true;
    setBanner(byId('outcome-message'), '');
    setBanner(byId('variant-message'), '');
    byId('result-empty').hidden = false;
    byId('empty-title').textContent = input.value.trim() ? '等待开始模拟' : '等待网页地址';
    byId('empty-hint').textContent = isDual
      ? '开始模拟后，将同时检测 PC 桌面端与 MB 移动端，并展示双端对比与完整证据。'
      : '开始模拟后，可查看访问规则、HTTP 状态和网页内容。';
    byId('back-catalog').href = targetLink('/crawler-test');
    setState('idle', '待模拟');
  }

  function renderUaList(entries) {
    const container = byId('profile-ua-list');
    if (entries.length === 1 && entries[0].label === 'User-Agent') {
      container.replaceChildren(node('code', entries[0].ua));
      return;
    }
    container.replaceChildren(...entries.map(item => {
      const wrap = node('div', null, 'ua-item');
      wrap.append(node('small', item.label), node('code', item.ua));
      return wrap;
    }));
  }

  function profileChanged() {
    clear();
    const opt = agent.selectedOptions[0];
    if (!opt) return;
    byId('agent-token').textContent = opt.dataset.token || agent.value;
    byId('agent-capability').textContent = opt.dataset.capability || '';
    const badges = JSON.parse(opt.dataset.badges || '[]');
    const badgeWrap = byId('device-badges');
    badgeWrap.replaceChildren(...badges.map(text => node('span', text)));
    badgeWrap.hidden = !badges.length;
    renderUaList(JSON.parse(opt.dataset.uas || '[]'));
    byId('panel-spider').dataset.preset = opt.dataset.headers || '{}';
    const renderPanel = byId('panel-render');
    if (renderPanel) renderPanel.dataset.preset = opt.dataset.renderHeaders || '{}';
  }

  function showError(message, fieldError = false) {
    const box = byId('form-error');
    box.textContent = message;
    box.hidden = false;
    if (fieldError) {
      input.setAttribute('aria-invalid', 'true');
      input.focus();
    }
    setState('error', '未完成');
    byId('empty-title').textContent = '尚未取得模拟结果';
    byId('empty-hint').textContent = '请根据上方提示重新提交。';
  }

  function renderVariant(variant, { resetStageTab = true, suppressReason = '' } = {}) {
    const { spider, render } = variant;
    const renderLabel = render ? outcome(render, true)[1] : '仅原始抓取';
    const rules = spider.robots || {};
    const last = spider.observed_responses?.at(-1);
    const code = spider.request?.status_code ?? last?.status_code;
    const time = spider.request?.response_time_ms;
    const policy = rules.allowed == null ? '待确认' : rules.allowed ? '允许抓取' : '禁止抓取';

    const localReason = spider.reason || (render?.status !== 'passed' ? render?.reason : '') || '';
    const showLocal = localReason && localReason !== suppressReason;
    const localTone = spider.status === 'failed' || render?.status === 'failed' ? 'error' : 'warn';
    setBanner(
      byId('variant-message'),
      showLocal ? localReason : '',
      showLocal ? friendlyHint(spider.reason || '', rules) : '',
      localTone,
    );

    byId('result-metrics').replaceChildren(
      metric(spider.request || !last ? 'HTTP 状态' : '最近响应', code),
      metric('robots.txt', policy),
      metric('抓取耗时', time == null ? null : numbers.format(time) + ' ms'),
      metric('JavaScript 渲染', renderLabel),
    );
    drawComparison(spider, render);
    drawStage(byId('panel-spider'), spider, { preset: variant.preset_headers });
    if (render && byId('panel-render')) {
      drawStage(byId('panel-render'), render, {
        preset: variant.render_preset_headers,
        viewport: variant.viewport,
      });
    }
    if (resetStageTab) selectStage(tabs, tabs[0]);
  }

  function showDualResult(data) {
    const [pc, mb] = data.variants;
    const comparison = data.comparison || { differences: [] };
    const [pcState, pcLabel] = variantOutcome(pc);
    const [mbState, mbLabel] = variantOutcome(mb);
    const [pcRawState] = outcome(pc.spider, false);
    const [mbRawState] = outcome(mb.spider, false);

    let overallState = 'success';
    let overallLabel = '双端完成';
    if (pcState === 'success' && mbState === 'success') {
      overallState = comparison.differences.length ? 'warning' : 'success';
      overallLabel = comparison.differences.length ? '双端完成 · 存在差异' : '双端完成';
    } else if (pcRawState === 'skipped' && mbRawState === 'skipped') {
      overallState = 'skipped';
      overallLabel = '双端已跳过';
    } else if (pcRawState === 'error' && mbRawState === 'error') {
      overallState = 'error';
      overallLabel = '双端失败';
    } else if (pcRawState === 'success' && mbRawState === 'success') {
      const bothRendered = ['passed', 'warning'].includes(pc.render?.status)
        && ['passed', 'warning'].includes(mb.render?.status);
      overallState = 'warning';
      overallLabel = bothRendered ? '双端抓取完成 · 部分渲染' : '双端抓取完成 · 渲染未完成';
    } else {
      overallState = 'warning';
      overallLabel = `PC ${pcLabel} · MB ${mbLabel}`;
    }

    setState(overallState, overallLabel);
    byId('result-target').textContent = `${data.url}　·　${data.agent}　·　PC + MB 双端对比`;
    byId('result-target').hidden = false;

    const pcReason = pc.spider.reason || (pc.render?.status !== 'passed' ? pc.render?.reason : '') || '';
    const mbReason = mb.spider.reason || (mb.render?.status !== 'passed' ? mb.render?.reason : '') || '';
    let sharedReason = '';

    if (pcReason && pcReason === mbReason) {
      sharedReason = pcReason;
      const tone = pcRawState === 'error' ? 'error' : 'warn';
      setBanner(byId('outcome-message'), sharedReason, friendlyHint(pc.spider.reason || '', pc.spider.robots), tone);
    } else if (pcRawState === 'success' && mbRawState === 'success') {
      if (comparison.differences.length) {
        setBanner(
          byId('outcome-message'),
          `检测到 PC 与移动端存在 ${comparison.differences.length} 项差异：${comparison.differences.join('、')}。`,
          '可在下方对比表快速核对，并切换 PC 桌面端 / MB 移动端查看各自完整源码与请求头。',
          'warn',
        );
      } else {
        setBanner(
          byId('outcome-message'),
          'PC 桌面端与 MB 移动端抓取结果一致。',
          '',
          'success',
        );
      }
    } else {
      const notes = [];
      if (pcReason) notes.push(`PC 桌面端：${pcReason}`);
      if (mbReason) notes.push(`MB 移动端：${mbReason}`);
      setBanner(
        byId('outcome-message'),
        notes.join('；'),
        friendlyHint(pc.spider.reason || mb.spider.reason || '', pc.spider.robots || mb.spider.robots),
        pcRawState === 'error' || mbRawState === 'error' ? 'error' : 'warn',
      );
    }

    drawDualComparison(pc, mb, comparison);

    const switcher = byId('device-switcher');
    const deviceTabs = data.variants.map((variant, index) => {
      const [vState, vLabel] = variantOutcome(variant);
      const btn = node('button', null, 'device-tab');
      btn.type = 'button';
      btn.setAttribute('role', 'tab');
      btn.dataset.index = String(index);
      const vp = variant.viewport ? `${variant.viewport.width}×${variant.viewport.height}` : '';
      const head = node('span', null, 'device-tab-main');
      head.append(node('strong', variant.device_label || variant.purpose));
      if (vp) head.append(node('small', vp));
      btn.append(head, statusPill(vState, vLabel));
      return btn;
    });

    function activateDevice(index, resetStageTab) {
      deviceTabs.forEach((btn, idx) => {
        const active = idx === index;
        btn.setAttribute('aria-selected', String(active));
        btn.tabIndex = active ? 0 : -1;
      });
      renderVariant(data.variants[index], { resetStageTab, suppressReason: sharedReason });
    }

    deviceTabs.forEach((btn, index) => {
      btn.addEventListener('click', () => activateDevice(index, false));
      btn.addEventListener('keydown', event => {
        const targets = {
          ArrowRight: (index + 1) % deviceTabs.length,
          ArrowLeft: (index + deviceTabs.length - 1) % deviceTabs.length,
          Home: 0,
          End: deviceTabs.length - 1,
        };
        if (!(event.key in targets)) return;
        event.preventDefault();
        const next = targets[event.key];
        activateDevice(next, false);
        deviceTabs[next].focus();
      });
    });

    switcher.replaceChildren(...deviceTabs);
    switcher.hidden = false;
    activateDevice(0, true);
  }

  function showSingleResult(data) {
    byId('dual-comparison').hidden = true;
    byId('device-switcher').hidden = true;
    const [state, label] = variantOutcome(data);
    setState(state, label);
    const vp = data.viewport ? ` (${data.viewport.width}×${data.viewport.height})` : '';
    const deviceSuffix = data.device_label ? `　·　${data.device_label}${vp}` : '';
    byId('result-target').textContent = `${data.url}　·　${data.agent}${deviceSuffix}`;
    byId('result-target').hidden = false;

    const reason = data.spider.reason || (data.render?.status !== 'passed' ? data.render?.reason : '') || '';
    const tone = data.spider.status === 'failed' || data.render?.status === 'failed' ? 'error' : 'warn';
    setBanner(byId('outcome-message'), reason, friendlyHint(data.spider.reason || '', data.spider.robots), tone);
    renderVariant(data, { resetStageTab: true, suppressReason: reason });
  }

  function showResult(data) {
    if (data.mode === 'dual' && Array.isArray(data.variants) && data.variants.length >= 2) {
      showDualResult(data);
    } else {
      showSingleResult(data);
    }
    byId('result-empty').hidden = true;
    byId('result-body').hidden = false;
    byId('result-title').focus({ preventScroll: true });
    byId('simulation-results').scrollIntoView({ block: 'nearest' });
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    clear();
    let url;
    try {
      const value = input.value.trim();
      const hasScheme = /^[a-z][\w+.-]*:/i.test(value) && !/^[\w.-]+:\d+(?:[/?#]|$)/.test(value);
      url = new URL(hasScheme ? value : 'https://' + value);
      if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || !value) throw new Error();
    } catch {
      showError('请输入有效的 HTTP 或 HTTPS 网页地址。', true);
      return;
    }
    const isDual = agent.selectedOptions[0]?.dataset.mode === 'dual';
    const current = new AbortController();
    request = current;
    pending(true);
    setState('loading', isDual ? '双端模拟中' : '模拟中');
    byId('empty-title').textContent = isDual ? '正在同时获取 PC 与移动端响应' : '正在获取网页响应';
    byId('empty-hint').textContent = isDual
      ? '正在分别检查 robots.txt，并按 PC 桌面端与 MB 移动端标识抓取与渲染网页。'
      : '正在检查 robots.txt 并按所选标识访问网页。';
    history.replaceState(null, '', targetLink(location.pathname, agent.value));
    try {
      const response = await fetch('/api/crawler/test', {
        method: 'POST',
        signal: current.signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: url.href, platform: form.dataset.platform, agent: agent.value }),
      });
      const json = await response.json();
      if (request !== current) return;
      if (!response.ok || !json.ok) { showError(json.error || '服务暂时不可用，请稍后重试。', response.status === 400); return; }
      showResult(json.result);
    } catch {
      if (request === current) showError('未能取得模拟响应，请检查服务连接后重试。');
    } finally {
      if (request === current) { request = null; pending(false); }
    }
  });
  input.addEventListener('input', clear);
  agent.addEventListener('change', profileChanged);
  byId('platform-select').addEventListener('change', event => {
    request?.abort();
    location.assign(targetLink('/crawler-test/' + encodeURIComponent(event.target.value)));
  });
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => selectStage(tabs, tab));
    tab.addEventListener('keydown', event => {
      const targets = {
        ArrowRight: (index + 1) % tabs.length,
        ArrowLeft: (index + tabs.length - 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      };
      if (!(event.key in targets)) return;
      event.preventDefault();
      const next = tabs[targets[event.key]];
      selectStage(tabs, next);
      next.focus();
    });
  });
  profileChanged();
  window.addEventListener('pageshow', () => requestAnimationFrame(() => {
    byId('platform-select').value = form.dataset.platform;
    const expectedToken = agent.selectedOptions[0]?.dataset.token || agent.value;
    if (byId('agent-token').textContent !== expectedToken) profileChanged();
  }));
}

if (byId('catalog')) initCatalog();
if (byId('simulation-form')) initProfile();
