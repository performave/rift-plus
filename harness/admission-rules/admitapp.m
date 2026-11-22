// admitapp -- windows with chosen admission characteristics, for the
// admission-rules harness (harness/admission-rules/run.py).
//
// rift decides whether to manage a window from what the window looks like to
// Accessibility and to the window server: its AX role and subrole, whether it
// has a window-server parent, its layer, its level, whether it is sticky, and
// whether its app is a regular app at all. Real apps produce each of those
// shapes only by accident -- Lightroom's document window is an AXDialog,
// Premiere's is an AXLayoutArea -- so this makes them on purpose, one
// characteristic at a time, inside an app bundle whose identifier and name the
// harness chooses, so that app rules keyed on either can be tested too.
//
//   clang -fobjc-arc -framework Cocoa -o admitapp admitapp.m
//
//   admitapp run <spec.json>           an app whose windows the spec describes
//   admitapp run --title T [--subrole S] [--role R] [--level L] [--policy P]
//                                      the same for one window, from flags
//   admitapp bundle <dir.app> <bundle-id> <name>
//                                      assemble an .app around a copy of this
//                                      binary, so `app_id` and `app_name`
//                                      rules have something to match
//   admitapp list [pid ...]            the window server's list, one JSON
//                                      object per line (layer, alpha, bounds)
//   admitapp front                     the frontmost app, as JSON
//   admitapp screens                   every display's frame and visible frame,
//                                      and the Dock's orientation and autohide
//
// A running app takes commands from the file named by the spec's "commands"
// key on SIGUSR1, one per line:
//
//   front <tag>            activate and make that window key (a sheet's
//                          parent is fronted for it)
//   policy <regular|accessory|prohibited>
//   title <tag> <text>     retitle a window
//   close <tag>            order a window out and release it
//   status                 rewrite the status file
//   quit
//
// It reports itself in the spec's "status" file, rewritten whenever anything
// changes: its pid, bundle id, activation policy, and for every window its tag,
// window-server id, title, level, the layer the window server gives it, and
// the role and subrole it was asked to report. The harness maps rift's
// `window_server_id` onto tags through that file.
//
// Every window spec key (all optional but "tag"):
//
//   tag, title, class ("window" | "panel"), style (list of: titled, closable,
//   resizable, miniaturizable, borderless, utility, hud, nonactivating,
//   fullsize), frame [x, y, w, h] in the top-left-origin global coordinates
//   rift uses, level ("normal" | "floating" | "modal" | "status" | integer),
//   behavior (list of: canJoinAllSpaces, moveToActiveSpace, managed,
//   transient, stationary, ignoresCycle, participatesInCycle,
//   fullScreenAuxiliary), role, subrole, min_size [w, h], max_size [w, h],
//   parent (a tag) with attach ("sheet" | "child"), modal (run app-modal once
//   the rest are up), floating_panel, hides_on_deactivate, delay (seconds
//   before it is shown), retitle {"delay": s, "title": t}
//
// App keys: policy ("regular" | "accessory" | "prohibited"), policy_after
// {"delay": s, "policy": p}, activate (bool), status, commands, nonce.

#import <Cocoa/Cocoa.h>
#include <signal.h>
#include <sys/stat.h>

static NSDictionary *g_spec;
static NSMutableDictionary<NSString *, NSWindow *> *g_windows;
static NSMutableArray<NSString *> *g_order;
static NSMutableArray<NSDictionary *> *g_policy_history;
static NSMutableDictionary<NSString *, NSDictionary *> *g_window_specs;
static NSMutableArray<NSString *> *g_events;

// ------------------------------------------------------------ AX overrides
//
// AppKit answers Accessibility for a window from the NSWindow itself, so a
// subclass that answers role and subrole differently is, to every AX client
// including rift, a window of that role and subrole. Both the property
// accessors and the legacy attribute call are overridden: which of the two
// AppKit's AX bridge asks has changed between releases, and a window that
// answered only one would quietly report AXStandardWindow to the other and
// test nothing -- which is why the harness reads back, from rift's own flight
// recorder, the role and subrole rift actually saw.

#define ADMIT_AX_BODY                                                                    \
    -(NSString *)accessibilityRole {                                                     \
        return self.admitRole ?: [super accessibilityRole];                              \
    }                                                                                    \
    -(NSString *)accessibilitySubrole {                                                  \
        return self.admitSubrole ?: [super accessibilitySubrole];                        \
    }                                                                                    \
    -(id)accessibilityAttributeValue:(NSAccessibilityAttributeName)attribute {           \
        if (self.admitRole && [attribute isEqualToString:NSAccessibilityRoleAttribute])  \
            return self.admitRole;                                                       \
        if (self.admitSubrole &&                                                         \
            [attribute isEqualToString:NSAccessibilitySubroleAttribute])                 \
            return self.admitSubrole;                                                    \
        _Pragma("clang diagnostic push")                                                 \
        _Pragma("clang diagnostic ignored \"-Wdeprecated-declarations\"")               \
        return [super accessibilityAttributeValue:attribute];                            \
        _Pragma("clang diagnostic pop")                                                  \
    }                                                                                    \
    -(BOOL)canBecomeKeyWindow {                                                          \
        return self.admitCanKey || [super canBecomeKeyWindow];                           \
    }                                                                                    \
    -(BOOL)canBecomeMainWindow {                                                         \
        return (self.admitCanKey && !self.admitIsPanel) || [super canBecomeMainWindow];  \
    }

@interface AdmitWindow : NSWindow
@property(copy) NSString *admitRole;
@property(copy) NSString *admitSubrole;
@property BOOL admitCanKey;
@property BOOL admitIsPanel;
@end
@implementation AdmitWindow
ADMIT_AX_BODY
@end

@interface AdmitPanel : NSPanel
@property(copy) NSString *admitRole;
@property(copy) NSString *admitSubrole;
@property BOOL admitCanKey;
@property BOOL admitIsPanel;
@end
@implementation AdmitPanel
ADMIT_AX_BODY
@end

// ---------------------------------------------------------------- helpers

static NSString *str(id v) { return [v isKindOfClass:NSString.class] ? v : nil; }
static NSArray *arr(id v) { return [v isKindOfClass:NSArray.class] ? v : nil; }
static NSDictionary *dict(id v) { return [v isKindOfClass:NSDictionary.class] ? v : nil; }
static double num(id v, double fallback) {
    return [v respondsToSelector:@selector(doubleValue)] ? [v doubleValue] : fallback;
}
static double now_s(void) { return [NSDate date].timeIntervalSince1970; }

static void note(NSString *event) {
    [g_events addObject:[NSString stringWithFormat:@"%.3f %@", now_s(), event]];
}

static NSApplicationActivationPolicy policy_named(NSString *name) {
    if ([name isEqualToString:@"accessory"]) return NSApplicationActivationPolicyAccessory;
    if ([name isEqualToString:@"prohibited"]) return NSApplicationActivationPolicyProhibited;
    return NSApplicationActivationPolicyRegular;
}

static NSString *policy_name(NSApplicationActivationPolicy p) {
    switch (p) {
        case NSApplicationActivationPolicyRegular: return @"regular";
        case NSApplicationActivationPolicyAccessory: return @"accessory";
        case NSApplicationActivationPolicyProhibited: return @"prohibited";
    }
    return @"unknown";
}

static NSWindowLevel level_named(id v) {
    NSString *s = str(v);
    if (!s) return (NSWindowLevel)num(v, NSNormalWindowLevel);
    if ([s isEqualToString:@"floating"]) return NSFloatingWindowLevel;
    if ([s isEqualToString:@"modal"]) return NSModalPanelWindowLevel;
    if ([s isEqualToString:@"status"]) return NSStatusWindowLevel;
    if ([s isEqualToString:@"torn_off"]) return NSTornOffMenuWindowLevel;
    if ([s isEqualToString:@"popup"]) return NSPopUpMenuWindowLevel;
    return NSNormalWindowLevel;
}

static NSWindowStyleMask style_from(NSArray *names) {
    if (!names) {
        return NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable |
               NSWindowStyleMaskMiniaturizable;
    }
    NSWindowStyleMask m = 0;
    for (NSString *n in names) {
        if ([n isEqualToString:@"titled"]) m |= NSWindowStyleMaskTitled;
        else if ([n isEqualToString:@"closable"]) m |= NSWindowStyleMaskClosable;
        else if ([n isEqualToString:@"resizable"]) m |= NSWindowStyleMaskResizable;
        else if ([n isEqualToString:@"miniaturizable"]) m |= NSWindowStyleMaskMiniaturizable;
        else if ([n isEqualToString:@"borderless"]) m |= NSWindowStyleMaskBorderless;
        else if ([n isEqualToString:@"utility"]) m |= NSWindowStyleMaskUtilityWindow;
        else if ([n isEqualToString:@"hud"]) m |= NSWindowStyleMaskHUDWindow;
        else if ([n isEqualToString:@"nonactivating"]) m |= NSWindowStyleMaskNonactivatingPanel;
        else if ([n isEqualToString:@"fullsize"]) m |= NSWindowStyleMaskFullSizeContentView;
    }
    return m;
}

static NSWindowCollectionBehavior behavior_from(NSArray *names) {
    NSWindowCollectionBehavior b = NSWindowCollectionBehaviorDefault;
    for (NSString *n in names) {
        if ([n isEqualToString:@"canJoinAllSpaces"]) b |= NSWindowCollectionBehaviorCanJoinAllSpaces;
        else if ([n isEqualToString:@"moveToActiveSpace"]) b |= NSWindowCollectionBehaviorMoveToActiveSpace;
        else if ([n isEqualToString:@"managed"]) b |= NSWindowCollectionBehaviorManaged;
        else if ([n isEqualToString:@"transient"]) b |= NSWindowCollectionBehaviorTransient;
        else if ([n isEqualToString:@"stationary"]) b |= NSWindowCollectionBehaviorStationary;
        else if ([n isEqualToString:@"ignoresCycle"]) b |= NSWindowCollectionBehaviorIgnoresCycle;
        else if ([n isEqualToString:@"participatesInCycle"])
            b |= NSWindowCollectionBehaviorParticipatesInCycle;
        else if ([n isEqualToString:@"fullScreenAuxiliary"])
            b |= NSWindowCollectionBehaviorFullScreenAuxiliary;
    }
    return b;
}

// Cocoa's origin is the bottom-left of the primary display; rift and the
// window server use the top-left, y growing down.
static NSRect cocoa_rect(NSArray *frame) {
    CGFloat primary = NSScreen.screens.firstObject.frame.size.height;
    CGFloat x = num(frame[0], 200), y = num(frame[1], 200);
    CGFloat w = num(frame[2], 480), h = num(frame[3], 320);
    return NSMakeRect(x, primary - y - h, w, h);
}

static NSDictionary *cg_info(NSInteger wsid) {
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, (CGWindowID)wsid);
    NSDictionary *found = nil;
    for (NSDictionary *d in (__bridge NSArray *)list) {
        if ([d[(id)kCGWindowNumber] integerValue] == wsid) found = d;
    }
    if (list) CFRelease(list);
    return found;
}

// ----------------------------------------------------------------- status

static void write_status(void) {
    NSString *path = str(g_spec[@"status"]);
    if (!path) return;
    NSMutableArray *windows = [NSMutableArray array];
    for (NSString *tag in g_order) {
        NSWindow *w = g_windows[tag];
        if (!w) continue;
        NSDictionary *spec = g_window_specs[tag];
        NSDictionary *cg = cg_info(w.windowNumber);
        NSMutableDictionary *entry = [@{
            @"tag" : tag,
            @"wsid" : @(w.windowNumber),
            @"title" : w.title ?: @"",
            @"level" : @(w.level),
            @"behavior" : @(w.collectionBehavior),
            @"style" : @(w.styleMask),
            @"visible" : @(w.isVisible),
            @"key" : @(w.isKeyWindow),
            @"on_active_space" : @(w.isOnActiveSpace),
            @"is_sheet" : @(w.isSheet),
            @"class" : NSStringFromClass(w.class),
        } mutableCopy];
        if ([w respondsToSelector:@selector(admitRole)]) {
            id role = [(id)w admitRole], subrole = [(id)w admitSubrole];
            if (role) entry[@"role"] = role;
            if (subrole) entry[@"subrole"] = subrole;
        }
        NSWindow *parent = w.sheetParent ?: w.parentWindow;
        if (parent) entry[@"parent_wsid"] = @(parent.windowNumber);
        if (cg) {
            entry[@"layer"] = cg[(id)kCGWindowLayer] ?: @(-999);
            entry[@"alpha"] = cg[(id)kCGWindowAlpha] ?: @(-1);
            entry[@"onscreen"] = cg[(id)kCGWindowIsOnscreen] ?: @NO;
            NSDictionary *b = cg[(id)kCGWindowBounds];
            if (b) entry[@"bounds"] = @[ b[@"X"] ?: @0, b[@"Y"] ?: @0, b[@"Width"] ?: @0, b[@"Height"] ?: @0 ];
        }
        if (spec[@"min_size"]) entry[@"min_size"] = spec[@"min_size"];
        [windows addObject:entry];
    }
    NSDictionary *status = @{
        @"pid" : @(getpid()),
        @"bundle_id" : NSBundle.mainBundle.bundleIdentifier ?: [NSNull null],
        @"name" : NSRunningApplication.currentApplication.localizedName ?: [NSNull null],
        @"path" : NSBundle.mainBundle.bundlePath ?: [NSNull null],
        @"policy" : policy_name(NSApp.activationPolicy),
        @"policy_history" : g_policy_history,
        @"active" : @(NSApp.isActive),
        @"windows" : windows,
        @"events" : g_events,
        @"nonce" : g_spec[@"nonce"] ?: [NSNull null],
        @"written_at" : @(now_s()),
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:status
                                                   options:NSJSONWritingPrettyPrinted
                                                     error:nil];
    // Through a sibling and a rename, so the harness never reads half a file.
    NSString *tmp = [path stringByAppendingString:@".tmp"];
    [data writeToFile:tmp atomically:NO];
    rename(tmp.fileSystemRepresentation, path.fileSystemRepresentation);
}

static void set_policy(NSString *name) {
    NSApplicationActivationPolicy p = policy_named(name);
    BOOL ok = [NSApp setActivationPolicy:p];
    [g_policy_history addObject:@{
        @"at" : @(now_s()),
        @"asked" : name,
        @"ok" : @(ok),
        @"now" : policy_name(NSApp.activationPolicy)
    }];
    note([NSString stringWithFormat:@"policy %@ -> %@", name, policy_name(NSApp.activationPolicy)]);
}

static void activate_app(void) {
    _Pragma("clang diagnostic push");
    _Pragma("clang diagnostic ignored \"-Wdeprecated-declarations\"");
    [NSApp activateIgnoringOtherApps:YES];
    _Pragma("clang diagnostic pop");
}

// --------------------------------------------------------------- windows

static NSWindow *make_window(NSDictionary *spec) {
    NSString *tag = str(spec[@"tag"]) ?: [NSString stringWithFormat:@"w%lu", (unsigned long)g_order.count];
    BOOL panel = [str(spec[@"class"]) isEqualToString:@"panel"];
    NSWindowStyleMask style = style_from(arr(spec[@"style"]));
    NSArray *frame = arr(spec[@"frame"]) ?: @[ @200, @200, @480, @320 ];
    NSRect rect = cocoa_rect(frame);
    NSWindow *w;
    if (panel) {
        AdmitPanel *p = [[AdmitPanel alloc] initWithContentRect:rect
                                                      styleMask:style
                                                        backing:NSBackingStoreBuffered
                                                          defer:NO];
        p.admitRole = str(spec[@"role"]);
        p.admitSubrole = str(spec[@"subrole"]);
        p.admitCanKey = YES;
        p.admitIsPanel = YES;
        // A panel hides while its app is inactive by default, and a hidden
        // window is not a window rift will register. The harness tests the
        // other characteristics, so keep it up unless asked otherwise.
        p.hidesOnDeactivate = [spec[@"hides_on_deactivate"] boolValue];
        if (spec[@"floating_panel"]) p.floatingPanel = [spec[@"floating_panel"] boolValue];
        w = p;
    } else {
        AdmitWindow *aw = [[AdmitWindow alloc] initWithContentRect:rect
                                                         styleMask:style
                                                           backing:NSBackingStoreBuffered
                                                             defer:NO];
        aw.admitRole = str(spec[@"role"]);
        aw.admitSubrole = str(spec[@"subrole"]);
        // A borderless window cannot become key by default, which would
        // leave nothing for a focus command to land on.
        aw.admitCanKey = YES;
        w = aw;
    }
    w.releasedWhenClosed = NO;
    w.title = str(spec[@"title"]) ?: tag;
    if (spec[@"level"]) w.level = level_named(spec[@"level"]);
    if (spec[@"behavior"]) w.collectionBehavior = behavior_from(arr(spec[@"behavior"]));
    NSArray *min = arr(spec[@"min_size"]);
    if (min.count == 2) w.contentMinSize = NSMakeSize(num(min[0], 0), num(min[1], 0));
    NSArray *max = arr(spec[@"max_size"]);
    if (max.count == 2) w.contentMaxSize = NSMakeSize(num(max[0], 0), num(max[1], 0));
    // Something to look at in a screenshot: the tag, large.
    NSTextField *label = [NSTextField labelWithString:[NSString stringWithFormat:@"%@\n%@", tag, w.title]];
    label.font = [NSFont boldSystemFontOfSize:18];
    label.frame = NSMakeRect(12, 12, rect.size.width - 24, 60);
    [w.contentView addSubview:label];
    g_windows[tag] = w;
    g_window_specs[tag] = spec;
    [g_order addObject:tag];
    return w;
}

static void show_window(NSDictionary *spec) {
    NSString *tag = str(spec[@"tag"]);
    NSWindow *w = g_windows[tag];
    if (!w) return;
    NSString *parentTag = str(spec[@"parent"]);
    NSWindow *parent = parentTag ? g_windows[parentTag] : nil;
    NSString *attach = str(spec[@"attach"]);
    if (parent && [attach isEqualToString:@"sheet"]) {
        [parent beginSheet:w completionHandler:nil];
    } else if (parent) {
        // Attached before it is ever on screen: a child ordered in first and
        // attached a moment later is, to anything that sees it in between, a
        // root window, and whether rift registers it as one becomes a race.
        [parent addChildWindow:w ordered:NSWindowAbove];
        [w orderFront:nil];
    } else if ([spec[@"modal"] boolValue]) {
        // runModalForWindow blocks this block until the session ends, but the
        // main queue is drained in the modal run-loop mode too, so commands
        // and the status file keep working while it is up.
        dispatch_async(dispatch_get_main_queue(), ^{
          note([NSString stringWithFormat:@"modal %@ begins", tag]);
          write_status();
          [NSApp runModalForWindow:w];
          note([NSString stringWithFormat:@"modal %@ ended", tag]);
        });
    } else if ([spec[@"activate"] ?: @YES boolValue]) {
        [w makeKeyAndOrderFront:nil];
    } else {
        [w orderFront:nil];
    }
    note([NSString stringWithFormat:@"shown %@ wsid=%ld", tag, (long)w.windowNumber]);
    NSDictionary *retitle = dict(spec[@"retitle"]);
    if (retitle) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(num(retitle[@"delay"], 2) * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
                         w.title = str(retitle[@"title"]) ?: w.title;
                         note([NSString stringWithFormat:@"retitled %@", tag]);
                         write_status();
                       });
    }
}

// --------------------------------------------------------------- commands

static void run_command(NSString *line) {
    NSArray<NSString *> *parts = [line componentsSeparatedByString:@" "];
    if (!parts.count || !parts[0].length) return;
    NSString *verb = parts[0];
    NSString *rest = parts.count > 1 ? [[parts subarrayWithRange:NSMakeRange(1, parts.count - 1)]
                                           componentsJoinedByString:@" "]
                                     : @"";
    note([NSString stringWithFormat:@"command %@", line]);
    if ([verb isEqualToString:@"front"]) {
        NSWindow *w = g_windows[rest];
        if (!w) return;
        activate_app();
        NSWindow *target = w.sheetParent ?: w;
        [target makeKeyAndOrderFront:nil];
        if (w.isSheet) [w makeKeyWindow];
    } else if ([verb isEqualToString:@"policy"]) {
        set_policy(rest);
    } else if ([verb isEqualToString:@"title"] && parts.count > 2) {
        NSWindow *w = g_windows[parts[1]];
        w.title = [[parts subarrayWithRange:NSMakeRange(2, parts.count - 2)] componentsJoinedByString:@" "];
    } else if ([verb isEqualToString:@"close"]) {
        NSWindow *w = g_windows[rest];
        if (w.isSheet) [w.sheetParent endSheet:w];
        [w orderOut:nil];
        [g_windows removeObjectForKey:rest];
        [g_order removeObject:rest];
    } else if ([verb isEqualToString:@"quit"]) {
        // exit, not terminate: a modal session defers termination.
        write_status();
        exit(0);
    }
    write_status();
}

static void read_commands(void) {
    NSString *path = str(g_spec[@"commands"]);
    if (!path) return;
    NSString *text = [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:nil];
    [[NSFileManager defaultManager] removeItemAtPath:path error:nil];
    for (NSString *line in [text componentsSeparatedByString:@"\n"]) {
        NSString *trimmed = [line stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet];
        if (trimmed.length) run_command(trimmed);
    }
}

// -------------------------------------------------------------------- run

static NSDictionary *spec_from_flags(int argc, const char **argv) {
    NSMutableDictionary *app = [@{@"policy" : @"regular"} mutableCopy];
    NSMutableDictionary *w = [@{@"tag" : @"w0"} mutableCopy];
    for (int i = 2; i + 1 < argc; i += 2) {
        NSString *k = @(argv[i]), *v = @(argv[i + 1]);
        if ([k isEqualToString:@"--title"]) w[@"title"] = v;
        else if ([k isEqualToString:@"--role"]) w[@"role"] = v;
        else if ([k isEqualToString:@"--subrole"]) w[@"subrole"] = v;
        else if ([k isEqualToString:@"--level"]) w[@"level"] = v;
        else if ([k isEqualToString:@"--class"]) w[@"class"] = v;
        else if ([k isEqualToString:@"--style"]) w[@"style"] = [v componentsSeparatedByString:@","];
        else if ([k isEqualToString:@"--behavior"]) w[@"behavior"] = [v componentsSeparatedByString:@","];
        else if ([k isEqualToString:@"--policy"]) app[@"policy"] = v;
        else if ([k isEqualToString:@"--status"]) app[@"status"] = v;
        else if ([k isEqualToString:@"--commands"]) app[@"commands"] = v;
    }
    app[@"windows"] = @[ w ];
    return app;
}

static int run(NSDictionary *spec) {
    g_spec = spec;
    g_windows = [NSMutableDictionary dictionary];
    g_window_specs = [NSMutableDictionary dictionary];
    g_order = [NSMutableArray array];
    g_policy_history = [NSMutableArray array];
    g_events = [NSMutableArray array];
    NSApplication *app = NSApplication.sharedApplication;
    set_policy(str(spec[@"policy"]) ?: @"regular");

    signal(SIGUSR1, SIG_IGN);
    dispatch_source_t source =
        dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGUSR1, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(source, ^{ read_commands(); });
    dispatch_resume(source);

    NSArray *windows = arr(spec[@"windows"]) ?: @[];
    // Parents first, so a sheet or child has something to attach to.
    for (NSDictionary *w in windows) make_window(w);
    for (NSDictionary *w in windows) {
        double delay = num(w[@"delay"], 0);
        if (delay > 0) {
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(delay * NSEC_PER_SEC)),
                           dispatch_get_main_queue(), ^{
                             show_window(w);
                             write_status();
                           });
        } else if (!str(w[@"parent"]) && ![w[@"modal"] boolValue]) {
            show_window(w);
        }
    }
    // Attached windows once their parents are on screen: a sheet begun on a
    // window that is not yet visible is shown detached, at the wrong place.
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.4 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
      for (NSDictionary *w in windows) {
          if (num(w[@"delay"], 0) <= 0 && (str(w[@"parent"]) || [w[@"modal"] boolValue])) show_window(w);
      }
      write_status();
    });
    if ([spec[@"activate"] ?: @YES boolValue]) activate_app();

    NSDictionary *after = dict(spec[@"policy_after"]);
    if (after) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(num(after[@"delay"], 2) * NSEC_PER_SEC)),
                       dispatch_get_main_queue(), ^{
                         set_policy(str(after[@"policy"]) ?: @"regular");
                         if ([after[@"activate"] boolValue]) activate_app();
                         write_status();
                       });
    }
    // The window server assigns layers and ids asynchronously; report again
    // once they have settled, and keep the file fresh while the app runs.
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.2 * NSEC_PER_SEC)), dispatch_get_main_queue(),
                   ^{ write_status(); });
    dispatch_source_t timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
    dispatch_source_set_timer(timer, dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC), NSEC_PER_SEC, NSEC_PER_SEC / 10);
    dispatch_source_set_event_handler(timer, ^{ write_status(); });
    dispatch_resume(timer);

    [app run];
    return 0;
}

// ------------------------------------------------------------- utilities

static int list_windows(int argc, const char **argv) {
    NSMutableSet *pids = [NSMutableSet set];
    for (int i = 2; i < argc; i++) [pids addObject:@(atoi(argv[i]))];
    CFArrayRef list = CGWindowListCopyWindowInfo(kCGWindowListOptionAll, kCGNullWindowID);
    for (NSDictionary *d in (__bridge NSArray *)list) {
        NSNumber *pid = d[(id)kCGWindowOwnerPID];
        if (pids.count && ![pids containsObject:pid]) continue;
        NSDictionary *b = d[(id)kCGWindowBounds] ?: @{};
        NSDictionary *out = @{
            @"wsid" : d[(id)kCGWindowNumber] ?: @0,
            @"pid" : pid ?: @0,
            @"owner" : d[(id)kCGWindowOwnerName] ?: @"",
            @"name" : d[(id)kCGWindowName] ?: @"",
            @"layer" : d[(id)kCGWindowLayer] ?: @0,
            @"alpha" : d[(id)kCGWindowAlpha] ?: @1,
            @"onscreen" : d[(id)kCGWindowIsOnscreen] ?: @NO,
            @"bounds" : @[ b[@"X"] ?: @0, b[@"Y"] ?: @0, b[@"Width"] ?: @0, b[@"Height"] ?: @0 ],
        };
        NSData *data = [NSJSONSerialization dataWithJSONObject:out options:0 error:nil];
        printf("%s\n", [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding].UTF8String);
    }
    if (list) CFRelease(list);
    return 0;
}

// Every display's frame and visible frame, in the top-left-origin
// coordinates rift uses, and the Dock's own settings. Other harnesses move
// the Dock and change displays between runs, and a run records what it ran
// against.
static int screens(void) {
    [NSApplication sharedApplication];
    CGFloat primary = NSScreen.screens.firstObject.frame.size.height;
    NSMutableArray *out = [NSMutableArray array];
    for (NSScreen *s in NSScreen.screens) {
        NSRect f = s.frame, v = s.visibleFrame;
        NSNumber *display = s.deviceDescription[@"NSScreenNumber"] ?: @0;
        [out addObject:@{
            @"display_id" : display,
            @"name" : s.localizedName ?: @"",
            @"frame" : @[ @(f.origin.x), @(primary - f.origin.y - f.size.height), @(f.size.width), @(f.size.height) ],
            @"visible_frame" :
                @[ @(v.origin.x), @(primary - v.origin.y - v.size.height), @(v.size.width), @(v.size.height) ],
            @"main" : @((BOOL)(s == NSScreen.screens.firstObject)),
        }];
    }
    NSDictionary *dock = [[NSUserDefaults standardUserDefaults] persistentDomainForName:@"com.apple.dock"] ?: @{};
    NSDictionary *result = @{
        @"screens" : out,
        @"dock" : @{
            @"orientation" : dock[@"orientation"] ?: @"bottom",
            @"autohide" : dock[@"autohide"] ?: @NO,
            @"tilesize" : dock[@"tilesize"] ?: [NSNull null],
        },
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:result options:NSJSONWritingSortedKeys error:nil];
    printf("%s\n", [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding].UTF8String);
    return 0;
}

static int front_app(void) {
    NSRunningApplication *app = NSWorkspace.sharedWorkspace.frontmostApplication;
    NSDictionary *out = @{
        @"pid" : @(app.processIdentifier),
        @"bundle_id" : app.bundleIdentifier ?: [NSNull null],
        @"name" : app.localizedName ?: [NSNull null],
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:out options:0 error:nil];
    printf("%s\n", [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding].UTF8String);
    return 0;
}

static int make_bundle(const char *dir, const char *bundle_id, const char *name) {
    NSString *root = @(dir);
    NSString *macos = [root stringByAppendingPathComponent:@"Contents/MacOS"];
    NSFileManager *fm = NSFileManager.defaultManager;
    [fm createDirectoryAtPath:macos withIntermediateDirectories:YES attributes:nil error:nil];
    // A copy, not a link: the bundle a process belongs to is worked out from
    // the path it was started from, and a link resolved elsewhere would make
    // every bundle the same unbundled `admitapp`.
    char self_path[PATH_MAX];
    uint32_t size = sizeof self_path;
    extern int _NSGetExecutablePath(char *, uint32_t *);
    if (_NSGetExecutablePath(self_path, &size) != 0) return 1;
    NSString *dest = [macos stringByAppendingPathComponent:@"admitapp"];
    [fm removeItemAtPath:dest error:nil];
    NSError *err = nil;
    if (![fm copyItemAtPath:@(self_path) toPath:dest error:&err]) {
        fprintf(stderr, "copy failed: %s\n", err.localizedDescription.UTF8String);
        return 1;
    }
    NSDictionary *plist = @{
        @"CFBundleIdentifier" : @(bundle_id),
        @"CFBundleName" : @(name),
        @"CFBundleDisplayName" : @(name),
        @"CFBundleExecutable" : @"admitapp",
        @"CFBundlePackageType" : @"APPL",
        @"CFBundleShortVersionString" : @"1.0",
        @"CFBundleVersion" : @"1",
        @"NSPrincipalClass" : @"NSApplication",
        @"NSHighResolutionCapable" : @YES,
    };
    NSString *path = [root stringByAppendingPathComponent:@"Contents/Info.plist"];
    if (![plist writeToURL:[NSURL fileURLWithPath:path] error:&err]) {
        fprintf(stderr, "plist failed: %s\n", err.localizedDescription.UTF8String);
        return 1;
    }
    printf("%s\n", root.UTF8String);
    return 0;
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        const char *cmd = argc > 1 ? argv[1] : "";
        if (!strcmp(cmd, "list")) return list_windows(argc, argv);
        if (!strcmp(cmd, "front")) return front_app();
        if (!strcmp(cmd, "screens")) return screens();
        if (!strcmp(cmd, "bundle") && argc > 4) return make_bundle(argv[2], argv[3], argv[4]);
        if (!strcmp(cmd, "run") && argc > 2 && argv[2][0] != '-') {
            NSData *data = [NSData dataWithContentsOfFile:@(argv[2])];
            NSDictionary *spec = data ? dict([NSJSONSerialization JSONObjectWithData:data options:0 error:nil]) : nil;
            if (!spec) {
                fprintf(stderr, "admitapp: cannot read spec %s\n", argv[2]);
                return 2;
            }
            return run(spec);
        }
        if (!strcmp(cmd, "run")) return run(spec_from_flags(argc, argv));
        fprintf(stderr,
                "usage: admitapp run <spec.json> | run --title T [--role R] [--subrole S] [--level L]\n"
                "       admitapp bundle <dir.app> <bundle-id> <name> | list [pid ...] | front | screens\n");
        return 2;
    }
}
