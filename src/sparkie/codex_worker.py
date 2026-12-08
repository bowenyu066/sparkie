"""Background task worker on the local Codex login, through `codex app-server`.

Each task gets its own app-server process and one thread, so several tasks run in parallel. The
conversation follows the Claude worker's protocol (claude_worker.py): interim reports in
sparkie-interim blocks, time checks when the room has heard nothing, revisions of a running task,
one push to keep going after a provisional answer. A time check sent while a turn runs is steered into
that turn (turn/steer). A revision interrupts the running turn instead, so that nothing the old brief
started (a command, a send) carries on, and only the latest revision starts the next turn on the same
thread, which still holds what was found so far. Codex echoes each message as a userMessage item
carrying our client id, which is how the worker knows a revision was read.

Access:
  full      no sandbox, never asks for approval. Without the owner's accounts it starts clean: no
            MCP servers, apps, plugins, hooks or computer/browser tools from the owner's Codex config.
            With them (accounts=True) it keeps all of those, including computer use and the browser.
  research  a sandbox that writes only in the task's own folder and has no network for commands;
            web search still works. Always clean.
"""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
from uuid import uuid4

from .claude_worker import (INTERIM_BLOCK, KEEP_GOING, MAX_CONTINUATIONS, MAX_INTERIM_CHARS, MAX_RESULT_BYTES,
                            MAX_TIME_CHECKS, NO_NEWS, NO_NEWS_SINCE, REVISED, STATUS_LINE, TIME_CHECK,
                            WORKER_INSTRUCTIONS, FIRST_REPORT_SECONDS, NEXT_REPORT_SECONDS, REPORT_GRACE_SECONDS)
from .providers import ProviderError

STREAM_LIMIT = 16 * 2**20
# Owner's choice (2026-12-08): GPT 6.2 Sol at medium reasoning. CODEX_MODEL / CODEX_REASONING_EFFORT
# override; the dispatcher can still pick another model per task from CODEX_MODELS.
DEFAULT_CODEX_MODEL = 'gpt-6.2-sol'
DEFAULT_CODEX_EFFORT = 'medium'
CODEX_MODELS = (
    ('gpt-6.2-sol', 'fast and capable: lookups, ordinary research, drafts (the default)'),
    ('gpt-6.2-astra', 'the most capable: hard multi-step work where quality matters most'),
    ('gpt-6.1-terra', 'work that is mostly looking at or operating the screen or apps'),
)
STARTUP_SECONDS = 60.0

RESEARCH_NOTE = (
    'This task runs with research access: you can read files, search the web, and create or edit files only '
    'inside the output_directory given in the request. Commands run in a sandbox without network and cannot '
    'write anywhere else; there are no integrations. Put drafts or documents in output_directory; otherwise '
    'return your findings as text.')
COMPUTER_NOTE = (
    "You run on the owner's own computer, and this task has the owner's accounts: besides the shell you can "
    "use their browser and computer-use tools to see what is on the screen, read the pages they have open "
    "and operate apps. When the request is about something on this computer or in their browser, look at it "
    "directly with those tools rather than asking. For a quick look (which app or page is in front, a "
    "page's address or title, window names) macOS commands such as osascript answer in seconds; use the "
    "computer-use and browser tools when you need to see the content or operate the interface. Do not "
    "change, send, buy or delete anything the request did not ask for.")
CLEAN_NOTE = (
    "You run on the owner's own computer with full shell access, but this task does not have the owner's "
    "accounts, browser or computer-use tools. If the request needs them, say so plainly as your blocker.")

# Codex features a meeting worker never uses: helper agents (while one runs the worker cannot read a
# time check or write a report), goals, the owner's memories, which a meeting task must not change, and
# persistent terminals, which are built to outlive the turn that opened them, so that every command is a
# plain child of the app-server that _kill_commands can find.
ALWAYS_OFF = {'features.multi_agent': False, 'features.goals': False, 'features.memories': False,
              'features.unified_exec': False}
CLEAN_OFF = {'features.apps': False, 'features.plugins': False, 'features.hooks': False,
             'features.computer_use': False, 'features.browser_use': False, 'features.in_app_browser': False}
ITEM_LABELS = {'commandExecution': 'running commands', 'fileChange': 'editing files',
               'mcpToolCall': 'using an external tool', 'dynamicToolCall': 'using a tool',
               'webSearch': 'searching the web', 'imageView': 'looking at an image',
               'collabAgentToolCall': 'running a helper agent'}
LOGIN_ERROR = re.compile(r'\b(log ?in|sign ?in|authenticat\w*|unauthori[sz]ed|401)\b|(access|refresh) token|token (has )?expired', re.I)


# Codex's own helper programs (codex-code-mode-host and the like), which it starts when a turn first needs
# them. Codex itself is not among them: a nested `codex exec` a command started is the brief's work.
CODEX_PROGRAM = re.compile(r'^codex-(?:code-mode-host|[\w-]*-(?:host|helper|sandbox|proxy))$')


def _process_table():
    """pid -> (parent pid, process group, executable path) for every process, or None if ps fails twice:
    not knowing what runs is not the same as nothing running."""
    for _ in range(2):
        try:
            result = subprocess.run(['ps', '-A', '-o', 'pid=,ppid=,pgid=,comm='], capture_output=True,
                                    text=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0 and result.stdout.strip():
            out = result.stdout
            break
    else:
        return None
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) >= 3 and all(part.isdigit() for part in parts[:3]):
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3] if len(parts) > 3 else '')
    return table


def _below(pid, table):
    children = {}
    for child, (parent, _, _) in table.items():
        children.setdefault(parent, []).append(child)
    found, stack = [], [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            found.append(child)
            stack.append(child)
    return found


def _kill_groups(groups):
    # Whole process groups only, never single pids: a group's id stays taken while any member lives, so
    # this cannot hit a stranger the way a pid that was reused since the table was read could.
    for group in set(groups) - {0, 1, os.getpgrp()}:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, signal.SIGKILL)


def _children(pid):
    """What runs directly under the app-server now (connectors and helpers started with the thread), or
    None if that cannot be read."""
    table = _process_table()
    return None if table is None else {child for child, (parent, _, _) in table.items() if parent == pid}


def _kill_commands(pid, spare=frozenset()):
    """Stop the work the app-server `pid` started since `spare` was taken, with everything under it.

    Codex runs each command as a child of the app-server that leads a process group of its own (zsh
    may exec the command itself, so the child need not look like a shell). Neither interrupting a turn
    nor killing the app-server's group reaches it, so a revised task's old command would otherwise run
    to its end. Codex's own programs, connectors that were there before the work, and anything in the
    app-server's own group are left alone. (A connector that restarted in the middle of the task as a
    group of its own would look like work and be stopped; none has been seen to do that.)"""
    table = _process_table()
    if spare is None or table is None:
        return  # without knowing what was there before, or what runs now, a connector could be hit
    own = table.get(pid, (0, pid, ''))[1]
    leaders = [child for child, (parent, group, program) in table.items()
               if parent == pid and child not in spare and group == child and group != own
               and not CODEX_PROGRAM.match(os.path.basename(program))]
    _kill_groups({table[p][1] for leader in leaders for p in [leader] + _below(leader, table)} - {own})


def _kill_group(process):
    """End of a task: every process group under the app-server, then its own group. The app-server is
    frozen first so it cannot start anything new while they are found. A process that a command left
    in the background on purpose has already been handed to launchd and stays."""
    pid = process.pid
    if process.returncode is None:
        # Its own group (it leads one: it was started in a new session) holds its helpers too.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGSTOP)
        # Freeze every group under it, again until no new one appears (a command may have started one
        # between two reads), and only then kill them all.
        stopped = set()
        for _ in range(5):
            table = _process_table()
            if table is None:
                break
            new = {table[p][1] for p in _below(pid, table)} - {pid, 0, 1, os.getpgrp()} - stopped
            if not new:
                break
            for group in new:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(group, signal.SIGSTOP)
            stopped |= new
        _kill_groups(stopped)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class RpcError(Exception):
    pass


class AppServer:
    """JSON-RPC over the app-server's stdio: requests wait for their reply; notifications queue up;
    requests from the server (approvals, questions) are answered at once, since nobody is there to ask."""

    def __init__(self, process):
        self.process = process
        self.next_id = 0
        self.pending = {}
        self.notifications = asyncio.Queue()
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            while True:
                line = await self.process.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                if 'method' in message and 'id' in message:
                    await self._answer(message)
                elif 'id' in message:
                    future = self.pending.pop(message['id'], None)
                    if future is not None and not future.done():
                        if 'error' in message:
                            future.set_exception(RpcError(str((message.get('error') or {}).get('message'))[:300]))
                        else:
                            future.set_result(message.get('result') or {})
                elif 'method' in message:
                    self.notifications.put_nowait(message)
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RpcError('codex_exited'))
            self.pending.clear()
            self.notifications.put_nowait(None)  # end of stream

    async def _answer(self, message):
        method = message['method']
        if method in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
            reply = {'result': {'decision': 'decline'}}
        elif method in ('applyPatchApproval', 'execCommandApproval'):
            reply = {'result': {'decision': 'denied'}}
        elif method == 'item/tool/requestUserInput':
            reply = {'result': {'answers': {}}}
        elif method == 'mcpServer/elicitation/request':
            reply = {'result': {'action': 'decline'}}
        elif method == 'item/tool/call':
            reply = {'result': {'contentItems': [], 'success': False}}
        else:
            reply = {'error': {'code': -32601, 'message': 'not available in a Sparkie worker'}}
        with contextlib.suppress(Exception):
            await self._write({'id': message['id'], **reply})

    async def _write(self, message):
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + '\n').encode())
        await self.process.stdin.drain()

    async def request(self, method, params):
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        try:
            await self._write({'id': self.next_id, 'method': method, 'params': params})
        except (OSError, RuntimeError, AttributeError) as exc:
            self.pending.pop(self.next_id, None)
            raise RpcError('codex_exited') from exc
        return await future

    async def notify(self, method, params=None):
        await self._write({'method': method, **({'params': params} if params is not None else {})})

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)


class CodexTaskWorker:
    backend = 'codex'
    supports_updates = True
    supports_access = True
    supports_accounts = True
    supports_model = True
    model_guide = CODEX_MODELS

    def __init__(self, model=None, effort=None, timeout=None, workspace=None, executable=None,
                 spawn=asyncio.create_subprocess_exec, kill=_kill_group, max_parallel=None,
                 list_children=_children, kill_commands=_kill_commands,
                 first_report=FIRST_REPORT_SECONDS, next_report=NEXT_REPORT_SECONDS,
                 report_grace=REPORT_GRACE_SECONDS, startup=STARTUP_SECONDS):
        self.model = model or DEFAULT_CODEX_MODEL
        self.effort = effort or DEFAULT_CODEX_EFFORT
        self.timeout, self.startup = timeout, startup
        self.first_report, self.next_report, self.report_grace = first_report, next_report, report_grace
        self.max_parallel = max_parallel
        self.workspace = Path(workspace or Path.cwd()).resolve()
        self.executable = executable
        self.spawn, self.kill = spawn, kill
        self.list_children, self.kill_commands = list_children, kill_commands

    @staticmethod
    def instructions(access, accounts):
        if access == 'research':
            return WORKER_INSTRUCTIONS + '\n' + RESEARCH_NOTE
        return WORKER_INSTRUCTIONS + '\n' + (COMPUTER_NOTE if accounts else CLEAN_NOTE)

    @staticmethod
    def sandbox(access, output_directory):
        if access == 'full':
            return 'danger-full-access', {'type': 'dangerFullAccess'}
        return 'workspace-write', {'type': 'workspaceWrite', 'writableRoots': [str(output_directory)],
                                   'networkAccess': False, 'excludeSlashTmp': True, 'excludeTmpdirEnvVar': True}

    async def overrides(self, server, access, accounts, cwd):
        config = {'model_reasoning_effort': self.effort, 'web_search': 'live', 'notify': [], **ALWAYS_OFF}
        if access == 'full' and accounts:
            return config
        config.update(CLEAN_OFF)
        # Every MCP server in the owner's config is switched off by name: an empty table would not
        # replace them, only merge.
        # Read as seen from the thread's own folder, so project layers there are switched off too.
        read = await asyncio.wait_for(server.request('config/read', {'includeLayers': False, 'cwd': cwd}),
                                      self.startup)
        for name in ((read.get('config') or {}).get('mcp_servers') or {}):
            config[f'mcp_servers.{name}.enabled'] = False
        return config

    async def run(self, request, transcript):
        return await self.run_with_progress(request, transcript, lambda **fields: None)

    async def run_with_progress(self, request, transcript, progress, *, updates=None, initial_revision=0,
                                access='full', model=None, accounts=False):
        executable = self.executable or shutil.which('codex')
        if not executable:
            raise ProviderError('codex_unavailable')
        if access not in ('full', 'research'):
            raise ProviderError('invalid_access')
        output_directory = self.workspace / 'output' / 'tasks' / uuid4().hex[:12]
        model = model or self.model
        with tempfile.TemporaryDirectory(prefix='sparkie-task-') as directory:
            env = dict(os.environ)
            # Bill through the CLI login, never through an API key exported for the voice.
            env.pop('OPENAI_API_KEY', None)
            env.pop('TINKER_API_KEY', None)
            try:
                process = await self.spawn(executable, 'app-server', stdin=asyncio.subprocess.PIPE,
                                           stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                           cwd=str(self.workspace), env=env, start_new_session=True,
                                           limit=STREAM_LIMIT)
            except OSError:
                raise ProviderError('codex_unavailable') from None
            server = AppServer(process)
            finished = False
            try:
                output_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                progress(progress='Starting the Codex worker', backend=self.backend, model=model,
                         agent_pid=process.pid, output_directory=str(output_directory))
                result = await asyncio.wait_for(
                    self._converse(server, Path(directory), output_directory, request, transcript, progress,
                                   updates, initial_revision, access, model, accounts), self.timeout)
                finished = True
                return result
            except TimeoutError:
                raise ProviderError('codex_timeout') from None
            except RpcError as exc:
                raise ProviderError(_failure_code({'message': str(exc)} if str(exc) != 'codex_exited' else 'codex_exited')) from None
            finally:
                if not finished:
                    # Failed or stopped: refuse revisions now, before the cleanup below yields, so none is
                    # accepted for a worker that is going away and then reported failed with the old error.
                    progress(updates_closed=True)
                # Kill first, before any await a cancellation could interrupt: the whole group, since a
                # command it started may still run.
                self.kill(process)
                with contextlib.suppress(Exception):
                    process.stdin.close()
                await server.close()
                with contextlib.suppress(Exception):
                    await process.wait()

    async def _converse(self, server, directory, output_directory, request, transcript, progress, updates,
                        revision, access, model, accounts):
        await asyncio.wait_for(server.request('initialize', {'clientInfo': {'name': 'sparkie', 'version': '1'}}),
                               self.startup)
        await server.notify('initialized')
        mode, policy = self.sandbox(access, output_directory)
        cwd = str(output_directory if access == 'research' else self.workspace)
        started_thread = await asyncio.wait_for(server.request('thread/start', {
            'model': model, 'cwd': cwd, 'approvalPolicy': 'never', 'sandbox': mode, 'ephemeral': True,
            'developerInstructions': self.instructions(access, accounts),
            'config': await self.overrides(server, access, accounts, cwd)}), self.startup)
        thread = (started_thread.get('thread') or {}).get('id')
        if not thread:
            raise ProviderError('codex_failed')
        # What already runs (the owner's connectors) is not the brief's work and survives a revision.
        server_pid = server.process.pid
        children = await asyncio.to_thread(self.list_children, server_pid)
        before_work = None if children is None else frozenset(children)

        clock = asyncio.get_running_loop().time
        reader = listener = None
        started = last_report = clock()
        interims = checks = continuations = 0
        due = started + self.first_report if self.first_report else None
        grace = None
        last_interim = None
        doing = ''
        turn = None  # id of the running turn
        # client message id -> (text, revision, revised, turn id, whether it started that turn)
        unacked = {}
        held = None  # a revision that could not be steered in; it starts the next turn
        final = None  # the running turn's answer (agent messages not marked as commentary)
        usage = {}
        last_error = None

        async def call(method, params):
            # A reply that never comes must not stall the meeting's reports: fail the task instead.
            return await asyncio.wait_for(server.request(method, params), self.startup)

        async def post(text, revision, revised):
            nonlocal turn, held, final
            message_id = str(uuid4())
            body = {'threadId': thread, 'input': [{'type': 'text', 'text': text}], 'clientUserMessageId': message_id}
            if revised and turn is not None:
                # Stop the old brief's turn; the revision starts the next turn once this one reports that
                # it ended. A refusal means it is ending anyway.
                held = (text, revision)
                with contextlib.suppress(RpcError):
                    await call('turn/interrupt', {'threadId': thread, 'turnId': turn})
            if revised:
                # Codex leaves a turn's commands running after it ends or is interrupted: stop the old
                # brief's work here before the revision starts.
                await asyncio.to_thread(self.kill_commands, server_pid, before_work)
                if held == (text, revision):
                    return None
                if (updates is not None and not updates.empty()) or (listener is not None and listener.done()):
                    # A newer revision came in during the cleanup: it, not this one, starts the next turn.
                    return None
            if turn is not None:
                try:
                    await call('turn/steer', {**body, 'expectedTurnId': turn})
                except RpcError:
                    # The turn ended before the message got in: a time check is moot, since the turn's
                    # own result is on its way.
                    return None
                unacked[message_id] = (text, revision, revised, turn, False)
            else:
                started_turn = await call('turn/start', {**body, 'sandboxPolicy': policy, 'model': model,
                                                         'effort': self.effort, 'cwd': cwd})
                turn = (started_turn.get('turn') or {}).get('id')
                final = None
                unacked[message_id] = (text, revision, revised, turn, True)
            return message_id

        def restart_reports():
            nonlocal started, last_report, last_interim, interims, checks, continuations, due, grace, doing
            started = last_report = clock()
            last_interim = None
            interims = checks = continuations = 0
            due = started + self.first_report if self.first_report else None
            grace, doing = None, ''

        async def send(request, transcript, revision, revised):
            path = directory / f'transcript-{revision}.json'
            path.write_text(json.dumps(transcript, ensure_ascii=False))
            payload = json.dumps({'request': request, 'complete_transcript_file': str(path),
                                  'output_directory': str(output_directory)}, ensure_ascii=False)
            await post(REVISED + payload if revised else payload, revision, revised)

        def latest(update):
            # Only the newest revision is worth sending: anything queued behind it replaces it.
            while updates is not None and not updates.empty():
                update = updates.get_nowait()
            return update

        async def keep_going():
            nonlocal last_report, grace, due
            await post(KEEP_GOING, revision, False)
            last_report = clock()
            grace = None
            if self.next_report and checks < MAX_TIME_CHECKS:
                due = clock() + self.next_report

        # A revision that arrived while the thread was starting replaces the brief before anything runs.
        first_revised = updates is not None and not updates.empty()
        if first_revised:
            request, transcript, revision = latest(updates.get_nowait())
        await send(request, transcript, revision, first_revised)
        reader = asyncio.create_task(server.notifications.get())
        listener = asyncio.create_task(updates.get()) if updates is not None else None
        try:
            while True:
                waiting = [reader] + ([listener] if listener is not None else [])
                wake = min((t for t in (due, grace) if t is not None), default=None)
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED,
                                   timeout=None if wake is None else max(0.0, wake - clock()))
                if listener is not None and listener.done():
                    request, transcript, revision = latest(listener.result())
                    listener = asyncio.create_task(updates.get())
                    await send(request, transcript, revision, True)
                    progress(progress='Revision sent; the worker stops its current step to take it up',
                             update_delivery='sent')
                    restart_reports()
                    continue
                # Report deadlines are checked on every pass, not only when Codex is quiet: a stream of
                # output can keep the reader busy for as long as the room hears nothing.
                if grace is not None and clock() >= grace:
                    grace = None
                    progress(progress='The worker has not reported; told the room it is still working',
                             interim_revision=revision, interim=(NO_NEWS_SINCE if interims else NO_NEWS).format(
                                 seconds=round(clock() - started), doing=doing),
                             interim_news=False)
                if due is not None and clock() >= due:
                    if turn is None:
                        due = clock() + 1.0  # between turns: the next one is starting
                    else:
                        checks += 1
                        await post(TIME_CHECK.format(
                            seconds=round(clock() - last_report),
                            since='since your last interim report' if interims else 'since it started'),
                            revision, False)
                        progress(progress='Asked the worker for an interim report', time_checks=checks)
                        last_report = clock()
                        due = clock() + self.next_report if self.next_report and checks < MAX_TIME_CHECKS else None
                        grace = clock() + self.report_grace if self.report_grace else None
                if not reader.done():
                    continue
                message = reader.result()
                if message is None:
                    raise ProviderError(_failure_code(last_error) if last_error else 'codex_exited')
                reader = asyncio.create_task(server.notifications.get())
                method, params = message.get('method'), message.get('params') or {}
                if not isinstance(params, dict) or (params.get('threadId') not in (None, thread)):
                    continue
                item = params.get('item') if isinstance(params.get('item'), dict) else {}
                kind = item.get('type')
                if method == 'error':
                    last_error = params.get('error') if isinstance(params.get('error'), dict) else None
                elif method == 'thread/tokenUsage/updated':
                    total = ((params.get('tokenUsage') or {}).get('total') or {})
                    usage = {k: total[k] for k in ('inputTokens', 'cachedInputTokens', 'outputTokens') if k in total}
                elif method == 'item/completed' and kind == 'userMessage' and item.get('clientId') in unacked:
                    _, applied, revised, _, _ = unacked.pop(item['clientId'])
                    if revised:
                        progress(progress='Codex is working on the revised request', applied_revision=applied,
                                 update_delivery='delivered')
                elif method == 'item/completed' and kind == 'agentMessage':
                    text = str(item.get('text') or '')
                    if item.get('phase') != 'commentary':
                        final = text
                    superseded = any(entry[2] for entry in unacked.values()) or held is not None
                    for report in ([] if superseded else INTERIM_BLOCK.findall(text)):
                        report = ' '.join(report.split())[:MAX_INTERIM_CHARS]
                        if report:
                            interims += 1
                            last_report = last_interim = clock()
                            grace = None
                            if due is not None or checks < MAX_TIME_CHECKS:
                                due = clock() + self.next_report if self.next_report else None
                            progress(progress='Codex sent an interim report', interim=report, interim_revision=revision)
                elif method == 'item/started' and kind in ITEM_LABELS:
                    label = ITEM_LABELS[kind]
                    doing = ' (' + label + ')'
                    progress(progress='Codex is ' + label, last_action=kind, last_action_status='in_progress')
                elif method == 'turn/completed':
                    finished = params.get('turn') or {}
                    if finished.get('id') not in (None, turn):
                        continue
                    ended, turn, result = turn, None, final
                    status = finished.get('status')
                    error = finished.get('error') if isinstance(finished.get('error'), dict) else last_error
                    # Messages of the finished turn that it never read: only a revision steered into it
                    # is carried over, once, into the next turn. A turn a message started is never retried.
                    stranded = [(entry[0], entry[1]) for entry in unacked.values()
                                if entry[3] == ended and entry[2] and not entry[4]]
                    for key in [key for key, entry in unacked.items() if entry[3] == ended]:
                        del unacked[key]
                    # A revision taken off the queue while this pass awaited something else (a time check)
                    # counts too: the old turn's answer must never stand in for it.
                    pending = None
                    if listener is not None and listener.done():
                        pending = listener.result()
                        listener = asyncio.create_task(updates.get())
                    if pending is not None or (updates is not None and not updates.empty()):
                        request, transcript, revision = latest(pending)
                        held = None
                        await send(request, transcript, revision, True)
                        restart_reports()
                        continue
                    if held is not None or stranded:
                        text, applied = held or stranded[-1]
                        held = None
                        await post(text, applied, True)
                        continue
                    if status != 'completed':
                        raise ProviderError(_failure_code(error))
                    result = result or ''
                    statuses = STATUS_LINE.findall(result)
                    body = STATUS_LINE.sub('', INTERIM_BLOCK.sub('', result)).strip()
                    provisional = not body or (statuses and statuses[-1].lower() == 'provisional')
                    result = body or ' '.join(' '.join(r.split()) for r in INTERIM_BLOCK.findall(result)).strip()
                    if not result:
                        # The turn ended on commentary alone ("I will look into it"): not an answer.
                        if continuations < MAX_CONTINUATIONS:
                            continuations += 1
                            progress(progress='Codex keeps working', continuations=continuations)
                            await keep_going()
                            continue
                        raise ProviderError('codex_empty_result')
                    if provisional and continuations < MAX_CONTINUATIONS and len(result.encode()) <= MAX_RESULT_BYTES:
                        continuations += 1
                        if body and not (last_interim is not None and self.report_grace
                                         and clock() - last_interim < self.report_grace):
                            headline = ' '.join(body.split('\n\n', 1)[0].split())[:MAX_INTERIM_CHARS]
                            interims += 1
                            last_interim = clock()
                            progress(progress='Codex gave a provisional answer and keeps working', interim=headline,
                                     interim_revision=revision, continuations=continuations)
                        else:
                            progress(progress='Codex keeps working', continuations=continuations)
                        await keep_going()
                        continue
                    if len(result.encode()) > MAX_RESULT_BYTES:
                        raise ProviderError('codex_result_too_large')
                    # Synchronously, before any await: from here on TaskCenter refuses revisions.
                    progress(progress='Codex returned a result', updates_closed=True,
                             result_status='provisional' if provisional else 'confirmed', usage=usage)
                    return result
        except BaseException:
            # Before the cleanup below yields: no revision may be accepted for a worker that is ending.
            progress(updates_closed=True)
            raise
        finally:
            for task in (reader, listener):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(*(t for t in (reader, listener) if t is not None), return_exceptions=True)


def _failure_code(error):
    """A safe error code from Codex's error (a TurnError dict or an RPC message), never its own text."""
    if error == 'codex_exited':
        return error
    info, message = None, error
    if isinstance(error, dict):
        info, message = error.get('codexErrorInfo'), str(error.get('message') or '')
    if info == 'unauthorized':
        return 'codex_login_expired'
    if info in ('usageLimitExceeded', 'sessionBudgetExceeded'):
        return 'codex_usage_limit'
    if isinstance(info, dict):
        status = next((v.get('httpStatusCode') for v in info.values() if isinstance(v, dict)), None)
        if status == 401:
            return 'codex_login_expired'
    return 'codex_login_expired' if message and LOGIN_ERROR.search(str(message)) else 'codex_failed'
