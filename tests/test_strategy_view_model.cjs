const assert = require('node:assert/strict');
const {test} = require('node:test');
const {
  groupRoutes, splitRoutes, routeLabel, routeDifficulty, routeDomain,
  ruleInfo, reviewViewModel, renderRoutes, renderReview, renderLifecycle,
  renderStrategySwitcher, strategyDisplayName,
} = require('../opena2a/web/strategy.js');

test('orders suborc specialty right after suborc and merges identical strategies', () => {
  const sameRoot = {
    primary: {agent: 'claude', model: 'opus', effort: 'xhigh', account: '<c>'},
    fallbacks: [{agent: 'antigravity', model: 'gemini-4-neon', effort: 'high', account: '<g>'}],
    rules: [{id: 'R-rootorc-chain', basis: 'Human 2026-11-23', confirm_with_human: true}],
    difference: {status: 'unchanged', confirm_rules: [], before: null},
  };
  const sameWorker = {
    primary: {agent: 'grok', model: 'grok-4.7', effort: 'high', account: '<k>'},
    fallbacks: [],
    rules: [{id: 'R-worker-order', basis: 'Human 2026-11-29', confirm_with_human: true}],
    difference: null,
  };
  const subDaily = {
    primary: {agent: 'antigravity', model: 'gemini-4-neon', effort: 'high', account: '<g>'},
    fallbacks: [{agent: 'codex', model: 'gpt-6.2-astra', effort: 'high', account: '<x>'}],
    rules: [{id: 'R-daily-medium', basis: 'Human 2026-12-01', confirm_with_human: true}],
    difference: null,
  };
  const subSec = {
    primary: {agent: 'antigravity', model: 'gemini-4-carbon', effort: 'high', account: '<g>'},
    fallbacks: [],
    rules: [{id: 'R-specialty', basis: 'Human 2026-11-23', confirm_with_human: false}],
    difference: null,
  };
  const grouped = groupRoutes([
    {role: 'rootorc', task_kind: 'review', specialty: null, ...sameRoot},
    {role: 'rootorc', task_kind: 'design', specialty: null, ...sameRoot},
    {role: 'worker', task_kind: 'implement', specialty: null, ...sameWorker},
    {role: 'worker', task_kind: 'design', specialty: null, ...sameWorker},
    {role: 'suborc', task_kind: 'review', specialty: null, ...subDaily},
    {role: 'suborc', task_kind: 'design', specialty: null, ...subDaily},
    {role: 'suborc', task_kind: 'research', specialty: 'security', ...subSec},
    {role: 'suborc', task_kind: '3d', specialty: 'security', ...subSec},
  ]);
  assert.deepEqual(grouped.map(routeLabel), [
    'rootorc [design, review]',
    'suborc [design, review]',
    'suborc [3d, research] +security',
    'worker [design, implement]',
  ]);
});

test('ruleInfo provides Chinese title and fallback details for rule popups', () => {
  const info = ruleInfo('R-daily-medium', {basis: 'Human 2026-12-01', confirm_with_human: true});
  assert.equal(info.id, 'R-daily-medium');
  assert.match(info.title, /Suborc/);
  assert.equal(info.basis, 'Human 2026-12-01');
  assert.equal(info.confirm_with_human, true);
});

test('maps all review verdicts to fixed labels and classes', () => {
  const labels = [
    ['ok', '通过', 'muted'],
    ['needs_human', '建议核对', 'pending'],
    ['suspect_regression', '疑似回归', 'warning'],
  ];
  for (const [verdict, label, tone] of labels) {
    const view = reviewViewModel({status: 'ok', verdict, findings: []});
    assert.equal(view.label, label);
    assert.equal(view.tone, tone);
  }
});

test('shows degraded and empty states without arbitrary status text', () => {
  assert.deepEqual(reviewViewModel(null), {
    label: '暂无本次差异的 LLM 审查', tone: 'muted', summary: '', metadata: '', findings: [],
  });
  const failed = reviewViewModel({status: 'failed', error_code: 'review_timeout', summary: 'Discarded fixture'});
  assert.equal(failed.label, '审查降级 · review_timeout');
  assert.equal(failed.tone, 'warning');
  assert.equal(failed.summary, '');
  assert.equal(reviewViewModel({status: 'failed', error_code: '<script>'}).label, '审查降级');
});

test('renders provider metadata and model text as DOM text nodes', () => {
  const elements = new Map();
  const element = () => ({
    textContent: '',
    children: [],
    set innerHTML(value) { assert.fail('unsafe HTML assignment: ' + value); },
    replaceChildren(...children) { this.children = children; },
  });
  global.document = {
    createElement: element,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
  };
  try {
    const review = {
      status: 'ok', verdict: 'needs_human', summary: '<em>Fixture literal</em>',
      provider: 'dsh', model: 'deepseek-flash', reviewed_at: '2030-01-01T12:00:00Z',
      findings: [{severity: 'warn', scope: 'rootorc/design', rule_id: 'R-fixture', message: '<b>Fixture finding</b>'}],
    };
    renderReview(review);
    assert.equal(elements.get('review-summary').textContent, review.summary);
    assert.equal(elements.get('review-meta').textContent, 'dsh / deepseek-flash · 2030-01-01T12:00:00Z');
    assert.equal(elements.get('review-findings').children[0].textContent,
      'warn · rootorc/design · R-fixture · <b>Fixture finding</b>');
    renderReview(null);
    assert.equal(elements.get('review-summary').hidden, true);
    assert.equal(elements.get('review-meta').hidden, true);
    assert.equal(elements.get('review-findings').children.length, 0);
  } finally {
    delete global.document;
  }
});

test('renders rule expiry warnings and advisory approval streaks', () => {
  const rows = { replaceChildren(...children) { this.children = children; } };
  const section = {};
  global.document = {
    createElement: () => ({}),
    getElementById: (id) => id === 'rule-lifecycle-section' ? section : rows,
  };
  try {
    renderLifecycle({
      expiring_rules: [
        {rule_id: 'R-worker-order', expires: '2026-12-20', status: 'expired', needs_review: true},
        {rule_id: 'R-pool-capacity', expires: '2027-12-20', status: 'ok', needs_review: false},
      ],
      streaks: {'R-worker-order': {stage: 'A', streak: 10, eligible_for_stage_b: true}},
    });
    assert.equal(section.hidden, false);
    assert.deepEqual(rows.children.map(row => row.textContent), [
      'R-worker-order · 2026-12-20 · 已到期，需核对',
      'R-worker-order · 阶段 A · 连续原样批准 10 次 · 可考虑阶段 B',
    ]);
    renderLifecycle(null);
    assert.equal(section.hidden, true);
    assert.deepEqual(rows.children, []);
  } finally {
    delete global.document;
  }
});

test('splits v14 3D routes into base table and domain overlay table without merging standard and hard', () => {
  const mk = (role, task_kind, difficulty, domain, model, effort) => ({
    role,
    task_kind,
    difficulty,
    domain,
    specialty: domain,
    primary: {agent: 'antigravity', model, effort, account: '<g>'},
    fallbacks: [],
    rules: [{id: difficulty === 'hard' ? 'R-super-pool' : 'R-daily-medium', basis: 'Human 2026-12-02', confirm_with_human: true}],
    difference: {status: 'unchanged', confirm_rules: [], before: null},
  });
  const routes = [
    mk('worker', 'implement', 'standard', null, 'gpt-6.2-sol', 'high'),
    mk('suborc', 'design', 'hard', '3d', 'gpt-6.2-astra', 'xhigh'),
    mk('suborc', 'review', 'hard', null, 'gpt-6.2-astra', 'xhigh'),
    mk('suborc', 'design', 'hard', null, 'gemini-4-neon', 'xhigh'),
    mk('suborc', 'design', 'hard', 'security', 'gemini-4-carbon', 'high'),
    mk('suborc', 'review', 'standard', null, 'gpt-6.2-astra', 'high'),
    mk('suborc', 'design', 'standard', null, 'gemini-4-neon', 'high'),
    mk('suborc', 'investigation', 'standard', null, 'gemini-4-neon', 'medium'),
    mk('rootorc', 'design', 'standard', null, 'gemini-4-neon', 'high'),
  ];
  const {base, domain} = splitRoutes(routes);
  assert.deepEqual(base.map(routeLabel), [
    'rootorc design',
    'suborc investigation',
    'suborc design',
    'suborc review',
    'suborc design [hard]',
    'suborc review [hard]',
    'worker implement',
  ]);
  assert.deepEqual(domain.map(routeLabel), [
    'suborc design [hard] +security',
    'suborc design [hard] +3d',
  ]);
  assert.equal(routeDifficulty({role: 'suborc', task_kind: 'frontier'}), 'hard');
  assert.equal(routeDomain({role: 'suborc', task_kind: 'design', specialty: 'security'}), 'security');
});

test('keeps all 7 v14 base semantic rows separate when candidates and baseline are empty', () => {
  const empty = (role, task_kind, difficulty, domain, rule) => ({
    role,
    task_kind,
    difficulty,
    domain,
    specialty: domain,
    primary: null,
    fallbacks: [],
    rules: [{id: rule, basis: 'Human 2026-12-02', confirm_with_human: true}],
    difference: null,
  });
  const routes = [
    empty('rootorc', 'design', 'standard', null, 'R-rootorc-chain'),
    empty('worker', 'implement', 'standard', null, 'R-worker-order'),
    empty('suborc', 'investigation', 'standard', null, 'R-daily-medium'),
    empty('suborc', 'design', 'standard', null, 'R-daily-medium'),
    empty('suborc', 'review', 'standard', null, 'R-daily-medium'),
    empty('suborc', 'design', 'hard', null, 'R-super-pool'),
    empty('suborc', 'review', 'hard', null, 'R-super-pool'),
    empty('suborc', 'design', 'hard', 'security', 'R-specialty'),
    empty('suborc', 'design', 'hard', '3d', 'R-specialty'),
  ];
  const {base, domain} = splitRoutes(routes, {rulesVersion: 14});
  assert.deepEqual(base.map(routeLabel), [
    'rootorc design',
    'suborc investigation',
    'suborc design',
    'suborc review',
    'suborc design [hard]',
    'suborc review [hard]',
    'worker implement',
  ]);
  assert.deepEqual(domain.map(routeLabel), [
    'suborc design [hard] +security',
    'suborc design [hard] +3d',
  ]);
});

test('strategy.css left-aligns first-column tooltips to prevent narrow-screen clipping', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const css = fs.readFileSync(path.join(__dirname, '..', 'opena2a', 'web', 'strategy.css'), 'utf8');
  assert.match(css, /thead th:first-child \.tip::after,\s*tbody th \.tip::after\s*\{\s*left:\s*0;/);
});

test('renderRoutes partitions base and domain tables safely without innerHTML', () => {
  const elements = new Map();
  const makeEl = (tag) => {
    const el = {
      tagName: tag,
      textContent: '',
      className: '',
      children: [],
      attrs: {},
      hidden: false,
      set innerHTML(value) { assert.fail('unsafe HTML assignment: ' + value); },
      setAttribute(name, value) { this.attrs[name] = value; },
      addEventListener() {},
      append(...nodes) { this.children.push(...nodes); },
      replaceChildren(...nodes) { this.children = nodes; },
    };
    return el;
  };
  global.document = {
    createElement: makeEl,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeEl('div'));
      return elements.get(id);
    },
  };
  try {
    renderRoutes({
      confirmed: 'snap.json',
      rules_version: 14,
      comparison: {baseline: 'confirmed', from: 'snap.json', summary: {changed_combinations: 2}, human_review_count: 0},
      routes: [
        {role: 'suborc', task_kind: 'design', difficulty: 'standard', domain: null, specialty: null,
          primary: {agent: 'antigravity', model: 'gemini-4-neon', effort: 'high', account: '<g>'},
          fallbacks: [], rules: [], difference: null},
        {role: 'suborc', task_kind: 'design', difficulty: 'hard', domain: '3d', specialty: '3d',
          primary: {agent: 'codex', model: 'gpt-6.2-astra', effort: 'xhigh', account: '<x>'},
          fallbacks: [], rules: [], difference: null},
      ],
      removed_routes: [
        {role: 'suborc', task_kind: 'frontier', difficulty: 'hard', domain: null, specialty: null,
          primary: null, fallbacks: [], rules: [],
          difference: {status: 'removed', confirm_rules: [], before: null}},
        {role: 'suborc', task_kind: 'research', difficulty: 'hard', domain: null, specialty: null,
          primary: null, fallbacks: [], rules: [],
          difference: {status: 'removed', confirm_rules: [], before: null}},
      ],
    });
    assert.equal(elements.get('routes').children.length, 1);
    assert.equal(elements.get('domain-routes').children.length, 1);
    assert.equal(elements.get('domain-routes-section').hidden, false);
    assert.equal(elements.get('removed-routes').children.length, 1);
    assert.equal(elements.get('removed-routes-section').hidden, false);

    renderRoutes({
      confirmed: null,
      rules_version: 14,
      comparison: null,
      routes: [
        {role: 'rootorc', task_kind: 'design', difficulty: 'standard', domain: null, specialty: null,
          primary: null, fallbacks: [], rules: [], difference: null},
      ],
      removed_routes: [],
    });
    assert.equal(elements.get('routes').children.length, 1);
    assert.equal(elements.get('domain-routes').children.length, 0);
    assert.equal(elements.get('domain-routes-section').hidden, true);
    assert.equal(elements.get('removed-routes').children.length, 0);
    assert.equal(elements.get('removed-routes-section').hidden, true);
  } finally {
    delete global.document;
  }
});

test('renderStrategySwitcher renders options safely and disables button until selection changes', () => {
  const elements = new Map();
  const makeEl = (tag) => ({
    tagName: tag,
    value: '',
    textContent: '',
    hidden: false,
    disabled: false,
    children: [],
    set innerHTML(value) { assert.fail('unsafe HTML assignment: ' + value); },
    replaceChildren(...nodes) { this.children = nodes; },
  });
  global.document = {
    createElement: makeEl,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeEl('div'));
      return elements.get(id);
    },
  };
  try {
    renderStrategySwitcher({
      active_strategy: 'personal',
      available_strategies: ['agent-team', 'personal'],
    });
    assert.equal(elements.get('strategy-switcher').hidden, false);
    const select = elements.get('strategy-select');
    assert.deepEqual(select.children.map((opt) => opt.value), ['agent-team', 'personal', '']);
    assert.equal(select.value, 'personal');
    assert.equal(elements.get('strategy-switch-btn').disabled, true);
    assert.equal(strategyDisplayName('agent-team'), 'agent-team');
    assert.equal(strategyDisplayName(null), '默认规则（recommend.toml）');

    renderStrategySwitcher({demo: true, available_strategies: ['personal']});
    assert.equal(elements.get('strategy-switcher').hidden, true);
  } finally {
    delete global.document;
  }
});
