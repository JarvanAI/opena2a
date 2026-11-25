from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from cli_fixture import python_cli
from opena2a.__main__ import main
from opena2a.quota import usage
from opena2a.runner import run_command
from opena2a.store import MIGRATIONS, open_db, open_db_readonly
from opena2a.timeutil import format_utc, utc_now


def session(session_id, agent='codex', *,
            started='2026-11-19T10:00:00Z', ended='2026-11-19T10:00:10Z', revision='r1'):
    return dict(id=session_id, agent=agent, started_at=started, ended_at=ended,
                transcript_revision=revision)


def tokens(model, input_tokens, output_tokens, cache_read=0, cache_write=0):
    return dict(model=model, input_tokens=input_tokens, output_tokens=output_tokens,
                cache_read_input_tokens=cache_read, cache_creation_input_tokens=cache_write)


def report(session_id, *breakdown):
    return dict(session_id=session_id, breakdown=list(breakdown),
                has_token_data=bool(breakdown),
                total_output_tokens=sum(row['output_tokens'] for row in breakdown))


class Agentsview:
    """A disposable archive implementing the paginated CLI boundary."""

    def __init__(self, sessions, reports):
        self.sessions = sessions
        self.reports = reports
        self.list_calls = []
        self.usage_calls = []

    def __call__(self, argv, **kwargs):
        assert argv[:2] == ['agentsview', 'session']
        assert '--json' in argv
        if argv[2] == 'usage':
            assert '--no-sync' in argv
            self.usage_calls.append(argv[3])
            value = self.reports[argv[3]]
            return value if isinstance(value, str) else json.dumps(value)
        assert argv[2] == 'list'
        since = argv[argv.index('--active-since') + 1] if '--active-since' in argv else None
        cursor = argv[argv.index('--cursor') + 1] if '--cursor' in argv else None
        self.list_calls.append((since, cursor))
        rows = [row for row in self.sessions
                if since is None or utc_now(row['ended_at'] or row['started_at']) >= utc_now(since)]
        rows.sort(key=lambda row: utc_now(row['ended_at'] or row['started_at']), reverse=True)
        start = int(cursor or 0)
        payload = {'sessions': rows[start:start + 2], 'total': len(rows)}
        if start + 2 < len(rows):
            payload['next_cursor'] = str(start + 2)
        return json.dumps(payload)


class QuotaUsageTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temporary) / 'data' / 'opena2a.sqlite'
        self.enterContext(patch.dict(os.environ, {
            'OPENA2A_DATA_DIR': str(self.path.parent),
            'OPENA2A_CONFIG_DIR': str(Path(temporary) / 'unused-config'),
        }))

    def db(self):
        return self.enterContext(closing(open_db()))

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = main(['quota', 'usage', *args])
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def create_previous_database(self):
        self.path.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(self.path)) as previous, previous:
            for migration in MIGRATIONS[:15]:
                for statement in migration:
                    previous.execute(statement)
            previous.execute('PRAGMA user_version = 15')
            previous.execute("INSERT INTO aa_requests (at, status) VALUES ('test', 200)")

    def test_migrates_previous_database_and_keeps_existing_rows(self):
        self.create_previous_database()
        conn = self.db()
        self.assertGreater(conn.execute('PRAGMA user_version').fetchone()[0], 15)
        self.assertEqual(conn.execute('SELECT count(*) FROM usage_sessions').fetchone()[0], 0)
        self.assertEqual(conn.execute('SELECT count(*) FROM usage_cursor').fetchone()[0], 0)
        self.assertEqual(conn.execute('SELECT status FROM aa_requests').fetchone()[0], 200)

    def test_sync_pages_then_fetches_only_new_and_changed_sessions(self):
        older = session('older', ended='2026-11-19T10:00:09Z')
        latest = session('latest', ended='2026-11-19T10:00:10.250Z')
        tied = session('tied', ended='2026-11-19T10:00:10.250Z')
        source = Agentsview([older, latest, tied], {
            row['id']: report(row['id'], tokens('model-a', 10, 20))
            for row in (older, latest, tied)
        })
        with closing(open_db()) as conn:
            self.assertEqual(usage.sync_usage(conn, runner=source), {'status': 'ok', 'sessions': 3})
        self.assertEqual(source.list_calls, [(None, None), (None, '2')])
        self.assertEqual(source.usage_calls, ['latest', 'tied', 'older'])

        conn = self.db()
        source.usage_calls.clear()
        self.assertEqual(usage.sync_usage(conn, runner=source), {'status': 'ok', 'sessions': 0})
        self.assertEqual(source.list_calls[-1], ('2026-11-19T10:00:10Z', None))
        self.assertEqual(source.usage_calls, [])

        latest['transcript_revision'] = 'r2'
        older['ended_at'] = '2026-11-19T10:00:11Z'
        source.sessions.append(session('new', ended=tied['ended_at']))
        source.reports['latest'] = report('latest', tokens('model-b', 30, 60))
        source.reports['new'] = report('new', tokens('model-a', 5, 10))
        self.assertEqual(usage.sync_usage(conn, runner=source), {'status': 'ok', 'sessions': 3})
        self.assertEqual(source.usage_calls, ['older', 'latest', 'new'])
        self.assertEqual([tuple(row) for row in conn.execute("""
            SELECT model, count(*), sum(output_tokens)
            FROM usage_sessions GROUP BY model ORDER BY model
        """)], [('model-a', 3, 50), ('model-b', 1, 60)])
        source.usage_calls.clear()
        self.assertEqual(usage.sync_usage(conn, runner=source), {'status': 'ok', 'sessions': 0})
        self.assertEqual(source.list_calls[-1], ('2026-11-19T10:00:11Z', None))
        self.assertEqual(source.usage_calls, [])

    def test_sync_rejects_cyclic_and_flag_like_pagination_cursors(self):
        conn = self.db()
        for cursors in (('first', 'second', 'first'), ('--pg',)):
            with self.subTest(cursors=cursors):
                pages = [{'sessions': [], 'next_cursor': cursor} for cursor in cursors]
                pages[-1]['sessions'] = [session('unread')]
                remaining = iter([*pages, {'sessions': []}])

                def runner(argv, **kwargs):
                    self.assertEqual(argv[2], 'list')
                    return json.dumps(next(remaining))

                self.assertEqual(usage.sync_usage(conn, runner=runner), {'status': 'error', 'error': 'schema'})
                self.assertEqual(next(remaining), {'sessions': []})

    def test_groups_by_agent_and_model_and_calculates_cache_hit_and_median(self):
        rows = [
            session('multi'),
            session('codex-two', ended='2026-11-19T10:00:20Z'),
            session('claude-one', 'claude', ended=''),
            session('agy-one', 'antigravity-cli'),
            session('old', started='2026-10-01T00:00:00Z', ended='2026-10-01T00:01:00Z'),
        ]
        source = Agentsview(rows, {
            'multi': report('multi', tokens('model-a', 10, 20, 30, 40),
                            tokens('model-a', 5, 10, 15, 20), tokens('model-b', 8, 50)),
            'codex-two': report('codex-two', tokens('model-a', 30, 180, 5)),
            'claude-one': report('claude-one', tokens('model-a', 0, 10)),
            'agy-one': report('agy-one', tokens('Example Model (High)', 1, 20)),
            'old': report('old', tokens('model-a', 1000, 1000)),
        })
        conn = self.db()
        self.assertEqual(usage.sync_usage(conn, runner=source)['status'], 'ok')
        now = '2026-11-20T00:00:00Z'
        self.assertEqual(usage.usage_summary(conn, now=now), [
            dict(agent='antigravity', model='Example Model (High)', sessions=1, input_tokens=1,
                 output_tokens=20, cache_read_tokens=0, cache_write_tokens=0,
                 cache_hit_ratio=0.0, median_tokens_per_second=2.0),
            dict(agent='claude', model='model-a', sessions=1, input_tokens=0,
                 output_tokens=10, cache_read_tokens=0, cache_write_tokens=0,
                 cache_hit_ratio=None, median_tokens_per_second=None),
            dict(agent='codex', model='model-a', sessions=2, input_tokens=45,
                 output_tokens=210, cache_read_tokens=50, cache_write_tokens=60,
                 cache_hit_ratio=50 / 95, median_tokens_per_second=6.0),
            dict(agent='codex', model='model-b', sessions=1, input_tokens=8,
                 output_tokens=50, cache_read_tokens=0, cache_write_tokens=0,
                 cache_hit_ratio=0.0, median_tokens_per_second=5.0),
        ])
        filtered = usage.usage_summary(conn, days=1, agent='codex', model='model-b', now=now)
        self.assertEqual([(row['agent'], row['model']) for row in filtered], [('codex', 'model-b')])
        self.assertEqual(usage.usage_summary(conn, days=60, agent='codex', model='model-a',
                                             now=now)[0]['sessions'], 3)

    def test_partial_sync_error_preserves_cached_rows_and_cursor(self):
        first = session('first')
        source = Agentsview([first], {'first': report('first', tokens('model-a', 10, 20))})
        conn = self.db()
        self.assertEqual(usage.sync_usage(conn, runner=source)['status'], 'ok')
        before = tuple(conn.execute('SELECT * FROM usage_cursor').fetchone())
        second = session('second', ended='2026-11-19T10:00:11Z')
        first['transcript_revision'] = 'r2'
        source.sessions.append(second)
        source.reports.update(first='invalid JSON with private text',
                              second=report('second', tokens('model-a', 5, 10)))
        self.assertEqual(usage.sync_usage(conn, runner=source),
                         {'status': 'error', 'error': 'bad_json'})
        self.assertEqual(tuple(conn.execute('SELECT * FROM usage_cursor').fetchone()), before)
        self.assertEqual([row['output_tokens'] for row in conn.execute('SELECT * FROM usage_sessions')], [20])

    def test_deepseek_harness_uses_canonical_agent_name(self):
        conn = self.db()
        source = Agentsview([session('deepseek', 'deepseek-harness')], {
            'deepseek': report('deepseek', tokens('deepseek-model', 10, 20)),
        })
        self.assertEqual(usage.sync_usage(conn, runner=source), {'status': 'ok', 'sessions': 1})
        rows = usage.usage_summary(conn, agent='dsh', now='2026-11-20T00:00:00Z')
        self.assertEqual([(row['agent'], row['model']) for row in rows], [('dsh', 'deepseek-model')])

    def test_missing_binary_returns_unavailable_and_keeps_cached_cli_readable(self):
        conn = self.db()
        with patch.dict(os.environ, {'PATH': ''}):
            self.assertEqual(usage.sync_usage(conn),
                             {'status': 'unavailable', 'error': 'not_installed'})
            code, output, error = self.invoke('--sync', '--json')
        self.assertEqual((code, error), (2, ''))
        self.assertEqual(json.loads(output),
                         {'rows': [], 'sync': {'status': 'unavailable', 'error': 'not_installed'}})

    def test_no_telemetry_exit_is_distinct_from_cli_failure(self):
        conn = self.db()
        archive = self.path.parent / 'bin'
        archive.mkdir()
        executable = archive / 'agentsview'
        executable.write_text(
            f'#!{sys.executable}\n'
            'import sys\n'
            'if sys.argv[2] == "list":\n'
            f'    print({json.dumps(dict(sessions=[session("empty", "cursor")]))!r})\n'
            'else:\n'
            f'    print({json.dumps(report("empty"))!r})\n'
            '    raise SystemExit(3)\n', encoding='utf-8'
        )
        executable.chmod(0o700)
        launcher = python_cli(executable, directory=archive)
        with patch.dict(os.environ, {'PATH': str(archive)}):
            if os.name == 'nt':
                result = usage.sync_usage(conn, runner=lambda argv, **options:
                                          run_command([launcher, *argv[1:]], **options))
            else:
                result = usage.sync_usage(conn)
        self.assertEqual(result, {'status': 'ok', 'sessions': 1})
        stored = conn.execute('SELECT model, output_tokens, tokens_per_second FROM usage_sessions').fetchone()
        self.assertEqual(tuple(stored), ('unknown', 0, None))

    def test_archive_can_report_output_without_a_model_breakdown(self):
        conn = self.db()
        source = Agentsview([session('archive-zero', 'claude'), session('archive-output', 'claude')], {
            'archive-zero': dict(report('archive-zero'), has_token_data=True),
            'archive-output': dict(report('archive-output'), has_token_data=True, total_output_tokens=10),
        })
        self.assertEqual(usage.sync_usage(conn, runner=source), {'status': 'ok', 'sessions': 2})
        rows = conn.execute("""
            SELECT model, output_tokens, tokens_per_second FROM usage_sessions ORDER BY output_tokens
        """)
        self.assertEqual(list(map(tuple, rows)), [('unknown', 0, 0.0), ('unknown', 10, 1.0)])

    def test_raw_metadata_is_never_persisted(self):
        identifier = '/synthetic/transcript.jsonl'
        email = 'sample@example.com'
        message = 'Example private prompt text'
        row = session(identifier, revision=email)
        row.update(first_message=message, display_name=message, cwd=identifier, project=identifier)
        detail = report(identifier, dict(tokens(email, 10, 20), label=message),
                        tokens(identifier, 5, 10))
        detail.update(project=identifier, raw=message)
        conn = self.db()
        self.assertEqual(usage.sync_usage(conn, runner=Agentsview([row], {identifier: detail}))['status'], 'ok')
        dump = '\n'.join(conn.iterdump())
        for private in (identifier, email, message):
            self.assertNotIn(private, dump)
        saved = conn.execute('SELECT session_id, model, source, output_tokens FROM usage_sessions').fetchone()
        self.assertRegex(saved[0], r'^[0-9a-f]{64}$')
        self.assertEqual(tuple(saved)[1:], ('unknown', 'agentsview', 30))

    def test_cli_cached_usage_leaves_missing_database_absent(self):
        code, output, error = self.invoke('--json')
        self.assertEqual((code, error, json.loads(output)), (0, '', {'rows': []}))
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())

    def test_cli_validates_days_before_accessing_cached_database(self):
        with patch('opena2a.cli_quota.db_path', side_effect=AssertionError('database accessed')):
            for days in ('0', '10000000000'):
                with self.subTest(days=days):
                    code, output, error = self.invoke('--days', days, '--json')
                    self.assertEqual((code, output), (2, ''))
                    self.assertIn('days', error)

    def test_cli_reads_migrated_database_with_readonly_permissions(self):
        row = session('one', started=format_utc(utc_now() - timedelta(seconds=10)), ended=format_utc())
        source = Agentsview([row], {'one': report('one', tokens('model-a', 10, 20))})
        with closing(open_db()) as conn:
            self.assertEqual(usage.sync_usage(conn, runner=source), {'status': 'ok', 'sessions': 1})
            conn.execute('PRAGMA journal_mode = DELETE')
        self.path.chmod(0o400)
        code, output, error = self.invoke('--json')
        self.assertEqual((code, error), (0, ''))
        self.assertEqual([(row['model'], row['output_tokens']) for row in json.loads(output)['rows']],
                         [('model-a', 20)])
        with closing(open_db_readonly(self.path)) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'delete')

    def test_cli_reads_pre_migration_database_with_readonly_permissions(self):
        self.create_previous_database()
        self.path.chmod(0o400)
        code, output, error = self.invoke('--json')
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(json.loads(output), {'rows': []})
        with closing(open_db_readonly(self.path)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 15)

    def test_cli_sync_and_cached_views_with_filters(self):
        row = session('one', started=format_utc(utc_now() - timedelta(seconds=10)), ended=format_utc())
        source = Agentsview([row], {'one': report('one', tokens('model-a', 10, 20, 30, 40))})
        with patch('opena2a.cli_quota.run_command', side_effect=source):
            code, output, error = self.invoke('--sync', '--json')
        self.assertEqual((code, error), (0, ''))
        payload = json.loads(output)
        self.assertEqual(payload['sync'], {'status': 'ok', 'sessions': 1})
        self.assertEqual(payload['rows'][0]['cache_hit_ratio'], .75)
        self.assertEqual(payload['rows'][0]['cache_write_tokens'], 40)
        with patch('opena2a.cli_quota.run_command', side_effect=AssertionError('unexpected agentsview call')):
            code, output, error = self.invoke('--days', '7', '--agent', 'codex', '--model', 'model-a')
            self.assertEqual((code, error), (0, ''))
            self.assertEqual([line.split() for line in output.splitlines()], [
                ['AGENT', 'MODEL', 'SESSIONS', 'INPUT', 'OUTPUT', 'CACHE_READ', 'CACHE_HIT', 'TOK/S'],
                ['codex', 'model-a', '1', '10', '20', '30', '75.0%', '2.0'],
            ])
            code, output, error = self.invoke('--agent', 'claude', '--json')
            self.assertEqual((code, error, json.loads(output)), (0, '', {'rows': []}))
