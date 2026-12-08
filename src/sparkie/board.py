"""Turn Sparkie session events into the meeting dashboard's compact events.

The same converter serves a recorded session (scripts/dashboard_fixture.py) and a live one
(realtime_session.emit -> WorkspaceClient.board -> workspace server -> dashboard.html):
  ["people", ms, [{id, name, self}]]     who is in the meeting
  ["talk", ms, speaker_id, 1|0]          someone started / stopped speaking
  ["line", ms, speaker, text]            a finalized human line
  ["think", ms]                          the wake check decided Sparkie is addressed
  ["say", ms, text, to]                  Sparkie spoke; to = who it answered, or "" when unprompted
  ["item", ms, item]                     an item on the scout's list changed
  ["task", ms, task]                     a background worker changed
"""
import json
import re


def first_paragraph(text, limit=600):
    """The opening of a worker's answer, as plain text: its first paragraph, plus the next one
    when the first is only a short lead-in."""
    if not text:
        return ''
    out = ''
    for block in re.split(r'\n\s*\n', text.strip()):
        block = re.sub(r'\*\*|__|`|^#+\s*|^>\s*', '', block, flags=re.M).strip()  # markdown marks, not snake_case
        if not block or block.lower().startswith('sources'):
            continue
        out = f'{out} {block}'.strip()
        if len(out) >= 160:
            break
    return out[:limit]


def compact_item(item):
    task = item.get('task') or None
    if task:
        task = {'id': task.get('task_id'), 'status': task.get('status'), 'title': task.get('title'),
                'interim': first_paragraph(task.get('interim')), 'summary': first_paragraph(task.get('summary')),
                'by': task.get('started_by') or 'scout'}
    return {'id': item['id'], 'content': item['content'], 'speaker': (item.get('source') or {}).get('speaker'),
            'origin': item['origin'], 'owner': item['owner'], 'owner_name': item.get('owner_name'),
            'status': item['status'], 'task': task}


def compact_task(event):
    return {'id': event['task_id'], 'status': event['status'], 'title': event.get('artifact_title'),
            'act': event.get('last_action') if event.get('last_action_status') == 'in_progress' else None,
            'progress': event.get('progress'), 'model': event.get('model'),
            'revision': event.get('revision') or 0, 'interims': len(event.get('interim_reports') or []),
            'cost': event.get('cost_usd')}


def compact_people(participants):
    return [{'id': str(pid), 'name': p.get('name') or 'Participant', 'self': bool(p.get('is_self'))}
            for pid, p in (participants or {}).items()]


class BoardFeed:
    """Stateful: remembers who spoke last (so a reply names who it answered) and each task's
    last shape (progress events repeat; only changes go out)."""

    def __init__(self):
        self.last_human = None
        self.trigger = None
        self.task_shape = {}
        self.people_shape = None

    def feed(self, event):
        """One session event (type, elapsed_ms, fields) -> a list of dashboard events."""
        kind, t = event.get('type'), event.get('elapsed_ms', 0)
        try:
            if kind == 'zoom_participants':
                people = compact_people(event.get('participants'))
                shape = json.dumps(people, sort_keys=True)
                if people and shape != self.people_shape:
                    self.people_shape = shape
                    return [['people', t, people]]
            elif kind == 'zoom_human_speech_started':
                return [['talk', t, str(event['speaker_id']), 1]]
            elif kind == 'zoom_human_speech_stopped':
                return [['talk', t, str(event['speaker_id']), 0]]
            elif kind == 'transcript' and event.get('is_final') and event.get('source') == 'human' and event.get('text'):
                self.last_human = event.get('speaker')
                return [['line', t, self.last_human, event['text']]]
            elif kind == 'zoom_wake_decision' and event.get('decision') == 'wake':
                self.trigger = self.last_human
                return [['think', t]]
            # dispatcher_speech_spoken: the same event in logs from before the scout was renamed.
            elif kind in ('background_notification_offered', 'scout_speech_spoken', 'dispatcher_speech_spoken'):
                self.trigger = ''
            elif kind == 'assistant_transcript' and event.get('text'):
                return [['say', t, event['text'], self.trigger or '']]
            elif kind == 'item_changed' and event.get('item'):
                return [['item', t, compact_item(event['item'])]]
            elif kind == 'background_task' and event.get('task_id'):
                task = compact_task(event)
                shape = json.dumps(task, sort_keys=True, default=str)
                if self.task_shape.get(task['id']) != shape:
                    self.task_shape[task['id']] = shape
                    return [['task', t, task]]
        except (KeyError, TypeError, AttributeError):
            pass  # a malformed event never breaks the meeting; the board just misses it
        return []
