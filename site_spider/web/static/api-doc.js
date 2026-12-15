'use strict';

const $ = id => document.getElementById(id);
const json = value => JSON.stringify(value, null, 2);
const operations = new Map();
const context = {};
const sameOrigin = { mode: 'same-origin', redirect: 'error' };
let current, activeRequest, platforms, token = '', output = '', noticeTimer;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function describe(node, text) {
  node.replaceChildren(...text.split('\x60').map((part, i) => i % 2 ? element('code', part) : part));
}

function link(id, text) {
  const anchor = element('a', text);
  anchor.href = '#' + id;
  return anchor;
}

function notice(message) {
  $('notice').textContent = message;
  $('notice').hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { $('notice').hidden = true; }, 2500);
}

async function copy(value) {
  try {
    await navigator.clipboard.writeText(value);
  } catch {
    // HTTP deployments outside localhost may not provide the Clipboard API.
    const area = element('textarea');
    area.value = value;
    area.style.cssText = 'position:fixed;top:0;left:-9999px';
    document.body.append(area);
    area.select();
    const copied = document.execCommand?.('copy');
    area.remove();
    if (!copied) return notice('浏览器无法复制，请手动选择内容。');
  }
  notice('已复制');
}

function authHeaders() {
  return token ? { 'X-API-Token': token } : {};
}

document.querySelectorAll('[data-copy]').forEach(button => button.onclick = () => {
  const id = button.dataset.copy;
  copy(id === 'output' ? output : $(id).textContent);
});
document.querySelectorAll('[data-auth]').forEach(button => button.onclick = () => {
  $('token').value = token;
  $('auth').returnValue = '';
  $('auth').showModal();
  $('token').focus();
});
$('dismiss').onclick = () => $('auth').close('cancel');
$('clear').onclick = () => $('auth').close('clear');
$('auth').onclose = () => {
  const action = $('auth').returnValue;
  if (action === 'apply' || action === 'clear') {
    token = action === 'clear' ? '' : $('token').value.trim();
    $('token-label').textContent = token ? '已设置 Token' : '设置 Token';
    $('token-label').parentElement.classList.toggle('applied', Boolean(token));
    if (current?.operationId === 'simulate') loadPlatforms();
    notice(token ? '已应用于本页调试请求' : '已清除调试令牌');
  }
  $('token').value = '';
};

function setupMenu(spec) {
  const groups = new Map();
  for (const [path, methods] of Object.entries(spec.paths)) {
    for (const [verb, op] of Object.entries(methods)) {
      const group = op.tags[0];
      if (!groups.has(group)) {
        const section = element('div');
        section.append(element('h2', group));
        groups.set(group, section);
        $('sections').append(section);
      }
      const method = verb.toUpperCase();
      const body = op.requestBody?.content['application/json'];
      const fields = body ? Object.entries(body.schema.properties).map(([name, schema]) => ({
        name, schema, in: 'body', description: schema.description,
        required: body.schema.required.includes(name), example: body.example[name],
      })) : op.parameters;
      operations.set(op.operationId, { ...op, group, path, method, body, fields });
      const item = link(op.operationId, op.summary);
      item.dataset.search = [group, op.summary, path, method, op.operationId].join(' ').toLowerCase();
      item.prepend(element('span', method, 'method ' + verb));
      groups.get(group).append(item);
    }
  }
  $('filter').oninput = () => {
    const words = $('filter').value.toLowerCase().trim().split(/\s+/);
    for (const section of $('sections').children) {
      for (const item of section.querySelectorAll('a')) {
        item.hidden = !words.every(word => (item.dataset.search || item.textContent).includes(word));
      }
      section.hidden = !section.querySelector('a:not([hidden])');
    }
    $('no-matches').hidden = !!$('sections').querySelector('a:not([hidden])');
  };
  $('menu').onclick = () => {
    const expanded = $('menu').getAttribute('aria-expanded') === 'true';
    $('menu').setAttribute('aria-expanded', String(!expanded));
    if (!expanded) $('filter').focus();
  };
  $('sections').onclick = event => {
    if (event.target.closest('a')) $('menu').setAttribute('aria-expanded', 'false');
  };
}

function navigate() {
  const id = location.hash.slice(1) || 'quickstart';
  activeRequest?.abort();
  activeRequest = null;
  current = operations.get(id);
  $('menu').setAttribute('aria-expanded', 'false');
  $('filter').value = '';
  $('filter').oninput();
  $('guide').hidden = !!current;
  $('endpoint').hidden = !current;
  if (current) showEndpoint();
  delete context.preview;
  const anchor = (current || ['authentication', 'errors'].includes(id)) ? id : 'quickstart';
  const selected = $('sections').querySelector('a[href="#' + anchor + '"]');
  $('sections').querySelector('[aria-current]')?.removeAttribute('aria-current');
  selected.setAttribute('aria-current', 'location');
  $('current').textContent = current?.summary || selected.textContent;
  document.title = $('current').textContent + ' · Site Spider API';
  if (selected.offsetTop > $('sidebar').scrollTop + $('sidebar').clientHeight - 50 ||
      selected.offsetTop < $('sidebar').scrollTop) {
    $('sidebar').scrollTop = Math.max(0, selected.offsetTop - 100);
  }
  if (current || anchor === 'quickstart') window.scrollTo(0, 0);
  else $(anchor).scrollIntoView();
}

// Keep secrets out of displayed commands. Quote literal user input for POSIX shells.
function shell(value) {
  return "'" + value.replaceAll("'", "'\\''") + "'";
}

function showCurl(target, op, path, body) {
  const node = $(target);
  node.replaceChildren(element('span', 'curl', 'literal'));
  if (op.operationId === 'taskStream') node.append(' -N');
  if (op.operationId === 'download') node.append(' -OJ');
  node.append(element('span', ' -X ' + op.method, 'flag'), ' \\\n  ', shell(location.origin + path));
  if (op.operationId !== 'health') node.append(" \\\n  -H 'X-API-Token: YOUR_API_TOKEN'");
  if (!body) return;
  node.append(" \\\n  -H 'Content-Type: application/json' \\\n  -d '{\n");
  const entries = Object.entries(body);
  entries.forEach(([key, value], i) => {
    node.append('    ', element('span', json(key), 'field'), ': ',
      element('span', shell(json(value)).slice(1, -1), 'literal'), i < entries.length - 1 ? ',\n' : '\n');
  });
  node.append("  }'");
}

function showFlow(id) {
  const op = operations.get(id);
  const simulate = id === 'simulate';
  document.querySelectorAll('[data-flow]').forEach(button => {
    button.setAttribute('aria-pressed', String(id === button.dataset.flow));
  });
  $('crawl-steps').hidden = simulate;
  $('simulation-steps').hidden = !simulate;
  $('try').href = '#' + id;
  $('try').querySelector('span').textContent = simulate ? '调试爬虫模拟' : '调试站点爬取';
  $('mode-label').textContent = simulate ? '同步请求' : '异步任务';
  showCurl('quick-code', op, op.path, op.body.example);
}

function showEndpoint() {
  $('group').textContent = current.group;
  $('title').textContent = current.summary;
  $('path').textContent = current.path;
  $('method').textContent = current.method;
  $('method').className = 'method ' + current.method.toLowerCase();
  describe($('description'), current.description);
  const success = current.responses['200'];
  describe($('returns'), success.description);
  const example = Object.values(success.content)[0].example;
  $('example-box').hidden = example == null;
  $('example').textContent = typeof example === 'string' ? example : json(example);
  $('params-note').textContent = current.body ? 'JSON 请求体。下列为内置默认值，部署时可通过服务配置调整。'
    : current.fields.length ? '路径参数必填。查询参数可按需组合。' : '无需传参。';
  $('params').replaceChildren();
  for (const field of current.fields) {
    const s = field.schema;
    const term = element('dt', field.name);
    const location = { path: '路径', query: '查询', body: 'JSON' }[field.in];
    term.append(element('small', location + ' · ' + s.type));
    if (field.required) term.append(element('b', '必填'));
    if (s.default != null) term.append(element('small', '默认 ' + s.default));
    if (s.minimum != null) term.append(element('small', s.maximum ? s.minimum + '–' + s.maximum : '≥ ' + s.minimum));
    const desc = element('dd');
    describe(desc, field.description);
    if (s.enum && !s.enum.every(value => field.description.includes(value))) {
      desc.append(' ', element('code', s.enum.join(' / ')));
    }
    const row = element('div');
    row.append(term, desc);
    $('params').append(row);
  }
  resetEditor();
}

function createControl(field) {
  const { schema: s, name } = field;
  const items = s.type === 'boolean' ? ['true', 'false'] : s.enum;
  const control = element(items ? 'select' : 'input');
  const placeholder = s.default != null ? '默认 ' + s.default : '可选';
  if (items) {
    if (!field.required) control.add(new Option(placeholder, ''));
    for (const item of items) control.add(new Option(item, item));
  } else {
    if (['integer', 'number'].includes(s.type)) {
      control.type = 'number';
      control.step = s.type === 'integer' ? '1' : 'any';
      if (s.minimum != null) control.min = s.minimum;
      if (s.maximum != null) control.max = s.maximum;
    }
    if (s.maxLength) control.maxLength = s.maxLength;
    control.placeholder = field.in === 'path' ? '例如 ' + field.example : placeholder;
    control.autocomplete = 'off';
    control.spellcheck = false;
  }
  control.name = name;
  control.required = field.required;
  control.title = field.description;
  if (field.in === 'path') control.value = context[name] || (name === 'filename' ? field.example : '');
  else if (field.example != null) control.value = field.example;
  else if (['page', 'page_size'].includes(name)) control.value = s.default;
  return control;
}

function resetEditor() {
  activeRequest?.abort();
  activeRequest = null;
  $('inputs').replaceChildren();
  $('extra').replaceChildren();
  const preview = current.operationId === 'startTask' ? context.preview : null;
  $('options').open = Boolean(preview?.cache_dir || preview?.ignore_query_params != null);
  const main = ['url', 'scope', 'max_pages', 'cache_mode', 'crawl_mode', 'js_render_mode', 'page', 'page_size',
    'search', 'crawl_state', 'agent', 'custom_subpath'];
  for (const field of current.fields) {
    if (field.schema.deprecated) continue;
    const control = createControl(field);
    if (preview && Object.hasOwn(preview, field.name)) control.value = preview[field.name];
    const label = element('label', field.name);
    if (field.required) label.append(element('b', ' *'));
    if (field.in === 'path' || ['url', 'cache_dir', 'custom_subpath', 'agent', 'platform'].includes(field.name)) {
      label.className = 'wide';
    }
    label.append(control);
    const prominent = field.required || main.includes(field.name) || current.fields.length <= 6;
    $(prominent ? 'inputs' : 'extra').append(label);
  }
  $('options').hidden = !$('extra').childElementCount;
  $('reset').hidden = !current.fields.length;
  $('form-note').textContent = current.operationId === 'startTask' ? '发送后会在当前服务上创建真实任务。' : '';
  $('next').hidden = true;
  $('next').replaceChildren();
  $('output').textContent = '';
  $('response-tab').disabled = true;
  $('send').disabled = false;
  $('cancel').hidden = true;
  $('send').querySelector('span').textContent = current.operationId === 'download' ? '下载文件' : '发送请求';
  output = '';
  showResponse(false);
  if (current.operationId === 'simulate') loadPlatforms();
  updateCurl();
}

function selectAgent(keep) {
  const form = $('request').elements;
  const platform = platforms?.find(p => p.id === form.platform.value);
  if (!platform) {
    if (!keep) form.agent.value = '';
    return;
  }
  const select = element('select');
  select.name = 'agent';
  select.add(new Option('使用平台默认值', ''));
  for (const agent of platform.agents) select.add(new Option(agent.id + ' · ' + agent.purpose, agent.id));
  if (platform.supports_dual) select.add(new Option('both · 桌面与移动双端对比', 'both'));
  select.value = keep && [...select.options].some(o => o.value === form.agent.value)
    ? form.agent.value : platform.default_agent;
  form.agent.replaceWith(select);
  $('form-note').textContent = '标识类型 · ' + platform.identity;
  updateCurl();
}

async function loadPlatforms() {
  const select = $('request').elements.platform;
  try {
    if (!platforms) {
      const response = await fetch(operations.get('platforms').path, { ...sameOrigin, headers: authHeaders() });
      if (!response.ok) throw new Error(response.status);
      platforms = (await response.json()).platforms;
    }
    if (!select.isConnected) return;
    for (const option of select.options) {
      const platform = platforms.find(p => p.id === option.value);
      if (platform) option.textContent = platform.name + ' · ' + platform.id;
    }
    selectAgent(true);
  } catch (error) {
    if (select.isConnected) $('form-note').textContent = error.message === '401'
      ? '设置有效 Token 后可选择爬虫标识，也可留空使用默认值。' : '平台目录暂不可用，可手动填写标识或留空。';
  }
}

function readRequest() {
  const form = $('request').elements;
  let path = current.path;
  const query = new URLSearchParams();
  const body = current.body ? {} : null;
  const params = {};
  for (const { name, schema, in: source, example } of current.fields) {
    const control = form.namedItem(name);
    if (!control) continue;
    const value = control.value.trim();
    control.setCustomValidity('');
    if (control.required && !value) control.setCustomValidity('请填写 ' + name);
    if (source === 'path') {
      if (value === '.' || value === '..') control.setCustomValidity('请填写有效的路径参数');
      params[name] = value;
      path = path.replace('{' + name + '}', encodeURIComponent(value || example));
    } else if (value && source === 'query') {
      query.set(name, value);
    } else if (value) {
      body[name] = schema.type === 'boolean' ? value === 'true' : schema.type === 'string' ? value : Number(value);
    }
  }
  if (query.toString()) path += '?' + query;
  return { path, body, params };
}

function updateCurl() {
  const { path, body } = readRequest();
  showCurl('curl', current, path, body);
}

function showResponse(visible) {
  $('response').hidden = !visible;
  $('curl').hidden = visible;
  $('request-tab').setAttribute('aria-pressed', String(!visible));
  $('response-tab').setAttribute('aria-pressed', String(visible));
  $('copy-output').dataset.copy = visible ? 'output' : 'curl';
}

$('reset').onclick = resetEditor;
$('request').oninput = event => {
  if (event.target.name === 'platform') selectAgent(false);
  updateCurl();
};
$('request-tab').onclick = () => showResponse(false);
$('response-tab').onclick = () => showResponse(true);
$('cancel').onclick = () => activeRequest?.abort();

function followUp(data, params, body) {
  const next = $('next');
  const links = [];
  if (data.task?.task_id) {
    context.task_id = data.task.task_id;
    context.domain = data.task.domain_dir_name;
    links.push('taskStatus', 'taskUrls', 'taskTree', 'domainOverview');
  } else if (data.preview) {
    links.push('startTask');
  } else if (data.platforms) {
    links.push('simulate');
  } else if (data.domains?.length) {
    context.domain = data.domains[0].domain;
    links.push('domainOverview', 'domainUrls');
  }
  if (params.task_id) context.task_id = params.task_id;
  if (params.domain) context.domain = params.domain;
  if (data.task || data.domains || params.domain) delete context.filename;
  const files = data.files || data.export?.files || data.task?.exported_files;
  if (files?.length) {
    context.filename = (files.find(file => file.name.endsWith('.xlsx')) || files.find(file => file.name === 'urls.csv') || files[0]).name;
    links.push('download');
  }
  for (const id of links) {
    if (id === current.operationId) continue;
    const anchor = link(id, operations.get(id).summary);
    if (id === 'startTask') anchor.onclick = () => {
      // Keep the directory chosen during preview even if another task starts in between.
      const matched = data.preview.cache_info?.domain;
      context.preview = { scope: '', ...body };
      if (matched && ['supplement', 'clear'].includes(body.cache_mode)) context.preview.cache_dir = matched;
    };
    next.append(anchor);
  }
  next.hidden = !next.childElementCount;
}

function displayResult(text, status, failed = false) {
  output = text;
  const limit = 80000;
  $('output').textContent = text.length > limit ? text.slice(0, limit) + '\n… 预览已截断，复制可获取完整响应。' : text;
  $('status').textContent = status;
  $('status').classList.toggle('failed', failed);
}

async function readStream(response, controller) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let text = '';
  while (true) {
    const { done, value } = await reader.read();
    if (controller !== activeRequest) return;
    text = (text + decoder.decode(value, { stream: !done })).slice(-64000);
    displayResult(text, done ? 'HTTP 200 · 事件流已结束' : 'HTTP 200 · 正在接收最近的事件');
    if (done) return;
  }
}

async function download(response, filename) {
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = element('a');
  anchor.href = url;
  anchor.download = filename.split('/').pop();
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
  return '已请求下载 ' + filename + '，共 ' + blob.size.toLocaleString() + ' 字节。';
}

$('request').onsubmit = async event => {
  event.preventDefault();
  if (activeRequest) return;
  const { path, body, params } = readRequest();
  if (!$('request').reportValidity()) return;
  const id = current.operationId;
  if (id === 'startTask' && body.cache_mode === 'clear' &&
      !confirm('将清空 ' + (body.cache_dir || '最近匹配的任务目录') + ' 中的缓存与旧报表并重新抓取。确定继续？')) return;
  if (id === 'stopTask' && !confirm('确定停止任务 ' + params.task_id + ' 并导出当前结果？')) return;
  if (id === 'regenerateSummary' && !confirm('将覆盖 ' + params.domain + ' 中的同名报表。确定重新生成？')) return;
  const controller = new AbortController();
  activeRequest = controller;
  const started = performance.now();
  $('send').disabled = true;
  $('cancel').hidden = false;
  $('response-tab').disabled = false;
  $('next').hidden = true;
  $('next').replaceChildren();
  showResponse(true);
  displayResult('', '正在请求…');
  try {
    const headers = id === 'health' ? {} : authHeaders();
    if (body) headers['Content-Type'] = 'application/json';
    const response = await fetch(path, {
      method: current.method, headers, body: body ? JSON.stringify(body) : undefined,
      ...sameOrigin, signal: controller.signal,
    });
    if (controller !== activeRequest) return;
    if (id === 'taskStream' && response.ok) return await readStream(response, controller);
    let data, text;
    if (id === 'download' && response.ok) {
      text = await download(response, params.filename);
    } else {
      text = await response.text();
      try { data = JSON.parse(text); } catch { /* Show non-JSON proxy errors as plain text. */ }
    }
    if (controller !== activeRequest) return;
    let failed = !response.ok || data?.ok === false || data?.task?.status === 'error';
    const duration = Math.round(performance.now() - started);
    let status = 'HTTP ' + response.status + ' · ' + duration + ' ms';
    if (data?.task?.status) status += ' · ' + data.task.status;
    if (data?.result) {
      for (const variant of data.result.variants || [data.result]) {
        status += '\n' + variant.agent_id + ' · 抓取 ' + variant.spider.status;
        if (variant.render) status += ' · 渲染 ' + variant.render.status;
        if (variant.spider.status !== 'passed' || (variant.render && variant.render.status !== 'passed')) failed = true;
      }
      const differences = data.result.comparison?.differences;
      if (differences?.length) status += '\n' + differences.join('、');
    }
    if (response.status === 401) status += ' · 请检查 Token';
    displayResult(data ? json(data) : text, status, failed);
    if (data?.ok) followUp(data, params, body);
  } catch (error) {
    if (controller !== activeRequest) return;
    if (error.name === 'AbortError') displayResult(output, '已取消等待，服务端任务仍可能继续执行。');
    else displayResult(error.message, '请求未完成，请检查服务地址与连接。', true);
  } finally {
    if (controller === activeRequest) {
      activeRequest = null;
      $('send').disabled = false;
      $('cancel').hidden = true;
    }
  }
};

async function init() {
  $('base-url').textContent = location.origin + '/api';
  const response = await fetch('/openapi.json', sameOrigin);
  if (!response.ok) throw new Error('无法读取接口定义');
  setupMenu(await response.json());
  document.querySelectorAll('[data-flow]').forEach(button => button.onclick = () => showFlow(button.dataset.flow));
  showFlow('startTask');
  window.addEventListener('hashchange', navigate);
  navigate();
}

init().catch(error => {
  $('load-error').hidden = false;
  console.error(error);
});
