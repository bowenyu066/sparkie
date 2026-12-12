"""Test desktop routing without opening any system devices."""
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from sparkie import desktop_audio as desktop
from sparkie.providers import ProviderError
from sparkie.realtime_audio import RealtimeLocalAudio


def device(name, channels=2):
    return dict(name=name, max_input_channels=channels, max_output_channels=channels)


class DesktopAudioTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.devices = [device('Built-in'), device('BlackHole 2ch'), device('BlackHole 16ch', 16)]

    def test_receive_from_meeting_speaker_and_send_to_meeting_mic(self):
        self.assertEqual(desktop.routes(self.devices, (0, 0)), (2, 1))
        self.assertEqual(desktop.routes(self.devices[::-1], (2, 2)), (0, 1))

    def test_no_default_or_ambiguous_device(self):
        for devices in [self.devices[:2], self.devices + [device('BlackHole 2ch')],
                        self.devices[:2] + [device('BlackHole 16ch copy')],
                        self.devices[:2] + [device('BlackHole 16ch', 0)]]:
            with self.assertRaises(ProviderError):
                desktop.routes(devices, (0, 0))
        for defaults in [(1, 0), (0, 2)]:
            with self.assertRaises(ProviderError):
                desktop.routes(self.devices, defaults)

    async def test_check_uses_silence_and_closes(self):
        output = bytearray([255]) * 4800
        timing = SimpleNamespace(inputBufferAdcTime=0, currentTime=0, outputBufferDacTime=0)
        status = SimpleNamespace(input_overflow=False, output_underflow=False)

        class TestStream(RealtimeLocalAudio):
            async def join(self):
                pass

            async def audio(self):
                for _ in range(10):
                    self._callback(bytes(4800), output, 2400, timing, status)
                    yield self._queue.get_nowait()

        stream = TestStream(2, 1, echo_mode='headphones')
        with patch.object(desktop, 'RealtimeLocalAudio', return_value=stream):
            self.assertEqual(await desktop.check(2, 1), 0)
        self.assertEqual(output, bytes(4800))
        self.assertTrue(stream._stop.is_set())
