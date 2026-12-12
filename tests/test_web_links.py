"""Google Meet and Feishu/Lark links; no network."""
import unittest

from sparkie.web_meeting.links import MeetingLink, parse_web_meeting, platform_of


class LinkTests(unittest.TestCase):
    def test_platform_is_read_from_the_link(self):
        self.assertEqual(platform_of('https://meet.google.com/abc-defg-hij'), 'meet')
        self.assertEqual(platform_of('abc-defg-hij'), 'meet')
        self.assertEqual(platform_of('https://vc.feishu.cn/j/123456789'), 'feishu')
        self.assertEqual(platform_of('vc-sg.larksuite.com/j/123456789'), 'feishu')
        self.assertIsNone(platform_of('https://zoom.us/j/81234567890'))
        self.assertIsNone(platform_of('812 3456 7890'))   # a bare number stays with Zoom
        self.assertIsNone(platform_of('https://notfeishu.cn/j/123456789'))
        self.assertIsNone(platform_of(''))

    def test_meet(self):
        want = MeetingLink('meet', 'abc-defg-hij', 'https://meet.google.com/abc-defg-hij?hl=en')
        for text in ('https://meet.google.com/abc-defg-hij', 'meet.google.com/abc-defg-hij?authuser=1&pli=1',
                     ' ABC-DEFG-HIJ ', 'abcdefghij', 'https://meet.google.com/abcdefghij'):
            self.assertEqual(parse_web_meeting(text, platform='meet' if '.' not in text else None), want, text)
        for bad in ('https://meet.google.com/', 'https://meet.google.com/landing', 'https://evil.com/abc-defg-hij',
                    'ftp://meet.google.com/abc-defg-hij', 'abc-defg'):
            with self.assertRaises(ValueError, msg=bad):
                parse_web_meeting(bad, platform='meet')

    def test_feishu_and_lark(self):
        self.assertEqual(parse_web_meeting('https://vc.feishu.cn/j/123456789'),
                         MeetingLink('feishu', '123456789', 'https://vc.feishu.cn/j/123456789'))
        self.assertEqual(parse_web_meeting('https://vc-sg.larksuite.com/j/123456789?pwd=Ab12'),
                         MeetingLink('feishu', '123456789', 'https://vc.larksuite.com/j/123456789', 'Ab12'))
        self.assertEqual(parse_web_meeting('123 456 789', platform='feishu', environ={}).url,
                         'https://vc.feishu.cn/j/123456789')
        self.assertEqual(parse_web_meeting('123-456-789', platform='feishu', environ={'SPARKIE_FEISHU_SITE': 'lark'}).url,
                         'https://vc.larksuite.com/j/123456789')
        for bad in ('https://vc.feishu.cn/j/12345', 'https://vc.feishu.cn/', 'https://feishu.cn.evil.com/j/123456789', '12345'):
            with self.assertRaises(ValueError, msg=bad):
                parse_web_meeting(bad, platform='feishu')

    def test_errors_never_repeat_the_input(self):
        secret = 'https://vc.feishu.cn/x/123456789?pwd=TopSecret1'
        with self.assertRaises(ValueError) as caught:
            parse_web_meeting(secret)
        self.assertNotIn('TopSecret1', str(caught.exception))
        with self.assertRaises(ValueError):
            parse_web_meeting('https://zoom.us/j/81234567890')


if __name__ == '__main__':
    unittest.main()
