// lowin -- one plain, named window for the layout-operation harness.
//
//   clang -fobjc-arc -framework Cocoa -o lowin lowin.m
//   lowin <title> [<min-width> <min-height>]
//
// laggyapp and hopapp give every instance the same title and, for laggyapp, a
// 300x200 floor, and the layout goldens need four windows that are told apart
// by name and resize freely: a slot squeezed below an app's floor overflows
// into its neighbour and reads exactly like a layout fault. So this asks for
// no minimum unless one is given, and nothing else of its own.
//
// SIGUSR1 orders the window out without closing it, which is what Spotify's
// and Preview's ghosts are: still known to the window server, no longer on
// screen. SIGUSR2 orders it back in. `restorable` is off so that a relaunch
// never brings back a window the harness did not ask for.
#import <Cocoa/Cocoa.h>
#include <signal.h>
#include <stdlib.h>

static NSWindow *window;

int main(int argc, const char **argv) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        app.activationPolicy = NSApplicationActivationPolicyRegular;
        NSString *title = argc > 1 ? [NSString stringWithUTF8String:argv[1]] : @"lowin";
        double minW = argc > 3 ? atof(argv[2]) : 0, minH = argc > 3 ? atof(argv[3]) : 0;
        window = [[NSWindow alloc]
            initWithContentRect:NSMakeRect(240, 240, 640, 420)
                      styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
                                | NSWindowStyleMaskResizable | NSWindowStyleMaskMiniaturizable
                        backing:NSBackingStoreBuffered
                          defer:NO];
        window.title = title;
        window.releasedWhenClosed = NO;
        window.restorable = NO;
        if (minW > 0 || minH > 0) window.contentMinSize = NSMakeSize(minW, minH);
        [window makeKeyAndOrderFront:nil];
        [app activateIgnoringOtherApps:YES];

        signal(SIGUSR1, SIG_IGN);
        signal(SIGUSR2, SIG_IGN);
        dispatch_source_t out = dispatch_source_create(
            DISPATCH_SOURCE_TYPE_SIGNAL, SIGUSR1, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(out, ^{ [window orderOut:nil]; });
        dispatch_resume(out);
        dispatch_source_t back = dispatch_source_create(
            DISPATCH_SOURCE_TYPE_SIGNAL, SIGUSR2, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(back, ^{ [window makeKeyAndOrderFront:nil]; });
        dispatch_resume(back);

        [app run];
    }
    return 0;
}
