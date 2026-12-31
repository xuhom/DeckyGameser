import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from gameser_sources import _Extractor
from gameser_stream_zip import Unsupported, extract_zip


class Volumes:
    def __init__(self, chunks, writer):
        self.chunks = chunks
        self.writer = writer
        self.events = []

    def __call__(self, index):
        self.events.append(('read', index, self.writer.files))
        return io.BytesIO(self.chunks[index])

    def commit(self, index):
        self.events.append(('commit', index, self.writer.files))


class StreamZipTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.writer = _Extractor(self.root, 10_000_000, 100, lambda: None, lambda _: None)

    def archive(self, method=zipfile.ZIP_STORED):
        file = io.BytesIO()
        with zipfile.ZipFile(file, 'w', method) as archive:
            archive.writestr('game.exe', b'first')
            boundary = file.tell()
            archive.writestr('游戏/data', b'x' * 2_000_000)
            last = file.tell()
            archive.writestr('folder/', b'')
            archive.comment = b'fixture'
        return file.getvalue(), boundary, last

    def test_commit_only_after_member_crc_and_write(self):
        content, boundary, last = self.archive(zipfile.ZIP_DEFLATED)
        cuts = [0, boundary, boundary + 3, last - 5, last, len(content)]
        provider = Volumes([content[a:b] for a, b in zip(cuts, cuts[1:])], self.writer)
        extract_zip(provider, len(provider.chunks), self.writer)
        self.assertIn(('commit', 0, 1), provider.events)
        self.assertLess(provider.events.index(('commit', 0, 1)), provider.events.index(('read', 1, 1)))
        self.assertNotIn(('commit', 1, 1), provider.events)
        self.assertNotIn(('commit', 2, 1), provider.events)
        self.assertIn(('commit', 3, 2), provider.events)
        self.assertEqual((self.root / '游戏/data').read_bytes(), b'x' * 2_000_000)

    def test_corrupt_member_not_retired(self):
        content, boundary, _ = self.archive()
        provider = Volumes([content[:boundary].replace(b'first', b'error'), content[boundary:]], self.writer)
        with self.assertRaises(ValueError):
            extract_zip(provider, 2, self.writer)
        self.assertEqual(provider.events, [('read', 0, 0)])

    def test_reject_mismatched_central_name(self):
        content, _, _ = self.archive()
        n = content.rfind(b'game.exe')
        provider = Volumes([content[:n] + b'evil.exe' + content[n + 8:]], self.writer)
        with self.assertRaises(ValueError):
            extract_zip(provider, 1, self.writer)

    def test_unsupported_before_reading_data(self):
        content, _, _ = self.archive()
        provider = Volumes([content[:6] + b'\x08\x00' + content[8:]], self.writer)
        with self.assertRaises(Unsupported):
            extract_zip(provider, 1, self.writer)
        self.assertEqual(self.writer.files, 0)

    def test_zip64_and_executable_attribute(self):
        file = io.BytesIO()
        item = zipfile.ZipInfo('game/run')
        item.external_attr = 0o100755 << 16
        with patch.object(zipfile, 'ZIP64_LIMIT', 4), zipfile.ZipFile(file, 'w') as archive:
            archive.writestr(item, b'large-enough')
        raw = file.getvalue()
        self.assertIn(b'PK\x06\x06', raw)
        vols = Volumes([raw[i:i + 7] for i in range(0, len(raw), 7)], self.writer)
        extract_zip(vols, len(vols.chunks), self.writer)
        self.assertEqual((self.root / 'game/run').stat().st_mode & 0o777, 0o755)
        self.assertEqual(vols.events[-1], ('commit', len(vols.chunks) - 1, 1))

    def test_reject_path_traversal(self):
        content, _, _ = self.archive()
        provider = Volumes([content.replace(b'game.exe', b'../a.exe')], self.writer)
        with self.assertRaises(ValueError):
            extract_zip(provider, 1, self.writer)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_reject_link_metadata(self):
        file = io.BytesIO()
        item = zipfile.ZipInfo('game/link')
        item.external_attr = 0o120777 << 16
        with zipfile.ZipFile(file, 'w') as archive:
            archive.writestr(item, b'../elsewhere')
        provider = Volumes([file.getvalue()], self.writer)
        with self.assertRaises(ValueError):
            extract_zip(provider, 1, self.writer)
        self.assertFalse((self.root / 'game/link').is_symlink())
        self.assertNotIn(('commit', 0, 1), provider.events)

    def test_unfinished_or_trailing_data_never_committed(self):
        content, _, _ = self.archive()
        for data in (content[:-1], content + b'x'):
            with self.subTest(size=len(data)), tempfile.TemporaryDirectory() as tmp:
                writer = _Extractor(Path(tmp), 10_000_000, 100, lambda: None, lambda _: None)
                provider = Volumes([data], writer)
                with self.assertRaises(ValueError):
                    extract_zip(provider, 1, writer)
                self.assertEqual(provider.events, [('read', 0, 0)])
