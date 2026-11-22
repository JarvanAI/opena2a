"""Reconcile Orca dispatch identities with local decision and outcome records."""

from collections import Counter
from contextlib import closing
import json
import os
import sqlite3
import sys

from ..daemon.orca import RegistryConfig, RuntimeReader, _object, _paged_workers, _stamp
from ..runner import CommandError, run_command
from ..store import StoreError, open_db
from ..timeutil import format_utc
from .launch import valid_handle
from .records import ReportError

CATEGORIES = ('primary', 'fallback', 'deviation', 'unrecorded')


def _candidate_ids(branch):
    if branch is None:
        return {}
    return {item['candidate_id']: item for item in (branch, branch.get('worker')) if item is not None}


def _classify(link, run, provider, effort):
    if not link or link['candidate_id'] != link['outcome_candidate'] or link['run_id'] not in (None, run):
        return 'unrecorded'
    route = json.loads(link['payload'])
    primary = _candidate_ids(route['primary'])
    fallbacks = {key: value for branch in route['fallbacks'] for key, value in _candidate_ids(branch).items()}
    candidate = primary.get(link['candidate_id']) or fallbacks.get(link['candidate_id'])
    possible_models = {link['model']}
    if candidate:
        possible_models.add(candidate['cli_model_id'])
    if (provider.get('id') and provider['id'] != link['agent']
            or provider.get('model') and provider['model'] not in possible_models
            or effort is not None and link['effort'] is not None and effort != link['effort']):
        return 'unrecorded'
    if link['reason'] and link['candidate_id'] == 'deviation':
        return 'deviation'
    if candidate and all(candidate[key] == link[key] for key in ('agent', 'model', 'effort')):
        return 'primary' if link['candidate_id'] in primary else 'fallback'
    return 'unrecorded'


def reconcile(conn, reader, *, run=None, since=None, until=None):
    reader.fence()
    problems = set()
    workers = _paged_workers(reader, None, problems, run=run, fleet=True)
    if problems:
        raise CommandError('orca_worker_incomplete')
    details, seen, counts = [], set(), Counter(dict.fromkeys(CATEGORIES, 0))
    for worker in workers:
        dispatch, worker_run, task = (worker.get(key) for key in ('dispatchId', 'runId', 'taskId'))
        if (not valid_handle(dispatch, 'ctx_') or not valid_handle(worker_run, 'run_') or dispatch in seen
                or (run is not None and run != worker_run)):
            raise CommandError('orca_worker_incomplete')
        seen.add(dispatch)
        link = conn.execute('''
            SELECT link.*, outcome.candidate_id AS outcome_candidate, decision.payload
            FROM dispatch_links AS link JOIN outcomes AS outcome USING (route_id, target_role)
            JOIN decisions AS decision ON decision.route_id = link.route_id WHERE link.dispatch_id = ?
        ''', (dispatch,)).fetchone()
        stamp = _stamp(worker.get('dispatchedAt'))
        provider = _object((worker.get('projection') or {}).get('provider') or {})
        effort = None
        if ((since is not None or until is not None) and not stamp
                or link is not None and (not provider.get('id') or not provider.get('model'))):
            detail = reader.query('orchestration', 'worker-show', '--dispatch', dispatch, '--full')
            exact = _object(detail.get('dispatch'))
            if (exact.get('id'), exact.get('runId'), exact.get('taskId')) != (dispatch, worker_run, task):
                raise CommandError('orca_dispatch_changed')
            stamp = stamp or _stamp(exact.get('dispatchedAt') or exact.get('createdAt'))
            options = _object((detail.get('worker') or {}).get('startOptions') or {})
            effective = _object((options.get('launch') or {}).get('effective') or {})
            actual = _object((detail.get('projection') or {}).get('provider') or {})
            provider = {**provider, **{key: value for key, value in actual.items() if value}}
            provider['id'] = effective.get('agent') or provider.get('id') or options.get('agent')
            provider['model'] = effective.get('model') or provider.get('model') or options.get('model')
            effort = effective.get('effort') or options.get('effort')
        if since is not None or until is not None:
            if not stamp:
                raise CommandError('orca_worker_incomplete')
            if since is not None and stamp < since or until is not None and stamp >= until:
                continue
        category = _classify(link, worker_run, provider, effort)
        counts[category] += 1
        row = {'dispatch_id': dispatch, 'category': category}
        if category != 'unrecorded':
            row.update(route_id=link['route_id'], candidate_id=link['candidate_id'])
        details.append(row)
    # Surface missing records first while preserving the order Orca returned within each group.
    details.sort(key=lambda row: row['category'] != 'unrecorded')
    return {'run': run, 'since': since, 'complete': True, 'counts': dict(counts), 'details': details[:10]}


def save_audit(conn, result, at):
    scope = json.dumps([result['run'], result['since']])
    with conn:
        conn.execute('REPLACE INTO dispatch_audits VALUES (?, ?, ?)', (scope, at, json.dumps(result)))


def latest_audit(conn):
    # Read-only clients can run before the daemon has applied the latest schema migration.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dispatch_audits'").fetchone():
        return None
    row = conn.execute('SELECT payload, captured_at FROM dispatch_audits ORDER BY captured_at DESC, rowid DESC LIMIT 1').fetchone()
    return dict(json.loads(row['payload']), captured_at=row['captured_at']) if row else None


def audit_run(conn, run, since, now):
    if not valid_handle(run, 'run_'):
        raise ReportError('dispatch_run_invalid')
    config = RegistryConfig(None, os.environ.get('ORCA_ENVIRONMENT', 'local'), None, b'')
    result = reconcile(conn, RuntimeReader(config, run_command, b'', budget=90), run=run, since=since)
    save_audit(conn, result, now)
    return result


def audit_main(argv):
    from ..cli_recommend import FixedErrorParser, _clock, print_route_error

    parser = FixedErrorParser(prog='opena2a dispatch audit', description=__doc__)
    parser.add_argument('--run', required=True)
    parser.add_argument('--since')
    parser.add_argument('--json', action='store_true')
    try:
        args = parser.parse_args(argv)
        with closing(open_db()) as conn:
            result = audit_run(conn, args.run, format_utc(args.since) if args.since else None, _clock()[0])
        if args.json:
            print(json.dumps(result))
        else:
            print(f"dispatch audit {result['run']} " + ' '.join(f'{key}={value}' for key, value in result['counts'].items()))
            for row in result['details']:
                print(' '.join(row.values()))
        return 0
    except CommandError as error:
        print(error.code, file=sys.stderr)
        return 2
    except (StoreError, OSError, ValueError, sqlite3.Error, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
