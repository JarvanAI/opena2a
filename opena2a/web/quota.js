'use strict';

const providers = {
  codex: ['Codex', '›_'],
  antigravity: ['Antigravity', '✦'],
  claude: ['Claude', '✳'],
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
const filters = document.querySelector('#provider-filters');
const reload = document.querySelector('#reload');
const sources = document.querySelector('#sources');
const sourceList = document.querySelector('#source-list');
const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  hour12: false,
});
const numberFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });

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
  return pools[pool] || pool;
}

function warningText(flags) {
  return [...new Set(flags.filter(Boolean))].map(flag => messages[flag] || flag).join(' · ');
}

function windowName(row) {
  return periods[row.period] || row.period;
}

function windowView(row) {
  const view = element('li', '', 'quota-window');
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

  const reset = element('p', '', 'reset');
  reset.append(dated('重置', row.resets_at));
  view.append(head, bar, reset);
  const warning = warningText([row.reason, ...row.flags]);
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

function accountCard(account, rows, expanded) {
  const card = element('article', '', 'account');
  const id = account.replace(/^<|>$/g, '');
  const name = snapshot.account_labels?.[account] || id;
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
    windows.get(row.pool).append(windowView(row));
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

function renderAccounts() {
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
    for (const [account, rows] of group) cards.append(accountCard(account, rows, expanded));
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
