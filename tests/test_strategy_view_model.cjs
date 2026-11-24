const assert = require('node:assert/strict');
const {test} = require('node:test');
const {reviewViewModel, renderReview, renderLifecycle} = require('../opena2a/web/strategy.js');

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
