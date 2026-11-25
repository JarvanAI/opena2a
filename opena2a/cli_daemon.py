"""Foreground and local health entry points for the OpenA2A daemon."""

import argparse
from contextlib import closing
import json
import signal
import sqlite3
import sys
from threading import Event

from .daemon.delivery import HumanChannel, ack_delivery
from .daemon.service import DaemonError, LockBusy, health, load_daemon_config, load_daemon_rules, serve
from .paths import data_dir, db_path
from .quota.accounts import AccountError, load_accounts
from .quota.forecast import load_quota_rules
from .store import StoreError, open_db
from .timeutil import format_utc


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise DaemonError('invalid_arguments')


def main(argv=None) -> int:
    parser = _Parser(prog='opena2a daemon', description='Monitor quota and Orca runtime alerts in the foreground.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--once', action='store_true', help='run one observation and collection cycle')
    mode.add_argument('--health', action='store_true', help='read local health without collecting')
    mode.add_argument('--summary', action='store_true', help='read the latest local Human summary')
    mode.add_argument('--ack', metavar='RECEIPT_ID', help='acknowledge one alert receipt')
    parser.add_argument('--dry-run', action='store_true', help='simulate delivery during a one-cycle run')
    parser.add_argument('--json', action='store_true', help='format health as JSON')
    parser.add_argument('--config', help='private daemon configuration TOML')
    try:
        args = parser.parse_args(argv)
        if (args.dry_run and not args.once or args.json and not (args.health or args.summary)
                or args.config and (args.ack or args.health)):
            raise DaemonError('invalid_arguments')
        rules = load_daemon_rules()
        if args.health:
            code, payload = health(data_dir(), max_age_minutes=rules.health_minutes)
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload['status'], payload.get('last_iteration_at', ''))
                for item in payload.get('degraded', ()):
                    print(item)
                for source, evidence in payload.get('sources', {}).items():
                    print(source, evidence['status'], evidence['at'])
            return code
        if args.summary:
            channel_mode = load_daemon_config(args.config).human_channel if args.config is not None else None
            summary = HumanChannel(data_dir(), mode=channel_mode or 'file').latest_summary()
            if summary is None:
                print('summary_unavailable')
                return 1
            if args.json:
                print(json.dumps(summary))
            else:
                print(summary['day'], f'{summary["automatic_completed"]} completed',
                      f'{summary["ongoing_failures"]} ongoing failures', f'{summary["human_required"]} Human decisions')
            return 0
        if args.ack:
            if not db_path().is_file():
                print('unknown_receipt')
                return 1
            with closing(open_db()) as conn:
                result = ack_delivery(conn, args.ack, now=format_utc())
            print(result.status)
            return 0 if result.status == 'acknowledged' else 1

        config = load_daemon_config(args.config)
        initial_codes = ()
        try:
            accounts = load_accounts()
        except AccountError as error:
            accounts = []
            initial_codes = ('accounts_missing' if error.code == 'missing' else 'accounts_invalid',)
        stop = Event()
        sigterm = getattr(signal, 'SIGTERM', None)
        if sigterm is not None:
            old = signal.signal(sigterm, lambda *_: stop.set())
        try:
            result = serve(root=data_dir(), config=config, rules=rules, quota_rules=load_quota_rules(),
                           accounts=accounts, stop=stop, once=args.once, dry_run=args.dry_run,
                           initial_codes=initial_codes)
        finally:
            if sigterm is not None:
                signal.signal(sigterm, old)
        if result is not None:
            print(json.dumps(result))
        return 0
    except KeyboardInterrupt:
        return 130
    except LockBusy:
        print('daemon_already_running', file=sys.stderr)
    except DaemonError as error:
        print(str(error), file=sys.stderr)
    except (OSError, sqlite3.Error, StoreError, ValueError, TypeError, KeyError):
        print('daemon_io_error', file=sys.stderr)
    return 2
