<p align="center">
  <img src="docs/assets/sparkie-icon.png" alt="Sparkie" width="140">
</p>
<h1 align="center">Sparkie</h1>
<p align="center"><strong>A voice agent that takes part in meetings like a colleague.</strong></p>
<p align="center">
  <a href="#why-meetings-are-hard">Why</a>,
  <a href="#the-mac-app">Mac app</a>,
  <a href="#how-it-works">How it works</a>,
  <a href="#so-does-it-work">Results</a>,
  <a href="#try-it-yourself">Try it</a>,
  <a href="docs/running.md">Docs</a>
</p>

AI agents are great tools, but they still live in a separate chat window. You stop the meeting, open ChatGPT, paste
in what everyone just said, wait, then copy the answer back, and by then the conversation has moved on. So why not
let the agent join the call itself, listen like a real teammate, and get work done while everyone keeps talking?

That's Sparkie. It joins your meeting as a participant, stays quiet while people talk among themselves, and jumps in
when someone turns to it, even if they never say its name. When you need some research, a draft or a bit of code,
Sparkie hands it to agents working in the background, keeps chatting in the meantime, and waits for a natural pause
before telling you what it found.

![The meeting board during a replayed outage review: what Sparkie last said, the work it is doing, and the needs others have taken on](docs/assets/board.png)

## Why meetings are hard

Voice models like GPT-Realtime are built for one person talking to one assistant, so they reply the moment you stop
talking. That's great in a one-on-one chat and pretty awkward in a meeting, where people mostly talk to each other
and only now and then to the assistant. A good meeting colleague does four things these models don't.

1. **It speaks only when it's addressed or actually has something worth saying.** Our favorite comparison is the
   moment when one person asks another a question and pauses, where the voice model on its own jumped in all 50
   times and, inside Sparkie, not once.
2. **It takes on real work while you keep talking.** Coding agents research, draft and write code in parallel, you
   can change or cancel a task just by saying so, and the meeting board shows what's running and what came back.
3. **It keeps track of who said what,** so that "the second option" or "Bo's number" means something, and only
   the right person's yes counts as consent.
4. **It can offer help before anyone asks.** Sparkie follows the needs that come up, notices the ones nobody has
   picked up, and offers to take them on, and how much it does unasked is up to you, from `quiet` to `full`.

Sparkie started as a weekend hack at HackMIT 2026, and we kept going with it as our final project for MIT 6.S978
(Fall 2026). The question we wanted to answer was whether careful engineering around an existing voice model,
GPT-Realtime-2.1 in our case, could turn it into a good meeting colleague without retraining it.

## The Mac app

![The Sparkie Mac app: an invitation field on the left, and each meeting with its stage, board and leave controls on the right](docs/assets/mac-app.png)

The simplest way to send Sparkie into a meeting is the Mac app. You paste an invitation, press ⌘Return, and watch
each meeting move from joining to live, with its board one click away and a link to take Sparkie out when you're
done. It stays in your menu bar after you close the window, and it comes in English and Chinese. If you'd rather not
build the app, the same launcher runs in your browser at `http://localhost:5178/join.html`.

Zoom is the path we've properly tested so far. Google Meet, Feishu and Tencent Meeting are newer and work
by having Sparkie join through a browser, so please treat them as experimental for now. The app itself takes Zoom
and Google Meet invitations, while the browser launcher takes the others as well.

| Platform | How Sparkie joins | Status |
| --- | --- | --- |
| Zoom | A native helper on the Zoom Meeting SDK, with a separate audio stream for each participant | The tested path, used in all of our live meetings |
| Google Meet | A browser with its own signed-in profile | Experimental |
| Feishu and Lark | A browser with its own signed-in profile | Experimental |
| Tencent Meeting | A browser, for invitations that offer a browser join | Experimental |

[Mac app](docs/mac-app.md) walks you through the build and shows how one Mac or a private server can host the
meetings for the app on another machine, and [Browser meetings](docs/web-meetings.md) covers Google Meet, Feishu
and Tencent Meeting.

## How it works

The trick is to take every decision that a one-to-one voice model makes in a single step and hand it to the part of
the system that can make it well. Models only propose replies and tasks, and plain code checks each proposal against
the latest state of the meeting right before it takes effect.

![Sparkie's architecture: per-speaker transcripts feed a wake check, fast watches and a scout; the voice speaks when addressed or when a plan in the speech queue is released; workers run in parallel](docs/assets/architecture.png)

It starts with knowing who's speaking. Zoom gives every participant their own audio stream through a small macOS
helper we built on the Zoom Meeting SDK, and Sparkie transcribes each stream separately, so every line of the
transcript comes with a name attached.

On the fast track, a wake check reads each new line together with the eight lines before it and decides in a
fraction of a second whether it's meant for Sparkie, and only then is the voice allowed to reply. Once Sparkie is
speaking, it pauses as soon as someone starts talking, stops if that turns out to be real speech, and picks up again
if it was only noise.

Real work goes to the slow track, where Codex or Claude coding agents run in parallel and can be redirected or
cancelled by voice. Alongside them, a scout follows the whole meeting, keeps a list of open needs and who owns each
one, starts work on the ones nobody owns, and writes *speak plans*, which are remarks that wait in a queue for the
right moment. You decide how much the scout does unasked, from `quiet` to `full`, and at `junior` Sparkie only
offers small, blocking tasks and starts them after someone says yes.

The scout takes a few seconds per call, which is far too slow for live conversation, so it decides ahead of time
and leaves quick yes/no checks on every new line (0.17 s at the median). These fast watches drop a remark once
someone has made it pointless, release a held one when its cue arrives, or start work the moment the right person
says yes.

We were careful about what the workers can touch. Work that someone asks for in the meeting gets the owner's
accounts only when the task needs them, while work the scout starts on its own runs in a sandbox that can read and
search the web but writes only to its own folder. If you want the details, [turn-taking](docs/turn-taking.md) and
[interfaces](docs/interfaces.md) go through each part.

## So, does it work?

Pretty well, with one honest trade. We replayed parts of three public benchmarks through Sparkie and scored them
with each benchmark's own scorer, and the cleanest comparison is the one that keeps the voice model fixed and feeds
both systems the same mixed [Duplex-MPE](https://arxiv.org/abs/2609.31948) audio.

| Duplex-MPE, one mixed track | GPT-Realtime-2.1 alone | Sparkie |
| --- | --- | --- |
| Speaks after one person asked another and paused | 50 of 50 | 0 of 50 |
| Stays silent in the moments before a request | 91% | 100% |
| Starts replying within 5 s of a request | 99% | 69% |
| Median time to start replying | 1.4 s | 3.4 s |

So Sparkie stays out of conversations that aren't meant for it, and the price is speed, since it starts replying
about two seconds later than the voice model alone and misses the five-second mark more often.

<p align="center"><img src="docs/assets/duplex-mpe.png" alt="Duplex-MPE: Sparkie answers more requests correctly than published full-duplex speech models while staying silent when not addressed" width="560"></p>

Against published full-duplex speech models, Sparkie answered 56% of requests correctly on the benchmark's own
input, compared with 44% for the best published model. Knowing who's speaking turned out to matter a lot. On
[MP-Bench](https://arxiv.org/abs/2609.13076), its debate verdicts were acceptable 81% of the time when every speaker
had a named track, and without names it actually did worse than the voice model alone. On
[PITCH](https://arxiv.org/abs/2610.25896), only 13% of Sparkie's prepared messages came before any moment the
participants had marked as welcome, against 46% on average for language models and 40% for people.

The part we spent the most time on, long background work inside a live conversation, isn't covered by any
benchmark, so we also ran Sparkie through more than a dozen Zoom and simulated meetings of up to 30 minutes. All of
these numbers come from single runs on subsets of each benchmark, and [Benchmark results](docs/results.md) has the
full tables, the versions we measured and what those meetings showed.

## Try it yourself

Sparkie is open source, and you're welcome to try it. Fair warning that it's still a research prototype, and the
path we've tested is **macOS + Zoom + English**. You'll need an Apple Silicon Mac with Xcode, API keys for OpenAI,
Deepgram and OpenRouter, a signed-in Codex or Claude Code CLI, and a Zoom app of your own so that Sparkie can join
your meetings.

> [!WARNING]
> Sparkie's workers are coding agents that run in this folder with file, shell and network access and no approval
> prompts, using the accounts your Codex or Claude login gives them. Run it only where you are comfortable letting an
> agent act, and treat the records it keeps under `output/` as meeting data.

```bash
git clone https://github.com/bowenyu066/sparkie.git && cd sparkie
uv sync --frozen
npm --prefix frontend ci
[ -f .env ] || cp .env.example .env; chmod 600 .env
uv run --frozen sparkie doctor
```

`doctor` tells you what's still missing and how to fix each item, and [Setup](docs/setup.md) walks you through all
seven steps, from installing the tools to your first meeting. Expect it to take about an hour the first time, most
of it spent on the Zoom app. Once every line says `OK`, start a meeting and run either of these.

```bash
# the launcher, in your browser
uv run --frozen sparkie app
# or the Mac app, installed in ~/Applications
uv run --frozen python scripts/build-mac-app.py --install
```

Then send Sparkie in, admit it from the waiting room, allow it to record, and say hello.

> "Hey Sparkie, can you hear me?"
>
> "Sparkie, compare the two options we just discussed and put a one-page recommendation on the board."

When you want to go further, [Running Sparkie](docs/running.md) covers the launcher, the command line, the scout's
settings, the board and records, and [troubleshooting](docs/troubleshooting.md) is there for when something goes
wrong.

## Repository

| Path | What is there |
| --- | --- |
| `src/sparkie/` | The Python package: voice session (`realtime.py`), wake check (`wake_router.py`), scout (`scout.py`), fast checks (`fast.py`), task center and workers, Zoom transport |
| `native/` | The macOS Zoom helper, the Mac app, and an older Linux bridge |
| `frontend/` | The launcher, the meeting board, and browser test pages (Vite) |
| `eval/` | Scripted meetings for offline scout replays, and replay checks for request and result timing |
| `examples/live-demo/` | The scout briefing and script from our final talk, an example of `SPARKIE_SCOUT_CONTEXT` |
| `docs/` | [Setup](docs/setup.md), [configuration](docs/configuration.md), [Zoom](docs/zoom.md), [Mac app](docs/mac-app.md), [browser meetings](docs/web-meetings.md), [running](docs/running.md), [troubleshooting](docs/troubleshooting.md), [results](docs/results.md), [turn-taking](docs/turn-taking.md), [interfaces](docs/interfaces.md) |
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

## What it can't do yet

- **Zoom on macOS is the only path we've really tested.** Google Meet, Feishu, Lark and Tencent Meeting join
  through a browser and are experimental, and there Sparkie names speakers from what the meeting page shows, which
  is less reliable than Zoom's separate streams. The Linux build dates from an early version and hasn't been tested
  since September 2026.
- **It's slower than a plain voice model.** Each separate decision waits for its input, so replies come about two
  seconds later than they would from the voice model alone.
- **Its timing still isn't perfect.** A plain "okay" or "yes" from a listener can stop Sparkie mid-sentence, and a
  result can still land at an awkward moment.
- **It listens, but it doesn't watch.** Sparkie can share its board with the meeting, but it can't see anyone's
  video or screen.
- **Zoom's terms are a real constraint.** Zoom says its Meeting SDK doesn't support bots or AI notetakers, so
  joining meetings beyond your own account needs Zoom's review and may not be allowed ([details](docs/zoom.md)).
- **Only we have used it so far.** Every live meeting was run by our team, and nobody outside it has used or rated
  Sparkie yet.

## Credits

Sparkie started at a hackathon in September 2026 ([original repository](https://github.com/Hope7Happiness/sparkie),
[website](https://hope7happiness.github.io/sparkie/), [demo video](https://youtu.be/-kOeUK9_kIs)), and the commits
from that weekend are still in this repository's history. A big thank-you to Yifan Kang and Hanhong Zhao for their
extensive work on that first prototype.

The 6.S978 version was built by [Bowen Yu](https://bowenyu066.github.io/) (Zoom bridge, workers, scout, board and launcher, benchmarks), [Yeyin Zhu](https://www.linkedin.com/in/yeyin-zhu-571b072a4/) (offline replay and checks, Tinker reply backend, result checks, task revisions) and [Zehua Wang](https://zehuaw1.github.io/) (proactive
participation, typed speech plans, fast watches, junior initiative). Claude Opus 5.5, Fable 5.2, GPT 6.2 Astra and GPT 6.2 Sol helped write
the code.

Released under the [MIT License](LICENSE).
