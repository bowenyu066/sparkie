"""Turn a recorded Sparkie session into a replay timeline for the meeting dashboard.

Usage: python scripts/dashboard_fixture.py <session dir> <out.json> [--title TITLE]

The session directory is one written by `sparkie zoom` (events.jsonl). The output holds the
participants and the time-ordered compact events described in src/sparkie/board.py, the same
ones a live session streams to the dashboard.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from sparkie.board import BoardFeed  # noqa: E402


def convert(directory, title):
    feed, participants, out, last = BoardFeed(), {}, [], 0
    for raw in (Path(directory) / 'events.jsonl').open():
        event = json.loads(raw)
        if event['type'] == 'zoom_participants' and not participants:
            participants = event['participants']
        out.extend(feed.feed(event))
        last = max(last, event.get('elapsed_ms', 0))
    people = [{'id': str(pid), 'name': p['name'], 'self': bool(p.get('is_self'))} for pid, p in participants.items()]
    return {'title': title, 'duration_ms': last, 'participants': people, 'events': out}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('session', type=Path)
    parser.add_argument('out', type=Path)
    parser.add_argument('--title', default='')
    args = parser.parse_args()
    data = convert(args.session, args.title)
    args.out.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')))
    print(f"{len(data['events'])} events, {data['duration_ms'] / 60000:.1f} min -> {args.out}")


if __name__ == '__main__':
    main()
