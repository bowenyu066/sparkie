# Running Sparkie

Run every command from the repository root. Setup and credentials are in [configuration](configuration.md) and
[Zoom setup](zoom.md).

## In a Zoom meeting

### Launcher

```bash
uv run --frozen sparkie app
```

The launcher starts the workspace backend (port 8790) and the web frontend (port 5178) in the background and opens
`http://localhost:5178/join.html`. Enter a meeting number or invitation link and the passcode, then press
**Send Sparkie**. The list on the right shows where each meeting stands (joining, waiting for the host, waiting for
recording permission, in the meeting). **Board** opens that meeting's live board and **Leave** takes Sparkie out.
Sparkie can be in up to four meetings at once.

Meetings live inside the frontend's node process, so restarting the frontend ends them. Each meeting reads `.env`
when it starts, so a change applies from the next join; the Zoom sign-in settings are read when the launcher starts.
Variables exported in your shell do not reach meetings started from the launcher, so put settings in `.env`. The
launcher always joins in English (`en-US`).

Both services keep running after `sparkie app` returns and after a meeting ends, and later launches reuse them. To
stop them, which also ends any meeting still running:

```bash
lsof -t -iTCP:5178 -iTCP:8790 -sTCP:LISTEN | xargs kill
```

Their logs are in `.runtime/workspace-services/`.

### Command line

Put `ZOOM_MEETING_ID` (a number or an invitation link) and an optional `ZOOM_MEETING_PASSWORD` in `.env`, then:

```bash
uv run --frozen sparkie zoom --language en-US --seconds 3600
```

`bash scripts/zoom.sh` passes its arguments to `sparkie zoom` (which on its own stops after 600 s). Press
**Ctrl+C** to leave. The join budget is 10 minutes
(`SPARKIE_ZOOM_JOIN_TIMEOUT_SECONDS`), including the wait for admission, and the meeting duration counts from the
moment audio is ready. A command-line session reads `.env` each time it starts, and it starts the workspace services
itself unless `SPARKIE_ZOOM_AUTO_WORKSPACE=0`.

### What the host must allow

Admit Sparkie from the waiting room and, as host, allow its recording request, since Sparkie needs the raw meeting
audio. After a native build, macOS may ask for Keychain access for **SparkieZoom**; choose **Always Allow**. Then
try "Hey Sparkie, can you hear me?".

## Background work

When someone asks Sparkie for real work, the voice hands the request to a worker and keeps talking. Several
workers can run at once.

| `SPARKIE_TASK_BACKEND` | Worker |
| --- | --- |
| `codex` (default) | Codex app-server, `CODEX_MODEL` (default `gpt-6.2-sol`) at `CODEX_REASONING_EFFORT` (default `medium`) |
| `claude` | Claude Code, `CLAUDE_MODEL` (default `sonnet`) at `CLAUDE_EFFORT` (default `medium`) |
| `devin` | Devin CLI, `DEVIN_MODEL` (default `swe-1-6-fast`) |

Each backend reuses its own CLI login (`codex login`, `claude auth login` or `devin auth login`). Codex and Claude
workers run in parallel; Devin runs one task at a time and cannot run the scout's research-only work. People can
revise or cancel a task by voice. A revised Codex worker stops the commands it started for the old request and
continues from what it has already found, while a Claude worker receives the revision as a new message in its
running session. Either way, only the latest revision may publish a result. Each worker aims to report a usable
first answer within about a minute and keeps working if that answer is only an estimate.

> [!WARNING]
> Workers run in the project folder with file, shell and network access and no approval prompts. Work that the
> scout starts on its own runs with research access only (read and search the web, write only to its own task
> folder), and the worker runtime enforces that limit, not the prompt. Run Sparkie in a folder and account you are
> comfortable letting an agent act in.

## The scout

The scout is a slower planner that follows the whole meeting, keeps a list of open needs, and can start work and
prepare remarks on its own.

| Setting | Values |
| --- | --- |
| `SPARKIE_SCOUT` | `off` (code default), `shadow` (keeps the list only), `work` (may also start work and speak) |
| `SPARKIE_SCOUT_BACKEND` | `codex` (default, one app-server thread), `codex-exec` or `claude` |
| `SPARKIE_SCOUT_INITIATIVE` | `quiet`, `limited` (code default), `junior` or `full`; see below |
| `SPARKIE_SCOUT_CONTEXT` | Optional briefing file the scout reads before the meeting, such as [a talk outline](../examples/live-demo/scout-briefing.md) |

- **quiet** starts only work the room accepted, and speaks only its results and corrections.
- **limited** also researches a need nobody handled for a minute and offers help at most every five minutes.
- **junior** offers to do small, blocking, noncreative tasks and starts them only after a yes from the right person.
  It checks doubtful claims silently and corrects one only with a sourced result.
- **full** may also ask questions and add facts the room is missing, without waiting.

The scout's remarks wait in a speech queue, and fast yes/no checks on every new line drop, release or act on them
(see [interfaces](interfaces.md#fast-checks)).

## The board

The meeting board (`frontend/dashboard.html`) shows the transcript, tasks and documents. In Zoom it appears as
Sparkie's own video by default, so it stays visible while someone else shares; ask Sparkie to share its screen for
a larger view. `SPARKIE_ZOOM_BOARD` selects `camera` (default), `share` or `off`. The voice can show, switch or hide a
finished document on request. Sparkie does not see other participants' video or shared screens.

## Without Zoom

These are direct conversations: there is no wake check, and Sparkie answers whenever you stop talking.

```bash
# Browser: run each in its own terminal, then open http://localhost:5178/
uv run --frozen sparkie workspace --port 8790
npm --prefix frontend run dev

# Native microphone and speakers
uv run --frozen sparkie local --language en-US --seconds 120 --echo-mode headphones
```

Browser microphone access needs `localhost` or HTTPS. `sparkie devices` lists the native audio devices, and
`sparkie workspace --worker demo` produces simulated documents without calling a model. The
[two-speaker lab](multitrack-lab.md) tests per-speaker transcription without Zoom.

## Tinker voice

`SPARKIE_VOICE_PROVIDER=tinker` swaps the OpenAI Realtime voice for Thinking Machines' `TINKER_VOICE_MODEL` (default
Inkling-2-Small) with macOS speech synthesis. It needs `TINKER_API_KEY` and `DEEPGRAM_API_KEY`, and always uses
Deepgram transcription. Set `SPARKIE_FAST_MODEL=off` to run it without an OpenRouter key.

## Records and replays

Each Zoom session writes its records under the Git-ignored `output/zoom/<session>/`: `events.jsonl` (every
decision with timing) and `run.json`, plus `transcript.jsonl`, `tasks.json` and `items.json` (the scout's list)
once there is something to record. Treat
them, and the documents workers write, as meeting data.

```bash
# Replay a recorded or scripted meeting through the scout without Zoom. The scout's model (and in work mode
# the fast model) is called for real; workers are dry stand-ins unless you pass --worker claude.
uv run --frozen python -m sparkie.scout_replay eval/meetings/workshop_planning.jsonl --mode work --speed 4

# Turn a recorded session into a timeline the board can play back at
# http://localhost:5178/dashboard.html?replay=/demo/my-meeting.json
uv run --frozen python scripts/dashboard_fixture.py output/zoom/<session> frontend/public/demo/my-meeting.json
```

Sparkie doesn't keep a meeting's audio. If you have a recording that starts where the session did, put it next to
the timeline and name it there with `"audio": "my-meeting.m4a"`. The board then plays the recording and follows
its clock. A `"captions"` list of `[start ms, end ms, speaker, words]` in the same file is shown under the board as
subtitles.

See [eval/](../eval) for the scripted meetings and the offline replay checks.
