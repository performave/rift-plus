"""Guest-side plumbing for multi-display-static: reading rift and the window
server, opening and tiling the harness's own windows, and putting the display
arrangement back exactly as it was found.

Runs inside the guest's Aqua session (a LaunchAgent started by
scripts/vm-exec), under Python 3.9 with the standard library only.

Two readings of the same question are kept apart on purpose. rift's `query`
replies say what rift intends: which tree a window is a leaf of, the frame the
layout gave it. `dtool frames` and the window server (cg.py) say where the
window actually is. A move that rift records and the window server never
carries out, or the reverse, is exactly what a reactor rewrite breaks, so every
location below is read from both and a disagreement is reported rather than
resolved.
"""
import json
import os
import plistlib
import re
import subprocess
import time

import cg

HOME = os.path.expanduser("~")
BIN = os.path.join(HOME, "rift-harness", "bin")
CLI = os.path.join(BIN, "rift-cli")
RIFT = os.path.join(BIN, "rift")
DTOOL = os.path.join(BIN, "dtool")
MTOOL = os.path.join(BIN, "mtool")
UID = os.getuid()
WORK = "/tmp/multi-display-static"
WS_PREFS = "/Library/Preferences/com.apple.windowserver.displays.plist"

# The harness's windows: three to tile and one that is born floating and never
# tiled. TextEdit documents, because TextEdit resizes freely down to about 300
# px and applies a frame within a millisecond; Safari's 574 px floor and
# Calculator's fixed size both fake overlap (memory app-min-size-fakes-tiling-
# bugs). Each document's file name is its window title, which is how a window
# is found again after a move renumbers nothing but moves everything.
TILED = ("a", "b", "c", "e")
FLOAT = ("d",)
TITLE = "mds-%s.txt"

TOL = 2          # px; the window server rounds, apps snap to whole points
SETTLE = 4.0     # s; how long a move gets to show up in both readings


class Unmeasurable(Exception):
    """The guest is not in a state the harness can measure from."""


# ------------------------------------------------------------------ processes

def run(argv, timeout=20):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    except OSError as exc:
        return 127, "", str(exc)


def query(*args):
    code, out, _ = run([CLI, "query"] + [str(a) for a in args])
    if code != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def execute(*args):
    """(exit status, stdout, stderr) of one `rift-cli execute`."""
    return run([CLI, "execute"] + [str(a) for a in args])


def versions():
    _, binary, _ = run([RIFT, "--version"])
    _, client, _ = run([CLI, "--version"])
    _, status, _ = run([CLI, "status", "--json"])
    running = None
    try:
        for check in json.loads(status).get("checks", []):
            if check.get("name") == "window manager":
                detail = check.get("detail") or ""
                if detail.startswith("running "):
                    running = detail.split()[1]
    except (ValueError, AttributeError):
        pass
    _, macos, _ = run(["sw_vers", "-productVersion"])
    _, build, _ = run(["sw_vers", "-buildVersion"])
    return {"rift": binary, "rift_cli": client, "running": running,
            "macos": "%s (%s)" % (macos, build)}


def config_value(path):
    code, out, _ = execute("config", "get")
    if code != 0:
        return None
    try:
        node = json.loads(out)
    except ValueError:
        return None
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def set_config(path, value):
    """`config set` and read it back; returns the value now in force."""
    execute("config", "set", path, json.dumps(value))
    deadline = time.time() + 3
    now = config_value(path)
    while now != value and time.time() < deadline:
        time.sleep(0.3)
        now = config_value(path)
    return now


# ------------------------------------------------------------------- pointer

def move_pointer(x, y):
    run([MTOOL, "move", "%.0f" % x, "%.0f" % y])
    time.sleep(0.15)


def key(code, mod=None):
    run([DTOOL, "key", str(code)] + ([mod] if mod else []))


# ------------------------------------------------------------------- geometry

def rect(frame):
    """rift's {origin, size} as [x, y, w, h], rounded."""
    if not isinstance(frame, dict):
        return None
    o, s = frame.get("origin") or {}, frame.get("size") or {}
    return [round(o.get("x", 0)), round(o.get("y", 0)),
            round(s.get("width", 0)), round(s.get("height", 0))]


def contains(outer, inner, tol=TOL):
    ox, oy, ow, oh = outer
    x, y, w, h = inner
    return (x >= ox - tol and y >= oy - tol
            and x + w <= ox + ow + tol and y + h <= oy + oh + tol)


def center(r):
    return (r[0] + r[2] / 2.0, r[1] + r[3] / 2.0)


def point_in(r, p):
    return r[0] <= p[0] < r[0] + r[2] and r[1] <= p[1] < r[1] + r[3]


def share_on(r, outer):
    """The fraction of `r` that lies inside `outer`."""
    ix = max(0, min(r[0] + r[2], outer[0] + outer[2]) - max(r[0], outer[0]))
    iy = max(0, min(r[1] + r[3], outer[1] + outer[3]) - max(r[1], outer[1]))
    area = r[2] * r[3]
    return (ix * iy / float(area)) if area > 0 else 0.0


def close(a, b, tol=TOL):
    return a is not None and b is not None and len(a) == len(b) and \
        all(abs(x - y) <= tol for x, y in zip(a, b))


def rel(r, origin):
    """A frame relative to a display's own top-left, which is what stays put
    when the arrangement moves the display around the global space."""
    if r is None or origin is None:
        return None
    return [r[0] - origin[0], r[1] - origin[1], r[2], r[3]]


def live_frames():
    """Window-server id -> [x, y, w, h] for every on-screen layer-0 window."""
    code, out, _ = run([DTOOL, "frames"])
    live = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 5:
            try:
                live[int(parts[0])] = [int(float(v)) for v in parts[1:]]
            except ValueError:
                continue
    return live


# ------------------------------------------------------------------ displays

class Roles:
    """Names for the displays that do not renumber: A is the display that was
    main when the run began, B the other display found attached, C one the run
    attaches itself. UUIDs are stable for a run; screen ids and desktop ids are
    not compared across runs at all."""

    def __init__(self):
        self.by_uuid = {}

    def assign(self, uuid, role):
        self.by_uuid[uuid] = role

    def of(self, uuid):
        return self.by_uuid.get(uuid)

    def uuid(self, role):
        for u, r in self.by_uuid.items():
            if r == role:
                return u
        return None


ROLES = Roles()


def cg_by_role():
    out = {}
    for d in cg.displays():
        role = ROLES.of(d["uuid"])
        if role:
            out[role] = d
    return out


def cg_id(role):
    d = cg_by_role().get(role)
    return d["id"] if d else None


def dtool_list():
    _, out, _ = run([DTOOL, "list"])
    return out.splitlines()


def place(role, x, y):
    did = cg_id(role)
    if did is None:
        raise Unmeasurable("display %s is not online to place" % role)
    run([DTOOL, "place", str(did), str(int(x)), str(int(y))])


def set_main(role):
    did = cg_id(role)
    if did is None:
        raise Unmeasurable("display %s is not online to make main" % role)
    run([DTOOL, "setmain", str(did)])


def arrangement():
    """role -> [x, y, w, h, main, scale], from the window server."""
    return {r: d["bounds"] + [d["main"], d["scale"]] for r, d in cg_by_role().items()}


def wait_arrangement(want, deadline=10.0):
    """Poll until the window server reports `want` (role -> [x, y]) and rift
    lists the same number of displays with the same visible origins it will
    keep; True when both agree."""
    end = time.time() + deadline
    while time.time() < end:
        now = arrangement()
        if all(r in now and now[r][:2] == list(xy) for r, xy in want.items()):
            ds = query("displays") or []
            if len(ds) == len(cg.displays()) and all(d.get("space") is not None for d in ds):
                return True
        time.sleep(0.3)
    return False


def persistent_arrangement(uuids):
    """The arrangement macOS will restore for exactly this set of displays,
    from its own preferences: uuid -> [x, y, scale]. `dtool setmain` writes
    this file and `dtool place` does not, so it is checked separately from
    what is on screen."""
    try:
        with open(WS_PREFS, "rb") as fh:
            prefs = plistlib.load(fh)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    want = set(uuids)
    for config in (prefs.get("DisplayAnyUserSets") or {}).get("Configs") or []:
        ds = config.get("DisplayConfig") or []
        if {d.get("UUID") for d in ds} == want:
            return {d.get("UUID"): [(d.get("CurrentInfo") or {}).get("OriginX"),
                                    (d.get("CurrentInfo") or {}).get("OriginY"),
                                    (d.get("CurrentInfo") or {}).get("Scale")] for d in ds}
    return None


def write_vdisp(label, width, height, serial, hidpi):
    path = "%s/%s.plist" % (WORK, label)
    extra = "<string>hidpi</string>" if hidpi else ""
    with open(path, "w") as fh:
        fh.write("""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>%s</string>
  <key>ProgramArguments</key><array>
    <string>%s/vdisp</string><string>%d</string><string>%d</string><string>%d</string>%s
  </array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><false/>
  <key>StandardOutPath</key><string>/tmp/%s.out</string>
  <key>StandardErrorPath</key><string>/tmp/%s.err</string>
</dict></plist>""" % (label, BIN, width, height, serial, extra, label, label))
    return path


def attach(label, width, height, serial, hidpi=False, deadline=12.0):
    """Hold one more virtual display open; returns its uuid. The label starts
    with `mon-` so that chaos.py's `detach_all_monitors` takes it down too if
    this run dies before its own teardown."""
    detach(label)
    before = {d["uuid"] for d in cg.displays()}
    path = write_vdisp(label, width, height, serial, hidpi)
    run(["launchctl", "bootstrap", "gui/%d" % UID, path])
    end = time.time() + deadline
    while time.time() < end:
        new = [d for d in cg.displays() if d["uuid"] not in before]
        if new:
            return new[0]["uuid"]
        time.sleep(0.2)
    _, err, _ = run(["cat", "/tmp/%s.err" % label])
    raise Unmeasurable("display %s never attached (%s)" % (label, err))


def detach(label, deadline=12.0):
    before = len(cg.displays())
    code, _, _ = run(["launchctl", "bootout", "gui/%d/%s" % (UID, label)])
    try:
        os.remove("%s/%s.plist" % (WORK, label))
    except OSError:
        pass
    if code != 0:
        return False
    end = time.time() + deadline
    while time.time() < end and len(cg.displays()) >= before:
        time.sleep(0.2)
    return True


# --------------------------------------------------------------- the windows

def title_label(title):
    """The label a TextEdit title names: "mds-a.txt", or "mds-a" when Finder
    hides extensions, or either with a suffix TextEdit adds ("— Edited")."""
    m = re.match(r"^mds-([a-z])(?:\.txt)?(?:$|\s)", title or "")
    return m.group(1) if m and m.group(1) in TILED + FLOAT else None


class Windows:
    """label -> {"pid", "idx", "wsid", "title"} for the harness's own windows."""

    def __init__(self):
        self.ids = {}

    def label_of(self, w):
        wsid = w.get("window_server_id")
        for label, ident in self.ids.items():
            if ident.get("wsid") is not None and wsid == ident["wsid"]:
                return label
        return title_label(w.get("title"))

    def idx(self, label):
        return self.ids[label]["idx"]

    def wsid(self, label):
        return self.ids[label]["wsid"]


WINS = Windows()


def all_spaces(displays=None):
    out = []
    for d in displays if displays is not None else (query("displays") or []):
        for s in d.get("space_ids") or (d.get("active_space_ids") or []) + (d.get("inactive_space_ids") or []):
            if s not in out:
                out.append(s)
    return out


def find_windows(labels, deadline=20.0):
    """Wait until rift lists a window for every label; record their ids."""
    end = time.time() + deadline
    while True:
        found = {}
        for sid in all_spaces():
            for w in query("windows", "--space-id", sid) or []:
                if w.get("app_name") != "TextEdit":
                    continue
                for label in labels:
                    if title_label(w.get("title")) == label:
                        wid = w.get("id") or {}
                        found[label] = {"pid": wid.get("pid"), "idx": wid.get("idx"),
                                        "wsid": w.get("window_server_id"), "title": w.get("title")}
        if len(found) == len(labels) or time.time() > end:
            WINS.ids.update(found)
            return found
        time.sleep(0.5)


def open_windows(labels):
    os.makedirs(WORK, exist_ok=True)
    paths = []
    for label in labels:
        path = os.path.join(WORK, TITLE % label)
        with open(path, "w") as fh:
            fh.write("multi-display-static window %s\n" % label)
        paths.append(path)
    # -F: a TextEdit launched here must not bring back documents some earlier
    # run left open; with TextEdit already running it changes nothing.
    run(["open", "-F", "-a", "TextEdit"] + paths, timeout=30)
    found = find_windows(labels)
    missing = [l for l in labels if l not in found]
    if missing:
        raise Unmeasurable("TextEdit never showed windows %s" % missing)


def close_windows():
    """Close the harness's documents with Cmd-W, one at a time, checking each
    went. The files are unmodified, so TextEdit asks nothing."""
    left = []
    for label in list(WINS.ids):
        for _ in range(3):
            if not any(w.get("window_server_id") == WINS.wsid(label)
                       for sid in all_spaces() for w in query("windows", "--space-id", sid) or []):
                break
            # Only once rift says ours is the focused window: Cmd-W goes to
            # whatever is in front, and in front might be someone else's.
            if focus(label):
                key(13, "cmd")
            time.sleep(0.8)
        else:
            left.append(label)
    return left


def rift_window(label, spaces=None):
    for sid in spaces if spaces is not None else all_spaces():
        for w in query("windows", "--space-id", sid) or []:
            if w.get("window_server_id") == WINS.wsid(label):
                return sid, w
    return None, None


def focus(label, deadline=2.5):
    """Focus one of the harness's windows through rift and wait until both rift
    and the window server agree it is focused. `--window-id` must be the
    pid/idx pair; `--window-server-id` alone exits 2 (docs/vm-harness.md)."""
    ident = WINS.ids[label]
    arg = json.dumps({"pid": ident["pid"], "idx": ident["idx"]})
    execute("window", "focus", "--window-id", arg, "--window-server-id", ident["wsid"])
    end = time.time() + deadline
    while time.time() < end:
        sid, w = rift_window(label, [d.get("space") for d in query("displays") or [] if d.get("space")])
        if w and w.get("is_focused"):
            return True
        time.sleep(0.15)
    return False


def toggle_float(label, want_tiled, tries=3):
    """`window toggle-float` acts on whatever is focused, and focus crossing a
    display lands a beat after the command reports success, so each toggle is
    checked (chaos.tile_all learned this)."""
    for _ in range(tries):
        sid, w = rift_window(label)
        if w and bool(w.get("is_tiled")) == want_tiled:
            return True
        if not focus(label):
            continue
        execute("window", "toggle-float")
        end = time.time() + 2.0
        while time.time() < end:
            sid, w = rift_window(label)
            if w and bool(w.get("is_tiled")) == want_tiled:
                return True
            time.sleep(0.2)
    return False


# ---------------------------------------------------------------- snapshots

def kind(layout_kind):
    return {"horizontal": "h", "vertical": "v", "horizontal_stack": "hs",
            "vertical_stack": "vs"}.get(layout_kind or "", layout_kind or "?")


def read_tree(node, labels_by_idx, frames, counts):
    """The tree as a short string, h(a,v(b,c)), with leaf frames collected."""
    if not isinstance(node, dict):
        return "?"
    nt = node.get("node_type")
    if nt == "window":
        wid = node.get("window_id") or {}
        label = labels_by_idx.get(wid.get("idx"), "x")
        frames[label] = rect(node.get("frame"))
        counts["leaves"] += 1
        return label
    if nt == "placeholder":
        counts["placeholders"] += 1
        return "_"
    kids = [read_tree(c, labels_by_idx, frames, counts) for c in node.get("children") or []]
    return "%s(%s)" % (kind(node.get("layout_kind")), ",".join(kids))


def snapshot():
    """One reading of everything a verdict needs, rift and window server side
    by side. Roles and labels replace every raw id."""
    ds = query("displays") or []
    cgs = {d["uuid"]: d for d in cg.displays()}
    live = live_frames()
    labels_by_idx = {ident["idx"]: label for label, ident in WINS.ids.items()}
    labels_by_wsid = {ident["wsid"]: label for label, ident in WINS.ids.items()}
    snap = {"displays": {}, "layouts": {}, "windows": {}, "foreign_tiled": {}}
    space_role = {}
    for d in ds:
        role = ROLES.of(d.get("uuid")) or "?%s" % d.get("screen_id")
        c = cgs.get(d.get("uuid")) or {}
        space = d.get("space")
        ws_space = cg.current_space(d["uuid"]) if d.get("uuid") else None
        snap["displays"][role] = {
            "frame": rect(d.get("frame")),
            "cg": c.get("bounds"),
            "main": c.get("main"),
            "scale": ("%gx" % c["scale"]) if c.get("scale") else None,
            "space": space,
            "ws_space": ws_space,
            "spaces": d.get("space_ids") or [],
            "active_context": bool(d.get("is_active_context")),
        }
        if space is not None:
            space_role[space] = role
    for role, d in snap["displays"].items():
        space = d["space"]
        if space is None:
            snap["layouts"][role] = None
            continue
        lay = query("layout", "--space-id", space)
        frames, counts = {}, {"leaves": 0, "placeholders": 0}
        if isinstance(lay, dict) and "container_tree" in lay:
            tree = read_tree(lay["container_tree"], labels_by_idx, frames, counts)
            floating = [labels_by_idx.get((w or {}).get("idx"), "x") for w in lay.get("floating_windows") or []]
            snap["layouts"][role] = {
                "mode": lay.get("mode"),
                "tree": tree,
                "frames": frames,
                "container": rect((lay.get("container_tree") or {}).get("frame")),
                "floating": sorted(floating),
                "placeholders": counts["placeholders"],
            }
        else:
            snap["layouts"][role] = {"absent": True}
        for w in query("windows", "--space-id", space) or []:
            label = labels_by_wsid.get(w.get("window_server_id"))
            if label is None:
                if w.get("is_tiled"):
                    snap["foreign_tiled"].setdefault(role, []).append(
                        "%s %s" % (w.get("app_name"), w.get("window_server_id")))
                continue
            snap["windows"][label] = {
                "rift_display": role,
                "tiled": bool(w.get("is_tiled")),
                "floating": bool(w.get("is_floating")),
                "focused": bool(w.get("is_focused")),
                "rift_frame": rect(w.get("frame")),
            }
    # The window server's side, for every label, wherever rift thinks it is.
    for label, ident in WINS.ids.items():
        entry = snap["windows"].setdefault(label, {"rift_display": None, "tiled": False,
                                                   "floating": False, "focused": False,
                                                   "rift_frame": None})
        spaces = cg.window_spaces(ident["wsid"]) if ident.get("wsid") else []
        shown = [space_role[s] for s in spaces if s in space_role]
        by_ws = {}
        for role, d in snap["displays"].items():
            if d["ws_space"] in spaces:
                by_ws[role] = True
        entry["ws_display"] = sorted(by_ws)[0] if len(by_ws) == 1 else (
            None if not by_ws else "+".join(sorted(by_ws)))
        entry["ws_spaces_shown"] = len(shown)
        frame = live.get(ident.get("wsid"))
        entry["live"] = frame
        holder = None
        if frame:
            mid = center(frame)
            for role, d in snap["displays"].items():
                if d["cg"] and point_in(d["cg"], mid):
                    holder = role
        entry["live_display"] = holder
        tree_holder = [r for r, lay in snap["layouts"].items()
                       if lay and not lay.get("absent") and label in (lay.get("frames") or {})]
        entry["tree_display"] = "+".join(sorted(tree_holder)) if tree_holder else None
        float_holder = [r for r, lay in snap["layouts"].items()
                        if lay and not lay.get("absent") and label in (lay.get("floating") or [])]
        entry["float_display"] = "+".join(sorted(float_holder)) if float_holder else None
    snap["pointer"] = cg.cursor()
    snap["pointer_display"] = None
    for role, d in snap["displays"].items():
        if snap["pointer"] and d["cg"] and point_in(d["cg"], snap["pointer"]):
            snap["pointer_display"] = role
    snap["menu_bar"] = ROLES.of(cg.menu_bar_display())
    ctx = [r for r, d in snap["displays"].items() if d["active_context"]]
    snap["active_context"] = ctx[0] if len(ctx) == 1 else ("+".join(sorted(ctx)) or None)
    return snap


def where(snap, label):
    """The one display every reading agrees a window is on, or a description
    of the disagreement. A tiled window has to be a leaf of that display's
    tree; a floating one has to be in its floating set."""
    w = snap["windows"].get(label)
    if not w or (w.get("rift_display") is None and w.get("live") is None):
        return "gone"
    readings = {"rift": w.get("rift_display"), "server": w.get("ws_display"),
                "frame": w.get("live_display")}
    if w.get("tiled"):
        readings["tree"] = w.get("tree_display")
    elif w.get("floating"):
        readings["float"] = w.get("float_display")
    values = set(readings.values())
    if len(values) == 1 and None not in values:
        return values.pop()
    return "split(" + ",".join("%s=%s" % kv for kv in sorted(readings.items())) + ")"


def settled(snap, labels=None):
    """Every tile of ours is where its tree says, within tolerance."""
    for label, w in snap["windows"].items():
        if labels is not None and label not in labels:
            continue
        if not w.get("tiled"):
            continue
        role = w.get("tree_display")
        lay = snap["layouts"].get(role) if role else None
        want = (lay or {}).get("frames", {}).get(label)
        if want is None or not close(want, w.get("live")):
            return False
    return True


def wait_settled(labels=None, deadline=SETTLE, moved=None):
    """Snapshots until our tiles sit on their tree frames twice running, and,
    when `moved` is (label, from), until that window has left `from`."""
    end = time.time() + deadline
    last = None
    snap = snapshot()
    while time.time() < end:
        ok = settled(snap, labels)
        if moved is not None:
            now = where(snap, moved[0])
            ok = ok and now != moved[1] and not now.startswith("split") and now != "gone"
        key_ = json.dumps({l: (where(snap, l), (w.get("live") or [])) for l, w in snap["windows"].items()},
                          sort_keys=True)
        if ok and key_ == last:
            return snap, True
        last = key_ if ok else None
        time.sleep(0.25)
        snap = snapshot()
    return snap, False


def send(label, role, tries=4):
    """Move one window to a display by uuid and wait for it to arrive; the
    harness's own way of putting things where a probe needs them. The
    scenarios only ever send windows that fit the display they go to: rift
    centres a window's old frame on the new display before laying it out, and
    a frame bigger than that display straddles the seam, which macOS answers
    by throwing the window back (memory macos-seam-straddle-relocation). One
    retry covers the rest."""
    snap = snapshot()
    for attempt in range(tries):
        source = where(snap, label)
        if source == role:
            return snap, True
        if attempt:
            # The current build sometimes throws a moved window straight
            # back: a late "appeared on its old desktop" notice from the
            # window server outvotes the move (see the README). A pause lets
            # that settle before asking again.
            time.sleep(0.8)
            snap = snapshot()
            source = where(snap, label)
            if source == role:
                return snap, True
        execute("display", "move-window", "--uuid", ROLES.uuid(role), "--window-id", WINS.idx(label))
        snap, _ = wait_settled(moved=(label, source))
    return snap, where(snap, label) == role


def fits(snap, label, role):
    """Whether a window's live frame would fit inside a display's visible frame."""
    f = (snap["windows"].get(label) or {}).get("live")
    d = (snap["displays"].get(role) or {}).get("frame")
    return bool(f and d and f[2] <= d[2] and f[3] <= d[3])


# What the last `put` asked for. A window that is not where the *same*
# request left it moved on its own after its probe finished; one asked to go
# somewhere new is just being placed.
_LAST = {"homes": {}, "tiled": None}


def tree_labels_of(tree):
    """The labels in a tree string: layout kinds are h, v, hs and vs, which
    no label uses."""
    return re.findall(r"[a-e]", tree or "")


def rebuild(role, order):
    """Tile this display's windows again in `order`, so its tree comes out the
    same shape every time: float every tile of ours on it, then tile each in
    turn. With insertion next to the selection, each one splits the one tiled
    before it, which is how SETUP built it in the first place."""
    snap = snapshot()
    for label, w in sorted(snap["windows"].items()):
        if w.get("tiled") and where(snap, label) == role:
            toggle_float(label, want_tiled=False)
    for label in order:
        # A toggle that does not take is tried again from a fresh focus: one
        # window once stayed floating through a rebuild, and every probe
        # after it would have been measured on the wrong tree.
        for _ in range(3):
            if toggle_float(label, want_tiled=True):
                break
            w = snapshot()["windows"].get(label) or {}
            if w.get("live"):
                move_pointer(*center(w["live"]))
            time.sleep(0.5)
    snap, _ = wait_settled()
    return snap


def put(homes, tiled, canon=None):
    """Put every window where the next probe starts from. `homes` is label ->
    role; `tiled` the labels that are tiles, in the order they are tiled;
    `canon` the displays whose tree shape is pinned, role -> tree string, or
    None to learn it now by rebuilding (the dict is filled in). Returns
    (snapshot, fixes, rebuilt).

    A probe that moves a window sends it back itself, so a fix means a window
    went somewhere after its probe had finished -- a late move -- and the
    probe that finds it says so. A rebuild is housekeeping: a window sent back
    is re-inserted next to whatever is selected, so a tree can come back
    another shape, and the probes need the old one, because the windows they
    send must fit the display they go to."""
    fixes, rebuilt = [], []
    prev_homes, prev_tiled = _LAST["homes"], _LAST["tiled"]
    for round_ in range(3):
        snap, wandered = _put_once(homes, tiled, canon, fixes, rebuilt, prev_homes, prev_tiled, round_)
        if not wandered:
            break
        # A window left its home while the trees were being rebuilt; that
        # is the build's doing, and the probe that starts here says so.
        fixes.extend("%s went to %s while %s was rebuilt" % (l, where(snap, l), r) for l, r in wandered)
    else:
        raise Unmeasurable("windows keep leaving their displays while the trees are rebuilt: %s" % fixes[-3:])
    _LAST["homes"], _LAST["tiled"] = dict(homes), tuple(tiled)
    return snap, fixes, rebuilt


def _put_once(homes, tiled, canon, fixes, rebuilt, prev_homes, prev_tiled, round_):
    snap = snapshot()
    for label, role in sorted(homes.items()):
        if where(snap, label) == role:
            continue
        if prev_homes.get(label) == role and not round_:
            fixes.append("%s was %s" % (label, where(snap, label)))
        snap, ok = send(label, role)
        if not ok:
            raise Unmeasurable("could not put %s back on %s (%s)" % (label, role, where(snap, label)))
    for label, w in sorted(snap["windows"].items()):
        want = label in tiled
        if bool(w.get("tiled")) == want:
            continue
        if prev_tiled is not None and (label in prev_tiled) == want and not round_:
            fixes.append("%s was %s" % (label, "floating" if want else "tiled"))
        if not toggle_float(label, want_tiled=want):
            raise Unmeasurable("could not %s %s again" % ("tile" if want else "float", label))
        snap, _ = wait_settled()
    for role in sorted(canon or {}):
        order = [l for l in tiled if homes.get(l) == role]
        tree = (snap["layouts"].get(role) or {}).get("tree")
        if canon[role] is not None and tree == canon[role]:
            continue
        if canon[role] is None and len(order) <= 1 and tree in ("_", order[0] if order else "_"):
            canon[role] = tree      # one tile or none: only one tree it can be
            continue
        if canon[role] is not None:
            rebuilt.append("%s was %s" % (role, tree))
        snap = rebuild(role, order)
        now = (snap["layouts"].get(role) or {}).get("tree")
        wandered = [(l, r) for l, r in sorted(homes.items()) if where(snap, l) != r]
        if wandered:
            return snap, wandered
        if canon[role] is None:
            canon[role] = now
        elif now != canon[role]:
            lost = ["%s: %s tiled=%s floating=%s" % (l, where(snap, l), (snap["windows"].get(l) or {}).get("tiled"),
                                                     (snap["windows"].get(l) or {}).get("floating"))
                    for l in order if l not in tree_labels_of(now)]
            raise Unmeasurable("could not rebuild %s's tree as %s (it is %s; %s)" % (
                role, canon[role], now, "; ".join(lost) or "same windows, another shape"))
    if not settled(snap):
        snap, ok = wait_settled()
        if not ok:
            for role in sorted({where(snap, l) for l, w in snap["windows"].items() if w.get("tiled")}):
                if role in ROLES.by_uuid.values():
                    rebuilt.append("%s had a tile off its slot" % role)
                    snap = rebuild(role, [l for l in tiled if homes.get(l) == role])
    wandered = [(l, r) for l, r in sorted(homes.items()) if where(snap, l) != r]
    return snap, wandered


def frame_of(snap, label):
    return (snap["windows"].get(label) or {}).get("live")


def display_origin(snap, role):
    d = snap["displays"].get(role) or {}
    return (d.get("frame") or [None, None])[:2]


def layout_summary(snap, role):
    """A layout reduced to what two builds can be compared on."""
    lay = snap["layouts"].get(role)
    if lay is None:
        return None
    if lay.get("absent"):
        return {"absent": True}
    origin = display_origin(snap, role)
    return {
        "mode": lay.get("mode"),
        "tree": lay.get("tree"),
        "frames": {l: rel(f, origin) for l, f in sorted((lay.get("frames") or {}).items())},
        "floating": lay.get("floating"),
        "placeholders": lay.get("placeholders"),
    }


def coverage(snap, role):
    """How much of a display's tiling area our tiles fill, in percent: a hole
    where a moved window's slot was reads well below 98."""
    lay = snap["layouts"].get(role) or {}
    area = lay.get("container")
    if not area or not lay.get("frames"):
        return None
    total = 0
    for label, f in lay["frames"].items():
        live = frame_of(snap, label) or f
        ix = max(0, min(live[0] + live[2], area[0] + area[2]) - max(live[0], area[0]))
        iy = max(0, min(live[1] + live[3], area[1] + area[3]) - max(live[1], area[1]))
        total += ix * iy
    return int(round(100.0 * total / (area[2] * area[3]))) if area[2] * area[3] else None


def overlaps(snap, role):
    """Pairs of our tiles on one display that overlap by more than the
    tolerance, stacked windows excepted (a stack draws its members on one
    frame by design)."""
    lay = snap["layouts"].get(role) or {}
    tree = lay.get("tree") or ""
    stacked = "hs(" in tree or "vs(" in tree or "stack" in tree
    labels = sorted((lay.get("frames") or {}).keys())
    out = []
    for i, la in enumerate(labels):
        for lb in labels[i + 1:]:
            fa, fb = frame_of(snap, la), frame_of(snap, lb)
            if not fa or not fb:
                continue
            ox = min(fa[0] + fa[2], fb[0] + fb[2]) - max(fa[0], fb[0])
            oy = min(fa[1] + fa[3], fb[1] + fb[3]) - max(fa[1], fb[1])
            if ox > TOL and oy > TOL and not (stacked and close(fa, fb, 6)):
                out.append("%s/%s by %dx%d" % (la, lb, ox, oy))
    return out


# ------------------------------------------------------------------- journal

# What a run changed, kept where a crash cannot take it: if a run dies between
# moving something and putting it back, the next run finds this and undoes it
# before it measures anything. Keyed by display uuid, since roles are this
# run's names and are assigned again from whatever is found.
JOURNAL = os.path.join(HOME, "rift-harness", "multi-display-static.journal.json")


def journal_write(state):
    tmp = JOURNAL + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, JOURNAL)


def journal_read():
    try:
        with open(JOURNAL) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def journal_clear():
    try:
        os.remove(JOURNAL)
    except OSError:
        pass


def recover():
    """Undo what a run that died left behind; returns what it did."""
    state = journal_read()
    done = []
    if not state:
        return done
    for label in state.get("attached") or []:
        if detach(label):
            done.append("detached %s" % label)
    by_uuid = {d["uuid"]: d for d in cg.displays()}
    main = state.get("main")
    if main in by_uuid and not by_uuid[main]["main"]:
        run([DTOOL, "setmain", str(by_uuid[main]["id"])])
        done.append("made %s main again" % main)
        time.sleep(2)
        by_uuid = {d["uuid"]: d for d in cg.displays()}
    for uuid, xy in sorted((state.get("origins") or {}).items()):
        d = by_uuid.get(uuid)
        if d and d["bounds"][:2] != xy:
            run([DTOOL, "place", str(d["id"]), str(xy[0]), str(xy[1])])
            done.append("put %s back at %s" % (uuid, xy))
    for path, value in sorted((state.get("config") or {}).items()):
        if value is not None and config_value(path) != value:
            set_config(path, value)
            done.append("set %s back to %s" % (path, json.dumps(value)))
    # Its windows: the documents are ours by name, wherever they are.
    labels = list(TILED + FLOAT)
    found = find_windows(labels, deadline=0)
    if found:
        left = close_windows()
        done.append("closed %s%s" % (sorted(found), " (not %s)" % left if left else ""))
        WINS.ids.clear()
    journal_clear()
    return done


# --------------------------------------------------------------- environment

def defaults(domain, key, default):
    code, out, _ = run(["defaults", "read", domain, key])
    return out if code == 0 and out else default


def environment(rift_displays):
    """The display set and everything that shapes each display's tiling area,
    as found: which displays (by uuid), their sizes and scales, where each
    sits relative to A, which is main, rift's visible frame inset from the
    display's full bounds, and where the Dock and the menu bar are. Other
    harnesses legitimately change all of these between runs (display-churn
    attaches probes, screen-geometry moves the Dock), and a comparison across
    two of them would be about the guest, not the build."""
    cgs = {d["uuid"]: d for d in cg.displays()}
    a = cgs.get(ROLES.uuid("A"))
    out = {"displays": {}, "dock": {
        "orientation": defaults("com.apple.dock", "orientation", "bottom"),
        "autohide": defaults("com.apple.dock", "autohide", "0"),
    }, "menu_bar_autohide": defaults("NSGlobalDomain", "_HIHideMenuBar", "0")}
    frames = {d.get("uuid"): rect(d.get("frame")) for d in rift_displays}
    for uuid, d in sorted(cgs.items()):
        role = ROLES.of(uuid) or "?"
        b, f = d["bounds"], frames.get(uuid)
        out["displays"][role] = {
            "uuid": uuid,
            "size": b[2:],
            "scale": "%gx" % d["scale"] if d["scale"] else None,   # a string: compared exactly
            "at": [b[0] - a["bounds"][0], b[1] - a["bounds"][1]] if a else None,
            "main": d["main"],
            # The visible frame inside the full bounds: the menu bar's height
            # at the top, the Dock's thickness on whichever side it is.
            "visible": [f[0] - b[0], f[1] - b[1], f[2], f[3]] if f else None,
        }
    return out
