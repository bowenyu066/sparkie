"""Parallel local audio → Realtime / Deepgram with a durable Codex task center."""
import argparse
import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import sys
import time
from uuid import uuid4
from urllib.parse import urlencode

from dotenv import load_dotenv
from .local_audio import device_id
from .contracts import SpeechActivity
from .providers import DeepgramEars, ProviderError, failure_details
from .realtime import RealtimeAgent
from .realtime_audio import RealtimeLocalAudio
from .browser_audio import BrowserAudio
from .task_center import TranscriptLedger, TaskCenter
from .task_workers import configured_task_worker
from .scout_backends import configured_scout
from .event_output import EventOutput
from .semantic_turns import SEMANTIC_EAGERNESS, SemanticTurnEars
from .tinker_voice import TinkerVoiceAgent, TINKER_VOICE_MODEL
from .voice_config import macos_tts_available, voice_configuration
from .workspace_services import WorkspaceServices
from .zoom_config import parse_meeting
from .board import BoardFeed
from .screen_share import ScreenShare


SHADOW_EVENT_PREFIXES = ('scout_', 'item_')
# Meetings Sparkie joins as a participant: Zoom through the native receiver, the others through a
# browser page (web_audio.py). They share one bridge, so the session treats them alike.
WEB_TRANSPORTS = ('meet', 'feishu', 'tencent')
MEETING_TRANSPORTS = ('zoom',) + WEB_TRANSPORTS
MEETING_NAMES = {'zoom': 'Zoom', 'meet': 'Google Meet', 'feishu': 'Feishu', 'tencent': 'Tencent Meeting'}
SHUTDOWN_BUDGET_SECONDS = 7.0



def wake_router_config(wake_router, context_entries):
    """Fields of the startup event that says which wake check this session uses."""
    if wake_router is None:
        return {'mode': 'rules', 'model': None, 'context_entries': 0, 'timeout_seconds': None, 'attempts': None}
    return {'mode': wake_router.mode, 'model': wake_router.model, 'context_entries': context_entries,
            'timeout_seconds': wake_router.timeout, 'attempts': getattr(wake_router, 'attempts', 1)}

BOARD_MODES = ('camera', 'share', 'off')


def board_mode():
    """How the meeting board reaches the room: as Sparkie's video (default; it stays visible while
    someone else shares), as a screen share, or not at all."""
    mode = (os.getenv('SPARKIE_ZOOM_BOARD') or 'camera').strip().lower()
    return mode if mode in BOARD_MODES else 'camera'


def board_url(workspace, page='dashboard.html', view=None):
    params = {'workspace_id': workspace.workspace_id, 'server': workspace.server}
    if view:
        params['view'] = view  # 'camera': large type for a video tile that may arrive at 640x360
    if os.getenv('SPARKIE_MEETING_TITLE'):
        params['title'] = os.getenv('SPARKIE_MEETING_TITLE')
    port = os.getenv('SPARKIE_WEB_PORT') or '5178'
    return f'http://127.0.0.1:{port}/{page}?{urlencode(params)}'


async def share_workspace(meeting, workspace, emit, mode=None):
    """Put the live meeting board in front of the room. Returns how it went out: 'camera',
    'share' or None. A camera the receiver cannot run falls back to a screen share."""
    mode = mode or board_mode()
    if mode == 'off':
        emit('zoom_share_skipped', reason='board_off')
        return None
    if not workspace.enabled or not workspace.workspace_id:
        emit('zoom_share_skipped', reason='workspace_unavailable',
             hint='Restart sparkie workspace and reconnect the session; workspace mirroring is unavailable.')
        return None
    url = board_url(workspace)
    if mode == 'camera' and getattr(meeting, 'camera_supported', False):
        try:
            camera_url = board_url(workspace, view='camera')
            await meeting.camera_on(camera_url)
            emit('zoom_camera_requested', workspace_id=workspace.workspace_id, url=camera_url)
            return 'camera'
        except Exception as exc:
            emit('zoom_camera_failed', error_type=type(exc).__name__)
    elif mode == 'camera':
        emit('zoom_camera_failed', error_type='camera_unsupported',
             hint='This Zoom receiver cannot send video (rebuild the macOS receiver); sharing the board instead.')
    try:
        await meeting.share_screen(url)
        emit('zoom_share_requested', workspace_id=workspace.workspace_id, url=url,
             hint='The workspace frontend must be running: npm --prefix frontend run dev')
        return 'share'
    except Exception as exc:
        emit('zoom_share_failed', error_type=type(exc).__name__)
        return None


async def run(args):
    os.umask(0o077)
    try:
        voice_provider, stt, keys = voice_configuration()
        if voice_provider == 'tinker' and not macos_tts_available():
            raise ValueError('SPARKIE_VOICE_PROVIDER=tinker requires macOS speech synthesis')
    except ValueError as exc:
        print(json.dumps({'type': 'configuration_error', 'invalid': str(exc)}), flush=True)
        return 1
    tinker = voice_provider == 'tinker'
    missing = [name for name in keys if not os.getenv(name)]
    if missing:
        print(json.dumps({'type': 'configuration_error', 'missing': missing}), flush=True)
        return 1
    web_link = None
    managed_audio = None
    transport = getattr(args, 'transport', 'local')
    try:
        managed_link = None
        if transport in WEB_TRANSPORTS:
            from .web_meeting.links import parse_web_meeting
            web_link = parse_web_meeting(getattr(args, 'meeting', None) or os.getenv('SPARKIE_MEETING_LINK'),
                                         platform=transport)
            if transport == 'meet':
                from .attendee_audio import meet_backend
                if meet_backend() == 'attendee':
                    managed_link = web_link
        elif transport == 'zoom':
            from .attendee_audio import zoom_backend, zoom_link
            if zoom_backend() == 'attendee':
                managed_link = zoom_link(os.getenv('ZOOM_MEETING_ID'), os.getenv('ZOOM_MEETING_PASSWORD'))
        if managed_link:
            from .attendee_audio import AttendeeAudio
            managed_audio = AttendeeAudio(managed_link, max_seconds=args.seconds,
                                          on_event=lambda *a, **kw: emit(*a, **kw))
    except ValueError as exc:
        print(json.dumps({'type': 'configuration_error', 'invalid': str(exc)}), flush=True)
        return 1
    session_id = time.strftime('%Y%m%dT%H%M%S') + '-' + uuid4().hex[:8]
    directory = args.output / session_id
    ledger = TranscriptLedger(directory)
    log = (directory / 'events.jsonl').open('a')
    started = time.monotonic()
    agent = None
    scout = None
    log_write_failures = [0]
    board = BoardFeed()
    board_fallback = []  # holds a marker while a camera board may still fall back to sharing
    screen = []  # the ScreenShare behind the voice tools, once the board is out
    share_state = ['stopped']  # the native helper's latest share state
    transport_name = getattr(args, 'transport', 'local')
    in_meeting = transport_name in MEETING_TRANSPORTS
    def emit(kind, **fields):
        if kind == 'realtime_audio_started' and agent and agent.last_speech_end is not None and audio.audio_origin is not None:
            fields['latency_ms'] = round((fields['dac_time'] - audio.audio_origin) * 1000 - agent.last_speech_end)
            fields['timing_reliable'] = audio.timing_reliable
        event = {'type': kind, 'elapsed_ms': round((time.monotonic() - started) * 1000), **fields}
        if kind in ('assistant_transcript', 'realtime_interrupted'):
            ledger.append({**event, 'source': 'bot', 'note': 'Generated reply text; interruption events mark unplayed content.'})
            if kind == 'assistant_transcript' and event.get('text'):
                asyncio.get_running_loop().create_task(
                    workspace.utterance(event['text'], 'sparkie', 'bot'))
                if scout is not None:
                    scout.sparkie_line(event['text'], source_id=fields.get('item_id'))
        elif kind == 'human_turn_committed':
            ledger.append({**event, 'event_id': 'control:' + fields['turn_id']})
            if scout is not None and event.get('text'):
                scout.human_line(fields.get('speaker') or 'Participant', fields['text'],
                                      source_id='control:' + fields['turn_id'])
            if event.get('text'):
                asyncio.get_running_loop().create_task(
                    workspace.utterance(fields['text'], fields.get('source') or 'human', 'human'))
        elif kind == 'zoom_share_state':
            share_state[0] = fields.get('state')
            if screen:
                screen[0].state_changed(fields.get('state'))
        elif kind == 'zoom_camera_state' and fields.get('state') in ('source_failed', 'unmute_failed'):
            meeting = getattr(audio, 'meeting', None)
            if board_fallback and meeting is not None:
                board_fallback.clear()  # once: a failing share must not bounce back here
                if screen:
                    screen[0].camera_url = None  # no working camera page to put back after a share
                    screen[0].showing = True
                asyncio.get_running_loop().create_task(
                    share_workspace(meeting, workspace, emit, mode='share'))
        elif kind == 'background_task':
            asyncio.get_running_loop().create_task(workspace.task_update(fields))
            if scout is not None:
                scout.task_changed(fields)
            # Media belongs on the workspace channel, never the voice/audio pipe.
            if fields.get('artifact'):
                event['artifact'] = {k: v for k, v in fields['artifact'].items() if k != 'content'}
        for board_event in board.feed(event):
            workspace.board(board_event)
        line = json.dumps(event, ensure_ascii=False)
        if kind not in ('audio_level', 'audio_output', 'audio_clear', 'transcript_partial'):
            try:
                log.write(line + '\n')
                log.flush()
            except (OSError, ValueError):
                # A full disk must not stop task results or speech from reaching the meeting.
                log_write_failures[0] += 1
        # Shadow scout telemetry stays in events.jsonl; in browser mode stdout is the media pipe.
        if not kind.startswith(SHADOW_EVENT_PREFIXES):
            console.publish(line)
    browser_transport = transport_name == 'browser'
    if managed_audio is not None:
        audio = managed_audio
    elif transport_name == 'zoom':
        from .realtime_zoom_audio import RealtimeZoomAudio
        from .zoom_audio import ZoomAudioMeeting, ZoomMacAudioMeeting
        from .zoom_config import selected_platform
        from .zoom_macos import paths
        runtime = Path('.runtime/zoom-realtime') / session_id
        if selected_platform() == 'macos':
            meeting = ZoomMacAudioMeeting(runtime, paths(Path(__file__).resolve().parents[2])[2],
                                          max_seconds=args.seconds)
        else:
            meeting = ZoomAudioMeeting(runtime, max_seconds=args.seconds)
        audio = RealtimeZoomAudio(meeting, on_event=emit)
    elif web_link is not None:
        from .realtime_zoom_audio import RealtimeZoomAudio
        from .web_audio import WebAudioMeeting
        meeting = WebAudioMeeting(Path('.runtime/web-realtime') / session_id, web_link, max_seconds=args.seconds)
        audio = RealtimeZoomAudio(meeting, on_event=emit)
    elif browser_transport:
        audio = BrowserAudio(max_seconds=args.seconds, on_event=emit)
    else:
        audio = RealtimeLocalAudio(device_id(args.input_device), device_id(args.output_device),
                                  echo_mode=args.echo_mode, max_seconds=args.seconds, on_event=emit)
    worker = configured_task_worker()
    center = TaskCenter(ledger, worker, emit)
    output_policy = None
    wake_router = None
    if in_meeting:
        from .zoom_output import ZoomOutputPolicy
        # EventOutput is initialized below before any asynchronous session work.
        output_policy = ZoomOutputPolicy(audio, lambda *a, **k: None)
        # Default: the fast model (SPARKIE_FAST_MODEL, Jev unless chosen otherwise), or the local rules when
        # it is off. A missing key is an error, never a silent switch to another model.
        router_mode = os.getenv('SPARKIE_WAKE_ROUTER') or (
            'rules' if (os.getenv('SPARKIE_FAST_MODEL') or '').strip().lower() == 'off' else 'fast')
        if router_mode == 'fast':
            from .fast import configured_fast_model
            from .wake_router import FastWakeRouter
            fast_model = configured_fast_model()
            if fast_model is None:
                raise ValueError('SPARKIE_WAKE_ROUTER=fast needs a fast model, but SPARKIE_FAST_MODEL is off: '
                                 'choose jev or luna, or set SPARKIE_WAKE_ROUTER=rules')
            wake_router = FastWakeRouter(fast_model)
        elif router_mode == 'openrouter':
            from .wake_router import OpenRouterWakeRouter
            wake_router = OpenRouterWakeRouter(os.getenv('OPENROUTER_API_KEY'),
                                               model=os.getenv('SPARKIE_WAKE_MODEL') or 'openai/gpt-6-luna')
        elif router_mode == 'devin':
            from .wake_router import DevinWakeRouter
            wake_router = DevinWakeRouter(model=os.getenv('SPARKIE_WAKE_MODEL') or 'gemini-3-5-flash-minimal')
        elif router_mode != 'rules':
            raise ValueError('SPARKIE_WAKE_ROUTER must be fast, rules, openrouter or devin')
    # SPARKIE_SCOUT=shadow runs the background scout beside the current agent and only
    # keeps the item list (items.json); work also lets it start workers. The meeting hears no difference,
    # and a bad shadow setting turns the scout off instead of stopping the meeting.
    scout_config_error = None
    try:
        scout = configured_scout(directory, emit, tasks=center)
    except ValueError as exc:
        scout_config_error = str(exc)
    # Mirror the session into a meeting workspace when the server is reachable;
    # every client failure degrades to a no-op so the meeting is unaffected.
    from .workspace_client import WorkspaceClient
    workspace = WorkspaceClient(os.getenv('SPARKIE_WORKSPACE_SERVER') or '127.0.0.1:8790')
    voice_tasks = center
    if scout is not None and scout.mode == 'work':
        # Work mode: the voice's hand-offs start their workers at once and are entered on the scout's
        # item list, so the scout knows about them; it never sits between the voice and the worker.
        from .scout import VoiceTasks
        voice_tasks = VoiceTasks(center, scout)
    if tinker:
        agent = TinkerVoiceAgent(os.environ['TINKER_API_KEY'], audio, voice_tasks, emit,
                                 model=os.getenv('TINKER_VOICE_MODEL') or TINKER_VOICE_MODEL, language=args.language,
                                 output_policy=output_policy, wake_router=wake_router, workspace=workspace)
    else:
        agent = RealtimeAgent(os.environ['OPENAI_API_KEY'], audio, voice_tasks, emit,
                              model=os.getenv('OPENAI_REALTIME_MODEL') or 'gpt-realtime-2.1',
                              output_policy=output_policy, wake_router=wake_router, workspace=workspace)
    if scout is not None and scout.mode == 'work':
        scout.voice = agent  # the scout may ask the voice to speak (scout.speak)
    dg_ready = asyncio.Event()
    stt_model = (os.getenv('OPENAI_STT_MODEL') or 'gpt-4o-mini-transcribe') if stt == 'openai' else (
        os.getenv('DEEPGRAM_MODEL') or 'nova-3')
    if stt == 'openai':
        from .openai_stt import OpenAIEars
        ears = OpenAIEars(os.environ['OPENAI_API_KEY'], session_id, rate=24000, model=stt_model,
                          language=args.language, on_ready=dg_ready.set,
                          on_partial=lambda text: emit('transcript_partial', text=text))
    else:
        ears = DeepgramEars(os.environ['DEEPGRAM_API_KEY'], session_id, rate=24000,
                            model=stt_model, language=args.language, on_ready=dg_ready.set,
                            on_partial=lambda text: emit('transcript_partial', text=text))
        if tinker:
            ears.speech_events = True
    participant_stt = getattr(audio, 'participant_transcription', False)
    turn_detection = 'openai_server_vad' if stt == 'openai' else 'deepgram'
    if participant_stt and stt == 'openai':
        from .participant_stt import ParticipantEars
        # One OpenAI transcription session per speaking participant; its server VAD ends each turn
        # and needs paced silence to do so, hence continuous_silence and a long idle window.
        ears = ParticipantEars(
            lambda: OpenAIEars(os.environ['OPENAI_API_KEY'], session_id, rate=32000, model=stt_model,
                               language=args.language, names=lambda: [
                                   user.get('name') for ident, user in audio.meeting.participants.items()
                                   if not audio.meeting.is_self(ident)]),  # who is in the meeting now
            speaker_name=audio.meeting.speaker_name, is_self=audio.meeting.is_self,
            max_streams=int(os.getenv('SPARKIE_ZOOM_MAX_STT_STREAMS') or '32'), on_event=emit,
            speech_events=True, continuous_silence=True, idle_seconds=15, sound_onsets=True)
        ears.on_ready = dg_ready.set
        # Sound onsets pause Sparkie at once; this service confirms speech 0.4-0.6 s after it starts,
        # so wait that long before resuming on a false alarm.
        agent.BARGE_IN_CONFIRM_SECONDS = .9
    elif participant_stt:
        from .participant_stt import ParticipantEars
        model = os.getenv('DEEPGRAM_MODEL') or 'nova-3'
        turn_detection = 'deepgram' if tinker else (os.getenv('SPARKIE_TURN_DETECTION') or 'semantic_vad')
        if turn_detection not in ('semantic_vad', 'deepgram', 'fast'):
            raise ValueError('SPARKIE_TURN_DETECTION must be semantic_vad, deepgram or fast')
        semantic = turn_detection == 'semantic_vad'
        # fast: a finished sentence ends its turn after 0.3 s of silence, and the words so far are offered
        # after 0.15 s so the wake check can run on them early (providers.DeepgramEars, agent.speculate).
        fast = turn_detection == 'fast'
        def participant_ears():
            if semantic:
                return SemanticTurnEars(os.environ['DEEPGRAM_API_KEY'], os.environ['OPENAI_API_KEY'],
                                        session_id, model=agent.model, stt_model=model,
                                        language=args.language, on_event=emit)
            return DeepgramEars(os.environ['DEEPGRAM_API_KEY'], session_id, rate=32000,
                                model=model, language=args.language,
                                finalize_after_ms=300 if fast else None, provisional_after_ms=150 if fast else None)
        ears = ParticipantEars(
            participant_ears,
            speaker_name=audio.meeting.speaker_name, is_self=audio.meeting.is_self,
            max_streams=int(os.getenv('SPARKIE_ZOOM_MAX_STT_STREAMS') or '32'), on_event=emit,
            speech_events=True, continuous_silence=semantic or fast or tinker,
            idle_seconds=15 if semantic or fast else 1.5,
            sound_onsets=tinker)
        ears.on_ready = dg_ready.set  # Router readiness; connections open when a participant speaks.
    queues = [asyncio.Queue(maxsize=150), asyncio.Queue(maxsize=150)]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    # Started by the launcher, which holds stdin open and sends nothing: when it closes, nobody can
    # stop this session any more, so it ends (from the waiting room too) rather than stay in the meeting.
    supervised = os.getenv('SPARKIE_STOP_ON_STDIN_CLOSE') == '1'
    async def supervisor():
        reader = asyncio.StreamReader(limit=16384)
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        try:
            while await reader.readline():
                pass
            emit('supervisor_gone')
            stop.set()
        finally:
            transport.close()
    async def frames(queue):
        while True:
            frame = await queue.get()
            if frame is None:
                return
            yield frame
    dg_active = True
    async def transcribe():
        nonlocal dg_active
        handling_transcript = False
        try:
            source = audio.participant_audio() if participant_stt else frames(queues[1])
            async for record in ears.transcribe(source):
                if isinstance(record, SpeechActivity):
                    handling_transcript = True
                    await agent.participant_speech(record)
                    handling_transcript = False
                    continue
                if not record.is_final:
                    # Words of a turn not yet ended: checked early, never part of the transcript.
                    if callable(getattr(agent, 'speculate', None)):
                        await agent.speculate(asdict(record))
                    continue
                ledger.append(record)
                emit('transcript', **asdict(record))
                if scout is not None and record.is_final:
                    scout.human_line(record.speaker, record.text, source_id=record.event_id)
                if output_policy is not None or tinker:
                    handling_transcript = True
                    await agent.human_transcript(asdict(record))
                    handling_transcript = False
                if record.is_final:
                    await workspace.utterance(record.text, record.speaker, 'human')
        except Exception as exc:
            if handling_transcript:
                stop.set()
                raise  # Agent/native failures are not degraded Deepgram coverage.
            dg_active = False
            if participant_stt or tinker:
                try:
                    await agent.participant_input_failed()
                except Exception:
                    stop.set()
                    raise
            record = {'type': 'coverage_gap',
                      'reason': 'semantic_turn_unavailable' if turn_detection == 'semantic_vad' else ('deepgram_unavailable' if stt == 'deepgram' else 'openai_stt_unavailable'),
                      'timestamp_ms': round(audio.captured_samples / 24)}
            ledger.append(record)
            details = failure_details(exc)
            if details['provider'] == 'unknown':
                details['provider'] = 'semantic_turn' if turn_detection == 'semantic_vad' else stt
            emit('transcript_degraded', **details, record=record)
            dg_ready.set()
        finally:
            if participant_stt:
                audio.disable_participant_transcription()
    async def send_audio():
        async for frame in frames(queues[0]):
            await agent.append(frame)
    async def capture():
        nonlocal dg_active
        gated = False
        async for frame in audio.audio():
            current_gate = (frame.gated if frame.gated is not None else
                            audio.echo_mode == 'speaker' and time.monotonic() < audio._gate_until)
            if current_gate != gated:
                record = {'type': 'coverage_gap' if current_gate else 'coverage_resumed',
                          'timestamp_ms': round(audio.captured_samples / 24), 'reason': getattr(audio, 'coverage_reason', 'speaker_echo_gate')}
                if participant_stt:
                    emit('realtime_input_coverage', gated=current_gate, reason='zoom_echo_gate')
                else:
                    ledger.append(record)
                    emit('transcript_coverage', **{'record': record})
                gated = current_gate
            for queue in (queues if dg_active and not participant_stt else queues[:1]):
                try:
                    queue.put_nowait(frame)
                except asyncio.QueueFull:
                    record = {'type': 'coverage_gap', 'reason': 'audio_backpressure'}
                    ledger.append(record)
                    if queue is queues[1]:
                        dg_active = False
                        dg.cancel()
                        emit('transcript_degraded', error_type='AudioBackpressure', record=record)
                    else:
                        raise ProviderError('audio_backpressure') from None
        for queue in (queues if dg_active and not participant_stt else queues[:1]):
            await queue.put(None)
    async def controls():
        reader = asyncio.StreamReader(limit=16384)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.connect_read_pipe(lambda: protocol, sys.stdin)
        try:
            while line := await reader.readline():
                try:
                    command = json.loads(line)
                    if not isinstance(command, dict):
                        raise ValueError('invalid control')
                    if browser_transport and command.get('action') in ('audio_input', 'audio_progress', 'audio_settings'):
                        audio.accept(command)
                    elif command.get('action') in ('interrupt', 'human_turn', 'confirm_delivery', 'mute', 'unmute'):
                        await agent.control(command)
                    elif command.get('action') == 'cancel_task':
                        center.cancel(command.get('task_id'))
                    elif command.get('action') == 'report_task':
                        await agent.report_task(command.get('task_id'))
                except (ValueError, TypeError):
                    emit('control_rejected', reason='invalid_command')
                except Exception as exc:
                    emit('audio_failed', reason=type(exc).__name__)
                    stop.set()
                    raise
        finally:
            transport.close()
    running = [asyncio.create_task(supervisor())] if supervised else []
    reason = 'completed'
    failure = None
    sharing_prepared = True
    # Browser output is a media protocol; CLI output is only a view of events.jsonl.
    console = EventOutput(sys.stdout, required=browser_transport)
    if output_policy is not None:
        output_policy.emit = emit
        emit('zoom_output_state', muted=True, reason='startup', remote_audibility_verified=False)
        emit('zoom_wake_router_config', **wake_router_config(
            wake_router, agent.wake_context.maxlen if wake_router else 0))
    try:
        if (in_meeting and hasattr(getattr(audio, 'meeting', None), 'share_screen')
                and os.getenv('SPARKIE_ZOOM_AUTO_WORKSPACE', '1') != '0'):
            services = WorkspaceServices(Path(__file__).resolve().parents[2], workspace.server,
                                         os.getenv('SPARKIE_WEB_PORT') or '5178', emit)
            preparing = asyncio.create_task(services.ensure())
            preparation_stop = asyncio.create_task(stop.wait())
            running.extend([preparing, preparation_stop])
            done, _ = await asyncio.wait([preparing, preparation_stop], return_when=asyncio.FIRST_COMPLETED)
            if preparation_stop in done:
                reason = 'stopped'
                return 0
            sharing_prepared = preparing.result()
        external = os.getenv('ZOOM_MEETING_ID') if transport_name == 'zoom' else session_id
        if transport_name == 'zoom' and external:
            try:
                external = parse_meeting(external)[0]  # a link and a typed number open the same workspace
            except ValueError:
                external = session_id  # never keep an unparsed link, which may carry a passcode
        if web_link is not None:
            external = web_link.code
        kind = {'zoom': 'zoom_uuid', 'local': 'local_mic', 'desktop': 'desktop_audio', 'meet': 'meet_code',
                'feishu': 'feishu_meeting', 'tencent': 'tencent_meeting'}.get(transport_name, 'browser')
        # A reused meeting number reopens the same workspace; reset gives each
        # join a fresh canvas instead of appending to the previous session.
        if await workspace.open(kind, external or session_id, reset=True,
                                title=f'{MEETING_NAMES[transport_name]} {external}' if in_meeting else f'{transport_name} session'):
            # A cancel pressed in the workspace UI lands here as a broadcast.
            workspace.on_message = lambda message: (
                center.cancel(message['task_id'])
                if message.get('type') == 'task.cancelled' and message.get('task_id')
                else None)
            emit('workspace_linked', workspace_id=workspace.workspace_id, external_id=external)
        emit('session_created', session_id=session_id, output=str(directory), model=agent.model,
             transport=transport_name, voice_provider=voice_provider)
        emit('task_backend_config', backend=worker.backend, model=worker.model, max_parallel=center.max_parallel)
        center.start()
        if scout_config_error is not None:
            emit('scout_config_failed', error=scout_config_error)
        if scout is not None:
            emit('scout_config', **scout.summary())
            scout.start()
        emit('transcription_config', provider=stt, model=stt_model,
             language=args.language, sample_rate=32000 if participant_stt else 24000,
             input_mode='per_participant' if participant_stt else 'mixed',
             foreground_input='participant_final_text' if participant_stt else ('mixed_final_text' if tinker else 'mixed_audio'),
             turn_detection=turn_detection, semantic_eagerness=SEMANTIC_EAGERNESS if turn_detection == 'semantic_vad' else None,
             barge_in='participant_interim_text' if participant_stt else 'mixed_input')
        rt = asyncio.create_task(agent.run())
        dg = asyncio.create_task(transcribe())
        running.extend([rt, dg])
        async def wait_ready():
            await asyncio.gather(agent.ready.wait(), dg_ready.wait())
        readiness = asyncio.create_task(wait_ready())
        stopper = asyncio.create_task(stop.wait())
        running.extend([readiness, stopper])
        done, _ = await asyncio.wait([rt, readiness, stopper], timeout=25, return_when=asyncio.FIRST_COMPLETED)
        if stopper in done:
            reason = 'stopped'
            return 0
        for task in (rt,):
            if task in done:
                task.result()
                raise ProviderError('provider_closed_before_ready')
        if readiness not in done:
            raise ProviderError('provider_startup_timeout')
        if dg_active:
            emit('transcript_ready', provider=stt,
                 readiness='router' if participant_stt else 'provider_connection')
        joining = asyncio.create_task(audio.join())
        running.append(joining)
        done, _ = await asyncio.wait([joining, rt, stopper], return_when=asyncio.FIRST_COMPLETED)
        if stopper in done:
            reason = 'stopped'
            return 0
        if rt in done:
            rt.result()
            raise ProviderError('provider_closed_during_audio_join')
        joining.result()
        emit('listening_ready', language=args.language, transport=transport_name,
             configured_duration_seconds=args.seconds,
             duration_basis='from_listening_ready' if args.seconds else 'manual_stop',
             duration_deadline_elapsed_ms=(round((time.monotonic() - started + args.seconds) * 1000)
                                           if args.seconds else None))
        # Share the workspace present view as the agent's screen once the bridge
        # is connected; share failures degrade to events, never session failures.
        meeting_obj = getattr(audio, 'meeting', None)
        if in_meeting and hasattr(meeting_obj, 'share_screen'):
            if sharing_prepared:
                shown = await share_workspace(meeting_obj, workspace, emit)
                if shown == 'camera':
                    board_fallback.append(True)
                if workspace.enabled and workspace.workspace_id:
                    # Sharing on request (voice tools): the board at full size; a presented report is on it.
                    controller = ScreenShare(meeting_obj, board_url(workspace), emit,
                        camera_url=board_url(workspace, view='camera') if shown == 'camera' else None)
                    controller.state = share_state[0]
                    if shown == 'share':
                        controller.showing = True
                    screen.append(controller)
                    agent.screen = controller
            else:
                emit('zoom_share_skipped', reason='workspace_services_unavailable',
                     hint='Workspace startup failed; inspect workspace_services_failed before restarting the session.')
        capturer = asyncio.create_task(capture())
        sender = asyncio.create_task(send_audio())
        control = asyncio.create_task(stop.wait() if supervised else controls())
        notifier = asyncio.create_task(agent.notify_tasks())
        running.extend([capturer, sender, control, notifier])
        done, _ = await asyncio.wait([rt, capturer, sender, stopper, notifier], return_when=asyncio.FIRST_COMPLETED)
        if scout is not None:
            # The meeting is over for new work; the flush below may still feed it final lines.
            scout.stop_work()
        for task in done:
            task.result()
        if dg.done():
            dg.result()
        if stopper in done:
            reason = 'stopped'
            audio.request_stop()
        if rt in done:
            raise ProviderError('provider_closed_early')
        # Finish already captured input and flush the final Deepgram utterance.
        await asyncio.wait_for(capturer, 1)
        await asyncio.wait_for(sender, 2)
        if reason != 'stopped' and getattr(audio, 'duration_expired', False):
            reason = 'duration_elapsed'
            emit('session_duration_elapsed', configured_duration_seconds=args.seconds,
                 message='Configured session duration reached; ending the session cleanly.')
        if reason == 'completed' and getattr(audio, 'meeting_ended', False):
            reason = 'meeting_ended'
        try:
            await asyncio.wait_for(asyncio.gather(dg, return_exceptions=True), 10 if participant_stt else 2)
        except TimeoutError:
            ledger.append({'type': 'coverage_gap', 'reason': 'deepgram_final_flush_timeout'})
            emit('transcript_degraded', error_type='FinalFlushTimeout')
    except Exception as exc:
        reason = 'failed'
        failure = failure_details(exc)
        ledger.append({'type': 'coverage_gap', 'reason': 'session_failed'})
        emit('session_failed', **failure)
    finally:
        shutdown_started = time.monotonic()
        for task in running:
            task.cancel()
        if scout is not None:
            # No new workers once shutdown starts; the scout may still read the last lines.
            scout.stop_work()
        # Persist task cancellation before waiting for provider socket cleanup.
        # The web supervisor may terminate an unresponsive process after ten seconds.
        await center.close()
        await asyncio.gather(*running, return_exceptions=True)
        try:
            await audio.leave()
        except Exception as exc:
            reason = 'failed'
            emit('audio_cleanup_failed', error_type=type(exc).__name__)
        scout_summary = None
        if scout is not None:
            # After leaving the meeting, the scout may read the last lines, but only inside one
            # shutdown budget, so the report is written before the supervisor's ten-second kill.
            remaining = SHUTDOWN_BUDGET_SECONDS - (time.monotonic() - shutdown_started)
            try:
                await scout.close(drain_seconds=max(0.0, min(scout.drain_seconds, remaining)))
            except Exception as exc:
                emit('scout_close_failed', error_type=type(exc).__name__)
            scout_summary = scout.summary()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)
        report = {'session_id': session_id, 'exit_reason': reason, 'transport': transport_name,
                  'voice_provider': voice_provider,
                  'configured_duration_seconds': args.seconds,
                  'remote_audibility_verified': False,
                  'model': agent.model, 'audio': audio.diagnostics(), 'transcript_records': len(ledger.records),
                  'transcript': sorted((r for r in ledger.records if r.get('speaker_id')),
                                       key=lambda r: (r.get('timestamp_ms', 0), r.get('event_id', '')))}
        if failure is not None:
            report['failure'] = failure
        if scout_summary is not None:
            report['scout'] = scout_summary
        try:
            emit('session_stopped', **report)
            await workspace.end_meeting()
        finally:
            await workspace.close()
            await console.close()
            report['event_output'] = console.diagnostics()
            if console.required and (console.failure or console.dropped):
                reason = report['exit_reason'] = 'failed'
            (directory / 'run.json').write_text(json.dumps(report, indent=2))
            log.close()
    return int(reason == 'failed')


def main():
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument('--transport', choices=['local', 'browser', *MEETING_TRANSPORTS], default='local')
    parser.add_argument('--meeting', help='Google Meet, Tencent Meeting or Feishu/Lark link (or SPARKIE_MEETING_LINK)')
    parser.add_argument('--language', choices=['en-US', 'en', 'zh-CN'], default='en-US')
    parser.add_argument('--seconds', type=int, default=120)
    parser.add_argument('--echo-mode', choices=['speaker', 'headphones'], default='speaker')
    parser.add_argument('--input-device')
    parser.add_argument('--output-device')
    parser.add_argument('--output', type=Path, default=Path('output/realtime'))
    args = parser.parse_args()
    if not (1 <= args.seconds <= 3600 or (args.transport == 'browser' and args.seconds == 0)):
        parser.error('seconds must be 1–3600, or 0 for a browser session ended manually')
    return asyncio.run(run(args))


if __name__ == '__main__':
    raise SystemExit(main())
