"""Probe private host auth and routing without joining a meeting or sending audio."""
import argparse
import json
import http.client
from pathlib import Path
from urllib.parse import urlsplit

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('origin')
parser.add_argument('--key-file', type=Path, required=True)
parser.add_argument('--loopback-port', type=int)
args = parser.parse_args()
url = urlsplit(args.origin)
if url.scheme != 'https' or not url.hostname or url.username or args.origin != 'https://' + url.netloc:
    parser.error('Expected an HTTPS origin')
key = args.key_file.read_text().strip()


def check(endpoint, expected, auth=True, post=False):
    headers = {'Host': url.netloc, 'Origin': args.origin, 'Content-Type': 'application/json'}
    if auth:
        headers['Authorization'] = 'Bearer ' + key
    conn = (http.client.HTTPConnection('127.0.0.1', args.loopback_port, timeout=8)
            if args.loopback_port else http.client.HTTPSConnection(url.hostname, url.port, timeout=8))
    try:
        conn.request('POST' if post else 'GET', '/api/zoom/' + endpoint, '{}' if post else None, headers)
        result = conn.getresponse()
        data = result.read()
        if result.status != expected:
            raise SystemExit(f'{endpoint} returned HTTP {result.status}, expected {expected}')
        return data
    finally:
        conn.close()


check('sessions', 401, auth=False)
state = json.loads(check('sessions', 200))
if state.get('privateHost') is not True:
    raise SystemExit('Not a private meeting service')
check('login', 404)
check('sessions', 400, post=True)
print('Access checks passed.', state['backends'], 'Sessions:', len(state['sessions']))
