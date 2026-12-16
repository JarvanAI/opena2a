"""Locate Node and launch the isolated subagent runtime."""

import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import sys

from ..paths import data_dir
from ..runner import CommandError, run_command


MIN_NODE_VERSION = (20, 6)
_PACKAGE = Path(__file__).resolve().parent


class SubagentError(Exception):
    def __init__(self, code: str, *, detail: str):
        self.code = code
        self.detail = detail
        super().__init__(f'{code}: {detail}')


def tool_path_dirs(home: Path, platform=sys.platform):
    local = [home / '.local' / 'bin', home / '.local' / 'node' / 'bin', home / '.grok' / 'bin']
    if platform == 'win32':
        program_files = Path(os.environ.get('ProgramFiles', r'C:\Program Files'))
        appdata = Path(os.environ.get('APPDATA') or home / 'AppData' / 'Roaming')
        return [*local, program_files / 'nodejs', appdata / 'npm']
    return [Path('/opt/homebrew/bin'), *local, Path('/usr/local/bin')]


def node_path(which=shutil.which, path_env=None, *, home=None, platform=sys.platform) -> Path | None:
    found = which('node') if path_env is None else which('node', path=path_env)
    if not found:
        filename = 'node.exe' if platform == 'win32' else 'node'
        for directory in tool_path_dirs(Path.home() if home is None else home, platform):
            found = which(str(directory / filename))
            if found:
                break
    if not found:
        return None
    if platform == 'win32' and PureWindowsPath(found).is_absolute():
        return Path(found)
    return Path(found).absolute()


def node_version(path, runner=run_command) -> str | None:
    try:
        output = runner([os.fspath(path), '--version'], timeout=2, max_bytes=256)
    except CommandError:
        return None
    match = re.fullmatch(r'v?(\d+\.\d+\.\d+)', output.strip())
    return match[1] if match else None


def node_version_ok(version: str | None) -> bool:
    return version is not None and tuple(map(int, version.split('.')[:2])) >= MIN_NODE_VERSION


def resolve_node(which=shutil.which, path_env=None) -> Path:
    node = node_path(which, path_env)
    if node is None:
        raise SubagentError('node_missing', detail='OpenA2A subagent requires Node.js 20.6 or newer.')
    version = node_version(node)
    if not node_version_ok(version):
        found = f'Found Node.js {version}.' if version else 'Could not read the Node.js version.'
        raise SubagentError('node_too_old', detail=f'{found} OpenA2A subagent requires Node.js 20.6 or newer.')
    return node


def vendored_cospan_dir() -> Path:
    return _PACKAGE.parent / 'vendor' / 'cospan'


def vendored_cospan_bin() -> Path:
    return vendored_cospan_dir() / 'bin' / 'cospan.mjs'


def wrapper_mcp_path() -> Path:
    return _PACKAGE / 'mcp.mjs'


def subagent_home(data_root=None, *, create=True) -> Path:
    home = (Path(data_root) if data_root is not None else data_dir()).absolute() / 'subagents'
    if create:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    return home


def build_env(*, base_env=None, data_root=None, extra_path=None, create_home=True) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    if base_env is None:
        env.pop('COSPAN_CONFIG', None)
        env.pop('COSPAN_CONFIG_DIR', None)
    if isinstance(extra_path, (str, os.PathLike)):
        extra_path = [extra_path]
    path = [*(os.fspath(directory) for directory in extra_path or ()),
            *(part for part in env.get('PATH', os.defpath).split(os.pathsep) if part)]
    node = resolve_node(path_env=os.pathsep.join(path))
    env.update(
        PATH=os.pathsep.join(dict.fromkeys([str(node.parent), *path])),
        COSPAN_HOME=str(subagent_home(data_root if data_root is not None else env.get('OPENA2A_DATA_DIR'),
                                      create=create_home)),
        COSPAN_BIN=str(vendored_cospan_bin()),
        COSPAN_NO_UPDATE_CHECK='1',
    )
    env.setdefault('OPENA2A_SUBAGENT_DEPTH', '0')
    env.setdefault('OPENA2A_SUBAGENT_MAX_DEPTH', '1')
    env.setdefault('OPENA2A_SUBAGENT_WAIT_CAP_SEC', '240')
    return env


def exec_node_script(script_path, argv, *, env) -> int:
    # build_env has already checked the Node version and prepended its directory.
    node = node_path(path_env=env['PATH'])
    if node is None:
        raise SubagentError('node_missing', detail='The Node.js executable is no longer available.')
    command = [str(node), str(script_path), *argv]
    if os.name == 'posix':
        os.execve(node, command, env)
    with subprocess.Popen(command, env=env) as child:
        try:
            return child.wait()
        except KeyboardInterrupt:
            return 130
        finally:
            if child.poll() is None:
                child.terminate()
