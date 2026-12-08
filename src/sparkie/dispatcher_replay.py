"""Replay a meeting through the shadow dispatcher offline and measure how far it lags.

Input is either a live session's events.jsonl (final `transcript` events and
`assistant_transcript` events, timed by elapsed_ms) or a scripted meeting: one JSON object
per line with "at" (seconds from the start), "speaker" and "text". A speaker named
"Sparkie" is replayed as Sparkie's own speech.

Lines are fed at their original pace divided by --speed. The dispatcher sees meeting time,
so its [mm:ss] stamps match the original. The summary reports call latency and the read
lag: for each line, the wall time from its arrival until a call that covered it finished
and moved the read cursor past it. That lag is how stale the item list is during a meeting.

    python -m sparkie.dispatcher_replay eval/meetings/workshop_planning.jsonl --speed 1 --out output/replay

With --mode work the dispatcher may also start workers. By default they are dry stand-ins that
do nothing and answer after --dry-seconds, so a replay has no side effects; --worker claude runs
real full-permission Claude workers in the current directory and should be chosen deliberately.
After the last line, a work replay waits up to --task-wait seconds for workers to finish so the
dispatcher can read their results. Only the voice starts work for direct requests, and a replay
has no live voice, so a scripted Sparkie line may carry "handoff": {"request", "title"} to stand
in for the voice's delegate_task call at that moment.

A scripted line with "after_sparkie": {"match": "<words>", optional "kind": "<speech kind>", optional
"delay": seconds} is not on the timeline: it is said once, delay seconds after Sparkie says something
of that kind containing those words (case ignored), so a script can answer an offer or a question.

Work mode runs the fast checks on --fast-model (jev by default, as live), or without them with off.
"""
import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import time

from dotenv import load_dotenv

from .dispatcher import Dispatcher, MeetingTranscript
from .dispatcher_backends import configured_dispatcher_backend, read_briefing
from .fast import configured_fast_model
from .items import ItemList
from .task_center import TaskCenter, TranscriptLedger


class DryWorker:
    """Stands in for a real worker in replays: records the brief, waits, changes nothing."""
    backend, model, max_parallel, supports_access, supports_model = 'dry', None, None, True, True

    def __init__(self, seconds=20.0):
        self.seconds = seconds

    async def run_with_progress(self, request, transcript, progress, access='full', model=None):
        progress(progress=f'Dry run ({access} access, model {model or "default"}): waiting instead of working')
        await asyncio.sleep(self.seconds)
        return 'Dry run: no work was done. The brief was: ' + request[:300]


class DryVoice:
    """Stands in for Sparkie's voice in replays: says a dispatcher request word for word once the
    room has been quiet for quiet_seconds, and adds it to the transcript as a Sparkie line."""

    def __init__(self, quiet_seconds=0.75, speak_seconds=2.0):
        self.quiet_seconds, self.speak_seconds = quiet_seconds, speak_seconds
        self.requests = []
        self.spoken = []
        self.talking = False

    def queue_speech(self, request):
        self.requests.append(request)
        return True

    def withdraw_speech(self, request_id):
        self.requests = [r for r in self.requests if r.request_id != request_id]

    async def run(self, last_line_at, wall, say):
        while True:
            await asyncio.sleep(0.1)
            request = None
            for candidate in list(self.requests):  # a plan held for its cue never blocks the ones behind it
                verdict = candidate.check()
                if verdict == 'wait':
                    continue
                self.requests.remove(candidate)
                if verdict:
                    candidate.done('not_delivered', verdict)
                    continue
                request = candidate
                break
            if request is None:
                continue
            if wall() - last_line_at() < self.quiet_seconds:
                self.requests.insert(0, request)
                continue
            self.talking = True
            try:
                request.done('handed_to_voice')
                await asyncio.sleep(self.speak_seconds)  # roughly how long the voice takes to start and talk
                self.spoken.append(request.message)
                say(request)
            finally:
                self.talking = False


def load_meeting(path):
    """Return [(at_seconds, speaker, text, source_id, kind, handoff)] in arrival order."""
    path = Path(path)
    if path.is_dir():
        path = path / 'events.jsonl'
    lines = []
    for number, raw in enumerate(path.read_text().splitlines(), 1):
        if not raw.strip():
            continue
        record = json.loads(raw)
        if 'after_sparkie' in record:
            continue  # a reaction, see load_reactions
        if 'at' in record:
            speaker = str(record['speaker'])
            kind = 'sparkie' if speaker.lower() == 'sparkie' else 'human'
            handoff = record.get('handoff') if kind == 'sparkie' else None
            if handoff is not None and not (isinstance(handoff, dict) and isinstance(handoff.get('request'), str)):
                raise ValueError(f'line {number}: handoff needs a request')
            lines.append((float(record['at']), speaker, record['text'], f'script:{number}', kind, handoff))
        elif record.get('type') == 'transcript' and record.get('is_final') and record.get('source', 'human') == 'human':
            lines.append((record['elapsed_ms'] / 1000, record.get('speaker'), record.get('text', ''),
                          record.get('event_id'), 'human', None))
        elif record.get('type') == 'assistant_transcript' and record.get('text'):
            lines.append((record['elapsed_ms'] / 1000, 'Sparkie', record['text'], record.get('item_id'), 'sparkie', None))
    times = [line[0] for line in lines]
    if times != sorted(times):
        raise ValueError('meeting lines must be in time order')
    return lines


def load_reactions(path):
    """Scripted answers to Sparkie: [(match, kind or None, delay, speaker, text)]."""
    path = Path(path)
    if path.is_dir():
        return []
    reactions = []
    for raw in path.read_text().splitlines():
        record = json.loads(raw) if raw.strip() else {}
        trigger = record.get('after_sparkie')
        if trigger is not None:
            reactions.append((str(trigger['match']).lower(), trigger.get('kind'), float(trigger.get('delay', 2.0)),
                              str(record['speaker']), record['text']))
    return reactions


def percentile(values, share):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(share * len(ordered)) - 1)]


async def replay(lines, backend, out, *, speed=1.0, drain_seconds=120.0, wall=time.monotonic, sleep=asyncio.sleep,
                 mode='shadow', worker=None, task_wait=300.0, initiative='limited', fast=None, briefing=None,
                 reactions=()):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    events = []
    dispatcher = None
    log = (out / 'events.jsonl').open('w')
    started = wall()
    arrivals, read_at = {}, {}

    def emit(kind, **fields):
        now = wall() - started
        events.append((now, kind, fields))
        log.write(json.dumps({'type': kind, 'wall_s': round(now, 3), **fields}, ensure_ascii=False) + '\n')
        log.flush()
        if kind == 'dispatcher_call_finished':
            for line in range(1, items.read_up_to + 1):
                read_at.setdefault(line, now)
        if kind == 'background_task' and dispatcher is not None:
            dispatcher.task_changed(fields)

    items = ItemList(out, emit)
    ledger = center = None
    if mode == 'work':
        ledger = TranscriptLedger(out)
        center = TaskCenter(ledger, worker or DryWorker(), emit)
    # Stamps come from the script itself, not from when a line happened to be delivered.
    meeting_time = [0.0]
    transcript = MeetingTranscript(clock=lambda: meeting_time[0])
    dispatcher = Dispatcher(backend, items, transcript, emit, mode=mode, tasks=center, initiative=initiative,
                            fast=fast, briefing=briefing)
    dispatcher.start()
    voice = voice_task = None
    last_line = [wall()]
    if mode == 'work':
        voice = DryVoice()
        dispatcher.voice = voice

        unused = list(reactions)

        def say(request):
            last_line[0] = wall()
            dispatcher.sparkie_line(request.message, source_id=f'voice:{len(voice.spoken)}')
            for reaction in list(unused):
                match, kind, delay, speaker, text = reaction
                if match in request.message.lower() and kind in (None, request.kind):
                    unused.remove(reaction)
                    asyncio.get_running_loop().call_later(delay / speed, react, speaker, text)

        def react(speaker, text):
            meeting_time[0] = max(meeting_time[0], (wall() - started) * speed)
            last_line[0] = wall()
            number = dispatcher.human_line(speaker, text, source_id=f'reaction:{text}')
            if number is not None:
                arrivals[number] = wall() - started

        voice_task = asyncio.create_task(voice.run(lambda: last_line[0], wall, say))
    try:
        for at, speaker, text, source_id, kind, *rest in lines:
            handoff = rest[0] if rest else None
            delay = at / speed - (wall() - started)
            if delay > 0:
                await sleep(delay)
            meeting_time[0] = at
            last_line[0] = wall()
            if handoff is not None and mode == 'work':
                # The voice hands off while it speaks, as delegate_task does in a live meeting.
                dispatcher.handoff(handoff['request'], handoff.get('title'))
            if kind == 'sparkie':
                number = dispatcher.sparkie_line(text, source_id=source_id)
            else:
                number = dispatcher.human_line(speaker, text, source_id=source_id)
            if number is not None:
                arrivals[number] = wall() - started
                if ledger is not None:
                    ledger.append({'event_id': str(source_id), 'speaker': speaker, 'text': text,
                                   'source': 'bot' if kind == 'sparkie' else 'human', 'timestamp_ms': round(at * 1000)})
        fed = wall() - started
        if center is not None:
            # Let the dispatcher catch up and running workers finish, so it can read their results.
            deadline = wall() + task_wait
            while wall() < deadline and (not dispatcher.idle or any(not r.cue or r.cued for r in dispatcher.pending.values())
                                         or voice.talking or any(
                    j['status'] in ('queued', 'running') for j in center.jobs.values())):
                await asyncio.sleep(0.05)
    finally:
        if voice_task is not None:
            voice_task.cancel()
            await asyncio.gather(voice_task, return_exceptions=True)
        await dispatcher.close(drain_seconds=drain_seconds)
        if center is not None:
            await center.close()
        log.close()
    started_calls = sum(kind == 'dispatcher_call_started' for _, kind, _ in events)
    finished = [f for _, kind, f in events if kind == 'dispatcher_call_finished']
    failed = [f for _, kind, f in events if kind == 'dispatcher_call_failed']
    latencies = [f['latency_ms'] / 1000 for f in finished + failed]
    lags = [read_at[n] - arrivals[n] for n in arrivals if n in read_at]
    summary = {
        'backend': getattr(backend, 'name', type(backend).__name__), 'model': getattr(backend, 'model', None),
        'speed': speed, 'lines': len(transcript), 'meeting_seconds': round(lines[-1][0], 1) if lines else 0,
        'feed_wall_seconds': round(fed, 1), 'calls': started_calls, 'failed_calls': len(failed),
        'cancelled_calls': started_calls - len(finished) - len(failed),
        'failures': sorted({f['error_type'] for f in failed}),
        'actions': sum(f['actions'] for f in finished), 'applied': sum(f['applied'] for f in finished),
        'rejected': [error for f in finished for error in f['rejected']],
        'refused': sum(kind == 'dispatcher_action_refused' for _, kind, _ in events),
        'lines_per_call': round(sum(f['new_to'] - f['new_from'] + 1 for f in finished) / len(finished), 2)
        if finished else None,
        'call_latency_s': {'n': len(latencies), 'p50': percentile(latencies, .5), 'p90': percentile(latencies, .9),
                           'max': max(latencies, default=None)},
        'read_lag_s': {'n': len(lags), 'p50': percentile(lags, .5), 'p90': percentile(lags, .9),
                       'max': max(lags, default=None)},
        'unread_lines': len(transcript) - items.read_up_to,
        'items': {status: sum(item['status'] == status for item in items.snapshot()['items'])
                  for status in ('open', 'in_progress', 'done', 'dropped')},
    }
    for key in ('call_latency_s', 'read_lag_s'):
        summary[key] = {k: v if v is None or k == 'n' else round(v, 2) for k, v in summary[key].items()}
    if center is not None:
        workers = [{'task_id': j['task_id'], 'item': dispatcher.task_items.get(j['task_id']), 'title': j.get('artifact_title'),
                    'access': j.get('access'), 'model': j.get('requested_model') or 'default', 'status': j['status'],
                    'brief': j['request'], 'result': j.get('result')}
                   for j in center.jobs.values()]
        summary['workers'] = {'started': len(workers),
                              'statuses': {s: sum(w['status'] == s for w in workers) for s in
                                           sorted({w['status'] for w in workers})}}
        (out / 'workers.json').write_text(json.dumps(workers, ensure_ascii=False, indent=2))
        dropped = [f.get('reason') for _, kind, f in events if kind == 'dispatcher_speech_dropped']
        summary['speech'] = {'queued': sum(kind == 'dispatcher_speech_queued' for _, kind, _ in events),
                             'spoken': len(voice.spoken), 'not_delivered': dropped,
                             'refused': [f['error'] for _, kind, f in events if kind == 'dispatcher_action_rejected'
                                         and f.get('action') == 'speak']}
    checks = [f for _, kind, f in events if kind == 'fast_check']
    if checks or fast is not None:
        timings = [f['latency_ms'] / 1000 for f in checks]
        summary['fast'] = {
            'model': getattr(fast, 'model', None), 'checks': len(checks),
            'failed': [f['error'] for _, kind, f in events if kind == 'fast_check_failed'],
            'latency_s': {'p50': percentile(timings, .5), 'p90': percentile(timings, .9), 'max': max(timings, default=None)},
            'plans_dropped': [f['reason'] for _, kind, f in events if kind == 'fast_plan_dropped'],
            'plans_cued': sum(kind == 'fast_plan_cued' for _, kind, _ in events),
            'offers_answered': [f['accepted'] for _, kind, f in events if kind == 'fast_offer_answered'],
            'hold_backs': [f['scope'] for _, kind, f in events if kind == 'fast_room_hold_back']}
    summary['mode'] = mode
    (out / 'summary.json').write_text(json.dumps(summary, indent=2))
    (out / 'transcript.txt').write_text(transcript.render() + '\n')
    return summary


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(description='Replay a meeting through the shadow dispatcher.')
    parser.add_argument('meeting', type=Path, help='events.jsonl, a session directory, or a scripted .jsonl')
    parser.add_argument('--speed', type=float, default=1.0, help='pace multiplier; 1 is real time')
    parser.add_argument('--out', type=Path, default=Path('output/replay'))
    parser.add_argument('--drain-seconds', type=float, default=120.0)
    parser.add_argument('--mode', choices=['shadow', 'work'], default='shadow')
    parser.add_argument('--worker', choices=['dry', 'claude'], default='dry',
                        help='work mode only; claude runs real full-permission workers')
    parser.add_argument('--dry-seconds', type=float, default=20.0)
    parser.add_argument('--task-wait', type=float, default=300.0)
    parser.add_argument('--initiative', choices=['quiet', 'limited', 'full', 'junior'], default='limited',
                        help='work mode only; how much the dispatcher does unasked')
    parser.add_argument('--fast-model', choices=['jev', 'luna', 'off'],
                        help='work mode only; the fast checks (default: SPARKIE_FAST_MODEL, else jev)')
    parser.add_argument('--context', type=Path, help='optional pre-meeting background for the dispatcher')
    args = parser.parse_args(argv)
    if args.speed <= 0:
        parser.error('--speed must be positive')
    worker = None
    if args.mode == 'work':
        if args.worker == 'claude':
            from .task_workers import configured_task_worker
            worker = configured_task_worker()
        else:
            worker = DryWorker(args.dry_seconds / args.speed)
    fast = None
    if args.mode == 'work':
        env = dict(os.environ)
        if args.fast_model:
            env['SPARKIE_FAST_MODEL'] = args.fast_model
        fast = configured_fast_model(env)
    lines = load_meeting(args.meeting)
    out = args.out / (time.strftime('%Y%m%dT%H%M%S') + '-' + args.meeting.stem)
    summary = asyncio.run(replay(lines, configured_dispatcher_backend(), out, speed=args.speed,
                                 drain_seconds=args.drain_seconds, mode=args.mode, worker=worker,
                                 task_wait=args.task_wait, initiative=args.initiative, fast=fast,
                                 briefing=read_briefing(args.context), reactions=load_reactions(args.meeting)))
    print(json.dumps({'out': str(out), **summary}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
