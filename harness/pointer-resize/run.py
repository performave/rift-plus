#!/usr/bin/env python3
"""pointer-resize: modifier move and resize, edge resize, and resize under load.

The display battery never touches the pointer, so it passes a build that has
broken every mouse gesture -- which the v0.5.10 merge did, by taking
upstream's event-tap mask without `*MouseDragged` (DR-24). This drives the
gestures the way a hand does, with `mtool` posting real CGEvents in the guest,
and reads back what the window server shows: every gesture's effect as the
movement of each window's edges, relative to where they were when it began,
plus what rift's flight recorder says it claimed, decided and wrote.

On the host (each wraps scripts/vm-exec, which queues on the VM lock):

    run.py --baseline       record baseline/<rift --version>/recording.json
    run.py --check          compare the guest's build with the newest baseline
    run.py --selftest-live  inject wrong expectations into real gestures
    run.py --probe          the environment facts the harness relies on
    run.py --selftest       offline: prove the comparison fails on regressions
    run.py --save LOG       save the recording in a captured vm-exec log
    run.py --judge LOG      compare the recording in a captured log, offline

In the guest, through vm-exec, the same flags do the work themselves:

    HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/pointer-resize \\
        harness/pointer-resize/run.py --check [--only float,edge]

See README.md for what is covered, what is not, and the false failures.
"""
import argparse
import ctypes
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
# vm-exec puts this script at ~/rift-harness/harness/run.py and the pushed
# directory beside it as pointer-resize/; on the host the script sits inside
# the directory itself.
ROOT = HERE if os.path.isdir(os.path.join(HERE, "fixtures")) else os.path.join(HERE, "pointer-resize")
FIXTURES = os.path.join(ROOT, "fixtures")
BASELINES = os.path.join(ROOT, "baseline")
HOME = os.path.expanduser("~")
BIN = f"{HOME}/rift-harness/bin"
CLI = f"{BIN}/rift-cli"
RIFT = f"{BIN}/rift"
MTOOL = f"{BIN}/mtool"
DTOOL = f"{BIN}/dtool"
LAGGY = f"{BIN}/laggyapp"
# Outside the pushed directory, which vm-exec rsyncs with --delete.
WORK = f"{HOME}/rift-harness/pointer-resize"
IN_GUEST = os.path.exists(CLI)

BEGIN = "===POINTER-RESIZE-RECORDING-BEGIN==="
END = "===POINTER-RESIZE-RECORDING-END==="
# vm-exec's own verdict on the guest after a run. A run that left rift dead
# measured nothing anyone should trust, whatever it printed.
VM_DEAD = "rift is NOT running after this run"
VM_REVIVED = "rift was NOT running in the guest; restarting it before this run"
SCHEMA = 1

# Geometry tolerances, in pixels. A fast app lands exactly where it is sent,
# give or take the layout's rounding; laggyapp applies writes late and out of
# turn, and resize-direction-test.py's 30px was what separated its noise from
# the ratchet.
TOL_FAST = 10
TOL_SLOW = 30
FAST_APP = [LAGGY, "0", "1000"]          # never stalls: applies a frame at once
SLOW_APP = [LAGGY, "120", "60"]          # laggyapp's own default bursts
# What the developer's config sets and every expectation below assumes:
# Cmd+Alt, left button moves, right button resizes, edge grabs on, no
# animation. Anything different is set for the run and put back after.
WANT_MOUSE = {"modifier": "Alt + Meta", "action1": "move", "action2": "resize",
              "edge_resize": True, "edge_grab_px": 8.0, "takeover_float_drags": False}


class Skip(Exception):
    """A precondition did not hold; the scenario measured nothing."""


class Broken(Exception):
    """The run cannot continue without leaving the guest in a state nobody
    chose; stop, restore, and fail loudly."""


# ---------------------------------------------------------------- primitives

def run(argv, timeout=30):
    """(status, stdout) of one command, no shell: rift-cli and dtool are called
    hundreds of times a run, and a login shell per call costs more than the
    call."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip()
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError as exc:
        return 127, str(exc)


def query(*args):
    rc, out = run([CLI, "query", *args])
    if rc != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def execute(*args, timeout=30):
    return run([CLI, "execute", *args], timeout=timeout)


def rift_version():
    return run([RIFT, "--version"])[1].replace("rift ", "").strip()


def rift_pid():
    rc, out = run(["/usr/bin/pgrep", "-f", f"^{RIFT}$"])
    pids = [int(p) for p in out.split()] if rc == 0 else []
    return pids[0] if len(pids) == 1 else None


def live_frames():
    """Window-server id -> (x, y, w, h) for every on-screen layer-0 window,
    and the ids front to back: `dtool frames` lists them in the window
    server's own order, which is what decides the window under a press."""
    frames, order = {}, []
    for line in run([DTOOL, "frames"])[1].splitlines():
        parts = line.split()
        if len(parts) == 5:
            try:
                frames[int(parts[0])] = tuple(int(float(v)) for v in parts[1:])
                order.append(int(parts[0]))
            except ValueError:
                continue
    return frames, order


def displays():
    return query("displays") or []


def main_display():
    """The display the fixture lives on: the one at the origin, which in the
    guest is the built-in panel (the probe display sits at negative x)."""
    for d in displays():
        if (d.get("frame") or {}).get("origin", {}).get("x") in (0, 0.0):
            return d
    return None


def windows_on(space):
    return query("windows", "--space-id", str(space)) or []


def rect(frame_json):
    o, s = (frame_json or {}).get("origin", {}), (frame_json or {}).get("size", {})
    return (round(o.get("x", 0)), round(o.get("y", 0)),
            round(s.get("width", 0)), round(s.get("height", 0)))


def focus(win):
    wid = win.get("id") or {}
    arg = json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")})
    rc, out = execute("window", "focus", "--window-id", arg)
    return rc == 0 and "success" in out.lower()


def mtool(*args, timeout=90):
    return run([MTOOL, *[str(a) for a in args]], timeout=timeout)


def config_settings():
    rc, out = execute("config", "get")
    try:
        return json.loads(out).get("settings", {})
    except (ValueError, AttributeError):
        return {}


def config_set(key, value):
    """(ok, what rift said). The key and value are positionals: the
    `--key/--value` form the command's own help text gives is refused by the
    CLI (harness/config-compat records that as a verdict of its own)."""
    try:
        r = subprocess.run([CLI, "execute", "config", "set", "--", key, json.dumps(value)],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, str(exc)


# ------------------------------------------------------------------- flags

class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class Keyboard:
    """The modifier keys, posted as the FlagsChanged events a hand makes.

    `mtool` sets modifier flags on the mouse events themselves, which is all
    rift reads -- but a synthetic event posted with flags latches them in the
    synthetic event state, and every later event created without flags of its
    own inherits them (docs/tracing.md, "Useful switches"). A plain drag after
    a Cmd+Alt one then arrives as a Cmd+Alt drag, and an edge-resize test is
    silently a modifier-resize test. The guest has been found with Cmd latched
    by an earlier run before this harness posted anything. So every gesture
    is bracketed the way a hand brackets it -- the keys go down before the
    press and up after the release -- and the latched state is read back
    before the next gesture is trusted.
    """

    CMD, ALT, CTRL, SHIFT = 0x100000, 0x080000, 0x040000, 0x020000
    MASK = CMD | ALT | CTRL | SHIFT
    # Left-hand keys: virtual keycode and the device-dependent flag bit a
    # real key sets beside the generic one.
    KEYS = [("cmd", 55, CMD, 0x08), ("alt", 58, ALT, 0x20),
            ("ctrl", 59, CTRL, 0x01), ("shift", 56, SHIFT, 0x02)]
    FLAGS_CHANGED, HID_TAP = 12, 0
    COMBINED, HID_SYSTEM = 0, 1

    def __init__(self):
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventSetType.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CGEventSourceFlagsState.restype = ctypes.c_uint64
        cg.CGEventSourceFlagsState.argtypes = [ctypes.c_int32]
        cg.CGEventCreate.restype = ctypes.c_void_p
        cg.CGEventCreate.argtypes = [ctypes.c_void_p]
        cg.CGEventGetLocation.restype = CGPoint
        cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cg, self.cf = cg, cf
        self.held = set()

    @staticmethod
    def names(mods):
        return {"alt" if m == "opt" else m for m in (mods or "").replace("+", " ").split() if m}

    def _post(self, keycode, down, flags):
        e = self.cg.CGEventCreateKeyboardEvent(None, keycode, down)
        if not e:
            return
        self.cg.CGEventSetType(e, self.FLAGS_CHANGED)
        self.cg.CGEventSetFlags(e, flags | 0x100)   # 0x100: non-coalesced, as real ones are
        self.cg.CGEventPost(self.HID_TAP, e)
        self.cf.CFRelease(e)
        time.sleep(0.015)

    def _flags(self, held):
        f = 0
        for name, _code, generic, device in self.KEYS:
            if name in held:
                f |= generic | device
        return f

    def hold(self, mods):
        """Press and release keys until exactly `mods` are held."""
        want = self.names(mods)
        for name, code, _g, _d in reversed(self.KEYS):
            if name in self.held and name not in want:
                self.held.discard(name)
                self._post(code, False, self._flags(self.held))
        for name, code, _g, _d in self.KEYS:
            if name in want and name not in self.held:
                self.held.add(name)
                self._post(code, True, self._flags(self.held))

    def release_all(self):
        """Let go of everything, and say so even when nothing was held: the
        latched state is not this harness's alone to know about."""
        self.hold("")
        self._post(55, False, 0)

    def latched(self):
        """Modifier bits the synthetic event state carries, combined and HID."""
        return (int(self.cg.CGEventSourceFlagsState(self.COMBINED) & self.MASK),
                int(self.cg.CGEventSourceFlagsState(self.HID_SYSTEM) & self.MASK))

    def cursor(self):
        e = self.cg.CGEventCreate(None)
        if not e:
            return None
        p = self.cg.CGEventGetLocation(e)
        self.cf.CFRelease(e)
        return (round(p.x), round(p.y))


class Poster:
    """`mtool spam`, `mtool thrash` and a fast drag, with the timing kept.

    mtool paces its events with usleep, and inside the guest's Aqua-session
    LaunchAgent an 8 ms sleep takes about 41 ms (timer coalescing;
    `taskpolicy -l 0 -t 0` does not lift it). `mtool spam 8` therefore runs
    near three cycles a second, and the rate DR-21 is about -- eight or nine,
    where one press's writes and notifications are still in flight across the
    next -- is never reached. This posts the same CGEvents through the same
    calls, in the same sequences (thrash draws from libc's random() seeded 1,
    as mtool does), but waits by spinning on the clock instead of sleeping.
    Every gesture's achieved rate is read back from the tap's own acts, so a
    gesture that missed its rate fails instead of passing on a gentler test.
    """

    TYPES = {("left", "down"): 1, ("left", "up"): 2, ("right", "down"): 3, ("right", "up"): 4,
             ("left", "drag"): 6, ("right", "drag"): 7}
    MOVED = 5

    def __init__(self, kb):
        self.cg, self.cf = kb.cg, kb.cf
        self.cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        self.cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint,
                                                    ctypes.c_uint32]
        self.libc = ctypes.CDLL(None)
        self.libc.random.restype = ctypes.c_long
        self.libc.srandom.argtypes = [ctypes.c_uint]

    def post(self, kind, x, y, button, flags):
        t = self.MOVED if kind == "moved" else self.TYPES[(button, kind)]
        e = self.cg.CGEventCreateMouseEvent(None, t, CGPoint(float(x), float(y)),
                                            1 if button == "right" else 0)
        if not e:
            return
        if flags:
            self.cg.CGEventSetFlags(e, flags)
        self.cg.CGEventPost(Keyboard.HID_TAP, e)
        self.cf.CFRelease(e)

    @staticmethod
    def flags(mods):
        f = 0
        for name, _code, generic, _device in Keyboard.KEYS:
            if name in Keyboard.names(mods):
                f |= generic
        return f

    def _wait(self, until):
        while time.perf_counter() < until:
            pass

    def spam(self, x, y, amp, cycles, cps, mods, button):
        """mtool spam: out and back to the anchor, alternating direction."""
        f, period = self.flags(mods), 1.0 / cps
        self.post("moved", x, y, button, f)
        t = time.perf_counter() + 0.02
        self._wait(t)
        for c in range(cycles):
            to = amp if c % 2 == 0 else -amp
            self.post("down", x, y, button, f)
            for i in (1, 2, 3, 2, 1, 0):
                self.post("drag", x + to * i / 3.0, y, button, f)
                t += period / 8
                self._wait(t)
            self.post("up", x, y, button, f)
            t += period / 4
            self._wait(t)
        return (0, 0)

    def thrash(self, x, y, amp, cycles, cps, mods, button):
        """mtool thrash: releases mid-swing, every distance and pause drawn from
        random() seeded 1; returns where the pointer was let go, relative."""
        f, period = self.flags(mods), int(1000000.0 / cps)
        self.libc.srandom(1)
        rnd = self.libc.random
        self.post("moved", x, y, button, f)
        t = time.perf_counter() + 0.02
        self._wait(t)
        at = 0.0
        for _ in range(cycles):
            self.post("down", x + at, y, button, f)
            steps = 1 + (rnd() % 5)
            to = at
            for _ in range(steps):
                to = ((rnd() % 2001) / 1000.0 - 1.0) * amp
                self.post("drag", x + to, y, button, f)
                t += ((period // 16) + (rnd() % (period // 8 + 1))) / 1e6
                self._wait(t)
            self.post("up", x + to, y, button, f)
            at = to
            t += ((period // 4) + (rnd() % (period // 2 + 1))) / 1e6
            self._wait(t)
        return (round(at), 0)

    def sweep(self, x, y, legs, step_ms, mods, button):
        """One press, a horizontal polyline of offsets at one event every
        `step_ms`, one release: what `mtool path` does, at the rate asked."""
        f = self.flags(mods)
        self.post("moved", x, y, button, f)
        t = time.perf_counter() + 0.06
        self._wait(t)
        self.post("down", x, y, button, f)
        t += 0.04
        self._wait(t)
        at, n = 0.0, 0
        for to in legs:
            steps = max(1, int(abs(to - at) / 4))     # 4px a step
            for i in range(1, steps + 1):
                self.post("drag", x + at + (to - at) * i / steps, y, button, f)
                n += 1
                t += step_ms / 1000.0
                self._wait(t)
            at = to
        t += 0.04
        self._wait(t)
        self.post("up", x + at, y, button, f)
        return (round(at), 0), n


# ------------------------------------------------------------------- trace

TAP_TYPES = {1: "LeftMouseDown", 2: "LeftMouseUp", 3: "RightMouseDown", 4: "RightMouseUp",
             5: "MouseMoved", 6: "LeftMouseDragged", 7: "RightMouseDragged",
             10: "KeyDown", 11: "KeyUp", 12: "FlagsChanged"}


def tap_type(name):
    """The tap act names the event type by its Debug form, `CGEventType(3)`;
    a rewrite that names it differently still reads."""
    m = re.match(r"CGEventType\((\d+)\)", str(name or ""))
    return TAP_TYPES.get(int(m.group(1)), str(name)) if m else str(name)


def ev_kind(body):
    if isinstance(body, str):
        return body
    if isinstance(body, dict) and len(body) == 1:
        return next(iter(body))
    return "?"


# `--keep-traces DIR`: the flight-recorder dumps a run reads are moved to DIR
# in the guest instead of deleted, for reading a failure by hand.
KEEP_TRACES = None


class Trace:
    """One flight-recorder dump, parsed, with the ring's clock tied to the wall
    clock. The ring is always on and is a ring: it is sliced by time, never by
    line index (docs/tracing.md)."""

    def __init__(self, path, since_wall=None):
        self.path = path
        before = time.time()
        rc, _ = execute("trace", "dump", path, timeout=90)
        # The dump stamps the ring's clock when it starts writing; the CLI's
        # round trip to that point is a few milliseconds.
        self.wall = before + 0.015
        self.ok = rc == 0
        self.dumped_at = None
        self.acts, self.evs, self.outs = [], [], []
        if not self.ok:
            return
        floor = None
        try:
            fh = open(path, errors="replace")
        except OSError:
            self.ok = False
            return
        with fh:
            for line in fh:
                if line.startswith("Flight "):
                    try:
                        self.dumped_at = json.loads(line[7:]).get("dumped_at_ms")
                    except ValueError:
                        pass
                    if since_wall is not None and self.dumped_at is not None:
                        floor = self.ring(since_wall)
                elif line.startswith("Act "):
                    try:
                        a = json.loads(line[4:])
                    except ValueError:
                        continue
                    if floor is None or a.get("ms", 0) >= floor:
                        self.acts.append(a)
                elif line.startswith("Ev "):
                    head, _, body = line[3:].partition(" ")
                    try:
                        ms = int(head)
                        if floor is None or ms >= floor:
                            self.evs.append((ms, json.loads(body)))
                    except ValueError:
                        continue
                elif line.startswith("Out "):
                    try:
                        o = json.loads(line[4:])
                    except ValueError:
                        continue
                    if floor is None or o.get("ms", 0) >= floor:
                        self.outs.append(o)
        if KEEP_TRACES:
            # Kept for reading by hand: one file per dump, in the guest.
            kept = os.path.join(KEEP_TRACES, f"{int(time.time() * 1000)}-{os.path.basename(path)}")
            try:
                os.makedirs(KEEP_TRACES, exist_ok=True)
                os.replace(path, kept)
            except OSError:
                pass
            return
        try:
            os.remove(path)
        except OSError:
            pass

    def ring(self, wall):
        """The ring's ms clock at a wall-clock instant."""
        if self.dumped_at is None:
            return None
        return self.dumped_at - (self.wall - wall) * 1000.0

    def window(self, t0, t1):
        a, b = self.ring(t0), self.ring(t1)
        if a is None:
            return [], [], []
        return ([x for x in self.acts if a <= x.get("ms", -1) <= b],
                [x for x in self.evs if a <= x[0] <= b],
                [x for x in self.outs if a <= x.get("ms", -1) <= b])


# ---------------------------------------------------------------- geometry

EDGES = ("l", "r", "t", "b")


def edges_of(f):
    x, y, w, h = f
    return {"l": x, "r": x + w, "t": y, "b": y + h}


def overlap(a, b):
    """How far two frames overlap, as the smaller of the two spans; 0 apart."""
    if not a or not b:
        return 0
    ox = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    oy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return min(ox, oy) if ox > 0 and oy > 0 else 0


def max_overlap(frames, roles):
    roles = [r for r in roles if frames.get(r)]
    worst = 0
    for i, a in enumerate(roles):
        for b in roles[i + 1:]:
            worst = max(worst, overlap(frames[a], frames[b]))
    return worst


def inside(pt, f):
    return f is not None and f[0] <= pt[0] < f[0] + f[2] and f[1] <= pt[1] < f[1] + f[3]


# ------------------------------------------------------------- the fixture

class Fixture:
    """The windows this harness opens, and nothing else.

    It never touches a window it did not start: the guest is shared, and the
    only state it may leave behind is none. Windows are found by the pid of
    the process that owns them, on every desktop rather than the shown one.
    """

    def __init__(self):
        self.procs = {}          # pid -> (Popen, label)
        self.spawned = set()     # every pid ever started, for the leftover check

    def spawn(self, argv, label, wait=15.0):
        p = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        self.procs[p.pid] = (p, label)
        self.spawned.add(p.pid)
        deadline = time.time() + wait
        while time.time() < deadline:
            w = self.window(p.pid)
            if w is not None:
                return w
            time.sleep(0.4)
        return None

    def window(self, pid):
        for d in displays():
            for sid in d.get("space_ids") or [d.get("space")]:
                if sid is None:
                    continue
                for w in windows_on(sid):
                    if (w.get("id") or {}).get("pid") == pid:
                        w["_space"] = sid
                        return w
        return None

    def kill(self, pid):
        p, _ = self.procs.pop(pid, (None, None))
        if p is None:
            return
        try:
            p.terminate()
            p.wait(timeout=3)
        except Exception:
            try:
                p.kill()
                p.wait(timeout=3)
            except Exception:
                pass

    def kill_all(self):
        for pid in list(self.procs):
            self.kill(pid)

    def leftovers(self, pids):
        """Windows of ours rift still lists anywhere."""
        left = []
        for d in displays():
            for sid in d.get("space_ids") or []:
                left += [w for w in windows_on(sid) if (w.get("id") or {}).get("pid") in pids]
        return left


def record_of(win):
    pid, idx = win["id"]["pid"], win["id"]["idx"]
    return next((w for w in windows_on(win["_space"])
                 if w["id"]["pid"] == pid and w["id"]["idx"] == idx), None)


def set_floating(win, floating, tries=5):
    """Toggle a window until rift reports the state asked for. `toggle-float`
    acts on whatever is focused, and focus lands a beat after the command
    reports success -- a long beat for laggyapp, whose accessibility answers
    queue behind its stalls -- so the toggle waits until rift reports the
    window focused, and each toggle is checked rather than trusted. Toggled
    early, it untiles whichever window had focus before."""
    for _ in range(tries):
        now = record_of(win)
        if now is None:
            return False
        if bool(now.get("is_floating")) == floating and bool(now.get("is_tiled")) != floating:
            return True
        if not focus(now):
            time.sleep(0.5)
            continue
        deadline = time.time() + 4
        while time.time() < deadline:
            now = record_of(win)
            if now is not None and now.get("is_focused"):
                break
            time.sleep(0.2)
        else:
            continue
        time.sleep(0.3)
        execute("window", "toggle-float")
        time.sleep(0.7)
    now = record_of(win)
    return now is not None and bool(now.get("is_floating")) == floating


class Scene:
    """The windows of one fixture, by role, and which of them are tiled."""

    def __init__(self, name, wins, tiles, tol):
        self.name = name
        self.wins = wins
        self.tiles = list(tiles)
        self.tol = tol
        self.wsid = {r: w["window_server_id"] for r, w in wins.items()}
        self.ident = {(w["id"]["pid"], w["id"]["idx"]): r for r, w in wins.items()}
        self.by_idx = {w["id"]["idx"]: r for r, w in wins.items()}
        self.gestures = []

    def frames(self):
        live, order = live_frames()
        return {r: live.get(s) for r, s in self.wsid.items()}, order, live


# ---------------------------------------------------------------- gestures

def press_point(spec, frames):
    """Where a gesture presses, from the live frames when it starts."""
    kind = spec["press"][0]
    if kind == "frac":
        _, fx, fy = spec["press"]
        x, y, w, h = frames[spec["target"]]
        return (round(x + w * fx), round(y + h * fy))
    if kind == "gutter-x":
        # Halfway across the gap between `a` (left) and `b` (right), level
        # with the middle of the stretch they share.
        _, a, b = spec["press"]
        fa, fb = frames[a], frames[b]
        top, bot = max(fa[1], fb[1]), min(fa[1] + fa[3], fb[1] + fb[3])
        return (round((fa[0] + fa[2] + fb[0]) / 2), round((top + bot) / 2))
    if kind == "gutter-y":
        _, a, b = spec["press"]
        fa, fb = frames[a], frames[b]
        left, right = max(fa[0], fb[0]), min(fa[0] + fa[2], fb[0] + fb[2])
        return (round((left + right) / 2), round((fa[1] + fa[3] + fb[1]) / 2))
    if kind == "corner":
        _, a, b, c = spec["press"]
        fa, fb, fc = frames[a], frames[b], frames[c]
        return (round((fa[0] + fa[2] + fb[0]) / 2), round((fb[1] + fb[3] + fc[1]) / 2))
    if kind == "inset-right":
        # `off` pixels inside the window's right edge, halfway down.
        _, role, off = spec["press"]
        x, y, w, h = frames[role]
        return (x + w - off, y + h // 2)
    if kind == "rim-right":
        # `off` pixels outside the right edge: the app's own resize zone.
        _, role, off = spec["press"]
        x, y, w, h = frames[role]
        return (x + w + off, y + h // 2)
    raise ValueError(f"unknown press {kind}")


def motion_args(spec, pt, frames):
    """mtool's argument list, the presses and dragged events it will post, and
    where the pointer will have travelled to, for a gesture spec."""
    m = spec["motion"]
    mods, button = spec.get("mods", ""), spec.get("button", "left")
    x, y = pt
    kind = m[0]
    if kind == "drag":
        _, dx, dy, steps = m
        dx = dx(frames) if callable(dx) else dx
        dy = dy(frames) if callable(dy) else dy
        return (["drag", x, y, x + dx, y + dy, mods, steps, button], 1, steps, (dx, dy))
    if kind == "path":
        _, legs, steps = m
        legs = legs(frames) if callable(legs) else legs
        return (["path", x, y, ",".join(str(int(v)) for v in legs), mods, steps, button],
                1, len(legs) * steps, (legs[-1], 0))
    if kind == "wiggle":
        _, amp, reversals, steps = m
        end = amp if reversals % 2 else 0
        return (["wiggle", x, y, amp, reversals, mods, steps, button], 1, reversals * steps, (end, 0))
    if kind == "spam":
        _, amp, cycles, cps = m
        return (["spam", x, y, amp, cycles, cps, mods, button], cycles, cycles * 6, (0, 0))
    if kind == "thrash":
        # Releases mid-swing at seeded random distances; the travel is only
        # known afterwards, from where the pointer ended up.
        _, amp, cycles, cps = m
        return (["thrash", x, y, amp, cycles, cps, mods, button], cycles, None, None)
    if kind == "sweep":
        _, legs, step_ms = m
        n = 0
        at = 0
        for to in legs:
            n += max(1, int(abs(to - at) / 4))
            at = to
        return (["sweep", x, y, ",".join(str(v) for v in legs), step_ms, mods, button], 1, n,
                (legs[-1], 0))
    raise ValueError(f"unknown motion {kind}")


def post_motion(poster, argv):
    """Spam, thrash and sweep through the precise poster; the rest through
    mtool. Returns (status, what it said)."""
    kind = argv[0]
    if kind in ("spam", "thrash") and poster is not None:
        _, x, y, amp, cycles, cps, mods, button = argv
        fn = poster.spam if kind == "spam" else poster.thrash
        end = fn(x, y, float(amp), int(cycles), float(cps), mods, button)
        return 0, f"{kind} (precise) {cycles} cycles at {cps}/s, let go at {end}"
    if kind == "sweep" and poster is not None:
        _, x, y, legs, step_ms, mods, button = argv
        end, n = poster.sweep(x, y, [float(v) for v in legs.split(",")], float(step_ms), mods, button)
        return 0, f"sweep (precise) {n} events every {step_ms}ms, let go at {end}"
    return mtool(*argv)


class Sampler(threading.Thread):
    """The window server's frames of one scene, polled through a gesture and
    its settling. A before-and-after pair cannot see a layout that was wrong
    for half a second and then put right, and that is still a layout the user
    watched (memory eric-testing-and-workflow-preferences)."""

    def __init__(self, wsids):
        super().__init__(daemon=True)
        self.wsids = dict(wsids)
        self.samples = []
        self.stopped = False

    def run(self):
        while not self.stopped:
            live, _ = live_frames()
            self.samples.append((time.time(), {r: live.get(s) for r, s in self.wsids.items()}))
            time.sleep(0.03)

    def stop(self):
        self.stopped = True
        self.join(timeout=3)

    def wait_settled(self, released, stable, minimum, maximum):
        """Seconds from the release to the last frame change, once the frames
        have held still for `stable` seconds -- not before `minimum`, since a
        refusal is learnt only after rift's 250ms settling window -- or
        `maximum` if they never do."""
        while True:
            now = time.time()
            last = released
            samples = list(self.samples)
            for (_, fa), (tb, fb) in zip(samples, samples[1:]):
                if fa != fb and tb > last:
                    last = tb
            if now - released >= maximum or (now - released >= minimum and now - last >= stable):
                return round((last - released) * 1000), now - released >= maximum
            time.sleep(0.05)


def run_gesture(kb, scene, spec, frames0, poster=None):
    """Post one gesture and wait for the window server to settle; everything
    the trace says about it is read later, once per scenario."""
    pt = press_point(spec, frames0)
    argv, presses, dragged, travel = motion_args(spec, pt, frames0)
    sampler = Sampler(scene.wsid)
    sampler.start()
    time.sleep(0.05)
    kb.hold(spec.get("mods", ""))
    t0 = time.time()
    rc, out = post_motion(poster, argv)
    t1 = time.time()
    kb.release_all()
    latched = kb.latched()
    cursor = kb.cursor()
    slow = spec.get("slow", False)
    settle_ms, timed_out = sampler.wait_settled(
        t1, stable=spec.get("stable", 0.5 if slow else 0.35),
        minimum=spec.get("minimum", 0.4), maximum=spec.get("maximum", 10.0 if slow else 5.0))
    t2 = time.time()
    sampler.stop()
    frames1, _order, _live = scene.frames()
    if travel is None:
        m_end = re.search(r"let go at \((-?\d+), (-?\d+)\)", out or "")
        if m_end:
            travel = (int(m_end.group(1)), int(m_end.group(2)))
        elif cursor is not None:
            travel = (cursor[0] - pt[0], cursor[1] - pt[1])
    return {
        "spec": spec, "press": pt, "argv": argv, "mtool": out, "rc": rc,
        "presses": presses, "dragged": dragged, "travel": travel,
        "t0": t0, "t1": t1, "t2": t2, "latched": latched, "cursor": cursor,
        "frames0": frames0, "frames1": frames1, "samples": sampler.samples,
        "settle_ms": settle_ms, "settle_timed_out": timed_out,
    }


# -------------------------------------------------------------- judgement

def guard(name, ok, detail=""):
    return {"name": name, "ok": bool(ok), "detail": detail}


def delta_metrics(scene, f0, f1, prefix="d"):
    out = {}
    for role in scene.wins:
        a, b = f0.get(role), f1.get(role)
        if not a or not b:
            out[f"{prefix}.{role}.gone"] = 1
            continue
        ea, eb = edges_of(a), edges_of(b)
        for e in EDGES:
            out[f"{prefix}.{role}.{e}"] = eb[e] - ea[e]
    return out


def judge_edges(expect, metrics, tol, prefix="d"):
    """One guard per window the gesture names: every edge it pins within the
    tolerance of what it should have done."""
    guards = []
    for role, want in sorted(expect.items()):
        bad = []
        for e, v in sorted(want.items()):
            if v is None:
                continue
            got = metrics.get(f"{prefix}.{role}.{e}")
            if got is None or abs(got - v) > tol:
                bad.append(f"{e} {int(round(got)):+d} (want {int(round(v)):+d})"
                           if got is not None else f"{e} missing")
        guards.append(guard(f"{'edges' if prefix == 'd' else prefix}.{role}", not bad,
                            "; ".join(bad) if bad else
                            " ".join(f"{e}{metrics.get(f'{prefix}.{role}.{e}'):+d}"
                                     for e, v in sorted(want.items()) if v is not None)))
    return guards


def trace_metrics(tr, scene, obs):
    """What the flight recorder says about one gesture: the events the tap
    consumed, what the reactor began, updated and ended, the frames rift
    wrote, and how it classified the app's reports."""
    m = {}
    acts, evs, outs = tr.window(obs["t0"] - 0.05, obs["t2"] + 0.05)
    # The tap runs on the input thread at event time, so its acts fall
    # inside the posting itself.
    t_acts, _, _ = tr.window(obs["t0"] - 0.05, obs["t1"] + 0.05)
    taps = {}
    for a in t_acts:
        if a.get("kind") != "tap":
            continue
        d = a.get("detail") or []
        if len(d) > 1 and d[1] is True:
            name = tap_type(d[0])
            taps[name] = taps.get(name, 0) + 1
    for name in ("LeftMouseDown", "LeftMouseDragged", "LeftMouseUp",
                 "RightMouseDown", "RightMouseDragged", "RightMouseUp"):
        m[f"tap.{name}"] = taps.get(name, 0)
    # The rate the gesture actually reached, from when the tap saw each event:
    # what reached rift, whatever the poster meant to send.
    def stamps(kinds):
        return [a["ms"] for a in t_acts if a.get("kind") == "tap"
                and (a.get("detail") or [None, None])[1] is True
                and tap_type((a.get("detail") or ["?"])[0]) in kinds]
    downs = stamps(("LeftMouseDown", "RightMouseDown"))
    if len(downs) > 2:
        m["rate.presses_per_s"] = round((len(downs) - 1) * 1000.0 / max(1, downs[-1] - downs[0]), 1)
    drags = stamps(("LeftMouseDragged", "RightMouseDragged"))
    if len(drags) > 2:
        m["rate.drag_gap_ms"] = round(statistics.median(b - a for a, b in zip(drags, drags[1:])), 1)
    # Two vocabularies. Up to 0.5.10-plus.9 a drag was MouseModifierDragBegin
    # or MouseEdgeDragBegin, then MouseModifierDrag {dx, dy} per step with the
    # release's report marked `last`. The merge with upstream (0.8.6-plus.1)
    # records the press as ModifierMouseDown {action} or EdgeMouseDown, each
    # step as DragMotion {point}, and the release as MouseUp, which carries the
    # final position the way the `last` report did. The same gesture yields
    # the same metrics from either, so a build is compared with a baseline from
    # the other on what the drag did, not on what it was called.
    begins = []
    merged = False
    for ms, body in evs:
        k = ev_kind(body)
        if k in ("MouseModifierDragBegin", "ModifierMouseDown"):
            merged = merged or k == "ModifierMouseDown"
            action = str(body[k].get("action")).lower()
            if action != "none":
                begins.append(f"modifier:{action}")
        elif k in ("MouseEdgeDragBegin", "EdgeMouseDown"):
            merged = merged or k == "EdgeMouseDown"
            b = body[k]
            begins.append(f"edge:{json.dumps(b.get('horizontal'))},{json.dumps(b.get('vertical'))}")
    m["presses"] = len(begins)
    m["begin"] = begins[0] if begins else "none"
    step = "DragMotion" if merged else "MouseModifierDrag"
    upd = [ms for ms, body in evs if ev_kind(body) == step]
    m["updates"] = len(upd)
    if merged:
        m["updates.last"] = sum(1 for ms, body in evs if ev_kind(body) == "MouseUp") if upd else 0
    else:
        m["updates.last"] = sum(1 for ms, body in evs if ev_kind(body) == "MouseModifierDrag"
                                and body["MouseModifierDrag"].get("last"))
    gaps = [b - a for a, b in zip(upd, upd[1:])]
    if gaps:
        m["gap_ms.median"] = round(statistics.median(gaps))
        m["gap_ms.min"] = min(gaps)
    ups = [ms for ms, body in evs if ev_kind(body) == "MouseUp"]
    ends = [a for a in acts if a.get("kind") == "modifier_drag_end"
            and (a.get("detail") or {}).get("wid") in scene.by_idx]
    m["end.n"] = len(ends)
    if ends:
        d = ends[-1]["detail"]
        m["end.role"] = scene.by_idx.get(d.get("wid"), "?")
        m["end.action"] = str(d.get("action")).lower()
        m["end.edges"] = json.dumps(d.get("edges"), separators=(",", ":"))
        frm, aim, left = d.get("from") or [0, 0], d.get("aimed") or [0, 0], d.get("left_at")
        m["end.aim.dx"] = round(aim[0] - frm[0])
        m["end.aim.dw"] = round(aim[1] - frm[1])
        if left:
            m["end.err.x"] = round(left[0] - aim[0])
            m["end.err.w"] = round(left[1] - aim[1])
        # How far behind the hand the reactor was when it heard the release:
        # the tap's own release, against the reactor's end of the drag.
        rel = [a["ms"] for a in t_acts if a.get("kind") == "tap"
               and tap_type((a.get("detail") or ["?"])[0]) in ("LeftMouseUp", "RightMouseUp")]
        if rel:
            m["lag.release_ms"] = round(ends[-1]["ms"] - rel[-1])
    # Writes before and after the reactor handled the (last) release.
    split = ups[-1] if ups else tr.ring(obs["t1"])
    for role in scene.wins:
        m[f"writes.down.{role}"] = 0
        m[f"writes.up.{role}"] = 0
    for o in outs:
        role = scene.ident.get((o.get("pid"), o.get("idx")))
        if role is None:
            continue
        m[f"writes.{'down' if o.get('ms', 0) <= split else 'up'}.{role}"] += 1
    branches = {}
    for a in acts:
        k = a.get("kind")
        d = a.get("detail")
        if k == "frame_change" and isinstance(d, dict) and scene.by_idx.get(d.get("wid")) in scene.tiles:
            branches[d.get("branch")] = branches.get(d.get("branch"), 0) + 1
        elif k in ("refusal", "refusal_pending") and isinstance(d, dict) \
                and d.get("wid") in scene.by_idx:
            m[f"acts.{k}"] = m.get(f"acts.{k}", 0) + 1
        elif k == "write_superseded" and isinstance(d, list) and d and d[0] in scene.by_idx:
            m["acts.write_superseded"] = m.get("acts.write_superseded", 0) + 1
    for k in ("acts.refusal", "acts.refusal_pending", "acts.write_superseded"):
        m.setdefault(k, 0)
    for b, n in branches.items():
        m[f"fc.{b}"] = n
    m["acts.warp"] = sum(1 for a in t_acts if a.get("kind") == "warp")
    return m


def finish_gesture(tr, scene, obs, prior):
    """Metrics and guards for one gesture, from its observation and the trace."""
    spec = obs["spec"]
    tol = spec.get("tol", scene.tol)
    f0, f1 = obs["frames0"], obs["frames1"]
    m = delta_metrics(scene, f0, f1)
    if spec.get("net_from") and spec["net_from"] in prior:
        m.update(delta_metrics(scene, prior[spec["net_from"]]["frames0"], f1, prefix="net"))
    if tr is not None and tr.ok:
        m.update(trace_metrics(tr, scene, obs))
    m["settle_ms"] = obs["settle_ms"]
    m["overlap.after"] = max_overlap(f1, scene.tiles)
    # The longest stretch of samples in which two tiles overlapped.
    longest, start = 0.0, None
    for t, fr in obs["samples"]:
        if max_overlap(fr, scene.tiles) > 2:
            start = t if start is None else start
            longest = max(longest, t - start)
        else:
            start = None
    m["overlap.during_ms"] = round(longest * 1000)
    if obs["travel"] is not None:
        m["travel.dx"], m["travel.dy"] = int(obs["travel"][0]), int(obs["travel"][1])

    guards = []
    expect = spec.get("expect")
    if callable(expect):
        expect = expect(obs, m)
    if expect:
        guards += judge_edges(expect, m, tol)
    if spec.get("net_from"):
        net_roles = spec.get("net_roles") or list(scene.wins)
        guards += judge_edges({r: {e: 0 for e in EDGES} for r in net_roles},
                              m, spec.get("net_tol", tol), prefix="net")
    guards.append(guard("modifiers-released", obs["latched"] == (0, 0),
                        f"latched {obs['latched'][0]:#x}/{obs['latched'][1]:#x} after release"))
    if obs["rc"] != 0:
        guards.append(guard("mtool", False, f"exit {obs['rc']}: {obs['mtool'][:120]}"))
    if obs["settle_timed_out"]:
        guards.append(guard("settled", False,
                            f"frames still changing {obs['settle_ms']}ms after the release"))
    if tr is not None and tr.ok:
        down, drag, up = ("Right" if spec.get("button") == "right" else "Left",) * 3
        n_down, n_drag, n_up = (m[f"tap.{down}MouseDown"], m[f"tap.{drag}MouseDragged"],
                                m[f"tap.{up}MouseUp"])
        claimed = spec.get("claimed")
        if claimed is True:
            want_drag = obs["dragged"]
            ok = (n_down == obs["presses"] and n_up == obs["presses"]
                  and (n_drag >= want_drag if want_drag is not None else n_drag >= obs["presses"]))
            guards.append(guard("tap-claims", ok,
                                f"consumed {n_down} down / {n_drag} dragged / {n_up} up; posted "
                                f"{obs['presses']} / {want_drag if want_drag is not None else '?'} "
                                f"/ {obs['presses']}"))
        elif claimed is False:
            ok = n_down == 0 and n_drag == 0 and n_up == 0
            guards.append(guard("tap-passes", ok,
                                f"consumed {n_down} down / {n_drag} dragged / {n_up} up; the app "
                                "should have had all of them"))
        if "begin" in spec:
            want = spec["begin"]
            got = m.get("begin")
            ok = got == want if not want.endswith("*") else got.startswith(want[:-1])
            guards.append(guard("begin", ok, f"{got} (want {want})"))
        if spec.get("end_edges"):
            got = m.get("end.edges")
            guards.append(guard("end.edges", got == spec["end_edges"],
                                f"{got} (want {spec['end_edges']})"))
        if spec.get("echoes"):
            # DR-18: while rift drives a tile, the app's reports of the frames
            # it was sent are echoes. One read as the user resizing rolled the
            # split back a step and opened a gap.
            n = m.get("fc.geometry", 0)
            guards.append(guard("echoes", n == 0,
                                f"{n} tile report(s) taken as the user moving the window "
                                "during a rift-driven drag"))
        for role in spec.get("no_write_while_down", []):
            n = m.get(f"writes.down.{role}", 0)
            guards.append(guard(f"no-write-while-dragging.{role}", n == 0,
                                f"{n} frame(s) written to it before the release reached the reactor"))
        if spec.get("no_warp", True):
            guards.append(guard("no-warp", m.get("acts.warp", 0) == 0,
                                f"{m.get('acts.warp', 0)} pointer warp(s) during the gesture"))
    if scene.tiles:
        guards.append(guard("no-overlap-after", m["overlap.after"] <= 2,
                            f"tiles overlap by {m['overlap.after']}px once settled"))
    for name, fn in spec.get("checks", []):
        ok, detail, extra = fn(obs, m)
        m.update(extra or {})
        guards.append(guard(name, ok, detail))
    return {"dr": spec.get("dr", []), "tol": tol, "metrics": m, "guards": guards,
            "press": list(obs["press"]), "argv": [str(a) for a in obs["argv"]]}


# --------------------------------------------------------------- scenarios

SCENARIOS = []


def scenario(name, dr, doc):
    def wrap(fn):
        SCENARIOS.append((name, dr, doc, fn))
        return fn
    return wrap


class Runner:
    def __init__(self, kb, fx, area, gap):
        self.kb, self.fx = kb, fx
        self.area = area          # the tiling area of the main display
        self.gap = gap
        self.results = {}
        self.facts = {}
        self.restore = []         # (key, value) config writes to undo
        self.shared = None        # the three-tile fixture, while it stands
        self.current = None       # the scene gestures are being posted in
        self.closed = {}          # scene name -> its judged gestures
        self.poster = Poster(kb) if hasattr(kb, "cg") else None

    def salvage(self):
        """What a scenario had measured when something broke under it: judge
        the gestures already posted rather than throw them away."""
        if self.current is not None:
            scene, self.current = self.current, None
            try:
                return self.close(scene)
            except Exception as exc:
                return {"salvage": {"skipped": f"could not judge the gestures already made: {exc}"}}
        return None

    # -- fixtures

    def spawn(self, role, argv=None):
        w = self.fx.spawn(argv or FAST_APP, role)
        if w is None:
            raise Skip(f"{role}: {os.path.basename((argv or FAST_APP)[0])} never appeared in rift")
        return w

    def clear(self):
        """Close every window of ours and wait until rift has let go of them."""
        pids = set(self.fx.procs)
        self.fx.kill_all()
        self.shared = None
        deadline = time.time() + 8
        while time.time() < deadline and self.fx.leftovers(pids):
            time.sleep(0.4)

    def balance(self, wins):
        """`layout balance` acts on the active workspace, which is whichever
        one focus is on: put focus on the fixture first."""
        focus(next(iter(wins.values())))
        time.sleep(0.4)
        execute("layout", "balance")
        time.sleep(1.2)

    def three(self, name):
        """[left | top / bottom]: built once, shared by the scenarios that
        drive it, and balanced and checked again each time it is handed out."""
        if self.shared and all(record_of(w) for w in self.shared.values()):
            self.balance(self.shared)
            s = Scene(name, self.shared, THREE, TOL_FAST)
            try:
                self.check_shape(s, "three")
                return s
            except Skip:
                pass
        self.clear()
        wins = self.tiles(THREE)
        s = Scene(name, wins, THREE, TOL_FAST)
        self.check_shape(s, "three")
        self.shared = wins
        return s

    def tiles(self, roles, argvs=None):
        """Tile `roles` in order. With bsp and `next_to_selection`, two make a
        row and a third splits the second: [left | top / bottom]."""
        wins = {}
        for i, role in enumerate(roles):
            wins[role] = self.spawn(role, (argvs or {}).get(role))
        for role in roles:
            if not set_floating(wins[role], False):
                raise Skip(f"could not tile {role}")
        self.balance(wins)
        return wins

    def check_shape(self, scene, shape, wait=8.0):
        """The arrangement every expectation below is written against. A slow
        app applies its tile frame late, so this waits for the shape rather
        than reading it once."""
        ax, ay, aw, ah = self.area
        g, t = self.gap, 4

        def near(a, b):
            return abs(a - b) <= t

        def fits(f):
            if any(f.get(r) is None for r in scene.wins):
                return False
            if shape == "row":
                l, r = f["left"], f["right"]
                return (near(l[0], ax) and near(l[3], ah) and near(r[0], l[0] + l[2] + g)
                        and near(r[0] + r[2], ax + aw) and near(r[3], ah))
            l, tp, bt = f["left"], f["top"], f["bottom"]
            return (near(l[0], ax) and near(l[3], ah) and near(tp[0], l[0] + l[2] + g)
                    and near(bt[0], tp[0]) and near(tp[1], ay) and near(bt[1], tp[1] + tp[3] + g)
                    and near(bt[1] + bt[3], ay + ah) and near(tp[0] + tp[2], ax + aw))
        deadline = time.time() + wait
        while True:
            f, _, _ = scene.frames()
            if fits(f):
                return f
            if time.time() >= deadline:
                raise Skip(f"the fixture did not come out as {shape}: "
                           + ", ".join(f"{r} {f.get(r)}" for r in scene.wins))
            time.sleep(0.3)

    # -- gestures

    def gesture(self, scene, name, **spec):
        spec["name"] = name
        self.current = scene
        frames0, order, live = scene.frames()
        if any(frames0.get(r) is None for r in scene.wins):
            scene.gestures.append((name, None, "a window of the fixture is not on screen"))
            return None
        pt = press_point(spec, frames0)
        # The window under the press has to be the one the gesture is about:
        # somebody else's float over the fixture, or a press that misses,
        # would measure that instead.
        top = next((w for w in order if inside(pt, live.get(w))), None)
        mine = set(scene.wsid.values())
        kind = spec["press"][0]
        if kind in ("frac", "inset-right"):
            want = scene.wsid[spec["target"]]
            if spec.get("over_child"):
                # DR-25: a surface rift does not track, inside the window.
                ok = top is not None and top not in mine and inside(pt, live.get(want))
            else:
                ok = top == want
        else:
            # A press between windows, or past one's edge, must not land on
            # anything: not a window of ours and not anybody else's.
            ok = top is None
        if not ok:
            scene.gestures.append((name, None, f"the window under the press at {pt} is {top}"))
            return None
        obs = run_gesture(self.kb, scene, spec, frames0, self.poster)
        scene.gestures.append((name, obs, None))
        if obs["latched"] != (0, 0):
            raise Broken(f"synthetic modifiers still latched ({obs['latched']}) after {name}")
        return obs

    def close(self, scene, extra=None):
        """Dump the flight recorder once for the whole scenario and judge
        every gesture in it."""
        started = min((o["t0"] for _, o, _ in scene.gestures if o), default=time.time())
        tr = Trace(f"/tmp/pointer-resize-{scene.name}.trace", since_wall=started - 1.0)
        if not tr.ok:
            print(f"    (flight-recorder dump failed; trace guards skipped)", flush=True)
        out, prior = {}, {}
        for name, obs, why in scene.gestures:
            if obs is None:
                out[name] = {"skipped": why}
                print(f"  SKIP {name}: {why}", flush=True)
                continue
            res = finish_gesture(tr, scene, obs, prior)
            prior[name] = obs
            out[name] = res
            bad = [g for g in res["guards"] if not g["ok"]]
            m = res["metrics"]
            moved = " ".join(f"{r}.{e}{m.get(f'd.{r}.{e}'):+d}" for r in scene.wins for e in EDGES
                             if m.get(f"d.{r}.{e}") not in (None, 0) and abs(m.get(f"d.{r}.{e}")) > 2)
            taps = "/".join(str(m.get(k, 0)) for k in (
                "tap.RightMouseDown" if obs["spec"].get("button") == "right" else "tap.LeftMouseDown",
                "tap.RightMouseDragged" if obs["spec"].get("button") == "right" else "tap.LeftMouseDragged",
                "tap.RightMouseUp" if obs["spec"].get("button") == "right" else "tap.LeftMouseUp"))
            print(f"  {'FAIL' if bad else 'ok  '} {name:28} {moved or 'nothing moved'}  "
                  f"[taps {taps}, {m.get('begin', '?')}, settle {m['settle_ms']}ms"
                  f"{', lag ' + str(m['lag.release_ms']) + 'ms' if 'lag.release_ms' in m else ''}]",
                  flush=True)
            for g in bad:
                print(f"         guard {g['name']}: {g['detail']}", flush=True)
        if extra:
            out.update(extra)
        self.closed[scene.name] = out
        if self.current is scene:
            self.current = None
        return out


def with_animate(on):
    """(ok, why not, accepted): set `settings.animate` and read it back.
    `accepted` says whether rift took the write at all, which is what decides
    whether there is anything to put back."""
    ok, said = config_set("settings.animate", on)
    if not ok:
        return False, said or "config set failed", False
    deadline = time.time() + 3
    while time.time() < deadline:
        if config_settings().get("animate") == on:
            return True, "", True
        time.sleep(0.2)
    return False, f"set, but `config get` still says animate={config_settings().get('animate')}", True


# Each scenario returns {gesture: result}. Expectations are deltas of a
# window's edges -- l, r, t, b -- against where they were when that gesture
# began: absolute coordinates move with the display, the gaps and the app,
# and a delta does not.

MOVE = dict(mods="cmd+alt", button="left")
RESIZE = dict(mods="cmd+alt", button="right")


def reached(key, bound, at_least=True):
    """A check that a gesture went as fast as it is meant to: a spam test at
    three presses a second passes without testing anything."""
    def check(obs, m):
        got = m.get(key)
        ok = got is not None and (got >= bound if at_least else got <= bound)
        return ok, f"{key} {got} ({'at least' if at_least else 'at most'} {bound})", None
    return ("rate", check)


def still(*roles):
    return {r: {e: 0 for e in EDGES} for r in roles}


@scenario("float", ["DR-15", "DR-16", "DR-21", "DR-22", "DR-24"],
          "modifier move and resize of a float: every edge by its half, both axes, a fling past "
          "the fixed edge, the update rate, and every modifier set that must not match")
def s_float(r):
    r.clear()
    win = r.spawn("float")
    if not set_floating(win, True):
        raise Skip("the window would not float")
    s = Scene("float", {"float": win}, [], TOL_FAST)
    F = "float"
    claimed = dict(claimed=True, echoes=False)
    r.gesture(s, "move", dr=["DR-15", "DR-24"], target=F, press=("frac", 0.75, 0.55),
              motion=("drag", 700, 40, 30), expect={F: {"l": 700, "r": 700, "t": 40, "b": 40}},
              begin="modifier:move", **claimed, **MOVE)
    r.gesture(s, "resize-right", dr=["DR-16"], target=F, press=("frac", 0.75, 0.55),
              motion=("drag", 140, 0, 24), expect={F: {"l": 0, "r": 140, "t": 0, "b": 0}},
              begin="modifier:resize", end_edges="[false,false]", **claimed, **RESIZE)
    r.gesture(s, "resize-right-back", dr=["DR-16"], target=F, press=("frac", 0.75, 0.55),
              motion=("drag", -140, 0, 24), expect={F: {"l": 0, "r": -140, "t": 0, "b": 0}},
              net_from="resize-right", **claimed, **RESIZE)
    r.gesture(s, "resize-left", dr=["DR-16"], target=F, press=("frac", 0.25, 0.55),
              motion=("drag", -120, 0, 24), expect={F: {"l": -120, "r": 0, "t": 0, "b": 0}},
              end_edges="[true,false]", **claimed, **RESIZE)
    r.gesture(s, "resize-left-back", dr=["DR-16"], target=F, press=("frac", 0.25, 0.55),
              motion=("drag", 120, 0, 24), expect={F: {"l": 120, "r": 0, "t": 0, "b": 0}},
              net_from="resize-left", **claimed, **RESIZE)
    r.gesture(s, "resize-bottom", dr=["DR-16"], target=F, press=("frac", 0.75, 0.75),
              motion=("drag", 0, 80, 20), expect={F: {"l": 0, "r": 0, "t": 0, "b": 80}},
              end_edges="[false,false]", **claimed, **RESIZE)
    r.gesture(s, "resize-bottom-back", dr=["DR-16"], target=F, press=("frac", 0.75, 0.75),
              motion=("drag", 0, -80, 20), expect={F: {"l": 0, "r": 0, "t": 0, "b": -80}},
              net_from="resize-bottom", **claimed, **RESIZE)
    r.gesture(s, "resize-corner", dr=["DR-16"], target=F, press=("frac", 0.25, 0.25),
              motion=("drag", -60, -50, 20), expect={F: {"l": -60, "r": 0, "t": -50, "b": 0}},
              end_edges="[true,true]", **claimed, **RESIZE)
    r.gesture(s, "resize-corner-back", dr=["DR-16"], target=F, press=("frac", 0.25, 0.25),
              motion=("drag", 60, 50, 20), expect={F: {"l": 60, "r": 0, "t": 50, "b": 0}},
              net_from="resize-corner", **claimed, **RESIZE)

    # DR-16: flung past the fixed edge, the window stops there rather than
    # turning inside out. Where it stops is the larger of rift's 100px drag
    # floor and the app's own minimum (laggyapp: 300 wide).
    def fling_expect(obs, m):
        return {F: {"l": 0, "t": 0, "b": 0}}

    def fling_floor(obs, m):
        w = obs["frames1"][F][2]
        floor = r.facts.get("fast_min_w", 300)
        return abs(w - floor) <= TOL_FAST and w > 0, \
            f"width {w} after the fling (the app's floor is {floor})", {"x.width_after": w}
    r.gesture(s, "fling", dr=["DR-16"], target=F, press=("frac", 0.75, 0.55),
              motion=("drag", lambda f: -(f[F][2] + 200), 0, 30), expect=fling_expect,
              checks=[("not-inverted", fling_floor)], **claimed, **RESIZE)
    w_before = s.gestures[-1][1]["frames0"][F][2] if s.gestures[-1][1] else 700
    r.gesture(s, "fling-back", dr=["DR-16"], target=F, press=("frac", 0.75, 0.55),
              motion=("drag", lambda f: w_before - f[F][2], 0, 30),
              expect=lambda obs, m: {F: {"l": 0, "r": w_before - obs["frames0"][F][2],
                                         "t": 0, "b": 0}},
              net_from="fling", **claimed, **RESIZE)

    # DR-22: updates at the tap's 8ms interval. `wiggle` posts every 8ms and
    # an even number of legs ends where it began, which is also DR-21's "a
    # drag that returns to where it began still reports its final position".
    r.gesture(s, "update-rate", dr=["DR-21", "DR-22"], target=F, press=("frac", 0.75, 0.55),
              motion=("sweep", [150, 0, 150, 0, 150, 0, 150, 0], 2), expect=still(F),
              checks=[("updates-flowed", lambda obs, m: (m.get("updates", 0) >= 10,
                                                         f"{m.get('updates', 0)} updates for "
                                                         f"{obs['dragged']} dragged events", None)),
                      reached("rate.drag_gap_ms", 4.0, at_least=False)],
              **claimed, **RESIZE)

    # DR-15: the held modifiers must match exactly. None of these may start a
    # drag, and the app must get every event.
    for name, mods, button in (("alt-only-resize", "alt", "right"), ("alt-only-move", "alt", "left"),
                               ("cmd-only-resize", "cmd", "right"),
                               ("superset-move", "cmd+alt+shift", "left"),
                               ("ctrl-alt-resize", "ctrl+alt", "right"),
                               ("no-modifier-move", "", "left")):
        r.gesture(s, name, dr=["DR-15"], target=F, press=("frac", 0.5, 0.6),
                  motion=("drag", 100, 30, 20), expect=still(F), claimed=False, begin="none",
                  mods=mods, button=button)
    # The app's own edge resize of a float is the user's, not rift's: rift
    # writes nothing to the window while the button is down (replay
    # invariant 1) and leaves it the size it was dragged to.
    r.gesture(s, "native-rim-resize", dr=["DR-23"], press=("rim-right", F, 2),
              motion=("drag", 100, 0, 20), expect={F: {"l": 0, "r": 100, "t": 0, "b": 0}},
              claimed=False, begin="none", mods="", button="left", no_write_while_down=[F])
    r.gesture(s, "native-rim-resize-back", dr=["DR-23"], press=("rim-right", F, 2),
              motion=("drag", -100, 0, 20), expect={F: {"l": 0, "r": -100, "t": 0, "b": 0}},
              claimed=False, begin="none", mods="", button="left", no_write_while_down=[F],
              net_from="native-rim-resize")
    out = r.close(s)
    r.clear()
    return out


@scenario("child-surface", ["DR-25"],
          "a modifier press on a child surface rift does not track acts on the window it is inside")
def s_child(r):
    r.clear()
    exe = build_probeapp()
    if exe is None:
        raise Skip("probeapp did not build")
    win = r.spawn("parent", [exe, "--child", "--title", "pointer-resize child"])
    if not set_floating(win, True):
        raise Skip("the window would not float")
    s = Scene("child-surface", {"parent": win}, [], TOL_FAST)
    P = "parent"
    r.gesture(s, "move-on-child", dr=["DR-25"], target=P, press=("frac", 0.5, 0.5), over_child=True,
              motion=("drag", 300, 40, 24), expect={P: {"l": 300, "r": 300, "t": 40, "b": 40}},
              claimed=True, begin="modifier:move", **MOVE)
    r.gesture(s, "resize-on-child", dr=["DR-25"], target=P, press=("frac", 0.6, 0.6), over_child=True,
              motion=("drag", 120, 0, 24), expect={P: {"l": 0, "r": 120, "t": 0, "b": 0}},
              claimed=True, begin="modifier:resize", **RESIZE)
    out = r.close(s)
    r.clear()
    return out


THREE = ("left", "top", "bottom")


def three_tiles(r, name):
    return r.three(name)


@scenario("tile-modifier", ["DR-16", "DR-17", "DR-18", "DR-19", "DR-22", "DR-24"],
          "modifier resize of tiles [left | top / bottom]: the boundary it grabbed moves and the "
          "neighbour follows, presses beside the screen edge, both axes, a short drag, the move "
          "button, and a resize with animation on")
def s_tile_modifier(r):
    s = three_tiles(r, "tile-modifier")
    L, T, B = THREE
    tile = dict(claimed=True, echoes=True, begin="modifier:resize", **RESIZE)
    # DR-17: the left window's right edge is the boundary it shares with the
    # column; both windows of the column follow it, the split inside the
    # column keeps its absolute position.
    grow_left = {L: {"l": 0, "r": 120, "t": 0, "b": 0}, T: {"l": 120, "r": 0, "t": 0, "b": 0},
                 B: {"l": 120, "r": 0, "t": 0, "b": 0}}
    r.gesture(s, "left-interior", dr=["DR-16", "DR-17"], target=L, press=("frac", 0.75, 0.55),
              motion=("drag", 120, 0, 24), expect=grow_left, end_edges="[false,false]", **tile)
    r.gesture(s, "left-interior-back", dr=["DR-17"], target=L, press=("frac", 0.75, 0.55),
              motion=("drag", -120, 0, 24), expect={L: {"r": -120}, T: {"l": -120}, B: {"l": -120}},
              net_from="left-interior", **tile)
    # DR-19: a press in the half next to the screen edge used to pick the
    # edge that cannot move, and the layout took the drag out of the other
    # edge -- reversed. The edge with a neighbour follows the pointer instead.
    r.gesture(s, "left-screen-side", dr=["DR-19"], target=L, press=("frac", 0.25, 0.55),
              motion=("drag", 120, 0, 24), expect=grow_left, end_edges="[false,false]", **tile)
    r.gesture(s, "left-screen-side-back", dr=["DR-19"], target=L, press=("frac", 0.25, 0.55),
              motion=("drag", -120, 0, 24), expect={L: {"l": 0, "r": -120}, T: {"l": -120}},
              net_from="left-screen-side", **tile)
    grow_top = {T: {"l": -120, "r": 0, "t": 0, "b": 0}, L: {"l": 0, "r": -120},
                B: {"l": -120, "r": 0, "t": 0, "b": 0}}
    r.gesture(s, "right-screen-side", dr=["DR-19"], target=T, press=("frac", 0.75, 0.55),
              motion=("drag", -120, 0, 24), expect=grow_top, end_edges="[true,false]", **tile)
    r.gesture(s, "right-screen-side-back", dr=["DR-19"], target=T, press=("frac", 0.75, 0.55),
              motion=("drag", 120, 0, 24), expect={T: {"l": 120, "r": 0}, L: {"r": 120}},
              net_from="right-screen-side", **tile)
    # The other axis: the boundary inside the column, from either side of it.
    down_mid = {T: {"t": 0, "b": 100, "l": 0, "r": 0}, B: {"t": 100, "b": 0, "l": 0, "r": 0},
                L: {"l": 0, "r": 0, "t": 0, "b": 0}}
    r.gesture(s, "top-interior-vertical", dr=["DR-16", "DR-17"], target=T, press=("frac", 0.55, 0.75),
              motion=("drag", 0, 100, 20), expect=down_mid, **tile)
    r.gesture(s, "top-interior-vertical-back", dr=["DR-17"], target=T, press=("frac", 0.55, 0.75),
              motion=("drag", 0, -100, 20), expect={T: {"b": -100}, B: {"t": -100}},
              net_from="top-interior-vertical", **tile)
    up_mid = {B: {"t": -100, "b": 0, "l": 0, "r": 0}, T: {"t": 0, "b": -100},
              L: {"l": 0, "r": 0, "t": 0, "b": 0}}
    r.gesture(s, "bottom-screen-side-vertical", dr=["DR-19"], target=B, press=("frac", 0.55, 0.75),
              motion=("drag", 0, -100, 20), expect=up_mid, end_edges="[true,true]", **tile)
    r.gesture(s, "bottom-screen-side-vertical-back", dr=["DR-19"], target=B,
              press=("frac", 0.55, 0.75), motion=("drag", 0, 100, 20),
              expect={B: {"t": 100, "b": 0}, T: {"b": 100}},
              net_from="bottom-screen-side-vertical", **tile)
    # DR-18: a short drag used to be undone entirely by the app's trailing
    # reports of rift's own writes.
    r.gesture(s, "short-drag", dr=["DR-18"], target=L, press=("frac", 0.75, 0.55),
              motion=("drag", 30, 0, 6), expect={L: {"l": 0, "r": 30}, T: {"l": 30}, B: {"l": 30}},
              tol=6, **tile)
    r.gesture(s, "short-drag-back", dr=["DR-18"], target=L, press=("frac", 0.75, 0.55),
              motion=("drag", -30, 0, 6), expect={L: {"r": -30}, T: {"l": -30}},
              net_from="short-drag", tol=6, **tile)
    # The move button on a tile: rift claims the gesture and moves nothing;
    # rearranging tiles is drag-and-drop's job, not the modifier's.
    r.gesture(s, "move-button-on-tile", dr=["DR-15"], target=L, press=("frac", 0.5, 0.5),
              motion=("drag", 150, 40, 24), expect=still(L, T, B), claimed=True,
              begin="modifier:move", **MOVE)
    # DR-22: resize arranges are not animated. With `animate` on, a window
    # given a fresh animation every few milliseconds never reached its frame.
    on, why, accepted = with_animate(True)
    if accepted:
        r.restore.append(("settings.animate", False))
    if on:
        r.gesture(s, "animate-on", dr=["DR-22"], target=L, press=("frac", 0.75, 0.55),
                  motion=("drag", 120, 0, 24), expect=grow_left, **tile)
        off, why_off, _ = with_animate(False)
        if not off:
            r.close(s)
            raise Broken(f"could not turn settings.animate back off: {why_off}")
        r.restore.remove(("settings.animate", False))
        r.gesture(s, "animate-on-back", dr=["DR-22"], target=L, press=("frac", 0.75, 0.55),
                  motion=("drag", -120, 0, 24), expect={L: {"r": -120}, T: {"l": -120}},
                  net_from="animate-on", **tile)
    else:
        for name in ("animate-on", "animate-on-back"):
            s.gestures.append((name, None, f"could not turn settings.animate on: {why}"))
    return r.close(s)


@scenario("edge", ["DR-20", "DR-23", "DR-24"],
          "edge_resize: grabbing the gutter between tiles in both axes, the 8px grab zone, the "
          "corner, and the outer rim, which is the app's")
def s_edge(r):
    s = three_tiles(r, "edge")
    L, T, B = THREE
    edge = dict(claimed=True, echoes=True, begin="edge:*", mods="", button="left")
    r.gesture(s, "gutter-x", dr=["DR-23", "DR-24"], press=("gutter-x", L, T),
              motion=("drag", 120, 0, 24),
              expect={L: {"l": 0, "r": 120, "t": 0, "b": 0}, T: {"l": 120, "r": 0, "t": 0, "b": 0},
                      B: {"l": 120, "r": 0, "t": 0, "b": 0}}, **edge)
    r.gesture(s, "gutter-x-back", dr=["DR-23"], press=("gutter-x", L, T),
              motion=("drag", -120, 0, 24), expect={L: {"r": -120}, T: {"l": -120}, B: {"l": -120}},
              net_from="gutter-x", **edge)
    r.gesture(s, "gutter-y", dr=["DR-23"], press=("gutter-y", T, B), motion=("drag", 0, 100, 20),
              expect={T: {"t": 0, "b": 100, "l": 0, "r": 0}, B: {"t": 100, "b": 0, "l": 0, "r": 0},
                      L: {e: 0 for e in EDGES}}, **edge)
    r.gesture(s, "gutter-y-back", dr=["DR-23"], press=("gutter-y", T, B),
              motion=("drag", 0, -100, 20), expect={T: {"b": -100}, B: {"t": -100}},
              net_from="gutter-y", **edge)
    # The grab zone is edge_grab_px (8) from the boundary: 6px inside the
    # window grabs it, 20px inside is an ordinary press in the window.
    r.gesture(s, "grab-inside", dr=["DR-23"], press=("inset-right", L, 6), target=L,
              motion=("drag", 80, 0, 20), expect={L: {"l": 0, "r": 80}, T: {"l": 80}, B: {"l": 80}},
              **edge)
    r.gesture(s, "grab-inside-back", dr=["DR-23"], press=("inset-right", L, 6), target=L,
              motion=("drag", -80, 0, 20), expect={L: {"r": -80}, T: {"l": -80}},
              net_from="grab-inside", **edge)
    r.gesture(s, "grab-miss", dr=["DR-23"], press=("inset-right", L, 20), target=L,
              motion=("drag", 80, 0, 20), expect=still(L, T, B), claimed=False, begin="none",
              mods="", button="left")
    # Where both boundaries meet: the hit test returns the first tile with
    # any edge in reach, so which boundaries it takes depends on table order.
    # The horizontal one has to move; the rest is recorded, not judged.
    r.gesture(s, "corner", dr=["DR-23"], press=("corner", L, T, B), motion=("drag", 60, 60, 20),
              expect={L: {"r": 60}, T: {"l": 60}}, **edge)
    r.balance(s.wins)
    # DR-23's outer rim is left to the app, which resizes itself; DR-20: the
    # layout then takes that through the boundary the window does have, and
    # the edge against the screen stays there. rift must write nothing to
    # the window while the user is still dragging it (replay invariant 1).
    r.gesture(s, "outer-rim", dr=["DR-20", "DR-23"], press=("rim-right", T, 2),
              motion=("drag", -60, 0, 20), claimed=False, begin="none", mods="", button="left",
              no_write_while_down=[T],
              expect=lambda obs, m: {T: {"r": 0, "t": 0, "b": 0}},
              checks=[("app-resized-itself",
                       lambda obs, m: (m.get(f"d.{T}.l", 0) >= 30,
                                       f"left edge {m.get(f'd.{T}.l', 0):+d}: the width the app "
                                       "took is laid out through the left boundary", None))])
    r.balance(s.wins)
    return r.close(s)


@scenario("limits", ["DR-16", "DR-21"],
          "past a size limit and back inside one gesture: the floor is measured, a partial "
          "return lands where the pointer asks, a six-reversal spasm, and a fling on a tile")
def s_limits(r):
    s = three_tiles(r, "limits")
    L, T, B = THREE
    tile = dict(claimed=True, echoes=True, begin="modifier:resize", **RESIZE)
    ax, ay, aw, ah = r.area
    right_edge = ax + aw

    def far(frames):
        # As far right as the pointer can go and stay on this display.
        x = frames[L][0] + frames[L][2] * 3 // 4
        return right_edge - 60 - x

    def balance():
        r.balance(s.wins)

    # The floor, measured rather than assumed: push the column against its
    # minimum. A tile stops at the larger of the app's minimum and bsp's 5%
    # ratio clamp; laggyapp's 300px is the larger here, and a stop at the
    # clamp would be the clamp, not a refusal.
    def floor_check(obs, m):
        w = obs["frames1"][T][2]
        floor = r.facts.get("fast_min_w", 300)
        clamp = round(0.05 * (aw - r.gap))
        r.facts["tile_floor_w"] = w
        return abs(w - max(floor, clamp)) <= TOL_FAST, \
            f"the column stopped at {w}px (app floor {floor}, bsp clamp {clamp})", {"x.floor_w": w}
    balance()
    r.gesture(s, "floor", dr=["DR-21"], target=L, press=("frac", 0.75, 0.55),
              motion=("path", lambda f: [far(f)], 40),
              expect=lambda obs, m: {L: {"l": 0}, T: {"r": 0}, B: {"r": 0}},
              checks=[("stops-at-the-floor", floor_check)], **tile)
    # The question resize-limit-test.py exists for: out past the floor and
    # back part of the way, in one gesture. Any slack kept from the excursion
    # shows as the difference.
    balance()
    r.gesture(s, "partial-return", dr=["DR-21"], target=L, press=("frac", 0.75, 0.55),
              motion=("path", lambda f: [far(f), 300], 30),
              expect={L: {"l": 0, "r": 300}, T: {"l": 300, "r": 0}, B: {"l": 300}}, **tile)
    balance()
    r.gesture(s, "six-reversals", dr=["DR-21"], target=L, press=("frac", 0.75, 0.55),
              motion=("path", lambda f: [far(f), 420, far(f) - 200, 600, far(f), 300], 10),
              expect={L: {"l": 0, "r": 300}, T: {"l": 300}}, tol=TOL_SLOW, **tile)
    balance()
    r.gesture(s, "control-turnaround", dr=["DR-21"], target=L, press=("frac", 0.75, 0.55),
              motion=("path", [200, 80], 16), expect={L: {"l": 0, "r": 80}, T: {"l": 80}}, **tile)
    # DR-16 on a tile: flung past its own left edge, the window stops at its
    # floor with the edge against the screen where it was.
    balance()

    def tile_fling(obs, m):
        w = obs["frames1"][L][2]
        floor = r.facts.get("fast_min_w", 300)
        return abs(w - floor) <= TOL_FAST, f"width {w} (the app's floor is {floor})", \
            {"x.width_after": w}
    r.gesture(s, "tile-fling", dr=["DR-16"], target=L, press=("frac", 0.75, 0.55),
              motion=("drag", lambda f: ax + 15 - (f[L][0] + f[L][2] * 3 // 4), 0, 30),
              expect={L: {"l": 0, "t": 0, "b": 0}}, checks=[("stops-at-its-floor", tile_fling)],
              **tile)
    balance()
    return r.close(s)


@scenario("refusal", ["DR-21"],
          "a window that refuses to shrink without declaring a minimum: the neighbour gives way "
          "once the refusal is learnt, which takes two refused writes")
def s_refusal(r):
    r.clear()
    exe = build_probeapp()
    if exe is None:
        raise Skip("probeapp did not build")
    floor = 420
    wins = r.tiles(("left", "right"), {"right": [exe, "--refuse", str(floor), "0", "--title",
                                                 "pointer-resize refuser"]})
    s = Scene("refusal", wins, ("left", "right"), TOL_FAST)
    f = r.check_shape(s, "row")
    L, R = "left", "right"
    ax, ay, aw, ah = r.area
    want_left_r = ax + aw - floor - r.gap

    def gave_way(obs, m):
        fl, fr = obs["frames1"][L], obs["frames1"][R]
        ok = fr[2] >= floor - 2 and fr[0] + fr[2] <= ax + aw + 2 and overlap(fl, fr) <= 2
        return ok, (f"left ends at {fl[0] + fl[2]}, right at {fr[0]}..{fr[0] + fr[2]} "
                    f"({fr[2]} wide, refuses below {floor})"), {}

    def learnt(obs, m):
        n = m.get("acts.refusal_pending", 0)
        return n >= 1, f"{n} refusal_pending, {m.get('acts.refusal', 0)} refusal act(s)", {}
    edge = dict(claimed=True, echoes=False, begin="edge:*", mods="", button="left",
                stable=1.0, minimum=1.5, maximum=8.0)
    r.gesture(s, "refuse-shrink", dr=["DR-21"], press=("gutter-x", L, R),
              motion=("drag", 800, 0, 30),
              expect=lambda obs, m: {L: {"l": 0, "r": want_left_r - (obs["frames0"][L][0]
                                                                     + obs["frames0"][L][2])},
                                     R: {"r": 0}},
              checks=[("neighbour-gives-way", gave_way), ("refusal-seen", learnt)], **edge)
    r.balance(s.wins)
    r.gesture(s, "refuse-shrink-again", dr=["DR-21"], press=("gutter-x", L, R),
              motion=("drag", 800, 0, 30),
              expect=lambda obs, m: {L: {"l": 0, "r": want_left_r - (obs["frames0"][L][0]
                                                                     + obs["frames0"][L][2])},
                                     R: {"r": 0}},
              checks=[("neighbour-gives-way", gave_way)], **edge)
    out = r.close(s)
    r.clear()
    return out


@scenario("slow-app", ["DR-21", "DR-22"],
          "spam and thrash at eight and nine presses a second against laggyapp: no ratchet, no "
          "false minimum, at most one write in flight, and a long drag that does not trail")
def s_slow(r):
    r.clear()
    wins = r.tiles(("left", "right"), {"right": SLOW_APP})
    s = Scene("slow-app", wins, ("left", "right"), TOL_SLOW)
    r.check_shape(s, "row")
    L, S = "left", "right"
    slow = dict(claimed=True, echoes=True, begin="modifier:resize", slow=True, **RESIZE)
    # The press is in the half of the slow window next to the screen edge,
    # which DR-19 turns to the boundary: every cycle moves the shared edge.
    # Each spam cycle goes out and back to its anchor, so it nets to zero by
    # construction and anything left over is the ratchet (DR-21).
    for i in range(1, 5):
        r.gesture(s, f"spam-8-{i}", dr=["DR-21"], target=S, press=("frac", 0.75, 0.55),
                  motion=("spam", 120, 16, 8), expect=still(L, S),
                  checks=[reached("rate.presses_per_s", 7.0)],
                  net_from="spam-8-1" if i == 4 else None, net_tol=40, **slow)
    r.gesture(s, "spam-9", dr=["DR-21"], target=S, press=("frac", 0.75, 0.55),
              motion=("spam", 120, 16, 9), expect=still(L, S),
              checks=[reached("rate.presses_per_s", 8.0)], **slow)
    # thrash releases mid-swing: the shared edge should end exactly as far
    # from where it began as the pointer did.
    def pointer_known(obs, m):
        return obs["travel"] is not None, "where the pointer was let go, read back from the " \
            "event system", {}
    r.gesture(s, "thrash-9", dr=["DR-21"], target=S, press=("frac", 0.75, 0.55),
              motion=("thrash", 150, 24, 9), tol=40,
              expect=lambda obs, m: {S: {"l": (obs["travel"] or (0, 0))[0], "r": 0},
                                     L: {"l": 0, "r": (obs["travel"] or (0, 0))[0]}},
              checks=[("pointer-known", pointer_known), reached("rate.presses_per_s", 7.0)], **slow)
    # After all that, the slow window must still have its travel: a minimum
    # learnt from a slow app's late answers pins it (memory
    # refusal-needs-two-writes).
    r.gesture(s, "travel-left", dr=["DR-21"], target=S, press=("frac", 0.25, 0.55),
              motion=("drag", -150, 0, 24), expect={S: {"l": -150, "r": 0}, L: {"r": -150}}, **slow)
    # DR-21/22: one long drag. rift keeps one write in flight per window and
    # drops updates it cannot keep up with, so the slow window gets far
    # fewer writes than the fast one and stops when the hand does.
    r.gesture(s, "long-drag-slow", dr=["DR-21", "DR-22"], target=S, press=("frac", 0.75, 0.55),
              motion=("path", [300, -300, 300, 0], 25), expect=still(L, S), **slow)
    r.gesture(s, "long-drag-fast", dr=["DR-22"], target=L, press=("frac", 0.25, 0.55),
              motion=("path", [300, -300, 300, 0], 25), expect=still(L, S),
              **dict(slow, tol=TOL_FAST))
    out = r.close(s)
    long_slow, long_fast = out.get("long-drag-slow", {}), out.get("long-drag-fast", {})
    if "metrics" in long_slow and "metrics" in long_fast:
        ws = long_slow["metrics"].get("writes.down.right", 0)
        wf = long_fast["metrics"].get("writes.down.left", 0)
        long_slow["metrics"]["x.writes_slow_vs_fast_pct"] = round(100 * ws / wf) if wf else -1
        ok = wf > 0 and ws < wf
        long_slow["guards"].append(guard("one-write-in-flight", ok,
                                         f"{ws} writes to the slow window against {wf} to the fast "
                                         "one over the same drag"))
        print(f"         one write in flight: {ws} writes to the slow window, {wf} to the fast one",
              flush=True)
    r.clear()
    return out


# ------------------------------------------------------------- probeapp

def build_probeapp():
    """Compile fixtures/probeapp.m into WORK once per source revision."""
    src = os.path.join(FIXTURES, "probeapp.m")
    try:
        with open(src, "rb") as fh:
            import hashlib
            digest = hashlib.sha256(fh.read()).hexdigest()[:12]
    except OSError:
        return None
    os.makedirs(WORK, exist_ok=True)
    exe = os.path.join(WORK, f"probeapp-{digest}")
    if os.path.exists(exe):
        return exe
    rc, out = run(["/usr/bin/clang", "-fobjc-arc", "-framework", "Cocoa", "-o", exe, src], timeout=180)
    return exe if rc == 0 else None


# ------------------------------------------------------------------ a run

def environment():
    """The display set and the Dock as they stand at the start of a run.

    Other harnesses legitimately move both between runs -- a display plugged
    or rearranged, the Dock moved or hidden -- and a geometry baseline that
    does not say which it was recorded under is noise. Each display's
    visible frame (rift's `frame`) against its bounds (`dtool list`) gives the
    menu bar and the Dock as insets, which is where the Dock actually is,
    whatever its preferences say."""
    bounds = {}
    for line in run([DTOOL, "list"])[1].splitlines():
        # 1 2147x1168@0,0 main=1 builtin=0 active=1
        m = re.match(r"\s*(\d+) (\d+)x(\d+)@(-?\d+),(-?\d+)(.*)", line)
        if m:
            bounds[int(m.group(1))] = ([int(m.group(4)), int(m.group(5)),
                                        int(m.group(2)), int(m.group(3))], "main=1" in m.group(6))
    shown = []
    for d in displays():
        vis = list(rect(d.get("frame")))
        b, cg_main = bounds.get(d.get("screen_id"), (None, None))
        insets = None
        if b:
            insets = {"left": vis[0] - b[0], "top": vis[1] - b[1],
                      "right": b[0] + b[2] - vis[0] - vis[2], "bottom": b[1] + b[3] - vis[1] - vis[3]}
        shown.append({"name": d.get("name"), "visible": vis, "bounds": b, "insets": insets,
                      "main": cg_main})
    dock = {}
    for key in ("orientation", "autohide", "tilesize"):
        rc, val = run(["/usr/bin/defaults", "read", "com.apple.dock", key])
        dock[key] = val if rc == 0 else None
    return {"displays": sorted(shown, key=lambda d: (d["visible"][0], d["visible"][1])),
            "dock": dock}


def alive():
    """rift is running and answering."""
    return rift_pid() is not None and bool(displays())


def preflight(kb):
    """Refuse to start anywhere but a known state; return what was found."""
    if not alive():
        raise Skip("rift is not running or not answering in the guest")
    info = {"rift_version": rift_version(), "rift_pid": rift_pid()}
    main = main_display()
    if main is None:
        raise Skip("no display at the origin; is the main display in native fullscreen?")
    if main.get("space") is None:
        raise Skip("the main display shows no desktop rift manages (native fullscreen?)")
    env = environment()
    main_env = next((d for d in env["displays"] if d["visible"] == list(rect(main["frame"]))), {})
    # What the fixture's geometry depends on, compared strictly: the main
    # display's bounds and visible frame. The rest of the set and the Dock
    # are recorded beside it and reported when they differ.
    info["display"] = {"main": list(rect(main["frame"])[2:]),
                       "main_visible": list(rect(main["frame"])),
                       "main_bounds": main_env.get("bounds")}
    info["environment"] = env
    foreign = windows_on(main["space"])
    tiled = [w for w in foreign if w.get("is_tiled")]
    if tiled:
        raise Skip(f"desktop {main['space']} already has {len(tiled)} tiled window(s) "
                   f"({', '.join(str(w.get('app_name')) for w in tiled)}); the fixture needs an "
                   "empty tree")
    info["foreign_floats"] = [w.get("app_name") for w in foreign]
    info["latched_at_start"] = list(kb.latched())
    return main, info


def tiling_area(main):
    """The main display's frame less the outer gaps, and the inner gap: what
    a tile can occupy, as rift lays it out."""
    mx, my, mw, mh = rect(main["frame"])
    gaps = (config_settings().get("layout") or {}).get("gaps") or {}
    outer, inner = gaps.get("outer") or {}, gaps.get("inner") or {}
    area = (mx + round(outer.get("left", 0)), my + round(outer.get("top", 0)),
            mw - round(outer.get("left", 0) + outer.get("right", 0)),
            mh - round(outer.get("top", 0) + outer.get("bottom", 0)))
    return area, round(inner.get("horizontal", 0))


def apply_config(runner):
    """Set the mouse settings every expectation assumes; remember the rest."""
    settings = config_settings()
    mouse = settings.get("mouse") or {}
    for key, want in WANT_MOUSE.items():
        if mouse.get(key) != want:
            runner.restore.append((f"settings.mouse.{key}", mouse.get(key)))
            ok, said = config_set(f"settings.mouse.{key}", want)
            if not ok:
                raise Broken(f"could not set settings.mouse.{key} to {want!r}: {said}")
    if settings.get("animate") is not False:
        runner.restore.append(("settings.animate", settings.get("animate")))
        ok, said = config_set("settings.animate", False)
        if not ok:
            raise Broken(f"could not set settings.animate: {said}")
    time.sleep(0.5)
    now = config_settings()
    gaps = (now.get("layout") or {}).get("gaps") or {}
    return {"mouse": now.get("mouse"), "animate": now.get("animate"),
            "mouse_follows_focus": now.get("mouse_follows_focus"), "gaps": gaps}


def undo_config(runner):
    failed = []
    for key, value in reversed(runner.restore):
        ok, said = config_set(key, value)
        if not ok:
            failed.append(f"{key}: {said}")
    time.sleep(0.5)
    now = config_settings()
    for key, value in runner.restore:
        node = now
        for part in key.split(".")[1:]:
            node = (node or {}).get(part) if isinstance(node, dict) else None
        if node != value:
            failed.append(f"{key} is {node!r}, not {value!r}")
    runner.restore = []
    return failed


def record_run(only=None):
    kb = Keyboard()
    # Before anything: the latch an earlier run may have left, so that the
    # first plain gesture is plain.
    found_latched = kb.latched()
    kb.release_all()
    fx = Fixture()
    main, info = preflight(kb)
    info["latched_at_start"] = list(found_latched)
    mx, my, mw, mh = rect(main["frame"])
    area, gap = tiling_area(main)
    runner = Runner(kb, fx, area, gap)
    print(f"pointer-resize: rift {info['rift_version']} (pid {info['rift_pid']}), main display "
          f"{mw}x{mh}, tiling area {area}", flush=True)
    for d in info["environment"]["displays"]:
        print(f"  display {d['name']}: bounds {d['bounds']} visible {d['visible']} insets {d['insets']}",
              flush=True)
    print(f"  dock: {info['environment']['dock']}", flush=True)
    if found_latched != (0, 0):
        print(f"  (the synthetic event state arrived with {found_latched[0]:#x} latched; released)",
              flush=True)
    rec = {"harness": "pointer-resize", "schema": SCHEMA, "rift_version": info["rift_version"],
           "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "display": info["display"],
           "environment": info["environment"],
           "facts": {"latched_at_start": info["latched_at_start"],
                     "foreign_floats": info["foreign_floats"]},
           "scenarios": {}}
    status = 0
    started = time.time()
    try:
        rec["config"] = apply_config(runner)
        runner.facts["fast_min_w"] = 300
        for name, dr, doc, fn in SCENARIOS:
            if only and name not in only:
                continue
            if not alive():
                raise Broken(f"rift stopped answering before {name}")
            print(f"\n--- {name} ({', '.join(dr)}) ---", flush=True)
            t = time.time()
            try:
                res = fn(runner)
                rec["scenarios"][name] = {"dr": dr, "gestures": res, "seconds": round(time.time() - t)}
            except Skip as exc:
                got = runner.salvage()
                rec["scenarios"][name] = ({"dr": dr, "gestures": got, "stopped": str(exc)} if got
                                          else {"dr": dr, "skipped": str(exc)})
                print(f"  SKIPPED: {exc}", flush=True)
                runner.clear()
            except Broken as exc:
                got = runner.salvage() or runner.closed.get(name)
                rec["scenarios"][name] = {"dr": dr, "broken": str(exc),
                                          **({"gestures": got} if got else {"skipped": str(exc)})}
                raise
            except Exception as exc:
                where = traceback.extract_tb(exc.__traceback__)[-3:]
                why = f"{type(exc).__name__}: {exc} at " + " <- ".join(
                    f"{f.name}:{f.lineno}" for f in reversed(where))
                got = runner.salvage()
                rec["scenarios"][name] = ({"dr": dr, "gestures": got, "stopped": f"harness error: {why}"}
                                          if got else {"dr": dr, "skipped": f"harness error: {why}"})
                print(f"  ERROR: {why}", flush=True)
                runner.clear()
    except Broken as exc:
        print(f"\nBROKEN: {exc}", flush=True)
        rec["broken"] = str(exc)
        status = 3
    finally:
        kb.release_all()
        runner.clear()
        failed = undo_config(runner)
        left = fx.leftovers(fx.spawned)
        end_pid = rift_pid()
        rec["facts"]["rift_pid_changed"] = end_pid != info["rift_pid"]
        rec["facts"]["rift_alive_at_end"] = end_pid is not None
        rec["facts"].update({k: v for k, v in runner.facts.items()})
        rec["seconds"] = round(time.time() - started)
        if failed:
            print(f"\nRESTORE FAILED: {failed} -- put these back by hand "
                  "(`rift-cli execute config set -- <key> <json value>`)", flush=True)
            rec["restore_failed"] = failed
            status = 3
        if left:
            print(f"\nLEFT BEHIND: {len(left)} window(s) of ours still listed", flush=True)
            status = 3
        if end_pid is None:
            print("\nrift is NOT running at the end of this run: it crashed or was stopped, and "
                  "nothing above can be trusted. Read /tmp/rift.err in the guest.", flush=True)
            status = 3
        elif end_pid != info["rift_pid"]:
            print(f"\nrift pid {info['rift_pid']} -> {end_pid}: rift restarted during the run; "
                  "nothing above can be trusted", flush=True)
            status = max(status, 1)
    return rec, status


def guard_failures(rec):
    out = []
    for sname, sc in rec.get("scenarios", {}).items():
        for gname, g in (sc.get("gestures") or {}).items():
            for gd in g.get("guards", []):
                if not gd["ok"]:
                    out.append((sname, gname, gd["name"], gd["detail"]))
    return out


def print_recording(rec):
    print(BEGIN)
    print(json.dumps(rec, sort_keys=True, separators=(",", ":"), default=str))
    print(END, flush=True)


# ------------------------------------------------------------- comparison

REGRESSION, REVIEW, KNOWN, NOTE = "REGRESSION", "REVIEW", "KNOWN", "NOTE"


def rule(metric):
    """How a metric is compared, and what a difference beyond tolerance is."""
    if metric.startswith(("d.", "net.", "end.aim.", "x.floor", "x.width")):
        return "px", REGRESSION
    if metric.startswith("overlap.after"):
        return "px", REGRESSION
    if metric.startswith("end.err."):
        return "px3", REVIEW
    if metric.startswith("tap."):
        return "count", REGRESSION
    if metric in ("begin", "end.action", "end.edges", "end.role"):
        return "cat", REGRESSION
    if metric in ("presses", "end.n", "updates.last"):
        return "count", REGRESSION
    if metric.startswith(("updates", "writes.", "fc.", "acts.", "x.writes")):
        return "rel", REVIEW
    if metric.startswith("gap_ms"):
        return "ms", REVIEW
    if metric.startswith(("lag.", "settle_ms", "overlap.during")):
        return "slow", REVIEW
    if metric.startswith("rate."):
        return "ms", REVIEW
    if metric.startswith("travel."):
        return "px", REVIEW
    return "cat", REVIEW


def within(kind, old, new, tol):
    if old is None or new is None:
        return old == new
    if kind == "cat":
        return old == new
    if kind == "px":
        return abs(new - old) <= tol
    if kind == "px3":
        return abs(new - old) <= 3 * tol
    if kind == "count":
        return abs(new - old) <= max(0, round(0.05 * abs(old)))
    if kind == "rel":
        return abs(new - old) <= max(5, 0.5 * abs(old))
    if kind == "ms":
        return abs(new - old) <= max(6, 0.5 * abs(old))
    if kind == "slow":
        return new <= max(2 * old, old + 400)
    return old == new


def compare(base, new):
    """Every difference between two recordings, as findings."""
    findings = []

    def add(sev, where, what, detail):
        findings.append((sev, where, what, detail))
    if base.get("display") != new.get("display"):
        return None
    eb, en = base.get("environment"), new.get("environment")
    if eb is None:
        add(NOTE, "run", "environment", "the baseline did not record the display set or the Dock")
    elif eb != en:
        for key in ("displays", "dock"):
            if eb.get(key) != (en or {}).get(key):
                add(NOTE, "run", f"environment.{key}", f"{eb.get(key)} -> {(en or {}).get(key)}")
    if new.get("facts", {}).get("rift_alive_at_end") is False:
        add(REGRESSION, "run", "rift died", "rift was not running at the end of the run")
    if new.get("broken"):
        add(REGRESSION, "run", "broken", new["broken"])
    if new.get("restore_failed"):
        add(REGRESSION, "run", "restore", ", ".join(new["restore_failed"]))
    if new.get("facts", {}).get("rift_pid_changed"):
        add(REGRESSION, "run", "rift restarted", "rift's pid changed during the run")
    for sname, bs in sorted(base.get("scenarios", {}).items()):
        ns = new.get("scenarios", {}).get(sname)
        if ns is None:
            add(NOTE, sname, "not run", "scenario not in this run")
            continue
        if "skipped" in ns and "skipped" not in bs:
            add(REGRESSION, sname, "skipped", ns["skipped"])
            continue
        if "skipped" in bs:
            if "skipped" not in ns:
                add(REVIEW, sname, "now runs", f"was skipped: {bs['skipped']}")
            continue
        for gname, bg in sorted(bs.get("gestures", {}).items()):
            where = f"{sname}/{gname}"
            ng = ns.get("gestures", {}).get(gname)
            if ng is None:
                add(REGRESSION, where, "missing", "gesture not in this run")
                continue
            if "skipped" in ng:
                if "skipped" not in bg:
                    add(REGRESSION, where, "skipped", ng["skipped"])
                continue
            if "skipped" in bg:
                add(REVIEW, where, "now runs", f"was skipped: {bg['skipped']}")
                continue
            bguards = {g["name"]: g for g in bg.get("guards", [])}
            nguards = {g["name"]: g for g in ng.get("guards", [])}
            for name, g in sorted(nguards.items()):
                old = bguards.get(name)
                if not g["ok"]:
                    if old is None or old["ok"]:
                        add(REGRESSION, where, f"guard {name}", g["detail"])
                    else:
                        add(KNOWN, where, f"guard {name}", f"failing in the baseline too: {g['detail']}")
                elif old is not None and not old["ok"]:
                    add(REVIEW, where, f"guard {name}", f"passes now; failed in the baseline: "
                                                        f"{old['detail']}")
            for name in sorted(set(bguards) - set(nguards)):
                add(REVIEW, where, f"guard {name}", "no longer evaluated")
            tol = max(bg.get("tol", TOL_FAST), ng.get("tol", TOL_FAST))
            bm, nm = bg.get("metrics", {}), ng.get("metrics", {})
            for metric in sorted(set(bm) | set(nm)):
                kind, sev = rule(metric)
                old, cur = bm.get(metric), nm.get(metric)
                if old is None and cur is not None and kind != "cat" and cur == 0:
                    continue
                if old is not None and cur is None and kind != "cat" and old == 0:
                    continue
                if not within(kind, old, cur, tol):
                    add(sev, where, metric, f"{old} -> {cur}")
        for gname in sorted(set(ns.get("gestures", {})) - set(bs.get("gestures", {}))):
            add(NOTE, f"{sname}/{gname}", "new", "gesture has no baseline")
    for sname in sorted(set(new.get("scenarios", {})) - set(base.get("scenarios", {}))):
        add(NOTE, sname, "new", "scenario has no baseline")
    return findings


def newest_baseline(against=None):
    if not os.path.isdir(BASELINES):
        return None, None
    best = None
    for d in sorted(os.listdir(BASELINES)):
        path = os.path.join(BASELINES, d, "recording.json")
        if against and d != against:
            continue
        if os.path.exists(path):
            try:
                with open(path) as fh:
                    rec = json.load(fh)
            except ValueError:
                continue
            if best is None or rec.get("recorded_at", "") > best[1].get("recorded_at", ""):
                best = (d, rec)
    return best if best else (None, None)


def report(findings, label):
    order = {REGRESSION: 0, KNOWN: 1, REVIEW: 2, NOTE: 3}
    for sev, where, what, detail in sorted(findings, key=lambda f: (order[f[0]], f[1], f[2])):
        print(f"  {sev:10} {where}: {what}: {detail}")
    counts = {s: sum(1 for f in findings if f[0] == s) for s in order}
    print(f"\npointer-resize: {label}: {counts[REGRESSION]} regression(s), {counts[KNOWN]} known "
          f"failure(s) carried from the baseline, {counts[REVIEW]} change(s) to review, "
          f"{counts[NOTE]} note(s)", flush=True)
    return counts[REGRESSION]


def judge_against_baseline(rec, against=None):
    name, base = newest_baseline(against)
    if base is None:
        print("pointer-resize: no baseline to compare with; record one with --baseline", flush=True)
        return 2
    print(f"\npointer-resize: rift {rec.get('rift_version')} against baseline {name}", flush=True)
    findings = compare(base, rec)
    if findings is None:
        print(f"pointer-resize: refusing to compare: display {rec.get('display')} against the "
              f"baseline's {base.get('display')}", flush=True)
        return 2
    return 1 if report(findings, "check") else 0


# ---------------------------------------------------------------- selftest

def mutate(rec, scenario_name, gesture_name, fn):
    """A deep copy with one gesture changed by `fn(gesture)`."""
    out = json.loads(json.dumps(rec))
    g = out["scenarios"][scenario_name]["gestures"][gesture_name]
    fn(g)
    return out


def selftest():
    """Prove the comparison fails on every kind of regression this harness
    exists for, and stays quiet on its own baseline and on noise.

    Each case writes the signature of one real regression into a copy of
    the newest baseline -- the numbers a build with that bug would record --
    and requires the comparison to call it a regression. A case is applied
    only where the baseline can tell the difference (a gesture that moved
    nothing in the baseline cannot be shown to stop moving), and the
    selftest fails if a case found nowhere to apply.
    """
    name, base = newest_baseline()
    if base is None:
        path = os.path.join(FIXTURES, "selftest-recording.json")
        if not os.path.exists(path):
            print("pointer-resize selftest: no baseline and no fixtures/selftest-recording.json")
            return 2
        with open(path) as fh:
            base = json.load(fh)
        name = "fixtures/selftest-recording.json"
    print(f"pointer-resize selftest against {name}")
    results = []

    def gestures():
        for sname, sc in sorted(base.get("scenarios", {}).items()):
            for gname, g in sorted((sc.get("gestures") or {}).items()):
                if "metrics" in g:
                    yield sname, gname, g

    def get(sname, gname):
        g = base.get("scenarios", {}).get(sname, {}).get("gestures", {}).get(gname)
        return g if g is not None and "metrics" in g else None

    def case(label, targets, applies, fn, severity=REGRESSION, needle=None):
        """Mutate every target the baseline can distinguish; each must come
        back as a finding of `severity`."""
        tried = 0
        for sname, gname in targets:
            g = get(sname, gname)
            if g is None or not applies(g):
                continue
            tried += 1
            findings = compare(base, mutate(base, sname, gname, fn)) or []
            hit = [f for f in findings if f[0] == severity
                   and (needle is None or needle in f[2] or needle in f[3])]
            results.append((f"{label}: {sname}/{gname}", bool(hit)))
            print(f"  {'caught' if hit else 'MISSED'}  {label}: {sname}/{gname}"
                  + (f" -> {hit[0][2]}: {hit[0][3]}" if hit else ""))
        if not tried:
            results.append((f"{label}: nowhere to apply it", False))
            print(f"  NO CASE {label}: the baseline has no gesture this can be tested against")

    clean = compare(base, json.loads(json.dumps(base))) or []
    noisy = [f for f in clean if f[0] in (REGRESSION, REVIEW)]
    results.append(("the baseline against itself is clean", not noisy))
    print(f"  {'clean ' if not noisy else 'NOISY '}  the baseline against itself ({len(noisy)} finding(s))")

    # Noise: three pixels on every edge of every gesture fail nothing.
    jittered = json.loads(json.dumps(base))
    for sc in jittered.get("scenarios", {}).values():
        for g in (sc.get("gestures") or {}).values():
            for k in list(g.get("metrics", {})):
                if k.startswith(("d.", "net.")) and isinstance(g["metrics"][k], int):
                    g["metrics"][k] += 3
    bad = [f for f in (compare(base, jittered) or []) if f[0] == REGRESSION]
    results.append(("3px of jitter everywhere is noise", not bad))
    print(f"  {'quiet ' if not bad else 'NOISY '}  3px of jitter on every edge of every gesture"
          + (f": {bad[0]}" if bad else ""))

    def moved(g, k=None):
        m = g["metrics"]
        keys = [k] if k else [x for x in m if x.startswith("d.")]
        return any(abs(m.get(x) or 0) >= 40 for x in keys)

    def dragged(g):
        m = g["metrics"]
        return (m.get("tap.LeftMouseDragged", 0) + m.get("tap.RightMouseDragged", 0)) > 0

    # DR-24: the tap loses MouseDragged (the v0.5.10 merge). The press is
    # still claimed and nothing continues it: no dragged events consumed, no
    # updates, nothing moves.
    def dead(g):
        m = g["metrics"]
        for k in list(m):
            if k.endswith("MouseDragged") or k.startswith(("d.", "net.")):
                m[k] = 0
        m["updates"] = 0
    case("DR-24 dead gesture",
         [("float", "move"), ("float", "resize-right"), ("tile-modifier", "left-interior"),
          ("edge", "gutter-x"), ("edge", "gutter-y"), ("slow-app", "travel-left")],
         lambda g: moved(g) and dragged(g), dead)

    # DR-19: a press beside the screen edge moves the edge that cannot move,
    # and the layout takes it out of the other edge, reversed.
    def reversed_edge(g):
        m = g["metrics"]
        m["d.top.l"] = -m["d.top.l"]
        m["d.left.r"] = -m.get("d.left.r", 0)
        m["end.edges"] = "[false,false]"
    case("DR-19 reversed edge", [("tile-modifier", "right-screen-side")],
         lambda g: moved(g, "d.top.l"), reversed_edge)

    def reversed_left(g):
        m = g["metrics"]
        m["d.left.r"] = -m["d.left.r"]
        m["end.edges"] = "[true,false]"
    case("DR-19 reversed edge", [("tile-modifier", "left-screen-side")],
         lambda g: moved(g, "d.left.r"), reversed_left)

    # DR-17: the neighbour does not follow, and a gap opens.
    def gap(g):
        g["metrics"]["d.top.l"] = 0
    case("DR-17 neighbour left behind", [("tile-modifier", "left-interior"), ("edge", "gutter-x")],
         lambda g: moved(g, "d.top.l"), gap)

    # DR-21: spam ratchets the slow window; thrash leaves it short.
    def ratchet(g):
        m = g["metrics"]
        m["d.right.l"] = m.get("d.right.l", 0) - 160
        m["d.left.r"] = m.get("d.left.r", 0) - 160
    case("DR-21 ratchet", [("slow-app", "spam-8-2"), ("slow-app", "spam-9"), ("slow-app", "thrash-9")],
         lambda g: "d.right.l" in g["metrics"], ratchet)

    # DR-15: a modifier set that must not match starts a drag.
    def steals(g):
        m = g["metrics"]
        m["tap.LeftMouseDown"] = m["tap.RightMouseDown"] = 1
        m["begin"] = "modifier:move"
        m["d.float.l"] = m["d.float.r"] = 100
    case("DR-15 inexact modifier claims the press",
         [("float", "superset-move"), ("float", "alt-only-move"), ("float", "alt-only-resize")],
         lambda g: g["metrics"].get("begin") == "none", steals)

    # DR-22: the update interval goes from 8ms to yabai's 68.
    def slower(g):
        g["metrics"]["gap_ms.median"] = max(68, 4 * (g["metrics"].get("gap_ms.median") or 1))
    case("DR-22 update interval", [("float", "update-rate")],
         lambda g: "gap_ms.median" in g["metrics"], slower, severity=REVIEW, needle="gap_ms")

    # DR-23: the edge grab stops being claimed (edge_resize lost in a merge).
    def unclaimed(g):
        m = g["metrics"]
        m["tap.LeftMouseDown"] = m["tap.LeftMouseDragged"] = m["tap.LeftMouseUp"] = 0
        m["begin"] = "none"
    case("DR-23 gutter press no longer grabbed", [("edge", "gutter-x"), ("edge", "gutter-y")],
         lambda g: g["metrics"].get("begin", "none") != "none", unclaimed)

    # A guard that passed in the baseline fails now; one that is gone.
    def first_passing(g):
        return next((gd for gd in g["guards"] if gd["ok"]), None)

    def guard_fails(g):
        gd = first_passing(g)
        gd["ok"], gd["detail"] = False, "selftest"
    case("a guard newly failing", [(s, n) for s, n, _ in gestures()][:3],
         lambda g: first_passing(g) is not None, guard_fails)

    # A gesture that ran is now skipped.
    def skipped(g):
        g.clear()
        g["skipped"] = "selftest"
    case("a gesture newly skipped", [(s, n) for s, n, _ in gestures()][-2:], lambda g: True, skipped)

    # A recording from another display size is refused, not compared.
    other = json.loads(json.dumps(base))
    other["display"]["main"] = [1216, 1137]
    refused = compare(base, other) is None
    results.append(("a different display size is refused", refused))
    print(f"  {'refused' if refused else 'MISSED'}  a recording from a {other['display']['main']} display")

    # The Dock moved, or another display changed: recorded and reported.
    moved_dock = json.loads(json.dumps(base))
    env = moved_dock.setdefault("environment", {"displays": [], "dock": {}})
    env["dock"] = dict(env.get("dock") or {}, orientation="bottom-selftest")
    noted = [f for f in (compare(base, moved_dock) or []) if f[0] == NOTE and "dock" in f[2]]
    results.append(("a moved Dock is reported", bool(noted)))
    print(f"  {'noted ' if noted else 'MISSED'}  the Dock moved between the runs")

    # rift dead at the end of the run.
    dead_run = json.loads(json.dumps(base))
    dead_run.setdefault("facts", {})["rift_alive_at_end"] = False
    died = [f for f in (compare(base, dead_run) or []) if f[0] == REGRESSION and "died" in f[2]]
    results.append(("a run that left rift dead fails", bool(died)))
    print(f"  {'caught' if died else 'MISSED'}  a run that left rift dead")

    # The live judgement itself: a wrong expectation fails its guard and a
    # right one passes, on the same measurement.
    m = {"d.left.r": -120, "d.left.l": 0}
    wrong = judge_edges({"left": {"r": 120, "l": 0}}, m, TOL_FAST)
    right = judge_edges({"left": {"r": -120, "l": 0}}, m, TOL_FAST)
    ok = (not wrong[0]["ok"]) and right[0]["ok"]
    results.append(("a wrong edge expectation fails its guard", ok))
    print(f"  {'caught' if ok else 'MISSED'}  a wrong edge expectation fails its guard, a right one passes")

    missed = [label for label, ok in results if not ok]
    print(f"\npointer-resize selftest: {len(results) - len(missed)} of {len(results)} as expected"
          + (f"; MISSED: {missed}" if missed else ""))
    return 1 if missed else 0


def selftest_live():
    """Wrong expectations on real gestures, each of which must fail, and one
    right one that must pass: proof that the live measurement can fail."""
    kb = Keyboard()
    kb.release_all()
    fx = Fixture()
    main, info = preflight(kb)
    area, gap = tiling_area(main)
    runner = Runner(kb, fx, area, gap)
    print(f"pointer-resize live selftest: rift {info['rift_version']}", flush=True)
    status = 0
    try:
        apply_config(runner)
        s = three_tiles(runner, "selftest")
        L, T, B = THREE
        tile = dict(claimed=True, echoes=True, **RESIZE)
        # Right: the control. DR-19's fixed behaviour.
        runner.gesture(s, "control", target=T, press=("frac", 0.75, 0.55),
                       motion=("drag", -120, 0, 24), expect={T: {"l": -120, "r": 0}}, **tile)
        # Wrong: the pre-fix expectation, the screen-side edge moving.
        runner.gesture(s, "fault-reversed-expectation", target=T, press=("frac", 0.75, 0.55),
                       motion=("drag", 120, 0, 24), expect={T: {"l": 0, "r": 120}}, **tile)
        # Wrong button: left is move, which a tile ignores; expecting a resize.
        runner.gesture(s, "fault-move-button", target=L, press=("frac", 0.75, 0.55),
                       motion=("drag", 120, 0, 24), expect={L: {"r": 120}}, claimed=True,
                       mods="cmd+alt", button="left")
        # No modifiers: what a dead tap looks like from outside -- the press
        # reaches the app, nothing resizes; expecting the resize and the claim.
        runner.gesture(s, "fault-no-modifier", target=L, press=("frac", 0.75, 0.55),
                       motion=("drag", 120, 0, 24), expect={L: {"r": 120}}, claimed=True,
                       mods="", button="right")
        out = runner.close(s)
        verdicts = {name: all(g["ok"] for g in res.get("guards", [])) if "guards" in res else None
                    for name, res in out.items()}
        print("", flush=True)
        for name, ok in verdicts.items():
            want = name == "control"
            good = ok is want
            if not good:
                status = 1
            print(f"  {'as expected' if good else 'WRONG'}: {name} "
                  f"{'passed' if ok else 'failed' if ok is False else 'did not run'}", flush=True)
    except (Skip, Broken) as exc:
        print(f"  could not run: {exc}", flush=True)
        status = 2
    finally:
        kb.release_all()
        runner.clear()
        failed = undo_config(runner)
        if failed:
            print(f"RESTORE FAILED: {failed}", flush=True)
            status = 3
    print(f"\npointer-resize live selftest: {'every fault was caught' if status == 0 else 'FAILED'}",
          flush=True)
    return status


# ------------------------------------------------------------------- probe

def probe():
    """What the harness assumes about the guest, measured: the latch, the act
    formats, laggyapp's declared minimum and where an outer-rim press starts
    the app's own resize."""
    kb = Keyboard()
    fx = Fixture()
    print(f"rift {rift_version()}  pid {rift_pid()}  latched {kb.latched()}", flush=True)
    for d in displays():
        print(f"  display {d.get('name')}: {rect(d.get('frame'))} space={d.get('space')}", flush=True)
    print(f"  mouse: {json.dumps(config_settings().get('mouse'))}", flush=True)
    try:
        kb.release_all()
        a = fx.spawn(FAST_APP, "a")
        frames, order = live_frames()
        print(f"  laggyapp {a['id']} at {frames.get(a['window_server_id'])}", flush=True)
        x, y, w, h = frames[a["window_server_id"]]
        t0 = time.time()
        print(f"  {mtool('drag', x + w * 3 // 4, y + h // 2, x + w * 3 // 4 + 80, y + h // 2, 'cmd+alt', 20, 'left')[1]}")
        t1 = time.time()
        print(f"  latched after a bare cmd+alt drag: {kb.latched()}", flush=True)
        kb.release_all()
        print(f"  after release_all: {kb.latched()}", flush=True)
        time.sleep(1.5)
        tr = Trace("/tmp/pointer-resize-probe.trace", since_wall=t0 - 1)
        acts, evs, outs = tr.window(t0 - 0.1, t1 + 1.5)
        kinds = {}
        for act in acts:
            kinds.setdefault(act.get("kind"), []).append(act)
        for k, v in sorted(kinds.items()):
            print(f"    act {k} x{len(v)}: {json.dumps(v[0])[:240]}", flush=True)
        for k in sorted({ev_kind(b) for _, b in evs}):
            print(f"    ev {k} x{sum(1 for _, b in evs if ev_kind(b) == k)}", flush=True)
        print(f"    out x{len(outs)}", flush=True)
    finally:
        kb.release_all()
        fx.kill_all()
    return 0


# -------------------------------------------------------------------- host

def vm_exec(args):
    """Run this script in the guest through scripts/vm-exec, which queues on
    the VM lock; returns (status, captured output)."""
    repo = os.path.dirname(os.path.dirname(ROOT))
    env = dict(os.environ, HX_LOCK_WAIT=os.environ.get("HX_LOCK_WAIT", "14400"),
               HX_TIMEOUT=os.environ.get("HX_TIMEOUT", "1500"))
    cmd = [os.path.join(repo, "scripts", "vm-exec"), "--push", "harness/pointer-resize",
           "harness/pointer-resize/run.py", *args]
    print(f"pointer-resize: {' '.join(cmd[0:1])} {' '.join(cmd[1:])} "
          f"(HX_LOCK_WAIT={env['HX_LOCK_WAIT']})", flush=True)
    proc = subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    lines = []
    for line in proc.stdout:
        # The recording itself is one line of a few hundred kilobytes.
        sys.stdout.write(line if len(line) < 2000 else f"(recording, {len(line)} bytes)\n")
        lines.append(line)
    proc.wait()
    return proc.returncode, "".join(lines)


def extract(text):
    """The recording between the markers. vm-exec prints whatever part of the
    guest's log is new each time it polls, so a line caught half-written comes
    out twice, once cut short: take the last line that parses."""
    if BEGIN not in text or END not in text:
        return None
    body = text.rsplit(BEGIN, 1)[1].split(END, 1)[0]
    for line in reversed(body.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return None


def save(rec, status_note=""):
    version = rec.get("rift_version") or "unknown"
    target = os.path.join(BASELINES, version)
    os.makedirs(target, exist_ok=True)
    path = os.path.join(target, "recording.json")
    with open(path, "w") as fh:
        json.dump(rec, fh, indent=1, sort_keys=True, default=str)
        fh.write("\n")
    lines = [f"pointer-resize baseline: rift {version}, recorded {rec.get('recorded_at')}, "
             f"{rec.get('seconds')}s, display {rec.get('display')}"]
    for sname, sc in rec.get("scenarios", {}).items():
        if "skipped" in sc:
            lines.append(f"{sname}: SKIPPED {sc['skipped']}")
            continue
        for gname, g in sc.get("gestures", {}).items():
            if "skipped" in g:
                lines.append(f"{sname}/{gname}: SKIPPED {g['skipped']}")
                continue
            bad = [gd for gd in g["guards"] if not gd["ok"]]
            lines.append(f"{sname}/{gname}: {'FAIL ' + '; '.join(gd['name'] + ' ' + gd['detail'] for gd in bad) if bad else 'ok'}")
    with open(os.path.join(target, "summary.txt"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"pointer-resize: wrote {os.path.relpath(path, os.path.dirname(os.path.dirname(ROOT)))}"
          f"{status_note}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = ap.add_mutually_exclusive_group(required=True)
    modes.add_argument("--baseline", action="store_true")
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--selftest", action="store_true")
    modes.add_argument("--selftest-live", action="store_true")
    modes.add_argument("--probe", action="store_true")
    modes.add_argument("--save", metavar="LOG")
    modes.add_argument("--judge", metavar="LOG")
    modes.add_argument("--list", action="store_true")
    ap.add_argument("--only", help="comma-separated scenarios")
    ap.add_argument("--keep-traces", metavar="DIR",
                    help="keep the flight-recorder dumps in DIR in the guest instead of deleting them")
    ap.add_argument("--against", help="baseline directory name to check against")
    ap.add_argument("--faults", action="store_true",
                    help="with --check or --baseline: run the live selftest's injected faults "
                         "afterwards, in the same locked run")
    args = ap.parse_args()
    only = set(args.only.split(",")) if args.only else None
    global KEEP_TRACES
    KEEP_TRACES = args.keep_traces

    if args.list:
        for name, dr, doc, _ in SCENARIOS:
            print(f"  {name:14} {', '.join(dr)}\n                 {doc}")
        return 0
    if args.selftest:
        return selftest()
    if args.save or args.judge:
        with open(args.save or args.judge, errors="replace") as fh:
            text = fh.read()
        rec = extract(text)
        if rec is None:
            print("pointer-resize: no recording in that log", file=sys.stderr)
            return 2
        dead = VM_DEAD in text or rec.get("facts", {}).get("rift_alive_at_end") is False
        if dead or (args.save and (rec.get("broken") or rec.get("restore_failed"))):
            why = ("rift was not running after it" if dead else
                   f"it broke ({rec.get('broken') or rec.get('restore_failed')})")
            print(f"pointer-resize: FAILED RUN: {why}; the recording is not trusted"
                  + ("" if args.judge else " and is not saved"))
            return 2 if args.save else 1
        if args.save:
            save(rec)
            return 0
        return judge_against_baseline(rec, args.against)

    if not IN_GUEST:
        # The host: hand the same flags to the guest through vm-exec.
        passthrough = [a for a in sys.argv[1:]]
        status, text = vm_exec(passthrough)
        if VM_REVIVED in text:
            print("pointer-resize: note: vm-exec found rift dead and restarted it before this run")
        if VM_DEAD in text:
            print("pointer-resize: FAILED RUN: rift was not running after it (vm-exec); nothing it "
                  "recorded is trusted" + (", and no baseline was written" if args.baseline else ""))
            return max(status, 1)
        rec = extract(text)
        if args.baseline:
            if rec is None:
                print(f"pointer-resize: the guest produced no recording (exit {status})")
                return status or 2
            if status == 3:
                print("pointer-resize: the guest could not restore itself (exit 3); not saving")
                return 3
            save(rec, "" if status == 0 else f" (guest exit {status}: guard failures recorded)")
        return status

    if args.probe:
        return probe()
    if args.selftest_live:
        return selftest_live()
    try:
        rec, status = record_run(only)
    except Skip as exc:
        print(f"pointer-resize: refusing to start: {exc}", flush=True)
        return 2
    failures = guard_failures(rec)
    print(f"\npointer-resize: {len(failures)} guard failure(s) in {rec.get('seconds')}s", flush=True)
    for sname, gname, name, detail in failures:
        print(f"  FAIL {sname}/{gname}: {name}: {detail}", flush=True)
    if args.check:
        verdict = judge_against_baseline(rec, args.against)
        status = max(status, verdict)
    elif failures:
        status = max(status, 1)
    print_recording(rec)
    if args.faults and status != 3:
        print("", flush=True)
        live = selftest_live()
        status = max(status, live)
    return status


if __name__ == "__main__":
    sys.exit(main())
