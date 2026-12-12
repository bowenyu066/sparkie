# Desktop meeting audio on macOS

This mode connects Sparkie to a call you join in Tencent Meeting or another desktop app with separate speaker and microphone settings. The client manages login, admission, mute and leaving. Sparkie receives a single mix. It cannot identify participants, manage the roster or share the board through this route.

Install the two [BlackHole](https://github.com/ExistentialAudio/BlackHole) loopback drivers with `brew install --cask blackhole-2ch blackhole-16ch`. Check `uv run sparkie devices` after installation. If the devices are missing, restart macOS when convenient and check again.

Before connecting any meeting client to BlackHole, run `uv run python scripts/desktop-loopback-check.py --offline`. It sends two short tones to the virtual devices and checks each return path for the expected tone and leakage from the other path. Never run this while a meeting uses those devices.

Keep system defaults on your usual devices. Set these two devices **only in the conference client**.

| Client setting | Device | Sparkie |
| --- | --- | --- |
| Speaker | BlackHole 16ch | Receives the room |
| Microphone | BlackHole 2ch | Sends replies |

Join a private test room muted, with video off. Use another device with headphones to listen. A signed-in account may appear under your real name. Do not route any other app through these virtual devices.

Run `uv run sparkie desktop --check` while the other participant speaks. This opens both virtual devices for three seconds, sends silence and reports the input peak. No model is called and no audio file is saved. A nonzero peak indicates input activity. Confirm outbound speech separately with a listener.

For a voice session with participant consent, verify the selected microphone again, unmute it and run `uv run sparkie desktop --language zh-CN --seconds 600`. This uses the configured voice, transcription and task services. Muting the client stops the room hearing Sparkie but does not stop capture. Stop Sparkie when the call ends, leave in the client and restore the client's previous devices.
