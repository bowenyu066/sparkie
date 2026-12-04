"""Claude task worker with a fake CLI process: results, progress, revisions, failures and cleanup."""
import asyncio
import json
from pathlib import Path
import unittest
from unittest import mock

from sparkie.claude_worker import ClaudeTaskWorker
from sparkie.providers import ProviderError


class FakeStdin:
    def __init__(self, process):
        self.process = process

    def write(self, data):
        for line in data.decode().splitlines():
            message = json.loads(line)
            self.process.messages.append(message)
            self.process.on_message(message)

    async def drain(self):
        pass

    def close(self):
        self.process.stdin_closed = True


class FakeStdout:
    def __init__(self):
        self.lines = asyncio.Queue()

    async def readline(self):
        return await self.lines.get()


class FakeClaude:
    """behaviour(process, message) decides what the CLI prints for each user message."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.messages = []
        self.returncode = None
        self.pid = 5151
        self.stdin, self.stdout = FakeStdin(self), FakeStdout()
        self.stdin_closed = self.killed = False

    def on_message(self, message):
        self.behaviour(self, message)

    def emit(self, event):
        self.stdout.lines.put_nowait(json.dumps(event).encode() + b'\n')

    def ack(self, message):
        self.emit({'type': 'user', 'uuid': message['uuid'], 'isReplay': True, 'message': message['message']})

    def tool(self, name):
        self.emit({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': name, 'input': {}}]}})

    def result(self, text, **extra):
        self.emit({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': text,
                   'usage': {'input_tokens': 10, 'output_tokens': 5, 'server_tool_use': {}}, 'total_cost_usd': 0.01,
                   **extra})

    async def wait(self):
        return self.returncode


def payload(message):
    text = message['message']['content']
    return json.loads(text[text.index('{'):])


class ClaudeWorkerTests(unittest.IsolatedAsyncioTestCase):
    def make(self, behaviour, **options):
        self.spawned = []

        async def spawn(*command, **kwargs):
            process = FakeClaude(behaviour)
            process.command, process.kwargs = command, kwargs
            self.spawned.append(process)
            return process

        def kill(process):
            process.killed = True
            process.returncode = -9

        self.progress = []
        return ClaudeTaskWorker(executable='/bin/claude', spawn=spawn, kill=kill, workspace='/tmp', **options)

    def record(self, **fields):
        self.progress.append(fields)

    async def test_simple_task_returns_result_and_reports_progress(self):
        transcripts = []

        def behaviour(process, message):
            data = payload(message)
            transcripts.append(json.loads(Path(data['complete_transcript_file']).read_text()))
            process.ack(message)
            process.tool('WebSearch')
            process.tool('mcp__calendar__create')
            process.result('Hall A seats 200.')

        worker = self.make(behaviour, model='sonnet', effort='high')
        with mock.patch.dict('os.environ', {'ANTHROPIC_API_KEY': 'exported'}):
            result = await worker.run_with_progress('Find the capacity of Hall A', [{'text': 'hi'}], self.record)
        self.assertEqual(result, 'Hall A seats 200.')
        self.assertEqual(transcripts, [[{'text': 'hi'}]])
        process = self.spawned[0]
        command = process.command
        for flag in ('--replay-user-messages', '--append-system-prompt', '--no-session-persistence'):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index('--permission-mode') + 1], 'bypassPermissions')
        self.assertEqual(command[command.index('--model') + 1], 'sonnet')
        self.assertEqual(command[command.index('--effort') + 1], 'high')
        self.assertIn('sparkie-artifact', command[command.index('--append-system-prompt') + 1])
        self.assertNotIn('ANTHROPIC_API_KEY', process.kwargs['env'])
        self.assertEqual(process.kwargs['cwd'], str(Path('/tmp').resolve()))
        self.assertTrue(process.kwargs['start_new_session'])
        self.assertEqual(payload(process.messages[0])['request'], 'Find the capacity of Hall A')
        texts = [p.get('progress') for p in self.progress]
        self.assertIn('Claude is searching the web', texts)
        self.assertIn('Claude is using an external tool', texts)
        self.assertEqual(self.progress[-1]['cost_usd'], 0.01)
        self.assertEqual(self.progress[-1]['usage'], {'input_tokens': 10, 'output_tokens': 5})
        self.assertTrue(process.killed and process.stdin_closed, 'the process never outlives its task')
        self.assertFalse(Path(payload(process.messages[0])['complete_transcript_file']).exists())

    async def test_each_task_gets_its_own_output_directory_in_the_workspace(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            directories = []
            for _ in range(2):
                worker = self.make(lambda p, m: (p.ack(m), p.result('ok')))
                worker.workspace = Path(root).resolve()
                await worker.run('Write a report', [])
                directories.append(Path(payload(self.spawned[0].messages[0])['output_directory']))
            self.assertNotEqual(directories[0], directories[1])
            for directory in directories:
                self.assertTrue(directory.is_dir())
                self.assertTrue(directory.is_relative_to(Path(root).resolve() / 'output' / 'tasks'))
            self.assertIn('output_directory', self.spawned[0].command[self.spawned[0].command.index('--append-system-prompt') + 1])

    async def test_revision_during_a_turn_is_merged_into_it(self):
        updates = asyncio.Queue()
        state = {}

        def behaviour(process, message):
            process.ack(message)
            state.setdefault('messages', []).append(message)
            if len(state['messages']) == 1:
                process.tool('Bash')
            else:
                process.result('Booked Hall A for Friday.')

        worker = self.make(behaviour)
        task = asyncio.create_task(worker.run_with_progress('Book Hall A', [], self.record, updates=updates))
        await asyncio.sleep(0.01)
        updates.put_nowait(('Book Hall A for Friday', [{'text': 'Friday'}], 1))
        self.assertEqual(await task, 'Booked Hall A for Friday.')
        revised = self.spawned[0].messages[1]['message']['content']
        self.assertTrue(revised.startswith('The task was revised during the meeting.'))
        self.assertEqual(payload(self.spawned[0].messages[1])['request'], 'Book Hall A for Friday')
        delivered = [p for p in self.progress if p.get('update_delivery') == 'delivered']
        self.assertEqual(delivered[0]['applied_revision'], 1)

    async def test_result_that_does_not_cover_a_queued_revision_is_not_returned(self):
        updates = asyncio.Queue()

        def behaviour(process, message):
            if len(process.messages) == 1:
                process.ack(message)
                updates.put_nowait(('Book Hall B instead', [], 2))
                process.tool('Bash')
            elif len(process.messages) == 2:
                # The first turn ends before the CLI consumes the revision.
                process.result('Booked Hall A.')
                process.ack(message)
                process.result('Cancelled Hall A and booked Hall B.')

        worker = self.make(behaviour)
        result = await worker.run_with_progress('Book Hall A', [], self.record, updates=updates)
        self.assertEqual(result, 'Cancelled Hall A and booked Hall B.')

    async def test_revision_arriving_as_a_turn_ends_starts_another_turn(self):
        updates = asyncio.Queue()

        def behaviour(process, message):
            process.ack(message)
            if len(process.messages) == 1:
                updates.put_nowait(('Also tell Ann', [], 1))
                process.result('Booked.')
            else:
                process.result('Booked and told Ann.')

        worker = self.make(behaviour)
        # The listener has not run yet when the first result is read, so the result path must deliver it.
        result = await worker.run_with_progress('Book it', [], self.record, updates=updates)
        self.assertEqual(result, 'Booked and told Ann.')
        self.assertEqual(len(self.spawned[0].messages), 2)

    async def test_failures_have_fixed_codes_and_kill_the_process(self):
        cases = [
            (lambda p, m: p.emit({'type': 'result', 'subtype': 'error_max_turns', 'is_error': True}), 'claude_failed'),
            (lambda p, m: p.result('   '), 'claude_empty_result'),
            (lambda p, m: p.result('x' * 1_000_001), 'claude_result_too_large'),
            (lambda p, m: p.stdout.lines.put_nowait(b''), 'claude_exited'),
        ]
        for behaviour, code in cases:
            with self.subTest(code=code):
                worker = self.make(behaviour)
                with self.assertRaises(ProviderError) as caught:
                    await worker.run('task', [])
                self.assertEqual(caught.exception.args[0], code)
                self.assertTrue(self.spawned[0].killed)

    async def test_timeout_and_cancellation_kill_the_process(self):
        worker = self.make(lambda p, m: p.ack(m), timeout=0.05)
        with self.assertRaises(ProviderError) as caught:
            await worker.run('task', [])
        self.assertEqual(caught.exception.args[0], 'claude_timeout')
        self.assertTrue(self.spawned[0].killed)
        worker = self.make(lambda p, m: p.ack(m))
        task = asyncio.create_task(worker.run('task', []))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.spawned[0].killed)

    async def test_old_turn_error_does_not_abort_a_pending_revision(self):
        updates = asyncio.Queue()

        def behaviour(process, message):
            if len(process.messages) == 1:
                process.ack(message)
                updates.put_nowait(('Use Hall B', [], 1))
                process.tool('Bash')
            else:
                process.emit({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True})
                process.ack(message)
                process.result('Booked Hall B.')

        worker = self.make(behaviour)
        self.assertEqual(await worker.run_with_progress('Book Hall A', [], self.record, updates=updates),
                         'Booked Hall B.')

    async def test_failing_progress_callback_still_kills_the_process(self):
        def progress(**fields):
            raise OSError('disk full')
        worker = self.make(lambda p, m: None)
        with self.assertRaises(OSError):
            await worker.run_with_progress('task', [], progress)
        self.assertTrue(self.spawned[0].killed)

    async def test_group_is_signalled_even_after_the_cli_exited(self):
        def behaviour(process, message):
            process.ack(message)
            process.result('done')
            process.returncode = 0
        worker = self.make(behaviour)
        self.assertEqual(await worker.run('task', []), 'done')
        self.assertTrue(self.spawned[0].killed)

    async def test_result_closes_revision_intake(self):
        worker = self.make(lambda p, m: (p.ack(m), p.result('done')))
        await worker.run_with_progress('task', [], self.record, updates=asyncio.Queue())
        self.assertTrue(self.progress[-1]['updates_closed'])

    async def test_noise_lines_are_ignored(self):
        def behaviour(process, message):
            process.stdout.lines.put_nowait(b'not json\n')
            process.stdout.lines.put_nowait(b'[1, 2]\n')
            process.emit({'type': 'system', 'subtype': 'init'})
            process.ack(message)
            process.result('ok')
        self.assertEqual(await self.make(behaviour).run('task', []), 'ok')

    def test_research_access_limits_tools_in_the_runtime(self):
        worker = ClaudeTaskWorker(executable='/bin/claude')
        folder = '/work space/output/tasks/abc'
        full, research = worker.command(), worker.command('research', folder)
        self.assertNotIn('--tools', full)
        self.assertEqual(full[full.index('--permission-mode') + 1], 'bypassPermissions')
        tools = research[research.index('--tools') + 1].split(',')
        self.assertEqual(sorted(tools), ['Edit', 'Glob', 'Grep', 'Read', 'WebFetch', 'WebSearch', 'Write'])
        self.assertNotIn('Bash', tools)
        self.assertIn('--strict-mcp-config', research)
        self.assertEqual(research[research.index('--setting-sources') + 1], '')  # no inherited allow rules
        self.assertNotIn('--setting-sources', full)
        # dontAsk refuses whatever the allow rules do not cover: writes only in the task's folder.
        self.assertEqual(research[research.index('--permission-mode') + 1], 'dontAsk')
        allowed = research[research.index('--allowedTools') + 1:research.index('--allowedTools') + 5]
        self.assertEqual(allowed, ['Read(//**)', 'Edit(//work space/output/tasks/abc/**)', 'WebSearch', 'WebFetch'])
        self.assertIn('research access', research[research.index('--append-system-prompt') + 1])
        for bad in (None, 'relative/dir', '/a,b', '/a(b)', '/a*'):
            with self.subTest(folder=bad), self.assertRaises(ProviderError):
                worker.command('research', bad)
        with self.assertRaises(ProviderError):
            worker.command('admin')

    def test_a_task_can_choose_its_own_model(self):
        worker = ClaudeTaskWorker(executable='/bin/claude', model='sonnet')
        self.assertEqual(worker.command()[worker.command().index('--model') + 1], 'sonnet')
        chosen = worker.command('full', None, 'haiku')
        self.assertEqual(chosen[chosen.index('--model') + 1], 'haiku')
        self.assertNotIn('--model', ClaudeTaskWorker(executable='/bin/claude').command())

    async def test_missing_cli(self):
        async def spawn(*command, **kwargs):
            raise FileNotFoundError(command[0])
        worker = ClaudeTaskWorker(executable='/missing/claude', spawn=spawn)
        with self.assertRaises(ProviderError) as caught:
            await worker.run('task', [])
        self.assertEqual(caught.exception.args[0], 'claude_unavailable')


class TaskCenterRevisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_revision_after_the_worker_accepted_its_result_is_refused(self):
        import tempfile
        from sparkie.task_center import TaskCenter, TranscriptLedger

        class Worker:
            backend, model, supports_updates = 'claude', None, True
            async def run_with_progress(self, request, transcript, progress, *, updates=None, initial_revision=0):
                progress(progress='Claude returned a result', updates_closed=True)
                await asyncio.sleep(0.05)  # cleanup still running
                return 'done'

        with tempfile.TemporaryDirectory() as directory:
            center = TaskCenter(TranscriptLedger(directory), Worker(), lambda *a, **k: None)
            task_id = center.submit('Book Hall A')['task_id']
            await asyncio.sleep(0.01)
            refused = center.update(task_id, 'Book Hall B')
            self.assertEqual(refused['error'], 'task_already_finishing')
            await center.runners[task_id]
            job = center.status(task_id)
            self.assertEqual((job['status'], job['request'], job['result']), ('completed', 'Book Hall A', 'done'))
            await center.close()

    async def test_tasks_run_in_parallel_with_no_limit_unless_one_is_set(self):
        import tempfile
        from sparkie.task_center import TaskCenter, TranscriptLedger

        class Worker:
            backend, model, supports_updates = 'claude', None, False
            def __init__(self, limit):
                self.max_parallel, self.running, self.peak = limit, 0, 0
                self.release = asyncio.Event()
            async def run_with_progress(self, request, transcript, progress):
                self.running += 1
                self.peak = max(self.peak, self.running)
                await self.release.wait()
                self.running -= 1
                return request

        for limit, expected in ((None, 12), (3, 3), (1, 1)):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as directory:
                worker = Worker(limit)
                center = TaskCenter(TranscriptLedger(directory), worker, lambda *a, **k: None)
                ids = [center.submit(f'task {n}')['task_id'] for n in range(12)]
                await asyncio.sleep(0.01)
                self.assertEqual(worker.peak, expected)
                statuses = [center.status(i)['status'] for i in ids]
                self.assertEqual(statuses.count('running'), expected)
                self.assertEqual(statuses.count('queued'), 12 - expected)
                worker.release.set()
                await asyncio.gather(*center.runners.values())
                self.assertEqual([center.status(i)['result'] for i in ids], [f'task {n}' for n in range(12)])
                await center.close()


class TaskCenterAccessTests(unittest.IsolatedAsyncioTestCase):
    def center(self, directory, worker):
        from sparkie.task_center import TaskCenter, TranscriptLedger
        return TaskCenter(TranscriptLedger(directory), worker, lambda *a, **k: None)

    async def test_access_reaches_the_worker_and_is_recorded(self):
        import tempfile

        class Worker:
            backend, model, supports_access = 'claude', None, True
            def __init__(self):
                self.access = []
            async def run_with_progress(self, request, transcript, progress, access='full'):
                self.access.append(access)
                return 'ok'

        with tempfile.TemporaryDirectory() as directory:
            worker = Worker()
            center = self.center(directory, worker)
            ids = [center.submit('look it up', access='research')['task_id'], center.submit('do it')['task_id']]
            await asyncio.gather(*center.runners.values())
            self.assertEqual(worker.access, ['research', 'full'])
            self.assertEqual(center.status(ids[0])['access'], 'research')
            self.assertEqual(center.submit('x', access='root')['error'], 'invalid_access')
            # A worker that cannot switch models runs its own; the choice is only recorded.
            chosen = center.submit('quick one', model='haiku')['task_id']
            await asyncio.gather(*center.runners.values())
            self.assertEqual((center.status(chosen)['status'], center.status(chosen)['model'],
                              center.status(chosen)['requested_model']), ('completed', None, 'haiku'))
            self.assertEqual(center.submit('x', model='')['error'], 'invalid_model')
            await center.close()

    async def test_research_is_refused_when_the_worker_cannot_enforce_it(self):
        import tempfile

        class Worker:
            backend, model = 'devin', None
            async def run(self, request, transcript):
                return 'ok'

        with tempfile.TemporaryDirectory() as directory:
            center = self.center(directory, Worker())
            self.assertEqual(center.submit('look it up', access='research')['error'], 'research_access_unsupported')
            self.assertEqual(center.jobs, {})
            await center.close()

    async def test_a_task_that_cannot_be_recorded_never_starts_and_closing_refuses_new_ones(self):
        import tempfile
        from unittest import mock

        class Worker:
            backend, model = 'claude', None
            started = 0
            async def run(self, request, transcript):
                Worker.started += 1
                return 'ok'

        with tempfile.TemporaryDirectory() as directory:
            center = self.center(directory, Worker())
            with mock.patch.object(center, '_save', side_effect=OSError('disk full')):
                self.assertEqual(center.submit('task')['error'], 'persist_failed')
            self.assertEqual((center.jobs, center.runners), ({}, {}))
            await center.close()
            self.assertEqual(center.submit('late task')['error'], 'task_center_closed')
            self.assertEqual(Worker.started, 0)


    async def test_research_publishes_documents_only_from_its_own_folder_and_is_not_announced(self):
        import tempfile
        from pathlib import Path

        class Worker:
            backend, model, supports_access = 'claude', None, True
            def __init__(self, workspace):
                self.workspace = workspace
            async def run_with_progress(self, request, transcript, progress, access='full'):
                own = Path(self.workspace) / 'output' / 'tasks' / request
                own.mkdir(parents=True)
                (own / 'draft.md').write_text('my draft')
                progress(output_directory=str(own))
                path = 'secret.md' if request.startswith('steal') else str(own / 'draft.md')
                return 'Found it.\n```sparkie-artifact\n{"path": "%s"}\n```' % path

        with tempfile.TemporaryDirectory() as directory:
            directory = str(Path(directory).resolve())  # the real worker's workspace is resolved too
            (Path(directory) / 'secret.md').write_text('private notes')
            center = self.center(directory, Worker(directory))
            steal = center.submit('steal1', access='research', announce=False)['task_id']
            draft = center.submit('draft1', access='research', announce=False)['task_id']
            full = center.submit('steal2')['task_id']
            await asyncio.gather(*center.runners.values())
            self.assertNotIn('artifact', center.jobs[steal])
            self.assertEqual(center.jobs[steal]['artifact_error'], 'document_outside_output_roots')
            self.assertEqual(center.jobs[draft]['artifact']['content'], {'markdown': 'my draft'})
            # A symlink planted in the task folder cannot redirect the read to another file.
            from sparkie.task_artifacts import materialize_result
            own = Path(directory) / 'output' / 'tasks' / 'draft1'
            (own / 'link.md').symlink_to(Path(directory) / 'secret.md')
            declared = 'x\n```sparkie-artifact\n{"path": "%s"}\n```' % (own / 'link.md')
            self.assertEqual(materialize_result(declared, directory, roots=[str(own)])['artifact_error'],
                             'document_path_not_real')
            self.assertIn('artifact', center.jobs[full])
            self.assertEqual([j['task_id'] for j in center.pending_announcements()], [full])
            self.assertEqual(center.notifications.qsize(), 1)
            await center.close()

    async def test_a_failed_disk_write_still_reports_the_final_status(self):
        import tempfile
        from unittest import mock

        class Worker:
            backend, model = 'claude', None
            async def run(self, request, transcript):
                return 'ok'

        events = []
        with tempfile.TemporaryDirectory() as directory:
            from sparkie.task_center import TaskCenter, TranscriptLedger
            center = TaskCenter(TranscriptLedger(directory), Worker(), lambda kind, **f: events.append((kind, f)))
            task_id = center.submit('task')['task_id']
            with mock.patch('pathlib.Path.replace', side_effect=OSError('disk full')):
                await center.runners[task_id]
            finals = [f['status'] for k, f in events if k == 'background_task' and f['task_id'] == task_id]
            self.assertEqual(finals[-1], 'completed')
            self.assertTrue(any(k == 'task_save_failed' for k, _ in events))
            await center.close()

    async def test_a_revision_that_cannot_be_stored_changes_nothing(self):
        import tempfile
        from unittest import mock

        class Worker:
            backend, model, supports_updates = 'claude', None, True
            def __init__(self):
                self.release = asyncio.Event()
            async def run_with_progress(self, request, transcript, progress, *, updates=None, initial_revision=0):
                await self.release.wait()
                return request

        with tempfile.TemporaryDirectory() as directory:
            worker = Worker()
            center = self.center(directory, worker)
            task_id = center.submit('Book Hall A')['task_id']
            await asyncio.sleep(0.01)
            with mock.patch.object(center, '_write_snapshot', side_effect=OSError('disk full')):
                self.assertEqual(center.update(task_id, 'Book Hall B')['error'], 'persist_failed')
            job = center.jobs[task_id]
            self.assertEqual((job['request'], job.get('revision', 0), center.updates[task_id].qsize()),
                             ('Book Hall A', 0, 0))
            worker.release.set()
            await center.close()


if __name__ == '__main__':
    unittest.main()
