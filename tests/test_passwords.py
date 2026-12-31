import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from py_modules import gameser_sources as sources


class TestArchivePasswords(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.mount = self.root / 'mount'
        self.mount.mkdir()
        self.stage = self.root / 'stage'
        self.stage.mkdir()
        self.progress = []
        self.settings = {'local_root': str(self.mount), 'archive_passwords': ['fallback-wrong', 'fixture']}
        (self.root / 'plain.txt').write_bytes(b'plain')
        (self.root / 'secret.txt').write_bytes(b'encrypted fixture contents')

    def run_archive(self, suffix, password=None):
        job = {'local_paths': [f'pack.{suffix}']}
        if password is not None:
            job['password'] = password
        with patch.object(sources, '_download_local', wraps=sources._download_local) as download:
            sources.download_and_extract(job, self.stage, lambda *a: self.progress.append(a),
                                         lambda: None, self.settings)
        download.assert_called_once()
        self.assertEqual((self.stage / 'secret.txt').read_bytes(), b'encrypted fixture contents')
        self.assertEqual(self.progress[-1][0], 100)

    def build_zip(self):
        archive = str(self.mount / 'pack.zip')
        subprocess.run(['zip', '-q', archive, 'plain.txt'], cwd=self.root, check=True)
        subprocess.run(['zip', '-q', '-P', 'fixture', archive, 'secret.txt'], cwd=self.root, check=True)

    def test_plain_zip_uses_no_password_even_with_defaults(self):
        with zipfile.ZipFile(self.mount / 'pack.zip', 'w') as archive:
            archive.writestr('secret.txt', b'encrypted fixture contents')
        with patch.object(sources, '_extract_archive', wraps=sources._extract_archive) as extract:
            self.run_archive('zip')
        self.assertEqual([call.args[2] for call in extract.call_args_list], [None])

    def test_invalid_zip_is_not_retried_with_known_passwords(self):
        (self.mount / 'pack.zip').write_bytes(b'not a zip' * 4)
        with patch.object(sources, '_extract_archive', wraps=sources._extract_archive) as extract:
            with self.assertRaisesRegex(ValueError, 'Invalid ZIP'):
                self.run_archive('zip')
        extract.assert_called_once()

    def test_invalid_default_password_is_not_exposed(self):
        self.settings['archive_passwords'] = ['fixture\ud800']
        with patch.object(sources, '_download_local') as download:
            with self.assertRaisesRegex(ValueError, '^Invalid archive password$'):
                self.run_archive('zip')
        download.assert_not_called()

    @unittest.skipUnless(shutil.which('zip'), 'requires ZIP CLI tool')
    def test_zip_falls_back_after_partially_writing_the_archive(self):
        self.build_zip()
        with patch.object(sources, '_extract_archive', wraps=sources._extract_archive) as extract:
            self.run_archive('zip')
        self.assertEqual([call.args[2] for call in extract.call_args_list], [None, b'fallback-wrong', b'fixture'])
        self.assertEqual((self.stage / 'plain.txt').read_bytes(), b'plain')

    @unittest.skipUnless(shutil.which('zip'), 'requires ZIP CLI tool')
    def test_explicit_password_first_and_duplicate_is_not_retried(self):
        self.build_zip()
        with patch.object(sources, '_extract_archive', wraps=sources._extract_archive) as extract:
            self.run_archive('zip', 'fallback-wrong')
        self.assertEqual([call.args[2] for call in extract.call_args_list], [b'fallback-wrong', b'fixture'])

    @unittest.skipUnless(shutil.which('zip'), 'requires ZIP CLI tool')
    def test_exhaustion_cleans_partial_files_and_does_not_report_secrets(self):
        self.build_zip()
        self.settings['archive_passwords'] = ['fallback-wrong']
        with self.assertRaisesRegex(ValueError, 'archive password') as caught:
            self.run_archive('zip', 'explicit-wrong')
        self.assertFalse(list(self.stage.iterdir()))
        for password in ('explicit-wrong', 'fallback-wrong'):
            self.assertNotIn(password, str(caught.exception))
            self.assertNotIn(password, repr(self.progress))

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_real_rar_fallback_with_encrypted_headers(self):
        subprocess.run(['rar', 'a', '-cfg-', '-idq', '-hpfixture', str(self.mount / 'pack.rar'),
                        'secret.txt'], cwd=self.root, check=True)
        self.run_archive('rar')

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_real_rar_fallback_after_partially_writing_the_archive(self):
        archive = str(self.mount / 'pack.rar')
        subprocess.run(['rar', 'a', '-cfg-', '-idq', archive, 'plain.txt'], cwd=self.root, check=True)
        subprocess.run(['rar', 'a', '-cfg-', '-idq', '-pfixture', archive, 'secret.txt'], cwd=self.root, check=True)
        self.run_archive('rar')
        self.assertEqual((self.stage / 'plain.txt').read_bytes(), b'plain')
