"""The window server's own answers, read through ctypes.

Everything the harness asserts about geometry is read here or from `dtool`,
never from rift: which display a window is on, which desktop each display is
showing, where the pointer is, which display holds the active menu bar, and
each display's scale. rift's `query` replies are rift's record, which trails
the window server and is exactly what a regression would get wrong, so they
are the thing being judged and cannot also be the judge.

ctypes rather than another Objective-C helper: the guest's helpers are built
by hand and pushed as binaries, and a harness that needs a new one cannot be
pushed with `vm-exec`. Python 3.9's standard library reaches CoreGraphics,
CoreFoundation and SkyLight directly, which covers everything this needs.
"""
import ctypes

_CF = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_CG = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
_SL = ctypes.cdll.LoadLibrary("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
try:
    _CS = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ColorSync.framework/ColorSync")
except OSError:  # older systems kept the UUID call in CoreGraphics
    _CS = _CG

_UTF8 = 0x08000100
_SINT32 = 3
_SINT64 = 4


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("origin", CGPoint), ("size", CGSize)]


def _sig(lib, name, restype, argtypes):
    fn = getattr(lib, name)
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


_c_void = ctypes.c_void_p
CFRelease = _sig(_CF, "CFRelease", None, [_c_void])
CFStringGetCString = _sig(_CF, "CFStringGetCString", ctypes.c_bool,
                          [_c_void, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32])
CFStringCreateWithCString = _sig(_CF, "CFStringCreateWithCString", _c_void,
                                 [_c_void, ctypes.c_char_p, ctypes.c_uint32])
CFUUIDCreateString = _sig(_CF, "CFUUIDCreateString", _c_void, [_c_void, _c_void])
CFNumberCreate = _sig(_CF, "CFNumberCreate", _c_void, [_c_void, ctypes.c_long, _c_void])
CFNumberGetValue = _sig(_CF, "CFNumberGetValue", ctypes.c_bool, [_c_void, ctypes.c_long, _c_void])
CFArrayCreate = _sig(_CF, "CFArrayCreate", _c_void,
                     [_c_void, ctypes.POINTER(_c_void), ctypes.c_long, _c_void])
CFArrayGetCount = _sig(_CF, "CFArrayGetCount", ctypes.c_long, [_c_void])
CFArrayGetValueAtIndex = _sig(_CF, "CFArrayGetValueAtIndex", _c_void, [_c_void, ctypes.c_long])
_ARRAY_CALLBACKS = ctypes.addressof(ctypes.c_void_p.in_dll(_CF, "kCFTypeArrayCallBacks"))

CGGetOnlineDisplayList = _sig(_CG, "CGGetOnlineDisplayList", ctypes.c_int32,
                              [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                               ctypes.POINTER(ctypes.c_uint32)])
CGDisplayBounds = _sig(_CG, "CGDisplayBounds", CGRect, [ctypes.c_uint32])
CGMainDisplayID = _sig(_CG, "CGMainDisplayID", ctypes.c_uint32, [])
CGDisplayCopyDisplayMode = _sig(_CG, "CGDisplayCopyDisplayMode", _c_void, [ctypes.c_uint32])
CGDisplayModeGetWidth = _sig(_CG, "CGDisplayModeGetWidth", ctypes.c_size_t, [_c_void])
CGDisplayModeGetHeight = _sig(_CG, "CGDisplayModeGetHeight", ctypes.c_size_t, [_c_void])
CGDisplayModeGetPixelWidth = _sig(_CG, "CGDisplayModeGetPixelWidth", ctypes.c_size_t, [_c_void])
CGDisplayModeGetPixelHeight = _sig(_CG, "CGDisplayModeGetPixelHeight", ctypes.c_size_t, [_c_void])
CGDisplayModeRelease = _sig(_CG, "CGDisplayModeRelease", None, [_c_void])
CGEventCreate = _sig(_CG, "CGEventCreate", _c_void, [_c_void])
CGEventGetLocation = _sig(_CG, "CGEventGetLocation", CGPoint, [_c_void])
CGDisplayCreateUUIDFromDisplayID = _sig(_CS, "CGDisplayCreateUUIDFromDisplayID", _c_void,
                                        [ctypes.c_uint32])

SLSMainConnectionID = _sig(_SL, "SLSMainConnectionID", ctypes.c_int32, [])
SLSCopyActiveMenuBarDisplayIdentifier = _sig(_SL, "SLSCopyActiveMenuBarDisplayIdentifier",
                                             _c_void, [ctypes.c_int32])
SLSManagedDisplayGetCurrentSpace = _sig(_SL, "SLSManagedDisplayGetCurrentSpace", ctypes.c_uint64,
                                        [ctypes.c_int32, _c_void])
SLSCopySpacesForWindows = _sig(_SL, "SLSCopySpacesForWindows", _c_void,
                               [ctypes.c_int32, ctypes.c_int32, _c_void])
SLSSpaceGetType = _sig(_SL, "SLSSpaceGetType", ctypes.c_int32, [ctypes.c_int32, ctypes.c_uint64])

_CID = None


def _cid() -> int:
    global _CID
    if _CID is None:
        _CID = SLSMainConnectionID()
    return _CID


def _string(ref) -> str:
    if not ref:
        return None
    buf = ctypes.create_string_buffer(512)
    ok = CFStringGetCString(ref, buf, 512, _UTF8)
    return buf.value.decode("utf-8") if ok else None


def display_uuid(display_id: int) -> str:
    uuid = CGDisplayCreateUUIDFromDisplayID(display_id)
    if not uuid:
        return None
    text = CFUUIDCreateString(None, uuid)
    try:
        return _string(text)
    finally:
        if text:
            CFRelease(text)
        CFRelease(uuid)


def displays() -> list:
    """Every online display: id, uuid, full bounds (menu bar and Dock
    included), whether it is main, and its scale -- backing pixels per point,
    which is the only reading that tells a 2x display from a 1x one of the
    same size in points."""
    ids = (ctypes.c_uint32 * 16)()
    count = ctypes.c_uint32(0)
    if CGGetOnlineDisplayList(16, ids, ctypes.byref(count)) != 0:
        return []
    main = CGMainDisplayID()
    out = []
    for i in range(count.value):
        did = ids[i]
        b = CGDisplayBounds(did)
        mode = CGDisplayCopyDisplayMode(did)
        scale = None
        if mode:
            w = CGDisplayModeGetWidth(mode)
            pw = CGDisplayModeGetPixelWidth(mode)
            scale = round(pw / w, 2) if w else None
            CGDisplayModeRelease(mode)
        out.append({
            "id": int(did),
            "uuid": display_uuid(did),
            "bounds": [round(b.origin.x), round(b.origin.y), round(b.size.width), round(b.size.height)],
            "main": did == main,
            "scale": scale,
        })
    return out


def cursor() -> tuple:
    ev = CGEventCreate(None)
    if not ev:
        return None
    try:
        p = CGEventGetLocation(ev)
        return (round(p.x, 1), round(p.y, 1))
    finally:
        CFRelease(ev)


def menu_bar_display() -> str:
    """The display macOS shows the active menu bar on: the one keyboard focus
    is on, fullscreen or not. rift reads the same call for `focus_display`."""
    ref = SLSCopyActiveMenuBarDisplayIdentifier(_cid())
    try:
        return _string(ref)
    finally:
        if ref:
            CFRelease(ref)


def current_space(uuid: str) -> int:
    ref = CFStringCreateWithCString(None, uuid.encode("utf-8"), _UTF8)
    try:
        return int(SLSManagedDisplayGetCurrentSpace(_cid(), ref))
    finally:
        CFRelease(ref)


def space_type(space: int) -> int:
    """0 a user desktop, 4 a native-fullscreen space."""
    return int(SLSSpaceGetType(_cid(), space))


def window_spaces(wsid: int) -> list:
    """The desktops the window server has this window on."""
    val = ctypes.c_int32(int(wsid))
    num = CFNumberCreate(None, _SINT32, ctypes.byref(val))
    values = (ctypes.c_void_p * 1)(num)
    arr = CFArrayCreate(None, values, 1, _ARRAY_CALLBACKS)
    out = []
    try:
        spaces = SLSCopySpacesForWindows(_cid(), 0x7, arr)
        if spaces:
            try:
                for i in range(CFArrayGetCount(spaces)):
                    item = CFArrayGetValueAtIndex(spaces, i)
                    v = ctypes.c_int64(0)
                    if CFNumberGetValue(item, _SINT64, ctypes.byref(v)):
                        out.append(int(v.value))
            finally:
                CFRelease(spaces)
    finally:
        CFRelease(arr)
        CFRelease(num)
    return out


if __name__ == "__main__":
    import json
    ds = displays()
    print(json.dumps({
        "displays": ds,
        "cursor": cursor(),
        "menu_bar": menu_bar_display(),
        "current": {d["uuid"]: current_space(d["uuid"]) for d in ds if d["uuid"]},
        "types": {d["uuid"]: space_type(current_space(d["uuid"])) for d in ds if d["uuid"]},
    }, indent=1))
