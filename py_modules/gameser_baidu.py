"""BaiduPCS-Go v4.0.2 adapter for an externally signed-in profile."""

import hashlib
import os
import re
import stat
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from gameser_cloud import run_cli
from gameser_sources import _cache_file, _local_file, _path_parts, _set_state


_PROFILE_LOCK = threading.Lock()
_PARTIAL = '.baidupcs-go-downloading'
_TREE_ERROR = 'Could not verify the Baidu cloud file tree.'
_NOT_FOUND = re.compile(r'代码: (?:31066|-9), 消息: (?:文件或目录不存在|文件不存在)\s*$')


_SIZE = r'(\d{1,12}(?:\.\d{1,6})?)\s*([KMGT]?)i?B'
_RATE = re.compile(r'^\[(\d{1,8})\]\s+↓\s+' + _SIZE + '/' + _SIZE + r'\s+' + _SIZE + r'/s\b', re.I)


def _bytes(value, unit):
    return float(value) * 1024 ** ' KMGT'.index(unit.upper() or ' ')


def _size(value):
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if value < 1024 or unit == 'TB':
            return f'{value:.0f} B' if unit == 'B' else f'{value:.2f} {unit}'
        value /= 1024


class BaiduProgress:
    """Only forward numeric CLI counters, never paths, links or login output."""
    def __init__(self, count, report):
        self.count = count
        self.report = report
        self.parts = {}
        self.last = None
        self.sent = -1

    def __call__(self, line):
        now = time.monotonic()
        if line is not None:
            match = _RATE.match(line.strip())
            if not match:
                return False
            key, n, u, total, tu, rate, ru = match.groups()
            size = _bytes(total, tu)
            if not size or (key not in self.parts and len(self.parts) >= self.count):
                return True
            self.parts[key] = (min(_bytes(n, u), size), size, _bytes(rate, ru), now)
        if not self.parts or now - self.sent < .4:
            return True
        speed = sum(rate for _, _, rate, stamp in self.parts.values() if now - stamp < 4)
        done = sum(n for n, *_ in self.parts.values())
        # Files not yet scheduled have no advertised size. Estimate by file fraction.
        fraction = sum(n / size for n, size, *_ in self.parts.values()) / self.count
        total = _size(sum(x[1] for x in self.parts.values())) if len(self.parts) == self.count else '…'
        pct = min(79, max(1 if done else 0, int(fraction * 80)))
        detail = f'↓ {_size(speed)}/s · {_size(done)} / {total} · 下载约 {fraction:.1%}'
        if detail != self.last:
            self.report(pct, detail)
            self.sent, self.last = now, detail
        return True


def _share(job):
    try:
        url = urlsplit(job['share_url'])
        query = parse_qs(url.query, max_num_fields=32)
        if url.scheme != 'https' or url.netloc.lower() not in ('pan.baidu.com', 'pan.baidu.com:443'):
            raise ValueError
        short = re.fullmatch(r'/s/(1[A-Za-z0-9_-]{1,22})/?', url.path)
        feature = short[1] if short else ''
        if url.path == '/share/init' and len(query.get('surl', ())) == 1:
            feature = '1' + query['surl'][0]
        code = job.get('access_code') or (query.get('pwd') or [''])[0]
        if not re.fullmatch(r'1[A-Za-z0-9_-]{1,22}', feature):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError('A supported HTTPS Baidu share link is required.') from None
    # The pinned CLI rejects codes other than four bytes, including an empty code.
    if not isinstance(code, str) or not re.fullmatch(r'[A-Za-z0-9]{4}', code):
        raise ValueError('BaiduPCS-Go v4.0.2 requires a four-character Baidu share access code.')
    return f'https://pan.baidu.com/s/{feature}', code


def _list_count(output, remote):
    lines = output.splitlines()
    if f'当前目录: {remote}' in lines and lines[-1] == '----':
        counts = re.findall(r'文件总数: ([0-9]+), 目录总数: ([0-9]+)\s*$', output, re.M)
        if len(counts) == 1:
            return tuple(map(int, counts[0]))
    return None


def _remote_files(output):
    """Parse the pinned CLI's tree and reject unrecognized or unsafe entries."""
    parents = []
    entries = set()
    files = set()
    for line in output.splitlines():
        row = re.fullmatch(r'((?:│   )*)(?:├──|└──) (.+)', line)
        if not row:
            raise ValueError(_TREE_ERROR)
        depth = len(row[1]) // 4
        name = row[2].removesuffix('/')
        if (depth > len(parents) or depth > 64 or len(entries) >= 4095
                or name in ('', '.', '..') or name.lower().endswith(_PARTIAL)
                or '/' in name or '\\' in name or not name.isprintable()):
            raise ValueError(_TREE_ERROR)
        parents = parents[:depth]
        relative = tuple(parents + [name])
        if relative in entries:
            raise ValueError(_TREE_ERROR)
        entries.add(relative)
        if row[2].endswith('/'):
            parents.append(name)
        else:
            files.add(relative)
    return entries, files


def _check_spool(destination, remote_name, entries, files, *, complete):
    pending = [(destination, ())]
    seen = set()
    error = 'Baidu download did not complete.' if complete else 'Baidu download spool is unsafe.'
    try:
        while pending:
            folder, base = pending.pop()
            for child in folder.iterdir():
                relative = (*base, child.name)
                info = child.lstat()
                if relative == (remote_name,) or (
                    len(relative) > 1 and relative[0] == remote_name
                    and relative[1:] in entries and relative[1:] not in files
                ):
                    if not stat.S_ISDIR(info.st_mode):
                        raise ValueError(error)
                    pending.append((child, relative))
                elif (len(relative) > 1 and relative[0] == remote_name and stat.S_ISREG(info.st_mode)
                      and info.st_nlink == 1):
                    if relative[1:] in files:
                        seen.add(relative[1:])
                    elif (complete or not child.name.endswith('.BaiduPCS-Go-downloading')
                          or (*relative[1:-1], child.name[:-len(_PARTIAL)]) not in files):
                        raise ValueError(error)
                else:
                    raise ValueError(error)
    except OSError:
        raise ValueError(error) from None
    if complete and seen != files:
        raise ValueError(error)


def _transfer(cli, check, remote, link, code, state):
    before = cli('pwd').rstrip('\n')
    if not before.startswith('/') or not before.isprintable() or re.search(r'[*?\[\]\\]', before):
        raise ValueError('Could not verify the Baidu profile working directory.')
    aborted = False
    try:
        if f'改变工作目录: {remote}' not in cli('cd', remote).splitlines() or cli('pwd').strip() != remote:
            raise ValueError('Could not select the Baidu cloud task directory.')
        check()
        try:
            # Persist intent before a request that may succeed even when the local process is interrupted.
            with os.fdopen(os.open(state, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as file:
                file.write(b'attempted\n')
                file.flush()
                os.fsync(file.fileno())
        except OSError:
            raise ValueError('Could not record the Baidu share transfer attempt.') from None
        result = cli('transfer', link, code)
        if not any(line.startswith('分享链接转存到网盘成功, 保存了') and line.endswith('到当前目录')
                   for line in result.splitlines()):
            raise ValueError('Baidu share transfer could not be confirmed.')
        try:
            with state.open('ab') as file:
                file.write(b'confirmed\n')
                file.flush()
                os.fsync(file.fileno())
        except OSError:
            raise ValueError('Could not record Baidu share transfer confirmation.') from None
    except BaseException:
        aborted = True
        raise
    finally:
        # Restore through the CLI even on job cancellation, with an independent, short deadline.
        if before != remote:
            try:
                restored = cli('cd', before, checking=lambda: None, timeout=15)
                if f'改变工作目录: {before}' not in restored.splitlines():
                    raise ValueError
            except ValueError:
                if not aborted:
                    raise ValueError('Could not restore the dedicated Baidu profile working directory.') from None


def _zip_cache(destination, remote_name, entries, files, *, record=False):
    # Older versions recorded the original ZIP stamp alongside a second .part copy.
    if len(files) != 1:
        return False
    relative = next(iter(files))
    if not relative[-1].lower().endswith('.zip'):
        return False
    parts = (remote_name, *relative)
    _, meta, state, _ = _cache_file(destination.parent, 0, str(destination.joinpath(*parts)))
    if not record and state.get('complete') is not True:
        return False
    try:
        _check_spool(destination, remote_name, entries, files, complete=True)
        with _local_file(destination, parts) as (_, stamp):
            if not record:
                return stamp[2] > 0 and state.get('stamp') == stamp
    except ValueError:
        if not record:
            return False
        raise
    _set_state(meta, {'stamp': stamp, 'complete': True})
    return True


def _stream_download(stream, cli, destination, remote_name, entries, files, check, report):
    paths = sorted('/'.join((remote_name, *relative)) for relative in files)
    allowed = set(paths)
    completed = set()

    def fetch(relative):
        check()
        # BaiduPCS-Go expands shell patterns even with shell=False. Never let a
        # filename broaden a single-volume request into a directory download.
        if relative not in allowed or re.search(r'[*?\[\]\\]', relative):
            raise ValueError(_TREE_ERROR)
        parts = _path_parts(relative)
        folder = destination
        for part in parts[:-1]:
            folder /= part
            folder.mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(folder.lstat().st_mode):
                raise ValueError('Baidu download spool is unsafe.')
        target = destination / relative
        partial = target.with_name(target.name + '.BaiduPCS-Go-downloading')
        _, meta, state, _ = _cache_file(destination.parent, 0, 'baidu-volume:' + relative)
        _check_spool(destination, remote_name, entries, files, complete=False)
        if target.exists() and not partial.exists() and state.get('complete') is True:
            with _local_file(destination, parts) as (_, stamp):
                # UnRAR decoder aliases change ctime on link and unlink, not
                # device/inode/size/mtime. _check_spool requires a single link.
                saved = state.get('stamp')
                rar_alias = (relative.lower().endswith('.rar') and isinstance(saved, list)
                             and len(saved) == 5 and saved[:4] == stamp[:4])
                if stamp[2] > 0 and (saved == stamp or rar_alias):
                    completed.add(relative)
                    return

        def update(percent, detail):
            count = len(completed - {relative})
            report(min(79, (80 * count + percent) // len(paths)), detail)

        options = {'monitor': BaiduProgress(1, update)} if report else {}
        # Without --ow the client can report a skipped, unverified file as a
        # success. A recorded partial retains the client's own resume metadata.
        flags = ['--ow'] if target.exists() and not partial.exists() else []
        output = cli('download', '--mode=locate', *flags, f'--saveto={folder}', '/' + relative,
                     timeout=24 * 60 * 60, cwd=str(folder), **options)
        check()
        if (not re.search(r'^下载结束, 时间: ', output, re.M) or '以下文件下载失败:' in output
                or '文件已经存在:' in output or partial.exists()):
            raise ValueError('Baidu download did not complete.')
        _check_spool(destination, remote_name, entries, files, complete=False)
        with _local_file(destination, parts) as (_, stamp):
            if stamp[2] <= 0:
                raise ValueError('Baidu download did not complete.')
        _set_state(meta, {'stamp': stamp, 'complete': True})
        completed.add(relative)

    return stream(paths, fetch)


def download_baidu(job, destination, check, settings) -> bool | None:
    link, code = _share(job)
    executable = Path(settings.get('baidu_cli_path') or '.')
    config = Path(settings.get('baidu_config_dir') or '.')
    if not executable.is_absolute() or not config.is_absolute() or not config.is_dir():
        raise ValueError('Configure BaiduPCS-Go and a dedicated, externally signed-in profile directory.')
    destination = Path(destination).absolute()
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError('Baidu download requires a private spool directory.')
    env = dict(settings.get('_cloud_env') or {key: os.environ[key] for key in ('HOME', 'PATH') if key in os.environ})
    env.pop('BAIDUPCS_GO_VERBOSE', None)
    env['BAIDUPCS_GO_CONFIG_DIR'] = str(config)

    def cli(*args, timeout=180, cwd=None, checking=check, **options):
        return run_cli([str(executable), *args], checking, env=env, cwd=cwd, timeout=timeout, **options,
                       identity=settings.get('_cloud_identity'))

    if not re.search(r'^BaiduPCS-Go version v?4\.0\.2(?:-dev)?\s*$', cli('--version'), re.M):
        raise ValueError('BaiduPCS-Go v4.0.2 is required.')
    # `who` confirms a local selected profile, not that its network session is still valid.
    account = re.search(r'^当前帐号 uid: ([1-9][0-9]*), 用户名: ', cli('who'), re.M)
    if not account:
        raise ValueError('Sign in to the dedicated BaiduPCS-Go profile outside Decky first.')
    key = f'{job["id"]}\0{link}\0{account[1]}'
    remote_name = 'DeckyGameser-' + hashlib.sha256(key.encode()).hexdigest()[:32]
    remote = '/' + remote_name
    state = destination.parent / ('.' + remote_name + '.transfer')

    while not _PROFILE_LOCK.acquire(timeout=.2):
        check()
    try:
        try:
            with state.open('rb') as file:
                previous = file.read(64)
        except FileNotFoundError:
            previous = b''
        except OSError:
            raise ValueError('Could not read the Baidu share transfer status.') from None
        if previous not in (b'', b'attempted\nconfirmed\n'):
            raise ValueError('A prior Baidu share transfer has an unknown outcome. Check the cloud task directory before starting a new job.')
        confirmed = bool(previous)
        listing = cli('ls', remote)
        counts = _list_count(listing, remote)
        # Some list backends can return no children for a missing directory; in
        # that case require a second, path-specific absence signal before mkdir.
        missing = counts is None and _NOT_FOUND.search(listing)
        if not confirmed and counts == (0, 0):
            missing = _NOT_FOUND.search(cli('meta', remote))
        if not confirmed and missing:
            # A mkdir error can mean a different request created the same directory.
            # Read the authoritative state rather than trusting the process exit code.
            cli('mkdir', remote)
            counts = _list_count(cli('ls', remote), remote)
        if counts is None:
            raise ValueError('Could not verify the Baidu cloud task directory.')
        if not confirmed:
            if counts != (0, 0):
                raise ValueError('The Baidu cloud task directory is not empty and its transfer is unverified.')
            _transfer(cli, check, remote, link, code, state)
            counts = _list_count(cli('ls', remote), remote)
        if not counts or counts == (0, 0):
            raise ValueError('Could not verify the Baidu cloud task directory.')
    finally:
        _PROFILE_LOCK.release()

    entries, files = _remote_files(cli('tree', remote).strip('\n'))
    top_files = sum(len(path) == 1 for path in files)
    top_dirs = sum(len(path) == 1 for path in entries) - top_files
    if not files or (top_files, top_dirs) != counts:
        raise ValueError(_TREE_ERROR)
    _check_spool(destination, remote_name, entries, files, complete=False)
    if confirmed and _zip_cache(destination, remote_name, entries, files):
        check()
        return
    report = settings.get('_download_progress')
    stream = settings.get('_stream_parts')
    if stream and len(files) > 1 and _stream_download(
            stream, cli, destination, remote_name, entries, files, check, report):
        return True
    options = {'monitor': BaiduProgress(len(files), report)} if report else {}
    # Use the CLI's locate route for both new downloads and resumed transfers.
    output = cli('download', '--mode=locate', f'--saveto={destination}', remote,
                 timeout=24 * 60 * 60, cwd=str(destination), **options)
    if not re.search(r'^下载结束, 时间: ', output, re.M) or '以下文件下载失败:' in output:
        raise ValueError('Baidu download did not complete.')
    check()
    _check_spool(destination, remote_name, entries, files, complete=True)
    _zip_cache(destination, remote_name, entries, files, record=True)
