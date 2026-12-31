"""Run user-authorized clients and select one downloaded game or ROM."""

import os
import selectors
import signal
import stat
import subprocess
import time
from pathlib import Path

from gameser_sources import _path_parts


def run_cli(argv, check, *, env=None, cwd=None, timeout=180, input_text=None, identity=None, monitor=None):
    check()
    if not argv or not Path(argv[0]).is_absolute():
        raise ValueError('Cloud client requires an absolute executable path.')
    if os.geteuid() == 0 and (not identity or not identity[0]):
        raise ValueError('Cloud client must not be run as root.')
    account = dict(user=identity[0], group=identity[1], extra_groups=[]) if identity and os.geteuid() == 0 else {}
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(argv, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, cwd=cwd,
                              start_new_session=True, umask=0o077, **account) as proc:
            try:
                if input_text is not None:
                    source = input_text.encode('utf-8')
                    if len(source) > 4096:
                        raise ValueError('Invalid cloud client input.')
                    proc.stdin.write(source)
                    proc.stdin.close()
                output = bytearray()
                pending = b''
                with selectors.DefaultSelector() as sel:
                    sel.register(proc.stdout, selectors.EVENT_READ)
                    while sel.get_map() or proc.poll() is None:
                        check()
                        if time.monotonic() >= deadline:
                            raise ValueError('Cloud client timed out.')
                        ready = sel.select(.2)
                        if monitor and not ready:
                            monitor(None)
                        for key, _ in ready:
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                sel.unregister(key.fileobj)
                            if monitor:
                                # Consume transient CR updates without filling the diagnostic buffer.
                                rows = (pending + chunk).replace(b'\r', b'\n').split(b'\n')
                                pending = rows.pop() if chunk else b''
                                for row in rows:
                                    if row and not monitor(row.decode('utf-8', errors='replace')):
                                        output.extend(row + b'\n')
                            else:
                                output.extend(chunk)
                            if len(output) + len(pending) > 4 * 1024 * 1024:
                                raise ValueError('Cloud client output exceeds limit.')
                if proc.returncode != 0:
                    raise ValueError('Cloud client failed. Check login and provider permissions.')
                return output.decode('utf-8', errors='replace')
            finally:
                if proc.returncode != 0:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
    except OSError:
        raise ValueError('Cloud client failed to start or communicate.') from None


def cloud_job(job, root, budget):
    from gameser_sources import group_archive_names, is_rar_sfx

    directories = [root]
    by_directory = {}
    count = total = 0
    while directories:
        folder = directories.pop()
        for path in folder.iterdir():
            count += 1
            if count > 4096:
                raise ValueError('Cloud share contains too many entries.')
            _path_parts(path.relative_to(root).as_posix())
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                directories.append(path)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                total += info.st_size
                if total > budget:
                    raise ValueError('Cloud download exceeds the byte limit.')
                by_directory.setdefault(folder, []).append(path.name)
            else:
                raise ValueError('Cloud download contains an unsupported file entry.')
    candidates = []
    for folder, names in by_directory.items():
        def relative(name):
            return (folder / name).relative_to(root).as_posix()

        if job['kind'] == 'rom':
            groups = ([name] for name in names if name.lower().endswith(('.nsp', '.xci')))
        else:
            recognized = [name for name in names if not name.lower().endswith('.exe')
                          or is_rar_sfx(root, relative(name))]
            groups = group_archive_names(recognized)
        candidates.extend([relative(name) for name in group] for group in groups)
    if len(candidates) != 1:
        raise ValueError('Cloud share must contain exactly one supported archive set or Switch ROM.')
    return dict(job, local_paths=candidates[0])
