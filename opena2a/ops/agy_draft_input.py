"""Read the agy composer and send bracketed pastes through the local Orca CLI."""

import os
from pathlib import Path
import re
import stat
import subprocess
from typing import NamedTuple
from urllib.parse import quote

from ..platform_compat import is_linux
from ..runner import CommandError

# The kernel argv contains only this fixed bootstrap and @stdin. Only Orca's
# in-process parser sees the paste bytes supplied on the anonymous stdin pipe.
PRELOAD = 'data:text/javascript,' + quote(r"""
import fs from 'node:fs';
const args = process.argv.slice(2);
if (args.length !== 9 || args[0] !== 'terminal' || args[1] !== 'send' ||
    args[2] !== '--terminal' || !/^[\w.:-]+$/.test(args[3]) ||
    args.slice(4).join(' ') !== '--text @stdin --environment local --json') {
    process.exit(2);
}
const payload = fs.readFileSync(0);
if (payload.length === 0 || payload.length > 65536) {
    process.exit(2);
}
process.argv[7] = payload.toString('utf8');
""")
_WRAPPER = re.compile(
    r"""#!/usr/bin/env sh\nset -eu\nexport ORCA_USER_DATA_PATH='([^'\n]+)'\n"""
    r"""unset NODE_OPTIONS NODE_REPL_EXTERNAL_MODULE ELECTRON_RUN_AS_NODE\n"""
    r"""exec '([^'\n]+)' '([^'\n]+)' "\$@"\n"""
)
_CONTROLS = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')
_LIMIT = 65_536
AGY_PROMPTS = frozenset(('>', '›'))
FOLDED_PASTE = re.compile(r'\[Pasted text #\d+ \+(\d+) lines?\]')
_AGY_RULE = re.compile(r'─+')
_STATUS_FOOTER = re.compile(r'\[[^\[\]\r\n]*\](?: \[[^\[\]\r\n]*\])*')
_MENU_NAVIGATION = ('↑/↓', '←/→')


class ComposerFrame(NamedTuple):
    state: str
    draft: str | None = None
    top: int | None = None


def composer_frame(screen):
    """Read the bottom composer frame of a verified agy screen."""
    unknown = ComposerFrame('input_unknown')
    lines, rows = screen.get('tail'), screen.get('tailRows')
    if (not isinstance(lines, list) or not 4 <= len(lines) <= 80
            or any(not isinstance(line, str) for line in lines)
            or not isinstance(rows, list) or len(rows) != len(lines)):
        return unknown
    rules = [i for i, line in enumerate(lines) if _AGY_RULE.fullmatch(line)]
    if len(rules) < 2:
        return unknown
    top, bottom = rules[-2:]
    width = len(lines[bottom])
    if bottom <= top + 1 or len(lines[top]) != width:
        return unknown
    for row in rows[top:bottom + 1]:
        if (not isinstance(row, dict) or type(row.get('wrapped')) is not bool
                or type(row.get('trailingSpaces')) is not int or not 0 <= row['trailingSpaces'] <= width):
            return unknown
    if (rows[top]['wrapped'] or rows[top + 1]['wrapped'] or rows[bottom]['wrapped']
            or rows[top]['trailingSpaces'] or rows[bottom]['trailingSpaces']):
        return unknown

    fragments = []
    for i in range(top + 1, bottom):
        line = lines[i] + ' ' * rows[i]['trailingSpaces']
        prefix = '  '
        if i == top + 1:
            glyph = line[:1]
            if glyph not in AGY_PROMPTS:
                return unknown
            if line == glyph:
                fragments.append('')
                continue
            prefix = glyph + ' '
        if not line.startswith(prefix):
            return unknown
        # Orca copies xterm's isWrapped onto the continuation row.
        if fragments and not rows[i]['wrapped']:
            fragments.append('\n')
        fragments.append(line[len(prefix):])

    suffix = lines[bottom + 1:]
    if not suffix:
        return unknown
    draft = ''.join(fragments)
    if 'draft' in screen and screen['draft'] != draft:
        return unknown
    stock_footer = suffix[0].startswith('? ')
    menu_controls = any(marker in line for line in suffix for marker in _MENU_NAVIGATION)
    if len(suffix) != 1 or menu_controls:
        if stock_footer and not menu_controls:
            return unknown  # Historical frame followed by unrelated output.
        readable = menu_controls and not FOLDED_PASTE.search(draft)
        return ComposerFrame('menu_open', draft if readable else None, top)
    if not stock_footer and not _STATUS_FOOTER.fullmatch(suffix[0]):
        return unknown
    if FOLDED_PASTE.search(draft):
        return ComposerFrame('folded_paste', draft, top)
    return ComposerFrame('draft' if draft else 'empty', draft, top)


def clean_draft(draft):
    return _CONTROLS.sub('', draft)


def paste_payload(draft):
    return '\x1b[200~' + clean_draft(draft) + '\x1b[201~'


def draft_fits(draft):
    try:
        return len(paste_payload(draft).encode('utf-8')) <= _LIMIT
    except UnicodeError:
        return False


def _trusted(path, *, directory=False):
    import grp
    import pwd

    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError
    for parent in (*path.parents, path):
        info = parent.stat()
        want_directory = parent != path or directory
        valid_type = stat.S_ISDIR if want_directory else stat.S_ISREG
        if (info.st_uid not in (0, os.getuid()) or info.st_mode & 0o002
                or not valid_type(info.st_mode)):
            raise ValueError
        if info.st_mode & 0o020:
            own = pwd.getpwuid(os.getuid())
            if (info.st_gid != own.pw_gid
                    or set(grp.getgrgid(info.st_gid).gr_mem) - {own.pw_name}
                    or any(row.pw_gid == info.st_gid and row.pw_uid != own.pw_uid for row in pwd.getpwall())
                    or 'system.posix_acl_access' in os.listxattr(parent)):
                raise ValueError


def draft_cli(reader):
    from .agy_switch import SwitchError

    if not is_linux():
        raise SwitchError('draft_input_unavailable')
    try:
        wrapper = Path(reader.executable)
        _trusted(wrapper)
        if wrapper.stat().st_size > 4096 or not os.access(wrapper, os.X_OK):
            raise ValueError
        match = _WRAPPER.fullmatch(wrapper.read_text(encoding='utf-8'))
        if not match:
            raise ValueError
        root, node, entry = map(Path, match.groups())
        _trusted(root, directory=True)
        for path in (node, entry):
            _trusted(path)
            if not path.is_relative_to(root / 'orcad-artifacts'):
                raise ValueError
        if (node.parts[-2:] != ('bin', 'node') or not os.access(node, os.X_OK)
                or entry.parts[-3:] != ('out', 'cli', 'index.js')
                or reader.config.environment != 'local'
                or reader.run([str(wrapper), '--version']).strip() != '1.4.263'):
            raise ValueError
    except (AttributeError, CommandError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        raise SwitchError('draft_input_unavailable') from None
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('NODE_') and key != 'ELECTRON_RUN_AS_NODE'}
    env['ORCA_USER_DATA_PATH'] = str(root)
    return [str(node), '--import', PRELOAD, str(entry)], env


def send_draft(reader, pane, draft, transport):
    argv, env = transport
    try:
        payload = paste_payload(draft).encode('utf-8')
        if len(payload) > _LIMIT:
            return False
        reply = subprocess.run(
            [*argv, 'terminal', 'send', '--terminal', pane.handle, '--text', '@stdin',
             '--environment', 'local', '--json'],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, timeout=5, check=False, start_new_session=True,
        )
        if reply.returncode or len(reply.stdout) > _LIMIT:
            return False
        result = reader._result(reply.stdout.decode('utf-8'))
        return result.get('send', {}).get('accepted') is True
    except (AttributeError, CommandError, OSError, ValueError, subprocess.TimeoutExpired):
        return False
