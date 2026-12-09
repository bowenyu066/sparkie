# Live demo inside the final talk (9 Dec 2026)

Sparkie sits in the Zoom call for the whole 7-minute talk. The audience does not know. Two planted
moments show four properties: it reads the room (offers in a pause, never over the presenter), it offers
work unasked, it works in the background while the talk goes on, and it answers fast when addressed.

## Beats

| Time | Presenter | Sparkie | What it shows |
| --- | --- | --- | --- |
| 0:00 | Opening: a meeting needs a secretary that participates. | silent | |
| 0:40 | Three requirements: know when to speak, keep the meeting moving, stay in sync. | silent | |
| 1:10 | R1 design choices: semantic turns, wake router, fast checks. | silent | |
| ~1:50 | "Humans are remarkably fast at this. The typical gap between two speakers is around 200 milliseconds. Honestly, I don't remember who measured that, or across how many languages." Then look at the slide and **hold ~2 s**. | "Want me to find out who measured that? Takes a minute." | read the room, proactive offer |
| | "Oh, sure, go ahead." Then a beat for the room's reaction, and continue. | silent, worker starts on the yes | |
| 2:40 | R2 background work. Optional callback: "and that is happening right now, while I talk." | silent | background work |
| 4:00 | R3 staying in sync, eval numbers. | silent | |
| ~5:20 | "Sparkie, say hi to everyone, remind them what I asked you, and tell us what you found." | greets, recaps the question in one sentence, then the source | fast reply, the work came back |
| ~5:40 | "Sparkie, can you share your screen, so everyone can see what you've been doing?" | shares its board (silently, or one short line) | the shared workspace |
| 5:45 | Walk the board in 15 s: "Here's the live transcript of this talk, the lookup it ran while I was talking, and its result." | silent | everything was real |
| 6:00 | Limitations, takeaways. Optionally "Sparkie, stop sharing" before questions. | silent | |

Expected answer (so the presenter can tell it is right): Stivers et al. 2009, PNAS, 10 languages;
the typical gap is about 0 to 200 ms; Japanese fastest (mean about 7 ms), Danish slowest (about 470 ms).

Why this question: it belongs to requirement 1 (turn timing), the answer is stable and checkable, a
web lookup finishes in well under two minutes, and the offer itself lands in a ~1 s gap, which is the
point being made.

## Fallbacks

- No offer within ~3 s of the pause: "Sparkie, can you look that up for me?" Then continue. The voice
  will report on its own when done, possibly at the next pause; acknowledge it and move on.
- No result at 5:20: "Sparkie, are you still on that?" gives the interim; move on.
- Sparkie speaks somewhere unplanned: "Sparkie, hold on for now" mutes unprompted speech for 10 minutes.

## Config (.env on the demo Mac)

    SPARKIE_SCOUT=work
    SPARKIE_SCOUT_INITIATIVE=junior
    SPARKIE_SCOUT_CONTEXT=presentation/live-demo/scout-briefing.md
    SPARKIE_FAST_MODEL=jev          # needs OPENROUTER_API_KEY
    SPARKIE_WAKE_ROUTER=fast        # wake check on Jev (~0.1 s), not luna (~0.7 s)

The briefing tells the scout the talk outline, has it pre-queue the offer as a held plan on its first
call (released by a fast check on the planted line, so no scout call sits between the line and the
offer), pre-writes the worker brief (started by code on the "yes"), holds the result for moment B, and
keeps it quiet everywhere else. The one-reply greet-and-report at 5:20 relies on the voice reading
background state (branch `voice/background-state`); without it, the scout's held result plan speaks
right after the greeting instead.

## Rehearse

Offline, scout only (no Zoom, no voice; dry worker answers after 60 s):

    uv run python -m sparkie.scout_replay eval/meetings/live_demo_talk.jsonl --mode work \
      --initiative junior --context presentation/live-demo/scout-briefing.md \
      --worker dry --dry-seconds 60 --speed 1 --task-wait 120 --drain-seconds 60

Check in `output/replay/<run>/events.jsonl`: a `speak` offer queued before line 12 (1:56), a
`fast_plan_cued` on line 12, the offer spoken within a few seconds, `fast_offer_answered` accepted,
no other speech until ~5:20. Use `--worker claude` once to see the real lookup and its time.

Live: join a test Zoom with the config above and read the beats aloud once, end to end.
