// fakedock -- a third-party dock for rift's `external_docks` to find, and plain
// windows for rift to tile around it.
//
// macOS lets no app reserve screen space: `visibleFrame` makes room for Apple's
// Dock and the menu bar and nothing else. rift keeps room itself for the docks
// of the apps named in `settings.layout.external_docks` (src/sys/external_dock.rs,
// docs/external-docks.md). That was built against DockDoor Pro, which the guest
// does not have, so this stands in for it with the shape rift measures: a
// borderless panel above the normal window level, flush against one edge of a
// display, whose Accessibility tree is a hosting view the size of the window, a
// bar set in from the edge, and icons inside the bar. The window is much thicker
// than the bar, as DockDoor Pro's is, because rift reserves the bar and not the
// window, and a fake whose window was the bar would pass a build that measured
// the wrong thing.
//
// rift matches the dock app by bundle identifier, which a bare executable does
// not have. The Info.plist is embedded in the binary's __TEXT,__info_plist
// section below, where CFBundle looks for one, so the single clang line is the
// whole build. Build it in the guest, never over an existing helper:
//
//   clang -fobjc-arc -framework Cocoa -o ~/rift-harness/bin/fakedock fakedock.m
//
//   fakedock bundle-id               print the identifier rift will see
//   fakedock dock [options]          show a dock; commands on stdin
//   fakedock tiles x,y,w,h ...       titled windows at those global frames
//
// Both modes read one command per line on stdin and answer each with one line,
// `ok {json}` or `err <why>`, once AppKit has applied it, so the harness knows
// when a change happened rather than guessing. End of input quits: a harness
// that dies takes its fake dock with it, instead of leaving a window flush to
// an edge for the next harness to tile around.
//
// Geometry is in points, and frames are top-left-origin global coordinates,
// the space rift and the window server use.
//
// Dock options:
//   --edge left|right|top|bottom   the edge it lies against (left)
//   --display N                    CGDirectDisplayID (the main display)
//   --offset P                     the window's distance from the edge (0); a
//                                  dock at the top sits under the menu bar, so
//                                  pass the menu bar's height
//   --window P                     window thickness (180)
//   --bar P                        bar thickness (48)
//   --inset P                      the bar's distance from the edge (4)
//   --length F                     window length, as a share of the edge (0.8)
//   --level N                      window level (20, kCGDockWindowLevel)
// Dock commands: show, hide, bar P, window P, inset P, edge E [display [offset]],
//   label on|off, slide out|in [silent], state, quit.
// Tiles commands: open x,y,w,h, close WSID, list, quit.

#import <Cocoa/Cocoa.h>

// The plist CFBundle reads for an executable that is not inside a bundle. No
// LSUIElement: the tiles must start as a regular app for rift to manage them,
// and the dock turns itself into an accessory app the way DockDoor Pro is one.
// Sized to leave out the string's terminating NUL, which is not XML.
#define INFO_PLIST                                                                     \
    "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"                                     \
    "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" "                          \
    "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n"                            \
    "<plist version=\"1.0\"><dict>\n"                                                  \
    "<key>CFBundleIdentifier</key><string>dev.rift-harness.fakedock</string>\n"        \
    "<key>CFBundleName</key><string>fakedock</string>\n"                               \
    "<key>CFBundleExecutable</key><string>fakedock</string>\n"                         \
    "<key>CFBundlePackageType</key><string>APPL</string>\n"                            \
    "<key>CFBundleShortVersionString</key><string>1</string>\n"                        \
    "</dict></plist>\n"
__attribute__((used, section("__TEXT,__info_plist")))
static const char info_plist[sizeof(INFO_PLIST) - 1] = INFO_PLIST;

// ------------------------------------------------------------------ plumbing

static NSString *json(id object) {
    NSData *data = [NSJSONSerialization dataWithJSONObject:object options:0 error:nil];
    return data ? [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] : @"{}";
}

static void reply(NSString *line) {
    printf("%s\n", line.UTF8String);
    fflush(stdout);
}

static NSArray *rectArray(CGRect r) {
    return @[ @(r.origin.x), @(r.origin.y), @(r.size.width), @(r.size.height) ];
}

// Cocoa's origin is the bottom-left of the primary display, y up; window
// frames everywhere else in rift run y down from its top-left.
static NSRect toCocoa(CGRect r) {
    CGFloat primary = NSScreen.screens.firstObject.frame.size.height;
    return NSMakeRect(r.origin.x, primary - r.origin.y - r.size.height, r.size.width,
                      r.size.height);
}

static BOOL parseRect(NSString *spec, CGRect *out) {
    NSArray<NSString *> *parts = [spec componentsSeparatedByString:@","];
    if (parts.count != 4) return NO;
    *out = CGRectMake(parts[0].doubleValue, parts[1].doubleValue, parts[2].doubleValue,
                      parts[3].doubleValue);
    return out->size.width > 0 && out->size.height > 0;
}

// One command per line, each run on the main thread so it lands between
// AppKit's own work, and the answer printed only once it has been applied.
static void readCommands(void (^handle)(NSArray<NSString *> *words)) {
    [NSThread detachNewThreadWithBlock:^{
        char buf[1024];
        while (fgets(buf, sizeof buf, stdin)) {
            NSString *line = [[NSString stringWithUTF8String:buf]
                stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
            if (!line.length) continue;
            NSArray *words = [line componentsSeparatedByCharactersInSet:
                                       NSCharacterSet.whitespaceCharacterSet];
            dispatch_sync(dispatch_get_main_queue(), ^{ handle(words); });
        }
        // Whoever started us is gone.
        dispatch_async(dispatch_get_main_queue(), ^{ [NSApp terminate:nil]; });
    }];
}

// ---------------------------------------------------------------------- dock

typedef enum { EdgeLeft, EdgeRight, EdgeTop, EdgeBottom } Edge;

static BOOL parseEdge(NSString *name, Edge *out) {
    NSDictionary *names = @{ @"left" : @(EdgeLeft), @"right" : @(EdgeRight),
                             @"top" : @(EdgeTop), @"bottom" : @(EdgeBottom) };
    NSNumber *edge = names[name.lowercaseString];
    if (!edge) return NO;
    *out = (Edge)edge.intValue;
    return YES;
}

static NSString *edgeName(Edge edge) {
    return @[ @"left", @"right", @"top", @"bottom" ][edge];
}

// A dock never takes focus, so nothing rift does about focus can land on it.
@interface DockPanel : NSPanel
@end
@implementation DockPanel
- (BOOL)canBecomeKeyWindow { return NO; }
- (BOOL)canBecomeMainWindow { return NO; }
// Not a standard window, whatever AppKit would call a borderless panel, so a
// window manager has no reason to take it for one to tile.
- (NSString *)accessibilitySubrole { return NSAccessibilityFloatingWindowSubrole; }
@end

// A view Accessibility reports, with a frame, the way DockDoor Pro's SwiftUI
// groups and images are. A plain NSView is ignored by Accessibility and its
// children promoted, which would flatten the tree rift walks three levels into.
@interface Element : NSView
@property(copy) NSString *axRole;
@property(strong) NSColor *fill;
@end
@implementation Element
- (BOOL)isFlipped { return YES; }
- (BOOL)isAccessibilityElement { return YES; }
- (NSString *)accessibilityRole { return self.axRole; }
- (void)drawRect:(NSRect)dirty {
    if (!self.fill) return;
    [self.fill setFill];
    NSRectFillUsingOperation(self.bounds, NSCompositingOperationSourceOver);
}
@end

static Element *element(NSString *role, NSColor *fill) {
    Element *e = [[Element alloc] initWithFrame:NSZeroRect];
    e.axRole = role;
    e.fill = fill;
    return e;
}

static struct {
    Edge edge;
    CGDirectDisplayID display;
    CGFloat offset, window, bar, inset, length;
    NSInteger level;
    BOOL visible, slid, label;
} dock = { EdgeLeft, 0, 0, 180, 48, 4, 0.8, 20, YES, NO, NO };

static DockPanel *panel;
static Element *host, *bar, *label;
static NSMutableArray<Element *> *icons;
static CGRect windowFrame, barFrame, labelFrame;

static void layoutDock(BOOL announce) {
    CGRect d = CGDisplayBounds(dock.display);
    BOOL vertical = dock.edge == EdgeLeft || dock.edge == EdgeRight;
    CGFloat len = round(dock.length * (vertical ? d.size.height : d.size.width));
    CGFloat t = dock.window;
    switch (dock.edge) {
    case EdgeLeft:
        windowFrame = CGRectMake(d.origin.x + dock.offset,
                                 d.origin.y + round((d.size.height - len) / 2), t, len);
        break;
    case EdgeRight:
        windowFrame = CGRectMake(d.origin.x + d.size.width - dock.offset - t,
                                 d.origin.y + round((d.size.height - len) / 2), t, len);
        break;
    case EdgeTop:
        windowFrame = CGRectMake(d.origin.x + round((d.size.width - len) / 2),
                                 d.origin.y + dock.offset, len, t);
        break;
    case EdgeBottom:
        windowFrame = CGRectMake(d.origin.x + round((d.size.width - len) / 2),
                                 d.origin.y + d.size.height - dock.offset - t, len, t);
        break;
    }
    [panel setFrame:toCocoa(windowFrame) display:YES];
    host.frame = NSMakeRect(0, 0, windowFrame.size.width, windowFrame.size.height);

    // The bar runs most of the window's length, set in from the screen edge;
    // the rest of the window is transparent room, as DockDoor Pro's is.
    CGFloat barLen = round(len * 0.85), lead = round((len - barLen) / 2);
    CGFloat near = dock.inset, far = t - dock.inset - dock.bar;
    // Slid out: the bar leaves its window over the screen edge, which is how a
    // dock that hides by animation looks from outside -- the window stays put.
    CGFloat away = dock.bar + 50;
    switch (dock.edge) {
    case EdgeLeft:
        barFrame = CGRectMake(dock.slid ? -away : near, lead, dock.bar, barLen);
        labelFrame = CGRectMake(near + dock.bar, lead + 40, 100, 20);
        break;
    case EdgeRight:
        barFrame = CGRectMake(dock.slid ? t + 50 : far, lead, dock.bar, barLen);
        labelFrame = CGRectMake(far - 100, lead + 40, 100, 20);
        break;
    case EdgeTop:
        barFrame = CGRectMake(lead, dock.slid ? -away : near, barLen, dock.bar);
        labelFrame = CGRectMake(lead + 40, near + dock.bar, 20, 100);
        break;
    case EdgeBottom:
        barFrame = CGRectMake(lead, dock.slid ? t + 50 : far, barLen, dock.bar);
        labelFrame = CGRectMake(lead + 40, far - 100, 20, 100);
        break;
    }
    bar.frame = barFrame;
    CGFloat s = MAX(dock.bar - 8, 4);
    for (NSUInteger i = 0; i < icons.count; i++) {
        CGFloat along = 8 + i * (s + 8);
        icons[i].frame = vertical ? NSMakeRect(4, along, s, s) : NSMakeRect(along, 4, s, s);
    }
    if (dock.label && !label.superview) [host addSubview:label];
    if (!dock.label && label.superview) [label removeFromSuperview];
    label.frame = labelFrame;
    [host setNeedsDisplay:YES];
    // DockDoor Pro reports a layout change on every change of its content;
    // rift measures 200ms after the last one. `silent` leaves rift only its
    // two-second window-list poll, which cannot see content move.
    if (announce) {
        NSAccessibilityPostNotification(bar, NSAccessibilityLayoutChangedNotification);
        NSAccessibilityPostNotification(host, NSAccessibilityLayoutChangedNotification);
    }
}

static NSDictionary *dockState(void) {
    CGRect barGlobal = CGRectOffset(barFrame, windowFrame.origin.x, windowFrame.origin.y);
    CGRect labelGlobal = CGRectOffset(labelFrame, windowFrame.origin.x, windowFrame.origin.y);
    return @{
        @"pid" : @(getpid()),
        @"wsid" : @(panel.windowNumber),
        @"edge" : edgeName(dock.edge),
        @"display" : @(dock.display),
        @"display_bounds" : rectArray(CGDisplayBounds(dock.display)),
        @"window" : rectArray(windowFrame),
        @"bar" : rectArray(barGlobal),
        @"label" : dock.label ? rectArray(labelGlobal) : [NSNull null],
        @"visible" : @(panel.isVisible),
        @"slid" : @(dock.slid),
        @"level" : @(panel.level),
    };
}

static NSString *dockCommand(NSArray<NSString *> *w) {
    NSString *cmd = w[0];
    double arg = w.count > 1 ? w[1].doubleValue : 0;
    if ([cmd isEqual:@"show"]) {
        [panel orderFrontRegardless];
    } else if ([cmd isEqual:@"hide"]) {
        [panel orderOut:nil];
    } else if ([cmd isEqual:@"bar"] && arg > 0) {
        dock.bar = arg;
        layoutDock(YES);
    } else if ([cmd isEqual:@"window"] && arg > 0) {
        dock.window = arg;
        layoutDock(YES);
    } else if ([cmd isEqual:@"inset"] && w.count > 1) {
        dock.inset = arg;
        layoutDock(YES);
    } else if ([cmd isEqual:@"edge"] && w.count > 1) {
        if (!parseEdge(w[1], &dock.edge)) return @"err unknown edge";
        if (w.count > 2) dock.display = (CGDirectDisplayID)w[2].longLongValue;
        if (w.count > 3) dock.offset = w[3].doubleValue;
        layoutDock(YES);
    } else if ([cmd isEqual:@"label"] && w.count > 1) {
        dock.label = [w[1] isEqual:@"on"];
        layoutDock(YES);
    } else if ([cmd isEqual:@"slide"] && w.count > 1) {
        dock.slid = [w[1] isEqual:@"out"];
        layoutDock(!(w.count > 2 && [w[2] isEqual:@"silent"]));
    } else if ([cmd isEqual:@"quit"]) {
        reply([@"ok " stringByAppendingString:json(dockState())]);
        [NSApp terminate:nil];
        return nil;
    } else if (![cmd isEqual:@"state"]) {
        return [@"err unknown command " stringByAppendingString:cmd];
    }
    return [@"ok " stringByAppendingString:json(dockState())];
}

static int runDock(int argc, const char **argv) {
    dock.display = CGMainDisplayID();
    for (int i = 2; i + 1 < argc; i += 2) {
        NSString *key = @(argv[i]);
        NSString *value = @(argv[i + 1]);
        if ([key isEqual:@"--edge"]) {
            if (!parseEdge(value, &dock.edge)) { fprintf(stderr, "unknown edge\n"); return 2; }
        } else if ([key isEqual:@"--display"]) dock.display = (CGDirectDisplayID)value.longLongValue;
        else if ([key isEqual:@"--offset"]) dock.offset = value.doubleValue;
        else if ([key isEqual:@"--window"]) dock.window = value.doubleValue;
        else if ([key isEqual:@"--bar"]) dock.bar = value.doubleValue;
        else if ([key isEqual:@"--inset"]) dock.inset = value.doubleValue;
        else if ([key isEqual:@"--length"]) dock.length = value.doubleValue;
        else if ([key isEqual:@"--level"]) dock.level = value.integerValue;
        else { fprintf(stderr, "unknown option %s\n", argv[i]); return 2; }
    }
    NSApplication *app = NSApplication.sharedApplication;
    // An accessory app, as DockDoor Pro is: no Dock icon, no menu bar, and
    // nothing rift would ever adopt as an app with windows to tile.
    app.activationPolicy = NSApplicationActivationPolicyAccessory;

    panel = [[DockPanel alloc] initWithContentRect:NSMakeRect(0, 0, 100, 100)
                                         styleMask:NSWindowStyleMaskBorderless |
                                                   NSWindowStyleMaskNonactivatingPanel
                                           backing:NSBackingStoreBuffered
                                             defer:NO];
    panel.opaque = NO;
    panel.backgroundColor = NSColor.clearColor;
    panel.hasShadow = NO;
    panel.level = dock.level;
    panel.hidesOnDeactivate = NO;
    // On every desktop, the way a dock is, so a desktop switch elsewhere in a
    // run never takes it off screen behind the harness's back.
    panel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces |
                               NSWindowCollectionBehaviorStationary |
                               NSWindowCollectionBehaviorIgnoresCycle;
    host = element(NSAccessibilityGroupRole, nil);
    bar = element(NSAccessibilityGroupRole, [NSColor colorWithWhite:0.25 alpha:0.85]);
    label = element(NSAccessibilityStaticTextRole, [NSColor colorWithWhite:0.1 alpha:0.9]);
    icons = [NSMutableArray array];
    NSArray *colors = @[ NSColor.systemRedColor, NSColor.systemOrangeColor,
                         NSColor.systemYellowColor, NSColor.systemGreenColor,
                         NSColor.systemBlueColor, NSColor.systemPurpleColor ];
    for (NSColor *c in colors) {
        Element *icon = element(NSAccessibilityImageRole, c);
        [bar addSubview:icon];
        [icons addObject:icon];
    }
    [host addSubview:bar];
    panel.contentView = host;
    layoutDock(NO);
    [panel orderFrontRegardless];
    reply([@"ok " stringByAppendingString:json(dockState())]);
    readCommands(^(NSArray<NSString *> *words) {
        NSString *answer = dockCommand(words);
        if (answer) reply(answer);
    });
    [app run];
    return 0;
}

// --------------------------------------------------------------------- tiles

// Windows that resize to whatever they are given, so a tile's frame is the
// layout's and never an app minimum overflowing its slot.
static NSMutableArray<NSWindow *> *tiles;

static NSWindow *openTile(CGRect frame) {
    NSWindow *w = [[NSWindow alloc]
        initWithContentRect:NSMakeRect(0, 0, frame.size.width, frame.size.height)
                  styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                            NSWindowStyleMaskResizable | NSWindowStyleMaskMiniaturizable
                    backing:NSBackingStoreBuffered
                      defer:NO];
    w.releasedWhenClosed = NO;
    w.contentMinSize = NSMakeSize(40, 40);
    w.title = [NSString stringWithFormat:@"fakedock tile %lu", (unsigned long)tiles.count + 1];
    [w setFrame:toCocoa(frame) display:YES];
    [w makeKeyAndOrderFront:nil];
    [tiles addObject:w];
    return w;
}

static NSDictionary *tileState(NSWindow *w) {
    NSRect f = w.frame;
    CGFloat primary = NSScreen.screens.firstObject.frame.size.height;
    CGRect tl = CGRectMake(f.origin.x, primary - f.origin.y - f.size.height, f.size.width,
                           f.size.height);
    return @{ @"wsid" : @(w.windowNumber), @"title" : w.title, @"frame" : rectArray(tl),
              @"visible" : @(w.isVisible) };
}

static NSString *tilesState(void) {
    NSMutableArray *all = [NSMutableArray array];
    for (NSWindow *w in tiles) [all addObject:tileState(w)];
    return [@"ok " stringByAppendingString:json(@{ @"pid" : @(getpid()), @"windows" : all })];
}

static NSString *tilesCommand(NSArray<NSString *> *w) {
    NSString *cmd = w[0];
    CGRect frame;
    if ([cmd isEqual:@"open"] && w.count > 1 && parseRect(w[1], &frame)) {
        openTile(frame);
    } else if ([cmd isEqual:@"close"] && w.count > 1) {
        NSInteger wsid = w[1].integerValue;
        NSWindow *found = nil;
        for (NSWindow *t in tiles)
            if (t.windowNumber == wsid) found = t;
        if (!found) return @"err no such window";
        [found close];
        [tiles removeObject:found];
    } else if ([cmd isEqual:@"quit"]) {
        reply(tilesState());
        [NSApp terminate:nil];
        return nil;
    } else if (![cmd isEqual:@"list"]) {
        return [@"err unknown command " stringByAppendingString:cmd];
    }
    return tilesState();
}

@interface TilesDelegate : NSObject <NSApplicationDelegate>
@property(copy) NSArray<NSValue *> *frames;
@end
@implementation TilesDelegate
- (void)applicationDidFinishLaunching:(NSNotification *)n {
    for (NSValue *v in self.frames) openTile(v.rectValue);
    [NSApp activateIgnoringOtherApps:YES];
    reply(tilesState());
    readCommands(^(NSArray<NSString *> *words) {
        NSString *answer = tilesCommand(words);
        if (answer) reply(answer);
    });
}
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)s { return NO; }
@end

static int runTiles(int argc, const char **argv) {
    tiles = [NSMutableArray array];
    NSMutableArray *frames = [NSMutableArray array];
    for (int i = 2; i < argc; i++) {
        CGRect r;
        if (!parseRect(@(argv[i]), &r)) { fprintf(stderr, "bad frame %s\n", argv[i]); return 2; }
        [frames addObject:[NSValue valueWithRect:r]];
    }
    NSApplication *app = NSApplication.sharedApplication;
    app.activationPolicy = NSApplicationActivationPolicyRegular;
    TilesDelegate *delegate = [TilesDelegate new];
    delegate.frames = frames;
    app.delegate = delegate;
    [app run];
    return 0;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        const char *mode = argc > 1 ? argv[1] : "";
        if (!strcmp(mode, "bundle-id")) {
            NSString *id = NSBundle.mainBundle.bundleIdentifier;
            printf("%s\n", id ? id.UTF8String : "(none)");
            return id ? 0 : 1;
        }
        if (!strcmp(mode, "dock")) return runDock(argc, argv);
        if (!strcmp(mode, "tiles")) return runTiles(argc, argv);
        fprintf(stderr, "usage: fakedock bundle-id | dock [options] | tiles x,y,w,h ...\n");
        return 2;
    }
}
