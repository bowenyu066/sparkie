<p align="center">
  <img src="docs/assets/sparkie-icon.png" alt="Sparkie" width="200">
</p>
<h1 align="center">Sparkie</h1>
<p align="center"><strong>A voice agent that takes part in Zoom meetings like a colleague.</strong></p>
<p align="center">
  <a href="#how-it-works">How it works</a>,
  <a href="#results">Results</a>,
  <a href="#quick-start">Quick start</a>,
  <a href="docs/running.md">Docs</a>
</p>

Sparkie joins a Zoom call as a participant. It stays quiet while people talk among themselves, answers when someone
turns to it, even without saying its name, and takes on research, writing and coding in the background while the
meeting goes on. When it notices a need nobody has taken on, it can offer to help, and when a result comes back, it
waits for a natural pause before saying it.

Sparkie is built around an existing voice model, GPT-Realtime-2.1, without retraining it. It started at HackMIT
2026 and grew into our final project for MIT 6.S978 (Fall 2026), which asked how close careful engineering around a
voice model can come to a good human assistant in a meeting.

![The meeting board during a replayed outage review: what Sparkie last said, the work it is doing, and the needs others have taken on](docs/assets/board.png)

## Why

Voice assistants such as the real-time modes of ChatGPT and Gemini are built for one person talking to one
assistant, so they reply whenever the user stops talking. A meeting works differently, because several people talk
mostly to each other and only now and then to the assistant. A useful colleague in that meeting does three things
that current voice models do not.

1. **It speaks only when it is addressed or has something worth saying.** On the same audio, GPT-Realtime-2.1 on its
   own spoke up in all 50 pauses after one person asked another a question, whereas inside Sparkie it spoke in none.
2. **It does real work in the background and offers help on its own,** instead of only acting when asked.
3. **It keeps track of who said what,** so that "the second option" or "Bo's number" means something, and only
   the right person's yes counts as consent.

## How it works

Sparkie gives each decision that a one-to-one voice model makes in a single step to the part of the system that
can make it well. Models only propose replies and tasks, and code checks each proposal against the latest state of
the meeting right before it takes effect.

![Sparkie's architecture: per-speaker transcripts feed a wake check, fast watches and a scout; the voice speaks when addressed or when a plan in the speech queue is released; workers run in parallel](docs/assets/architecture.png)

- **Hearing who is speaking.** A small macOS helper built on the Zoom Meeting SDK receives each participant's audio
  as a separate stream, and Sparkie transcribes every stream on its own, so each transcript line carries the
  speaker's name.
- **The fast track.** Before the voice may reply, a wake check reads the new line with the eight lines before it
  and decides, in a fraction of a second, whether the line is meant for Sparkie. Once Sparkie is speaking, it pauses
  as soon as someone starts talking, stops if the speech is real, and resumes if it was only noise.
- **The slow track.** The voice hands real work to background workers, Codex or Claude coding agents that run in
  parallel and can be revised or cancelled by voice. Next to them, the scout follows the whole meeting, keeps a list
  of open needs and who owns each one, starts work for needs nobody owns, and writes *speak plans*, remarks that
  wait in a speech queue. How much the scout does unasked is a setting, from `quiet` to `full`; at `junior`, Sparkie
  offers only small, blocking tasks and starts them after a yes.
- **Fast watches.** Because each scout call takes seconds, the scout decides ahead of time and leaves quick yes/no
  checks on every new line (0.17 s at the median), which drop a remark someone made pointless, release a held one
  when its cue arrives, or start work the moment the right person says yes.

Work requested in the meeting gets the owner's accounts only when the task needs them, while work the scout starts
on its own runs in a sandbox that can read and search the web but writes only to its own folder.
[Turn-taking](docs/turn-taking.md) and [interfaces](docs/interfaces.md) describe each part in detail.

## Results

We replayed parts of three public benchmarks through Sparkie and scored them with each benchmark's own scorer.
The cleanest comparison keeps the voice model fixed and feeds both systems the same mixed Duplex-MPE audio.

| Duplex-MPE, one mixed track | GPT-Realtime-2.1 alone | Sparkie |
| --- | --- | --- |
| Speaks after one person asked another and paused | 50 of 50 | 0 of 50 |
| Stays silent in the moments before a request | 91% | 100% |
| Starts replying within 5 s of a request | 99% | 69% |
| Median time to start replying | 1.4 s | 3.4 s |

<p align="center"><img src="docs/assets/duplex-mpe.png" alt="Duplex-MPE: Sparkie answers more requests correctly than published full-duplex speech models while staying silent when not addressed" width="560"></p>

Against published full-duplex speech models on [Duplex-MPE](https://arxiv.org/abs/2609.31948), Sparkie answered
56% of requests correctly on the benchmark's own input, against 44% for the best published model, and stayed silent
when not addressed 99.7% of the time. With a named track for each speaker, which is what Zoom gives it, it answered
74.5% correctly.

![MP-Bench accuracy and reply latency](docs/assets/mp-bench.png)

Speaker names mattered most on [MP-Bench](https://arxiv.org/abs/2609.13076). With a named track for each speaker,
Sparkie's debate verdicts were acceptable 81% of the time, against 34% in an earlier run before we added names to
each transcript line and 57% for the best realtime agent in the paper. Without names, on the mixed track, Sparkie
did worse than the voice model alone, since turning mixed audio into anonymous text loses cues that a model
listening to the audio can still use. On
[PITCH](https://arxiv.org/abs/2610.25896), only 13% of Sparkie's prepared messages came before any moment the
participants had marked as welcome, against 46% on average for language models and 40% for people.

No benchmark covers long background work inside a live conversation, so we also ran Sparkie through more than a
dozen Zoom and simulated meetings of up to 30 minutes. In them it stayed out of side conversations, kept talking
while workers researched and drafted in parallel, restarted a running task as its owner changed the request, and
cancelled a draft the moment someone called it off. The main cost is speed, as Sparkie replies about two seconds
later than the voice model alone.

These numbers come from single runs on subsets of each benchmark, mostly with the December 7 version and GPT-6
Luna as the wake check; the current version runs the check with Jev on partial transcripts, which we have not yet
measured end to end.

## Quick start

[Mac app](docs/mac-app.md) covers installation, recovery and the standalone client for a private meeting server. The steps below configure a local development machine.

For Google Meet, Feishu/Lark and experimental Tencent Meeting links, see [Browser meetings](docs/web-meetings.md).

Sparkie is a research prototype, and the tested path is **macOS + Zoom + English**. Set aside about an hour the
first time, most of it for the Zoom app. Each step ends with a check, and `uv run --frozen sparkie doctor` tells you
what is still missing, with the fix for each item.

> [!WARNING]
> Sparkie's workers are coding agents that run in this folder with file, shell and network access and no approval
> prompts, using the accounts your Codex or Claude login gives them. Run it only where you are comfortable letting an
> agent act, and treat the records it keeps under `output/` as meeting data.

### What you need

| | Used for | Where to get it | Cost in our meetings |
|---|---|---|---|
| Apple Silicon Mac with Xcode | the Zoom helper | Mac App Store | |
| OpenAI API key | the voice, GPT-Realtime-2.1 | [platform.openai.com](https://platform.openai.com/api-keys) | about $0.50–1.20 per 15–25 minutes |
| Deepgram API key | a transcript for each speaker | [console.deepgram.com](https://console.deepgram.com/signup) | $0.0048 per minute per speaker; new accounts get $200 of credit |
| OpenRouter API key | the wake check and fast watches (Jev) | [openrouter.ai](https://openrouter.ai/settings/keys) | a few cents |
| Codex CLI, signed in | the scout and the workers | [Codex CLI](https://learn.chatgpt.com/docs/codex/cli) and a ChatGPT plan that includes Codex | your plan's Codex usage, for the whole meeting |
| Zoom account and Meeting SDK app | joining meetings | [Zoom App Marketplace](https://marketplace.zoom.us/) (step 3) | free |

Claude Code can replace Codex: sign in with `claude auth login` and set `SPARKIE_TASK_BACKEND=claude` and
`SPARKIE_SCOUT_BACKEND=claude` in `.env`. Without a Deepgram key, set `SPARKIE_STT=openai`: OpenAI then
transcribes each speaker with the same key, and ends turns a little later.

### 1. Install the tools

Install Xcode from the Mac App Store and open it once. Then, with [Homebrew](https://brew.sh):

```bash
sudo xcode-select -s /Applications/Xcode.app/Contents/Developer && sudo xcodebuild -license accept
brew install uv node
npm install -g @openai/codex && codex login
```

For Claude Code instead of Codex, run `npm install -g @anthropic-ai/claude-code && claude auth login`.

**Check:** `xcodebuild -version` prints a version, `node --version` prints v22.12 or newer, and `codex login status`
(or `claude auth status`) says you are logged in. uv downloads Python 3.11+ by itself if you don't have it.

### 2. Get the code

Clone it outside iCloud-synced folders such as Documents and Desktop, which can break code signing in step 5.

```bash
git clone https://github.com/bowenyu066/sparkie.git && cd sparkie
uv sync --frozen
npm --prefix frontend ci
[ -f .env ] || cp .env.example .env; chmod 600 .env
```

**Check:** `uv run --frozen sparkie doctor` runs and lists the keys, the SDK and the helper as `MISSING`, with the
fix next to each.

### 3. Create a Zoom app and download the SDK

1. Sign in to the [Zoom App Marketplace](https://marketplace.zoom.us/) with the Zoom account you will host test
   meetings from, and build a new **General App**, **User-managed**
   ([Zoom's steps](https://developers.zoom.us/docs/meeting-sdk/get-credentials/)). For meetings you host, Sparkie
   needs no scopes and no Local Test. If Zoom asks for an OAuth redirect URL, enter
   `https://127.0.0.1:5178/api/zoom/callback`, which **Sign in with Zoom** uses later.
2. Under **Features → Embed**, turn on **Meeting SDK**.
3. From **Basic Information**, copy the Client ID and Client Secret into `.env` as `ZOOM_CLIENT_ID` and
   `ZOOM_CLIENT_SECRET`.
4. Back under **Embed → Meeting SDK**, choose **macOS** and download the SDK (tested with 7.1.5). Unzip it somewhere
   outside the repository, and set `ZOOM_MACOS_SDK_PATH` in `.env` to the folder that directly contains
   `ZoomSDK/ZoomSDK.framework`.

**Check:** `doctor` shows `OK ZOOM_SDK_FILES`. Otherwise it prints the exact file it looked for, which tells you
whether the path is one folder too deep or too shallow. If your organization manages your Zoom account, an administrator may have to let you build apps.
[Zoom setup](docs/zoom.md) has the details.

### 4. Add the keys

Fill in `OPENAI_API_KEY`, `DEEPGRAM_API_KEY` and `OPENROUTER_API_KEY` in `.env`. Everything else in
`.env.example` already holds the recommended setup, described in [configuration](docs/configuration.md).

**Check:** `doctor` shows every line `OK` except `ZOOM_HELPER_BUILT`. It checks only that the keys are present, so a
wrong key shows up at the first join.

### 5. Build the Zoom helper

```bash
uv run --frozen python scripts/zoom-sanity.py build --platform macos
uv run --frozen python scripts/zoom-sanity.py check --platform macos
```

macOS asks whether **SparkieZoom** may use your Keychain: choose **Always Allow**, or every join asks again.
Build again whenever the SDK or `native/zoom-macos` changes.

**Check:** the second command prints `SDK_LOAD_CHECK_OK`, and `doctor` now shows every line `OK`.

### 6. Let the host allow recording

Sparkie hears the meeting through Zoom's raw recording, which needs the host's permission. On the host account, open
the [Zoom web portal](https://zoom.us/profile/setting?tab=recording) → **Settings → Recording**, turn on **Record to
computer files**, and under **Who can request host permission to record?** tick internal and external participants.
Leave **Auto approve** off if you want to approve each time.

### 7. Send Sparkie into a meeting

Start a meeting from the account that owns the Zoom app, then run:

```bash
uv run --frozen sparkie app
```

With the local Mac app installed for this checkout, paste the invitation and press ⌘Return. Otherwise the launcher opens at `http://localhost:5178/join.html`. Enter the meeting number and passcode and press **Send Sparkie**. As host, admit Sparkie from the waiting room and click **Allow** when it asks to record. On
the first join macOS may ask whether SparkieZoom may use the microphone and camera: allow both. The camera is never
opened, since Sparkie sends its board as video.

**Check:** the launcher shows **In the meeting**, and the board (the **Board** link) shows the transcript as people
speak. Then try:

> "Hey Sparkie, can you hear me?"
>
> "Sparkie, compare the two options we just discussed and put a one-page recommendation on the board."

Until Zoom reviews your app, Sparkie can join only meetings hosted by the account that owns it
([details](docs/zoom.md#3-which-meetings-it-can-join)). The launcher's two local services keep running after the
meeting, ready for the next one. [Running Sparkie](docs/running.md) explains how to stop them, and covers the command
line, the scout's settings, the board, sessions without Zoom, and records. When something goes wrong, see
[troubleshooting](docs/troubleshooting.md).

## Repository

| Path | What is there |
| --- | --- |
| `src/sparkie/` | The Python package: voice session (`realtime.py`), wake check (`wake_router.py`), scout (`scout.py`), fast checks (`fast.py`), task center and workers, Zoom transport |
| `native/` | The macOS Zoom helper (and an older Linux bridge) |
| `frontend/` | The launcher, the meeting board, and browser test pages (Vite) |
| `eval/` | Scripted meetings for offline scout replays, and replay checks for request and result timing |
| `examples/live-demo/` | The scout briefing and script from our final talk, an example of `SPARKIE_SCOUT_CONTEXT` |
| `docs/` | [Configuration](docs/configuration.md), [Zoom setup](docs/zoom.md), [running](docs/running.md), [troubleshooting](docs/troubleshooting.md), [turn-taking](docs/turn-taking.md), [interfaces](docs/interfaces.md) |
| `tests/` | Offline tests; none of them call an API |

## Development

These run without API keys, Zoom, or network calls:

```bash
SPARKIE_WORKSPACE_SERVER=127.0.0.1:1 uv run --frozen python -m unittest discover -s tests
npm --prefix frontend test
npm --prefix frontend run build
```

The Python tests print a few `ResourceWarning` and slow-task lines; only the final `OK` matters. The tests check
software behavior, not real Zoom audio. `python -m sparkie.scout_replay` replays a recorded or
scripted meeting through the scout without Zoom, calling the scout's model for real
([eval/meetings](eval/meetings/README.md)).

## Limits

- **macOS and Zoom only.** The Linux build is from an early version and untested since September 2026, and several
  people who share one microphone arrive as one participant.
- **Speed.** Each separate decision waits for its input, so replies come about two seconds later than from the voice
  model alone.
- **Timing is still imperfect.** A plain "okay" or "yes" from a listener can stop Sparkie mid-sentence, and a result
  can still arrive at an awkward moment.
- **Audio in, documents out.** Sparkie can share its board, but it does not see other participants' video or screens.
- **Zoom's terms.** Zoom says its Meeting SDK does not support bots or AI notetakers, so joining meetings beyond
  your own account needs Zoom's review and may not be allowed ([details](docs/zoom.md)).
- **Evaluation.** Every live meeting was run by our team, and no one outside it has yet used or rated Sparkie.

## Credits

Sparkie started at a hackathon in September 2026 ([original repository](https://github.com/Hope7Happiness/sparkie),
[website](https://hope7happiness.github.io/sparkie/), [demo video](https://youtu.be/-kOeUK9_kIs)), and the
hackathon's commits are kept in this repository's history. We thank Yifan Kang and Hanhong Zhao for their extensive
work on that first prototype.

The 6.S978 version was built by [Bowen Yu](https://bowenyu066.github.io/) (Zoom bridge, workers, scout, board and launcher, benchmarks), [Yeyin Zhu](https://www.linkedin.com/in/yeyin-zhu-571b072a4/) (offline replay and checks, Tinker reply backend, result checks, task revisions) and [Zehua Wang](https://zehuaw1.github.io/) (proactive
participation, typed speech plans, fast watches, junior initiative). Claude Opus 5.5, Fable 5.2, GPT 6.2 Astra and GPT 6.2 Sol helped write
the code.

Released under the [MIT License](LICENSE).
