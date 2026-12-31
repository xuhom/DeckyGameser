import io
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from gameser_sources import download_and_extract


class RollingTest(unittest.TestCase):
    def exercise(self, suffix, chunks, expected):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp).resolve() / 'cache'
            spool = cache / 'provider-files'
            cache.mkdir(mode=0o700)
            spool.mkdir(mode=0o700)
            game = cache.parent / 'game'
            game.mkdir()
            paths = [f'game.{suffix}.{i+1:03}' for i in range(len(chunks))]
            order = []
            def fetch(name):
                i = paths.index(name)
                order.append(i)
                self.assertEqual([j for j,p in enumerate(paths) if (spool/p).exists()], expected[i])
                self.assertFalse(list(cache.glob('*.part')))
                (spool/name).write_bytes(chunks[i])
            download_and_extract({'local_paths': paths[::-1]}, game, lambda *_: None, lambda: None,
                                 dict(download_dir=str(cache), local_root=str(spool), _fetch_part=fetch))
            self.assertEqual(order, list(range(len(paths))))
            self.assertEqual(list(spool.iterdir()), [])
            self.assertEqual((game/'Game.exe').read_bytes(), b'MZ'*512)

    def test_zip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as z:
            z.writestr('a', b'x')
            start = buf.tell()
            z.writestr('Game.exe', b'MZ'*512)
            end = buf.tell()
        data = buf.getvalue()
        self.exercise('zip', [data[:start], data[start:start+100], data[start+100:end], data[end:]],
                      [[], [], [1], []])

    def test_tar(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w') as tar:
            info = tarfile.TarInfo('Game.exe')
            info.size = 1024
            tar.addfile(info, io.BytesIO(b'MZ'*512))
        data = buf.getvalue()
        self.exercise('tar', [data[:1024], data[1024:1536], data[1536:]], [[], [0], []])
