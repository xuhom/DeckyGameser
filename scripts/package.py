from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


root = Path(__file__).resolve().parents[1]
files = ('dist/index.js', 'main.py', 'package.json', 'plugin.json', 'LICENSE', 'README.md', 'README.en.md',
         'web/index.html', 'web/app.js', 'web/i18n.js', 'web/style.css',
         'py_modules/gameser_queue.py', 'py_modules/gameser_sources.py', 'py_modules/gameser_stream_zip.py',
         'py_modules/gameser_web.py', 'py_modules/gameser_art.py', 'py_modules/gameser_settings.py',
         'py_modules/gameser_rom.py', 'py_modules/gameser_shares.py', 'py_modules/gameser_cloud.py',
         'py_modules/gameser_baidu.py', 'py_modules/gameser_quark.py',
         'py_modules/gameser_layout.py', 'py_modules/gameser_login.py',
         'py_modules/gameser_cloudtools.py', 'py_modules/gameser_mcp.py',
         'py_modules/gameser_update.py')
for name in files:
    if not (root / name).is_file():
        raise SystemExit(f'Missing package input: {name}')
output = root / 'dist' / 'DeckyGameser.zip'
with ZipFile(output, 'w', compression=ZIP_DEFLATED) as package:
    for name in files:
        package.write(root / name, f'DeckyGameser/{name}')
with ZipFile(output) as package:
    if package.testzip() is not None:
        raise SystemExit('Package integrity check failed')
print(output)
