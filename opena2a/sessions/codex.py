# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Codex session log adapter.

Parses ~/.codex/archived_sessions/*.jsonl and ~/.codex/history.jsonl
supporting developer/user/assistant response items, tool calls, and event messages.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from opena2a.sessions.base import BaseSessionAdapter
from opena2a.sessions.models import (
    ToolCallRecord,
    ToolResultRecord,
    TurnRole,
    UnifiedTurn,
)


_DEDUP_PREFIX = 200

_ENCRYPTED_SUMMARY_NOTE = (
    "Codex compacted the conversation here. The summary is encrypted and only "
    "OpenAI's server can read it; the dialogue before this point is printed "
    "above from the rollout."
)


def _already_recorded(text: str, role: TurnRole, turns: List[UnifiedTurn]) -> bool:
    """True when a carried-over message repeats one already parsed.

    Codex may truncate or re-inject (AGENTS.md) long messages, so a shared
    200-character prefix counts as a repeat.
    """
    text = text.strip()
    for turn in turns:
        if turn.role != role:
            continue
        prior = (turn.content or "").strip()
        if prior == text:
            return True
        if (
            len(text) >= _DEDUP_PREFIX
            and len(prior) >= _DEDUP_PREFIX
            and prior[:_DEDUP_PREFIX] == text[:_DEDUP_PREFIX]
        ):
            return True
    return False


def _compaction_text(payload: Dict[str, Any]) -> Tuple[str, bool]:
    """The summary text, and whether Codex left a readable summary."""
    message = payload.get("message")
    if isinstance(message, str) and message.strip():
        return message, True
    encrypted = any(
        isinstance(item, dict) and (item.get("type") == "compaction" or item.get("encrypted_content"))
        for item in payload.get("replacement_history") or []
    )
    if encrypted:
        return _ENCRYPTED_SUMMARY_NOTE, False
    return "Codex compacted the conversation here without a readable summary.", False


class CodexAdapter(BaseSessionAdapter):
    """Adapter for OpenAI Codex CLI logs and archived sessions."""

    @property
    def provider_name(self) -> str:
        return "codex"

    def _find_session_file(self, path_or_id: Union[str, Path]) -> Tuple[Path, str]:
        p = Path(path_or_id).expanduser()
        if p.is_file():
            return p, p.stem

        session_id = str(path_or_id).strip()
        archived_dir = Path("~/.codex/archived_sessions").expanduser()
        if archived_dir.is_dir():
            for f in archived_dir.glob("*.jsonl"):
                if session_id in f.name:
                    return f, session_id

        history = Path("~/.codex/history.jsonl").expanduser()
        if history.is_file():
            return history, session_id

        return p, session_id

    def _extract_content(self, content_obj: Any) -> str:
        if isinstance(content_obj, str):
            return content_obj
        if isinstance(content_obj, list):
            texts: List[str] = []
            for item in content_obj:
                if isinstance(item, dict):
                    t = item.get("text", "")
                    if t:
                        texts.append(t)
                elif isinstance(item, str):
                    texts.append(item)
            return "\n".join(texts)
        return ""

    def parse_trajectory(self, path_or_id: Union[str, Path]) -> List[UnifiedTurn]:
        file_path, session_id = self._find_session_file(path_or_id)
        if not file_path.is_file():
            raise FileNotFoundError(f"Codex session file not found: {file_path}")

        records = self.load_jsonl(file_path)
        if not records:
            return []

        # Check if history.jsonl
        if file_path.name == "history.jsonl":
            return self._parse_history_jsonl(records, session_id)

        unified_turns: List[UnifiedTurn] = []
        turn_counter = 0
        compactions = 0

        for rec in records:
            rec_type = rec.get("type")
            ts = self.normalize_timestamp(rec.get("timestamp"))
            payload = rec.get("payload", {})
            if not isinstance(payload, dict):
                continue

            if rec_type == "session_meta":
                session_id = payload.get("id", session_id)
                continue

            if rec_type == "compacted":
                compactions += 1
                # Messages Codex carried into the new window. Most repeat the
                # top-level items; a rewritten rollout may keep only these.
                for item in payload.get("replacement_history") or []:
                    if not isinstance(item, dict) or item.get("type") != "message":
                        continue
                    raw_role = item.get("role")
                    if raw_role not in ("user", "assistant"):
                        continue
                    role = TurnRole.USER if raw_role == "user" else TurnRole.ASSISTANT
                    content = self._extract_content(item.get("content"))
                    if not content.strip() or _already_recorded(content, role, unified_turns):
                        continue
                    turn_counter += 1
                    unified_turns.append(
                        UnifiedTurn(
                            turn_id=f"codex_turn_{turn_counter}",
                            session_id=session_id,
                            timestamp=ts,
                            role=role,
                            content=content,
                            metadata={"raw_role": raw_role, "origin": "replacement_history",
                                      "preserved": True},
                        )
                    )
                turn_counter += 1
                summary, readable = _compaction_text(payload)
                unified_turns.append(
                    UnifiedTurn(
                        turn_id=f"codex_turn_{turn_counter}",
                        session_id=session_id,
                        timestamp=ts,
                        role=TurnRole.SYSTEM,
                        content=summary,
                        metadata={"compaction": True, "summary_unreadable": not readable},
                    )
                )
                continue

            # response_item
            if rec_type == "response_item":
                payload_type = payload.get("type")
                if payload_type == "message":
                    raw_role = payload.get("role", "assistant")
                    if raw_role in ("developer", "system"):
                        role = TurnRole.SYSTEM
                    elif raw_role == "user":
                        role = TurnRole.USER
                    else:
                        role = TurnRole.ASSISTANT

                    content = self._extract_content(payload.get("content"))
                    turn_counter += 1
                    turn = UnifiedTurn(
                        turn_id=f"codex_turn_{turn_counter}",
                        session_id=session_id,
                        timestamp=ts,
                        role=role,
                        content=content,
                        metadata={"raw_role": raw_role},
                    )
                    unified_turns.append(turn)

                elif payload_type in ("function_call", "custom_tool_call", "tool_call"):
                    # Tool call executed
                    fn_name = payload.get("name") or payload.get("function", {}).get("name", "tool")
                    raw_args = payload.get("arguments") or payload.get("function", {}).get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args)
                        except Exception:
                            raw_args = {"raw": raw_args}

                    tc = ToolCallRecord(tool_name=fn_name, tool_args=raw_args, call_id=payload.get("call_id"))
                    turn_counter += 1
                    turn = UnifiedTurn(
                        turn_id=f"codex_turn_{turn_counter}",
                        session_id=session_id,
                        timestamp=ts,
                        role=TurnRole.ASSISTANT,
                        content="",
                        tool_calls=[tc],
                    )
                    unified_turns.append(turn)

                elif payload_type in ("function_call_output", "tool_result"):
                    # Tool output
                    out_content = payload.get("output", "")
                    tr = ToolResultRecord(content=str(out_content), call_id=payload.get("call_id"))
                    turn_counter += 1
                    turn = UnifiedTurn(
                        turn_id=f"codex_turn_{turn_counter}",
                        session_id=session_id,
                        timestamp=ts,
                        role=TurnRole.TOOL,
                        content=str(out_content),
                        tool_results=[tr],
                    )
                    unified_turns.append(turn)

            elif rec_type == "event_msg":
                event_type = payload.get("type")
                if event_type == "user_message":
                    text = str(payload.get("message", ""))
                    # response_item already recorded this user text.
                    if any(
                        turn.role == TurnRole.USER and turn.content == text
                        for turn in unified_turns
                    ):
                        continue
                    turn_counter += 1
                    turn = UnifiedTurn(
                        turn_id=f"codex_turn_{turn_counter}",
                        session_id=session_id,
                        timestamp=ts,
                        role=TurnRole.USER,
                        content=text,
                    )
                    unified_turns.append(turn)
                elif event_type in ("task_complete", "task_started"):
                    turn_counter += 1
                    turn = UnifiedTurn(
                        turn_id=f"codex_turn_{turn_counter}",
                        session_id=session_id,
                        timestamp=ts,
                        role=TurnRole.SYSTEM,
                        content=f"Codex event: {event_type}",
                        metadata={"event_type": event_type, "turn_id": payload.get("turn_id")},
                    )
                    unified_turns.append(turn)

        if compactions:
            # Keep only the latest compaction point, as native resume does.
            marks = [i for i, turn in enumerate(unified_turns) if turn.metadata.get("compaction")]
            if marks:
                unified_turns[marks[-1]].metadata["compactions"] = compactions
                for i in reversed(marks[:-1]):
                    del unified_turns[i]

        return unified_turns

    def _parse_history_jsonl(self, records: List[Dict[str, Any]], session_id: str) -> List[UnifiedTurn]:
        turns: List[UnifiedTurn] = []
        for idx, rec in enumerate(records):
            sid = rec.get("session_id", "")
            if session_id and sid and sid != session_id:
                continue

            text = rec.get("text", "")
            ts = self.normalize_timestamp(rec.get("ts"))
            turn = UnifiedTurn(
                turn_id=f"codex_hist_{idx}",
                session_id=sid or session_id or "codex_history",
                timestamp=ts,
                role=TurnRole.USER,
                content=text,
            )
            turns.append(turn)
        return turns
