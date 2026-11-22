"""The guest's ground truth, read in-process: the window server, Dock and the payload.

Every reading the harness judges by comes from here rather than from rift,
because the harness is about what the addition did inside Dock, and rift's
own record of it is one of the things under test. The guest has Python 3.9's
standard library and nothing else, so the window server is reached through
ctypes, the payload through its unix socket (the same fifteen-byte frames
`src/sys/scripting_addition.rs` sends), and the screen through screencapture
and sips.

Nothing in this module changes anything except `sa_send` with a mutating
opcode and `post_pointer`; the phases decide when those are called.
"""
import ctypes
import os
import pwd
import socket
import struct
import subprocess
import time

HOME = os.path.expanduser("~")
BIN = HOME + "/rift-harness/bin"
RIFT = BIN + "/rift"
CLI = BIN + "/rift-cli"
DTOOL = BIN + "/dtool"
MTOOL = BIN + "/mtool"
LAGGYAPP = BIN + "/laggyapp"
HOPAPP = BIN + "/hopapp"
USER = pwd.getpwuid(os.getuid()).pw_name
SOCKET = "/tmp/rift-sa_%s.socket" % USER
DOCK_BIN = "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"
OSAX_DIR = "/Library/ScriptingAdditions/rift.osax"
LOADER = OSAX_DIR + "/Contents/MacOS/loader"
PAYLOAD = OSAX_DIR + "/Contents/Resources/payload.bundle/Contents/MacOS/payload"
PAYLOAD_PLIST = OSAX_DIR + "/Contents/Resources/payload.bundle/Contents/Info.plist"

# The payload's opcodes, from `enum sa_opcode` in src/osax/common.h.
OP_HANDSHAKE = 0x01
OP_SPACE_FOCUS = 0x02
OP_SPACE_CREATE = 0x03
OP_SPACE_DESTROY = 0x04
OP_SPACE_MOVE = 0x05


def mono():
    return time.monotonic()


def ms_since(t0):
    return round((time.monotonic() - t0) * 1000.0, 2)


def run(args, timeout=30, stdin=None):
    """(exit status, stdout, stderr); 124 on a timeout, 127 when it would not start."""
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=stdin)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    except OSError as error:
        return 127, "", str(error)


def sh(cmd, timeout=30):
    return run(["/bin/bash", "-c", cmd], timeout=timeout)


# ------------------------------------------------------------- the payload

def sa_send(op, args=b"", timeout=3.0):
    """One command over the payload's socket, as rift's `send_frame` sends it:
    [i16 length][u8 opcode][args], one connection per command, and the
    payload closes once it has acted. Returns (reply bytes, milliseconds),
    with None for the reply when the command never reached a payload."""
    body = bytes([op]) + args
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    t0 = mono()
    try:
        sock.connect(SOCKET)
        sock.sendall(struct.pack("=h", len(body)) + body)
        reply = b""
        while True:
            chunk = sock.recv(64)
            if not chunk:
                break
            reply += chunk
        return reply, ms_since(t0)
    except OSError:
        return None, ms_since(t0)
    finally:
        sock.close()


def handshake(timeout=0.5):
    """What the payload inside the running Dock says it is, or None. This is
    the honest liveness test `rift sa status` also makes: the bundle on disk
    looks the same whether or not Dock still holds the payload."""
    reply, ms = sa_send(OP_HANDSHAKE, b"", timeout)
    if not reply or 0 not in reply:
        return None
    nul = reply.index(0)
    if len(reply) < nul + 5:
        return None
    return {
        "version": reply[:nul].decode("utf-8", "replace"),
        "attributes": struct.unpack("=I", reply[nul + 1:nul + 5])[0],
        "ms": ms,
    }


def sa_focus(space, timeout=3.0):
    """SPACE_FOCUS: (verdict, ms). The verdict is the payload's byte, 1 when
    it issued the switch or the space was already current, 0 when Dock did not
    know the space; "none" when it closed without a byte (a pre-1.1.0
    payload) and None when nothing answered at all."""
    reply, ms = sa_send(OP_SPACE_FOCUS, struct.pack("=Q", space), timeout)
    if reply is None:
        return None, ms
    if not reply:
        return "none", ms
    return reply[0], ms


def sa_create(anchor):
    return sa_send(OP_SPACE_CREATE, struct.pack("=Q", anchor))


def sa_destroy(space):
    return sa_send(OP_SPACE_DESTROY, struct.pack("=Q", space))


def sa_move(space, after, focus=False):
    # The third u64 is the slot yabai fills when moving between displays and
    # rift leaves zeroed; the bool is whether to show the moved desktop.
    return sa_send(OP_SPACE_MOVE, struct.pack("=QQQB", space, after, 0, 1 if focus else 0))


def dock_pid():
    code, out, _ = run(["/usr/bin/pgrep", "-x", "Dock"], timeout=5)
    pids = [int(p) for p in out.split() if p.strip().isdigit()]
    return pids[0] if code == 0 and pids else None


def rift_pid():
    code, out, _ = run(["/usr/bin/pgrep", "-f", "^%s$" % RIFT], timeout=5)
    pids = [int(p) for p in out.split() if p.strip().isdigit()]
    return pids[0] if code == 0 and pids else None


# ------------------------------------------------------- CoreFoundation glue

_vp = ctypes.c_void_p
_CF = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_CG = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
_SL = ctypes.cdll.LoadLibrary("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")

for _name, _res, _args in (
        ("CFArrayGetCount", ctypes.c_long, [_vp]),
        ("CFArrayGetValueAtIndex", _vp, [_vp, ctypes.c_long]),
        ("CFDictionaryGetValue", _vp, [_vp, _vp]),
        ("CFStringCreateWithCString", _vp, [_vp, ctypes.c_char_p, ctypes.c_uint32]),
        ("CFStringGetCString", ctypes.c_bool, [_vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]),
        ("CFNumberGetValue", ctypes.c_bool, [_vp, ctypes.c_long, _vp]),
        ("CFBooleanGetValue", ctypes.c_bool, [_vp]),
        ("CFGetTypeID", ctypes.c_ulong, [_vp]),
        ("CFStringGetTypeID", ctypes.c_ulong, []),
        ("CFNumberGetTypeID", ctypes.c_ulong, []),
        ("CFArrayGetTypeID", ctypes.c_ulong, []),
        ("CFDictionaryGetTypeID", ctypes.c_ulong, []),
        ("CFUUIDCreateString", _vp, [_vp, _vp]),
        ("CFRelease", None, [_vp])):
    _fn = getattr(_CF, _name)
    _fn.restype = _res
    _fn.argtypes = _args

_UTF8 = 0x08000100
_SINT64 = 4
_DOUBLE = 13


def _sl(*names):
    """A SkyLight function by whichever of its spellings this macOS exports."""
    for name in names:
        try:
            return getattr(_SL, name)
        except AttributeError:
            continue
    raise AttributeError(names[0])


_MAIN_CID = _sl("SLSMainConnectionID", "CGSMainConnectionID")
_MAIN_CID.restype = ctypes.c_int
_CURRENT = _sl("SLSManagedDisplayGetCurrentSpace", "CGSManagedDisplayGetCurrentSpace")
_CURRENT.restype = ctypes.c_uint64
_CURRENT.argtypes = [ctypes.c_int, _vp]
_COPY_SPACES = _sl("SLSCopyManagedDisplaySpaces", "CGSCopyManagedDisplaySpaces")
_COPY_SPACES.restype = _vp
_COPY_SPACES.argtypes = [ctypes.c_int]

_KEYS = {}


def _key(name):
    if name not in _KEYS:
        _KEYS[name] = _CF.CFStringCreateWithCString(None, name.encode(), _UTF8)
    return _KEYS[name]


def _get(d, name):
    return _CF.CFDictionaryGetValue(d, _key(name)) if d else None


def _string(ref):
    if not ref or _CF.CFGetTypeID(ref) != _CF.CFStringGetTypeID():
        return None
    buf = ctypes.create_string_buffer(1024)
    if not _CF.CFStringGetCString(ref, buf, 1024, _UTF8):
        return None
    return buf.value.decode("utf-8", "replace")


def _int(ref):
    if not ref or _CF.CFGetTypeID(ref) != _CF.CFNumberGetTypeID():
        return None
    out = ctypes.c_int64()
    _CF.CFNumberGetValue(ref, _SINT64, ctypes.byref(out))
    return out.value


def _double(ref):
    if not ref or _CF.CFGetTypeID(ref) != _CF.CFNumberGetTypeID():
        return None
    out = ctypes.c_double()
    _CF.CFNumberGetValue(ref, _DOUBLE, ctypes.byref(out))
    return out.value


def _items(arr):
    if not arr or _CF.CFGetTypeID(arr) != _CF.CFArrayGetTypeID():
        return []
    return [_CF.CFArrayGetValueAtIndex(arr, i) for i in range(_CF.CFArrayGetCount(arr))]


# --------------------------------------------------------- the window server

_CID = None
_UUID_REFS = {}


def _cid():
    global _CID
    if _CID is None:
        _CID = _MAIN_CID()
    return _CID


def layout():
    """Every display's desktops in the window server's own order, which is
    Mission Control's and the order `space switch-to` counts in:
    [{"uuid", "spaces": [ids], "types": {id: type}, "current"}]. Type 0 is a
    desktop, 4 a native-fullscreen space."""
    arr = _COPY_SPACES(_cid())
    out = []
    if not arr:
        return out
    try:
        for d in _items(arr):
            uuid = _string(_get(d, "Display Identifier"))
            ids, types = [], {}
            for sd in _items(_get(d, "Spaces")):
                sid = _int(_get(sd, "ManagedSpaceID"))
                if not sid:
                    continue
                ids.append(sid)
                types[sid] = _int(_get(sd, "type"))
            current = _int(_get(_get(d, "Current Space"), "ManagedSpaceID"))
            out.append({"uuid": uuid, "spaces": ids, "types": types, "current": current})
    finally:
        _CF.CFRelease(arr)
    return out


for _name, _res, _args in (
        ("CFNumberCreate", _vp, [_vp, ctypes.c_long, _vp]),
        ("CFArrayCreate", _vp, [_vp, ctypes.POINTER(_vp), ctypes.c_long, _vp])):
    _fn = getattr(_CF, _name)
    _fn.restype = _res
    _fn.argtypes = _args
_ARRAY_CALLBACKS = ctypes.addressof(ctypes.c_char.in_dll(_CF, "kCFTypeArrayCallBacks"))
_SPACES_FOR_WINDOWS = _sl("SLSCopySpacesForWindows", "CGSCopySpacesForWindows")
_SPACES_FOR_WINDOWS.restype = _vp
_SPACES_FOR_WINDOWS.argtypes = [ctypes.c_int, ctypes.c_int, _vp]


def window_spaces(wid):
    """The desktops the window server puts one window on: what rift's display
    record reads to decide whether a desktop is occupied."""
    value = ctypes.c_int32(int(wid))
    number = _CF.CFNumberCreate(None, 3, ctypes.byref(value))
    values = (_vp * 1)(number)
    array = _CF.CFArrayCreate(None, values, 1, _ARRAY_CALLBACKS)
    out = []
    try:
        spaces = _SPACES_FOR_WINDOWS(_cid(), 0x7, array)
        if spaces:
            out = [_int(ref) for ref in _items(spaces)]
            _CF.CFRelease(spaces)
    finally:
        _CF.CFRelease(array)
        _CF.CFRelease(number)
    return out


def current_space(uuid):
    """The desktop a display shows, by the window server: the readback rift
    itself made after a teleport until OSAX 1.1.0 replaced it with the
    payload's verdict byte."""
    ref = _UUID_REFS.get(uuid)
    if ref is None:
        ref = _CF.CFStringCreateWithCString(None, uuid.encode(), _UTF8)
        _UUID_REFS[uuid] = ref
    return int(_CURRENT(_cid(), ref))


_ACTIVE_SPACE = _sl("SLSGetActiveSpace", "CGSGetActiveSpace")
_ACTIVE_SPACE.restype = ctypes.c_uint64
_ACTIVE_SPACE.argtypes = [ctypes.c_int]
try:
    _MENU_BAR = _sl("SLSCopyActiveMenuBarDisplayIdentifier", "CGSCopyActiveMenuBarDisplayIdentifier")
    _MENU_BAR.restype = _vp
    _MENU_BAR.argtypes = [ctypes.c_int]
except AttributeError:
    _MENU_BAR = None


def active_space():
    """What rift's `space_target = "focus"` acts on: CGSGetActiveSpace."""
    return int(_ACTIVE_SPACE(_cid()))


def menu_bar_display():
    if _MENU_BAR is None:
        return None
    ref = _MENU_BAR(_cid())
    if not ref:
        return None
    try:
        return _string(ref)
    finally:
        _CF.CFRelease(ref)


def currents():
    return {d["uuid"]: d["current"] for d in layout()}


def order():
    """Every desktop id in global `switch-to` order."""
    return [sid for d in layout() for sid in d["spaces"]]


def global_index(space):
    ids = order()
    return ids.index(space) + 1 if space in ids else None


def display_of(space):
    for d in layout():
        if space in d["spaces"]:
            return d["uuid"]
    return None


def shape(lay=None):
    """The part of the layout a run must leave as it found it: each display's
    desktops in order and the one it shows. Ids are compared within one run
    only; across runs they renumber."""
    lay = layout() if lay is None else lay
    return [{"uuid": d["uuid"], "spaces": list(d["spaces"]), "current": d["current"]} for d in lay]


# ------------------------------------------------------------------ displays

class _Rect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double),
                ("w", ctypes.c_double), ("h", ctypes.c_double)]


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


_CG.CGGetActiveDisplayList.restype = ctypes.c_int32
_CG.CGGetActiveDisplayList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                       ctypes.POINTER(ctypes.c_uint32)]
_CG.CGDisplayBounds.restype = _Rect
_CG.CGDisplayBounds.argtypes = [ctypes.c_uint32]
_CG.CGMainDisplayID.restype = ctypes.c_uint32
_CG.CGWindowListCopyWindowInfo.restype = _vp
_CG.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
_CG.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool
_CG.CGRectMakeWithDictionaryRepresentation.argtypes = [_vp, ctypes.POINTER(_Rect)]
_CG.CGEventCreate.restype = _vp
_CG.CGEventCreate.argtypes = [_vp]
_CG.CGEventGetLocation.restype = _Point
_CG.CGEventGetLocation.argtypes = [_vp]

try:
    _CS = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ColorSync.framework/ColorSync")
    _UUID_OF = _CS.CGDisplayCreateUUIDFromDisplayID
except (OSError, AttributeError):
    _UUID_OF = getattr(_CG, "CGDisplayCreateUUIDFromDisplayID", None)
if _UUID_OF is not None:
    _UUID_OF.restype = _vp
    _UUID_OF.argtypes = [ctypes.c_uint32]


def displays():
    """[{"id", "uuid", "bounds": [x, y, w, h], "main"}] for every active
    display, in the global top-left-origin space window frames use. Full
    bounds, menu bar and Dock included -- rift's `frame` is the visible one."""
    ids = (ctypes.c_uint32 * 16)()
    count = ctypes.c_uint32()
    if _CG.CGGetActiveDisplayList(16, ids, ctypes.byref(count)) != 0:
        return []
    main = _CG.CGMainDisplayID()
    out = []
    for i in range(count.value):
        did = ids[i]
        b = _CG.CGDisplayBounds(did)
        uuid = None
        if _UUID_OF is not None:
            ref = _UUID_OF(did)
            if ref:
                sref = _CF.CFUUIDCreateString(None, ref)
                uuid = _string(sref)
                if sref:
                    _CF.CFRelease(sref)
                _CF.CFRelease(ref)
        out.append({"id": int(did), "uuid": uuid, "main": did == main,
                    "bounds": [round(b.x), round(b.y), round(b.w), round(b.h)]})
    return out


def display_signature():
    """What two recordings must share to be compared: the display set's sizes
    and arrangement, not its ids."""
    parts = []
    for d in sorted(displays(), key=lambda d: (not d["main"], d["bounds"][0])):
        x, y, w, h = d["bounds"]
        parts.append("%dx%d@%d,%d%s" % (w, h, x, y, "*" if d["main"] else ""))
    return " ".join(parts)


def pointer():
    event = _CG.CGEventCreate(None)
    if not event:
        return None
    try:
        p = _CG.CGEventGetLocation(event)
        return [round(p.x), round(p.y)]
    finally:
        _CF.CFRelease(event)


def post_pointer(x, y):
    """Move the pointer, the one input the harness gives the guest's session:
    a Dock on a fullscreen space reveals itself when the pointer reaches its
    edge, so every Dock reading is taken with the pointer well away from it."""
    run([MTOOL, "move", str(int(x)), str(int(y))], timeout=5)


# ------------------------------------------------------------------- windows

def window_list(owner=None, numbers=None):
    """CGWindowList, every window on screen or not, as dicts. Metadata only, so
    it needs no Screen Recording grant."""
    arr = _CG.CGWindowListCopyWindowInfo(0, 0)
    out = []
    if not arr:
        return out
    try:
        for d in _items(arr):
            name = _string(_get(d, "kCGWindowOwnerName")) or ""
            number = _int(_get(d, "kCGWindowNumber"))
            if owner is not None and name != owner:
                continue
            if numbers is not None and number not in numbers:
                continue
            rect = _Rect()
            bounds = _get(d, "kCGWindowBounds")
            if bounds:
                _CG.CGRectMakeWithDictionaryRepresentation(bounds, ctypes.byref(rect))
            onscreen = _get(d, "kCGWindowIsOnscreen")
            out.append({
                "number": number,
                "pid": _int(_get(d, "kCGWindowOwnerPID")),
                "owner": name,
                "name": _string(_get(d, "kCGWindowName")) or "",
                "layer": _int(_get(d, "kCGWindowLayer")),
                "alpha": round(_double(_get(d, "kCGWindowAlpha")) or 0.0, 3),
                "onscreen": bool(onscreen and _CF.CFBooleanGetValue(onscreen)),
                "bounds": [round(rect.x), round(rect.y), round(rect.w), round(rect.h)],
            })
    finally:
        _CF.CFRelease(arr)
    return out


def dock_display():
    """The display Dock's bar lives on, from Dock's own layer-20 window, which
    spans the whole of that display. With the Dock at the left edge it sits
    on whichever display is leftmost, not necessarily the main one."""
    bars = [w for w in window_list(owner="Dock") if w["layer"] == 20]
    for w in bars:
        for d in displays():
            if w["bounds"] == d["bounds"]:
                return d, w
    return None, (bars[0] if bars else None)


def dock_orientation():
    code, out, _ = run(["/usr/bin/defaults", "read", "com.apple.dock", "orientation"], timeout=5)
    value = out.strip() if code == 0 else ""
    return value if value in ("left", "right", "bottom") else "bottom"


def dock_prefs():
    """The Dock settings other harnesses change between runs (screen-geometry
    moves it between edges and hides it), as `defaults` has them; None where
    the key is unset and macOS's default applies."""
    out = {}
    for key in ("orientation", "autohide", "tilesize", "magnification", "largesize"):
        code, value, _ = run(["/usr/bin/defaults", "read", "com.apple.dock", key], timeout=5)
        out[key] = value.strip() if code == 0 else None
    return out


# ---------------------------------------------------------------- the screen

def _read_bmp(path):
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:2] != b"BM":
        raise ValueError("not a BMP")
    offset = struct.unpack_from("<I", data, 10)[0]
    header = struct.unpack_from("<I", data, 14)[0]
    width, height = struct.unpack_from("<ii", data, 18)
    bpp = struct.unpack_from("<H", data, 28)[0]
    compression = struct.unpack_from("<I", data, 30)[0]
    if bpp not in (24, 32):
        raise ValueError("unsupported BMP depth %d" % bpp)
    shifts = None
    if compression in (3, 6) and header >= 52:
        masks = struct.unpack_from("<III", data, 54)
        shifts = []
        for mask in masks:
            shift = 0
            while mask and not (mask >> shift) & 1:
                shift += 1
            shifts.append(shift)
    bottom_up = height > 0
    height = abs(height)
    stride = ((width * bpp + 31) // 32) * 4
    step = bpp // 8

    def pixel(x, y):
        row = (height - 1 - y) if bottom_up else y
        i = offset + row * stride + x * step
        if shifts:
            value = struct.unpack_from("<I", data, i)[0] if step == 4 else \
                data[i] | (data[i + 1] << 8) | (data[i + 2] << 16)
            return tuple((value >> s) & 0xFF for s in shifts)
        return data[i + 2], data[i + 1], data[i]

    return width, height, pixel


def capture(region, path):
    """A screenshot of one region, as (width, height, pixel(x, y) -> rgb)."""
    x, y, w, h = region
    png, bmp = path + ".png", path + ".bmp"
    for stale in (png, bmp):
        try:
            os.remove(stale)
        except OSError:
            pass
    run(["/usr/sbin/screencapture", "-x", "-R%d,%d,%d,%d" % (x, y, w, h), png], timeout=15)
    run(["/usr/bin/sips", "-s", "format", "bmp", png, "--out", bmp], timeout=15)
    return _read_bmp(bmp)


def dock_strip_rows(display, orientation, path, depth=130, band=44, gap=20):
    """How many lines across the Dock's edge look like a Dock is drawn there.

    The Dock is a strip of icons along one edge. Each line across that edge is
    compared between the band where the Dock would be and the band just
    beyond it: over a plain background -- a fullscreen document, or the
    wallpaper -- the two agree; where the Dock is drawn they differ by its
    glass and its icons. The count of differing lines is roughly the Dock's
    length when it is up and close to zero when it is hidden, whatever is
    behind it, which is what lets one reading serve both a desktop and a
    fullscreen space."""
    bx, by, bw, bh = display["bounds"]
    if orientation == "bottom":
        region = (bx, by + bh - depth, bw, depth)
    elif orientation == "right":
        region = (bx + bw - depth, by, depth, bh)
    else:
        region = (bx, by, depth, bh)
    width, height, pixel = capture(region, path)
    scale = width / float(region[2]) if region[2] else 1.0

    def mean(points):
        total = [0, 0, 0]
        for p in points:
            r, g, b = pixel(*p)
            total[0] += r
            total[1] += g
            total[2] += b
        n = float(len(points)) or 1.0
        return [t / n for t in total]

    rows = 0
    lines = 0
    edge = int(6 * scale)
    inner = (edge, edge + int(band * scale))
    outer = (edge + int((band + gap) * scale), edge + int((2 * band + gap) * scale))
    if orientation == "bottom":
        span = range(int(60 * scale), width - int(60 * scale), max(1, int(2 * scale)))
        for x in span:
            lines += 1
            near = mean([(x, height - 1 - d) for d in range(inner[0], inner[1], 2)])
            far = mean([(x, height - 1 - d) for d in range(outer[0], outer[1], 2)])
            if sum(abs(a - b) for a, b in zip(near, far)) > 36:
                rows += 1
    else:
        span = range(int(60 * scale), height - int(60 * scale), max(1, int(2 * scale)))
        for y in span:
            lines += 1
            if orientation == "right":
                near = mean([(width - 1 - d, y) for d in range(inner[0], inner[1], 2)])
                far = mean([(width - 1 - d, y) for d in range(outer[0], outer[1], 2)])
            else:
                near = mean([(d, y) for d in range(inner[0], inner[1], 2)])
                far = mean([(d, y) for d in range(outer[0], outer[1], 2)])
            if sum(abs(a - b) for a, b in zip(near, far)) > 36:
                rows += 1
    return {"rows": rows, "lines": lines, "region": list(region)}


# --------------------------------------------------------------- Mach-O bits

def arm64e_slices(path):
    """Every arm64 slice of a fat binary as (cpusubtype & 0xffffff, caps byte).
    The caps byte is what `patch_loader_pac_abi` copies from Dock into the
    loader: a loader whose byte differs from the running Dock's has the
    thread it spawns there rejected."""
    out = []
    try:
        with open(path, "rb") as fh:
            head = fh.read(8 + 20 * 16)
    except OSError:
        return None
    if len(head) < 8:
        return None
    magic, count = struct.unpack_from(">II", head, 0)
    if magic != 0xCAFEBABE:
        if struct.unpack_from("<I", head, 0)[0] == 0xFEEDFACF:
            cputype, subtype = struct.unpack_from("<Ii", head, 4)
            if cputype == 16777228:
                out.append({"subtype": subtype & 0xFFFFFF, "caps": (subtype >> 24) & 0xFF})
        return out
    for i in range(min(count, 16)):
        cputype, subtype = struct.unpack_from(">II", head, 8 + 20 * i)
        if cputype == 16777228:
            out.append({"subtype": subtype & 0xFFFFFF, "caps": (subtype >> 24) & 0xFF})
    return out


def plist_version(path):
    try:
        with open(path) as fh:
            text = fh.read()
    except OSError:
        return None
    after = text.split("<key>CFBundleVersion</key>", 1)
    if len(after) < 2:
        return None
    value = after[1].split("<string>", 1)
    if len(value) < 2:
        return None
    return value[1].split("</string>", 1)[0].strip()


def signature(path):
    """What codesign says about how a file is signed, reduced to the fields
    SA-03 is about: ad-hoc or not, and whether the hardened runtime is on."""
    code, out, err = run(["/usr/bin/codesign", "-dv", "--verbose=2", path], timeout=20)
    text = out + err
    flags = ""
    for line in text.splitlines():
        if "flags=" in line:
            flags = line.split("flags=", 1)[1].strip()
    return {
        "signed": code == 0,
        "adhoc": "Signature=adhoc" in text,
        "runtime": "runtime" in flags,
        "flags": flags,
        "team": next((l.split("=", 1)[1] for l in text.splitlines() if l.startswith("TeamIdentifier=")), None),
    }
