"""Streaming speech-to-text on an OpenAI Realtime transcription session, in place of Deepgram.

Same interface as DeepgramEars: transcribe(frames) yields a TranscriptEvent per finished
utterance and, with speech_events, SpeechActivity marks around it. The server's own voice
activity detection ends each utterance (server_vad), so no client-side endpointing is needed.

Measured on 2026-12-02 with a 5-second spoken sentence: gpt-4o-mini-transcribe returned the
final text about 1.0 s after the speech ended (0.5 s of that is the silence the VAD waits for).
The owner chose this model over gpt-4o-transcribe (1.6 s) and gpt-live-transcribe (0.5 s but no
built-in end-of-speech detection).

Audio must be PCM16 mono at 24 kHz on the wire; other rates are resampled here. Timestamps are
milliseconds of audio sent on this connection, the same timeline DeepgramEars reports.
"""
import asyncio
import base64
import json

import numpy as np
from websockets.asyncio.client import connect

from .contracts import SpeechActivity, TranscriptEvent
from .providers import ProviderError

URL = 'wss://api.openai.com/v1/realtime?intent=transcription'
WIRE_RATE = 24000
PROMPT = 'A work meeting. Participants may address the AI teammate by its name, Sparkie.'
FINISH_TIMEOUT = 10.0


def roster_hint(names, limit=30):
    """' Participants: Ann, Bob.' for the transcription prompt; display names are bounded and cleaned."""
    clean = []
    for name in names or ():
        name = ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in str(name)).split())[:40]
        if name and name not in clean:
            clean.append(name)
    return f" Participants: {', '.join(clean[:limit])}." if clean else ''


def _letters(text):
    return ''.join(ch for ch in text.lower() if ch.isalnum())


def prompt_echo(text, prompt):
    """True when the model returned its own prompt instead of speech (it does on near-silent audio).

    The prompt names Sparkie, so an echo would otherwise read as someone calling it.
    Short real lines such as "Sparkie." are also inside the prompt, hence the length floor.
    """
    said = _letters(text)
    return bool(said) and (_letters('Participants may address the AI teammate') in said
                           or (len(said) >= 20 and said in _letters(prompt)))


def openai_stt_connect(key):
    return connect(URL, additional_headers={'Authorization': f'Bearer {key}'},
                   open_timeout=15, close_timeout=3, max_size=2**22)


class Resampler:
    """Streaming PCM16 mono resampler to the wire rate (soxr keeps state across chunks)."""

    def __init__(self, rate):
        self.rate = rate
        self.stream = None
        if rate != WIRE_RATE:
            import soxr
            self.stream = soxr.ResampleStream(rate, WIRE_RATE, 1, dtype='int16')

    def __call__(self, pcm, last=False):
        if self.stream is None:
            return pcm
        samples = np.frombuffer(pcm, dtype='<i2')
        return np.ascontiguousarray(self.stream.resample_chunk(samples, last=last), dtype='<i2').tobytes()


class OpenAIEars:
    def __init__(self, key, meeting_id, rate=24000, model='gpt-4o-mini-transcribe', language='en-US',
                 connector=openai_stt_connect, on_ready=None, on_partial=None, speech_events=False,
                 silence_ms=500, on_event=None, names=None):
        self.key, self.meeting_id, self.rate = key, meeting_id, rate
        # Who is in the meeting (Zoom display names), so names are spelled right: Mei, not May.
        self.names = names or (lambda: [])
        self.model, self.language, self.connector = model, language, connector
        self.on_ready, self.on_partial = on_ready, on_partial
        self.speech_events = speech_events
        self.silence_ms = silence_ms
        self.on_event = on_event or (lambda *a, **k: None)

    def session_update(self):
        self.prompt = PROMPT + roster_hint(self.names())
        transcription = {'model': self.model, 'prompt': self.prompt}
        language = (self.language or '').split('-')[0].lower()
        if language:
            transcription['language'] = language
        return {'type': 'session.update', 'session': {'type': 'transcription', 'audio': {'input': {
            'format': {'type': 'audio/pcm', 'rate': WIRE_RATE},
            'transcription': transcription,
            'turn_detection': {'type': 'server_vad', 'silence_duration_ms': self.silence_ms,
                               'prefix_padding_ms': 300, 'threshold': 0.5}}}}}

    async def transcribe(self, frames):
        queue = asyncio.Queue()
        resample = Resampler(self.rate)

        async with self.connector(self.key) as ws:
            created = json.loads(await ws.recv())
            if created.get('type') == 'error':
                raise ProviderError('openai_stt_error', provider_code=(created.get('error') or {}).get('code'))
            await ws.send(json.dumps(self.session_update()))
            if self.on_ready:
                self.on_ready()
            # Items the VAD opened but whose transcript has not arrived yet.
            open_items, ends, partials = set(), {}, {}
            sequence = 0
            sent_all = asyncio.Event()
            changed = asyncio.Event()  # set after every server event

            async def send():
                async for frame in frames:
                    if frame.sample_rate != self.rate or not frame.pcm or len(frame.pcm) % 2:
                        raise ProviderError('Audio must be nonempty PCM16 mono at the configured sample rate')
                    pcm = resample(frame.pcm)
                    if pcm:
                        await ws.send(json.dumps({'type': 'input_audio_buffer.append',
                                                  'audio': base64.b64encode(pcm).decode('ascii')}))
                tail = resample(b'', last=True)
                if tail:
                    await ws.send(json.dumps({'type': 'input_audio_buffer.append',
                                              'audio': base64.b64encode(tail).decode('ascii')}))
                # Enough silence for the VAD to end an utterance still in progress.
                silence = b'\0\0' * (WIRE_RATE * (self.silence_ms + 300) // 1000)
                await ws.send(json.dumps({'type': 'input_audio_buffer.append',
                                          'audio': base64.b64encode(silence).decode('ascii')}))
                sent_all.set()

            async def receive():
                nonlocal sequence
                async for raw in ws:
                    event = json.loads(raw)
                    kind = event.get('type')
                    item = event.get('item_id')
                    if kind == 'error':
                        raise ProviderError('openai_stt_error', provider_code=(event.get('error') or {}).get('code'))
                    if kind == 'input_audio_buffer.speech_started':
                        open_items.add(item)
                        if self.speech_events:
                            # This model sends text only after the utterance ends, so the server VAD's
                            # speech start stands in for Deepgram's text-confirmed start: a sustained
                            # sound from a participant (Sparkie's own audio is never on these streams).
                            # Each utterance is its own stream, so a late end of one never ends the next.
                            start = int(event.get('audio_start_ms') or 0)
                            await queue.put(SpeechActivity('candidate', start, stream_id=item))
                            await queue.put(SpeechActivity('started', start, stream_id=item))
                    elif kind == 'input_audio_buffer.speech_stopped':
                        ends[item] = int(event.get('audio_end_ms') or 0)
                    elif kind == 'conversation.item.input_audio_transcription.delta':
                        partials[item] = partials.get(item, '') + (event.get('delta') or '')
                        if self.on_partial:
                            self.on_partial(partials[item].strip())
                    elif kind in ('conversation.item.input_audio_transcription.completed',
                                  'conversation.item.input_audio_transcription.failed'):
                        open_items.discard(item)
                        partials.pop(item, None)
                        end = ends.pop(item, 0)
                        text = (event.get('transcript') or '').strip() if kind.endswith('completed') else ''
                        if kind.endswith('failed'):
                            self.on_event('stt_item_failed', provider='openai',
                                          code=(event.get('error') or {}).get('code'))
                        if text and prompt_echo(text, getattr(self, 'prompt', PROMPT)):
                            self.on_event('stt_prompt_echo_dropped', provider='openai')
                            text = ''
                        if text:
                            sequence += 1
                            await queue.put(TranscriptEvent(self.meeting_id, f'oa-{sequence}', end, text))
                        if self.speech_events:
                            await queue.put(SpeechActivity('stopped', end, stream_id=item))
                    changed.set()

            async def supervise():
                tx = asyncio.create_task(send())
                rx = asyncio.create_task(receive())
                try:
                    done, _ = await asyncio.wait({tx, rx}, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    if rx in done and not tx.done():
                        raise ProviderError('openai_stt_closed')
                    # All audio is out. Give the VAD time to report a start still on its way, then
                    # wait until every utterance it opened has its transcript.
                    grace = asyncio.create_task(asyncio.sleep(self.silence_ms / 1000 + 0.5))
                    await asyncio.wait({grace, rx}, return_when=asyncio.FIRST_COMPLETED)
                    grace.cancel()
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + FINISH_TIMEOUT
                    while open_items and not rx.done():
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            raise ProviderError('openai_stt_final_timeout')
                        changed.clear()
                        waiter = asyncio.create_task(changed.wait())
                        await asyncio.wait({waiter, rx}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                        waiter.cancel()
                    if rx.done():
                        rx.result()
                        if open_items:
                            raise ProviderError('openai_stt_closed')
                    await queue.put(None)
                except Exception as exc:
                    await queue.put(exc)
                finally:
                    for task in (tx, rx):
                        task.cancel()
                    await asyncio.gather(tx, rx, return_exceptions=True)

            runner = asyncio.create_task(supervise())
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        return
                    if isinstance(item, Exception):
                        raise item
                    yield item
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
