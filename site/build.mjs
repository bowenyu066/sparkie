// Assembles the public page into build/site: this folder's files, the meeting board built so that it
// plays the recorded meeting in site/demo from any path, and the pictures and typeface the repository
// already holds.
// Usage: node site/build.mjs   (after `npm --prefix frontend ci`)
import { createRequire } from 'node:module';
import { cpSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { join } from 'node:path';

const root = fileURLToPath(new URL('..', import.meta.url));
const frontend = join(root, 'frontend'), out = join(root, 'build', 'site');
const { build } = await import(pathToFileURL(createRequire(join(frontend, 'package.json')).resolve('vite')).href);

rmSync(out, { recursive: true, force: true });
mkdirSync(join(out, 'board', 'demo'), { recursive: true });
await build({ configFile: false, root: frontend, base: './', publicDir: false, logLevel: 'warn',
  build: { outDir: join(out, 'board'), emptyOutDir: false, rollupOptions: { input: join(frontend, 'dashboard.html') } } });
renameSync(join(out, 'board', 'dashboard.html'), join(out, 'board', 'index.html'));
// The board asks Google for its typeface; the page serves the same one itself.
const board = join(out, 'board', 'index.html');
const html = readFileSync(board, 'utf8');
const local = html.replace(/<link rel="preconnect"[^>]*>\s*/, '').replace(/(<link id="font-link" rel="stylesheet" href=")[^"]*"/, '$1../font.css"');
if (local === html || local.includes('fonts.googleapis.com')) throw new Error('the board no longer loads its font the way this script expects');
writeFileSync(board, local);
// The recorded meeting the page plays: its timeline and its sound.
cpSync(join(root, 'site', 'demo'), join(out, 'board', 'demo'), { recursive: true });

for (const name of ['index.html', 'site.css', 'site.js', 'font.css']) cpSync(join(root, 'site', name), join(out, name));
// The film, its poster and the stills cut from it.
cpSync(join(root, 'site', 'media'), join(out, 'media'), { recursive: true });
mkdirSync(join(out, 'assets'));
for (const name of ['mac-app.png', 'duplex-mpe.png', 'sparkie-symbol.svg']) cpSync(join(root, 'docs', 'assets', name), join(out, 'assets', name));
for (const name of ['SchibstedGrotesk.ttf', 'SchibstedGrotesk-OFL.txt']) cpSync(join(root, 'native', 'Sparkie', name), join(out, 'assets', name));
writeFileSync(join(out, '.nojekyll'), '');
console.log(`built ${out}`);
