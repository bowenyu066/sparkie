import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock

import httpx

from sparkie.contracts import SpeechActivity
from sparkie.providers import ProviderError, failure_details
from sparkie.realtime_audio import RealtimeLocalAudio
from sparkie.tinker_voice import TinkerVoiceAgent


PCM = b'\x01\x00' * 4800


class TinkerVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio = RealtimeLocalAudio(echo_mode='headphones')
        self.events = asyncio.Queue()
        self.replies = asyncio.Queue()
        self.requests = []
        self.tasks = Mock(spec=['submit'])
        self.tasks.submit.return_value = {'task_id': 'task-1', 'status': 'queued'}
        self.synthesize = AsyncMock(return_value=PCM)

        async def respond(request):
            self.assertEqual(request.url.host, 'tinker.thinkingmachines.dev')
            self.assertTrue(request.url.path.endswith('/chat/completions'))
            self.assertEqual(request.headers['Authorization'], 'Bearer test-key')
            self.requests.append(json.loads(request.content))
            status, body = await self.replies.get()
            return httpx.Response(status, json=body)

        self.agent = TinkerVoiceAgent('test-key', self.audio, self.tasks,
            lambda kind, **fields: self.events.put_nowait((kind, fields)),
            client_factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs),
            synthesize=self.synthesize)
        self.runner = asyncio.create_task(self.agent.run())
        self.addAsyncCleanup(self.close)
        await asyncio.wait_for(self.agent.ready.wait(), 2)

    async def close(self):
        self.runner.cancel()
        await asyncio.gather(self.runner, return_exceptions=True)
        await self.audio.leave()

    async def event(self, kind):
        async with asyncio.timeout(2):
            while True:
                name, fields = await self.events.get()
                if name == kind:
                    return fields

    def reply(self, **message):
        self.replies.put_nowait((200, {'choices': [{'message': message}]}))

    async def human_turn(self, text, identifier='human-1'):
        await self.agent.participant_speech(SpeechActivity('started'))
        await self.agent.human_transcript({'text': text, 'is_final': True, 'event_id': identifier})
        await self.agent.participant_speech(SpeechActivity('stopped'))

    async def test_tool_is_dispatched_before_speech_then_result_returns_to_tinker(self):
        self.reply(content='Let me check.', reasoning_content='A tool is needed.', tool_calls=[{
            'id': 'call_1', 'type': 'function', 'function': {'name': 'delegate_task',
                'arguments': json.dumps({'request': 'Prepare an outline', 'artifact_title': 'Meeting outline'})},
        }])
        self.reply(content='I’m drafting the outline.')
        await self.human_turn('Prepare an outline.')
        transcript = await self.event('assistant_transcript')
        await self.event('realtime_response_done')
        self.tasks.submit.assert_called_once_with('Prepare an outline', artifact_title='Meeting outline')
        self.synthesize.assert_awaited_once_with('I’m drafting the outline.', 'en-US')
        self.assertEqual(self.audio.outputs[transcript['item_id']].generated, len(PCM))
        self.assertEqual(self.requests[0]['messages'][-1], {'role': 'user', 'content': 'Prepare an outline.'})
        self.assertIn('delegate_task', {tool['function']['name'] for tool in self.requests[0]['tools']})
        assistant, result = self.requests[1]['messages'][-2:]
        self.assertEqual(result['tool_call_id'], assistant['tool_calls'][0]['id'])
        self.assertEqual(assistant['reasoning_content'], 'A tool is needed.')
        self.assertEqual(json.loads(result['content'])['task_id'], 'task-1')

    async def test_wrong_language_acknowledgement_is_translated_without_repeating_tool(self):
        self.reply(tool_calls=[{'type': 'function', 'function': {
            'name': 'delegate_task', 'arguments': '{"request":"Compare the venues","artifact_title":"Venues"}'}}])
        self.reply(content='好，在做场地对比。')
        self.reply(content='I’m comparing the venues.')
        await self.human_turn('Compare the venues.')
        transcript = await self.event('assistant_transcript')
        self.assertEqual(transcript['text'], 'I’m comparing the venues.')
        self.tasks.submit.assert_called_once_with('Compare the venues', artifact_title='Venues')
        self.synthesize.assert_awaited_once_with('I’m comparing the venues.', 'en-US')
        self.assertIn('Use English for all spoken replies', self.requests[1]['messages'][0]['content'])
        self.assertNotIn('tools', self.requests[2])

    async def test_turn_can_interrupt_synthesis_before_playback(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def synthesize(text, language):
            if text == 'Old reply.':
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return PCM

        self.synthesize.side_effect = synthesize
        self.reply(content='Old reply.')
        await self.human_turn('Original question.')
        await asyncio.wait_for(started.wait(), 2)
        await self.agent.participant_speech(SpeechActivity('started'))
        await asyncio.wait_for(cancelled.wait(), 2)
        self.assertEqual((await self.event('realtime_response_done'))['status'], 'cancelled')
        self.assertFalse(self.audio.outputs)

        self.reply(content='New reply.')
        await self.agent.human_transcript({'text': 'New question.', 'is_final': True, 'event_id': 'human-2'})
        await self.agent.participant_speech(SpeechActivity('stopped'))
        transcript = await self.event('assistant_transcript')
        self.assertEqual(transcript['text'], 'New reply.')
        self.assertNotIn('Old reply.', json.dumps(self.requests[1]))

    async def test_auth_failure_has_fixed_diagnostics(self):
        self.replies.put_nowait((401, {'error': {'message': 'private provider response'}}))
        await self.human_turn('Hello.')
        with self.assertRaises(ProviderError) as caught:
            await asyncio.wait_for(self.runner, 2)
        details = failure_details(caught.exception)
        self.assertEqual(details['provider'], 'tinker')
        self.assertEqual(details['provider_code'], 'invalid_api_key')
        self.assertNotIn('private', json.dumps(details))

    async def test_rate_limited_turn_does_not_disconnect_voice(self):
        self.replies.put_nowait((429, {'error': {'message': 'retry later'}}))
        await self.human_turn('First question.')
        deferred = await self.event('tinker_reply_deferred')
        self.assertEqual(deferred['provider_code'], 'rate_limit_exceeded')
        self.assertEqual((await self.event('realtime_response_done'))['status'], 'cancelled')
        self.assertFalse(self.runner.done())

        self.reply(content='The next reply.')
        await self.human_turn('Next question.', 'human-2')
        transcript = await self.event('assistant_transcript')
        self.assertEqual(transcript['text'], 'The next reply.')
