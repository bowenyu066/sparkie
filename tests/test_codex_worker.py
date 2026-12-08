"""Codex task worker over a fake `codex app-server`: thread setup, access, revisions, reports, failures."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from sparkie.codex_worker import CodexTaskWorker, DEFAULT_CODEX_EFFORT, DEFAULT_CODEX_MODEL
from sparkie.providers import ProviderError


class FakeStdin:
    def __init__(self, process):
        self.process = process

    def write(self, data):
        for line in data.decode().splitlines():
            self.process.receive(json.loads(line))

    async def drain(self):
        pass

    def close(self):
        self.process.stdin_closed = True


class FakeStdout:
    def __init__(self):
        self.lines = asyncio.Queue()

    async def readline(self):
        return await self.lines.get()


class FakeAppServer:
    """turn(process, text, message) decides what happens for each user message (a turn/start or a steer)."""

    def __init__(self, turn, mcp=('calendar', 'computer-use'), steer_fails=False, interrupt_late=False):
        self.turn_behaviour, self.mcp, self.steer_fails = turn, mcp, steer_fails
        self.interrupt_late = interrupt_late  # the turn is already ending: an interrupt is refused
        self.requests, self.replies = [], []
        self.turns = 0
        self.current = None
        self.returncode = None
        self.pid = 4242
        self.stdin, self.stdout = FakeStdin(self), FakeStdout()
        self.stdin_closed = self.killed = False

    def emit(self, message):
        self.stdout.lines.put_nowait(json.dumps(message).encode() + b'\n')

    def reply(self, message, result):
        self.emit({'id': message['id'], 'result': result})

    def receive(self, message):
        if 'method' not in message:
            self.replies.append(message)  # our answer to a request of the server's
            return
        self.requests.append(message)
        method, params = message['method'], message.get('params') or {}
        if method == 'initialize':
            self.reply(message, {'userAgent': 'fake'})
        elif method == 'config/read':
            self.reply(message, {'config': {'mcp_servers': {name: {} for name in self.mcp}}})
        elif method == 'thread/start':
            self.reply(message, {'thread': {'id': 'T1'}})
        elif method == 'turn/start':
            self.turns += 1
            self.current = f'turn-{self.turns}'
            self.reply(message, {'turn': {'id': self.current, 'status': 'inProgress'}})
            self.user(params)
        elif method == 'turn/interrupt':
            self.interrupts = getattr(self, 'interrupts', 0) + 1
            if self.interrupt_late or params.get('turnId') != self.current:
                self.emit({'id': message['id'], 'error': {'code': -1, 'message': 'no active turn'}})
            else:
                self.reply(message, {})
                self.finish(status='interrupted')
        elif method == 'turn/steer':
            if self.steer_fails or params.get('expectedTurnId') != self.current:
                self.emit({'id': message['id'], 'error': {'code': -1, 'message': 'no active turn'}})
            else:
                self.reply(message, {'turnId': self.current})
                self.user(params)

    def user(self, params):
        text = params['input'][0]['text']
        self.turn_behaviour(self, text, params)

    def ack(self, params):
        item = {'type': 'userMessage', 'id': 'u', 'clientId': params['clientUserMessageId'], 'content': []}
        self.emit({'method': 'item/completed', 'params': {'threadId': 'T1', 'turnId': self.current, 'item': item}})

    def say(self, text, phase='commentary'):
        item = {'type': 'agentMessage', 'id': 'm', 'text': text, 'phase': phase}
        self.emit({'method': 'item/completed', 'params': {'threadId': 'T1', 'turnId': self.current, 'item': item}})

    def tool(self, kind):
        self.emit({'method': 'item/started', 'params': {'threadId': 'T1', 'turnId': self.current,
                                                         'item': {'type': kind, 'id': 'x'}}})

    def finish(self, text=None, status='completed', error=None, info=None):
        if text is not None:
            self.say(text, 'final_answer')
        self.emit({'method': 'turn/completed', 'params': {'threadId': 'T1', 'turn': {
            'id': self.current, 'status': status,
            'error': {'message': error, 'codexErrorInfo': info} if error else None}}})
        self.current = None

    async def wait(self):
        return self.returncode


def payload(text):
    return json.loads(text[text.index('{'):])


class CodexWorkerTests(unittest.IsolatedAsyncioTestCase):
    def make(self, turn, server_options=None, **options):
        self.spawned = []

        async def spawn(*command, **kwargs):
            process = FakeAppServer(turn, **(server_options or {}))
            process.command, process.kwargs = command, kwargs
            self.spawned.append(process)
            return process

        def kill(process):
            process.killed = True
            process.returncode = -9

        self.progress = []
        options.setdefault('first_report', None)
        self.stopped_commands = []
        options.setdefault('list_children', lambda pid: {77})
        options.setdefault('kill_commands', lambda pid, spare: self.stopped_commands.append((pid, spare)))
        return CodexTaskWorker(executable='/bin/codex', spawn=spawn, kill=kill, workspace='/tmp', **options)

    def record(self, **fields):
        self.progress.append(fields)

    def sent(self, method):
        return [r['params'] for r in self.spawned[0].requests if r['method'] == method]

    async def test_simple_task_starts_a_clean_thread_and_returns_the_final_answer(self):
        transcripts = []

        def turn(process, text, params):
            transcripts.append(json.loads(Path(payload(text)['complete_transcript_file']).read_text()))
            process.ack(params)
            process.tool('webSearch')
            process.tool('mcpToolCall')
            process.finish('Hall A seats 200.')

        worker = self.make(turn)
        with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'voice-key'}):
            result = await worker.run_with_progress('Find the capacity of Hall A', [{'text': 'hi'}], self.record)
        self.assertEqual(result, 'Hall A seats 200.')
        self.assertEqual(transcripts, [[{'text': 'hi'}]])
        process = self.spawned[0]
        self.assertEqual(process.command, ('/bin/codex', 'app-server'))
        self.assertNotIn('OPENAI_API_KEY', process.kwargs['env'])
        self.assertTrue(process.kwargs['start_new_session'])
        thread = self.sent('thread/start')[0]
        self.assertEqual((thread['model'], thread['sandbox'], thread['approvalPolicy']),
                         (DEFAULT_CODEX_MODEL, 'danger-full-access', 'never'))
        self.assertIn('sparkie-artifact', thread['developerInstructions'])
        config = thread['config']
        self.assertEqual(config['model_reasoning_effort'], DEFAULT_CODEX_EFFORT)
        # No accounts: none of the owner's MCP servers, apps, plugins, hooks or computer tools.
        for key in ('mcp_servers.calendar.enabled', 'mcp_servers.computer-use.enabled', 'features.apps',
                    'features.plugins', 'features.hooks', 'features.computer_use', 'features.browser_use'):
            self.assertIs(config[key], False, key)
        # Never helper agents (they would leave the worker deaf to time checks), goals or the owner's memories.
        for key in ('features.multi_agent', 'features.goals', 'features.memories'):
            self.assertIs(config[key], False, key)
        self.assertEqual(self.sent('turn/start')[0]['sandboxPolicy'], {'type': 'dangerFullAccess'})
        texts = [p.get('progress') for p in self.progress]
        self.assertIn('Codex is searching the web', texts)
        self.assertIn('Codex is using an external tool', texts)
        self.assertTrue(process.killed and process.stdin_closed, 'the process never outlives its task')

    async def test_accounts_keep_the_owners_tools_and_computer(self):
        worker = self.make(lambda p, text, params: p.finish('done'))
        await worker.run_with_progress('Look at my browser', [], self.record, accounts=True, model='gpt-6.1-terra')
        thread = self.sent('thread/start')[0]
        self.assertEqual(thread['model'], 'gpt-6.1-terra')
        self.assertFalse(any(k.startswith('mcp_servers.') or k in ('features.apps', 'features.computer_use')
                             for k in thread['config']))
        self.assertIs(thread['config']['features.multi_agent'], False)
        self.assertIn('computer-use', thread['developerInstructions'])
        self.assertEqual(self.sent('config/read'), [], 'nothing to switch off')

    async def test_research_access_writes_only_in_its_own_folder(self):
        with tempfile.TemporaryDirectory() as root:
            worker = self.make(lambda p, text, params: p.finish('notes'))
            worker.workspace = Path(root).resolve()
            await worker.run_with_progress('Read up on it', [], self.record, access='research', accounts=True)
            folder = self.progress[0]['output_directory']
            self.assertTrue(folder.startswith(str(Path(root).resolve())))
            thread = self.sent('thread/start')[0]
            self.assertEqual((thread['sandbox'], thread['cwd']), ('workspace-write', folder))
            self.assertIs(thread['config']['features.apps'], False, 'research never gets the accounts')
            self.assertIn('research access', thread['developerInstructions'])
            policy = self.sent('turn/start')[0]['sandboxPolicy']
            self.assertEqual(policy, {'type': 'workspaceWrite', 'writableRoots': [folder], 'networkAccess': False,
                                      'excludeSlashTmp': True, 'excludeTmpdirEnvVar': True})

    async def test_revision_during_a_turn_stops_it_and_starts_the_next_turn_on_the_same_thread(self):
        updates = asyncio.Queue()
        seen = []

        def turn(process, text, params):
            seen.append(text)
            process.ack(params)
            if len(seen) == 1:
                updates.put_nowait(('Find Hall B instead', [], 1))
            else:
                process.finish('Hall B seats 90.')

        worker = self.make(turn)
        result = await worker.run_with_progress('Find Hall A', [], self.record, updates=updates)
        self.assertEqual(result, 'Hall B seats 90.')
        self.assertEqual(self.sent('turn/interrupt'), [{'threadId': 'T1', 'turnId': 'turn-1'}])
        # Codex leaves the old command running after an interrupt, so the worker stops it (on the interrupt
        # and again before the revised turn starts), sparing what was already running at thread start.
        self.assertTrue(self.stopped_commands)
        self.assertEqual(set(self.stopped_commands), {(4242, frozenset({77}))})
        self.assertEqual(self.sent('turn/steer'), [], 'a revision is never steered into the old turn')
        starts = self.sent('turn/start')
        self.assertEqual(len(starts), 2)
        self.assertEqual({s['threadId'] for s in starts}, {'T1'})
        self.assertIn('The task was revised', starts[1]['input'][0]['text'])
        self.assertTrue(any(p.get('update_delivery') == 'delivered' for p in self.progress))

    async def test_only_the_latest_of_several_queued_revisions_is_sent(self):
        updates = asyncio.Queue()
        seen = []

        def turn(process, text, params):
            seen.append(text)
            process.ack(params)
            if len(seen) == 1:
                updates.put_nowait(('Send the draft to the team', [], 1))
                updates.put_nowait(('Only save the draft locally', [], 2))
            else:
                process.finish('Saved locally.')

        worker = self.make(turn)
        result = await worker.run_with_progress('Write a draft', [], self.record, updates=updates)
        self.assertEqual(result, 'Saved locally.')
        self.assertEqual(len(seen), 2)
        self.assertNotIn('Send the draft', seen[1])
        self.assertIn('Only save the draft locally', seen[1])

    async def test_a_newer_revision_during_cleanup_starts_the_next_turn_instead(self):
        updates = asyncio.Queue()
        seen = []

        def turn(process, text, params):
            seen.append(text)
            process.ack(params)
            if len(seen) == 1:
                updates.put_nowait(('Send the draft', [], 1))
            elif 'Only save it' in text:
                process.finish('Saved.')

        loop = asyncio.get_running_loop()

        def kill_commands(pid, spare):
            # While the old work is being stopped (off the event loop), the request changes again.
            if len(seen) == 1 and not getattr(kill_commands, 'done', False):
                kill_commands.done = True
                loop.call_soon_threadsafe(updates.put_nowait, ('Only save it', [], 2))
                time.sleep(0.05)

        worker = self.make(turn, kill_commands=kill_commands)
        result = await worker.run_with_progress('Write a draft', [], self.record, updates=updates)
        self.assertEqual(result, 'Saved.')
        self.assertFalse(any('Send the draft' in text for text in seen[1:]))

    async def test_a_revision_taken_during_a_time_check_is_not_answered_by_the_old_turn(self):
        updates = asyncio.Queue()
        seen = []

        class SlowSteer(FakeAppServer):
            def receive(self, message):
                if message.get('method') == 'turn/steer':
                    # The old turn (whose answer is already out) ends, and a revision lands, before the
                    # time check's reply comes back.
                    self.finish()
                    updates.put_nowait(('Find Hall B instead', [], 1))
                    asyncio.get_running_loop().call_later(0.05, self.reply, message, {'turnId': 'gone'})
                    return
                super().receive(message)

        def turn(process, text, params):
            seen.append(text)
            process.ack(params)
            if 'Find Hall B' in text:
                process.finish('Hall B seats 90.')
            else:
                process.say('Hall A seats 200.', 'final_answer')

        self.spawned, self.progress = [], []

        async def spawn(*command, **kwargs):
            self.spawned.append(SlowSteer(turn))
            return self.spawned[-1]

        worker = CodexTaskWorker(executable='/bin/codex', spawn=spawn, kill=lambda p: None, workspace='/tmp',
                                 first_report=0.02, next_report=None, report_grace=None,
                                 list_children=lambda pid: set(), kill_commands=lambda pid, spare: None)
        result = await worker.run_with_progress('Find Hall A', [], self.record, updates=updates)
        self.assertEqual(result, 'Hall B seats 90.')

    async def test_a_revision_that_arrives_while_the_thread_starts_replaces_the_first_brief(self):
        updates = asyncio.Queue()
        seen = []

        class SlowStart(FakeAppServer):
            def receive(self, message):
                if message.get('method') == 'thread/start':
                    updates.put_nowait(('Find Hall B instead', [], 1))
                super().receive(message)

        def turn(process, text, params):
            seen.append(text)
            process.ack(params)
            process.finish('Hall B seats 90.')

        self.spawned, self.progress = [], []

        async def spawn(*command, **kwargs):
            self.spawned.append(SlowStart(turn))
            return self.spawned[-1]

        worker = CodexTaskWorker(executable='/bin/codex', spawn=spawn, kill=lambda p: None, workspace='/tmp',
                                 first_report=None, list_children=lambda pid: set(),
                                 kill_commands=lambda pid, spare: None)
        result = await worker.run_with_progress('Find Hall A', [], self.record, updates=updates)
        self.assertEqual(result, 'Hall B seats 90.')
        self.assertEqual(len(seen), 1)
        self.assertNotIn('Find Hall A', seen[0])
        self.assertIn('Find Hall B instead', seen[0])
        self.assertIn(1, [p.get('applied_revision') for p in self.progress])

    async def test_a_failed_worker_refuses_revisions_before_it_cleans_up(self):
        def turn(process, text, params):
            process.finish(status='failed', error='boom')

        worker = self.make(turn)
        with self.assertRaises(ProviderError):
            await worker.run_with_progress('Go', [], self.record, updates=asyncio.Queue())
        self.assertTrue(any(p.get('updates_closed') for p in self.progress))

    async def test_revision_that_misses_the_turn_starts_the_next_one(self):
        updates = asyncio.Queue()
        seen = []

        def turn(process, text, params):
            seen.append(text)
            process.ack(params)
            if len(seen) == 1:
                updates.put_nowait(('Find Hall B instead', [], 1))
                # the steer will be refused; the old turn then ends with an answer to the old request
                asyncio.get_running_loop().call_later(0.05, process.finish, 'Hall A seats 200.')
            else:
                process.finish('Hall B seats 90.')

        worker = self.make(turn, server_options={'steer_fails': True, 'interrupt_late': True})
        result = await worker.run_with_progress('Find Hall A', [], self.record, updates=updates)
        self.assertEqual(result, 'Hall B seats 90.')
        self.assertEqual(len(self.sent('turn/start')), 2)
        self.assertTrue(self.stopped_commands, 'the ended turn may have left a command running')
        self.assertIn('Find Hall B instead', self.sent('turn/start')[1]['input'][0]['text'])

    async def test_interim_report_reaches_the_room_and_time_checks_are_steered(self):
        def turn(process, text, params):
            process.ack(params)
            if text.startswith('Time check'):
                process.say('```sparkie-interim\nAbout 200 seats, still checking.\n```')
                asyncio.get_running_loop().call_later(0.05, process.finish, 'Hall A seats 200.\nsparkie-status: confirmed')

        worker = self.make(turn, first_report=0.05, next_report=10, report_grace=5)
        result = await worker.run_with_progress('Find Hall A', [], self.record)
        self.assertEqual(result, 'Hall A seats 200.')
        self.assertTrue(self.sent('turn/steer')[0]['input'][0]['text'].startswith('Time check'))
        self.assertIn('About 200 seats, still checking.', [p.get('interim') for p in self.progress])

    async def test_provisional_answer_is_passed_on_and_the_worker_keeps_going_once(self):
        answers = iter(['Roughly 200.\nsparkie-status: provisional', 'Exactly 212.\nsparkie-status: provisional'])

        def turn(process, text, params):
            process.ack(params)
            process.finish(next(answers))

        worker = self.make(turn)
        result = await worker.run_with_progress('Find Hall A', [], self.record)
        self.assertEqual(result, 'Exactly 212.')
        self.assertEqual(len(self.sent('turn/start')), 2)
        self.assertIn('provisional', self.sent('turn/start')[1]['input'][0]['text'])
        self.assertIn('Roughly 200.', [p.get('interim') for p in self.progress])

    async def test_server_requests_are_refused_without_a_person(self):
        def turn(process, text, params):
            process.emit({'id': 'a1', 'method': 'item/commandExecution/requestApproval', 'params': {}})
            process.emit({'id': 'a2', 'method': 'item/tool/requestUserInput', 'params': {}})
            process.emit({'id': 'a3', 'method': 'something/new', 'params': {}})
            asyncio.get_running_loop().call_later(0.05, process.finish, 'ok')

        worker = self.make(turn)
        await worker.run_with_progress('Go', [], self.record)
        replies = {r['id']: r for r in self.spawned[0].replies}
        self.assertEqual(replies['a1']['result'], {'decision': 'decline'})
        self.assertEqual(replies['a2']['result'], {'answers': {}})
        self.assertIn('error', replies['a3'])

    async def test_failures_have_fixed_codes(self):
        cases = [(lambda p, t, a: p.finish(status='failed', error='Your access token could not be refreshed; please log in again'),
                  'codex_login_expired'),
                 (lambda p, t, a: p.finish(status='failed', error='Invalid credentials', info='unauthorized'),
                  'codex_login_expired'),
                 (lambda p, t, a: p.finish(status='failed', error='PRIVATE', info='usageLimitExceeded'), 'codex_usage_limit'),
                 (lambda p, t, a: p.finish(status='failed', error='PRIVATE details'), 'codex_failed'),
                 (lambda p, t, a: p.finish(''), 'codex_empty_result'),
                 (lambda p, t, a: p.stdout.lines.put_nowait(b''), 'codex_exited')]
        for turn, code in cases:
            worker = self.make(turn)
            with self.assertRaises(ProviderError) as caught:
                await worker.run_with_progress('Go', [], self.record)
            self.assertEqual(str(caught.exception), code)
            self.assertTrue(self.spawned[0].killed)

    async def test_a_revision_retried_in_a_new_turn_that_fails_ends_the_task(self):
        updates = asyncio.Queue()

        def turn(process, text, params):
            if 'revised' not in text:
                updates.put_nowait(('Find Hall B instead', [], 1))
                asyncio.get_running_loop().call_later(0.05, process.finish, 'Hall A seats 200.')
            else:
                process.finish(status='failed', error='Invalid credentials', info='unauthorized')

        worker = self.make(turn, server_options={'steer_fails': True})
        with self.assertRaises(ProviderError) as caught:
            await worker.run_with_progress('Find Hall A', [], self.record, updates=updates)
        self.assertEqual(str(caught.exception), 'codex_login_expired')
        self.assertEqual(len(self.sent('turn/start')), 2, 'the revision is retried once, never in a loop')

    async def test_a_turn_that_ends_on_commentary_alone_is_not_the_answer(self):
        def turn(process, text, params):
            if text.startswith('Your answer is provisional'):
                process.finish('Hall A seats 200.')
            else:
                process.say('I will look into it.')
                process.finish()

        worker = self.make(turn)
        self.assertEqual(await worker.run_with_progress('Find Hall A', [], self.record), 'Hall A seats 200.')

    async def test_the_owners_config_is_read_from_the_threads_own_folder(self):
        worker = self.make(lambda p, text, params: p.finish('ok'))
        await worker.run_with_progress('Go', [], self.record)
        self.assertEqual(self.sent('config/read')[0]['cwd'], self.sent('thread/start')[0]['cwd'])

    async def test_missing_cli(self):
        worker = CodexTaskWorker(workspace='/tmp')
        with mock.patch('shutil.which', return_value=None), self.assertRaises(ProviderError) as caught:
            await worker.run_with_progress('Go', [], self.record)
        self.assertEqual(str(caught.exception), 'codex_unavailable')


class ProcessTreeTests(unittest.TestCase):
    """The helpers that stop Codex commands, on a made-up process table."""
    TABLE = {
        100: (1, 100, '/opt/codex/bin/codex app-server'),
        101: (100, 101, '/opt/codex/vendor/bin/codex-code-mode-host'),  # Codex's own helper, started late
        102: (100, 102, '/bin/zsh'),                                     # a command, in a group of its own
        103: (102, 102, '/bin/sleep'),
        106: (100, 106, '/usr/bin/python3'),                             # a command zsh exec'd into
        107: (106, 108, '/usr/local/bin/worker'),                        # moved to a group of its own
        104: (100, 104, '/Applications/Tool.app/node_repl'),             # a connector from thread start
        105: (100, 100, '/bin/sh'),                                      # in the app-server's own group
        109: (100, 109, '/Applications/Codex Beta.app/Contents/MacOS/codex-code-mode-host'),  # spaces in path
        200: (1, 200, 'unrelated'),
    }

    def run_with(self, call, returncode=None):
        signals = []
        from sparkie import codex_worker
        with mock.patch.object(codex_worker, '_process_table', return_value=dict(self.TABLE)), \
                mock.patch.object(codex_worker.os, 'killpg', side_effect=lambda g, s: signals.append(('group', g, s))), \
                mock.patch.object(codex_worker.os, 'kill', side_effect=lambda p, s: signals.append(('pid', p, s))), \
                mock.patch.object(codex_worker.os, 'getpgrp', return_value=999):
            call(codex_worker)
        return signals

    def test_a_revision_stops_only_the_work_started_since_the_thread_began(self):
        from sparkie import codex_worker
        with mock.patch.object(codex_worker, '_process_table', return_value=dict(self.TABLE)):
            self.assertEqual(codex_worker._children(100), {101, 102, 104, 105, 106, 109})
        signals = self.run_with(lambda m: m._kill_commands(100, frozenset({104})))
        self.assertTrue(all(kind == 'group' for kind, _, _ in signals), 'never a bare pid')
        self.assertEqual({group for _, group, _ in signals}, {102, 106, 108})

    def test_the_end_of_a_task_freezes_the_server_then_stops_every_group_under_it(self):
        signals = self.run_with(lambda m: m._kill_group(mock.Mock(pid=100, returncode=None)))
        import signal as sig
        self.assertEqual(signals[0], ('group', 100, sig.SIGSTOP), 'the server and its helpers are frozen first')
        stops = [g for kind, g, s in signals if kind == 'group' and s == sig.SIGSTOP]
        kills = [g for kind, g, s in signals if kind == 'group' and s == sig.SIGKILL]
        self.assertEqual(set(stops), {100, 101, 102, 104, 106, 108, 109}, 'every group is frozen first')
        self.assertEqual(set(kills), {101, 102, 104, 106, 108, 109, 100})
        self.assertLess(max(i for i, x in enumerate(signals) if x[2] == sig.SIGSTOP),
                        min(i for i, x in enumerate(signals) if x[2] == sig.SIGKILL))
        self.assertEqual(signals[-1], ('group', 100, sig.SIGKILL))

    def test_nothing_is_stopped_on_a_revision_when_the_process_table_cannot_be_read(self):
        from sparkie import codex_worker
        signals = []
        with mock.patch.object(codex_worker, '_process_table', return_value=None), \
                mock.patch.object(codex_worker.os, 'killpg', side_effect=lambda g, s: signals.append(g)):
            self.assertIsNone(codex_worker._children(100))
            codex_worker._kill_commands(100, frozenset())
        self.assertEqual(signals, [])
        # Nor when the snapshot of what ran at thread start is missing: a connector could be hit.
        self.assertEqual(self.run_with(lambda m: m._kill_commands(100, None)), [])

    def test_only_codex_helpers_are_spared_not_codex_itself(self):
        from sparkie.codex_worker import CODEX_PROGRAM
        for name in ('codex-code-mode-host', 'codex-linux-sandbox', 'codex-responses-api-proxy'):
            self.assertTrue(CODEX_PROGRAM.match(name), name)
        for name in ('codex', 'codex-export', 'python3', 'zsh'):
            self.assertFalse(CODEX_PROGRAM.match(name), name)

    def test_a_server_that_already_exited_is_not_walked(self):
        signals = self.run_with(lambda m: m._kill_group(mock.Mock(pid=100, returncode=0)))
        import signal as sig
        self.assertEqual(signals, [('group', 100, sig.SIGKILL)])


class WiringTests(unittest.IsolatedAsyncioTestCase):
    def test_the_dispatcher_offers_the_workers_own_models(self):
        from sparkie.codex_worker import CODEX_MODELS
        from sparkie.dispatcher import instructions_for
        text = instructions_for('work', models=CODEX_MODELS)
        self.assertIn('"gpt-6.2-astra" for', text)
        self.assertIn('"model": "gpt-6.2-sol" | "gpt-6.2-astra" | "gpt-6.1-terra"', text)
        self.assertNotIn('haiku', text)
        self.assertIn('"haiku" for a quick fact lookup', instructions_for('work'))

    async def test_an_expired_login_fails_the_task_with_a_note_the_voice_can_say(self):
        from sparkie.task_center import TaskCenter, TranscriptLedger

        class Worker:
            backend, model = 'codex', None
            async def run_with_progress(self, request, transcript, progress):
                raise ProviderError('codex_login_expired')

        with tempfile.TemporaryDirectory() as directory:
            center = TaskCenter(TranscriptLedger(directory), Worker(), lambda *a, **k: None)
            task = center.submit('look at my screen')['task_id']
            await asyncio.gather(*center.runners.values())
            status = center.status(task)
            self.assertEqual((status['status'], status['error']), ('failed', 'codex_login_expired'))
            self.assertIn('codex login', status['note'])
            await center.close()


if __name__ == '__main__':
    unittest.main()
