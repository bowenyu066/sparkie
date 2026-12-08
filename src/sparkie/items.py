"""The dispatcher's item list: open needs Sparkie may act on, changed only through validated actions.

The list is not meeting minutes. Each item is something Sparkie could help with or was asked
to do. The dispatcher model proposes open/update/close actions; this module decides whether
each action is valid, assigns identifiers, and persists the result. Code that later checks
the list before speaking reads it from here, so the list never holds model-invented IDs.
"""
import copy
import json
import os
from pathlib import Path
import time
from uuid import uuid4


ORIGINS = ('asked', 'noticed')
OWNERS = ('nobody', 'person', 'sparkie')
STATUSES = ('open', 'in_progress', 'done', 'dropped')
CLOSED = ('done', 'dropped')
RESPONSES = ('accepted', 'declined', 'none')
# Optional fields the junior initiative reads; other levels ignore them. An item is a need (work the room
# needs done) or a claim (a statement of fact someone made that may be wrong). A need may say whether it
# blocks the meeting and which kind of task it is; a person's claim on a need says whether they do it now
# or later.
ITEM_KINDS = ('need', 'claim')
TASK_TYPES = ('lookup', 'read_files', 'compute', 'run_script', 'draft', 'other')
OWNER_WHEN = ('now', 'later')
MAX_CONTENT = 200
MAX_NOTE = 500
MAX_NAME = 80


class ItemError(ValueError):
    """A rejected action; the message is a fixed reason code, never model text."""


def _line(value, upper, field):
    if type(value) is not int or not 1 <= value <= upper:
        raise ItemError(f'invalid_{field}')
    return value


def _text(value, limit, field, *, single_line=True):
    if not isinstance(value, str):
        raise ItemError(f'invalid_{field}')
    value = ' '.join(value.split()) if single_line else value.strip()
    if not value or len(value) > limit:
        raise ItemError(f'invalid_{field}')
    return value


def _owner(fields):
    owner = fields.get('owner', 'nobody')
    if owner not in OWNERS:
        raise ItemError('invalid_owner')
    name = fields.get('owner_name')
    if owner == 'person':
        name = _text(name, MAX_NAME, 'owner_name')
    elif name is not None:
        raise ItemError('owner_name_without_person')
    return owner, name


def _need_fields(action, kind, owner):
    """Validate the optional need fields present in an action; returns only those given."""
    fields = {}
    if 'blocking' in action:
        if type(action['blocking']) is not bool:
            raise ItemError('invalid_blocking')
        fields['blocking'] = action['blocking']
    if 'task_type' in action:
        if action['task_type'] not in TASK_TYPES:
            raise ItemError('invalid_task_type')
        fields['task_type'] = action['task_type']
    if 'owner_when' in action:
        if action['owner_when'] not in OWNER_WHEN:
            raise ItemError('invalid_owner_when')
        if owner != 'person':
            raise ItemError('owner_when_without_person')
        fields['owner_when'] = action['owner_when']
    if fields and kind == 'claim':
        raise ItemError('need_field_on_claim')  # a claim is checked, not worked on or owned
    return fields


class ItemList:
    def __init__(self, directory=None, emit=lambda *a, **k: None):
        self.path = Path(directory) / 'items.json' if directory is not None else None
        self.emit = emit
        self.items = {}
        self.order = []
        self.counter = 0
        self.read_up_to = 0

    def get(self, item_id):
        item = self.items.get(item_id)
        return json.loads(json.dumps(item)) if item else None

    def snapshot(self):
        return {'read_up_to': self.read_up_to,
                'items': [json.loads(json.dumps(self.items[i])) for i in self.order]}

    def open_items(self):
        return [self.get(i) for i in self.order if self.items[i]['status'] not in CLOSED]

    def advance(self, line, transcript_lines):
        """Move the read cursor forward. It never moves back, and never past the transcript."""
        line = _line(line, transcript_lines, 'read_up_to') if line else 0
        if line < self.read_up_to:
            raise ItemError('cursor_moved_back')
        if line != self.read_up_to:
            previous, self.read_up_to = self.read_up_to, line
            try:
                self._save()
            except OSError:
                self.read_up_to = previous
                raise

    def apply(self, action, transcript_lines):
        """Apply one action dict. Returns {'ok': True, 'id': ...} or {'ok': False, 'error': code}."""
        kind = action.get('action') if isinstance(action, dict) else None
        state = self._state()
        try:
            if kind == 'open':
                item_id = self._open(action, transcript_lines)
            elif kind == 'update':
                item_id = self._update(action, transcript_lines)
            elif kind == 'close':
                item_id = self._close(action, transcript_lines)
            else:
                raise ItemError('unknown_action')
            try:
                self._save()
            except OSError:
                # Memory and disk must agree: an action that was not persisted did not happen.
                self._restore(state)
                raise ItemError('persist_failed') from None
        except ItemError as exc:
            self.emit('item_action_rejected', action=kind if kind in ('open', 'update', 'close') else None,
                      item_id=action.get('id') if isinstance(action, dict) and isinstance(action.get('id'), str) else None,
                      error=str(exc))
            return {'ok': False, 'error': str(exc)}
        self.emit('item_changed', action=kind, item=self.get(item_id))
        return {'ok': True, 'id': item_id}

    def _open(self, action, lines):
        allowed = {'action', 'content', 'speaker', 'line', 'origin', 'owner', 'owner_name',
                   'kind', 'blocking', 'task_type', 'owner_when'}
        if set(action) - allowed:
            raise ItemError('unexpected_field')
        content = _text(action.get('content'), MAX_CONTENT, 'content')
        line = _line(action.get('line'), lines, 'line')
        speaker = _text(action.get('speaker'), MAX_NAME, 'speaker')
        origin = action.get('origin')
        if origin not in ORIGINS:
            raise ItemError('invalid_origin')
        owner, owner_name = _owner(action)
        kind = action.get('kind', 'need')
        if kind not in ITEM_KINDS:
            raise ItemError('invalid_kind')
        if kind == 'claim' and (origin != 'noticed' or owner != 'nobody'):
            raise ItemError('invalid_claim')
        extra = _need_fields(action, kind, owner)
        if 'kind' in action:
            extra['kind'] = kind
        self.counter += 1
        item_id = f'i{self.counter}'
        self.items[item_id] = {
            'id': item_id, 'content': content, 'source': {'speaker': speaker, 'line': line},
            'origin': origin, 'owner': owner, 'owner_name': owner_name, 'status': 'open',
            'task': None, 'said': [], 'notes': [], 'opened_at_line': lines, 'updated_at_line': lines,
            'updated_at': time.time(), **extra}
        self.order.append(item_id)
        return item_id

    def _existing(self, action):
        item = self.items.get(action.get('id')) if isinstance(action.get('id'), str) else None
        if item is None:
            raise ItemError('unknown_item')
        if item['status'] in CLOSED:
            raise ItemError('item_closed')
        return item

    def _update(self, action, lines):
        allowed = {'action', 'id', 'content', 'owner', 'owner_name', 'status', 'note', 'said', 'response', 'offer',
                   'blocking', 'task_type', 'owner_when', 'response_line'}
        if set(action) - allowed:
            raise ItemError('unexpected_field')
        item = self._existing(action)
        changes = {}
        if 'content' in action:
            changes['content'] = _text(action['content'], MAX_CONTENT, 'content')
        if 'owner' in action or 'owner_name' in action:
            changes['owner'], changes['owner_name'] = _owner(
                {'owner': action.get('owner', item['owner']), 'owner_name': action.get('owner_name')})
            if item.get('owner_when') is not None:
                changes['owner_when'] = None  # a new claim says again whether it is now or later
        changes.update(_need_fields(action, item.get('kind', 'need'), changes.get('owner', item['owner'])))
        # The line where the answer to an offer was given, so code can check who answered it.
        response_line = None
        if 'response_line' in action:
            if 'response' not in action:
                raise ItemError('response_line_without_response')
            response_line = _line(action['response_line'], lines, 'response_line')
        if 'status' in action:
            # Closing goes through close, so the reason for ending an item is always explicit.
            if action['status'] not in ('open', 'in_progress'):
                raise ItemError('invalid_status')
            changes['status'] = action['status']
        note = _text(action['note'], MAX_NOTE, 'note', single_line=False) if 'note' in action else None
        said = None
        if 'said' in action:
            if not isinstance(action.get('offer', False), bool):
                raise ItemError('invalid_offer')
            # An offer is Sparkie proposing to do something; only answers to offers can authorize work.
            said = {'text': _text(action['said'], MAX_NOTE, 'said', single_line=False), 'line': lines,
                    'response': action.get('response', 'none'), 'offer': action.get('offer', False)}
            if said['response'] not in RESPONSES:
                raise ItemError('invalid_response')
            if response_line is not None:
                said['response_line'] = response_line
        elif 'offer' in action:
            raise ItemError('offer_without_said')
        elif 'response' in action:
            if action['response'] not in RESPONSES or not item['said']:
                raise ItemError('invalid_response')
        if not changes and note is None and said is None and 'response' not in action:
            raise ItemError('empty_update')
        item.update(changes)
        if note is not None:
            item['notes'].append({'text': note, 'line': lines})
        if said is not None:
            item['said'].append(said)
        elif 'response' in action:
            # A response refers to the most recent thing Sparkie said about this item.
            item['said'][-1]['response'] = action['response']
            if response_line is not None:
                item['said'][-1]['response_line'] = response_line
            else:
                item['said'][-1].pop('response_line', None)  # an answer without a line is nobody's in particular
        item.update(updated_at_line=lines, updated_at=time.time())
        return item['id']

    def _close(self, action, lines):
        allowed = {'action', 'id', 'status', 'note'}
        if set(action) - allowed:
            raise ItemError('unexpected_field')
        item = self._existing(action)
        if action.get('status') not in CLOSED:
            raise ItemError('invalid_status')
        # The reason an item ended (who answered it, why it was dropped) is kept for evaluation.
        note = _text(action.get('note'), MAX_NOTE, 'note', single_line=False)
        item['notes'].append({'text': note, 'line': lines})
        item.update(status=action['status'], updated_at_line=lines, updated_at=time.time())
        return item['id']

    def link_task(self, item_id, *, replace=False, **task):
        """Code-only: attach worker/task details. The model cannot write this field directly.

        With replace, the given fields become the whole record (a new worker for the item).

        Allowed on closed items on purpose: a result that arrives after someone else resolved
        the need is still recorded, so it can become a board card instead of being lost.
        """
        item = self.items.get(item_id)
        if item is None:
            raise ItemError('unknown_item')
        state = self._state()
        item['task'] = dict(task) if replace else {**(item['task'] or {}), **task}
        item['updated_at'] = time.time()
        try:
            self._save()
        except OSError:
            self._restore(state)
            raise
        self.emit('item_changed', action='link_task', item=self.get(item_id))

    def _state(self):
        return copy.deepcopy((self.items, self.order, self.counter, self.read_up_to))

    def _restore(self, state):
        self.items, self.order, self.counter, self.read_up_to = state

    def _save(self):
        if self.path is None:
            return
        temporary = self.path.with_name(f'.items-{uuid4().hex}.tmp')
        try:
            temporary.write_text(json.dumps(self.snapshot(), ensure_ascii=False, indent=2))
            temporary.replace(self.path)
        finally:
            if temporary.exists():
                os.unlink(temporary)
