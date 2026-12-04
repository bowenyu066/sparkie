"""Item list validation: the model proposes actions, code decides what enters the list."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sparkie.items import ItemList


def opened(items, lines=5, **overrides):
    action = {'action': 'open', 'content': 'Find the capacity of Hall A', 'speaker': 'Ann',
              'line': 3, 'origin': 'noticed', **overrides}
    return items.apply(action, lines)


class ItemListTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.directory = tempfile.TemporaryDirectory()
        self.items = ItemList(self.directory.name, lambda kind, **fields: self.events.append((kind, fields)))

    def tearDown(self):
        self.directory.cleanup()

    def test_open_assigns_code_ids_and_persists(self):
        first, second = opened(self.items), opened(self.items, content='Book the room')
        self.assertEqual((first, second), ({'ok': True, 'id': 'i1'}, {'ok': True, 'id': 'i2'}))
        item = self.items.get('i1')
        self.assertEqual(item['status'], 'open')
        self.assertEqual(item['source'], {'speaker': 'Ann', 'line': 3})
        self.assertEqual((item['owner'], item['owner_name']), ('nobody', None))
        saved = json.loads((Path(self.directory.name) / 'items.json').read_text())
        self.assertEqual([i['id'] for i in saved['items']], ['i1', 'i2'])
        self.assertEqual(self.events[0][0], 'item_changed')

    def test_model_cannot_choose_ids_or_task_links(self):
        self.assertEqual(opened(self.items, id='mine')['error'], 'unexpected_field')
        opened(self.items)
        result = self.items.apply({'action': 'update', 'id': 'i1', 'task': {'worker': 'w9'}}, 5)
        self.assertEqual(result['error'], 'unexpected_field')

    def test_open_rejects_invalid_fields(self):
        cases = [({'line': 0}, 'invalid_line'), ({'line': 6}, 'invalid_line'), ({'line': '3'}, 'invalid_line'),
                 ({'line': True}, 'invalid_line'), ({'content': ''}, 'invalid_content'),
                 ({'content': 'x' * 201}, 'invalid_content'), ({'origin': 'guess'}, 'invalid_origin'),
                 ({'owner': 'bob'}, 'invalid_owner'), ({'owner': 'person'}, 'invalid_owner_name'),
                 ({'owner_name': 'Bob'}, 'owner_name_without_person'), ({'speaker': None}, 'invalid_speaker')]
        for overrides, error in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(opened(self.items, **overrides), {'ok': False, 'error': error})
        self.assertEqual(self.items.snapshot()['items'], [])
        self.assertTrue(all(kind == 'item_action_rejected' for kind, _ in self.events))

    def test_content_is_collapsed_to_one_line(self):
        opened(self.items, content='  Find\nthe   capacity ')
        self.assertEqual(self.items.get('i1')['content'], 'Find the capacity')

    def test_update_owner_status_and_notes(self):
        opened(self.items)
        result = self.items.apply({'action': 'update', 'id': 'i1', 'owner': 'person', 'owner_name': 'Bob',
                                   'note': 'Bob said he will check after the meeting.'}, 7)
        self.assertTrue(result['ok'])
        item = self.items.get('i1')
        self.assertEqual((item['owner'], item['owner_name']), ('person', 'Bob'))
        self.assertEqual(item['notes'], [{'text': 'Bob said he will check after the meeting.', 'line': 7}])
        self.assertEqual(item['updated_at_line'], 7)
        self.items.apply({'action': 'update', 'id': 'i1', 'owner': 'sparkie', 'status': 'in_progress'}, 8)
        item = self.items.get('i1')
        self.assertEqual((item['owner'], item['owner_name'], item['status']), ('sparkie', None, 'in_progress'))

    def test_update_cannot_close_and_rejects_empty_or_unknown(self):
        opened(self.items)
        self.assertEqual(self.items.apply({'action': 'update', 'id': 'i1', 'status': 'done'}, 5)['error'],
                         'invalid_status')
        self.assertEqual(self.items.apply({'action': 'update', 'id': 'i1'}, 5)['error'], 'empty_update')
        self.assertEqual(self.items.apply({'action': 'update', 'id': 'i9', 'note': 'x'}, 5)['error'], 'unknown_item')

    def test_invalid_update_changes_nothing(self):
        opened(self.items)
        before = self.items.get('i1')
        result = self.items.apply({'action': 'update', 'id': 'i1', 'owner': 'sparkie', 'response': 'declined'}, 6)
        self.assertEqual(result['error'], 'invalid_response')
        self.assertEqual(self.items.get('i1'), before)

    def test_said_and_response_track_what_sparkie_offered(self):
        opened(self.items)
        self.items.apply({'action': 'update', 'id': 'i1', 'said': 'Hall A seats 200.'}, 6)
        self.items.apply({'action': 'update', 'id': 'i1', 'response': 'declined'}, 7)
        self.items.apply({'action': 'update', 'id': 'i1', 'said': 'Shall I book it?', 'offer': True}, 8)
        self.assertEqual(self.items.get('i1')['said'],
                         [{'text': 'Hall A seats 200.', 'line': 6, 'response': 'declined', 'offer': False},
                          {'text': 'Shall I book it?', 'line': 8, 'response': 'none', 'offer': True}])
        before = self.items.get('i1')
        self.assertEqual(self.items.apply({'action': 'update', 'id': 'i1', 'offer': True}, 9)['error'],
                         'offer_without_said')
        self.assertEqual(self.items.apply({'action': 'update', 'id': 'i1', 'said': 'x', 'offer': 'yes'}, 9)['error'],
                         'invalid_offer')
        self.assertEqual(self.items.get('i1'), before)

    def test_close_requires_reason_status_and_freezes_item(self):
        opened(self.items)
        self.assertEqual(self.items.apply({'action': 'close', 'id': 'i1'}, 5)['error'], 'invalid_status')
        self.assertEqual(self.items.apply({'action': 'close', 'id': 'i1', 'status': 'done'}, 5)['error'], 'invalid_note')
        self.assertEqual(self.items.apply({'action': 'close', 'id': 'i1', 'status': 'done', 'note': ' '}, 5)['error'],
                         'invalid_note')
        self.assertEqual(self.items.get('i1')['notes'], [])
        self.assertTrue(self.items.apply({'action': 'close', 'id': 'i1', 'status': 'done',
                                          'note': 'Lee answered: 200 seats.'}, 9)['ok'])
        self.assertEqual(self.items.get('i1')['status'], 'done')
        self.assertEqual(self.items.apply({'action': 'update', 'id': 'i1', 'note': 'x'}, 9)['error'], 'item_closed')
        self.assertEqual(self.items.apply({'action': 'close', 'id': 'i1', 'status': 'dropped', 'note': 'x'}, 9)['error'],
                         'item_closed')
        self.assertEqual(self.items.open_items(), [])

    def test_unknown_action_and_non_dict(self):
        self.assertEqual(self.items.apply({'action': 'delete', 'id': 'i1'}, 5)['error'], 'unknown_action')
        self.assertEqual(self.items.apply(['open'], 5)['error'], 'unknown_action')

    def test_cursor_only_moves_forward_within_transcript(self):
        self.items.advance(4, 5)
        self.assertEqual(self.items.snapshot()['read_up_to'], 4)
        with self.assertRaises(ValueError):
            self.items.advance(3, 5)
        with self.assertRaises(ValueError):
            self.items.advance(6, 5)

    def test_link_task_is_code_only(self):
        opened(self.items)
        self.items.link_task('i1', worker_id='w1', status='running')
        self.items.link_task('i1', status='completed', summary='200 seats')
        self.assertEqual(self.items.get('i1')['task'], {'worker_id': 'w1', 'status': 'completed', 'summary': '200 seats'})

    def test_late_task_result_is_recorded_on_closed_item(self):
        opened(self.items)
        self.items.apply({'action': 'close', 'id': 'i1', 'status': 'done', 'note': 'Lee answered.'}, 9)
        self.items.link_task('i1', status='completed', summary='200 seats')
        item = self.items.get('i1')
        self.assertEqual((item['status'], item['task']['summary']), ('done', '200 seats'))

    def test_failed_save_leaves_no_trace(self):
        opened(self.items)
        before = self.items.snapshot()
        with patch.object(Path, 'replace', side_effect=OSError('disk full')):
            self.assertEqual(opened(self.items), {'ok': False, 'error': 'persist_failed'})
            self.assertEqual(self.items.apply({'action': 'update', 'id': 'i1', 'note': 'x'}, 5)['error'],
                             'persist_failed')
            with self.assertRaises(OSError):
                self.items.link_task('i1', status='running')
            with self.assertRaises(OSError):
                self.items.advance(5, 5)
        self.assertEqual(self.items.snapshot(), before)
        self.assertEqual(opened(self.items)['id'], 'i2')
        self.assertEqual(list(Path(self.directory.name).glob('*.tmp')), [])

    def test_snapshot_is_a_copy(self):
        opened(self.items)
        self.items.snapshot()['items'][0]['content'] = 'changed'
        self.items.get('i1')['status'] = 'done'
        self.assertEqual(self.items.get('i1')['content'], 'Find the capacity of Hall A')
        self.assertEqual(self.items.get('i1')['status'], 'open')

    def test_memory_only_list(self):
        items = ItemList()
        self.assertTrue(opened(items)['ok'])


if __name__ == '__main__':
    unittest.main()
