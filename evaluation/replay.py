"""Replay synthetic meeting turns through the current Zoom orchestration."""
import argparse
import asyncio
import base64
from contextlib import AsyncExitStack
from dataclasses import asdict
import json
from pathlib import Path
import tempfile

from sparkie.contracts import SpeechActivity, TranscriptEvent
from sparkie.realtime import RealtimeAgent
from sparkie.realtime_zoom_audio import RealtimeZoomAudio
from sparkie.task_center import TaskCenter, TranscriptLedger
from sparkie.zoom_output import ZoomOutputPolicy


SCENES = Path(__file__).with_name("meeting_scenes.json")
# 200 ms of a synthetic signal at the Realtime input format. The fake Zoom
# bridge consumes it in memory, so the PCM never reaches a speaker.
FIXTURE_AUDIO = base64.b64encode(b"\x01\x00" * 4800).decode()


class Trace:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.started = self.loop.time()
        self.events = []

    def emit(self, event_type, **fields):
        elapsed_ms = round((self.loop.time() - self.started) * 1000)
        self.events.append({"type": event_type, "elapsed_ms": elapsed_ms, **fields})

    async def wait_until(self, elapsed_ms):
        await asyncio.sleep(max(0, self.started + elapsed_ms / 1000 - self.loop.time()))


class TimerWakeRouter:
    """Supply the scene's addressing labels after a fixed classification delay."""

    model = "replay-wake"

    def __init__(self, scene, trace):
        self.turns = {turn["text"]: turn["id"] for turn in scene["turns"]}
        self.addressed_turn = scene.get("addressed_turn")
        self.delay = scene["wake_delay_ms"] / 1000
        self.trace = trace

    async def classify(self, text, **_):
        turn_id = self.turns[text]
        self.trace.emit("gate_started", turn_id=turn_id)
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.trace.emit("gate_cancelled", turn_id=turn_id)
            raise
        verdict = "accept" if turn_id == self.addressed_turn else "reject"
        self.trace.emit("gate_decided", turn_id=turn_id, verdict=verdict)
        return verdict

    async def close(self):
        pass


class TimerWorker:
    backend = "replay-worker"

    def __init__(self, result, workspace):
        self.result = result
        self.workspace = Path(workspace)

    async def run(self, request, transcript):
        await asyncio.sleep(self.result["delay_ms"] / 1000)
        return self.result["text"]


class OfflineZoomBridge:
    """Accept PCM at the boundary normally occupied by the native SDK."""

    async def join(self):
        pass

    async def leave(self):
        pass

    def request_stop(self):
        pass

    async def play_audio(self, pcm, sample_rate):
        if not pcm or sample_rate != 32000:
            raise ValueError("Expected PCM from the Zoom resampler")

    async def stop_speaking(self):
        pass


class ScriptedVoice:
    """Produce a tool call or an audio item only after Sparkie requests a reply."""

    def __init__(self, scene):
        self.scene = scene
        self.requests = asyncio.Queue()
        self.offered_result = None
        self.delegated = False
        self.items = {}

    async def send(self, raw):
        if json.loads(raw)["type"] == "response.create":
            self.requests.put_nowait(self.offered_result)
            self.offered_result = None

    async def respond(self, agent):
        number = 0
        while True:
            result_id = await self.requests.get()
            number += 1
            response_id = f"fixture-response-{number}"
            await agent.handle({"type": "response.created", "response": {"id": response_id}})
            result = self.scene.get("result")
            if result and "delay_ms" in result and not self.delegated:
                self.delegated = True
                await agent.handle({
                    "type": "response.function_call_arguments.done", "response_id": response_id,
                    "call_id": f"delegate-{number}", "name": "delegate_task",
                    "arguments": json.dumps({"request": result["request"]}),
                })
            else:
                item_id = f"fixture-audio-{number}"
                event = {"response_id": response_id, "item_id": item_id}
                if result_id:
                    self.items[item_id] = {"purpose": "result", "result_id": result_id}
                    text = result["text"]
                else:
                    self.items[item_id] = {"purpose": "ack", "turn_id": self.scene.get("addressed_turn")}
                    text = "I'm on it." if self.delegated else "Yes, I can hear you."
                await agent.handle({"type": "response.output_audio_transcript.done", **event, "transcript": text})
                await agent.handle({"type": "response.output_audio.delta", **event, "delta": FIXTURE_AUDIO})
                await agent.handle({"type": "response.output_audio.done", **event})
            await agent.handle({"type": "response.done", "response": {"id": response_id, "status": "completed"}})


async def replay_turns(scene_id, scene, ledger, agent, trace):
    steps = [(turn[key], phase, turn) for turn in scene["turns"]
             for key, phase in (("start_ms", "started"), ("end_ms", "stopped"))]
    for at_ms, phase, turn in sorted(steps, key=lambda step: step[0]):
        await trace.wait_until(at_ms)
        speaker_id = f"zoom:{turn['speaker']}"
        if phase == "stopped":
            transcript = TranscriptEvent(scene_id, turn["id"], at_ms, turn["text"], turn["speaker"],
                                         speaker_id=speaker_id)
            ledger.append(transcript)
            trace.emit("final_turn", turn_id=turn["id"], speaker=turn["speaker"], text=turn["text"])
            await agent.human_transcript(asdict(transcript))
        trace.emit(f"speech_{phase}", turn_id=turn["id"], speaker=turn["speaker"])
        await agent.participant_speech(SpeechActivity(phase, at_ms, speaker_id, f"{speaker_id}:1"))
    await trace.wait_until(scene["duration_ms"])


async def run_baseline(scene_id, scene):
    trace = Trace()
    voice = ScriptedVoice(scene)
    result = scene.get("result")
    def emit(event_type, **fields):
        if event_type == "zoom_realtime_audio_submitted":
            trace.emit("audio_submitted", item_id=fields["item_id"], **voice.items[fields["item_id"]])
        elif event_type == "background_result_arrived":
            trace.emit("result_ready", task_id=fields["task_id"], result_id=result["id"])
        elif event_type == "background_result_discarded":
            trace.emit("result_discarded", task_id=fields["task_id"], result_id=result["id"])
        elif event_type == "background_task" and fields["status"] == "completed":
            trace.emit("result_published", task_id=fields["task_id"], result_id=result["id"])
        elif event_type == "background_notification_offered":
            voice.offered_result = result["id"]
            trace.emit("result_offered", result_id=result["id"])
        elif event_type in {"zoom_output_state", "zoom_response_requested", "zoom_response_not_requested",
                            "realtime_interrupted", "audio_failed"}:
            trace.emit(event_type, **fields)

    async with AsyncExitStack() as cleanup:
        directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix="sparkie-replay-"))
        ledger = TranscriptLedger(directory)
        worker = TimerWorker(result, directory) if result and "delay_ms" in result else None
        tasks = TaskCenter(ledger, worker, emit)
        cleanup.push_async_callback(tasks.close)
        audio = RealtimeZoomAudio(OfflineZoomBridge(), on_event=emit)
        audio.participant_transcription = True
        await audio.join()
        cleanup.push_async_callback(audio.leave)
        agent = RealtimeAgent("offline", audio, tasks, emit, output_policy=ZoomOutputPolicy(audio, emit),
                              wake_router=TimerWakeRouter(scene, trace))
        agent.ws = voice
        cleanup.push_async_callback(agent.close_wake_router)
        await agent.handle({"type": "session.updated"})
        async with asyncio.TaskGroup() as group:
            responses = group.create_task(voice.respond(agent))
            notifications = group.create_task(agent.notify_tasks())
            try:
                await replay_turns(scene_id, scene, ledger, agent, trace)
            finally:
                responses.cancel()
                notifications.cancel()
        if audio.failure:
            raise RuntimeError("The offline playback path failed") from audio.failure
    trace.emit("replay_finished", unobserved=["card_shown"])
    return trace.events


def read_trace(path):
    events = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        event = json.loads(line)
        if (not isinstance(event, dict) or not isinstance(event.get("type"), str) or
                type(event.get("elapsed_ms")) is not int or event["elapsed_ms"] < 0):
            raise ValueError(f"Trace line {number} needs a type and nonnegative integer elapsed_ms")
        if events and event["elapsed_ms"] < events[-1]["elapsed_ms"]:
            raise ValueError(f"Trace line {number} is out of time order")
        events.append(event)
    if not events:
        raise ValueError("Trace has no events")
    return events


def matching(events, pattern):
    return [(index, event["elapsed_ms"]) for index, event in enumerate(events)
            if all(event.get(key) == value for key, value in pattern.items())]


def grade(scene, mode, events):
    checks = scene["checks"]
    if (not events or events[-1]["type"] != "replay_finished" or
            events[-1]["elapsed_ms"] < scene["duration_ms"]):
        return [{"name": "Capture the full scene", "passed": False, "detail": "incomplete trace"}]
    unobserved = events[-1].get("unobserved", [])
    grades = []
    for check in checks.get("common", []) + checks[mode]:
        if check["match"]["type"] in unobserved:
            grades.append({"name": check["name"], "passed": None, "detail": "boundary not observed"})
            continue
        matches = matching(events, check["match"])
        count = check["count"]
        failure = None
        if len(matches) != count:
            failure = f"expected {count}, observed {len(matches)}"
        elif matches:
            earliest = check.get("not_before_ms", 0)
            latest = check.get("by_ms", scene["duration_ms"])
            if "after" in check:
                previous = matching(events, check["after"])
                if not previous:
                    failure = "missing prerequisite event"
                elif matches[0][0] <= previous[-1][0]:
                    failure = "event appeared before its prerequisite"
                else:
                    earliest = max(earliest, previous[-1][1])
            times = [elapsed_ms for _, elapsed_ms in matches]
            if not failure and any(not earliest <= at_ms <= latest for at_ms in times):
                failure = f"events at {times} ms outside {earliest}–{latest} ms"
        grades.append({"name": check["name"], "passed": failure is None, "detail": failure})
    return grades


def print_grades(grades):
    for grade_result in grades:
        if grade_result["passed"] is None:
            print(f"  SKIP  {grade_result['name']} ({grade_result['detail']})")
        elif grade_result["passed"]:
            print(f"  PASS  {grade_result['name']}")
        else:
            print(f"  FAIL  {grade_result['name']} ({grade_result['detail']})")


async def capture_baseline(scenes, scene_ids, output):
    output.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix="baseline-", dir=output))
    print(f"Baseline traces in {destination.resolve()}")
    summary = {}
    for scene_id in scene_ids:
        scene = scenes[scene_id]
        print(f"\n{scene_id} — {scene['title']}")
        if "default" not in scene["checks"]:
            print("  N/A   This comparison needs dispatcher results and an active card path.")
            summary[scene_id] = {"status": "requires_dispatcher"}
            continue
        events = await run_baseline(scene_id, scene)
        filename = f"{scene_id}.jsonl"
        (destination / filename).write_text(
            "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8")
        grades = grade(scene, "default", events)
        print_grades(grades)
        passed = [result["passed"] for result in grades]
        summary[scene_id] = {
            "status": "failed" if False in passed else "partial" if None in passed else "passed",
            "checks": grades,
            "trace": filename,
        }
    (destination / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


def main():
    scenes = json.loads(SCENES.read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    baseline = commands.add_parser("baseline", help="Capture and score the current Zoom orchestration")
    baseline.add_argument("--scene", choices=scenes)
    baseline.add_argument("--output", type=Path, default=Path("output/meeting-replay"))
    score = commands.add_parser("score", help="Grade a recorded replay without running any providers")
    score.add_argument("scene", choices=scenes)
    score.add_argument("trace", type=Path)
    score.add_argument("--mode", choices=("default", "cards", "voice"), default="default")
    args = parser.parse_args()
    if args.command == "baseline":
        asyncio.run(capture_baseline(scenes, [args.scene] if args.scene else scenes, args.output))
        return 0
    scene = scenes[args.scene]
    if args.mode not in scene["checks"]:
        score.error(f"{args.scene} does not have {args.mode} expectations")
    try:
        events = read_trace(args.trace)
    except (OSError, ValueError) as exc:
        score.error(str(exc))
    results = grade(scene, args.mode, events)
    print_grades(results)
    return 0 if all(result["passed"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
