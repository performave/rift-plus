// lifeapp -- a window-lifecycle puppet: it opens, hides, half-closes, retitles,
// tabs and relaunches its windows on command, including the half-states real
// apps leave behind.
//
// Every identity bug the fork fixed in this area was an app and the window
// server disagreeing for a while. Preview reports a window destroyed and keeps
// its window-server window, ordered out, for a minute. Spotify's Cmd-W only
// orders its window out. A native tab switch is one window ordered out and
// another ordered in at the same frame in the same millisecond. An auto-update
// quits the app and starts a new process under a new pid. No app in the guest
// does these on command, and AppleScript hangs inside the harness's LaunchAgent,
// so this does them over a unix socket instead.
//
//   clang -fobjc-arc -framework Cocoa -o lifeapp lifeapp.m
//   ./lifeapp --sock /tmp/lifeapp.sock [--at X Y] [--size W H] [--windows N]
//             [--generation G] [--wait-pid PID] [--stall-ms MS] [--log PATH]
//
// One connection per command: write one line, read one line of JSON back.
// Coordinates are top-left global, as rift and the window server give them.
//
//   ping                        pid, generation and window count
//   open N [W H]                N ordinary windows, cascading from --at
//   close NAME                  -[NSWindow close]: the AX element and the
//                               window-server window both go
//   orderout NAME, orderin NAME ordered out and back, alive throughout: what
//                               Spotify's Cmd-W leaves
//                               -- except that AppKit posts AXUIElementDestroyed
//                               for a window it orders out, so to rift this is
//                               Preview's close, not Spotify's hide
//   front NAME                  make key, order front and activate
//   wsorder NAME out|in         order the window out or in at the window server
//                               only, behind AppKit's back: no accessibility
//                               notification at all. With axhide, Spotify's
//                               Cmd-W as rift saw it -- ordered out, never
//                               destroyed, missing from the app's inventory
//   axhide NAME, axshow NAME    stop and start listing the window to
//                               accessibility, with no notification
//   axkill NAME                 post AXUIElementDestroyed and stop listing the
//                               window, while the window server goes on
//                               drawing it
//   axrevive NAME               list it again and post AXWindowCreated
//   axclose NAME [MS] [LINGER]  Preview's close: axkill, order out MS later
//                               (235), close for real LINGER seconds later (57)
//   wsterm NAME                 destroy the window-server window under a live
//                               NSWindow (AppKit's own _termWindowIfOwner), so
//                               the AX element outlives it; ordering the window
//                               in again makes a new window-server window
//   retitle NAME TITLE...
//   tab NAME NEW [select] [MINH] a new window, added as a tab of NAME's group
//                               with addTabbedWindow:ordered:, optionally
//                               with a content height its slot cannot hold
//   select NAME                 bring a tab forward
//   moveout NAME                moveTabToNewWindow:, a tab dragged out
//   merge NAME                  mergeAllWindows:
//   hideapp, unhideapp          [NSApp hide:] / [NSApp unhide:]. Cmd-H belongs
//                               to the fullscreen-slots harness, so this is
//                               only exposed, never tested here
//   relaunch [STALL_MS] [N]     start a new instance under a new pid, the way
//                               an auto-update does, and quit; the new one
//                               waits for this one to exit, opens N windows,
//                               and then blocks its main thread for STALL_MS,
//                               so accessibility calls to it time out
//   wsinfo ID...                the window server's record of any window, on
//                               screen or not (dtool frames lists only the
//                               on-screen ones)
//   wslist PID                  every window-server window a process owns
//   state                       every window lifeapp holds, as it sees them
//   quit
#import <Cocoa/Cocoa.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <signal.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

extern char **environ;

#pragma clang diagnostic ignored "-Wdeprecated-declarations"

@interface LifeWindow : NSWindow
@property(nonatomic, copy) NSString *name;
@property(nonatomic) BOOL axDead;
@property(nonatomic) BOOL axHidden;
@end

static NSMutableDictionary<NSString *, LifeWindow *> *gWindows;
static NSMutableArray<NSString *> *gOrder;
static NSString *gSockPath;
static NSString *gLogPath = @"/tmp/lifeapp.log";
static int gGeneration = 1;
static int gListenFd = -1;
static dispatch_source_t gListenSource;
static int gStallMs = 0;
static int gStartWindows = 0;
static CGFloat gAtX = 120, gAtY = 120, gW = 640, gH = 420;
static int gCounter = 0;

static BOOL isDead(id obj) {
    return [obj isKindOfClass:[LifeWindow class]] &&
           (((LifeWindow *)obj).axDead || ((LifeWindow *)obj).axHidden);
}

static NSArray *alive(NSArray *list) {
    if (![list isKindOfClass:[NSArray class]]) return list;
    NSMutableArray *out = [NSMutableArray array];
    for (id obj in list) {
        if (!isDead(obj)) [out addObject:obj];
    }
    return out;
}

@implementation LifeWindow
// A window whose element was "destroyed" stops being one. Accessibility asks
// the application for its windows, and the application below leaves it out,
// so an inventory taken after the destroy notification does not list it again
// -- which is what an element that is really gone looks like to rift. Its
// children go too: an ignored element's children are promoted to its parent,
// and the title bar's buttons turned up in the app's window list as windows.
//
// A window only hidden from the app's lists (axhide) stays an element and
// keeps its children: Spotify's hidden window answered for itself when asked,
// it just was not in the inventory.
- (BOOL)isAccessibilityElement {
    return self.axDead ? NO : [super isAccessibilityElement];
}
- (NSArray *)accessibilityChildren {
    return self.axDead ? @[] : [super accessibilityChildren];
}
- (id)accessibilityAttributeValue:(NSAccessibilityAttributeName)attribute {
    if (self.axDead && [attribute isEqualToString:NSAccessibilityChildrenAttribute]) return @[];
    return [super accessibilityAttributeValue:attribute];
}
@end

// Accessibility enumerates windows through the application object, by the
// legacy attribute path or the NSAccessibility protocol depending on the
// caller, so both are filtered.
@interface LifeApplication : NSApplication
@end

@implementation LifeApplication
- (NSArray *)accessibilityWindows { return alive([super accessibilityWindows]); }
- (NSArray *)accessibilityChildren { return alive([super accessibilityChildren]); }
- (id)accessibilityMainWindow {
    id w = [super accessibilityMainWindow];
    return isDead(w) ? nil : w;
}
- (id)accessibilityFocusedWindow {
    id w = [super accessibilityFocusedWindow];
    return isDead(w) ? nil : w;
}
- (id)accessibilityAttributeValue:(NSAccessibilityAttributeName)attribute {
    id value = [super accessibilityAttributeValue:attribute];
    if ([attribute isEqualToString:NSAccessibilityWindowsAttribute] ||
        [attribute isEqualToString:NSAccessibilityChildrenAttribute]) {
        return alive(value);
    }
    if ([attribute isEqualToString:NSAccessibilityMainWindowAttribute] ||
        [attribute isEqualToString:NSAccessibilityFocusedWindowAttribute]) {
        return isDead(value) ? nil : value;
    }
    return value;
}
@end

// ------------------------------------------------------------- geometry

static CGFloat primaryHeight(void) {
    return NSScreen.screens.firstObject.frame.size.height;
}

static NSRect cocoaRect(CGFloat x, CGFloat y, CGFloat w, CGFloat h) {
    return NSMakeRect(x, primaryHeight() - y - h, w, h);
}

static NSArray *topLeft(NSRect r) {
    return @[ @(round(r.origin.x)), @(round(primaryHeight() - r.origin.y - r.size.height)),
              @(round(r.size.width)), @(round(r.size.height)) ];
}

// ------------------------------------------------------------- windows

static LifeWindow *makeWindow(NSString *name, NSRect frame) {
    LifeWindow *w = [[LifeWindow alloc]
        initWithContentRect:frame
                  styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                            NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable
                    backing:NSBackingStoreBuffered
                      defer:NO];
    w.releasedWhenClosed = NO;
    w.restorable = NO;
    w.name = name;
    w.title = [NSString stringWithFormat:@"lifeapp g%d %@", gGeneration, name];
    // One identifier for every window, so any two can become tabs of one
    // group. With the guest's default "prefer tabs: in full screen", new
    // windows still open as windows of their own until told otherwise.
    w.tabbingIdentifier = @"lifeapp";
    w.tabbingMode = NSWindowTabbingModeAutomatic;
    // Well under any slot rift will hand out, so a slot that looks wrong is
    // rift's doing and not this window refusing it.
    w.contentMinSize = NSMakeSize(120, 80);
    CGFloat hue = (CGFloat)((gCounter * 37) % 100) / 100.0;
    w.backgroundColor = [NSColor colorWithHue:hue saturation:0.25 brightness:0.97 alpha:1];
    NSTextField *label = [NSTextField labelWithString:[NSString stringWithFormat:@"g%d %@", gGeneration, name]];
    label.font = [NSFont boldSystemFontOfSize:48];
    label.translatesAutoresizingMaskIntoConstraints = NO;
    [w.contentView addSubview:label];
    [NSLayoutConstraint activateConstraints:@[
        [label.centerXAnchor constraintEqualToAnchor:w.contentView.centerXAnchor],
        [label.centerYAnchor constraintEqualToAnchor:w.contentView.centerYAnchor],
    ]];
    gWindows[name] = w;
    [gOrder addObject:name];
    return w;
}

static NSString *nextName(void) {
    for (;;) {
        gCounter++;
        NSString *name = [NSString stringWithFormat:@"w%d", gCounter];
        if (!gWindows[name]) return name;
    }
}

static NSArray<NSString *> *openWindows(int n, CGFloat w, CGFloat h) {
    NSMutableArray *names = [NSMutableArray array];
    for (int i = 0; i < n; i++) {
        NSString *name = nextName();
        CGFloat off = 40.0 * ((gCounter - 1) % 8);
        LifeWindow *win = makeWindow(name, cocoaRect(gAtX + off, gAtY + off, w, h));
        [win makeKeyAndOrderFront:nil];
        [names addObject:name];
    }
    return names;
}

static void forget(LifeWindow *w) {
    if (!w.name) return;
    [gWindows removeObjectForKey:w.name];
    [gOrder removeObject:w.name];
}

static NSDictionary *describe(LifeWindow *w) {
    NSMutableArray *tabs = [NSMutableArray array];
    for (NSWindow *t in w.tabGroup.windows ?: @[]) {
        if ([t isKindOfClass:[LifeWindow class]]) [tabs addObject:((LifeWindow *)t).name ?: @"?"];
    }
    NSWindowTabGroup *group = w.tabGroup;
    BOOL selected = group ? group.selectedWindow == w : w.isVisible;
    return @{
        @"name" : w.name ?: @"?",
        @"title" : w.title ?: @"",
        @"number" : @(w.windowNumber),
        @"visible" : @(w.isVisible),
        @"on_active_space" : @(w.isOnActiveSpace),
        @"frame" : topLeft(w.frame),
        @"ax_dead" : @(w.axDead),
        @"ax_hidden" : @(w.axHidden),
        @"tabs" : tabs.count > 1 ? tabs : @[],
        @"selected" : @(selected),
        @"key" : @(w.isKeyWindow),
        @"main" : @(w.isMainWindow),
    };
}

// The window server's record of windows, whatever their state. Asked of the
// full list: asked for one window alone (IncludingWindow), the server
// answers only for windows on screen, and an ordered-out window read as gone.
static NSDictionary *describeServerWindow(NSDictionary *d) {
    CGRect b = CGRectZero;
    CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)d[(id)kCGWindowBounds], &b);
    return @{
        @"number" : d[(id)kCGWindowNumber] ?: @0,
        @"exists" : @YES,
        @"onscreen" : @([d[(id)kCGWindowIsOnscreen] boolValue]),
        @"layer" : d[(id)kCGWindowLayer] ?: @0,
        @"pid" : d[(id)kCGWindowOwnerPID] ?: @0,
        @"alpha" : d[(id)kCGWindowAlpha] ?: @1,
        @"frame" : @[ @(round(b.origin.x)), @(round(b.origin.y)), @(round(b.size.width)),
                      @(round(b.size.height)) ],
    };
}

static NSArray *serverWindows(BOOL (^keep)(NSDictionary *)) {
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionAll, kCGNullWindowID);
    NSMutableArray *out = [NSMutableArray array];
    for (NSDictionary *d in (__bridge NSArray *)list) {
        if (keep(d)) [out addObject:describeServerWindow(d)];
    }
    if (list) CFRelease(list);
    return out;
}

static NSArray *wsinfo(NSArray<NSNumber *> *numbers) {
    NSSet *want = [NSSet setWithArray:numbers];
    NSArray *found = serverWindows(^BOOL(NSDictionary *d) {
        return [want containsObject:@([d[(id)kCGWindowNumber] unsignedIntValue])];
    });
    NSMutableArray *out = [NSMutableArray array];
    for (NSNumber *n in numbers) {
        NSDictionary *hit = nil;
        for (NSDictionary *d in found) {
            if ([d[@"number"] unsignedIntValue] == n.unsignedIntValue) hit = d;
        }
        [out addObject:hit ?: @{@"number" : n, @"exists" : @NO}];
    }
    return out;
}

static NSArray *wslist(pid_t pid) {
    return serverWindows(^BOOL(NSDictionary *d) { return [d[(id)kCGWindowOwnerPID] intValue] == pid; });
}

// Ordering a window at the window server without AppKit knowing needs
// SkyLight; it is looked up at run time, so a renamed symbol costs one
// command and not the build.
static int orderServerWindow(uint32_t number, int mode) {
    void *sky = dlopen("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", RTLD_LAZY);
    int (*mainConnection)(void) = sky ? dlsym(sky, "SLSMainConnectionID") : NULL;
    if (!mainConnection) mainConnection = dlsym(RTLD_DEFAULT, "CGSMainConnectionID");
    int (*order)(int, uint32_t, int, uint32_t) = sky ? dlsym(sky, "SLSOrderWindow") : NULL;
    if (!order) order = dlsym(RTLD_DEFAULT, "CGSOrderWindow");
    if (!mainConnection || !order) return -1;
    return order(mainConnection(), number, mode, 0);
}

// AppKit's own teardown of a window's window-server window, the one close
// and one-shot windows go through. Setting oneShot does not reach it on
// macOS 27, and releasing the window from outside leaves AppKit's reference
// holding it, so this asks AppKit directly.
static NSString *terminateServerWindow(NSWindow *w) {
    for (NSString *name in @[ @"_termWindowIfOwner", @"_termWindow" ]) {
        SEL sel = NSSelectorFromString(name);
        if ([w respondsToSelector:sel]) {
            ((void (*)(id, SEL))[w methodForSelector:sel])(w, sel);
            return name;
        }
    }
    return nil;
}

static void activate(void) { [NSApp activateIgnoringOtherApps:YES]; }

// ------------------------------------------------------------- relaunch

static void stopServing(void) {
    if (gListenSource) {
        dispatch_source_cancel(gListenSource);
        gListenSource = nil;
    }
    if (gListenFd >= 0) {
        close(gListenFd);
        gListenFd = -1;
    }
    if (gSockPath) unlink(gSockPath.UTF8String);
}

// Like an updater's relaunch helper: the new process waits for this one to be
// gone, so rift sees an exit and then a stranger under a new pid, in that
// order. CLOEXEC_DEFAULT keeps the socket and the harness's pipes out of it.
static BOOL relaunch(int stallMs, int windows) {
    char exe[PATH_MAX];
    uint32_t size = sizeof exe;
    if (_NSGetExecutablePath(exe, &size) != 0) return NO;
    NSArray<NSString *> *args = @[
        @(exe), @"--sock", gSockPath, @"--generation", [@(gGeneration + 1) stringValue],
        @"--windows", [@(windows) stringValue], @"--wait-pid", [@(getpid()) stringValue],
        @"--at", [@(gAtX) stringValue], [@(gAtY) stringValue],
        @"--size", [@(gW) stringValue], [@(gH) stringValue],
        @"--stall-ms", [@(stallMs) stringValue], @"--log", gLogPath
    ];
    char **argv = calloc(args.count + 1, sizeof(char *));
    for (NSUInteger i = 0; i < args.count; i++) argv[i] = strdup(args[i].UTF8String);
    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_addopen(&actions, 1, gLogPath.UTF8String, O_WRONLY | O_CREAT | O_APPEND, 0644);
    posix_spawn_file_actions_adddup2(&actions, 1, 2);
    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_CLOEXEC_DEFAULT);
    stopServing();
    pid_t child = 0;
    int rc = posix_spawn(&child, exe, &actions, &attr, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    posix_spawnattr_destroy(&attr);
    NSLog(@"lifeapp g%d: relaunch -> pid %d (rc %d)", gGeneration, child, rc);
    return rc == 0;
}

// ------------------------------------------------------------- commands

typedef void (^After)(void);

static NSDictionary *fail(NSString *why) { return @{@"ok" : @NO, @"error" : why}; }

static NSDictionary *handle(NSArray<NSString *> *argv, After *after) {
    NSString *verb = argv.firstObject ?: @"";
    LifeWindow *w = argv.count > 1 ? gWindows[argv[1]] : nil;
    BOOL needsWindow = [@[ @"close", @"orderout", @"orderin", @"front", @"axkill", @"axrevive",
                           @"axclose", @"axhide", @"axshow", @"wsorder", @"wsterm", @"retitle",
                           @"tab", @"select", @"moveout", @"merge" ] containsObject:verb];
    if (needsWindow && !w) return fail([NSString stringWithFormat:@"no window %@", argv.count > 1 ? argv[1] : @"(none)"]);

    if ([verb isEqualToString:@"ping"]) {
        return @{@"ok" : @YES, @"pid" : @(getpid()), @"generation" : @(gGeneration),
                 @"windows" : @(gWindows.count)};
    }
    if ([verb isEqualToString:@"open"]) {
        int n = argv.count > 1 ? argv[1].intValue : 1;
        CGFloat ww = argv.count > 3 ? argv[2].doubleValue : gW;
        CGFloat hh = argv.count > 3 ? argv[3].doubleValue : gH;
        NSArray *names = openWindows(MAX(n, 1), ww, hh);
        activate();
        NSMutableArray *out = [NSMutableArray array];
        for (NSString *name in names) [out addObject:describe(gWindows[name])];
        return @{@"ok" : @YES, @"opened" : out};
    }
    if ([verb isEqualToString:@"close"]) {
        NSString *name = w.name;
        [w close];
        forget(w);
        return @{@"ok" : @YES, @"closed" : name};
    }
    if ([verb isEqualToString:@"orderout"]) {
        [w orderOut:nil];
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"orderin"]) {
        [w orderFront:nil];
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"front"]) {
        activate();
        // A window whose window-server window was torn down (wsterm) is still
        // "visible" to AppKit, and ordering it front again does not make a
        // new one; ordering it out first does.
        if (w.windowNumber <= 0) [w orderOut:nil];
        [w makeKeyAndOrderFront:nil];
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"axkill"]) {
        // Posted while the window is still an element, so it is delivered to
        // the observers registered on it; listing stops in the same turn,
        // before anyone can ask again.
        NSAccessibilityPostNotification(w, NSAccessibilityUIElementDestroyedNotification);
        w.axDead = YES;
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"axrevive"]) {
        w.axDead = NO;
        NSAccessibilityPostNotification(w, NSAccessibilityWindowCreatedNotification);
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"axclose"]) {
        int ms = argv.count > 2 ? argv[2].intValue : 235;
        double linger = argv.count > 3 ? argv[3].doubleValue : 57.0;
        NSAccessibilityPostNotification(w, NSAccessibilityUIElementDestroyedNotification);
        w.axDead = YES;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)ms * NSEC_PER_MSEC),
                       dispatch_get_main_queue(), ^{
                           [w orderOut:nil];
                       });
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(linger * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
                           if (gWindows[w.name] == w) {
                               [w close];
                               forget(w);
                           }
                       });
        return @{@"ok" : @YES, @"window" : describe(w), @"order_out_ms" : @(ms), @"close_after_s" : @(linger)};
    }
    if ([verb isEqualToString:@"axhide"]) {
        w.axHidden = YES;
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"axshow"]) {
        w.axHidden = NO;
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"wsorder"]) {
        BOOL out = argv.count > 2 && [argv[2] isEqualToString:@"out"];
        int rc = orderServerWindow((uint32_t)w.windowNumber, out ? 0 : 1);
        return @{@"ok" : @(rc == 0), @"rc" : @(rc), @"window" : describe(w),
                 @"server" : wsinfo(@[ @(w.windowNumber) ]).firstObject};
    }
    if ([verb isEqualToString:@"wsterm"]) {
        NSInteger before = w.windowNumber;
        NSString *how = terminateServerWindow(w);
        return @{@"ok" : @(how != nil), @"how" : how ?: @"no teardown selector",
                 @"number_before" : @(before), @"window" : describe(w),
                 @"server" : wsinfo(@[ @(before) ]).firstObject};
    }
    if ([verb isEqualToString:@"retitle"]) {
        NSArray *rest = [argv subarrayWithRange:NSMakeRange(2, argv.count > 2 ? argv.count - 2 : 0)];
        w.title = rest.count ? [rest componentsJoinedByString:@" "] : @"";
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"tab"]) {
        if (argv.count < 3) return fail(@"tab NAME NEW [select] [MIN_HEIGHT]");
        if (gWindows[argv[2]]) return fail(@"that name is taken");
        LifeWindow *tab = makeWindow(argv[2], w.frame);
        // A content height the slot cannot hold once the tab bar is added:
        // what Finder's and Terminal's own minimums do in a short tile.
        if (argv.count > 4) tab.contentMinSize = NSMakeSize(120, argv[4].doubleValue);
        [w addTabbedWindow:tab ordered:NSWindowAbove];
        if (argv.count > 3 && [argv[3] isEqualToString:@"select"]) {
            tab.tabGroup.selectedWindow = tab;
            [tab makeKeyAndOrderFront:nil];
        }
        return @{@"ok" : @YES, @"window" : describe(tab)};
    }
    if ([verb isEqualToString:@"select"]) {
        if (w.tabGroup) w.tabGroup.selectedWindow = w;
        [w makeKeyAndOrderFront:nil];
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"moveout"]) {
        [w moveTabToNewWindow:nil];
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"merge"]) {
        [w mergeAllWindows:nil];
        return @{@"ok" : @YES, @"window" : describe(w)};
    }
    if ([verb isEqualToString:@"hideapp"]) {
        [NSApp hide:nil];
        return @{@"ok" : @YES};
    }
    if ([verb isEqualToString:@"unhideapp"]) {
        [NSApp unhide:nil];
        return @{@"ok" : @YES};
    }
    if ([verb isEqualToString:@"relaunch"]) {
        int stall = argv.count > 1 ? argv[1].intValue : 0;
        int windows = argv.count > 2 ? argv[2].intValue : (int)MAX((NSUInteger)1, gWindows.count);
        if (!relaunch(stall, windows)) return fail(@"posix_spawn failed");
        *after = ^{ [NSApp terminate:nil]; };
        return @{@"ok" : @YES, @"old_pid" : @(getpid()), @"next_generation" : @(gGeneration + 1)};
    }
    if ([verb isEqualToString:@"wsinfo"]) {
        NSMutableArray *numbers = [NSMutableArray array];
        for (NSUInteger i = 1; i < argv.count; i++) [numbers addObject:@((uint32_t)argv[i].longLongValue)];
        return @{@"ok" : @YES, @"windows" : wsinfo(numbers)};
    }
    if ([verb isEqualToString:@"wslist"]) {
        pid_t pid = argv.count > 1 ? argv[1].intValue : getpid();
        return @{@"ok" : @YES, @"windows" : wslist(pid)};
    }
    if ([verb isEqualToString:@"state"]) {
        NSMutableArray *out = [NSMutableArray array];
        for (NSString *name in gOrder) [out addObject:describe(gWindows[name])];
        return @{@"ok" : @YES, @"pid" : @(getpid()), @"generation" : @(gGeneration),
                 @"active" : @(NSApp.isActive), @"hidden" : @(NSApp.isHidden), @"windows" : out};
    }
    if ([verb isEqualToString:@"quit"]) {
        *after = ^{ [NSApp terminate:nil]; };
        return @{@"ok" : @YES};
    }
    return fail([NSString stringWithFormat:@"unknown command %@", verb]);
}

// ------------------------------------------------------------- socket

static void serveOne(int fd) {
    struct timeval tv = {.tv_sec = 2, .tv_usec = 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    NSMutableData *buf = [NSMutableData data];
    char chunk[1024];
    for (;;) {
        ssize_t n = read(fd, chunk, sizeof chunk);
        if (n <= 0) break;
        [buf appendBytes:chunk length:(NSUInteger)n];
        if (memchr(chunk, '\n', (size_t)n)) break;
    }
    NSString *line = [[NSString alloc] initWithData:buf encoding:NSUTF8StringEncoding] ?: @"";
    line = [line stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
    NSMutableArray<NSString *> *argv = [NSMutableArray array];
    for (NSString *part in [line componentsSeparatedByString:@" "]) {
        if (part.length) [argv addObject:part];
    }
    After after = nil;
    NSDictionary *reply;
    @try {
        reply = handle(argv, &after);
    } @catch (NSException *e) {
        reply = fail([NSString stringWithFormat:@"%@: %@", e.name, e.reason]);
    }
    NSData *json = [NSJSONSerialization dataWithJSONObject:reply options:0 error:nil] ?: [NSData data];
    const char *bytes = json.bytes;
    size_t left = json.length;
    while (left > 0) {
        ssize_t n = write(fd, bytes, left);
        if (n <= 0) break;
        bytes += n;
        left -= (size_t)n;
    }
    write(fd, "\n", 1);
    close(fd);
    if (after) dispatch_async(dispatch_get_main_queue(), after);
}

static BOOL startServing(void) {
    unlink(gSockPath.UTF8String);
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return NO;
    struct sockaddr_un addr = {0};
    addr.sun_family = AF_UNIX;
    strlcpy(addr.sun_path, gSockPath.UTF8String, sizeof addr.sun_path);
    if (bind(fd, (struct sockaddr *)&addr, sizeof addr) != 0 || listen(fd, 16) != 0) {
        close(fd);
        return NO;
    }
    fcntl(fd, F_SETFL, O_NONBLOCK);
    gListenFd = fd;
    gListenSource = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)fd, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(gListenSource, ^{
        for (;;) {
            int c = accept(fd, NULL, NULL);
            if (c < 0) break;
            int flags = fcntl(c, F_GETFL);
            fcntl(c, F_SETFL, flags & ~O_NONBLOCK);
            serveOne(c);
        }
    });
    dispatch_resume(gListenSource);
    return YES;
}

// ------------------------------------------------------------- app

@interface Delegate : NSObject <NSApplicationDelegate>
@end

@implementation Delegate
- (void)applicationDidFinishLaunching:(NSNotification *)note {
    // A window closed from outside -- rift's `window close` presses its close
    // button -- is forgotten as one closed by command is, a turn later so the
    // close finishes on a window still referenced.
    [NSNotificationCenter.defaultCenter addObserverForName:NSWindowWillCloseNotification
                                                    object:nil
                                                     queue:nil
                                                usingBlock:^(NSNotification *n) {
                                                    LifeWindow *w = n.object;
                                                    if (![w isKindOfClass:[LifeWindow class]]) return;
                                                    dispatch_async(dispatch_get_main_queue(), ^{
                                                        if (gWindows[w.name] == w) forget(w);
                                                    });
                                                }];
    if (!startServing()) {
        NSLog(@"lifeapp g%d: cannot serve %@", gGeneration, gSockPath);
        exit(3);
    }
    if (gStartWindows > 0) {
        openWindows(gStartWindows, gW, gH);
        activate();
    }
    NSLog(@"lifeapp g%d: pid %d serving %@ with %lu window(s)", gGeneration, getpid(), gSockPath,
          (unsigned long)gWindows.count);
    // The stall comes after the windows are up, as with an app that draws a
    // window and then goes busy: the window server already lists them while
    // every accessibility call to this process times out.
    if (gStallMs > 0) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 50 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{
            NSLog(@"lifeapp g%d: stalling the main thread for %d ms", gGeneration, gStallMs);
            usleep((useconds_t)gStallMs * 1000);
            NSLog(@"lifeapp g%d: stall over", gGeneration);
        });
    }
}
// Like Spotify and Preview: no windows is not a reason to quit.
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)app { return NO; }
- (void)applicationWillTerminate:(NSNotification *)note { stopServing(); }
@end

static void waitForExit(pid_t pid) {
    for (int i = 0; i < 500; i++) {
        if (kill(pid, 0) != 0 && errno == ESRCH) return;
        usleep(20000);
    }
}

static void buildMenu(void) {
    NSMenu *bar = [NSMenu new];
    NSMenuItem *appItem = [NSMenuItem new];
    [bar addItem:appItem];
    NSMenu *appMenu = [NSMenu new];
    [appMenu addItemWithTitle:@"Quit lifeapp" action:@selector(terminate:) keyEquivalent:@"q"];
    appItem.submenu = appMenu;
    NSMenuItem *windowItem = [NSMenuItem new];
    [bar addItem:windowItem];
    NSMenu *windowMenu = [[NSMenu alloc] initWithTitle:@"Window"];
    windowItem.submenu = windowMenu;
    NSApp.mainMenu = bar;
    NSApp.windowsMenu = windowMenu;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        pid_t waitPid = 0;
        gSockPath = @"/tmp/lifeapp.sock";
        for (int i = 1; i < argc; i++) {
            NSString *a = @(argv[i]);
            BOOL more = i + 1 < argc;
            if ([a isEqualToString:@"--sock"] && more) gSockPath = @(argv[++i]);
            else if ([a isEqualToString:@"--log"] && more) gLogPath = @(argv[++i]);
            else if ([a isEqualToString:@"--generation"] && more) gGeneration = atoi(argv[++i]);
            else if ([a isEqualToString:@"--windows"] && more) gStartWindows = atoi(argv[++i]);
            else if ([a isEqualToString:@"--stall-ms"] && more) gStallMs = atoi(argv[++i]);
            else if ([a isEqualToString:@"--wait-pid"] && more) waitPid = atoi(argv[++i]);
            else if ([a isEqualToString:@"--at"] && i + 2 < argc) {
                gAtX = atof(argv[++i]);
                gAtY = atof(argv[++i]);
            } else if ([a isEqualToString:@"--size"] && i + 2 < argc) {
                gW = atof(argv[++i]);
                gH = atof(argv[++i]);
            }
        }
        if (waitPid > 0) waitForExit(waitPid);
        gWindows = [NSMutableDictionary dictionary];
        gOrder = [NSMutableArray array];
        signal(SIGPIPE, SIG_IGN);
        NSApplication *app = [LifeApplication sharedApplication];
        app.activationPolicy = NSApplicationActivationPolicyRegular;
        Delegate *delegate = [Delegate new];
        app.delegate = delegate;
        buildMenu();
        [app run];
    }
    return 0;
}
