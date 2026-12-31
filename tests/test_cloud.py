import sys
import tempfile
import unittest
from pathlib import Path

from gameser_cloud import cloud_job, run_cli


class CloudTest(unittest.TestCase):
    def test_local_cli_captures_output_and_redacts_failure(self):
        self.assertEqual(run_cli([sys.executable, '-c', 'print("ok")'], lambda: None).strip(), 'ok')
        with self.assertRaisesRegex(ValueError, '^Cloud client failed'):
            run_cli([sys.executable, '-c', 'import sys; sys.exit("do-not-print")'], lambda: None)

    def test_routes_nested_multivolume_and_refuses_ambiguous_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            group = root / 'shared-folder'
            group.mkdir()
            for name in ('a.part10.rar', *[f'a.part{i}.rar' for i in range(1, 10)], 'readme.txt'):
                (group / name).write_bytes(b'x')
            job = cloud_job({'kind': 'game', 'provider': 'baidu'}, root, 999)
            self.assertEqual(job['local_paths'], [f'shared-folder/a.part{i}.rar' for i in range(1, 11)])
            (root / 'another.zip').write_bytes(b'x')
            with self.assertRaises(ValueError):
                cloud_job({'kind': 'game', 'provider': 'baidu'}, root, 999)

    def test_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'demo.nsp').symlink_to('/dev/null')
            with self.assertRaises(ValueError):
                cloud_job({'kind': 'rom', 'provider': 'quark'}, root, 999)
