"""What differs between meeting products: getting in, and reading who is there and who is speaking.

Each platform has a STATE script that runs in the page and returns
    {state, people: [{key, name, self, speaking}], mic}
where state is one of: loading, prejoin, waiting, joined, ended, denied, not_found, sign_in, blocked
(the page refuses to let this browser in; 'denied' is for a request that people turned down);
mic is True (on), False (muted) or None (unknown). Everything else (audio, picture, the bridge) is
shared and lives in page.js and helper.py.
"""
import re


class JoinStep(Exception):
    """A join step did not find what it needed; the helper tries the step again."""


async def _first(page, locators, timeout=1500):
    """The first of several ways to find one control that is visible now, or None."""
    for locator in locators:
        try:
            target = locator.first
            await target.wait_for(state='visible', timeout=timeout)
            return target
        except Exception:
            continue
    return None


class Platform:
    name = ''
    STATE = '() => ({state: "loading", people: [], mic: null})'

    async def state(self, page):
        try:
            return await page.evaluate(self.STATE)
        except Exception:
            return {'state': 'loading', 'people': [], 'mic': None}   # mid-navigation

    async def prejoin(self, page, config):
        """Fill in the name and ask to join. Called while state is 'prejoin'."""
        raise NotImplementedError

    async def settle(self, page):
        """Once in the meeting: close anything the page puts over the call."""

    async def unmute(self, page):
        return False

    async def leave(self, page):
        return False

    async def present(self, page):
        """Start a screen share; the page's getDisplayMedia hands over Sparkie's board."""
        return False

    async def stop_present(self, page):
        return False


class TestPlatform(Platform):
    """tests/web_meeting/fake_meeting.html: a page with real loopback WebRTC and a known layout."""
    name = 'test'
    STATE = '''() => {
      const state = document.body ? (document.body.dataset.state || 'loading') : 'loading';
      const people = [...document.querySelectorAll('.tile')].map(t => ({key: t.dataset.id, name: t.dataset.name,
        self: t.dataset.self === '1', speaking: t.dataset.speaking === '1'}));
      const mic = document.body && document.body.dataset.mic ? document.body.dataset.mic === 'on' : null;
      return {state, people, mic};
    }'''

    async def prejoin(self, page, config):
        await page.fill('#name', config['display_name'])
        await page.click('#join')

    async def unmute(self, page):
        await page.click('#mic')
        return True

    async def leave(self, page):
        await page.click('#leave')
        return True

    async def present(self, page):
        await page.click('#present')
        return True

    async def stop_present(self, page):
        await page.click('#stop-present')
        return True


class Meet(Platform):
    """Google Meet in English (the link carries hl=en)."""
    name = 'meet'
    STATE = r'''() => {
      const text = document.body ? document.body.innerText : '';
      const has = re => re.test(text);
      const q = s => document.querySelector(s);
      let state = 'loading';
      if (location.hostname === 'accounts.google.com') state = 'sign_in';
      else if (has(/Asking to (be let in|join)|You.ll join the call when someone lets you in|Please wait until a meeting host brings you into the call/i)) state = 'waiting';
      // Meet also shows Leave call and generates local audio in the waiting room.
      // Require an in-call control before enabling audio or reporting admission.
      else if (q('button[aria-label*="Leave call" i]') &&
               [...document.querySelectorAll('button[aria-label]')].some(button =>
                 /^(People|Show everyone|Raise hand|Share screen|Show everyone in this call)$/i.test(button.getAttribute('aria-label'))
                 && button.getClientRects().length)) state = 'joined';
      // Someone was asked and said no, or nobody answered: denied. The bare refusal page is also
      // what Meet shows a browser it turns away unasked: blocked (the helper, which knows whether
      // the request ever waited on anyone, makes that not_admitted when it had).
      else if (has(/denied your request|No one responded to your request/i)) state = 'denied';
      else if (has(/can.t join this (video )?call/i)) state = 'blocked';
      else if (has(/Check your meeting code|Invalid video call name|meeting code (is|has) (invalid|expired)/i)) state = 'not_found';
      else if (has(/You left the (meeting|call)|removed from the meeting|The (call|meeting) (has )?ended|Return(ing)? to home screen/i)) state = 'ended';
      else if (q('button[aria-label*="Leave call" i]')) state = 'waiting';
      else if (has(/Ask to join|Join now|Ready to join\?|What.s your name\?/i)) state = 'prejoin';
      else if (has(/Sign in/i) && has(/to join this (meeting|call)/i)) state = 'sign_in';
      const people = [];
      if (state === 'joined') {
        const seen = new Set();
        for (const tile of document.querySelectorAll('[data-participant-id]')) {
          const key = tile.getAttribute('data-participant-id');
          if (!key || seen.has(key)) continue;
          seen.add(key);
          const label = tile.querySelector('[data-self-name], .notranslate');
          const name = ((label && label.textContent) || '').trim();
          const self = !!tile.querySelector('[data-self-name]') && /\(You\)|^You$/.test((tile.innerText || '')) || tile.hasAttribute('data-is-self');
          people.push({key, name, self, speaking: window.__sparkieMeetSpeaking ? window.__sparkieMeetSpeaking(tile) : false});
        }
      }
      const micButton = q('button[aria-label*="microphone" i][data-is-muted]');
      const mic = micButton ? micButton.getAttribute('data-is-muted') === 'false' : null;
      return {state, people, mic};
    }'''

    async def prejoin(self, page, config):
        name = await _first(page, [page.get_by_label(re.compile('your name', re.I)),
                                   page.get_by_placeholder(re.compile('your name', re.I)),
                                   page.locator('input[type="text"]')])
        if name is not None and await name.is_editable():
            await name.fill(config['display_name'], timeout=2000)
        join = await _first(page, [page.get_by_role('button', name=re.compile(r'^(ask to join|join now|join anyway)$', re.I)),
                                   page.get_by_text(re.compile(r'^(Ask to join|Join now)$'))], timeout=4000)
        if join is None:
            raise JoinStep('join_button_not_found')
        await join.click()

    async def settle(self, page):
        for _ in range(3):
            button = await _first(page, [page.get_by_role('button', name=re.compile(r'^(got it|dismiss|close)$', re.I))], timeout=400)
            if button is None:
                return
            try:
                await button.click(timeout=1000)
            except Exception:
                return

    async def unmute(self, page):
        button = await _first(page, [page.locator('button[aria-label*="microphone" i][data-is-muted="true"]')], timeout=500)
        if button is None:
            return False
        await button.click()
        return True

    async def leave(self, page):
        button = await _first(page, [page.locator('button[aria-label*="Leave call" i]')], timeout=1000)
        if button is None:
            return False
        await button.click()
        return True

    async def present(self, page):
        button = await _first(page, [page.locator('button[aria-label*="Share screen" i]'),
                                     page.locator('button[aria-label*="Present now" i]')], timeout=1500)
        if button is None:
            return False
        await button.click()
        return True

    async def stop_present(self, page):
        button = await _first(page, [page.get_by_role('button', name=re.compile('stop (presenting|sharing)', re.I))], timeout=1500)
        if button is None:
            return False
        await button.click()
        return True


class WebConference(Platform):
    """Chinese and English browser calls with a landing page followed by a preview."""
    STATE = r'''() => {
      const text = document.body?.innerText || '';
      const controls = [...document.querySelectorAll('button,[role="button"],[aria-label],[title],a')]
        .filter(e => e.getClientRects().length);
      const find = re => controls.some(e => [e.innerText,e.title,e.ariaLabel].some(v => v && re.test(v.trim())));
      const has = re => re.test(text);
      let state = 'loading';
      if (/^(accounts|passport|login)\./i.test(location.hostname)) state = 'sign_in';
      // Feishu uses an unlabeled hang-up icon. Its toolbar appears only after admission.
      else if (find(/^(Meeting Details|会议详情|会议信息)$/i) && find(/^(Mic|麦克风)$/i)
               && find(/^(Camera|摄像头)$/i) && find(/^(Share|共享|共享屏幕)$/i)) state = 'joined';
      else if (find(/^(leave( meeting)?|离开(会议)?|退出会议)$/i)) state = 'joined';
      else if (has(/please log in to join|请(先)?登录后(再)?(加入|入会)|登录后(才能|方可)?(加入|入会)|登录腾讯会议/i)) state = 'sign_in';
      else if (has(/会议已结束|你已离开会议|已被移出会议|Meeting (has )?ended|You.ve left the meeting|removed from the meeting/i)) state = 'ended';
      else if (has(/会议不存在|会议号(无效|不存在|错误)|Meeting (does not|doesn.t) exist|Invalid meeting ID|Meeting ID (is )?(invalid|not found)/i)) state = 'not_found';
      else if (has(/密码错误|密码不正确|incorrect pass(word|code)|wrong pass(word|code)/i)) state = 'passcode_rejected';
      else if (has(/拒绝了你的入会|无法加入会议|declined your request|Unable to join/i)) state = 'denied';
      else if (has(/已进入等候室|等待主持人|in the waiting room|Waiting for the host/i)) state = 'waiting';
      else if (find(/^(Joining\.{3}|正在入会|正在加入会议)$/i)) state = 'loading';
      else if (has(/网页入会|网页版入会|浏览器入会|网页加入|网页端入会|Join from browser|Join on (this )?browser|Join on Web|加入会议|Join (a )?Meeting|输入你的姓名|Enter your name|会议密码|meeting pass(word|code)/i)) state = 'prejoin';
      else if (has(/下载腾讯会议|打开腾讯会议|使用客户端入会|Download VooV/i)) state = 'web_unavailable';
      const people = [];
      for (const tile of document.querySelectorAll('[data-participant-id],[data-user-id]')) {
        const key = tile.dataset.participantId || tile.dataset.userId;
        const name = tile.querySelector('[class*="nickname"],[class*="user-name"]')?.innerText?.trim();
        if (key && name) people.push({key, name, self: tile.dataset.isSelf === 'true',
          speaking: tile.dataset.speaking === 'true'});
      }
      // Feishu renders separate compact and full toolbars. Ignore hidden duplicates
      // and the per-person mic controls inside participant tiles.
      const micIcon = controls.find(e => e.tagName === 'BUTTON' && /^(Mic|麦克风)$/i.test(e.innerText.trim()))
        ?.querySelector('svg[data-icon]')?.getAttribute('data-icon');
      const mic = micIcon === 'MicFilled' ? true : micIcon === 'MicOffFilled' ? false :
                  find(/^(unmute|解除静音|取消静音|开启麦克风)$/i) ? false :
                  find(/^(mute|静音|关闭麦克风)$/i) ? true : null;
      const step = has(/Change name in meeting|修改会中名称|修改入会名称/i) ? 'rename' :
                   document.querySelector('input[type=password]') ? 'password' : 'join';
      return {state, people, mic, step};
    }'''

    async def action(self, page, pattern):
        label = re.compile(pattern, re.I)
        button = await _first(page, [page.get_by_role('button', name=label),
                                     page.get_by_text(label), page.get_by_title(label)], timeout=250)
        if button is None:
            return False
        await button.click(timeout=2500)
        return True

    async def prejoin(self, page, config):
        if await self.action(page, r'^(网页入会|网页版入会|网页端入会|网页加入|(?:使用)?浏览器入会|Join (?:from|in) (?:your )?browser|Join on Web|Join On This Browser( \(Beta\))?)$'):
            return
        rename = page.get_by_text(re.compile(r'^(Change name in meeting|修改会中名称|修改入会名称)$', re.I))
        if await rename.first.is_visible():
            field = page.locator('input.ud__native-input:visible:not(#preview-number-input)')
            if await field.count() != 1:
                raise JoinStep('display_name_not_found')
            await field.fill(config['display_name'], timeout=2000)
            if not await self.action(page, r'^(Confirm|确认|确定)$'):
                raise JoinStep('display_name_confirmation_not_found')
            return
        ident = page.locator('#preview-number-input:visible').first
        if await ident.is_visible() and not (await ident.input_value()).strip():
            await ident.fill(config['code'])
        name = await _first(page, [page.locator('#nickname-input'),
                                   page.get_by_placeholder(re.compile(r'^(Name|姓名|你的姓名|名字|请输入您的姓名|入会名称)$', re.I))], timeout=400)
        if name is not None and await name.is_editable():
            await name.fill(config['display_name'], timeout=2000)
        password = page.locator('input[type=password]:visible,input[placeholder*="会议密码"]:visible').first
        if await password.is_visible():
            if not config.get('passcode'):
                raise PasscodeRequired
            await password.fill(config['passcode'])
            if await self.action(page, r'^(确认|确定|Confirm|OK)$'):
                return
        if not await self.action(page, r'^(Join|Join (a )?Meeting|加入|加入会议|立即入会)( ?[(（](Beta|测试版)[)）])?$'):
            raise JoinStep('join_button_not_found')

    async def unmute(self, page):
        return await self.action(page, r'^(unmute|解除静音|取消静音|开启麦克风)$')

    async def leave(self, page):
        if not await self.action(page, r'^(leave( meeting)?|离开(会议)?|退出会议)$'):
            return False
        await self.action(page, r'^(leave meeting|离开会议|退出会议)$')
        return True

    async def present(self, page):
        return await self.action(page, r'^(share screen|共享屏幕|共享内容)$')

    async def stop_present(self, page):
        return await self.action(page, r'^(stop sharing|停止共享|结束共享)$')


class Feishu(WebConference):
    name = 'feishu'

    async def unmute(self, page):
        mic = page.get_by_role('button', name=re.compile(r'^(Mic|麦克风)$', re.I)).filter(
            has=page.locator('svg[data-icon="MicOffFilled"]'))
        if await mic.count() == 1:
            await mic.click(timeout=2000)
            return True
        return await super().unmute(page)

    async def leave(self, page):
        hangup = page.locator('button:visible:has(svg[data-icon="CallEndFilled"])')
        if await hangup.count() != 1:
            return await super().leave(page)
        await hangup.click(timeout=2000)
        await self.action(page, r'^(leave( meeting)?|离开(会议)?|退出会议)$')
        return True

    async def present(self, page):
        return await self.action(page, r'^(share|share screen|共享|共享屏幕|共享内容)$')


class Tencent(WebConference):
    """Check the alternatives menu before giving up on an app launch page."""
    name = 'tencent'
    ENTRY = r'''() => {
      const text = document.body?.innerText || '';
      if (/会议已结束|已结束|Meeting ended|Meeting has ended/i.test(text)) return 'ended';
      if (/网页(?:版|端)?入会|浏览器入会|网页加入|Join (?:from|in) (?:your )?browser|Join on Web/i.test(text)) return 'web';
      if (document.querySelector('input[placeholder*="入会名称"],input[placeholder*="姓名"],input[placeholder*="会议密码"],input[type="password"],video')) return 'preview';
      if (/Go to Meeting Details|返回会议详情|前往会议详情|查看会议详情/i.test(text)) return 'details';
      // The initial server-rendered card may briefly show just the phone and app
      // buttons. Only treat phone entry as conclusive inside the expanded menu.
      if (/More join methods|更多入会方式|其他入会方式/i.test(text)) {
        return /Join by Phone|电话入会|电话加入/i.test(text) ? 'phone' : 'methods';
      }
      if (/打开腾讯会议|下载腾讯会议|客户端入会|Download VooV|Launch Meeting|加入会议|Join Now|小程序入会|WeChat Mini Program/i.test(text)) return 'desktop';
      return null;
    }'''
    MENUS = {'details': r'^(Go to Meeting Details|返回会议详情|前往会议详情|查看会议详情)$',
             'methods': r'^(More join methods|更多入会方式|其他入会方式)$'}

    def __init__(self):
        self.attempts = {}

    async def state(self, page):
        result = await super().state(page)
        if result['state'] not in ('loading', 'prejoin', 'web_unavailable'):
            return result
        try:
            entry = await page.evaluate(self.ENTRY)
        except Exception:
            return {'state': 'loading', 'people': [], 'mic': None}
        if entry == 'ended':
            result.update(state='ended')
        elif entry == 'phone':
            result.update(state='phone_only')
        elif entry == 'desktop' or self.attempts.get(entry, 0) >= 3:
            result.update(state='web_unavailable')
        elif entry:
            result.update(state='prejoin', step=entry)
        return result

    async def prejoin(self, page, config):
        # Recheck after navigation. Never use the invitation's generic native Join button.
        entry = await page.evaluate(self.ENTRY)
        if entry in self.MENUS:
            self.attempts[entry] = self.attempts.get(entry, 0) + 1
            await self.action(page, self.MENUS[entry])
        elif entry == 'web':
            await self.action(page, r'^(网页入会|网页版入会|网页端入会|网页加入|(?:使用)?浏览器入会|Join (?:from|in) (?:your )?browser|Join on Web)$')
        elif entry == 'preview':
            await super().prejoin(page, config)


class PasscodeRequired(Exception):
    pass


PLATFORMS = {platform.name: platform for platform in (TestPlatform, Meet, Feishu, Tencent)}
