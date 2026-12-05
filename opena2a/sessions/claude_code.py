# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Claude Code session log adapter.

Parses ~/.claude/projects/<slug>/<session_id>.jsonl and ~/.claude/history.jsonl
supporting ToolUse, ToolResult, BashOutput, and branch selection.
"""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from opena2a.sessions.base import BaseSessionAdapter
from opena2a.sessions.claude_branch_reader import (
    ClaudeBranchReadError,
    preserved_uuids,
    resolve_hint_leaf,
    resolve_unique_tip,
)
from opena2a.sessions.relocation import claude_relocation
from opena2a.sessions.models import (
    ToolCallRecord,
    ToolResultRecord,
    TurnRole,
    UnifiedTurn,
)


def _is_compact_boundary(record: Dict[str, Any]) -> bool:
    return record.get("type") == "system" and record.get("subtype") == "compact_boundary"


def _is_injected(record: Dict[str, Any], text: str) -> bool:
    """Skill bodies and other harness-written user records (same rule as the branch reader)."""
    if record.get("isMeta") or record.get("isSynthetic"):
        return True
    origin = record.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    return kind != "human" and text.startswith("Base directory for this skill:")


class ClaudeCodeAdapter(BaseSessionAdapter):
    """Adapter for Claude Code logs and transcripts."""

    @property
    def provider_name(self) -> str:
        return "claude-code"

    def relocation(self, config, source, target, session_id, argv):
        return claude_relocation(config, source, target, session_id, argv)

    def _find_session_file(self, path_or_id: Union[str, Path]) -> Tuple[Path, str]:
        p = Path(path_or_id).expanduser()
        if p.is_file():
            return p, p.stem

        session_id = str(path_or_id).strip()
        claude_projects = Path("~/.claude/projects").expanduser()
        if claude_projects.is_dir():
            for f in claude_projects.rglob("*.jsonl"):
                if f.stem == session_id or session_id in f.name:
                    return f, session_id

        # Check history.jsonl
        history = Path("~/.claude/history.jsonl").expanduser()
        if history.is_file():
            return history, session_id

        return p, session_id

    def _extract_blocks(
        self, raw_content: Any, *, excluded: Optional[Counter] = None, limitations: Optional[Set[str]] = None
    ) -> Tuple[str, List[ToolCallRecord], List[ToolResultRecord]]:
        """Extract text, tool_use, and tool_result from Claude content blocks."""
        texts: List[str] = []
        tool_calls: List[ToolCallRecord] = []
        tool_results: List[ToolResultRecord] = []

        if isinstance(raw_content, str):
            return raw_content, [], []

        if isinstance(raw_content, list):
            for block in raw_content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    t = block.get("text", "")
                    if t:
                        texts.append(t)
                elif btype == "tool_use":
                    if excluded is not None:
                        excluded["tool_use"] += 1
                    tool_calls.append(
                        ToolCallRecord(
                            tool_name=block.get("name", "unknown_tool"),
                            tool_args=block.get("input", {}),
                            call_id=block.get("id"),
                        )
                    )
                elif btype == "tool_result":
                    if excluded is not None:
                        excluded["tool_result"] += 1
                    content_val = block.get("content", "")
                    if isinstance(content_val, list):
                        content_val = "\n".join(
                            str(c.get("text", c)) if isinstance(c, dict) else str(c)
                            for c in content_val
                        )
                    tool_results.append(
                        ToolResultRecord(
                            tool_name=block.get("tool_name"),
                            content=str(content_val),
                            status="error" if block.get("is_error") else "success",
                            call_id=block.get("tool_use_id"),
                        )
                    )
                elif isinstance(btype, str):
                    if excluded is not None:
                        excluded[btype] += 1
                    if limitations is not None and btype not in ("thinking", "redacted_thinking"):
                        limitations.add(f"nontext_content:{btype}")

        return "\n".join(texts), tool_calls, tool_results

    def parse_trajectory(self, path_or_id: Union[str, Path], *, leaf: Optional[str] = None) -> List[UnifiedTurn]:
        self.last_parse_meta: Dict[str, Any] = {}
        file_path, session_id = self._find_session_file(path_or_id)
        if not file_path.is_file() and not file_path.is_symlink():
            raise FileNotFoundError(f"Claude Code session file not found: {file_path}")

        records = self.load_jsonl(file_path)
        if file_path.name == "history.jsonl":
            if leaf is not None:
                raise ValueError("leaf_unsupported_for_provider")
            return self._parse_history_jsonl(records, session_id) if records else []
        if not records:
            if leaf is not None:
                raise ValueError(f"unknown_leaf:{leaf}")
            return []

        # Index nodes and parent links across compactions, then resolve the active leaf.
        rows = list(enumerate(records, 1))
        nodes: Dict[str, Tuple[int, Dict[str, Any]]] = {}
        parents: Dict[str, Optional[str]] = {}
        conflicting_uid: Optional[str] = None
        has_hint = False
        for line, r in rows:
            if r.get("type") == "last-prompt":
                has_hint = True
            uid = r.get("uuid")
            if isinstance(uid, str) and uid:
                if uid in nodes and nodes[uid][1] != r and conflicting_uid is None:
                    conflicting_uid = uid
                nodes[uid] = (line, r)
                parent = r.get("parentUuid")
                parents[uid] = parent if isinstance(parent, str) else None
        for uid, (_, r) in nodes.items():
            if parents[uid] is None and _is_compact_boundary(r):
                # Native resume stops here; continue also reads the earlier segment.
                logical = r.get("logicalParentUuid")
                if isinstance(logical, str) and logical in nodes:
                    parents[uid] = logical
        conversations = {
            uid for uid, (_, r) in nodes.items()
            if r.get("type") in ("user", "assistant") and not r.get("isSidechain")
        }
        has_links = any(parent is not None for parent in parents.values())
        if conflicting_uid is not None and (has_links or has_hint or leaf is not None):
            raise ClaudeBranchReadError("conflicting_uuid", uuid=conflicting_uid)
        if leaf is not None:
            if leaf not in nodes:
                raise ValueError(f"unknown_leaf:{leaf}")
            leaf_uuid: Optional[str] = leaf
        elif conversations:
            leaf_uuid = resolve_hint_leaf(rows, nodes, parents, conversations)
            if leaf_uuid is None and has_links:
                leaf_uuid = resolve_unique_tip(nodes, parents, conversations)
        else:
            leaf_uuid = None

        limitations: Set[str] = set()
        excluded_blocks: Counter = Counter()
        off_branch_counts: Counter = Counter()

        active_uuids: Optional[Set[str]] = None
        if leaf_uuid and leaf_uuid in nodes:
            active_uuids = set()
            curr: Optional[str] = leaf_uuid
            while curr:
                if curr in active_uuids:
                    raise ClaudeBranchReadError("parent_cycle", uuid=curr)
                if curr not in nodes:
                    limitations.add(f"missing_parent:{curr}")
                    break
                active_uuids.add(curr)
                curr = parents[curr]

        def on_branch(rec: Dict[str, Any]) -> bool:
            uid = rec.get("uuid")
            return active_uuids is None or not uid or uid in active_uuids

        boundaries = [r for r in records if _is_compact_boundary(r) and on_branch(r)]
        compactions = len(boundaries)
        # Claude keeps these messages verbatim after its latest summary.
        preserved = preserved_uuids(boundaries[-1]) if boundaries else set()
        summaries = [
            idx for idx, r in enumerate(records)
            if r.get("isCompactSummary") and on_branch(r)
        ]
        latest_summary = summaries[-1] if summaries else None

        unified_turns: List[UnifiedTurn] = []
        linked_inputs: Set[str] = set()

        for idx, r in enumerate(records):
            uid = r.get("uuid")
            rec_type = r.get("type")
            attachment = r.get("attachment") if isinstance(r.get("attachment"), dict) else None
            queued_command = rec_type == "attachment" and attachment is not None and attachment.get("type") == "queued_command"
            queued_operation = rec_type == "queue-operation" and r.get("operation") == "enqueue"
            ts = self.normalize_timestamp(r.get("timestamp"))

            if queued_operation or queued_command:
                if queued_operation or not uid or (active_uuids is not None and uid not in active_uuids):
                    limitations.add("unlinked_queue_records")
                text = r.get("content") if queued_operation else attachment.get("prompt")
                if not isinstance(text, str):
                    limitations.add("unsupported_queue_content")
                    continue
                origin = None if queued_operation else attachment.get("origin")
                origin_kind = origin.get("kind") if isinstance(origin, dict) else None
                is_report = origin_kind != "human" and (
                    origin_kind == "task-notification"
                    or text.lstrip().startswith(("<task-notification>", "<teammate-message", "[AO-A2A:"))
                )
                if queued_command:
                    source = attachment.get("source_uuid")
                    if (isinstance(source, str) and source
                            and ((active_uuids is not None and source in active_uuids) or source in linked_inputs)
                            and not is_report):
                        continue
                    if isinstance(source, str) and source:
                        linked_inputs.add(source)
                if text.strip():
                    qmeta: Dict[str, Any] = {"type": "queued_input", "queued": True}
                    if isinstance(origin, dict):
                        qmeta["origin"] = origin
                    unified_turns.append(
                        UnifiedTurn(
                            turn_id=uid or f"queue_{idx}",
                            session_id=r.get("sessionId", session_id),
                            timestamp=ts,
                            role=TurnRole.USER,
                            content=text,
                            metadata=qmeta,
                        )
                    )
                continue

            if r.get("isSidechain"):
                continue

            if not on_branch(r):
                if rec_type in ("user", "assistant"):
                    off_branch_counts[rec_type] += 1
                    if rec_type == "user" and not r.get("isCompactSummary"):
                        msg = r.get("message", {})
                        raw_content = msg.get("content") if isinstance(msg, dict) else r.get("content")
                        off_text, _, _ = self._extract_blocks(raw_content)
                        if off_text.strip() and not _is_injected(r, off_text):
                            limitations.add("off_branch_user_inputs")
                continue

            if r.get("isCompactSummary"):
                # Earlier summaries are superseded by the latest one, and the
                # dialogue they summarized is printed in full.
                if idx != latest_summary:
                    continue
                msg = r.get("message", {})
                raw_content = msg.get("content") if isinstance(msg, dict) else r.get("content")
                text, _, _ = self._extract_blocks(raw_content)
                unreadable = not text.strip()
                unified_turns.append(
                    UnifiedTurn(
                        turn_id=uid or f"turn_{idx}",
                        session_id=r.get("sessionId", session_id),
                        timestamp=ts,
                        role=TurnRole.SYSTEM,
                        content=text if not unreadable else (
                            "Claude compacted the conversation here; its summary was empty."
                        ),
                        metadata={
                            "compaction": True,
                            "compactions": max(compactions, 1),
                            "summary_unreadable": unreadable,
                        },
                    )
                )
                continue

            # User or Assistant message
            if rec_type in ("user", "assistant"):
                role = TurnRole.USER if rec_type == "user" else TurnRole.ASSISTANT
                msg = r.get("message", {})
                raw_content = msg.get("content") if isinstance(msg, dict) else r.get("content")

                text, tool_calls, tool_results = self._extract_blocks(
                    raw_content, excluded=excluded_blocks, limitations=limitations
                )

                metadata: Dict[str, Any] = {"uuid": uid, "parentUuid": r.get("parentUuid"), "type": rec_type}
                if isinstance(r.get("origin"), dict):
                    metadata["origin"] = r["origin"]
                if uid in preserved:
                    metadata["preserved"] = True
                if rec_type == "user" and _is_injected(r, text):
                    metadata["synthetic_reason"] = "injected_reference"
                turn = UnifiedTurn(
                    turn_id=uid or f"turn_{idx}",
                    session_id=r.get("sessionId", session_id),
                    timestamp=ts,
                    role=role,
                    content=text,
                    tool_calls=tool_calls,
                    tool_results=tool_results,
                    metadata=metadata,
                )
                unified_turns.append(turn)

            # Attachment records (e.g. hook outputs or notifications)
            elif rec_type == "attachment":
                attachment = r.get("attachment", {})
                att_type = attachment.get("type", "")
                if att_type == "task-notification" or "content" in attachment:
                    text = str(attachment.get("content", ""))
                    turn = UnifiedTurn(
                        turn_id=uid or f"turn_{idx}",
                        session_id=r.get("sessionId", session_id),
                        timestamp=ts,
                        role=TurnRole.SYSTEM,
                        content=text,
                        metadata={"attachment_type": att_type, "type": "attachment"},
                    )
                    unified_turns.append(turn)

        self.last_parse_meta = {
            "leaf_uuid": leaf_uuid,
            "limitations": sorted(limitations),
            "off_branch_counts": dict(off_branch_counts),
            "excluded_blocks": dict(excluded_blocks),
        }
        return unified_turns

    def _parse_history_jsonl(self, records: List[Dict[str, Any]], session_id: str) -> List[UnifiedTurn]:
        """Parse commands recorded in ~/.claude/history.jsonl."""
        turns: List[UnifiedTurn] = []
        for idx, rec in enumerate(records):
            sid = rec.get("sessionId", "")
            if session_id and sid and sid != session_id:
                continue

            text = rec.get("display", "")
            ts = self.normalize_timestamp(rec.get("timestamp"))
            turn = UnifiedTurn(
                turn_id=f"hist_{idx}",
                session_id=sid or session_id or "history",
                timestamp=ts,
                role=TurnRole.USER,
                content=text,
                metadata={"project": rec.get("project")},
            )
            turns.append(turn)
        return turns
