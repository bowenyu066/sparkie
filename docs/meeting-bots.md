# Meeting bots

## Google Meet voice

The launcher accepts the same Meet URL with either backend. The default browser route keeps its existing profile. Selecting Attendee sends the meeting URL and audio through the configured service. Check participant consent and provider terms first. The service receives mixed meeting audio and Sparkie's voice. Sparkie requests no Attendee recording or transcription. A normal Sparkie session still uses its configured AI services and transcript storage.

The operator configures an [Attendee project](https://docs.attendee.dev/guides/realtimeaudio) once. Set the following in the server environment, keeping secrets out of web clients.

```dotenv
ATTENDEE_API_KEY=replace-with-project-key
SPARKIE_ATTENDEE_CALLBACK=wss://audio.example.org/meet
SPARKIE_ATTENDEE_PORT=8792
SPARKIE_ATTENDEE_LOGIN=guest
```

Forward only the callback prefix to the loopback listener. For example, a Caddy site can preserve the complete path with this rule.

```
audio.example.org {
    reverse_proxy /meet/* 127.0.0.1:8792
}
```

The callback path contains a random session secret. Disable request-path logging and keep the workspace and launcher private. One worker handles one meeting at a time per port. For simultaneous meetings, assign separate workers with distinct port and callback prefix pairs. Each connection must also send the bot ID returned by the create request. Attendee sends 24 kHz mono PCM16 and receives paced audio at the same rate. The adapter estimates playback from bytes sent. It cannot retract audio already sent or verify remote audibility. This version has no participant tracks, board sharing or reconnect.

With a dedicated [project login](https://docs.attendee.dev/guides/signedinbots), set SPARKIE_ATTENDEE_LOGIN to only_if_required for guest-first admission or always for signed-in entry. Meet may display the account name and require host approval. The browser profile stays local. A failed request never triggers a second join through another identity.

Run the following with an active private meeting link instead of the example. This check explicitly selects Attendee, even before switching the launcher. It creates a visible bot, waits up to two minutes for the first audio packet, sends silence, counts samples and requests leave. It may incur service charges.

```sh
uv run sparkie meet https://meet.google.com/abc-defg-hij --bot-check
```

After verifying the callback, set SPARKIE_MEET_BACKEND=attendee and restart the launcher. Paste a Meet link as usual. To switch back set SPARKIE_MEET_BACKEND=browser. If a create request times out or a leave fails, check the provider dashboard before retrying. The provider runtime limit is the session duration plus 150 seconds.

## Mainland Feishu application probe

Use a Feishu app with the bot capability and vc:meeting.bot.join:write. The host must allow bot attendance. The [official join operation](https://github.com/larksuite/cli/blob/main/skills/lark-meeting/references/lark-vc-agent-meeting-join.md) makes the bot visible. The check requests up to 20 events and prints only their count. It uses the returned long meeting ID for events and leave. An empty page verifies the request only. There is no speech input or output in this probe. The launcher retains its browser voice route.

Use an existing app by configuring SPARKIE_FEISHU_APP_ID and SPARKIE_FEISHU_APP_SECRET together on the server. Alternatively install @larksuite/cli and configure an isolated app once. Skip initialization if already configured.

```sh
export LARKSUITE_CLI_CONFIG_DIR="$HOME/.sparkie/feishu-cli"
lark-cli config init --new --brand feishu
lark-cli auth status --verify
```

The probe checks ~/.sparkie/bin/lark-cli before PATH. The CLI retains its own credentials. A ready bot identity confirms local configuration only. If policy denies access (21001), consult the organization administrator. For 121003 check meeting status, permissions, password and admission. If the join response lacks a long ID or the connection fails during admission, check the roster and remove a remaining bot before retrying.

```sh
uv run sparkie feishu https://vc.feishu.cn/j/123456789 --bot-check
```

For a password-protected meeting put the full invitation URL in SPARKIE_MEETING_LINK privately and omit the positional argument.

## Managed Zoom

Set SPARKIE_ZOOM_BACKEND=attendee to use the native Zoom bot through the same audio callback. For external calls that require authorization, connect [Zoom OAuth in Attendee](https://docs.attendee.dev/guides/zoom/zoomoauth) and set SPARKIE_ATTENDEE_ZOOM_USER_ID to the connected user ID. The authorized user may need to be in the meeting. Host admission and audio permissions still apply. See [Mac app](mac-app.md) for the private server configuration.
