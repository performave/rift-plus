#!/usr/bin/env python3
"""drag-drop: what dragging a window does, recorded so another build can be held to it.

    run.py --baseline [--group G,...]   record the running build: baseline/<rift --version>/<group>.json
    run.py --check [--group G,...]      record again and compare with the newest baseline
    run.py --selftest                   prove the comparison and the expectations fail when wrong (offline)
    run.py --list                       the scenarios, their groups and the catalogue entries they cover

On the host, --baseline and --check push this directory and run the guest half
through scripts/vm-exec, which holds the VM lock: one locked run per entry of
RUNS (each under ten minutes), queued behind other harnesses with
HX_LOCK_WAIT (default 14400 s). --selftest needs no VM. In the guest, the same
file is what vm-exec runs:

    HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/drag-drop harness/drag-drop/run.py --check --group tiled

There, --baseline and --record drive the guest's one rift with posted pointer
input (`mtool dragpath`) and print the recording between markers for the host
to keep; --check also compares it with the baselines pushed alongside.

What a scenario measures, for one title-bar drag of a tile or a float: the tree
of every shown desktop before and after (labelled leaves, canonical and raw),
which desktop each test window is filed under and whether the window server
agrees, the window server's frames, the drop overlay panel sampled every few
tens of milliseconds through CGWindowList while the drag runs (cgwin.py), and
the flight recorder's `drop`, `frame_change`, `drag_space_sync`,
`modifier_drag` and `tap` acts plus every frame rift wrote (`Out`) inside the
gesture. Goldens are shapes, display roles ("builtin", "probe") and relative
geometry with tolerances; never ids or absolute coordinates.

Exit status: 0 clean; 1 a regression against the baseline, a guarded
invariant broken, or a catalogue expectation failed; 2 the environment is not
one this harness can measure (or nothing to compare); 3 the run could not put
the guest back as it found it (config, layout mode, its windows) -- read the
message, a person has to finish the restore.
"""
import argparse
import copy
import json
import os
import shutil
import re
import signal
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
# vm-exec pushes this file to ~/rift-harness/harness/run.py and the directory
# beside it as ~/rift-harness/harness/drag-drop/; on the host the file sits in
# the directory itself.
DATA = os.path.join(HERE, "drag-drop") if os.path.isdir(os.path.join(HERE, "drag-drop")) else HERE
sys.path.insert(0, DATA)

GUEST = os.path.exists(os.path.expanduser("~/rift-harness/bin/mtool"))
BASELINES = os.path.join(DATA, "baseline")
# Host-side logs and --check recordings: outside this directory, which
# vm-exec pushes to the guest whole on every run.
RUNS_DIR = os.environ.get("DRAG_DROP_RUNS") or os.path.join(
    os.environ.get("TMPDIR") or "/tmp", "drag-drop-runs")
EXPECTATIONS = os.path.join(DATA, "fixtures", "expectations.json")
BEGIN, END = "===DRAG-DROP-RESULT-BEGIN===", "===DRAG-DROP-RESULT-END==="
SCHEMA = 1

# Each entry is one locked run on the guest, queued first come first served;
# together they are every default group. One group per run, each setting up
# and putting the guest back on its own, so that no run holds the shared VM
# for long: `tiled` is the longest, at about five minutes.
RUNS = [["tiled"], ["cross"], ["float"], ["overlay"], ["relocate"]]
GROUPS = ["tiled", "cross", "float", "overlay", "relocate"]
# Stop starting scenarios after this long, leaving the restore its time.
BUDGET_S = 8.5 * 60

REGRESSION, REVIEW = "REGRESSION", "REVIEW"

# ------------------------------------------------------------------ guest side

BIN = os.path.expanduser("~/rift-harness/bin")
CLI, MTOOL, DTOOL, RIFT = f"{BIN}/rift-cli", f"{BIN}/mtool", f"{BIN}/dtool", f"{BIN}/rift"
RIFT_LOG = "/tmp/rift.err"
DOCS = "/tmp/dragdrop"
FLIGHT = "/tmp/drag-drop-flight.txt"
# Five windows of the harness's own app (ddapp.m), one process each, titled
# DD-A ... DD-F. It applies a frame at once and resizes freely, so no slot
# here is below an app minimum (docs/vm-harness.md, "App minimum sizes"); its
# title bar is a window-server drag. The harness first used TextEdit
# documents; on a guest other harnesses had left TextEdit windows on hidden
# desktops and in fullscreen spaces, `open -a TextEdit` stopped showing them
# at all. One process per window keeps each its app's only window, so "the
# app's main window" is always the window meant.
LABELS = ["A", "B", "C", "P", "F"]
TITLE = re.compile(r"^DD-([A-Z])(\.txt)?$")
DDAPP = f"{os.path.expanduser('~/rift-harness/bin')}/ddapp"
DDAPP_DIR = "/tmp/dragdrop-ctl"
DDAPP_PROCS = {}
# hopapp (scripts/hopapp.m), labelled H: a window that moves itself when told
# to, with no pointer and no rift transaction -- to rift exactly what macOS
# does to remembered windows as a display arrives (DC-44). Only the relocate
# group opens it.
HOPAPP, HOP_FRAME = f"{BIN}/hopapp", "/tmp/hopapp.frame"
OVERLAY_LEVEL = 25          # NSStatusWindowLevel: the drop overlay and the tile halo
GRAB_Y = 12                 # into the title bar from a frame's top edge
TILE_TOLERANCE = 8          # px between a tile's live frame and its slot


class HarnessError(Exception):
    """The harness could not do what a scenario needs: not a finding about rift.
    `detail` keeps what was seen, so an error can be read afterwards."""

    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail


class EnvironmentError_(Exception):
    """The guest is not in a state this harness can measure."""


def log(msg=""):
    print(msg, flush=True)


def run(args, timeout=30):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.stdout
    except subprocess.TimeoutExpired:
        return ""


def cli(*args, timeout=30):
    return run([CLI, *args], timeout=timeout)


def query(*args):
    raw = cli("query", *args)
    try:
        return json.loads(raw) if raw.strip() else None
    except ValueError:
        return None


def execute(*args, timeout=30):
    return cli("execute", *args, timeout=timeout)


def rect_of(frame):
    o, s = frame.get("origin", {}), frame.get("size", {})
    return (round(o.get("x", 0)), round(o.get("y", 0)), round(s.get("width", 0)), round(s.get("height", 0)))


def contains(r, p):
    return r[0] <= p[0] < r[0] + r[2] and r[1] <= p[1] < r[1] + r[3]


def overlap_area(a, b):
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def near(a, b, tol):
    return a is not None and b is not None and all(abs(x - y) <= tol for x, y in zip(a, b))


class Displays:
    """The two displays by role. The built-in is the main display (CoreGraphics
    origin), the probe the virtual one beside it; ids and uuids are kept only
    to address commands, never compared."""

    def __init__(self):
        raw = query("displays") or []
        if len(raw) != 2:
            raise EnvironmentError_(f"rift lists {len(raw)} display(s); this harness needs the built-in and the probe")
        main = [d for d in raw if contains(rect_of(d["frame"]), (1, 40))]
        if len(main) != 1:
            raise EnvironmentError_("no display holds the CoreGraphics origin; cannot tell the built-in from the probe")
        self.raw = raw
        self.by_role = {"builtin": main[0], "probe": next(d for d in raw if d is not main[0])}

    def frame(self, role):
        return rect_of(self.by_role[role]["frame"])

    def uuid(self, role):
        return self.by_role[role]["uuid"]

    def shown(self, role):
        return self.by_role[role].get("space")

    def spaces(self, role):
        d = self.by_role[role]
        return list(d.get("space_ids") or (d.get("active_space_ids") or []) + (d.get("inactive_space_ids") or []))

    def role_of_space(self, space):
        for role in ("builtin", "probe"):
            if space is not None and space in self.spaces(role):
                return role
        return None

    def role_of_point(self, p):
        for role in ("builtin", "probe"):
            if contains(self.frame(role), p):
                return role
        return None

    def role_of_rect(self, r):
        """The display a panel or window frame covers, matched within a few px."""
        for role in ("builtin", "probe"):
            if near(r, self.frame(role), 3):
                return role
        return None

    def sizes(self):
        return {role: list(self.frame(role)[2:]) for role in ("builtin", "probe")}


class Win:
    def __init__(self, label, w, space, role):
        self.label, self.raw, self.space, self.role = label, w, space, role
        self.pid, self.idx = w["id"]["pid"], w["id"]["idx"]
        self.wsid = w.get("window_server_id")
        self.tiled = bool(w.get("is_tiled"))
        self.floating = bool(w.get("is_floating"))
        self.frame = rect_of(w["frame"])

    @property
    def state(self):
        return "tiled" if self.tiled else ("floating" if self.floating else "limbo")


def label_of(title, app=None):
    if app == "hopapp":
        return "H"
    m = TITLE.match(title or "")
    return m.group(1) if m and m.group(1) in LABELS else None


def my_windows(ds, shown_only=False):
    """Every test window on every desktop of both displays -- not one display's
    shown desktop, which is all an unfiltered `query windows` answers for.
    Other harnesses leave desktops behind (nine on the built-in at one point),
    so the hot loops ask the shown desktops first (`find_window`)."""
    out = {}
    for role in ("builtin", "probe"):
        for sid in ([ds.shown(role)] if shown_only else ds.spaces(role)):
            if sid is None:
                continue
            for w in query("windows", "--space-id", str(sid)) or []:
                label = label_of(w.get("title"), w.get("app_name"))
                if label and label not in out:
                    out[label] = Win(label, w, sid, role)
    return out


def find_window(label):
    """One test window, from the shown desktops first and every desktop after."""
    ds = Displays()
    return my_windows(ds, shown_only=True).get(label) or my_windows(ds).get(label)


def foreign_windows(ds):
    out = []
    for role in ("builtin", "probe"):
        for sid in ds.spaces(role):
            for w in query("windows", "--space-id", str(sid)) or []:
                if not label_of(w.get("title"), w.get("app_name")):
                    out.append(Win("?", w, sid, role))
    return out


def focus(w):
    arg = json.dumps({"pid": w.pid, "idx": w.idx})
    extra = ["--window-server-id", str(w.wsid)] if w.wsid is not None else []
    return "success" in execute("window", "focus", "--window-id", arg, *extra).lower()


def live_frames():
    """Window-server frames of every on-screen layer-0 window, by number."""
    import cgwin
    return {w["number"]: w["bounds"] for w in cgwin.windows(on_screen_only=True) if w["layer"] == 0}


def window_at(point):
    """The front-most layer-0 window under `point`, as the window server orders them."""
    import cgwin
    for w in cgwin.windows(on_screen_only=True):
        if w["layer"] == 0 and w["bounds"][2] > 40 and contains(w["bounds"], point):
            return w
    return None


def rift_pid():
    out = run(["launchctl", "print", f"gui/{os.getuid()}/rift-harness"])
    m = re.search(r"\bpid = (\d+)", out)
    if m:
        return int(m.group(1))
    out = run(["pgrep", "-x", "rift"]).split()
    return int(out[0]) if out else None


def config_get():
    raw = cli("execute", "config", "get")
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    # The reply may wrap the config; find the object that has `settings`.
    stack = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "settings" in node and isinstance(node["settings"], dict):
                return node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def dig(doc, path):
    node = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


# The drag-related keys a run records, and the ones it may change (and must
# put back). `rift.default.toml` documents only drag_swap_fraction; the rest are
# fork-only keys the code accepts (docs/regression-catalogue.md, "Config keys").
DRAG_KEYS = [
    "settings.mouse.takeover_float_drags", "settings.mouse.edge_resize", "settings.mouse.edge_grab_px",
    "settings.mouse.modifier", "settings.mouse.action1", "settings.mouse.action2",
    "settings.ui.drop_overlay.enabled", "settings.ui.drop_overlay.corner_radius",
    "settings.ui.drop_overlay.clear_style", "settings.ui.drop_overlay.tint",
    "settings.ui.drop_overlay.follow_rate", "settings.window_snapping.drag_swap_fraction",
    "settings.layout.mode", "settings.animate", "settings.mouse_follows_focus",
    "settings.focus_follows_mouse",
]


def config_set(path, value):
    """`config set` at run time. It changes the running config only, never the
    file, and every set rebuilds both overlay panels (memory
    `overlay-panel-probe-and-reload`). Positional after `--`, as config-compat
    found the documented --key/--value form refused."""
    cli("execute", "config", "set", "--", path, json.dumps(value))
    time.sleep(0.6)
    return dig(config_get() or {}, path) == value


# ------------------------------------------------------------------- trees
#
# A tree is nested lists of labels: ["H", "A", ["V", "B", "C"]]. Leaves are
# the test windows' labels; a leaf no test window owns is "?" (a foreign
# window the run failed to float), an empty slot "_". The raw form keeps
# rift's nesting; the canonical one collapses single-child containers and
# flattens a split nested in a split of the same orientation, so that bsp's
# binary H[H[C,A],B] and a flat H[C,A,B] -- the same arrangement on screen --
# compare equal. The merge replaces the layout engines; their nesting is not
# what the user sees.

KIND = {"horizontal": "H", "vertical": "V", "horizontal_stack": "HS", "vertical_stack": "VS"}


def labelled(node, names):
    kind = node.get("node_type")
    if kind == "window":
        wid = node.get("window_id") or {}
        return names.get((wid.get("pid"), wid.get("idx")), "?")
    if kind == "placeholder":
        return "_"
    # An unknown kind (a layout the merge brings in) is kept, in a spelling
    # parse() can read back.
    unknown = "?" + re.sub(r"[^A-Z]", "", str(node.get("layout_kind")).upper())
    return [KIND.get(node.get("layout_kind"), unknown)] + [
        labelled(c, names) for c in node.get("children") or []]


def slots(node, names, out=None):
    """label -> the frame rift's layout gives that leaf."""
    out = {} if out is None else out
    if node.get("node_type") == "window":
        wid = node.get("window_id") or {}
        label = names.get((wid.get("pid"), wid.get("idx")))
        if label:
            out[label] = rect_of(node.get("frame") or {})
    for c in node.get("children") or []:
        slots(c, names, out)
    return out


def canon(tree):
    if tree is None or tree == "_":
        return None
    if isinstance(tree, str):
        return tree
    kind, kids = tree[0], [canon(k) for k in tree[1:]]
    kids = [k for k in kids if k is not None and k != []]
    if not kids:
        return None
    flat = []
    for k in kids:
        if isinstance(k, list) and k[0] == kind and kind in ("H", "V"):
            flat.extend(k[1:])
        else:
            flat.append(k)
    if len(flat) == 1:
        return flat[0]
    return [kind] + flat


def text(tree):
    if tree is None:
        return "-"
    if isinstance(tree, str):
        return tree
    return tree[0] + "[" + ",".join(text(k) for k in tree[1:]) + "]"


def parse(s):
    """text() back into a tree: "H[A,V[B,C]]" -> ["H", "A", ["V", "B", "C"]]."""
    if s in (None, "-"):
        return None
    pos = [0]

    def node():
        m = re.match(r"[A-Z?_]+", s[pos[0]:])
        if not m:
            raise ValueError(f"bad tree text {s!r} at {pos[0]}")
        tok = m.group(0)
        pos[0] += len(tok)
        if pos[0] < len(s) and s[pos[0]] == "[":
            pos[0] += 1
            kids = [node()]
            while s[pos[0]] == ",":
                pos[0] += 1
                kids.append(node())
            assert s[pos[0]] == "]", s
            pos[0] += 1
            return [tok] + kids
        return tok

    return node()


def leaves(tree):
    if tree is None:
        return []
    if isinstance(tree, str):
        return [tree]
    return [leaf for k in tree[1:] for leaf in leaves(k)]


def t_remove(tree, label):
    if tree is None or tree == label:
        return None
    if isinstance(tree, str):
        return tree
    return canon([tree[0]] + [t_remove(k, label) for k in tree[1:]])


def t_swap(tree, a, b):
    if tree is None:
        return None
    if isinstance(tree, str):
        return b if tree == a else a if tree == b else tree
    return [tree[0]] + [t_swap(k, a, b) for k in tree[1:]]


def t_insert(tree, window, target, side):
    """`window` split in beside `target` on `side`: what bsp's
    insert_window_next_to does (the dragged window leaves its old slot, whose
    split collapses, and the target's leaf becomes a split of the two)."""
    orient = "H" if side in ("left", "right") else "V"
    pair = [orient, window, target] if side in ("left", "up") else [orient, target, window]

    def walk(t):
        if t == target:
            return pair
        if isinstance(t, str) or t is None:
            return t
        return [t[0]] + [walk(k) for k in t[1:]]

    return canon(walk(t_remove(tree, window)))


def oracle(op, start):
    """What the catalogue says the trees become, from the trees a scenario
    started with: {role: canonical tree text}. None when the op makes no claim."""
    trees = {role: canon(parse(t)) for role, t in start.items()}
    kind = op.get("op")
    if kind == "record":
        return None
    if kind == "none":
        return {role: text(t) for role, t in trees.items()}
    if kind == "swap":
        return {role: text(canon(t_swap(t, op["a"], op["b"]))) for role, t in trees.items()}
    if kind == "insert":
        out = {}
        for role, t in trees.items():
            if op["target"] in leaves(t):
                out[role] = text(t_insert(t, op["window"], op["target"], op["side"]))
            else:
                out[role] = text(t_remove(t, op["window"]))
        return out
    if kind == "move":
        out = {}
        for role, t in trees.items():
            if role == op["to"]:
                if t is not None:
                    return None       # no claim about where in a non-empty tree
                out[role] = op["window"]
            else:
                out[role] = text(t_remove(t, op["window"]))
        return out
    raise ValueError(f"unknown oracle op {kind!r}")


# ------------------------------------------------------------- observation

def observe(ds=None):
    """The state a verdict is judged on: per display, the shown desktop's tree
    (labelled, raw and canonical), its mode and slots; every test window's
    desktop and state; the window server's frames."""
    ds = ds or Displays()
    ws = my_windows(ds)
    names = {(w.pid, w.idx): w.label for w in ws.values()}
    trees, modes, slot_frames, foreign = {}, {}, {}, {}
    for role in ("builtin", "probe"):
        sid = ds.shown(role)
        lay = query("layout", "--space-id", str(sid)) if sid is not None else None
        if not isinstance(lay, dict) or "container_tree" not in lay:
            trees[role], modes[role] = None, None
            continue
        raw = labelled(lay["container_tree"], names)
        trees[role] = raw
        modes[role] = lay.get("mode")
        slot_frames[role] = slots(lay["container_tree"], names)
        foreign[role] = leaves(canon(raw)).count("?")
    return {"ds": ds, "windows": ws, "trees": trees, "modes": modes, "slots": slot_frames,
            "foreign_leaves": foreign, "live": live_frames()}


def tree_texts(obs, form):
    f = canon if form == "canon" else (lambda t: t)
    return {role: text(f(obs["trees"][role])) for role in ("builtin", "probe")}


def slot_error(obs):
    """The largest distance, in px, between a shown tile's window-server frame
    and the slot rift's layout gives it: how far a drop is from finished."""
    worst = 0
    for role, by_label in obs["slots"].items():
        for label, slot in by_label.items():
            w = obs["windows"].get(label)
            live = obs["live"].get(w.wsid) if w else None
            if live is None:
                return 9999
            worst = max(worst, max(abs(a - b) for a, b in zip(live, slot)))
    return worst


def wait_settled(timeout=5.0, minimum=1.0):
    """Poll until the tiles sit in their slots and two readings agree, or time
    runs out; returns the last observation. A drop is followed by up to three
    arrange passes and the app's answers, which take a beat to land."""
    start = time.time()
    time.sleep(minimum)
    last = None
    while True:
        obs = observe()
        key = (json.dumps(obs["trees"], sort_keys=True), sorted(obs["live"].items()))
        if last is not None and key == last and slot_error(obs) <= TILE_TOLERANCE:
            return obs
        if time.time() - start > timeout:
            return obs
        last = key
        time.sleep(0.4)


# ------------------------------------------------------------- arrangement

def set_tiled(label, want, tries=4):
    """Tile or float one test window through rift, and check it took: a toggle
    acts on whatever is focused, and focus can land a beat late."""
    for _ in range(tries):
        w = find_window(label)
        if w is None:
            raise HarnessError(f"window {label} is on no desktop")
        if w.tiled == want and (want or w.floating):
            return w
        if not bring_to_front(w):
            continue
        execute("window", "toggle-float")
        time.sleep(0.6)
    w = find_window(label)
    if w is None or w.tiled != want:
        raise HarnessError(f"could not {'tile' if want else 'float'} {label} (it is {w.state if w else 'gone'})")
    return w


def move_to_display(label, role):
    ds = Displays()
    w = find_window(label)
    if w is None:
        raise HarnessError(f"window {label} is on no desktop")
    if w.role == role and w.space == ds.shown(role):
        return w
    for _ in range(3):
        execute("display", "move-window", "--uuid", ds.uuid(role), "--window-id", str(w.idx))
        deadline = time.time() + 4
        while time.time() < deadline:
            time.sleep(0.4)
            w = find_window(label)
            if w and w.role == role:
                return w
    raise HarnessError(f"could not move {label} to the {role} display")


def set_mode(role, mode):
    """The workspace layout mode of `role`'s shown desktop. `workspace
    set-layout` acts on the active workspace, so a test window there is focused
    first."""
    ds = Displays()
    ws = [w for w in my_windows(ds, shown_only=True).values() if w.role == role and w.space == ds.shown(role)]
    if not ws:
        raise HarnessError(f"no test window on the {role} display to set its layout through")
    if not bring_to_front(ws[0]):
        raise HarnessError(f"could not bring {ws[0].label} in front to set the {role} layout")
    execute("workspace", "set-layout", mode)
    time.sleep(1.0)
    lay = query("layout", "--space-id", str(ds.shown(role))) or {}
    if lay.get("mode") != mode:
        raise HarnessError(f"the {role} desktop is {lay.get('mode')}, not {mode}")


SHAPES = {}     # spec key -> the start trees the first build of that spec produced


def spec_key(spec):
    return json.dumps(spec, sort_keys=True)


def arrange(spec):
    """Put the test windows in a known arrangement: `spec` names the windows
    tiled on each display, in the order they are tiled (bsp places each beside
    the selection, so the order fixes the shape), the floats and the display
    each sits on, and any layout mode other than bsp. Rebuilt from all-floating
    when what is there is not exactly what the spec built last time this run;
    returns whether it rebuilt."""
    obs = observe()
    want_modes = spec.get("modes", {})
    key = spec_key(spec)
    if key in SHAPES and _matches(spec, obs) and tree_texts(obs, "raw") == SHAPES[key][0] \
            and _same_slots(obs["slots"], SHAPES[key][1]) and slot_error(obs) <= TILE_TOLERANCE:
        return False
    ds = obs["ds"]
    # Layout modes back to bsp first: a stack's members all share one frame,
    # and the rebuild below is written for bsp's insertion.
    for role in ("builtin", "probe"):
        if obs["modes"].get(role) not in (None, "bsp") and any(
                w.role == role and w.space == ds.shown(role) for w in obs["windows"].values()):
            set_mode(role, "bsp")
    for label, w in sorted(my_windows(Displays()).items()):
        if w.tiled:
            set_tiled(label, False)
    placement = {}
    for role in ("builtin", "probe"):
        for label in spec.get(role, []):
            placement[label] = role
    placement.update(spec.get("floats", {}))
    for label, role in sorted(placement.items()):
        move_to_display(label, role)
    for role in ("builtin", "probe"):
        for label in spec.get(role, []):
            set_tiled(label, True)
    for role, mode in want_modes.items():
        set_mode(role, mode)
    obs = wait_settled()
    if not _matches(spec, obs):
        raise HarnessError(f"arrangement did not take: {tree_texts(obs, 'raw')}")
    SHAPES[key] = (tree_texts(obs, "raw"), obs["slots"])
    return True


def _same_slots(a, b, tol=4):
    return all(set(a.get(r, {})) == set(b.get(r, {})) and all(
        near(a[r][l], b[r][l], tol) for l in a.get(r, {})) for r in set(a) | set(b))


def _matches(spec, obs):
    ds = obs["ds"]
    for role in ("builtin", "probe"):
        tiled = [l for l in leaves(canon(obs["trees"].get(role)))]
        if sorted(tiled) != sorted(spec.get(role, [])):
            return False
        mode = spec.get("modes", {}).get(role, "bsp")
        if spec.get(role) and obs["modes"].get(role) != mode:
            return False
    for label, role in spec.get("floats", {}).items():
        w = obs["windows"].get(label)
        if w is None or not w.floating or w.role != role or w.space != ds.shown(role):
            return False
    return True


def float_frame(label):
    w = find_window(label)
    if w is None:
        raise HarnessError(f"window {label} is on no desktop")
    return w, live_frames().get(w.wsid) or w.frame


def place_float(label, centre):
    """Carry a float by its title bar until its centre sits at `centre`. A setup
    gesture, outside every measurement; a float drop is followed, so the float
    stays where it is put (DR-10)."""
    for _ in range(2):
        w, f = float_frame(label)
        now = (f[0] + f[2] / 2, f[1] + f[3] / 2)
        if abs(now[0] - centre[0]) < 30 and abs(now[1] - centre[1]) < 30:
            return f
        raise_window(w)
        # A quarter across, not the middle where the measured drags press, so
        # the measured press is never at the point this one let go.
        grab = (f[0] + f[2] / 4, f[1] + GRAB_Y)
        to = (grab[0] + centre[0] - now[0], grab[1] + centre[1] - now[1])
        check_press_point(w, grab)
        release_latched_modifiers()
        run([MTOOL, "drag", str(round(grab[0])), str(round(grab[1])), str(round(to[0])), str(round(to[1])), "", "24"],
            timeout=30)
        time.sleep(1.5)
    w, f = float_frame(label)
    if abs(f[0] + f[2] / 2 - centre[0]) > 60 or abs(f[1] + f[3] / 2 - centre[1]) > 60:
        raise HarnessError(f"could not place float {label} at {centre} (it is at {f})")
    return f


FOCUS_FALLBACKS = []        # (label, what took) each time rift's focus did not


def is_main(w):
    """Whether `w` is the window rift's focused-window commands act on: its
    main-window tracker's (`is_focused` in a window query). A toggle acts on
    that window, not on the one last named by `window focus`."""
    for x in query("windows", "--space-id", str(w.space)) or []:
        if (x.get("id") or {}).get("idx") == w.idx and (x.get("id") or {}).get("pid") == w.pid:
            return bool(x.get("is_focused"))
    found = my_windows(Displays()).get(w.label)
    return bool(found and found.raw.get("is_focused"))


def visible_title_point(w):
    """A point on `w`'s title bar that no other window covers, front to back
    as the window server stacks them."""
    f = live_frames().get(w.wsid) or w.frame
    for frac in (0.3, 0.45, 0.6, 0.2, 0.75, 0.85, 0.12):
        p = (f[0] + frac * f[2], f[1] + GRAB_Y)
        top = window_at(p)
        if top is not None and top["number"] == w.wsid:
            return p
    return None


def bring_to_front(w, tries=3):
    """Make `w` the window in front, and check that it is. rift's `window
    focus` first; when the app keeps another window in front (seen after a
    drop across displays: the command was taken and nothing changed), a
    click on an uncovered part of the title bar, as a hand would. Every such
    fallback is recorded."""
    for attempt in range(tries):
        focus(w)
        deadline = time.time() + 1.5
        while time.time() < deadline:
            time.sleep(0.25)
            if is_main(w):
                return True
        p = visible_title_point(w)
        if p is not None:
            release_latched_modifiers()
            run([MTOOL, "click", str(round(p[0])), str(round(p[1]))])
            deadline = time.time() + 1.5
            while time.time() < deadline:
                time.sleep(0.25)
                if is_main(w):
                    FOCUS_FALLBACKS.append((w.label, "title-bar click"))
                    return True
    FOCUS_FALLBACKS.append((w.label, "nothing"))
    return False


def release_latched_modifiers():
    import cgwin
    return cgwin.release_modifiers()


def raise_window(w):
    """Bring `w` to the front before pressing on it. A press goes to whatever is
    front-most at the point (and mouse_follows_focus moves the pointer after a
    focus, which the drag's first move overrides)."""
    if not bring_to_front(w):
        raise HarnessError(f"could not bring {w.label} in front to press on it")
    time.sleep(0.2)


def check_press_point(w, point):
    top = window_at(point)
    if top is None or top["number"] != w.wsid:
        raise_window(w)
        top = window_at(point)
    if top is None or top["number"] != w.wsid:
        who = f"{top['owner']} #{top['number']}" if top else "nothing"
        raise HarnessError(f"the press point {point} over {w.label} is covered by {who}")


# ------------------------------------------------------------------ gestures

def title_point(frame, at=0.3):
    """Inside the title bar: past the traffic lights, clear of a centred title
    and more than edge_grab_px from any tile boundary (edge_resize is on in
    this config, and a press within 8 px of an interior boundary would grab it)."""
    return (frame[0] + at * frame[2], frame[1] + GRAB_Y)


# Points inside a target, as fractions of its frame. Each zone gets two, and
# the drag's last leg runs between them, so the pointer keeps moving inside the
# final zone for a whole leg: a zone change is believed only after 150 ms in
# the new zone (`ZoneCandidate::DWELL`), and is evaluated only when the dragged
# window moves, so a pointer that merely arrived in a zone and stopped would
# drop with the zone it came through.
ZONES = {
    "middle": [(0.40, 0.40), (0.60, 0.60)],
    "left": [(0.10, 0.35), (0.06, 0.65)],
    "right": [(0.90, 0.35), (0.94, 0.65)],
    "up": [(0.35, 0.10), (0.65, 0.06)],
    "down": [(0.35, 0.90), (0.65, 0.94)],
    # Inside the centre box, left of centre: a swap from the same display, an
    # insert on the left from another (every point over a cross-display target
    # is an edge zone, `edge_direction`).
    "centre-left": [(0.40, 0.45), (0.42, 0.55)],
}


def zone(frame, name):
    x, y, w, h = frame
    return [(x + fx * w, y + fy * h) for fx, fy in ZONES[name]]


class Gesture:
    """One `mtool dragpath`: press at points[0], travel through the rest (each
    leg 30 steps, then a 500 ms pause), release at the last. Sampled while it
    runs: the pointer, every rift-owned window the window server has on screen
    (the drop overlay is one of those at level 25), and the dragged window's
    frame. `actions` fire at a waypoint: (index, delay_s, name, fn)."""

    def __init__(self, dragged, points, actions=(), tail=1.6):
        self.dragged, self.points, self.actions, self.tail = dragged, points, list(actions), tail
        self.samples, self.fired, self.arrived = [], {}, {}
        self.t_wall = None
        self.t_exit = None
        self.output = ""
        self.latched = None         # modifiers found latched before the drag (then released)

    def run(self, pid):
        import cgwin
        self.latched = cgwin.modifier_flags()
        left = cgwin.release_modifiers()
        if left:
            raise HarnessError(f"a modifier stays latched in the guest's synthetic input (flags {left:#x}); "
                               "every drag would carry it")
        args = [MTOOL, "dragpath"] + [str(int(round(v))) for p in self.points for v in p]
        self.t_wall = time.time()
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            self._sample(proc, pid, cgwin)
        finally:
            # Never leave a drag running into the next scenario's arrangement.
            if proc.poll() is None:
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self.output = (proc.stdout.read() or "").strip()
        unfired = [self.actions[i][2] for i in range(len(self.actions)) if i not in self.fired]
        if unfired:
            raise HarnessError(f"the drag never reached the waypoint for {unfired} (arrived {self.arrived})")
        return self

    def _sample(self, proc, pid, cgwin):
        nxt = 1
        while True:
            now = time.time() - self.t_wall
            listed = cgwin.windows()
            cur = cgwin.cursor()
            panels = [[w["number"], w["layer"], list(w["bounds"]), w["alpha"]]
                      for w in listed if w["pid"] == pid and w["on"]]
            dragged = next((list(w["bounds"]) for w in listed if w["number"] == self.dragged.wsid), None)
            self.samples.append([round(now, 3), list(cur) if cur else None, panels, dragged])
            if cur and nxt < len(self.points) and abs(cur[0] - self.points[nxt][0]) <= 4 \
                    and abs(cur[1] - self.points[nxt][1]) <= 4:
                self.arrived[nxt] = now
                nxt += 1
            for i, (index, delay, name, fn) in enumerate(self.actions):
                if i not in self.fired and index in self.arrived and now >= self.arrived[index] + delay \
                        and self.t_exit is None:
                    try:
                        answer = fn()
                    except Exception as exc:
                        answer = f"{type(exc).__name__}: {exc}"
                    self.fired[i] = [name, round(now, 3), answer]
            if self.t_exit is None and proc.poll() is not None:
                self.t_exit = now
            if self.t_exit is not None and now - self.t_exit > self.tail:
                break
            if now > 40:
                proc.kill()
                raise HarnessError("mtool did not finish a drag in 40 s")
            time.sleep(0.015)

    # The press follows the first move by 80 ms (mtool), plus the spawn.
    @property
    def t_press(self):
        return 0.1

    @property
    def t_release(self):
        return self.t_exit

    def moved(self):
        """Whether the dragged window followed the drag at all: the harness's
        own check that the press landed on a title bar."""
        frames = [s[3] for s in self.samples if s[3] and self.t_press <= s[0] <= self.t_release]
        if not frames:
            return False
        x0, y0 = frames[0][0], frames[0][1]
        return any(abs(f[0] - x0) + abs(f[1] - y0) > 30 for f in frames)


# ----------------------------------------------------------- flight recorder

ACT_RE = re.compile(r'^Act \{"ms":(\d+)')
OUT_RE = re.compile(r'^Out \{"ms":(\d+)')
EV_RE = re.compile(r'^Ev (\d+) (.{0,60})')


# Where each run's dump is kept, per group, so a failing gesture's
# recorder can be read after the run: the working dump is overwritten by
# the next group's.
FLIGHT_KEEP = "/tmp/drag-drop-flight-{}.txt"
FLIGHT_GROUPS = []


def flight(gestures):
    """The recorder's lines inside each gesture, from one dump taken after
    them. The ring's clock is milliseconds since rift started; the dump's
    header names the moment it was written, which ties that clock to this
    one (the CLI round trip, a few ms, is the error). Sliced by time, never
    by line index: the ring wraps (docs/tracing.md)."""
    t_call = time.time()
    cli("execute", "trace", "dump", FLIGHT, timeout=90)
    if FLIGHT_GROUPS:
        try:
            shutil.copy(FLIGHT, FLIGHT_KEEP.format("-".join(FLIGHT_GROUPS)))
        except OSError:
            pass
    try:
        fh = open(FLIGHT)
    except OSError:
        raise HarnessError("`trace dump` wrote nothing")
    with fh:
        head = fh.readline()
        if not head.startswith("Flight "):
            raise HarnessError(f"unexpected flight-recorder header {head[:80]!r}")
        dumped = json.loads(head[len("Flight "):])["dumped_at_ms"]
        windows = []
        for g in gestures:
            base = dumped - (t_call - g.t_wall) * 1000.0
            windows.append((base, base - 300, base + (g.t_release + g.tail) * 1000.0 + 600))
        lo = min(w[1] for w in windows)
        hi = max(w[2] for w in windows)
        found = [{"acts": [], "outs": [], "evs": {}, "mouse_ups": [], "modifier_moves": [], "base": w[0]}
                 for w in windows]
        for line in fh:
            if line.startswith("Act "):
                kind, m = "act", ACT_RE.match(line)
            elif line.startswith("Out "):
                kind, m = "out", OUT_RE.match(line)
            elif line.startswith("Ev "):
                kind, m = "ev", EV_RE.match(line)
            else:
                continue
            if m is None:
                continue
            ms = int(m.group(1))
            if ms < lo or ms > hi:
                continue
            for (base, start, end), bucket in zip(windows, found):
                if start <= ms <= end:
                    if kind == "act":
                        bucket["acts"].append(json.loads(line[4:]))
                    elif kind == "out":
                        bucket["outs"].append(json.loads(line[4:]))
                    else:
                        name = re.match(r'[{"]*([A-Za-z]+)', m.group(2))
                        name = name.group(1) if name else "?"
                        bucket["evs"][name] = bucket["evs"].get(name, 0) + 1
                        if name == "MouseUp":
                            bucket["mouse_ups"].append(ms)
                        elif name == "ModifierMouseDown":
                            # From 0.8.6-plus.1 a claimed press is this event,
                            # and a move it starts runs as a drag session with
                            # no `modifier_drag` act; the window it names is
                            # the one the tap took over.
                            try:
                                down = json.loads(line.split(" ", 2)[2])["ModifierMouseDown"]
                            except (ValueError, KeyError, IndexError, TypeError):
                                down = {}
                            if str(down.get("action")).lower() == "move":
                                bucket["modifier_moves"].append(down.get("window"))
    try:
        os.remove(FLIGHT)
    except OSError:
        pass
    return found


def act_summary(bucket, g, ws, ds):
    """What rift decided about one gesture, by label and display role."""
    by_idx = {w.idx: w.label for w in ws.values()}
    me = g.dragged.idx
    press_ms = bucket["base"] + g.t_press * 1000
    # The release on rift's own clock: the first MouseUp it handled after the
    # press. The harness only sees mtool exit, a sample or two late, and the
    # drop's own arrange writes land within milliseconds of the release --
    # judged by the harness's clock they would count as writes mid-drag.
    ups = sorted(ms for ms in bucket["mouse_ups"] if ms >= press_ms)
    release_ms = ups[0] if ups else bucket["base"] + g.t_release * 1000 - 200
    acts = bucket["acts"]
    drops, empty_drops = [], 0
    for a in acts:
        if a.get("kind") != "drop":
            continue
        d = a.get("detail") or {}
        if not d.get("session") and not d.get("pending_swap") and d.get("held") is None:
            empty_drops += 1
            continue
        sess = d.get("session")
        pend = d.get("pending_swap")
        drops.append({
            "pending": [by_idx.get(pend[0], "?"), by_idx.get(pend[1], "?")] if pend else None,
            "session": by_idx.get(sess[0], "?") if sess else None,
            "origin": ds.role_of_space(sess[1]) if sess else None,
            "final": ds.role_of_space(d.get("final_space")),
            "held": by_idx.get(d.get("held"), "?") if d.get("held") is not None else None,
            "passes": d.get("passes"),
        })
    fc = [a for a in acts if a.get("kind") == "frame_change" and (a.get("detail") or {}).get("wid") == me]
    taps = {}
    for a in acts:
        if a.get("kind") == "tap":
            d = a.get("detail") or []
            if len(d) >= 2 and d[1]:
                taps[d[0]] = taps.get(d[0], 0) + 1
    outs = [o for o in bucket["outs"] if o.get("idx") == me]
    kinds = {}
    for a in acts:
        kinds[a.get("kind")] = kinds.get(a.get("kind"), 0) + 1
    return {
        "drops": drops,
        "empty_drops": empty_drops,
        "frame_changes": len(fc),
        "branches": sorted({(a.get("detail") or {}).get("branch") for a in fc} - {None}),
        "held": any((a.get("detail") or {}).get("held") == me for a in fc),
        "writes_during_drag": sum(1 for o in outs if press_ms <= o["ms"] < release_ms),
        "writes_after_release": sum(1 for o in outs if o["ms"] > release_ms),
        "writes_to_others": sum(1 for o in bucket["outs"] if o.get("idx") != me and o.get("idx") in by_idx),
        "space_syncs": sum(1 for a in acts if a.get("kind") == "drag_space_sync"
                           and (a.get("detail") or [None])[0] == g.dragged.wsid),
        "silenced": any(a.get("kind") == "drag_silence" and (a.get("detail") or [None, None])[1] is True
                        and (a.get("detail") or [None])[0] == me for a in acts),
        # 0.5.10-plus.9 recorded every step of a taken-over drag as a
        # `modifier_drag` act; the merged build records the claimed press
        # instead (see the bucketing above). Either says the tap drove it.
        "modifier_drags": sum(1 for a in acts if a.get("kind") == "modifier_drag"
                              and (a.get("detail") or {}).get("wid") == me)
                          + sum(1 for wsid in bucket.get("modifier_moves", [])
                                if wsid is not None and wsid == g.dragged.wsid),
        "modifier_drag_actions": sorted({(a.get("detail") or {}).get("action") for a in acts
                                         if a.get("kind") == "modifier_drag"} - {None}),
        "tap_consumed": taps,
        "mouse_ups": bucket["evs"].get("MouseUp", 0),
        "release_on_rift_clock": bool(ups),
        "kinds": kinds,
    }


# ------------------------------------------------------------------ features

def overlay_features(g, ds):
    """The drop overlay as the window server shows it. The panel covers the
    target display's visible frame (one per display, created on first use) and
    the glass region is a view inside it, so CGWindowList shows which display
    and whether it is up -- with the order-in pop and the fade-out as a few
    samples of shrunken bounds and falling alpha -- but not the region drawn.
    Up means listed on screen at level 25 with alpha above zero."""
    on = []
    for t, cur, panels, dragged in g.samples:
        up = [p for p in panels if p[1] == OVERLAY_LEVEL and p[3] > 0.0]
        on.append((t, up))
    during = [(t, up) for t, up in on if g.t_press <= t <= g.t_release]
    seen_at = [t for t, up in during if up]
    feats = {"seen": bool(seen_at)}
    if seen_at:
        first, last = seen_at[0], seen_at[-1]
        blinks, was = 0, True
        for t, up in during:
            if first <= t <= last:
                if was and not up:
                    blinks += 1
                was = bool(up)
        # Which display: by the panel's centre, which the order-in pop and
        # the fade (scaled about the centre) leave where it is.
        bounds = [tuple(p[2]) for t, up in during for p in up]
        screens = sorted({ds.role_of_point((b[0] + b[2] / 2, b[1] + b[3] / 2)) or "neither" for b in bounds})
        modal = max(set(bounds), key=bounds.count)
        last_up = [p for t, up in during if up for p in up][-1]
        feats.update({
            "last_screen": ds.role_of_point((last_up[2][0] + last_up[2][2] / 2, last_up[2][1] + last_up[2][3] / 2)),
            "first_on_ms": round((first - g.t_press) * 1000),
            "gone_before_release": not on_at(on, g.t_release - 0.15) and last < g.t_release - 0.3,
            "blinks": blinks,
            "screens": screens,
            "fits_display": ds.role_of_rect(modal) is not None,
            "panels": len({p[0] for t, up in during for p in up}),
            "panel_numbers": sorted({p[0] for t, up in during for p in up}),
            "max_up": max(len(up) for t, up in during),
            "alpha_max": max(p[3] for t, up in during for p in up),
        })
    after = [(t, up) for t, up in on if t > g.t_release]
    gone = next((t for t, up in after if not up), None)
    feats["off_after_release_ms"] = round((gone - g.t_release) * 1000) if gone is not None else None
    feats["stranded"] = bool(after and after[-1][1])
    feats["back_after_release"] = any(up for t, up in after if gone is not None and t > gone)
    return feats


def on_at(on, t):
    best = None
    for ts, up in on:
        if ts <= t:
            best = up
    return bool(best)


def float_features(frame, ds, before=None, expected_centre=None):
    """Where a float rests, as shares of its area on each display; whether it
    lies wholly on one, straddles the seam, or followed the drag."""
    area = frame[2] * frame[3] or 1
    share = {role: round(overlap_area(frame, ds.frame(role)) / area, 2) for role in ("builtin", "probe")}
    inside = next((role for role, s in share.items() if s >= 0.98), None)
    out = {"share": share, "inside": inside,
           "straddles": all(s >= 0.02 for s in share.values())}
    if expected_centre is not None:
        c = (frame[0] + frame[2] / 2, frame[1] + frame[3] / 2)
        out["miss_px"] = round(max(abs(c[0] - expected_centre[0]), abs(c[1] - expected_centre[1])))
        out["followed"] = out["miss_px"] <= 40
    if inside is not None:
        f = ds.frame(inside)
        out["flush"] = sorted(side for side, gap in (
            ("left", frame[0] - f[0]), ("right", f[0] + f[2] - frame[0] - frame[2]),
            ("top", frame[1] - f[1]), ("bottom", f[1] + f[3] - frame[1] - frame[3])) if abs(gap) <= 3)
    return out


# ----------------------------------------------------------------- scenarios
#
# Every scenario starts from an arrangement (rebuilt when it is not already
# there), makes one drag -- or, for the overlay's recovery, two -- and is
# judged on what it left. Labels: A, B, C are the built-in display's tiles,
# tiled in that order, which bsp lays out as H[A,V[B,C]]: A the left half, B
# top right, C bottom right. P is the probe's tile or a float parked there; F
# a float. Displays are "builtin" (the main display, 2147 wide here) and
# "probe" (the virtual one at its left, x < 0).

PARKED = {"F": "probe", "P": "probe"}
TILED3 = {"builtin": ["A", "B", "C"], "floats": PARKED}
WITH_F = {"builtin": ["A", "B", "C"], "floats": {"F": "builtin", "P": "probe"}}
CROSS = {"builtin": ["A", "B", "C"], "probe": ["P"], "floats": {"F": "builtin"}}
CROSS_EMPTY = {"builtin": ["A", "B", "C"], "floats": {"F": "builtin", "P": "probe"}}
STACKED = {"builtin": ["A", "B", "C"], "floats": PARKED, "modes": {"builtin": "stack"}}
CROSS_STACK = {"builtin": ["A", "B", "C"], "probe": ["P"], "floats": {"F": "builtin"}, "modes": {"builtin": "stack"}}

SCENARIOS = []


def scenario(sid, group, covers, doc, spec, plan=None, body=None, **opts):
    SCENARIOS.append(dict(id=sid, group=group, covers=covers, doc=doc, spec=spec, plan=plan, body=body, **opts))


def slot(obs, label):
    for role, by_label in obs["slots"].items():
        if label in by_label:
            return by_label[label]
    raise HarnessError(f"{label} has no slot in any shown tree ({tree_texts(obs, 'raw')})")


def live(obs, label):
    w = obs["windows"].get(label)
    if w is None:
        raise HarnessError(f"window {label} is on no desktop")
    return obs["live"].get(w.wsid) or w.frame


def tile_drag(dragged, target, zone_name):
    def plan(obs):
        return {"dragged": dragged, "target": target,
                "points": [title_point(live(obs, dragged))] + zone(slot(obs, target), zone_name)}
    return plan


def path_plan(dragged, *legs, at=0.3):
    """A drag through named places: ("zone", target, name) inside a tile,
    ("slot", label) inside the dragged window's own slot, ("at", fn(obs))."""
    def plan(obs):
        pts = [title_point(live(obs, dragged), at)]
        target = None
        for leg in legs:
            if leg[0] == "zone":
                pts += zone(slot(obs, leg[1]), leg[2])
                target = target or leg[1]
            elif leg[0] == "slot":
                s = slot(obs, leg[1])
                pts += [(s[0] + 0.40 * s[2], s[1] + 0.45 * s[3]), (s[0] + 0.60 * s[2], s[1] + 0.55 * s[3])]
            elif leg[0] == "at":
                pts += leg[1](obs)
        return {"dragged": dragged, "target": target, "points": pts}
    return plan


# ---- tiles on one display

scenario("swap-middle", "tiled", ["DR-01", "DR-02", "DR-04", "UI-01", "UI-02"],
         "A dropped in the middle of B: the two swap; the overlay is up on the built-in from the "
         "moment the pointer is over B until the release, and gone after it.",
         TILED3, tile_drag("A", "B", "middle"), judge_blinks=True)
for side in ("left", "right", "up", "down"):
    scenario(f"insert-{side}", "tiled", ["DR-01", "DR-07", "UI-01"],
             f"C dropped in A's {side} triangle: bsp splits A and puts C on its {side}. The left one "
             "hangs C over the seam onto the probe while the pointer stays on the built-in (DR-07).",
             TILED3, tile_drag("C", "A", side), judge_blinks=True)
scenario("zone-change", "tiled", ["DR-06", "UI-01"],
         "B held over A's middle (a swap preview), then moved on into A's top triangle and kept moving "
         "there past the 150 ms dwell: the drop does what the preview last showed, an insert above A, "
         "and the overlay stays up across the change.",
         TILED3, path_plan("B", ("zone", "A", "middle"), ("zone", "A", "up")), judge_blinks=True)
scenario("gap-grace", "tiled", ["DR-06"],
         "A taken over B, then released in the 5 px gap between B and C: a gap belongs to the target "
         "the pointer came from (the 24 px grace band), so A and B still swap.",
         TILED3, path_plan("A", ("zone", "B", "middle"), ("at", lambda obs: _gap_points(obs))),
         judge_blinks=True)
scenario("own-slot", "tiled", ["DR-02", "DR-04", "UI-02"],
         "A carried around inside its own slot and let go: its own slot is never a target, so no "
         "overlay, no change, and A is arranged back into its tile.",
         TILED3, path_plan("A", ("slot", "A")))
scenario("retreat", "tiled", ["UI-02", "DR-04"],
         "A taken over B (overlay up), then back into its own slot and let go there: leaving the "
         "target clears the pending drop and the overlay; nothing changes and A goes back.",
         TILED3, path_plan("A", ("zone", "B", "middle"), ("slot", "A")))
scenario("empty-menubar", "tiled", ["DR-02", "DR-04", "UI-02"],
         "A taken over B, then up into the menu bar beyond the grace band and let go over nothing: "
         "no drop applies, nothing changes, A goes back to its tile.",
         TILED3, path_plan("A", ("zone", "B", "middle"), ("at", lambda obs: _menubar_points(obs))))
scenario("escape", "tiled", ["DR-04", "UI-02"],
         "Escape pressed while A is held over B's middle with the overlay up, then the drag goes on "
         "and is released over B. rift has no Escape handling of its own; this records what the "
         "window server and rift do with it.",
         TILED3, tile_drag("A", "B", "middle"),
         actions=[(1, 0.15, "escape", lambda: run([DTOOL, "key", "53"]).strip())])
scenario("onto-float", "tiled", ["DR-02", "DR-10"],
         "C dropped on a float F that lies over A's middle: a float is never a target, the tile "
         "under the pointer is, so C and A swap and F stays floating.",
         WITH_F, tile_drag("C", "A", "middle"),
         prepare=lambda obs: place_float("F", _centre(slot(obs, "A"))))
scenario("float-onto-tile", "tiled", ["DR-10", "UI-01"],
         "The float F carried onto B's middle: a float's drop rearranges nothing, so no overlay, no "
         "tree change, and F rests where it was let go.",
         WITH_F, path_plan("F", ("zone", "B", "middle"), at=0.35), floating=True,
         prepare=lambda obs: place_float("F", _centre(slot(obs, "A"))))
scenario("stack-member", "tiled", ["DR-03"],
         "The built-in desktop in the stack layout, the front member carried over the stack: members "
         "of one stack are never each other's targets, so no overlay and no change.",
         STACKED, lambda obs: _stack_plan(obs))

# ---- across the seam

scenario("cross-empty", "cross", ["DR-06", "DR-07", "DR-08"],
         "A carried onto the probe, whose desktop has nothing tiled, and let go there: A is tiled on "
         "the probe's desktop, alone, inside the probe (scripts/drag-across-displays.py).",
         CROSS_EMPTY, lambda obs: {"dragged": "A", "target": None,
                                   "points": [title_point(live(obs, "A"))] + _probe_points(obs)})
scenario("cross-insert", "cross", ["DR-06", "DR-08", "UI-01"],
         "A dropped in the left triangle of P, tiled on the probe: the overlay previews on the probe "
         "and the drop splits P with A on its left, filed under the probe's desktop.",
         CROSS, tile_drag("A", "P", "left"))
scenario("cross-middle", "cross", ["DR-06"],
         "B dropped just left of the middle of P on the probe: from another display there is no swap, "
         "the whole target is edge zones, so B is inserted on P's left rather than swapped.",
         CROSS, tile_drag("B", "P", "centre-left"))
scenario("cross-back", "cross", ["DR-06", "DR-07", "DR-08"],
         "P carried from the probe into A's top triangle on the built-in: P lands above A in the "
         "built-in's tree and the probe is left with nothing tiled.",
         CROSS, tile_drag("P", "A", "up"))
scenario("cross-onto-stack", "cross", ["DR-03", "DR-06"],
         "P carried from the probe onto the built-in desktop in the stack layout: every member is under "
         "the pointer at once. No catalogue claim; recorded for the merge to be held to.",
         CROSS_STACK, lambda obs: {"dragged": "P", "target": None,
                                   "points": [title_point(live(obs, "P"))] + zone(_stack_frame(obs), "middle")})

# ---- floats and the seam

def _float_at(fx, fy):
    def prepare(obs):
        f = obs["ds"].frame("builtin")
        place_float("F", (f[0] + fx * f[2], f[1] + fy * f[3]))
    return prepare


scenario("float-cross", "float", ["DR-10", "DR-11"],
         "The float F carried by its title bar onto the probe: it stays floating, its desktop follows "
         "the display under it, and it rests where it was let go. No overlay for a float.",
         CROSS, lambda obs: _float_plan(obs, lambda f, ds: _probe_points_for(ds)),
         floating=True, prepare=_float_at(0.62, 0.5))
scenario("float-straddle", "float", ["DR-10", "DR-11", "DR-12"],
         "F let go straddling the seam, the pointer 150 px onto the probe. A window-server drag may rest "
         "over the seam, clipped, so rift watches the drop and leaves it there; it is filed under the "
         "pointer's display (events/drag.rs, the seam watch).",
         CROSS, lambda obs: _float_plan(obs, lambda f, ds: [(-100, f[1] + GRAB_Y), (-150, f[1] + GRAB_Y + 20)]),
         floating=True, prepare=_float_at(0.30, 0.5))
scenario("takeover-straddle", "float", ["DR-12", "DR-13", "DR-24"],
         "The same straddling drop with mouse.takeover_float_drags on: rift consumes the drag and moves "
         "F itself, so the drop is a programmatic placement macOS relocates, and rift finishes it fully "
         "onto the pointer's display, flush to the seam.",
         CROSS, lambda obs: _float_plan(obs, lambda f, ds: [(-100, f[1] + GRAB_Y), (-150, f[1] + GRAB_Y + 20)]),
         floating=True, prepare=_float_at(0.30, 0.5), rift_drives=True,
         config={"settings.mouse.takeover_float_drags": True})
scenario("takeover-move", "float", ["DR-13", "DR-24"],
         "A plain drag of F's title bar within the built-in with the takeover on: rift moves F by the "
         "drag, the app never sees it, F stays floating.",
         CROSS, lambda obs: _float_plan(obs, lambda f, ds: [(f[0] + f[2] / 2 + 150, f[1] + GRAB_Y + 60),
                                                            (f[0] + f[2] / 2 + 300, f[1] + GRAB_Y + 120)]),
         floating=True, prepare=_float_at(0.35, 0.45), rift_drives=True,
         config={"settings.mouse.takeover_float_drags": True})

# ---- the overlay itself

scenario("overlay-disabled", "overlay", ["UI-01", "DR-01"],
         "ui.drop_overlay.enabled set false at run time, then A dropped in B's middle: no panel comes "
         "up, and the drop still swaps (the cursor decides when there was no preview).",
         TILED3, tile_drag("A", "B", "middle"), config={"settings.ui.drop_overlay.enabled": False})
scenario("overlay-rebuilt", "overlay", ["UI-03", "IC-11"],
         "A drag with the overlay up, then a run-time config set of ui.drop_overlay.follow_rate (any "
         "config change throws both overlay panels away), then a second drag: the overlay comes up "
         "again, in a new panel. follow_rate is put back after the second drag.",
         TILED3, body=lambda sc, env: _overlay_rebuilt(sc, env))
scenario("overlay-hidden", "overlay", ["UI-03"],
         "rift's panels taken off screen behind its back mid-drag (AppKit hides the app: every window "
         "ordered out), the pointer moved on into another zone, the app unhidden, the drop made; then a "
         "fresh drag, whose overlay must come up as usual. On the 0.5.10 guest AppKit refuses to hide "
         "rift (an accessory app), so `phase.hide_sent` records that the order-out could not be made.",
         TILED3, body=lambda sc, env: _overlay_hidden(sc, env))


# ---- frames moved behind rift's back (no pointer, no display change)

RELOCATE = {"builtin": ["A", "B", "H"], "floats": {"C": "probe", "F": "probe", "P": "probe"}}

scenario("relocate-whole", "relocate", ["DC-44"],
         "H, tiled bottom right, sets its own frame 150 px right and 40 down at hopapp's natural 640x420, "
         "with the button up and no rift write behind it: what macOS does to a remembered window as a "
         "display arrives (cascaded, at its own size). A frame moved as a whole is not a resize, so no "
         "split moves. No display change follows, so no arrange is owed and H is left where it went.",
         RELOCATE, body=lambda sc, env: _relocate(sc, env, lambda f, ds: (f[0] + 150, f[1] + 40, 640, 420)),
         prepare_env=lambda env: _start_hopapp(env), unsettled_ok=True)
scenario("relocate-offscreen", "relocate", ["DC-44", "DC-45"],
         "H moves itself past the right edge of every display. Moved off its screens, the frame is not "
         "a resize; and while the window server still lists H on its desktop, the frame alone does not "
         "move it to another desktop's tree.",
         RELOCATE, body=lambda sc, env: _relocate(sc, env, lambda f, ds: (
             ds.frame("builtin")[0] + ds.frame("builtin")[2] + 200, f[1], 640, 420)),
         prepare_env=lambda env: _start_hopapp(env), unsettled_ok=True)


scenario("relocate-one-edge", "relocate", ["DC-44"],
         "The control: H narrows itself by 160 px from its right edge, left edge fixed. One edge moved is "
         "a resize however it came about, so the split follows it -- which is what shows the two cases "
         "above are told apart, rather than nothing being read at all.",
         RELOCATE, body=lambda sc, env: _relocate(sc, env, lambda f, ds: (f[0], f[1], f[2] - 160, f[3])),
         prepare_env=lambda env: _start_hopapp(env), unsettled_ok=True)


def _start_hopapp(env):
    if "H" in my_windows(Displays()):
        return
    if not os.path.exists(HOPAPP):
        raise HarnessError(f"{HOPAPP} is not built in the guest")
    env.hopapp = subprocess.Popen([HOPAPP], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
    deadline = time.time() + 12
    while time.time() < deadline:
        time.sleep(0.5)
        if "H" in my_windows(Displays()):
            return
    raise HarnessError("hopapp's window never reached rift")


def _relocate(sc, env, to):
    """Move H by writing its frame through hopapp, then watch for three
    seconds: what the tiles do, what rift files H under, what it records."""
    start = observe()
    h = start["windows"].get("H")
    if h is None or not h.tiled:
        raise HarnessError("H is not tiled")
    before = live(start, "H")
    target = tuple(round(v) for v in to(before, start["ds"]))
    with open(HOP_FRAME, "w") as fh:
        fh.write(" ".join(str(v) for v in target) + "\n")
    t_wall = time.time()
    hop_pid = env.hopapp.pid if env.hopapp else None
    if hop_pid is None:
        out = run(["pgrep", "-x", "hopapp"]).split()
        hop_pid = int(out[0]) if out else None
    if hop_pid is None:
        raise HarnessError("no hopapp process to signal")
    os.kill(hop_pid, signal.SIGUSR1)     # hopapp sets its window to HOP_FRAME
    samples = []
    while time.time() - t_wall < 3.0:
        fr = live_frames()
        samples.append([round(time.time() - t_wall, 3), fr.get(h.wsid)])
        time.sleep(0.05)
    after = observe()
    g = _Pseudo(h, t_wall, samples)
    bucket = flight([g])[0]
    acts = bucket["acts"]
    moved_to = next((s[1] for s in samples if s[1] and not near(s[1], before, 4)), None)
    slots_before, slots_after = start["slots"].get("builtin", {}), after["slots"].get("builtin", {})
    split_moved = max((max(abs(a - b) for a, b in zip(slots_before[l], slots_after[l]))
                       for l in slots_before if l in slots_after), default=0)
    hw = after["windows"].get("H")
    end = after["live"].get(hw.wsid) if hw else None
    server = cgwin_spaces(hw.wsid) if hw else []
    golden = {
        "start": tree_texts(start, "canon"), "start_raw": tree_texts(start, "raw"),
        "after": tree_texts(after, "canon"), "after_raw": tree_texts(after, "raw"),
        "windows": {l: (f"{w.role}:{w.state}" if w else "gone") for l in LABELS + ["H"]
                    for w in [after["windows"].get(l)]},
        "dragged": {"label": "H", "display": hw.role if hw else None, "state": hw.state if hw else "gone",
                    "server_agrees": (hw.space in server) if (hw and server) else None,
                    "in_slot": near(end, slots_after.get("H"), TILE_TOLERANCE) if end and slots_after.get("H") else None},
        "relocation": {
            "took": moved_to is not None,
            "splits_held": split_moved <= 2,
            "ignored_as_relocation": any(a.get("kind") == "resize_ignored_relocation" for a in acts),
            "read_as_resize": any(a.get("kind") == "bsp_resize" for a in acts),
            "rift_wrote_to_it": any(o.get("idx") == h.idx for o in bucket["outs"]),
            "rests": "slot" if end and slots_after.get("H") and near(end, slots_after["H"], TILE_TOLERANCE)
                     else ("moved" if end and near(end, target, 12) else ("offscreen" if end is None else "elsewhere")),
        },
    }
    kinds = {}
    for a in acts:
        kinds[a.get("kind")] = kinds.get(a.get("kind"), 0) + 1
    detail = {"target": list(target), "before": list(before), "samples": compact([[t, None, [], f] for t, f in samples]),
              "split_moved_px": split_moved, "kinds": kinds,
              "acts": [a for a in acts if a.get("kind") in ("resize_ignored_relocation", "bsp_resize",
                                                            "layout_reassert", "frame_change")][:40]}
    return golden, detail, g


class _Pseudo:
    """Enough of a Gesture for flight() and judge(): a window, a clock, no drag."""

    def __init__(self, w, t_wall, samples):
        self.dragged, self.t_wall, self.samples = w, t_wall, samples
        self.t_release, self.tail, self.t_press = 0.0, 3.0, 0.0
        self.fired, self.output = {}, ""

    def moved(self):
        return True


def _centre(r):
    return (r[0] + r[2] / 2, r[1] + r[3] / 2)


def _gap_points(obs):
    b, c = slot(obs, "B"), slot(obs, "C")
    y = (b[1] + b[3] + c[1]) / 2
    x = b[0] + b[2] / 2
    return [(x - 40, y), (x + 40, y)]


def _menubar_points(obs):
    b = slot(obs, "B")
    return [(b[0] + b[2] / 2 - 60, 8), (b[0] + b[2] / 2 + 60, 8)]


def _probe_points_for(ds):
    f = ds.frame("probe")
    cx, cy = f[0] + f[2] / 2, f[1] + f[3] / 2
    return [(cx - 120, cy - 60), (cx + 120, cy + 60)]


def _probe_points(obs):
    return _probe_points_for(obs["ds"])


def _stack_frame(obs):
    frames = [slot(obs, l) for l in ("A", "B", "C")]
    return frames[0]


def _stack_plan(obs):
    # Every member has the stack's whole frame; A is raised to the front of it
    # (do_gesture focuses the dragged window and checks it is front-most at
    # the press), whatever an earlier focus left on top.
    f = _stack_frame(obs)
    return {"dragged": "A", "target": None, "points": [title_point(f)] + zone(f, "middle")}


def _float_plan(obs, legs):
    # A third of the way across the title bar: clear of the centred document
    # title, which a Command-click turns into a path menu (see
    # release_modifiers in cgwin.py).
    f = live(obs, "F")
    press = (f[0] + 0.35 * f[2], f[1] + GRAB_Y)
    pts = [press] + legs(f, obs["ds"])
    end = pts[-1]
    expected = (f[0] + f[2] / 2 + end[0] - press[0], f[1] + f[3] / 2 + end[1] - press[1])
    return {"dragged": "F", "target": None, "points": pts, "expected_centre": expected}


# ------------------------------------------------------------------ running

class Env:
    def __init__(self):
        self.pid = None
        self.hopapp = None          # the hopapp process this run started
        self.config = {}            # DRAG_KEYS as found
        self.changed = {}           # key -> value to put back
        self.modes = {}             # role -> layout mode as found
        self.foreign_floated = []   # (role, label order) of foreign tiles floated at setup
        self.notes = []
        self.ds = None
        self.warned = 0
        self.snapshot = None        # display set, visible frames, Dock, at the start
        self.latched = None


def compact(samples):
    """Drop samples identical to the one before (apart from the clock)."""
    out, last = [], None
    for s in samples:
        key = json.dumps(s[1:])
        if key != last:
            out.append(s)
            last = key
    return out


def apply_config(env, changes):
    for path, value in changes.items():
        if path not in env.changed:
            env.changed[path] = env.config.get(path)
        if not config_set(path, value):
            raise HarnessError(f"config set {path} {json.dumps(value)} did not take")


def restore_config(env, keys=None):
    """Put back what the run changed. `config set` first; if any key still
    differs, `config reload` (the file was never touched by a run-time set)."""
    keys = list(env.changed) if keys is None else keys
    bad = []
    for path in keys:
        want = env.changed[path]
        if not config_set(path, want):
            bad.append(path)
    if bad:
        cli("execute", "config", "reload")
        time.sleep(1.0)
        cfg = config_get() or {}
        bad = [p for p in bad if dig(cfg, p) != env.changed[p]]
    for path in keys:
        if path not in bad:
            env.changed.pop(path, None)
    return bad


def judge(sc, golden, obs, g):
    """Invariants every drag is held to, today as after the merge. Each is a
    value the harness guards: a False fails the run."""
    ds, ws = obs["ds"], obs["windows"]
    v = {}
    v["all_windows_accounted"] = all(l in ws for l in LABELS)
    v["no_limbo"] = not any(w.state == "limbo" and w.space == ds.shown(w.role) for w in ws.values())
    if not sc.get("unsettled_ok"):
        v["tiles_settled"] = slot_error(obs) <= TILE_TOLERANCE
    on_display = True
    for w in ws.values():
        f = obs["live"].get(w.wsid)
        if w.tiled and f and ds.role_of_point(_centre(f)) != w.role:
            on_display = False
    if not sc.get("unsettled_ok"):
        v["tiles_on_their_display"] = on_display
    d = golden.get("dragged") or {}
    if d.get("server_agrees") is not None:
        v["filed_where_the_server_shows_it"] = d["server_agrees"]
    ov = golden.get("overlay") or {}
    if "overlay" in golden:
        v["overlay_not_stranded"] = not ov.get("stranded") and not ov.get("back_after_release")
    if sc.get("judge_blinks") and ov.get("seen"):
        v["overlay_steady"] = ov.get("blinks") == 0
    acts = golden.get("acts") or {}
    if not sc.get("rift_drives") and "wrote_during_drag" in acts:
        v["no_write_while_dragging"] = not acts["wrote_during_drag"]
    if sc.get("rift_drives"):
        v["rift_moved_the_window"] = g.moved()
    if sc.get("floating"):
        v["float_stayed_floating"] = d.get("state") == "floating"
    return v


def expectations():
    with open(EXPECTATIONS) as fh:
        doc = json.load(fh)
    return {k: v for k, v in doc.items() if not k.startswith("_")}


def evaluate(golden, spec):
    """The catalogue's claim about one scenario against what was recorded.
    Works on the golden alone, so --selftest can run it offline."""
    out = {}
    if "tree" in spec:
        want = oracle(spec["tree"], golden["start"])
        if want is not None:
            out["tree"] = want == golden["after"]
    ov, d, fl, acts = (golden.get(k) or {} for k in ("overlay", "dragged", "float", "acts"))
    for key, want in (spec.get("overlay") or {}).items():
        if key == "screen":
            # The display the overlay was on when the drop was made; a drag
            # that crosses another target on its way passes others first.
            out["overlay.screen"] = ov.get("seen") is True and ov.get("last_screen") == want
        else:
            out[f"overlay.{key}"] = ov.get(key) == want
    for key, want in (spec.get("dragged") or {}).items():
        out[f"dragged.{key}"] = d.get(key) == want
    for key, want in (spec.get("float") or {}).items():
        if key == "flush":
            out["float.flush"] = want in (fl.get("flush") or [])
        else:
            out[f"float.{key}"] = fl.get(key) == want
    for key, want in (spec.get("acts") or {}).items():
        out[f"acts.{key}"] = acts.get(key) == want
    for key, want in (spec.get("phase") or {}).items():
        out[f"phase.{key}"] = (golden.get("phase") or {}).get(key) == want
    for key, want in (spec.get("relocation") or {}).items():
        out[f"relocation.{key}"] = (golden.get("relocation") or {}).get(key) == want
    return out


def gesture_golden(sc, env, start, plan, g, after, bucket):
    ds = after["ds"]
    dragged = after["windows"].get(plan["dragged"])
    golden = {
        "start": tree_texts(start, "canon"), "start_raw": tree_texts(start, "raw"),
        "after": tree_texts(after, "canon"), "after_raw": tree_texts(after, "raw"),
        "windows": {l: (f"{w.role}:{w.state}" if w else "gone") for l in LABELS + (["H"] if "H" in after["windows"] else [])
                    for w in [after["windows"].get(l)]},
    }
    if dragged is not None:
        server = [s for s in cgwin_spaces(dragged.wsid)]
        live_f = after["live"].get(dragged.wsid)
        in_slot = None
        for role, by_label in after["slots"].items():
            if dragged.label in by_label and live_f:
                in_slot = near(live_f, by_label[dragged.label], TILE_TOLERANCE)
        golden["dragged"] = {"label": dragged.label, "display": dragged.role, "state": dragged.state,
                             "server_agrees": (dragged.space in server) if server else None,
                             "in_slot": in_slot}
    else:
        golden["dragged"] = {"label": plan["dragged"], "display": None, "state": "gone"}
    golden["overlay"] = overlay_features(g, ds)
    if sc.get("floating") and dragged is not None:
        f = after["live"].get(dragged.wsid) or dragged.frame
        golden["float"] = float_features(f, ds, expected_centre=plan.get("expected_centre"))
    acts = act_summary(bucket, g, after["windows"], ds)
    golden["acts"] = {
        "drops": [{k: d[k] for k in ("pending", "session", "origin", "final")} for d in acts["drops"]],
        "empty_drops": acts["empty_drops"],
        "held": acts["held"],
        "frame_changes_seen": acts["frame_changes"] > 0,
        "wrote_during_drag": acts["writes_during_drag"] > 0,
        "wrote_after_release": acts["writes_after_release"] > 0,
        "space_sync": acts["space_syncs"] > 0,
        "silenced": acts["silenced"],
        "modifier_drag": acts["modifier_drags"] > 0,
        "tap_consumed": sorted(acts["tap_consumed"]),
    }
    detail = {"points": [[round(x), round(y)] for x, y in plan["points"]], "samples": compact(g.samples),
              "t_release": round(g.t_release, 3), "fired": list(g.fired.values()), "mtool": g.output,
              "latched_before": g.latched,
              "acts": {k: acts[k] for k in ("frame_changes", "branches", "writes_during_drag",
                                            "writes_after_release", "writes_to_others", "space_syncs",
                                            "modifier_drags", "modifier_drag_actions", "tap_consumed",
                                            "mouse_ups", "release_on_rift_clock", "kinds")},
              "drops": acts["drops"],
              "frames": {l: obs_frame(after, l) for l in LABELS}}
    return golden, detail


def cgwin_spaces(wsid):
    import cgwin
    try:
        return cgwin.window_spaces(wsid) if wsid is not None else []
    except Exception:
        return []


def obs_frame(obs, label):
    w = obs["windows"].get(label)
    return list(obs["live"].get(w.wsid) or w.frame) if w else None


def do_gesture(sc, env, plan, start):
    w = start["windows"].get(plan["dragged"])
    if w is None:
        raise HarnessError(f"window {plan['dragged']} is on no desktop")
    if not plan.get("no_raise"):
        raise_window(w)
    check_press_point(w, plan["points"][0])
    g = Gesture(w, plan["points"], sc.get("actions", []) + plan.get("actions", [])).run(env.pid)
    if not sc.get("rift_drives") and not g.moved():
        raise HarnessError("the dragged window never moved: the press did not take its title bar",
                           detail={"points": [[round(x), round(y)] for x, y in plan["points"]],
                                   "samples": compact(g.samples), "latched": g.latched, "mtool": g.output,
                                   "front_at_press": (window_at(plan["points"][0]) or {}).get("owner")})
    after = wait_settled(timeout=5.0, minimum=2.2 if sc.get("floating") else 1.2)
    return g, after


def generic_body(sc, env):
    if sc.get("prepare"):
        sc["prepare"](observe())
    start = observe()
    plan = sc["plan"](start)
    if sc.get("floating") and "expected_centre" not in plan:
        # Where a followed float rests: its centre carried by the drag, the
        # press to the release.
        f = live(start, plan["dragged"])
        (x0, y0), (x1, y1) = plan["points"][0], plan["points"][-1]
        plan["expected_centre"] = (f[0] + f[2] / 2 + x1 - x0, f[1] + f[3] / 2 + y1 - y0)
    g, after = do_gesture(sc, env, plan, start)
    bucket = flight([g])[0]
    return gesture_golden(sc, env, start, plan, g, after, bucket) + (g,)


def _overlay_rebuilt(sc, env):
    first_start = observe()
    plan1 = tile_drag("A", "B", "middle")(first_start)
    g1, mid = do_gesture(sc, env, plan1, first_start)
    first = overlay_features(g1, mid["ds"])
    # A real change, a hundredth of the follow rate, so that the reload cannot
    # be skipped as a no-op; put back straight after the second drag.
    key = "settings.ui.drop_overlay.follow_rate"
    was = env.config.get(key)
    apply_config(env, {key: round((was if isinstance(was, (int, float)) else 0.35) + 0.01, 3)})
    time.sleep(0.5)
    try:
        plan2 = tile_drag("B", "A", "middle")(mid)
        g2, after = do_gesture(sc, env, plan2, mid)
    finally:
        bad = restore_config(env, [key])
        if bad:
            raise HarnessError(f"could not put back {bad}")
    bucket = flight([g2])[0]
    golden, detail = gesture_golden(sc, env, mid, plan2, g2, after, bucket)
    golden["phase"] = {"first_seen": first.get("seen"),
                       "new_panel": bool(first.get("panel_numbers")) and bool(golden["overlay"].get("panel_numbers"))
                       and not set(first["panel_numbers"]) & set(golden["overlay"]["panel_numbers"])}
    detail["first"] = {"overlay": first, "samples": compact(g1.samples)}
    return golden, detail, g2


def _overlay_hidden(sc, env):
    import cgwin
    warned_before = _warn_count()
    start = observe()
    b = slot(start, "B")
    points = [title_point(live(start, "A"))] + zone(b, "middle") + zone(b, "up")
    seen = {}

    def hide():
        seen["hide_sent"] = cgwin.set_app_hidden(env.pid, True)
        return seen["hide_sent"]

    def unhide():
        seen["hidden_while_held"] = cgwin.app_hidden(env.pid)
        return cgwin.set_app_hidden(env.pid, False)

    plan = {"dragged": "A", "target": "B", "points": points,
            "actions": [(1, 0.3, "hide", hide), (4, 0.2, "unhide", unhide)]}
    try:
        g, mid = do_gesture(sc, env, plan, start)
    finally:
        if cgwin.app_hidden(env.pid):
            cgwin.set_app_hidden(env.pid, False)
            time.sleep(0.5)
    hidden_feats = overlay_features(g, mid["ds"])
    t_hide = next((f[1] for f in g.fired.values() if f[0] == "hide"), None)
    t_unhide = next((f[1] for f in g.fired.values() if f[0] == "unhide"), None)

    def up_between(a, b):
        return [s for s in g.samples if a <= s[0] <= b
                and any(p[1] == OVERLAY_LEVEL and p[3] > 0 for p in s[2])]
    phase = {
        "hide_sent": bool(seen.get("hide_sent")),
        "hidden_while_held": bool(seen.get("hidden_while_held")),
        "up_before_hide": bool(t_hide and up_between(0, t_hide)),
        # The first sample a quarter second after the hide: AppKit has ordered
        # the panel out by then if it is going to.
        "off_while_hidden": bool(t_hide and t_unhide and any(
            not any(p[1] == OVERLAY_LEVEL and p[3] > 0 for p in s[2])
            for s in g.samples if t_hide + 0.25 <= s[0] <= t_unhide)),
        "up_again_before_unhide": bool(t_hide and t_unhide and up_between(t_hide + 0.6, t_unhide)),
        "up_after_unhide": bool(t_unhide and up_between(t_unhide + 0.1, g.t_release)),
        "warned": _warn_count() - warned_before,
    }
    first_tree = {"start": tree_texts(start, "canon"), "after": tree_texts(mid, "canon")}
    # The guarantee: a fresh drag after all that shows the overlay as usual.
    plan2 = tile_drag("C", _left_tile(mid), "middle")(mid)
    g2, after = do_gesture(sc, env, plan2, mid)
    bucket = flight([g2])[0]
    golden, detail = gesture_golden(sc, env, mid, plan2, g2, after, bucket)
    phase["first_drop_tree"] = first_tree["after"]
    golden["phase"] = phase
    golden["first_start"] = first_tree["start"]
    detail["first"] = {"overlay": hidden_feats, "samples": compact(g.samples), "fired": list(g.fired.values())}
    return golden, detail, g2


def _left_tile(obs):
    by_label = obs["slots"].get("builtin", {})
    return min((l for l in by_label if l != "C"), key=lambda l: (by_label[l][0], by_label[l][1]))


def _warn_count():
    try:
        with open(RIFT_LOG, errors="replace") as fh:
            return sum(1 for line in fh if "taken off screen behind our back" in line)
    except OSError:
        return 0


def run_scenario(sc, env, specs):
    t0 = time.time()
    rec = {"group": sc["group"], "covers": sc["covers"], "doc": sc["doc"], "status": "ok"}
    try:
        if sc.get("prepare_env"):
            sc["prepare_env"](env)
        try:
            rebuilt = arrange(sc["spec"])
        except HarnessError as exc:
            # One scenario's leftovers must not take every later one down
            # with it: close the test windows, open them afresh, try again.
            rec["recovered_from"] = str(exc)
            reopen_windows(env)
            if sc.get("prepare_env"):
                sc["prepare_env"](env)
            rebuilt = arrange(sc["spec"])
        if sc.get("config"):
            apply_config(env, sc["config"])
        try:
            body = sc["body"] or generic_body
            golden, detail, last = body(sc, env)
        finally:
            if sc.get("config"):
                bad = restore_config(env, list(sc["config"]))
                if bad:
                    raise HarnessError(f"could not put back {bad}")
        after = observe()
        detail["rebuilt"] = rebuilt
        golden["verdicts"] = judge(sc, golden, after, last)
        spec = specs.get(sc["id"])
        if spec:
            golden["expect"] = evaluate(golden, spec)
        rec["golden"], rec["detail"] = golden, detail
    except (HarnessError, EnvironmentError_) as exc:
        rec["status"], rec["error"] = "error", str(exc)
        if getattr(exc, "detail", None):
            rec["detail"] = exc.detail
    except Exception as exc:
        rec["status"], rec["error"] = "error", f"{type(exc).__name__}: {exc}"
        rec["traceback"] = traceback.format_exc()[-2000:]
    rec["elapsed_s"] = round(time.time() - t0, 1)
    if FOCUS_FALLBACKS:
        rec["focus_fallbacks"] = list(FOCUS_FALLBACKS)
        del FOCUS_FALLBACKS[:]
    return rec


# ---------------------------------------------------------- setup, teardown

def display_set():
    """Every display's full bounds as the window server has them (`dtool
    list`), by role: the main one is the built-in."""
    out = {}
    for line in run([DTOOL, "list"]).splitlines():
        m = re.match(r"(\d+) (\d+)x(\d+)@(-?\d+),(-?\d+) main=(\d)", line.strip())
        if m:
            role = "builtin" if m.group(6) == "1" else "probe"
            out[role] = [int(m.group(4)), int(m.group(5)), int(m.group(2)), int(m.group(3))]
    return out


def dock_state(ds):
    """Where the Dock is: its edge and auto-hide from its defaults, and which
    display its window covers. Other harnesses move it between runs, and it is
    what makes a display's visible frame smaller than the display."""
    import cgwin
    def read(key):
        return run(["defaults", "read", "com.apple.dock", key]).strip() or None
    on = [w for w in cgwin.windows(on_screen_only=True) if w["owner"] == "Dock" and w["layer"] == 20]
    return {"orientation": read("orientation") or "bottom", "autohide": read("autohide") in ("1", "true"),
            "displays": sorted({ds.role_of_point(_centre(w["bounds"])) or "neither" for w in on})}


def environment_snapshot(ds):
    full = display_set()
    sides = {}
    if "builtin" in full and "probe" in full:
        b, p = full["builtin"], full["probe"]
        sides["probe"] = ("left" if p[0] + p[2] <= b[0] else "right" if p[0] >= b[0] + b[2]
                          else "above" if p[1] + p[3] <= b[1] else "below")
    return {"display_set": {r: v[2:] for r, v in full.items()}, "arrangement": sides,
            "visible": {r: list(ds.frame(r)) for r in ("builtin", "probe")}, "dock": dock_state(ds)}


def setup(env):
    version = run([RIFT, "--version"]).strip()
    env.pid = rift_pid()
    log(f"drag-drop: {version} (pid {env.pid}), rift-cli {run([CLI, '--version']).strip()}")
    if env.pid is None:
        raise EnvironmentError_("rift is not running in the guest")
    ds = Displays()
    env.ds = ds
    for role in ("builtin", "probe"):
        if ds.shown(role) is None:
            raise EnvironmentError_(f"the {role} display shows no desktop (native fullscreen?); "
                                    "see docs/vm-harness.md, 'False failures'")
    log(f"  displays: builtin {ds.frame('builtin')}, probe {ds.frame('probe')}")
    env.snapshot = environment_snapshot(ds)
    log(f"  display set {env.snapshot['display_set']} (probe {env.snapshot['arrangement'].get('probe')}), "
        f"dock {env.snapshot['dock']}")
    import cgwin
    env.latched = cgwin.modifier_flags()
    if env.latched:
        left = cgwin.release_modifiers()
        env.notes.append(f"found modifiers {env.latched:#x} latched in the synthetic input state; released"
                         + (f", but {left:#x} stayed" if left else ""))
    cfg = config_get()
    if cfg is None:
        raise EnvironmentError_("`config get` answered nothing")
    env.config = {k: dig(cfg, k) for k in DRAG_KEYS}
    if env.config.get("settings.ui.drop_overlay.enabled") is not True:
        env.notes.append("drop overlay disabled in the running config")
    for role in ("builtin", "probe"):
        lay = query("layout", "--space-id", str(ds.shown(role))) or {}
        env.modes[role] = lay.get("mode")
    # Whatever an earlier run left tiled on a shown desktop would be a leaf in
    # every tree here. Floated for the run and tiled again after it.
    for w in foreign_windows(ds):
        if w.tiled and w.space == ds.shown(w.role):
            if not bring_to_front(w, tries=2):
                raise EnvironmentError_(f"could not bring a foreign tiled window ({w.raw.get('app_name')} "
                                        f"{w.raw.get('title')!r}) in front to float it for the run")
            execute("window", "toggle-float")
            time.sleep(0.6)
            env.foreign_floated.append((w.pid, w.idx, w.wsid, w.role))
    if env.foreign_floated:
        env.notes.append(f"floated {len(env.foreign_floated)} foreign tiled window(s) for the run")
    open_my_windows()


def build_ddapp():
    """Compile ddapp.m into the guest's bin once per change to the source; a
    binary of that name without this harness's stamp is left alone."""
    import hashlib
    here = os.path.dirname(os.path.abspath(__file__))
    src = next((p for p in (os.path.join(here, "ddapp.m"), os.path.join(here, "drag-drop", "ddapp.m"))
                if os.path.exists(p)), None)
    if src is None:
        raise EnvironmentError_("ddapp.m was not pushed with the harness")
    with open(src, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    stamp = DDAPP + ".sha256"
    if os.path.exists(DDAPP):
        try:
            with open(stamp) as fh:
                if fh.read().strip() == digest:
                    return
        except OSError:
            raise EnvironmentError_(f"{DDAPP} exists without {stamp}: not this harness's, left alone")
    out = subprocess.run(["clang", "-fobjc-arc", "-framework", "Cocoa", "-o", DDAPP, src],
                         capture_output=True, text=True, timeout=180)
    if out.returncode != 0:
        raise EnvironmentError_(f"ddapp did not build: {out.stderr.strip()[-300:]}")
    with open(stamp, "w") as fh:
        fh.write(digest + "\n")


def open_my_windows():
    build_ddapp()
    if len(my_windows(Displays())) < len(LABELS):
        import shutil
        shutil.rmtree(DDAPP_DIR, ignore_errors=True)
        os.makedirs(DDAPP_DIR)
        for label in LABELS:
            if label in DDAPP_PROCS and DDAPP_PROCS[label].poll() is None:
                continue
            # A child of this process: it quits when its parent goes, so a run
            # that dies leaves no test window behind.
            DDAPP_PROCS[label] = subprocess.Popen(
                [DDAPP, DDAPP_DIR, f"dd-{label}", f"DD-{label}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.3)
    deadline = time.time() + 20
    while time.time() < deadline and len(my_windows(Displays())) < len(LABELS):
        time.sleep(0.5)
    ws = my_windows(Displays())
    if len(ws) < len(LABELS):
        raise EnvironmentError_(f"only {sorted(ws)} of the test windows appeared")
    for label, w in sorted(ws.items()):
        if w.tiled:
            set_tiled(label, False)


def reopen_windows(env):
    """Close every test window and open them again, floating, with no cached
    arrangement: the recovery when an arrangement cannot be built."""
    left = close_my_windows()
    if left:
        raise HarnessError(f"could not close {left} to start over")
    if env.hopapp is not None:
        env.hopapp.terminate()
        env.hopapp = None
    SHAPES.clear()
    for role in ("builtin", "probe"):
        ds = Displays()
        lay = query("layout", "--space-id", str(ds.shown(role))) or {}
        env.notes.append(f"reopened the test windows ({role} desktop was {lay.get('mode')})")
    open_my_windows()


def close_my_windows():
    # The harness's own processes first: each holds one test window, and
    # quitting it is the close that cannot land on anybody else's window.
    for label, proc in list(DDAPP_PROCS.items()):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
        DDAPP_PROCS.pop(label, None)
    if DDAPP_PROCS == {} and my_windows(Displays()):
        time.sleep(1.5)
    for _ in range(3):
        ws = my_windows(Displays())
        if not ws:
            return []
        for w in ws.values():
            # Cmd-W closes whatever is in front: never send it unless the
            # window in front is this one.
            if bring_to_front(w, tries=2):
                run([DTOOL, "key", "13", "cmd"])
                # The key was posted with Command set, which latches it.
                release_latched_modifiers()
                time.sleep(0.5)
        time.sleep(1.0)
    return sorted(my_windows(Displays()))


def teardown(env):
    """Put the guest back as the run found it, after every verdict. Returns
    what could not be put back; empty when all of it was."""
    import cgwin
    problems = []
    if env.pid and cgwin.app_hidden(env.pid):
        cgwin.set_app_hidden(env.pid, False)
        time.sleep(0.5)
        if cgwin.app_hidden(env.pid):
            problems.append("rift is still hidden")
    if env.changed:
        bad = restore_config(env)
        if bad:
            problems.append(f"config not restored: {bad}")
    cfg = config_get() or {}
    drift = [k for k in DRAG_KEYS if dig(cfg, k) != env.config.get(k)]
    if drift:
        problems.append(f"config differs from the start: {drift}")
    try:
        ds = Displays()
        for role, mode in env.modes.items():
            lay = query("layout", "--space-id", str(ds.shown(role))) or {}
            if mode and lay.get("mode") not in (None, mode):
                try:
                    set_mode(role, mode)
                except HarnessError as exc:
                    problems.append(f"{role} layout mode: {exc}")
    except EnvironmentError_ as exc:
        problems.append(str(exc))
    left = close_my_windows()
    if env.hopapp is not None:
        env.hopapp.terminate()
        try:
            env.hopapp.wait(timeout=5)
        except subprocess.TimeoutExpired:
            env.hopapp.kill()
        time.sleep(1.0)
        left = sorted(my_windows(Displays()))
    if left:
        problems.append(f"test windows still open: {left}")
    for pid, idx, wsid, role in env.foreign_floated:
        found = next((x for x in foreign_windows(Displays()) if x.pid == pid and x.idx == idx), None)
        if found is None or found.tiled:
            continue
        if bring_to_front(found, tries=2):
            execute("window", "toggle-float")
            time.sleep(0.6)
        else:
            problems.append(f"could not tile a foreign window ({pid}:{idx}) again")
    now = rift_pid()
    if now is None:
        problems.append("rift is not running any more: RIFT DIED DURING THE RUN")
    elif env.pid is not None and now != env.pid:
        problems.append(f"rift restarted during the run (pid {env.pid} -> {now}): RIFT DIED DURING THE RUN")
    left = release_latched_modifiers()
    if left:
        problems.append(f"modifiers {left:#x} left latched in the synthetic input state")
    try:
        ds = Displays()
        if any(ds.shown(r) is None for r in ("builtin", "probe")):
            problems.append("a display shows no desktop")
    except EnvironmentError_ as exc:
        problems.append(str(exc))
    return problems


def record(groups):
    env = Env()
    started = time.time()
    specs = expectations()
    chosen = [sc for sc in SCENARIOS if sc["group"] in groups]
    scenarios, problems = {}, []
    try:
        setup(env)
        for sc in chosen:
            if time.time() - started > BUDGET_S:
                scenarios[sc["id"]] = {"group": sc["group"], "covers": sc["covers"], "doc": sc["doc"],
                                       "status": "skipped", "error": "out of the run's time budget"}
                continue
            rec = run_scenario(sc, env, specs)
            scenarios[sc["id"]] = rec
            log(summary_line(sc["id"], rec))
    except EnvironmentError_ as exc:
        problems.append(f"environment: {exc}")
    finally:
        try:
            problems += teardown(env)
        except Exception as exc:
            problems.append(f"teardown raised {type(exc).__name__}: {exc}")
    version = run([RIFT, "--version"]).strip().replace("rift ", "", 1)
    return {
        "harness": "drag-drop", "schema": SCHEMA, "rift_version": version,
        "groups": groups, "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_s": round(time.time() - started, 1),
        "environment": dict({"displays": env.ds.sizes() if env.ds else None, "config": env.config,
                             "modes": env.modes, "notes": env.notes, "rift_pid": env.pid},
                            **(env.snapshot or {})),
        "restore_problems": problems,
        "scenarios": scenarios,
    }


def summary_line(sid, rec):
    if rec["status"] != "ok":
        return f"  {sid:<18} {rec['status'].upper()}: {rec.get('error')}  ({rec.get('elapsed_s')}s)"
    g = rec["golden"]
    ov = g.get("overlay") or {}
    drops = g.get("acts", {}).get("drops") or []
    drop = ",".join(f"{d['pending'][0]}->{d['pending'][1]}" if d.get("pending") else f"{d.get('session')}:{d.get('final')}"
                    for d in drops) or "no drop"
    trees = "  ".join(f"{r} {g['start'][r]} -> {g['after'][r]}" for r in ("builtin", "probe")
                      if g["start"][r] != "-" or g["after"][r] != "-")
    over = f"overlay {'/'.join(ov.get('screens', []))}" if ov.get("seen") else "no overlay"
    line = f"  {sid:<18} ok  {trees}  {over}  {drop}  ({rec.get('elapsed_s')}s)"
    bad = [f"verdict {k}" for k, v in (g.get("verdicts") or {}).items() if v is False]
    bad += [f"expect {k}" for k, v in (g.get("expect") or {}).items() if v is False]
    if bad:
        line += "\n      FAILED: " + ", ".join(bad)
    return line


def failures_today(result):
    out = []
    for sid, rec in sorted(result["scenarios"].items()):
        if rec["status"] == "error":
            out.append(f"{sid}: error: {rec.get('error')}")
            continue
        g = rec.get("golden") or {}
        out += [f"{sid}: invariant {k} broken" for k, v in (g.get("verdicts") or {}).items() if v is False]
        out += [f"{sid}: catalogue expectation {k} not met" for k, v in (g.get("expect") or {}).items() if v is False]
    return out


# ---------------------------------------------------------------- comparing

def flatten(node, prefix=""):
    out = {}
    if isinstance(node, dict):
        for k, v in node.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else k))
    else:
        out[prefix] = node
    return out


TIMING_MS = 350     # overlay timings move with load; only a change past this is reported
SHARE = 0.10        # a float's share of a display
MISS_PX = 40


def classify(path, before, after):
    """Severity of one golden difference, or None when it is within tolerance."""
    head = path.split(".")[0]
    tail = path.split(".")[-1]
    if head in ("start", "start_raw", "after_raw", "first_start"):
        return REVIEW, "the trees' nesting or the arrangement built for the scenario changed"
    if head == "after":
        return REGRESSION, "the tree after the drop changed"
    if head == "windows":
        return REGRESSION, "a test window ended on another display or in another state"
    if head == "dragged":
        if tail == "label":
            return REVIEW, "the dragged window changed"
        return REGRESSION, "where the dropped window is filed, or its state, changed"
    if head == "overlay":
        if tail in ("first_on_ms", "off_after_release_ms"):
            if isinstance(before, (int, float)) and isinstance(after, (int, float)) \
                    and abs(before - after) <= TIMING_MS:
                return None
            return REVIEW, "the overlay's timing moved"
        if tail == "panel_numbers":
            return None
        if tail == "blinks":
            return (REGRESSION if before == 0 else REVIEW), "the overlay blinked during the drag"
        if tail in ("seen", "screens", "last_screen", "stranded", "back_after_release", "gone_before_release",
                    "fits_display"):
            return REGRESSION, "when or where the drop overlay shows changed"
        return REVIEW, "the overlay panel behaves differently"
    if head == "float":
        if path.startswith("float.share"):
            if isinstance(before, (int, float)) and isinstance(after, (int, float)) and abs(before - after) <= SHARE:
                return None
            return REVIEW, "a float's resting place moved"
        if tail == "miss_px":
            if isinstance(before, (int, float)) and isinstance(after, (int, float)) \
                    and abs(before - after) <= MISS_PX:
                return None
            return REVIEW, "a float's resting place moved"
        if tail in ("inside", "straddles", "followed"):
            return REGRESSION, "where a dropped float rests changed"
        return REVIEW, "a float's resting place moved"
    if head == "acts":
        if tail == "drops":
            return REGRESSION, "rift's drop decision (target, session, landing display) changed"
        if tail == "wrote_during_drag":
            return (REGRESSION if after else REVIEW), "rift writes a frame to the window being dragged"
        if tail == "modifier_drag":
            return (REGRESSION if before else REVIEW), "the float-drag takeover drives the move differently"
        return REVIEW, "the flight recorder tells a different story"
    if head in ("verdicts", "expect"):
        return (REGRESSION if before is True else REVIEW), (
            "an invariant" if head == "verdicts" else "a catalogue expectation") + " changed"
    if head == "relocation":
        if tail in ("splits_held", "read_as_resize"):
            return REGRESSION, "a frame moved behind rift's back is read differently"
        return REVIEW, "a frame moved behind rift's back is handled differently"
    if head == "phase":
        if tail == "new_panel" or tail == "first_seen":
            return (REGRESSION if before is True else REVIEW), "the overlay's rebuild changed"
        if tail == "warned":
            return REVIEW, "rift's log of an overlay taken down behind its back changed"
        return REVIEW, "the overlay's recovery runs differently"
    return REVIEW, "changed"


def compare(base, now):
    """Findings for every difference between two recordings of the same
    groups, or None when they cannot be compared at all."""
    eb, en = base.get("environment") or {}, now.get("environment") or {}
    if "display_set" in eb and "display_set" in en:
        if eb["display_set"] != en["display_set"] or eb.get("arrangement") != en.get("arrangement"):
            return None
    elif eb.get("displays") != en.get("displays"):
        return None
    findings = []
    # The goldens are relative to the visible frames, so a moved Dock is
    # compared through, and said.
    for key in ("visible", "dock"):
        if key in eb and key in en and eb[key] != en[key]:
            findings.append((REVIEW, "(environment)", key, eb[key], en[key],
                             "the Dock or the visible frames differ from the baseline's run"))
    for key in sorted(set(eb.get("config") or {}) | set(en.get("config") or {})):
        a, b = (eb.get("config") or {}).get(key), (en.get("config") or {}).get(key)
        if a != b:
            findings.append((REVIEW, "(config)", key, a, b, "the running config differs from the baseline's"))
    sb, sn = base.get("scenarios") or {}, now.get("scenarios") or {}
    for sid in sorted(set(sb) | set(sn)):
        b, n = sb.get(sid), sn.get(sid)
        if b is None:
            findings.append((REVIEW, sid, "status", None, n.get("status"), "a scenario the baseline has not got"))
            continue
        if n is None:
            findings.append((REVIEW, sid, "status", b.get("status"), None, "not run"))
            continue
        if b.get("status") != "ok" or n.get("status") != "ok":
            if b.get("status") != n.get("status"):
                sev = REGRESSION if b.get("status") == "ok" and n.get("status") == "error" else REVIEW
                findings.append((sev, sid, "status", b.get("status"), n.get("status"), n.get("error") or "status changed"))
            continue
        fb, fn = flatten(b.get("golden") or {}), flatten(n.get("golden") or {})
        for path in sorted(set(fb) | set(fn)):
            before, after = fb.get(path), fn.get(path)
            if before == after:
                continue
            verdict = classify(path, before, after)
            if verdict is None:
                continue
            findings.append((verdict[0], sid, path, before, after, verdict[1]))
    return findings


def print_findings(findings, label):
    if findings is None:
        log(f"drag-drop: {label}: the recordings were made on different display sizes; refusing to compare")
        return
    for sev, sid, path, before, after, why in findings:
        log(f"  {sev:<10} {sid}: {path}: {json.dumps(before)} -> {json.dumps(after)}  ({why})")
    regressions = sum(1 for f in findings if f[0] == REGRESSION)
    log(f"drag-drop: {label}: {regressions} regression(s), {len(findings) - regressions} change(s) to review")


def version_key(name):
    release = name.split("+")[0]
    return ([int(n) for n in re.findall(r"\d+", release)], name)


def newest_baseline(group, against=None):
    if against:
        path = os.path.join(against, f"{group}.json")
        return path if os.path.exists(path) else None
    if not os.path.isdir(BASELINES):
        return None
    dirs = [d for d in os.listdir(BASELINES) if os.path.exists(os.path.join(BASELINES, d, f"{group}.json"))]
    if not dirs:
        return None
    return os.path.join(BASELINES, max(dirs, key=version_key), f"{group}.json")


def split_by_group(result):
    out = {}
    for group in result["groups"]:
        part = {k: v for k, v in result.items() if k not in ("scenarios", "groups")}
        part["group"] = group
        part["scenarios"] = {sid: rec for sid, rec in result["scenarios"].items() if rec.get("group") == group}
        out[group] = part
    return out


def check_against_baselines(result, against=None):
    status = 0
    for group, part in split_by_group(result).items():
        path = newest_baseline(group, against)
        if path is None:
            log(f"drag-drop: no baseline for group {group}; record one with --baseline")
            status = max(status, 2)
            continue
        with open(path) as fh:
            base = json.load(fh)
        label = f"{group}: rift {part['rift_version']} against {os.path.relpath(path, DATA)}"
        findings = compare(base, part)
        print_findings(findings, label)
        if findings is None:
            status = max(status, 2)
        elif any(f[0] == REGRESSION for f in findings):
            status = max(status, 1)
    return status


# ----------------------------------------------------------------- selftest

def synthetic():
    """A small recording for --selftest when no baseline exists yet, built
    from the oracle so that it is self-consistent."""
    def golden(start, after, **extra):
        g = {"start": start, "start_raw": start, "after": after, "after_raw": after,
             "windows": {"A": "builtin:tiled", "B": "builtin:tiled", "C": "builtin:tiled",
                         "F": "probe:floating", "P": "probe:floating"},
             "dragged": {"label": "A", "display": "builtin", "state": "tiled", "server_agrees": True, "in_slot": True},
             "overlay": {"seen": True, "first_on_ms": 1700, "gone_before_release": False, "blinks": 0,
                         "screens": ["builtin"], "last_screen": "builtin", "fits_display": True, "panels": 1,
                         "panel_numbers": [937],
                         "max_up": 1, "alpha_max": 1.0, "off_after_release_ms": 250, "stranded": False,
                         "back_after_release": False},
             "acts": {"drops": [{"pending": ["A", "B"], "session": "A", "origin": "builtin", "final": "builtin"}],
                      "empty_drops": 1, "held": True, "frame_changes_seen": True, "wrote_during_drag": False,
                      "wrote_after_release": True, "space_sync": False, "silenced": False,
                      "modifier_drag": False, "tap_consumed": []},
             "verdicts": {"all_windows_accounted": True, "tiles_settled": True, "overlay_not_stranded": True},
             "expect": {"tree": True}}
        g.update(extra)
        return g
    s0 = {"builtin": "H[A,V[B,C]]", "probe": "-"}
    scen = {
        "swap-middle": {"group": "tiled", "status": "ok", "golden": golden(s0, {"builtin": "H[B,V[A,C]]", "probe": "-"})},
        "insert-left": {"group": "tiled", "status": "ok", "golden": golden(s0, {"builtin": "H[C,A,B]", "probe": "-"})},
        "float-straddle": {"group": "float", "status": "ok", "golden": golden(
            s0, s0, float={"share": {"builtin": 0.28, "probe": 0.72}, "inside": None, "straddles": True,
                           "miss_px": 3, "followed": True})},
    }
    fs = scen["float-straddle"]["golden"]
    fs["overlay"] = {"seen": False, "off_after_release_ms": 0, "stranded": False, "back_after_release": False}
    fs["dragged"] = {"label": "F", "display": "probe", "state": "floating", "server_agrees": True, "in_slot": None}
    fs["acts"]["drops"] = [{"pending": None, "session": "F", "origin": "builtin", "final": "probe"}]
    scen["swap-middle"]["golden"]["dragged"]["label"] = "A"
    return {"harness": "drag-drop", "schema": SCHEMA, "rift_version": "synthetic", "groups": ["tiled", "float"],
            "environment": {"displays": {"builtin": [2147, 1137], "probe": [1864, 1049]}, "config": {},
                            "display_set": {"builtin": [2147, 1168], "probe": [1920, 1080]},
                            "arrangement": {"probe": "left"},
                            "visible": {"builtin": [0, 31, 2147, 1137], "probe": [-1864, 31, 1864, 1049]},
                            "dock": {"orientation": "left", "autohide": False, "displays": ["probe"]}},
            "scenarios": scen}


def load_newest_baselines():
    merged = None
    for group in GROUPS:
        path = newest_baseline(group)
        if not path:
            continue
        with open(path) as fh:
            part = json.load(fh)
        if merged is None:
            merged = {k: v for k, v in part.items() if k != "scenarios"}
            merged["scenarios"] = {}
            merged["groups"] = []
        merged["groups"].append(group)
        merged["scenarios"].update(part["scenarios"])
    return merged


def selftest():
    """Prove that --check fails when it should and only then, and that the
    catalogue expectations fail when they are wrong. Offline: it mutates the
    newest baseline (or a synthetic recording when there is none)."""
    problems = []
    base = load_newest_baselines()
    source = "the newest baseline"
    if base is None:
        base, source = synthetic(), "a synthetic recording (no baseline yet)"
    ok = {sid: rec for sid, rec in base["scenarios"].items() if rec.get("status") == "ok"}
    log(f"drag-drop selftest: against {source}, {len(ok)} scenario(s) recorded ok")

    # The oracle, on the shapes this guest produces.
    checks = [
        (text(t_insert(parse("H[A,V[B,C]]"), "C", "A", "left")), "H[C,A,B]"),
        (text(t_insert(parse("H[A,V[B,C]]"), "C", "A", "up")), "H[V[C,A],B]"),
        (text(t_insert(parse("H[A,V[B,C]]"), "C", "A", "right")), "H[A,C,B]"),
        (text(t_insert(parse("H[A,V[B,C]]"), "C", "A", "down")), "H[V[A,C],B]"),
        (text(canon(t_swap(parse("H[A,V[B,C]]"), "A", "B"))), "H[B,V[A,C]]"),
        (text(canon(parse("H[H[C,B],A]"))), "H[C,B,A]"),
        (text(t_remove(parse("H[A,V[B,C]]"), "A")), "V[B,C]"),
        (str(oracle({"op": "move", "window": "A", "to": "probe"}, {"builtin": "H[A,V[B,C]]", "probe": "-"})),
         str({"builtin": "V[B,C]", "probe": "A"})),
    ]
    for got, want in checks:
        if got != want:
            problems.append(f"oracle: {got} != {want}")

    # 1. A recording compared with itself is clean.
    same = compare(base, copy.deepcopy(base))
    if same:
        problems.append(f"a recording compared with itself gave {len(same)} finding(s): {same[:3]}")

    # 2. Noise inside the tolerances is not a finding.
    jitter = copy.deepcopy(base)
    for rec in jitter["scenarios"].values():
        ov = (rec.get("golden") or {}).get("overlay") or {}
        for key in ("first_on_ms", "off_after_release_ms"):
            if isinstance(ov.get(key), int):
                ov[key] += 120
        ov["panel_numbers"] = [n + 1000 for n in ov.get("panel_numbers") or []]
    noisy = compare(base, jitter)
    if noisy:
        problems.append(f"timing jitter of 120 ms or renumbered panels was reported: {noisy[:3]}")

    # 3. Every kind of regression is reported, as a regression, on the scenario it is in.
    def setter(path, value):
        def apply(g):
            node = g
            parts = path.split(".")
            for part in parts[:-1]:
                node = node[int(part)] if isinstance(node, list) else node[part]
            last = parts[-1]
            if isinstance(node, list):
                node[int(last)] = value(node[int(last)]) if callable(value) else value
            else:
                node[last] = value(node.get(last)) if callable(value) else value
        return apply

    mutations = [
        ("the tree after a drop", lambda g: g.get("after", {}).get("builtin") not in (None, "-"),
         setter("after.builtin", "H[Z,Y]")),
        ("the overlay no longer comes up", lambda g: (g.get("overlay") or {}).get("seen") is True,
         setter("overlay.seen", False)),
        ("the overlay comes up for a float drop", lambda g: (g.get("overlay") or {}).get("seen") is False,
         setter("overlay.seen", True)),
        ("the overlay on the other display", lambda g: (g.get("overlay") or {}).get("screens") == ["builtin"],
         setter("overlay.screens", ["probe"])),
        ("the overlay ends on the other display", lambda g: (g.get("overlay") or {}).get("last_screen") in ("builtin", "probe"),
         setter("overlay.last_screen", lambda v: "probe" if v == "builtin" else "builtin")),
        ("the overlay left on screen", lambda g: (g.get("overlay") or {}).get("stranded") is False,
         setter("overlay.stranded", True)),
        ("the overlay blinks", lambda g: (g.get("overlay") or {}).get("blinks") == 0,
         setter("overlay.blinks", 2)),
        ("a drop filed on the other display", lambda g: (g.get("dragged") or {}).get("display") == "builtin",
         setter("dragged.display", "probe")),
        ("a dropped tile left floating", lambda g: (g.get("dragged") or {}).get("state") == "tiled",
         setter("dragged.state", "floating")),
        ("the drop chose another target", lambda g: bool((g.get("acts") or {}).get("drops"))
         and (g["acts"]["drops"][0].get("pending") is not None),
         setter("acts.drops.0.pending", lambda p: [p[1], p[0]])),
        ("rift writes to the window being dragged", lambda g: (g.get("acts") or {}).get("wrote_during_drag") is False,
         setter("acts.wrote_during_drag", True)),
        ("a straddling float is clamped", lambda g: (g.get("float") or {}).get("straddles") is True,
         setter("float.straddles", False)),
        ("an invariant breaks", lambda g: (g.get("verdicts") or {}).get("all_windows_accounted") is True,
         setter("verdicts.all_windows_accounted", False)),
        ("a catalogue expectation stops holding", lambda g: (g.get("expect") or {}).get("tree") is True,
         setter("expect.tree", False)),
        ("a test window moved display", lambda g: "A" in (g.get("windows") or {}),
         setter("windows.A", "gone")),
    ]
    # Each fault is put into every scenario it applies to, one at a time: a
    # golden field that is recorded but not guarded would pass here unseen.
    for name, pred, apply in mutations:
        sids = [sid for sid, rec in sorted(ok.items()) if pred(rec["golden"])]
        if not sids:
            log(f"  (no scenario to mutate for: {name})")
            continue
        missed = []
        for sid in sids:
            bad = copy.deepcopy(base)
            apply(bad["scenarios"][sid]["golden"])
            if not any(f[0] == REGRESSION and f[1] == sid for f in compare(base, bad) or []):
                missed.append(sid)
        if missed:
            problems.append(f"{name} was not reported as a regression in {missed}")
        else:
            log(f"  caught: {name}, in each of {len(sids)} scenario(s)")
    sid = next(iter(sorted(ok)), None)
    if sid:
        bad = copy.deepcopy(base)
        bad["scenarios"][sid]["status"], bad["scenarios"][sid]["error"] = "error", "selftest"
        if not any(f[0] == REGRESSION and f[1] == sid for f in compare(base, bad) or []):
            problems.append("a scenario that stopped running was not a regression")
    moved = copy.deepcopy(base)
    moved["environment"]["displays"] = {"builtin": [1216, 1137], "probe": [1864, 1049]}
    if "display_set" in moved["environment"]:
        moved["environment"]["display_set"] = {"builtin": [1216, 1168], "probe": [1920, 1080]}
    if compare(base, moved) is not None:
        problems.append("recordings from different display sizes were compared")
    if "dock" in base["environment"]:
        docked = copy.deepcopy(base)
        docked["environment"]["dock"] = dict(docked["environment"]["dock"], orientation="bottom")
        said = compare(base, docked)
        if said is None or not any(f[1] == "(environment)" for f in said):
            problems.append("a moved Dock was neither compared through nor reported")

    # 4. A wrong expectation fails. Each mutation turns a claim the recording
    #    meets into one it cannot.
    try:
        specs = expectations()
    except OSError:
        specs = {}
        problems.append("fixtures/expectations.json is missing")
    # A claim the build meets today must fail once it is made wrong. A claim
    # the build already fails proves nothing either way, and is only counted.
    wrong = moot = 0
    for sid, spec in sorted(specs.items()):
        rec = ok.get(sid)
        if rec is None:
            continue
        right = evaluate(rec["golden"], spec)
        for name, mutate in expectation_mutations(spec):
            bad_spec = mutate(copy.deepcopy(spec))
            section = next(k for k in bad_spec if bad_spec.get(k) != spec.get(k))
            got = evaluate(rec["golden"], bad_spec)
            if section == "tree":
                keys = ["tree"]
            else:
                was, now = spec.get(section) or {}, bad_spec.get(section) or {}
                keys = [f"{section}.{k}" for k in set(was) | set(now) if was.get(k) != now.get(k)]
            met = [k for k in keys if right.get(k) is True]
            if not met:
                moot += 1
            elif any(got.get(k) is not True for k in met):
                wrong += 1
            else:
                problems.append(f"{sid}: a wrong expectation ({name}) still passed")
    log(f"  {wrong} wrong expectation(s) failed, as they should"
        + (f" ({moot} more were about claims the build already fails)" if moot else ""))
    if not wrong:
        problems.append("no wrong expectation was tried; the expectations cannot be shown to fail")

    for p in problems:
        log(f"  SELFTEST FAILED: {p}")
    log("drag-drop selftest: " + ("FAILED" if problems else "ok -- every injected fault was reported"))
    return 1 if problems else 0


def expectation_mutations(spec):
    out = []
    tree = spec.get("tree") or {}
    if tree.get("op") == "swap":
        out.append(("swap the wrong pair", lambda s: dict(s, tree=dict(s["tree"], b="C" if s["tree"]["b"] != "C" else "B"))))
        out.append(("an insert instead of a swap", lambda s: dict(s, tree={"op": "insert", "window": s["tree"]["a"],
                                                                         "target": s["tree"]["b"], "side": "left"})))
    if tree.get("op") == "insert":
        flip = {"left": "right", "right": "left", "up": "down", "down": "up"}
        out.append(("the other side", lambda s: dict(s, tree=dict(s["tree"], side=flip[s["tree"]["side"]]))))
    if tree.get("op") == "none":
        out.append(("a swap that did not happen", lambda s: dict(s, tree={"op": "swap", "a": "A", "b": "B"})))
    if tree.get("op") == "move":
        out.append(("the move to the other display", lambda s: dict(s, tree=dict(s["tree"], to="builtin"))))
    ov = spec.get("overlay") or {}
    if "seen" in ov:
        out.append(("the overlay the other way", lambda s: dict(s, overlay=dict(s["overlay"], seen=not s["overlay"]["seen"]))))
    if "screen" in ov:
        other = {"builtin": "probe", "probe": "builtin"}
        out.append(("the overlay on the other display", lambda s: dict(s, overlay=dict(s["overlay"], screen=other[s["overlay"]["screen"]]))))
    d = spec.get("dragged") or {}
    if "display" in d:
        other = {"builtin": "probe", "probe": "builtin"}
        out.append(("filed on the other display", lambda s: dict(s, dragged=dict(s["dragged"], display=other[s["dragged"]["display"]]))))
    fl = spec.get("float") or {}
    if "straddles" in fl:
        out.append(("the float clamped", lambda s: dict(s, float=dict(s["float"], straddles=not s["float"]["straddles"]))))
    if "inside" in fl:
        other = {"builtin": "probe", "probe": "builtin"}
        out.append(("the float on the other display", lambda s: dict(s, float=dict(s["float"], inside=other.get(s["float"]["inside"], "builtin")))))
    acts = spec.get("acts") or {}
    if "modifier_drag" in acts:
        out.append(("no takeover", lambda s: dict(s, acts=dict(s["acts"], modifier_drag=not s["acts"]["modifier_drag"]))))
    rl = spec.get("relocation") or {}
    if rl:
        key = sorted(rl)[0]
        out.append((f"relocation {key} the other way", lambda s: dict(s, relocation=dict(s["relocation"], **{key: not s["relocation"][key]}))))
    ph = spec.get("phase") or {}
    if ph:
        key = sorted(ph)[0]
        out.append((f"phase {key} the other way", lambda s: dict(s, phase=dict(s["phase"], **{key: not s["phase"][key]}))))
    return out


# --------------------------------------------------------------------- host

def host_run(groups, against=None):
    repo = os.path.dirname(os.path.dirname(DATA))
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env.setdefault("HX_TIMEOUT", "1200")
    # The shared scripts/vm-exec itself, never a copy: it carries the lead's
    # queue and reservations, and a copy taken earlier enforced a protocol
    # since replaced. (bash reads a script as it runs, so an in-place edit of
    # vm-exec can kill a queued run with "unbound variable"; re-queue then.)
    cmd = [os.path.join(repo, "scripts", "vm-exec"), "--push", DATA, os.path.join(DATA, "run.py"),
           "--record", "--group", ",".join(groups)]
    log(f"drag-drop: scripts/vm-exec --push {os.path.relpath(DATA, repo)} "
        f"{os.path.relpath(DATA, repo)}/run.py --record --group {','.join(groups)} "
        f"(HX_LOCK_WAIT={env['HX_LOCK_WAIT']})")
    os.makedirs(RUNS_DIR, exist_ok=True)
    logpath = os.path.join(RUNS_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{'-'.join(groups)}.log")
    proc = subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    inside, chunks, warnings = False, [], []
    with open(logpath, "w") as raw:
        for line in proc.stdout:
            raw.write(line)
            if "rift is NOT running after this run" in line or "rift was NOT running in the guest" in line:
                warnings.append(line.strip())
            if line.strip() == BEGIN:
                inside = True
                continue
            if line.strip() == END:
                inside = False
                continue
            if inside:
                chunks.append(line)
            else:
                sys.stdout.write(line)
                sys.stdout.flush()
    proc.wait()
    log(f"drag-drop: guest exited {proc.returncode}; log in {logpath}")
    result = json.loads("".join(chunks)) if chunks else None
    if result is not None and warnings:
        result.setdefault("vm_exec_warnings", []).extend(warnings)
    return proc.returncode, result


def rift_died(result):
    """A run during which the guest's rift died or was replaced measured some
    stretch of a guest with no window manager: it is discarded, not filed."""
    return any("RIFT DIED" in p for p in result.get("restore_problems") or []) or any(
        "NOT running after this run" in w for w in result.get("vm_exec_warnings") or [])


def setup_failed(result):
    """A run whose guest could not be set up measured nothing: no scenario ran.
    Filing it would replace a group's real baseline with an empty one, which
    happened (three groups, 2026-11-22, when TextEdit stopped showing the test
    documents)."""
    return not result.get("scenarios") and any(
        p.startswith("environment:") for p in result.get("restore_problems") or [])


def result_from_log(path):
    with open(path) as fh:
        body = fh.read()
    if BEGIN not in body or END not in body:
        return None
    return json.loads(body.split(BEGIN, 1)[1].split(END, 1)[0])


def write_recording(result, root):
    written = []
    for group, part in split_by_group(result).items():
        target = os.path.join(root, part["rift_version"])
        os.makedirs(target, exist_ok=True)
        path = os.path.join(target, f"{group}.json")
        with open(path, "w") as fh:
            json.dump(part, fh, indent=1, sort_keys=True)
            fh.write("\n")
        written.append(path)
    return written


def report_today(result):
    status = 0
    fails = failures_today(result)
    if fails:
        log(f"drag-drop: {len(fails)} failure(s) on rift {result['rift_version']} today:")
        for f in fails:
            log(f"  FAILING  {f}")
        status = 1
    if result.get("restore_problems"):
        log("drag-drop: THE GUEST WAS NOT PUT BACK AS FOUND:")
        for p in result["restore_problems"]:
            log(f"  RESTORE  {p}")
        status = 3
    return status


def host_main(args, groups):
    if args.import_log:
        results = [result_from_log(args.import_log)]
        if results[0] is None:
            log(f"drag-drop: no recording between the markers in {args.import_log}")
            return 2
    else:
        runs = [groups] if args.group else RUNS
        results = []
        for run_groups in runs:
            status, result = host_run(run_groups)
            if result is None:
                log(f"drag-drop: the guest run of {run_groups} produced no recording (exit {status})")
                return 2
            results.append(result)
    overall = 0
    for result in results:
        for w in result.get("vm_exec_warnings") or []:
            log(f"drag-drop: vm-exec: {w}")
        if rift_died(result):
            log("drag-drop: rift died during this run; the recording is discarded (not filed, not compared)")
            overall = 3
            continue
        if setup_failed(result):
            log(f"drag-drop: the guest could not be set up ({'; '.join(result.get('restore_problems'))}); "
                "nothing was measured, so nothing is filed or compared")
            overall = max(overall, 2)
            continue
        if args.baseline:
            for path in write_recording(result, BASELINES):
                log(f"drag-drop: wrote {os.path.relpath(path, DATA)}")
        else:
            for path in write_recording(result, RUNS_DIR):
                log(f"drag-drop: this run's recording is {path}")
            overall = max(overall, check_against_baselines(result, args.against))
        overall = max(overall, report_today(result))
    return overall


def guest_main(args, groups):
    FLIGHT_GROUPS[:] = groups
    result = record(groups)
    print(BEGIN)
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    print(END, flush=True)
    status = report_today(result)
    if args.check and not rift_died(result):
        status = max(status, check_against_baselines(result, args.against))
    return status


def list_scenarios():
    specs = expectations()
    for group in GROUPS:
        log(f"{group}:")
        for sc in SCENARIOS:
            if sc["group"] == group:
                claim = (specs.get(sc["id"]) or {}).get("tree", {}).get("op", "-")
                log(f"  {sc['id']:<18} {' '.join(sc['covers']):<34} tree: {claim}")
    log(f"one locked run per entry of {RUNS}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = ap.add_mutually_exclusive_group(required=True)
    modes.add_argument("--baseline", action="store_true", help="record the running build as a baseline")
    modes.add_argument("--check", action="store_true", help="record and compare with the newest baseline")
    modes.add_argument("--record", action="store_true", help="(guest) record and print, compare nothing")
    modes.add_argument("--selftest", action="store_true", help="prove the comparison can fail (offline)")
    modes.add_argument("--list", action="store_true", help="list the scenarios")
    ap.add_argument("--group", help=f"comma-separated groups from {GROUPS}; default: all, as {RUNS}")
    ap.add_argument("--against", help="baseline directory for --check")
    ap.add_argument("--import", dest="import_log", help="(host) take the recording from a saved vm-exec log")
    args = ap.parse_args()
    if args.list:
        list_scenarios()
        return 0
    if args.selftest:
        return selftest()
    groups = [g for g in (args.group or ",".join(GROUPS)).split(",") if g]
    unknown = [g for g in groups if g not in GROUPS]
    if unknown:
        ap.error(f"unknown group(s) {unknown}; choose from {GROUPS}")
    if GUEST:
        return guest_main(args, groups)
    if args.record:
        ap.error("--record runs in the guest; on the host use --baseline or --check")
    return host_main(args, groups)


if __name__ == "__main__":
    sys.exit(main())
