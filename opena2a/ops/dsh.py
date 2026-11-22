"""Shared launch primitives for the version-bound DSH harnesses."""

import re

from ..runner import CommandError, run_command

VERSION = '0.2.2-rc.3'
_SESSION_ID = re.compile(r'session-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def valid_session_id(value):
    return isinstance(value, str) and _SESSION_ID.fullmatch(value) is not None


def run_dsh(runner, argv, env, *, timeout, max_bytes, stop=None):
    options = dict(env=env, timeout=timeout, max_bytes=max_bytes)
    if runner is run_command:
        options.update(stop=stop, cwd='/')
    return runner(argv, **options)


def require_version(runner, env, *, stop=None):
    if run_dsh(runner, ['dsh', '--version'], env, timeout=5, max_bytes=4096, stop=stop).strip() != VERSION:
        raise CommandError('harness_unverified')
