// The page's two interactions: starting the film, and picking a part of the architecture to read about.

// The film sits behind one large button until it is started, so it reads as a film and not a picture.
// Without this script the video keeps its own controls.
const film = document.getElementById('film'), start = document.getElementById('play');
film.controls = false;
start.hidden = false;
start.addEventListener('click', () => { start.hidden = true; film.controls = true; film.play(); });
film.addEventListener('ended', () => { film.controls = false; start.hidden = false; });

const parts = {
  zoom: ['Zoom', 'Zoom gives every participant their own audio stream, through a small macOS helper we built on the Zoom Meeting SDK.'],
  transcript: ['Transcript', 'Sparkie transcribes each stream separately, so every line of the transcript comes with a name attached.'],
  wake: ['Wake check', 'A wake check reads each new line together with the eight before it and decides in a fraction of a second whether it’s meant for Sparkie, and only then is the voice allowed to reply.'],
  voice: ['Voice', 'One GPT-Realtime-2.1 session does all the talking. It pauses as soon as someone starts speaking, stops if that turns out to be real speech, and picks up again if it was only noise.'],
  watches: ['Fast watches', 'The scout takes a few seconds per call, which is far too slow for live conversation, so it leaves quick yes/no checks on every new line. They drop a remark once it no longer fits, release one when its cue arrives, or start work the moment the right person says yes.'],
  queue: ['Speech queue', 'The remarks the scout prepared wait here for the right moment, and each one is checked against the latest state of the meeting right before Sparkie says it.'],
  scout: ['Scout', 'The scout follows the whole meeting, keeps a list of open needs and who owns each one, starts work on the ones nobody owns, and lines up remarks for later.'],
  workers: ['Workers', 'Codex or Claude coding agents research, draft and write code in parallel while the conversation goes on, and you can redirect or cancel them by voice.'],
};
const nodes = [...document.querySelectorAll('.node')], tabs = document.getElementById('parts'), text = document.getElementById('part-text');
function pick(part) {
  text.textContent = parts[part][1];
  for (const el of [...nodes, ...tabs.children]) el.setAttribute('aria-pressed', String(el.dataset.part === part));
}
for (const [part, [name]] of Object.entries(parts)) {
  const tab = Object.assign(document.createElement('button'), { type: 'button', textContent: name });
  tab.dataset.part = part;
  tab.addEventListener('click', () => pick(part));
  tabs.append(tab);
}
for (const node of nodes) {
  node.addEventListener('click', () => pick(node.dataset.part));
  node.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick(node.dataset.part); } });
}
pick('wake');
