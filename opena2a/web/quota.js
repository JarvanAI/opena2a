'use strict';

const agents = {
  codex: 'Codex', antigravity: 'Antigravity', claude: 'Claude',
  grok: 'Grok', cursor: 'Cursor', dsh: 'DSH',
};
const pools = {
  gemini: 'Gemini', 'claude-gpt': 'Claude / GPT', argon: 'Argon',
  'cursor-models': 'Cursor Models', other: 'Other Models',
};
const windows = { '5h': '5 小時', weekly: '每週', monthly: '每月' };
const messages = {
  agy_usage_error: 'Antigravity 拒絕或未回傳額度',
  agy_invalid_time: 'Antigravity 回傳的採集時間無效',
  grok_inactive_untracked: '非活躍帳號暫無額度來源',
  no_data: '尚無額度讀數', untracked: '目前不追蹤額度窗口',
  dsh_credential_unverified: 'DSH 憑證權限驗證未通過',
  dsh_credential_missing: 'DSH 尚未設定 DeepSeek 憑證',
  dsh_network: 'DeepSeek 連線失敗',
  dsh_invalid_response: 'DeepSeek 回傳的餘額格式無效',
  dsh_account_unresolved: '無法確定餘額對應的 DSH 帳號',
  stale: '讀數過期', reset_passed: '已到重置時間，等待新讀數', paused: '帳號已暫停',
};

const accounts = document.querySelector('#accounts');
const summary = document.querySelector('#summary');
const provider = document.querySelector('#provider');
const reload = document.querySelector('#reload');
const sources = document.querySelector('#sources');
const sourceList = document.querySelector('#source-list');
const dateFormat = new Intl.DateTimeFormat('zh-TW', {
  month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  timeZoneName: 'short',
});
const percentFormat = new Intl.NumberFormat('zh-TW', { maximumFractionDigits: 1 });
let snapshot;

function element(tag, text = '', className = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

function dated(label, iso) {
  const node = element('span', label + ' ');
  const parsed = iso ? new Date(iso) : null;
  if (parsed && !Number.isNaN(parsed.valueOf())) {
    const time = element('time', dateFormat.format(parsed));
    time.dateTime = iso;
    time.title = iso;
    node.append(time);
  } else {
    node.append('—');
  }
  return node;
}

function windowView(row) {
  const view = element('section', '', 'window');
  if (row.remaining_percent === null) {
    const reason = row.reason || row.status;
    view.append(element('p', messages[reason] || reason, 'warning'));
    return view;
  }

  const title = [pools[row.pool], windows[row.period] || row.period].filter(Boolean).join(' · ');
  const left = row.remaining_percent;
  const low = left < 20 ? ' low' : '';
  const head = element('div', '', 'window-head');
  head.append(element('span', title), element('strong', percentFormat.format(left) + '%', 'left' + low));
  const bar = element('div', '', 'track');
  bar.setAttribute('role', 'meter');
  bar.setAttribute('aria-label', title + '剩餘');
  bar.setAttribute('aria-valuemin', '0');
  bar.setAttribute('aria-valuemax', '100');
  bar.setAttribute('aria-valuenow', String(left));
  const fill = element('div', '', 'fill' + low);
  fill.style.width = left + '%';
  bar.append(fill);
  const meta = element('p', '', 'meta');
  meta.append(dated('重置', row.resets_at), dated('採集', row.observed_at), element('span', row.source));

  view.append(head, bar, meta);
  const state = [...new Set([row.reason, ...row.flags].filter(Boolean))];
  if (state.length) view.append(element('p', state.map(flag => messages[flag] || flag).join(' · '), 'warning'));
  return view;
}

function balanceView(balance) {
  const view = element('section', '', 'window');
  const head = element('div', '', 'window-head');
  head.append(element('span', 'DeepSeek 餘額'), element('strong',
    balance.total_balance + ' ' + balance.currency, 'left' + (balance.is_available ? '' : ' low')));
  const meta = element('p', '', 'meta');
  meta.append(dated('採集', balance.observed_at), element('span', 'deepseek'));
  view.append(head, meta);
  const error = snapshot.sources.deepseek?.error;
  const flags = [error && (messages[error] || error), balance.stale && messages.stale,
    !balance.is_available && '餘額不足'].filter(Boolean);
  if (flags.length) view.append(element('p', flags.join(' · '), 'warning'));
  return view;
}

function renderAccounts() {
  const groups = new Map();
  for (const row of snapshot.rows) {
    if (provider.value && row.agent !== provider.value) continue;
    if (!groups.has(row.account)) groups.set(row.account, []);
    groups.get(row.account).push(row);
  }
  const cards = document.createDocumentFragment();
  for (const [account, rows] of groups) {
    const card = element('article', '', 'account');
    const name = account.replace(/^<|>$/g, '');
    const title = element('header');
    title.append(element('h2', name), element('span', agents[rows[0].agent] || rows[0].agent, 'agent'));
    const balances = snapshot.balances.filter(item => item.account === account);
    card.append(title, ...rows.filter(row => row.pool || !balances.length).map(windowView),
      ...balances.map(balanceView));
    const credits = snapshot.reset_credits.find(item => item.account === account);
    if (credits) {
      const meta = element('p', '重置卡 ' + credits.available, 'credits');
      if (credits.expiries.length) meta.append(' · ', dated('最近到期', credits.expiries[0]));
      card.append(meta);
    }
    cards.append(card);
  }
  if (!groups.size) cards.append(element('p', '目前沒有可顯示的帳號', 'muted'));
  accounts.replaceChildren(cards);
}

function renderSnapshot(next) {
  snapshot = next;
  const selected = provider.value;
  provider.replaceChildren(new Option('所有服務商', ''));
  for (const agent of new Set(next.rows.map(row => row.agent))) {
    provider.append(new Option(agents[agent] || agent, agent));
  }
  provider.value = Array.from(provider.options).some(option => option.value === selected) ? selected : '';
  renderAccounts();

  const latest = Object.values(next.sources).map(source => source.at).sort().at(-1);
  const count = new Set(next.rows.map(row => row.account)).size;
  summary.replaceChildren(count + ' 個帳號', latest ? ' · ' : '', latest ? dated('最近採集', latest) : '');
  sourceList.replaceChildren(...Object.entries(next.sources).map(([name, source]) => {
    const li = element('li', name + ' · ' + (source.ok ? '正常' : '查詢失敗（' + source.error + '）') + ' · ');
    li.append(dated('採集', source.at));
    return li;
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
    summary.textContent = snapshot ? '暫時讀取失敗，保留上次顯示的讀數。' : '暫時無法讀取額度資料。';
  } finally {
    reload.disabled = false;
  }
}

provider.addEventListener('change', () => { if (snapshot) renderAccounts(); });
reload.addEventListener('click', load);
load();
setInterval(load, 60000);
