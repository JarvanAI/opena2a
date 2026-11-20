"""Inspect runtime alerts and record their verified disposition."""

import argparse
from contextlib import closing
import json
import os
import sqlite3
import sys

from .daemon.events import DISPOSITION_CODES, event_view, valid_event_id, write_disposition
from .daemon.orca import RegistryConfig, _identifier, resolution_recipient
from .daemon.service import _service_secret, load_daemon_config
from .paths import data_dir, db_path
from .runner import CommandError
from .store import StoreError, open_db, open_db_readonly
from .timeutil import format_utc


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('invalid_arguments')


def _resolver_key(conn, event_id):
    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not _identifier(handle):
        return None
    keys = {row['recipient_key'] for row in conn.execute("""
        SELECT recipient_key FROM daemon_deliveries
        WHERE event_id = ? AND stage = 'alert' AND recipient_key NOT LIKE 'human:%'
    """, (event_id,))}
    if not keys:
        return None
    try:
        config = load_daemon_config()
        registry = RegistryConfig(config.directory, config.environment, config.runtime_id,
                                  _service_secret(data_dir(), create=False), config.recipients)
        return resolution_recipient(registry, handle, keys)
    except (CommandError, OSError, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def main(argv=None):
    parser = _Parser(prog='opena2a events', description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    show = sub.add_parser('show')
    show.add_argument('event_id')
    show.add_argument('--json', action='store_true')
    for action, allowed in DISPOSITION_CODES.items():
        command = sub.add_parser(action)
        command.add_argument('event_id')
        command.add_argument('--code', required=True, choices=sorted(allowed))
    try:
        args = parser.parse_args(argv)
        if not valid_event_id(args.event_id) or not db_path().is_file():
            print('unknown_event')
            return 1
        if args.action == 'show':
            with closing(open_db_readonly()) as conn:
                view = event_view(conn, args.event_id)
            if view is None:
                print('unknown_event')
                return 1
            if args.json:
                print(json.dumps(view))
            else:
                for key, value in view.items():
                    print(key, value if value is not None else '-')
            return 0
        with closing(open_db()) as conn:
            resolver = _resolver_key(conn, args.event_id) if args.action == 'resolve' else None
            status = write_disposition(conn, args.event_id, args.action, args.code,
                                       now=format_utc(), resolver_key=resolver)
        print(status)
        return 0 if status in ('resolved', 'escalated') else 1
    except ValueError:
        print('invalid_arguments', file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, StoreError):
        print('events_io_error', file=sys.stderr)
        return 2
