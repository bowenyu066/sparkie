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
