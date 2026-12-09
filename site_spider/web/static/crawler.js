import { drawStage, node, outcome } from './crawler-evidence.js';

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
          if (agents.length > 1) {
            const match = agents.find(([token]) => terms.includes(token.toLowerCase()))
              || agents.find(([token, purpose]) => terms.some(term => (token + ' ' + purpose).toLowerCase().includes(term)));
            const token = (match || agents[0])[0];
            row.querySelector('code').textContent = token;
            const link = row.querySelector('a');
            const url = new URL(link.href);
            if (token === agents[0][0]) url.searchParams.delete('agent');
            else url.searchParams.set('agent', token);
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
    if (token) url.searchParams.set('agent', token);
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
    byId('form-error').hidden = true;
    input.removeAttribute('aria-invalid');
    byId('result-body').hidden = true;
    byId('result-target').hidden = true;
    byId('result-empty').hidden = false;
    byId('empty-title').textContent = input.value.trim() ? '等待开始模拟' : '等待网页地址';
    byId('empty-hint').textContent = '开始模拟后，可查看访问规则、HTTP 状态和网页内容。';
    byId('back-catalog').href = targetLink('/crawler-test');
    setState('idle', '待模拟');
  }

  function profileChanged() {
    clear();
    const headers = agent.selectedOptions[0].dataset.headers;
    byId('profile-ua').textContent = JSON.parse(headers)['User-Agent'];
    byId('agent-token').textContent = agent.value;
    byId('panel-spider').dataset.preset = headers;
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

  function showResult(data) {
    const { spider, render } = data;
    const [rawState, rawLabel] = outcome(spider, false);
    const renderLabel = render ? outcome(render, true)[1] : '仅原始抓取';
    const rules = spider.robots || {};
    const last = spider.observed_responses?.at(-1);
    const code = spider.request?.status_code ?? last?.status_code;
    const time = spider.request?.response_time_ms;
    const policy = rules.allowed == null ? '待确认' : rules.allowed ? '允许抓取' : '禁止抓取';
    setState(rawState === 'success' && render && render.status !== 'passed' ? 'warning' : rawState,
      rawState === 'success' && render && render.status !== 'passed' ? rawLabel + ' · ' + renderLabel : rawLabel);
    byId('result-target').textContent = data.url + '　·　' + data.agent;
    byId('result-target').hidden = false;
    byId('result-metrics').replaceChildren(metric(spider.request || !last ? 'HTTP 状态' : '最近响应', code),
      metric('robots.txt', policy), metric('抓取耗时', time == null ? null : numbers.format(time) + ' ms'),
      metric('JavaScript 渲染', renderLabel));
    const message = byId('outcome-message');
    message.textContent = spider.reason || render?.reason || '';
    message.hidden = !message.textContent;
    drawComparison(spider, render);
    drawStage(byId('panel-spider'), spider);
    if (render) drawStage(byId('panel-render'), render);
    selectStage(tabs, tabs[0]);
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
    const current = new AbortController();
    request = current;
    pending(true);
    setState('loading', '模拟中');
    byId('empty-title').textContent = '正在获取网页响应';
    byId('empty-hint').textContent = '正在检查 robots.txt 并按所选标识访问网页。';
    history.replaceState(null, '', targetLink(location.pathname, agent.value));
    try {
      const response = await fetch('/api/crawler/test', { method: 'POST', signal: current.signal,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: url.href, platform: form.dataset.platform, agent: agent.value }) });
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
      const targets = { ArrowRight: (index + 1) % tabs.length, ArrowLeft: (index + tabs.length - 1) % tabs.length,
        Home: 0, End: tabs.length - 1 };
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
    if (byId('agent-token').textContent !== agent.value) profileChanged();
  }));
}

if (byId('catalog')) initCatalog();
if (byId('simulation-form')) initProfile();
