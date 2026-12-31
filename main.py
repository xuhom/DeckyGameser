import asyncio
import os
from pathlib import Path

import decky
from gameser_art import artwork
from gameser_cloud import cloud_job
from gameser_queue import Queue
from gameser_rom import download_rom
from gameser_settings import Settings
from gameser_shares import resolve_share
from gameser_sources import _GIB, _limit, download_and_extract, _parts_for_job
from gameser_web import Web


def download_job(job, stage, progress, check, settings):
    if 'share_url' in job:
        check()
        provider = job['provider']
        cache = Path(settings['download_dir'])
        client = None
        if provider == 'baidu' and settings.get('baidu_cli_path') and settings.get('baidu_config_dir'):
            from gameser_baidu import download_baidu
            client = download_baidu
        elif provider == 'quark' and settings.get('quark_cli_path'):
            from gameser_quark import download_quark
            client = download_quark
        if client is None:
            progress(0, 'Resolving cloud share')
            files = resolve_share(job['share_url'], job['access_code'], job['kind'], settings)
            job = dict(job, provider='direct', volumes=files)
        else:
            spool = cache / 'provider-files'
            for folder in (cache, spool):
                if folder.is_symlink():
                    raise ValueError('Invalid private cloud download directory.')
                folder.mkdir(exist_ok=True, mode=0o700)
                if folder.stat().st_mode & 0o077 or folder.stat().st_uid != os.geteuid():
                    raise ValueError('Cloud download directory must be private.')
            if provider == 'baidu':
                progress(0, '正在转存并核对百度网盘文件')
                settings = dict(settings, _download_progress=progress)
            else:
                progress(0, 'Transferring and downloading authorized cloud share')
            def stream_parts(paths, fetch):
                candidate = dict(job, local_paths=list(paths))
                try:
                    _, kind = _parts_for_job(candidate)
                except ValueError:
                    return False
                if kind not in ('.zip', '.tar', '.tgz', '.tar.gz', '.rar', 'raw'):
                    return False
                download_and_extract(candidate, stage, progress, check,
                                     dict(settings, local_root=str(spool), _fetch_part=fetch))
                return True

            if job.get('kind') != 'rom':
                settings = dict(settings, _stream_parts=stream_parts)
            if client(job, spool, check, settings) is True:
                return
            check()
            job = cloud_job(job, spool, _limit(settings, 'max_download_bytes', 256 * _GIB))
            settings = dict(settings, local_root=str(spool))
            if provider == 'baidu':
                report = progress
                report(79, '下载完成，正在处理本地文件')

                def progress(percent, detail):
                    if percent >= 80:
                        report(percent, detail)
        check()
    operation = download_rom if job.get('kind') == 'rom' else download_and_extract
    operation(job, stage, progress, check, settings)


class Plugin:
    queue = None
    web = None

    async def _main(self):
        directory = Path(decky.DECKY_PLUGIN_SETTINGS_DIR)
        home = Path(decky.DECKY_USER_HOME)
        self.queue = Queue(Path(decky.DECKY_PLUGIN_RUNTIME_DIR), home, decky.DECKY_USER, {}, download_job)
        self.config = Settings(directory / 'config.json', home, self.queue.root)
        self.settings = self.queue.settings = self.config.data
        self.settings['_cloud_env'] = dict(HOME=str(home), PATH='/usr/bin:/bin',
                                           LANG='C.UTF-8', XDG_CONFIG_HOME=str(home / '.config'))
        try:
            self.web = Web(self.queue, Path(decky.DECKY_PLUGIN_DIR), self.settings['web_port'],
                           self.settings['web_host'], self.config)
        except (OSError, ValueError):
            decky.logger.warning('Gameser WebUI unavailable; check web_port configuration')

    async def _unload(self):
        if self.web:
            await self.web.close()
        if self.queue:
            await self.queue.close()

    async def list_jobs(self):
        return self.queue.list()

    async def add_job(self, payload):
        return self.queue.add(payload)

    async def get_settings(self):
        return self.config.public()

    async def get_provider_login_status(self, provider):
        from gameser_login import provider_login_status
        return await asyncio.to_thread(provider_login_status, provider, dict(self.settings))

    async def start_provider_login(self, provider):
        from gameser_login import start_provider_login
        return await asyncio.to_thread(start_provider_login, provider, dict(self.settings))

    async def save_settings(self, payload):
        result = self.config.update(payload)
        if self.web and 'web_access_token' in payload:
            self.web.refresh_token()
        return result

    async def job_action(self, ident, action):
        return self.queue.action(ident, action)

    async def web_access(self):
        if not self.web:
            return None
        return {'address': f'http://127.0.0.1:{self.web.port}/', 'token': self.web.token}

    async def next_steam_job(self):
        return self.queue.claim()

    async def steam_begin_create(self, ident):
        return self.queue.steam_begin_create(ident)

    async def steam_created(self, ident, app_id):
        self.queue.steam_created(ident, app_id)

    async def steam_artwork(self, ident):
        item = self.queue.active_claim(ident)
        try:
            return await asyncio.wait_for(asyncio.to_thread(artwork, item['name'], item['steamgriddb_id'],
                                          self.settings.get('steamgriddb_api_key'), steam_id=item.get('steam_store_id')), timeout=45)
        except (OSError, ValueError, TimeoutError, TypeError):
            return []

    async def steam_finished(self, ident, warnings):
        self.queue.steam_finished(ident, warnings)

    async def steam_failed(self, ident, detail):
        self.queue.steam_failed(ident, detail)

    async def steam_deleted(self, ident):
        self.queue.steam_deleted(ident)

    async def steam_release(self):
        if self.queue.claimed:
            self.queue.steam_failed(self.queue.claimed, 'Steam 操作中断，请在 Decky 中重试。')
