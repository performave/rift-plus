// sgdprobe -- what the screen-geometry-docks harness reads from the window
// server and AppKit. Read-only, apart from `notify`, which only posts a
// notification.
//
// dtool frames lists layer-0 windows that are on screen, which is what a tile
// is. rift's own panels are not: the tile halo and the drop overlay are level-25
// panels that spend most of their life ordered out, and the stack line is a
// layer-0 window that belongs to rift rather than to an app. So this lists
// every window, on screen or not, with its owner, level and alpha, and samples
// them over time: an overlay flash lasts 420 ms and a dock's settle 700 ms, and
// a harness that shells out to a lister per sample cannot see either.
//
// The Dock and menu bar state comes from the same private calls rift itself
// makes (CoreDock, SkyLight), resolved at run time so a missing symbol prints
// null instead of failing the build, beside AppKit's own `visibleFrame`, which
// is the answer rift's reading should agree with.
//
//   clang -fobjc-arc -framework Cocoa -o ~/rift-harness/bin/sgdprobe sgdprobe.m
//
//   sgdprobe screens                   displays, visible frames, Dock, menu bar (JSON)
//   sgdprobe windows [pid ...]         every window, or those of the pids (JSON)
//   sgdprobe watch MS FOR [pid=P] [id=N] ...
//                                      sample the matching windows every MS ms
//                                      for FOR ms; a JSON line per change, each
//                                      stamped with epoch milliseconds
//   sgdprobe notify NAME               post a distributed notification
//   sgdprobe menubar-autohide 0|1      the window server's menu bar auto-hide, set
//                                      directly: the fallback when the preference
//                                      and its notification do not take

#import <Cocoa/Cocoa.h>
#include <dlfcn.h>

static NSString *json(id object) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:object options:0 error:nil];
    return data ? [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] : @"null";
}

static NSArray *rectArray(CGRect r) {
    return @[ @(r.origin.x), @(r.origin.y), @(r.size.width), @(r.size.height) ];
}

static double nowMs(void) { return [NSDate date].timeIntervalSince1970 * 1000.0; }

static void *skylight(void) {
    static void *handle;
    if (!handle) handle = dlopen("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", RTLD_LAZY);
    return handle;
}

static void *symbol(const char *name) {
    void *s = dlsym(RTLD_DEFAULT, name);
    if (!s && skylight()) s = dlsym(skylight(), name);
    return s;
}

// --------------------------------------------------------------- screens

static int screens(void) {
    int (*mainConnection)(void) = symbol("SLSMainConnectionID");
    int32_t (*menuBarAutohide)(int, int *) = symbol("SLSGetMenuBarAutohideEnabled");
    int32_t (*menuBarHeight)(uint32_t, uint32_t *) = symbol("SLSGetDisplayMenubarHeight");
    bool (*dockRect)(int, CGRect *, int *) = symbol("SLSGetDockRectWithReason");
    bool (*orientation)(int *, int *) = symbol("CoreDockGetOrientationAndPinning");
    bool (*dockAutohide)(void) = symbol("CoreDockGetAutoHideEnabled");
    float (*tileSize)(void) = symbol("CoreDockGetTileSize");
    CFUUIDRef (*displayUUID)(uint32_t) = symbol("CGDisplayCreateUUIDFromDisplayID");
    int cid = mainConnection ? mainConnection() : 0;

    NSMutableArray *out = [NSMutableArray array];
    NSArray<NSScreen *> *list = NSScreen.screens;
    // AppKit's frames run y up from the bottom of the primary display; turn
    // them into the y-down space rift and the window server report in.
    CGFloat primary = list.firstObject.frame.size.height;
    CGRect (^topLeft)(NSRect) = ^CGRect(NSRect r) {
        return CGRectMake(r.origin.x, primary - r.origin.y - r.size.height, r.size.width,
                          r.size.height);
    };
    for (NSScreen *screen in list) {
        CGDirectDisplayID did = [screen.deviceDescription[@"NSScreenNumber"] unsignedIntValue];
        NSString *uuid = (id)[NSNull null];
        if (displayUUID) {
            CFUUIDRef u = displayUUID(did);
            if (u) {
                uuid = CFBridgingRelease(CFUUIDCreateString(NULL, u));
                CFRelease(u);
            }
        }
        uint32_t menubar = 0;
        if (menuBarHeight) menuBarHeight(did, &menubar);
        [out addObject:@{
            @"id" : @(did),
            @"uuid" : uuid,
            @"name" : screen.localizedName ?: @"",
            @"main" : @(CGDisplayIsMain(did) != 0),
            @"bounds" : rectArray(CGDisplayBounds(did)),
            @"frame" : rectArray(topLeft(screen.frame)),
            @"visible" : rectArray(topLeft(screen.visibleFrame)),
            @"menubar_height" : @(menubar),
            @"scale" : @(screen.backingScaleFactor),
        }];
    }

    NSMutableDictionary *dock = [NSMutableDictionary dictionary];
    if (orientation) {
        int o = 0, p = 0;
        orientation(&o, &p);
        dock[@"orientation"] = @(o);
        dock[@"pinning"] = @(p);
    }
    if (dockAutohide) dock[@"autohide"] = @(dockAutohide());
    if (tileSize) dock[@"tilesize"] = @(tileSize());
    if (dockRect && cid) {
        CGRect r = CGRectZero;
        int reason = 0;
        dockRect(cid, &r, &reason);
        dock[@"rect"] = rectArray(r);
        dock[@"reason"] = @(reason);
    }
    id menubarAutohide = [NSNull null];
    if (menuBarAutohide && cid) {
        int enabled = 0;
        menuBarAutohide(cid, &enabled);
        menubarAutohide = @(enabled);
    }
    printf("%s\n", json(@{ @"screens" : out, @"dock" : dock,
                           @"menubar_autohide" : menubarAutohide }).UTF8String);
    return 0;
}

// --------------------------------------------------------------- windows

static NSDictionary *describe(NSDictionary *w) {
    CGRect b = CGRectZero;
    CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)w[(id)kCGWindowBounds], &b);
    return @{
        @"wsid" : w[(id)kCGWindowNumber] ?: @0,
        @"pid" : w[(id)kCGWindowOwnerPID] ?: @0,
        @"owner" : w[(id)kCGWindowOwnerName] ?: @"",
        @"name" : w[(id)kCGWindowName] ?: @"",
        @"layer" : w[(id)kCGWindowLayer] ?: @0,
        @"alpha" : w[(id)kCGWindowAlpha] ?: @0,
        @"onscreen" : @([w[(id)kCGWindowIsOnscreen] boolValue]),
        @"bounds" : rectArray(b),
    };
}

static NSArray<NSDictionary *> *allWindows(void) {
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionAll, kCGNullWindowID);
    NSArray *out = list ? CFBridgingRelease(list) : @[];
    return out;
}

static int windows(int argc, const char **argv) {
    NSMutableSet *pids = [NSMutableSet set];
    for (int i = 2; i < argc; i++) [pids addObject:@(atoi(argv[i]))];
    NSMutableArray *out = [NSMutableArray array];
    for (NSDictionary *w in allWindows()) {
        if (pids.count && ![pids containsObject:w[(id)kCGWindowOwnerPID]]) continue;
        [out addObject:describe(w)];
    }
    printf("%s\n", json(out).UTF8String);
    return 0;
}

// ----------------------------------------------------------------- watch

static int watch(int argc, const char **argv) {
    if (argc < 4) return 2;
    double interval = atof(argv[2]), duration = atof(argv[3]);
    NSMutableSet *pids = [NSMutableSet set], *ids = [NSMutableSet set];
    for (int i = 4; i < argc; i++) {
        if (!strncmp(argv[i], "pid=", 4)) [pids addObject:@(atoi(argv[i] + 4))];
        if (!strncmp(argv[i], "id=", 3)) [ids addObject:@(atoi(argv[i] + 3))];
    }
    double start = nowMs(), end = start + duration;
    NSString *last = nil;
    NSArray *lastRows = nil;
    double lastT = start;
    while (YES) {
        double t = nowMs();
        NSMutableArray *rows = [NSMutableArray array];
        for (NSDictionary *w in allWindows()) {
            if (![pids containsObject:w[(id)kCGWindowOwnerPID]] &&
                ![ids containsObject:w[(id)kCGWindowNumber]])
                continue;
            CGRect b = CGRectZero;
            CGRectMakeWithDictionaryRepresentation(
                (__bridge CFDictionaryRef)w[(id)kCGWindowBounds], &b);
            [rows addObject:@[
                w[(id)kCGWindowNumber] ?: @0, w[(id)kCGWindowOwnerPID] ?: @0,
                @([w[(id)kCGWindowIsOnscreen] boolValue]), w[(id)kCGWindowLayer] ?: @0,
                @(round([w[(id)kCGWindowAlpha] doubleValue] * 1000) / 1000), @(b.origin.x),
                @(b.origin.y), @(b.size.width), @(b.size.height)
            ]];
        }
        [rows sortUsingComparator:^NSComparisonResult(NSArray *a, NSArray *b) {
            return [a[0] compare:b[0]];
        }];
        NSString *state = json(rows);
        if (![state isEqual:last]) {
            printf("{\"t\":%.1f,\"w\":%s}\n", t, state.UTF8String);
            fflush(stdout);
            last = state;
        }
        lastRows = rows;
        lastT = t;
        if (t >= end) break;
        double next = t + interval - nowMs();
        if (next > 0) usleep((useconds_t)(next * 1000));
    }
    // The closing sample, so a reader knows how long the state it last saw held.
    printf("{\"t\":%.1f,\"end\":true,\"w\":%s}\n", lastT, json(lastRows ?: @[]).UTF8String);
    return 0;
}

// ------------------------------------------------------ menubar-autohide

// What System Settings' "Automatically hide and show the menu bar" ends in.
// The harness tries the preference and its notification first, and uses this
// only when they do not take, reading the result back from a fresh process.
static int menubarAutohide(int enabled) {
    int (*mainConnection)(void) = symbol("SLSMainConnectionID");
    int32_t (*set)(int, bool) = symbol("SLSSetMenuBarAutohideEnabled");
    int32_t (*get)(int, int *) = symbol("SLSGetMenuBarAutohideEnabled");
    if (!mainConnection || !set || !get) {
        fprintf(stderr, "SLSSetMenuBarAutohideEnabled is not available\n");
        return 2;
    }
    int cid = mainConnection();
    int32_t err = set(cid, enabled != 0);
    int now = -1;
    get(cid, &now);
    printf("{\"error\":%d,\"autohide\":%d}\n", err, now);
    return err == 0 ? 0 : 1;
}

// ---------------------------------------------------------------- notify

static int notify(const char *name) {
    [NSDistributedNotificationCenter.defaultCenter postNotificationName:@(name)
                                                                 object:nil
                                                               userInfo:nil
                                                     deliverImmediately:YES];
    // Posting is asynchronous; give it a moment before the process goes.
    [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.2]];
    return 0;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        const char *cmd = argc > 1 ? argv[1] : "";
        if (!strcmp(cmd, "screens")) return screens();
        if (!strcmp(cmd, "windows")) return windows(argc, argv);
        if (!strcmp(cmd, "watch")) return watch(argc, argv);
        if (!strcmp(cmd, "notify") && argc > 2) return notify(argv[2]);
        if (!strcmp(cmd, "menubar-autohide") && argc > 2) return menubarAutohide(atoi(argv[2]));
        fprintf(stderr, "usage: sgdprobe screens | windows [pid ...] | watch MS FOR [pid=P] [id=N] ... | notify NAME\n");
        return 2;
    }
}
