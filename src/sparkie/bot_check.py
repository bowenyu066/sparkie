"""Short, explicit provider probes without an AI session or saved meeting content."""
import asyncio
import json
import os
from pathlib import Path
import re
import shutil

import httpx

from .attendee_audio import AttendeeAudio
from .providers import ProviderError
from .web_meeting.links import parse_web_meeting


def _feishu_error(path, code):
    number = str(code)
    reason = {
        '21001': 'Feishu data security policy denied access. Ask the organization administrator or Feishu support to check the bot identity.',
        '121003': 'Check meeting status, password, bot admission settings and host approval.',
        '10012': 'Check whether this organization has access to the Feishu meeting bot feature.',
    }.get(number, 'Check the application and meeting permissions.')
    return ProviderError(f'Feishu {path} failed (code {number if number.isdigit() else "unknown"}). {reason}')


async def _request(client, method, path, **kwargs):
    try:
        response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get('code') != 0:
            code = result.get('code') if isinstance(result, dict) else None
            raise _feishu_error(path, code)
        return result
    except (httpx.HTTPError, ValueError):
        raise ProviderError(f'Feishu {path} request failed') from None


async def _cli_request(method, path, **kwargs):
    # Keep the app secret in the CLI's own credential store. Never pass a passcode in argv.
    root = Path.home() / '.sparkie'
    config = root / 'feishu-cli'
    binary = root / 'bin/lark-cli'
    command = str(binary) if binary.is_file() else shutil.which('lark-cli')
    if not command or not (config / 'config.json').is_file():
        raise ProviderError('Configure a Feishu application first. See docs/meeting-bots.md.')
    option, body = ('--params', kwargs['params']) if method == 'GET' else ('--data', kwargs['json'])
    proc = await asyncio.create_subprocess_exec(
        command, 'api', method, '/open-apis/' + path, '--as', 'bot', '--format', 'json', option, '-',
        env={**os.environ, 'LARKSUITE_CLI_CONFIG_DIR': str(config)},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(json.dumps(body).encode()), 20)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    try:
        result = json.loads(stdout or stderr)
    except ValueError:
        raise ProviderError(f'Feishu CLI {path} returned no JSON') from None
    if proc.returncode or not result.get('ok'):
        error = result.get('error') or {}
        code = str(error.get('code', ''))
        raise _feishu_error(path, code)
    return result


async def feishu_check(link, client, env):
    if 'SPARKIE_FEISHU_APP_ID' not in env and 'SPARKIE_FEISHU_APP_SECRET' not in env:
        return await _probe_events(link, _cli_request)
    app_id, secret = env.get('SPARKIE_FEISHU_APP_ID'), env.get('SPARKIE_FEISHU_APP_SECRET')
    if not app_id or not secret:
        raise ProviderError('Set SPARKIE_FEISHU_APP_ID and SPARKIE_FEISHU_APP_SECRET for a Feishu bot check.')
    auth = await _request(client, 'POST', 'auth/v3/tenant_access_token/internal',
                          json={'app_id': app_id, 'app_secret': secret})
    token = auth.get('tenant_access_token')
    if not token:
        raise ProviderError('Feishu application authentication failed')
    client.headers['Authorization'] = 'Bearer ' + token

    async def request(method, path, **kwargs):
        return await _request(client, method, path, **kwargs)
    return await _probe_events(link, request)


async def _probe_events(link, request):
    body = {'join_type': 1, 'join_identify': {'meeting_no': link.code}}
    if link.passcode:
        body['password'] = link.passcode
    prefix = 'vc/v1/bots/'
    join = asyncio.create_task(request('POST', prefix + 'join', json=body))
    cancelled = False
    try:
        result = await asyncio.shield(join)
    except asyncio.CancelledError:
        cancelled = True
        result = await join
    meeting = (result.get('data') or {}).get('meeting') or {}
    ident = str(meeting.get('id', ''))
    if not re.fullmatch('[0-9]{10,}', ident):
        raise ProviderError('No long meeting ID returned. Check admission and remove the bot manually if present.')
    try:
        if cancelled:
            raise asyncio.CancelledError
        result = await request('GET', prefix + 'events', params={'meeting_id': ident, 'page_size': 20})
        events = (result.get('data') or {}).get('events', [])
        print(f'Feishu events request succeeded ({len(events)} events in first page). No voice test.')
    finally:
        await request('POST', prefix + 'leave', json={'meeting_id': ident})
    print('Feishu bot leave request succeeded.')


async def check(args):
    if args.command == 'zoom':
        from .attendee_audio import zoom_link
        link = zoom_link(os.getenv('ZOOM_MEETING_ID'), os.getenv('ZOOM_MEETING_PASSWORD'))
    else:
        link = parse_web_meeting(args.meeting, platform=args.command)
    if link.platform == 'feishu':
        if not link.url.startswith('https://vc.feishu.cn/'):
            raise ProviderError('This bot check supports mainland Feishu only.')
        async with httpx.AsyncClient(base_url='https://open.feishu.cn/open-apis/', trust_env=False) as client:
            await feishu_check(link, client, os.environ)
    elif link.platform in ('meet', 'zoom'):
        audio = AttendeeAudio(link, max_seconds=3, on_event=lambda *a, **kw: None)
        try:
            await audio.join()
            audio.append_output('check', bytes(4800))
            audio.finish_output('check')
            async for _ in audio.audio():
                pass
            if audio.outputs['check'].played != 4800:
                raise ProviderError('Attendee silence send did not complete')
            print(f'Received {audio.captured_samples} samples. Sent 100 ms of silence. Playback unverified.')
        finally:
            await audio.leave()
    return 0
