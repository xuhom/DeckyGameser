"""Decky RPC login guidance and bounded checks via configured provider CLIs."""

import json
import os
import re
from pathlib import Path

from gameser_cloud import run_cli


_VERSIONS = {
    'baidu': re.compile(r'BaiduPCS-Go version v?4\.0\.2(?:-dev)?'),
    # Official Quark 1.0.26 distribution prints its build suffix as part of --version.
    'quark': re.compile(r'1\.0\.26-b8b542bf'),
}
_MANUAL = {
    'baidu': ('In Desktop Mode, open Konsole as the same ordinary user and use the configured '
              'dedicated Baidu profile. Follow the normal BaiduPCS-Go interactive login prompts '
              'if available, then return here and refresh status.'),
    'quark': ('Use the official Quark CLI under the same ordinary user in an environment Quark '
              'supports. Follow its normal browser authorization steps, then return here and '
              'refresh status. If Quark rejects the environment, login is unavailable here.'),
}
_MESSAGES = {
    'not_configured': 'Configure the provider CLI and required profile in settings first.',
    'not_signed_in': 'No signed-in provider account was reported.',
    'profile_detected': 'A local Baidu profile is selected. Online authorization has not been verified.',
    'signed_in': 'The provider confirmed authorization.',
    'unavailable': 'Could not verify provider status. Check the CLI, environment, and network.',
    'unsupported_version': 'This CLI version is unsupported. Use the provider version documented for this plugin.',
}


def _result(provider, state):
    return {'provider': provider, 'state': state,
            'message': _MANUAL[provider] if state == 'manual_required' else _MESSAGES[state]}


def _client(provider, settings):
    if not isinstance(provider, str) or provider not in _VERSIONS:
        raise ValueError('Unsupported login provider.')
    executable = settings.get(f'{provider}_cli_path')
    config = settings.get('baidu_config_dir')
    if (not isinstance(executable, str) or not Path(executable).is_absolute()
            or provider == 'baidu' and (not isinstance(config, str) or not Path(config).is_absolute()
                                        or not Path(config).is_dir())):
        return None, 'not_configured'

    env = {key: value for key, value in (settings.get('_cloud_env') or {}).items()
           if key in ('HOME', 'PATH', 'LANG', 'XDG_CONFIG_HOME')}
    identity = settings.get('_cloud_identity')
    if not Path(env.get('HOME', '')).is_absolute() or not env.get('PATH') or (os.geteuid() == 0 and not identity):
        return None, 'unavailable'
    if provider == 'baidu':
        env['BAIDUPCS_GO_CONFIG_DIR'] = config

    def call(command):
        return run_cli([executable, command], lambda: None, cwd=env['HOME'],
                       env=env, identity=identity, timeout=10)

    try:
        actual = call('--version').strip()
    except (OSError, ValueError):
        return None, 'unavailable'
    if not _VERSIONS[provider].fullmatch(actual):
        return None, 'unsupported_version'
    return call, None


def _quark_status(output):
    rows = []
    for line in output.splitlines():
        if line.strip():
            data = json.loads(line)
            if isinstance(data, dict) and data.get('type') == 'result':
                rows.append(data)
    if len(rows) == 1 and type(rows[0].get('code')) is int:
        row = rows[0]
        if row.get('action') == 'get-user-info' and row['code'] == 0 and isinstance(row.get('data'), dict):
            return 'signed_in'
        if row.get('action') == 'not_authenticated' and row['code'] == -1408:
            return 'not_signed_in'
    return 'unavailable'


def provider_login_status(provider, settings):
    call, error = _client(provider, settings)
    if error:
        return _result(provider, error)
    try:
        if provider == 'quark':
            state = _quark_status(call('get-user-info'))
        else:
            rows = re.findall(r'^当前帐号 uid: (0|[1-9][0-9]*), 用户名: ', call('who'), re.M)
            state = ('not_signed_in' if rows[0] == '0' else 'profile_detected') if len(rows) == 1 else 'unavailable'
    except (OSError, ValueError, RecursionError):
        state = 'unavailable'
    return _result(provider, state)


def start_provider_login(provider, settings):
    """Hand off authorization to the provider, not to the privileged Decky process."""
    _, error = _client(provider, settings)
    if error in ('not_configured', 'unsupported_version'):
        return _result(provider, error)
    return _result(provider, 'manual_required')
