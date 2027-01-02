import asyncio
import json
import os
import re
import shutil
import stat
import threading
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from gameser_layout import align_update_source, check_entry, merge_update, prepare_install
from gameser_shares import share_provider

PUBLIC = ('id', 'name', 'provider', 'kind', 'status', 'progress', 'detail', 'warning', 'executable', 'steam_blocked',
          'steam_app_id', 'genre', 'input_mode', 'proton', 'executable_candidates', 'mode', 'target', 'match_threshold')
PRIVATE_SOURCE = ('url', 'password', 'volumes', 'share_url', 'access_code')

# Job ids: new tasks use a per-day sequence "yyyyMMdd-n" (easy to find folders by date);
# legacy hex ids stay valid so existing installations keep working.
JOB_ID = r'(?:[0-9]{8}-[1-9][0-9]*|[a-f0-9]{32})'
JOB_ID_RE = re.compile(JOB_ID)


def default_download_root(home):
    return home / '.cache' / 'decky-gameser' / 'downloads'


def classify(url):
    parts = urlsplit(url)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.port not in (None, 443) or '\\' in url):
        raise ValueError('请输入不含登录凭据的 HTTPS 链接。')
    return share_provider(url) or 'direct'


def text(data, key, default='', limit=512):
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f'字段无效：{key}')
    return value.strip()


def relative(value):
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or '..' in path.parts or '\\' in value:
        raise ValueError('请输入安全的相对路径。')
    return str(path)


def atomic_json(path, value):
    tmp = path.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump(value, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


class Interrupted(Exception):
    pass


class Queue:
    def __init__(self, state, home, user, settings, extractor):
        self.state = state
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.file = state / 'jobs.json'
        self.file.with_suffix('.tmp').unlink(missing_ok=True)
        self.home = home.resolve()
        self.media = Path('/run/media') / user
        self.settings = settings
        self.extractor = extractor
        self.items = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.tasks, self.flags = {}, {}
        self.worker = asyncio.Semaphore(1)
        self.claimed = None
        for item in self.items.values():
            if item.pop('mount_path', None) is not None and item['status'] in (
                    'queued', 'paused', 'downloading', 'extracting', 'failed', 'pausing'):
                item.update(status='stopped', detail='旧版挂载来源已移除，请用原分享链接创建新任务。')
                for key in PRIVATE_SOURCE:
                    item.pop(key, None)
            if item['status'] == 'stopping':
                item.update(status='stopped', detail='已停止。可删除任务以清理残留文件。')
                for key in PRIVATE_SOURCE:
                    item.pop(key, None)
            elif item['status'] in ('queued', 'downloading', 'extracting', 'pausing'):
                item.update(status='paused', detail='服务已重启，可继续安装。')
            elif item['status'] == 'configuring':
                item.update(status='awaiting_steam', detail='等待 Steam 恢复注册。')
        self.save()

    def save(self):
        atomic_json(self.file, self.items)

    @staticmethod
    def public(item):
        return {key: item[key] for key in PUBLIC if key in item}

    def list(self):
        return [self.public(item) for item in reversed(list(self.items.values()))]

    def root(self, value, kind='game'):
        default = self.home / ('Emulation/roms/switch' if kind == 'rom' else 'Games/DeckyGameser')
        candidate = Path(value or self.settings.get('rom_root' if kind == 'rom' else 'game_root') or default)
        if not candidate.is_absolute():
            raise ValueError('游戏目录必须是绝对路径。')
        path = candidate.resolve()
        if path in (self.home, self.media) or not (path.is_relative_to(self.home) or
                path.is_relative_to(self.media)) or path.is_relative_to(self.state.resolve()):
            raise ValueError('游戏目录必须是用户主目录或 /run/media/<用户> 下的专用子目录。')
        return path

    def update_target(self, value):
        """Validate an existing game directory that a merge update may write into."""
        if not value:
            raise ValueError('请填写目标游戏目录。')
        candidate = Path(value)
        if not candidate.is_absolute():
            raise ValueError('目标游戏目录必须是绝对路径。')
        if candidate.is_symlink():
            raise ValueError('目标游戏目录不得是符号链接。')
        path = candidate.resolve()
        if path in (self.home, self.media) or not (path.is_relative_to(self.home) or
                path.is_relative_to(self.media)) or path.is_relative_to(self.state.resolve()):
            raise ValueError('目标游戏目录必须是用户主目录或 /run/media/<用户> 下的专用子目录。')
        if not path.is_dir():
            raise ValueError('目标游戏目录不存在。')
        cache = self.download_root()
        if path.is_relative_to(cache) or cache.is_relative_to(path):
            raise ValueError('目标游戏目录不得与下载缓存目录重叠。')
        return path

    def paths(self, item):
        if item.get('mode') == 'update':
            value = item.get('target', '')
            if not isinstance(value, str) or not value:
                raise ValueError('更新任务缺少目标游戏目录。')
            target = Path(value)
            if not target.is_absolute() or target.is_symlink() or not target.is_dir():
                raise ValueError('目标游戏目录不存在或无效，更新已取消。')
            if not JOB_ID_RE.fullmatch(item['id']):
                raise ValueError('受管目录发生变化，已拒绝操作。')
            cache_root = self.download_root(item.get('download_root', ''))
            if item.get('download_root') and str(cache_root) != item['download_root']:
                raise ValueError('下载临时目录发生变化，已拒绝操作。')
            downloads = cache_root / ('.gameser-download-' + item['id'])
            if downloads.is_relative_to(target) or target.is_relative_to(downloads):
                raise ValueError('下载缓存不得与游戏目录重叠。')
            # Update jobs never own a staging directory; this path is never created.
            return target, cache_root / ('.gameser-stage-' + item['id']), downloads
        root = self.root(item['root'])
        if str(root) != item['root'] or not JOB_ID_RE.fullmatch(item['id']):
            raise ValueError('受管目录发生变化，已拒绝操作。')
        cache_root = self.download_root(item.get('download_root', ''))
        if item.get('download_root') and str(cache_root) != item['download_root']:
            raise ValueError('下载临时目录发生变化，已拒绝操作。')
        paths = (root / ('gameser-' + item['id']), root / ('.gameser-part-' + item['id']),
                 cache_root / ('.gameser-download-' + item['id']))
        if any(paths[2].is_relative_to(path) or path.is_relative_to(paths[2]) for path in paths[:2]):
            raise ValueError('下载缓存不得与游戏目录或解压目录重叠。')
        if any(path.is_symlink() for path in paths):
            raise ValueError('受管目录不得是符号链接。')
        return paths

    def next_id(self, root):
        day = datetime.now().strftime('%Y%m%d')
        used = set()
        for key in self.items:
            match = re.fullmatch(re.escape(day) + r'-([1-9][0-9]*)', key)
            if match:
                used.add(match.group(1))
        try:
            entries = os.listdir(root)
        except OSError:
            entries = []
        for name in entries:
            match = re.fullmatch(re.escape(('gameser-' if not name.startswith('.') else '.gameser-part-') + day)
                                 + r'-([1-9][0-9]*)', name)
            if match:
                used.add(match.group(1))
        seq = 1
        while str(seq) in used:
            seq += 1
        return f'{day}-{seq}'

    def download_root(self, value=''):
        return self.root(value or self.settings.get('download_root') or str(default_download_root(self.home)))

    @staticmethod
    def prepare_cache(path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.mkdir(exist_ok=True, mode=0o700)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise ValueError('下载临时目录无法创建私有缓存，请选择主目录下支持 Linux 文件权限的位置。')

    @staticmethod
    def discard_cache(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise ValueError('拒绝清理非私有的下载缓存。')
        Queue.discard(path)

    def cleanup_downloads(self, item, final, downloads):
        self.discard_cache(downloads)
        if item.get('legacy_download', 'download_root' not in item):
            legacy = final.parent / downloads.name
            if legacy != downloads:
                try:
                    self.discard_cache(legacy)
                except ValueError:
                    # Older installs on NTFS may have left an empty, non-private folder.
                    # Never recursively delete content that failed the ownership check.
                    if legacy.is_symlink():
                        raise
                    legacy.rmdir()

    def add(self, data):
        if not isinstance(data, dict) or len(self.items) >= 500:
            raise ValueError('请求无效或任务数量已达上限。')
        job_mode = text(data, 'mode', 'install')
        if job_mode not in ('install', 'update'):
            raise ValueError('任务模式无效。')
        name = text(data, 'name', limit=160)
        links = data.get('links')
        links_ok = isinstance(links, list) and 1 <= len(links) <= 128 and all(
            isinstance(url, str) and 1 <= len(url) <= 4096 and not any(c.isspace() for c in url) for url in links)
        if not links_ok or (job_mode == 'install' and not name):
            raise ValueError('请填写游戏名和有效链接（每行一个）。' if job_mode == 'install'
                             else '请填写有效链接（每行一个）。')
        provider = classify(links[0])
        if any(classify(link) != provider for link in links):
            raise ValueError('同一任务不能混用来源。')
        kind = text(data, 'kind', 'game')
        if kind not in ('game', 'rom'):
            raise ValueError('Unsupported job kind.')
        root = self.root(text(data, 'game_root'), kind)
        target = None
        match_threshold = 0.8
        if job_mode == 'update':
            if kind != 'game':
                raise ValueError('更新仅支持 PC 游戏。')
            target = self.update_target(text(data, 'target', limit=4096))
            if not name:
                name = target.name
            threshold = data.get('match_threshold', 0.8)
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) \
                    or not 0.5 <= threshold <= 0.95:
                raise ValueError('匹配度阈值必须在 0.5 到 0.95 之间。')
            match_threshold = float(threshold)
        password = data.get('archive_password', '')
        if not isinstance(password, str) or len(password) > 512 or '\x00' in password:
            raise ValueError('压缩包密码无效。')
        if job_mode == 'update':
            item = dict(id=self.next_id(root), name=name, provider=provider, root=str(root), status='queued',
                        kind=kind, mode='update', target=str(target), legacy_download=False, direct_install=True,
                        progress=0, detail='等待更新', warning='', password=password,
                        match_threshold=match_threshold)
        else:
            entrypoint = text(data, 'entrypoint')
            if entrypoint:
                entrypoint = relative(entrypoint)
            mode = text(data, 'input_mode', 'auto')
            proton = text(data, 'proton', 'auto', limit=128) or 'none'
            if proton and not re.fullmatch(r'[A-Za-z0-9_.+-]+', proton):
                raise ValueError('Proton 兼容工具 ID 无效。')
            if mode not in ('auto', 'gamepad', 'keyboard'):
                raise ValueError('输入模式无效。')
            gid = data.get('steamgriddb_id')
            sid = data.get('steam_store_id')
            if sid is not None and (type(sid) is not int or not 1 <= sid <= 2**31-1 or gid is not None):
                raise ValueError('请只指定一个有效的 Steam AppID 或 SteamGridDB ID。')
            if gid is not None and (type(gid) is not int or not 1 <= gid <= 2**31-1):
                raise ValueError('SteamGridDB 游戏 ID 无效。')
            item = dict(id=self.next_id(root), name=name, provider=provider, root=str(root), status='queued',
                        kind=kind, mode='install', legacy_download=False, direct_install=True,
                        progress=0, detail='等待安装', warning='', steam_app_id=0, executable='',
                        entrypoint=entrypoint, input_mode=mode, genre=text(data, 'genre', limit=128),
                        proton=proton, steamgriddb_id=gid, steam_store_id=sid, password=password)
        if provider == 'direct':
            if len(links) == 1:
                item['url'] = links[0]
            else:
                item['volumes'] = [{'name': unquote(urlsplit(link).path.rsplit('/', 1)[-1]), 'url': link}
                                   for link in links]
        elif (self.settings.get('share_resolver_url') or
                (provider == 'baidu' and self.settings.get('baidu_cli_path') and self.settings.get('baidu_config_dir')) or
                (provider == 'quark' and self.settings.get('quark_cli_path'))):
            if len(links) != 1:
                raise ValueError('Enter one share URL per task; the resolver supplies volume URLs.')
            item.update(share_url=links[0], access_code=text(data, 'access_code', limit=128))
        else:
            raise ValueError('请先配置该网盘的客户端或分享解析服务。')
        self.items[item['id']] = item
        self.save()
        self.start(item)
        return self.public(item)

    def start(self, item):
        ident = item['id']
        self.flags[ident] = threading.Event()
        task = self.tasks[ident] = asyncio.create_task(self.run(item, self.flags[ident]))
        task.add_done_callback(lambda done: self.finished(ident, done))

    def finished(self, ident, task):
        if self.tasks.get(ident) is task:
            self.tasks.pop(ident, None)
            self.flags.pop(ident, None)
        # The runner records user-visible failures; don't emit network URLs via task exceptions.
        if not task.cancelled():
            task.exception()

    @staticmethod
    def discard(path):
        if path.is_symlink():
            raise ValueError('拒绝清理符号链接目录。')
        if path.exists():
            shutil.rmtree(path)

    @staticmethod
    def output_identity(path):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('游戏任务目录不是当前用户拥有的普通目录。')
        return [info.st_dev, info.st_ino]

    @classmethod
    def verify_output(cls, item, final):
        current = cls.output_identity(final)
        if current != item.get('output_identity'):
            raise ValueError('游戏任务目录已被替换，已拒绝操作。')

    def discard_partial(self, item, final, stage):
        if item.get('mode') == 'update':
            # Staging lives inside the download cache and belongs to this task;
            # the user's game directory is never rolled back or deleted.
            try:
                self.discard(stage)
            except (OSError, ValueError):
                pass
            return
        if not item.get('direct_install'):
            # Only pre-upgrade tasks ever used the sibling staging path.
            self.discard(stage)
        elif item.get('output_identity') and not item.get('pending_entry') and not item.get('executable'):
            if final.exists():
                self.verify_output(item, final)
                self.discard(final)
            item.pop('output_identity', None)

    @staticmethod
    def rom_entry(item, stage):
        entries = list(stage.iterdir())
        if len(entries) != 1 or entries[0].is_symlink() or not entries[0].is_file():
            raise ValueError('Expected exactly one Switch ROM file.')
        return entries[0].name

    async def run(self, item, flag):
        details = {'pausing': ('paused', '已暂停，可继续安装。'),
                   'stopping': ('stopped', '已停止。')}
        update = item.get('mode') == 'update'
        paths = None
        try:
            async with self.worker:
                def check():
                    if flag.is_set():
                        raise Interrupted()
                check()
                final, stage, downloads = paths = self.paths(item)
                final.parent.mkdir(parents=True, exist_ok=True)
                if update:
                    await self.run_update(item, final, stage, downloads, check)
                else:
                    rom = item.get('kind') == 'rom'
                    if final.exists() and item.get('pending_entry'):
                        # The validated entry was persisted just before marking the job ready.
                        if item.get('direct_install'):
                            self.verify_output(item, final)
                        entry = item['pending_entry']
                        check_entry(final, entry)
                        item['output_identity'] = self.output_identity(final)
                        item['direct_install'] = True
                    else:
                        if final.exists() and not (item.get('direct_install') and item.get('output_identity')
                                                   and not item.get('executable')):
                            raise ValueError('目标目录已存在，无法恢复安装。')
                        self.prepare_cache(downloads)
                        if 'download_root' not in item:
                            item.setdefault('legacy_download', True)
                            item['download_root'] = str(downloads.parent)
                            self.save()
                        await asyncio.to_thread(self.discard_partial, item, final, stage)
                        check()
                        final.mkdir(mode=0o700)
                        item.update(direct_install=True, output_identity=self.output_identity(final))
                        item.pop('pending_entry', None)
                        item.update(status='downloading', detail='准备下载', progress=0)
                        self.save()
                        loop = asyncio.get_running_loop()
                        def progress(percent, detail):
                            loop.call_soon_threadsafe(self.progress, item, percent, detail)
                        await asyncio.to_thread(self.extractor, dict(item), final, progress, check,
                                                dict(self.settings, download_dir=str(downloads)))
                        check()
                        self.verify_output(item, final)
                        if rom:
                            entry = self.rom_entry(item, final)
                        else:
                            entry = str(await asyncio.to_thread(prepare_install, final, final, item['name'],
                                                                item.get('entrypoint', ''), check))
                        check()
                        self.verify_output(item, final)
                        check_entry(final, entry)
                        item['pending_entry'] = entry
                        self.save()
                    item.update(status='installed' if rom else 'awaiting_steam', progress=100,
                                 detail='ROM downloaded' if rom else '等待 Steam 游戏模式注册',
                                 executable=str(final / entry))
                    for key in (*PRIVATE_SOURCE, 'pending_entry'):
                        item.pop(key, None)
                    self.save()
                    try:
                        await asyncio.to_thread(self.cleanup_downloads, item, final, downloads)
                    except (OSError, ValueError):
                        item['warning'] = '下载缓存未能清理；删除游戏时会重试。'
        except Exception as error:
            selection = self.entry_selection(error)
            if not update and selection is not None and item['status'] in ('queued', 'downloading', 'extracting'):
                # Keep the extracted files so the user can choose the real launcher,
                # then continue straight to Steam registration.
                item.update(status='awaiting_entry', progress=100, executable_candidates=selection,
                            detail='游戏内容已解压，但发现多个可执行文件。请选择启动程序后继续安装。')
            else:
                status, detail = details.get(item['status'], ('failed', str(error) if isinstance(error, ValueError)
                                            else '安装失败：请检查来源、压缩包格式、可用空间和目录权限。'))
                if update:
                    if item['status'] == 'pausing':
                        detail = '已暂停，可继续更新。'
                    elif item['status'] == 'stopping':
                        detail = '已停止更新。已写入的文件保留在目标目录。'
                    elif status == 'failed' and not isinstance(error, ValueError):
                        detail = '更新失败：请检查来源、压缩包格式、可用空间和目录权限。'
                item.update(status=status, detail=detail)
                if paths and status in ('paused', 'stopped', 'failed'):
                    try:
                        await asyncio.to_thread(self.discard_partial, item, paths[0], paths[1])
                        if status == 'stopped':
                            await asyncio.to_thread(self.cleanup_downloads, item, paths[0], paths[2])
                    except (OSError, ValueError):
                        item['warning'] = '未能清理临时文件；删除任务时会重试。'
                if status == 'stopped':
                    for key in PRIVATE_SOURCE:
                        item.pop(key, None)
        finally:
            self.save()

    @staticmethod
    def entry_selection(error):
        """Decode the prepare_install multiple-executables signal, else None."""
        message = str(error) if isinstance(error, ValueError) else ''
        if not message.startswith('{'):
            return None
        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or data.get('error') != 'multiple_executables':
            return None
        candidates = data.get('candidates')
        return [c for c in candidates if isinstance(c, str)][:50] if isinstance(candidates, list) else None

    def select_entry(self, ident, entry):
        """Persist a user-chosen launcher and resume straight to Steam registration."""
        item = self.resolve(ident)
        if item['status'] != 'awaiting_entry' or ident in self.tasks:
            raise ValueError('当前任务状态不支持此操作。')
        final, _, _ = self.paths(item)
        if not isinstance(entry, str) or not 0 < len(entry) <= 512:
            raise ValueError('请选择一个有效的启动程序。')
        check_entry(final, relative(entry))
        item.update(entrypoint=relative(entry), pending_entry=relative(entry), status='queued',
                    detail='等待继续安装', progress=0, warning='')
        item.pop('executable_candidates', None)
        self.save()
        self.start(item)
        return self.public(item)

    @staticmethod
    def progress(item, percent, detail):
        if item['status'] not in ('downloading', 'extracting'):
            return
        item.update(status='extracting' if percent >= 80 and item.get('kind') != 'rom' else 'downloading',
                    progress=max(0, min(int(percent), 99)), detail=str(detail)[:250])

    def resolve(self, ident):
        item = self.items.get(ident)
        if item is None:
            raise ValueError('任务不存在。')
        return item

    def action(self, ident, action):
        item = self.resolve(ident)
        status = item['status']
        active = status in ('queued', 'downloading', 'extracting')
        if action in ('pause', 'stop') and active:
            item.update(status='pausing' if action == 'pause' else 'stopping', detail='等待当前读写操作结束')
            self.flags[ident].set()
        elif action == 'resume' and status in ('paused', 'failed') and ident not in self.tasks:
            item.update(status='queued', detail='等待更新' if item.get('mode') == 'update' else '等待安装',
                        warning='')
            self.start(item)
        elif action == 'stop' and status in ('paused', 'failed') and ident not in self.tasks:
            final, stage, downloads = self.paths(item)
            self.discard_partial(item, final, stage)
            try:
                self.cleanup_downloads(item, final, downloads)
            except (OSError, ValueError):
                item['warning'] = '未能清理临时文件；删除任务时会重试。'
            item.update(status='stopped', detail='已停止更新。' if item.get('mode') == 'update' else '已停止。')
            for key in PRIVATE_SOURCE:
                item.pop(key, None)
        elif action == 'stop' and status == 'awaiting_entry' and ident not in self.tasks:
            final, stage, downloads = self.paths(item)
            self.discard_partial(item, final, stage)
            try:
                self.cleanup_downloads(item, final, downloads)
            except (OSError, ValueError):
                item['warning'] = '未能清理临时文件；删除任务时会重试。'
            item.update(status='stopped', detail='已停止。')
            item.pop('executable_candidates', None)
            for key in PRIVATE_SOURCE:
                item.pop(key, None)
        elif action == 'delete' and status in ('stopped', 'failed', 'awaiting_steam', 'awaiting_entry', 'installed', 'updated', 'deleting') and ident not in self.tasks:
            if item.get('steam_app_id'):
                item.update(status='deleting', detail='等待 Steam 移除快捷方式', steam_blocked=False)
            elif item.get('creation_pending'):
                raise ValueError('Steam 注册结果尚未确认；请先在 Decky 重试注册。')
            else:
                self.remove(item)
                return None
        elif action == 'retry_steam' and status == 'awaiting_steam':
            item.update(steam_blocked=False, detail='等待 Steam 游戏模式注册')
        else:
            raise ValueError('当前任务状态不支持此操作。')
        self.save()
        return self.public(item)

    async def run_update(self, item, target, stage, downloads, check):
        """Merge downloads into an existing game directory, safely.

        Extraction lands in a private staging directory first; the archive's
        structure is aligned and its match rate against the existing game
        directory verified (>= 80%) before anything is written to the target.
        Then files are merged over the target — never removed or rolled back,
        and no entry selection, Steam registration, artwork or compatibility
        tool is touched.
        """
        current = self.output_identity(target)  # must be a real user-owned directory
        if item.get('output_identity') and current != item['output_identity']:
            raise ValueError('目标游戏目录已被替换，已拒绝操作。')
        item['output_identity'] = current
        item.update(status='downloading', detail='准备更新', progress=0)
        self.save()
        self.prepare_cache(downloads)
        self.prepare_cache(stage)
        item.setdefault('download_root', str(downloads.parent))
        loop = asyncio.get_running_loop()
        def progress(percent, detail):
            loop.call_soon_threadsafe(self.progress, item, percent, detail)
        await asyncio.to_thread(self.extractor, dict(item), stage, progress, check,
                                dict(self.settings, download_dir=str(downloads)))
        check()
        item.update(status='extracting', detail='对齐目录并检查匹配度', progress=79)
        self.save()
        source = await asyncio.to_thread(align_update_source, stage, target,
                                         item.get('match_threshold', 0.8), check)
        check()
        item.update(status='extracting', detail='合并更新文件', progress=85)
        self.save()
        await asyncio.to_thread(merge_update, source, target, check)
        check()
        item.update(status='updated', progress=100,
                    detail='文件已合并，保留原快捷方式与封面。点击"停止"结束任务，或删除任务记录。')
        for key in (*PRIVATE_SOURCE,):
            item.pop(key, None)
        self.save()
        try:
            await asyncio.to_thread(self.cleanup_downloads, item, target, downloads)
        except (OSError, ValueError):
            item['warning'] = '下载缓存未能清理；删除任务时会重试。'
        try:
            self.discard(stage)
        except (OSError, ValueError):
            item['warning'] = '更新临时目录未能清理；删除任务时会重试。'

    def remove(self, item):
        if item.get('mode') == 'update':
            # Update jobs only own their record and download cache, never the game files.
            if item.get('download_root'):
                try:
                    cache_root = Path(item['download_root'])
                    if str(cache_root) == item['download_root'] and not cache_root.is_symlink():
                        self.discard_cache(cache_root / ('.gameser-download-' + item['id']))
                except (OSError, ValueError):
                    pass
            del self.items[item['id']]
            self.save()
            return
        final, stage, downloads = self.paths(item)
        if final.exists() and item.get('output_identity'):
            self.verify_output(item, final)
            self.discard(final)
        elif final.exists() and not item.get('direct_install') and item.get('executable'):
            # Legacy installed games have no recorded inode. Require an existing,
            # valid saved entry beneath their exact UUID envelope before deleting.
            relative_entry = Path(item['executable']).relative_to(final)
            check_entry(final, str(relative_entry))
            self.discard(final)
        if not item.get('direct_install'):
            self.discard(stage)
        self.cleanup_downloads(item, final, downloads)
        del self.items[item['id']]
        self.save()

    def claim(self):
        if self.claimed is not None:
            return None
        for item in self.items.values():
            if item['status'] in ('awaiting_steam', 'deleting') and not item.get('steam_blocked') and item['id'] not in self.tasks:
                self.claimed = item['id']
                if item['status'] != 'deleting':
                    item.update(status='configuring', detail='正在注册 Steam 快捷方式')
                self.save()
                result = self.public(item)
                # Only the local Steam bridge receives trusted settings, never job input.
                if item['status'] == 'configuring' and item.get('kind') != 'rom':
                    result['launch_options'] = self.settings.get('default_launch_options', '')
                return result
        return None

    def active_claim(self, ident):
        if self.claimed != ident:
            raise ValueError('Steam 操作已失效。')
        return self.resolve(ident)

    def steam_begin_create(self, ident):
        item = self.active_claim(ident)
        previous = bool(item.get('creation_pending'))
        item['creation_pending'] = True
        self.save()
        return previous

    def steam_created(self, ident, app_id):
        item = self.active_claim(ident)
        if type(app_id) is not int or not 0 < app_id <= 0xffffffff:
            raise ValueError('无效 Steam AppID。')
        item.update(steam_app_id=app_id, creation_pending=False)
        self.save()

    def steam_finished(self, ident, warnings):
        item = self.active_claim(ident)
        if not item['steam_app_id']:
            raise ValueError('Steam 未返回快捷方式 ID。')
        item.update(status='installed', detail='已添加到 Steam',
                    warning='；'.join(filter(None, [item.get('warning'), *warnings]))[:1000])
        self.claimed = None
        self.save()

    def steam_failed(self, ident, detail):
        item = self.active_claim(ident)
        if item['status'] != 'deleting':
            item['status'] = 'awaiting_steam'
        item.update(steam_blocked=True, detail=detail[:400])
        self.claimed = None
        self.save()

    def steam_deleted(self, ident):
        item = self.active_claim(ident)
        item.update(steam_app_id=0, status='stopped', detail='Steam 快捷方式已删除，等待文件清理')
        self.claimed = None
        self.save()
        self.remove(item)

    async def close(self):
        for ident, flag in list(self.flags.items()):
            item = self.items.get(ident)
            if item and item['status'] in ('queued', 'downloading', 'extracting'):
                item['status'] = 'pausing'
            flag.set()
        await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)
