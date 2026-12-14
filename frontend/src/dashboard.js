// Meeting board that Sparkie shares in Zoom. The view is a pure function of a state built from
// compact events (see src/sparkie/board.py). Live mode (?workspace_id=&server=) follows a running
// session through the workspace server; replay mode (?replay=) plays a recorded meeting.
// A report Sparkie presents (present_artifact) takes the run sheet's place until it is hidden.
import { renderContent, blobUrls } from './report.js';
{
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const mmss = ms => { const s = Math.max(0, Math.floor(ms / 1000)); return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`; };
const dur = ms => { const s = Math.max(0, Math.round(ms / 1000)); return s < 60 ? `${s} s` : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
const ago = ms => ms < 60000 ? 'just now' : `${Math.floor(ms / 60000)} min ago`;
// A worker's report often opens with its own label ("Short answer:"); the board shows the content.
// Long local file paths become their file name, which is all the room needs.
const plain = s => String(s || '').replace(/^[^,.:：，。\n]{1,16}[:：]\s*/, '').replace(/(?:\/[^\s/]+)+\/([^\s/]+?)(?=[.,;)]?(?:\s|$))/g, '$1');
const RIPE_MS = 60000;  // limited initiative: a need open this long may get unrequested research
const CHARS_PER_S = 15;  // roughly how fast Sparkie's voice gets through English text
const CAMERA = new URLSearchParams(location.search).get('view') === 'camera';
const ROWS = CAMERA ? 2 : 3;
if (CAMERA) document.body.classList.add('camera');
const STATUS_CLASS = {failed: 'failed', cancelled: 'cancelled'};

const ACTS = {WebSearch: 'search', WebFetch: 'read', Read: 'read', Grep: 'read', Glob: 'read', Write: 'write', Edit: 'write',
  NotebookEdit: 'write', Bash: 'run', ToolSearch: 'run', 'sparkie-interim': 'write',
  // Codex worker item types
  webSearch: 'search', commandExecution: 'run', fileChange: 'write', mcpToolCall: 'run', dynamicToolCall: 'run',
  imageView: 'read'};
const ACT_LABEL = {search: 'Searching the web', read: 'Reading sources', write: 'Writing', run: 'Working', wait: 'Queued'};

function fresh() {
  return {t: 0, i: 0, people: null, talk: {}, think: null, asker: null, lastSpeaker: null, said: [], last: {}, items: new Map(), tasks: new Map(), report: null};
}

function apply(S, ev) {
  const [kind, t] = ev;
  S.t = t;
  if (kind === 'people') S.people = ev[2];
  else if (kind === 'talk') S.talk[ev[2]] = !!ev[3];
  else if (kind === 'line') { S.last[ev[2]] = ev[3]; S.lastSpeaker = ev[2]; }
  else if (kind === 'think') { S.think = t; S.asker = S.lastSpeaker; }
  else if (kind === 'say') { S.said.push({t, text: ev[2], to: ev[3], quote: ev[3] ? S.last[ev[3]] : ''}); S.think = null; }
  else if (kind === 'report') S.report = ev[2];  // a replay carries the report itself; null takes it down
  else if (kind === 'item') S.items.set(ev[2].id, {...ev[2], seen: S.items.get(ev[2].id)?.seen ?? t});
  else if (kind === 'task') {
    const k = ev[2];
    const tk = S.tasks.get(k.id) || {id: k.id, start: t, end: null, reports: [], revised: null};
    const p = k.progress || '';
    if (/sent an interim|provisional|told the room/i.test(p) && !(t - (tk.reports.at(-1) ?? -1e9) < 8000)) tk.reports.push(t);
    if (/Update sent|revised request/i.test(p)) tk.revised = t;
    if (['completed', 'failed', 'cancelled'].includes(k.status) && tk.end == null) tk.end = t;
    const {status, title, progress, model, revision, interims, cost} = k;  // only the board's own fields
    S.tasks.set(k.id, {...tk, status, title, progress, model, revision, interims, cost,
                       act: status === 'queued' ? 'wait' : ACTS[k.act] || 'run'});
  }
}

// Typeface trial: ?font=atkinson | franklin | plex swaps the face so options can be compared on the real board.
const FONTS = {atkinson: 'Atkinson Hyperlegible Next', franklin: 'Libre Franklin', plex: 'IBM Plex Sans'};
const trial = FONTS[new URLSearchParams(location.search).get('font')];
if (trial) {
  $('font-link').href = `https://fonts.googleapis.com/css2?family=${trial.replaceAll(' ', '+')}:wght@400;500;600&display=swap`;
  document.documentElement.style.setProperty('--font', `"${trial}","PingFang SC","Hiragino Sans GB",system-ui,sans-serif`);
}

let data = null, S = fresh(), now = 0, playing = false, speed = 4, people = [];
let sound = null;  // a replay's recording, when its file names one: the board then follows the recording's clock

function seek(to) {
  if (to < S.t) S = fresh();
  const ev = data.events;
  while (S.i < ev.length && ev[S.i][1] <= to) {
    try { apply(S, ev[S.i]); } catch (err) { console.warn('board event skipped', ev[S.i], err); }
    S.i++;
  }
  now = to;
}

function voiceState() {
  const s = S.said.at(-1);
  const length = s ? Math.min(25000, Math.max(2000, s.text.length / CHARS_PER_S * 1000)) : 0;
  if (s && now < s.t + length) return {mode: 'speak', s, shown: Math.ceil(s.text.length * (now - s.t) / length)};
  if (S.think != null && now - S.think < 10000) return {mode: 'think', s};
  return {mode: 'listen', s};
}

// The job an unprompted line most likely reports on: the one that reported or finished last before it.
function reportedTask(t) {
  let best = null, at = -1;
  for (const tk of S.tasks.values()) for (const m of [...tk.reports, tk.end ?? -1]) if (m <= t && m > at) { at = m; best = tk; }
  return best?.title || 'background work';
}

function renderTop(v) {
  $('clock').textContent = mmss(now);
  $('people').innerHTML = [...(S.people || people)].sort((a, b) => b.self - a.self).map(p => {
    const talk = p.self ? v.mode === 'speak' : S.talk[p.id];
    return `<li class="${p.self ? 'me' : ''} ${talk ? 'talk' : ''}">${esc(p.name)}</li>`;
  }).join('');
}

function renderVoice(v) {
  document.querySelector('.voice').dataset.mode = v.mode;
  const s = v.s, cap = $('caption');
  if (s) {
    cap.classList.toggle('long', s.text.length > 200 && s.text.length <= 300);
    cap.classList.toggle('longer', s.text.length > 300);
    const cut = v.mode === 'speak' ? v.shown : s.text.length;
    cap.innerHTML = `${esc(s.text.slice(0, cut))}<span class="rest">${esc(s.text.slice(cut))}</span>`;
    $('earlier').innerHTML = S.said.slice(-3, -1).reverse().map(e =>
      `<li><time>${esc(ago(now - e.t))}</time><p>${esc(e.text)}</p></li>`).join('');
  } else {
    cap.classList.remove('long', 'longer');
    cap.innerHTML = '<span class="idle">Say “Sparkie” to ask for something. Everything it says will be written here.</span>';
    $('earlier').innerHTML = '';
  }
  cap.classList.toggle('stale', v.mode === 'think');  // the answer on screen belongs to the last question
  if (v.mode === 'think') {
    $('context').innerHTML = S.asker ? `Thinking about <b>${esc(S.asker)}</b>’s question` : 'Thinking';
    $('quote').textContent = S.asker && S.last[S.asker] ? `“${S.last[S.asker]}”` : '';
    return;
  }
  if (!s) { $('context').textContent = ''; $('quote').textContent = ''; return; }
  const whom = `<b>${esc(s.to || reportedTask(s.t))}</b>`;
  $('context').innerHTML = v.mode === 'speak' ? (s.to ? `Answering ${whom}` : `Reporting back on ${whom}`)
    : (s.to ? `Answered ${whom} ${ago(now - s.t)}` : `Reported back on ${whom} ${ago(now - s.t)}`);
  $('quote').textContent = s.to && s.quote ? `“${s.quote}”` : '';
}

function describe({it, tk}) {
  const who = it.origin === 'noticed' ? '<span class="noticed">Noticed by Sparkie</span>' : `Asked by ${esc(it.speaker || 'someone')}`;
  const status = tk.status === 'running' ? (tk.revised != null && now - tk.revised < 20000 ? 'Revising' : ACT_LABEL[tk.act] || 'Working')
    : {queued: 'Queued', completed: 'Done', failed: 'Failed', cancelled: 'Cancelled'}[tk.status] || tk.status;
  const time = tk.end ? `${tk.status === 'completed' ? 'took ' : ''}${dur(tk.end - tk.start)}` : dur(now - tk.start);
  return {who, status, time, title: it.task.title || it.content};
}

// The job with the latest news gets the large slot: its full result or report, and its own timeline.
function focusHtml(job) {
  const {it, tk} = job, d = describe(job);
  const elapsed = (tk.end ?? now) - tk.start;
  const scale = tk.end ? Math.max(elapsed, 1) : Math.max(90000, elapsed * 1.15);
  const pct = ms => (Math.min(1, ms / scale) * 100).toFixed(2) + '%';
  const ticks = tk.reports.map(t => `<i class="tick" style="left:${pct(t - tk.start)}"></i>`).join('');
  const text = tk.status === 'completed' && it.task.summary ? ['Result', plain(it.task.summary)]
    : it.task.interim ? ['So far', plain(it.task.interim)] : ['Asked for', it.content];
  return `<article class="focus ${tk.end ? 'is-done' : 'is-live'}">
    <div class="f-head"><h3>${esc(d.title)}</h3><span class="f-time num">${esc(d.time)}</span></div>
    <p class="f-meta">${d.who}, <span class="st ${STATUS_CLASS[tk.status] || ''}">${esc(d.status.toLowerCase())}</span>${tk.reports.length ? `, reported back ${tk.reports.length}×` : ''}</p>
    <div class="strip"><div class="fill" style="width:${pct(elapsed)}"></div>${ticks}</div>
    <p class="f-text"><b>${text[0]}</b>${esc(text[1])}</p></article>`;
}

function rowHtml(job) {
  const d = describe(job);
  return `<li class="${job.tk.end ? '' : 'live'}"><span class="r-title">${esc(d.title)}</span><span class="r-who">${d.who}</span>
    <span class="r-st">${esc(d.status)}</span><span class="r-time num">${esc(d.time)}</span></li>`;
}

function renderWork() {
  const jobs = [...S.items.values()].filter(it => it.task && S.tasks.has(it.task.id)).map(it => ({it, tk: S.tasks.get(it.task.id)}));
  const news = ({tk}) => Math.max(tk.start, tk.end ?? -1, tk.reports.at(-1) ?? -1);
  const running = jobs.filter(j => !j.tk.end).length;
  $('counts').innerHTML = [running && `<b>${running} running</b>`, jobs.length - running && `${jobs.length - running} done`].filter(Boolean).join(', ');
  if (!jobs.length) {
    $('focus').innerHTML = '<p class="empty">Nothing running. When someone asks Sparkie for something, or a question sits unanswered, the work shows up here.</p>';
    $('rows').innerHTML = '';
    return;
  }
  const focus = jobs.reduce((a, b) => news(b) > news(a) ? b : a);
  const rest = jobs.filter(j => j !== focus).sort((a, b) => (!a.tk.end - !b.tk.end) * -1 || news(b) - news(a));
  $('focus').innerHTML = focusHtml(focus);
  $('rows').innerHTML = rest.slice(0, ROWS).map(rowHtml).join('') +
    (rest.length > ROWS ? `<li class="older">${rest.length - ROWS} earlier ${rest.length - ROWS === 1 ? 'job' : 'jobs'} not shown</li>` : '');
}

function renderOwners() {
  const open = [...S.items.values()].filter(it => it.status === 'open' || it.status === 'in_progress');
  const theirs = open.filter(it => it.owner === 'person').sort((a, b) => b.seen - a.seen);
  const loose = open.filter(it => it.owner === 'nobody' && !it.task).sort((a, b) => b.seen - a.seen);
  $('people-items').innerHTML = theirs.length
    ? theirs.slice(0, 2).map(it => `<li><p><b>${esc(it.owner_name)}</b>${esc(it.content)}</p></li>`).join('')
    : '<li class="none">When someone says “I’ll take that”, it is listed here.</li>';
  $('open-items').innerHTML = loose.length ? loose.slice(0, 2).map(it => {
    const left = Math.ceil((RIPE_MS - (now - it.seen)) / 1000);
    const hint = it.origin !== 'noticed' ? '' : left > 0 ? `Sparkie can look into it in ${left} s` : 'Sparkie can look into it now';
    return `<li><p>${hint ? `<span class="hint">${esc(hint)}</span> ` : ''}${esc(it.content)}</p></li>`;
  }).join('') : '<li class="none">No open questions.</li>';
}

function render() {
  const v = voiceState();
  renderTop(v); renderVoice(v); renderWork(); renderOwners();
  if (data && !$('player').hidden) { $('seek').value = Math.round(now / data.duration_ms * 1000); $('pos').textContent = mmss(now); }
  if (data && data.captions) renderCaptions();
  if (data && (S.report?.artifact_id ?? null) !== report.id) S.report ? showReport(S.report.artifact_id, {http: ''}, {artifact: S.report}) : hideReport();
}

// A replay may carry captions: [start ms, end ms, speaker, words]. People talk at once, so the three
// newest lines being said are shown together.
let captioned = '';
function renderCaptions() {
  const live = data.captions.filter(c => c[0] <= now && now < c[1]).slice(-3);
  const html = live.map(c => `<p${c[2] === 'Sparkie' ? ' class="own"' : ''}><b>${esc(c[2])}</b> ${esc(c[3])}</p>`).join('');
  if (html !== captioned) $('captions').innerHTML = captioned = html;
}

function fit() {
  const player = $('player').hidden ? 0 : 64;
  // Captions sit between the stage and the replay bar, at the stage's own scale.
  const strip = $('captions').hidden ? 0 : Math.round(96 * Math.min(innerWidth / 1280, (innerHeight - player) / 720));
  const bar = player + strip;
  const k = Math.min(innerWidth / 1280, (innerHeight - bar) / 720);
  $('stage').style.transform = `translate(-50%, -50%) scale(${k})`;
  $('fit').style.bottom = bar + 'px';
  $('captions').style.cssText = `bottom:${player}px;height:${strip}px;font-size:${Math.max(11, 24 * k)}px`;
}

function toggle(on) {
  playing = on;
  $('play').textContent = on ? 'Pause' : 'Play';
  if (!sound) return;
  if (!on) return sound.pause();
  if (sound.ended || now >= data.duration_ms) jump(0);
  // A browser may refuse sound before the visitor has clicked anything: then stay paused, ready for a click.
  sound.play().catch(() => { if (playing) toggle(false); });
}

// Move a replay to a moment (ms), keeping its recording in step.
function jump(to) {
  seek(Math.max(0, Math.min(data.duration_ms, to)));
  if (sound) sound.currentTime = now / 1000;
  render();
}

async function replay(url) {
  data = await (await fetch(url)).json();
  people = data.participants.sort((a, b) => b.self - a.self);
  $('title').textContent = data.title || 'Meeting';
  if (data.audio) {
    sound = new Audio(new URL(data.audio, new URL(url, location.href)));
    sound.preload = 'auto';
    sound.addEventListener('ended', () => toggle(false));
    $('speed').hidden = true;  // a recording plays at its own speed
  }
  $('player').hidden = false;
  $('captions').hidden = !data.captions;
  fit();
  const params = new URLSearchParams(location.search);
  jump(Number(params.get('at') || 0) * 1000);
  // A page that embeds the board can start any moment from its own buttons: board.play(seconds).
  window.board = {play(at) { if (at != null) jump(at * 1000); toggle(true); }, pause() { toggle(false); }};
  let last = performance.now(), tick = 0;
  const loop = ts => {
    const dt = ts - last; last = ts;
    if (playing && sound) seek(Math.min(data.duration_ms, sound.currentTime * 1000));
    else if (playing) { seek(Math.min(data.duration_ms, now + dt * speed)); if (now >= data.duration_ms) toggle(false); }
    if (playing && ts - tick > 90) { tick = ts; render(); }
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);
  if (params.get('play') !== '0') toggle(true);
}

// Live: the clock runs on from the newest event's meeting time; events arrive as they happen.
function serverBase(raw) {
  if (raw.startsWith('/') && !raw.startsWith('//')) {
    const http = new URL(raw, location.origin).href.replace(/\/+$/, '');
    return {http, ws: http.replace(/^http/, 'ws')};
  }
  const secure = /^(https|wss):/i.test(raw), host = raw.replace(/^(https?|wss?):\/\//i, '').replace(/\/+$/, '');
  return {http: `${secure ? 'https' : 'http'}://${host}`, ws: `${secure ? 'wss' : 'ws'}://${host}`};
}

// The report on screen. Shown by id: its content is fetched, and a fetch that a newer present or
// hide overtook is dropped. A report taller than the view scrolls slowly by itself, since nobody
// in the meeting can scroll a shared screen.
const report = {id: null, version: 0, scroll: null, failed: false};
function hideReport() {
  report.id = null; report.failed = false; report.version += 1;
  cancelAnimationFrame(report.scroll); report.scroll = null;
  $('report').hidden = true; document.body.classList.remove('reporting');
  $('report-body').textContent = ''; $('report-body').style.transform = '';
  blobUrls.splice(0).forEach(url => URL.revokeObjectURL(url));
}
async function showReport(id, base, {reload = true, artifact = null} = {}) {
  // A present of the report already up reloads it (it may have been presented while still being
  // written); a reconnect that finds the same report up leaves it where it is.
  if (!id || (id === report.id && !reload && !report.failed)) return;
  const version = ++report.version;
  report.id = id; report.failed = false;
  if (!artifact) {
    try {
      const response = await fetch(`${base.http}/api/artifacts/${encodeURIComponent(id)}`);
      if (response.ok) artifact = await response.json();
    } catch { /* shown as unavailable below */ }
  }
  if (version !== report.version) return;
  cancelAnimationFrame(report.scroll); report.scroll = null;
  blobUrls.splice(0).forEach(url => URL.revokeObjectURL(url));
  const body = $('report-body');
  body.textContent = ''; body.style.transform = '';
  $('report-title').textContent = artifact?.title || 'Report';
  if (!artifact || !renderContent(artifact, body, base.http)) {
    const note = document.createElement('p');
    note.className = 'stage-note';
    note.textContent = artifact ? 'This report is still being written.' : 'This report could not be loaded.';
    body.append(note);
    report.failed = !artifact;  // a reconnect tries the load again
  }
  // A report usually opens with its own title; the header already shows it.
  const first = body.querySelector('.md')?.firstElementChild;
  const same = text => String(text || '').trim().toLowerCase().replace(/\s+/g, ' ');
  if (first && /^H[12]$/.test(first.tagName) && same(first.textContent) === same($('report-title').textContent)) first.remove();
  $('report').hidden = false; document.body.classList.add('reporting');
  autoScroll(version);
}
function autoScroll(version) {
  const view = $('report-view'), body = $('report-body');
  const HOLD_MS = 6000, PX_PER_S = 22;
  let phase = 'top', since = performance.now();
  const step = now => {
    if (version !== report.version) return;
    const room = body.scrollHeight - view.clientHeight;
    if (room > 8) {
      const held = now - since;
      if (phase === 'top' && held > HOLD_MS) { phase = 'down'; since = now; }
      else if (phase === 'down') {
        const y = Math.min(room, (held / 1000) * PX_PER_S);
        body.style.transform = `translateY(${-y}px)`;
        if (y >= room) { phase = 'bottom'; since = now; }
      } else if (phase === 'bottom' && held > HOLD_MS) { phase = 'top'; since = now; body.style.transform = ''; }
    }
    report.scroll = requestAnimationFrame(step);
  };
  report.scroll = requestAnimationFrame(step);
}

function live(workspaceId, base, title) {
  data = {events: [], duration_ms: 0};
  $('title').textContent = title || 'Meeting';
  let seq = 0, floor = 0, generation = null, boot = null, socket = null, anchor = {t: 0, at: performance.now()};
  const add = (n, ev) => {
    if (n <= seq) return;  // history and the socket overlap; each event counts once
    seq = n;
    data.events.push(ev);
    if (ev[1] > anchor.t + performance.now() - anchor.at) anchor = {t: ev[1], at: performance.now()};
  };
  const clear = () => {
    data.events = []; S = fresh(); now = 0; seq = 0; anchor = {t: 0, at: performance.now()};
    render();
  };
  const connect = () => {
    const ws = socket = new WebSocket(`${base.ws}/workspaces/${encodeURIComponent(workspaceId)}/events`);
    let early = [];  // socket messages that land before the history does
    const take = m => {
      // Anything up to the history's seq is already in it, however late the socket delivers it.
      if (typeof m.seq === 'number' && m.seq <= floor) return;
      if (m.type === 'board.event') add(m.seq, m.event);
      else if (m.type === 'artifact.present') showReport(m.artifact_id, base);
      else if (m.type === 'artifact.ready' && m.artifact_id === report.id) showReport(m.artifact_id, base);
      else if (m.type === 'artifact.cleared') hideReport();
      else if (m.type === 'workspace.reset' && m.generation !== generation) { clear(); hideReport(); generation = m.generation; }
      else if (m.type === 'subscription.dropped') ws.close();  // fell behind: reconnect and refetch
    };
    ws.onmessage = e => { if (ws !== socket) return; const m = JSON.parse(e.data); early ? early.push(m) : take(m); };
    ws.onopen = async () => {
      let history = null;
      try {
        const response = await fetch(`${base.http}/api/workspaces/${encodeURIComponent(workspaceId)}/board`);
        if (response.ok) history = await response.json();
      } catch { /* handled below */ }
      if (ws !== socket) return;  // a newer connection took over while this one was fetching
      if (!history) { ws.close(); return; }  // live events alone would leave a gap; try again
      // A new session on the same meeting (or a restarted server) starts a fresh board.
      if ((generation !== null && history.generation !== generation) || (boot !== null && history.boot !== boot)
          || history.seq < seq) clear();
      generation = history.generation; boot = history.boot; floor = history.seq;
      for (const [n, ev] of history.events || []) add(n, ev);
      // The report on screen as of the history's seq (a present or hide while disconnected left
      // no event to replay); buffered report messages past that seq are replayed below.
      if (history.active_artifact_id) showReport(history.active_artifact_id, base, {reload: false});
      else if (report.id) hideReport();
      seq = Math.max(seq, history.seq);
      // Buffered messages up to the history's watermark are already in it (or were reset away).
      const pending = early; early = null;
      pending.filter(m => m.type === 'subscription.dropped' || !(m.seq <= history.seq)).forEach(take);
    };
    ws.onclose = () => { if (ws === socket) setTimeout(connect, 2000); };
  };
  connect();
  setInterval(() => { seek(Math.max(now, anchor.t + performance.now() - anchor.at)); render(); }, 200);
}

$('play').addEventListener('click', () => toggle(!playing));
$('seek').addEventListener('input', e => jump(e.target.value / 1000 * data.duration_ms));
$('speed').addEventListener('change', e => { speed = Number(e.target.value); });
addEventListener('resize', fit);
fit();
const entry = new URLSearchParams(location.search);
if (entry.get('workspace_id')) live(entry.get('workspace_id'), serverBase(entry.get('server') || '/workspace-api'), entry.get('title'));
else replay(entry.get('replay') || '/demo/outage-review.json').catch(err => {
  $('caption').textContent = `Could not read the replay file: ${err.message}`;
});
}
