import asyncio
import importlib
import json
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import gameser_rom
import gameser_sources
import gameser_baidu
import gameser_quark
from gameser_queue import Queue

with patch.dict(sys.modules, {'decky': types.ModuleType('decky')}):
    plugin = importlib.import_module('main')


class ShareQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_decky_login_rpc_delegates_without_changing_settings(self):
        service = plugin.Plugin()
        service.settings = {'quark_cli_path': '/fixture/quark'}
        with patch('gameser_login.provider_login_status', return_value={'state': 'signed_in'}) as status, \
                patch('gameser_login.start_provider_login', return_value={'state': 'manual_required'}) as start:
            self.assertEqual(await service.get_provider_login_status('quark'), {'state': 'signed_in'})
            self.assertEqual(await service.start_provider_login('quark'), {'state': 'manual_required'})
        status.assert_called_once_with('quark', service.settings)
        start.assert_called_once_with('quark', service.settings)
        self.assertIsNot(status.call_args.args[1], service.settings)
        self.assertIsNot(start.call_args.args[1], service.settings)

    async def test_configured_clients_feed_existing_extractor_without_resolver(self):
        with tempfile.TemporaryDirectory() as dirname:
            root = Path(dirname)
            queue = Queue(root / 'state', root, 'deck', {
                'baidu_cli_path': '/fixture/baidu', 'baidu_config_dir': '/fixture/account',
                'quark_cli_path': '/fixture/quark',
            }, plugin.download_job)

            def download(job, destination, check, settings):
                check()
                with zipfile.ZipFile(destination / 'game.zip', 'w') as archive:
                    archive.writestr('game.exe', b'MZ fixture executable')

            try:
                with patch.object(gameser_baidu, 'download_baidu', side_effect=download) as baidu, \
                        patch.object(gameser_quark, 'download_quark', side_effect=download) as quark, \
                        patch.object(plugin, 'resolve_share') as resolver:
                    for provider, url in [('baidu', 'https://pan.baidu.com/s/1test'),
                                          ('quark', 'https://pan.quark.cn/s/test')]:
                        row = queue.add({'name': 'game', 'links': [url], 'access_code': 'abcd'})
                        self.assertEqual(row['provider'], provider)
                        await asyncio.wait_for(queue.tasks[row['id']], 3)
                        result = queue.resolve(row['id'])
                        self.assertEqual(result['status'], 'awaiting_steam', result['detail'])
                        self.assertEqual(Path(result['executable']).read_bytes(), b'MZ fixture executable')
                    self.assertEqual((baidu.call_count, quark.call_count), (1, 1))
                    resolver.assert_not_called()
            finally:
                await queue.close()

    async def test_share_resolves_and_installs_archive_and_rom(self):
        with tempfile.TemporaryDirectory() as dirname:
            root = Path(dirname)
            settings = {'share_resolver_url': 'http://127.0.0.1:9010/resolve'}
            queue = Queue(root / 'state', root, 'deck', settings, plugin.download_job)
            url = 'https://pan.quark.cn/s/share_example'

            def resolve(share, code, kind, config):
                self.assertEqual((share, code), (url, 'abcd'))
                self.assertEqual(config['share_resolver_url'], settings['share_resolver_url'])
                return [{'name': 'game.zip' if kind == 'game' else 'title.xci',
                         'url': 'https://example.com/signed-download?signature=private'}]

            def transfer(source, output, *args):
                if output.parent.parent.name == 'switch':
                    return output.write_bytes(b'fixture')
                with zipfile.ZipFile(output, 'w') as archive:
                    archive.writestr('game.exe', b'MZ fixture executable')
                return output.stat().st_size

            try:
                with patch.object(plugin, 'resolve_share', side_effect=resolve) as resolver, \
                        patch.object(gameser_sources, '_download_direct', side_effect=transfer), \
                        patch.object(gameser_rom, '_download_direct', side_effect=transfer):
                    for kind in ('game', 'rom'):
                        item = queue.add({'name': 'game', 'kind': kind, 'links': [url], 'access_code': 'abcd'})
                        self.assertEqual(item['provider'], 'quark')
                        self.assertNotIn('access_code', item)
                        await asyncio.wait_for(queue.tasks[item['id']], 3)
                        result = queue.resolve(item['id'])
                        self.assertEqual(result['status'], 'awaiting_steam' if kind == 'game' else 'installed', result)
                        self.assertTrue(Path(result['executable']).is_file())
                    self.assertEqual(resolver.call_count, 2)
                persisted = json.loads(queue.file.read_text())
                self.assertTrue(all('share_url' not in item and 'access_code' not in item
                                    for item in persisted.values()))
                self.assertEqual(queue.claim()['kind'], 'game')
            finally:
                await queue.close()
