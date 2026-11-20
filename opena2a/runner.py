"""Run read-only external commands without leaking their output into errors."""

from __future__ import annotations

import subprocess


class CommandError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def run_command(argv: list[str], *, timeout: int = 30) -> str:
    """Run a read-only CLI command with DEVNULL stdin; error codes never include stdout."""
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise CommandError('not_installed') from None
    except subprocess.TimeoutExpired:
        raise CommandError('timeout') from None
    except OSError:
        raise CommandError('os_error') from None
    if result.returncode != 0:
        raise CommandError(f'exit_{result.returncode}')
    return result.stdout
