# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Grok exported conversation JSON/JSONL adapter.

Parses Grok conversation dumps, JSON exports, and live ``chat_history.jsonl``
sessions under ``~/.grok/sessions``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Union

from opena2a.sessions.base import BaseSessionAdapter
from opena2a.sessions.models import ToolCallRecord, TurnRole, UnifiedTurn

_LIVE_TYPES = {"user", "assistant", "system", "reasoning", "tool_result"}
_UPDATES_FILE = "updates.jsonl"
# Substring prefilter: updates.jsonl is large and mostly tool events.
_UPDATE_MARKERS = ('"user_message_chunk"', '"agent_message_chunk"', '"compaction_checkpoint"')


class GrokAdapter(BaseSessionAdapter):
    """Adapter for xAI Grok exported chats and live CLI sessions."""

    @property
    def provider_name(self) -> str:
        return "grok"

    @staticmethod
    def _agent_host_transcripts(token: str) -> List[Path]:
        if not token or Path(token).name != token or token in (".", ".."):
            return []
        projects_root = Path("~/.grok/agent-host/projects").expanduser()
        if not projects_root.is_dir():
            return []
        matches: List[Path] = []
        for project_dir in sorted(projects_root.iterdir()):
            if project_dir.is_symlink() or not project_dir.is_dir():
                continue
            cand = project_dir / "agent-transcripts" / token / f"{token}.jsonl"
            if not cand.is_symlink() and cand.is_file():
                matches.append(cand)
        return matches

    def _resolve_file(self, path_or_id: Union[str, Path]) -> Path:
        p = Path(path_or_id).expanduser()
        if p.is_file():
            return p
        if p.is_dir():
            live = p / "chat_history.jsonl"
            if live.is_file():
                return live
            updates = p / _UPDATES_FILE
            if updates.is_file():
                return updates
            transcript = p / f"{p.name}.jsonl"
            if transcript.is_file():
                return transcript
            if (p / "meta.json").is_file() or (p / "session.sqlite").is_file():
                matches = self._agent_host_transcripts(p.name)
                if len(matches) == 1:
                    return matches[0]
            raise FileNotFoundError(f"Grok session directory has no chat_history.jsonl or transcript: {p}")

        token = str(path_or_id).strip()
        root = Path("~/.grok/sessions").expanduser()
        if token and root.is_dir():
            matches = [
                cand / "chat_history.jsonl"
                for cand in root.rglob(token)
                if cand.is_dir() and (cand / "chat_history.jsonl").is_file()
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise FileNotFoundError(f"Multiple Grok sessions match {token}")
        host_matches = self._agent_host_transcripts(token)
        if len(host_matches) == 1:
            return host_matches[0]
        if len(host_matches) > 1:
            raise FileNotFoundError(f"Multiple Grok agent-host sessions match {token}")
        raise FileNotFoundError(f"Grok export file not found: {p}")

    @staticmethod
    def _block_text(raw_content: Any) -> str:
        if isinstance(raw_content, list):
            parts: List[str] = []
            for block in raw_content:
                if isinstance(block, dict):
                    if block.get("type") in ("tool_use", "tool_result", "reasoning"):
                        continue
                    parts.append(str(block.get("text") or block.get("content") or ""))
                else:
                    parts.append(str(block))
            return "\n".join(parts).strip()
        if raw_content is None:
            return ""
        return str(raw_content).strip()

    @staticmethod
    def _tool_calls(msg: Dict[str, Any]) -> List[ToolCallRecord]:
        calls: List[ToolCallRecord] = []
        raw_calls = msg.get("tool_calls") or []
        if isinstance(raw_calls, list):
            for call in raw_calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(call.get("name") or function.get("name") or "tool")
                args = call.get("arguments") or call.get("args") or function.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {"raw": args}
                if not isinstance(args, dict):
                    args = {"raw": args}
                calls.append(
                    ToolCallRecord(
                        tool_name=name,
                        tool_args=args,
                        call_id=call.get("id") or call.get("tool_call_id"),
                    )
                )
        # Grok Build 2.0 agent-host transcripts store tool calls as content blocks inside `message.content`.
        inner = msg.get("message") if isinstance(msg.get("message"), dict) else None
        blocks = inner.get("content") if inner is not None else msg.get("content")
        if isinstance(blocks, list):
            for block in blocks:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                args = block.get("input") or block.get("arguments") or {}
                if not isinstance(args, dict):
                    args = {"raw": args}
                calls.append(
                    ToolCallRecord(
                        tool_name=str(block.get("name") or "tool"),
                        tool_args=args,
                        call_id=block.get("id") or block.get("tool_call_id"),
                    )
                )
        return calls

    def _checkpoint_summary(self, session_dir: Path, checkpoint_file: Any) -> str:
        """Summary text Grok wrote at a compaction, from its checkpoint or chat_history."""
        items: List[Any] = []
        if isinstance(checkpoint_file, str) and checkpoint_file:
            candidate = (session_dir / checkpoint_file).resolve()
            if candidate.is_file() and session_dir.resolve() in candidate.parents:
                try:
                    data = json.loads(self.open_regular_text(candidate))
                    items = (data.get("compacted_history") or []) if isinstance(data, dict) else []
                except (ValueError, OSError):
                    items = []
        if not items and (session_dir / "chat_history.jsonl").is_file():
            items = self.load_jsonl(session_dir / "chat_history.jsonl")
        parts = [
            self._block_text(item.get("content"))
            for item in items
            if isinstance(item, dict) and item.get("synthetic_reason") == "compaction_meta"
        ]
        return "\n\n".join(part for part in parts if part)

    def _parse_updates(self, path: Path) -> List[UnifiedTurn]:
        """Whole public dialogue from updates.jsonl, including pre-compaction turns.

        chat_history.jsonl only holds the model view after the latest compaction.
        """
        session_dir = path.parent
        session_id = session_dir.name
        turns: List[UnifiedTurn] = []
        checkpoints: List[tuple] = []
        for lineno, line in enumerate(self.split_physical_lines(self.open_regular_text(path)), 1):
            if not any(marker in line for marker in _UPDATE_MARKERS):
                continue
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict):
                continue
            params = rec.get("params") if isinstance(rec.get("params"), dict) else {}
            update = params.get("update") if isinstance(params.get("update"), dict) else {}
            kind = update.get("sessionUpdate")
            ts = self.normalize_timestamp(rec.get("timestamp"))
            if kind in ("user_message_chunk", "agent_message_chunk"):
                content = update.get("content")
                text = content.get("text") if isinstance(content, dict) else None
                if not isinstance(text, str) or not text.strip():
                    continue
                role = TurnRole.USER if kind == "user_message_chunk" else TurnRole.ASSISTANT
                turns.append(
                    UnifiedTurn(
                        turn_id=f"grok_update_{lineno}",
                        session_id=session_id,
                        timestamp=ts,
                        role=role,
                        content=text.strip(),
                        metadata={"sender": role.value},
                    )
                )
            elif kind == "compaction_checkpoint":
                checkpoints.append((len(turns), update.get("checkpoint_file"), ts, lineno))

        if checkpoints:
            index, checkpoint_file, ts, lineno = checkpoints[-1]
            summary = self._checkpoint_summary(session_dir, checkpoint_file)
            turns.insert(
                index,
                UnifiedTurn(
                    turn_id=f"grok_compaction_{lineno}",
                    session_id=session_id,
                    timestamp=ts,
                    role=TurnRole.SYSTEM,
                    content=summary or (
                        "Grok compacted the conversation here; its checkpoint summary could not be read."
                    ),
                    metadata={"compaction": True, "compactions": len(checkpoints),
                              "summary_unreadable": not summary},
                ),
            )
        return turns

    def parse_trajectory(self, path_or_id: Union[str, Path]) -> List[UnifiedTurn]:
        self.last_parse_meta: Dict[str, Any] = {}
        p = self._resolve_file(path_or_id)
        if p.name == _UPDATES_FILE:
            return self._parse_updates(p)
        if p.name == "chat_history.jsonl":
            if (p.parent / _UPDATES_FILE).is_file():
                turns = self._parse_updates(p.parent / _UPDATES_FILE)
                # An updates log without message chunks falls back to the model view.
                if any(turn.role in (TurnRole.USER, TurnRole.ASSISTANT) for turn in turns):
                    return turns
            self.last_parse_meta = {"limitations": ["chat_history_fallback"]}
        session_id = p.parent.name if p.name == "chat_history.jsonl" else p.stem

        data: Any
        if p.suffix == ".jsonl":
            data = self.load_jsonl(p)
        else:
            raw_text = self.open_regular_text(p)
            try:
                data = json.loads(raw_text)
            except ValueError:
                data = self.load_jsonl(p)

        messages: List[Dict[str, Any]] = []
        if isinstance(data, list):
            messages = data
        elif isinstance(data, dict):
            session_id = data.get("conversation_id") or data.get("id") or session_id
            for key in ("messages", "turns", "responses", "conversation"):
                if key in data and isinstance(data[key], list):
                    messages = data[key]
                    break

        unified_turns: List[UnifiedTurn] = []

        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue

            kind = str(msg.get("type") or "").lower()
            raw_sender = str(
                msg.get("sender")
                or msg.get("role")
                or msg.get("author")
                or ""
            ).lower()

            if kind in _LIVE_TYPES:
                label = kind
            else:
                label = raw_sender or "human"

            if label in ("human", "user"):
                role = TurnRole.USER
            elif label in ("assistant", "grok", "bot", "model"):
                role = TurnRole.ASSISTANT
            elif label == "tool_result":
                role = TurnRole.TOOL
            elif label in ("system", "system_prompt", "reasoning"):
                role = TurnRole.SYSTEM
            else:
                role = TurnRole.USER

            inner = msg.get("message") if isinstance(msg.get("message"), dict) else None
            if msg.get("text") is not None:
                raw_content = msg.get("text")
            elif msg.get("content") is not None:
                raw_content = msg.get("content")
            elif inner is not None and inner.get("content") is not None:
                raw_content = inner.get("content")
            elif inner is not None and inner.get("text") is not None:
                raw_content = inner.get("text")
            else:
                raw_content = msg.get("message")
            content = self._block_text(raw_content)
            # Reasoning bodies are encrypted. Keep the marker, not the ciphertext.
            if label == "reasoning":
                content = ""

            raw_ts = (
                msg.get("create_time")
                or msg.get("timestamp")
                or msg.get("createdAt")
                or msg.get("time")
            )
            ts = self.normalize_timestamp(raw_ts)
            turn_id = str(msg.get("message_id") or msg.get("id") or f"grok_turn_{idx+1}")
            metadata: Dict[str, Any] = {"sender": label}
            if msg.get("model") or msg.get("model_id"):
                metadata["model"] = msg.get("model") or msg.get("model_id")
            if kind:
                metadata["type"] = kind
            if msg.get("synthetic_reason"):
                metadata["synthetic_reason"] = msg.get("synthetic_reason")

            unified_turns.append(
                UnifiedTurn(
                    turn_id=turn_id,
                    session_id=session_id,
                    timestamp=ts,
                    role=role,
                    content=content,
                    tool_calls=self._tool_calls(msg) if role == TurnRole.ASSISTANT else [],
                    metadata=metadata,
                )
            )

        return unified_turns
