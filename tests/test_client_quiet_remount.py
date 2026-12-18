import datetime
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = ROOT / 'roles/common/files/dingofs_quiet_remount_check.py'
PLAYBOOK_PATH = ROOT / 'playbooks/client_11_quiet_remount_deploy.yml'


def load_helper():
    spec = importlib.util.spec_from_file_location('dingofs_quiet_remount_check', HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestQuietRemountCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_helper()

    def test_harmless_probe_classification(self):
        m = self.mod
        # Harmless probes on root inode 1
        self.assertTrue(m.is_harmless_probe('statfs', '1'))
        self.assertTrue(m.is_harmless_probe('getattr', '1'))
        self.assertTrue(m.is_harmless_probe('opendir', '1'))
        self.assertTrue(m.is_harmless_probe('readdir', '1'))
        self.assertTrue(m.is_harmless_probe('releasedir', '1'))
        self.assertTrue(m.is_harmless_probe('lookup', '1/.stats'))
        self.assertTrue(m.is_harmless_probe('forget', '12345'))
        # Real business ops
        self.assertFalse(m.is_harmless_probe('open', '1127755902470'))
        self.assertFalse(m.is_harmless_probe('read', '1127755902470, 0, 4096'))
        self.assertFalse(m.is_harmless_probe('write', '1127755902470, 0, 4096'))
        self.assertFalse(m.is_harmless_probe('lookup', '1/models'))
        self.assertFalse(m.is_harmless_probe('getattr', '987654'))
        self.assertFalse(m.is_harmless_probe('opendir', '987654'))
        self.assertFalse(m.is_harmless_probe('readdir', '987654'))

    def test_access_log_quiet_window_and_coverage(self):
        m = self.mod
        now = datetime.datetime(2026, 12, 17, 12, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            old_log = log_dir / 'access_100_2026-12-16.log'
            new_log = log_dir / 'access_100_2026-12-17.log'
            old_log.write_text(
                '[2026-12-16 08:00:00.100] [fuse_access] [info] [10:0:0] open (99999): OK\n'
                '[2026-12-16 23:59:55.100] [fuse_access] [info] [10:0:0] statfs (1): OK <0.0002>\n'
            )
            new_log.write_text(
                '[2026-12-17 09:00:00.100] [fuse_access] [info] [10:0:0] statfs (1): OK <0.0002>\n'
                '[2026-12-17 11:00:00.100] [fuse_access] [info] [10:0:0] opendir (1): OK\n'
                '[2026-12-17 11:00:00.101] [fuse_access] [info] [10:0:0] readdir (1): OK\n'
                '[2026-12-17 11:00:00.102] [fuse_access] [info] [10:0:0] lookup (1/.stats): OK\n'
            )
            os.utime(old_log, (datetime.datetime(2026, 12, 16, 23, 59, 55).timestamp(),) * 2)
            os.utime(new_log, (datetime.datetime(2026, 12, 17, 11, 59, 0).timestamp(),) * 2)

            rep = m.inspect_access_logs(log_dir, quiet_hours=24, now=now)
            self.assertIsNone(rep['reason'])
            self.assertTrue(rep['coverage_ok'])
            self.assertEqual(rep['business_ops_in_window'], 0)

            # Adding a real business open inside the 24h window blocks it
            with new_log.open('a') as f:
                f.write('[2026-12-17 10:15:00.000] [fuse_access] [info] [222:0:0] open (123456): OK\n')
            os.utime(new_log, (now.timestamp(),) * 2)
            rep2 = m.inspect_access_logs(log_dir, quiet_hours=24, now=now)
            self.assertEqual(rep2['reason'], 'recent_business_io')
            self.assertEqual(rep2['business_ops_in_window'], 1)
            self.assertTrue(rep2['stopped_early'])
            self.assertEqual(rep2['files_scanned'], 1)
            self.assertIn('open (123456)', rep2['last_business_op'])

    def test_access_log_stops_early_on_newest_business_op(self):
        m = self.mod
        now = datetime.datetime(2026, 12, 18, 10, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            old_log = log_dir / 'access_100_2026-12-17.log'
            new_log = log_dir / 'access_100_2026-12-18.log'
            # Pad old_log with pre-window noise plus an older business op, and put
            # two business ops in new_log to confirm reverse early-exit returns
            # the latest op without ever opening old_log.
            old_log.write_text(
                '[2026-12-17 08:00:00.000] [fuse_access] [info] [10:0:0] statfs (1): OK\n'
                '[2026-12-17 20:00:00.000] [fuse_access] [info] [10:0:0] open (111111): OK\n'
            )
            new_log.write_text(
                '[2026-12-18 01:00:00.000] [fuse_access] [info] [10:0:0] open (222222): OK\n'
                '[2026-12-18 09:30:00.000] [fuse_access] [info] [10:0:0] read (333333, 0, 4096): OK\n'
                '[2026-12-18 09:59:00.000] [fuse_access] [info] [10:0:0] statfs (1): OK\n'
            )
            os.utime(old_log, (datetime.datetime(2026, 12, 17, 23, 59, 0).timestamp(),) * 2)
            os.utime(new_log, (now.timestamp(),) * 2)

            rep = m.inspect_access_logs(log_dir, quiet_hours=24, now=now)
            self.assertEqual(rep['reason'], 'recent_business_io')
            self.assertTrue(rep['stopped_early'])
            self.assertEqual(rep['files_scanned'], 1)
            self.assertIn('read (333333', rep['last_business_op'])

            # Removing business ops from new_log makes reverse scan check old_log and stop
            # immediately on open (111111) without scanning before it.
            new_log.write_text('[2026-12-18 09:59:00.000] [fuse_access] [info] [10:0:0] statfs (1): OK\n')
            os.utime(new_log, (now.timestamp(),) * 2)
            rep_old = m.inspect_access_logs(log_dir, quiet_hours=24, now=now)
            self.assertEqual(rep_old['reason'], 'recent_business_io')
            self.assertTrue(rep_old['stopped_early'])
            self.assertEqual(rep_old['files_scanned'], 2)
            self.assertIn('open (111111)', rep_old['last_business_op'])

    def test_access_log_insufficient_coverage_blocks_unless_opted_in(self):
        m = self.mod
        now = datetime.datetime(2026, 12, 17, 12, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            short_log = log_dir / 'access_100_2026-12-17.log'
            short_log.write_text(
                '[2026-12-17 10:00:00.000] [fuse_access] [info] [10:0:0] statfs (1): OK\n'
            )
            os.utime(short_log, (now.timestamp(),) * 2)

            rep = m.inspect_access_logs(log_dir, quiet_hours=24, now=now, allow_short_log=False)
            self.assertEqual(rep['reason'], 'insufficient_log_coverage')
            self.assertFalse(rep['coverage_ok'])

            rep_ok = m.inspect_access_logs(log_dir, quiet_hours=24, now=now, allow_short_log=True)
            self.assertIsNone(rep_ok['reason'])

    def test_v51_access_log_format_without_pid_tuple(self):
        m = self.mod
        now = datetime.datetime(2026, 12, 17, 12, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            f = log_dir / 'access_100_2026-12-17.log'
            f.write_text(
                '[2026-12-16 09:00:00.000] [fuse_access] [info] statfs (1): OK\n'
                '[2026-12-17 09:58:38.537] [fuse_access] [info] lookup (1/bin): NotExist\n'
            )
            os.utime(f, (now.timestamp(),) * 2)
            rep = m.inspect_access_logs(log_dir, quiet_hours=24, now=now)
            self.assertEqual(rep['reason'], 'recent_business_io')
            self.assertEqual(rep['business_ops_in_window'], 1)

    def test_check_layout_rejects_rw_and_shared_propagation(self):
        m = self.mod
        host = m.Mount(10, 1, '0:50', '/', '/mnt/public-fs', frozenset({'rw'}), ('shared:1',),
                       'fuse.dingofs', 'DingoFS:dingospeed-public', frozenset({'rw'}))
        parent_priv = m.Mount(20, 1, '8:1', '/', '/', frozenset({'rw'}), (), 'ext4', '/dev/sda1', frozenset({'rw'}))
        old_ro_priv = m.Mount(21, 20, '0:50', '/', '/root/public', frozenset({'ro'}), (),
                              'fuse.dingofs', 'DingoFS:dingospeed-public', frozenset({'rw'}))
        old_rw_priv = m.Mount(21, 20, '0:50', '/', '/root/public', frozenset({'rw'}), (),
                              'fuse.dingofs', 'DingoFS:dingospeed-public', frozenset({'rw'}))
        old_ro_shared = m.Mount(21, 20, '0:50', '/', '/root/public', frozenset({'ro'}), ('master:1',),
                                'fuse.dingofs', 'DingoFS:dingospeed-public', frozenset({'rw'}))

        self.assertEqual(m.check_layout(host, [host], [parent_priv, old_ro_priv], old_ro_priv, '/mnt/public-fs'), '')
        self.assertIn('writable', m.check_layout(host, [host], [parent_priv, old_rw_priv], old_rw_priv, '/mnt/public-fs'))
        self.assertEqual(m.check_layout(host, [host], [parent_priv, old_rw_priv], old_rw_priv, '/mnt/public-fs', allow_rw=True), '')
        self.assertIn('private propagation', m.check_layout(host, [host], [parent_priv, old_ro_shared], old_ro_shared, '/mnt/public-fs'))

    def test_playbook_safety_defaults_and_structure(self):
        plays = yaml.safe_load(PLAYBOOK_PATH.read_text())
        self.assertEqual(len(plays), 1)
        play = plays[0]
        self.assertEqual(play['hosts'], 'client_servers')
        self.assertFalse(play['gather_facts'])
        self.assertIn('dingo_client_quiet_batch | default(1)', str(play['serial']))
        self.assertIn('dingo_client_quiet_apply | default(false)', str(play['vars']['_quiet_apply']))
        self.assertIn('dingo_client_quiet_hours | default(24)', str(play['vars']['_quiet_hours']))
        self.assertIn('dingo_client_quiet_allow_rw | default(false)', str(play['vars']['_quiet_allow_rw']))
        task_names = [t['name'] for t in play['tasks']]
        self.assertIn('Run 4-gate quiet-remount preflight check (read-only)', task_names)
        self.assertIn('Execute quiet-remount deploy and immediate container mount repair', task_names)
        # Ensure the embedded single-pass repair Python snippet parses cleanly with preserved newlines
        exec_block = next(t['block'] for t in play['tasks'] if t['name'] == 'Execute quiet-remount deploy and immediate container mount repair')
        repair_task = next(t for t in exec_block if t['name'] == 'Immediately repair all pre-verified container bind mounts in one pass')
        inline_py = repair_task['command']['argv'][2]
        self.assertIn('\n', inline_py)
        compile(inline_py, 'inline_repair_driver', 'exec')


if __name__ == '__main__':
    unittest.main()
