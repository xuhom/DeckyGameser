"""Plugin self-update: check GitHub Releases and apply update packages in place.

The update source is the project's GitHub releases (xuhom/DeckyGameser). The
latest release asset named ``DeckyGameser.zip`` (built by scripts/package.py)
is downloaded, validated, and its files are written over the plugin directory.
Files that cannot be overwritten (e.g. root-owned files the plugin user cannot
write) are reported as skipped instead of failing the whole update. The running
process keeps the old code until the plugin is restarted; callers surface that
requirement to the user.
"""

import json
import os
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path

REPO = 'xuhom/DeckyGameser'
ASSET_NAME = 'DeckyGameser.zip'
PACKAGE_PREFIX = 'DeckyGameser/'
API_URL = f'https://api.github.com/repos/{REPO}/releases/latest'
MAX_ASSET = 128 * 1024 * 1024
CHECK_TIMEOUT = 10
DOWNLOAD_TIMEOUT = 60


def parse_version(tag):
    """Parse 'v1.5.0' or '1.5.0' into a comparable (major, minor, patch) tuple.

    Returns None when the tag has no leading numeric version components.
    """
    text = str(tag or '').strip().lower().lstrip('v')
    parts = text.split('-', 1)[0].split('.')
    numbers = []
    for part in parts[:3]:
        if not part.isdigit():
            return None
        numbers.append(int(part))
    return tuple(numbers) or None


def current_version(plugin_dir):
    """Read the installed version from the plugin directory's package.json."""
    try:
        data = json.loads((Path(plugin_dir) / 'package.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    version = str(data.get('version') or '').strip()
    return version or None


def _get_json(url):
    request = urllib.request.Request(url, headers={
        'User-Agent': 'decky-gameser', 'Accept': 'application/vnd.github+json'})
    try:
        with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT) as response:
            return json.loads(response.read().decode('utf-8'))
    except (OSError, ValueError) as error:
        raise ValueError('无法连接 GitHub 检查更新，请检查网络后重试。') from error


def check(plugin_dir):
    """Compare the installed version with the latest GitHub release."""
    current = current_version(plugin_dir)
    release = _get_json(API_URL)
    if not isinstance(release, dict):
        raise ValueError('GitHub 返回了无效的更新信息。')
    tag = str(release.get('tag_name') or '').strip()
    latest = parse_version(tag)
    asset = None
    for candidate in release.get('assets') or []:
        if not isinstance(candidate, dict):
            continue
        url = str(candidate.get('browser_download_url') or '')
        if candidate.get('name') == ASSET_NAME or url.endswith(f'/{ASSET_NAME}'):
            asset = {'name': ASSET_NAME, 'size': candidate.get('size'), 'url': url}
            break
    installed = parse_version(current)
    available = bool(latest and installed and latest > installed and asset)
    return {
        'current': current,
        'latest': tag[1:] if tag.startswith('v') else tag or None,
        'update_available': available,
        'changelog': str(release.get('body') or ''),
        'url': str(release.get('html_url') or ''),
        'published_at': release.get('published_at'),
        'asset': asset,
    }


def _safe_targets(package, plugin_dir):
    """Resolve zip members to plugin-relative targets, rejecting unsafe paths."""
    targets = []
    for member in package.namelist():
        if member.endswith('/'):
            continue
        if not member.startswith(PACKAGE_PREFIX):
            raise ValueError('更新包结构无效。')
        relative = member[len(PACKAGE_PREFIX):]
        path = Path(relative)
        if not relative or path.is_absolute() or '..' in path.parts:
            raise ValueError('更新包结构无效。')
        targets.append((member, plugin_dir / relative))
    if not targets:
        raise ValueError('更新包为空。')
    return targets


def install_package(raw, plugin_dir):
    """Validate and write an update package over the plugin directory.

    Returns {'replaced': int, 'skipped': [relative paths]}. Raises ValueError
    when the package is invalid. Unwritable files are skipped, not fatal.
    """
    plugin_dir = Path(plugin_dir)
    with tempfile.TemporaryDirectory(prefix='gameser-update-') as staging:
        archive_path = Path(staging) / ASSET_NAME
        archive_path.write_bytes(raw)
        with zipfile.ZipFile(archive_path) as package:
            if package.testzip() is not None:
                raise ValueError('更新包校验失败。')
            targets = _safe_targets(package, plugin_dir)
            replaced, skipped = [], []
            for member, target in targets:
                relative = str(target.relative_to(plugin_dir))
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    data = package.read(member)
                    try:
                        # Prefer an atomic same-directory replace; fall back to
                        # in-place writes when the parent directory is not
                        # writable by the plugin user (e.g. root-owned plugin root).
                        temporary = target.parent / f'.{target.name}.gameser-tmp'
                        temporary.write_bytes(data)
                        os.replace(temporary, target)
                    except OSError:
                        with target.open('wb') as handle:
                            handle.write(data)
                except OSError:
                    skipped.append(relative)
                else:
                    replaced.append(relative)
    if not replaced:
        raise ValueError('更新文件全部无法写入，请检查插件目录权限。')
    return {'replaced': len(replaced), 'skipped': skipped}


class UpdateJob:
    """Background apply job with pollable status; one job runs at a time."""

    def __init__(self, plugin_dir):
        self.plugin_dir = Path(plugin_dir)
        self._lock = threading.Lock()
        self._thread = None
        self.state = {'running': False, 'phase': 'idle', 'progress': 0,
                      'detail': '', 'result': None, 'error': None}

    def status(self):
        with self._lock:
            return dict(self.state)

    def start(self):
        """Start the apply job; returns False when one is already running."""
        with self._lock:
            if self.state['running']:
                return False
            self.state.update(running=True, phase='checking', progress=0,
                              detail='', result=None, error=None)
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
            return True

    def _set(self, **values):
        with self._lock:
            self.state.update(values)

    def _run(self):
        try:
            info = check(self.plugin_dir)
            asset = info.get('asset') or {}
            url = asset.get('url')
            if not url:
                raise ValueError('最新版本没有可安装的更新包。')
            raw = self._download(url, asset.get('size'))
            self._set(phase='installing', progress=92, detail='正在安装更新文件…')
            result = install_package(raw, self.plugin_dir)
            result['version'] = info.get('latest')
            self._set(running=False, phase='done', progress=100, result=result, error=None)
        except ValueError as error:
            self._set(running=False, phase='failed', error=str(error))
        except Exception:
            self._set(running=False, phase='failed', error='更新失败，请检查网络与磁盘空间后重试。')

    def _download(self, url, size):
        request = urllib.request.Request(url, headers={'User-Agent': 'decky-gameser'})
        try:
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
                chunks, total = [], 0
                while True:
                    chunk = response.read(262144)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ASSET:
                        raise ValueError('更新包过大。')
                    chunks.append(chunk)
                    if size:
                        self._set(progress=5 + min(85, int(85 * total / size)))
        except ValueError:
            raise
        except (OSError, ValueError):
            raise ValueError('下载更新包失败，请检查网络后重试。') from None
        return b''.join(chunks)