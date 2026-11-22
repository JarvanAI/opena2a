const assert = require('node:assert/strict');
const {test} = require('node:test');
const {reviewViewModel, renderReview} = require('../opena2a/web/strategy.js');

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
