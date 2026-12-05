"""Select and page public Claude Code dialogue from an explicit JSONL transcript."""

from collections import Counter
from hashlib import sha256 as _sha256
import json
import math
import os
from pathlib import Path
import re
import stat


_READER_VERSION = 6
_MAX_SOURCE_BYTES = 128 * 1024 * 1024
_MAX_PAGE_CHARS = 12000
_REPORT_THRESHOLD = 1200
_DEFAULT_PREVIEW_CHARS = 500
_HISTORIES = ('latest', 'full')


class ClaudeBranchReadError(Exception):
    def __init__(self, reason: str, **details):
        super().__init__(reason)
        self.reason = reason
        self.details = details


def _read_source(path, *, max_bytes=_MAX_SOURCE_BYTES):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ClaudeBranchReadError('invalid_transcript')
        flags = getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with open(path, 'rb', opener=lambda name, mode: os.open(name, mode | flags)) as source:
            meta = os.fstat(source.fileno())
            if not stat.S_ISREG(meta.st_mode):
                raise ClaudeBranchReadError('invalid_transcript')
            if meta.st_size > max_bytes:
                raise ClaudeBranchReadError('transcript_too_large', max_bytes=max_bytes)
            raw = source.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ClaudeBranchReadError('transcript_too_large', max_bytes=max_bytes)
            return raw
    except OSError as error:
        raise ClaudeBranchReadError('transcript_unavailable') from error
    except ValueError as error:
        raise ClaudeBranchReadError('invalid_transcript') from error


def _reject_json_constant(value):
    raise ValueError(value)


def _parse_rows(raw):
    rows = []
    line = 0
    try:
        for line, record in enumerate(raw.decode('utf-8').split('\n'), 1):
            if not record.strip():
                continue
            row = json.loads(record, parse_constant=_reject_json_constant)
            if not isinstance(row, dict):
                raise ValueError('record must be an object')
            rows.append((line, row))
    except (ValueError, RecursionError) as error:
        raise ClaudeBranchReadError('invalid_jsonl', line=line) from error
    return rows


def _uuid_field(row, field, line):
    value = row.get(field)
    if value is not None and not isinstance(value, str):
        raise ClaudeBranchReadError('invalid_uuid', line=line, field=field)
    return value


def _is_compact_boundary(row):
    return row.get('type') == 'system' and row.get('subtype') == 'compact_boundary'


def preserved_uuids(boundary):
    """Messages a compaction kept verbatim after its summary."""
    meta = boundary.get('compactMetadata')
    kept = meta.get('preservedMessages') if isinstance(meta, dict) else None
    if not isinstance(kept, dict):
        return set()
    return {uid for key in ('uuids', 'allUuids') if isinstance(kept.get(key), list)
            for uid in kept[key] if isinstance(uid, str)}


def _trace_branch(nodes, parents, leaf):
    chain, limitations = set(), set()
    uid = leaf
    while uid:
        if uid in chain:
            raise ClaudeBranchReadError('parent_cycle', uuid=uid)
        if uid not in nodes:
            limitations.add(f'missing_parent:{uid}')
            break
        chain.add(uid)
        uid = parents[uid]
    return chain, limitations


def resolve_hint_leaf(rows, nodes, parents, conversations, *, strict=False):
    """Resolve the active leaf from the latest usable non-sidechain last-prompt hint.

    When conversation lines follow the hint, advance only along post-hint
    non-sidechain descendants to the newest written conversation node so
    in-flight or interrupted tail dialogue is included without resurrecting
    pre-hint abandoned branches.
    """
    if not conversations:
        return None
    newest = max(nodes[uid][0] for uid in conversations)
    hint = hint_line = None
    for line, row in reversed(rows):
        if row.get('type') == 'last-prompt':
            candidate = _uuid_field(row, 'leafUuid', line) if strict else row.get('leafUuid')
            if isinstance(candidate, str) and candidate in nodes and not nodes[candidate][1].get('isSidechain'):
                hint, hint_line = candidate, line
                break
    if hint is None:
        return None
    cutoff = max(hint_line, nodes[hint][0])
    if cutoff >= newest:
        return hint
    children = {}
    for uid, (line, row) in nodes.items():
        if not row.get('isSidechain') and (line > cutoff or uid not in conversations):
            children.setdefault(parents[uid], []).append(uid)
    descendants, stack = set(), [hint]
    while stack:
        current = stack.pop()
        for child in children.get(current, ()):
            if child not in descendants:
                descendants.add(child)
                stack.append(child)
    after_hint = [uid for uid in descendants if uid in conversations and nodes[uid][0] > cutoff]
    return max(after_hint, key=lambda uid: nodes[uid][0]) if after_hint else hint


def resolve_unique_tip(nodes, parents, conversations):
    """Resolve the unique non-sidechain conversation tip when no last-prompt hint exists."""
    non_sidechain_parents = {parents[uid] for uid, (_, row) in nodes.items() if not row.get('isSidechain')}
    tips = set()
    for uid, (_, row) in nodes.items():
        if uid in non_sidechain_parents or row.get('isSidechain'):
            continue
        walked = set()
        while uid in nodes and uid not in walked:
            if uid in conversations:
                tips.add(uid)
                break
            walked.add(uid)
            uid = parents[uid]
    if len(tips) != 1:
        if not tips:
            # A cycle can consume every tip, even without an explicit leaf.
            _trace_branch(nodes, parents, min(conversations))
        raise ClaudeBranchReadError('ambiguous_branch', candidate_leaves=sorted(tips))
    tip, = tips
    return tip


def _select_branch(rows, requested):
    nodes, parents = {}, {}
    for line, row in rows:
        uid = _uuid_field(row, 'uuid', line)
        if uid:
            if uid in nodes and nodes[uid][1] != row:
                raise ClaudeBranchReadError('conflicting_uuid', uuid=uid)
            nodes[uid] = (line, row)
            parents[uid] = _uuid_field(row, 'parentUuid', line)
    for uid, (line, row) in nodes.items():
        if parents[uid] is None and _is_compact_boundary(row):
            # A compaction restarts the parent chain; the dialogue continues from its logical parent.
            logical = _uuid_field(row, 'logicalParentUuid', line)
            if logical in nodes:
                parents[uid] = logical
    conversations = {uid for uid, (_, row) in nodes.items()
                     if row.get('type') in ('user', 'assistant') and not row.get('isSidechain')}
    if not conversations:
        raise ClaudeBranchReadError('unsupported_format', supported='Claude Code JSONL with uuid/parentUuid')
    leaf = requested
    if leaf is None:
        leaf = resolve_hint_leaf(rows, nodes, parents, conversations, strict=True)
    if leaf is None:
        leaf = resolve_unique_tip(nodes, parents, conversations)
    if not isinstance(leaf, str) or leaf not in nodes:
        raise ClaudeBranchReadError('unknown_leaf', leaf_uuid=leaf)
    chain, limitations = _trace_branch(nodes, parents, leaf)
    return chain, leaf, limitations, len(conversations - chain)


def _provenance(row, text):
    if row.get('type') == 'assistant':
        return 'assistant_public'
    if row.get('isCompactSummary'):
        return 'compaction_summary'
    origin = row.get('origin')
    kind = origin.get('kind') if isinstance(origin, dict) else None
    if kind != 'human' and (kind == 'task-notification'
                            or text.lstrip().startswith(('<task-notification>', '<teammate-message', '[AO-A2A:'))):
        return 'agent_report'
    if (kind != 'human' and text.startswith('Base directory for this skill:')) or row.get('isMeta') or row.get('isSynthetic'):
        return 'injected_reference'
    return 'user_text' if kind == 'human' else 'user_text_origin_unknown'


def _report_identity(text):
    """Match provider IDs and the exact report text."""
    if not text.lstrip().startswith('<task-notification>'):
        return None
    ids = []
    for tag in ('task-id', 'tool-use-id'):
        matches = re.findall(rf'<{tag}>([^<>]+)</{tag}>', text)
        if len(matches) != 1 or not matches[0].strip():
            return None
        ids.append(matches[0].strip())
    return (*ids, _sha256(text.encode()).hexdigest())


def _content_blocks(row, line):
    message = row.get('message')
    if not isinstance(message, dict):
        raise ClaudeBranchReadError('invalid_message', line=line)
    return message.get('content', [])


def _off_branch_category(row, line):
    blocks = _content_blocks(row, line)
    text = blocks if isinstance(blocks, str) else ''
    if isinstance(blocks, list):
        text = '\n'.join(block['text'] for block in blocks if isinstance(block, dict)
                         and block.get('type') == 'text' and isinstance(block.get('text'), str))
    if text.strip():
        return _provenance(row, text)
    if isinstance(blocks, list) and blocks and all(
        isinstance(block, dict) and block.get('type') == 'tool_result' for block in blocks
    ):
        return 'tool_result_only'
    return 'non_public_text'


def _dialogue_text(row, line, excluded, limitations):
    blocks = _content_blocks(row, line)
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        raise ClaudeBranchReadError('invalid_content', line=line)
    text = []
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get('type', 'unknown'), str):
            raise ClaudeBranchReadError('invalid_content_block', line=line)
        kind = block.get('type', 'unknown')
        if kind == 'text' and isinstance(block.get('text'), str):
            text.append(block['text'])
        else:
            excluded[kind] += 1
            if kind not in ('tool_use', 'tool_result', 'thinking', 'redacted_thinking'):
                limitations.add(f'nontext_content:{kind}')
    return '\n'.join(text)


def _public_messages(rows, chain, limitations, history):
    off_branch, excluded, ignored = Counter(), Counter(), Counter()
    messages, linked_inputs = [], set()
    summaries = [line for line, row in rows if row.get('isCompactSummary') and row.get('uuid') in chain]
    latest_summary = summaries[-1] if summaries else None
    boundaries = [row for _, row in rows if _is_compact_boundary(row) and row.get('uuid') in chain]
    preserved = preserved_uuids(boundaries[-1]) if boundaries else set()
    for line, row in rows:
        role, uid = row.get('type'), row.get('uuid')
        attachment = row.get('attachment')
        queued_command = (role == 'attachment' and isinstance(attachment, dict)
                          and attachment.get('type') == 'queued_command')
        queued_operation = role == 'queue-operation' and row.get('operation') == 'enqueue'
        branch = 'selected'
        if uid not in chain:
            if role in ('user', 'assistant') and not row.get('isSidechain'):
                category = _off_branch_category(row, line)
                off_branch[category] += 1
                if category not in ('user_text', 'user_text_origin_unknown'):
                    continue
                branch = 'off-branch-unverified'
                limitations.add('off_branch_user_inputs')
            elif queued_command or queued_operation:
                branch = 'unlinked-queue'
                limitations.add('unlinked_queue_records')
            else:
                continue

        origin = None
        if role in ('user', 'assistant'):
            text = _dialogue_text(row, line, excluded, limitations)
            category = _provenance(row, text)
            origin = row.get('origin')
        elif queued_operation or queued_command:
            text = row.get('content') if queued_operation else attachment.get('prompt')
            if not isinstance(text, str):
                limitations.add('unsupported_queue_content')
                continue
            if queued_operation:
                limitations.add('unlinked_queue_records')
            else:
                origin = attachment.get('origin')
            category = 'agent_report' if _provenance({'origin': origin}, text) == 'agent_report' else 'queued_input'
            if queued_command:
                source = _uuid_field(attachment, 'source_uuid', line)
                # Only provider linkage can identify a queued copy of the same input.
                if source and (source in chain or source in linked_inputs) and category != 'agent_report':
                    ignored['linked_queue_duplicate'] += 1
                    continue
                if source:
                    linked_inputs.add(source)
        else:
            kind = 'attachment:' + str(attachment.get('type')) if role == 'attachment' and isinstance(attachment, dict) else str(role)
            ignored[kind] += 1
            continue
        if category == 'injected_reference' or (category == 'compaction_summary' and line != latest_summary):
            ignored[category] += 1
            continue
        if (history == 'latest' and category == 'assistant_public' and latest_summary is not None
                and line < latest_summary and uid not in preserved):
            ignored['replaced_by_summary'] += 1
            continue
        if text.strip():
            source = dict(source_line=line, uuid=uid, branch=branch, origin=origin, timestamp=row.get('timestamp'))
            messages.append(dict(category=category, text=text, sources=[source]))
    return messages, off_branch, excluded, ignored


def _deduplicate_reports(messages):
    unique, reports, saved = [], {}, 0
    for message in messages:
        text = message['text']
        key = _report_identity(text) if message['category'] == 'agent_report' else None
        if key and key in reports:
            reports[key]['sources'].extend(message['sources'])
            saved += len(text)
        else:
            unique.append(message)
            if key:
                reports[key] = message
    return unique, saved


def _selection_id(digest, leaf, view, preview_chars, history):
    render_options = [_READER_VERSION, digest, leaf, view, preview_chars if view == 'layered' else None, history]
    return _sha256(json.dumps(render_options).encode()).hexdigest()


def _render(path, messages, digest, leaf, view, preview_chars, max_chars, history):
    chunks, deferred, duplicates = [], [], []
    full_characters = selected_characters = 0
    for index, message in enumerate(messages, 1):
        sources = message['sources']
        first = sources[0]
        lines = [source['source_line'] for source in sources]
        if len(lines) > 1:
            duplicates.append(dict(message=index, source_lines=lines, sources=sources))
        line_numbers = ','.join(map(str, lines))
        header = (f'\n### Message {index} [{message["category"]}; {first["branch"]}; '
                  f'lines={line_numbers}; {first["timestamp"]}]\n')
        text = message['text']
        full_start = full_characters
        full_characters += len(header) + len(text) + 1
        if view == 'layered' and message['category'] == 'agent_report' and len(text) > max(_REPORT_THRESHOLD, preview_chars):
            full_selection_id = _selection_id(digest, leaf, 'full', preview_chars, history)
            deferred.append(dict(
                message=index, characters=len(text), sources=sources, full_selection_id=full_selection_id,
                full_start=full_start, full_end=full_characters,
                read_argv=['opena2a', 'session', 'read', '--transcript', str(path), '--sha256', digest,
                           '--leaf', leaf, '--view', 'full', *(('--history', 'full') if history == 'full' else ()),
                           '--selection-id', full_selection_id, '--cursor', str(full_start),
                           '--chars', str(min(full_characters - full_start, _MAX_PAGE_CHARS))],
            ))
            text = text[:preview_chars] + f'\n[DEFERRED report {index}: preview only. See deferred_reports for the full text.]'
        selected_characters += len(header) + len(text) + 1
        if max_chars is not None and selected_characters > max_chars:
            raise ClaudeBranchReadError('selection_too_large', max_chars=max_chars)
        chunks.extend((header, text, '\n'))
    return ''.join(chunks), full_characters, deferred, duplicates


def _selection(path, *, view, leaf, preview_chars, history='latest', expected_sha256=None, max_chars=None):
    if view not in ('full', 'layered'):
        raise ClaudeBranchReadError('invalid_view')
    if history not in _HISTORIES:
        raise ClaudeBranchReadError('invalid_history')
    if type(preview_chars) is not int or preview_chars < 0:
        raise ClaudeBranchReadError('invalid_preview_chars')
    path = Path(path).absolute()
    raw = _read_source(path)
    digest = _sha256(raw).hexdigest()
    if expected_sha256 is not None and expected_sha256 != digest:
        raise ClaudeBranchReadError('source_changed', sha256=digest)
    rows = _parse_rows(raw)
    chain, chosen, limitations, off_branch_records = _select_branch(rows, leaf)
    messages, off_branch, excluded, ignored = _public_messages(rows, chain, limitations, history)
    raw_counts = Counter(message['category'] for message in messages)
    messages, saved = _deduplicate_reports(messages)
    text, full_characters, deferred, duplicates = _render(
        path, messages, digest, chosen, view, preview_chars, max_chars, history,
    )
    info = {
        'result': 'SELECTED', 'reader_version': _READER_VERSION, 'provider': 'claude', 'transcript': str(path),
        'sha256': digest, 'leaf_uuid': chosen, 'source_records': len(rows), 'view': view, 'history': history,
        'compactions': sum(1 for _, row in rows if _is_compact_boundary(row) and row.get('uuid') in chain),
        'selection_id': _selection_id(digest, chosen, view, preview_chars, history),
        'selected_messages': len(messages), 'selected_characters': len(text), 'full_characters': full_characters,
        'raw_counts': dict(raw_counts), 'duplicate_reports': sum(len(d['sources']) - 1 for d in duplicates),
        'duplicate_characters_saved': saved, 'report_duplicates': duplicates, 'deferred_reports': deferred,
        'deferred_characters': sum(d['characters'] for d in deferred),
        'estimated_tokens_range': [math.ceil(len(text) / 4), len(text)],
        'token_estimate_note': 'Rough character-based planning range independent of tokenizer and UI context usage.',
        'counts': dict(Counter(message['category'] for message in messages)),
        'excluded_blocks': dict(excluded), 'ignored_records': dict(ignored),
        'off_branch_records': off_branch_records, 'off_branch_counts': dict(off_branch),
        'limitations': sorted(limitations), 'selection_complete': not limitations, 'agent_read_verified': False,
        'time_range': [messages[i]['sources'][0]['timestamp'] for i in (0, -1)] if messages else [],
        'semantics': 'Selection and page delivery do not establish that an agent read the text.',
    }
    return info, text


def inspect_transcript(
    path: Path | str, *, view: str = 'full', leaf: str | None = None, preview_chars: int = _DEFAULT_PREVIEW_CHARS,
    history: str = 'latest',
) -> dict:
    """Describe a selection and provide the digest and identity required for paging.

    The ``latest`` history replaces assistant replies before the latest compaction summary
    with that summary, as session continue does; ``full`` keeps them.
    """
    info, _ = _selection(path, view=view, leaf=leaf, preview_chars=preview_chars, history=history)
    return info


def read_transcript_page(
    path: Path | str, *, view: str = 'full', leaf: str | None = None, sha256: str, selection_id: str,
    cursor: int = 0, chars: int = _MAX_PAGE_CHARS, preview_chars: int = _DEFAULT_PREVIEW_CHARS,
    history: str = 'latest',
) -> dict:
    """Return a reproducible slice measured in Unicode characters."""
    if not isinstance(sha256, str):
        raise ClaudeBranchReadError('invalid_sha256')
    if type(cursor) is not int or cursor < 0 or type(chars) is not int or not 1 <= chars <= _MAX_PAGE_CHARS:
        raise ClaudeBranchReadError('invalid_cursor')
    info, text = _selection(path, view=view, leaf=leaf, preview_chars=preview_chars, history=history,
                            expected_sha256=sha256)
    if selection_id != info['selection_id']:
        raise ClaudeBranchReadError('selection_changed', selection_id=info['selection_id'])
    if cursor > len(text):
        raise ClaudeBranchReadError('invalid_cursor')
    end = min(len(text), cursor + chars)
    done = end == len(text)
    return {
        'result': 'PAGE', 'reader_version': _READER_VERSION, 'sha256': info['sha256'], 'leaf_uuid': info['leaf_uuid'],
        'view': view, 'history': history, 'selection_id': info['selection_id'], 'start': cursor, 'end': end, 'total': len(text),
        'next_cursor': None if done else end, 'done': done, 'text': text[cursor:end], 'agent_read_verified': False,
        'coverage': {
            'page_delivery_only': True, 'selection_complete': info['selection_complete'],
            'off_branch_counts': info['off_branch_counts'], 'deferred_report_count': len(info['deferred_reports']),
            'full_public_text_delivered': cursor == 0 and done and not info['deferred_reports'],
        },
        'limitations': info['limitations'],
    }


def read_transcript_full(path: Path | str, *, view: str = 'full', max_chars: int = 2_000_000) -> tuple[str, str]:
    """Read one bounded selection from a single snapshot for in-process callers."""
    if type(max_chars) is not int or max_chars < 0:
        raise ClaudeBranchReadError('invalid_max_chars')
    info, text = _selection(path, view=view, leaf=None, preview_chars=_DEFAULT_PREVIEW_CHARS, max_chars=max_chars)
    complete = info['selection_complete'] and not info['deferred_reports']
    return text, 'claude_branch_reader' if complete else 'claude_branch_reader_partial'
