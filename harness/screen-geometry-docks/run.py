#!/usr/bin/env python3
"""screen-geometry-docks -- how rift computes the tiling area and draws its own
panels, recorded so the upstream v0.8.6 merge can be told exactly what changed.

Runs INSIDE the guest's Aqua session, through scripts/vm-exec (README.md):

  run.py --baseline              record baseline/<rift --version>/
  run.py --check [--against V]   compare the running build with a baseline
  run.py --selftest              prove every verdict can fail (offline: any machine)
  run.py --restore               undo what a run that died half way left behind
  run.py --list                  the scenarios
  run.py --only a,b              run some of them
  run.py --inject FAULT          perturb one expectation, to watch a live run fail
  run.py --pull                  (host) copy baselines recorded in the guest back

Every scenario is two halves. The collecting half drives the guest and keeps
what it read raw: the displays, rift's frames, the window server's frames, the
samples taken while something moved. The judging half is a pure function of
that record. So the selftest can replay a committed recording with a fault
injected into the data or into the expectation, and show that each verdict
fails when it should, without a guest; and a recording can be judged again
after the harness changes.
"""
import copy
import hashlib
import json
import math
import os
import plistlib
import shutil
import select
import signal
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
# vm-exec pushes this script to ~/rift-harness/harness/run.py and the harness
# directory beside it, so in the guest the fixtures and sources are one level
# down from the script.
if os.path.basename(HERE) != "screen-geometry-docks" and \
        os.path.isdir(os.path.join(HERE, "screen-geometry-docks")):
    HERE = os.path.join(HERE, "screen-geometry-docks")

HOME = os.path.expanduser("~")
BIN = f"{HOME}/rift-harness/bin"
CLI = f"{BIN}/rift-cli"
RIFT = f"{BIN}/rift"
FAKEDOCK = f"{BIN}/fakedock"
# What the harness runs. A bare executable's embedded Info.plist names it to
# itself but not to LaunchServices, so NSRunningApplication, and with it rift's
# `external_docks` and its app rules, sees no bundle id; run from inside an
# .app it has one.
FAKEDOCK_APP = f"{BIN}/fakedock.app"
FAKEDOCK_RUN = f"{FAKEDOCK_APP}/Contents/MacOS/fakedock"
PROBE = f"{BIN}/sgdprobe"
BUNDLE_ID = "dev.rift-harness.fakedock"
# Outside the pushed directory, which vm-exec's rsync --delete would prune.
STATE = f"{HOME}/rift-harness/screen-geometry-docks.state.json"
LOG = f"{HOME}/rift-harness/screen-geometry-docks.helpers.log"
BASELINES = os.path.join(HERE, "baseline")
FIXTURES = os.path.join(HERE, "fixtures")

# Every geometry comparison, absolute or against a baseline.
TOL = 2
# docs/external-docks.md: a new answer has to hold for 700 ms before tiles
# move; the window list is polled every 2 s and a change is measured 200 ms
# after the dock app goes quiet. A change found by the poll can therefore take
# up to 2.9 s, and the slack on top is for the arrange and the app's reply.
SETTLE_MS = 700
SETTLED_MAX_MS = 4500
# The bar sits this close to its window's far edge and the window is the bar
# (src/sys/external_dock.rs, TIGHT_WINDOW_SLACK).
TIGHT_WINDOW_SLACK = 16
NS_STATUS_WINDOW_LEVEL = 25

# Exit statuses.
OK, REGRESSION, ENVIRONMENT, REVIEW, RESTORE_FAILED = 0, 1, 2, 3, 5


class HarnessError(Exception):
    """Something in the guest did not do what the harness needs; not rift."""


# ------------------------------------------------------------------ plumbing

def now_ms() -> float:
    return time.time() * 1000.0


def run(args, timeout=30, stdin=None):
    """(status, stdout, stderr); a timeout reads as status 124."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, input=stdin)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", str(exc)


def query(*args):
    rc, out, _ = run([CLI, "query", *args])
    if rc != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def execute(*args, timeout=30):
    rc, out, err = run([CLI, "execute", *args], timeout=timeout)
    return rc, (out + ("\n" + err if err else "")).strip()


def config_get() -> dict:
    rc, out, _ = run([CLI, "execute", "config", "get"])
    try:
        return json.loads(out)
    except ValueError:
        raise HarnessError(f"config get answered {out[:200]!r}")


def config_set(key: str, value) -> None:
    rc, out = execute("config", "set", key, json.dumps(value))
    if rc != 0:
        raise HarnessError(f"config set {key} refused: {out}")


def dig(tree, dotted):
    for part in dotted.split("."):
        tree = tree[part]
    return tree


def rift_version() -> str:
    rc, out, _ = run([RIFT, "--version"])
    return out.splitlines()[0] if out else "(no rift --version)"


def rift_pid():
    """The window manager's pid. Matched on its whole command line: a Dock
    restart makes rift run `sudo rift sa load`, another process named rift,
    for a second or two."""
    rc, out, _ = run(["pgrep", "-f", f"^{RIFT}$"])
    pids = [int(p) for p in out.split()] if rc == 0 else []
    if not pids:
        rc, out, _ = run(["pgrep", "-x", "rift"])
        pids = [int(p) for p in out.split()] if rc == 0 else []
    return pids[0] if len(pids) == 1 else None


def probe_screens() -> dict:
    rc, out, err = run([PROBE, "screens"])
    try:
        return json.loads(out)
    except ValueError:
        raise HarnessError(f"sgdprobe screens: {err or out}")


def probe_windows(*pids) -> list:
    rc, out, _ = run([PROBE, "windows", *[str(p) for p in pids]])
    try:
        return json.loads(out)
    except ValueError:
        return []


def displays() -> list:
    return query("displays") or []


def all_space_ids(ds) -> list:
    out = []
    for d in ds:
        for sid in d.get("space_ids") or (d.get("active_space_ids") or []) + \
                (d.get("inactive_space_ids") or []):
            if sid not in out:
                out.append(sid)
    return out


def listed_windows(ds=None) -> list:
    """Every window rift lists, on every desktop. Unfiltered, `query windows`
    answers for one display's shown desktop only (IC-10)."""
    out = []
    for sid in all_space_ids(ds if ds is not None else displays()):
        for w in query("windows", "--space-id", str(sid)) or []:
            w = dict(w)
            w["_space"] = sid
            out.append(w)
    return out


def managed_ids() -> list:
    """(pid, window-server id) of every window rift lists, on every desktop."""
    return [{"pid": (w.get("id") or {}).get("pid"), "wsid": w.get("window_server_id")}
            for w in listed_windows()]


def admitted(listed, rift_pid, rift_windows) -> list:
    """Which of rift's own windows rift lists as windows it manages."""
    own = {w["wsid"] for w in rift_windows}
    return [w for w in listed if w["pid"] == rift_pid or w["wsid"] in own]


def is_tiled(w: dict) -> bool:
    return bool(w["is_tiled"]) if "is_tiled" in w else not w.get("is_floating")


def focus(w: dict) -> bool:
    """`--window-id` is required; `--window-server-id` alone exits 2."""
    wid = w.get("id") or {}
    arg = json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")})
    extra = ["--window-server-id", str(w["window_server_id"])] if w.get("window_server_id") else []
    rc, out = execute("window", "focus", "--window-id", arg, *extra)
    return rc == 0


def wait_for(pred, timeout, interval=0.2):
    """Poll until `pred()` is truthy. (value, seconds taken, ok)."""
    start = time.time()
    value = None
    while True:
        value = pred()
        if value:
            return value, time.time() - start, True
        if time.time() - start >= timeout:
            return value, time.time() - start, False
        time.sleep(interval)


def defaults_read(domain: str, key: str) -> dict:
    """A preference as found: whether it is set, its type and its value, so it
    can be put back exactly -- including deleted when it was never set."""
    rc, out, _ = run(["defaults", "read", domain, key])
    if rc != 0:
        return {"present": False}
    rc2, kind, _ = run(["defaults", "read-type", domain, key])
    kind = kind.replace("Type is ", "").strip()
    return {"present": True, "type": kind, "value": out}


def defaults_write(domain: str, key: str, pref: dict) -> None:
    if not pref.get("present"):
        run(["defaults", "delete", domain, key])
        return
    flag = {"string": "-string", "integer": "-int", "float": "-float",
            "boolean": "-bool"}.get(pref["type"], "-string")
    value = pref["value"]
    if pref["type"] == "boolean":
        value = "true" if value in ("1", "true", "YES", True) else "false"
    rc, _, err = run(["defaults", "write", domain, key, flag, str(value)])
    if rc != 0:
        raise HarnessError(f"defaults write {domain} {key}: {err}")


# ------------------------------------------------------------------- helpers

def sha256(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def ensure_helpers() -> None:
    """Build fakedock and sgdprobe in the guest from the pushed sources.

    Only ever into a name this harness owns. A binary already at that name
    with no stamp of ours is someone else's helper, and is left alone with a
    loud refusal rather than overwritten -- unless it identifies itself as
    ours, which is how a build made by hand before the stamp existed is
    adopted.
    """
    for name, source, identity in (("fakedock", "fakedock.m", ["bundle-id"]),
                                   ("sgdprobe", "sgdprobe.m", [])):
        src = os.path.join(HERE, source)
        binary, stamp = f"{BIN}/{name}", f"{BIN}/.{name}.sha256"
        want = sha256(src)
        if os.path.exists(binary):
            have = open(stamp).read().strip() if os.path.exists(stamp) else None
            if have is None:
                rc, out, err = run([binary, *identity])
                ours = BUNDLE_ID in out if name == "fakedock" else "sgdprobe screens" in err
                if not ours:
                    raise HarnessError(f"{binary} exists and is not this harness's; "
                                       "refusing to overwrite it")
            if have == want:
                continue
        tmp = f"{binary}.build-{os.getpid()}"
        rc, out, err = run(["clang", "-fobjc-arc", "-framework", "Cocoa", "-o", tmp, src],
                           timeout=180)
        if rc != 0:
            raise HarnessError(f"building {name} failed:\n{err}")
        os.replace(tmp, binary)
        with open(stamp, "w") as fh:
            fh.write(want + "\n")
        print(f"  built {binary}", flush=True)
    ensure_app_bundle()


def ensure_app_bundle() -> None:
    """Wrap fakedock in fakedock.app, ad-hoc signed, rebuilt with the binary."""
    stamp = f"{BIN}/.fakedock.app.sha256"
    want = sha256(FAKEDOCK)
    if os.path.exists(FAKEDOCK_APP):
        have = open(stamp).read().strip() if os.path.exists(stamp) else None
        if have == want:
            return
        if have is None:
            try:
                with open(f"{FAKEDOCK_APP}/Contents/Info.plist", "rb") as fh:
                    ours = plistlib.load(fh).get("CFBundleIdentifier") == BUNDLE_ID
            except (OSError, ValueError):
                ours = False
            if not ours:
                raise HarnessError(f"{FAKEDOCK_APP} exists and is not this harness's; "
                                   "refusing to overwrite it")
    tmp = f"{BIN}/.fakedock.app.build-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(f"{tmp}/Contents/MacOS")
    with open(f"{tmp}/Contents/Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleIdentifier": BUNDLE_ID, "CFBundleName": "fakedock",
                       "CFBundleExecutable": "fakedock", "CFBundlePackageType": "APPL",
                       "CFBundleShortVersionString": "1", "CFBundleVersion": "1"}, fh)
    shutil.copy2(FAKEDOCK, f"{tmp}/Contents/MacOS/fakedock")
    rc, out, err = run(["codesign", "--force", "--sign", "-", tmp], timeout=60)
    if rc != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HarnessError(f"signing fakedock.app failed: {err}")
    shutil.rmtree(FAKEDOCK_APP, ignore_errors=True)
    os.rename(tmp, FAKEDOCK_APP)
    with open(stamp, "w") as fh:
        fh.write(want + "\n")
    print(f"  built {FAKEDOCK_APP}", flush=True)


class Helper:
    """One fakedock process, driven a line at a time over its stdin."""

    def __init__(self, args, timeout=20.0):
        self.args = args
        self.p = subprocess.Popen([FAKEDOCK_RUN, *args], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=open(LOG, "a"))
        self.buf = b""
        self.state = self._line(timeout)

    @property
    def pid(self):
        return self.p.pid

    def _line(self, timeout):
        deadline = time.time() + timeout
        while b"\n" not in self.buf:
            left = deadline - time.time()
            if left <= 0:
                raise HarnessError(f"fakedock {self.args[0]} did not answer in {timeout}s")
            ready, _, _ = select.select([self.p.stdout], [], [], left)
            if ready:
                chunk = os.read(self.p.stdout.fileno(), 65536)
                if not chunk:
                    raise HarnessError(f"fakedock {self.args[0]} exited")
                self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        text = line.decode(errors="replace").strip()
        if not text.startswith("ok "):
            raise HarnessError(f"fakedock: {text}")
        return json.loads(text[3:])

    def send(self, command: str, timeout=10.0) -> dict:
        self.p.stdin.write((command + "\n").encode())
        self.p.stdin.flush()
        self.state = self._line(timeout)
        return self.state

    def alive(self) -> bool:
        return self.p.poll() is None

    def close(self) -> None:
        """End of input is fakedock's own signal to quit."""
        if self.p.poll() is None:
            try:
                self.p.stdin.close()
            except OSError:
                pass
            try:
                self.p.wait(5)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait(5)


class Watch:
    """sgdprobe watch in the background: start it, act, read what changed."""

    def __init__(self, duration_ms, pids=(), ids=(), interval_ms=15):
        args = [PROBE, "watch", str(interval_ms), str(duration_ms)]
        args += [f"pid={p}" for p in pids] + [f"id={i}" for i in ids]
        self.p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.duration_ms = duration_ms
        # Read the first sample before returning, so whatever the caller does
        # next is known to come after it.
        ready, _, _ = select.select([self.p.stdout], [], [], 5)
        self.first = self.p.stdout.readline().decode() if ready else ""

    def samples(self) -> list:
        rest, _ = self.p.communicate(timeout=self.duration_ms / 1000.0 + 15)
        out = []
        for line in [self.first] + rest.decode(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out


# ------------------------------------------------------------------ geometry

def rect(v) -> list:
    """[x, y, w, h] from rift's {"origin", "size"} or a list."""
    if v is None:
        return None
    if isinstance(v, dict):
        o, s = v.get("origin", {}), v.get("size", {})
        return [o.get("x", 0), o.get("y", 0), s.get("width", 0), s.get("height", 0)]
    return list(v)


def close(a, b, tol=TOL) -> bool:
    return a is not None and b is not None and all(abs(p - q) <= tol for p, q in zip(a, b))


def insets(inner, outer) -> dict:
    """How far `inner` sits inside `outer` on each side, in whole points."""
    if inner is None or outer is None:
        return None
    return {"left": round(inner[0] - outer[0]), "top": round(inner[1] - outer[1]),
            "right": round(outer[0] + outer[2] - inner[0] - inner[2]),
            "bottom": round(outer[1] + outer[3] - inner[1] - inner[3])}


def inset_rect(r, top, left, bottom, right) -> list:
    return [r[0] + left, r[1] + top, max(r[2] - left - right, 0), max(r[3] - top - bottom, 0)]


def union(rects) -> list:
    rects = [r for r in rects if r]
    if not rects:
        return None
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    return [x0, y0, x1 - x0, y1 - y0]


def contains_point(r, x, y) -> bool:
    return r[0] <= x < r[0] + r[2] and r[1] <= y < r[1] + r[3]


def gaps_between(rects):
    """The narrowest gap between two tiles side by side, and between two tiles
    one above the other; None where no two tiles sit that way."""
    h = v = None
    for a in rects:
        for b in rects:
            if a is b:
                continue
            overlap_y = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
            overlap_x = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
            gx = b[0] - (a[0] + a[2])
            gy = b[1] - (a[1] + a[3])
            if overlap_y > 20 and gx >= -TOL:
                h = gx if h is None else min(h, gx)
            if overlap_x > 20 and gy >= -TOL:
                v = gy if v is None else min(v, gy)
    return (round(h) if h is not None else None, round(v) if v is not None else None)


def reach(edge: str, r, display) -> float:
    """How far into `display` from `edge` the rectangle reaches
    (src/sys/external_dock.rs, `reach`)."""
    if edge == "left":
        return r[0] + r[2] - display[0]
    if edge == "right":
        return display[0] + display[2] - r[0]
    if edge == "top":
        return r[1] + r[3] - display[1]
    return display[1] + display[3] - r[1]


def intersect(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1 - x0, y1 - y0]


def expected_reservation(state: dict):
    """What rift should reserve for the fake dock, worked out the way
    docs/external-docks.md describes it: the bar, clipped to its window, is
    measured from the display's edge; a window cut to the bar is the bar; a
    bar that has left its window, or a window that is not showing, reserves
    nothing. (edge, whole points) or None."""
    if not state or not state.get("visible"):
        return None
    display, window, bar = state["display_bounds"], state["window"], state["bar"]
    edge = state["edge"]
    clipped = intersect(bar, window)
    if clipped is None:
        return None
    window_reach = reach(edge, window, display)
    bar_reach = reach(edge, clipped, display)
    thickness = bar_reach if window_reach - bar_reach > TIGHT_WINDOW_SLACK else window_reach
    return edge, math.ceil(thickness)


def apply_reservation(frame, display, edge, thickness) -> list:
    """rift's `external_dock::apply`: a limit measured from the display's own
    edge, so space Apple's Dock or the menu bar already cleared costs nothing
    more."""
    x, y, w, h = frame
    if edge == "left":
        limit = display[0] + thickness
        if limit > x:
            w, x = max(w - (limit - x), 0), limit
    elif edge == "right":
        limit = display[0] + display[2] - thickness
        w = max(min(w, limit - x), 0)
    elif edge == "top":
        limit = display[1] + thickness
        if limit > y:
            h, y = max(h - (limit - y), 0), limit
    else:
        limit = display[1] + display[3] - thickness
        h = max(min(h, limit - y), 0)
    return [x, y, w, h]


DOCK_SIDES = {1: "top", 2: "bottom", 3: "left", 4: "right"}


def dock_screen(info: dict):
    """The display Apple's Dock is on: the one holding the centre of its rect."""
    r = (info.get("dock") or {}).get("rect")
    if not r:
        return None
    cx, cy = r[0] + r[2] / 2, r[1] + r[3] / 2
    for s in info["screens"]:
        if contains_point(s["bounds"], cx, cy):
            return s
    return None


def dock_side(info: dict):
    return DOCK_SIDES.get((info.get("dock") or {}).get("orientation"))


def expected_frame(screen: dict, info: dict, inject=()) -> list:
    """The usable part of a display, from first principles.

    The menu bar takes its height plus the one point macOS leaves out of it
    (src/sys/screen.rs: the height is reported "without the topmost usable
    pixel"), and nothing when it auto-hides on a display without a notch.
    Apple's Dock takes its thickness on its own side of the one display it is
    on, and nothing while it auto-hides. The Dock's thickness is the rect the
    window server reports for it; that it agrees with AppKit's visibleFrame is
    checked separately, because both readings come from the same place in
    rift.
    """
    x, y, w, h = screen["bounds"]
    top = 0 if info.get("menubar_autohide") else screen["menubar_height"] + 1
    left = right = bottom = 0
    holder = dock_screen(info)
    dock = info.get("dock") or {}
    if holder and holder["id"] == screen["id"] and not dock.get("autohide"):
        side = dock_side(info)
        if "dock-mirror" in inject:
            side = {"left": "right", "right": "left", "bottom": "top", "top": "bottom"}.get(side)
        rw, rh = dock["rect"][2], dock["rect"][3]
        if side == "left":
            left = rw
        elif side == "right":
            right = rw
        elif side == "bottom":
            bottom = rh
        elif side == "top":
            top += rh
    return [x + left, y + top, w - left - right, h - top - bottom]


def effective_gaps(gaps: dict, uuid: str, inject=()) -> dict:
    """`GapSettings::effective_for_display`: a per-display override replaces
    the outer or inner gaps whole."""
    outer = dict(gaps.get("outer") or {})
    inner = dict(gaps.get("inner") or {})
    override = (gaps.get("per_display") or {}).get(uuid) or {}
    if override.get("outer"):
        outer = dict(override["outer"])
    if override.get("inner"):
        inner = dict(override["inner"])
    if "gap+7" in inject:
        outer = {k: v + 7 for k, v in outer.items()}
        inner = {k: v + 7 for k, v in inner.items()}
    return {"outer": outer, "inner": inner}


def tiling_area(frame, gaps) -> list:
    o = gaps["outer"]
    return inset_rect(frame, o.get("top", 0), o.get("left", 0), o.get("bottom", 0), o.get("right", 0))


def roles_of(screens: list) -> dict:
    """display id -> a name that survives renumbering: `main` for the display
    with the menu bar's origin, then `side`, `side2`... left to right."""
    out = {}
    others = sorted((s for s in screens if not s.get("main")), key=lambda s: s["bounds"][0])
    for s in screens:
        if s.get("main"):
            out[s["id"]] = "main"
    for n, s in enumerate(others):
        out[s["id"]] = "side" if n == 0 else f"side{n + 1}"
    return out


# ------------------------------------------------------------------- results

class Result:
    """One scenario's record: raw readings, what was observed in comparable
    form, and the verdicts."""

    def __init__(self, name):
        self.name = name
        self.raw = {}
        self.observed = {}
        self.checks = []
        self.error = None
        self.notes = []

    def check(self, cid, ok, msg, kind="guard"):
        self.checks.append({"id": cid, "ok": bool(ok), "msg": msg, "kind": kind})

    def as_dict(self):
        return {"observed": self.observed, "checks": self.checks, "error": self.error,
                "notes": self.notes}


def cid_ok(checks, cid):
    return next((c["ok"] for c in checks if c["id"] == cid), None)


# ---------------------------------------------------------------- judgement
#
# Each judge takes a raw record and returns (observed, checks). Nothing in
# here reads the guest, which is what lets --selftest run them anywhere.

def judge_geometry(raw: dict, inject=()) -> tuple:
    """The tiling area each display leaves, against first principles, AppKit
    and the tiles the window server shows."""
    observed, checks = {}, []

    characterised = bool(raw.get("characterise"))

    def check(cid, ok, msg, kind="guard"):
        if characterised and kind == "guard":
            return
        checks.append({"id": cid, "ok": bool(ok), "msg": msg, "kind": kind})

    info = raw["screens"]
    roles = roles_of(info["screens"])
    want = raw.get("want") or {}
    side = dock_side(info)
    holder = dock_screen(info)
    dock = info.get("dock") or {}
    env = {"dock_side": side, "dock_autohide": bool(dock.get("autohide")),
           "dock_on": roles.get(holder["id"]) if holder else None,
           "menubar_autohide": bool(info.get("menubar_autohide"))}
    observed["env"] = env
    # The environment the scenario asked for has to be the one measured, or
    # the verdicts below are about the wrong thing.
    for key, value in want.items():
        check(f"env.{key}", env.get(key) == value,
              f"asked for {key}={value!r}, the guest reports {env.get(key)!r}", kind="precondition")

    frames = {d["uuid"]: rect(d["frame"]) for d in raw["rift_displays"]}
    for s in info["screens"]:
        role = roles[s["id"]]
        bounds = s["bounds"]
        frame = frames.get(s["uuid"])
        if frame is None:
            check(f"{role}.listed", False, f"rift lists no display {s['uuid']}")
            continue
        exp = expected_frame(s, info, inject)
        got = insets(frame, bounds)
        observed[f"{role}.rift_insets"] = got
        observed[f"{role}.info_apple_insets"] = insets(s["visible"], bounds)
        check(f"{role}.frame", close(frame, exp),
              f"rift's usable frame insets {got}, expected {insets(exp, bounds)} "
              f"(menu bar {s['menubar_height']}+1 unless hidden, Dock {side} "
              f"{'hidden' if dock.get('autohide') else 'shown'} on "
              f"{roles.get(holder['id']) if holder else 'no display'})")
        if holder and holder["id"] == s["id"] and not dock.get("autohide") and side:
            apple = insets(s["visible"], bounds)[side]
            mine = got[side] - (s["menubar_height"] + 1 if side == "top" else 0)
            if side == "top":
                apple -= s["menubar_height"]
            check(f"{role}.dock-matches-appkit", abs(mine - apple) <= TOL,
                  f"rift reserves {mine}pt for the Dock on the {side}; AppKit's visibleFrame "
                  f"reserves {apple}pt (LE-19)")
        # The tiles: every tile this harness put on the display, as the window
        # server shows them.
        on_role = [t for t in raw["tiles"] if t["role"] == role]
        mine_tiles = [t for t in on_role if t.get("mine", True)]
        mine_tiled = [t for t in mine_tiles if t.get("tiled") and t.get("frame")]
        check(f"{role}.tiles-tiled", len(mine_tiled) == len(mine_tiles) and mine_tiles,
              f"{len(mine_tiled)} of {len(mine_tiles)} test windows tiled on {role}",
              kind="precondition")
        tiled = [t for t in on_role if t.get("tiled") and t.get("frame")]
        foreign = [t for t in tiled if not t.get("mine", True)]
        if foreign:
            observed[f"{role}.info_foreign_tiled"] = [t.get("app") for t in foreign]
        if not tiled:
            continue
        gaps = effective_gaps(raw["gaps"], s["uuid"], inject)
        area = tiling_area(frame, gaps)
        u = union([t["frame"] for t in tiled])
        observed[f"{role}.tile_insets"] = insets(u, bounds)
        check(f"{role}.tiles-fill-area", close(u, area),
              f"tiles span insets {insets(u, bounds)}, the tiling area is {insets(area, bounds)} "
              f"(rift's frame less outer gaps {gaps['outer']})")
        hgap, vgap = gaps_between([t["frame"] for t in tiled])
        observed[f"{role}.inner_gaps"] = {"horizontal": hgap, "vertical": vgap}
        if hgap is not None:
            want_h = gaps["inner"].get("horizontal", 0)
            check(f"{role}.inner-horizontal", abs(hgap - want_h) <= TOL,
                  f"tiles side by side are {hgap}pt apart, inner.horizontal is {want_h}")
        if vgap is not None:
            want_v = gaps["inner"].get("vertical", 0)
            check(f"{role}.inner-vertical", abs(vgap - want_v) <= TOL,
                  f"tiles one above another are {vgap}pt apart, inner.vertical is {want_v}")
    if characterised:
        observed["followed"] = bool(raw.get("converged"))
    if "followed_back" in raw:
        check("followed-back", raw["followed_back"],
              f"after the menu bar was shown again, rift's frames "
              f"{'came back in ' + str(round(raw.get('followed_back_s', 0), 1)) + 's' if raw['followed_back'] else 'stayed on the auto-hidden geometry'}")
    if "converged" in raw:
        check("converged", raw["converged"],
              f"rift's frames and the tiles reached the expected tiling area "
              f"{'in ' + str(round(raw.get('latency_s', 0), 1)) + 's' if raw['converged'] else 'never, within the wait'}")
        observed["info_latency_s"] = round(raw.get("latency_s", 0), 1)
    return observed, checks


def roles_by_bounds(screens: list) -> dict:
    roles = roles_of(screens)
    return {tuple(s["bounds"]): roles[s["id"]] for s in screens}


def tile_unions(sample_rows, tiles) -> dict:
    """role -> union of that role's tiles in one sample (on-screen ones only)."""
    by_wsid = {t["wsid"]: t["role"] for t in tiles}
    out = {}
    for row in sample_rows:
        wsid, _pid, onscreen, _layer, _alpha, x, y, w, h = row
        role = by_wsid.get(wsid)
        if role and onscreen:
            out.setdefault(role, []).append([x, y, w, h])
    return {role: union(rs) for role, rs in out.items()}


def movement(samples, tiles, t_action) -> dict:
    """role -> (first move in ms after the action or None, final union)."""
    if not samples:
        return {}
    first = tile_unions(samples[0]["w"], tiles)
    final = tile_unions(samples[-1]["w"], tiles)
    out = {}
    for role in set(first) | set(final):
        moved = None
        for s in samples:
            u = tile_unions(s["w"], tiles).get(role)
            if not close(u, first.get(role)):
                moved = s["t"] - t_action
                break
        out[role] = (moved, final.get(role), first.get(role))
    return out


def timing_class(delay):
    if delay is None:
        return "none"
    if delay < SETTLE_MS:
        return "at-once"
    if delay <= SETTLED_MAX_MS:
        return "settled"
    return "late"


def judge_docksteps(raw: dict, inject=()) -> tuple:
    """The fake dock, one step at a time: where the tiles end up, and when."""
    observed, checks = {}, []

    def check(cid, ok, msg, kind="guard"):
        checks.append({"id": cid, "ok": bool(ok), "msg": msg, "kind": kind})

    screens = raw["screens"]["screens"]
    roles = roles_of(screens)
    by_bounds = roles_by_bounds(screens)
    uuid_of = {roles[s["id"]]: s["uuid"] for s in screens}
    bounds_of = {roles[s["id"]]: s["bounds"] for s in screens}
    base = raw["base_frames"]
    previous = {}
    check("detected", raw.get("bundle_seen"),
          f"rift sees fakedock's bundle id as {raw.get('bundle_id')!r}, expected {BUNDLE_ID!r}",
          kind="precondition")
    for step in raw["steps"]:
        name, kind = step["name"], step["kind"]
        state = step.get("dock")
        reservation = expected_reservation(state) if step.get("dock_on") else None
        if reservation and "reservation+10" in inject:
            reservation = (reservation[0], reservation[1] + 10)
        dock_role = by_bounds.get(tuple(state["display_bounds"])) if state else None
        moves = movement(step["samples"], raw["tiles"], step["t_action"])
        obs = {}
        for role, frame in base.items():
            if role not in moves:
                continue
            delay, final, first = moves[role]
            gaps = effective_gaps(raw["gaps"], uuid_of[role], inject)
            want_frame = frame
            if reservation and dock_role == role:
                want_frame = apply_reservation(frame, bounds_of[role], reservation[0], reservation[1])
            want_union = tiling_area(want_frame, gaps)
            cls = timing_class(delay)
            if kind == "settled" and "settle-at-once" in inject:
                kind_now = "at-once"
            else:
                kind_now = kind
            obs[role] = {"tile_insets": insets(final, bounds_of[role]), "timing": cls}
            before = previous.get(role, tiling_area(frame, gaps))
            changes = not close(want_union, before)
            previous[role] = want_union
            if kind_now == "characterize":
                obs[role]["info_delay_ms"] = round(delay) if delay is not None else None
                continue
            if kind_now != "none":
                check(f"{name}.{role}.lands", close(final, want_union),
                      f"{name}: {role} tiles span {insets(final, bounds_of[role])}, expected "
                      f"{insets(want_union, bounds_of[role])}"
                      + (f" (dock {reservation[0]} {reservation[1]}pt)" if reservation and dock_role == role else ""))
            if kind_now == "none" or not changes:
                check(f"{name}.{role}.still", delay is None,
                      f"{name}: {role} tiles {'stayed put' if delay is None else 'moved ' + str(round(delay)) + 'ms in'}"
                      + (" -- nothing that holds for the settle should move them" if kind_now == "none" else ""))
            elif kind_now == "settled":
                check(f"{name}.{role}.settles", cls == "settled",
                      f"{name}: {role} tiles moved {'never' if delay is None else str(round(delay)) + 'ms'} "
                      f"after the change; a dock change must hold {SETTLE_MS}ms first and is found "
                      f"within {SETTLED_MAX_MS}ms")
                obs[role]["info_delay_ms"] = round(delay) if delay is not None else None
            elif kind_now == "at-once":
                check(f"{name}.{role}.at-once", cls == "at-once",
                      f"{name}: {role} tiles moved {'never' if delay is None else str(round(delay)) + 'ms'} "
                      f"after the change; quitting the dock or changing the config applies at once, "
                      f"without the {SETTLE_MS}ms settle")
                obs[role]["info_delay_ms"] = round(delay) if delay is not None else None
        if step.get("rift_frames") is not None:
            for role, frame in step["rift_frames"].items():
                want_frame = base.get(role)
                if want_frame is None:
                    continue
                if reservation and dock_role == role:
                    want_frame = apply_reservation(want_frame, bounds_of[role], reservation[0], reservation[1])
                if kind not in ("none", "characterize"):
                    check(f"{name}.{role}.frame", close(frame, want_frame),
                          f"{name}: rift's frame for {role} has insets {insets(frame, bounds_of[role])}, "
                          f"expected {insets(want_frame, bounds_of[role])}")
        if reservation:
            obs["reservation"] = {"on": dock_role, "edge": reservation[0], "thickness": reservation[1]}
        observed[name] = obs
    if raw.get("dock_listed") is not None:
        check("dock-not-admitted", not raw["dock_listed"],
              f"rift lists the fake dock's panel as a window: {raw['dock_listed']}")
    return observed, checks


def is_panel(row) -> bool:
    """A level-25 rift window big enough to be an overlay. rift's status item
    sits at the same level, in the menu bar, and is a few dozen points tall."""
    return row[3] == NS_STATUS_WINDOW_LEVEL and row[8] >= 50


def panel_flash(samples, t_action):
    """The rift overlay panels that came on screen after the action:
    (first on, when it went off, their rows while on, still on at the end).

    The sampler prints a line only when something changes, so a panel that
    holds still is on from the sample that shows it until the next sample
    that does not; that next sample, not the last one showing it, is when it
    went. A panel already on screen before the action is not a flash of it."""
    on_rows = []
    first_on = off_at = None
    steady = {r[0] for r in samples[0]["w"] if r[2]} if samples else set()
    for s in samples:
        on = [r for r in s["w"] if is_panel(r) and r[2] and r[0] not in steady]
        if s["t"] < t_action - 5:
            continue
        if on:
            first_on = s["t"] if first_on is None else first_on
            off_at = None
            on_rows.append((s["t"], on))
        elif first_on is not None and off_at is None:
            off_at = s["t"]
    still = bool(samples) and any(is_panel(r) and r[2] and r[0] not in steady
                                  for r in samples[-1]["w"])
    return first_on, off_at, on_rows, still


# AppKit animates a panel it orders in or out unless told not to: it springs
# in from a little under full size and fades out after `orderOut`. The halo's
# panel is left on that default, so it stays on screen about this long after
# its own flash has finished drawing.
CLOSE_ANIMATION_MS = 400


def judge_halo(raw: dict, inject=()) -> tuple:
    """The halo, as far as the window server can see it.

    What it shows is the panel, not the ring: a borderless level-25 window
    covering the usable frame of the display the window is on, ordered in for
    the flash and out after it. The ring inside it is layer content, which
    only a screen capture could see, and a LaunchAgent in the guest has no
    Screen Recording. So the panel's frame, level and timing are asserted,
    and that the window it flashed for lies inside it."""
    observed, checks = {}, []

    def check(cid, ok, msg, kind="guard"):
        checks.append({"id": cid, "ok": bool(ok), "msg": msg, "kind": kind})

    duration = raw["duration_ms"]
    limit = duration + CLOSE_ANIMATION_MS
    if "halo-duration/10" in inject:
        limit = duration / 10
    for flash in raw["flashes"]:
        name, expect = flash["name"], flash["expect"]
        first_on, off_at, on_rows, still = panel_flash(flash["samples"], flash["t_action"])
        obs = {"flashed": first_on is not None}
        if not expect:
            check(f"{name}.quiet", first_on is None,
                  f"{name}: {'no' if first_on is None else 'a'} halo appeared"
                  + ("" if first_on is None else f", {round(first_on - flash['t_action'])}ms in")
                  + f" -- {flash.get('why', 'nothing here should flash')}")
            observed[name] = obs
            continue
        within = flash.get("within_ms", 700)
        check(f"{name}.appears", first_on is not None and first_on - flash["t_action"] <= within,
              f"{name}: the halo {'never came on screen' if first_on is None else 'came on screen ' + str(round(first_on - flash['t_action'])) + 'ms after the command'}")
        if first_on is None:
            observed[name] = obs
            continue
        span = (off_at if off_at is not None else flash["samples"][-1]["t"]) - first_on
        obs["info_span_ms"] = round(span)
        obs["span"] = "within-duration" if span <= duration + 50 else \
            "duration-and-close-animation" if span <= duration + CLOSE_ANIMATION_MS else "longer"
        check(f"{name}.goes", not still and span <= limit,
              f"{name}: the halo was on screen {round(span)}ms (duration_ms {duration}, plus up to "
              f"{CLOSE_ANIMATION_MS}ms of AppKit's close animation) and "
              f"{'is still on screen' if still else 'has gone'}")
        levels = sorted({r[3] for _, rows in on_rows for r in rows})
        obs["levels"] = levels
        check(f"{name}.level", levels == [NS_STATUS_WINDOW_LEVEL],
              f"{name}: halo panel levels {levels}, expected [{NS_STATUS_WINDOW_LEVEL}] (NSStatusWindowLevel)")
        bounds = [r[5:9] for _, rows in on_rows for r in rows]
        alphas = [r[4] for _, rows in on_rows for r in rows]
        sf, wf = flash.get("screen_frame"), flash.get("window_frame")
        covers = sf is not None and any(close(b, sf) for b in bounds)
        obs["covers_display_frame"] = covers
        check(f"{name}.covers-display", covers,
              f"{name}: the halo panel's bounds {bounds[:1]}... never matched the usable frame "
              f"{sf} of the display the window is on")
        if wf is not None and sf is not None:
            inside = wf[0] >= sf[0] - TOL and wf[1] >= sf[1] - TOL and \
                wf[0] + wf[2] <= sf[0] + sf[2] + TOL and wf[1] + wf[3] <= sf[1] + sf[3] + TOL
            check(f"{name}.window-inside", inside,
                  f"{name}: the window {wf} lies {'inside' if inside else 'outside'} the panel {sf}")
        # How AppKit animates the panel: comparable, not judged.
        obs["opens_scaled"] = bool(sf) and bool(bounds) and bounds[0][2] < sf[2] - TOL
        obs["closes_fading"] = any(a < 1 for a in alphas)
        observed[name] = obs
    return observed, checks


def judge_panels(raw: dict, inject=()) -> tuple:
    """Rift's panels at rest and across rebuilds."""
    observed, checks = {}, []

    def check(cid, ok, msg, kind="guard"):
        checks.append({"id": cid, "ok": bool(ok), "msg": msg, "kind": kind})

    before, after = raw["before"], raw["after"]
    on = [w for w in before if w["onscreen"] and w["layer"] == NS_STATUS_WINDOW_LEVEL
          and w["bounds"][3] >= 50]
    check("rest.nothing-on-screen", not on,
          f"{len(on)} of rift's level-25 panels on screen at rest: {[w['bounds'] for w in on]}")
    observed["rest.level25"] = sorted({w["layer"] for w in before if w["layer"] >= 3})
    cycles = raw["cycles"]
    used = [c.get("panel") for c in cycles]
    flashed = [u for u in used if u is not None]
    check("rebuild.flashes", len(flashed) == len(cycles),
          f"{len(flashed)} of {len(cycles)} flashes after a config set showed a panel", kind="precondition")
    distinct = len(set(flashed)) == len(flashed)
    observed["rebuild.new_panel_each_time"] = distinct
    check("rebuild.rebuilt", distinct and flashed,
          f"panels used across {len(cycles)} config sets: {flashed}; a runtime config set drops "
          f"the halo window, so each flash after one needs a new panel (IC-11)")
    allowed = raw.get("allowed_growth", 1)
    if "leak" in inject:
        allowed = -1
    grew = len(after) - len(before)
    new = sorted({w["wsid"] for w in after} - {w["wsid"] for w in before})
    observed["rebuild.growth"] = max(grew, 0) if grew <= allowed else grew
    check("rebuild.no-leak", grew <= allowed,
          f"rift owned {len(before)} windows before {len(cycles)} rebuilds and {len(after)} after "
          f"(new: {new}); old panels must be destroyed, not ordered out and kept")
    return observed, checks


def stack_orientation(layout_kind):
    """horizontal or vertical for a stack container's kind, else None."""
    kind = (layout_kind or "").replace("_", "").lower()
    if kind == "horizontalstack":
        return "horizontal"
    if kind == "verticalstack":
        return "vertical"
    return None


def judge_stackline(raw: dict, inject=()) -> tuple:
    observed, checks = {}, []

    def check(cid, ok, msg, kind="guard"):
        checks.append({"id": cid, "ok": bool(ok), "msg": msg, "kind": kind})

    thickness = raw["thickness"]
    for case in raw["cases"]:
        # Named by the stack's own orientation, not by which came first: a
        # desktop switched back to stack gets the stack tree it last had (LE-04),
        # so the first orientation depends on what the desktop did before.
        name = case["name"]
        if case["members"] >= 2 and case["orientation"]:
            name = f"stack-{case['orientation']}"
        stack = union(case["stack_frames"]) if case["stack_frames"] else None
        bars = [w for w in case["rift_windows"] if w["onscreen"] and w["layer"] == 0]
        obs = {"bars": len(bars), "info_orientation_of_stack": case["orientation"]}
        if "listed" in case:
            bad = admitted(case["listed"], raw.get("rift_pid"), case["rift_windows"])
            check(f"{name}.not-admitted", not bad,
                  f"{name}: rift lists {len(bad)} of its own windows as managed: {bad}")
        if case["members"] >= 2:
            check(f"{name}.is-a-stack", case["orientation"] is not None,
                  f"{name}: the desktop's tree is {case.get('layout_kind')!r}, not a stack",
                  kind="precondition")
        if case["members"] < 2:
            check(f"{name}.hidden", not bars,
                  f"{name}: {len(bars)} stack line(s) on screen for a stack of {case['members']} "
                  f"-- a stack of one has nothing to switch between")
            observed[name] = obs
            continue
        check(f"{name}.shown", len(bars) == 1,
              f"{name}: {len(bars)} stack line(s) on screen for a stack of {case['members']}")
        if len(bars) != 1 or stack is None:
            observed[name] = obs
            continue
        b = bars[0]["bounds"]
        horizontal = b[2] > b[3]
        obs["orientation"] = "horizontal" if horizontal else "vertical"
        want = case["orientation"]
        if "stack-flip" in inject:
            want = "vertical" if want == "horizontal" else "horizontal"
        check(f"{name}.orientation", obs["orientation"] == want,
              f"{name}: the stack line is {obs['orientation']} ({b}) for a {case['orientation']} stack")
        # Where it sits against the stack it belongs to, in whole points.
        obs["offset"] = {"dx": round(b[0] - stack[0]), "dy": round(b[1] - stack[1]),
                         "w": round(b[2]), "h": round(b[3]),
                         "stack_w": round(stack[2]), "stack_h": round(stack[3])}
        if horizontal:
            beside = b[1] + b[3] <= stack[1] + TOL and abs(b[0] - stack[0]) <= thickness + TOL
            along = abs(b[2] - stack[2]) <= thickness * 2 + TOL
            where = "above"
        else:
            beside = b[0] + b[2] <= stack[0] + TOL and abs(b[1] - stack[1]) <= thickness + TOL
            along = abs(b[3] - stack[3]) <= thickness * 2 + TOL
            where = "left of"
        check(f"{name}.placed", beside and along,
              f"{name}: stack line at {b}, stack at {[round(v) for v in stack]}; it should lie "
              f"{where} the stack and run its length")
        area = case.get("tiling_area")
        if area:
            obs["stack_insets"] = insets(stack, area)
        observed[name] = obs
    return observed, checks


def judge_menubar(raw: dict, inject=()) -> tuple:
    """rift's status item: something new in the main display's menu bar strip
    while `menu_bar.enabled` is on, gone when it is off. Whose window it is,
    rift's or a system process's, is recorded."""
    observed, checks = {}, []

    def check(cid, ok, msg, kind="guard"):
        checks.append({"id": cid, "ok": bool(ok), "msg": msg, "kind": kind})

    before_rift = {w["wsid"] for w in raw["before"]}
    new_rift = [w for w in raw["enabled"] if w["wsid"] not in before_rift and w["onscreen"]]
    before_strip = {w["wsid"] for w in raw.get("strip_before", [])}
    new_strip = [w for w in raw.get("strip_enabled", []) if w["wsid"] not in before_strip
                 and w["onscreen"]]
    shown = new_rift + [w for w in new_strip if w["wsid"] not in {x["wsid"] for x in new_rift}]
    # Recorded, not judged. On macOS 27.2 no new window of any owner appears
    # for rift's status item, whose actor does create it (src/actor/menu_bar.rs):
    # the menu bar's extras are not separate CGWindowList windows there, so
    # presence cannot be asserted this way. A build or a macOS that does give
    # it a window shows up as a change.
    observed["enabled.status_item_window"] = sorted({w["owner"] for w in shown}) or "none"
    strip = raw["menubar_strip"]
    for w in shown[:1]:
        inside = w["bounds"][1] >= strip[1] - TOL and \
            w["bounds"][1] + w["bounds"][3] <= strip[1] + strip[3] + TOL
        observed["enabled.layer"] = w["layer"]
        observed["enabled.in_menu_bar"] = inside
        check("enabled.in-menu-bar", inside,
              f"the status item ({w['owner']}) is at {w['bounds']}, the menu bar strip is {strip}")
    if "listed_enabled" in raw:
        bad = admitted(raw["listed_enabled"], raw.get("rift_pid"), raw["enabled"])
        check("enabled.not-admitted", not bad,
              f"rift lists {len(bad)} of its own windows as managed while the status item shows: {bad}")
    gone_ids = {w["wsid"] for w in shown}
    still = [w for w in raw["disabled"] + raw.get("strip_disabled", [])
             if w["wsid"] in gone_ids and w["onscreen"]]
    check("disabled.gone", not still,
          f"{len(still)} status item window(s) still on screen after menu_bar.enabled = false")
    return observed, checks


def judge_admission(raw: dict, inject=()) -> tuple:
    observed, checks = {}, []
    rift = set(raw["rift_wsids"])
    listed = raw["listed"]
    if "admit-rift" in inject:
        wsid = raw["rift_wsids"][0] if raw["rift_wsids"] else 999999
        listed = listed + [{"pid": raw["rift_pid"], "wsid": wsid, "space": 0}]
    bad = [w for w in listed if w["pid"] == raw["rift_pid"] or w["wsid"] in rift]
    observed["rift_windows_listed"] = len(bad)
    observed["rift_owned_windows"] = "some" if raw["rift_wsids"] else "none"
    checks.append({"id": "never-listed", "ok": not bad, "kind": "guard",
                   "msg": f"rift lists {len(bad)} of its own windows as windows it manages: {bad}"})
    return observed, checks


JUDGES = {"geometry": judge_geometry, "docksteps": judge_docksteps, "halo": judge_halo,
          "panels": judge_panels, "stackline": judge_stackline, "menubar": judge_menubar,
          "admission": judge_admission}


# ------------------------------------------------------------------ the run

class Run:
    """Everything a live run holds, and everything it has to put back."""

    def __init__(self, inject=()):
        self.inject = set(inject)
        self.helpers = []
        self.tiles = None
        self.tile_roles = {}
        self.state = {}
        self.pid = None
        self.screens = None
        self.roles = {}
        self.dock = None
        self._last = None
        self.bundle_seen = None

    # -- state the run changes, written down before it changes anything

    def save_state(self):
        tmp = STATE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=1)
        os.replace(tmp, STATE)

    def remember_config(self, key: str):
        """The value a config key had before this run first touched it."""
        originals = self.state.setdefault("config", {})
        if key not in originals:
            originals[key] = dig(config_get(), key)
            self.save_state()

    def set_config(self, key: str, value):
        self.remember_config(key)
        config_set(key, value)

    # -- the test windows

    def tiles_now(self) -> list:
        """The harness's tiles as rift and the window server have them, and
        any other app's windows tiled on a shown desktop: those share the tree
        and fill the tiling area with ours, so the area is judged by all of
        them. `mine` tells them apart."""
        ds = displays()
        shown = {d.get("space"): d["uuid"] for d in ds if d.get("space") is not None}
        role_of_uuid = {s["uuid"]: self.roles[s["id"]] for s in self.screens["screens"]}
        listed = {w.get("window_server_id"): w for w in listed_windows(ds)}
        live = {w["wsid"]: w for w in probe_windows()}
        out = []
        mine = {t["wsid"] for t in self.tiles.state["windows"]}
        for t in self.tiles.state["windows"]:
            wsid = t["wsid"]
            w = listed.get(wsid)
            lv = live.get(wsid)
            out.append({"wsid": wsid, "role": self.tile_roles.get(wsid), "mine": True,
                        "tiled": bool(w and is_tiled(w)),
                        "frame": lv["bounds"] if lv and lv["onscreen"] else None})
        for wsid, w in listed.items():
            if wsid in mine or not is_tiled(w) or w["_space"] not in shown:
                continue
            lv = live.get(wsid)
            out.append({"wsid": wsid, "role": role_of_uuid.get(shown[w["_space"]]), "mine": False,
                        "app": w.get("app_name"), "tiled": True,
                        "frame": lv["bounds"] if lv and lv["onscreen"] else None})
        return out

    def ensure_tiled(self, roles=None) -> int:
        """Tile every test window that is floating; returns how many it had to."""
        n = 0
        for _ in range(3):
            listed = {w.get("window_server_id"): w for w in listed_windows()}
            todo = [listed[t["wsid"]] for t in self.tiles.state["windows"]
                    if t["wsid"] in listed and not is_tiled(listed[t["wsid"]])
                    and (roles is None or self.tile_roles.get(t["wsid"]) in roles)]
            if not todo:
                break
            for w in todo:
                if focus(w):
                    time.sleep(0.4)
                    execute("window", "toggle-float")
                    time.sleep(0.5)
                    n += 1
        return n

    def a_tile(self, role="main"):
        listed = {w.get("window_server_id"): w for w in listed_windows()}
        for t in self.tiles.state["windows"]:
            if self.tile_roles.get(t["wsid"]) == role and t["wsid"] in listed:
                return listed[t["wsid"]]
        raise HarnessError(f"no test window on {role}")

    def snapshot(self, want=None) -> dict:
        return {"screens": probe_screens(), "rift_displays": displays(), "tiles": self.tiles_now(),
                "gaps": config_get()["settings"]["layout"]["gaps"], "want": want or {}}

    def converge(self, want=None, timeout=15.0) -> dict:
        """Wait until rift's frames and the tiles agree with the expectation,
        then return that reading; or return the last reading at the timeout."""
        def attempt():
            raw = self.snapshot(want)
            _, checks = judge_geometry(raw, self.inject)
            settled = all(c["ok"] for c in checks
                          if c["kind"] == "guard" and not c["id"].endswith("dock-matches-appkit"))
            ready = all(c["ok"] for c in checks if c["kind"] == "precondition")
            self._last = raw
            return raw if settled and ready else None

        raw, took, ok = wait_for(attempt, timeout, 0.4)
        raw = dict(raw or self._last)
        raw["converged"] = ok
        raw["latency_s"] = took
        return raw

    # -- Apple's Dock

    def restart_dock(self):
        """killall Dock, then put the scripting addition back and insist it
        is healthy: it lives inside Dock and goes with it."""
        rc, old, _ = run(["pgrep", "-x", "Dock"])
        run(["killall", "Dock"])
        new, took, ok = wait_for(lambda: (lambda o: o if o and o != old else None)(
            run(["pgrep", "-x", "Dock"])[1]), 20, 0.3)
        if not ok:
            raise HarnessError("Dock did not come back after killall")
        wait_for(lambda: any(w["onscreen"] and w["layer"] == 20 for w in probe_windows(int(new.split()[0]))),
                 15, 0.3)
        # rift replays run_on_start when Dock restarts, and that loads the
        # addition itself. Let it finish rather than inject into Dock twice at
        # once, then load it here too, the way a person would, and judge only
        # by what the payload answers. Either load also reloads rift's config
        # from its file, which is why no scenario holds a runtime config
        # change across a Dock restart.
        wait_for(lambda: run([RIFT, "sa", "status"])[0] == 0, 10, 0.5)
        self.sa_load()

    def sa_load(self):
        rc, out, err = run(["sudo", "-n", RIFT, "sa", "load"], timeout=90)
        status, took, ok = wait_for(lambda: run([RIFT, "sa", "status"])[0] == 0, 20, 0.5)
        if not ok:
            raise HarnessError(f"scripting addition not healthy after sa load: {out} {err} / "
                               f"{run([RIFT, 'sa', 'status'])[1]}")

    def dock_prefs(self) -> dict:
        return {k: defaults_read("com.apple.dock", k) for k in ("orientation", "autohide", "tilesize")}

    def set_dock(self, **prefs):
        """Write Dock preferences (None deletes one) and restart Dock."""
        self.state.setdefault("dock", self.dock_prefs())
        self.save_state()
        for key, value in prefs.items():
            if value is None:
                defaults_write("com.apple.dock", key, {"present": False})
            elif isinstance(value, bool):
                defaults_write("com.apple.dock", key, {"present": True, "type": "boolean",
                                                       "value": "true" if value else "false"})
            elif isinstance(value, int):
                defaults_write("com.apple.dock", key, {"present": True, "type": "integer",
                                                       "value": str(value)})
            else:
                defaults_write("com.apple.dock", key, {"present": True, "type": "string",
                                                       "value": value})
        self.restart_dock()


# ------------------------------------------------------------------ scenarios

SCENARIOS = []


def scenario(name, judge, catalogue, doc):
    def wrap(fn):
        SCENARIOS.append({"name": name, "fn": fn, "judge": judge, "catalogue": catalogue,
                          "doc": doc})
        return fn
    return wrap


@scenario("geometry-as-found", "geometry", ["LE-19", "DC visible frame"],
          "The guest's own Dock and menu bar: each display's usable frame, the tiles in it, the gaps")
def s_as_found(r: Run, res: Result):
    res.raw = r.converge()


def dock_variant(r: Run, res: Result, want: dict, **prefs):
    r.set_dock(**prefs)
    res.raw = r.converge(want, timeout=20)


@scenario("dock-bottom", "geometry", ["LE-19"], "Apple's Dock at the bottom")
def s_dock_bottom(r: Run, res: Result):
    dock_variant(r, res, {"dock_side": "bottom", "dock_autohide": False}, orientation="bottom",
                 autohide=False)


@scenario("dock-right", "geometry", ["LE-19"], "Apple's Dock on the right")
def s_dock_right(r: Run, res: Result):
    dock_variant(r, res, {"dock_side": "right", "dock_autohide": False}, orientation="right",
                 autohide=False)


@scenario("dock-left-autohide", "geometry", ["LE-19"],
          "Apple's Dock on the left and auto-hidden: it reserves nothing")
def s_dock_autohide(r: Run, res: Result):
    dock_variant(r, res, {"dock_side": "left", "dock_autohide": True}, orientation="left",
                 autohide=True)


@scenario("dock-left-large", "geometry", ["LE-19"],
          "Apple's Dock on the left with 64pt tiles: a thicker Dock, a narrower frame")
def s_dock_large(r: Run, res: Result):
    dock_variant(r, res, {"dock_side": "left", "dock_autohide": False}, orientation="left",
                 autohide=False, tilesize=64)


@scenario("dock-restored", "geometry", ["LE-19"],
          "The guest's Dock settings put back: the same tiling area as at the start")
def s_dock_restored(r: Run, res: Result):
    restore_dock(r)
    res.raw = r.converge(timeout=20)


def menubar_autohide_now() -> bool:
    return bool(probe_screens().get("menubar_autohide"))


def set_menubar(r: Run, hidden) -> str:
    """Auto-hide the menu bar, or put it back (hidden=None).

    On macOS 27.2 the preference, `_HIHideMenuBar`, and its notification,
    AppleInterfaceMenuBarHidingChangedNotification, do not by themselves
    change the window server's state that rift reads
    (SLSGetMenuBarAutohideEnabled): the first run of this harness waited for
    that and it never came. So the state is set with the window server's own
    setter first, and the preference written and announced after it, the
    order a real change leaves things in, so that whatever cue rift takes
    arrives after the state it reads has changed."""
    r.state.setdefault("menubar", defaults_read("NSGlobalDomain", "_HIHideMenuBar"))
    r.state.setdefault("menubar_autohide_was", menubar_autohide_now())
    r.save_state()
    want = bool(r.state["menubar_autohide_was"]) if hidden is None else bool(hidden)
    run([PROBE, "menubar-autohide", "1" if want else "0"])
    _, took, ok = wait_for(lambda: menubar_autohide_now() == want, 5, 0.25)
    if hidden is None:
        defaults_write("NSGlobalDomain", "_HIHideMenuBar", r.state["menubar"])
    else:
        defaults_write("NSGlobalDomain", "_HIHideMenuBar",
                       {"present": True, "type": "boolean", "value": "true" if hidden else "false"})
    run([PROBE, "notify", "AppleInterfaceMenuBarHidingChangedNotification"])
    return "applied" if ok else "not applied"


@scenario("menubar-autohide", "geometry", ["DC visible frame", "menu bar inset"],
          "The menu bar auto-hidden: rift's frame should start at the top of the display")
def s_menubar(r: Run, res: Result):
    how = set_menubar(r, True)
    res.notes.append(f"menu bar auto-hide {how}")
    try:
        res.raw = r.converge({"menubar_autohide": True}, timeout=20)
    finally:
        back = set_menubar(r, None)
        res.notes.append(f"menu bar put back: {back}")
        after = r.converge(timeout=20)
        res.raw["followed_back"] = after["converged"]
        res.raw["followed_back_s"] = after["latency_s"]
        if not after["converged"]:
            left = resync_rift(r)
            res.notes.append("rift stayed on the auto-hidden geometry; a Dock restart "
                             + ("brought it back" if not left else "did NOT bring it back: " + "; ".join(left)))


@scenario("menubar-state-after-cue", "geometry", ["menu bar inset"],
          "Characterised: the preference and its notification first, the window server's "
          "auto-hide state a moment later. rift re-reads the menu bar only when AppKit reports "
          "new screen parameters; its own observers listen on the in-process center")
def s_menubar_late(r: Run, res: Result):
    r.state.setdefault("menubar", defaults_read("NSGlobalDomain", "_HIHideMenuBar"))
    r.state.setdefault("menubar_autohide_was", menubar_autohide_now())
    r.save_state()
    try:
        defaults_write("NSGlobalDomain", "_HIHideMenuBar",
                       {"present": True, "type": "boolean", "value": "true"})
        run([PROBE, "notify", "AppleInterfaceMenuBarHidingChangedNotification"])
        time.sleep(1.5)
        run([PROBE, "menubar-autohide", "1"])
        _, _, applied = wait_for(menubar_autohide_now, 5, 0.25)
        res.notes.append(f"window server auto-hide {'on' if applied else 'NOT on'} after the cue")
        res.raw = r.converge({"menubar_autohide": True}, timeout=10)
        res.raw["characterise"] = True
    finally:
        back = set_menubar(r, None)
        res.notes.append(f"menu bar put back: {back}")
        after = r.converge(timeout=15)
        if not after["converged"]:
            left = resync_rift(r)
            res.notes.append("rift needed a Dock restart to read its screens again"
                             + ("" if not left else ", and that did not help: " + "; ".join(left)))


@scenario("gaps-global", "geometry", ["LE gaps"],
          "Outer gaps 20/30/40/50 and inner 15/25 at runtime: every display follows")
def s_gaps(r: Run, res: Result):
    g = fixture("gaps.json")["global"]
    r.remember_config("settings.layout.gaps")
    o, i = g["outer"], g["inner"]
    rc, out = execute("config", "set-outer-gaps", str(o["top"]), str(o["left"]),
                      str(o["bottom"]), str(o["right"]))
    rc2, out2 = execute("config", "set-inner-gaps", str(i["horizontal"]), str(i["vertical"]))
    if rc or rc2:
        raise HarnessError(f"gap setters refused: {out} {out2}")
    try:
        res.raw = r.converge(timeout=10)
    finally:
        config_set("settings.layout.gaps", r.state["config"]["settings.layout.gaps"])
        r.converge(timeout=10)


@scenario("gaps-per-display", "geometry", ["LE gaps per_display"],
          "A per-display override, keyed by the side display's UUID: only that display follows")
def s_gaps_per_display(r: Run, res: Result):
    side = next((s for s in r.screens["screens"] if r.roles[s["id"]] == "side"), None)
    if side is None:
        raise HarnessError("needs a second display")
    g = fixture("gaps.json")["per_display"]
    r.remember_config("settings.layout.gaps")
    gaps = copy.deepcopy(r.state["config"]["settings.layout.gaps"])
    gaps["per_display"] = {side["uuid"]: g}
    config_set("settings.layout.gaps", gaps)
    try:
        res.raw = r.converge(timeout=10)
    finally:
        config_set("settings.layout.gaps", r.state["config"]["settings.layout.gaps"])
        r.converge(timeout=10)


def dock_step(r: Run, raw: dict, name: str, kind: str, action, watch_ms: int = None,
              dock_on=True):
    """One change to the fake dock, with the tiles sampled across it."""
    watch_ms = watch_ms or {"settled": 5000, "at-once": 2500, "none": 3000,
                            "characterize": 5000}[kind]
    w = Watch(watch_ms, ids=[t["wsid"] for t in raw["tiles"]], interval_ms=20)
    t_action = now_ms()
    action()
    samples = w.samples()
    frames = {r.roles[s["id"]]: rect(next((d["frame"] for d in displays() if d["uuid"] == s["uuid"]), None))
              for s in r.screens["screens"]}
    raw["steps"].append({"name": name, "kind": kind, "t_action": t_action, "samples": samples,
                         "dock": r.dock.state if r.dock and r.dock.alive() else None,
                         "dock_on": dock_on and bool(r.dock and r.dock.alive()),
                         "rift_frames": frames})


@scenario("external-dock", "docksteps", ["LE-18"],
          "A fake third-party dock in settings.layout.external_docks: shown, measured, hidden, "
          "moved between edges and displays, quit")
def s_external_dock(r: Run, res: Result):
    spec = fixture("fakedock.json")
    main = next(s for s in r.screens["screens"] if r.roles[s["id"]] == "main")
    side = next((s for s in r.screens["screens"] if r.roles[s["id"]] == "side"), None)
    raw = {"screens": probe_screens(), "steps": [], "bundle_id": r.bundle_seen,
           "bundle_seen": r.bundle_seen == BUNDLE_ID,
           "gaps": config_get()["settings"]["layout"]["gaps"],
           "tiles": [{"wsid": t["wsid"], "role": t["role"]} for t in r.tiles_now()]}
    res.raw = raw
    r.set_config("settings.layout.external_docks", [BUNDLE_ID])
    time.sleep(1.0)
    r.converge(timeout=8)
    # What the displays leave before any fake dock: the reference every step's
    # expectation is built on.
    raw["base_frames"] = {r.roles[s["id"]]: rect(next(d["frame"] for d in displays() if d["uuid"] == s["uuid"]))
                          for s in raw["screens"]["screens"]}
    r.dock = None
    try:
        external_dock_steps(r, res, raw, spec, main, side)
    finally:
        if r.dock is not None:
            r.dock.close()
        config_set("settings.layout.external_docks",
                   r.state["config"]["settings.layout.external_docks"])


def external_dock_steps(r: Run, res: Result, raw: dict, spec: dict, main: dict, side: dict):
    def launch():
        r.dock = Helper(["dock", "--edge", "left", "--display", str(main["id"]),
                         "--window", str(spec["window"]), "--bar", str(spec["bar"]),
                         "--inset", str(spec["inset"]), "--level", str(spec["level"])])
        r.helpers.append(r.dock)

    dock_step(r, raw, "appear", "settled", launch)
    # A dock rift never reserves at all makes every later step the same
    # failure; say so once and keep the run short.
    if close(raw["steps"][-1]["rift_frames"].get("main"), raw["base_frames"].get("main")):
        res.notes.append("rift never reserved the fake dock (its frame for main did not change); "
                         "the remaining steps were not run")
        return
    dock_step(r, raw, "hover-label", "none", lambda: r.dock.send("label on"))
    r.dock.send("label off")
    time.sleep(1.2)
    dock_step(r, raw, "bar-grows", "settled", lambda: r.dock.send(f"bar {spec['bar_grown']}"))

    def blip():
        r.dock.send("hide")
        time.sleep(0.3)
        r.dock.send("show")

    dock_step(r, raw, "blip", "none", blip)
    dock_step(r, raw, "hide", "settled", lambda: r.dock.send("hide"))
    dock_step(r, raw, "show", "settled", lambda: r.dock.send("show"))
    dock_step(r, raw, "slide-out", "settled", lambda: r.dock.send("slide out"))
    dock_step(r, raw, "slide-in", "settled", lambda: r.dock.send("slide in"))
    dock_step(r, raw, "slide-out-silent", "characterize", lambda: r.dock.send("slide out silent"))
    # Back to a known state whatever the silent slide did, and let it land.
    r.dock.send("slide in")
    time.sleep(3.5)
    dock_step(r, raw, "bar-back", "settled", lambda: r.dock.send(f"bar {spec['bar']}"))
    if side:
        # The same edge and thickness on another display: `offer` publishes an
        # answer whose docks only changed display without the settle, since a
        # display change has rearranged everything already. Recorded, not
        # judged, because a dock jumping display is not the case that was for.
        dock_step(r, raw, "jump-to-side-left", "characterize",
                  lambda: r.dock.send(f"edge left {side['id']} 0"))
        dock_step(r, raw, "side-right", "settled",
                  lambda: r.dock.send(f"edge right {side['id']} 0"))
        holder = dock_screen(raw["screens"])
        if holder and holder["id"] == side["id"] and dock_side(raw["screens"]) == "left":
            dock_step(r, raw, "side-left-under-apple-dock", "settled",
                      lambda: r.dock.send(f"edge left {side['id']} 0"))
    dock_step(r, raw, "main-bottom", "settled", lambda: r.dock.send(f"edge bottom {main['id']} 0"))
    dock_step(r, raw, "main-top", "settled",
              lambda: r.dock.send(f"edge top {main['id']} {main['menubar_height']}"))
    dock_step(r, raw, "config-off", "at-once",
              lambda: config_set("settings.layout.external_docks", []), dock_on=False)
    dock_step(r, raw, "config-on", "at-once",
              lambda: config_set("settings.layout.external_docks", [BUNDLE_ID]))
    raw["dock_listed"] = [w.get("window_server_id") for w in listed_windows()
                          if w.get("window_server_id") == r.dock.state["wsid"]
                          or (w.get("id") or {}).get("pid") == r.dock.pid]

    def quit_dock():
        r.dock.send("quit")
        r.dock.p.wait(5)

    dock_step(r, raw, "quit", "at-once", quit_dock, dock_on=False)


def halo_flash(r: Run, raw: dict, name: str, action, expect: bool, window_wsid=None, why="",
               within_ms=700):
    w = Watch(1800, pids=[r.pid], interval_ms=8)
    t_action = now_ms()
    action()
    samples = w.samples()
    frame = None
    if window_wsid:
        lv = {x["wsid"]: x for x in probe_windows(r.tiles.pid)}.get(window_wsid)
        frame = lv["bounds"] if lv else None
    screen_frame = None
    if frame:
        for d in displays():
            f = rect(d["frame"])
            if contains_point(f, frame[0] + frame[2] / 2, frame[1] + frame[3] / 2):
                screen_frame = f
    raw["flashes"].append({"name": name, "expect": expect, "t_action": t_action, "samples": samples,
                           "window_frame": frame, "screen_frame": screen_frame, "why": why,
                           "within_ms": within_ms})


@scenario("tile-halo", "halo", ["UI-06", "UI-07"],
          "The halo over a float toggle in each direction and over a window opening into the "
          "tree; quiet for a focus change and with on_open off")
def s_halo(r: Run, res: Result):
    cfg = config_get()["settings"]["ui"]["tile_halo"]
    raw = {"duration_ms": cfg["duration_ms"], "grow": cfg["grow"], "thickness": cfg["thickness"],
           "flashes": []}
    res.raw = raw
    if not cfg["enabled"]:
        r.set_config("settings.ui.tile_halo.enabled", True)
    win = r.a_tile("main")
    other = r.a_tile("side")
    focus(other)
    time.sleep(0.8)
    halo_flash(r, raw, "focus-change", lambda: focus(win), False,
               why="the halo confirms the float toggle and an opening window, not focus")
    time.sleep(0.8)
    halo_flash(r, raw, "float", lambda: execute("window", "toggle-float"), True,
               window_wsid=win["window_server_id"])
    time.sleep(0.8)
    halo_flash(r, raw, "tile", lambda: execute("window", "toggle-float"), True,
               window_wsid=win["window_server_id"])
    time.sleep(0.8)
    # A window that a rule tiles on arrival (UI-07). The rule goes first:
    # rules tie on one matcher each, and the earlier one wins.
    rules = config_get()["virtual_workspaces"]["app_rules"]
    mine = {k: None for k in (rules[0].keys() if rules else [])}
    mine.update({"app_id": BUNDLE_ID, "floating": False, "focus": False,
                 "only_first_window": False, "manage": None})
    opened = []
    try:
        r.set_config("virtual_workspaces.app_rules", [mine] + rules)
        time.sleep(1.0)
        halo_on_open(r, raw, res, opened)
    finally:
        for o in opened:
            try:
                r.tiles.send(f"close {o}")
            except HarnessError:
                pass
            r.tile_roles.pop(o, None)
        for key in ("virtual_workspaces.app_rules", "settings.ui.tile_halo.on_open",
                    "settings.ui.tile_halo.enabled"):
            if key in r.state.get("config", {}):
                config_set(key, r.state["config"][key])
        time.sleep(1.0)
        r.ensure_tiled()


def halo_on_open(r: Run, raw: dict, res: Result, opened: list):
    """A window a rule tiles on arrival flashes, unless on_open is off."""
    main_frame = next(rect(d["frame"]) for d in displays()
                      if d["uuid"] == next(s["uuid"] for s in r.screens["screens"] if r.roles[s["id"]] == "main"))
    spot = f"{int(main_frame[0] + 200)},{int(main_frame[1] + 150)},500,350"
    before = {t["wsid"] for t in r.tiles.state["windows"]}

    def open_one():
        r.tiles.send(f"open {spot}")

    # Discovery, the rule and the arrange all come before the flash.
    halo_flash(r, raw, "open", open_one, True, within_ms=1500)
    opened += [t["wsid"] for t in r.tiles.state["windows"] if t["wsid"] not in before]
    if opened:
        r.tile_roles[opened[0]] = "main"
        # The tile it landed on, for the bounds check.
        time.sleep(0.5)
        lv = {x["wsid"]: x for x in probe_windows(r.tiles.pid)}.get(opened[0])
        raw["flashes"][-1]["window_frame"] = lv["bounds"] if lv else None
        raw["flashes"][-1]["screen_frame"] = main_frame
    r.set_config("settings.ui.tile_halo.on_open", False)
    time.sleep(1.0)
    before = {t["wsid"] for t in r.tiles.state["windows"]}
    halo_flash(r, raw, "open-quiet", open_one, False, why="tile_halo.on_open is false")
    opened += [t["wsid"] for t in r.tiles.state["windows"] if t["wsid"] not in before]
    time.sleep(0.8)
    listed = {w.get("window_server_id"): w for w in listed_windows()}
    raw["opened_tiled"] = [bool(listed.get(o) and is_tiled(listed[o])) for o in opened]
    res.notes.append(f"windows opened under the rule tiled on arrival: {raw['opened_tiled']}")


@scenario("panel-rebuilds", "panels", ["UI-03", "IC-11"],
          "rift's panels at rest, then six runtime config sets, each followed by a flash: a new "
          "panel each time, and none left behind")
def s_panels(r: Run, res: Result):
    raw = {"before": probe_windows(r.pid), "cycles": []}
    res.raw = raw
    key = "settings.ui.tile_halo.duration_ms"
    r.remember_config(key)
    value = r.state["config"][key]
    win = r.a_tile("main")
    try:
        rebuild_cycles(r, raw, key, value, win)
    finally:
        config_set(key, value)
        r.ensure_tiled()


def rebuild_cycles(r: Run, raw: dict, key: str, value, win: dict):
    for n in range(6):
        # The same value each time: a set is a rebuild whatever it changes.
        config_set(key, value)
        time.sleep(0.6)
        focus(win)
        time.sleep(0.4)
        w = Watch(1500, pids=[r.pid], interval_ms=10)
        t = now_ms()
        execute("window", "toggle-float")
        samples = w.samples()
        first_on, off_at, on_rows, still = panel_flash(samples, t)
        panel = on_rows[0][1][0][0] if on_rows else None
        raw["cycles"].append({"panel": panel})
        execute("window", "toggle-float")
        time.sleep(0.8)
    time.sleep(1.0)
    raw["after"] = probe_windows(r.pid)


@scenario("stack-line", "stackline", ["UI stack line"],
          "With stack_line on: a stack's line in both orientations, and none for a stack of one")
def s_stackline(r: Run, res: Result):
    cfg = config_get()["settings"]["ui"]["stack_line"]
    raw = {"thickness": cfg["thickness"], "cases": [], "rift_pid": r.pid}
    res.raw = raw
    r.set_config("settings.ui.stack_line.enabled", True)
    time.sleep(0.8)
    win = r.a_tile("main")
    main_uuid = next(s["uuid"] for s in r.screens["screens"] if r.roles[s["id"]] == "main")
    space = next(d["space"] for d in displays() if d["uuid"] == main_uuid)
    lay = query("layout", "--space-id", str(space)) or {}
    r.state.setdefault("layout_modes", {})[str(space)] = lay.get("mode") or "bsp"
    r.save_state()
    try:
        stack_cases(r, raw, win, main_uuid, space)
    finally:
        focus(win)
        time.sleep(0.4)
        execute("workspace", "set-layout", r.state["layout_modes"][str(space)])
        time.sleep(1.0)
        r.ensure_tiled()
        config_set("settings.ui.stack_line.enabled",
                   r.state["config"]["settings.ui.stack_line.enabled"])
        time.sleep(0.8)
        focus(win)
        execute("layout", "balance")


def stack_cases(r: Run, raw: dict, win: dict, main_uuid: str, space):
    focus(win)
    time.sleep(0.5)
    execute("workspace", "set-layout", "stack")
    time.sleep(1.5)

    def case(name):
        mains = [t for t in r.tiles_now() if t["role"] == "main" and t["frame"]]
        tiled = [t for t in mains if t["tiled"]]
        frame = next(rect(d["frame"]) for d in displays() if d["uuid"] == main_uuid)
        area = tiling_area(frame, effective_gaps(config_get()["settings"]["layout"]["gaps"], main_uuid))
        lay = query("layout", "--space-id", str(space)) or {}
        kind = (lay.get("container_tree") or {}).get("layout_kind")
        members = len(lay.get("tiled_windows") or []) or len(tiled)
        raw["cases"].append({"name": name, "orientation": stack_orientation(kind),
                             "layout_kind": kind, "members": members,
                             "stack_frames": [t["frame"] for t in tiled],
                             "rift_windows": probe_windows(r.pid), "tiling_area": area,
                             "listed": managed_ids()})

    case("stack")
    execute("layout", "toggle-orientation")
    time.sleep(1.5)
    case("stack-turned")
    # Down to one window: float the others.
    mains = [w for w in listed_windows() if w.get("window_server_id") in
             {t["wsid"] for t in r.tiles.state["windows"] if r.tile_roles.get(t["wsid"]) == "main"}
             and is_tiled(w)]
    for w in mains[1:]:
        focus(w)
        time.sleep(0.4)
        execute("window", "toggle-float")
        time.sleep(0.5)
    time.sleep(1.2)
    case("stack-of-one")


@scenario("menu-bar-extra", "menubar", ["UI menu bar"],
          "settings.ui.menu_bar on and off: rift's status item appears in the menu bar and goes")
def s_menubar_extra(r: Run, res: Result):
    main = next(s for s in r.screens["screens"] if r.roles[s["id"]] == "main")
    raw = {"before": probe_windows(r.pid), "rift_pid": r.pid,
           "menubar_strip": [main["bounds"][0], main["bounds"][1], main["bounds"][2],
                             main["menubar_height"]],
           "strip_before": in_strip(probe_windows(), main)}
    res.raw = raw
    before = {w["wsid"] for w in raw["before"]}
    try:
        r.set_config("settings.ui.menu_bar.enabled", True)
        wait_for(lambda: [w for w in probe_windows(r.pid)
                          if w["wsid"] not in before and w["onscreen"]], 5, 0.25)
        raw["enabled"] = probe_windows(r.pid)
        raw["strip_enabled"] = in_strip(probe_windows(), main)
        raw["listed_enabled"] = managed_ids()
    finally:
        config_set("settings.ui.menu_bar.enabled", r.state["config"]["settings.ui.menu_bar.enabled"])
    time.sleep(1.5)
    raw["disabled"] = probe_windows(r.pid)
    raw["strip_disabled"] = in_strip(probe_windows(), main)


def in_strip(windows, screen) -> list:
    """Windows of any owner lying in a display's menu bar strip: status items
    may be drawn by another process than the app that owns them."""
    x, y, w, _ = screen["bounds"]
    h = screen["menubar_height"]
    return [win for win in windows
            if win["bounds"][1] >= y - TOL and win["bounds"][1] + win["bounds"][3] <= y + h + TOL
            and win["bounds"][0] >= x - TOL and win["bounds"][0] + win["bounds"][2] <= x + w + TOL
            and win["bounds"][2] < w - 100]


@scenario("own-windows", "admission", ["UI", "WL admission"],
          "None of rift's own windows is ever a window rift manages")
def s_own_windows(r: Run, res: Result):
    # A float toggle there and back leaves the halo's panel behind, ordered
    # out, so rift owns a window to (not) admit when the question is asked.
    win = r.a_tile("main")
    focus(win)
    time.sleep(0.4)
    execute("window", "toggle-float")
    time.sleep(0.8)
    execute("window", "toggle-float")
    time.sleep(1.2)
    try:
        res.raw = {"rift_pid": r.pid, "rift_wsids": [w["wsid"] for w in probe_windows(r.pid)],
                   "listed": managed_ids()}
    finally:
        r.ensure_tiled()


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as fh:
        return json.load(fh)


# -------------------------------------------------------------- restoration

def frames_inconsistent() -> list:
    """Displays whose usable frame in rift is not what the Dock and menu bar
    as they are now leave. Empty when rift agrees with the guest."""
    info = probe_screens()
    frames = {d["uuid"]: rect(d["frame"]) for d in displays()}
    bad = []
    for s in info["screens"]:
        want = expected_frame(s, info)
        got = frames.get(s["uuid"])
        if not close(got, want):
            bad.append(f"{s['uuid'][:8]}: rift {got}, expected {want}")
    return bad


def resync_rift(r: Run) -> list:
    """Make rift read its screens again when its frames are stale, and say
    whether that worked. A Dock restart is the refresh known to work: it
    changes AppKit's screen parameters, which rift does observe. A menu bar
    auto-hide change alone has been seen to leave rift on the old geometry."""
    bad = frames_inconsistent()
    if not bad:
        return []
    print(f"  rift's frames are stale ({'; '.join(bad)}); restarting Dock so it reads them again",
          flush=True)
    r.restart_dock()
    _, _, ok = wait_for(lambda: not frames_inconsistent(), 15, 0.5)
    return [] if ok else frames_inconsistent()


def guest_signature() -> dict:
    """The display set, Apple's Dock, the menu bar and rift's usable frames,
    as one comparable record. Every run records it before it changes anything
    and checks it again after restoring, so a run that leaves the guest
    different from how it found it says so."""
    info = probe_screens()
    roles = roles_of(info["screens"])
    frames = {d["uuid"]: rect(d["frame"]) for d in displays()}
    holder = dock_screen(info)
    dock = info.get("dock") or {}
    return {
        "displays": {roles[s["id"]]: {"uuid": s["uuid"], "bounds": s["bounds"],
                                      "appkit_visible": s["visible"],
                                      "rift_frame": frames.get(s["uuid"])}
                     for s in info["screens"]},
        "dock": {"side": dock_side(info), "on": roles.get(holder["id"]) if holder else None,
                 "rect": dock.get("rect"), "autohide": bool(dock.get("autohide"))},
        "dock_prefs": {k: defaults_read("com.apple.dock", k)
                       for k in ("orientation", "autohide", "tilesize")},
        "menubar_autohide": bool(info.get("menubar_autohide")),
        "menubar_pref": defaults_read("NSGlobalDomain", "_HIHideMenuBar"),
    }


def describe_signature(sig: dict) -> str:
    parts = []
    for role, d in sig["displays"].items():
        b, f = d["bounds"], d["rift_frame"]
        parts.append(f"{role} {b[2]:.0f}x{b[3]:.0f}@{b[0]:.0f},{b[1]:.0f} "
                     f"(rift frame {f[0]:.0f},{f[1]:.0f} {f[2]:.0f}x{f[3]:.0f})" if f else
                     f"{role} {b[2]:.0f}x{b[3]:.0f}@{b[0]:.0f},{b[1]:.0f} (rift lists no frame)")
    dock = sig["dock"]
    thickness = None
    if dock.get("rect"):
        thickness = dock["rect"][2] if dock["side"] in ("left", "right") else dock["rect"][3]
    parts.append(f"Dock {dock['side']} on {dock['on']}, {thickness:.0f}pt, "
                 f"{'auto-hidden' if dock['autohide'] else 'shown'}" if thickness is not None
                 else f"Dock {dock['side']} on {dock['on']}")
    parts.append(f"menu bar {'auto-hidden' if sig['menubar_autohide'] else 'shown'}")
    return "; ".join(parts)


def signature_differences(was: dict, now: dict) -> list:
    out = []
    if set(was["displays"]) != set(now["displays"]):
        return [f"displays were {sorted(was['displays'])}, are {sorted(now['displays'])}"]
    for role, d in was["displays"].items():
        n = now["displays"][role]
        for key in ("bounds", "appkit_visible", "rift_frame"):
            if not close(d[key], n[key]):
                out.append(f"{role} {key} was {d[key]}, is {n[key]}")
    for key in ("side", "on", "autohide"):
        if was["dock"][key] != now["dock"][key]:
            out.append(f"Dock {key} was {was['dock'][key]!r}, is {now['dock'][key]!r}")
    # Its thickness, not its rect: the Dock's length changes with every app
    # icon that comes or goes, this harness's own test app included.
    def thickness(dock):
        r = dock.get("rect")
        if not r:
            return None
        return r[2] if dock.get("side") in ("left", "right") else r[3]

    t0, t1 = thickness(was["dock"]), thickness(now["dock"])
    if (t0 is None) != (t1 is None) or (t0 is not None and abs(t0 - t1) > TOL):
        out.append(f"Dock thickness was {t0}, is {t1}")
    for key in ("dock_prefs", "menubar_autohide", "menubar_pref"):
        if was[key] != now[key]:
            out.append(f"{key} was {was[key]}, is {now[key]}")
    return out


def restore_dock(r: Run):
    want = r.state.get("dock")
    if not want:
        return
    if r.dock_prefs() != want:
        for key, pref in want.items():
            defaults_write("com.apple.dock", key, pref)
        r.restart_dock()


def restore(r: Run, state: dict = None) -> list:
    """Put back everything the run changed. Returns what it could not."""
    problems = []
    state = state if state is not None else r.state
    r.state = state
    for h in r.helpers:
        try:
            h.close()
        except Exception as exc:
            problems.append(f"closing fakedock {h.args[0]}: {exc}")
    # Any fakedock this harness started and lost track of: the name is ours.
    run(["pkill", "-f", f"{BIN}/fakedock"])
    if state.get("menubar") is not None:
        try:
            got = set_menubar(r, None)
            if not got.startswith("applied"):
                problems.append("menu bar auto-hide could not be put back")
        except Exception as exc:
            problems.append(f"menu bar: {exc}")
    try:
        restore_dock(r)
    except Exception as exc:
        problems.append(f"Dock: {exc}")
    if state.get("dock") and r.dock_prefs() != state["dock"]:
        problems.append(f"Dock preferences are {r.dock_prefs()}, were {state['dock']}")
    rc, out, _ = run([RIFT, "sa", "status"])
    if rc != 0:
        try:
            r.sa_load()
        except Exception as exc:
            problems.append(f"scripting addition: {exc}")
    # rift's frames have to agree with the Dock and menu bar as they now are.
    # Before the config, because the repair is a Dock restart.
    try:
        stale = resync_rift(r)
        if stale:
            problems.append("rift's usable frames disagree with the Dock and menu bar even "
                            "after a Dock restart: " + "; ".join(stale))
    except Exception as exc:
        problems.append(f"rift's frames: {exc}")
    # Config last: a Dock restart's `sa load` reloads rift's config from the
    # file, which would quietly undo anything set before it.
    for key, value in (state.get("config") or {}).items():
        try:
            config_set(key, value)
        except Exception as exc:
            problems.append(f"config {key}: {exc}")
    try:
        cfg = config_get()
        for key, value in (state.get("config") or {}).items():
            if dig(cfg, key) != value:
                problems.append(f"config {key} is {dig(cfg, key)!r}, was {value!r}")
    except Exception as exc:
        problems.append(f"config: {exc}")
    for space, mode in (state.get("layout_modes") or {}).items():
        lay = query("layout", "--space-id", str(space)) or {}
        if lay.get("mode") and lay.get("mode") != mode:
            problems.append(f"desktop {space} is in {lay.get('mode')}, was {mode}")
    if run(["pgrep", "-f", f"{BIN}/fakedock"])[0] == 0:
        problems.append("a fakedock is still running")
    if state.get("signature"):
        try:
            now = guest_signature()
            print(f"  end:   {describe_signature(now)}", flush=True)
            problems.extend(f"the guest is not as found: {d}"
                            for d in signature_differences(state["signature"], now))
        except Exception as exc:
            problems.append(f"reading the guest back: {exc}")
    if not problems and os.path.exists(STATE):
        os.remove(STATE)
    return problems


# ------------------------------------------------------------ baseline files

def baseline_dir(version: str) -> str:
    return os.path.join(BASELINES, version.replace("rift ", "").strip())


def newest_baseline():
    if not os.path.isdir(BASELINES):
        return None
    dirs = [os.path.join(BASELINES, d) for d in os.listdir(BASELINES)
            if os.path.exists(os.path.join(BASELINES, d, "results.json"))]
    return max(dirs, key=lambda d: os.path.getmtime(os.path.join(d, "results.json"))) if dirs else None


def load_recording(path: str) -> dict:
    with open(os.path.join(path, "results.json")) as fh:
        rec = json.load(fh)
    raw_path = os.path.join(path, "raw.json")
    if os.path.exists(raw_path):
        with open(raw_path) as fh:
            raw = json.load(fh)
        for name, r in raw.items():
            if name in rec["scenarios"]:
                rec["scenarios"][name]["raw"] = r
    return rec


def write_recording(path: str, rec: dict) -> None:
    os.makedirs(path, exist_ok=True)
    raw = {name: s.pop("raw", None) for name, s in rec["scenarios"].items()}
    with open(os.path.join(path, "results.json"), "w") as fh:
        json.dump(rec, fh, indent=1, sort_keys=True)
    with open(os.path.join(path, "raw.json"), "w") as fh:
        json.dump(raw, fh, separators=(",", ":"), sort_keys=True)
    with open(os.path.join(path, "summary.txt"), "w") as fh:
        fh.write(render_summary(rec))
    for name, r in raw.items():
        rec["scenarios"][name]["raw"] = r


def render_summary(rec: dict) -> str:
    lines = [f"{rec['version']}", f"displays: {rec['displays']}", ""]
    for name, s in rec["scenarios"].items():
        bad = [c for c in s["checks"] if not c["ok"]]
        state = "ERROR" if s.get("error") else ("FAIL" if bad else "ok")
        lines.append(f"{state:5} {name} ({len(s['checks'])} checks)")
        for c in bad:
            lines.append(f"      {c['kind']}: {c['id']}: {c['msg']}")
        for n in s.get("notes") or []:
            lines.append(f"      note: {n}")
        if s.get("error"):
            lines.append("      " + s["error"].strip().splitlines()[-1])
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- comparison

def flatten(tree, prefix=""):
    out = {}
    if isinstance(tree, dict):
        for k, v in tree.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    else:
        out[prefix] = tree
    return out


def compare(base: dict, now: dict) -> list:
    """Findings, each (severity, scenario, what). Severity: REGRESSION,
    FIXED, KNOWN, CHANGED, NEW, MISSING, ENV."""
    findings = []
    if base.get("displays") != now.get("displays"):
        return [("ENV", "-", f"display sizes differ: baseline {base.get('displays')}, now "
                             f"{now.get('displays')}; recordings from different display sets are "
                             "not compared")]
    for name in sorted(set(base["scenarios"]) | set(now["scenarios"])):
        b, n = base["scenarios"].get(name), now["scenarios"].get(name)
        if n is None:
            findings.append(("MISSING", name, "not run this time"))
            continue
        if b is None:
            findings.append(("NEW", name, "not in the baseline"))
            continue
        if n.get("error"):
            findings.append(("REGRESSION" if not b.get("error") else "KNOWN", name,
                             "the scenario raised: " + n["error"].strip().splitlines()[-1]))
            continue
        pre = [c for c in n["checks"] if c["kind"] == "precondition" and not c["ok"]]
        if pre:
            findings.append(("ENV", name, "; ".join(f"{c['id']}: {c['msg']}" for c in pre)))
            continue
        bc = {c["id"]: c for c in b["checks"]}
        nc = {c["id"]: c for c in n["checks"]}
        for cid in sorted(set(bc) | set(nc)):
            was, isnow = bc.get(cid), nc.get(cid)
            if isnow is None:
                findings.append(("MISSING", name, f"check {cid} no longer made"))
            elif was is None:
                findings.append(("NEW" if isnow["ok"] else "REGRESSION", name,
                                 f"{cid}: {isnow['msg']}"))
            elif was["ok"] and not isnow["ok"]:
                findings.append(("REGRESSION", name, f"{cid}: {isnow['msg']}"))
            elif not was["ok"] and isnow["ok"]:
                findings.append(("FIXED", name, f"{cid}: {isnow['msg']} (failed in the baseline)"))
            elif not was["ok"] and not isnow["ok"]:
                findings.append(("KNOWN", name, f"{cid}: {isnow['msg']}"))
        bo, no = flatten(b["observed"]), flatten(n["observed"])
        for key in sorted(set(bo) | set(no)):
            if "info_" in key:
                continue
            x, y = bo.get(key), no.get(key)
            same = x == y or (isinstance(x, (int, float)) and isinstance(y, (int, float))
                              and not isinstance(x, bool) and abs(x - y) <= TOL)
            if not same:
                findings.append(("CHANGED", name, f"{key}: {x!r} -> {y!r}"))
    return findings


def exit_status(findings) -> int:
    kinds = {f[0] for f in findings}
    if "REGRESSION" in kinds:
        return REGRESSION
    if "ENV" in kinds:
        return ENVIRONMENT
    if kinds & {"CHANGED", "NEW", "MISSING", "FIXED"}:
        return REVIEW
    return OK


# ------------------------------------------------------------------ selftest

# Faults in the data: what a broken rift would have produced. Each names the
# scenarios it applies to and how it bends their raw record.
def _shift_tiles(raw, dx):
    for t in raw.get("tiles", []):
        if t.get("frame"):
            t["frame"][0] += dx
    return raw


def _rift_frame_left(raw, dx):
    for d in raw.get("rift_displays", []):
        d["frame"]["origin"]["x"] += dx
        d["frame"]["size"]["width"] -= dx
    return raw


def _step_never_moves(raw, step):
    for s in raw.get("steps", []):
        if s["name"] == step and len(s["samples"]) > 1:
            s["samples"] = [dict(x, w=s["samples"][0]["w"]) for x in s["samples"]]
    return raw


def _step_moves_at_once(raw, step):
    for s in raw.get("steps", []):
        if s["name"] == step:
            for x in s["samples"][1:]:
                if x["t"] - s["t_action"] < SETTLE_MS:
                    x["w"] = s["samples"][-1]["w"]
            # Make the move land inside the settle.
            if len(s["samples"]) > 1:
                s["samples"][1]["t"] = s["t_action"] + 100
                s["samples"][1]["w"] = s["samples"][-1]["w"]
    return raw


def _halo_stays(raw, _):
    for f in raw.get("flashes", []):
        if f["expect"] and f["samples"]:
            on = next((x for x in f["samples"] if any(r[2] and r[3] == NS_STATUS_WINDOW_LEVEL for r in x["w"])), None)
            if on:
                f["samples"][-1] = dict(f["samples"][-1], w=on["w"])
    return raw


def _panels_leak(raw, _):
    extra = [{"wsid": 900000 + n, "pid": 0, "owner": "rift", "name": "", "layer": 25, "alpha": 1,
              "onscreen": False, "bounds": [0, 0, 10, 10]} for n in range(5)]
    raw["after"] = raw.get("after", []) + extra
    return raw


def _admit_rift(raw, _):
    wsid = raw["rift_wsids"][0] if raw.get("rift_wsids") else 999999
    raw["listed"].append({"pid": raw["rift_pid"], "wsid": wsid, "space": 0})
    return raw


def _stack_line_for_one(raw, _):
    for c in raw.get("cases", []):
        if c["members"] < 2:
            c["rift_windows"] = c["rift_windows"] + [{"wsid": 1, "pid": 0, "owner": "rift", "name": "",
                                                       "layer": 0, "alpha": 1, "onscreen": True,
                                                       "bounds": [0, 0, 400, 20]}]
    return raw


DATA_FAULTS = [
    ("tiles 9pt right", ("geometry",), lambda raw: _shift_tiles(raw, 9)),
    ("rift's frame 12pt narrower on the left", ("geometry",), lambda raw: _rift_frame_left(raw, 12)),
    ("dock appears but tiles never move", ("docksteps",), lambda raw: _step_never_moves(raw, "appear")),
    ("hide applied without the settle", ("docksteps",), lambda raw: _step_moves_at_once(raw, "hide")),
    ("halo never goes", ("halo",), lambda raw: _halo_stays(raw, None)),
    ("panels leak on rebuild", ("panels",), lambda raw: _panels_leak(raw, None)),
    ("rift admits its own window", ("admission",), lambda raw: _admit_rift(raw, None)),
    ("stack line shown for a stack of one", ("stackline",), lambda raw: _stack_line_for_one(raw, None)),
]

# Faults in the expectation: what a wrong harness would believe.
EXPECTATION_FAULTS = [("gap+7", ("geometry", "docksteps")), ("dock-mirror", ("geometry",)),
                      ("reservation+10", ("docksteps",)), ("settle-at-once", ("docksteps",)),
                      ("halo-duration/10", ("halo",)), ("leak", ("panels",)),
                      ("stack-flip", ("stackline",)), ("admit-rift", ("admission",))]


def selftest(path=None) -> int:
    """Replay a recording through every judge, then with each fault, and fail
    if any fault goes unnoticed or the clean replay disagrees with the record."""
    path = path or newest_baseline()
    if not path:
        print("selftest: no recording to replay; record a baseline first")
        return ENVIRONMENT
    rec = load_recording(path)
    print(f"selftest against {os.path.relpath(path, HERE)}")
    failures = 0
    by_judge = {}
    for name, s in rec["scenarios"].items():
        judge = s.get("judge")
        if s.get("raw") is None or judge not in JUDGES:
            continue
        by_judge.setdefault(judge, []).append(name)
        observed, checks = JUDGES[judge](copy.deepcopy(s["raw"]))
        if {c["id"]: c["ok"] for c in checks} != {c["id"]: c["ok"] for c in s["checks"]}:
            print(f"  FAIL  {name}: replaying the record does not give the recorded verdicts")
            failures += 1
        else:
            print(f"  ok    {name}: replays to the recorded {len(checks)} verdicts")

    def verdicts(name, judge_fn, bend=None, inject=()):
        raw = copy.deepcopy(rec["scenarios"][name]["raw"])
        if bend:
            raw = bend(raw)
        return {c["id"]: c["ok"] for c in judge_fn(raw, inject)[1]}

    def caught(scenarios, judge_fn, bend=None, inject=()):
        """(scenario, check) the fault newly fails against a clean replay with
        today's judges; or (None, "already") when every check it trips fails
        on the clean replay too, which this recording cannot show; or (None,
        None), a blind spot."""
        already = False
        for name in scenarios:
            clean = verdicts(name, judge_fn)
            bent = verdicts(name, judge_fn, bend, inject)
            failing = [cid for cid, ok in bent.items() if not ok]
            newly = [cid for cid in failing if clean.get(cid, True)]
            if newly:
                return name, newly[0]
            already = already or bool(failing)
        return None, ("already" if already else None)

    for label, judges, bend in DATA_FAULTS:
        for judge in judges:
            if judge not in by_judge:
                print(f"  skip  data fault '{label}': no {judge} scenario recorded")
                continue
            name, c = caught(by_judge[judge], JUDGES[judge], bend=bend)
            if name:
                print(f"  ok    data fault '{label}' fails {name}: {c}")
            elif c == "already":
                print(f"  skip  data fault '{label}': the checks it trips already fail in this "
                      "recording")
            else:
                print(f"  FAIL  data fault '{label}' passed every {judge} scenario")
                failures += 1
    for fault, judges in EXPECTATION_FAULTS:
        for judge in judges:
            if judge not in by_judge:
                continue
            name, c = caught(by_judge[judge], JUDGES[judge], inject={fault})
            if name:
                print(f"  ok    wrong expectation '{fault}' fails {name}: {c}")
            elif c == "already":
                print(f"  skip  wrong expectation '{fault}': the checks it trips already fail "
                      "in this recording")
            else:
                print(f"  FAIL  wrong expectation '{fault}' passed every {judge} scenario")
                failures += 1
    # And the comparison: a baseline compared with itself is clean, and with
    # one bent record it reports a regression.
    clean = compare(rec, rec)
    if [f for f in clean if f[0] != "KNOWN"]:
        print(f"  FAIL  a recording compared with itself reports {clean[:3]}")
        failures += 1
    else:
        print("  ok    a recording compared with itself is clean")
    bent = copy.deepcopy(rec)
    for name in by_judge.get("geometry", [])[:1]:
        s = bent["scenarios"][name]
        s["observed"], s["checks"] = judge_geometry(_shift_tiles(copy.deepcopy(s["raw"]), 9))
    findings = compare(rec, bent)
    if any(f[0] == "REGRESSION" for f in findings):
        print("  ok    a bent recording compares as a regression")
    else:
        print(f"  FAIL  a bent recording compared as {findings[:3]}")
        failures += 1
    print(f"selftest: {'FAILED, ' + str(failures) + ' problem(s) above' if failures else 'every fault was caught or could not be shown on this recording'}")
    return REGRESSION if failures else OK


# ---------------------------------------------------------------------- main

def preflight(r: Run) -> None:
    ensure_helpers()
    r.pid = rift_pid()
    if r.pid is None:
        raise HarnessError("rift is not running (or more than one is)")
    if os.path.exists(STATE):
        with open(STATE) as fh:
            left = json.load(fh)
        print(f"  a previous run left state behind ({STATE}); putting it back first", flush=True)
        problems = restore(r, left)
        if problems:
            raise HarnessError("could not undo the previous run: " + "; ".join(problems))
    r.state = {"started": time.strftime("%Y-%m-%dT%H:%M:%S"), "pid": os.getpid(),
               "rift_pid": r.pid}
    r.state["dock"] = r.dock_prefs()
    r.state["signature"] = guest_signature()
    r.save_state()
    print(f"  start: {describe_signature(r.state['signature'])}", flush=True)
    rc, out, _ = run([RIFT, "sa", "status"])
    print(f"  scripting addition: {out.splitlines()[0] if out else '?'}", flush=True)
    if rc != 0:
        raise HarnessError("the scripting addition is not healthy before the run; fix the guest first")
    r.screens = probe_screens()
    r.roles = roles_of(r.screens["screens"])
    # The scenarios and their baselines are for the guest's two displays. One
    # display is another harness mid-churn, and a recording of it would be
    # compared with nothing.
    if len(r.screens["screens"]) != 2 and not os.environ.get("SGD_ANY_DISPLAYS"):
        raise HarnessError(f"the guest has {len(r.screens['screens'])} display(s), not the two "
                           "this harness is recorded on; run again once the display set is back "
                           "(SGD_ANY_DISPLAYS=1 runs anyway)")


def place_tiles(r: Run) -> None:
    """Three test windows on the main display and two on the side one, tiled.
    fakedock's own windows, which resize to anything, so a slot below an app's
    minimum never passes for rift overlapping windows."""
    frames, roles = [], []
    for s in r.screens["screens"]:
        role = r.roles[s["id"]]
        n = 3 if role == "main" else 2 if role == "side" else 0
        x, y, w, h = s["bounds"]
        for i in range(n):
            frames.append(f"{int(x + 150 + i * 320)},{int(y + 120 + i * 60)},420,300")
            roles.append(role)
    r.tiles = Helper(["tiles", *frames])
    r.helpers.append(r.tiles)
    for t, role in zip(r.tiles.state["windows"], roles):
        r.tile_roles[t["wsid"]] = role
    wsids = {t["wsid"] for t in r.tiles.state["windows"]}
    _, took, ok = wait_for(lambda: wsids <= {w.get("window_server_id") for w in listed_windows()}, 15, 0.5)
    if not ok:
        raise HarnessError("rift never listed the test windows")
    apps = query("applications") or []
    r.bundle_seen = next((a.get("bundle_id") for a in apps if a.get("pid") == r.tiles.pid), None)
    rc, ls, _ = run(["lsappinfo", "info", "-only", "bundleid", str(r.tiles.pid)])
    print(f"  fakedock's bundle id: rift sees {r.bundle_seen!r}; LaunchServices {ls or '?'}",
          flush=True)
    r.ensure_tiled()
    for role in ("main", "side"):
        try:
            focus(r.a_tile(role))
            time.sleep(0.4)
            execute("layout", "balance")
        except HarnessError:
            pass
    time.sleep(1.0)
    foreign = [w for w in listed_windows() if is_tiled(w)
               and (w.get("id") or {}).get("pid") != r.tiles.pid
               and w["_space"] in {d.get("space") for d in displays()}]
    if foreign:
        print(f"  note: {len(foreign)} tiled window(s) of other apps share the shown desktops: "
              f"{[(w.get('app_name'), w.get('window_server_id')) for w in foreign]}", flush=True)


def refuse_outside_the_guest():
    """A live run restarts rift, loads the scripting addition with sudo and
    rewrites the Dock's settings. Started on the host by mistake -- a driver
    called this file directly instead of through scripts/vm-exec -- it got as
    far as `sudo -n ... sa load`; only a missing password stopped it. So it
    checks for the hypervisor and the guest's user first, as standby-lock
    does, and refuses anywhere else."""
    import getpass
    vmm = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.hv_vmm_present"],
                         capture_output=True, text=True).stdout.strip()
    user = getpass.getuser()
    want = os.environ.get("RIFT_VM_USER", "vm")
    if vmm != "1" or user != want:
        sys.exit(f"screen-geometry-docks: refusing a live run here (hv_vmm_present={vmm!r}, "
                 f"user={user!r}); it belongs in the VM: scripts/vm-exec --push "
                 f"harness/screen-geometry-docks harness/screen-geometry-docks/run.py --check")


def live(args) -> int:
    refuse_outside_the_guest()
    version = rift_version()
    print(version, flush=True)
    print(f"  rift-cli: {run([CLI, '--version'])[1]}", flush=True)
    r = Run(args.inject)
    selected = [s for s in SCENARIOS if not args.only or s["name"] in args.only]
    rec = {"version": version, "displays": None, "scenarios": {}, "inject": sorted(r.inject)}
    problems = []

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    started = time.time()
    try:
        preflight(r)
        rec["displays"] = {r.roles[s["id"]]: s["bounds"][2:] for s in r.screens["screens"]}
        rec["start"] = r.state["signature"]
        print(f"  displays: {rec['displays']}", flush=True)
        place_tiles(r)
        for spec in selected:
            if rift_pid() != r.pid:
                raise HarnessError(f"rift died or was restarted during the run (pid {r.pid} -> "
                                   f"{rift_pid()}); nothing after that is a measurement")
            res = Result(spec["name"])
            t0 = time.time()
            try:
                spec["fn"](r, res)
            except HarnessError as exc:
                res.error = f"HarnessError: {exc}"
            except Exception:
                res.error = traceback.format_exc()
            if res.raw:
                try:
                    res.observed, res.checks = JUDGES[spec["judge"]](res.raw, r.inject)
                except Exception:
                    res.error = (res.error or "") + "judging failed:\n" + traceback.format_exc()
            entry = res.as_dict()
            entry["judge"] = spec["judge"]
            entry["catalogue"] = spec["catalogue"]
            entry["raw"] = res.raw
            rec["scenarios"][spec["name"]] = entry
            bad = [c for c in res.checks if not c["ok"]]
            status = "ERROR" if res.error else ("FAIL" if bad else "ok")
            print(f"{status:5} {spec['name']} ({len(res.checks)} checks, {time.time() - t0:.0f}s)",
                  flush=True)
            for c in bad:
                print(f"      {c['kind']}: {c['id']}: {c['msg']}", flush=True)
            for n in res.notes:
                print(f"      note: {n}", flush=True)
            if res.error:
                print("      " + res.error.strip().replace("\n", "\n      "), flush=True)
    except HarnessError as exc:
        print(f"ENVIRONMENT: {exc}", flush=True)
        problems.append(str(exc))
    finally:
        try:
            left = restore(r)
        except Exception:
            left = ["restore raised:\n" + traceback.format_exc()]
        if left:
            print("RESTORE FAILED -- the guest is not as this run found it:", flush=True)
            for p in left:
                print(f"  {p}", flush=True)
        else:
            print("  restored: Dock, menu bar, config and the scripting addition are as found",
                  flush=True)
    print(f"  {time.time() - started:.0f}s", flush=True)
    now_pid = rift_pid()
    if r.pid is not None and now_pid != r.pid:
        print(f"VOID: rift is {'NOT running' if now_pid is None else 'a different process'} after "
              f"this run (pid {r.pid} -> {now_pid}); it crashed or was restarted, so nothing this "
              "run measured is kept. Read /tmp/rift.err in the guest.", flush=True)
        return RESTORE_FAILED if left else ENVIRONMENT
    if left:
        return RESTORE_FAILED
    if problems:
        print("not recorded or compared: the run did not get through its scenarios", flush=True)
        return ENVIRONMENT

    if args.baseline:
        path = baseline_dir(version)
        write_recording(path, rec)
        print(f"recorded {os.path.relpath(path, HERE)}", flush=True)
        failing = [(n, c["id"]) for n, s in rec["scenarios"].items() for c in s["checks"] if not c["ok"]]
        errors = [n for n, s in rec["scenarios"].items() if s.get("error")]
        if failing or errors:
            print(f"recorded, but this build fails {len(failing)} check(s) and {len(errors)} "
                  f"scenario(s) raised; they are in the baseline as known failures", flush=True)
            return REGRESSION
        return OK
    if args.check:
        path = os.path.join(BASELINES, args.against) if args.against else newest_baseline()
        if not path or not os.path.exists(os.path.join(path, "results.json")):
            print("no baseline to compare with", flush=True)
            return ENVIRONMENT
        base = load_recording(path)
        if args.only:
            base["scenarios"] = {k: v for k, v in base["scenarios"].items() if k in args.only}
        findings = compare(base, rec)
        print(f"compared with {os.path.relpath(path, HERE)} ({base['version']})", flush=True)
        order = ["REGRESSION", "ENV", "FIXED", "CHANGED", "NEW", "MISSING", "KNOWN"]
        for sev in order:
            for f in findings:
                if f[0] == sev:
                    print(f"  {f[0]:10} {f[1]}: {f[2]}", flush=True)
        if not findings:
            print("  no differences", flush=True)
        status = exit_status(findings)
        if r.inject:
            # A run with an injected fault exists to fail; say whether it did.
            caught = any(f[0] == "REGRESSION" for f in findings)
            print(f"injected {sorted(r.inject)}: {'caught' if caught else 'NOT CAUGHT'}", flush=True)
            return OK if caught else REGRESSION
        return status
    # Neither: just the verdicts.
    return REGRESSION if any(not c["ok"] for s in rec["scenarios"].values() for c in s["checks"]) else OK


# The second pass of `--baseline --then-check`: everything but the scenarios
# that restart Dock or change the menu bar, which are global, slow, and judged
# already by the first pass.
SAME_SITTING = ["geometry-as-found", "gaps-global", "gaps-per-display", "external-dock",
                "tile-halo", "panel-rebuilds", "stack-line", "menu-bar-extra", "own-windows"]


def same_sitting(args) -> int:
    """Record, then compare a second pass with the recording, then watch one
    live run with a wrong expectation fail, all under the one lock: the queue
    for the guest is long, and a check only means something against a
    baseline taken in the same sitting."""
    first = live(args)
    if first not in (OK, REGRESSION):
        return first
    print("\n== same sitting: the non-global scenarios again, against that baseline", flush=True)
    again = Args(["--check", "--only", ",".join(SAME_SITTING)])
    second = live(again)
    print("\n== same sitting: a wrong expectation (gap+7), which has to fail", flush=True)
    faulted = Args(["--check", "--only", "gaps-global", "--inject", "gap+7"])
    third = live(faulted)
    print(f"\nsame sitting: baseline exit {first}, repeat exit {second}, injected fault "
          f"{'caught' if third == OK else 'NOT caught (exit ' + str(third) + ')'}", flush=True)
    if third != OK:
        return REGRESSION
    return second if second not in (OK,) else first


class Args:
    def __init__(self, argv):
        self.then_check = "--then-check" in argv
        self.rejudge = "--rejudge" in argv
        self.baseline = "--baseline" in argv
        self.check = "--check" in argv
        self.selftest = "--selftest" in argv
        self.restore = "--restore" in argv
        self.list = "--list" in argv
        self.pull = "--pull" in argv
        self.only = self._value(argv, "--only", "").split(",") if "--only" in argv else []
        self.only = [o for o in self.only if o]
        self.inject = [v for v in self._value(argv, "--inject", "").split(",") if v]
        self.against = self._value(argv, "--against", None)
        self.recording = self._value(argv, "--recording", None)

    @staticmethod
    def _value(argv, flag, default):
        if flag in argv:
            i = argv.index(flag)
            if i + 1 < len(argv):
                return argv[i + 1]
        return default


def rejudge(path) -> int:
    """Derive a recording's verdicts and observations again from its raw
    readings with today's judges, and say what that changed. The readings are
    untouched; only what the harness concludes from them is redone, which is
    what a judge fixed after a recording calls for."""
    if not path:
        print("no recording to rejudge")
        return ENVIRONMENT
    rec = load_recording(path)
    changed = []
    for name, s in rec["scenarios"].items():
        if s.get("raw") is None or s.get("judge") not in JUDGES:
            continue
        observed, checks = JUDGES[s["judge"]](copy.deepcopy(s["raw"]))
        before = {c["id"]: c["ok"] for c in s["checks"]}
        after = {c["id"]: c["ok"] for c in checks}
        if before != after or observed != s["observed"]:
            changed.append(f"{name}: verdicts {sorted(set(before.items()) ^ set(after.items()))[:6]}"
                           f"{' and observations' if observed != s['observed'] else ''}")
        s["observed"], s["checks"] = observed, checks
    rec["rejudged"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    write_recording(path, rec)
    for line in changed or ["nothing changed"]:
        print(f"  {line}")
    return OK


def pull() -> int:
    """Copy the guest's baselines back into this checkout, from the host."""
    key = os.path.expanduser("~/.ssh/id_rift_vm")
    hosts = os.path.expanduser("~/.ssh/known_hosts_rift_vm")
    target = f"{os.environ.get('RIFT_VM_USER', 'vm')}@{os.environ.get('RIFT_VM_IP', '192.168.64.6')}"
    ssh = f"ssh -i {key} -o IdentitiesOnly=yes -o UserKnownHostsFile={hosts} -o BatchMode=yes"
    rc = subprocess.call(["rsync", "-az", "-e", ssh,
                          f"{target}:rift-harness/harness/screen-geometry-docks/baseline/",
                          BASELINES + "/"])
    return OK if rc == 0 else ENVIRONMENT


def main(argv) -> int:
    args = Args(argv)
    if args.list:
        for s in SCENARIOS:
            print(f"{s['name']:28} {', '.join(s['catalogue']):28} {s['doc']}")
        return OK
    if args.selftest:
        return selftest(os.path.join(BASELINES, args.recording) if args.recording else None)
    if args.rejudge:
        return rejudge(os.path.join(BASELINES, args.recording) if args.recording else newest_baseline())
    if args.pull:
        return pull()
    if args.restore:
        refuse_outside_the_guest()
        r = Run()
        state = {}
        if os.path.exists(STATE):
            with open(STATE) as fh:
                state = json.load(fh)
        else:
            print("no state left by a run; checking rift's frames against the guest only")
        problems = restore(r, state)
        for p in problems:
            print(f"  {p}")
        return RESTORE_FAILED if problems else OK
    if args.only:
        unknown = [o for o in args.only if o not in {s["name"] for s in SCENARIOS}]
        if unknown:
            print(f"unknown scenario(s): {unknown}; --list shows them")
            return ENVIRONMENT
    if args.baseline and args.then_check:
        return same_sitting(args)
    return live(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
