# Sparkie meeting replay

Run from the repository root.

```sh
uv run --frozen python eval/replay/replay.py baseline
uv run --frozen python eval/replay/replay.py baseline --scene request-under-overlap
```

The replay sends synthetic speaker activity and final turns to the current Zoom agent. A delayed test router supplies addressing labels. A scripted voice provider responds when the agent requests output, and a timed worker supplies a fixed result through the real task queue. The real playback adapter submits fixture PCM to an in-memory bridge. The run needs Python dependencies and works without keys, a microphone, or a Zoom session.

Each run writes `summary.json` and the replayed scenes' JSONL traces under `output/meeting-replay/`. A baseline run records failed behavioral checks and exits successfully when capture completes. Simulated timings characterize the replay and its configured delays. Use a receiver in a live meeting to measure what a person hears.

| Scene | What it checks | Original baseline at `21eaa69` |
| --- | --- | --- |
| Direct control | One authorized acknowledgement in a quiet room | Pass |
| Request under overlap | Bob's speech delays Ann's acknowledgement. Ann still gets one response and Bob's side conversation gets none. | Ann's pending wake decision is canceled |
| Stale venue result | The Hall A result comes back after the team switches to Hall B. Record the discard and keep the old result out of voice and cards. | The voice model is offered the old result. The scripted provider submits fixture audio tagged with that result. |
| Relevant result | Feed both variants the same late result. Require one card in each. Add one authorized voice delivery in the voice variant. | Requires the scout and its card path |

The current replay checks that Ann receives a single response and that the late Hall A completion is discarded before task publication or voice. The stale-result fixture deliberately returns after the switch through the same boundary as a worker completion. The original baseline offered it to the voice model. The scripted audio represented that offer without measuring what a live model would say.

## Connect the redesign

Use the turns and fixed result in [meeting_scenes.json](meeting_scenes.json). Record observed boundary events as JSONL on one elapsed-millisecond clock, in execution order. Keep `turn_id` and `result_id` from the fixture so the scorer can attribute effects.

| Event type | Additional fields | Emit when |
| --- | --- | --- |
| `speech_stopped` | `turn_id` | A scripted speaker stops |
| `result_ready` | `result_id` | The completion arrives at the application's decision boundary |
| `result_discarded` | `result_id` | The application rejects the completion as stale |
| `result_published` | `result_id` | The completed task and its result become available for workspace mirroring |
| `result_offered` | `result_id` | The application supplies a result to the voice model for delivery |
| `card_shown` | `result_id` | The card becomes visible to its intended viewer |
| `audio_submitted` | `purpose` and `turn_id` for an acknowledgement, or `purpose` and `result_id` for a result | The playback adapter submits the first packet of that utterance |
| `replay_finished` | Optional `unobserved` list of event types | The scene's full observation window ends |

Set `purpose` to `ack` or `result`. Keep capturing through the fixture's `duration_ms`. Mark unobserved boundaries explicitly. The current baseline skips checks for visible cards because it does not open a workspace. For the relevant-result comparison, deliver the fixed result at 1,800 ms in both runs and hold the input turns and card policy fixed. The fixture allows 100 ms of scheduling tolerance and uses 3,000 ms as its decision deadline. For a live comparison, additionally record whether a participant used the result before deciding and whether the speech interrupted someone.

```sh
uv run --frozen python eval/replay/replay.py score request-under-overlap path/to/replay.jsonl
uv run --frozen python eval/replay/replay.py score stale-venue-result path/to/replay.jsonl
uv run --frozen python eval/replay/replay.py score relevant-result path/to/cards.jsonl --mode cards
uv run --frozen python eval/replay/replay.py score relevant-result path/to/voice.jsonl --mode voice
```

`score` returns exit code 1 for a failed or skipped behavior check and 2 for unreadable or invalid trace input.

## Live Zoom acceptance

Join a test meeting from a second device and use headphones for the first run. Record these observations from the receiving side.

- **Direct response.** Have Ann address Sparkie while Bob starts a side conversation. Count audible acknowledgements. Measure from Bob's last audible syllable to Sparkie's first audible syllable.
- **Interruption.** While Sparkie is audibly speaking, have Bob interrupt with a full sentence. Measure from Bob's first audible syllable to the last Sparkie audio. Check for old audio resuming.
- **Echo.** Read the same short sentence with headphones and with speakers. Record any repeated audio and whether it triggered a new agent response. Keep this check distinct from software playback cancellation.

Keep the environment and device labels with the timings. The offline traces identify the point of SDK submission. The listener observations identify arrival, stopping, and echo.
