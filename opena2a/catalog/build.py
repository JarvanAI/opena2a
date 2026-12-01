"""Combine local inventory, AA snapshot facts, mappings, labels, and tier rules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
import tomllib
from typing import Any

from ..paths import config_dir
from .aa import latest_snapshot
from .inventory import AGENTS, EFFORTS, EFFORT_ORDER, STATIC_AGENTS, latest_inventory
from .labels import LabelSet, resolve, sync_history
from .tiers import TierRules, knee_flags, tier_for

_AGENT_ORDER = {agent: idx for idx, agent in enumerate(AGENTS)}
VALID_POOLS = frozenset({'gemini', 'claude-gpt', 'cursor-models', 'other', 'default'})
_MAPPING_KEYS = frozenset({'agent', 'model', 'effort', 'aa_slug', 'pool'})


class MappingError(ValueError):
    def __init__(self, code: str, path: Path | None = None, index: int | None = None):
        parts = [code]
        if path is not None:
            parts.append(str(path))
        if index is not None:
            parts.append(f'index={index}')
        super().__init__(': '.join(parts))
        self.code = code
        self.path = path
        self.index = index


@dataclass(frozen=True)
class Catalog:
    rows: list[dict[str, Any]]
    warnings: list[str]
    aa_meta: dict[str, Any] | None
    inventory_meta: dict[str, dict[str, Any]]


_DATA_DIR = Path(__file__).resolve().parents[1] / 'data'


def default_mapping_paths(data_dir: Path | None = None) -> list[Path]:
    """Return shipped aa-map.toml followed by the optional user override path."""
    base = Path(data_dir) if data_dir is not None else _DATA_DIR
    return [base / 'aa-map.toml', config_dir() / 'aa-map.toml']


def _load_mapping_file(file_path: Path) -> list[dict[str, Any]]:
    try:
        with file_path.open('rb') as fp:
            data = tomllib.load(fp)
    except (OSError, tomllib.TOMLDecodeError):
        raise MappingError('toml', file_path, None) from None

    if not isinstance(data, dict):
        raise MappingError('toml', file_path, None)
    ver = data.get('schema_version')
    if isinstance(ver, bool) or ver != 1:
        raise MappingError('schema_version', file_path, None)
    entries = data.get('entries', [])
    if not isinstance(entries, list):
        raise MappingError('field', file_path, None)

    validated: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str | None]] = set()
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict) or (set(entry.keys()) - _MAPPING_KEYS):
            raise MappingError('field', file_path, idx)
        agent = entry.get('agent')
        model = entry.get('model')
        pool = entry.get('pool')
        if not isinstance(agent, str) or not agent.strip():
            raise MappingError('field', file_path, idx)
        if not isinstance(model, str) or not model.strip():
            raise MappingError('field', file_path, idx)
        if not isinstance(pool, str) or not pool.strip():
            raise MappingError('field', file_path, idx)
        if agent not in AGENTS:
            raise MappingError('agent', file_path, idx)
        if 'effort' in entry:
            effort = entry['effort']
            if not isinstance(effort, str) or effort not in EFFORTS:
                raise MappingError('effort', file_path, idx)
        else:
            effort = None
        if pool not in VALID_POOLS:
            raise MappingError('pool', file_path, idx)
        if 'aa_slug' in entry:
            slug = entry['aa_slug']
            if not isinstance(slug, str) or not slug.strip():
                raise MappingError('field', file_path, idx)
        key = (agent, model, effort)
        if key in seen_keys:
            raise MappingError('duplicate', file_path, idx)
        seen_keys.add(key)
        validated.append(dict(entry))
    return validated


def load_mapping(paths: Path | str | Sequence[Path | str]) -> list[dict[str, Any]]:
    """Load and validate combo-to-AA-slug mapping entries; later files override earlier keys."""
    if isinstance(paths, (Path, str)):
        return _load_mapping_file(Path(paths))
    path_list = [Path(p) for p in paths]
    if not path_list:
        return []
    merged: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    for index, file_path in enumerate(path_list):
        if index > 0 and not file_path.exists():
            continue
        for entry in _load_mapping_file(file_path):
            key = (entry['agent'], entry['model'], entry.get('effort'))
            merged[key] = entry
    return list(merged.values())


def _parse_iso_date(value: str) -> date | None:
    try:
        dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.date()
    except ValueError:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None


def _add_warning(warnings: list[str], seen: set[str], msg: str) -> None:
    if msg not in seen:
        seen.add(msg)
        warnings.append(msg)


def build_catalog(
    conn: sqlite3.Connection,
    *,
    labels: LabelSet,
    mapping: list[dict[str, Any]],
    rules: TierRules,
    today: date,
    include_unmapped: bool = False,
    record_label_history: bool = True,
) -> Catalog:
    """Build the current model catalog on the fly from SQLite facts, mappings, and labels."""
    if record_label_history:
        sync_history(conn, labels, today.isoformat())

    warnings: list[str] = []
    seen_warnings: set[str] = set()

    snap = latest_snapshot(conn)
    if snap is None:
        aa_meta: dict[str, Any] | None = None
        aa_models: dict[str, dict[str, Any]] = {}
        _add_warning(warnings, seen_warnings, 'aa_snapshot_missing')
    else:
        aa_meta, aa_models = snap
        fetched_date = _parse_iso_date(aa_meta['fetched_at'])
        if fetched_date is not None:
            age_days = (today - fetched_date).days
            if age_days > rules.stale_aa_days:
                _add_warning(warnings, seen_warnings, f'aa_snapshot_stale:{age_days}')

    inv = latest_inventory(conn)
    inventory_meta: dict[str, dict[str, Any]] = {}
    all_models = []
    observed_combos: set[tuple[str, str, str | None]] = set()
    observed_models: set[tuple[str, str]] = set()

    for agent in sorted(inv.keys(), key=lambda a: (_AGENT_ORDER.get(a, 999), a)):
        info = inv[agent]
        models = info['models']
        inventory_meta[agent] = {
            'observed_at': info['observed_at'],
            'model_count': len(models),
            'last_error': info['last_error'],
            'last_error_at': info['last_error_at'],
        }
        if info['last_error']:
            _add_warning(warnings, seen_warnings, f'inventory_failed:{agent}:{info["last_error"]}')
        is_static = (info.get('source') or '').startswith('static:') or agent in STATIC_AGENTS
        if info['observed_at'] and not is_static:
            obs_date = _parse_iso_date(info['observed_at'])
            if obs_date is not None:
                age_days = (today - obs_date).days
                if age_days > rules.stale_inventory_days:
                    _add_warning(warnings, seen_warnings, f'inventory_stale:{agent}:{age_days}')
        for m in models:
            all_models.append(m)
            observed_combos.add((m.agent, m.model, m.effort))
            observed_models.add((m.agent, m.model))

    for label in labels.labels:
        if label.expires is not None and label.expires < today:
            _add_warning(warnings, seen_warnings, f'label_expired:{label.id}')
        if label.effort is None:
            known = (label.agent, label.model) in observed_models
        else:
            known = (label.agent, label.model, label.effort) in observed_combos
        if not known:
            _add_warning(warnings, seen_warnings, f'label_target_unknown:{label.id}')

    for agent, model, effort in sorted(labels.defaults):
        if (agent, model, effort) not in observed_combos:
            _add_warning(warnings, seen_warnings, f'default_target_unknown:{agent}/{model}/{effort}')

    for agent, model in sorted(labels.specialties):
        if (agent, model) not in observed_models:
            _add_warning(warnings, seen_warnings, f'specialty_target_unknown:{agent}/{model}')

    map_by_key: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    for entry in mapping:
        key = (entry['agent'], entry['model'], entry.get('effort'))
        map_by_key[key] = entry

    all_models.sort(
        key=lambda m: (
            _AGENT_ORDER.get(m.agent, 999),
            m.agent,
            m.model,
            EFFORT_ORDER.get(m.effort, -1) if m.effort is not None else -1,
            m.cli_model_id,
        )
    )

    rows: list[dict[str, Any]] = []
    for m in all_models:
        row_flags: list[str] = []
        entry = map_by_key.get((m.agent, m.model, m.effort))
        if entry is None:
            if not include_unmapped:
                continue
            pool = None
            aa_slug = None
            aa_fact = None
            tier = 'unmapped'
        else:
            pool = entry.get('pool')
            aa_slug = entry.get('aa_slug')
            if aa_slug:
                aa_fact = aa_models.get(aa_slug)
                if aa_fact is None:
                    if aa_meta is not None:
                        _add_warning(warnings, seen_warnings, f'aa_slug_missing:{aa_slug}')
                    tier = 'unknown'
                else:
                    tier = tier_for(aa_fact['ii'], rules)
                    if aa_fact['ii'] is None:
                        row_flags.append('no_aa_score')
            else:
                aa_fact = None
                tier = 'unknown'
                row_flags.append('no_aa_entry')

        res = resolve(labels, m.agent, m.model, m.effort, today)

        rows.append(
            {
                'agent': m.agent,
                'model': m.model,
                'effort': m.effort,
                'cli_model_id': m.cli_model_id,
                'pool': pool,
                'aa_slug': aa_slug,
                'tier': tier,
                'ii': aa_fact['ii'] if aa_fact else None,
                'cost_per_task': aa_fact['cost_per_task'] if aa_fact else None,
                'price_in': aa_fact['price_in'] if aa_fact else None,
                'price_out': aa_fact['price_out'] if aa_fact else None,
                'tok_per_sec': aa_fact['tok_per_sec'] if aa_fact else None,
                'ttft_s': aa_fact['ttft_s'] if aa_fact else None,
                'status': res.status,
                'is_default': res.is_default,
                'specialty': list(res.specialty),
                'flags': row_flags,
                'labels': [
                    {
                        'id': l.id,
                        'value': l.value,
                        'reason': l.reason,
                        'source': l.source,
                        'evidence': l.evidence,
                    }
                    for l in res.applied
                ],
                'facts_as_of': aa_meta['fetched_at'] if (aa_fact and aa_meta) else None,
            }
        )

    knees = knee_flags(rows, rules)
    for row in rows:
        if (row['agent'], row['model'], row['effort']) in knees:
            row['flags'].append('knee')

    return Catalog(
        rows=rows,
        warnings=warnings,
        aa_meta=aa_meta,
        inventory_meta=inventory_meta,
    )
