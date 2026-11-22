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
from .daemon.service import collect_scheduled
from .paths import config_dir, data_dir
from .quota.accounts import AccountError, load_accounts
from .quota.collect import SOURCES, collect_quota, latest_quota, needs_refresh
from .quota.forecast import load_quota_rules
from .router.recommend import RouteRequest, recommend
from .router.records import (
    FINISH_STATUSES, HUMAN_RATINGS, ReportError, record_finish, record_start, report_needs_windows, save_decision,
)
from .router.rules import ROLES, RouteRulesError, load_route_rules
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
    mapping = load_mapping(DATA_DIR / 'aa-map.toml')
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
    if quota['fast_hint']:
        print(f"{indent}  Consider {quota['fast_hint']} with the confirmed executor.")
    if candidate['worker']:
        _print_candidate(candidate['worker'], 'Paired worker', indent + '  ')


def _print_recommendation(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, allow_nan=False, ensure_ascii=False))
        return
    print(f"{payload['route_id']} {payload['role']} {payload['task_kind']}")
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
        parser.add_argument('--task', required=True, help='Configured task kind, such as design, review, or research.')
        parser.add_argument('--specialty')
        parser.add_argument('--json', action='store_true')
        args = parser.parse_args(argv)
        accounts = load_accounts()
        quota_rules = load_quota_rules()
        now, today = _clock()
        with closing(open_db()) as conn:
            with conn:
                conn.execute('BEGIN')
                catalog = build_routing_catalog(conn, today)
                choice = recommend(
                    conn, RouteRequest(args.role, args.task, args.specialty), accounts=accounts, rules=rules,
                    quota_rules=quota_rules, catalog=catalog, now=now, today=today,
                )
            save_decision(conn, choice, now, rules.version)
        _print_recommendation(choice.to_payload(), args.json)
        return 0
    except (AccountError, LabelError, MappingError, StoreError, sqlite3.Error, OSError, ValueError, KeyError,
            TypeError, OverflowError) as error:
        return print_route_error(error)


def _report_windows(conn, accounts, rules, now, *, cached):
    statuses, refreshed = {}, set()
    if not cached:
        try:
            if needs_refresh(conn, now, rules.max_age_minutes):
                result = collect_scheduled(
                    conn, root=data_dir(), collector=collect_quota, now=now, accounts=accounts,
                    schedule_minutes=rules.max_age_minutes, max_age_minutes=rules.max_age_minutes,
                )
                if result is not None:
                    statuses = result.statuses
                    refreshed = result.reading_keys
                else:
                    now, _ = _clock()
        except Exception:
            # A failed refresh must not prevent reporting with the cache.
            statuses = dict.fromkeys(SOURCES, 'failed')
        if statuses:
            now, _ = _clock()
    windows = latest_quota(conn, accounts, now, rules.max_age_minutes)
    for index, window in enumerate(windows):
        if window.source in statuses:
            identity = (window.source, window.account, window.pool, window.period,
                        window.observed_at, window.resets_at, window.used_percent)
            if statuses[window.source] != 'ok' or identity not in refreshed:
                windows[index] = replace(window, flags=(*window.flags, 'refresh_failed'))
    warnings = ('refresh_failed',) if any(status != 'ok' for status in statuses.values()) else ()
    return now, windows, warnings


def report_main(argv: list[str] | None = None) -> int:
    parser = FixedErrorParser(prog='opena2a report', description='Record quota readings around a confirmed dispatch.')
    parser.add_argument('--route-id', required=True)
    parser.add_argument('--candidate-id', required=True)
    parser.add_argument('--phase', required=True, choices=('start', 'finish'))
    parser.add_argument('--status', choices=FINISH_STATUSES)
    parser.add_argument('--human-rating', choices=HUMAN_RATINGS)
    parser.add_argument('--cached', action='store_true', help='Use existing quota readings without collecting.')
    parser.add_argument('--json', action='store_true')
    try:
        args = parser.parse_args(argv)
        if (args.phase == 'finish') != (args.status is not None):
            parser.error('status is required for finish only')
        if args.phase == 'start' and args.human_rating is not None:
            parser.error('human rating is allowed for finish only')
        now, _ = _clock()
        with closing(open_db()) as conn:
            windows, warnings = [], ()
            if report_needs_windows(
                conn, args.route_id, args.candidate_id, args.phase, now, args.status, args.human_rating,
            ):
                now, windows, warnings = _report_windows(
                    conn, load_accounts(), load_quota_rules(), now, cached=args.cached,
                )
            if args.phase == 'start':
                receipt = record_start(conn, args.route_id, args.candidate_id, now, windows)
            else:
                receipt = record_finish(
                    conn, args.route_id, args.candidate_id, now, windows, args.status, args.human_rating,
                )
        output = asdict(receipt)
        output['warnings'] = list(dict.fromkeys((*receipt.warnings, *warnings)))
        if args.json:
            print(json.dumps(output))
        else:
            print(f'{receipt.route_id} {receipt.candidate_id} {receipt.phase} {receipt.status}')
            for warning in output['warnings']:
                print(f'Warning {warning}')
        return 0
    except (AccountError, StoreError, sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        return print_route_error(error)
