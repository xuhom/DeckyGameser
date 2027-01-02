import io
import json
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'py_modules'))

import gameser_cloudtools as tools
from gameser_settings import DEFAULTS


def build_zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return buffer.getvalue()


class CloudToolsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.saved = {}
        tools._installs.clear()
        with tools._login_lock:
            tools._login_state.update(state='idle', detail='', lines=[], urls=[])

    def test_defaults_include_cloud_tool_paths(self):
        for key in ('baidu_cli_path', 'baidu_config_dir', 'quark_cli_path'):
            self.assertIn(key, DEFAULTS)
            self.assertEqual(DEFAULTS[key], '')

    def test_fetch_requires_https(self):
        for url in ('http://example.com/x', 'ftp://example.com/x', '/local/path', 'https://'):
            with self.assertRaises(ValueError):
                tools._fetch(url)

    def test_install_baidu(self):
        payload = b'#!/bin/sh\nexit 0\n'
        data = build_zip([(tools.BAIDU_BINARY, payload), ('LICENSE', b'mit')])
        with patch.object(tools, '_fetch', return_value=data), \
                patch.object(tools, 'BAIDU_ZIP_SHA256', __import__('hashlib').sha256(data).hexdigest()):
            result = tools.install_baidu({}, self.home, self.saved.update)
        target = self.home / '.local' / 'bin' / 'BaiduPCS-Go'
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), payload)
        self.assertTrue(target.stat().st_mode & 0o111)
        config = self.home / tools.BAIDU_CONFIG_DIR
        self.assertTrue(config.is_dir())
        self.assertEqual(self.saved['baidu_cli_path'], str(target))
        self.assertEqual(self.saved['baidu_config_dir'], str(config))
        self.assertIn('installed', result)

    def test_install_baidu_rejects_bad_digest(self):
        data = build_zip([(tools.BAIDU_BINARY, b'x')])
        with patch.object(tools, '_fetch', return_value=data), \
                patch.object(tools, 'BAIDU_ZIP_SHA256', '0' * 64):
            with self.assertRaises(ValueError):
                tools.install_baidu({}, self.home, self.saved.update)

    def test_install_quark(self):
        config = json.dumps({'data': {'config': {
            'qkPan': 'https://pdds.quark.cn/download/quarkclouddrive-1.0.26.zip',
            'qkPanVersion': '1.0.26'}}}).encode()
        data = build_zip([('scripts/quark-drive.cjs', b'//main'),
                          ('scripts/quark-clouddrive.cjs', b'//cli'),
                          ('README.md', b'# docs'), ('scripts/evil.sh', b'nope')])
        responses = [config, data]

        def fetch(url, limit=tools.MAX_TOOL_BYTES):
            self.assertIn('https://', url)
            return responses.pop(0)

        with patch.object(tools, '_fetch', side_effect=fetch), \
                patch.object(tools, '_node_executable', return_value='/usr/bin/node'):
            result = tools.install_quark({}, self.home, self.saved.update)
        wrapper = self.home / '.local' / 'bin' / 'quarkclouddrive'
        self.assertTrue(wrapper.is_file())
        text = wrapper.read_text()
        self.assertIn('exec /usr/bin/node', text)
        self.assertIn('quark-drive.cjs', text)
        scripts = self.home / tools.QUARK_HOME / 'scripts'
        self.assertTrue((scripts / 'quark-drive.cjs').is_file())
        self.assertTrue((scripts / 'quark-clouddrive.cjs').is_file())
        self.assertFalse((scripts / 'evil.sh').exists())
        self.assertEqual(self.saved['quark_cli_path'], str(wrapper))
        self.assertIn('1.0.26', result)

    def test_install_quark_rejects_bad_host(self):
        config = json.dumps({'data': {'config': {
            'qkPan': 'https://evil.example.com/x.zip', 'qkPanVersion': '1.0.26'}}}).encode()
        with patch.object(tools, '_fetch', return_value=config), \
                patch.object(tools, '_node_executable', return_value='/usr/bin/node'):
            with self.assertRaises(ValueError):
                tools.install_quark({}, self.home, self.saved.update)

    def test_login_baidu(self):
        config = self.home / 'baidu-config'
        config.mkdir()
        settings = {'baidu_cli_path': str(self.home / 'BaiduPCS-Go'),
                    'baidu_config_dir': str(config)}
        outputs = ['', '当前帐号 uid: 123, 用户名: demo\n']
        calls = []

        def run_cli(argv, check, **kwargs):
            calls.append((argv, kwargs))
            return outputs.pop(0)

        with patch.object(tools, 'run_cli', side_effect=run_cli):
            result = tools.login_baidu(settings, {'bduss': 'b', 'stoken': 's'})
        self.assertEqual(result, {'ok': True, 'state': 'signed_in'})
        self.assertIn('-bduss=b', calls[0][0])
        self.assertEqual(calls[0][1]['env']['BAIDUPCS_GO_CONFIG_DIR'], str(config))
        with patch.object(tools, 'run_cli', side_effect=run_cli):
            outputs.append('当前帐号 uid: 0, 用户名: demo\n')
            outputs.insert(0, '')
            with self.assertRaises(ValueError):
                tools.login_baidu(settings, {'cookies': 'x' * 10})

    def test_login_baidu_requires_credentials(self):
        with self.assertRaises(ValueError):
            tools.login_baidu({'baidu_cli_path': '/x/BaiduPCS-Go',
                               'baidu_config_dir': str(self.home)}, {})

    def test_tool_status_not_installed(self):
        status = tools.tool_status('baidu', {})
        self.assertFalse(status['installed'])
        self.assertEqual(status['login']['state'], 'not_configured')
        with self.assertRaises(ValueError):
            tools.tool_status('other', {})

    def test_start_install_and_quark_login(self):
        def fake_installer(settings, home, save, report=None):
            report('working')
            return 'fake installed'

        with patch.dict(tools._INSTALLERS, {'baidu': fake_installer}):
            tools.start_install('baidu', {}, self.home, self.saved.update)
            for _ in range(100):
                if tools.install_status('baidu')['state'] == 'done':
                    break
                time.sleep(0.02)
            self.assertEqual(tools.install_status('baidu')['detail'], 'fake installed')

        cli = self.home / 'quarkclouddrive'
        cli.write_text('#!/bin/sh\n')
        settings = {'quark_cli_path': str(cli)}
        with patch.object(tools, 'run_cli', return_value=''), \
                patch.object(tools, 'provider_login_status',
                             return_value={'provider': 'quark', 'state': 'signed_in', 'message': 'ok'}):
            tools.start_quark_login(settings, {'token': 'abc'})
            for _ in range(200):
                if tools.quark_login_status()['state'] == 'done':
                    break
                time.sleep(0.02)
            self.assertEqual(tools.quark_login_status()['state'], 'done')
        with self.assertRaises(ValueError):
            tools.start_install('other', {}, self.home, self.saved.update)


if __name__ == '__main__':
    unittest.main()
