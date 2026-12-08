// Zoom receiver. Probe mode logs frame diagnostics only; voice mode additionally
// runs the loopback PCM bridge shared with the Linux path. No PCM, meeting
// credentials, or JWTs are logged.
#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>
#import <ZoomSDK/ZoomSDK.h>
#import <ZoomSDK/ZoomSDKRawDataAudioSourceController.h>
#include <arpa/inet.h>
#include <libkern/OSByteOrder.h>
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

// Loopback TCP bridge. Same wire protocol as native/zoom-linux/VoiceBridge.cpp:
// type:1 byte + length:4 bytes big-endian + payload. Network I/O never runs
// inside the Zoom audio callback.
static _Atomic int bridge_client = -1;
static _Atomic BOOL bridge_sending = NO, bridge_playing = NO;
static _Atomic unsigned bridge_generation = 0;
static _Atomic long long bridge_gate_until = 0;
static BOOL bridge_mixed_audio = NO;
static char bridge_token[65];
static int bridge_port;
static BOOL bridge_participant_audio = YES;
static _Atomic unsigned bridge_self_id = 0;
static long long bridge_audio_origin;
static long long bridge_sdk_origin = -1, bridge_sdk_offset;
static pthread_mutex_t clock_mutex = PTHREAD_MUTEX_INITIALIZER;
static _Atomic long long bridge_last_heartbeat = 0;
static ZoomSDKAudioRawDataSender *bridge_sender;  // sender_mutex
static NSMutableArray<NSData *> *bridge_outgoing; // out_mutex
static NSData *bridge_pending;                    // play_mutex; first 4 bytes are the playback id
static NSData *bridge_cancel_id;                  // play_mutex; acknowledgement after worker quiesces
@protocol SparkieShareControl <NSObject>
- (void)shareWindowCommand:(NSString *)url;
- (void)cameraCommand:(NSString *)url;
- (void)cameraSending:(BOOL)on;
- (void)bridgeClosed;
@end
static id<SparkieShareControl> app_delegate;      // main-thread receiver for UI commands
static pthread_mutex_t out_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t out_cv = PTHREAD_COND_INITIALIZER;
static pthread_mutex_t play_mutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t play_cv = PTHREAD_COND_INITIALIZER;
static pthread_mutex_t sender_mutex = PTHREAD_MUTEX_INITIALIZER;

static long long bridge_millis(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000LL + ts.tv_nsec / 1000000;
}
static void bridge_fail(void) {
    int fd = bridge_client;
    if (fd >= 0) shutdown(fd, SHUT_RDWR);
    bridge_generation++;
}
static void bridge_emit(char type, const void *data, unsigned size) {
    if (bridge_client < 0) return;
    NSMutableData *packet = [[NSMutableData alloc] initWithLength:5 + size];
    char *bytes = packet.mutableBytes;
    bytes[0] = type;
    uint32_t length = htonl(size);
    memcpy(bytes + 1, &length, 4);
    if (size) memcpy(bytes + 5, data, size);
    pthread_mutex_lock(&out_mutex);
    if (bridge_outgoing.count >= 500) {
        pthread_mutex_unlock(&out_mutex);
        bridge_fail();
        return;
    }
    [bridge_outgoing addObject:packet];
    pthread_mutex_unlock(&out_mutex);
    pthread_cond_signal(&out_cv);
}
// Fixed classifications and numeric values only, never SDK strings or PCM.
static void bridge_error_detail(const char *reason, int result, unsigned playback_id, unsigned frame_index) {
    NSDictionary *detail = @{@"version": @1, @"reason": @(reason), @"sdk_result": @(result),
                              @"playback_id": @(playback_id), @"frame_index": @(frame_index)};
    NSData *payload = [NSJSONSerialization dataWithJSONObject:detail options:0 error:nil];
    printf("BRIDGE_ERROR %.*s\n", (int)payload.length, (const char *)payload.bytes);
    bridge_emit('E', payload.bytes, (unsigned)payload.length);
}
static void bridge_error(const char *reason) { bridge_error_detail(reason, -1, 0, 0); }
static void bridge_cancel(NSData *identifier) {
    pthread_mutex_lock(&play_mutex);
    bridge_generation++;
    bridge_pending = nil;
    if (bridge_playing) bridge_cancel_id = identifier;
    else bridge_emit('K', identifier.bytes, 4);
    pthread_mutex_unlock(&play_mutex);
}
static BOOL bridge_transfer(int fd, void *data, size_t size, BOOL writing) {
    char *cursor = data;
    while (size) {
        ssize_t n = writing ? send(fd, cursor, size, 0) : recv(fd, cursor, size, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return NO;
        cursor += n;
        size -= n;
    }
    return YES;
}
// Sends pending PCM to the virtual microphone paced at 20 ms per 1280-byte chunk.
static void *bridge_playback(void *unused) {
    for (;;) {
        NSData *data;
        unsigned gen;
        pthread_mutex_lock(&play_mutex);
        while (!bridge_pending) pthread_cond_wait(&play_cv, &play_mutex);
        data = bridge_pending;
        bridge_pending = nil;
        bridge_playing = YES; // Reserve the slot while holding play_mutex.
        gen = bridge_generation;
        pthread_mutex_unlock(&play_mutex);
        BOOL ok = YES;
        int sdk_result = -1;
        const char *failure_reason = "microphone_unavailable";
        long long next = bridge_millis(), began = next, previous = next;
        double max_gap = 0, min_gap = 1000000, early_max_gap = 0, max_send = 0;
        unsigned frames = 0, short_gaps = 0, long_gaps = 0;
        const char *bytes = data.bytes;
        for (NSUInteger offset = 4; offset < data.length; offset += 1280) {
            if (gen != bridge_generation) { ok = NO; break; }
            char chunk[1280] = {0};
            memcpy(chunk, bytes + offset, MIN((NSUInteger)1280, data.length - offset));
            ZoomSDKError result;
            pthread_mutex_lock(&sender_mutex);
            if (!bridge_sender || !bridge_sending) {
                pthread_mutex_unlock(&sender_mutex);
                ok = NO;
                break;
            }
            long long now = bridge_millis();
            double gap = (double)(now - previous);
            if (frames) {
                max_gap = MAX(max_gap, gap); min_gap = MIN(min_gap, gap);
                if (now - began < 2000) early_max_gap = MAX(early_max_gap, gap);
                if (gap < 5) ++short_gaps;
                if (gap > 40) ++long_gaps;
            }
            previous = now; ++frames;
            result = [bridge_sender send:chunk dataLength:1280 sampleRate:32000 channel:ZoomSDKAudioChannel_Mono];
            max_send = MAX(max_send, (double)(bridge_millis() - now));
            pthread_mutex_unlock(&sender_mutex);
            if (result != ZoomSDKError_Success) {
                sdk_result = (int)result; failure_reason = "sdk_send_failed"; ok = NO; break;
            }
            if (offset == 4) bridge_emit('S', bytes, 4);
            next += 20;
            // A missed deadline must not trigger a burst of stale PCM frames.
            long long completed = bridge_millis();
            if (next <= completed) next = completed + 20;
            long long delay = next - bridge_millis();
            if (delay > 0) usleep((useconds_t)delay * 1000);
        }
        uint32_t playback_id;
        memcpy(&playback_id, bytes, 4);
        printf("BRIDGE_PLAYBACK id=%u frames=%u max_gap_ms=%.1f min_gap_ms=%.1f early_max_gap_ms=%.1f gaps_under_5ms=%u gaps_over_40ms=%u max_send_ms=%.1f\n",
               ntohl(playback_id), frames, max_gap, min_gap, early_max_gap, short_gaps, long_gaps, max_send);
        bridge_gate_until = bridge_millis() + 350;
        pthread_mutex_lock(&play_mutex);
        bridge_playing = NO;
        if (ok && gen == bridge_generation) bridge_emit('D', bytes, 4);
        else if (!ok && gen == bridge_generation)
            bridge_error_detail(failure_reason, sdk_result, ntohl(playback_id), frames);
        if (bridge_cancel_id) {
            bridge_emit('K', bridge_cancel_id.bytes, 4);
            bridge_cancel_id = nil;
        }
        pthread_mutex_unlock(&play_mutex);
    }
    return NULL;
}
static void *bridge_writer(void *arg) {
    int fd = (int)(intptr_t)arg;
    for (;;) {
        NSData *packet;
        pthread_mutex_lock(&out_mutex);
        while (!bridge_outgoing.count && bridge_client >= 0)
            pthread_cond_wait(&out_cv, &out_mutex);
        if (bridge_client < 0) {
            pthread_mutex_unlock(&out_mutex);
            return NULL;
        }
        packet = bridge_outgoing[0];
        [bridge_outgoing removeObjectAtIndex:0];
        pthread_mutex_unlock(&out_mutex);
        if (!bridge_transfer(fd, (void *)packet.bytes, packet.length, YES)) {
            bridge_fail();
            return NULL;
        }
    }
}
static void *bridge_serve(void *unused) {
    int server = socket(AF_INET, SOCK_STREAM, 0), one = 1;
    setsockopt(server, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_port = htons(bridge_port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);  // Loopback only; no container boundary on macOS.
    if (bind(server, (struct sockaddr *)&addr, sizeof(addr)) || listen(server, 1)) {
        printf("BRIDGE_LISTEN_FAILED\n");
        return NULL;
    }
    printf("BRIDGE_LISTENING\n");
    for (;;) {
        int fd = accept(server, NULL, NULL);
        if (fd < 0) continue;
        // A closed Python peer must fail I/O, not kill the SDK process with SIGPIPE.
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
        struct timeval timeout = {5, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
        char auth[64];
        if (!bridge_transfer(fd, auth, 64, NO) || memcmp(auth, bridge_token, 64)) {
            close(fd);
            continue;
        }
        timeout = (struct timeval){0, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        pthread_mutex_lock(&out_mutex);
        [bridge_outgoing removeAllObjects];
        pthread_mutex_unlock(&out_mutex);
        bridge_client = fd;
        static const char *hello = "cancel-v1,dual-input-v1,camera-v1";
        bridge_emit('H', hello, (unsigned)strlen(hello));
        if (bridge_sending) bridge_emit('M', NULL, 0);
        pthread_t writer;
        pthread_create(&writer, NULL, bridge_writer, (void *)(intptr_t)fd);
        char header[5];
        while (bridge_transfer(fd, header, 5, NO)) {
            uint32_t size;
            memcpy(&size, header + 1, 4);
            size = ntohl(size);
            if (size > 1920004) break;
            NSMutableData *payload = [[NSMutableData alloc] initWithLength:size];
            if (size && !bridge_transfer(fd, payload.mutableBytes, size, NO)) break;
            if (header[0] == 'C' && size == 4) {
                bridge_cancel(payload);
            } else if (header[0] == 'V') {
                // Screen-share control: payload is the UTF-8 workspace URL to
                // present, empty payload stops sharing and closes the window.
                NSString *url = size ? [[NSString alloc] initWithData:payload
                                                             encoding:NSUTF8StringEncoding] : @"";
                dispatch_async(dispatch_get_main_queue(), ^{
                    [app_delegate shareWindowCommand:url];
                });
            } else if (header[0] == 'W') {
                // Camera control: payload is the board URL to send as Sparkie's video;
                // empty payload turns the video off.
                NSString *url = size ? [[NSString alloc] initWithData:payload
                                                             encoding:NSUTF8StringEncoding] : @"";
                dispatch_async(dispatch_get_main_queue(), ^{
                    [app_delegate cameraCommand:url ?: @""];
                });
            } else if (header[0] == 'P' && size > 4 && size % 2 == 0) {
                pthread_mutex_lock(&play_mutex);
                if (bridge_playing || bridge_pending) bridge_error("playback_active");
                else if (!bridge_sending) bridge_error("microphone_unavailable");
                else {
                    bridge_pending = payload;
                    pthread_cond_signal(&play_cv);
                }
                pthread_mutex_unlock(&play_mutex);
            } else break;
        }
        bridge_fail();
        // Under the writer's mutex, so the writer cannot miss the wakeup between check and wait.
        pthread_mutex_lock(&out_mutex);
        bridge_client = -1;
        pthread_cond_broadcast(&out_cv);
        pthread_mutex_unlock(&out_mutex);
        // Without its session the helper must not keep showing a board that no longer updates.
        dispatch_async(dispatch_get_main_queue(), ^{ [app_delegate bridgeClosed]; });
        pthread_join(writer, NULL);
        close(fd);
        pthread_mutex_lock(&play_mutex);
        bridge_pending = nil;
        bridge_cancel_id = nil;
        pthread_mutex_unlock(&play_mutex);
    }
    return NULL;
}
static void bridge_start(NSDictionary *config) {
    strlcpy(bridge_token, [config[@"bridge_token"] UTF8String], sizeof(bridge_token));
    bridge_port = [config[@"bridge_port"] intValue];
    bridge_outgoing = [NSMutableArray new];
    pthread_t thread;
    pthread_create(&thread, NULL, bridge_playback, NULL);
    pthread_detach(thread);
    pthread_create(&thread, NULL, bridge_serve, NULL);
    pthread_detach(thread);
}
static void bridge_set_sender(ZoomSDKAudioRawDataSender *sender) {
    pthread_mutex_lock(&sender_mutex);
    bridge_sender = sender;
    pthread_mutex_unlock(&sender_mutex);
}
static void bridge_set_sending(BOOL value) {
    bridge_sending = value;
    if (value) bridge_emit('M', NULL, 0);
    else {
        bridge_generation++;
        bridge_emit('N', NULL, 0);
    }
}
// Prefer the SDK media clock so delayed/batched callbacks do not compress time.
// The SDK returns zero when a timestamp is unavailable; only then estimate from callback time.
static long long bridge_timestamp(ZoomSDKAudioRawData *data) {
    long long raw = [data getTimeStamp];
    long long estimated = MAX(0LL, bridge_millis() - bridge_audio_origin - [data getBufferLen] / 64);
    if (raw <= 0) return estimated;
    pthread_mutex_lock(&clock_mutex);
    if (bridge_sdk_origin < 0) { bridge_sdk_origin = raw; bridge_sdk_offset = estimated; }
    long long result = MAX(0LL, bridge_sdk_offset + raw - bridge_sdk_origin);
    pthread_mutex_unlock(&clock_mutex);
    return result;
}
// Per-user packet: user ID (u32 BE), meeting-relative frame start (u64 BE), PCM.
static void bridge_user_audio(ZoomSDKAudioRawData *data, unsigned userID) {
    if (bridge_client < 0 || !bridge_self_id || userID == bridge_self_id) return;
    const char *buffer = [data getBuffer];
    unsigned int rate = [data getSampleRate], channels = [data getChannelNum], size = [data getBufferLen];
    if (!buffer || !size || channels != 1 || rate != 32000 || size % 2 || size > 63988) {
        bridge_error("invalid_input_format");
        return;
    }
    NSMutableData *packet = [[NSMutableData alloc] initWithLength:12 + size];
    char *bytes = packet.mutableBytes;
    uint32_t user = htonl(userID);
    uint64_t timestamp = OSSwapHostToBigInt64(bridge_timestamp(data));
    memcpy(bytes, &user, 4);
    memcpy(bytes + 4, &timestamp, 8);
    memcpy(bytes + 12, buffer, size);
    // Other participants remain audible during bot playback. Never send mixed PCM.
    bridge_emit('U', bytes, (unsigned)packet.length);
}

@class SparkieCamera;

@interface SparkieReceiver : NSObject <NSApplicationDelegate, ZoomSDKAuthDelegate,
    ZoomSDKMeetingServiceDelegate, ZoomSDKMeetingRecordDelegate, ZoomSDKAudioRawDataDelegate,
    ZoomSDKVirtualAudioMicDelegate, ZoomSDKShareSourceDelegate, SparkieShareControl>
@property NSDictionary *config;
@property ZoomSDKAudioRawDataHelper *audio;
@property BOOL voice;
@property BOOL recording;
@property unsigned requestedHost;        // the host last asked to allow recording (0: nobody yet)
@property BOOL requestPending;           // that request awaits an answer
@property NSTimeInterval retryAt;        // when that host may be asked again (INFINITY: said no)
@property BOOL waitingForHost;
@property BOOL stopping;
@property BOOL hostMuted;
@property int exitCode;
@property unsigned long long frames;
@property unsigned long long bytes;
@property int peak;
@property NSTimer *participantTimer;
@property NSTimer *parentTimer;
@property NSTimer *unmuteTimer;
@property NSData *lastParticipants;
@property NSWindow *shareWindow;
@property WKWebView *shareView;
@property NSString *shareURL;
@property BOOL sharing;
@property BOOL shareWanted;
@property BOOL inMeeting;
@property NSTimer *shareTimer;
@property BOOL shareAccessRequested;
@property int lastShareStatus;
@property BOOL shareFramed;             // a board frame has reached the raw share since the last request
@property BOOL appSharePending;         // app-share fallback accepted, not yet begun
@property unsigned shareSourceID;       // Zoom's id for Sparkie's running share (0: unknown)
@property ZoomSDKShareSender *shareSender;
@property NSTimer *shareFrameTimer;     // snapshots the board for the share and the camera
@property NSString *boardURL;
@property SparkieCamera *camera;
@property BOOL cameraWanted;
@property BOOL cameraSourceSet;
@property int cameraAttempts;
@property BOOL cameraFramed;            // a board frame has reached Zoom since the last request
@property NSTimer *cameraTimer;
@property int lastCameraStatus;
@property NSMutableData *shareI420;
@property NSMutableData *cameraI420;     // the board at the camera's size, re-sent every tick
@property unsigned cameraI420Width, cameraI420Height;
@property BOOL shareSnapshotPending;
- (void)publishParticipants;
- (void)participantTick;
- (unsigned)recordingApprover;
- (void)ensureUnmuted;
- (void)shareWindowCommand:(NSString *)url;
- (void)emitShareStatus:(int)status;
- (void)tryStartShare;
- (void)stopShare;
- (void)shareEnded;
- (void)loadBoard:(NSString *)url;
- (void)updateFrameTimer;
- (void)tryStartCamera;
- (void)stopCamera;
- (void)emitCameraStatus:(int)status;
- (void)shutdown;
@end

// Virtual camera: Zoom pulls Sparkie's video from here instead of a physical camera.
// A separate object because its onStopSend selector collides with the share source's.
@interface SparkieCamera : NSObject <ZoomSDKVirtualVideoSourceDelegate>
@property ZoomSDKRawDataSender *sender;  // main thread
@property BOOL sending;                  // main thread
@property unsigned width, height;        // main thread; the frame size Zoom accepts
@end
@implementation SparkieCamera
// Zoom keeps only the capability-sized part of a frame (a bigger frame shows as a cropped,
// upscaled corner), so frames are made at a size Zoom offers: the largest one up to 1080p (the
// board is fitted in with bars), a 16:9 one winning only a tie; else the one it suggests.
// (Zoom on macOS offered 320x180 and 640x480: 640x480 carries a 640x360 board, 4x the pixels.)
- (void)choose:(NSArray *)capabilityList suggest:(ZoomSDKVideoCapabilityItem *)suggestCap {
    unsigned w = suggestCap ? [suggestCap getWidth] : 0, h = suggestCap ? [suggestCap getHeight] : 0;
    if ((w | h) & 1) w = h = 0;  // I420 needs even sizes; never round into a mode Zoom did not offer
    unsigned bestW = 0, bestH = 0;
    double bestArea = 0;  // area of the board once fitted (16:9) into the frame
    for (id item in capabilityList) {
        if (![item isKindOfClass:ZoomSDKVideoCapabilityItem.class]) continue;
        unsigned cw = [item getWidth], ch = [item getHeight];
        printf("CAMERA_CAP %ux%u@%u\n", cw, ch, [item getFrame]);
        if (!cw || !ch || (cw | ch) & 1 || cw > 1920 || ch > 1080) continue;
        double area = MIN(cw, ch * 16.0 / 9) * MIN(ch, cw * 9.0 / 16);
        BOOL wide = cw * 9 == ch * 16;
        if (area > bestArea || (area == bestArea && wide)) { bestArea = area; bestW = cw; bestH = ch; }
    }
    if (bestW) { w = bestW; h = bestH; }
    if (!w || !h) { w = 1280; h = 720; }  // Zoom listed nothing usable
    printf("CAMERA_SIZE %ux%u suggest=%ux%u\n", w, h,
           suggestCap ? [suggestCap getWidth] : 0, suggestCap ? [suggestCap getHeight] : 0);
    dispatch_async(dispatch_get_main_queue(), ^{ self.width = w; self.height = h; });
}
- (void)onInitialize:(ZoomSDKRawDataSender *)sender supportedCapabilityList:(NSArray *)capabilityList
      suggestCapability:(ZoomSDKVideoCapabilityItem *)suggestCap {
    printf("CAMERA_INIT suggest=%ux%u@%u\n", suggestCap ? [suggestCap getWidth] : 0,
           suggestCap ? [suggestCap getHeight] : 0, suggestCap ? [suggestCap getFrame] : 0);
    [self choose:capabilityList suggest:suggestCap];
    dispatch_async(dispatch_get_main_queue(), ^{ self.sender = sender; });
}
- (void)onPropertyChange:(NSArray *)supportedCapabilityList suggestCapability:(ZoomSDKVideoCapabilityItem *)suggestCap {
    printf("CAMERA_PROPERTY_CHANGE\n");
    [self choose:supportedCapabilityList suggest:suggestCap];
}
- (void)onStartSend {
    printf("CAMERA_SEND_START\n");
    dispatch_async(dispatch_get_main_queue(), ^{ self.sending = YES; [app_delegate cameraSending:YES]; });
}
- (void)onStopSend {
    printf("CAMERA_SEND_STOP\n");
    dispatch_async(dispatch_get_main_queue(), ^{ self.sending = NO; [app_delegate cameraSending:NO]; });
}
- (void)onUninitialize {
    printf("CAMERA_UNINIT\n");
    dispatch_async(dispatch_get_main_queue(), ^{
        self.sending = NO; self.sender = nil; [app_delegate cameraSending:NO];
    });
}
@end

@implementation SparkieReceiver
- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    app_delegate = self;
    BOOL checkOnly = [NSProcessInfo.processInfo.arguments containsObject:@"--check"];
    if (!checkOnly) {
        NSString *configPath = NSProcessInfo.processInfo.environment[@"SPARKIE_ZOOM_CONFIG"];
        NSData *data = configPath ? [NSData dataWithContentsOfFile:configPath] : nil;
        self.config = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
        if (![self.config isKindOfClass:NSDictionary.class]) {
            printf("CONFIG_MISSING_OR_INVALID\n"); exit(1);
        }
        for (NSString *key in @[@"token", @"meeting_number", @"display_name"]) {
            if (![self.config[key] isKindOfClass:NSString.class] || ![self.config[key] length]) {
                printf("CONFIG_INVALID\n"); exit(1);
            }
        }
        // Meetings without a passcode have an empty one.
        if (![self.config[@"meeting_password"] isKindOfClass:NSString.class]) {
            printf("CONFIG_INVALID\n"); exit(1);
        }
        id parentValue = self.config[@"exit_with_parent"];
        pid_t parent = [parentValue respondsToSelector:@selector(intValue)] ? [parentValue intValue] : 0;
        if (parent > 1) {
            // Started by this voice session (its pid, given in the config, so a session that died
            // before this check is still noticed): if it is gone, nobody is left to end the meeting,
            // so leave it rather than sit in it as a silent participant.
            self.parentTimer = [NSTimer scheduledTimerWithTimeInterval:1 repeats:YES block:^(NSTimer *timer) {
                if (getppid() == parent || self.stopping) return;
                [timer invalidate];
                printf("PARENT_EXITED leaving=1\n");
                [self shutdown];
            }];
        }
        self.voice = [self.config[@"voice"] boolValue];
        bridge_participant_audio = self.config[@"participant_audio"] ? [self.config[@"participant_audio"] boolValue] : YES;
        bridge_mixed_audio = [self.config[@"mixed_audio"] boolValue] || !bridge_participant_audio;
        if (self.voice) {
            id port = self.config[@"bridge_port"];
            NSString *token = self.config[@"bridge_token"];
            if (![port respondsToSelector:@selector(intValue)] || [port intValue] <= 0 || [port intValue] > 65535 ||
                ![token isKindOfClass:NSString.class] || token.length != 64) {
                printf("CONFIG_INVALID\n"); exit(1);
            }
            bridge_start(self.config);
        }
    }
    ZoomSDKInitParams *params = [ZoomSDKInitParams new];
    params.zoomDomain = @"https://zoom.us";
    params.needCustomizedUI = NO;
    params.enableLog = NO;
    printf("SDK_INIT_BEGIN (check macOS Keychain prompts if this stalls)\n");
    ZoomSDKError result = [[ZoomSDK sharedSDK] initSDKWithParams:params];
    printf("SDK_INIT result=%d\n", result);
    if (result != ZoomSDKError_Success) { self.exitCode = 1; [self shutdown]; return; }
    if (checkOnly) {
        printf("SDK_LOAD_CHECK_OK (no authentication or meeting join attempted)\n");
        [self shutdown]; return;
    }
    ZoomSDKAuthService *auth = [[ZoomSDK sharedSDK] getAuthService];
    auth.delegate = self;
    ZoomSDKAuthContext *context = [ZoomSDKAuthContext new];
    context.jwtToken = self.config[@"token"];
    result = [auth sdkAuth:context];
    printf("SDK_AUTH_REQUEST result=%d\n", result);
    if (result != ZoomSDKError_Success) { self.exitCode = 1; [self shutdown]; }
    // A synchronous success only means accepted. Detect missing auth callbacks.
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 60 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{
        if (!self.stopping && self.config[@"token"]) {
            printf("SDK_AUTH_TIMEOUT\n"); self.exitCode = 1; [self shutdown];
        }
    });
}
- (void)onZoomSDKAuthReturn:(ZoomSDKAuthError)result {
    printf("SDK_AUTH_RESULT result=%d\n", result);
    if (result != ZoomSDKAuthError_Success) { self.exitCode = 1; [self shutdown]; return; }
    NSMutableDictionary *config = [self.config mutableCopy];
    [config removeObjectForKey:@"token"];
    self.config = config;
    ZoomSDKAudioSetting *settings = [[[ZoomSDK sharedSDK] getSettingService] getAudioSetting];
    // Join muted so installing the external source precedes the unmute transition.
    // Joining already unmuted can initialize the source without onMicStartSend.
    ZoomSDKError mute = [settings enableMuteMicJoinVoip:YES];
    printf("MUTE_ON_JOIN result=%d\n", mute);
    if (!settings || mute != ZoomSDKError_Success) { self.exitCode = 1; [self shutdown]; return; }
    // Both receiver modes configure meeting playback before connecting audio.
    ZoomSDKError autoAudio = [settings enableAutoJoinVoip:NO];
    printf("AUTO_JOIN_VOIP result=%d enabled=0\n", autoAudio);
    if (autoAudio != ZoomSDKError_Success) { self.exitCode = 1; [self shutdown]; return; }
    ZoomSDKMeetingService *meeting = [[ZoomSDK sharedSDK] getMeetingService];
    meeting.delegate = self;
    meeting.getRecordController.delegate = self;
    // The default UI otherwise stops at a "Join" preview window that nobody
    // is there to click when the meeting has no waiting room.
    // A nil controller would make the setter return 0, so treat it as a failure.
    ZoomSDKMeetingUIController *ui = [meeting getMeetingUIController];
    ZoomSDKError preview = ui ? [ui isShowVideoPreviewWhenJoinMeeting:NO] : ZoomSDKError_Failed;
    printf("JOIN_PREVIEW_OFF result=%d\n", preview);
    if (preview != ZoomSDKError_Success) { self.exitCode = 1; [self shutdown]; return; }
    // A wrong or missing passcode must end the join, not wait at a password dialog.
    ZoomSDKMeetingConfiguration *options = [meeting getMeetingConfiguration];
    printf("PASSCODE_PROMPTS_OFF result=%d\n", options ? ZoomSDKError_Success : ZoomSDKError_Failed);
    if (!options) { self.exitCode = 1; [self shutdown]; return; }
    options.disableInputPasswordWindow = YES;
    options.disablePopupWrongPasswordWindow = YES;
    // With the dialogs off, the SDK reports a needed passcode only to this delegate.
    // Only onJoinMeetingResponse: is implemented, so conformance is not declared.
    [meeting getMeetingActionController].delegate = (id<ZoomSDKMeetingActionControllerDelegate>)self;
    ZoomSDKJoinMeetingElements *join = [ZoomSDKJoinMeetingElements new];
    join.userType = ZoomSDKUserType_WithoutLogin;
    join.meetingNumber = [self.config[@"meeting_number"] longLongValue];
    NSString *passcode = self.config[@"meeting_password"];
    join.password = [passcode isKindOfClass:NSString.class] && passcode.length ? passcode : nil;
    // Meetings hosted outside the SDK app's own account need a participant's on-behalf token.
    NSString *onBehalf = self.config[@"on_behalf_token"];
    if ([onBehalf isKindOfClass:NSString.class] && onBehalf.length) join.onBehalfToken = onBehalf;
    join.displayName = self.config[@"display_name"];
    join.isNoVideo = YES;
    join.isNoAudio = YES;
    ZoomSDKError joined = [meeting joinMeeting:join];
    printf("JOIN_REQUEST result=%d\n", joined);
    self.config = @{};
    if (joined != ZoomSDKError_Success) { self.exitCode = 1; [self shutdown]; }
}
- (void)onJoinMeetingResponse:(ZoomSDKJoinMeetingHelper *)helper {
    // The SDK wants a passcode, screen name or preview confirmation that nobody can give.
    int type = helper ? (int)[helper getReqInfoType] : 0;
    printf("JOIN_INFO_REQUIRED type=%d\n", type);
    if (self.stopping || type == JoinMeetingReqInfoType_None) return;
    [helper cancel];
    self.exitCode = 1; [self shutdown];
}
- (void)onZoomAuthIdentityExpired {
    printf("SDK_AUTH_EXPIRED restart_required=1\n"); self.exitCode = 1; [self shutdown];
}
- (void)onMeetingStatusChange:(ZoomSDKMeetingStatus)state meetingError:(ZoomSDKMeetingError)error EndReason:(EndMeetingReason)reason {
    printf("MEETING_STATUS state=%d error=%d reason=%d\n", state, error, reason);
    if (self.stopping) return;
    if (state == ZoomSDKMeetingStatus_InMeeting) {
        self.inMeeting = YES;
        printf("In Meeting Now...\n");
        ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
        // The SDK's speaker can feed a second copy of the meeting into a nearby
        // microphone. Disable only SDK playout, before starting the audio call.
        ZoomSDKError playback = actions ? [actions enablePlayMeetingAudio:NO] : ZoomSDKError_Failed;
        if (playback == ZoomSDKError_Success && [actions isPlayMeetingAudioEnabled]) playback = ZoomSDKError_Failed;
        printf("MEETING_PLAYBACK_OFF result=%d\n", playback);
        if (playback != ZoomSDKError_Success) {
            self.exitCode = 1; [self shutdown]; return;
        }
        if (self.voice) {
            // Install the virtual microphone before unmuting; the physical mic is never opened.
            ZoomSDKRawDataAudioSourceController *source = nil;
            ZoomSDKError helper = [[[ZoomSDK sharedSDK] getRawDataController] getRawDataAudioSourceHelper:&source];
            if (helper == ZoomSDKError_Success && source) {
                ZoomSDKError installed = [source setExternalAudioSource:self];
                printf("AUDIO_SOURCE_SET result=%d\n", installed);
                if (installed != ZoomSDKError_Success) {
                    self.exitCode = 1; [self shutdown]; return;
                }
            } else {
                printf("AUDIO_SOURCE_HELPER result=%d\n", helper);
                self.exitCode = 1; [self shutdown]; return;
            }
        }
        printf("JOIN_VOIP_BEGIN\n");
        printf("JOIN_VOIP result=%d\n", [actions actionMeetingWithCmd:ActionMeetingCmd_JoinVoip userID:0 onScreen:0]);
        if (self.voice) {
            printf("UNMUTE_REQUEST result=%d\n", [actions actionMeetingWithCmd:ActionMeetingCmd_UnMuteAudio userID:0 onScreen:0]);
            // The SDK accepts unmute before VoIP audio is fully connected and may
            // silently drop it; retry until onMicStartSend reports real unmute.
            self.unmuteTimer = [NSTimer scheduledTimerWithTimeInterval:2 target:self
                selector:@selector(ensureUnmuted) userInfo:nil repeats:YES];
        }
        bridge_self_id = [[actions getMyself] getUserID];
        if (!self.participantTimer) {
            // Also retries the recording request: the host may join after Sparkie, or change.
            self.participantTimer = [NSTimer scheduledTimerWithTimeInterval:1 target:self
                selector:@selector(participantTick) userInfo:nil repeats:YES];
        }
        // Hears when Sparkie's own share ends from outside (the host stops it, someone takes over).
        [[[ZoomSDK sharedSDK] getMeetingService] getASController].delegate = (id<ZoomSDKASControllerDelegate>)self;
        [self publishParticipants];
        [self tryAudio];
        [self tryStartShare];
        [self tryStartCamera];
    } else if (state == ZoomSDKMeetingStatus_Failed) {
        self.exitCode = 1; [self shutdown];
    } else if (state == ZoomSDKMeetingStatus_Ended) {
        self.inMeeting = NO;
        [self shutdown];
    }
}
- (void)publishParticipants {
    if (!self.voice || bridge_client < 0) return;
    ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
    bridge_self_id = [[actions getMyself] getUserID];
    NSMutableArray *users = [NSMutableArray new];
    for (NSNumber *ident in [actions getParticipantsList]) {
        ZoomSDKUserInfo *user = [actions getUserByUserID:ident.unsignedIntValue];
        if (!user) continue;
        NSString *name = [user getUserName] ?: @"";
        if (name.length > 256) name = [name substringToIndex:256];
        [users addObject:@{@"user_id": ident, @"name": name, @"is_self": @([user isMySelf])}];
    }
    NSData *data = [NSJSONSerialization dataWithJSONObject:users options:NSJSONWritingSortedKeys error:nil];
    if (data.length > 64000) { bridge_error("Participant metadata exceeds bridge limit"); return; }
    if (data && ![data isEqualToData:self.lastParticipants]) {
        bridge_emit('J', data.bytes, (unsigned)data.length);
        self.lastParticipants = data;
    }
}
- (void)participantTick {
    [self publishParticipants];
    [self tryAudio];
}
// Someone who can allow Sparkie to record: the host, else a co-host. 0 while there is nobody.
- (unsigned)recordingApprover {
    ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
    unsigned cohost = 0;
    for (NSNumber *ident in [actions getParticipantsList]) {
        ZoomSDKUserInfo *user = [actions getUserByUserID:ident.unsignedIntValue];
        if (!user || [user isMySelf]) continue;
        if ([user isHost]) return ident.unsignedIntValue;
        if (!cohost && [user getUserRole] == UserRole_CoHost) cohost = ident.unsignedIntValue;
    }
    return cohost;
}
- (void)tryAudio {
    if (self.recording || self.stopping || !self.inMeeting) return;
    ZoomSDKMeetingRecordController *record = [[[ZoomSDK sharedSDK] getMeetingService] getRecordController];
    if ([record canStartRawRecording] != ZoomSDKError_Success) {
        // Ask whoever can allow it, once they are here. A request made with nobody to answer it
        // goes nowhere, so the host who joins later is asked then; a new host is asked again, and so
        // is the same one after a request timed out or failed. A host who said no is not nagged.
        NSTimeInterval now = NSDate.timeIntervalSinceReferenceDate;
        unsigned approver = [self recordingApprover];
        if (!approver) {
            if (!self.waitingForHost) { self.waitingForHost = YES; printf("RECORDING_WAITING_FOR_HOST\n"); }
            return;
        }
        self.waitingForHost = NO;
        // A new approver is asked at once; the same one only when its retry time has come.
        if (approver == self.requestedHost && now < self.retryAt) return;
        ZoomSDKError asked = [record requestLocalRecordingPrivilege];
        printf("REQUEST_RECORDING_PRIVILEGE result=%d approver=%u\n", asked, approver);
        self.requestedHost = approver;
        self.requestPending = asked == ZoomSDKError_Success;
        // Sent: wait for the answer, at most 90 s. Refused by the SDK: try again in 10 s, not every tick.
        self.retryAt = now + (self.requestPending ? 90 : 10);
        return;
    }
    ZoomSDKError result = [record startRawRecording];
    printf("START_RAW_RECORDING result=%d\n", result);
    if (result != ZoomSDKError_Success) return;
    self.recording = YES;
    ZoomSDKAudioRawDataHelper *helper = nil;
    result = [[[ZoomSDK sharedSDK] getRawDataController] getAudioRawDataHelper:&helper];
    if (result == ZoomSDKError_Success && helper) {
        self.audio = helper;
        helper.delegate = self;
        bridge_audio_origin = bridge_millis();
        result = [helper subscribe];
        printf("AUDIO_SUBSCRIBE result=%d\n", result);
    } else {
        printf("AUDIO_HELPER result=%d\n", result);
    }
    if (result != ZoomSDKError_Success || !helper) {
        self.exitCode = 1; [self shutdown];
    }
}
- (void)onRecordPrivilegeChange:(BOOL)canRecord {
    dispatch_async(dispatch_get_main_queue(), ^{
        printf("RECORDING_PRIVILEGE allowed=%d\n", canRecord);
        if (canRecord) [self tryAudio];
        else if (self.recording) {
            [self.audio unSubscribe]; self.audio.delegate = nil; self.audio = nil;
            [[[[ZoomSDK sharedSDK] getMeetingService] getRecordController] stopRawRecording];
            self.recording = NO;
        }
    });
}
- (void)onLocalRecordingPrivilegeRequestStatus:(ZoomSDKRequestLocalRecordingStatus)status {
    dispatch_async(dispatch_get_main_queue(), ^{
        printf("RECORDING_REQUEST_STATUS status=%d\n", status);
        self.requestPending = NO;
        // Unanswered: the same host may be asked again. Denied: only a new host is.
        if (status == ZoomSDKRequestLocalRecordingStatus_Timeout) self.retryAt = 0;
        if (status == ZoomSDKRequestLocalRecordingStatus_Denied) self.retryAt = INFINITY;
        if (status == ZoomSDKRequestLocalRecordingStatus_Granted) [self tryAudio];
    });
}
// Required protocol callbacks for features this probe does not enable.
- (void)onRecord2MP4Done:(BOOL)success Path:(NSString *)recordPath {}
- (void)onRecord2MP4Progressing:(int)percentage {}
- (void)onCloudRecordingStatus:(ZoomSDKRecordingStatus)status {}
- (void)onCustomizedRecordingSourceReceived:(CustomizedRecordingLayoutHelper *)helper {}
- (void)onLocalRecordStatus:(ZoomSDKRecordingStatus)status userID:(unsigned int)userID {}
- (void)onLocalRecordingPrivilegeRequested:(ZoomSDKRequestLocalRecordingPrivilegeHandler *)handler {}
- (void)onCloudRecordingStorageFull:(time_t)gracePeriodDate {}
- (void)onRequestCloudRecordingResponse:(ZoomSDKRequestStartCloudRecordingStatus)status {}
- (void)onStartCloudRecordingRequested:(ZoomSDKRequestStartCloudRecordingHandler *)handler {}
- (void)onEnableAndStartSmartRecordingRequested:(ZoomSDKRequestEnableAndStartSmartRecordingHandler *)handler {}
- (void)onSmartRecordingEnableActionCallback:(ZoomSDKSmartRecordingEnableActionHandler *)handler {}
// Re-arm the virtual microphone when the SDK resets our audio to self-muted
// (e.g. mute-on-join applied when VoIP finishes connecting). Host-forced mutes
// (MutedByHost / MutedAllByHost) are respected, not fought.
- (void)ensureUnmuted {
    if (!self.voice || self.stopping || bridge_sending) {
        [self.unmuteTimer invalidate]; self.unmuteTimer = nil;
        return;
    }
    if (self.hostMuted) return;
    ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
    printf("UNMUTE_RETRY\n");
    [actions actionMeetingWithCmd:ActionMeetingCmd_UnMuteAudio userID:0 onScreen:0];
}
- (void)onUserAudioStatusChange:(NSArray *)statuses {
    if (!self.voice || self.stopping) return;
    ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
    unsigned int mine = [[actions getMyself] getUserID];
    for (ZoomSDKUserAudioStatus *entry in statuses) {
        if (![entry isKindOfClass:ZoomSDKUserAudioStatus.class] || [entry getUserID] != mine) continue;
        ZoomSDKAudioStatus status = [entry getStatus];
        printf("AUDIO_STATUS status=%d\n", status);
        self.hostMuted = (status == ZoomSDKAudioStatus_MutedByHost ||
                          status == ZoomSDKAudioStatus_MutedAllByHost);
        if (status == ZoomSDKAudioStatus_Muted) {
            printf("AUDIO_STATUS self_muted rearm=1\n");
            [actions actionMeetingWithCmd:ActionMeetingCmd_UnMuteAudio userID:0 onScreen:0];
        }
    }
}
// Workspace presentation window shared into the meeting via app-window share.
// The bridge 'V' command carries the present URL; an empty payload stops.
- (void)shareWindowCommand:(NSString *)url {
    if (!self.voice || self.stopping) return;
    if (!url.length) { self.shareWanted = NO; [self stopShare]; return; }
    self.shareWanted = YES;
    self.shareURL = url;
    [self loadBoard:url];
    if (self.sharing) return;  // already up: only the page changes
    self.shareFramed = NO;
    self.lastShareStatus = -1;  // each request reports its own outcome, even a repeat of the last one
    // A brand-new window needs a WindowServer pass before the SDK lists it as
    // shareable; retry like the unmute loop until the share is up.
    if (!self.shareTimer) {
        self.shareTimer = [NSTimer scheduledTimerWithTimeInterval:2 target:self
            selector:@selector(tryStartShare) userInfo:nil repeats:YES];
    }
    [self tryStartShare];
}
// One window holds the page that the share and the camera both send. It stays on screen:
// WebKit throttles hidden pages, which would freeze the board.
- (void)loadBoard:(NSString *)url {
    if (!self.shareWindow) {
        NSRect frame = NSMakeRect(80, 80, 1280, 720);
        self.shareWindow = [[NSWindow alloc] initWithContentRect:frame
            styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                      NSWindowStyleMaskResizable | NSWindowStyleMaskMiniaturizable
            backing:NSBackingStoreBuffered defer:NO];
        self.shareWindow.title = @"Sparkie Board";
        self.shareWindow.releasedWhenClosed = NO;
        self.shareView = [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, 1280, 720)];
        self.shareWindow.contentView = self.shareView;
    }
    NSURL *target = [NSURL URLWithString:url];
    if (target && ![url isEqualToString:self.boardURL ?: @""]) {
        self.boardURL = url;
        self.shareI420 = nil;  // never send the previous page's pixels as the new board
        self.cameraI420 = nil;
        [self.shareView loadRequest:[NSURLRequest requestWithURL:target]];
        printf("BOARD_LOAD url=%s\n", url.UTF8String);
    }
    [self.shareWindow orderFrontRegardless];
}
- (void)updateFrameTimer {
    BOOL needed = (self.shareSender || (self.cameraWanted && self.camera.sending)) && !self.stopping;
    if (needed && !self.shareFrameTimer) {
        self.shareFrameTimer = [NSTimer scheduledTimerWithTimeInterval:0.2
            target:self selector:@selector(captureShareFrame) userInfo:nil repeats:YES];
    } else if (!needed) {
        [self.shareFrameTimer invalidate]; self.shareFrameTimer = nil;
    }
}
- (void)cameraCommand:(NSString *)url {
    if (!self.voice || self.stopping) return;
    if (!url.length) { [self stopCamera]; return; }
    self.cameraWanted = YES;
    self.cameraAttempts = 0;
    self.cameraFramed = NO;
    self.lastCameraStatus = -1;  // each request reports its own outcome, even a repeat of the last one
    [self loadBoard:url];
    [self tryStartCamera];
    // Unmuting video can be dropped while the meeting is still settling; retry until frames flow.
    if (!self.cameraTimer) {
        self.cameraTimer = [NSTimer scheduledTimerWithTimeInterval:3 target:self
            selector:@selector(tryStartCamera) userInfo:nil repeats:YES];
    }
}
- (void)tryStartCamera {
    if (!self.cameraWanted || !self.inMeeting || self.stopping) return;
    if (self.cameraFramed) { [self.cameraTimer invalidate]; self.cameraTimer = nil; return; }
    if (!self.cameraSourceSet) {
        ZoomSDKRawDataVideoSourceController *source = nil;
        ZoomSDKError helper = [[[ZoomSDK sharedSDK] getRawDataController] getRawDataVideoSourceHelper:&source];
        if (!self.camera) self.camera = [SparkieCamera new];
        ZoomSDKError installed = (helper == ZoomSDKError_Success && source)
            ? [source setExternalVideoSource:self.camera videoDataFormat:ZoomSDKFrameDataFormat_I420_Limited]
            : helper;
        printf("CAMERA_SOURCE_SET helper=%d result=%d\n", helper, installed);
        if (helper != ZoomSDKError_Success || !source || installed != ZoomSDKError_Success) {
            // Never fall through to unmuting: without our source Zoom would open the real camera.
            self.cameraWanted = NO;
            [self.cameraTimer invalidate]; self.cameraTimer = nil;
            [self emitCameraStatus:2];
            return;
        }
        self.cameraSourceSet = YES;
    }
    ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
    if (self.cameraAttempts >= 6) {
        // No board frame reached Zoom (video never started, or started without a usable sender
        // or snapshot): turn video off so the room never sees a blank tile, and let Python fall back.
        printf("CAMERA_GIVE_UP sending=%d\n", self.camera.sending);
        self.cameraWanted = NO;
        [self.cameraTimer invalidate]; self.cameraTimer = nil;
        printf("CAMERA_MUTE result=%d\n", [actions actionMeetingWithCmd:ActionMeetingCmd_MuteVideo userID:0 onScreen:0]);
        [self updateFrameTimer];
        [self emitCameraStatus:3];
        return;
    }
    self.cameraAttempts++;
    if (self.camera.sending) return;  // video is on; waiting for the first frame to go out
    printf("CAMERA_UNMUTE attempt=%d result=%d\n", self.cameraAttempts,
           [actions actionMeetingWithCmd:ActionMeetingCmd_UnMuteVideo userID:0 onScreen:0]);
}
- (void)cameraSending:(BOOL)on {
    if (on && !self.cameraWanted) {
        // Video came on without a board to send (host asked to start video): turn it back off.
        ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
        [actions actionMeetingWithCmd:ActionMeetingCmd_MuteVideo userID:0 onScreen:0];
    }
    if (!on) {
        self.cameraFramed = NO;
        if (self.lastCameraStatus == 1) [self emitCameraStatus:0];
    }
    // "on" is reported by sendCameraFrame, once a frame has actually gone out.
    [self updateFrameTimer];
}
- (void)bridgeClosed {
    if (bridge_client >= 0 || self.stopping) return;  // a new session already connected
    printf("BRIDGE_CLOSED board_off=1\n");
    if (self.cameraWanted || self.camera.sending) [self stopCamera];
    if (self.shareWanted) [self stopShare];
}
- (void)stopCamera {
    BOOL wasOn = self.cameraWanted || self.camera.sending;
    self.cameraWanted = NO;
    self.cameraFramed = NO;
    [self.cameraTimer invalidate]; self.cameraTimer = nil;
    if (wasOn && self.inMeeting) {
        // The external source stays installed so a later unmute can never reach the real camera.
        ZoomSDKMeetingActionController *actions = [[[ZoomSDK sharedSDK] getMeetingService] getMeetingActionController];
        printf("CAMERA_MUTE result=%d\n", [actions actionMeetingWithCmd:ActionMeetingCmd_MuteVideo userID:0 onScreen:0]);
    }
    if (!self.shareWanted) [self.shareWindow orderOut:nil];
    [self updateFrameTimer];
    [self emitCameraStatus:0];
}
- (void)emitCameraStatus:(int)status {
    if (status == self.lastCameraStatus) return;
    self.lastCameraStatus = status;
    char code = (char)status;
    bridge_emit('W', &code, 1);
}
- (void)emitShareStatus:(int)status {
    if (status == self.lastShareStatus) return;
    self.lastShareStatus = status;
    char code = (char)status;
    bridge_emit('V', &code, 1);
}
- (void)tryStartShare {
    if (!self.shareWanted || self.sharing || !self.inMeeting || self.stopping ||
        !self.shareWindow) return;
    ZoomSDKASController *share = [[[ZoomSDK sharedSDK] getMeetingService] getASController];
    if (!share) { printf("SHARE_CONTROLLER_MISSING\n"); return; }
    ZoomSDKCannotShareReasonType reason = ZoomSDKCannotShareReasonType_None;
    if (![share canStartShare:&reason]) {
        printf("SHARE_BLOCKED reason=%d\n", reason);
        [self emitShareStatus:2];
        return;
    }
    // External share source needs no screen-recording grant and no CptHost:
    // we snapshot our own workspace webview and push I420 frames ourselves.
    ZoomSDKRawDataShareSourceController *rawShare = nil;
    if ([[[ZoomSDK sharedSDK] getRawDataController] getRawDataShareSourceHelper:&rawShare]
            == ZoomSDKError_Success && rawShare) {
        ZoomSDKError raw = [rawShare setExternalShareSource:self shareAudioSource:nil];
        printf("RAW_SHARE result=%d\n", raw);
        if (raw == ZoomSDKError_Success) {
            // Accepted, not yet on screen: "sharing" goes out with the first frame Zoom takes.
            self.sharing = YES;
            [self.shareTimer invalidate]; self.shareTimer = nil;
            return;
        }
    }
    // The SDK builds its shareable-window list from screen capture; without
    // the Screen Recording grant every window ID stays invalid. Ask once;
    // the retry loop picks up the grant if it applies without a restart.
    if (!CGPreflightScreenCaptureAccess()) {
        if (!self.shareAccessRequested) {
            self.shareAccessRequested = YES;
            printf("SHARE_NO_SCREEN_ACCESS\n");
            CGRequestScreenCaptureAccess();
        }
        [self emitShareStatus:5];
        return;
    }
    CGWindowID windowID = (CGWindowID)self.shareWindow.windowNumber;
    NSArray *windows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, windowID));
    BOOL windowVisible = NO;
    for (NSDictionary *window in windows) {
        if ([window[(id)kCGWindowNumber] unsignedIntValue] == windowID &&
            [window[(id)kCGWindowIsOnscreen] boolValue]) windowVisible = YES;
    }
    if (!windowVisible) {
        printf("SHARE_WINDOW_OFFSCREEN id=%u\n", windowID);
        [self emitShareStatus:3];
        return;
    }
    if (![share isShareAppValid:windowID]) {
        printf("SHARE_WINDOW_INVALID id=%u\n", windowID);
        [self emitShareStatus:3];
        return;
    }
    ZoomSDKError result = [share startAppShare:windowID];
    printf("APP_SHARE result=%d\n", result);
    if (result == ZoomSDKError_Success) {
        // Accepted; "sharing" goes out when Zoom reports the share begun (onSharingStatusChanged).
        self.sharing = YES;
        self.appSharePending = YES;
        [self.shareTimer invalidate]; self.shareTimer = nil;
    } else {
        [self emitShareStatus:4];
    }
}
- (void)stopShare {
    self.shareWanted = NO;
    self.shareFramed = NO;
    self.appSharePending = NO;
    self.shareSourceID = 0;
    [self.shareTimer invalidate]; self.shareTimer = nil;
    self.shareSender = nil;
    [self updateFrameTimer];
    if (self.sharing) {
        ZoomSDKASController *share = [[[ZoomSDK sharedSDK] getMeetingService] getASController];
        if (share) [share stopShare];
        self.sharing = NO;
    }
    if (!self.cameraWanted) [self.shareWindow orderOut:nil];
    [self emitShareStatus:0];
}
// ZoomSDKASControllerDelegate (only this callback): a share of Sparkie's that ends is over, whichever
// way it was started; without this an app share stopped by the host would still count as running.
- (void)onSharingStatusChanged:(ZoomSDKSharingSourceInfo *)shareInfo {
    ZoomSDKShareStatus status = shareInfo.status;
    unsigned user = shareInfo.userID, source = shareInfo.shareSourceID;
    dispatch_async(dispatch_get_main_queue(), ^{
        printf("SHARE_STATUS status=%d user=%u source=%u\n", (int)status, user, source);
        if (self.stopping || !self.sharing) return;
        if (status == ZoomSDKShareStatus_SelfBegin) {
            self.shareSourceID = source;
            if (self.appSharePending) { self.appSharePending = NO; [self emitShareStatus:1]; }
            return;
        }
        // Only the end of the share running now: a late end of one Sparkie already stopped is old news.
        if (status != ZoomSDKShareStatus_SelfEnd || !self.shareSourceID || source != self.shareSourceID) return;
        [self shareEnded];
    });
}
- (void)onFailedToStartShare {
    dispatch_async(dispatch_get_main_queue(), ^{
        printf("SHARE_START_FAILED\n");
        if (!self.appSharePending) return;
        self.appSharePending = NO;
        self.sharing = NO;
        self.shareWanted = NO;
        [self emitShareStatus:4];
    });
}
// The share ended from outside (the host stopped it, someone took over): it stays off until asked again.
- (void)shareEnded {
    self.shareWanted = NO;
    [self.shareTimer invalidate]; self.shareTimer = nil;
    self.shareSender = nil;
    self.sharing = NO;
    self.shareFramed = NO;
    self.appSharePending = NO;
    self.shareSourceID = 0;
    [self updateFrameTimer];
    if (!self.cameraWanted) [self.shareWindow orderOut:nil];
    [self emitShareStatus:0];
}
// ZoomSDKShareSourceDelegate: the SDK asks for frames while the raw share runs.
- (void)onStartSend:(ZoomSDKShareSender *)sender {
    printf("RAW_SHARE_SEND_START\n");
    dispatch_async(dispatch_get_main_queue(), ^{
        if (!self.shareWanted || self.stopping || !sender) return;
        self.shareSender = sender;
        [self updateFrameTimer];
    });
}
- (void)onStopSend {
    printf("RAW_SHARE_SEND_STOP\n");
    dispatch_async(dispatch_get_main_queue(), ^{
        // Without a sender this is the late stop of a share Sparkie already ended (stopShare clears it),
        // not of one started since.
        if (!self.shareSender || self.stopping) return;
        [self shareEnded];
    });
}
- (void)sendCameraFrame {
    unsigned W = self.camera.width, H = self.camera.height;
    if (!self.cameraWanted || !self.camera.sending || !self.camera.sender || !W || !H ||
        self.cameraI420Width != W || self.cameraI420Height != H || self.cameraI420.length != W * H * 3 / 2) return;
    [self.camera.sender sendRawData:(char *)self.cameraI420.mutableBytes width:W height:H
                         dataLength:W * H * 3 / 2 rotation:ZoomSDKLOCAL_DEVICE_ROTATION_ACTION_0];
    static int cameraLog;
    if (cameraLog++ < 3) printf("CAMERA_FRAME sent %ux%u\n", W, H);
    if (!self.cameraFramed) {
        self.cameraFramed = YES;
        [self.cameraTimer invalidate]; self.cameraTimer = nil;
        [self emitCameraStatus:1];
    }
}
// Draws the snapshot into a W x H limited-range I420 frame. fit keeps the page's shape (black
// bars where the frame's shape differs); otherwise it fills the frame.
- (NSMutableData *)i420From:(NSImage *)image width:(unsigned)W height:(unsigned)H fit:(BOOL)fit
                       into:(NSMutableData *)buffer {
    // bitmapFormat must stay 0 (premultiplied): CoreGraphics bitmap contexts
    // cannot draw into AlphaNonpremultiplied, the draw silently yields black.
    NSBitmapImageRep *rep = [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL
        pixelsWide:W pixelsHigh:H bitsPerSample:8 samplesPerPixel:4 hasAlpha:YES
        isPlanar:NO colorSpaceName:NSDeviceRGBColorSpace
        bitmapFormat:0 bytesPerRow:W * 4 bitsPerPixel:32];
    if (!rep) return nil;
    NSGraphicsContext *ctx = [NSGraphicsContext graphicsContextWithBitmapImageRep:rep];
    if (!ctx) return nil;
    memset(rep.bitmapData, 0, (size_t)rep.bytesPerRow * H);
    NSRect target = NSMakeRect(0, 0, W, H);
    if (fit && image.size.width > 0 && image.size.height > 0) {
        CGFloat k = MIN(W / image.size.width, H / image.size.height);
        CGFloat w = image.size.width * k, h = image.size.height * k;
        target = NSMakeRect((W - w) / 2, (H - h) / 2, w, h);
    }
    [NSGraphicsContext saveGraphicsState];
    [NSGraphicsContext setCurrentContext:ctx];
    ctx.imageInterpolation = NSImageInterpolationHigh;
    [image drawInRect:target];
    [NSGraphicsContext restoreGraphicsState];
    if (buffer.length != W * H * 3 / 2) buffer = [NSMutableData dataWithLength:W * H * 3 / 2];
    if (!buffer) return nil;
    unsigned char *src = rep.bitmapData, *yp = buffer.mutableBytes;
    unsigned char *up = yp + W * H, *vp = up + W * H / 4;
    for (unsigned y = 0; y < H; y++) {
        unsigned char *row = src + y * rep.bytesPerRow;
        for (unsigned x = 0; x < W; x++) {
            int r = row[x * 4], g = row[x * 4 + 1], b = row[x * 4 + 2];
            yp[y * W + x] = (unsigned char)(((66 * r + 129 * g + 25 * b + 128) >> 8) + 16);
            if (!(y & 1) && !(x & 1)) {
                up[(y / 2) * (W / 2) + x / 2] =
                    (unsigned char)(((112 * b - 38 * r - 74 * g + 128) >> 8) + 128);
                vp[(y / 2) * (W / 2) + x / 2] =
                    (unsigned char)(((112 * r - 94 * g - 18 * b + 128) >> 8) + 128);
            }
        }
    }
    return buffer;
}
- (void)captureShareFrame {
    if (!self.shareView || self.stopping || (!self.shareSender && !(self.cameraWanted && self.camera.sending))) return;
    [self sendCameraFrame];
    if (self.shareSnapshotPending) return;
    self.shareSnapshotPending = YES;
    ZoomSDKShareSender *sender = self.shareSender;
    WKSnapshotConfiguration *shot = [WKSnapshotConfiguration new];
    shot.rect = self.shareView.bounds;
    [self.shareView takeSnapshotWithConfiguration:shot completionHandler:
        ^(NSImage *image, NSError *error) {
        self.shareSnapshotPending = NO;
        if (!image || self.stopping) return;
        if (self.cameraWanted && self.camera.sending && self.camera.width && self.camera.height) {
            unsigned W = self.camera.width, H = self.camera.height;
            self.cameraI420 = [self i420From:image width:W height:H fit:YES into:self.cameraI420];
            self.cameraI420Width = self.cameraI420 ? W : 0;
            self.cameraI420Height = self.cameraI420 ? H : 0;
            [self sendCameraFrame];
        }
        if (!sender || sender != self.shareSender) return;
        static const unsigned W = 1280, H = 720;
        self.shareI420 = [self i420From:image width:W height:H fit:NO into:self.shareI420];
        if (!self.shareI420) return;
        ZoomSDKError sent = [sender sendShareFrame:self.shareI420.mutableBytes width:W height:H
            frameLength:W * H * 3 / 2 format:ZoomSDKFrameDataFormat_I420_Limited];
        static int sentLog;
        if (sent != ZoomSDKError_Success || sentLog < 3) {
            printf("RAW_SHARE_FRAME result=%d\n", sent);
            sentLog++;
        }
        if (sent == ZoomSDKError_Success && !self.shareFramed) {
            self.shareFramed = YES;
            [self emitShareStatus:1];
        }
    }];
}
// Virtual microphone callbacks; only active in voice mode.
- (void)onMicInitialize:(ZoomSDKAudioRawDataSender *)rawdataSender {
    printf("ZOOM_MIC_INITIALIZED\n");
    bridge_set_sender(rawdataSender);
}
- (void)onMicStartSend {
    printf("ZOOM_MIC_READY\n");
    bridge_set_sending(YES);
}
- (void)onMicStopSend { printf("ZOOM_MIC_STOP_SEND\n"); bridge_set_sending(NO); }
- (void)onMicUninitialized {
    printf("ZOOM_MIC_UNINITIALIZED\n");
    bridge_set_sending(NO);
    bridge_set_sender(nil);
}
- (void)onMixedAudioRawDataReceived:(ZoomSDKAudioRawData *)data {
    const char *buffer = [data getBuffer];
    unsigned int size = [data getBufferLen];
    if (!buffer || !size) return;
    if (self.voice && bridge_participant_audio) {
        // Mixed callbacks only establish the clock and report health in per-user mode.
        (void)bridge_timestamp(data);
        if (bridge_millis() - bridge_last_heartbeat >= 1000) {
            bridge_last_heartbeat = bridge_millis();
            bridge_emit('R', NULL, 0);
        }
    }
    if (self.voice && bridge_mixed_audio && bridge_client >= 0) {
        if ([data getChannelNum] != 1 || [data getSampleRate] != 32000 || size % 2 || size > 64000) {
            bridge_error("invalid_input_format");
            return;
        }
        NSMutableData *pcm = [[NSMutableData alloc] initWithLength:size];
        if (!bridge_playing && bridge_millis() >= bridge_gate_until) memcpy(pcm.mutableBytes, buffer, size);
        bridge_emit('A', pcm.bytes, size);
    }
    @synchronized (self) {
        self.frames++; self.bytes += size;
        for (unsigned int i = 0; i + 1 < size; i += 2) {
            int16_t sample; memcpy(&sample, buffer + i, sizeof(sample));
            self.peak = MAX(self.peak, abs((int)sample));
        }
        if (self.frames == 1 || self.frames % 100 == 0) {
            printf("ZOOM_AUDIO_FRAME_RECEIVED frames=%llu bytes=%llu sample_rate=%u channels=%u\n", self.frames, self.bytes, [data getSampleRate], [data getChannelNum]);
            printf("ZOOM_AUDIO_LEVEL peak=%d\n", self.peak);
            self.peak = 0;
        }
    }
}
// Required deprecated method remains empty to avoid double ingestion; target SDK 7.1.5 uses userID.
- (void)onOneWayAudioRawDataReceived:(ZoomSDKAudioRawData *)data nodeID:(unsigned int)nodeID {}
- (void)onOneWayAudioRawDataReceived:(ZoomSDKAudioRawData *)data userID:(unsigned int)userID {
    if (self.voice && bridge_participant_audio) bridge_user_audio(data, userID);
}
- (void)onShareAudioRawDataReceived:(ZoomSDKAudioRawData *)data {}
- (void)onShareAudioRawDataReceived:(ZoomSDKAudioRawData *)data userID:(unsigned int)userID {}
- (void)onOneWayInterpreterAudioRawDataReceived:(ZoomSDKAudioRawData *)data strLanguageName:(NSString *)languageName {}
- (void)shutdown {
    if (self.stopping) return;
    self.stopping = YES;
    [self.participantTimer invalidate]; self.participantTimer = nil;
    [self.parentTimer invalidate]; self.parentTimer = nil;
    [self.unmuteTimer invalidate]; self.unmuteTimer = nil;
    [self stopShare];
    [self stopCamera];
    [self.shareFrameTimer invalidate]; self.shareFrameTimer = nil;
    [self.shareWindow close]; self.shareWindow = nil; self.shareView = nil;
    if (self.voice) {
        // Stop the sender before tearing down SDK objects. Keep the virtual source
        // installed until after leaving, so teardown cannot switch to a physical mic.
        bridge_set_sending(NO);
        bridge_set_sender(nil);
    }
    [self.audio unSubscribe]; self.audio.delegate = nil;
    ZoomSDKMeetingService *meeting = [[ZoomSDK sharedSDK] getMeetingService];
    if (self.recording) [meeting.getRecordController stopRawRecording];
    meeting.delegate = nil;
    meeting.getRecordController.delegate = nil;
    [meeting getASController].delegate = nil;
    [meeting leaveMeetingWithCmd:LeaveMeetingCmd_Leave];
    [[ZoomSDK sharedSDK] unInitSDK];
    printf("RECEIVER_STOPPED exit=%d\n", self.exitCode);
    exit(self.exitCode);
}
- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender {
    if (!self.stopping) [self shutdown];
    return NSTerminateNow;
}
@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        setvbuf(stdout, NULL, _IONBF, 0);
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
        SparkieReceiver *receiver = [SparkieReceiver new];
        NSApp.delegate = receiver;
        signal(SIGTERM, SIG_IGN); signal(SIGINT, SIG_IGN);
        dispatch_source_t term = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
        dispatch_source_t interrupt = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(term, ^{ [receiver shutdown]; });
        dispatch_source_set_event_handler(interrupt, ^{ [receiver shutdown]; });
        dispatch_resume(term); dispatch_resume(interrupt);
        [NSApp run];
        return receiver.exitCode;
    }
}
