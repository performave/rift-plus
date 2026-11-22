// probeapp -- a window built to misbehave in exactly one way at a time, for
// the pointer-resize harness.
//
// laggyapp (scripts/laggyapp.m) covers the slow app. Two behaviours behind the
// resize fixes need something it cannot do:
//
//   --refuse W H   refuse any frame narrower than W or shorter than H without
//                  telling the window server. laggyapp's minimum is declared
//                  (contentMinSize), the window server hands it to rift as the
//                  window's `min_size`, and rift never asks for less -- so the
//                  path that *learns* a minimum from an app answering a write
//                  with a bigger frame (`confirm_refusal`, memory
//                  refusal-needs-two-writes) is never reached by it. This
//                  declares nothing and snaps back instead, the way an app that
//                  enforces its own floor in its layout code does.
//   --child        put a borderless surface over the middle of the window,
//                  kept out of the accessibility tree, the way an Electron
//                  app's renderer surfaces are. A press on it lands on a
//                  window-server window rift does not track (DR-25).
//
// The harness compiles this inside the guest, into a directory of its own,
// whenever the source changes:
//
//   clang -fobjc-arc -framework Cocoa -o probeapp probeapp.m
//   probeapp [--refuse W H] [--child] [--title T]
#import <Cocoa/Cocoa.h>

static CGFloat gFloorW = 0, gFloorH = 0;

@interface RefusingWindow : NSWindow
@property(nonatomic) NSWindow *surface;
@end

@implementation RefusingWindow
// Cocoa's origin is the bottom-left, so growing a frame that came in too short
// while keeping its top edge where it was asked to be means moving the origin
// down by the difference. Keeping the top is what an app that refuses a height
// looks like from rift's top-left coordinates: the bottom edge stays put.
- (NSRect)floored:(NSRect)r {
    if (gFloorW > 0 && r.size.width < gFloorW) r.size.width = gFloorW;
    if (gFloorH > 0 && r.size.height < gFloorH) {
        r.origin.y -= gFloorH - r.size.height;
        r.size.height = gFloorH;
    }
    return r;
}
- (void)setFrame:(NSRect)r display:(BOOL)d {
    [super setFrame:[self floored:r] display:d];
}
- (void)setFrame:(NSRect)r display:(BOOL)d animate:(BOOL)a {
    [super setFrame:[self floored:r] display:d animate:a];
}
@end

// Not a window as far as accessibility is concerned: no AX element, never key,
// never main. The window server still has it, and it is on top of its parent,
// so the window under the pointer is this rather than anything rift knows.
@interface Surface : NSWindow
@end

@implementation Surface
- (BOOL)canBecomeKeyWindow { return NO; }
- (BOOL)canBecomeMainWindow { return NO; }
- (BOOL)isAccessibilityElement { return NO; }
- (BOOL)accessibilityIsIgnored { return YES; }
@end

@interface Probe : NSObject <NSApplicationDelegate, NSWindowDelegate>
@property(nonatomic) RefusingWindow *win;
@property(nonatomic) BOOL child;
@property(nonatomic, copy) NSString *title;
@end

@implementation Probe
- (void)placeSurface {
    if (!self.win.surface) return;
    NSRect f = self.win.frame;
    NSRect s = NSMakeRect(f.origin.x + f.size.width / 4, f.origin.y + f.size.height / 4,
                          f.size.width / 2, f.size.height / 2);
    [self.win.surface setFrame:s display:YES];
}

- (void)applicationDidFinishLaunching:(NSNotification *)n {
    self.win = [[RefusingWindow alloc]
        initWithContentRect:NSMakeRect(260, 240, 760, 520)
                  styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskResizable |
                            NSWindowStyleMaskClosable
                    backing:NSBackingStoreBuffered
                      defer:NO];
    self.win.title = self.title ?: @"probeapp";
    self.win.delegate = self;
    [self.win makeKeyAndOrderFront:nil];

    if (self.child) {
        Surface *s = [[Surface alloc] initWithContentRect:NSMakeRect(0, 0, 100, 100)
                                                styleMask:NSWindowStyleMaskBorderless
                                                  backing:NSBackingStoreBuffered
                                                    defer:NO];
        s.backgroundColor = [NSColor colorWithCalibratedRed:0.25 green:0.45 blue:0.85 alpha:1];
        s.ignoresMouseEvents = NO;
        s.hasShadow = NO;
        self.win.surface = s;
        [self.win addChildWindow:s ordered:NSWindowAbove];
        [self placeSurface];
    }
    [NSApp activateIgnoringOtherApps:YES];
}

// Whatever path a write takes into AppKit, a frame below the floor is put back
// once it lands. `setFrame:display:` catches the usual one; this catches the
// rest, at the cost of one frame at the refused size.
- (void)windowDidResize:(NSNotification *)n {
    NSRect f = self.win.frame;
    NSRect want = [self.win floored:f];
    if (!NSEqualRects(f, want)) [self.win setFrame:want display:YES];
    [self placeSurface];
}
- (void)windowDidMove:(NSNotification *)n { [self placeSurface]; }
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)s { return YES; }
@end

int main(int argc, const char **argv) {
    @autoreleasepool {
        Probe *probe = [Probe new];
        for (int i = 1; i < argc; i++) {
            if (!strcmp(argv[i], "--refuse") && i + 2 < argc) {
                gFloorW = atof(argv[i + 1]);
                gFloorH = atof(argv[i + 2]);
                i += 2;
            } else if (!strcmp(argv[i], "--child")) {
                probe.child = YES;
            } else if (!strcmp(argv[i], "--title") && i + 1 < argc) {
                probe.title = [NSString stringWithUTF8String:argv[++i]];
            }
        }
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        [app setDelegate:probe];
        [app run];
    }
    return 0;
}
