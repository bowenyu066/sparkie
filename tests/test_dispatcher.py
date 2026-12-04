"""Shadow dispatcher loop: queued wakes, no cancellation, cursor safety and the reply contract."""
import asyncio
import json
import unittest

from sparkie.dispatcher import Dispatcher, DispatcherError, MeetingTranscript, parse_reply
from sparkie.items import ItemList


class ScriptedBackend:
    """Each decide() waits for the test to release it with a reply."""
    model = 'fake-model'

    def __init__(self):
        self.requests = []
        self.replies = asyncio.Queue()
        self.closed = False

    async def decide(self, request):
        self.requests.append(request)
        reply = await self.replies.get()
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def close(self):
        self.closed = True


def actions(*items):
    return json.dumps({'actions': list(items)})


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


class DispatcherLoopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.backend = ScriptedBackend()
        self.items = ItemList()
        self.transcript = MeetingTranscript(clock=lambda: 0.0)
        self.dispatcher = Dispatcher(self.backend, self.items, self.transcript,
                                     lambda kind, **f: self.events.append((kind, f)))
        self.dispatcher.start()

    async def asyncTearDown(self):
        await self.dispatcher.close()

    def kinds(self):
        return [kind for kind, _ in self.events]

    async def test_lines_during_a_call_are_read_together_next(self):
        self.dispatcher.human_line('Ann', 'We need the capacity of Hall A.')
        await settle()
        self.assertEqual(len(self.backend.requests), 1)
        for text in ('Bob: maybe 150?', 'Lee: not sure', 'Ann: someone should check'):
            self.dispatcher.human_line('Bob', text)
        await settle()
        self.assertEqual(len(self.backend.requests), 1, 'in-flight call must not be restarted or duplicated')
        await self.backend.replies.put(actions({'action': 'open', 'content': 'Capacity of Hall A', 'speaker': 'Ann',
                                                'line': 1, 'origin': 'noticed'}))
        await settle()
        self.assertEqual(len(self.backend.requests), 2)
        second = self.backend.requests[1]
        self.assertEqual((second.new_from, second.new_to), (2, 4))
        self.assertIn('2 [00:00] Bob: Bob: maybe 150?', second.new_lines)
        self.assertNotIn('1 [00:00] Ann', second.new_lines)
        self.assertIn('"id": "i1"', second.items)
        self.assertEqual(self.items.read_up_to, 1)
        await self.backend.replies.put(actions())
        await settle()
        self.assertEqual(self.items.read_up_to, 4)
        self.assertEqual(len(self.backend.requests), 2)

    async def test_items_are_validated_with_lines_known_at_call_start(self):
        self.dispatcher.human_line('Ann', 'We need the capacity of Hall A.')
        await settle()
        self.dispatcher.human_line('Bob', 'And the price.')
        await self.backend.replies.put(actions(
            {'action': 'open', 'content': 'Price', 'speaker': 'Bob', 'line': 2, 'origin': 'noticed'}))
        await settle()
        finished = [f for k, f in self.events if k == 'dispatcher_call_finished'][0]
        self.assertEqual((finished['applied'], finished['rejected'], finished['backlog']), (0, ['invalid_line'], 1))

    async def test_failure_keeps_cursor_and_next_wake_rereads(self):
        self.dispatcher.human_line('Ann', 'We need the capacity of Hall A.')
        await settle()
        await self.backend.replies.put(TimeoutError())
        await settle()
        self.assertEqual(self.items.read_up_to, 0)
        failed = [f for k, f in self.events if k == 'dispatcher_call_failed'][0]
        self.assertEqual((failed['error_type'], failed['consecutive_failures']), ('TimeoutError', 1))
        self.assertEqual(len(self.backend.requests), 1, 'a failure must not retry in a tight loop')
        self.dispatcher.human_line('Bob', 'Lee, can you look?')
        await settle()
        self.assertEqual((self.backend.requests[1].new_from, self.backend.requests[1].new_to), (1, 2))
        await self.backend.replies.put('not json')
        await settle()
        failed = [f for k, f in self.events if k == 'dispatcher_call_failed'][-1]
        self.assertEqual((failed['error_type'], failed['consecutive_failures']), ('invalid_reply', 2))

    async def test_shadow_mode_refuses_work_and_speech(self):
        self.dispatcher.human_line('Ann', 'Sparkie, book Hall A.')
        await settle()
        await self.backend.replies.put(actions({'action': 'spawn_worker', 'brief': 'book it'},
                                               {'action': 'speak', 'text': 'Done'}))
        await settle()
        refused = [f['action'] for k, f in self.events if k == 'dispatcher_action_refused']
        self.assertEqual(refused, ['spawn_worker', 'speak'])
        self.assertEqual(self.items.read_up_to, 1)

    async def test_poke_without_new_lines_calls_once_with_reason(self):
        self.dispatcher.poke('task t1 finished')
        await settle()
        self.assertEqual(len(self.backend.requests), 1)
        request = self.backend.requests[0]
        self.assertIn('task t1 finished', request.full_prompt())
        await self.backend.replies.put(actions())
        await settle()
        self.assertEqual(len(self.backend.requests), 1)

    async def test_poke_reason_survives_a_failed_call(self):
        self.dispatcher.poke('task t1 finished')
        await settle()
        await self.backend.replies.put(RuntimeError('down'))
        await settle()
        self.dispatcher.human_line('Ann', 'Next topic.')
        await settle()
        self.assertIn('task t1 finished', self.backend.requests[1].full_prompt())
        self.assertIn('task t1 finished', self.backend.requests[1].delta_prompt())

    async def test_persist_failure_holds_cursor(self):
        self.dispatcher.human_line('Ann', 'We need the capacity of Hall A.')
        await settle()
        self.items.apply = lambda action, lines: {'ok': False, 'error': 'persist_failed'}
        await self.backend.replies.put(actions({'action': 'open'}))
        await settle()
        self.assertEqual(self.items.read_up_to, 0)
        self.assertIn('dispatcher_cursor_held', self.kinds())

    async def test_close_with_drain_reads_the_last_lines(self):
        self.dispatcher.human_line('Ann', 'We need the capacity of Hall A.')
        await settle()
        self.dispatcher.human_line('Lee', 'It seats 200.')
        closing = asyncio.create_task(self.dispatcher.close(drain_seconds=5))
        await settle()
        self.assertIsNone(self.dispatcher.human_line('Bob', 'too late'))
        await self.backend.replies.put(actions({'action': 'open', 'content': 'Capacity of Hall A', 'speaker': 'Ann',
                                                'line': 1, 'origin': 'noticed'}))
        await settle()
        self.assertEqual(len(self.backend.requests), 2)
        await self.backend.replies.put(actions({'action': 'close', 'id': 'i1', 'status': 'done', 'note': 'Lee: 200.'}))
        await closing
        self.assertEqual((self.items.read_up_to, self.items.get('i1')['status']), (2, 'done'))
        self.assertTrue(self.backend.closed)

    async def test_close_drain_gives_up_after_timeout(self):
        self.dispatcher.human_line('Ann', 'Hello')
        await settle()
        await self.dispatcher.close(drain_seconds=0.01)
        self.assertIn('dispatcher_drain_timeout', self.kinds())
        self.assertTrue(self.dispatcher.task.done())

    async def test_blank_lines_do_not_wake(self):
        self.assertIsNone(self.dispatcher.human_line('Ann', '   '))
        await settle()
        self.assertEqual(self.backend.requests, [])

    async def test_a_failing_line_never_raises_into_the_caller(self):
        def broken(*args, **kwargs):
            raise TypeError('bad text')
        self.transcript.add = broken
        self.assertIsNone(self.dispatcher.human_line('Ann', 'Hello'))
        self.assertIsNone(self.dispatcher.sparkie_line('Hi'))
        self.assertEqual([f['line_kind'] for k, f in self.events if k == 'dispatcher_line_failed'], ['human', 'sparkie'])

    async def test_repeated_source_id_is_one_line(self):
        self.assertEqual(self.dispatcher.human_line('Ann', 'Hello', source_id='e1'), 1)
        self.assertIsNone(self.dispatcher.human_line('Ann', 'Hello', source_id='e1'))
        self.assertEqual(self.dispatcher.human_line('Ann', 'Hello', source_id='e2'), 2)

    async def test_close_cancels_loop_and_closes_backend(self):
        self.dispatcher.human_line('Ann', 'Hello')
        await settle()
        await self.dispatcher.close()
        self.assertTrue(self.backend.closed)
        self.assertTrue(self.dispatcher.task.done())
        self.assertIsNone(self.dispatcher.human_line('Ann', 'late'))


class TranscriptAndReplyTests(unittest.TestCase):
    def test_render_numbers_lines_with_minutes_and_speakers(self):
        times = iter([0.0, 65.4, 125.0])
        transcript = MeetingTranscript(clock=lambda: next(times))
        transcript.add('Ann', ' We need\nHall A ')
        transcript.add(None, 'Who said that?')
        self.assertEqual(transcript.render(), '1 [01:05] Ann: We need Hall A\n2 [02:05] Unknown speaker: Who said that?')

    def test_parse_reply_accepts_plain_and_fenced_json(self):
        self.assertEqual(parse_reply('{"actions": []}'), [])
        self.assertEqual(parse_reply('```json\n{"actions": [{"action": "open"}]}\n```'), [{'action': 'open'}])

    def test_parse_reply_rejects_other_shapes(self):
        for reply in (None, '', '[]', '{"actions": {}}', '{"actions": [], "speak": "hi"}', 'Sure! {"actions": []}',
                      json.dumps({'actions': [{}] * 21}), 'x' * (32 * 1024 + 1)):
            with self.subTest(reply=reply if not isinstance(reply, str) else reply[:40]):
                with self.assertRaises(DispatcherError):
                    parse_reply(reply)

    def test_request_prompts(self):
        from sparkie.dispatcher import DispatchRequest
        request = DispatchRequest('i', '1 [00:00] Ann: a\n2 [00:01] Bob: b', 2, 2, '2 [00:01] Bob: b', '[]', 'new lines')
        self.assertIn('lines 1 to 2', request.full_prompt())
        self.assertIn('already read up to line 1', request.full_prompt())
        self.assertNotIn('Ann: a', request.delta_prompt())
        idle = DispatchRequest('i', '', 1, 0, '', '[]', 'task t1 finished')
        self.assertIn('no new lines', idle.full_prompt())


if __name__ == '__main__':
    unittest.main()
