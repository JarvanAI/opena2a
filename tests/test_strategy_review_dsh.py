import json
import os
from pathlib import Path
from shutil import which
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from opena2a.quota.model import QuotaSourceError
from opena2a.runner import CommandError
from opena2a.strategy_review import DshStrategyReviewer, ReviewError
from test_strategy_review import GOOD


SESSION = 'session-00000000-0000-4000-8000-000000000001'
PAYLOAD = {'schema': 'opena2a.strategy_diff.v1', 'summary': {'changed': 1}, 'fixture': 'diff-content-fixture'}


class DshTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.env = self.enterContext(patch.dict(os.environ, {'UNRELATED_TEST_VAR': 'fixture'}))
        self.env.pop('DEEPSEEK_API_KEY', None)
        self.read_secret = self.enterContext(patch('opena2a.strategy_review.read_secret', return_value=None))
        self.read_dsh_key = self.enterContext(patch('opena2a.strategy_review.read_dsh_key', return_value='fixture-dsh'))
        self.turns = []
        self.fail = None
        self.version = '0.2.2-rc.3'

    def runner(self, argv, *, env, timeout, max_bytes):
        turn = Path(env['DSH_HOME'])
        self.assertEqual(env['HOME'], str(turn))
        self.assertEqual(env['DSH_TELEMETRY_MODE'], 'OFF')
        self.assertEqual(stat.S_IMODE(turn.stat().st_mode), 0o700)
        self.assertNotIn('UNRELATED_TEST_VAR', env)
        self.assertEqual(turn.parent, self.root / 'strategy' / 'review-dsh')
        if argv == ['dsh', '--version']:
            self.assertNotIn('DEEPSEEK_API_KEY', env)
            return self.version + '\n'
        self.turns.append((turn, env.copy()))
        self.assertEqual(argv, ['dsh', '--profile', 'headless', '--patch', str(turn / 'patch.yml'),
                                '--json', 'opena2a-strategy-review'])
        self.assertEqual(stat.S_IMODE((turn / 'input.json').stat().st_mode), 0o600)
        self.assertIn('deepseek-v4-pro', (turn / 'patch.yml').read_text())
        if isinstance(self.fail, CommandError):
            raise self.fail
        if self.fail != 'no-proof':
            self.write(turn / 'session.json', {'ready': True, 'session_id': SESSION})
        if env.get('OPENA2A_STRATEGY_REVIEW_PROBE') != '1' and self.fail != 'no-result':
            self.assertEqual(json.loads((turn / 'input.json').read_text()), PAYLOAD)
            self.assertEqual(timeout, 45)
            self.write(turn / 'review.json', GOOD)
        return 'unused output'

    def write(self, path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def reviewer(self):
        return DshStrategyReviewer(self.root, 'deepseek-v4-pro', runner=self.runner)

    def test_credential_priority_and_per_turn_disposal(self):
        self.env['DEEPSEEK_API_KEY'] = 'fixture-env'
        self.assertEqual(self.reviewer().review(PAYLOAD, timeout=45), GOOD)
        self.read_secret.assert_not_called()
        self.read_dsh_key.assert_not_called()
        del self.env['DEEPSEEK_API_KEY']
        self.read_secret.return_value = 'fixture-file'
        self.assertEqual(self.reviewer().review(PAYLOAD, timeout=45), GOOD)
        self.read_secret.assert_called_once_with('DEEPSEEK_API_KEY', file_only=True)
        self.read_dsh_key.assert_not_called()
        self.read_secret.return_value = None
        self.assertEqual(self.reviewer().review(PAYLOAD, timeout=45), GOOD)
        self.read_dsh_key.assert_called_once()
        self.assertEqual([env['DEEPSEEK_API_KEY'] for _, env in self.turns],
                         ['fixture-env', 'fixture-file', 'fixture-dsh'])
        self.assertEqual(len({turn for turn, _ in self.turns}), 3)
        self.assertTrue(all(not turn.exists() for turn, _ in self.turns))
        self.assertEqual(list(self.root.iterdir()), [self.root / 'strategy'])

    def test_missing_credential_avoids_all_subprocesses(self):
        self.read_dsh_key.side_effect = QuotaSourceError('dsh_credential_missing')
        runner = Mock()
        reviewer = DshStrategyReviewer(self.root, 'deepseek-flash', runner=runner)
        with self.assertRaisesRegex(ReviewError, 'review_credential_missing') as raised:
            reviewer.review(PAYLOAD, timeout=45)
        self.assertFalse(raised.exception.attempted)
        runner.assert_not_called()

    def test_wrong_version_and_fail_closed_errors(self):
        self.version = '0.2.2'
        with self.assertRaisesRegex(ReviewError, 'review_provider_unavailable'):
            self.reviewer().review(PAYLOAD, timeout=45)
        self.assertEqual(self.turns, [])
        self.version = '0.2.2-rc.3'
        for failure, expected in ((CommandError('timeout'), 'review_timeout'),
                                  (CommandError('exit_1'), 'review_provider_error'),
                                  ('no-proof', 'review_provider_unavailable'),
                                  ('no-result', 'review_invalid_output')):
            with self.subTest(failure=failure), self.assertRaisesRegex(ReviewError, expected):
                self.fail = failure
                self.reviewer().review(PAYLOAD, timeout=45)
        self.assertTrue(all(not turn.exists() for turn, _ in self.turns))

    def test_probe_uses_no_credentials(self):
        self.env['DEEPSEEK_API_KEY'] = 'fixture-env'
        self.assertEqual(self.reviewer().probe(), 'strategy_review_harness_verified')
        self.assertNotIn('DEEPSEEK_API_KEY', self.turns[0][1])
        self.read_secret.assert_not_called()
        self.read_dsh_key.assert_not_called()

    @unittest.skipUnless(which('node'), 'Node is needed to exercise the DSH harness module.')
    def test_node_restricts_every_tool_and_records_only_one_valid_submission(self):
        harness = Path(__file__).resolve().parents[1] / 'opena2a' / 'data' / 'strategy_review' / 'harness.mjs'
        script = '''
import assert from 'node:assert/strict';
const {apply} = await import(process.argv[1]);
const blocked = ['bash', 'read_file', 'run_code', 'subagent', 'credentials'];
const registry = new Map(blocked.map(name => [name, {name}]));
let created, allow, task;
apply({
  headlessStartup: {task: 'opena2a-strategy-review'},
  tools: {
    register(tool) { registry.set(tool.name, tool); },
    definitions() { return [...registry.values()].filter(tool => allow.includes(tool.name)); },
    executable(name) { return allow.includes(name) ? registry.get(name) : undefined; }
  },
  on(event, listener) { assert.equal(event, 'agent/created'); created = listener; },
  provide(name, value) { assert.equal(name, 'opena2aStrategyReview'); task = value.task; }
});
assert.ok(task.includes('diff-content-fixture'));
const agent = {id: process.argv[2], ctx: {tools: {restrict(policy) { allow = policy.allow; }}}};
await created({agent});
assert.deepEqual(allow, ['submit_strategy_review']);
const tool = registry.get('submit_strategy_review');
const result = {verdict: 'ok', summary: '检查完成', findings: []};
for (const bad of [{...result, verdict: 'other'}, {...result, summary: 'z'.repeat(161)},
                   {...result, extra: true}, {...result, findings: [{}]}]) {
  await assert.rejects(() => tool.execute(bad), /opena2a_scope_denied/);
}
assert.equal(await tool.execute(result), 'Recorded. Reply OK.');
await assert.rejects(() => tool.execute(result), /opena2a_scope_denied/);
'''
        self.write(self.root / 'input.json', PAYLOAD)
        for probe in (False, True):
            with self.subTest(probe=probe):
                env = {'OPENA2A_STRATEGY_REVIEW_TURN': str(self.root)}
                if probe:
                    env['OPENA2A_STRATEGY_REVIEW_PROBE'] = '1'
                command = [which('node'), '--input-type=module', '-e', script, harness.as_uri(), SESSION]
                result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                proof = self.root / 'session.json'
                self.assertEqual(json.loads(proof.read_text()), {'ready': True, 'session_id': SESSION})
                proof.unlink()
                output = self.root / 'review.json'
                if probe:
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
                    self.assertEqual(json.loads(output.read_text())['verdict'], 'ok')
                    output.unlink()
