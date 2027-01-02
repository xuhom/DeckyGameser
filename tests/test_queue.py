import asyncio
import tempfile
import unittest
from pathlib import Path
from datetime import datetime

from gameser_queue import Queue, classify


class QueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()
        self.queue = Queue(self.home / 'state', self.home, 'deck', {}, self.extract)

    async def asyncTearDown(self):
        await self.queue.close()
        self.tmp.cleanup()

    @staticmethod
    def extract(job, staging, progress, check, settings):
        check()
        progress(90, 'Extracting')
        (staging / 'game.exe').write_bytes(b'MZ')

    async def test_install_claim_delete_and_reload(self):
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.claim()
        self.assertEqual(item['status'], 'configuring')
        self.assertNotIn('url', item)
        self.queue.steam_created(item['id'], 345)
        self.queue.steam_finished(item['id'], ['artwork unavailable'])
        self.queue.action(item['id'], 'delete')
        self.assertEqual(self.queue.list()[0]['status'], 'deleting')
        self.assertEqual(self.queue.claim()['id'], item['id'])
        self.queue.steam_deleted(item['id'])
        self.assertFalse(Path(item['executable']).exists())
        self.assertEqual(Queue(self.home / 'state', self.home, 'deck', {}, self.extract).list(), [])

    async def test_reject_unmanaged_root(self):
        with self.assertRaises(ValueError):
            self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip'], 'game_root': '/'})

    async def test_ids_use_daily_sequence(self):
        day = datetime.now().strftime('%Y%m%d')
        first = self.queue.add({'name': 'A', 'links': ['https://example.com/a.zip']})
        await self.queue.tasks[first['id']]
        second = self.queue.add({'name': 'B', 'links': ['https://example.com/b.zip']})
        await self.queue.tasks[second['id']]
        self.assertRegex(first['id'], rf'^{day}-[1-9][0-9]*$')
        self.assertRegex(second['id'], rf'^{day}-[1-9][0-9]*$')
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(int(second['id'].split('-')[1]), int(first['id'].split('-')[1]) + 1)

    async def test_legacy_hex_ids_and_sequence_skip(self):
        day = datetime.now().strftime('%Y%m%d')
        root = self.home / 'Games' / 'DeckyGameser'
        root.mkdir(parents=True)
        (root / f'gameser-{day}-1').mkdir()
        item = {'id': 'a' * 32, 'root': str(root), 'download_root': ''}
        self.queue.items[item['id']] = item
        self.assertEqual(self.queue.next_id(root), f'{day}-2')
        final, stage, cache = self.queue.paths(item)
        self.assertEqual(final, root / ('gameser-' + 'a' * 32))
        self.assertEqual(stage, root / ('.gameser-part-' + 'a' * 32))
        self.assertEqual(cache, self.queue.download_root('') / ('.gameser-download-' + 'a' * 32))

    async def test_direct_install_keeps_wrapper_in_place(self):
        observations = []

        def extract(job, output, progress, check, settings):
            wrapper = output / 'Release'
            wrapper.mkdir()
            (wrapper / 'game.exe').write_bytes(b'MZ')
            observations.append((output, wrapper.stat().st_ino))

        self.queue.extractor = extract
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.resolve(job['id'])
        final, stage, _ = self.queue.paths(item)
        self.assertEqual(observations, [(final, (final / 'Release').stat().st_ino)])
        self.assertFalse(stage.exists())
        self.assertEqual(Path(item['executable']), final / 'Release/game.exe')

    async def test_foreign_final_is_not_removed_on_failure_or_delete(self):
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        item = self.queue.resolve(job['id'])
        final = self.queue.paths(item)[0]
        final.mkdir(parents=True)
        (final / 'keep').touch()
        await self.queue.tasks[job['id']]
        self.assertEqual(item['status'], 'failed')
        self.queue.action(job['id'], 'delete')
        self.assertTrue((final / 'keep').exists())

    async def test_pause_removes_only_incomplete_owned_directory(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def extract(job, output, progress, check, settings):
            (output / 'incomplete').touch()
            (Path(settings['download_dir']) / 'cached').touch()
            loop.call_soon_threadsafe(started.set)
            self.queue.flags[job['id']].wait(3)
            check()

        self.queue.extractor = extract
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        item = self.queue.resolve(job['id'])
        final, stage, cache = self.queue.paths(item)
        await asyncio.wait_for(started.wait(), 3)
        self.assertTrue((final / 'incomplete').is_file())
        self.assertFalse(stage.exists())
        self.queue.action(job['id'], 'pause')
        await self.queue.tasks[job['id']]
        self.assertEqual(item['status'], 'paused')
        self.assertFalse(final.exists())
        self.assertTrue((cache / 'cached').exists())

    async def test_replaced_direct_directory_is_never_cleaned(self):
        def extract(job, output, progress, check, settings):
            output.rename(output.with_name('original'))
            output.mkdir()
            (output / 'keep').touch()
            raise ValueError('simulated interruption')

        self.queue.extractor = extract
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.resolve(job['id'])
        final, _, _ = self.queue.paths(item)
        self.assertEqual(item['status'], 'failed')
        with self.assertRaisesRegex(ValueError, '已被替换'):
            self.queue.action(job['id'], 'delete')
        self.assertTrue((final / 'keep').is_file())

    async def test_interrupted_owned_direct_install_restarts_clean(self):
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.resolve(job['id'])
        final = self.queue.paths(item)[0]
        (final / 'incomplete').touch()
        item.update(status='extracting', executable='', url='https://example.com/game.zip')
        self.queue.save()
        queue = Queue(self.home / 'state', self.home, 'deck', {}, self.extract)
        queue.action(job['id'], 'resume')
        await queue.tasks[job['id']]
        self.assertEqual(queue.resolve(job['id'])['status'], 'awaiting_steam')
        self.assertFalse((final / 'incomplete').exists())
        await queue.close()

    async def test_separate_cache_removed_after_install(self):
        self.queue.settings.update(download_root=str(self.home / 'scratch'))
        final_root = self.home / 'library'
        seen = []

        def extract(job, staging, progress, check, settings):
            cache = Path(settings['download_dir'])
            seen.append(cache)
            (cache / 'game.zip').write_bytes(b'archive')
            self.extract(job, staging, progress, check, settings)

        self.queue.extractor = extract
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip'], 'game_root': str(final_root)})
        await self.queue.tasks[job['id']]
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].parent, self.home / 'scratch')
        self.assertFalse(seen[0].exists())
        self.assertTrue(Path(self.queue.list()[0]['executable']).is_relative_to(final_root))
        self.assertTrue(Path(self.queue.list()[0]['executable']).exists())

    async def test_resume_legacy_failed_job_uses_new_cache_root(self):
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.items[job['id']]
        final = self.queue.paths(item)[0]
        self.queue.discard(final)
        item.pop('download_root', None)
        item.pop('legacy_download', None)
        item.update(status='failed', url='https://example.com/game.zip')
        root = self.home / 'scratch'
        legacy = final.parent / ('.gameser-download-' + job['id'])
        legacy.mkdir(mode=0o755)
        self.queue.settings['download_root'] = str(root)
        self.assertEqual(self.queue.paths(item)[2].parent, root)
        self.queue.action(job['id'], 'resume')
        await self.queue.tasks[job['id']]
        self.assertEqual(item['status'], 'awaiting_steam')
        self.assertFalse(legacy.exists())

    async def test_failed_job_keeps_archive_and_pins_cache_root(self):
        root = self.home / 'scratch'
        self.queue.settings['download_root'] = str(root)

        def fail(job, staging, progress, check, settings):
            (Path(settings['download_dir']) / 'game.zip').write_bytes(b'partial')
            raise ValueError('fixture failure')

        self.queue.extractor = fail
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.items[job['id']]
        self.queue.settings['download_root'] = str(self.home / 'other')
        cache = self.queue.paths(item)[2]
        self.assertEqual(item['status'], 'failed')
        self.assertFalse(self.queue.paths(item)[0].exists())
        self.assertEqual(cache.parent, root)
        self.assertTrue((cache / 'game.zip').is_file())
        self.queue.action(job['id'], 'stop')
        self.assertFalse(cache.exists())

    def test_provider_uses_exact_host(self):
        self.assertEqual(classify('https://pan.baidu.com/s/a'), 'baidu')
        self.assertEqual(classify('https://pan.baidu.com.example.com/a.zip'), 'direct')

    async def test_stopped_job_cannot_be_resumed(self):
        job = self.queue.add({'name': 'Example', 'links': ['https://example.com/game.zip']})
        self.queue.action(job['id'], 'stop')
        await self.queue.tasks[job['id']]
        self.assertEqual(self.queue.list()[0]['status'], 'stopped')
        with self.assertRaises(ValueError):
            self.queue.action(job['id'], 'resume')

    async def test_update_job_merges_into_existing_directory(self):
        target = self.home / 'Games' / 'Existing'
        target.mkdir(parents=True)
        (target / 'old.txt').write_text('keep me')
        job = self.queue.add({'mode': 'update', 'target': str(target),
                              'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.list()[0]
        self.assertEqual(item['status'], 'updated')
        self.assertEqual(item['progress'], 100)
        self.assertEqual((target / 'old.txt').read_text(), 'keep me')
        self.assertTrue((target / 'game.exe').is_file())
        self.assertNotIn('steam_app_id', item)
        self.assertNotIn('executable', item)
        self.assertEqual(self.queue.claim(), None)

    async def test_update_delete_keeps_game_files(self):
        target = self.home / 'Games' / 'Existing2'
        target.mkdir(parents=True)
        job = self.queue.add({'mode': 'update', 'target': str(target),
                              'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        self.queue.action(job['id'], 'delete')
        self.assertEqual(self.queue.list(), [])
        self.assertTrue(target.is_dir())
        self.assertTrue((target / 'game.exe').is_file())

    async def test_update_requires_existing_target_directory(self):
        with self.assertRaises(ValueError):
            self.queue.add({'mode': 'update', 'target': str(self.home / 'missing'),
                            'links': ['https://example.com/game.zip']})

    async def test_update_rejects_rom_and_bad_targets(self):
        target = self.home / 'Games' / 'Existing3'
        target.mkdir(parents=True)
        with self.assertRaises(ValueError):
            self.queue.add({'mode': 'update', 'kind': 'rom', 'target': str(target),
                            'links': ['https://example.com/game.nsp']})
        with self.assertRaises(ValueError):
            self.queue.add({'mode': 'update', 'target': '/', 'links': ['https://example.com/game.zip']})
        with self.assertRaises(ValueError):
            self.queue.add({'mode': 'update', 'target': str(self.home / 'state'),
                            'links': ['https://example.com/game.zip']})

    async def test_update_failure_keeps_directory_and_reports_update(self):
        def extract(job, output, progress, check, settings):
            raise ValueError('坏档')

        self.queue.extractor = extract
        target = self.home / 'Games' / 'Existing4'
        target.mkdir(parents=True)
        (target / 'old.txt').write_text('keep me')
        job = self.queue.add({'mode': 'update', 'target': str(target),
                              'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.list()[0]
        self.assertEqual(item['status'], 'failed')
        self.assertIn('坏档', item['detail'])
        self.assertTrue((target / 'old.txt').is_file())

    async def test_update_aligns_wrapper_and_merges_matching_dirs(self):
        target = self.home / 'Games' / 'Game1.Build20270101'
        for name in ('Game', 'Engine', 'Plugins'):
            (target / name).mkdir(parents=True)

        def extract(job, output, progress, check, settings):
            check()
            wrapper = output / 'Game1.Build20270102'
            for name in ('Game', 'Engine', 'Plugins'):
                (wrapper / name).mkdir(parents=True)
                check()
            (wrapper / 'Game' / 'game.exe').write_bytes(b'MZ')
            (wrapper / 'Engine' / 'Engine.dll').write_bytes(b'X')

        self.queue.extractor = extract
        job = self.queue.add({'mode': 'update', 'target': str(target),
                              'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.list()[0]
        self.assertEqual(item['status'], 'updated')
        self.assertTrue((target / 'Game' / 'game.exe').is_file())
        self.assertTrue((target / 'Engine' / 'Engine.dll').is_file())
        self.assertFalse((target / 'Game1.Build20270102').exists())
        self.assertFalse(list(self.home.glob('.cache/.gameser-stage-*')))

    async def test_update_refuses_low_directory_match(self):
        target = self.home / 'Games' / 'Mismatch'
        for name in ('Game', 'Engine', 'Plugins'):
            (target / name).mkdir(parents=True)
        (target / 'Keep.txt').write_text('untouched')

        def extract(job, output, progress, check, settings):
            check()
            (output / 'Something').mkdir()
            (output / 'Something' / 'Else.bin').write_bytes(b'X')

        self.queue.extractor = extract
        job = self.queue.add({'mode': 'update', 'target': str(target),
                              'links': ['https://example.com/game.zip']})
        await self.queue.tasks[job['id']]
        item = self.queue.list()[0]
        self.assertEqual(item['status'], 'failed')
        self.assertIn('匹配度', item['detail'])
        self.assertEqual((target / 'Keep.txt').read_text(), 'untouched')
        self.assertEqual(sorted(p.name for p in target.iterdir()), ['Engine', 'Game', 'Keep.txt', 'Plugins'])
