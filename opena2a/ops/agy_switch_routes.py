"""Apply and verify only the approved agy account pause dates."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import re
import stat
import tomllib

from ..daemon.delivery import atomic_private_text
from ..daemon.service import collect_scheduled, private_lock
from ..paths import data_dir
from ..quota.accounts import load_accounts
from ..quota.collect import latest_active
from ..platform_compat import private_owner_ok
from ..runner import run_command
from ..store import open_db
from ..timeutil import format_utc, utc_now
from .agy_switch import SwitchError

_ACCOUNT_HEADER = re.compile(r'''^[ \t]*\[\[[ \t]*(?:account|"account"|'account')[ \t]*\]\][ \t]*(?:#[^\r\n]*)?\r?\n''', re.M)
_PAUSE_LINE = re.compile(
    r'''^[ \t]*(?:paused_until|"paused_until"|'paused_until')[ \t]*=[ \t]*(?P<value>"[^"\r\n]*"|'[^'\r\n]*')[ \t]*(?:#[^\r\n]*)?(?:\r?\n|$)''',
    re.M,
)


def _write_dates(source, changes):
    text = source.decode('utf-8')
    original = tomllib.loads(text)
    expected = deepcopy(original)
    headers = list(_ACCOUNT_HEADER.finditer(text))
    rows = expected.get('account', [])
    if len(headers) != len(rows):
        raise SwitchError('routes_edit_review')
    edges = [item.start() for item in headers] + [len(text)]
    for index in reversed(range(len(headers))):
        row = rows[index]
        if row['id'] not in changes:
            continue
        start, end = headers[index].end(), edges[index + 1]
        previous, next_date = changes[row['id']]
        if row.get('paused_until') != (previous.isoformat() if previous else None):
            raise SwitchError('inventory_changed')
        lines = text[start:end]
        matches = list(_PAUSE_LINE.finditer(lines))
        if len(matches) != (1 if previous else 0):
            raise SwitchError('routes_edit_review')
        if next_date is None:
            row.pop('paused_until')
            match, = matches
            lines = lines[:match.start()] + lines[match.end():]
        else:
            row['paused_until'] = next_date.isoformat()
            literal = f'"{next_date.isoformat()}"'
            if matches:
                date_start, date_end = matches[0].span('value')
                if lines[date_start] == "'":
                    literal = "'" + next_date.isoformat() + "'"
                lines = lines[:date_start] + literal + lines[date_end:]
            else:
                separator = '\r\n' if headers[index][0].endswith('\r\n') else '\n'
                lines = 'paused_until = ' + literal + separator + lines
        text = text[:start] + lines + text[end:]
    try:
        if tomllib.loads(text) != expected:
            raise SwitchError('routes_edit_review')
    except tomllib.TOMLDecodeError:
        raise SwitchError('routes_edit_review') from None
    return text


class AgyRouting:
    def __init__(self, path, *, runner=run_command, now=utc_now):
        self.path = path
        self.runner = runner
        self.now = now

    def _source(self, revision):
        metadata = self.path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or not private_owner_ok(metadata):
            raise SwitchError('routes_edit_review')
        contents = self.path.read_bytes()
        if sha256(contents).hexdigest() != revision:
            raise SwitchError('inventory_changed')
        return contents

    def preview(self, target, until, revision):
        today = self.now().astimezone().date()
        if until is None or until <= today:
            raise SwitchError('pause_date_required')
        source = self._source(revision)
        accounts = [a for a in load_accounts(self.path) if a.agent == 'antigravity' and a.tracked]
        self._source(revision)
        selected = next((a for a in accounts if a.id == target), None)
        if selected is None:
            raise SwitchError('target_unknown')
        if selected.is_paused(today):
            raise SwitchError('target_paused')
        changes = tuple((a.id, a.paused_until, until) for a in accounts
                        if a.id != target and (a.paused_until is None or a.paused_until < until))
        if changes:
            _write_dates(source, {account: (old, new) for account, old, new in changes})
        return changes

    def apply(self, changes, revision, *, rollback=False):
        dates = {account: (new, old) if rollback else (old, new) for account, old, new in changes}
        with private_lock(self.path.with_name(self.path.name + '.lock'), blocking=False):
            source = self._source(revision)
            if not dates:
                return revision
            updated = _write_dates(source, dates)
            self._source(revision)
            atomic_private_text(self.path, updated)
            return sha256(updated.encode('utf-8')).hexdigest()

    def verify_routes(self, account, revision, *, target_only):
        self._source(revision)
        accounts = load_accounts(self.path)
        now = self.now()
        today = now.astimezone().date()
        if target_only:
            candidates = {a.id for a in accounts if a.agent == 'antigravity' and a.tracked and not a.is_paused(today)}
            if candidates != {account}:
                return 'routes_unverified'
        with closing(open_db()) as conn:
            result = collect_scheduled(conn, root=data_dir(), now=now, blocking=False, force=True,
                                       accounts=accounts, sources=['agy-auth'], runner=self.runner)
            active = latest_active(conn, accounts, format_utc(now))['antigravity']
            if (result is None or result.statuses.get('agy-auth') != 'ok'
                    or active.account != account or active.status != 'known'):
                return 'routes_refresh_failed'
        self._source(revision)
        return 'routes_verified'
