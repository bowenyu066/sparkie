"""Dispatcher backends with fake CLI processes: session reuse, deltas, restarts and failures."""
import asyncio
import json
from pathlib import Path
import unittest
from unittest import mock

from sparkie.dispatcher import DispatchRequest, DispatcherError
from sparkie.dispatcher_backends import (ClaudeCliBackend, CodexExecBackend, configured_dispatcher_backend)


def request(lines, new_from, items='[]', reason='new lines'):
    rendered = [f'{n} [00:00] Ann: line {n}' for n in range(1, lines + 1)]
    return DispatchRequest('instructions', '\n'.join(rendered), new_from, lines,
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
        self.assertTrue(Path(kwargs['cwd']).name.startswith('sparkie-dispatcher-'))
        self.assertEqual(backend.last_usage, {'input_tokens': 3})
        await backend.close()
        self.assertTrue(self.spawned[0].killed)
        self.assertFalse(Path(kwargs['cwd']).exists())

    async def test_lines_whose_reply_was_not_applied_are_flagged_not_repeated(self):
        backend = self.make([ok('garbage'), ok('{"actions": []}')])
        await backend.decide(request(2, 1))
        # The dispatcher could not use that reply, so its cursor is still 0 and lines 1-2 come again.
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
        with self.assertRaises(DispatcherError) as caught:
            await backend.decide(request(2, 1))
        self.assertEqual(caught.exception.args[0], 'backend_error')
        self.assertTrue(self.spawned[0].killed)
        await backend.decide(request(3, 1))
        self.assertEqual(len(self.spawned), 2)
        self.assertIn('1 [00:00] Ann: line 1', self.spawned[1].received[0])
        await backend.close()

    async def test_timeout_kills_the_process(self):
        backend = self.make([None], [ok('{"actions": []}')], timeout=0.05)
        with self.assertRaises(DispatcherError) as caught:
            await backend.decide(request(1, 1))
        self.assertEqual(caught.exception.args[0], 'backend_timeout')
        self.assertTrue(self.spawned[0].killed)
        self.assertEqual(await backend.decide(request(1, 1)), '{"actions": []}')
        await backend.close()

    async def test_process_exit_is_reported_and_next_call_restarts(self):
        backend = self.make(['eof'], [ok('{"actions": []}')])
        with self.assertRaises(DispatcherError) as caught:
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
        changed = DispatchRequest('other mode', *[getattr(changed, f) for f in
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
        with self.assertRaises(DispatcherError) as caught:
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
                with self.assertRaises(DispatcherError) as caught:
                    await backend.decide(request(1, 1))
                self.assertEqual(caught.exception.args[0], code)
        self.assertTrue(self.spawned[-1].killed)


class ConfigTests(unittest.TestCase):
    def test_configured_backend(self):
        backend = configured_dispatcher_backend({})
        self.assertIsInstance(backend, ClaudeCliBackend)
        self.assertIsNone(backend.model)
        backend = configured_dispatcher_backend({'SPARKIE_DISPATCHER_BACKEND': 'codex',
                                                 'SPARKIE_DISPATCHER_MODEL': 'gpt-x',
                                                 'SPARKIE_DISPATCHER_EFFORT': 'low',
                                                 'SPARKIE_DISPATCHER_TIMEOUT': '30'})
        self.assertEqual((type(backend), backend.model, backend.effort, backend.timeout),
                         (CodexExecBackend, 'gpt-x', 'low', 30.0))
        for env in ({'SPARKIE_DISPATCHER_BACKEND': 'devin'}, {'SPARKIE_DISPATCHER_TIMEOUT': '0'}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                configured_dispatcher_backend(env)


if __name__ == '__main__':
    unittest.main()
