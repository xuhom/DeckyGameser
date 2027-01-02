"""Bounded worker I/O for explicitly authorized archives.

The caller owns a private, empty staging directory and optional per-job cache.
No provider login, cookie, share-page scraping, or discovery. RAR uses UnRAR
as a decoder; only the Python writer can create extracted files.
"""

import bisect
import contextlib
import gzip
import hashlib
import http.client
import io
import ipaddress
import json
import os
import re
import selectors
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

_CHUNK = 1024 * 1024
_GIB = 1024 ** 3
_MAX_VOLUMES = 128
_MAX_ZIP_DIRECTORY = 16 * _CHUNK
_SUFFIXES = ('.tar.gz', '.tgz', '.tar', '.zip', '.rar')
_RAR_PART = re.compile(r'(.+)\.part([0-9]{1,6})\.(rar|exe)', re.I)
_RAR_OLD = re.compile(r'(.+)\.([rs])([0-9]{2})', re.I)
_NUMBERED = re.compile(r'(.+)\.([0-9]{3,6})')
_RAR_SIGNATURE = re.compile(br'Rar!\x1a\x07(?:\x00|\x01\x00)')
_MAX_SFX_STUB = _CHUNK
_STRONG_ETAG = re.compile(r'"[!\x23-\x7e\x80-\xff]{0,1024}"')


def _path_parts(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError('Invalid relative path')
    parts = value.split('/')
    if len(parts) > 64 or any(
        not part or part in {'.', '..'} or any(c in part for c in '\\:')
        or any(ord(c) < 32 or ord(c) == 127 for c in part)
        or len(part.encode('utf-8', errors='surrogateescape')) > 255
        for part in parts
    ):
        raise ValueError('Unsafe relative path')
    return parts


def _filename(value):
    if len(_path_parts(value)) != 1:
        raise ValueError('Volume names must be filenames')
    return value


def _archive_name(name):
    """Return (family identity, one-based ordinal, archive kind)."""
    if match := _RAR_PART.fullmatch(name):
        stem, number, suffix = match.groups()
        ordinal = int(number)
        if suffix.lower() == 'exe' and ordinal != 1:
            return None
        return ('rar-part', stem.casefold()), ordinal, '.rar'
    if match := _RAR_OLD.fullmatch(name):
        stem, letter, number = match.groups()
        return ('rar-old', stem.casefold()), 2 + 100 * (letter.lower() == 's') + int(number), '.rar'
    if match := _NUMBERED.fullmatch(name):
        stem, number = match.groups()
        kind = next((s for s in _SUFFIXES if s != '.rar' and stem.lower().endswith(s)), 'raw')
        return ('raw', stem.casefold()), int(number), kind
    if name.lower().endswith(('.rar', '.exe')):
        return ('rar-old', name[:-4].casefold()), 1, '.rar'
    if kind := next((s for s in _SUFFIXES if name.lower().endswith(s)), None):
        return ('single', name.casefold()), 1, kind
    return None


def _group_parts(parts, *, strict=False):
    families = {}
    invalid = False
    for name, source in parts:
        entry = _archive_name(name)
        if entry is None:
            invalid = True
            continue
        family, ordinal, kind = entry
        families.setdefault(family, []).append((ordinal, name, source, kind))
    if strict and (invalid or len(families) != 1):
        raise ValueError('Unsupported archive or mixed archive volume families')
    groups = []
    for _, entries in sorted(families.items()):
        if len(entries) > _MAX_VOLUMES:
            if strict:
                raise ValueError('Too many archive volumes')
            continue
        entries.sort(key=lambda entry: entry[0])
        if any(entry[0] != ordinal for ordinal, entry in enumerate(entries, 1)):
            if strict:
                raise ValueError('Archive volumes must be consecutive and start with the first volume')
            continue
        groups.append(([(name, source) for _, name, source, _ in entries], entries[0][3]))
    return groups


def group_archive_names(names):
    """Group basenames into consecutive candidate sets; validate bytes separately."""
    groups = [[name for name, _ in parts]
              for parts, _ in _group_parts((_filename(name), None) for name in names)]
    return sorted(groups, key=lambda group: group[0].casefold())


def _rar_names(names):
    """Generate decoder-safe names; never run a self-extracting executable."""
    first = names[0]
    if match := _RAR_PART.fullmatch(first):
        width = len(match[2])
        suffixes = [f'.part{i:0{width}d}.rar' for i in range(1, len(names) + 1)]
    else:
        suffixes = ['.rar'] + [f'.{chr(ord("r") + i // 100)}{i % 100:02d}'
                               for i in range(len(names) - 1)]
    return ['archive' + suffix for suffix in suffixes]


def _parts_for_job(job):
    if 'local_paths' in job:
        paths = job['local_paths']
        if not isinstance(paths, list) or not 0 < len(paths) <= _MAX_VOLUMES:
            raise ValueError('Invalid local archive volume list')
        sources = [_path_parts(path) for path in paths]
        if any(source[:-1] != sources[0][:-1] for source in sources):
            raise ValueError('Local archive volumes must share a directory')
        parts = [(source[-1], source) for source in sources]
    elif job.get('provider') == 'direct':
        volumes = job.get('volumes')
        if volumes is not None and not isinstance(volumes, list):
            raise ValueError('Volumes must be a list')
        if volumes and len(volumes) > _MAX_VOLUMES:
            raise ValueError('Too many archive volumes')
        if volumes:
            if any(not isinstance(item, dict) for item in volumes):
                raise ValueError('Direct volumes require both name and URL')
            parts = [(_filename(item.get('name')), item.get('url')) for item in volumes]
        else:
            url = job.get('url')
            parsed = _direct_url(url)
            parts = [(_filename(unquote(parsed.path.rsplit('/', 1)[-1])), url)]
        for _, url in parts:
            _direct_url(url)
    else:
        raise ValueError('Unsupported source provider')
    return _group_parts(parts, strict=True)[0]


def _direct_url(value):
    if not isinstance(value, str) or len(value) > 16384 or any(
        ord(c) < 33 or ord(c) == 127 or c == '\\' for c in value
    ):
        raise ValueError('Invalid direct URL')
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment or parsed.port not in {None, 443}):
        raise ValueError('Direct sources require public HTTPS on port 443 without credentials')
    # IPv6 scope IDs and percent-encoded host names aren't accepted.
    if '%' in parsed.hostname:
        raise ValueError('Invalid direct host')
    return parsed


def _public_address(addr):
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


@contextlib.contextmanager
def _open_https(url, headers):
    # Pin each connection to the validated resolution, while TLS still checks
    # the requested host. Never use ambient proxy settings or auth headers.
    for _ in range(6):
        parsed = _direct_url(url)
        host = parsed.hostname.encode('idna').decode('ascii')
        try:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            raise ValueError('Unable to resolve direct host') from None
        if not addresses or any(not _public_address(item[4][0]) for item in addresses):
            raise ValueError('Direct host does not resolve exclusively to public addresses')

        def connect(_address, timeout, source_address):
            for family, socktype, proto, _, sockaddr in addresses:
                sock = socket.socket(family, socktype, proto)
                try:
                    sock.settimeout(timeout)
                    if source_address:
                        sock.bind(source_address)
                    sock.connect(sockaddr)
                    return sock
                except OSError:
                    sock.close()
            raise OSError('Unable to connect to direct host')

        conn = http.client.HTTPSConnection(host, timeout=20)
        conn._create_connection = connect
        try:
            path = quote(parsed.path or '/', safe="/%:@!$&'()*+,;=-._~")
            if parsed.query:
                path += '?' + quote(parsed.query, safe="/%?:@!$&'()*+,;=-._~")
            conn.request('GET', path, headers={**headers, 'Accept-Encoding': 'identity'})
            with conn.getresponse() as response:
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader('Location')
                    if not location:
                        raise ValueError('Direct redirect has no destination')
                    url = urljoin(url, location)
                    continue
                response.source_url = url
                yield response
                return
        except (OSError, http.client.HTTPException):
            raise ValueError('Direct HTTPS transfer failed') from None
        finally:
            conn.close()
    raise ValueError('Too many direct source redirects')


@contextlib.contextmanager
def _local_file(root, parts):
    # Traverse below an explicitly configured root by descriptor, never by
    # following symlink components from untrusted job data.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(root, flags)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            document = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        finally:
            os.close(fd)
    except OSError:
        raise ValueError('Local source is missing, inaccessible, or a symbolic link') from None
    with os.fdopen(document, 'rb') as source:
        before = _local_stamp(source)
        yield source, before
        if _local_stamp(source) != before:
            raise ValueError('Local source changed during transfer')


def _local_stamp(source):
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Local source must be a regular file')
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _sfx_offset(stream):
    prefix = stream.read(_MAX_SFX_STUB + 8)
    if prefix[:2] != b'MZ':
        return None
    if match := _RAR_SIGNATURE.search(prefix, 2):
        if match.start() <= _MAX_SFX_STUB:
            return match.start()
    return None


def is_rar_sfx(root, path):
    """Probe an authorized local .exe for a bounded embedded RAR signature."""
    parts = _path_parts(path)
    if not Path(root).is_absolute() or not parts[-1].lower().endswith('.exe'):
        return False
    with _local_file(root, parts) as (source, _):
        return _sfx_offset(source) is not None


def _digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _cache_file(directory, index, identity):
    key = f'{index:03d}-{_digest(identity)}'
    output = directory / (key + '.part')
    meta = directory / (key + '.json')
    for entry in (output, meta):
        if entry.is_symlink() or (entry.exists() and not entry.is_file()):
            raise ValueError('Invalid job download cache')
    try:
        with meta.open(encoding='utf-8') as stream:
            state = json.loads(stream.read(8192))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    size = output.stat().st_size if output.exists() else 0
    return output, meta, state, size


def _set_state(path, state):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False, encoding='utf-8') as stream:
        pending = Path(stream.name)
        try:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def _expected_length(value):
    if value is None:
        return None
    if not re.fullmatch(r'[0-9]{1,18}', value):
        raise ValueError('Invalid direct Content-Length')
    return int(value)


def _transfer(source, output, offset, total, budget, check, report):
    if offset > budget or (total is not None and (total > budget or offset > total)):
        raise ValueError('Download exceeds the byte limit')
    with output.open('r+b' if offset else 'wb') as dest:
        dest.seek(offset)
        try:
            while True:
                check()
                data = source.read(min(_CHUNK, budget - offset + 1))
                if not data:
                    break
                offset += len(data)
                if offset > budget or (total is not None and offset > total):
                    raise ValueError('Download exceeds declared length or byte limit')
                dest.write(data)
                report(offset, total)
        finally:
            dest.flush()
            os.fsync(dest.fileno())
    if not offset or (total is not None and offset != total):
        raise ValueError('Incomplete or empty archive volume')
    return offset


def _download_direct(source, output, meta, state, size, budget, check, report):
    if state.get('complete') is True and state.get('total') == size and 0 < size <= budget:
        report(size, size)
        return size
    etag = state.get('etag')
    expected = state.get('total')
    can_resume = (isinstance(etag, str) and _STRONG_ETAG.fullmatch(etag) and type(expected) is int
                  and 0 < size < expected <= budget and state.get('endpoint'))
    for resume in ([True, False] if can_resume else [False]):
        check()
        headers = {'Range': f'bytes={size}-', 'If-Range': etag} if resume else {}
        with _open_https(source, headers) as response:
            endpoint = _digest(getattr(response, 'source_url', source))
            encoding = (response.getheader('Content-Encoding') or 'identity').lower()
            if encoding != 'identity':
                raise ValueError('Direct archive must use identity transfer encoding')
            length = _expected_length(response.getheader('Content-Length'))
            raw_etag = response.getheader('ETag')
            validator = raw_etag if raw_etag and _STRONG_ETAG.fullmatch(raw_etag) else None
            if resume and response.status == 206:
                interval = response.getheader('Content-Range')
                if (interval != f'bytes {size}-{expected - 1}/{expected}'
                        or length not in {None, expected - size}
                        or endpoint != state['endpoint'] or raw_etag not in {None, etag}):
                    continue
                offset, total, validator = size, expected, etag
            elif response.status == 200:
                if response.getheader('Content-Range') is not None:
                    raise ValueError('Unexpected Content-Range on complete direct response')
                offset, total = 0, length
            elif resume and response.status == 416:
                continue
            else:
                raise ValueError(f'Direct source returned HTTP {response.status}')
            if total is not None and total > budget:
                raise ValueError('Download exceeds the byte limit')
            if not offset:
                # Invalidate the previous body before assigning a new validator.
                with output.open('wb'):
                    pass
            pending = {'etag': validator, 'total': total, 'endpoint': endpoint}
            _set_state(meta, pending)
            actual = _transfer(response, output, offset, total, budget, check, report)
            _set_state(meta, {**pending, 'total': actual, 'complete': True})
            return actual
    raise ValueError('Direct source could not be resumed safely')


def _download_local(root, source, output, meta, state, size, budget, check, report):
    with _local_file(root, source) as (stream, stamp):
        total = stamp[2]
        if not 0 < total <= budget:
            raise ValueError('Local volume is empty or exceeds the byte limit')
        if state.get('stamp') == stamp and state.get('complete') is True and size == total:
            report(size, total)
            return size
        offset = size if state.get('stamp') == stamp and 0 < size < total else 0
        if not offset:
            with output.open('wb'):
                pass
        _set_state(meta, {'stamp': stamp})
        stream.seek(offset)
        actual = _transfer(stream, output, offset, total, budget, check, report)
    _set_state(meta, {'stamp': stamp, 'complete': True})
    return actual


class _VolumeReader(io.RawIOBase):
    """Seekable view over raw consecutive byte split files, without a copy."""

    def __init__(self, files, sizes, check, next_volume=None):
        self.files = files
        self.ends = [0]
        for size in sizes:
            self.ends.append(self.ends[-1] + size)
        self.pos = 0
        self.check = check
        self.next_volume = next_volume

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.pos, io.SEEK_END: self.ends[-1]}[whence]
        if base + offset < 0:
            raise ValueError('Negative archive seek')
        self.pos = base + offset
        return self.pos

    def readinto(self, buffer):
        if not buffer:
            return 0
        self.check()
        while self.pos >= self.ends[-1] and self.next_volume is not None:
            volume = self.next_volume()
            if volume is None:
                self.next_volume = None
                break
            stream, size = volume
            self.files.append(stream)
            self.ends.append(self.ends[-1] + size)
        if self.pos >= self.ends[-1]:
            return 0
        slot = bisect.bisect_right(self.ends, self.pos) - 1
        stream = self.files[slot]
        if stream.tell() != self.pos - self.ends[slot]:
            stream.seek(self.pos - self.ends[slot])
        length = min(len(buffer), self.ends[slot + 1] - self.pos)
        count = stream.readinto(memoryview(buffer)[:length])
        if not count:
            raise ValueError('Archive volume became shorter during reading')
        self.pos += count
        return count


class _SafeTarInfo(tarfile.TarInfo):
    """Cap extension metadata before tarfile allocates or recurses into it."""

    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            raise  # a zero-filled header is the legitimate end marker
        except tarfile.HeaderError:
            # tarfile can quietly stop on malformed/truncated later headers.
            raise ValueError('Invalid or incomplete TAR header') from None

    def _proc_member(self, archive):
        if self.type == tarfile.GNUTYPE_SPARSE:
            raise ValueError('Sparse TAR members are unsupported')
        extension = self.type in {tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK,
                                  tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE}
        if not extension:
            return super()._proc_member(archive)
        depth = getattr(archive, '_gameser_extension_depth', 0)
        if depth >= 8 or not 0 <= self.size <= 65536:
            raise ValueError('TAR metadata exceeds the limit')
        archive._gameser_extension_depth = depth + 1
        try:
            return super()._proc_member(archive)
        finally:
            archive._gameser_extension_depth = depth

    def _proc_gnusparse_00(self, *args):
        raise ValueError('Sparse TAR members are unsupported')

    _proc_gnusparse_01 = _proc_gnusparse_00
    _proc_gnusparse_10 = _proc_gnusparse_00


class _BoundedTarReader:
    def __init__(self, source, budget, check):
        self.source = source
        self.remaining = budget
        self.check = check

    def read(self, length):
        self.check()
        if length < 0 or length > _CHUNK:
            raise ValueError('TAR read exceeds the limit')
        data = self.source.read(min(length, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError('TAR stream exceeds the expansion limit')
        return data


class _Extractor:
    def __init__(self, root, max_bytes, max_members, check, report, merge=False):
        self.root = root
        self.max_bytes = max_bytes
        self.max_members = max_members
        self.check = check
        self.report = report
        self.merge = merge
        self.paths = {}
        self.total = 0
        self.files = 0
        self.members = 0

    def discard_attempt(self):
        if self.merge:
            return  # A merge update never rolls back or removes existing user files.
        # Paths are registered parent-first under the private staging root.
        for target, directory, _ in reversed(self.paths.values()):
            self.check()
            if directory:
                target.rmdir()
            else:
                target.unlink(missing_ok=True)

    def member(self, name, directory, size, mode, open_file):
        self.check()
        self.members += 1
        if self.members > self.max_members:
            raise ValueError('Archive member count exceeds the limit')
        if directory and name in {'.', './'}:
            return  # conventional root entry from `tar -cf archive .`
        name = name.removeprefix('./')
        parts = _path_parts(name.removesuffix('/') if directory else name)
        if size < 0 or (directory and size) or self.total + size > self.max_bytes:
            raise ValueError('Expanded archive exceeds the byte limit or has an invalid size')
        target = self.root
        key = ()
        for index, part in enumerate(parts):
            target /= part
            key += (unicodedata.normalize('NFC', part).casefold(),)
            final = index == len(parts) - 1
            is_dir = not final or directory
            previous = self.paths.get(key)
            if previous is not None:
                previous_target, previous_dir, explicit = previous
                if not (previous_target == target and previous_dir and is_dir and not (explicit and final)):
                    raise ValueError('Duplicate or conflicting archive member path')
            else:
                if len(self.paths) >= self.max_members:
                    raise ValueError('Archive path count exceeds the limit')
                if is_dir:
                    if self.merge and target.exists() and not target.is_dir():
                        raise ValueError('Merge update conflicts with an existing non-directory')
                    target.mkdir(mode=0o755, exist_ok=self.merge)
            if previous is None or final:
                self.paths[key] = target, is_dir, final
        if directory:
            return
        if self.merge:
            # Refuse to follow symlinks or clobber non-files when merging into a live directory.
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise ValueError('Merge update conflicts with an existing non-file')
        remaining = size
        with open_file() as source, target.open('wb' if self.merge else 'xb') as dest:
            while remaining:
                self.check()
                data = source.read(min(_CHUNK, remaining))
                if not data or len(data) > remaining:
                    raise ValueError('Archive member size differs from its header')
                dest.write(data)
                remaining -= len(data)
                self.total += len(data)
                self.report(self.total)
            if source.read(1):
                raise ValueError('Archive member size differs from its header')
        # Do not restore archive owners, write-for-others bits or special modes.
        target.chmod(0o755 if mode & 0o111 else 0o644)
        self.files += 1


class _ArchivePasswordError(ValueError):
    pass


class _EncryptedZipMember:
    def __init__(self, stream):
        self.stream = stream

    def read(self, size):
        try:
            return self.stream.read(size)
        except (EOFError, zlib.error, zipfile.BadZipFile):
            # An encrypted member can fail during decoding even when the
            # decoder initially accepted the supplied password.
            raise _ArchivePasswordError() from None


@contextlib.contextmanager
def _open_zip_member(archive, member, password):
    encrypted = bool(member.flag_bits & 1)
    try:
        stream = archive.open(member, pwd=password)
    except RuntimeError as error:
        if encrypted and (str(error).startswith('Bad password for file ')
                          or str(error).endswith('password required for extraction')):
            raise _ArchivePasswordError() from None
        raise
    with stream:
        yield _EncryptedZipMember(stream) if encrypted else stream


def _extract_archive(source, kind, password, extractor):
    if kind == '.zip':
        # zipfile eagerly loads the central directory; cap it before parsing.
        try:
            end = zipfile._EndRecData(source)
            if (end is None or end[zipfile._ECD_SIZE] > _MAX_ZIP_DIRECTORY
                    or end[zipfile._ECD_ENTRIES_TOTAL] > extractor.max_members):
                raise ValueError('Invalid ZIP or central directory exceeds the limit')
            with zipfile.ZipFile(source) as archive:
                for member in archive.infolist():
                    if member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                        raise ValueError('Unsupported ZIP compression; use Stored or Deflate')
                    mode = member.external_attr >> 16
                    directory = member.is_dir()
                    expected = stat.S_IFDIR if directory else stat.S_IFREG
                    if stat.S_IFMT(mode) not in {0, expected}:
                        raise ValueError('Archive may contain only regular files and directories')
                    extractor.member(member.orig_filename, directory, member.file_size, mode,
                                      lambda: _open_zip_member(archive, member, password))
        except (zipfile.BadZipFile, NotImplementedError):
            raise ValueError('Corrupt ZIP or unsupported ZIP compression or encryption') from None
    else:
        # Decompress outside tarfile's streaming adapter so each read has a
        # strict output bound even when compressed input has an extreme ratio.
        decoder = gzip.GzipFile(fileobj=source) if kind != '.tar' else contextlib.nullcontext(source)
        with decoder as raw:
            bounded = _BoundedTarReader(raw, extractor.max_bytes + min(64 * _CHUNK, 1024 * extractor.max_members) + 64 * 1024, extractor.check)
            try:
                block = 512 if hasattr(extractor, 'tar_commit') else 10240
                with tarfile.open(fileobj=bounded, mode='r|', tarinfo=_SafeTarInfo, bufsize=block) as archive:
                    for member in archive:
                        if not (member.isdir() or member.type in {tarfile.REGTYPE, tarfile.AREGTYPE}) or member.sparse is not None:
                            raise ValueError('Archive may contain only regular files and directories')
                        extractor.member(member.name, member.isdir(), member.size, member.mode,
                                         lambda: archive.extractfile(member))
                        if hasattr(extractor, 'tar_commit'):
                            extractor.tar_commit(member.offset_data + member.size)
                    # Verify the second end block, then drain bounded padding
                    # (including read-ahead) to validate the gzip trailer.
                    if archive.fileobj.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
                        raise ValueError('Invalid or incomplete TAR header at end of archive')
                    while padding := archive.fileobj.read(_CHUNK):
                        if padding.strip(b'\0'):
                            raise ValueError('Unexpected data after TAR end marker')
            except (tarfile.TarError, EOFError, gzip.BadGzipFile):
                raise ValueError('Corrupt or incomplete TAR archive') from None
    if not extractor.files:
        raise ValueError('Archive does not contain any regular files')


def _unrar_path(settings):
    configured = settings.get('unrar_path')
    if configured is not None and (not isinstance(configured, str) or not Path(configured).is_absolute()):
        raise ValueError('unrar_path must be the absolute path to the UnRAR executable')
    executable = shutil.which(configured or 'unrar')
    if executable is None:
        raise ValueError('未找到 UnRAR；请在 Steam Deck 上安装 UnRAR，或配置 unrar_path。')
    return str(Path(executable).resolve())


class _RarOutput(io.RawIOBase):
    def __init__(self, pipe, check, on_eof):
        self.pipe = pipe
        self.check = check
        self.on_eof = on_eof
        self.encrypted_headers = False
        self.poller = selectors.DefaultSelector()
        self.poller.register(pipe, selectors.EVENT_READ)

    def readable(self):
        return True

    def readinto(self, buf):
        if not buf:
            return 0
        until = time.monotonic() + 120
        while True:
            self.check()
            if self.poller.select(.2):
                data = os.read(self.pipe.fileno(), min(len(buf), _CHUNK))
                if not data:
                    self.on_eof(self.encrypted_headers)
                buf[:len(data)] = data
                return len(data)
            if time.monotonic() >= until:
                raise ValueError('UnRAR did not produce output in time')

    def close(self):
        self.poller.close()
        super().close()


class _RarPrefixEnd(Exception):
    pass


@contextlib.contextmanager
def _unrar(executable, command, directory, name, password, check, *, missing_next=None):
    # The archive name is generated, no shell or archive-controlled switches.
    # Pass passwords via stdin, not via arguments, environment, or logs.
    arguments = [executable, command, '-cfg-', '-c-', '-@', '-p' if password else '-p-']
    arguments += ['-v'] if command == 'lt' else ['-inul']
    with subprocess.Popen([*arguments, '--', name], cwd=directory, stdout=subprocess.PIPE,
                          stdin=subprocess.PIPE if password else subprocess.DEVNULL,
                          stderr=subprocess.PIPE if missing_next else subprocess.DEVNULL,
                          env={'LC_ALL': 'en_US.UTF-8' if sys.platform == 'darwin' else 'C.UTF-8',
                               'HOME': str(directory)},
                          start_new_session=True) as process:
        def verify_status(encrypted_headers):
            try:
                code = process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                raise ValueError('UnRAR did not terminate after decoding') from None
            # `lt -v` can report an open error for an encrypted-header
            # archive when it cannot list the first volume without a password.
            if code == 6 and missing_next:
                diagnostic = process.stderr.read(4096).strip(b'\r\n ')
                if diagnostic == b'Cannot find volume ' + missing_next.encode('ascii'):
                    raise _RarPrefixEnd() from None
            if code == 11 or (code == 6 and encrypted_headers):
                raise _ArchivePasswordError() from None
            if code:
                raise ValueError('UnRAR 失败：请检查分卷是否齐全、压缩包是否损坏，以及密码是否正确。')

        try:
            if password:
                try:
                    process.stdin.write(password + b'\n')
                    process.stdin.close()
                except BrokenPipeError:
                    pass
            with io.BufferedReader(_RarOutput(process.stdout, check, verify_status)) as output:
                yield output
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def _rar_members(listing, names, max_members, check, *, allow_prefix=False):
    members, archives = [], []
    fields = {}
    continuation = None
    consumed = 0

    def flush():
        nonlocal continuation
        if not fields:
            return
        try:
            name, kind = fields['Name'], fields['Type']
            # Quick Open indexes and archive comments are listing metadata,
            # not part of the `p` byte stream or split-member sequence.
            if (kind == 'Service' and name in {'QO', 'CMT'} and 'Target' not in fields
                    and 'Redirection' not in fields):
                fields.clear()
                return
            if kind not in {'File', 'Directory'} or 'Target' in fields or 'Redirection' in fields:
                raise ValueError('RAR may contain only regular files and directories')
            directory = kind == 'Directory'
            raw_size = fields.get('Size', '0' if directory else '')
            if not re.fullmatch(r'[0-9]{1,18}', raw_size):
                raise ValueError('Invalid or unknown RAR member size')
            size = int(raw_size)
            attrs = fields.get('Attributes', '')
            mode = 0o755 if re.match(r'^-[rwxstST-]{9}', attrs) and any(
                attrs[i] in 'xst' for i in (3, 6, 9)) else 0o644
            ratio = fields.get('Ratio', '')
            identity = (name, size)
            if ratio.startswith('<'):
                if directory or continuation != identity or ratio not in {'<->', '<--'}:
                    raise ValueError('Unexpected continuation in RAR volume')
                continuation = identity if ratio == '<->' else None
            else:
                if continuation is not None:
                    raise ValueError('Missing continuation in RAR volume')
                if ratio == '-->':
                    if directory:
                        raise ValueError('Invalid split RAR directory')
                    continuation = identity
                members.append((name, directory, size, mode))
                if len(members) > max_members:
                    raise ValueError('Archive member count exceeds the limit')
        except KeyError:
            raise ValueError('Unrecognized UnRAR technical listing') from None
        fields.clear()

    def read_line():
        nonlocal ended_at_prefix
        try:
            return listing.readline(16 * 1024)
        except _RarPrefixEnd:
            ended_at_prefix = True
            return b''

    ended_at_prefix = False
    while raw := read_line():
        check()
        consumed += len(raw)
        if not raw.endswith(b'\n') or consumed > 64 * _CHUNK:
            raise ValueError('UnRAR technical listing exceeds the limit')
        try:
            line = raw.rstrip(b'\r\n').decode('utf-8')
        except UnicodeError:
            raise ValueError('UnRAR technical listing is not valid UTF-8') from None
        if not line.strip():
            flush()
        elif line.startswith('Archive: '):
            flush()
            archives.append(line[9:])
            if tuple(archives) != tuple(names[:len(archives)]):
                raise ValueError('Unexpected RAR volume in technical listing')
        elif match := re.fullmatch(r' +([A-Za-z][ A-Za-z0-9-]*): (.*)', line):
            key, value = match.groups()
            if not archives or key in fields or (not fields and key != 'Name'):
                raise ValueError('Unrecognized UnRAR technical listing')
            fields[key] = value
        elif line.startswith('Details: ') and not fields:
            if archives and 'encrypted headers' in line.split(', '):
                listing.raw.encrypted_headers = True
        elif fields or not line.startswith('UNRAR '):
            raise ValueError('Unrecognized UnRAR technical listing')
    flush()
    if allow_prefix and ended_at_prefix and archives == names:
        return members[:-1] if continuation is not None else members
    if continuation is not None or archives != names or not any(not row[1] for row in members):
        raise ValueError('RAR volumes are incomplete, unrelated, or do not contain regular files')
    return members


class _RarMember:
    def __init__(self, stream, size):
        self.stream = stream
        self.remaining = size

    def read(self, count):
        data = self.stream.read(min(count, self.remaining))
        self.remaining -= len(data)
        return data


def _extract_rar(executable, directory, names, password, extractor, prefix=None):
    with _unrar(executable, 'lt', directory, names[0], password, extractor.check) as listing:
        members = _rar_members(listing, names, extractor.max_members, extractor.check)
    if sum(size for _, _, size, _ in members) > extractor.max_bytes:
        raise ValueError('Expanded archive exceeds the byte limit')
    ready = prefix or []
    if ready != members[:len(ready)]:
        raise ValueError('RAR prefix differs from its complete technical listing')
    with _unrar(executable, 'p', directory, names[0], password, extractor.check) as stream:
        for index, (name, directory_entry, size, mode) in enumerate(members):
            if index < len(ready):
                if not directory_entry:
                    with (extractor.root / name.removeprefix('./')).open('rb') as staged:
                        remaining = size
                        while remaining:
                            extractor.check()
                            expected = staged.read(min(_CHUNK, remaining))
                            if not expected or expected != stream.read(len(expected)):
                                raise ValueError('RAR prefix differs from fully decoded data')
                            remaining -= len(expected)
            else:
                extractor.member(name, directory_entry, size, mode,
                                 lambda: contextlib.nullcontext(_RarMember(stream, size)))
        if stream.read(1):
            raise ValueError('RAR output does not match its technical listing')


def _extract_rar_prefix(executable, directory, names, password, extractor):
    """Write only complete prefix members; final decode verifies all staged bytes."""
    with _unrar(executable, 'lt', directory, names[0], password, extractor.check,
                missing_next=names[-1]) as listing:
        members = _rar_members(listing, names[:-1], extractor.max_members, extractor.check,
                               allow_prefix=True)
    if not any(not member[1] for member in members):
        return []
    if sum(size for _, _, size, _ in members) > extractor.max_bytes:
        raise ValueError('Expanded archive exceeds the byte limit')
    with _unrar(executable, 'p', directory, names[0], password, extractor.check) as stream:
        for name, directory_entry, size, mode in members:
            extractor.member(name, directory_entry, size, mode,
                             lambda: contextlib.nullcontext(_RarMember(stream, size)))
        # Do not consume the member crossing into a missing volume. The
        # complete decode later checks the stream, all checksums, and exit code.
    return members


def _limit(settings, name, default):
    value = settings.get(name, default)
    if type(value) is not int or not 0 < value <= default:
        raise ValueError(f'Invalid {name} limit')
    return value


def _archive_password_candidates(job, settings, kind):
    explicit = job.get('password')
    if explicit is not None and not isinstance(explicit, str):
        raise ValueError('Invalid archive password')
    if kind not in ('.zip', '.rar'):
        if explicit:
            raise ValueError('Archive passwords are supported for RAR and legacy encrypted ZIP')
        return (None,)

    defaults = settings.get('archive_passwords', [])
    if not isinstance(defaults, list):
        raise ValueError('archive_passwords must be a list of strings')
    candidates = {}
    for value in [explicit or '', *defaults]:
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError('Invalid archive password')
        try:
            encoded = value.encode('utf-8') if value else None
        except UnicodeError:
            raise ValueError('Invalid archive password') from None
        if kind == '.rar' and encoded and any(byte in encoded for byte in (0, 10, 13)):
            raise ValueError('RAR 密码不能包含换行或空字符。')
        if encoded is not None or not explicit:
            candidates[encoded] = None
    return tuple(candidates)


def download_and_extract(job: dict, staging: Path, progress: callable,
                         check: callable, settings: dict) -> None:
    """Resolve and extract one job; caller must discard staging on any failure.

    ``local_paths`` is a trusted caller-supplied list of completed spool paths
    relative to ``settings['local_root']``. The queue must not accept those
    fields from untrusted job submissions.
    """
    parts, kind = _parts_for_job(job)
    merge = job.get('mode') == 'update'
    if staging.is_symlink() or not staging.is_dir():
        raise ValueError('Extraction target must be a directory')
    if not merge and any(staging.iterdir()):
        raise ValueError('Extraction staging must be a private, empty directory')
    maximum = _limit(settings, 'max_download_bytes', 256 * _GIB)
    expanded = _limit(settings, 'max_extract_bytes', 512 * _GIB)
    members = _limit(settings, 'max_archive_members', 100_000)
    passwords = _archive_password_candidates(job, settings, kind) if kind != 'raw' else ()
    direct = 'local_paths' not in job
    root = settings.get('local_root')
    if not direct and (not isinstance(root, (str, Path)) or not Path(root).is_absolute()):
        raise ValueError('Configure an absolute authorized local source directory')

    def extract_with_passwords(attempt, message):
        high_water = 80
        progress(high_water, message)

        def report_extracted(count):
            nonlocal high_water
            percent = min(99, 80 + count * 19 // expanded)
            if percent > high_water:
                high_water = percent
                progress(percent, message)

        for password in passwords:
            check()
            extractor = _Extractor(staging, expanded, members, check, report_extracted, merge=merge)
            try:
                attempt(password, extractor)
                return
            except _ArchivePasswordError:
                extractor.discard_attempt()
        raise ValueError('Archive requires a valid archive password or has damaged encrypted data')

    # The cloud client already published these files in the private job cache.
    # Keep the no-follow descriptors open through extraction and check stamps on exit.
    configured = settings.get('download_dir')
    spool = not direct and configured and Path(root) == Path(configured) / 'provider-files'
    fetch = settings.get('_fetch_part') if spool else None
    if spool and kind == '.zip' and len(parts) == 1:
        def extract_spooled_zip(password, writer):
            with contextlib.ExitStack() as handles:
                files, sizes = [], []
                remaining = maximum
                for _, parts_path in parts:
                    check()
                    stream, stamp = handles.enter_context(_local_file(root, parts_path))
                    if not 0 < stamp[2] <= remaining:
                        raise ValueError('Local volume is empty or exceeds the byte limit')
                    remaining -= stamp[2]
                    files.append(stream)
                    sizes.append(stamp[2])
                with io.BufferedReader(_VolumeReader(files, sizes, check)) as source:
                    _extract_archive(source, kind, password, writer)

        extract_with_passwords(extract_spooled_zip, 'Extracting ZIP')
        check()
        progress(100, 'Extracting complete')
        return

    with contextlib.ExitStack() as stack:
        if configured:
            directory = Path(configured)
            if directory.is_symlink() or not directory.is_absolute():
                raise ValueError('Invalid job download cache')
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.stat().st_mode & 0o077:
                raise ValueError('Job download cache must be private')
            if directory.resolve().is_relative_to(staging.resolve()) or staging.resolve().is_relative_to(directory.resolve()):
                raise ValueError('Download cache and staging must be separate')
        else:
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='.gameser-download-', dir=staging.parent)))
        sizes = []
        outputs = []

        def fetch_next():
            index = len(outputs)
            if index == len(parts):
                return None
            _, source = parts[index]

            def report(count, total):
                ratio = min(1, count / total) if total else 0
                progress(min(79, int(80 * (index + ratio) / len(parts))),
                         f'Downloading volume {index + 1}/{len(parts)} ({count} bytes)')

            check()
            report(0, None)
            identity = source if direct else str(Path(root).joinpath(*source))
            cache = _cache_file(directory, index, identity)
            budget = maximum - sum(sizes)
            path = cache[0]
            if spool:
                if fetch:
                    fetch('/'.join(source))
                with _local_file(root, source) as (stream, stamp):
                    actual = stamp[2]
                    if not 0 < actual <= budget or os.fstat(stream.fileno()).st_nlink != 1:
                        raise ValueError('Invalid cloud volume or download exceeds the byte limit')
                path = Path(identity)
            else:
                actual = (_download_direct(source, *cache, budget, check, report) if direct else
                          _download_local(root, source, *cache, budget, check, report))
            sizes.append(actual)
            outputs.append(path)
            return path, actual

        def fetch_through(count):
            while len(outputs) < count:
                fetch_next()

        rolling = len(parts) > 1 and (direct or spool)
        fetch_through(1 if rolling and kind != '.rar' else min(3, len(parts)))
        concatenated_rar = False
        if kind == 'raw':
            while sum(sizes) < 8 and len(outputs) < len(parts):
                fetch_next()
            with contextlib.ExitStack() as probe:
                handles = [probe.enter_context(output.open('rb')) for output in outputs]
                with io.BufferedReader(_VolumeReader(handles, sizes, check)) as source:
                    signature = source.read(8)
            if _RAR_SIGNATURE.match(signature):
                kind, concatenated_rar = '.rar', True
            elif signature.startswith((b'PK\x03\x04', b'PK\x05\x06')):
                kind = '.zip'
            elif signature.startswith(b'\x1f\x8b'):
                kind = '.tar.gz'
            else:
                kind = '.tar'  # TAR has no mandatory universal magic; parser validates it.
            passwords = _archive_password_candidates(job, settings, kind)

        if rolling and kind in ('.zip', '.tar', '.tar.gz', '.tgz'):
            from gameser_stream_zip import extract_zip, Unsupported
            writer = _Extractor(staging, expanded, members, check, lambda _: None)
            with contextlib.ExitStack() as opened:
                active = {}
                def volume(index):
                    fetch_through(index + 1)
                    path = outputs[index]
                    owner = directory if direct else Path(root)
                    handle = opened.enter_context(contextlib.ExitStack())
                    file, stamp = handle.enter_context(_local_file(owner, path.relative_to(owner).parts))
                    if stamp[2] != sizes[index]:
                        raise ValueError('Volume changed before extraction')
                    active[index] = handle, stamp
                    progress(90 * index // len(parts), f'正在解压分卷 {index + 1}/{len(parts)}')
                    return file

                def commit(last):
                    for i in sorted(list(active)):
                        if i > last:
                            break
                        check()
                        handle, stamp = active.pop(i)
                        handle.close()
                        if not (direct or fetch):  # pre-downloaded shares cannot refetch one volume
                            continue
                        path = outputs[i]
                        info = path.lstat()
                        if (path.resolve() != directory.resolve() / path.relative_to(directory)
                                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                                or [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns] != stamp):
                            raise ValueError('Refusing to remove changed volume')
                        path.unlink()
                        progress(90 * (i + 1) // len(parts), f'已释放分卷 {i + 1}/{len(parts)}')

                volume.commit = commit
                try:
                    if kind == '.zip':
                        extract_zip(volume, len(parts), writer)
                    else:
                        def advance():
                            index = len(reader.ends) - 1
                            if index < len(parts):
                                return volume(index), sizes[index]
                        reader = _VolumeReader([volume(0)], sizes[:1], check, advance)
                        if kind == '.tar':
                            writer.tar_commit = lambda end: commit(bisect.bisect_right(reader.ends, end) - 2)
                        with io.BufferedReader(reader, buffer_size=512) as src:
                            _extract_archive(src, kind, None, writer)
                        if len(reader.ends) != len(parts) + 1:
                            raise ValueError('Incomplete TAR volume set')
                        commit(len(parts) - 1)
                except Unsupported:
                    opened.close()
                    writer.discard_attempt()
                    outputs.clear()
                    sizes.clear()
                    progress(0, '此 ZIP 需要完整分卷，将切换到兼容模式')
                else:
                    check()
                    progress(100, 'Extracting complete')
                    return

        if kind == '.rar':
            first_is_sfx = parts[0][0].lower().endswith('.exe')
            if first_is_sfx:
                with outputs[0].open('rb') as stream:
                    if _sfx_offset(stream) is None:
                        raise ValueError('Executable does not contain a recognized RAR SFX payload')
            executable = _unrar_path(settings)
            decoder_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='rar-', dir=directory)))
            names = _rar_names([name for name, _ in parts]) if not concatenated_rar else ['archive.rar']
            if concatenated_rar:
                fetch_through(len(parts))
                # UnRAR requires a seekable pathname for a byte-concatenated archive.
                with (decoder_dir / names[0]).open('xb') as joined:
                    for output in outputs:
                        with output.open('rb') as stream:
                            while data := stream.read(_CHUNK):
                                check()
                                joined.write(data)
            else:
                for name, output in zip(names, outputs):
                    os.link(output, decoder_dir / name)
            provisional = _Extractor(staging, expanded, members, check, lambda _: None)
            ready = []
            if not concatenated_rar and len(parts) > 3:
                try:
                    ready = _extract_rar_prefix(executable, decoder_dir, names[:4], passwords[0], provisional)
                except (ValueError, _RarPrefixEnd):
                    provisional.discard_attempt()
                if ready:
                    progress(80 * 3 // len(parts), 'Extracted complete RAR prefix members; awaiting verification')
                if fetch:
                    # Drop our temporary aliases before the client verifies link counts.
                    for name in names[:3]:
                        (decoder_dir / name).unlink()
                fetch_through(len(parts))
                start = 0 if fetch else 3
                for name, output in zip(names[start:], outputs[start:]):
                    os.link(output, decoder_dir / name)

            def extract_rar(password, writer):
                nonlocal ready
                if ready:
                    try:
                        provisional.report = writer.report
                        _extract_rar(executable, decoder_dir, names, password, provisional, ready)
                    except _ArchivePasswordError:
                        provisional.discard_attempt()
                        ready = []
                        raise
                else:
                    _extract_rar(executable, decoder_dir, names, password, writer)

            extract_with_passwords(extract_rar, 'Extracting RAR with UnRAR')
        else:
            progressive_tar = kind in ('.tar', '.tar.gz', '.tgz') and len(parts) > 3
            if not progressive_tar:
                fetch_through(len(parts))

            def extract_volume_stream(password, writer):
                with contextlib.ExitStack() as handles:
                    files = [handles.enter_context(output.open('rb')) for output in outputs]

                    def next_volume():
                        if completed := fetch_next():
                            output, size = completed
                            return handles.enter_context(output.open('rb')), size
                        return None

                    with io.BufferedReader(_VolumeReader(files, sizes, check,
                                                         next_volume if progressive_tar else None)) as source:
                        _extract_archive(source, kind, password, writer)

            if progressive_tar:
                progress(80 * 3 // len(parts), 'Extracting TAR while reading remaining volumes')
                extract_volume_stream(None, _Extractor(staging, expanded, members, check, lambda _: None))
                if len(outputs) < len(parts):
                    raise ValueError('TAR did not consume all supplied volumes')
            else:
                extract_with_passwords(extract_volume_stream, 'Extracting archive')
    check()
    progress(100, 'Extracting complete')


def stage_local_archive(root, paths, staging, progress, check, settings, *, password=None):
    """Stage a completed archive family from an authorized local spool."""
    download_and_extract({'local_paths': paths, 'password': password}, staging, progress, check,
                         {**settings, 'local_root': root})
