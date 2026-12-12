import './join.css';

const $ = id => document.getElementById(id);
const error = $('error');
// Sparkie is on its way in or still getting there: these refresh every second.
const ACTIVE = new Set(['starting', 'joining', 'waiting_for_host', 'waiting_room', 'waiting_for_you', 'recording', 'stopping']);
const el = (tag, className, text) => Object.assign(document.createElement(tag), className ? { className } : {}, text != null ? { textContent: text } : {});

async function api(path, body) {
  const response = await fetch('/api/zoom' + path, body === undefined ? { cache: 'no-store' } : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || 'Something went wrong.');
  return data;
}

const PLATFORMS = { meet: 'Google Meet', feishu: 'Feishu', tencent: 'Tencent Meeting' };
function spaced(number, platform) {
  if (PLATFORMS[platform]) return `${PLATFORMS[platform]} ${number}`;
  return number.length === 11 ? `${number.slice(0, 3)} ${number.slice(3, 7)} ${number.slice(7)}`
    : `${number.slice(0, 3)} ${number.slice(3, 6)} ${number.slice(6)}`;
}

function clock(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

function startedAt(ms) {
  return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
}

function renderAccount(account) {
  $('sign-in').hidden = account.signedIn || !account.configured;
  $('sign-out').hidden = !account.signedIn;
  $('paste').hidden = account.signedIn || !account.configured;
  $('account-name').textContent = account.signedIn ? `Zoom: ${account.name || 'signed in'}` : '';
}

function renderCounts(sessions) {
  const live = sessions.filter(s => s.stage === 'live').length;
  const coming = sessions.filter(s => ACTIVE.has(s.stage) && s.stage !== 'stopping').length;
  const parts = [];
  if (live) parts.push([live, 'in a meeting']);
  if (coming) parts.push([coming, 'joining']);
  $('counts').replaceChildren(...parts.flatMap(([n, text], i) => [
    ...(i ? [document.createTextNode(', ')] : []), el('b', null, String(n)), document.createTextNode(' ' + text)]));
}

function renderSessions(sessions) {
  renderCounts(sessions);
  const list = $('sessions');
  if (!sessions.length) {
    list.replaceChildren(el('li', 'empty', 'No meetings yet.'));
    return;
  }
  list.replaceChildren(...sessions.map(session => {
    const item = el('li', ACTIVE.has(session.stage) ? 'active' : session.stage);
    const time = el('span', 'm-time');
    time.dataset.started = session.startedAt;
    time.dataset.stage = session.stage;
    const actions = el('span', 'm-actions');
    if (session.boardUrl) {
      actions.append(Object.assign(el('a', null, 'Board'), { href: session.boardUrl, target: '_blank', rel: 'noopener' }));
    }
    if (!['ended', 'failed', 'stopping'].includes(session.stage)) {
      const leave = el('button', null, 'Leave');
      leave.type = 'button';
      leave.addEventListener('click', async () => {
        leave.disabled = true;
        try { await api('/stop', { id: session.id }); } catch (e) { error.textContent = e.message; }
        refresh();
      });
      actions.append(leave);
    }
    item.append(el('span', 'm-title', session.name || spaced(session.number, session.platform)), time, actions, el('span', 'm-state', session.label));
    const hint = session.error || session.hint;
    if (hint) item.append(el('span', 'm-hint', hint));
    return item;
  }));
  tick();
}

// Active and live meetings show how long Sparkie has been at it; finished ones, when they started.
function tick() {
  for (const time of document.querySelectorAll('.m-time')) {
    const started = Number(time.dataset.started);
    time.textContent = ['ended', 'failed'].includes(time.dataset.stage) ? startedAt(started) : clock(Date.now() - started);
  }
}
setInterval(tick, 1000);

let timer = null;
async function refresh() {
  clearTimeout(timer);
  try {
    const data = await api('/sessions');
    renderAccount(data.account);
    renderSessions(data.sessions);
    timer = setTimeout(refresh, data.sessions.some(s => ACTIVE.has(s.stage)) ? 1000 : 4000);
  } catch (e) {
    error.textContent = e.message;
    timer = setTimeout(refresh, 4000);
  }
}

$('join').addEventListener('submit', async event => {
  event.preventDefault();
  const form = new FormData(event.target);
  error.textContent = '';
  $('send').disabled = true;
  try {
    await api('/sessions', { meeting: form.get('meeting'), passcode: form.get('passcode') });
    event.target.reset();
  } catch (e) {
    error.textContent = e.message;
  } finally {
    $('send').disabled = false;
    refresh();
  }
});

$('paste-form').addEventListener('submit', async event => {
  event.preventDefault();
  error.textContent = '';
  try {
    await api('/callback', { url: new FormData(event.target).get('url') });
    event.target.reset();
  } catch (e) { error.textContent = e.message; }
  refresh();
});

$('sign-out').addEventListener('click', async () => {
  try { await api('/logout', {}); } catch (e) { error.textContent = e.message; }
  refresh();
});

const params = new URLSearchParams(location.search);
if (params.get('sign_in_error')) error.textContent = params.get('sign_in_error');
if (params.has('signed_in') || params.has('sign_in_error')) history.replaceState(null, '', '/join.html');
refresh();
