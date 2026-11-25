"""Run advisory strategy reviews with private caching and bounded provider use."""

from datetime import timedelta
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Protocol
from uuid import uuid4

from .daemon.delivery import atomic_private_text
from .ops.dsh import require_version, run_dsh, valid_session_id
from .paths import _secret_from_lines, config_dir
from .platform_compat import open_nofollow, private_exact_mode_ok, private_mode_ok, private_owner_ok
from .quota.deepseek import read_dsh_key
from .quota.model import QuotaSourceError
from .router.rules import RouteRulesError
from .runner import CommandError, run_command
from .strategy_config import LlmReviewSettings
from .strategy_review_diff import PROMPT_VERSION, ReviewDiff, compact_json, guard_private_text
from .timeutil import format_utc, utc_now

VERDICTS = ('ok', 'needs_human', 'suspect_regression')
_SEVERITIES = ('info', 'warn', 'high')
_CATEGORIES = ('regression', 'protected_rule', 'expectation_violation', 'coverage_gap', 'truncation', 'other')
_SCOPE = re.compile(r'[a-z0-9_+./,-]{1,64}')
_RULE = re.compile(r'R-[a-z][a-z0-9-]{0,47}')
_STOPPED = 'review_stopped'
_FAILURES = {
    'review_payload_rejected', 'review_credential_missing', 'review_provider_unavailable',
    'review_timeout', 'review_provider_error', 'review_invalid_output', 'review_storage_error',
}


class StrategyReviewProvider(Protocol):
    name: str
    model: str

    def probe(self) -> str: ...
    def review(self, payload: dict, *, timeout: int, stop=None) -> dict: ...


class ReviewError(ValueError):
    def __init__(self, code: str, *, attempted: bool = True):
        self.code = code if code == _STOPPED or code in _FAILURES else 'review_provider_error'
        self.attempted = attempted
        super().__init__(self.code)


def _line(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise ReviewError('review_invalid_output')
    return value


def validate_result(value: dict) -> dict:
    if (not isinstance(value, dict) or value.keys() != {'verdict', 'summary', 'findings'}
            or value['verdict'] not in VERDICTS or not isinstance(value['findings'], list)
            or len(value['findings']) > 5):
        raise ReviewError('review_invalid_output')
    text = [_line(value['summary'], 160)]
    for item in value['findings']:
        if (not isinstance(item, dict) or item.keys() != {'severity', 'category', 'scope', 'rule_id', 'message'}
                or item['severity'] not in _SEVERITIES or item['category'] not in _CATEGORIES
                or not isinstance(item['scope'], str) or not _SCOPE.fullmatch(item['scope'])
                or (item['rule_id'] is not None and
                    (not isinstance(item['rule_id'], str) or not _RULE.fullmatch(item['rule_id'])))):
            raise ReviewError('review_invalid_output')
        text.extend((item['scope'], item['rule_id'] or '', _line(item['message'], 140)))
    try:
        guard_private_text('\n'.join(text))
    except RouteRulesError:
        raise ReviewError('review_invalid_output') from None
    return value


def private_directory(path: Path, *, create=False) -> None:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or not private_owner_ok(info) or not private_exact_mode_ok(info, 0o700):
        raise OSError('review_directory_permissions')


def _read_private(path):
    """Read only regular private files, without traversing file symlinks."""
    try:
        private_directory(path.parent)
        descriptor = open_nofollow(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or not private_owner_ok(info) or not private_exact_mode_ok(info, 0o600):
            raise OSError('review_file_permissions')
        if info.st_size > 128 * 1024:
            raise ValueError('review_file_size')
        try:
            data = json.load(handle)
        except RecursionError:
            raise ValueError('review_file_format') from None
        if not isinstance(data, dict):
            raise ValueError('review_file_format')
        return data


def _valid_timestamp(value):
    try:
        return isinstance(value, str) and format_utc(value) == value
    except (ValueError, OverflowError):
        return False


def cached_review(folder: Path, diff: ReviewDiff, settings: LlmReviewSettings) -> dict | None:
    key = diff.cache_key(settings)
    try:
        private_directory(folder)
        record = _read_private(folder / 'reviews' / f'{key}.json')
        if (record is None or record.get('version') != 1 or record.get('status') != 'ok'
                or record.get('cache_key') != key or record.get('payload_digest') != diff.payload_digest
                or record.get('prompt_version') != PROMPT_VERSION
                or record.get('provider') != settings.provider or record.get('model') != settings.model
                or not _valid_timestamp(record.get('reviewed_at'))):
            return None
        validate_result(record['result'])
        return record
    except (KeyError, OSError, ValueError, AttributeError, TypeError):
        return None


def _read_index(folder):
    index = _read_private(folder / 'review-index.json')
    if index is None:
        return {'daily_calls': {}, 'last_call_at': None, 'failures': {}, 'in_flight': {}, 'latest_key': None}
    for key in ('daily_calls', 'failures', 'in_flight'):
        if not isinstance(index.get(key), dict):
            raise ValueError('review_index_format')
    for day, count in index['daily_calls'].items():
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) or type(count) is not int or count < 0:
            raise ValueError('review_index_format')
    return index


def review_status(folder: Path, diff: ReviewDiff, settings: LlmReviewSettings) -> dict | None:
    """Read the successful review or a fixed failure code for this exact input."""
    if not diff.has_substantive_changes:
        return None
    record = cached_review(folder, diff, settings)
    if record is not None:
        return record
    try:
        failed = _read_index(folder)['failures'].get(diff.cache_key(settings))
        if (not isinstance(failed, dict) or failed.get('error_code') not in _FAILURES
                or not _valid_timestamp(failed.get('at'))):
            return None
        return {
            'status': 'failed', 'error_code': failed['error_code'], 'result': None,
            'provider': settings.provider, 'model': settings.model, 'reviewed_at': failed['at'],
        }
    except (OSError, ValueError, TypeError, OverflowError):
        return None


def _write_json(path, record):
    atomic_private_text(path, compact_json(record) + '\n')


def _recent(instant, now, minutes):
    return isinstance(instant, str) and minutes > 0 and now - utc_now(instant) < timedelta(minutes=minutes)


def _reserve(index, record, settings, now, token, *, automatic, refresh, ignore_limit):
    key = record['cache_key']
    local_day = now.astimezone().date()
    day = local_day.isoformat()
    first_day = (local_day - timedelta(days=6)).isoformat()
    index['daily_calls'] = daily = {k: v for k, v in index['daily_calls'].items() if k >= first_day}
    index['in_flight'] = active = {k: v for k, v in index['in_flight'].items() if utc_now(v['until']) > now}
    failed_at = index['failures'].get(key, {}).get('at')
    last_call = index.get('last_call_at')
    cooldown = settings.cooldown_minutes
    automatic_wait = automatic and (_recent(last_call, now, cooldown)
                                    or any(_recent(v['at'], now, cooldown) for v in active.values()))
    if key in active or (not refresh and (_recent(failed_at, now, cooldown) or automatic_wait)):
        return day, 'review_cooldown'
    if not ignore_limit and daily.get(day, 0) >= settings.max_daily_calls:
        return day, 'review_daily_limit'
    active[key] = {
        'token': token, 'at': format_utc(now),
        'until': format_utc(now + timedelta(seconds=settings.timeout_seconds + 30)),
    }
    daily[day] = daily.get(day, 0) + 1
    return day, None


def _complete(folder, record, *, token, started, day, attempted):
    key = record['cache_key']
    index = _read_index(folder)
    active = index['in_flight']
    if active.get(key, {}).get('token') != token:
        raise ReviewError('review_storage_error')
    del active[key]
    if attempted:
        index['last_call_at'] = max(index.get('last_call_at') or '', format_utc(started))
    elif day in index['daily_calls']:
        index['daily_calls'][day] -= 1
    failures = index['failures']
    if record['status'] == 'ok':
        _write_json(folder / 'reviews' / f'{key}.json', record)
        failures.pop(key, None)
        index['latest_key'] = key
    elif record['status'] == 'failed':
        failures[key] = {'at': record['reviewed_at'], 'error_code': record['error_code']}
        index['failures'] = dict(sorted(failures.items(), key=lambda item: item[1]['at'])[-20:])
    _write_json(folder / 'review-index.json', index)


def run_review(folder: Path, diff: ReviewDiff, settings: LlmReviewSettings, provider: StrategyReviewProvider, *,
               from_snapshot=None, to_snapshot=None, now=None, stop=None,
               automatic=False, refresh=False, ignore_limit=False) -> dict:
    """Reserve capacity under lock, release it during review, then write validated evidence."""
    from .daemon.service import private_lock

    record = {
        'version': 1, 'cache_key': diff.cache_key(settings), 'payload_digest': diff.payload_digest,
        'prompt_version': PROMPT_VERSION, 'provider': settings.provider, 'model': settings.model,
        'from_snapshot': from_snapshot, 'to_snapshot': to_snapshot, 'baseline': diff.payload['baseline'],
        'reviewed_at': None, 'status': 'skipped', 'error_code': None, 'result': None,
        'input_chars': len(diff.text), 'elapsed_ms': 0,
    }
    if automatic and not settings.enabled:
        return {**record, 'error_code': 'review_disabled'}
    if not diff.has_substantive_changes:
        return {**record, 'error_code': 'review_no_changes'}
    if stop is not None and stop.is_set():
        return {**record, 'error_code': _STOPPED}
    try:
        guard_private_text(diff.text)
        if len(diff.text.encode()) > settings.max_input_chars:
            raise RouteRulesError('review_payload_rejected')
    except RouteRulesError:
        return {**record, 'status': 'failed', 'error_code': 'review_payload_rejected'}

    started = utc_now(now)
    token = uuid4().hex
    try:
        private_directory(folder, create=True)
        with private_lock(folder / 'review.lock'):
            if not refresh and (cached := cached_review(folder, diff, settings)) is not None:
                return {**cached, 'status': 'cached'}
            index = _read_index(folder)
            if stop is not None and stop.is_set():
                return {**record, 'error_code': _STOPPED}
            day, skipped = _reserve(index, record, settings, started, token, automatic=automatic,
                                    refresh=refresh, ignore_limit=ignore_limit)
            if skipped:
                return {**record, 'error_code': skipped}
            private_directory(folder / 'reviews', create=True)
            _write_json(folder / 'review-index.json', index)
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return {**record, 'status': 'failed', 'error_code': 'review_storage_error'}

    clock = monotonic()
    attempted = True
    try:
        result = validate_result(provider.review(json.loads(diff.text), timeout=settings.timeout_seconds, stop=stop))
    except ReviewError as error:
        record.update(status='skipped' if error.code == _STOPPED else 'failed', error_code=error.code)
        attempted = error.attempted
    except Exception:
        record.update(status='failed', error_code='review_provider_error')
    else:
        record.update(status='ok', result=result)
    record.update(reviewed_at=format_utc(now), elapsed_ms=round((monotonic() - clock) * 1000))
    try:
        with private_lock(folder / 'review.lock'):
            _complete(folder, record, token=token, started=started, day=day, attempted=attempted)
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return {**record, 'status': 'failed', 'error_code': 'review_storage_error', 'result': None}
    return record


def _file_credential(name):
    try:
        fd = open_nofollow(config_dir() / 'secrets.env', os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not private_owner_ok(info) or not private_mode_ok(info, ~0o600):
            raise OSError('review_credential_permissions')
        with os.fdopen(fd, encoding='utf-8', closefd=False) as source:
            return _secret_from_lines(name, source.read().splitlines())
    finally:
        os.close(fd)


def _credential():
    name = 'DEEPSEEK_API_KEY'
    if key := (os.environ.get(name) or '').strip():
        return key
    try:
        if key := (_file_credential(name) or '').strip():
            return key
    except (AttributeError, OSError, UnicodeError):
        raise ReviewError('review_credential_missing', attempted=False) from None
    try:
        if key := read_dsh_key():
            return key
    except QuotaSourceError:
        pass
    raise ReviewError('review_credential_missing', attempted=False)


class DshStrategyReviewer:
    """Use a fresh isolated DSH home with a single narrowly scoped tool."""

    name = 'dsh'

    def __init__(self, root: Path, model: str, *, runner=run_command):
        if model not in ('deepseek-flash', 'deepseek-v4-pro'):
            raise ReviewError('review_provider_unavailable', attempted=False)
        self.model = model
        self.folder = Path(root).resolve() / 'strategy'
        self.runner = runner

    def probe(self) -> str:
        self._turn({'schema': 'opena2a.strategy_diff.v1'}, timeout=15, probe=True)
        return 'strategy_review_harness_verified'

    def review(self, payload: dict, *, timeout: int, stop=None) -> dict:
        return self._turn(payload, timeout=timeout, stop=stop)

    def _turn(self, payload, *, timeout, stop=None, probe=False):
        text = compact_json(payload)
        if not probe:
            try:
                guard_private_text(text)
                if len(text.encode()) > 12000:
                    raise RouteRulesError('review_payload_rejected')
            except RouteRulesError:
                raise ReviewError('review_payload_rejected', attempted=False) from None
        key = None if probe else _credential()
        home = self.folder / 'review-dsh'
        attempted = False
        try:
            private_directory(self.folder, create=True)
            private_directory(home, create=True)
            with TemporaryDirectory(prefix='turn-', dir=home) as name:
                turn = Path(name)
                env = {
                    'PATH': os.environ.get('PATH', os.defpath), 'HOME': name, 'DSH_HOME': name,
                    'DSH_TELEMETRY_MODE': 'OFF', 'OPENA2A_STRATEGY_REVIEW_TURN': name,
                }
                require_version(self.runner, env, stop=stop)
                if probe:
                    env['OPENA2A_STRATEGY_REVIEW_PROBE'] = '1'
                else:
                    env['DEEPSEEK_API_KEY'] = key
                resources = files('opena2a').joinpath('data', 'strategy_review')
                patch = resources.joinpath('patch.yml').read_text(encoding='utf-8')
                atomic_private_text(turn / 'patch.yml', patch.replace('__STRATEGY_REVIEW_MODEL__', self.model))
                atomic_private_text(turn / 'harness.mjs', resources.joinpath('harness.mjs').read_text(encoding='utf-8'))
                atomic_private_text(turn / 'input.json', text)
                argv = ['dsh', '--profile', 'headless', '--patch', str(turn / 'patch.yml'),
                        '--json', 'opena2a-strategy-review']
                proof_path = turn / 'session.json'
                attempted = not probe
                try:
                    run_dsh(self.runner, argv, env, timeout=timeout, max_bytes=1024 * 1024, stop=stop)
                except CommandError as error:
                    if error.code != 'timeout':
                        attempted = attempted and proof_path.exists()
                    raise
                proof = _read_private(proof_path)
                if (proof is None or proof.get('ready') is not True
                        or not valid_session_id(proof.get('session_id'))):
                    raise ReviewError('review_provider_unavailable', attempted=attempted and proof is not None)
                if probe:
                    return None
                try:
                    return validate_result(_read_private(turn / 'review.json'))
                except (OSError, ValueError):
                    raise ReviewError('review_invalid_output') from None
        except CommandError as error:
            if error.code == 'stopped':
                raise ReviewError(_STOPPED, attempted=attempted) from None
            if not attempted or error.code == 'not_installed':
                raise ReviewError('review_provider_unavailable', attempted=False) from None
            code = 'review_timeout' if error.code == 'timeout' else 'review_provider_error'
            raise ReviewError(code) from None
        except ReviewError:
            raise
        except (OSError, ValueError):
            raise ReviewError('review_provider_unavailable', attempted=attempted) from None
