"""Run read-only external commands without leaking their output into errors."""

from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Empty, Queue
import selectors
import shutil
import subprocess
from threading import Event, Thread
import time

from .platform_compat import is_linux, is_macos, is_posix, is_windows, terminate_process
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


class ThreadedPipeReader:
    """Read a blocking pipe with a deadline and at most one queued chunk."""

    def __init__(self, pipe):
        self._chunks = Queue(maxsize=1)
        self._closed = Event()
        Thread(target=self._pump, args=(pipe,), daemon=True).start()

    def _pump(self, pipe):
        # Keep ownership of the pipe here. Closing it from the caller could block
        # on an active read if a child of the subprocess still holds stdout open.
        with pipe:
            while not self._closed.is_set():
                try:
                    chunk = pipe.read1(65536)
                except OSError as error:
                    self._chunks.put(error)
                    return
                self._chunks.put(chunk)
                if not chunk:
                    return

    def read(self, timeout):
        try:
            chunk = self._chunks.get(timeout=timeout)
        except Empty:
            raise TimeoutError from None
        if isinstance(chunk, OSError):
            raise chunk
        return chunk

    def close(self):
        self._closed.set()
        # Release the producer if it was waiting to enqueue a chunk.
        try:
            self._chunks.get_nowait()
        except Empty:
            pass


def is_gnome_orca(executable):
    paths = ('/usr/bin/orca', '/bin/orca')
    return (os.name == 'nt' and executable in paths) or os.path.realpath(executable) in paths


def resolve_orca() -> str | None:
    """Resolve Orca IDE in both interactive and user-service environments."""
    override = os.environ.get('ORCA_CLI_COMMAND')
    if override is not None:
        if not override or (override == 'orca' and is_linux()):
            return None
        executable = shutil.which(override)
    else:
        executable = shutil.which('orca-ide')
        if executable is None:
            try:
                home = Path.home()
            except RuntimeError:
                home = None
            if home is not None:
                executable = shutil.which(str(home / '.config/orca/cli/bin/orca-ide'))
        if executable is None and is_windows():
            executable = shutil.which('orca.exe') or shutil.which('orca.cmd')
        if executable is None and is_macos():
            executable = shutil.which('orca')
    if executable is None:
        return None
    if is_linux() and is_gnome_orca(executable):
        return None
    return os.path.abspath(executable)


def _await_output(process, timeout, stop, max_bytes):
    deadline = time.monotonic() + timeout
    if max_bytes is not None and process.stdout is not None and is_posix():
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
            start_new_session=is_posix(),
            env=env,
            cwd=cwd,
        ) as process:
            try:
                stdout = _await_output(process, timeout, stop, max_bytes)
            except (subprocess.TimeoutExpired, CommandError, KeyboardInterrupt) as error:
                terminate_process(process)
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
