# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Tests for all 5 session adapters."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from opena2a.sessions import (
    AntigravityAdapter,
    ClaudeCodeAdapter,
    CodexAdapter,
    CursorAdapter,
    GrokAdapter,
    detect_adapter,
    get_adapter,
)
from opena2a.sessions.models import TurnRole


class TestAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def parse_read_only(self, adapter, target):
        def snapshot():
            return {path.relative_to(self.tmp_dir): (path.read_bytes(), path.stat().st_mtime_ns)
                    for path in self.tmp_dir.rglob('*') if path.is_file()}

        before = snapshot()
        turns = adapter.parse_trajectory(target)
        self.assertEqual(snapshot(), before)
        return turns

    def test_adapter_factory(self) -> None:
        self.assertIsInstance(get_adapter("antigravity"), AntigravityAdapter)
        for alias in ("claude-code", "claude", "claudecode", "claude_code"):
            self.assertIsInstance(get_adapter(alias), ClaudeCodeAdapter)
        self.assertIsInstance(get_adapter("codex"), CodexAdapter)
        self.assertIsInstance(get_adapter("cursor"), CursorAdapter)
        self.assertIsInstance(get_adapter("grok"), GrokAdapter)

    def test_antigravity_adapter(self) -> None:
        session_dir = self.tmp_dir / "antigravity_session"
        logs_dir = session_dir / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)

        transcript = logs_dir / "transcript.jsonl"
        full = logs_dir / "transcript_full.jsonl"

        records = [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Hello Antigravity"},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "I will inspect files", "tool_calls": [{"name": "view_file", "args": {"AbsolutePath": "/app/main.py"}}]},
            {"step_index": 3, "source": "MODEL", "type": "GENERIC", "content": "file contents here..."},
        ]
        full_records = [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Hello Antigravity"},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "I will inspect files", "tool_calls": [{"name": "view_file", "args": {"AbsolutePath": "/app/main.py"}}]},
            {"step_index": 3, "source": "MODEL", "type": "GENERIC", "content": "full file contents here..."},
        ]

        with open(transcript, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        with open(full, "w", encoding="utf-8") as f:
            for r in full_records:
                f.write(json.dumps(r) + "\n")

        adapter = AntigravityAdapter()
        turns = self.parse_read_only(adapter, session_dir)
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[0].role, TurnRole.USER)
        self.assertEqual(turns[1].role, TurnRole.ASSISTANT)
        self.assertEqual(turns[1].tool_calls[0].tool_name, "view_file")
        self.assertEqual(turns[2].role, TurnRole.TOOL)

    def test_claude_code_adapter(self) -> None:
        file_path = self.tmp_dir / "claude_session.jsonl"
        rows = [
            {"type": "user", "uuid": "u1", "parentUuid": None, "sessionId": "c1", "message": {"content": "Build tool"}},
            {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "sessionId": "c1", "message": {"content": [{"type": "text", "text": "Building tool now"}, {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cargo build"}}]}},
            {"type": "user", "uuid": "u2", "parentUuid": "a1", "sessionId": "c1", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "Compiling...\nFinished"}]}},
            {"type": "last-prompt", "leafUuid": "u2"},
        ]
        with open(file_path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

        adapter = ClaudeCodeAdapter()
        turns = self.parse_read_only(adapter, file_path)
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[0].content, "Build tool")
        self.assertEqual(turns[1].tool_calls[0].tool_name, "Bash")
        self.assertEqual(turns[2].tool_results[0].content, "Compiling...\nFinished")

    def test_codex_adapter(self) -> None:
        file_path = self.tmp_dir / "rollout-2026-codex.jsonl"
        rows = [
            {"type": "session_meta", "payload": {"id": "codex-123"}},
            {"type": "response_item", "timestamp": "2026-03-11T04:24:18Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hello Codex"}]}},
            {"type": "response_item", "timestamp": "2026-03-11T04:24:19Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Hi there!"}]}},
            {"type": "event_msg", "timestamp": "2026-03-11T04:24:19Z", "payload": {"type": "user_message", "message": "Hello Codex"}},
            {"type": "response_item", "timestamp": "2026-03-11T04:24:20Z", "payload": {"type": "reasoning", "content": "private plan", "encrypted_content": "cipher"}},
        ]
        with open(file_path, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

        adapter = CodexAdapter()
        turns = self.parse_read_only(adapter, file_path)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0].role, TurnRole.USER)
        self.assertEqual(turns[0].content, "Hello Codex")
        self.assertEqual(turns[1].role, TurnRole.ASSISTANT)
        self.assertEqual(turns[1].content, "Hi there!")
        self.assertNotIn("private plan", "\n".join(turn.content for turn in turns))

    def test_cursor_adapter(self) -> None:
        cursor_dir = self.tmp_dir / "cursor_session"
        cursor_dir.mkdir()
        db_path = cursor_dir / "store.db"
        meta_path = cursor_dir / "meta.json"
        meta_path.write_text(json.dumps({"title": "Test Chat", "createdAtMs": 1789446464000}), encoding='utf-8')

        # Create sqlite db
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute("CREATE TABLE blobs (id TEXT, data BLOB)")
        cur.execute("INSERT INTO blobs VALUES ('b1', ?)", [b'{"role": "user", "content": "How to optimize Python code?"}'])
        cur.execute("INSERT INTO blobs VALUES ('b2', ?)", [b'{"role": "assistant", "content": "Use vectorization or C extensions."}'])
        conn.commit()
        conn.close()

        adapter = CursorAdapter()
        turns = self.parse_read_only(adapter, cursor_dir)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0].role, TurnRole.USER)
        self.assertIn("optimize", turns[0].content)
        self.assertEqual(turns[1].role, TurnRole.ASSISTANT)

    def test_grok_adapter(self) -> None:
        file_path = self.tmp_dir / "grok_export.json"
        grok_data = {
            "conversation_id": "grok-session-001",
            "messages": [
                {"sender": "human", "text": "What is the speed of light?", "timestamp": "2026-09-22T00:00:00Z"},
                {"sender": "grok", "text": "About 300,000 km/s.", "timestamp": "2026-09-22T00:00:01Z"},
            ],
        }
        file_path.write_text(json.dumps(grok_data), encoding="utf-8")

        adapter = GrokAdapter()
        turns = self.parse_read_only(adapter, file_path)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0].role, TurnRole.USER)
        self.assertEqual(turns[1].role, TurnRole.ASSISTANT)
        self.assertIn("300,000", turns[1].content)

    def test_grok_live_chat_history_resolves_session_id(self) -> None:
        session_dir = self.tmp_dir / "01a0fc05-live"
        session_dir.mkdir()
        history = session_dir / "chat_history.jsonl"
        history.write_text(
            json.dumps(
                {
                    "type": "user",
                    "content": [{"type": "text", "text": "<user_query>继续这件事</user_query>"}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        turns = self.parse_read_only(GrokAdapter(), session_dir)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].session_id, "01a0fc05-live")
        self.assertIn("继续这件事", turns[0].content)

    def test_grok_build_2_0_agent_host_transcript_detect_and_parse(self) -> None:
        sid = "9d4b0f69-fe12-41fb-8483-8993d8a5fa24"
        tdir = (
            self.tmp_dir / ".grok" / "agent-host" / "projects"
            / "home-demo-repo" / "agent-transcripts" / sid
        )
        tdir.mkdir(parents=True)
        transcript = tdir / f"{sid}.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({
                        "role": "user",
                        "message": {"content": [{"type": "text", "text": "Run probe and reply OK"}]},
                    }),
                    json.dumps({
                        "role": "assistant",
                        "message": {"content": [{"type": "tool_use", "id": "call-1", "name": "Shell", "input": {"command": "echo hi"}}]},
                    }),
                    json.dumps({
                        "role": "assistant",
                        "message": {"content": [{"type": "text", "text": "Probe done: OK"}]},
                    }),
                ]
            ) + "\n",
            encoding="utf-8",
        )
        # Must route to GrokAdapter even though `projects` is in parent path.
        self.assertIsInstance(detect_adapter(transcript), GrokAdapter)
        turns = self.parse_read_only(GrokAdapter(), transcript)
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns[0].session_id, sid)
        self.assertEqual(turns[0].role, TurnRole.USER)
        self.assertIn("Run probe", turns[0].content)
        self.assertEqual(turns[1].role, TurnRole.ASSISTANT)
        self.assertEqual(turns[1].content, "")
        self.assertEqual(turns[1].tool_calls[0].tool_name, "Shell")
        self.assertEqual(turns[1].tool_calls[0].tool_args, {"command": "echo hi"})
        self.assertEqual(turns[2].role, TurnRole.ASSISTANT)
        self.assertEqual(turns[2].content, "Probe done: OK")
        # Also resolves via directory and via bare UUID under HOME.
        self.assertEqual(len(self.parse_read_only(GrokAdapter(), tdir)), 3)
        with unittest.mock.patch.dict(os.environ, {"HOME": str(self.tmp_dir)}):
            self.assertIsInstance(detect_adapter(sid), GrokAdapter)
            self.assertEqual(len(self.parse_read_only(GrokAdapter(), sid)), 3)


if __name__ == "__main__":
    unittest.main()

class TestRelocationAdapter(unittest.TestCase):
    def test_relocate_requires_exact_session(self):
        from opena2a.sessions.relocation import RelocationError, project_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = root / 'custom-config'
            source, target = root / 'source', root / 'target'
            source.mkdir()
            target.mkdir()
            session_id = '00000000-0000-4000-8000-000000000001'
            project = project_dir(config, source)
            config.mkdir(mode=0o700)
            project.mkdir(parents=True)
            (config / 'history.jsonl').write_text('{}\n', encoding='utf-8')
            adapter = get_adapter('claude')
            with self.assertRaisesRegex(RelocationError, 'session_unverified'):
                adapter.relocation(config, source, target, session_id, ('claude',))
            transcript = project / (session_id + '.jsonl')
            transcript.write_text(json.dumps({'sessionId': session_id, 'type': 'user'}) + '\n', encoding='utf-8')
            initial = transcript.read_bytes()
            plan = adapter.relocation(config, source, target, session_id, ('claude', '--effort', 'high'))
            self.assertEqual(plan.source, transcript)
            self.assertEqual(plan.destination.parent, project_dir(config, target))
            self.assertEqual(plan.argv[-2:], ('--resume', session_id))
            self.assertEqual(transcript.read_bytes(), initial)
            self.assertIsNone(get_adapter('codex').relocation(config, source, target, session_id, ('codex',)))
            plan.destination.parent.mkdir()
            plan.destination.write_text('synthetic collision', encoding='utf-8')
            with self.assertRaisesRegex(RelocationError, 'destination_conflict'):
                adapter.relocation(config, source, target, session_id, ('claude',))

    def test_relocate_checks_all_records_paths_and_resume_arguments(self):
        from opena2a.sessions.relocation import RelocationError, project_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config, source, target = (root / name for name in ('config', 'source', 'target'))
            source.mkdir()
            target.mkdir()
            config.mkdir(mode=0o700)
            sid = '00000000-0000-4000-8000-000000000002'
            project = project_dir(config, source)
            project.mkdir(parents=True)
            transcript = project / (sid + '.jsonl')
            initial = json.dumps({'sessionId': sid}) + '\n'
            transcript.write_text(initial, encoding='utf-8')
            adapter = get_adapter('claude')
            plan = adapter.relocation(config, source, target, sid, ('claude', '-r', sid, '--effort', 'high'))
            self.assertEqual(plan.base_argv, ('claude', '--effort', 'high'))
            self.assertEqual(plan.argv.count(sid), 1)
            for args in (('-r', 'fixture-wrong'), ('--continue',), ('-c',), ('-p',), ('--print',),
                         ('--effort', 'line\nbreak'), ('--unknown', 'fixture-value'), ('one', 'two')):
                with self.subTest(args=args), self.assertRaises(RelocationError):
                    adapter.relocation(config, source, target, sid, ('claude', *args))
            for bad_path in (Path('relative'), target / 'missing', target / '..' / source.name):
                with self.subTest(path=bad_path), self.assertRaises(RelocationError):
                    adapter.relocation(config, source, bad_path, sid, ('claude',))
            for bad_sid in (sid[:-1], 'session-fixture'):
                with self.assertRaisesRegex(RelocationError, 'session_unverified'):
                    adapter.relocation(config, source, target, bad_sid, ('claude',))
            linked = root / 'target-link'
            linked.symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(RelocationError, 'session_unverified'):
                adapter.relocation(config, source, linked, sid, ('claude',))
            duplicate = config / 'projects' / 'other' / transcript.name
            duplicate.parent.mkdir()
            duplicate.write_text(initial, encoding='utf-8')
            with self.assertRaisesRegex(RelocationError, 'session_unverified'):
                adapter.relocation(config, source, target, sid, ('claude',))
            duplicate.unlink()
            for path in (project / 'memory', config / 'history.jsonl', config / 'file-history'):
                path.symlink_to(target, target_is_directory=True)
                with self.assertRaisesRegex(RelocationError, 'session_unverified'):
                    adapter.relocation(config, source, target, sid, ('claude',))
                path.unlink()
            for bad in (b'\xff', b'{"sessionId":"fixture-mismatch"}', b'{invalid'):
                transcript.write_bytes(initial.encode() + bad + b'\n')
                with self.assertRaisesRegex(RelocationError, 'session_unverified'):
                    adapter.relocation(config, source, target, sid, ('claude',))

    def test_relocate_drops_only_the_initial_prompt(self):
        from opena2a.sessions.relocation import project_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config, source, target = (root / name for name in ('config', 'source', 'target'))
            source.mkdir()
            target.mkdir()
            config.mkdir(mode=0o700)
            sid = '00000000-0000-4000-8000-000000000002'
            project = project_dir(config, source)
            project.mkdir(parents=True)
            (project / (sid + '.jsonl')).write_text(json.dumps({'sessionId': sid}) + '\n', encoding='utf-8')
            adapter = get_adapter('claude')
            for prompt in (('Fixture prompt\nspanning lines',), ('--', '--literal-prompt')):
                with self.subTest(prompt=prompt):
                    plan = adapter.relocation(config, source, target, sid,
                                              ('claude.exe', '--model=fixture-model', '--effort', 'high', *prompt))
                    self.assertEqual(plan.argv, ('claude.exe', '--model', 'fixture-model', '--effort', 'high',
                                                 '--resume', sid))
