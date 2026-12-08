"""Backends that turn a DispatchRequest into the dispatcher model's reply text.

Both reuse a local CLI login, as the task workers do, so no API key is needed:

- ClaudeCliBackend keeps one `claude -p` process open in stream-json mode. The first call
  sends the whole transcript; later calls send only the lines that session has not seen,
  which keeps each call short and lets the CLI reuse its prompt cache. The process is
  restarted with the full transcript after a failure or once the session grows large.
- CodexExecBackend runs one `codex exec` per call with the full transcript. It is slower
  (a cold start every time) but holds no state, so it is the simple fallback.

Neither backend gives the model tools. Failures raise DispatcherError with a fixed code;
the dispatcher keeps its read cursor and tries again on the next wake.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import tempfile

from .dispatcher import Dispatcher, DispatcherError, MeetingTranscript
from .fast import configured_fast_model
from .items import ItemList


DEFAULT_TIMEOUT = 90.0
# Model tools Codex would otherwise offer. The dispatcher only reads and replies.
CODEX_DISABLED_FEATURES = ('shell_tool', 'unified_exec', 'apps', 'plugins', 'browser_use', 'in_app_browser',
                           'computer_use', 'image_generation', 'skill_search', 'tool_suggest')
MAX_SESSION_CHARS = 400_000
STREAM_LIMIT = 8 * 2**20
MAX_BRIEFING = 20_000  # characters of pre-meeting background


def _login_env(*keys):
    """The child bills through its CLI login, never through an API key exported for something else."""
    env = dict(os.environ)
    for key in keys:
        env.pop(key, None)
    return env


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class ClaudeCliBackend:
    name = 'claude'

    def __init__(self, *, model=None, effort=None, timeout=DEFAULT_TIMEOUT, executable=None,
                 spawn=asyncio.create_subprocess_exec, kill=_kill_group, max_session_chars=MAX_SESSION_CHARS):
        self.model, self.effort, self.timeout = model, effort, timeout
        self.instructions = None
        self.executable = executable
        self.spawn, self.kill = spawn, kill
        self.max_session_chars = max_session_chars
        self.process = None
        self.directory = None
        self.seen_to = 0
        self.sent_chars = 0
        self.lock = asyncio.Lock()
        self.last_usage = None

    def command(self, instructions):
        executable = self.executable or shutil.which('claude')
        if not executable:
            raise DispatcherError('backend_unavailable')
        command = [executable, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
                   '--verbose', '--system-prompt', instructions, '--tools', '', '--strict-mcp-config',
                   '--setting-sources', '', '--no-session-persistence', '--disable-slash-commands']
        if self.model:
            command += ['--model', self.model]
        if self.effort:
            command += ['--effort', self.effort]
        return command

    async def decide(self, request):
        async with self.lock:
            # A new mode means new instructions, which only a new session can take.
            fresh = (self.process is None or self.process.returncode is not None
                     or self.sent_chars > self.max_session_chars or request.instructions != self.instructions)
            if fresh:
                await self._stop()
                await self._start(request.instructions)
                prompt = request.full_prompt()
            else:
                prompt = request.delta_prompt(self.seen_to)
            try:
                reply = await asyncio.wait_for(self._exchange(prompt), self.timeout)
            except TimeoutError:
                await self._stop()
                raise DispatcherError('backend_timeout') from None
            except DispatcherError:
                await self._stop()
                raise
            except (OSError, ValueError, asyncio.IncompleteReadError):
                await self._stop()
                raise DispatcherError('backend_exited') from None
            except asyncio.CancelledError:
                # A half-finished exchange leaves the session out of step; start clean next time.
                await self._stop()
                raise
            self.seen_to = max(self.seen_to, request.new_to)
            return reply

    async def _start(self, instructions):
        self.directory = tempfile.TemporaryDirectory(prefix='sparkie-dispatcher-')
        try:
            self.process = await self.spawn(
                *self.command(instructions), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd=self.directory.name, start_new_session=True,
                limit=STREAM_LIMIT, env=_login_env('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN'))
        except OSError:
            self.directory.cleanup()
            self.directory = None
            raise DispatcherError('backend_unavailable') from None
        self.instructions = instructions
        self.seen_to = 0
        self.sent_chars = 0

    async def _exchange(self, prompt):
        message = {'type': 'user', 'message': {'role': 'user', 'content': prompt}}
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + '\n').encode())
        await self.process.stdin.drain()
        self.sent_chars += len(prompt)
        while True:
            line = await self.process.stdout.readline()
            if not line:
                raise DispatcherError('backend_exited')
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict) or event.get('type') != 'result':
                continue
            self.last_usage = event.get('usage')
            result = event.get('result')
            if event.get('is_error') or event.get('subtype') != 'success' or not isinstance(result, str):
                raise DispatcherError('backend_error')
            self.sent_chars += len(result)
            return result

    async def _stop(self):
        process, self.process = self.process, None
        if process is not None and process.returncode is None:
            with contextlib.suppress(Exception):
                process.stdin.close()
            self.kill(process)
            with contextlib.suppress(Exception):
                await process.wait()
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None

    async def close(self):
        async with self.lock:
            await self._stop()


class CodexExecBackend:
    name = 'codex'

    def __init__(self, *, model=None, effort=None, timeout=DEFAULT_TIMEOUT, executable=None,
                 spawn=asyncio.create_subprocess_exec, kill=_kill_group):
        self.model, self.effort, self.timeout = model, effort, timeout
        self.executable = executable
        self.spawn, self.kill = spawn, kill

    def command(self, directory, output):
        executable = self.executable or shutil.which('codex')
        if not executable:
            raise DispatcherError('backend_unavailable')
        # No user config (so no MCP servers or plugins), no rules, no shell and no web search.
        command = [executable, 'exec', '--ephemeral', '--skip-git-repo-check', '--ignore-user-config',
                   '--ignore-rules', '-s', 'read-only', '--color', 'never', '--cd', directory,
                   '--output-last-message', output, '-c', 'web_search="disabled"']
        for feature in CODEX_DISABLED_FEATURES:
            command += ['--disable', feature]
        if self.model:
            command += ['-m', self.model]
        if self.effort:
            command += ['-c', f'model_reasoning_effort="{self.effort}"']
        return command + ['-']

    async def decide(self, request):
        prompt = (f'{request.instructions}\n\nYou have no tools for this job and must not run commands. '
                  f'Read the request below and reply.\n\n{request.full_prompt()}')
        with tempfile.TemporaryDirectory(prefix='sparkie-dispatcher-') as directory:
            output = Path(directory) / 'reply.txt'
            env = _login_env('OPENAI_API_KEY', 'CODEX_API_KEY')
            try:
                process = await self.spawn(
                    *self.command(directory, str(output)), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, cwd=directory,
                    env=env, start_new_session=True)
            except OSError:
                raise DispatcherError('backend_unavailable') from None
            try:
                await asyncio.wait_for(process.communicate(prompt.encode()), self.timeout)
            except (Exception, asyncio.CancelledError) as exc:
                if process.returncode is None:
                    self.kill(process)
                    with contextlib.suppress(Exception):
                        await process.wait()
                if isinstance(exc, TimeoutError):
                    raise DispatcherError('backend_timeout') from None
                if isinstance(exc, (OSError, ValueError)):
                    raise DispatcherError('backend_error') from None
                raise
            if process.returncode != 0:
                raise DispatcherError('backend_error')
            try:
                return output.read_text()
            except (OSError, UnicodeDecodeError):
                raise DispatcherError('backend_error') from None

    async def close(self):
        return None


BACKENDS = {'claude': ClaudeCliBackend, 'codex': CodexExecBackend}


def configured_dispatcher_backend(env=None):
    """SPARKIE_DISPATCHER_BACKEND (claude or codex), _MODEL, _EFFORT and _TIMEOUT seconds."""
    env = os.environ if env is None else env
    kind = env.get('SPARKIE_DISPATCHER_BACKEND') or 'claude'
    if kind not in BACKENDS:
        raise ValueError('SPARKIE_DISPATCHER_BACKEND must be claude or codex')
    timeout = float(env.get('SPARKIE_DISPATCHER_TIMEOUT') or DEFAULT_TIMEOUT)
    if timeout <= 0:
        raise ValueError('SPARKIE_DISPATCHER_TIMEOUT must be positive')
    return BACKENDS[kind](model=env.get('SPARKIE_DISPATCHER_MODEL') or None,
                          effort=env.get('SPARKIE_DISPATCHER_EFFORT') or None, timeout=timeout)


def configured_dispatcher(directory, emit, env=None, tasks=None):
    """SPARKIE_DISPATCHER=shadow or work builds a dispatcher that keeps items.json in the session directory.

    Work mode also starts background workers through the given task center. Unset or "off"
    returns None, so the live session is unchanged. SPARKIE_DISPATCHER_DRAIN_SECONDS
    (default 5) bounds how long shutdown waits for the last lines to be read. SPARKIE_DISPATCHER_INITIATIVE
    is quiet, limited (default), full or junior; SPARKIE_DISPATCHER_PROACTIVE=1 is an older spelling of full.
    Work mode runs the fast checks on SPARKIE_FAST_MODEL (see fast.py). SPARKIE_DISPATCHER_CONTEXT optionally
    names a file of background the dispatcher reads before the meeting, as a junior engineer would.
    """
    env = os.environ if env is None else env
    mode = env.get('SPARKIE_DISPATCHER') or 'off'
    if mode == 'off':
        return None
    if mode not in ('shadow', 'work'):
        raise ValueError('SPARKIE_DISPATCHER must be off, shadow or work')
    drain = float(env.get('SPARKIE_DISPATCHER_DRAIN_SECONDS') or 5)
    if not 0 <= drain <= 30:
        raise ValueError('SPARKIE_DISPATCHER_DRAIN_SECONDS must be between 0 and 30')
    initiative = (env.get('SPARKIE_DISPATCHER_INITIATIVE') or '').strip().lower() or (
        'full' if (env.get('SPARKIE_DISPATCHER_PROACTIVE') or '0') == '1' else 'limited')
    fast = configured_fast_model(env) if mode == 'work' else None
    dispatcher = Dispatcher(configured_dispatcher_backend(env), ItemList(directory, emit), MeetingTranscript(), emit,
                            mode=mode, tasks=tasks, initiative=initiative, fast=fast,
                            briefing=read_briefing(env.get('SPARKIE_DISPATCHER_CONTEXT')))
    dispatcher.drain_seconds = drain
    return dispatcher


def read_briefing(path):
    """The optional pre-meeting background file, or None."""
    if not path:
        return None
    text = Path(path).read_text()
    if len(text) > MAX_BRIEFING:
        raise ValueError(f'SPARKIE_DISPATCHER_CONTEXT is longer than {MAX_BRIEFING} characters')
    return text.strip() or None
