"""One-click installation of provider CLIs and WebUI login authorization.

Baidu uses the Apache-2.0 BaiduPCS-Go release archive (pinned version, SHA-256
verified). The official Quark CLI is proprietary and is never bundled: it is
downloaded at install time from the provider's own signed configuration
endpoint, exactly like the vendor's install script. Neither client's license
permits redistribution, so the plugin only fetches them from official sources.
"""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

from gameser_cloud import run_cli
from gameser_login import provider_login_status

BAIDU_VERSION = 'v4.0.2'
BAIDU_ZIP_URL = (f'https://github.com/qjfoidnh/BaiduPCS-Go/releases/download/{BAIDU_VERSION}/'
                 f'BaiduPCS-Go-{BAIDU_VERSION}-linux-amd64.zip')
BAIDU_ZIP_SHA256 = 'b5f51388b510433668ca22fa5a1cb8840fb4d9725c5edc830554645010a62339'
BAIDU_BINARY = f'BaiduPCS-Go-{BAIDU_VERSION}-linux-amd64/BaiduPCS-Go'
BAIDU_CONFIG_DIR = '.config/decky-gameser-baidu'
QUARK_CONFIG_URL = 'https://open-api-drive.quark.cn/agent/v1/skill_config'
QUARK_HOST = 'pdds.quark.cn'
QUARK_HOME = '.quarkclouddrive'
MAX_TOOL_BYTES = 64 * 1024 * 1024
PROVIDERS = ('baidu', 'quark')

_installs = {}
_install_locks = {provider: threading.Lock() for provider in PROVIDERS}
_login_state = {'state': 'idle', 'detail': '', 'lines': [], 'urls': []}
_login_lock = threading.Lock()


def _fetch(url, limit=MAX_TOOL_BYTES):
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.netloc:
        raise ValueError('Tool downloads must use HTTPS.')
    data = bytearray()
    with urlopen(url, timeout=60) as response:
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError('Tool download exceeds the byte limit.')
    return bytes(data)


def _bin_dir(home):
    return Path(home) / '.local' / 'bin'


def _write_executable(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        handle.write(source)
        handle.flush()
        os.fsync(handle.fileno())
        temporary = handle.name
    os.chmod(temporary, 0o755)
    os.replace(temporary, target)


def _node_executable():
    candidates = [shutil.which('node'), '/usr/bin/node', '/usr/local/bin/node']
    for candidate in candidates:
        if not candidate or not Path(candidate).is_absolute() or not Path(candidate).is_file():
            continue
        try:
            result = subprocess.run([candidate, '--version'], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        match = re.fullmatch(rb'v(\d+)\..*', result.stdout.strip())
        if result.returncode == 0 and match and int(match.group(1)) >= 16:
            return candidate
    raise ValueError('Node.js 16 or newer is required for the Quark CLI; install Node.js first.')


def install_baidu(settings, home, save, report=None):
    report = report or (lambda detail: None)
    report(f'Downloading BaiduPCS-Go {BAIDU_VERSION}…')
    data = _fetch(BAIDU_ZIP_URL)
    if hashlib.sha256(data).hexdigest() != BAIDU_ZIP_SHA256:
        raise ValueError('BaiduPCS-Go archive failed its SHA-256 check.')
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo(BAIDU_BINARY)
        if info.file_size > MAX_TOOL_BYTES:
            raise ValueError('BaiduPCS-Go archive entry exceeds the byte limit.')
        payload = archive.read(BAIDU_BINARY)
    target = _bin_dir(home) / 'BaiduPCS-Go'
    report('Installing…')
    _write_executable(payload, target)
    config = Path(home) / BAIDU_CONFIG_DIR
    config.mkdir(parents=True, exist_ok=True)
    os.chmod(config, 0o700)
    save({'baidu_cli_path': str(target), 'baidu_config_dir': str(config)})
    return f'BaiduPCS-Go {BAIDU_VERSION} installed.'


def install_quark(settings, home, save, report=None):
    report = report or (lambda detail: None)
    report('Checking Node.js…')
    node = _node_executable()
    report('Reading the Quark CLI configuration…')
    config = json.loads(_fetch(QUARK_CONFIG_URL + '?req_id=' + str(int(time.time()))))
    info = config.get('data', {}).get('config', {}) if isinstance(config, dict) else {}
    url = info.get('qkPan')
    version = info.get('qkPanVersion')
    parts = urlsplit(url) if isinstance(url, str) else urlsplit('')
    if (parts.scheme != 'https' or parts.netloc != QUARK_HOST
            or not isinstance(version, str) or not re.fullmatch(r'\d+\.\d+\.\d+', version)):
        raise ValueError('Unexpected Quark CLI download configuration.')
    report(f'Downloading Quark CLI {version}…')
    data = _fetch(url)
    base = Path(home) / QUARK_HOME
    scripts = base / 'scripts'
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = [name for name in archive.namelist()
                   if re.fullmatch(r'scripts/[A-Za-z0-9._-]+\.cjs', name)]
        if not members or sum(archive.getinfo(name).file_size for name in members) > MAX_TOOL_BYTES:
            raise ValueError('Quark CLI archive is missing its scripts or exceeds the byte limit.')
        for name in members:
            target = scripts / Path(name).name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(name))
    wrapper = _bin_dir(home) / 'quarkclouddrive'
    _write_executable(f'#!/bin/sh\nexec {node} {scripts / "quark-drive.cjs"} "$@"\n'.encode(), wrapper)
    save({'quark_cli_path': str(wrapper)})
    return f'Quark CLI {version} installed.'


_INSTALLERS = {'baidu': install_baidu, 'quark': install_quark}


def start_install(provider, settings, home, save):
    if provider not in PROVIDERS:
        raise ValueError('Unsupported cloud provider.')
    with _install_locks[provider]:
        job = _installs.get(provider)
        if job and job['state'] == 'running':
            raise ValueError(f'{provider} installation is already running.')
        job = {'state': 'running', 'detail': ''}
        _installs[provider] = job

    def worker():
        try:
            detail = _INSTALLERS[provider](settings, home, save, report=lambda d: job.update(detail=d))
            job.update(state='done', detail=detail)
        except Exception as error:  # noqa: BLE001 - any installer failure is reported to the UI
            job.update(state='error', detail=str(error)[:400])

    threading.Thread(target=worker, daemon=True).start()


def install_status(provider):
    job = _installs.get(provider)
    return dict(job) if job else {'state': 'idle', 'detail': ''}


def _cli_path(settings, provider):
    key = 'baidu_cli_path' if provider == 'baidu' else 'quark_cli_path'
    value = settings.get(key)
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f'Install the {provider} CLI first (cloud tools panel).')
    return value


def _cloud_env(settings):
    return {key: value for key, value in (settings.get('_cloud_env') or {}).items()
            if key in ('HOME', 'PATH', 'LANG', 'XDG_CONFIG_HOME')}


def _clean_secret(value, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError('Invalid login credentials.')
    return value.strip()


def login_baidu(settings, payload):
    payload = payload if isinstance(payload, dict) else {}
    cli = _cli_path(settings, 'baidu')
    config = settings.get('baidu_config_dir')
    if not isinstance(config, str) or not Path(config).is_absolute() or not Path(config).is_dir():
        raise ValueError('Install the Baidu CLI first (cloud tools panel).')
    cookies = payload.get('cookies')
    bduss = payload.get('bduss')
    stoken = payload.get('stoken')
    if cookies:
        argv = [cli, 'login', '-cookies=' + _clean_secret(cookies, 8192)]
    elif bduss and stoken:
        argv = [cli, 'login', '-bduss=' + _clean_secret(bduss, 4096),
                '-stoken=' + _clean_secret(stoken, 4096)]
    else:
        raise ValueError('Provide BDUSS and STOKEN, or the full cookie string.')
    env = _cloud_env(settings)
    env['BAIDUPCS_GO_CONFIG_DIR'] = config
    cwd = env.get('HOME') or '/'
    identity = settings.get('_cloud_identity')
    try:
        run_cli(argv, lambda: None, cwd=cwd, env=env, identity=identity, timeout=50)
        output = run_cli([cli, 'who'], lambda: None, cwd=cwd, env=env, identity=identity, timeout=30)
    except ValueError:
        raise ValueError('Baidu login failed. Check the credentials and retry.') from None
    rows = re.findall(r'^当前帐号 uid: (0|[1-9][0-9]*), 用户名: ', output, re.M)
    if len(rows) != 1 or rows[0] == '0':
        raise ValueError('Baidu login could not be confirmed. Check the credentials and retry.')
    return {'ok': True, 'state': 'signed_in'}


def start_quark_login(settings, payload):
    payload = payload if isinstance(payload, dict) else {}
    cli = _cli_path(settings, 'quark')
    token = payload.get('token')
    argv = [cli, 'login']
    if token:
        argv += ['--token', _clean_secret(token, 512)]
    env = _cloud_env(settings)
    cwd = env.get('HOME') or '/'
    identity = settings.get('_cloud_identity')
    with _login_lock:
        if _login_state['state'] == 'running':
            raise ValueError('Quark login is already running.')
        _login_state.update(state='running', detail='', lines=[], urls=[])

    def worker():
        lines = []
        urls = []

        def monitor(row):
            if row is None:
                return True
            if len(lines) < 60:
                lines.append(row[:400])
            for found in re.findall(r'https://[^\s"\'<>]+', row):
                found = found.rstrip('),.;')
                if found not in urls and len(urls) < 8:
                    urls.append(found)
            return True

        def snapshot(**fields):
            with _login_lock:
                _login_state.update(detail=fields.pop('detail', ''), lines=list(lines), urls=list(urls), **fields)

        try:
            run_cli(argv, lambda: None, cwd=cwd, env=env, identity=identity, timeout=300, monitor=monitor)
            status = provider_login_status('quark', settings)
            snapshot(state='done' if status['state'] == 'signed_in' else 'failed',
                     detail=status['message'])
        except ValueError:
            snapshot(state='failed', detail='Quark login failed or timed out.')

    threading.Thread(target=worker, daemon=True).start()


def quark_login_status():
    with _login_lock:
        return dict(_login_state)


def tool_status(provider, settings):
    if provider not in PROVIDERS:
        raise ValueError('Unsupported cloud provider.')
    keys = ('baidu_cli_path', 'baidu_config_dir') if provider == 'baidu' else ('quark_cli_path',)
    paths = {key: settings.get(key) for key in keys}
    installed = all(isinstance(value, str) and value and Path(value).is_absolute() and Path(value).exists()
                    for value in paths.values())
    login = (provider_login_status(provider, settings) if installed
             else {'provider': provider, 'state': 'not_configured',
                   'message': 'The provider CLI is not installed yet.'})
    return {'installed': installed, 'paths': paths, 'login': login}
