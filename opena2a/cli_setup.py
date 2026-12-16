"""Probe local dependencies or prepare OpenA2A configuration."""

import argparse
import json
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(prog='opena2a setup', description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--probe', action='store_true', help='check tools and existing configuration (default)')
    mode.add_argument('--apply', action='store_true', help='create missing OpenA2A configuration')
    parser.add_argument('--non-interactive', action='store_true', help='run without prompts')
    parser.add_argument('--no-init-config', action='store_true', help='skip starter configuration files on apply')
    parser.add_argument('--bundle', metavar='PATH', help='import a portable bundle before creating starter files')
    parser.add_argument('--register-mcp', action='store_true', help='register OpenA2A with local MCP clients on apply')
    parser.add_argument('--with-subagent', action='store_true',
                        help='also register the cross-CLI delegation server (requires Node.js 20.6)')
    parser.add_argument('--unregister-mcp', metavar='NAME', help='remove a named MCP server on apply')
    parser.add_argument('--install-service', action='store_true', help='generate local service definitions on apply')
    parser.add_argument('--web-port', type=int, metavar='PORT', help='listening port for the generated web service')
    parser.add_argument('--dry-run', action='store_true', help='preview --apply without writing files')
    parser.add_argument('--json', action='store_true', help='print the result as JSON')
    args = parser.parse_args(argv)

    from .setup_env import SetupError, apply_setup, probe_environment

    try:
        if args.apply:
            result = apply_setup(register_mcp=args.register_mcp, install_service=args.install_service,
                                 dry_run=args.dry_run, init_config=not args.no_init_config, bundle_path=args.bundle,
                                 web_port=args.web_port, with_subagent=args.with_subagent,
                                 unregister_mcp=args.unregister_mcp)
        else:
            result = probe_environment()
    except (SetupError, OSError) as error:
        code = error.code if isinstance(error, SetupError) else 'setup_io_error'
        if args.json:
            print(json.dumps({'error': {'code': code}}))
        else:
            print(code, file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result))
        return 0

    print(f'OpenA2A setup ({result["mode"]}, {result["platform"]})')
    for name, tool in result['tools'].items():
        status = tool['path'] if tool['reusable'] else 'unavailable'
        version = f' {tool["version"]}' if tool.get('version') else ''
        print(f'  {name}{version} ({tool["tier"]})  {status}')
        if name == 'orca' and not tool['reusable']:
            print(f'    {tool["impact"]}')
    for key in ('config_dir', 'data_dir'):
        status = 'found' if result[f'{key}_exists'] else 'missing before setup'
        print(f'  {result[key]} ({status})')
    for path in result['config_files'].values():
        print(f'  OpenA2A config found at {path}')
    for paths in result['mcp_configs'].values():
        for path in paths:
            print(f'  MCP config found at {path}')
    for path in result.get('would_write', ()):
        print(f'  {"Wrote" if result["applied"] else "Would write"} {path}')
    for path in result.get('skipped_existing', ()):
        print(f'  Kept existing {path}')
    for path in result.get('backups', ()):
        print(f'  Backup {path}')
    if skipped := result.get('subagent_skipped'):
        print(f'  Skipped opena2a-subagent ({skipped["code"]}). Requires Node.js 20.6 or newer.')
    if service := result.get('service'):
        if service.get('reason'):
            print(f'  {service["reason"]}')
        for step in service['next_steps']:
            print(f'  {step}')
    return 0
