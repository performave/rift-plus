// keysink -- the app at the far end of the keyboard, keeping a record of every
// key that reached it.
//
// A hotkey rift handles must not reach the app in front, and every other key
// must. The only way to know which happened is to ask the app, so this one
// writes down every key event it is handed -- down, up and modifier changes,
// with the key code, the flags and the window that was key -- and which of its
// windows is key whenever that changes. It is also the harness's tiling
// subject: plain titled, resizable windows that rift admits as standard and
// that take any size they are given, so slot geometry is never an app's
// minimum size in disguise (memory `app-min-size-fakes-tiling-bugs`). Its one
// menu item is Close on Command-W, which is how rift closes a window.
//
//   keysink <dir> <title>...      one window per title, then run
//
//   <dir>/keysink.log    one line per key event received:
//                        <unix ms> <down|up|flags> code=<n> flags=0x<hex> repeat=<0|1>
//                        key=<title of the key window> chars=<hex of the UTF-8>
//   <dir>/keysink.state  key=<title>, active=<0|1>, windows=<title,...>, pid=<n>;
//                        rewritten whole whenever any of it changes
//
//   kill -USR1 <pid>     open a window titled with <dir>/keysink.open's contents
//   kill -USR2 <pid>     activate, and make the window titled with
//                        <dir>/keysink.front's contents key and front
//
//   clang -fobjc-arc -framework Cocoa -o keysink keysink.m
#import <Cocoa/Cocoa.h>
#include <signal.h>

static NSString *g_dir;
static NSMutableArray<NSWindow *> *g_windows;
static FILE *g_log;

static double unix_ms(void) { return [NSDate date].timeIntervalSince1970 * 1000.0; }

static NSString *key_title(void) {
    NSWindow *k = NSApp.keyWindow;
    return k ? k.title : @"-";
}

static void write_state(void) {
    NSMutableArray *titles = [NSMutableArray array];
    for (NSWindow *w in g_windows) if (w.isVisible) [titles addObject:w.title];
    NSString *state = [NSString stringWithFormat:@"key=%@\nactive=%d\nwindows=%@\npid=%d\n",
                       key_title(), NSApp.isActive ? 1 : 0,
                       [titles componentsJoinedByString:@","], getpid()];
    NSString *path = [g_dir stringByAppendingPathComponent:@"keysink.state"];
    [state writeToFile:path atomically:YES encoding:NSUTF8StringEncoding error:nil];
}

static NSWindow *open_window(NSString *title, NSUInteger slot) {
    NSRect frame = NSMakeRect(160 + 70 * (slot % 6), 160 + 50 * (slot % 6), 720, 480);
    NSWindow *w = [[NSWindow alloc]
        initWithContentRect:frame
                  styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                            NSWindowStyleMaskResizable | NSWindowStyleMaskMiniaturizable
                    backing:NSBackingStoreBuffered
                      defer:NO];
    w.title = title;
    w.releasedWhenClosed = NO;
    NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:[w.contentView bounds]];
    scroll.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    scroll.hasVerticalScroller = YES;
    NSTextView *text = [[NSTextView alloc] initWithFrame:scroll.contentView.bounds];
    text.autoresizingMask = NSViewWidthSizable;
    text.string = [NSString stringWithFormat:@"%@ -- keysink\n", title];
    scroll.documentView = text;
    w.contentView = scroll;
    [w makeFirstResponder:text];
    [g_windows addObject:w];
    [w makeKeyAndOrderFront:nil];
    return w;
}

static NSString *read_line(NSString *name) {
    NSString *s = [NSString stringWithContentsOfFile:[g_dir stringByAppendingPathComponent:name]
                                            encoding:NSUTF8StringEncoding
                                               error:nil];
    return [s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
}

static NSString *hex_of(NSString *s) {
    NSMutableString *out = [NSMutableString string];
    NSData *d = [s dataUsingEncoding:NSUTF8StringEncoding];
    const unsigned char *b = d.bytes;
    for (NSUInteger i = 0; i < d.length; i++) [out appendFormat:@"%02x", b[i]];
    return out.length ? out : @"-";
}

@interface Sink : NSObject <NSApplicationDelegate>
@end

@implementation Sink
- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)app { return NO; }
- (void)changed:(NSNotification *)note { write_state(); }
@end

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc < 3) {
            fprintf(stderr, "usage: keysink <dir> <title>...\n");
            return 1;
        }
        g_dir = [NSString stringWithUTF8String:argv[1]];
        [NSFileManager.defaultManager createDirectoryAtPath:g_dir withIntermediateDirectories:YES
                                                 attributes:nil error:nil];
        g_log = fopen([[g_dir stringByAppendingPathComponent:@"keysink.log"] UTF8String], "a");
        g_windows = [NSMutableArray array];

        NSApplication *app = NSApplication.sharedApplication;
        Sink *sink = [Sink new];
        app.delegate = sink;
        app.activationPolicy = NSApplicationActivationPolicyRegular;

        // A Close item on Command-W, as every real app has: rift's
        // close_window does not close a window itself, it makes the window
        // key and posts Command-W to the app, which a menu-less app ignores.
        NSMenu *bar = [NSMenu new];
        NSMenuItem *appItem = [NSMenuItem new];
        [bar addItem:appItem];
        NSMenu *fileMenu = [[NSMenu alloc] initWithTitle:@"File"];
        [fileMenu addItemWithTitle:@"Close" action:@selector(performClose:) keyEquivalent:@"w"];
        appItem.submenu = fileMenu;
        app.mainMenu = bar;

        for (int i = 2; i < argc; i++) open_window([NSString stringWithUTF8String:argv[i]], i - 2);
        [app activateIgnoringOtherApps:YES];

        // Every key event the app is handed, before any view sees it. The
        // monitor returns the event untouched, so the text views still type.
        [NSEvent addLocalMonitorForEventsMatchingMask:NSEventMaskKeyDown | NSEventMaskKeyUp |
                                                      NSEventMaskFlagsChanged
                                              handler:^NSEvent *(NSEvent *e) {
            const char *kind = e.type == NSEventTypeKeyDown ? "down"
                             : e.type == NSEventTypeKeyUp ? "up" : "flags";
            NSString *chars = e.type == NSEventTypeFlagsChanged ? @"" : (e.characters ?: @"");
            int repeat = e.type == NSEventTypeKeyDown && e.isARepeat ? 1 : 0;
            fprintf(g_log, "%.0f %s code=%d flags=0x%lx repeat=%d key=%s chars=%s\n", unix_ms(),
                    kind, e.keyCode, (unsigned long)e.modifierFlags, repeat,
                    key_title().UTF8String, hex_of(chars).UTF8String);
            fflush(g_log);
            return e;
        }];

        NSNotificationCenter *nc = NSNotificationCenter.defaultCenter;
        for (NSNotificationName name in @[ NSWindowDidBecomeKeyNotification,
                                           NSWindowDidResignKeyNotification,
                                           NSWindowWillCloseNotification,
                                           NSApplicationDidBecomeActiveNotification,
                                           NSApplicationDidResignActiveNotification ]) {
            [nc addObserver:sink selector:@selector(changed:) name:name object:nil];
        }
        // A window closing is still visible when its notification fires, so
        // the state written then would still list it.
        [nc addObserverForName:NSWindowWillCloseNotification object:nil queue:nil
                    usingBlock:^(NSNotification *note) {
            dispatch_async(dispatch_get_main_queue(), ^{ write_state(); });
        }];

        signal(SIGUSR1, SIG_IGN);
        signal(SIGUSR2, SIG_IGN);
        dispatch_source_t open_src =
            dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGUSR1, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(open_src, ^{
            NSString *title = read_line(@"keysink.open");
            if (title.length) {
                open_window(title, g_windows.count);
                [NSApp activateIgnoringOtherApps:YES];
            }
            write_state();
        });
        dispatch_resume(open_src);
        dispatch_source_t front_src =
            dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGUSR2, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(front_src, ^{
            NSString *title = read_line(@"keysink.front");
            [NSApp activateIgnoringOtherApps:YES];
            for (NSWindow *w in g_windows) {
                if (w.isVisible && [w.title isEqualToString:title]) [w makeKeyAndOrderFront:nil];
            }
            write_state();
        });
        dispatch_resume(front_src);

        write_state();
        [app run];
    }
    return 0;
}
