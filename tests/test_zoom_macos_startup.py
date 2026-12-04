"""Exercise native admission configuration without loading Zoom or opening audio."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class NativeStartupTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin' and shutil.which('clang'), 'macOS clang required')
    def test_voice_admission_defers_audio_and_configuration_errors_stop_join(self):
        native = (Path(__file__).resolve().parents[1] / 'native/zoom-macos/main.m').read_text()
        method = '- (void)onZoomSDKAuthReturn:' + native.split(
            '- (void)onZoomSDKAuthReturn:', 1)[1].split('- (void)onZoomAuthIdentityExpired', 1)[0]
        harness = r'''
#import <Foundation/Foundation.h>
typedef int ZoomSDKAuthError;
typedef int ZoomSDKError;
enum { ZoomSDKAuthError_Success = 0, ZoomSDKError_Success = 0, ZoomSDKError_Failed = 1, ZoomSDKUserType_WithoutLogin = 0 };
static BOOL autoAudio, muted, noAudio;
static BOOL previewShown, noController, noOptions, passwordPrompts;
static int configError, previewError, joins;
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
@interface ZoomSDKMeetingActionController : NSObject
@property id delegate;
@end
@implementation ZoomSDKMeetingActionController
- (void)setDelegate:(id)value { actionDelegate = value; }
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
@interface ZoomSDKMeetingService : NSObject
@property id delegate;
- (ZoomSDKMeetingConfiguration *)getMeetingConfiguration;
- (ZoomSDKMeetingActionController *)getMeetingActionController;
- (Recorder *)getRecordController;
- (ZoomSDKMeetingUIController *)getMeetingUIController;
- (int)joinMeeting:(ZoomSDKJoinMeetingElements *)join;
@end
@implementation ZoomSDKMeetingService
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
@interface ZoomSDK : NSObject
+ (ZoomSDK *)sharedSDK;
- (Settings *)getSettingService;
- (ZoomSDKMeetingService *)getMeetingService;
@end
@implementation ZoomSDK
+ (ZoomSDK *)sharedSDK { return [ZoomSDK new]; }
- (Settings *)getSettingService { return [Settings new]; }
- (ZoomSDKMeetingService *)getMeetingService { return [ZoomSDKMeetingService new]; }
@end
@interface Receiver : NSObject
@property NSDictionary *config;
@property BOOL voice;
@property int exitCode;
@property BOOL stopped;
@property BOOL stopping;
- (void)shutdown;
@end
@implementation Receiver
- (void)shutdown { self.stopped = YES; }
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
                // Voice admission must not initialize local audio before the
                // InMeeting callback can install the external microphone.
                if (mode == 0 && (autoAudio || !noAudio)) return 13;
                // The receive-only probe retains its original auto-audio mode.
                if (mode == 1 && (!autoAudio || noAudio)) return 14;
            }
        }
        // A wrong passcode is cancelled and stops the receiver instead of waiting.
        Receiver *receiver = [Receiver new];
        [receiver onJoinMeetingResponse:[ZoomSDKJoinMeetingHelper new]];
        if (!helperCancelled || !receiver.stopped || receiver.exitCode != 1) return 18;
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
