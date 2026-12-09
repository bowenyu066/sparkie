# Configuration

Copy .env.example to .env only if no local configuration exists. Exported variables take precedence. Install dependencies with uv sync --frozen and npm --prefix frontend ci.

| Setting | Purpose |
| --- | --- |
| OPENAI_API_KEY / OPENAI_REALTIME_MODEL | Foreground voice; default gpt-realtime-2.1 |
| SPARKIE_STT / OPENAI_STT_MODEL | Human transcripts: openai (default, gpt-4o-mini-transcribe) or deepgram |
| DEEPGRAM_API_KEY / DEEPGRAM_MODEL | Deepgram transcripts when selected; default nova-3 |
| DEEPGRAM_LANGUAGE | Default CLI transcription language; en-US recommended |
| SPARKIE_TASK_BACKEND | codex (default), claude or devin; each reuses its CLI login |
| CODEX_MODEL / CODEX_REASONING_EFFORT | Codex worker; default gpt-6.2-sol at medium |
| DEVIN_MODEL | Devin worker model; default swe-1-6-fast |
| SPARKIE_WAKE_ROUTER / SPARKIE_WAKE_MODEL | Zoom wake routing: openrouter (GPT-6 Luna, needs OPENROUTER_API_KEY), devin or local rules |
| SPARKIE_SCOUT / SPARKIE_SCOUT_BACKEND / SPARKIE_SCOUT_INITIATIVE | Background scout: off, shadow or work; codex backend; quiet, limited or full |
| ZOOM_OAUTH_REDIRECT_URI | Launcher's Zoom sign-in return address; see [Zoom authorization](zoom-setup.md) |
| SPARKIE_TURN_DETECTION | Zoom turn completion with SPARKIE_STT=deepgram: semantic_vad, deepgram, or fast (a finished sentence ends after 0.3 s of silence, and the wake check runs early on the words so far) |
| SPARKIE_ZOOM_MAX_STT_STREAMS | Participant stream bound, including finalization; 1–64 |
| SPARKIE_WORKSPACE_SERVER | Workspace address; default 127.0.0.1:8790 |
| SPARKIE_WEB_PORT | Frontend and Zoom share-page port; default 5178 |
| SPARKIE_INPUT_DEVICE / SPARKIE_OUTPUT_DEVICE | Native local audio device index or name |

Authenticate the selected CLI separately. Semantic wake routing calls OpenRouter directly; Devin is needed only with SPARKIE_WAKE_ROUTER=devin or SPARKIE_TASK_BACKEND=devin. Semantic turn detection adds a Realtime detector per active human speaker and incurs API usage.

Zoom requires Meeting SDK Client ID/Secret, a meeting number (typed in the launcher, or ZOOM_MEETING_ID for the command line), the downloaded SDK and host admission/raw-audio permission. Set ZOOM_PLATFORM to macos or linux and configure ZOOM_MACOS_SDK_PATH or ZOOM_SDK_PATH. Do not substitute Server-to-Server OAuth credentials. See [authorization](zoom-setup.md).

~~~bash
chmod 600 .env
uv run --frozen sparkie doctor
uv run --frozen sparkie devices
~~~

Doctor checks presence of keys, the selected task CLI, SDK files and platform prerequisites without printing secrets. It does not authenticate or prove meeting access. Devices lists native devices without recording. Keep keys, SDK binaries and session data out of Git. The workspace server has no user authentication; bind to loopback unless trusted LAN access is needed.
