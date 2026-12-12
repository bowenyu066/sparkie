# Browser meetings

Paste a Meet, Feishu or Lark invitation into the local launcher, or run one of the commands below. Tencent Meeting support is experimental and requires a browser join option. A bare number in the launcher still selects the native Zoom receiver.

```sh
uv sync --frozen
uv run sparkie meet --sign-in
uv run sparkie feishu --sign-in
uv run sparkie app
```

Chrome is the default. To use Microsoft Edge on macOS, set `SPARKIE_WEB_BROWSER=msedge` in the local `.env` before signing in. The sign-in command opens a dedicated profile. Finish signing in and quit that dedicated instance. Closing a window on macOS can leave the process running. The profile is reused for later meetings until the site requests authentication again. One session can use each signed-in profile at a time. The account name may be visible to other participants.

Edge profiles live under `~/.sparkie/web-profiles/msedge/<platform>`. Chrome uses `.runtime/web-profiles/<platform>`. To change the base directory, set `SPARKIE_WEB_PROFILE_DIR` before signing in. Keep these directories private. Use separate test accounts when possible. Never point the helper at your everyday browser profile.

## Check a meeting without starting a model

Use a private test meeting. This check joins as a participant, waits for the audio bridge, sends 100 ms of silence, counts incoming mixed audio packets for two seconds and leaves. It does not transcribe or save audio. Packets can contain silence. Verify audible speech with a second participant separately.

```sh
uv run python scripts/web-meeting-check.py https://meet.google.com/abc-defg-hij
```

For meetings with a passcode, use the launcher's passcode field or set `SPARKIE_MEETING_LINK` in a private environment and omit the argument. The regular voice session uses the configured transcription, voice and task providers. Check permissions with the other participants first.

| CLI | Accepted input |
| --- | --- |
| `sparkie meet` | Meet link or code |
| `sparkie feishu` | Feishu or Lark /j/ or /w/ link, or nine digits. Set SPARKIE_FEISHU_SITE=lark for a Lark number. |
| `sparkie tencent` | Experimental meeting.tencent.com/dw/ or /dm/ link |

The browser helper supplies virtual devices and uses the same audio bridge as Zoom. Speaker labels depend on visible participant and speaking indicators. Browser controls can change, and some invitations require a desktop client. On Tencent Meeting, the helper checks the meeting details and More join methods menu. If it finds Join by Phone without a browser option, it stops before placing a call or launching a desktop client. This applies to that invitation and browser session. A signed-in account may see different options.

For a call that requires a native client, see [Desktop meeting audio on macOS](desktop-audio.md).

For an operator-managed Meet bot or an application-identity Feishu event check, see [Meeting bots](meeting-bots.md).
