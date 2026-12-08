import asyncio
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from sparkie.audio import AudioFrame
from sparkie import realtime_session


class WorkspaceShareTests(unittest.IsolatedAsyncioTestCase):
    async def share(self, meeting, workspace, env=None, **kwargs):
        events = []
        with patch.dict(os.environ, {'SPARKIE_WEB_PORT': '5180', **(env or {})}):
            os.environ.pop('SPARKIE_MEETING_TITLE', None)
            result = await realtime_session.share_workspace(
                meeting, workspace, lambda kind, **fields: events.append({'type': kind, **fields}), **kwargs)
        return result, events

    async def test_board_goes_out_as_video_with_exact_id_and_backend(self):
        workspace = SimpleNamespace(enabled=True, workspace_id='ws_123abc', server='localhost:8791')
        meeting = SimpleNamespace(camera_supported=True, camera_on=AsyncMock(), share_screen=AsyncMock())
        result, events = await self.share(meeting, workspace, {'SPARKIE_ZOOM_BOARD': ''})
        url = urlsplit(meeting.camera_on.await_args.args[0])
        self.assertEqual((url.scheme, url.netloc, url.path), ('http', '127.0.0.1:5180', '/dashboard.html'))
        self.assertEqual(parse_qs(url.query), {'workspace_id': ['ws_123abc'], 'server': ['localhost:8791'],
                                               'view': ['camera']})
        self.assertEqual((result, events[0]['type']), ('camera', 'zoom_camera_requested'))
        meeting.share_screen.assert_not_awaited()

    async def test_receiver_without_camera_shares_the_board_instead(self):
        workspace = SimpleNamespace(enabled=True, workspace_id='ws_123abc', server='localhost:8791')
        meeting = SimpleNamespace(camera_supported=False, share_screen=AsyncMock())
        result, events = await self.share(meeting, workspace)
        self.assertEqual(urlsplit(meeting.share_screen.await_args.args[0]).path, '/dashboard.html')
        self.assertEqual([e['type'] for e in events], ['zoom_camera_failed', 'zoom_share_requested'])
        self.assertEqual(result, 'share')

    async def test_share_mode_and_off_mode(self):
        workspace = SimpleNamespace(enabled=True, workspace_id='ws_123abc', server='localhost:8790')
        meeting = SimpleNamespace(camera_supported=True, camera_on=AsyncMock(), share_screen=AsyncMock())
        self.assertEqual((await self.share(meeting, workspace, {'SPARKIE_ZOOM_BOARD': 'share'}))[0], 'share')
        self.assertEqual((await self.share(meeting, workspace, {'SPARKIE_ZOOM_BOARD': 'off'}))[0], None)
        meeting.camera_on.assert_not_awaited()
        self.assertEqual(meeting.share_screen.await_count, 1)

    async def test_disabled_mirroring_does_not_share_an_empty_workspace(self):
        workspace = SimpleNamespace(enabled=False, workspace_id='ws_123abc', server='localhost:8790')
        meeting = SimpleNamespace(share_screen=AsyncMock())
        _, events = await self.share(meeting, workspace)
        meeting.share_screen.assert_not_awaited()
        self.assertEqual(events[0]['reason'], 'workspace_unavailable')

    async def test_share_failure_does_not_fail_the_meeting(self):
        workspace = SimpleNamespace(enabled=True, workspace_id='ws_123abc', server='localhost:8790')
        meeting = SimpleNamespace(share_screen=AsyncMock(side_effect=ConnectionError))
        result, events = await self.share(meeting, workspace, {'SPARKIE_ZOOM_BOARD': 'share'})
        self.assertEqual((result, events), (None, [{'type': 'zoom_share_failed', 'error_type': 'ConnectionError'}]))


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_failure_details_survive_in_events_and_report(self):
        from sparkie.providers import ProviderError
        class Agent:
            def __init__(self, *args, **kwargs):
                self.ready = asyncio.Event()
                self.model = 'test'
            async def run(self):
                raise ProviderError('realtime_error', provider_code='server_error')
        class Ears:
            model, language, rate = 'test', 'en', 24000
            def __init__(self, *args, **kwargs): pass
            async def transcribe(self, frames):
                await asyncio.Event().wait()
                yield
        from unittest.mock import AsyncMock
        audio = SimpleNamespace(leave=AsyncMock(), diagnostics=lambda: {})
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), input_device=None, output_device=None,
                                   echo_mode='headphones', seconds=10, language='en')
            old_umask = os.umask(0o077)
            try:
                with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake', 'DEEPGRAM_API_KEY': 'fake', 'SPARKIE_STT': 'deepgram'}), \
                     patch.object(realtime_session, 'RealtimeLocalAudio', return_value=audio), \
                     patch.object(realtime_session, 'RealtimeAgent', Agent), \
                     patch.object(realtime_session, 'DeepgramEars', Ears), redirect_stdout(io.StringIO()):
                    self.assertEqual(await realtime_session.run(args), 1)
            finally:
                os.umask(old_umask)
            session = next(Path(directory).iterdir())
            report = json.loads((session / 'run.json').read_text())
            events = [json.loads(line) for line in (session / 'events.jsonl').read_text().splitlines()]
            failure = next(e for e in events if e['type'] == 'session_failed')
            self.assertEqual(report['failure']['provider_code'], 'server_error')
            self.assertEqual(report['failure']['provider'], 'openai')
            for key, value in report['failure'].items():
                self.assertEqual(failure[key], value)
            audio.leave.assert_awaited_once()

    async def test_deepgram_failure_does_not_prevent_realtime_audio_and_gap_is_persisted(self):
        class Audio:
            captured_samples = 0
            audio_origin = None
            timing_reliable = True
            _gate_until = 0
            joined = False
            closed = False
            def __init__(self, *args, **kwargs): self.echo_mode = kwargs['echo_mode']
            async def join(self): Audio.joined = True
            async def audio(self):
                self.captured_samples = 240
                yield AudioFrame(0, bytes(480), 24000)
            def request_stop(self): pass
            async def leave(self): Audio.closed = True
            def diagnostics(self): return {}
        class Agent:
            received = []
            def __init__(self, *args, **kwargs):
                self.ready = asyncio.Event(); self.model = 'test'; self.last_speech_end = None
            async def run(self): self.ready.set(); await asyncio.Event().wait()
            async def notify_tasks(self): await asyncio.Event().wait()
            async def append(self, frame): Agent.received.append(frame)
        class Ears:
            def __init__(self, *args, **kwargs):
                self.model = kwargs['model']; self.language = kwargs['language']; self.rate = kwargs['rate']
            async def transcribe(self, frames):
                raise RuntimeError('test network failure')
                yield
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), input_device=None, output_device=None,
                                   echo_mode='headphones', seconds=10, language='en')
            read_fd, write_fd = os.pipe()
            os.close(write_fd)
            stream = os.fdopen(read_fd)
            old_umask = os.umask(0o077)
            try:
                with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake', 'DEEPGRAM_API_KEY': 'fake', 'SPARKIE_STT': 'deepgram'}), \
                     patch.object(realtime_session, 'RealtimeLocalAudio', Audio), \
                     patch.object(realtime_session, 'RealtimeAgent', Agent), \
                     patch.object(realtime_session, 'DeepgramEars', Ears), \
                     patch('sys.stdin', stream), redirect_stdout(io.StringIO()):
                    result = await realtime_session.run(args)
            finally:
                os.umask(old_umask)
                stream.close()
            self.assertEqual(result, 0)
            self.assertTrue(Audio.joined and Audio.closed)
            self.assertEqual(len(Agent.received), 1)
            session = next(Path(directory).iterdir())
            records = [json.loads(line) for line in (session / 'transcript.jsonl').read_text().splitlines()]
            self.assertEqual(records[0]['reason'], 'deepgram_unavailable')
            self.assertEqual(json.loads((session / 'run.json').read_text())['exit_reason'], 'completed')

    async def test_openai_speech_to_text_is_the_default_and_needs_no_deepgram_key(self):
        class Audio:
            captured_samples = 0
            audio_origin = None
            timing_reliable = True
            _gate_until = 0
            joined = False
            closed = False
            def __init__(self, *args, **kwargs): self.echo_mode = kwargs['echo_mode']
            async def join(self): Audio.joined = True
            async def audio(self):
                self.captured_samples = 240
                yield AudioFrame(0, bytes(480), 24000)
            def request_stop(self): pass
            async def leave(self): Audio.closed = True
            def diagnostics(self): return {}
        class Agent:
            received = []
            def __init__(self, *args, **kwargs):
                self.ready = asyncio.Event(); self.model = 'test'; self.last_speech_end = None
            async def run(self): self.ready.set(); await asyncio.Event().wait()
            async def notify_tasks(self): await asyncio.Event().wait()
            async def append(self, frame): Agent.received.append(frame)
        class Ears:
            def __init__(self, *args, **kwargs):
                self.model = kwargs['model']; self.language = kwargs['language']; self.rate = kwargs['rate']
            async def transcribe(self, frames):
                raise RuntimeError('test network failure')
                yield
        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), input_device=None, output_device=None,
                                   echo_mode='headphones', seconds=10, language='en')
            read_fd, write_fd = os.pipe()
            os.close(write_fd)
            stream = os.fdopen(read_fd)
            old_umask = os.umask(0o077)
            try:
                with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake', 'DEEPGRAM_API_KEY': '', 'SPARKIE_STT': ''}), \
                     patch.object(realtime_session, 'RealtimeLocalAudio', Audio), \
                     patch.object(realtime_session, 'RealtimeAgent', Agent), \
                     patch('sparkie.openai_stt.OpenAIEars', Ears), \
                     patch('sys.stdin', stream), redirect_stdout(io.StringIO()):
                    result = await realtime_session.run(args)
            finally:
                os.umask(old_umask)
                stream.close()
            self.assertEqual(result, 0)
            self.assertTrue(Audio.joined and Audio.closed)
            self.assertEqual(len(Agent.received), 1)
            session = next(Path(directory).iterdir())
            records = [json.loads(line) for line in (session / 'transcript.jsonl').read_text().splitlines()]
            self.assertEqual(records[0]['reason'], 'openai_stt_unavailable')
            events = [json.loads(line) for line in (session / 'events.jsonl').read_text().splitlines()]
            config = next(e for e in events if e['type'] == 'transcription_config')
            self.assertEqual((config['provider'], config['model']), ('openai', 'gpt-4o-mini-transcribe'))
            self.assertEqual(json.loads((session / 'run.json').read_text())['exit_reason'], 'completed')


class ShadowDispatcherSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_shadow_dispatcher_reads_final_lines_and_sparkie_speech_and_saves_items(self):
        from sparkie.contracts import TranscriptEvent

        class Audio:
            captured_samples = 0
            audio_origin = None
            timing_reliable = True
            _gate_until = 0
            def __init__(self, *args, **kwargs): self.echo_mode = kwargs['echo_mode']
            async def join(self): pass
            async def audio(self):
                yield AudioFrame(0, bytes(480), 24000)
            def request_stop(self): pass
            async def leave(self): pass
            def diagnostics(self): return {}

        class Agent:
            def __init__(self, key, audio, center, emit, **kwargs):
                self.emit, self.model, self.last_speech_end = emit, 'test', None
            async def run(self):
                self.emit('assistant_transcript', item_id='a1', text='I can look up the room size.')
                await asyncio.Event().wait()
            async def notify_tasks(self): await asyncio.Event().wait()
            async def append(self, frame): pass

        class Ears:
            def __init__(self, *args, **kwargs):
                self.model = kwargs['model']; self.language = kwargs['language']; self.rate = kwargs['rate']
            async def transcribe(self, frames):
                async for _ in frames:
                    break
                yield TranscriptEvent('m', 'e1', 0, 'We need the size of Hall', 'Ann', is_final=False)
                yield TranscriptEvent('m', 'e2', 10, 'We need the size of Hall A.', 'Ann')
                yield TranscriptEvent('m', 'e2', 10, 'We need the size of Hall A.', 'Ann')  # redelivered

        class Backend:
            name, model = 'fake', 'fake-model'
            requests = []
            async def decide(self, request):
                Backend.requests.append(request)
                await asyncio.sleep(0)
                return json.dumps({'actions': [{'action': 'open', 'content': 'Size of Hall A', 'speaker': 'Ann',
                                                'line': 1, 'origin': 'noticed'}]
                                   if len(Backend.requests) == 1 else []})
            async def close(self): Backend.closed = True

        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), input_device=None, output_device=None,
                                   echo_mode='headphones', seconds=10, language='en')
            read_fd, write_fd = os.pipe()
            os.close(write_fd)
            stream = os.fdopen(read_fd)
            old_umask = os.umask(0o077)
            try:
                with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake', 'DEEPGRAM_API_KEY': 'fake', 'SPARKIE_STT': 'deepgram',
                                             'SPARKIE_DISPATCHER': 'shadow'}), \
                     patch('sparkie.dispatcher_backends.configured_dispatcher_backend', return_value=Backend()), \
                     patch.object(realtime_session, 'RealtimeLocalAudio', Audio), \
                     patch.object(realtime_session, 'RealtimeAgent', Agent), \
                     patch.object(realtime_session, 'DeepgramEars', Ears), \
                     patch('sys.stdin', stream), redirect_stdout(io.StringIO()) as console:
                    result = await realtime_session.run(args)
            finally:
                os.umask(old_umask)
                stream.close()
            self.assertNotIn('item_changed', console.getvalue(), 'shadow telemetry stays off the stdout pipe')
            self.assertNotIn('dispatcher_call', console.getvalue())
            session = next(Path(directory).iterdir())
            report = json.loads((session / 'run.json').read_text())
            self.assertEqual(result, 0, report.get('failure'))
            seen = '\n'.join(request.transcript for request in Backend.requests[-1:])
            self.assertIn('Sparkie: I can look up the room size.', seen)
            self.assertIn('Ann: We need the size of Hall A.', seen)
            self.assertNotIn('size of Hall\n', seen + '\n', 'interim text is not a line')
            self.assertEqual(len(Backend.requests[-1].transcript.splitlines()), 2, 'a redelivered event counts once')
            self.assertTrue(Backend.closed)
            session = next(Path(directory).iterdir())
            items = json.loads((session / 'items.json').read_text())
            self.assertEqual([item['content'] for item in items['items']], ['Size of Hall A'])
            self.assertEqual(items['read_up_to'], 2)
            events = [json.loads(line)['type'] for line in (session / 'events.jsonl').read_text().splitlines()]
            self.assertIn('dispatcher_config', events)
            self.assertIn('item_changed', events)
            report = json.loads((session / 'run.json').read_text())
            self.assertEqual(report['dispatcher']['items'], {'open': 1})
            self.assertEqual(report['dispatcher']['backend'], 'fake')

    async def test_work_mode_routes_voice_hand_offs_through_the_dispatcher(self):
        from sparkie.contracts import TranscriptEvent
        from sparkie.dispatcher import VoiceTasks
        from sparkie.dispatcher_replay import DryWorker

        class Audio:
            captured_samples = 0
            audio_origin = None
            timing_reliable = True
            _gate_until = 0
            def __init__(self, *args, **kwargs): self.echo_mode = kwargs['echo_mode']
            async def join(self): pass
            async def audio(self):
                yield AudioFrame(0, bytes(480), 24000)
                await asyncio.sleep(0.3)  # the meeting lasts long enough for the request and hand-off
            def request_stop(self): pass
            async def leave(self): pass
            def diagnostics(self): return {}

        class Agent:
            tasks = None
            def __init__(self, key, audio, center, emit, **kwargs):
                self.emit, self.model, self.last_speech_end = emit, 'test', None
                Agent.tasks = center
            async def run(self):
                for _ in range(200):
                    if len(Agent.tasks.dispatcher.transcript):
                        break
                    await asyncio.sleep(0.005)
                Agent.result = Agent.tasks.submit('Find how many people Hall A seats.', artifact_title='Hall A')
                await asyncio.Event().wait()
            async def notify_tasks(self): await asyncio.Event().wait()
            async def append(self, frame): pass

        class Ears:
            def __init__(self, *args, **kwargs):
                self.model = kwargs['model']; self.language = kwargs['language']; self.rate = kwargs['rate']
            async def transcribe(self, frames):
                async for _ in frames:
                    break
                yield TranscriptEvent('m', 'e1', 10, 'Sparkie, how many people does Hall A seat?', 'Ann')
                await asyncio.sleep(0.2)

        class Backend:
            name, model = 'fake', 'fake-model'
            async def decide(self, request):
                await asyncio.sleep(0)
                return json.dumps({'actions': []})
            async def close(self): pass

        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), input_device=None, output_device=None,
                                   echo_mode='headphones', seconds=10, language='en')
            read_fd, write_fd = os.pipe()
            os.close(write_fd)
            stream = os.fdopen(read_fd)
            old_umask = os.umask(0o077)
            try:
                with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake', 'DEEPGRAM_API_KEY': 'fake', 'SPARKIE_STT': 'deepgram',
                                             'SPARKIE_DISPATCHER': 'work'}), \
                     patch('sparkie.dispatcher_backends.configured_dispatcher_backend', return_value=Backend()), \
                     patch.object(realtime_session, 'configured_task_worker', return_value=DryWorker(0.01)), \
                     patch.object(realtime_session, 'RealtimeLocalAudio', Audio), \
                     patch.object(realtime_session, 'RealtimeAgent', Agent), \
                     patch.object(realtime_session, 'DeepgramEars', Ears), \
                     patch('sys.stdin', stream), redirect_stdout(io.StringIO()):
                    result = await realtime_session.run(args)
            finally:
                os.umask(old_umask)
                stream.close()
            session = next(Path(directory).iterdir())
            report = json.loads((session / 'run.json').read_text())
            self.assertEqual(result, 0, report.get('failure'))
            self.assertIsInstance(Agent.tasks, VoiceTasks)
            self.assertIn('task_id', Agent.result)
            items = json.loads((session / 'items.json').read_text())['items']
            self.assertEqual([(i['origin'], i['owner'], i['source']['line']) for i in items], [('asked', 'sparkie', 1)])
            self.assertEqual(items[0]['task']['task_id'], Agent.result['task_id'])
            self.assertEqual(items[0]['task']['started_by'], 'voice')

    async def test_bad_shadow_setting_turns_dispatcher_off_but_meeting_runs(self):
        class Audio:
            captured_samples = 0
            audio_origin = None
            timing_reliable = True
            _gate_until = 0
            def __init__(self, *args, **kwargs): self.echo_mode = kwargs['echo_mode']
            async def join(self): pass
            async def audio(self):
                yield AudioFrame(0, bytes(480), 24000)
            def request_stop(self): pass
            async def leave(self): pass
            def diagnostics(self): return {}

        class Agent:
            def __init__(self, *args, **kwargs): self.model, self.last_speech_end = 'test', None
            async def run(self): await asyncio.Event().wait()
            async def notify_tasks(self): await asyncio.Event().wait()
            async def append(self, frame): pass

        class Ears:
            def __init__(self, *args, **kwargs):
                self.model = kwargs['model']; self.language = kwargs['language']; self.rate = kwargs['rate']
            async def transcribe(self, frames):
                async for _ in frames:
                    break
                return
                yield

        with tempfile.TemporaryDirectory() as directory:
            args = SimpleNamespace(output=Path(directory), input_device=None, output_device=None,
                                   echo_mode='headphones', seconds=10, language='en')
            read_fd, write_fd = os.pipe()
            os.close(write_fd)
            stream = os.fdopen(read_fd)
            old_umask = os.umask(0o077)
            try:
                with patch.dict(os.environ, {'OPENAI_API_KEY': 'fake', 'DEEPGRAM_API_KEY': 'fake', 'SPARKIE_STT': 'deepgram',
                                             'SPARKIE_DISPATCHER': 'shadow', 'SPARKIE_DISPATCHER_BACKEND': 'devin'}), \
                     patch.object(realtime_session, 'RealtimeLocalAudio', Audio), \
                     patch.object(realtime_session, 'RealtimeAgent', Agent), \
                     patch.object(realtime_session, 'DeepgramEars', Ears), \
                     patch('sys.stdin', stream), redirect_stdout(io.StringIO()):
                    result = await realtime_session.run(args)
            finally:
                os.umask(old_umask)
                stream.close()
            self.assertEqual(result, 0)
            session = next(Path(directory).iterdir())
            events = [json.loads(line) for line in (session / 'events.jsonl').read_text().splitlines()]
            failed = [e for e in events if e['type'] == 'dispatcher_config_failed']
            self.assertEqual(failed[0]['error'], 'SPARKIE_DISPATCHER_BACKEND must be codex, codex-exec or claude')
            self.assertNotIn('dispatcher', json.loads((session / 'run.json').read_text()))
            self.assertFalse((session / 'items.json').exists())

    def test_dispatcher_is_off_unless_asked(self):
        from sparkie.dispatcher_backends import configured_dispatcher
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(configured_dispatcher(directory, lambda *a, **k: None, {}))
            self.assertIsNone(configured_dispatcher(directory, lambda *a, **k: None, {'SPARKIE_DISPATCHER': 'off'}))
            for env in ({'SPARKIE_DISPATCHER': 'live'},
                        {'SPARKIE_DISPATCHER': 'shadow', 'SPARKIE_DISPATCHER_DRAIN_SECONDS': '-1'}):
                with self.subTest(env=env), self.assertRaises(ValueError):
                    configured_dispatcher(directory, lambda *a, **k: None, env)
            dispatcher = configured_dispatcher(directory, lambda *a, **k: None,
                                               {'SPARKIE_DISPATCHER': 'shadow', 'SPARKIE_DISPATCHER_DRAIN_SECONDS': '2'})
            self.assertEqual((dispatcher.mode, dispatcher.drain_seconds, dispatcher.backend.name), ('shadow', 2.0, 'codex'))
