import io
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

import gameser_update as update


def make_package(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as package:
        for name, data in entries.items():
            package.writestr(f'DeckyGameser/{name}', data)
    return buffer.getvalue()


class VersionTest(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(update.parse_version('v1.5.0'), (1, 5, 0))
        self.assertEqual(update.parse_version('1.5.0'), (1, 5, 0))
        self.assertEqual(update.parse_version('v2'), (2,))
        self.assertEqual(update.parse_version('v1.5.0-rc1'), (1, 5, 0))
        self.assertIsNone(update.parse_version(''))
        self.assertIsNone(update.parse_version('nightly'))
        self.assertIsNone(update.parse_version('v1.x.0'))

    def test_current_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.assertIsNone(update.current_version(root))
            (root / 'package.json').write_text(json.dumps({'version': '1.2.3'}), encoding='utf-8')
            self.assertEqual(update.current_version(root), '1.2.3')
            (root / 'package.json').write_text('not json', encoding='utf-8')
            self.assertIsNone(update.current_version(root))


class CheckTest(unittest.TestCase):
    RELEASE = {
        'tag_name': 'v9.9.9', 'body': '- 新功能', 'html_url': 'https://example.test/release',
        'published_at': '2027-01-02T00:00:00Z',
        'assets': [{'name': 'DeckyGameser.zip', 'size': 123,
                    'browser_download_url': 'https://example.test/DeckyGameser.zip'}],
    }

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / 'package.json').write_text(json.dumps({'version': '1.5.0'}), encoding='utf-8')

    def response(self, payload):
        stream = io.BytesIO(json.dumps(payload).encode('utf-8'))
        return mock.MagicMock(__enter__=mock.Mock(return_value=mock.MagicMock(read=mock.Mock(return_value=stream.getvalue()))),
                              __exit__=mock.Mock(return_value=False))

    def test_update_available(self):
        with mock.patch.object(urllib.request, 'urlopen', return_value=self.response(self.RELEASE)):
            info = update.check(self.root)
        self.assertTrue(info['update_available'])
        self.assertEqual(info['current'], '1.5.0')
        self.assertEqual(info['latest'], '9.9.9')
        self.assertEqual(info['changelog'], '- 新功能')
        self.assertEqual(info['asset']['url'], 'https://example.test/DeckyGameser.zip')

    def test_up_to_date_and_missing_asset(self):
        release = {**self.RELEASE, 'tag_name': 'v1.5.0'}
        with mock.patch.object(urllib.request, 'urlopen', return_value=self.response(release)):
            self.assertFalse(update.check(self.root)['update_available'])
        release = {**self.RELEASE, 'assets': []}
        with mock.patch.object(urllib.request, 'urlopen', return_value=self.response(release)):
            self.assertFalse(update.check(self.root)['update_available'])

    def test_network_failure_is_value_error(self):
        with mock.patch.object(urllib.request, 'urlopen', side_effect=OSError('down')):
            with self.assertRaises(ValueError):
                update.check(self.root)


class InstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_replaces_files(self):
        (self.root / 'web').mkdir()
        (self.root / 'web' / 'app.js').write_text('old', encoding='utf-8')
        raw = make_package({'web/app.js': b'new', 'py_modules/mod.py': b'x = 1'})
        result = update.install_package(raw, self.root)
        self.assertEqual(result['replaced'], 2)
        self.assertEqual(result['skipped'], [])
        self.assertEqual((self.root / 'web' / 'app.js').read_text(encoding='utf-8'), 'new')
        self.assertEqual((self.root / 'py_modules' / 'mod.py').read_text(encoding='utf-8'), 'x = 1')

    def test_rejects_unsafe_and_foreign_members(self):
        for name in ('evil.txt', 'DeckyGameser/../evil.txt', 'DeckyGameser//evil.txt'):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w') as package:
                package.writestr(name, b'x')
            with self.assertRaises(ValueError):
                update.install_package(buffer.getvalue(), self.root)

    def test_in_place_update_in_readonly_directory(self):
        # Existing files update in place even when the directory is read-only:
        # this is the Ally case (plugin root is root-owned, files user-owned).
        locked = self.root / 'locked'
        locked.mkdir()
        (locked / 'file.txt').write_text('old')
        self.addCleanup(os.chmod, locked, 0o755)
        os.chmod(locked, stat.S_IRUSR | stat.S_IXUSR)
        result = update.install_package(make_package({'locked/file.txt': b'new'}), self.root)
        self.assertEqual(result['replaced'], 1)
        self.assertEqual(result['skipped'], [])
        self.assertEqual((locked / 'file.txt').read_text(encoding='utf-8'), 'new')

    def test_unwritable_targets_are_skipped(self):
        locked = self.root / 'locked'
        locked.mkdir()
        (locked / 'file.txt').write_text('old')
        os.chmod(locked / 'file.txt', stat.S_IRUSR)  # 444: not writable
        self.addCleanup(os.chmod, locked / 'file.txt', 0o644)
        self.addCleanup(os.chmod, locked, 0o755)
        os.chmod(locked, stat.S_IRUSR | stat.S_IXUSR)  # read-only dir: no create/rename
        raw = make_package({'locked/file.txt': b'new', 'locked/new.txt': b'x', 'free.txt': b'y'})
        result = update.install_package(raw, self.root)
        self.assertEqual(result['replaced'], 1)
        self.assertEqual(sorted(result['skipped']), ['locked/file.txt', 'locked/new.txt'])
        self.assertEqual((locked / 'file.txt').read_text(encoding='utf-8'), 'old')

    def test_all_unwritable_fails(self):
        locked = self.root / 'locked'
        locked.mkdir()
        (locked / 'file.txt').write_text('old')
        os.chmod(locked / 'file.txt', stat.S_IRUSR)
        self.addCleanup(os.chmod, locked / 'file.txt', 0o644)
        self.addCleanup(os.chmod, locked, 0o755)
        os.chmod(locked, stat.S_IRUSR | stat.S_IXUSR)
        with self.assertRaises(ValueError):
            update.install_package(make_package({'locked/file.txt': b'new'}), self.root)


class UpdateJobTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def run_job(self, info, payload):
        job = update.UpdateJob(self.root)
        with mock.patch.object(update, 'check', return_value=info), \
                mock.patch.object(job, '_download', return_value=payload):
            self.assertTrue(job.start())
            job._thread.join(timeout=10)
        return job.status()

    def test_done(self):
        info = {'latest': '9.9.9', 'asset': {'url': 'https://example.test/x.zip'}}
        payload = make_package({'web/app.js': b'new'})
        status = self.run_job(info, payload)
        self.assertEqual(status['phase'], 'done')
        self.assertFalse(status['running'])
        self.assertEqual(status['result']['version'], '9.9.9')
        self.assertEqual(status['result']['replaced'], 1)
        self.assertEqual((self.root / 'web' / 'app.js').read_bytes(), b'new')

    def test_failed_without_asset(self):
        status = self.run_job({'latest': '9.9.9', 'asset': None}, b'')
        self.assertEqual(status['phase'], 'failed')
        self.assertIn('更新包', status['error'])

    def test_failed_on_check_error(self):
        job = update.UpdateJob(self.root)
        with mock.patch.object(update, 'check', side_effect=ValueError('无法连接 GitHub')):
            job.start()
            job._thread.join(timeout=10)
        status = job.status()
        self.assertEqual((status['phase'], status['error']), ('failed', '无法连接 GitHub'))

    def test_second_start_is_rejected_while_running(self):
        job = update.UpdateJob(self.root)
        release = threading.Event()
        entered = threading.Event()

        def slow_download(url, size):
            entered.set()
            release.wait(timeout=10)
            return make_package({'web/app.js': b'new'})

        with mock.patch.object(update, 'check', return_value={'latest': '9.9.9', 'asset': {'url': 'u'}}), \
                mock.patch.object(job, '_download', side_effect=slow_download):
            job.start()
            self.assertTrue(entered.wait(timeout=5))
            self.assertFalse(job.start())
            release.set()
            job._thread.join(timeout=10)
        self.assertEqual(job.status()['phase'], 'done')


if __name__ == '__main__':
    unittest.main()