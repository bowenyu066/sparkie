"""Exercise native admission configuration without loading Zoom or opening audio."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class NativeStartupTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin' and shutil.which('clang'), 'macOS clang required')
    def test_admission_defers_audio_and_configuration_errors_stop_join(self):
        native = (Path(__file__).resolve().parents[1] / 'native/zoom-macos/main.m').read_text()
        method = '- (void)onZoomSDKAuthReturn:' + native.split(
            '- (void)onZoomSDKAuthReturn:', 1)[1].split('- (void)onZoomAuthIdentityExpired', 1)[0]
        method += '- (void)onMeetingStatusChange:' + native.split(
            '- (void)onMeetingStatusChange:', 1)[1].split('- (void)publishParticipants {', 1)[0]
        harness = r'''
#import <Foundation/Foundation.h>
typedef int ZoomSDKAuthError;
typedef int ZoomSDKError;
enum { ZoomSDKAuthError_Success = 0, ZoomSDKError_Success = 0, ZoomSDKError_Failed = 1, ZoomSDKUserType_WithoutLogin = 0 };
typedef int ZoomSDKMeetingStatus, ZoomSDKMeetingError, EndMeetingReason;
enum { ZoomSDKMeetingStatus_InMeeting, ZoomSDKMeetingStatus_Failed, ZoomSDKMeetingStatus_Ended };
enum { ActionMeetingCmd_JoinVoip, ActionMeetingCmd_UnMuteAudio };
static BOOL autoAudio, muted, noAudio;
static BOOL previewShown, noController, noOptions, passwordPrompts;
static int configError, previewError, joins;
static BOOL playbackEnabled, refuseToSilence, externalMic, voiceJoin;
static int audioJoins, unmuteCommands, audioSubscriptions;
static unsigned bridge_self_id;
@interface ZoomSDKAudioSetting : NSObject
- (int)enableMuteMicJoinVoip:(BOOL)value;
- (int)enableAutoJoinVoip:(BOOL)value;
@end
@implementation ZoomSDKAudioSetting
- (int)enableMuteMicJoinVoip:(BOOL)value { muted = value; return 0; }
- (int)enableAutoJoinVoip:(BOOL)value { autoAudio = value; return configError; }
@end
@interface Settings : NSObject
- (ZoomSDKAudioSetting *)getAudioSetting;
@end
@implementation Settings
- (ZoomSDKAudioSetting *)getAudioSetting { return [ZoomSDKAudioSetting new]; }
@end
@interface ZoomSDKJoinMeetingElements : NSObject
@property int userType;
@property long long meetingNumber;
@property NSString *password;
@property NSString *displayName;
@property NSString *onBehalfToken;
@property BOOL isNoVideo;
@property BOOL isNoAudio;
@end
@implementation ZoomSDKJoinMeetingElements
@end
@interface Recorder : NSObject
@property id delegate;
@end
@implementation Recorder
@end
@interface ZoomSDKMeetingUIController : NSObject
- (int)isShowVideoPreviewWhenJoinMeeting:(BOOL)value;
@end
@implementation ZoomSDKMeetingUIController
- (int)isShowVideoPreviewWhenJoinMeeting:(BOOL)value { previewShown = value; return previewError; }
@end
@interface ZoomSDKMeetingConfiguration : NSObject
@property BOOL disableInputPasswordWindow;
@property BOOL disablePopupWrongPasswordWindow;
@end
@implementation ZoomSDKMeetingConfiguration
- (void)setDisableInputPasswordWindow:(BOOL)value { _disableInputPasswordWindow = value; passwordPrompts = !value; }
@end
static ZoomSDKMeetingConfiguration *sharedOptions;
@protocol ZoomSDKMeetingActionControllerDelegate
@end
static id actionDelegate;
@interface User : NSObject
- (unsigned)getUserID;
@end
@implementation User
- (unsigned)getUserID { return 9; }
@end
@interface ZoomSDKMeetingActionController : NSObject
@property id delegate;
- (ZoomSDKError)enablePlayMeetingAudio:(BOOL)enabled;
- (BOOL)isPlayMeetingAudioEnabled;
- (ZoomSDKError)actionMeetingWithCmd:(int)cmd userID:(unsigned)user onScreen:(unsigned)screen;
- (User *)getMyself;
@end
@implementation ZoomSDKMeetingActionController
- (void)setDelegate:(id)value { actionDelegate = value; }
- (ZoomSDKError)enablePlayMeetingAudio:(BOOL)enabled {
    if (refuseToSilence) return ZoomSDKError_Failed;
    playbackEnabled = enabled;
    return ZoomSDKError_Success;
}
- (BOOL)isPlayMeetingAudioEnabled { return playbackEnabled; }
- (ZoomSDKError)actionMeetingWithCmd:(int)cmd userID:(unsigned)user onScreen:(unsigned)screen {
    if (playbackEnabled || externalMic != voiceJoin) _Exit(19);
    if (cmd == ActionMeetingCmd_JoinVoip) audioJoins++;
    if (cmd == ActionMeetingCmd_UnMuteAudio) unmuteCommands++;
    return ZoomSDKError_Success;
}
- (User *)getMyself { return [User new]; }
@end
typedef int JoinMeetingReqInfoType;
enum { JoinMeetingReqInfoType_None = 0 };
static BOOL helperCancelled;
@interface ZoomSDKJoinMeetingHelper : NSObject
- (JoinMeetingReqInfoType)getReqInfoType;
- (int)cancel;
@end
@implementation ZoomSDKJoinMeetingHelper
- (JoinMeetingReqInfoType)getReqInfoType { return 2; }
- (int)cancel { helperCancelled = YES; return 0; }
@end
@protocol ZoomSDKASControllerDelegate
@end
@interface ZoomSDKASController : NSObject
@property id delegate;
@end
@implementation ZoomSDKASController
@end
@interface ZoomSDKMeetingService : NSObject
@property id delegate;
- (ZoomSDKASController *)getASController;
- (ZoomSDKMeetingConfiguration *)getMeetingConfiguration;
- (ZoomSDKMeetingActionController *)getMeetingActionController;
- (Recorder *)getRecordController;
- (ZoomSDKMeetingUIController *)getMeetingUIController;
- (int)joinMeeting:(ZoomSDKJoinMeetingElements *)join;
@end
@implementation ZoomSDKMeetingService
- (ZoomSDKASController *)getASController { return [ZoomSDKASController new]; }
- (Recorder *)getRecordController { return [Recorder new]; }
- (ZoomSDKMeetingUIController *)getMeetingUIController { return noController ? nil : [ZoomSDKMeetingUIController new]; }
- (ZoomSDKMeetingConfiguration *)getMeetingConfiguration { return noOptions ? nil : sharedOptions; }
- (ZoomSDKMeetingActionController *)getMeetingActionController { return [ZoomSDKMeetingActionController new]; }
- (int)joinMeeting:(ZoomSDKJoinMeetingElements *)join {
    joins++; noAudio = join.isNoAudio;
    // Nobody is present to press Join on the SDK's preview window.
    if (previewShown) _Exit(15);
    // Nobody is present to answer a passcode dialog either.
    if (passwordPrompts || !sharedOptions.disablePopupWrongPasswordWindow) _Exit(16);
    // A passcode request must reach the receiver, or the join waits forever.
    if (actionDelegate == nil) _Exit(17);
    if (!muted || !join.isNoVideo || join.meetingNumber != 123456789) _Exit(10);
    return 0;
}
@end
@interface ZoomSDKRawDataAudioSourceController : NSObject
- (ZoomSDKError)setExternalAudioSource:(id)source;
@end
@implementation ZoomSDKRawDataAudioSourceController
- (ZoomSDKError)setExternalAudioSource:(id)source {
    externalMic = source != nil;
    return ZoomSDKError_Success;
}
@end
@interface RawDataController : NSObject
- (ZoomSDKError)getRawDataAudioSourceHelper:(ZoomSDKRawDataAudioSourceController **)source;
@end
@implementation RawDataController
- (ZoomSDKError)getRawDataAudioSourceHelper:(ZoomSDKRawDataAudioSourceController **)source {
    *source = [ZoomSDKRawDataAudioSourceController new];
    return ZoomSDKError_Success;
}
@end
@interface ZoomSDK : NSObject
+ (ZoomSDK *)sharedSDK;
- (Settings *)getSettingService;
- (ZoomSDKMeetingService *)getMeetingService;
- (RawDataController *)getRawDataController;
@end
@implementation ZoomSDK
+ (ZoomSDK *)sharedSDK { return [ZoomSDK new]; }
- (Settings *)getSettingService { return [Settings new]; }
- (ZoomSDKMeetingService *)getMeetingService { return [ZoomSDKMeetingService new]; }
- (RawDataController *)getRawDataController { return [RawDataController new]; }
@end
@interface Receiver : NSObject
@property NSDictionary *config;
@property BOOL voice;
@property int exitCode;
@property BOOL stopped;
@property BOOL stopping;
@property BOOL inMeeting;
@property NSTimer *unmuteTimer;
@property NSTimer *participantTimer;
- (void)shutdown;
@end
@implementation Receiver
- (void)shutdown { self.stopped = YES; }
- (void)ensureUnmuted {}
- (void)publishParticipants {}
- (void)tryAudio { audioSubscriptions++; }
- (void)tryStartShare {}
- (void)tryStartCamera {}
- (void)participantTick {}
''' + method + r'''
@end
int main() {
    @autoreleasepool {
        for (int mode = 0; mode < 6; mode++) {
            Receiver *receiver = [Receiver new];
            receiver.voice = mode != 1;
            receiver.config = @{ @"token": @"synthetic", @"meeting_number": @"123456789",
                                 @"meeting_password": @"synthetic", @"display_name": @"Sparkie" };
            joins = 0; previewShown = YES; passwordPrompts = YES; actionDelegate = nil;
            sharedOptions = [ZoomSDKMeetingConfiguration new];
            noController = mode == 4; noOptions = mode == 5;
            configError = mode == 2 ? 8 : 0; previewError = mode == 3 ? 8 : 0;
            [receiver onZoomSDKAuthReturn:0];
            if (mode >= 2) {
                if (joins || !receiver.stopped || receiver.exitCode != 1) return 11;
            } else {
                if (joins != 1 || receiver.stopped) return 12;
                // Both modes defer VoIP so the receiver can turn off its speaker first.
                if (autoAudio || !noAudio) return 13;
            }
        }
        // A wrong passcode is cancelled and stops the receiver instead of waiting.
        Receiver *receiver = [Receiver new];
        [receiver onJoinMeetingResponse:[ZoomSDKJoinMeetingHelper new]];
        if (!helperCancelled || !receiver.stopped || receiver.exitCode != 1) return 18;
        // Voice and the probe both disable SDK speaker output before connecting.
        // The probe stays muted, and the voice path uses the virtual source.
        for (int mode = 0; mode < 3; mode++) {
            Receiver *receiver = [Receiver new];
            receiver.voice = voiceJoin = mode != 1;
            refuseToSilence = mode == 2;
            playbackEnabled = YES;
            externalMic = NO;
            audioJoins = unmuteCommands = audioSubscriptions = 0;
            [receiver onMeetingStatusChange:ZoomSDKMeetingStatus_InMeeting meetingError:0 EndReason:0];
            if (refuseToSilence) {
                if (!receiver.stopped || receiver.exitCode != 1 || audioJoins || audioSubscriptions) return 20;
            } else {
                if (receiver.stopped || playbackEnabled || audioJoins != 1 || audioSubscriptions != 1) return 21;
                if (unmuteCommands != (voiceJoin ? 1 : 0)) return 22;
            }
            [receiver.unmuteTimer invalidate];
            [receiver.participantTimer invalidate];
        }
    }
    return 0;
}
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / 'startup.m'
            binary = Path(directory) / 'startup'
            source.write_text(harness)
            built = subprocess.run(['clang', '-fobjc-arc', '-framework', 'Foundation',
                                    str(source), '-o', str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(built.returncode, 0, built.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
