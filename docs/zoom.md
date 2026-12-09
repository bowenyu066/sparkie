# Zoom setup (macOS)

Sparkie joins Zoom through a small native macOS helper built on the Zoom Meeting SDK. The helper receives each
participant's audio as a separate stream, plays Sparkie's voice through a virtual microphone, and shows the board as
Sparkie's video or as a screen share. A Linux Docker build from an earlier version is described in
[zoom-linux.md](zoom-linux.md); it has not been used since September 2026.

> [!NOTE]
> Zoom's own documentation says the Meeting SDK is "designed for human use cases" and does not support bots or AI
> notetakers, and points those to its Realtime Media Streams (RTMS). Sparkie is a research prototype that we used in
> meetings we hosted ourselves. Read Zoom's terms before using it in other meetings, and tell participants that an AI
> is listening.

## 1. Create a Meeting SDK app

1. Sign in to the [Zoom App Marketplace](https://marketplace.zoom.us/) with the account that will host your test
   meetings. You need to be the account's owner or admin, or have the Zoom for developers role; on a personal
   account you are the owner. A school or company account may need an administrator to grant this.
2. Build a new **General App**, and choose **User-managed** if asked. For meetings you host, Sparkie needs no
   scopes and no Local Test; if Zoom asks for an OAuth redirect URL, enter the one in section 3.
3. Under **Features → Embed**, turn on **Meeting SDK**.
4. Copy the Client ID and Client Secret from **Basic Information** into `.env` as `ZOOM_CLIENT_ID` and
   `ZOOM_CLIENT_SECRET`. These are the app's own credentials, not Server-to-Server OAuth credentials. Sparkie signs
   its join token with them on your machine.

References: [SDK credentials](https://developers.zoom.us/docs/meeting-sdk/get-credentials/),
[SDK authentication](https://developers.zoom.us/docs/meeting-sdk/auth/),
[General App prerequisites](https://developers.zoom.us/docs/build-flow/create-oauth-apps/#prerequisites).

## 2. Build the native helper

You need an Apple Silicon Mac with Xcode, opened once and with its license accepted
(`sudo xcodebuild -license accept`). The tested baseline is SDK **7.1.5.84750** with **Xcode 26.2**.

Download the SDK from the app's **Features → Embed → Meeting SDK** section: choose **macOS**, then **Download**. If
7.1.5 is no longer offered, take the oldest version listed and expect to rebuild after Zoom's next minimum-version
change. Unzip it outside the repository (a folder under iCloud Documents can break code signing), and set
`ZOOM_MACOS_SDK_PATH` in `.env` to the folder that directly contains `ZoomSDK/ZoomSDK.framework`. `sparkie doctor`
prints the exact file it expects when the path is wrong.

Then build once, and again whenever the SDK or `native/zoom-macos/main.m` changes:

```bash
uv run --frozen python scripts/zoom-sanity.py build --platform macos
uv run --frozen python scripts/zoom-sanity.py check --platform macos   # loads the SDK, does not join
```

After a build, macOS asks for Keychain access for **SparkieZoom**; choose **Always Allow**, or every join will ask
again. The check prints `SDK_LOAD_CHECK_OK` when the SDK loads. The build installs the helper under
`~/Library/Application Support/Sparkie/ZoomReceivers/`, outside the repository, and signs it ad hoc unless your
login keychain holds a code-signing certificate named **Sparkie Local Codesign** (or `SPARKIE_CODESIGN_IDENTITY`
names another one). With ad-hoc signing every rebuild counts as a new app, so the Keychain prompt comes back.

## 3. Which meetings it can join

Until Zoom approves the app through its Marketplace review, the app may join only meetings hosted by the account
that owns it, and other meetings fail with SDK error 63 (or 504). Start by hosting the test meeting from that
account.

Meetings hosted by other accounts also need an on-behalf (OBF) token from a participant who signed in to the app and
is already in the meeting. The launcher gets one for each join after **Sign in with Zoom**:

1. Give the app the `user:read:token` scope, and set its OAuth redirect URL and allow list to
   `https://127.0.0.1:5178/api/zoom/callback`. Zoom refuses `localhost` and plain-`http` addresses.
2. Put the same address in `.env` as `ZOOM_OAUTH_REDIRECT_URI`.
3. Click **Sign in with Zoom** in the launcher and authorize. The launcher serves plain HTTP, so the browser then
   shows a page that cannot load: copy its address and paste it under **Sign-in didn't return?**. The sign-in is
   kept in `.runtime/zoom-account.json` (mode 600) and refreshes itself.

## 4. In the meeting

Sparkie needs raw meeting audio, which Zoom treats as recording. The host account must allow it once: in the
[Zoom web portal](https://zoom.us/profile/setting?tab=recording), under **Settings → Recording**, turn on **Record
to computer files**, and under **Who can request host permission to record?** tick internal and external
participants ([Zoom's guide](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0063640)). If the
toggle is greyed out, an administrator has locked it. Meetings that admit only signed-in users can also refuse
Sparkie, which joins without a Zoom sign-in unless you use **Sign in with Zoom**.

In each meeting the host must admit Sparkie from the waiting room and allow its recording request. Admission, raw-audio permission and sharing permission are separate, and Sparkie reports each one it is
waiting for. Sparkie silences its own copy of the meeting audio, so running Zoom and Sparkie on one computer does not
play the meeting twice.

The board reaches the room as Sparkie's video by default (a virtual camera fed from a web view; the real camera is
never opened), so it stays visible while someone else shares. `SPARKIE_ZOOM_BOARD=share` sends it as a screen share
instead. A camera that does not start within about 18 s falls back to sharing; if that share cannot use the web view
directly, it captures the window and then needs macOS Screen Recording permission.

## Diagnostics

```bash
# Joins ZOOM_MEETING_ID (with ZOOM_MEETING_PASSWORD) and receives audio without any model calls
uv run --frozen python scripts/zoom-sanity.py start --platform macos
uv run --frozen python scripts/zoom-sanity.py logs --platform macos
uv run --frozen python scripts/zoom-sanity.py stop --platform macos

# Authentication only, from a separate Git-ignored config/zoom.local.json
python3 scripts/zoom_config.py init     # then fill in config/zoom.local.json
python3 scripts/zoom_config.py check
python3 scripts/zoom_config.py token    # writes a private SDK JWT to .runtime/zoom-sdk.jwt
python3 scripts/zoom_macos_auth.py --sdk /absolute/path/to/extracted-sdk   # add --join for a short join test
```

Do not run the receive-only probe alongside a live Sparkie session. Its log reports `ZOOM_AUDIO_FRAME_RECEIVED` once
meeting audio arrives. In a Sparkie session, wait for `listening_ready` in the session events: successful
authentication or an accepted join request does not prove admission or audio readiness.
