"""Read-only adapters to collect each agent CLI's available models into SQLite."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import tomllib
from typing import Any, Callable, NamedTuple

from .. import runner
from ..timeutil import format_utc

EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent')
EFFORT_ORDER = {effort: idx for idx, effort in enumerate(EFFORTS)}
AGENTS = ('antigravity', 'codex', 'claude', 'grok', 'cursor', 'dsh', 'opencode')
STATIC_AGENTS = frozenset({'claude', 'dsh'})
COMMAND_TIMEOUT = 30
_MODEL_TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}')
_PARAM_MODEL_TOKEN = re.compile(
    r'(?:[A-Za-z0-9][A-Za-z0-9_-]{0,31}/)?[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}'
    r'(?:\[[a-z0-9_]+=[A-Za-z0-9._-]+(?:,[a-z0-9_]+=[A-Za-z0-9._-]+)*\]|#[A-Za-z0-9._-]+)?'
)
_GROK_LINE_RE = re.compile(r'^\s*[-*]\s+(\S+)')
_STATIC_MODELS_PATH = Path(__file__).resolve().parents[1] / 'data' / 'static-models.toml'


class CliModel(NamedTuple):
    agent: str
    model: str
    effort: str | None
    cli_model_id: str


class InventoryError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def valid_model_id(value: object, *, allow_space: bool = False, allow_params: bool = False) -> bool:
    if not isinstance(value, str) or len(value) > 128:
        return False
    parts = value.split(' ') if allow_space else [value]
    pattern = _PARAM_MODEL_TOKEN if allow_params else _MODEL_TOKEN
    return all(pattern.fullmatch(part) for part in parts)


def _load_static_config() -> dict[str, Any]:
    with _STATIC_MODELS_PATH.open('rb') as fp:
        return tomllib.load(fp)


def parse_agy(text: str) -> list[CliModel]:
    """Parse tab-delimited `agy models` output."""
    models: list[CliModel] = []
    for line in text.splitlines():
        if '\t' not in line:
            continue
        raw_id = line.split('\t', 1)[0].strip()
        if not raw_id:
            continue
        if '-' in raw_id:
            prefix, suffix = raw_id.rsplit('-', 1)
            if suffix in EFFORTS and prefix:
                models.append(CliModel('antigravity', prefix, suffix, raw_id))
                continue
        models.append(CliModel('antigravity', raw_id, None, raw_id))
    return models


def parse_grok(text: str) -> list[CliModel]:
    """Parse `grok models` output and expand efforts from static-models.toml."""
    cfg = _load_static_config()
    efforts = list(cfg.get('grok', {}).get('efforts', ()))
    models: list[CliModel] = []
    seen: set[str] = set()
    for line in text.splitlines():
        match = _GROK_LINE_RE.match(line)
        if not match:
            continue
        raw_id = match.group(1).removesuffix('(default)').strip()
        if not raw_id or raw_id in ('default', 'auto') or raw_id in seen:
            continue
        seen.add(raw_id)
        if efforts:
            for effort in efforts:
                models.append(CliModel('grok', raw_id, effort, raw_id))
        else:
            models.append(CliModel('grok', raw_id, None, raw_id))
    return models


def parse_cursor(text: str) -> list[CliModel]:
    """Parse legacy `cursor-agent models` (`<id> - <name>`) or unified Grok Build 2.0 bullet output."""
    models: list[CliModel] = []
    for line in text.splitlines():
        stripped = line.strip()
        if ' - ' not in stripped:
            continue
        model_id = stripped.split(' - ', 1)[0].strip()
        if not model_id or ' ' in model_id or model_id in ('auto', 'default'):
            continue
        models.append(CliModel('cursor', model_id, None, model_id))
    if models:
        return models

    # Unified Grok Build 2.0 (`cursor-agent update --channel grok`) emits `grok models` bullet lines.
    cfg = _load_static_config()
    grok_efforts = list(cfg.get('grok', {}).get('efforts', ()))
    seen: set[str] = set()
    for line in text.splitlines():
        match = _GROK_LINE_RE.match(line)
        if not match:
            continue
        raw_id = match.group(1).removesuffix('(default)').strip()
        if not raw_id or raw_id in ('auto', 'default') or raw_id in seen:
            continue
        seen.add(raw_id)
        models.append(CliModel('cursor', raw_id, None, raw_id))
        # Preserve compatibility with effort-suffixed Cursor selectors like `cursor/grok-4.7-high`.
        if raw_id.startswith('grok-') and not any(raw_id.endswith(f'-{effort}') for effort in EFFORTS):
            for effort in grok_efforts:
                compat_id = f'{raw_id}-{effort}'
                if compat_id not in seen:
                    seen.add(compat_id)
                    models.append(CliModel('cursor', compat_id, None, f'{raw_id}[reasoning_effort={effort}]'))
    return models


def parse_opencode(text: str) -> list[CliModel]:
    """Parse `opencode models` output (`provider/model`), expanding configured efforts via `#variant`."""
    cfg = _load_static_config().get('opencode', {})
    provider_filter = cfg.get('provider')
    model_efforts = cfg.get('model_efforts', {})
    models: list[CliModel] = []
    for line in text.splitlines():
        raw_id = line.strip()
        if '/' not in raw_id or ' ' in raw_id:
            continue
        provider, model_name = raw_id.split('/', 1)
        if not provider or not model_name:
            continue
        if provider == provider_filter and model_name in model_efforts:
            for effort in model_efforts[model_name]:
                models.append(CliModel('opencode', model_name, effort, f'{raw_id}#{effort}'))
            continue
        models.append(CliModel('opencode', f'{provider}:{model_name}', None, raw_id))
    return models


def parse_codex_cache(obj: dict[str, Any]) -> list[CliModel]:
    """Parse the `models` array from `~/.codex/models_cache.json`, ignoring `identity`."""
    if not isinstance(obj, dict):
        return []
    raw_models = obj.get('models')
    if not isinstance(raw_models, list):
        return []
    models: list[CliModel] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        if item.get('visibility') != 'list':
            continue
        slug = item.get('slug')
        if not isinstance(slug, str) or not slug.strip():
            continue
        levels = item.get('supported_reasoning_levels')
        efforts: list[str] = []
        if isinstance(levels, list):
            for entry in levels:
                if isinstance(entry, dict) and isinstance(entry.get('effort'), str) and entry['effort']:
                    efforts.append(entry['effort'])
                elif isinstance(entry, str) and entry:
                    efforts.append(entry)
        if efforts:
            for effort in efforts:
                models.append(CliModel('codex', slug, effort, slug))
        else:
            models.append(CliModel('codex', slug, None, slug))
    return models


def static_models(agent: str) -> list[CliModel]:
    """Return statically configured models for agents without a read-only CLI list command."""
    cfg = _load_static_config()
    section = cfg.get(agent)
    if not isinstance(section, dict) or not isinstance(section.get('models'), list):
        raise InventoryError('unknown_agent')
    raw_models = section['models']
    efforts = section.get('efforts') or []
    result: list[CliModel] = []
    for model in raw_models:
        if efforts:
            for effort in efforts:
                result.append(CliModel(agent, model, effort, model))
        else:
            result.append(CliModel(agent, model, None, model))
    return result


def run_command(argv: list[str]) -> str:
    """Run a read-only CLI command with 30s timeout and DEVNULL stdin; never leak stdout in errors."""
    try:
        return runner.run_command(argv, timeout=COMMAND_TIMEOUT)
    except runner.CommandError as err:
        raise InventoryError(err.code) from None


def _read_codex_cache(cache_path: Path) -> tuple[str | None, list[CliModel]]:
    if not cache_path.is_file():
        raise InventoryError('not_found')
    try:
        raw = json.loads(cache_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise InventoryError('invalid_json') from None
    if not isinstance(raw, dict):
        raise InventoryError('invalid_json')
    # Only touch fetched_at and models; explicitly ignore identity or other fields.
    scoped = {
        'fetched_at': raw.get('fetched_at'),
        'models': raw.get('models'),
    }
    fetched_at = scoped['fetched_at'] if isinstance(scoped['fetched_at'], str) and scoped['fetched_at'] else None
    return fetched_at, parse_codex_cache(scoped)


def _collect_one(
    agent: str,
    runner: Callable[[list[str]], str],
    codex_cache_path: Path,
    default_observed_at: str,
) -> tuple[str, str, list[CliModel]]:
    if agent == 'antigravity':
        return 'cli:agy', default_observed_at, parse_agy(runner(['agy', 'models']))
    if agent == 'grok':
        return 'cli:grok', default_observed_at, parse_grok(runner(['grok', 'models']))
    if agent == 'cursor':
        return 'cli:cursor-agent', default_observed_at, parse_cursor(runner(['cursor-agent', 'models']))
    if agent == 'opencode':
        return 'cli:opencode', default_observed_at, parse_opencode(runner(['opencode', 'models']))
    if agent == 'codex':
        _, models = _read_codex_cache(codex_cache_path)
        return 'file:codex_cache', default_observed_at, models
    if agent in STATIC_AGENTS:
        return f'static:{agent}', default_observed_at, static_models(agent)
    raise InventoryError('unknown_agent')


def collect(
    conn: sqlite3.Connection,
    *,
    runner: Callable[[list[str]], str] = run_command,
    agents: list[str] | None = None,
    now: datetime | str | None = None,
    codex_cache_path: Path | None = None,
) -> dict[str, str]:
    """Collect model lists for the requested agents, isolating failures per agent."""
    target_agents = list(AGENTS) if agents is None else list(agents)
    for agent in target_agents:
        if agent not in AGENTS:
            raise InventoryError('unknown_agent')

    observed_at = format_utc(now)
    cache_path = codex_cache_path if codex_cache_path is not None else (Path.home() / '.codex' / 'models_cache.json')
    results: dict[str, str] = {}

    for agent in target_agents:
        source = f'agent:{agent}'
        run_observed_at = observed_at
        error_code: str | None = None
        try:
            source, run_observed_at, models = _collect_one(agent, runner, cache_path, observed_at)
            if not models:
                raise InventoryError('empty')
        except InventoryError as err:
            error_code = err.code
        except Exception:
            error_code = 'parse_error'

        if error_code is not None:
            with conn:
                conn.execute(
                    'INSERT INTO inventory_runs (agent, observed_at, ok, error, source) VALUES (?, ?, 0, ?, ?)',
                    (agent, run_observed_at, error_code, source),
                )
            results[agent] = error_code
            continue

        with conn:
            cur = conn.execute(
                'INSERT INTO inventory_runs (agent, observed_at, ok, error, source) VALUES (?, ?, 1, NULL, ?)',
                (agent, run_observed_at, source),
            )
            run_id = int(cur.lastrowid)
            conn.executemany(
                'INSERT INTO inventory_models (run_id, model, effort, cli_model_id) VALUES (?, ?, ?, ?)',
                [(run_id, m.model, m.effort, m.cli_model_id) for m in models],
            )
        results[agent] = 'ok'

    return results


def latest_inventory(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Return per-agent latest successful models along with any newer failure status."""
    agent_rows = conn.execute('SELECT DISTINCT agent FROM inventory_runs ORDER BY agent').fetchall()
    result: dict[str, dict[str, Any]] = {}
    for row in agent_rows:
        agent = row['agent']
        latest = conn.execute(
            'SELECT id, observed_at, ok, error FROM inventory_runs WHERE agent = ? ORDER BY id DESC LIMIT 1',
            (agent,),
        ).fetchone()
        ok_run = conn.execute(
            'SELECT id, observed_at, source FROM inventory_runs WHERE agent = ? AND ok = 1 ORDER BY id DESC LIMIT 1',
            (agent,),
        ).fetchone()

        models: list[CliModel] = []
        observed_at: str | None = None
        source: str | None = None
        if ok_run is not None:
            observed_at = ok_run['observed_at']
            source = ok_run['source']
            mrows = conn.execute(
                'SELECT model, effort, cli_model_id FROM inventory_models WHERE run_id = ? ORDER BY rowid',
                (ok_run['id'],),
            ).fetchall()
            models = [
                CliModel(agent, mr['model'], mr['effort'], mr['cli_model_id'])
                for mr in mrows
            ]

        last_error: str | None = None
        last_error_at: str | None = None
        if latest is not None and not latest['ok']:
            last_error = latest['error']
            last_error_at = latest['observed_at']

        result[agent] = {
            'models': models,
            'observed_at': observed_at,
            'source': source,
            'last_error': last_error,
            'last_error_at': last_error_at,
        }
    return result
