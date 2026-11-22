#!/usr/bin/env python3
"""
trace-golden: grow the replay corpus with ordinary flows.

Runs INSIDE the guest's Aqua session, pushed and started by vm-exec:

  HX_LOCK_WAIT=3600 scripts/vm-exec harness/trace-golden/record.py list
  HX_LOCK_WAIT=3600 scripts/vm-exec harness/trace-golden/record.py tile-untile
  HX_LOCK_WAIT=3600 scripts/vm-exec harness/trace-golden/record.py all

and once more ON THE HOST to bring the recordings back:

  python3 harness/trace-golden/record.py fetch [scenario ...]

Each scenario sets the guest up outside the recording (TextEdit documents,
tiled or not), then brackets one short flow with `trace start` / `trace stop`
so the trace holds seconds of activity and tens of events, not the setup. A
trace is a fixture for the replay harness: what matters is that the flow in it
is ordinary and that every step did what it says, so each step is checked live
and a scenario whose flow went wrong exits non-zero instead of leaving a trace
that silently records something else.

The guest runs the developer's own config: windows float until tiled
(`window toggle-float`, the Alt+Shift+T action), one virtual workspace per
macOS desktop, mouse_follows_focus on, animate off. Everything a scenario
opens it closes again, and the run ends by putting back what it found: no
TextEdit, the probe display attached if it was, bsp on the main desktop, rift
running.
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# ------------------------------------------------------------------ host side
#
# `fetch` is the one command that runs on the host: the guest cannot reach the
# host, so the recordings are pulled rather than pushed. Kept in this file so
# the guest's output paths are named in one place.

GUEST_OUT = "rift-harness/trace-golden"


def fetch(names) -> int:
    repo = os.path.abspath(os.path.join(HERE, "..", ".."))
    dest = os.path.join(HERE, "traces")
    os.makedirs(dest, exist_ok=True)
    host = f"{os.environ.get('RIFT_VM_USER', 'vm')}@{os.environ.get('RIFT_VM_IP', '192.168.64.6')}"
    home = os.path.expanduser("~")
    # The same options as scripts/vm-ssh and vm-exec: their own key and
    # known-hosts file, never ~/.ssh/config.
    ssh = (f"ssh -i {home}/.ssh/id_rift_vm -o IdentitiesOnly=yes "
           f"-o UserKnownHostsFile={home}/.ssh/known_hosts_rift_vm "
           "-o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=10")
    if names:
        sources = []
        for n in names:
            sources += [f"{host}:{GUEST_OUT}/{n}.trace", f"{host}:{GUEST_OUT}/{n}.meta.json"]
    else:
        sources = [f"{host}:{GUEST_OUT}/*.trace", f"{host}:{GUEST_OUT}/*.meta.json"]
    r = subprocess.run(["rsync", "-av", "-e", ssh] + sources + [dest + "/"], cwd=repo)
    if r.returncode != 0:
        print(f"fetch: rsync exited {r.returncode}", file=sys.stderr)
        return r.returncode
    for f in sorted(os.listdir(dest)):
        if f.endswith(".trace"):
            print(f"  {os.path.getsize(os.path.join(dest, f)):>9}  traces/{f}")
    return 0


if __name__ == "__main__" and sys.argv[1:2] == ["fetch"]:
    sys.exit(fetch(sys.argv[2:]))

# ----------------------------------------------------------------- guest side

try:
    import chaos  # noqa: E402  (pushed next to this file by vm-exec)
except ImportError:  # on the host, for `list`; no bytecode left in scripts/
    sys.dont_write_bytecode = True
    sys.path.insert(0, os.path.join(HERE, "..", "..", "scripts"))
    import chaos  # noqa: E402
from chaos import CLI, DTOOL, UID, Violation, focus, rift, rift_exec, settle, sh  # noqa: E402

OUT = os.path.expanduser(f"~/{GUEST_OUT}")
DOC = "/tmp/golden-{}.txt"
APP = "TextEdit"
# A monitor of this harness's own, so the plug scenario never touches the
# probe display (`vdisp`) that the guest keeps attached from login.
MONITOR = dict(label="mon-golden", width=1920, height=1080, serial=0x5D)


class StepFailed(Exception):
    """A step of a flow did not do what it says; the trace would lie."""


# ----------------------------------------------------------------- reading

def main_display():
    """The display holding the menu bar: frame origin x == 0."""
    for d in rift("displays") or []:
        if (d.get("frame") or {}).get("origin", {}).get("x") in (0, 0.0):
            return d
    return None


def main_space():
    d = main_display()
    if d is None or d.get("space") is None:
        raise StepFailed("the main display shows no desktop rift manages (native fullscreen?)")
    return d["space"]


def docs() -> dict:
    """n -> rift's window record, for every golden document on the main
    display's shown desktop. Titled by file name, which TextEdit shows with or
    without the extension depending on Finder's setting."""
    out = {}
    for w in rift("windows", "--space-id", str(main_space())) or []:
        if w.get("app_name") != APP:
            continue
        title = w.get("title") or ""
        if title.startswith("golden-"):
            stem = title[len("golden-"):].split(".")[0]
            if stem.isdigit():
                out[int(stem)] = w
    return out


def tiled(w) -> bool:
    return bool(w.get("is_tiled")) if "is_tiled" in w else not w.get("is_floating")


def on_screen(w) -> bool:
    wsid = w.get("window_server_id")
    return wsid is not None and str(wsid) in chaos.live_frames()


def wait_for(pred, what: str, deadline: float = 10.0, poll: float = 0.4):
    end = time.time() + deadline
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(poll)
    raise StepFailed(f"timed out waiting for {what}")


def ident(w) -> str:
    wid = w.get("id") or {}
    return f"{wid.get('pid')}:{wid.get('idx')}"


# ------------------------------------------------------------------ acting

def pointer_home() -> None:
    """The pointer on the main display. macOS opens a new window on the
    display the pointer is on, and with mouse_follows_focus a focus move on
    another display leaves it there: after `layout-modes` moved documents onto
    the probe, every document opened later opened on the probe too."""
    d = main_display() or {}
    f = d.get("frame") or {}
    o, sz = f.get("origin", {}), f.get("size", {})
    x = o.get("x", 0) + sz.get("width", 0) / 2
    y = o.get("y", 0) + sz.get("height", 0) / 2
    sh(f"{chaos.BIN}/mtool move {x:.0f} {y:.0f}")
    time.sleep(0.3)


def open_doc(n: int) -> dict:
    with open(DOC.format(n), "w") as fh:
        fh.write(f"golden {n}\n")
    pointer_home()
    # -F on a launch: no restored windows from a previous run turn up beside
    # the ones asked for. Ignored when TextEdit is already running.
    fresh = "-F " if not sh(f"pgrep -x {APP}") else ""
    sh(f"open {fresh}-a {APP} {DOC.format(n)}")
    try:
        return wait_for(lambda: docs().get(n), f"golden-{n} to open", deadline=6)
    except StepFailed:
        # Opened, but on another display: fetch it.
        if gather_docs():
            return wait_for(lambda: docs().get(n), f"golden-{n} to come to the main display")
        raise


def close_doc(n: int) -> None:
    w = docs().get(n)
    if w is None:
        return
    focus(w)
    time.sleep(0.6)
    rift_exec("window close")
    wait_for(lambda: n not in docs(), f"golden-{n} to close")


def set_tiled(n: int, want: bool) -> dict:
    """Tile or untile one document with the toggle, checked: the toggle acts
    on whatever is focused, and a focus landing a beat late toggles the wrong
    window (chaos.tile_all has the history)."""
    for _ in range(3):
        w = docs().get(n)
        if w is None:
            raise StepFailed(f"golden-{n} is gone")
        if tiled(w) == want:
            return w
        if not focus(w):
            raise StepFailed(f"could not focus golden-{n}")
        time.sleep(0.6)
        rift_exec("window toggle-float")
        time.sleep(0.8)
    w = docs().get(n) or {}
    if tiled(w) != want:
        raise StepFailed(f"golden-{n} would not {'tile' if want else 'float'}")
    return w


def gather_docs() -> int:
    """Bring golden documents on any other desktop back to the main display:
    a scenario can leave one behind (scrolling moved two onto the probe), and
    `open` of a document already open elsewhere only activates it there."""
    main = main_display()
    moved = 0
    for d in rift("displays") or []:
        for sid in d.get("space_ids") or []:
            if sid == main_space():
                continue
            for w in rift("windows", "--space-id", str(sid)) or []:
                if w.get("app_name") != APP or not (w.get("title") or "").startswith("golden-"):
                    continue
                sh(f"{CLI} execute display move-window --uuid {main['uuid']} "
                   f"--window-id {w['id']['idx']}")
                time.sleep(1.0)
                moved += 1
    return moved


def ensure_docs(ns, tile=True) -> None:
    """Exactly documents `ns` open on the main desktop, tiled (or floating),
    in an even bsp tree. Outside any recording."""
    if gather_docs():
        time.sleep(1.0)
    have = docs()
    for n in sorted(set(have) - set(ns)):
        close_doc(n)
    for n in ns:
        if n not in docs():
            open_doc(n)
            time.sleep(0.5)
    for n in ns:
        set_tiled(n, tile)
    mode = (chaos.tree_shape(main_space()) or {}).get("mode")
    if mode != "bsp":
        rift_exec("workspace set-layout bsp")
        time.sleep(1.0)
    rift_exec("layout balance")
    time.sleep(1.5)


def fresh_reactor(ns) -> None:
    """Restart rift just before a recording, with the documents in place
    (layout.ron brings the tree back, and anything it misses is tiled again).

    A recorded window inventory carries live's request counter and topology
    revision, and the trace header carries neither: the replay counts both
    from zero and accepts an inventory answered after the recording started
    only when the counts agree. Right after a restart live counts from zero
    too. Without this, `display-attach-detach` parted from its recording at
    the first inventory after the plug (request 29 against the replay's 1)."""
    restart_rift()
    wait_for(lambda: set(docs()) >= set(ns), "the documents to be listed again", deadline=20)
    for n in ns:
        set_tiled(n, True)
    rift_exec("layout balance")
    time.sleep(2.0)


def command(args: str, wait: float = 1.2) -> str:
    """One rift command inside a recording, and a pause for the apps to answer
    the frames it wrote before the next one lands."""
    out = sh(f"{CLI} execute {args}")
    time.sleep(wait)
    return out


# -------------------------------------------------------------- recording

class Recording:
    """`trace start` ... `trace stop` around a flow, with the trace checked
    afterwards: a header of two lines, events after it, and the size."""

    def __init__(self, name: str):
        self.name = name
        self.path = f"{OUT}/{name}.trace"
        self.steps = []
        self.started = 0.0

    def __enter__(self):
        os.makedirs(OUT, exist_ok=True)
        for p in (self.path, self.path.replace(".trace", ".meta.json")):
            if os.path.exists(p):
                os.remove(p)
        out = sh(f"{CLI} execute trace start {self.path}")
        # The header is written synchronously by the reactor; wait for it.
        wait_for(lambda: os.path.exists(self.path) and os.path.getsize(self.path) > 0,
                 f"{self.path} to be created ({out})", deadline=5)
        self.started = time.time()
        return self

    def step(self, text: str) -> None:
        self.steps.append(f"{time.time() - self.started:6.2f}s {text}")
        print(f"    {self.steps[-1]}", flush=True)

    def __exit__(self, exc_type, exc, tb):
        sh(f"{CLI} execute trace stop")
        time.sleep(0.5)
        return False

    def finish(self, notes=None) -> dict:
        kinds = {}
        lines = 0
        first_ms = last_ms = None
        with open(self.path) as fh:
            header = [fh.readline(), fh.readline()]
            for line in fh:
                lines += 1
                kind = line.split(" ", 1)[0]
                kinds[kind] = kinds.get(kind, 0) + 1
                if kind == "Ev":
                    ms = int(line.split(" ", 2)[1])
                    first_ms = ms if first_ms is None else first_ms
                    last_ms = ms
        if not header[0].startswith("{") or not header[1].strip():
            raise StepFailed(f"{self.path} has no config/layout header")
        if kinds.get("Ev", 0) == 0:
            raise StepFailed(f"{self.path} recorded no events")
        meta = {
            "scenario": self.name,
            "rift_version": sh(f"{chaos.BIN}/rift --version"),
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "displays": [
                {"name": d.get("name"), "frame": d.get("frame"), "space": d.get("space")}
                for d in (rift("displays") or [])
            ],
            "bytes": os.path.getsize(self.path),
            "lines": kinds,
            "event_span_ms": [first_ms, last_ms],
            "steps": self.steps,
            "notes": notes or [],
        }
        with open(self.path.replace(".trace", ".meta.json"), "w") as fh:
            json.dump(meta, fh, indent=2)
        print(f"    -> {self.path}: {meta['bytes']} bytes, "
              f"{kinds.get('Ev', 0)} Ev / {kinds.get('Sys', 0)} Sys / {kinds.get('Out', 0)} Out "
              f"/ {kinds.get('Act', 0)} Act", flush=True)
        return meta


# --------------------------------------------------------------- scenarios

SCENARIOS = {}


def scenario(name, doc=""):
    def wrap(fn):
        fn.doc = doc
        SCENARIOS[name] = fn
        return fn
    return wrap


@scenario("bsp-open-close", doc="open three documents into a bsp tree, close them again")
def s_bsp_open_close():
    for note in clean_slate():
        print(f"    ({note})", flush=True)
    # A new document opens on the display holding TextEdit's key window, and
    # a first window after a launch on whichever display was active last:
    # after `layout-modes` left two documents on the probe, golden-1 opened
    # there and had to be fetched inside the recording, which parted the
    # replay from it at its first write. So TextEdit is started outside the
    # recording, its key window a floating golden-9 on the main display.
    ensure_docs([9], tile=False)
    focus(docs()[9])
    time.sleep(1.0)
    with Recording("bsp-open-close") as r:
        for n in (1, 2, 3):
            open_doc(n)
            r.step(f"opened golden-{n} (floats: the catch-all rule)")
            time.sleep(0.8)
            set_tiled(n, True)
            r.step(f"tiled golden-{n}")
            time.sleep(1.0)
        if sum(1 for w in docs().values() if tiled(w)) != 3:
            raise StepFailed("three documents did not end up tiled")
        for n in (2, 3, 1):
            close_doc(n)
            r.step(f"closed golden-{n}")
            time.sleep(1.2)
    close_doc(9)
    return r.finish()


@scenario("tile-untile", doc="toggle-float two tiled documents out of the tree and back")
def s_tile_untile():
    ensure_docs([1, 2, 3])
    with Recording("tile-untile") as r:
        for n in (2, 1):
            set_tiled(n, False)
            r.step(f"floated golden-{n}")
            time.sleep(1.2)
            set_tiled(n, True)
            r.step(f"tiled golden-{n}")
            time.sleep(1.2)
    return r.finish()


@scenario("focus-moves", doc="directional focus, window next/prev, layout next/prev")
def s_focus_moves():
    ensure_docs([1, 2, 3])
    focus(docs()[1])
    time.sleep(1.0)
    with Recording("focus-moves") as r:
        for args in ("window focus right", "window focus down", "window focus left",
                     "window focus up", "window next", "window next", "window prev",
                     "layout next-window", "layout prev-window"):
            out = command(args, wait=1.0)
            r.step(f"{args}: {out[:60]}")
    return r.finish()


@scenario("layout-tree-ops", doc="move-node, swap-windows, toggle-stack (bsp)")
def s_layout_tree_ops():
    ensure_docs([1, 2, 3, 4])
    d = docs()
    focus(d[1])
    time.sleep(1.0)
    a, b = d[1]["id"], d[3]["id"]
    with Recording("layout-tree-ops") as r:
        for args in ("layout move-node right", "layout move-node left",
                     f"layout swap-windows '{json.dumps(a)}' '{json.dumps(b)}'",
                     "layout toggle-stack", "layout toggle-stack"):
            out = command(args)
            r.step(f"{args}: {out[:60]}")
    return r.finish()


@scenario("layout-join-unjoin", doc="join-window right, then unjoin, in bsp")
def s_layout_join_unjoin():
    ensure_docs([1, 2, 3, 4])
    fresh_reactor([1, 2, 3, 4])
    focus(docs()[1])
    time.sleep(1.0)
    notes = []
    with Recording("layout-join-unjoin") as r:
        for args in ("layout join-window right", "layout unjoin"):
            out = command(args, wait=1.5)
            r.step(f"{args}: {out[:60]}")
    return r.finish(notes)


@scenario("layout-join-after-swap", doc="move-node, swap-windows, join-window, unjoin (bsp)")
def s_layout_join_after_swap():
    # Last in `all`. On 2026-11-22 this sequence on four documents panicked
    # rift 9e62c4f at the unjoin (bsp.rs: "BSP layout contains a node without
    # metadata", from the menu update's layout query) and the recording
    # ended there. It did not panic again on 9e62c4f or a51dbac; kept as the
    # fixture for that path, and the scenario says so if it ever does.
    ensure_docs([1, 2, 3, 4])
    fresh_reactor([1, 2, 3, 4])
    d = docs()
    focus(d[1])
    time.sleep(1.0)
    a, b = d[1]["id"], d[3]["id"]
    notes = []
    with Recording("layout-join-after-swap") as r:
        for args in ("layout move-node right", "layout move-node left",
                     f"layout swap-windows '{json.dumps(a)}' '{json.dumps(b)}'",
                     "layout join-window right", "layout unjoin"):
            out = command(args)
            r.step(f"{args}: {out[:60]}")
            if not rift("displays"):
                panic = sh("tail -n 400 /tmp/rift.err | grep -m1 -A1 panicked")
                notes.append(f"rift stopped answering after `{args}`: {panic}")
                break
    return r.finish(notes)


@scenario("layout-shape-ops", doc="toggle-orientation, rotate, mirror, resize grow/shrink, balance")
def s_layout_shape_ops():
    ensure_docs([1, 2, 3, 4])
    focus(docs()[2])
    time.sleep(1.0)
    with Recording("layout-shape-ops") as r:
        for args in ("layout toggle-orientation", "layout toggle-orientation",
                     "layout rotate 90", "layout mirror x",
                     "window resize-grow", "window resize-grow", "window resize-shrink",
                     "layout balance"):
            out = command(args)
            r.step(f"{args}: {out[:60]}")
    return r.finish()


@scenario("layout-modes", doc="every layout mode and back to bsp; toggle-stack in traditional")
def s_layout_modes():
    ensure_docs([1, 2, 3])
    focus(docs()[1])
    time.sleep(1.0)
    notes = []
    with Recording("layout-modes") as r:
        for mode in ("traditional", "bsp", "stack", "master_stack", "scrolling", "floating", "bsp"):
            out = command(f"workspace set-layout {mode}", wait=1.5)
            got = (chaos.tree_shape(main_space()) or {}).get("mode")
            r.step(f"set-layout {mode}: now {got} {out[:50]}")
            if got != mode:
                # `floating` is not a layout mode in this build's CLI; the
                # attempt stays in the trace as a refused command.
                notes.append(f"set-layout {mode} left the mode at {got}")
            if mode == "traditional":
                # toggle-stack is a no-op in bsp and acts on the selected
                # container, so it gets its real exercise here.
                for args in ("layout ascend", "layout toggle-stack", "layout toggle-stack"):
                    out = command(args, wait=1.2)
                    r.step(f"{args}: {out[:50]}")
    if (chaos.tree_shape(main_space()) or {}).get("mode") != "bsp":
        raise StepFailed("the workspace did not come back to bsp")
    # Recorded 2026-11-22: scrolling writes its off-screen columns at x < 0,
    # and with the probe display to the left macOS moved two of the three
    # documents onto it and its desktop, where they stayed through the return
    # to bsp. A finding about the build, kept in the trace; noted here.
    home = sorted(docs())
    if home != [1, 2, 3]:
        notes.append(f"after the round trip only golden-{home} are on the main desktop")
    return r.finish(notes)


@scenario("native-fullscreen", doc="the green-button fullscreen of a tiled document and back")
def s_native_fullscreen():
    ensure_docs([1, 2, 3])
    fresh_reactor([1, 2, 3])
    w = docs()[2]
    wsid = w.get("window_server_id")

    def fs():
        return sh(f"{DTOOL} winfs {wsid}") == "1"

    with Recording("native-fullscreen") as r:
        for want in (True, False):
            for attempt in range(3):
                # Ctrl-Cmd-F goes to whatever is frontmost. On the way in,
                # rift fronts the window. On the way out the main display
                # shows no desktop for `docs()` to list, and on a51dbac Finder
                # took the front 0.4 s after the transition, so TextEdit is
                # brought up by Launch Services instead, which also takes the
                # display to its fullscreen space (chaos.fullscreen_key).
                if want:
                    focus(w)
                    time.sleep(1.0)
                else:
                    sh(f"open -a {APP}")
                    time.sleep(2.5)
                sh(f"{DTOOL} fullscreen")
                try:
                    wait_for(lambda: fs() == want, f"fullscreen={want}", deadline=6)
                    break
                except StepFailed:
                    continue
            if fs() != want:
                raise StepFailed(f"golden-2 never reached fullscreen={want}")
            r.step(f"golden-2 fullscreen={want}")
            time.sleep(2.5)
    notes = []
    if not tiled(docs().get(2) or {}):
        # Not a failure of the recording, a finding about the build; say so.
        notes.append("golden-2 did not come back tiled")
    return r.finish(notes)


@scenario("minimize", doc="minimize a tiled document and bring it back")
def s_minimize():
    ensure_docs([1, 2, 3])
    fresh_reactor([1, 2, 3])
    w = docs()[3]
    notes = []
    with Recording("minimize") as r:
        focus(w)
        time.sleep(1.0)
        sh(f"{DTOOL} key 46 cmd")          # Cmd-M
        wait_for(lambda: not on_screen(w), "golden-3 to minimize", deadline=6)
        r.step("minimized golden-3")
        time.sleep(2.0)
        # Opening the document again is how TextEdit is asked to show it:
        # its window controller deminiaturizes the window it already has.
        sh(f"open -a {APP} {DOC.format(3)}")
        wait_for(lambda: on_screen(w), "golden-3 to come back", deadline=8)
        r.step("unminimized golden-3")
        time.sleep(2.0)
    back = docs().get(3) or {}
    if not tiled(back):
        notes.append("golden-3 came back floating")
    return r.finish(notes)


@scenario("display-attach-detach", doc="plug a monitor in with a tiled tree, unplug it again")
def s_display_attach_detach():
    ensure_docs([1, 2, 3])
    fresh_reactor([1, 2, 3])
    before = len(rift("displays") or [])
    try:
        with Recording("display-attach-detach") as r:
            chaos.attach(MONITOR["label"], MONITOR["width"], MONITOR["height"], MONITOR["serial"])
            r.step(f"attached {MONITOR['label']}")
            settle(4)
            r.step(f"rift lists {len(rift('displays') or [])} displays")
            chaos.detach(MONITOR["label"])
            r.step(f"detached {MONITOR['label']}")
            settle(4)
            r.step(f"rift lists {len(rift('displays') or [])} displays")
    finally:
        chaos.detach(MONITOR["label"], quiet=True)
    if len(rift("displays") or []) != before:
        raise StepFailed(f"display count {before} -> {len(rift('displays') or [])}")
    return r.finish()


@scenario("restart-restore", doc="restart rift with a tiled tree; the new process restores layout.ron")
def s_restart_restore():
    ensure_docs([1, 2, 3])
    shape = chaos.leaf_order(chaos.tree_shape(main_space()))
    sh(f"launchctl bootout gui/{UID}/rift-harness 2>/dev/null; true", timeout=30)
    # bootout sends SIGTERM, and rift saves the layout on its way out.
    time.sleep(2)
    path = f"{OUT}/restart-restore.trace"
    if os.path.exists(path):
        os.remove(path)
    sh(f"launchctl bootstrap gui/{UID} {os.path.expanduser('~')}/Library/LaunchAgents/rift-harness.plist"
       " 2>/dev/null; true", timeout=30)
    # As early as the new process answers: the restore happens as the running
    # apps' windows are discovered, and a recording started after that holds
    # only the result. The loop is what gets the start in ahead of most of it.
    started = time.time()
    while time.time() - started < 30:
        out = sh(f"{CLI} execute trace start {path}", timeout=5)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            break
        time.sleep(0.05)
    else:
        raise StepFailed("the restarted rift never accepted `trace start`")
    r = Recording("restart-restore")
    r.started = started
    r.step(f"trace started {time.time() - started:.2f}s after the bootstrap ({out[:40]})")
    time.sleep(6)
    r.step("waited for the restore")
    first = wait_for(lambda: docs().get(1), "golden-1 to be listed again", deadline=10)
    focus(first)
    time.sleep(1.0)
    command("window focus right", wait=1.2)
    r.step("focus right")
    sh(f"{CLI} execute trace stop")
    time.sleep(0.5)
    now = chaos.leaf_order(chaos.tree_shape(main_space()))
    notes = [f"leaf order before {shape}, after {now}"]
    if sum(1 for w in docs().values() if tiled(w)) != 3:
        notes.append("the restart did not bring back all three tiles")
    return r.finish(notes)


# ------------------------------------------------------------------- run

def found_state() -> dict:
    return {
        "displays": sorted(d.get("uuid") for d in (rift("displays") or [])),
        "vdisp": bool(sh("launchctl list | grep -w vdisp")),
        "textedit": bool(sh(f"pgrep -x {APP}")),
    }


def restart_rift() -> None:
    """Stop rift and start it again, keeping layout.ron (unlike
    chaos.restart_rift, which starts it on a fresh one)."""
    sh(f"launchctl bootout gui/{UID}/rift-harness 2>/dev/null; true", timeout=30)
    time.sleep(2)
    sh(f"launchctl bootstrap gui/{UID} {os.path.expanduser('~')}/Library/LaunchAgents/"
       "rift-harness.plist 2>/dev/null; true", timeout=30)
    try:
        wait_for(lambda: rift("displays"), "rift to answer", deadline=30)
    except StepFailed:
        pass
    settle(3)


def clean_slate() -> list:
    """No TextEdit, and no record of one in rift.

    A TextEdit ended with `killall` stays in rift's app list (`query
    applications` lists the dead pid, measured 2026-11-22). A recording begun
    over that record carries it as a synthetic launch with no windows, and
    the replay's handling of that second launch of the bundle takes the live
    instance's windows out of the tree and lays them back in one at a time:
    a divergence at 0 ms that is the harness's, not the build's. So the slate
    is cleaned with a restart whenever such a record is left."""
    notes = []
    if sh(f"pgrep -x {APP}"):
        try:
            for n in sorted(docs()):
                close_doc(n)
        except StepFailed as exc:
            notes.append(f"could not close the documents first: {exc}")
        sh(f"killall {APP} 2>/dev/null")
        time.sleep(2)
        notes.append("quit TextEdit")
    if any(a.get("bundle_id") == "com.apple.TextEdit" for a in rift("applications") or []):
        restart_rift()
        notes.append("restarted rift to drop its record of a TextEdit that had quit")
    return notes


def ensure_rift() -> bool:
    """rift answering, restarted if it is not: a panic leaves the launchd job
    loaded and exited, which a bare bootstrap does not revive."""
    if rift("displays"):
        return False
    restart_rift()
    return True


def put_back(found: dict) -> list:
    """Leave the guest as it was found: no documents of ours, our monitor
    gone, the probe as it was, bsp on the main desktop, rift running."""
    notes = []
    if ensure_rift():
        notes.append("rift was not answering; restarted it")
    chaos.detach(MONITOR["label"], quiet=True)
    if found["vdisp"] and not sh("launchctl list | grep -w vdisp"):
        chaos.plug()
        settle(3)
        notes.append("re-attached the probe display")
    try:
        if (chaos.tree_shape(main_space()) or {}).get("mode") != "bsp":
            rift_exec("workspace set-layout bsp")
            notes.append("main desktop set back to bsp")
    except StepFailed as exc:
        notes.append(f"could not check the layout mode: {exc}")
    if not found["textedit"]:
        # The display TextEdit's key window was on is where its next first
        # window opens, for whoever launches it next: leave it on the main
        # display.
        try:
            if gather_docs():
                notes.append("brought documents back to the main display")
            left = docs()
            if left:
                focus(left[sorted(left)[0]])
                time.sleep(0.8)
        except StepFailed as exc:
            notes.append(f"could not gather the documents: {exc}")
        for note in clean_slate():
            notes.append(note)
    try:
        pointer_home()
    except StepFailed:
        pass
    for n in range(1, 10):
        try:
            os.remove(DOC.format(n))
        except OSError:
            pass
    time.sleep(1.5)
    now = found_state()
    if found["displays"] is not None and now["displays"] != found["displays"]:
        notes.append(f"DISPLAYS DIFFER: found {found['displays']}, leaving {now['displays']}")
    if not rift("displays"):
        notes.append("RIFT IS NOT ANSWERING")
    return notes


def main() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] == "list":
        for n, fn in SCENARIOS.items():
            print(f"  {n:24} {fn.doc}")
        return 0
    # Only ever the guest's rift: on the host this would be the rift serving
    # the developer's own Mac, and the guest's helpers are not there anyway.
    if not os.path.exists(CLI):
        print(f"record.py drives the VM's rift and runs in the guest: {CLI} is not here.\n"
              "Run it with scripts/vm-exec; on the host only `list` and `fetch` work.",
              file=sys.stderr)
        return 2
    if argv == ["probe-open"]:
        # Where does a freshly opened document land, and does rift list it?
        found = found_state()
        with open(DOC.format(1), "w") as fh:
            fh.write("golden 1\n")
        sh(f"open -F -a {APP} {DOC.format(1)}")
        for t in range(12):
            time.sleep(1)
            spaces = {}
            for d in rift("displays") or []:
                for sid in d.get("space_ids") or []:
                    ws = [(w.get("title"), w.get("frame", {}).get("origin"), w.get("is_floating"))
                          for w in rift("windows", "--space-id", str(sid)) or []
                          if w.get("app_name") == APP]
                    if ws:
                        spaces[sid] = ws
            apps = [a for a in rift("applications") or [] if a.get("bundle_id") == "com.apple.TextEdit"]
            print(f"t={t + 1}s main={main_space()} listed={spaces} apps={apps}", flush=True)
            if spaces:
                break
        print(sh(f"{DTOOL} frames"))
        print(sh(f"{chaos.BIN}/wtool | grep -i textedit"))
        for note in put_back(found):
            print(f"put back: {note}", flush=True)
        return 0
    if argv == ["putback"]:
        # The cleanup alone, for a run that died before doing its own: the
        # state a fresh guest is in (the probe attached from login).
        found = {"displays": None, "vdisp": True, "textedit": False}
        for note in put_back(found):
            print(f"put back: {note}", flush=True)
        print(f"displays: {chaos.render_displays(chaos.snapshot('after'))}", flush=True)
        return 0
    names = argv
    if argv == ["all"]:
        names = [n for n in SCENARIOS if n != "layout-join-after-swap"] + ["layout-join-after-swap"]
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    # Recordings of scenarios that no longer exist would be fetched with the
    # rest and replayed as if current.
    for f in os.listdir(OUT) if os.path.isdir(OUT) else []:
        if f.split(".")[0] not in SCENARIOS:
            os.remove(os.path.join(OUT, f))
    print(f"rift {sh(f'{chaos.BIN}/rift --version')}", flush=True)
    print(f"displays: {chaos.render_displays(chaos.snapshot('start'))}", flush=True)
    found = found_state()
    if found["textedit"]:
        # Another harness's TextEdit, left running: its windows would share
        # the main desktop's tree with ours. Quit, and not restarted after.
        for note in clean_slate():
            print(f"start: {note} (left running by an earlier run)", flush=True)
        found["textedit"] = False
    results = []
    try:
        for name in names:
            print(f"--- {name} ---", flush=True)
            if ensure_rift():
                print("    rift was not answering before the scenario; restarted it", flush=True)
            t0 = time.time()
            try:
                meta = SCENARIOS[name]()
                results.append((name, "OK", f"{meta['bytes']} bytes", meta.get("notes")))
            except (StepFailed, Violation) as exc:
                results.append((name, "FAIL", str(exc), None))
            except Exception as exc:  # a fault in the script, with where
                import traceback
                where = traceback.extract_tb(exc.__traceback__)[-3:]
                results.append((name, "ERROR", f"{type(exc).__name__}: {exc} at "
                                + " <- ".join(f"{f.name}:{f.lineno}" for f in reversed(where)),
                                None))
            finally:
                # A recording left running would swallow the next scenario.
                sh(f"{CLI} execute trace stop")
                # A rift that died during the flow is the finding, whatever
                # the scenario said; its trace holds the events up to it.
                # A document left in native fullscreen would take every
                # scenario after this one down with it; quitting TextEdit is
                # the one exit that always works.
                if results and results[-1][1] != "OK" and (main_display() or {}).get("space") is None:
                    for note in clean_slate():
                        print(f"    (after the failure: {note})", flush=True)
                if not rift("displays"):
                    crash = sh("tail -n 400 /tmp/rift.err | grep -m1 -A1 panicked") or "no panic in /tmp/rift.err"
                    entry = (name, "CRASH", f"rift stopped answering: {crash}", None)
                    if results and results[-1][0] == name:
                        results[-1] = entry
                    else:
                        results.append(entry)
            print(f"    {results[-1][1]} ({time.time() - t0:.0f}s) {results[-1][2]}", flush=True)
    finally:
        for note in put_back(found):
            print(f"put back: {note}", flush=True)
    print("\n=== summary ===")
    for name, status, detail, notes in results:
        print(f"  {status:5} {name:24} {detail}")
        for note in notes or []:
            print(f"        note: {note}")
    return 1 if any(r[1] != "OK" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
