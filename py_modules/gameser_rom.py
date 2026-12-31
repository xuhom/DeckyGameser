import errno
from pathlib import Path
from urllib.parse import unquote, urlsplit

from gameser_sources import (_cache_file, _direct_url, _download_direct, _download_local, _filename,
                             _limit, _path_parts, _GIB)


def download_rom(job, stage, progress, check, settings):
    volumes = job.get('volumes') or []
    direct = 'local_paths' not in job
    if direct:
        if len(volumes) > 1:
            raise ValueError('Switch ROM tasks accept one .nsp or .xci file.')
        source = volumes[0]['url'] if volumes else job.get('url')
        parsed = _direct_url(source)
        name = _filename(volumes[0]['name'] if volumes else unquote(parsed.path.rsplit('/', 1)[-1]))
        identity = source
    else:
        if len(job['local_paths']) != 1:
            raise ValueError('Switch ROM tasks accept one .nsp or .xci file.')
        source = _path_parts(job['local_paths'][0])
        name = _filename(source[-1])
        mount = settings.get('local_root', '')
        if not Path(mount).is_absolute():
            raise ValueError('Invalid local download spool.')
        identity = mount + '/' + '/'.join(source)
    if Path(name).suffix.lower() not in ('.nsp', '.xci'):
        raise ValueError('Switch ROM tasks accept one .nsp or .xci file.')
    budget = _limit(settings, 'max_download_bytes', 256 * _GIB)
    cache = Path(settings['download_dir'])
    if not cache.is_absolute() or cache.is_symlink():
        raise ValueError('Invalid download cache.')
    cache.mkdir(mode=0o700, exist_ok=True)
    if cache.stat().st_mode & 0o077:
        raise ValueError('ROM download cache must be private.')
    files = _cache_file(cache, 0, identity)

    def report(count, total):
        progress(min(94, int(95 * count / total)) if total else 0, 'Downloading Switch ROM')

    check()
    size = (_download_direct(source, *files, budget, check, report) if direct else
            _download_local(mount, source, *files, budget, check, report))
    if size <= 0:
        raise ValueError('Empty Switch ROM file.')
    check()
    target = stage / name
    try:
        target.hardlink_to(files[0])
    except OSError as error:
        if error.errno not in (errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP):
            raise
        # Distinct volumes may not support links; retain the cache until promotion.
        with files[0].open('rb') as source_file, target.open('xb') as output:
            while chunk := source_file.read(1024 * 1024):
                check()
                output.write(chunk)
    check()
    progress(100, 'ROM downloaded')
