"""Export or import an allowlisted OpenA2A migration bundle."""

import argparse
import json
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(prog='opena2a bundle', description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    export = actions.add_parser('export', help='archive portable settings and strategy decisions')
    export.add_argument('--out', required=True, metavar='PATH', help='output archive (.zip or gzip-compressed tar)')
    export.add_argument('--json', action='store_true', help='print the result as JSON')
    restore = actions.add_parser('import', help='validate or restore an archive')
    restore.add_argument('--from', dest='source', required=True, metavar='PATH', help='input archive')
    mode = restore.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='preview changes without writing files (default)')
    mode.add_argument('--apply', action='store_true', help='write imported files')
    restore.add_argument('--overwrite', action='store_true', help='back up and replace existing portable files')
    restore.add_argument('--json', action='store_true', help='print the result as JSON')
    args = parser.parse_args(argv)

    from .bundle import BundleError, export_bundle, import_bundle

    try:
        if args.action == 'export':
            result = export_bundle(args.out)
        else:
            result = import_bundle(args.source, apply=args.apply, overwrite=args.overwrite)
    except BundleError as error:
        if args.json:
            print(json.dumps(error.as_dict()))
        else:
            print(error.code, file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result))
    elif args.action == 'export':
        print(f'Exported {len(result["manifest"]["files"])} portable files to {result["archive"]}')
    else:
        print(f'OpenA2A bundle import ({result["mode"]})')
        for path in result['would_write']:
            print(f'  {"Wrote" if result["applied"] else "Would write"} {path}')
        for path in result['skipped_existing']:
            print(f'  Kept existing {path}')
        for path in result['backups']:
            print(f'  Backup {path}')
    return 0
