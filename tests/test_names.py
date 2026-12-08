import unittest

from sparkie import dispatcher, names, realtime, wake_router


class AliasTests(unittest.TestCase):
    def test_no_aliases_leave_every_prompt_unchanged(self):
        self.assertEqual(names.aliases({}), [])
        self.assertEqual(names.alias_note({}), '')
        self.assertEqual(wake_router.instruction({}), wake_router.INSTRUCTION)

    def test_aliases_are_trimmed_and_limited(self):
        env = {'SPARKIE_ALIASES': ' AI   Assistant ,, Aria,' + ','.join('x' * 50 for _ in range(9))}
        found = names.aliases(env)
        self.assertEqual(found[:2], ['AI Assistant', 'Aria'])
        self.assertEqual(len(found), names.MAX_ALIASES)
        self.assertTrue(all(len(name) <= names.MAX_ALIAS_CHARS for name in found))

    def test_the_wake_check_learns_the_alias_before_the_conversation(self):
        text = wake_router.instruction({'SPARKIE_ALIASES': 'AI Assistant'})
        self.assertIn('people call Sparkie "AI Assistant"', text)
        self.assertTrue(text.endswith('Conversation JSON: '))

    def test_the_voice_and_the_dispatcher_learn_the_alias(self):
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {'SPARKIE_ALIASES': 'Aria'}):
            voice = realtime.session_config('m', meeting_mode=True)['session']['instructions']
            self.assertIn('people call Sparkie "Aria"', voice)
            self.assertIn('people call Sparkie "Aria"', dispatcher.instructions_for('work'))
        with mock.patch.dict(os.environ, {'SPARKIE_ALIASES': ''}):
            self.assertNotIn('people call Sparkie', dispatcher.instructions_for('work'))


if __name__ == '__main__':
    unittest.main()
