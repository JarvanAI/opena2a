"""Platform-specific filesystem and process operations."""

import errno
import os
from pathlib import Path
import signal
import stat
import sys


def is_windows() -> bool:
    return sys.platform == 'win32'


def is_macos() -> bool:
    return sys.platform == 'darwin'


def is_linux() -> bool:
    return sys.platform.startswith('linux')


def is_posix() -> bool:
    return os.name == 'posix'


def chmod_private(path, mode) -> None:
    if is_posix():
        os.chmod(path, mode)


def fchmod_private(fd, mode) -> None:
    if is_posix():
        os.fchmod(fd, mode)


def private_owner_ok(meta) -> bool:
    return not is_posix() or meta.st_uid == os.getuid()


def private_mode_ok(meta, mask=0o077) -> bool:
    return not is_posix() or not (stat.S_IMODE(meta.st_mode) & mask)


def private_exact_mode_ok(meta, mode) -> bool:
    return not is_posix() or stat.S_IMODE(meta.st_mode) == mode


def private_dir_ok(meta) -> bool:
    return stat.S_ISDIR(meta.st_mode) and private_owner_ok(meta) and private_mode_ok(meta)


def private_file_ok(meta) -> bool:
    return stat.S_ISREG(meta.st_mode) and private_owner_ok(meta) and private_mode_ok(meta)


def open_nofollow(path, flags, mode=0o777) -> int:
    nofollow = getattr(os, 'O_NOFOLLOW', 0)
    if not nofollow and Path(path).is_symlink():
        raise OSError(errno.ELOOP, 'symbolic link')
    return os.open(path, flags | nofollow, mode)


def _lock_first_byte(fd, locking, operation) -> None:
    position = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        locking(fd, operation, 1)
    finally:
        os.lseek(fd, position, os.SEEK_SET)


def file_lock(fd, *, blocking=True) -> None:
    if is_posix():
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return

    import msvcrt

    try:
        _lock_first_byte(fd, msvcrt.locking, msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            raise BlockingIOError(error.errno, 'lock busy') from None
        raise


def file_unlock(fd) -> None:
    if is_posix():
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        import msvcrt

        _lock_first_byte(fd, msvcrt.locking, msvcrt.LK_UNLCK)


def default_user_home() -> Path:
    if is_posix():
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    return Path.home().resolve()


def terminate_process(process) -> None:
    if is_posix():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        process.kill()
