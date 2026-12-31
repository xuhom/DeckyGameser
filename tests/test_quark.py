import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'py_modules'))
from gameser_quark import download_quark


def result(action, **data):
    return json.dumps({'type': 'result', 'action': action, 'code': 0, 'data': data})


class QuarkTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(self.sandbox.cleanup)
        self.dest = Path(self.sandbox.name).resolve() / 'provider-files'
        self.job = {'id': 'abc', 'kind': 'rom', 'share_url': 'https://pan.quark.cn/s/test', 'access_code': 'ABCD'}
        self.settings = {'quark_cli_path': '/usr/local/bin/quarkclouddrive', '_cloud_env': {'HOME': '/home/deck'}}
        self.commands = []
        self.unsafe_name = 'game.nsp'
        self.interrupt_save = False
        self.foreign_artifact = False
        self.short_download = False

    def cli(self, argv, check, **kwargs):
        self.assertEqual(argv[0], self.settings['quark_cli_path'])
        self.assertEqual(kwargs['env'], self.settings['_cloud_env'])
        self.commands.append(argv)
        action = argv[1]
        if action == 'create-folder':
            self.assertTrue(argv[-1].startswith('/DeckyGameser-'))
            return result(action, fid='staging')
        if action == 'saveas':
            self.assertIn('--passcode=ABCD', argv)
            self.assertEqual(argv[argv.index('--to-pdir-fid') + 1], 'staging')
            if self.interrupt_save:
                raise ValueError('Cloud client timed out.')
            return result(action, status=2, save_as={'to_pdir_fid': 'staging'})
        if action == 'browse':
            folder = argv[argv.index('--parent-fid') + 1]
            task = Path(argv[argv.index('--task-dir') + 1])
            self.assertIn('--all', argv)
            artifact = task / 'browse' / 'browse-fixture.jsonl'
            artifact.parent.mkdir(exist_ok=True)
            if folder == 'staging':
                row = {'fid': 'nested', 'file_type': '0', 'filename': 'Subfolder', 'parent_fid': folder}
            else:
                self.assertEqual(folder, 'nested')
                row = {'fid': 'gamefile', 'file_type': '1', 'filename': self.unsafe_name, 'size': 4, 'parent_fid': folder}
            artifact.write_text(json.dumps(row) + '\n')
            return result(action, parent_fid=folder, file_path='/etc/passwd' if self.foreign_artifact else str(artifact), count=1, hasMore=False)
        if action == 'download':
            self.assertEqual(argv[argv.index('--fid') + 1], 'gamefile')
            out = Path(argv[argv.index('--output-dir') + 1]) / 'game.nsp'
            out.write_bytes(b'NO' if self.short_download else b'GAME')
            return result(action, fileName=out.name, filePath=str(out))
        self.fail(f'Unexpected command {action}')

    def run_adapter(self):
        with patch('gameser_quark.run_cli', side_effect=self.cli):
            return download_quark(self.job, self.dest, lambda: None, self.settings)

    def actions(self):
        return [args[1] for args in self.commands]

    def test_download_preserves_tree_and_resume_does_not_retransfer(self):
        self.run_adapter()
        self.assertEqual((self.dest / 'Subfolder' / 'game.nsp').read_bytes(), b'GAME')
        self.run_adapter()
        self.assertEqual(self.actions(), ['create-folder', 'saveas', 'browse', 'browse', 'download', 'browse', 'browse'])

    def test_ambiguous_save_is_not_replayed(self):
        self.interrupt_save = True
        with self.assertRaisesRegex(ValueError, 'timed out'):
            self.run_adapter()
        self.interrupt_save = False
        with self.assertRaisesRegex(ValueError, 'not confirmed'):
            self.run_adapter()
        self.assertEqual(self.actions(), ['create-folder', 'saveas'])

    def test_malformed_transfer_state_does_not_trigger_cloud_writes(self):
        (self.dest.parent / '.quark-transfer.json').write_text('null')
        with self.assertRaisesRegex(ValueError, 'transfer state'):
            self.run_adapter()
        self.assertEqual(self.actions(), [])

    def test_catalog_path_outside_spool_is_rejected(self):
        self.foreign_artifact = True
        with self.assertRaisesRegex(ValueError, 'listing'):
            self.run_adapter()
        self.assertNotIn('download', self.actions())

    def test_unsafe_remote_filename_never_reaches_downloader(self):
        self.unsafe_name = '../escape.nsp'
        with self.assertRaisesRegex(ValueError, 'filename'):
            self.run_adapter()
        self.assertNotIn('download', self.actions())

    def test_short_success_cannot_be_published(self):
        self.short_download = True
        with self.assertRaisesRegex(ValueError, 'size'):
            self.run_adapter()
        self.assertFalse((self.dest / 'Subfolder' / 'game.nsp').exists())


if __name__ == '__main__':
    unittest.main()
