"""Meeting links for the browser platforms; no network and no browser imports."""
from dataclasses import dataclass
import os
import re
from urllib.parse import parse_qs, urlsplit

PLATFORMS = ('meet', 'feishu', 'tencent')
MEET_CODE = re.compile(r'[a-z]{3}-?[a-z]{4}-?[a-z]{3}')
# Feishu (feishu.cn) and Lark (larksuite.com) are the same product on two sites.
FEISHU_HOSTS = ('feishu.cn', 'larksuite.com', 'larkoffice.com')


@dataclass(frozen=True)
class MeetingLink:
    platform: str
    code: str       # meeting code as people read it: abc-defg-hij, or nine digits
    url: str        # the page the helper opens
    passcode: str = ''


def _host_in(host, domains):
    return any(host == domain or host.endswith('.' + domain) for domain in domains)


def platform_of(text):
    """Which browser platform a pasted link belongs to, or None (a bare number stays with Zoom)."""
    text = (text or '').strip().lower()
    if not text:
        return None
    host = (urlsplit(text if '://' in text else 'https://' + text).hostname or '')
    if host == 'meet.google.com' or MEET_CODE.fullmatch(text):
        return 'meet'
    if host == 'meeting.tencent.com':
        return 'tencent'
    if _host_in(host, FEISHU_HOSTS):
        return 'feishu'
    return None


def parse_web_meeting(text, platform=None, environ=None):
    """A Google Meet, Tencent Meeting or Feishu/Lark link (or bare code, when the platform is given).

    Raises ValueError without echoing the input, which may carry a passcode."""
    environ = os.environ if environ is None else environ
    text = (text or '').strip()
    platform = platform or platform_of(text)
    if platform not in PLATFORMS:
        raise ValueError('Paste a Google Meet, Tencent Meeting or Feishu/Lark meeting link')
    link = urlsplit(text if '://' in text else 'https://' + text) if ('/' in text or '.' in text) else None
    if link is not None and link.scheme not in ('https', 'http'):
        raise ValueError('Not a meeting link')
    host = (link.hostname or '').lower() if link else ''
    if platform == 'tencent':
        if not link or host != 'meeting.tencent.com':
            raise ValueError('Paste a Tencent Meeting invitation link')
        found = re.fullmatch(r'/([a-z]+)/([a-zA-Z0-9_-]{4,128})/?', link.path)
        if not found or found[1] not in ('dw', 'dm'):
            raise ValueError('Expected a Tencent Meeting /dw/ or /dm/ invitation')
        code = found[2]
        return MeetingLink('tencent', code, f'https://meeting.tencent.com/{found[1]}/{code}',
                           (parse_qs(link.query).get('pwd') or [''])[0])
    if platform == 'meet':
        if link is not None and host != 'meet.google.com':
            raise ValueError('Not a Google Meet link')
        raw = (link.path.strip('/').split('/')[0] if link else text).lower()
        if not MEET_CODE.fullmatch(raw):
            raise ValueError('A Google Meet code looks like abc-defg-hij')
        letters = raw.replace('-', '')
        code = f'{letters[:3]}-{letters[3:7]}-{letters[7:]}'
        # hl=en keeps the page's words in English, which the join steps read.
        return MeetingLink('meet', code, f'https://meet.google.com/{code}?hl=en')
    if link is not None:
        if not _host_in(host, FEISHU_HOSTS):
            raise ValueError('Not a Feishu or Lark meeting link')
        found = re.search(r'/(?:j|w)/([0-9]{9})(?:/|$)', link.path)
        if not found:
            raise ValueError('The link does not contain a nine-digit meeting ID')
        code = found[1]
        passcode = (parse_qs(link.query).get('pwd') or [''])[0]
        site = 'larksuite.com' if _host_in(host, ('larksuite.com',)) else 'feishu.cn'
    else:
        code = re.sub(r'[\s-]', '', text)
        if not re.fullmatch(r'[0-9]{9}', code):
            raise ValueError('A Feishu meeting ID has nine digits')
        passcode = ''
        site = 'larksuite.com' if (environ.get('SPARKIE_FEISHU_SITE') or '').strip().lower() == 'lark' else 'feishu.cn'
    return MeetingLink('feishu', code, f'https://vc.{site}/j/{code}', passcode)
