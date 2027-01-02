import tempfile
import unittest
import zipfile
from pathlib import Path

from gameser_layout import align_update_source, check_entry, merge_update, prepare_install
from gameser_queue import Queue


class LayoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stage = self.root / 'stage'
        self.extracted = self.stage / '.payload'
        self.extracted.mkdir(parents=True)

    def file(self, relative, data=b'MZ'):
        path = self.extracted / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_player_skips_diagnostics_and_crash_handlers(self):
        for exe in ('AoW', 'AoWCrashHandler', 'AoWNetworkDiagnosticsTool', 'UnityCrashHandler64'):
            self.file(f'Age of Water/{exe}.exe')
        self.assertEqual(prepare_install(self.stage, self.extracted, '水之纪元'), Path('Age of Water/AoW.exe'))

    def test_unity_zip_uses_original_archive_and_skips_crash_handler(self):
        from gameser_sources import download_and_extract
        cache = self.root / 'cache'
        cache.mkdir(mode=0o700)
        spool = cache / 'provider-files'
        spool.mkdir()
        with zipfile.ZipFile(spool / 'game.zip', 'w') as archive:
            for name in ('SnowFall.exe', 'UnityCrashHandler64.exe', 'UnityCrashHandler32.exe'):
                archive.writestr('Build/' + name, b'MZ')
        download_and_extract({'local_paths': ['game.zip']}, self.extracted, lambda *_: None,
                             lambda: None, {'download_dir': str(cache), 'local_root': str(spool)})
        self.assertEqual(prepare_install(self.stage, self.extracted, '雪落情书时'), Path('Build/SnowFall.exe'))
        self.assertEqual(list(cache.iterdir()), [spool])

    def test_unique_top_folder_keeps_its_name_and_shape(self):
        self.file('原装 Game/Game.exe')
        self.file('原装 Game/data/readme.txt', b'hello')
        entry = prepare_install(self.stage, self.extracted, 'Different title')
        self.assertEqual(entry, Path('原装 Game/Game.exe'))
        self.assertEqual((self.stage / '原装 Game/data/readme.txt').read_bytes(), b'hello')
        self.assertEqual(list(self.stage.iterdir()), [self.stage / '原装 Game'])

    def test_flat_archive_gets_a_safe_title_folder(self):
        self.file('Game.exe')
        self.file('Data/file', b'hello')
        entry = prepare_install(self.stage, self.extracted, '../My / Game')
        self.assertEqual(entry, Path('My Game/Game.exe'))
        self.assertTrue((self.stage / 'My Game/Data/file').is_file())

    def test_direct_flat_archive_keeps_data_and_preserves_same_named_child(self):
        program = self.file('Game.exe')
        inode = program.stat().st_ino
        self.file('Game/Data/file', b'hello')
        entry = prepare_install(self.extracted, self.extracted, 'Game')
        self.assertEqual(entry, Path('Game (2)/Game.exe'))
        self.assertEqual((self.extracted / entry).stat().st_ino, inode)
        self.assertEqual((self.extracted / 'Game (2)/Game/Data/file').read_bytes(), b'hello')

    def test_unsafe_unique_folder_is_not_used_as_install_name(self):
        self.file('.hidden/Game.exe')
        entry = prepare_install(self.stage, self.extracted, 'My Game')
        self.assertEqual(entry, Path('My Game/.hidden/Game.exe'))

    def test_title_match_beats_other_likely_launchers(self):
        self.file('Release/Launcher.exe')
        self.file('Release/My-Game/Binaries/Win64/MyGame-Win64-Shipping.exe')
        self.file('Release/My-Game/Binaries/Win64/Alternate.exe')
        entry = prepare_install(self.stage, self.extracted, 'My Game')
        self.assertEqual(entry.name, 'MyGame-Win64-Shipping.exe')

    def test_settings_redists_and_plugin_installers_not_candidates(self):
        self.file('Release/Real.exe')
        for name in ('Uninstall Game.exe', 'GameSettings.exe', '_CommonRedist/DXSETUP.exe',
                     'Plugins/VR/Binaries/Win64/PluginSetup.exe', 'EOSBootstrapper.exe',
                     'Engine/Binaries/Win64/CrashReportClient.exe', 'Pretend.exe'):
            self.file('Release/' + name, b'not a program' if name == 'Pretend.exe' else b'MZ')
        entry = prepare_install(self.stage, self.extracted, 'My Game')
        self.assertEqual(entry.name, 'Real.exe')

    def test_equally_likely_programs_require_explicit_archive_path(self):
        self.file('Release/Alpha.exe')
        self.file('Release/Beta.exe')
        with self.assertRaises(ValueError) as context:
            prepare_install(self.stage, self.extracted, 'My Game')
        import json
        payload = json.loads(str(context.exception))
        self.assertEqual(payload['error'], 'multiple_executables')
        self.assertEqual(payload['candidates'], ['Release/Alpha.exe', 'Release/Beta.exe'])
        entry = prepare_install(self.stage, self.extracted, 'My Game', 'Release/Beta.exe')
        self.assertEqual(entry, Path('Release/Beta.exe'))

    def test_no_executables_reports_missing_executable_error(self):
        self.file('Release/readme.txt', b'hello')
        self.file('Release/data/config.json', b'{}')
        with self.assertRaises(ValueError) as context:
            prepare_install(self.stage, self.extracted, 'My Game')
        self.assertIn('未找到可执行文件', str(context.exception))

    def test_non_executable_named_appimage_is_not_selected(self):
        self.file('fake.AppImage', b'not an ELF')
        self.file('launch.sh', b'#!/bin/sh\n')
        entry = prepare_install(self.stage, self.extracted, 'My Game')
        self.assertEqual(entry.name, 'launch.sh')
        self.assertTrue((self.stage / entry).stat().st_mode & 0o100)

    def test_entry_check_rejects_upward_traversal_and_symlink_components(self):
        self.file('actual/Game.exe')
        (self.extracted / 'alias').symlink_to('actual', target_is_directory=True)
        for relative in ('../outside.exe', '/etc/shadow', 'alias/Game.exe'):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                check_entry(self.extracted, relative)
        with self.assertRaises(ValueError):
            prepare_install(self.stage, self.extracted, 'My Game', 'actual/Game.exe')

    def test_hardlinked_executable_is_not_modified_or_published(self):
        outside = self.root / 'outside.sh'
        outside.write_bytes(b'#!/bin/sh\n')
        (self.extracted / 'game.sh').hardlink_to(outside)
        with self.assertRaises(ValueError):
            prepare_install(self.stage, self.extracted, 'My Game')
        self.assertFalse(outside.stat().st_mode & 0o100)


class QueueLayoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_publish_and_recover_without_deleting_unrelated_same_name(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()

            def extract(job, stage, progress, check, settings):
                (stage / 'Release').mkdir()
                (stage / 'Release/Game.exe').write_bytes(b'MZ')

            queue = Queue(home / 'state', home, 'deck', {}, extract)
            other = home / 'Games/DeckyGameser/Release'
            other.mkdir(parents=True)
            (other / 'keep.txt').touch()
            job = queue.add({'name': 'My Game', 'links': ['https://example.com/game.zip']})
            await queue.tasks[job['id']]
            item = queue.resolve(job['id'])
            owner, _, _ = queue.paths(item)
            entry = Path(item['executable']).relative_to(owner)
            self.assertEqual(entry, Path('Release/Game.exe'))

            # Simulate process exit after the atomic rename, before saving installed state.
            item.update(status='extracting', pending_entry=str(entry), executable='')
            queue.save()
            reloaded = Queue(home / 'state', home, 'deck', {}, extract)
            reloaded.action(job['id'], 'resume')
            await reloaded.tasks[job['id']]
            self.assertEqual(reloaded.resolve(job['id'])['executable'], str(owner / entry))
            reloaded.action(job['id'], 'delete')
            self.assertFalse(owner.exists())
            self.assertTrue((other / 'keep.txt').exists())

    async def test_ambiguous_executables_wait_for_selection_then_continue(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()

            def extract(job, stage, progress, check, settings):
                (stage / 'Release').mkdir()
                (stage / 'Release/Alpha.exe').write_bytes(b'MZ')
                (stage / 'Release/Beta.exe').write_bytes(b'MZ')

            queue = Queue(home / 'state', home, 'deck', {}, extract)
            job = queue.add({'name': 'My Game', 'links': ['https://example.com/game.zip']})
            await queue.tasks[job['id']]
            item = queue.resolve(job['id'])
            self.assertEqual(item['status'], 'awaiting_entry')
            self.assertEqual(item['executable_candidates'], ['Release/Alpha.exe', 'Release/Beta.exe'])
            owner, _, _ = queue.paths(item)
            # The extracted content must survive so the user can choose a launcher.
            self.assertTrue((owner / 'Release' / 'Alpha.exe').exists())
            self.assertTrue((owner / 'Release' / 'Beta.exe').exists())
            # Reject a candidate that is not one of the extracted files.
            with self.assertRaises(ValueError):
                queue.select_entry(job['id'], 'Release/Missing.exe')
            result = queue.select_entry(job['id'], 'Release/Beta.exe')
            self.assertEqual(result['status'], 'queued')
            await queue.tasks[job['id']]
            item = queue.resolve(job['id'])
            self.assertEqual(item['status'], 'awaiting_steam')
            self.assertEqual(item['executable'], str(owner / 'Release/Beta.exe'))
            self.assertNotIn('executable_candidates', item)
            queue.action(job['id'], 'delete')
            self.assertFalse(owner.exists())

    async def test_awaiting_entry_stops_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()

            def extract(job, stage, progress, check, settings):
                (stage / 'Release').mkdir()
                (stage / 'Release/Alpha.exe').write_bytes(b'MZ')
                (stage / 'Release/Beta.exe').write_bytes(b'MZ')

            queue = Queue(home / 'state', home, 'deck', {}, extract)
            job = queue.add({'name': 'My Game', 'links': ['https://example.com/game.zip']})
            await queue.tasks[job['id']]
            owner, _, _ = queue.paths(queue.resolve(job['id']))
            queue.action(job['id'], 'stop')
            self.assertFalse(owner.exists())
            self.assertEqual(queue.resolve(job['id'])['status'], 'stopped')


class UpdateMatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.staging = self.root / 'staging'
        self.staging.mkdir()
        self.target = self.root / 'target'
        self.target.mkdir()

    def dirs(self, base, *names):
        for name in names:
            (base / name).mkdir()

    def test_wrapper_directory_is_aligned_and_high_match_passes(self):
        self.dirs(self.target, 'Game', 'Engine', 'Plugins')
        wrapper = self.staging / 'Game1.Build20270102'
        wrapper.mkdir()
        self.dirs(wrapper, 'Game', 'Engine', 'Plugins')
        source = align_update_source(self.staging, self.target)
        self.assertEqual(source, wrapper)

    def test_low_directory_match_is_refused(self):
        self.dirs(self.target, 'Game', 'Engine', 'Plugins')
        self.dirs(self.staging, 'Something', 'Else', 'Extras')
        with self.assertRaises(ValueError) as ctx:
            align_update_source(self.staging, self.target)
        self.assertIn('匹配度', str(ctx.exception))

    def test_empty_target_accepts_any_payload(self):
        self.dirs(self.staging, 'Whatever')
        source = align_update_source(self.staging, self.target)
        self.assertEqual(source, self.staging / 'Whatever')

    def test_file_only_payload_with_structured_target_is_refused(self):
        self.dirs(self.target, 'Game', 'Engine')
        (self.staging / 'readme.txt').write_text('x')
        with self.assertRaises(ValueError):
            align_update_source(self.staging, self.target)

    def test_file_only_payload_with_file_only_target_merges(self):
        (self.target / 'old.dat').write_text('keep')
        (self.staging / 'new.dat').write_text('new')
        source = align_update_source(self.staging, self.target)
        self.assertEqual(source, self.staging)
        merge_update(source, self.target)
        self.assertEqual((self.target / 'new.dat').read_text(), 'new')
        self.assertEqual((self.target / 'old.dat').read_text(), 'keep')

    def test_merge_refuses_symlink_in_payload(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (self.staging / 'link').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            merge_update(self.staging, self.target)

    def test_merge_refuses_type_conflict(self):
        (self.staging / 'item').mkdir()
        (self.target / 'item').write_text('file')
        with self.assertRaises(ValueError):
            merge_update(self.staging, self.target)

    def test_threshold_is_configurable(self):
        self.dirs(self.target, 'Game', 'Engine', 'Plugins')
        wrapper = self.staging / 'Build'
        wrapper.mkdir()
        self.dirs(wrapper, 'Game', 'Engine')
        with self.assertRaises(ValueError):
            align_update_source(self.staging, self.target, 0.8)
        source = align_update_source(self.staging, self.target, 0.5)
        self.assertEqual(source, wrapper)
