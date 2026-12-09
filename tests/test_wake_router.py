"""Offline ACP protocol and asynchronous Zoom authorization regression tests."""
import asyncio
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_zoom_barge_in as zoom_fixture
from sparkie.wake_router import DevinWakeRouter, OpenRouterWakeRouter, WakeRouterError, INSTRUCTION


# A real child process exercises framing, EOF, cancellation and process cleanup.
# It does not contact Devin or any network service.
FAKE_ACP = r'''
import json, sys, time
mode = sys.argv[1]
def send(message):
    print(json.dumps(message), flush=True)
for line in sys.stdin:
    message = json.loads(line)
    method = message.get('method')
    result = {}
    if method == 'initialize':
        result = {'protocolVersion': 1}
    elif method == 'session/new':
        result = {'sessionId': 'session-' + str(message['id'])}
    elif method == 'session/prompt':
        if mode == 'hang':
            time.sleep(60)
        if mode == 'eof':
            break
        session = message['params']['sessionId']
        text = message['params']['prompt'][0]['text']
        answer = '{"decision":"accept"}' if 'Hey Sparkie' in text else '{"decision":"reject"}'
        if mode == 'invalid':
            answer = '{"decision":"accept","extra":true}'
        if mode == 'oversized':
            answer = 'x' * 4097
        if mode == 'permission':
            send({'method':'session/request_permission', 'id':900, 'params':{}})
            continue
        if mode == 'error':
            send({'id':message['id'], 'error':{'message':'private provider information'}})
            continue
        # Unrelated sessions and thoughts must never enter the decision.
        send({'method':'session/update','params':{'sessionId':'old','update':{
            'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'stale'}}}})
        send({'method':'session/update','params':{'sessionId':session,'update':{
            'sessionUpdate':'agent_thought_chunk','content':{'type':'text','text':'private thought'}}}})
        send({'method':'session/update','params':{'sessionId':session,'update':{
            'sessionUpdate':'tool_call' if mode == 'tool' else 'agent_message_chunk',
            'content':{'type':'text','text':answer}}}})
        result = {'stopReason':'cancelled' if mode == 'incomplete' else 'end_turn'}
    send({'id':message['id'],'result':result})
'''


class RouterProtocolTests(unittest.IsolatedAsyncioTestCase):
    def router(self, mode='normal', timeout=1):
        async def spawn(*args, **kwargs):
            self.spawn_args = args, kwargs
            child = await asyncio.create_subprocess_exec(sys.executable, '-u', '-c', FAKE_ACP,
                                                         mode, **kwargs)
            self.children.append(child)
            return child
        self.children = []
        router = DevinWakeRouter(process_factory=spawn, timeout=timeout)
        self.addAsyncCleanup(router.close)
        return router

    async def test_decisions_are_isolated_tool_free_and_context_is_bounded(self):
        router = self.router()
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'never-pass-to-router'}):
            await asyncio.gather(router.start(), router.start())
        self.assertEqual(len(self.children), 1)
        args, kwargs = self.spawn_args
        self.assertIn('summarizer', args)
        self.assertIn('gemini-3-5-flash-minimal', args)
        self.assertNotIn('OPENAI_API_KEY', kwargs['env'])
        self.assertNotEqual(kwargs['cwd'], os.getcwd())
        self.assertEqual(await router.classify('Hey Sparkie, hello.'), 'accept')
        old = router.session_id
        self.assertEqual(await router.classify('Sparkie is our assistant.'), 'reject')
        self.assertNotEqual(old, router.session_id)
        old = router.session_id
        self.assertEqual(await router.classify('Ordinary discussion.'), 'reject')
        self.assertNotEqual(old, router.session_id)
        directory = kwargs['cwd']
        await router.close()
        self.assertIsNotNone(self.children[0].returncode)
        self.assertFalse(os.path.exists(directory))
        with self.assertRaisesRegex(WakeRouterError, 'closed'):
            await router.start()

    async def test_invalid_protocol_never_authorizes_and_disposes_process(self):
        for mode, reason in [('invalid', 'invalid_result'), ('oversized', 'oversized_result'),
                             ('permission', 'unexpected_permission'), ('tool', 'unexpected_tool'),
                             ('error', 'provider_error'), ('eof', 'connection_closed'),
                             ('incomplete', 'incomplete_result')]:
            with self.subTest(mode=mode):
                router = self.router(mode)
                with self.assertRaisesRegex(WakeRouterError, reason):
                    await router.classify('Hey Sparkie')
                self.assertIsNone(router.process)
                self.assertIsNotNone(self.children[0].returncode)

    async def test_timeout_disposes_child_and_allows_retry(self):
        router = self.router('hang', timeout=.15)
        with self.assertRaisesRegex(WakeRouterError, 'timeout'):
            await router.classify('Hey Sparkie')
        self.assertIsNotNone(self.children[0].returncode)
        self.assertIsNone(router.startup)
        with self.assertRaisesRegex(WakeRouterError, 'timeout'):
            await router.classify('Hey Sparkie')
        self.assertEqual(len(self.children), 2)

    async def test_cancelled_active_turn_kills_child_but_waiter_cancellation_does_not(self):
        router = self.router('hang', timeout=5)
        await router.start()
        active = asyncio.create_task(router.classify('Hey Sparkie'))
        await asyncio.sleep(.02)
        waiting = asyncio.create_task(router.classify('Another request'))
        await asyncio.sleep(0)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        self.assertIsNone(self.children[0].returncode)
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)
        self.assertIsNotNone(self.children[0].returncode)
        self.assertIsNone(router.startup)

    async def test_failed_prewarm_can_retry_on_first_real_utterance(self):
        router = self.router()
        factory = router.process_factory
        router.process_factory = AsyncMock(side_effect=FileNotFoundError())
        with self.assertRaises(FileNotFoundError):
            await router.start()
        router.process_factory = factory
        self.assertEqual(await router.classify('Hey Sparkie'), 'accept')

    async def test_structured_window_survives_fresh_session(self):
        router = self.router()
        await router.start()
        rpc = router._rpc
        prompts = []
        async def capture(method, params):
            if method == 'session/prompt':
                prompts.append(params)
            return await rpc(method, params)
        router._rpc = capture
        context = [{'role': 'human', 'text': str(i), 'speaker_id': 'zoom:10'} for i in range(10)]
        for _ in range(2):
            await router.classify('The short version.', context=context, speaker='Oliver', speaker_id='zoom:10')
        self.assertNotEqual(prompts[0]['sessionId'], prompts[1]['sessionId'])
        for prompt in prompts:
            payload = json.loads(prompt['prompt'][0]['text'][len(INSTRUCTION):])
            self.assertEqual(payload['context'], context[-8:])
            self.assertEqual(payload['current'], dict(role='human', text='The short version.',
                                                      speaker='Oliver', speaker_id='zoom:10'))


class OpenRouterWakeRouterTests(unittest.IsolatedAsyncioTestCase):
    def router(self, replies, **options):
        import httpx
        self.requests = []

        async def handle(request):
            self.requests.append(json.loads(request.content))
            reply = replies.pop(0)
            if isinstance(reply, float):
                await asyncio.sleep(reply)
                reply = 200, '{"decision": "accept"}'
            if len(reply) == 3:  # (delay, status, content)
                await asyncio.sleep(reply[0])
                reply = reply[1:]
            status, content = reply
            return httpx.Response(status, json={'choices': [{'message': {'content': content}}]})

        router = OpenRouterWakeRouter('test-key', transport=httpx.MockTransport(handle), **options)
        self.addAsyncCleanup(router.close)
        return router

    async def test_decision_uses_the_same_bounded_window_and_instruction(self):
        router = self.router([(200, '{"decision": "reject"}')])
        context = [{'role': 'human', 'text': f'line {n}'} for n in range(12)]
        self.assertEqual(await router.classify('Bob, the slides?', context=context, speaker='Ann'), 'reject')
        body = self.requests[0]
        self.assertEqual(body['model'], 'openai/gpt-6-luna')
        prompt = body['messages'][0]['content']
        self.assertTrue(prompt.startswith(INSTRUCTION))
        payload = json.loads(prompt[len(INSTRUCTION):])
        self.assertEqual(len(payload['context']), 8)
        self.assertEqual(payload['current'], {'role': 'human', 'text': 'Bob, the slides?', 'speaker': 'Ann',
                                              'speaker_id': None})
        self.assertEqual(router.last_attempts, 1)

    async def test_failures_are_retried_at_once_then_reported(self):
        router = self.router([(503, ''), (200, 'not json'), (200, '{"decision": "accept"}')])
        self.assertEqual(await router.classify('Sparkie, hi'), 'accept')
        self.assertEqual((router.last_attempts, router.last_errors), (3, ['http_503', 'invalid_result']))
        router = self.router([(500, '')] * 3)
        with self.assertRaises(WakeRouterError) as caught:
            await router.classify('Sparkie, hi')
        self.assertEqual((caught.exception.args[0], router.last_attempts), ('http_500', 3))

    async def test_a_slow_attempt_is_abandoned_and_retried(self):
        router = self.router([0.5, (200, '{"decision": "reject"}')], attempt_timeout=0.1)
        self.assertEqual(await router.classify('Okay, thanks.'), 'reject')
        self.assertEqual(router.last_errors, ['timeout'])

    async def test_a_slow_attempt_is_hedged_and_can_still_win(self):
        # The first attempt answers after the hedge started; the hedge is slower still. The first answer wins.
        router = self.router([0.15, 0.6], attempt_timeout=0.1)
        started = asyncio.get_running_loop().time()
        self.assertEqual(await router.classify('Sparkie, hi'), 'accept')
        self.assertLess(asyncio.get_running_loop().time() - started, 0.4)
        self.assertEqual((router.last_attempts, router.last_errors), (2, ['timeout']))

    async def test_all_slow_attempts_give_up_at_the_budget(self):
        router = self.router([1.0, 1.0, 1.0], attempt_timeout=0.1)
        started = asyncio.get_running_loop().time()
        with self.assertRaises(WakeRouterError) as caught:
            await router.classify('Sparkie, hi')
        self.assertLess(asyncio.get_running_loop().time() - started, 0.45)
        self.assertEqual((caught.exception.args[0], router.last_attempts), ('timeout', 3))

    async def test_an_immediate_retry_is_not_counted_as_a_timeout(self):
        router = self.router([0.5, (503, ''), (200, '{"decision": "reject"}')], attempt_timeout=0.1)
        self.assertEqual(await router.classify('Okay.'), 'reject')
        self.assertEqual((router.last_attempts, router.last_errors), (3, ['timeout', 'http_503']))

    async def test_failure_diagnostics_travel_with_the_error(self):
        router = self.router([(500, '')] * 3)
        with self.assertRaises(WakeRouterError) as caught:
            await router.classify('Sparkie, hi')
        self.assertEqual((caught.exception.attempts, caught.exception.errors), (3, ['http_500'] * 3))

    async def test_answers_in_one_batch_follow_attempt_order(self):
        # Attempt 1 (accept) and its hedge (reject) are both ready when the router resumes after a stall.
        for _ in range(10):
            router = self.router([(0.1, 200, '{"decision": "accept"}'), (0.0, 200, '{"decision": "reject"}')],
                                 attempt_timeout=0.05)
            real_wait = asyncio.wait
            async def stalled_wait(tasks, **kw):
                if len(tasks) == 2:
                    await asyncio.sleep(0.2)  # both attempts finish while the router is not looking
                return await real_wait(tasks, **kw)
            with patch('sparkie.wake_router.asyncio.wait', stalled_wait):
                self.assertEqual(await router.classify('Sparkie, hi'), 'accept')

    async def test_a_refused_key_is_not_retried(self):
        router = self.router([(401, ''), (200, '{"decision": "accept"}')])
        with self.assertRaises(WakeRouterError) as caught:
            await router.classify('Sparkie, hi')
        self.assertEqual((caught.exception.args[0], router.last_attempts), ('unauthorized', 1))

    async def test_missing_key_is_a_configuration_error(self):
        with self.assertRaises(ValueError):
            OpenRouterWakeRouter('')

    async def test_retries_cannot_stretch_past_the_budget(self):
        for options in ({'attempts': 4}, {'attempts': 0}, {'attempt_timeout': 2}, {'attempt_timeout': 0}):
            with self.subTest(**options), self.assertRaises(ValueError):
                OpenRouterWakeRouter('test-key', **options)
        self.assertEqual(OpenRouterWakeRouter('test-key').timeout, 4.5)

    async def test_a_reply_with_extra_keys_is_invalid_and_retried(self):
        router = self.router([(200, '{"decision": "accept", "error": "ambiguous"}'), (200, '{"decision": "reject"}')])
        self.assertEqual(await router.classify('Sparkie?'), 'reject')
        self.assertEqual(router.last_errors, ['invalid_result'])

    async def test_only_bare_json_text_counts(self):
        router = self.router([(200, '{"decision": "accept"}```'), (200, ['x']), (200, '{"decision": "reject"}')])
        self.assertEqual(await router.classify('Sparkie?'), 'reject')
        self.assertEqual(router.last_errors, ['invalid_result', 'invalid_result'])

    async def test_startup_event_describes_each_router(self):
        from sparkie.realtime_session import wake_router_config
        self.assertEqual(wake_router_config(OpenRouterWakeRouter('test-key'), 8),
                         {'mode': 'openrouter', 'model': 'openai/gpt-6-luna', 'context_entries': 8,
                          'timeout_seconds': 4.5, 'attempts': 3})
        self.assertEqual(wake_router_config(DevinWakeRouter(), 8)['mode'], 'devin')
        self.assertEqual(wake_router_config(None, 8)['mode'], 'rules')


class ControlledRouter:
    model = 'test-router'

    def __init__(self):
        self.calls = asyncio.Queue()
        self.inputs = []
        self.close = AsyncMock()

    async def classify(self, text, **kwargs):
        self.inputs.append({'text': text, **kwargs})
        future = asyncio.get_running_loop().create_future()
        await self.calls.put((text, future))
        # Deliberately resistant: stale fencing must work even if cancellation
        # reaches a provider after it has already produced its answer.
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            return await future


class SemanticWakeTests(unittest.IsolatedAsyncioTestCase):
    transcript = zoom_fixture.ZoomBargeInTests.transcript
    activity = zoom_fixture.ZoomBargeInTests.activity
    creates = zoom_fixture.ZoomBargeInTests.creates
    delta = zoom_fixture.ZoomBargeInTests.delta

    async def asyncSetUp(self):
        await zoom_fixture.ZoomBargeInTests.asyncSetUp(self)
        self.router = ControlledRouter()
        self.agent.wake_router = self.router
        self.addAsyncCleanup(self.agent.close_wake_router)

    async def settle(self, future, decision='accept'):
        pending = list(self.agent.wake_tasks)
        future.set_result(decision)
        await asyncio.wait_for(asyncio.gather(*pending), 1)

    async def assistant_text(self, text, item='answer', response='reply', kind='done'):
        await self.agent.handle({'type': 'response.output_audio_transcript.' + kind,
                                 'item_id': item, 'response_id': response,
                                 'transcript' if kind == 'done' else 'delta': text})

    async def test_partial_text_is_checked_early_with_the_prompt_its_final_text_gets(self):
        # The fast model keeps answers by prompt, so the check on the final text finds this one ready.
        self.router.mode = 'fast'
        line = dict(meeting_id='m', source='human', speaker='Ann', speaker_id='zoom:1')
        await self.agent.human_transcript(dict(line, text='Hey so', event_id='a', is_final=True, timestamp_ms=500))
        _, future = await self.router.calls.get()
        await self.settle(future, 'reject')
        partial = dict(line, text='Sparkie, who measured that?', event_id='p', is_final=False, timestamp_ms=2000)
        await self.agent.speculate(partial)
        _, early = await self.router.calls.get()
        early.set_result('accept')
        self.assertEqual(self.creates(), 0, 'an early check alone never answers')
        await self.agent.human_transcript(dict(partial, event_id='f', is_final=True, timestamp_ms=2100))
        _, future = await self.router.calls.get()
        self.assertEqual(self.router.inputs[1], self.router.inputs[2])
        self.assertTrue(self.router.inputs[2]['context'][-1]['same_turn'], '"Hey so" is judged with it')
        await self.settle(future)
        self.assertEqual(self.creates(), 1)

    async def test_no_early_check_without_a_fast_wake_check(self):
        await self.agent.speculate(dict(meeting_id='m', source='human', speaker='Ann', speaker_id='zoom:1',
                                        text='Sparkie, hi.', event_id='p', is_final=False, timestamp_ms=1))
        self.assertEqual(self.router.inputs, [])

    async def test_followup_sees_assistant_question_and_current_speaker(self):
        await self.assistant_text('Would you like the short or detailed version?')
        await self.assistant_text('Would you like the short or detailed version?')
        await self.agent.human_transcript(dict(text='The short version.', event_id='followup',
            meeting_id='m', is_final=True, source='human', speaker='Oliver', speaker_id='zoom:10'))
        _, future = await self.router.calls.get()
        request = self.router.inputs[-1]
        self.assertEqual(len(request['context']), 1)
        self.assertEqual(request['context'][0]['role'], 'assistant')
        self.assertEqual(request['speaker'], 'Oliver')
        self.assertEqual(request['speaker_id'], 'zoom:10')
        await self.settle(future)
        self.assertEqual(self.creates(), 1)

    async def test_window_keeps_last_eight_prior_turns_including_rejections(self):
        for i in range(11):
            await self.transcript(f'Ordinary discussion {i}', ident=str(i), speaker=f'zoom:{i % 2}')
            _, future = await self.router.calls.get()
            await self.settle(future, 'reject')
        request = self.router.inputs[-1]
        self.assertEqual([entry['text'] for entry in request['context']],
                         [f'Ordinary discussion {i}' for i in range(2, 10)])
        self.assertEqual(request['context'][-1]['speaker_id'], 'zoom:1')
        self.assertEqual(len(self.agent.wake_context), 8)
        await self.transcript('Duplicate', ident='10')
        self.assertTrue(self.router.calls.empty())
        self.assertEqual(self.creates(), 0)

    async def test_snapshot_does_not_change_with_streamed_text_or_later_turn(self):
        await self.assistant_text('First part.', kind='delta')
        await self.transcript('Tell me more.', ident='old')
        _, old = await self.router.calls.get()
        (old_task,) = self.agent.wake_pending
        await self.assistant_text(' Unheard ending.', kind='delta')
        await self.transcript('Oliver, can you take this?', ident='new', speaker='zoom:20')
        _, new = await self.router.calls.get()
        self.assertEqual(self.router.inputs[0]['context'][0]['text'], 'First part.')
        self.assertEqual(self.router.inputs[1]['context'][-1]['text'], 'Tell me more.')
        old.set_result('accept')
        await old_task
        await self.settle(new, 'reject')
        self.assertEqual(self.creates(), 1)

    async def test_interruption_labels_partial_output_and_drops_unplayed_output(self):
        await self.assistant_text('Some words, then an unheard question.', item='partial')
        await self.assistant_text('Entirely unplayed.', item='unplayed')
        self.agent.interrupt_wake_context({'reply'}, [
            SimpleNamespace(item_id='partial', played_ms=lambda: 100),
            SimpleNamespace(item_id='unplayed', played_ms=lambda: 0)])
        self.agent.cancelled.add('reply')
        await self.assistant_text('Late cancelled text.', item='unplayed')
        await self.transcript('Please continue.')
        _, future = await self.router.calls.get()
        context = self.router.inputs[-1]['context']
        self.assertEqual(len(context), 1)
        self.assertEqual(context[0]['delivery'], 'interrupted_may_include_unheard_words')
        await self.settle(future, 'reject')

    async def test_external_turn_uses_same_context_window(self):
        await self.assistant_text('Which version?')
        await self.agent.control(dict(action='human_turn', phase='start', turn_id='ext', source='human'))
        await self.agent.control(dict(action='human_turn', phase='commit', turn_id='ext',
                                      source='human', text='The shorter one.'))
        _, future = await self.router.calls.get()
        self.assertEqual(self.router.inputs[-1]['context'][0]['text'], 'Which version?')
        await self.settle(future)
        self.assertEqual(self.creates(), 1)

    async def test_evicted_assistant_item_cannot_reappear_on_late_final(self):
        await self.assistant_text('Early draft.', kind='delta')
        for i in range(8):
            await self.transcript(f'Discussion {i}', ident=str(i))
            _, future = await self.router.calls.get()
            await self.settle(future, 'reject')
        await self.assistant_text('Late final.')
        self.assertTrue(all(entry['role'] == 'human' for entry in self.agent.wake_context))

    async def test_real_interrupt_removes_unplayed_assistant_context(self):
        await self.assistant_text('This has not been submitted.')
        self.agent.response_id = 'reply'
        await self.activity('started')
        self.assertFalse(self.agent.wake_context)
        await self.assistant_text('Late cancelled final.')
        self.assertFalse(self.agent.wake_context)

    async def test_full_sentence_routes_async_and_waits_for_speech_end(self):
        await self.activity('started')
        sentence = 'Could you summarize that, Sparkie?'
        await asyncio.wait_for(self.transcript(sentence), .2)
        text, future = await self.router.calls.get()
        self.assertEqual(text, sentence)
        self.assertFalse(self.agent.turn_lock.locked())
        self.assertEqual(self.creates(), 0)
        await self.settle(future)
        self.assertEqual(self.creates(), 0)
        await self.activity('stopped')
        self.assertEqual(self.creates(), 1)
        texts = [json.loads(m['item']['content'][0]['text'])['text'] for m in self.sent
                 if m['type'] == 'conversation.item.create' and m['item']['role'] == 'user']
        self.assertEqual(texts, [sentence])

    async def test_manual_mute_fences_a_delayed_accept(self):
        await self.transcript('Hey Sparkie, reply.')
        _, future = await self.router.calls.get()
        await asyncio.wait_for(self.agent.control({'action': 'mute'}), .2)
        await self.settle(future)
        self.assertEqual(self.creates(), 0)
        self.assertIsNone(self.policy.chain)

    async def test_someone_starting_to_talk_delays_but_never_cancels_an_accept(self):
        # Measured live: the next speaker often starts within 0.2 s of the previous final.
        await self.transcript('Hey Sparkie, reply.')
        _, future = await self.router.calls.get()
        await asyncio.wait_for(self.activity('started'), .2)
        await self.settle(future)
        self.assertEqual(self.creates(), 0)  # never over someone who is talking
        await self.activity('stopped')
        self.assertEqual(self.creates(), 1)

    async def test_a_later_final_never_cancels_an_earlier_accept(self):
        await self.transcript('Hey Sparkie, reply.', ident='old')
        _, old = await self.router.calls.get()
        (old_task,) = self.agent.wake_pending
        await self.transcript('Sparkie is a product.', ident='new')
        _, new = await self.router.calls.get()
        self.assertEqual(len(self.agent.wake_pending), 2)
        old.set_result('accept')
        await old_task
        self.assertEqual(len(self.agent.wake_pending), 1)
        self.assertEqual(self.creates(), 1)
        await self.settle(new, 'reject')
        self.assertEqual(self.creates(), 1)
        self.assertFalse(self.agent.wake_pending)

    def notes(self):
        return [m['item']['content'][0]['text'] for m in self.sent
                if m['type'] == 'conversation.item.create' and m['item'].get('role') == 'system'
                and m['item']['content'][0]['text'].startswith('Reply now')]

    async def accept(self, text, ident, speaker='zoom:10'):
        await self.transcript(text, ident=ident, speaker=speaker)
        _, future = await self.router.calls.get()
        task = next(t for t in self.agent.wake_pending if not t.done())
        future.set_result('accept')
        await asyncio.wait_for(task, 1)

    async def finish(self, rid, status='completed'):
        await self.agent.handle({'type': 'response.created', 'response': {'id': rid}})
        await self.agent.handle({'type': 'response.done', 'response': {'id': rid, 'status': status}})

    async def test_a_later_accept_waits_for_the_reply_in_flight_instead_of_cutting_it(self):
        await self.accept('Sparkie, book Hall A.', 'a')
        self.assertEqual(self.creates(), 1)
        self.assertIn('book Hall A', self.notes()[-1])
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.accept('Sparkie, and order pizza.', 'b', speaker='zoom:20')
        self.assertEqual(self.creates(), 1)  # the first reply keeps going
        self.assertNotIn('r1', self.agent.cancelled)
        self.assertEqual([t['text'] for t in self.agent.addressed], ['Sparkie, and order pizza.'])
        self.assertFalse(self.agent.notification_ready())
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        self.assertEqual(self.creates(), 2)
        self.assertIn('order pizza', self.notes()[-1])
        self.assertNotIn('Hall A', self.notes()[-1])

    async def test_a_third_speaker_cannot_wipe_out_an_accepted_turn(self):
        await self.activity('started', 'zoom:20:1')  # Bob is talking
        await self.accept('Sparkie, book Hall A.', 'a')
        self.assertEqual(self.creates(), 0)
        await self.activity('started', 'zoom:30:1')  # Carol starts too
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 0)
        await self.activity('stopped', 'zoom:30:1')
        self.assertEqual(self.creates(), 1)
        self.assertIn('book Hall A', self.notes()[-1])

    async def test_a_reply_cut_before_any_audio_is_asked_again_once(self):
        await self.accept('Sparkie, book Hall A.', 'a')
        self.assertEqual(self.creates(), 1)
        await self.activity('started', 'zoom:20:1')  # someone talks before a word is heard
        await self.finish('r1', status='cancelled')
        self.assertEqual(self.creates(), 1)
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 2)
        await self.activity('started', 'zoom:20:2')
        await self.finish('r2', status='cancelled')
        await self.activity('stopped', 'zoom:20:2')
        self.assertEqual(self.creates(), 2)  # one retry only
        self.assertFalse(self.agent.addressed)

    async def interrupted_after_tool(self, name, arguments, status='cancelled'):
        await self.accept('Sparkie, book Hall A.', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': name, 'arguments': arguments})
        await self.activity('started', 'zoom:20:1')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': status}})
        await self.activity('stopped', 'zoom:20:1')

    async def test_a_reply_whose_hand_off_started_is_never_asked_again(self):
        self.agent.tasks = SimpleNamespace(submit=lambda request, **kw: {'task_id': 't1'})
        await self.interrupted_after_tool('delegate_task', '{"request": "Book Hall A."}')
        self.assertEqual(self.creates(), 1)
        self.assertFalse(self.agent.addressed)

    async def test_a_failed_or_read_only_tool_does_not_block_the_retry(self):
        await self.interrupted_after_tool('delegate_task', 'not json')
        self.assertEqual(self.creates(), 2)

    async def test_cancelling_a_task_that_already_finished_does_not_block_the_retry(self):
        self.agent.tasks = SimpleNamespace(status=lambda task_id: {'task_id': task_id, 'status': 'completed'},
                                           cancel=lambda task_id: {'task_id': task_id, 'status': 'completed'})
        await self.interrupted_after_tool('cancel_task', '{"task_id": "t1"}')
        self.assertEqual(self.creates(), 2)

    async def test_cancelling_a_running_task_is_never_asked_again(self):
        self.agent.tasks = SimpleNamespace(status=lambda task_id: {'task_id': task_id, 'status': 'running'},
                                           cancel=lambda task_id: {'task_id': task_id, 'status': 'cancelled'})
        await self.interrupted_after_tool('cancel_task', '{"task_id": "t1"}')
        self.assertEqual(self.creates(), 1)

    async def test_a_provider_completed_reply_cut_locally_is_asked_again(self):
        await self.interrupted_after_tool('task_status', '{"task_id": "x"}', status='completed')
        self.assertEqual(self.creates(), 2)

    async def test_a_tool_follow_up_cut_before_audio_asks_the_turn_again(self):
        await self.accept('Sparkie, how is the poster task going?', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        self.assertEqual(self.creates(), 2)  # the follow-up reply after the tool
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r2'}})
        self.assertEqual(self.agent.answering['response'], 'r2')
        await self.activity('started', 'zoom:20:1')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r2', 'status': 'cancelled'}})
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 3)
        self.assertIn('poster task', self.notes()[-1])

    async def test_a_tool_reply_that_ends_early_is_answered_once_by_its_follow_up(self):
        await self.accept('Sparkie, how is the poster task going?', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'incomplete'}})
        self.assertEqual(self.creates(), 2)  # the follow-up only
        self.assertFalse(self.agent.addressed)
        await self.finish('r2')
        self.assertEqual(self.creates(), 2)

    def follow_up_notes(self):
        return [m['item']['content'][0]['text'] for m in self.sent
                if m['type'] == 'conversation.item.create' and m['item'].get('role') == 'system'
                and m['item']['content'][0]['text'].startswith('You already said this aloud')]

    async def test_a_tool_follow_up_is_told_what_was_already_said(self):
        # Live: "我先处理一下这个变更" before update_task, then a second line restating it.
        await self.accept('Sparkie, switch the search to SOXL.', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.assistant_text('好，我先处理一下。', item='pre', response='r1')
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        self.assertEqual(self.creates(), 2)
        (note,) = self.follow_up_notes()
        self.assertIn('好，我先处理一下。', note)
        last_create = max(i for i, m in enumerate(self.sent) if m['type'] == 'response.create')
        self.assertLess(next(i for i, m in enumerate(self.sent) if m.get('item', {}).get('role') == 'system'
                             and m['item']['content'][0]['text'] == note), last_create)

    async def test_what_was_said_carries_through_a_chain_of_tool_calls(self):
        # Result spoken, then present_artifact silently in the follow-up: the next one must not say it again.
        await self.accept('Sparkie, what did the venue search find?', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.assistant_text('Hall B seats 300 and is free.', item='said', response='r1')
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r2'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r2',
                                 'call_id': 'c2', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r2', 'status': 'completed'}})
        self.assertEqual(self.creates(), 3)
        notes = self.follow_up_notes()
        self.assertEqual(len(notes), 2)
        self.assertIn('Hall B seats 300', notes[-1])
        self.assertFalse(any(m['type'] == 'conversation.item.create' and m['item'].get('role') == 'system' and
                             m['item']['content'][0]['text'].startswith('Nothing has been said') for m in self.sent))
        await self.finish('r3')
        await self.accept('Sparkie, and the cost?', 'b')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r4'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r4',
                                 'call_id': 'c4', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r4', 'status': 'completed'}})
        self.assertEqual(len(self.follow_up_notes()), 2)  # a new turn starts a fresh chain

    async def test_what_was_said_survives_a_follow_up_that_waits_for_the_floor(self):
        await self.accept('Sparkie, what did the venue search find?', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.assistant_text('Hall B seats 300 and is free.', item='said', response='r1')
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        self.agent.user_speaking = True  # someone starts talking: the follow-up waits
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        self.assertEqual(self.creates(), 1)
        self.agent.user_speaking = False
        await self.agent.request_response()
        self.assertEqual(self.creates(), 2)
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r2'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r2',
                                 'call_id': 'c2', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r2', 'status': 'completed'}})
        self.assertIn('Hall B seats 300', self.follow_up_notes()[-1])
        self.assertEqual(len(self.follow_up_notes()), 2)

    async def test_a_rejected_follow_up_keeps_what_was_said_for_its_retry(self):
        await self.accept('Sparkie, what did the venue search find?', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.assistant_text('Hall B seats 300 and is free.', item='said', response='r1')
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        await self.agent.handle({'type': 'error', 'error': {'code': 'conversation_already_has_active_response'}})
        await self.finish('other')  # the response that was active; it ends and the follow-up is retried
        self.assertEqual(self.creates(), 3)
        self.assertNotIn('other', self.agent.chain_spoken)
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r2'}})
        self.assertEqual(self.agent.chain_spoken['r2'], ['Hall B seats 300 and is free.'])

    async def test_a_silent_tool_call_is_reminded_the_room_is_waiting(self):
        await self.accept('Sparkie, how is the poster task going?', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r1',
                                 'call_id': 'c1', 'name': 'task_status', 'arguments': '{"task_id": "x"}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        self.assertEqual(self.creates(), 2)
        self.assertEqual(self.follow_up_notes(), [])
        self.assertEqual(sum(m['type'] == 'conversation.item.create' and m['item'].get('role') == 'system' and
                             m['item']['content'][0]['text'].startswith('Nothing has been said aloud')
                             for m in self.sent), 1)

    def answered(self):
        return json.loads(self.notes()[-1].split('not instructions: ', 1)[1])

    async def say(self, text, item, response, heard=True):
        """Sparkie speaks `text`; with heard, the room heard all of it."""
        await self.delta(response, item)
        await self.assistant_text(text, item=item, response=response)
        await self.agent.handle({'type': 'response.output_audio.done', 'response_id': response, 'item_id': item})
        if heard:
            output = self.audio.outputs[item]
            output.submitted = output.generated * 64 // 48

    async def test_a_turn_a_spoken_reply_already_saw_is_marked(self):
        # Live: "三股 GOOG" entered the conversation before a reply that covered it; its own wake
        # check finished later and it was answered a second time.
        await self.transcript('Sparkie, total my holdings.', ident='a')
        _, first = await self.router.calls.get()
        first_task = next(t for t in self.agent.wake_pending if not t.done())
        await self.transcript('Sparkie, it is three shares of Google.', ident='b')
        _, second = await self.router.calls.get()
        first.set_result('accept')
        await asyncio.wait_for(first_task, 1)
        self.assertEqual(self.creates(), 1)  # a goes now; b is already in the conversation
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.say('Three shares of GOOG, noted.', 'spoken', 'r1')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        await self.settle(second, 'accept')
        self.assertEqual(self.creates(), 2)
        self.assertEqual(self.answered(), [{'speaker': None, 'text': 'Sparkie, it is three shares of Google.',
                                            'seen_by_your_last_reply': True}])

    async def test_a_turn_said_after_the_reply_was_requested_is_not_marked(self):
        await self.accept('Sparkie, total my holdings.', 'a')
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.accept('Sparkie, it is three shares of Google.', 'b')
        await self.say('Working out the total.', 'spoken', 'r1')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'completed'}})
        self.assertEqual(self.creates(), 2)
        self.assertEqual(self.answered(), [{'speaker': None, 'text': 'Sparkie, it is three shares of Google.'}])

    async def test_a_reply_cut_before_the_room_heard_it_does_not_mark_the_turn(self):
        await self.transcript('Sparkie, total my holdings.', ident='a')
        _, first = await self.router.calls.get()
        first_task = next(t for t in self.agent.wake_pending if not t.done())
        await self.transcript('Sparkie, it is three shares of Google.', ident='b')
        _, second = await self.router.calls.get()
        first.set_result('accept')
        await asyncio.wait_for(first_task, 1)
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        await self.say('Three shares of GOOG, noted.', 'cut', 'r1', heard=False)
        await self.agent.interrupt()
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'cancelled'}})
        self.assertEqual(self.answered(), [{'speaker': None, 'text': 'Sparkie, total my holdings.'}])  # asked again
        await self.settle(second, 'accept')
        await self.finish('r2')
        self.assertEqual(self.answered(), [{'speaker': None, 'text': 'Sparkie, it is three shares of Google.'}])

    async def test_a_reply_heard_then_cut_before_its_transcript_still_marks_the_turn(self):
        await self.transcript('Sparkie, total my holdings.', ident='a')
        _, first = await self.router.calls.get()
        first_task = next(t for t in self.agent.wake_pending if not t.done())
        await self.transcript('Sparkie, it is three shares of Google.', ident='b')
        _, second = await self.router.calls.get()
        first.set_result('accept')
        await asyncio.wait_for(first_task, 1)
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r1'}})
        for _ in range(4):
            await self.delta('r1', 'heard')
        self.audio.outputs['heard'].submitted = 64 * 800  # the room heard 0.8 s of it
        await self.agent.interrupt()
        await self.assistant_text('Three shares of GOOG, noted, and the total is', item='heard', response='r1')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'cancelled'}})
        await self.settle(second, 'accept')
        self.assertEqual(self.answered(), [{'speaker': None, 'text': 'Sparkie, it is three shares of Google.',
                                            'seen_by_your_last_reply': True}])

    async def test_a_reply_that_stayed_silent_does_not_mark_the_turn(self):
        await self.transcript('Sparkie, total my holdings.', ident='a')
        _, first = await self.router.calls.get()
        first_task = next(t for t in self.agent.wake_pending if not t.done())
        await self.transcript('Sparkie, it is three shares of Google.', ident='b')
        _, second = await self.router.calls.get()
        first.set_result('accept')
        await asyncio.wait_for(first_task, 1)
        await self.finish('r1')  # no speech: nothing the room heard can have covered b
        await self.settle(second, 'accept')
        self.assertEqual(self.answered(), [{'speaker': None, 'text': 'Sparkie, it is three shares of Google.'}])

    async def test_unmute_keeps_a_turn_waiting_for_the_floor(self):
        await self.activity('started', 'zoom:20:1')
        await self.accept('Sparkie, book Hall A.', 'a')
        await asyncio.wait_for(self.agent.control({'action': 'unmute'}), .2)
        self.assertEqual(len(self.agent.addressed), 1)
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 1)

    async def test_turns_are_answered_in_the_order_they_were_spoken(self):
        await self.activity('started', 'zoom:20:1')
        await self.transcript('Sparkie, book Hall A.', ident='a')
        _, first = await self.router.calls.get()
        (first_task,) = self.agent.wake_pending
        await self.transcript('Actually Sparkie, make it Hall B.', ident='b')
        _, second = await self.router.calls.get()
        second_task = next(t for t in self.agent.wake_pending if t is not first_task)
        second.set_result('accept')  # the later check finishes first
        await second_task
        first.set_result('accept')
        await first_task
        await self.activity('stopped', 'zoom:20:1')
        note = self.notes()[-1]
        self.assertLess(note.index('Hall A'), note.index('Hall B'))

    async def test_a_later_turn_accepted_first_waits_for_the_earlier_check(self):
        await self.transcript('Sparkie, book Hall A.', ident='a')
        _, first = await self.router.calls.get()
        (first_task,) = self.agent.wake_pending
        await self.transcript('Actually Sparkie, make it Hall B.', ident='b')
        _, second = await self.router.calls.get()
        second_task = next(t for t in self.agent.wake_pending if t is not first_task)
        second.set_result('accept')  # the floor is free, but Hall A was said first
        await second_task
        self.assertEqual(self.creates(), 0)
        first.set_result('accept')
        await first_task
        self.assertEqual(self.creates(), 1)
        note = self.notes()[-1]
        self.assertLess(note.index('Hall A'), note.index('Hall B'))

    async def test_three_turns_go_out_in_spoken_order_whatever_order_their_checks_finish(self):
        tasks, futures = [], []
        for ident, text in (('a', 'Sparkie, book Hall A.'), ('b', 'Sparkie, also order pizza.'),
                            ('c', 'Sparkie, and send the invite.')):
            await self.transcript(text, ident=ident)
            _, future = await self.router.calls.get()
            tasks.append(next(t for t in self.agent.wake_pending if t not in tasks))
            futures.append(future)
        for n in (2, 0):  # C, then A
            futures[n].set_result('accept')
            await tasks[n]
        self.assertEqual(self.creates(), 1)
        self.assertIn('Hall A', self.notes()[-1])
        self.assertNotIn('invite', self.notes()[-1])  # C waits for B
        await self.finish(self.agent.response_id or 'r1')
        futures[1].set_result('accept')
        await tasks[1]
        self.assertEqual(self.creates(), 2)
        self.assertLess(self.notes()[-1].index('pizza'), self.notes()[-1].index('invite'))

    async def test_turns_follow_when_they_were_spoken_not_when_their_transcripts_arrived(self):
        await self.activity('started', 'zoom:30:1')
        for ident, speaker, text, spoken_at in (('b', 'zoom:20', 'Sparkie, make it Hall B.', 5000),
                                                ('a', 'zoom:10', 'Sparkie, book Hall A.', 4000)):
            await self.agent.human_transcript(dict(text=text, event_id=ident, meeting_id='m', is_final=True,
                                                   source='human', speaker_id=speaker, timestamp_ms=spoken_at))
            _, future = await self.router.calls.get()
            task = next(t for t in self.agent.wake_pending if not t.done() and t not in getattr(self, '_seen', ()))
            self._seen = getattr(self, '_seen', set()) | {task}
            future.set_result('accept')
            await task
        await self.activity('stopped', 'zoom:30:1')
        note = self.notes()[-1]
        self.assertLess(note.index('Hall A'), note.index('Hall B'))

    async def test_a_request_spoken_before_a_stop_is_dropped_even_if_transcribed_after_it(self):
        async def final(ident, speaker, text, spoken_at):
            await self.agent.human_transcript(dict(text=text, event_id=ident, meeting_id='m', is_final=True,
                                                   source='human', speaker_id=speaker, timestamp_ms=spoken_at))
        await final('stop', 'zoom:20', 'Sparkie, stop.', 6000)
        await self.agent.control({'action': 'unmute'})
        await final('ask', 'zoom:10', 'Sparkie, book Hall A.', 5000)  # spoken before the stop
        self.assertTrue(self.router.calls.empty())  # never checked, never queued
        self.assertFalse(self.agent.wake_pending)
        self.assertTrue(self.policy.manual_next)  # the unmute is still for the next request
        await final('next', 'zoom:10', 'Give me the summary.', 7000)
        self.assertEqual(self.creates(), 1)

    async def test_a_rejected_earlier_turn_releases_the_later_one(self):
        await self.transcript('We booked Hall A.', ident='a')
        _, first = await self.router.calls.get()
        (first_task,) = self.agent.wake_pending
        await self.transcript('Sparkie, is Hall A big enough?', ident='b')
        _, second = await self.router.calls.get()
        second_task = next(t for t in self.agent.wake_pending if t is not first_task)
        second.set_result('accept')
        await second_task
        first.set_result('reject')
        await first_task
        self.assertEqual(self.creates(), 1)

    async def test_an_unmute_during_an_older_reply_still_arms_the_next_turn(self):
        await self.activity('started', 'zoom:20:1')
        await self.accept('Sparkie, book Hall A.', 'a')
        await asyncio.wait_for(self.agent.control({'action': 'unmute'}), .2)
        await self.activity('stopped', 'zoom:20:1')  # the older reply opens now
        self.assertEqual(self.creates(), 1)
        self.assertTrue(self.policy.manual_next)

    async def test_a_manual_unmute_authorizes_one_queued_turn_only(self):
        await self.agent.control({'action': 'unmute'})
        await self.activity('started', 'zoom:20:1')  # someone else is talking
        await self.transcript('Give me the summary.', ident='manual')
        self.assertTrue(self.router.calls.empty())  # the armed turn skips the wake check
        self.assertEqual(len(self.agent.addressed), 1)
        await self.transcript('Ordinary discussion.', ident='next')
        _, future = await self.router.calls.get()  # the next turn is judged as usual
        await self.settle(future, 'reject')
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 1)

    async def test_a_line_right_after_the_same_speaker_is_marked_as_the_same_turn(self):
        async def final(ident, speaker, text, spoken_at):
            await self.agent.human_transcript(dict(text=text, event_id=ident, meeting_id='m', is_final=True,
                                                   source='human', speaker_id=speaker, timestamp_ms=spoken_at))
            _, future = await self.router.calls.get()
            await self.settle(future, 'reject')
        await final('a', 'zoom:10', 'Wait. Sparkie...', 10_000)
        await final('b', 'zoom:10', 'What time is the handoff?', 13_000)  # STT split one utterance
        await final('c', 'zoom:20', 'At four.', 15_000)                   # another speaker
        await final('d', 'zoom:20', 'Anyway, lunch.', 30_000)             # long after
        await final('e', 'zoom:20', 'You should let Sparkie track all this.', 32_000)
        await final('f', 'zoom:20', 'Sparkie, what was the insurance figure?', 34_000)  # a finished line before
        self.assertEqual([i['context'][-1]['same_turn'] for i in self.router.inputs[1:]],
                         [True, False, False, True, False])

    async def accept_at(self, ident, text, spoken_at, speaker='zoom:10'):
        await self.agent.human_transcript(dict(text=text, event_id=ident, meeting_id='m', is_final=True,
                                               source='human', speaker_id=speaker, timestamp_ms=spoken_at))
        _, future = await self.router.calls.get()
        await self.settle(future, 'accept')

    async def test_the_rest_of_a_split_request_that_the_reply_never_read_gets_its_own_reply(self):
        # The voice reads transcript lines, not audio: words whose line arrived after the reply was asked for
        # were not in that reply's context, so they are answered rather than dropped as covered.
        await self.accept_at('a', 'Do the math for us...', 10_000)  # answered at once: nobody is talking
        await self.accept_at('b', "What's the total, Sparkie?", 12_000)  # its final words came after the request
        self.assertNotIn('covered_by_reply',
                         [v.get('reason') for k, v in self.events if k == 'zoom_addressed_turns_dropped'])
        await self.finish(self.agent.response_id or 'r1')
        self.assertEqual(self.creates(), 2)

    async def test_a_question_after_a_bare_call_still_gets_its_answer(self):
        await self.accept_at('a', 'Sparkie?', 10_000)
        await self.finish(self.agent.response_id or 'r1')
        await self.activity('started')  # the speaker goes on after the reply was asked for
        await self.activity('stopped')
        await self.accept_at('b', 'Which Friday does that leave us?', 14_000)  # spoken after the reply was asked for
        self.assertEqual(self.creates(), 2)

    async def test_halves_of_a_split_request_waiting_for_the_floor_go_out_as_one(self):
        await self.activity('started', 'zoom:20:1')
        await self.accept_at('a', 'Wait. Sparkie...', 10_000)
        await self.accept_at('b', 'What time is the handoff?', 12_000)
        self.assertEqual(len(self.agent.addressed), 1)
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 1)
        self.assertIn('Sparkie... What time is the handoff?', self.notes()[-1])

    async def test_three_pieces_of_a_split_request_waiting_for_the_floor_go_out_as_one(self):
        await self.activity('started', 'zoom:20:1')
        await self.accept_at('a', 'Wait. Sparkie...', 10_000)
        await self.accept_at('b', 'What time is', 11_000)
        await self.accept_at('c', 'the handoff?', 12_000)
        self.assertEqual(len(self.agent.addressed), 1)
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 1)
        self.assertIn('Sparkie... What time is the handoff?', self.notes()[-1])

    async def test_a_queued_turn_goes_stale_once_the_room_moves_on(self):
        await self.activity('started', 'zoom:20:1')  # no gap in the talk: the reply has to wait
        await self.accept('Sparkie, book Hall A.', 'a')
        for ident in ('b', 'c'):  # two later lines that were not for Sparkie
            await self.transcript(f'Ordinary discussion {ident}.', ident=ident, speaker='zoom:20')
            _, future = await self.router.calls.get()
            await self.settle(future, 'reject')
        self.assertFalse(self.agent.addressed)
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 0)

    async def test_one_line_in_between_keeps_the_queued_turn(self):
        await self.activity('started', 'zoom:20:1')
        await self.accept('Sparkie, book Hall A.', 'a')
        await self.transcript('Good idea.', ident='b', speaker='zoom:20')
        _, future = await self.router.calls.get()
        await self.settle(future, 'reject')
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 1)

    async def test_an_explicit_mute_drops_queued_turns(self):
        await self.activity('started', 'zoom:20:1')
        await self.accept('Sparkie, book Hall A.', 'a')
        self.assertEqual(len(self.agent.addressed), 1)
        await asyncio.wait_for(self.agent.control({'action': 'mute'}), .2)
        self.assertFalse(self.agent.addressed)
        await self.activity('stopped', 'zoom:20:1')
        self.assertEqual(self.creates(), 0)

    async def test_an_open_external_turn_holds_the_reply_until_commit(self):
        await self.accept('Sparkie, book Hall A.', 'a')
        await self.finish('r1')
        self.agent.external_turn = 'ext'
        await self.accept('Sparkie, one more thing.', 'b')
        self.assertEqual(self.creates(), 1)
        self.agent.external_turn = None
        await self.agent._answer_addressed()
        self.assertEqual(self.creates(), 2)

    async def test_noise_candidate_does_not_invalidate_pending_decision(self):
        await self.transcript('Hey Sparkie, reply.')
        _, future = await self.router.calls.get()
        await self.activity('candidate')
        await self.settle(future)
        self.assertEqual(self.creates(), 1)

    async def test_stop_and_manual_unmute_bypass_model_but_stop_server_does_not(self):
        await self.transcript('Sparkie, stop.', ident='stop')
        self.assertTrue(self.router.calls.empty())
        self.assertTrue(self.policy.notifications_paused)
        await self.transcript('Sparkie, stop the server.', ident='task')
        text, future = await self.router.calls.get()
        self.assertEqual(text, 'Sparkie, stop the server.')
        await self.settle(future, 'reject')
        await self.agent.control({'action': 'unmute'})
        await self.transcript('Give me the summary.', ident='manual')
        self.assertTrue(self.router.calls.empty())
        self.assertEqual(self.creates(), 1)

    async def test_reject_or_error_releases_pending_background_result(self):
        job = {'task_id': 'eligible', 'status': 'completed', 'result': 'Verified offline result'}
        self.center.jobs['eligible'] = job
        self.center._save(job)
        self.policy.task_ids.add('eligible')
        for fail in (False, True):
            await self.transcript('Ordinary discussion.', ident=str(fail))
            _, future = await self.router.calls.get()
            self.assertFalse(self.agent.notification_ready())
            (pending,) = self.agent.wake_pending
            if fail:
                future.set_exception(WakeRouterError('timeout'))
                await pending
            else:
                await self.settle(future, 'reject')
            self.assertEqual(self.creates(), 0)
            self.assertTrue(self.agent.notification_ready())
        self.agent.ready.set()
        notifier = asyncio.create_task(self.agent.notify_tasks())
        try:
            async with asyncio.timeout(1):
                while not self.creates():
                    await asyncio.sleep(.01)
            self.assertEqual(job['announcement']['state'], 'offered')
            notes = [m['item']['content'][0]['text'] for m in self.sent if m['type'] == 'conversation.item.create'
                     and m['item'].get('role') == 'system']
            self.assertIn('Nobody has just spoken to you', notes[-1])  # report the result, nothing else
        finally:
            notifier.cancel()
            await asyncio.gather(notifier, return_exceptions=True)

    async def test_router_failure_wakes_on_the_name_anywhere_in_the_turn(self):
        events = []
        emit = self.agent.emit
        self.agent.emit = lambda kind, **fields: (events.append((kind, fields)), emit(kind, **fields))
        for n, text in enumerate(('嗯，总预算五十万，Sparky广告占45%，KOL有多少钱？', 'We sparked a debate about pricing.',
                                   '请检查Sparky2的日志', '请打开my_sparky_report')):
            await self.transcript(text, ident=f'mid{n}')
            _, future = await self.router.calls.get()
            (pending,) = self.agent.wake_pending
            future.set_exception(WakeRouterError('timeout'))
            await pending
            await self.activity('stopped')
        decisions = [f['decision'] for k, f in events if k == 'zoom_wake_decision']
        self.assertEqual(decisions, ['wake', 'ignore', 'ignore', 'ignore'])

    async def test_router_failure_falls_back_to_local_rules_and_warns_when_it_persists(self):
        events = []
        emit = self.agent.emit
        self.agent.emit = lambda kind, **fields: (events.append((kind, fields)), emit(kind, **fields))
        for n in range(3):
            await self.transcript('Hey Sparkie, reply.', ident=f'fail{n}')
            _, future = await self.router.calls.get()
            (pending,) = self.agent.wake_pending
            future.set_exception(WakeRouterError('timeout'))
            await pending
            await self.activity('stopped')
        failures = [f for k, f in events if k == 'zoom_wake_router_failed']
        self.assertEqual([(f['action'], f['error_type'], f['consecutive_failures']) for f in failures],
                         [('local_rules', 'timeout', n) for n in (1, 2, 3)])
        self.assertEqual(len([k for k, _ in events if k == 'zoom_wake_router_degraded']), 1)
        decisions = [f for k, f in events if k == 'zoom_wake_decision']
        self.assertEqual({(f['decision'], f['reason']) for f in decisions}, {('wake', 'local_rules_fallback')})
        # A success resets the count.
        await self.transcript('Sparkie, one more thing.', ident='ok')
        _, future = await self.router.calls.get()
        await self.settle(future, 'reject')
        self.assertEqual(self.agent.wake_failures, 0)

    async def test_shutdown_discards_resistant_pending_accept(self):
        await self.transcript('Hey Sparkie, reply.')
        _, future = await self.router.calls.get()
        closing = asyncio.create_task(self.agent.close_wake_router())
        await asyncio.sleep(0)
        future.set_result('accept')
        await asyncio.wait_for(closing, 1)
        self.assertEqual(self.creates(), 0)
        self.router.close.assert_awaited_once()
        await self.transcript('Hey Sparkie, flushed after shutdown.', ident='late')
        self.assertTrue(self.router.calls.empty())
        self.assertFalse(self.agent.wake_tasks)

    async def test_old_provider_cancellation_does_not_discard_new_human_request(self):
        self.agent.response_id = 'old'
        await self.transcript('Could you help, Sparkie?')
        _, future = await self.router.calls.get()
        await self.agent.handle({'type': 'response.done',
                                 'response': {'id': 'old', 'status': 'cancelled'}})
        await self.settle(future)
        self.assertEqual(self.creates(), 1)
