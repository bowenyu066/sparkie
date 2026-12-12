"""Who is speaking on each remote audio track of a browser meeting.

A browser meeting delivers a few audio tracks that carry whoever is loudest, with no name attached,
and the page shows which participants are speaking. This module cuts each track into bursts of
sound and gives every burst to one participant, using the page's speaking marks as hints. With one
other person in the meeting the answer is exact; with several it is a best match, and overlapping
speech on a single track goes to one of the speakers.

Pure logic: no browser, no clock of its own (callers pass monotonic seconds). The caller feeds every
chunk, passes on the page's participant list a few times a second with hints() and then calls
expire(), which ends what a track that went silent without a word left open.

Every frame handed out carries a start time in helper-clock milliseconds; for one participant these
never repeat or go back, whichever tracks and bursts the frames came from.
"""
from collections import deque
from dataclasses import dataclass, field

import numpy as np

LEVEL = 250          # RMS of 16-bit samples that counts as sound (about -42 dBFS)
ONSET_MS = 40        # this much sound in a row starts a burst
RELEASE_MS = 700     # this much quiet ends it
PREROLL_MS = 240     # audio kept from before the burst was noticed
SETTLE_S = 0.35      # with several people marked as speaking, wait this long before choosing
HOLD_S = 0.9         # longest a burst waits for a speaking mark before falling back
RECENT_S = 0.5       # a mark this long before the burst still counts for it
REUSE_S = 15.0       # a track's last speaker is the fallback for this long
SWITCH_QUIET_S = 1.5  # the bound speaker's mark has been off this long ...
SWITCH_STEADY_S = 0.4  # ... and another's on this long: the track changed hands
TIE_S = 0.2          # marks that began this close together fit a burst equally well
DRIFT_MS = 250       # a track's sample clock may sit this far from the helper clock
BACKLOG_MS = 5000    # the most audio the page can have queued behind a stall
CATCH_UP_S = 1.0     # a queue drains faster than this; still behind after it, the audio was never sent
FORGET_S = 60.0      # a track with no audio at all for this long is gone
RELEASE_S = RELEASE_MS / 1000
UNKNOWN = 'Unknown speaker'


@dataclass
class Participant:
    key: str
    uid: int
    name: str
    is_self: bool = False
    present: bool = True
    speaking: bool = False
    speaking_since: float | None = None   # when the mark last turned on
    spoke_at: float | None = None         # when the mark was last seen on


@dataclass
class Track:
    key: str
    cursor_ms: float | None = None    # end of the last frame on the helper clock
    fed_at: float = 0.0               # when the last chunk arrived
    late_since: float | None = None   # since when the sample clock has been well behind the helper clock
    captured_end: float | None = None  # end of the last chunk on the page's capture clock, when it gives one
    moved: int = 0                    # times the sample clock was set anew: audio across one is not continuous
    cut: tuple | None = None          # (moved, quiet ms since) of a burst that elapsed time ended, not quiet audio
    after_cut: bool = False           # this burst began where such a burst stopped, with no pause between
    ring: deque = field(default_factory=deque)
    ring_ms: float = 0.0
    active: bool = False
    loud_ms: float = 0.0
    quiet_ms: float = 0.0
    onset: float = 0.0
    uid: int | None = None
    held: list = field(default_factory=list)
    last_uid: int | None = None
    last_end: float | None = None


class Attribution:
    def __init__(self):
        self.participants = {}   # key -> Participant
        self.tracks = {}
        self.next_uid = 1
        self.changed = True      # the roster differs from the last one taken
        self.sent = {}           # uid -> (end of their last frame in ms, its stamp)

    # --- roster -------------------------------------------------------------------------------
    def _participant(self, key, name, is_self=False):
        person = self.participants.get(key)
        if person is None:
            person = self.participants[key] = Participant(key, self.next_uid, name, is_self)
            self.next_uid += 1
            self.changed = True
        return person

    def hints(self, people, now):
        """The page's current participant list: dicts with key, name, self, speaking."""
        seen = set()
        for entry in people:
            key = str(entry.get('key') or '')
            if not key or key in seen:
                continue
            seen.add(key)
            name = str(entry.get('name') or '').strip()[:256]
            person = self._participant(key, name, bool(entry.get('self')))
            if (name and name != person.name) or not person.present or person.is_self != bool(entry.get('self')):
                person.name = name or person.name
                person.present, person.is_self = True, bool(entry.get('self'))
                self.changed = True
            speaking = bool(entry.get('speaking')) and not person.is_self
            if speaking and not person.speaking:
                person.speaking_since = now
            if speaking:
                person.spoke_at = now
            person.speaking = speaking
        for key, person in self.participants.items():
            if not person.present or key in seen:
                continue
            if key.startswith('unknown:') and key[8:] in self.tracks:
                # Not on the page's list. It stays while its track lives and it made a sound lately,
                # so one being heard now, or whose words are still being worked out, is not dropped.
                if now * 1000 - self.sent.get(person.uid, (0, 0))[0] < REUSE_S * 1000:
                    continue
            person.present = person.speaking = False
            self.changed = True

    def roster(self):
        """Entries for the bridge's participant list; clears the changed flag."""
        self.changed = False
        return [{'user_id': p.uid, 'name': p.name, 'is_self': p.is_self}
                for p in self.participants.values() if p.present]

    # --- audio --------------------------------------------------------------------------------
    def drop(self, key, now):
        """The track ended; returns the frames of an unfinished burst."""
        track = self.tracks.pop(key, None)
        if track is None or not track.active:
            return []
        return self._end(track, now, now)

    def expire(self, now):
        """Call a few times a second; returns frames like feed().

        A burst normally ends on the quiet audio that follows it. A track that just stops delivering
        (its reader failed, its connection closed without a word) sends no such audio, and would hold
        its burst and its speaker for good: after a pause's worth of nothing at all, the burst is over.
        """
        out = []
        for key, track in list(self.tracks.items()):
            if track.active and now - track.fed_at > RELEASE_S:
                out += self._end(track, track.fed_at, now, cut=True)
            if now - track.fed_at > FORGET_S:
                del self.tracks[key]
        return out

    def feed(self, key, pcm, now, captured=None):
        """One chunk of 32 kHz mono PCM16 from a track. Returns [(uid, timestamp_ms, pcm)] to pass on.

        captured: when the chunk's first sample was captured, in ms on the page's own clock, if the
        page says. Only differences between a track's chunks are used."""
        track = self.tracks.get(key)
        if track is None:
            track = self.tracks[key] = Track(key, fed_at=now)
        # Elapsed time, not only fed audio, ends a burst (see expire).
        out = (self._end(track, track.fed_at, now, cut=True)
               if track.active and now - track.fed_at > RELEASE_S else [])
        track.fed_at = now
        duration = len(pcm) / 64
        start = self._clock(track, duration, now, captured)
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
        loud = len(samples) > 0 and float(np.sqrt(np.mean(samples * samples))) >= LEVEL
        track.ring.append((start, pcm))
        track.ring_ms += duration
        while track.ring_ms - len(track.ring[0][1]) / 64 >= PREROLL_MS:
            track.ring_ms -= len(track.ring.popleft()[1]) / 64
        if not track.active:
            track.loud_ms = track.loud_ms + duration if loud else 0.0
            if track.cut is not None and not loud:
                track.cut = (track.cut[0], track.cut[1] + duration)
            if track.loud_ms < ONSET_MS:
                return out
            track.active, track.onset, track.quiet_ms, track.uid = True, now, 0.0, None
            track.held = list(track.ring)
            track.after_cut = (track.cut is not None and track.cut[0] == track.moved
                               and track.cut[1] < RELEASE_MS and track.last_uid is not None)
            track.cut = None
            self._resume(track, now)
            return out + self._flush(track, now)
        track.quiet_ms = 0.0 if loud else track.quiet_ms + duration
        if track.uid is None:
            track.held.append((start, pcm))
            out += self._flush(track, now)
        else:
            self._switch(track, now, loud)
            out += self._send(track.uid, [(start, pcm)])
        if track.quiet_ms >= RELEASE_MS:
            out += self._end(track, now, now)
        return out

    def _clock(self, track, duration, now, captured=None):
        """Where this chunk starts on the track's sample clock, which is kept near the helper clock.

        A chunk cannot arrive before it was captured, only later. When the page stalls, its queue then
        arrives in one go: the sample clock falls behind and catches up by itself, and moving it would
        stamp that audio too late and the next too early. So it moves forward only when no queue can
        explain the distance, or when the distance has lasted longer than a queue takes to drain, and
        back only between bursts, where nothing is being handed out. A page that gives capture times
        settles it at once: a hole in them is audio that was never there, however it arrived.
        """
        now_ms = now * 1000
        behind = None if track.cursor_ms is None else now_ms - track.cursor_ms - duration
        hole = (captured is not None and track.captured_end is not None
                and captured - track.captured_end > DRIFT_MS)
        track.captured_end = None if captured is None else captured + duration
        late = behind is not None and DRIFT_MS < behind <= BACKLOG_MS
        if not late:
            track.late_since = None
        elif track.late_since is None:
            track.late_since = now
        if (behind is None or behind > BACKLOG_MS or (late and (hole or now - track.late_since >= CATCH_UP_S))
                or (behind < -DRIFT_MS and not track.active)):
            track.cursor_ms, track.late_since = now_ms - duration, None
            track.moved += 1
        start = max(0.0, track.cursor_ms)
        track.cursor_ms += duration
        return start

    def _send(self, uid, frames):
        """Stamps a participant's frames. They are laid end to end: one never starts before their last
        one ended. Two tracks can carry the same person in turn, and a burst that was held is older
        than what another track has already sent for them."""
        end, last = self.sent.get(uid, (0.0, -1))
        out = []
        for start, pcm in frames:
            start = max(start, end)
            last = max(round(start), last + 1)
            end = start + len(pcm) / 64
            out.append((uid, last, pcm))
        self.sent[uid] = (end, last)
        return out

    def _end(self, track, when, now, cut=False):
        """The burst is over: what was still held goes out and its speaker is free again.

        cut: no quiet audio ended it, the clock did (nothing came for a pause's length). That is a
        track that stopped, or a page that stood still with its audio queued; see _resume."""
        out = self._flush(track, now, force=True) if track.uid is None else []
        track.cut = (track.moved, track.quiet_ms) if cut else None
        track.active, track.loud_ms = False, 0.0
        track.last_uid, track.last_end, track.uid = track.uid, when, None
        # The quiet tail has gone out; kept, it would go out again as the next burst's preroll.
        track.ring.clear()
        track.ring_ms = 0.0
        return out

    def _flush(self, track, now, force=False):
        uid = track.uid if track.uid is not None else self._choose(track, now, force)
        if uid is None:
            return []
        track.uid = uid
        held, track.held = track.held, []
        return self._send(uid, held)

    def _resume(self, track, now):
        """A burst starting on a track whose last one was cut by the clock. When the audio then goes
        on where it stopped (the sample clock never had to be set anew, and no pause's worth of quiet
        lies between), the page only stood still: it is the same speech, so it stays with its speaker
        instead of being matched again against marks that have moved on meanwhile. Only the page's
        capture times can show that; without them the burst is matched, and _nearest leans the same way."""
        if not track.after_cut or track.captured_end is None:
            return
        person = next((p for p in self._free(track, now) if p.uid == track.last_uid), None)
        if person is None:
            person = next((p for p in self.participants.values()
                           if p.uid == track.last_uid and p.present and p.key.startswith('unknown:')), None)
        if person is not None:
            track.uid = person.uid

    def _free(self, track, now):
        # A track whose audio has stopped no longer holds its speaker, whether or not expire() got to it.
        taken = {other.uid for other in self.tracks.values()
                 if other is not track and other.active and other.uid is not None
                 and now - other.fed_at <= RELEASE_S}
        return [p for p in self.participants.values()
                if p.present and not p.is_self and not p.key.startswith('unknown:') and p.uid not in taken]

    def _choose(self, track, now, force):
        free = self._free(track, now)
        others = [p for p in self.participants.values()
                  if p.present and not p.is_self and not p.key.startswith('unknown:')]
        if len(others) == 1 and free:
            return free[0].uid   # one other person in the meeting: it is them
        marked = [p for p in free if p.speaking or (p.spoke_at is not None and p.spoke_at >= track.onset - RECENT_S)]
        if len(marked) == 1:
            return marked[0].uid
        waited = now - track.onset
        if marked and (force or waited >= SETTLE_S):
            return self._nearest(track, marked, now).uid
        if not marked and (force or waited >= HOLD_S):
            if len(free) == 1:
                return free[0].uid
            if (track.last_uid is not None and track.last_end is not None and now - track.last_end < REUSE_S
                    and any(p.uid == track.last_uid for p in free)):
                return track.last_uid
            unknown = self._participant('unknown:' + track.key, UNKNOWN)
            if not unknown.present:
                unknown.present = self.changed = True
            return unknown.uid
        return None

    def _nearest(self, track, marked, now):
        """Of several marked people, the one whose mark began nearest the burst's start.

        When people start together on different tracks their marks begin together too (the page is
        only read a few times a second), and timing cannot say whose voice is on which track. Among
        those equally near, the track's history decides: first the person it last carried, then
        anyone no other track is carrying or last carried, then the order of the list. A burst that
        goes on from one the clock cut (see _resume) stays with that burst's speaker if they are marked.
        """
        if track.after_cut and any(p.uid == track.last_uid for p in marked):
            return next(p for p in marked if p.uid == track.last_uid)

        def distance(person):
            return abs((person.speaking_since if person.speaking_since is not None else now) - track.onset)
        best = min(distance(p) for p in marked)
        elsewhere = {other.uid if other.active and other.uid is not None else other.last_uid
                     for other in self.tracks.values() if other is not track}
        return min((p for p in marked if distance(p) - best <= TIE_S),
                   key=lambda p: (p.uid != track.last_uid, p.uid in elsewhere, distance(p)))

    def _switch(self, track, now, loud):
        """A burst that should change hands while it lasts: one track carrying several people in turn
        (a platform that mixes them), or sound given to the unknown speaker before any mark came."""
        bound = next((p for p in self.participants.values() if p.uid == track.uid), None)
        if not loud or bound is None or bound.speaking:
            return
        if not bound.key.startswith('unknown:'):
            # A named speaker is only given up once their own mark has been off for a while.
            if bound.spoke_at is not None and now - bound.spoke_at < SWITCH_QUIET_S:
                return
            if bound.spoke_at is None and now - track.onset < SWITCH_QUIET_S:
                return
        steady = [p for p in self._free(track, now) if p is not bound and p.speaking
                  and p.speaking_since is not None and now - p.speaking_since >= SWITCH_STEADY_S]
        if len(steady) == 1:
            track.uid = steady[0].uid
