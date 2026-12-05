# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Command-line interface (CLI) for session-distill.

Usage:
  session-distill run --from antigravity --session <id> --output-playbook <path> --output-handoff <path>
  session-distill run --from claude-code --file <path> --output-playbook <path>
  session-distill inspect <path_or_id>
"""

from __future__ import annotations

import argparse
from hashlib import sha256 as _sha256
import json
import math
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

from opena2a.handoff.version import __version__

_CONTINUE_READER_VERSION = 1
_MAX_PAGE_CHARS = 12000
_REPORT_THRESHOLD = 1200
_DEFAULT_PREVIEW_CHARS = 500


_LEGACY_COMMANDS = {"run", "distill", "send", "inspect", "search"}


def _detect_prog() -> str:
    name = Path(sys.argv[0]).name
    if name in {
        "agent-handoff",
        "handoff",
        "session",
        "session-handoff",
        "session-distill",
        "session-continue",
        "session-search",
    }:
        return name
    return "session"


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_detect_prog(),
        description=(
            "Universal Multi-Agent Handoff Protocol, Trajectory Distillation, "
            "and Session Search Engine."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Legacy names. run and distill call the same function. send is the handoff scenario.
    for cmd_name, help_text in [
        ("run", "Same as distill: the next session analyzes a known previous session."),
        ("distill", "Next session analyzes a known previous session."),
    ]:
        _add_distill_arguments(subparsers.add_parser(cmd_name, help=help_text))

    _add_handoff_arguments(
        subparsers.add_parser(
            "send",
            help="Previous session writes a short handoff. Prefer `session handoff`.",
        )
    )

    # Command: inspect
    inspect_parser = subparsers.add_parser("inspect", help="Quickly inspect a session without writing files.")
    inspect_parser.add_argument(
        "target",
        help="Path to file/directory or session ID to inspect.",
    )
    inspect_parser.add_argument(
        "--from",
        dest="provider",
        help="Optional provider override.",
    )

    search_parser = subparsers.add_parser(
        "search",
        help="Search session transcripts (agentsview, then embedded FTS5).",
    )
    _add_search_arguments(search_parser)

    return parser


def _add_source_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--from",
        dest="provider",
        choices=["antigravity", "claude", "claude-code", "codex", "cursor", "grok"],
        help="Source agent provider (auto-detected if omitted).",
    )
    parser.add_argument("--session", "-s", help="Session ID or session folder name.")
    parser.add_argument("--file", help="Path to a session transcript or export file.")
    parser.add_argument("--dir", help="Path to a session directory.")


def _add_distill_arguments(parser: argparse.ArgumentParser, *, with_inspect: bool = False) -> None:
    _add_source_arguments(parser)
    parser.add_argument("--output-playbook", "-p", help="Write the human-readable playbook to this path.")
    parser.add_argument("--output-handoff", "-o", help="Write the distill envelope (.json or .yaml) to this path.")
    parser.add_argument("--title", help="Title for the playbook.")
    parser.add_argument("--verbose", "-v", action="store_true", help="Print decision and anti-pattern details.")
    if with_inspect:
        parser.add_argument(
            "--inspect",
            action="store_true",
            help="Print the analysis only. Requires a positional session path or id.",
        )
        parser.add_argument("target", nargs="?", help="Session path or id, used with --inspect.")


def _add_handoff_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--task", "-t", default="TASK-ACTIVE", help="Task id.")
    parser.add_argument("--from-agent", default="active-agent", help="Sending agent.")
    parser.add_argument("--to-agent", default="successor-agent", help="Receiving agent.")
    parser.add_argument("--summary", "-m", required=True, help="What the next session needs to know.")
    parser.add_argument("--decision", action="append", default=[], help="Decision to carry forward. Repeatable.")
    parser.add_argument("--anti-pattern", action="append", default=[], help="Discarded path to avoid. Repeatable.")
    parser.add_argument("--output", "-o", help="Write the handoff JSON here. Default is stdout.")


def _dispatch_distill(args: argparse.Namespace) -> int:
    if getattr(args, "inspect", False):
        if not getattr(args, "target", None):
            print("Error: --inspect requires a session path or id", file=sys.stderr)
            return 2
        return handle_inspect(args)
    return handle_run(args)


def _add_search_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("query", help="Search query (at least 3 characters).")
    parser.add_argument("--project", help="Restrict results to one project name.")
    parser.add_argument(
        "--path",
        action="append",
        default=[],
        help="JSONL file or directory to index with the embedded engine. Repeatable.",
    )
    parser.add_argument(
        "--db",
        help="Embedded index path. Defaults to the private OpenA2A data directory.",
    )
    parser.add_argument("--limit", type=int, default=10, help="Maximum sessions to return.")
    parser.add_argument(
        "--engine",
        choices=["auto", "agentsview", "embedded"],
        default="auto",
        help="auto prefers agentsview and falls back to the embedded engine.",
    )
    parser.add_argument("--json", action="store_true", help="Print the search envelope as JSON.")


def format_search_text(envelope) -> str:
    """Render a search envelope as a short table plus snippets."""

    lines = [
        f"engine: {envelope.engine}  hits: {envelope.total_hits}  query: {envelope.query}",
    ]
    if envelope.project:
        lines.append(f"project: {envelope.project}")
    if not envelope.results:
        lines.append("(no matches)")
        return "\n".join(lines)
    for hit in envelope.results:
        turns = ",".join(str(turn) for turn in hit.matched_turns)
        created = f"  {hit.created_at}" if hit.created_at else ""
        lines.append("")
        lines.append(
            f"{hit.score:8.4f}  {hit.harness:<18}  {hit.session_id}  turns=[{turns}]{created}"
        )
        snippet = " ".join((hit.snippet or "").split())
        if len(snippet) > 240:
            snippet = snippet[:237] + "..."
        if snippet:
            lines.append(f"         {snippet}")
    return "\n".join(lines)


def _add_continue_arguments(parser: argparse.ArgumentParser) -> None:
    _add_source_arguments(parser)
    parser.add_argument("--after", help="Start after this exact public turn ID.")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Also print the assistant replies that the latest compaction summary restates.",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Return JSON metadata (size, digest, compactions, limitations, deferred reports) without printing dialogue.",
    )
    parser.add_argument(
        "--view",
        choices=["full", "layered"],
        default="full",
        help="Layered view previews agent reports longer than 1200 characters.",
    )
    parser.add_argument(
        "--preview-chars",
        type=int,
        default=_DEFAULT_PREVIEW_CHARS,
        help="Preview length in characters for deferred reports in layered view.",
    )
    parser.add_argument(
        "--cursor",
        type=int,
        default=None,
        help="Unicode character offset to start reading a page from.",
    )
    parser.add_argument(
        "--chars",
        type=int,
        default=None,
        help=f"Page size in Unicode characters (1-{_MAX_PAGE_CHARS}; default {_MAX_PAGE_CHARS} when paging).",
    )
    parser.add_argument(
        "--tail",
        action="store_true",
        help="Read the last page of the selection (useful for focused mode).",
    )
    parser.add_argument(
        "--sha256",
        default=None,
        help="Require the selection digest from --inspect; fail with source_changed if it drifted.",
    )
    parser.add_argument(
        "--selection-id",
        default=None,
        help="Require the selection ID from --inspect; fail with selection_changed on option or content drift.",
    )
    parser.add_argument(
        "--leaf",
        default=None,
        help="Explicit leaf UUID for branched transcripts (Claude Code).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a structured JSON page envelope with cursors and coverage metadata.",
    )


def _source_target(args: argparse.Namespace) -> Optional[str]:
    return args.file or args.dir or args.session or getattr(args, "target", None)


def _one_line(text: str, limit: int = 180) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


class _ContinueArgError(Exception):
    pass


class _JsonArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _ContinueArgError(message)


def _render_continue_parts(
    result,
    *,
    view: str = "full",
    preview_chars: int = _DEFAULT_PREVIEW_CHARS,
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Render full text, selected text (layered or full), and deferred report coordinates."""
    from opena2a.handoff.engine import is_agent_report

    if view not in ("full", "layered"):
        raise ValueError("invalid_view")
    if type(preview_chars) is not int or preview_chars < 0:
        raise ValueError("invalid_preview_chars")

    metrics = result.metrics or {}
    header = (
        f"[session-continue] session={result.session_id} provider={result.provider} "
        f"raw={result.raw_turns_count} kept={len(result.cleaned_turns)}"
    )
    compactions = metrics.get("compactions", 0)
    if compactions:
        header += f" compactions={compactions}"
    header_lines = [header]
    omitted = metrics.get("omitted_replies", 0)
    if omitted:
        header_lines.append(
            f"[session-continue] {omitted} earlier assistant replies omitted; "
            "the compaction summary below restates them. --full prints them."
        )

    header_block = "\n".join(header_lines)
    if not result.cleaned_turns:
        text = header_block.rstrip() + "\n"
        return text, text, []

    prefix = header_block + "\n\n"
    full_parts = [prefix]
    layered = view == "layered"
    selected_parts = [prefix] if layered else None
    full_pos = len(prefix)
    deferred: List[Dict[str, Any]] = []
    last_index = len(result.cleaned_turns) - 1
    for idx, turn in enumerate(result.cleaned_turns):
        if turn.metadata.get("compaction"):
            role = "compaction summary"
        else:
            role = "user" if turn.role.value == "user" else "assistant"
        body = (turn.content or "").strip()
        sep = "\n\n" if idx < last_index else "\n"
        full_block = f"[{role}]\n{body}{sep}"
        full_start = full_pos
        full_end = full_pos + len(full_block)
        full_parts.append(full_block)
        full_pos = full_end

        if layered and selected_parts is not None:
            if is_agent_report(turn) and len(body) > max(_REPORT_THRESHOLD, preview_chars):
                deferred.append({
                    "message": idx + 1,
                    "turn_id": turn.turn_id,
                    "characters": len(body),
                    "full_start": full_start,
                    "full_end": full_end,
                })
                span = full_end - full_start
                preview_len = min(span, _MAX_PAGE_CHARS)
                if span > _MAX_PAGE_CHARS:
                    hint = (
                        f"Use --view full --cursor {full_start} --chars {preview_len} "
                        f"(and follow next_cursor through {full_end}) to read the full text."
                    )
                else:
                    hint = f"Use --view full --cursor {full_start} --chars {preview_len} to read the full text."
                shown_body = body[:preview_chars] + f"\n[DEFERRED report {idx + 1}: preview only. {hint}]"
                selected_parts.append(f"[{role}]\n{shown_body}{sep}")
            else:
                selected_parts.append(full_block)

    full_text = "".join(full_parts)
    text = "".join(selected_parts) if selected_parts is not None else full_text
    return text, full_text, deferred


def render_continue(
    result,
    *,
    view: str = "full",
    preview_chars: int = _DEFAULT_PREVIEW_CHARS,
    full: bool = False,
    after: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Render the cropped dialogue and structured selection metadata for any provider."""
    text, full_text, deferred = _render_continue_parts(result, view=view, preview_chars=preview_chars)
    metrics = result.metrics or {}
    compactions = metrics.get("compactions", 0)
    omitted = metrics.get("omitted_replies", 0)

    full_sha256 = _sha256(full_text.encode("utf-8")).hexdigest()
    selected_sha256 = full_sha256 if text is full_text else _sha256(text.encode("utf-8")).hexdigest()
    history = "full" if full else "latest"
    selection_id = _sha256(
        json.dumps([
            _CONTINUE_READER_VERSION,
            result.provider,
            result.session_id,
            metrics.get("leaf_uuid"),
            full_sha256,
            selected_sha256,
            view,
            preview_chars if view == "layered" else None,
            history,
            after,
        ]).encode("utf-8")
    ).hexdigest()
    limitations = list(metrics.get("limitations") or [])
    timestamps = [t.timestamp for t in result.cleaned_turns if t.timestamp]
    info: Dict[str, Any] = {
        "result": "SELECTED",
        "reader_version": _CONTINUE_READER_VERSION,
        "provider": result.provider,
        "session_id": result.session_id,
        "leaf_uuid": metrics.get("leaf_uuid"),
        "view": view,
        "history": history,
        "sha256": full_sha256,
        "full_sha256": full_sha256,
        "selection_id": selection_id,
        "raw_turns": result.raw_turns_count,
        "selected_messages": len(result.cleaned_turns),
        "compactions": compactions,
        "omitted_replies": omitted,
        "selected_characters": len(text),
        "full_characters": len(full_text),
        "estimated_tokens_range": [math.ceil(len(text) / 4), len(text)],
        "duplicate_reports": metrics.get("duplicate_reports", 0),
        "duplicate_characters_saved": metrics.get("duplicate_characters_saved", 0),
        "deferred_reports": deferred,
        "deferred_characters": sum(item["characters"] for item in deferred),
        "limitations": limitations,
        "selection_complete": not limitations,
        "filter_stats": metrics.get("filter_stats", {}),
        "time_range": [timestamps[0], timestamps[-1]] if timestamps else [],
    }
    for key in ("off_branch_counts", "excluded_blocks"):
        if key in metrics:
            info[key] = metrics[key]
    return text, info


def format_continue(result) -> str:
    """Render the cropped dialogue. This is the whole session-continue payload."""
    text, _, _ = _render_continue_parts(result)
    return text


def _print_distill_brief(result) -> None:
    """Decision lines only. The cropped transcript stays in the child process."""

    for decision in result.decisions:
        print(
            f"  * {decision.entity_id} [{decision.state.value}]: "
            f"{decision.topic} -> {_one_line(decision.decision)}"
        )
    for anti in result.anti_patterns:
        print(
            f"  [AVOID] {anti.topic}: {_one_line(anti.abandoned_proposal)} "
            f"-> {_one_line(anti.recommended_alternative)}"
        )
    for anchor in result.anchors:
        print(f"  # Anchor [{anchor.anchor_type.value}]: {_one_line(anchor.description)} ({anchor.turn_id})")


def _continue_error(args: argparse.Namespace, code: str, message: Optional[str] = None, **details) -> int:
    if getattr(args, "json", False) or getattr(args, "inspect", False):
        print(json.dumps({"result": "ERROR", "code": code, **details}, ensure_ascii=False))
    else:
        print(f"Error during continue: {message or code}", file=sys.stderr)
    return 2


def handle_continue(args: argparse.Namespace) -> int:
    from opena2a.handoff.engine import DistillationEngine
    from opena2a.sessions.claude_branch_reader import ClaudeBranchReadError

    target = _source_target(args)
    if not target:
        if getattr(args, "json", False) or getattr(args, "inspect", False):
            return _continue_error(args, "invalid_arguments", "Must specify one of --session, --file, or --dir")
        print("Error: Must specify one of --session, --file, or --dir", file=sys.stderr)
        return 1

    tail = getattr(args, "tail", False)
    cursor = getattr(args, "cursor", None)
    chars = getattr(args, "chars", None)
    view = getattr(args, "view", "full")
    preview_chars = getattr(args, "preview_chars", _DEFAULT_PREVIEW_CHARS)
    inspect_only = getattr(args, "inspect", False)
    as_json = getattr(args, "json", False)
    expected_sha256 = getattr(args, "sha256", None)
    expected_selection_id = getattr(args, "selection_id", None)
    leaf = getattr(args, "leaf", None)

    if tail and cursor is not None:
        return _continue_error(args, "invalid_arguments", "Cannot combine --tail and --cursor")
    if inspect_only and (tail or cursor is not None or chars is not None):
        return _continue_error(args, "invalid_arguments", "Cannot combine --inspect with paging options")
    if type(preview_chars) is not int or preview_chars < 0:
        return _continue_error(args, "invalid_preview_chars")

    try:
        result = DistillationEngine().read_dialogue(
            target, provider=args.provider, after=args.after, full=args.full, leaf=leaf
        )
        text, info = render_continue(
            result, view=view, preview_chars=preview_chars, full=args.full, after=args.after
        )
    except ClaudeBranchReadError as exc:
        return _continue_error(args, exc.reason, exc.reason, **exc.details)
    except ValueError as exc:
        raw = str(exc)
        if raw.startswith("unknown_leaf:"):
            return _continue_error(args, "unknown_leaf", raw, leaf_uuid=raw.split(":", 1)[1])
        known = {
            "invalid_transcript", "transcript_too_large", "corrupted_jsonl",
            "handoff_anchor_unverified", "leaf_unsupported_for_provider",
            "invalid_view", "invalid_preview_chars",
        }
        return _continue_error(args, raw if raw in known else "continue_failed", raw)
    except Exception as exc:
        return _continue_error(args, "continue_failed", str(exc))

    if expected_sha256 is not None and expected_sha256 != info["sha256"]:
        return _continue_error(args, "source_changed", "source_changed", sha256=info["sha256"])
    if expected_selection_id is not None and expected_selection_id != info["selection_id"]:
        return _continue_error(args, "selection_changed", "selection_changed", selection_id=info["selection_id"])

    if inspect_only:
        print(json.dumps(info, ensure_ascii=False))
        return 0

    paging = tail or cursor is not None or chars is not None or as_json
    if not paging:
        sys.stdout.write(text)
        return 0

    page_chars = _MAX_PAGE_CHARS if chars is None else chars
    if type(page_chars) is not int or not 1 <= page_chars <= _MAX_PAGE_CHARS:
        return _continue_error(args, "invalid_cursor", f"--chars must be between 1 and {_MAX_PAGE_CHARS}")
    total = len(text)
    start = max(0, total - page_chars) if tail else (0 if cursor is None else cursor)
    if type(start) is not int or start < 0 or start > total:
        return _continue_error(args, "invalid_cursor", f"--cursor must be between 0 and {total}")
    end = min(total, start + page_chars)
    page_text = text[start:end]
    next_cursor = None if end == total else end
    prev_cursor = max(0, start - page_chars) if start > 0 else None
    prev_chars = min(start, page_chars) if start > 0 else None

    if as_json:
        print(json.dumps({
            "result": "PAGE",
            "reader_version": info["reader_version"],
            "provider": info["provider"],
            "session_id": info["session_id"],
            "leaf_uuid": info["leaf_uuid"],
            "view": info["view"],
            "history": info["history"],
            "sha256": info["sha256"],
            "full_sha256": info["full_sha256"],
            "selection_id": info["selection_id"],
            "start": start,
            "end": end,
            "total": total,
            "next_cursor": next_cursor,
            "prev_cursor": prev_cursor,
            "prev_chars": prev_chars,
            "done": end == total,
            "at_start": start == 0,
            "text": page_text,
            "limitations": info["limitations"],
            "selection_complete": info["selection_complete"],
            "deferred_reports": info["deferred_reports"],
        }, ensure_ascii=False))
        return 0

    sys.stdout.write(page_text)
    return 0


def handle_run(args: argparse.Namespace) -> int:
    from opena2a.handoff.engine import DistillationEngine
    from opena2a.handoff.outputs.handoff_envelope import HandoffEnvelopeGenerator
    from opena2a.handoff.outputs.playbook_generator import PlaybookGenerator
    target = _source_target(args)
    if not target:
        print("Error: Must specify one of --session, --file, or --dir", file=sys.stderr)
        return 1

    engine = DistillationEngine()
    try:
        result = engine.distill(target, provider=args.provider)
    except Exception as e:
        print(f"Error during distillation: {e}", file=sys.stderr)
        return 2

    playbook_path, handoff_path = None, None
    try:
        if args.output_playbook:
            playbook_path = PlaybookGenerator(title=args.title).write_to_file(result, args.output_playbook)
        if args.output_handoff:
            handoff_path = HandoffEnvelopeGenerator().write_to_file(result, args.output_handoff)
    except OSError:
        print("Error: output_write_failed", file=sys.stderr)
        return 2

    # Print summary
    duration_ms = result.metrics.get("duration_ms", 0)
    print(f"[session-distill] Successfully distilled session '{result.session_id}' in {duration_ms:.2f}ms")
    print(f"  Provider: {result.provider}")
    print(f"  Raw turns: {result.raw_turns_count} -> Cleaned turns: {len(result.cleaned_turns)}")
    print(f"  Decisions extracted: {len(result.decisions)}")
    print(f"  Anti-patterns recorded: {len(result.anti_patterns)}")
    print(f"  Anchors identified: {len(result.anchors)}")

    if playbook_path is not None:
        print(f"  Playbook written to: {playbook_path}")
    if handoff_path is not None:
        print(f"  Handoff envelope written to: {handoff_path}")
    _print_distill_brief(result)
    return 0


def handle_inspect(args: argparse.Namespace) -> int:
    from opena2a.handoff.engine import DistillationEngine

    engine = DistillationEngine()
    try:
        result = engine.distill(args.target, provider=args.provider)
    except Exception as e:
        print(f"Error inspecting target: {e}", file=sys.stderr)
        return 2

    duration_ms = result.metrics.get("duration_ms", 0)
    print("========================================")
    print(f"  Session ID: {result.session_id}")
    print(f"  Provider:   {result.provider}")
    print(f"  Parse Time: {duration_ms:.2f} ms")
    print(f"  Raw Turns:  {result.raw_turns_count}")
    print(f"  Clean Turns:{len(result.cleaned_turns)}")
    print(f"  Decisions:  {len(result.decisions)}")
    print(f"  Anchors:    {len(result.anchors)}")
    print(f"  Anti-Patterns: {len(result.anti_patterns)}")
    print("========================================")
    _print_distill_brief(result)
    return 0


def handle_search(args: argparse.Namespace) -> int:
    from opena2a.handoff.search.router import search_sessions

    query = (args.query or "").strip()
    if len(query) < 3:
        print("Error: query must be at least 3 characters", file=sys.stderr)
        return 2
    paths = [Path(path) for path in (args.path or [])]
    if paths:
        discover = False
    elif args.db:
        discover = False
    else:
        discover = True
    try:
        envelope = search_sessions(
            query,
            project=args.project,
            limit=args.limit,
            paths=paths or None,
            db_path=Path(args.db) if args.db else None,
            engine=args.engine,
            discover=discover,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(envelope.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_search_text(envelope))
    return 0


def handle_send(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone
    from opena2a.daemon.delivery import atomic_private_text

    envelope = {
        "schema_version": "1.0.0",
        "protocol": "A2A-Handoff-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "handoff_mode": "sender_online",
        "task_id": args.task,
        "from_agent": args.from_agent,
        "to_agent": args.to_agent,
        "summary": args.summary,
        "decisions": [
            {"id": f"DEC-{i+1:03d}", "description": dec, "state": "ACCEPTED"}
            for i, dec in enumerate(args.decision)
        ],
        "anti_patterns": [
            {"id": f"AVOID-{i+1:03d}", "avoid": ap, "reason": "superseded or failed"}
            for i, ap in enumerate(args.anti_pattern)
        ],
    }

    formatted = json.dumps(envelope, indent=2, ensure_ascii=False)
    if args.output:
        try:
            out_path = Path(args.output).resolve()
            atomic_private_text(out_path, formatted)
        except OSError:
            print("Error: output_write_failed", file=sys.stderr)
            return 2
        print(f"[handoff send] Handoff envelope successfully written to: {out_path}")
    else:
        print(formatted)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = create_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 1

    if args.command in ("run", "distill"):
        return handle_run(args)
    elif args.command == "send":
        return handle_send(args)
    elif args.command == "inspect":
        return handle_inspect(args)
    elif args.command == "search":
        return handle_search(args)

    return 0


def session_main(argv: Optional[List[str]] = None, *, prog: str = "opena2a handoff") -> int:
    """Entry point for ``session handoff|distill|search``."""

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_continue = (
        bool(raw_argv)
        and raw_argv[0] == "continue"
        and any(flag in raw_argv[1:] for flag in ("--json", "--inspect"))
    )
    parser_cls = _JsonArgParser if json_continue else argparse.ArgumentParser
    parser = parser_cls(
        prog=prog,
        description="Find a session, analyze it, or hand it to the next session.",
    )
    parser.add_argument("--version", action="version", version=f"{prog} {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    _add_handoff_arguments(commands.add_parser("handoff", help="Previous session writes a short handoff."))
    continuation = commands.add_parser("continue", help="Print the cropped dialogue for the calling agent.")
    _add_continue_arguments(continuation)
    _add_distill_arguments(
        commands.add_parser("distill", help="Next session analyzes a known previous session."),
        with_inspect=True,
    )
    _add_search_arguments(commands.add_parser("search", help="Find sessions that match a query."))
    try:
        args = parser.parse_args(raw_argv)
    except _ContinueArgError:
        print(json.dumps({"result": "ERROR", "code": "invalid_arguments"}, ensure_ascii=False))
        return 2
    if args.command == "handoff":
        return handle_send(args)
    if args.command == "continue":
        return handle_continue(args)
    if args.command == "distill":
        return _dispatch_distill(args)
    if args.command == "search":
        return handle_search(args)
    parser.print_help()
    return 1


def handoff_main(argv: Optional[List[str]] = None) -> int:
    """Entry point for the ``session-handoff`` console script."""

    parser = argparse.ArgumentParser(
        prog="session-handoff",
        description="Previous session writes a short handoff for the next session.",
    )
    parser.add_argument("--version", action="version", version=f"session-handoff {__version__}")
    _add_handoff_arguments(parser)
    return handle_send(parser.parse_args(argv))


def distill_main(argv: Optional[List[str]] = None) -> int:
    """Entry point for ``session-distill``.

    A leading ``run``, ``inspect``, ``send``, or ``search`` keeps the older CLI.
    Any other invocation analyzes one known session.
    """

    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in _LEGACY_COMMANDS:
        return main(args)
    parser = argparse.ArgumentParser(
        prog="session-distill",
        description="Next session analyzes a known previous session.",
    )
    parser.add_argument("--version", action="version", version=f"session-distill {__version__}")
    _add_distill_arguments(parser, with_inspect=True)
    return _dispatch_distill(parser.parse_args(args))


def continue_main(argv: Optional[List[str]] = None) -> int:
    """Entry point for ``session-continue``.

    Prints the cropped user/public dialogue. The calling agent reads this
    stdout. Decision pruning stays in ``session-distill``.
    """

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = any(flag in raw_argv for flag in ("--json", "--inspect"))
    parser_cls = _JsonArgParser if json_mode else argparse.ArgumentParser
    parser = parser_cls(
        prog="session-continue",
        description="Print a previous session's user messages and public replies.",
    )
    parser.add_argument("--version", action="version", version=f"session-continue {__version__}")
    _add_continue_arguments(parser)
    try:
        args = parser.parse_args(raw_argv)
    except _ContinueArgError:
        print(json.dumps({"result": "ERROR", "code": "invalid_arguments"}, ensure_ascii=False))
        return 2
    return handle_continue(args)


def search_main(argv: Optional[List[str]] = None) -> int:
    """Entry point for the ``session-search`` console script."""

    parser = argparse.ArgumentParser(
        prog="session-search",
        description="Find sessions that match a query.",
    )
    parser.add_argument("--version", action="version", version=f"session-search {__version__}")
    _add_search_arguments(parser)
    return handle_search(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
