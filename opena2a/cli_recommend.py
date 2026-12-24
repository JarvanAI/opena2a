"""One-shot recommendations and explicit dispatch reports."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import asdict, replace
from datetime import date, datetime
import json
from pathlib import Path
import shlex
import sqlite3
import sys

from .catalog.build import MappingError, build_catalog, load_mapping
from .catalog.labels import LabelError, load_labels
from .catalog.tiers import load_tier_rules
from .daemon.service import collect_scheduled, health
from .paths import config_dir, data_dir
from .quota.accounts import AccountError, load_accounts
from .quota.collect import SOURCES, collect_quota, latest_quota
from .quota.forecast import load_quota_rules
from .quota.refresh import request_refresh
from .router.recommend import RouteRequest, recommend
from .router.records import (
    FINISH_STATUSES, HUMAN_RATINGS, Deviation, DispatchLink, ReportError, parse_usage, record_finish, record_start,
    report_needs_windows, save_decision,
)
from .router.rules import (
    DIFFICULTIES, ROLES, RouteRulesError, effective_rules_path, load_route_rules,
)
from .store import StoreError, open_db
from .timeutil import format_utc

DATA_DIR = Path(__file__).resolve().parent / 'data'


class FixedErrorParser(argparse.ArgumentParser):
    def error(self, message):
        raise RouteRulesError('invalid_arguments')


def _clock() -> tuple[str, date]:
    local = datetime.now().astimezone()
    return format_utc(local), local.date()


def build_routing_catalog(conn, today):
    labels = load_labels([DATA_DIR / 'labels.toml', config_dir() / 'labels.toml'])
    mapping = load_mapping([DATA_DIR / 'aa-map.toml', config_dir() / 'aa-map.toml'])
    tiers = load_tier_rules(DATA_DIR / 'rules' / 'tiers.toml')
    return build_catalog(
        conn, labels=labels, mapping=mapping, rules=tiers, today=today, record_label_history=False,
    )


def print_route_error(error: Exception) -> int:
    if isinstance(error, AccountError) and error.code == 'invalid_paused_until':
        print(error.cli_message(), file=sys.stderr)
        return 2
    for error_type, prefix in ((AccountError, 'accounts_'), (LabelError, 'labels_'), (MappingError, 'mapping_'),
                               (StoreError, 'store_'), (RouteRulesError, ''), (ReportError, '')):
        if isinstance(error, error_type):
            print(prefix + error.code, file=sys.stderr)
            return 2
    code = 'route_io_error' if isinstance(error, (sqlite3.Error, OSError)) else 'route_configuration_invalid'
    print(code, file=sys.stderr)
    return 2


def _print_candidate(candidate: dict, label: str, indent: str = '') -> None:
    effort = f"/{candidate['effort']}" if candidate['effort'] else ''
    quota = candidate['quota']
    tasks = quota['tasks_remaining']
    capacity = f'{tasks:.1f}' if tasks is not None else 'unknown'
    print(f"{indent}{label} {candidate['candidate_id']} {candidate['agent']} {candidate['account']} "
          f"{candidate['model']}{effort} [{quota['pool']}, {candidate['posture']}, {capacity} tasks, "
          f"{quota['open_outcome_count']} open outcomes]")
    if quota.get('active_reservations'):
        print(f"{indent}  {quota['active_reservations']} active reservations, {quota['reserved_points']:g} points reserved")
    telemetry = candidate.get('telemetry')
    if telemetry:
        print(f"{indent}  Shadow rank {telemetry['shadow_rank']}, "
              f"{telemetry['completed']}/{telemetry['total']} completed, "
              f"{telemetry['tok_per_sec']} tok/s, TTFT {telemetry['ttft_s']} s, "
              f"cache hit rate {telemetry['cache_hit_rate']}")
        if telemetry['advisory_flags']:
            print(f"{indent}    {', '.join(telemetry['advisory_flags'])}")
    for window in quota['windows']:
        observed = window['observed_at'] or '—'
        source = window['source'] or '—'
        print(f"{indent}  {window['period']} {window['status']} {source} @ {observed} "
              f"({window['sample_count']} samples, forecast {window['forecast']['status']})")
        if window['unused_tasks_at_reset'] is not None:
            print(f"{indent}    about {window['unused_tasks_at_reset']:.1f} tasks unused at reset "
                  "(shared pool estimate, workload varies)")
    for entry in candidate['reasons']:
        print(f"{indent}  {entry['rule']} {entry['fact']}")
    for step in candidate['launch']['steps']:
        if candidate['launch']['method'] == 'agyw' and '--command' in step:
            index = step.index('--command')
            print(f'{indent}  {shlex.join(step[:index] + step[index + 2:])} \\')
            # The command contains validated model tokens and an account placeholder.
            print(f'{indent}    --command {json.dumps(step[index + 1])}')
        else:
            print(f'{indent}  {shlex.join(step)}')
    if not candidate['launch']['steps']:
        print(f"{indent}  {candidate['launch']['method']}")
    if candidate.get('warm_target'):
        print(f"{indent}  Warm terminal {candidate['warm_target']}")
    if quota['fast_hint']:
        print(f"{indent}  Consider {quota['fast_hint']} with the confirmed executor.")
    if candidate['worker']:
        _print_candidate(candidate['worker'], 'Paired worker', indent + '  ')


def _print_recommendation(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, allow_nan=False, ensure_ascii=False))
        return
    header = [payload['route_id'], payload['role'], payload['task_kind']]
    if payload.get('difficulty') and payload['difficulty'] != 'standard':
        header.append(f"difficulty={payload['difficulty']}")
    if payload.get('domain'):
        header.append(f"domain={payload['domain']}")
    if payload.get('pin_model'):
        header.append(f"pin={payload['pin_model']}")
    if payload.get('exclude_vendors'):
        header.append('exclude=' + ','.join(payload['exclude_vendors']))
    print(' '.join(header))
    if payload['primary'] is None:
        print('No eligible candidate')
    else:
        _print_candidate(payload['primary'], 'Primary')
    for candidate in payload['fallbacks']:
        _print_candidate(candidate, 'Fallback')
    for row in payload['excluded']:
        keys = ' '.join(row[key] for key in ('agent', 'account', 'model', 'effort') if row[key])
        until = f" until {row['paused_until']}" if 'paused_until' in row else ''
        print(f"Excluded {keys} [{row['rule']}, {row['fact']}{until}]")
    for warning in payload['warnings']:
        print(f'Warning {warning}')


def brief_lines(choice, version):
    lines = [f'route {choice.route_id} strategy v{version} facts {choice.facts_as_of or "unknown"}']
    if choice.primary is None:
        return [*lines, 'No eligible candidate', 'Launch unavailable']
    for candidate in (choice.primary, *choice.fallbacks[:1]):
        status = candidate.posture
        if any(window.prediction.status == 'exhausts_before_reset' for window in candidate.quota.windows):
            status = 'prepare fallback'
        lines.append(f'{candidate.candidate_id} {candidate.agent} {candidate.model} {candidate.effort or "-"} '
                     f'@{candidate.account} {status}')
    launch = choice.primary.launch.to_payload()
    descriptions = {'existing_rootorc': 'Continue in existing rootorc', 'launch_unverified': 'Launch unavailable'}
    lines.append(' && '.join(map(shlex.join, launch['steps'])) or descriptions[launch['method']])
    return lines


def _read_choice(conn, request, rules, accounts, quota_rules, now, today, *, brief):
    eval_override = request.pin_model is not None or bool(request.exclude_vendors)
    with conn:
        conn.execute('BEGIN IMMEDIATE' if brief and not eval_override else 'BEGIN')
        catalog = build_routing_catalog(conn, today)
        choice = recommend(conn, request, accounts=accounts, rules=rules, quota_rules=quota_rules,
                           catalog=catalog, now=now, today=today, include_reservations=True)
        version = None
        if brief and not eval_override:
            from .strategy_version import effective_version

            version = effective_version(conn, rules=rules, accounts=accounts, quota_rules=quota_rules,
                                        catalog=catalog, now=now, today=today)
    return choice, version


def choose(conn, request, rules, accounts, quota_rules, now, today, *, brief):
    choice, version = _read_choice(conn, request, rules, accounts, quota_rules, now, today, brief=brief)
    primary = choice.primary
    if primary:
        risky = {window.row.source for window in primary.quota.windows if window.row and (
            window.prediction.status == 'exhausts_before_reset' or (
                window.row.used_percent is not None and window.row.used_percent >= 90
                and (window.row.resets_at is None or window.row.resets_at > now)
            )
        )}
        if risky:
            request_refresh(conn, 'recommend', primary.account, primary.agent, now, sources=risky)
            root = data_dir()
            if health(root, now=now)[0] != 0:
                try:
                    collected = collect_scheduled(conn, root=root, collector=collect_quota, now=now,
                                                  quota_rules=quota_rules, pending_only=True, accounts=accounts)
                except (OSError, sqlite3.Error, ValueError):
                    collected = None
                if collected is not None:
                    now, today = _clock()
                    choice, version = _read_choice(conn, request, rules, accounts, quota_rules, now, today, brief=brief)
    save_decision(conn, choice, now, rules.version)
    return choice, version


def recommend_main(argv: list[str] | None = None) -> int:
    try:
        rules = load_route_rules()
        descriptions = '\n'.join(f'  {task}  {text}' for task, text in rules.task_descriptions.items())
        parser = FixedErrorParser(
            prog='opena2a recommend', description='Rank cached local routing choices.',
            epilog=f'Task kinds\n{descriptions}' if descriptions else None,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        parser.add_argument('--role', choices=ROLES, required=True)
        parser.add_argument('--task', required=True, help='Action kind (implement, design, review, investigation; legacy aliases frontier/research/3d supported).')
        parser.add_argument('--difficulty', choices=DIFFICULTIES, default=None, help='Task difficulty: standard (default) or hard.')
        parser.add_argument('--domain', default=None,
                            help='Optional domain overlay configured in the active strategy (e.g. security, 3d, biomed, pretraining).')
        parser.add_argument('--specialty', help='Legacy alias for --domain (e.g. security).')
        parser.add_argument('--strategy', default=None, help='Optional saved local strategy profile name.')
        parser.add_argument('--pin-model', default=None, help='Require agent/model or agent/model/effort.')
        parser.add_argument('--exclude-vendor', action='append', default=None,
                            help='Drop a harness or model family. Repeatable.')
        parser.add_argument('--worktree', default='current', help='Target workspace path for warm lookup.')
        parser.add_argument('--reuse-warm', action='store_true', help='Look for an idle terminal in full output.')
        output = parser.add_mutually_exclusive_group()
        output.add_argument('--brief', action='store_true', help='Show the shortlist and launch command (default).')
        output.add_argument('--explain', action='store_true', help='Show full reasons and evidence.')
        output.add_argument('--json', action='store_true')
        args = parser.parse_args(argv)
        if args.strategy is not None:
            rules = load_route_rules(effective_rules_path(args.strategy))
        if args.domain is not None and args.specialty is not None and args.domain != args.specialty:
            parser.error('domain and specialty conflict')
        accounts = load_accounts()
        quota_rules = load_quota_rules()
        now, today = _clock()
        with closing(open_db()) as conn:
            choice, version = choose(
                conn, RouteRequest(
                    args.role, args.task, args.specialty, difficulty=args.difficulty, domain=args.domain,
                    pin_model=args.pin_model, exclude_vendors=tuple(args.exclude_vendor or ()),
                ),
                rules, accounts, quota_rules, now, today, brief=not (args.json or args.explain),
            )
        if version is None:
            payload = choice.to_payload()
            if args.reuse_warm and choice.primary is not None:
                from .router.warm import find_warm_terminal

                account = next(item for item in accounts if item.id == choice.primary.account)
                worktree = args.worktree if args.worktree in ('current', 'active') else Path(args.worktree)
                target, reason = find_warm_terminal(choice.primary, worktree_path=worktree, account=account)
                payload['primary']['warm_target'] = target
                if reason:
                    payload['warnings'].append(reason)
            _print_recommendation(payload, args.json)
        else:
            print('\n'.join(brief_lines(choice, version)))
        return 0
    except (AccountError, LabelError, MappingError, StoreError, sqlite3.Error, OSError, ValueError, KeyError,
            TypeError, OverflowError) as error:
        return print_route_error(error)


def _report_windows(conn, accounts, rules, now, *, cached):
    statuses, refreshed = {}, set()
    if not cached:
        try:
            result = collect_scheduled(conn, root=data_dir(), collector=collect_quota, now=now,
                                       accounts=accounts, quota_rules=rules)
            if result is not None:
                statuses = result.statuses
                refreshed = result.reading_keys
        except Exception:
            # A failed refresh must not prevent reporting with the cache.
            statuses = dict.fromkeys(SOURCES, 'failed')
        if statuses:
            now, _ = _clock()
    windows = latest_quota(conn, accounts, now, rules)
    for index, window in enumerate(windows):
        if window.source in statuses:
            identity = (window.source, window.account, window.pool, window.period,
                        window.observed_at, window.resets_at, window.used_percent)
            if statuses[window.source] != 'ok' or identity not in refreshed:
                windows[index] = replace(window, flags=(*window.flags, 'refresh_failed'))
    warnings = ('refresh_failed',) if any(status != 'ok' for status in statuses.values()) else ()
    return now, windows, warnings


def _load_usage(path) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding='utf-8'))
    except json.JSONDecodeError:
        raise ReportError('usage_invalid') from None
    return parse_usage(payload)


def report_main(argv: list[str] | None = None) -> int:
    parser = FixedErrorParser(prog='opena2a report', description='Record quota readings around a confirmed dispatch.')
    parser.add_argument('--route-id')
    parser.add_argument('--candidate-id')
    parser.add_argument('--dispatch-id')
    parser.add_argument('--run')
    parser.add_argument('--agent')
    parser.add_argument('--model')
    parser.add_argument('--effort')
    parser.add_argument('--reason')
    parser.add_argument('--phase', required=True, choices=('start', 'finish'))
    parser.add_argument('--status', choices=FINISH_STATUSES)
    parser.add_argument('--human-rating', choices=HUMAN_RATINGS)
    parser.add_argument('--cached', action='store_true', help='Use existing quota readings without collecting.')
    parser.add_argument('--usage-json', help='Upsert dispatch usage from a JSON file.')
    parser.add_argument('--json', action='store_true')
    try:
        args = parser.parse_args(argv)
        if (args.phase == 'finish') != (args.status is not None):
            parser.error('status is required for finish only')
        if args.phase == 'start' and args.human_rating is not None:
            parser.error('human rating is allowed for finish only')
        fields = (args.agent, args.model, args.effort, args.reason)
        deviation = None
        if any(field is not None for field in fields):
            if args.phase != 'start' or not all(fields) or not args.dispatch_id or args.candidate_id not in (None, 'deviation'):
                parser.error('deviation requires all fields and a dispatch ID at start')
            deviation = Deviation(*fields)
            args.candidate_id = 'deviation'
        if args.run is not None and (not args.dispatch_id or args.phase != 'start'):
            parser.error('run requires a dispatch ID at start')
        link = DispatchLink(args.dispatch_id, args.run, deviation) if args.dispatch_id else None
        usage = _load_usage(args.usage_json) if args.usage_json is not None else None
        if usage is not None and not args.dispatch_id:
            parser.error('usage requires a dispatch ID')
        now, _ = _clock()
        with closing(open_db()) as conn:
            if args.phase == 'finish' and link is not None:
                row = conn.execute('SELECT route_id, candidate_id FROM dispatch_links WHERE dispatch_id = ?',
                                   (link.dispatch_id,)).fetchone()
                if row is None:
                    raise ReportError('dispatch_unknown')
                if args.route_id not in (None, row['route_id']) or args.candidate_id not in (None, row['candidate_id']):
                    raise ReportError('dispatch_link_conflict')
                args.route_id, args.candidate_id = row
            if not args.route_id or not args.candidate_id:
                parser.error('route and candidate required')
            windows, warnings = [], ()
            if report_needs_windows(
                conn, args.route_id, args.candidate_id, args.phase, now, args.status, args.human_rating, deviation,
            ):
                now, windows, warnings = _report_windows(
                    conn, load_accounts(), load_quota_rules(), now, cached=args.cached,
                )
            if args.phase == 'start':
                receipt = record_start(conn, args.route_id, args.candidate_id, now, windows, link=link, usage=usage)
            else:
                receipt = record_finish(
                    conn, args.route_id, args.candidate_id, now, windows, args.status, args.human_rating,
                    usage=usage, dispatch_id=args.dispatch_id if usage is not None else None,
                )
        output = asdict(receipt)
        output['warnings'] = list(dict.fromkeys((*receipt.warnings, *warnings)))
        if args.json:
            print(json.dumps(output))
        else:
            print(f'{receipt.route_id} {receipt.candidate_id} {receipt.phase} {receipt.status}')
        return 0
    except (AccountError, StoreError, sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
