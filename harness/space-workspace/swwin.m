// swwin -- one plain window, titled and placed as asked, for the
// space-workspace harness.
//
//   clang -fobjc-arc -framework Cocoa -o swwin swwin.m
//   swwin <title> <x> <y> <w> <h>        top-left-origin global coordinates
//
// The other harnesses open TextEdit documents, and TextEdit brings its own
// state into every run: windows restored from an earlier one, a new document
// opening on whichever display holds TextEdit's key window, and an app record
// rift keeps after a `killall`. What this harness measures is which desktop
// and which workspace a window ends up on, so the window has to start exactly
// where it was put and owe nothing to a previous run. One process per window,
// with nothing to restore and nothing to save, gives that.
//
// The window is created on the display its frame lies on, which puts it on
// that display's shown desktop. It quits the way an app quits normally --
// through -[NSApplication terminate:] -- both when its window is closed (rift's
// `window close`) and on SIGTERM, so rift is told the app went away rather
// than finding a dead pid.
#import <Cocoa/Cocoa.h>
#include <signal.h>
#include <stdlib.h>

@interface SWDelegate : NSObject <NSApplicationDelegate>
@end

@implementation SWDelegate
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    return YES;
}
- (BOOL)applicationSupportsSecureRestorableState:(NSApplication *)app {
    return YES;
}
@end

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc < 6) {
            fprintf(stderr, "usage: swwin <title> <x> <y> <w> <h>\n");
            return 2;
        }
        NSApplication *app = NSApplication.sharedApplication;
        app.activationPolicy = NSApplicationActivationPolicyRegular;
        SWDelegate *delegate = [SWDelegate new];
        app.delegate = delegate;

        CGFloat x = atof(argv[2]), y = atof(argv[3]), w = atof(argv[4]), h = atof(argv[5]);
        // Cocoa's origin is the bottom-left of the primary display.
        CGFloat primary = NSScreen.screens.firstObject.frame.size.height;
        NSRect frame = NSMakeRect(x, primary - y - h, w, h);
        NSWindow *window = [[NSWindow alloc]
            initWithContentRect:frame
                      styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable
                                | NSWindowStyleMaskResizable | NSWindowStyleMaskMiniaturizable
                        backing:NSBackingStoreBuffered
                          defer:NO];
        window.title = [NSString stringWithUTF8String:argv[1]];
        window.releasedWhenClosed = NO;
        window.restorable = NO;
        [window setFrame:frame display:YES];
        [window makeKeyAndOrderFront:nil];
        [app activateIgnoringOtherApps:YES];

        signal(SIGTERM, SIG_IGN);
        dispatch_source_t term =
            dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(term, ^{ [NSApp terminate:nil]; });
        dispatch_resume(term);

        [app run];
    }
    return 0;
}
