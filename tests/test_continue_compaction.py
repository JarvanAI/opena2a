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


class UnifiedContinueCrossBrandTest(unittest.TestCase):
    """Verify inspect/paging/pinning/layered/limitations absorbed into continue across all brands."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_continue(self, *argv: str):
        stdout, stderr = StringIO(), StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = continue_main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def _make_antigravity(self) -> Path:
        path = self.root / "brain" / "ag-1" / ".system_generated" / "logs" / "transcript.jsonl"
        return _write_jsonl(path, [
            {"role": "user", "text": "AGY-REQUEST check unicode 测🙂", "timestamp": "2026-12-06T00:00:00Z"},
            {"role": "assistant", "text": "AGY-REPLY looks good", "timestamp": "2026-12-06T00:01:00Z"},
        ])

    def _make_cursor(self) -> Path:
        import sqlite3

        db = self.root / "cursor" / "cur-1" / "store.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
        conn.execute(
            "INSERT INTO blobs VALUES (?, ?)",
            ("b1", json.dumps({"role": "user", "content": "CURSOR-REQUEST migrate"}).encode("utf-8")),
        )
        conn.execute(
            "INSERT INTO blobs VALUES (?, ?)",
            ("b2", json.dumps({"role": "assistant", "content": "CURSOR-REPLY migrated"}).encode("utf-8")),
        )
        conn.commit()
        conn.close()
        return db

    def _make_codex(self, *, extra_rows=()) -> Path:
        def item(role, text):
            kind = "input_text" if role == "user" else "output_text"
            return {"type": "response_item", "payload": {
                "type": "message", "role": role, "content": [{"type": kind, "text": text}]}}

        rows = [
            {"type": "session_meta", "payload": {"id": "codex-u1"}},
            item("user", "CODEX-REQUEST design"),
            item("assistant", "CODEX-REPLY designed"),
            *extra_rows,
        ]
        return _write_jsonl(self.root / "codex" / "rollout-u1.jsonl", rows)

    def _make_grok(self) -> Path:
        session = self.root / "grok" / "g-u1"
        _write_jsonl(session / "updates.jsonl", [
            {"timestamp": "2026-12-06T00:00:00Z", "method": "session/update",
             "params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "GROK-ASK"}}}},
            {"timestamp": "2026-12-06T00:01:00Z", "method": "session/update",
             "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "GROK-ANSWER"}}}},
        ])
        return session

    def _make_claude(self) -> Path:
        def msg(uuid, parent, role, content, **extra):
            return {"type": role, "uuid": uuid, "parentUuid": parent, "sessionId": "cl-u1",
                    "message": {"role": role, "content": content}, **extra}

        return _write_jsonl(self.root / "claude" / "cl-u1.jsonl", [
            msg("u1", None, "user", "CLAUDE-ASK"),
            msg("off1", "u1", "user", "OFF-BRANCH-HUMAN", origin={"kind": "human"}),
            msg("a1", "u1", "assistant", [
                {"type": "text", "text": "CLAUDE-REPLY"},
                {"type": "image", "source": {"type": "base64"}},
            ]),
            {"type": "last-prompt", "leafUuid": "a1"},
        ])

    def test_cross_brand_inspect_forward_paging_and_tail_backward_paging(self) -> None:
        sources = [
            ("claude-code", ["--file", str(self._make_claude())]),
            ("codex", ["--file", str(self._make_codex())]),
            ("grok", ["--dir", str(self._make_grok())]),
            ("antigravity", ["--file", str(self._make_antigravity())]),
            ("cursor", ["--file", str(self._make_cursor())]),
        ]
        for provider, src_args in sources:
            with self.subTest(provider=provider):
                code, plain, err = self.run_continue("--from", provider, *src_args)
                self.assertEqual(code, 0, err)

                code, out, err = self.run_continue("--from", provider, *src_args, "--inspect")
                self.assertEqual(code, 0, err)
                info = json.loads(out)
                self.assertEqual(info["result"], "SELECTED")
                self.assertEqual(info["provider"], provider)
                self.assertEqual(info["selected_characters"], len(plain))

                # Forward paging reconstructs exact plain text with pinned sha256 + selection_id.
                assembled, cursor = [], 0
                while cursor is not None:
                    code, pout, perr = self.run_continue(
                        "--from", provider, *src_args,
                        "--sha256", info["sha256"], "--selection-id", info["selection_id"],
                        "--cursor", str(cursor), "--chars", "25", "--json",
                    )
                    self.assertEqual(code, 0, perr)
                    page = json.loads(pout)
                    self.assertEqual(page["result"], "PAGE")
                    assembled.append(page["text"])
                    cursor = page["next_cursor"]
                self.assertEqual("".join(assembled), plain)

                # Tail + backward paging reaches start cleanly.
                code, tout, terr = self.run_continue(
                    "--from", provider, *src_args,
                    "--sha256", info["sha256"], "--tail", "--chars", "30", "--json",
                )
                self.assertEqual(code, 0, terr)
                tail_page = json.loads(tout)
                self.assertTrue(tail_page["done"])
                self.assertEqual(tail_page["text"], plain[-30:])
                if tail_page["prev_cursor"] is not None:
                    code, prev_out, _ = self.run_continue(
                        "--from", provider, *src_args,
                        "--cursor", str(tail_page["prev_cursor"]), "--chars", "30", "--json",
                    )
                    self.assertEqual(code, 0)
                    prev_page = json.loads(prev_out)
                    self.assertEqual(prev_page["end"], tail_page["start"])

    def test_cross_brand_report_deduplication_and_layered_expansion(self) -> None:
        long_report = (
            "<task-notification><task-id>t-42</task-id><tool-use-id>tu-9</tool-use-id>"
            "<summary>" + ("REPORT-BODY " * 140) + "</summary></task-notification>"
        )
        codex_path = self._make_codex(extra_rows=[
            {"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": long_report}]}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": long_report}]}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "DONE"}]}},
        ])
        code, out, err = self.run_continue("--from", "codex", "--file", str(codex_path),
                                           "--view", "layered", "--preview-chars", "80", "--inspect")
        self.assertEqual(code, 0, err)
        info = json.loads(out)
        self.assertEqual(info["duplicate_reports"], 1)
        self.assertEqual(info["duplicate_characters_saved"], len(long_report))
        self.assertEqual(len(info["deferred_reports"]), 1)
        deferred = info["deferred_reports"][0]

        code, layered_text, err = self.run_continue("--from", "codex", "--file", str(codex_path),
                                                    "--view", "layered", "--preview-chars", "80")
        self.assertEqual(code, 0, err)
        self.assertIn("[DEFERRED report", layered_text)
        self.assertNotIn(long_report, layered_text)

        # Expand the deferred report from full view using pinned full_sha256 + coordinates.
        length = deferred["full_end"] - deferred["full_start"]
        code, exp_out, exp_err = self.run_continue(
            "--from", "codex", "--file", str(codex_path), "--view", "full",
            "--sha256", info["full_sha256"],
            "--cursor", str(deferred["full_start"]), "--chars", str(length), "--json",
        )
        self.assertEqual(code, 0, exp_err)
        expanded = json.loads(exp_out)
        self.assertIn(long_report, expanded["text"])

    def test_snapshot_pinning_limitations_leaf_and_symlink_guards(self) -> None:
        claude_path = self._make_claude()
        code, out, _ = self.run_continue("--from", "claude-code", "--file", str(claude_path), "--inspect")
        self.assertEqual(code, 0)
        info = json.loads(out)
        self.assertFalse(info["selection_complete"])
        self.assertIn("off_branch_user_inputs", info["limitations"])
        self.assertIn("nontext_content:image", info["limitations"])
        self.assertEqual(info["leaf_uuid"], "a1")

        # Explicit --leaf switches to the off-branch human leaf on Claude Code.
        code, off_out, _ = self.run_continue("--from", "claude-code", "--file", str(claude_path), "--leaf", "off1")
        self.assertEqual(code, 0)
        self.assertIn("OFF-BRANCH-HUMAN", off_out)
        self.assertNotIn("CLAUDE-REPLY", off_out)

        # --leaf is rejected cleanly for linear non-Claude providers.
        codex_path = self._make_codex()
        code, bad_leaf, _ = self.run_continue("--from", "codex", "--file", str(codex_path), "--leaf", "x", "--json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(bad_leaf)["code"], "leaf_unsupported_for_provider")

        # Changing options triggers selection_changed; mutating source triggers source_changed.
        code, sel_err, _ = self.run_continue(
            "--from", "claude-code", "--file", str(claude_path),
            "--selection-id", info["selection_id"], "--full", "--json",
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(sel_err)["code"], "selection_changed")

        with claude_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "uuid": "u2", "parentUuid": "a1", "sessionId": "cl-u1",
                                 "message": {"role": "user", "content": "LATE-UPDATE"}}) + "\n")
        code, drift_err, _ = self.run_continue(
            "--from", "claude-code", "--file", str(claude_path),
            "--sha256", info["sha256"], "--cursor", "0", "--chars", "50", "--json",
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(drift_err)["code"], "source_changed")

        # Symlink transcripts are rejected.
        link = self.root / "link.jsonl"
        link.symlink_to(codex_path)
        code, sym_err, _ = self.run_continue("--from", "codex", "--file", str(link), "--inspect")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(sym_err)["code"], "invalid_transcript")


if __name__ == "__main__":
    unittest.main()
