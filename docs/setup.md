# Setup

This page takes a new Mac from a fresh clone to Sparkie speaking in a Zoom meeting you host. Google Meet,
Feishu and Lark join through a browser instead, without the Zoom app, SDK and helper of steps 3, 5 and 6, and
[browser meetings](web-meetings.md) covers their sign-in. The [Mac app](mac-app.md) is built from the same checkout.

Sparkie is a research prototype, and the tested path is **macOS + Zoom + English**. Set aside about an hour the
first time, most of it for the Zoom app. Each step ends with a check, and `uv run --frozen sparkie doctor` tells you
what is still missing, with the fix for each item.

> [!WARNING]
> Sparkie's workers are coding agents that run in this folder with file, shell and network access and no approval
> prompts, using the accounts your Codex or Claude login gives them. Run it only where you are comfortable letting an
> agent act, and treat the records it keeps under `output/` as meeting data.

## What you need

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

## 1. Install the tools

Install Xcode from the Mac App Store and open it once. Then, with [Homebrew](https://brew.sh):

```bash
sudo xcode-select -s /Applications/Xcode.app/Contents/Developer && sudo xcodebuild -license accept
brew install uv node
npm install -g @openai/codex && codex login
```

For Claude Code instead of Codex, run `npm install -g @anthropic-ai/claude-code && claude auth login`.

**Check:** `xcodebuild -version` prints a version, `node --version` prints v22.12 or newer, and `codex login status`
(or `claude auth status`) says you are logged in. uv downloads Python 3.11+ by itself if you don't have it.

## 2. Get the code

Clone it outside iCloud-synced folders such as Documents and Desktop, which can break code signing in step 5.

```bash
git clone https://github.com/bowenyu066/sparkie.git && cd sparkie
uv sync --frozen
npm --prefix frontend ci
[ -f .env ] || cp .env.example .env; chmod 600 .env
```

**Check:** `uv run --frozen sparkie doctor` runs and lists the keys, the SDK and the helper as `MISSING`, with the
fix next to each.

## 3. Create a Zoom app and download the SDK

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
[Zoom setup](zoom.md) has the details.

## 4. Add the keys

Fill in `OPENAI_API_KEY`, `DEEPGRAM_API_KEY` and `OPENROUTER_API_KEY` in `.env`. Everything else in
`.env.example` already holds the recommended setup, described in [configuration](configuration.md).

**Check:** `doctor` shows every line `OK` except `ZOOM_HELPER_BUILT`. It checks only that the keys are present, so a
wrong key shows up at the first join.

## 5. Build the Zoom helper

```bash
uv run --frozen python scripts/zoom-sanity.py build --platform macos
uv run --frozen python scripts/zoom-sanity.py check --platform macos
```

macOS asks whether **SparkieZoom** may use your Keychain: choose **Always Allow**, or every join asks again.
Build again whenever the SDK or `native/zoom-macos` changes.

**Check:** the second command prints `SDK_LOAD_CHECK_OK`, and `doctor` now shows every line `OK`.

## 6. Let the host allow recording

Sparkie hears the meeting through Zoom's raw recording, which needs the host's permission. On the host account, open
the [Zoom web portal](https://zoom.us/profile/setting?tab=recording) → **Settings → Recording**, turn on **Record to
computer files**, and under **Who can request host permission to record?** tick internal and external participants.
Leave **Auto approve** off if you want to approve each time.

## 7. Send Sparkie into a meeting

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
([details](zoom.md#3-which-meetings-it-can-join)). The launcher's two local services keep running after the
meeting, ready for the next one. [Running Sparkie](running.md) explains how to stop them, and covers the command
line, the scout's settings, the board, sessions without Zoom, and records. When something goes wrong, see
[troubleshooting](troubleshooting.md).
