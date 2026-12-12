// zoom.us and zoom.com and their subdomains, as in zoom_config.parse_meeting (the SDK joins through zoom.us).
const ZOOM_HOSTS = /^(?:[\w-]+\.)*(?:zoom\.us|zoom\.com)$/i;
// The same rules as sparkie.zoom_config.parse_meeting: a meeting number or a Zoom invitation link.
export function parseMeeting(text) {
  text = String(text ?? '').trim();
  if (/^[\d\s-]+$/.test(text)) {
    const number = text.replace(/[\s-]/g, '');
    if (/^\d{9,11}$/.test(number)) return { number, passcode: null };
    throw new Error('A meeting number has 9 to 11 digits.');
  }
  let url;
  try { url = new URL(text.includes('://') ? text : 'https://' + text); } catch { url = null; }
  if (!url || !['https:', 'http:', 'zoommtg:', 'zoomus:'].includes(url.protocol) || !ZOOM_HOSTS.test(url.hostname)) {
    throw new Error('Paste a Zoom or Google Meet invitation, meeting link or code.');
  }
  if (url.pathname.startsWith('/my/')) throw new Error('Personal room links are not supported yet. Use the meeting number.');
  const found = url.pathname.match(/\/(?:j|w|s|wc(?:\/join)?)\/(\d{9,11})(?:\/|$)/);
  const confno = url.searchParams.get('confno');
  const number = found ? found[1] : (/^\d{9,11}$/.test(confno || '') ? confno : null);
  if (!number) throw new Error('That link has no meeting number in it.');
  return { number, passcode: url.searchParams.get('pwd') || null };
}

const MEET_CODE = /^[a-z]{3}-?[a-z]{4}-?[a-z]{3}$/;
// Feishu (feishu.cn) and Lark (larksuite.com) are one product on two sites.
const FEISHU_HOSTS = /^(?:[\w-]+\.)*(?:feishu\.cn|larksuite\.com|larkoffice\.com)$/i;
export const PLATFORM_NAMES = { zoom: 'Zoom', meet: 'Google Meet', feishu: 'Feishu', tencent: 'Tencent Meeting' };

// A Google Meet link or code, or a Feishu/Lark meeting link: the same rules as
// sparkie.web_meeting.links.parse_web_meeting. Null for anything else (Zoom's parser takes it).
export function parseWebMeeting(text) {
  text = String(text ?? '').trim();
  const lower = text.toLowerCase();
  let url = null;
  if (/[/.]/.test(text)) {
    try { url = new URL(text.includes('://') ? text : 'https://' + text); } catch { url = null; }
  }
  const host = url?.hostname.toLowerCase() || '';
  if (host === 'meet.google.com' || MEET_CODE.test(lower)) {
    if (url && !['https:', 'http:'].includes(url.protocol)) throw new Error('That is not a meeting link.');
    const raw = url ? url.pathname.replace(/^\/+/, '').split('/')[0].toLowerCase() : lower;
    if (!MEET_CODE.test(raw)) throw new Error('A Google Meet code looks like abc-defg-hij.');
    const letters = raw.replaceAll('-', '');
    const code = `${letters.slice(0, 3)}-${letters.slice(3, 7)}-${letters.slice(7)}`;
    return { platform: 'meet', number: code, passcode: null, link: `https://meet.google.com/${code}` };
  }
  if (host === 'meeting.tencent.com') {
    const match = url.pathname.match(/^\/(dw|dm)\/([a-zA-Z0-9_-]{4,128})\/?$/);
    if (!match || !['https:', 'http:'].includes(url.protocol)) throw new Error('Paste a Tencent Meeting /dw/ or /dm/ link.');
    return { platform: 'tencent', number: match[2], passcode: url.searchParams.get('pwd') || null,
      link: `https://meeting.tencent.com/${match[1]}/${match[2]}` };
  }
  if (url && FEISHU_HOSTS.test(host)) {
    if (!['https:', 'http:'].includes(url.protocol)) throw new Error('That is not a meeting link.');
    const found = url.pathname.match(/\/(?:j|w)\/(\d{9})(?:\/|$)/);
    if (!found) throw new Error('That Feishu link has no nine-digit meeting ID in it.');
    const site = /(?:^|\.)larksuite\.com$/.test(host) ? 'larksuite.com' : 'feishu.cn';
    return { platform: 'feishu', number: found[1], passcode: url.searchParams.get('pwd') || null,
      link: `https://vc.${site}/j/${found[1]}` };
  }
  return null;
}

// Extract only a recognized meeting target. Never retain the text of the invitation.
export function parseInvitation(input) {
  const text = String(input ?? '').trim();
  const targets = new Map();
  for (const match of text.matchAll(/(?:^|[\s(<【（：])((?:https?|zoommtg|zoomus):\/\/[^\s<>"【】（）。，]+)/gi)) {
    const link = match[1].replace(/[),.;\]>]+$/, '');
    let target;
    try {
      target = parseWebMeeting(link) || { platform: 'zoom', ...parseMeeting(link) };
    } catch { continue; }
    const key = target.platform + '/' + target.number;
    if (!targets.get(key)?.passcode) targets.set(key, target);
  }
  if (targets.size > 1) throw new Error('There are multiple meetings here. Paste just one invitation.');
  let target = targets.values().next().value;
  if (!target) {
    const labelled = text.match(/(?:^|\n)\s*(?:meeting\s*id|会议号|会议\s*ID)\s*[:：]\s*([0-9 -]+)\s*(?:\n|$)/i);
    const raw = labelled && /\bzoom\b/i.test(text) ? labelled[1] : text;
    target = parseWebMeeting(raw) || { platform: 'zoom', ...parseMeeting(raw) };
  }
  if (target.platform === 'zoom' && !target.passcode) {
    target.passcode = text.match(/(?:^|\n)\s*(?:passcode|password|会议密码|密码)\s*[:：]\s*(\S{1,64})\s*(?:\n|$)/i)?.[1] || null;
  }
  return target;
}
