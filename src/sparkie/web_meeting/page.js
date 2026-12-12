// Runs inside the meeting page before any of its own scripts (see helper.py).
//
// It gives the page a microphone and camera that Sparkie controls, and copies every remote audio
// track out to the helper. Nothing here knows which meeting product the page belongs to.
//
//   page -> helper   window.__sparkieEmit(text), one-way (a CDP binding):
//                      T+|key            a remote audio track appeared
//                      T-|key            it ended, or its audio can no longer be read
//                      A|key|rate|ms|b64 mono PCM16 of that track ("mix" = all remote audio together);
//                                        ms = when its first sample was captured, on the page's clock
//                      V|state           the page started or stopped Sparkie's screen share
//                      L|text            log line
//   helper -> page   window.__sparkie.play(b64) / stop() / frame(b64) / idle(text)
(() => {
  'use strict';
  if (window.__sparkie) return;
  const emit = text => { try { if (window.__sparkieEmit) window.__sparkieEmit(text); } catch (_) { /* helper gone */ } };
  const S = window.__sparkie = { tracks: new Map(), next: 1, sources: new Set(), playHead: 0,
    share: null, cameraOn: false, title: 'Sparkie', image: null, picture: 0 };
  const RATE = 48000;
  const BATCH_MS = 40;

  let ac = null, micBus = null, micOut = null, mixBus = null;
  function audio() {
    if (ac) return ac;
    ac = new AudioContext({ sampleRate: RATE, latencyHint: 'interactive' });
    micBus = ac.createGain();
    micOut = ac.createMediaStreamDestination();
    micBus.connect(micOut);
    mixBus = ac.createGain();
    const mixOut = ac.createMediaStreamDestination();
    mixBus.connect(mixOut);
    // A silent, always-running source keeps both outputs producing frames when nothing else plays.
    const quiet = ac.createConstantSource();
    quiet.offset.value = 0;
    quiet.connect(micBus);
    quiet.connect(mixBus);
    quiet.start();
    ac.resume().catch(() => {});
    pump(mixOut.stream.getAudioTracks()[0], 'mix');
    return ac;
  }

  function base64(bytes) {
    let text = '';
    for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(text);
  }
  function unbase64(text) {
    const raw = atob(text);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    return bytes;
  }

  // Copy a track's audio out in ~40 ms batches of mono PCM16 at the track's own rate, until the
  // track's audio ends or `use.live` is turned off. Resolves to how many batches went out.
  async function pump(track, key, use = { live: true }) {
    let reader;
    try {
      reader = new MediaStreamTrackProcessor({ track, maxBufferSize: 500 }).readable.getReader();
    } catch (error) {
      emit('L|track_processor_failed ' + key + ' ' + error.name);
      return 0;
    }
    use.stop = () => { reader.cancel().catch(() => {}); };
    let rate = 0, pending = [], samples = 0, batches = 0, captured = '';
    const flush = () => {
      const out = new Int16Array(samples);
      let at = 0;
      for (const part of pending) { out.set(part, at); at += part.length; }
      pending = []; samples = 0;
      if (!use.live) return;   // nothing follows the track's T-
      S.sent = (S.sent || 0) + 1;
      batches++;
      emit('A|' + key + '|' + rate + '|' + captured + '|' + base64(new Uint8Array(out.buffer)));
    };
    try {
      for (;;) {
        const { value: frame, done } = await reader.read();
        if (done) break;
        if (!use.live) { frame.close(); break; }
        // Read everything before close(): a closed frame reports zero for all of it.
        const count = frame.numberOfFrames, frameRate = frame.sampleRate, stamp = frame.timestamp;
        const plane = new Float32Array(count);
        try { frame.copyTo(plane, { planeIndex: 0, format: 'f32-planar' }); } finally { frame.close(); }
        if (rate && rate !== frameRate && samples) flush();
        rate = frameRate;
        // The capture clock keeps running while this page is busy, so it tells the helper audio
        // that was queued behind a stall from audio that was never there.
        if (!samples) captured = Number.isFinite(stamp) ? String(Math.round(stamp / 1000)) : '';
        const pcm = new Int16Array(count);
        for (let i = 0; i < count; i++) {
          const v = Math.max(-1, Math.min(1, plane[i]));
          pcm[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
        }
        pending.push(pcm); samples += count;
        if (samples >= rate * BATCH_MS / 1000) flush();
      }
      if (samples) flush();
    } catch (error) {
      emit('L|track_read_failed ' + key + ' ' + error.name);
    }
    return batches;
  }

  // Every remote audio track is added to the mix (what Sparkie hears) for as long as it lives,
  // whether or not its own copy below can be read.
  const mixed = new Map();   // track -> its source in the mix and the element that keeps it flowing
  function mix(track) {
    if (mixed.has(track)) return;
    const context = audio();
    const stream = new MediaStream([track]);
    // Chrome feeds a remote WebRTC stream into Web Audio only while a media element also plays it.
    const sink = new Audio();
    sink.muted = true;
    sink.srcObject = stream;
    sink.play().catch(() => {});
    let node = null;
    try { node = context.createMediaStreamSource(stream); node.connect(mixBus); } catch (error) { emit('L|mix_source_failed ' + error.name); }
    mixed.set(track, { node, sink });
  }
  function unmix(track) {
    const held = mixed.get(track);
    if (!held) return;
    mixed.delete(track);
    try { if (held.node) held.node.disconnect(); } catch (_) { /* already gone */ }
    held.sink.srcObject = null;
  }

  // And it is copied out on its own (who is speaking).
  const DOCUMENT = Math.random().toString(36).slice(2, 6);   // keys stay apart across frames and reloads
  const tries = new WeakMap();   // readers started on a track that have not delivered any audio
  function capture(track) {
    if (!track || track.kind !== 'audio' || track.readyState === 'ended') return;
    mix(track);
    if (S.tracks.has(track.id)) return;
    // A live track whose reader stopped is picked up again by the sweep below, but one that
    // cannot be read at all is left alone after a few attempts (it stays in the mix).
    const tried = tries.get(track) || 0;
    if (tried >= 3) return;
    tries.set(track, tried + 1);
    const key = 't' + DOCUMENT + '.' + (S.next++);
    emit('T+|' + key);
    // However this track's own copy stops (the track ended, with or without its event; the reader
    // finished, failed or could not be made), the helper hears T- exactly once and the track is
    // no longer registered, so the helper never waits on a track that will not speak again.
    const use = { live: true, stop: null };
    const release = () => {
      if (track.readyState === 'ended') unmix(track);
      if (!use.live) return;
      use.live = false;
      if (S.tracks.get(track.id) === entry) S.tracks.delete(track.id);
      emit('T-|' + key);
      if (use.stop) use.stop();
    };
    const entry = { key, track, release };
    S.tracks.set(track.id, entry);
    track.addEventListener('ended', release, { once: true });
    pump(track, key, use).then(batches => { if (batches) tries.delete(track); }).finally(release);
  }

  const connections = new Set();
  function watch(pc) {
    connections.add(pc);
    pc.addEventListener('track', event => capture(event.track));
    pc.addEventListener('connectionstatechange', () => { if (pc.connectionState === 'closed') connections.delete(pc); });
  }
  for (const name of ['RTCPeerConnection', 'webkitRTCPeerConnection']) {
    const Native = window[name];
    if (!Native) continue;
    window[name] = new Proxy(Native, {
      construct(target, args, newTarget) {
        const pc = Reflect.construct(target, args, newTarget);
        try { watch(pc); } catch (_) { /* never break the page */ }
        return pc;
      },
    });
  }
  // Tracks that arrived without a track event this script saw, and tracks that ended without one
  // (closing a connection ends its tracks silently).
  setInterval(() => {
    for (const entry of [...S.tracks.values()]) if (entry.track.readyState === 'ended') entry.release();
    for (const track of [...mixed.keys()]) if (track.readyState === 'ended') unmix(track);
    for (const pc of connections) {
      if (pc.connectionState === 'closed') { connections.delete(pc); continue; }
      for (const receiver of pc.getReceivers()) capture(receiver.track);
    }
  }, 2000);

  // Sparkie's speech: 48 kHz mono PCM16, scheduled back to back on the microphone bus.
  S.play = text => {
    const context = audio();
    const bytes = unbase64(text || '');
    const pcm = new Int16Array(bytes.buffer, 0, bytes.length >> 1);   // half a sample is dropped
    // Nothing to play is not an error (Web Audio refuses an empty buffer): the queue is unchanged.
    if (!pcm.length) return Math.max(0, Math.round((S.playHead - context.currentTime) * 1000));
    const buffer = context.createBuffer(1, pcm.length, RATE);
    const data = buffer.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) data[i] = pcm[i] / 0x8000;
    const source = context.createBufferSource();
    source.buffer = buffer;
    source.connect(micBus);
    const at = Math.max(context.currentTime + 0.03, S.playHead);
    source.start(at);
    S.playHead = at + buffer.duration;
    S.sources.add(source);
    source.onended = () => S.sources.delete(source);
    return Math.round((S.playHead - context.currentTime) * 1000);  // ms of speech still to come
  };
  S.stop = () => {
    for (const source of S.sources) { try { source.stop(); } catch (_) { /* not started */ } }
    S.sources.clear();
    S.playHead = 0;
    return true;
  };

  // Sparkie's picture: one canvas feeds the camera and, on request, the screen share.
  const canvas = document.createElement('canvas');
  canvas.width = 1280; canvas.height = 720;
  const pen = canvas.getContext('2d');
  function draw() {
    if (S.image) {
      pen.fillStyle = '#ffffff';
      pen.fillRect(0, 0, canvas.width, canvas.height);
      const scale = Math.min(canvas.width / S.image.width, canvas.height / S.image.height);
      const w = S.image.width * scale, h = S.image.height * scale;
      pen.drawImage(S.image, (canvas.width - w) / 2, (canvas.height - h) / 2, w, h);
    } else {
      pen.fillStyle = '#14181f';
      pen.fillRect(0, 0, canvas.width, canvas.height);
      pen.fillStyle = '#f4f1ea';
      pen.font = '600 96px system-ui, sans-serif';
      pen.textAlign = 'center'; pen.textBaseline = 'middle';
      pen.fillText(S.title, canvas.width / 2, canvas.height / 2);
    }
    // captureStream only delivers a frame when the canvas changes; one pixel keeps it alive.
    pen.fillStyle = (draw.flip = !draw.flip) ? 'rgba(0,0,0,0.02)' : 'rgba(255,255,255,0.02)';
    pen.fillRect(0, 0, 1, 1);
  }
  draw();
  setInterval(draw, 500);
  // S.picture counts every change of picture. Decoding takes a moment, and a frame whose turn has
  // passed by then (idle() or a newer frame came meanwhile) must not put its picture back.
  S.frame = async text => {
    const turn = ++S.picture;
    try {
      const image = await createImageBitmap(new Blob([unbase64(text)], { type: 'image/jpeg' }));
      if (turn !== S.picture) { image.close(); return false; }
      if (S.image && S.image.close) S.image.close();
      S.image = image;
      draw();
      return true;
    } catch (_) { return false; }
  };
  S.idle = title => {
    S.picture++;
    if (S.image && S.image.close) S.image.close();
    S.image = null;
    if (title) S.title = title;
    draw();
    return true;
  };

  // For the helper's log and for tests: whether audio is flowing.
  S.status = () => ({ audio: ac ? ac.state : 'none', tracks: S.tracks.size, sent: S.sent || 0,
    playing: S.sources.size, sharing: !!S.share });

  function label(track, name, id) {
    const settings = track.getSettings.bind(track);
    try {
      Object.defineProperty(track, 'label', { get: () => name });
      track.getSettings = () => ({ ...settings(), deviceId: id, groupId: 'sparkie' });
    } catch (_) { /* cosmetic only */ }
    return track;
  }
  const media = navigator.mediaDevices;
  if (media) {
    media.getUserMedia = async (constraints = {}) => {
      audio();
      const stream = new MediaStream();
      if (constraints.audio) stream.addTrack(label(micOut.stream.getAudioTracks()[0].clone(), 'Sparkie voice', 'sparkie-mic'));
      if (constraints.video) stream.addTrack(label(canvas.captureStream(10).getVideoTracks()[0], 'Sparkie board', 'sparkie-cam'));
      if (!stream.getTracks().length) throw new TypeError('At least one of audio and video must be requested');
      return stream;
    };
    media.getDisplayMedia = async () => {
      const track = canvas.captureStream(10).getVideoTracks()[0];
      S.share = track;
      emit('V|sharing');
      track.addEventListener('ended', () => { if (S.share === track) { S.share = null; emit('V|stopped'); } });
      const stop = track.stop.bind(track);
      track.stop = () => { stop(); if (S.share === track) { S.share = null; emit('V|stopped'); } };
      return new MediaStream([track]);
    };
    const device = (kind, deviceId, name) => ({ kind, deviceId, groupId: 'sparkie', label: name,
      toJSON() { return { kind, deviceId, groupId: 'sparkie', label: name }; } });
    const list = media.enumerateDevices.bind(media);
    media.enumerateDevices = async () => {
      let outputs = [];
      try { outputs = (await list()).filter(d => d.kind === 'audiooutput'); } catch (_) { /* none */ }
      return [device('audioinput', 'sparkie-mic', 'Sparkie voice'), device('videoinput', 'sparkie-cam', 'Sparkie board'), ...outputs];
    };
  }
})();
