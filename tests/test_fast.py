"""Fast checks: watches on Sparkie's plans, offers, workers and standing in the room (fast.py, scout.py)."""
import asyncio
import json
import tempfile
import unittest

import httpx

from sparkie.scout import Scout, MeetingTranscript
from sparkie.scout_replay import load_meeting, load_reactions
from sparkie.fast import SCOPE, FastModelError, JevModel, LunaModel, Watch, Watcher, configured_fast_model
from sparkie.items import ItemList
from sparkie.task_center import TaskCenter, TranscriptLedger
from sparkie.wake_router import FastWakeRouter, WakeRouterError
from test_scout_work import BLOCKER, FIX, SPEAK, AnswerWorker, FakeVoice, ScriptedBackend, actions, settle


class FakeFast:
    """Answers a rule's probability (1.0 unless given) for a statement when its words are in the NEW lines, else 0.0."""
    model, timeout = 'fake-fast', 1.0

    def __init__(self):
        self.rules, self.calls, self.fail = [], [], False

    def when(self, key, words, p=1.0):
        self.rules.append((key, words.lower(), p))

    async def ask(self, state, questions):
        await asyncio.sleep(0)
        self.calls.append((state, questions))
        if self.fail:
            raise FastModelError('timeout')
        new = state.split('NEW lines:\n', 1)[1].lower()
        return {key: max([p for k, words, p in self.rules if k == key and words in new], default=0.0)
                for key in questions}

    async def close(self):
        pass


LATER = {**BLOCKER, 'owner': 'person', 'owner_name': 'Bo', 'owner_when': 'later'}
ON_YES = {'title': 'Hall A capacity', 'brief': 'Find how many people Hall A seats, with the source.'}
OFFER = {**SPEAK, 'kind': 'offer', 'message': 'I can check Hall A now, it takes a minute.',
         'drop_if': ['Bo says he already knows the capacity'], 'on_yes': ON_YES}


class FastCheckTests(unittest.IsolatedAsyncioTestCase):
    """The junior with fast checks: plans wait for a 0.1 s check instead of the scout, and the
    answers people give are acted on by code at once."""
    def kinds(self, kind):
        return [f for k, f in self.events if k == kind]

    def seed(self, *list_actions):
        for action in list_actions:
            self.assertTrue(self.items.apply(action, len(self.scout.transcript))['ok'])

    def rejected(self):
        return [f['error'] for f in self.kinds('scout_action_rejected') if f['action'] == 'speak']

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.events, self.backend, self.worker, self.items = [], ScriptedBackend(), AnswerWorker(), ItemList()
        self.fast, self.voice, self.now = FakeFast(), FakeVoice(), 0.0
        self.scout = None

        def emit(kind, **fields):
            self.events.append((kind, fields))
            if kind == 'background_task' and self.scout is not None:
                self.scout.task_changed(fields)

        self.center = TaskCenter(TranscriptLedger(self.directory.name), self.worker, emit)
        self.scout = Scout(self.backend, self.items, MeetingTranscript(clock=lambda: self.now), emit,
                                     mode='work', tasks=self.center, initiative='junior', fast=self.fast,
                                     clock=lambda: self.now)
        self.scout.voice = self.voice
        self.scout.start()

    async def asyncTearDown(self):
        self.worker.release.set()
        await self.scout.close()
        await self.center.close()
        self.directory.cleanup()

    async def plan(self, *speak, seed=(LATER,), lines=('We need Hall A capacity.', "Bo: I'll check after this.")):
        for line in lines:
            self.scout.human_line('Ann', line)
        self.seed(*seed)
        await settle()
        await self.backend.replies.put(actions(*speak))
        await settle()

    async def offered(self, **on_yes):
        """An offer to Bo, spoken: code records it and watches for his answer."""
        await self.plan({**OFFER, 'on_yes': {**ON_YES, **on_yes}})
        request = self.voice.requests[-1]
        self.assertIsNone(request.check())
        request.done('handed_to_voice')
        self.scout.sparkie_line(request.message)
        await settle()
        self.backend.replies.put_nowait(actions())  # calls the new lines and pokes wake; they change nothing
        self.backend.replies.put_nowait(actions())

    async def line(self, speaker, text, *, read=False):
        self.scout.human_line(speaker, text)
        await settle()
        if read:  # let the scout's call on this line finish, changing nothing
            await self.backend.replies.put(actions())
            await settle()

    # --- Plans ------------------------------------------------------------------------------------

    async def test_lines_said_while_deciding_are_checked_not_refused(self):
        self.scout.human_line('Ann', 'We need Hall A capacity.')
        self.seed(LATER)
        await settle()
        self.scout.human_line('Lee', 'Also, parking is in the east garage.')  # arrives mid-call
        await self.backend.replies.put(actions(OFFER))
        await settle()
        self.assertEqual(self.rejected(), [])
        request = self.voice.requests[0]
        self.assertIsNone(request.check(), 'the fast check read the new line and kept the plan')
        self.assertIn('NEW lines:\nLee: Also, parking', self.fast.calls[-1][0])
        self.scout.human_line('Mei', 'Sandwiches?')
        self.assertEqual(request.check(), 'wait', 'until the fast check reads it, not until the scout does')
        await settle()
        self.assertIsNone(request.check())

    async def test_a_plan_is_dropped_when_a_condition_comes_true(self):
        self.fast.when('drop0', 'already know')
        await self.plan(OFFER)
        await self.line('Bo', 'Actually I already know, it seats 200.')
        self.assertEqual(self.voice.requests[0].check(), 'drop_if: Bo says he already knows the capacity')
        self.voice.requests[0].done('not_delivered', self.voice.requests[0].check())
        self.assertEqual(self.scout.pending, {})

    async def test_an_unsure_drop_keeps_the_plan(self):
        self.fast.when('drop0', 'already know', p=.6)  # dropping a useful plan costs more than a late one
        await self.plan(OFFER)
        await self.line('Bo', 'Maybe I already know, not sure.')
        self.assertIsNone(self.voice.requests[0].check())

    async def test_a_cue_line_the_plan_does_not_answer_keeps_it_held(self):
        self.fast.when('cue', 'seats')
        await self.plan({**OFFER, 'deliver_when': {'cue': 'someone asks how many people Hall A seats'}})
        await self.line('Mei', 'Hall A seats are comfy, by the way.')
        self.assertEqual(self.voice.requests[0].check(), 'wait')

    async def test_a_cue_said_mid_sentence_waits_for_the_sentence_to_end(self):
        # Live 2026-12-09: a breath after "...who measured that or" released the offer, and it ran into the
        # rest of the sentence and was cut off.
        self.fast.when('cue', 'measured')
        for words in ('measured', 'languages'):
            self.fast.when('fits', words)
        await self.plan({**OFFER, 'deliver_when': {'cue': 'someone says they do not remember who measured it'}})
        request = self.voice.requests[0]
        await self.line('Ann', "But honestly, I don't remember who measured that or")
        self.assertEqual(request.check(), 'wait', 'the speaker is mid-sentence')
        await self.line('Ann', 'how many languages.')  # ends it; the cue itself is not in this line
        self.assertIsNone(request.check())

    async def test_the_line_that_cues_a_plan_does_not_also_settle_it(self):
        # Live 2026-12-09: on the cue line itself "settled" scored 0.58 and 0.60, against a 0.7 drop.
        for key in ('cue', 'fits'):
            self.fast.when(key, 'measured')
        self.fast.when('settled', 'measured', p=.8)
        await self.plan({**OFFER, 'deliver_when': {'cue': 'someone says they do not remember who measured it'}})
        await self.line('Ann', "Honestly, I don't remember who measured that.")
        self.assertIsNone(self.voice.requests[0].check())

    async def test_a_cue_heard_mid_sentence_is_not_released_if_the_plan_stops_fitting(self):
        self.fast.when('cue', 'measured')
        self.fast.when('fits', 'measured')
        await self.plan({**OFFER, 'deliver_when': {'cue': 'someone says they do not remember who measured it'}})
        request = self.voice.requests[0]
        await self.line('Ann', "I don't remember who measured that, but")
        await self.line('Ann', 'Bo already looked it up.')
        self.assertEqual(request.check(), 'wait')

    async def test_a_held_plan_waits_for_its_cue_and_lets_the_room_answer_first(self):
        self.fast.when('cue', 'how many seats')
        self.fast.when('fits', 'how many seats')
        await self.plan({**OFFER, 'deliver_when': {'cue': 'someone asks how many people Hall A seats',
                                                   'unanswered_for_s': 3}})
        request = self.voice.requests[0]
        await self.line('Lee', 'Lunch next.')
        self.assertEqual(request.check(), 'wait')
        self.assertGreater(request.expires_at, 500, 'a held plan waits up to ten minutes')
        self.now = 10.0
        await self.line('Mei', 'Wait, how many seats does Hall A have?')
        self.assertEqual(request.check(), 'wait', 'nobody had time to answer yet')
        self.now = 14.0
        self.assertIsNone(request.check())

    async def test_plans_are_typed(self):
        await self.plan({**OFFER, 'drop_if': []}, {k: v for k, v in OFFER.items() if k != 'on_yes'},
                        {**OFFER, 'deliver_when': {'cue': 'x', 'unanswered_for_s': 60}},
                        {**OFFER, 'on_yes': {**ON_YES, 'model': 'gpt'}}, {**FIX, 'drop_if': ['x'], 'on_yes': ON_YES})
        self.assertEqual(self.rejected(), ['invalid_drop_if', 'invalid_on_yes', 'invalid_deliver_when',
                                           'invalid_model', 'on_yes_without_offer'])

    async def test_a_failed_check_falls_back_to_waiting_for_the_scout(self):
        await self.plan(OFFER)
        request = self.voice.requests[0]
        self.fast.fail = True
        await self.line('Bo', 'Hmm.')
        self.assertTrue(request.watch.failed)
        self.assertEqual(request.check(), 'wait', 'the scout has not read the line either')
        await self.backend.replies.put(actions())
        await settle()
        self.assertIsNone(request.check(), 'the scout read it and kept the plan')
        self.assertEqual([f['error'] for f in self.kinds('fast_check_failed') if f['watch'].startswith('plan')],
                         ['timeout'])

    # --- Answers to offers ---------------------------------------------------------------------------

    async def test_the_owners_yes_starts_the_worker_at_once(self):
        self.fast.when('yes', 'yes please')
        await self.offered()
        said = self.items.get('i1')['said']
        self.assertEqual([(s['text'], s['offer']) for s in said], [(OFFER['message'], True)], 'code recorded it')
        await self.line('Ann', 'Oh yes please, that helps.')  # not Bo: his need, his yes
        self.assertEqual(self.worker.requests, [])
        await self.line('Bo', 'Yes please, go ahead.')
        self.assertEqual(self.worker.requests, [ON_YES['brief']])
        self.assertEqual(self.worker.access, ['full'])
        self.assertEqual(self.items.get('i1')['said'][-1]['response'], 'accepted')
        self.assertEqual(self.items.get('i1')['said'][-1]['response_line'], len(self.scout.transcript))
        self.assertEqual([f['accepted'] for f in self.kinds('fast_offer_answered')], [True])

    async def test_a_yes_can_be_followed_by_the_one_question_the_brief_needs(self):
        self.fast.when('yes', 'sure')
        self.fast.when('answered', 'main hall')
        await self.offered(ask='Just the main hall, or all rooms?')
        await self.line('Bo', 'Sure.')
        question = self.voice.requests[-1]
        self.assertEqual((question.kind, question.reply, question.message), ('question', True,
                                                                              'Just the main hall, or all rooms?'))
        self.assertIsNone(question.check(), 'a reply in the exchange waits out no gap')
        question.done('handed_to_voice')
        self.scout.sparkie_line(question.message)
        await self.line('Bo', 'Just the main hall.')
        [brief] = self.worker.requests
        self.assertTrue(brief.startswith(ON_YES['brief']))
        self.assertIn('Bo answered: "Just the main hall."', brief)

    async def test_an_accepted_offer_can_carry_the_owners_accounts(self):
        self.fast.when('yes', 'yes please')
        await self.offered(accounts=True)
        await self.line('Bo', 'Yes please, go ahead.')
        self.assertEqual((self.worker.access, self.worker.accounts), (['full'], [True]))

    async def test_a_malformed_model_or_accounts_in_an_offer_is_refused_and_the_scout_keeps_going(self):
        await self.plan({**OFFER, 'on_yes': {**ON_YES, 'model': []}},
                        {**OFFER, 'on_yes': {**ON_YES, 'accounts': 'yes'}})
        self.assertEqual(self.rejected(), ['invalid_model', 'invalid_accounts'])
        self.assertIsNotNone(self.scout.task)
        self.assertFalse(self.scout.task.done(), 'a bad value is refused, never a crash of the loop')

    async def test_a_no_is_recorded_and_starts_nothing(self):
        self.fast.when('no', 'no thanks')
        await self.offered()
        await self.line('Bo', "No thanks, I'll do it later.")
        self.assertEqual(self.items.get('i1')['said'][-1]['response'], 'declined')
        self.assertEqual(self.worker.requests, [])

    async def test_the_room_can_call_off_a_running_worker(self):
        self.fast.when('yes', 'yes please')
        self.fast.when('not_needed', 'never mind')
        await self.offered()
        await self.line('Bo', 'Yes please.')
        await self.line('Bo', 'Actually never mind, the venue emailed me.')
        await settle()
        self.assertEqual([job['status'] for job in self.center.jobs.values()], ['cancelled'])
        self.assertEqual(self.scout.task_watches, {})

    async def test_a_stop_said_to_someone_else_leaves_the_worker_running(self):
        self.fast.when('yes', 'yes please')
        self.fast.when('stop', 'stop it')  # banter at Lee's joke: a stop, but not said to Sparkie
        await self.offered()
        await self.line('Bo', 'Yes please.')
        await self.line('Mei', 'Ha, stop it. Anyway, parking.')
        await settle()
        self.assertNotIn('cancelled', [job['status'] for job in self.center.jobs.values()])
        self.assertEqual(len(self.scout.task_watches), 1)

    # --- Standing in the room ------------------------------------------------------------------------

    async def test_the_room_can_ask_sparkie_to_hold_back_and_invite_it_back(self):
        for key in ('to_sparkie', 'hold_back', 'new_request', 'lasting'):
            self.fast.when(key, 'sparkie, no more suggestions')
        self.fast.when('hold_back', 'stop, stop')  # laughter at a joke: not said to Sparkie
        for key in ('to_sparkie', 'invited'):
            self.fast.when(key, 'feel free to jump in')
        await self.line('Mei', "Stop, stop, I can't breathe.", read=True)
        self.assertIsNone(self.scout.muted)
        await self.line('Ann', 'Sparkie, no more suggestions for now.', read=True)
        self.assertEqual(self.scout.muted[0], 'offers')
        await self.backend.replies.put(actions())  # the scout is told; it changes nothing
        await settle()
        await self.plan(OFFER, lines=('We need Hall A capacity.',))
        self.assertEqual(self.rejected(), ['room_said_hold_back'])
        self.assertIn('holding back on offers, as the room asked', self.scout._room_watch().holding(),
                      'the fast model is told, so the old request does not fire again')
        await self.line('Ann', 'Sparkie, feel free to jump in again.')
        self.assertIsNone(self.scout.muted)


class WatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_state_shows_what_is_held_earlier_lines_and_new_lines(self):
        transcript, fast, seen = MeetingTranscript(clock=lambda: 0.0), FakeFast(), []
        for n in range(12):
            transcript.add('Ann', f'line {n + 1}')
        watcher = Watcher(fast, transcript, lambda *a, **k: None)
        watch = watcher.add(Watch('plan', 'Sparkie plans to say X.', {'q': 'x'},
                                  lambda answers, upto: seen.append(upto), checked=10))
        await settle()
        state = fast.calls[0][0]
        self.assertIn('Sparkie plans to say X.', state)
        self.assertIn('Earlier lines (already handled):\nAnn: line 3\n', state, 'eight lines of context')
        self.assertNotIn('line 2\n', state)
        self.assertTrue(state.endswith('NEW lines:\nAnn: line 11\nAnn: line 12'))
        self.assertEqual(fast.calls[0][1], {'q': SCOPE + 'x'}, 'every question is scoped to the NEW lines')
        self.assertEqual((seen, watch.checked, watcher.current(watch)), ([12], 12, True))


class FastModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_jev_is_asked_for_nouls_and_luna_for_the_same_probabilities(self):
        sent = []

        def reply(request):
            sent.append((request.url.path, json.loads(request.content)))
            if request.url.path.endswith('/decisions'):
                return httpx.Response(200, json={'answers': {'a': {'type': 'noul', 'noul': 0.9}}})
            return httpx.Response(200, json={'choices': [{'message': {'content': '```json\n{"a": 0.2}\n```'}}]})
        transport = httpx.MockTransport(reply)
        jev, luna = JevModel('k', transport=transport), LunaModel('k', transport=transport)
        self.assertEqual(await jev.ask('state', {'a': 'statement'}), {'a': 0.9})
        self.assertEqual(await luna.ask('state', {'a': 'statement'}), {'a': 0.2})
        self.assertEqual(sent[0], ('/api/alpha/decisions', {'model': 'typesafe/jev-1.14', 'state': 'state', 'questions': {
            'a': {'type': 'noul', 'instructions': 'statement'}}}))
        self.assertEqual(sent[1][0], '/api/v1/chat/completions')
        await jev.close()
        await luna.close()

    async def test_the_same_question_on_the_same_state_is_asked_once(self):
        # An early check on a turn's partial text answers the check on its final text when they match.
        calls, gate = [], asyncio.Event()

        async def reply(request):
            calls.append(json.loads(request.content)['state'])
            await gate.wait()
            return httpx.Response(200, json={'answers': {'a': {'type': 'noul', 'noul': 0.9}}})
        jev = JevModel('k', transport=httpx.MockTransport(reply))
        early = asyncio.create_task(jev.ask('Ann: who measured that?', {'a': 'x'}))
        await asyncio.sleep(0)
        final = asyncio.create_task(jev.ask('Ann: who measured that?', {'a': 'x'}))  # while the first is in flight
        other = asyncio.create_task(jev.ask('Ann: who measured it?', {'a': 'x'}))
        await asyncio.sleep(0.01)
        gate.set()
        self.assertEqual(await asyncio.gather(early, final, other), [{'a': 0.9}] * 3)
        self.assertEqual(calls, ['Ann: who measured that?', 'Ann: who measured it?'])
        self.assertEqual(await jev.ask('Ann: who measured that?', {'a': 'x'}), {'a': 0.9})
        self.assertEqual(len(calls), 2, 'answered from the cache')
        await jev.close()

    async def test_a_failed_check_is_not_remembered(self):
        replies = [httpx.Response(503), httpx.Response(200, json={'answers': {'a': {'noul': 0.2}}})]
        jev = JevModel('k', transport=httpx.MockTransport(lambda request: replies.pop(0)))
        with self.assertRaises(FastModelError):
            await jev.ask('state', {'a': 'x'})
        self.assertEqual(await jev.ask('state', {'a': 'x'}), {'a': 0.2})
        await jev.close()

    async def test_failures_have_fixed_codes(self):
        for response, code in ((httpx.Response(402, json={}), 'unauthorized'), (httpx.Response(503), 'http_503'),
                               (httpx.Response(200, json={'answers': {'a': {'noul': 2}}}), 'invalid_result'),
                               (httpx.Response(200, json={'answers': {}}), 'invalid_result')):
            jev = JevModel('k', transport=httpx.MockTransport(lambda request, r=response: r))
            with self.subTest(code=code), self.assertRaises(FastModelError) as caught:
                await jev.ask('state', {'a': 'statement'})
            self.assertEqual(caught.exception.args[0], code)
            await jev.close()

    def test_configuration_never_falls_back_silently(self):
        self.assertEqual(configured_fast_model({'OPENROUTER_API_KEY': 'k'}).name, 'jev')
        self.assertEqual(configured_fast_model({'OPENROUTER_API_KEY': 'k', 'SPARKIE_FAST_MODEL': 'luna'}).name, 'luna')
        self.assertIsNone(configured_fast_model({'SPARKIE_FAST_MODEL': 'off'}))
        with self.assertRaisesRegex(ValueError, 'No OPENROUTER_API_KEY'):
            configured_fast_model({})
        with self.assertRaises(ValueError):
            configured_fast_model({'OPENROUTER_API_KEY': 'k', 'SPARKIE_FAST_MODEL': 'gpt'})

    async def test_the_wake_check_is_a_standing_watch(self):
        fast = FakeFast()
        fast.when('respond', 'sparkie, can you')
        fast.when('respond', 'sparkie found')
        fast.when('other', 'sparkie found')
        router = FastWakeRouter(fast)
        context = [{'role': 'assistant', 'speaker': 'Sparkie', 'text': 'The lab runs from one to four.'}]
        self.assertEqual(await router.classify('Sparkie, can you check parking?', context=context, speaker='Ann'),
                         'accept')
        self.assertIn('Earlier lines (already handled):\nSparkie: The lab runs', fast.calls[0][0])
        self.assertEqual(await router.classify('Sparkie found it earlier.', speaker='Bo'), 'reject')
        fast.fail = True
        with self.assertRaises(WakeRouterError):
            await router.classify('Sparkie?', speaker='Bo')

    async def test_a_turn_split_in_two_is_judged_whole(self):
        fast = FakeFast()
        fast.when('respond', 'sparkie...')  # only the first half names Sparkie
        router = FastWakeRouter(fast)
        first = {'role': 'human', 'speaker': None, 'text': "Wait, everyone's talking. Sparkie...", 'same_turn': True}
        self.assertEqual(await router.classify('What time is the handoff?', context=[first]), 'accept')
        self.assertIn("NEW lines:\nUnknown: Wait, everyone's talking. Sparkie...\nUnknown speaker: What time", fast.calls[-1][0])
        self.assertEqual(await router.classify('What time is the handoff?', context=[{**first, 'same_turn': False}]),
                         'reject', 'a line from earlier is context, not part of this turn')


class ReactionTests(unittest.TestCase):
    def test_scripted_answers_to_sparkie_are_not_on_the_timeline(self):
        with tempfile.NamedTemporaryFile('w', suffix='.jsonl') as script:
            script.write('{"at": 0, "speaker": "Ann", "text": "Hi."}\n'
                         '{"after_sparkie": {"match": "Kresge", "kind": "offer", "delay": 3}, "speaker": "Bo", '
                         '"text": "Sure, go ahead."}\n')
            script.flush()
            self.assertEqual([line[2] for line in load_meeting(script.name)], ['Hi.'])
            self.assertEqual(load_reactions(script.name), [('kresge', 'offer', 3.0, 'Bo', 'Sure, go ahead.')])


if __name__ == '__main__':
    unittest.main()
