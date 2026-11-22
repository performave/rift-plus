#!/usr/bin/env python3
"""layout-ops -- what every layout operation does, in every layout mode, to a
known arrangement: the tree rift keeps and the frames the window server shows,
recorded from the build in the VM guest so that a later build can be told
exactly what changed.

    run.py --baseline [--only GLOB] [--sizes L,S]   record baseline/<rift version>/
    run.py --check [--only GLOB] [--against DIR]    run again; findings against the newest baseline
    run.py --selftest [--live]                      prove the comparison fails when it should
    run.py --list                                   the chunks, seeds and operations

It runs from the host. Each chunk -- one layout mode at one screen size, or one
of the scenarios -- is a separate `scripts/vm-exec` run of this same file with
`--guest`, so no run holds the shared guest for more than a few minutes and the
other harnesses queue in between. The guest half writes its recording to
/tmp/layout-ops/ in the guest; the host half fetches it and writes or compares.
See README.md for what is covered and what is deliberately not.
"""
import argparse
import fnmatch
import json
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
BASELINES = os.path.join(HERE, "baseline")
FORMAT = 1

# ------------------------------------------------------------------ the matrix

LABELS = ("A", "B", "C", "D")
MODES = ("traditional", "bsp", "stack", "master_stack", "scrolling", "floating")
# What `workspace set-layout` and `toggle-layout` accept in this build. The
# CLI's mode parser leaves `floating` out (the menu bar and the config reach
# it), so the harness enters floating through a workspace rule instead, and
# records the CLI's refusal as an operation of its own.
CLI_MODES = ("traditional", "bsp", "stack", "master_stack", "scrolling")
DEFAULT_SIZES = ("2147x1168", "1920x1044")
DIRECTIONS = ("left", "right", "up", "down")
TOLERANCE = 2          # px, for every frame comparison
WEIGHT_TOLERANCE = 0.005
# Distinct values on every side, so a gap applied to the wrong edge shows.
GAPS_UNDER_TEST = {"outer": [14, 22, 30, 38], "inner": [9, 17]}   # t l b r ; h v

# A seed is a recipe applied to a fresh insertion of A, B, C, D in that order.
# The same recipe runs in every mode and each mode makes what it makes of it:
# bsp's "row" is its spiral, stack mode's every seed is one stack. That is the
# point -- the golden for the seed is part of the record -- and seeds a mode
# turns into the same arrangement are run once (`same_as`).
SEEDS = {
    "row": {"recipe": [], "subject": "B"},
    "column": {"recipe": [("focus", "A"), ("x", "layout", "toggle-orientation")],
               "subject": "B"},
    "nested": {"recipe": [("focus", "C"), ("x", "layout", "join-window", "right")],
               "subject": "C"},
    "stack": {"recipe": [("focus", "C"), ("x", "layout", "join-window", "right"),
                         ("x", "layout", "toggle-stack")],
              "subject": "C"},
    "master-stack": {"recipe": [("focus", "B"), ("x", "layout", "join-window", "right"),
                                ("focus", "D"), ("x", "layout", "join-window", "left")],
                     "subject": "C"},
}
SEED_ORDER = ("row", "column", "nested", "stack", "master-stack")
MID = ("mid",)


def op_table():
    """Every operation, as the steps that make it up.

    Steps are ("x", <execute args>), ("focus", label), ("float", label),
    ("swap", a, b), ("mode", m) and MID, which records the state at that
    point. "@subject", "@mode", "@other" and "@other2" are filled in per cell.
    `tags` names the catalogue entries a cell guards: a difference there is a
    regression, elsewhere a change to review. `round_trip` cells must end
    where they began.
    """
    ops = []

    def add(name, steps, tags=(), round_trip=False):
        ops.append({"name": name, "steps": steps, "tags": list(tags), "round_trip": round_trip})

    def L(*a):
        return ("x", "layout") + a

    def W(*a):
        return ("x", "window") + a

    def WS(*a):
        return ("x", "workspace") + a

    add("ascend", [L("ascend")])
    add("descend", [L("ascend"), L("descend")])
    for d in DIRECTIONS:
        add("move-node-" + d, [L("move-node", d)])
    for d in DIRECTIONS:
        add("join-window-" + d, [L("join-window", d)])
    for d in ("left", "right"):
        add("consume-or-expel-" + d, [L("consume-or-expel-window", d)])
    add("consume-or-expel-right-twice", [L("consume-or-expel-window", "right"), MID,
                                         L("consume-or-expel-window", "right")])
    add("unjoin", [L("unjoin")])
    add("toggle-stack", [L("toggle-stack")])
    add("ascend-toggle-stack", [L("ascend"), L("toggle-stack")])
    add("toggle-stack-twice", [L("toggle-stack"), MID, L("toggle-stack")], round_trip=True)
    add("toggle-orientation", [L("toggle-orientation")])
    add("toggle-orientation-twice", [L("toggle-orientation"), MID, L("toggle-orientation")],
        round_trip=True)
    add("balance", [W("resize-grow"), W("resize-grow"), MID, L("balance")], tags=["LE-11"])
    add("next-window", [L("next-window")], tags=["LE-13"])
    add("prev-window", [L("prev-window")], tags=["LE-13"])
    add("next-window-cycle", [L("next-window"), MID, L("next-window"), MID,
                              L("next-window"), MID, L("next-window")], tags=["LE-13"])
    for deg in ("90", "180", "270"):
        add("rotate-" + deg, [L("rotate", deg)], tags=["LE-12"])
    add("rotate-90-then-270", [L("rotate", "90"), MID, L("rotate", "270")],
        tags=["LE-12"], round_trip=True)
    for axis in ("x", "y"):
        add("mirror-" + axis, [L("mirror", axis)], tags=["LE-12"])
    add("mirror-x-twice", [L("mirror", "x"), MID, L("mirror", "x")], tags=["LE-12"],
        round_trip=True)
    add("toggle-focus-float-alone", [L("toggle-focus-float")])
    add("toggle-focus-float", [("float", "D"), ("focus", "@subject"), MID,
                               L("toggle-focus-float"), MID, L("toggle-focus-float")])
    add("adjust-master-ratio-up", [L("adjust-master-ratio", "0.1")])
    add("adjust-master-ratio-down", [L("adjust-master-ratio", "--", "-0.1")])
    add("adjust-master-count-up", [L("adjust-master-count", "1")])
    add("adjust-master-count-down", [L("adjust-master-count", "--", "-1")])
    add("promote-to-master", [L("promote-to-master")])
    add("swap-master-stack", [L("swap-master-stack")])
    add("swap-windows", [("swap", "A", "C")])
    add("scroll-strip-forward", [L("scroll-strip", "0.5")])
    add("scroll-strip-back", [L("scroll-strip", "--", "-0.5")])
    add("snap-strip", [L("scroll-strip", "0.3"), MID, L("snap-strip")])
    add("center-selection", [L("center-selection")])
    add("center-selection-twice", [L("center-selection"), MID, L("center-selection")],
        round_trip=True)
    add("toggle-float", [W("toggle-float")])
    add("toggle-float-twice", [W("toggle-float"), MID, W("toggle-float")])
    for orient in ("horizontal", "vertical", "smart"):
        add("resize-grow-" + orient, [W("resize-grow", "--orientation", orient)])
        add("resize-shrink-" + orient, [W("resize-shrink", "--orientation", orient)])
    add("resize-by-grow", [W("resize-by", "0.1")])
    add("resize-by-shrink", [W("resize-by", "--", "-0.1")])
    for m in MODES:
        add("set-layout-%s-and-back" % m, [("mode", m), MID, ("mode", "@mode")],
            tags=["LE-04"], round_trip=True)
    add("toggle-layout-pair", [WS("toggle-layout", "@mode", "@other"), MID,
                               WS("toggle-layout", "@mode", "@other")],
        tags=["LE-14", "LE-04"], round_trip=True)
    add("toggle-layout-absent", [WS("toggle-layout", "@other", "@other2"), MID,
                                 ("mode", "@mode")], tags=["LE-14"])
    add("toggle-layout-cycle3", [WS("toggle-layout", "@mode", "@other", "@other2"), MID,
                                 WS("toggle-layout", "@mode", "@other", "@other2"), MID,
                                 WS("toggle-layout", "@mode", "@other", "@other2")],
        tags=["LE-14", "LE-04"], round_trip=True)
    add("set-layout-floating-cli", [WS("set-layout", "floating"), MID, ("mode", "@mode")])
    return ops


OPS = op_table()
OPS_BY_NAME = {o["name"]: o for o in OPS}

# Where the selection and focus an operation leaves are its point, and so
# compared. Elsewhere they are recorded and not compared: a check of the same
# build against its own baseline found them differing in 24 cells where the
# operation does not touch them (a bsp toggle-stack, which does nothing, left
# focus on C one run and on B the next), because rift re-aligns its focus
# with whichever window macOS has in front, which trails a focus change.
SELECTION_OPS = {"ascend", "descend", "next-window", "prev-window", "next-window-cycle",
                 "toggle-focus-float", "toggle-focus-float-alone"}

# Cells that take rift down on this build, skipped unless --include-crashers.
# A crash takes the shared guest down for every harness queued behind this
# one, so they are recorded as skipped, and pinned once by the opt-in
# scenario `scenario-bsp-unjoin-crash`. In bsp, `unjoin` and
# `consume-or-expel-window` on a window whose leaf has a grandparent -- B, C
# and D of the four-window spiral, the subject of every seed -- panic the
# reactor (README, "Found while building it").
BSP_UNJOIN_PANIC = ("bsp.rs:2167 unreachable: BSP layout contains a node without metadata "
                    "(BspLayoutSystem::unjoin_selection)")
BSP_JOIN_PANIC = ("bsp.rs:2167 unreachable: BSP layout contains a node without metadata "
                  "(BspLayoutSystem::join_selection_with_direction, joining C with D, which "
                  "share a parent that has a parent)")
KNOWN_CRASHES = {
    "bsp": {op: BSP_UNJOIN_PANIC for op in ("consume-or-expel-left", "consume-or-expel-right",
                                             "consume-or-expel-right-twice", "unjoin")},
}
# Seeds whose recipe itself takes rift down: each starts with `join-window`
# on C, whose neighbour D shares its parent in bsp's spiral, and bsp's join
# then leaves the same node without metadata.
KNOWN_CRASH_SEEDS = {
    "bsp": {seed: BSP_JOIN_PANIC for seed in ("nested", "stack", "master-stack")},
}


def others_for(mode):
    pool = [m for m in ("stack", "bsp", "traditional", "scrolling") if m != mode]
    return pool[0], pool[1]


# ------------------------------------------------------------------- chunks

def chunk_plan(sizes, include_crashers=False):
    """Every locked run a full baseline makes, in order.

    One mode at one size is one run: every seed at the large size, and at the
    small one the three seeds whose geometry differs most, which keeps each
    run near four minutes and the whole baseline under an hour of guest time.
    The per-size scenario is where one tree is carried between the sizes.
    """
    large, small = sizes
    plan = []
    # Scrolling last: with a display left of the main one it is refused at
    # once (README), and then its run is a short one.
    order = [m for m in MODES if m != "scrolling"]
    for mode in order:
        plan.append({"name": "matrix-%s-%s" % (mode, large), "kind": "matrix", "mode": mode,
                     "size": large, "seeds": list(SEED_ORDER)})
    for mode in order:
        plan.append({"name": "matrix-%s-%s" % (mode, small), "kind": "matrix", "mode": mode,
                     "size": small, "seeds": ["row", "nested", "stack"]})
    plan.append({"name": "scenario-per-size", "kind": "scenario", "scenario": "per-size",
                 "size": large, "other": small})
    plan.append({"name": "scenario-limits", "kind": "scenario", "scenario": "limits",
                 "size": large})
    plan.append({"name": "scenario-min-size", "kind": "scenario", "scenario": "min-size",
                 "size": large})
    plan.append({"name": "scenario-ghost", "kind": "scenario", "scenario": "ghost",
                 "size": large})
    plan.append({"name": "matrix-scrolling-%s" % large, "kind": "matrix", "mode": "scrolling",
                 "size": large, "seeds": list(SEED_ORDER)})
    plan.append({"name": "matrix-scrolling-%s" % small, "kind": "matrix", "mode": "scrolling",
                 "size": small, "seeds": ["row", "nested", "stack"]})
    if include_crashers:
        plan.append({"name": "scenario-bsp-unjoin-crash", "kind": "scenario",
                     "scenario": "bsp-unjoin-crash", "size": large})
        for chunk in plan:
            chunk["include_crashers"] = True
    return plan


# =================================================================== guest

GBIN = os.path.expanduser("~/rift-harness/bin")
GCLI = GBIN + "/rift-cli"
GRIFT = GBIN + "/rift"
GDTOOL = GBIN + "/dtool"
GMTOOL = GBIN + "/mtool"
GLAGGY = GBIN + "/laggyapp"
WORK = "/tmp/layout-ops"
LOWIN_SRC_NAME = "lowin.m"


class HarnessError(Exception):
    """The harness could not do what it set out to; not a finding about rift."""


class RiftCrashed(Exception):
    """rift stopped answering because its process is gone: a finding, and the
    guest has to be brought back before anything else runs."""


def run(argv, timeout=20):
    try:
        p = subprocess.run([str(a) for a in argv], capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout


def cli(*args, timeout=20):
    return run([GCLI] + list(args), timeout)


def query(*args):
    rc, out, _ = cli("query", *args)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def execute(*args):
    rc, out, err = cli("execute", *args)
    return rc, out.strip(), err.strip()


def say(msg):
    print("layout-ops: " + msg, flush=True)


def rift_alive():
    return bool(run(["/usr/bin/pgrep", "-x", "rift"])[1].strip())


def panic_text():
    """The last panic rift's log holds, without the thread id that changes per run."""
    import re
    try:
        with open("/tmp/rift.err", errors="replace") as fh:
            lines = fh.read().splitlines()[-4000:]
    except OSError:
        return "no /tmp/rift.err to read"
    for i in range(len(lines) - 1, -1, -1):
        if "panicked at" in lines[i]:
            text = lines[i].strip()
            if i + 1 < len(lines):
                text += " " + lines[i + 1].strip()
            return re.sub(r"\(\d+\)", "", text)[:400]
    return "rift is gone and its log names no panic"


def restart_rift():
    """Bring rift back the way vm-exec does: kickstart the job, reload the addition."""
    run(["/bin/launchctl", "kickstart", "-k", "gui/%d/rift-harness" % os.getuid()])
    deadline = time.time() + 40
    while time.time() < deadline:
        time.sleep(1)
        if query("displays"):
            break
    run(["/usr/bin/sudo", "-n", GRIFT, "sa", "load"], timeout=30)
    time.sleep(3)
    return bool(query("displays"))


def rel(frame, origin):
    o, s = frame.get("origin", {}), frame.get("size", {})
    return [int(round(o.get("x", 0) - origin[0])), int(round(o.get("y", 0) - origin[1])),
            int(round(s.get("width", 0))), int(round(s.get("height", 0)))]


def close(a, b, tol=TOLERANCE):
    return a is not None and b is not None and all(abs(x - y) <= tol for x, y in zip(a, b))


def first_line(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:200]
    return ""


class Guest:
    """One chunk's worth of driving rift in the guest."""

    def __init__(self, args):
        self.args = args
        self.windows = {}          # label -> {pid, idx, wsid, proc}
        self.by_id = {}            # (pid, idx) -> label
        self.by_wsid = {}          # wsid -> label
        self.procs = []            # every process this run started
        self.apps_to_quit = []     # GUI apps this run opened and must quit
        self.notes = []
        self.restored = {}
        self.space = None
        self.origin = (0, 0)
        self.visible = (0, 0)
        self.created_workspace = None
        self.lever = None
        self.inject = set(args.inject or [])
        self.include_crashers = bool(getattr(args, "include_crashers", False))
        self.prepared = False      # set once preflight has read what teardown restores
        self.diag = {"kept": 0, "loaded": 0, "rebuilt": 0, "rebuild_drift": 0, "unsettled": 0}
        self.bases = {}            # mode -> skeleton of a fresh insertion of A..D

    # ------------------------------------------------------------ preflight

    def preflight(self):
        os.makedirs(WORK, exist_ok=True)
        rc, out, _ = run([GRIFT, "--version"])
        self.version = out.strip()
        say("measuring %s" % self.version)
        if rc != 0 or not self.version:
            raise HarnessError("rift --version failed")
        self.kill_strays()
        self.main_id, self.orig_mode, self.dtool_list = self.main_display_mode()
        self.left_neighbour = self.display_left_of_main()
        say("main display %s at %s; displays: %s" % (self.main_id, self.orig_mode,
                                                     "; ".join(self.dtool_list)))
        self.available = {tok for tok in run([GDTOOL, "modes"])[1].split()
                          if "x" in tok and "=" not in tok}
        cfg = self.config()
        lay = cfg["settings"]["layout"]
        self.orig_gaps = lay["gaps"]
        self.orig_rules = cfg["virtual_workspaces"].get("workspace_rules") or []
        self.config_seen = {
            "gaps": lay["gaps"], "mode": lay.get("mode"),
            "stack": lay.get("stack"), "master_stack": lay.get("master_stack"),
            "scrolling": {k: v for k, v in (lay.get("scrolling") or {}).items() if k != "gestures"},
            "traditional": lay.get("traditional"),
            "window_insertion_point": lay.get("window_insertion_point"),
            "animate": cfg["settings"].get("animate"),
        }
        self.point_at_main()
        self.find_desktop()
        self.desktops_at_start = self.desktop_lists()
        self.others_at_start = self.other_desktop_modes()
        self.choose_desktop()
        ws = query("workspaces", "--space-id", str(self.space)) or []
        self.orig_workspaces = [(w.get("name"), w.get("layout_mode"), w.get("is_active"))
                                for w in ws]
        if len(ws) != 1:
            self.notes.append("desktop %s has %d workspaces at the start" % (self.space, len(ws)))
        self.orig_mode_of_workspace = next((w.get("layout_mode") for w in ws if w.get("is_active")),
                                           None)
        self.prepared = True
        lay = query("layout", "--space-id", str(self.space)) or {}
        if lay.get("tiled_windows") or lay.get("floating_windows"):
            raise HarnessError("desktop %s already has windows of its own; refusing to measure "
                               "a layout that is not ours" % self.space)

    def config(self):
        rc, out, err = execute("config", "get")
        try:
            return json.loads(out)
        except ValueError:
            raise HarnessError("config get gave no JSON: %s" % first_line(err or out))

    def main_display_mode(self):
        lines = run([GDTOOL, "list"])[1].splitlines()
        for line in lines:
            parts = line.split()
            if len(parts) >= 3 and "main=1" in line:
                return int(parts[0]), parts[1].split("@")[0], lines
        raise HarnessError("dtool list names no main display: %r" % lines)

    def display_left_of_main(self):
        """The display, if any, whose right edge is the main display's left edge.

        The scrolling layout parks a column that has scrolled off the left of
        the screen at the screen's own left edge, minus its width; with a
        display there, macOS hands the window to that display's desktop, the
        window leaves the workspace, and every command after it follows focus
        onto the other display (README, "Found while building it").
        """
        mains, others = [], []
        for line in self.dtool_list:
            parts = line.split()
            if len(parts) < 2 or "@" not in parts[1]:
                continue
            size, at = parts[1].split("@")
            w, h = (int(v) for v in size.split("x"))
            x, y = (int(float(v)) for v in at.split(","))
            (mains if "main=1" in line else others).append((parts[0], x, y, w, h))
        if not mains:
            return None
        _, mx, my, mw, mh = mains[0]
        for ident, x, y, w, h in others:
            if x + w == mx and y < my + mh and my < y + h:
                return "%dx%d@%d,%d" % (w, h, x, y)
        return None

    def other_desktop_modes(self):
        """Each other display's shown desktop, with its active workspace's mode."""
        out = {}
        for d in query("displays") or []:
            if d.get("screen_id") == self.main_id or d.get("space") is None:
                continue
            ws = query("workspaces", "--space-id", str(d["space"])) or []
            active = next((w for w in ws if w.get("is_active")), {})
            out[d["space"]] = (d.get("screen_id"), active.get("layout_mode"))
        return out

    def restore_other_desktops(self):
        """Put back any other display's workspace mode a command reached by mistake."""
        changed = []
        for space, (screen, mode) in sorted(self.others_at_start.items()):
            now = self.other_desktop_modes().get(space)
            if not now or now[1] == mode or not mode:
                continue
            d = next((x for x in query("displays") or [] if x.get("space") == space), None)
            if not d:
                continue
            f = d["frame"]
            run([GMTOOL, "move", int(f["origin"]["x"] + f["size"]["width"] / 2),
                 int(f["origin"]["y"] + f["size"]["height"] / 2)])
            time.sleep(0.3)
            execute("workspace", "set-layout", mode)
            time.sleep(0.5)
            changed.append("%s: %s -> %s" % (space, now[1], mode))
        self.point_at_main()
        return changed

    def rift_main(self):
        for d in query("displays") or []:
            if d.get("screen_id") == self.main_id:
                return d
        return None

    def point_at_main(self):
        d = self.rift_main()
        if not d:
            raise HarnessError("rift does not list the main display %s" % self.main_id)
        f = d["frame"]
        run([GMTOOL, "move", int(f["origin"]["x"] + f["size"]["width"] / 2),
             int(f["origin"]["y"] + f["size"]["height"] / 2)])

    def find_desktop(self):
        d = self.rift_main()
        if not d or d.get("space") is None:
            raise HarnessError("the main display shows no desktop rift manages "
                               "(native fullscreen?): %r" % d)
        self.space = d["space"]
        f = d["frame"]
        self.origin = (f["origin"]["x"], f["origin"]["y"])
        self.visible = (int(round(f["size"]["width"])), int(round(f["size"]["height"])))

    def desktop_lists(self):
        return sorted(tuple(d.get("space_ids") or []) for d in query("displays") or [])

    def choose_desktop(self):
        """Measure on a desktop of the main display that holds nobody else's windows.

        The guest is shared, and other harnesses leave their test windows on
        the shown desktop between their runs. A foreign tile changes every
        slot, and a foreign float is where `toggle-focus-float` goes. So when
        the shown desktop holds anything, the run switches the main display
        to one of its empty desktops -- leaving the other windows exactly
        where they are, since a desktop nobody shows is not arranged -- and
        switches back at the end.
        """
        self.shown_at_start = self.space
        if not query("windows", "--space-id", str(self.space)):
            return
        d = self.rift_main() or {}
        for sid in d.get("space_ids") or []:
            if sid == self.space or query("windows", "--space-id", str(sid)):
                continue
            if self.show_desktop(sid):
                self.notes.append("desktop %s held other windows; measured on %s"
                                  % (self.shown_at_start, sid))
                return
        raise HarnessError("every desktop of the main display holds other windows (%s); "
                           "refusing to measure a layout that is not ours"
                           % (d.get("space_ids"),))

    def show_desktop(self, sid):
        order = []
        for d in query("displays") or []:
            for s in d.get("space_ids") or []:
                if s not in order:
                    order.append(s)
        if sid not in order:
            return False
        # `space switch-to` counts every display's desktops, in Mission
        # Control's order, which is what `space_ids` lists.
        execute("space", "switch-to", str(order.index(sid) + 1))
        deadline = time.time() + 6
        while time.time() < deadline:
            d = self.rift_main()
            if d and d.get("space") == sid:
                self.find_desktop()
                self.point_at_main()
                return True
            time.sleep(0.2)
        return False

    def kill_strays(self):
        # A run that died left its windows behind; they would be measured as
        # part of the next run's layout.
        rc, out, _ = run(["/usr/bin/pgrep", "-f", WORK + "/lowin"])
        pids = [int(p) for p in out.split() if p.strip().isdigit()]
        for pid in pids:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
        if pids:
            self.notes.append("killed %d stray lowin process(es) from an earlier run" % len(pids))
            time.sleep(2)

    # ---------------------------------------------------------- windows

    def build_lowin(self):
        src = os.path.join(HERE, LOWIN_SRC_NAME)
        exe = os.path.join(WORK, "lowin")
        if not os.path.exists(src):
            raise HarnessError("%s was not pushed next to run.py" % LOWIN_SRC_NAME)
        if os.path.exists(exe) and os.path.getmtime(exe) >= os.path.getmtime(src):
            return exe
        rc, out, err = run(["/usr/bin/clang", "-fobjc-arc", "-framework", "Cocoa",
                            "-o", exe, src], timeout=120)
        if rc != 0:
            raise HarnessError("could not build lowin: %s" % first_line(err))
        return exe

    def launch(self, label, argv, title=None, app=None, timeout=20.0, start=None):
        """Start one window's process and wait until rift knows its window."""
        before = {w.get("window_server_id") for w in self.all_windows()}
        if start:
            start()
        if argv:
            proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            self.procs.append(proc)
            pid = proc.pid
        else:
            proc, pid = None, None
        deadline = time.time() + timeout
        while time.time() < deadline:
            for w in self.all_windows():
                if w.get("window_server_id") in before:
                    continue
                if pid is not None and (w.get("id") or {}).get("pid") != pid:
                    continue
                if title is not None and w.get("title") != title:
                    continue
                if app is not None and w.get("app_name") != app:
                    continue
                wid = w["id"]
                info = {"pid": wid["pid"], "idx": wid["idx"], "wsid": w["window_server_id"],
                        "proc": proc, "space": w.get("_space")}
                if info["space"] != self.space:
                    raise HarnessError("window %s opened on desktop %s, not %s"
                                       % (label, info["space"], self.space))
                self.windows[label] = info
                self.by_id[(wid["pid"], wid["idx"])] = label
                self.by_wsid[w["window_server_id"]] = label
                return info
            time.sleep(0.25)
        raise HarnessError("rift never listed a window for %s" % label)

    def all_windows(self):
        out = []
        for d in query("displays") or []:
            for sid in d.get("space_ids") or []:
                for w in query("windows", "--space-id", str(sid)) or []:
                    w["_space"] = sid
                    out.append(w)
        return out

    def launch_abcd(self):
        exe = self.build_lowin()
        for label in LABELS:
            self.launch(label, [exe, "lo-" + label], title="lo-" + label)
        say("windows %s" % " ".join("%s=%s" % (l, self.windows[l]["wsid"]) for l in LABELS))

    def recover(self):
        """After a crash: rift back, the windows replaced, the desktop shown again."""
        self.diag["crashes"] = self.diag.get("crashes", 0) + 1
        say("rift crashed: %s; restarting it" % panic_text())
        if not restart_rift():
            raise HarnessError("rift did not come back after a crash")
        for label in list(self.windows):
            self.retire(label)
        time.sleep(1.0)
        if self.rift_main() and self.rift_main().get("space") != self.space:
            if not self.show_desktop(self.space):
                raise HarnessError("could not show desktop %s again after a crash" % self.space)
        self.point_at_main()
        # The restarted rift may or may not have brought the workspace back
        # from its last autosave; use it if it did, make another if not.
        ws = query("workspaces", "--space-id", str(self.space)) or []
        mine = next((w for w in ws if w.get("name") == self.created_workspace), None)
        if mine:
            execute("workspace", "switch", str(mine["index"]))
            if not self.wait_workspace(self.created_workspace):
                raise HarnessError("could not get back to the harness's workspace after a crash")
        else:
            self.created_workspace = None
            self.make_own_workspace()
        self.launch_abcd()

    def lost_windows(self, state):
        """Windows of ours that are now on another desktop, by where they went."""
        present = set(leaf_labels(state.get("tree"))) | set(state.get("floating") or [])
        missing = [l for l in LABELS if l in self.windows and l not in present]
        if not missing:
            return {}
        where = {}
        for w in self.all_windows():
            label = self.lab(w.get("id"))
            if label in missing and w.get("_space") != self.space:
                where[label] = "another desktop"
        return where

    def replace_windows(self, labels):
        exe = self.build_lowin()
        for label in labels:
            self.retire(label)
            time.sleep(0.5)
            self.launch(label, [exe, "lo-" + label], title="lo-" + label)
        self.diag["replaced"] = self.diag.get("replaced", 0) + len(labels)

    def retire(self, label):
        w = self.windows.pop(label, None)
        if not w:
            return
        self.by_id.pop((w["pid"], w["idx"]), None)
        self.by_wsid.pop(w["wsid"], None)
        if w.get("proc") is not None:
            w["proc"].terminate()

    def lab(self, wid):
        if not wid:
            return None
        return self.by_id.get((wid.get("pid"), wid.get("idx")), "?%s" % wid.get("pid"))

    # ------------------------------------------------------------ reading

    def layout(self):
        lay = query("layout", "--space-id", str(self.space))
        if lay is None and not rift_alive():
            raise RiftCrashed(panic_text())
        return lay

    def live(self):
        out = {}
        for line in run([GDTOOL, "frames"])[1].splitlines():
            parts = line.split()
            if len(parts) == 5 and parts[0].isdigit():
                n = int(parts[0])
                if n in self.by_wsid:
                    out[self.by_wsid[n]] = [int(float(v)) for v in parts[1:]]
        return out

    def targets(self, lay):
        found = {}

        def walk(n):
            if n.get("window_id"):
                found.setdefault(self.lab(n["window_id"]), []).append(rel(n["frame"], (0, 0)))
            for c in n.get("children") or []:
                walk(c)
        if lay and lay.get("container_tree"):
            walk(lay["container_tree"])
        return found

    def settle(self, timeout=3.0):
        """Wait until the window server shows what rift laid out, or stops moving.

        rift's tree answers at once; the frames trail it by an AX round trip
        per window. A frame read before then is a reading of the moment. A
        window that refuses its slot never matches, so a reading that has held
        still for four polls is taken as final and said to be so.
        """
        t0 = time.time()
        time.sleep(0.04)
        prev, same = None, 0
        while True:
            lay = self.layout()
            live = self.live()
            key = json.dumps([lay, live], sort_keys=True)
            same = same + 1 if key == prev else 0
            prev = key
            targets = self.targets(lay)
            at = all(close(live.get(l), t[0]) for l, t in targets.items()
                     if l in self.windows and l in live and len(t) == 1)
            if at and same >= 1:
                return lay, live, "ok"
            if same >= 4:
                return lay, live, "stable"
            if time.time() - t0 > timeout:
                self.diag["unsettled"] += 1
                return lay, live, "timeout"
            time.sleep(0.05)

    def state(self, lay, live, how="ok"):
        if not isinstance(lay, dict):
            return {"error": "no layout for desktop %s" % self.space}
        ox, oy = self.origin
        frames = {l: [f[0] - int(round(ox)), f[1] - int(round(oy)), f[2], f[3]]
                  for l, f in live.items()}
        foreign = []
        st = {
            "mode": lay.get("mode"),
            "tree": self.norm(lay.get("container_tree") or {}, frames, foreign),
            "floating": sorted(str(self.lab(w)) for w in lay.get("floating_windows") or []),
            "selected": self.lab(lay.get("selected_window")),
            "focused": self.lab(lay.get("focused_window")),
            "frames": frames,
        }
        if how != "ok":
            st["settle"] = how
        if foreign:
            st["foreign"] = sorted(set(foreign))
        return st

    def norm(self, node, frames, foreign):
        out = {"type": node.get("node_type")}
        for src, dst in (("layout_kind", "kind"), ("role", "role"),
                         ("pending_split", "pending_split")):
            if node.get(src) is not None:
                out[dst] = node[src]
        if node.get("weight") is not None:
            out["weight"] = round(float(node["weight"]), 4)
        for src, dst in (("is_selected", "selected"), ("is_fullscreen", "fullscreen"),
                         ("is_fullscreen_within_gaps", "fullscreen_within_gaps")):
            if node.get(src):
                out[dst] = True
        if node.get("window_id"):
            label = self.lab(node["window_id"])
            if label not in self.windows:
                foreign.append(label)
            out["window"] = label
            target = rel(node["frame"], self.origin)
            # The leaf's target is only worth keeping when the window is not
            # at it: a refusal, or a window the window server has not shown.
            if not close(frames.get(label), target):
                out["target"] = target
        kids = [self.norm(c, frames, foreign) for c in node.get("children") or []]
        if kids:
            out["children"] = kids
        return out

    def capture(self, timeout=3.0):
        lay, live, how = self.settle(timeout)
        return self.state(lay, live, how)

    # ---------------------------------------------------------- driving

    def wait_layout(self, pred, timeout=2.0):
        deadline = time.time() + timeout
        while True:
            lay = self.layout()
            if lay and pred(lay):
                return lay
            if time.time() > deadline:
                return None
            time.sleep(0.04)

    def focus(self, label, timeout=2.0):
        w = self.windows[label]
        for _ in range(2):
            execute("window", "focus", "--window-id",
                    json.dumps({"pid": w["pid"], "idx": w["idx"]}),
                    "--window-server-id", str(w["wsid"]))
            if self.wait_layout(lambda l: self.lab(l.get("focused_window")) == label, timeout):
                return True
        return False

    def ensure_subject(self, label):
        """Make `label` both rift's selection and the focused window.

        Focusing a window that already has focus sends no focus event, so the
        tree's selection can stay wherever a reset left it -- and every
        operation after that acted on the wrong window. Bouncing focus off a
        neighbour is what makes rift select it again.
        """
        def ok(l):
            return self.lab(l.get("focused_window")) == label and \
                self.lab(l.get("selected_window")) == label
        lay = self.layout() or {}
        if ok(lay):
            return True
        if self.lab(lay.get("focused_window")) == label:
            other = next((l for l in LABELS if l != label and l in self.windows), None)
            if other:
                self.focus(other)
        self.focus(label)
        return self.wait_layout(ok, 1.5) is not None

    def tiled(self, lay):
        return {self.lab(w) for w in (lay or {}).get("tiled_windows") or []}

    def set_tiled(self, label, want):
        """Tile or float one window, and see it done.

        toggle-float acts on whatever rift thinks is focused, and focus lands
        a beat after the focus command returns: a toggle sent at once can
        land on the window focused before. So the focus is waited for, and
        the toggle is checked.
        """
        lay = self.layout()
        if (label in self.tiled(lay)) == want:
            return True
        if (lay or {}).get("mode") == "floating":
            return False      # toggle-float is a no-op there, by design
        for _ in range(3):
            if not self.focus(label):
                continue
            execute("window", "toggle-float")
            if self.wait_layout(lambda l: (label in self.tiled(l)) == want, 2.0):
                return True
        return False

    def retile_to_base(self, mode):
        """Float every window and tile A..D again, giving the mode's fresh insertion.

        An emptied traditional tree keeps its root's orientation, so after a
        column the next insertion comes out a column too, and the `column`
        seed, built by toggling that root, came out a row: eight cells of the
        first traditional baseline were measured from the wrong start. The
        insertion is held to the first one of the chunk, turning the root
        back when it is the only thing that differs.
        """
        self.retile()
        base = self.bases.get(mode)
        for _ in range(2):
            sk = skeleton(self.state(self.layout(), self.live()).get("tree"))
            if base is None:
                self.bases[mode] = sk
                return
            if sk == base:
                return
            if sk and base and sk[0] == base[0] and sk[4] == base[4] and sk[1] != base[1]:
                self.ensure_subject(LABELS[0])
                execute("layout", "toggle-orientation")
                time.sleep(0.2)
                continue
            break
        self.diag["base_drift"] = self.diag.get("base_drift", 0) + 1

    def retile(self, labels=LABELS):
        for label in labels:
            if not self.set_tiled(label, False):
                raise HarnessError("could not float %s" % label)
        for label in labels:
            if not self.set_tiled(label, True):
                raise HarnessError("could not tile %s" % label)

    def where_am_i(self):
        """What rift says about the desktop measured on, for an error message."""
        rc, out, err = cli("query", "layout", "--space-id", str(self.space))
        try:
            lay = json.loads(out)
            lay = {k: lay.get(k) for k in ("mode", "workspace_id", "is_active_workspace",
                                            "space_id")}
        except ValueError:
            lay = first_line(err or out)
        shown = (self.rift_main() or {}).get("space")
        ws = [(w.get("index"), w.get("name"), w.get("layout_mode"), w.get("is_active"))
              for w in query("workspaces", "--space-id", str(self.space)) or []]
        return "desktop %s (main shows %s): layout %s; workspaces %s" % (self.space, shown, lay, ws)

    def mode_now(self):
        return (self.layout() or {}).get("mode")

    def set_mode(self, mode):
        if self.mode_now() == mode:
            return True
        if mode == "floating":
            return self.enter_floating()
        execute("workspace", "set-layout", mode)
        return self.wait_layout(lambda l: l.get("mode") == mode, 3.0) is not None

    def enter_floating(self):
        if self.floating_by_cli():
            execute("workspace", "set-layout", "floating")
            if self.wait_layout(lambda l: l.get("mode") == "floating", 1.5):
                self.lever = "cli"
                return True
        if not self.created_workspace:
            raise HarnessError("floating mode needs the harness's own workspace, and the chunk "
                               "did not make one")
        # A rule naming only the workspace this run created. The desktop's own
        # workspace shares its name with every other desktop's, so a rule for
        # it would switch every remembered desktop as well.
        rule = json.dumps([{"workspace": self.created_workspace, "layout": "floating"}])
        execute("config", "set", "virtual_workspaces.workspace_rules", rule)
        ok = self.wait_layout(lambda l: l.get("mode") == "floating", 3.0) is not None
        execute("config", "set", "virtual_workspaces.workspace_rules",
                json.dumps(self.orig_rules))
        self.lever = "rule"
        return ok

    def take_command_target(self):
        """Make the main display the one rift's workspace and layout commands act on.

        rift sends them to the desktop of the display whose menu bar is
        active, which macOS gives the display of the frontmost app's key
        window. On an empty desktop there is no such window, and with another
        harness's app frontmost on the other display, `workspace create`
        made its workspaces there (ten, before this check existed). A click
        on the empty desktop gives the menu bar to this display.
        """
        def ours():
            d = self.rift_main()
            return bool(d and d.get("is_active_context"))
        if ours():
            return
        d = self.rift_main()
        f = d["frame"]
        run([GMTOOL, "click", int(f["origin"]["x"] + f["size"]["width"] / 2),
             int(f["origin"]["y"] + f["size"]["height"] / 2)])
        deadline = time.time() + 3
        while time.time() < deadline:
            if ours():
                return
            time.sleep(0.2)
        raise HarnessError("could not make the main display rift's command target; refusing "
                           "to send workspace commands that would land on another display")

    def make_own_workspace(self):
        self.take_command_target()
        others = {sid: {w.get("id") for w in query("workspaces", "--space-id", str(sid)) or []}
                  for d in query("displays") or [] for sid in [d.get("space")] if sid is not None}
        before = query("workspaces", "--space-id", str(self.space)) or []
        execute("workspace", "create")
        after = query("workspaces", "--space-id", str(self.space)) or []
        new = [w for w in after if w.get("id") not in {b.get("id") for b in before}]
        if len(new) != 1:
            # Say where it went instead, and take it back out of there.
            for sid, ids in others.items():
                stray = [w for w in query("workspaces", "--space-id", str(sid)) or []
                         if w.get("id") not in ids]
                if stray:
                    self.notes.append("workspace create landed on desktop %s; removed" % sid)
                    remove_new_workspaces(sid, {w.get("name") for w in stray})
            raise HarnessError("workspace create made %d workspaces on desktop %s"
                               % (len(new), self.space))
        self.created_workspace = new[0]["name"]
        execute("workspace", "switch", str(new[0]["index"]))
        if not self.wait_workspace(self.created_workspace):
            raise HarnessError("could not switch to the harness's workspace")
        self.notes.append("ran in a workspace of its own (%s)" % new[0]["index"])
        # A workspace that has never been laid out at this screen size has no
        # tree for it, and `query layout` answers "Space or workspace not
        # found" for it -- in this build until its mode is switched once or a
        # window is tiled into it. Switching away and back makes the tree.
        if self.wait_layout(lambda l: True, 1.0) is None:
            mode = new[0].get("layout_mode") or "bsp"
            other = "traditional" if mode != "traditional" else "bsp"
            for m in (other, mode):
                execute("workspace", "set-layout", m)
                self.wait_layout(lambda l: l.get("mode") == m, 2.0)
            if self.wait_layout(lambda l: l.get("mode") == mode, 1.0) is None:
                raise HarnessError("the harness's workspace has no layout: %s" % self.where_am_i())

    def wait_workspace(self, name, timeout=3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for w in query("workspaces", "--space-id", str(self.space)) or []:
                if w.get("is_active") and w.get("name") == name:
                    return True
            time.sleep(0.1)
        return False

    def resolve(self, token, ctx):
        if isinstance(token, str) and token.startswith("@"):
            return ctx[token[1:]]
        return token

    def do_steps(self, steps, ctx):
        statuses, mids = [], []
        for step in steps:
            kind = step[0]
            if kind == "mid":
                mids.append(self.capture())
                continue
            if kind == "x":
                argv = [self.resolve(a, ctx) for a in step[1:]]
                rc, out, err = execute(*argv)
                entry = {"cmd": " ".join(argv), "rc": rc}
                if rc != 0:
                    entry["error"] = first_line(err or out)
                statuses.append(entry)
                if rc != 0 and not rift_alive():
                    self.partial_steps = statuses
                    raise RiftCrashed(panic_text())
            elif kind == "focus":
                label = self.resolve(step[1], ctx)
                if not self.focus(label):
                    statuses.append({"cmd": "focus " + label, "rc": -1, "error": "focus never landed"})
            elif kind == "float":
                if not self.set_tiled(step[1], False):
                    statuses.append({"cmd": "float " + step[1], "rc": -1, "error": "did not float"})
            elif kind == "swap":
                a, b = self.windows[step[1]], self.windows[step[2]]
                rc, out, err = execute("layout", "swap-windows",
                                       json.dumps({"pid": a["pid"], "idx": a["idx"]}),
                                       json.dumps({"pid": b["pid"], "idx": b["idx"]}))
                entry = {"cmd": "layout swap-windows %s %s" % (step[1], step[2]), "rc": rc}
                if rc != 0:
                    entry["error"] = first_line(err or out)
                statuses.append(entry)
            elif kind == "mode":
                target = self.resolve(step[1], ctx)
                ok = self.set_mode(target)
                entry = {"cmd": "mode " + target, "rc": 0 if ok else -1}
                if not ok:
                    entry["error"] = "mode stayed %s" % self.mode_now()
                statuses.append(entry)
        return statuses, mids

    # ------------------------------------------------------------- seeds

    def ctx_for(self, mode, seed):
        other, other2 = others_for(mode)
        return {"subject": SEEDS[seed]["subject"], "mode": mode, "other": other,
                "other2": other2}

    def rebuild(self, mode, seed):
        self.take_command_target()
        if mode == "floating":
            # toggle-float does nothing in floating mode, so the floating tree
            # is made the way a user makes it: tile in another mode and switch.
            if not self.set_mode("traditional"):
                raise HarnessError("could not leave floating for traditional")
            self.retile_to_base("traditional")
            if not self.set_mode("floating"):
                raise HarnessError("could not enter floating mode")
        else:
            if not self.set_mode(mode):
                raise HarnessError("could not set %s: %s" % (mode, self.where_am_i()))
            self.retile_to_base(mode)
        statuses, _ = self.do_steps(SEEDS[seed]["recipe"], self.ctx_for(mode, seed))
        if "skew-seed" in self.inject and seed == "row":
            execute("window", "resize-grow")
        self.ensure_subject(SEEDS[seed]["subject"])
        return self.capture(), statuses

    def same_place(self, a, b, strict=False):
        if not a or not b or "error" in a or "error" in b:
            return False
        if a.get("mode") != b.get("mode") or a.get("floating") != b.get("floating"):
            return False
        if a.get("selected") != b.get("selected") or a.get("focused") != b.get("focused"):
            return False
        if skeleton(a.get("tree"), weights=True) != skeleton(b.get("tree"), weights=True):
            return False
        if not weights_close(a.get("tree"), b.get("tree")):
            return False
        if a.get("mode") == "floating" and not strict:
            # A floating layout remembers each window's and each stack's
            # frame across a rebuild, so its frames are the run's history,
            # not the seed's; the tree is what has to match.
            return True
        leaves = set(leaf_labels(a.get("tree")))
        for label in leaves:
            if not close(a["frames"].get(label), b["frames"].get(label)):
                return False
        return True

    def reset(self, entry, after, key=""):
        """Put the seed back before the next operation, as cheaply as is exact.

        Most operations either change nothing or are undone by reloading the
        layout saved when the seed was built; only when that does not give
        back the same tree, ratios, floats, selection and frames is the seed
        built again from nothing. Each way is counted, never compared.
        """
        subject = entry["subject"]
        if self.same_place(after, entry["pre"], strict=True):
            self.diag["kept"] += 1
            return None
        if self.same_place(dict(after, selected=subject, focused=subject), entry["pre"],
                           strict=True):
            self.ensure_subject(subject)
            if self.same_place(self.capture(), entry["pre"], strict=True):
                self.diag["kept"] += 1
                return None
        execute("load-layout", entry["file"])
        self.ensure_subject(subject)
        if self.same_place(self.capture(), entry["pre"]):
            self.diag["loaded"] += 1
            return None
        for attempt in range(2):
            state, _ = self.rebuild(entry["mode"], entry["seed"])
            self.diag["rebuilt"] += 1
            self.diag.setdefault("rebuilt_before", []).append(key)
            if self.same_place(state, entry["pre"]):
                execute("save-layout", entry["file"])
                return None
            self.diag["rebuild_drift"] += 1
        drift = "; ".join("%s %s" % d for d in diff_state(entry["pre"], state))
        self.notes.append("seed %s/%s could not be put back before %s: %s"
                          % (entry["mode"], entry["seed"], key, drift))
        return "the seed could not be put back exactly (%s)" % drift[:300]

    # ------------------------------------------------------------ chunks

    def matrix(self, mode, seeds, ops):
        """Every operation on every seed, in one mode at the current size."""
        if mode == "scrolling" and self.left_neighbour:
            raise HarnessError("scrolling cannot be measured with a display left of the main "
                               "display (%s): it parks off-screen columns onto that display, "
                               "whose desktop then takes the windows" % self.left_neighbour)
        self.launch_abcd()
        cells, seeds_out = {}, {}
        built = []
        for seed in seeds:
            t0 = time.time()
            crash = KNOWN_CRASH_SEEDS.get(mode, {}).get(seed)
            if crash and not self.include_crashers:
                seeds_out[seed] = {"skipped": "its recipe is expected to crash rift on this build: "
                                              + crash}
                say("%s/%s: skipped, its recipe crashes rift on this build" % (mode, seed))
                continue
            pre, statuses = self.rebuild(mode, seed)
            subject = SEEDS[seed]["subject"]
            seeds_out[seed] = {"pre": pre, "recipe": statuses, "subject": subject}
            same = next((s for s, p, subj in built
                         if subj == subject and self.same_place(p, pre)), None)
            if same:
                seeds_out[seed]["same_as"] = same
                say("%s/%s: same arrangement as %s, not run again" % (mode, seed, same))
                continue
            built.append((seed, pre, subject))
            path = os.path.join(WORK, "seed-%s-%s.ron" % (mode, seed))
            execute("save-layout", path)
            entry = {"pre": pre, "file": path, "subject": subject, "mode": mode, "seed": seed}
            ctx = self.ctx_for(mode, seed)
            after = pre
            for op in ops:
                if op["name"] == "set-layout-%s-and-back" % mode:
                    continue
                key = "%s/%s" % (seed, op["name"])
                if self.left_neighbour and op["name"] == "set-layout-scrolling-and-back":
                    cells[key] = {"skipped": "a display sits left of the main display (%s): "
                                             "scrolling would park columns onto it"
                                             % self.left_neighbour}
                    continue
                crash = KNOWN_CRASHES.get(mode, {}).get(op["name"])
                if crash and not self.include_crashers:
                    cells[key] = {"skipped": "expected to crash rift on this build: " + crash}
                    continue
                unreset = self.reset(entry, after, key)
                if unreset:
                    # Measured from anywhere but the seed, a cell says nothing
                    # about the operation; it is recorded as not run, and why.
                    cells[key] = {"skipped": unreset}
                    after = self.capture()
                    continue
                steps = op["steps"]
                if "skip-op" in self.inject and op["name"] in ("move-node-left", "rotate-90"):
                    steps = []
                try:
                    self.partial_steps = []
                    statuses, mids = self.do_steps(steps, ctx)
                    after = self.capture()
                except RiftCrashed as exc:
                    cells[key] = {"steps": self.partial_steps, "crashed": str(exc)}
                    self.recover()
                    pre2, _ = self.rebuild(mode, seed)
                    execute("save-layout", path)
                    after = pre2
                    continue
                cell = {"steps": statuses, "state": after}
                if mids:
                    cell["mids"] = mids
                lost = self.lost_windows(after)
                if lost:
                    # A window that left this desktop altogether -- scrolling
                    # parks an off-screen column beyond the screen's edge, and
                    # on the left that is another display -- is recorded where
                    # it went, and replaced so the next cell starts whole.
                    cell["left_desktop"] = lost
                    self.replace_windows(sorted(lost))
                    pre2, _ = self.rebuild(mode, seed)
                    execute("save-layout", path)
                    entry["pre"] = pre2 if self.same_place(pre2, pre) else entry["pre"]
                    after = pre2
                cells["%s/%s" % (seed, op["name"])] = cell
            say("%s/%s: %d operations in %.0fs (tree %s)" % (
                mode, seed, len(ops), time.time() - t0, render(pre.get("tree"))))
        gapped = self.gap_pass(mode, [s for s, _, _ in built])
        return {"seeds": seeds_out, "cells": cells, "gapped": gapped}

    def floating_by_cli(self):
        if "floating-by-rule" in self.inject:
            return False
        if getattr(self, "_cli_floating", None) is None:
            # Asked of a workspace index no desktop has, so that a CLI which
            # does accept the mode changes nothing: the CLI parses the mode
            # before it sends anything, and an unknown one never reaches rift.
            rc, _, err = execute("workspace", "set-layout", "--workspace-id", "999", "floating")
            self._cli_floating = rc == 0 or "Invalid layout mode" not in (err or "")
        return self._cli_floating

    def gap_pass(self, mode, seeds):
        """Each seed again with gaps that differ on every side."""
        o, i = GAPS_UNDER_TEST["outer"], GAPS_UNDER_TEST["inner"]
        execute("config", "set-outer-gaps", *[str(v) for v in o])
        execute("config", "set-inner-gaps", *[str(v) for v in i])
        self.gaps_changed = True
        out = {}
        try:
            for seed in seeds:
                execute("load-layout", os.path.join(WORK, "seed-%s-%s.ron" % (mode, seed)))
                self.ensure_subject(SEEDS[seed]["subject"])
                out[seed] = self.capture()
        finally:
            self.restore_gaps()
        return out

    def restore_gaps(self):
        g = self.orig_gaps
        execute("config", "set-outer-gaps", str(g["outer"]["top"]), str(g["outer"]["left"]),
                str(g["outer"]["bottom"]), str(g["outer"]["right"]))
        execute("config", "set-inner-gaps", str(g["inner"]["horizontal"]),
                str(g["inner"]["vertical"]))
        self.gaps_changed = False

    # ---------------------------------------------------------- display size

    def set_size(self, size):
        """Switch the main display's mode and wait until rift has laid out at it."""
        if self.current_mode() == size:
            return
        if size not in self.available:
            raise HarnessError("the main display has no %s mode (has %s)"
                               % (size, " ".join(sorted(self.available))))
        w, h = size.split("x")
        rc, out, err = run([GDTOOL, "setmode", w, h])
        if "-> ok" not in out:
            raise HarnessError("dtool setmode %s failed: %s" % (size, first_line(err or out)))
        deadline = time.time() + 20
        while time.time() < deadline:
            d = self.rift_main()
            if d and int(round(d["frame"]["size"]["width"])) == int(w):
                break
            time.sleep(0.3)
        else:
            raise HarnessError("rift never saw the main display at %s" % size)
        time.sleep(1.0)
        self.point_at_main()
        self.find_desktop()
        if self.windows:
            self.capture(timeout=6.0)

    def current_mode(self):
        return self.main_display_mode()[1]

    # ----------------------------------------------------------- teardown

    def teardown(self):
        """Put back everything the run changed, and say which of it would not go."""
        if not self.prepared:
            return True       # it stopped before changing anything
        if not rift_alive():
            self.notes.append("rift was dead at teardown (%s); restarted it" % panic_text())
            self.restored["rift"] = restart_rift()
        for label in list(self.windows):
            self.retire(label)
        for proc in self.procs:
            try:
                proc.terminate()
            except OSError:
                pass
        for app in self.apps_to_quit:
            run(["/usr/bin/killall", app])
        deadline = time.time() + 10
        while time.time() < deadline:
            left = [w for w in self.all_windows()
                    if (w.get("id") or {}).get("pid") in {p.pid for p in self.procs}
                    or w.get("app_name") in self.apps_to_quit]
            if not left:
                break
            time.sleep(0.3)
        else:
            for proc in self.procs:
                try:
                    proc.kill()
                except OSError:
                    pass
        self.restored["windows"] = not [w for w in self.all_windows()
                                        if (w.get("id") or {}).get("pid") in
                                        {p.pid for p in self.procs}]
        if hasattr(self, "orig_gaps"):
            try:
                self.restore_gaps()
            except Exception:
                pass
        if hasattr(self, "orig_rules"):
            execute("config", "set", "virtual_workspaces.workspace_rules",
                    json.dumps(self.orig_rules))
        try:
            cfg = self.config()
            self.restored["config"] = (
                cfg["settings"]["layout"]["gaps"] == self.orig_gaps
                and (cfg["virtual_workspaces"].get("workspace_rules") or []) == self.orig_rules)
        except Exception:
            self.restored["config"] = False
        try:
            if self.current_mode() != self.orig_mode:
                w, h = self.orig_mode.split("x")
                run([GDTOOL, "setmode", w, h])
                deadline = time.time() + 20
                while time.time() < deadline:
                    d = self.rift_main()
                    if d and int(round(d["frame"]["size"]["width"])) == int(w):
                        break
                    time.sleep(0.3)
            self.restored["display_mode"] = self.current_mode() == self.orig_mode
            self.restored["displays"] = run([GDTOOL, "list"])[1].splitlines() == self.dtool_list
        except Exception:
            self.restored["display_mode"] = False
        try:
            self.point_at_main()
            if self.created_workspace:
                # With the windows gone there is no key window on this display,
                # and workspace commands follow the active menu bar wherever it
                # went; remove_new_workspaces makes this display the target and
                # checks it before the destroy.
                remove_new_workspaces(self.space, {self.created_workspace})
            ws = query("workspaces", "--space-id", str(self.space)) or []
            active = next((w for w in ws if w.get("is_active")), None)
            if active and self.orig_mode_of_workspace and \
                    active.get("layout_mode") != self.orig_mode_of_workspace:
                execute("workspace", "set-layout", self.orig_mode_of_workspace)
                time.sleep(0.3)
                ws = query("workspaces", "--space-id", str(self.space)) or []
            now = [(w.get("name"), w.get("layout_mode"), w.get("is_active")) for w in ws]
            self.restored["workspaces"] = now == self.orig_workspaces
            if not self.restored["workspaces"]:
                self.notes.append("workspaces were %s, now %s" % (self.orig_workspaces, now))
        except Exception as exc:
            self.restored["workspaces"] = False
            self.notes.append("workspace restore failed: %s" % exc)
        if getattr(self, "others_at_start", None):
            try:
                fixed = self.restore_other_desktops()
                if fixed:
                    self.notes.append("another display's desktop was switched by mistake and put "
                                      "back: %s" % "; ".join(fixed))
                self.restored["other_desktops"] = not [
                    s for s, (_, m) in self.others_at_start.items()
                    if (self.other_desktop_modes().get(s) or (None, m))[1] != m]
            except Exception as exc:
                self.restored["other_desktops"] = False
                self.notes.append("could not check the other displays' desktops: %s" % exc)
        if getattr(self, "shown_at_start", None) not in (None, self.space):
            ok = self.show_desktop(self.shown_at_start)
            self.restored["desktop_shown"] = ok
        # macOS 27 reaps empty desktops after some reconfigurations; a mode
        # change is one, and the desktop measured on is empty again by now.
        now = self.desktop_lists()
        self.restored["desktops"] = now == self.desktops_at_start
        if not self.restored["desktops"]:
            self.notes.append("desktops were %s, now %s" % (self.desktops_at_start, now))
        for name in os.listdir(WORK) if os.path.isdir(WORK) else []:
            if name.startswith("seed-"):
                try:
                    os.remove(os.path.join(WORK, name))
                except OSError:
                    pass
        return all(self.restored.values())

    # ------------------------------------------------------------- header

    def header(self):
        # Which screen the run measured, without the ids that renumber: the
        # main display's name and mode, its visible frame, and where every
        # other display sits. The scrolling layout parks off-screen columns
        # beyond the screen's edge, and on the left that is another display,
        # so the other displays are part of what was measured.
        others = []
        for line in run([GDTOOL, "list"])[1].splitlines():
            parts = line.split()
            if len(parts) >= 2 and "main=1" not in line:
                others.append(parts[1])
        main = self.rift_main() or {}
        return {
            "rift": self.version,
            "display": {"name": main.get("name"), "mode": self.current_mode(),
                        "visible": list(self.visible), "others": sorted(others)},
            "config": self.config_seen,
        }


# --------------------------------------------------------------- scenarios

def sized(g, state):
    state["visible"] = list(g.visible)
    return state


def scenario_per_size(g, large, small):
    """A tree carried from one screen size to another and back (LE-02, LE-03, LE-17).

    A workspace keeps a tree per screen size. A new size copies the current
    split as it is; going back reuses the stored tree only if its shape still
    matches, and each size keeps its own ratios. Every recorded tree must
    hold one leaf per window (LE-01).
    """
    out = {}
    g.launch_abcd()
    # bsp's stack recipe joins C with D, which crashes this build (README);
    # bsp has no stacks anyway, and its spiral is what carries a nested split.
    for mode, seed in (("bsp", "row"), ("traditional", "stack")):
        seq = []
        g.set_size(large)
        state, _ = g.rebuild(mode, seed)
        g.focus("A")
        execute("window", "resize-grow")
        execute("window", "resize-grow")
        seq.append(("at-large", sized(g, g.capture())))
        g.set_size(small)
        seq.append(("to-small", sized(g, g.capture(6.0))))
        g.focus("B")
        execute("layout", "move-node", "left")
        g.focus("A")
        execute("window", "resize-shrink")
        seq.append(("small-edited", sized(g, g.capture())))
        g.set_size(large)
        seq.append(("back-to-large", sized(g, g.capture(6.0))))
        g.set_size(small)
        seq.append(("back-to-small", sized(g, g.capture(6.0))))
        g.set_size(large)
        seq.append(("large-again", sized(g, g.capture(6.0))))
        out[mode] = seq
    return {"steps": {m: [[name, st] for name, st in seq] for m, seq in out.items()}}


def scenario_limits(g):
    """The ratio clamp, balance in thirds, and master ratio limits.

    bsp clamps every split to [0.05, 0.95]; the windows here declare no
    minimum, so a boundary that stops short of the clamp is the window
    server's floor for a titled window, which the frames show (README).
    """
    out = {}
    g.launch_abcd()
    for mode in ("bsp", "traditional"):
        g.rebuild(mode, "row")
        g.focus("A")
        for _ in range(25):
            execute("window", "resize-grow", "--orientation", "horizontal")
        grown = g.capture()
        for _ in range(50):
            execute("window", "resize-shrink", "--orientation", "horizontal")
        shrunk = g.capture()
        for _ in range(25):
            execute("window", "resize-grow", "--orientation", "vertical")
        tall = g.capture()
        out["clamp-" + mode] = {"grown": grown, "shrunk": shrunk, "tall": tall}
    # Balance a row of three: thirds, as yabai's equalize does (LE-11).
    g.set_tiled("D", False)
    for mode in ("bsp", "traditional"):
        g.set_mode(mode)
        g.retile(("A", "B", "C"))
        if mode == "bsp":
            g.focus("C")
            execute("layout", "toggle-orientation")
        g.focus("A")
        execute("window", "resize-grow")
        execute("window", "resize-grow")
        before = g.capture()
        execute("layout", "balance")
        out["thirds-" + mode] = {"before": before, "balanced": g.capture()}
    g.set_tiled("D", True)
    g.set_mode("master_stack")
    g.retile()
    up = []
    for _ in range(6):
        execute("layout", "adjust-master-ratio", "0.1")
        up.append(g.capture())
    down = []
    for _ in range(12):
        execute("layout", "adjust-master-ratio", "--", "-0.1")
    down.append(g.capture())
    out["master-ratio"] = {"up": up[-1], "down": down[-1], "first-up": up[0]}
    return out


def scenario_min_size(g):
    """Windows that refuse a size (LE-05, LE-06, LE-07).

    Calculator keeps its own size: in a row it leaves a hole, in a column of
    four its slot is shorter than it will go, and rift must lay it out at the
    size it insists on and have its neighbours give way rather than be
    covered. laggyapp answers late, the way a heavy renderer does, and a late
    answer looks just like a refusal: rift learns a minimum only from a
    second refused write, never from a slow app's old size.
    """
    out = {}
    g.launch_abcd()
    if run(["/usr/bin/pgrep", "-x", "Calculator"])[1].strip():
        g.notes.append("Calculator was already running; its part was skipped")
    else:
        g.apps_to_quit.append("Calculator")
        g.launch("calc", None, app="Calculator",
                 start=lambda: run(["/usr/bin/open", "-a", "Calculator"]))
        g.set_mode("traditional")
        g.only_tiled(("A", "B", "calc", "D"))
        row = g.capture(5.0)
        g.focus("A")
        execute("layout", "toggle-orientation")
        column = g.capture(6.0)
        time.sleep(1.5)
        column_later = g.capture(6.0)
        execute("layout", "balance")
        balanced = g.capture(6.0)
        out["calculator"] = {"row": row, "column": column, "column-later": column_later,
                             "balanced": balanced, "min_size": g.min_sizes()}
        g.set_tiled("calc", False)
    g.launch("slow", [GLAGGY, "120", "60"])
    g.set_mode("bsp")
    g.only_tiled(("A", "B", "slow"))
    first = g.capture(5.0)
    g.focus("slow")
    for _ in range(4):
        execute("window", "resize-grow")
        execute("window", "resize-shrink", "--orientation", "vertical")
    g.capture(5.0)
    time.sleep(1.5)
    out["slow-app"] = {"tiled": first, "after-resizes": g.capture(6.0),
                       "min_size": g.min_sizes()}
    return out


def only_tiled(g, labels):
    """Exactly these windows tiled, in this order, and every other one floating."""
    for label in list(g.windows):
        if label not in labels and not g.set_tiled(label, False):
            raise HarnessError("could not float %s" % label)
    g.retile(labels)


Guest.only_tiled = only_tiled


def min_sizes_of(g):
    out = {}
    for w in query("windows", "--space-id", str(g.space)) or []:
        label = g.lab(w.get("id"))
        if label in g.windows and w.get("min_size"):
            m = w["min_size"]
            out[label] = [int(round(m.get("width", 0))), int(round(m.get("height", 0)))]
    return out


Guest.min_sizes = min_sizes_of


def scenario_ghost(g):
    """A window ordered out without closing is untiled at the next arrange and
    must not come back at a bsp/stack toggle (LE-04; memory ghost-rule-lives-at-arrange)."""
    g.launch_abcd()
    g.rebuild("bsp", "row")
    before = g.capture()
    os.kill(g.windows["C"]["pid"], signal.SIGUSR1)    # order out, not close
    time.sleep(1.5)
    execute("layout", "balance")                     # an arrange, whatever else happens
    ghosted = g.capture(5.0)
    execute("workspace", "toggle-layout", "bsp", "stack")
    in_stack = g.capture(5.0)
    execute("workspace", "toggle-layout", "bsp", "stack")
    back = g.capture(5.0)
    os.kill(g.windows["C"]["pid"], signal.SIGUSR2)    # order back in
    time.sleep(1.5)
    returned = g.capture(5.0)
    return {"before": before, "ordered-out": ghosted, "toggled-to-stack": in_stack,
            "toggled-back": back, "ordered-in": returned}


def scenario_bsp_unjoin_crash(g):
    """The bsp unjoin crash, on purpose (opt-in: it takes rift down).

    bsp's own `unjoin`, which `consume-or-expel-window` falls through to
    whenever the selected leaf has a grandparent, detaches the parent and
    hangs the windows' new leaves off the grandparent; the next snapshot of
    the tree finds a node with no metadata and the reactor panics. Each
    command is tried on a fresh four-window spiral with B selected, and
    rift is brought back after it. Expected today: both crash.
    """
    out = {}
    for subject, argv in (("B", ["layout", "unjoin"]),
                          ("B", ["layout", "consume-or-expel-window", "left"]),
                          ("C", ["layout", "join-window", "right"])):
        if not g.windows:
            g.launch_abcd()
        pre, _ = g.rebuild("bsp", "row")
        g.ensure_subject(subject)
        pre = g.capture()
        rc, text, err = execute(*argv)
        time.sleep(1.5)
        entry = {"pre": pre, "rc": rc}
        if rift_alive() and query("displays"):
            entry["crashed"] = False
            entry["after"] = g.capture()
        else:
            entry["crashed"] = True
            entry["panic"] = panic_text()
            g.recover()
        out["%s on %s" % (" ".join(argv), subject)] = entry
    return out


SCENARIOS = {"limits": scenario_limits, "min-size": scenario_min_size, "ghost": scenario_ghost,
             "bsp-unjoin-crash": scenario_bsp_unjoin_crash}
CRASH_SCENARIOS = ("bsp-unjoin-crash",)


def guest_chunk(args, spec):
    """One chunk, start to finish, with the guest put back at the end whatever happened."""
    g = Guest(args)
    g.include_crashers = bool(spec.get("include_crashers"))
    result = {"harness": "layout-ops", "format": FORMAT, "chunk": spec["name"],
              "kind": spec["kind"], "complete": False}
    status = 0
    try:
        g.preflight()
        g.set_size(spec["size"])
        result["header"] = g.header()
        result["size"] = spec["size"]
        want = spec.get("expect_display")
        have = result["header"]["display"]
        if want and any(have.get(k) != v for k, v in want.items()):
            # Other harnesses attach and detach displays; a different screen
            # would make every frame a finding, so say so before measuring.
            raise HarnessError("the screen is not the one the baseline was recorded on: %s, "
                               "expected %s" % (result["header"]["display"], want))
        # Always in a workspace of the harness's own: the desktop's workspace
        # is never switched to another mode, and floating mode, which this
        # build's CLI cannot reach, is reachable by a rule naming only it.
        g.make_own_workspace()
        t0 = time.time()
        if spec["kind"] == "matrix":
            wanted = spec.get("ops")
            ops = [o for o in OPS if not wanted or o["name"] in wanted]
            result["mode"] = spec["mode"]
            result["body"] = g.matrix(spec["mode"], spec["seeds"], ops)
            result["lever"] = g.lever
        elif spec["scenario"] == "per-size":
            result["body"] = scenario_per_size(g, spec["size"], spec["other"])
        else:
            result["body"] = SCENARIOS[spec["scenario"]](g)
        result["complete"] = True
        say("chunk %s done in %.0fs" % (spec["name"], time.time() - t0))
    except HarnessError as exc:
        result["aborted"] = str(exc)
        say("ABORTED: %s" % exc)
        status = 3
    except RiftCrashed as exc:
        # Somewhere no cell expected it. Bring rift back before anything
        # else, so the teardown and the next harness find a window manager.
        result["aborted"] = "rift crashed: %s" % exc
        say("ABORTED: rift crashed: %s" % exc)
        restart_rift()
        status = 3
    except Exception as exc:     # a crash must still put the guest back
        import traceback
        traceback.print_exc()
        result["aborted"] = "%s: %s" % (type(exc).__name__, exc)
        status = 3
    finally:
        try:
            ok = g.teardown()
        except Exception as exc:
            ok = False
            g.notes.append("teardown crashed: %s" % exc)
        result["restored"] = g.restored
        result["notes"] = g.notes
        result["diag"] = g.diag
        if not ok:
            say("GUEST NOT RESTORED: %s" % json.dumps(g.restored, sort_keys=True))
            status = status or 1
    return status, result


def display_showing(space):
    return next((d for d in query("displays") or [] if d.get("space") == space), None)


def remove_new_workspaces(space, names):
    """Destroy the named, empty workspaces of one shown desktop, leaving its own active.

    Workspace commands act on the display whose menu bar is active, so that
    display is made active first (focusing one of its windows, or clicking
    its empty desktop) and checked again before every destroy: a destroy
    that reached another display would take one of its workspaces instead.
    """
    removed = []
    d = display_showing(space)
    if not d:
        return removed
    ws = query("workspaces", "--space-id", str(space)) or []
    home = next((w for w in ws if w.get("name") not in names and w.get("is_active")), None) \
        or next((w for w in ws if w.get("name") not in names), None)

    def target():
        x = display_showing(space)
        if x and x.get("is_active_context"):
            return True
        wins = query("windows", "--space-id", str(space)) or []
        if wins:
            w = wins[0]
            execute("window", "focus", "--window-id",
                    json.dumps({"pid": w["id"]["pid"], "idx": w["id"]["idx"]}))
        else:
            f = x["frame"]
            run([GMTOOL, "click", int(f["origin"]["x"] + f["size"]["width"] / 2),
                 int(f["origin"]["y"] + f["size"]["height"] / 2)])
        for _ in range(15):
            time.sleep(0.2)
            x = display_showing(space)
            if x and x.get("is_active_context"):
                return True
        return False
    for _ in range(len(names) + 2):
        ws = query("workspaces", "--space-id", str(space)) or []
        doomed = next((w for w in ws if w.get("name") in names and not w.get("window_count")),
                      None)
        if not doomed:
            break
        if not target():
            say("could not make desktop %s's display the command target; stopping" % space)
            break
        execute("workspace", "switch", str(doomed["index"]))
        time.sleep(0.4)
        active = next((w for w in query("workspaces", "--space-id", str(space)) or []
                       if w.get("is_active")), {})
        if active.get("name") != doomed["name"] or not target():
            say("workspace %r did not become active on desktop %s; stopping" % (doomed["name"],
                                                                               space))
            break
        execute("workspace", "destroy")
        time.sleep(0.4)
        if any(w.get("name") == doomed["name"]
               for w in query("workspaces", "--space-id", str(space)) or []):
            say("workspace %r is still on desktop %s; stopping" % (doomed["name"], space))
            break
        removed.append(doomed["name"])
    if home:
        now = query("workspaces", "--space-id", str(space)) or []
        mine = next((w for w in now if w.get("name") == home.get("name")), None)
        if mine and not mine.get("is_active") and target():
            execute("workspace", "switch", str(mine["index"]))
    return removed


def guest_remove_workspaces(args):
    """Remove the empty "Workspace N" workspaces a failed run of this harness left on a desktop."""
    status = 0
    for item in args.remove_workspaces:
        space = int(item)
        ws = query("workspaces", "--space-id", str(space)) or []
        names = {w.get("name") for w in ws
                 if str(w.get("name") or "").startswith("Workspace ") and not w.get("window_count")}
        say("desktop %s: %d workspace(s) before: %s" % (space, len(ws),
                                                         [w.get("name") for w in ws]))
        removed = remove_new_workspaces(space, names)
        after = query("workspaces", "--space-id", str(space)) or []
        say("desktop %s: removed %d; now %s" % (space, len(removed),
                                                [(w.get("name"), w.get("layout_mode"),
                                                  w.get("is_active"), w.get("window_count"))
                                                 for w in after]))
        if any(w.get("name") in names for w in after):
            status = 1
    for x in query("displays") or []:
        if x.get("frame", {}).get("origin", {}).get("x") in (0, 0.0):
            f = x["frame"]
            run([GMTOOL, "move", int(f["origin"]["x"] + f["size"]["width"] / 2),
                 int(f["origin"]["y"] + f["size"]["height"] / 2)])
    return status


def guest_restore_mode(args):
    """Put one desktop's workspace back to a layout mode a harness run switched by mistake.

    rift's workspace commands act on the display under the pointer, so the
    pointer goes to the display showing the desktop, and back afterwards.
    """
    status = 0
    for item in args.restore_mode:
        space, mode = item.split("=")
        d = next((x for x in query("displays") or [] if str(x.get("space")) == space), None)
        if not d:
            say("desktop %s is not shown on any display; left alone" % space)
            status = 1
            continue
        f = d["frame"]
        run([GMTOOL, "move", int(f["origin"]["x"] + f["size"]["width"] / 2),
             int(f["origin"]["y"] + f["size"]["height"] / 2)])
        time.sleep(0.4)
        execute("workspace", "set-layout", mode)
        time.sleep(0.8)
        ws = query("workspaces", "--space-id", space) or []
        now = next((w.get("layout_mode") for w in ws if w.get("is_active")), None)
        say("desktop %s: %s" % (space, "now %s" % now if now == mode else "STILL %s" % now))
        status = status or (0 if now == mode else 1)
    for x in query("displays") or []:
        if x.get("frame", {}).get("origin", {}).get("x") in (0, 0.0):
            f = x["frame"]
            run([GMTOOL, "move", int(f["origin"]["x"] + f["size"]["width"] / 2),
                 int(f["origin"]["y"] + f["size"]["height"] / 2)])
    return status


def pending_cleanups():
    """Repairs a run could not finish, left as requests for the next run to carry out.

    A request is a file `cleanup-*.json` in the guest's work directory naming
    one desktop whose empty "Workspace N" workspaces a failed run of this
    harness left behind; the next run removes them under its own lock before
    measuring anything, and deletes the request.
    """
    if not os.path.isdir(WORK):
        return
    for name in sorted(os.listdir(WORK)):
        if not (name.startswith("cleanup-") and name.endswith(".json")):
            continue
        path = os.path.join(WORK, name)
        try:
            with open(path) as fh:
                req = json.load(fh)
            space = int(req["remove_workspaces"])
        except (OSError, ValueError, KeyError):
            os.remove(path)
            continue
        ws = query("workspaces", "--space-id", str(space)) or []
        names = {w.get("name") for w in ws
                 if str(w.get("name") or "").startswith("Workspace ") and not w.get("window_count")}
        removed = remove_new_workspaces(space, names) if names else []
        left = [w.get("name") for w in query("workspaces", "--space-id", str(space)) or []]
        say("cleanup %s: desktop %s, removed %d, now %s" % (name, space, len(removed), left))
        os.remove(path)


def guest_main(args):
    if args.restore_mode:
        return guest_restore_mode(args)
    if args.remove_workspaces:
        return guest_remove_workspaces(args)
    try:
        pending_cleanups()
    except Exception as exc:
        say("cleanup failed: %s" % exc)
    if args.plan:
        specs = json.loads(args.plan)
    else:
        specs = [{"name": args.chunk_name, "kind": args.kind, "mode": args.mode,
                  "size": args.size, "other": args.other, "scenario": args.scenario,
                  "seeds": (args.seeds or "").split(","),
                  "ops": args.ops.split(",") if args.ops else None}]
    results, status = [], 0
    started = time.time()
    for spec in specs:
        # A run may hold the shared guest for ten minutes at most. A chunk
        # that would not finish inside nine is left for a later run.
        if results and time.time() - started + estimate(spec) > 540:
            say("deferring %s: this run has used %.0fs" % (spec["name"], time.time() - started))
            results.append({"chunk": spec["name"], "complete": False, "restored": {},
                            "aborted": "deferred: the run's time budget"})
            continue
        code, rec = guest_chunk(args, spec)
        results.append(rec)
        status = status or code
        if not all(rec.get("restored", {}).values()):
            say("stopping: the guest was not put back after %s" % spec["name"])
            break
    path = os.path.join(WORK, "result-%s.json" % args.run_id)
    os.makedirs(WORK, exist_ok=True)
    with open(path, "w") as fh:
        json.dump({"group": results} if args.plan else results[0], fh, sort_keys=True)
    say("result in %s" % path)
    return status


# ==================================================================== host

def vm(script, *args):
    return [os.path.join(REPO, "scripts", script)] + list(args)


_RUN_SEQ = [0]


def start_group(chunks, extra=(), log=None):
    """Queue one locked run of several chunks; finish_group waits for it."""
    _RUN_SEQ[0] += 1
    run_id = "%d-%d-%d" % (int(time.time()), os.getpid(), _RUN_SEQ[0])
    plan = json.dumps(chunks, sort_keys=True)
    argv = ["--guest", "--run-id", run_id, "--plan", plan] + list(extra)
    env = dict(os.environ, HX_LOCK_WAIT=os.environ.get("HX_LOCK_WAIT", "14400"),
               HX_TIMEOUT=os.environ.get("HX_TIMEOUT", "900"))
    command = vm("vm-exec", "--push", os.path.join(HERE, "fixtures", LOWIN_SRC_NAME),
                 os.path.join(HERE, "run.py"), *argv)
    print("layout-ops: queued %s" % ", ".join(c["name"] for c in chunks), flush=True)
    out = open(log, "w") if log else None
    proc = subprocess.Popen(command, cwd=REPO, env=env, stdout=out,
                            stderr=subprocess.STDOUT if out else None)
    return {"chunks": chunks, "run_id": run_id, "proc": proc, "t0": time.time(), "log": log,
            "out": out}


def finish_group(handle):
    """Wait for a queued run, fetch its recordings, and stop loudly on a dirty guest."""
    proc, chunks, run_id = handle["proc"], handle["chunks"], handle["run_id"]
    proc.wait()
    if handle["out"]:
        handle["out"].close()
        with open(handle["log"]) as fh:
            for line in fh:
                print("    | " + line.rstrip())
        os.remove(handle["log"])
    fetched = subprocess.run(vm("vm-ssh", "cat %s/result-%s.json && rm -f %s/result-%s.json"
                                % (WORK, run_id, WORK, run_id)),
                             capture_output=True, text=True)
    try:
        results = json.loads(fetched.stdout)["group"]
    except (ValueError, KeyError):
        raise SystemExit("layout-ops: %s left no recording in the guest (vm-exec exit %s)"
                         % (", ".join(c["name"] for c in chunks), proc.returncode))
    seconds = round(time.time() - handle["t0"])
    for result in results:
        result["_exit"] = proc.returncode
        result["_seconds"] = seconds
        broken = sorted(k for k, v in (result.get("restored") or {}).items() if not v)
        if broken:
            # Loudly, and no further chunk: the next harness in the queue would
            # be measuring what this one left behind.
            print("\n!!! layout-ops: THE GUEST WAS NOT PUT BACK after %s: %s\n!!! notes: %s\n"
                  % (result.get("chunk"), ", ".join(broken), result.get("notes")), flush=True)
            raise SystemExit(4)
    return results


def run_group(chunks, extra=()):
    """One locked run of several chunks in the guest; returns their recordings."""
    return finish_group(start_group(chunks, extra))


def run_groups(groups, extra, queue_all):
    """Each group's recordings in turn, as an iterator.

    The guest's lock is first come, first served, so a run waits for every
    run queued before it. One after another, each of a baseline's runs waits
    a whole turn of the queue; with `--queue-all` every run is queued at
    once and they come up one after the other.
    """
    if not queue_all:
        for group in groups:
            yield group, run_group(group, extra)
        return
    handles = []
    for n, group in enumerate(groups):
        log = "/tmp/layout-ops-%d-%d.log" % (os.getpid(), n)
        handles.append((group, start_group(group, extra, log)))
        time.sleep(1.5)       # tickets in plan order
    for group, handle in handles:
        yield group, finish_group(handle)


def run_chunk(chunk, extra=()):
    return run_group([chunk], extra)[0]


# A locked run should stay well inside the guest's ten-minute budget. These
# are measured costs (seconds), used only to pack chunks into runs.
SECONDS_PER_CELL = 0.55
SCENARIO_SECONDS = {"per-size": 150, "limits": 100, "min-size": 60, "ghost": 40,
                    "bsp-unjoin-crash": 120}
RUN_BUDGET = 530


def estimate(chunk):
    if chunk["kind"] == "matrix":
        return 40 + SECONDS_PER_CELL * len(chunk["seeds"]) * len(chunk.get("ops") or OPS)
    return SCENARIO_SECONDS.get(chunk["scenario"], 120)


def groups_of(chunks):
    """Chunks packed into runs of at most RUN_BUDGET seconds, in plan order.

    The guest is shared by a dozen harnesses and its lock is not a queue, so
    every run costs a wait; fewer, fuller runs (each well under the ten
    minutes a run may hold the guest) finish a baseline sooner.
    """
    groups, cur, spent = [], [], 0
    for chunk in chunks:
        cost = estimate(chunk)
        if cur and spent + cost > RUN_BUDGET:
            groups.append(cur)
            cur, spent = [], 0
        cur.append(chunk)
        spent += cost
    if cur:
        groups.append(cur)
    return groups


def version_dir(version):
    return version.replace("rift ", "").strip()


def write_json(path, obj):
    """Sorted keys, one state per line: deterministic, and readable in a diff."""
    compact = {}

    def mark(value):
        token = "@@%d@@" % len(compact)
        compact[token] = json.dumps(value, sort_keys=True)
        return token
    obj = json.loads(json.dumps(obj))
    body = obj.get("body") if isinstance(obj, dict) else None
    if isinstance(body, dict):
        for key in ("cells", "gapped"):
            for k, v in list((body.get(key) or {}).items()):
                body[key][k] = mark(v)
        for k, v in list((body.get("seeds") or {}).items()):
            body["seeds"][k] = mark(v)
        if "cells" not in body:
            for k, v in list(body.items()):
                body[k] = mark(v)
    text = json.dumps(obj, sort_keys=True, indent=1)
    for token, value in compact.items():
        text = text.replace(json.dumps(token), value)
    with open(path, "w") as fh:
        fh.write(text + "\n")


def clean_for_baseline(result):
    """What goes into a golden: no timings, no run ids, nothing a rerun changes.

    `settle` says whether a reading was taken at rest or after waiting out a
    window that never reached its slot, which is worth printing and not worth
    a spurious diff; `diag` counts how each cell was reset.
    """
    def strip(obj):
        if isinstance(obj, dict):
            return {k: strip(v) for k, v in obj.items() if k != "settle"}
        if isinstance(obj, list):
            return [strip(v) for v in obj]
        return obj
    return strip({k: v for k, v in result.items()
                  if not k.startswith("_") and k not in ("notes", "diag", "restored")})


# ------------------------------------------------------- tree arithmetic

KIND = {"horizontal": "h", "vertical": "v", "horizontal_stack": "hs", "vertical_stack": "vs"}


def canon(tree):
    """A region holding a single window, read as that window.

    master_stack's master and stack are containers with a role. With one
    window in the master, 0.5.10-plus.9 sometimes put the window itself in
    the region's place, and the merged engine always keeps the container.
    Both draw the same, and the container's weight is the one that shapes
    anything on screen.
    """
    if tree and tree.get("type") == "container" and tree.get("role"):
        kids = tree.get("children") or []
        if len(kids) == 1 and kids[0].get("type") == "window":
            out = dict(kids[0])
            out["role"] = tree["role"]
            out.pop("weight", None)
            if tree.get("weight") is not None:
                out["weight"] = tree["weight"]
            return out
    return tree


def render(tree, weights=False):
    tree = canon(tree)
    if not tree:
        return "-"
    t = tree.get("type")
    if t == "window":
        s = str(tree.get("window"))
    elif t == "placeholder":
        s = "_"
    else:
        s = KIND.get(tree.get("kind"), str(tree.get("kind"))) + "(" + " ".join(
            render(c, weights) for c in tree.get("children") or []) + ")"
    if tree.get("role"):
        s = "%s:%s" % (tree["role"], s)
    if weights and tree.get("weight") is not None:
        s += "~%.2f" % tree["weight"]
    return s


def skeleton(tree, weights=False):
    """The tree without geometry: types, kinds, roles, leaves and nesting."""
    tree = canon(tree)
    if not tree:
        return None
    return (tree.get("type"), tree.get("kind"), tree.get("role"), tree.get("window"),
            tuple(skeleton(c) for c in tree.get("children") or []))


def weights_close(a, b, in_stack=False):
    """Every split within tolerance, read as shares of its container.

    Only the proportions between siblings shape anything on screen, so the
    weights are compared as shares: the merged engine scales a container's
    weights to sum to its child count where 0.5.10-plus.9 summed them to its
    leaf count, and h(A~1 B~1 h(C D)~2) is h(A~0.75 B~0.75 h(C D)~1.5). An
    only child's weight shapes nothing. Neither do a stack's members': a
    stack draws each at the whole stack's frame, and stack mode's insertion
    leaves them at 1, 1, 0.5, 0.5 and a toggle evens them out, which is not a
    change anyone could see.
    """
    a, b = canon(a), canon(b)
    if not a or not b:
        return a == b
    ka = [canon(c) for c in a.get("children") or []]
    kb = [canon(c) for c in b.get("children") or []]
    if len(ka) != len(kb):
        return False
    stacked = str(a.get("kind") or "").endswith("_stack")
    if not stacked and not shares_close([c.get("weight") for c in ka],
                                        [c.get("weight") for c in kb]):
        return False
    return all(weights_close(x, y, stacked) for x, y in zip(ka, kb))


def shares_close(wa, wb):
    """Two sets of sibling weights, b scaled to a's total, within tolerance."""
    if any((x is None) != (y is None) for x, y in zip(wa, wb)):
        return False
    pairs = [(x, y) for x, y in zip(wa, wb) if x is not None]
    if len(pairs) < 2:
        return True
    total_a, total_b = sum(x for x, _ in pairs), sum(y for _, y in pairs)
    if total_a <= 0 or total_b <= 0:
        return all(abs(x - y) <= WEIGHT_TOLERANCE for x, y in pairs)
    scale = total_a / total_b
    return all(abs(x - y * scale) <= WEIGHT_TOLERANCE for x, y in pairs)


def leaf_labels(tree):
    out = []

    def walk(n):
        if not n:
            return
        if n.get("window"):
            out.append(n["window"])
        for c in n.get("children") or []:
            walk(c)
    walk(tree)
    return out


def stack_groups(tree):
    groups = {}

    def under(n):
        out = [n["window"]] if n.get("window") else []
        for c in n.get("children") or []:
            out += under(c)
        return out

    def walk(n, k=[0]):
        if not n:
            return
        if str(n.get("kind") or "").endswith("_stack"):
            k[0] += 1
            for w in under(n):
                groups[w] = k[0]
            return
        for c in n.get("children") or []:
            walk(c)
    walk(tree)
    return groups


def selected_path(tree):
    if not tree:
        return None
    if tree.get("selected"):
        return render(tree)
    for c in tree.get("children") or []:
        s = selected_path(c)
        if s:
            return s
    return None


# ------------------------------------------------------------ invariants

def invariants(state, ctx):
    """What must hold of any recorded state, whatever the baseline said."""
    out = []
    if not state or "error" in state:
        return ["no layout could be read"] if state else []
    tree = state.get("tree")
    leaves = leaf_labels(tree)
    floating = set(state.get("floating") or [])
    for label in sorted(set(leaves)):
        if leaves.count(label) > 1:
            out.append("LE-01: %s holds %d leaves" % (label, leaves.count(label)))
    if state.get("mode") != "floating":
        # In floating mode the layout's own tree holds the windows, and every
        # one of them is a float as well: that is what the mode is.
        for label in sorted(set(leaves) & floating):
            out.append("%s is both tiled and floating" % label)
    for label in ctx.get("windows", ()):
        if label not in leaves and label not in floating and label not in ctx.get("may_leave", ()):
            out.append("%s is neither tiled nor floating" % label)
    if state.get("foreign"):
        out.append("a window that is not the harness's is in the tree: %s" % state["foreign"])
    mode = state.get("mode")
    if mode == "bsp":
        def walk(n):
            w = n.get("weight") if n else None
            if w is not None and not (0.05 - WEIGHT_TOLERANCE <= w <= 0.95 + WEIGHT_TOLERANCE):
                out.append("bsp ratio %.3f outside [0.05, 0.95]" % w)
            for c in (n or {}).get("children") or []:
                walk(c)
        walk(tree)
    if mode in ("floating",) or ctx.get("geometry") is False:
        return out
    frames = state.get("frames") or {}
    vw, vh = state.get("visible") or ctx["visible"]
    gaps = ctx["gaps"]
    ot, ol, ob, orr = (gaps["outer"][k] for k in ("top", "left", "bottom", "right"))
    gx, gy = gaps["inner"]["horizontal"], gaps["inner"]["vertical"]
    area = (ol, ot, vw - orr, vh - ob)
    off_target = set()

    def targets(n):
        if not n:
            return
        if n.get("window") and n.get("target") is not None:
            off_target.add(n["window"])
        for c in n.get("children") or []:
            targets(c)
    targets(tree)
    on_screen = {}
    for label in set(leaves):
        f = frames.get(label)
        if not f:
            continue
        x, y, w, h = f
        if x + w <= 0 or x >= vw:
            continue        # parked beyond the screen edge (scrolling)
        on_screen[label] = f
    groups = stack_groups(tree)
    labels = sorted(on_screen)
    for i, a in enumerate(labels):
        for b in labels[i + 1:]:
            if a in groups and groups.get(b) == groups[a]:
                continue
            ax, ay, aw, ah = on_screen[a]
            bx, by, bw, bh = on_screen[b]
            ox = min(ax + aw, bx + bw) - max(ax, bx)
            oy = min(ay + ah, by + bh) - max(ay, by)
            if ox > TOLERANCE and oy > TOLERANCE:
                why = " (one of them refused its slot)" if a in off_target or b in off_target else ""
                out.append("tiled %s and %s overlap by %dx%d%s" % (a, b, ox, oy, why))
    if mode == "scrolling":
        return out
    for label in labels:
        x, y, w, h = on_screen[label]
        if label in off_target:
            continue
        if x < area[0] - TOLERANCE or y < area[1] - TOLERANCE or \
                x + w > area[2] + TOLERANCE or y + h > area[3] + TOLERANCE:
            out.append("tiled %s at %s is outside the tiling area %s" % (label, f_str(on_screen[label]), list(area)))
    if not off_target and ctx.get("check_gaps", True):
        tiles = {}
        for label in labels:
            tiles.setdefault(groups.get(label, label), (label, on_screen[label]))
        rects = [r for _, r in tiles.values()]
        names = {id(r): label for label, r in tiles.values()}
        for r in rects:
            x, y, w, h = r
            edges = (("left", x, area[0], lambda o: o[0] + o[2] + gx, 1),
                     ("right", x + w, area[2], lambda o: o[0] - gx, 1),
                     ("top", y, area[1], lambda o: o[1] + o[3] + gy, 0),
                     ("bottom", y + h, area[3], lambda o: o[1] - gy, 0))
            for name, pos, bound, facing, vertical in edges:
                if abs(pos - bound) <= TOLERANCE:
                    continue
                ok = False
                for o in rects:
                    if o is r:
                        continue
                    if vertical:
                        overlap = min(y + h, o[1] + o[3]) - max(y, o[1])
                    else:
                        overlap = min(x + w, o[0] + o[2]) - max(x, o[0])
                    if overlap > TOLERANCE and abs(facing(o) - pos) <= TOLERANCE:
                        ok = True
                        break
                if not ok:
                    out.append("%s at %s: %s edge is neither at the outer gap nor an inner gap "
                               "from a neighbour" % (names[id(r)], f_str(r), name))
    return out


def f_str(f):
    return "(%s)" % ",".join(str(v) for v in f)


# ------------------------------------------------------------ comparison

REGRESSION = "REGRESSION"
REVIEW = "REVIEW"


def chunk_states(rec):
    """Every recorded state of a chunk, by a stable name, with its context."""
    hdr = rec.get("header") or {}
    cfg = (hdr.get("config") or {})
    vis = (hdr.get("display") or {}).get("visible") or [0, 0]
    gaps = cfg.get("gaps") or {"outer": {"top": 0, "left": 0, "bottom": 0, "right": 0},
                              "inner": {"horizontal": 0, "vertical": 0}}
    test_gaps = {"outer": dict(zip(("top", "left", "bottom", "right"), GAPS_UNDER_TEST["outer"])),
                 "inner": dict(zip(("horizontal", "vertical"), GAPS_UNDER_TEST["inner"]))}
    body = rec.get("body") or {}
    out = {}
    base_ctx = {"visible": vis, "gaps": gaps}
    if rec.get("mode"):
        windows = list(LABELS)
        for seed, s in (body.get("seeds") or {}).items():
            out["seed %s" % seed] = (s.get("pre"), dict(base_ctx, windows=windows))
        for seed, st in (body.get("gapped") or {}).items():
            out["seed %s with test gaps" % seed] = (st, dict(base_ctx, windows=windows,
                                                            gaps=test_gaps))
        for key, cell in (body.get("cells") or {}).items():
            if cell.get("skipped") or cell.get("crashed"):
                continue
            for i, m in enumerate(cell.get("mids") or []):
                out["%s (step %d)" % (key, i + 1)] = (m, dict(base_ctx, windows=windows))
            out[key] = (cell.get("state"), dict(base_ctx, windows=windows))
    else:
        def walk(prefix, obj):
            if isinstance(obj, dict) and "tree" in obj and "frames" in obj:
                labels = sorted(obj.get("frames") or {})
                ctx = dict(base_ctx, windows=[l for l in labels if l in LABELS])
                if "ordered-out" in prefix or "toggled" in prefix:
                    ctx["may_leave"] = ("C",)
                if "clamp-" in prefix:
                    # Past a titled window's floor the frames are the window
                    # server's and rift's refusal learning, which settle a
                    # little differently each run (a check of the same build
                    # moved them by 44 px); the clamp itself is the weights.
                    ctx["geometry"] = False
                    obj = dict(obj, frames={})
                if (rec.get("chunk") or "").endswith("min-size"):
                    # Calculator keeps its own size, so its tile has edges
                    # nowhere near a gap: that is the scenario, not a fault.
                    # The overlap check is the one that matters there (LE-06).
                    ctx["check_gaps"] = False
                out[prefix] = (obj, ctx)
            elif isinstance(obj, dict):
                for k, v in obj.items():
                    walk((prefix + " " + k).strip(), v)
            elif isinstance(obj, list):
                for i, v in enumerate(obj):
                    if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str):
                        walk(prefix + " " + v[0], v[1])
                    else:
                        walk(prefix + " %d" % i, v)
        walk("", body)
    return out


def guarded(rec, key):
    if not rec.get("mode"):
        return ["scenario"]
    op = key.split("/", 1)[1].split(" ")[0] if "/" in key else ""
    o = OPS_BY_NAME.get(op)
    return list(o["tags"]) if o else []


def diff_state(a, b, selection=True):
    """What differs between two states, aspect by aspect."""
    out = []
    if not a or not b:
        return [("missing", "recorded in only one of the two runs")]
    if "error" in a or "error" in b:
        if a.get("error") != b.get("error"):
            out.append(("read", "%s -> %s" % (a.get("error", "ok"), b.get("error", "ok"))))
        return out
    if a.get("mode") != b.get("mode"):
        out.append(("mode", "%s -> %s" % (a.get("mode"), b.get("mode"))))
    if a.get("floating") != b.get("floating"):
        out.append(("floating", "%s -> %s" % (" ".join(a.get("floating")) or "none",
                                              " ".join(b.get("floating")) or "none")))
    ta, tb = a.get("tree"), b.get("tree")
    if skeleton(ta) != skeleton(tb):
        if sorted(leaf_labels(ta)) == sorted(leaf_labels(tb)) and \
                render(ta).replace(" ", "") != render(tb).replace(" ", ""):
            out.append(("tree", "%s -> %s" % (render(ta), render(tb))))
        else:
            out.append(("tree", "%s -> %s" % (render(ta), render(tb))))
    elif not weights_close(ta, tb):
        out.append(("weights", "%s -> %s" % (render(ta, True), render(tb, True))))
    moved = []
    leaves = set(leaf_labels(ta)) | set(leaf_labels(tb))
    for label in sorted(set(a.get("frames") or {}) | set(b.get("frames") or {})):
        if label not in leaves:
            continue      # a float's place is its history, not this operation's doing
        fa, fb = (a.get("frames") or {}).get(label), (b.get("frames") or {}).get(label)
        if fa is None or fb is None:
            moved.append("%s %s -> %s" % (label, f_str(fa) if fa else "off screen",
                                          f_str(fb) if fb else "off screen"))
        elif not close(fa, fb):
            moved.append("%s %s -> %s" % (label, f_str(fa), f_str(fb)))
    if moved:
        out.append(("frames", "; ".join(moved)))
    if not selection:
        return out
    if a.get("selected") != b.get("selected") or selected_path(ta) != selected_path(tb):
        out.append(("selection", "%s -> %s" % (a.get("selected") or selected_path(ta),
                                               b.get("selected") or selected_path(tb))))
    if a.get("focused") != b.get("focused"):
        out.append(("focus", "%s -> %s" % (a.get("focused"), b.get("focused"))))
    return out


def compare(base, cur):
    """Findings for one chunk: (severity, where, aspect, detail)."""
    findings = []
    name = base.get("chunk") or cur.get("chunk")
    bh, ch = base.get("header") or {}, cur.get("header") or {}
    if (bh.get("display") or {}) != (ch.get("display") or {}):
        return [(REGRESSION, name, "confound",
                 "display differs (%s vs %s): refusing to compare geometry recorded on "
                 "different screens" % (bh.get("display"), ch.get("display")))]
    if bh.get("config") != ch.get("config"):
        findings.append((REVIEW, name, "confound", "layout config differs: %s vs %s"
                         % (bh.get("config"), ch.get("config"))))
    if not cur.get("complete"):
        findings.append((REGRESSION, name, "incomplete", cur.get("aborted") or "chunk did not finish"))
    bc = (base.get("body") or {}).get("cells") or {}
    cc = (cur.get("body") or {}).get("cells") or {}
    for key in sorted(set(bc) | set(cc)):
        if key not in cc:
            findings.append((REVIEW, name, "not run", key))
            continue
        if key not in bc:
            findings.append((REVIEW, name, "new cell", key))
            continue
        b_cell, c_cell = bc[key], cc[key]
        if c_cell.get("crashed") and not b_cell.get("crashed"):
            findings.append((REGRESSION, name + " " + key, "crash",
                             "now crashes rift: %s" % c_cell["crashed"]))
            continue
        if b_cell.get("crashed") and not c_cell.get("crashed") and not c_cell.get("skipped"):
            findings.append((REVIEW, name + " " + key, "crash", "no longer crashes rift"))
            continue
        if b_cell.get("skipped") != c_cell.get("skipped"):
            findings.append((REVIEW, name + " " + key, "skipped", "%s -> %s"
                             % (b_cell.get("skipped") or "run", c_cell.get("skipped") or "run")))
            continue
        if b_cell.get("skipped") or b_cell.get("crashed"):
            continue
        sa, sb = bc[key].get("steps") or [], cc[key].get("steps") or []
        for x, y in zip(sa, sb):
            if x.get("rc") == 0 and y.get("rc") != 0:
                findings.append((REGRESSION, name + " " + key, "command",
                                 "`%s` now fails: %s" % (y.get("cmd"), y.get("error"))))
            elif x.get("rc") != 0 and y.get("rc") == 0:
                findings.append((REVIEW, name + " " + key, "command",
                                 "`%s` now succeeds (failed with: %s)" % (y.get("cmd"), x.get("error"))))
    bs, cs = (base.get("body") or {}).get("seeds") or {}, (cur.get("body") or {}).get("seeds") or {}
    for seed in sorted(set(bs) | set(cs)):
        if bs.get(seed, {}).get("skipped") != cs.get(seed, {}).get("skipped"):
            findings.append((REVIEW, name, "seed %s" % seed, "%s -> %s"
                             % (bs.get(seed, {}).get("skipped") or "run",
                                cs.get(seed, {}).get("skipped") or "run")))
        if bs.get(seed, {}).get("same_as") != cs.get(seed, {}).get("same_as"):
            findings.append((REVIEW, name, "seed %s" % seed, "same_as %s -> %s"
                             % (bs.get(seed, {}).get("same_as"), cs.get(seed, {}).get("same_as"))))
    sa_states, sb_states = chunk_states(base), chunk_states(cur)
    for key in sorted(set(sa_states) | set(sb_states)):
        a = sa_states.get(key, (None, None))
        b = sb_states.get(key, (None, None))
        if a[0] is None or b[0] is None:
            if b[0] is None and a[0] is not None and "/" not in key:
                findings.append((REVIEW, name, "not recorded", key))
            continue
        tags = guarded(base, key)
        op_name = key.split("/", 1)[1].split(" ")[0] if "/" in key else ""
        for aspect, detail in diff_state(a[0], b[0], selection=op_name in SELECTION_OPS):
            sev = REGRESSION if tags and aspect in ("tree", "weights", "frames", "mode",
                                                    "floating", "missing") else REVIEW
            if aspect == "frames" and a[0].get("mode") == "floating":
                sev = REVIEW
                detail += " (floating-mode frames carry each window's history)"
            if aspect == "mode" and "/" in key and key.split("/", 1)[1].startswith("set-layout"):
                sev = REGRESSION
            findings.append((sev, "%s %s" % (name, key), aspect, detail
                             + (" [%s]" % ", ".join(tags) if tags and tags != ["scenario"] else "")))
        ia = set(invariants(a[0], a[1]))
        ib = set(invariants(b[0], b[1]))
        for v in sorted(ib - ia):
            findings.append((REGRESSION, "%s %s" % (name, key), "invariant", v))
        for v in sorted(ia - ib):
            findings.append((REVIEW, "%s %s" % (name, key), "invariant", "no longer: " + v))
    ca, cb = set(scenario_checks(base)), set(scenario_checks(cur))
    for v in sorted(cb - ca):
        findings.append((REGRESSION, name, "guarantee", v))
    for v in sorted(ca - cb):
        findings.append((REVIEW, name, "guarantee", "no longer: " + v))
    va, vb = scenario_values(base.get("body") or {}), scenario_values(cur.get("body") or {})
    for key in sorted(set(va) | set(vb)):
        if json.dumps(va.get(key), sort_keys=True) != json.dumps(vb.get(key), sort_keys=True):
            near = all(close(va.get(key, {}).get(l), vb.get(key, {}).get(l))
                       for l in set(va.get(key) or {}) | set(vb.get(key) or {}))
            if not near:
                findings.append((REVIEW, name + " " + key, "value", "%s -> %s"
                                 % (va.get(key), vb.get(key))))
    # Round trips that held in the baseline must still hold.
    for key, cell in sorted(cc.items()):
        op = OPS_BY_NAME.get(key.split("/", 1)[1])
        if not op or not op["round_trip"] or key not in bc or "state" not in cell \
                or "state" not in bc[key]:
            continue
        seed = key.split("/", 1)[0]
        pre_b = (bs.get(seed) or {}).get("pre")
        pre_c = (cs.get(seed) or {}).get("pre")
        held_b = round_trip_holds(pre_b, bc[key].get("state"))
        held_c = round_trip_holds(pre_c, cell.get("state"))
        if held_b and not held_c:
            findings.append((REGRESSION, "%s %s" % (name, key), "round trip",
                             "no longer returns to the seed: %s -> %s"
                             % (render(pre_c.get("tree") if pre_c else None),
                                render((cell.get("state") or {}).get("tree")))))
        elif held_c and not held_b:
            findings.append((REVIEW, "%s %s" % (name, key), "round trip", "now returns to the seed"))
    return findings


def round_trip_holds(pre, post):
    if not pre or not post or "error" in pre or "error" in post:
        return False
    return (pre.get("mode") == post.get("mode") and skeleton(pre.get("tree")) == skeleton(post.get("tree"))
            and weights_close(pre.get("tree"), post.get("tree"))
            and pre.get("floating") == post.get("floating"))


def baseline_report(rec):
    """What already looks wrong in a recording: invariant breaks and failed round trips."""
    out = []
    name = rec.get("chunk")
    for key, (state, ctx) in sorted(chunk_states(rec).items()):
        for v in invariants(state, ctx):
            out.append("%s %s: %s" % (name, key, v))
    body = rec.get("body") or {}
    for key, cell in sorted((body.get("cells") or {}).items()):
        if cell.get("crashed"):
            out.append("%s %s: crashed rift: %s" % (name, key, cell["crashed"]))
            continue
        if cell.get("skipped"):
            continue
        op = OPS_BY_NAME.get(key.split("/", 1)[1])
        if op and op["round_trip"]:
            pre = ((body.get("seeds") or {}).get(key.split("/", 1)[0]) or {}).get("pre")
            if not round_trip_holds(pre, cell.get("state")):
                why = ""
                if "floating" in key or rec.get("mode") == "floating":
                    why = " -- by design: a floating workspace is never parked, so the tree it " \
                          "left is rebuilt by insertion"
                out.append("%s %s: round trip does not return to the seed (%s -> %s)%s" % (
                    name, key, render((pre or {}).get("tree")),
                    render((cell.get("state") or {}).get("tree")), why))
    out += ["%s: %s" % (name, v) for v in scenario_checks(rec)]
    return out


def scenario_checks(rec):
    """The catalogue guarantees each scenario pins, as named checks."""
    out = []
    body = rec.get("body") or {}
    name = rec.get("chunk") or ""
    if name.endswith("limits"):
        for mode in ("bsp", "traditional"):
            bal = (body.get("thirds-" + mode) or {}).get("balanced")
            if bal:
                widths = [bal["frames"][l][2] for l in ("A", "B", "C") if l in bal.get("frames", {})]
                if len(widths) == 3 and max(widths) - min(widths) > 2 * TOLERANCE:
                    out.append("LE-11: balance in %s left a row of three at widths %s, not thirds"
                               % (mode, widths))
    if name.endswith("ghost"):
        for step in ("ordered-out", "toggled-to-stack", "toggled-back"):
            st = body.get(step)
            if st and "C" in leaf_labels(st.get("tree")):
                out.append("LE-04: the ordered-out window C holds a tile after %s (%s)"
                           % (step, render(st.get("tree"))))
    if name.endswith("per-size"):
        for mode, seq in sorted((body.get("steps") or {}).items()):
            d = dict((n, s) for n, s in seq)

            def same(a, b, ratios):
                return a and b and skeleton(a["tree"]) == skeleton(b["tree"]) and \
                    (not ratios or weights_close(a["tree"], b["tree"]))
            pairs = (("at-large", "to-small", True,
                      "LE-02: a new screen size did not copy the split as it was"),
                     ("small-edited", "back-to-large", False,
                      "LE-03: going back to the large size did not carry the current arrangement over"),
                     ("small-edited", "back-to-small", True,
                      "LE-03: the small size did not keep its own tree and ratios"),
                     ("back-to-large", "large-again", True,
                      "LE-03: the large size did not keep its own tree and ratios"))
            for a, b, ratios, why in pairs:
                if d.get(a) and d.get(b) and not same(d[a], d[b], ratios):
                    out.append("%s (%s: %s %s -> %s %s)" % (why, mode, a, render(d[a]["tree"], True),
                                                          b, render(d[b]["tree"], True)))
    if name.endswith("bsp-unjoin-crash"):
        for cmd, entry in sorted(body.items()):
            if isinstance(entry, dict) and entry.get("crashed"):
                out.append("`%s` in bsp's spiral h(A v(B h(C D))) crashed rift: %s"
                           % (cmd, entry.get("panic")))
    if name.endswith("min-size"):
        slow = ((body.get("slow-app") or {}).get("min_size") or {}).get("slow")
        if slow and (slow[0] > 330 or slow[1] > 260):
            out.append("LE-05: laggyapp's minimum was learnt as %s, above the 300x200 content it "
                       "declares" % slow)
    return out


def scenario_values(body, prefix=""):
    """Everything in a scenario body that is not a state: learnt minimum sizes, mostly."""
    out = {}
    if isinstance(body, dict) and "tree" in body and "frames" in body:
        return out
    if isinstance(body, dict):
        for k, v in body.items():
            if k == "min_size":
                out[(prefix + " " + k).strip()] = v
            else:
                out.update(scenario_values(v, (prefix + " " + k).strip()))
    elif isinstance(body, list):
        for i, v in enumerate(body):
            out.update(scenario_values(v, prefix + " %d" % i))
    return out


def print_findings(findings):
    grouped = {}
    for sev, where, aspect, detail in findings:
        parts = where.split(" ", 1)
        chunk, cell = parts[0], parts[1] if len(parts) > 1 else ""
        op = cell.split("/", 1)[1] if "/" in cell else cell
        seed = cell.split("/", 1)[0] if "/" in cell else ""
        grouped.setdefault((sev, chunk, op, aspect, detail), []).append(seed)
    for (sev, chunk, op, aspect, detail), seeds in sorted(grouped.items()):
        where = "%s %s" % (chunk, op)
        if any(seeds):
            where += " [%s]" % ", ".join(s for s in seeds if s)
        print("  %-10s %s: %s: %s" % (sev, where.strip(), aspect, detail))
    reg = sum(1 for f in findings if f[0] == REGRESSION)
    rev = sum(1 for f in findings if f[0] == REVIEW)
    print("layout-ops: %d regression(s), %d change(s) to review" % (reg, rev))
    return reg


def newest_baseline():
    if not os.path.isdir(BASELINES):
        return None
    dirs = [os.path.join(BASELINES, d) for d in os.listdir(BASELINES)
            if os.path.isfile(os.path.join(BASELINES, d, "summary.json"))]
    return max(dirs, key=lambda d: os.path.getmtime(os.path.join(d, "summary.json"))) if dirs else None


def load_baseline(directory):
    recs = {}
    for name in sorted(os.listdir(directory)):
        if name.endswith(".json") and name != "summary.json":
            with open(os.path.join(directory, name)) as fh:
                rec = json.load(fh)
            recs[rec["chunk"]] = rec
    return recs


def selected_chunks(args, plan):
    if not args.only:
        return plan
    pats = args.only.split(",")
    if not args.include_crashers and any(fnmatch.fnmatch("scenario-" + s, p)
                                         for s in CRASH_SCENARIOS for p in pats
                                         if "crash" in p):
        raise SystemExit("layout-ops: scenario-bsp-unjoin-crash takes rift down in the shared "
                         "guest; ask for it with --include-crashers")
    return [c for c in plan if any(fnmatch.fnmatch(c["name"], p) for p in pats)]


def baseline_display(target):
    """The screen the chunks already in a baseline directory were recorded on."""
    if not target or not os.path.isdir(target):
        return None
    for rec in load_baseline(target).values():
        display = (rec.get("header") or {}).get("display")
        if display:
            return display
    return None


def record_baseline_chunk(rec, st, tries):
    """Write one chunk's golden. Returns how much to add to its tries when it
    should be queued again (deferred, or measured on another screen), or None."""
    name = rec.get("chunk")
    print("layout-ops: %s: %ss for its run, queue included; resets %s"
          % (name, rec.get("_seconds"), rec.get("diag")))
    for line in rec.get("notes") or []:
        print("    note: %s" % line)
    aborted = rec.get("aborted") or ""
    if not rec.get("complete") and aborted.startswith("deferred"):
        print("layout-ops: %s deferred to a later run" % name)
        return 0
    if not rec.get("complete") and "not the one the baseline" in aborted and tries < 2:
        print("layout-ops: %s found another screen; trying it again later" % name)
        return 1
    if not rec.get("complete"):
        # One chunk that could not finish says nothing about the others;
        # record them, and name this one at the end.
        print("layout-ops: %s did not complete (%s); no baseline written for it" % (name, aborted))
        st["failed"].append(name)
        return None
    display = rec["header"]["display"]
    v = rec["header"]["rift"]
    target = os.path.join(BASELINES, version_dir(v))
    if st["screen"] is None:
        st["screen"] = display
        if os.path.isdir(target):
            for old in load_baseline(target).values():
                d = (old.get("header") or {}).get("display")
                if d:
                    st["screens"].setdefault(old.get("size"), d)
    st["screens"].setdefault(rec.get("size"), display)
    if display != st["screens"][rec.get("size")] or \
            any(display.get(k) != st["screen"].get(k) for k in ("name", "others")):
        raise SystemExit("layout-ops: %s was recorded on %s, the rest of the baseline on %s"
                         % (name, display, st["screens"][rec.get("size")]))
    if v.endswith(".dirty"):
        print("layout-ops: note: %s is a dirty build; record it only if the tree is dirty "
              "with harness files alone, never with code" % v)
    if st["version"] and v != st["version"]:
        raise SystemExit("layout-ops: the guest's rift changed mid-baseline (%s, then %s)"
                         % (st["version"], v))
    st["version"], st["target"] = v, target
    os.makedirs(target, exist_ok=True)
    write_json(os.path.join(target, name + ".json"), clean_for_baseline(rec))
    found = baseline_report(rec)
    st["problems"] += found
    print("layout-ops: %s recorded; %d thing(s) already look wrong" % (name, len(found)))
    return None


def host_baseline(args):
    plan = selected_chunks(args, chunk_plan(args.sizes.split(","), args.include_crashers))
    st = {"version": None, "target": None, "problems": [], "failed": [], "screen": None,
          "screens": {}}
    queue = [(group, 0) for group in groups_of(plan)]
    first = True
    while queue:
        if first and args.queue_all:
            batch, queue = queue, []
        else:
            batch, queue = [queue[0]], queue[1:]
        first = False
        tries = {id(group): n for group, n in batch}
        if st["screen"]:
            for group, _ in batch:
                for chunk in group:
                    chunk["expect_display"] = st["screens"].get(chunk["size"]) or \
                        {k: st["screen"][k] for k in ("name", "others") if k in st["screen"]}
        groups = [group for group, _ in batch]
        for group, recs in run_groups(groups, (), args.queue_all and len(groups) > 1):
            for rec in recs:
                again = record_baseline_chunk(rec, st, tries[id(group)])
                if again is not None:
                    queue.append(([c for c in group if c["name"] == rec.get("chunk")],
                                  tries[id(group)] + again))
    if not st["target"]:
        return 1 if st["failed"] else 0
    recs = write_summary(st["target"], args.sizes.split(","))
    for line in st["problems"]:
        print("  already wrong: %s" % line)
    print("layout-ops: baseline in %s (%d chunks)" % (st["target"], len(recs)))
    if st["failed"]:
        print("layout-ops: NOT recorded: %s (rerun with --only)" % ", ".join(st["failed"]))
        return 1
    return 0


def write_summary(target, sizes):
    """summary.json, from whatever chunk files the directory holds now.

    Rebuilt from the files rather than kept up as chunks arrive, so that
    several baseline runs writing chunks into one directory, as when each
    group is queued for the guest at once, cannot lose one another's.
    """
    recs = load_baseline(target)
    versions = sorted({(r.get("header") or {}).get("rift") for r in recs.values()})
    summary = {"harness": "layout-ops", "format": FORMAT, "rift": versions[0] if len(versions) == 1
               else versions, "sizes": sizes, "chunks": sorted(recs),
               "already_wrong": sorted(sum((baseline_report(r) for r in recs.values()), []))}
    write_json(os.path.join(target, "summary.json"), summary)
    return recs


def host_write_summary(args):
    target = args.against or newest_baseline_dir()
    if not target:
        raise SystemExit("layout-ops: no baseline directory to summarise")
    recs = write_summary(target, args.sizes.split(","))
    print("layout-ops: %s: %d chunks, %d thing(s) already look wrong"
          % (target, len(recs), len(json.load(open(os.path.join(target, "summary.json")))
                                    ["already_wrong"])))
    return 0


def newest_baseline_dir():
    if not os.path.isdir(BASELINES):
        return None
    dirs = [os.path.join(BASELINES, d) for d in os.listdir(BASELINES)
            if os.path.isdir(os.path.join(BASELINES, d))]
    return max(dirs, key=os.path.getmtime) if dirs else None


def host_check(args, inject=()):
    against = args.against or newest_baseline()
    if not against:
        raise SystemExit("layout-ops: no baseline to check against; run --baseline first")
    base = load_baseline(against)
    with open(os.path.join(against, "summary.json")) as fh:
        sizes = json.load(fh).get("sizes") or list(DEFAULT_SIZES)
    plan = [c for c in selected_chunks(args, chunk_plan(sizes, args.include_crashers))
            if c["name"] in base or c.get("scenario") in CRASH_SCENARIOS]
    findings = []
    extra = []
    for i in inject:
        extra += ["--inject", i]
    # Every recording a check makes is kept, so a finding can be looked at
    # again, or compared again with a better comparison, without the guest.
    keep = args.save or os.path.join("/tmp", "layout-ops-check-%d" % int(time.time()))
    os.makedirs(keep, exist_ok=True)
    queue = list(groups_of(plan))
    first = True
    while queue:
        if first and args.queue_all:
            batch, queue = queue, []
        else:
            batch, queue = [queue[0]], queue[1:]
        first = False
        for group in batch:
            for chunk in group:
                if chunk["name"] in base:
                    chunk["expect_display"] = (base[chunk["name"]].get("header") or {}).get("display")
        for group, recs in run_groups(batch, extra, args.queue_all and len(batch) > 1):
            for rec in recs:
                name = rec.get("chunk")
                if (rec.get("aborted") or "").startswith("deferred"):
                    queue.append([c for c in group if c["name"] == name])
                    continue
                print("layout-ops: measured %s on %s" % (name, (rec.get("header") or {}).get("rift")))
                for line in rec.get("notes") or []:
                    print("    note: %s" % line)
                with open(os.path.join(keep, name + ".json"), "w") as fh:
                    json.dump(rec, fh, sort_keys=True)
                if name not in base:
                    # The crash scenario has no golden of its own: what it says
                    # is whether the crash is still there.
                    for line in scenario_checks(rec):
                        findings.append((REVIEW, name, "known crash", line))
                    if not scenario_checks(rec):
                        findings.append((REVIEW, name, "known crash", "no longer crashes: "
                                         + "; ".join(sorted((rec.get("body") or {}).keys()))))
                    continue
                findings += compare(base[name], rec)
    print("layout-ops: against %s; this run's recordings are in %s" % (against, keep))
    return 1 if print_findings(findings) else 0


# ------------------------------------------------------------- selftest

def synthetic_chunk():
    """A small recording in the shape the guest writes, for the offline selftest."""
    def leaf(l, w=None):
        n = {"type": "window", "window": l}
        if w is not None:
            n["weight"] = w
        return n

    def st(tree, frames, mode="traditional", floating=(), sel="B"):
        return {"mode": mode, "tree": tree, "floating": sorted(floating), "selected": sel,
                "focused": sel, "frames": frames}
    vis = [2147, 1137]
    g = 5
    cw = (vis[0] - 2 * g - 3 * g) / 4.0
    frames = {l: [int(round(g + i * (cw + g))), g, int(round(cw)), vis[1] - 2 * g]
              for i, l in enumerate(LABELS)}
    row = {"type": "container", "kind": "horizontal",
           "children": [leaf(l, 0.25) for l in LABELS]}
    swapped = json.loads(json.dumps(row))
    swapped["children"][0], swapped["children"][1] = swapped["children"][1], swapped["children"][0]
    sframes = dict(frames, A=frames["B"], B=frames["A"])
    cells = {
        "row/move-node-left": {"steps": [{"cmd": "layout move-node left", "rc": 0}],
                               "state": st(swapped, sframes, sel="B")},
        "row/rotate-90": {"steps": [{"cmd": "layout rotate 90", "rc": 0}],
                          "state": st(row, frames)},
        "row/toggle-orientation-twice": {"steps": [{"cmd": "layout toggle-orientation", "rc": 0},
                                                   {"cmd": "layout toggle-orientation", "rc": 0}],
                                         "state": st(row, frames)},
        "row/balance": {"steps": [{"cmd": "layout balance", "rc": 0}], "state": st(row, frames)},
    }
    return {"chunk": "matrix-traditional-synthetic", "complete": True, "mode": "traditional",
            "header": {"rift": "rift synthetic", "display": {"mode": "2147x1168", "visible": vis,
                                                             "others": 0},
                       "config": {"gaps": {"outer": {"top": g, "left": g, "bottom": g, "right": g},
                                           "inner": {"horizontal": g, "vertical": g}}}},
            "restored": {"windows": True},
            "body": {"seeds": {"row": {"pre": st(row, frames), "subject": "B", "recipe": []}},
                     "cells": cells, "gapped": {}}}


def host_selftest(args):
    """Prove the comparison reports what it must, and nothing when nothing changed."""
    failures = []
    sources = [("synthetic", synthetic_chunk())]
    newest = newest_baseline()
    if newest:
        recs = load_baseline(newest)
        # One matrix chunk and one scenario from the newest baseline, besides
        # the synthetic one: the comparison has to fail on real recordings too.
        for name in ([n for n in sorted(recs) if n.startswith("matrix-")][:1]
                     + [n for n in sorted(recs) if n.startswith("scenario-")][:1]):
            sources.append(("%s/%s" % (os.path.basename(newest), name), recs[name]))
    for label, rec in sources:
        same = compare(rec, json.loads(json.dumps(rec)))
        if same:
            failures.append("%s: a recording compared with itself gave %d finding(s): %s"
                            % (label, len(same), same[:3]))
        cells = (rec.get("body") or {}).get("cells") or {}
        if not cells:
            # A scenario: mutate one of its states in place, by name.
            keys = [k for k, (st, _) in sorted(chunk_states(rec).items())
                    if len(leaf_labels(st.get("tree"))) >= 2 and st.get("frames")]
            if not keys:
                failures.append("%s: has no state to mutate" % label)
                continue
            key = keys[0]

            def state_mutation(fn, key=key):
                m = json.loads(json.dumps(rec))
                fn(chunk_states(m)[key][0])
                return compare(rec, m)
            got = state_mutation(lambda st: swap_two_leaves(st["tree"]))
            if not any(f[0] == REGRESSION and f[2] == "tree" for f in got):
                failures.append("%s: two leaves swapped in scenario state %r were not a regression "
                                "(got %s)" % (label, key, got[:3]))
            leaf = leaf_labels(chunk_states(rec)[key][0]["tree"])[0]
            got = state_mutation(lambda st: shift_frame(st, leaf, 3))
            if not any(f[0] == REGRESSION and f[2] == "frames" for f in got):
                failures.append("%s: a 3 px move in scenario state %r was not a regression "
                                "(got %s)" % (label, key, got[:3]))
            continue

        def mutated(fn):
            m = json.loads(json.dumps(rec))
            fn(m)
            return compare(rec, m)

        def expect(desc, fn, sev, aspect, contains=""):
            got = mutated(fn)
            if not any(f[0] == sev and f[2] == aspect and contains in f[3] for f in got):
                failures.append("%s: %s was not reported as %s %s (got %s)"
                                % (label, desc, sev, aspect, got[:4]))

        def first_cell(pred):
            for k in sorted(cells):
                st = cells[k].get("state") or {}
                if pred(k, st):
                    return k
            return None
        guarded_key = first_cell(lambda k, st: OPS_BY_NAME.get(k.split("/", 1)[1], {}).get("tags")
                                 and len(leaf_labels(st.get("tree"))) >= 2)
        plain_key = first_cell(lambda k, st: not OPS_BY_NAME.get(k.split("/", 1)[1], {}).get("tags")
                               and len(leaf_labels(st.get("tree"))) >= 2
                               and has_shaping_weight(st.get("tree")))
        any_key = first_cell(lambda k, st: len(leaf_labels(st.get("tree"))) >= 2)
        if guarded_key:
            expect("two leaves swapped in a guarded cell (%s)" % guarded_key,
                   lambda m: swap_two_leaves(m["body"]["cells"][guarded_key]["state"]["tree"]),
                   REGRESSION, "tree")
        if plain_key:
            expect("a weight moved by 0.05 (%s)" % plain_key,
                   lambda m: nudge_weight(m["body"]["cells"][plain_key]["state"]["tree"], 0.05),
                   REVIEW, "weights")
            got = mutated(lambda m: nudge_weight(m["body"]["cells"][plain_key]["state"]["tree"], 0.004))
            if any(f[2] == "weights" for f in got):
                failures.append("%s: a weight within tolerance was reported" % label)
        if any_key:
            leaf = leaf_labels(cells[any_key]["state"]["tree"])[0]
            expect("a frame moved by 3 px (%s)" % any_key,
                   lambda m: shift_frame(m["body"]["cells"][any_key]["state"], leaf, 3),
                   REGRESSION if OPS_BY_NAME[any_key.split("/", 1)[1]]["tags"] else REVIEW, "frames")
            got = mutated(lambda m: shift_frame(m["body"]["cells"][any_key]["state"], leaf, 2))
            if any(f[2] == "frames" for f in got):
                failures.append("%s: a 2 px move (within tolerance) was reported" % label)
            expect("a duplicated leaf (%s)" % any_key,
                   lambda m: duplicate_leaf(m["body"]["cells"][any_key]["state"]["tree"]),
                   REGRESSION, "invariant", "LE-01")
            expect("a window dropped from tree and floats (%s)" % any_key,
                   lambda m: drop_leaf(m["body"]["cells"][any_key]["state"]["tree"]),
                   REGRESSION, "invariant", "neither tiled nor floating")
            expect("a command that now fails (%s)" % any_key,
                   lambda m: fail_step(m["body"]["cells"][any_key]),
                   REGRESSION, "command")
            expect("a cell that was not run",
                   lambda m: m["body"]["cells"].pop(any_key), REVIEW, "not run")
            expect("a cell that now crashes rift",
                   lambda m: m["body"]["cells"].__setitem__(
                       any_key, {"steps": [], "crashed": "injected panic"}),
                   REGRESSION, "crash")
            expect("an overlap",
                   lambda m: overlap(m["body"]["cells"][any_key]["state"]),
                   REGRESSION, "invariant", "overlap")
        expect("a different screen", lambda m: m["header"]["display"].update(visible=[1216, 700]),
               REGRESSION, "confound")
    for line in failures:
        print("  SELFTEST FAILED: " + line)
    print("layout-ops: selftest %s (%d source(s))" % ("failed" if failures else "passed", len(sources)))
    status = 1 if failures else 0
    if args.live and not failures:
        status = live_selftest(args)
    return status


def live_selftest(args):
    """Inject faults into a real run and require the check to see them."""
    newest = newest_baseline()
    if not newest:
        raise SystemExit("layout-ops: --selftest --live needs a baseline to compare with")
    base = load_baseline(newest)
    name = next((n for n in sorted(base) if n.startswith("matrix-bsp-") and not n.endswith("-b")), None)
    if not name:
        raise SystemExit("layout-ops: the baseline has no bsp matrix chunk")
    chunk = dict(next(c for c in chunk_plan(json.load(open(os.path.join(newest, "summary.json")))["sizes"])
                      if c["name"] == name))
    chunk["seeds"] = ["row"]
    chunk["ops"] = ["move-node-left", "rotate-90", "balance", "toggle-orientation-twice",
                    "resize-grow-horizontal"]
    rec = run_chunk(chunk, ["--inject", "skip-op", "--inject", "skew-seed"])
    findings = compare(base[name], rec)
    wanted = [("skipped move-node-left", lambda f: "move-node-left" in f[1] and f[2] in ("tree", "frames")),
              ("skipped rotate-90", lambda f: "rotate-90" in f[1] and f[0] == REGRESSION),
              ("skewed seed", lambda f: "seed row" in f[1] and f[2] in ("weights", "frames"))]
    missing = [desc for desc, pred in wanted if not any(pred(f) for f in findings)]
    print_findings(findings)
    for desc in missing:
        print("  SELFTEST FAILED: the live check did not report the %s" % desc)
    print("layout-ops: live selftest %s" % ("failed" if missing else "passed"))
    return 1 if missing else 0


def iter_nodes(tree):
    if not tree:
        return
    yield tree
    for c in tree.get("children") or []:
        for n in iter_nodes(c):
            yield n


def swap_two_leaves(tree):
    nodes = [n for n in iter_nodes(tree) if n.get("window")]
    a, b = nodes[0], nodes[1]
    a["window"], b["window"] = b["window"], a["window"]


def has_shaping_weight(tree):
    return any(len([c for c in n.get("children") or [] if c.get("weight") is not None]) >= 2
               and not str(n.get("kind") or "").endswith("_stack") for n in iter_nodes(tree))


def nudge_weight(tree, by):
    """Move the first weight that shapes anything: one with a weighted sibling."""
    for n in iter_nodes(tree):
        kids = [c for c in n.get("children") or [] if c.get("weight") is not None]
        if len(kids) >= 2 and not str(n.get("kind") or "").endswith("_stack"):
            kids[0]["weight"] = round(kids[0]["weight"] + by, 4)
            return


def shift_frame(state, label, by):
    f = state["frames"].get(label)
    if f:
        state["frames"][label] = [f[0] + by] + f[1:]


def duplicate_leaf(tree):
    for n in iter_nodes(tree):
        if n.get("children") and any(c.get("window") for c in n["children"]):
            leaf = next(c for c in n["children"] if c.get("window"))
            n["children"].append(json.loads(json.dumps(leaf)))
            return


def drop_leaf(tree):
    for n in iter_nodes(tree):
        kids = n.get("children") or []
        for i, c in enumerate(kids):
            if c.get("window"):
                del kids[i]
                return


def fail_step(cell):
    if cell.get("steps"):
        cell["steps"][0]["rc"] = 1
        cell["steps"][0]["error"] = "injected"
    else:
        cell["steps"] = [{"cmd": "injected", "rc": 1, "error": "injected"}]


def overlap(state):
    labels = [l for l in sorted(state["frames"]) if l in leaf_labels(state.get("tree"))]
    if len(labels) >= 2:
        state["frames"][labels[1]] = list(state["frames"][labels[0]])


def host_probe(args):
    """One chunk, cut down by --seeds/--ops, printed rather than recorded."""
    plan = selected_chunks(args, chunk_plan(args.sizes.split(","), args.include_crashers))
    if len(plan) != 1:
        raise SystemExit("layout-ops: --probe needs --only to name exactly one chunk")
    chunk = dict(plan[0])
    if args.seeds:
        chunk["seeds"] = args.seeds.split(",")
    if args.ops:
        chunk["ops"] = args.ops.split(",")
    extra = []
    for i in args.inject or []:
        extra += ["--inject", i]
    rec = run_chunk(chunk, extra)
    if args.save:
        with open(args.save, "w") as fh:
            json.dump(rec, fh, sort_keys=True, indent=1)
    body = rec.get("body") or {}
    for seed, s in sorted((body.get("seeds") or {}).items()):
        print("seed %-13s %s  frames %s" % (seed, render((s.get("pre") or {}).get("tree"), True),
                                            (s.get("pre") or {}).get("frames")))
    for key, cell in sorted((body.get("cells") or {}).items()):
        st = cell.get("state") or {}
        bad = [s for s in cell.get("steps") or [] if s.get("rc") != 0]
        print("%-40s %s sel=%s fl=%s %s%s" % (key, render(st.get("tree"), True), st.get("selected"),
                                             st.get("floating"), st.get("settle", ""),
                                             (" FAILED " + json.dumps(bad)) if bad else ""))
    if rec.get("kind") != "matrix" and not body.get("cells"):
        for key, (st, _) in sorted(chunk_states(rec).items()):
            print("%-44s %s sel=%s fl=%s frames=%s %s" % (key, render(st.get("tree"), True),
                                                       st.get("selected"), st.get("floating"),
                                                       st.get("frames"), st.get("settle", "")))
        for key, value in sorted(scenario_values(body).items()):
            print("%-44s %s" % (key, value))
    for line in baseline_report(rec):
        print("  already wrong: " + line)
    print("exit %s, %ss, diag %s, restored %s, notes %s" % (rec.get("_exit"), rec.get("_seconds"),
                                                          rec.get("diag"), rec.get("restored"),
                                                          rec.get("notes")))
    return 0


def host_compare(args):
    """Two recordings of one chunk, compared offline (a probe's --save, or a baseline file)."""
    with open(args.compare[0]) as fh:
        a = json.load(fh)
    with open(args.compare[1]) as fh:
        b = json.load(fh)
    return 1 if print_findings(compare(a, b)) else 0


def host_list(args):
    plan = selected_chunks(args, chunk_plan(args.sizes.split(","), args.include_crashers))
    for n, group in enumerate(groups_of(plan), 1):
        print("run %d (about %d min):" % (n, round(sum(estimate(c) for c in group) / 60.0)))
        for chunk in group:
            extra = ("seeds " + ",".join(chunk["seeds"])) if chunk["kind"] == "matrix" \
                else chunk["scenario"]
            print("    %-34s %s" % (chunk["name"], extra))
    print("\nseeds: " + ", ".join("%s (subject %s)" % (s, SEEDS[s]["subject"]) for s in SEED_ORDER))
    print("operations (%d): %s" % (len(OPS), ", ".join(o["name"] for o in OPS)))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--live", action="store_true", help="with --selftest: inject faults in the guest")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--only", help="comma-separated globs of chunk names")
    ap.add_argument("--against", help="baseline directory to check against")
    ap.add_argument("--sizes", default=",".join(DEFAULT_SIZES))
    ap.add_argument("--probe", action="store_true", help="run one chunk (--only), print it")
    ap.add_argument("--save", help="with --probe: write the raw recording here; with --check: "
                                   "the directory for this run's recordings")
    ap.add_argument("--queue-all", action="store_true",
                    help="queue every run for the guest at once instead of one after another")
    ap.add_argument("--write-summary", action="store_true",
                    help="rebuild summary.json from a baseline's chunk files (--against DIR)")
    ap.add_argument("--include-crashers", action="store_true",
                    help="also run the cells and the scenario that crash rift on this build "
                         "(takes the shared guest's rift down for a moment)")
    ap.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"),
                    help="compare two recordings of one chunk, offline")
    # The guest half.
    ap.add_argument("--guest", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--run-id", help=argparse.SUPPRESS)
    ap.add_argument("--chunk-name", help=argparse.SUPPRESS)
    ap.add_argument("--kind", help=argparse.SUPPRESS)
    ap.add_argument("--mode", help=argparse.SUPPRESS)
    ap.add_argument("--size", help=argparse.SUPPRESS)
    ap.add_argument("--other", help=argparse.SUPPRESS)
    ap.add_argument("--seeds", help=argparse.SUPPRESS)
    ap.add_argument("--ops", help=argparse.SUPPRESS)
    ap.add_argument("--scenario", help=argparse.SUPPRESS)
    ap.add_argument("--inject", action="append", help=argparse.SUPPRESS)
    ap.add_argument("--plan", help=argparse.SUPPRESS)
    ap.add_argument("--restore-mode", action="append", help=argparse.SUPPRESS)
    ap.add_argument("--remove-workspaces", action="append", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.guest:
        return guest_main(args)
    if not os.path.exists(os.path.join(REPO, "Cargo.toml")):
        print("layout-ops: run this on the host (harness/layout-ops/run.py --baseline); it "
              "drives the guest through scripts/vm-exec one chunk at a time", file=sys.stderr)
        return 2
    if args.list:
        return host_list(args)
    if args.probe:
        return host_probe(args)
    if args.compare:
        return host_compare(args)
    if args.write_summary:
        return host_write_summary(args)
    if args.selftest:
        return host_selftest(args)
    if args.baseline:
        return host_baseline(args)
    if args.check:
        return host_check(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
