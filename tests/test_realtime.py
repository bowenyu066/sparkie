import asyncio
import json
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from sparkie.audio import AudioFrame
from sparkie.realtime import RealtimeAgent, session_config
from sparkie.realtime_audio import RealtimeLocalAudio, AudioOutput
from sparkie.task_center import TranscriptLedger, TaskCenter


class TaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_clarification_replaces_queued_task_without_duplicate_or_running_mutation(self):
        release = asyncio.Event()
        seen = []
        class Worker:
            async def run(self, request, snapshot):
                seen.append(request)
                await release.wait()
                return 'done'
        with tempfile.TemporaryDirectory() as directory:
            center = TaskCenter(TranscriptLedger(directory), Worker(), lambda *a, **k: None)
            first = center.submit('create file')['task_id']
            second = center.submit('open website')['task_id']
            await asyncio.sleep(0)
            result = center.update(second, 'open https://bowenyu.com')
            self.assertEqual(result['task_id'], second)
            self.assertEqual(len(center.jobs), 2)
            self.assertEqual(center.update(first, 'different file')['error'], 'task_already_started')
            release.set()
            await asyncio.gather(*center.runners.values())
            self.assertEqual(seen, ['create file', 'open https://bowenyu.com'])
            await center.close()

    async def test_queue_is_immediate_and_snapshot_does_not_clip_or_follow_future_speech(self):
        release = asyncio.Event()
        seen = []
        class Worker:
            async def run(self, request, snapshot):
                seen.append(snapshot)
                await release.wait()
                return 'Verified result'
        with tempfile.TemporaryDirectory() as directory:
            ledger = TranscriptLedger(directory)
            for i in range(75):
                ledger.append({'event_id': str(i), 'text': 'long transcript ' * 30})
            events = []
            center = TaskCenter(ledger, Worker(), lambda kind, **fields: events.append(fields))
            result = center.submit('Compare alternatives')
            self.assertEqual(result['status'], 'queued')
            ledger.append({'event_id': 'new', 'text': 'later speech'})
            await asyncio.sleep(0)
            self.assertEqual(len(seen[0]), 75)
            self.assertNotIn('snapshot', events[-1])
            self.assertEqual(center.status(result['task_id'])['status'], 'running')
            release.set()
            await center.runners[result['task_id']]
            self.assertEqual(center.status(result['task_id'])['result'], 'Verified result')
            notice = center.notifications.get_nowait()
            self.assertEqual(notice['result'], 'Verified result')
            self.assertNotIn('snapshot', notice)
            center._save(center.jobs[result['task_id']])
            self.assertTrue(center.notifications.empty())
            from pathlib import Path
            persisted = json.loads((Path(directory) / 'tasks.json').read_text())
            self.assertNotIn('snapshot', persisted[0], 'tasks.json is rewritten often; it keeps metadata only')
            self.assertEqual(len(json.loads(Path(persisted[0]['snapshot_file']).read_text())), 75)
            await center.close()

    async def test_cancellation_before_worker_starts(self):
        class Worker:
            async def run(self, *args): await asyncio.Event().wait()
        with tempfile.TemporaryDirectory() as directory:
            center = TaskCenter(TranscriptLedger(directory), Worker(), lambda *a, **k: None)
            ids = [center.submit(str(i))['task_id'] for i in range(3)]
            fourth = center.submit('fourth task')
            self.assertEqual(fourth['status'], 'queued')
            ids.append(fourth['task_id'])
            await center.close()
            self.assertTrue(all(center.status(i)['status'] == 'cancelled' for i in ids))


class RealtimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_failure_diagnostics_omit_provider_bodies_and_unknown_codes(self):
        from sparkie.providers import ProviderError, failure_details
        for code, expected in [('server_error', 'server_error'),
                               ('sk-private-secret', 'unknown_provider_error')]:
            with self.assertRaises(ProviderError) as caught:
                await self.agent.handle({'type': 'response.done', 'response': {
                    'id': 'r-' + expected, 'status': 'failed', 'status_details': {
                        'error': {'code': code, 'message': 'private response body'}}}})
            details = failure_details(caught.exception)
            self.assertEqual(details['provider'], 'openai')
            self.assertEqual(details['reason'], 'realtime_response_failed')
            self.assertEqual(details['provider_code'], expected)
            self.assertNotIn('private', json.dumps(details))
        self.assertNotIn('secret', json.dumps(failure_details(RuntimeError('secret'))))

    async def asyncSetUp(self):
        self.events = []
        self.audio = RealtimeLocalAudio(echo_mode='headphones')
        self.audio._loop = asyncio.get_running_loop()
        self.sent = []
        class WS:
            async def send(inner, event): self.sent.append(json.loads(event))
        class Tasks:
            count = 0
            def submit(inner, request): inner.count += 1; return {'task_id': 'id', 'status': 'queued'}
        self.tasks = Tasks()
        self.agent = RealtimeAgent('secret', self.audio, self.tasks, lambda kind, **kw: self.events.append(kind))
        self.agent.ws = WS()

    def speech_request(self, verdicts):
        from sparkie.scout import SpeechRequest
        outcomes = []
        request = SpeechRequest('s1', 'i3', 'Hall B seats 300 and is free on Friday.', 'result', 0,
                                check=lambda: verdicts.pop(0) if len(verdicts) > 1 else verdicts[0],
                                done=lambda status, reason=None: outcomes.append((status, reason)))
        return request, outcomes

    async def test_scout_speech_waits_for_its_check_and_a_free_floor(self):
        request, outcomes = self.speech_request(['wait', None])
        self.assertTrue(self.agent.queue_speech(request))
        await self.agent._scout_speech()  # the scout says not yet
        self.agent.user_speaking = True
        await self.agent._scout_speech()  # someone is talking
        self.assertEqual((self.sent, outcomes), ([], []))
        self.agent.user_speaking = False
        await self.agent._scout_speech()
        self.assertEqual([e['type'] for e in self.sent], ['conversation.item.create', 'response.create'])
        text = self.sent[0]['item']['content'][0]['text']
        self.assertIn('Hall B seats 300', text)
        self.assertIn('remain_silent', text)
        self.assertEqual(self.agent.speech_requests, [])
        self.assertEqual(outcomes, [])  # reported once the room has heard it
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        # One second of its audio played to the end.
        import threading
        from types import SimpleNamespace
        self.audio.outputs['a1'] = SimpleNamespace(item_id='a1', generated=48000, finished=True,
                                                   cancelled=threading.Event(), played_ms=lambda now=None: 1000)
        self.agent.answering['items'].add('a1')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r', 'status': 'completed'}})
        self.assertEqual(outcomes, [('handed_to_voice', None)])

    async def test_a_yes_to_the_scouts_offer_does_not_start_the_work_twice(self):
        async def call(arguments, call_id):
            await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                     'call_id': call_id, 'name': 'delegate_task', 'arguments': arguments})
        self.agent.offer_accepted('i1', 'Find the turn-gap study')
        await call('{"request": "find the turn-gap study"}', 'c1')
        self.assertEqual(self.tasks.count, 0)
        self.assertIn('already_started', json.dumps(self.sent))
        self.assertIn('Find the turn-gap study', json.dumps(self.sent))  # so a different request can be sent again
        await call('{"request": "something else"}', 'c2')  # only once
        self.assertEqual(self.tasks.count, 1)

    async def test_a_hand_off_well_after_the_yes_is_a_new_request(self):
        self.agent.offer_accepted('i1', 'Find the turn-gap study')
        title, since = self.agent.accepted_offer
        self.agent.accepted_offer = (title, since - 7)
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                 'call_id': 'c1', 'name': 'delegate_task', 'arguments': '{"request": "check X"}'})
        self.assertEqual(self.tasks.count, 1)

    async def test_scout_speech_the_voice_chose_not_to_say_is_not_delivered(self):
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r', 'status': 'completed'}})
        self.assertEqual(outcomes, [('not_delivered', 'voice_chose_silence')])

    def cued_request(self):
        request, outcomes = self.speech_request([None])
        request.cue, request.cued = 'the presenter says they do not remember who measured it', True
        return request, outcomes

    async def test_a_plan_released_by_its_cue_is_said_after_a_short_pause(self):
        # Its moment was just confirmed; the voice declined such an offer in 2 of 6 live runs (2026-12-09).
        request, outcomes = self.cued_request()
        self.agent.queue_speech(request)
        self.agent.last_user_stop = time.monotonic() - 0.4
        await self.agent._scout_speech()
        text = self.sent[0]['item']['content'][0]['text']
        self.assertIn('Hall B seats 300', text)
        self.assertNotIn('no longer fits', text)
        uncued, _ = self.speech_request([None])
        self.agent.queue_speech(uncued)
        self.agent.response_id = self.agent.response_pending = None
        self.agent.answering, self.sent = None, []
        await self.agent._scout_speech()
        self.assertEqual(self.sent, [], 'an unprompted remark still waits 0.75 s')

    async def test_a_cued_plan_is_not_dropped_by_remain_silent(self):
        request, outcomes = self.cued_request()
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                 'call_id': 'c', 'name': 'remain_silent', 'arguments': '{}'})
        self.assertIn('say_it_now', self.sent[-1]['item']['output'])
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r', 'status': 'completed'}})
        self.assertEqual(self.sent[-1]['type'], 'response.create', 'asked again, to say it')
        self.assertEqual(outcomes, [])

    async def test_a_lead_in_then_silence_is_not_delivered(self):
        # Live 2026-12-09: "Quick thought here while you keep talking." then remain_silent counted as said.
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        import threading
        from types import SimpleNamespace
        self.audio.outputs['a1'] = SimpleNamespace(item_id='a1', generated=48000, finished=True,
                                                   cancelled=threading.Event(), played_ms=lambda now=None: 1000)
        self.agent.answering['items'].add('a1')  # the lead-in played in full
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                 'call_id': 'c', 'name': 'remain_silent', 'arguments': '{}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r', 'status': 'completed'}})
        self.assertEqual(outcomes, [('not_delivered', 'voice_chose_silence')])

    async def test_planner_speech_cannot_start_work(self):
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                 'call_id': 'c', 'name': 'delegate_task', 'arguments': '{"request": "book it"}'})
        self.assertEqual(self.tasks.count, 0)
        self.assertIn('not_allowed', self.sent[-1]['item']['output'])

    async def test_planner_speech_tool_follow_up_gets_no_reminder_to_speak(self):
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                 'call_id': 'c', 'name': 'list_artifacts', 'arguments': '{}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r', 'status': 'completed'}})
        notes = [m['item']['content'][0]['text'] for m in self.sent if m['type'] == 'conversation.item.create'
                 and m['item'].get('role') == 'system']
        self.assertFalse([n for n in notes if n.startswith(('Nothing has been said', 'You already said'))])

    async def test_no_unprompted_speech_while_a_sound_onset_awaits_confirmation(self):
        import time
        self.agent.candidate_until = time.monotonic() + 5
        self.assertFalse(self.agent.notification_ready())
        self.agent.candidate_until = float('-inf')
        self.assertTrue(self.agent.notification_ready())

    async def test_a_mute_after_the_room_heard_the_message_still_counts_it_as_said(self):
        import threading
        from types import SimpleNamespace
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        self.audio.outputs['a1'] = SimpleNamespace(item_id='a1', generated=96000, finished=False,
                                                   cancelled=threading.Event(), played_ms=lambda now=None: 1500)
        self.agent.answering['items'].add('a1')
        self.agent.invalidate_wake()
        self.assertEqual(outcomes, [('handed_to_voice', None)])

    async def test_scout_speech_gets_its_own_delivery_context(self):
        self.agent.recovery['old'] = {'item_id': 'old', 'text': 'An interrupted draft.'}
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        notes = [m['item']['content'][0]['text'] for m in self.sent if m['type'] == 'conversation.item.create']
        self.assertIn('say only what the planner asked you to say', notes[-1])
        self.assertNotIn('latest human turn', notes[-1])

    async def test_scout_speech_cut_before_the_room_heard_it_goes_back_to_the_scout(self):
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        await self.agent.interrupt()
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r', 'status': 'cancelled'}})
        self.assertEqual(outcomes, [('not_delivered', 'cut_off')])

    async def test_scout_rechecks_ownership_before_releasing_held_audio(self):
        import base64
        self.agent.hold_preambles = True
        verdicts = [None]
        request, outcomes = self.speech_request(verdicts)
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'dispatch'}})
        item = {'response_id': 'dispatch', 'item_id': 'held-result'}
        await self.agent.handle({'type': 'response.output_audio.delta', **item,
                                 'delta': base64.b64encode(b'\x01\x00' * 2400).decode()})
        self.assertIn('held-result', self.agent.held)
        verdicts[0] = 'item_owned_by_person'
        await self.agent.handle({'type': 'response.output_audio_transcript.done', **item,
                                 'transcript': 'Hall B seats 300 and is free on Friday.'})
        self.assertNotIn('held-result', self.audio.outputs)
        self.assertNotIn('assistant_transcript', self.events)
        self.assertEqual(outcomes, [('not_delivered', 'item_owned_by_person')])

    async def test_scout_speech_that_must_wait_at_its_first_audio_goes_back_in_the_queue(self):
        import base64
        self.agent.hold_preambles = True
        verdicts = [None]
        request, outcomes = self.speech_request(verdicts)
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'dispatch'}})
        item = {'response_id': 'dispatch', 'item_id': 'held-result'}
        await self.agent.handle({'type': 'response.output_audio.delta', **item,
                                 'delta': base64.b64encode(b'\x01\x00' * 2400).decode()})
        verdicts[0] = 'wait'  # a new line the checks have not judged yet
        await self.agent.handle({'type': 'response.output_audio_transcript.done', **item,
                                 'transcript': 'Hall B seats 300 and is free on Friday.'})
        self.assertNotIn('held-result', self.audio.outputs)
        self.assertEqual(outcomes, [], 'not settled: the plan may still go ahead')
        self.assertEqual(self.agent.speech_requests, [request])

    async def test_scout_speech_that_fails_its_check_is_dropped_unspoken(self):
        request, outcomes = self.speech_request(['item_owned_by_person'])
        self.agent.queue_speech(request)
        await self.agent._scout_speech()
        self.assertEqual((self.sent, outcomes), ([], [('not_delivered', 'item_owned_by_person')]))
        request, outcomes = self.speech_request([None])
        self.agent.queue_speech(request)
        self.agent.withdraw_speech('s1')
        await self.agent._scout_speech()
        self.assertEqual((self.sent, outcomes), ([], []))

    async def test_delegate_asks_for_accounts_only_when_the_voice_says_so(self):
        calls = []
        class Tasks:
            def submit(inner, request, **kwargs):
                calls.append((request, kwargs)); return {'task_id': f't{len(calls)}', 'status': 'queued'}
        self.agent.tasks = Tasks()
        for n, arguments in enumerate(('{"request":"inbox","artifact_title":"Inbox","needs_accounts":true}',
                                       '{"request":"weather","needs_accounts":false}', '{"request":"news"}')):
            await self.agent.handle({'type': 'response.created', 'response': {'id': f'r{n}'}})
            await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': f'r{n}',
                                     'call_id': f'c{n}', 'name': 'delegate_task', 'arguments': arguments})
        self.assertEqual(calls, [('inbox', {'artifact_title': 'Inbox', 'accounts': True}),
                                 ('weather', {}), ('news', {})])
        # A malformed flag never starts a worker without the access the voice meant.
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'rx'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'rx',
                                 'call_id': 'cx', 'name': 'delegate_task',
                                 'arguments': '{"request":"inbox","needs_accounts":"true"}'})
        self.assertEqual(len(calls), 3)
        self.assertIn('invalid_arguments', self.sent[-1]['item']['output'])
        from sparkie.realtime import TOOLS
        schema = next(t for t in TOOLS if t['name'] == 'delegate_task')
        self.assertEqual(schema['parameters']['properties']['needs_accounts']['type'], 'boolean')
        self.assertNotIn('needs_accounts', schema['parameters']['required'])
        flag = schema['parameters']['properties']['needs_accounts']['description']
        for reach in ('screen', 'open apps or windows', 'local files', 'browser', 'checking whether you can see or reach'):
            self.assertIn(reach, flag)

    async def test_an_interim_report_read_through_task_status_is_not_announced_again(self):
        offered = []
        class Tasks:
            def __init__(inner):
                inner.job = {'task_id': 't1', 'status': 'running', 'interim': 'About 200, an estimate.',
                             'announcement': {'state': 'pending', 'attempt': 0, 'interim': True}}
            def status(inner, task_id):
                return dict(inner.job)
            def pending_announcements(inner):
                return []
            def offer_announcements(inner, ids):
                offered.extend(ids)
                inner.job['announcement'] = {'state': 'offered', 'attempt': 1, 'interim': True}
                return [{'task_id': i, 'attempt': 1} for i in ids]
        self.agent.tasks = Tasks()
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        call = {'type': 'response.function_call_arguments.done', 'response_id': 'r', 'call_id': 'c',
                'name': 'task_status', 'arguments': '{"task_id":"t1"}'}
        await self.agent.handle(call)
        self.assertEqual(offered, ['t1'])
        self.assertEqual(self.agent.pending_offers, [{'task_id': 't1', 'attempt': 1}], 'an interrupted answer defers it')
        self.assertIn('About 200, an estimate.', self.sent[-1]['item']['output'])
        # A final result, or a report already handed over, is left to the normal announcement.
        await self.agent.handle({**call, 'call_id': 'c2'})
        self.agent.tasks.job.update(status='completed', announcement={'state': 'pending', 'attempt': 1})
        await self.agent.handle({**call, 'call_id': 'c3'})
        self.assertEqual(offered, ['t1'])

    async def test_tool_returns_without_waiting_for_worker_and_continues_once(self):
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        event = {'type': 'response.function_call_arguments.done', 'response_id': 'r', 'call_id': 'c',
                 'name': 'delegate_task', 'arguments': '{"request":"analyze"}'}
        await self.agent.handle(event)
        await self.agent.handle(event)
        self.assertEqual(self.tasks.count, 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]['item']['type'], 'function_call_output')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r', 'status': 'completed'}})
        self.assertEqual(self.sent[-1]['type'], 'response.create')

    async def test_interrupt_truncates_played_audio_and_ignores_late_chunks(self):
        import base64
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'r'}})
        delta = {'type': 'response.output_audio.delta', 'response_id': 'r', 'item_id': 'i',
                 'delta': base64.b64encode(b'\1\0' * 2400).decode()}
        await self.agent.handle(delta)
        await self.agent.interrupt()
        self.assertEqual(self.sent[-1]['type'], 'conversation.item.truncate')
        self.assertEqual(self.sent[-1]['audio_end_ms'], 0)
        await self.agent.handle(delta)
        self.assertEqual(self.audio.output.generated, 4800)
        self.assertTrue(self.audio.output.cancelled.is_set())
        self.assertTrue(self.audio.output.chunks.empty())
        self.assertFalse(self.audio.output.pending)
        self.assertFalse(self.audio.waiting_outputs)

    async def test_stream_callback_joins_chunks_without_padding_between_deltas(self):
        self.audio.append_output('i', b'\1\0' * 2)
        self.audio.append_output('i', b'\2\0' * 3)
        self.audio.finish_output('i')
        output = bytearray(12)
        timing = SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=0, currentTime=0)
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        self.audio._callback(bytes(12), output, 6, timing, status)
        self.assertEqual(output, b'\1\0' * 2 + b'\2\0' * 3 + b'\0\0')
        self.assertEqual(self.audio.output.scheduled, 10)
        self.assertEqual(self.audio.gated_samples, 0)

    async def test_played_time_excludes_underrun_and_future_dac_blocks(self):
        output = AudioOutput('i')
        output.blocks = [(10, 4800), (11, 4800)]
        self.assertEqual(output.played_ms(10.5), 100)
        self.assertEqual(output.played_ms(11.05), 150)

    async def test_server_vad_and_native_audio_are_configured(self):
        config = session_config('gpt-realtime-2.1')['session']
        self.assertEqual(config['audio']['input']['format']['rate'], 24000)
        self.assertTrue(config['audio']['input']['turn_detection']['interrupt_response'])

    async def test_connection_selects_meeting_context_only_with_output_policy(self):
        from contextlib import asynccontextmanager
        from sparkie.providers import ProviderError

        class WS:
            async def send(inner, event):
                self.sent.append(json.loads(event))

            async def __aiter__(inner):
                for event in ():
                    yield event

        @asynccontextmanager
        async def connector(*args, **kwargs):
            yield WS()

        self.agent.connector = connector
        for meeting in (False, True):
            with self.subTest(meeting=meeting):
                self.sent.clear()
                self.agent.output_policy = object() if meeting else None
                with self.assertRaises(ProviderError):
                    await self.agent._run()
                config = self.sent[0]['session']
                self.assertEqual(config['instructions'], session_config(
                    self.agent.model, meeting_mode=meeting)['session']['instructions'])
                self.assertEqual(config['audio']['input']['turn_detection']['interrupt_response'],
                                 not meeting)
        self.assertNotEqual(session_config(self.agent.model),
                            session_config(self.agent.model, meeting_mode=True))

    async def test_next_output_does_not_overwrite_unplayed_previous_audio(self):
        self.audio.append_output('first', b'\1\0' * 2)
        self.audio.finish_output('first')
        self.audio.append_output('second', b'\2\0' * 2)
        self.audio.finish_output('second')
        timing = SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=0, currentTime=0)
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        output = bytearray(4)
        self.audio._callback(bytes(4), output, 2, timing, status)
        self.assertEqual(output, b'\1\0' * 2)
        self.audio._callback(bytes(4), output, 2, timing, status)
        self.assertEqual(output, b'\2\0' * 2)

    async def test_speaker_gate_blocks_echo_during_stream_gaps_and_tail_then_resumes(self):
        from unittest.mock import patch
        self.audio.echo_mode = 'speaker'
        timing = SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=0, currentTime=0)
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        echo = b'\x40\x1f' * 240  # Speaker sound picked up by the microphone.
        self.audio.append_output('reply', echo)
        output = bytearray(len(echo))
        with patch('sparkie.realtime_audio.time.monotonic', return_value=100):
            self.audio._callback(echo, output, 240, timing, status)
        self.assertEqual(bytes(output), echo)
        self.assertEqual(self.audio._queue.get_nowait().pcm, bytes(len(echo)))
        # No next packet yet, but generation is still active: gate must stay closed.
        with patch('sparkie.realtime_audio.time.monotonic', return_value=100.2):
            self.audio._callback(echo, output, 240, timing, status)
        self.assertEqual(self.audio._queue.get_nowait().pcm, bytes(len(echo)))
        self.audio.finish_output('reply')
        # Room/speaker tail after final output is protected too.
        with patch('sparkie.realtime_audio.time.monotonic', return_value=100.4):
            self.audio._callback(echo, output, 240, timing, status)
        self.assertEqual(self.audio._queue.get_nowait().pcm, bytes(len(echo)))
        with patch('sparkie.realtime_audio.time.monotonic', return_value=100.7):
            self.audio._callback(echo, output, 240, timing, status)
        self.assertEqual(self.audio._queue.get_nowait().pcm, echo)
        self.assertEqual(self.audio.gated_samples, 720)

    async def test_headphones_intentionally_keep_microphone_open_for_barge_in(self):
        timing = SimpleNamespace(inputBufferAdcTime=0, outputBufferDacTime=0, currentTime=0)
        status = SimpleNamespace(input_overflow=False, output_underflow=False)
        speech = b'\x40\x1f' * 240
        self.audio.append_output('reply', speech)
        self.audio._callback(speech, bytearray(len(speech)), 240, timing, status)
        self.assertEqual(self.audio._queue.get_nowait().pcm, speech)
        self.assertEqual(self.audio.gated_samples, 0)

    async def test_pending_continuation_prevents_duplicate_response_and_overlap_is_recoverable(self):
        await self.agent.request_response()
        await self.agent.request_response()
        self.assertEqual(sum(e['type']=='response.create' for e in self.sent),1)
        await self.agent.handle({'type':'error','error':{'code':'conversation_already_has_active_response'}})
        self.assertIn('response_overlap',self.events)
        await self.agent.handle({'type':'input_audio_buffer.speech_started'})
        await self.agent.request_response()
        self.assertEqual(sum(e['type']=='response.create' for e in self.sent),1)

    async def test_completion_wakes_idle_frontend_once_after_speech_and_playback(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tasks = TaskCenter(TranscriptLedger(directory.name), None, lambda *a, **k: None)
        self.agent.tasks = self.tasks
        self.agent.ready.set()
        self.agent.user_speaking = True
        self.audio.append_output('playing', b'\1\0' * 480)
        self.tasks.jobs['done'] = {'task_id': 'done', 'status': 'completed', 'result': '42'}
        self.tasks._save(self.tasks.jobs['done'])
        notifier = asyncio.create_task(self.agent.notify_tasks())
        try:
            await asyncio.sleep(.12)
            self.assertEqual(self.sent, [])
            self.agent.user_speaking = False
            await asyncio.sleep(.12)
            self.assertEqual(self.sent, [])
            await self.audio.stop_speaking()
            await asyncio.sleep(.12)
            self.assertEqual([e['type'] for e in self.sent], ['conversation.item.create', 'response.create'])
            self.assertIn('42', self.sent[0]['item']['content'][0]['text'])
            await asyncio.sleep(.12)
            self.assertEqual(len(self.sent), 2)
        finally:
            notifier.cancel()
            await asyncio.gather(notifier, return_exceptions=True)

    async def test_remain_silent_does_not_trigger_spoken_continuation(self):
        await self.agent.handle({'type': 'response.created', 'response': {'id': 'silent'}})
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'silent',
                                 'call_id': 'choice', 'name': 'remain_silent', 'arguments': '{}'})
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'silent', 'status': 'completed'}})
        self.assertEqual([e['type'] for e in self.sent], ['conversation.item.create'])
        self.assertIn('realtime_silent', self.events)


class AnnouncementBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_is_bounded_and_results_are_truncated(self):
        from sparkie import realtime
        jobs = [{'task_id': f't{n}', 'result': 'x' * 5000 if n == 0 else 'short',
                 'announcement': {'state': 'pending', 'attempt': 0}} for n in range(5)]
        agent = realtime.RealtimeAgent.__new__(realtime.RealtimeAgent)
        agent.recovery, agent.announce_only, agent.pending_offers, agent.output_policy = {}, None, [], None
        agent.supplied_drafts = {}
        offered, sent = [], []
        agent.tasks = type('Tasks', (), {
            'pending_announcements': lambda self: jobs,
            'offer_announcements': lambda self, ids: offered.extend(ids) or [{'task_id': i, 'attempt': 1} for i in ids]})()
        agent.emit = lambda *a, **k: None
        async def send(event):
            sent.append(event)
        agent.send = send
        await agent.supply_semantics()
        self.assertEqual(offered, ['t0', 't1', 't2'], 'the rest stay pending for the next turn')
        text = sent[0]['item']['content'][0]['text']
        self.assertIn('[truncated; the full result is on the board]', text)
        self.assertNotIn('x' * 4001, text)
        offered.clear()
        agent.announce_only = {'t3'}
        await agent.supply_semantics()
        self.assertEqual(offered, ['t3'])
        self.assertIsNone(agent.announce_only)

    async def test_an_interim_report_is_handed_to_the_voice_as_work_in_progress(self):
        from sparkie import realtime
        job = {'task_id': 't0', 'status': 'running', 'interim': 'About 2,000 yuan, an estimate.', 'interim_news': True,
               'interim_reports': [{'text': 'About 2,000 yuan, an estimate.', 'offered': False, 'news': True}],
               'announcement': {'state': 'pending', 'attempt': 0, 'interim': True}}
        agent = realtime.RealtimeAgent.__new__(realtime.RealtimeAgent)
        agent.recovery, agent.announce_only, agent.pending_offers, agent.output_policy = {}, None, [], None
        agent.supplied_drafts = {}
        sent = []
        agent.tasks = type('Tasks', (), {
            'pending_announcements': lambda self: [job],
            'offer_announcements': lambda self, ids: [{'task_id': i, 'attempt': 1} for i in ids]})()
        agent.emit = lambda *a, **k: None
        async def send(event):
            sent.append(event)
        agent.send = send
        await agent.supply_semantics()
        text = sent[0]['item']['content'][0]['text']
        self.assertIn('An entry whose status is running is an interim report from work still in progress', text)
        self.assertIn('About 2,000 yuan, an estimate.', text)
        self.assertEqual(agent.pending_offers, [{'task_id': 't0', 'attempt': 1}])
        self.assertIn('wakes you with interim reports', json.dumps(realtime.session_config('m')))
