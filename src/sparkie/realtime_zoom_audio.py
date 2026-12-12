"""Adapt Zoom's paced PCM32k bridge to the existing Realtime PCM24k transport.

A response streams as bounded 100ms packets; it never waits for the whole answer.
Playback accounting is conservative SDK submission progress, not remote DAC time.
"""
import asyncio
from collections import deque
from dataclasses import dataclass, field
import threading
import time

import numpy as np
import soxr

from .audio import AudioFrame
from .providers import ProviderError, PlaybackLimitError, failure_details
from .zoom_errors import ZoomMicrophoneMuted


class PCMResampler:
    def __init__(self, source, target):
        self.stream = soxr.ResampleStream(source, target, 1, dtype='int16', quality='HQ')

    def feed(self, pcm, *, final=False):
        if len(pcm) % 2:
            raise ProviderError('Invalid PCM16 length')
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.int16, copy=False)
        return self.stream.resample_chunk(samples, last=final).astype('<i2', copy=False).tobytes()


@dataclass
class ZoomPlayback:
    item_id: str
    generated: int = 0  # Original 24kHz bytes.
    submitted: int = 0  # Acknowledged 32kHz bytes, excluding final zero padding.
    finished: bool = False
    drained: bool = False
    unmute_asked: bool = False  # Browser meetings: this reply asked for the microphone once.
    cancelled: threading.Event = field(default_factory=threading.Event)
    pending: bytearray = field(default_factory=bytearray)
    resampler: PCMResampler = field(default_factory=lambda: PCMResampler(24000, 32000))

    def played_ms(self, now=None):
        if self.drained:
            return self.generated // 48
        return min(self.generated // 48, self.submitted // 64)


class RealtimeZoomAudio:
    UNMUTE_WAIT_SECONDS = 10  # browser meetings: how long a new reply waits for its microphone
    PACKET_BYTES = 6400  # 100ms; native SDK paces its five 20ms frames.
    MAX_BUFFER_SECONDS = 120
    MAX_BUFFER_BYTES = 64000 * MAX_BUFFER_SECONDS  # Bounded backlog, not total reply duration.

    def __init__(self, meeting, *, on_event):
        self.meeting, self.on_event = meeting, on_event
        self.transport = getattr(meeting, 'speaker_prefix', 'zoom')
        # Foreground consumes only the continuous mix; STT has an independent per-user queue.
        self.participant_transcription = hasattr(meeting, 'participant_audio_stream')
        if self.participant_transcription:
            meeting.participant_audio = True
            meeting.mixed_audio = True
        self.outputs, self.output = {}, None
        self.waiting = deque()
        self.changed = asyncio.Event()
        self.worker = self.play_task = None
        self.failure = None
        self.stopped = False
        self.interrupting = False
        self.paused_for_candidate = False
        self._stop_lock = asyncio.Lock()
        self.captured_samples = 0
        self.audio_origin = None
        self.timing_reliable = False
        # Match the native bridge's existing echo gate; no full-duplex AEC claim.
        self.echo_mode = 'speaker'
        self.coverage_reason = 'zoom_echo_gate'
        self._gate_until = 0
        self.input_resampler = PCMResampler(32000, 24000)
        self.buffered = 0
        self.meeting.on_event = on_event
        self.meeting.input_gate = self.input_gated
        self.meeting.playback_event_interval = 5.0
        self.input_samples = 0
        self.gate_spans = deque()
        self.gated_samples = 0
        self.output_allowed = lambda item_id: True
        self.output_drained = lambda: None
        # Browser meetings: called when someone mutes Sparkie. The session replaces it with its own
        # interruption, so its record of what was said ends where the audio did.
        self.muted_reply = self.stop_speaking
        self._mute_stop = None  # the stop that the current mute set off

    @property
    def duration_expired(self):
        return getattr(self.meeting, 'duration_expired', False)

    def input_gated(self):
        # Cover generation gaps and stalled SDK calls, not just estimated packet duration.
        return (self.interrupting or self.play_task is not None or
                any(not o.cancelled.is_set() and not o.drained for o in self.outputs.values()) or
                time.monotonic() < self._gate_until)

    def input_frame(self, sequence, pcm):
        start = self.captured_samples
        end = start + len(pcm) // 2
        gated = False
        while self.gate_spans and self.gate_spans[0][1] <= start:
            self.gate_spans.popleft()
        for left, right in self.gate_spans:
            if left >= end:
                break
            if right > start:
                gated = True
                break
        self.captured_samples = end
        if gated:
            self.gated_samples += len(pcm) // 2
        # Conservatively silence an entire chunk overlapping a captured gate interval.
        return AudioFrame(sequence, bytes(len(pcm)) if gated else pcm, 24000, gated=gated)

    async def join(self):
        await self.meeting.join()
        if getattr(self.meeting, 'mute_cuts_reply', False):
            self.meeting.on_muted = self._muted
        self.worker = asyncio.create_task(self.pump())
        self.on_event('audio_open', transport=self.transport, sample_rate=24000,
                      zoom_sample_rate=32000, echo_mode='silence_during_playback_plus_350ms')

    async def audio(self):
        try:
            async for frame in self._mixed_audio():
                yield frame
        finally:
            if self.participant_transcription:
                self.meeting.input_finished = True
                self.meeting.participant_input_done.set()

    def participant_audio(self):
        return self.meeting.participant_audio_stream()

    def disable_participant_transcription(self):
        self.meeting.disable_participant_transcription()

    async def _mixed_audio(self):
        sequence = 0
        async for frame in self.meeting.audio():
            if self.failure:
                raise self.failure
            if frame.speaker_id is not None:
                raise ProviderError('Per-user PCM must not enter the Realtime mixed stream')
            if frame.sample_rate != 32000:
                raise ProviderError('Zoom bridge requires PCM16 mono 32000Hz')
            gated = frame.gated if frame.gated is not None else self.input_gated()
            start = self.input_samples * 3 // 4
            self.input_samples += len(frame.pcm) // 2
            if gated:
                end = (self.input_samples * 3 + 3) // 4
                if self.gate_spans and self.gate_spans[-1][1] >= start:
                    self.gate_spans[-1] = (self.gate_spans[-1][0], end)
                else:
                    self.gate_spans.append((start, end))
            pcm = self.input_resampler.feed(bytes(len(frame.pcm)) if gated else frame.pcm)
            if pcm:
                yield self.input_frame(sequence, pcm)
                sequence += 1
        if self.failure:
            raise self.failure
        if not self.stopped:
            pcm = self.input_resampler.feed(b'', final=True)
            if pcm:
                yield self.input_frame(sequence, pcm)

    def append_output(self, item_id, pcm):
        if not self.output_allowed(item_id):
            return
        if self.stopped:
            return
        if self.failure:
            raise self.failure
        if not pcm or len(pcm) % 2:
            raise ProviderError('Invalid Realtime PCM')
        output = self.outputs.get(item_id)
        if output is None:
            output = ZoomPlayback(item_id)
            self.outputs[item_id] = output
            self.waiting.append(output)
        if output.cancelled.is_set():
            return
        if output.finished:
            raise ProviderError('Audio arrived after output completion')
        output.generated += len(pcm)
        self.enqueue(output, output.resampler.feed(pcm))

    def enqueue(self, output, pcm):
        if self.buffered + len(pcm) > self.MAX_BUFFER_BYTES:
            raise PlaybackLimitError('Zoom Realtime playback queue full')
        output.pending.extend(pcm)
        self.buffered += len(pcm)
        self.changed.set()

    def finish_output(self, item_id):
        output = self.outputs.get(item_id)
        if output and not output.finished and not output.cancelled.is_set():
            self.enqueue(output, output.resampler.feed(b'', final=True))
            output.finished = True
            self.changed.set()

    def pause_speaking(self):
        # Hold unsent PCM at the next 100ms packet boundary. An SDK packet already
        # in flight must finish so resuming cannot repeat or skip unknown samples.
        self.paused_for_candidate = True
        self.changed.set()

    def resume_speaking(self):
        self.paused_for_candidate = False
        self.changed.set()

    async def pump(self):
        try:
            while not self.stopped:
                self.changed.clear()
                if self.interrupting or self.paused_for_candidate:
                    await self.changed.wait()
                    continue
                if self.output is None or self.output.cancelled.is_set() or self.output.drained:
                    self.output = self.waiting.popleft() if self.waiting else None
                output = self.output
                if output is None:
                    await self.changed.wait()
                    continue
                if output.cancelled.is_set():
                    continue
                if len(output.pending) < self.PACKET_BYTES and not output.finished:
                    await self.changed.wait()
                    continue
                if not output.pending:
                    output.drained = True
                    # Reclaim resampling state; keep tiny progress records for truncation.
                    output.resampler = None
                    self.output_drained()
                    continue
                pcm = bytes(output.pending[:self.PACKET_BYTES])
                # Retain the packet until the SDK acknowledges it. On mute the
                # bridge cancels the old send before we retry this same packet.
                # Native bridge pads its final 20ms frame. Only original samples count.
                self._gate_until = time.monotonic() + len(pcm) / 64000 + .35
                cuts = getattr(self.meeting, 'mute_cuts_reply', False)  # browser meetings only
                unmuted = cuts and self.meeting.mic_ready.is_set()
                self.play_task = asyncio.create_task(self.meeting.play_audio(pcm, 32000))
                muted = False
                try:
                    await self.play_task
                except asyncio.CancelledError:
                    if not output.cancelled.is_set() or self.stopped:
                        raise
                except ZoomMicrophoneMuted:
                    if self.stopped or self.meeting.stopped.is_set() or self.meeting.failure:
                        raise
                    # Only a typed microphone signal is recoverable here. Timeouts
                    # and transport errors must not become successful playback.
                    muted = True
                finally:
                    self.play_task = None
                    self._gate_until = time.monotonic() + .35
                if muted and cuts:
                    if output.cancelled.is_set():
                        continue
                    if unmuted or output.submitted or output.unmute_asked:
                        # A browser participant unmutes itself, so a mute would only pause this reply
                        # until Sparkie next asked for the microphone. Being muted while speaking (or
                        # again, right after asking) ends the reply for good, like a barge-in.
                        self.on_event('zoom_playback_muted', item_id=output.item_id, action='reply_cut',
                                      note='Muted while speaking; the rest of this reply is never played.')
                        await self._cut_for_mute(output)
                        continue
                    # Muted earlier, and this reply is new: ask the helper for the microphone, once.
                    output.unmute_asked = True
                    self._mute_stop = None
                    self.on_event('zoom_playback_muted', item_id=output.item_id, action='unmute_requested',
                                  note='New reply while muted; nothing of it was sent yet.')
                    await self.meeting.request_unmute()
                    if not await self._wait_unmuted(output, self.UNMUTE_WAIT_SECONDS):
                        return
                    if not self.meeting.mic_ready.is_set() and not output.cancelled.is_set():
                        # The microphone did not come back (the host holds it, or the page would
                        # not take the press). The reply is dropped like one cut by a mute, so the
                        # session does not sit on it; the next thing Sparkie is asked tries again.
                        self.on_event('zoom_playback_muted', item_id=output.item_id, action='reply_dropped',
                                      note='The microphone did not come back; this reply is never played.')
                        await self._cut_for_mute(output)
                    continue
                if muted:
                    self.on_event('zoom_playback_muted', item_id=output.item_id,
                                  note='Retry unacknowledged packet after unmute; up to 100ms may repeat.')
                    if not await self._wait_unmuted(output):
                        return
                    continue
                if not output.cancelled.is_set():
                    del output.pending[:len(pcm)]
                    self.buffered -= len(pcm)
                    first = output.submitted == 0
                    output.submitted += len(pcm)
                    if first:
                        self.on_event('zoom_realtime_audio_submitted', item_id=output.item_id,
                                      note='SDK submission progress only; remote audibility is not measured')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failure = exc
            self.meeting.request_stop()
            self.on_event('audio_failed', **failure_details(exc))

    def _muted(self):
        """Browser meetings: someone muted Sparkie (the helper's N). Speaking or not, that is a stop:
        what it was saying ends there, and nothing it was not asked for (a finished task, a planned
        remark) is said until someone speaks to it again. Without this a mute that found Sparkie
        silent would only last until it next had something to announce."""
        self._mute_stop = asyncio.create_task(self.muted_reply())
        self._mute_stop.add_done_callback(self._mute_stopped)

    def _mute_stopped(self, task):
        if not task.cancelled() and task.exception() is not None and not self.stopped:
            self.on_event('zoom_mute_stop_failed', **failure_details(task.exception()))

    async def _cut_for_mute(self, output):
        """End this reply for good. One stop per mute: the one the N packet set off, if it did."""
        stop = self._mute_stop
        if stop is None:
            await self.muted_reply()
        else:
            await asyncio.shield(stop)
        if not output.cancelled.is_set():
            await self.stop_speaking()

    async def _wait_unmuted(self, output, give_up=None):
        """True once the microphone is back, the reply was cancelled, or `give_up` seconds passed."""
        deadline = None if give_up is None else time.monotonic() + give_up
        while not self.meeting.mic_ready.is_set():
            if self.stopped or self.meeting.stopped.is_set() or self.meeting.failure:
                return False
            if output.cancelled.is_set() or (deadline is not None and time.monotonic() >= deadline):
                return True
            try:
                await asyncio.wait_for(self.meeting.mic_ready.wait(), .2)
            except TimeoutError:
                pass
        return True

    async def stop_speaking(self):
        async with self._stop_lock:
            await self._stop_speaking()

    async def _stop_speaking(self):
        self.paused_for_candidate = False
        active = self.play_task is not None or any(
            not o.cancelled.is_set() and not o.drained for o in self.outputs.values())
        if not active:
            return  # Preserve a real existing tail, but never create one for idle speech.
        self.interrupting = True
        for output in self.outputs.values():
            if not output.drained:
                output.cancelled.set()
                output.pending.clear()
                output.resampler = None
        self.buffered = 0
        self.waiting.clear()
        task = self.play_task
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            await self.meeting.stop_speaking()
        except BaseException as exc:
            self.failure = exc if isinstance(exc, Exception) else ProviderError('zoom_cancel_aborted')
            self.meeting.request_stop()
            raise
        finally:
            self.interrupting = False
            self._gate_until = time.monotonic() + .35
            self.changed.set()

    def request_stop(self):
        self.stopped = True
        self.meeting.request_stop()
        self.changed.set()

    async def leave(self):
        self.request_stop()
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        if self._mute_stop is not None and not self._mute_stop.done():
            self._mute_stop.cancel()
            await asyncio.gather(self._mute_stop, return_exceptions=True)
        try:
            await self.stop_speaking()
        finally:
            await self.meeting.leave()

    def diagnostics(self):
        return {**self.meeting.diagnostics(), 'transport': self.transport + '-realtime',
                'participant_transcription': self.participant_transcription,
                'foreground_echo_mode': 'silence_during_playback_plus_350ms',
                'transcription_echo_mode': 'exclude_sdk_self_track' if self.participant_transcription else 'foreground_gate',
                'playback_buffer_limit_bytes': self.MAX_BUFFER_BYTES,
                'response_limit_seconds': None,
                'paused_for_candidate': self.paused_for_candidate,
                'gated_samples': self.gated_samples,
                'gate_basis': 'bridge_receive_before_queue; native packet gate also active',
                'realtime_sample_rate': 24000, 'playback_packet_ms': 100,
                'progress_basis': 'completed SDK packets; conservative on interruption',
                'remote_audibility_verified': False, 'timing_reliable': False}
