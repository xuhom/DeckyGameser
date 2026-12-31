"""Use the independently authorized official Quark Drive CLI; no direct API calls."""

import json
import os
import re
import stat
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from gameser_cloud import run_cli
from gameser_sources import _filename, _limit, _path_parts


_MAX_ENTRIES = 4096
_MAX_LISTING = 16 * 1024 * 1024
_FID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')


def _fid(value):
    if not isinstance(value, str) or not _FID.fullmatch(value) or value == '0':
        raise ValueError('Quark returned an invalid file or folder ID.')
    return value


def _result(output, action):
    matches = []
    try:
        for line in output.split('\n'):
            if not line.strip():
                continue
            row = json.loads(line)
            if isinstance(row, dict) and row.get('type') == 'result' and row.get('action') == action:
                matches.append(row)
    except (ValueError, RecursionError):
        raise ValueError('Quark CLI returned an invalid response.') from None
    if (len(matches) != 1 or type(matches[0].get('code')) is not int or matches[0]['code'] != 0
            or not isinstance(matches[0].get('data'), dict)):
        raise ValueError('Quark CLI did not confirm success. Check login and provider permissions or limits.')
    return matches[0]['data']


def _directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError('Quark requires a private local directory.')


def _file_info(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('Quark returned an unsupported local file entry.')
    return info


def _store(path, value):
    # Durable transitions matter: a restart must not reissue an unconfirmed saveas.
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(value, handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def _stage(call, check, journal, job):
    job_id = job['id']
    try:
        info = _file_info(journal)
    except FileNotFoundError:
        pass
    else:
        try:
            if info.st_size > 4096:
                raise ValueError
            state = json.loads(journal.read_text(encoding='utf-8'))
        except (OSError, ValueError, RecursionError):
            raise ValueError('Quark transfer state is invalid.') from None
        if not isinstance(state, dict) or state.get('job') != job_id:
            raise ValueError('Quark transfer state does not match this job.')
        if state.get('phase') != 'saved':
            raise ValueError('Quark cloud transfer was not confirmed and will not be repeated. Check your Quark Drive before creating a new job.')
        return _fid(state.get('fid'))

    remote = '/DeckyGameser-' + uuid.uuid4().hex
    remote_fid = _fid(call('create-folder', '--dir-path', remote).get('fid'))
    args = ['--url', job['share_url'], '--to-pdir-fid', remote_fid]
    if job.get('access_code'):
        # The CLI takes argv, not stdin. Equals syntax prevents option injection.
        args.append('--passcode=' + job['access_code'])
    check()
    _store(journal, {'job': job_id, 'phase': 'pending', 'fid': remote_fid})
    saved = call('saveas', *args, timeout=960)
    target = saved.get('save_as')
    if saved.get('status') != 2 or not isinstance(target, dict) or target.get('to_pdir_fid') != remote_fid:
        raise ValueError('Quark cloud transfer was not confirmed in the job folder.')
    _store(journal, {'job': job_id, 'phase': 'saved', 'fid': remote_fid})
    return remote_fid


def _listing(call, check, work, parent_fid):
    data = call('browse', '--parent-fid', parent_fid, '--all', '--task-dir', str(work))
    count = data.get('count')
    if (data.get('parent_fid') != parent_fid or data.get('hasMore') is not False
            or type(count) is not int or not 0 <= count <= _MAX_ENTRIES):
        raise ValueError('Quark folder listing is incomplete or invalid.')
    try:
        path = Path(data['file_path'])
        if (path.parent != work / 'browse' or path.suffix != '.jsonl'
                or not stat.S_ISDIR(path.parent.lstat().st_mode) or _file_info(path).st_size > _MAX_LISTING):
            raise ValueError
        rows = []
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                check()
                if len(rows) >= count:
                    raise ValueError
                rows.append(json.loads(line))
        if len(rows) != count or not all(isinstance(row, dict) for row in rows):
            raise ValueError
        path.unlink()
        return rows
    except (OSError, KeyError, ValueError, TypeError, RecursionError):
        raise ValueError('Quark returned an invalid folder listing artifact.') from None


def _inventory(call, check, work, remote_fid, budget):
    folders = [(remote_fid, '')]
    dirs, files, paths, ids, size = set(), {}, set(), {remote_fid}, 0
    while folders:
        parent_fid, prefix = folders.pop()
        for row in _listing(call, check, work, parent_fid):
            check()
            fid = _fid(row.get('fid'))
            try:
                name = _filename(row.get('filename'))
                path = f'{prefix}/{name}' if prefix else name
                _path_parts(path)
            except (ValueError, UnicodeError):
                raise ValueError('Quark returned an unsafe filename.') from None
            key = path.casefold()
            if fid in ids or key in paths or row.get('parent_fid', parent_fid) != parent_fid:
                raise ValueError('Quark returned duplicate or inconsistent folder entries.')
            ids.add(fid)
            paths.add(key)
            if len(paths) > _MAX_ENTRIES:
                raise ValueError('Quark share contains too many entries.')
            kind = row.get('file_type')
            if kind == '0' or type(kind) is int and kind == 0:
                folders.append((fid, path))
                dirs.add(path)
            elif kind == '1' or type(kind) is int and kind == 1:
                length = row.get('size')
                if isinstance(length, str) and re.fullmatch(r'[0-9]{1,20}', length):
                    length = int(length)
                if type(length) is not int or length < 0:
                    raise ValueError('Quark returned an invalid file size.')
                size += length
                if size > budget:
                    raise ValueError('Quark download exceeds the byte limit.')
                files[path] = (fid, length)
            else:
                raise ValueError('Quark returned an unknown file type.')
    if not files:
        raise ValueError('Quark cloud folder contains no files.')
    return dirs, files


def _existing(destination, dirs, files, check):
    folders, valid = [destination], set()
    while folders:
        for path in folders.pop().iterdir():
            check()
            name = path.relative_to(destination).as_posix()
            info = path.lstat()
            if name in dirs and stat.S_ISDIR(info.st_mode):
                folders.append(path)
            elif name in files and stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == files[name][1]:
                valid.add(name)
            else:
                raise ValueError('Quark local spool contains unexpected or changed entries.')
    return valid


def download_quark(job, destination, check, settings) -> None:
    executable = settings.get('quark_cli_path')
    if not isinstance(executable, str) or not Path(executable).is_absolute() or '\x00' in executable:
        raise ValueError('An absolute path to the installed official Quark CLI is required.')
    try:
        url = urlsplit(job['share_url'])
        if (url.scheme != 'https' or url.netloc.lower() != 'pan.quark.cn'
                or not re.fullmatch(r'/s/[A-Za-z0-9]+/?', url.path)):
            raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ValueError('A valid Quark share URL is required.') from None
    access_code = job.get('access_code', '')
    if not isinstance(access_code, str) or len(access_code) > 128 or any(ord(c) < 32 for c in access_code):
        raise ValueError('Invalid Quark share access code.')
    destination = Path(destination).absolute()
    _directory(destination)
    identity = settings.get('_cloud_identity')
    env = settings.get('_cloud_env')
    budget = _limit(settings, 'max_download_bytes', 256 * 1024 ** 3)

    with tempfile.TemporaryDirectory(prefix='.quark-cli-', dir=destination.parent) as tmp:
        work = Path(tmp)
        if identity and os.geteuid() == 0:
            os.chown(work, identity[0], identity[1])

        def call(action, *args, timeout=180):
            return _result(run_cli([executable, action, *args], check, cwd=work, env=env,
                                   identity=identity, timeout=timeout), action)

        remote_fid = _stage(call, check, destination.parent / '.quark-transfer.json', job)
        dirs, files = _inventory(call, check, work, remote_fid, budget)
        existing = _existing(destination, dirs, files, check)
        for name in sorted(dirs, key=lambda path: path.count('/')):
            check()
            _directory(destination / name)
        for name, (fid, size) in files.items():
            check()
            if name in existing:
                continue
            target = destination / name
            with tempfile.TemporaryDirectory(prefix='download-', dir=work) as output:
                if identity and os.geteuid() == 0:
                    os.chown(output, identity[0], identity[1])
                data = call('download', '--fid', fid, '--output-dir', output, timeout=7200)
                staged = Path(output) / target.name
                if data.get('fileName') != target.name or data.get('filePath') != str(staged):
                    raise ValueError('Quark CLI returned an unexpected download filename or path.')
                try:
                    if _file_info(staged).st_size != size:
                        raise ValueError('Quark downloaded file size does not match its listing.')
                except FileNotFoundError:
                    raise ValueError('Quark CLI did not produce the downloaded file.') from None
                if identity and os.geteuid() == 0:
                    # Retain the worker-owned spool boundary when publishing CLI output.
                    os.chown(staged, 0, os.getegid(), follow_symlinks=False)
                os.replace(staged, target)
