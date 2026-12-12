"""Browser meetings (Google Meet, Feishu/Lark web) behind the same bridge as the Zoom receiver.

WebAudioMeeting starts web_meeting.helper, a Chrome page that joins the meeting as a guest, and
talks to it with the packets ZoomMacAudioMeeting already understands. Everything above this class
(transcription per speaker, the voice, the board) is unchanged.
"""
import asyncio
import contextlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time

from .zoom_audio import ZoomMacAudioMeeting
from .zoom_config import private_write
from .zoom_join import ZoomJoinError

STAGES = ('starting', 'opening', 'prejoin', 'waiting_room', 'in_meeting', 'ended')
HINTS = {
    'starting': 'Starting the browser.',
    'opening': 'Opening the meeting page.',
    'prejoin': 'Asking to join the meeting.',
    'waiting_room': 'Ask someone in the meeting to admit Sparkie.',
    'in_meeting': 'In the meeting; waiting for audio.',
}
FAILURE_HINTS = {
    'phone_only': 'Tencent Meeting offers phone dial-in alongside its app. Sparkie found no browser audio option.',
    'web_unavailable': 'No browser join option was found for this invitation. Sparkie cannot use the desktop app or WeChat mini program.',
    'passcode_required': 'Provide the meeting passcode and try again.',
    'passcode_rejected': 'The meeting passcode was rejected.',
    'not_admitted': 'Nobody admitted Sparkie, or the request was declined. Send Sparkie again and admit it.',
    'meeting_not_found': 'The meeting link or code is not valid, or the meeting is over.',
    'sign_in_required': 'This meeting only lets signed-in accounts join. Sign Sparkie in once (sparkie <platform> --sign-in), or ask the host to allow guests.',
    'join_blocked': 'The meeting page refused this browser. Try a signed-in profile or check the meeting access settings.',
    'meeting_ended_before_audio': 'The meeting ended before Sparkie got in.',
    'browser_start_failed': 'The meeting browser did not start. Install Chrome or Edge, or run: uv run playwright install chromium and set SPARKIE_WEB_BROWSER=chromium.',
    'page_failed': 'The meeting page did not load.',
    'profile_in_use': 'Sparkie’s signed-in account is already in another meeting, or its sign-in window is still open. Only one meeting at a time can use the signed-in account: send Sparkie again when that one has ended.',
}
# The helper or its browser went away during the join and gave no reason (no WEB_FAIL line).
HELPER_STOPPED = 'The meeting browser stopped before Sparkie got into the meeting. Send Sparkie again.'
PROFILE_LOCK = 'sparkie-in-use'


class WebJoinProgress:
    """The helper's WEB_STATE / WEB_FAIL lines, with the interface of zoom_join.NativeJoinProgress."""

    def __init__(self, path, clock=time.monotonic):
        self.path, self.clock = path, clock
        self.offset = 0
        self.partial = b''
        self.stage = 'not_observed'
        self.changed_at = None
        self.failure = None
        self.ended = False

    def feed_line(self, line):
        if line.startswith(b'WEB_STATE '):
            stage = line[10:].decode(errors='replace')
            if stage not in STAGES:
                return False
            if stage != self.stage:
                self.changed_at = self.clock()
            self.stage = stage
            if stage == 'ended':
                self.ended = True
            return True
        if line.startswith(b'WEB_FAIL '):
            reason = line[9:].decode(errors='replace')
            self.failure = reason if reason in FAILURE_HINTS else 'join_blocked'
            return True
        return False

    def read(self):
        try:
            with self.path.open('rb') as stream:
                if self.path.stat().st_size < self.offset:
                    self.offset, self.partial = 0, b''
                stream.seek(self.offset)
                data = stream.read(65536)
                self.offset += len(data)
        except FileNotFoundError:
            return []
        snapshots = []
        for chunk in data.splitlines(keepends=True):
            self.partial += chunk
            if chunk.endswith(b'\n'):
                if len(self.partial) <= 512 and self.feed_line(self.partial.rstrip(b'\r\n')):
                    snapshots.append(self.snapshot())
                self.partial = b''
            elif len(self.partial) > 512:
                self.partial = b''
        return snapshots

    def snapshot(self):
        name = {'waiting_room': 'waiting_room', 'in_meeting': 'in_meeting', 'ended': 'ended'}.get(self.stage, 'connecting')
        fields = {'native_stage': 'WEB_' + self.stage.upper(), 'meeting_state_name': name,
                  'hint': HINTS.get(self.stage, 'Starting the browser helper.')}
        if self.changed_at is not None:
            fields['state_observed_ms'] = round((self.clock() - self.changed_at) * 1000)
        if self.failure:
            fields['hint'] = FAILURE_HINTS.get(self.failure, 'The meeting page refused the join.')
        return fields

    def timeout_reason(self):
        return {'waiting_room': 'waiting_room_timeout', 'in_meeting': 'audio_readiness_timeout',
                'prejoin': 'join_timeout', 'opening': 'connecting_timeout'}.get(self.stage, 'join_timeout')


CHROME_PLACES = ('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                 str(Path.home() / 'Applications/Google Chrome.app/Contents/MacOS/Google Chrome'),
                 '/usr/bin/google-chrome', '/opt/google/chrome/chrome')
# Each was opened and read on 2026-12-11. Feishu's login page answers "Invalid request" without
# app_id and redirect_uri.
SIGN_IN_PAGES = {
    'meet': 'https://accounts.google.com/',
    'tencent': 'https://meeting.tencent.com/',
    'feishu': 'https://accounts.feishu.cn/accounts/page/login?app_id=2&redirect_uri=https%3A%2F%2Fvc.feishu.cn%2F',
    'lark': 'https://accounts.larksuite.com/accounts/page/login?app_id=2&redirect_uri=https%3A%2F%2Fvc.larksuite.com%2F',
}


def chrome_binary():
    return next((place for place in CHROME_PLACES if Path(place).exists()), None)


def browser_channel(environ):
    channel = (environ.get('SPARKIE_WEB_BROWSER') or 'chrome').strip().lower()
    return 'msedge' if channel == 'edge' else channel


def browser_binary(environ):
    channel = browser_channel(environ)
    if channel == 'msedge':
        places = ('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
                  str(Path.home() / 'Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge'),
                  '/usr/bin/microsoft-edge', '/opt/microsoft/msedge/msedge')
        return next((path for path in places if Path(path).is_file()), None)
    if channel == 'chrome':
        return chrome_binary()
    return None


def browser_ready(environ=None):
    """Whether the browser the helper drives is installed: (ready, how to fix). Starts nothing."""
    import importlib.util
    environ = os.environ if environ is None else environ
    if importlib.util.find_spec('playwright') is None:
        return False, 'uv sync --frozen (web meetings need the playwright package)'
    if browser_channel(environ) == 'chromium':
        return True, ''
    if browser_binary(environ):
        return True, ''
    return False, ('Install the selected browser (Chrome or Edge), or run uv run playwright install chromium '
                   'and set SPARKIE_WEB_BROWSER=chromium')


def signed_in_profile(platform, environ=None):
    """The profile `sparkie <platform> --sign-in` filled, or None when nobody has signed Sparkie in."""
    profile = profile_dir(platform, environ)
    return profile if (profile / 'sparkie-signed-in').exists() else None


def sign_in(platform, environ=None, run=None):
    """Open an ordinary Chrome window on Sparkie's own profile so a person can sign in there.

    Sparkie never sees or types the password: the person signs in, quits that window, and later
    meetings reuse the profile. Returns a process exit code."""
    import subprocess
    environ = os.environ if environ is None else environ
    chrome = browser_binary(environ)
    if chrome is None:
        print('Select an installed browser with SPARKIE_WEB_BROWSER=chrome or msedge.')
        return 1
    profile = profile_dir(platform, environ)
    profile.mkdir(parents=True, exist_ok=True)
    profile.chmod(0o700)
    site = 'lark' if platform == 'feishu' and (environ.get('SPARKIE_FEISHU_SITE') or '').strip().lower() == 'lark' else platform
    if not claim_profile(profile, os.getpid()):
        print(f'This {platform} profile is in use: Sparkie is in a meeting with it, or another sign-in '
              'window is open. Try again when that has ended.')
        return 1
    print('A dedicated browser window opens. Sign in with the account Sparkie should join meetings as, '
          'then quit that dedicated browser instance to continue.', flush=True)
    try:
        result = (run or subprocess.run)([chrome, f'--user-data-dir={profile}',
                                 '--no-first-run', '--no-default-browser-check', SIGN_IN_PAGES[site]])
    finally:
        release_profile(profile)
    # The marker moves every later meeting of this platform onto this one profile, so it is written
    # only when the browser really ran on it (it leaves these behind) and quit normally.
    ran = (profile / 'Local State').is_file() or (profile / 'Default').is_dir()
    if getattr(result, 'returncode', None) != 0 or not ran:
        print(f'The browser did not open and quit normally, so nothing changed: Sparkie joins {platform} '
              'meetings as it did before.')
        return 1
    (profile / 'sparkie-signed-in').write_text('')
    print(f'Sparkie will now join {platform} meetings with this browser profile, one meeting at a time. '
          'It cannot check whether you signed in: if you did not, it still joins as a guest. '
          f'Delete {profile} to go back to a fresh guest profile for every meeting.')
    return 0


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:  # it exists, under another user
        return True
    return True


def process_started(pid):
    """When a process began, in seconds since the epoch; None when that cannot be found out."""
    try:
        text = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
                              timeout=5, env={**os.environ, 'LC_ALL': 'C'}).stdout.strip()
        return time.mktime(time.strptime(text, '%a %b %d %H:%M:%S %Y')) if text else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def still_owner(pid, written):
    """Whether a process id listed in a lock written at `written` is still that owner. The system
    hands a number out again once its process is gone (all of them, after a restart), so a process
    that began after the lock was written is somebody else and the lock is stale."""
    if pid <= 0 or not process_alive(pid):
        return False
    started = process_started(pid)
    return started is None or started <= written + 2


def browser_pid(profile):
    """The browser running on a profile, from the link Chrome keeps there ('host-pid'); else None."""
    try:
        pid = os.readlink(Path(profile) / 'SingletonLock').rsplit('-', 1)[-1]
    except OSError:
        return None
    return int(pid) if pid.isdigit() and int(pid) > 0 else None


def claim_profile(profile, *pids, renew=False):
    """Mark a shared profile as in use by these processes. False when live ones already hold it.

    A browser runs once per profile, so one meeting (or the sign-in window) at a time can use a
    signed-in profile. The lock file lists its owners' process ids and is stale once all of them
    are gone, so a session that died without leaving does not block the next one. renew: the
    caller holds the lock and only changes its owners."""
    lock = Path(profile) / PROFILE_LOCK
    while True:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with contextlib.suppress(OSError):  # a file system without flock still gets the check below
                fcntl.flock(fd, fcntl.LOCK_EX)  # only for this check and write; the content is the lock
            try:
                if os.fstat(fd).st_ino != lock.stat().st_ino:
                    continue  # released and removed while this waited: look at the new file
            except FileNotFoundError:
                continue
            owners = [int(pid) for pid in os.read(fd, 256).split() if pid.isdigit()]
            written = os.fstat(fd).st_mtime
            if not renew and any(still_owner(pid, written) for pid in owners):
                return False
            os.ftruncate(fd, 0)
            os.pwrite(fd, ' '.join(str(pid) for pid in pids).encode(), 0)
            return True
        finally:
            os.close(fd)


def release_profile(profile):
    (Path(profile) / PROFILE_LOCK).unlink(missing_ok=True)


def profile_dir(platform, environ=None):
    """Chrome's profile for a platform. It persists, so a sign-in done once (when a meeting needs
    one) is still there next time. One meeting per platform at a time shares it."""
    environ = os.environ if environ is None else environ
    base = Path(environ.get('SPARKIE_WEB_PROFILE_DIR') or '.runtime/web-profiles').expanduser().resolve()
    channel = browser_channel(environ)
    if channel not in ('chrome', 'chromium', 'msedge'):
        raise ValueError('Choose chrome, msedge or chromium for SPARKIE_WEB_BROWSER')
    if channel != 'chrome':
        if not environ.get('SPARKIE_WEB_PROFILE_DIR'):
            base = Path.home() / '.sparkie' / 'web-profiles'
        base = base / channel
    return base / platform


class WebAudioMeeting(ZoomMacAudioMeeting):
    # Nobody else can unmute a browser participant; Sparkie asks for its own microphone when it
    # next has something to say, so a mute by someone else has to end the reply it interrupts.
    mute_cuts_reply = True

    def __init__(self, runtime, link, *, display_name=None, profile=None, **kwargs):
        super().__init__(runtime, Path(sys.executable), **kwargs)
        self.link = link
        self.speaker_prefix = link.platform
        self.name = f'sparkie-{link.platform}-' + secrets.token_hex(4)
        self.display_name = (display_name or os.getenv('SPARKIE_DISPLAY_NAME') or '').strip()[:64] or 'Sparkie'
        self.profile = Path(profile) if profile else None
        self.join_progress = WebJoinProgress(self.runtime / 'sdk.log')
        self._shared_profile = None  # a signed-in or caller's profile while this session holds its lock
        self._guest_profile = None   # this session's own throwaway profile, removed when it leaves

    def helper_config(self):
        browser = browser_channel(os.environ)
        config = {'platform': self.link.platform, 'url': self.link.url, 'code': self.link.code,
                  'passcode': self.link.passcode, 'display_name': self.display_name,
                  'bridge_port': self.port, 'bridge_token': self._token, 'exit_with_parent': os.getpid(),
                  # The signed-in profile when there is one (one meeting at a time can use it),
                  # otherwise a fresh profile per session, joining as a guest.
                  'profile': str(self.profile or signed_in_profile(self.link.platform) or self.runtime / 'profile'),
                  'headless': os.getenv('SPARKIE_WEB_HEADLESS', '1') != '0',
                  'channel': '' if browser == 'chromium' else browser}
        if self.link.platform == 'test' and os.getenv('SPARKIE_WEB_DEBUG_PORT'):
            config['debug_port'] = int(os.environ['SPARKIE_WEB_DEBUG_PORT'])
        if os.getenv('SPARKIE_WEB_USER_AGENT'):
            config['user_agent'] = os.environ['SPARKIE_WEB_USER_AGENT']
        return config

    async def launch(self):
        from .zoom_macos import child_env
        self._token = secrets.token_hex(32)
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.runtime.mkdir(parents=True, exist_ok=True)
        config_path = self.runtime / 'config.json'
        config = self.helper_config()
        profile = Path(config['profile'])
        if self.profile is None and profile == self.runtime / 'profile':
            self._guest_profile = profile
        else:
            # Fail here, with the real reason: a second browser on the profile would only fail to start.
            profile.mkdir(parents=True, exist_ok=True)
            if not claim_profile(profile, os.getpid()):
                raise ZoomJoinError('profile_in_use', {'hint': FAILURE_HINTS['profile_in_use']})
            self._shared_profile = profile
        private_write(config_path, json.dumps(config))
        private_write(self.runtime / 'sdk.log', '')
        self.join_progress = WebJoinProgress(self.runtime / 'sdk.log')
        self._log = (self.runtime / 'sdk.log').open('ab')
        env = child_env()
        # The helper imports sparkie; provider keys stay out of its environment.
        env['PYTHONPATH'] = os.pathsep.join(filter(None, [str(Path(__file__).resolve().parents[1]),
                                                          os.environ.get('PYTHONPATH')]))
        env['PYTHONUNBUFFERED'] = '1'
        for key in ('PLAYWRIGHT_BROWSERS_PATH', 'VIRTUAL_ENV'):
            if os.environ.get(key):
                env[key] = os.environ[key]
        self._launched = time.time()
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'sparkie.web_meeting.helper', str(config_path), env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=self._log, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
        if self._shared_profile is not None:
            # The helper closes the browser after this session is gone (exit_with_parent), so the
            # profile stays taken for as long as either of them lives.
            claim_profile(self._shared_profile, os.getpid(), self.process.pid, renew=True)

    async def _join(self):
        try:
            await super()._join()
        except (asyncio.IncompleteReadError, ConnectionError):
            # Closing the bridge is the helper's last act, so during a join this is the helper
            # stopping, usually seen before its process is reaped. Give it a moment, then report
            # the reason it gave (WEB_FAIL) or that it gave none.
            if self.process is not None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.process.wait(), 3)
            self.check_join_progress()
            raise self.helper_stopped() from None

    async def leave(self):
        try:
            await super().leave()
        finally:
            # The helper has exited (or been killed) by now. A signed-in profile stays and only its
            # lock goes; the guest profile, a whole browser profile per meeting, goes entirely.
            shared, self._shared_profile = self._shared_profile, None
            guest, self._guest_profile = self._guest_profile, None
            if shared is not None or guest is not None:
                await self._browser_off(shared or guest)
            if shared is not None:
                release_profile(shared)
            if guest is not None:
                await asyncio.to_thread(shutil.rmtree, guest, True)

    async def _browser_off(self, profile):
        """The profile is free once its browser is gone, and a helper that had to be killed leaves
        the browser running a moment longer (or for good). Wait for it, then end a browser that this
        session started; one that was there before is somebody else's and is left alone."""
        pid = browser_pid(profile)
        for patience, sign in ((3, signal.SIGTERM), (5, signal.SIGKILL), (2, None)):
            deadline = time.monotonic() + patience
            while pid and process_alive(pid) and time.monotonic() < deadline:
                await asyncio.sleep(.1)
            if not pid or not process_alive(pid):
                return
            started = await asyncio.to_thread(process_started, pid)
            if sign is None or started is None or started < getattr(self, '_launched', float('inf')) - 2:
                break
            with contextlib.suppress(OSError):
                os.kill(pid, sign)
        self.on_event('zoom_cleanup_failed', browser_pid=pid, profile=str(profile))

    async def request_unmute(self):
        """Ask the helper to turn Sparkie's microphone back on; it answers M once it is on."""
        await self.send_packet(b'M')

    def connect_context(self):
        return {'platform': self.link.platform, 'meeting': self.link.code}

    def helper_stopped(self):
        # Not the snapshot's own hint: the last progress line ("Ask someone to admit Sparkie.") is
        # where the helper was, not why the join failed.
        return ZoomJoinError('receiver_exited_during_join', {
            **self.join_progress.snapshot(), 'hint': f"{HELPER_STOPPED} Its log is {self.runtime / 'sdk.log'}."})

    def check_join_progress(self):
        for fields in self.join_progress.read():
            self.on_event('zoom_join_progress', **fields, join_timeout_seconds=self.join_timeout)
        if self.join_progress.failure:
            raise ZoomJoinError(self.join_progress.failure, self.join_progress.snapshot())
        if self.process is not None and self.process.returncode is not None:
            raise self.helper_stopped()

    def meeting_end_observed(self):
        progress = self.join_progress
        for _ in range(4096):
            before = progress.offset
            progress.read()
            if progress.offset == before:
                break
        return progress.snapshot() if progress.ended else None

    def diagnostics(self):
        return {**super().diagnostics(), 'platform': self.link.platform,
                'echo_mode': 'remote_tracks_only', 'speaker_labels': 'page_speaking_marks'}
