"""Codex task worker over a fake `codex app-server`: thread setup, access, revisions, reports, failures."""
import asyncio
import json
from pathlib import Path
import tempfile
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

    def __init__(self, turn, mcp=('calendar', 'computer-use'), steer_fails=False):
        self.turn_behaviour, self.mcp, self.steer_fails = turn, mcp, steer_fails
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

    async def test_revision_during_a_turn_is_steered_into_it(self):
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
        self.assertEqual(len(self.sent('turn/start')), 1)
        steer = self.sent('turn/steer')[0]
        self.assertEqual(steer['expectedTurnId'], 'turn-1')
        self.assertIn('The task was revised', steer['input'][0]['text'])
        self.assertTrue(any(p.get('update_delivery') == 'delivered' for p in self.progress))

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

        worker = self.make(turn, server_options={'steer_fails': True})
        result = await worker.run_with_progress('Find Hall A', [], self.record, updates=updates)
        self.assertEqual(result, 'Hall B seats 90.')
        self.assertEqual(len(self.sent('turn/start')), 2)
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
