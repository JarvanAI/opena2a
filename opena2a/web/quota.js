'use strict';

const providers = {
  claude: ['Claude', '✳'],
  codex: ['Codex', '›_'],
  antigravity: ['Antigravity', '✦'],
  grok: ['Grok', '╱'],
  cursor: ['Cursor', '◈'],
  dsh: ['DSH · DeepSeek', '≈'],
};
const pools = {
  gemini: 'Gemini', 'claude-gpt': 'Claude / GPT', argon: 'Argon',
  'cursor-models': 'Cursor Models', other: 'Other Models',
};
const periods = { '5h': '5 小时', weekly: '每周', monthly: '每月' };
const poolOrder = ['default', ...Object.keys(pools)];
const periodOrder = Object.keys(periods);
const messages = {
  agy_usage_error: 'Antigravity 暂未返回额度',
  agy_invalid_time: 'Antigravity 返回的采集时间无效',
  grok_inactive_untracked: '非活跃账号暂无额度来源',
  no_data: '暂无额度读数', untracked: '尚无额度窗口',
  dsh_credential_unverified: 'DSH 凭证权限验证未通过',
  dsh_credential_missing: 'DSH 尚未配置 DeepSeek 凭证',
  dsh_network: 'DeepSeek 连接失败',
  dsh_invalid_response: 'DeepSeek 返回的余额格式无效',
  dsh_account_unresolved: '无法确定余额对应的 DSH 账号',
  stale: '读数已过期', reset_passed: '重置时间已到，等待新读数', paused: '账号已暂停',
};

const accounts = document.querySelector('#accounts');
const summary = document.querySelector('#summary');
const forecastSummary = document.querySelector('#forecast-summary');
const filters = document.querySelector('#provider-filters');
const reload = document.querySelector('#reload');
const sources = document.querySelector('#sources');
const sourceList = document.querySelector('#source-list');
const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  hour12: false,
});
const numberFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });
const hour = 3600000;
const chartLeft = 5;
const chartRight = 355;

let groups = new Map();
let selectedProvider = '';
let snapshot;

function element(tag, text = '', className = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

function dated(label, value) {
  const node = element('span', label + ' ');
  const parsed = value && new Date(value);
  if (parsed && !Number.isNaN(parsed.valueOf())) {
    const time = element('time', dateFormat.format(parsed));
    time.dateTime = value;
    time.title = value;
    node.append(time);
  } else {
    node.append('未提供');
  }
  return node;
}

function providerIcon(agent) {
  const icon = element('span', providers[agent]?.[1] || '•', 'provider-icon');
  icon.setAttribute('aria-hidden', 'true');
  return icon;
}

function providerName(agent) {
  return providers[agent]?.[0] || agent;
}

function poolName(pool) {
  return pool === 'default' ? '默认池' : pools[pool] || pool;
}

function accountName(account) {
  return snapshot.account_labels?.[account] || account.replace(/^<|>$/g, '');
}

function warningText(flags) {
  return [...new Set(flags.filter(Boolean))].map(flag => messages[flag] || flag).join(' · ');
}

function windowName(row) {
  return periods[row.period] || row.period;
}

function svgElement(tag, attributes) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  return node;
}

function chart(className, height) {
  return svgElement('svg', {
    class: className, viewBox: '0 0 360 ' + height, preserveAspectRatio: 'none', 'aria-hidden': 'true',
  });
}

function chartX(time, start, end) {
  const fraction = end > start ? Math.max(0, Math.min(1, (time - start) / (end - start))) : 0;
  return chartLeft + (chartRight - chartLeft) * fraction;
}

function chartY(used, height) {
  return height - 5 - (height - 10) * Math.max(0, Math.min(100, used)) / 100;
}

function chartLine(className, x1, y1, x2, y2) {
  return svgElement('line', { class: className, x1, y1, x2, y2 });
}

function chartPoint(className, cx, cy) {
  return svgElement('circle', { class: className, cx, cy, r: 3.5 });
}

function hours(milliseconds) {
  const duration = milliseconds / hour;
  return duration < 0.1 ? '不到 0.1 小时' : numberFormat.format(duration) + ' 小时';
}

function forecastDescription(prediction, now, reset, out) {
  const status = prediction?.status;
  const text = element('p', '', 'forecast-status');
  if (status === 'exhausts_before_reset' || status === 'exhausts') {
    const remaining = out - now;
    const timing = remaining <= 0 ? '预计已到用完时刻'
      : (remaining < hour / 10 ? '' : '约 ') + hours(remaining) + '后用完';
    text.append(timing);
    if (status === 'exhausts_before_reset') text.append('，重置前 ' + hours(reset - out));
    text.append(' · ', dated('预计用完', prediction.exhausts_at));
  } else if (status === 'lasts_to_reset') {
    text.textContent = '到重置时约剩 ' + numberFormat.format(prediction.unused_at_reset) + '%';
  } else {
    text.textContent = {
      idle: '近期用量持平',
      insufficient: '样本不足，暂无法预计用完时间',
      exhausted: '已用完',
      reset_passed: messages.reset_passed,
    }[status] || '暂无用完预测';
  }
  return text;
}

function forecastView(row, now) {
  const prediction = row.forecast;
  const status = prediction?.status;
  const reset = Date.parse(row.resets_at);
  const out = Date.parse(prediction?.exhausts_at);
  const end = reset > now ? reset : status === 'exhausts' && out > now ? out : now;
  const view = element('div', '', 'forecast-view');
  view.append(forecastDescription(prediction, now, reset, out));

  const used = numberFormat.format(row.used_percent) + '%';
  const axis = element('div', '', 'chart-axis');
  axis.append(element('span', (end > now ? '现在 · ' : '') + '已用 ' + used), dated('重置', row.resets_at));
  if (end > now) {
    const height = 80;
    const top = chartY(100, height);
    const bottom = chartY(0, height);
    const svg = chart('timeline', height);
    svg.append(chartLine('chart-grid', chartLeft, top, chartRight, top),
      chartLine('chart-grid', chartLeft, bottom, chartRight, bottom));
    if (reset > now) svg.append(chartLine('reset-line', chartRight, top, chartRight, bottom));
    if (prediction?.rate_per_hour > 0 && ['exhausts_before_reset', 'lasts_to_reset', 'exhausts'].includes(status)) {
      const observed = Date.parse(row.observed_at);
      const projected = (time) => row.used_percent + prediction.rate_per_hour * (time - observed) / hour;
      const runsOut = status !== 'lasts_to_reset';
      const finishX = chartX(runsOut ? out : end, now, end);
      const finishY = runsOut ? top : chartY(projected(end), height);
      svg.append(chartLine('forecast-line', chartLeft, chartY(projected(now), height), finishX, finishY));
      if (runsOut) {
        svg.append(chartLine('exhaustion-line', finishX, top, finishX, bottom),
          chartPoint('exhaustion-point', finishX, finishY));
      }
    }
    svg.append(chartPoint('current-point', chartLeft, chartY(row.used_percent, height)));
    const scale = element('div', '', 'chart-scale');
    scale.setAttribute('aria-hidden', 'true');
    scale.append(element('span', '100%'), element('span', '0%'));
    const body = element('div', '', 'timeline-chart');
    body.append(scale, svg);
    view.append(body);
  }
  view.append(axis);
  return view;
}

function historyView(history) {
  const view = element('div', '', 'history');
  const first = history[0][0];
  const last = history.at(-1)[0];
  const start = Date.parse(first);
  const end = Date.parse(last);
  const height = 36;
  const svg = chart('history-chart', height);
  const percent = used => numberFormat.format(used) + '%';
  svg.removeAttribute('aria-hidden');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', history.length === 1 ? '采集时已用 ' + percent(history[0][1])
    : '历史用量从 ' + percent(history[0][1]) + ' 变为 ' + percent(history.at(-1)[1]));
  svg.append(chartLine('chart-grid', chartLeft, chartY(0, height), chartRight, chartY(0, height)));
  if (history.length === 1) {
    svg.append(chartPoint('history-point', chartRight, chartY(history[0][1], height)));
  } else {
    const points = history.map(([at, used]) => chartX(Date.parse(at), start, end) + ',' + chartY(used, height));
    svg.append(svgElement('polyline', { class: 'history-line', points: points.join(' ') }));
  }
  const caption = element('div', '', 'chart-axis');
  caption.append(element('span', '近期已用'), dated(first === last ? '采集' : '从', first));
  if (first !== last) caption.append(dated('到', last));
  view.append(caption, svg);
  return view;
}

function windowView(row, now) {
  const view = element('li', '', 'quota-window');
  const status = row.forecast?.status;
  if (status) view.dataset.forecast = status;
  const head = element('div', '', 'window-head');
  const name = windowName(row);
  const left = row.remaining_percent;
  const low = left < 20 ? ' low' : '';
  const metric = element('span', '', 'available');
  metric.append(element('span', '剩余', 'metric-label'),
    element('strong', numberFormat.format(left) + '%', 'metric-value' + low));
  head.append(element('span', name + '窗口', 'window-name'), metric);

  const bar = element('meter', '', 'meter' + low);
  bar.min = 0;
  bar.max = 100;
  bar.value = left;
  bar.setAttribute('aria-label', (row.pool === 'default' ? '' : poolName(row.pool) + ' ') + name + '剩余比例');

  view.append(head, bar, forecastView(row, now));
  if (row.history?.length) view.append(historyView(row.history));
  const flags = status === 'reset_passed' ? row.flags.filter(flag => flag !== 'reset_passed') : row.flags;
  const warning = warningText([row.reason, ...flags]);
  if (warning) view.append(element('p', warning, 'warning'));
  return view;
}

function balanceView(balance) {
  const view = element('div', '', 'balance');
  const metric = element('strong', balance.total_balance + ' ' + balance.currency,
    'metric-value' + (balance.is_available ? '' : ' low'));
  const head = element('div', '', 'window-head');
  head.append(element('span', '可用余额', 'window-name'), metric);
  view.append(head);
  const warning = warningText([
    snapshot.sources.deepseek?.error, balance.stale && 'stale',
    !balance.is_available && '余额不足',
  ]);
  if (warning) view.append(element('p', warning, 'warning'));
  return view;
}

function readingDetails(account, rows, balances, expanded) {
  const details = element('details', '', 'reading-details');
  const lines = element('dl');
  function add(label, source, checked) {
    const line = element('dd');
    line.append(dated('采集', checked), ' · ', source);
    lines.append(element('dt', label), line);
  }

  for (const row of rows) {
    const label = row.pool === 'default' ? windowName(row) : poolName(row.pool) + ' · ' + windowName(row);
    add(label, row.source, row.observed_at);
  }
  for (const balance of balances) add(balance.currency, 'DeepSeek', balance.observed_at);
  details.open = expanded.has(account);
  details.dataset.account = account;
  details.append(element('summary', '采集时间与来源'), lines);
  return details;
}

function accountCard(account, rows, expanded, now) {
  const card = element('article', '', 'account');
  const id = account.replace(/^<|>$/g, '');
  const name = accountName(account);
  const title = element('header', '', 'account-heading');
  title.append(element('h3', name));
  if (name !== id) title.append(element('span', id, 'account-id'));
  card.append(title);

  const readings = rows.filter(row => row.remaining_percent !== null).sort((a, b) =>
    poolOrder.indexOf(a.pool) - poolOrder.indexOf(b.pool)
    || periodOrder.indexOf(a.period) - periodOrder.indexOf(b.period));
  const balances = snapshot.balances.filter(balance => balance.account === account);
  const windows = new Map();
  for (const row of readings) {
    if (!windows.has(row.pool)) windows.set(row.pool, element('ul', '', 'window-list'));
    windows.get(row.pool).append(windowView(row, now));
  }
  for (const [pool, list] of windows) {
    const section = element('div', '', 'pool');
    if (pool !== 'default') section.append(element('h4', poolName(pool), 'pool-name'));
    section.append(list);
    card.append(section);
  }
  card.append(...balances.map(balanceView));

  if (!readings.length && !balances.length) {
    const missing = rows[0];
    const warning = warningText([missing.reason || missing.status, ...missing.flags]);
    card.append(element('p', warning, 'empty-reading'));
  }

  const credit = snapshot.reset_credits.find(item => item.account === account);
  if (credit) {
    const meta = element('p', '可用重置卡 ' + credit.available + ' 张', 'credits');
    if (credit.expiries.length) meta.append(' · ', dated('最近到期', credit.expiries[0]));
    card.append(meta);
  }
  if (readings.length || balances.length) card.append(readingDetails(account, readings, balances, expanded));
  return card;
}

function renderAccounts(now = Date.now()) {
  const expanded = new Set([...accounts.querySelectorAll('.reading-details[open]')].map(node => node.dataset.account));
  const sections = document.createDocumentFragment();
  for (const agent of Object.keys(providers)) {
    if (selectedProvider && selectedProvider !== agent) continue;
    const group = groups.get(agent);
    if (!group) continue;

    const section = element('section', '', 'provider-group');
    section.dataset.agent = agent;
    const heading = element('h2', '', 'provider-heading');
    heading.append(providerIcon(agent), providerName(agent),
      element('span', group.size + ' 个账号', 'provider-count'));
    const cards = element('div', '', 'cards');
    for (const [account, rows] of group) cards.append(accountCard(account, rows, expanded, now));
    section.append(heading, cards);
    sections.append(section);
  }
  if (!sections.childElementCount && !snapshot.demo) {
    sections.append(element('p', '当前没有可显示的账号', 'empty-state'));
  }
  accounts.replaceChildren(sections);
}

function markFilters() {
  for (const button of filters.children) {
    button.setAttribute('aria-pressed', String(button.dataset.provider === selectedProvider));
  }
}

function renderFilters() {
  const focused = document.activeElement?.dataset.provider;
  function button(agent, label) {
    const item = element('button', '', 'provider-filter');
    item.type = 'button';
    item.dataset.provider = agent;
    item.dataset.agent = agent;
    if (agent) item.append(providerIcon(agent));
    item.append(label);
    return item;
  }
  const choices = [button('', '全部')];
  for (const agent of Object.keys(providers)) {
    if (groups.has(agent)) choices.push(button(agent, providerName(agent)));
  }
  filters.replaceChildren(...choices);
  filters.hidden = !groups.size;
  markFilters();
  choices.find(choice => choice.dataset.provider === focused)?.focus();
}

function renderForecastSummary(rows) {
  const atRisk = new Set();
  const exhausted = new Set();
  let first;
  for (const row of rows) {
    const pool = JSON.stringify([row.account, row.pool]);
    if (row.forecast?.status === 'exhausted') exhausted.add(pool);
    if (row.forecast?.status === 'exhausts_before_reset') {
      atRisk.add(pool);
      if (!first || Date.parse(row.forecast.exhausts_at) < Date.parse(first.forecast.exhausts_at)) first = row;
    }
  }
  const upcoming = element('p', '', 'forecast-stat' + (atRisk.size ? ' urgent' : ''));
  upcoming.append(element('strong', atRisk.size), ' 个额度池预计在重置前用完');
  const depleted = element('p', '', 'forecast-stat' + (exhausted.size ? ' urgent' : ''));
  depleted.append(element('strong', exhausted.size), ' 个额度池已用完');
  const earliest = element('p', '', 'forecast-earliest');
  if (first) {
    earliest.append(dated('最早预计用完', first.forecast.exhausts_at),
      element('strong', [accountName(first.account), poolName(first.pool), windowName(first)].join(' · ')));
  } else {
    earliest.textContent = '暂无预计在重置前用完的额度池';
  }
  forecastSummary.replaceChildren(upcoming, depleted, earliest);
  forecastSummary.hidden = !rows.some(row => row.pool);
}

function renderSnapshot(next) {
  snapshot = next;
  groups = new Map();
  for (const row of next.rows) {
    if (!groups.has(row.agent)) groups.set(row.agent, new Map());
    const group = groups.get(row.agent);
    if (!group.has(row.account)) group.set(row.account, []);
    group.get(row.account).push(row);
  }
  if (!groups.has(selectedProvider)) selectedProvider = '';
  renderFilters();
  renderAccounts();
  renderForecastSummary(next.rows);

  const latest = Object.values(next.sources).map(source => source.at).sort().at(-1);
  const count = [...groups.values()].reduce((total, group) => total + group.size, 0);
  summary.replaceChildren(next.demo ? '演示模式 · 无额度数据' : count + ' 个账号');
  if (latest) summary.append(' · ', dated('最近采集', latest));
  sourceList.replaceChildren(...Object.entries(next.sources).map(([name, source]) => {
    const item = element('li');
    item.append(element('strong', name), ' · ',
      element('span', source.ok ? '正常' : '查询失败 · ' + (messages[source.error] || source.error),
        source.ok ? '' : 'source-error'),
      ' · ', dated('采集', source.at));
    return item;
  }));
  sources.hidden = !sourceList.children.length;
}

async function load() {
  if (reload.disabled) return;
  reload.disabled = true;
  try {
    const response = await fetch('/api/quota', { cache: 'no-store' });
    if (!response.ok) throw new Error('quota_unavailable');
    renderSnapshot(await response.json());
  } catch {
    summary.textContent = snapshot ? '暂时读取失败，仍显示上次读数。' : '暂时无法读取额度数据。';
  } finally {
    reload.disabled = false;
  }
}

filters.addEventListener('click', event => {
  const button = event.target.closest('button[data-provider]');
  if (!button) return;
  selectedProvider = button.dataset.provider;
  markFilters();
  renderAccounts();
});
reload.addEventListener('click', load);
load();
setInterval(load, 60000);
