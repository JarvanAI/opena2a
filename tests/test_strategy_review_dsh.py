import json
import os
from pathlib import Path
from shutil import which
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from opena2a.runner import CommandError
from opena2a.strategy_config import LlmReviewSettings
from opena2a.strategy_review import DshStrategyReviewer, ReviewError, run_review
from opena2a.strategy_review_diff import build_diff
from test_strategy_review import GOOD
from test_strategy_review_diff import route, snapshot


SESSION = 'session-00000000-0000-4000-8000-000000000001'
PAYLOAD = {'schema': 'opena2a.strategy_diff.v1', 'summary': {'changed': 1}, 'fixture': 'diff-content-fixture'}


class DshTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.config = self.root / 'config'
        self.config.mkdir()
        self.home = self.root / 'home'
        self.env = self.enterContext(patch.dict(os.environ, {
            'UNRELATED_TEST_VAR': 'fixture', 'OPENA2A_CONFIG_DIR': str(self.config), 'HOME': str(self.home),
        }))
        self.enterContext(patch('pathlib.Path.home', return_value=self.home))
        self.env.pop('DEEPSEEK_API_KEY', None)
        self.secrets = self.config / 'secrets.env'
        self.dsh_credentials = self.home / '.dsh' / '.credentials.yaml'
        self.dsh_credentials.parent.mkdir(parents=True)
        self.dsh_credentials.write_text('refs:\n  DEEPSEEK_API_KEY: fixture-dsh\n', encoding='utf-8')
        self.dsh_credentials.chmod(0o600)
        self.turns = []
        self.runner_failure = None
        self.prove_on_error = False
        self.version = '0.2.2-rc.3'
        self.payload = PAYLOAD

    def runner(self, argv, *, env, timeout, max_bytes):
        turn = Path(env['DSH_HOME'])
        self.assertEqual(env['HOME'], str(turn))
        self.assertEqual(env['DSH_TELEMETRY_MODE'], 'OFF')
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(turn.stat().st_mode), 0o700)
        self.assertNotIn('UNRELATED_TEST_VAR', env)
        self.assertEqual(turn.parent, self.root / 'strategy' / 'review-dsh')
        if argv == ['dsh', '--version']:
            self.assertNotIn('DEEPSEEK_API_KEY', env)
            return self.version + '\n'
        self.turns.append((turn, env.copy()))
        self.assertEqual(argv, ['dsh', '--profile', 'headless', '--patch', str(turn / 'patch.yml'),
                                '--json', 'opena2a-strategy-review'])
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE((turn / 'input.json').stat().st_mode), 0o600)
        self.assertIn('deepseek-v4-pro', (turn / 'patch.yml').read_text(encoding='utf-8'))
        if self.runner_failure != 'no-proof' and (not isinstance(self.runner_failure, CommandError) or self.prove_on_error):
            self.write(turn / 'session.json', {'ready': True, 'session_id': SESSION})
        if isinstance(self.runner_failure, CommandError):
            raise self.runner_failure
        if env.get('OPENA2A_STRATEGY_REVIEW_PROBE') != '1' and self.runner_failure != 'no-result':
            self.assertEqual(json.loads((turn / 'input.json').read_text(encoding='utf-8')), self.payload)
            self.assertEqual(timeout, 45)
            self.write(turn / 'review.json', GOOD)
        return 'unused output'

    def write(self, path, value):
        path.write_text(json.dumps(value), encoding='utf-8')
        path.chmod(0o600)

    def reviewer(self):
        return DshStrategyReviewer(self.root, 'deepseek-v4-pro', runner=self.runner)

    def test_credential_priority_and_per_turn_disposal(self):
        self.secrets.write_text('export DEEPSEEK_API_KEY="fixture-file" # fixture\n', encoding='utf-8')
        self.secrets.chmod(0o600)
        self.env['DEEPSEEK_API_KEY'] = '  fixture-env  '
        self.assertEqual(self.reviewer().review(PAYLOAD, timeout=45), GOOD)
        self.env['DEEPSEEK_API_KEY'] = ' \t '
        self.assertEqual(self.reviewer().review(PAYLOAD, timeout=45), GOOD)
        self.secrets.chmod(0o400)
        self.assertEqual(self.reviewer().review(PAYLOAD, timeout=45), GOOD)
        if os.name == 'nt':
            self.secrets.chmod(0o600)
        self.secrets.unlink()
        self.assertEqual(self.reviewer().review(PAYLOAD, timeout=45), GOOD)
        self.assertEqual([env['DEEPSEEK_API_KEY'] for _, env in self.turns],
                         ['fixture-env', 'fixture-file', 'fixture-file', 'fixture-dsh'])
        self.assertEqual(len({turn for turn, _ in self.turns}), 4)
        self.assertTrue(all(not turn.exists() for turn, _ in self.turns))
        self.assertEqual(set(self.root.iterdir()), {self.config, self.home, self.root / 'strategy'})

    def test_unsafe_secrets_file_is_rejected_without_falling_back(self):
        runner = Mock()
        reviewer = DshStrategyReviewer(self.root, 'deepseek-flash', runner=runner)
        self.secrets.write_text('DEEPSEEK_API_KEY=fixture-file\n', encoding='utf-8')
        if os.name == 'posix':
            for mode in (0o644, 0o700):
                self.secrets.chmod(mode)
                with self.subTest(mode=mode), self.assertRaisesRegex(ReviewError, 'review_credential_missing') as raised:
                    reviewer.review(PAYLOAD, timeout=45)
                self.assertFalse(raised.exception.attempted)
        target = self.config / 'fixture-target'
        self.secrets.rename(target)
        target.chmod(0o600)
        self.secrets.symlink_to(target)
        states = ('linked', 'dangling', 'fifo') if os.name == 'posix' else ('linked', 'dangling')
        for state in states:
            if state == 'dangling':
                target.unlink()
            elif state == 'fifo':
                self.secrets.unlink()
                os.mkfifo(self.secrets, 0o600)
            with self.subTest(state=state), self.assertRaisesRegex(ReviewError, 'review_credential_missing'):
                reviewer.review(PAYLOAD, timeout=45)
        runner.assert_not_called()

    def test_missing_credential_avoids_all_subprocesses(self):
        self.dsh_credentials.unlink()
        self.env['DEEPSEEK_API_KEY'] = ' \t '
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
        for failure, proof, expected, attempted in (
            (CommandError('timeout'), False, 'review_timeout', True),
            (CommandError('exit_1'), False, 'review_provider_unavailable', False),
            (CommandError('exit_1'), True, 'review_provider_error', True),
            ('no-proof', False, 'review_provider_unavailable', False),
            ('no-result', True, 'review_invalid_output', True),
        ):
            with self.subTest(failure=failure, proof=proof):
                self.runner_failure = failure
                self.prove_on_error = proof
                with self.assertRaisesRegex(ReviewError, expected) as raised:
                    self.reviewer().review(PAYLOAD, timeout=45)
                self.assertEqual(raised.exception.attempted, attempted)
        self.assertTrue(all(not turn.exists() for turn, _ in self.turns))

    def test_stopped_turn_releases_reservation_without_creating_failure_cooldown(self):
        diff = build_diff(snapshot(), snapshot([route('design')]), 'confirmed')
        self.payload = diff.payload
        settings = LlmReviewSettings(model='deepseek-v4-pro')
        folder = self.root / 'strategy'
        index = folder / 'review-index.json'
        self.runner_failure = CommandError('stopped')
        for proof in (False, True):
            stop = Event()
            self.prove_on_error = proof

            def runner(argv, **options):
                if argv != ['dsh', '--version']:
                    stop.set()
                return self.runner(argv, **options)

            provider = DshStrategyReviewer(self.root, settings.model, runner=runner)
            result = run_review(folder, diff, settings, provider, stop=stop)
            with self.subTest(proof=proof):
                self.assertEqual((result['status'], result['error_code']), ('skipped', 'review_stopped'))
                state = json.loads(index.read_text(encoding='utf-8'))
                self.assertEqual(state['failures'], {})
                self.assertEqual(state['in_flight'], {})
                self.assertEqual(sum(state['daily_calls'].values()), int(proof))
        self.runner_failure = None
        self.assertEqual(run_review(folder, diff, settings, self.reviewer())['status'], 'ok')

    def test_probe_uses_no_credentials(self):
        with patch('opena2a.strategy_review._credential', side_effect=AssertionError('probe read credentials')):
            self.assertEqual(self.reviewer().probe(), 'strategy_review_harness_verified')
        self.assertNotIn('DEEPSEEK_API_KEY', self.turns[0][1])
        self.assertEqual(self.turns[0][1]['OPENA2A_STRATEGY_REVIEW_PROBE'], '1')

    def test_patch_explicitly_disables_authentication_plugins(self):
        patch_file = Path(__file__).resolve().parents[1] / 'opena2a/data/strategy_review/patch.yml'
        for plugin in ('deepseek-account', 'credentials'):
            with self.subTest(plugin=plugin):
                self.assertIn(f'- id: {plugin}\n  disabled: true\n', patch_file.read_text(encoding='utf-8'))

    def test_wheel_contract_requires_shared_dsh_module(self):
        from check_package import CheckFailure, REPO_ROOT, _check_playbooks

        module = 'opena2a/ops/dsh.py'
        members = {path.relative_to(REPO_ROOT).as_posix() for path in (REPO_ROOT / 'opena2a').rglob('*')}
        members.remove(module)
        with (patch('check_package._run', return_value=SimpleNamespace(stdout='{"playbooks": []}')),
              self.assertRaisesRegex(CheckFailure, 'opena2a/ops/dsh.py')):
            _check_playbooks(members, 'fixture-entrypoint', cwd=self.root, env={})

    @unittest.skipUnless(which('node'), 'Node is needed to exercise the DSH harness module.')
    def test_node_restricts_every_tool_and_records_only_one_valid_submission(self):
        harness = Path(__file__).resolve().parents[1] / 'opena2a' / 'data' / 'strategy_review' / 'harness.mjs'
        script = '''
import assert from 'node:assert/strict';
const {apply} = await import(process.argv[2]);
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
const agent = {id: process.argv[3], ctx: {tools: {restrict(policy) { allow = policy.allow; }}}};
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
                command = [which('node'), '--input-type=module', '-', harness.as_uri(), SESSION]
                result = subprocess.run(command, input=script, env=env, capture_output=True, encoding='utf-8', timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                proof = self.root / 'session.json'
                self.assertEqual(json.loads(proof.read_text(encoding='utf-8')), {'ready': True, 'session_id': SESSION})
                proof.unlink()
                output = self.root / 'review.json'
                if probe:
                    self.assertFalse(output.exists())
                else:
                    if os.name == 'posix':
                        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
                    self.assertEqual(json.loads(output.read_text(encoding='utf-8'))['verdict'], 'ok')
                    output.unlink()
