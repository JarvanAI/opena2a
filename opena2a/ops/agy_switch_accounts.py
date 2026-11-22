"""Bounded account tool calls and verification for one agy switch."""

from datetime import timedelta
import json
from math import isclose
import os
from pathlib import Path
import re
import stat

from ..catalog.inventory import parse_agy
from ..daemon.service import _playbook_versions
from ..quota.accounts import AccountError, load_accounts
from ..quota.model import AGY_GROUP_POOLS, valid_percent
from ..router.rules import load_route_rules
from ..runner import CommandError
from ..timeutil import utc_now
from .agy_switch import SwitchError, agyw_home
from .playbooks import load_playbooks

_BOOK = 'P-agy-global-switch'
_SELECTOR = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{2,127}')
_TOKEN = Path('.gemini/antigravity-cli/antigravity-oauth-token')
_PATH_OVERRIDES = ('AGY_AUTH_AGY_TOKEN_FILE', 'AGY_AUTH_AGY_SETTINGS_FILE', 'AGY_AUTH_HOME')


def _live_identity(entry):
    email = entry.get('email')
    project = entry.get('project_id') or entry.get('project')
    if isinstance(email, str) and email and isinstance(project, str) and project:
        return email.casefold(), project
    return None


def _same_identity(entry, live):
    live_id = live.get('id') or live.get('account_id')
    known, current = _live_identity(entry), _live_identity(live)
    if live_id:
        return live_id == entry.get('id') and (known is None or current is None or known == current)
    return known is not None and known == current


def _models(panes):
    models = set()
    for pane in panes:
        for index, arg in enumerate(pane.argv):
            if arg in ('--model', '-m') and index + 1 < len(pane.argv):
                models.add(pane.argv[index + 1])
            elif arg.startswith(('--model=', '-m=')):
                models.add(arg.partition('=')[2])
    return models


def _pool(model):
    model = model.lower()
    if 'argon' in model:
        return 'argon'
    if 'claude' in model or 'gpt' in model:
        return 'claude-gpt'
    return 'gemini'


def _windows(groups):
    windows = {}
    for group in groups:
        if not isinstance(group, dict):
            raise SwitchError('quota_schema')
        pool = AGY_GROUP_POOLS.get(group.get('name'))
        buckets = group.get('buckets')
        if pool is None:
            continue
        if not isinstance(buckets, list):
            raise SwitchError('quota_schema')
        for bucket in buckets:
            if not isinstance(bucket, dict):
                raise SwitchError('quota_schema')
            period, reset = bucket.get('window'), bucket.get('reset_time')
            if bucket.get('disabled') is True or period not in ('5h', 'weekly') or not isinstance(reset, str):
                continue
            remaining = bucket.get('remaining_percent')
            if remaining is None and type(bucket.get('remaining_fraction')) in (int, float):
                remaining = 100 * bucket['remaining_fraction']
            if not valid_percent(remaining) or (pool, period) in windows:
                raise SwitchError('quota_schema')
            windows[pool, period] = remaining, utc_now(reset)
    return windows


def compare_windows(snapshot, live, now, *, require_available):
    return bool(snapshot) and all(
        key in live and isclose(float(value), float(live[key][0]), abs_tol=0.5)
        and reset > now and live[key][1] > now and (not require_available or min(value, live[key][0]) > 0)
        for key, (value, reset) in snapshot.items()
    )


def parse_live_windows(output):
    matching = None
    for line in output.splitlines():
        if not line.lstrip().startswith('{'):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict) or value.get('status') != 'SUCCESS':
            continue
        command = value.get('command')
        if not isinstance(command, dict) or command.get('name') != 'usage':
            continue
        data = command.get('data')
        if not isinstance(data, dict) or not isinstance(data.get('groups'), list) or matching is not None:
            raise SwitchError('quota_schema')
        matching = _windows(data['groups'])
    return matching


class AgyAccounts:
    def __init__(self, home, config, runner, *, now=utc_now):
        self.home = home
        self.config = config
        self.runner = runner
        self.now = now

    def tool(self, argv, *, timeout=30, env=None):
        if env is None:
            token = self.home / _TOKEN
            if any(os.environ.get(key) for key in _PATH_OVERRIDES) or token.resolve() != token:
                raise SwitchError('switch_scope_unverified')
            env = dict(os.environ, HOME=str(self.home), AGY_CLI_DISABLE_AUTO_UPDATE='true',
                       AGY_AUTH_NO_UPDATE_CHECK='1')
        return self.runner(argv, timeout=timeout, max_bytes=512 * 1024, env=env, cwd=env['HOME'])

    def _json(self, command, *args, env=None):
        value = json.loads(self.tool(['agy-auth', command, *args, '--json'], env=env))
        if (not isinstance(value, dict) or value.get('schema_version') != 1
                or value.get('command') != command or not isinstance(value.get('data'), dict)):
            raise SwitchError('account_schema')
        return value['data']

    def _configured(self):
        return [account for account in load_accounts(self.config)
                if account.agent == 'antigravity' and account.tracked and account.source_key]

    def _account(self, alias):
        matches = [account for account in self._configured() if account.id == alias]
        if len(matches) != 1:
            raise SwitchError('target_unknown')
        return matches[0]

    def registry(self):
        return self._registry_entries(self._json('list'))

    @staticmethod
    def _registry_entries(listed):
        entries = listed.get('accounts')
        if not isinstance(entries, list):
            raise SwitchError('account_schema')
        result = {}
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get('id'), str) or entry['id'] in result:
                raise SwitchError('account_schema')
            result[entry['id']] = entry
        return result

    def _entry(self, registry, account):
        matches = [entry for entry in registry.values() if account.source_key in (entry.get('id'), entry.get('alias'))]
        if len(matches) != 1:
            raise SwitchError('identity_unverified')
        return matches[0]

    def _current(self, env=None):
        value = self._json('current', env=env)
        return value.get('account') if isinstance(value.get('account'), dict) else value

    def active_credential(self):
        """Read the verified registry identity and the live token's expiry flag."""
        try:
            listed = self._json('list')
            registry = self._registry_entries(listed)
            live = self._current()
        except json.JSONDecodeError:
            raise SwitchError('identity_unverified') from None
        except SwitchError as error:
            if str(error) == 'account_schema':
                raise SwitchError('identity_unverified') from None
            raise
        current = listed.get('current')
        if not isinstance(current, dict) or not isinstance(current.get('id'), str) or not current['id']:
            raise SwitchError('identity_unverified')
        current_id = current['id']
        entry = registry.get(current_id)
        email, live_email = current.get('email'), live.get('email')
        if (entry is None or entry.get('active') is not True
                or not isinstance(email, str) or not email.strip()
                or not isinstance(live_email, str) or live_email.casefold() != email.casefold()
                or type(live.get('expired')) is not bool or ('id' in live and live['id'] != current_id)):
            raise SwitchError('identity_unverified')
        if 'email' in entry and (not isinstance(entry['email'], str)
                                 or entry['email'].casefold() != email.casefold()):
            raise SwitchError('identity_unverified')
        aliases = [account.id for account in self._configured()
                   if account.source_key in (entry.get('id'), entry.get('alias'))]
        if len(aliases) != 1:
            raise SwitchError('identity_unverified')
        return aliases[0], live['expired']

    def active_account(self):
        account, expired = self.active_credential()
        if expired:
            raise SwitchError('identity_unverified')
        return account

    def require_versions(self):
        versions = _playbook_versions(_BOOK, self.tool)
        if not load_playbooks()[_BOOK].supports(versions):
            raise SwitchError('switch_version_unverified')

    def _credential_path(self, account):
        if account.agyw_profile is None:
            raise SwitchError('isolated_account_required')
        home = agyw_home(self.home, account.agyw_profile)
        path = home / _TOKEN
        metadata = path.lstat()
        if (path.resolve() != path or not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
            raise SwitchError('isolated_account_unverified')
        return home, path

    def isolated_identity(self, home, entry):
        # This lookup must never fall back to the default account's keyring.
        env = {key: os.environ[key] for key in ('PATH', 'LANG') if key in os.environ}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
                   XDG_DATA_HOME=str(home / '.local/share'), XDG_CACHE_HOME=str(home / '.cache'),
                   DBUS_SESSION_BUS_ADDRESS='unix:path=' + str(home / '.opena2a-no-keyring'))
        return _same_identity(entry, self._current(env))

    def _snapshot(self, account):
        entries = self._json('usage', '--all').get('accounts')
        if not isinstance(entries, list):
            raise SwitchError('quota_schema')
        candidates = [entry for entry in entries if isinstance(entry, dict)
                      and account.source_key in (entry.get('id'), entry.get('alias'))]
        if len(candidates) != 1:
            raise SwitchError('quota_unavailable')
        entry, = candidates
        if entry.get('usage_error') == 'forbidden':
            return None
        groups = entry.get('groups')
        if (entry.get('usage_error') or not isinstance(groups, list)
                or not isinstance(entry.get('updated_at'), str)
                or not timedelta(0) <= self.now() - utc_now(entry['updated_at']) <= timedelta(minutes=5)):
            raise SwitchError('quota_unavailable')
        return _windows(groups)

    def _needed(self, account, panes, windows):
        rules = load_route_rules()
        pools = {_pool(model) for model in _models(panes)} or {'gemini'}
        expected = {(pool, period) for pool in pools
                    for period in (rules.expected_periods(account, pool) or ('5h', 'weekly'))}
        if not windows or not expected <= windows.keys():
            raise SwitchError('quota_unavailable')
        return {key: windows[key] for key in expected}

    def prepare_accounts(self, target, panes):
        self.require_versions()
        original = self.active_account()
        account = self._account(target)
        snapshot = self._snapshot(account)
        if snapshot is None:
            home, _ = self._credential_path(account)
            if not self.isolated_identity(home, self._entry(self.registry(), account)):
                raise SwitchError('isolated_account_unverified')
        else:
            required = self._needed(account, panes, snapshot)
            if not compare_windows(required, required, self.now(), require_available=True):
                raise SwitchError('quota_unavailable')
        return original, snapshot is None

    def import_target(self, target, original, panes=()):
        self.require_versions()
        account = self._account(target)
        before = self.registry()
        home, path = self._credential_path(account)
        if not self.isolated_identity(home, self._entry(before, account)):
            raise SwitchError('isolated_account_unverified')
        self.tool(['agy-auth', 'import', str(path), '--json'])
        if before.keys() != self.registry().keys():
            return 'import_set_changed'
        if self.active_account() != original:
            return 'import_identity_changed'
        try:
            needed = self._needed(account, panes, self._snapshot(account))
        except SwitchError:
            return 'import_quota_unavailable'
        return 'imported' if compare_windows(needed, needed, self.now(), require_available=True) else 'import_quota_unavailable'

    def switch_account(self, target):
        self.require_versions()
        registry = self.registry()
        entry = self._entry(registry, self._account(target))
        selector = entry['id']
        if (not _SELECTOR.fullmatch(selector) or selector.isdecimal()
                or any(other != selector and (other.startswith(selector) or row.get('alias') == selector)
                       for other, row in registry.items())):
            raise SwitchError('identity_unverified')
        self.tool(['agy-auth', 'switch', selector, '--target', 'cli', '--json'])

    def models_available(self, panes):
        available = {name for model in parse_agy(self.tool(['agy', 'models']))
                     for name in (model.cli_model_id, model.model)}
        return bool(available) and _models(panes) <= available

    def verify_account(self, account, panes, attested, *, require_available):
        active, _ = self.active_credential()
        if active != account:
            return 'identity_unverified'
        models_available = self.models_available(panes)
        if self.active_account() != account:
            return 'identity_unverified'
        if not models_available:
            return 'models_unavailable'
        configured = self._account(account)
        expected = self._needed(configured, panes, self._snapshot(configured))
        if not compare_windows(expected, expected, self.now(), require_available=require_available):
            return 'quota_unavailable'
        try:
            live = parse_live_windows(self.tool(
                ['agy', '-p', '/usage', '--output-format', 'json', '--print-timeout', '20s']))
        except CommandError:
            return 'usage_probe_failed'
        except ValueError:
            live = None
        if self.active_account() != account:
            return 'identity_unverified'
        if live is None:
            return 'verified' if attested else 'quota_operator'
        return 'verified' if compare_windows(expected, live, self.now(),
                                              require_available=require_available) else 'quota_mismatch'

    def credential_sample(self, expected):
        path = self.home / _TOKEN

        def mtime():
            try:
                meta = path.lstat()
                if stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid() and path.resolve() == path:
                    return meta.st_mtime_ns
            except OSError:
                pass
            return None

        try:
            before = mtime()
            active = self.active_account()
            after = mtime()
            if before != after:
                active = self.active_account()
                if mtime() != after:
                    return None, 'unknown'
        except (AccountError, CommandError, OSError, ValueError):
            return None, 'unknown'
        return after, 'match' if active == expected else 'mismatch'
