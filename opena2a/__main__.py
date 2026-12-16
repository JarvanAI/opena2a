"""Command-line entry point for OpenA2A."""

import argparse
from ipaddress import IPv4Address
import sys


_COMMAND_HELP = """\
commands:
  accounts    Show subscriptions and quota windows.
  agent       Register an Orca terminal or send native agent mail.
  agy         Plan and manage Antigravity account switches.
  agy-launch  Start an isolated Antigravity worker.
  bundle      Export or import portable configuration.
  daemon      Run quota monitoring and inspect daemon health or alerts.
  dispatch    Launch or audit a quota-aware Orca dispatch.
  events      Inspect, resolve, or escalate daemon events.
  handoff     Compatibility alias for opena2a session handoff/continue/distill/search.
  mcp         Serve local OpenA2A tools over MCP stdio.
  models      Inventory and list available models.
  playbook    List or read operations playbooks.
  quota       Refresh and inspect quota observations.
  recommend   Get quota-aware routes for a role and task.
  registry    Inspect and maintain the private agent registry.
  report      Record dispatch start and finish.
  rootorc     Plan a backup, register a handoff, or take over a Run.
  session     Search, distill, hand off, continue, inspect, read, or relocate sessions.
  setup       Probe local dependencies or apply setup.
  strategy    Inspect, check, and compare routing strategy.
  subagent    Delegate work to standalone CLI agents.

Run opena2a <command> --help for command-specific usage.
"""


def _port(value):
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError('port must be between 1 and 65535')
    return port


def _host(value):
    try:
        return str(IPv4Address(value))
    except ValueError:
        raise argparse.ArgumentTypeError('host must be an IPv4 address') from None


def main(argv=None):
    args_list = sys.argv[1:] if argv is None else list(argv)
    if args_list and args_list[0] == 'setup':
        from . import cli_setup
        return cli_setup.main(args_list[1:])
    if args_list and args_list[0] == 'bundle':
        from . import cli_bundle
        return cli_bundle.main(args_list[1:])
    if args_list and args_list[0] == 'agent':
        from . import cli_agent
        return cli_agent.main(args_list[1:])
    if args_list and args_list[0] == 'registry':
        from . import cli_registry
        return cli_registry.main(args_list[1:])
    if args_list and args_list[0] == "rootorc":
        from . import cli_rootorc
        return cli_rootorc.main(args_list[1:])
    if args_list and args_list[0] == "session":
        from . import cli_session
        return cli_session.main(args_list[1:])
    if args_list and args_list[0] == 'handoff':
        from .handoff.cli import session_main
        return session_main(args_list[1:])
    if args_list and args_list[0] == 'daemon':
        from . import cli_daemon
        return cli_daemon.main(args_list[1:])
    if args_list and args_list[0] == 'mcp':
        from . import cli_mcp
        return cli_mcp.main(args_list[1:])
    if args_list and args_list[0] == 'subagent':
        from . import cli_subagent
        return cli_subagent.main(args_list[1:])
    if args_list and args_list[0] == 'models':
        from . import cli_models
        return cli_models.main(args_list[1:])
    if args_list and args_list[0] == 'quota':
        from . import cli_quota
        return cli_quota.main(args_list[1:])
    if args_list and args_list[0] == 'accounts':
        from . import cli_accounts
        return cli_accounts.main(args_list[1:])
    if args_list and args_list[0] == 'playbook':
        from . import cli_playbook
        return cli_playbook.main(args_list[1:])
    if args_list and args_list[0] == 'events':
        from . import cli_events
        return cli_events.main(args_list[1:])
    if args_list and args_list[0] == 'agy-launch':
        from .router.launch import agy_launch_main
        return agy_launch_main(args_list[1:])
    if args_list and args_list[0] == 'agy':
        from . import cli_agy
        return cli_agy.main(args_list[1:])
    if args_list and args_list[0] == 'strategy':
        from . import cli_strategy
        return cli_strategy.main(args_list[1:])
    if args_list and args_list[0] == 'dispatch':
        from . import cli_dispatch
        return cli_dispatch.main(args_list[1:])
    if args_list and args_list[0] in ('recommend', 'report'):
        from . import cli_recommend
        if args_list[0] == 'recommend':
            return cli_recommend.recommend_main(args_list[1:])
        return cli_recommend.report_main(args_list[1:])
    parser = argparse.ArgumentParser(
        description='Serve the local Agent directory and quota dashboard, or run a command',
        epilog=_COMMAND_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--config', help='explicit configuration JSON file')
    mode.add_argument('--demo', action='store_true', help='show bundled synthetic data without AO or configuration')
    parser.add_argument('--host', type=_host, default='127.0.0.1', help='bind IPv4 address; use 0.0.0.0 for LAN access (default: 127.0.0.1)')
    parser.add_argument('--serve-host', help='allow this additional Host name or IP (for example, Tailscale Serve)')
    parser.add_argument('--port', type=_port, default=8765, help='HTTP port (default: 8765)')
    parser.add_argument('--no-open', action='store_true', help='do not open a browser')
    args = parser.parse_args(args_list)

    from .directory import load_config
    from .server import create_server, load_demo_snapshot

    try:
        config = None if args.demo else load_config(args.config)
    except ValueError:
        print('config_invalid: check the configuration JSON and required fields.', file=sys.stderr)
        return 2
    try:
        snapshot = load_demo_snapshot() if args.demo else None
        server = create_server(config, args.port, host=args.host, snapshot=snapshot, serve_host=args.serve_host)
    except OSError as error:
        print(f'Cannot listen on {args.host}:{args.port}: {error.strerror or "socket unavailable"}; check bind permissions or choose another --host/--port.', file=sys.stderr)
        return 2
    try:
        browser_host = '127.0.0.1' if args.host == '0.0.0.0' else args.host
        url = f'http://{browser_host}:{server.server_port}/'
        print(f'Listening: http://{args.host}:{server.server_port}/', flush=True)
        print(f'OpenA2A Web UI: {url}', flush=True)
        if not args.no_open:
            import webbrowser

            try:
                webbrowser.open(url)
            except Exception:
                pass
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
