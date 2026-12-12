"""Sanitized macOS receiver startup evidence; no SDK imports or native changes."""
import re
import time

from .providers import ProviderError

# Installed macOS SDK 7.1.5 ZoomSDKErrors.h (not Linux enum values).
STATES = {0: 'idle', 1: 'connecting', 2: 'waiting_for_host', 3: 'in_meeting',
          4: 'disconnecting', 5: 'reconnecting', 6: 'failed', 7: 'ended',
          8: 'audio_ready', 9: 'other_meeting_in_progress', 10: 'waiting_room'}
HINTS = {
    'connecting': 'Zoom has not reached admission. Check whether Sparkie is in the waiting room (the SDK reports it as connecting), the meeting passcode, host meeting availability, local network/VPN and native audio-device startup; no SDK cause was reported.',
    'waiting_for_host': 'Ask the host to start the configured meeting.',
    'waiting_room': 'Ask the host to admit Sparkie from the waiting room.',
    'in_meeting': 'Check computer audio, recording permission and virtual microphone readiness.',
    'audio_ready': 'Audio connection is reported; still waiting for meeting admission and raw audio/microphone readiness.',
}


# Meeting errors with a cause the person can act on (macOS ZoomSDKMeetingError). 500 to 506 concern
# the on-behalf (OBF) token Zoom requires for meetings hosted outside the SDK app's own account.
MEETING_FAILURES = {63: 'external_meeting_restricted', 504: 'external_meeting_restricted',
                    501: 'authorized_user_not_in_meeting', 500: 'zoom_sign_in_rejected',
                    502: 'zoom_sign_in_rejected', 503: 'zoom_sign_in_rejected',
                    505: 'zoom_sign_in_rejected', 506: 'zoom_sign_in_rejected'}
FAILURE_HINTS = {
    'external_meeting_restricted': 'This meeting is hosted outside the account that owns Sparkie. Sign in with Zoom on the launcher and join the meeting yourself, then send Sparkie. If you did, Zoom also needs to approve the Sparkie app through its Marketplace review.',
    'authorized_user_not_in_meeting': 'Sparkie joins on behalf of the signed-in Zoom user, who must be in the meeting first.',
    'zoom_sign_in_rejected': 'Zoom rejected the sign-in token. Sign in with Zoom again on the launcher.',
}


RECORDING_HINTS = {
    'RECORDING_WAITING_FOR_HOST': 'Sparkie is in the meeting and will ask for recording permission as soon as the host or a co-host is there.',
    'RECORDING_REQUESTED': 'Ask the host to allow Sparkie to record. Zoom shows them a request.',
    'RECORDING_REQUEST_FAILED': 'Zoom did not send the recording request to the host; Sparkie tries again shortly.',
    'RECORDING_DENIED': 'The host declined recording, so Sparkie cannot hear the meeting. Sparkie will leave.',
}


class ZoomJoinError(ProviderError):
    def __init__(self, reason, fields):
        # All callers supply fixed reasons and the sanitized snapshot below.
        super().__init__('Zoom join: ' + reason)
        self.reason, self.fields = reason, fields

    def diagnostic_fields(self):
        return {'provider': 'zoom', 'reason': self.reason, **self.fields}


class NativeJoinProgress:
    def __init__(self, path, clock=time.monotonic):
        self.path, self.clock = path, clock
        self.offset = 0
        self.partial = b''
        self.discard_line = False
        self.state = self.error = self.end_reason = None
        self.changed_at = None
        self.stage, self.result = 'not_observed', None
        self.failure = None

    def feed_line(self, line):
        if line in (b'SDK_INIT_BEGIN (check macOS Keychain prompts if this stalls)', b'JOIN_VOIP_BEGIN'):
            self.stage, self.result = line.split(b' ', 1)[0].decode(), None
            return True
        # Raw audio needs the host's recording permission; these say where that stands.
        if line == b'RECORDING_WAITING_FOR_HOST':
            self.stage, self.result = 'RECORDING_WAITING_FOR_HOST', None
            return True
        match = re.fullmatch(rb'REQUEST_RECORDING_PRIVILEGE result=(-?[0-9]{1,5}) approver=[0-9]{1,10}', line)
        if match:
            # Not sent (the helper asks again in 10 s): nobody has a prompt to answer yet.
            self.result = int(match[1])
            self.stage = 'RECORDING_REQUESTED' if self.result == 0 else 'RECORDING_REQUEST_FAILED'
            return True
        match = re.fullmatch(rb'RECORDING_REQUEST_STATUS status=([0-9])', line)
        if match:
            # macOS ZoomSDKRequestLocalRecordingStatus: 0 granted, 1 denied, 2 timed out (asked again).
            self.stage, self.result = {0: 'RECORDING_GRANTED', 1: 'RECORDING_DENIED'}.get(
                int(match[1]), 'RECORDING_REQUESTED'), None
            if self.stage == 'RECORDING_DENIED':
                self.failure = 'recording_denied'
            return True
        match = re.fullmatch(rb'AUTO_JOIN_VOIP result=(-?[0-9]{1,5}) enabled=[01]', line)
        if match:
            self.stage, self.result = 'AUTO_JOIN_VOIP', int(match[1])
            if self.result != 0:
                self.failure = 'audio_join_config_failed'
            return True
        match = re.fullmatch(rb'JOIN_INFO_REQUIRED type=([0-9]{1,5})', line)
        if match:
            # macOS JoinMeetingReqInfoType: 1 passcode needed, 2 passcode wrong.
            self.stage, self.result = 'JOIN_INFO_REQUIRED', int(match[1])
            if self.result:  # 0 is "none"; the receiver keeps joining.
                self.failure = 'meeting_passcode_rejected' if self.result in (1, 2) else 'join_info_required'
            return True
        match = re.fullmatch(rb'MEETING_STATUS state=([0-9]{1,5}) error=([0-9]{1,5}) reason=([0-9]{1,5})', line)
        if match:
            values = tuple(map(int, match.groups()))
            if values != (self.state, self.error, self.end_reason):
                self.changed_at = self.clock()
            self.state, self.error, self.end_reason = values
            if self.state in (6, 7) and self.failure is None:
                if self.state == 6:
                    self.failure = MEETING_FAILURES.get(self.error, 'meeting_failed')
                else:
                    self.failure = 'meeting_ended_before_audio'
            return True
        match = re.fullmatch(rb'(SDK_INIT|SDK_AUTH_REQUEST|SDK_AUTH_RESULT|MUTE_ON_JOIN|JOIN_PREVIEW_OFF|PASSCODE_PROMPTS_OFF|JOIN_REQUEST|MEETING_PLAYBACK_OFF|AUDIO_SOURCE_SET|AUDIO_SOURCE_HELPER|JOIN_VOIP) result=(-?[0-9]{1,5})', line)
        if match:
            self.stage, self.result = match[1].decode(), int(match[2])
            if self.result != 0:
                self.failure = {'SDK_INIT': 'sdk_init_failed', 'SDK_AUTH_REQUEST': 'sdk_auth_failed',
                                'SDK_AUTH_RESULT': 'sdk_auth_failed', 'MUTE_ON_JOIN': 'mute_on_join_failed',
                                'JOIN_PREVIEW_OFF': 'join_preview_config_failed',
                                'PASSCODE_PROMPTS_OFF': 'join_preview_config_failed',
                                'JOIN_REQUEST': 'join_request_failed',
                                'MEETING_PLAYBACK_OFF': 'local_playback_config_failed',
                                'AUDIO_SOURCE_SET': 'audio_source_failed',
                                'AUDIO_SOURCE_HELPER': 'audio_source_failed',
                                'JOIN_VOIP': 'audio_join_failed'}[self.stage]
            return True
        return False

    def read(self):
        # Native stdout contains third-party diagnostics too: never forward raw lines.
        # Bound each poll and line buffer even if an SDK writes an enormous line.
        try:
            with self.path.open('rb') as stream:
                if self.path.stat().st_size < self.offset:
                    self.offset = 0
                    self.partial = b''
                    self.discard_line = False
                stream.seek(self.offset)
                data = stream.read(65536)
                self.offset += len(data)
        except FileNotFoundError:
            return []
        snapshots = []
        for chunk in data.splitlines(keepends=True):
            self.partial += chunk
            if len(self.partial) > 512:
                self.discard_line = True
                self.partial = b''
            if chunk.endswith(bytes([10])):
                if not self.discard_line and self.feed_line(self.partial.rstrip(bytes([13, 10]))):
                    snapshots.append(self.snapshot())
                self.partial = b''
                self.discard_line = False
        return snapshots

    def snapshot(self):
        fields = {'native_stage': self.stage}
        if self.result is not None:
            fields['sdk_result'] = self.result
        if self.state is not None:
            name = STATES.get(self.state, 'unknown')
            fields.update(meeting_state=self.state, meeting_state_name=name,
                          meeting_error=self.error, meeting_end_reason=self.end_reason,
                          state_observed_ms=round((self.clock() - self.changed_at) * 1000),
                          hint=HINTS.get(name, 'Inspect the last meeting state and verify the current meeting configuration with the host.'))
        else:
            fields['hint'] = 'Check native startup/system permission prompts and SDK authentication progress.'
        if self.stage in RECORDING_HINTS and self.state == 3:
            fields['hint'] = RECORDING_HINTS[self.stage]
        elif self.stage == 'SDK_INIT_BEGIN':
            fields['hint'] = 'Zoom SDK initialization has not returned. Check macOS Keychain prompts for SparkieZoom.'
        elif self.stage == 'JOIN_VOIP_BEGIN':
            fields['hint'] = 'The SDK audio-connect call has not returned. Inspect native CoreAudio/device startup; meeting admission alone does not prove audio readiness.'
        elif self.failure == 'local_playback_config_failed':
            fields['hint'] = 'Zoom could not turn off the receiver speaker. Verify the supported Meeting SDK version before retrying.'
        elif self.failure in FAILURE_HINTS:
            fields['hint'] = FAILURE_HINTS[self.failure]
        return fields

    def timeout_reason(self):
        return {1: 'connecting_timeout', 2: 'waiting_for_host_timeout',
                10: 'waiting_room_timeout', 3: 'audio_readiness_timeout',
                8: 'audio_readiness_timeout', 5: 'reconnecting_timeout'}.get(self.state, 'join_timeout')
