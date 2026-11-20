from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from opena2a.__main__ import main
from opena2a.store import open_db

NOW = '2031-05-01T12:00:00Z'


class DaemonCliTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.data = self.root / 'data'
        self.config = self.root / 'config'
        self.config.mkdir()
        self.enterContext(patch.dict(os.environ, {'OPENA2A_DATA_DIR': str(self.data),
                                                'OPENA2A_CONFIG_DIR': str(self.config)}))

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(['daemon', *args])
        return code, out.getvalue(), err.getvalue()

    def test_once_and_health_keep_modes_distinct(self):
        code, output, err = self.invoke('--health', '--json')
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(json.loads(output)['status'], 'not_started')
        self.assertFalse(self.data.exists())
        from opena2a.daemon.orca import RuntimeSnapshot
        with (patch('opena2a.daemon.service.observe_runtime', return_value=RuntimeSnapshot()),
              patch('opena2a.daemon.service.collect_quota', side_effect=AssertionError('no configured accounts'))):
            code, output, err = self.invoke('--once', '--dry-run')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(output)['mode'], 'once')
        code, output, err = self.invoke('--health', '--json')
        self.assertEqual((code, err), (1, ''))
        self.assertEqual(json.loads(output)['status'], 'once')

    def test_daemon_ack_updates_only_matching_receipt(self):
        first, second = ('receipt_' + char * 32 for char in ('a', 'b'))
        with closing(open_db()) as conn, conn:
            conn.execute("""
                INSERT INTO daemon_events(id, fingerprint, code, severity, scope, scope_key, evidence, first_at, last_at)
                VALUES('evt_fixture', 'fixture', 'idle', 'rootorc', 'session', 'fixture', 'fixture', ?, ?)
            """, (NOW, NOW))
            for recipient, receipt in (('1' * 64, first), ('2' * 64, second)):
                conn.execute("INSERT INTO daemon_deliveries(event_id, recipient_key, receipt_id) VALUES('evt_fixture', ?, ?)",
                             (recipient, receipt))
        code, original, err = self.invoke('--ack', first)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(self.invoke('--ack', first), (code, original, err))
        self.assertEqual(self.invoke('--ack', 'receipt_' + 'f' * 32)[0], 1)
        with closing(open_db()) as conn:
            values = dict(conn.execute('SELECT receipt_id, ack_at FROM daemon_deliveries'))
        self.assertIsNotNone(values[first])
        self.assertIsNone(values[second])
