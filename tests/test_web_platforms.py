"""Local browser fixtures for the web entry flow. No live accounts or meeting numbers."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from sparkie import web_audio
from sparkie.web_meeting.links import parse_web_meeting
from sparkie.web_meeting.platforms import Feishu, Tencent, Meet, PasscodeRequired


class WebPlatformTests(unittest.TestCase):
    def test_links(self):
        link = parse_web_meeting('meeting.tencent.com/dw/Ab_c12?pwd=a%2Bb&from=test')
        self.assertEqual(link.url, 'https://meeting.tencent.com/dw/Ab_c12')
        self.assertEqual((link.platform, link.code, link.passcode), ('tencent', 'Ab_c12', 'a+b'))
        for bad in ('https://meeting.tencent.com.evil.org/dw/123456', 'meeting.tencent.com/download',
                    'ftp://meeting.tencent.com/dm/AAAAAA', '123456789'):
            with self.assertRaises(ValueError):
                parse_web_meeting(bad, platform='tencent')
        self.assertEqual(parse_web_meeting('vc.feishu.cn/w/123456789?lang=en-US').code, '123456789')

    def test_edge_reuses_only_its_own_profile(self):
        with tempfile.TemporaryDirectory() as root, patch.object(web_audio, 'browser_binary', return_value='edge'):
            env = {'SPARKIE_WEB_BROWSER': 'edge', 'SPARKIE_WEB_PROFILE_DIR': root}
            commands = []

            def launch(command):
                commands.append(command)
                profile = Path(next(arg.split('=', 1)[1] for arg in command if arg.startswith('--user-data-dir=')))
                (profile / 'Default').mkdir(exist_ok=True)
                return subprocess.CompletedProcess(command, 0)

            self.assertEqual(web_audio.sign_in('meet', env, run=launch), 0)
            profile = Path(root).resolve() / 'msedge' / 'meet'
            self.assertIn(f'--user-data-dir={profile}', commands[0])
            self.assertEqual(web_audio.signed_in_profile('meet', env), profile)
            self.assertIsNone(web_audio.signed_in_profile('feishu', env))
            self.assertIsNone(web_audio.signed_in_profile('meet', dict(env, SPARKIE_WEB_BROWSER='chrome')))


@unittest.skipUnless(web_audio.chrome_binary(), 'requires Chrome')
class PageTests(unittest.IsolatedAsyncioTestCase):
    async def test_web_controls(self):
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='chrome')
            page = await browser.new_page()
            feishu = Feishu()
            await page.set_content('<p>Join Meeting</p><input id="preview-number-input"><input id="nickname-input">'
                                   '<button onclick="document.body.dataset.sent=1">Join (Beta)</button>')
            self.assertEqual((await feishu.state(page))['state'], 'prejoin')
            await feishu.prejoin(page, {'code': '123456789', 'display_name': 'Sparkie'})
            self.assertEqual(await page.input_value('#preview-number-input'), '123456789')
            self.assertEqual(await page.input_value('#nickname-input'), 'Sparkie')
            self.assertEqual(await page.get_attribute('body', 'data-sent'), '1')
            await page.set_content('<p>Join Meeting</p><div>Change name in meeting</div>'
                                   '<input class="ud__native-input"><button onclick="this.remove()">Confirm</button>')
            self.assertEqual((await feishu.state(page))['step'], 'rename')
            await feishu.prejoin(page, {'display_name': 'Sparkie'})
            self.assertEqual(await page.input_value('input'), 'Sparkie')
            self.assertEqual(await page.locator('button').count(), 0)
            # Feishu shows an icon-only hangup control after admission.
            toolbar = '<button>Meeting Details</button><button>Mic</button><button>Camera</button>'
            await page.set_content(toolbar)
            self.assertNotEqual((await feishu.state(page))['state'], 'joined')
            await page.set_content(toolbar + '<button>Share</button>')
            self.assertEqual((await feishu.state(page))['state'], 'joined')
            await page.set_content(toolbar.replace('Mic', '<svg data-icon="MicOffFilled"></svg>Mic')
                                   + '<button>Share</button><button onclick="this.remove()">'
                                   '<svg data-icon="CallEndFilled"></svg></button>'
                                   '<button hidden><svg data-icon="CallEndFilled"></svg></button>')
            self.assertIs((await feishu.state(page))['mic'], False)
            await page.evaluate("""() => document.querySelector('[data-icon="MicOffFilled"]')
                                .setAttribute('data-icon', 'MicFilled')""")
            self.assertIs((await feishu.state(page))['mic'], True)
            self.assertTrue(await feishu.leave(page))
            self.assertEqual(await page.locator('[data-icon="CallEndFilled"]').count(), 1)
            for platform, html, state in [
                (feishu, 'Join Meeting<button disabled>Joining...</button>', 'loading'),
                (feishu, 'Join Meeting<br>Please log in to join this meeting', 'sign_in'),
                (feishu, '<button>Leave</button><button>Unmute</button>', 'joined'),
                (Meet(), "You can't join this video call", 'blocked'),
                (Meet(), '<button aria-label="Leave call"></button>', 'waiting'),
                (Meet(), 'Please wait until a meeting host brings you into the call<button aria-label="Leave call"></button><button aria-label="Chat with everyone"></button>', 'waiting'),
                (Meet(), '<button aria-label="Leave call"></button><button aria-label="Chat with everyone"></button>', 'waiting'),
                (Meet(), 'Asking to join<button aria-label="Leave call"></button><button hidden aria-label="People"></button>', 'waiting'),
                (Meet(), '<button aria-label="Leave call"></button><button aria-label="People"></button>', 'joined'),
                (Tencent(), '<button>More join methods</button>Join by Phone<button>Join Now</button>', 'phone_only'),
                (Tencent(), '更多入会方式 电话入会 网页入会', 'prejoin'),
                (Tencent(), '下载腾讯会议', 'web_unavailable'),
                (Tencent(), '<button>加入会议</button>打开腾讯会议', 'web_unavailable'),
                (Tencent(), '下载腾讯会议<button>网页入会</button>', 'prejoin'),
                (Tencent(), '<button>网页入会</button>', 'prejoin'),
                (Tencent(), '<button>离开会议</button><button>解除静音</button>', 'joined'),
            ]:
                await page.set_content(html)
                status = await platform.state(page)
                self.assertEqual(status['state'], state, html)
                if state == 'joined' and not isinstance(platform, Meet):
                    self.assertFalse(status['mic'])
            tencent = Tencent()
            await page.set_content("""
              <span onclick="this.remove();document.querySelector('#methods').hidden=false">Go to Meeting Details</span>
              <button>Download VooV Meeting</button>
              <button hidden id="methods" onclick="document.querySelector('#web').hidden=false">More join methods</button>
              <button onclick="document.body.dataset.native=1">Join Now</button>
              <button hidden id="web" onclick="document.body.dataset.web=1">Join from browser</button>
            """)
            for step in ('details', 'methods', 'web'):
                self.assertEqual((await tencent.state(page))['step'], step)
                await tencent.prejoin(page, {})
            self.assertEqual(await page.get_attribute('body', 'data-web'), '1')
            self.assertIsNone(await page.get_attribute('body', 'data-native'))
            await page.set_content('<button>更多入会方式</button><button>加入会议</button>')
            tencent = Tencent()
            for _ in range(3):
                await tencent.prejoin(page, {})
            self.assertEqual((await tencent.state(page))['state'], 'web_unavailable')
            await page.set_content('<input type="password" placeholder="会议密码">')
            with self.assertRaises(PasscodeRequired):
                await feishu.prejoin(page, {})
            await browser.close()
