# Sparkie for Mac

Open Sparkie from Applications or the menu bar. Paste a Zoom or Google Meet invitation and press ⌘Return. Confirm that everyone consents before joining. The host may need to admit the participant. Zoom also asks the host for recording permission to deliver audio. Declining ends the join attempt.

If the service disconnects, the window checks for the existing session automatically. Use retry after a failure. Restarting the service clears its in-memory invitation. Paste the invitation again if a passcode is needed. Closing the window keeps the menu bar available. Use the leave control to stop a session.

## Local build

On Apple Silicon with macOS 14 or later and the Xcode toolchain, complete the local setup in the [README](../README.md), then run:

```sh
uv run --frozen python scripts/build-mac-app.py --install
open ~/Applications/Sparkie.app
```

This build starts services from this checkout. Rebuild after moving the checkout. Native Zoom uses the local SDK. Browser Meet reuses the [dedicated browser profile](web-meetings.md). The host sees that account's display name and may see a bot warning.

## Private hosted build

One owner per isolated server, one bot at a time. The client needs no local SDK or browser profile. Configure the [Attendee project and WSS callback](meeting-bots.md) on the server. Install the Python and frontend dependencies there. Export the following in the service environment:

- Set SPARKIE_HOST_ORIGIN to the exact HTTPS origin, for example https://control.example.org without a trailing slash.
- Generate SPARKIE_HOST_PASSWORD with `openssl rand -hex 32`. Anyone with this key can control the owner's sessions.
- Set OPENAI_API_KEY, ATTENDEE_API_KEY and SPARKIE_ATTENDEE_CALLBACK. For a managed Google login, configure the provider account and set SPARKIE_ATTENDEE_LOGIN to only_if_required.
- For Zoom meetings requiring authorization, configure SPARKIE_ATTENDEE_ZOOM_USER_ID on the server.

Run `node frontend/meeting-host.mjs`. Proxy the control origin to 127.0.0.1:8794 preserving Host. Route the audio callback separately to 127.0.0.1:8792. Disable request body, authorization and callback path logging. Keep the workspace and Vite ports private. The hosted control API provides sessions, retry and stop. Local workspace tools and the board are unavailable in this mode.

Build on the Mac with `uv run --frozen python scripts/build-mac-app.py --origin https://control.example.org` using the actual service origin. The output is build/hosted/Sparkie.app. Enter the owner's key once to save it in Keychain. The build script uses ad hoc signing. Public distribution still requires signing and notarization.

## Private Mac server on Tailscale

For one owner with a signed-in Mac, Zoom SDK, Zoom OAuth and a dedicated Meet profile, the Mac can run the meetings for another client. The host must stay awake and logged in. Meeting invitations and audio stay on the native Zoom and browser Meet routes. Normal sessions still send data to the configured AI providers. The host saves session output locally. Anyone with the pairing key and network access can use these identities, so keep the key private.

With Tailscale HTTPS enabled, first check that 8443 is free and Funnel is disabled on that port. Use the Mac's actual tailnet DNS name.

```sh
origin=https://your-mac.your-tailnet.ts.net:8443
key="$HOME/Library/Application Support/Sparkie/MeetingHost/access"
.venv/bin/python scripts/install-mac-host.py "$origin"
.venv/bin/python scripts/check-meeting-host.py "$origin" --key-file "$key" --loopback-port 8794
tailscale serve --bg --https=8443 http://127.0.0.1:8794
.venv/bin/python scripts/check-meeting-host.py "$origin" --key-file "$key"
.venv/bin/python scripts/build-mac-app.py --origin "$origin" --install
```

The private client is installed in ~/Applications/Sparkie Private. It reads the local key only for the origin configured by the host's LaunchAgent. On another authorized Mac, enter the key once. Use one launcher at a time to avoid competing for the same account. Rebuild after changing the server origin. The LaunchAgent runs from this checkout at login. Restart it after server changes when no meeting is active.

To remove this route and stop automatic startup, run the following on the host. The pairing key stays in Application Support.

```sh
tailscale serve --https=8443 off
launchctl bootout gui/$(id -u)/app.sparkie.meeting-host
mv "$HOME/Library/LaunchAgents/app.sparkie.meeting-host.plist" "$HOME/Library/Application Support/Sparkie/MeetingHost/disabled.plist"
```
