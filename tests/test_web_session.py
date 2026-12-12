"""Browser meetings, session side: the helper's progress lines, its private config, and signing
Sparkie in. No browser is started."""
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sparkie import web_audio
from sparkie.web_audio import FAILURE_HINTS, HELPER_STOPPED, HINTS, PROFILE_LOCK, WebAudioMeeting, WebJoinProgress
from sparkie.web_meeting.helper import FAILURES
from sparkie.web_meeting.links import MeetingLink
from sparkie.zoom_join import ZoomJoinError


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Path(self.temp.name) / 'sdk.log'
        self.log.write_text('')
        self.now = [0.0]
        self.progress = WebJoinProgress(self.log, clock=lambda: self.now[0])

    def say(self, text):
        with self.log.open('a') as stream:
            stream.write(text)

    def test_stages_become_launcher_states(self):
        self.say('BRIDGE_LISTENING\nWEB_STATE starting\nWEB_STATE opening\n')
        self.assertEqual([s['native_stage'] for s in self.progress.read()], ['WEB_STARTING', 'WEB_OPENING'])
        self.assertEqual(self.progress.snapshot()['meeting_state_name'], 'connecting')
        self.say('WEB_STATE prejoin\nWEB_STATE waiting_room\n')
        self.now[0] = 2.0
        self.progress.read()
        snapshot = self.progress.snapshot()
        self.assertEqual(snapshot['meeting_state_name'], 'waiting_room')
        self.assertIn('admit', snapshot['hint'])
        self.assertEqual(self.progress.timeout_reason(), 'waiting_room_timeout')
        self.say('WEB_STATE in_meeting\n')
        self.progress.read()
        self.assertEqual(self.progress.timeout_reason(), 'audio_readiness_timeout')
        self.assertFalse(self.progress.ended)
        self.say('WEB_STATE ended\n')
        self.progress.read()
        self.assertTrue(self.progress.ended)

    def test_failures_carry_a_hint_and_unknown_text_is_ignored(self):
        self.say('WEB_STATE bogus\nPAGE something a page printed\nWEB_STATE prej')
        self.assertEqual(self.progress.read(), [])          # an unknown stage, and a line not finished yet
        self.say('oin\nWEB_FAIL not_admitted\n')
        self.progress.read()
        self.assertEqual(self.progress.stage, 'prejoin')
        self.assertEqual(self.progress.failure, 'not_admitted')
        self.assertEqual(self.progress.snapshot()['hint'], FAILURE_HINTS['not_admitted'])

    def test_every_helper_failure_has_a_hint(self):
        for reason in [*FAILURES.values(), 'browser_start_failed', 'page_failed']:
            self.assertIn(reason, FAILURE_HINTS)
        progress = WebJoinProgress(self.log)
        progress.feed_line(b'WEB_FAIL something_new')
        self.assertIn(progress.failure, FAILURE_HINTS)

    def test_config_is_private_and_holds_no_provider_keys(self):
        async def run():
            meeting = WebAudioMeeting(Path(self.temp.name) / 'run', MeetingLink('test', 'fake', 'http://127.0.0.1:9/'))
            started = []
            async def spawn(*args, **kwargs):
                started.append((args, kwargs))
                return None
            original = asyncio.create_subprocess_exec
            asyncio.create_subprocess_exec = spawn
            os.environ['OPENAI_API_KEY'] = 'sk-not-for-the-helper'
            try:
                await meeting.launch()
            finally:
                asyncio.create_subprocess_exec = original
                del os.environ['OPENAI_API_KEY']
                meeting._log.close()
            return meeting, started[0]
        meeting, (args, kwargs) = asyncio.run(run())
        config_path = meeting.runtime / 'config.json'
        self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        config = json.loads(config_path.read_text())
        self.assertEqual((config['platform'], config['display_name'], config['headless']), ('test', 'Sparkie', True))
        self.assertEqual(len(config['bridge_token']), 64)
        self.assertEqual(args[1:3], ('-m', 'sparkie.web_meeting.helper'))
        self.assertNotIn('OPENAI_API_KEY', kwargs['env'])
        self.assertEqual(meeting.speaker_prefix, 'test')


class SignInTests(unittest.TestCase):
    def test_sign_in_fills_sparkies_own_profile_and_later_meetings_use_it(self):
        from sparkie import web_audio
        with tempfile.TemporaryDirectory() as temp:
            environ = {'SPARKIE_WEB_PROFILE_DIR': temp}
            self.assertIsNone(web_audio.signed_in_profile('meet', environ))
            ran = []

            def launch(command):
                ran.append(command)
                profile = Path(next(arg.split('=', 1)[1] for arg in command if arg.startswith('--user-data-dir=')))
                (profile / 'Default').mkdir(exist_ok=True)
                return subprocess.CompletedProcess(command, 0)

            if web_audio.chrome_binary() is None:
                self.assertEqual(web_audio.sign_in('meet', environ, run=launch), 1)
                return
            self.assertEqual(web_audio.sign_in('meet', environ, run=launch), 0)
            command = ran[0]
            profile = Path(temp).resolve() / 'meet'
            self.assertIn(f'--user-data-dir={profile}', command)
            self.assertEqual(command[-1], 'https://accounts.google.com/')
            self.assertNotIn('--enable-automation', command)     # a person signs in, in an ordinary window
            self.assertEqual(profile.stat().st_mode & 0o777, 0o700)
            self.assertEqual(web_audio.signed_in_profile('meet', environ), profile)
            self.assertIsNone(web_audio.signed_in_profile('feishu', environ))
            # Feishu's login page is an error page without these two parameters.
            web_audio.sign_in('feishu', environ, run=launch)
            self.assertIn('app_id=2&redirect_uri=', ran[1][-1])
            web_audio.sign_in('feishu', {**environ, 'SPARKIE_FEISHU_SITE': 'lark'}, run=launch)
            self.assertTrue(ran[2][-1].startswith('https://accounts.larksuite.com/accounts/page/login?app_id=2'))

    def test_the_profile_is_marked_only_after_the_browser_ran_on_it_and_quit_normally(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(web_audio, 'browser_binary', return_value='browser'):
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                # It exited with an error, it never started on this profile, or nothing says how it ended.
                for index, run in enumerate((browser(code=1), browser(starts=False), lambda command: None)):
                    environ = {'SPARKIE_WEB_PROFILE_DIR': str(Path(temp) / str(index))}
                    self.assertEqual(web_audio.sign_in('meet', environ, run=run), 1)
                    self.assertIsNone(web_audio.signed_in_profile('meet', environ))
            self.assertEqual(said.getvalue().count('nothing changed'), 3)
            self.assertNotIn('will now join', said.getvalue())
            environ = {'SPARKIE_WEB_PROFILE_DIR': temp}
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                self.assertEqual(web_audio.sign_in('meet', environ, run=browser()), 0)
            self.assertIsNotNone(web_audio.signed_in_profile('meet', environ))
            self.assertIn('cannot check whether you signed in', said.getvalue())   # it never claims a sign-in
            # A later attempt that fails leaves the earlier sign-in alone.
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(web_audio.sign_in('meet', environ, run=browser(code=1)), 1)
            self.assertIsNotNone(web_audio.signed_in_profile('meet', environ))

    def test_sign_in_holds_the_profile_and_waits_for_a_meeting_that_uses_it(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(web_audio, 'browser_binary', return_value='browser'), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            environ = {'SPARKIE_WEB_PROFILE_DIR': temp}
            profile = web_audio.profile_dir('meet', environ)
            held = []
            def run(command):
                held.append((profile / PROFILE_LOCK).read_text())
                return browser()(command)
            self.assertEqual(web_audio.sign_in('meet', environ, run=run), 0)
            self.assertEqual(held, [str(os.getpid())])                  # taken while the window is open
            self.assertFalse((profile / PROFILE_LOCK).exists())         # and given back afterwards
            with someone_else() as other:
                self.assertTrue(web_audio.claim_profile(profile, other.pid))
                ran = []
                self.assertEqual(web_audio.sign_in('meet', environ, run=browser(ran)), 1)
                self.assertEqual(ran, [])                               # no second browser on a busy profile
                self.assertIn('in use', said.getvalue())
                self.assertEqual((profile / PROFILE_LOCK).read_text(), str(other.pid))


def browser(ran=None, code=0, starts=True):
    """Stands in for the browser `sign_in` runs: it leaves its state in the profile and quits."""
    def run(command):
        if ran is not None:
            ran.append(command)
        if starts:
            profile = Path(next(part for part in command if part.startswith('--user-data-dir=')).split('=', 1)[1])
            (profile / 'Local State').write_text('{}')
        return SimpleNamespace(returncode=code)
    return run


@contextlib.contextmanager
def someone_else():
    """Another live process, as another Sparkie session would be."""
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    try:
        yield process
    finally:
        process.kill()
        process.wait()


class ProfileLockTests(unittest.TestCase):
    def test_one_holder_at_a_time_and_a_dead_holder_does_not_block(self):
        with tempfile.TemporaryDirectory() as temp, someone_else() as other:
            profile = Path(temp)
            self.assertTrue(web_audio.claim_profile(profile, other.pid))
            self.assertEqual((profile / PROFILE_LOCK).stat().st_mode & 0o777, 0o600)
            self.assertFalse(web_audio.claim_profile(profile, os.getpid()))
            self.assertEqual((profile / PROFILE_LOCK).read_text(), str(other.pid))
            # The holder may change its owners (a session adds its helper); nobody else may.
            self.assertTrue(web_audio.claim_profile(profile, other.pid, os.getpid(), renew=True))
            other.kill()
            other.wait()
            self.assertFalse(web_audio.claim_profile(profile, 1))       # this process is still an owner
            (profile / PROFILE_LOCK).write_text(str(other.pid))
            self.assertTrue(web_audio.claim_profile(profile, os.getpid()))   # stale: its only owner is gone
            self.assertEqual((profile / PROFILE_LOCK).read_text(), str(os.getpid()))
            web_audio.release_profile(profile)
            self.assertFalse((profile / PROFILE_LOCK).exists())
            for junk in ('', 'not a pid', '0 -1', '9' * 40):
                (profile / PROFILE_LOCK).write_text(junk)
                self.assertTrue(web_audio.claim_profile(profile, os.getpid()), junk)


class FakeHelper:
    """The helper process without a browser: what it prints, and when it exits."""
    pid = 2 ** 30   # no such process

    def __init__(self, meeting, lines='', code=None, bridge=False, exit_after=None):
        self.meeting, self.lines, self.returncode, self.bridge, self.exit_after = meeting, lines, code, bridge, exit_after
        self.terminated = False
        self.server = None

    async def spawn(self, *args, **kwargs):
        config = json.loads((self.meeting.runtime / 'config.json').read_text())
        profile = Path(config['profile'])
        profile.mkdir(parents=True, exist_ok=True)
        (profile / 'Cookies').write_text('written by the helper')
        (self.meeting.runtime / 'sdk.log').write_text(self.lines)
        if self.bridge:
            self.server = await asyncio.start_server(self.serve, '127.0.0.1', config['bridge_port'])
        return self

    async def serve(self, reader, writer):
        """Accept the session, then go away as a helper that stops does: bridge first, process after."""
        await reader.readexactly(64)
        writer.write(b'H' + struct.pack('!I', len(WebAudioMeeting.handshake)) + WebAudioMeeting.handshake)
        await writer.drain()
        writer.close()

    async def wait(self):
        if self.returncode is None:
            if self.exit_after is None and not self.terminated:
                await asyncio.Event().wait()
            await asyncio.sleep(self.exit_after or 0)
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    kill = terminate


class MeetingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        # No signed-in profile unless a test makes one, whatever this computer has.
        environ = patch.dict(os.environ, {'SPARKIE_WEB_PROFILE_DIR': str(self.root / 'profiles')})
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop('SPARKIE_WEB_BROWSER', None)
        self.events = []

    def meeting(self, name='run', **kwargs):
        meeting = WebAudioMeeting(self.root / name, MeetingLink('test', 'fake', 'http://127.0.0.1:9/'),
                                  join_timeout=5, **kwargs)
        meeting.on_event = lambda kind, **fields: self.events.append((kind, fields))
        return meeting

    def helper(self, meeting, **kwargs):
        helper = FakeHelper(meeting, **kwargs)
        spawning = patch.object(asyncio, 'create_subprocess_exec', helper.spawn)
        spawning.start()
        self.addCleanup(spawning.stop)
        self.addCleanup(lambda: helper.server and helper.server.close())
        return helper

    def signed_in(self):
        profile = web_audio.profile_dir('test')
        profile.mkdir(parents=True)
        (profile / 'sparkie-signed-in').write_text('')
        (profile / 'Login Data').write_text('the account')
        return profile

    def failed(self):
        return next(fields for kind, fields in self.events if kind == 'zoom_join_failed')

    async def test_a_helper_that_exits_without_a_reason_is_reported_as_that(self):
        meeting = self.meeting()
        self.helper(meeting, lines='BRIDGE_LISTENING\nWEB_STATE opening\nWEB_STATE waiting_room\nWEB_EXIT page_closed\n', code=0)
        with self.assertRaises(ZoomJoinError) as caught:
            await meeting.join()
        self.assertEqual(caught.exception.reason, 'receiver_exited_during_join')
        failed = self.failed()
        self.assertEqual((failed['reason'], failed['native_stage']), ('receiver_exited_during_join', 'WEB_WAITING_ROOM'))
        self.assertTrue(failed['hint'].startswith(HELPER_STOPPED))
        self.assertIn(str(meeting.runtime / 'sdk.log'), failed['hint'])
        self.assertNotIn(HINTS['waiting_room'], failed['hint'])        # where it was is not why it failed

    async def test_the_bridge_closing_before_the_process_is_reaped_reads_the_same(self):
        meeting = self.meeting()
        self.helper(meeting, lines='BRIDGE_LISTENING\nWEB_STATE waiting_room\n', bridge=True, exit_after=.2)
        with self.assertRaises(ZoomJoinError) as caught:
            await meeting.join()
        self.assertEqual(caught.exception.reason, 'receiver_exited_during_join')
        self.assertTrue(self.failed()['hint'].startswith(HELPER_STOPPED))

    async def test_a_helper_that_said_why_keeps_its_own_reason(self):
        meeting = self.meeting()
        self.helper(meeting, lines='WEB_STATE waiting_room\nWEB_FAIL not_admitted\n', bridge=True, exit_after=.2)
        with self.assertRaises(ZoomJoinError) as caught:
            await meeting.join()
        self.assertEqual(caught.exception.reason, 'not_admitted')
        self.assertEqual(self.failed()['hint'], FAILURE_HINTS['not_admitted'])

    async def test_the_guest_profile_goes_when_the_meeting_is_left_and_after_a_failed_join(self):
        meeting = self.meeting()
        self.helper(meeting)
        await meeting.launch()
        guest = meeting.runtime / 'profile'
        self.assertEqual(json.loads((meeting.runtime / 'config.json').read_text())['profile'], str(guest))
        self.assertTrue((guest / 'Cookies').exists())
        self.assertFalse((guest / PROFILE_LOCK).exists())               # nobody shares it: no lock
        await meeting.leave()
        self.assertFalse(guest.exists())
        self.assertTrue((meeting.runtime / 'sdk.log').exists())         # the session's log stays
        await meeting.leave()                                           # leaving twice is harmless

        failing = self.meeting('failing')
        self.helper(failing, lines='WEB_STATE opening\n', code=1)
        with self.assertRaises(ZoomJoinError):
            await failing.join()
        self.assertFalse((failing.runtime / 'profile').exists())

    async def test_a_browser_left_behind_by_a_killed_helper_is_ended_before_the_profile_is_freed(self):
        meeting = self.meeting()
        self.helper(meeting)
        await meeting.launch()
        guest = meeting.runtime / 'profile'
        await asyncio.sleep(1.1)          # process start times are whole seconds
        browser = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(lambda: (browser.kill(), browser.wait()))
        (guest / 'SingletonLock').symlink_to(f'some-host.local-{browser.pid}')
        await meeting.leave()
        self.assertIsNotNone(browser.wait(timeout=5))                   # it was this session's: ended
        self.assertFalse(guest.exists())

    async def test_a_browser_that_was_on_the_profile_before_is_left_alone(self):
        account = self.signed_in()
        somebody = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(lambda: (somebody.kill(), somebody.wait()))
        (account / 'SingletonLock').symlink_to(f'some-host.local-{somebody.pid}')
        await asyncio.sleep(2.1)
        meeting = self.meeting()
        self.helper(meeting)
        await meeting.launch()
        await meeting.leave()
        self.assertIsNone(somebody.poll())                              # not started by this session
        self.assertTrue(any(kind == 'zoom_cleanup_failed' for kind, _ in self.events))

    def test_a_lock_whose_process_id_now_belongs_to_a_later_process_is_stale(self):
        with tempfile.TemporaryDirectory() as root:
            profile = Path(root)
            # The lock was written long ago by a process that is gone; its number is in use again.
            later = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
            self.addCleanup(lambda: (later.kill(), later.wait()))
            (profile / PROFILE_LOCK).write_text(str(later.pid))
            os.utime(profile / PROFILE_LOCK, (time.time() - 3600, time.time() - 3600))
            self.assertTrue(web_audio.claim_profile(profile, os.getpid()))
            # Written after its owner began, the same number holds the profile.
            (profile / PROFILE_LOCK).write_text(str(later.pid))
            self.assertFalse(web_audio.claim_profile(profile, os.getpid()))

    async def test_a_profile_that_is_not_the_sessions_own_is_never_removed(self):
        account = self.signed_in()
        meeting = self.meeting()
        self.helper(meeting)
        await meeting.launch()
        await meeting.leave()
        self.assertEqual((account / 'Login Data').read_text(), 'the account')
        self.assertTrue((account / 'sparkie-signed-in').exists())
        self.assertFalse((meeting.runtime / 'profile').exists())        # and no guest profile was made
        # A profile the caller chose is the caller's, wherever it is.
        for chosen in (self.root / 'mine', self.root / 'own' / 'profile'):
            own = self.meeting('own', profile=chosen)
            self.helper(own)
            await own.launch()
            await own.leave()
            self.assertTrue((chosen / 'Cookies').exists())
            self.assertFalse((chosen / PROFILE_LOCK).exists())          # only its lock is taken away

    async def test_a_guest_profile_path_that_leads_out_of_the_session_removes_nothing_there(self):
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / 'keep').write_text('not the session\'s')
        meeting = self.meeting()
        meeting.runtime.mkdir()
        (meeting.runtime / 'profile').symlink_to(elsewhere, target_is_directory=True)
        self.helper(meeting)
        await meeting.launch()
        await meeting.leave()
        self.assertEqual(sorted(path.name for path in elsewhere.iterdir()), ['Cookies', 'keep'])

    async def test_one_meeting_at_a_time_on_the_signed_in_profile(self):
        account = self.signed_in()
        first = self.meeting('first')
        helper = self.helper(first)
        await first.launch()
        self.assertEqual(json.loads((first.runtime / 'config.json').read_text())['profile'], str(account))
        self.assertEqual((account / PROFILE_LOCK).read_text(), f'{os.getpid()} {helper.pid}')

        second = self.meeting('second')
        spawned = []
        async def spawn(*args, **kwargs):
            spawned.append(args)
        with patch.object(asyncio, 'create_subprocess_exec', spawn), self.assertRaises(ZoomJoinError) as caught:
            await second.join()
        self.assertEqual(caught.exception.reason, 'profile_in_use')
        self.assertEqual(spawned, [])                                   # fails before any browser starts
        failed = self.failed()
        self.assertEqual((failed['reason'], failed['hint']), ('profile_in_use', FAILURE_HINTS['profile_in_use']))
        self.assertIn('one meeting at a time', failed['hint'])
        # The refused session's cleanup leaves the first one's lock and profile alone.
        self.assertEqual((account / PROFILE_LOCK).read_text(), f'{os.getpid()} {helper.pid}')
        self.assertEqual((account / 'Login Data').read_text(), 'the account')

        await first.leave()
        self.assertFalse((account / PROFILE_LOCK).exists())
        third = self.meeting('third')
        self.helper(third)
        await third.launch()                                            # free again
        await third.leave()

    async def test_a_session_that_died_without_leaving_does_not_block_the_profile(self):
        account = self.signed_in()
        meeting = self.meeting()
        self.helper(meeting)
        with someone_else() as other:
            (account / PROFILE_LOCK).write_text(f'{2 ** 30} {other.pid}')   # its helper is still closing the browser
            with self.assertRaises(ZoomJoinError) as caught:
                await meeting.launch()
            self.assertEqual(caught.exception.reason, 'profile_in_use')
        await meeting.launch()                                          # both gone: the lock is stale
        await meeting.leave()
        self.assertFalse((account / PROFILE_LOCK).exists())

    async def test_asking_for_the_microphone_is_an_empty_m_packet(self):
        meeting = self.meeting()
        sent = []
        async def drain(): pass
        meeting.writer = SimpleNamespace(write=sent.append, drain=drain)
        self.assertTrue(meeting.mute_cuts_reply)
        await meeting.request_unmute()
        self.assertEqual(sent, [b'M' + struct.pack('!I', 0)])
        meeting.writer = None


if __name__ == '__main__':
    unittest.main()
