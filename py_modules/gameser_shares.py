"""Resolve an authorized cloud share through an administrator-operated service.

Only resolver requests carry the optional resolver bearer token. Returned files
enter the ordinary direct downloader, which pins DNS for every download hop.
No provider account login, cookie handling, or share-page scraping is performed.
"""

import http.client
import ipaddress
import json
import re
import socket
import time
import unicodedata
from urllib.parse import quote, urlsplit

if __package__:
    from .gameser_sources import _direct_url, _filename, _public_address
else:
    from gameser_sources import _direct_url, _filename, _public_address


SHARE_PROVIDERS = {'pan.baidu.com': 'baidu', 'pan.quark.cn': 'quark',
                   '115.com': '115', '115cdn.com': '115', 'anxia.com': '115'}
_MAX_RESPONSE = 256 * 1024
_TIMEOUT = 10
_TOKEN = re.compile(r'[A-Za-z0-9._~+/\-]+=*')
_DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', re.I | re.ASCII)


class ShareResolutionError(ValueError):
    """Safe-to-display failure (never includes credentials or server payloads)."""


def _safe_text(value, limit):
    return (isinstance(value, str) and len(value) <= limit
            and not any(unicodedata.category(c) in {'Cc', 'Cs'} for c in value))


def _safe_url(value, limit):
    return (_safe_text(value, limit) and bool(value)
            and not any(c.isspace() or c in '\\#' for c in value))


def share_provider(url):
    """Return the exact HTTPS share provider or None for other URLs."""
    if not _safe_url(url, 4096):
        return None
    try:
        return SHARE_PROVIDERS.get(_direct_url(url).hostname)
    except ValueError:
        return None


def _literal_ip(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _loopback_ip(ip):
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _loopback_host(host):
    ip = _literal_ip(host)
    return host == 'localhost' or (ip is not None and _loopback_ip(ip))


def _ascii_host(host):
    if not host or '%' in host:
        raise ValueError('Invalid host')
    if _literal_ip(host) is not None:
        return host
    host = host.encode('idna').decode('ascii').lower()
    if len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in host.split('.')):
        raise ValueError('Invalid hostname')
    return host


def validate_resolver_url(value):
    """Check local config syntax; resolved IPs are checked again at connect time."""
    message = '分享解析服务地址必须为不含凭据、查询参数或片段的 HTTPS，或本机回环 HTTP。'
    if not _safe_url(value, 4096) or '?' in value:
        raise ShareResolutionError(message)
    try:
        parsed = urlsplit(value)
        host = _ascii_host(parsed.hostname)
        ip = _literal_ip(host)
        authority = (r'\[[0-9A-Fa-f:.]+\](?::[0-9]+)?' if isinstance(ip, ipaddress.IPv6Address)
                     else r'[^\[\]:]+(?::[0-9]+)?')
        if (parsed.scheme not in {'http', 'https'} or parsed.username is not None
                or parsed.password is not None or not re.fullmatch(authority, parsed.netloc) or parsed.port == 0
                or (parsed.scheme == 'http' and not _loopback_host(parsed.hostname))
                or (ip is not None and not (_loopback_ip(ip) or _public_address(str(ip))))):
            raise ValueError('Invalid resolver origin')
    except (ValueError, UnicodeError):
        raise ShareResolutionError(message) from None
    return parsed


def _connection(parsed):
    host = _ascii_host(parsed.hostname)
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    loopback = _loopback_host(parsed.hostname)
    if not addresses or any(not (_loopback_ip(ipaddress.ip_address(row[4][0])) if loopback
                                 else _public_address(row[4][0])) for row in addresses):
        raise ShareResolutionError('分享解析服务地址解析到了不允许的网络。')

    def connect(_address, timeout, source_address):
        deadline = time.monotonic() + timeout
        for family, socktype, proto, _, sockaddr in addresses:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(remaining)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                return sock
            except OSError:
                sock.close()
        raise OSError('Unable to connect to share resolver')

    connection_type = (http.client.HTTPSConnection if parsed.scheme == 'https'
                       else http.client.HTTPConnection)
    conn = connection_type(host, port=port, timeout=_TIMEOUT)
    conn._create_connection = connect
    return conn


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate object key')
        result[key] = value
    return result


def _files(data):
    try:
        result = json.loads(data.decode('utf-8'), object_pairs_hook=_unique_object)
        if not isinstance(result, dict) or set(result) != {'files'}:
            raise ValueError('Invalid result')
        files = result['files']
        if not isinstance(files, list) or not 1 <= len(files) <= 128:
            raise ValueError('Invalid file count')
        names = set()
        for entry in files:
            if not isinstance(entry, dict) or set(entry) != {'url', 'name'}:
                raise ValueError('Invalid file entry')
            name, url = entry['name'], entry['url']
            if not _safe_text(name, 255) or not _safe_url(url, 16384):
                raise ValueError('Invalid file fields')
            key = unicodedata.normalize('NFC', _filename(name)).casefold()
            host = _ascii_host(_direct_url(url).hostname)
            ip = _literal_ip(host)
            if (key in names or host == 'localhost' or host.endswith('.localhost')
                    or (ip is not None and not _public_address(str(ip)))):
                raise ValueError('Unsafe file entry')
            names.add(key)
        return files
    except (ValueError, RecursionError):
        raise ShareResolutionError('分享解析服务返回了无效或不安全的文件列表。') from None


def resolve_share(share_url, access_code, kind, settings):
    """POST to the configured resolver; return ordered {name, url} file records.

    `kind` is `game` or `rom`; an empty string represents no access code.
    The response must be UTF-8 JSON with one `files` key and no download headers.
    """
    provider = share_provider(share_url)
    if not provider or kind not in ('game', 'rom') or not _safe_text(access_code, 512):
        raise ShareResolutionError('网盘分享链接、提取码或任务类型无效。')
    endpoint = settings.get('share_resolver_url', '')
    if not endpoint:
        raise ShareResolutionError('未配置授权分享解析服务：请配置服务，或改用本地挂载或 HTTPS 直链。')
    parsed = validate_resolver_url(endpoint)
    token = settings.get('share_resolver_token', '')
    if not isinstance(token, str) or len(token) > 4096 or (token and not _TOKEN.fullmatch(token)):
        raise ShareResolutionError('分享解析服务令牌格式无效。')
    body = json.dumps({'provider': provider, 'share_url': share_url,
                       'access_code': access_code, 'kind': kind}).encode('utf-8')
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json',
               'Accept-Encoding': 'identity', 'Connection': 'close'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    conn = None
    try:
        deadline = time.monotonic() + _TIMEOUT
        conn = _connection(parsed)
        if time.monotonic() >= deadline:
            raise TimeoutError
        path = quote(parsed.path or '/', safe="/%:@!$&'()*+,;=-._~")
        conn.request('POST', path, body=body, headers=headers)
        with conn.getresponse() as response:
            if 300 <= response.status < 400:
                raise ShareResolutionError('分享解析服务不得重定向。')
            if response.status in {401, 403}:
                raise ShareResolutionError('分享解析服务拒绝访问，请检查授权和提取码。')
            if response.status != 200:
                raise ShareResolutionError('分享解析服务未能解析此链接。')
            content_type = response.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
            encoding = response.getheader('Content-Encoding', 'identity').strip().lower()
            size = response.getheader('Content-Length')
            if (content_type != 'application/json' or encoding != 'identity'
                    or (size is not None and (not re.fullmatch(r'[0-9]{1,12}', size)
                                              or int(size) > _MAX_RESPONSE))):
                raise ShareResolutionError('分享解析服务必须返回大小受限的未压缩 JSON。')
            data = bytearray()
            while len(data) <= _MAX_RESPONSE:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                chunk = response.read1(min(16384, _MAX_RESPONSE + 1 - len(data)))
                if time.monotonic() >= deadline:
                    raise TimeoutError
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > _MAX_RESPONSE or (size is not None and len(data) != int(size)):
                raise ShareResolutionError('分享解析服务响应过大或不完整。')
    except TimeoutError:
        raise ShareResolutionError('连接分享解析服务超时。') from None
    except (OSError, http.client.HTTPException):
        raise ShareResolutionError('无法连接分享解析服务。') from None
    finally:
        if conn is not None:
            conn.close()
    return _files(data)
