import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from uuid import NAMESPACE_OID, uuid5

from opena2a import registry


SCOPE = ('local', 'test')
DIAGNOSTICS = dict(runtimeId='runtime-test', terminalHandle='term_old', incarnationId='inc-old',
                   tabId='tab-a', leafId='leaf-a', worktreeId='tree-a', worktreePath='/synthetic/tree',
                   executionHostId='local', bindingState='live')
FIRST = '2025-01-01T12:00:00+08:00'
NEXT = '2025-01-01T05:00:00Z'
REFS = (str(uuid5(NAMESPACE_OID, 'fixture')), 'orca-binding-v1:legacy', 'orca-sleeping-v1:legacy')


def make_v1(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            PRAGMA user_version = 1;
            CREATE TABLE agent_registry_records (
                authority_id TEXT, profile_id TEXT, agent_name TEXT,
                brand TEXT, description TEXT, role TEXT, aliases_json TEXT, binding_ref TEXT,
                binding_generation INTEGER, binding_diagnostics_json TEXT, first_observed_at TEXT,
                last_observed_at TEXT, task_ref TEXT, task_title TEXT, context_refs_json TEXT,
                knowledge_refs_json TEXT
            );
        """)
        extras = {f'extra-{i}': 'fixture-private-value' for i in range(58)}
        for i in range(98):
            name = f'agent-{i:02}'
            diag = dict(DIAGNOSTICS, terminalHandle=f'term_{i}', **extras)
            diag.update(environment='local', branch='test-branch', tabTitle='fixture title',
                        title='fallback title', dispatchId='dispatch-fixture',
                        liveBindingVerified=True, ptyId='pty-fixture', connected=True,
                        writable=True, orphaned=False, runId='run-fixture')
            if i in (3, 4, 5):
                diag.pop(('worktreePath', 'leafId', 'terminalHandle')[i - 3])
            elif i == 6:
                diag['environment'] = 'elsewhere'
            elif i in (7, 8, 9):
                diag['bindingState'] = ('stale-export', 'unresolved-fresh-observation', 'unknown')[i - 7]
                if i == 9:
                    diag.pop('leafId')
            elif i in (10, 11, 12):
                diag['bindingState'] = (None, 'ready', 'archived')[i - 10]
                if i == 10:
                    diag.pop('worktreePath')
            aliases = json.dumps([{'alias': name, 'source': 'canonical-agent-name'}], indent=2)
            conn.execute('INSERT INTO agent_registry_records VALUES (' + ','.join('?' * 16) + ')',
                         ('local', 'other' if i == 97 else 'test', name, 'agy' if i == 0 else 'codex',
                          '保留描述', 'rootorc' if i == 1 else None, aliases, REFS[i % 3], 4,
                          json.dumps(diag), FIRST, FIRST, 'old', 'old', '["old"]', '[]'))


class RegistryStoreTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'registry' / 'agents.sqlite3'
        self.scope = registry.AuthorityScope(*SCOPE)

    def observation(self, name='agent-main', **fields):
        return registry.observation_from_mapping(self.scope, dict(
            dict(agent_name=name, brand='openai-codex', observed_at=FIRST,
                 binding_diagnostics=DIAGNOSTICS), **fields))

    def test_private_delete_journal_and_schema(self):
        store = registry.AgentRegistry(self.db)
        if os.name == 'posix':
            self.assertEqual(stat.S_IMODE(self.db.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(len(conn.execute('PRAGMA table_info(agent_registry_records)').fetchall()), 23)
        self.assertTrue(store.doctor(self.scope)['healthy'])
        self.assertTrue(registry.AgentRegistry(self.db, read_only=True).doctor(self.scope)['healthy'])
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])
        self.assertEqual(registry.default_database_path(registry.AuthorityScope('a/b', 'p#1')).name,
                         'scope-p%231.sqlite3')

    def test_v2_database_is_readable_read_only_and_migrates_to_v3_on_write(self):
        v2_db = self.root / 'registry' / 'legacy-v2.sqlite3'
        v2_db.parent.mkdir(mode=0o700, exist_ok=True)
        v2_cols = [c for c in registry.schema.COLUMNS if c != 'session_id']
        with closing(sqlite3.connect(v2_db)) as conn:
            conn.execute('PRAGMA journal_mode = delete')
            conn.executescript(f"""
                CREATE TABLE agent_registry_records (
                    authority_id TEXT NOT NULL, profile_id TEXT NOT NULL,
                    agent_name TEXT NOT NULL COLLATE NOCASE, brand TEXT NOT NULL,
                    description TEXT, role TEXT, aliases_json TEXT NOT NULL,
                    binding_ref TEXT NOT NULL, binding_generation INTEGER NOT NULL,
                    binding_diagnostics_json TEXT NOT NULL,
                    first_observed_at TEXT NOT NULL, last_observed_at TEXT NOT NULL,
                    project TEXT, workspace TEXT, worktree_id TEXT, worktree_path TEXT,
                    branch TEXT, tab_title TEXT, orca_session_id TEXT,
                    execution_host_id TEXT, model TEXT, effort TEXT,
                    PRIMARY KEY (authority_id, profile_id, agent_name)
                );
                PRAGMA user_version = 2;
            """)
            diag = {k: v for k, v in DIAGNOSTICS.items() if k not in ('worktreeId', 'worktreePath', 'executionHostId')}
            diag.setdefault('surface', 'terminal')
            conn.execute(
                f"INSERT INTO agent_registry_records ({', '.join(v2_cols)}) VALUES ({', '.join('?' for _ in v2_cols)})",
                (SCOPE[0], SCOPE[1], 'legacy-agent', 'codex', 'v2 row', 'worker',
                 json.dumps([{'alias': 'legacy-agent', 'source': 'canonical-agent-name'}]),
                 'orca:runtime-test:term_old:inc-old', 1, json.dumps(diag), FIRST, FIRST,
                 'proj', 'ws', DIAGNOSTICS['worktreeId'], DIAGNOSTICS['worktreePath'], 'main', 'title',
                 'orca-sid-1', DIAGNOSTICS['executionHostId'], 'gpt-6.2-sol', 'high'),
            )
            conn.commit()
        v2_db.chmod(0o600)
        ro = registry.AgentRegistry(v2_db, read_only=True)
        rec = ro.get_agent(self.scope, 'legacy-agent')
        self.assertIsNotNone(rec)
        self.assertIsNone(rec.session_id)
        self.assertEqual(rec.orca_session_id, 'orca-sid-1')
        self.assertEqual(ro.doctor(self.scope)['schemaVersion'], 2)
        self.assertTrue(ro.doctor(self.scope)['healthy'])

        rw = registry.AgentRegistry(v2_db)
        self.assertEqual(rw.doctor(self.scope)['schemaVersion'], 3)
        self.assertTrue(rw.doctor(self.scope)['healthy'])
        updated = rw.observe(self.observation('legacy-agent', observed_at=NEXT, session_id='cli-sid-1'))
        self.assertEqual(updated.session_id, 'cli-sid-1')
        self.assertEqual(updated.orca_session_id, 'orca-sid-1')

    def test_strict_diagnostics_and_lifted_projection(self):
        store = registry.AgentRegistry(self.db)
        for bad in ({'dispatchId': 'fixture'}, {'connected': 1}, {'surface': None},
                    {'bindingState': 'sleeping'}, {'tabId': 2}, {'leafId': None}):
            with self.subTest(bad=bad), self.assertRaises(registry.RegistryError):
                store.observe(self.observation(binding_diagnostics=dict(DIAGNOSTICS, **bad)))
        with self.assertRaises(registry.RegistryError):
            store.observe(self.observation(worktree_id='different'))
        record = store.observe(self.observation())
        self.assertEqual(record.brand, 'codex')
        self.assertEqual(record.binding_ref, 'orca:runtime-test:term_old:inc-old')
        self.assertEqual(record.worktree_id, 'tree-a')
        self.assertNotIn('worktreeId', record.binding_diagnostics)
        self.assertEqual(record.to_dict(compat_diagnostics=True)['binding_diagnostics']['worktreeId'], 'tree-a')
        self.assertEqual(store.find_by_terminal(self.scope, 'term_old'), [record])

    def test_observation_compares_instants_and_preserves_metadata_until_clear(self):
        store = registry.AgentRegistry(self.db)
        record = store.observe(self.observation(description='keep', role='worker', model='codex-test'))
        replacement = dict(DIAGNOSTICS, terminalHandle='term_new')
        with self.assertRaises(registry.ConflictError):
            store.observe(self.observation(observed_at='2025-01-01T04:00:00Z', binding_diagnostics=replacement))
        fresh = store.observe(self.observation(observed_at=NEXT, description=None))
        self.assertEqual((fresh.binding_ref, fresh.binding_generation), (record.binding_ref, 1))
        self.assertEqual((fresh.description, fresh.role, fresh.model), ('keep', 'worker', 'codex-test'))
        moved = store.observe(self.observation(observed_at='2025-01-01T06:00:00Z', clear_description=True,
                                               binding_diagnostics=replacement))
        self.assertEqual((moved.binding_ref, moved.binding_generation), ('orca:runtime-test:term_new:inc-old', 2))
        self.assertEqual((moved.description, moved.role, moved.model), (None, 'worker', None))

    def test_brand_change_clears_unsupplied_model_and_effort_on_same_endpoint(self):
        store = registry.AgentRegistry(self.db)
        original = store.observe(self.observation(brand='claude', model='claude-test', effort='high'))
        takeover = store.observe(self.observation(brand='agy', observed_at=NEXT))
        self.assertEqual((takeover.brand, takeover.model, takeover.effort), ('antigravity', None, None))
        self.assertEqual(takeover.binding_generation, original.binding_generation)

        fresh = store.observe(self.observation(brand='claude', observed_at='2025-01-01T06:00:00Z',
                                               model='new-model', effort='low'))
        self.assertEqual((fresh.model, fresh.effort), ('new-model', 'low'))
        same_brand = store.observe(self.observation(brand='Claude', observed_at='2025-01-01T07:00:00Z'))
        self.assertEqual((same_brand.model, same_brand.effort), ('new-model', 'low'))

    def test_cas_serializes_competing_writers_and_allows_replay(self):
        store = registry.AgentRegistry(self.db)
        old = store.observe(self.observation(role='worker'))
        gate = Barrier(2)

        def attempt(handle):
            obs = self.observation(observed_at=NEXT, binding_diagnostics=dict(DIAGNOSTICS, terminalHandle=handle))
            gate.wait(timeout=5)
            try:
                return obs, store.compare_and_bind(obs, expected_binding=DIAGNOSTICS,
                                                   expected_role='worker', expected_brand='openai-codex',
                                                   expected_generation=1)
            except registry.ConflictError:
                return None

        with ThreadPoolExecutor(2) as workers:
            winners = [x for x in workers.map(attempt, ['term_left', 'term_right']) if x]
        (obs, winner), = winners
        self.assertEqual(winner.binding_generation, 2)
        self.assertEqual(store.compare_and_bind(obs, expected_binding=old,
                                                expected_role='worker', expected_brand='codex',
                                                expected_generation=1), winner)
        with self.assertRaises(registry.ConflictError):
            store.compare_and_bind(obs, expected_binding=winner, expected_role=None)
        with self.assertRaises(registry.ConflictError):
            store.compare_and_bind(obs, expected_binding=winner, expected_brand='claude')

    def test_rootorc_only_allows_explicit_takeover_and_no_downgrade(self):
        store = registry.AgentRegistry(self.db)
        old = store.observe(self.observation(role='rootorc'))
        moved = self.observation(observed_at=NEXT, binding_diagnostics=dict(DIAGNOSTICS, terminalHandle='term_move'))
        with self.assertRaises(registry.ConflictError):
            store.observe(moved)
        with self.assertRaises(registry.ConflictError):
            store.observe(self.observation(observed_at=NEXT, role='worker'))
        self.assertEqual(store.compare_and_bind(moved, expected_binding=old, rootorc_takeover=True).role, 'rootorc')

    def test_endpoint_claim_cannot_create_a_second_canonical_owner(self):
        store = registry.AgentRegistry(self.db)
        owner = store.observe(self.observation('root-orc', role='rootorc'))
        with self.assertRaisesRegex(registry.ConflictError, 'registry_endpoint_claimed'):
            store.observe(self.observation('other-agent'))
        self.assertEqual(store.list_agents(self.scope), [owner])

    def test_archived_rootorc_endpoint_remains_reserved(self):
        store = registry.AgentRegistry(self.db)
        owner = store.observe(self.observation('root-orc', role='rootorc'))
        stale = store.observe(self.observation('root-orc', observed_at=NEXT,
                                              binding_diagnostics=dict(DIAGNOSTICS, bindingState='stale')))
        self.assertEqual(owner.binding_ref, stale.binding_ref)
        with self.assertRaisesRegex(registry.ConflictError, 'registry_endpoint_claimed'):
            store.observe(self.observation('other-agent'))

    def test_read_only_reader_remains_available_during_reserved_write_lock(self):
        store = registry.AgentRegistry(self.db)
        original = store.observe(self.observation())
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("UPDATE agent_registry_records SET description = 'uncommitted'")
            reader = registry.AgentRegistry(self.db, read_only=True)
            self.assertEqual(reader.get_agent(self.scope, original.agent_name), original)
            with self.assertRaisesRegex(registry.RegistryError, 'registry_read_only'):
                reader.observe(self.observation(observed_at=NEXT))

    def test_new_target_publication_does_not_clobber_concurrent_creation(self):
        from unittest.mock import patch

        source = self.root / 'version-one.sqlite'
        make_v1(source)
        original_link = os.link

        def race(staging, target):
            store = registry.AgentRegistry(target)
            store.observe(self.observation('agent-00', description='concurrent version'))
            return original_link(staging, target)

        with patch('opena2a.registry.store.os.link', side_effect=race):
            stats = registry.migrate_from_v1(source, self.db, self.scope, apply=True)
        self.assertEqual((stats['imported'], stats['skipped']), (96, 1))
        reader = registry.AgentRegistry(self.db, read_only=True)
        self.assertEqual(reader.get_agent(self.scope, 'agent-00').description, 'concurrent version')
        self.assertEqual(list(self.db.parent.iterdir()), [self.db])

    def test_chat_binding_uses_session_not_worktree(self):
        store = registry.AgentRegistry(self.db)
        chat = dict(surface='chat', runtimeId='runtime-test', bindingState='live')
        old = store.observe(self.observation(orca_session_id='orca_session_id:a', binding_diagnostics=chat))
        new = store.observe(self.observation(observed_at=NEXT, orca_session_id='orca_session_id:a',
                                             binding_diagnostics=chat, worktree_id='tree-chat'))
        self.assertEqual((new.binding_ref, new.binding_generation), (old.binding_ref, 1))

    def test_migration_sanitizes_all_scoped_rows_and_retains_legacy_identity(self):
        old = self.root / 'version-one.sqlite'
        make_v1(old)
        with closing(sqlite3.connect(old)) as conn:
            keys = {key for (value,) in conn.execute('SELECT binding_diagnostics_json FROM agent_registry_records')
                    for key in json.loads(value)}
        self.assertEqual(len(keys), 78)
        digest = hashlib.sha256(old.read_bytes()).digest()
        mtime = old.stat().st_mtime_ns
        preview = registry.migrate_from_v1(old, self.db, self.scope)
        self.assertEqual(preview['rows'], 97)
        self.assertFalse(self.db.parent.exists())
        stats = registry.migrate_from_v1(old, self.db, self.scope, apply=True)
        self.assertEqual(stats['imported'], 97)
        self.assertEqual(stats['brandNormalizations'], 1)
        self.assertEqual(stats['droppedDiagnosticKeys'], 62 * 97)
        for value in ('fixture-private-value', 'agent-00', str(old), 'extra-0', '保留描述'):
            self.assertNotIn(value, json.dumps(stats, ensure_ascii=False))
        store = registry.AgentRegistry(self.db)
        records = store.list_agents(self.scope)
        self.assertEqual(len(records), 97)
        self.assertTrue(store.doctor(self.scope)['healthy'])
        self.assertEqual(records[0].brand, 'antigravity')
        self.assertEqual(records[1].role, 'rootorc')
        self.assertEqual(records[0].description, '保留描述')
        self.assertEqual(records[0].branch, 'test-branch')
        self.assertEqual(records[0].tab_title, 'fixture title')
        self.assertEqual([r.binding_diagnostics['bindingState'] for r in records[3:10]],
                         ['unavailable', 'unavailable', 'unavailable', 'stale', 'stale', 'stale', 'unavailable'])
        self.assertEqual(records[6].binding_diagnostics['staleReason'], 'legacy_environment_mismatch')
        self.assertEqual(records[3].binding_diagnostics['staleReason'], 'legacy_incomplete_binding')
        self.assertEqual(records[10].binding_diagnostics['bindingState'], 'unavailable')
        self.assertEqual(records[10].binding_diagnostics['staleReason'], 'legacy_incomplete_binding')
        self.assertEqual(records[11].binding_diagnostics['bindingState'], 'live')
        self.assertEqual(records[12].binding_diagnostics['bindingState'], 'unavailable')
        for i, ref in enumerate(REFS):
            current = records[i]
            self.assertEqual((current.binding_ref, current.binding_generation, current.first_observed_at,
                              current.last_observed_at), (ref, 4, FIRST, FIRST))
            obs = self.observation(current.agent_name, observed_at=NEXT, brand=current.brand, description='new',
                                   binding_diagnostics=current.to_dict(compat_diagnostics=True)['binding_diagnostics'])
            self.assertEqual((store.observe(obs).binding_ref, store.get_agent(self.scope, current.agent_name).binding_generation),
                             (ref, 4))
        again = registry.migrate_from_v1(old, self.db, self.scope, apply=True)
        self.assertEqual((again['imported'], again['skipped']), (0, 97))
        self.assertEqual(store.get_agent(self.scope, 'agent-00').description, 'new')
        self.assertEqual(hashlib.sha256(old.read_bytes()).digest(), digest)
        self.assertEqual(old.stat().st_mtime_ns, mtime)


if __name__ == '__main__':
    unittest.main()
