import asyncio
import base64
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from websockets.asyncio.client import connect

from sparkie.attendee_audio import AttendeeAudio, meet_backend, zoom_backend, zoom_link
from sparkie.bot_check import feishu_check
from sparkie.providers import ProviderError
from sparkie.web_meeting.links import parse_web_meeting


class MeetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.link = parse_web_meeting('abc-defg-hij')
        self.env = {'ATTENDEE_API_KEY': 'fake', 'SPARKIE_ATTENDEE_CALLBACK': 'wss://example.org/audio',
                    'SPARKIE_ATTENDEE_LOGIN': 'only_if_required'}
        self.audio = AttendeeAudio(self.link, max_seconds=5, on_event=lambda *a, **kw: None, environ=self.env)
        self.audio.port = 0  # OS-assigned loopback port
        self.requests = []

    def test_defaults_and_configuration(self):
        self.assertEqual(meet_backend({}), 'browser')
        self.assertEqual(meet_backend({'SPARKIE_MEET_BACKEND': 'attendee'}), 'attendee')
        with self.assertRaises(ValueError):
            meet_backend({'SPARKIE_MEET_BACKEND': 'automatic'})
        for url in ('ws://example.org', 'wss://key@example.org', 'wss://example.org/?key=token'):
            with self.assertRaises(ValueError):
                AttendeeAudio(self.link, max_seconds=1, on_event=None,
                              environ={**self.env, 'SPARKIE_ATTENDEE_CALLBACK': url})

    def test_managed_zoom(self):
        self.assertEqual(zoom_backend({}), 'native')
        self.assertEqual(zoom_backend({'SPARKIE_ZOOM_BACKEND': 'attendee'}), 'attendee')
        with self.assertRaises(ValueError):
            zoom_link('81234567890', 'abc&other=1')
        link = zoom_link('https://zoom.us/j/81234567890?pwd=Abc.1')
        audio = AttendeeAudio(link, max_seconds=5, on_event=None,
                              environ={**self.env, 'SPARKIE_ATTENDEE_ZOOM_USER_ID': 'owner'})
        self.assertEqual(audio.payload['meeting_url'], link.url)
        self.assertTrue(link.url.endswith('?pwd=Abc.1'))
        self.assertNotIn('google_meet_settings', audio.payload)
        self.assertEqual(audio.payload['zoom_settings'], {
            'sdk': 'native', 'onbehalf_token': {'zoom_oauth_connection_user_id': 'owner'}})

    async def start(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(200, json={'id': 'bot_123'})
        original = httpx.AsyncClient
        self.enterContext(patch('sparkie.attendee_audio.httpx.AsyncClient',
                                lambda **kw: original(transport=httpx.MockTransport(handler), **kw)))
        self.addAsyncCleanup(self.audio.leave)
        self.join = asyncio.create_task(self.audio.join())
        await asyncio.wait_for(self.audio.created.wait(), 2)
        port = self.audio.server.sockets[0].getsockname()[1]
        self.url = f'ws://127.0.0.1:{port}' + self.audio.path

    async def test_audio_roundtrip(self):
        await self.start()
        payload = json.loads(self.requests[0].content)
        self.assertEqual(self.requests[0].headers['Authorization'], 'Token fake')
        self.assertEqual(payload['google_meet_settings']['login_mode'], 'only_if_required')
        self.assertTrue(payload['google_meet_settings']['use_login'])
        self.assertEqual(payload['recording_settings']['format'], 'none')
        self.assertFalse(payload['transcription_settings']['enabled'])
        self.assertEqual(payload['websocket_settings']['audio']['url'], 'wss://example.org' + self.audio.path)
        async with connect(self.url + 'wrong', proxy=None) as bad:
            await asyncio.wait_for(bad.wait_closed(), 2)
            self.assertEqual(bad.close_code, 1008)
        pcm = b'\x12\x34' * 960
        event = {'trigger': 'realtime_audio.mixed', 'bot_id': 'bot_123',
                 'data': {'sample_rate': 24000, 'chunk': base64.b64encode(pcm).decode()}}
        async with connect(self.url, proxy=None) as other:
            await other.send(json.dumps({**event, 'bot_id': 'bot_other'}))
            await asyncio.wait_for(other.wait_closed(), 2)
            self.assertFalse(self.join.done())
        async with connect(self.url, proxy=None) as socket:
            await socket.send(json.dumps(event))
            await asyncio.wait_for(self.join, 2)
            frames = self.audio.audio()
            self.assertEqual((await anext(frames)).pcm + (await anext(frames)).pcm, pcm)
            self.audio.append_output('old', bytes(960))
            await self.audio.stop_speaking()
            self.audio.append_output('new', pcm)
            self.audio.finish_output('new')
            for _ in range(2):
                reply = json.loads(await asyncio.wait_for(socket.recv(), 1))
                self.assertEqual(reply['trigger'], 'realtime_audio.bot_output')
                self.assertEqual(base64.b64decode(reply['data']['chunk']), pcm[:960])
            from sparkie.zoom_output import ZoomOutputPolicy
            policy = ZoomOutputPolicy(self.audio, lambda *a, **kw: None)
            self.audio.append_output('blocked', pcm)
            self.assertNotIn('blocked', self.audio.outputs)
            policy.open('wake')
            policy.items['allowed'] = policy.chain
            self.audio.append_output('allowed', pcm[:960])
            self.audio.finish_output('allowed')
            policy.generated = True
            policy.maybe_close()
            self.assertIsNotNone(policy.chain)
            await asyncio.wait_for(socket.recv(), 1)
            async with asyncio.timeout(1):
                while policy.chain is not None:
                    await asyncio.sleep(.01)
            await frames.aclose()
            await self.audio.leave()
        self.assertEqual(self.requests[-1].url.path, '/api/v1/bots/bot_123/leave')
        self.assertNotIn('fake', str(self.audio.diagnostics()))

    async def test_bad_audio_fails_without_waiting_for_admission_timeout(self):
        await self.start()
        async with connect(self.url, proxy=None) as socket:
            await socket.send(json.dumps({'trigger': 'realtime_audio.mixed', 'bot_id': 'bot_123',
                                          'data': {'sample_rate': 16000, 'chunk': 'AAAA'}}))
            with self.assertRaisesRegex(ProviderError, 'attendee_invalid_audio'):
                await asyncio.wait_for(self.join, 1)

    async def test_cancel_before_admission(self):
        await self.start()
        self.join.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.join
        await self.audio.leave()
        await self.audio.leave()
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(self.requests[-1].url.path.endswith('/leave'))


class FeishuTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, *, error=0):
        self.requests = []
        def handler(request):
            self.requests.append(request)
            if request.url.path.endswith('/internal'):
                return httpx.Response(200, json={'code': 0, 'tenant_access_token': 'token'})
            if request.url.path.endswith('/join'):
                return httpx.Response(200, json={'code': 0, 'data': {'meeting': {'id': '1234567890123'}}})
            if request.url.path.endswith('/events'):
                return httpx.Response(200, json={'code': error, 'msg': 'private', 'data': {'events': []}})
            return httpx.Response(200, json={'code': 0})
        link = parse_web_meeting('https://vc.feishu.cn/j/123456789?pwd=example')
        async with httpx.AsyncClient(base_url='https://open.feishu.cn/open-apis/',
                                     transport=httpx.MockTransport(handler)) as client:
            await feishu_check(link, client, {'SPARKIE_FEISHU_APP_ID': 'app', 'SPARKIE_FEISHU_APP_SECRET': 'secret'})

    async def test_cli_policy_denial_is_not_an_admission_failure(self):
        process = AsyncMock()
        process.returncode = 1
        process.communicate.return_value = (b'', b'{"ok":false,"error":{"code":21001,"message":"private"}}')
        link = parse_web_meeting('https://vc.feishu.cn/j/123456789?pwd=private')
        with patch('pathlib.Path.is_file', return_value=True), patch(
                'asyncio.create_subprocess_exec', return_value=process) as spawn:
            with self.assertRaisesRegex(ProviderError, '21001.*security policy') as error:
                await feishu_check(link, None, {})
            self.assertNotIn('private', str(error.exception))
            self.assertNotIn('private', str(spawn.call_args.args))
            self.assertIn('bot', spawn.call_args.args)
            self.assertIn(b'private', process.communicate.call_args.args[0])
            spawn.assert_awaited_once()

    async def test_bot_identity_and_ids(self):
        await self.exercise()
        auth, join, events, leave = self.requests
        self.assertNotIn('Authorization', auth.headers)
        self.assertEqual(join.headers['Authorization'], 'Bearer token')
        self.assertEqual(json.loads(join.content), {'join_type': 1, 'join_identify': {'meeting_no': '123456789'},
                                                     'password': 'example'})
        self.assertEqual(events.url.params['meeting_id'], '1234567890123')
        self.assertEqual(json.loads(leave.content), {'meeting_id': '1234567890123'})

    async def test_events_denied_still_leaves(self):
        with self.assertRaisesRegex(ProviderError, '121003') as failure:
            await self.exercise(error=121003)
        self.assertNotIn('private', str(failure.exception))
        self.assertTrue(self.requests[-1].url.path.endswith('/leave'))
