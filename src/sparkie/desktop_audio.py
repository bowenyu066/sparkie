"""Two independent virtual devices for a manually joined desktop conference."""
import asyncio

from .providers import ProviderError
from .realtime_audio import RealtimeLocalAudio

# Use the stereo device for the conferencing client's microphone.
SPEAKER = 'BlackHole 16ch'
MICROPHONE = 'BlackHole 2ch'


def routes(devices, defaults):
    """Resolve exact device names. Never fall back to a system microphone or speaker."""
    ids = []
    for name in (SPEAKER, MICROPHONE):
        matches = [i for i, d in enumerate(devices) if d['name'] == name
                   and d['max_input_channels'] and d['max_output_channels']]
        if len(matches) != 1:
            raise ProviderError(f'Expected one {name} device. Desktop audio needs both {SPEAKER} and {MICROPHONE}.')
        ids.append(matches[0])
    if set(defaults).intersection(ids):
        raise ProviderError('Keep both BlackHole devices separate from system defaults. Select them only in the meeting app.')
    return tuple(ids)


def select_devices():
    import sounddevice as sd
    return routes(sd.query_devices(), sd.default.device)


async def check(input_device, output_device):
    """Run the normal voice stream with no model, no recording and only silence on output."""
    stream = RealtimeLocalAudio(input_device, output_device, echo_mode='headphones', max_seconds=3)
    try:
        await stream.join()
        stream.append_output('check', bytes(4800))
        stream.finish_output('check')
        samples = peak = 0
        async with asyncio.timeout(5):
            async for frame in stream.audio():
                samples += len(frame.pcm) // 2
                peak = max(peak, max(map(abs, memoryview(frame.pcm).cast('h')), default=0))
        output = stream.outputs['check']
        if samples < stream.rate or output.scheduled != 4800 or not stream.timing_reliable:
            raise ProviderError('Desktop stream did not sustain duplex audio. Check the device formats and retry.')
        print(f'Received {samples} samples, peak {peak}/32768. Scheduled 100 ms of silence.')
        if not peak:
            print('Input is silent. Remote speech has not been verified.')
        return 0
    finally:
        await stream.leave()
