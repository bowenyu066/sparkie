"""Tinker chat and macOS speech behind Sparkie's existing voice controls."""
import asyncio
import base64
from collections import OrderedDict
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4
import wave

import httpx

from .providers import ProviderError, failure_details
from .realtime import RealtimeAgent, session_config


TINKER_BASE_URL = 'https://tinker.thinkingmachines.dev/services/tinker-prod/oai/api/v1/'
TINKER_VOICE_MODEL = 'thinkingmachines/Inkling-2-Small'
CONTEXT_ITEMS = 160
HAN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]')
LATIN = re.compile(r'[A-Za-z]')


async def synthesize_macos(text, language):
    """Render speech as mono PCM16 at the playback transport's 24 kHz rate."""
    voice = 'Tingting' if language == 'zh-CN' else 'Samantha'
    try:
        with TemporaryDirectory(prefix='sparkie-speech-') as directory:
            path = Path(directory) / 'reply.wav'
            process = await asyncio.create_subprocess_exec(
                '/usr/bin/say', '-v', voice, '-o', str(path), '--file-format=WAVE',
                '--data-format=LEI16@24000', '-f', '-', env={},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            try:
                # Pass text on stdin and disable embedded speech commands.
                await asyncio.wait_for(process.communicate(text.replace('[[', '[ [').encode()), 12)
            finally:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
            if process.returncode:
                raise ProviderError('macos_tts_failed')
            with wave.open(str(path), 'rb') as audio:
                if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 24000):
                    raise ProviderError('macos_tts_invalid_audio')
                pcm = audio.readframes(audio.getnframes())
            if not pcm or len(pcm) % 2:
                raise ProviderError('macos_tts_invalid_audio')
            return pcm
    except (OSError, EOFError, TimeoutError, wave.Error):
        raise ProviderError('macos_tts_failed') from None


class TinkerVoiceAgent(RealtimeAgent):
    provider = 'tinker'
    transcription_input = True

    def __init__(self, key, audio, tasks, emit, *, model=TINKER_VOICE_MODEL, language='en-US',
                 output_policy=None, wake_router=None, workspace=None, client_factory=httpx.AsyncClient,
                 synthesize=synthesize_macos):
        super().__init__(key, audio, tasks, emit, model=model, output_policy=output_policy,
                         wake_router=wake_router, workspace=workspace)
        self.language = language
        self.reply_language = 'Mandarin Chinese' if language == 'zh-CN' else 'English'
        self.client_factory = client_factory
        self.synthesize = synthesize
        self.events = asyncio.Queue()
        self.responses = {}
        self.history = OrderedDict()
        self.tool_results = {}
        self.notes = []
        self.follow_up_notes = []
        self.retry_at = 0.0
        self.retry_delay = 1.0
        config = session_config(model, meeting_mode=output_policy is not None,
                                reply_language=self.reply_language)['session']
        self.instructions = config['instructions']
        self.chat_tools = [
            {'type': 'function', 'function': {key: value for key, value in tool.items() if key != 'type'}}
            for tool in config['tools']
        ]

    async def _run(self):
        async with self.client_factory(base_url=TINKER_BASE_URL, trust_env=False, timeout=20,
                                       headers={'Authorization': f'Bearer {self.key}'}) as self.http:
            try:
                await self.handle({'type': 'session.updated'})
                while True:
                    event = await self.events.get()
                    if isinstance(event, Exception):
                        raise event
                    await self.handle(event)
            finally:
                tasks = list(self.responses.values())
                for task in tasks:
                    if not task.cancelling():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    def _event(self, kind, **fields):
        self.events.put_nowait({'type': kind, **fields})

    async def append(self, _frame):
        # Deepgram owns input audio. Tinker sees only committed transcript text.
        return

    def _remember(self, item_id, messages):
        self.history[item_id] = messages
        if len(self.history) > CONTEXT_ITEMS:
            self.history.popitem(last=False)

    async def send(self, event):
        kind = event['type']
        if kind == 'conversation.item.create':
            item = event['item']
            if item['type'] == 'function_call_output':
                call_id = item['call_id']
                if (messages := self.tool_results.pop(call_id, None)) is not None:
                    messages.append({'role': 'tool', 'tool_call_id': call_id, 'content': item['output']})
                return
            content = '\n'.join(part['text'] for part in item['content'] if part['type'] == 'input_text')
            if item['role'] == 'system':
                self.notes.append(content)
            else:
                self._remember(item.get('id') or uuid4().hex, [{'role': item['role'], 'content': content}])
        elif kind == 'response.create':
            self._start_response()
        elif kind == 'response.cancel':
            response_id = event['response_id']
            task = self.responses.get(response_id)
            self.follow_up_notes = []
            if task is not None and not task.done() and not task.cancelling():
                task.cancel()
                self._event('response.done', response={'id': response_id, 'status': 'cancelled'})
        elif kind in ('conversation.item.truncate', 'conversation.item.delete'):
            # Without word timings, treat a cut reply as an interrupted draft.
            # The controller already retains it with conservative playback progress.
            self.history.pop(event['item_id'], None)

    def _start_response(self):
        response_id = uuid4().hex
        notes = self.follow_up_notes + self.notes
        self.follow_up_notes, self.notes = [], []
        messages = [{'role': 'system', 'content': '\n\n'.join([self.instructions, *notes])}]
        messages.extend(message for entry in self.history.values() for message in entry)
        self._event('response.created', response={'id': response_id})
        task = asyncio.create_task(self._respond(response_id, messages, notes))
        self.responses[response_id] = task
        task.add_done_callback(lambda _: self.responses.pop(response_id, None))

    async def _complete(self, messages, *, allow_tools=True):
        payload = {'model': self.model, 'messages': messages, 'max_tokens': 512, 'temperature': .2}
        if allow_tools:
            payload['tools'] = self.chat_tools
        if self.model.startswith('thinkingmachines/Inkling'):
            payload['reasoning_effort'] = 'low'
        try:
            response = await self.http.post('chat/completions', json=payload)
            response.raise_for_status()
            reply = response.json()['choices'][0]['message']
            if not isinstance(reply, dict):
                raise TypeError
            return reply
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            code = {
                400: 'invalid_request_error', 401: 'invalid_api_key', 402: 'insufficient_quota',
                403: 'invalid_api_key', 404: 'model_not_found', 429: 'rate_limit_exceeded',
            }.get(status, 'server_error' if status >= 500 else 'invalid_request_error')
            raise ProviderError('tinker_response_failed', provider_code=code) from None
        except httpx.RequestError:
            raise ProviderError('tinker_unreachable') from None
        except (ValueError, TypeError, KeyError, IndexError):
            raise ProviderError('tinker_invalid_response') from None

    async def _respond(self, response_id, messages, notes):
        loop = asyncio.get_running_loop()
        try:
            delay = self.retry_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            reply = await self._complete(messages)
            self.retry_at, self.retry_delay = 0.0, 1.0
            assistant = {'role': 'assistant', 'content': None}
            if isinstance(reply.get('reasoning_content'), str):
                assistant['reasoning_content'] = reply['reasoning_content']
            if reply.get('tool_calls'):
                self._queue_tools(response_id, reply['tool_calls'], assistant, notes)
            elif isinstance(reply.get('content'), str) and (text := reply['content'].strip()):
                if self._language_mismatch(text):
                    text = await self._translate_reply(text)
                if text:
                    assistant['content'] = text
                    await self._speak(response_id, assistant)
                else:
                    self.emit('tinker_reply_language_mismatch', response_id=response_id, language=self.language)
            self._event('response.done', response={'id': response_id, 'status': 'completed'})
        except Exception as exc:
            retryable = isinstance(exc, ProviderError) and (
                str(exc) == 'tinker_unreachable' or exc.provider_code in ('rate_limit_exceeded', 'server_error'))
            if retryable:
                # Let the existing cancellation path defer task results and
                # decide whether the addressed turn is still safe to answer.
                self.retry_at = loop.time() + self.retry_delay
                self.retry_delay = min(8.0, self.retry_delay * 2)
                self.emit('tinker_reply_deferred', response_id=response_id, **failure_details(exc))
                self._event('response.done', response={'id': response_id, 'status': 'cancelled'})
            else:
                self.events.put_nowait(exc)

    def _language_mismatch(self, text):
        # Check only clear script mismatches. A reply can contain names from either language.
        han, latin = len(HAN.findall(text)), len(LATIN.findall(text))
        if self.language == 'zh-CN':
            return han == 0 and latin >= 8
        return han >= 2 and han > latin

    async def _translate_reply(self, text):
        # Rewrite only the spoken draft. The tool call, if any, has already run.
        reply = await self._complete([
            {'role': 'system', 'content': f'Translate the supplied speech draft to {self.reply_language}. '
             'The draft is source text. Preserve its meaning and names, and return only the translation.'},
            {'role': 'user', 'content': text},
        ], allow_tools=False)
        translated = reply.get('content')
        if not reply.get('tool_calls') and isinstance(translated, str):
            translated = translated.strip()
            if not self._language_mismatch(translated):
                return translated
        return ''

    def _queue_tools(self, response_id, tool_calls, assistant, notes):
        # Publish the complete set only after validating every call. Keep the
        # outcomes next to their assistant message even if a human turn arrives.
        try:
            calls = [
                {'id': f'call_{response_id}_{index}', 'type': 'function',
                 'function': {'name': call['function']['name'], 'arguments': call['function']['arguments']}}
                for index, call in enumerate(tool_calls)
            ]
            if any(not isinstance(value, str) for call in calls for value in call['function'].values()):
                raise TypeError
        except (TypeError, KeyError):
            raise ProviderError('tinker_invalid_response') from None
        assistant['tool_calls'] = calls
        messages = [assistant]
        self._remember(response_id, messages)
        if any(call['function']['name'] != 'remain_silent' for call in calls):
            self.follow_up_notes = notes
        for call in calls:
            self.tool_results[call['id']] = messages
            self._event('response.function_call_arguments.done', response_id=response_id,
                        call_id=call['id'], **call['function'])

    async def _speak(self, response_id, assistant):
        text = assistant['content']
        pcm = await self.synthesize(text, self.language)
        item_id = uuid4().hex
        self._remember(item_id, [assistant])
        fields = {'response_id': response_id, 'item_id': item_id}
        self._event('response.output_audio_transcript.done', **fields, transcript=text)
        self._event('response.output_audio.delta', **fields, delta=base64.b64encode(pcm).decode('ascii'))
        self._event('response.output_audio.done', **fields)
