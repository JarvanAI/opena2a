"""CLI subcommands under `opena2a models`."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import urllib.request

from .catalog.aa import AAError, fetch_models, format_utc, save_snapshot
from .catalog.build import MappingError, build_catalog, load_mapping
from .catalog.costbook import PurchasePriceError, effective_cost_report
from .catalog.inventory import AGENTS, collect, latest_inventory, run_command
from .catalog.labels import LabelError, load_labels
from .catalog.tiers import load_tier_rules
from .paths import config_dir, read_secret
from .store import StoreError, open_db

ATTRIBUTION = 'Artificial Analysis (https://artificialanalysis.ai)'
DATA_DIR = Path(__file__).resolve().parent / 'data'
TIERS = ('frontier', 'high', 'medium', 'low', 'unknown', 'unmapped')


def _cmd_refresh_aa(_args: argparse.Namespace) -> int:
    conn = None
    try:
        api_key = read_secret('AA_API_KEY')
        if not api_key:
            print('aa_no_key: put AA_API_KEY in ~/.config/opena2a/secrets.env', file=sys.stderr)
            return 2
        conn = open_db()
        ii_version, rows = fetch_models(
            api_key,
            conn=conn,
            opener=urllib.request.urlopen,
        )
        fetched_at = format_utc()
        count = save_snapshot(conn, ii_version, rows, fetched_at)
        print(f'saved {count} models (II v{ii_version}) from {ATTRIBUTION}')
        return 0
    except StoreError as err:
        print(f'store_{err.code}', file=sys.stderr)
        return 2
    except AAError as err:
        if err.code == 'no_key':
            print('aa_no_key: put AA_API_KEY in ~/.config/opena2a/secrets.env', file=sys.stderr)
        else:
            print(f'aa_{err.code}', file=sys.stderr)
        return 2
    except Exception:
        print('aa_failed', file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()


def _cmd_inventory(args: argparse.Namespace) -> int:
    conn = None
    try:
        conn = open_db()
        results = collect(conn, runner=run_command, agents=args.agent or None)
        inv = latest_inventory(conn)
        any_ok = False
        for agent, status in results.items():
            if status == 'ok':
                any_ok = True
                count = len(inv.get(agent, {}).get('models', []))
                print(f'{agent}: ok ({count} models)')
            else:
                print(f'{agent}: {status}')
        return 0 if any_ok else 2
    except StoreError as err:
        print(f'store_{err.code}', file=sys.stderr)
        return 2
    except Exception:
        print('store_failed', file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()


def _format_table(rows: list[dict]) -> str:
    headers = ['agent', 'model', 'effort', 'tier', 'II', '$/task', 'status', 'default', 'flags']
    table_rows = [headers]
    for row in rows:
        ii_str = f"{row['ii']:.1f}" if row['ii'] is not None else '-'
        cost_str = f"${row['cost_per_task']:.2f}" if row['cost_per_task'] is not None else '-'
        default_str = 'yes' if row['is_default'] else '-'
        flags_str = ','.join(row['flags']) if row['flags'] else '-'
        table_rows.append([
            str(row['agent']),
            str(row['model']),
            str(row['effort']) if row['effort'] is not None else '-',
            str(row['tier']),
            ii_str,
            cost_str,
            str(row['status']),
            default_str,
            flags_str,
        ])
    return _render_table(table_rows)


def _render_table(table_rows: list[list[str]]) -> str:
    widths = [max(len(r[i]) for r in table_rows) for i in range(len(table_rows[0]))]
    lines = []
    for idx, r in enumerate(table_rows):
        line = '  '.join(val.ljust(widths[i]) for i, val in enumerate(r)).rstrip()
        lines.append(line)
        if idx == 0:
            lines.append('  '.join('-' * width for width in widths))
    return '\n'.join(lines)


def _cmd_cost(args: argparse.Namespace) -> int:
    try:
        with closing(open_db()) as conn:
            report = effective_cost_report(conn, prices_path=args.prices, months=args.months)
    except StoreError as err:
        print(f'store_{err.code}', file=sys.stderr)
        return 2
    except (PurchasePriceError, MappingError) as err:
        print(str(err), file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({**report, 'attribution': ATTRIBUTION}, indent=2, ensure_ascii=False))
        return 0

    def number(value, spec='.4g'):
        return format(value, spec) if value is not None else '-'

    headers = ['account', 'pool', 'model', 'effort', 'ccy', 'M0/mo', 'M0 in/out USD/1M',
               'M1/quota', 'M2/task', 'M4 USD/task', 'M6/task', 'M7/success', 'M7 savings', 'successes']
    if report['task_usage'] is not None:
        headers.extend(('M4 USD/1M', 'M7/1M'))
    table_rows = [headers]
    for row in report['rows']:
        costs = row['costs']
        rates = costs['M0']['usd_per_million_tokens']
        line = [row['account'], row['pool'], row['model'] or '-', row['effort'] or '-', row['currency'],
                number(costs['M0']['monthly_price']), f"{number(rates['uncached_input'])}/{number(rates['billed_output'])}",
                *(number(costs[method]) for method in ('M1', 'M2', 'M4', 'M6', 'M7')),
                number(row['savings_vs_api']['M7'], '.1%'), str(row['successful_tasks'])]
        if report['task_usage'] is not None:
            line.extend(number(row['cost_per_million_tokens'][method]) for method in ('M4', 'M7'))
        table_rows.append(line)
    print(_render_table(table_rows) if report['rows'] else 'No cost observations in the selected months.')
    basis = 'configured task usage' if report['task_usage'] is not None else 'AA benchmark task cost'
    print(f'API prices from {ATTRIBUTION}. M4 uses {basis}.')
    if report['rows']:
        print('M7 allocates each active month’s configured payment by recorded attempts, including failures.')
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    conn = None
    try:
        conn = open_db()
        rules = load_tier_rules(DATA_DIR / 'rules' / 'tiers.toml')
        mapping = load_mapping([DATA_DIR / 'aa-map.toml', config_dir() / 'aa-map.toml'])
        labels = load_labels([DATA_DIR / 'labels.toml', config_dir() / 'labels.toml'])
        cat = build_catalog(
            conn,
            labels=labels,
            mapping=mapping,
            rules=rules,
            today=datetime.now(timezone.utc).date(),
            include_unmapped=args.all,
        )
    except StoreError as err:
        print(f'store_{err.code}', file=sys.stderr)
        return 2
    except LabelError as err:
        print(f'label_{err.code}: {err}', file=sys.stderr)
        return 2
    except MappingError as err:
        print(f'mapping_{err.code}: {err}', file=sys.stderr)
        return 2
    except Exception:
        print('catalog_failed', file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()

    rows = cat.rows
    if args.agent:
        allowed_agents = set(args.agent)
        rows = [r for r in rows if r['agent'] in allowed_agents]
    if args.tier:
        allowed_tiers = set(args.tier)
        rows = [r for r in rows if r['tier'] in allowed_tiers]

    for warning in cat.warnings:
        print(f'warning: {warning}', file=sys.stderr)

    if args.json:
        payload = {
            'rows': rows,
            'warnings': cat.warnings,
            'aa_snapshot': cat.aa_meta,
            'attribution': ATTRIBUTION,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(_format_table(rows))
    fetched = cat.aa_meta['fetched_at'] if cat.aa_meta is not None else 'none'
    print(f'Intelligence and price data: {ATTRIBUTION}, snapshot {fetched}')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='opena2a models', description='Manage the local model catalog')
    sub = parser.add_subparsers(dest='command', required=True)

    p_refresh = sub.add_parser('refresh-aa', help='Fetch and snapshot Artificial Analysis model facts')
    p_refresh.set_defaults(func=_cmd_refresh_aa)

    p_inv = sub.add_parser('inventory', help='Collect available models from local agent CLIs')
    p_inv.add_argument('--agent', action='append', choices=AGENTS, help='Restrict collection to specific agent(s)')
    p_inv.set_defaults(func=_cmd_inventory)

    p_list = sub.add_parser('list', help='Compute and display the current model catalog')
    p_list.add_argument('--json', action='store_true', help='Output JSON')
    p_list.add_argument('--agent', action='append', choices=AGENTS, help='Filter by agent')
    p_list.add_argument('--tier', action='append', choices=TIERS, help='Filter by tier')
    p_list.add_argument('--all', action='store_true', help='Include unmapped models')
    p_list.set_defaults(func=_cmd_list)

    p_cost = sub.add_parser('cost', help='Compare local subscription cost estimates with API prices')
    p_cost.add_argument('--prices', type=Path, help='Private TOML file (default: purchase-prices.toml in the config directory)')
    p_cost.add_argument('--months', type=int, default=3, help='Number of UTC calendar months including the current month')
    p_cost.add_argument('--json', action='store_true', help='Output JSON')
    p_cost.set_defaults(func=_cmd_cost)

    args = parser.parse_args(argv)
    if args.command == 'cost' and args.months < 1:
        p_cost.error('--months must be positive')
    return args.func(args)
