"""Build the Mac control app. A hosted build contains only its service origin."""
import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit

from dotenv import dotenv_values

root = Path(__file__).resolve().parents[1]
src = root / 'native/Sparkie'
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--origin', help='HTTPS origin for a standalone client build')
parser.add_argument('--install', action='store_true', help='install for this user')
args = parser.parse_args()
settings = {}
if args.origin:
    url = urlsplit(args.origin)
    if url.scheme != 'https' or not url.hostname or url.username is not None or args.origin != 'https://' + url.netloc:
        parser.error('Use an HTTPS origin without a path or credentials')
    settings['ServiceOrigin'] = args.origin
else:
    port = int(os.getenv('SPARKIE_WEB_PORT') or dotenv_values(root / '.env').get('SPARKIE_WEB_PORT') or 5178)
    settings.update(LocalRoot=str(root), ServiceOrigin=f'http://127.0.0.1:{port}')
install_dir = Path.home() / 'Applications'
if args.origin:
    install_dir = install_dir / 'Sparkie Private'
destination = (install_dir if args.install else root / 'build' / ('hosted' if args.origin else 'local')) / 'Sparkie.app'
destination.parent.mkdir(parents=True, exist_ok=True)
identifier = 'app.sparkie.meetings.hosted' if args.origin else 'app.sparkie.meetings'
if destination.exists():
    with (destination / 'Contents/Info.plist').open('rb') as f:
        if plistlib.load(f).get('CFBundleIdentifier') != identifier:
            parser.error('An unrelated Sparkie.app already exists')
# Sign outside iCloud Drive, which attaches Finder metadata to new bundles.
with tempfile.TemporaryDirectory() as temp:
    work = Path(temp)
    app = work / 'Sparkie.app'
    contents = app / 'Contents'
    (contents / 'MacOS').mkdir(parents=True)
    (contents / 'Resources').mkdir()
    plist = dict(CFBundleName='Sparkie', CFBundleIdentifier=identifier, CFBundleVersion='1',
                 CFBundleShortVersionString='0.1.0', CFBundleExecutable='Sparkie', CFBundlePackageType='APPL',
                 CFBundleIconFile='Sparkie', LSMinimumSystemVersion='14.0', NSHighResolutionCapable=True, **settings)
    (contents / 'Info.plist').write_bytes(plistlib.dumps(plist))
    def run(*args):
        subprocess.run(args, check=True)
    icons = work / 'Sparkie.iconset'
    icons.mkdir()
    shutil.copy(src / 'Icon.swift.tool', work / 'Icon.swift')
    run('swift', work / 'Icon.swift', icons)
    run('iconutil', '-c', 'icns', icons, '-o', contents / 'Resources/Sparkie.icns')
    # The interface typeface (SIL Open Font License) and its licence travel with the app.
    for extra in (*src.glob('*.ttf'), *src.glob('*-OFL.txt')):
        shutil.copy(extra, contents / 'Resources')
    run('swiftc', '-swift-version', '5', '-parse-as-library', '-target', os.uname().machine + '-apple-macos14.0',
        *sorted(src.glob('*.swift')), '-o', contents / 'MacOS/Sparkie')
    run('codesign', '--force', '--sign', os.getenv('SPARKIE_APP_SIGNING_IDENTITY') or '-', app)
    run('codesign', '--verify', '--strict', app)
    if destination.exists():
        destination.rename(work / 'previous.app')
    try:
        app.rename(destination)
    except OSError:
        if (work / 'previous.app').exists():
            (work / 'previous.app').rename(destination)
        raise
print(destination)
