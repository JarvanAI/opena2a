"""Exercise the native Claude Code reader using synthetic transcripts."""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def turn(uuid, parent, text, *, role='user', **fields):
    return dict(type=role, uuid=uuid, parentUuid=parent, message={'content': text}, **fields)


def report(body, *, task='fixture-task', tool='fixture-tool'):
    return (f'<task-notification><task-id>{task}</task-id><tool-use-id>{tool}</tool-use-id>'
            f'<summary>{body}</summary></task-notification>')


class ClaudeBranchReaderTests(unittest.TestCase):
    def setUp(self):
        from opena2a.sessions import claude_branch_reader

        self.reader = claude_branch_reader
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'session.jsonl'

    def write(self, *rows):
        self.path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows),
                             encoding='utf-8')

    def inspect(self, **options):
        return self.reader.inspect_transcript(self.path, **options)

    def page(self, selection=None, **options):
        if selection is None:
            selection = self.inspect()
        return self.reader.read_transcript_page(
            self.path, **(dict(sha256=selection['sha256'], selection_id=selection['selection_id'],
                              view=selection['view'], leaf=selection['leaf_uuid']) | options),
        )

    def test_last_prompt_selects_branch_and_retains_off_branch_human_input_in_order(self):
        self.write(
            turn('root', None, 'Initial request'),
            turn('old', 'root', 'Discarded assistant reply', role='assistant'),
            turn('correction', 'old', 'Human correction', origin={'kind': 'human'}),
            turn('new', 'root', 'Selected reply', role='assistant'),
            turn('unlinked', None, 'Input without origin'),
            turn('side', 'new', 'Sidechain message', isSidechain=True),
            {'type': 'last-prompt', 'leafUuid': 'new'},
        )
        info = self.inspect()
        body = self.page(info)['text']
        self.assertEqual(info['leaf_uuid'], 'new')
        self.assertEqual(info['off_branch_counts'],
                         {'assistant_public': 1, 'user_text': 1, 'user_text_origin_unknown': 1})
        self.assertFalse(info['selection_complete'])
        self.assertIn('[user_text; off-branch-unverified; lines=3;', body)
        self.assertIn('[user_text_origin_unknown; off-branch-unverified; lines=5;', body)
        self.assertLess(body.index('Human correction'), body.index('Selected reply'))
        self.assertNotIn('Discarded assistant reply', body)
        self.assertNotIn('Sidechain message', body)
        self.assertEqual(self.reader.read_transcript_full(self.path), (body, 'claude_branch_reader_partial'))

    def test_unique_leaf_backs_through_metadata_and_ignores_stale_hint(self):
        self.write(
            turn('root', None, 'First'),
            {'type': 'last-prompt', 'leafUuid': 'root'},
            {'type': 'metadata', 'uuid': 'middle', 'parentUuid': 'root'},
            turn('reply', 'middle', 'Second', role='assistant'),
            {'type': 'metadata', 'uuid': 'tail', 'parentUuid': 'reply'},
            turn('side', 'root', 'Sidechain', isSidechain=True),
        )
        info = self.inspect()
        self.assertEqual(info['leaf_uuid'], 'reply')
        self.assertTrue(info['selection_complete'])
        body = self.page(info)['text']
        self.assertLess(body.index('First'), body.index('Second'))
        self.assertEqual(self.reader.read_transcript_full(self.path), (body, 'claude_branch_reader'))
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^selection_too_large$'):
            self.reader.read_transcript_full(self.path, max_chars=len(body) - 1)

    def test_ambiguous_leaves_require_explicit_selection(self):
        self.write(turn('root', None, 'Initial'),
                   turn('z-tip', 'root', 'First reply', role='assistant'),
                   turn('a-tip', 'root', 'Second reply', role='assistant'))
        with self.assertRaises(self.reader.ClaudeBranchReadError) as error:
            self.inspect()
        self.assertEqual(error.exception.reason, 'ambiguous_branch')
        self.assertEqual(error.exception.details['candidate_leaves'], ['a-tip', 'z-tip'])
        self.assertIn('First reply', self.page(self.inspect(leaf='z-tip'))['text'])
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^unknown_leaf$'):
            self.inspect(leaf='missing')

    def test_parent_cycle_and_conflicting_uuid_are_rejected(self):
        self.write(turn('one', 'two', 'First'), turn('two', 'one', 'Second'))
        for leaf in (None, 'one'):
            with self.subTest(leaf=leaf):
                with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^parent_cycle$'):
                    self.inspect(leaf=leaf)
        self.write(turn('one', None, 'First'), turn('one', None, 'Conflicting copy'))
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^conflicting_uuid$'):
            self.inspect()

    def test_missing_parent_limits_coverage_without_guessing_an_ancestor(self):
        self.write(turn('unrelated', None, 'Unrelated reply', role='assistant'),
                   turn('reply', 'absent', 'Selected reply', role='assistant'),
                   {'type': 'last-prompt', 'leafUuid': 'reply'})
        selection = self.inspect()
        self.assertEqual(selection['limitations'], ['missing_parent:absent'])
        self.assertNotIn('Unrelated reply', self.page(selection)['text'])

    def test_queue_records_are_preserved_with_only_provider_linked_input_folded(self):
        self.write(
            turn('root', None, 'Initial'),
            turn('reply', 'root', 'Reply', role='assistant'),
            {'type': 'user', 'message': {'content': 'Unlinked human correction'}},
            {'type': 'queue-operation', 'operation': 'enqueue', 'content': 'Queued input'},
            {'type': 'queue-operation', 'operation': 'dequeue', 'content': 'Queue bookkeeping'},
            {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'Next queued input'}},
            {'type': 'attachment', 'attachment': {'type': 'queued_command', 'prompt': 'Duplicate initial',
                                                  'source_uuid': 'root'}},
        )
        info = self.inspect()
        body = self.page(info)['text']
        self.assertIn('[user_text_origin_unknown; off-branch-unverified; lines=3;', body)
        self.assertIn('[queued_input; unlinked-queue; lines=4;', body)
        self.assertLess(body.index('Queued input'), body.index('Next queued input'))
        self.assertNotIn('Duplicate initial', body)
        self.assertNotIn('Queue bookkeeping', body)
        self.assertEqual(info['ignored_records']['linked_queue_duplicate'], 1)

    def test_non_enqueue_operations_on_the_selected_branch_are_ignored(self):
        self.write(
            turn('root', None, 'Initial request'),
            dict(type='queue-operation', operation='dequeue', uuid='dequeue', parentUuid='root',
                 content='Dequeued payload'),
            dict(type='queue-operation', operation='remove', uuid='remove', parentUuid='dequeue',
                 content='Removed payload'),
            turn('reply', 'remove', 'Public reply', role='assistant'),
        )
        selection = self.inspect()
        body = self.page(selection)['text']
        self.assertNotIn('Dequeued payload', body)
        self.assertNotIn('Removed payload', body)
        self.assertEqual(selection['ignored_records'], {'queue-operation': 2})
        self.assertTrue(selection['selection_complete'])
        previous_id = sha256(json.dumps([3, selection['sha256'], 'reply', 'full', None]).encode()).hexdigest()
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^selection_changed$'):
            self.page(selection, selection_id=previous_id)

    def test_reports_deduplicate_only_with_both_ids_and_identical_body(self):
        original = report('Synthetic report')
        changed = report('Updated report')
        different_tool = report('Synthetic report', tool='other-tool')
        incomplete = '<task-notification><task-id>fixture</task-id>Missing tool</task-notification>'
        texts = [original, original, changed, different_tool, incomplete, incomplete,
                 'Human text', 'Human text', original, original]
        self.write(*(turn(f'turn-{index}', f'turn-{index - 1}' if index else None, body,
                          **({'origin': {'kind': 'human'}} if index >= 6 else {}))
                     for index, body in enumerate(texts)))
        info = self.inspect()
        text = self.page(info)['text']
        self.assertEqual(info['raw_counts'], {'agent_report': 6, 'user_text': 4})
        self.assertEqual(info['duplicate_reports'], 1)
        self.assertEqual(info['report_duplicates'][0]['source_lines'], [1, 2])
        self.assertEqual(info['duplicate_characters_saved'], len(original))
        self.assertEqual(text.count(original), 3)
        self.assertIn(changed, text)
        self.assertIn(different_tool, text)
        self.assertEqual(text.count(incomplete), 2)
        self.assertEqual(text.count('Human text'), 2)

    def test_layered_reports_have_pinned_full_view_expansion(self):
        notification = report('資料' * 7000)
        public = 'Public reply ' * 120
        self.write(turn('request', None, notification),
                   turn('reply', 'request', public, role='assistant'))
        selection = self.inspect(view='layered', preview_chars=60)
        full = self.inspect()
        self.assertEqual(len(selection['deferred_reports']), 1)
        deferred, = selection['deferred_reports']
        self.assertEqual(deferred['characters'], len(notification))
        self.assertEqual(deferred['sources'][0]['source_line'], 1)
        self.assertEqual(deferred['full_selection_id'], full['selection_id'])
        self.assertEqual(selection['full_characters'], full['selected_characters'])
        page = self.page(selection, preview_chars=60)
        self.assertIn(notification[:60], page['text'])
        self.assertNotIn(notification[:61], page['text'])
        self.assertIn(public, page['text'])
        self.assertFalse(page['coverage']['full_public_text_delivered'])
        start, end = deferred['full_start'], deferred['full_end']
        head = self.page(full, cursor=start)
        tail = self.page(full, cursor=head['next_cursor'], chars=end - head['end'])
        self.assertEqual(tail['end'], end)
        self.assertTrue((head['text'] + tail['text']).endswith(notification + '\n'))
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^selection_changed$'):
            self.page(selection, preview_chars=61)

    def test_page_coordinates_are_unicode_characters_and_selections_are_pinned(self):
        self.write(turn('request', None, 'É\u2028测🙂'), turn('reply', 'request', 'Reply', role='assistant'))
        info = self.inspect()
        self.assertEqual(info, self.inspect())
        self.assertEqual(info['sha256'], sha256(self.path.read_bytes()).hexdigest())
        self.assertEqual(self.inspect(leaf='reply')['selection_id'], info['selection_id'])
        whole = self.page(info)
        self.assertIn('É\u2028测🙂', whole['text'])
        self.assertTrue(whole['done'])
        pages, cursor = [], 0
        while cursor is not None:
            chunk = self.page(info, cursor=cursor, chars=7)
            self.assertEqual((chunk['start'], chunk['end']), (cursor, cursor + len(chunk['text'])))
            self.assertEqual(chunk['total'], whole['total'])
            pages.append(chunk['text'])
            cursor = chunk['next_cursor']
        self.assertEqual(''.join(pages), whole['text'])
        self.assertEqual(whole['total'], len(whole['text']))
        self.assertEqual(self.page(info, cursor=whole['total'])['text'], '')
        for options in ({'cursor': -1}, {'cursor': whole['total'] + 1}, {'cursor': True},
                        {'chars': 0}, {'chars': 12001}, {'chars': 1.5}):
            with self.subTest(options=options):
                with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^invalid_cursor$'):
                    self.page(info, **options)
        for options in ({'leaf': 'request'}, {'selection_id': ''}, {'view': 'layered'}):
            with self.subTest(options=options):
                with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^selection_changed$'):
                    self.page(info, **options)
        with self.path.open('ab') as file:
            file.write(b'{')
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^source_changed$'):
            self.page(info)

    def test_invalid_jsonl_and_non_regular_sources_have_fixed_errors(self):
        for payload, line in ((b'{}\n\n{', 3), (b'[]', 1), (b'\xff', 0), (b'{"bad": NaN}', 1)):
            with self.subTest(payload=payload):
                self.path.write_bytes(payload)
                with self.assertRaises(self.reader.ClaudeBranchReadError) as error:
                    self.inspect()
                self.assertEqual((error.exception.reason, error.exception.details), ('invalid_jsonl', {'line': line}))
        link = self.root / 'link.jsonl'
        link.symlink_to(self.path)
        for path in (link, self.root):
            with self.subTest(path=path):
                with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^invalid_transcript$'):
                    self.reader.inspect_transcript(path)
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^transcript_unavailable$'):
            self.reader.inspect_transcript(self.root / 'missing.jsonl')

    def test_raw_source_size_limit_accepts_exact_size_and_rejects_oversize(self):
        self.path.write_bytes(b'1234')
        self.assertEqual(self.reader._read_source(self.path, max_bytes=4), b'1234')
        self.path.write_bytes(b'12345')
        with self.assertRaises(self.reader.ClaudeBranchReadError) as error:
            self.reader._read_source(self.path, max_bytes=4)
        self.assertEqual(error.exception.reason, 'transcript_too_large')
        self.assertEqual(error.exception.details, {'max_bytes': 4})

    def test_read_rejects_a_source_that_grew_after_fstat(self):
        self.path.write_bytes(b'12345')
        earlier_size = SimpleNamespace(st_mode=stat.S_IFREG, st_size=4)
        with patch.object(self.reader.os, 'fstat', return_value=earlier_size):
            with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^transcript_too_large$'):
                self.reader._read_source(self.path, max_bytes=4)

    def test_string_paths_work_for_inspection_and_reading(self):
        self.write(turn('root', None, 'Initial request'))
        path = str(self.path)
        selection = self.reader.inspect_transcript(path)
        page = self.reader.read_transcript_page(
            path, sha256=selection['sha256'], selection_id=selection['selection_id'],
        )
        self.assertEqual(selection, self.inspect())
        self.assertEqual(self.reader.read_transcript_full(path), (page['text'], 'claude_branch_reader'))

    def test_empty_file_has_unsupported_format(self):
        self.path.touch()
        with self.assertRaisesRegex(self.reader.ClaudeBranchReadError, '^unsupported_format$'):
            self.inspect()

    def test_block_filter_keeps_public_text_and_flags_unrecognized_nontext_content(self):
        self.write(turn('root', None, [
            {'type': 'text', 'text': 'Public reply'},
            {'type': 'tool_use', 'text': 'Synthetic tool call'},
            {'type': 'tool_result', 'text': 'Synthetic tool result'},
            {'type': 'thinking', 'text': 'Synthetic thinking'},
            {'type': 'image', 'text': 'Synthetic image'},
        ], role='assistant'))
        selection = self.inspect()
        page = self.page(selection)
        self.assertTrue(page['text'].endswith('Public reply\n'))
        self.assertNotIn('Synthetic', page['text'])
        self.assertEqual(selection['excluded_blocks'], {'tool_use': 1, 'tool_result': 1, 'thinking': 1, 'image': 1})
        self.assertEqual(selection['limitations'], ['nontext_content:image'])

    def test_meta_and_synthetic_turns_are_counted_and_ignored(self):
        self.write(turn('root', None, 'Initial request'),
                   turn('meta', 'root', 'Synthetic metadata', isMeta=True),
                   turn('injected', 'meta', 'Synthetic injection', isSynthetic=True),
                   turn('reply', 'injected', 'Public reply', role='assistant'))
        selection = self.inspect()
        self.assertEqual(selection['ignored_records'], {'injected_reference': 2})
        self.assertEqual(selection['selected_messages'], 2)
        self.assertNotIn('Synthetic', self.page(selection)['text'])

    def compacted(self):
        def boundary(uuid, logical, preserved):
            return dict(type='system', subtype='compact_boundary', uuid=uuid, parentUuid=None,
                        logicalParentUuid=logical, compactMetadata=dict(preservedMessages=dict(
                            anchorUuid='x', uuids=preserved, allUuids=preserved)))

        # No last-prompt record: the leaf must resolve across the boundaries.
        self.write(turn('u1', None, 'First request'),
                   turn('a1', 'u1', 'First reply', role='assistant'),
                   boundary('b1', 'a1', ['a1']),
                   turn('s1', 'b1', 'Old summary', isCompactSummary=True),
                   turn('u2', 's1', 'Second request'),
                   turn('a2', 'u2', 'Second reply', role='assistant'),
                   turn('p2', 'a2', 'Preserved reply', role='assistant'),
                   boundary('b2', 'p2', ['p2']),
                   turn('s2', 'b2', 'Latest summary', isCompactSummary=True),
                   turn('u3', 's2', 'Third request'),
                   turn('a3', 'u3', 'Third reply', role='assistant'))

    def test_compaction_joins_segments_and_latest_summary_replaces_earlier_replies(self):
        self.compacted()
        selection = self.inspect()
        self.assertEqual((selection['leaf_uuid'], selection['history'], selection['compactions']), ('a3', 'latest', 2))
        self.assertEqual(selection['limitations'], [])
        self.assertEqual(selection['ignored_records'], {'compaction_summary': 1, 'replaced_by_summary': 2, 'system': 2})
        text = self.page(selection)['text']
        order = ['First request', 'Second request', 'Preserved reply', 'Latest summary', 'Third request', 'Third reply']
        self.assertEqual([text.index(part) for part in order], sorted(text.index(part) for part in order))
        self.assertIn('[compaction_summary; selected;', text)
        for absent in ('First reply', 'Second reply', 'Old summary'):
            self.assertNotIn(absent, text)
        self.assertEqual(self.reader.read_transcript_full(self.path), (text, 'claude_branch_reader'))

        full = self.inspect(history='full')
        self.assertNotEqual(full['selection_id'], selection['selection_id'])
        self.assertEqual(full['ignored_records'], {'compaction_summary': 1, 'system': 2})
        page = self.reader.read_transcript_page(self.path, sha256=full['sha256'], selection_id=full['selection_id'],
                                                history='full')
        for present in ('First reply', 'Second reply', 'Latest summary'):
            self.assertIn(present, page['text'])
        self.assertNotIn('Old summary', page['text'])
        with self.assertRaises(self.reader.ClaudeBranchReadError) as error:
            self.reader.read_transcript_page(self.path, sha256=full['sha256'], selection_id=full['selection_id'])
        self.assertEqual(error.exception.reason, 'selection_changed')

    def test_boundary_without_its_logical_parent_starts_the_branch(self):
        self.write(dict(type='system', subtype='compact_boundary', uuid='b1', parentUuid=None,
                        logicalParentUuid='elsewhere'),
                   turn('s1', 'b1', 'Inherited summary', isCompactSummary=True),
                   turn('u1', 's1', 'Next request'),
                   turn('a1', 'u1', 'Next reply', role='assistant'))
        selection = self.inspect()
        self.assertEqual(selection['limitations'], [])
        self.assertEqual(selection['counts'], {'compaction_summary': 1, 'user_text_origin_unknown': 1,
                                               'assistant_public': 1})

    def test_tail_dialogue_after_last_prompt_advances_to_newest_descendant(self):
        self.write(
            turn('u1', None, 'First request'),
            turn('dead', 'u1', 'Discarded reply', role='assistant'),
            turn('a1', 'u1', 'First reply', role='assistant'),
            turn('u2', 'a1', 'Follow-up request'),
            {'type': 'attachment', 'uuid': 'att1', 'parentUuid': 'u2'},
            {'type': 'last-prompt', 'leafUuid': 'att1'},
            turn('a2-first', 'att1', 'Earlier retry', role='assistant'),
            turn('a2-final', 'att1', 'Final conclusion', role='assistant'),
            turn('u3-interrupt', 'a2-final', '[Request interrupted by user]'),
            {'type': 'system', 'uuid': 'tail-sys', 'parentUuid': 'u3-interrupt'},
            turn('side', 'u3-interrupt', 'Sidechain note', isSidechain=True),
        )
        selection = self.inspect()
        self.assertEqual(selection['reader_version'], 6)
        self.assertEqual(selection['leaf_uuid'], 'u3-interrupt')
        text = self.page(selection)['text']
        self.assertIn('Final conclusion', text)
        self.assertIn('[Request interrupted by user]', text)
        self.assertNotIn('Discarded reply', text)
        self.assertNotIn('Earlier retry', text)
        self.assertNotIn('Sidechain note', text)

    def test_rewound_last_prompt_does_not_resurrect_earlier_descendants(self):
        self.write(
            turn('u1', None, 'Initial request'),
            turn('a1-rewound', 'u1', 'Rewound reply', role='assistant'),
            {'type': 'last-prompt', 'leafUuid': 'u1'},
            # Even if a post-hint node attaches under the pre-hint discarded reply,
            # the post-hint walk must not traverse pre-hint edges to resurrect it.
            turn('late-under-rewound', 'a1-rewound', 'Late child on abandoned branch', role='assistant'),
        )
        selection = self.inspect()
        self.assertEqual(selection['leaf_uuid'], 'u1')
        self.assertNotIn('Rewound reply', self.page(selection)['text'])
        self.assertNotIn('Late child on abandoned branch', self.page(selection)['text'])

    def test_sidechain_last_prompt_hint_is_ignored(self):
        self.write(
            turn('u1', None, 'Main request'),
            turn('a1', 'u1', 'Main reply', role='assistant'),
            turn('side1', 'u1', 'Sidechain reply', role='assistant', isSidechain=True),
            {'type': 'last-prompt', 'leafUuid': 'side1'},
        )
        selection = self.inspect()
        self.assertEqual(selection['leaf_uuid'], 'a1')
        text = self.page(selection)['text']
        self.assertIn('Main reply', text)
        self.assertNotIn('Sidechain reply', text)

    def test_tail_reply_through_pre_hint_attachment_is_included(self):
        self.write(
            turn('u1', None, 'Request with file'),
            {'type': 'attachment', 'uuid': 'att-file', 'parentUuid': 'u1'},
            {'type': 'last-prompt', 'leafUuid': 'u1'},
            turn('a1', 'att-file', 'Reply after pre-hint attachment', role='assistant'),
        )
        selection = self.inspect()
        self.assertEqual(selection['leaf_uuid'], 'a1')
        self.assertIn('Reply after pre-hint attachment', self.page(selection)['text'])


class SessionReaderCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / 'session.jsonl'
        self.path.write_text(json.dumps(turn('root', None, 'Synthetic request')) + '\n', encoding='utf-8')
        self.home = self.root / 'isolated-home'
        self.home.mkdir()

    def invoke(self, command, *args):
        return subprocess.run([sys.executable, '-m', 'opena2a', 'session', command,
                               '--transcript', str(self.path), *args],
                              env=dict(os.environ, HOME=str(self.home), PYTHONIOENCODING='utf-8'),
                              capture_output=True, encoding='utf-8', timeout=10)

    def test_inspect_and_read_use_explicit_file_with_isolated_home(self):
        inspected = self.invoke('inspect', '--leaf', 'root')
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        info = json.loads(inspected.stdout)
        args = ('--leaf', 'root', '--sha256', info['sha256'], '--selection-id', info['selection_id'], '--chars', '12')
        read = self.invoke('read', *args)
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(read.stdout, self.invoke('read', *args).stdout)
        page = json.loads(read.stdout)
        self.assertEqual((page['result'], page['start'], page['next_cursor'], page['done']), ('PAGE', 0, 12, False))
        self.assertEqual(list(self.home.iterdir()), [])
        full = json.loads(self.invoke('inspect', '--history', 'full').stdout)
        self.assertEqual(full['history'], 'full')
        read = self.invoke('read', '--history', 'full', '--sha256', full['sha256'],
                           '--selection-id', full['selection_id'])
        self.assertEqual(json.loads(read.stdout)['result'], 'PAGE', read.stdout)

    def test_reader_errors_emit_fixed_json_and_exit_two(self):
        missing = self.invoke('read', '--sha256', 'missing')
        self.assertEqual(missing.returncode, 2)
        self.assertEqual(json.loads(missing.stdout)['code'], 'invalid_arguments')
        self.assertEqual(missing.stderr, '')
        self.path.write_text('{', encoding='utf-8')
        invalid = self.invoke('inspect')
        self.assertEqual(invalid.returncode, 2)
        self.assertEqual(json.loads(invalid.stdout), {'result': 'ERROR', 'code': 'invalid_jsonl', 'line': 1})

    def test_inspect_read_and_error_json_emit_cjk_characters(self):
        leaf = '測試分支'
        message = '合成對話'
        self.path.write_text(json.dumps(turn(leaf, None, message)) + '\n', encoding='utf-8')
        inspected = self.invoke('inspect')
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        self.assertIn(leaf, inspected.stdout)
        selection = json.loads(inspected.stdout)
        read = self.invoke('read', '--sha256', selection['sha256'], '--selection-id', selection['selection_id'])
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertIn(message, read.stdout)
        self.assertIn(message, json.loads(read.stdout)['text'])
        unknown_leaf = '不存在的分支'
        invalid = self.invoke('inspect', '--leaf', unknown_leaf)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn(unknown_leaf, invalid.stdout)
        self.assertEqual(json.loads(invalid.stdout)['leaf_uuid'], unknown_leaf)


if __name__ == '__main__':
    unittest.main()
