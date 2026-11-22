// fsapp -- the windows fullscreen-slots tiles, minimises, hides and takes into
// native fullscreen.
//
// The harness first drove TextEdit and Safari, and the shared guest defeated
// it: other harnesses leave documents and Safari windows on hidden desktops
// and in fullscreen spaces, and macOS, activating an app, goes to wherever its
// other windows are. New documents opened on the probe display, on a hidden
// desktop, once inside somebody's fullscreen space, and keys posted to "the
// front window" went to the wrong one. This app is the harness's own: one
// regular app per instance, its windows created on the main display's current
// desktop, and every action aimed at one window by name, so nothing depends on
// which window macOS happens to bring forward.
//
//   clang -fobjc-arc -framework Cocoa -o fsapp fsapp.m
//   fsapp <control-dir> <name> <title>...
//
// The app polls <control-dir>/<name>.cmd every 50ms for "<seq> <verb>
// [<title>]" and acts once per new seq:
//
//   key T     activate, and make window T key and front
//   min T     miniaturize T, as Cmd+M does
//   unmin T   deminiaturize T, as clicking it in the Dock does
//   fs T      make T key and toggle its native fullscreen, as Ctrl-Cmd-F does
//   hide      hide the app, as Cmd+H does;  unhide: unhide and activate it
//   close T   close T;  quit: terminate;  state: just report
//
// After each command, and every half second, it writes <name>.state: its pid,
// whether it is hidden or active, and per window the title, the window server
// number, and whether it is miniaturized, visible, in fullscreen, key or on
// the active space, with its frame in the top-left-origin global coordinates
// rift and the window server use. The menus carry the same key equivalents
// (Cmd+H, Cmd+M, Ctrl-Cmd-F, Cmd+W, Cmd+Q), so posted keys work as well.
//
// It quits when its parent goes, so a harness that dies does not leave its
// windows behind on the guest.

#import <Cocoa/Cocoa.h>
#include <unistd.h>

static NSString *controlDir, *name;
static NSMutableDictionary<NSString *, NSWindow *> *windows;
static NSMutableArray<NSString *> *order;
static long lastSeq = -1;
static pid_t parent;

static NSArray *frameOf(NSWindow *w) {
    // Cocoa's origin is the bottom-left of the primary display.
    CGFloat primary = NSScreen.screens.firstObject.frame.size.height;
    NSRect f = w.frame;
    return @[ @(lround(f.origin.x)), @(lround(primary - f.origin.y - f.size.height)),
              @(lround(f.size.width)), @(lround(f.size.height)) ];
}

static void writeState(long seq) {
    NSMutableArray *list = [NSMutableArray array];
    for (NSString *title in order) {
        NSWindow *w = windows[title];
        if (!w) continue;
        [list addObject:@{
            @"title" : title,
            @"number" : @(w.windowNumber),
            @"mini" : @(w.isMiniaturized),
            @"visible" : @(w.isVisible),
            @"fullscreen" : @((w.styleMask & NSWindowStyleMaskFullScreen) != 0),
            @"key" : @(w.isKeyWindow),
            @"on_active_space" : @(w.isOnActiveSpace),
            @"frame" : frameOf(w),
        }];
    }
    NSDictionary *state = @{
        @"seq" : @(seq),
        @"pid" : @(getpid()),
        @"hidden" : @(NSApp.isHidden),
        @"active" : @(NSApp.isActive),
        @"windows" : list,
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:state options:0 error:nil];
    NSString *path = [controlDir stringByAppendingPathComponent:
                                     [name stringByAppendingString:@".state"]];
    [data writeToFile:path atomically:YES];
}

static void act(NSString *verb, NSString *title) {
    NSWindow *w = title.length ? windows[title] : nil;
    if ([verb isEqualToString:@"key"] && w) {
        [NSApp activateIgnoringOtherApps:YES];
        [w makeKeyAndOrderFront:nil];
    } else if ([verb isEqualToString:@"min"] && w) {
        [w miniaturize:nil];
    } else if ([verb isEqualToString:@"unmin"] && w) {
        [w deminiaturize:nil];
    } else if ([verb isEqualToString:@"fs"] && w) {
        [NSApp activateIgnoringOtherApps:YES];
        [w makeKeyAndOrderFront:nil];
        [w toggleFullScreen:nil];
    } else if ([verb isEqualToString:@"hide"]) {
        [NSApp hide:nil];
    } else if ([verb isEqualToString:@"unhide"]) {
        [NSApp unhide:nil];
        [NSApp activateIgnoringOtherApps:YES];
    } else if ([verb isEqualToString:@"close"] && w) {
        [w close];
        [windows removeObjectForKey:title];
    } else if ([verb isEqualToString:@"quit"]) {
        [NSApp terminate:nil];
    }
}

static void poll(void) {
    if (getppid() != parent) {
        [NSApp terminate:nil];
        return;
    }
    NSString *path = [controlDir stringByAppendingPathComponent:
                                     [name stringByAppendingString:@".cmd"]];
    NSString *text = [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:nil];
    if (!text.length) return;
    NSString *line = [[text componentsSeparatedByString:@"\n"] firstObject];
    NSArray<NSString *> *parts = [line componentsSeparatedByString:@" "];
    if (parts.count < 2) return;
    long seq = parts[0].longLongValue;
    if (seq <= lastSeq) return;
    lastSeq = seq;
    NSString *title = parts.count > 2
        ? [[parts subarrayWithRange:NSMakeRange(2, parts.count - 2)] componentsJoinedByString:@" "]
        : @"";
    act(parts[1], title);
    // State after the run loop has had a turn, so a miniaturize or a hide has
    // begun; the harness reads the window server for when it is done.
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 100 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{
        writeState(seq);
    });
}

static NSMenuItem *item(NSString *title, SEL action, NSString *key, NSEventModifierFlags mods) {
    NSMenuItem *i = [[NSMenuItem alloc] initWithTitle:title action:action keyEquivalent:key];
    i.keyEquivalentModifierMask = mods;
    return i;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc < 4) {
            fprintf(stderr, "usage: fsapp <control-dir> <name> <title>...\n");
            return 2;
        }
        controlDir = @(argv[1]);
        name = @(argv[2]);
        parent = getppid();
        NSApplication *app = NSApplication.sharedApplication;
        app.activationPolicy = NSApplicationActivationPolicyRegular;

        NSMenu *bar = [NSMenu new];
        NSMenuItem *appItem = [NSMenuItem new];
        NSMenu *appMenu = [NSMenu new];
        [appMenu addItem:item([@"Hide " stringByAppendingString:name], @selector(hide:), @"h",
                              NSEventModifierFlagCommand)];
        [appMenu addItem:item(@"Quit", @selector(terminate:), @"q", NSEventModifierFlagCommand)];
        appItem.submenu = appMenu;
        [bar addItem:appItem];
        NSMenuItem *winItem = [NSMenuItem new];
        NSMenu *winMenu = [[NSMenu alloc] initWithTitle:@"Window"];
        [winMenu addItem:item(@"Minimize", @selector(performMiniaturize:), @"m", NSEventModifierFlagCommand)];
        [winMenu addItem:item(@"Close", @selector(performClose:), @"w", NSEventModifierFlagCommand)];
        [winMenu addItem:item(@"Toggle Full Screen", @selector(toggleFullScreen:), @"f",
                              NSEventModifierFlagCommand | NSEventModifierFlagControl)];
        winItem.submenu = winMenu;
        [bar addItem:winItem];
        app.mainMenu = bar;

        windows = [NSMutableDictionary dictionary];
        order = [NSMutableArray array];
        // On the primary display, the one at the global origin: a window opens
        // on the current desktop of the display it is placed on.
        NSRect vf = NSScreen.screens.firstObject.visibleFrame;
        for (int i = 3; i < argc; i++) {
            NSString *title = @(argv[i]);
            int n = i - 3;
            NSRect r = NSMakeRect(vf.origin.x + 120 + 70 * n, vf.origin.y + vf.size.height - 420 - 50 * n,
                                  560, 380);
            NSWindow *w = [[NSWindow alloc]
                initWithContentRect:r
                          styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
                                    | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable
                            backing:NSBackingStoreBuffered
                              defer:NO];
            w.title = title;
            w.releasedWhenClosed = NO;
            w.minSize = NSMakeSize(120, 90);
            w.collectionBehavior = NSWindowCollectionBehaviorFullScreenPrimary;
            w.backgroundColor = [NSColor colorWithHue:(n * 0.21) saturation:0.35 brightness:0.92 alpha:1];
            NSTextField *label = [NSTextField labelWithString:title];
            label.font = [NSFont systemFontOfSize:28 weight:NSFontWeightSemibold];
            label.frame = NSMakeRect(24, 24, 400, 40);
            [w.contentView addSubview:label];
            [w makeKeyAndOrderFront:nil];
            windows[title] = w;
            [order addObject:title];
        }
        [app activateIgnoringOtherApps:YES];

        [NSTimer scheduledTimerWithTimeInterval:0.05 repeats:YES block:^(NSTimer *t) { poll(); }];
        [NSTimer scheduledTimerWithTimeInterval:0.5 repeats:YES block:^(NSTimer *t) { writeState(lastSeq); }];
        writeState(lastSeq);
        [app run];
    }
    return 0;
}
