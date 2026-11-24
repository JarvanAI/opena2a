"""Run read-only external commands without leaking their output into errors."""

from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
import time

from .redact import redact_emails

ORCA_MAIL_SENDER_REJECTIONS = frozenset({
    'no_active_sender_terminal', 'sender_not_assignee', 'consumer_fenced',
})
ORCA_MAIL_TARGET_REJECTIONS = frozenset({
    'terminal_handle_stale', 'terminal_not_found', 'terminal_gone',
})
ORCA_MAIL_REJECTIONS = ORCA_MAIL_SENDER_REJECTIONS | ORCA_MAIL_TARGET_REJECTIONS


class CommandError(Exception):
    def __init__(self, code: str):
        self.code = redact_emails(code)
        super().__init__(self.code)


def resolve_orca() -> str | None:
    """Resolve Orca IDE in both interactive and user-service environments."""
    override = os.environ.get('ORCA_CLI_COMMAND')
    if override is not None:
        if not override or (override == 'orca' and sys.platform.startswith('linux')):
            return None
        executable = shutil.which(override)
    else:
        executable = shutil.which('orca-ide') or shutil.which(
            str(Path.home() / '.config/orca/cli/bin/orca-ide')
        )
        if executable is None and sys.platform in ('darwin', 'win32'):
            executable = shutil.which('orca')
    if executable is None:
        return None
    if sys.platform.startswith('linux') and os.path.realpath(executable) in ('/usr/bin/orca', '/bin/orca'):
        return None
    return os.path.abspath(executable)


def _await_output(process, timeout, stop, max_bytes):
    deadline = time.monotonic() + timeout
    if max_bytes is not None and process.stdout is not None and os.name == 'posix':
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                if stop is not None and stop.is_set():
                    raise CommandError('stopped')
                left = deadline - time.monotonic()
                if left <= 0:
                    raise CommandError('timeout')
                if not selector.select(min(left, 0.25)):
                    continue
                chunk = os.read(process.stdout.fileno(), min(65536, max_bytes + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise CommandError('output_limit')
        process.wait(timeout=max(0, deadline - time.monotonic()))
        return data.decode('utf-8', errors='replace')
    while True:
        if stop is not None and stop.is_set():
            raise CommandError('stopped')
        left = deadline - time.monotonic()
        if left <= 0:
            raise CommandError('timeout')
        try:
            stdout, _ = process.communicate(timeout=min(left, 0.25) if stop is not None else left)
        except subprocess.TimeoutExpired:
            if stop is None:
                raise
            continue
        if max_bytes is not None and stdout and len(stdout.encode('utf-8')) > max_bytes:
            raise CommandError('output_limit')
        return stdout or ''


def run_command(
    argv: list[str], *, timeout: float = 30, stop=None, max_bytes: int | None = None,
    discard_stdout: bool = False, env=None, cwd=None, known_json_errors=(),
    ok_exit_codes: tuple[int, ...] = (0,),
) -> str:
    """Run a CLI with DEVNULL stdin, bounded waiting, and fixed error codes."""
    if stop is not None and stop.is_set():
        raise CommandError('stopped')
    try:
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL if discard_stdout else subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding='utf-8',
            errors='replace',
            start_new_session=True,
            env=env,
            cwd=cwd,
        ) as process:
            try:
                stdout = _await_output(process, timeout, stop, max_bytes)
            except (subprocess.TimeoutExpired, CommandError, KeyboardInterrupt) as error:
                if os.name == 'posix':
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                process.wait()
                if isinstance(error, (KeyboardInterrupt, CommandError)):
                    raise
                raise CommandError('timeout') from None
    except FileNotFoundError:
        raise CommandError('not_installed') from None
    except OSError:
        raise CommandError('os_error') from None
    if process.returncode not in ok_exit_codes:
        if known_json_errors:
            try:
                code = json.loads(stdout).get('error', {}).get('code')
            except (ValueError, TypeError, AttributeError, RecursionError):
                code = None
            if isinstance(code, str) and code in known_json_errors:
                raise CommandError(code)
        raise CommandError(f'exit_{process.returncode}')
    return stdout
