import json
import tempfile
import unittest
from pathlib import Path

from gameser_settings import Settings


class SettingsTest(unittest.TestCase):
    def test_obsolete_openlist_url_does_not_block_startup(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / 'config.json'
            path.write_text(json.dumps({'openlist_url': 'http://192.168.1.2:5244',
                                        'openlist_mount': '/old/path', 'web_port': 8976}))
            settings = Settings(path, root, Path)
            self.assertEqual(settings.public()['web_port'], 8976)
            self.assertEqual(json.loads(path.read_text()), {'web_port': 8976})

    def test_custom_web_token_is_private_and_survives_reload(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / 'config.json'
            token = 'Fixture-Web-Token-123'
            settings = Settings(path, root, Path)
            public = settings.update({'web_access_token': token})
            self.assertNotIn('web_access_token', public)
            self.assertTrue(public['web_access_token_configured'])
            restored = Settings(path, root, Path)
            for invalid in ('123456', 'long token but with spaces', 'token#not-url-safe-123'):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    restored.update({'web_access_token': invalid})
            self.assertEqual(restored.data['web_access_token'], token)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_secret_fields_are_write_only_and_atomically_updated(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = Settings(root / 'config.json', root, lambda value: Path(value or root / 'Games'))
            settings.update({'archive_passwords': ['one', 'two'], 'steamgriddb_api_key': 'secret', 'web_port': 8976})
            public = settings.public()
            self.assertEqual(public['archive_password_count'], 2)
            self.assertTrue(public['steamgriddb_configured'])
            self.assertNotIn('steamgriddb_api_key', public)
            self.assertNotIn('archive_passwords', public)
            self.assertEqual((root / 'config.json').stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                settings.update({'language': 'en', 'web_host': 'example.com'})
            self.assertEqual(settings.data['language'], 'zh-CN')
            settings.update({'language': 'en'})
            self.assertEqual(settings.data['archive_passwords'], ['one', 'two'])
