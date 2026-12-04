"""Offline replay: both input formats, pacing in meeting time, and the lag summary."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from sparkie.dispatcher_replay import load_meeting, percentile, replay


class Backend:
    name, model = 'fake', 'fake-model'

    def __init__(self, delay=0.0):
        self.delay = delay
        self.requests = []

    async def decide(self, request):
        self.requests.append(request)
        await asyncio.sleep(self.delay)
        if len(self.requests) == 1:
            return json.dumps({'actions': [{'action': 'open', 'content': 'Size of Hall A', 'speaker': 'Ann',
                                            'line': 1, 'origin': 'noticed'}, {'action': 'speak', 'text': 'hi'}]})
        return '{"actions": []}'

    async def close(self):
        pass


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def write(self, name, records):
        path = self.root / name
        path.write_text('\n'.join(json.dumps(r) for r in records) + '\n')
        return path

    def test_loads_scripted_meeting_and_live_events(self):
        script = self.write('script.jsonl', [{'at': 0, 'speaker': 'Ann', 'text': 'Hi'},
                                             {'at': 2.5, 'speaker': 'Sparkie', 'text': 'Hello'}])
        self.assertEqual(load_meeting(script), [(0.0, 'Ann', 'Hi', 'script:1', 'human', None),
                                                (2.5, 'Sparkie', 'Hello', 'script:2', 'sparkie', None)])
        handoff = {'request': 'Find the size of Hall A.', 'title': 'Hall A'}
        script = self.write('handoff.jsonl', [{'at': 0, 'speaker': 'Sparkie', 'text': 'On it', 'handoff': handoff}])
        self.assertEqual(load_meeting(script)[0][5], handoff)
        with self.assertRaises(ValueError):
            load_meeting(self.write('bad.jsonl', [{'at': 0, 'speaker': 'Sparkie', 'text': 'On it', 'handoff': 'x'}]))
        session = self.root / 'session'
        session.mkdir()
        self.write('session/events.jsonl', [
            {'type': 'transcript', 'elapsed_ms': 1000, 'is_final': False, 'text': 'We ne', 'speaker': 'Ann'},
            {'type': 'transcript', 'elapsed_ms': 1500, 'is_final': True, 'text': 'We need Hall A', 'speaker': 'Ann',
             'event_id': 'e1', 'source': 'human'},
            {'type': 'assistant_transcript', 'elapsed_ms': 3000, 'item_id': 'a1', 'text': 'On it'},
            {'type': 'audio_level', 'elapsed_ms': 3100}])
        self.assertEqual(load_meeting(session), [(1.5, 'Ann', 'We need Hall A', 'e1', 'human', None),
                                                 (3.0, 'Sparkie', 'On it', 'a1', 'sparkie', None)])
        backwards = self.write('bad.jsonl', [{'at': 5, 'speaker': 'A', 'text': 'x'}, {'at': 1, 'speaker': 'B', 'text': 'y'}])
        with self.assertRaises(ValueError):
            load_meeting(backwards)

    async def test_replay_writes_items_summary_and_meeting_time_stamps(self):
        lines = [(0.0, 'Ann', 'We need the size of Hall A.', 's1', 'human'),
                 (65.0, 'Sparkie', 'I can check that.', 's2', 'sparkie'),
                 (70.0, 'Bob', 'It seats 200.', 's3', 'human')]
        backend = Backend(delay=0.01)
        summary = await replay(lines, backend, self.root / 'out', speed=200, drain_seconds=5)
        self.assertEqual((summary['lines'], summary['unread_lines'], summary['items']['open']), (3, 0, 1))
        self.assertEqual((summary['applied'], summary['refused']), (1, 1))
        self.assertGreaterEqual(summary['calls'], 2)
        self.assertIsNotNone(summary['read_lag_s']['p90'])
        transcript = (self.root / 'out' / 'transcript.txt').read_text()
        self.assertIn('[01:05] Sparkie: I can check that.', transcript)
        self.assertTrue((self.root / 'out' / 'items.json').is_file())
        saved = json.loads((self.root / 'out' / 'summary.json').read_text())
        self.assertEqual(saved['backend'], 'fake')

    async def test_drain_timeout_counts_the_cancelled_call(self):
        lines = [(0.0, 'Ann', 'We need the size of Hall A.', 's1', 'human')]
        summary = await replay(lines, Backend(delay=10), self.root / 'slow', speed=1, drain_seconds=0.05)
        self.assertEqual((summary['calls'], summary['cancelled_calls'], summary['unread_lines']), (1, 1, 1))
        self.assertEqual(summary['call_latency_s']['n'], 0)
        self.assertEqual(summary['read_lag_s'], {'n': 0, 'p50': None, 'p90': None, 'max': None})

    async def test_work_replay_uses_dry_workers_and_reports_them(self):
        from sparkie.dispatcher_replay import DryWorker

        class WorkBackend(Backend):
            async def decide(self, request):
                self.requests.append(request)
                return '{"actions": []}'

        lines = [(0.0, 'Ann', 'Sparkie, how big is Hall A?', 's1', 'human', None),
                 (0.05, 'Sparkie', 'Let me check.', 's2', 'sparkie',
                  {'request': 'Find the size of Hall A.', 'title': 'Hall A size'})]
        backend = WorkBackend()
        summary = await replay(lines, backend, self.root / 'work', speed=1, drain_seconds=5, mode='work',
                               worker=DryWorker(0.05), task_wait=5)
        self.assertEqual(summary['workers'], {'started': 1, 'statuses': {'completed': 1}})
        workers = json.loads((self.root / 'work' / 'workers.json').read_text())
        self.assertEqual((workers[0]['item'], workers[0]['brief'], workers[0]['title']),
                         ('i1', 'Find the size of Hall A.', 'Hall A size'))
        self.assertTrue(workers[0]['result'].startswith('Dry run: no work was done.'))
        self.assertTrue(any('the worker for item i1 completed' in r.full_prompt() for r in backend.requests))
        self.assertTrue(any("Sparkie's voice handed item i1" in r.full_prompt() for r in backend.requests))
        items = json.loads((self.root / 'work' / 'items.json').read_text())['items']
        self.assertEqual(items[0]['task']['status'], 'completed')

    def test_percentile(self):
        self.assertIsNone(percentile([], .5))
        self.assertEqual(percentile([3, 1, 2, 4], .5), 2)
        self.assertEqual(percentile([3, 1, 2, 4], .9), 4)


if __name__ == '__main__':
    unittest.main()
