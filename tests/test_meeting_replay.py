import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'eval' / 'replay'))
from replay import SCENES, grade, read_trace, run_baseline  # noqa: E402


SCENARIOS = json.loads(SCENES.read_text(encoding="utf-8"))


def event(kind, elapsed_ms, **fields):
    return {"type": kind, "elapsed_ms": elapsed_ms, **fields}


def finish(scene, *events, **fields):
    return [*events, event("replay_finished", scene["duration_ms"], **fields)]


class MeetingReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_control_reaches_pcm_submission(self):
        scene = SCENARIOS["direct-control"]
        trace = await run_baseline("direct-control", scene)
        self.assertTrue(all(result["passed"] for result in grade(scene, "default", trace)))
        self.assertEqual([entry["verdict"] for entry in trace if entry["type"] == "gate_decided"], ["accept"])

    async def test_overlap_replays_the_accepted_request_once(self):
        scene_id = "request-under-overlap"
        trace = await run_baseline(scene_id, SCENARIOS[scene_id])
        checks = grade(SCENARIOS[scene_id], "default", trace)
        self.assertTrue(all(result["passed"] for result in checks), checks)

    async def test_workspace_publish_and_voice_are_both_fenced_for_late_results(self):
        scene_id = "stale-venue-result"
        trace = await run_baseline(scene_id, SCENARIOS[scene_id])
        checks = grade(SCENARIOS[scene_id], "default", trace)
        self.assertTrue(all(result["passed"] for result in checks if result["passed"] is not None), checks)
        self.assertEqual([entry["type"] for entry in trace if entry.get("result_id")],
                         ["result_ready", "result_discarded"])


class MeetingScoreTests(unittest.TestCase):
    def test_voice_variant_adds_one_submission_to_the_same_card(self):
        scene = SCENARIOS["relevant-result"]
        cards = [
            event("result_ready", 1800, result_id="hall-a-v1"),
            event("card_shown", 1820, result_id="hall-a-v1"),
        ]
        voice = cards + [event("audio_submitted", 1910, purpose="result", result_id="hall-a-v1")]
        cards = finish(scene, *cards)
        voice = finish(scene, *voice)
        self.assertTrue(all(result["passed"] for result in grade(scene, "cards", cards)))
        self.assertTrue(all(result["passed"] for result in grade(scene, "voice", voice)))
        self.assertFalse(all(result["passed"] for result in grade(scene, "voice", cards)))
        self.assertFalse(all(result["passed"] for result in grade(scene, "cards", voice)))

    def test_quiet_case_does_not_pass_if_the_result_never_arrived(self):
        scene = SCENARIOS["stale-venue-result"]
        trace = [event("speech_stopped", 1500, turn_id="bob-switch")]
        self.assertFalse(grade(scene, "default", finish(scene, *trace))[0]["passed"])
        trace += [
            event("result_ready", 2300, result_id="hall-a-v1"),
            event("result_discarded", 2300, result_id="hall-a-v1"),
        ]
        self.assertTrue(all(result["passed"] for result in grade(scene, "default", finish(scene, *trace))))
        unobserved = finish(scene, *trace, unobserved=["card_shown"])
        self.assertIsNone(grade(scene, "default", unobserved)[-1]["passed"])
        card = event("card_shown", 2400, result_id="hall-a-v1")
        self.assertFalse(all(result["passed"] for result in grade(scene, "default", finish(scene, *trace, card))))

    def test_acknowledgement_before_speech_stop_fails_even_at_same_timestamp(self):
        scene = SCENARIOS["request-under-overlap"]
        ack = event("audio_submitted", 1100, purpose="ack", turn_id="ann-request")
        stop = event("speech_stopped", 1100, turn_id="bob-turn")
        self.assertFalse(grade(scene, "default", finish(scene, ack, stop))[0]["passed"])
        self.assertTrue(grade(scene, "default", finish(scene, stop, ack))[0]["passed"])
        self.assertEqual(grade(scene, "default", [stop, ack])[0]["detail"], "incomplete trace")

    def test_trace_requires_monotonic_time(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            path.write_text('\n'.join(json.dumps(entry) for entry in [
                event("speech_stopped", 1100, turn_id="bob-turn"),
                event("audio_submitted", 1000, purpose="ack", turn_id="ann-request"),
            ]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "out of time order"):
                read_trace(path)
