# Troubleshooting

Start with `uv run --frozen sparkie doctor`. It checks the keys, the SDK, Xcode, the helper build, Node, the
frontend and your Codex or Claude login without calling any API, and each `MISSING` line names its fix.

## Where to look

| What | Where |
|---|---|
| One meeting, event by event | `output/zoom/<session>/events.jsonl` (the newest is `ls -t output/zoom \| head -1`) |
| What Sparkie heard | `output/zoom/<session>/transcript.jsonl`, or the board |
| The launcher's services | `.runtime/workspace-services/frontend.log` and `backend.log` |
| The diagnostic probe (`zoom-sanity.py start`) | `.runtime/zoom-macos/receiver.log` |

To list the problems in the newest meeting:

```bash
grep -E '"type": "[a-z_]*(error|failed|unavailable|rejected)' "output/zoom/$(ls -t output/zoom | head -1)/events.jsonl"
```

## Setup

**`xcodebuild` fails, or doctor shows `MISSING XCODE_AVAILABLE`.** The Command Line Tools alone are not enough. Install
Xcode, open it once, then run
`sudo xcode-select -s /Applications/Xcode.app/Contents/Developer && sudo xcodebuild -license accept`.

**`MISSING ZOOM_SDK_FILES`.** `ZOOM_MACOS_SDK_PATH` must name the unzipped folder that directly contains
`ZoomSDK/ZoomSDK.framework`. Doctor prints the file it looked for, so compare that with where the framework is.

**The build says "Stop the macOS receiver before rebuilding".** A diagnostic probe is still running. Run
`uv run --frozen python scripts/zoom-sanity.py stop --platform macos`, then build again.

**Code signing fails during the build.** Move the repository or the SDK out of iCloud-synced folders such as
Documents and Desktop, which add file metadata that breaks signing.

**`check` times out at `SDK_INIT_BEGIN`.** macOS is waiting for you to answer a Keychain prompt for SparkieZoom,
possibly behind other windows. Choose **Always Allow**. Each ad-hoc rebuild asks again ([why](zoom.md#2-build-the-native-helper)).

**`sparkie app` says "Could not start the local services".** Look at the end of
`.runtime/workspace-services/frontend.log` or `backend.log`. Most often another program holds port 5178 or 8790: if it
is an older Sparkie, stop it with the command in [Running Sparkie](running.md#launcher); otherwise set
`SPARKIE_WEB_PORT` in `.env`. `frontend_dependencies_missing` means `npm --prefix frontend ci` has not run.

## Joining

The launcher explains each failure in words. The usual ones:

| The launcher says | What to do |
|---|---|
| Zoom rejected Sparkie's app credentials | `ZOOM_CLIENT_ID` and `ZOOM_CLIENT_SECRET` must be the Meeting SDK app's, from its **Basic Information** page |
| Zoom lets Sparkie into meetings hosted by other accounts only after it approves the Sparkie app | Host the meeting from the account that owns the app ([why](zoom.md#3-which-meetings-it-can-join)) |
| This meeting belongs to another Zoom account | The same, or use **Sign in with Zoom** and join the meeting yourself first |
| Zoom wants the meeting passcode | Enter the passcode, or paste the full invitation link |
| The host never started the meeting | Start the meeting before sending Sparkie |
| Nobody admitted Sparkie from the waiting room | Admit it from **Participants → Waiting room** within 10 minutes (`SPARKIE_ZOOM_JOIN_TIMEOUT_SECONDS`) |
| Personal room links are not supported yet | Use the meeting number instead of a `zoom.us/my/...` link |

**Stuck at "Waiting for the host to allow recording".** The host has to click **Allow** on Zoom's recording request.
If that request never appears, the host account has **Record to computer files** turned off, or does not let
participants request recording permission ([how to turn them on](zoom.md#4-in-the-meeting)).

**macOS asks about the microphone, the camera or Screen Recording for SparkieZoom.** Allow them. The camera is never
opened (Sparkie sends the board as its video), and Screen Recording is needed only when the board falls back to a
screen share.

## In the meeting

**The board shows no transcript.** Sparkie is not hearing anyone. Make sure recording was allowed, then look for
`stt_error` in the events: usually a missing or wrong `DEEPGRAM_API_KEY`, or, with `SPARKIE_STT=openai`, the OpenAI
key.

**The transcript appears but Sparkie never answers.** Say its name ("Sparkie, ..."). Then look in the events for
`zoom_wake_router_failed` or `fast_check_failed`, which point at `OPENROUTER_API_KEY` (or set
`SPARKIE_FAST_MODEL=off`), and for `realtime_error` or `provider_error`, which point at `OPENAI_API_KEY` or its
Realtime access.

**Sparkie says the background worker could not do a task.** It also says why. For an expired login run `codex login`
or `claude auth login`. For a Codex usage limit wait for it to reset, or switch to Claude with
`SPARKIE_TASK_BACKEND=claude` and `SPARKIE_SCOUT_BACKEND=claude`.

**A change to `.env` has no effect.** Each meeting reads `.env` when it joins, so the next join picks it up. The Zoom
sign-in settings are read when the services start, so restart them for those
([Running Sparkie](running.md#launcher)).

**Sparkie talks too much or offers too much.** Set `SPARKIE_SCOUT_INITIATIVE=quiet`, or `SPARKIE_SCOUT=off` to stop
it from offering anything on its own ([the scout](running.md)).
