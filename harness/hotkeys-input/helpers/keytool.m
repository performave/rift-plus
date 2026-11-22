// keytool -- post real key presses in the guest, the way a hand on a keyboard
// produces them, so a harness can ask whether a bound key reaches rift.
//
// `dtool key` posts a bare key with at most Command or Control in its flags,
// which is enough to ask an app for a window and not enough to press a rift
// binding: every binding carries Alt, Shift or Ctrl, often three of them, and
// rift resolves the left/right side of each modifier from the FlagsChanged
// events that precede the key. So every press here is the whole sequence a
// keyboard sends -- one FlagsChanged per modifier going down, the key down and
// up, one FlagsChanged per modifier coming up -- with the device-dependent side
// bits real hardware sets. The last event of every command clears the flags:
// synthetic events posted with modifier flags latch the window server's idea
// of which modifiers are held (docs/tracing.md), and a press that left Shift
// "down" would turn every later synthetic event, the pointer's included, into
// a different chord.
//
// Events are posted at kCGHIDEventTap, which is where rift's own tap sits, so
// they pass through every tap in the chain exactly as hardware events do. None
// carries rift's synthetic-event marker (EventSourceUserData 'RIFT'), which
// rift uses to let its own posted keys through unread.
//
//   keytool press <keycode> [mods]                  one press
//   keytool repeat <keycode> <mods> <n> <ms> [flag|noflag]
//                                                   a held key: one down, n repeat
//                                                   downs every <ms>, one up
//   keytool burst <keycode> <mods> <n> <gap-us>     n whole presses back to back
//   keytool dragkey <x1> <y1> <x2> <y2> <dragmods> <keycode> [keymods]
//                                                   a left-button drag with
//                                                   <dragmods> held, and <keycode>
//                                                   pressed half way through it
//   keytool move <x> <y>                            put the pointer somewhere
//   keytool clear                                   one FlagsChanged with no flags
//   keytool access                                  post=1 if TCC lets this binary post events
//
// TCC judges the binary itself, not the launchd job that started it: this
// needs its own Accessibility grant in the guest, as dtool and mtool have.
//
// mods: '+'-separated, any of shift lshift rshift ctrl lctrl rctrl alt lalt
// ralt cmd lcmd rcmd fn; a bare family name means its left key. "-" is none.
//
//   clang -fobjc-arc -framework CoreGraphics -framework Foundation -o keytool keytool.m
#import <Foundation/Foundation.h>
#import <CoreGraphics/CoreGraphics.h>

// Real hardware sets this on every keyboard event; an event without it is
// recognisably synthetic to anything that looks.
static const CGEventFlags kNonCoalesced = 0x100;

typedef struct {
    const char *name;
    CGKeyCode keycode;
    CGEventFlags mask;     // the device-independent family bit
    CGEventFlags device;   // the side bit (NX_DEVICEL*KEYMASK and friends)
} Modifier;

static const Modifier kModifiers[] = {
    { "lctrl",  59, kCGEventFlagMaskControl,     0x00000001 },
    { "rctrl",  62, kCGEventFlagMaskControl,     0x00002000 },
    { "lshift", 56, kCGEventFlagMaskShift,       0x00000002 },
    { "rshift", 60, kCGEventFlagMaskShift,       0x00000004 },
    { "lcmd",   55, kCGEventFlagMaskCommand,     0x00000008 },
    { "rcmd",   54, kCGEventFlagMaskCommand,     0x00000010 },
    { "lalt",   58, kCGEventFlagMaskAlternate,   0x00000020 },
    { "ralt",   61, kCGEventFlagMaskAlternate,   0x00000040 },
    { "fn",     63, kCGEventFlagMaskSecondaryFn, 0 },
};
static const int kModifierCount = sizeof kModifiers / sizeof kModifiers[0];

static CGEventSourceRef g_src;

// Parses "shift+alt" into the modifiers to hold, in the order given, which is
// the order their FlagsChanged events are sent in.
static int parse_mods(const char *spec, const Modifier **out, int max) {
    int n = 0;
    if (!spec || !*spec || !strcmp(spec, "-") || !strcmp(spec, "none")) return 0;
    char buf[256];
    strlcpy(buf, spec, sizeof buf);
    for (char *tok = strtok(buf, "+"); tok && n < max; tok = strtok(NULL, "+")) {
        char name[32];
        if (!strcmp(tok, "shift") || !strcmp(tok, "ctrl") || !strcmp(tok, "alt") ||
            !strcmp(tok, "cmd")) {
            snprintf(name, sizeof name, "l%s", tok);
        } else if (!strcmp(tok, "control")) {
            strlcpy(name, "lctrl", sizeof name);
        } else if (!strcmp(tok, "option") || !strcmp(tok, "opt")) {
            strlcpy(name, "lalt", sizeof name);
        } else if (!strcmp(tok, "meta") || !strcmp(tok, "command")) {
            strlcpy(name, "lcmd", sizeof name);
        } else {
            strlcpy(name, tok, sizeof name);
        }
        int found = 0;
        for (int i = 0; i < kModifierCount; i++) {
            if (!strcmp(kModifiers[i].name, name)) { out[n++] = &kModifiers[i]; found = 1; break; }
        }
        if (!found) { fprintf(stderr, "keytool: unknown modifier %s\n", tok); exit(2); }
    }
    return n;
}

static CGEventFlags flags_of(const Modifier **mods, int n) {
    CGEventFlags f = 0;
    for (int i = 0; i < n; i++) f |= mods[i]->mask | mods[i]->device;
    return f;
}

// A real arrow, navigation or function key carries the Fn bit, and arrows the
// keypad bit too; macOS's own Ctrl+arrow space switch does not fire without
// them. rift's matching ignores both, so they are here for realism only.
static CGEventFlags key_extra_flags(CGKeyCode code) {
    switch (code) {
    case 123: case 124: case 125: case 126:
        return kCGEventFlagMaskNumericPad | kCGEventFlagMaskSecondaryFn;
    case 115: case 116: case 117: case 119: case 121:
    case 122: case 120: case 99: case 118: case 96: case 97: case 98: case 100:
    case 101: case 109: case 103: case 111: case 105: case 107: case 113: case 106:
    case 64: case 79: case 80: case 90:
        return kCGEventFlagMaskSecondaryFn;
    default:
        return 0;
    }
}

static void post_flags_changed(CGKeyCode code, CGEventFlags flags) {
    CGEventRef e = CGEventCreateKeyboardEvent(g_src, code, true);
    CGEventSetType(e, kCGEventFlagsChanged);
    CGEventSetFlags(e, flags | kNonCoalesced);
    CGEventPost(kCGHIDEventTap, e);
    CFRelease(e);
}

static void post_key(CGKeyCode code, bool down, CGEventFlags flags, int autorepeat) {
    CGEventRef e = CGEventCreateKeyboardEvent(g_src, code, down);
    CGEventSetFlags(e, flags | key_extra_flags(code) | kNonCoalesced);
    if (autorepeat) CGEventSetIntegerValueField(e, kCGKeyboardEventAutorepeat, 1);
    CGEventPost(kCGHIDEventTap, e);
    CFRelease(e);
}

static CGEventFlags mods_down(const Modifier **mods, int n) {
    CGEventFlags f = 0;
    for (int i = 0; i < n; i++) {
        f |= mods[i]->mask | mods[i]->device;
        post_flags_changed(mods[i]->keycode, f);
        usleep(12000);
    }
    return f;
}

// Releases in reverse order, recomputing the family bit from what is still
// held: letting go of left Shift while right Shift is down leaves Shift on.
static void mods_up(const Modifier **mods, int n) {
    for (int i = n - 1; i >= 0; i--) {
        CGEventFlags f = flags_of(mods, i);
        post_flags_changed(mods[i]->keycode, f);
        usleep(12000);
    }
}

static void clear(void) {
    // keycode 0 is meaningless in a FlagsChanged; what matters is that the
    // last word the window server hears about the modifiers is "none".
    post_flags_changed(56, 0);
}

static void post_mouse(CGEventType type, CGPoint at, CGEventFlags flags) {
    CGEventRef e = CGEventCreateMouseEvent(g_src, type, at, kCGMouseButtonLeft);
    if (!e) return;
    CGEventSetFlags(e, flags);
    CGEventPost(kCGHIDEventTap, e);
    CFRelease(e);
}

int main(int argc, const char *argv[]) { @autoreleasepool {
    const char *cmd = argc > 1 ? argv[1] : "";
    g_src = CGEventSourceCreate(kCGEventSourceStateHIDSystemState);
    const Modifier *mods[16];
    const Modifier *kmods[16];

    if (!strcmp(cmd, "press") && argc > 2) {
        CGKeyCode code = (CGKeyCode)atoi(argv[2]);
        int n = parse_mods(argc > 3 ? argv[3] : NULL, mods, 16);
        CGEventFlags f = mods_down(mods, n);
        usleep(n ? 20000 : 0);
        post_key(code, true, f, 0);
        usleep(40000);
        post_key(code, false, f, 0);
        usleep(20000);
        mods_up(mods, n);
        clear();
        printf("press %d flags=0x%llx\n", code, (unsigned long long)f);
        return 0;
    }

    if (!strcmp(cmd, "repeat") && argc > 5) {
        // A held key. Hardware sends the first down, then after the initial
        // delay a down every repeat interval with the autorepeat field set,
        // then one up. `noflag` sends the repeats without the field, which is
        // what a key that chatters looks like, and asks whether rift tells
        // repeats apart by the field or by remembering the key is down.
        CGKeyCode code = (CGKeyCode)atoi(argv[2]);
        int n = parse_mods(argv[3], mods, 16);
        int count = atoi(argv[4]);
        useconds_t interval = (useconds_t)atoi(argv[5]) * 1000;
        int flag = !(argc > 6 && !strcmp(argv[6], "noflag"));
        CGEventFlags f = mods_down(mods, n);
        usleep(20000);
        post_key(code, true, f, 0);
        usleep(interval * 3 / 2);
        for (int i = 0; i < count; i++) {
            post_key(code, true, f, flag);
            usleep(interval);
        }
        post_key(code, false, f, 0);
        usleep(20000);
        mods_up(mods, n);
        clear();
        printf("repeat %d flags=0x%llx repeats=%d autorepeat_field=%d\n", code,
               (unsigned long long)f, count, flag);
        return 0;
    }

    if (!strcmp(cmd, "burst") && argc > 5) {
        // Whole presses with the modifiers held across the run, the way a
        // hand drums a key while holding the chord.
        CGKeyCode code = (CGKeyCode)atoi(argv[2]);
        int n = parse_mods(argv[3], mods, 16);
        int count = atoi(argv[4]);
        useconds_t gap = (useconds_t)atoi(argv[5]);
        CGEventFlags f = mods_down(mods, n);
        usleep(n ? 20000 : 0);
        for (int i = 0; i < count; i++) {
            post_key(code, true, f, 0);
            if (gap) usleep(gap / 2);
            post_key(code, false, f, 0);
            if (gap) usleep(gap / 2);
        }
        usleep(20000);
        mods_up(mods, n);
        clear();
        printf("burst %d x%d flags=0x%llx gap_us=%u\n", code, count, (unsigned long long)f, gap);
        return 0;
    }

    if (!strcmp(cmd, "dragkey") && argc > 7) {
        // A modifier drag with a key pressed in the middle of it: rift owns the
        // press, the drag and the release while the drag modifiers are held, and
        // this asks whether a binding pressed during that still fires, and
        // whether the drag survives it.
        CGPoint a = CGPointMake(atof(argv[2]), atof(argv[3]));
        CGPoint b = CGPointMake(atof(argv[4]), atof(argv[5]));
        int n = parse_mods(argv[6], mods, 16);
        CGKeyCode code = (CGKeyCode)atoi(argv[7]);
        int kn = parse_mods(argc > 8 ? argv[8] : NULL, kmods, 16);
        const int steps = 24;
        CGEventFlags f = mods_down(mods, n);
        post_mouse(kCGEventMouseMoved, a, f);
        usleep(80000);
        post_mouse(kCGEventLeftMouseDown, a, f);
        usleep(80000);
        for (int i = 1; i <= steps; i++) {
            double t = (double)i / steps;
            CGPoint p = CGPointMake(a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t);
            post_mouse(kCGEventLeftMouseDragged, p, f);
            usleep(16000);
            if (i == steps / 2) {
                CGEventFlags kf = f;
                for (int k = 0; k < kn; k++) {
                    kf |= kmods[k]->mask | kmods[k]->device;
                    post_flags_changed(kmods[k]->keycode, kf);
                    usleep(12000);
                }
                post_key(code, true, kf, 0);
                usleep(40000);
                post_key(code, false, kf, 0);
                usleep(12000);
                for (int k = kn - 1; k >= 0; k--) {
                    CGEventFlags rest = f;
                    for (int j = 0; j < k; j++) rest |= kmods[j]->mask | kmods[j]->device;
                    post_flags_changed(kmods[k]->keycode, rest);
                    usleep(12000);
                }
            }
        }
        usleep(80000);
        post_mouse(kCGEventLeftMouseUp, b, f);
        usleep(40000);
        mods_up(mods, n);
        clear();
        printf("dragkey %.0f,%.0f -> %.0f,%.0f flags=0x%llx key=%d mid-drag\n",
               a.x, a.y, b.x, b.y, (unsigned long long)f, code);
        return 0;
    }

    if (!strcmp(cmd, "move") && argc > 3) {
        post_mouse(kCGEventMouseMoved, CGPointMake(atof(argv[2]), atof(argv[3])), 0);
        printf("moved to %s,%s\n", argv[2], argv[3]);
        return 0;
    }

    if (!strcmp(cmd, "access")) {
        // Whether TCC lets this binary post events, asked without posting
        // anything: a post that is not allowed is dropped without a word,
        // and the first attempt raises a permission dialog in the guest.
        printf("post=%d\n", CGPreflightPostEventAccess() ? 1 : 0);
        return 0;
    }

    if (!strcmp(cmd, "clear")) {
        clear();
        printf("cleared\n");
        return 0;
    }

    fprintf(stderr, "usage: keytool press <keycode> [mods] | repeat <keycode> <mods> <n> <ms> [flag|noflag] |\n"
                    "       burst <keycode> <mods> <n> <gap-us> | dragkey <x1> <y1> <x2> <y2> <dragmods> <keycode> [keymods] |\n"
                    "       move <x> <y> | clear | access\n");
    return 1;
} }
