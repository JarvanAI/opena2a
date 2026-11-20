"""Run read-only external commands without leaking their output into errors."""

from __future__ import annotations

import os
import signal
import subprocess


class CommandError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def run_command(argv: list[str], *, timeout: int = 30) -> str:
    """Run a read-only CLI command with DEVNULL stdin; error codes never include stdout."""
    try:
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding='utf-8',
            errors='replace',
            start_new_session=True,
        ) as process:
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                if os.name == 'posix':
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                if isinstance(error, KeyboardInterrupt):
                    process.wait()
                    raise
                process.communicate()
                raise CommandError('timeout') from None
    except FileNotFoundError:
        raise CommandError('not_installed') from None
    except OSError:
        raise CommandError('os_error') from None
    if process.returncode != 0:
        raise CommandError(f'exit_{process.returncode}')
    return stdout
