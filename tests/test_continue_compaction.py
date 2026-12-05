"""session continue on compacted sessions (JAR-75).

By default the output carries every user message, the latest readable
compaction summary in place of the replies it restates, and the whole dialogue
after it. ``--full`` also prints the earlier replies.
"""

from __future__ import annotations

import contextlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from opena2a.handoff.cli import continue_main
from opena2a.handoff.engine import DistillationEngine


def _write_jsonl(path: Path, rows) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


def _snapshot(root: Path):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


class ContinueCompactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def continue_text(self, *argv: str) -> str:
        before = _snapshot(self.root)
        stdout = StringIO()
        with contextlib.redirect_stdout(stdout):
            code = continue_main(list(argv))
        self.assertEqual(code, 0)
        self.assertEqual(_snapshot(self.root), before, "continue must not modify the session")
        return stdout.getvalue()

    def assert_order(self, text: str, *parts: str) -> None:
        positions = [text.index(part) for part in parts]
        self.assertEqual(positions, sorted(positions), parts)

    # Claude Code -----------------------------------------------------------

    def _claude_session(self) -> Path:
        def msg(uuid, parent, role, text, **extra):
            return {"type": role, "uuid": uuid, "parentUuid": parent, "sessionId": "s1",
                    "message": {"role": role, "content": text}, **extra}

        def boundary(uuid, logical, preserved):
            return {"type": "system", "subtype": "compact_boundary", "uuid": uuid,
                    "parentUuid": None, "logicalParentUuid": logical, "sessionId": "s1",
                    "compactMetadata": {"trigger": "auto", "preservedMessages": {
                        "anchorUuid": "x", "uuids": preserved, "allUuids": preserved}}}

        rows = [
            msg("u1", None, "user", "FIRST-REQUEST keep the API stable"),
            msg("a1", "u1", "assistant", "FIRST-REPLY agreed"),
            msg("m1", "a1", "user", "Base directory for this skill: /x\nSKILL-BODY-SHOULD-NOT-APPEAR", isMeta=True),
            boundary("b1", "m1", ["a1"]),
            msg("s1", "b1", "user", "OLD-SUMMARY superseded", isCompactSummary=True),
            msg("u2", "s1", "user", "SECOND-REQUEST add tests"),
            msg("a2", "u2", "assistant", "SECOND-REPLY tests added"),
            msg("p2", "a2", "assistant", "PRESERVED-REPLY kept verbatim"),
            boundary("b2", "p2", ["p2"]),
            msg("s2", "b2", "user", "LATEST-SUMMARY api stable, tests added", isCompactSummary=True),
            msg("u3", "s2", "user", "THIRD-REQUEST ship it"),
            msg("a3", "u3", "assistant", "THIRD-REPLY shipped"),
            msg("x1", "u1", "user", "ABANDONED-BRANCH should not appear"),
            {"type": "last-prompt", "leafUuid": "a3"},
        ]
        return _write_jsonl(self.root / "claude" / "s1.jsonl", rows)

    def test_claude_reads_through_compact_boundaries(self) -> None:
        session = str(self._claude_session())
        text = self.continue_text("--from", "claude-code", "--file", session)
        self.assertIn("compactions=2", text.splitlines()[0])
        self.assertIn("2 earlier assistant replies omitted", text.splitlines()[1])
        self.assert_order(
            text, "FIRST-REQUEST", "SECOND-REQUEST", "PRESERVED-REPLY",
            "[compaction summary]\nLATEST-SUMMARY", "THIRD-REQUEST", "THIRD-REPLY",
        )
        for absent in ("FIRST-REPLY", "SECOND-REPLY", "OLD-SUMMARY",
                       "SKILL-BODY-SHOULD-NOT-APPEAR", "ABANDONED-BRANCH"):
            self.assertNotIn(absent, text)

        full = self.continue_text("--from", "claude-code", "--file", session, "--full")
        self.assertNotIn("omitted", full)
        self.assert_order(
            full, "FIRST-REQUEST", "FIRST-REPLY", "SECOND-REQUEST", "SECOND-REPLY", "PRESERVED-REPLY",
            "[compaction summary]\nLATEST-SUMMARY", "THIRD-REQUEST", "THIRD-REPLY",
        )
        self.assertEqual(full.count("[compaction summary]"), 1)
        self.assertNotIn("OLD-SUMMARY", full)

    def test_claude_includes_tail_dialogue_after_last_prompt(self) -> None:
        def msg(uuid, parent, role, text, **extra):
            return {"type": role, "uuid": uuid, "parentUuid": parent, "sessionId": "s-tail",
                    "message": {"role": role, "content": text}, **extra}

        path = _write_jsonl(self.root / "claude" / "s-tail.jsonl", [
            msg("u1", None, "user", "FIRST-REQUEST"),
            msg("dead", "u1", "assistant", "ABANDONED-BRANCH"),
            msg("a1", "u1", "assistant", "FIRST-REPLY"),
            msg("u2", "a1", "user", "SECOND-REQUEST"),
            {"type": "attachment", "uuid": "att1", "parentUuid": "u2", "sessionId": "s-tail"},
            {"type": "last-prompt", "leafUuid": "att1"},
            msg("a2-retry", "att1", "assistant", "EARLIER-DESCENDANT"),
            msg("a2-final", "att1", "assistant", "TAIL-CONCLUSION"),
            msg("u3", "a2-final", "user", "[Request interrupted by user]"),
            msg("side", "u3", "assistant", "SIDECHAIN-NOISE", isSidechain=True),
        ])
        text = self.continue_text("--from", "claude-code", "--file", str(path))
        self.assert_order(text, "FIRST-REQUEST", "FIRST-REPLY", "SECOND-REQUEST",
                          "TAIL-CONCLUSION", "[Request interrupted by user]")
        for absent in ("ABANDONED-BRANCH", "EARLIER-DESCENDANT", "SIDECHAIN-NOISE"):
            self.assertNotIn(absent, text)

    def test_distill_does_not_mine_the_compaction_summary(self) -> None:
        def msg(uuid, parent, role, text, **extra):
            return {"type": role, "uuid": uuid, "parentUuid": parent, "sessionId": "s2",
                    "message": {"role": role, "content": text}, **extra}

        path = _write_jsonl(self.root / "claude" / "s2.jsonl", [
            msg("u1", None, "user", "决定采用 PostgreSQL"),
            msg("a1", "u1", "assistant", "PostgreSQL stays."),
            {"type": "system", "subtype": "compact_boundary", "uuid": "b1", "parentUuid": None,
             "logicalParentUuid": "a1", "sessionId": "s2"},
            msg("s1", "b1", "user", "SUMMARY-TEXT 决定采用 SummaryOnlyDB, PostgreSQL confirmed",
                isCompactSummary=True),
            msg("u2", "s1", "user", "继续"),
            {"type": "last-prompt", "leafUuid": "u2"},
        ])
        result = DistillationEngine().distill(path, "claude-code")
        self.assertEqual([d.decision for d in result.decisions], ["PostgreSQL"])
        evidence = [s for d in result.decisions for s in d.evidence_snippets]
        self.assertFalse([s for s in evidence if "SUMMARY-TEXT" in s], evidence)

    # Codex -----------------------------------------------------------------

    def _codex_rollout(self, compacted_payloads) -> Path:
        def item(role, text):
            kind = "input_text" if role == "user" else "output_text"
            return {"type": "response_item", "payload": {
                "type": "message", "role": role, "content": [{"type": kind, "text": text}]}}

        long_tail = "x" * 250
        rows = [
            {"type": "session_meta", "payload": {"id": "codex-1"}},
            item("user", "PRE-REQUEST design the cache " + long_tail),
            item("assistant", "PRE-REPLY use LRU"),
        ]
        for payload in compacted_payloads:
            rows.append({"type": "compacted", "payload": payload})
        rows += [item("user", "POST-REQUEST benchmark it"), item("assistant", "POST-REPLY done")]
        return _write_jsonl(self.root / "codex" / "rollout.jsonl", rows)

    def test_codex_remote_compaction_keeps_pre_dialogue_and_carried_messages(self) -> None:
        long_tail = "x" * 250
        payload = {
            "message": "",
            "replacement_history": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "DEV-NOTE"}]},
                # Same 200-char prefix as the top-level request, truncated by Codex.
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "PRE-REQUEST design the cache " + long_tail[:220] + "…truncated"}]},
                {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "CARRIED-ONLY request kept by compaction"}]},
                {"type": "compaction", "encrypted_content": "gAAAA-ciphertext"},
            ],
        }
        text = self.continue_text("--from", "codex", "--file", str(self._codex_rollout([payload])))
        self.assertIn("compactions=1", text.splitlines()[0])
        self.assert_order(
            text, "PRE-REQUEST", "PRE-REPLY", "CARRIED-ONLY", "[compaction summary]\nCodex compacted",
            "POST-REQUEST", "POST-REPLY",
        )
        self.assertEqual(text.count("PRE-REQUEST"), 1)
        # Nothing readable replaces the earlier replies, so they stay.
        self.assertNotIn("omitted", text)
        self.assertIn("encrypted", text)
        self.assertNotIn("gAAAA-ciphertext", text)
        self.assertNotIn("DEV-NOTE", text)

    def test_codex_local_summaries_print_only_the_latest(self) -> None:
        payloads = [
            {"message": "OLD-LOCAL-SUMMARY", "replacement_history": []},
            {"message": "LATEST-LOCAL-SUMMARY", "replacement_history": []},
        ]
        text = self.continue_text("--from", "codex", "--file", str(self._codex_rollout(payloads)))
        self.assertIn("compactions=2", text.splitlines()[0])
        self.assertIn("[compaction summary]\nLATEST-LOCAL-SUMMARY", text)
        self.assertNotIn("OLD-LOCAL-SUMMARY", text)
        self.assert_order(text, "PRE-REQUEST", "LATEST-LOCAL-SUMMARY", "POST-REQUEST", "POST-REPLY")
        self.assertNotIn("PRE-REPLY", text)

    # Grok ------------------------------------------------------------------

    def _grok_session(self, *, chunks: bool = True, summaries: bool = True) -> Path:
        session = self.root / "grok" / "sess-1"

        def update(kind, **fields):
            return {"timestamp": "2026-11-30T00:00:00Z", "method": "session/update",
                    "params": {"update": {"sessionUpdate": kind, **fields}}}

        def chunk(kind, text):
            return update(kind, content={"type": "text", "text": text})

        rows = [update("tool_call", toolCallId="t1", title="TOOL-NOISE")]
        if chunks:
            rows += [
                chunk("user_message_chunk", "PRE-ASK refactor the parser"),
                update("agent_thought_chunk", content={"type": "text", "text": "PRIVATE-THOUGHT"}),
                chunk("agent_message_chunk", "PRE-ANSWER parser refactored"),
                update("compaction_checkpoint", checkpoint_id="c1",
                       checkpoint_file="compaction_checkpoints/c1.json"),
                chunk("user_message_chunk", "MID-ASK add a test"),
                chunk("agent_message_chunk", "MID-ANSWER test added"),
                update("compaction_checkpoint", checkpoint_id="c2",
                       checkpoint_file="compaction_checkpoints/c2.json"),
                chunk("user_message_chunk", "POST-ASK release"),
                chunk("agent_message_chunk", "POST-ANSWER released"),
            ]
        _write_jsonl(session / "updates.jsonl", rows)
        if not summaries:
            return session
        for name, summary in (("c1", "OLD-GROK-SUMMARY"), ("c2", "LATEST-GROK-SUMMARY")):
            checkpoint = {"compacted_history": [
                {"type": "system", "content": "SYSTEM-PROMPT"},
                {"type": "user", "synthetic_reason": "compaction_meta",
                 "content": [{"type": "text", "text": summary}]},
            ]}
            path = session / "compaction_checkpoints" / f"{name}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(checkpoint), encoding="utf-8")
        _write_jsonl(session / "chat_history.jsonl", [
            {"type": "user", "synthetic_reason": "compaction_meta",
             "content": [{"type": "text", "text": "LATEST-GROK-SUMMARY"}]},
            {"type": "user", "content": "POST-ASK release"},
            {"type": "assistant", "content": "VIEW-ONLY-ANSWER"},
        ])
        return session

    def test_grok_rebuilds_dialogue_from_updates(self) -> None:
        session = self._grok_session()
        text = self.continue_text("--from", "grok", "--dir", str(session))
        self.assertIn("compactions=2", text.splitlines()[0])
        self.assert_order(
            text, "PRE-ASK", "MID-ASK", "[compaction summary]\nLATEST-GROK-SUMMARY", "POST-ASK", "POST-ANSWER",
        )
        self.assertEqual(text.count("[compaction summary]"), 1)
        for absent in ("PRE-ANSWER", "MID-ANSWER", "OLD-GROK-SUMMARY", "PRIVATE-THOUGHT",
                       "TOOL-NOISE", "SYSTEM-PROMPT"):
            self.assertNotIn(absent, text)
        by_file = self.continue_text("--from", "grok", "--file", str(session / "updates.jsonl"))
        self.assertEqual(by_file, text)
        full = self.continue_text("--from", "grok", "--dir", str(session), "--full")
        self.assert_order(full, "PRE-ASK", "PRE-ANSWER", "MID-ASK", "MID-ANSWER", "LATEST-GROK-SUMMARY")

    def test_grok_unreadable_checkpoint_keeps_earlier_answers(self) -> None:
        session = self._grok_session(summaries=False)
        text = self.continue_text("--from", "grok", "--dir", str(session))
        self.assert_order(text, "PRE-ASK", "PRE-ANSWER", "MID-ANSWER", "could not be read", "POST-ANSWER")
        self.assertNotIn("omitted", text)

    def test_grok_without_message_chunks_falls_back_to_chat_history(self) -> None:
        session = self._grok_session(chunks=False)
        text = self.continue_text("--from", "grok", "--dir", str(session))
        self.assertIn("VIEW-ONLY-ANSWER", text)


if __name__ == "__main__":
    unittest.main()
