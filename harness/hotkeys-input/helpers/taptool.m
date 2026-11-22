// taptool -- see and contend for the keyboard's event-tap chain in the guest.
//
// rift reads every hotkey through one active event tap. Another process that
// taps the keyboard in front of it takes the keys first, and if it swallows
// them rift never hears a thing -- with rift itself perfectly healthy and
// `rift execute` working, which is what skhd did to every hotkey for a while
// (memory `skhd-tap-race-steals-hotkeys`). `hold` is that other process, in
// each of the shapes it can take: at the HID or the session tap point, head
// inserted or tail appended, listening only, actively passing, or actively
// swallowing the one chord it is told to. `list` is the authoritative check of
// who is tapping what, straight from the window server.
//
//   taptool list                      every tap: id point options mask pid process enabled latency
//   taptool hold <seconds> <hid|session|annotated> <head|tail> <listen|pass|swallow>
//                [<keycode>:<mods>] <log> <ready>
//                                     install a competing keyboard tap for <seconds>,
//                                     logging every key event it sees; `swallow`
//                                     consumes the one chord named (mods as
//                                     ctrl+alt+shift+cmd, families only)
//   taptool flags                     the modifier flags the HID system and the
//                                     session each believe are held
//   taptool access                    what TCC lets this process do: post, listen, accessibility
//   taptool secure                    whether secure event input is on, and who holds it
//   taptool cursor                    the pointer's location
//   taptool windows <pid>             that process's on-screen windows: id layer x y w h alpha
//
// `hold` always exits on its own when its time is up, so a harness that dies
// mid-run cannot leave a tap stealing keys behind it.
//
//   clang -fobjc-arc -framework CoreGraphics -framework Foundation -framework Carbon \
//         -framework ApplicationServices -o taptool taptool.m
#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Carbon/Carbon.h>
#import <ApplicationServices/ApplicationServices.h>
#include <libproc.h>
#include <signal.h>

static FILE *g_log;
static CFMachPortRef g_port;
static CGKeyCode g_swallow_code = 0xFFFF;
static CGEventFlags g_swallow_families;
static int g_swallow;
static double g_t0;

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec * 1000.0 + ts.tv_nsec / 1e6;
}

static const CGEventFlags kFamilies = kCGEventFlagMaskShift | kCGEventFlagMaskControl |
                                      kCGEventFlagMaskAlternate | kCGEventFlagMaskCommand;

static CGEventFlags families_of(const char *spec) {
    CGEventFlags f = 0;
    if (!spec) return 0;
    if (strstr(spec, "ctrl")) f |= kCGEventFlagMaskControl;
    if (strstr(spec, "alt")) f |= kCGEventFlagMaskAlternate;
    if (strstr(spec, "shift")) f |= kCGEventFlagMaskShift;
    if (strstr(spec, "cmd")) f |= kCGEventFlagMaskCommand;
    return f;
}

static const char *type_name(CGEventType t) {
    switch (t) {
    case kCGEventKeyDown: return "down";
    case kCGEventKeyUp: return "up";
    case kCGEventFlagsChanged: return "flags";
    case kCGEventTapDisabledByTimeout: return "disabled-timeout";
    case kCGEventTapDisabledByUserInput: return "disabled-user";
    default: return "other";
    }
}

static CGEventRef callback(CGEventTapProxy proxy, CGEventType type, CGEventRef event, void *info) {
    if (type == kCGEventTapDisabledByTimeout || type == kCGEventTapDisabledByUserInput) {
        fprintf(g_log, "%.0f %s\n", now_ms() - g_t0, type_name(type));
        fflush(g_log);
        if (g_port) CGEventTapEnable(g_port, true);
        return event;
    }
    CGKeyCode code = (CGKeyCode)CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode);
    CGEventFlags flags = CGEventGetFlags(event);
    long long repeat = CGEventGetIntegerValueField(event, kCGKeyboardEventAutorepeat);
    long long user = CGEventGetIntegerValueField(event, kCGEventSourceUserData);
    int swallowed = g_swallow && (type == kCGEventKeyDown || type == kCGEventKeyUp) &&
                    code == g_swallow_code && (flags & kFamilies) == g_swallow_families;
    fprintf(g_log, "%.0f %s %d 0x%llx repeat=%lld user=0x%llx %s\n", now_ms() - g_t0,
            type_name(type), code, (unsigned long long)flags, repeat,
            (unsigned long long)user, swallowed ? "swallowed" : "passed");
    fflush(g_log);
    return swallowed ? NULL : event;
}

static void on_term(int sig) {
    (void)sig;
    if (g_log) { fprintf(g_log, "%.0f exit signal\n", now_ms() - g_t0); fflush(g_log); }
    _exit(0);
}

static const char *point_name(uint32_t p) {
    switch (p) {
    case kCGHIDEventTap: return "hid";
    case kCGSessionEventTap: return "session";
    case kCGAnnotatedSessionEventTap: return "annotated";
    default: return "?";
    }
}

int main(int argc, const char *argv[]) { @autoreleasepool {
    const char *cmd = argc > 1 ? argv[1] : "";

    if (!strcmp(cmd, "list")) {
        uint32_t count = 0;
        if (CGGetEventTapList(0, NULL, &count) != kCGErrorSuccess) {
            fprintf(stderr, "CGGetEventTapList failed\n");
            return 2;
        }
        CGEventTapInformation *taps = calloc(count ? count : 1, sizeof *taps);
        CGGetEventTapList(count, taps, &count);
        for (uint32_t i = 0; i < count; i++) {
            char name[PROC_PIDPATHINFO_MAXSIZE] = "?";
            proc_name(taps[i].tappingProcess, name, sizeof name);
            // options: 0 is an active tap (kCGEventTapOptionDefault), 1 listen-only.
            printf("tap id=%u point=%s options=%s mask=0x%llx pid=%d proc=%s target=%d enabled=%d "
                   "lat_min=%.0f lat_avg=%.0f lat_max=%.0f\n",
                   taps[i].eventTapID, point_name(taps[i].tapPoint),
                   taps[i].options == kCGEventTapOptionListenOnly ? "listen" : "active",
                   (unsigned long long)taps[i].eventsOfInterest, taps[i].tappingProcess, name,
                   taps[i].processBeingTapped, taps[i].enabled ? 1 : 0, taps[i].minUsecLatency,
                   taps[i].avgUsecLatency, taps[i].maxUsecLatency);
        }
        free(taps);
        return 0;
    }

    if (!strcmp(cmd, "hold") && argc > 6) {
        double seconds = atof(argv[2]);
        const char *where = argv[3], *place = argv[4], *mode = argv[5];
        int arg = 6;
        if (!strcmp(mode, "swallow")) {
            if (argc <= arg) { fprintf(stderr, "swallow needs <keycode>:<mods>\n"); return 1; }
            g_swallow = 1;
            g_swallow_code = (CGKeyCode)atoi(argv[arg]);
            const char *colon = strchr(argv[arg], ':');
            g_swallow_families = families_of(colon ? colon + 1 : NULL);
            arg++;
        }
        if (argc <= arg + 1) { fprintf(stderr, "hold needs <log> <ready>\n"); return 1; }
        const char *log_path = argv[arg], *ready_path = argv[arg + 1];
        g_log = fopen(log_path, "a");
        if (!g_log) { perror(log_path); return 2; }
        g_t0 = now_ms();
        signal(SIGTERM, on_term);
        signal(SIGINT, on_term);

        CGEventTapLocation loc = !strcmp(where, "hid") ? kCGHIDEventTap
                               : !strcmp(where, "annotated") ? kCGAnnotatedSessionEventTap
                                                             : kCGSessionEventTap;
        CGEventTapPlacement plc = !strcmp(place, "tail") ? kCGTailAppendEventTap : kCGHeadInsertEventTap;
        CGEventTapOptions opt = !strcmp(mode, "listen") ? kCGEventTapOptionListenOnly : kCGEventTapOptionDefault;
        CGEventMask mask = CGEventMaskBit(kCGEventKeyDown) | CGEventMaskBit(kCGEventKeyUp) |
                           CGEventMaskBit(kCGEventFlagsChanged);
        g_port = CGEventTapCreate(loc, plc, opt, mask, callback, NULL);
        if (!g_port) {
            fprintf(g_log, "%.0f create-failed %s %s %s\n", now_ms() - g_t0, where, place, mode);
            fflush(g_log);
            fprintf(stderr, "CGEventTapCreate failed (%s %s %s)\n", where, place, mode);
            return 3;
        }
        CFRunLoopSourceRef src = CFMachPortCreateRunLoopSource(NULL, g_port, 0);
        CFRunLoopAddSource(CFRunLoopGetCurrent(), src, kCFRunLoopCommonModes);
        CGEventTapEnable(g_port, true);
        fprintf(g_log, "%.0f start %s %s %s pid=%d\n", now_ms() - g_t0, where, place, mode, getpid());
        fflush(g_log);
        FILE *ready = fopen(ready_path, "w");
        if (ready) { fprintf(ready, "%d\n", getpid()); fclose(ready); }
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, seconds, false);
        fprintf(g_log, "%.0f exit timeout\n", now_ms() - g_t0);
        fflush(g_log);
        return 0;
    }

    if (!strcmp(cmd, "access")) {
        // What TCC lets this process do, asked without prompting: post events
        // (keytool's job), listen to them (a tap's), and accessibility.
        printf("post=%d listen=%d ax=%d pid=%d ppid=%d\n", CGPreflightPostEventAccess() ? 1 : 0,
               CGPreflightListenEventAccess() ? 1 : 0, AXIsProcessTrusted() ? 1 : 0, getpid(), getppid());
        return 0;
    }

    if (!strcmp(cmd, "flags")) {
        printf("hid=0x%llx session=0x%llx\n",
               (unsigned long long)CGEventSourceFlagsState(kCGEventSourceStateHIDSystemState),
               (unsigned long long)CGEventSourceFlagsState(kCGEventSourceStateCombinedSessionState));
        return 0;
    }

    if (!strcmp(cmd, "secure")) {
        CFDictionaryRef session = CGSessionCopyCurrentDictionary();
        NSNumber *pid = session ? ((__bridge NSDictionary *)session)[@"kCGSSessionSecureInputPID"] : nil;
        printf("secure=%d pid=%d\n", IsSecureEventInputEnabled() ? 1 : 0, pid ? pid.intValue : 0);
        if (session) CFRelease(session);
        return 0;
    }

    if (!strcmp(cmd, "cursor")) {
        CGEventRef e = CGEventCreate(NULL);
        CGPoint p = CGEventGetLocation(e);
        CFRelease(e);
        printf("%.0f %.0f\n", p.x, p.y);
        return 0;
    }

    if (!strcmp(cmd, "windows") && argc > 2) {
        int pid = atoi(argv[2]);
        CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID);
        for (NSDictionary *w in (__bridge NSArray *)list) {
            if ([w[(id)kCGWindowOwnerPID] intValue] != pid) continue;
            CGRect b;
            if (!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)w[(id)kCGWindowBounds], &b)) continue;
            printf("%u %d %.0f %.0f %.0f %.0f %.2f\n", [w[(id)kCGWindowNumber] unsignedIntValue],
                   [w[(id)kCGWindowLayer] intValue], b.origin.x, b.origin.y, b.size.width,
                   b.size.height, [w[(id)kCGWindowAlpha] doubleValue]);
        }
        if (list) CFRelease(list);
        return 0;
    }

    fprintf(stderr, "usage: taptool list | hold <seconds> <hid|session|annotated> <head|tail> "
                    "<listen|pass|swallow> [<keycode>:<mods>] <log> <ready> | flags | secure | "
                    "cursor | windows <pid>\n");
    return 1;
} }
