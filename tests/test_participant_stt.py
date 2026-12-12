import asyncio
import selectors
import struct
import tempfile
import unittest
from pathlib import Path

from sparkie.audio import AudioFrame
from sparkie.contracts import TranscriptEvent
from sparkie.participant_stt import ParticipantEars
from sparkie.providers import ProviderError
from sparkie.zoom_audio import ZoomMacAudioMeeting


def frame(user, start, value=1):
    return AudioFrame(0, struct.pack('<h', value) * 320, speaker_id=user, timestamp_ms=start)


class ParticipantTests(unittest.IsolatedAsyncioTestCase):
    def factory(self, *, fail=False, wait=None):
        self.received, self.closed = [], []
        parent = self
        class Ears:
            async def transcribe(self, frames):
                packets = []
                parent.received.append(packets)
                try:
                    if wait:
                        await wait.wait()
                    if fail:
                        raise ProviderError('fixture failure')
                    self.on_ready()
                    async for packet in frames:
                        packets.append(packet.pcm)
                    yield TranscriptEvent('meeting', 'dg-1', 10, 'test words')
                finally:
                    parent.closed.append(True)
        return Ears

    async def test_simultaneous_users_same_name_remain_separate_and_share_clock(self):
        router = ParticipantEars(self.factory(), speaker_name=lambda _: 'Same name')
        async def frames():
            yield frame('zoom:10', 1000, 100)
            yield frame('zoom:20', 1000, 200)
            yield frame('zoom:10', 1100, 101)
            yield frame('zoom:20', 1100, 201)
        events = [e async for e in router.transcribe(frames())]
        self.assertEqual({e.speaker_id for e in events}, {'zoom:10', 'zoom:20'})
        self.assertEqual({e.speaker for e in events}, {'Same name'})
        self.assertEqual([e.timestamp_ms for e in events], [1010, 1010])
        self.assertEqual(len({e.event_id for e in events}), 2)
        self.assertEqual(len(self.closed), 2)
        for packets, values in zip(self.received, [(100, 101), (200, 201)]):
            self.assertEqual(packets[0], struct.pack('<h', values[0]) * 320)
            self.assertEqual(packets[1], b'\0\0' * (90 * 32))
            self.assertEqual(packets[2], struct.pack('<h', values[1]) * 320)

    async def test_long_pause_reopens_without_compressing_time_or_duplicate_ids(self):
        router = ParticipantEars(self.factory())
        async def frames():
            yield frame('zoom:10', 500)
            yield frame('zoom:10', 10500)
        events = [e async for e in router.transcribe(frames())]
        self.assertEqual(sorted(e.timestamp_ms for e in events), [510, 10510])
        self.assertEqual(len({e.event_id for e in events}), 2)
        self.assertEqual(len(self.received), 2)

    async def test_sound_onset_is_reported_at_once_and_once_per_burst(self):
        from sparkie.contracts import SpeechActivity
        router = ParticipantEars(self.factory(), speech_events=True, sound_onsets=True)
        async def frames():  # 10 ms frames
            yield frame('zoom:10', 1000, 30)    # quiet room tone
            for i in range(10):                  # speech, a short dip, more speech: one burst
                yield frame('zoom:10', 1010 + 10 * i, 3000 if i != 7 else 30)
            for i in range(6):                   # after a long gap: a new burst
                yield frame('zoom:10', 2000 + 10 * i, 3000)
        events = [e async for e in router.transcribe(frames())]
        onsets = [e for e in events if isinstance(e, SpeechActivity)]
        self.assertEqual([(e.phase, e.timestamp_ms, e.stream_id) for e in onsets],
                         [('candidate', 1060, 'zoom:10:sound'), ('candidate', 2050, 'zoom:10:sound')])

    async def test_clicks_with_missing_audio_between_them_are_not_an_onset(self):
        from sparkie.contracts import SpeechActivity
        router = ParticipantEars(self.factory(), speech_events=True, sound_onsets=True)
        async def frames():
            for start in (1000, 1230):  # two 30 ms clicks, nothing sent in between
                for i in range(3):
                    yield frame('zoom:10', start + 10 * i, 3000)
        events = [e async for e in router.transcribe(frames())]
        self.assertFalse([e for e in events if isinstance(e, SpeechActivity)])

    async def test_no_onsets_unless_asked(self):
        from sparkie.contracts import SpeechActivity
        router = ParticipantEars(self.factory(), speech_events=True)
        async def frames():
            for i in range(10):
                yield frame('zoom:10', 1000 + 20 * i, 3000)
        events = [e async for e in router.transcribe(frames())]
        self.assertFalse([e for e in events if isinstance(e, SpeechActivity)])

    async def test_silence_and_self_do_not_open_connections(self):
        router = ParticipantEars(self.factory(), is_self=lambda ident: ident == 'zoom:1')
        async def frames():
            yield frame('zoom:1', 0)
            for i in range(100):
                yield frame(f'zoom:{i + 2}', 0, 0)
        self.assertEqual([e async for e in router.transcribe(frames())], [])
        self.assertEqual(self.received, [])

    async def test_idle_user_flushes_before_meeting_ends(self):
        done = asyncio.Event()
        router = ParticipantEars(self.factory(), idle_seconds=.02)
        async def frames():
            yield frame('zoom:2', 100)
            await done.wait()
        stream = router.transcribe(frames())
        try:
            async with asyncio.timeout(2):
                event = await anext(stream)
            self.assertEqual(event.speaker_id, 'zoom:2')
            self.assertEqual(len(self.closed), 1)
        finally:
            done.set()
            await stream.aclose()

    async def test_provider_failure_and_cancellation_close_all_streams(self):
        router = ParticipantEars(self.factory(fail=True))
        async def frames():
            yield frame('zoom:2', 0)
            await asyncio.Event().wait()
        with self.assertRaisesRegex(ProviderError, 'fixture failure'):
            async for _ in router.transcribe(frames()): pass
        self.assertEqual(len(self.closed), 1)
        router = ParticipantEars(self.factory())
        async def consume():
            return [e async for e in router.transcribe(frames())]
        task = asyncio.create_task(consume())
        async with asyncio.timeout(2):
            while not self.received:
                await asyncio.sleep(.001)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(len(self.closed), 1)

    async def test_concurrency_and_backlog_fail_explicitly(self):
        async def users():
            yield frame('zoom:2', 0)
            yield frame('zoom:3', 0)
        router = ParticipantEars(self.factory(wait=asyncio.Event()), max_streams=1)
        with self.assertRaisesRegex(ProviderError, 'concurrency limit'):
            async for _ in router.transcribe(users()): pass
        async def burst():
            for i in range(3): yield frame('zoom:2', i * 10)
        router = ParticipantEars(self.factory(wait=asyncio.Event()), queue_frames=1)
        with self.assertRaises(asyncio.QueueFull):
            async for _ in router.transcribe(burst()): pass

    async def test_missing_identity_fails_instead_of_mixing(self):
        router = ParticipantEars(self.factory())
        async def frames(): yield AudioFrame(0, b'\0\0')
        with self.assertRaisesRegex(ProviderError, 'metadata'):
            async for _ in router.transcribe(frames()): pass


class LeapSelector(selectors.DefaultSelector):
    """Jumps the clock to the next timer instead of waiting for it."""
    clock = 0.0

    def select(self, timeout=None):
        if timeout:
            self.clock += timeout
        return super().select(0)


class LeapLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self.leap = LeapSelector()
        super().__init__(self.leap)

    def time(self):
        return self.leap.clock


def deliver(plan, *, idle=15, linger=0):
    """Runs one speaker's 20 ms frames through ParticipantEars with paced silence, on a clock that
    jumps between timers. `plan` is (arrival in seconds, capture stamp in ms) or the same with the
    frame's PCM; after the last frame the meeting stays open for `linger` seconds. Returns what the
    speech service was fed, as (clock, stamp or None for silence, samples, samples fed before it),
    and the time ParticipantEars gave each run of speech: the service reports where in its stream a
    run began, [(capture stamp of the run's first frame, time reported for it)]."""
    fed, said = [], []

    class Ears:
        async def transcribe(self, frames):
            self.on_ready()
            position, speech = 0, False
            async for packet in frames:
                fed.append((round(asyncio.get_running_loop().time(), 3), packet.timestamp_ms,
                            len(packet.pcm) // 2, position))
                if packet.timestamp_ms is not None and not speech:
                    yield TranscriptEvent('meeting', str(packet.timestamp_ms), position // 32, 'words')
                speech = packet.timestamp_ms is not None
                position += len(packet.pcm) // 2
            yield TranscriptEvent('meeting', 'done', 0, 'words')

    async def frames():
        loop = asyncio.get_running_loop()
        start = loop.time()
        for at, stamp, *pcm in plan:
            if start + at > loop.time():
                await asyncio.sleep(start + at - loop.time())
            yield AudioFrame(0, pcm[0] if pcm else struct.pack('<h', 3000) * 640, speaker_id='zoom:1', timestamp_ms=stamp)
        if linger:
            await asyncio.sleep(linger)

    async def main():
        router = ParticipantEars(Ears, speech_events=True, continuous_silence=True, idle_seconds=idle)
        async for event in router.transcribe(frames()):
            stamp = event.event_id.rsplit(':', 1)[-1]
            if stamp != 'done':
                said.append((int(stamp), event.timestamp_ms))

    with asyncio.Runner(loop_factory=LeapLoop) as runner:
        runner.run(main())
    return fed, said


def bursts(late_ms, count=5, length=480, every=2000):
    """Bursts of speech whose start reaches us `late_ms` after it was captured, all at once, as from
    a transport that holds a burst back before passing it on; the rest follows as it is captured."""
    plan = []
    for burst in range(count):
        begin = 1000 + burst * every
        for stamp in range(begin, begin + length, 20):
            plan.append((max(stamp + 20, begin + late_ms) / 1000, stamp))
    return plan


def ahead(fed, origin=1000):
    """For each burst's first frame, how far the stream had run ahead of the capture clock, in ms."""
    return [position / 32 - (stamp - origin) for _, stamp, _, position in fed
            if stamp is not None and (stamp - origin) % 2000 == 0]


def first_quiet(fed):
    """After each burst, how long the speech service waited for the first silence, in seconds."""
    return [round(fed[i + 1][0] - fed[i][0], 3) for i in range(len(fed) - 1)
            if fed[i][1] is not None and fed[i + 1][1] is None]


def paced_silence(fed):
    return [size for _, stamp, size, _ in fed if stamp is None]


class LateDeliveryTests(unittest.TestCase):
    """A transport that holds a burst back (a browser meeting waits to learn whose it is) delivers
    audio after quiet has already covered its time. The stream then runs ahead of the capture clock,
    a little more with every burst, and the times given to what was said must not go with it."""

    def test_what_is_said_in_late_bursts_keeps_its_capture_time(self):
        for late in (320, 1200):                      # the start held back; a whole burst at once
            fed, said = deliver(bursts(late))
            self.assertEqual([stamp for stamp, _ in said], [1000, 3000, 5000, 7000, 9000])
            self.assertGreater(max(ahead(fed)), 1000, late)   # the stream itself has run far ahead
            for stamp, reported in said:
                self.assertAlmostEqual(reported, stamp, delta=1, msg=late)
            self.assertEqual([b - a for (_, a), (_, b) in zip(said, said[1:])], [2000] * 4)

    def test_late_bursts_do_not_delay_the_quiet_that_ends_a_turn(self):
        # The speech service ends a turn on the quiet after it: that is fed as promptly after a late
        # burst as after a punctual one, never held back to make up for the lateness.
        for late in (20, 320, 1200):
            fed, _ = deliver(bursts(late))
            self.assertEqual(first_quiet(fed), [.1] * 4 + [0], late)
            self.assertEqual(set(paced_silence(fed)[:-1]) - {640}, {3200}, late)   # only whole chunks, or a real gap

    def test_frames_a_few_milliseconds_late_are_fed_and_timed_exactly_as_before(self):
        fed, said = deliver(bursts(20))
        self.assertEqual(ahead(fed), [0] * 5)
        # 1520 ms between bursts: fifteen chunks of paced silence, then the 20 ms left to the next frame.
        self.assertEqual(paced_silence(fed), ([3200] * 15 + [640]) * 4 + [16000])
        self.assertEqual(said, [(stamp, stamp) for stamp in (1000, 3000, 5000, 7000, 9000)])

    def test_a_lead_under_one_chunk_of_silence_is_left_alone(self):
        plan = bursts(20, count=2)
        plan = plan[:24] + [(at + .09, stamp) for at, stamp in plan[24:]]   # the second burst comes 90 ms later
        fed, said = deliver(plan, linger=1)
        self.assertEqual(ahead(fed), [0, 80])
        self.assertEqual(said, [(1000, 1000), (3000, 3080)])     # ordinary jitter: timed as it always was

    def test_a_late_burst_still_idles_out_and_gets_its_closing_silence(self):
        plan = bursts(20, count=1) + [(3.32 if stamp < 3320 else (stamp + 20) / 1000, stamp)
                                      for stamp in range(3000, 3480, 20)]
        fed, said = deliver(plan, idle=5, linger=10)
        last_frame = max(at for at, stamp, _, _ in fed if stamp is not None)
        self.assertEqual(ahead(fed), [0, 280])
        self.assertEqual(said, [(1000, 1000), (3000, 3000)])
        self.assertEqual(fed[-1][1:3], (None, 16000))            # end-of-turn padding
        self.assertAlmostEqual(fed[-1][0] - last_frame, 5, delta=.11)     # idle cleanup on time
        tail = [size for at, stamp, size, _ in fed[:-1] if stamp is None and at > last_frame]
        self.assertEqual(set(tail), {3200})                      # quiet all the way, nothing held back

    def test_a_browser_meeting_whose_bursts_are_held_for_a_name_stays_on_the_capture_clock(self):
        import random
        import numpy as np
        from sparkie.web_meeting.attribution import Attribution
        rng = random.Random(1)
        loud, quiet = (np.sin(np.arange(1280) / 8) * 6000).astype('<i2').tobytes(), bytes(2560)
        attribution, now, plan, talking, until, marked_at = Attribution(), 10.0, [], False, 10.0, 0
        for tick in range(4500):                                 # three minutes of Alice in short bursts
            if now >= until:                                     # her mark shows up to 0.6 s after her voice
                talking = not talking
                until = now + (rng.uniform(.4, 4) if talking else rng.choice((.8, 1.0, 1.5, 2.5)))
                marked_at = now + rng.uniform(0, .6)
            if tick % 4 == 0:
                attribution.hints([{'key': key, 'name': key, 'self': key == 'me',
                                    'speaking': key == 'alice' and talking and now >= marked_at}
                                   for key in ('me', 'alice', 'bob', 'carol')], now)
                plan += [(now, stamp, pcm) for _, stamp, pcm in attribution.expire(now)]
            plan += [(now, stamp, pcm) for _, stamp, pcm in attribution.feed('t1', loud if talking else quiet, now)]
            now += .04
        self.assertEqual(len(attribution.sent), 1)               # all of it went to Alice
        fed, said = deliver(plan)
        self.assertGreater(len(said), 30)
        # Within one chunk of quiet of when it was captured, however many bursts came before.
        self.assertLessEqual(max(abs(reported - stamp) for stamp, reported in said), 100)
        # And the quiet after each burst is never held back.
        self.assertLessEqual(max(first_quiet(fed)), .1)


class MacPacketTests(unittest.IsolatedAsyncioTestCase):
    async def test_buffered_dual_input_drains_without_starving_participant_stt(self):
        from test_zoom_audio import packet
        with tempfile.TemporaryDirectory() as root:
            meeting = ZoomMacAudioMeeting(Path(root), Path(root) / 'unused')
            meeting.mixed_audio = True
            received, mixed = [], []
            class Ears:
                async def transcribe(self, frames):
                    self.on_ready()
                    async for item in frames:
                        received.append(item.pcm)
                        if len(received) % 32 == 0:
                            await asyncio.sleep(0)
                    yield TranscriptEvent('meeting', 'done', 0, 'all audio consumed')
            router = ParticipantEars(Ears)
            async def transcribe():
                return [e async for e in router.transcribe(meeting.participant_audio_stream())]
            async def foreground():
                async for item in meeting.audio():
                    mixed.append(item.pcm)
            meeting.reader = asyncio.StreamReader()
            meeting.reader_task = asyncio.create_task(meeting.receive())
            stt = asyncio.create_task(transcribe())
            fg = asyncio.create_task(foreground())
            count = 6000
            pcm = struct.pack('<h', 100) * 320
            meeting.reader.feed_data(b''.join(
                packet(b'A', pcm) + packet(b'U', struct.pack('!IQ', 10, i * 10) + pcm)
                for i in range(count)))
            try:
                async with asyncio.timeout(30):
                    while meeting.frames_received < count * 2 or len(mixed) < count:
                        if meeting.failure:
                            raise meeting.failure
                        if stt.done():
                            stt.result()
                        await asyncio.sleep(.001)
                meeting.input_finished = True
                meeting.participant_input_done.set()
                events = await asyncio.wait_for(stt, 5)
                self.assertEqual(received, [pcm] * count + [b'\0\0' * 16000])
                self.assertEqual(mixed, [pcm] * count)
                self.assertEqual([e.speaker_id for e in events], ['zoom:10'])
                self.assertIsNone(meeting.participant_failure)
                self.assertLess(meeting.participant_max_queued, 500)
            finally:
                stt.cancel()
                fg.cancel()
                await asyncio.gather(stt, fg, return_exceptions=True)
                await meeting.leave()

    async def test_realtime_splits_user_stt_from_mixed_foreground_and_preserves_capture_gating(self):
        from sparkie.realtime_zoom_audio import RealtimeZoomAudio
        from test_zoom_audio import packet
        with tempfile.TemporaryDirectory() as root:
            meeting = ZoomMacAudioMeeting(Path(root), Path(root) / 'unused')
            audio = RealtimeZoomAudio(meeting, on_event=lambda *args, **kwargs: None)
            self.assertTrue(meeting.participant_audio)
            self.assertTrue(meeting.mixed_audio)
            self.assertEqual(meeting.diagnostics()['input_mode'], 'mixed_and_per_participant')
            meeting.reader = asyncio.StreamReader()
            meeting.reader_task = asyncio.create_task(meeting.receive())
            pcm = b'\x01\0' * 320
            try:
                meeting.reader.feed_data(packet(b'A', pcm))
                frame = await asyncio.wait_for(meeting.queue.get(), 2)
                self.assertEqual(frame.pcm, pcm)
                self.assertFalse(frame.gated)
                self.assertIsNone(frame.speaker_id)
                audio.append_output('reply', b'\x01\0' * 2400)
                meeting.reader.feed_data(packet(b'A', pcm))
                frame = await asyncio.wait_for(meeting.queue.get(), 2)
                self.assertTrue(frame.gated)
                self.assertEqual(frame.pcm, bytes(len(pcm)))
                meeting.reader.feed_data(packet(b'U', struct.pack('!IQ', 10, 1200) + pcm))
                user_frame = await asyncio.wait_for(meeting.participant_queue.get(), 2)
                self.assertEqual(user_frame.pcm, pcm)
                self.assertEqual(user_frame.speaker_id, 'zoom:10')
                self.assertEqual(meeting.queue.qsize(), 0)
            finally:
                await meeting.leave()

    async def test_participant_overflow_does_not_stop_mixed_input(self):
        from sparkie.realtime_zoom_audio import RealtimeZoomAudio
        from test_zoom_audio import packet
        with tempfile.TemporaryDirectory() as root:
            meeting = ZoomMacAudioMeeting(Path(root), Path(root) / 'unused')
            RealtimeZoomAudio(meeting, on_event=lambda *a, **kw: None)
            meeting.participant_queue = asyncio.Queue(maxsize=1)
            meeting.reader = asyncio.StreamReader()
            meeting.reader_task = asyncio.create_task(meeting.receive())
            pcm = b'\x01\0' * 320
            meeting.reader.feed_data(packet(b'U', struct.pack('!IQ', 10, 0) + pcm) * 2 + packet(b'A', pcm))
            try:
                mixed = await asyncio.wait_for(meeting.queue.get(), 2)
                self.assertEqual(mixed.pcm, pcm)
                self.assertIsNone(meeting.failure)
                self.assertFalse(meeting.participant_accepting)
                with self.assertRaisesRegex(ProviderError, 'queue full'):
                    await anext(meeting.participant_audio_stream())
            finally:
                await meeting.leave()

    async def test_old_native_binary_cannot_silently_start_without_dual_streams(self):
        from unittest.mock import AsyncMock, Mock, patch
        from test_zoom_audio import packet
        with tempfile.TemporaryDirectory() as root:
            meeting = ZoomMacAudioMeeting(Path(root), Path(root) / 'unused')
            meeting.port, meeting._token = 123, 'fixture'
            for handshake, valid in [(b'cancel-v1', False), (b'cancel-v1,dual-input-v1', True), (meeting.handshake, True)]:
                reader = asyncio.StreamReader()
                reader.feed_data(packet(b'H', handshake))
                writer = Mock(drain=AsyncMock())
                meeting.failure = None
                with patch('asyncio.open_connection', new=AsyncMock(return_value=(reader, writer))):
                    if valid:
                        await meeting.connect()
                        self.assertEqual(meeting.camera_supported, handshake == meeting.handshake)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'rebuild'):
                            await meeting.connect()
                meeting.writer = None

    async def test_input_end_drains_user_frames_and_ignores_packets_during_final_flush(self):
        with tempfile.TemporaryDirectory() as root:
            meeting = ZoomMacAudioMeeting(Path(root), Path(root) / 'unused')
            meeting.mixed_audio = True
            meeting.enqueue_frame(frame('zoom:10', 0))
            meeting.input_finished = True
            meeting.participant_input_done.set()
            for i in range(1100):
                meeting.enqueue_frame(AudioFrame(i, b'\0\0'))
                meeting.enqueue_frame(frame('zoom:20', 10))
            records = [f async for f in meeting.participant_audio_stream()]
            self.assertEqual([f.speaker_id for f in records], ['zoom:10'])
            self.assertTrue(meeting.queue.empty())
            self.assertIsNone(meeting.participant_failure)

    async def test_wire_demultiplexing_metadata_heartbeat_and_old_binary_rejection(self):
        import json
        from test_zoom_audio import packet
        with tempfile.TemporaryDirectory() as root:
            meeting = ZoomMacAudioMeeting(Path(root), Path(root) / 'unused')
            meeting.reader = asyncio.StreamReader()
            users = [{'user_id': 10, 'name': 'Søren', 'is_self': False},
                     {'user_id': 99, 'name': 'Sparkie', 'is_self': True}]
            meeting.reader.feed_data(packet(b'J', json.dumps(users).encode()) + packet(b'R') +
                packet(b'U', struct.pack('!IQ', 10, 1200) + b'\x01\0' * 320))
            meeting.reader_task = asyncio.create_task(meeting.receive())
            try:
                received = await asyncio.wait_for(meeting.queue.get(), 2)
                self.assertEqual((received.speaker_id, received.timestamp_ms), ('zoom:10', 1200))
                self.assertEqual(meeting.speaker_name('zoom:10'), 'Søren')
                self.assertTrue(meeting.is_self('zoom:99'))
                self.assertTrue(meeting.audio_ready.is_set())
                self.assertEqual(meeting.queue.qsize(), 0)
                for payload in [b'', struct.pack('!IQ', 0, 0) + b'xx', b'x' * 13]:
                    with self.assertRaises(RuntimeError): meeting.decode_audio(b'U', payload)
                with self.assertRaisesRegex(RuntimeError, 'rebuild'):
                    meeting.decode_audio(b'A', b'\0\0')
                self.assertEqual(meeting.diagnostics()['echo_mode'], 'exclude_sdk_self_track')
            finally:
                await meeting.leave()
