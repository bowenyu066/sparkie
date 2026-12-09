# Configuration

Sparkie reads `.env` in the repository root, and exported variables take precedence. Start from the example, which
holds the recommended setup:

```bash
[ -f .env ] || cp .env.example .env
chmod 600 .env
uv run --frozen sparkie doctor    # checks keys, CLIs and SDK files without calling any API
```

`doctor` never prints secrets. It checks that the keys this configuration needs are present (OpenRouter's only while
a fast model is on), the SDK files, Xcode, the helper build, Node, the frontend install, and the login of each
coding-agent CLI the workers and scout use. It does not prove that a key works or that Sparkie may join a meeting. The
"Default" column below is the value the code uses when a setting is empty; `.env.example` sets some of them
differently, as noted.

## Keys

| Setting | Needed for |
| --- | --- |
| `OPENAI_API_KEY` | The Realtime voice, and OpenAI transcription when `SPARKIE_STT=openai` |
| `DEEPGRAM_API_KEY` | Deepgram transcription (`SPARKIE_STT=deepgram`, or the Tinker voice) |
| `OPENROUTER_API_KEY` | The fast checks (Jev or GPT-6 Luna) that run the wake check and the scout's watches |
| `TINKER_API_KEY` | The Tinker voice only |
| `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET` | The Zoom Meeting SDK app; see [Zoom setup](zoom.md) |

Workers and the scout use their own CLI logins (`codex login`, `claude auth login`, `devin auth login`). The API key
their own CLI would otherwise bill (`OPENAI_API_KEY` for Codex, `ANTHROPIC_API_KEY` for Claude) is removed from their
environment, but other variables, including the keys above, are passed through to them.

## Voice and transcription

| Setting | Default | Purpose |
| --- | --- | --- |
| `SPARKIE_VOICE_PROVIDER` | `openai` | `openai` (Realtime API) or `tinker` |
| `OPENAI_REALTIME_MODEL` | `gpt-realtime-2.1` | The voice model |
| `SPARKIE_STT` | `openai` (example: `deepgram`) | Per-speaker transcription: `openai` or `deepgram` |
| `OPENAI_STT_MODEL` | `gpt-4o-mini-transcribe` | OpenAI transcription model |
| `DEEPGRAM_MODEL`, `DEEPGRAM_LANGUAGE` | `nova-3`, `en-US` | Deepgram model, and the default `--language` of `sparkie zoom` and `sparkie local` (the launcher always uses `en-US`) |
| `SPARKIE_TURN_DETECTION` | `semantic_vad` (example: `fast`) | How a speaker's turn ends with Deepgram: `fast`, `semantic_vad` or `deepgram`; see [turn-taking](turn-taking.md) |
| `SPARKIE_ZOOM_MAX_STT_STREAMS` | `32` | Most transcription streams at once (1–64) |
| `TINKER_VOICE_MODEL` | `thinkingmachines/Inkling-2-Small` | Reply model for the Tinker voice |

## Wake check and fast checks

| Setting | Default | Purpose |
| --- | --- | --- |
| `SPARKIE_FAST_MODEL` | `jev` | Fast yes/no model: `jev` (about 0.1–0.2 s), `luna` (about 0.8 s) or `off` |
| `SPARKIE_WAKE_ROUTER` | `fast` (`rules` when the fast model is `off`) | `fast`, `openrouter`, `devin` or `rules` |
| `SPARKIE_WAKE_MODEL` | `openai/gpt-6-luna` | Model for `SPARKIE_WAKE_ROUTER=openrouter` |

## Background work and the scout

| Setting | Default | Purpose |
| --- | --- | --- |
| `SPARKIE_TASK_BACKEND` | `codex` | Workers: `codex`, `claude` or `devin` |
| `CODEX_MODEL`, `CODEX_REASONING_EFFORT` | `gpt-6.2-sol`, `medium` | Codex workers |
| `CLAUDE_MODEL`, `CLAUDE_EFFORT` | `sonnet`, `medium` | Claude workers |
| `DEVIN_MODEL` | `swe-1-6-fast` | Devin workers |
| `SPARKIE_TASK_CONCURRENCY` | no limit | Optional cap on parallel Codex or Claude workers (Devin runs one at a time) |
| `SPARKIE_SCOUT` | `off` (example: `work`) | `off`, `shadow` or `work` |
| `SPARKIE_SCOUT_BACKEND` | `codex` | `codex`, `codex-exec` or `claude` |
| `SPARKIE_SCOUT_INITIATIVE` | `limited` (example: `junior`) | `quiet`, `limited`, `junior` or `full`; see [running](running.md#the-scout) |
| `SPARKIE_SCOUT_CONTEXT` | none | Optional briefing file the scout reads before the meeting |
| `SPARKIE_SCOUT_MODEL`, `_EFFORT`, `_TIMEOUT` | backend defaults, 90 s | Optional scout overrides |
| `SPARKIE_SCOUT_DRAIN_SECONDS` | `5` | How long the scout may keep reading after the meeting ends |

The older `SPARKIE_DISPATCHER*` names are still read when the matching `SPARKIE_SCOUT*` setting is unset.

## Zoom

| Setting | Default | Purpose |
| --- | --- | --- |
| `ZOOM_PLATFORM` | `linux` (example: `macos`) | `macos`, or `linux` for the [Docker build](zoom-linux.md) |
| `ZOOM_MACOS_SDK_PATH` | none | Extracted SDK folder containing `ZoomSDK/ZoomSDK.framework` |
| `ZOOM_SDK_PATH` | none | Linux SDK folder (also a macOS fallback) |
| `ZOOM_MEETING_ID`, `ZOOM_MEETING_PASSWORD` | none | For `sparkie zoom` only; the launcher asks for these |
| `ZOOM_OAUTH_REDIRECT_URI` | `http://localhost:5178/api/zoom/callback` | The launcher's Zoom sign-in address; Zoom refuses the default, see [Zoom setup](zoom.md#3-which-meetings-it-can-join) |
| `ZOOM_OBF_TOKEN` | none | On-behalf token for a meeting hosted by another account, for the command line; the launcher fetches its own |
| `SPARKIE_ZOOM_JOIN_TIMEOUT_SECONDS` | `600` | Total join budget, including the wait for admission |
| `SPARKIE_ZOOM_BOARD` | `camera` | Show the board as Sparkie's video, as a screen `share`, or `off` |
| `SPARKIE_DISPLAY_NAME` | `Sparkie` | Name shown in the meeting |
| `SPARKIE_CODESIGN_IDENTITY` | a `Sparkie Local Codesign` certificate if your keychain has one, else ad-hoc | Signing identity for the native helper; a stable one avoids repeated Keychain prompts after rebuilds |

## Local services and devices

| Setting | Default | Purpose |
| --- | --- | --- |
| `SPARKIE_ZOOM_AUTO_WORKSPACE` | `1` | Start or reuse the workspace services before joining; `0` to run them yourself |
| `SPARKIE_WORKSPACE_SERVER` | `127.0.0.1:8790` | Workspace backend address |
| `SPARKIE_WEB_PORT` | `5178` | Frontend port (export it when you run `npm --prefix frontend run dev` yourself) |
| `SPARKIE_WEB_HOST` | `127.0.0.1` | Address the frontend listens on; `0.0.0.0` opens it to your network (see below) |
| `SPARKIE_INPUT_DEVICE`, `SPARKIE_OUTPUT_DEVICE` | system default | Native audio devices for `sparkie local`; list them with `sparkie devices` |

The workspace server and the frontend have no user authentication, so both listen only on this machine by default.
Setting `SPARKIE_WEB_HOST=0.0.0.0` (or binding `sparkie workspace --host` to another address) makes meetings,
transcripts and documents readable by anyone on your network, so do that only on a network you trust. Keep
keys, SDK binaries and the `output/` session records out of Git.
