"""Install the private Mac meeting worker. Network routing is configured separately."""
import os
import plistlib
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

if sys.platform != 'darwin' or len(sys.argv) != 2:
    raise SystemExit('Usage on Mac: python scripts/install-mac-host.py https://host:port')
origin = sys.argv[1]
url = urlsplit(origin)
if url.scheme != 'https' or not url.hostname or url.username is not None or origin != 'https://' + url.netloc:
    raise SystemExit('Expected an HTTPS origin without credentials or path')
root = Path(__file__).resolve().parents[1]
os.chdir(root)
os.umask(0o077)
home = Path.home()
base = home / 'Library/Application Support/Sparkie/MeetingHost'
base.mkdir(parents=True, exist_ok=True)
key = base / 'access'
label = 'app.sparkie.meeting-host'
agent = home / 'Library/LaunchAgents' / (label + '.plist')
agent.parent.mkdir(exist_ok=True)
node = shutil.which('node')
if not node or not (root / 'frontend/node_modules/vite').is_dir():
    raise SystemExit('Install Node and the frontend dependencies')
load_dotenv(root / '.env')
from sparkie.voice_config import voice_configuration
from sparkie.zoom_macos import paths
from sparkie.web_audio import signed_in_profile
missing = [k for k in (*voice_configuration()[2], 'ZOOM_CLIENT_ID', 'ZOOM_CLIENT_SECRET') if not os.getenv(k)]
if missing:
    raise SystemExit('Missing ' + ', '.join(missing))
if not paths(root)[2].is_file() or not (root / '.runtime/zoom-account.json').is_file():
    raise SystemExit('Set up Zoom and sign in on the host first')
if not signed_in_profile('meet'):
    raise SystemExit('Sign into the dedicated Meet profile first')
if not key.exists():
    with key.open('x') as stream:
        stream.write(secrets.token_hex(32) + '\n')
config = dict(Label=label, ProgramArguments=[node, str(root / 'frontend/meeting-host.mjs')],
              WorkingDirectory=str(root), RunAtLoad=True, KeepAlive=True, ThrottleInterval=30,
              ProcessType='Interactive', StandardErrorPath=str(base / 'error.log'),
              EnvironmentVariables=dict(SPARKIE_HOST_MODE='mac', SPARKIE_HOST_ORIGIN=origin,
                                        SPARKIE_HOST_PASSWORD_FILE=str(key),
                                        PATH=str(Path(node).parent) + ':/usr/bin:/bin:/usr/sbin:/sbin'))
if agent.exists() and plistlib.loads(agent.read_bytes()) != config:
    raise SystemExit('A different launch configuration exists. Inspect it before replacing it.')
agent.write_bytes(plistlib.dumps(config))
domain = f'gui/{os.getuid()}'
if subprocess.run(['launchctl','print',domain+'/'+label],capture_output=True).returncode:
    subprocess.run(['launchctl','bootstrap', domain, agent],check=True)
print('Registered', label)
