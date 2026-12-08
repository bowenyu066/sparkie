"""Backends that turn a ScoutRequest into the scout model's reply text.

All reuse a local CLI login, as the task workers do, so no API key is needed:

- CodexAppServerBackend (the default, "codex") keeps one `codex app-server` process with one
  ephemeral thread, like the Claude backend keeps one session: the first call sends the whole
  transcript, later calls only the new lines. It runs the same model as the task workers
  (GPT 6.2 Sol at medium effort unless SPARKIE_SCOUT_MODEL / _EFFORT say otherwise).
- ClaudeCliBackend keeps one `claude -p` process open in stream-json mode. The first call
  sends the whole transcript; later calls send only the lines that session has not seen,
  which keeps each call short and lets the CLI reuse its prompt cache. The process is
  restarted with the full transcript after a failure or once the session grows large.
- CodexExecBackend ("codex-exec") runs one `codex exec` per call with the full transcript. It is
  slower (a cold start every time) but holds no state, so it is the simple fallback.

No backend gives the model tools. Failures raise ScoutError with a fixed code;
the scout keeps its read cursor and tries again on the next wake.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile

from .fast import configured_fast_model
from .codex_worker import ALWAYS_OFF, CLEAN_OFF, DEFAULT_CODEX_EFFORT, DEFAULT_CODEX_MODEL, AppServer, RpcError, \
    _failure_code
from .scout import Scout, ScoutError, MeetingTranscript
from .items import ItemList


DEFAULT_TIMEOUT = 90.0
# Model tools Codex would otherwise offer. The scout only reads and replies.
CODEX_DISABLED_FEATURES = ('shell_tool', 'unified_exec', 'apps', 'plugins', 'browser_use', 'browser_use_external',
                           'in_app_browser', 'in_app_local_automation', 'computer_use', 'image_generation',
                           'view_image', 'sleep_tool', 'skill_search', 'tool_suggest')
MAX_SESSION_CHARS = 400_000
STREAM_LIMIT = 8 * 2**20
STOP_SECONDS = 5.0
USAGE_LIMIT = re.compile(r'usage limit|rate limit|insufficient_quota|exceeded your (current )?quota|too many requests|\b429\b', re.I)
NO_TOOLS_NOTE = 'You have no tools for this job and must not run commands. Read each request and reply.'


def _login_env(*keys):
    """The child bills through its CLI login, never through an API key exported for something else."""
    env = dict(os.environ)
    env.pop('TINKER_API_KEY', None)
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
            raise ScoutError('backend_unavailable')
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
                raise ScoutError('backend_timeout') from None
            except ScoutError:
                await self._stop()
                raise
            except (OSError, ValueError, asyncio.IncompleteReadError):
                await self._stop()
                raise ScoutError('backend_exited') from None
            except asyncio.CancelledError:
                # A half-finished exchange leaves the session out of step; start clean next time.
                await self._stop()
                raise
            self.seen_to = max(self.seen_to, request.new_to)
            return reply

    async def _start(self, instructions):
        self.directory = tempfile.TemporaryDirectory(prefix='sparkie-scout-')
        try:
            self.process = await self.spawn(
                *self.command(instructions), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd=self.directory.name, start_new_session=True,
                limit=STREAM_LIMIT, env=_login_env('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN'))
        except OSError:
            self.directory.cleanup()
            self.directory = None
            raise ScoutError('backend_unavailable') from None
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
                raise ScoutError('backend_exited')
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict) or event.get('type') != 'result':
                continue
            self.last_usage = event.get('usage')
            result = event.get('result')
            if event.get('is_error') or event.get('subtype') != 'success' or not isinstance(result, str):
                raise ScoutError('backend_error')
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
    name = 'codex-exec'

    def __init__(self, *, model=None, effort=None, timeout=DEFAULT_TIMEOUT, executable=None,
                 spawn=asyncio.create_subprocess_exec, kill=_kill_group):
        self.model, self.effort, self.timeout = model, effort, timeout
        self.executable = executable
        self.spawn, self.kill = spawn, kill

    def command(self, directory, output):
        executable = self.executable or shutil.which('codex')
        if not executable:
            raise ScoutError('backend_unavailable')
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
        with tempfile.TemporaryDirectory(prefix='sparkie-scout-') as directory:
            output = Path(directory) / 'reply.txt'
            env = _login_env('OPENAI_API_KEY', 'CODEX_API_KEY', 'TINKER_API_KEY')
            try:
                process = await self.spawn(
                    *self.command(directory, str(output)), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, cwd=directory,
                    env=env, start_new_session=True)
            except OSError:
                raise ScoutError('backend_unavailable') from None
            try:
                await asyncio.wait_for(process.communicate(prompt.encode()), self.timeout)
            except (Exception, asyncio.CancelledError) as exc:
                if process.returncode is None:
                    self.kill(process)
                    with contextlib.suppress(Exception):
                        await process.wait()
                if isinstance(exc, TimeoutError):
                    raise ScoutError('backend_timeout') from None
                if isinstance(exc, (OSError, ValueError)):
                    raise ScoutError('backend_error') from None
                raise
            if process.returncode != 0:
                raise ScoutError('backend_error')
            try:
                return output.read_text()
            except (OSError, UnicodeDecodeError):
                raise ScoutError('backend_error') from None

    async def close(self):
        return None


class CodexAppServerBackend:
    name = 'codex'

    def __init__(self, *, model=None, effort=None, timeout=DEFAULT_TIMEOUT, executable=None,
                 spawn=asyncio.create_subprocess_exec, kill=_kill_group, max_session_chars=MAX_SESSION_CHARS):
        self.model = model or DEFAULT_CODEX_MODEL
        self.effort = effort or DEFAULT_CODEX_EFFORT
        self.timeout = timeout
        self.executable = executable
        self.spawn, self.kill = spawn, kill
        self.max_session_chars = max_session_chars
        self.instructions = None
        self.process = self.server = self.thread = self.directory = None
        self.seen_to = 0
        self.sent_chars = 0
        self.lock = asyncio.Lock()
        self.last_usage = None

    async def decide(self, request):
        async with self.lock:
            try:
                reply = await asyncio.wait_for(self._decide(request), self.timeout)
            except TimeoutError:
                await self._stop()
                raise ScoutError('backend_timeout') from None
            except ScoutError:
                await self._stop()
                raise
            except RpcError as exc:
                await self._stop()
                # The server refused a request (a login error, say) or went away mid-request.
                raise ScoutError('backend_exited' if str(exc) == 'codex_exited'
                                      else _backend_code({'message': str(exc)})) from None
            except (OSError, ValueError, AttributeError):
                await self._stop()
                raise ScoutError('backend_exited') from None
            except asyncio.CancelledError:
                # A half-finished turn leaves the thread out of step; start clean next time.
                await self._stop()
                raise
            self.seen_to = max(self.seen_to, request.new_to)
            return reply

    async def _decide(self, request):
        # A new mode means new instructions, which only a new thread can take.
        if (self.server is None or self.process.returncode is not None
                or self.sent_chars > self.max_session_chars or request.instructions != self.instructions):
            await self._stop()
            await self._start(request.instructions)
            prompt = request.full_prompt()
        else:
            prompt = request.delta_prompt(self.seen_to)
        return await self._exchange(prompt)

    def config(self):
        config = {'model_reasoning_effort': self.effort, 'web_search': 'disabled', 'notify': [],
                  **ALWAYS_OFF, **CLEAN_OFF}
        for feature in CODEX_DISABLED_FEATURES:
            config[f'features.{feature}'] = False
        return config

    async def _start(self, instructions):
        executable = self.executable or shutil.which('codex')
        if not executable:
            raise ScoutError('backend_unavailable')
        try:
            self.directory = tempfile.TemporaryDirectory(prefix='sparkie-scout-')
        except OSError:
            raise ScoutError('backend_unavailable') from None
        try:
            self.process = await self.spawn(
                executable, 'app-server', stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, cwd=self.directory.name, start_new_session=True,
                limit=STREAM_LIMIT, env=_login_env('OPENAI_API_KEY', 'CODEX_API_KEY', 'TINKER_API_KEY'))
        except OSError:
            self.directory.cleanup()
            self.directory = None
            raise ScoutError('backend_unavailable') from None
        self.server = AppServer(self.process)
        self.seen_to = 0
        self.sent_chars = 0
        await self.server.request('initialize', {'clientInfo': {'name': 'sparkie-scout', 'version': '1'}})
        await self.server.notify('initialized')
        config = self.config()
        # Every MCP server in the owner's config is switched off by name: an empty table would only merge.
        read = await self.server.request('config/read', {'includeLayers': False, 'cwd': self.directory.name})
        for name in ((read.get('config') or {}).get('mcp_servers') or {}):
            config[f'mcp_servers.{name}.enabled'] = False
        started = await self.server.request('thread/start', {
            'model': self.model, 'cwd': self.directory.name, 'approvalPolicy': 'never', 'sandbox': 'read-only',
            'ephemeral': True, 'developerInstructions': f'{instructions}\n\n{NO_TOOLS_NOTE}', 'config': config})
        self.thread = (started.get('thread') or {}).get('id')
        if not self.thread:
            raise ScoutError('backend_error')
        self.instructions = instructions

    async def _exchange(self, prompt):
        started = await self.server.request('turn/start', {
            'threadId': self.thread, 'input': [{'type': 'text', 'text': prompt}],
            'model': self.model, 'effort': self.effort})
        turn = (started.get('turn') or {}).get('id')
        self.sent_chars += len(prompt)
        final = None
        error = None
        while True:
            message = await self.server.notifications.get()
            if message is None:
                raise ScoutError(_backend_code(error) if error else 'backend_exited')
            method, params = message.get('method'), message.get('params') or {}
            if not isinstance(params, dict) or params.get('threadId') not in (None, self.thread):
                continue
            if params.get('turnId') not in (None, turn):
                continue
            item = params.get('item') if isinstance(params.get('item'), dict) else {}
            if method == 'error':
                error = params.get('error') if isinstance(params.get('error'), dict) else error
            elif method == 'thread/tokenUsage/updated':
                self.last_usage = (params.get('tokenUsage') or {}).get('total')
            elif method == 'item/completed' and item.get('type') == 'agentMessage':
                # Commentary ("reading the transcript") is never the decision, even if it looks like one.
                if item.get('phase') != 'commentary':
                    final = str(item.get('text') or '')
            elif method == 'turn/completed':
                finished = params.get('turn') or {}
                if finished.get('id') not in (None, turn):
                    continue
                if finished.get('status') != 'completed':
                    raise ScoutError(_backend_code(finished.get('error') if isinstance(
                        finished.get('error'), dict) else error))
                if not final:
                    raise ScoutError('backend_error')
                self.sent_chars += len(final)
                return final

    async def _stop(self):
        process, server = self.process, self.server
        self.process = self.server = self.thread = None
        if process is not None:
            # Kill the whole group first, before any await a cancellation could interrupt, and even when
            # the app-server itself has exited while something it started still holds its output pipe
            # (the group then still exists, so its id cannot belong to anyone else). Once the server is
            # gone and its output closed, the id may have been reused, so nothing is killed.
            if process.returncode is None or (server is not None and not server.reader.done()):
                self.kill(process)
            with contextlib.suppress(Exception):
                process.stdin.close()
        if server is not None:
            await server.close()
        if process is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), STOP_SECONDS)
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None

    async def close(self):
        async with self.lock:
            await self._stop()


def _backend_code(error):
    """backend_login_expired or backend_usage_limit when Codex says so, else backend_error."""
    code = _failure_code(error) if error else 'codex_failed'
    if code == 'codex_failed' and isinstance(error, dict) and USAGE_LIMIT.search(str(error.get('message') or '')):
        code = 'codex_usage_limit'
    return {'codex_login_expired': 'backend_login_expired',
            'codex_usage_limit': 'backend_usage_limit'}.get(code, 'backend_error')


BACKENDS = {'codex': CodexAppServerBackend, 'codex-exec': CodexExecBackend, 'claude': ClaudeCliBackend}


def _setting(env, suffix=''):
    """SPARKIE_SCOUT<suffix>, or else the older SPARKIE_DISPATCHER<suffix>: the scout was called the
    dispatcher until 8 December 2026, and existing .env files keep working."""
    name = 'SPARKIE_SCOUT' + suffix
    return env.get(name) if name in env else env.get('SPARKIE_DISPATCHER' + suffix)


def configured_scout_backend(env=None):
    """SPARKIE_SCOUT_BACKEND (codex, the default; codex-exec; or claude), _MODEL, _EFFORT and
    _TIMEOUT seconds."""
    env = os.environ if env is None else env
    kind = _setting(env, '_BACKEND') or 'codex'
    if kind not in BACKENDS:
        raise ValueError('SPARKIE_SCOUT_BACKEND must be codex, codex-exec or claude')
    timeout = float(_setting(env, '_TIMEOUT') or DEFAULT_TIMEOUT)
    if timeout <= 0:
        raise ValueError('SPARKIE_SCOUT_TIMEOUT must be positive')
    return BACKENDS[kind](model=_setting(env, '_MODEL') or None,
                          effort=_setting(env, '_EFFORT') or None, timeout=timeout)


def configured_scout(directory, emit, env=None, tasks=None):
    """SPARKIE_SCOUT=shadow or work builds a scout that keeps items.json in the session directory.

    Work mode also starts background workers through the given task center. Unset or "off"
    returns None, so the live session is unchanged. SPARKIE_SCOUT_DRAIN_SECONDS
    (default 5) bounds how long shutdown waits for the last lines to be read. SPARKIE_SCOUT_INITIATIVE
    is quiet, limited (default), full or junior; _PROACTIVE=1 is an older spelling of full. Each setting
    may also be spelled with the older SPARKIE_DISPATCHER prefix. Work mode runs the fast checks on
    SPARKIE_FAST_MODEL (see fast.py). SPARKIE_SCOUT_CONTEXT optionally names a file of background the
    scout reads before the meeting.
    """
    env = os.environ if env is None else env
    mode = _setting(env, '') or 'off'
    if mode == 'off':
        return None
    if mode not in ('shadow', 'work'):
        raise ValueError('SPARKIE_SCOUT must be off, shadow or work')
    drain = float(_setting(env, '_DRAIN_SECONDS') or 5)
    if not 0 <= drain <= 30:
        raise ValueError('SPARKIE_SCOUT_DRAIN_SECONDS must be between 0 and 30')
    initiative = (_setting(env, '_INITIATIVE') or '').strip().lower() or (
        'full' if (_setting(env, '_PROACTIVE') or '0') == '1' else 'limited')
    fast = configured_fast_model(env) if mode == 'work' else None
    scout = Scout(configured_scout_backend(env), ItemList(directory, emit), MeetingTranscript(), emit,
                  mode=mode, tasks=tasks, initiative=initiative, fast=fast,
                  briefing=read_briefing(_setting(env, '_CONTEXT')))
    scout.drain_seconds = drain
    return scout


MAX_BRIEFING = 20_000  # characters of pre-meeting background


def read_briefing(path):
    """The optional pre-meeting background file, or None."""
    if not path:
        return None
    text = Path(path).read_text()
    if len(text) > MAX_BRIEFING:
        raise ValueError(f'SPARKIE_SCOUT_CONTEXT is longer than {MAX_BRIEFING} characters')
    return text.strip() or None
