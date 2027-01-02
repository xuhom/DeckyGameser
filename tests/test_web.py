import asyncio
import json
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

import gameser_update
from gameser_web import Web
from gameser_settings import Settings


class FixtureQueue:
    def __init__(self):
        self.jobs = []
        self.settings = {}
        self.home = Path(tempfile.gettempdir())
        self.tasks = set()
        self.claimed = None

    @property
    def items(self):
        return {job['id']: job for job in self.jobs}

    def save(self):
        pass

    def public(self, item):
        return dict(item)

    def root(self, value):
        return self.home

    def add(self, payload):
        item = {'id': '0' * 32, 'name': payload.get('name', ''), 'status': 'queued'}
        self.jobs.append(item)
        return item

    def list(self):
        return self.jobs

    def action(self, ident, action):
        job = next(job for job in self.jobs if job['id'] == ident)
        job['status'] = {'pause': 'paused', 'resume': 'queued', 'stop': 'stopped'}.get(action, '')
        if action == 'delete':
            self.jobs.remove(job)
            return None
        return job

    def select_entry(self, ident, entry):
        if not isinstance(entry, str) or not entry:
            raise ValueError('请选择一个有效的启动程序。')
        job = next(job for job in self.jobs if job['id'] == ident)
        job.update(status='queued', entrypoint=entry)
        return job


class WebTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        config = Settings(root / 'config.json', root, Path)
        self.web = Web(FixtureQueue(), Path(__file__).resolve().parents[1], 0, config=config)
        self.addAsyncCleanup(self.web.close)

    async def request(self, path, method='GET', headers=None, body=None):
        def fetch():
            connection = HTTPConnection('127.0.0.1', self.web.port, timeout=5)
            try:
                connection.request(method, path, body, headers or {})
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()
        return await asyncio.to_thread(fetch)

    async def test_assets_auth_and_origin(self):
        for path in ('/', '/app.js', '/i18n.js', '/style.css'):
            self.assertEqual((await self.request(path))[0], 200)
        self.assertEqual((await self.request('/api/jobs'))[0], 401)
        self.assertEqual((await self.request('/', headers={'Host': 'other.test'}))[0], 403)
        self.assertEqual((await self.request('/', headers={'Origin': 'https://other.test'}))[0], 403)

    async def test_manage_shared_queue(self):
        auth = {'Authorization': f'Bearer {self.web.token}'}
        status, body = await self.request('/api/jobs', 'POST', {**auth, 'Content-Type': 'application/json'},
                                          json.dumps({'name': 'Demo game'}))
        self.assertEqual(status, 201)
        path = '/api/jobs/' + json.loads(body)['id']
        for action, expected in (('pause', 'paused'), ('resume', 'queued'), ('stop', 'stopped')):
            status, body = await self.request(f'{path}/{action}', 'POST', auth)
            self.assertEqual((status, json.loads(body)['status']), (200, expected))
        self.assertEqual((await self.request(f'{path}/delete', 'POST', auth))[0], 200)
        status, body = await self.request('/api/jobs', headers=auth)
        self.assertEqual((status, json.loads(body)), (200, []))

    async def test_select_entry_route(self):
        auth = {'Authorization': f'Bearer {self.web.token}', 'Content-Type': 'application/json'}
        status, body = await self.request('/api/jobs', 'POST', auth, json.dumps({'name': 'Demo game'}))
        self.assertEqual(status, 201)
        path = '/api/jobs/' + json.loads(body)['id']
        status, body = await self.request(f'{path}/select_entry', 'POST', auth,
                                          json.dumps({'entry': 'Release/Beta.exe'}))
        self.assertEqual((status, json.loads(body)['status']), (200, 'queued'))
        status, _ = await self.request(f'{path}/select_entry', 'POST', auth, json.dumps({}))
        self.assertEqual(status, 400)

    async def test_settings_auth_and_write_only_credentials(self):
        auth = {'Authorization': f'Bearer {self.web.token}', 'Content-Type': 'application/json'}
        self.assertEqual((await self.request('/api/settings'))[0], 401)
        status, raw = await self.request('/api/settings', 'POST', auth,
                                         json.dumps({'steamgriddb_api_key': 'fixture-secret', 'language': 'en'}))
        self.assertEqual(status, 200)
        self.assertNotIn(b'fixture-secret', raw)
        self.assertTrue(json.loads(raw)['steamgriddb_configured'])
        status, raw = await self.request('/api/settings', headers=auth)
        self.assertEqual((status, json.loads(raw)['language']), (200, 'en'))
        self.assertTrue(json.loads(raw)['editable'])
        status, value = await self.web.route('/api/settings', False, None, editable=False)
        self.assertEqual(status, 200)
        self.assertFalse(value['editable'])
        self.assertEqual((await self.web.route('/api/settings', True, {'language': 'zh-TW'}, editable=False))[0], 403)

    async def test_decky_can_replace_token_but_web_cannot(self):
        original = self.web.token
        token = 'Fixture-Web-Token-123'
        old_auth = {'Authorization': f'Bearer {original}', 'Content-Type': 'application/json'}
        status, _ = await self.request('/api/settings', 'POST', old_auth,
                                       json.dumps({'web_access_token': token}))
        self.assertEqual(status, 403)
        self.assertEqual(self.web.token, original)
        self.web.config.update({'web_access_token': token})
        self.web.refresh_token()
        new_auth = {'Authorization': f'Bearer {token}'}
        self.assertEqual((await self.request('/api/jobs', headers=old_auth))[0], 401)
        self.assertEqual((await self.request('/api/jobs', headers=new_auth))[0], 200)
        self.assertNotIn(token.encode(), (await self.request('/api/settings', headers=new_auth))[1])
        restarted = Web(FixtureQueue(), self.web.plugin_dir, 0, config=self.web.config)
        self.addAsyncCleanup(restarted.close)
        self.assertEqual(restarted.token, token)
        self.web.config.update({'web_access_token': ''})
        self.web.refresh_token()
        self.assertNotIn(self.web.token, ('', original, token))
        self.assertEqual((await self.request('/api/jobs', headers=new_auth))[0], 401)

    async def test_mcp_endpoint(self):
        auth = {'Authorization': f'Bearer {self.web.token}', 'Content-Type': 'application/json'}
        self.assertEqual((await self.request('/mcp'))[0], 401)
        status, raw = await self.request('/mcp', 'POST', auth)
        self.assertEqual((status, json.loads(raw)['error']['code']), (200, -32600))

        async def call(payload):
            status, raw = await self.request('/mcp', 'POST', auth, json.dumps(payload))
            self.assertEqual(status, 200)
            return json.loads(raw)

        initialized = await call({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
        self.assertEqual(initialized['result']['serverInfo']['name'], 'decky-gameser')
        self.assertIn('tools', initialized['result']['capabilities'])
        tools = await call({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
        names = {tool['name'] for tool in tools['result']['tools']}
        self.assertIn('gameser_create_task', names)
        self.assertIn('gameser_install_cloud_tool', names)
        status = await call({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                             'params': {'name': 'gameser_status', 'arguments': {}}})
        self.assertIn('installing', status['result']['content'][0]['text'])
        created = await call({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                              'params': {'name': 'gameser_create_task',
                                         'arguments': {'name': 'MCP game', 'links': ['https://example.com/a.zip']}}})
        self.assertIn('MCP game', created['result']['content'][0]['text'])
        jobs = await call({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
                           'params': {'name': 'gameser_list_jobs', 'arguments': {}}})
        self.assertIn('MCP game', jobs['result']['content'][0]['text'])
        unknown = await call({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call',
                              'params': {'name': 'nope', 'arguments': {}}})
        self.assertTrue(unknown['result']['isError'])
        missing = await call({'jsonrpc': '2.0', 'id': 7, 'method': 'no/such/method'})
        self.assertEqual(missing['error']['code'], -32601)
        batch = await call([{'jsonrpc': '2.0', 'id': 8, 'method': 'ping'},
                            {'jsonrpc': '2.0', 'method': 'notifications/initialized'}])
        self.assertEqual(batch, [{'jsonrpc': '2.0', 'id': 8, 'result': {}}])
        status, raw = await self.request('/mcp', 'POST', auth,
                                         json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        self.assertEqual((status, raw), (202, b''))

    async def test_update_routes_and_mcp_tools(self):
        auth = {'Authorization': f'Bearer {self.web.token}', 'Content-Type': 'application/json'}
        status, body = await self.request('/api/update/status', headers=auth)
        self.assertEqual((status, json.loads(body)['running']), (200, False))
        fake = {'current': '1.5.0', 'latest': '9.9.9', 'update_available': True,
                'changelog': '', 'url': '', 'published_at': None, 'asset': None}
        with mock.patch.object(gameser_update, 'check', return_value=fake):
            status, body = await self.request('/api/update', headers=auth)
        self.assertEqual((status, json.loads(body)['latest']), (200, '9.9.9'))

        class StubUpdate:
            def __init__(self):
                self.state = {'running': False, 'phase': 'idle', 'progress': 0,
                              'detail': '', 'result': None, 'error': None}

            def status(self):
                return dict(self.state)

            def start(self):
                if self.state['running']:
                    return False
                self.state.update(running=True, phase='checking')
                return True

        self.web.update = StubUpdate()
        status, body = await self.request('/api/update', 'POST', auth, json.dumps({}))
        self.assertEqual((status, json.loads(body)['started']), (200, True))
        status, body = await self.request('/api/update', 'POST', auth, json.dumps({}))
        self.assertEqual(json.loads(body)['started'], False)

        async def call(payload):
            status, raw = await self.request('/mcp', 'POST', auth, json.dumps(payload))
            return json.loads(raw)

        tools = await call({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        names = {tool['name'] for tool in tools['result']['tools']}
        for name in ('gameser_check_update', 'gameser_apply_update', 'gameser_update_status'):
            self.assertIn(name, names)
        result = await call({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                             'params': {'name': 'gameser_update_status', 'arguments': {}}})
        self.assertIn('running', result['result']['content'][0]['text'])
