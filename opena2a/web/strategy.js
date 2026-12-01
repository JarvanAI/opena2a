'use strict';

const byId = (id) => document.getElementById(id);
const statusLabels = { added: '新增', removed: '已移除', changed: '有变化', unchanged: '相同' };
const expectationLabels = { pass: '通过', fail: '违反', not_applicable: '不适用' };

function node(tag, text, cssClass) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (cssClass) element.className = cssClass;
  return element;
}

const roleOrder = { rootorc: 0, suborc: 1, worker: 2 };

function routeSortCompare(left, right) {
  const roleDiff = (roleOrder[left.role] ?? 99) - (roleOrder[right.role] ?? 99);
  if (roleDiff !== 0) return roleDiff;
  const leftSpec = left.specialty || '';
  const rightSpec = right.specialty || '';
  if (Boolean(leftSpec) !== Boolean(rightSpec)) return leftSpec ? 1 : -1;
  if (leftSpec !== rightSpec) return leftSpec.localeCompare(rightSpec);
  return String(left.task_kind || '').localeCompare(String(right.task_kind || ''));
}

function groupRoutes(routes) {
  const sorted = [...(routes || [])].sort(routeSortCompare);
  const groups = [];
  const indexByKey = new Map();
  for (const route of sorted) {
    const key = JSON.stringify([
      route.role,
      route.specialty || '',
      route.primary || null,
      (route.fallbacks || []).slice(0, 3),
      route.rules || [],
      route.difference || null,
    ]);
    if (indexByKey.has(key)) {
      const group = groups[indexByKey.get(key)];
      if (route.task_kind && !group.task_kinds.includes(route.task_kind)) {
        group.task_kinds.push(route.task_kind);
      }
    } else {
      indexByKey.set(key, groups.length);
      groups.push({ ...route, task_kinds: route.task_kind ? [route.task_kind] : [] });
    }
  }
  return groups;
}

function routeLabel(route) {
  const tasks = Array.isArray(route.task_kinds) && route.task_kinds.length
    ? (route.task_kinds.length > 1 ? `[${route.task_kinds.join(', ')}]` : route.task_kinds[0])
    : route.task_kind;
  return [route.role, tasks, route.specialty ? `+${route.specialty}` : null].filter(Boolean).join(' ');
}

function choices(route) {
  const list = node('ol', undefined, 'choices');
  const ranked = [route?.primary, ...(route?.fallbacks || []).slice(0, 3)];
  ranked.forEach((candidate, index) => {
    const row = node('li');
    const label = index === 0 ? '首选' : `备选 ${index}`;
    const text = candidate
      ? [candidate.agent, candidate.model, candidate.effort, `@${candidate.account}`].filter(Boolean).join(' ')
      : '—';
    row.append(node('span', label, 'choice-role'), node('code', text));
    list.append(row);
  });
  return list;
}

function rules(rows) {
  const list = node('ul', undefined, 'rules');
  rows.forEach((rule) => {
    const item = node('li');
    item.append(node('code', rule.id), node('span', rule.basis ? ` · ${rule.basis}` : ''));
    if (rule.confirm_with_human) item.append(node('span', ' · 需 Human 确认', 'pending'));
    list.append(item);
  });
  return list.children.length ? list : node('span', '—', 'muted');
}

function difference(change) {
  const wrapper = node('div');
  wrapper.append(node('span', change ? statusLabels[change.status] : '待比较', 'muted'));
  if (!change) return wrapper;
  if (change.confirm_rules.length) {
    wrapper.append(node('div', `需要 Human 核对 · ${change.confirm_rules.join('、')}`, 'pending'));
  }
  if (change.status === 'changed' || change.status === 'removed') {
    const details = node('details');
    details.append(node('summary', '查看基线候选'), choices(change.before));
    wrapper.append(details);
  }
  return wrapper;
}

function renderRoutes(view) {
  const rows = groupRoutes(view.routes).map((route) => {
    const row = node('tr');
    const header = node('th', routeLabel(route), 'tuple');
    header.scope = 'row';
    const cells = [choices(route), rules(route.rules), difference(route.difference)].map((content) => {
      const cell = node('td');
      cell.append(content);
      return cell;
    });
    row.append(header, ...cells);
    return row;
  });
  byId('routes').replaceChildren(...rows);
  const comparison = view.comparison;
  const baseline = view.confirmed ? `已确认基线 ${view.confirmed}` : '待首次 Human 确认';
  const compared = comparison?.baseline === 'previous' ? ` · 与上一份 ${comparison.from} 比较` : '';
  const changes = comparison
    ? ` · ${comparison.summary.changed_combinations} 个组合变化，${comparison.human_review_count} 个待核对`
    : '';
  byId('baseline-status').textContent = baseline + compared + changes;
}

function renderExpectations(report) {
  byId('expectations-status').textContent = report?.configured
    ? `${report.results.length} 条期望，${report.violations} 条违反`
    : '当前快照未记录已配置的期望。';
  const rows = (report?.results || []).map((result) => {
    const changed = result.routes.map(routeLabel).join('、');
    const text = [expectationLabels[result.status], result.id, result.origin, changed].filter(Boolean).join(' · ');
    return node('li', text, result.status === 'fail' ? 'warning' : '');
  });
  byId('expectations').replaceChildren(...rows);
}

function renderLifecycle(report) {
  const rows = [];
  for (const rule of report?.expiring_rules || []) {
    if (!rule.needs_review) continue;
    const status = rule.status === 'expired' ? '已到期，需核对' : '即将到期，需核对';
    rows.push(node('li', `${rule.rule_id} · ${rule.expires} · ${status}`, 'warning'));
  }
  for (const [id, rule] of Object.entries(report?.streaks || {})) {
    const eligible = rule.eligible_for_stage_b ? ' · 可考虑阶段 B' : '';
    rows.push(node('li', `${id} · 阶段 ${rule.stage} · 连续原样批准 ${rule.streak} 次${eligible}`));
  }
  byId('rule-lifecycle-section').hidden = rows.length === 0;
  byId('rule-lifecycle').replaceChildren(...rows);
}

function renderCoverage(view) {
  const rows = view.gaps.map((gap) => node('li', `${gap.role} · 缺少可核对的路由规则`, 'pending'));
  for (const route of view.backup_coverage) {
    const title = [route.agent, route.model, route.effort || '最高支持档', route.plan, route.pool].filter(Boolean).join(' ');
    const coverage = route.primary
      ? (route.available ? '现任提供方有可用候选' : '现任提供方暂无可用候选')
      : (route.backup_configured ? '符合备选账号配置' : '缺少符合条件的备选账号配置');
    rows.push(node('li', `${title} · ${coverage}`));
  }
  if (!view.backup_coverage.length) rows.push(node('li', '当前快照未记录 rootorc 接管覆盖。', 'muted'));
  byId('coverage').replaceChildren(...rows);
}

function renderDispatchAudit(audit) {
  const counts = audit?.counts;
  byId('dispatch-audit').textContent = audit?.complete
    ? `首选 ${counts.primary} · 备选 ${counts.fallback} · 有理由的偏离 ${counts.deviation} · 无记录 ${counts.unrecorded} · ${audit.captured_at}`
    : '暂无完整的派活对账。';
}

function reviewViewModel(review) {
  const empty = { label: '暂无本次差异的 LLM 审查', tone: 'muted', summary: '', metadata: '', findings: [] };
  if (!review) return empty;
  const route = [review.provider, review.model].filter(value => typeof value === 'string' && value).join(' / ');
  const metadata = [route, review.reviewed_at].filter(value => typeof value === 'string' && value).join(' · ');
  if (review.status === 'failed') {
    const code = typeof review.error_code === 'string' && /^review_[a-z_]{1,40}$/.test(review.error_code)
      ? ` · ${review.error_code}`
      : '';
    return { ...empty, label: '审查降级' + code, tone: 'warning', metadata };
  }
  const verdicts = new Map([
    ['ok', ['通过', 'muted']],
    ['needs_human', ['建议核对', 'pending']],
    ['suspect_regression', ['疑似回归', 'warning']],
  ]);
  const status = verdicts.get(review.verdict);
  if (review.status !== 'ok' || !status) return empty;
  const [label, tone] = status;
  const findings = (Array.isArray(review.findings) ? review.findings : []).map(finding =>
    [finding.severity, finding.scope, finding.rule_id, finding.message]
      .filter(value => typeof value === 'string' && value).join(' · '));
  return { label, tone, summary: typeof review.summary === 'string' ? review.summary : '', metadata, findings };
}

function renderReview(review) {
  const view = reviewViewModel(review);
  const status = byId('review-status');
  status.textContent = view.label;
  status.className = view.tone;
  for (const [id, text] of [['review-summary', view.summary], ['review-meta', view.metadata]]) {
    const element = byId(id);
    element.textContent = text;
    element.hidden = !text;
  }
  const findings = byId('review-findings');
  findings.hidden = !view.findings.length;
  findings.replaceChildren(...view.findings.map(text => node('li', text)));
}

async function refresh() {
  const reload = byId('reload');
  const status = byId('snapshot-status');
  reload.disabled = true;
  status.className = 'muted';
  try {
    const response = await fetch('/api/strategy', { cache: 'no-store' });
    if (!response.ok) throw new Error('strategy_unavailable');
    const view = await response.json();
    renderDispatchAudit(view.dispatch_audit);
    byId('route-section').hidden = !view.snapshot;
    byId('details').hidden = !view.snapshot;
    if (!view.snapshot) {
      status.textContent = view.demo ? '演示模式不读取私有策略快照。' : '暂无策略快照。';
      return;
    }
    status.textContent = `快照 ${view.snapshot} · ${view.captured_at}`;
    renderRoutes(view);
    renderExpectations(view.expectations);
    renderLifecycle(view.rule_lifecycle);
    renderCoverage(view);
    renderReview(view.llm_review);
  } catch (_) {
    renderDispatchAudit(null);
    status.className = 'warning';
    status.textContent = '无法读取当前策略快照。';
  } finally {
    reload.disabled = false;
  }
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { groupRoutes, routeLabel, reviewViewModel, renderReview, renderLifecycle };
}
if (typeof document !== 'undefined') {
  byId('reload').addEventListener('click', refresh);
  refresh();
}
