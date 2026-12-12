"""Which participant a burst of sound on a browser track belongs to; pure logic, no browser."""
import random
import unittest

import numpy as np

from sparkie.web_meeting.attribution import Attribution, BACKLOG_MS, CATCH_UP_S, FORGET_S, HOLD_S, REUSE_S, UNKNOWN

CHUNK = .04
LOUD = (np.sin(np.arange(1280) / 8) * 6000).astype('<i2').tobytes()
OTHER = (np.sin(np.arange(1280) / 5) * 4000).astype('<i2').tobytes()   # a second voice, told apart by its bytes
QUIET = bytes(2560)
THREE = (('me', 'Sparkie'), ('a', 'Alice'), ('b', 'Bob'))


def people(*entries):
    return [{'key': key, 'name': name, 'self': key == 'me', 'speaking': speaking} for key, name, speaking in entries]


def three(*speaking):
    """Sparkie, Alice and Bob, with a speaking mark on the given keys."""
    return people(*((key, name, key in speaking) for key, name in THREE))


def rising(test, frames):
    """Stamps handed out for one participant never repeat or go back."""
    last = {}
    for uid, stamp, _ in frames:
        test.assertGreater(stamp, last.get(uid, -1), f'participant {uid}')
        last[uid] = stamp


class Meeting:
    """Feeds 40 ms chunks on a clock and collects (participant name, ms) of what comes out."""
    def __init__(self):
        self.a = Attribution()
        self.now = 100.0
        self.out = []

    def step(self, seconds, tracks=(), marks=None, stopped=()):
        """Tracks named in `tracks` carry sound and the others quiet; `stopped` ones deliver nothing."""
        for _ in range(round(seconds / CHUNK)):
            if marks is not None:
                self.a.hints(marks, self.now)
                self.out += self.a.expire(self.now)    # as the helper does after every look at the page
            for key in sorted((self.a.tracks.keys() | set(tracks)) - set(stopped)):
                self.out += self.a.feed(key, LOUD if key in tracks else QUIET, self.now)
            self.now += CHUNK

    def names(self):
        return [entry['name'] for entry in self.a.roster()]

    def heard(self):
        names = {p.uid: p.name for p in self.a.participants.values()}
        totals = {}
        for uid, _, pcm in self.out:
            totals[names[uid]] = totals.get(names[uid], 0) + len(pcm) // 64
        return totals


class AttributionTests(unittest.TestCase):
    def test_batched_callbacks_do_not_rewind_audio(self):
        a = Attribution()
        a.hints(people(('alice', 'Alice', True)), 1.)
        frames = [frame for _ in range(16) for frame in a.feed('mic', LOUD, 1.)]
        self.assertEqual([stamp for _, stamp, _ in frames], [960 + i * 40 for i in range(16)])

    def test_one_other_person_needs_no_mark(self):
        m = Meeting()
        m.step(.2, marks=people(('me', 'Sparkie', False), ('a', 'Alice', False)))
        m.step(1.0, tracks=['t1'])
        self.assertEqual(list(m.heard()), ['Alice'])
        self.assertGreaterEqual(m.heard()['Alice'], 1000)   # nothing held back or lost

    def test_a_mark_that_arrives_late_still_names_the_whole_burst(self):
        m = Meeting()
        idle = people(('me', 'Sparkie', False), ('a', 'Alice', False), ('b', 'Bob', False))
        m.step(.2, marks=idle)
        m.step(.2, tracks=['t1'], marks=idle)                    # sound first
        self.assertEqual(m.out, [])                              # held: nobody is marked yet
        m.step(1.0, tracks=['t1'], marks=people(('me', 'Sparkie', False), ('a', 'Alice', False), ('b', 'Bob', True)))
        self.assertEqual(list(m.heard()), ['Bob'])
        self.assertGreaterEqual(m.heard()['Bob'], 1200)          # the held start came out too
        stamps = [stamp for _, stamp, _ in m.out]
        self.assertEqual(stamps, sorted(stamps))

    def test_two_tracks_two_people(self):
        m = Meeting()
        idle = people(('me', 'Sparkie', False), ('a', 'Alice', False), ('b', 'Bob', False))
        m.step(.2, marks=idle)
        m.step(1.0, tracks=['t1'], marks=people(('me', 'Sparkie', False), ('a', 'Alice', True), ('b', 'Bob', False)))
        both = people(('me', 'Sparkie', False), ('a', 'Alice', True), ('b', 'Bob', True))
        m.step(1.0, tracks=['t1', 't2'], marks=both)             # Bob starts over Alice on another track
        heard = m.heard()
        self.assertGreaterEqual(heard['Alice'], 1900)
        self.assertGreaterEqual(heard['Bob'], 900)
        self.assertNotIn(UNKNOWN, heard)

    def test_sound_nobody_is_marked_for_goes_to_an_unknown_speaker(self):
        m = Meeting()
        idle = people(('me', 'Sparkie', False), ('a', 'Alice', False), ('b', 'Bob', False))
        m.step(.2, marks=idle)
        m.step(HOLD_S + .4, tracks=['t1'], marks=idle)
        self.assertEqual(list(m.heard()), [UNKNOWN])
        self.assertTrue(any(entry['name'] == UNKNOWN for entry in m.a.roster()))

    def test_own_mark_is_never_a_speaker(self):
        m = Meeting()
        m.step(.2, marks=people(('me', 'Sparkie', True), ('a', 'Alice', False), ('b', 'Bob', False)))
        m.step(HOLD_S + .4, tracks=['t1'], marks=people(('me', 'Sparkie', True), ('a', 'Alice', False), ('b', 'Bob', False)))
        self.assertNotIn('Sparkie', m.heard())

    def test_one_mixed_track_follows_the_marks(self):
        m = Meeting()
        m.step(.2, marks=people(('me', 'Sparkie', False), ('a', 'Alice', False), ('b', 'Bob', False)))
        m.step(2.0, tracks=['mix'], marks=people(('me', 'Sparkie', False), ('a', 'Alice', True), ('b', 'Bob', False)))
        m.step(4.0, tracks=['mix'], marks=people(('me', 'Sparkie', False), ('a', 'Alice', False), ('b', 'Bob', True)))
        heard = m.heard()
        self.assertGreaterEqual(heard['Alice'], 2000)
        self.assertGreaterEqual(heard['Bob'], 1800)   # switched within about two seconds of the marks changing

    def test_roster_tracks_arrivals_departures_and_names(self):
        a = Attribution()
        a.hints(people(('me', 'Sparkie', False), ('a', 'Alice', False)), 1.0)
        self.assertTrue(a.changed)
        first = a.roster()
        self.assertEqual([(p['name'], p['is_self']) for p in first], [('Sparkie', True), ('Alice', False)])
        self.assertFalse(a.changed)
        a.hints(people(('me', 'Sparkie', False), ('a', 'Alice Chen', False), ('b', 'Bob', False)), 2.0)
        self.assertTrue(a.changed)
        self.assertEqual([p['name'] for p in a.roster()], ['Sparkie', 'Alice Chen', 'Bob'])
        a.hints(people(('me', 'Sparkie', False), ('b', 'Bob', False)), 3.0)
        self.assertEqual([p['name'] for p in a.roster()], ['Sparkie', 'Bob'])
        a.hints(people(('me', 'Sparkie', False), ('a', 'Alice Chen', False), ('b', 'Bob', False)), 4.0)
        again = {p['name']: p['user_id'] for p in a.roster()}
        self.assertEqual(again['Alice Chen'], first[1]['user_id'])   # the same person keeps their number

    def test_a_track_that_ends_mid_burst_hands_over_what_it_held(self):
        m = Meeting()
        idle = people(('me', 'Sparkie', False), ('a', 'Alice', False), ('b', 'Bob', False))
        m.step(.2, marks=idle)
        m.step(.2, tracks=['t1'], marks=idle)
        frames = m.a.drop('t1', m.now)
        self.assertTrue(frames)
        self.assertEqual(m.a.drop('t1', m.now), [])

    def test_a_track_that_stops_without_a_word_gives_up_its_speaker(self):
        for expiring in (True, False):   # with the helper's regular expire() calls, and without any
            m = Meeting()
            m.step(.2, marks=three())
            m.step(1.0, tracks=['t1'], marks=three('a'))
            self.assertEqual(list(m.heard()), ['Alice'])
            # t1 delivers nothing more and never says it ended; two minutes later Alice is on t2.
            for _ in range(3000):
                if expiring:
                    m.a.hints(three(), m.now)
                    m.out += m.a.expire(m.now)
                m.now += CHUNK
            start = len(m.out)
            m.step(1.0, tracks=['t2'], marks=three('a') if expiring else None, stopped=['t1'])
            if not expiring:
                m.a.hints(three('a'), m.now)
                m.step(.2, tracks=['t2'], stopped=['t1'])
            later = {uid for uid, _, _ in m.out[start:]}
            self.assertEqual(later, {next(p.uid for p in m.a.participants.values() if p.name == 'Alice')})
            rising(self, m.out)

    def test_a_held_burst_on_a_track_that_stops_is_handed_over_after_a_pause(self):
        m = Meeting()
        m.step(.2, marks=three())
        m.step(.2, tracks=['t1'], marks=three())
        self.assertEqual(m.out, [])                              # on hold: nobody is marked
        self.assertEqual(m.a.expire(m.now + .3), [])             # a pause this short is still the same burst
        frames = m.a.expire(m.now + .8)
        self.assertGreaterEqual(sum(len(pcm) for _, _, pcm in frames) // 64, 200)
        self.assertFalse(m.a.tracks['t1'].active)
        self.assertEqual(m.a.expire(m.now + 1.0), [])
        m.a.expire(m.now + FORGET_S + 1)
        self.assertNotIn('t1', m.a.tracks)                       # and a track with nothing at all is forgotten

    def test_a_burst_ends_on_elapsed_time_when_audio_comes_back_late(self):
        m = Meeting()
        m.step(.2, marks=three())
        m.step(1.0, tracks=['t1'], marks=three('a'))
        m.now += 30                                              # nothing fed, nothing expired
        m.a.hints(three('b'), m.now)
        m.step(1.0, tracks=['t1'])
        heard = m.heard()
        self.assertGreaterEqual(heard['Bob'], 900)               # a new burst, not the tail of Alice's
        self.assertLessEqual(heard['Alice'], 1300)
        rising(self, m.out)

    def test_a_late_mark_takes_the_burst_over_from_the_unknown_speaker(self):
        m = Meeting()
        m.step(.2, marks=three())
        m.step(1.2, tracks=['t1'], marks=three())                # sound first; no mark until 1.2 s in
        self.assertEqual(list(m.heard()), [UNKNOWN])
        m.step(10.0, tracks=['t1'], marks=three('a'))
        heard = m.heard()
        self.assertGreaterEqual(heard['Alice'], 9000)
        self.assertLessEqual(heard[UNKNOWN], 2000)
        rising(self, m.out)

    def test_an_unknown_speaker_leaves_the_list_with_its_track(self):
        m = Meeting()
        m.step(.2, marks=three())
        for key in ('t1', 't2', 't3'):                           # a cough on each track, then the track ends
            m.step(HOLD_S + .2, tracks=[key], marks=three())
            m.step(1.0, marks=three())
        self.assertEqual(m.names().count(UNKNOWN), 3)
        unknown = {p.uid for p in m.a.participants.values() if p.name == UNKNOWN}
        for key in ('t1', 't2', 't3'):
            m.out += m.a.drop(key, m.now)
        m.a.hints(three(), m.now)
        self.assertTrue(m.a.changed)
        self.assertEqual(m.names(), ['Sparkie', 'Alice', 'Bob'])
        m.a.hints(three() + people(('c', 'Carol', False)), m.now)
        carol = next(p.uid for p in m.a.participants.values() if p.name == 'Carol')
        self.assertNotIn(carol, unknown)                         # a number is never handed to someone else

    def test_an_unknown_speaker_leaves_the_list_after_a_long_silence(self):
        m = Meeting()
        m.step(.2, marks=three())
        m.step(HOLD_S + .2, tracks=['t1'], marks=three())
        m.step(REUSE_S - 2, marks=three())                       # the track lives on, quiet
        self.assertIn(UNKNOWN, m.names())
        m.step(3.0, marks=three())
        self.assertTrue(m.a.changed)
        self.assertEqual(m.names(), ['Sparkie', 'Alice', 'Bob'])
        m.step(HOLD_S + .2, tracks=['t1'], marks=three())        # more unmarked sound: listed again
        self.assertTrue(m.a.changed)
        self.assertEqual(m.names().count(UNKNOWN), 1)
        rising(self, m.out)

    def test_a_stall_and_its_backlog_keep_the_sample_clock(self):
        a = Attribution()
        a.hints(people(('me', 'Sparkie', False), ('a', 'Alice', False)), 10.0)
        out, now = [], 10.0
        for _ in range(25):
            out += a.feed('t1', LOUD, now)
            now += CHUNK
        now += .4                                                # the page stalls ...
        for _ in range(11):                                      # ... and its queue arrives in one go
            out += a.feed('t1', LOUD, now)
        for _ in range(25):
            now += CHUNK
            out += a.feed('t1', LOUD, now)
        stamps = [stamp for _, stamp, _ in out]
        self.assertEqual(len(stamps), 61)
        self.assertEqual({b - a for a, b in zip(stamps, stamps[1:])}, {40})   # no jump either way

    def test_missing_audio_moves_the_clock_forward_only(self):
        a = Attribution()
        a.hints(people(('me', 'Sparkie', False), ('a', 'Alice', False)), 10.0)
        out, now = [], 10.0
        for _ in range(25):
            out += a.feed('t1', LOUD, now)
            now += CHUNK
        now += .4                                                # 400 ms that never arrive
        for _ in range(round((CATCH_UP_S + 1) / CHUNK)):
            out += a.feed('t1', LOUD, now)
            now += CHUNK
        self.assertLess(abs(out[-1][1] - (now - CHUNK) * 1000), 60)          # back on the helper clock
        now += BACKLOG_MS / 1000 + 1                             # longer than any queue: moved at once
        out += a.feed('t1', LOUD, now) + a.feed('t1', LOUD, now + CHUNK)
        self.assertLess(abs(out[-1][1] - (now + CHUNK) * 1000), 60)
        rising(self, out)

    def stalled_page(self, stall, captured):
        """Alice talks on t1 and Bob joins in on t2; the page then stands still and its queue arrives
        in one go. Returns who got each voice after the stall, as {(name, voice): ms}."""
        four = (('me', 'Sparkie'), ('a', 'Alice'), ('b', 'Bob'), ('c', 'Carol'))
        marks = lambda *on: people(*((key, name, key in on) for key, name in four))
        a, out, clock = Attribution(), [], {'now': 10.0, 'page': 5000.0, 'tick': 0}

        def chunk(sounds):
            for key, pcm in sounds:
                out.extend(a.feed(key, pcm, clock['now'], clock['page'] if captured else None))
            clock['page'] += 40

        def go(seconds, t1, t2, on):
            for _ in range(round(seconds / CHUNK)):
                if clock['tick'] % 4 == 0:
                    a.hints(marks(*on), clock['now'])
                    out.extend(a.expire(clock['now']))
                clock['tick'] += 1
                chunk((('t1', t1), ('t2', t2)))
                clock['now'] += CHUNK

        go(.4, QUIET, QUIET, ())
        go(3.0, LOUD, QUIET, ('a',))
        go(3.0, LOUD, OTHER, ('a', 'b'))
        before = len(out)
        clock['now'] += stall                       # nothing is delivered, and the page is not read
        a.hints(marks('a', 'b'), clock['now'])
        out.extend(a.expire(clock['now']))          # the helper's own clock went on: both bursts are cut
        for _ in range(round(stall / CHUNK)):       # then everything that queued up, at one instant
            chunk((('t1', LOUD), ('t2', OTHER)))
        go(4.0, LOUD, OTHER, ('a', 'b'))
        rising(self, out)
        names = {person.uid: person.name for person in a.participants.values()}
        got = {}
        for uid, _, pcm in out[before:]:
            voice = 'alice' if pcm == LOUD else 'bob' if pcm == OTHER else 'quiet'
            got[names[uid], voice] = got.get((names[uid], voice), 0) + 40
        return got

    def test_speech_that_goes_on_after_a_stalled_page_stays_with_its_speaker(self):
        for captured in (True, False):       # a page that gives capture times, and one that does not
            for stall in (.8, 1.2, 2.0):
                got = self.stalled_page(stall, captured)
                self.assertNotIn(('Bob', 'alice'), got, (captured, stall))
                self.assertNotIn(('Alice', 'bob'), got, (captured, stall))
                self.assertGreaterEqual(got['Alice', 'alice'], 4000 + stall * 1000 - 40, stall)   # none of it lost
                self.assertGreaterEqual(got['Bob', 'bob'], 4000 + stall * 1000 - 40, stall)

    def test_a_hole_in_the_page_s_capture_times_moves_the_clock_at_once(self):
        # Alice's track delivers nothing for two seconds while the page keeps running, then she
        # speaks again: that audio was never there, so her next words are stamped when they came.
        a = Attribution()
        a.hints(people(('me', 'Sparkie', False), ('a', 'Alice', True)), 10.0)
        now, page, out = 10.0, 700.0, []
        for _ in range(25):
            out += a.feed('t1', LOUD, now, page)
            now, page = now + CHUNK, page + 40
        now, page = now + 2.0, page + 2000
        out += a.expire(now)
        resumed = len(out)
        for _ in range(75):
            out += a.feed('t1', LOUD, now, page)
            now, page = now + CHUNK, page + 40
        rising(self, out)
        stamps = [stamp for _, stamp, _ in out[resumed:]]
        self.assertAlmostEqual(stamps[0], (10.0 + 25 * CHUNK + 2.0) * 1000 - 40, delta=45)   # not two seconds early
        self.assertEqual({b - a for a, b in zip(stamps, stamps[1:])}, {40})                 # and no jump later

    def test_without_capture_times_a_cut_burst_is_matched_afresh(self):
        # Nothing shows whether the page stood still or the track stopped and someone else took it
        # over, so the burst that follows is matched against the marks like any other.
        m = Meeting()
        m.step(.2, marks=three())
        m.step(1.0, tracks=['t1'], marks=three('a'))
        m.now += 1.0
        m.a.hints(three('b'), m.now)
        m.out += m.a.expire(m.now)
        m.out.clear()
        m.step(1.0, tracks=['t1'], marks=three('b'))
        self.assertEqual(list(m.heard()), ['Bob'])

    def test_a_quick_restart_does_not_send_the_quiet_tail_again(self):
        m = Meeting()
        m.step(.2, marks=people(('me', 'Sparkie', False), ('a', 'Alice', False)))
        m.step(.4, tracks=['t1'])
        m.step(.72, tracks=[])                                   # just past the release
        m.step(.4, tracks=['t1'])
        stamps = [stamp for _, stamp, _ in m.out]
        self.assertEqual(len(stamps), len(set(stamps)))
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(m.heard()['Alice'], (stamps[-1] - stamps[0]) + 40)  # every chunk once, end to end

    def test_people_who_start_together_stay_on_the_tracks_that_carried_them(self):
        for first, second in (('a', 'b'), ('b', 'a')):           # whichever of them the list names first
            a = Attribution()
            now, out = 100.0, []

            def run(seconds, sound, marks):
                nonlocal now, out
                for _ in range(round(seconds / CHUNK)):
                    a.hints(three(*marks), now)
                    out += a.expire(now)
                    for key, pcm in (('t1', LOUD), ('t2', OTHER)):
                        out += a.feed(key, pcm if key in sound else QUIET, now)
                    now += CHUNK
            run(.2, (), ())
            run(1.0, ('t1',), (first,))                          # each alone on a track for a moment
            run(1.5, (), ())
            run(1.0, ('t2',), (second,))
            run(1.5, (), ())
            start = len(out)
            run(2.0, ('t1', 't2'), ('a', 'b'))                   # then both at once, marked in the same look
            uid = {p.key: p.uid for p in a.participants.values()}
            self.assertEqual({(who, pcm == LOUD) for who, _, pcm in out[start:] if pcm != QUIET},
                             {(uid[first], True), (uid[second], False)})
            rising(self, out)

    def test_a_new_track_leaves_the_person_another_track_carried(self):
        for earlier, other in (('a', 'b'), ('b', 'a')):          # whichever of them the list names first
            m = Meeting()
            m.step(.2, marks=three())
            m.step(1.0, tracks=['t1'], marks=three(earlier))     # one of them was on t1
            m.step(1.5, marks=three())
            start = len(m.out)
            m.a.hints(three('a', 'b'), m.now)
            for _ in range(25):                                  # both at once; the fresh track is fed first
                m.out += m.a.feed('t2', OTHER, m.now) + m.a.feed('t1', LOUD, m.now)
                m.now += CHUNK
            uid = {p.key: p.uid for p in m.a.participants.values()}
            self.assertEqual({(who, pcm == LOUD) for who, _, pcm in m.out[start:] if pcm != QUIET},
                             {(uid[other], False), (uid[earlier], True)})

    def test_a_held_burst_given_to_someone_another_track_just_carried_follows_their_last_frame(self):
        m = Meeting()
        m.step(.2, marks=three())
        m.step(1.0, tracks=['t1'], marks=three('a'))
        # Alice's sound moves to t2 while t1 still holds her through its quiet tail.
        m.step(1.0, tracks=['t2'], marks=three('a'))
        self.assertEqual(list(m.heard()), ['Alice'])
        self.assertGreaterEqual(m.heard()['Alice'], 2000 + 240)
        rising(self, m.out)

    def test_stamps_for_one_person_never_repeat_or_go_back(self):
        for seed in range(30):
            rng = random.Random(seed)
            a, now, out = Attribution(), 50.0, []
            keys = [('me', 'Sparkie'), ('a', 'Alice'), ('b', 'Bob'), ('c', 'Carol')]
            sound = {key: False for key in ('t1', 't2', 't3')}
            marks = {key: False for key, _ in keys}
            queued = []
            for tick in range(1500):
                for key in sound:
                    if rng.random() < .04:
                        sound[key] = not sound[key]
                for key in marks:
                    if rng.random() < .03:
                        marks[key] = not marks[key]
                if tick % 4 == 0:
                    a.hints(people(*((key, name, marks[key]) for key, name in keys[:rng.choice((3, 4, 4))])), now)
                    if rng.random() < .9:
                        out += a.expire(now)
                for key in sound:
                    roll = rng.random()
                    if roll < .002:
                        out += a.drop(key, now)                  # the track ends (and may come back)
                    elif roll < .004:
                        now += rng.choice((.3, .9, 3.0, 7.0))    # audio that never arrives
                    elif roll < .2:
                        queued.append((key, LOUD if sound[key] else QUIET))   # a stall: delivered late, together
                    else:
                        for late in [item for item in queued if item[0] == key]:
                            queued.remove(late)
                            out += a.feed(late[0], late[1], now)
                        out += a.feed(key, LOUD if sound[key] else QUIET, now)
                now += CHUNK
            self.assertGreater(len({uid for uid, _, _ in out}), 1, seed)
            rising(self, out)


if __name__ == '__main__':
    unittest.main()
