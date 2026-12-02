"""Reconcile Orca dispatch identities with local decision and outcome records."""

from collections import Counter
from contextlib import closing
import json
import os
import sqlite3
import sys

from ..daemon.orca import RegistryConfig, RuntimeReader, _object, _stamp, iter_worker_streams
from ..runner import CommandError, run_command
from ..store import StoreError, open_db
from ..timeutil import format_utc
from .launch import valid_handle
from .records import ReportError

CATEGORIES = ('primary', 'fallback', 'deviation', 'unrecorded')
_EARLY_STOP_STREAK = 5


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
    details, seen, counts = [], set(), Counter(dict.fromkeys(CATEGORIES, 0))
    for pages in iter_worker_streams(reader, run=run, fleet=True):
        older_streak = 0
        for page in pages:
            stop_stream = False
            for worker in page:
                dispatch, worker_run, task = (worker.get(key) for key in ('dispatchId', 'runId', 'taskId'))
                if (not valid_handle(dispatch, 'ctx_') or not valid_handle(worker_run, 'run_') or dispatch in seen
                        or (run is not None and run != worker_run)):
                    raise CommandError('orca_worker_incomplete')
                seen.add(dispatch)
                stamp = _stamp(worker.get('dispatchedAt'))
                if since is not None and not stamp:
                    resource = worker.get('resource')
                    if isinstance(resource, dict):
                        released = _stamp(resource.get('releaseRequestedAt') or resource.get('releaseCompletedAt'))
                        if released is not None and released < since:
                            older_streak += 1
                            if older_streak >= _EARLY_STOP_STREAK:
                                stop_stream = True
                                break
                            continue
                link = conn.execute('''
                    SELECT link.*, outcome.candidate_id AS outcome_candidate, decision.payload
                    FROM dispatch_links AS link JOIN outcomes AS outcome USING (route_id, target_role)
                    JOIN decisions AS decision ON decision.route_id = link.route_id WHERE link.dispatch_id = ?
                ''', (dispatch,)).fetchone()
                provider = _object((worker.get('projection') or {}).get('provider') or {})
                effort = None
                created_at = None
                if ((since is not None or until is not None) and not stamp
                        or link is not None and (not provider.get('id') or not provider.get('model'))):
                    detail = reader.query('orchestration', 'worker-show', '--dispatch', dispatch, '--full')
                    exact = _object(detail.get('dispatch'))
                    if (exact.get('id'), exact.get('runId'), exact.get('taskId')) != (dispatch, worker_run, task):
                        raise CommandError('orca_dispatch_changed')
                    created_at = _stamp(exact.get('createdAt'))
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
                    if since is not None and stamp < since:
                        if created_at is not None and created_at < since:
                            older_streak += 1
                            if older_streak >= _EARLY_STOP_STREAK:
                                stop_stream = True
                                break
                        else:
                            older_streak = 0
                        continue
                    older_streak = 0
                    if until is not None and stamp >= until:
                        continue
                category = _classify(link, worker_run, provider, effort)
                counts[category] += 1
                row = {'dispatch_id': dispatch, 'category': category}
                if category != 'unrecorded':
                    row.update(route_id=link['route_id'], candidate_id=link['candidate_id'])
                details.append(row)
            if stop_stream:
                break
    # Surface missing records first while preserving the order Orca returned within each group.
    details.sort(key=lambda row: row['category'] != 'unrecorded')
    result = {'run': run, 'since': since, 'complete': True, 'counts': dict(counts), 'details': details[:10]}
    if until is not None:
        result['until'] = until
    return result


def save_audit(conn, result, at):
    scope = json.dumps([result['run'], result['since']])
    with conn:
        conn.execute('REPLACE INTO dispatch_audits VALUES (?, ?, ?)', (scope, at, json.dumps(result)))


def latest_audit(conn):
    # Read-only clients can run before the daemon has applied the latest schema migration.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dispatch_audits'").fetchone():
        return None
    # Prefer the latest fleet-wide audit so ad-hoc single-run inspections do not hijack global compliance.
    row = conn.execute(
        "SELECT payload, captured_at FROM dispatch_audits WHERE scope LIKE '[null,%' ORDER BY captured_at DESC, rowid DESC LIMIT 1"
    ).fetchone() or conn.execute(
        'SELECT payload, captured_at FROM dispatch_audits ORDER BY captured_at DESC, rowid DESC LIMIT 1'
    ).fetchone()
    return dict(json.loads(row['payload']), captured_at=row['captured_at']) if row else None


def audit_run(conn, run, since, now, *, until=None):
    if not valid_handle(run, 'run_'):
        raise ReportError('dispatch_run_invalid')
    config = RegistryConfig(None, os.environ.get('ORCA_ENVIRONMENT', 'local'), None, b'')
    result = reconcile(conn, RuntimeReader(config, run_command, b'', budget=90), run=run, since=since, until=until)
    save_audit(conn, result, now)
    return result


def audit_fleet(conn, since, now, *, until=None):
    config = RegistryConfig(None, os.environ.get('ORCA_ENVIRONMENT', 'local'), None, b'')
    result = reconcile(conn, RuntimeReader(config, run_command, b'', budget=90), run=None, since=since, until=until)
    save_audit(conn, result, now)
    return result


def audit_main(argv):
    from ..cli_recommend import FixedErrorParser, _clock, print_route_error

    parser = FixedErrorParser(prog='opena2a dispatch audit', description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--run')
    scope.add_argument('--fleet', action='store_true')
    parser.add_argument('--since')
    parser.add_argument('--until')
    parser.add_argument('--json', action='store_true')
    try:
        args = parser.parse_args(argv)
        since = format_utc(args.since) if args.since else None
        until = format_utc(args.until) if args.until else None
        with closing(open_db()) as conn:
            if args.fleet:
                result = audit_fleet(conn, since, _clock()[0], until=until)
            else:
                result = audit_run(conn, args.run, since, _clock()[0], until=until)
        if args.json:
            print(json.dumps(result))
        else:
            label = result['run'] or 'fleet'
            print(f"dispatch audit {label} " + ' '.join(f'{key}={value}' for key, value in result['counts'].items()))
            for row in result['details']:
                print(' '.join(row.values()))
        return 0
    except CommandError as error:
        print(error.code, file=sys.stderr)
        return 2
    except (StoreError, OSError, ValueError, sqlite3.Error, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
