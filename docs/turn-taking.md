# Turn-taking in Zoom

A voice model built for one user replies whenever the user stops talking. In a meeting, Sparkie splits that one
decision into three: has this speaker finished, is the line meant for Sparkie, and may Sparkie take the floor now.
This page describes each step as it runs in a Zoom meeting. Browser and local-microphone sessions are direct
conversations without a wake check; with the OpenAI voice they use the Realtime API's own turn detection, and with
the Tinker voice, Deepgram's.

## 1. Has the speaker finished?

Zoom gives every participant a separate audio stream, and Sparkie transcribes each stream on its own, so every
transcript line carries the speaker's name. Sparkie's own track is excluded before transcription. How a turn ends
depends on the speech-to-text service.

| Setting | How a turn ends |
| --- | --- |
| `SPARKIE_STT=openai` (code default) | An OpenAI transcription session per speaker (`gpt-4o-mini-transcribe`); its server VAD ends a turn after 500 ms of silence. |
| `SPARKIE_STT=deepgram`, `SPARKIE_TURN_DETECTION=fast` (recommended) | Deepgram `nova-3` per speaker. A finished sentence ends the turn after 300 ms of silence, and the words so far are offered after 150 ms so the wake check can start before the turn ends. |
| `SPARKIE_STT=deepgram`, `SPARKIE_TURN_DETECTION=semantic_vad` | Deepgram words, grouped by a separate Realtime `semantic_vad` detector (medium eagerness) per speaker, which waits for a complete thought. The detectors add Realtime audio usage. If words and boundary cannot be aligned within 5 s, transcription stops for the session rather than sending half a turn, and automatic speech is turned off. |
| `SPARKIE_STT=deepgram`, `SPARKIE_TURN_DETECTION=deepgram` | Deepgram's own endpointing. |

The Tinker voice always uses the Deepgram endpointing path.

## 2. Is the line meant for Sparkie?

Before the voice may reply, a wake check reads the new line together with the eight lines before it. Because it
reads the context, a follow-up such as "which one would you pick?" can count as addressed to Sparkie, while "we
should ask Sparkie later" does not. A name is neither required nor enough.

| `SPARKIE_WAKE_ROUTER` | What decides |
| --- | --- |
| `fast` (default) | Two yes/no questions to the fast model in `SPARKIE_FAST_MODEL`: Jev (`typesafe/jev-1.14`, about 0.1–0.2 s) or GPT-6 Luna (about 0.8 s), both through OpenRouter. |
| `openrouter` | One chat call to `SPARKIE_WAKE_MODEL` (default `openai/gpt-6-luna`), retried and hedged up to three attempts. |
| `devin` | An older tool-free Devin process. |
| `rules` | Local rules only: a sentence that starts with Sparkie's name. `SPARKIE_FAST_MODEL=off` selects this. |

Without an `OPENROUTER_API_KEY`, a fast or OpenRouter wake check stops Sparkie at startup rather than switching
models silently (the scout's watches turn the scout off instead). To run without OpenRouter, set
`SPARKIE_FAST_MODEL=off` and `SPARKIE_WAKE_ROUTER=rules`. A check that fails during the meeting falls back to the
local rules for that line. A reply that is still waiting for a gap is dropped
once two later lines not meant for Sparkie have passed, because by then the conversation has moved on.

## 3. May Sparkie take the floor now?

Code, not a model, decides when audio may play. Zoom sessions start output-muted, and the voice is asked for a reply
only after an accepted wake check, a released speak plan, or a finished task whose result is due. The voice waits until nobody is talking. Remarks the
scout prepared wait in a speech queue and are checked again right before Sparkie speaks (see
[interfaces](interfaces.md#fast-checks)).

Once Sparkie is speaking, playback pauses as soon as a participant appears to start talking. If the transcription
service confirms speech within the confirmation window (350 ms with Deepgram, 0.9 s with OpenAI transcription), the
reply is cancelled; if it was only noise, playback resumes where it stopped. Background work keeps running through
an interruption.

## Known limits

- A short "okay" or "yes" from a listener still counts as an interruption and stops Sparkie mid-sentence.
- Several people who share one microphone arrive as one participant, and Sparkie cannot tell them apart.
- Sparkie removes its own Zoom track, but echo from a loudspeaker into someone's microphone is left to Zoom's
  echo cancellation.
- Every step waits for its input, so Sparkie replies about two seconds later than the voice model alone (see the
  benchmark results in the [README](../README.md#so-does-it-work)).
