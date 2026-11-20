# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Data models for session distillation and normalized agent trajectories.

Pure-Python deterministic data structures with strong typing.
Zero external dependencies.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class TurnRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


@dataclass
class ToolCallRecord:
    """Record of a tool call executed during a turn."""

    tool_name: str
    tool_args: Dict[str, Any] = field(default_factory=dict)
    call_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ToolCallRecord:
        return cls(
            tool_name=str(data.get("tool_name", "")),
            tool_args=dict(data.get("tool_args", {})),
            call_id=data.get("call_id"),
        )


@dataclass
class ToolResultRecord:
    """Record of tool output/result corresponding to a tool call."""

    tool_name: Optional[str] = None
    content: str = ""
    status: str = "success"
    call_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ToolResultRecord:
        return cls(
            tool_name=data.get("tool_name"),
            content=str(data.get("content", "")),
            status=str(data.get("status", "success")),
            call_id=data.get("call_id"),
        )


@dataclass
class UnifiedTurn:
    """Normalized turn representation across all Agent providers.

    Guarantees deterministic sorting, filtering, and state machine analysis.
    """

    turn_id: str
    session_id: str
    timestamp: str  # ISO 8601 or normalized string
    role: TurnRole
    content: str = ""
    raw_content: Optional[str] = None
    tool_calls: List[ToolCallRecord] = field(default_factory=list)
    tool_results: List[ToolResultRecord] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "timestamp": self.timestamp,
            "role": self.role.value if isinstance(self.role, TurnRole) else str(self.role),
            "content": self.content,
            "raw_content": self.raw_content,
            "tool_calls": [tc.to_dict() for tc in self.tool_calls],
            "tool_results": [tr.to_dict() for tr in self.tool_results],
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> UnifiedTurn:
        raw_role = data.get("role", "user")
        try:
            role = TurnRole(raw_role)
        except ValueError:
            role = TurnRole.USER

        return cls(
            turn_id=str(data.get("turn_id", "")),
            session_id=str(data.get("session_id", "")),
            timestamp=str(data.get("timestamp", "")),
            role=role,
            content=str(data.get("content", "")),
            raw_content=data.get("raw_content"),
            tool_calls=[ToolCallRecord.from_dict(tc) for tc in data.get("tool_calls", [])],
            tool_results=[ToolResultRecord.from_dict(tr) for tr in data.get("tool_results", [])],
            metadata=dict(data.get("metadata", {})),
        )
