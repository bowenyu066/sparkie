// Single-owner control API for the native client. Terminate HTTPS at a reverse
// proxy on this machine. Never expose the Vite or workspace servers.
import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { timingSafeEqual } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { Launcher, launcherApi } from './launcher.mjs';

export function meetingHost({ origin, secret, launcher = new Launcher({
  privateHost: true, backends: { zoom: 'attendee', meet: 'attendee' },
}) }) {
  if (!origin?.startsWith('https://') || new URL(origin).origin !== origin ||
      !/^[A-Za-z0-9_-]{32,128}$/.test(secret || '')) throw new Error('Configure HTTPS origin and a long random access key.');
  const key = Buffer.from('Bearer ' + secret);
  let handle;
  launcherApi(null, launcher, origin).configureServer({ middlewares: { use(_, fn) { handle = fn; } } });
  const server = createServer((req, res) => {
    res.setHeader('Cache-Control', 'no-store');
    const auth = Buffer.from(req.headers.authorization || '');
    if (auth.length !== key.length || !timingSafeEqual(auth, key)) {
      res.writeHead(401); res.end(); return;
    }
    if (!/^\/api\/zoom\/(sessions|stop|retry)$/.test(req.url)) {
      res.writeHead(404); res.end(); return;
    }
    req.url = req.url.slice('/api/zoom'.length);
    handle(req, res).catch(() => { if (!res.headersSent) res.writeHead(500); res.end(); });
  });
  server.on('close', () => launcher.stopAll());
  return server;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const env = process.env;
  const mode = env.SPARKIE_HOST_MODE || 'attendee';
  if (!['attendee','mac'].includes(mode)) throw new Error('Invalid host mode');
  const macHost = mode === 'mac';
  if (macHost && process.platform !== 'darwin') throw new Error('Mac mode requires macOS');
  if (!macHost) {
    for (const key of ['ATTENDEE_API_KEY','SPARKIE_ATTENDEE_CALLBACK','OPENAI_API_KEY']) {
      if (!env[key]) throw new Error('Missing ' + key);
    }
  }
  const secret = env.SPARKIE_HOST_PASSWORD_FILE
    ? readFileSync(env.SPARKIE_HOST_PASSWORD_FILE, 'utf8').trim() : env.SPARKIE_HOST_PASSWORD;
  delete env.SPARKIE_HOST_PASSWORD;
  delete env.SPARKIE_HOST_PASSWORD_FILE;
  const launcher = macHost ? new Launcher({
    privateHost:true, macHost:true, backends:{ zoom:'native', meet:'browser' },
  }) : undefined;
  const server = meetingHost({ origin: env.SPARKIE_HOST_ORIGIN, secret, launcher });
  server.listen(Number(env.SPARKIE_HOST_PORT || 8794), '127.0.0.1');
  for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, () => server.close());
}
