"""Bounded per-participant streaming STT; provider connections are supplied by a factory."""
import asyncio
import bisect
from contextlib import aclosing
from dataclasses import replace

import numpy as np

from .audio import AudioFrame
from .contracts import SpeechActivity
from .providers import ProviderError


class SoundOnset:
    """Notices a participant starting to make sound from the loudness of their own audio, within
    tens of milliseconds, long before a speech service reports speech. Only a hint: it may be a
    cough or a door, so it pauses Sparkie's audio until speech is confirmed and never stops it."""
    LEVEL = 600          # RMS of 16-bit samples, about -35 dBFS; Zoom's noise suppression keeps silence far below
    ONSET_MS = 60        # this much sound in a row starts a burst
    RELEASE_MS = 400     # this much quiet (or no audio at all) ends it

    def __init__(self):
        self.loud_ms, self.quiet_ms, self.sounding, self.last_end = 0.0, 0.0, False, None

    def feed(self, timestamp_ms, pcm):
        """True on the frame where a new burst of sound starts."""
        duration = len(pcm) / 64  # 32 kHz mono 16-bit
        gap = timestamp_ms - self.last_end if self.last_end is not None else 0
        if gap >= 5:
            # Zoom sent nothing for a while: that was quiet, and it breaks a run of loud frames.
            self.loud_ms = 0.0
            self.quiet_ms += gap
            if self.quiet_ms >= self.RELEASE_MS:
                self.sounding = False
        self.last_end = timestamp_ms + duration
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
        if float(np.sqrt(np.mean(samples * samples))) >= self.LEVEL:
            self.loud_ms += duration
            self.quiet_ms = 0.0
            if not self.sounding and self.loud_ms >= self.ONSET_MS:
                self.sounding = True
                return True
        else:
            self.loud_ms = 0.0
            self.quiet_ms += duration
            if self.quiet_ms >= self.RELEASE_MS:
                self.sounding = False
        return False


class ParticipantEars:
    def __init__(self, factory, *, speaker_name=lambda ident: ident, is_self=lambda ident: False,
                 idle_seconds=1.5, max_streams=32, queue_frames=500, on_event=None, speech_events=False,
                 continuous_silence=False, sound_onsets=False):
        if not 1 <= max_streams <= 64 or idle_seconds <= 0:
            raise ValueError('Invalid participant STT limits')
        self.factory, self.speaker_name, self.is_self = factory, speaker_name, is_self
        self.idle_seconds, self.max_streams, self.queue_frames = idle_seconds, max_streams, queue_frames
        self.on_event = on_event or (lambda *a, **kw: None)
        self.on_ready = None
        self.speech_events = speech_events
        self.continuous_silence = continuous_silence
        # Also report a 'candidate' as soon as someone starts making sound (see SoundOnset).
        self.sound_onsets = sound_onsets and speech_events

    async def transcribe(self, frames):
        output = asyncio.Queue(maxsize=256)
        active, runners = {}, set()
        onsets = {}
        serial = 0

        async def audio(state):
            cursor = 0
            lead = 0  # samples this stream has run ahead of the capture clock
            idle = 0
            try:
                while True:
                    try:
                        try:
                            frame = state['queue'].get_nowait()
                        except asyncio.QueueEmpty:
                            frame = await asyncio.wait_for(state['queue'].get(),
                                                           .1 if self.continuous_silence else self.idle_seconds)
                    except TimeoutError:
                        if not self.continuous_silence:
                            return
                        idle += .1
                        if idle >= self.idle_seconds:
                            return
                        # Zoom can omit silent callbacks. Feed quiet audio in real
                        # time so the provider can end the turn before idle cleanup.
                        yield AudioFrame(0, b'\0\0' * 3200)
                        cursor += 3200
                        continue
                    idle = 0
                    if frame is None:
                        return
                    target = (frame.timestamp_ms - state['origin']) * 32
                    # Preserve quiet gaps within a turn on the common capture clock.
                    gap = max(0, target - cursor)
                    if gap:
                        yield AudioFrame(0, b'\0\0' * gap)
                        cursor += gap
                    # Audio that arrives late (a transport that holds a burst back until it knows
                    # whose it is) lands after quiet that already covered its time, so from here
                    # the stream runs ahead of the capture clock. The audio is fed as it comes,
                    # which keeps the end of a turn prompt, and capture_time() takes the lead off
                    # what the provider reports. Under one chunk of quiet it is ordinary jitter.
                    if abs(cursor - target - lead) >= 3200:
                        lead = cursor - target
                        state['leads'].append((cursor // 32, lead // 32))
                    yield frame
                    cursor += len(frame.pcm) // 2
            finally:
                state['accepting'] = False

        def capture_time(state, position_ms):
            """A position in a speaker's stream, as the provider reports it, on the capture clock."""
            leads = state['leads']
            if not leads:
                return state['origin'] + position_ms
            after = bisect.bisect_right(leads, (position_ms, float('inf')))
            stamp = position_ms - (leads[after - 1][1] if after else 0)
            if after < len(leads):
                # Quiet fed just before a late burst overlaps that burst's own time.
                stamp = min(stamp, leads[after][0] - leads[after][1])
            return state['origin'] + stamp

        async def padded_audio(state):
            async with aclosing(audio(state)) as stream:
                async for frame in stream:
                    yield frame
            # Endpoint the last words even when Zoom stops issuing this user's callbacks.
            yield AudioFrame(0, b'\0\0' * 16000)

        async def recognize(ident, state):
            speaking = set()
            stream_id = f"{ident}:{state['serial']}"
            try:
                ears = self.factory()
                ears.speech_events = self.speech_events
                if hasattr(ears, 'on_event'):
                    original_emit = ears.on_event
                    ears.on_event = lambda kind, **fields: original_emit(
                        kind, speaker_id=ident, stream_id=stream_id, **fields)
                ears.on_ready = lambda: self.on_event('participant_stt_ready', speaker_id=ident)
                async with aclosing(ears.transcribe(padded_audio(state))) as stream:
                    async for event in stream:
                        if isinstance(event, SpeechActivity):
                            activity_id = f'{stream_id}:{event.stream_id}' if event.stream_id is not None else stream_id
                            if event.phase in ('candidate', 'started'):
                                speaking.add(activity_id)
                            else:
                                speaking.discard(activity_id)
                            await output.put(replace(event, speaker_id=ident, stream_id=activity_id,
                                                     timestamp_ms=capture_time(state, event.timestamp_ms)))
                            continue
                        await output.put(replace(event, speaker_id=ident,
                            speaker=self.speaker_name(ident),
                            timestamp_ms=capture_time(state, event.timestamp_ms),
                            event_id=f"{ident}:{state['serial']}:{event.event_id}"))
                for activity_id in sorted(speaking):
                    await output.put(SpeechActivity('stopped', round(state['last_ms']), ident, activity_id))
            except Exception as exc:
                await output.put(exc)
            finally:
                state['accepting'] = False
                if active.get(ident) is state:
                    del active[ident]
                self.on_event('participant_stt_closed', speaker_id=ident)

        async def route():
            nonlocal serial
            routed = 0
            try:
                if self.on_ready:
                    self.on_ready()  # Router ready; per-user provider readiness is a separate event.
                async for frame in frames:
                    ident = frame.speaker_id
                    if (not ident or frame.timestamp_ms is None or frame.timestamp_ms < 0
                            or frame.sample_rate != 32000 or not frame.pcm or len(frame.pcm) % 2):
                        raise ProviderError('Invalid participant PCM metadata')
                    if self.is_self(ident) or not any(frame.pcm):
                        continue
                    if self.sound_onsets and onsets.setdefault(ident, SoundOnset()).feed(frame.timestamp_ms, frame.pcm):
                        await output.put(SpeechActivity('candidate', frame.timestamp_ms, ident, f'{ident}:sound'))
                    state = active.get(ident)
                    if state and state['accepting'] and frame.timestamp_ms - state['last_ms'] > self.idle_seconds * 1000:
                        state['accepting'] = False
                        state['queue'].put_nowait(None)
                    if state is None or not state['accepting']:
                        if len(runners) >= self.max_streams:
                            raise ProviderError('Participant STT concurrency limit reached')
                        serial += 1
                        state = dict(queue=asyncio.Queue(maxsize=self.queue_frames), accepting=True,
                                     origin=frame.timestamp_ms, last_ms=frame.timestamp_ms, serial=serial, leads=[])
                        active[ident] = state
                        task = asyncio.create_task(recognize(ident, state))
                        runners.add(task)
                        task.add_done_callback(runners.discard)
                    state['last_ms'] = frame.timestamp_ms + len(frame.pcm) / 64
                    state['queue'].put_nowait(frame)
                    # Drain a bounded batch before yielding: yielding per frame lets
                    # the dual-input bridge refill faster than this router drains.
                    routed += 1
                    if routed % 32 == 0:
                        await asyncio.sleep(0)
                for state in list(active.values()):
                    if state['accepting']:
                        state['accepting'] = False
                        await state['queue'].put(None)
                await asyncio.gather(*list(runners))
                await output.put(None)
            except Exception as exc:
                await output.put(exc)

        pump = asyncio.create_task(route())
        try:
            while True:
                event = await output.get()
                if event is None:
                    return
                if isinstance(event, Exception):
                    raise event
                yield event
        finally:
            pump.cancel()
            tasks = list(runners)
            for task in tasks:
                task.cancel()
            await asyncio.gather(pump, *tasks, return_exceptions=True)
