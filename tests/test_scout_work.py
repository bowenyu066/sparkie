"""Scout work mode: code starts, revises and cancels workers that the model names by item."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sparkie.scout import Scout, MeetingTranscript, VoiceTasks, instructions_for
from sparkie.items import ItemList
from sparkie.task_center import TaskCenter, TranscriptLedger


class ScriptedBackend:
    model = 'fake'

    def __init__(self):
        self.requests = []
        self.replies = asyncio.Queue()

    async def decide(self, request):
        self.requests.append(request)
        return await self.replies.get()

    async def close(self):
        pass


class HeldWorker:
    """Runs until the test releases it; accepts revisions like the Claude worker."""
    backend, model, max_parallel, supports_updates, supports_access, supports_model = 'held', None, None, True, True, True
    supports_accounts = True

    def __init__(self):
        self.release = asyncio.Event()
        self.requests = []
        self.revisions = []
        self.access = []
        self.models = []
        self.accounts = []

    async def run_with_progress(self, request, transcript, progress, *, updates=None, initial_revision=0,
                                access='full', model=None, accounts=False):
        self.requests.append(request)
        self.access.append(access)
        self.models.append(model)
        self.accounts.append(accounts)
        self.report = progress
        progress(progress='working')
        while not self.release.is_set():
            getter = asyncio.create_task(updates.get())
            waiter = asyncio.create_task(self.release.wait())
            await asyncio.wait([getter, waiter], return_when=asyncio.FIRST_COMPLETED)
            if getter.done():
                self.revisions.append(getter.result()[0])
            else:
                getter.cancel()
            waiter.cancel()
        return 'Hall A seats 200 (facilities page).'


def actions(*items):
    return json.dumps({'actions': list(items)})


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


ASKED = {'action': 'open', 'content': 'Find the capacity of Hall A', 'speaker': 'Ann', 'line': 1, 'origin': 'asked'}
# The scout starts work only for noticed items; an accepted offer gives the worker full access.
OFFER = {**ASKED, 'origin': 'noticed'}
ACCEPT = {'action': 'update', 'id': 'i1', 'said': 'Shall I look that up?', 'offer': True, 'response': 'accepted'}
SPAWN = {'action': 'spawn_worker', 'item': 'i1', 'title': 'Hall A capacity',
         'brief': 'Find how many people Hall A seats. Return the number and the source.'}


class WorkModeTests(unittest.IsolatedAsyncioTestCase):
    INITIATIVE = 'full'  # most tests exercise the full action set; Quiet/LimitedModeTests cover the others

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.events = []
        self.backend = ScriptedBackend()
        self.worker = HeldWorker()
        self.items = ItemList()
        self.scout = None

        def emit(kind, **fields):
            self.events.append((kind, fields))
            if kind == 'background_task' and self.scout is not None:
                self.scout.task_changed(fields)

        self.center = TaskCenter(TranscriptLedger(self.directory.name), self.worker, emit)
        self.scout = Scout(self.backend, self.items, MeetingTranscript(clock=lambda: 0.0), emit,
                                     mode='work', tasks=self.center, initiative=self.INITIATIVE)
        self.scout.start()

    async def asyncTearDown(self):
        self.worker.release.set()
        await self.scout.close()
        await self.center.close()
        self.directory.cleanup()

    def kinds(self, kind):
        return [f for k, f in self.events if k == kind]

    def seed(self, *list_actions):
        """Put items on the list before the model's next call, so it sees their ids."""
        for action in list_actions:
            self.assertTrue(self.items.apply(action, len(self.scout.transcript))['ok'])

    async def spawn(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        self.scout.sparkie_line('Shall I look that up?')
        self.scout.human_line('Bo', 'Yes please.')
        self.seed(OFFER, ACCEPT)
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()

    async def test_spawn_starts_a_linked_worker_and_takes_ownership(self):
        await self.spawn()
        self.assertEqual(self.worker.requests, [SPAWN['brief']])
        item = self.items.get('i1')
        self.assertEqual((item['owner'], item['status']), ('sparkie', 'in_progress'))
        task = item['task']
        self.assertEqual((task['title'], task['status'], task['revision']), ('Hall A capacity', 'running', 0))
        self.assertEqual(self.center.status(task['task_id'])['artifact_title'], 'Hall A capacity')
        self.assertEqual(self.kinds('scout_work')[0]['action'], 'spawn_worker')
        self.assertIn('spawn_worker', self.backend.requests[0].instructions)

    async def test_the_scout_picks_each_workers_model(self):
        await self.spawn()
        self.assertEqual((self.worker.models, self.items.get('i1')['task']['model']), ([None], 'default'))
        self.assertIn('"model": "haiku" | "sonnet" | "opus" | "fable"', self.backend.requests[0].instructions)
        self.scout.human_line('Ann', 'Also, what is the Wi-Fi password policy there?')
        self.scout.human_line('Bo', 'And can someone check the parking rules?')
        self.seed({**OFFER, 'content': 'Wi-Fi policy', 'line': 4}, {**OFFER, 'content': 'Parking rules', 'line': 5})
        await settle()
        await self.backend.replies.put(actions(
            {**SPAWN, 'item': 'i2', 'title': 'Wi-Fi', 'model': 'haiku'},
            {**SPAWN, 'item': 'i3', 'title': 'Parking', 'model': 'gpt-6'},
            {**SPAWN, 'item': 'i3', 'title': 'Parking', 'model': None}))
        await settle()
        self.assertEqual(self.worker.models, [None, 'haiku'])
        self.assertEqual([f['error'] for f in self.kinds('scout_action_rejected')].count('invalid_model'), 2)
        task = self.items.get('i2')['task']
        self.assertEqual((task['model'], self.center.status(task['task_id'])['model']), ('haiku', 'haiku'))
        self.assertIsNone(self.items.get('i3')['task'])
        self.assertIn('invalid_model', [f['error'] for f in self.kinds('scout_action_rejected')])

    async def test_the_scout_gives_accounts_only_when_it_asks_and_only_to_full_access(self):
        self.scout.human_line('Ann', 'Nobody knows when the caterer replied.')
        self.scout.sparkie_line('Shall I check the inbox?')
        self.scout.human_line('Bo', 'Yes please.')
        self.seed(OFFER, ACCEPT)
        await settle()
        self.assertIn('optional "accounts": true', self.backend.requests[0].instructions)
        await self.backend.replies.put(actions({**SPAWN, 'accounts': 'yes'}))
        await settle()
        self.assertIn('invalid_accounts', [f['error'] for f in self.kinds('scout_action_rejected')])
        self.assertEqual(self.worker.accounts, [])
        self.scout.human_line('Ann', 'Go ahead.')
        await settle()
        await self.backend.replies.put(actions({**SPAWN, 'accounts': True}))
        await settle()
        self.assertEqual((self.worker.access, self.worker.accounts), (['full'], [True]))
        await settle()
        self.assertTrue(self.items.get('i1')['task']['accounts'])  # the scout can see the worker has them

    async def test_a_voice_handoff_can_ask_for_accounts(self):
        task = self.scout.handoff('Check my calendar for Friday', 'Friday calendar', accounts=True)
        await settle()
        self.assertEqual((self.worker.requests, self.worker.accounts), (['Check my calendar for Friday'], [True]))
        self.assertTrue(self.center.status(task['task_id'])['accounts'])
        self.scout.handoff('Look up Hall A', 'Hall A')
        await settle()
        self.assertEqual(self.worker.accounts, [True, False])

    async def test_finished_worker_is_recorded_and_wakes_the_scout(self):
        await self.spawn()
        self.worker.release.set()
        await settle()
        task = self.items.get('i1')['task']
        self.assertEqual(task['status'], 'completed')
        self.assertEqual(task['summary'], 'Hall A seats 200 (facilities page).')
        self.assertEqual(len(self.backend.requests), 2)
        woken = self.backend.requests[1]
        self.assertIn('the worker for item i1 completed', woken.full_prompt())
        visible = json.loads(woken.items)[0]['task']
        self.assertEqual((visible['status'], visible['summary']), ('completed', 'Hall A seats 200 (facilities page).'))
        self.assertNotIn('task_id', visible, 'the model names items, never task ids')

    async def test_revision_and_cancellation_go_to_the_items_worker(self):
        await self.spawn()
        self.scout.human_line('Ann', 'Actually check Hall B as well.')
        await settle()
        revised = 'Find how many people Hall A and Hall B seat.'
        await self.backend.replies.put(actions({'action': 'message_worker', 'item': 'i1', 'message': revised}))
        await settle()
        self.assertEqual(self.worker.revisions, [revised])
        self.assertEqual(self.items.get('i1')['task']['revision'], 1)
        self.scout.human_line('Ann', 'Never mind, forget the halls.')
        await settle()
        await self.backend.replies.put(actions({'action': 'cancel_worker', 'item': 'i1'},
                                               {'action': 'close', 'id': 'i1', 'status': 'dropped',
                                                'note': 'Ann no longer needs it.'}))
        await settle()
        item = self.items.get('i1')
        self.assertEqual((item['task']['status'], item['status']), ('cancelled', 'dropped'))

    async def test_invalid_worker_actions_are_rejected_without_side_effects(self):
        self.scout.human_line('Ann', 'Lee will book the room. Also what does Hall A seat?')
        self.scout.sparkie_line('Shall I look up Hall A?')
        person = {'action': 'open', 'content': 'Book the room', 'speaker': 'Ann', 'line': 1, 'origin': 'noticed',
                  'owner': 'person', 'owner_name': 'Lee'}
        self.seed(OFFER, ACCEPT, person)
        await settle()
        await self.backend.replies.put(actions(
            {**SPAWN, 'item': 'i9'},                                   # unknown item
            {**SPAWN, 'item': 'i2'},                                   # a person owns it
            {**SPAWN, 'brief': ''},                                    # empty brief
            {**SPAWN, 'title': 'x' * 81},                              # title too long
            {**SPAWN, 'task_id': 'mine'},                              # model cannot choose task ids
            {'action': 'message_worker', 'item': 'i1', 'message': 'x'},  # nothing running yet
            SPAWN,
            SPAWN))                                                    # second worker for the same item
        await settle()
        finished = self.kinds('scout_call_finished')[0]
        self.assertEqual(finished['rejected'], ['unknown_item', 'item_owned_by_person', 'invalid_brief',
                                                'invalid_title', 'unexpected_field', 'no_running_worker',
                                                'worker_already_running'])
        self.assertEqual(len(self.center.jobs), 1)
        self.assertEqual(self.items.get('i2')['owner'], 'person')

    async def test_closed_item_cannot_get_a_worker_but_late_results_are_kept(self):
        await self.spawn()
        self.scout.human_line('Lee', 'It seats 200, I just checked.')
        await settle()
        await self.backend.replies.put(actions({'action': 'close', 'id': 'i1', 'status': 'done', 'note': 'Lee: 200.'},
                                               {**SPAWN}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['item_closed'])
        self.worker.release.set()
        await settle()
        item = self.items.get('i1')
        self.assertEqual((item['status'], item['task']['status']), ('done', 'completed'))

    async def test_unrequested_work_gets_research_access_only(self):
        self.scout.human_line('Ann', 'Nobody knows what Hall A seats. Bo wants the venue contract signed.')
        self.scout.sparkie_line('I can sign the venue contract for you.')
        self.scout.human_line('Bo', 'Yes please.')
        self.seed(OFFER, {**OFFER, 'content': 'Sign the venue contract'})
        await settle()
        await self.backend.replies.put(actions(
            {'action': 'update', 'id': 'i2', 'said': 'I can sign the venue contract.', 'offer': True,
             'response': 'accepted'},
            SPAWN, {**SPAWN, 'item': 'i2', 'title': 'Contract'}))
        await settle()
        self.assertEqual(self.worker.access, ['research', 'full'])
        self.assertTrue(all(job['announce'] is False for job in self.center.jobs.values()),
                        'scout work is never auto-announced by the voice model')
        self.assertEqual(self.scout._visible_items()[0]['task']['access'], 'research')

    async def test_agreeing_with_a_statement_is_not_an_accepted_offer(self):
        self.scout.human_line('Ann', 'Somebody should check the venue deposit.')
        self.scout.sparkie_line('The venue requires a deposit.')
        self.scout.human_line('Bo', 'Right.')
        self.seed(OFFER, {'action': 'update', 'id': 'i1', 'said': 'The venue requires a deposit.',
                          'response': 'accepted'})
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.worker.access, ['research'])

    async def test_a_declined_later_offer_withdraws_full_access(self):
        self.scout.human_line('Ann', 'Somebody should email the venue.')
        self.scout.human_line('Bo', 'Yes Sparkie, email them. Actually no, wait.')
        self.seed(OFFER)
        await settle()
        await self.backend.replies.put(actions(
            {'action': 'update', 'id': 'i1', 'said': 'Shall I email the venue?', 'offer': True, 'response': 'accepted'},
            {'action': 'update', 'id': 'i1', 'said': 'Shall I email them now?', 'offer': True, 'response': 'declined'},
            SPAWN))
        await settle()
        self.assertEqual(self.worker.access, ['research'])

    async def test_worker_starts_at_once_and_a_later_wait_reaches_it(self):
        self.scout.human_line('Ann', 'Somebody should email the venue to book Hall A.')
        self.seed(OFFER, ACCEPT)
        await settle()
        self.scout.human_line('Ann', 'Wait, do not send it yet.')  # arrives while the model decides
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(len(self.center.jobs), 1, 'no hold: the worker starts at once')
        self.assertIn('Wait, do not send it yet.', self.backend.requests[1].new_lines)
        await self.backend.replies.put(actions({'action': 'cancel_worker', 'item': 'i1'}))
        await settle()
        self.assertEqual(self.items.get('i1')['task']['status'], 'cancelled')

    async def test_cancel_is_never_held(self):
        await self.spawn()
        self.scout.human_line('Ann', 'Cancel that.')
        await settle()
        self.scout.human_line('Bo', 'Yes, stop it.')
        await self.backend.replies.put(actions({'action': 'cancel_worker', 'item': 'i1'}))
        await settle()
        self.assertEqual(self.items.get('i1')['task']['status'], 'cancelled')

    async def test_revision_is_refused_once_the_room_takes_back_its_yes(self):
        self.scout.human_line('Ann', 'Somebody should email the venue.')
        self.seed(OFFER)
        await settle()
        await self.backend.replies.put(actions(
            {'action': 'update', 'id': 'i1', 'said': 'Shall I email the venue?', 'offer': True, 'response': 'accepted'},
            SPAWN))
        await settle()
        self.assertEqual(self.worker.access, ['full'])
        self.scout.human_line('Ann', 'Actually Sparkie, hold off on emailing anyone.')
        await settle()
        await self.backend.replies.put(actions(
            {'action': 'update', 'id': 'i1', 'said': 'Should I still send it?', 'offer': True, 'response': 'declined'},
            {'action': 'message_worker', 'item': 'i1', 'message': 'Also cc the caterer.'}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['access_withdrawn'])
        self.assertEqual(self.worker.revisions, [])

    async def test_research_access_is_refused_when_the_worker_cannot_enforce_it(self):
        self.worker.supports_access = False
        self.scout.human_line('Ann', 'Nobody knows what Hall A seats.')
        self.seed(OFFER)
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[0]['rejected'], ['research_access_unsupported'])
        self.assertEqual(self.center.jobs, {})

    async def test_an_open_gets_one_follow_up_call_even_if_the_room_goes_quiet(self):
        self.scout.human_line('Ann', 'Nobody knows what Hall A seats.')
        await settle()
        await self.backend.replies.put(actions(OFFER, SPAWN))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[0]['rejected'], ['unknown_item'],
                         'the model cannot use the id of an item it is opening in the same reply')
        self.assertEqual(len(self.backend.requests), 2, 'the new id needs a second look')
        self.assertIn('new items were opened', self.backend.requests[1].reason)
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(len(self.center.jobs), 1)
        self.assertEqual(len(self.backend.requests), 2, 'no further call without a new open')

    async def test_no_follow_up_call_when_the_reply_already_started_the_worker(self):
        await self.spawn()
        self.assertEqual(len(self.backend.requests), 1)

    async def test_old_worker_news_never_overwrites_the_replacement(self):
        await self.spawn()
        old = self.items.get('i1')['task']['task_id']
        self.scout.human_line('Ann', 'Stop that. Actually, look up Hall B instead.')
        await settle()
        await self.backend.replies.put(actions({'action': 'cancel_worker', 'item': 'i1'}))
        await settle()
        await self.backend.replies.put(actions({**SPAWN, 'brief': 'Find what Hall B seats.'}))
        await settle()
        new = self.items.get('i1')['task']['task_id']
        self.assertNotEqual(old, new)
        # A late duplicate event from the cancelled runner, as its finally would send.
        self.scout.task_changed({'task_id': old, 'status': 'cancelled'})
        self.scout.task_changed({'task_id': old, 'status': 'completed', 'result': 'stale'})
        task = self.items.get('i1')['task']
        self.assertEqual((task['task_id'], task['status'], task.get('summary')), (new, 'running', None))
        self.assertEqual(task['brief'], 'Find what Hall B seats.')

    async def test_a_failed_link_never_allows_a_second_worker(self):
        def broken(*args, **kwargs):
            raise OSError('disk full')
        self.items.link_task = broken
        self.scout.human_line('Ann', 'Nobody knows what Hall A seats.')
        self.seed(OFFER)
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.scout.human_line('Bo', 'Is that running?')
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(len(self.center.jobs), 1)
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['worker_already_running'])
        self.assertEqual(self.scout._visible_items()[0]['task']['status'], 'running')

    async def test_task_storage_errors_reject_the_action_and_keep_scouting(self):
        def broken(*args, **kwargs):
            raise OSError('disk full')
        self.center.submit = broken
        self.scout.human_line('Ann', 'Nobody knows what Hall A seats.')
        self.seed(OFFER)
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[0]['rejected'], ['task_error'])
        await self.backend.replies.put(actions())
        self.scout.human_line('Bo', 'Next topic.')
        await settle()
        self.assertFalse(self.scout.task.done())
        self.assertEqual(len(self.kinds('scout_call_finished')), 2)

    async def test_no_new_work_after_shutdown_starts(self):
        self.scout.human_line('Ann', 'Nobody knows what Hall A seats.')
        self.seed(OFFER)
        await settle()
        self.scout.stop_work()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[0]['rejected'], ['work_stopped'])
        self.assertEqual(len(self.backend.requests), 1, 'no follow-up call once work has stopped')
        self.assertEqual(self.center.jobs, {})

    async def test_voice_hand_off_opens_an_asked_item_with_its_worker(self):
        self.scout.human_line('Ann', 'Sparkie, how many people does Hall A seat?')
        await settle()
        await self.backend.replies.put(actions())
        await settle()
        voice = VoiceTasks(self.center, self.scout)
        result = voice.submit('Find how many people Hall A seats.', artifact_title='Hall A capacity')
        item = self.items.get('i1')
        self.assertEqual((item['origin'], item['owner'], item['status'], item['source']),
                         ('asked', 'sparkie', 'in_progress', {'speaker': 'Ann', 'line': 1}))
        self.assertEqual((item['task']['task_id'], item['task']['started_by'], item['task']['access']),
                         (result['task_id'], 'voice', 'full'))
        self.assertTrue(self.center.jobs[result['task_id']]['announce'], 'the voice still reports its own results')
        await settle()
        self.assertIn('handed item i1 to a worker', self.backend.requests[-1].reason)
        # The scout cannot start a second worker for it.
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['worker_already_running'])
        # Revisions from the voice keep the item's brief current; other calls reach the task center.
        revised = voice.update(result['task_id'], 'Find how many people Hall A and Hall B seat.')
        self.assertEqual(revised['revision'], 1)
        self.assertEqual(self.items.get('i1')['task']['brief'], 'Find how many people Hall A and Hall B seat.')
        self.assertEqual(voice.status(result['task_id'])['task_id'], result['task_id'])
        self.worker.release.set()
        await settle()
        self.assertEqual(self.items.get('i1')['task']['status'], 'completed')

    async def test_the_scout_never_starts_work_for_a_direct_request(self):
        self.scout.human_line('Ann', 'Sparkie, how many people does Hall A seat?')
        self.scout.sparkie_line('Good question, I am not sure.')  # the voice replied without a hand-off
        self.seed(ASKED)
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[0]['rejected'], ['voice_owns_requests'])
        self.assertEqual(self.center.jobs, {})

    async def test_a_queued_reply_hands_off_from_the_line_it_answers(self):
        # The voice answers once the floor is free, so later lines can come first.
        from types import SimpleNamespace
        self.scout.human_line('Ann', 'Sparkie, how many people does Hall A seat?')
        self.scout.human_line('Bob', 'And we still need pizza.')
        await settle()
        await self.backend.replies.put(actions())
        await settle()
        self.scout.voice = SimpleNamespace(answering={'turns': [
            {'speaker': 'Bob', 'text': 'And we still need pizza.', 'attempts': 0},
            {'speaker': 'Ann', 'text': 'Sparkie, how many people  does Hall A seat?', 'attempts': 0}]})
        VoiceTasks(self.center, self.scout).submit('Find how many people Hall A seats.')
        self.assertEqual(self.items.get('i1')['source'], {'speaker': 'Ann', 'line': 1})

    async def test_a_queued_turn_hands_off_from_its_own_line_even_when_repeated(self):
        from types import SimpleNamespace
        self.scout.human_line('Ann', 'Sparkie, book Hall A.', source_id='ann-1')
        self.scout.human_line('Bob', 'Sparkie, book Hall A.', source_id='bob-1')  # Bob repeats it
        await settle()
        await self.backend.replies.put(actions())
        await settle()
        self.scout.voice = SimpleNamespace(answering={'turns': [
            {'speaker': 'Ann', 'text': 'Sparkie, book Hall A.', 'event_id': 'ann-1', 'attempts': 0}]})
        VoiceTasks(self.center, self.scout).submit('Book Hall A.')
        self.assertEqual(self.items.get('i1')['source'], {'speaker': 'Ann', 'line': 1})

    async def test_a_hand_off_picks_the_turn_closest_to_its_request(self):
        from types import SimpleNamespace
        self.scout.human_line('Ann', 'Sparkie, review budget forecasts.', source_id='a')
        self.scout.human_line('Bob', 'Sparkie, review budget.', source_id='b')
        await settle()
        await self.backend.replies.put(actions())
        await settle()
        self.scout.voice = SimpleNamespace(answering={'turns': [
            {'speaker': 'Ann', 'text': 'Sparkie, review budget forecasts.', 'event_id': 'a', 'attempts': 0},
            {'speaker': 'Bob', 'text': 'Sparkie, review budget.', 'event_id': 'b', 'attempts': 0}]})
        VoiceTasks(self.center, self.scout).submit('review budget')
        self.assertEqual(self.items.get('i1')['source'], {'speaker': 'Bob', 'line': 2})

    async def test_a_word_inside_another_word_is_not_a_match(self):
        from types import SimpleNamespace
        self.scout.human_line('Ann', 'Art?', source_id='a')
        self.scout.human_line('Bob', 'Sparkie, forecast revenue for next quarter.', source_id='b')
        await settle()
        await self.backend.replies.put(actions())
        await settle()
        self.scout.voice = SimpleNamespace(answering={'turns': [
            {'speaker': 'Ann', 'text': 'Art?', 'event_id': 'a', 'attempts': 0},
            {'speaker': 'Bob', 'text': 'Sparkie, forecast revenue for next quarter.', 'event_id': 'b', 'attempts': 0}]})
        VoiceTasks(self.center, self.scout).submit('prepare quarterly revenue forecast')
        self.assertEqual(self.items.get('i1')['source'], {'speaker': 'Bob', 'line': 2})

    async def test_an_emoji_does_not_turn_on_character_matching(self):
        from sparkie.scout import _contains
        self.assertFalse(_contains('art', 'start 🚀'))
        self.assertTrue(_contains('查一下天气', 'Sparkie，帮我查一下天气 🙏'))

    async def test_a_chinese_hand_off_matches_the_turn_it_repeats(self):
        from types import SimpleNamespace
        self.scout.human_line('Ann', 'Sparkie，帮我订一下A厅。', source_id='a')
        self.scout.human_line('Bob', 'Sparkie，顺便查一下明天的天气。', source_id='b')
        await settle()
        await self.backend.replies.put(actions())
        await settle()
        self.scout.voice = SimpleNamespace(answering={'turns': [
            {'speaker': 'Ann', 'text': 'Sparkie，帮我订一下A厅。', 'event_id': 'a', 'attempts': 0},
            {'speaker': 'Bob', 'text': 'Sparkie，顺便查一下明天的天气。', 'event_id': 'b', 'attempts': 0}]})
        VoiceTasks(self.center, self.scout).submit('查一下明天的天气')
        self.assertEqual(self.items.get('i1')['source'], {'speaker': 'Bob', 'line': 2})

    async def test_voice_hand_off_without_a_line_still_starts_and_stops_at_shutdown(self):
        voice = VoiceTasks(self.center, self.scout)
        result = voice.submit('Look up the weather.')
        self.assertIn('task_id', result)
        self.assertEqual(self.items.snapshot()['items'], [])
        self.assertEqual(len(self.kinds('scout_handoff_pending')), 1)
        self.assertEqual(voice.submit('')['error'], 'invalid_request')
        self.scout.stop_work()
        self.assertEqual(voice.submit('Look up more.')['error'], 'session_ending')

    async def test_one_spoken_request_never_gets_two_workers(self):
        self.scout.human_line('Ann', 'Sparkie, email the venue to book Hall A.')
        await settle()
        await self.backend.replies.put(actions(ASKED))  # the scout saw the request first
        await settle()
        self.assertEqual(len(self.backend.requests), 1, 'an asked item is the voice\'s; no follow-up call')
        voice = VoiceTasks(self.center, self.scout)
        voice.submit('Email the venue to book Hall A.', artifact_title='Venue email')
        self.assertEqual(self.items.get('i2')['task']['started_by'], 'voice')
        self.scout.sparkie_line('On it, I am emailing them now.')
        await settle()
        await self.backend.replies.put(actions(SPAWN, {**SPAWN, 'item': 'i2'}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'],
                         ['voice_owns_requests', 'worker_already_running'])
        self.assertEqual(len(self.center.jobs), 1)

    async def test_a_decline_after_a_direct_request_stops_revisions(self):
        self.scout.human_line('Ann', 'Sparkie, email the venue to book Hall A.')
        await settle()
        await self.backend.replies.put(actions())
        await settle()
        VoiceTasks(self.center, self.scout).submit('Email the venue to book Hall A.')
        await settle()
        self.scout.human_line('Ann', 'No, do not change anything else.')
        await self.backend.replies.put(actions())  # the call the hand-off woke
        await settle()
        await self.backend.replies.put(actions(
            {'action': 'update', 'id': 'i1', 'said': 'Shall I also book Hall B?', 'offer': True, 'response': 'declined'},
            {'action': 'message_worker', 'item': 'i1', 'message': 'Also book Hall B.'}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['access_withdrawn'])

    async def test_a_revision_made_while_the_model_decided_is_not_overwritten(self):
        await self.spawn()
        task_id = self.items.get('i1')['task']['task_id']
        self.scout.human_line('Ann', 'Make it Hall B.')
        await settle()  # the scout is now deciding on the old brief
        VoiceTasks(self.center, self.scout).update(task_id, 'Find what Hall B seats.')
        await self.backend.replies.put(actions({'action': 'message_worker', 'item': 'i1',
                                                'message': 'Find what Hall A seats, with the source.'}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['stale_revision'])
        self.assertEqual(self.items.get('i1')['task']['brief'], 'Find what Hall B seats.')
        visible = self.scout._visible_items()[0]['task']
        self.assertEqual((visible['brief'], visible['revision']), ('Find what Hall B seats.', 1))

    async def test_closing_an_item_stops_its_worker(self):
        await self.spawn()
        self.scout.human_line('Ann', 'Sparkie, look up Hall A capacity.')
        VoiceTasks(self.center, self.scout).submit('Find how many people Hall A seats.')
        await settle()
        await self.backend.replies.put(actions(
            {'action': 'close', 'id': 'i1', 'status': 'dropped', 'note': 'Duplicate of i2, the voice hand-off.'}))
        await settle()
        self.assertEqual(self.items.get('i1')['task']['status'], 'cancelled')
        self.assertEqual(self.items.get('i2')['task']['status'], 'running')

    async def test_a_cancel_decided_before_a_revision_is_not_applied(self):
        await self.spawn()
        task_id = self.items.get('i1')['task']['task_id']
        self.scout.human_line('Ann', 'Forget it.')
        await settle()
        VoiceTasks(self.center, self.scout).update(task_id, 'Find what Hall B seats instead.')
        await self.backend.replies.put(actions({'action': 'cancel_worker', 'item': 'i1'}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['stale_revision'])
        self.assertEqual(self.items.get('i1')['task']['status'], 'running')
        self.assertIn('was revised', self.backend.requests[-1].reason)

    async def test_an_early_hand_off_gets_its_item_when_the_request_line_arrives(self):
        voice = VoiceTasks(self.center, self.scout)
        result = voice.submit('Find how many people Hall A seats.', artifact_title='Hall A')
        self.assertEqual(self.items.snapshot()['items'], [])
        self.scout.human_line('Ann', 'Sparkie, how many people does Hall A seat?')
        item = self.items.get('i1')
        self.assertEqual((item['origin'], item['source']['line'], item['task']['task_id'], item['task']['status']),
                         ('asked', 1, result['task_id'], 'queued'))
        self.worker.release.set()
        await settle()
        self.assertEqual(self.items.get('i1')['task']['status'], 'completed')

    async def test_a_drop_decided_before_a_revision_is_not_applied(self):
        await self.spawn()
        task_id = self.items.get('i1')['task']['task_id']
        self.scout.human_line('Ann', 'Forget it.')
        await settle()
        VoiceTasks(self.center, self.scout).update(task_id, 'Find what Hall B seats instead.')
        await self.backend.replies.put(actions(
            {'action': 'cancel_worker', 'item': 'i1'},
            {'action': 'close', 'id': 'i1', 'status': 'dropped', 'note': 'Ann does not need it.'}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[-1]['rejected'], ['stale_revision', 'stale_revision'])
        item = self.items.get('i1')
        self.assertEqual((item['status'], item['task']['status']), ('in_progress', 'running'))

    async def test_malformed_ids_are_rejected_and_scouting_continues(self):
        self.scout.human_line('Ann', 'Nobody knows what Hall A seats.')
        self.seed(OFFER)
        await settle()
        await self.backend.replies.put(actions({'action': 'close', 'id': [], 'status': 'done', 'note': 'x'},
                                               {**SPAWN, 'item': {'id': 'i1'}}))
        await settle()
        self.assertEqual(self.kinds('scout_call_finished')[0]['rejected'], ['unknown_item', 'unknown_item'])
        self.assertFalse(self.scout.task.done())

    async def test_a_hand_off_whose_item_cannot_be_stored_is_attached_later(self):
        self.scout.human_line('Ann', 'Sparkie, how many people does Hall A seat?')
        real_apply = self.items.apply
        self.items.apply = lambda action, lines: {'ok': False, 'error': 'persist_failed'}
        result = VoiceTasks(self.center, self.scout).submit('Find how many people Hall A seats.')
        self.assertIn('task_id', result)
        self.items.apply = real_apply
        self.scout.sparkie_line('On it.')  # any later line retries
        item = self.items.get('i1')
        self.assertEqual((item['source']['line'], item['task']['task_id']), (1, result['task_id']))
        self.assertEqual(len(self.center.jobs), 1, 'the worker is never submitted twice')

    async def test_a_document_finished_before_the_first_line_keeps_its_link(self):
        voice = VoiceTasks(self.center, self.scout)
        result = voice.submit('Draft the agenda.', artifact_title='Agenda')
        self.center.jobs[result['task_id']].update(status='completed', result='Agenda drafted.',
                                                   artifact={'source_path': 'output/agenda.md', 'content': 'x'})
        self.scout.human_line('Ann', 'Sparkie, draft the agenda.')
        task = self.items.get('i1')['task']
        self.assertEqual((task['status'], task['summary'], task['artifact']['source_path']),
                         ('completed', 'Agenda drafted.', 'output/agenda.md'))
        self.center.runners[result['task_id']].cancel()

    async def test_a_document_that_failed_to_publish_is_visible_to_the_scout(self):
        await self.spawn()
        task_id = self.items.get('i1')['task']['task_id']
        self.scout.task_changed({'task_id': task_id, 'status': 'completed', 'result': 'Wrote the draft.',
                                      'artifact_error': 'document_outside_output_roots'})
        visible = self.scout._visible_items()[0]['task']
        self.assertEqual((visible['artifact_error'], visible['model']), ('document_outside_output_roots', 'default'))
        self.assertIn('artifact_error', self.backend.requests[0].instructions)

    async def test_task_hook_ignores_unknown_and_malformed_events(self):
        self.scout.task_changed({'task_id': 'not-ours', 'status': 'completed'})
        self.scout.task_changed(None)
        self.assertEqual(self.backend.requests, [])
        self.assertEqual(len(self.kinds('scout_task_hook_failed')), 1)


class ModeTests(unittest.TestCase):
    def test_modes(self):
        with self.assertRaises(ValueError):
            Scout(None, ItemList(), MeetingTranscript(), print, mode='live')
        with self.assertRaises(ValueError):
            Scout(None, ItemList(), MeetingTranscript(), print, mode='work')
        self.assertNotIn('spawn_worker', instructions_for('shadow'))
        self.assertIn('spawn_worker', instructions_for('work'))
        self.assertNotIn('{mode}', instructions_for('work') + instructions_for('shadow'))
        quiet, proactive = instructions_for('work', 'quiet'), instructions_for('work', 'full')
        limited = instructions_for('work')
        self.assertIn('"kind": "result" | "correction" | "offer"', limited)
        self.assertIn('open_for_s', limited)
        with self.assertRaises(ValueError):
            Scout(None, ItemList(), MeetingTranscript(), print, initiative='eager')
        for placeholder in ('{start_rule}', '{speak_rule}', '{speech_kinds}', '{work_actions}'):
            self.assertNotIn(placeholder, quiet + proactive)
        self.assertIn('"correction"', quiet)
        self.assertIn('"kind": "result" | "correction"', quiet)
        self.assertIn('"offer"', proactive.split('"kind":')[1].split('\n')[0])
        self.assertIn('Never start work nobody asked for', quiet)

    def test_configured_work_mode(self):
        from sparkie.scout_backends import configured_scout
        work = {'SPARKIE_SCOUT': 'work', 'OPENROUTER_API_KEY': 'test-key'}
        with tempfile.TemporaryDirectory() as directory:
            center = object()
            scout = configured_scout(directory, lambda *a, **k: None, work, tasks=center)
            self.assertEqual((scout.mode, scout.tasks, scout.initiative), ('work', center, 'limited'))
            self.assertEqual(scout.watcher.model.model, 'typesafe/jev-1.14', 'Jev runs the fast checks by default')
            scout = configured_scout(directory, lambda *a, **k: None,
                                               {**work, 'SPARKIE_SCOUT_PROACTIVE': '1'}, tasks=center)
            self.assertEqual(scout.initiative, 'full')
            scout = configured_scout(directory, lambda *a, **k: None,
                                               {**work, 'SPARKIE_SCOUT_INITIATIVE': 'quiet'}, tasks=center)
            self.assertEqual(scout.initiative, 'quiet')
            with self.assertRaises(ValueError):
                configured_scout(directory, lambda *a, **k: None, work)
            # No key is an error that names the choices, never a silent switch to another model.
            with self.assertRaisesRegex(ValueError, 'No OPENROUTER_API_KEY.*SPARKIE_FAST_MODEL=off'):
                configured_scout(directory, lambda *a, **k: None, {'SPARKIE_SCOUT': 'work'}, tasks=center)
            scout = configured_scout(directory, lambda *a, **k: None,
                                               {'SPARKIE_SCOUT': 'work', 'SPARKIE_FAST_MODEL': 'off'}, tasks=center)
            self.assertIsNone(scout.watcher)
            scout = configured_scout(directory, lambda *a, **k: None, {**work, 'SPARKIE_FAST_MODEL': 'luna'},
                                               tasks=center)
            self.assertEqual(scout.watcher.model.model, 'openai/gpt-6-luna')
            background = Path(directory) / 'briefing.md'
            background.write_text('We teach a Python workshop; the lab VMs run Ubuntu 24.04.')
            scout = configured_scout(directory, lambda *a, **k: None,
                                               {**work, 'SPARKIE_SCOUT_CONTEXT': str(background)}, tasks=center)
            self.assertIn('the lab VMs run Ubuntu 24.04.\n>>>', scout.instructions)
            self.assertNotIn('Background the team shared', configured_scout(
                directory, lambda *a, **k: None, work, tasks=center).instructions, 'the briefing is optional')



class FakeVoice:
    def __init__(self):
        self.requests, self.withdrawn = [], []

    def queue_speech(self, request):
        self.requests.append(request)
        return True

    def withdraw_speech(self, request_id):
        self.withdrawn.append(request_id)


NOTICED = {'action': 'open', 'content': 'Nobody knows if Hall B is free on Friday', 'speaker': 'Ann', 'line': 1,
           'origin': 'noticed'}
SPEAK = {'action': 'speak', 'item': 'i1', 'kind': 'info', 'message': 'Hall B is free on Friday and seats 300.'}


class SpeakTests(unittest.IsolatedAsyncioTestCase):
    """The scout's speak action: checked when asked, checked again before the voice talks."""
    INITIATIVE = 'full'
    asyncTearDown, kinds, seed = WorkModeTests.asyncTearDown, WorkModeTests.kinds, WorkModeTests.seed

    async def asyncSetUp(self):
        await WorkModeTests.asyncSetUp(self)
        self.voice = FakeVoice()
        self.scout.voice = self.voice

    async def ask(self, *speak_actions, lines=('Is Hall B free on Friday? Nobody checked.',), seed=()):
        for line in lines:
            self.scout.human_line('Ann', line)
        self.seed(*seed)  # before the call starts, so the model sees these items
        await settle()
        await self.backend.replies.put(actions(*speak_actions))
        await settle()

    def rejected(self):
        return [f['error'] for f in self.kinds('scout_action_rejected') if f['action'] == 'speak']

    async def test_speech_is_queued_checked_again_and_never_repeated(self):
        await self.ask(SPEAK, seed=[NOTICED])
        [request] = self.voice.requests
        self.assertEqual((request.item_id, request.kind, request.message), ('i1', 'info', SPEAK['message']))
        self.assertEqual(self.scout._visible_items()[0]['speech']['status'], 'queued')
        self.assertIsNone(request.check(), 'caught up, item open, nobody owns it')
        request.done('handed_to_voice')
        self.assertEqual(self.scout._visible_items()[0]['speech']['status'], 'handed_to_voice')
        self.assertIn('"action": "speak"', self.backend.requests[0].instructions)
        # The same words are never said twice, and anything else waits out the gap.
        await self.ask(SPEAK, lines=('Okay.',))
        await self.ask({**SPEAK, 'message': 'Want me to book Hall B?', 'kind': 'offer'}, lines=('Hmm.',))
        self.assertEqual(self.rejected(), ['already_said', 'too_soon'])
        self.assertEqual(len(self.voice.requests), 1)

    async def test_what_the_voice_must_not_speak_about(self):
        seed = [NOTICED, {**NOTICED, 'content': 'Book the caterer', 'origin': 'asked'},
                {**NOTICED, 'content': 'Send the agenda', 'owner': 'person', 'owner_name': 'Bo'},
                {**NOTICED, 'content': 'Order badges'},
                {'action': 'update', 'id': 'i4', 'said': 'Shall I order badges?', 'offer': True,
                 'response': 'declined'}]
        await self.ask({**SPEAK, 'item': 'i2'}, {**SPEAK, 'item': 'i3'}, {**SPEAK, 'item': 'i4', 'kind': 'offer'},
                       {**SPEAK, 'kind': 'shout'}, {**SPEAK, 'message': ''}, seed=seed)
        self.assertEqual(self.rejected(), ['voice_owns_requests', 'item_owned_by_person', 'offer_declined',
                                           'invalid_kind', 'invalid_message'])
        self.assertEqual(self.voice.requests, [])

    async def test_lines_that_arrive_while_deciding_send_the_model_back(self):
        self.scout.human_line('Ann', 'Is Hall B free on Friday?')
        self.seed(NOTICED)
        await settle()
        self.scout.human_line('Bo', 'I just checked, it is free.')
        await self.backend.replies.put(actions(SPEAK))
        await settle()
        self.assertEqual(self.rejected(), ['not_caught_up'])
        self.assertIn('decide again', self.backend.requests[-1].full_prompt())

    async def test_one_request_waits_at_a_time_and_a_newer_one_replaces_it(self):
        await self.ask(SPEAK, seed=[NOTICED, {**NOTICED, 'content': 'Lunch numbers'}])
        first = self.voice.requests[0]
        await self.ask({**SPEAK, 'item': 'i2', 'message': 'Lunch is for 40.'}, lines=('And lunch?',))
        self.assertEqual(self.rejected(), ['speech_pending'])
        await self.ask({**SPEAK, 'message': 'Hall B is free all Friday.'}, lines=('Any news?',))
        self.assertEqual(self.voice.withdrawn, [first.request_id])
        self.assertEqual(first.check(), 'withdrawn')
        self.assertEqual(self.voice.requests[-1].check(), None)

    async def test_a_request_being_spoken_cannot_be_replaced(self):
        await self.ask(SPEAK, seed=[NOTICED])
        first = self.voice.requests[0]
        self.voice.withdraw_speech = lambda request_id: False  # the voice is saying it right now
        await self.ask({**SPEAK, 'message': 'Hall B is free all Friday.'}, lines=('Any news?',))
        self.assertEqual(self.rejected(), ['speech_in_progress'])
        self.assertIsNone(first.check())
        self.assertEqual(len(self.voice.requests), 1)

    async def test_the_last_check_before_speaking(self):
        await self.ask(SPEAK, seed=[NOTICED])
        request = self.voice.requests[0]
        self.scout.human_line('Bo', 'Wait, one more thing.')
        self.assertEqual(request.check(), 'wait', 'the scout has not read the new line')
        self.assertTrue(self.items.apply({'action': 'update', 'id': 'i1', 'owner': 'person', 'owner_name': 'Bo'},
                                         len(self.scout.transcript))['ok'])
        self.assertEqual(request.check(), 'item_owned_by_person')
        request.expires_at = 0
        self.assertEqual(request.check(), 'expired')
        request.done('not_delivered', 'expired')
        await settle()
        self.assertEqual(self.scout._visible_items()[0]['speech'],
                         {'message': SPEAK['message'], 'kind': 'info', 'status': 'not_delivered', 'reason': 'expired'})
        self.assertIn('was not delivered (expired)', self.backend.requests[-1].full_prompt())
        self.assertEqual(self.scout.pending, {})

    async def test_settled_questions_and_reworded_speech_are_not_repeated(self):
        await self.ask({**SPEAK, 'kind': 'question', 'message': 'Should I check Hall B?'}, seed=[NOTICED])
        question = self.voice.requests[0]
        self.assertTrue(self.items.apply({'action': 'close', 'id': 'i1', 'status': 'done', 'note': 'Bo checked'},
                                         len(self.scout.transcript))['ok'])
        self.assertEqual(question.check(), 'item_done')
        self.assertIsNone(self.scout._speech_blocker('i1', 'result', 'Bo found Hall B free.'))
        # Words recorded under "said" count as said, even if the scout proposed other words.
        self.scout.human_line('Ann', 'Lunch?')
        self.seed({**NOTICED, 'content': 'Lunch', 'line': 2},
                  {'action': 'update', 'id': 'i2', 'said': 'Lunch is for 40, I checked!'})
        self.assertEqual(self.scout._speech_blocker('i2', 'info', 'lunch is for 40 I checked'), 'already_said')

    async def test_no_voice_or_meeting_over_means_no_speech(self):
        self.scout.voice = None
        await self.ask(SPEAK, seed=[NOTICED])
        self.scout.voice = self.voice
        self.scout.stop_work()
        await self.ask(SPEAK, lines=('Bye.',))
        self.assertEqual(self.rejected(), ['no_voice'])
        self.assertEqual([f['reason'] for f in self.kinds('scout_action_refused')], ['work_stopped'])


class QuietModeTests(unittest.IsolatedAsyncioTestCase):
    """The default scout starts only work the room accepted and speaks only results and corrections."""
    INITIATIVE = 'quiet'
    asyncTearDown, kinds, seed, spawn = (WorkModeTests.asyncTearDown, WorkModeTests.kinds, WorkModeTests.seed,
                                         WorkModeTests.spawn)
    ask, rejected = SpeakTests.ask, SpeakTests.rejected

    async def asyncSetUp(self):
        await WorkModeTests.asyncSetUp(self)
        self.voice = FakeVoice()
        self.scout.voice = self.voice

    def work_errors(self):
        return [f['error'] for f in self.kinds('scout_action_rejected') if f['action'] == 'spawn_worker']

    async def test_an_accepted_offer_still_gets_its_worker(self):
        await self.spawn()
        self.assertEqual(self.worker.requests, [SPAWN['brief']])
        self.assertEqual(self.worker.access, ['full'])

    async def test_unrequested_research_is_refused(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        self.seed(OFFER)
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.work_errors(), ['not_requested'])
        self.assertEqual(self.worker.requests, [])
        self.assertIsNone(self.items.get('i1').get('task'))

    async def test_an_offer_nobody_answered_is_not_a_request(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        self.seed(OFFER, {'action': 'update', 'id': 'i1', 'said': 'Shall I look that up?', 'offer': True})
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.work_errors(), ['not_requested'])

    async def test_only_results_of_its_own_workers_and_corrections_are_spoken(self):
        await self.ask({**SPEAK, 'kind': 'info'}, {**SPEAK, 'kind': 'offer'}, {**SPEAK, 'kind': 'question'},
                       {**SPEAK, 'kind': 'result'}, seed=[NOTICED])
        self.assertEqual(self.rejected(), ['invalid_kind', 'invalid_kind', 'invalid_kind', 'no_worker_result'])
        self.assertEqual(self.voice.requests, [])
        fix = {**SPEAK, 'kind': 'correction', 'message': 'Correction: Hall B seats 300, not 3,000.'}
        await self.ask(fix, lines=('Okay.',))
        self.assertEqual(self.rejected()[-1], 'nothing_to_correct', 'Sparkie has said nothing yet')
        self.scout.sparkie_line('Hall B seats 3,000.')
        await self.ask({k: v for k, v in fix.items() if k != 'kind'}, lines=('Okay.',))
        self.assertEqual(self.rejected()[-1], 'invalid_kind', 'the kind is never guessed')
        await self.ask(fix, lines=('Great.',))
        [request] = self.voice.requests
        self.assertEqual((request.kind, request.message), ('correction', fix['message']))

    async def test_a_correction_may_concern_a_direct_request(self):
        self.scout.sparkie_line('The caterer is booked for Thursday.')
        await self.ask({**SPEAK, 'kind': 'correction', 'message': 'Correction: the caterer is booked for Friday.'},
                       seed=[{**NOTICED, 'content': 'Book the caterer', 'origin': 'asked'}])
        self.assertEqual(self.rejected(), [])
        self.assertEqual(len(self.voice.requests), 1)

    async def test_a_result_is_only_spoken_once_the_worker_finished(self):
        await self.spawn()
        await self.ask({**SPEAK, 'kind': 'result', 'message': 'Hall A seats 200.'}, lines=('So?',))
        self.assertEqual(self.rejected(), ['no_worker_result'])

    async def test_a_later_unanswered_offer_is_not_covered_by_an_earlier_yes(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        self.seed(OFFER, ACCEPT, {'action': 'update', 'id': 'i1', 'said': 'Shall I email the venue too?', 'offer': True})
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.work_errors(), ['not_requested'])
        self.assertFalse(self.scout._may_need_worker('i1'))

    async def test_an_interim_report_of_its_own_worker_wakes_it_and_may_be_spoken(self):
        await self.spawn()
        calls = len(self.backend.requests)
        self.worker.report(progress='Claude sent an interim report', interim='About 200, not yet verified.')
        await settle()
        self.assertEqual(len(self.backend.requests), calls + 1, 'the scout is asked what to do with it')
        task = self.scout._visible_items()[0]['task']
        self.assertEqual((task['status'], task['interim']), ('running', 'About 200, not yet verified.'))
        await self.backend.replies.put(actions(
            {**SPEAK, 'kind': 'result', 'message': 'So far it looks like about 200, still being checked.'}))
        await settle()
        self.assertEqual(self.rejected(), [])
        self.assertEqual(self.voice.requests[-1].kind, 'result')
        # The same report again is not news, and the voice never announces this worker's reports itself.
        self.worker.report(progress='Claude is searching the web')
        await settle()
        self.assertEqual(len(self.backend.requests), calls + 1)
        self.assertEqual(self.center.pending_announcements(), [])
        # Word that nothing is new wakes it again and leaves the worker's own report in place.
        self.worker.report(interim='Nothing new since the last interim report.', interim_news=False)
        await settle()
        self.assertEqual(len(self.backend.requests), calls + 2)
        task = self.scout._visible_items()[0]['task']
        self.assertEqual((task['interim'], task['interim_news']), ('About 200, not yet verified.', False))

    async def test_an_interim_report_waiting_to_be_said_is_dropped_when_the_worker_says_more(self):
        await self.spawn()
        self.worker.report(interim='About 200, not yet verified.')
        await settle()
        await self.backend.replies.put(actions({**SPEAK, 'kind': 'result', 'message': 'It looks like about 200.'}))
        await settle()
        request = self.voice.requests[-1]
        self.assertIsNone(request.check())
        self.worker.report(interim='Nothing new since the last interim report.', interim_news=False)
        await settle()
        self.assertIn(request.check(), (None, 'wait'), 'still the latest word from the worker')
        self.worker.report(interim='Confirmed on the venue page: 350.')
        await settle()
        self.assertEqual(request.check(), 'superseded')

    async def test_speech_written_from_an_interim_report_is_refused_once_the_worker_finished(self):
        await self.spawn()
        self.worker.report(interim='About 200, not yet verified.')
        await settle()  # the model is now deciding, with the interim report in front of it
        self.worker.release.set()
        await settle()
        await self.backend.replies.put(actions({**SPEAK, 'kind': 'result', 'message': 'It looks like about 200.'}))
        await settle()
        self.assertEqual(self.rejected(), ['superseded'])
        await self.backend.replies.put(actions({**SPEAK, 'kind': 'result', 'message': 'Hall A seats 200.'}))
        await settle()
        self.assertEqual(self.voice.requests[-1].message, 'Hall A seats 200.')

    async def test_a_result_of_its_own_worker_is_spoken(self):
        await self.spawn()
        self.worker.release.set()
        await settle()
        await self.backend.replies.put(actions({**SPEAK, 'kind': 'result', 'message': 'Hall A seats 200.'}))
        await settle()
        self.assertEqual(self.rejected(), [])
        self.assertEqual(self.voice.requests[-1].kind, 'result')

    async def test_queued_result_is_dropped_when_a_new_worker_replaces_it(self):
        await self.spawn()
        self.worker.release.set()
        await settle()
        await self.backend.replies.put(actions({**SPEAK, 'kind': 'result', 'message': 'Hall A seats 200.'}))
        await settle()
        [request] = self.voice.requests
        self.assertIsNone(request.check())

        old_task = self.scout.item_tasks[request.item_id]
        self.worker.release.clear()
        self.scout.human_line('Bo', 'Please confirm the capacity with facilities.')
        await settle()
        await self.backend.replies.put(actions({**SPAWN, 'brief': 'Confirm the new capacity with facilities.'}))
        await settle()
        self.assertNotEqual(old_task, self.scout.item_tasks[request.item_id])
        self.assertEqual(request.check(), 'worker_result_superseded')



class LimitedModeTests(unittest.IsolatedAsyncioTestCase):
    """The default: researches a need nobody handled for a minute, offers help at most every five minutes."""
    INITIATIVE = 'limited'
    asyncTearDown, kinds, seed, spawn = (WorkModeTests.asyncTearDown, WorkModeTests.kinds, WorkModeTests.seed,
                                         WorkModeTests.spawn)
    ask, rejected = SpeakTests.ask, SpeakTests.rejected
    work_errors = QuietModeTests.work_errors

    async def asyncSetUp(self):
        await WorkModeTests.asyncSetUp(self)
        self.voice = FakeVoice()
        self.scout.voice = self.voice
        self.now = 0.0
        self.scout.transcript.clock = self.scout.clock = lambda: self.now

    async def try_research(self):
        await self.backend.replies.put(actions(SPAWN))
        await settle()

    async def test_research_for_an_unhandled_need_waits_about_a_minute(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        self.seed(OFFER)
        await settle()
        await self.try_research()
        self.assertEqual(self.work_errors(), ['too_early'])
        self.assertEqual(self.worker.requests, [])
        self.now = 61.0
        self.scout.human_line('Bo', 'Anyway, the agenda.')
        await settle()
        self.assertEqual(json.loads(self.backend.requests[-1].items)[0]['open_for_s'], 61)
        await self.try_research()
        self.assertEqual(self.worker.requests, [SPAWN['brief']])
        self.assertEqual(self.worker.access, ['research'], 'unrequested work never gets full access')

    async def test_opening_a_need_sets_a_reminder_for_when_research_may_start(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        await settle()
        with patch.object(self.scout, '_wake_later') as wake:
            await self.backend.replies.put(actions(OFFER))
            await settle()
        [(seconds, reason)] = [c.args for c in wake.call_args_list]
        self.assertEqual((seconds, 'i1' in reason), (61.0, True))

    async def test_a_declined_offer_is_not_done_anyway(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        self.seed(OFFER, {**ACCEPT, 'response': 'declined'})
        self.now = 120.0
        await settle()
        await self.try_research()
        self.assertEqual(self.work_errors(), ['too_early'])
        self.assertEqual(self.worker.requests, [])

    async def test_an_old_yes_does_not_give_research_full_access(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        self.seed(OFFER, ACCEPT, {'action': 'update', 'id': 'i1', 'said': 'Shall I email the venue too?', 'offer': True})
        self.now = 120.0
        await settle()
        await self.try_research()
        self.assertEqual(self.worker.access, ['research'])

    async def test_a_need_given_back_gets_its_reminder(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats. Bo, can you check?')
        self.seed({**OFFER, 'owner': 'person', 'owner_name': 'Bo'})
        await settle()
        with patch.object(self.scout, '_wake_later') as wake:
            await self.backend.replies.put(actions({'action': 'update', 'id': 'i1', 'owner': 'nobody'}))
            await settle()
        self.assertEqual(len(wake.call_args_list), 1)

    async def test_the_reminder_only_wakes_the_scout_for_a_need_still_unhandled(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats.')
        await settle()
        with patch.object(self.scout, '_wake_later') as wake:
            await self.backend.replies.put(actions(OFFER))
            await settle()
        check = wake.call_args.kwargs['check']
        self.now = 61.0
        self.assertTrue(check())
        self.assertTrue(self.items.apply({'action': 'update', 'id': 'i1', 'owner': 'person', 'owner_name': 'Bo'},
                                         len(self.scout.transcript))['ok'])
        self.assertFalse(check(), 'Bo took it on meanwhile')

    async def test_a_newer_unanswered_offer_cannot_redirect_a_full_access_worker(self):
        await self.spawn()
        self.seed({'action': 'update', 'id': 'i1', 'said': 'Shall I email the venue too?', 'offer': True})
        self.scout.human_line('Ann', 'Hmm.')
        await settle()
        await self.backend.replies.put(actions({'action': 'message_worker', 'item': 'i1',
                                                'message': 'Also email the venue to book Hall A.'}))
        await settle()
        self.assertEqual([f['error'] for f in self.kinds('scout_action_rejected')], ['access_withdrawn'])
        self.assertEqual(self.worker.revisions, [])

    async def test_a_need_someone_took_on_is_never_researched(self):
        self.scout.human_line('Ann', 'Nobody knows how many people Hall A seats. Bo, can you check?')
        self.seed({**OFFER, 'owner': 'person', 'owner_name': 'Bo'})
        self.now = 120.0
        await settle()
        await self.try_research()
        self.assertEqual(self.worker.requests, [])

    async def test_an_accepted_offer_starts_at_once(self):
        await self.spawn()
        self.assertEqual((self.worker.requests, self.worker.access), ([SPAWN['brief']], ['full']))

    async def test_offers_are_rare_and_questions_or_facts_never_unprompted(self):
        offer = {**SPEAK, 'kind': 'offer', 'message': 'Want me to check whether Hall B is free on Friday?'}
        await self.ask({**SPEAK, 'kind': 'question'}, {**SPEAK, 'kind': 'info'}, offer, seed=[NOTICED])
        self.assertEqual(self.rejected(), ['invalid_kind', 'invalid_kind'])
        self.voice.requests[0].done('handed_to_voice')
        self.now = 100.0
        self.scout.human_line('Ann', 'Lunch?')
        self.seed({**NOTICED, 'content': 'Lunch numbers', 'line': 2})
        second = {**SPEAK, 'item': 'i2', 'kind': 'offer', 'message': 'Shall I count lunch orders?'}
        await self.ask(second, lines=('Hmm.',))
        self.assertEqual(self.rejected()[-1], 'offer_too_soon')
        self.now = 400.0
        await self.ask(second, lines=('So?',))
        self.assertEqual(len(self.voice.requests), 2)


class AnswerWorker(HeldWorker):
    """A held worker whose answer the test sets, for example a claim check's verdict line."""
    answer = 'Hall A seats 200 (facilities page).'

    async def run_with_progress(self, *args, **kwargs):
        await super().run_with_progress(*args, **kwargs)
        return self.answer


BLOCKER = {**OFFER, 'blocking': True, 'task_type': 'lookup'}
CLAIM = {'action': 'open', 'kind': 'claim', 'content': 'Hall A seats 200', 'speaker': 'Ann', 'line': 1,
         'origin': 'noticed'}
CHECK = {'action': 'spawn_worker', 'item': 'i1', 'title': 'Check Hall A capacity',
         'brief': 'Ann said Hall A seats 200. Check the venue page.'}
CONTRADICTED = ('The venue page lists 120 seats.\n'
                '{"verdict": "contradicted", "source": "https://venue.example/hall-a", "evidence": "Capacity: 120"}')
FIX = {'action': 'speak', 'item': 'i1', 'kind': 'fact_correction',
       'message': 'I think Hall A seats 120, not 200; the venue page says 120.'}


class JuniorModeTests(unittest.IsolatedAsyncioTestCase):
    """A fast junior: offers once to do blocking, junior-sized work (even work a person took on for later,
    where only their yes counts), starts it only after a yes, and corrects a claim only with evidence.
    These run without fast checks; FastCheckTests covers the same rules with them."""
    INITIATIVE = 'junior'
    asyncTearDown, kinds, seed = WorkModeTests.asyncTearDown, WorkModeTests.kinds, WorkModeTests.seed
    ask, rejected = SpeakTests.ask, SpeakTests.rejected
    work_errors = QuietModeTests.work_errors

    async def asyncSetUp(self):
        await WorkModeTests.asyncSetUp(self)
        self.worker = self.center.worker = AnswerWorker()
        self.voice = FakeVoice()
        self.scout.voice = self.voice
        self.now = 0.0
        self.scout.transcript.clock = self.scout.clock = lambda: self.now

    async def finish_worker(self):
        self.worker.release.set()
        await settle()
        await self.backend.replies.put(actions())  # the call the finished worker woke changes nothing
        await settle()

    def deliver_last(self):
        self.voice.requests[-1].done('handed_to_voice')

    # --- Rule 2: offer junior work that blocks the meeting ---------------------------------------

    async def test_a_need_starts_only_after_a_yes(self):
        self.scout.human_line('Ann', 'We cannot pick a room until we know how many Hall A seats.')
        self.seed(BLOCKER)
        await settle()
        await self.backend.replies.put(actions(SPAWN))
        await settle()
        self.assertEqual(self.work_errors(), ['not_requested'], 'work needs consent; only a doubt does not')
        self.assertEqual(self.worker.requests, [])

    async def test_needs_that_are_not_blocking_or_not_junior_work_are_left_alone(self):
        self.scout.human_line('Ann', 'At some point we should rethink the whole workshop format.')
        self.seed({**BLOCKER, 'blocking': False}, {**BLOCKER, 'task_type': 'other', 'content': 'Rethink the format'})
        await settle()
        await self.backend.replies.put(actions(SPAWN, {**SPAWN, 'item': 'i2'},
                                               {**SPEAK, 'kind': 'offer', 'message': 'Shall I rethink it?', 'item': 'i2'}))
        await settle()
        self.assertEqual(self.work_errors(), ['not_requested', 'not_requested'])
        self.assertEqual(self.rejected(), ['not_junior_work'])
        self.assertEqual((self.worker.requests, self.voice.requests), ([], []))

    async def test_work_someone_is_doing_now_gets_no_offer_and_no_look_up(self):
        self.scout.human_line('Bo', 'Let me look up Hall A right now.')
        self.seed({**BLOCKER, 'owner': 'person', 'owner_name': 'Bo', 'owner_when': 'now'})
        await settle()
        await self.backend.replies.put(actions(SPAWN, {**SPEAK, 'kind': 'offer', 'message': 'I can check now.'}))
        await settle()
        self.assertEqual(self.work_errors(), ['item_owned_by_person'])
        self.assertEqual(self.rejected(), ['item_owned_by_person'])

    async def test_work_claimed_for_later_gets_one_offer_and_only_the_owners_yes_counts(self):
        self.scout.human_line('Ann', 'We need Hall A capacity before we decide.')
        self.scout.human_line('Bo', "I'll check after this meeting.")
        claimed = {**BLOCKER, 'owner': 'person', 'owner_name': 'Bo', 'owner_when': 'later'}
        offer = {**SPEAK, 'kind': 'offer', 'message': 'I can check Hall A now, it takes a minute.'}
        await self.ask(offer, lines=(), seed=[claimed])
        self.assertEqual((self.work_errors(), self.rejected()), ([], []))
        self.deliver_last()
        self.scout.sparkie_line('I can check Hall A now, it takes a minute.')
        self.scout.human_line('Ann', 'Sure, go ahead.')  # line 4: not the owner
        self.seed({'action': 'update', 'id': 'i1', 'said': offer['message'], 'offer': True, 'response': 'accepted',
                   'response_line': 4})
        self.now = 30.0
        await self.ask(SPAWN, {**offer, 'message': 'Want me to check it now?'}, lines=('Okay.',))
        self.assertEqual((self.work_errors(), self.rejected()), (['not_requested'], ['already_offered']), 'Ann is not Bo')
        self.assertEqual(self.scout._access(self.items.get('i1')), 'research')
        self.scout.human_line('Bo', 'Yes please, go ahead.')  # line 6: the owner
        self.seed({'action': 'update', 'id': 'i1', 'response': 'accepted', 'response_line': 6})
        await self.ask(SPAWN, lines=())
        self.assertEqual(self.worker.access, ['full'])
        self.assertEqual(self.items.get('i1')['owner'], 'person', 'the need stays theirs')
        await self.finish_worker()
        await self.ask({**SPEAK, 'kind': 'result', 'message': 'Hall A seats 200.'}, lines=('Any news?',))
        self.assertEqual(self.voice.requests[-1].kind, 'result')

    async def test_a_silent_claim_check_is_never_told_as_a_result(self):
        await self.start_check('{"verdict": "supported", "source": "https://venue.example/hall-a"}')
        await self.ask({**SPEAK, 'kind': 'result', 'message': 'Hall A does seat 200.'}, lines=('Hmm.',))
        self.assertEqual(self.rejected(), ['not_accepted'])

    async def test_plan_fields_need_fast_checks(self):
        self.scout.human_line('Ann', 'We cannot pick a room until we know how many Hall A seats.')
        self.seed(BLOCKER)
        await settle()
        await self.backend.replies.put(actions({**SPEAK, 'kind': 'offer', 'message': 'I can check now.',
                                                'drop_if': ['Bo already knows']}))
        await settle()
        self.assertEqual(self.rejected(), ['unexpected_field'])

    async def test_two_declined_offers_in_a_row_pause_offers(self):
        self.scout.human_line('Ann', 'We need the Hall A capacity and the catering price.')
        self.seed(BLOCKER, {**BLOCKER, 'content': 'Catering price'}, {**BLOCKER, 'content': 'Parking rules'})
        for item in ('i1', 'i2'):
            self.scout.human_line('Ann', 'No thanks.')
            self.seed({'action': 'update', 'id': item, 'said': 'I can check that now.', 'offer': True,
                       'response': 'declined', 'response_line': len(self.scout.transcript)})
        offer = {**SPEAK, 'item': 'i3', 'kind': 'offer', 'message': 'I can look up the parking rules now.'}
        await self.ask(offer, lines=('Anyway.',))
        self.assertEqual(self.rejected(), ['offers_paused'])
        self.now = 601.0
        await self.ask(offer, lines=('So, parking?',))
        self.assertEqual(len(self.voice.requests), 1)

    # --- Rule 3: check doubtful claims silently, correct only with evidence -------------------------

    async def start_check(self, answer=CONTRADICTED):
        self.worker.answer = answer
        self.scout.human_line('Ann', 'Hall A seats 200, so we are fine.')
        self.seed(CLAIM)
        await settle()
        await self.backend.replies.put(actions(CHECK))
        await settle()
        await self.finish_worker()

    async def test_a_claim_is_checked_silently_with_a_verdict_code_asks_for(self):
        await self.start_check()
        self.assertTrue(self.worker.requests[0].startswith(CHECK['brief']))
        self.assertIn('"verdict": "contradicted" | "supported" | "unclear"', self.worker.requests[0])
        self.assertEqual(self.worker.access, ['research'])
        task = json.loads(self.backend.requests[-1].items)[0]['task']
        self.assertEqual(task['verdict'], {'verdict': 'contradicted', 'source': 'https://venue.example/hall-a',
                                           'evidence': 'Capacity: 120'})

    async def test_a_verdict_in_a_code_fence_counts(self):
        # Seen from a real Claude worker in the junior replay of 2026-12-08.
        await self.start_check('Sources: devguide.\n\n```json\n' + CONTRADICTED.splitlines()[-1] + '\n```')
        self.assertEqual(json.loads(self.backend.requests[-1].items)[0]['task']['verdict']['verdict'], 'contradicted')

    async def test_a_correction_needs_a_sourced_contradiction(self):
        await self.start_check('{"verdict": "supported", "source": "https://venue.example/hall-a"}')
        await self.ask(FIX, lines=('Great.',))
        self.assertEqual(self.rejected(), ['no_evidence'])
        self.assertEqual(self.voice.requests, [])

    async def test_a_verdict_without_a_source_is_not_evidence(self):
        await self.start_check('{"verdict": "contradicted"}')
        await self.ask(FIX, lines=('Great.',))
        self.assertEqual(self.rejected(), ['no_evidence'])

    async def test_a_contradicted_claim_is_corrected_once(self):
        await self.start_check()
        self.now = 10.0
        await self.ask(FIX, lines=('Great.',))
        self.assertEqual(self.rejected(), [])
        self.assertIsNone(self.voice.requests[0].check())
        self.deliver_last()
        self.now = 40.0
        await self.ask({**FIX, 'message': 'Again, Hall A seats only 120.'}, lines=('Okay.',))
        self.assertEqual(self.rejected(), ['already_corrected'])

    async def test_a_late_correction_must_name_the_decision_it_changes(self):
        await self.start_check()
        self.scout.human_line('Bo', 'Then we book Hall A for 150 people.')
        self.seed({**BLOCKER, 'content': 'Book a hall for 150 people', 'line': 2, 'blocking': False})
        self.now = 45.0
        await self.ask(FIX, lines=('Next topic: lunch.',))
        await self.ask({**FIX, 'affects': 'i9'}, lines=('Sandwiches?',))
        self.assertEqual(self.rejected(), ['moved_on', 'unknown_affects'])
        await self.ask({**FIX, 'affects': 'i2', 'message': 'Quick note on Hall A from earlier: it seats 120.'},
                       lines=('Sure.',))
        self.assertEqual(len(self.voice.requests), 1)
        self.assertEqual(self.voice.requests[0].affects, 'i2')
        self.seed({'action': 'close', 'id': 'i2', 'status': 'dropped', 'note': 'No longer booking.'})
        self.assertEqual(self.voice.requests[0].check(), 'moved_on', 'checked again right before speaking')

    async def test_a_claim_settled_meanwhile_is_not_corrected(self):
        await self.start_check()
        self.seed({'action': 'close', 'id': 'i1', 'status': 'done', 'note': 'Bo corrected it: 120 seats.'})
        await self.ask(FIX, lines=('Right, 120.',))
        self.assertEqual(self.rejected(), ['item_done'])

    def test_junior_instructions_and_configuration(self):
        from sparkie.scout_backends import configured_scout
        junior = instructions_for('work', 'junior')
        self.assertIn('"kind": "result" | "correction" | "offer" | "fact_correction"', junior)
        for placeholder in ('{start_rule}', '{speak_rule}', '{speech_kinds}', '{work_actions}'):
            self.assertNotIn(placeholder, junior)
        self.assertIn('(except an offer, or a result they accepted, for one they took on for later)', junior)
        self.assertNotIn('fact_correction', instructions_for('work', 'limited'))
        with tempfile.TemporaryDirectory() as directory:
            scout = configured_scout(directory, lambda *a, **k: None,
                                               {'SPARKIE_SCOUT': 'work', 'SPARKIE_SCOUT_INITIATIVE': 'junior',
                                                'SPARKIE_FAST_MODEL': 'off'}, tasks=object())
            self.assertEqual(scout.initiative, 'junior')


class JuniorItemFieldTests(unittest.TestCase):
    def setUp(self):
        self.items = ItemList()

    def test_fields_are_validated(self):
        base = {'action': 'open', 'content': 'Hall A capacity', 'speaker': 'Ann', 'line': 1, 'origin': 'noticed'}
        bad = [({**base, 'kind': 'rumor'}, 'invalid_kind'),
               ({**base, 'kind': 'claim', 'owner': 'person', 'owner_name': 'Bo'}, 'invalid_claim'),
               ({**base, 'kind': 'claim', 'blocking': True}, 'need_field_on_claim'),
               ({**base, 'blocking': 'yes'}, 'invalid_blocking'),
               ({**base, 'task_type': 'research'}, 'invalid_task_type'),
               ({**base, 'owner_when': 'later'}, 'owner_when_without_person')]
        for action, error in bad:
            self.assertEqual(self.items.apply(action, 1), {'ok': False, 'error': error})
        self.assertTrue(self.items.apply({**base, 'blocking': True, 'task_type': 'lookup', 'owner': 'person',
                                          'owner_name': 'Bo', 'owner_when': 'later'}, 1)['ok'])
        self.assertEqual(self.items.apply({'action': 'update', 'id': 'i1', 'response_line': 1}, 1)['error'],
                         'response_line_without_response')
        self.assertTrue(self.items.apply({'action': 'update', 'id': 'i1', 'owner': 'nobody'}, 1)['ok'])
        self.assertIsNone(self.items.get('i1')['owner_when'], 'a new owner says again when')

    def test_items_without_junior_fields_are_unchanged(self):
        self.items.apply({'action': 'open', 'content': 'x', 'speaker': 'Ann', 'line': 1, 'origin': 'noticed'}, 1)
        self.assertFalse({'kind', 'blocking', 'task_type', 'owner_when'} & set(self.items.get('i1')))


if __name__ == '__main__':
    unittest.main()
