import asyncio
import base64
import json
import unittest

from sparkie.audio import AudioFrame
from sparkie.contracts import SpeechActivity, TranscriptEvent
from sparkie.openai_stt import OpenAIEars, WIRE_RATE
from sparkie.providers import ProviderError, failure_details


class FakeSocket:
    """Plays scripted server events once the client has sent all its audio."""

    def __init__(self, events, created=None, after_audio=True):
        self.events, self.sent = list(events), []
        self.created = created or {'type': 'session.created'}
        self.after_audio = after_audio
        self.audio_done = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        return json.dumps(self.created)

    async def send(self, message):
        self.sent.append(json.loads(message))

    def __aiter__(self):
        return self._events()

    async def _events(self):
        if self.after_audio:
            while self.audio_bytes() < 9600:  # the test's speech has been sent
                await asyncio.sleep(0.01)
        for event in self.events:
            yield json.dumps(event)
        await asyncio.Event().wait()  # the server keeps the socket open

    def audio_bytes(self):
        return sum(len(base64.b64decode(m['audio'])) for m in self.sent if m['type'] == 'input_audio_buffer.append')


async def frames(rate, seconds=0.2):
    samples = int(rate * seconds)
    for n in range(10):
        yield AudioFrame(n, b'\x01\x00' * (samples // 10), sample_rate=rate)


UTTERANCE = [
    {'type': 'input_audio_buffer.speech_started', 'item_id': 'a', 'audio_start_ms': 120},
    {'type': 'input_audio_buffer.speech_stopped', 'item_id': 'a', 'audio_end_ms': 1800},
    {'type': 'conversation.item.input_audio_transcription.delta', 'item_id': 'a', 'delta': 'Sparkie, '},
    {'type': 'conversation.item.input_audio_transcription.delta', 'item_id': 'a', 'delta': 'book Hall A.'},
    {'type': 'conversation.item.input_audio_transcription.completed', 'item_id': 'a',
     'transcript': 'Sparkie, book Hall A.'},
]


class OpenAIEarsTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, ears, source):
        return [event async for event in ears.transcribe(source)]

    async def test_one_utterance_becomes_a_final_with_speech_marks_and_partials(self):
        socket = FakeSocket(UTTERANCE)
        partials, ready = [], []
        ears = OpenAIEars('key', 'meeting', rate=WIRE_RATE, connector=lambda key: socket, speech_events=True,
                          on_partial=partials.append, on_ready=lambda: ready.append(True), silence_ms=100)
        events = await asyncio.wait_for(self.collect(ears, frames(WIRE_RATE)), 5)
        self.assertEqual(events, [SpeechActivity('candidate', 120, stream_id='a'),
                                  SpeechActivity('started', 120, stream_id='a'),
                                  TranscriptEvent('meeting', 'oa-1', 1800, 'Sparkie, book Hall A.'),
                                  SpeechActivity('stopped', 1800, stream_id='a')])
        self.assertEqual(partials, ['Sparkie,', 'Sparkie, book Hall A.'])
        self.assertEqual(ready, [True])
        update = socket.sent[0]
        self.assertEqual(update['type'], 'session.update')
        audio = update['session']['audio']['input']
        self.assertEqual(audio['format'], {'type': 'audio/pcm', 'rate': 24000})
        self.assertEqual((audio['transcription']['model'], audio['transcription']['language']),
                         ('gpt-4o-mini-transcribe', 'en'))
        self.assertIn('Sparkie', audio['transcription']['prompt'])
        self.assertEqual(audio['turn_detection']['type'], 'server_vad')

    async def test_zoom_rate_audio_is_resampled_to_the_wire_rate(self):
        socket = FakeSocket([], after_audio=False)
        ears = OpenAIEars('key', 'meeting', rate=32000, connector=lambda key: socket, silence_ms=100)
        self.assertEqual(await asyncio.wait_for(self.collect(ears, frames(32000, seconds=1.0)), 5), [])
        tail = 2 * WIRE_RATE * 400 // 1000  # the closing silence
        self.assertAlmostEqual(socket.audio_bytes() - tail, 2 * WIRE_RATE, delta=200)

    async def test_wrong_rate_and_server_errors_fail_with_fixed_codes(self):
        ears = OpenAIEars('key', 'meeting', rate=32000, connector=lambda key: FakeSocket([], after_audio=False))
        with self.assertRaises(ProviderError):
            await self.collect(ears, frames(24000))
        socket = FakeSocket([{'type': 'error', 'error': {'code': 'invalid_api_key', 'message': 'secret detail'}}],
                            after_audio=False)
        ears = OpenAIEars('key', 'meeting', connector=lambda key: socket)
        with self.assertRaises(ProviderError) as caught:
            await self.collect(ears, frames(24000))
        details = failure_details(caught.exception)
        self.assertEqual((details['provider'], details['reason'], details['provider_code']),
                         ('openai', 'stt_error', 'invalid_api_key'))
        self.assertNotIn('secret detail', json.dumps(details))

    async def test_a_failed_or_empty_item_only_ends_its_speech(self):
        events = [{'type': 'input_audio_buffer.speech_started', 'item_id': 'b', 'audio_start_ms': 0},
                  {'type': 'input_audio_buffer.speech_stopped', 'item_id': 'b', 'audio_end_ms': 400},
                  {'type': 'conversation.item.input_audio_transcription.failed', 'item_id': 'b',
                   'error': {'code': 'server_error'}}]
        failures = []
        ears = OpenAIEars('key', 'meeting', connector=lambda key: FakeSocket(events), speech_events=True,
                          silence_ms=100, on_event=lambda kind, **f: failures.append((kind, f)))
        result = await asyncio.wait_for(self.collect(ears, frames(WIRE_RATE)), 5)
        self.assertEqual([e.phase for e in result], ['candidate', 'started', 'stopped'])
        self.assertEqual(failures, [('stt_item_failed', {'provider': 'openai', 'code': 'server_error'})])

    async def test_late_events_after_the_audio_ends_are_still_read(self):
        # session.updated arrives after all audio is sent; the utterance comes after it.
        socket = FakeSocket([{'type': 'session.updated'}] + UTTERANCE)
        ears = OpenAIEars('key', 'meeting', connector=lambda key: socket, silence_ms=100)
        events = await asyncio.wait_for(self.collect(ears, frames(WIRE_RATE)), 5)
        self.assertEqual([e.text for e in events], ['Sparkie, book Hall A.'])

    async def test_overlapping_utterances_have_their_own_streams(self):
        events = [{'type': 'input_audio_buffer.speech_started', 'item_id': 'a', 'audio_start_ms': 0},
                  {'type': 'input_audio_buffer.speech_stopped', 'item_id': 'a', 'audio_end_ms': 900},
                  {'type': 'input_audio_buffer.speech_started', 'item_id': 'b', 'audio_start_ms': 1000},
                  {'type': 'conversation.item.input_audio_transcription.completed', 'item_id': 'a', 'transcript': 'One.'},
                  {'type': 'input_audio_buffer.speech_stopped', 'item_id': 'b', 'audio_end_ms': 1900},
                  {'type': 'conversation.item.input_audio_transcription.completed', 'item_id': 'b', 'transcript': 'Two.'}]
        ears = OpenAIEars('key', 'meeting', connector=lambda key: FakeSocket(events), speech_events=True, silence_ms=100)
        result = await asyncio.wait_for(self.collect(ears, frames(WIRE_RATE)), 5)
        marks = [(e.phase, e.stream_id) for e in result if isinstance(e, SpeechActivity)]
        self.assertEqual(marks, [('candidate', 'a'), ('started', 'a'), ('candidate', 'b'), ('started', 'b'),
                                 ('stopped', 'a'), ('stopped', 'b')])

    async def test_a_transcript_that_never_arrives_is_an_error(self):
        from unittest import mock
        events = [{'type': 'input_audio_buffer.speech_started', 'item_id': 'c', 'audio_start_ms': 0}]
        ears = OpenAIEars('key', 'meeting', connector=lambda key: FakeSocket(events), silence_ms=100)
        with mock.patch('sparkie.openai_stt.FINISH_TIMEOUT', 0.2), self.assertRaises(ProviderError) as caught:
            await asyncio.wait_for(self.collect(ears, frames(WIRE_RATE)), 5)
        self.assertEqual(str(caught.exception), 'openai_stt_final_timeout')


if __name__ == '__main__':
    unittest.main()


class RosterHintTests(unittest.TestCase):
    def test_participant_names_go_into_the_transcription_hint(self):
        from sparkie.openai_stt import OpenAIEars
        ears = OpenAIEars('unused', 'm', names=lambda: ['Mei', 'Bob', 'Mei', 'Line\nbreak', ''])
        prompt = ears.session_update()['session']['audio']['input']['transcription']['prompt']
        self.assertTrue(prompt.endswith(' Participants: Mei, Bob, Line break.'))
        self.assertIn('Sparkie', prompt)

    def test_no_names_keeps_the_plain_hint(self):
        from sparkie.openai_stt import OpenAIEars, PROMPT
        prompt = OpenAIEars('unused', 'm').session_update()['session']['audio']['input']['transcription']['prompt']
        self.assertEqual(prompt, PROMPT)


class PromptEchoTests(unittest.TestCase):
    def test_the_prompt_coming_back_is_not_speech(self):
        from sparkie.openai_stt import PROMPT, prompt_echo
        prompt = PROMPT + ' Participants: Bowen Yu, Janja Ho.'
        # Seen live: the model returned its prompt as Janja's line, and it names Sparkie.
        self.assertTrue(prompt_echo('A work meeting. Participants may address the AI teammate by its name, Sparkie. '
                                    'Participants: Bowen Yu, Janja Ho.', prompt))
        self.assertTrue(prompt_echo('participants may address the AI teammate by its name', prompt))
        for real in ('Sparkie.', 'Hey, Sparkie.', 'A work meeting.', 'Sparkie, can you book the room?',
                     'Sparkie,能告诉我你可以做些什么吗?'):
            with self.subTest(real=real):
                self.assertFalse(prompt_echo(real, prompt))
