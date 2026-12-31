import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gameser_baidu import download_baidu


class BaiduTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.destination = root / 'spool'
        self.destination.mkdir()
        self.config = root / 'config'
        self.config.mkdir()
        self.settings = {'baidu_cli_path': str(root / 'BaiduPCS-Go'), 'baidu_config_dir': str(self.config),
                         '_cloud_env': {'HOME': '/test-profile'}, '_cloud_identity': (10, 20)}
        self.job = {'id': '123', 'share_url': 'https://pan.baidu.com/s/1Demo?pwd=a123',
                    'access_code': '', 'kind': 'game'}
        self.remote = None
        self.cwd = '/original'
        self.transferred = False
        self.calls = []
        self.transfer_result = '分享链接转存到网盘成功, 保存了demo.zip到当前目录\n'
        self.transfer_error = None
        self.list_error = None
        self.download_result = '\n下载结束, 时间: 1s, 数据总量: 1B\n'
        self.tree = '└── demo.zip\n'
        self.volumes = []
        self.mock = patch('gameser_baidu.run_cli', side_effect=self.cli).start()
        self.addCleanup(patch.stopall)

    def cli(self, argv, check, *, env, cwd=None, timeout=180, identity=None, monitor=None):
        check()
        self.assertEqual(argv[0], self.settings['baidu_cli_path'])
        self.assertEqual(env, {'HOME': '/test-profile', 'BAIDUPCS_GO_CONFIG_DIR': str(self.config)})
        self.assertEqual(identity, (10, 20))
        command, *args = argv[1:]
        self.calls.append(command)
        if command == '--version':
            return 'BaiduPCS-Go version v4.0.2\n'
        if command == 'who':
            return '当前帐号 uid: 1234, 用户名: not-for-logs, 性别: , 年龄: 0.0\n'
        if command == 'ls':
            if self.list_error:
                return self.list_error
            if self.remote is None:
                return '列出目录: 遇到错误, 远端服务器返回错误, 代码: 31066, 消息: 文件或目录不存在\n'
            self.assertEqual(args, [self.remote])
            dirs = int(self.transferred and bool(self.volumes))
            return f'\n当前目录: {self.remote}\n----\n   文件总数: {int(self.transferred) - dirs}, 目录总数: {dirs}\n----\n'
        if command == 'mkdir':
            self.assertIsNone(self.remote)
            self.remote = args[0]
            self.assertRegex(self.remote, r'^/DeckyGameser-[a-f0-9]+$')
            return f'创建目录成功: {self.remote}\n'
        if command == 'pwd':
            return self.cwd + '\n'
        if command == 'cd':
            self.cwd = args[0]
            return f'改变工作目录: {self.cwd}\n'
        if command == 'transfer':
            self.assertEqual(args, ['https://pan.baidu.com/s/1Demo', 'a123'])
            self.assertEqual(self.cwd, self.remote)
            self.transferred = True
            if self.transfer_error is not None:
                raise self.transfer_error
            return self.transfer_result
        if command == 'tree':
            self.assertEqual(args, [self.remote])
            return self.tree
        if command == 'download':
            if self.volumes and args[-1] != self.remote:
                path = args[-1]
                name = path.split('/')[-1]
                self.assertIn(name, self.volumes)
                self.assertEqual(path, f'{self.remote}/Game/{name}')
                folder = self.destination / self.remote[1:] / 'Game'
                self.assertIn(f'--saveto={folder}', args)
                self.assertIn('--mode=locate', args)
                (folder / name).write_bytes(b'part')
                return self.download_result
            self.assertEqual(args, ['--mode=locate', f'--saveto={self.destination}', self.remote])
            if monitor:
                monitor('[3] ↓ 28.06MB/1.23GB 44.07MB/s in 1s, left 27s ............')
            self.assertEqual(cwd, str(self.destination))
            wrapper = self.destination / self.remote[1:]
            wrapper.mkdir(exist_ok=True)
            (wrapper / 'demo.zip').write_bytes(b'x')
            return self.download_result
        self.fail(f'Unexpected command {command}')

    def download(self, check=lambda: None):
        return download_baidu(self.job, self.destination, check, self.settings)

    def multipart(self, stream):
        self.volumes = ['demo.part01.rar', 'demo.part02.rar', 'demo.part03.rar', 'demo.part04.rar']
        self.tree = '└── Game/\n' + ''.join(f'│   ├── {name}\n' for name in self.volumes)
        self.settings['_stream_parts'] = stream

    def test_fetches_only_requested_verified_parts_and_reuses_remaining_cache(self):
        def stream(paths, fetch):
            self.assertEqual(paths, [f'{self.remote[1:]}/Game/{name}' for name in self.volumes])
            fetch(paths[0])
            self.assertEqual((self.destination / paths[0]).read_bytes(), b'part')
            self.assertFalse((self.destination / paths[1]).exists())
            fetch(paths[2])
            return True

        self.multipart(stream)
        self.assertIs(self.download(), True)
        self.assertIs(self.download(), True)
        self.assertEqual(self.calls.count('download'), 2)
        self.assertEqual(self.calls.count('transfer'), 1)

    def test_rejects_fetch_outside_inventory(self):
        self.multipart(lambda paths, fetch: fetch('../unexpected.rar'))
        with self.assertRaises(ValueError):
            self.download()
        self.assertNotIn('download', self.calls)

    def test_failed_part_aborts_without_whole_directory_retry(self):
        self.multipart(lambda paths, fetch: fetch(paths[0]))
        self.download_result += '以下文件下载失败: \n'
        with self.assertRaisesRegex(ValueError, 'did not complete'):
            self.download()
        self.assertEqual(self.calls.count('download'), 1)

    def test_live_download(self):
        events = []
        self.settings['_download_progress'] = lambda *args: events.append(args)
        self.download()
        self.assertTrue(any(0 < n < 80 and '44.07 MB/s' in text for n, text in events))

    def test_parallel_and_stale(self):
        from gameser_baidu import BaiduProgress
        events = []
        with patch('gameser_baidu.time.monotonic', return_value=10) as now:
            monitor = BaiduProgress(2, lambda *args: events.append(args))
            self.assertFalse(monitor('private message'))
            monitor('[3] ↓ 512MB/1GB 2MB/s in 1s, left 5s')
            now.return_value = 11
            monitor('[4] ↓ 1MB/2MB 512KB/s in 2s, left 2s')
            self.assertEqual(events[-1][0], 40)
            self.assertIn('2.50 MB/s', events[-1][1])
            now.return_value = 18
            monitor(None)
            self.assertIn('0 B/s', events[-1][1])
            self.assertNotIn('private', str(events))

    def test_success_and_retry_reuse_confirmed_transfer(self):
        self.assertIsNone(self.download())
        self.assertEqual(self.cwd, '/original')
        self.assertEqual((self.destination / self.remote[1:] / 'demo.zip').read_bytes(), b'x')
        self.download()
        self.assertEqual(self.calls.count('mkdir'), 1)
        self.assertEqual(self.calls.count('transfer'), 1)
        self.assertEqual(self.calls.count('download'), 1)
        (self.destination / self.remote[1:] / 'demo.zip').write_bytes(b'changed')
        self.download()
        self.assertEqual(self.calls.count('download'), 2)

    def test_ambiguous_transfer_is_never_repeated(self):
        self.transfer_result = '分享链接转存到网盘失败: private-output\n'
        with self.assertRaisesRegex(ValueError, r'^Baidu share transfer could not be confirmed\.$'):
            self.download()
        with self.assertRaisesRegex(ValueError, r'^A prior Baidu share transfer has an unknown outcome'):
            self.download()
        self.assertEqual(self.cwd, '/original')
        self.assertEqual(self.calls.count('transfer'), 1)
        self.assertNotIn('download', self.calls)

    def test_unknown_list_result_never_creates_remote_directory(self):
        self.list_error = '读取失败 private-output\n'
        with self.assertRaisesRegex(ValueError, r'^Could not verify the Baidu cloud task directory\.$'):
            self.download()
        self.assertNotIn('mkdir', self.calls)

    def test_cancellation_restores_working_directory_and_leaves_attempt_ambiguous(self):
        self.transfer_error = InterruptedError('cancelled')
        with self.assertRaises(InterruptedError):
            self.download()
        self.assertEqual(self.cwd, '/original')
        with self.assertRaisesRegex(ValueError, r'^A prior Baidu share transfer has an unknown outcome'):
            self.download()
        self.assertEqual(self.calls.count('transfer'), 1)

    def test_existing_spool_symlink_is_rejected_before_download(self):
        self.download()
        partial = self.destination / self.remote[1:] / 'demo.zip.BaiduPCS-Go-downloading'
        partial.symlink_to('/dev/null')
        with self.assertRaisesRegex(ValueError, r'^Baidu download spool is unsafe\.$'):
            self.download()
        self.assertEqual(self.calls.count('download'), 1)

    def test_zero_exit_download_with_failure_summary_is_rejected(self):
        self.download_result += '以下文件下载失败: \nprivate-output\n'
        with self.assertRaisesRegex(ValueError, r'^Baidu download did not complete\.$'):
            self.download()

    def test_remote_path_traversal_is_rejected_before_download(self):
        self.tree = '└── ../demo.zip\n'
        with self.assertRaisesRegex(ValueError, r'^Could not verify the Baidu cloud file tree\.$'):
            self.download()
        self.assertNotIn('download', self.calls)

    def test_foreign_share_is_rejected_before_process_launch(self):
        self.job['share_url'] = 'https://pan.baidu.com.example/s/1Demo?pwd=a123'
        with self.assertRaises(ValueError):
            self.download()
        self.mock.assert_not_called()
