"""Validate and arrange extracted game files inside the queue-owned directory."""

import json
import os
import re
import shutil
import stat
from pathlib import Path


_ENTRY_ERROR = '找到多个可执行文件，无法自动选择。请在 WebUI 的"启动文件"字段中指定压缩包内的相对路径（如 Dinghai/Project.exe）。'
_NO_EXECUTABLE_ERROR = '压缩包内未找到可执行文件（.exe/.sh/.x86_64）。请确认下载的是完整游戏而非资源包，或联系发布者获取可执行文件。'
_AUX_DIRS = {
    'macosx', 'redist', 'redists', 'redistributables', 'commonredist', 'prerequisites',
    'dotnet', 'directx', 'support', 'installers', 'plugin', 'plugins', 'tools',
}
_AUX_NAMES = re.compile(
    r'^(?:unitycrashhandler(?:32|64)?$|setup|install|unins|uninstall|redist|vcredist|dxsetup|crash|'
    r'ue4prereq|ueprereq|dotnet|eosbootstrapper|eacsetup|easyanticheat|'
    r'config|settings|benchmark)|(?:settings|config|configuration|setup|installer|'
    r'uninstaller|prerequisites|crashreporter|crashhandler(?:32|64)?|networkdiagnosticstool|updater|bootstrapper)$'
)
_SAFE_SEPARATORS = ' ._()+-'


def _safe_wrapper(name):
    return (bool(name) and name[0] not in '.- ' and name[-1] not in '. '
            and not any(c in '/\\:<>"|?*' or ord(c) < 32 or 127 <= ord(c) <= 159
                        for c in name))


def _title_folder(title):
    title = ''.join(c if c.isalnum() or c in _SAFE_SEPARATORS else ' ' for c in title)
    title = ' '.join(title.split()).strip(' .-')
    # Limit bytes rather than characters; multibyte names must fit Unix NAME_MAX.
    return title.encode('utf-8')[:180].decode('utf-8', errors='ignore').rstrip(' .') or 'Game'


def check_entry(root: Path, relative: str) -> Path:
    """Return a regular file inside root, refusing symlinks in any component."""
    if not isinstance(relative, str) or '\\' in relative or '\0' in relative:
        raise ValueError(_ENTRY_ERROR)
    path = Path(relative)
    if not path.parts or path.is_absolute() or '..' in path.parts or not root.is_dir() or root.is_symlink():
        raise ValueError(_ENTRY_ERROR)
    target = root
    for index, component in enumerate(path.parts):
        target /= component
        try:
            mode = target.lstat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError(_ENTRY_ERROR) from None
        if not (stat.S_ISREG(mode) if index == len(path.parts) - 1 else stat.S_ISDIR(mode)):
            raise ValueError(_ENTRY_ERROR)
    return target


def _token(value):
    return ''.join(c for c in value.casefold() if c.isalnum())


def _program_kind(path, mode, *, manual=False):
    suffix = path.suffix.lower()
    name = path.name.lower()
    
    # 常见游戏启动器名称（忽略大小写）
    common_launchers = {'start', 'game', 'launch', 'play', 'run', 'main', 'begin'}
    
    if not manual and suffix not in ('.exe', '.sh', '.appimage', '.x86_64', '.x86', ''):
        # 如果没有常见启动器名称，且扩展名不是游戏相关的，跳过
        if name not in common_launchers and not any(name.startswith(c) for c in common_launchers):
            return 0
    
    if not manual and not suffix and not mode & 0o111:
        return 0
    
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return 0
    
    with os.fdopen(fd, 'rb') as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return 0
        magic = file.read(4)
    
    if suffix == '.exe':
        return 3 if magic.startswith(b'MZ') else 0
    if magic == b'\x7fELF':
        return 3
    if magic.startswith(b'#!'):
        return 2
    return 0


def _rank(path, relative, anchors, mode):
    token = _token(path.stem)
    # Unity bundles tools such as ffmpeg under <player>_Data/StreamingAssets.
    if any(part.casefold() == 'streamingassets' and parent.casefold().endswith('_data')
           for parent, part in zip(relative.parts, relative.parts[1:-1])):
        return None
    if (_AUX_NAMES.search(token) or any(_token(part) in _AUX_DIRS for part in relative.parts[:-1])):
        return None
    kind = _program_kind(path, mode)
    if not kind:
        return None
    base = re.sub(r'(?:win(?:32|64)(?:shipping|release)?|linux(?:64|x8664)?(?:shipping|release)?|'
                  r'x8664|shipping|release)$', '', token)
    match = 2 if token in anchors else 1 if base in anchors else 0
    # Do not break ties alphabetically, by size, or by timestamps. All can
    # select the wrong program in archives shipping multiple genuine games.
    return match, kind


def prepare_install(stage: Path, extracted: Path, title: str, override='', check=lambda: None) -> Path:
    """For direct writes both paths are the final UUID envelope; legacy callers may pass a child."""
    direct = stage == extracted
    if (stage.is_symlink() or extracted.is_symlink() or not extracted.is_dir()
            or not direct and (extracted.parent != stage or list(stage.iterdir()) != [extracted])):
        raise ValueError('解压临时目录无效。')
    children = list(extracted.iterdir())
    wrapper = (children[0] if len(children) == 1 and not children[0].is_symlink()
               and children[0].is_dir() and _safe_wrapper(children[0].name) else None)
    payload = wrapper or extracted
    anchors = {_token(title), _token(wrapper.name) if wrapper else ''} - {''}
    manual = check_entry(extracted, override) if override else None
    best = None
    entry = None
    ambiguous = False
    found_candidates = False
    directories = [extracted]
    while directories:
        for path in directories.pop().iterdir():
            check()
            info = path.lstat()
            mode = info.st_mode
            if stat.S_ISDIR(mode):
                directories.append(path)
            elif not stat.S_ISREG(mode) or info.st_nlink != 1:
                raise ValueError('解压文件不得包含链接或特殊文件。')
            elif manual is None:
                rank = _rank(path, path.relative_to(extracted), anchors, mode)
                if rank is not None:
                    found_candidates = True
                    if best is None or rank > best:
                        best, entry, ambiguous = rank, path, False
                    elif rank == best:
                        ambiguous = True

    if manual is not None and _program_kind(manual, manual.stat().st_mode, manual=True):
        entry = manual
    if entry is None or ambiguous:
        if not found_candidates and not manual:
            raise ValueError(_NO_EXECUTABLE_ERROR)
        # Collect all executable candidates for user selection
        candidates = []
        directories = [extracted]
        while directories:
            for path in directories.pop().iterdir():
                check()
                info = path.lstat()
                mode = info.st_mode
                if stat.S_ISDIR(mode):
                    directories.append(path)
                elif stat.S_ISREG(mode) and info.st_nlink == 1:
                    rank = _rank(path, path.relative_to(extracted), anchors, mode)
                    if rank is not None:
                        relative_path = path.relative_to(extracted)
                        candidates.append(str(relative_path))
        
        if not candidates:
            raise ValueError(_NO_EXECUTABLE_ERROR)
        
        # Return error with candidate list for UI to display
        error_data = {
            'error': 'multiple_executables',
            'candidates': sorted(candidates)[:50],  # Limit to 50 to avoid huge lists
            'message': _ENTRY_ERROR
        }
        raise ValueError(json.dumps(error_data, ensure_ascii=False))
    
    if entry.suffix.lower() != '.exe':
        entry.chmod((entry.stat().st_mode & 0o777) | 0o100)

    name = wrapper.name if wrapper else _title_folder(title)
    check()
    if direct:
        if not wrapper:
            # No single common root. Group the existing directory entries without
            # rewriting file contents or moving the final directory itself.
            folder = stage / name
            suffix = 2
            while folder.exists():
                folder = stage / f'{name} ({suffix})'
                suffix += 1
            folder.mkdir(mode=0o755)
            for child in children:
                check()
                child.rename(folder / child.name)
            name = folder.name
    else:
        payload.rename(stage / name)
        if wrapper:
            extracted.rmdir()
    return Path(name) / entry.relative_to(payload)


def _entries(path):
    """Second-level directory names; loose files alone never anchor a match."""
    return {p.name for p in path.iterdir() if p.is_dir() and not p.is_symlink()}


def align_update_source(staging, target, threshold=0.8, check=lambda: None):
    """Pick the effective source root inside a freshly extracted update archive.

    Archives often wrap everything in a single top-level directory (e.g. a
    versioned folder like Game1.Build20270102). Descend through such wrappers
    and pick the level whose entries best match the existing game directory;
    the match rate (Jaccard similarity of directory names) must reach
    `threshold`, otherwise the update is refused before anything is written.
    An empty target directory has nothing to compare and is always accepted.
    """
    staging = Path(staging)
    target = Path(target)
    if not staging.is_dir() or staging.is_symlink():
        raise ValueError('更新临时目录无效。')
    target_entries = _entries(target) if target.is_dir() else set()
    structured = bool(target_entries)  # a directory-only target anchors the match
    candidates = []
    root = staging
    for _ in range(4):
        candidates.append(root)
        children = [p for p in root.iterdir() if not p.is_symlink()]
        dirs = [p for p in children if p.is_dir()]
        if len(dirs) == 1 and len(children) == 1:
            root = dirs[0]
            continue
        break
    best = None
    for depth, cand in enumerate(candidates):
        check()
        entries = _entries(cand)
        if not entries and not structured:
            # Nothing to align against: a file-only payload updates as-is.
            return cand
        union = entries | target_entries
        match = len(entries & target_entries) / len(union) if union else 0.0
        if best is None or match > best[0]:
            best = (match, depth, cand, entries)
    match, _, cand, entries = best
    if not entries:
        raise ValueError('压缩包内容为空，更新已取消。')
    if target_entries and match < threshold:
        raise ValueError(
            f'更新已取消：目录匹配度 {match:.0%} 低于要求的 {threshold:.0%}。'
            f'原目录二级目录：{", ".join(sorted(target_entries)) or "（空）"}；'
            f'压缩包二级目录：{", ".join(sorted(entries)) or "（无）"}。')
    return cand


def merge_update(source, target, check=lambda: None):
    """Merge an aligned source root into the existing game directory.

    Overwrites files that exist in the update, keeps files that do not, and
    refuses symlinks and file/directory type conflicts. Never deletes the
    target directory itself.
    """
    source = Path(source)
    target = Path(target)
    if not source.is_dir() or source.is_symlink() or not target.is_dir() or target.is_symlink():
        raise ValueError('更新源或目标目录无效。')
    for entry in sorted(source.iterdir()):
        check()
        if entry.is_symlink():
            raise ValueError(f'压缩包内含符号链接（{entry.name}），更新已拒绝。')
        dest = target / entry.name
        if dest.is_symlink():
            raise ValueError(f'目标目录内存在符号链接（{entry.name}），更新已拒绝。')
        if entry.is_dir():
            if dest.exists() and not dest.is_dir():
                raise ValueError(f'目标 {entry.name} 类型冲突（文件与目录），更新已拒绝。')
            shutil.copytree(entry, dest, dirs_exist_ok=True)
        else:
            if dest.is_dir():
                raise ValueError(f'目标 {entry.name} 类型冲突（目录与文件），更新已拒绝。')
            if dest.exists():
                dest.unlink()
            shutil.copy2(entry, dest)
