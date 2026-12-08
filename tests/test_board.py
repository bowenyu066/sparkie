import asyncio
import json
import unittest
import urllib.request

from websockets.asyncio.client import connect

from sparkie.agent_runtime import AgentRuntime
from sparkie.board import BoardFeed, first_paragraph
from sparkie.event_bus import EventBus
from sparkie.workspace import WorkspaceStore
from sparkie.workspace_client import WorkspaceClient
from sparkie.workspace_server import serve_workspace


async def no_worker(instruction, transcript):
    return {'type': 'report', 'title': 'x', 'content': ''}


class BoardFeedTests(unittest.TestCase):
    def test_reply_names_who_woke_it_and_unprompted_speech_names_nobody(self):
        feed = BoardFeed()
        out = []
        for event in [
            {'type': 'transcript', 'elapsed_ms': 10, 'is_final': True, 'source': 'human', 'speaker': 'Priya', 'text': 'Sparkie, check the pool'},
            {'type': 'zoom_wake_decision', 'elapsed_ms': 20, 'decision': 'wake'},
            {'type': 'assistant_transcript', 'elapsed_ms': 30, 'text': 'On it.'},
            {'type': 'dispatcher_speech_spoken', 'elapsed_ms': 40},
            {'type': 'assistant_transcript', 'elapsed_ms': 50, 'text': 'The pool is full.'},
        ]:
            out.extend(feed.feed(event))
        self.assertEqual(out, [['line', 10, 'Priya', 'Sparkie, check the pool'], ['think', 20],
                               ['say', 30, 'On it.', 'Priya'], ['say', 50, 'The pool is full.', '']])

    def test_repeated_task_progress_and_participants_are_sent_once(self):
        feed = BoardFeed()
        task = {'type': 'background_task', 'elapsed_ms': 1, 'task_id': 't1', 'status': 'running', 'progress': 'search'}
        people = {'type': 'zoom_participants', 'elapsed_ms': 2, 'participants': {7: {'name': 'Lena', 'is_self': False}}}
        self.assertEqual(len(feed.feed(task)), 1)
        self.assertEqual(feed.feed({**task, 'elapsed_ms': 5}), [])
        self.assertEqual(feed.feed(people), [['people', 2, [{'id': '7', 'name': 'Lena', 'self': False}]]])
        self.assertEqual(feed.feed({**people, 'elapsed_ms': 9}), [])

    def test_malformed_events_are_dropped(self):
        feed = BoardFeed()
        self.assertEqual(feed.feed({'type': 'item_changed', 'item': {'id': 'i1'}}), [])
        self.assertEqual(feed.feed({'type': 'zoom_human_speech_started'}), [])
        self.assertEqual(feed.feed({'type': 'audio_level'}), [])

    def test_first_paragraph_keeps_identifiers(self):
        self.assertEqual(first_paragraph('**Short.**\n\nRaise max_client_conn to 400.\n\nSources: x'),
                         'Short. Raise max_client_conn to 400.')


class BoardServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = WorkspaceStore(':memory:')
        self.bus = EventBus()
        self.runtime = AgentRuntime(self.store, self.bus, no_worker)
        self.server = await serve_workspace(self.store, self.bus, self.runtime, '127.0.0.1', 0)
        self.addr = f"127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def asyncTearDown(self):
        self.server.close()
        await self.runtime.close()
        self.store.close()

    async def get(self, path):
        def fetch():
            with urllib.request.urlopen(f'http://{self.addr}{path}') as response:
                return json.loads(response.read())
        return await asyncio.to_thread(fetch)

    async def test_client_events_stream_live_and_survive_as_history_until_reset(self):
        client = WorkspaceClient(self.addr)
        self.assertTrue(await client.open('zoom_uuid', 'm1', reset=True))
        ws = client.workspace_id
        async with connect(f'ws://{self.addr}/workspaces/{ws}/events') as viewer:
            client.board(['line', 10, 'Priya', 'hello'])
            client.board(['say', 20, 'hi', 'Priya'])
            client.board(['bogus', 30])          # unknown kinds never reach the board
            client.board(['talk', 40, '7', 1])
            live = []
            while len(live) < 3:
                message = json.loads(await asyncio.wait_for(viewer.recv(), 5))
                if message['type'] == 'board.event':
                    live.append(message)
        self.assertEqual([m['event'][0] for m in live], ['line', 'say', 'talk'])
        history = await self.get(f'/api/workspaces/{ws}/board')
        self.assertEqual([[seq, e] for seq, e in history['events']], [[m['seq'], m['event']] for m in live])
        self.assertGreaterEqual(history['seq'], live[-1]['seq'])
        await client.close()
        await self.get('/api/meetings/resolve?kind=zoom_uuid&external_id=m1&reset=1')
        self.assertEqual((await self.get(f'/api/workspaces/{ws}/board'))['events'], [])

    async def test_history_names_the_report_on_screen_as_of_its_seq(self):
        client = WorkspaceClient(self.addr)
        self.assertTrue(await client.open('zoom_uuid', 'm4', reset=True))
        ws = client.workspace_id
        self.assertIsNone((await self.get(f'/api/workspaces/{ws}/board'))['active_artifact_id'])
        await client.task_update({'task_id': 't1', 'status': 'completed', 'instruction': 'Compare',
                                  'result': '# Comparison\n\nBody.'})
        artifact = (await client.artifact_control('list'))['artifacts'][0]['artifact_id']
        self.assertTrue((await client.artifact_control('present', artifact))['ok'])
        history = await self.get(f'/api/workspaces/{ws}/board')
        self.assertEqual(history['active_artifact_id'], artifact)
        self.assertEqual(history['seq'], self.bus.sequences[ws], 'the present is inside the history')
        await client.artifact_control('clear')
        self.assertIsNone((await self.get(f'/api/workspaces/{ws}/board'))['active_artifact_id'])
        await client.close()

    async def test_a_viewer_that_falls_behind_is_told_and_keeps_receiving(self):
        ws = (await self.get('/api/meetings/resolve?kind=zoom_uuid&external_id=m3'))['workspace_id']
        async with connect(f'ws://{self.addr}/workspaces/{ws}/events') as viewer:
            await asyncio.sleep(.1)
            for i in range(self.bus.queue_limit + 20):  # one burst, faster than any socket
                self.bus.publish(ws, {'type': 'x', 'i': i})
            seen = []
            while 'subscription.dropped' not in seen:
                seen.append(json.loads(await asyncio.wait_for(viewer.recv(), 5))['type'])
            self.bus.publish(ws, {'type': 'after'})
            self.assertEqual(json.loads(await asyncio.wait_for(viewer.recv(), 5))['type'], 'after')

    async def test_board_queue_does_nothing_without_a_workspace(self):
        client = WorkspaceClient('127.0.0.1:1', timeout=.2)
        self.assertFalse(await client.open('zoom_uuid', 'm2'))
        client.board(['line', 1, 'A', 'x'])  # must not raise
        await client.close()


if __name__ == '__main__':
    unittest.main()


class BoardValidationTests(unittest.TestCase):
    def test_only_known_shapes_pass(self):
        from sparkie.workspace_server import board_event_ok
        good = [['think', 1], ['talk', 1, '7', 1], ['line', 1, None, 'hi'], ['say', 1, 'x', ''],
                ['people', 1, [{'id': '7', 'name': 'A', 'self': False}]], ['item', 1, {'id': 'i', 'status': 'open'}],
                ['task', 1.5, {'id': 't', 'status': 'running'}]]
        bad = [['say', 1, 'x'], ['say', 1, None, ''], ['item', 1, {}], ['task', 1, {'id': 't', 'status': 3}],
               ['talk', 1, '7', 2], ['think', True], ['think', float('nan')], ['think', -1], ['bogus', 1], 'x', []]
        self.assertTrue(all(board_event_ok(e) for e in good))
        self.assertFalse(any(board_event_ok(e) for e in bad))

    def test_compaction_keeps_lasting_state_and_recent_chatter(self):
        from sparkie import workspace_server as ws
        board = [(1, ['people', 0, []]), (2, ['item', 0, {'id': 'i', 'status': 'open'}])]
        board += [(i + 3, ['talk', i, '7', i % 2]) for i in range(ws.BOARD_LIMIT)]
        out = ws.compact_board(board)
        self.assertEqual(out[:2], board[:2])
        self.assertEqual(len(out), 2 + ws.BOARD_RECENT_CHATTER)
        self.assertEqual(out[-1], board[-1])


class BusOverflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_slow_subscriber_is_told_it_was_dropped(self):
        bus = EventBus(queue_limit=3)
        queue = bus.subscribe('ws_1')
        for i in range(5):
            bus.publish('ws_1', {'type': 'x', 'i': i})
        got = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertEqual([g['type'] for g in got], ['x', 'x', 'x', 'subscription.dropped'])
        self.assertEqual(bus.subscriber_count('ws_1'), 0)
