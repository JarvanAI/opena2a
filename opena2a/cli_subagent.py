"""OpenA2A cross-CLI delegation without Orca."""

import argparse
import os
import sys

from .subagent.runtime import SubagentError, build_env, exec_node_script, vendored_cospan_bin, wrapper_mcp_path


_COMMANDS = {
    'mcp': 'Serve the delegation tools over MCP stdio.',
    'doctor': 'Check Node.js and local worker CLIs.',
    'send': 'Start a detached worker.',
    'wait': 'Wait for one or more workers.',
    'observe': 'Read a bounded progress snapshot.',
    'result': 'Read a completed worker result.',
    'continue': 'Resume a worker conversation.',
    'cancel': 'Cancel a running worker.',
    'status': 'Inspect recorded jobs.',
    'ask': 'Run a short foreground question.',
}
_LAUNCHES = {'send', 'continue', 'ask'}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog='opena2a subagent', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog='\n'.join(f'  {verb:9s} {description}'
                                                      for verb, description in _COMMANDS.items()))
    parser.add_argument('verb', choices=_COMMANDS, metavar='COMMAND')
    if not argv:
        parser.print_help()
        return 0
    verb = parser.parse_args(argv[:1]).verb
    args = argv[1:]
    if verb in {'mcp', 'doctor'} or args in (['-h'], ['--help']):
        options = argparse.ArgumentParser(prog=f'opena2a subagent {verb}', description=_COMMANDS[verb],
                                          allow_abbrev=False)
        if verb == 'mcp':
            options.add_argument('--list-tools', action='store_true', help='print the tool schemas as JSON')
        elif verb == 'doctor':
            options.add_argument('--check', action='store_true', help='check local worker CLIs')
            options.add_argument('--ping', action='store_true', help='test worker CLI connectivity')
        options.parse_args(args)

    try:
        if verb in _LAUNCHES:
            try:
                depth = int(os.environ.get('OPENA2A_SUBAGENT_DEPTH') or '0')
                max_depth = int(os.environ.get('OPENA2A_SUBAGENT_MAX_DEPTH') or '1')
            except ValueError:
                raise SubagentError('subagent_invalid_depth', detail='Delegation depth must be an integer.') from None
            if depth < 0 or max_depth < 0:
                raise SubagentError('subagent_invalid_depth', detail='Delegation depth must be nonnegative.')
            if depth >= max_depth:
                raise SubagentError('subagent_recursion_limit',
                                    detail=f'Delegation depth {depth} reached its limit of {max_depth}.')
        env = build_env(create_home=not (verb == 'mcp' and '--list-tools' in args))
        if verb in _LAUNCHES:
            env['OPENA2A_SUBAGENT_DEPTH'] = str(depth + 1)
        if verb == 'mcp':
            return exec_node_script(wrapper_mcp_path(), args, env=env)
        return exec_node_script(vendored_cospan_bin(), [verb, *args], env=env)
    except SubagentError as error:
        print(error, file=sys.stderr)
        return 2
    except OSError as error:
        print(f'subagent_io_error: {error}', file=sys.stderr)
        return 2
