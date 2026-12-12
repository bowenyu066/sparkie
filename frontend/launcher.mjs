// The launcher: send Sparkie into a Zoom, Google Meet, Tencent Meeting or Feishu/Lark meeting from the browser.
//
// A Google Meet, Tencent Meeting or Feishu link starts a session that joins in a browser page as a guest
// (--transport meet or feishu; src/sparkie/web_audio.py) and needs no sign-in here. For Zoom:
//
// Each request starts one background voice session (python -m sparkie.realtime_session --transport
// zoom) with the meeting number, optional passcode and, when someone has signed in with Zoom, an
// on-behalf (OBF) token. Zoom requires that token for meetings hosted outside the account that owns
// the Meeting SDK app (since 2 March 2026), and the signed-in person must be in the meeting: until
// they are, the join fails with authorized_user_not_in_meeting and the launcher tries again.
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { randomBytes, randomUUID } from 'node:crypto';
import { chmod, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadEnv } from 'vite';

const root = fileURLToPath(new URL('../', import.meta.url));
const python = path.join(root, '.venv/bin/python');
import { parseInvitation } from './src/invitation.js';
export { parseMeeting, parseWebMeeting, PLATFORM_NAMES } from './src/invitation.js';
const RETRY_MS = 5000;              // a waiting join is tried again this often
const RETRY_WINDOW_MS = 15 * 60000; // and given up after this long
const MAX_SESSIONS = 4;

const STAGES = {
  starting: 'Starting',
  joining: 'Joining the meeting',
  waiting_for_host: 'Waiting for the host to start the meeting',
  waiting_room: 'In the waiting room. Ask the host to admit Sparkie.',
  waiting_for_you: 'Waiting for you to join the meeting',
  recording: 'Waiting for the host to allow recording',
  live: 'In the meeting',
  stopping: 'Leaving',
  ended: 'Left the meeting',
  failed: 'Could not join',
};
const REASONS = {
  meeting_passcode_rejected: 'Zoom wants the meeting passcode, or the one given is wrong.',
  external_meeting_restricted: 'This meeting belongs to another Zoom account. Sign in with Zoom, join the meeting yourself, then send Sparkie.',
  // Refused even with a sign-in: Zoom lets only a published Meeting SDK app into other accounts' meetings.
  external_meeting_unpublished: 'Zoom lets Sparkie into meetings hosted by other accounts only after it approves the Sparkie app (Marketplace review). Until then, use a meeting hosted by the account that owns Sparkie.',
  zoom_sign_in_rejected: 'Zoom rejected the sign-in. Sign in with Zoom again.',
  authorized_user_not_in_meeting: 'You did not join the meeting in time. Join it, then send Sparkie again.',
  waiting_for_host_timeout: 'The host never started the meeting.',
  waiting_room_timeout: 'Nobody admitted Sparkie from the waiting room.',
  meeting_failed: 'Zoom refused the join. Check the meeting number.',
  sdk_auth_failed: 'Zoom rejected Sparkie’s app credentials. Check ZOOM_CLIENT_ID and ZOOM_CLIENT_SECRET.',
};
// Browser meetings send their own hint with each failure (web_audio.FAILURE_HINTS); these cover the
// timeouts, and a helper or browser that stopped during the join without saying why.
const WEB_REASONS = {
  attendee_listener_unavailable: 'The meeting bot is busy. Wait for the current session to finish.',
  attendee_create_failed: 'The meeting service could not start Sparkie. Check the project credentials and bot settings.',
  attendee_audio_timeout: 'No meeting audio arrived. Check admission and the audio callback connection.',
  attendee_disconnected: 'The meeting audio connection closed.',
  attendee_invalid_audio: 'The meeting service sent invalid audio.',
  attendee_output_failed: 'Sparkie lost the connection while sending audio.',
  attendee_output_backpressure: 'The meeting connection could not keep up with Sparkie’s voice.',
  waiting_room_timeout: 'Nobody admitted Sparkie to the meeting.',
  join_timeout: 'The meeting page did not let Sparkie in. Check the link and that guests may join.',
  connecting_timeout: 'The meeting page did not load.',
  audio_readiness_timeout: 'Sparkie got in but the meeting sent no audio.',
  receiver_exited_during_join: 'The meeting browser stopped before Sparkie got into the meeting. Send Sparkie again.',
};

// The Zoom user whose OAuth sign-in provides on-behalf tokens. Kept in .runtime, readable only by you.
export class ZoomAccount {
  constructor({ env, file = path.join(root, '.runtime/zoom-account.json'), fetchImpl = fetch, clock = Date.now } = {}) {
    this.env = env ?? loadEnv('', root, ['ZOOM_', 'SPARKIE_']);
    this.file = file;
    this.fetch = fetchImpl;
    this.clock = clock;
    this.states = new Map();
    this.data = undefined;
    this.generation = 0;               // bumped by sign-in and sign-out: older results are discarded
    this.lock = Promise.resolve();     // saves, refreshes and sign-out run one at a time
  }
  // Zoom rotates the refresh token, and sign-out must not be undone by a save already under way.
  exclusive(fn) {
    const run = this.lock.then(fn, fn);
    this.lock = run.catch(() => {});
    return run;
  }
  get configured() { return Boolean(this.env.ZOOM_CLIENT_ID && this.env.ZOOM_CLIENT_SECRET); }
  // Zoom matches the redirect exactly, so it is always the localhost form, whichever address the page used.
  redirectUri(origin) {
    return this.env.ZOOM_OAUTH_REDIRECT_URI || `http://localhost:${new URL(origin).port}/api/zoom/callback`;
  }
  basic() { return 'Basic ' + Buffer.from(`${this.env.ZOOM_CLIENT_ID}:${this.env.ZOOM_CLIENT_SECRET}`).toString('base64'); }

  async load() {
    if (this.data === undefined) {
      try { this.data = JSON.parse(await readFile(this.file, 'utf8')); } catch { this.data = null; }
    }
    return this.data;
  }
  async save(data) {
    this.data = data;
    await mkdir(path.dirname(this.file), { recursive: true });
    await writeFile(this.file, JSON.stringify(data), { mode: 0o600 });
    await chmod(this.file, 0o600);
  }
  async status() {
    const data = await this.load();
    return { configured: this.configured, signedIn: Boolean(data?.refresh_token), name: data?.name || null };
  }
  loginUrl(origin) {
    if (!this.configured) throw new Error('Set ZOOM_CLIENT_ID and ZOOM_CLIENT_SECRET in .env first.');
    const state = randomBytes(16).toString('hex');
    const redirect = this.redirectUri(origin);
    for (const [key, value] of this.states) if (value.expires < this.clock()) this.states.delete(key);
    this.states.set(state, { redirect, expires: this.clock() + 10 * 60000 });
    const url = new URL('https://zoom.us/oauth/authorize');
    url.search = new URLSearchParams({ response_type: 'code', client_id: this.env.ZOOM_CLIENT_ID, redirect_uri: redirect, state });
    return url.toString();
  }
  async token(params) {
    const response = await this.fetch('https://zoom.us/oauth/token', {
      method: 'POST', body: new URLSearchParams(params),
      headers: { Authorization: this.basic(), 'Content-Type': 'application/x-www-form-urlencoded' } });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || !body.access_token) throw new Error('Zoom did not accept the sign-in. Try signing in again.');
    return body;
  }
  // Called with the code and state Zoom sent back, from the redirect or from a pasted address.
  async finish({ code, state }) {
    const pending = this.states.get(state);
    this.states.delete(state);
    if (!code || !pending || pending.expires < this.clock()) throw new Error('This sign-in link has expired. Sign in again.');
    const generation = ++this.generation;
    const body = await this.token({ grant_type: 'authorization_code', code, redirect_uri: pending.redirect });
    let name = null;
    try {
      const me = await this.fetch('https://api.zoom.us/v2/users/me', { headers: { Authorization: `Bearer ${body.access_token}` } });
      if (me.ok) { const user = await me.json(); name = user.display_name || [user.first_name, user.last_name].filter(Boolean).join(' ') || null; }
    } catch { /* the name is only shown on the launcher */ }
    await this.exclusive(async () => {
      if (generation !== this.generation) return;  // signed out or in again meanwhile
      await this.save({ access_token: body.access_token, refresh_token: body.refresh_token,
        expires_at: this.clock() + (Number(body.expires_in) || 3600) * 1000, name });
    });
  }
  accessToken() {
    return this.exclusive(async () => {
      const data = await this.load();
      if (!data?.refresh_token) return null;
      if (data.expires_at - this.clock() > 60000) return data.access_token;
      const body = await this.token({ grant_type: 'refresh_token', refresh_token: data.refresh_token });
      await this.save({ ...data, access_token: body.access_token, refresh_token: body.refresh_token || data.refresh_token,
        expires_at: this.clock() + (Number(body.expires_in) || 3600) * 1000 });
      return body.access_token;
    });
  }
  // A short-lived, single-use token that lets Sparkie join this meeting on the signed-in user's behalf.
  async onBehalfToken(number) {
    const access = await this.accessToken();
    if (!access) return null;
    const url = `https://api.zoom.us/v2/users/me/token?${new URLSearchParams({ type: 'onbehalf', meeting_id: number })}`;
    const response = await this.fetch(url, { headers: { Authorization: `Bearer ${access}` } });
    const body = await response.json().catch(() => ({}));
    if (!response.ok || typeof body.token !== 'string') {
      throw new Error(response.status === 401 || response.status === 403
        ? 'Zoom sign-in no longer allows this. Sign in with Zoom again; the app needs the user:read:token scope.'
        : 'Zoom did not give a token for this meeting. Check the meeting number.');
    }
    return body.token;
  }
  async signOut() {
    this.generation += 1;
    const data = await this.exclusive(async () => {
      const current = await this.load();
      this.data = null;
      await rm(this.file, { force: true });
      return current;
    });
    if (data?.access_token) {
      // Best effort: the local copy is gone either way.
      this.fetch('https://zoom.us/oauth/revoke', { method: 'POST', body: new URLSearchParams({ token: data.access_token }),
        headers: { Authorization: this.basic(), 'Content-Type': 'application/x-www-form-urlencoded' } }).catch(() => {});
    }
  }
}

export class Launcher {
  constructor({ account = new ZoomAccount(), spawnChild = spawn, clock = Date.now, schedule = setTimeout, seconds = 3600,
    backends = null, privateHost = false, macHost = false, workspaceServer = '127.0.0.1:8790', sessions = new Map() } = {}) {
    this.account = account;
    this.privateHost = privateHost;
    this.macHost = privateHost && macHost;
    this.backends = backends ?? {
      zoom: account.env?.SPARKIE_ZOOM_BACKEND || 'native',
      meet: account.env?.SPARKIE_MEET_BACKEND || 'browser',
    };
    this.workspaceServer = workspaceServer;
    this.spawnChild = spawnChild;
    this.clock = clock;
    this.schedule = schedule;
    this.seconds = seconds;
    this.sessions = sessions;  // shared across dev-server restarts (vite.config.mjs)
  }
  view(session) {
    const { child, timer, passcode, link, failHint, ...rest } = session;
    const boardUrl = !this.privateHost && session.workspaceId
      ? '/dashboard.html?' + new URLSearchParams({ workspace_id: session.workspaceId, server: this.workspaceServer })
      : null;
    return { ...rest, label: STAGES[session.stage] || session.stage, boardUrl };
  }
  async list() {
    return { account: this.privateHost || this.backends.zoom === 'attendee'
        ? { configured: false, signedIn: false, name: null } : await this.account.status(),
      backends: this.backends, privateHost: this.privateHost,
      sessions: [...this.sessions.values()].sort((a, b) => b.startedAt - a.startedAt).map(s => this.view(s)) };
  }
  active(session) { return !['ended', 'failed'].includes(session.stage); }

  async retry(id) {
    const old = this.sessions.get(id);
    if (!old || this.active(old)) throw new Error('Refresh the meeting list before trying again.');
    return this.start({ meeting: old.link || old.number, passcode: old.passcode, name: old.name });
  }
  async start({ meeting, passcode = '', name = '' } = {}) {
    const { platform, number, passcode: linked, link } = parseInvitation(meeting);
    if (this.privateHost && !['zoom', 'meet'].includes(platform)) throw new Error('Use Zoom or Google Meet.');
    const managed = this.backends[platform] === 'attendee';
    if ((managed || this.privateHost) && [...this.sessions.values()].some(s => (this.privateHost || s.managed) && this.active(s))) {
      throw new Error('The meeting bot is busy. Leave the current meeting before sending Sparkie again.');
    }
    if (typeof passcode !== 'string' || passcode.length > 64) throw new Error('The passcode is too long.');
    if (typeof name !== 'string' || name.length > 64) throw new Error('The name is too long.');
    if ([...this.sessions.values()].some(s => s.number === number && (s.platform || 'zoom') === platform && this.active(s))) {
      throw new Error('Sparkie is already in that meeting.');
    }
    if ([...this.sessions.values()].filter(s => this.active(s)).length >= MAX_SESSIONS) {
      throw new Error(`Sparkie can be in at most ${MAX_SESSIONS} meetings at once.`);
    }
    for (const [id, s] of this.sessions) if (!this.active(s) && this.clock() - s.startedAt > 86400000) this.sessions.delete(id);
    if (this.privateHost && !this.macHost && !managed) throw new Error('This service supports managed bots only.');
    const password = platform === 'meet' ? '' : passcode.trim() || linked || '';
    if (managed && platform === 'zoom' && password && !/^[a-zA-Z0-9]+(?:[.]\d+)?$/.test(password)) {
      throw new Error('Paste the full Zoom link with the embedded passcode.');
    }
    const session = { id: randomUUID(), platform, managed, link: link || null, number,
      passcode: password, name: name.trim(),
      stage: 'starting', startedAt: this.clock(), attempts: 0, hint: null, error: null, workspaceId: null,
      onBehalf: false };
    this.sessions.set(session.id, session);
    await this.launch(session);
    return this.view(session);
  }

  async launch(session) {
    session.attempts += 1;
    session.stage = session.attempts > 1 ? 'waiting_for_you' : 'starting';
    const web = session.platform && session.platform !== 'zoom';
    let token = null;
    let failure = null;
    try {
      if (!web && !session.managed) token = await this.account.onBehalfToken(session.number);
    } catch (error) {
      failure = error;
    }
    if (session.stopped) { session.stage = 'ended'; return; }  // Leave pressed while the token was fetched
    if (failure) { session.stage = 'failed'; session.error = failure.message; return; }
    session.onBehalf = Boolean(token);
    // The link goes in the environment, not the arguments: it may carry a passcode.
    const env = web
      ? { ...process.env, SPARKIE_MEETING_LINK: session.link
          + (session.passcode ? '?' + new URLSearchParams({ pwd: session.passcode }) : '') }
      : { ...process.env, ZOOM_MEETING_ID: session.number, ZOOM_MEETING_PASSWORD: session.passcode,
          ZOOM_OBF_TOKEN: token || '' };
    const transport = web ? session.platform : 'zoom';
    if (this.backends[transport]) env['SPARKIE_' + transport.toUpperCase() + '_BACKEND'] = this.backends[transport];
    delete env.SPARKIE_HOST_PASSWORD;
    if (this.privateHost) {
      env.SPARKIE_TASK_BACKEND = 'off';
      env.SPARKIE_WAKE_ROUTER = 'rules';
      env.SPARKIE_WORKSPACE_SERVER = '127.0.0.1:0';
      env.SPARKIE_SCOUT = 'off';
      env.SPARKIE_ZOOM_AUTO_WORKSPACE = '0';
      env.SPARKIE_ZOOM_BOARD = 'off';
    }
    if (session.name) env.SPARKIE_MEETING_TITLE = session.name;
    // The session ends when this launcher does (its stdin closes).
    env.SPARKIE_STOP_ON_STDIN_CLOSE = '1';
    let child;
    try {
      child = this.spawnChild(python, ['-m', 'sparkie.realtime_session', '--transport', transport,
        '--seconds', String(this.seconds), '--output', 'output/' + transport],
        { cwd: root, env, stdio: ['pipe', 'pipe', 'ignore'], detached: true });
    } catch {
      session.stage = 'failed';
      session.error = 'The Sparkie service could not start with these settings.';
      return;
    }
    child.stdin?.on('error', () => {});
    session.child = child;
    session.reason = null;
    session.failHint = null;
    const lines = createInterface({ input: child.stdout });
    lines.on('line', line => {
      let event;
      try { event = JSON.parse(line); } catch { return; }
      this.observe(session, event);
    });
    child.on('error', () => { session.error = 'The Sparkie service could not start. Run uv sync first.'; });
    child.on('close', code => {
      lines.close();
      session.child = null;
      if (session.stopped) { session.stage = 'ended'; return; }
      // The signed-in user is not in the meeting yet: Zoom wants them there first. Try again soon,
      // with a fresh token (each is single use), until they come or the window closes.
      if (session.reason === 'authorized_user_not_in_meeting' && session.onBehalf
          && this.clock() - session.startedAt < RETRY_WINDOW_MS) {
        session.stage = 'waiting_for_you';
        session.hint = 'Join the meeting yourself; Sparkie follows you in.';
        session.timer = this.schedule(() => { session.timer = null; if (!session.stopped) this.launch(session); }, RETRY_MS);
        return;
      }
      if (session.stage === 'live' && code === 0) { session.stage = 'ended'; return; }
      session.stage = code === 0 && !session.reason ? 'ended' : 'failed';
      if (session.stage === 'failed') {
        const reason = session.reason === 'external_meeting_restricted' && session.onBehalf
          ? 'external_meeting_unpublished' : session.reason;
        // A browser session's last progress hint ("Ask someone to admit Sparkie.") says where it
        // was, not why it failed: only a hint that came with the failure is shown as the cause.
        session.error ||= ((web || session.managed) ? WEB_REASONS[reason] || session.failHint : REASONS[reason] || session.hint)
          || `Sparkie stopped. See the session log in output/${transport}.`;
      }
    });
  }

  observe(session, event) {
    switch (event.type) {
      case 'zoom_join_progress': {
        if (session.stage === 'live') return;
        const stage = String(event.native_stage || '');
        // Granted: only the audio connection is left, so that is "joining" again, not a wait on the host.
        session.stage = stage.startsWith('RECORDING_') && stage !== 'RECORDING_GRANTED' ? 'recording'
          : ({ waiting_for_host: 'waiting_for_host', waiting_room: 'waiting_room' })[event.meeting_state_name] || 'joining';
        session.hint = typeof event.hint === 'string' ? event.hint : null;
        return;
      }
      case 'zoom_join_failed':
      case 'session_failed':
        session.reason ||= typeof event.reason === 'string' ? event.reason : 'session_failed';
        if (typeof event.hint === 'string') session.hint = session.failHint = event.hint;
        return;
      case 'configuration_error':
        session.reason ||= 'configuration_error';
        session.error = Array.isArray(event.missing) && event.missing.every(k => typeof k === 'string')
          ? `Missing in .env: ${event.missing.join(', ')}` : 'Sparkie’s configuration is incomplete. Run sparkie doctor.';
        return;
      case 'workspace_linked':
        if (/^ws_[0-9a-f]+$/.test(event.workspace_id || '')) session.workspaceId = event.workspace_id;
        return;
      case 'listening_ready':
        session.stage = 'live';
        session.hint = null;
        return;
      case 'session_stopped':
        session.hint = { meeting_ended: 'The meeting ended.',
          duration_elapsed: `Sparkie leaves after ${Math.round(this.seconds / 60)} minutes.` }[event.exit_reason] || session.hint;
        return;
      default:
    }
  }

  stop(id) {
    const session = this.sessions.get(id);
    if (!session) throw new Error('No such session.');
    session.stopped = true;
    if (session.timer) { clearTimeout(session.timer); session.timer = null; }
    if (session.child) {
      session.stage = 'stopping';
      const child = session.child;
      try { process.kill(-child.pid, 'SIGTERM'); } catch { child.kill('SIGTERM'); }
      const kill = setTimeout(() => { try { process.kill(-child.pid, 'SIGKILL'); } catch { /* gone */ } }, 15000);
      kill.unref?.();
      child.once('close', () => clearTimeout(kill));
    } else if (this.active(session)) {
      session.stage = 'ended';
    }
    return this.view(session);
  }
  stopAll() { for (const id of this.sessions.keys()) { try { this.stop(id); } catch { /* already gone */ } } }
}

function loopback(req) {
  const address = req.socket?.remoteAddress || '';
  return address === '127.0.0.1' || address === '::1' || address === '::ffff:127.0.0.1';
}

// Vite plugin: /api/zoom/*. Only this computer may use it; the session list and sign-in act for you.
export function launcherApi(port, launcher = new Launcher(), publicOrigin = null) {
  return {
    name: 'sparkie-launcher', apply: 'serve',
    configureServer(server) {
      server.middlewares.use('/api/zoom', async (req, res) => {
        const send = (code, data) => {
          res.writeHead(code, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
          res.end(JSON.stringify(data));
        };
        const redirect = location => { res.writeHead(302, { Location: location, 'Cache-Control': 'no-store' }); res.end(); };
        const host = req.headers.host || '';
        const origin = publicOrigin || `http://${host}`;
        if (!loopback(req) || (publicOrigin ? host !== new URL(publicOrigin).host : ![`localhost:${port}`, `127.0.0.1:${port}`].includes(host))) {
          return send(403, { error: 'Open the launcher on this computer.' });
        }
        const url = new URL(req.url, origin);
        try {
          if (req.method === 'GET' && url.pathname === '/sessions') return send(200, await launcher.list());
          if (launcher.backends?.zoom === 'attendee' && ['/login', '/callback', '/logout'].includes(url.pathname)) {
            return send(404, { error: 'Zoom is connected by the meeting service.' });
          }
          if (req.method === 'GET' && url.pathname === '/login') return redirect(launcher.account.loginUrl(origin));
          if (req.method === 'GET' && url.pathname === '/callback') {
            try {
              await launcher.account.finish({ code: url.searchParams.get('code'), state: url.searchParams.get('state') });
              return redirect('/join.html?signed_in=1');
            } catch (error) {
              return redirect('/join.html?sign_in_error=' + encodeURIComponent(error.message));
            }
          }
          if (req.method === 'POST') {
            if (req.headers.origin !== origin) return send(403, { error: 'Cross-site request refused.' });
            if (!req.headers['content-type']?.startsWith('application/json')) return send(415, { error: 'Expected JSON' });
            let body = '';
            for await (const chunk of req) {
              body += chunk;
              if (body.length > 8192) return send(413, { error: 'Request too large' });
            }
            const value = JSON.parse(body || '{}');
            if (url.pathname === '/sessions') return send(200, await launcher.start(value));
            if (url.pathname === '/retry') return send(200, await launcher.retry(value.id));
            if (url.pathname === '/stop') return send(200, launcher.stop(value.id));
            if (url.pathname === '/logout') { await launcher.account.signOut(); return send(200, await launcher.list()); }
            if (url.pathname === '/callback') {
              // Fallback when Zoom sent the browser somewhere this server does not answer: paste that address.
              let pasted;
              try { pasted = new URL(String(value.url || '')); } catch { throw new Error('Paste the whole address from the browser bar.'); }
              await launcher.account.finish({ code: pasted.searchParams.get('code'), state: pasted.searchParams.get('state') });
              return send(200, await launcher.list());
            }
          }
          send(404, { error: 'Not found' });
        } catch (error) {
          send(400, { error: error instanceof SyntaxError ? 'Invalid request' : error.message });
        }
      });
    },
  };
}
