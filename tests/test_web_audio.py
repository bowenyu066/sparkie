"""Browser meetings: the helper's bridge and (with Chrome installed) a whole
meeting on tests/web_meeting/fake_meeting.html. No account and no network beyond this computer."""
import asyncio
import base64
import contextlib
import functools
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import tempfile
import threading
import unittest
from unittest import mock

import numpy as np
import soxr

from sparkie.web_audio import FAILURE_HINTS, WebAudioMeeting
from sparkie.web_meeting import helper as helper_module
from sparkie.web_meeting.helper import CAPABILITIES, Helper
from sparkie.web_meeting.links import MeetingLink
from sparkie.web_meeting.platforms import Meet, Platform
from sparkie.zoom_errors import ZoomBridgeError
from sparkie.zoom_join import ZoomJoinError

PAGES = Path(__file__).parent / 'web_meeting'
CHROME = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
TOKEN = 'ab' * 32


class FakePage:
    def __init__(self):
        self.calls = []
        self.ahead = 400

    async def evaluate(self, script, *args):
        self.calls.append((script, args))
        return self.ahead if 'play' in script else None


class StagePage(FakePage):
    """A meeting page that keeps what it was given, and can refuse speech."""
    url = 'about:blank'

    def __init__(self):
        super().__init__()
        self.ahead = 260
        self.broken = 0   # how many more times play fails

    async def goto(self, url, **options):
        self.url = url

    async def evaluate(self, script, *args):
        if 'play' in script and self.broken:
            self.broken -= 1
            raise RuntimeError('Execution context was destroyed')
        return await super().evaluate(script, *args)

    def speech(self):
        return b''.join(base64.b64decode(args[0]) for script, args in self.calls if 'play' in script)

    def pictures(self):
        return ['frame' if 'frame' in script else 'idle' for script, _ in self.calls if 'frame' in script or 'idle' in script]


class Board:
    url = 'about:blank'

    async def set_viewport_size(self, size):
        pass

    async def goto(self, url, **options):
        self.url = url

    async def screenshot(self, **options):
        return b'jpeg'


class Browser:
    def __init__(self):
        self.board = Board()

    async def new_page(self):
        return self.board


class Stage(Platform):
    """A scripted meeting product: what its page shows, and controls that take their time."""

    def __init__(self, helper):
        self.helper = helper
        self.states = ['joined']   # one per look; the last one stays
        self.mic = None
        self.presses = []
        self.stuck = 0             # how many more presses of unmute miss
        self.present_seconds = self.stop_seconds = 0

    async def state(self, page):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {'state': state, 'people': [], 'mic': self.mic}

    async def prejoin(self, page, config):
        self.presses.append('join')

    async def unmute(self, page):
        self.presses.append('mic')
        if self.stuck:           # the press misses: the control is not there yet, or will not move
            self.stuck -= 1
            raise RuntimeError('Timeout 500ms exceeded')
        self.mic = not self.mic    # one control mutes and unmutes, as in many products
        return True

    async def present(self, page):
        self.presses.append('present')
        await asyncio.sleep(self.present_seconds)
        self.helper.on_page('V|sharing')
        return True

    async def stop_present(self, page):
        self.presses.append('stop')
        await asyncio.sleep(self.stop_seconds)
        # The page reports it a moment after the click, as a real one does.
        asyncio.get_running_loop().call_later(.05, self.helper.on_page, 'V|stopped')
        return True


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.helper = Helper({'platform': 'test', 'bridge_token': TOKEN, 'bridge_port': 0, 'display_name': 'Sparkie'})
        self.helper.page = FakePage()
        self.server = await asyncio.start_server(self.helper.serve, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.addAsyncCleanup(self.close)

    async def close(self):
        self.server.close()
        if self.helper.writer is not None:
            self.helper.writer.close()

    async def connect(self, token=TOKEN):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.port)
        writer.write(token.encode())
        await writer.drain()
        self.addCleanup(writer.close)
        return reader, writer

    async def packet(self, reader):
        header = await asyncio.wait_for(reader.readexactly(5), 2)
        return header[:1], await reader.readexactly(struct.unpack('!I', header[1:])[0])

    async def packets(self, reader, quiet):
        """Everything the helper sends until it has been quiet this long."""
        seen = []
        with contextlib.suppress(TimeoutError):
            while True:
                seen.append(await asyncio.wait_for(self.packet(reader), quiet))
        return seen

    @staticmethod
    def frame(kind, data=b''):
        return kind + struct.pack('!I', len(data)) + data

    def stage(self):
        helper = self.helper
        helper.page, helper.context, helper.platform = StagePage(), Browser(), Stage(helper)
        helper.joined = True
        return helper.page, helper.platform

    async def speak(self, reader, writer, ident, samples):
        """Speech as the session sends it: 100 ms packets, each once the last was acknowledged."""
        pcm = np.asarray(samples).astype('<i2').tobytes()
        for at in range(0, len(pcm), 6400):
            ident += 1
            writer.write(self.frame(b'P', struct.pack('!I', ident) + pcm[at:at + 6400]))
            await writer.drain()
            self.assertEqual(await self.packet(reader), (b'S', struct.pack('!I', ident)))
            self.assertEqual(await self.packet(reader), (b'D', struct.pack('!I', ident)))
        return ident

    def board_loops(self):
        return sum(getattr(task.get_coro(), '__qualname__', '') == 'Helper.show_board' for task in asyncio.all_tasks())

    async def test_wrong_token_gets_nothing(self):
        reader, _ = await self.connect('cd' * 32)
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b'')
        self.assertIsNone(self.helper.writer)

    async def test_short_packet_buffered_without_empty_playback(self):
        reader, _ = await self.connect()
        await self.packet(reader)
        ident = struct.pack('!I', 9)
        await self.helper.play(ident, bytes(2), 0)     # one sample: the resampler gives nothing back yet
        self.assertEqual(await self.packet(reader), (b'S', ident))
        self.assertEqual(await self.packet(reader), (b'D', ident))
        # The page is never handed an empty buffer, and the session hears of no error; the sample
        # reaches the page when the utterance turns out to be over.
        self.assertEqual(await self.packets(reader, .2), [])
        played = [base64.b64decode(text) for script, (text,) in self.helper.page.calls]
        self.assertEqual([len(pcm) for pcm in played], [4])   # 1 sample at 32 kHz is 2 at 48 kHz

    async def test_an_utterance_reaches_the_page_whole_and_the_next_starts_clean(self):
        reader, writer = await self.connect()
        await self.packet(reader)
        page, _ = self.stage()
        t = np.arange(5 * 3200 + 777) / 32000          # five full packets and an odd-sized last one
        voice = (np.sin(2 * np.pi * 220 * t) * 6000 + np.sin(2 * np.pi * 1900 * t) * 3000
                 + np.random.default_rng(1).normal(0, 300, len(t))).astype('<i2')
        ident = await self.speak(reader, writer, 0, voice)
        # The resampler looks ahead, so the last milliseconds are not out yet ...
        self.assertGreater(len(voice) * 1.5 - len(page.speech()) / 2, 48 * 2)
        await asyncio.sleep(.3)
        heard = np.frombuffer(page.speech(), dtype='<i2')
        # ... and they follow once no more speech comes. What the page got is the utterance
        # resampled in one piece: nothing lost or repeated, and no seam where two packets met
        # (the few units of difference are soxr's dither).
        whole = soxr.ResampleStream(32000, 48000, 1, dtype='int16', quality='HQ').resample_chunk(voice, last=True)
        self.assertEqual(len(heard), len(whole))
        self.assertLess(abs(len(heard) - len(voice) * 1.5), 1)
        self.assertLessEqual(int(np.abs(heard.astype(int) - whole).max()), 4)
        # The next utterance carries nothing of this one.
        page.calls.clear()
        await self.speak(reader, writer, ident, np.zeros(3300))
        await asyncio.sleep(.3)
        after = np.frombuffer(page.speech(), dtype='<i2')
        self.assertEqual(len(after), 4950)
        self.assertLessEqual(int(np.abs(after).max()), 2)

    async def test_a_page_that_cannot_play_is_reported_in_words_the_session_knows(self):
        reader, writer = await self.connect()
        await self.packet(reader)
        page, _ = self.stage()
        page.ahead = 100
        packet = np.full(3200, 1000)
        # One packet the page does not take is acknowledged and passed over ...
        page.broken = 1
        ident = await self.speak(reader, writer, 0, packet)
        ident = await self.speak(reader, writer, ident, packet)
        # ... but a page that keeps refusing is reported, with a reason from the session's own list.
        page.broken = 99
        for ident in (3, 4, 5):
            writer.write(self.frame(b'P', struct.pack('!I', ident) + packet.astype('<i2').tobytes()))
        await writer.drain()
        seen = await self.packets(reader, .3)
        self.assertEqual([kind for kind, _ in seen], [b'S', b'D', b'S', b'D', b'E'])
        error = ZoomBridgeError(seen[-1][1])
        self.assertEqual((error.reason, error.fields.get('playback_id')), ('sdk_send_failed', 5))

    async def test_one_board_loop_however_the_picture_commands_arrive(self):
        reader, writer = await self.connect()
        await self.packet(reader)
        page, _ = self.stage()
        with mock.patch.object(helper_module, 'BOARD_FRAME_SECONDS', .01):
            writer.write(self.frame(b'W', b'http://board/camera'))
            for _ in range(10):
                # What the session sends to end a share: stop it, then put the camera page back.
                writer.write(self.frame(b'V') + self.frame(b'W', b'http://board/camera'))
            await writer.drain()
            await asyncio.sleep(.3)
            self.assertEqual(self.board_loops(), 1)
            self.assertEqual(self.helper.board.url, 'http://board/camera')
            writer.write(self.frame(b'W', b'http://board/other') + self.frame(b'W'))   # on, and off at once
            await writer.drain()
            await asyncio.sleep(.3)
            self.assertEqual(self.board_loops(), 0)
            self.assertEqual(page.pictures()[-1], 'idle')
            shown = len(page.calls)
            await asyncio.sleep(.1)
            self.assertEqual(len(page.calls), shown)     # no frame after the picture was withdrawn
        states = [data for kind, data in await self.packets(reader, .1) if kind == b'W']
        self.assertEqual(states[-1], b'\x00')

    async def test_a_share_the_session_gave_up_on_never_comes_up(self):
        reader, writer = await self.connect()
        await self.packet(reader)
        page, product = self.stage()
        product.present_seconds = .3
        writer.write(self.frame(b'V', b'http://board/share'))
        await writer.drain()
        await asyncio.sleep(.1)
        writer.write(self.frame(b'V'))                   # the session stops waiting for it
        await writer.drain()
        await asyncio.sleep(.1)
        self.assertEqual(product.presses, ['present'])
        self.assertIsNone(self.helper.share_url)
        # The click had landed all the same: the page starts sharing after the session gave up.
        self.helper.on_page('V|sharing')
        seen = await self.packets(reader, .5)
        self.assertEqual([data for kind, data in seen if kind == b'V'], [b'\x00'])   # never "sharing", never "failed"
        self.assertEqual(product.presses, ['present', 'stop'])
        self.assertFalse(self.helper.sharing)

    async def test_a_share_asked_for_while_the_last_one_is_still_stopping_starts(self):
        reader, writer = await self.connect()
        await self.packet(reader)
        page, product = self.stage()
        writer.write(self.frame(b'V', b'http://board/one'))
        await writer.drain()
        self.assertEqual(await self.packet(reader), (b'V', b'\x01'))
        product.stop_seconds = .2
        writer.write(self.frame(b'V') + self.frame(b'V', b'http://board/two'))   # stop, and share again at once
        await writer.drain()
        seen = await self.packets(reader, .6)
        self.assertEqual([data for kind, data in seen if kind == b'V'], [b'\x00', b'\x01'])
        self.assertEqual(product.presses, ['present', 'stop', 'present'])
        self.assertTrue(self.helper.sharing)
        self.assertEqual(self.helper.share_url, 'http://board/two')
        self.assertEqual(self.helper.board.url, 'http://board/two')

    async def test_a_refusal_is_blocked_before_anyone_was_asked_and_not_admitted_after(self):
        for states, reason in ((['prejoin', 'blocked'], 'join_blocked'),
                               (['prejoin', 'waiting', 'blocked'], 'not_admitted')):
            helper = Helper({'platform': 'test', 'bridge_token': TOKEN, 'bridge_port': 0, 'display_name': 'Sparkie',
                             'url': 'http://meeting/'})
            helper.page, helper.platform = StagePage(), Stage(helper)
            helper.platform.states = list(states)
            with mock.patch.object(helper_module, 'JOIN_POLL_SECONDS', .01), mock.patch.object(helper_module, 'say') as said:
                self.assertFalse(await helper.enter())
            said.assert_any_call('WEB_FAIL ' + reason)
            self.assertEqual(helper.reason, reason)
            self.assertIn(reason, FAILURE_HINTS)

    async def test_a_mute_stays_until_the_session_asks_for_the_microphone(self):
        reader, writer = await self.connect()
        await self.packet(reader)
        page, product = self.stage()
        product.mic = True
        # Once the attribution can end a burst by the clock, what it returns is passed on.
        ended = [[(7, 1234, bytes(640))]]
        self.helper.attribution.expire = lambda now: ended.pop() if ended else []
        with mock.patch.object(helper_module, 'POLL_SECONDS', .01), mock.patch.object(helper_module, 'say'):
            attending = asyncio.create_task(self.helper.attend())
            self.addCleanup(attending.cancel)
            seen = await self.packets(reader, .2)
            self.assertIn((b'M', b''), seen)
            self.assertIn((b'U', struct.pack('!IQ', 7, 1234) + bytes(640)), seen)
            product.mic = False                          # someone mutes Sparkie
            self.assertEqual(await self.packets(reader, .5), [(b'N', b'')])
            self.assertEqual(product.presses, [])        # and it stays muted
            writer.write(self.frame(b'M') + self.frame(b'M'))   # the session has something new to say
            await writer.drain()
            self.assertEqual(await self.packets(reader, .2), [(b'M', b'')])
            self.assertEqual(product.presses, ['mic'])   # pressed once: twice would mute it again
            writer.write(self.frame(b'M'))               # asked while it is on: just told so
            await writer.drain()
            self.assertEqual(await self.packets(reader, .2), [(b'M', b'')])
            self.assertEqual(product.presses, ['mic'])

    async def test_a_wanted_microphone_is_pressed_again_until_it_is_on_or_the_wish_runs_out(self):
        reader, writer = await self.connect()
        await self.packet(reader)
        page, product = self.stage()
        product.mic = False                              # muted on entry, and the first presses miss
        product.stuck = 2
        with mock.patch.object(helper_module, 'POLL_SECONDS', .01), mock.patch.object(helper_module, 'say'), \
                mock.patch.object(helper_module, 'MIC_TRY_SECONDS', .05), \
                mock.patch.object(helper_module, 'MIC_WANT_SECONDS', .3):
            attending = asyncio.create_task(self.helper.attend())
            self.addCleanup(attending.cancel)
            seen = await self.packets(reader, .5)
            self.assertEqual([kind for kind, _ in seen if kind in b'MN'], [b'N', b'M'])   # entered muted, then on
            self.assertEqual(product.presses, ['mic'] * 3)
            # Muted by someone, the session asks, and the page will not take the press at all.
            product.mic, product.stuck, product.presses = False, 10 ** 6, []
            self.assertEqual(await self.packets(reader, .2), [(b'N', b'')])
            self.assertEqual(product.presses, [])
            writer.write(self.frame(b'M'))
            await writer.drain()
            self.assertEqual(await self.packets(reader, .6), [])       # never on, so never an M
            tried = len(product.presses)
            self.assertGreater(tried, 2)                 # it kept trying for a while ...
            await asyncio.sleep(.2)
            self.assertEqual(len(product.presses), tried)   # ... and then let it be
            # A page that cannot say whether the microphone is on is not pressed: there the same
            # control might mute.
            product.mic, product.presses = None, []
            writer.write(self.frame(b'M'))
            await writer.drain()
            await asyncio.sleep(.2)
            self.assertEqual(product.presses, [])

    async def test_a_track_key_used_again_by_a_new_document_is_a_new_track(self):
        reader, _ = await self.connect()
        await self.packet(reader)
        self.helper.joined = True
        self.helper.attribution.hints([{'key': 'me', 'name': 'Sparkie', 'self': True},
                                       {'key': 'a', 'name': 'Alice', 'speaking': True}], self.helper.now())
        loud = (np.sin(np.arange(1920) / 8) * 6000).astype('<i2').tobytes()
        message = 'A|t1|48000||' + base64.b64encode(loud).decode()
        self.helper.on_page('T+|t1')
        for _ in range(10):
            self.helper.on_page(message)
        self.helper.on_page('T-|t1')
        first = [kind for kind, _ in await self.packets(reader, .1)].count(b'U')
        self.assertGreater(first, 0)
        self.helper.on_page(message)                     # trails the end: dropped
        self.assertEqual(await self.packets(reader, .1), [])
        self.helper.on_page('T+|t1')                     # the page loaded another document
        for _ in range(10):
            self.helper.on_page(message)
        self.assertGreater([kind for kind, _ in await self.packets(reader, .1)].count(b'U'), 0)

    async def test_audio_that_trails_a_track_s_end_does_not_bring_the_track_back(self):
        helper = self.helper
        helper.joined = True
        loud = (np.sin(np.arange(1920) / 8) * 8000).astype('<i2').tobytes()
        message = 'A|t1|48000||' + base64.b64encode(loud).decode()
        helper.on_page(message)
        self.assertIn('t1', helper.attribution.tracks)
        helper.on_page('T-|t1')
        helper.on_page(message)
        self.assertNotIn('t1', helper.attribution.tracks)
        self.assertNotIn('t1', helper.resamplers)

    async def test_speech_is_acknowledged_in_real_time_and_cancel_cuts_it(self):
        reader, writer = await self.connect()
        self.assertEqual(await self.packet(reader), (b'H', CAPABILITIES))
        pcm = bytes(6400)   # 100 ms at 32 kHz
        writer.write(b'P' + struct.pack('!I', 4 + len(pcm)) + struct.pack('!I', 7) + pcm)
        await writer.drain()
        loop = asyncio.get_running_loop()
        started = loop.time()
        self.assertEqual(await self.packet(reader), (b'S', struct.pack('!I', 7)))
        self.assertEqual(await self.packet(reader), (b'D', struct.pack('!I', 7)))
        self.assertGreaterEqual(loop.time() - started, .2)     # 400 ms queued, 160 ms kept ahead
        script, (text,) = self.helper.page.calls[0]
        self.assertTrue(8000 <= len(base64.b64decode(text)) <= 9600)   # 48 kHz for the page, less the resampler's start
        # A cancel answers at once, and speech sent before it is not acknowledged afterwards.
        self.helper.page.ahead = 5000
        writer.write(b'P' + struct.pack('!I', 4 + len(pcm)) + struct.pack('!I', 8) + pcm)
        writer.write(b'C' + struct.pack('!I', 4) + struct.pack('!I', 8))
        await writer.drain()
        seen = [await self.packet(reader), await self.packet(reader)]
        self.assertIn((b'K', struct.pack('!I', 8)), seen)
        self.assertNotIn((b'D', struct.pack('!I', 8)), seen)
        self.assertTrue(any('stop' in script for script, _ in self.helper.page.calls))

    async def test_page_audio_becomes_mixed_and_per_speaker_packets(self):
        reader, _ = await self.connect()
        await self.packet(reader)
        helper = self.helper
        loud = (np.sin(np.arange(1920) / 8) * 8000).astype('<i2').tobytes()   # 40 ms at 48 kHz
        message = lambda key: f'A|{key}|48000||' + base64.b64encode(loud).decode()
        helper.on_page(message('mix'))                 # before joining: dropped
        helper.joined = True
        helper.attribution.hints([{'key': 'me', 'name': 'Sparkie', 'self': True, 'speaking': False},
                                  {'key': 'a', 'name': '王芳', 'self': False, 'speaking': False}], helper.now())
        helper.send_roster()
        kind, data = await self.packet(reader)
        self.assertEqual(kind, b'J')
        self.assertEqual([(p['name'], p['is_self']) for p in json.loads(data)], [('Sparkie', True), ('王芳', False)])
        for _ in range(10):
            helper.on_page(message('mix'))
            helper.on_page(message('t1'))
        helper.on_page('A|t1|0||AAAA')                  # a rate of zero is not audio
        helper.on_page('A|t1|48000||not base64!')
        helper.on_page('nonsense')
        kinds = {}
        with self.assertRaises(TimeoutError):
            while True:
                kind, data = await asyncio.wait_for(self.packet(reader), .3)
                kinds.setdefault(kind, []).append(data)
        self.assertEqual(len(kinds[b'A']), 10)
        self.assertTrue(all(len(data) % 2 == 0 for data in kinds[b'A']))
        uid, stamp = struct.unpack('!IQ', kinds[b'U'][0][:12])
        self.assertEqual(uid, 2)                       # the only other person
        self.assertGreater(sum(len(data) - 12 for data in kinds[b'U']), 64 * 250)


def free_port():
    probe = socket.socket()
    probe.bind(('127.0.0.1', 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def tone(pcm):
    samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
    return float(np.argmax(spectrum)) * 32000 / len(samples)


@unittest.skipUnless(CHROME.exists() and not os.getenv('SPARKIE_SKIP_BROWSER_TESTS'),
                     'needs Google Chrome (set SPARKIE_SKIP_BROWSER_TESTS=1 to skip)')
class FakeMeetingTests(unittest.IsolatedAsyncioTestCase):
    """The real helper and a real Chrome in a stand-in meeting with two people on separate tracks."""

    async def asyncSetUp(self):
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(PAGES))
        handler.log_message = lambda *args, **kwargs: None
        self.site = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        threading.Thread(target=self.site.serve_forever, daemon=True).start()
        self.addCleanup(self.site.server_close)
        self.addCleanup(self.site.shutdown)
        self.base = f'http://127.0.0.1:{self.site.server_port}'
        self.runtime = Path(tempfile.mkdtemp(prefix='sparkie-web-'))
        self.addCleanup(shutil.rmtree, self.runtime, True)
        self.debug_port = free_port()
        os.environ['SPARKIE_WEB_DEBUG_PORT'] = str(self.debug_port)
        self.addCleanup(os.environ.pop, 'SPARKIE_WEB_DEBUG_PORT', None)
        self.events = []

    async def join(self, query=''):
        link = MeetingLink('test', 'fake', f'{self.base}/fake_meeting.html{query}')
        meeting = WebAudioMeeting(self.runtime, link, max_seconds=90, join_timeout=60)
        meeting.participant_audio = meeting.mixed_audio = True
        meeting.on_event = lambda kind, **fields: self.events.append((kind, fields))
        self.addAsyncCleanup(meeting.leave)
        await meeting.join()
        from playwright.async_api import async_playwright
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        browser = await self.playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{self.debug_port}')
        self.page = next(page for page in browser.contexts[0].pages if 'fake_meeting' in page.url)
        return meeting

    async def test_a_whole_meeting(self):
        meeting = await self.join('?knock=1')
        stages = [fields['native_stage'] for kind, fields in self.events if kind == 'zoom_join_progress']
        self.assertEqual(stages, ['WEB_STARTING', 'WEB_OPENING', 'WEB_PREJOIN', 'WEB_WAITING_ROOM', 'WEB_IN_MEETING'])
        heard = {}
        async def listen():
            async for frame in meeting.participant_audio_stream():
                heard.setdefault(meeting.speaker_name(frame.speaker_id), []).append(frame)
        listening = asyncio.create_task(listen())
        self.addCleanup(listening.cancel)
        await asyncio.sleep(1)
        names = {entry['name']: entry['is_self'] for entry in meeting.participants.values()}
        self.assertEqual(names, {'Alice': False, 'Bob': False, 'Sparkie': True})

        # Alice, then Bob, then both at once: each voice reaches its own speaker.
        for script, seconds in (("fake.speak('a', true)", 1.5), ("fake.speak('a', false)", 1.2),
                                ("fake.speak('b', true)", 1.5), ("fake.speak('b', false)", 1.2),
                                ("[fake.speak('a', true), fake.speak('b', true)]", 1.5),
                                ("[fake.speak('a', false), fake.speak('b', false)]", 1.5)):
            await self.page.evaluate('() => { ' + script + ' }')
            await asyncio.sleep(seconds)
        self.assertEqual(set(heard), {'Alice', 'Bob'})
        for name, hertz in (('Alice', 440), ('Bob', 880)):
            pcm = b''.join(frame.pcm for frame in heard[name])
            self.assertGreater(len(pcm) // 64, 2500, name)
            chunks = [tone(pcm[at:at + 6400]) for at in range(0, len(pcm) - 6400, 6400)]
            right = sum(abs(value - hertz) < 15 for value in chunks)
            self.assertGreater(right / len(chunks), .55, (name, chunks))     # the rest is the quiet around a burst
            self.assertFalse(any(abs(value - (1320 - hertz)) < 15 for value in chunks), name)  # never the other voice
            stamps = [frame.timestamp_ms for frame in heard[name]]
            self.assertEqual(stamps, sorted(stamps))

        # Sparkie speaks: the meeting hears it, in real time, and it stops when the speech does.
        t = np.arange(3200) / 32000
        loop = asyncio.get_running_loop()
        started = loop.time()
        for index in range(15):
            await meeting.play_audio((np.sin(2 * np.pi * 300 * (t + index * .1)) * 12000).astype('<i2').tobytes(), 32000)
            if index == 10:
                self.assertGreater(await self.page.evaluate('() => fake.micRms'), .1)
        self.assertTrue(1.1 < loop.time() - started < 2.2, loop.time() - started)
        await asyncio.sleep(.7)
        self.assertLess(await self.page.evaluate('() => fake.micRms'), .01)

        # The board as Sparkie's video, then as a screen share.
        await meeting.camera_on(f'{self.base}/board.html')
        await asyncio.sleep(2.5)
        self.assertEqual((await self.page.evaluate('() => fake.video'))['pixel'][:3], [200, 30, 30])
        await meeting.share_screen(f'{self.base}/board.html')
        await asyncio.sleep(2)
        self.assertTrue(await self.page.evaluate('() => fake.sharing'))
        self.assertIn(('zoom_share_state', {'state': 'sharing'}), self.events)
        await meeting.stop_share()
        await asyncio.sleep(1)
        self.assertFalse(await self.page.evaluate('() => fake.sharing'))

        # A host mute persists until the page explicitly unmutes Sparkie.
        await self.page.evaluate('() => fake.muteMe()')
        await asyncio.sleep(1)
        self.assertIn('zoom_microphone_muted', [kind for kind, _ in self.events])
        await asyncio.sleep(5)
        self.assertEqual(await self.page.evaluate('() => document.body.dataset.mic'), 'muted')
        self.assertFalse(meeting.mic_ready.is_set())
        # The session asks for the microphone (it has something new to say): M, nothing in it.
        await meeting.send_packet(b'M')
        await asyncio.wait_for(meeting.mic_ready.wait(), 2)
        self.assertEqual(await self.page.evaluate('() => document.body.dataset.mic'), 'on')

        await self.page.evaluate('() => fake.end()')
        await asyncio.wait_for(meeting.stopped.wait(), 10)
        self.assertTrue(meeting.meeting_ended)
        self.assertIsNone(meeting.failure)

    async def until(self, check, seconds=5):
        deadline = asyncio.get_running_loop().time() + seconds
        while not check():
            self.assertLess(asyncio.get_running_loop().time(), deadline, 'waited too long')
            await asyncio.sleep(.05)

    def share_states(self):
        return [fields['state'] for kind, fields in self.events if kind == 'zoom_share_state']

    async def test_the_page_at_its_edges(self):
        meeting = await self.join()
        page = self.page
        # Speech of no length, or ending on half a sample, is no error in the page or on the bridge.
        queued = await page.evaluate("() => [window.__sparkie.play(''), window.__sparkie.play('AA=='), window.__sparkie.play('AAAA')]")
        self.assertEqual(queued[:2], [0, 0])
        self.assertGreater(queued[2], 0)
        await meeting.play_audio(bytes(2), 32000)        # resamples to nothing; acknowledged all the same
        await meeting.play_audio(bytes(6400), 32000)
        self.assertIsNone(meeting.failure)

        # A board frame still decoding when the board is withdrawn does not put the picture back.
        jpeg = base64.b64encode(await page.screenshot(type='jpeg')).decode()
        shown = await page.evaluate('''async text => {
            const sparkie = window.__sparkie;
            const first = await sparkie.frame(text), had = !!sparkie.image;
            const late = sparkie.frame(text);
            sparkie.idle();
            return [first, had, await late, sparkie.image === null];
        }''', jpeg)
        self.assertEqual(shown, [True, True, False, True])

        # Stop a share and ask for one again at once: the new one starts when the old one is gone.
        board = f'{self.base}/board.html'
        await meeting.share_screen(board)
        await self.until(lambda: self.share_states() == ['sharing'])
        await meeting.stop_share()
        await meeting.share_screen(board)
        await self.until(lambda: self.share_states() == ['sharing', 'stopped', 'sharing'])
        self.assertTrue(await page.evaluate('() => fake.sharing'))
        # Ask for a share and take it back at once: nothing stays shared, whenever the click lands.
        await meeting.stop_share()
        await self.until(lambda: self.share_states()[-1] == 'stopped')
        await meeting.share_screen(board)
        await meeting.stop_share()
        await asyncio.sleep(1.5)
        self.assertEqual(await page.evaluate('() => [fake.sharing, window.__sparkie.status().sharing]'), [False, False])
        self.assertEqual(self.share_states()[-1], 'stopped')

        # Every batch of a track's audio says when it was captured, on a clock that runs on while
        # the page stands still: the batches queued behind a stall follow on without a hole.
        batches = await page.evaluate('''async () => {
            const seen = {}, real = window.__sparkieEmit;
            window.__sparkieEmit = text => {
                if (text.startsWith('A|t')) {
                    const [, key, rate, ms, data] = text.split('|');
                    (seen[key] = seen[key] || []).push([ms, atob(data).length / 2 * 1000 / Number(rate)]);
                }
                return real(text);
            };
            await new Promise(done => setTimeout(done, 400));
            const until = performance.now() + 900;
            while (performance.now() < until) { /* the page is busy */ }
            await new Promise(done => setTimeout(done, 1200));
            window.__sparkieEmit = real;
            return seen;
        }''')
        heard = {key: got for key, got in batches.items() if len(got) >= 20}
        self.assertGreaterEqual(len(heard), 2)
        for key, got in heard.items():
            self.assertTrue(all(ms.isdigit() for ms, _ in got), key)
            self.assertGreaterEqual(sum(length for _, length in got), 2300, key)      # the stall's audio came too
            holes = [int(after) - int(ms) - length for (ms, length), (after, _) in zip(got, got[1:])]
            self.assertLessEqual(max(abs(hole) for hole in holes), 15, key)
        self.assertIsNone(meeting.failure)

        # Meet's refusal page: blocked unless it says people turned the request down.
        scratch = await page.context.new_page()
        for text, state in (("You can't join this video call", 'blocked'),
                            ("You can't join this call", 'blocked'),
                            ("You can't join this call\nSomeone in the call denied your request to join", 'denied'),
                            ("You can't join this video call\nNo one responded to your request to join the call", 'denied')):
            await scratch.set_content('<p>' + text.replace('\n', '</p><p>') + '</p>')
            self.assertEqual((await Meet().state(scratch))['state'], state, text)
        await scratch.close()

        # The other people's connection closes without a word (no "ended" event on its tracks):
        # the page lets both tracks go and tells the helper so.
        await page.evaluate('''() => {
            const told = fake.told = [], real = window.__sparkieEmit;
            window.__sparkieEmit = text => { if (!text.startsWith('A|')) told.push(text); return real(text); };
        }''')
        tracks = await page.evaluate('() => window.__sparkie.status().tracks')
        self.assertGreaterEqual(tracks, 2)               # Alice's and Bob's, and the sending side's silent ones
        await page.evaluate('() => fake.connections.forEach(connection => connection.close())')
        await page.wait_for_function('() => window.__sparkie.status().tracks === 0', timeout=6000)
        ended = [text for text in await page.evaluate('() => fake.told') if text.startswith('T-|')]
        self.assertEqual(len(ended), tracks)
        self.assertEqual(len(set(ended)), tracks)        # each track once
        self.assertIsNone(meeting.failure)

    async def test_a_meeting_that_does_not_exist_fails_with_its_reason(self):
        link = MeetingLink('test', 'fake', f'{self.base}/fake_meeting.html?state=not_found')
        meeting = WebAudioMeeting(self.runtime, link, max_seconds=30, join_timeout=40)
        meeting.on_event = lambda kind, **fields: self.events.append((kind, fields))
        self.addAsyncCleanup(meeting.leave)
        with self.assertRaises(ZoomJoinError) as caught:
            await meeting.join()
        self.assertEqual(caught.exception.reason, 'meeting_not_found')
        failed = next(fields for kind, fields in self.events if kind == 'zoom_join_failed')
        self.assertEqual(failed['hint'], FAILURE_HINTS['meeting_not_found'])


if __name__ == '__main__':
    unittest.main()
