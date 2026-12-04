'use strict';

const byId = (id) => document.getElementById(id);
const statusLabels = { added: '新增', removed: '已移除', changed: '有变化', unchanged: '相同' };
const expectationLabels = { pass: '通过', warn: '仅观测', fail: '违反', not_applicable: '不适用' };
const expectationKindLabels = {
  exclude: '禁止使用',
  allow_only: '白名单限定',
  prefer_when_present: '优先使用',
  chain: '链式顺序',
  dispatch_recorded: '派活必须记录',
};
const TASK_TIPS = {
  implement: '实现与编码：按已批准方案改代码、写测试，由 worker 执行。',
  design: '方案设计：系统架构、接口、算法与高难攻关（常规走 Neon/Astra/Opus high，高难解锁 Neon xhigh 与 Astra max）。',
  review: '代码/方案审查：找出缺陷、边界问题与风险（无论常规或高难均优先更谨慎的 GPT Astra）。',
  investigation: '调研与探索：读代码、查资料、对比工具（常规走 Neon medium / Codex Sol，高难解锁前沿推理档）。',
  research: '科研推理（旧快照别名，v14 已归入 design + hard）。',
  frontier: '前沿疑难（旧快照别名，v14 已归入 design + hard）。',
  '3d': '三维建模与渲染（旧快照别名，v14 已归入 design + hard + domain=3d）。',
};
const DIFFICULTY_META = {
  standard: {
    label: '常规',
    cls: 'diff-badge diff-standard',
    tip: '常规难度（--difficulty standard，默认）：走日常高性价比思考档（medium / high）。',
  },
  hard: {
    label: '高难',
    cls: 'diff-badge diff-hard',
    tip: '高难难度（--difficulty hard，吸收原 frontier / research）：解锁最高思考档（xhigh / max），用于复杂架构、疑难攻关与深度审查。',
  },
};
const DOMAIN_TIPS = {
  security: '安全领域覆写（--domain security，兼容 --specialty security）：在 hard 难度下为 Antigravity Ultra 额外解锁并优先 Gemini 4 Carbon。',
  '3d': '3D 建模/渲染领域覆写（--domain 3d，兼容 --task 3d）：在 hard 难度下限制 Neon 为 high（排除 xhigh），配 Codex Astra high/xhigh。',
};
const roleOrder = { rootorc: 0, suborc: 1, worker: 2 };
const actionOrder = { investigation: 0, design: 1, review: 2, implement: 3 };
const difficultyOrder = { standard: 0, hard: 1 };
const domainOrder = { security: 0, '3d': 1 };
const RULE_TITLES = {
  'R-rootorc-chain': 'Rootorc 固定接管链顺序',
  'R-plan-exclusions': '订阅档位排除规则（Pro / Ultra 限制）',
  'R-daily-medium': '常规 Suborc 模型池（difficulty = standard）',
  'R-a2aops-route': 'a2aops 运维诊断专用模型',
  'R-super-pool': '高难 Suborc 模型池（difficulty = hard）',
  'R-specialty': '领域局部覆写规则（domain overlay：security / 3d）',
  'R-agy-no-orchestrator': '禁用 Antigravity Orchestrator 包装模型',
  'R-worker-order': 'Worker 排序规则（最早 reset 优先与固定回退链）',
  'R-cursor-composer': 'Cursor Composer 模型池归属',
  'R-subscription-expiry': '订阅到期日有效性校验',
  'R-account-paused': '账号暂停期排除规则',
  'R-pool-capacity': '池容量与人工预留池排序',
  'R-quota-posture': '额度姿态（save / push）评估',
  'R-active-account': '活跃账号或隔离 profile 校验',
  'R-catalog-availability': '模型目录与标签可用性过滤',
  'R-pareto-knee': '帕累托拐点性价比过滤',
  'R-launch': '本机可执行启动路径校验',
};

let currentRuleCatalog = {};
let currentActiveStrategy = null;
let currentAvailableStrategies = [];

function node(tag, text, cssClass) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (cssClass) element.className = cssClass;
  return element;
}

function tipBadge(text, label, extraClass) {
  const badge = node('span', '?', extraClass ? `tip ${extraClass}` : 'tip');
  badge.tabIndex = 0;
  badge.setAttribute('role', 'button');
  badge.setAttribute('aria-label', label || '说明');
  badge.setAttribute('data-tip', text);
  return badge;
}

function routeDomain(route) {
  return route?.domain || route?.specialty || null;
}

function routeDifficulty(route) {
  if (route?.difficulty) return route.difficulty;
  if (route?.role === 'suborc' && (route.task_kind === 'frontier' || route.task_kind === 'research' || route.task_kind === '3d')) {
    return 'hard';
  }
  return 'standard';
}

function routeSortCompare(left, right) {
  const roleDiff = (roleOrder[left.role] ?? 99) - (roleOrder[right.role] ?? 99);
  if (roleDiff !== 0) return roleDiff;
  const leftDomain = routeDomain(left) || '';
  const rightDomain = routeDomain(right) || '';
  if (Boolean(leftDomain) !== Boolean(rightDomain)) return leftDomain ? 1 : -1;
  if (leftDomain !== rightDomain) {
    const domDiff = (domainOrder[leftDomain] ?? 99) - (domainOrder[rightDomain] ?? 99);
    if (domDiff !== 0) return domDiff;
    return leftDomain.localeCompare(rightDomain);
  }
  const diffCmp = (difficultyOrder[routeDifficulty(left)] ?? 99) - (difficultyOrder[routeDifficulty(right)] ?? 99);
  if (diffCmp !== 0) return diffCmp;
  const leftTask = String(left.task_kind || '');
  const rightTask = String(right.task_kind || '');
  const actDiff = (actionOrder[leftTask] ?? 99) - (actionOrder[rightTask] ?? 99);
  if (actDiff !== 0) return actDiff;
  return leftTask.localeCompare(rightTask);
}

function isOrthogonalRoutes(routes, options) {
  if (options && typeof options.rulesVersion === 'number') {
    return options.rulesVersion >= 14;
  }
  const list = routes || [];
  if (!list.length) return false;
  return list.every((route) => typeof route.difficulty === 'string' && route.difficulty.length > 0);
}

function groupRoutes(routes, options) {
  const sorted = [...(routes || [])].sort(routeSortCompare);
  const preserveSemantic = isOrthogonalRoutes(sorted, options);
  const groups = [];
  const indexByKey = new Map();
  for (const route of sorted) {
    const domain = routeDomain(route) || '';
    const diff = route.difficulty || 'standard';
    const mergeTask = !preserveSemantic || route.role === 'rootorc';
    const key = JSON.stringify([
      route.role,
      mergeTask ? '' : (route.task_kind || ''),
      diff,
      domain,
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

function splitRoutes(routes, options) {
  const active = [];
  const removedRaw = [];
  for (const route of routes || []) {
    if (route?.difference?.status === 'removed') {
      removedRaw.push(route);
    } else {
      active.push(route);
    }
  }
  const grouped = groupRoutes(active, options);
  const base = [];
  const domain = [];
  for (const route of grouped) {
    if (routeDomain(route)) {
      domain.push(route);
    } else {
      base.push(route);
    }
  }
  const removed = groupRoutes(removedRaw, { rulesVersion: 0 });
  return { base, domain, removed };
}

function routeLabel(route) {
  const tasks = Array.isArray(route.task_kinds) && route.task_kinds.length
    ? (route.task_kinds.length > 1 ? `[${route.task_kinds.join(', ')}]` : route.task_kinds[0])
    : route.task_kind;
  const diff = route.difficulty === 'hard' ? '[hard]' : null;
  const dom = routeDomain(route);
  return [route.role, tasks, diff, dom ? `+${dom}` : null].filter(Boolean).join(' ');
}

function own(obj, key) {
  return obj != null && Object.prototype.hasOwnProperty.call(obj, key);
}

function ruleInfo(ruleId, inlineMeta) {
  const fromCatalog = own(currentRuleCatalog, ruleId) ? currentRuleCatalog[ruleId] : {};
  const meta = inlineMeta || {};
  return {
    id: ruleId,
    title: own(RULE_TITLES, ruleId) ? RULE_TITLES[ruleId] : '路由决策规则',
    basis: meta.basis || fromCatalog.basis || '系统内置规则',
    premise: fromCatalog.premise || '该规则当前快照未附带详细说明文本，可在 ~/.config/opena2a/recommend.toml 或默认规则文件中查看定义。',
    confirm_with_human: Boolean(meta.confirm_with_human ?? fromCatalog.confirm_with_human),
    expires: fromCatalog.expires || null,
  };
}

function openRuleDetail(ruleId, inlineMeta) {
  const dialog = byId('rule-dialog');
  if (!dialog) return;
  const info = ruleInfo(ruleId, inlineMeta);
  byId('rule-dialog-id').textContent = info.id;
  byId('rule-dialog-title').textContent = info.title;
  byId('rule-dialog-basis').textContent = info.basis;
  byId('rule-dialog-premise').textContent = info.premise;

  const badges = byId('rule-dialog-badges');
  badges.replaceChildren();
  if (info.confirm_with_human) {
    badges.append(node('span', '受保护规则 · 变动时需 Human 核对', 'protect-tag'));
  }

  const expiresRow = byId('rule-dialog-expires-row');
  if (info.expires) {
    expiresRow.hidden = false;
    byId('rule-dialog-expires').textContent = info.expires;
  } else {
    expiresRow.hidden = true;
  }

  const protectNote = byId('rule-dialog-protect-note');
  if (info.confirm_with_human) {
    protectNote.hidden = false;
    protectNote.textContent = '这条规则属于受保护规则：只要影响该规则的候选结果相对已确认基线发生变化，OpenA2A 就会在“基线差异”列标黄提醒「需要 Human 核对」，直到你确认签收新基线。';
  } else {
    protectNote.hidden = true;
  }

  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function ruleButton(ruleId, inlineMeta) {
  const info = ruleInfo(ruleId, inlineMeta);
  const btn = node('button', info.id, info.confirm_with_human ? 'rule-link is-protected' : 'rule-link');
  btn.type = 'button';
  btn.title = `${info.title}（点击查看详情）`;
  btn.addEventListener('click', () => openRuleDetail(ruleId, inlineMeta));
  return btn;
}

function tupleCell(route, showDomain) {
  const header = node('th', undefined, 'tuple');
  header.scope = 'row';
  const wrap = node('div', undefined, 'tuple-wrap');
  const roleLine = node('div', undefined, 'role-line');
  const roleClass = roleOrder[route.role] !== undefined ? `role-badge role-${route.role}` : 'role-badge';
  roleLine.append(node('span', route.role, roleClass));

  const diffKey = routeDifficulty(route);
  const diffMeta = own(DIFFICULTY_META, diffKey) ? DIFFICULTY_META[diffKey] : DIFFICULTY_META.standard;
  const diffTag = node('span', diffMeta.label, diffMeta.cls);
  diffTag.append(tipBadge(diffMeta.tip, `难度 ${diffMeta.label} 说明`, 'chip-tip'));
  roleLine.append(diffTag);

  const domain = routeDomain(route);
  if (showDomain && domain) {
    const domTip = own(DOMAIN_TIPS, domain)
      ? DOMAIN_TIPS[domain]
      : `领域覆写标签（+${domain}）：仅在派活显式指定 --domain ${domain} 时走此行覆写路由。`;
    const spec = node('span', `+${domain}`, `spec-badge domain-${domain}`);
    spec.append(tipBadge(domTip, `领域 ${domain} 说明`, 'chip-tip'));
    roleLine.append(spec);
  }
  wrap.append(roleLine);

  const tasks = Array.isArray(route.task_kinds) && route.task_kinds.length
    ? route.task_kinds
    : (route.task_kind ? [route.task_kind] : []);
  if (tasks.length) {
    const chips = node('div', undefined, 'task-chips');
    tasks.forEach((task) => {
      const chip = node('span', task, 'task-chip');
      if (own(TASK_TIPS, task)) {
        chip.append(tipBadge(TASK_TIPS[task], `${task} 动作说明`, 'chip-tip'));
      }
      chips.append(chip);
    });
    wrap.append(chips);
  }
  header.append(wrap);
  return header;
}

function choices(route) {
  const list = node('ol', undefined, 'choices');
  const ranked = [route?.primary, ...(route?.fallbacks || []).slice(0, 3)];
  ranked.forEach((candidate, index) => {
    const row = node('li', undefined, index === 0 ? 'is-primary-row' : '');
    const label = index === 0 ? '首选' : `备选 ${index}`;
    const text = candidate
      ? [candidate.agent, candidate.model, candidate.effort, `@${candidate.account}`].filter(Boolean).join(' ')
      : '—';
    row.append(
      node('span', label, index === 0 ? 'choice-role is-primary' : 'choice-role'),
      node('code', text),
    );
    list.append(row);
  });
  return list;
}

function rules(rows) {
  const list = node('ul', undefined, 'rules');
  rows.forEach((rule) => {
    const item = node('li');
    item.append(ruleButton(rule.id, rule));
    if (rule.basis) item.append(node('span', rule.basis, 'rule-basis'));
    if (rule.confirm_with_human) {
      const tag = node('span', '需确认', 'protect-tag');
      tag.append(tipBadge(
        '受保护规则（confirm_with_human）：只要这条规则改动或导致候选相对基线变化，系统不会静默放行，会在“基线差异”标黄提醒 Human 核对确认后才能更新基线。',
        '需确认标签说明',
        'chip-tip',
      ));
      item.append(tag);
    }
    list.append(item);
  });
  return list.children.length ? list : node('span', '—', 'muted');
}

function difference(change) {
  const wrapper = node('div', undefined, 'diff-cell');
  const statusKey = change?.status || 'pending';
  const statusText = change ? (statusLabels[change.status] || change.status) : '待比较';
  wrapper.append(node('span', statusText, `status-pill status-${statusKey}`));
  if (!change) return wrapper;
  if (change.confirm_rules.length) {
    const box = node('div', undefined, 'confirm-box');
    box.append(node('span', '需要 Human 核对'));
    box.append(tipBadge(
      '说明这条路由的变化命中了受保护规则（你之前要求变更必须经人工确认的规则）。点击右侧蓝色/金色规则标签可查看该规则详情。',
      '需要 Human 核对说明',
    ));
    change.confirm_rules.forEach((ruleId) => box.append(ruleButton(ruleId)));
    wrapper.append(box);
  }
  if (change.status === 'changed' || change.status === 'removed') {
    const details = node('details');
    details.append(node('summary', '查看基线候选（旧版）'), choices(change.before));
    wrapper.append(details);
  }
  return wrapper;
}

function buildRouteRow(route, showDomain) {
  const row = node('tr', undefined, route.difference && route.difference.status !== 'unchanged' ? 'row-changed' : '');
  const cells = [choices(route), rules(route.rules), difference(route.difference)].map((content) => {
    const cell = node('td');
    cell.append(content);
    return cell;
  });
  row.append(tupleCell(route, showDomain), ...cells);
  return row;
}

function renderRoutes(view) {
  const { base, domain, removed } = splitRoutes(view.routes, { rulesVersion: view.rules_version });
  const extraRemoved = groupRoutes(view.removed_routes || [], { rulesVersion: 0 });
  const allRemoved = [...removed, ...extraRemoved];
  byId('routes').replaceChildren(...base.map((route) => buildRouteRow(route, false)));
  const domainSection = byId('domain-routes-section');
  const domainBody = byId('domain-routes');
  if (domainSection && domainBody) {
    domainSection.hidden = domain.length === 0;
    domainBody.replaceChildren(...domain.map((route) => buildRouteRow(route, true)));
  }
  const removedSection = byId('removed-routes-section');
  const removedBody = byId('removed-routes');
  const removedSummary = byId('removed-routes-summary');
  if (removedSection && removedBody) {
    removedSection.hidden = allRemoved.length === 0;
    if (removedSummary) {
      removedSummary.textContent = `相对旧基线已移除的组合（${allRemoved.length} 组）`;
    }
    removedBody.replaceChildren(...allRemoved.map((route) => buildRouteRow(route, Boolean(routeDomain(route)))));
  }
  const comparison = view.comparison;
  const baseline = view.confirmed ? `已确认基线 ${view.confirmed}` : '待首次 Human 确认';
  const compared = comparison?.baseline === 'previous' ? ` · 与上一份 ${comparison.from} 比较` : '';
  const changes = comparison
    ? ` · ${comparison.summary.changed_combinations} 个组合变化，${comparison.human_review_count} 个待核对`
    : '';
  byId('baseline-status').textContent = baseline + compared + changes;
}

function openExpectationDetail(result) {
  const dialog = byId('rule-dialog');
  if (!dialog) return;
  const kindLabel = own(expectationKindLabels, result.kind) ? expectationKindLabels[result.kind] : '自定义期望';
  byId('rule-dialog-id').textContent = result.id;
  byId('rule-dialog-title').textContent = `期望规则 · ${kindLabel}`;
  byId('rule-dialog-basis').textContent = result.origin || '策略期望配置';

  const badges = byId('rule-dialog-badges');
  badges.replaceChildren();
  const statusText = own(expectationLabels, result.status) ? expectationLabels[result.status] : result.status;
  const pillCls = result.status === 'fail' ? 'status-pill status-removed'
    : result.status === 'pass' ? 'status-pill status-unchanged' : 'status-pill status-pending';
  badges.append(node('span', statusText, pillCls));
  badges.append(node('span', kindLabel, 'exp-kind'));

  const expiresRow = byId('rule-dialog-expires-row');
  expiresRow.hidden = true;

  const lines = [];
  if (result.summary) lines.push(`说明：${result.summary}`);
  const dom = result.domain || result.specialty;
  const diffLabel = result.difficulty && own(DIFFICULTY_META, result.difficulty)
    ? DIFFICULTY_META[result.difficulty].label : result.difficulty;
  const scopeParts = [
    result.role ? `角色 ${result.role}` : null,
    result.task ? `动作 ${result.task}` : null,
    diffLabel ? `难度 ${diffLabel}` : null,
    dom ? `领域 +${dom}` : null,
    result.plan ? `订阅 ${result.plan}` : null,
  ].filter(Boolean);
  if (scopeParts.length) lines.push(`适用范围：${scopeParts.join(' · ')}`);
  if (Array.isArray(result.models) && result.models.length) {
    if (result.kind === 'chain' && Array.isArray(result.chain_plans)) {
      const chainText = result.models.map((m, i) => {
        const plan = result.chain_plans[i];
        return plan && plan !== '*' ? `${m} (${plan})` : m;
      }).join(' → ');
      lines.push(`要求顺序：${chainText}`);
    } else {
      const verb = result.kind === 'exclude' ? '禁止模型' : result.kind === 'prefer_when_present' ? '优先模型' : '允许模型';
      lines.push(`${verb}：${result.models.join('、')}`);
    }
  }
  if (result.require_default) lines.push('默认档要求：必须作为该组合的默认首选。');
  if (result.kind === 'dispatch_recorded' && typeof result.unrecorded === 'number') {
    lines.push(`当前对账：发现 ${result.unrecorded} 次派活没有 opena2a 记录。`);
  }
  if (Array.isArray(result.routes) && result.routes.length) {
    lines.push(`违反组合：${result.routes.map(routeLabel).join('、')}`);
  }
  byId('rule-dialog-premise').textContent = lines.join('\n') || '暂无额外详情。';

  const protectNote = byId('rule-dialog-protect-note');
  protectNote.hidden = result.status !== 'fail';
  if (result.status === 'fail') {
    protectNote.textContent = '该期望当前处于违反状态：在修复路由/派活问题或显式更新 strategy-expectations.toml 之前，无法将这份快照确认为新基线。';
  }
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function renderExpectations(report) {
  const statusEl = byId('expectations-status');
  statusEl.textContent = report?.configured
    ? `${report.results.length} 条期望，${report.violations} 条违反`
    : '当前快照未记录已配置的期望。';
  statusEl.className = !report?.configured
    ? 'muted card-summary'
    : (report.violations > 0 ? 'warning card-summary' : 'ok-text card-summary');
  const rows = (report?.results || []).map((result) => {
    const item = node('li', undefined, result.status === 'fail' ? 'exp-item exp-fail' : 'exp-item');
    const head = node('div', undefined, 'exp-head');
    const statusText = own(expectationLabels, result.status) ? expectationLabels[result.status] : result.status;
    const statusCls = result.status === 'fail' ? 'status-pill status-removed'
      : result.status === 'pass' ? 'status-pill status-unchanged' : 'status-pill status-pending';
    head.append(node('span', statusText, statusCls));
    const btn = node('button', result.id, 'rule-link');
    btn.type = 'button';
    btn.title = '点击查看期望详情';
    btn.addEventListener('click', () => openExpectationDetail(result));
    head.append(btn);
    if (own(expectationKindLabels, result.kind)) {
      head.append(node('span', expectationKindLabels[result.kind], 'exp-kind'));
    }
    if (result.origin) head.append(node('span', result.origin, 'exp-origin'));
    item.append(head);

    if (result.summary) {
      item.append(node('div', result.summary, 'exp-summary'));
    }

    const detail = node('div', undefined, 'exp-detail');
    const dom = result.domain || result.specialty;
    const diffLabel = result.difficulty && own(DIFFICULTY_META, result.difficulty)
      ? DIFFICULTY_META[result.difficulty].label : result.difficulty;
    const scope = [
      result.role,
      result.task,
      diffLabel,
      dom ? `+${dom}` : null,
      result.plan ? `plan=${result.plan}` : null,
    ].filter(Boolean).join(' ');
    if (scope) detail.append(node('span', `范围：${scope}`));
    if (Array.isArray(result.models) && result.models.length) {
      const sep = result.kind === 'chain' ? ' → ' : ', ';
      detail.append(node('code', result.models.join(sep)));
    }
    if (result.kind === 'dispatch_recorded' && typeof result.unrecorded === 'number') {
      detail.append(node('span', result.unrecorded > 0 ? `未记录派活：${result.unrecorded} 次（不阻塞基线确认）` : '全部派活均有记录',
        result.unrecorded > 0 ? 'pending' : 'ok-text'));
    }
    if (Array.isArray(result.routes) && result.routes.length) {
      detail.append(node('span', `违反组合：${result.routes.map(routeLabel).join('、')}`, 'warning'));
    }
    if (detail.children.length) item.append(detail);
    return item;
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
    const cls = (route.primary ? route.available : route.backup_configured) ? '' : 'pending';
    rows.push(node('li', `${title} · ${coverage}`, cls));
  }
  if (!view.backup_coverage.length) rows.push(node('li', '当前快照未记录 rootorc 接管覆盖。', 'muted'));
  byId('coverage').replaceChildren(...rows);
}

function renderDispatchAudit(audit) {
  const box = byId('dispatch-audit');
  const counts = audit?.counts;
  if (!audit?.complete || !counts) {
    box.replaceChildren(node('span', '暂无完整的派活对账。', 'muted'));
    return;
  }
  const items = [
    ['首选', counts.primary, 'stat-ok'],
    ['备选', counts.fallback, ''],
    ['有理由的偏离', counts.deviation, ''],
    ['无记录', counts.unrecorded, counts.unrecorded > 0 ? 'stat-warn' : 'stat-ok'],
  ].map(([label, val, extra]) => {
    const pill = node('span', undefined, `stat-pill ${extra}`.trim());
    pill.append(node('span', label), node('strong', String(val)));
    return pill;
  });
  const scopeLabel = audit.run
    ? `单 Run ${audit.run}`
    : audit.scope_kind === 'registered_rootorcs'
      ? (Number.isInteger(audit.run_count) ? `已注册 Rootorc (${audit.run_count} Run)` : '已注册 Rootorc')
      : '全机';
  const windowLabel = audit.since
    ? (audit.until ? `${audit.since} ~ ${audit.until}` : `自 ${audit.since}`)
    : '全历史';
  items.push(node('span', `${scopeLabel} · ${windowLabel} · 统计时间 ${audit.captured_at}`, 'audit-time'));
  box.replaceChildren(...items);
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
  status.className = `${view.tone} card-summary`;
  for (const [id, text] of [['review-summary', view.summary], ['review-meta', view.metadata]]) {
    const element = byId(id);
    element.textContent = text;
    element.hidden = !text;
  }
  const findings = byId('review-findings');
  findings.hidden = !view.findings.length;
  findings.replaceChildren(...view.findings.map(text => node('li', text)));
}

function strategyDisplayName(name) {
  return name ? name : '默认规则（recommend.toml）';
}

function updateSwitchButtonState() {
  const select = byId('strategy-select');
  const button = byId('strategy-switch-btn');
  if (!select || !button) return;
  const currentValue = currentActiveStrategy || '';
  button.disabled = select.value === currentValue;
}

function renderStrategySwitcher(view) {
  const container = byId('strategy-switcher');
  const select = byId('strategy-select');
  if (!container || !select) return;
  const profiles = Array.isArray(view?.available_strategies)
    ? view.available_strategies.filter((item) => typeof item === 'string' && item)
    : [];
  currentActiveStrategy = typeof view?.active_strategy === 'string' && view.active_strategy
    ? view.active_strategy
    : null;
  currentAvailableStrategies = profiles;
  if (view?.demo || !profiles.length) {
    container.hidden = true;
    select.replaceChildren();
    return;
  }
  const options = [];
  for (const name of profiles) {
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name === currentActiveStrategy ? `${name}（当前）` : name;
    options.push(opt);
  }
  const defaultOpt = document.createElement('option');
  defaultOpt.value = '';
  defaultOpt.textContent = currentActiveStrategy === null
    ? '默认规则（当前）'
    : '默认规则（recommend.toml）';
  options.push(defaultOpt);
  select.replaceChildren(...options);
  select.value = currentActiveStrategy || '';
  container.hidden = false;
  updateSwitchButtonState();
}

function applyStrategyView(view, noticePrefix) {
  const status = byId('snapshot-status');
  currentRuleCatalog = view.rule_catalog || {};
  renderStrategySwitcher(view);
  renderDispatchAudit(view.dispatch_audit);
  byId('route-section').hidden = !view.snapshot;
  byId('details').hidden = !view.snapshot;
  if (!view.snapshot) {
    status.textContent = view.demo ? '演示模式不读取私有策略快照。' : '暂无策略快照。';
    return;
  }
  const profilePrefix = view.active_strategy ? `策略 ${view.active_strategy} · ` : '';
  status.textContent = `${noticePrefix || ''}${profilePrefix}快照 ${view.snapshot} · ${view.captured_at}`;
  renderRoutes(view);
  renderExpectations(view.expectations);
  renderLifecycle(view.rule_lifecycle);
  renderCoverage(view);
  renderReview(view.llm_review);
}

function openSwitchConfirmDialog() {
  const select = byId('strategy-select');
  const dialog = byId('strategy-confirm-dialog');
  if (!select || !dialog) return;
  const target = select.value || null;
  if (target === currentActiveStrategy) return;
  const summary = byId('strategy-confirm-summary');
  const errBox = byId('strategy-confirm-error');
  const okBtn = byId('strategy-confirm-ok');
  const cancelBtn = byId('strategy-confirm-cancel');
  summary.textContent = `确认将全局生效策略从「${strategyDisplayName(currentActiveStrategy)}」切换为「${strategyDisplayName(target)}」？切换后会立即生成新快照并按新策略路由所有 recommend 请求与守护服务。`;
  errBox.hidden = true;
  errBox.textContent = '';
  okBtn.disabled = false;
  okBtn.textContent = '确认切换';
  cancelBtn.disabled = false;
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function closeSwitchConfirmDialog() {
  const dialog = byId('strategy-confirm-dialog');
  if (!dialog) return;
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

async function confirmSwitchStrategy() {
  const select = byId('strategy-select');
  const okBtn = byId('strategy-confirm-ok');
  const cancelBtn = byId('strategy-confirm-cancel');
  const errBox = byId('strategy-confirm-error');
  if (!select || !okBtn) return;
  const target = select.value || null;
  okBtn.disabled = true;
  cancelBtn.disabled = true;
  okBtn.textContent = '切换中…';
  errBox.hidden = true;
  errBox.textContent = '';
  try {
    const response = await fetch('/api/strategy/use', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ strategy: target }),
      cache: 'no-store',
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(body.error || 'strategy_switch_failed');
    }
    closeSwitchConfirmDialog();
    applyStrategyView(body, '已切换 · ');
  } catch (error) {
    errBox.textContent = `切换失败：${error && error.message ? error.message : 'strategy_switch_failed'}`;
    errBox.hidden = false;
    okBtn.disabled = false;
    cancelBtn.disabled = false;
    okBtn.textContent = '确认切换';
  }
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
    applyStrategyView(view);
  } catch (_) {
    renderDispatchAudit(null);
    status.className = 'warning';
    status.textContent = '无法读取当前策略快照。';
  } finally {
    reload.disabled = false;
  }
}

function bindInteractions() {
  const closeBtn = byId('rule-dialog-close');
  const dialog = byId('rule-dialog');
  if (closeBtn && dialog) {
    closeBtn.addEventListener('click', () => dialog.close ? dialog.close() : dialog.removeAttribute('open'));
    dialog.addEventListener('click', (event) => {
      if (event.target !== dialog || !dialog.getBoundingClientRect) return;
      const rect = dialog.getBoundingClientRect();
      const outside = event.clientX < rect.left || event.clientX > rect.right
        || event.clientY < rect.top || event.clientY > rect.bottom;
      if (outside) {
        dialog.close ? dialog.close() : dialog.removeAttribute('open');
      }
    });
  }
  const select = byId('strategy-select');
  const switchBtn = byId('strategy-switch-btn');
  const confirmDialog = byId('strategy-confirm-dialog');
  const confirmOk = byId('strategy-confirm-ok');
  const confirmCancel = byId('strategy-confirm-cancel');
  const confirmClose = byId('strategy-confirm-close');
  if (select) {
    select.addEventListener('change', updateSwitchButtonState);
  }
  if (switchBtn) {
    switchBtn.addEventListener('click', openSwitchConfirmDialog);
  }
  if (confirmOk) {
    confirmOk.addEventListener('click', confirmSwitchStrategy);
  }
  if (confirmCancel) {
    confirmCancel.addEventListener('click', closeSwitchConfirmDialog);
  }
  if (confirmClose) {
    confirmClose.addEventListener('click', closeSwitchConfirmDialog);
  }
  if (confirmDialog) {
    confirmDialog.addEventListener('click', (event) => {
      if (event.target !== confirmDialog || !confirmDialog.getBoundingClientRect) return;
      const rect = confirmDialog.getBoundingClientRect();
      const outside = event.clientX < rect.left || event.clientX > rect.right
        || event.clientY < rect.top || event.clientY > rect.bottom;
      if (outside) {
        closeSwitchConfirmDialog();
      }
    });
  }
  document.addEventListener('click', (event) => {
    const clickedTip = event.target.closest ? event.target.closest('.tip') : null;
    document.querySelectorAll('.tip.tip-open').forEach((el) => {
      if (el !== clickedTip) el.classList.remove('tip-open');
    });
    if (clickedTip) {
      event.preventDefault();
      event.stopPropagation();
      clickedTip.classList.toggle('tip-open');
    }
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      document.querySelectorAll('.tip.tip-open').forEach((el) => el.classList.remove('tip-open'));
    }
  });
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    groupRoutes, splitRoutes, routeLabel, routeDifficulty, routeDomain,
    ruleInfo, reviewViewModel, renderRoutes, renderReview, renderLifecycle,
    renderStrategySwitcher, strategyDisplayName,
  };
}
if (typeof document !== 'undefined') {
  bindInteractions();
  byId('reload').addEventListener('click', refresh);
  refresh();
}
