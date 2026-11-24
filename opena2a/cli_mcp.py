"""Run the local OpenA2A MCP stdio server."""

import argparse
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(prog='opena2a mcp', description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--serve', action='store_true', help='serve MCP over stdio (default)')
    mode.add_argument('--list-tools', action='store_true', help='print the MCP tool schemas as JSON')
    args = parser.parse_args(argv)

    from . import mcp_server

    if args.list_tools:
        import json

        print(json.dumps(mcp_server.list_tools()))
    else:
        mcp_server.serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0
