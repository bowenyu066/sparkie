"""Command-line entry points for Realtime voice and meeting workspaces."""
import argparse
import asyncio
import os
import platform
import shutil
import subprocess
from pathlib import Path

from dotenv import load_dotenv
from .providers import ProviderError
from .voice_config import macos_tts_available, voice_configuration
from .zoom_config import selected_platform, sdk_path, sdk_present


ROOT = Path(__file__).resolve().parents[2]
LOGIN_STATUS = {"codex": ["codex", "login", "status"], "claude": ["claude", "auth", "status"]}
LOGIN_COMMAND = {"codex": "codex login", "claude": "claude auth login"}


def _run(command, timeout=15):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def _node_version():
    done = _run(["node", "--version"]) if shutil.which("node") else None
    try:
        return tuple(int(part) for part in (done.stdout or "").strip().lstrip("v").split(".")[:2])
    except (AttributeError, ValueError):
        return None


def _frontend_installed():
    return (ROOT / "frontend/node_modules/vite/bin/vite.js").is_file()


def _helper_built():
    from .zoom_macos import paths
    return paths(ROOT)[2].is_file()


def _needs_openrouter():
    fast = (os.getenv("SPARKIE_FAST_MODEL") or "jev").strip().lower() != "off"
    router = (os.getenv("SPARKIE_WAKE_ROUTER") or "").strip().lower()
    return fast or router == "openrouter"


def _backends():
    """The coding-agent CLIs this configuration starts: the workers' and, unless it is off, the scout's."""
    found = [os.getenv("SPARKIE_TASK_BACKEND") or "codex"]
    if (os.getenv("SPARKIE_SCOUT") or "off").strip().lower() != "off":
        scout = os.getenv("SPARKIE_SCOUT_BACKEND") or "codex"
        found.append("codex" if scout == "codex-exec" else scout)
    return list(dict.fromkeys(found))


def doctor():
    """Local checks only: no API is called and nothing joins Zoom. Each MISSING line says how to fix it."""
    try:
        provider, _, voice_keys = voice_configuration()
        target = selected_platform()
    except ValueError as error:
        print(str(error))
        return 1
    checks = {}

    def check(name, present, fix=""):
        checks[name] = bool(present)
        print(f"{'OK     ' if present else 'MISSING'} {name}" + ("" if present or not fix else f"  -> {fix}"))

    for key in voice_keys:
        check(key, os.getenv(key), "add it to .env")
    if _needs_openrouter():
        check("OPENROUTER_API_KEY", os.getenv("OPENROUTER_API_KEY"),
              "add it to .env, or set SPARKIE_FAST_MODEL=off for the slower checks without it")
    from .attendee_audio import meet_backend, zoom_backend
    try:
        managed_zoom = zoom_backend() == 'attendee'
        managed_meet = meet_backend() == 'attendee'
    except ValueError as exc:
        print(str(exc))
        return 1
    if managed_zoom or managed_meet:
        check('ATTENDEE_API_KEY', os.getenv('ATTENDEE_API_KEY'), 'configure the meeting bot project')
        check('SPARKIE_ATTENDEE_CALLBACK', os.getenv('SPARKIE_ATTENDEE_CALLBACK', '').startswith('wss://'),
              'configure the public WSS callback')
    for key in (() if managed_zoom else ("ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET")):
        check(key, os.getenv(key), "the Meeting SDK app's Client ID and Secret (docs/zoom.md)")
    if provider == "tinker":
        check("MACOS_TTS", macos_tts_available(), "Tinker voices need macOS speech synthesis")
    sdk = sdk_path(target)
    if managed_zoom:
        print("Zoom uses the managed meeting service.")
    elif target == "macos":
        named = os.getenv("ZOOM_MACOS_SDK_PATH") or os.getenv("ZOOM_SDK_PATH")
        check("ZOOM_SDK_FILES", sdk_present(target, sdk),
              "set ZOOM_MACOS_SDK_PATH in .env to the unzipped SDK folder that contains ZoomSDK/ZoomSDK.framework"
              + (f"; looked for {sdk / 'ZoomSDK/ZoomSDK.framework/Headers/ZoomSDK.h'}" if named else ""))
        mac = platform.system() == "Darwin"
        check("MACOS_HOST", mac, "the Zoom helper runs on macOS only")
        xcode = mac and shutil.which("xcodebuild") and getattr(_run(["xcodebuild", "-version"]), "returncode", 1) == 0
        check("XCODE_AVAILABLE", xcode, "install Xcode, open it once, then run "
              "sudo xcode-select -s /Applications/Xcode.app && sudo xcodebuild -license accept")
        check("ZOOM_HELPER_BUILT", _helper_built(),
              "uv run --frozen python scripts/zoom-sanity.py build --platform macos")
    else:
        check("ZOOM_SDK_FILES", sdk_present(target, sdk), f"ZOOM_SDK_PATH must contain h/ and libmeetingsdk.so; looked in {sdk}")
        docker = shutil.which("docker") and getattr(_run(["docker", "info"], 5), "returncode", 1) == 0
        check("DOCKER_RUNNING", docker, "start Docker")
    version = _node_version()
    check("NODE_22_12", version is not None and version >= (22, 12), "install Node.js 22.12 or newer")
    check("FRONTEND_INSTALLED", _frontend_installed(), "npm --prefix frontend ci")
    for backend in _backends():
        if backend == "off":
            continue
        if not shutil.which(backend):
            check(f"{backend.upper()}_CLI", False, f"install the {backend} CLI (docs/setup.md, step 1)")
        elif backend in LOGIN_STATUS:
            check(f"{backend.upper()}_LOGIN", getattr(_run(LOGIN_STATUS[backend]), "returncode", 1) == 0,
                  LOGIN_COMMAND[backend])
        else:
            check(f"{backend.upper()}_CLI", True)
    # Web meetings join through a browser page; not needed for Zoom, so never a failure here.
    from .web_audio import browser_ready
    ready, fix = browser_ready()
    print(f"{'OK     ' if ready else 'OPTIONAL'} WEB_MEETING_BROWSER" + ("" if ready else f"  -> {fix}"))
    if not managed_zoom:
        print(f"Zoom platform: {target}; host architecture: {platform.machine()}; the SDK must match it.")
    print("Local checks only: keys are not tried, and nothing joins Zoom.")
    return 0 if all(checks.values()) else 1


async def app(*, services_only=False):
    """The launcher: the workspace server and web front end (reused when already running), then
    join.html in the default browser, where a meeting number or link sends Sparkie in."""
    import webbrowser
    if not services_only and platform.system() == "Darwin":
        bundle = Path.home() / "Applications/Sparkie.app"
        if (bundle / "Contents/MacOS/Sparkie").is_file():
            import plistlib
            info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
            if info.get("LocalRoot") == str(ROOT) and info.get("CFBundleIdentifier") == "app.sparkie.meetings":
                return subprocess.run(["/usr/bin/open", str(bundle)]).returncode
    from .workspace_services import WorkspaceServices

    port = os.getenv("SPARKIE_WEB_PORT") or "5178"
    def report(kind, **fields):
        if kind == "workspace_services_failed":
            print(f"Could not start the local services ({fields.get('reason')}). {fields.get('hint', '')}")
    services = WorkspaceServices(Path(__file__).resolve().parents[2],
                                 os.getenv("SPARKIE_WORKSPACE_SERVER") or "127.0.0.1:8790", port, report)
    if not await services.ensure():
        return 1
    url = f"http://localhost:{port}/join.html"
    print(f"Sparkie launcher: {url}")
    if not services_only:
        webbrowser.open(url)
    return 0


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="Sparkie meeting assistant")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Check local configuration without calling APIs")
    sub.add_parser("devices", help="List microphone and speaker devices without recording")
    for name, seconds in (("local", 120), ("zoom", 600), ("desktop", 600)):
        voice = sub.add_parser(name, help=f"Start a {name} Realtime voice session")
        voice.add_argument("--language", choices=["en-US", "en", "zh-CN"],
                           default=os.getenv("DEEPGRAM_LANGUAGE") or "en-US")
        voice.add_argument("--seconds", type=int, default=seconds)
        voice.add_argument("--output", type=Path, default=Path("output") / name)
        voice.set_defaults(transport=name)
        if name == "zoom":
            voice.add_argument("--bot-check", action="store_true", help="check managed Zoom audio without AI")
        if name == "desktop":
            voice.add_argument("--check", action="store_true",
                               help="check both virtual devices for three seconds without models or recording")
        if name == "local":
            voice.add_argument("--input-device", default=os.getenv("SPARKIE_INPUT_DEVICE"))
            voice.add_argument("--output-device", default=os.getenv("SPARKIE_OUTPUT_DEVICE"))
            voice.add_argument("--echo-mode", choices=["speaker", "headphones"], default="speaker")
    for name, title in (("meet", "Google Meet"), ("feishu", "Feishu or Lark"), ("tencent", "Tencent Meeting")):
        web = sub.add_parser(name, help=f"Join a {title} meeting")
        web.add_argument("meeting", nargs="?", default=os.getenv("SPARKIE_MEETING_LINK"),
                         help=f"the {title} meeting link" + (" or code (abc-defg-hij)" if name == "meet" else " or nine-digit ID" if name == "feishu" else ""))
        web.add_argument("--language", choices=["en-US", "en", "zh-CN"],
                         default=os.getenv("DEEPGRAM_LANGUAGE") or "en-US")
        web.add_argument("--seconds", type=int, default=600)
        web.add_argument("--output", type=Path, default=Path("output") / name)
        mode = web.add_mutually_exclusive_group()
        if name in ("meet", "feishu"):
            mode.add_argument("--bot-check", action="store_true",
                              help="join and leave using Attendee audio (Meet) or official bot events (Feishu), without AI")
        mode.add_argument("--sign-in", action="store_true",
                         help="open a dedicated browser window to sign Sparkie in to an account, for meetings that turn guests away")
        web.set_defaults(transport=name)
    launcher = sub.add_parser("app", help="Start Sparkie meeting services")
    launcher.add_argument("--services-only", action="store_true", help="start services without opening a browser")
    workspace = sub.add_parser("workspace", help="Serve meeting workspaces over HTTP and WebSocket")
    workspace.add_argument("--host", default="127.0.0.1")
    workspace.add_argument("--port", type=int, default=8790)
    workspace.add_argument("--db", type=Path, default=Path("output/workspace.db"))
    workspace.add_argument("--worker", choices=["claude", "codex", "devin", "demo"],
                           default=os.getenv("SPARKIE_TASK_BACKEND") or "codex",
                           help="demo produces simulated artifacts without a model")
    args = parser.parse_args()
    if args.command == "doctor":
        raise SystemExit(doctor())
    if args.command == "devices":
        from .local_audio import list_devices
        raise SystemExit(list_devices())
    if args.command == "desktop":
        from . import desktop_audio
        print(f"Meeting app speaker = {desktop_audio.SPEAKER}, microphone = {desktop_audio.MICROPHONE}")
        try:
            args.input_device, args.output_device = desktop_audio.select_devices()
            args.echo_mode = "headphones"
            if args.check:
                raise SystemExit(asyncio.run(desktop_audio.check(args.input_device, args.output_device)))
        except (ProviderError, TimeoutError) as exc:
            parser.exit(1, (str(exc) or "Desktop audio check timed out") + "\n")
    if args.command == "app":
        raise SystemExit(asyncio.run(app(services_only=args.services_only)))
    if getattr(args, "sign_in", False):
        from .web_audio import sign_in
        raise SystemExit(sign_in(args.command))
    if getattr(args, "bot_check", False):
        from .bot_check import check as command
    elif args.command == "workspace":
        from .workspace_server import workspace_session as command
    else:
        if not 1 <= args.seconds <= 3600:
            parser.error("--seconds must be between 1 and 3600")
        from .realtime_session import run as command
    try:
        raise SystemExit(asyncio.run(command(args)))
    except (ProviderError, ValueError, TimeoutError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
