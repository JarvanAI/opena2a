"""Names and receipts shared with OpenA2A dispatch."""

from dataclasses import dataclass


_TO_COSPAN = dict(antigravity='agy', codex='codex', claude='claude', dsh='dsh', grok='grok')
_FROM_COSPAN = {target: agent for agent, target in _TO_COSPAN.items()}


def to_cospan_target(agent: str) -> str:
    return _TO_COSPAN[agent]


def from_cospan_target(target: str) -> str:
    return _FROM_COSPAN[target]


@dataclass(frozen=True)
class SubagentReceipt:
    backend: str
    job_id: str
    agent: str
    model: str | None
    effort: str | None
    cwd: str
    started_at: str
    trajectory_path: str | None
