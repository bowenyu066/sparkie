import { defineConfig, loadEnv } from 'vite';
import { fileURLToPath } from 'node:url';
import { localApi } from './server.mjs';
import { multitrackApi } from './multitrack-server.mjs';
import { rehearsalPages } from './rehearsal-pages.mjs';
import { Launcher, launcherApi } from './launcher.mjs';

const port = Number(process.env.SPARKIE_WEB_PORT || 5178);
const env = loadEnv('', fileURLToPath(new URL('../', import.meta.url)), 'SPARKIE_');
const workspaceServer = process.env.SPARKIE_WORKSPACE_SERVER || env.SPARKIE_WORKSPACE_SERVER || '127.0.0.1:8790';
// Vite restarts its server whenever a file the config imports looks changed, even untouched. A meeting
// must outlive that: the sessions live for the whole node process, and a new launcher takes them over.
// They end with the process itself, when their stdin closes.
const sessions = (globalThis.__sparkieLauncherSessions ??= new Map());
export default defineConfig({
  // The launcher first: localApi answers every other /api path itself, with a 404.
  plugins: [launcherApi(port, new Launcher({ workspaceServer, sessions })), localApi(port), multitrackApi(port), rehearsalPages()],
  build: { rollupOptions: { input: ['index.html', 'multitrack.html', 'dashboard.html', 'join.html'] } },
  server: { host: '0.0.0.0', port, strictPort: true, open: false,
    proxy: { '/workspace-api': { target: `http://${workspaceServer}`, ws: true,
      rewrite: path => path.replace(/^\/workspace-api/, '') } }
  },
});
