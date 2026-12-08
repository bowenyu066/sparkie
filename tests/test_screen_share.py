import asyncio
import json
from types import SimpleNamespace
import unittest

from sparkie.realtime import RealtimeAgent, session_config
from sparkie.realtime_zoom_audio import RealtimeZoomAudio
from sparkie.screen_share import ScreenShare
from test_semantic_interruption import Bridge

BOARD = 'http://x/dashboard.html'


class Meeting:
    """Stands in for the native helper: answers a share request with a share state."""
    def __init__(self, answer='sharing'):
        self.answer, self.calls, self.screen = answer, [], None

    async def share_screen(self, url):
        self.calls.append(('share', url))
        if self.answer:
            asyncio.get_running_loop().call_soon(self.screen.state_changed, self.answer)

    async def stop_share(self):
        self.calls.append(('stop',))
        if self.screen.state != 'stopped':
            asyncio.get_running_loop().call_soon(self.screen.state_changed, 'stopped')

    async def camera_on(self, url):
        self.calls.append(('camera', url))


def controller(answer='sharing', camera='http://x/dashboard.html?view=camera'):
    meeting, events = Meeting(answer), []
    screen = ScreenShare(meeting, BOARD, lambda kind, **f: events.append(kind), camera_url=camera, timeout=.2)
    meeting.screen = screen
    return meeting, screen, events


class ScreenShareTests(unittest.IsolatedAsyncioTestCase):
    async def test_share_then_stop_puts_the_camera_page_back(self):
        meeting, screen, events = controller()
        self.assertEqual(await screen.start(), {'ok': True, 'sharing': True})
        self.assertTrue((await screen.start())['ok'])  # already up: nothing to reload
        self.assertEqual(await screen.stop(), {'ok': True, 'stopped': True})
        await asyncio.sleep(0)
        self.assertEqual(meeting.calls, [('share', BOARD), ('stop',),
                                         ('camera', 'http://x/dashboard.html?view=camera')])
        self.assertEqual(events, ['screen_share_started', 'screen_share_stopped'])

    async def test_blocked_share_is_reported_and_given_up(self):
        meeting, screen, _ = controller('blocked')
        result = await screen.start()
        self.assertEqual((result['ok'], result['error']), (False, 'blocked'))
        self.assertIn('someone else is sharing', result['note'])
        self.assertEqual([c[0] for c in meeting.calls], ['share', 'stop', 'camera'])
        self.assertFalse(screen.showing)

    async def test_no_answer_is_an_unknown_outcome(self):
        meeting, screen, _ = controller(None)
        result = await screen.start()
        self.assertEqual((result['error'], result['outcome']), ('share_timeout', 'unknown'))
        self.assertEqual([c[0] for c in meeting.calls], ['share', 'stop', 'camera'])

    async def test_a_share_stopped_before_the_tool_resumes_is_not_reported_as_running(self):
        meeting, screen, events = controller()
        loop = asyncio.get_running_loop()

        async def share_then_stopped(url):
            meeting.calls.append(('share', url))
            loop.call_soon(screen.state_changed, 'sharing')
            loop.call_soon(screen.state_changed, 'stopped')

        meeting.share_screen = share_then_stopped
        result = await screen.start()
        self.assertEqual((result['ok'], result['error']), (False, 'share_ended'))
        self.assertIn(('camera', 'http://x/dashboard.html?view=camera'), meeting.calls)
        self.assertFalse(screen.showing)

    async def test_a_share_right_after_stopping_starts_a_new_one(self):
        meeting, screen, events = controller()
        await screen.start()
        meeting.stop_share = lambda: asyncio.sleep(0, meeting.calls.append(('stop',)))  # Zoom's "stopped" comes late
        await screen.stop()
        self.assertEqual(await screen.start(), {'ok': True, 'sharing': True})
        self.assertEqual(events[-1], 'screen_share_started', 'a new share, not the old one going away')
        self.assertEqual([c for c in meeting.calls if c[0] == 'share'], [('share', BOARD)] * 2)

    async def test_share_ended_from_outside_restores_the_camera_once(self):
        meeting, screen, _ = controller()
        await screen.start()
        screen.state_changed('stopped')  # someone else took over the share
        screen.state_changed('stopped')
        await asyncio.sleep(0)
        self.assertEqual([c[0] for c in meeting.calls], ['share', 'camera'])
        self.assertFalse(screen.showing)

    async def test_without_a_camera_board_nothing_is_restored(self):
        meeting, screen, _ = controller(camera=None)
        await screen.start()
        await screen.stop()
        self.assertNotIn('camera', [c[0] for c in meeting.calls])

    def test_share_tool_shares_only_the_board(self):
        tool = next(t for t in session_config('test')['session']['tools'] if t['name'] == 'share_screen')
        self.assertEqual(tool['parameters']['properties'], {})
        self.assertNotIn('workspace.html', json.dumps(session_config('test')))


class ShareToolTests(unittest.IsolatedAsyncioTestCase):
    def test_tools_and_instructions_offer_sharing(self):
        config = session_config('test')['session']
        names = {tool['name'] for tool in config['tools']}
        self.assertTrue({'share_screen', 'stop_sharing'} <= names)
        self.assertIn('Never say you are sharing unless share_screen returned ok', config['instructions'])

    async def test_voice_tool_reaches_the_controller(self):
        audio = RealtimeZoomAudio(Bridge(), on_event=lambda *a, **k: None)
        agent = RealtimeAgent('unused', audio, SimpleNamespace(), lambda *a, **k: None)
        sent = []
        async def send(message): sent.append(json.loads(message))
        agent.ws = SimpleNamespace(send=send)
        async def tool(name, arguments):
            await agent.handle({'type': 'response.function_call_arguments.done', 'response_id': 'r',
                                'call_id': str(len(sent)), 'name': name, 'arguments': json.dumps(arguments)})
            return json.loads(sent[-1]['item']['output'])
        self.assertEqual((await tool('share_screen', {}))['error'], 'screen_share_unavailable')
        meeting, screen, _ = controller()
        agent.screen = screen
        self.assertEqual(await tool('share_screen', {}), {'ok': True, 'sharing': True})
        self.assertTrue((await tool('stop_sharing', {}))['ok'])
        self.assertEqual([c[0] for c in meeting.calls], ['share', 'stop', 'camera'])


if __name__ == '__main__':
    unittest.main()
