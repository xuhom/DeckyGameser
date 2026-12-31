import errno
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gameser_rom import download_rom


class RomTest(unittest.TestCase):
    def test_different_filesystems_copy_rom_without_consuming_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / 'library'
            stage.mkdir()
            cache = root / 'scratch'
            content = b'fixture ROM'

            def transfer(source, output, meta, state, size, budget, check, report):
                output.write_bytes(content)
                return len(content)

            with patch('gameser_rom._download_direct', side_effect=transfer), \
                    patch.object(Path, 'hardlink_to', side_effect=OSError(errno.EXDEV, 'different volume')):
                download_rom({'url': 'https://example.test/game.nsp'}, stage, lambda *_: None,
                             lambda: None, {'download_dir': str(cache)})

            self.assertEqual((stage / 'game.nsp').read_bytes(), content)
            self.assertTrue(any(path.read_bytes() == content for path in cache.iterdir()))
