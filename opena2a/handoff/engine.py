# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Central programmatic distillation engine orchestrating adapters and core modules."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Union

from opena2a.sessions import BaseSessionAdapter, detect_adapter, get_adapter
from opena2a.sessions.claude_branch_reader import _report_identity
from opena2a.handoff.core.anchor_engine import AnchorEngine
from opena2a.handoff.core.noise_filter import NoiseFilter
from opena2a.handoff.core.state_machine import DecisionStateMachine
from opena2a.handoff.models import DistillationResult, TurnRole, UnifiedTurn


def is_agent_report(turn: UnifiedTurn) -> bool:
    """True when a user-channel turn carries an agent/subagent notification report."""
    if turn.role != TurnRole.USER or turn.metadata.get("compaction"):
        return False
    origin = turn.metadata.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind == "human":
        return False
    return kind == "task-notification" or (turn.content or "").lstrip().startswith(
        ("<task-notification>", "<teammate-message", "[AO-A2A:")
    )


def _deduplicate_reports(turns: List[UnifiedTurn]) -> tuple:
    """Drop duplicate <task-notification> deliveries that share both IDs and body."""
    unique: List[UnifiedTurn] = []
    seen = set()
    duplicates = 0
    saved = 0
    for turn in turns:
        key = _report_identity(turn.content or "") if is_agent_report(turn) else None
        if key and key in seen:
            duplicates += 1
            saved += len(turn.content or "")
            continue
        if key:
            seen.add(key)
        unique.append(turn)
    return unique, duplicates, saved


def _summary_replaces_replies(turns: List[UnifiedTurn]) -> tuple:
    """Drop the earlier replies that the latest readable compaction summary restates.

    User messages stay, and so do replies the provider kept verbatim at that
    compaction. Returns the kept turns and how many replies were dropped.
    """
    marks = [index for index, turn in enumerate(turns) if turn.metadata.get("compaction")]
    if not marks or turns[marks[-1]].metadata.get("summary_unreadable"):
        return turns, 0
    cut = marks[-1]
    earlier = [
        turn for turn in turns[:cut]
        if turn.role != TurnRole.ASSISTANT or turn.metadata.get("preserved")
    ]
    return earlier + turns[cut:], cut - len(earlier)


class DistillationEngine:
    """Zero-LLM deterministic distillation engine."""

    def __init__(
        self,
        noise_filter: Optional[NoiseFilter] = None,
        state_machine: Optional[DecisionStateMachine] = None,
        anchor_engine: Optional[AnchorEngine] = None,
    ) -> None:
        self.noise_filter = noise_filter or NoiseFilter()
        self.state_machine = state_machine or DecisionStateMachine()
        self.anchor_engine = anchor_engine or AnchorEngine()

    def distill(
        self,
        path_or_id: Union[str, Path],
        provider: Optional[str] = None,
    ) -> DistillationResult:
        """Run the complete distillation pipeline on a session.

        Args:
            path_or_id: File path, directory, or session ID.
            provider: Optional provider name ('antigravity', 'claude-code', 'codex', 'cursor', 'grok').
                      If omitted, automatically detected.

        Returns:
            DistillationResult containing cleaned turns, decisions, anchors, and anti-patterns.
        """
        started = time.perf_counter()
        adapter, session_id, raw_turns, cleaned_turns, filter_stats, _ = self._load_dialogue(
            path_or_id, provider
        )
        raw_count = len(raw_turns)
        # A compaction summary restates dialogue that is already in the
        # transcript, and unverified queue records may never have executed;
        # decisions and evidence come only from executed original turns.
        source_turns = [
            t for t in cleaned_turns
            if not t.metadata.get("compaction") and not t.metadata.get("queued")
        ]

        # 4. FSM Decision extraction & Latest-Wins arbitration
        fsm = DecisionStateMachine()
        decisions, anti_patterns = fsm.run(source_turns)

        # 5. Reverse endpoint anchoring & causal chain backfill
        anchors, open_tasks = self.anchor_engine.analyze(source_turns, decisions)

        metrics: Dict[str, Any] = {
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
            "raw_turns_count": raw_count,
            "cleaned_turns_count": len(cleaned_turns),
            "decisions_count": len(decisions),
            "anti_patterns_count": len(anti_patterns),
            "anchors_count": len(anchors),
            "filter_stats": filter_stats,
        }

        return DistillationResult(
            session_id=session_id,
            provider=adapter.provider_name,
            raw_turns_count=raw_count,
            cleaned_turns=cleaned_turns,
            decisions=decisions,
            anchors=anchors,
            anti_patterns=anti_patterns,
            open_tasks=open_tasks,
            metrics=metrics,
        )

    def read_dialogue(
        self,
        path_or_id: Union[str, Path],
        provider: Optional[str] = None,
        *,
        after: Optional[str] = None,
        full: bool = False,
        leaf: Optional[str] = None,
    ) -> DistillationResult:
        """Crop a session to user messages and public replies.

        Does not extract decisions. session-continue prints this transcript.
        Unless ``full`` is set, the latest readable compaction summary stands
        in for the replies before it.
        """
        adapter, session_id, raw_turns, cleaned_turns, filter_stats, elapsed_ms = self._load_dialogue(
            path_or_id, provider, leaf=leaf
        )
        if after is not None:
            matches = [index for index, turn in enumerate(cleaned_turns) if turn.turn_id == after]
            if len(matches) != 1:
                raise ValueError("handoff_anchor_unverified")
            cleaned_turns = cleaned_turns[matches[0] + 1:]
        omitted = 0
        if not full:
            cleaned_turns, omitted = _summary_replaces_replies(cleaned_turns)
        cleaned_turns, duplicate_reports, duplicate_chars_saved = _deduplicate_reports(cleaned_turns)

        parse_meta = dict(getattr(adapter, "last_parse_meta", None) or {})
        limitations = set(parse_meta.get("limitations") or ())
        if any(turn.metadata.get("summary_unreadable") for turn in cleaned_turns):
            limitations.add("summary_unreadable")
        sorted_limitations = sorted(limitations)

        metrics: Dict[str, Any] = {
            "duration_ms": round(elapsed_ms, 2),
            "raw_turns_count": len(raw_turns),
            "cleaned_turns_count": len(cleaned_turns),
            "compactions": max(
                (int(turn.metadata.get("compactions") or 0) for turn in raw_turns),
                default=0,
            ),
            "omitted_replies": omitted,
            "duplicate_reports": duplicate_reports,
            "duplicate_characters_saved": duplicate_chars_saved,
            "limitations": sorted_limitations,
            "selection_complete": not sorted_limitations,
            "filter_stats": filter_stats,
        }
        for key in ("leaf_uuid", "off_branch_counts", "excluded_blocks"):
            if key in parse_meta:
                metrics[key] = parse_meta[key]
        return DistillationResult(
            session_id=session_id,
            provider=adapter.provider_name,
            raw_turns_count=len(raw_turns),
            cleaned_turns=cleaned_turns,
            metrics=metrics,
        )

    def _load_dialogue(
        self,
        path_or_id: Union[str, Path],
        provider: Optional[str],
        *,
        leaf: Optional[str] = None,
    ) -> tuple:
        """Parse one session and apply the shared dialogue crop."""
        start_time = time.perf_counter()
        if provider:
            adapter: BaseSessionAdapter = get_adapter(provider)
        else:
            adapter = detect_adapter(path_or_id)

        if leaf is not None:
            if adapter.provider_name != "claude-code":
                raise ValueError("leaf_unsupported_for_provider")
            raw_turns = adapter.parse_trajectory(path_or_id, leaf=leaf)
        else:
            raw_turns = adapter.parse_trajectory(path_or_id)
        session_id = raw_turns[0].session_id if raw_turns else Path(path_or_id).stem
        cleaned_turns, filter_stats = self.noise_filter.crop_dialogue(raw_turns)
        elapsed_ms = (time.perf_counter() - start_time) * 1000.0
        return adapter, session_id, raw_turns, cleaned_turns, filter_stats, elapsed_ms
