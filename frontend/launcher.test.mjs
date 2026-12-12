import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { mkdtemp, stat } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { Launcher, ZoomAccount, launcherApi, parseMeeting, parseWebMeeting } from './launcher.mjs';

test('meeting numbers and invitation links', () => {
  assert.deepEqual(parseMeeting(' 812 3456-7890 '), { number: '81234567890', passcode: null });
  assert.deepEqual(parseMeeting('https://us05web.zoom.us/j/81234567890?pwd=AbC.1'), { number: '81234567890', passcode: 'AbC.1' });
  assert.deepEqual(parseMeeting('zoom.us/j/81234567890'), { number: '81234567890', passcode: null });
  assert.deepEqual(parseMeeting('https://mit.zoom.us/wc/join/81234567890'), { number: '81234567890', passcode: null });
  for (const bad of ['123', 'https://evil.example/j/81234567890', 'https://zoom.us.evil.example/j/81234567890', 'https://zoom.us/my/room']) {
    assert.throws(() => parseMeeting(bad), undefined, bad);
  }
});

function response(status, body) {
  return { ok: status < 300, status, json: async () => body };
}

async function account(handler, clock = () => 1_000_000) {
  const folder = await mkdtemp(path.join(tmpdir(), 'sparkie-zoom-'));
  const calls = [];
  const fetchImpl = async (url, options = {}) => { calls.push({ url: String(url), options }); return handler(String(url), options); };
  return { calls, account: new ZoomAccount({ env: { ZOOM_CLIENT_ID: 'id', ZOOM_CLIENT_SECRET: 'secret' },
    file: path.join(folder, 'account.json'), fetchImpl, clock }) };
}

test('sign-in keeps the tokens privately and asks for a fresh on-behalf token per join', async () => {
  let now = 1_000_000;
  const { account: zoom, calls } = await account(url => {
    if (url === 'https://zoom.us/oauth/token') return response(200, { access_token: 'a1', refresh_token: 'r1', expires_in: 3600 });
    if (url === 'https://api.zoom.us/v2/users/me') return response(200, { display_name: 'Ann' });
    if (url.startsWith('https://api.zoom.us/v2/users/me/token')) return response(200, { token: 'obf' });
    return response(404, {});
  }, () => now);
  const login = new URL(zoom.loginUrl('http://127.0.0.1:5178'));
  assert.equal(login.searchParams.get('redirect_uri'), 'http://localhost:5178/api/zoom/callback');
  await assert.rejects(zoom.finish({ code: 'c', state: 'forged' }), /expired/);
  await zoom.finish({ code: 'c', state: login.searchParams.get('state') });
  assert.equal((await stat(zoom.file)).mode & 0o777, 0o600);
  assert.deepEqual(await zoom.status(), { configured: true, signedIn: true, name: 'Ann' });
  const exchange = calls.find(c => c.url === 'https://zoom.us/oauth/token');
  assert.equal(exchange.options.body.get('redirect_uri'), 'http://localhost:5178/api/zoom/callback');
  assert.equal(exchange.options.headers.Authorization, 'Basic ' + Buffer.from('id:secret').toString('base64'));
  // A used state cannot be replayed.
  await assert.rejects(zoom.finish({ code: 'c', state: login.searchParams.get('state') }), /expired/);

  assert.equal(await zoom.onBehalfToken('81234567890'), 'obf');
  const ask = new URL(calls.at(-1).url);
  assert.equal(ask.searchParams.get('type'), 'onbehalf');
  assert.equal(ask.searchParams.get('meeting_id'), '81234567890');
  assert.equal(calls.at(-1).options.headers.Authorization, 'Bearer a1');

  now += 3600 * 1000;  // the access token expired: it is refreshed first
  await zoom.onBehalfToken('81234567890');
  const refresh = calls.filter(c => c.url === 'https://zoom.us/oauth/token').at(-1);
  assert.equal(refresh.options.body.get('grant_type'), 'refresh_token');
  assert.equal(refresh.options.body.get('refresh_token'), 'r1');

  await zoom.signOut();
  assert.deepEqual(await zoom.status(), { configured: true, signedIn: false, name: null });
  assert.equal(await zoom.onBehalfToken('81234567890'), null);
});

test('Google Meet and Feishu links are recognised, and everything else is left to Zoom', () => {
  assert.deepEqual(parseWebMeeting('https://meet.google.com/abc-defg-hij?authuser=1'),
    { platform: 'meet', number: 'abc-defg-hij', passcode: null, link: 'https://meet.google.com/abc-defg-hij' });
  assert.equal(parseWebMeeting(' ABCDEFGHIJ ').number, 'abc-defg-hij');
  assert.deepEqual(parseWebMeeting('https://vc.feishu.cn/j/123456789'),
    { platform: 'feishu', number: '123456789', passcode: null, link: 'https://vc.feishu.cn/j/123456789' });
  assert.deepEqual(parseWebMeeting('vc-sg.larksuite.com/j/123456789?pwd=Ab12'),
    { platform: 'feishu', number: '123456789', passcode: 'Ab12', link: 'https://vc.larksuite.com/j/123456789' });
  for (const zoom of ['812 3456 7890', 'https://zoom.us/j/81234567890', 'https://feishu.cn.evil.com/j/123456789', '']) {
    assert.equal(parseWebMeeting(zoom), null, zoom);
  }
  for (const bad of ['https://meet.google.com/landing', 'https://vc.feishu.cn/j/1234', 'https://vc.feishu.cn/']) {
    assert.throws(() => parseWebMeeting(bad), undefined, bad);
  }
});

class FakeChild extends EventEmitter {
  constructor(env) { super(); this.env = env; this.stdout = new PassThrough(); this.killed = []; }
  kill(signal) { this.killed.push(signal); }
  say(event) { this.stdout.write(JSON.stringify(event) + '\n'); }
  exit(code) { this.stdout.end(); setImmediate(() => this.emit('close', code)); }
}

function launcher({ token = null, clock = () => 0 } = {}) {
  const children = [];
  const scheduled = [];
  const tokens = [];
  const accountStub = { status: async () => ({ configured: true, signedIn: Boolean(token), name: null }),
    onBehalfToken: async number => { tokens.push(number); return token && `${token}-${tokens.length}`; } };
  const instance = new Launcher({ account: accountStub, clock, schedule: (fn, ms) => { scheduled.push({ fn, ms }); return 1; },
    spawnChild: (cmd, args, options) => { const child = new FakeChild(options.env); child.args = args; children.push(child); return child; } });
  return { instance, children, scheduled, tokens };
}

const tick = () => new Promise(resolve => setImmediate(resolve));

test('a join runs one background session and follows its stages', async () => {
  const { instance, children } = launcher();
  const view = await instance.start({ meeting: 'https://zoom.us/j/81234567890?pwd=enc', passcode: '' });
  assert.equal(view.stage, 'starting');
  const child = children[0];
  assert.equal(child.env.ZOOM_MEETING_ID, '81234567890');
  assert.equal(child.env.ZOOM_MEETING_PASSWORD, 'enc');
  assert.equal(child.env.ZOOM_OBF_TOKEN, '');
  assert.deepEqual(child.args.slice(0, 4), ['-m', 'sparkie.realtime_session', '--transport', 'zoom']);
  await assert.rejects(instance.start({ meeting: '812 3456 7890' }), /already in that meeting/);

  child.say({ type: 'zoom_join_progress', native_stage: 'JOIN_REQUEST', meeting_state_name: 'waiting_room', hint: 'admit' });
  await tick();
  assert.equal((await instance.list()).sessions[0].stage, 'waiting_room');
  child.say({ type: 'zoom_join_progress', native_stage: 'RECORDING_REQUESTED', meeting_state_name: 'in_meeting', hint: 'allow' });
  child.say({ type: 'workspace_linked', workspace_id: 'ws_ab12' });
  await tick();
  let session = (await instance.list()).sessions[0];
  assert.equal(session.stage, 'recording');
  assert.match(session.boardUrl, /workspace_id=ws_ab12/);
  child.say({ type: 'listening_ready' });
  child.say({ type: 'session_stopped', exit_reason: 'meeting_ended' });
  await tick();
  assert.equal((await instance.list()).sessions[0].stage, 'live');
  child.exit(0);
  await tick(); await tick();
  session = (await instance.list()).sessions[0];
  assert.equal(session.stage, 'ended');
  assert.equal(session.hint, 'The meeting ended.');
  assert.equal(session.passcode, undefined, 'the passcode never goes back to the page');
});

test('a Google Meet or Feishu link starts a browser session, with no Zoom sign-in involved', async () => {
  const { instance, children, tokens } = launcher({ token: 'obf' });
  const view = await instance.start({ meeting: 'https://meet.google.com/abc-defg-hij' });
  assert.equal(view.platform, 'meet');
  assert.equal(view.number, 'abc-defg-hij');
  assert.equal(view.link, undefined);             // the link can carry a passcode: never sent to the page
  const child = children[0];
  assert.deepEqual(child.args.slice(0, 4), ['-m', 'sparkie.realtime_session', '--transport', 'meet']);
  assert.equal(child.args.at(-1), 'output/meet');
  assert.equal(child.env.SPARKIE_MEETING_LINK, 'https://meet.google.com/abc-defg-hij');
  assert.equal(child.env.ZOOM_MEETING_ID, process.env.ZOOM_MEETING_ID);   // nothing of Zoom's is set for it
  assert.deepEqual(tokens, []);
  await assert.rejects(instance.start({ meeting: 'abc-defg-hij' }), /already in that meeting/);

  child.say({ type: 'zoom_join_progress', native_stage: 'WEB_WAITING_ROOM', meeting_state_name: 'waiting_room', hint: 'admit' });
  await tick();
  assert.equal((await instance.list()).sessions[0].stage, 'waiting_room');
  child.say({ type: 'zoom_join_failed', reason: 'not_admitted', hint: 'Nobody admitted Sparkie.' });
  child.exit(1);
  await tick(); await tick();
  const failed = (await instance.list()).sessions[0];
  assert.equal(failed.stage, 'failed');
  assert.equal(failed.error, 'Nobody admitted Sparkie.');

  await instance.start({ meeting: 'https://vc.feishu.cn/j/123456789', passcode: 'p w' });
  const feishu = children[1];
  assert.deepEqual(feishu.args.slice(2, 4), ['--transport', 'feishu']);
  assert.equal(feishu.env.SPARKIE_MEETING_LINK, 'https://vc.feishu.cn/j/123456789?pwd=p+w');
  // The same digits as a Zoom meeting are a different meeting.
  await instance.start({ meeting: '123456789' });
  assert.deepEqual(children[2].args.slice(2, 4), ['--transport', 'zoom']);
});

test('a browser session that fails shows why, never the step it had reached', async () => {
  const { instance, children } = launcher();
  const failure = async (meeting, events, code = 1) => {
    await instance.start({ meeting });
    const child = children.at(-1);
    child.say({ type: 'zoom_join_progress', native_stage: 'WEB_WAITING_ROOM', meeting_state_name: 'waiting_room',
      hint: 'Ask someone in the meeting to admit Sparkie.' });
    for (const event of events) child.say(event);
    child.exit(code);
    await tick(); await tick();
    const session = (await instance.list()).sessions.find(s => s.number === meeting);
    assert.equal(session.stage, 'failed');
    return session.error;
  };
  // The helper or its browser died without a reason. An older session sends the step's hint with it.
  assert.match(await failure('aaa-bbbb-ccc', [{ type: 'zoom_join_failed', reason: 'receiver_exited_during_join',
    hint: 'Ask someone in the meeting to admit Sparkie.' }]), /browser stopped before Sparkie got in/);
  // The bridge closed before the session could tell: no reason it knows and no hint of its own.
  assert.equal(await failure('ddd-eeee-fff', [{ type: 'zoom_join_failed', reason: 'unclassified' }]),
    'Sparkie stopped. See the session log in output/meet.');
  assert.equal(await failure('ggg-hhhh-iii', []), 'Sparkie stopped. See the session log in output/meet.');
  // The signed-in profile is busy: the session's own hint is the reason shown.
  const busy = 'Only one meeting at a time can use the signed-in account.';
  assert.equal(await failure('jjj-kkkk-lll', [{ type: 'zoom_join_failed', reason: 'profile_in_use', hint: busy },
    { type: 'session_failed', reason: 'profile_in_use', hint: busy }]), busy);
});

test('a typed passcode wins and a failed join says why', async () => {
  const { instance, children } = launcher();
  await instance.start({ meeting: 'https://zoom.us/j/81234567890?pwd=enc', passcode: ' 4321 ' });
  assert.equal(children[0].env.ZOOM_MEETING_PASSWORD, '4321');
  children[0].say({ type: 'zoom_join_failed', reason: 'meeting_passcode_rejected', hint: 'x' });
  await tick();
  children[0].exit(1);
  await tick(); await tick();
  const session = (await instance.list()).sessions[0];
  assert.equal(session.stage, 'failed');
  assert.match(session.error, /passcode/);
});

test('an outside meeting refused despite a sign-in names the unpublished app, not the sign-in', async () => {
  for (const [token, expected] of [[null, /Sign in with Zoom/], ['obf', /approves/]]) {
    const { instance, children } = launcher(token ? { token } : {});
    await instance.start({ meeting: '81234567890' });
    children[0].say({ type: 'zoom_join_failed', reason: 'external_meeting_restricted' });
    await tick();
    children[0].exit(1);
    await tick(); await tick();
    const session = (await instance.list()).sessions[0];
    assert.equal(session.stage, 'failed');
    assert.match(session.error, expected);
  }
});

test('signed in, Sparkie waits for you to join and retries with a fresh token', async () => {
  const { instance, children, scheduled, tokens } = launcher({ token: 'obf' });
  await instance.start({ meeting: '81234567890' });
  assert.equal(children[0].env.ZOOM_OBF_TOKEN, 'obf-1');
  children[0].say({ type: 'zoom_join_failed', reason: 'authorized_user_not_in_meeting' });
  await tick();
  children[0].exit(1);
  await tick(); await tick();
  assert.equal((await instance.list()).sessions[0].stage, 'waiting_for_you');
  assert.equal(scheduled.length, 1);
  scheduled[0].fn();
  await tick();
  assert.equal(children.length, 2);
  assert.equal(children[1].env.ZOOM_OBF_TOKEN, 'obf-2');
  assert.deepEqual(tokens, ['81234567890', '81234567890']);
  instance.stop((await instance.list()).sessions[0].id);
  assert.deepEqual(children[1].killed, ['SIGTERM']);
  children[1].exit(0);
  await tick(); await tick();
  assert.equal((await instance.list()).sessions[0].stage, 'ended');
});

test('the wait for you to join ends after its window', async () => {
  let now = 0;
  const { instance, children, scheduled } = launcher({ token: 'obf', clock: () => now });
  await instance.start({ meeting: '81234567890' });
  now = 16 * 60000;
  children[0].say({ type: 'zoom_join_failed', reason: 'authorized_user_not_in_meeting' });
  await tick();
  children[0].exit(1);
  await tick(); await tick();
  const session = (await instance.list()).sessions[0];
  assert.equal(scheduled.length, 0);
  assert.equal(session.stage, 'failed');
  assert.match(session.error, /join the meeting/i);
});

test('a broken sign-in stops the join before anything starts', async () => {
  const { instance, children } = launcher();
  instance.account.onBehalfToken = async () => { throw new Error('Sign in with Zoom again.'); };
  const view = await instance.start({ meeting: '81234567890' });
  assert.equal(view.stage, 'failed');
  assert.equal(children.length, 0);
});

test('Leave while the token is being fetched ends the session quietly', async () => {
  const { instance, children } = launcher();
  let fail;
  instance.account.onBehalfToken = () => new Promise((_, reject) => { fail = reject; });
  const starting = instance.start({ meeting: '81234567890' });
  await tick();
  instance.stop([...instance.sessions.keys()][0]);
  fail(new Error('Zoom did not give a token.'));
  const view = await starting;
  assert.equal(view.stage, 'ended');
  assert.equal(view.error, null);
  assert.equal(children.length, 0);
});

test('a session that cannot be spawned fails instead of holding its slot', async () => {
  const { instance } = launcher();
  instance.spawnChild = () => { throw new TypeError('bad env'); };
  assert.equal((await instance.start({ meeting: '81234567890' })).stage, 'failed');
  instance.spawnChild = (cmd, args, options) => new FakeChild(options.env);
  assert.equal((await instance.start({ meeting: '81234567890' })).stage, 'starting');
});

test('sessions stop with the launcher process, not with a dev-server restart', async () => {
  const { instance, children } = launcher();
  await instance.start({ meeting: '81234567890' });
  assert.equal(children[0].env.SPARKIE_STOP_ON_STDIN_CLOSE, '1');
  // Vite closes its server and loads the config again; the meeting goes on under the new launcher.
  const httpServer = new EventEmitter();
  launcherApi(5178, instance).configureServer({ httpServer, middlewares: { use() {} } });
  httpServer.emit('close');
  assert.deepEqual(children[0].killed, []);
  const next = new Launcher({ account: instance.account, sessions: instance.sessions });
  const [session] = (await next.list()).sessions;
  assert.equal(session.number, '81234567890');
  next.stop(session.id);
  assert.deepEqual(children[0].killed, ['SIGTERM']);
});

test('simultaneous joins refresh the rotating token once, and sign-out is not undone', async () => {
  let now = 1_000_000;
  let refreshes = 0;
  let release;
  const { account: zoom } = await account(async (url, options) => {
    if (url === 'https://zoom.us/oauth/token') {
      if (options.body.get('grant_type') === 'refresh_token') {
        refreshes += 1;
        await new Promise(resolve => { release = resolve; });
        return response(200, { access_token: `a${refreshes + 1}`, refresh_token: `r${refreshes + 1}`, expires_in: 3600 });
      }
      return response(200, { access_token: 'a1', refresh_token: 'r1', expires_in: 3600 });
    }
    if (url.startsWith('https://api.zoom.us/v2/users/me/token')) return response(200, { token: 'obf' });
    return response(404, {});
  }, () => now);
  const login = new URL(zoom.loginUrl('http://localhost:5178'));
  await zoom.finish({ code: 'c', state: login.searchParams.get('state') });
  now += 3600 * 1000;
  const both = Promise.all([zoom.accessToken(), zoom.accessToken()]);
  while (!release) await tick();
  const signingOut = zoom.signOut();
  release();
  const tokens = await both;
  await signingOut;
  assert.equal(refreshes, 1);
  assert.deepEqual(tokens, ['a2', 'a2']);
  assert.deepEqual(await zoom.status(), { configured: true, signedIn: false, name: null });
  await assert.rejects(stat(zoom.file));
});

test('recording stages and missing configuration read correctly', async () => {
  const { instance, children } = launcher();
  await instance.start({ meeting: '81234567890' });
  children[0].say({ type: 'zoom_join_progress', native_stage: 'RECORDING_GRANTED', meeting_state_name: 'in_meeting' });
  await tick();
  assert.equal((await instance.list()).sessions[0].stage, 'joining');
  children[0].say({ type: 'configuration_error', missing: ['OPENAI_API_KEY'] });
  await tick();
  children[0].exit(1);
  await tick(); await tick();
  const session = (await instance.list()).sessions[0];
  assert.equal(session.stage, 'failed');
  assert.equal(session.error, 'Missing in .env: OPENAI_API_KEY');
});

test('the launcher routes come before the other /api handlers and only answer this computer', async () => {
  const config = (await import('./vite.config.mjs')).default;
  assert.equal(config.plugins[0].name, 'sparkie-launcher');
  const { launcherApi } = await import('./launcher.mjs');
  let handler;
  const { instance } = launcher();
  launcherApi(5178, instance).configureServer({ middlewares: { use: (prefix, fn) => { assert.equal(prefix, '/api/zoom'); handler = fn; } } });
  async function call({ method = 'GET', url = '/sessions', host = 'localhost:5178', address = '127.0.0.1', origin, body } = {}) {
    const req = new PassThrough();
    Object.assign(req, { method, url, headers: { host, ...(origin && { origin }), ...(body && { 'content-type': 'application/json' }) },
      socket: { remoteAddress: address } });
    req.end(body || '');
    const res = { code: 0, headers: {}, writeHead(code, headers) { this.code = code; this.headers = headers; }, end(text) { this.text = text; } };
    await handler(req, res);
    return res;
  }
  assert.equal((await call()).code, 200);
  assert.equal((await call({ address: '192.168.1.20' })).code, 403);
  assert.equal((await call({ host: '192.168.1.5:5178' })).code, 403);
  const post = { method: 'POST', url: '/sessions', body: JSON.stringify({ meeting: '81234567890' }) };
  assert.equal((await call({ ...post, origin: 'http://evil.example' })).code, 403);
  const started = await call({ ...post, origin: 'http://localhost:5178' });
  assert.equal(started.code, 200);
  assert.equal(JSON.parse(started.text).number, '81234567890');
});

test('Tencent invitations preserve opaque IDs and keep passcodes out of the canonical URL', () => {
  assert.deepEqual(parseWebMeeting('meeting.tencent.com/dw/Ab_c12?pwd=a%2Bb&from=test'),
    { platform: 'tencent', number: 'Ab_c12', link: 'https://meeting.tencent.com/dw/Ab_c12', passcode: 'a+b' });
  assert.equal(parseWebMeeting('https://meeting.tencent.com.example.org/dw/Ab_c12'), null);
  assert.throws(() => parseWebMeeting('https://meeting.tencent.com/download'));
  assert.equal(parseWebMeeting('https://vc.feishu.cn/w/123456789?lang=en-US').number, '123456789');
});

test('managed Meet shows callback failure without asking the user to sign in', async () => {
  const { instance, children } = launcher();
  await instance.start({ meeting: 'https://meet.google.com/abc-defg-hij' });
  children[0].say({ type: 'zoom_join_progress', native_stage: 'ATTENDEE_WAITING', meeting_state_name: 'connecting' });
  await tick();
  assert.equal((await instance.list()).sessions[0].stage, 'joining');
  children[0].say({ type: 'session_failed', reason: 'attendee_audio_timeout' });
  await tick();
  children[0].exit(1);
  await tick(); await tick();
  assert.match((await instance.list()).sessions[0].error, /callback/);
  assert.equal(children.length, 1);
});

test('native paste, retry and password privacy', async () => {
  const { instance, children } = launcher();
  const first = await instance.start({meeting: 'Join Zoom Meeting\nhttps://us02web.zoom.us/j/81234567890?pwd=Hidden.1\nPasscode: fallback'});
  assert.equal(children[0].env.ZOOM_MEETING_PASSWORD, 'Hidden.1');
  assert.ok(!JSON.stringify(first).includes('Hidden'));
  await assert.rejects(instance.retry(first.id), /Refresh/);
  children[0].exit(1);
  await tick(); await tick();
  const next = await instance.retry(first.id);
  assert.notEqual(first.id, next.id);
  assert.equal(children[1].env.ZOOM_MEETING_PASSWORD, 'Hidden.1');
  assert.equal((await instance.start({meeting:'Video call link: https://meet.google.com/abc-defg-hij\nOr dial by phone'})).platform, 'meet');
  await assert.rejects(instance.start({meeting:'https://meet.google.com/abc-defg-hij\nhttps://zoom.us/j/123456789'}), /multiple/);
});

test('hosted Zoom and Meet share one slot and require the owner credential', async t => {
  const { meetingHost } = await import('./meeting-host.mjs');
  const { instance, children, tokens } = launcher({token:'local-obf'});
  instance.privateHost = true;
  instance.backends = {zoom:'attendee',meet:'attendee'};
  const secret = 'x'.repeat(40);
  const origin = 'https://meetings.example';
  const server = meetingHost({origin,secret,launcher:instance});
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  t.after(() => server.close());
  const { request } = await import('node:http');
  const api = (path, data, key = secret, from = origin) => new Promise((resolve,reject) => {
    const req = request({hostname:'127.0.0.1',port:server.address().port,path:'/api/zoom/'+path,
      method:data ? 'POST':'GET',headers:{Host:'meetings.example', Origin:from, Authorization:'Bearer '+key, 'Content-Type':'application/json'}},
    res => { let text = ''; res.on('data', chunk => text += chunk); res.on('end', () => resolve([res.statusCode,text])); });
    req.on('error', reject); req.end(data ? JSON.stringify(data) : undefined);
  });
  assert.equal((await api('sessions',null,'invalid'))[0],401);
  assert.equal((await api('login'))[0],404);
  assert.equal((await api('sessions',{},secret,'https://outside.example'))[0],403);
  assert.equal((await api('sessions',{meeting:'https://vc.feishu.cn/j/123456789'}))[0],400);
  const [status,text] = await api('sessions',{meeting:'Zoom 会议\n会议号：812 3456 7890\n密码：Secret'});
  assert.equal(status,200);
  assert.ok(!text.includes('Secret'));
  assert.deepEqual(tokens,[]);
  assert.equal(children[0].env.ZOOM_MEETING_PASSWORD,'Secret');
  assert.equal(children[0].env.SPARKIE_ZOOM_BACKEND,'attendee');
  assert.equal(children[0].env.SPARKIE_TASK_BACKEND,'off');
  assert.equal((await api('sessions',{meeting:'abc-defg-hij'}))[0],400);
  assert.equal((await api('stop',{id:JSON.parse(text).id}))[0],200);
  children[0].exit(0);
  await tick(); await tick();
  assert.equal((await api('sessions',{meeting:'abc-defg-hij'}))[0],200);
  assert.equal(children[1].env.SPARKIE_MEET_BACKEND,'attendee');
});

test('private Mac host reuses operator identity, keeps tools off and limits meetings', async () => {
  const {instance, children, tokens} = launcher({token:'host'});
  instance.privateHost = true;
  await assert.rejects(instance.start({meeting:'81234567890'}), /managed bots only/);
  instance.macHost = true;
  assert.equal((await instance.list()).account.configured, false);
  await instance.start({meeting:'81234567890'});
  assert.deepEqual(tokens, ['81234567890']);
  assert.equal(children[0].env.SPARKIE_TASK_BACKEND, 'off');
  assert.equal(children[0].env.SPARKIE_ZOOM_BOARD, 'off');
  assert.equal(children[0].env.SPARKIE_ZOOM_BACKEND, 'native');
  await assert.rejects(instance.start({meeting:'abc-defg-hij'}), /busy/);
  children[0].exit(0);
  await tick(); await tick();
  await instance.start({meeting:'abc-defg-hij'});
  assert.equal(children[1].env.SPARKIE_MEET_BACKEND,'browser');
  children[1].exit(0);
});
