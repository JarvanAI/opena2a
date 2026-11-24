"""Display the bundled runtime recovery playbooks."""

import argparse
from dataclasses import asdict
import json
import sys

from .ops.playbooks import PlaybookError, load_playbooks, read_body


def main(argv=None):
    parser = argparse.ArgumentParser(prog='opena2a playbook', description=__doc__)
    parser.add_argument('--json', action='store_true', help='Output JSON')
    sub = parser.add_subparsers(dest='command')
    for command in ('list', 'show'):
        entry = sub.add_parser(command)
        entry.add_argument('--json', action='store_true', default=argparse.SUPPRESS)
        if command == 'show':
            entry.add_argument('id')
    args = parser.parse_args(argv)

    try:
        books = load_playbooks()
        if args.command == 'show':
            book = books.get(args.id)
            if book is None:
                raise PlaybookError('playbook_unknown')
            body = read_body(book)
            if args.json:
                print(json.dumps({**asdict(book), 'body': body}, ensure_ascii=False))
            else:
                print(body, end='' if body.endswith('\n') else '\n')
        elif args.json:
            print(json.dumps({'playbooks': [asdict(book) for book in books.values()]}, ensure_ascii=False))
        else:
            for book in books.values():
                ranges = ', '.join(
                    f'{tool} {span["min"]}–{span["max"]}' for tool, span in book.versions.items()
                )
                print('  '.join(filter(None, (book.id, book.title, ranges))))
    except PlaybookError as error:
        print(error, file=sys.stderr)
        return 2
    return 0
