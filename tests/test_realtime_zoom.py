"""Offline Zoom transport tests; fake SDK progress is not real meeting evidence."""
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

import numpy as np
from sparkie.audio import AudioFrame
from sparkie.providers import ProviderError
from sparkie.zoom_errors import ZoomMicrophoneMuted
from sparkie.realtime_zoom_audio import PCMResampler, RealtimeZoomAudio
from sparkie.realtime import RealtimeAgent


class ResamplerTests(unittest.TestCase):
    def test_stream_boundaries_do_not_change_signal_or_duration(self):
        for source, target in [(32000, 24000), (24000, 32000)]:
            signal = (12000 * np.sin(np.arange(source) * (2 * np.pi * 1000 / source))).astype('<i2').tobytes()
            whole = PCMResampler(source, target).feed(signal, final=True)
            stream = PCMResampler(source, target)
            chunks = [stream.feed(signal[i:i+638]) for i in range(0, len(signal), 638)]
            chunks.append(stream.feed(b'', final=True))
            actual = b''.join(chunks)
            self.assertEqual(len(actual), target * 2)
            # Integer dithering may differ by a few LSB; boundaries must not add clicks.
            a, b = np.frombuffer(actual, '<i2').astype(float), np.frombuffer(whole, '<i2').astype(float)
            self.assertLess(np.max(np.abs(a - b)), 5)
            self.assertGreater(np.sqrt(np.mean(a*a)), 8000)


class Meeting:
    def __init__(self):
        self.packets = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.block = False
        self.stopped = asyncio.Event()
        self.mic_ready = asyncio.Event()
        self.mic_ready.set()
        self.failure = None
        self.fail = False
        self.mute_playbacks = 0
        self.stop_calls = 0
    async def join(self): pass
    async def play_audio(self, pcm, rate):
        self.packets.append((pcm, rate))
        self.started.set()
        if self.fail:
            # A real transport break sets meeting.failure before waiters see it.
            self.failure = RuntimeError('SDK disconnected')
            raise self.failure
        if self.mute_playbacks:
            self.mute_playbacks -= 1
            self.mic_ready.clear()
            raise ZoomMicrophoneMuted('Zoom microphone was muted during playback')
        if self.block:
            await self.release.wait()
        await asyncio.sleep(.001)
    async def stop_speaking(self): self.stop_calls += 1
    async def leave(self): self.stopped.set()
    def request_stop(self): self.stopped.set()
    async def audio(self):
        for i in range(100):
            if self.stopped.is_set():
                return
            await asyncio.sleep(0)
            yield AudioFrame(i, bytes(640), 32000)
    def diagnostics(self): return {'remote_audible_latency_measured': False}


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.meeting = Meeting()
        self.events = []
        self.audio = RealtimeZoomAudio(self.meeting, on_event=lambda kind, **kw: self.events.append((kind, kw)))
        await self.audio.join()
    async def asyncTearDown(self): await self.audio.leave()

    async def wait_drained(self, ident):
        async with asyncio.timeout(2):
            while not self.audio.outputs[ident].drained:
                await asyncio.sleep(.001)

    async def test_input_is_real_resampled_pcm24k(self):
        frames = [frame async for frame in self.audio.audio()]
        self.assertTrue(all(frame.sample_rate == 24000 for frame in frames))
        self.assertEqual(sum(len(frame.pcm) for frame in frames), 48000)
        self.assertEqual(self.audio.captured_samples, 24000)

    async def test_streams_before_generation_done_and_flushes_final_samples(self):
        self.audio.append_output('answer', bytes(24000))  # half second
        await asyncio.wait_for(self.meeting.started.wait(), 1)
        self.assertFalse(self.audio.outputs['answer'].finished)
        self.audio.append_output('answer', bytes(4810))
        self.audio.finish_output('answer')
        await self.wait_drained('answer')
        # Rounded rational conversion length; no per-chunk rate reset or lost tail.
        self.assertEqual(sum(len(pcm) for pcm, _ in self.meeting.packets), round(28810 / 2 * 4 / 3) * 2)
        self.assertTrue(all(rate == 32000 and len(pcm) <= 6400 for pcm, rate in self.meeting.packets))
        self.assertEqual(self.audio.outputs['answer'].played_ms(), 28810 // 48)
        self.assertFalse(self.audio.diagnostics()['remote_audibility_verified'])
        self.assertFalse(any(kind == 'realtime_audio_started' for kind, _ in self.events))

    async def test_interrupt_clears_pending_audio_and_new_response_can_play(self):
        self.meeting.block = True
        self.audio.append_output('old', bytes(48000))
        self.audio.finish_output('old')
        await asyncio.wait_for(self.meeting.started.wait(), 1)
        await self.audio.stop_speaking()
        self.assertEqual(self.audio.buffered, 0)
        self.assertEqual(self.audio.outputs['old'].played_ms(), 0)  # in-flight packet unconfirmed
        self.audio.append_output('old', bytes(960))  # late delta cannot revive it
        self.assertEqual(self.audio.buffered, 0)
        self.meeting.block = False
        self.audio.append_output('new', bytes(4800))
        self.audio.finish_output('new')
        await self.wait_drained('new')
        self.assertEqual(self.audio.outputs['new'].played_ms(), 100)
        self.assertEqual(len(self.meeting.packets), 2)

    async def test_queue_overflow_is_explicit(self):
        with self.assertRaises(ProviderError):
            self.audio.append_output('too-large', bytes(48000 * 121))

    async def test_fast_generation_longer_than_15_seconds_drains_in_full(self):
        self.meeting.block = True
        for _ in range(30):
            self.audio.append_output('long', bytes(48000))
        self.audio.finish_output('long')
        await asyncio.wait_for(self.meeting.started.wait(), 1)
        self.assertGreater(self.audio.buffered, 64000 * 15)
        self.meeting.release.set()
        await self.wait_drained('long')
        self.assertEqual(self.audio.outputs['long'].played_ms(), 30000)
        self.assertEqual(sum(len(pcm) for pcm, _ in self.meeting.packets), 64000 * 30)
        self.assertEqual(self.audio.buffered, 0)

    async def test_120_seconds_fits_and_multiple_items_share_one_bound(self):
        self.audio.append_output('full', bytes(48000 * 120))
        self.audio.finish_output('full')
        self.assertEqual(self.audio.buffered, self.audio.MAX_BUFFER_BYTES)
        with self.assertRaisesRegex(ProviderError, 'queue full'):
            self.audio.append_output('another', bytes(48000))
        self.assertLessEqual(self.audio.buffered, self.audio.MAX_BUFFER_BYTES)
        await self.audio.stop_speaking()
        self.assertEqual(self.audio.buffered, 0)
        self.assertFalse(self.audio.waiting)
        self.assertTrue(all(not o.pending and o.resampler is None for o in self.audio.outputs.values()))

    async def test_captured_gate_survives_queue_delay_and_resampling(self):
        async def captured():
            # Gate has already expired when these queued frames are consumed.
            for i in range(100):
                yield AudioFrame(i, b'\x00\x20' * 320, 32000, i < 50)
        self.meeting.audio = captured
        self.audio._gate_until = 0
        frames = [f async for f in self.audio.audio()]
        self.assertEqual(sum(len(f.pcm) for f in frames), 48000)
        gated = [f for f in frames if f.gated]
        self.assertTrue(gated)
        self.assertTrue(all(not any(f.pcm) for f in gated))
        self.assertTrue(any(any(f.pcm) for f in frames if not f.gated))

    async def test_gate_covers_generation_gaps_and_tail(self):
        self.audio.append_output('gap', bytes(2))
        self.assertTrue(self.audio.input_gated())
        await self.audio.stop_speaking()
        self.assertTrue(self.audio.input_gated())
        with patch('sparkie.realtime_zoom_audio.time.monotonic', return_value=self.audio._gate_until + .01):
            self.assertFalse(self.audio.input_gated())

    async def test_idle_speech_start_preserves_pcm_and_existing_tail(self):
        agent = RealtimeAgent('fake', self.audio, None, lambda *a, **k: None)
        agent.ws = SimpleNamespace(send=AsyncMock())
        await agent.handle({'type': 'input_audio_buffer.speech_started'})
        self.assertFalse(self.audio.input_gated())
        self.assertEqual(self.meeting.stop_calls, 0)
        async def human_audio():
            for i in range(100):
                yield AudioFrame(i, b'\x00\x20' * 320, gated=self.audio.input_gated())
        self.meeting.audio = human_audio
        frames = [f async for f in self.audio.audio()]
        self.assertTrue(all(not f.gated for f in frames))
        self.assertTrue(any(any(f.pcm) for f in frames))
        self.audio._gate_until = 123.0
        with patch('sparkie.realtime_zoom_audio.time.monotonic', return_value=122.9):
            await agent.handle({'type': 'input_audio_buffer.speech_started'})
            self.assertEqual(self.audio._gate_until, 123.0)
            self.assertTrue(self.audio.input_gated())

    async def test_gate_stays_closed_while_waiting_for_native_cancel(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def cancel():
            entered.set()
            await release.wait()
        self.meeting.stop_speaking = cancel
        self.audio.append_output('pending', bytes(2))
        stop = asyncio.create_task(self.audio.stop_speaking())
        await entered.wait()
        with patch('sparkie.realtime_zoom_audio.time.monotonic', return_value=100000000000):
            self.assertTrue(self.audio.input_gated())
        release.set()
        await stop
        self.assertTrue(self.audio.input_gated())

    async def test_generation_burst_cancels_reply_without_killing_session(self):
        import base64
        self.meeting.block = True
        events = []
        agent = RealtimeAgent('fake', self.audio, None,
                              lambda kind, **kw: events.append((kind, kw)))
        agent.ws = SimpleNamespace(send=AsyncMock())
        await agent.handle({'type': 'response.created', 'response': {'id': 'burst'}})
        # An undrained burst exceeding the bounded backlog remains recoverable.
        await agent.handle({'type': 'response.output_audio.delta', 'response_id': 'burst',
                            'item_id': 'long', 'delta': base64.b64encode(bytes(48000 * 121)).decode()})
        self.assertEqual(self.audio.buffered, 0)
        self.assertTrue(self.audio.outputs['long'].cancelled.is_set())
        messages = [json.loads(c.args[0]) for c in agent.ws.send.await_args_list]
        self.assertEqual(messages[-2]['type'], 'response.cancel')
        self.assertEqual(messages[-1]['type'], 'conversation.item.truncate')
        self.assertEqual(messages[-1]['audio_end_ms'], 0)
        self.assertTrue(any(kind == 'realtime_playback_limited' for kind, _ in events))
        await agent.handle({'type': 'response.output_audio.delta', 'response_id': 'burst',
                            'item_id': 'long', 'delta': base64.b64encode(bytes(4800)).decode()})
        self.assertEqual(self.audio.buffered, 0)
        await agent.handle({'type': 'response.done', 'response': {'id': 'burst', 'status': 'cancelled'}})
        self.meeting.block = False
        # Recovery waits for the next committed user turn before fresh generation.
        await agent.handle({'type': 'input_audio_buffer.committed', 'item_id': 'new-human-turn'})
        await agent.handle({'type': 'response.created', 'response': {'id': 'next'}})
        await agent.handle({'type': 'response.output_audio.delta', 'response_id': 'next',
                            'item_id': 'next', 'delta': base64.b64encode(bytes(4800)).decode()})
        await agent.handle({'type': 'response.output_audio.done', 'item_id': 'next'})
        await self.wait_drained('next')
        self.assertEqual(self.audio.outputs['next'].played_ms(), 100)

    async def test_transient_mute_pauses_output_without_failing_session(self):
        self.meeting.mute_playbacks = 1
        self.audio.append_output('item', bytes(48000))
        self.audio.finish_output('item')
        await asyncio.wait_for(self.meeting.started.wait(), 1)
        async with asyncio.timeout(2):
            while not any(k == 'zoom_playback_muted' for k, _ in self.events):
                await asyncio.sleep(.01)
        self.assertIsNone(self.audio.failure)
        self.assertFalse(self.meeting.stopped.is_set())
        self.assertFalse(self.audio.outputs['item'].drained)
        self.assertFalse(self.audio.outputs['item'].cancelled.is_set())
        self.meeting.mic_ready.set()
        await self.wait_drained('item')
        self.assertGreater(self.audio.outputs['item'].played_ms(), 0)
        # The unacknowledged packet must be retried, not silently discarded.
        self.assertEqual(self.audio.outputs['item'].submitted, 64000)
        self.assertEqual(self.meeting.packets[0], self.meeting.packets[1])

    async def test_playback_timeout_is_not_misreported_as_mute_or_played_audio(self):
        self.meeting.play_audio = AsyncMock(side_effect=TimeoutError('missing acknowledgement'))
        self.audio.append_output('timeout', bytes(4800))
        self.audio.finish_output('timeout')
        async with asyncio.timeout(1):
            while self.audio.failure is None and not self.audio.outputs['timeout'].drained:
                await asyncio.sleep(.001)
        self.assertIsInstance(self.audio.failure, TimeoutError)
        self.assertFalse(self.audio.outputs['timeout'].drained)
        self.assertEqual(self.audio.outputs['timeout'].played_ms(), 0)
        self.assertNotIn('zoom_playback_muted', [k for k, _ in self.events])

    async def test_cancel_while_waiting_for_unmute_never_replays_old_packet(self):
        self.meeting.mute_playbacks = 1
        self.audio.append_output('old', bytes(4800))
        self.audio.finish_output('old')
        async with asyncio.timeout(1):
            while not any(k == 'zoom_playback_muted' for k, _ in self.events):
                await asyncio.sleep(.001)
        await self.audio.stop_speaking()
        self.meeting.mic_ready.set()
        self.audio.append_output('new', b'\x01\0' * 2400)
        self.audio.finish_output('new')
        await self.wait_drained('new')
        self.assertTrue(self.audio.outputs['old'].cancelled.is_set())
        self.assertEqual(self.audio.outputs['old'].submitted, 0)
        self.assertEqual(len(self.meeting.packets), 2)
        self.assertEqual(self.audio.outputs['new'].submitted, 6400)

    async def test_sdk_failure_stops_input_and_propagates(self):
        self.meeting.fail = True
        self.audio.append_output('failed', bytes(4800))
        self.audio.finish_output('failed')
        async with asyncio.timeout(1):
            while self.audio.failure is None:
                await asyncio.sleep(.001)
        with self.assertRaisesRegex(RuntimeError, 'SDK disconnected'):
            _ = [frame async for frame in self.audio.audio()]

    async def test_agent_uses_conservative_progress_for_truncation(self):
        self.meeting.block = True
        self.audio.append_output('item', bytes(48000))
        await asyncio.wait_for(self.meeting.started.wait(), 1)
        agent = RealtimeAgent('fake', self.audio, None, lambda *a, **k: None)
        agent.ws = SimpleNamespace(send=AsyncMock())
        agent.response_id = 'response'
        await agent.interrupt()
        messages = [json.loads(call.args[0]) for call in agent.ws.send.await_args_list]
        self.assertEqual(messages[-1]['type'], 'conversation.item.truncate')
        self.assertEqual(messages[-1]['audio_end_ms'], 0)

    async def test_background_notification_waits_for_zoom_output(self):
        self.meeting.block = True
        self.audio.append_output('item', bytes(4800))
        self.audio.finish_output('item')
        agent = RealtimeAgent('fake', self.audio, None, lambda *a, **k: None)
        self.assertFalse(agent.notification_ready())
        self.meeting.release.set()
        await self.wait_drained('item')
        self.assertTrue(agent.notification_ready())

    async def test_delegated_task_does_not_block_zoom_input_and_result_reaches_frontend(self):
        from sparkie.task_center import TranscriptLedger, TaskCenter
        release = asyncio.Event()
        class Worker:
            async def run(self, request, transcript):
                await release.wait()
                return 'Verified synthetic research result'
        with tempfile.TemporaryDirectory() as directory:
            center = TaskCenter(TranscriptLedger(Path(directory)), Worker(), lambda *a, **k: None)
            agent = RealtimeAgent('fake', self.audio, center, lambda *a, **k: None)
            agent.ws = SimpleNamespace(send=AsyncMock())
            agent.ready.set()
            notifier = asyncio.create_task(agent.notify_tasks())
            try:
                await agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                    'call_id': 'c', 'name': 'delegate_task',
                                    'arguments': json.dumps({'request': 'Research a synthetic topic'})})
                job = next(iter(center.jobs.values()))
                self.assertIn(job['status'], ('queued', 'running'))
                # Conference input can continue into the real frontend while its task is pending.
                async for frame in self.audio.audio():
                    await agent.append(frame)
                self.assertGreater(agent.sent_seconds, .9)
                self.assertNotEqual(job['status'], 'completed')
                release.set()
                async with asyncio.timeout(2):
                    while not any(json.loads(c.args[0]).get('type') == 'response.create'
                                  for c in agent.ws.send.await_args_list):
                        await asyncio.sleep(.01)
                messages = [json.loads(c.args[0]) for c in agent.ws.send.await_args_list]
                self.assertTrue(any('Verified synthetic research result' in json.dumps(m) for m in messages))
                self.assertEqual(job['status'], 'completed')
            finally:
                notifier.cancel()
                await asyncio.gather(notifier, return_exceptions=True)
                await center.close()


class BrowserMeeting(Meeting):
    """A browser meeting: nobody else can unmute Sparkie, so the session asks for its microphone."""
    mute_cuts_reply = True

    def __init__(self):
        super().__init__()
        self.mute_at = None  # someone mutes Sparkie while this packet (by index) is being played
        self.unmute_requests = 0

    async def play_audio(self, pcm, rate):
        if not self.mic_ready.is_set():
            raise ZoomMicrophoneMuted('Zoom microphone is not ready')  # as the real bridge: nothing is sent
        if len(self.packets) == self.mute_at:
            self.mute_at = None
            self.mute_playbacks = 1
        await super().play_audio(pcm, rate)

    async def request_unmute(self):
        self.unmute_requests += 1


class BrowserMuteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.meeting = BrowserMeeting()
        self.events = []
        self.audio = RealtimeZoomAudio(self.meeting, on_event=lambda kind, **kw: self.events.append((kind, kw)))
        await self.audio.join()
        self.addAsyncCleanup(self.audio.leave)

    async def until(self, condition):
        async with asyncio.timeout(2):
            while not condition():
                await asyncio.sleep(.001)

    def muted(self, action):
        return [kw['item_id'] for kind, kw in self.events if kind == 'zoom_playback_muted' and kw.get('action') == action]

    async def test_a_mute_while_speaking_ends_the_reply_and_a_new_reply_asks_for_the_microphone(self):
        self.meeting.mute_at = 3
        self.audio.append_output('old', bytes(96000))  # two seconds
        self.audio.finish_output('old')
        await self.until(lambda: self.muted('reply_cut'))
        old = self.audio.outputs['old']
        await self.until(old.cancelled.is_set)
        self.assertEqual((old.played_ms(), len(old.pending), self.audio.buffered), (300, 0, 0))
        self.assertEqual(self.meeting.stop_calls, 1)
        self.assertEqual(self.meeting.unmute_requests, 0)  # Sparkie stays muted until it has something new
        # Unmuted later by whoever: the rest of the old reply is still never played.
        self.meeting.mic_ready.set()
        await asyncio.sleep(.05)
        self.assertEqual(len(self.meeting.packets), 4)
        self.audio.append_output('old', bytes(4800))
        self.assertEqual(self.audio.buffered, 0)
        self.assertIsNone(self.audio.failure)

        self.meeting.mic_ready.clear()
        self.audio.append_output('new', b'\x01\0' * 4800)  # 200 ms
        self.audio.finish_output('new')
        await self.until(lambda: self.meeting.unmute_requests)
        await asyncio.sleep(.05)
        self.assertEqual((self.meeting.unmute_requests, len(self.meeting.packets)), (1, 4))  # asked once, then waits
        self.assertEqual(self.muted('unmute_requested'), ['new'])
        self.meeting.mic_ready.set()  # the helper's M
        await self.until(lambda: self.audio.outputs['new'].drained)
        self.assertEqual(self.audio.outputs['new'].played_ms(), 200)
        self.assertTrue(all(any(pcm) for pcm, _ in self.meeting.packets[4:]))  # only the new reply's audio
        self.assertEqual(self.meeting.unmute_requests, 1)

    async def test_muted_again_before_the_new_reply_starts_cuts_it_instead_of_asking_again(self):
        self.meeting.mic_ready.clear()
        self.audio.append_output('reply', bytes(9600))
        self.audio.finish_output('reply')
        await self.until(lambda: self.meeting.unmute_requests)
        self.meeting.mute_at = 0   # unmuted on request, and muted again during the first packet
        self.meeting.mic_ready.set()
        await self.until(lambda: self.muted('reply_cut'))
        await self.until(self.audio.outputs['reply'].cancelled.is_set)
        self.meeting.mic_ready.set()
        await asyncio.sleep(.05)
        self.assertEqual((self.meeting.unmute_requests, len(self.meeting.packets)), (1, 1))
        self.assertEqual(self.audio.outputs['reply'].played_ms(), 0)

    async def test_a_mute_between_two_packets_of_a_reply_ends_it_too(self):
        self.audio.append_output('reply', bytes(7200))  # one whole packet; more is still being generated
        await self.until(lambda: self.audio.outputs['reply'].submitted)
        self.meeting.mic_ready.clear()
        self.audio.append_output('reply', bytes(48000))
        self.audio.finish_output('reply')
        await self.until(self.audio.outputs['reply'].cancelled.is_set)
        self.assertEqual((self.muted('reply_cut'), self.meeting.unmute_requests), (['reply'], 0))
        self.assertEqual((self.audio.outputs['reply'].played_ms(), len(self.meeting.packets)), (100, 1))

    async def test_the_session_records_only_what_was_played_before_the_mute(self):
        import base64
        events = []
        agent = RealtimeAgent('fake', self.audio, None, lambda kind, **kw: events.append((kind, kw)))
        agent.ws = SimpleNamespace(send=AsyncMock())
        self.meeting.mute_at = 3
        await agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await agent.handle({'type': 'response.output_audio.delta', 'response_id': 'r1', 'item_id': 'reply',
                            'delta': base64.b64encode(bytes(96000)).decode()})
        await self.until(lambda: any(kind == 'realtime_interrupted' for kind, _ in events))
        messages = [json.loads(call.args[0]) for call in agent.ws.send.await_args_list]
        self.assertIn({'type': 'response.cancel', 'response_id': 'r1'}, messages)
        cut = [m for m in messages if m['type'] == 'conversation.item.truncate']
        self.assertEqual([(m['item_id'], m['audio_end_ms']) for m in cut], [('reply', 300)])
        self.assertIn(('realtime_interrupted', {'item_id': 'reply', 'played_ms': 300}), events)
        self.assertTrue(self.audio.outputs['reply'].cancelled.is_set())
        # The rest of that response, still arriving, is not spoken after an unmute either.
        self.meeting.mic_ready.set()
        await agent.handle({'type': 'response.output_audio.delta', 'response_id': 'r1', 'item_id': 'reply',
                            'delta': base64.b64encode(bytes(4800)).decode()})
        await asyncio.sleep(.05)
        self.assertEqual((len(self.meeting.packets), self.audio.buffered, self.meeting.unmute_requests), (4, 0, 0))

    async def test_a_mute_is_a_stop_for_the_session_not_a_pause(self):
        import base64
        from sparkie.zoom_output import ZoomOutputPolicy
        events = []
        emit = lambda kind, **kw: events.append((kind, kw))
        policy = ZoomOutputPolicy(self.audio, emit)
        agent = RealtimeAgent('fake', self.audio, None, emit, output_policy=policy)
        agent.ws = SimpleNamespace(send=AsyncMock())
        turn = {'speaker': 'Ana', 'text': 'Sparkie, what is on the agenda?', 'sequence': (1, 0), 'attempts': 0}
        policy.open('addressed_turn')
        policy.requested()
        agent.answering = {'turns': [turn], 'response': None, 'items': set()}
        self.meeting.mute_at = 0   # muted in the first 100 ms: too little heard for it to count as an answer
        await agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await agent.handle({'type': 'response.output_audio.delta', 'response_id': 'r1', 'item_id': 'reply',
                            'delta': base64.b64encode(bytes(96000)).decode()})
        await self.until(lambda: any(kind == 'realtime_interrupted' for kind, _ in events))
        self.assertIn(('zoom_output_state', {'muted': True, 'reason': 'microphone_muted',
                                             'remote_audibility_verified': False}), events)
        # Not asked again on its own, and no result is read out, until someone speaks to Sparkie.
        self.assertEqual((agent.addressed, agent.answering), ([], None))
        self.assertTrue(policy.notifications_paused)
        self.assertFalse(agent.awaiting_turn)
        self.assertFalse(policy.item_allowed('reply'))
        self.assertEqual(self.meeting.unmute_requests, 0)

    async def test_a_mute_while_sparkie_is_silent_is_a_stop_too(self):
        from sparkie.zoom_output import ZoomOutputPolicy
        events = []
        emit = lambda kind, **kw: events.append((kind, kw))
        policy = ZoomOutputPolicy(self.audio, emit)
        agent = RealtimeAgent('fake', self.audio, None, emit, output_policy=policy)
        agent.ws = SimpleNamespace(send=AsyncMock())
        self.assertFalse(policy.notifications_paused)
        self.meeting.mic_ready.clear()
        self.meeting.on_muted()            # the helper's N, with nothing being said
        await self.until(lambda: policy.notifications_paused)
        # A finished task or a planned remark is now held until someone speaks to Sparkie, so the
        # microphone is not asked for on Sparkie's own account.
        await asyncio.sleep(.05)
        self.assertEqual((self.meeting.unmute_requests, len(self.meeting.packets)), (0, 0))
        self.assertIsNone(self.audio.failure)

    async def test_one_stop_for_a_mute_that_the_helper_and_a_failed_packet_both_report(self):
        cut = AsyncMock(side_effect=self.audio.stop_speaking)
        self.audio.muted_reply = cut
        self.audio.append_output('reply', bytes(96000))
        self.audio.finish_output('reply')
        await self.until(lambda: len(self.meeting.packets) >= 2)
        self.meeting.mic_ready.clear()
        self.meeting.on_muted()
        await self.until(self.audio.outputs['reply'].cancelled.is_set)
        await asyncio.sleep(.05)
        self.assertEqual(cut.await_count, 1)
        self.assertEqual(self.meeting.unmute_requests, 0)

    async def test_a_microphone_that_does_not_come_back_drops_the_reply_instead_of_holding_it(self):
        cut = AsyncMock(side_effect=self.audio.stop_speaking)
        self.audio.muted_reply = cut
        self.audio.UNMUTE_WAIT_SECONDS = .3
        self.meeting.mic_ready.clear()
        self.audio.append_output('reply', bytes(9600))
        self.audio.finish_output('reply')
        await self.until(lambda: self.meeting.unmute_requests)
        self.assertEqual(self.muted('reply_dropped'), [])       # it waits first
        await self.until(lambda: self.muted('reply_dropped'))
        await self.until(self.audio.outputs['reply'].cancelled.is_set)
        self.assertEqual((cut.await_count, self.meeting.unmute_requests, len(self.meeting.packets)), (1, 1, 0))
        self.assertIsNone(self.audio.failure)
        # The next reply asks again.
        self.audio.append_output('next', b'\x01\0' * 4800)
        self.audio.finish_output('next')
        await self.until(lambda: self.meeting.unmute_requests == 2)
        self.meeting.mic_ready.set()
        await self.until(lambda: self.audio.outputs['next'].drained)
        self.assertEqual(self.audio.outputs['next'].played_ms(), 200)

    async def test_zoom_keeps_waiting_for_the_host_and_resumes(self):
        meeting = Meeting()   # no mute_cuts_reply: a Zoom host mutes and unmutes
        events = []
        audio = RealtimeZoomAudio(meeting, on_event=lambda kind, **kw: events.append((kind, kw)))
        cut = AsyncMock()
        audio.muted_reply = cut
        await audio.join()
        self.addAsyncCleanup(audio.leave)
        meeting.mute_playbacks = 1
        audio.append_output('item', bytes(9600))
        audio.finish_output('item')
        await self.until(lambda: any(kind == 'zoom_playback_muted' for kind, _ in events))
        self.assertEqual([kw for kind, kw in events if kind == 'zoom_playback_muted'], [
            {'item_id': 'item', 'note': 'Retry unacknowledged packet after unmute; up to 100ms may repeat.'}])
        meeting.mic_ready.set()
        await self.until(lambda: audio.outputs['item'].drained)
        self.assertEqual(audio.outputs['item'].played_ms(), 200)
        cut.assert_not_awaited()


class CLISelectionTests(unittest.TestCase):
    def test_realtime_accepts_one_hour(self):
        from sparkie.realtime_session import main
        with patch('sparkie.realtime_session.load_dotenv'), \
             patch('sys.argv', ['realtime', '--transport', 'zoom', '--seconds', '3600']), \
             patch('sparkie.realtime_session.run', new=AsyncMock(return_value=0)) as run:
            self.assertEqual(main(), 0)
            self.assertEqual(run.await_args.args[0].seconds, 3600)

    def test_zoom_defaults_to_realtime_not_legacy_tts(self):
        from sparkie.cli import main
        with patch('sparkie.cli.load_dotenv'), \
             patch('sys.argv', ['sparkie', 'zoom']), \
             patch('sparkie.realtime_session.run', new=AsyncMock(return_value=0)) as run:
            with self.assertRaises(SystemExit) as result:
                main()
            self.assertEqual(result.exception.code, 0)
            args = run.await_args.args[0]
            self.assertEqual(args.transport, 'zoom')


class SessionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_zoom_pcm_goes_to_both_providers_and_uses_task_center(self):
        from sparkie import realtime_session
        from sparkie.task_center import TaskCenter
        from sparkie.contracts import TranscriptEvent
        received, captured_centers, transcribed = [], [], []
        meeting = Meeting()
        async def captured():
            for i in range(100):
                yield AudioFrame(i, b'\x00\x20' * 320, 32000, i < 50)
            meeting.duration_expired = True
        meeting.audio = captured
        class Agent:
            def __init__(self, key, audio, center, emit, **kwargs):
                self.ready = asyncio.Event()
                self.model = 'test'
                self.last_speech_end = None
                captured_centers.append(center)
            async def run(self): self.ready.set(); await asyncio.Event().wait()
            async def append(self, frame): received.append(frame)
            async def human_transcript(self, record):
                self.final_human_record = record
            async def notify_tasks(self): await asyncio.Event().wait()
        class Ears:
            def __init__(self, *args, **kw):
                self.model, self.language, self.rate = kw['model'], kw['language'], kw['rate']
                self.on_ready = kw['on_ready']
            async def transcribe(self, frames):
                self.on_ready()
                async for frame in frames:
                    self.assert_rate = frame.sample_rate
                    transcribed.append(frame)
                yield TranscriptEvent('test', 'e1', 0, 'Please research this question.')
        with tempfile.TemporaryDirectory() as directory:
            read_fd, write_fd = os.pipe()
            os.close(write_fd)
            with os.fdopen(read_fd) as stdin, \
                 patch.dict(os.environ, {'OPENAI_API_KEY': 'fake', 'DEEPGRAM_API_KEY': 'fake', 'SPARKIE_STT': 'deepgram', 'ZOOM_PLATFORM': 'macos', 'SPARKIE_FAST_MODEL': 'off'}), \
                 patch('sparkie.zoom_audio.ZoomMacAudioMeeting', return_value=meeting), \
                 patch.object(realtime_session, 'RealtimeAgent', Agent), \
                 patch.object(realtime_session, 'DeepgramEars', Ears), \
                 patch('sys.stdin', stdin), redirect_stdout(io.StringIO()):
                args = SimpleNamespace(transport='zoom', seconds=10, language='en', output=Path(directory))
                old_umask = os.umask(0o077)
                try:
                    self.assertEqual(await realtime_session.run(args), 0)
                finally:
                    os.umask(old_umask)
            self.assertEqual(sum(len(f.pcm) for f in received), 48000)
            self.assertEqual(received, transcribed)
            self.assertTrue(any(f.gated for f in received))
            self.assertTrue(all(not any(f.pcm) for f in received if f.gated))
            self.assertTrue(any(any(f.pcm) for f in received if not f.gated))
            self.assertTrue(all(f.sample_rate == 24000 for f in received))
            self.assertIsInstance(captured_centers[0], TaskCenter)
            path = next(Path(directory).iterdir())
            self.assertIn('Please research', (path / 'transcript.jsonl').read_text())
            report = json.loads((path / 'run.json').read_text())
            self.assertEqual(report['transport'], 'zoom')
            self.assertEqual(report['exit_reason'], 'duration_elapsed')
            self.assertEqual(report['configured_duration_seconds'], 10)
            events = [json.loads(line) for line in (path / 'events.jsonl').read_text().splitlines()]
            self.assertTrue(any(e['type'] == 'session_duration_elapsed' for e in events))
            self.assertTrue(any(e['type'] == 'listening_ready' and 'duration_deadline_elapsed_ms' in e for e in events))
            records = [json.loads(line) for line in (path / 'transcript.jsonl').read_text().splitlines()]
            self.assertTrue(any(r.get('type') == 'coverage_gap' for r in records))
            self.assertTrue(any(r.get('type') == 'coverage_resumed' for r in records))
            self.assertEqual(report['audio']['transport'], 'zoom-realtime')
            self.assertFalse(report['remote_audibility_verified'])
            self.assertTrue(meeting.stopped)
