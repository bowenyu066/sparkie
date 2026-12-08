"""Scout backends with fake CLI processes: session reuse, deltas, restarts and failures."""
import asyncio
import json
import tempfile
from pathlib import Path
import unittest
from unittest import mock

from sparkie.scout import ScoutRequest, ScoutError
from sparkie.codex_worker import DEFAULT_CODEX_EFFORT, DEFAULT_CODEX_MODEL
from sparkie.scout_backends import (ClaudeCliBackend, CodexAppServerBackend, CodexExecBackend,
                                   configured_scout, configured_scout_backend)
from test_codex_worker import FakeAppServer


def request(lines, new_from, items='[]', reason='new lines'):
    rendered = [f'{n} [00:00] Ann: line {n}' for n in range(1, lines + 1)]
    return ScoutRequest('instructions', '\n'.join(rendered), new_from, lines,
                           '\n'.join(rendered[new_from - 1:]), items, reason)


class FakeStdin:
    def __init__(self, process):
        self.process = process
        self.closed = False

    def write(self, data):
        for line in data.decode().splitlines():
            self.process.received.append(json.loads(line)['message']['content'])
            self.process.respond()

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class FakeStdout:
    def __init__(self):
        self.lines = asyncio.Queue()

    async def readline(self):
        return await self.lines.get()


class FakeClaude:
    """Answers each user message with scripted events; None in the script means stay silent."""

    def __init__(self, script):
        self.script = script
        self.received = []
        self.returncode = None
        self.pid = 4242
        self.stdin, self.stdout = FakeStdin(self), FakeStdout()
        self.killed = False

    def respond(self):
        reply = self.script.pop(0) if self.script else {'type': 'result', 'subtype': 'success', 'result': '{}'}
        if reply is None:
            return
        if reply == 'eof':
            self.returncode = 1
            self.stdout.lines.put_nowait(b'')
            return
        self.stdout.lines.put_nowait(b'{"type": "assistant"}\n')
        self.stdout.lines.put_nowait(b'not json\n')
        self.stdout.lines.put_nowait(json.dumps(reply).encode() + b'\n')

    async def wait(self):
        return self.returncode


def ok(text):
    return {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': text,
            'usage': {'input_tokens': 3}}


class ClaudeBackendTests(unittest.IsolatedAsyncioTestCase):
    def make(self, *scripts, **options):
        self.spawned, self.commands = [], []
        scripts = list(scripts)

        async def spawn(*command, **kwargs):
            self.commands.append((command, kwargs))
            process = FakeClaude(scripts.pop(0))
            self.spawned.append(process)
            return process

        def kill(process):
            process.killed = True
            process.returncode = -9

        return ClaudeCliBackend(executable='/bin/claude', spawn=spawn, kill=kill, **options)

    async def test_first_call_sends_everything_and_later_calls_only_unseen_lines(self):
        backend = self.make([ok('{"actions": []}'), ok('{"actions": [1]}')], model='sonnet', effort='low')
        with mock.patch.dict('os.environ', {'ANTHROPIC_API_KEY': 'exported-key'}):
            self.assertEqual(await backend.decide(request(2, 1)), '{"actions": []}')
        self.assertEqual(await backend.decide(request(4, 3, reason='task t1 finished')), '{"actions": [1]}')
        self.assertEqual(len(self.spawned), 1, 'one process serves the whole meeting')
        first, second = self.spawned[0].received
        self.assertIn('1 [00:00] Ann: line 1', first)
        self.assertNotIn('line 1\n', second)
        self.assertIn('3 [00:00] Ann: line 3\n4 [00:00] Ann: line 4', second)
        self.assertIn('task t1 finished', second)
        command, kwargs = self.commands[0]
        for flag in ('--tools', '--no-session-persistence', '--strict-mcp-config', '--system-prompt'):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index('--tools') + 1], '')
        self.assertEqual(command[command.index('--model') + 1], 'sonnet')
        self.assertEqual(command[command.index('--effort') + 1], 'low')
        self.assertTrue(kwargs['start_new_session'])
        self.assertNotIn('ANTHROPIC_API_KEY', kwargs['env'])
        self.assertTrue(Path(kwargs['cwd']).name.startswith('sparkie-scout-'))
        self.assertEqual(backend.last_usage, {'input_tokens': 3})
        await backend.close()
        self.assertTrue(self.spawned[0].killed)
        self.assertFalse(Path(kwargs['cwd']).exists())

    async def test_lines_whose_reply_was_not_applied_are_flagged_not_repeated(self):
        backend = self.make([ok('garbage'), ok('{"actions": []}')])
        await backend.decide(request(2, 1))
        # The scout could not use that reply, so its cursor is still 0 and lines 1-2 come again.
        await backend.decide(request(3, 1))
        second = self.spawned[0].received[1]
        self.assertNotIn('Ann: line 1', second)
        self.assertIn('3 [00:00] Ann: line 3', second)
        self.assertIn('Lines 1 to 2 were in an earlier message, but your reply to them may not have been fully applied',
                      second)
        self.assertIn('propose only the changes that are still missing', second)
        await backend.close()

    async def test_error_result_restarts_with_full_transcript(self):
        backend = self.make([{'type': 'result', 'subtype': 'error_during_execution', 'is_error': True}],
                            [ok('{"actions": []}')])
        with self.assertRaises(ScoutError) as caught:
            await backend.decide(request(2, 1))
        self.assertEqual(caught.exception.args[0], 'backend_error')
        self.assertTrue(self.spawned[0].killed)
        await backend.decide(request(3, 1))
        self.assertEqual(len(self.spawned), 2)
        self.assertIn('1 [00:00] Ann: line 1', self.spawned[1].received[0])
        await backend.close()

    async def test_timeout_kills_the_process(self):
        backend = self.make([None], [ok('{"actions": []}')], timeout=0.05)
        with self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_timeout')
        self.assertTrue(self.spawned[0].killed)
        self.assertEqual(await backend.decide(request(1, 1)), '{"actions": []}')
        await backend.close()

    async def test_process_exit_is_reported_and_next_call_restarts(self):
        backend = self.make(['eof'], [ok('{"actions": []}')])
        with self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_exited')
        await backend.decide(request(2, 2))
        self.assertIn('1 [00:00] Ann: line 1', self.spawned[1].received[0])
        await backend.close()

    async def test_large_session_is_restarted(self):
        backend = self.make([ok('{"actions": []}')], [ok('{"actions": []}')], max_session_chars=10)
        await backend.decide(request(1, 1))
        await backend.decide(request(2, 2))
        self.assertEqual(len(self.spawned), 2)
        self.assertTrue(self.spawned[0].killed)
        self.assertIn('1 [00:00] Ann: line 1', self.spawned[1].received[0])
        await backend.close()

    async def test_new_instructions_start_a_new_session(self):
        backend = self.make([ok('{"actions": []}')], [ok('{"actions": []}')])
        await backend.decide(request(1, 1))
        changed = request(2, 2)
        changed = ScoutRequest('other mode', *[getattr(changed, f) for f in
                                                 ('transcript', 'new_from', 'new_to', 'new_lines', 'items', 'reason')])
        await backend.decide(changed)
        self.assertEqual(len(self.spawned), 2)
        command = self.commands[1][0]
        self.assertEqual(command[command.index('--system-prompt') + 1], 'other mode')
        self.assertIn('1 [00:00] Ann: line 1', self.spawned[1].received[0])
        await backend.close()

    async def test_cancelled_call_leaves_no_half_session(self):
        backend = self.make([None], [ok('{"actions": []}')])
        call = asyncio.create_task(backend.decide(request(1, 1)))
        await asyncio.sleep(0.01)
        call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        self.assertTrue(self.spawned[0].killed)
        await backend.decide(request(1, 1))
        self.assertEqual(len(self.spawned), 2)
        await backend.close()

    async def test_missing_cli(self):
        async def spawn(*command, **kwargs):
            raise FileNotFoundError(command[0])
        backend = ClaudeCliBackend(executable='/missing/claude', spawn=spawn)
        with self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_unavailable')


class FakeCodex:
    def __init__(self, command, reply, returncode, delay):
        self.output = Path(command[command.index('--output-last-message') + 1])
        self.reply, self.returncode_after, self.delay = reply, returncode, delay
        self.returncode = None
        self.pid = 4343
        self.stdin_data = None
        self.killed = False

    async def communicate(self, data):
        self.stdin_data = data.decode()
        await asyncio.sleep(self.delay)
        if isinstance(self.reply, bytes):
            self.output.write_bytes(self.reply)
        elif self.reply is not None:
            self.output.write_text(self.reply)
        self.returncode = self.returncode_after
        return b'', b''

    async def wait(self):
        return self.returncode


class CodexBackendTests(unittest.IsolatedAsyncioTestCase):
    def make(self, reply='{"actions": []}', returncode=0, delay=0, **options):
        self.spawned = []

        async def spawn(*command, **kwargs):
            process = FakeCodex(command, reply, returncode, delay)
            process.command, process.kwargs = command, kwargs
            self.spawned.append(process)
            return process

        def kill(process):
            process.killed = True
            process.returncode = -9

        return CodexExecBackend(executable='/bin/codex', spawn=spawn, kill=kill, **options)

    async def test_each_call_is_stateless_with_full_transcript(self):
        backend = self.make(model='gpt-x', effort='medium')
        with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'voice-key', 'CODEX_API_KEY': 'other-key'}):
            self.assertEqual(await backend.decide(request(3, 3)), '{"actions": []}')
        process = self.spawned[0]
        self.assertIn('1 [00:00] Ann: line 1', process.stdin_data)
        self.assertTrue(process.stdin_data.startswith('instructions'))
        command = process.command
        self.assertEqual(command[command.index('-s') + 1], 'read-only')
        self.assertEqual(command[command.index('-m') + 1], 'gpt-x')
        self.assertIn('model_reasoning_effort="medium"', command)
        self.assertNotIn('--dangerously-bypass-approvals-and-sandbox', command)
        self.assertNotIn('OPENAI_API_KEY', process.kwargs['env'])
        self.assertNotIn('CODEX_API_KEY', process.kwargs['env'])
        # No user config means no MCP servers or plugins; the model gets no shell or web either.
        for flag in ('--ignore-user-config', '--ignore-rules', 'web_search="disabled"'):
            self.assertIn(flag, command)
        disabled = {command[i + 1] for i, part in enumerate(command) if part == '--disable'}
        self.assertTrue({'shell_tool', 'unified_exec', 'apps', 'plugins', 'computer_use'} <= disabled)

    async def test_failures_have_fixed_codes(self):
        for options, code in (({'returncode': 1}, 'backend_error'), ({'reply': None}, 'backend_error'),
                              ({'reply': b'\xff\xfe'}, 'backend_error'),
                              ({'delay': 1, 'timeout': 0.02}, 'backend_timeout')):
            with self.subTest(code=code, options=options):
                backend = self.make(**options)
                with self.assertRaises(ScoutError) as caught:
                    await backend.decide(request(1, 1))
                self.assertEqual(caught.exception.args[0], code)
        self.assertTrue(self.spawned[-1].killed)


class CodexAppServerBackendTests(unittest.IsolatedAsyncioTestCase):
    """One app-server and one thread for the meeting; each call is one turn."""

    def make(self, turn=None, **options):
        self.spawned = []
        self.prompts = []

        def answer(process, text, params):
            self.prompts.append(text)
            process.finish(f'reply {len(self.prompts)}')

        async def spawn(*command, **kwargs):
            process = FakeAppServer(turn or answer)
            process.command, process.kwargs = command, kwargs
            self.spawned.append(process)
            return process

        def kill(process):
            process.killed = True
            process.returncode = -9

        return CodexAppServerBackend(executable='/bin/codex', spawn=spawn, kill=kill, **options)

    def sent(self, process, method):
        return [r['params'] for r in process.requests if r['method'] == method]

    async def test_one_thread_gets_the_transcript_once_then_only_new_lines(self):
        backend = self.make()
        with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'voice-key'}):
            self.assertEqual(await backend.decide(request(2, 1)), 'reply 1')
        self.assertEqual(await backend.decide(request(4, 3)), 'reply 2')
        self.assertEqual(len(self.spawned), 1)
        process = self.spawned[0]
        self.assertEqual(process.command, ('/bin/codex', 'app-server'))
        self.assertNotIn('OPENAI_API_KEY', process.kwargs['env'])
        self.assertIn('line 1', self.prompts[0])
        self.assertNotIn('line 1', self.prompts[1])
        self.assertIn('line 4', self.prompts[1])
        [thread] = self.sent(process, 'thread/start')
        self.assertEqual((thread['model'], thread['sandbox'], thread['approvalPolicy'], thread['ephemeral']),
                         (DEFAULT_CODEX_MODEL, 'read-only', 'never', True))
        self.assertTrue(thread['developerInstructions'].startswith('instructions'))
        config = thread['config']
        self.assertEqual(config['model_reasoning_effort'], DEFAULT_CODEX_EFFORT)
        self.assertEqual(config['web_search'], 'disabled')
        for key in ('features.shell_tool', 'features.unified_exec', 'features.computer_use',
                    'features.browser_use', 'features.apps', 'features.plugins', 'features.multi_agent',
                    'features.memories', 'mcp_servers.calendar.enabled', 'mcp_servers.computer-use.enabled'):
            self.assertIs(config[key], False, key)
        await backend.close()
        self.assertTrue(process.killed)

    async def test_commentary_is_not_the_reply(self):
        def turn(process, text, params):
            process.say('Reading the transcript.')
            process.finish('{"actions": []}')
        backend = self.make(turn)
        self.assertEqual(await backend.decide(request(1, 1)), '{"actions": []}')

        def commentary_only(process, text, params):
            process.say('{"actions": []}')
            process.finish()
        backend = self.make(commentary_only)
        with self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_error')

    async def test_a_refused_request_keeps_its_reason(self):
        backend = self.make()
        original = FakeAppServer.receive

        def receive(process, message):
            if message.get('method') == 'turn/start':
                process.emit({'id': message['id'], 'error': {'code': -1, 'message': '401 Unauthorized'}})
                return
            original(process, message)
        with mock.patch.object(FakeAppServer, 'receive', receive), self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_login_expired')
        self.assertTrue(self.spawned[0].killed)

    async def test_a_server_that_exited_and_closed_its_output_is_not_killed_later(self):
        backend = self.make()
        await backend.decide(request(1, 1))
        process = self.spawned[0]
        process.returncode = 0
        process.stdout.lines.put_nowait(b'')
        await asyncio.sleep(0)
        await backend.close()
        self.assertFalse(process.killed)

    async def test_missing_temporary_folder(self):
        backend = self.make()
        with mock.patch('tempfile.TemporaryDirectory', side_effect=OSError), \
                self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_unavailable')

    async def test_the_group_is_killed_when_the_server_exits_but_its_output_is_still_held(self):
        # The app-server died, but a command it started keeps the pipe open, so the turn never ends.
        backend = self.make(lambda p, t, a: setattr(p, 'returncode', 1), timeout=0.05)
        with self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_timeout')
        self.assertTrue(self.spawned[0].killed)

    async def test_no_tool_feature_that_codex_turns_on_by_default_is_left_on(self):
        backend = self.make()
        await backend.decide(request(1, 1))
        config = self.sent(self.spawned[0], 'thread/start')[0]['config']
        for feature in ('view_image', 'sleep_tool', 'browser_use_external', 'image_generation', 'skill_search',
                        'tool_suggest', 'goals', 'hooks', 'in_app_browser', 'in_app_local_automation'):
            self.assertIs(config[f'features.{feature}'], False, feature)

    async def test_new_instructions_start_over(self):
        backend = self.make()
        await backend.decide(request(1, 1))
        await backend.decide(ScoutRequest('other mode', '1 [00:00] Ann: line 1', 1, 1, '', '[]', 'r'))
        self.assertEqual(len(self.spawned), 2)
        self.assertTrue(self.spawned[0].killed)

    async def test_a_large_thread_starts_over(self):
        # Sized so the first two exchanges fit and the third goes past the limit by what was sent.
        first = len(request(1, 1).full_prompt()) + len('reply 1')
        second = len(request(2, 2).delta_prompt(1)) + len('reply 2')
        backend = self.make(max_session_chars=first + second - 1)
        await backend.decide(request(1, 1))
        await backend.decide(request(2, 2))
        self.assertEqual(len(self.spawned), 1)
        self.assertNotIn('Ann: line 1', self.prompts[-1])
        await backend.decide(request(3, 3))
        self.assertEqual(len(self.spawned), 2)
        self.assertIn('Ann: line 1', self.prompts[-1])

    async def test_failures_have_fixed_codes_and_the_next_call_starts_clean(self):
        cases = (
            (lambda p, t, a: p.finish(status='failed', error='boom'), {}, 'backend_error'),
            (lambda p, t, a: p.finish(status='failed', error='401 Unauthorized', info='unauthorized'), {},
             'backend_login_expired'),
            (lambda p, t, a: p.finish(status='failed', error='limit', info='usageLimitExceeded'), {},
             'backend_usage_limit'),
            (lambda p, t, a: p.finish(status='failed', error='Usage limit exceeded, try later'), {},
             'backend_usage_limit'),
            (lambda p, t, a: p.finish(), {}, 'backend_error'),  # finished with no reply
            (lambda p, t, a: None, {'timeout': 0.05}, 'backend_timeout'),
            (lambda p, t, a: p.stdout.lines.put_nowait(b''), {}, 'backend_exited'),
        )
        for turn, options, code in cases:
            with self.subTest(code=code):
                backend = self.make(turn, **options)
                with self.assertRaises(ScoutError) as caught:
                    await backend.decide(request(1, 1))
                self.assertEqual(caught.exception.args[0], code)
                self.assertTrue(self.spawned[0].killed)
                self.assertIsNone(backend.server)

    async def test_cancelled_call_leaves_no_half_thread(self):
        backend = self.make(lambda p, t, a: None)
        call = asyncio.create_task(backend.decide(request(1, 1)))
        await asyncio.sleep(0.02)
        call.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await call
        self.assertTrue(self.spawned[0].killed)
        self.assertIsNone(backend.server)

    async def test_missing_cli(self):
        backend = CodexAppServerBackend()
        with mock.patch('shutil.which', return_value=None), self.assertRaises(ScoutError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_unavailable')


class ConfigTests(unittest.TestCase):
    def test_configured_backend(self):
        backend = configured_scout_backend({})
        self.assertIsInstance(backend, CodexAppServerBackend)
        self.assertEqual((backend.model, backend.effort), (DEFAULT_CODEX_MODEL, DEFAULT_CODEX_EFFORT))
        backend = configured_scout_backend({'SPARKIE_SCOUT_BACKEND': 'claude'})
        self.assertIsInstance(backend, ClaudeCliBackend)
        self.assertIsNone(backend.model)
        backend = configured_scout_backend({'SPARKIE_SCOUT_BACKEND': 'codex-exec',
                                                 'SPARKIE_SCOUT_MODEL': 'gpt-x',
                                                 'SPARKIE_SCOUT_EFFORT': 'low',
                                                 'SPARKIE_SCOUT_TIMEOUT': '30'})
        self.assertEqual((type(backend), backend.model, backend.effort, backend.timeout),
                         (CodexExecBackend, 'gpt-x', 'low', 30.0))
        for env in ({'SPARKIE_SCOUT_BACKEND': 'devin'}, {'SPARKIE_SCOUT_TIMEOUT': '0'}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                configured_scout_backend(env)

    def test_settings_from_before_the_rename_still_work_and_new_ones_win(self):
        # The scout was called the dispatcher until 8 December 2026; older .env files must keep working.
        backend = configured_scout_backend({'SPARKIE_DISPATCHER_BACKEND': 'codex-exec',
                                            'SPARKIE_DISPATCHER_MODEL': 'gpt-old',
                                            'SPARKIE_SCOUT_MODEL': 'gpt-new',
                                            'SPARKIE_DISPATCHER_TIMEOUT': '12'})
        self.assertEqual((type(backend), backend.model, backend.timeout), (CodexExecBackend, 'gpt-new', 12.0))
        with tempfile.TemporaryDirectory() as folder:
            scout = configured_scout(Path(folder), lambda *a, **k: None,
                                     env={'SPARKIE_DISPATCHER': 'shadow', 'SPARKIE_DISPATCHER_INITIATIVE': 'quiet',
                                          'SPARKIE_DISPATCHER_DRAIN_SECONDS': '2'})
            self.assertEqual((scout.mode, scout.initiative, scout.drain_seconds), ('shadow', 'quiet', 2.0))
            # A new name that is set, even to off or empty, wins over an old one still saying work.
            for value in ('off', ''):
                self.assertIsNone(configured_scout(Path(folder), lambda *a, **k: None,
                                                   env={'SPARKIE_SCOUT': value, 'SPARKIE_DISPATCHER': 'work'}))


if __name__ == '__main__':
    unittest.main()
