import base64
import json
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
import ssl
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener


API = 'https://www.steamgriddb.com/api/v2'
MAX_IMAGE = 3 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(url, limit, headers=None):
    context = ssl.create_default_context()
    bundle = '/etc/ssl/certs/ca-certificates.crt'
    if not context.cert_store_stats()['x509_ca'] and Path(bundle).is_file():
        context.load_verify_locations(bundle)
    opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=context))
    request = Request(url, headers={'User-Agent': 'DeckyGameser/0.5.1', **(headers or {})})
    with opener.open(request, timeout=8) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('素材超过大小限制')
    return raw


def _metadata(url):
    try:
        value = json.loads(fetch(url, 2 * 1024 * 1024))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _title(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _store(name, appid):
    ids = [appid] if appid else []
    if not ids:
        for lang in ('schinese', 'english'):
            hits = _metadata('https://store.steampowered.com/api/storesearch/?term=' + quote(name, safe='') + f'&l={lang}&cc=US')
            ids = [hit['id'] for hit in hits.get('items', []) if hit.get('type') == 'app'
                   and type(hit.get('id')) is int and _title(hit.get('name', '')) == _title(name)][:20]
            if ids:
                break
    if not ids:
        return {}
    query = dict(ids=[dict(appid=i) for i in ids], context=dict(language='schinese', country_code='US'),
                 data_request=dict(include_assets=True, include_assets_without_overrides=True, include_release=True))
    data = _metadata('https://api.steampowered.com/IStoreBrowseService/GetItems/v1/?input_json=' + quote(json.dumps(query)))
    games = [g for g in data.get('response', {}).get('store_items', []) if g.get('appid') in ids
             and g.get('success') == 1 and g.get('type') == 0 and g.get('item_type') == 0]
    def released(g):
        return g.get('release', {}).get('steam_release_date') or 0
    if not appid:
        games = [g for g in games if not g.get('release', {}).get('is_coming_soon') and released(g) <= time.time()]
    return max(games, key=lambda g: (released(g), g['appid']), default={})


def _paths(meta, assets, key):
    for scale, suffix in (('image2x', '_2x'), ('image', '')):
        localized = meta.get(key, {}).get(scale, {})
        official = assets.get(key + suffix, '')
        for lang in ('schinese', 's_chinese'):
            yield localized.get(lang)
        if 'schinese' in official or 's_chinese' in official:
            yield official
        yield localized.get('english')
        yield official
        yield localized.get('tchinese')
        if key == 'library_header':
            yield assets.get('header' + suffix)


def _steam(name, appid, cover_only):
    game = _store(name, appid)
    appid = appid or game.get('appid')
    if type(appid) is not int or not 0 < appid < 2**31:
        return []
    # The store response often omits library_header and library_logo. Only
    # obtain filenames from the index, never follow third-party URLs.
    index = _metadata(f'https://api.steamcmd.net/v1/info/{appid}')
    common = index.get('data', {}).get(str(appid), {}).get('common', {})
    meta = common.get('library_assets_full') or {}
    assets = game.get('assets_without_overrides') or game.get('assets') or {}
    def load(pair):
        slot, key = pair
        for path in dict.fromkeys(_paths(meta, assets, key)):
            if not path or not re.fullmatch(r'(?:[0-9a-f]{40}/)?[a-zA-Z0-9_-]{1,120}\.(?:png|jpg|jpeg)', path):
                continue
            try:
                raw = fetch(f'https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{appid}/{path}', MAX_IMAGE)
            except (OSError, ValueError):
                continue
            ext = 'png' if raw.startswith(b'\x89PNG\r\n\x1a\n') else 'jpg' if raw.startswith(b'\xff\xd8\xff') else None
            if ext:
                return dict(type=slot, extension=ext, data=base64.b64encode(raw).decode('ascii'))
    keys = ('library_capsule', 'library_hero', 'library_logo', 'library_header')
    with ThreadPoolExecutor(max_workers=4) as pool:
        return [image for image in pool.map(load, enumerate(keys[:1] if cover_only else keys)) if image]


def artwork(name, game_id, api_key, *, cover_only=False, steam_id=None):
    if game_id is None:
        try:
            result = _steam(name, steam_id, cover_only)
        except (TypeError, AttributeError, KeyError, ValueError, OSError):
            result = []
        if result or steam_id is not None:
            return result
    if not api_key:
        return []
    headers = {'Authorization': f'Bearer {api_key}', 'Accept': 'application/json'}

    def query(path):
        return json.loads(fetch(API + path, 1024 * 1024, headers)).get('data', [])

    if game_id is None:
        hits = query('/search/autocomplete/' + quote(name, safe=''))
        matches = [item for item in hits if item.get('name', '').casefold() == name.casefold()]
        if len(matches) != 1 or type(matches[0].get('id')) is not int:
            return []
        game_id = matches[0]['id']
    result = []
    for slot, path, filters in ((0, 'grids', 'dimensions=600x900'), (1, 'heroes', ''),
                                (2, 'logos', ''), (3, 'grids', 'dimensions=920x430,460x215')):
        if cover_only and slot != 0:
            break
        try:
            for asset in query(f'/{path}/game/{game_id}?nsfw=false&humor=false&' + filters)[:5]:
                url = asset.get('url', '')
                parts = urlsplit(url)
                if parts.scheme != 'https' or parts.netloc != 'cdn2.steamgriddb.com':
                    continue
                try:
                    raw = fetch(url, MAX_IMAGE)
                except (OSError, ValueError):
                    continue
                extension = ('png' if raw.startswith(b'\x89PNG\r\n\x1a\n') else
                             'jpg' if raw[:3] == b'\xff\xd8\xff' else '')
                if extension:
                    result.append({'type': slot, 'extension': extension,
                                   'data': base64.b64encode(raw).decode('ascii')})
                    break
        except (URLError, OSError, ValueError, TypeError, AttributeError):
            continue
    if cover_only and not result:
        try:
            game = query(f'/games/id/{game_id}?platformdata=steam')
            apps = game['external_platform_data']['steam']
            if len(apps) != 1 or not re.fullmatch(r'[0-9]+', str(apps[0]['id'])):
                return []
            images = apps[0]['metadata']['library_capsule_full']['image']
            for language in ('schinese', 'english', 'tchinese'):
                path = images.get(language, '')
                if not re.fullmatch(r'[a-f0-9]{40}/library_capsule(?:_[a-z]+)?\.jpg', path):
                    continue
                try:
                    raw = fetch(f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{apps[0]['id']}/{path}", MAX_IMAGE)
                except (OSError, ValueError):
                    continue
                if raw.startswith(b'\xff\xd8\xff'):
                    return [{'type': 0, 'extension': 'jpg', 'data': base64.b64encode(raw).decode('ascii')}]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return []
    return result
