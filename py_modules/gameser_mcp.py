"""Stateless HTTP JSON-RPC 2.0 (MCP) interface covering the WebUI features.

Mounted by the plugin's Web server at POST /mcp behind the same Bearer token.
Requests and responses are plain JSON; notifications receive an empty 202.
Settings-mutating tools require the request to originate from loopback.
"""

import json

import gameser_cloudtools as cloudtools
import gameser_update

PROTOCOL_VERSION = '2025-03-26'
SERVER_INFO = {'name': 'decky-gameser', 'title': 'Decky Gameser', 'version': '1.6.1'}

JOB_ACTIONS = ('pause', 'resume', 'stop', 'delete', 'retry_steam')

TOOLS = [
    {'name': 'gameser_status', 'description': '插件状态：安装中与已安装任务数量、WebUI 地址。',
     'inputSchema': {'type': 'object', 'properties': {}, 'required': []}},
    {'name': 'gameser_create_task', 'description': '创建下载任务：网盘分享链接（百度/夸克/115）或直链，可选游戏目录、启动文件、类型、输入模式、Proton 等。',
     'inputSchema': {'type': 'object', 'properties': {
         'name': {'type': 'string', 'maxLength': 160, 'description': '游戏名称'},
         'links': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'maxItems': 128,
                   'description': '分享链接或直链列表'},
         'kind': {'type': 'string', 'enum': ['game', 'rom'], 'description': '任务类型，默认 game'},
         'game_root': {'type': 'string', 'description': '安装目录（留空用默认）'},
         'entrypoint': {'type': 'string', 'description': '压缩包内启动程序相对路径'},
         'genre': {'type': 'string', 'maxLength': 128},
         'input_mode': {'type': 'string', 'enum': ['auto', 'gamepad', 'keyboard']},
         'proton': {'type': 'string', 'description': '兼容层，如 GE-Proton11-9-x86_64 或 auto'},
         'archive_password': {'type': 'string'},
         'steamgriddb_id': {'type': 'integer'},
         'steam_store_id': {'type': 'integer'},
         'access_code': {'type': 'string', 'description': '网盘提取码'},
     }, 'required': ['name', 'links']}},
    {'name': 'gameser_update_game', 'description': '更新已有游戏：把网盘下载的新文件合并到指定游戏目录，仅更新游戏文件，不改动 Steam 快捷方式、封面、启动选项与兼容层。目标目录必须已存在。解压后先对齐压缩包目录层级（自动下钻单一包装目录），并校验压缩包二级目录与原游戏目录的匹配度（默认 ≥80%，Jaccard），不达标则拒绝更新、不写入任何文件。',
     'inputSchema': {'type': 'object', 'properties': {
         'target': {'type': 'string', 'description': '已存在的目标游戏目录绝对路径（用户主目录或 /run/media/<用户> 下）'},
         'links': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'maxItems': 128,
                   'description': '分享链接或直链列表'},
         'name': {'type': 'string', 'maxLength': 160, 'description': '任务名称，留空用目录名'},
         'archive_password': {'type': 'string'},
         'access_code': {'type': 'string', 'description': '网盘提取码'},
         'match_threshold': {'type': 'number', 'minimum': 0.5, 'maximum': 0.95,
                             'description': '目录匹配度阈值（0-1，默认 0.8）'},
     }, 'required': ['target', 'links']}},
    {'name': 'gameser_list_jobs', 'description': '列出全部任务（安装中与已安装），可按状态或类型过滤。',
     'inputSchema': {'type': 'object', 'properties': {
         'status': {'type': 'string', 'description': '按状态过滤'},
         'kind': {'type': 'string', 'enum': ['game', 'rom']}}}},
    {'name': 'gameser_get_job', 'description': '查看单个任务详情。',
     'inputSchema': {'type': 'object', 'properties': {'id': {'type': 'string'}}, 'required': ['id']}},
    {'name': 'gameser_job_action', 'description': '任务操作：pause 暂停 / resume 继续 / stop 停止 / delete 删除 / retry_steam 重试 Steam 注册。',
     'inputSchema': {'type': 'object', 'properties': {
         'id': {'type': 'string'}, 'action': {'type': 'string', 'enum': list(JOB_ACTIONS)}},
         'required': ['id', 'action']}},
    {'name': 'gameser_select_entry', 'description': '多可执行文件任务：选择启动程序（awaiting_entry 状态时）。',
     'inputSchema': {'type': 'object', 'properties': {'id': {'type': 'string'}, 'entry': {'type': 'string'}},
                     'required': ['id', 'entry']}},
    {'name': 'gameser_refresh_artwork', 'description': '为已安装游戏重新获取封面、背景与 Logo（重置为 awaiting_steam 交给 Steam 桥）。',
     'inputSchema': {'type': 'object', 'properties': {'id': {'type': 'string'}}, 'required': ['id']}},
    {'name': 'gameser_get_settings', 'description': '读取插件设置（不含密钥值）。',
     'inputSchema': {'type': 'object', 'properties': {}, 'required': []}},
    {'name': 'gameser_update_settings', 'description': '更新插件设置（仅限本机请求）。可更新目录、默认启动选项、分享解析服务、SteamGridDB 密钥、压缩包密码、监听地址等。',
     'inputSchema': {'type': 'object', 'properties': {
         'values': {'type': 'object', 'description': '要更新的设置键值对'}}}},
    {'name': 'gameser_device_info', 'description': '设备信息：游戏目录与 Steam 提示。',
     'inputSchema': {'type': 'object', 'properties': {}, 'required': []}},
    {'name': 'gameser_install_cloud_tool', 'description': '一键安装网盘客户端：baidu（BaiduPCS-Go）或 quark（官方 CLI）。',
     'inputSchema': {'type': 'object', 'properties': {'provider': {'type': 'string', 'enum': ['baidu', 'quark']}},
                     'required': ['provider']}},
    {'name': 'gameser_cloud_login', 'description': '网盘登录：baidu 传 cookies 或 bduss+stoken；quark 传可选 token（省略则返回扫码登录进度）。',
     'inputSchema': {'type': 'object', 'properties': {
         'provider': {'type': 'string', 'enum': ['baidu', 'quark']},
         'cookies': {'type': 'string', 'description': '百度完整 cookie 串'},
         'bduss': {'type': 'string'}, 'stoken': {'type': 'string'},
         'token': {'type': 'string', 'description': '夸克授权码'}},
         'required': ['provider']}},
    {'name': 'gameser_cloud_status', 'description': '网盘客户端安装与登录状态。',
     'inputSchema': {'type': 'object', 'properties': {
         'provider': {'type': 'string', 'enum': ['baidu', 'quark']}}, 'required': ['provider']}},
    {'name': 'gameser_check_update', 'description': '检查插件版本更新：对比当前安装版本与 GitHub 最新 release（含更新日志）。',
     'inputSchema': {'type': 'object', 'properties': {}, 'required': []}},
    {'name': 'gameser_apply_update', 'description': '后台下载并安装最新版本更新包（覆盖插件文件）。完成后需重启插件生效；用 gameser_update_status 轮询进度。',
     'inputSchema': {'type': 'object', 'properties': {}, 'required': []}},
    {'name': 'gameser_update_status', 'description': '查询版本更新任务的进度、结果或错误。',
     'inputSchema': {'type': 'object', 'properties': {}, 'required': []}},
]


def _text(value):
    return {'content': [{'type': 'text', 'text': value if isinstance(value, str)
                         else json.dumps(value, ensure_ascii=False)}]}


def _error(message):
    return {'content': [{'type': 'text', 'text': message}], 'isError': True}


def _ident(queue, arguments):
    ident = arguments.get('id') if isinstance(arguments, dict) else None
    if not isinstance(ident, str) or not ident:
        raise ValueError('缺少任务 id。')
    return ident


class McpServer:
    def __init__(self, queue, web):
        self.queue = queue
        self.web = web

    # -- tool implementations ------------------------------------------------
    def _status(self):
        jobs = self.queue.list()
        installing = [j for j in jobs if j['status'] not in ('installed', 'stopped', 'failed', 'deleting')]
        installed = [j for j in jobs if j['status'] == 'installed']
        return {'server': SERVER_INFO, 'mcp_endpoint': '/mcp',
                'installing': len(installing), 'installed': len(installed),
                'game_root': str(self.queue.root(''))}

    def _create_task(self, arguments):
        return self.queue.add(arguments)

    def _update_game(self, arguments):
        if not isinstance(arguments, dict):
            raise ValueError('参数无效。')
        payload = dict(arguments, mode='update', kind='game')
        if not payload.get('name'):
            payload.pop('name', None)
        return self.queue.add(payload)


    def _list_jobs(self, arguments):
        jobs = self.queue.list()
        if isinstance(arguments, dict):
            status = arguments.get('status')
            kind = arguments.get('kind')
            if isinstance(status, str):
                jobs = [j for j in jobs if j['status'] == status]
            if isinstance(kind, str):
                jobs = [j for j in jobs if j.get('kind') == kind]
        return jobs

    def _get_job(self, arguments):
        item = self.queue.items.get(_ident(self.queue, arguments))
        if item is None:
            raise ValueError('任务不存在。')
        return self.queue.public(item)

    def _job_action(self, arguments):
        ident = _ident(self.queue, arguments)
        action = arguments.get('action')
        if action not in JOB_ACTIONS:
            raise ValueError('不支持的操作。')
        result = self.queue.action(ident, action)
        return result if result is not None else {}

    def _select_entry(self, arguments):
        entry = arguments.get('entry')
        if not isinstance(entry, str) or not entry:
            raise ValueError('缺少启动程序路径。')
        return self.queue.select_entry(_ident(self.queue, arguments), entry)

    def _refresh_artwork(self, arguments):
        item = self.queue.items.get(_ident(self.queue, arguments))
        if item is None:
            raise ValueError('任务不存在。')
        if item['status'] != 'installed' or not item.get('steam_app_id') or item.get('kind') == 'rom':
            raise ValueError('仅已添加到 Steam 的游戏可重新获取素材。')
        if item['id'] in self.queue.tasks or self.queue.claimed == item['id']:
            raise ValueError('该游戏正在配置中，请稍后再试。')
        item.update(status='awaiting_steam', detail='等待重新获取素材',
                    steam_blocked=False, creation_pending=False)
        self.queue.save()
        return self.queue.public(item)

    def _get_settings(self, editable):
        if self.web.config is None:
            raise ValueError('设置服务不可用。')
        return self.web.config.public(editable)

    def _update_settings(self, arguments, editable):
        if not editable:
            raise ValueError('设置只能在本机修改。')
        if self.web.config is None:
            raise ValueError('设置服务不可用。')
        values = arguments.get('values') if isinstance(arguments, dict) else None
        if not isinstance(values, dict):
            raise ValueError('缺少设置键值对。')
        if 'web_access_token' in values:
            raise ValueError('WebUI 访问令牌只能在 Decky 中修改。')
        return self.web.config.update(values)

    def _device_info(self):
        return {'game_root': str(self.queue.root('')),
                'steam_note': 'Steam 注册或移除快捷方式需要 Decky 插件在 Steam 游戏模式中运行。'}

    def _install_cloud_tool(self, arguments):
        provider = arguments.get('provider') if isinstance(arguments, dict) else None
        cloudtools.start_install(provider, self.queue.settings, self.queue.home, self.web.config.update)
        return {'ok': True, 'detail': f'{provider} 安装已启动，请用 gameser_cloud_status 查询进度。'}

    def _cloud_login(self, arguments):
        provider = arguments.get('provider') if isinstance(arguments, dict) else None
        if provider == 'baidu':
            return cloudtools.login_baidu(self.queue.settings, arguments)
        if provider == 'quark':
            cloudtools.start_quark_login(self.queue.settings, arguments)
            return {'ok': True, 'detail': '夸克登录已启动，请用 gameser_cloud_status 查询扫码进度。'}
        raise ValueError('不支持的网盘。')

    def _cloud_status(self, arguments):
        provider = arguments.get('provider') if isinstance(arguments, dict) else None
        if provider not in cloudtools.PROVIDERS:
            raise ValueError('不支持的网盘。')
        return {'tool': cloudtools.tool_status(provider, self.queue.settings),
                'install': cloudtools.install_status(provider),
                'quark_login': cloudtools.quark_login_status()}

    def _check_update(self):
        return gameser_update.check(self.web.plugin_dir)

    def _apply_update(self):
        started = self.web.update.start()
        return dict(self.web.update.status(), started=started)

    def _update_status(self):
        return self.web.update.status()

    _DISPATCH = {
        'gameser_status': lambda self, a, e: self._status(),
        'gameser_create_task': lambda self, a, e: self._create_task(a),
        'gameser_update_game': lambda self, a, e: self._update_game(a),
        'gameser_list_jobs': lambda self, a, e: self._list_jobs(a),
        'gameser_get_job': lambda self, a, e: self._get_job(a),
        'gameser_job_action': lambda self, a, e: self._job_action(a),
        'gameser_select_entry': lambda self, a, e: self._select_entry(a),
        'gameser_refresh_artwork': lambda self, a, e: self._refresh_artwork(a),
        'gameser_get_settings': lambda self, a, e: self._get_settings(e),
        'gameser_update_settings': lambda self, a, e: self._update_settings(a, e),
        'gameser_device_info': lambda self, a, e: self._device_info(),
        'gameser_install_cloud_tool': lambda self, a, e: self._install_cloud_tool(a),
        'gameser_cloud_login': lambda self, a, e: self._cloud_login(a),
        'gameser_cloud_status': lambda self, a, e: self._cloud_status(a),
        'gameser_check_update': lambda self, a, e: self._check_update(),
        'gameser_apply_update': lambda self, a, e: self._apply_update(),
        'gameser_update_status': lambda self, a, e: self._update_status(),
    }

    # -- JSON-RPC --------------------------------------------------------------
    def handle(self, payload, editable=True):
        """Handle one decoded JSON-RPC payload; returns a response body or None."""
        if isinstance(payload, list):
            responses = [r for r in (self._handle_one(item, editable) for item in payload)
                         if r is not None]
            return responses or None
        return self._handle_one(payload, editable)

    def _handle_one(self, message, editable):
        if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
            return {'jsonrpc': '2.0', 'id': None,
                    'error': {'code': -32600, 'message': '无效的请求。'}}
        method = message.get('method')
        ident = message.get('id')
        notification = 'id' not in message
        try:
            if method == 'initialize':
                result = {'protocolVersion': PROTOCOL_VERSION, 'capabilities': {'tools': {}},
                          'serverInfo': SERVER_INFO,
                          'instructions': 'Decky Gameser：网盘游戏下载、解压、Steam 添加与云盘客户端管理。'}
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                result = {'tools': TOOLS}
            elif method == 'tools/call':
                params = message.get('params') or {}
                name = params.get('name')
                handler = self._DISPATCH.get(name)
                if handler is None:
                    result = _error(f'未知工具：{name}')
                else:
                    try:
                        result = _text(handler(self, params.get('arguments') or {}, editable))
                    except ValueError as error:
                        result = _error(str(error))
                    except Exception:  # noqa: BLE001 - internal failures never leak tracebacks
                        result = _error('工具执行失败，请查看插件日志。')
            elif notification:
                return None
            else:
                return {'jsonrpc': '2.0', 'id': ident,
                        'error': {'code': -32601, 'message': '方法不存在。'}}
        except Exception:  # noqa: BLE001
            if notification:
                return None
            return {'jsonrpc': '2.0', 'id': ident,
                    'error': {'code': -32603, 'message': '内部错误。'}}
        if notification:
            return None
        return {'jsonrpc': '2.0', 'id': ident, 'result': result}
