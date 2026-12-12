"""The browser helper: one Chrome page in one meeting, speaking the native receiver's bridge protocol.

Started by web_audio.WebAudioMeeting as `python -m sparkie.web_meeting.helper <config.json>`. It
listens on a loopback port; the session connects, sends the shared token, and then both sides
exchange the same framed packets as with the Zoom receiver (zoom_audio.py):

    helper -> session   H capabilities, A mixed PCM, U per-speaker PCM, J participants, M/N microphone
                        ready/muted, S/D playback started/done, K cancel done, V share state, W camera
                        state, E error
    session -> helper   P play PCM, C cancel, V share a page (empty: stop), W show a page as video
                        (empty: off), M (empty) turn the microphone back on

All PCM on the bridge is mono, 16-bit, 32 kHz. Progress goes to stdout as WEB_STATE / WEB_FAIL lines
(read by web_audio.WebJoinProgress); nothing a participant said is ever printed.
"""
import asyncio
import base64
import contextlib
import hmac
import json
import os
from pathlib import Path
import signal
import struct
import sys
import time

import numpy as np
import soxr

from .attribution import Attribution
from .platforms import PLATFORMS, JoinStep, PasscodeRequired

CAPABILITIES = b'cancel-v1,dual-input-v1,camera-v1'
PAGE_RATE = 48000
BRIDGE_RATE = 32000
BUFFER_AHEAD_MS = 160     # speech kept queued in the page so a late packet does not leave a gap
FLUSH_MARGIN_MS = 40      # the page needs this long to add the end of an utterance without a gap
PLAY_FAILURES = 3         # packets in a row the page must refuse before the session is told
SHARE_GONE_SECONDS = 1.5  # how long a stopped share may take to disappear from the page
POLL_SECONDS = 0.15
MIC_TRY_SECONDS = 1.0      # a muted microphone that is wanted is pressed this often
MIC_WANT_SECONDS = 8.0     # for this long after the session asks for it
MIC_ENTRY_SECONDS = 60.0   # and for this long after entering, while the session waits to count as joined
JOIN_POLL_SECONDS = 0.5
BOARD_FRAME_SECONDS = 0.5
FAILURES = {'phone_only': 'phone_only', 'web_unavailable': 'web_unavailable', 'passcode_rejected': 'passcode_rejected', 'denied': 'not_admitted', 'not_found': 'meeting_not_found', 'sign_in': 'sign_in_required',
            'blocked': 'join_blocked', 'ended': 'meeting_ended_before_audio'}
CHROME_ARGS = [
    '--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream', '--mute-audio',
    '--autoplay-policy=no-user-gesture-required', '--disable-background-timer-throttling',
    '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding',
    '--disable-features=Translate,MediaRouter', '--no-first-run', '--no-default-browser-check',
    '--window-size=1280,800', '--lang=en-US',
]


def say(line):
    print(line, flush=True)


class Resampler:
    def __init__(self, source, target):
        self.source, self.target = source, target
        self.stream = None if source == target else soxr.ResampleStream(source, target, 1, dtype='int16', quality='HQ')

    def feed(self, pcm, last=False):
        """Resampled audio so far. The filter looks ahead, so the newest few milliseconds stay inside
        until more audio comes or `last` says none will; after `last` the resampler is used up."""
        if self.stream is None:
            return pcm
        return self.stream.resample_chunk(np.frombuffer(pcm, dtype='<i2'), last=last).astype('<i2', copy=False).tobytes()


class Helper:
    def __init__(self, config):
        self.config = config
        self.platform = PLATFORMS[config['platform']]()
        self.writer = None
        self.connected = asyncio.Event()
        self.closing = asyncio.Event()
        self.joined = False
        self.reason = None          # why the helper is closing, once known
        self.attribution = Attribution()
        self.resamplers = {}
        self.output = None          # 32 kHz -> 48 kHz for speech going out, one per utterance
        self.generation = 0         # bumped by every cancel
        self.play_lock = asyncio.Lock()
        self.arrived = 0            # speech packets received
        self.dry_at = 0.0           # when the page will have played all the speech it was given
        self.flusher = None         # waits to hand the page the end of the utterance
        self.play_failures = 0      # packets in a row the page did not take
        self.board_lock = asyncio.Lock()
        self.mic_on = None
        self.mic_wanted = None      # until when (helper clock) a muted microphone is pressed back on
        self.mic_press_at = 0.0     # not before this is unmute pressed again
        self.page = self.board = self.cdp = self.context = None
        self.camera_url = None
        self.share_url = None       # the page the session wants shared now, if any
        self.sharing = False        # the meeting page has Sparkie's share up
        self.share_lock = asyncio.Lock()
        self.share_order = 0        # counts V commands; a start that is no longer the newest is void
        self.presenting = None      # the start that is waiting for the page
        self.ending_share = False
        self.ended_tracks = set()
        self.board_task = None
        self.board_cdp = None
        self.loop = None
        self.started = time.monotonic()
        self.handler_errors = set()

    def now(self):
        return time.monotonic() - self.started

    # --- bridge ---------------------------------------------------------------------------------
    def emit(self, kind, data=b''):
        writer = self.writer
        if writer is None or writer.is_closing():
            return
        writer.write(kind + struct.pack('!I', len(data)) + data)

    async def serve(self, reader, writer):
        try:
            token = await asyncio.wait_for(reader.readexactly(64), 5)
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError):
            writer.close()
            return
        if self.writer is not None or not hmac.compare_digest(token, self.config['bridge_token'].encode()):
            writer.close()
            return
        self.writer = writer
        self.emit(b'H', CAPABILITIES)
        if self.joined and self.mic_on is not False:
            self.emit(b'M')
        self.connected.set()
        try:
            while True:
                header = await reader.readexactly(5)
                size = struct.unpack('!I', header[1:])[0]
                if size > 1920004:
                    break
                data = await reader.readexactly(size) if size else b''
                kind = header[:1]
                if kind == b'P' and size > 4 and (size - 4) % 2 == 0:
                    asyncio.create_task(self.play(data[:4], data[4:], self.generation))
                elif kind == b'C' and size == 4:
                    asyncio.create_task(self.cancel(data))
                elif kind == b'V':
                    asyncio.create_task(self.share(data.decode(errors='replace')))
                elif kind == b'W':
                    asyncio.create_task(self.camera(data.decode(errors='replace')))
                elif kind == b'M' and not size:
                    asyncio.create_task(self.unmute())
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            # The session is gone: nobody is listening, so leave the meeting.
            self.stop('session_closed')

    def stop(self, reason):
        if self.reason is None:
            self.reason = reason
        self.closing.set()

    # --- speech out -----------------------------------------------------------------------------
    async def play(self, ident, pcm, generation):
        self.arrived += 1
        arrived = self.arrived
        if self.flusher is not None:
            self.flusher.cancel()   # more speech came: the utterance is not over
            self.flusher = None
        async with self.play_lock:
            if generation != self.generation or self.page is None:
                return
            if self.output is None:
                self.output = Resampler(BRIDGE_RATE, PAGE_RATE)
            # A short packet can come back empty: the resampler keeps its newest audio for the next
            # packet or for flush(). Nothing to play is not a failure (and Web Audio refuses an
            # empty buffer), so the page is skipped and the packet acknowledged like any other.
            data = self.output.feed(pcm)
            if data and not await self.to_page(data):
                self.play_failures += 1
                if self.play_failures >= PLAY_FAILURES:
                    self.error('sdk_send_failed', ident)   # the page cannot play: the session must know
                    return
                # One packet the page did not take is a moment of lost speech, not the end of the
                # meeting: it is acknowledged after its own length, so the session keeps its pace.
                self.dry_at = max(self.dry_at, time.monotonic()) + len(pcm) / (2 * BRIDGE_RATE)
            self.emit(b'S', ident)
            # Acknowledge when only a little of it is still queued: that paces the session to real
            # time while the page never runs dry between two packets.
            wait = self.dry_at - time.monotonic() - BUFFER_AHEAD_MS / 1000
            if wait > 0:
                await asyncio.sleep(wait)
            if generation == self.generation:
                self.emit(b'D', ident)
                if arrived == self.arrived:
                    self.flusher = asyncio.create_task(self.flush(generation, arrived))

    async def to_page(self, data):
        """Queue 48 kHz speech in the page. False when the page did not take it."""
        try:
            ahead = await self.page.evaluate('text => window.__sparkie.play(text)', base64.b64encode(data).decode())
            self.dry_at = time.monotonic() + ahead / 1000
        except Exception as exc:
            say('PAGE_PLAY_FAILED ' + type(exc).__name__)
            return False
        self.play_failures = 0
        return True

    async def flush(self, generation, arrived):
        """The session does not mark an utterance's last packet, and the resampler still holds that
        packet's last milliseconds. Each acknowledged packet starts this wait: if no further packet
        has come by the time the page is about to run out of speech, the utterance is over (or so
        late that a gap is certain). Its end then goes to the page while it still joins on without
        a gap, and the next utterance gets a fresh resampler, so nothing of this one sounds at its
        start. Packets that follow each other in time never get here, so a running utterance is
        resampled as one stream, with no seams at packet boundaries."""
        await asyncio.sleep(max(0, self.dry_at - time.monotonic() - FLUSH_MARGIN_MS / 1000))
        async with self.play_lock:
            if generation != self.generation or arrived != self.arrived or self.output is None:
                return
            output, self.output = self.output, None
            tail = output.feed(b'', last=True)
            if tail and self.page is not None:
                await self.to_page(tail)

    async def cancel(self, ident):
        self.generation += 1
        self.output = None      # what the resampler still held is cancelled with the rest
        if self.flusher is not None:
            self.flusher.cancel()
            self.flusher = None
        if self.page is not None:
            with contextlib.suppress(Exception):
                await self.page.evaluate('() => window.__sparkie.stop()')
        self.dry_at = 0.0       # the page's queue is empty again
        self.emit(b'K', ident)

    def error(self, reason, ident=bytes(4)):
        """Tell the session the bridge failed. It only knows the native receiver's reasons
        (zoom_errors.ZoomBridgeError.REASONS) and reports any other as unknown."""
        say('BRIDGE_ERROR ' + reason)
        self.emit(b'E', json.dumps({'version': 1, 'reason': reason, 'sdk_result': -1,
                                    'playback_id': struct.unpack('!I', ident)[0], 'frame_index': 0}).encode())

    # --- microphone -----------------------------------------------------------------------------
    async def unmute(self):
        """M from the session: Sparkie has something new to say, so its microphone goes back on.
        After a mute nothing else does that; attend() answers M once the page shows it on."""
        if not self.joined:
            return
        if self.mic_on:
            self.emit(b'M')   # already on: say so, the session is waiting to hear it
            return
        # One press can miss (the control not drawn yet, a dialog over it), so attend() keeps at it
        # for a while. The session gives up on the reply a little later than this does.
        self.mic_wanted, self.mic_press_at = self.now() + MIC_WANT_SECONDS, 0.0

    # --- audio in -------------------------------------------------------------------------------
    def on_binding(self, event):
        if event.get('name') != '__sparkieEmit':
            return
        try:
            self.on_page(event.get('payload') or '')
        except Exception as exc:
            # Say so once per kind of failure; a handler error must never vanish or repeat forever.
            kind = type(exc).__name__
            if kind not in self.handler_errors:
                self.handler_errors.add(kind)
                import traceback
                where = traceback.extract_tb(exc.__traceback__)[-1]
                say(f'PAGE_HANDLER_ERROR {kind} {Path(where.filename).name}:{where.lineno}')

    def on_page(self, payload):
        """One message from page.js (see its header)."""
        if payload.startswith('A|'):
            try:
                _, key, rate, captured, data = payload.split('|', 4)
                pcm = base64.b64decode(data)
                rate = int(rate)
                captured = float(captured) if captured else None
            except ValueError:
                return
            if not self.joined or not pcm or len(pcm) % 2 or not 8000 <= rate <= 192000 or key in self.ended_tracks:
                return   # (audio that trails a track's T- would bring the track back for good)
            resampler = self.resamplers.get(key)
            if resampler is None or resampler.source != rate:
                resampler = self.resamplers[key] = Resampler(rate, BRIDGE_RATE)
            pcm = resampler.feed(pcm)
            if not pcm:
                return
            if key == 'mix':
                self.emit(b'A', pcm)
            else:
                self.send_speech(self.attribution.feed(key, pcm, self.now(), captured))
        elif payload.startswith('T+|'):
            # A capture begins. Its key is new within its document, but a page that loads another
            # document counts from one again, and that track must not be taken for the ended one.
            self.ended_tracks.discard(payload[3:])
        elif payload.startswith('T-|'):
            key = payload[3:]
            self.ended_tracks.add(key)
            self.resamplers.pop(key, None)
            self.send_speech(self.attribution.drop(key, self.now()))
        elif payload.startswith('V|'):
            self.sharing = payload[2:] == 'sharing'
            if self.sharing and self.share_url is None:
                # It came up after the session stopped waiting for it (a slow start): the session
                # is never told it is sharing, and the share is taken down at once.
                asyncio.create_task(self.share(''))
                return
            self.emit(b'V', bytes([1 if self.sharing else 0]))
            if not self.sharing and not self.ending_share:
                # Ended from outside (the host, or someone else began to share): nothing is wanted
                # any more. A share Sparkie is ending itself leaves share_url alone, since a newer
                # start may already have set it.
                self.share_url = None
                asyncio.create_task(self.refresh_board())
        elif payload.startswith('L|'):
            say('PAGE ' + payload[2:122].replace('\n', ' '))

    def send_speech(self, frames):
        if self.attribution.changed:
            self.send_roster()
        for uid, stamp, pcm in frames:
            for offset in range(0, len(pcm), 32000):
                part = pcm[offset:offset + 32000]
                self.emit(b'U', struct.pack('!IQ', uid, stamp + offset // 64) + part)

    def send_roster(self):
        self.emit(b'J', json.dumps(self.attribution.roster(), ensure_ascii=False).encode())

    # --- picture --------------------------------------------------------------------------------
    async def camera(self, url):
        self.camera_url = url or None
        await self.refresh_board()
        self.emit(b'W', bytes([1 if self.camera_url else 0]))

    async def share(self, url):
        """V from the session. What it wants holds from this moment; the page's share is changed by
        one command at a time, so a start never meets a stop that is still under way."""
        self.share_url = url or None
        self.share_order += 1
        order = self.share_order
        if self.presenting is not None:
            self.presenting.cancel()   # the session has moved on from that start
        async with self.share_lock:
            if not url:
                if self.sharing:
                    await self.end_share()
                await self.refresh_board()
                return
            if order != self.share_order:
                return   # replaced while it waited its turn
            await self.refresh_board()
            if self.sharing:
                self.emit(b'V', bytes([1]))   # still up: it shows this page now
                return
            self.presenting = asyncio.ensure_future(self.platform.present(self.page))
            started = (await asyncio.gather(self.presenting, return_exceptions=True))[0]
            self.presenting = None
            # A start the session gave up on has no say any more: if the page shares after all,
            # on_page takes that share down.
            if order == self.share_order and (isinstance(started, BaseException) or not started):
                self.share_url = None
                self.emit(b'V', bytes([4]))   # share_failed
                await self.refresh_board()

    async def end_share(self):
        """Take the share down and wait until the page says it is gone, so a start that follows
        finds neither a share that is still going away nor its late "stopped"."""
        self.ending_share = True
        try:
            stopped = False
            with contextlib.suppress(Exception):
                stopped = await self.platform.stop_present(self.page)
            if not (stopped and await self.share_gone()):
                # The meeting's own control was missing or did nothing: end Sparkie's track itself.
                with contextlib.suppress(Exception):
                    await self.page.evaluate('() => window.__sparkie.share && window.__sparkie.share.stop()')
                await self.share_gone()
        finally:
            self.ending_share = False

    async def share_gone(self):
        deadline = time.monotonic() + SHARE_GONE_SECONDS
        while self.sharing and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return not self.sharing

    async def refresh_board(self):
        """Show the page the room should see (the share's while sharing, else the camera's)."""
        # One at a time: two callers that both cancelled the old loop would each start a new one,
        # and only the last would ever be cancelled again.
        async with self.board_lock:
            await self._refresh_board()

    async def _refresh_board(self):
        if self.board_task is not None:
            self.board_task.cancel()
            await asyncio.gather(self.board_task, return_exceptions=True)
            self.board_task = None
        url = self.share_url or self.camera_url   # read now: it may have changed during the wait
        if url is None:
            with contextlib.suppress(Exception):
                await self.page.evaluate('() => window.__sparkie.idle()')
            return
        self.board_task = asyncio.create_task(self.show_board(url))

    async def show_board(self, url):
        try:
            if self.board is None:
                self.board = await self.context.new_page()
                await self.board.set_viewport_size({'width': 1280, 'height': 720})
            if self.board.url != url:
                await self.board.goto(url, wait_until='domcontentloaded', timeout=15000)
            while True:
                image = await self.board.screenshot(type='jpeg', quality=70)
                await self.page.evaluate('text => window.__sparkie.frame(text)', base64.b64encode(image).decode())
                await asyncio.sleep(BOARD_FRAME_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            say('BOARD_FAILED ' + type(exc).__name__)
            self.emit(b'W', bytes([2]))   # source_failed

    # --- the meeting ----------------------------------------------------------------------------
    async def open(self, playwright):
        profile = Path(self.config['profile'])
        profile.mkdir(parents=True, exist_ok=True)
        args = list(CHROME_ARGS)
        if self.config.get('debug_port'):
            # For tests and for looking at a live page: lets a second client attach to this Chrome.
            args.append(f"--remote-debugging-port={int(self.config['debug_port'])}")
        options = dict(user_data_dir=str(profile), headless=self.config.get('headless', True),
                       args=args, ignore_default_args=['--use-mock-keychain', '--password-store=basic'], permissions=['microphone', 'camera'],
                       viewport={'width': 1280, 'height': 800}, locale='en-US')
        if self.config.get('user_agent'):
            options['user_agent'] = self.config['user_agent']
        channel = self.config.get('channel', 'chrome')
        if channel:
            options['channel'] = channel
        self.context = await playwright.chromium.launch_persistent_context(**options)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        self.cdp = await self.context.new_cdp_session(self.page)
        await self.cdp.send('Runtime.enable')
        await self.cdp.send('Runtime.addBinding', {'name': '__sparkieEmit'})
        self.cdp.on('Runtime.bindingCalled', self.on_binding)
        script = (Path(__file__).with_name('page.js')).read_text()
        await self.page.add_init_script(script)   # the meeting page only, not the board's
        self.page.on('close', lambda _: self.stop('page_closed'))

    async def enter(self):
        say('WEB_STATE opening')
        await self.page.goto(self.config['url'], wait_until='domcontentloaded', timeout=45000)
        with contextlib.suppress(Exception):
            await self.page.evaluate('title => window.__sparkie.idle(title)', self.config['display_name'])
        last = None
        asked = False       # the join request got as far as waiting for someone to admit it
        asked_at = None
        last_step = None
        while not self.closing.is_set():
            status = await self.platform.state(self.page)
            state = status['state']
            if state != last:
                last = state
                if state in ('prejoin', 'waiting'):
                    say('WEB_STATE ' + {'prejoin': 'prejoin', 'waiting': 'waiting_room'}[state])
            if state == 'joined':
                return True
            asked = asked or state == 'waiting'
            if state in FAILURES:
                # A page can show "ended" words for a moment while it loads; believe a failure
                # only when it is still there on the next look.
                await asyncio.sleep(1.0)
                if (await self.platform.state(self.page))['state'] == state:
                    # A product can show one refusal page both when it turns this browser away
                    # unasked and when the people asked said no (or never answered). Once the
                    # request was waiting on them, a refusal is theirs: not admitted.
                    reason = FAILURES['denied' if state == 'blocked' and asked else state]
                    say('WEB_FAIL ' + reason)
                    self.stop(reason)
                    return False
                continue
            step = (self.page.url, status.get('step'))
            if state == 'prejoin' and (step != last_step or asked_at is None or time.monotonic() - asked_at > 8):
                last_step = step
                asked_at = time.monotonic()
                try:
                    await self.platform.prejoin(self.page, self.config)
                except PasscodeRequired:
                    say("WEB_FAIL passcode_required")
                    self.stop("passcode_required")
                    return False
                except JoinStep as exc:
                    say('WEB_STEP ' + str(exc)[:60])
                except Exception as exc:
                    say('WEB_STEP ' + type(exc).__name__)
            await asyncio.sleep(JOIN_POLL_SECONDS)
        return False

    async def attend(self):
        """In the meeting: follow who is there, who speaks, the microphone, and the meeting's end."""
        with contextlib.suppress(Exception):
            await self.platform.settle(self.page)
        self.joined = True
        self.mic_wanted = self.now() + MIC_ENTRY_SECONDS
        say('WEB_STATE in_meeting')
        gone = 0
        while not self.closing.is_set():
            status = await self.platform.state(self.page)
            state = status['state']
            if state in ('ended', 'denied', 'blocked'):   # any page that says Sparkie is not in the call
                gone += 1
                if gone >= 3:
                    say('WEB_STATE ended')
                    self.stop('meeting_ended')
                    return
            else:
                gone = 0
            if state == 'joined':
                self.attribution.hints(status.get('people') or [], self.now())
                # A track that went quiet without a word delivers nothing that would end its burst;
                # this look at the clock does.
                self.send_speech(self.attribution.expire(self.now()))
                if self.attribution.changed:
                    self.send_roster()
                mic = status.get('mic')
                if mic is None:
                    mic = self.mic_on if self.mic_on is not None else True
                if mic != self.mic_on:
                    self.mic_on = mic
                    self.emit(b'M' if mic else b'N')
                    say('WEB_MIC ' + ('on' if mic else 'muted'))
                # The microphone is turned on when Sparkie enters (the session waits for it) and when
                # the session asks (M: Sparkie has something new to say). A mute by someone else is
                # otherwise left alone: it cuts what Sparkie was saying and Sparkie stays muted.
                if mic:
                    self.mic_wanted = None
                elif self.mic_wanted is not None:
                    if self.now() > self.mic_wanted:
                        self.mic_wanted = None
                        say('WEB_MIC unmute_gave_up')
                    # Pressed only while the page shows it muted: on some pages the same control mutes.
                    elif status.get('mic') is False and self.now() >= self.mic_press_at:
                        self.mic_press_at = self.now() + MIC_TRY_SECONDS
                        with contextlib.suppress(Exception):
                            await self.platform.unmute(self.page)
            await asyncio.sleep(POLL_SECONDS)

    async def watch_parent(self):
        parent = self.config.get('exit_with_parent')
        while parent and not self.closing.is_set():
            try:
                os.kill(int(parent), 0)
            except ProcessLookupError:
                self.stop('parent_gone')
                return
            except PermissionError:
                pass
            await asyncio.sleep(1)

    async def run(self):
        from playwright.async_api import async_playwright
        self.loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.loop.add_signal_handler(sig, lambda: self.stop('stopped'))
        server = await asyncio.start_server(self.serve, '127.0.0.1', self.config['bridge_port'])
        say('BRIDGE_LISTENING')
        say('WEB_STATE starting')
        watcher = asyncio.create_task(self.watch_parent())
        code = 0
        try:
            async with async_playwright() as playwright:
                try:
                    await self.open(playwright)
                except Exception as exc:
                    say('WEB_FAIL browser_start_failed')
                    say('BROWSER_ERROR ' + type(exc).__name__)
                    return 1
                try:
                    entering = asyncio.create_task(self.enter())
                    closing = asyncio.create_task(self.closing.wait())
                    await asyncio.wait([entering, closing], return_when=asyncio.FIRST_COMPLETED)
                    if entering.done() and not entering.cancelled() and entering.exception() is None and entering.result():
                        attending = asyncio.create_task(self.attend())
                        await asyncio.wait([attending, closing], return_when=asyncio.FIRST_COMPLETED)
                        attending.cancel()
                        await asyncio.gather(attending, return_exceptions=True)
                    elif entering.done() and not entering.cancelled() and entering.exception() is not None:
                        say('WEB_FAIL page_failed')
                        say('PAGE_ERROR ' + type(entering.exception()).__name__)
                        code = 1
                    entering.cancel()
                    closing.cancel()
                    await asyncio.gather(entering, closing, return_exceptions=True)
                finally:
                    if self.board_task is not None:
                        self.board_task.cancel()
                    if self.joined and self.reason != 'meeting_ended':
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(self.platform.leave(self.page), 3)
                            await asyncio.sleep(0.5)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self.context.close(), 5)
        finally:
            watcher.cancel()
            say('WEB_EXIT ' + (self.reason or 'done'))
            if self.writer is not None:
                with contextlib.suppress(Exception):
                    self.writer.close()
            server.close()
        return code


def main():
    if len(sys.argv) != 2:
        print('usage: python -m sparkie.web_meeting.helper <config.json>', file=sys.stderr)
        return 2
    config = json.loads(Path(sys.argv[1]).read_text())
    return asyncio.run(Helper(config).run())


if __name__ == '__main__':
    raise SystemExit(main())
