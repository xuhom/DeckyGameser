import json
import re
from pathlib import Path

from gameser_queue import atomic_json, default_download_root
from gameser_shares import validate_resolver_url


DEFAULTS = dict(game_root='', rom_root='', download_root='', web_host='127.0.0.1', web_port=8097,
                language='zh-CN', default_launch_options='',
                share_resolver_url='', share_resolver_token='', steamgriddb_api_key='', archive_passwords=[],
                web_access_token='', baidu_cli_path='', baidu_config_dir='', quark_cli_path='')
SECRET = {'share_resolver_token', 'steamgriddb_api_key', 'archive_passwords', 'web_access_token'}


class Settings:
    def __init__(self, path, home, allowed_root):
        self.path, self.home, self.allowed_root = path, home, allowed_root
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.with_suffix('.tmp').unlink(missing_ok=True)
        self.data = {}
        raw = json.loads(path.read_text(encoding='utf-8')) if path.is_file() and not path.is_symlink() else {}
        if not isinstance(raw, dict) or path.is_symlink():
            raise ValueError('Invalid plugin configuration.')
        legacy = {key for key in ('openlist_mount', 'openlist_url') if key in raw}
        for key in legacy:
            raw.pop(key)
        self.data.update({**DEFAULTS, **raw, **self.validate({k: v for k, v in raw.items() if k in DEFAULTS})})
        if path.exists():
            path.chmod(0o600)
        if legacy:
            atomic_json(path, raw)

    def validate(self, values):
        if not isinstance(values, dict) or values.keys() - DEFAULTS.keys():
            raise ValueError('Unknown or invalid setting.')
        cleaned = {}
        for key, value in values.items():
            if key == 'web_port':
                if type(value) is not int or not 1 <= value <= 65535:
                    raise ValueError('Web port must be between 1 and 65535.')
            elif key == 'archive_passwords':
                if not isinstance(value, list) or len(value) > 16 or not all(isinstance(v, str) and 0 < len(v) <= 512
                      and not any(c in v for c in '\x00\r\n') for v in value):
                    raise ValueError('Use up to 16 passwords, without line breaks or NUL.')
                value = list(dict.fromkeys(value))
            else:
                if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in value):
                    raise ValueError(f'Invalid setting: {key}.')
                value = value.strip()
                if key == 'web_host' and value not in ('127.0.0.1', '0.0.0.0'):
                    raise ValueError('Unsupported listen address.')
                if key == 'language' and value not in ('zh-CN', 'zh-TW', 'en'):
                    raise ValueError('Unsupported language.')
                if value and key in ('game_root', 'rom_root', 'download_root'):
                    value = str(self.allowed_root(value))
                if value and key == 'share_resolver_url':
                    validate_resolver_url(value)
                if value and key == 'web_access_token' and not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', value):
                    raise ValueError('WebUI token must use 16–128 letters, digits, hyphens, or underscores.')
                if key in SECRET and any(ord(c) < 33 or ord(c) > 126 for c in value):
                    raise ValueError(f'Invalid credential: {key}.')
            cleaned[key] = value
        return cleaned

    def update(self, values):
        merged = {**self.data, **self.validate(values)}
        atomic_json(self.path, {key: value for key, value in merged.items() if not key.startswith('_')})
        self.data.update(merged)
        return self.public()

    def public(self, editable=True):
        output = {key: self.data[key] for key in DEFAULTS.keys() - SECRET}
        output.update(editable=editable, game_root=self.data['game_root'] or str(self.home / 'Games' / 'DeckyGameser'),
                      download_root=self.data['download_root'] or str(default_download_root(self.home)),
                      rom_root=self.data['rom_root'] or str(self.home / 'Emulation' / 'roms' / 'switch'),
                      archive_password_count=len(self.data['archive_passwords']),
                      cloud_clients=[provider for provider, keys in {
                          'baidu': ('baidu_cli_path', 'baidu_config_dir'), 'quark': ('quark_cli_path',),
                      }.items() if all(self.data.get(key) for key in keys)],
                      steamgriddb_configured=bool(self.data['steamgriddb_api_key']),
                      share_resolver_configured=bool(self.data['share_resolver_url']),
                      share_resolver_token_configured=bool(self.data['share_resolver_token']),
                      web_access_token_configured=bool(self.data['web_access_token']))
        if not editable:
            output.update(share_resolver_url='', default_launch_options='')
        return output
