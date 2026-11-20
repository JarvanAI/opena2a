"""Read just the latest Codex token-count rate limit event."""

from dataclasses import dataclass, field
import json
from pathlib import Path

from ..timeutil import from_epoch, parse_iso, utc_now
from .model import period_for_minutes, valid_percent


@dataclass
class CodexLogLimits:
    observed_at: str
    plan_type: str | None
    windows: list[tuple[str, float, str | None]]
    warnings: list[str] = field(default_factory=list, compare=False)


def _parse_line(line: str) -> CodexLogLimits | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get('type') != 'event_msg':
        return None
    payload = event.get('payload')
    if not isinstance(payload, dict) or payload.get('type') != 'token_count':
        return None
    limits = payload.get('rate_limits')
    if not isinstance(limits, dict):
        return None
    try:
        observed = parse_iso(event.get('timestamp'))
    except (ValueError, OverflowError):
        return None

    plan = limits.get('plan_type')
    result = CodexLogLimits(observed, plan if isinstance(plan, str) else None, [])
    for key in ('primary', 'secondary'):
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        period = period_for_minutes(window.get('window_minutes'))
        if period is None:
            result.warnings.append('window_unknown')
            continue
        used = window.get('used_percent')
        if not valid_percent(used):
            result.warnings.append('percent_out_of_range')
            continue
        reset = window.get('resets_at')
        try:
            if reset is not None and type(reset) not in (int, float):
                raise ValueError
            resets_at = from_epoch(reset, millis=False) if reset is not None else None
        except (ValueError, OverflowError, OSError):
            result.warnings.append('codex_log_invalid_time')
            continue
        result.windows.append((period, float(used), resets_at))
    return result


def latest_codex_log_limits(
    sessions_dir: Path, now: str, *, max_age_hours: int = 24,
) -> CodexLogLimits | None:
    cutoff = utc_now(now).timestamp() - max_age_hours * 3600
    candidates = []
    for path in sessions_dir.rglob('*.jsonl'):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            modified = path.stat().st_mtime
        except OSError:
            continue
        if modified >= cutoff:
            candidates.append((modified, path))

    for _, path in sorted(candidates, reverse=True):
        latest = None
        try:
            with path.open(encoding='utf-8', errors='replace') as session:
                for line in session:
                    parsed = _parse_line(line)
                    if parsed is not None:
                        latest = parsed
        except OSError:
            continue
        if latest is not None:
            return latest
    return None
