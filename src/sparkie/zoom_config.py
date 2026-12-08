"""Shared configuration for the two receive-only Zoom probes (no SDK imports)."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit


def selected_platform(environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get("ZOOM_PLATFORM") or "linux"
    if value not in {"linux", "macos"}:
        raise ValueError("ZOOM_PLATFORM must be linux or macos")
    return value


def sdk_path(target, environ=None):
    environ = os.environ if environ is None else environ
    # An explicit macOS path lets testers keep their Linux configuration intact.
    value = (environ.get("ZOOM_MACOS_SDK_PATH") if target == "macos" else None)
    return Path(value or environ.get("ZOOM_SDK_PATH") or ".runtime/missing-sdk").expanduser().resolve()


def sdk_present(target, path):
    if target == "macos":
        return (path / "ZoomSDK/ZoomSDK.framework/Headers/ZoomSDK.h").is_file()
    return (path / "h").is_dir() and (path / "libmeetingsdk.so").is_file()


def parse_meeting(text):
    """A meeting number, or a Zoom join link, as people copy it from an invitation.

    Returns (meeting number, passcode carried by the link or None). A link's pwd is Zoom's encoded
    passcode; it is only tried when no passcode was typed. Raises ValueError without echoing the input.
    """
    text = (text or '').strip()
    link = None
    lower = text.lower()
    if '://' in text or lower.startswith(('zoom.us/', 'zoom.com/')) or '.zoom.us/' in lower or '.zoom.com/' in lower:
        link = urlsplit(text if '://' in text else 'https://' + text)
        host = (link.hostname or '').lower()
        # zoom.us and zoom.com and their subdomains (company vanity domains); the SDK joins through
        # zoom.us, so ZoomGov meetings are not accepted.
        if link.scheme not in ('https', 'http', 'zoommtg', 'zoomus') or not any(
                host == domain or host.endswith('.' + domain) for domain in ('zoom.us', 'zoom.com')):
            raise ValueError('Not a Zoom meeting link')
        if re.match(r'/my/', link.path):
            raise ValueError('Personal room links are not supported; use the meeting number')
        query = parse_qs(link.query)
        found = re.search(r'/(?:j|w|s|wc(?:/join)?)/([0-9]{9,11})(?:/|$)', link.path) or (
            re.fullmatch(r'[0-9]{9,11}', (query.get('confno') or [''])[0]))
        if not found:
            raise ValueError('The link does not contain a meeting number')
        number = found[1] if found.re.groups else found[0]
        passcode = (query.get('pwd') or [None])[0]
        return number, passcode or None
    number = re.sub(r'[\s-]', '', text)
    if not re.fullmatch(r'[0-9]{9,11}', number):
        raise ValueError('ZOOM_MEETING_ID must be a 9–11 digit meeting number or a Zoom join link')
    return number, None


def meeting_config(environ=None, now=None):
    """The native receiver's join settings. The passcode is optional (meetings without one), and
    ZOOM_OBF_TOKEN, when set, lets Sparkie join a meeting hosted outside the SDK app's own account
    on behalf of a signed-in participant (Zoom requires it there since 2 March 2026)."""
    environ = os.environ if environ is None else environ
    required = ["ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET", "ZOOM_MEETING_ID"]
    if missing := [key for key in required if not environ.get(key)]:
        raise ValueError("Missing: " + ", ".join(missing))
    number, link_passcode = parse_meeting(environ["ZOOM_MEETING_ID"])
    issued = int(time.time() if now is None else now) - 30
    payload = {"appKey": environ["ZOOM_CLIENT_ID"], "iat": issued,
               "exp": issued + 3600, "tokenExp": issued + 3600, "mn": number, "role": 0}
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")
    body = b".".join(encode(json.dumps(x, separators=(",", ":")).encode())
                     for x in ({"alg": "HS256", "typ": "JWT"}, payload))
    token = (body + b"." + encode(hmac.new(environ["ZOOM_CLIENT_SECRET"].encode(), body, hashlib.sha256).digest())).decode()
    config = {"meeting_number": number, "token": token,
              "meeting_password": (environ.get("ZOOM_MEETING_PASSWORD") or "").strip() or link_passcode or "",
              "display_name": (environ.get("SPARKIE_DISPLAY_NAME") or "").strip()[:64] or "Sparkie"}
    if (on_behalf := (environ.get("ZOOM_OBF_TOKEN") or "").strip()):
        config["on_behalf_token"] = on_behalf
    return config


def private_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(text)
