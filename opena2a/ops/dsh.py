"""Shared launch primitives for the DSH harnesses."""

import re

from ..runner import run_command

_SESSION_ID = re.compile(r'session-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def valid_session_id(value):
    return isinstance(value, str) and _SESSION_ID.fullmatch(value) is not None


def run_dsh(runner, argv, env, *, timeout, max_bytes, stop=None):
    options = dict(env=env, timeout=timeout, max_bytes=max_bytes)
    if runner is run_command:
        options.update(stop=stop, cwd='/')
    return runner(argv, **options)
