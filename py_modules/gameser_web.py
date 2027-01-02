import asyncio
import base64
import os
import tempfile
from gameser_art import artwork, MAX_IMAGE
from gameser_mcp import McpServer
import gameser_cloudtools as cloudtools
import gameser_update
import hmac
import json
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

# Mirrors gameser_queue.JOB_ID: per-day sequence ids plus legacy hex ids.
JOB_ID = r'(?:[0-9]{8}-[1-9][0-9]*|[a-f0-9]{32})'


def cached_cover(state, ident, item, key):
    path = state / f'cover-{ident}.img'
    try:
        if not path.is_symlink() and path.is_file():
            with path.open('rb') as f:
                raw = f.read(MAX_IMAGE + 1)
            if len(raw) <= MAX_IMAGE and raw.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n')):
                return raw
    except OSError:
        pass
    images = artwork(item['name'], item.get('steamgriddb_id'), key, cover_only=True,
                     steam_id=item.get('steam_store_id'))
    if not images:
        return None
    raw = base64.b64decode(images[0]['data'])
    try:
        with tempfile.NamedTemporaryFile(dir=state, delete=False) as f:
            f.write(raw)
        os.replace(f.name, path)
    except OSError:
        pass
    return raw


class LocalHTTP(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 16


class Web:
    def __init__(self, queue, plugin_dir, port, host='127.0.0.1', config=None):
        self.loop = asyncio.get_running_loop()
        self.queue = queue
        self.cover_slots = asyncio.Semaphore(3)
        self.mcp = McpServer(queue, self)
        self.plugin_dir = plugin_dir
        self.update = gameser_update.UpdateJob(plugin_dir)
        self.config = config
        self.refresh_token()
        self.host = host
        self.server = LocalHTTP((host, port), self.handler())
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def refresh_token(self):
        configured = self.config.data['web_access_token'] if self.config is not None else ''
        self.token = configured or secrets.token_urlsafe(32)

    def handler(self):
        web = self
        assets = {'/': ('web/index.html', 'text/html; charset=utf-8'),
                  '/app.js': ('web/app.js', 'text/javascript; charset=utf-8'),
                  '/i18n.js': ('web/i18n.js', 'text/javascript; charset=utf-8'),
                  '/style.css': ('web/style.css', 'text/css; charset=utf-8'),
                  '/tokens.css': ('tokens.css', 'text/css; charset=utf-8')}

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(8)
                super().setup()

            def log_message(self, *_):
                pass

            def reply(self, code, value, content_type='application/json; charset=utf-8'):
                raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header('Content-Security-Policy', "default-src 'none'; img-src blob:; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.handle_route(False)

            def do_POST(self):
                self.handle_route(True)

            def handle_route(self, post):
                host = self.headers.get('Host', '')
                destination = self.connection.getsockname()[0]
                if host not in {f'{destination}:{web.port}', f'localhost:{web.port}' if destination == '127.0.0.1' else ''} or not host:
                    self.reply(403, {'error': '无效访问地址。'})
                    return
                origin = self.headers.get('Origin')
                if origin is not None and origin != f'http://{host}':
                    self.reply(403, {'error': '拒绝跨站请求。'})
                    return
                if not post and self.path in assets:
                    path, mime = assets[self.path]
                    try:
                        raw = (web.plugin_dir / path).read_bytes()
                    except OSError:
                        self.reply(404, {'error': '页面资源未打包。'})
                    else:
                        self.reply(200, raw, mime)
                    return
                expected = f'Bearer {web.token}'.encode()
                supplied = self.headers.get('Authorization', '').encode('utf-8')
                if not hmac.compare_digest(expected, supplied):
                    self.reply(401, {'error': '访问令牌无效。'})
                    return
                try:
                    payload = None
                    # Token authentication (enforced above) is the only gate: any device
                    # holding a valid WebUI token may manage cloud tools and settings,
                    # matching how game management (add/pause/stop/delete) already works
                    # from remote clients. Previously this was loopback-only, which broke
                    # management when the WebUI was opened via the device's LAN IP.
                    editable = True
                    if post and self.path == '/api/settings' and not editable:
                        self.reply(403, {'error': 'Settings can only be changed from this device.'})
                        return
                    if post and (self.path in ('/api/jobs', '/api/settings') or int(self.headers.get('Content-Length', '0'))):
                        size = int(self.headers.get('Content-Length', '0'))
                        if not 0 < size <= 768 * 1024 or self.headers.get_content_type() != 'application/json':
                            raise ValueError('请求体无效或过大。')
                        try:
                            payload = json.loads(self.rfile.read(size))
                        except (ValueError, UnicodeError):
                            raise ValueError('请求不是有效的 JSON。') from None
                    future = asyncio.run_coroutine_threadsafe(web.route(self.path, post, payload, editable), web.loop)
                    slow = (self.path.endswith('/cover') or self.path == '/mcp'
                            or self.path == '/api/cloudtools/login'
                            or self.path == '/api/update')
                    self.reply(*future.result(timeout=55 if slow else 15))
                except ValueError as error:
                    self.reply(400, {'error': str(error)})
                except (OSError, TimeoutError):
                    self.reply(503, {'error': '管理服务暂不可用，请刷新列表后重试。'})
                except Exception:
                    self.reply(500, {'error': '管理操作未完成，请检查配置和文件权限。'})
        return Handler

    async def route(self, path, post, payload, editable=True):
        if path == '/mcp':
            if not post:
                return 405, {'error': 'MCP 服务只接受 POST 请求。'}
            response = self.mcp.handle(payload, editable)
            return (202, b'') if response is None else (200, response)
        if path == '/api/cloudtools/status' and not post:
            return 200, {'baidu': cloudtools.tool_status('baidu', self.queue.settings),
                         'baidu_install': cloudtools.install_status('baidu'),
                         'quark': cloudtools.tool_status('quark', self.queue.settings),
                         'quark_install': cloudtools.install_status('quark'),
                         'quark_login': cloudtools.quark_login_status(),
                         'mcp_endpoint': '/mcp'}
        if path in ('/api/cloudtools/install', '/api/cloudtools/login') and post:
            if not editable:
                return 403, {'error': '云盘工具只能在本机管理。'}
            provider = payload.get('provider') if isinstance(payload, dict) else None
            if path == '/api/cloudtools/install':
                if self.config is None:
                    raise ValueError('设置服务不可用。')
                cloudtools.start_install(provider, self.queue.settings, self.queue.home, self.config.update)
                return 200, cloudtools.install_status(provider)
            if provider == 'baidu':
                return 200, cloudtools.login_baidu(self.queue.settings, payload)
            if provider == 'quark':
                cloudtools.start_quark_login(self.queue.settings, payload)
                return 200, cloudtools.quark_login_status()
            return 400, {'error': '不支持的网盘。'}
        if path == '/api/update' and not post:
            # GitHub API checks can be slow (especially via network proxies);
            # run off the event loop so other requests keep being served.
            return 200, await asyncio.to_thread(gameser_update.check, self.plugin_dir)
        if path == '/api/update/status' and not post:
            return 200, self.update.status()
        if path == '/api/update' and post:
            started = self.update.start()
            return 200, dict(self.update.status(), started=started)
        if path == '/api/settings' and self.config is not None:
            if post:
                if not editable:
                    return 403, {'error': 'Settings can only be changed from this device.'}
                if isinstance(payload, dict) and 'web_access_token' in payload:
                    return 403, {'error': 'The WebUI access token can only be changed in Decky.'}
                return 200, self.config.update(payload)
            return 200, self.config.public(editable)
        if path == '/api/jobs':
            return (201, self.queue.add(payload)) if post else (200, self.queue.list())
        cover = re.fullmatch(rf'/api/jobs/({JOB_ID})/cover', path)
        if cover and not post:
            async with self.cover_slots:
                item = self.queue.items.get(cover[1])
                if item and item['status'] == 'installed' and item.get('kind') != 'rom':
                    raw = await asyncio.to_thread(cached_cover, self.queue.state, cover[1], item,
                                                  self.queue.settings.get('steamgriddb_api_key'))
                    if raw and item.get('status') == 'installed':
                        return 200, raw, 'image/png' if raw.startswith(b'\x89PNG') else 'image/jpeg'
            return 404, {'error': '暂无封面'}
        if not post and path == '/api/info':
            return 200, {'game_root': str(self.queue.root('')),
                         'steam_note': 'Steam 注册或移除快捷方式需要 Decky 插件在 Steam 游戏模式中运行。'}
        refresh = re.fullmatch(rf'/api/jobs/({JOB_ID})/refresh_artwork', path)
        if post and refresh:
            item = self.queue.items.get(refresh[1])
            if item is None:
                return 404, {'error': '任务不存在。'}
            if item['status'] != 'installed' or not item.get('steam_app_id') or item.get('kind') == 'rom':
                return 400, {'error': '仅已添加到 Steam 的游戏可重新获取素材。'}
            if item['id'] in self.queue.tasks or self.queue.claimed == item['id']:
                return 409, {'error': '该游戏正在配置中，请稍后再试。'}
            # Hand the job to the Steam bridge so it re-runs configureShortcut
            # (which re-applies artwork) instead of doing Steam writes here.
            # Reset to awaiting_steam with no creation_pending so the bridge
            # skips createShortcut and goes straight to configureShortcut.
            item.update(status='awaiting_steam', detail='等待重新获取素材',
                        steam_blocked=False, creation_pending=False)
            self.queue.save()
            return 200, self.queue.public(item)
        match = re.fullmatch(rf'/api/jobs/({JOB_ID})/(pause|resume|stop|delete|retry_steam)', path)
        if post and match:
            result = self.queue.action(*match.groups())
            return 200, result if result is not None else {}
        select_entry = re.fullmatch(rf'/api/jobs/({JOB_ID})/select_entry', path)
        if post and select_entry:
            entry = payload.get('entry') if isinstance(payload, dict) else None
            return 200, self.queue.select_entry(select_entry[1], entry)
        return 404, {'error': '操作不存在。'}

    async def close(self):
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()
        await asyncio.to_thread(self.thread.join)
