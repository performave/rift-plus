"""The window server, read in-process: CGWindowList and the pointer, through ctypes.

The guest has Python 3.9's standard library and nothing else, and the helpers in
~/rift-harness/bin each answer one fixed question (`dtool frames` lists layer-0
windows only, and neither `wtool` nor `mbtool` reports alpha). The drop overlay
is a level-25 panel owned by rift, and the question here is its bounds and alpha
at every sample of a drag, thirty milliseconds apart, alongside the dragged
window's own frame -- one `CGWindowListCopyWindowInfo` call answers all of it,
and spawning a process per sample would miss most of a 500 ms hover.

This needs no Screen Recording permission: the window list is metadata, and it
reports other processes' windows without it (memory
`overlay-panel-probe-and-reload`). Read-only throughout.
"""
import ctypes

_CF = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_CG = ctypes.cdll.LoadLibrary(
    "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

_vp = ctypes.c_void_p


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double),
                ("w", ctypes.c_double), ("h", ctypes.c_double)]


_CG.CGWindowListCopyWindowInfo.restype = _vp
_CG.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
_CG.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool
_CG.CGRectMakeWithDictionaryRepresentation.argtypes = [_vp, ctypes.POINTER(CGRect)]
_CG.CGEventCreate.restype = _vp
_CG.CGEventCreate.argtypes = [_vp]
_CG.CGEventGetLocation.restype = CGPoint
_CG.CGEventGetLocation.argtypes = [_vp]
_CG.CGEventGetFlags.restype = ctypes.c_uint64
_CG.CGEventGetFlags.argtypes = [_vp]
_CG.CGEventSetFlags.restype = None
_CG.CGEventSetFlags.argtypes = [_vp, ctypes.c_uint64]
_CG.CGEventSetType.restype = None
_CG.CGEventSetType.argtypes = [_vp, ctypes.c_uint32]
_CG.CGEventCreateKeyboardEvent.restype = _vp
_CG.CGEventCreateKeyboardEvent.argtypes = [_vp, ctypes.c_uint16, ctypes.c_bool]
_CG.CGEventPost.restype = None
_CG.CGEventPost.argtypes = [ctypes.c_uint32, _vp]
_CF.CFArrayGetCount.restype = ctypes.c_long
_CF.CFArrayGetCount.argtypes = [_vp]
_CF.CFArrayGetValueAtIndex.restype = _vp
_CF.CFArrayGetValueAtIndex.argtypes = [_vp, ctypes.c_long]
_CF.CFDictionaryGetValue.restype = _vp
_CF.CFDictionaryGetValue.argtypes = [_vp, _vp]
_CF.CFStringCreateWithCString.restype = _vp
_CF.CFStringCreateWithCString.argtypes = [_vp, ctypes.c_char_p, ctypes.c_uint32]
_CF.CFStringGetCString.restype = ctypes.c_bool
_CF.CFStringGetCString.argtypes = [_vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
_CF.CFNumberGetValue.restype = ctypes.c_bool
_CF.CFNumberGetValue.argtypes = [_vp, ctypes.c_long, _vp]
_CF.CFBooleanGetValue.restype = ctypes.c_bool
_CF.CFBooleanGetValue.argtypes = [_vp]
_CF.CFRelease.restype = None
_CF.CFRelease.argtypes = [_vp]
_CF.CFNumberCreate.restype = _vp
_CF.CFNumberCreate.argtypes = [_vp, ctypes.c_long, _vp]
_CF.CFArrayCreate.restype = _vp
_CF.CFArrayCreate.argtypes = [_vp, _vp, ctypes.c_long, _vp]
# Private, but the same call `dtool winfs` makes: which desktops the window
# server has a window on. Resolved through CoreGraphics' re-export of SkyLight.
_CG.CGSMainConnectionID.restype = ctypes.c_int
_CG.CGSMainConnectionID.argtypes = []
_CG.CGSCopySpacesForWindows.restype = _vp
_CG.CGSCopySpacesForWindows.argtypes = [ctypes.c_int, ctypes.c_int, _vp]

_UTF8 = 0x08000100
_SINT32 = 3             # kCFNumberSInt32Type
_SINT64 = 4             # kCFNumberSInt64Type
_DOUBLE = 13            # kCFNumberDoubleType
_ALL = 0                # kCGWindowListOptionAll: on screen or not
_ON_SCREEN = 1          # kCGWindowListOptionOnScreenOnly
_NO_DESKTOP = 16        # kCGWindowListExcludeDesktopElements

# The kCGWindow* key constants are CFStrings whose contents are their own names.
_KEYS = {}
for _name in ("kCGWindowNumber", "kCGWindowOwnerPID", "kCGWindowLayer", "kCGWindowBounds",
              "kCGWindowAlpha", "kCGWindowIsOnscreen", "kCGWindowOwnerName", "kCGWindowName"):
    _KEYS[_name] = _CF.CFStringCreateWithCString(None, _name.encode(), _UTF8)


def _number(d, key):
    ref = _CF.CFDictionaryGetValue(d, _KEYS[key])
    if not ref:
        return None
    out = ctypes.c_double()
    if not _CF.CFNumberGetValue(ref, _DOUBLE, ctypes.byref(out)):
        return None
    return out.value


def _string(d, key):
    ref = _CF.CFDictionaryGetValue(d, _KEYS[key])
    if not ref:
        return ""
    buf = ctypes.create_string_buffer(512)
    if not _CF.CFStringGetCString(ref, buf, 512, _UTF8):
        return ""
    return buf.value.decode("utf-8", "replace")


def windows(pid=None, on_screen_only=False):
    """Every window the window server lists, front to back, as dicts:
    number, pid, layer, alpha, on (on screen), owner, name, and bounds as
    (x, y, w, h) in the y-down global space window frames use. `pid` keeps
    one process's windows; `on_screen_only` asks for what is drawn now."""
    option = (_ON_SCREEN | _NO_DESKTOP) if on_screen_only else _ALL
    arr = _CG.CGWindowListCopyWindowInfo(option, 0)
    if not arr:
        return []
    out = []
    try:
        for i in range(_CF.CFArrayGetCount(arr)):
            d = _CF.CFArrayGetValueAtIndex(arr, i)
            owner_pid = _number(d, "kCGWindowOwnerPID")
            if pid is not None and (owner_pid is None or int(owner_pid) != int(pid)):
                continue
            rect = CGRect()
            bounds = _CF.CFDictionaryGetValue(d, _KEYS["kCGWindowBounds"])
            if not bounds or not _CG.CGRectMakeWithDictionaryRepresentation(bounds, ctypes.byref(rect)):
                continue
            on_ref = _CF.CFDictionaryGetValue(d, _KEYS["kCGWindowIsOnscreen"])
            out.append({
                "number": int(_number(d, "kCGWindowNumber") or 0),
                "pid": int(owner_pid or 0),
                "layer": int(_number(d, "kCGWindowLayer") or 0),
                "alpha": round(_number(d, "kCGWindowAlpha") or 0.0, 3),
                "on": bool(on_ref and _CF.CFBooleanGetValue(on_ref)),
                "owner": _string(d, "kCGWindowOwnerName"),
                "name": _string(d, "kCGWindowName"),
                "bounds": (round(rect.x), round(rect.y), round(rect.w), round(rect.h)),
            })
    finally:
        _CF.CFRelease(arr)
    return out


def window_spaces(number):
    """The desktops the window server has window `number` on, as space ids.

    rift files a dropped window under a desktop of its own reckoning; when that
    is not the desktop the window server shows it on, the window is in limbo,
    out of reach of the float and tile keys (DR-08). Asking the server is the
    other half of that comparison. All desktops, not only shown ones (mask 7).
    """
    value = ctypes.c_int32(int(number))
    num = _CF.CFNumberCreate(None, _SINT32, ctypes.byref(value))
    if not num:
        return []
    values = (ctypes.c_void_p * 1)(num)
    # No callbacks: the array does not retain the number, so it is released
    # by hand below, after the array.
    arr = _CF.CFArrayCreate(None, values, 1, None)
    out = []
    try:
        spaces = _CG.CGSCopySpacesForWindows(_CG.CGSMainConnectionID(), 7, arr)
        if spaces:
            try:
                for i in range(_CF.CFArrayGetCount(spaces)):
                    ref = _CF.CFArrayGetValueAtIndex(spaces, i)
                    sid = ctypes.c_int64()
                    if ref and _CF.CFNumberGetValue(ref, _SINT64, ctypes.byref(sid)):
                        out.append(int(sid.value))
            finally:
                _CF.CFRelease(spaces)
    finally:
        if arr:
            _CF.CFRelease(arr)
        _CF.CFRelease(num)
    return sorted(out)


# AppKit's view of another process, through the Objective-C runtime: whether
# it is hidden, and asking it to hide or unhide. Hiding an app orders out every
# window it has on screen, which is a way of taking rift's drop-overlay panel
# off screen behind its back (UI-03) without touching rift itself.
_objc = None


def _send(restype, *argtypes):
    global _objc
    if _objc is None:
        _objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        _objc.objc_getClass.restype = _vp
        _objc.objc_getClass.argtypes = [ctypes.c_char_p]
        _objc.sel_registerName.restype = _vp
        _objc.sel_registerName.argtypes = [ctypes.c_char_p]
    address = ctypes.cast(_objc.objc_msgSend, _vp).value
    return ctypes.CFUNCTYPE(restype, _vp, _vp, *argtypes)(address)


def _app(pid):
    _send(_vp)  # loads the runtime
    cls = _objc.objc_getClass(b"NSRunningApplication")
    sel = _objc.sel_registerName(b"runningApplicationWithProcessIdentifier:")
    return _send(_vp, ctypes.c_int)(cls, sel, int(pid))


def app_hidden(pid):
    app = _app(pid)
    if not app:
        return None
    return bool(_send(ctypes.c_bool)(app, _objc.sel_registerName(b"isHidden")))


def set_app_hidden(pid, hidden):
    """Ask app `pid` to hide or unhide; returns what AppKit answered (whether
    the request was sent), not whether it has happened yet."""
    app = _app(pid)
    if not app:
        return False
    name = b"hide" if hidden else b"unhide"
    return bool(_send(ctypes.c_bool)(app, _objc.sel_registerName(name)))


# The modifier bits of CGEventFlags: caps lock, shift, control, option,
# command, fn. Device bits and NonCoalesced are left out.
MODIFIER_MASK = 0x00010000 | 0x00020000 | 0x00040000 | 0x00080000 | 0x00100000 | 0x00800000
_FLAGS_CHANGED = 12
# Command, Shift, Option and Control, left and right, then Fn.
_MODIFIER_KEYS = (55, 54, 56, 60, 58, 61, 59, 62, 63)


def modifier_flags():
    """The modifiers a synthetic event created now would carry. Every
    `mtool` event is created with no source, so it takes these: a modifier
    latched here turns every later drag into a modifier drag."""
    event = _CG.CGEventCreate(None)
    if not event:
        return None
    try:
        return int(_CG.CGEventGetFlags(event)) & MODIFIER_MASK
    finally:
        _CF.CFRelease(event)


def release_modifiers():
    """Post a FlagsChanged with no modifiers for every modifier key.

    A key posted with modifier flags (`dtool key 13 cmd`, the harnesses'
    Cmd-W and Cmd-N) sets those flags in the synthetic modifier state and
    nothing ever clears them; docs/tracing.md says so. Until something does,
    every synthetic drag in the guest is a Command-drag: a Command-click on a
    document title opens its path menu instead of moving the window. Returns
    the modifiers still set afterwards (0 when clean)."""
    for code in _MODIFIER_KEYS:
        event = _CG.CGEventCreateKeyboardEvent(None, code, False)
        if not event:
            continue
        _CG.CGEventSetType(event, _FLAGS_CHANGED)
        _CG.CGEventSetFlags(event, 0)
        _CG.CGEventPost(0, event)       # kCGHIDEventTap
        _CF.CFRelease(event)
    return modifier_flags()


def cursor():
    """Where the pointer is now, in the same global space, or None."""
    event = _CG.CGEventCreate(None)
    if not event:
        return None
    try:
        p = _CG.CGEventGetLocation(event)
        return (round(p.x), round(p.y))
    finally:
        _CF.CFRelease(event)


if __name__ == "__main__":
    import json
    import subprocess
    import sys
    pid = sys.argv[1] if len(sys.argv) > 1 else subprocess.run(
        ["pgrep", "-x", "rift"], capture_output=True, text=True).stdout.split()[0]
    print("cursor", cursor())
    for w in windows(pid=pid):
        print(json.dumps(w))
    for w in windows(on_screen_only=True):
        if w["layer"] == 0 and w["bounds"][2] > 50:
            print(w["number"], w["owner"], w["bounds"], "spaces", window_spaces(w["number"]))
