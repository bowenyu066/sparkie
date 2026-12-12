"""Outside a meeting, verify both BlackHole paths with independent test tones."""
import argparse
import sys
import time
from contextlib import ExitStack

import numpy as np
import sounddevice as sd

from sparkie.desktop_audio import select_devices
from sparkie.providers import ProviderError

RATE = 48000
TONES = (720, 1170)


def measure(data):
    # Measure only the middle of the signal, excluding startup and drain.
    signal = data[len(data) // 3:2 * len(data) // 3]
    if len(signal) < RATE // 4:
        raise ProviderError('Too little input for a loopback measurement.')
    t = np.arange(len(signal)) / RATE
    return [2 * abs(np.mean(signal * np.exp(-2j * np.pi * hz * t))) for hz in TONES]


def run():
    devices = select_devices()
    captured = [[], []]

    def callback_for(i):
        offset = 0

        def callback(indata, outdata, frames, timing, status):
            nonlocal offset
            captured[i].append(indata[:, 0].copy())
            t = np.arange(offset, offset + frames) / RATE
            outdata[:, 0] = 0.03 * np.sin(2 * np.pi * TONES[i] * t)
            offset += frames
        return callback

    with ExitStack() as stack:
        for i, device in enumerate(devices):
            stack.enter_context(sd.Stream(device=(device, device), channels=1, samplerate=RATE,
                                          dtype='float32', callback=callback_for(i)))
        time.sleep(1.5)
    ok = True
    for i, chunks in enumerate(captured):
        if not chunks:
            raise ProviderError('A virtual device returned no samples.')
        levels = measure(np.concatenate(chunks))
        print(f"{sd.query_devices(devices[i])['name']}: own tone {levels[i]:.6f}, other tone {levels[1-i]:.6f}")
        ok &= levels[i] > 0.01 and levels[1-i] < 0.001
    return 0 if ok else 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offline', required=True, action='store_true',
                        help='confirm no meeting app is using the virtual devices')
    parser.parse_args()
    try:
        sys.exit(run())
    except (ProviderError, sd.PortAudioError) as exc:
        parser.exit(1, str(exc) + '\n')
