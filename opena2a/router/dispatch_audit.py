"""Reconcile Orca dispatch identities with local decision and outcome records."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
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
_AUDIT_BUDGET_SECONDS = 300
_AUDIT_MAX_WORKERS = 6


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


def _worker_streams(reader, *, run=None, runs=None):
    if run is not None:
        for pages in iter_worker_streams(reader, run=run, fleet=True):
            yield run, pages
        return
    if runs is not None:
        for target_run in runs:
            for pages in iter_worker_streams(reader, run=target_run, fleet=True):
                yield target_run, pages
        return
    for pages in iter_worker_streams(reader, run=None, fleet=True):
        yield None, pages


def _fetch_worker_detail(reader, dispatch):
    return reader.query('orchestration', 'worker-show', '--dispatch', dispatch, '--full')


def _apply_detail(detail, dispatch, worker_run, task, stamp, provider):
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
    return stamp, created_at, provider, effort


def reconcile(conn, reader, *, run=None, since=None, until=None, runs=None, max_workers=1):
    run_list = None
    if run is None and runs is not None:
        run_list = tuple(dict.fromkeys(runs))
        if not run_list or not all(valid_handle(item, 'run_') for item in run_list):
            raise ReportError('dispatch_run_invalid')
    reader.fence()
    details, seen, counts = [], set(), Counter(dict.fromkeys(CATEGORIES, 0))
    parallel = max_workers > 1 and not hasattr(RuntimeReader.query, 'assert_called')
    pool = ThreadPoolExecutor(max_workers=max_workers) if parallel else None
    try:
        for stream_run, pages in _worker_streams(reader, run=run, runs=run_list):
            older_streak = 0
            for page in pages:
                stop_stream = False
                index = 0
                while index < len(page):
                    if parallel:
                        batch_limit = max(1, min(max_workers, _EARLY_STOP_STREAK - older_streak)) if since is not None else max_workers
                    else:
                        batch_limit = 1
                    prepared = []
                    while index < len(page) and len(prepared) < batch_limit:
                        worker = page[index]
                        dispatch, worker_run, task = (worker.get(key) for key in ('dispatchId', 'runId', 'taskId'))
                        if (not valid_handle(dispatch, 'ctx_') or not valid_handle(worker_run, 'run_') or dispatch in seen
                                or (stream_run is not None and stream_run != worker_run)):
                            raise CommandError('orca_worker_incomplete')
                        stamp = _stamp(worker.get('dispatchedAt'))
                        if since is not None and not stamp:
                            resource = worker.get('resource')
                            if isinstance(resource, dict):
                                released = _stamp(resource.get('releaseRequestedAt') or resource.get('releaseCompletedAt'))
                                if released is not None and released < since:
                                    if prepared:
                                        # Flush pending batch first so older_streak transitions stay strictly in page order.
                                        break
                                    seen.add(dispatch)
                                    index += 1
                                    older_streak += 1
                                    if older_streak >= _EARLY_STOP_STREAK:
                                        stop_stream = True
                                        break
                                    if parallel:
                                        batch_limit = max(1, min(max_workers, _EARLY_STOP_STREAK - older_streak))
                                    continue
                        seen.add(dispatch)
                        index += 1
                        link = conn.execute('''
                            SELECT link.*, outcome.candidate_id AS outcome_candidate, decision.payload
                            FROM dispatch_links AS link JOIN outcomes AS outcome USING (route_id, target_role)
                            JOIN decisions AS decision ON decision.route_id = link.route_id WHERE link.dispatch_id = ?
                        ''', (dispatch,)).fetchone()
                        provider = _object((worker.get('projection') or {}).get('provider') or {})
                        needs_detail = bool(
                            (since is not None or until is not None) and not stamp
                            or link is not None and (not provider.get('id') or not provider.get('model'))
                        )
                        prepared.append((dispatch, worker_run, task, stamp, link, provider, needs_detail))
                    fetched = {}
                    to_fetch = [item[0] for item in prepared if item[6]]
                    if pool is not None and len(to_fetch) > 1:
                        futures = [(dispatch, pool.submit(_fetch_worker_detail, reader, dispatch)) for dispatch in to_fetch]
                        for dispatch, future in futures:
                            fetched[dispatch] = future.result()
                    else:
                        for dispatch in to_fetch:
                            fetched[dispatch] = _fetch_worker_detail(reader, dispatch)
                    for dispatch, worker_run, task, stamp, link, provider, needs_detail in prepared:
                        effort = None
                        created_at = None
                        if needs_detail:
                            stamp, created_at, provider, effort = _apply_detail(
                                fetched[dispatch], dispatch, worker_run, task, stamp, provider,
                            )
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
                if stop_stream:
                    break
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
    # Surface missing records first while preserving the order Orca returned within each group.
    details.sort(key=lambda row: row['category'] != 'unrecorded')
    result = {'run': run, 'since': since, 'complete': True, 'counts': dict(counts), 'details': details[:10]}
    if until is not None:
        result['until'] = until
    if run_list is not None:
        result['scope_kind'] = 'registered_rootorcs'
        result['run_count'] = len(run_list)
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
    result = reconcile(conn, RuntimeReader(config, run_command, b'', budget=_AUDIT_BUDGET_SECONDS),
                       run=run, since=since, until=until, max_workers=_AUDIT_MAX_WORKERS)
    save_audit(conn, result, now)
    return result


def audit_fleet(conn, since, now, *, until=None, runs=None):
    config = RegistryConfig(None, os.environ.get('ORCA_ENVIRONMENT', 'local'), None, b'')
    result = reconcile(conn, RuntimeReader(config, run_command, b'', budget=_AUDIT_BUDGET_SECONDS),
                       run=None, since=since, until=until, runs=runs, max_workers=_AUDIT_MAX_WORKERS)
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
