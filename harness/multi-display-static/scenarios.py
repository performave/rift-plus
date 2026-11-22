"""What multi-display-static does to the guest, one group per locked run.

Every group starts from the displays as found (the main display A at the
origin, the `vdisp` probe B beside it), opens its own TextEdit documents, puts
them where it needs them, runs its steps, and in `restore` puts back exactly
what it found: the arrangement, the main display, any display it attached, the
config values it set, the layout modes it changed, the pointer, and no window
of its own left open.

A step records two things. `result` is the characterisation: where a window
landed, which display a direction picked, each display's tree and frames
relative to the display they are on. `checks` are the guarantees, each a named
pass or fail. `--check` reports a check that passed in the baseline and fails
now as a regression, and any other difference in `result` as a change to
review, because a difference is not automatically wrong but every one needs a
reason (docs/regression-catalogue.md, "Using it to design a harness"). Check
names never depend on the outcome, so a different answer reads as a different
result and not as one check vanishing and another appearing.
"""
import json
import os
import re
import time
import traceback

import cg
import guest as g
from guest import ROLES, WINS, TOL, Unmeasurable, snapshot, where, execute

DIRS = ("left", "right", "up", "down")
HERE = os.path.dirname(os.path.abspath(__file__))
UUID_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
BOGUS_UUID = "00000000-0000-0000-0000-000000000000"

# How long a command gets before "nothing happened" is believed. rift updates
# its own record within milliseconds of the reply, so this is generous; a move
# that turns up later is caught by the next probe's start check.
QUIET = 1.2

# The HiDPI display this run attaches. Serial 0x56 at 1280x720 points on a 2x
# backing store is exactly what chaos.py's `scale-change` attaches, so it adds
# no new display identity: every new identity leaks a permanent ICC profile
# into the guest (docs/regression-catalogue.md, "Virtual displays").
HIDPI = dict(label="mon-mds-hidpi", width=1280, height=720, serial=0x56, hidpi=True)


# ------------------------------------------------------------------ records

class Step:
    def __init__(self, sid, title):
        self.sid = sid
        self.title = title
        self.cmd = None
        self.exit = None
        self.error = None
        self.result = {}
        self.checks = []
        self.notes = []

    def check(self, name, ok, detail=""):
        ok = bool(ok)
        self.checks.append({"name": name, "ok": ok, "detail": "" if ok else str(detail)})
        print("      %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "  -- " + str(detail)),
              flush=True)
        return ok

    def note(self, text):
        self.notes.append(text)
        print("      note: %s" % text, flush=True)

    def as_json(self):
        return {"id": self.sid, "title": self.title, "cmd": self.cmd, "exit": self.exit,
                "error": self.error, "result": self.result, "checks": self.checks,
                "notes": self.notes}


class Recording:
    def __init__(self, group):
        self.group = group
        self.meta = {}
        self.steps = []
        self.problems = []      # restore failures: the guest was left changed
        self.aborted = None     # why a group stopped early

    def step(self, sid, title):
        st = Step(sid, title)
        self.steps.append(st)
        print("  %s  %s" % (sid, title), flush=True)
        return st

    def as_json(self):
        return {"group": self.group, "meta": self.meta, "steps": [s.as_json() for s in self.steps],
                "problems": self.problems, "aborted": self.aborted}


class StepFailed(Exception):
    """A step the rest of the group depends on failed; stop, keep the record."""


# When the locked run has to be finished by: a group that reaches it stops
# where it is and restores, so a run never holds the shared guest past the
# ten minutes it may (run.py sets it from HX_BUDGET).
DEADLINE = [None]


def check_time():
    if DEADLINE[0] is not None and time.time() > DEADLINE[0]:
        raise StepFailed("out of time: this locked run's budget is spent, the rest is not measured")


def expand(arg):
    """{uuid:B} and {idx:a} name a display and a window by role and label, so
    the recorded command reads the same on every run."""
    m = re.match(r"^\{(uuid|idx):([A-Za-z])\}$", str(arg))
    if not m:
        return str(arg)
    if m.group(1) == "uuid":
        return ROLES.uuid(m.group(2)) or BOGUS_UUID
    return str(WINS.idx(m.group(2)))


def scrub(text):
    """An error message with the run's own ids replaced by roles and labels."""
    if not text:
        return None
    try:
        value = json.loads(text)
        if isinstance(value, dict) and isinstance(value.get("message"), str):
            text = value["message"]
    except ValueError:
        pass
    line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    line = UUID_RE.sub(lambda m: ROLES.of(m.group(0)) or "<uuid>", line)
    for label, ident in WINS.ids.items():
        line = re.sub(r"\b%s\b" % ident["idx"], "<%s>" % label, line)
    return line[:200]


def do(st, *template):
    argv = [expand(a) for a in template]
    st.cmd = " ".join(str(a) for a in template)
    code, out, err = execute(*argv)
    st.exit = code
    st.error = scrub(err) if code else None
    return code


# ----------------------------------------------------------------- readings

def display_frame(snap, role):
    return (snap["displays"].get(role) or {}).get("frame")


def cg_frame(snap, role):
    return (snap["displays"].get(role) or {}).get("cg")


def trees(snap):
    return {role: g.layout_summary(snap, role) for role in sorted(snap["layouts"])}


def placements(snap):
    return {label: where(snap, label) for label in sorted(snap["windows"])}


def watch(label, source, quiet=QUIET):
    """After a command that may or may not move `label`: (snapshot, moved).
    rift's record changes first and the window server follows, so the first
    sign of a move is `where` no longer reading the source."""
    end = time.time() + quiet
    snap = snapshot()
    while where(snap, label) == source and time.time() < end:
        time.sleep(0.1)
        snap = snapshot()
    if where(snap, label) == source:
        return snap, False
    snap, _ = g.wait_settled(moved=(label, source))
    return snap, True


def judge_tiles(st, snap, roles, tag=""):
    """Every tile of ours on these displays sits on the frame its tree gives it
    and inside its display, no two overlap, and the tiles fill the tiling area:
    a slot left behind by a window that moved away reads as a hole. `tag`
    keeps the names apart when one step judges two moments."""
    for role in roles:
        lay = snap["layouts"].get(role) or {}
        role_ = role + tag
        if lay.get("absent"):
            st.check("layout-readable-%s" % role_, False, "rift has no layout for %s's shown desktop" % role)
            continue
        frames = lay.get("frames") or {}
        wrong = ["%s live %s tree %s" % (l, g.frame_of(snap, l), f) for l, f in sorted(frames.items())
                 if not g.close(f, g.frame_of(snap, l))]
        st.check("tiles-on-their-slots-%s" % role_, not wrong, "; ".join(wrong))
        area = display_frame(snap, role)
        outside = [l for l in sorted(frames)
                   if not (g.frame_of(snap, l) and area and g.contains(area, g.frame_of(snap, l)))]
        st.check("tiles-inside-%s" % role_, not outside,
                 "; ".join("%s %s not in %s" % (l, g.frame_of(snap, l), area) for l in outside))
        bad = g.overlaps(snap, role)
        st.check("no-overlap-%s" % role_, not bad, "; ".join(bad))
        if frames:
            cov = g.coverage(snap, role)
            st.check("no-hole-%s" % role_, cov is not None and cov >= 98, "tiles cover %s%% of the area" % cov)
            st.check("no-placeholder-%s" % role_, not lay.get("placeholders"), "tree %s" % lay.get("tree"))


def judge_move(st, before, after, label, source, target=None, floating=False, roles=None):
    """A window that left `source`: on one display by every reading (`target`
    when the command named one), still tiled or still floating, inside it, and
    no slot left where it was."""
    landed = where(after, label)
    st.result["landed"] = landed
    st.result["placements"] = placements(after)
    st.result["trees"] = trees(after)
    st.check("accepted", st.exit == 0, st.error or "exit %s" % st.exit)
    if target is not None:
        if not st.check("landed-where-asked", landed == target, "asked for %s, landed %s" % (target, landed)):
            dump_trace(st)
    st.check("readings-agree", landed in ROLES.by_uuid.values(), landed)
    w = after["windows"].get(label) or {}
    f0, f1 = g.frame_of(before, label), g.frame_of(after, label)
    if floating:
        st.check("still-floating", w.get("floating") and not w.get("tiled"),
                 "tiled=%s floating=%s" % (w.get("tiled"), w.get("floating")))
        st.check("size-kept", f0 and f1 and abs(f0[2] - f1[2]) <= TOL and abs(f0[3] - f1[3]) <= TOL,
                 "%s -> %s" % (f0, f1))
        bounds = cg_frame(after, landed)
        st.check("float-inside-its-display", f1 and bounds and g.contains(bounds, f1),
                 "%s not in %s" % (f1, bounds))
        st.result["float"] = g.rel(f1, (display_frame(after, landed) or [0, 0])[:2])
    else:
        st.check("still-tiled", w.get("tiled"), "tiled=%s floating=%s" % (w.get("tiled"), w.get("floating")))
    judge_tiles(st, after, roles or sorted({source, target or source}))
    lay = after["layouts"].get(source) or {}
    st.check("no-slot-left-behind", label not in (lay.get("frames") or {})
             and label not in (lay.get("floating") or []),
             "%s still holds it: tree %s floating %s" % (source, lay.get("tree"), lay.get("floating")))
    moved = [l for l in sorted(before["windows"]) if l != label and where(after, l) != where(before, l)]
    st.check("others-stay", not moved,
             "; ".join("%s %s -> %s" % (l, where(before, l), where(after, l)) for l in moved))


def dump_trace(st):
    """The flight recorder at the moment a check failed, kept in the guest for
    reading afterwards: it says what rift decided, which the readings cannot."""
    directory = os.path.join(g.HOME, "rift-harness", "traces")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, "mds-%s-%s.trace" % (st.sid, time.strftime("%Y%m%d-%H%M%S")))
    code, _, err = execute("trace", "dump", path)
    st.note("flight recorder: %s" % (path if code == 0 else "dump failed (%s)" % scrub(err)))


def judge_stay(st, before, after, label):
    """A command that must change nothing: the window stays where it was, and
    every tree keeps its shape."""
    st.result["landed"] = where(after, label)
    st.result["placements"] = placements(after)
    st.result["trees"] = trees(after)
    st.check("stays", where(after, label) == where(before, label),
             "%s -> %s" % (where(before, label), where(after, label)))
    tb, ta = trees(before), trees(after)
    changed = ["%s %s -> %s" % (r, (tb.get(r) or {}).get("tree"), (ta.get(r) or {}).get("tree"))
               for r in sorted(set(tb) | set(ta))
               if (tb.get(r) or {}).get("tree") != (ta.get(r) or {}).get("tree")]
    st.check("trees-unchanged", not changed, "; ".join(changed))


def neighbour(bounds, src, direction):
    """What a direction plainly means, where it plainly means anything.

    `adjacent`: of the displays lying wholly on that side of `src` and
    overlapping it across the other axis, the nearest, when no other is as
    near. `nothing`: no display's centre is on that side at all (by more
    than the tolerance: a display centred above A sits half a point off A's
    centre, A being an odd number of points wide). Anything else
    -- a display only diagonally there, two at the same distance -- is a
    judgement call: recorded and compared, but not checked.
    """
    s = bounds[src]
    sc = g.center(s)
    near, centred = [], []
    for role, b in bounds.items():
        if role == src or b is None:
            continue
        bc = g.center(b)
        if direction == "left":
            whole, side, dist = b[0] + b[2] <= s[0] + TOL, bc[0] < sc[0] - TOL, s[0] - (b[0] + b[2])
            overlap = b[1] < s[1] + s[3] and s[1] < b[1] + b[3]
        elif direction == "right":
            whole, side, dist = b[0] >= s[0] + s[2] - TOL, bc[0] > sc[0] + TOL, b[0] - (s[0] + s[2])
            overlap = b[1] < s[1] + s[3] and s[1] < b[1] + b[3]
        elif direction == "up":
            whole, side, dist = b[1] + b[3] <= s[1] + TOL, bc[1] < sc[1] - TOL, s[1] - (b[1] + b[3])
            overlap = b[0] < s[0] + s[2] and s[0] < b[0] + b[2]
        else:
            whole, side, dist = b[1] >= s[1] + s[3] - TOL, bc[1] > sc[1] + TOL, b[1] - (s[1] + s[3])
            overlap = b[0] < s[0] + s[2] and s[0] < b[0] + b[2]
        if whole and overlap:
            near.append((dist, role))
        if side:
            centred.append(role)
    if near:
        near.sort()
        if len(near) == 1 or near[1][0] - near[0][0] > TOL:
            return "adjacent", near[0][1]
        return None, None
    if not centred:
        return "nothing", None
    return None, None


def judge_pick(st, what, picked, src, bounds, direction):
    """Selection checks that hold whatever rule picks among candidates."""
    st.result["picked"] = picked
    st.check("not-the-source", picked != src, "%s %s from %s stayed on %s" % (what, direction, src, src))
    rule, want = neighbour(bounds, src, direction)
    st.result["plain_meaning"] = want if rule == "adjacent" else rule
    if rule == "adjacent":
        st.check("picks-the-adjacent-display", picked == want,
                 "%s %s from %s picked %s; %s lies directly %s of %s" % (
                     what, direction, src, picked, want, direction, src))
    elif rule == "nothing":
        st.check("picks-nothing-where-nothing-lies", picked == "none",
                 "%s %s from %s picked %s; no display lies %s of %s" % (
                     what, direction, src, picked, direction, src))


def pointer_moved_from(snap0, quiet=QUIET):
    """The display the pointer ended on after a focus command, or "none" if it
    did not move. `display focus` always warps when it picks a display."""
    p0 = snap0["pointer"]
    end = time.time() + quiet
    while time.time() < end:
        p = cg.cursor()
        if p and p0 and (abs(p[0] - p0[0]) > 1 or abs(p[1] - p0[1]) > 1):
            time.sleep(0.2)
            p = cg.cursor()
            for role, d in snap0["displays"].items():
                if d["cg"] and g.point_in(d["cg"], p):
                    return role
            return "off-every-display"
        time.sleep(0.08)
    return "none"


# ------------------------------------------------------------- environment

class Found:
    """The guest as the run found it, and what restore must give back."""

    def __init__(self):
        self.arrangement = {}
        self.frames = {}
        self.persistent = None
        self.modes = {}
        self.config = {}
        self.pointer = None
        self.textedit_running = False
        self.attached = []

    def journal(self):
        g.journal_write({
            "origins": {ROLES.uuid(r): v[:2] for r, v in self.arrangement.items()},
            "main": ROLES.uuid("A"),
            "config": self.config,
            "attached": list(self.attached),
        })


FOUND = Found()
MAC = "settings.layout.move_across_displays"


def prepare(rec, labels):
    """Check the guest is measurable, record what restore will need, and open
    the windows. Raises Unmeasurable before changing anything if it is not."""
    undone = g.recover()
    if undone:
        rec.meta["recovered"] = undone
        print("  recovered from a run that died: %s" % "; ".join(undone), flush=True)
    ds = g.query("displays")
    if not ds:
        raise Unmeasurable("rift does not answer `query displays`")
    cgs = cg.displays()
    if len(cgs) != 2 or len(ds) != 2:
        raise Unmeasurable("expected the two displays this harness is built round, found %d in the "
                           "window server and %d in rift: %s" % (len(cgs), len(ds), g.dtool_list()))
    main = [d for d in cgs if d["main"]]
    if len(main) != 1 or main[0]["bounds"][:2] != [0, 0]:
        raise Unmeasurable("no single main display at the origin: %s" % g.dtool_list())
    ROLES.by_uuid.clear()
    WINS.ids.clear()
    ROLES.assign(main[0]["uuid"], "A")
    ROLES.assign([d for d in cgs if not d["main"]][0]["uuid"], "B")
    for d in ds:
        if d.get("space") is None:
            raise Unmeasurable("display %s shows no desktop rift manages (native fullscreen? memory "
                               "fullscreen-space-reads-as-lost-display)" % ROLES.of(d.get("uuid")))
    FOUND.arrangement = g.arrangement()
    FOUND.frames = {ROLES.of(d["uuid"]): g.rect(d.get("frame")) for d in ds}
    FOUND.persistent = g.persistent_arrangement([d["uuid"] for d in cgs])
    FOUND.pointer = cg.cursor()
    FOUND.config = {MAC: g.config_value(MAC)}
    FOUND.textedit_running = g.run(["pgrep", "-x", "TextEdit"])[0] == 0
    FOUND.attached = []
    snap = snapshot()
    if snap["foreign_tiled"]:
        raise Unmeasurable("windows that are not this harness's are tiled on a shown desktop: %s; "
                           "every slot would be measured against them" % snap["foreign_tiled"])
    FOUND.modes = {role: (lay or {}).get("mode") for role, lay in snap["layouts"].items()}
    FOUND.journal()
    rec.meta.update({
        "versions": g.versions(),
        "found": {
            "arrangement": FOUND.arrangement,
            "frames": FOUND.frames,
            "modes": FOUND.modes,
            "config": FOUND.config,
            "persistent": {ROLES.of(u): v for u, v in (FOUND.persistent or {}).items()},
        },
        # What --check refuses to compare across (compare.comparable).
        "environment": g.environment(ds),
    })
    v = rec.meta["versions"]
    print("  %s | %s | running %s | macOS %s" % (v["rift"], v["rift_cli"], v["running"], v["macos"]),
          flush=True)
    env = rec.meta["environment"]
    print("  displays: %s" % "; ".join(
        "%s %s %sx%s@%s,%s %s%s visible %s" % (r, d["uuid"][:8], d["size"][0], d["size"][1], d["at"][0], d["at"][1],
                                              d["scale"], "x main" if d["main"] else "x", d["visible"])
        for r, d in sorted(env["displays"].items())), flush=True)
    print("  dock: %s, autohide %s; menu bar autohide %s" % (
        env["dock"]["orientation"], env["dock"]["autohide"], env["menu_bar_autohide"]), flush=True)
    # New windows open on the display holding the pointer and the menu bar, so
    # both go to A first: a click on an empty patch of A's wallpaper.
    a = FOUND.arrangement["A"]
    live = list(g.live_frames().values())
    for fx, fy in ((0.5, 0.5), (0.85, 0.85), (0.15, 0.85), (0.85, 0.2)):
        px, py = a[0] + a[2] * fx, a[1] + a[3] * fy
        if not any(g.point_in(f, (px, py)) for f in live):
            g.run([g.MTOOL, "click", "%.0f" % px, "%.0f" % py])
            break
    time.sleep(0.5)
    g.open_windows(labels)


def sides():
    """(toward B from A, toward A from B) for the groups built round two
    displays side by side. Other harnesses legitimately move B between runs;
    those groups measure whichever side it is on and say which in their step
    ids, and refuse when B is not plainly beside A at all."""
    bounds = {r: FOUND.arrangement[r][:4] for r in ("A", "B")}
    to_b = next((d for d in ("left", "right") if neighbour(bounds, "A", d) == ("adjacent", "B")), None)
    to_a = {"left": "right", "right": "left"}.get(to_b)
    if to_b is None or neighbour(bounds, "B", to_a) != ("adjacent", "A"):
        raise Unmeasurable("B is not beside A, left or right (%s); this group is built round two displays "
                           "side by side" % FOUND.arrangement)
    return to_b, to_a


class Phase:
    """Where every window starts for a run of probes: `homes` is label ->
    display, `tiled` the tiles in the order they are tiled, and `canon` the
    displays whose tree shape is pinned -- learnt the first time the phase is
    used, rebuilt whenever a window sent back is re-inserted somewhere else.
    The probes only ever send windows that fit the display they go to, which
    is what pinning the shapes guarantees."""

    def __init__(self, homes, tiled, pinned=("A", "B")):
        self.homes = dict(homes)
        self.tiled = tuple(tiled)
        self.canon = {r: None for r in pinned}

    def but(self, homes=None, tiled=None, pinned=None):
        h = dict(self.homes)
        h.update(homes or {})
        new = Phase(h, self.tiled if tiled is None else tiled,
                    tuple(self.canon) if pinned is None else pinned)
        # The same tiles on the same displays have the same trees: what this
        # phase learnt holds for the new one, and nothing needs rebuilding.
        if new.tiled == self.tiled and all(h[l] == self.homes[l] for l in self.tiled):
            for role in new.canon:
                new.canon[role] = self.canon.get(role)
        return new

    def put(self):
        return g.put(self.homes, self.tiled, self.canon)


def place_windows(rec, phase):
    """Send each window to its home display while it is still a float, then
    tile the tiles in order, so every run builds the same trees."""
    st = rec.step("SETUP", "windows %s, tiled %s" % (
        ", ".join("%s on %s" % kv for kv in sorted(phase.homes.items())), ",".join(phase.tiled) or "none"))
    for label, role in sorted(phase.homes.items()):
        g.send(label, role)
    for label in phase.tiled:
        st.check("tiled-%s" % label, g.toggle_float(label, want_tiled=True), "toggle-float never tiled it")
    snap, _ = g.wait_settled(deadline=6.0)
    for label, role in sorted(phase.homes.items()):
        st.check("%s-on-%s" % (label, role), where(snap, label) == role, where(snap, label))
    for role in phase.canon:
        phase.canon[role] = (snap["layouts"].get(role) or {}).get("tree")
    judge_tiles(st, snap, sorted(set(phase.homes.values())))
    st.result["placements"] = placements(snap)
    st.result["trees"] = trees(snap)
    if not all(c["ok"] for c in st.checks):
        raise StepFailed("setup did not reach its starting layout")
    return snap


def restore(rec):
    """Put back what the run changed, after every verdict. Anything that
    cannot be put back is a problem the host reports loudly."""
    problems = rec.problems
    want = FOUND.config.get(MAC)
    if want is not None and g.config_value(MAC) != want:
        if g.set_config(MAC, want) != want:
            problems.append("move_across_displays is not back to %s" % want)
    # Windows on a display this run attached come home first: detached with
    # them on it, macOS keeps them on that display's desktop, listed under no
    # display, until the same monitor comes back -- for whoever plugs it next.
    if "C" in ROLES.by_uuid.values() and WINS.ids:
        snap = snapshot()
        for label in sorted(snap["windows"]):
            if where(snap, label) == "C" or (snap["windows"][label].get("live_display") == "C"):
                g.send(label, "A")
    for label in list(FOUND.attached):
        g.detach(label)
        FOUND.attached.remove(label)
    ROLES.by_uuid = {u: r for u, r in ROLES.by_uuid.items() if r in ("A", "B")}
    if FOUND.arrangement:
        now = g.arrangement()
        if now.get("A") and not now["A"][4]:
            g.set_main("A")
            time.sleep(2)
        want_xy = FOUND.arrangement["B"][:2]
        if g.arrangement().get("B", [None, None])[:2] != want_xy:
            g.place("B", *want_xy)
        if not g.wait_arrangement({r: v[:2] for r, v in FOUND.arrangement.items()}, deadline=12):
            problems.append("arrangement not restored: found %s, now %s" % (FOUND.arrangement, g.arrangement()))
    # Layout modes, while a window of ours can still carry the command there.
    if WINS.ids:
        snap = snapshot()
        for role, mode in sorted(FOUND.modes.items()):
            now = (snap["layouts"].get(role) or {}).get("mode")
            if mode and now and now != mode and not set_mode(role, mode):
                problems.append("desktop on %s is %s, was %s" % (role, now, mode))
    left = g.close_windows()
    if left:
        problems.append("could not close windows %s" % left)
    if not FOUND.textedit_running and not left:
        g.run(["pkill", "-x", "TextEdit"])
    if FOUND.pointer:
        g.move_pointer(*FOUND.pointer)
    frames = {}
    end = time.time() + 15
    while time.time() < end:
        frames = {ROLES.of(d["uuid"]): g.rect(d.get("frame")) for d in g.query("displays") or []}
        if frames == FOUND.frames:
            break
        time.sleep(0.5)
    if frames != FOUND.frames:
        problems.append("rift's display frames are %s, were %s" % (frames, FOUND.frames))
    if FOUND.persistent is not None:
        now = g.persistent_arrangement(list(FOUND.persistent))
        if now != FOUND.persistent:
            problems.append("macOS's saved arrangement for these displays changed: %s -> %s"
                            % (FOUND.persistent, now))
    if not g.query("displays"):
        problems.append("rift stopped answering")
    if not problems:
        g.journal_clear()
    for p in problems:
        print("  RESTORE PROBLEM: %s" % p, flush=True)


def set_mode(role, mode):
    """`workspace set-layout` acts on the desktop of whatever is focused, so it
    needs a window of ours on that display to carry it; one is borrowed and
    sent back when none is there."""
    snap = snapshot()
    here = [l for l in sorted(snap["windows"]) if where(snap, l) == role]
    borrowed, home = None, None
    if not here:
        if not snap["windows"]:
            return False
        borrowed = sorted(snap["windows"])[0]
        home = where(snap, borrowed)
        g.send(borrowed, role)
        here = [borrowed]
    g.focus(here[0])
    execute("workspace", "set-layout", mode)
    time.sleep(0.6)
    ok = (snapshot()["layouts"].get(role) or {}).get("mode") == mode
    if borrowed is not None:
        g.send(borrowed, home)
    return ok


# ---------------------------------------------------------------- probes

def begin(rec, sid, title, phase):
    """Put the phase's windows in place, then open the step: a probe that
    finds a window somewhere its own phase did not leave it says so."""
    check_time()
    snap0, fixes, rebuilt = phase.put()
    st = rec.step(sid, title)
    st.check("started-home", not fixes, "; ".join(fixes))
    if rebuilt:
        st.note("rebuilt the tree on %s" % "; ".join(rebuilt))
    return st, snap0


def probe_move(rec, sid, title, label, phase, args, target=None, floating=False,
               bounds=None, direction=None, focus_first=False, roles=None):
    """One `display move-window`: start from the phase, run it, judge it, and
    send the window back if it moved. `target` is the display the command
    names; `bounds` and `direction` judge a directional pick instead."""
    st, snap0 = begin(rec, sid, title, phase)
    source = where(snap0, label)
    if focus_first:
        st.check("focused-first", g.focus(label), "could not focus %s" % label)
        snap0 = snapshot()
    do(st, "display", "move-window", *args)
    after, moved = watch(label, source)
    st.result["moved"] = moved
    if direction is not None:
        judge_pick(st, "display move-window", where(after, label) if moved else "none", source, bounds,
                   direction)
    if moved:
        judge_move(st, snap0, after, label, source, target=target, floating=floating, roles=roles)
    elif target is not None and target != source:
        st.result["landed"] = where(after, label)
        st.result["placements"] = placements(after)
        st.result["trees"] = trees(after)
        st.check("accepted", st.exit == 0, st.error or "exit %s" % st.exit)
        st.check("landed-where-asked", False, "asked for %s, stayed on %s" % (target, source))
        dump_trace(st)
    else:
        judge_stay(st, snap0, after, label)
    if moved and where(after, label) != source:
        back, ok = g.send(label, source)
        st.check("sent-back", ok, "could not send %s back to %s" % (label, source))
        # There and back: what the source display's tree looks like with the
        # window home again. A float must come back at its size; a tile gets
        # whatever slot the tree gives it on re-entry, which is recorded.
        st.result["after_return"] = g.layout_summary(back, source)
        if floating:
            f0, f2 = g.frame_of(snap0, label), g.frame_of(back, label)
            st.check("size-kept-there-and-back", f0 and f2 and abs(f0[2] - f2[2]) <= TOL
                     and abs(f0[3] - f2[3]) <= TOL, "%s -> %s" % (f0, f2))
        else:
            failing = sum(1 for c in st.checks if not c.get("ok"))
            judge_tiles(st, back, [source], tag="-after-return")
            # A tile left off its slot on the way home is decided by what rift
            # wrote and what the window server did with it, which only the
            # flight recorder holds (the merged build left one 83 px short).
            if sum(1 for c in st.checks if not c.get("ok")) > failing:
                dump_trace(st)
    return st, after


def off_centre(frame):
    """A point inside a window but well away from its centre. `display focus`
    warps to the centre of the window it focuses, so a pointer parked on that
    centre could not tell a warp onto this window from no warp at all; inside
    the window, rift's own mouse_follows_focus leaves it alone (FO-10)."""
    return (frame[0] + frame[2] * 0.3, frame[1] + frame[3] * 0.7)


def probe_focus(rec, sid, title, label, phase, args, bounds=None, direction=None):
    """One `display focus`: the pointer and keyboard focus start on `label`,
    and where the pointer ends says which display was picked."""
    st, snap0 = begin(rec, sid, title, phase)
    source = where(snap0, label)
    g.move_pointer(*off_centre(g.frame_of(snap0, label)))
    st.check("focused-first", g.focus(label), "could not focus %s" % label)
    snap0 = snapshot()
    do(st, "display", "focus", *args)
    picked = pointer_moved_from(snap0)
    st.check("accepted", st.exit == 0, st.error or "exit %s" % st.exit)
    if direction is not None:
        judge_pick(st, "display focus", picked, source, bounds, direction)
    else:
        st.result["picked"] = picked
    st.result["active_context_after"] = snapshot()["active_context"]
    return st, picked


def probe_node(rec, sid, title, label, phase, direction, expect=None, bounds=None):
    """One `layout move-node` on a focused tile. `expect` is the display it
    must end on; with `bounds` the pick is judged as a direction instead."""
    st, snap0 = begin(rec, sid, title, phase)
    source = where(snap0, label)
    st.check("focused-first", g.focus(label), "could not focus %s" % label)
    snap0 = snapshot()
    do(st, "layout", "move-node", direction)
    after, moved = watch(label, source)
    st.result["moved"] = moved
    landed = where(after, label)
    if bounds is not None:
        judge_pick(st, "layout move-node", landed if moved else "none", source, bounds, direction)
    if expect == source or (expect is None and not moved):
        judge_stay(st, snap0, after, label)
    else:
        judge_move(st, snap0, after, label, source, target=expect, roles=sorted(ROLES.by_uuid.values()))
    if moved and landed != source:
        back, ok = g.send(label, source)
        st.check("sent-back", ok, "could not send %s back to %s" % (label, source))
        st.result["after_return"] = g.layout_summary(back, source)
    return st, moved


def edge_tile(snap, role, direction):
    """The tile of ours at the `direction` edge of a display's layout."""
    frames = (snap["layouts"].get(role) or {}).get("frames") or {}
    if not frames:
        return None
    if direction == "left":
        return min(frames, key=lambda l: (frames[l][0], frames[l][1]))
    if direction == "right":
        return max(frames, key=lambda l: (frames[l][0] + frames[l][2], -frames[l][1]))
    if direction == "up":
        return min(frames, key=lambda l: (frames[l][1], frames[l][0]))
    return max(frames, key=lambda l: (frames[l][1] + frames[l][3], -frames[l][0]))


def just_tiled_move(rec, sid, title, label, phase, target, attempts=3):
    """A tile sent to another display the moment it has been tiled, as the
    first move of a run is: float it, tile it, and send it while rift's own
    layout writes for the tiling may still be in flight. The one time a tile
    failed to land in this harness's runs was that first move."""
    st = None
    landed = []
    for i in range(attempts):
        phase.put()
        if st is None:
            st = rec.step(sid, title)
        g.toggle_float(label, want_tiled=False)
        g.toggle_float(label, want_tiled=True)
        snap0 = snapshot()
        source = where(snap0, label)
        execute("display", "move-window", "--uuid", ROLES.uuid(target), "--window-id", WINS.idx(label))
        after, moved = watch(label, source)
        now = where(after, label)
        landed.append(now)
        lay = after["layouts"].get(source) or {}
        st.note("attempt %d: landed %s, %s frame %s, %s tree %s" % (
            i + 1, now, label, g.frame_of(after, label), source, lay.get("tree")))
        if now != target:
            dump_trace(st)
        if now != source:
            g.send(label, source)
    st.result["attempts"] = attempts
    st.check("lands-every-time", all(l == target for l in landed),
             "landed %d of %d times (%s)" % (sum(1 for l in landed if l == target), attempts, ", ".join(landed)))
    return st


def repeated_move(rec, sid, title, label, phase, target, attempts=3):
    """The same move several times, each from the phase's start: for a move
    that is known to land only sometimes, which a single probe would record
    as noise. The outcomes go in the notes; the check is that it always lands."""
    st = None
    landed = []
    for i in range(attempts):
        snap0, fixes, rebuilt = phase.put()
        if st is None:
            st = rec.step(sid, title)
            st.result["size_before"] = (g.frame_of(snap0, label) or [0, 0, 0, 0])[2:]
            st.result["fits_target"] = g.fits(snap0, label, target)
        source = where(snap0, label)
        execute("display", "move-window", "--uuid", ROLES.uuid(target), "--window-id", WINS.idx(label))
        after, moved = watch(label, source)
        now = where(after, label)
        landed.append(now)
        lay = after["layouts"].get(source) or {}
        st.note("attempt %d: landed %s, %s frame %s, %s tree %s" % (
            i + 1, now, label, g.frame_of(after, label), source, lay.get("tree")))
        if now != target:
            dump_trace(st)
        if now != source:
            g.send(label, source)
    st.result["attempts"] = attempts
    st.check("lands-every-time", all(l == target for l in landed),
             "landed %d of %d times (%s)" % (sum(1 for l in landed if l == target), attempts, ", ".join(landed)))
    return st


# ------------------------------------------------------------------ groups

def surface(rec):
    """The display commands' flags as this build's CLI declares them. Names and
    selectors change shape across a merge more often than behaviour does, and
    a harness that only runs the old spelling reports the new one as a broken
    move."""
    st = rec.step("CLI-display", "the `display` subcommands and their flags")
    _, out, _ = g.run([g.CLI, "execute", "display", "--help"])
    subs, section = [], False
    for line in out.splitlines():
        if line.strip().lower().startswith("commands:"):
            section = True
            continue
        if section:
            if not line.strip() or not line.startswith("  "):
                if subs:
                    break
                continue
            name = line.split()[0]
            if name != "help":
                subs.append(name)
    flags = {}
    for sub in subs:
        _, text, _ = g.run([g.CLI, "execute", "display", sub, "--help"])
        flags[sub] = sorted(set(re.findall(r"(--[a-z][a-z-]*)", text)) - {"--help"})
    st.result["subcommands"] = subs
    st.result["flags"] = flags
    st.check("move-window-selectors", {"--direction", "--index", "--uuid", "--window-id"}
             <= set(flags.get("move-window", [])), flags.get("move-window"))
    st.check("focus-selectors", {"--direction", "--index", "--uuid"} <= set(flags.get("focus", [])),
             flags.get("focus"))
    if "--follow" in flags.get("move-window", []):
        st.note("display move-window now takes --follow, which this harness does not exercise yet")


def g_moves(rec):
    """`display move-window` by uuid, index and direction, tiled and floating,
    the focused window by default; `move-mouse-to-index/uuid`; per-display
    layout modes across a move; `layout move-node` at the layout edge with
    move_across_displays off and on; which display and window the "current
    display" commands act on when the pointer and keyboard focus are on
    different displays; and a tile too big for the display it is sent to. In
    the arrangement as found; in the guest as found, B is left of A at a
    negative origin, and the step ids name the directions actually used."""
    prepare(rec, ("a", "b", "c", "e", "d"))
    to_b, to_a = sides()
    surface(rec)
    # a fills A's left half; b, c and e share the right half, so each of them
    # fits on B, which is smaller than A both ways.
    home = Phase({"a": "A", "b": "A", "c": "A", "e": "A", "d": "A"}, ("a", "b", "c", "e"))
    place_windows(rec, home)
    bounds = {r: FOUND.arrangement[r][:4] for r in ("A", "B")}
    order = sorted(("A", "B"), key=lambda r: (bounds[r][0], bounds[r][1]))

    def move(sid, title, label, target, args, phase=home, **kw):
        return probe_move(rec, sid, title, label, phase, args, target=target, **kw)

    st, after = move("MV-uuid-to-B", "tiled b to B by uuid", "b", "B",
                     ["--uuid", "{uuid:B}", "--window-id", "{idx:b}"])
    lay_b = after["layouts"].get("B") or {}
    lone, area = (lay_b.get("frames") or {}).get("b"), lay_b.get("container")
    st.check("lone-tile-fills-B", g.close(lone, area) and g.close(g.frame_of(after, "b"), area),
             "tree %s, live %s, B's tiling area %s" % (lone, g.frame_of(after, "b"), area))
    # Left of the origin a sign error puts the tile at +x or across the seam.
    fb_, db = g.frame_of(after, "b"), display_frame(after, "B")
    if db is not None and db[0] < 0:
        st.check("negative-origin-kept", fb_ is not None and fb_[0] < 0 and fb_[0] + fb_[2] <= TOL
                 and fb_[0] >= db[0] - TOL, "b at %s on B %s" % (fb_, db))
    for i in (0, 1):
        move("MV-index-%d" % i, "tiled b to index %d (%s)" % (i, order[i]), "b", order[i],
             ["--index", str(i), "--window-id", "{idx:b}"])
    move("MV-index-9", "tiled b to index 9, which no display has", "b", "A",
         ["--index", "9", "--window-id", "{idx:b}"])
    move("MV-uuid-bogus", "tiled b to a uuid no display has", "b", "A",
         ["--uuid", BOGUS_UUID, "--window-id", "{idx:b}"])
    move("MV-dir-%s-A" % to_b, "tiled c %s from A, toward B" % to_b, "c", "B",
         ["--direction", to_b, "--window-id", "{idx:c}"])
    for d in [d for d in DIRS if d != to_b]:
        probe_move(rec, "MV-dir-%s-A" % d, "tiled c %s from A" % d, "c", home,
                   ["--direction", d, "--window-id", "{idx:c}"], bounds=bounds, direction=d)
    move("MV-focused-%s" % to_b, "the focused tile e %s, no window id" % to_b, "e", "B", ["--direction", to_b],
         focus_first=True)

    # From B: b alone there is B's size, which still fits A.
    home_b = home.but(homes={"b": "B"})
    move("MV-dir-%s-B" % to_a, "tiled b %s from B, toward A" % to_a, "b", "A",
         ["--direction", to_a, "--window-id", "{idx:b}"], phase=home_b)
    probe_move(rec, "MV-dir-%s-B" % to_b, "tiled b %s from B" % to_b, "b", home_b,
               ["--direction", to_b, "--window-id", "{idx:b}"], bounds=bounds, direction=to_b)
    move("MV-focused-%s-B" % to_a, "the focused tile b %s from B, no window id" % to_a, "b", "A",
         ["--direction", to_a], phase=home_b, focus_first=True)

    # Floating d, never tiled: its size kept, inside the target, nowhere near
    # stale global coordinates (DC-50).
    snap, _, _ = home.put()
    st = rec.step("FL-start", "floating d as TextEdit opened it")
    # Where TextEdit opens a document is TextEdit's choice (it moved between
    # two runs of the same build), so only the size is compared.
    opened = g.rel(g.frame_of(snap, "d"), display_frame(snap, "A")[:2])
    st.note("TextEdit opened d at %s" % opened)
    st.result["size"] = opened[2:] if opened else None
    st.result["fits_B"] = g.fits(snap, "d", "B")
    st.check("d-floating", (snap["windows"].get("d") or {}).get("floating"), "d is not floating")
    move("FL-uuid-to-B", "floating d to B by uuid", "d", "B", ["--uuid", "{uuid:B}", "--window-id", "{idx:d}"],
         floating=True)
    move("FL-dir-%s" % to_b, "floating d %s from A" % to_b, "d", "B",
         ["--direction", to_b, "--window-id", "{idx:d}"], floating=True)
    move("FL-uuid-to-A", "floating d from B back to A by uuid", "d", "A",
         ["--uuid", "{uuid:A}", "--window-id", "{idx:d}"], phase=home.but(homes={"d": "B"}), floating=True)

    # A tile untiled with a plain toggle keeps its tile frame as a float.
    home.put()
    st = rec.step("FL-untile-e", "e untiled on A")
    st.check("untiled", g.toggle_float("e", want_tiled=False), "toggle-float never floated e")
    snap, _ = g.wait_settled()
    st.result["float"] = g.rel(g.frame_of(snap, "e"), display_frame(snap, "A")[:2])
    st.result["trees"] = trees(snap)
    judge_tiles(st, snap, ["A"])
    floated = home.but(tiled=("a", "b", "c"))
    move("FL-untiled-to-B", "untiled e to B by uuid", "e", "B", ["--uuid", "{uuid:B}", "--window-id", "{idx:e}"],
         phase=floated, floating=True)
    st = rec.step("FL-retile-e", "e tiled again on A: where a float joins the tree")
    st.check("retiled", g.toggle_float("e", want_tiled=True), "toggle-float never tiled e")
    snap, _ = g.wait_settled()
    st.result["trees"] = trees(snap)
    judge_tiles(st, snap, ["A"])

    # Per-display layout modes: B in stack, A as found, tiles crossing both ways.
    lm = home.but(homes={"c": "B"})
    lm.put()
    st = rec.step("LM-B-stack", "B's desktop set to stack with c on it, A's left as found")
    st.check("focused-c", g.focus("c"), "could not focus c")
    do(st, "workspace", "set-layout", "stack")
    time.sleep(0.8)
    snap, _ = g.wait_settled()
    st.result["trees"] = trees(snap)
    st.check("B-is-stack", (snap["layouts"].get("B") or {}).get("mode") == "stack", trees(snap).get("B"))
    st.check("A-unchanged", (snap["layouts"].get("A") or {}).get("mode") == FOUND.modes.get("A"),
             trees(snap).get("A"))
    stacked = lm.but(pinned=("A",))   # a stack's tree is not rebuilt by tiling
    try:
        for sid, title, label, phase, target in (
                ("LM-b-into-stack", "tiled b from A into stacked B", "b", stacked, "B"),
                ("LM-c-out-of-stack", "tiled c from stacked B into A", "c",
                 stacked.but(homes={"b": "B"}, pinned=("A",)), "A")):
            st, after = probe_move(rec, sid, title, label, phase,
                                   ["--uuid", "{uuid:%s}" % target, "--window-id", "{idx:%s}" % label],
                                   target=target, roles=["A", "B"])
            st.check("B-still-stack", (after["layouts"].get("B") or {}).get("mode") == "stack",
                     trees(after).get("B"))
            st.check("A-still-as-found", (after["layouts"].get("A") or {}).get("mode") == FOUND.modes.get("A"),
                     trees(after).get("A"))
    finally:
        stacked.put()
        st = rec.step("LM-B-back", "B's desktop set back to %s" % FOUND.modes.get("B"))
        st.check("focused-c", g.focus("c"), "could not focus c")
        do(st, "workspace", "set-layout", FOUND.modes.get("B") or "bsp")
        time.sleep(0.8)
        snap, _ = g.wait_settled()
        st.result["trees"] = trees(snap)
        st.check("B-mode-restored", (snap["layouts"].get("B") or {}).get("mode") == FOUND.modes.get("B"),
                 trees(snap).get("B"))

    # move-mouse-to-index and -uuid: which display each selector names, read
    # from where the pointer goes. What it then does to focus is the
    # focus-warps harness's to judge.
    for sid, args, want in (("MM-index-0", ["move-mouse-to-index", "0"], order[0]),
                            ("MM-index-1", ["move-mouse-to-index", "1"], order[1]),
                            ("MM-index-2", ["move-mouse-to-index", "2"], "none"),
                            ("MM-uuid-B", ["move-mouse-to-uuid", "{uuid:B}"], "B"),
                            ("MM-uuid-bogus", ["move-mouse-to-uuid", BOGUS_UUID], "none")):
        st, snap0 = begin(rec, sid, "display %s" % " ".join(args), home)
        g.move_pointer(*off_centre(g.frame_of(snap0, "a")))
        snap0 = snapshot()
        do(st, "display", *args)
        picked = pointer_moved_from(snap0)
        st.result["picked"] = picked
        st.check("picks-%s" % want, picked == want, "picked %s; physical order %s" % (picked, order))

    edge_probes(rec, home, to_b, to_a)
    current_display(rec, home, to_b, to_a)

    # Too big for B: a fills A's height, and alone it fills all of A. rift
    # centres a window's old frame on the target before laying it out, so a
    # frame bigger than B hangs over the seam or off B's edge on the way.
    repeated_move(rec, "MV-too-tall-to-B", "tile a (A's full height) to B by uuid, three times", "a", home, "B")
    lone = home.but(tiled=("a",), pinned=("A",))
    repeated_move(rec, "MV-too-big-to-B", "tile a alone on A (A's full size) to B by uuid, three times", "a",
                  lone, "B")
    just_tiled_move(rec, "MV-just-tiled-to-B", "tile a alone on A sent to B the moment it is tiled, three times",
                    "a", lone, "B")
    home.put()


def edge_probes(rec, home, to_b, to_a):
    """`layout move-node` from a tile at the edge of its display's layout,
    toward the other display. The fork's rule: with move_across_displays off
    (the developer's config) a window changes display only when told to."""
    st = rec.step("ME-config-as-found", "move_across_displays as the guest config sets it")
    st.result["move_across_displays"] = g.config_value(MAC)
    st.check("found-off", FOUND.config.get(MAC) is False, "the guest config has it %s" % FOUND.config.get(MAC))
    snap, _, _ = home.put()
    edge = edge_tile(snap, "A", to_b)
    on_b = home.but(homes={"c": "B"})
    probe_node(rec, "ME-off-%s-edge-A" % to_b, "move-node %s from A's edge tile %s, crossing off" % (to_b, edge),
               edge, home, to_b, expect="A")
    probe_node(rec, "ME-off-%s-edge-B" % to_a, "move-node %s from B's only tile, crossing off" % to_a, "c", on_b,
               to_a, expect="B")
    st = rec.step("ME-config-on", "move_across_displays set on")
    st.check("set-on", g.set_config(MAC, True) is True, "config get does not read true after config set")
    try:
        probe_node(rec, "ME-on-%s-edge-B" % to_a, "move-node %s from B's only tile, crossing on" % to_a, "c", on_b,
                   to_a, expect="A")
        probe_node(rec, "ME-on-%s-edge-A" % to_b, "move-node %s from A's edge tile %s, crossing on" % (to_b, edge),
                   edge, home, to_b, expect="B")
    finally:
        st = rec.step("ME-config-restored", "move_across_displays set back off")
        st.check("set-off", g.set_config(MAC, False) is False, "config get does not read false after config set")


def current_display(rec, home, to_b, to_a):
    """Commands that act on "the current display" while keyboard focus (and
    the menu bar) is on A and the pointer is over B: which display a direction
    is measured from, and which window a move without --window-id takes. Both
    are recorded; neither is a guarantee the fork has written down."""
    split_phase = home.but(homes={"b": "B"})

    def split(sid, title):
        st, snap = begin(rec, sid, title, split_phase)
        st.check("focused-c", g.focus("c"), "could not focus c")
        g.move_pointer(*off_centre(g.frame_of(snapshot(), "b")))
        time.sleep(0.4)
        snap = snapshot()
        st.result["before"] = {"menu_bar": snap["menu_bar"], "pointer": snap["pointer_display"],
                               "active_context": snap["active_context"]}
        return st, snap

    for direction in (to_a, to_b):
        st, snap0 = split("CD-focus-%s" % direction, "display focus %s, focus on A, pointer over B" % direction)
        do(st, "display", "focus", "--direction", direction)
        st.result["picked"] = pointer_moved_from(snap0)
        st.result["menu_bar_after"] = snapshot()["menu_bar"]
        st.check("accepted", st.exit == 0, st.error)
    for direction in (to_b, to_a):
        st, snap0 = split("CD-move-%s" % direction,
                          "display move-window %s, no window id, focus on A, pointer over B" % direction)
        do(st, "display", "move-window", "--direction", direction)
        time.sleep(QUIET)
        after, _ = g.wait_settled(deadline=3.0)
        moved = sorted(l for l in after["windows"] if where(after, l) != where(snap0, l))
        st.result["placements"] = placements(after)
        st.result["moved"] = moved
        st.check("accepted", st.exit == 0, st.error)
        judge_tiles(st, after, ["A", "B"])
        for label in moved:
            _, ok = g.send(label, split_phase.homes[label])
            st.check("sent-back-%s" % label, ok, "could not send %s back" % label)


# ---------------------------------------------------------- selection matrix

def load_arrangements(group):
    with open(os.path.join(HERE, "fixtures", "arrangements.json")) as fh:
        return json.load(fh)["groups"][group]


def resolve(expr, sizes):
    """An arrangement coordinate: a number, or arithmetic on Aw, Ah, Bw, Bh
    (each display's size in points), so the fixture describes a shape rather
    than this guest's pixel counts."""
    if isinstance(expr, (int, float)):
        return int(expr)
    names = {"Aw": sizes["A"][0], "Ah": sizes["A"][1], "Bw": sizes["B"][0], "Bh": sizes["B"][1]}
    if not re.match(r"^[\sABwh0-9+\-*/().]+$", expr):
        raise ValueError("bad arrangement expression %r" % expr)
    return int(round(eval(expr, {"__builtins__": {}}, names)))


def arrange(rec, arr, phase):
    """Put B where the fixture says, relative to A at the origin, and wait for
    rift to lay both displays out again."""
    check_time()
    sizes = {r: v[2:4] for r, v in FOUND.arrangement.items()}
    x, y = resolve(arr["x"], sizes), resolve(arr["y"], sizes)
    phase.put()
    st = rec.step("ARR-%s" % arr["name"], "B at %s, %s relative to A: %s" % (arr["x"], arr["y"], arr["why"]))
    g.place("B", x, y)
    g.wait_arrangement({"A": [0, 0], "B": [x, y]}, deadline=8)
    snap, _ = g.wait_settled(deadline=8.0)
    got = g.arrangement()
    st.result["asked"] = [x, y]
    st.result["placed"] = got.get("B", [None, None])[:2]
    st.result["visible"] = {r: g.rel(display_frame(snap, r), (cg_frame(snap, r) or [0, 0])[:2])
                            for r in sorted(snap["displays"])}
    st.result["trees"] = trees(snap)
    st.check("placed-where-asked", st.result["placed"] == [x, y],
             "asked for %s, macOS put B at %s" % ([x, y], st.result["placed"]))
    st.check("A-still-main-at-origin", got.get("A", [None])[:2] == [0, 0] and got["A"][4], got.get("A"))
    for label, role in sorted(phase.homes.items()):
        st.check("%s-still-on-%s" % (label, role), where(snap, label) == role, where(snap, label))
    judge_tiles(st, snap, ["A", "B"])
    return snap


def g_select(rec, group):
    """Each source display and direction, in each arrangement of the group:
    which display `display focus`, `display move-window` and (crossing on)
    `layout move-node` pick, that crossing off never crosses, and a tile
    moved each way by uuid lands on its slot wherever B now is."""
    prepare(rec, ("a", "c", "e", "b", "d"))
    # Three tiles on A, so every one that leaves for B fits it, and a window
    # arriving on A splits one of them and is small enough to go back.
    phase = Phase({"a": "A", "c": "A", "e": "A", "b": "B", "d": "A"}, ("a", "c", "e", "b"))
    place_windows(rec, phase)
    d_on_b = phase.but(homes={"d": "B"})
    for arr in load_arrangements(group):
        snap = arrange(rec, arr, phase)
        name = arr["name"]
        bounds = {r: cg_frame(snap, r) for r in ("A", "B")}
        for src, label in (("A", "a"), ("B", "b")):
            for d in DIRS:
                probe_focus(rec, "SEL-%s-focus-%s-%s" % (name, d, src), "display focus %s from %s" % (d, src),
                            label, phase, ["--direction", d], bounds=bounds, direction=d)
        order = sorted(("A", "B"), key=lambda r: (bounds[r][0], bounds[r][1]))
        for i in range(3):
            st, picked = probe_focus(rec, "SEL-%s-focus-index-%d" % (name, i), "display focus --index %d" % i,
                                     "a", phase, ["--index", str(i)])
            # Physical order is by origin, left to right, then top to bottom.
            want = order[i] if i < len(order) else "none"
            st.check("index-picks-physical-order", picked == want,
                     "index %d picked %s, physical order %s" % (i, picked, order))
        # Direction picks for `display move-window` with the small float d, so
        # the frame rift carries across always fits.
        for src, ph in (("A", phase), ("B", d_on_b)):
            for d in DIRS:
                probe_move(rec, "SEL-%s-move-%s-%s" % (name, d, src), "display move-window %s from %s (float)"
                           % (d, src), "d", ph, ["--direction", d, "--window-id", "{idx:d}"], floating=True,
                           bounds=bounds, direction=d, roles=["A", "B"])
        # A tile each way by uuid: its frames on B wherever B sits, negative
        # y included.
        probe_move(rec, "SEL-%s-tile-to-B" % name, "tiled c to B by uuid", "c", phase,
                   ["--uuid", "{uuid:B}", "--window-id", "{idx:c}"], target="B", roles=["A", "B"])
        probe_move(rec, "SEL-%s-tile-to-A" % name, "tiled b to A by uuid", "b", phase,
                   ["--uuid", "{uuid:A}", "--window-id", "{idx:b}"], target="A", roles=["A", "B"])
        crossed = []
        snap, _, _ = phase.put()
        edges = {d: edge_tile(snap, "A", d) for d in DIRS}
        st = rec.step("SEL-%s-config-on" % name, "move_across_displays on")
        st.check("set-on", g.set_config(MAC, True) is True, "config set refused")
        try:
            for src in ("A", "B"):
                for d in DIRS:
                    label = edges[d] if src == "A" else "b"
                    st, moved = probe_node(rec, "SEL-%s-node-%s-%s" % (name, d, src),
                                           "layout move-node %s from %s's edge tile %s, crossing on"
                                           % (d, src, label), label, phase, d, bounds=bounds)
                    if moved:
                        crossed.append((src, label, d))
        finally:
            st = rec.step("SEL-%s-config-off" % name, "move_across_displays back off")
            st.check("set-off", g.set_config(MAC, False) is False, "config set refused")
        # Wherever crossing was possible, off must keep the window home.
        for src, label, d in crossed:
            probe_node(rec, "SEL-%s-node-off-%s-%s" % (name, d, src),
                       "layout move-node %s from %s with crossing off" % (d, src), label, phase, d, expect=src)


# ------------------------------------------------------------------- HiDPI

def g_hidpi(rec):
    """A third display at 2x: rift's frame for it is in points, tiles and
    floats moved onto it and back keep their sizes in points, and directions
    and indices pick sensibly with three displays."""
    prepare(rec, ("a", "b", "c", "d"))
    to_b, to_a = sides()
    to_c = to_a   # C goes on the side of A away from B
    home = Phase({"a": "A", "b": "A", "c": "A", "d": "A"}, ("a", "b", "c"), pinned=("A",))
    place_windows(rec, home)
    st = rec.step("HD-attach", "a 1280x720 display at 2x attached %s of A" % to_c)
    FOUND.attached.append(HIDPI["label"])
    FOUND.journal()
    uuid = g.attach(HIDPI["label"], HIDPI["width"], HIDPI["height"], HIDPI["serial"], HIDPI["hidpi"])
    ROLES.assign(uuid, "C")
    cx = FOUND.arrangement["A"][2] if to_c == "right" else -HIDPI["width"]
    g.place("C", cx, 0)
    g.wait_arrangement({"A": [0, 0], "B": FOUND.arrangement["B"][:2], "C": [cx, 0]}, deadline=10)
    time.sleep(2.0)
    snap, _ = g.wait_settled(deadline=8.0)
    c = snap["displays"].get("C") or {}
    origin = (c.get("cg") or [0, 0])[:2]
    st.result["C"] = {"cg": g.rel(c.get("cg"), origin), "frame": g.rel(c.get("frame"), origin),
                      "scale": c.get("scale")}
    st.result["trees"] = trees(snap)
    is_2x = st.check("C-is-2x", c.get("scale") == "2x", c.get("scale"))
    in_points = st.check("C-sized-in-points", c.get("cg") is not None
                         and c["cg"][2:] == [HIDPI["width"], HIDPI["height"]], "window server bounds %s" % c.get("cg"))
    st.check("rift-frame-in-points", c.get("frame") is not None and c.get("cg") is not None
             and g.contains(c["cg"], c["frame"], 0), "rift frame %s, window server %s" % (c.get("frame"), c.get("cg")))
    now = g.arrangement()
    st.check("A-B-unmoved", now.get("A", [None])[:2] == [0, 0] and now.get("B", [None])[:2] == FOUND.arrangement["B"][:2],
             now)
    for label in ("a", "b", "c", "d"):
        st.check("%s-still-on-A" % label, where(snap, label) == "A", where(snap, label))
    judge_tiles(st, snap, ["A"])
    if not (is_2x and in_points):
        # Measured on 2026-11-22: `vdisp ... hidpi` came up as 2560x1440 at
        # 1x, so C was bigger than A and every probe below would be about a
        # third 1x display and the too-big move, not about 2x at all.
        raise StepFailed("the 2x display came up as %s at %s, not %dx%d at 2x; nothing here would test 2x"
                         % (c.get("cg"), c.get("scale"), HIDPI["width"], HIDPI["height"]))
    try:
        st, after = probe_move(rec, "HD-tile-to-C", "tiled b from 1x A to 2x C", "b", home,
                               ["--uuid", "{uuid:C}", "--window-id", "{idx:b}"], target="C", roles=["A", "C"])
        lay_c = after["layouts"].get("C") or {}
        area = lay_c.get("container")
        st.check("lone-tile-fills-C-in-points", g.close(g.frame_of(after, "b"), area) and area is not None
                 and area[2] <= HIDPI["width"], "b %s, C's tiling area %s" % (g.frame_of(after, "b"), area))
        probe_move(rec, "HD-tile-to-A", "tiled b from 2x C back to 1x A", "b", home.but(homes={"b": "C"}),
                   ["--uuid", "{uuid:A}", "--window-id", "{idx:b}"], target="A", roles=["A", "C"])
        probe_move(rec, "HD-float-to-C", "floating d from 1x A to 2x C", "d", home,
                   ["--uuid", "{uuid:C}", "--window-id", "{idx:d}"], target="C", floating=True)
        probe_move(rec, "HD-float-to-A", "floating d from 2x C back to 1x A", "d", home.but(homes={"d": "C"}),
                   ["--uuid", "{uuid:A}", "--window-id", "{idx:d}"], target="A", floating=True)
        snap = snapshot()
        bounds = {r: cg_frame(snap, r) for r in ("A", "B", "C")}
        for src, d in (("A", to_c), ("A", to_b), ("C", to_b), ("B", to_a)):
            probe_move(rec, "HD-move-%s-%s" % (d, src), "floating d %s from %s, three displays" % (d, src), "d",
                       home.but(homes={"d": src}), ["--direction", d, "--window-id", "{idx:d}"], floating=True,
                       bounds=bounds, direction=d, roles=["A", "B", "C"])
        order = sorted(("A", "B", "C"), key=lambda r: (bounds[r][0], bounds[r][1]))
        for i in range(4):
            st, after = probe_move(rec, "HD-move-index-%d" % i, "floating d to index %d, three displays" % i,
                                   "d", home, ["--index", str(i), "--window-id", "{idx:d}"], floating=True,
                                   roles=["A", "B", "C"])
            want = order[i] if i < len(order) else "A"
            st.check("index-picks-physical-order", where(after, "d") == want,
                     "index %d put d on %s, physical order %s" % (i, where(after, "d"), order))
        probe_focus(rec, "HD-focus-%s-C" % to_b, "display focus %s from C, three displays" % to_b, "b",
                    home.but(homes={"b": "C"}), ["--direction", to_b], bounds=bounds, direction=to_b)
        home.put()
    finally:
        # If the windows cannot come home this raises, and restore() brings
        # them back from C before it detaches it.
        st = rec.step("HD-detach", "the 2x display detached again")
        home.put()
        g.detach(HIDPI["label"])
        FOUND.attached.remove(HIDPI["label"])
        FOUND.journal()
        ok = g.wait_arrangement({r: v[:2] for r, v in FOUND.arrangement.items()}, deadline=10)
    snap, _ = g.wait_settled(deadline=8.0)
    st.check("two-displays-again", ok and len(cg.displays()) == 2, g.dtool_list())
    for label in ("a", "b", "c", "d"):
        st.check("%s-on-A" % label, where(snap, label) == "A", where(snap, label))
    judge_tiles(st, snap, ["A"])


# ---------------------------------------------------------------- main display

def g_setmain(rec):
    """B made the main display and back. Every tile and the float keep their
    place relative to their own display while the global origin moves under
    them, and the move commands still pick the right display."""
    prepare(rec, ("a", "c", "e", "b", "d"))
    to_b, to_a = sides()
    phase = Phase({"a": "A", "c": "A", "e": "A", "b": "B", "d": "A"}, ("a", "c", "e", "b"))
    snap = place_windows(rec, phase)

    def rels(s):
        return {l: g.rel(g.frame_of(s, l), (cg_frame(s, where(s, l)) or [0, 0])[:2])
                for l in sorted(s["windows"]) if where(s, l) in ("A", "B")}

    base = rels(snap)
    st = rec.step("SM-before", "A main at the origin, B %s of it" % to_b)
    st.result["frames"] = base
    st.result["menu_bar"] = snap["menu_bar"]
    st = rec.step("SM-B-main", "dtool setmain B: the origin moves to B")
    g.set_main("B")
    bx, by = FOUND.arrangement["B"][:2]
    moved_ok = g.wait_arrangement({"B": [0, 0], "A": [-bx, -by]}, deadline=10)
    snap, _ = g.wait_settled(deadline=10.0)
    st.check("B-is-main", moved_ok and g.arrangement().get("B", [0] * 6)[4], g.dtool_list())
    now = rels(snap)
    st.result["frames"] = now
    st.result["trees"] = trees(snap)
    st.result["menu_bar"] = snap["menu_bar"]
    st.result["rift_display_order"] = [ROLES.of(d.get("uuid")) for d in g.query("displays") or []]
    for label in sorted(base):
        st.check("%s-kept-its-place" % label, g.close(base[label], now.get(label)),
                 "relative to its display %s -> %s" % (base[label], now.get(label)))
    for label, role in sorted(phase.homes.items()):
        st.check("%s-still-on-%s" % (label, role), where(snap, label) == role, where(snap, label))
    judge_tiles(st, snap, ["A", "B"])
    try:
        bounds = {r: cg_frame(snap, r) for r in ("A", "B")}
        order = sorted(("A", "B"), key=lambda r: (bounds[r][0], bounds[r][1]))
        probe_move(rec, "SM-move-b-to-A", "tiled b to A by uuid, B main", "b", phase,
                   ["--uuid", "{uuid:A}", "--window-id", "{idx:b}"], target="A", roles=["A", "B"])
        probe_move(rec, "SM-move-c-index-%d" % order.index("B"), "tiled c to B's index, B main", "c", phase,
                   ["--index", str(order.index("B")), "--window-id", "{idx:c}"], target="B", roles=["A", "B"])
        probe_move(rec, "SM-move-c-%s" % to_b, "tiled c %s from A, B main" % to_b, "c", phase,
                   ["--direction", to_b, "--window-id", "{idx:c}"], target="B", roles=["A", "B"])
        probe_move(rec, "SM-float-d-to-B", "floating d to B, B main", "d", phase,
                   ["--uuid", "{uuid:B}", "--window-id", "{idx:d}"], target="B", floating=True)
        for src, label, d in (("A", "a", to_b), ("B", "b", to_a)):
            probe_focus(rec, "SM-focus-%s-%s" % (d, src), "display focus %s from %s, B main" % (d, src), label,
                        phase, ["--direction", d], bounds=bounds, direction=d)
        phase.put()
    finally:
        snap = snapshot()
        before = rels(snap)
        st = rec.step("SM-A-main", "dtool setmain A: the origin back on A")
        g.set_main("A")
        back_ok = g.wait_arrangement({r: v[:2] for r, v in FOUND.arrangement.items()}, deadline=10)
        snap, _ = g.wait_settled(deadline=10.0)
    st.check("A-is-main-again", back_ok and g.arrangement().get("A", [0] * 6)[4], g.dtool_list())
    now = rels(snap)
    st.result["frames"] = now
    for label in sorted(before):
        st.check("%s-kept-its-place" % label, g.close(before[label], now.get(label)),
                 "relative to its display %s -> %s" % (before[label], now.get(label)))
    judge_tiles(st, snap, ["A", "B"])
    persistent = g.persistent_arrangement(list(FOUND.persistent or {}))
    st.check("saved-arrangement-unchanged", persistent == FOUND.persistent,
             "%s -> %s" % (FOUND.persistent, persistent))


# ------------------------------------------------------------------ selftest

def g_selftest(rec):
    """Live proof that the checks can fail: real moves and picks judged
    against true and deliberately wrong expectations. Every wrong one must
    fail and every true one pass; the group's verdict is whether they did."""
    prepare(rec, ("a", "c", "e", "b"))
    to_b, to_a = sides()
    phase = Phase({"a": "A", "c": "A", "e": "A", "b": "B"}, ("a", "c", "e", "b"))
    place_windows(rec, phase)
    outcomes = []

    def expect(st, name, want_ok):
        got = next((c["ok"] for c in st.checks if c["name"] == name), None)
        outcomes.append([st.sid, name, want_ok, got])

    st, after = probe_move(rec, "ST-true-move", "c to B, judged as landing on B", "c", phase,
                           ["--uuid", "{uuid:B}", "--window-id", "{idx:c}"], target="B", roles=["A", "B"])
    expect(st, "landed-where-asked", True)
    expect(st, "tiles-on-their-slots-B", True)
    expect(st, "no-hole-A", True)
    st, after = probe_move(rec, "ST-wrong-landing", "c to B, judged as if it should have stayed on A", "c", phase,
                           ["--uuid", "{uuid:B}", "--window-id", "{idx:c}"], target="A", roles=["A", "B"])
    expect(st, "landed-where-asked", False)
    snap, _, _ = phase.put()
    st = rec.step("ST-wrong-bounds", "A's tiles judged against B's frame")
    bogus = json.loads(json.dumps(snap))
    bogus["displays"]["A"]["frame"] = snap["displays"]["B"]["frame"]
    judge_tiles(st, bogus, ["A"])
    expect(st, "tiles-inside-A", False)
    st = rec.step("ST-wrong-slot", "a's tree frame shifted 50px before judging")
    bogus = json.loads(json.dumps(snap))
    f = bogus["layouts"]["A"]["frames"]["a"]
    bogus["layouts"]["A"]["frames"]["a"] = [f[0] + 50] + f[1:]
    judge_tiles(st, bogus, ["A"])
    expect(st, "tiles-on-their-slots-A", False)
    st = rec.step("ST-wrong-hole", "b's live frame shrunk to a point before judging")
    bogus = json.loads(json.dumps(snap))
    live = bogus["windows"]["b"]["live"]
    bogus["windows"]["b"]["live"] = [live[0], live[1], 1, 1]
    judge_tiles(st, bogus, ["B"])
    expect(st, "no-hole-B", False)
    bounds = {r: cg_frame(snap, r) for r in ("A", "B")}
    st, picked = probe_focus(rec, "ST-true-pick", "display focus %s from A, judged against the real arrangement"
                             % to_b, "a", phase, ["--direction", to_b], bounds=bounds, direction=to_b)
    expect(st, "picks-the-adjacent-display", True)
    st = rec.step("ST-wrong-pick", "the same pick judged as if B were on A's other side")
    other_x = bounds["A"][2] if to_b == "left" else -bounds["B"][2]
    mirrored = {"A": bounds["A"], "B": [other_x] + bounds["B"][1:]}
    judge_pick(st, "display focus", picked, "A", mirrored, to_b)
    expect(st, "picks-nothing-where-nothing-lies", False)
    st = rec.step("ST-verdict", "every wrong expectation failed and every true one passed")
    bad = [o for o in outcomes if o[3] is not o[2]]
    st.result["outcomes"] = outcomes
    st.check("selftest", not bad, "; ".join("%s %s wanted %s got %s" % tuple(o) for o in bad))


GROUPS = {
    "moves": g_moves,
    "select-h": lambda rec: g_select(rec, "select-h"),
    "select-o": lambda rec: g_select(rec, "select-o"),
    "select-v": lambda rec: g_select(rec, "select-v"),
    "select-d": lambda rec: g_select(rec, "select-d"),
    "hidpi": g_hidpi,
    "setmain": g_setmain,
    "selftest": g_selftest,
}

# The groups a baseline records, one locked run each.
ORDER = ["moves", "select-h", "select-o", "select-v", "select-d", "hidpi", "setmain"]


def measure(group):
    """Run one group; returns (recording, exit status): 0 measured and put
    back, 1 a step the rest depended on failed or the harness broke, 2 the
    guest was not measurable, 3 something could not be put back."""
    rec = Recording(group)
    status = 0
    try:
        GROUPS[group](rec)
    except Unmeasurable as exc:
        rec.aborted = "unmeasurable: %s" % exc
        print("  UNMEASURABLE: %s" % exc, flush=True)
        status = 2
    except StepFailed as exc:
        rec.aborted = "stopped: %s" % exc
        print("  STOPPED: %s" % exc, flush=True)
        status = 1
    except Exception as exc:  # a harness bug must still put the guest back
        rec.aborted = "harness error: %s" % "".join(traceback.format_exception_only(type(exc), exc)).strip()
        traceback.print_exc()
        status = 1
    finally:
        if ROLES.by_uuid:
            try:
                restore(rec)
            except Exception as exc:
                rec.problems.append("restore raised %s" % exc)
                traceback.print_exc()
    if rec.problems:
        status = 3
    return rec, status
