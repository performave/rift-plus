// fw-probe -- the fast readings of the focus-warps harness, in the guest.
//
// The harness judges focus by what the system says, not by what rift
// believes, and polls it while focus settles, so the readings that need no
// grant are here, one process launch of a few milliseconds each: where the
// pointer is, which app the window server has in front, and what is on
// screen. The readings that need the Accessibility grant (the app's own
// focused window, the Dock's tiles) and every key or click the harness posts
// go through fw-ax.js under osascript, which the guest has granted; a binary
// built for this harness has no grant, so the AX API refuses it and
// CGEventPost drops its events silently.
//
//   clang -fobjc-arc -framework AppKit -o ~/rift-harness/bin/fw-probe fw-probe.m
//
//   fw-probe state           pointer, frontmost app, cursor visibility (JSON)
//   fw-probe windows [pid]   on-screen windows of every layer, front to back
#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>

static void emit(id obj) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:nil];
    fwrite(data.bytes, 1, data.length, stdout);
    fputc('\n', stdout);
}

static int cmd_state(void) {
    NSMutableDictionary *out = [NSMutableDictionary dictionary];
    CGEventRef e = CGEventCreate(NULL);
    CGPoint p = e ? CGEventGetLocation(e) : CGPointZero;
    if (e) CFRelease(e);
    out[@"pointer"] = @[ @(round(p.x * 10) / 10), @(round(p.y * 10) / 10) ];
    // Deprecated, and the only reading there is for mouse_hides_on_focus. It
    // may answer for this process's view of the cursor rather than the
    // screen's; the harness records it and guards nothing on it.
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    out[@"cursor_visible"] = @(CGCursorIsVisible() ? YES : NO);
#pragma clang diagnostic pop
    // A fresh process asks LaunchServices outright, so this is current even
    // without the run loop that keeps it updated in a long-lived one.
    NSRunningApplication *front = [[NSWorkspace sharedWorkspace] frontmostApplication];
    out[@"front"] = front ? @{
        @"pid" : @(front.processIdentifier),
        @"name" : front.localizedName ?: @"",
        @"bundle" : front.bundleIdentifier ?: @"",
    } : (id)[NSNull null];
    emit(out);
    return 0;
}

static int cmd_windows(pid_t only) {
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID);
    NSMutableArray *out = [NSMutableArray array];
    for (NSDictionary *w in (__bridge NSArray *)list) {
        pid_t pid = [w[(id)kCGWindowOwnerPID] intValue];
        if (only && pid != only) continue;
        CGRect b;
        if (!CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)w[(id)kCGWindowBounds], &b)) continue;
        [out addObject:@{
            @"wsid" : w[(id)kCGWindowNumber] ?: @0,
            @"pid" : @(pid),
            @"owner" : w[(id)kCGWindowOwnerName] ?: @"",
            @"name" : w[(id)kCGWindowName] ?: @"",
            @"layer" : w[(id)kCGWindowLayer] ?: @0,
            @"frame" : @[ @(round(b.origin.x)), @(round(b.origin.y)), @(round(b.size.width)), @(round(b.size.height)) ],
        }];
    }
    if (list) CFRelease(list);
    emit(out);
    return 0;
}

int main(int argc, const char *argv[]) { @autoreleasepool {
    const char *cmd = argc > 1 ? argv[1] : "";
    if (!strcmp(cmd, "state")) return cmd_state();
    if (!strcmp(cmd, "windows")) return cmd_windows(argc > 2 ? atoi(argv[2]) : 0);
    fprintf(stderr, "usage: fw-probe state | windows [pid]\n");
    return 1;
} }
