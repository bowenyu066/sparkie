# Zoom setup (macOS)

Sparkie joins Zoom through a small native macOS helper built on the Zoom Meeting SDK. The helper receives each
participant's audio as a separate stream, plays Sparkie's voice through a virtual microphone, and shows the board as
Sparkie's video or as a screen share. A Linux Docker build from an earlier version is described in
[zoom-linux.md](zoom-linux.md); it has not been used since September 2026.

## 1. Create a Meeting SDK app

1. In the Zoom App Marketplace, create a **User-managed General App** and enable **Features → Embed → Meeting SDK**.
2. Put its Meeting SDK Client ID and Secret in `.env` as `ZOOM_CLIENT_ID` and `ZOOM_CLIENT_SECRET`. These are not
   Server-to-Server OAuth credentials. An administrator may need to enable Zoom for developers and the SDK
   permissions on your account.

References: [SDK credentials](https://developers.zoom.us/docs/meeting-sdk/get-credentials/),
[SDK authentication](https://developers.zoom.us/docs/meeting-sdk/auth/),
[General App prerequisites](https://developers.zoom.us/docs/build-flow/create-oauth-apps/#prerequisites).

## 2. Build the native helper

You need an Apple Silicon Mac with Xcode and the Zoom Meeting SDK for macOS. The tested baseline is SDK
**7.1.5.84750** with **Xcode 26.2**. Download the SDK, extract it, and set `ZOOM_MACOS_SDK_PATH` to the folder that
contains `ZoomSDK/ZoomSDK.framework`. Then build once, and again whenever the SDK or `native/zoom-macos/main.m`
changes:

```bash
uv run --frozen python scripts/zoom-sanity.py build --platform macos
uv run --frozen python scripts/zoom-sanity.py check --platform macos   # loads the SDK, does not join
```

After a build, macOS asks for Keychain access for **SparkieZoom**; choose **Always Allow**, or every join will ask
again.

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

The host must admit Sparkie from the waiting room and allow its recording request, since Sparkie needs raw meeting
audio. Admission, raw-audio permission and sharing permission are separate, and Sparkie reports each one it is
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
