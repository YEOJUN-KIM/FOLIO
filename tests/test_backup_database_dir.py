"""Isolated tests for backup_database --backup-dir; never touches a real database."""
import os
import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backup_database as bd

USER = 'S-1-5-21-1-2-3-1001'


def _no_network(*args, **kwargs):
    raise AssertionError('test attempted a network/DB connection')


class BackupDirTests(unittest.TestCase):
    def setUp(self):
        for target in (mock.patch('psycopg.connect', _no_network),
                       mock.patch.object(socket.socket, 'connect', _no_network),
                       mock.patch.object(bd.subprocess, 'run', _no_network)):
            target.start(); self.addCleanup(target.stop)

    def test_sddl_accepts_only_user_system_admins(self):
        bd.check_sddl(f'D:PAI(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{USER})', USER)

    def test_sddl_rejects_broad_groups_and_deny(self):
        for ace in ('(A;;FA;;;WD)', '(A;;FA;;;BU)', '(A;;FA;;;AU)', '(A;;FA;;;S-1-5-21-9-9-9-1002)', '(D;;FA;;;BU)'):
            with self.assertRaises(RuntimeError):
                bd.check_sddl(f'D:P(A;;FA;;;SY){ace}', USER)

    def test_empty_sddl_rejected(self):
        with self.assertRaises(RuntimeError):
            bd.check_sddl('', USER)

    def test_relative_and_unc_rejected(self):
        for raw in ('relative\\dir', '\\\\server\\share\\x'):
            with self.assertRaises(RuntimeError):
                bd.validate_backup_dir(raw)

    def test_outside_profile_rejected(self):
        with self.assertRaises(RuntimeError):
            bd.validate_backup_dir(os.environ.get('SystemRoot', 'C:\\Windows'))

    def test_synced_folder_rejected(self):
        profile = Path(os.environ['USERPROFILE'])
        fake = profile / 'OneDrive' / 'x'
        with mock.patch.object(Path, 'exists', return_value=True), \
             mock.patch.object(Path, 'resolve', return_value=fake), \
             mock.patch.object(bd.os, 'lstat', return_value=mock.Mock(st_file_attributes=0)), \
             mock.patch.object(Path, 'is_symlink', return_value=False):
            with self.assertRaises(RuntimeError):
                bd.validate_backup_dir(str(fake))

    def test_main_fails_before_db_when_dir_invalid(self):
        with mock.patch.object(sys, 'argv', ['backup_database.py', '--backup-dir', 'relative']):
            with self.assertRaises(RuntimeError):
                bd.main()

    def test_default_has_no_backup_dir_option_value(self):
        import argparse
        with mock.patch.object(bd, 'validate_backup_dir') as v, \
             mock.patch.object(bd.psycopg, 'connect', side_effect=AssertionError('stop')):
            with mock.patch.object(sys, 'argv', ['backup_database.py', '--verify']):
                with self.assertRaises(AssertionError):
                    bd.main()
            v.assert_not_called()


if __name__ == '__main__':
    unittest.main()
