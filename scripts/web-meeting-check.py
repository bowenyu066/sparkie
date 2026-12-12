"""Join briefly with virtual devices. No providers, transcript, recordings or task workers."""
import argparse
import asyncio
import os
from pathlib import Path
import tempfile

from dotenv import load_dotenv

from sparkie.web_audio import WebAudioMeeting
from sparkie.web_meeting.links import parse_web_meeting
from sparkie.zoom_join import ZoomJoinError


async def check(link):
    with tempfile.TemporaryDirectory(prefix='sparkie-check-') as runtime:
        meeting = WebAudioMeeting(Path(runtime), link, max_seconds=150, join_timeout=120)
        meeting.mixed_audio = True

        def progress(kind, **fields):
            if kind == 'zoom_join_progress':
                print(fields['native_stage'], flush=True)

        meeting.on_event = progress
        try:
            await meeting.join()
            before = meeting.frames_received
            await meeting.play_audio(bytes(6400), 32000)  # 100 ms of silence
            await asyncio.sleep(2)
            frames = meeting.frames_received - before
            print(f'Mixed PCM frames received: {frames}. Silent playback acknowledged.', flush=True)
            return 0 if frames > 0 and meeting.mic_ready.is_set() else 1
        except ZoomJoinError as exc:
            print(meeting.join_progress.snapshot().get('hint'), type(exc).__name__)
            return 1
        finally:
            await meeting.leave()


if __name__ == '__main__':
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('link', nargs='?', default=os.getenv('SPARKIE_MEETING_LINK'))
    args = parser.parse_args()
    try:
        target = parse_web_meeting(args.link)
    except ValueError as exc:
        parser.error(str(exc))
    raise SystemExit(asyncio.run(check(target)))
