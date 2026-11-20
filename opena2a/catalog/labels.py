"""Load, validate, resolve, and audit-track model labels, defaults, and specialties."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
import tomllib
from typing import Any

VALID_VALUES = frozenset({'forbidden', 'discouraged', 'recommended'})
VALID_REASONS = frozenset({'lazy', 'cache-miss', 'overpriced', 'knee', 'superseded', 'other'})
VALID_SOURCES = frozenset({'human', 'measured', 'aa'})
_STATUS_PRIORITY = ('forbidden', 'discouraged', 'recommended')
_LABEL_KEYS = frozenset({
    'id', 'agent', 'model', 'effort', 'value', 'reason',
    'evidence', 'source', 'set_by', 'set_at', 'premise', 'expires',
})
_DEFAULT_KEYS = frozenset({'agent', 'model', 'effort'})
_SPECIALTY_KEYS = frozenset({'agent', 'model', 'tags'})


class LabelError(Exception):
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
class Label:
    id: str
    agent: str
    model: str
    effort: str | None
    value: str
    reason: str
    evidence: str
    source: str
    set_by: str
    set_at: date
    premise: str
    expires: date | None = None


@dataclass(frozen=True)
class LabelSet:
    labels: tuple[Label, ...]
    defaults: frozenset[tuple[str, str, str]]
    specialties: dict[tuple[str, str], tuple[str, ...]]


@dataclass(frozen=True)
class Resolution:
    status: str
    applied: tuple[Label, ...]
    expired: tuple[Label, ...]
    is_default: bool
    specialty: tuple[str, ...]


def _is_date(val: Any) -> bool:
    return isinstance(val, date) and not isinstance(val, datetime)


def _req_str(item: dict[str, Any], key: str, path: Path, idx: int) -> str:
    val = item.get(key)
    if not isinstance(val, str) or not val.strip():
        raise LabelError('field', path, idx)
    return val


def _opt_str(item: dict[str, Any], key: str, path: Path, idx: int) -> str | None:
    if key not in item:
        return None
    val = item[key]
    if not isinstance(val, str) or not val.strip():
        raise LabelError('field', path, idx)
    return val


def _parse_label(item: Any, path: Path, idx: int) -> Label:
    if not isinstance(item, dict):
        raise LabelError('field', path, idx)
    if set(item.keys()) - _LABEL_KEYS:
        raise LabelError('field', path, idx)
    label_id = _req_str(item, 'id', path, idx)
    agent = _req_str(item, 'agent', path, idx)
    model = _req_str(item, 'model', path, idx)
    effort = _opt_str(item, 'effort', path, idx)

    value = item.get('value')
    if not isinstance(value, str):
        raise LabelError('field', path, idx)
    if value not in VALID_VALUES:
        raise LabelError('value', path, idx)

    reason = item.get('reason')
    if not isinstance(reason, str):
        raise LabelError('field', path, idx)
    if reason not in VALID_REASONS:
        raise LabelError('reason', path, idx)

    source = item.get('source')
    if not isinstance(source, str):
        raise LabelError('field', path, idx)
    if source not in VALID_SOURCES:
        raise LabelError('source', path, idx)

    evidence = _req_str(item, 'evidence', path, idx)
    set_by = _req_str(item, 'set_by', path, idx)
    premise = _req_str(item, 'premise', path, idx)

    set_at = item.get('set_at')
    if not _is_date(set_at):
        raise LabelError('field', path, idx)

    expires = item.get('expires')
    if expires is not None and not _is_date(expires):
        raise LabelError('field', path, idx)

    return Label(
        id=label_id,
        agent=agent,
        model=model,
        effort=effort,
        value=value,
        reason=reason,
        evidence=evidence,
        source=source,
        set_by=set_by,
        set_at=set_at,
        premise=premise,
        expires=expires,
    )


def load_labels(paths: list[Path]) -> LabelSet:
    """Load and merge label TOML files in order; later files override labels with the same id."""
    by_id: dict[str, Label] = {}
    defaults_by_model: dict[tuple[str, str], str] = {}
    specialties: dict[tuple[str, str], list[str]] = {}

    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_file():
            continue
        try:
            with path.open('rb') as fp:
                data = tomllib.load(fp)
        except (OSError, tomllib.TOMLDecodeError):
            raise LabelError('toml', path, None) from None

        if not isinstance(data, dict):
            raise LabelError('toml', path, None)

        ver = data.get('schema_version')
        if isinstance(ver, bool) or ver != 1:
            raise LabelError('schema_version', path, None)

        raw_labels = data.get('labels', [])
        if not isinstance(raw_labels, list):
            raise LabelError('field', path, None)
        for idx, item in enumerate(raw_labels):
            label = _parse_label(item, path, idx)
            by_id[label.id] = label

        raw_defaults = data.get('defaults', [])
        if not isinstance(raw_defaults, list):
            raise LabelError('field', path, None)
        file_defaults: set[tuple[str, str]] = set()
        for idx, item in enumerate(raw_defaults):
            if not isinstance(item, dict) or (set(item.keys()) - _DEFAULT_KEYS):
                raise LabelError('field', path, idx)
            agent = _req_str(item, 'agent', path, idx)
            model = _req_str(item, 'model', path, idx)
            effort = _req_str(item, 'effort', path, idx)
            key = (agent, model)
            if key in file_defaults:
                raise LabelError('duplicate_default', path, idx)
            file_defaults.add(key)
            defaults_by_model[key] = effort

        raw_specialties = data.get('specialties', [])
        if not isinstance(raw_specialties, list):
            raise LabelError('field', path, None)
        for idx, item in enumerate(raw_specialties):
            if not isinstance(item, dict) or (set(item.keys()) - _SPECIALTY_KEYS):
                raise LabelError('field', path, idx)
            agent = _req_str(item, 'agent', path, idx)
            model = _req_str(item, 'model', path, idx)
            tags = item.get('tags')
            if not isinstance(tags, list) or not tags or not all(isinstance(t, str) and t.strip() for t in tags):
                raise LabelError('field', path, idx)
            bucket = specialties.setdefault((agent, model), [])
            for tag in tags:
                if tag not in bucket:
                    bucket.append(tag)

    defaults = frozenset((agent, model, effort) for (agent, model), effort in defaults_by_model.items())
    frozen_specialties = {k: tuple(v) for k, v in specialties.items()}
    return LabelSet(
        labels=tuple(by_id.values()),
        defaults=defaults,
        specialties=frozen_specialties,
    )


def resolve(
    ls: LabelSet,
    agent: str,
    model: str,
    effort: str | None,
    today: date,
) -> Resolution:
    """Resolve effective status, applied/expired labels, default flag, and specialty for a combo."""
    applied: list[Label] = []
    expired: list[Label] = []
    for label in ls.labels:
        if label.agent != agent or label.model != model:
            continue
        if label.effort is not None and label.effort != effort:
            continue
        if label.expires is not None and label.expires < today:
            expired.append(label)
        else:
            applied.append(label)

    applied_values = {label.value for label in applied}
    status = 'unlabeled'
    for candidate in _STATUS_PRIORITY:
        if candidate in applied_values:
            status = candidate
            break

    is_default = effort is not None and (agent, model, effort) in ls.defaults
    specialty = ls.specialties.get((agent, model), ())
    return Resolution(
        status=status,
        applied=tuple(applied),
        expired=tuple(expired),
        is_default=is_default,
        specialty=specialty,
    )


def _label_payload(label: Label) -> str:
    data = {
        'id': label.id,
        'agent': label.agent,
        'model': label.model,
        'effort': label.effort,
        'value': label.value,
        'reason': label.reason,
        'evidence': label.evidence,
        'source': label.source,
        'set_by': label.set_by,
        'set_at': label.set_at.isoformat(),
        'premise': label.premise,
        'expires': label.expires.isoformat() if label.expires is not None else None,
    }
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def sync_history(conn: sqlite3.Connection, ls: LabelSet, now: str) -> int:
    """Record newly added, changed, or removed labels in label_history; return rows written."""
    latest_rows = conn.execute(
        """
        SELECT lh.label_key, lh.change, lh.payload
        FROM label_history lh
        INNER JOIN (
            SELECT label_key, MAX(id) AS max_id
            FROM label_history
            GROUP BY label_key
        ) latest ON lh.id = latest.max_id
        """
    ).fetchall()
    latest_by_key = {row['label_key']: (row['change'], row['payload']) for row in latest_rows}

    to_insert: list[tuple[str, str, str, str]] = []
    current_ids: set[str] = set()
    for label in ls.labels:
        current_ids.add(label.id)
        payload = _label_payload(label)
        prev = latest_by_key.get(label.id)
        if prev is None or prev[0] != 'set' or prev[1] != payload:
            to_insert.append((label.id, 'set', payload, now))

    for key, (change, payload) in sorted(latest_by_key.items()):
        if change == 'set' and key not in current_ids:
            to_insert.append((key, 'removed', payload, now))

    if not to_insert:
        return 0

    with conn:
        conn.executemany(
            'INSERT INTO label_history (label_key, change, payload, changed_at) VALUES (?, ?, ?, ?)',
            to_insert,
        )
    return len(to_insert)
