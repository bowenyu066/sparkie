"""Sparkie's screen share on request: the voice model's share_screen / stop_sharing tools.

The board normally reaches the room as Sparkie's video, which Zoom caps at 640x480 on macOS; a
screen share carries the same page at 1280x720, so it is the sharp view when someone asks for it.
The native helper has one page view that feeds both the camera and the share, so while a share
runs the camera shows the shared page too, and the camera's own large-type page is put back after.
A report Sparkie presents shows on the board itself, so the share has only the one page to show.
"""
import asyncio

SHARE_FAILURES = {
    'blocked': 'Zoom will not let Sparkie share right now: someone else is sharing, or the host only allows the host to share.',
    'window_invalid': 'Zoom could not find the page to share.',
    'share_failed': 'Zoom refused to start the share.',
    'screen_permission_missing': 'macOS has not given Sparkie permission to share its screen.',
}


class ScreenShare:
    def __init__(self, meeting, url, emit, camera_url=None, timeout=4.0):
        self.meeting, self.url, self.emit = meeting, url, emit
        self.camera_url = camera_url  # set while the board goes out as Sparkie's video
        self.timeout = timeout
        self.state = 'stopped'
        self.showing = False  # whether a share Sparkie started is up
        self._waiter = None

    def state_changed(self, state):
        """Every zoom_share_state from the native helper."""
        self.state = state
        if self._waiter is not None and not self._waiter.done() and (state == 'sharing' or state in SHARE_FAILURES):
            self._waiter.set_result(state)
        if state == 'stopped' and self.showing and (self._waiter is None or self._waiter.done()):
            # Ended from outside (someone else took over the share, or the host stopped it).
            self.showing = False
            asyncio.get_running_loop().create_task(self._restore_camera())

    async def start(self):
        if self.state == 'sharing':
            self.showing = True
            return {'ok': True, 'sharing': True, 'note': 'Already sharing the board.'}
        self._waiter = asyncio.get_running_loop().create_future()
        try:
            await self.meeting.share_screen(self.url)
            state = await asyncio.wait_for(asyncio.shield(self._waiter), self.timeout)
        except TimeoutError:
            state = None
        except Exception as exc:
            self.emit('screen_share_failed', error_type=type(exc).__name__)
            return {'ok': False, 'error': 'share_unavailable'}
        if state == 'sharing' and self.state != 'sharing':
            # It started and ended again before this call resumed (the host stopped it at once).
            await self._restore_camera()
            self.emit('screen_share_failed', error_type='ended')
            return {'ok': False, 'error': 'share_ended', 'note': 'The share started but was stopped right away.'}
        if state == 'sharing':
            self.showing = True
            self.emit('screen_share_started')
            return {'ok': True, 'sharing': True}
        # Blocked or failed: the helper would keep retrying in the background; give up now so the
        # share cannot pop up later when nobody expects it, and put the camera page back.
        await self.meeting.stop_share()
        await self._restore_camera()
        if state is None:
            self.emit('screen_share_failed', error_type='timeout')
            return {'ok': False, 'error': 'share_timeout', 'outcome': 'unknown',
                    'note': 'Zoom did not confirm the share in time. Say you could not share.'}
        self.emit('screen_share_failed', error_type=state)
        return {'ok': False, 'error': state, 'note': SHARE_FAILURES[state]}

    async def stop(self):
        was = self.showing or self.state == 'sharing'
        self.showing = False
        if self._waiter is not None and not self._waiter.done():
            self._waiter.cancel()
        await self.meeting.stop_share()
        # Stopped as far as Sparkie is concerned, whether or not Zoom's own "stopped" has come yet: a
        # share_screen right after must start a new share, not "switch" one that is going away.
        self.state = 'stopped'
        await self._restore_camera()
        self.emit('screen_share_stopped', was=was)
        return {'ok': True, 'stopped': was}

    async def _restore_camera(self):
        if self.camera_url:
            try:
                await self.meeting.camera_on(self.camera_url)
            except Exception as exc:
                self.emit('zoom_camera_failed', error_type=type(exc).__name__)
