"""Zoom-only mute MVP: fake bridge/WS/worker, no external services."""
import asyncio
import base64
import json
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sparkie.audio import AudioFrame
from sparkie.browser_audio import BrowserAudio
from sparkie.realtime import RealtimeAgent
from sparkie.realtime_zoom_audio import RealtimeZoomAudio
from sparkie.task_center import TaskCenter, TranscriptLedger
from sparkie.zoom_output import ZoomOutputPolicy
from test_semantic_interruption import Bridge


class ZoomOutputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.events, self.sent = [], []
        self.emit = lambda k, **v: self.events.append((k, v))
        self.bridge = Bridge()
        self.audio = RealtimeZoomAudio(self.bridge, on_event=self.emit)
        self.policy = ZoomOutputPolicy(self.audio, self.emit)
        self.worker_release = asyncio.Event()
        release = self.worker_release
        class Worker:
            async def run(self, *args):
                await release.wait()
                return 'Verified offline result'
        self.center = TaskCenter(TranscriptLedger(self.temp.name), Worker(), self.emit)
        self.agent = RealtimeAgent('unused', self.audio, self.center, self.emit, output_policy=self.policy)
        # Playback tests send audio without its words; PreambleHoldTests cover the opener hold.
        self.agent.hold_preambles = False
        async def send(message): self.sent.append(json.loads(message))
        self.agent.ws = SimpleNamespace(send=send)
        await self.audio.join()
        self.addAsyncCleanup(self.audio.leave)
        self.addAsyncCleanup(self.center.close)

    async def transcript(self, text, ident='t', **kwargs):
        await self.agent.human_transcript(dict(text=text, event_id=ident, meeting_id='meeting',
                                              is_final=True, source='human', **kwargs))

    async def created(self, rid):
        await self.agent.handle({'type': 'response.created', 'response': {'id': rid}})

    async def done(self, rid):
        await self.agent.handle({'type': 'response.done', 'response': {'id': rid, 'status': 'completed'}})

    async def delta(self, rid, item, pcm=bytes(9600)):
        await self.agent.handle({'type': 'response.output_audio.delta', 'response_id': rid,
                                 'item_id': item, 'delta': base64.b64encode(pcm).decode()})

    async def finish(self, rid, item):
        await self.agent.handle({'type': 'response.output_audio.done', 'response_id': rid, 'item_id': item})

    async def drain(self, item):
        async with asyncio.timeout(1):
            while not self.audio.outputs[item].drained:
                await asyncio.sleep(0)

    async def test_muted_input_continues_and_unexpected_audio_is_unheard(self):
        await self.agent.append(AudioFrame(0, bytes([1, 0]) * 240, 24000))
        self.assertTrue(any(base64.b64decode(self.sent[-1]['audio'])))
        await self.agent.handle({'type': 'input_audio_buffer.committed', 'item_id': 'human'})
        await self.transcript('We should discuss architecture')
        self.assertFalse(any(m['type'] == 'response.create' for m in self.sent))
        self.audio.append_output('direct-bypass', bytes(9600))
        await self.created('unexpected')
        await self.delta('unexpected', 'muted')
        await self.agent.handle({'type': 'response.output_audio_transcript.done', 'response_id': 'unexpected',
                                 'item_id': 'muted', 'transcript': 'Unheard draft'})
        await self.finish('unexpected', 'muted')
        await self.done('unexpected')
        self.assertFalse(self.audio.outputs)
        self.assertEqual(self.bridge.packets, [])
        self.assertTrue(any(m['type'] == 'conversation.item.truncate' and m['audio_end_ms'] == 0 for m in self.sent))
        self.assertEqual(self.agent.recovery['muted']['delivery_confirmed'], False)

    async def test_live_zh_final_groups_prior_sentence_and_compact_greeting(self):
        # 211322 live failure: unrelated sentence + full stop + hellosparkie。
        # Preserve only the observed wake spelling/boundary, not meeting content.
        await self.agent.handle({'type': 'input_audio_buffer.committed', 'item_id': 'human'})
        await self.transcript('Discussion ended。hellosparkie。', ident='live-equivalent')
        self.assertEqual(sum(m['type'] == 'response.create' for m in self.sent), 1)
        request = next(m['item']['content'][0]['text'] for m in self.sent
                       if m['type'] == 'conversation.item.create' and m['item']['role'] == 'user')
        self.assertEqual(request, 'hello sparkie。')
        await self.created('answer')
        self.bridge.release.set()
        await self.delta('answer', 'spoken')
        await self.finish('answer', 'spoken')
        await self.done('answer')
        await self.drain('spoken')
        self.assertTrue(self.bridge.packets)
        self.assertIsNone(self.policy.chain)
        self.assertTrue(any(k == 'zoom_response_requested' for k, _ in self.events))
        self.assertTrue(any(k == 'zoom_wake_decision' and v['compact_greeting_normalized']
                            and v['sentence_index'] == 1 for k, v in self.events))

    async def test_sentence_wake_is_exact_and_diagnostics_do_not_copy_text(self):
        for text in ('Can you hear me？', 'We are discussing hellosparkie。', 'Discussion, Sparkie is useful',
                     'hellosparkieish', 'Hello, unrelated name', 'private-secret。ordinary discussion'):
            self.assertEqual(self.policy.decision(text), 'ignore')
        for text in ('HelloSparkie。', 'Discussion ended。 Hello Sparkie，answer the question。',
                     'Finished. HEY SPARKY，answer the question', 'Hi, it is Sparky'):
            self.assertEqual(self.policy.decision(text), 'wake')
        self.assertEqual(self.policy.decision('Discussion ended。hellosparkie，stop'), 'mute')
        self.assertEqual(self.policy.decision('Sparkie，answer。Sparkie，stop'), 'mute')
        await self.transcript('private-secret unrelated discussion')
        self.assertTrue(any(k == 'zoom_response_not_requested' and v['reason'] == 'wake_rejected'
                            for k, v in self.events))
        self.assertNotIn('private-secret', json.dumps(self.events))
        self.assertFalse(any(m['type'] == 'response.create' for m in self.sent))

    async def test_grouped_wake_duplicate_and_late_commit_do_not_request_twice(self):
        await self.transcript('Discussion ended。hellosparkie。', ident='same')
        await self.transcript('Discussion ended。hellosparkie。', ident='same')
        await self.agent.handle({'type': 'input_audio_buffer.committed', 'item_id': 'late'})
        self.assertEqual(sum(m['type'] == 'response.create' for m in self.sent), 1)
        self.assertEqual(sum(k == 'zoom_wake_decision' for k, _ in self.events), 1)

    async def test_delegated_actions_keep_provenance_and_pending_delivery(self):
        await self.transcript('Hey Sparkie, create a file and open the requested page')
        await self.created('actions')
        self.center.worker = SimpleNamespace(run=AsyncMock(return_value='Verified worker result'))
        for index, request in enumerate(('Create a desktop file', 'Open https://example.com')):
            await self.agent.handle({'type': 'response.function_call_arguments.done',
                'response_id': 'actions', 'call_id': str(index), 'name': 'delegate_task',
                'arguments': json.dumps({'request': request})})
        await asyncio.gather(*self.center.runners.values())
        ids = list(self.center.jobs)
        self.assertEqual(set(ids), self.policy.task_ids)
        self.assertEqual([j['task_id'] for j in self.agent.pending_announcements()], ids)
        persisted = json.loads((self.center.ledger.directory / 'tasks.json').read_text())
        self.assertTrue(all(j['zoom_output_origin'] == 'addressed_turn' for j in persisted))
        offers = self.center.offer_announcements(ids)
        self.center.confirm_announcement(**offers[0])
        self.center.defer_announcements(offers)
        self.assertEqual([j['task_id'] for j in self.agent.pending_announcements()], ids[1:])

    async def test_wake_long_reply_continuation_and_auto_close(self):
        await self.transcript('Hey Sparkie, explain in detail')
        await self.created('one')
        self.bridge.release.set()
        await self.delta('one', 'a')
        await self.finish('one', 'a')
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'one',
                                 'call_id': 'c', 'name': 'task_status', 'arguments': '{"task_id":"missing"}'})
        await self.done('one')
        self.assertIsNotNone(self.policy.chain)
        await self.created('two')
        # More than 120 seconds cumulatively, in short drained batches. No wall-clock wait.
        for _ in range(130):
            await self.delta('two', 'long', bytes(48000))
            async with asyncio.timeout(1):
                while self.audio.buffered >= self.audio.PACKET_BYTES or self.audio.play_task:
                    await asyncio.sleep(0)
        await self.finish('two', 'long')
        await self.done('two')
        await self.drain('long')
        self.assertGreater(self.audio.outputs['long'].generated, 48000 * 120)
        self.assertIsNone(self.policy.chain)
        self.assertEqual(self.agent.cancelled, set())
        count = len(self.bridge.packets)
        await self.delta('two', 'late')
        self.assertNotIn('late', self.audio.outputs)
        self.assertEqual(len(self.bridge.packets), count)

    async def test_manual_mute_clears_all_and_unmute_only_arms_next_turn(self):
        await self.transcript('Hi Sparky, explain')
        await self.created('r')
        await self.delta('r', 'playing')
        await self.delta('r', 'queued')
        await asyncio.wait_for(self.bridge.entered.wait(), .5)
        await self.agent.control({'action': 'mute'})
        self.assertEqual(self.audio.buffered, 0)
        self.assertFalse(self.audio.waiting)
        self.assertEqual(self.bridge.cancelled, 1)
        await self.agent.control({'action': 'unmute'})
        await self.delta('r', 'stale')
        self.assertNotIn('stale', self.audio.outputs)
        await self.done('r')
        self.assertIsNone(self.policy.chain)
        await self.transcript('Now explain the alternative', 'next')
        self.assertIsNotNone(self.policy.chain)
        self.assertEqual(sum(m['type'] == 'response.create' for m in self.sent), 2)

    async def test_task_provenance_notification_and_dismissal_preserve_jobs(self):
        unrelated = self.center.submit('unrelated task')['task_id']
        await self.transcript('Sparkie, research this')
        await self.created('r')
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                 'call_id': 'delegate', 'name': 'delegate_task', 'arguments': '{"request":"research"}'})
        owned = next(t for t in self.center.jobs if t != unrelated)
        self.assertIn(owned, self.policy.task_ids)
        self.assertEqual(self.center.jobs[owned]['zoom_output_origin'], 'addressed_turn')
        await self.done('r')
        await self.created('ack')
        await self.done('ack')
        self.worker_release.set()
        await asyncio.gather(*self.center.runners.values())
        self.agent.last_user_stop = 0
        self.agent.ready.set()
        notifier = asyncio.create_task(self.agent.notify_tasks())
        try:
            async with asyncio.timeout(.5):
                while not self.agent.response_pending:
                    await asyncio.sleep(0)
            await self.created('notice')
            self.assertEqual([o['task_id'] for o in self.agent.response_offers['notice']], [owned])
            self.assertEqual(self.center.status(unrelated)['announcement']['state'], 'pending')
            await self.delta('notice', 'result')
            await self.transcript('Sparkie, stop', 'stop')
            self.assertIsNone(self.policy.chain)
            self.assertEqual(self.center.status(owned)['announcement']['state'], 'pending')
            self.assertTrue(all(j['status'] == 'completed' for j in self.center.jobs.values()))
            self.assertTrue(self.policy.notifications_paused)
        finally:
            notifier.cancel()
            await asyncio.gather(notifier, return_exceptions=True)

    async def test_late_created_and_vad_cannot_steal_new_wake(self):
        await self.transcript('Sparkie, first', 'first')
        await self.agent.control({'action': 'mute'})
        await self.transcript('Sparkie, second', 'second')
        await self.created('old')
        await self.delta('old', 'old-audio')
        self.assertNotIn('old-audio', self.audio.outputs)
        await self.done('old')
        await self.created('new')
        await self.agent.handle({'type': 'input_audio_buffer.speech_started', 'item_id': 'late-vad'})
        await self.agent.handle({'type': 'input_audio_buffer.committed', 'item_id': 'late-vad'})
        await self.delta('new', 'new-audio')
        self.assertIn('new-audio', self.audio.outputs)
        self.assertEqual(sum(m['type'] == 'response.create' for m in self.sent), 2)
        await self.transcript('Sparkie, second', 'second')
        self.assertNotIn('new', self.agent.cancelled)

    async def test_wake_rules_external_controls_restart_and_browser_scope(self):
        for text in ('Hey Sparkie, hello', 'Hi Sparky', 'Sparkie explain this'):
            self.assertEqual(self.policy.decision(text), 'wake')
        for text in ('Sparkie, stop', 'never mind', 'never mind'):
            self.assertEqual(self.policy.decision(text), 'mute')
        self.assertEqual(self.policy.decision('We discussed Sparkie yesterday'), 'ignore')
        await self.agent.control({'action': 'human_turn', 'source': 'human', 'turn_id': 'external', 'phase': 'start'})
        await self.agent.control({'action': 'human_turn', 'source': 'human', 'turn_id': 'external', 'phase': 'commit',
                                  'text': 'Hey Sparkie, answer'})
        self.assertIsNotNone(self.policy.chain)
        restarted = ZoomOutputPolicy(RealtimeZoomAudio(Bridge(), on_event=self.emit), self.emit)
        self.assertIsNone(restarted.chain)
        browser = BrowserAudio(max_seconds=10, on_event=self.emit)
        agent = RealtimeAgent('unused', browser, self.center, self.emit)
        agent.ws = self.agent.ws
        await agent.handle({'type': 'input_audio_buffer.committed', 'item_id': 'ordinary'})
        self.assertTrue(agent.response_pending)
        with self.assertRaises(ValueError):
            await agent.control({'action': 'mute'})

    async def test_generation_done_waits_for_actual_queue_drain(self):
        await self.transcript('Hello Sparkie, respond')
        await self.created('r')
        await self.delta('r', 'queued')
        await self.finish('r', 'queued')
        await asyncio.wait_for(self.bridge.entered.wait(), .5)
        await self.done('r')
        self.assertIsNotNone(self.policy.chain)
        self.bridge.release.set()
        await self.drain('queued')
        self.assertIsNone(self.policy.chain)
        self.assertFalse(self.policy.notifications_paused)

    async def test_muting_does_not_cancel_running_worker_or_accept_bot_wake(self):
        task_id = self.center.submit('keep working')['task_id']
        await asyncio.sleep(0)
        await self.agent.human_transcript({'source': 'bot', 'is_final': True, 'event_id': 'bot',
                                           'text': 'Hey Sparkie, speak'})
        await self.agent.human_transcript({'source': 'human', 'is_final': False, 'event_id': 'partial',
                                           'text': 'Hey Sparkie, speak'})
        self.assertIsNone(self.policy.chain)
        await self.agent.control({'action': 'mute'})
        self.assertFalse(self.center.runners[task_id].done())
        self.worker_release.set()
        await self.center.runners[task_id]
        self.assertEqual(self.center.status(task_id)['status'], 'completed')
        self.assertEqual(self.agent.pending_announcements(), [])

    async def test_stop_and_cancel_task_requests_are_not_silence_commands(self):
        for text in ('Hey Sparky, cancel the task', 'Sparkie, stop the server',
                     'Sparkie, stop talking and summarize the result'):
            self.assertEqual(self.policy.decision(text), 'wake')
        for text in ('Hey Sparky, stop', 'Sparkie, stop talking.',
                     'Please stop speaking.', 'never mind', 'cancel'):
            self.assertEqual(self.policy.decision(text), 'mute')

    def completed_job(self):
        job = {'task_id': 'eligible', 'status': 'completed', 'result': 'Verified result'}
        self.center.jobs['eligible'] = job
        self.center._save(job)
        self.policy.task_ids.add('eligible')
        return job

    async def test_explicit_report_can_reopen_after_manual_mute(self):
        job = self.completed_job()
        await self.agent.control({'action': 'mute'})
        self.assertFalse(self.agent.notification_ready())
        await self.agent.report_task('eligible')
        self.assertEqual(job['announcement']['state'], 'offered')
        self.assertTrue(self.agent.response_pending)
        self.assertFalse(self.policy.notifications_paused)

    async def test_manual_interrupt_without_a_human_turn_allows_explicit_report(self):
        job = self.completed_job()
        await self.agent.control({'action': 'interrupt'})
        self.assertFalse(self.agent.awaiting_turn)
        self.assertFalse(self.agent.notification_ready())
        await self.agent.report_task('eligible')
        self.assertEqual(job['announcement']['state'], 'offered')
        self.assertTrue(self.agent.response_pending)

    async def test_manual_interrupt_does_not_release_an_actual_human_turn(self):
        self.completed_job()
        self.agent.user_speaking = True
        await self.agent.control({'action': 'interrupt'})
        self.assertTrue(self.agent.awaiting_turn)
        await self.agent.report_task('eligible')
        self.assertFalse(self.agent.response_pending)
        self.agent.user_speaking = False
        self.agent.external_turn = 'active'
        await self.agent.control({'action': 'interrupt'})
        self.assertTrue(self.agent.awaiting_turn)

    async def test_muted_notice_waits_and_unmute_remains_reserved_for_next_turn(self):
        job = self.completed_job()
        await self.agent.control({'action': 'mute'})
        self.agent.ready.set()
        notifier = asyncio.create_task(self.agent.notify_tasks())
        try:
            await asyncio.sleep(.15)
            self.assertFalse(self.agent.response_pending)
            self.assertTrue(self.center.notifications.empty())
            await self.agent.control({'action': 'unmute'})
            await asyncio.sleep(.15)
            self.assertFalse(self.agent.response_pending)
            self.assertTrue(self.policy.manual_next)
            await self.transcript('Tell me the result', 'next')
            self.assertTrue(self.agent.response_pending)
            # A reply to people does not carry results; it reads them with task_status when asked.
            self.assertEqual(job['announcement']['state'], 'pending')
            await self.created('notice')
            await self.done('notice')
            self.agent.last_user_stop = 0
            async with asyncio.timeout(1):
                while job['announcement']['state'] != 'offered': await asyncio.sleep(.01)
            # Once the reply is over, the unheard result gets its own report.
            self.assertEqual(sum(m['type'] == 'response.create' for m in self.sent), 2)
        finally:
            notifier.cancel()
            await asyncio.gather(notifier, return_exceptions=True)

    async def tool(self, rid, name, task_id, call='c'):
        await self.agent.handle({'type': 'response.function_call_arguments.done', 'response_id': rid,
                                 'call_id': call, 'name': name, 'arguments': json.dumps({'task_id': task_id})})
        return json.loads(next(m['item']['output'] for m in reversed(self.sent)
                               if m['type'] == 'conversation.item.create' and m['item']['type'] == 'function_call_output'))

    async def test_reply_to_people_does_not_carry_results(self):
        job = self.completed_job()
        await self.transcript('Hey Sparkie, what is next on the agenda', 'turn')
        self.assertTrue(self.agent.response_pending)
        self.assertFalse(any('Delivery context' in json.dumps(m) for m in self.sent))
        self.assertEqual(job['announcement']['state'], 'pending')
        await self.created('reply')
        # A status check during the reply does not count as delivering the findings.
        result = await self.tool('reply', 'task_status', 'eligible')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(job['announcement']['state'], 'pending')

    async def test_planner_speech_does_not_carry_results(self):
        job = self.completed_job()
        self.policy.open('scout_speech')
        await self.agent._request_response(unprompted='planner')
        self.assertFalse(any('Delivery context' in json.dumps(m) for m in self.sent))
        self.assertEqual(job['announcement']['state'], 'pending')
        self.assertEqual(self.state_notes(), [], 'planner speech says only what it was asked to')

    def state_notes(self):
        return [m['item']['content'][0]['text'] for m in self.sent
                if m['type'] == 'conversation.item.create' and m['item'].get('role') == 'system'
                and m['item']['content'][0]['text'].startswith('Background state')]

    async def test_a_reply_to_people_reads_the_latest_results_without_reporting_them(self):
        job = self.completed_job()
        await self.transcript('Hey Sparkie, what did you find?', 'turn')
        self.assertTrue(self.agent.response_pending)
        [note] = self.state_notes()
        state = json.loads(note[note.index('{'):])
        self.assertEqual(state['unreported_results'][0]['result'], 'Verified result')
        self.assertFalse(any('Delivery context' in json.dumps(m) for m in self.sent))
        self.assertEqual(job['announcement']['state'], 'pending', 'state to answer from, not a delivered report')
        # The note comes before the reply is requested.
        notes = [i for i, m in enumerate(self.sent) if m['type'] == 'conversation.item.create'
                 and 'Background state' in json.dumps(m)]
        self.assertLess(notes[0], max(i for i, m in enumerate(self.sent) if m['type'] == 'response.create'))
        self.assertEqual(self.events[-1][0], 'zoom_response_requested')
        self.assertIn(('background_state_supplied', {'unreported_results': 1, 'running_work': 0,
                                                     'finished_planner_work': 0, 'queued_remarks': 0}), self.events)

    async def test_the_same_state_is_attached_once_and_again_when_it_changes(self):
        self.completed_job()
        await self.agent.supply_background_state()
        await self.agent.supply_background_state()
        self.assertEqual(len(self.state_notes()), 1)
        self.center.jobs['eligible']['result'] = 'Revised result'
        await self.agent.supply_background_state()
        self.assertEqual(len(self.state_notes()), 2)
        self.assertIn('Revised result', self.state_notes()[-1])
        self.center.jobs['eligible']['announcement']['state'] = 'confirmed'
        await self.agent.supply_background_state()
        await self.agent.supply_background_state()
        self.assertEqual(self.state_notes()[2:], ['Background state, read just now: nothing is waiting. '
                                                  'It replaces any earlier background state.'])

    async def test_state_lists_queued_remarks_and_the_scouts_finished_work_within_bounds(self):
        self.center.jobs['s1'] = {'task_id': 's1', 'status': 'completed', 'announce': False, 'finished_at': 2,
                                  'artifact_title': 'Kresge capacity',
                                  'result': '**Kresge** seats about 1,200.\n\nSources: venue page'}
        self.center.jobs['s0'] = {'task_id': 's0', 'status': 'running', 'announce': False}
        for n in range(5):
            self.center.jobs[f'old{n}'] = {'task_id': f'old{n}', 'status': 'completed', 'announce': False,
                                           'finished_at': 1, 'result': f'Older finding {n}.'}
        self.agent.speech_requests = [
            SimpleNamespace(kind='offer', message='I can check the parking rules now.', cue=None, cued=False,
                            dropped=None),
            SimpleNamespace(kind='result', message='Python 3.8 is end of life.', cue='the room returns to the VMs',
                            cued=False, dropped=None),
            SimpleNamespace(kind='info', message='Dropped already.', cue=None, cued=False, dropped='settled')]
        state = self.agent.background_state()
        self.assertNotIn('unreported_results', state)
        self.assertEqual(len(state['finished_planner_work']), 3)
        self.assertEqual(state['finished_planner_work'][0],
                         {'task_id': 's1', 'title': 'Kresge capacity', 'summary': 'Kresge seats about 1,200.'})
        self.assertEqual(state['queued_remarks'], [
            {'kind': 'offer', 'message': 'I can check the parking rules now.'},
            {'kind': 'result', 'message': 'Python 3.8 is end of life.', 'waiting_for': 'the room returns to the VMs'}])
        job = self.completed_job()
        job['result'] = 'x' * 5000
        result = self.agent.background_state()['unreported_results'][0]['result']
        self.assertTrue(len(result) < 1600 and result.endswith('[truncated; task_status has the rest]'))

    async def test_a_reply_to_people_knows_the_work_still_running(self):
        # "You're already checking, right?" was answered "No" while the scout's worker had run for 2:35.
        self.center.jobs['w1'] = {'task_id': 'w1', 'status': 'running', 'announce': False,
                                  'created_at': time.time() - 155, 'artifact_title': 'Turn-gap study source',
                                  'request': 'Find the study that measured the gap between turns.'}
        self.center.jobs['w0'] = {'task_id': 'w0', 'status': 'queued', 'announce': True, 'request': 'Draft notes'}
        self.center.jobs['done'] = {'task_id': 'done', 'status': 'completed', 'announce': False, 'result': 'x'}
        await self.transcript('Sparkie, you are already checking, right?', 'turn')
        [note] = self.state_notes()
        running = json.loads(note[note.index('{'):])['running_work']
        self.assertEqual(running, [
            {'task_id': 'w1', 'title': 'Turn-gap study source', 'started_by': 'Sparkie on its own',
             'request': 'Find the study that measured the gap between turns.', 'running_for': 'about 3 min'},
            {'task_id': 'w0', 'title': None, 'started_by': 'a request to Sparkie', 'request': 'Draft notes',
             'running_for': None}])
        self.assertIn('already under way', note)

    async def reply_from_state(self, words, p=None, status='completed'):
        """Someone asks; Sparkie replies with words while an unreported result is in its state note. The fast
        check (if any) says p that the reply gave the result."""
        asked = []
        class Fast:
            async def ask(self, state, questions):
                asked.append((state, questions))
                if p is None:
                    raise RuntimeError('fast model down')
                return {key: p for key in questions}
        self.agent.fast = Fast()
        job = self.completed_job()
        await self.transcript('Hey Sparkie, what did you find?', 'turn')
        await self.created('r1')
        await self.delta('r1', 'a1')
        await self.agent.handle({'type': 'response.output_audio_transcript.done', 'response_id': 'r1',
                                 'item_id': 'a1', 'transcript': words})
        await self.finish('r1', 'a1')
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': status}})
        await asyncio.gather(*self.agent.report_checks)
        return job, asked

    async def test_a_result_given_in_a_reply_is_not_reported_again(self):
        job, [(state, questions)] = await self.reply_from_state('I found it: Verified result.', p=0.9)
        self.assertIn('I found it: Verified result.', state)
        self.assertIn('Verified result', state)
        self.assertEqual(job['announcement']['state'], 'offered', 'given in the reply, so not pending a report')
        self.assertEqual(self.agent.pending_announcements(), [])
        self.assertIn(('background_result_given_in_reply', {'task_ids': ['eligible'], 'response_id': 'r1'}),
                      self.events)

    async def test_a_reply_that_does_not_give_the_result_leaves_its_report_due(self):
        job, asked = await self.reply_from_state('Still on the agenda: the budget first.', p=0.1)
        self.assertEqual(len(asked), 1)
        self.assertEqual(job['announcement']['state'], 'pending')

    async def test_a_reply_cut_off_by_the_provider_is_not_checked(self):
        job, asked = await self.reply_from_state('I found it: Verif', p=0.9, status='cancelled')
        self.assertEqual(asked, [])
        self.assertEqual(job['announcement']['state'], 'pending')

    async def test_a_failed_check_leaves_the_report_due(self):
        job, asked = await self.reply_from_state('I found it: Verified result.', p=None)
        self.assertEqual(len(asked), 1)
        self.assertEqual(job['announcement']['state'], 'pending', 'unsure: better said twice than never')

    async def test_an_interruption_after_the_check_brings_the_report_back(self):
        job, _ = await self.reply_from_state('I found it: Verified result.', p=0.9)
        self.assertEqual(job['announcement']['state'], 'offered')
        await self.agent._interrupt()
        self.assertEqual(job['announcement']['state'], 'pending', 'cut off before the room heard it')

    async def test_a_results_report_carries_its_own_context_not_the_state_note(self):
        self.completed_job()
        self.policy.open('eligible_task_notification')
        await self.agent._request_response(unprompted='results')
        self.assertTrue(any('Delivery context' in json.dumps(m) for m in self.sent))
        self.assertEqual(self.state_notes(), [])

    async def test_cancelling_a_finished_task_says_so_and_drops_its_announcement(self):
        job = self.completed_job()
        await self.transcript('Hey Sparkie, stop that task', 'turn')
        await self.created('reply')
        result = await self.tool('reply', 'cancel_task', 'eligible')
        self.assertEqual(result, {'task_id': 'eligible', 'status': 'completed', 'cancelled': False,
                                  'note': result['note']})
        self.assertNotIn('result', result)
        await self.agent.interrupt()
        self.assertEqual(job['announcement']['state'], 'offered')  # never reported after the stop request
        self.assertEqual(self.agent.pending_announcements(), [])

    async def test_direct_mode_cut_stop_confirmation_does_not_revive_the_result(self):
        job = self.completed_job()
        self.agent = RealtimeAgent('unused', self.audio, self.center, self.emit)
        async def send(message): self.sent.append(json.loads(message))
        self.agent.ws = SimpleNamespace(send=send)
        await self.agent._request_response()  # direct mode still carries the result in its reply
        self.assertEqual(job['announcement']['state'], 'offered')
        await self.created('reply')
        await self.tool('reply', 'cancel_task', 'eligible')
        await self.agent.interrupt()
        self.assertEqual(job['announcement']['state'], 'offered')
        self.assertEqual(self.agent.pending_announcements(), [])

    async def test_unsolicited_provider_cancel_releases_pending_task_notification(self):
        job = self.completed_job()
        self.agent.ready.set()
        notifier = asyncio.create_task(self.agent.notify_tasks())
        try:
            async with asyncio.timeout(1):
                while not self.agent.response_pending: await asyncio.sleep(.01)
            await self.created('notice')
            await self.agent.handle({'type': 'response.done',
                'response': {'id': 'notice', 'status': 'cancelled'}})
            self.assertFalse(self.agent.awaiting_turn)
            async with asyncio.timeout(1):
                while job['announcement']['attempt'] < 2: await asyncio.sleep(.01)
            self.assertTrue(self.agent.response_pending)
        finally:
            notifier.cancel()
            await asyncio.gather(notifier, return_exceptions=True)

    async def test_late_tool_call_after_chain_closed_cannot_execute(self):
        await self.transcript('Hey Sparky, hello')
        await self.created('finished')
        await self.done('finished')
        await self.agent.handle({'type': 'response.function_call_arguments.done',
            'response_id': 'finished', 'call_id': 'late', 'name': 'delegate_task',
            'arguments': '{"request":"Create a file"}'})
        self.assertFalse(self.center.jobs)
        self.assertEqual(json.loads(self.sent[-1]['item']['output'])['error'], 'interrupted_before_execution')

    async def test_external_ordinary_commit_releases_wait_and_cancel_pauses_notices(self):
        for turn, text in [('ordinary', 'We are talking amongst ourselves.'), ('cancel', 'stop')]:
            await self.agent.control({'action': 'human_turn', 'source': 'human',
                                      'turn_id': turn, 'phase': 'start'})
            await self.agent.control({'action': 'human_turn', 'source': 'human',
                                      'turn_id': turn, 'phase': 'commit', 'text': text})
            self.assertFalse(self.agent.awaiting_turn)
            self.assertEqual(self.policy.notifications_paused, turn == 'cancel')


class PreambleHoldTests(unittest.IsolatedAsyncioTestCase):
    """In meetings a reply's first spoken item is held until its opening words are known; a narrating opener
    spoken on its own before more output (another message or a tool call) is dropped unheard."""
    created, done, delta, finish, transcript = (ZoomOutputTests.created, ZoomOutputTests.done, ZoomOutputTests.delta,
                                                ZoomOutputTests.finish, ZoomOutputTests.transcript)

    async def asyncSetUp(self):
        await ZoomOutputTests.asyncSetUp(self)
        self.agent.hold_preambles = True

    async def words(self, rid, item, text, done=False):
        await self.agent.handle({'type': 'response.output_audio_transcript.done' if done else
                                 'response.output_audio_transcript.delta', 'response_id': rid, 'item_id': item,
                                 ('transcript' if done else 'delta'): text})

    async def reply(self):
        await self.transcript('Sparkie, is Hall B free on Friday?', 'ask')
        await self.created('r1')

    def said(self):
        return [v['text'] for k, v in self.events if k == 'assistant_transcript']

    async def test_an_answer_plays_as_soon_as_its_first_clause_is_known(self):
        await self.reply()
        await self.delta('r1', 'a')
        self.assertNotIn('a', self.audio.outputs, 'held until the opening words are known')
        await self.words('r1', 'a', '周五')
        self.assertNotIn('a', self.audio.outputs)
        await self.words('r1', 'a', '大厅B空着，')
        self.assertIn('a', self.audio.outputs)
        self.assertEqual(self.audio.outputs['a'].generated, 9600)
        await self.delta('r1', 'a')
        self.assertEqual(self.audio.outputs['a'].generated, 19200, 'later audio plays straight through')

    async def test_a_narrating_opener_before_a_tool_call_is_dropped_unheard(self):
        await self.reply()
        await self.words('r1', 'a', '好的，我先查一下')
        await self.delta('r1', 'a')
        await self.words('r1', 'a', '。')
        await self.words('r1', 'a', '好的，我先查一下。', done=True)
        await self.finish('r1', 'a')
        self.assertNotIn('a', self.audio.outputs)
        await self.agent.handle({'type': 'response.output_item.added', 'response_id': 'r1',
                                 'item': {'id': 'call', 'type': 'function_call'}})
        await self.done('r1')
        self.assertNotIn('a', self.audio.outputs)
        self.assertEqual(self.bridge.packets, [])
        self.assertEqual([v['text'] for k, v in self.events if k == 'realtime_preamble_dropped'], ['好的，我先查一下。'])
        self.assertEqual(self.said(), [], 'an unheard opener is not recorded as said')
        self.assertTrue(any(m['type'] == 'conversation.item.truncate' and m['item_id'] == 'a' and
                            m['audio_end_ms'] == 0 for m in self.sent))

    async def test_an_opener_followed_by_another_spoken_item_is_dropped(self):
        await self.reply()
        await self.words('r1', 'a', "Let me check.")
        await self.delta('r1', 'a')
        await self.finish('r1', 'a')
        await self.words('r1', 'a', "Let me check.", done=True)
        await self.words('r1', 'b', 'Hall B is free on Friday.')
        await self.delta('r1', 'b')
        self.assertNotIn('a', self.audio.outputs)
        self.assertIn('b', self.audio.outputs, 'the second item is never held')

    async def test_an_opener_that_is_the_whole_reply_still_plays(self):
        await self.reply()
        await self.words('r1', 'a', '好的。')
        await self.delta('r1', 'a')
        await self.words('r1', 'a', '好的。', done=True)
        await self.finish('r1', 'a')
        self.assertNotIn('a', self.audio.outputs)
        await self.done('r1')
        self.assertIn('a', self.audio.outputs)
        self.assertTrue(self.audio.outputs['a'].finished)
        self.assertEqual(self.said(), ['好的。'])

    async def test_a_lead_in_followed_by_the_answer_in_the_same_item_plays_whole(self):
        await self.reply()
        await self.words('r1', 'a', '我先查了一下。')
        await self.delta('r1', 'a')
        self.assertNotIn('a', self.audio.outputs)
        await self.words('r1', 'a', '周五大厅B空着。')
        self.assertIn('a', self.audio.outputs)

    async def test_an_interruption_discards_held_audio(self):
        await self.reply()
        await self.words('r1', 'a', '让我想想')
        await self.delta('r1', 'a')
        await self.transcript('Sparkie, stop', 'stop')
        await self.done('r1')
        self.assertNotIn('a', self.audio.outputs)
        self.assertEqual(self.bridge.packets, [])
        self.assertEqual([k for k, v in self.events if k == 'realtime_preamble_dropped'], [])

    async def tool_call(self, rid='r1'):
        await self.agent.handle({'type': 'response.output_item.added', 'response_id': rid,
                                 'item': {'id': 'call', 'type': 'function_call'}})

    async def test_an_answer_after_a_colon_is_never_dropped(self):
        await self.reply()
        await self.words('r1', 'a', '我先说结论：周五大厅B空着。')
        await self.delta('r1', 'a')
        await self.tool_call()
        self.assertIn('a', self.audio.outputs)
        self.assertEqual([k for k, v in self.events if k == 'realtime_preamble_dropped'], [])

    async def test_a_proposal_that_starts_like_an_opener_is_played(self):
        await self.reply()
        await self.words('r1', 'a', "Let's meet in Hall B.", done=True)
        await self.delta('r1', 'a')
        await self.tool_call()
        self.assertIn('a', self.audio.outputs)

    async def test_a_filler_that_starts_like_an_acknowledgement_is_dropped(self):
        await self.reply()
        await self.words('r1', 'a', '好问题，我先查一下。', done=True)
        await self.delta('r1', 'a')
        await self.tool_call()
        self.assertNotIn('a', self.audio.outputs)

    async def test_the_answer_after_an_opener_whose_words_lag_waits_behind_it(self):
        await self.reply()
        await self.words('r1', 'a', '好，我来把已经定下来的方案')
        await self.delta('r1', 'a')
        await self.finish('r1', 'a')
        await self.delta('r1', 'b')
        self.assertEqual(self.audio.outputs, {}, 'the answer never overtakes the undecided opener')
        await self.words('r1', 'a', '好，我来把已经定下来的方案简短说清楚。', done=True)
        self.assertNotIn('a', self.audio.outputs)
        self.assertIn('b', self.audio.outputs)
        await self.delta('r1', 'b')
        self.assertEqual(self.audio.outputs['b'].generated, 19200)

    async def test_the_answer_waits_behind_an_opener_only_briefly(self):
        # The opener's words can lag its audio by seconds; the answer that is ready must not wait that long.
        with patch('sparkie.realtime.BEHIND_WAIT_SECONDS', 0.05):
            await self.reply()
            await self.words('r1', 'a', 'Okay, let me quickly add those up')
            await self.delta('r1', 'a')
            await self.finish('r1', 'a')
            await self.delta('r1', 'b')
            self.assertEqual(self.audio.outputs, {})
            await asyncio.sleep(0.2)
        self.assertNotIn('a', self.audio.outputs, 'still only narrating when the answer began: dropped')
        self.assertIn('b', self.audio.outputs)
        self.assertEqual([v['text'] for k, v in self.events if k == 'realtime_preamble_dropped'],
                         ['Okay, let me quickly add those up'])

    async def test_an_interruption_discards_an_opener_and_what_waits_behind_it(self):
        await self.reply()
        await self.words('r1', 'a', '让我想想')
        await self.delta('r1', 'a')
        await self.delta('r1', 'b')
        self.assertIn('b', self.agent.held)
        await self.transcript('Sparkie, stop', 'stop')
        self.assertEqual(self.agent.held, {})
        await self.done('r1')
        self.assertEqual(self.audio.outputs, {})

    async def test_an_english_opener_split_before_its_verb_is_still_held(self):
        await self.reply()
        await self.words('r1', 'a', 'I am going to quickly')
        await self.delta('r1', 'a')
        self.assertNotIn('a', self.audio.outputs)
        await self.words('r1', 'a', ' check.')
        await self.words('r1', 'a', 'I am going to quickly check.', done=True)
        await self.tool_call()
        self.assertNotIn('a', self.audio.outputs)

    async def test_an_opener_that_turns_into_an_answer_plays_before_what_waited_behind_it(self):
        await self.reply()
        await self.words('r1', 'a', '我先说')
        await self.delta('r1', 'a')
        await self.delta('r1', 'b')
        await self.words('r1', 'a', '我先说结论：周五大厅B空着。', done=True)
        self.assertEqual(list(self.audio.outputs), ['a', 'b'])

    async def test_an_undecided_item_is_played_before_the_next_one(self):
        await self.reply()
        await self.words('r1', 'a', 'Hall')
        await self.delta('r1', 'a')
        await self.delta('r1', 'b')
        self.assertEqual(list(self.audio.outputs), ['a', 'b'])

    async def test_a_bare_yes_before_a_tool_call_is_an_answer(self):
        await self.reply()
        await self.words('r1', 'a', 'Yes.', done=True)
        await self.delta('r1', 'a')
        await self.tool_call()
        self.assertIn('a', self.audio.outputs)

    def test_which_openings_count_as_narration(self):
        from sparkie.realtime import preamble_verdict
        for text in ('好的，我先查一下。', '我查一下。', '让我想想。', '好问题，我先查一下。', '稍等。', 'Let me check.',
                     "Let's see.", 'Sure, let me look that up for you.', 'One sec.', '好的。', 'Yes, let me check.',
                     '好，我先给你一个大概印象，价格和天气都用口语化的方式说清楚。', '我来快速帮你看看进度，再给你一个简短的状态说明。',
                     'Okay, let me pull together a quick, clean list of everyone’s tasks.',
                     'Let me walk through the key takeaway from that guidance.', 'Let me quickly share the key takeaway.',
                     '好的，我来简单说一下这个显著性结论，然后给出一个更稳妥的建议。',
                     'Got it, I’ll keep this quick and focus on what’s actually known so far.',
                     "Got it, I'll briefly share where things stand.", "Sure, I'll be brief.",
                     'I’ll check the calendar.', 'I’m looking that up.',
                     'Quick update while we wait: I’ll keep it brief and only share what’s actually new and relevant.',
                     'Quick heads-up while we wait—I’ll keep this short and only mention what’s actually changed.',
                     'Okay, let’s quickly add those up and see how close you’re getting to the budget.',
                     '好，这个需要先做一点文献检索，我这边先去查一下相关研究。', '我这边先看一下。', '这得先查一下最新数据。',
                     '好的，这个涉及账户和持仓信息，我先去检查一下访问和查看的情况。',
                     '好的，天气这种要看最新情况的信息，我这边先去查一下。'):
            self.assertEqual(preamble_verdict(text, True), 'suspect', text)
        for text in ("Let's meet in Hall B.", "Let's run the pilot on Friday.", '我先说结论：周五大厅B空着。',
                     '我看大厅B不错。', 'Yes.', '可以。', "I'll send it to Bo now.", '我查了一下，周五大厅B空着。',
                     '我先查一下。周五大厅B空着。',
                     'Good question, Friday works.', '我先说结论，周五大厅B空着。', "I'm seeing a 12% increase.", 'Let me know if Friday works.', 'Let me check… Friday works.', 'Let me check... Friday works.',
                     '马上就要下雨了。', 'Quick update: Hall B is free on Friday.', 'Quick update—Hall B is free on Friday.',
                     'A quick note on Friday: Hall B is free.', '这个需要先付定金，周五前交。', '我这边周五有空。',
                     '周五大厅B空着，我先去订。', '这个涉及三笔交易，总共两千美元。', '因为数据要最新，我先查一下。周五可以。',
                     '需要先做身份验证才能提现。', '我这边先前已经付过定金了。', '这个账户还剩两千美元，我先查一下明细。',
                     '因为要核对余额，我先查一下，最晚周五必须付款。'):
            self.assertEqual(preamble_verdict(text, True), 'release', text)
        self.assertEqual(preamble_verdict('马上', False), 'suspect')
        self.assertIsNone(preamble_verdict('这个涉及账户信息，', False), 'a reason clause waits for its sentence')
        self.assertIsNone(preamble_verdict('这个涉及上个季度所有账户的交易和持仓信息', False))
        self.assertEqual(preamble_verdict('这个涉及账户信息，周五前必须付清两千美元', False), 'release')
        # While the words are still arriving, an opening that may yet turn out to narrate is not played.
        opener = 'Got it, I’ll keep this quick and focus on what’s known.'
        for cut in range(8, len(opener)):
            self.assertNotEqual(preamble_verdict(opener[:cut], False), 'release', opener[:cut])
        self.assertEqual(preamble_verdict("I'll keep the Friday slot for", False), 'release')
        self.assertEqual(preamble_verdict("I'll be there at five", False), 'release')
        self.assertIsNone(preamble_verdict('马上就要下雨了', False), 'a filler that grows into more is undecided again')

    async def test_audio_whose_words_are_unknown_is_played_not_dropped(self):
        await self.reply()
        await self.delta('r1', 'a')
        await self.finish('r1', 'a')
        await self.delta('r1', 'b')
        self.assertIn('a', self.audio.outputs)
        self.assertIn('b', self.audio.outputs)
        self.assertTrue(self.audio.outputs['a'].finished)

    async def test_a_reply_the_provider_cancelled_plays_none_of_its_held_audio(self):
        await self.reply()
        await self.words('r1', 'a', '我先查一下')
        await self.delta('r1', 'a')
        await self.words('r1', 'a', '我先查一下。', done=True)
        await self.agent.handle({'type': 'response.done', 'response': {'id': 'r1', 'status': 'cancelled'}})
        self.assertNotIn('a', self.audio.outputs)
        self.assertEqual(self.said(), [])

    async def test_a_dropped_opener_stays_unheard_and_out_of_the_wake_context(self):
        await self.reply()
        self.agent.wake_router = object()  # keeps a wake context of what Sparkie said
        await self.words('r1', 'a', '让我查一下。')
        await self.delta('r1', 'a')
        self.assertTrue(any(e.get('item_id') == 'a' for e in self.agent.wake_context))
        await self.words('r1', 'a', '让我查一下。', done=True)
        await self.tool_call()
        await self.delta('r1', 'a')  # a late chunk
        await self.words('r1', 'a', '让我查一下。', done=True)  # repeated words
        await self.done('r1')
        self.assertNotIn('a', self.audio.outputs)
        self.assertEqual(self.said(), [])
        self.assertFalse(any(e.get('item_id') == 'a' for e in self.agent.wake_context))

    async def test_an_opener_whose_words_arrive_before_its_audio_is_still_held(self):
        await self.reply()
        await self.words('r1', 'a', 'Let me look that up.', done=True)
        self.assertEqual(self.said(), [])
        await self.delta('r1', 'a')
        await self.tool_call()
        await self.done('r1')
        self.assertNotIn('a', self.audio.outputs)
        self.assertEqual(self.said(), [])

    async def test_audio_without_words_is_held_only_briefly(self):
        with patch('sparkie.realtime.PREAMBLE_WAIT_SECONDS', 0.05):
            await self.reply()
            for _ in range(7):
                await self.delta('r1', 'a', bytes(12000))
            self.assertNotIn('a', self.audio.outputs, 'audio arrives faster than real time; its length is no limit')
            await asyncio.sleep(0.1)
        self.assertIn('a', self.audio.outputs, 'after a short wait it plays even without its words')
        self.assertEqual(self.audio.outputs['a'].generated, 84000)
        self.assertEqual([v['reason'] for k, v in self.events if k == 'realtime_preamble_released'], ['too_long'])

    async def test_an_opener_whose_final_words_come_after_the_tool_call_is_still_dropped(self):
        await self.reply()
        await self.words('r1', 'a', "Let me")
        await self.delta('r1', 'a')
        await self.finish('r1', 'a')
        await self.tool_call()
        self.assertNotIn('a', self.audio.outputs, 'finished audio does not mean its words are complete')
        await self.words('r1', 'a', " check")
        self.assertNotIn('a', self.audio.outputs)
        await self.words('r1', 'a', "Let me check the fares.", done=True)
        await self.done('r1')
        self.assertNotIn('a', self.audio.outputs)
        self.assertEqual([v['text'] for k, v in self.events if k == 'realtime_preamble_dropped'],
                         ["Let me check the fares."])
        self.assertEqual(self.said(), [])

    async def test_an_answer_whose_final_words_come_after_the_tool_call_plays_in_full(self):
        await self.reply()
        await self.words('r1', 'a', '好的，我来看看')
        await self.delta('r1', 'a')
        await self.finish('r1', 'a')
        await self.tool_call()
        await self.words('r1', 'a', '好的，我来看看：周五大厅B空着。', done=True)
        self.assertIn('a', self.audio.outputs)
        self.assertTrue(self.audio.outputs['a'].finished)
        self.assertEqual(self.said(), ['好的，我来看看：周五大厅B空着。'])

