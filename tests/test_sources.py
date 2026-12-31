import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from py_modules import gameser_sources as sources


def zip_data(name='game/run.sh', data=b'hello'):
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, data)
    return output.getvalue()


class Interrupted(Exception):
    pass


class Response(io.BytesIO):
    def __init__(self, data, status=200, **headers):
        super().__init__(data)
        self.status = status
        self.headers = {key.replace('_', '-'): value for key, value in headers.items()}

    def getheader(self, key, default=None):
        return self.headers.get(key, default)


class TestSources(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.stage = self.root / 'staging'
        self.stage.mkdir()
        self.mount = self.root / 'mount'
        self.mount.mkdir()
        self.settings = {'local_root': str(self.mount)}
        self.progress = []

    def execute(self, job, check=lambda: None):
        sources.download_and_extract(job, self.stage,
                                     lambda *args: self.progress.append(args),
                                     check, self.settings)

    def mounted(self, path, volumes=None, **job):
        self.execute(dict(local_paths=[f'{path}/{name}' for name in volumes] if volumes else [path], **job))

    def test_explicit_ordered_raw_split_zip(self):
        data = zip_data()
        directory = self.mount / 'quark' / 'titles'
        directory.mkdir(parents=True)
        (directory / 'x.zip.001').write_bytes(data[:51])
        (directory / 'x.zip.002').write_bytes(data[51:])
        self.mounted('quark/titles', volumes=['x.zip.002', 'x.zip.001'])
        self.assertEqual((self.stage / 'game/run.sh').read_bytes(), b'hello')
        self.assertEqual(self.progress[-1][0], 100)
        self.assertEqual(list(self.root.glob('.*download*')), [])

    def test_missing_volume_rejected(self):
        with self.assertRaisesRegex(ValueError, 'consecutive'):
            sources._parts_for_job({'local_paths': ['x.zip.003', 'x.zip.001']})

    def test_archive_groups_sort_interleaved_names(self):
        groups = sources.group_archive_names(['old.r01', 'new.part02.rar', 'split.002',
                                              'old.rar', 'new.part01.exe', 'split.001',
                                              'old.r00', 'README.txt', 'orphan.r00',
                                              'bad.part1.rar', 'bad.part3.rar'])
        self.assertEqual(groups, [['new.part01.exe', 'new.part02.rar'],
                                  ['old.rar', 'old.r00', 'old.r01'],
                                  ['split.001', 'split.002']])

    def test_rar_volume_families(self):
        for names in (['Game.part01.rar', 'Game.part02.rar'], ['Game.rar', 'Game.r00', 'Game.r01']):
            with self.subTest(names=names):
                parts, kind = sources._parts_for_job(dict(local_paths=list(reversed(names))))
                self.assertEqual(([name for name, _ in parts], kind), (names, '.rar'))
        for names in (['Game.part02.rar'], ['Game.part01.rar', 'Game.part03.rar'], ['Game.rar', 'Other.r00']):
            with self.subTest(names=names), self.assertRaises(ValueError):
                sources._parts_for_job(dict(local_paths=names))

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_real_rar_volumes_with_encrypted_headers(self):
        (self.root / 'game').mkdir()
        data = os.urandom(32_000)
        (self.root / 'game' / 'run.exe').write_bytes(data)
        (self.root / 'game' / '说明.txt').write_text('fixture')
        subprocess.run(['rar', 'a', '-cfg-', '-idq', '-hpfixture', '-m0', '-v5k',
                        str(self.mount / 'pack.rar'), 'game'], cwd=self.root, check=True)
        names = sorted(path.name for path in self.mount.glob('pack.part*.rar'))
        self.assertGreater(len(names), 2)
        with self.assertRaises(ValueError):
            self.mounted('pack.part1.rar', password='fixture')
        (self.mount / 'titles').mkdir()
        for name in names:
            (self.mount / name).rename(self.mount / 'titles' / name)
        self.mounted('titles', password='fixture', volumes=names)
        self.assertEqual((self.stage / 'game' / 'run.exe').read_bytes(), data)
        self.assertEqual((self.stage / 'game' / '说明.txt').read_text(), 'fixture')

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_real_rar_extracts_complete_prefix_before_fourth_direct_transfer(self):
        (self.root / 'first.txt').write_bytes(b'complete member')
        payload = os.urandom(48_000)
        (self.root / 'payload.bin').write_bytes(payload)
        subprocess.run(['rar', 'a', '-cfg-', '-idq', '-m0', '-v5k',
                        str(self.mount / 'pack.rar'), 'first.txt', 'payload.bin'],
                       cwd=self.root, check=True)
        names = sources.group_archive_names(path.name for path in self.mount.iterdir())[0]
        seen = []

        def fetch(url, _headers):
            name = url.rsplit('/', 1)[-1]
            seen.append(name)
            if len(seen) == 4:
                self.assertEqual((self.stage / 'first.txt').read_bytes(), b'complete member')
                self.assertFalse((self.stage / 'payload.bin').exists())
            data = (self.mount / name).read_bytes()
            return Response(data, Content_Length=str(len(data)))

        with patch.object(sources, '_open_https', side_effect=fetch):
            self.execute({'provider': 'direct', 'volumes': [
                {'name': name, 'url': f'https://example.org/{name}'} for name in reversed(names)]})
        self.assertEqual(seen, names)
        self.assertEqual((self.stage / 'payload.bin').read_bytes(), payload)
        # A valid early member is not authority to accept a damaged later volume.
        failed_stage = self.root / 'failed-stage'
        failed_stage.mkdir()
        last = self.mount / names[-1]
        last.write_bytes(last.read_bytes()[:10])
        with self.assertRaises(ValueError):
            sources.stage_local_archive(self.mount, names, failed_stage, lambda *_: None, lambda: None, {})

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_rar_sfx_data_is_decoded_without_executing_stub(self):
        (self.root / 'payload.txt').write_bytes(b'RAR fixture')
        raw = self.root / 'pack.rar'
        subprocess.run(['rar', 'a', '-cfg-', '-idq', str(raw), 'payload.txt'], cwd=self.root, check=True)
        plain = self.mount / 'not-an-archive.exe'
        plain.write_bytes(b'MZ' + bytes(1024))
        self.assertFalse(sources.is_rar_sfx(self.mount, plain.name))
        with self.assertRaisesRegex(ValueError, 'RAR SFX'):
            self.mounted(plain.name)
        sfx = self.mount / 'pack.exe'
        sfx.write_bytes(b'MZ' + bytes(1024) + raw.read_bytes())
        self.assertTrue(sources.is_rar_sfx(self.mount, sfx.name))
        self.mounted(sfx.name)
        self.assertEqual((self.stage / 'payload.txt').read_bytes(), b'RAR fixture')

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_old_names_and_numeric_part_sfx_with_real_rar_payloads(self):
        payload = os.urandom(24_000)
        (self.root / 'payload.bin').write_bytes(payload)
        subprocess.run(['rar', 'a', '-cfg-', '-idq', '-m0', '-v5k', 'original.rar', 'payload.bin'],
                       cwd=self.root, check=True)
        originals = sorted(self.root.glob('original.part*.rar'))
        self.assertGreater(len(originals), 3)
        for family in ('legacy', 'legacy-sfx', 'part-sfx'):
            with self.subTest(family=family):
                directory = self.mount / family
                directory.mkdir()
                stage = self.root / f'stage-{family}'
                stage.mkdir()
                paths = []
                for i, original in enumerate(originals, 1):
                    if family == 'part-sfx':
                        name = f'pack.part{i:02}.' + ('exe' if i == 1 else 'rar')
                    else:
                        name = f'pack.r{i - 2:02}' if i > 1 else ('pack.exe' if family == 'legacy-sfx' else 'pack.rar')
                    stub = b'MZ' + bytes(1024) if name.endswith('.exe') else b''
                    (directory / name).write_bytes(stub + original.read_bytes())
                    paths.append(f'{family}/{name}')
                sources.stage_local_archive(self.mount, paths[::-1], stage, lambda *_: None, lambda: None, {})
                self.assertEqual((stage / 'payload.bin').read_bytes(), payload)

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_numbered_raw_rar_requires_all_bytes_before_unrar(self):
        payload = os.urandom(20_000)
        (self.root / 'payload.bin').write_bytes(payload)
        raw = self.root / 'pack.rar'
        subprocess.run(['rar', 'a', '-cfg-', '-idq', '-m0', str(raw), 'payload.bin'], cwd=self.root, check=True)
        data = raw.read_bytes()
        names = [f'pack.rar.{i:03}' for i in range(1, 5)]
        for name, start, end in zip(names, (0, 3, 2000, 10000), (3, 2000, 10000, len(data))):
            (self.mount / name).write_bytes(data[start:end])
        self.execute({'local_paths': list(reversed(names))})
        self.assertEqual((self.stage / 'payload.bin').read_bytes(), payload)

    @unittest.skipUnless(shutil.which('rar') and shutil.which('unrar'), 'requires RAR and UnRAR CLI tools')
    def test_real_rar_refuses_links_and_enforces_expansion_limit(self):
        (self.root / 'run.sh').write_bytes(b'example')
        (self.root / 'outside-link').symlink_to('run.sh')
        for name, inputs, error in (('links.rar', ['run.sh', 'outside-link'], 'regular files'),
                                    ('large.rar', ['run.sh'], 'byte limit')):
            with self.subTest(name=name):
                subprocess.run(['rar', 'a', '-cfg-', '-idq', '-ol', str(self.mount / name), *inputs],
                               cwd=self.root, check=True)
                self.settings['max_extract_bytes'] = 1024 if name == 'links.rar' else 3
                with self.assertRaisesRegex(ValueError, error):
                    self.mounted(name)
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_mount_escape_and_symlink_rejected(self):
        (self.root / 'outside.zip').write_bytes(zip_data())
        (self.mount / 'link.zip').symlink_to(self.root / 'outside.zip')
        for name in ('../outside.zip', 'link.zip'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.mounted(name)

    def test_traversal_and_special_zip_members_rejected(self):
        for name in ('../escape', 'C:/escape', 'dir\\escape', '/escape'):
            with self.subTest(name=name):
                (self.mount / 'x.zip').write_bytes(zip_data(name))
                with self.assertRaises(ValueError):
                    self.mounted('x.zip')
                self.assertEqual(list(self.stage.iterdir()), [])

    def test_tar_hardlink_rejected(self):
        with tarfile.open(self.mount / 'x.tar', 'w') as archive:
            info = tarfile.TarInfo('link')
            info.type = tarfile.LNKTYPE
            info.linkname = '../escape'
            archive.addfile(info)
        with self.assertRaisesRegex(ValueError, 'regular files'):
            self.mounted('x.tar')

    def test_tar_missing_terminal_header_is_rejected(self):
        contents = io.BytesIO()
        with tarfile.open(fileobj=contents, mode='w') as archive:
            member = tarfile.TarInfo('run.sh')
            member.size = 1
            archive.addfile(member, io.BytesIO(b'x'))
        (self.mount / 'x.tar').write_bytes(contents.getvalue()[:1024])
        with self.assertRaisesRegex(ValueError, 'TAR header'):
            self.mounted('x.tar')

    def test_tar_gz_begins_extraction_after_three_completed_volumes(self):
        tar = io.BytesIO()
        body = os.urandom(40_000)
        with tarfile.open(fileobj=tar, mode='w:gz') as archive:
            member = tarfile.TarInfo('./game/run.sh')
            member.mode = 0o6755
            member.size = len(body)
            archive.addfile(member, io.BytesIO(body))
        data = tar.getvalue()
        directory = self.mount / 'titles'
        directory.mkdir()
        names = [f'x.tar.gz.{i:03}' for i in range(1, 5)]
        for name, start, end in zip(names, (0, 6000, 12000, 24000), (6000, 12000, 24000, len(data))):
            (directory / name).write_bytes(data[start:end])
        real_copy = sources._download_local
        seen = []

        def copy(root, source, *args):
            seen.append(source[-1])
            if len(seen) == 4:
                self.assertTrue((self.stage / 'game/run.sh').exists())
            return real_copy(root, source, *args)

        with patch.object(sources, '_download_local', side_effect=copy):
            self.mounted('titles', volumes=list(reversed(names)))
        self.assertEqual(seen, names)
        self.assertEqual((self.stage / 'game/run.sh').read_bytes(), body)
        self.assertEqual((self.stage / 'game/run.sh').stat().st_mode & 0o7777, 0o755)

    def test_zip_path_collision(self):
        with zipfile.ZipFile(self.mount / 'x.zip', 'w') as archive:
            archive.writestr('Title/one', b'1')
            archive.writestr('title/two', b'2')
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            self.mounted('x.zip')

    def test_zip_lzma_not_accepted(self):
        with zipfile.ZipFile(self.mount / 'x.zip', 'w', compression=zipfile.ZIP_LZMA) as archive:
            archive.writestr('file', b'1')
        with self.assertRaisesRegex(ValueError, 'compression'):
            self.mounted('x.zip')

    def test_expanded_byte_limit(self):
        (self.mount / 'x.zip').write_bytes(zip_data(data=b'x' * 100))
        self.settings['max_extract_bytes'] = 50
        with self.assertRaisesRegex(ValueError, 'limit'):
            self.mounted('x.zip')
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_resume_direct_with_strong_validator(self):
        self.settings['download_dir'] = str(self.root / 'cache')
        data = zip_data(data=os.urandom(2 * 1024 * 1024))
        job = {'provider': 'direct', 'url': 'https://example.org/x.zip'}
        count = 0

        def check():
            if self.progress and self.progress[-1][0] > 0:
                raise Interrupted

        def fetch(url, headers):
            nonlocal count
            count += 1
            if count == 1:
                return Response(data, Content_Length=str(len(data)), ETag='"sample"')
            prefix = int(headers['Range'].removeprefix('bytes=').rstrip('-'))
            self.assertGreater(prefix, 0)
            self.assertEqual(headers['If-Range'], '"sample"')
            return Response(data[prefix:], status=206, ETag='"sample"',
                            Content_Length=str(len(data) - prefix),
                            Content_Range=f'bytes {prefix}-{len(data)-1}/{len(data)}')

        with patch.object(sources, '_open_https', side_effect=fetch):
            with self.assertRaises(Interrupted):
                self.execute(job, check)
            self.execute(job)
        self.assertEqual(count, 2)
        self.assertEqual((self.stage / 'game/run.sh').stat().st_size, 2 * 1024 * 1024)

    def test_invalid_partial_response_is_not_joined(self):
        self.settings['download_dir'] = str(self.root / 'cache')
        first = zip_data(data=os.urandom(2 * 1024 * 1024))
        replacement = zip_data(data=b'replacement')
        job = dict(provider='direct', url='https://example.org/x.zip')
        calls = []

        @contextmanager
        def fetch(_url, headers):
            calls.append(headers)
            if len(calls) == 1:
                yield Response(first, Content_Length=str(len(first)), ETag='"before"')
            elif 'Range' in headers:
                offset = int(headers['Range'].removeprefix('bytes=').rstrip('-'))
                yield Response(first[offset:], status=206, ETag='W/"after"',
                               Content_Length=str(len(first) - offset),
                               Content_Range=f'bytes {offset}-{len(first)-1}/{len(first)}')
            else:
                yield Response(replacement, Content_Length=str(len(replacement)))

        def check():
            if self.progress and self.progress[-1][0] > 0:
                raise Interrupted

        with patch.object(sources, '_open_https', side_effect=fetch):
            with self.assertRaises(Interrupted):
                self.execute(job, check)
            self.execute(job)
        self.assertEqual(len(calls), 3)
        self.assertEqual((self.stage / 'game/run.sh').read_bytes(), b'replacement')

    def test_nonpublic_direct_addresses_rejected(self):
        for url in ('http://example.org/a.zip', 'https://127.0.0.1/a.zip',
                    'https://user:pass@example.org/a.zip', 'https://[::1]/a.zip'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.execute({'provider': 'direct', 'url': url})


if __name__ == '__main__':
    unittest.main()
