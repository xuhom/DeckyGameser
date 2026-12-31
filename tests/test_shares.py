import io
import json
import unittest
from unittest.mock import patch

from py_modules import gameser_shares as shares


class Response(io.BytesIO):
    status = 200

    def getheader(self, name, default=None):
        return {'Content-Type': 'application/json; charset=utf-8'}.get(name, default)


class ShareTests(unittest.TestCase):
    url = 'https://pan.baidu.com/s/fixture'
    settings = {'share_resolver_url': 'http://127.0.0.1:8080/resolve',
                'share_resolver_token': 'fixture-token'}

    def test_exact_provider_hosts(self):
        self.assertEqual(shares.share_provider(self.url), 'baidu')
        self.assertEqual(shares.share_provider('https://PAN.QUARK.CN/s/test'), 'quark')
        for host in ('115.com', '115cdn.com', 'anxia.com'):
            self.assertEqual(shares.share_provider(f'https://{host}/s/test'), '115')
        for url in ('http://pan.baidu.com/s/x', 'https://pan.baidu.com.example.org/s/x',
                    'https://pan.baidu.com@outside.test/s/x', 'https://@pan.baidu.com/s/x',
                    'https://pan.baidu.com:8443/s/x', 'https://pan.baidu.com/s/x#frag',
                    'https://pan.baidu.com\\@outside.test/x'):
            with self.subTest(url=url):
                self.assertIsNone(shares.share_provider(url))

    def test_resolver_url_trust_boundary(self):
        for url in ('https://resolver.example.net:8443/resolve',
                    'http://localhost:8765/resolve', 'http://[::1]:8765/resolve'):
            self.assertTrue(shares.validate_resolver_url(url).hostname)
        for url in ('http://resolver.example.net', 'http://localhost.example.net',
                    'http://192.168.1.10', 'https://169.254.169.254',
                    'https://user:pw@resolver.example.net/resolve',
                    'http://[::1].example.net/resolve',
                    'https://resolver.example.net/resolve?',
                    'https://resolver.example.net/resolve#',
                    'https://resolver.example.net:0/resolve'):
            with self.subTest(url=url), self.assertRaises(shares.ShareResolutionError):
                shares.validate_resolver_url(url)

    @patch.object(shares, '_connection')
    def test_sends_only_expected_fields_and_preserves_resolver_order(self, connection):
        files = [{'name': f'example.zip.{i:03d}',
                  'url': f'https://files.example.net/{i}?signed=true'} for i in range(1, 3)]
        conn = connection.return_value
        conn.getresponse.return_value = Response(json.dumps({'files': files}).encode())
        self.assertEqual(shares.resolve_share(self.url, 'code', 'game', self.settings), files)
        method, target = conn.request.call_args.args
        self.assertEqual((method, target), ('POST', '/resolve'))
        kwargs = conn.request.call_args.kwargs
        self.assertEqual(json.loads(kwargs['body']), {'provider': 'baidu', 'share_url': self.url,
                                                     'access_code': 'code', 'kind': 'game'})
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer fixture-token')
        conn.close.assert_called_once()

    @patch.object(shares, '_connection')
    def test_rejects_redirect_without_sending_another_request(self, connection):
        conn = connection.return_value
        response = Response(b'server-private-error')
        response.status = 307
        conn.getresponse.return_value = response
        with self.assertRaisesRegex(shares.ShareResolutionError, '重定向') as error:
            shares.resolve_share(self.url, 'secret-code', 'rom', self.settings)
        self.assertNotIn('secret', str(error.exception))
        conn.request.assert_called_once()
        conn.close.assert_called_once()

    @patch.object(shares, '_connection')
    def test_rejects_malformed_or_unsafe_file_responses(self, connection):
        good = {'name': 'Game.zip', 'url': 'https://files.example.net/token'}
        bad = [{'files': []}, {'files': [good, {**good, 'name': 'game.ZIP'}]},
               {'files': [{**good, 'name': '../bad.zip'}]},
               {'files': [{**good, 'url': 'https://127.0.0.1/private'}]},
               {'files': [{**good, 'url': 'http://files.example.net/file'}]},
               {'files': [{**good, 'headers': {'Cookie': 'secret'}}]},
               {'files': [good] * 129}]
        conn = connection.return_value
        for data in [*(json.dumps(value).encode() for value in bad),
                     b'{"files": [], "files": []}', b'x' * (shares._MAX_RESPONSE + 1)]:
            with self.subTest(length=len(data)), self.assertRaises(shares.ShareResolutionError):
                conn.getresponse.return_value = Response(data)
                shares.resolve_share(self.url, '', 'game', self.settings)

    @patch.object(shares, '_connection')
    def test_invalid_request_never_connects(self, connection):
        for url, access_code, kind, settings in (
                (self.url, 'access', 'game', {}),
                ('https://other.example.net/x', 'access', 'game', self.settings),
                (self.url, 'bad\ncode', 'game', self.settings),
                (self.url, 'access', 'unknown', self.settings),
                (self.url, 'access', 'game', {**self.settings, 'share_resolver_token': 'bad\r\ntoken'})):
            with self.assertRaises(shares.ShareResolutionError):
                shares.resolve_share(url, access_code, kind, settings)
        connection.assert_not_called()

    @patch.object(shares.socket, 'getaddrinfo')
    def test_resolver_dns_rejects_mixed_answers(self, getaddrinfo):
        getaddrinfo.return_value = [(2, 1, 6, '', ('8.8.8.8', 443)),
                                    (2, 1, 6, '', ('127.0.0.1', 443))]
        parsed = shares.validate_resolver_url('https://resolver.example.net/resolve')
        with self.assertRaises(shares.ShareResolutionError):
            shares._connection(parsed)

    @patch.object(shares.socket, 'socket')
    @patch.object(shares.socket, 'getaddrinfo')
    def test_connection_uses_validated_dns_address(self, getaddrinfo, socket):
        sockaddr = ('8.8.8.8', 8443)
        getaddrinfo.return_value = [(2, 1, 6, '', sockaddr)]
        parsed = shares.validate_resolver_url('https://resolver.example.net:8443/resolve')
        conn = shares._connection(parsed)
        self.assertEqual(conn.host, 'resolver.example.net')
        self.assertEqual(conn._create_connection(('resolver.example.net', 8443), 10, None),
                         socket.return_value)
        socket.return_value.connect.assert_called_once_with(sockaddr)
        getaddrinfo.assert_called_once()
