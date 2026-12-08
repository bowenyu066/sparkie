# Scripted test meetings

Each `.jsonl` file is an invented meeting, one turn per line: `{"at": seconds, "speaker": ..., "text": ...}`.
A speaker named `Sparkie` is replayed as Sparkie's own speech. A Sparkie line may carry
`"handoff": {"request": ..., "title": ...}`: in a work-mode replay that is the voice handing the request to a
worker at that moment, as `delegate_task` would in a live meeting. Run one through the shadow dispatcher with

    PYTHONPATH=src uv run python -m sparkie.dispatcher_replay eval/meetings/workshop_planning.jsonl --speed 1

`workshop_planning.jsonl` (about 9.5 minutes, four people) contains, on purpose:

- a need answered later by a person: the capacity of Hall A (raised near 0:42, Bob answers at 5:16);
- needs a person takes on: catering quotes (Mei), registration form (Bob), counting robot kits (Lee),
  lightning talks (Ann), asking the robotics club (Mei), the hackathon number (Bob, at the end);
- requests to Sparkie: the invitation email (2:30), the newsletter deadline (7:42), and a weather
  question it answered at once (5:34);
- a need settled within a few lines: the start time (2:13 to 2:20);
- needs the group drops: the paid keynote, the photo release form;
- an offer by Sparkie that is declined (6:31), and small talk that should open nothing.

`junior_scenes.jsonl` (about 5 minutes, four people) tests the junior initiative. The expected behavior for each
moment is in `junior_scenes.labels.json`, written before the first run. It contains a blocker nobody claimed, a
blocker claimed for later, work someone does right now, a wrong claim a decision rests on, a wrong claim nobody
needs, a correct claim, a wrong claim a person corrects at once, a rhetorical question, and creative or
non-blocking to-dos, banter that is not meant for Sparkie, and a request to hold back. Lines with
`"after_sparkie": {"match", "kind", "delay"}` are reactions: a scripted person says them `delay` seconds
after Sparkie speaks a request of that kind whose text contains `match`, so offers can be answered. Run it
with real workers (they search the web) and Jev fast checks (`--fast-model jev|luna|off`, `--context` for
a briefing) through

    uv run python -m sparkie.dispatcher_replay eval/meetings/junior_scenes.jsonl --mode work --initiative junior --worker claude --speed 1 --task-wait 300 --drain-seconds 60
