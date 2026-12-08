<p align="center">
  <img src="docs/assets/sparkie-icon.png" alt="Sparkie — an AI teammate at the meeting table" width="240">
</p>
<h1 align="center">Sparkie</h1>
<p align="center"><strong>Your AI teammate joins the call and GETS WORK DONE!</strong></p>
<p align="center">An AI meeting agent that listens, speaks, and gets work done while you keep talking.</p>
<p align="center">
  <a href="https://youtu.be/-kOeUK9_kIs">Demo video</a> &nbsp; / &nbsp;
  <a href="https://hope7happiness.github.io/sparkie">Website</a> &nbsp; / &nbsp;
  <a href="https://bowenyu066.github.io/sparkie">Interactive presentation</a> &nbsp; / &nbsp;
  <a href="#quick-start">Quick start</a>
</p>

[![Watch the Sparkie demo: Your meeting. Already moving forward.](docs/assets/readme-demo.svg)](https://youtu.be/-kOeUK9_kIs)

Sparkie joins Zoom as a participant, just like a real person. It follows the discussion, answers in context, and delegates research, writing and coding to a background agent while the meeting continues. All of these amazing things happen in the background while your team keeps talking, and Sparkie will come back with a result you can hear, open, and discuss in the shared workspace instantly.

## A conversation becomes a deliverable

Imagine you are planning a launch. The team has just debated two approaches.

> **You:** “Sparkie, compare the two options we just discussed. Turn that into a one-page recommendation and show it to us.”
>
> **Sparkie:** Sure, I can do that. I’ll start working on the document now and will let you know when it’s ready to review!
>
> **Keep discussing the rollout while the background agent works*
>
> **You:** “Add the risks we just agreed on to the document.”
>
> **Sparkie updates the document in the background and notifies you when it’s ready to review*

That's it, and the team can keep talking while Sparkie does the work. You no longer need to pause the meeting to take notes, research, or copy-paste the meeting notes to ask ChatGPT.

| In your meeting | Ask Sparkie to… | Bring back into the discussion |
| --- | --- | --- |
| Product planning | Research alternatives and compare tradeoffs | A sourced comparison or recommendation |
| Engineering review | Inspect the project and explain the relevant code | Findings, a plan, or a requested file change |
| Creative collaboration | Turn agreed ideas into an outline | A draft to review and revise together |
| Team coordination | Extract decisions and explicitly agreed responsibilities | An action list grounded in the conversation |

(Note: Tool-dependent work uses the selected worker’s available tools and integrations)

## Built for a live conversation

- **Context, not repeated prompts.** Per-participant transcripts preserve who said what, so you no longer need to repeat the discussion again and again in order to ask about “the second option” in the context.
- **A sense of when to speak.** Semantic turn detection waits for a complete thought, and wires with a fast wake routing model to decide whether to reply or delegate. You don't need to explicitly wake up the agent every time you want to ask a question.
- **Room to interrupt.** You can interrupt Sparkie’s spoken reply anytime to follow up, correct, or redirect, without having to wait for the agent to finish speaking.
- **Work in parallel.** A background worker handles research, documents, files, and commands while the voice agent stays available. You can ask for progress, updates, or cancellation.
- **Results everyone can discuss.** Sparkie can pull up a shared workspace and share it on the screen, so that everyone can instantly see task progress, Markdown documents, and images. You can control Sparkie to show, switch, or hide a ready artifact by voice, easy and fast.

![Sparkie workspace showing a generated demo outline, meeting transcript, tasks, and artifacts](docs/assets/workspace.png)

---
*[The following sections are technical sections for engineers or agents]*

## Quick start

The primary demo path is **macOS + Zoom + en-US**. Run commands from the repository root.

### 1. Prepare your environment

You need:

- An Apple Silicon Mac with Xcode and the Zoom Meeting SDK. The native build baseline is **SDK 7.1.5.84750 / Xcode 26.2**; see [macOS setup](docs/zoom-macos.md).
- Python **3.11+**, [uv](https://docs.astral.sh/uv/), and Node.js **22.12+** with npm.
- Zoom Meeting SDK credentials and credentials for the selected [voice provider](docs/realtime.md#tinker-voice-on-macos).
- An installed, logged-in **Codex CLI** (`codex login`). It runs the background workers, and the scout when `SPARKIE_SCOUT=work`; Claude and Devin are also supported for workers.

```bash
uv sync --frozen
npm --prefix frontend ci
# First-time setup only; keep your existing .env if you have one.
cp -n .env.example .env
```

### 2. Add credentials

Edit the local, Git-ignored `.env`:

| Setting | What to supply |
| --- | --- |
| `OPENAI_API_KEY` | Realtime voice and transcription (the defaults `SPARKIE_VOICE_PROVIDER=openai`, `SPARKIE_STT=openai`) |
| `OPENROUTER_API_KEY` | The wake check that decides whether a turn is for Sparkie |
| `TINKER_API_KEY` | macOS Tinker voice with `SPARKIE_VOICE_PROVIDER=tinker` |
| `DEEPGRAM_API_KEY` | Transcription when using Tinker or `SPARKIE_STT=deepgram` |
| `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET` | Meeting SDK app credentials |
| `ZOOM_MACOS_SDK_PATH` | SDK extraction root containing `ZoomSDK/ZoomSDK.framework` |

The meeting number is entered in the launcher, not in `.env`. Choose the foreground provider in `.env` or set
`SPARKIE_VOICE_PROVIDER` for a single launch; for a Tinker setup with just Tinker and Deepgram credentials, set
`SPARKIE_FAST_MODEL=off`, which also turns the wake check to local `rules`. See [manual setup](docs/manual-setup.md) and [Zoom authorization](docs/zoom-setup.md).

### 3. Build and join

Build the native receiver once, and again when its source changes:

```bash
uv run --frozen python scripts/zoom-sanity.py build --platform macos
```

Open the launcher:

```bash
uv run --frozen sparkie app
```

It starts the workspace services in the background and opens `http://localhost:5178/join.html`. Enter the meeting
number or invitation link (a personal-room `/my/` link needs the number instead), the passcode if there is one, and
press **Send Sparkie**. The list on the right shows where each meeting stands
(joining, waiting for the host, waiting for recording permission, in the meeting); **Board** opens that meeting's live
board and **Leave** takes Sparkie out. Sparkie can be in up to four meetings at once. Closing the page does not take
it out of a meeting; it leaves when you press **Leave**, when the meeting ends, or when the launcher's background web
service stops.

While it joins, admit Sparkie from the waiting room and, as host, allow its recording request (it needs raw meeting
audio). After a build, macOS may ask for Keychain access for **SparkieZoom**; choose **Always Allow**.
Then try:

> “Hey Sparkie, can you hear me?”
>
> “Write a short outline from our discussion and show it to us.”

Once in the meeting, Sparkie shows its board as its own video, so it stays visible while someone else shares; ask it
to share its screen for a larger view (`SPARKIE_ZOOM_BOARD=share` makes that the default). The services remain
available after the meeting so you can view the results.

#### Which meetings it can join

Until Zoom approves the Meeting SDK app through its Marketplace review, the app may join only meetings hosted by the
account that owns it; other meetings fail (SDK error 63). Host the meeting from that account, or submit the app for
review.

Meetings hosted by other accounts also need an on-behalf token from a signed-in participant who is already in the
meeting. The launcher gets one for each join once you sign in:

1. On the app's Marketplace page, set the OAuth redirect URL (and allow list) to
   `https://127.0.0.1:5178/api/zoom/callback`, and add the `user:read:token` scope.
2. Put the same address in `.env` as `ZOOM_OAUTH_REDIRECT_URI`. Zoom refuses `localhost` and plain-`http` addresses.
3. Click **Sign in with Zoom** and authorize. The browser then shows a page that cannot load; copy its address and
   paste it under **Sign-in didn't return?**. The sign-in is kept in `.runtime/zoom-account.json` and refreshes
   itself; sign in again only if Zoom later rejects it.

A hosted HTTPS page that hands the sign-in back to the launcher would remove the paste step; it is not built yet.

<details>
<summary><strong>Command line, settings and troubleshooting</strong></summary>

Without the launcher, put `ZOOM_MEETING_ID` (a number or an invitation link) and an optional `ZOOM_MEETING_PASSWORD`
in `.env`, then run `ZOOM_PLATFORM=macos bash scripts/zoom.sh --language en-US --seconds 3600`. Use **Ctrl+C** to
leave. The join budget is **10 minutes**, including waiting for admission; the meeting duration starts at audio
readiness.

| Setting | Default | Purpose |
| --- | --- | --- |
| `SPARKIE_ZOOM_JOIN_TIMEOUT_SECONDS` | `600` | Total join budget in seconds; increase for a longer wait |
| `SPARKIE_ZOOM_AUTO_WORKSPACE` | `1` | Start/reuse workspace services; set `0` to manage them yourself |
| `SPARKIE_WORKSPACE_SERVER` | `127.0.0.1:8790` | Workspace backend address |
| `SPARKIE_WEB_PORT` | `5178` | Workspace frontend port |
| `SPARKIE_TASK_BACKEND` | `codex` | Select `codex`, `claude` or `devin` for background work |
| `SPARKIE_WAKE_ROUTER` | `fast` | `fast` asks `SPARKIE_FAST_MODEL`; also `openrouter` (Luna), `devin` or local `rules` |
| `SPARKIE_FAST_MODEL` | `jev` | Fast yes/no checks for the wake check and the scout's watches: `jev`, `luna` or `off` |
| `SPARKIE_SCOUT` | `off` | `work` runs the scout that keeps the item list and steers workers; `shadow` only keeps the list |
| `SPARKIE_SCOUT_INITIATIVE` | `limited` | How much the scout does unasked: `quiet`, `limited`, `full` or `junior` |
| `SPARKIE_ZOOM_BOARD` | `camera` | Show the board as Sparkie's video, as a screen `share`, or `off` |
| `ZOOM_OAUTH_REDIRECT_URI` | `http://localhost:5178/api/zoom/callback` | The launcher's Zoom sign-in return address; Zoom refuses the default (see above) |

The foreground voice, wake router, scout and background task backend have separate settings. A meeting started from
the launcher inherits the settings its background web service read when it started, so restart that service after
changing `.env`; a command-line session reads them at each start.

If workspace startup fails, voice can continue without sharing. Check `.runtime/workspace-services/backend.log` and `frontend.log`; a fresh clone needs `npm --prefix frontend ci` before automatic startup. For admission, permissions, or audio problems, see [Zoom setup](docs/zoom-macos.md) and [Realtime operation](docs/realtime.md).

</details>

## Under the hood

Two tracks run side by side. In front, a gate decides whether a turn is for Sparkie, and one voice answers, stopping
as soon as someone talks over it. Behind, a task center runs workers in parallel, and the scout reads the whole
meeting, keeps a list of open items and steers the workers. Results come back to the voice and the board without
making the meeting wait.

```mermaid
flowchart LR
    Z[Zoom participants] --> A[Per-participant audio]
    A --> D[Transcripts]
    A --> S[End-of-turn detection]
    D --> T[Completed human turn]
    S --> T
    T --> W[Wake gate]
    W --> R[Realtime voice]
    R -->|Guarded reply| Z
    R -->|Hand off| C[Task center]
    T --> SC[Scout and item list]
    SC -->|Start, revise, cancel| C
    C --> B[Codex workers]
    B -->|Result| R
    B --> F[Documents, images, files]
    F --> U[Live board]
    R -->|Present or hide| U
    U -->|Video tile or screen share| Z
    classDef voice fill:#e9f0e5,stroke:#315646,color:#17392b
    classDef work fill:#fff0d1,stroke:#a7732a,color:#51370e
    class Z,A,D,S,T,W,R voice
    class C,SC,B,F,U work
```

| Role | Current example configuration |
| --- | --- |
| Meeting presence, audio, and sharing | Zoom Meeting SDK, native macOS helper |
| Joining a meeting | Launcher page (`sparkie app`), one session per meeting |
| Human transcription | OpenAI `gpt-4o-mini-transcribe` per participant (Deepgram `nova-3` optional) |
| Voice | `gpt-realtime-2.1` |
| End of a human turn | OpenAI server VAD on each participant's transcription (semantic VAD on the Deepgram path) |
| Wake / reply decision | GPT-6 Luna via OpenRouter · `openai/gpt-6-luna`, with the last eight turns as context |
| Scout (`SPARKIE_SCOUT=work`) | One Codex app-server thread · `gpt-6.2-sol` |
| Background execution | Codex app-server workers · `gpt-6.2-sol`, medium reasoning (Claude or Devin optional) |
| Live board | Python workspace service + Vite frontend |

Provider adapters are separate from [shared contracts](docs/interfaces.md). The voice hands a request straight to the task center; the scout sends later decisions to a running worker as a revision or a cancellation.

### Execution and data

Background workers reuse their CLI login and run in the project workspace with filesystem, shell, network, and configured tool access, without an approval gate or per-task timeout. The voice OpenAI key is not used for Codex CLI billing.

Meeting audio is processed by the configured speech providers. Local transcripts, events, and task records live under the Git-ignored `output/zoom/<session>/`. Treat those records and generated files as meeting data.

## Current scope

Real Zoom sessions have demonstrated audible replies, human interruption, false-interruption recovery, and background result reporting. The project remains a prototype; this is not a claim of universal latency or long-session reliability. See [speech handling](docs/semantic-turn-detection.md) and [session evidence](docs/realtime.md).

- **Primary path:** macOS Zoom in English. Linux has different input and sharing behavior.
- **Audio in, artifacts out:** Sparkie can share its workspace; it does not inspect other participants’ video or shared screens.
- **Speech remains probabilistic:** semantic completion and wake routing can misjudge a turn, and a short “okay” or “yes” still stops Sparkie mid-sentence.
- **Echo:** Sparkie's helper keeps its own copy of the meeting audio silent, so running Zoom and Sparkie on one computer no longer plays the meeting twice. Ordinary speaker-to-microphone echo is left to Zoom's echo cancellation, and two devices in one room can still pick up each other.
- **Meetings:** until Zoom approves the app, Sparkie joins only meetings hosted by the account that owns it.
- **Recovery is limited:** participant-input failures stop automatic speech and record a coverage gap; Realtime does not automatically reconnect.
- **Integrations are explicit:** email delivery is outside the current demo. External actions depend on available tools and a delegated request; the scout's own initiative stays within `SPARKIE_SCOUT_INITIATIVE`.

## Explore and contribute

| Looking for… | Start here |
| --- | --- |
| Credentials and native setup | [Configuration](docs/manual-setup.md) · [macOS SDK](docs/zoom-macos.md) |
| Voice operation and debugging | [Realtime guide](docs/realtime.md) · [Semantic turns](docs/semantic-turn-detection.md) |
| Architecture and contracts | [Interfaces](docs/interfaces.md) |
| Presentation and demo rehearsal | [Presentation](presentation/README.md) · [Demo script](presentation/sparkie-demo-script.html) |
| Demo rehearsal and collaboration | [Shared script](presentation/demo-script.html) · [Live editing](presentation/demo-script-sharing.md) |

<details>
<summary><strong>Offline development checks</strong></summary>

After installing dependencies, these run without API keys, Docker, SDK downloads, or network calls:

```bash
SPARKIE_WORKSPACE_SERVER=127.0.0.1:1 uv run --frozen python -m unittest discover -s tests -v
npm --prefix frontend test
npm --prefix frontend run build
```

Synthetic tests verify software flow, not real Zoom behavior. The workspace override isolates voice test fixtures from a running meeting. Before core changes, read the [interface contracts](docs/interfaces.md). Hand off the commit, run command, tested scope, and known limitations.

</details>

Built by [@Hope7Happiness](https://github.com/Hope7Happiness), [@YIFANK](https://github.com/YIFANK), and [@bowenyu066](https://github.com/bowenyu066).
