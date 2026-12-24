# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Adapter registry and auto-detection for multi-agent sessions."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional, Type, Union

from opena2a.sessions.antigravity import AntigravityAdapter
from opena2a.sessions.base import BaseSessionAdapter
from opena2a.sessions.claude_code import ClaudeCodeAdapter
from opena2a.sessions.codex import CodexAdapter
from opena2a.sessions.cursor import CursorAdapter
from opena2a.sessions.grok import GrokAdapter

_ADAPTER_REGISTRY: Dict[str, Type[BaseSessionAdapter]] = {
    "antigravity": AntigravityAdapter,
    "claude": ClaudeCodeAdapter,
    "claude-code": ClaudeCodeAdapter,
    "claudecode": ClaudeCodeAdapter,
    "codex": CodexAdapter,
    "cursor": CursorAdapter,
    "grok": GrokAdapter,
}


def get_adapter(name: str) -> BaseSessionAdapter:
    """Retrieve an adapter instance by provider name."""
    clean_name = name.strip().lower().replace("_", "-")
    cls = _ADAPTER_REGISTRY.get(clean_name)
    if not cls:
        valid = ", ".join(sorted(_ADAPTER_REGISTRY.keys()))
        raise ValueError(f"Unknown provider '{name}'. Supported providers: {valid}")
    return cls()


def detect_adapter(path_or_id: Union[str, Path]) -> BaseSessionAdapter:
    """Auto-detect appropriate adapter based on file paths or IDs."""
    p = Path(path_or_id).expanduser()
    s = str(path_or_id).lower()

    # 1. Antigravity clues
    if "antigravity" in s or "brain" in s or (p.is_dir() and (p / ".system_generated").is_dir()):
        return AntigravityAdapter()
    if p.name in ("transcript.jsonl", "transcript_full.jsonl"):
        return AntigravityAdapter()

    # 2. Grok / Grok Build 2.0 agent-host clues (must precede generic `projects` check for Claude Code)
    if "grok" in s or "agent-host" in s:
        return GrokAdapter()

    # 3. Cursor clues
    if "cursor" in s or (p.is_dir() and (p / "store.db").is_file()) or p.name == "store.db":
        return CursorAdapter()

    # 4. Claude Code clues
    if "claude" in s or (p.is_file() and "projects" in str(p.parent)):
        return ClaudeCodeAdapter()

    # 5. Codex clues
    if "codex" in s or "rollout-" in p.name:
        return CodexAdapter()

    # Check ~/.gemini/antigravity-cli/brain/<id>
    brain_dir = Path("~/.gemini/antigravity-cli/brain").expanduser() / str(path_or_id).strip()
    if brain_dir.is_dir():
        return AntigravityAdapter()

    # Live Grok session id under ~/.grok/sessions/<cwd>/<id>/
    if not p.exists():
        try:
            GrokAdapter()._resolve_file(path_or_id)
        except FileNotFoundError:
            pass
        else:
            return GrokAdapter()

    # Default fallback to Antigravity if ambiguous UUID
    return AntigravityAdapter()


__all__ = [
    "AntigravityAdapter",
    "BaseSessionAdapter",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "CursorAdapter",
    "GrokAdapter",
    "detect_adapter",
    "get_adapter",
]
