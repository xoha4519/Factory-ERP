"""Real Uvicorn launch tests; all database paths point into temporary directories."""
import logging
import socket
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import urlopen

import app as erp
import database
import startup


class StartupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.db = self.directory / 'factory_erp.db'
        self.patch(database, 'get_db_path', return_value=str(self.db))
        # Reserve only while discovering a test port; the launcher does its own bind.
        with socket.socket() as probe:
            probe.bind((erp.HOST, 0))
            self.patch(erp, 'PORT', probe.getsockname()[1])
        self.window = SimpleNamespace()
        self.window.create_window = self.create_window
        self.window.start = lambda: None
        mock = patch.dict(sys.modules, {'webview': self.window})
        mock.start()
        self.addCleanup(mock.stop)
        self.opened = False

    def patch(self, obj, attribute, *args, **kwargs):
        mock = patch.object(obj, attribute, *args, **kwargs)
        result = mock.start()
        self.addCleanup(mock.stop)
        return result

    def create_window(self, *, url, **kwargs):
        with urlopen(url + '/api/info', timeout=3) as response:
            self.assertEqual(response.status, 200)
        self.opened = True

    def test_windowed_start_without_console_streams(self):
        build = erp._build_server
        servers = []

        def capture_server():
            server = build()
            servers.append(server)
            return server

        with patch.object(erp, '_build_server', side_effect=capture_server):
            with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None):
                erp.launch_desktop()
        self.assertTrue(servers[0].started)
        self.assertTrue(self.opened)
        self.assertTrue(self.db.is_file())
        self.assertEqual(len(list((self.directory / 'backups').glob('*.db'))), 1)

    def test_busy_port_does_not_start_database(self):
        with socket.socket() as occupied:
            occupied.bind((erp.HOST, erp.PORT))
            occupied.listen()
            with self.assertRaisesRegex(RuntimeError, 'Cannot bind.*Close any other Biosis ERP instance') as caught:
                erp.launch_desktop()
        self.assertIsInstance(caught.exception.__cause__, OSError)
        self.assertFalse(self.db.exists())

    def test_lifespan_error_is_preserved(self):
        failure = sqlite3.OperationalError('database is locked')
        with patch.object(erp, 'init_db', side_effect=failure):
            with self.assertLogs(startup.logger.name, 'ERROR') as logs:
                with self.assertRaisesRegex(RuntimeError, 'OperationalError: database is locked') as caught:
                    erp.launch_desktop()
        self.assertIs(caught.exception.__cause__, failure)
        self.assertIn('Traceback', '\n'.join(logs.output))
        self.assertFalse(self.db.exists())

    def test_worker_import_error_is_preserved(self):
        failure = ModuleNotFoundError('test missing Uvicorn protocol')
        server = erp._build_server()
        with patch.object(erp, '_build_server', return_value=server):
            with patch.object(server.config, 'load', side_effect=failure):
                with self.assertLogs(startup.logger.name, 'ERROR'):
                    with self.assertRaisesRegex(RuntimeError, 'ModuleNotFoundError: test missing Uvicorn protocol') as caught:
                        erp.launch_desktop()
        self.assertIs(caught.exception.__cause__, failure)
        self.assertFalse(self.db.exists())

    def test_backup_failure_does_not_block_startup(self):
        with patch.object(erp, 'create_daily_backup', side_effect=PermissionError('backup location not writable')):
            with self.assertLogs(startup.logger.name, 'WARNING') as logs:
                erp.launch_desktop()
        self.assertTrue(self.opened)
        self.assertIn('backup location not writable', '\n'.join(logs.output))

    def test_wal_db_starts_while_another_connection_has_pending_writes(self):
        database.init_db()
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("INSERT INTO audit_log(action) VALUES ('PENDING_WRITE')")
            self.window.start = writer.rollback  # release before the shutdown checkpoint
            erp.launch_desktop()
            self.assertTrue(self.opened)
            self.assertEqual(writer.execute("SELECT COUNT(*) FROM audit_log WHERE action='PENDING_WRITE'").fetchone()[0], 0)
        backup = next((self.directory / 'backups').glob('*.db'))
        with closing(sqlite3.connect(backup)) as snapshot:
            self.assertEqual(snapshot.execute("SELECT COUNT(*) FROM audit_log WHERE action='PENDING_WRITE'").fetchone()[0], 0)

    def test_real_exclusive_lock_bounds_backup_and_removes_staging(self):
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute('CREATE TABLE sample (value TEXT)')
            writer.execute('BEGIN EXCLUSIVE')
            start = time.monotonic()
            with self.assertRaisesRegex(sqlite3.OperationalError, 'daily backup timed out'):
                database.create_daily_backup()
            self.assertLess(time.monotonic() - start, 6.0)
        self.assertEqual(list((self.directory / 'backups').iterdir()), [])

    def test_frozen_paths_use_exe_for_db_and_log_but_meipass_for_assets(self):
        exe = self.directory / 'Biosis Laboratories.exe'
        extracted = self.directory / 'bundle'
        with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', str(exe)), patch.object(sys, '_MEIPASS', str(extracted), create=True):
            with patch.object(database, 'get_db_path', wraps=self.original_db_path):
                self.assertEqual(Path(database.get_db_path()), self.db)
            self.assertEqual(Path(database.resource_path('static')), extracted / 'static')
            test_logger = logging.getLogger('biosis.test.frozen')
            with patch.object(startup, 'logger', test_logger), patch.object(startup, '_log_path', None):
                with patch.object(sys, 'stderr', None):
                    try:
                        log = startup._configure_logging()
                        with self.assertRaisesRegex(RuntimeError, 'test early dependency error'):
                            startup._run(lambda: self.fail('test early dependency error'))
                        self.assertEqual(log, self.directory / 'biosis-startup.log')
                        self.assertIn('test early dependency error', log.read_text(encoding='utf-8'))
                        self.assertIn('Traceback', log.read_text(encoding='utf-8'))
                    finally:
                        for handler in test_logger.handlers[:]:
                            logging.getLogger('uvicorn').removeHandler(handler)
                            test_logger.removeHandler(handler)
                            handler.close()

    original_db_path = staticmethod(database.get_db_path)
