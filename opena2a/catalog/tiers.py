"""Tier boundary rules and Pareto knee detection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib
from typing import Any

from .inventory import EFFORTS

_EPS = 1e-9
_EFFORT_ORDER = {name: idx for idx, name in enumerate(EFFORTS)}


@dataclass(frozen=True)
class TierRule:
    id: str
    min: float | None = None


@dataclass(frozen=True)
class TierRules:
    scale: str
    tiers: tuple[TierRule, ...]
    knee_min_gain: float
    knee_min_cost_increase: float
    stale_aa_days: int
    stale_inventory_days: int


def load_tier_rules(path: Path) -> TierRules:
    """Load tier thresholds, knee parameters, and staleness thresholds from TOML."""
    with Path(path).open('rb') as fp:
        data = tomllib.load(fp)
    if data.get('schema_version') != 1:
        raise ValueError(f'Unsupported tiers schema_version in {path}')
    tiers = tuple(
        TierRule(
            id=str(item['id']),
            min=float(item['min']) if 'min' in item else None,
        )
        for item in data['tiers']
    )
    knee = data['knee']
    stale = data['stale_days']
    return TierRules(
        scale=str(data['scale']),
        tiers=tiers,
        knee_min_gain=float(knee['min_gain']),
        knee_min_cost_increase=float(knee['min_cost_increase']),
        stale_aa_days=int(stale['aa']),
        stale_inventory_days=int(stale['inventory']),
    )


def tier_for(ii: float | None, rules: TierRules) -> str:
    """Compute tier id for an AA intelligence index value using non-overlapping lower bounds."""
    if ii is None:
        return 'unknown'
    for tier in rules.tiers:
        if tier.min is None or ii >= tier.min:
            return tier.id
    return 'unknown'


def knee_flags(rows: list[dict[str, Any]], rules: TierRules) -> set[tuple[str, str, str | None]]:
    """Flag higher-effort combos with tiny intelligence gain and sharp cost increase."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        if row.get('ii') is None or row.get('cost_per_task') is None:
            continue
        effort = row.get('effort')
        if effort not in _EFFORT_ORDER:
            continue
        groups.setdefault((row['agent'], row['model']), []).append(row)

    flagged: set[tuple[str, str, str | None]] = set()
    for (agent, model), group in groups.items():
        group.sort(key=lambda r: _EFFORT_ORDER[r['effort']])
        last_kept: dict[str, Any] | None = None
        for row in group:
            if last_kept is None:
                last_kept = row
                continue
            gain = float(row['ii']) - float(last_kept['ii'])
            prev_cost = float(last_kept['cost_per_task'])
            curr_cost = float(row['cost_per_task'])
            if prev_cost > 0:
                cost_inc = (curr_cost - prev_cost) / prev_cost
            else:
                cost_inc = float('inf') if curr_cost > 0 else 0.0
            if gain < rules.knee_min_gain - _EPS and cost_inc >= rules.knee_min_cost_increase - _EPS:
                flagged.add((agent, model, row['effort']))
            else:
                last_kept = row
    return flagged
