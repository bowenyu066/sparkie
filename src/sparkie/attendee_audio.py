"""Optional server-side Zoom and Google Meet transport. The operator terminates TLS in front of loopback."""
import asyncio
import base64
import json
import os
import re
import secrets
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from .browser_audio import BrowserAudio, BrowserPlayback
from .providers import ProviderError


def meet_backend(environ=None):
    env = os.environ if environ is None else environ
    backend = env.get('SPARKIE_MEET_BACKEND', 'browser')
    if backend not in ('browser', 'attendee'):
        raise ValueError('Choose browser or attendee for SPARKIE_MEET_BACKEND')
    return backend


def zoom_backend(environ=None):
    env = os.environ if environ is None else environ
    backend = env.get('SPARKIE_ZOOM_BACKEND', 'native')
    if backend not in ('native', 'attendee'):
        raise ValueError('Choose native or attendee for SPARKIE_ZOOM_BACKEND')
    return backend


def zoom_link(meeting, password=''):
    from .web_meeting.links import MeetingLink
    from .zoom_config import parse_meeting
    number, embedded = parse_meeting(meeting)
    password = (password or '').strip() or embedded or ''
    # Attendee normalizes Zoom URLs and truncates unsupported password characters.
    if password and not re.fullmatch(r'[A-Za-z0-9]+(?:[.]\d+)?', password):
        raise ValueError('Use the full Zoom invitation with its encoded passcode.')
    url = 'https://zoom.us/j/' + number + ('?pwd=' + password if password else '')
    return MeetingLink('zoom', number, url)


class AttendeePlayback(BrowserPlayback):
    @property
    def drained(self):
        return self.finished and self.played >= self.generated


class AttendeeAudio(BrowserAudio):
    """Receive mixed PCM and pace replies. Sent bytes are not a playback acknowledgement."""
    def __init__(self, link, *, max_seconds, on_event, environ=None):
        super().__init__(max_seconds=max_seconds, on_event=on_event)
        env = os.environ if environ is None else environ
        self.token = env.get('ATTENDEE_API_KEY')
        self.base = env.get('SPARKIE_ATTENDEE_API', 'https://app.attendee.dev/api/v1').rstrip('/')
        callback = env.get('SPARKIE_ATTENDEE_CALLBACK', '').rstrip('/')
        self.port = int(env.get('SPARKIE_ATTENDEE_PORT', '8792'))
        self.login = env.get('SPARKIE_ATTENDEE_LOGIN', 'guest')
        if self.login not in ('guest', 'always', 'only_if_required'):
            raise ValueError('Invalid SPARKIE_ATTENDEE_LOGIN')
        if not self.token or not 1 <= self.port <= 65535:
            raise ValueError('Configure ATTENDEE_API_KEY and a valid SPARKIE_ATTENDEE_PORT')
        for url, scheme in ((self.base, 'https'), (callback, 'wss')):
            parsed = urlsplit(url)
            if (parsed.scheme != scheme or not parsed.hostname or parsed.username is not None
                    or parsed.query or parsed.fragment):
                raise ValueError('Attendee requires an HTTPS API and a public WSS callback prefix')
        if link.platform not in ('zoom', 'meet'):
            raise ValueError('Attendee is enabled for Zoom and Google Meet only')
        nonce = secrets.token_urlsafe(32)
        self.path = urlsplit(callback).path + '/' + nonce
        self.payload = {
            'meeting_url': link.url if link.platform == 'zoom' else 'https://meet.google.com/' + link.code, 'bot_name': 'Sparkie',
            'recording_settings': {'format': 'none'}, 'transcription_settings': {'enabled': False},
            'automatic_leave_settings': {'max_uptime_seconds': max_seconds + 150},
            'websocket_settings': {'audio': {'url': callback + '/' + nonce,
                                             'sample_rate': 24000}},
        }
        if link.platform == 'zoom':
            self.login = 'zoom'
            settings = self.payload['zoom_settings'] = {'sdk': 'native'}
            user = env.get('SPARKIE_ATTENDEE_ZOOM_USER_ID')
            if user:
                settings['onbehalf_token'] = {'zoom_oauth_connection_user_id': user}
        else:
            self.payload['google_meet_settings'] = {
                'use_login': self.login != 'guest',
                'login_mode': 'always' if self.login == 'guest' else self.login,
            }
        self.echo_mode = 'headphones'
        self.server = self.bot = self.socket = self.sender = None
        self.created, self.ready = asyncio.Event(), asyncio.Event()
        self.outgoing = asyncio.Queue(maxsize=500)
        self.failure = None
        self.output_allowed = lambda item_id: True
        self.output_drained = lambda: None

    async def _post(self, suffix, payload):
        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                response = await client.post(self.base + '/bots' + suffix, json=payload,
                                             headers={'Authorization': 'Token ' + self.token})
                response.raise_for_status()
                if not suffix:
                    bot = response.json()['id']
                    if not isinstance(bot, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', bot):
                        raise ValueError
                    self.bot = bot
                    self.created.set()
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise ProviderError('attendee_leave_failed' if suffix else 'attendee_create_failed') from None

    async def join(self):
        try:
            self.server = await serve(self._receive, '127.0.0.1', self.port, max_size=131072, close_timeout=1)
        except OSError:
            raise ProviderError('attendee_listener_unavailable') from None
        # A stop during creation must still recover the bot ID for leave().
        create = asyncio.create_task(self._post('', self.payload))
        try:
            await asyncio.shield(create)
        except asyncio.CancelledError:
            await create
            raise
        self.on_event('zoom_join_progress', native_stage='ATTENDEE_WAITING', meeting_state_name='connecting',
                      hint='Waiting for meeting audio. Admit Sparkie if prompted.')
        try:
            await asyncio.wait_for(self.ready.wait(), 120)
        except TimeoutError:
            raise ProviderError('attendee_audio_timeout') from None
        if self.failure:
            raise ProviderError(self.failure)
        self.sender = asyncio.create_task(self._send())
        await super().join()

    async def _receive(self, socket):
        if socket.request.path != self.path or self.socket or self.stopped:
            await socket.close(1008)
            return
        try:
            await asyncio.wait_for(self.created.wait(), 10)
            async for raw in socket:
                if self.stopped:
                    return
                message = json.loads(raw)
                if (message.get('bot_id') != self.bot or self.socket not in (None, socket)):
                    await socket.close(1008)
                    return
                if message.get('trigger') != 'realtime_audio.mixed':
                    continue
                self.socket = socket
                data = message['data']
                pcm = base64.b64decode(data['chunk'], validate=True)
                if data['sample_rate'] != 24000 or not pcm or len(pcm) % 2:
                    raise ValueError
                for start in range(0, len(pcm), 960):
                    self.accept({'action': 'audio_input', 'sequence': self.sequence,
                                 'pcm': base64.b64encode(pcm[start:start+960])})
                self.ready.set()
        except ConnectionClosed:
            pass
        except (ValueError, TypeError, KeyError, AttributeError, asyncio.QueueFull, ProviderError):
            if self.socket is socket:
                self.failure = 'attendee_invalid_audio'
        finally:
            if self.socket is socket and not self.stopped:
                self.failure = self.failure or 'attendee_disconnected'
                self.ready.set()
                self.request_stop()

    async def audio(self):
        async for frame in super().audio():
            yield frame
        if self.failure:
            raise ProviderError(self.failure)

    def append_output(self, item_id, pcm):
        if self.stopped or not self.output_allowed(item_id):
            return
        self.output = output = self.outputs.setdefault(item_id, AttendeePlayback(item_id))
        if output.cancelled.is_set():
            return
        for start in range(0, len(pcm), 960):
            chunk = pcm[start:start+960]
            if self.outgoing.full():
                raise ProviderError('attendee_output_backpressure')
            self.outgoing.put_nowait((output, chunk))
            output.generated += len(chunk)

    def finish_output(self, item_id):
        super().finish_output(item_id)
        self.output_drained()

    async def _send(self):
        try:
            while not self.stopped:
                output, chunk = await self.outgoing.get()
                if output.cancelled.is_set() or not self.output_allowed(output.item_id):
                    output.cancelled.set()
                    continue
                await self.socket.send(json.dumps({'trigger': 'realtime_audio.bot_output',
                    'data': {'chunk': base64.b64encode(chunk).decode(), 'sample_rate': 24000}}))
                await asyncio.sleep(len(chunk) / 48000)
                output.played += len(chunk)
                if output.drained:
                    self.output_drained()
        except Exception:
            self.failure = 'attendee_output_failed'
            self.request_stop()

    async def leave(self):
        self.request_stop()
        if self.sender:
            self.sender.cancel()
            await asyncio.gather(self.sender, return_exceptions=True)
        self.created.set()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        if self.bot:
            await self._post('/' + self.bot + '/leave', {})
            self.bot = None

    def diagnostics(self):
        return {**super().diagnostics(), 'transport': 'attendee', 'login': self.login}
