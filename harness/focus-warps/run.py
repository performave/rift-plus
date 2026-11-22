#!/usr/bin/env python3
"""
focus-warps: which window and which app end up focused, and where the pointer
ends up, after every kind of activation rift has an opinion on.

Runs INSIDE the guest's Aqua session, pushed and started by vm-exec with this
directory pushed beside it (one group per locked run, each under ten minutes):

  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/focus-warps \\
      harness/focus-warps/run.py --baseline --group activation
  ... run.py --check --group spaces          # compare with the newest baseline
  ... run.py --check --group all-quick        # (see GROUPS below)
  ... run.py --selftest --live                # a fault injected live must fail

and ON THE HOST:

  python3 harness/focus-warps/run.py fetch          # pull baselines and traces
  python3 harness/focus-warps/run.py --selftest     # the comparison can fail
  python3 harness/focus-warps/run.py --check-file F # judge a fetched run offline
  python3 harness/focus-warps/run.py list

Every scenario starts from the same arrangement ("home"): two TextEdit
documents and one Safari window tiled on the built-in display's first desktop
(B1), a third TextEdit document tiled on the probe display's only desktop (P1),
the built-in's second desktop (B2) empty, and the developer's focus settings.
It acts once or a few times -- cmd-tab, a click, a Dock tile, a rift command,
a desktop switch, a config toggle -- and after each act reads, from the system
rather than from rift: the frontmost app (`lsappinfo front`), the window the
app itself calls focused (the accessibility API, through fw-ax.js), and the
pointer (fw-probe); and from rift: the window it reports focused and, from a
trace recorded around the scenario, every warp and raise it made. Windows and
desktops are compared by role (doc1, S1, B2), never by id.

Each scenario carries the guarantees the regression catalogue names for it
(the FO entries). A guarantee that held in the baseline and fails now is a
regression and fails the check; every other difference in what was observed
is printed as a change to review.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# On the host this file sits in harness/focus-warps; in the guest vm-exec runs
# it as ~/rift-harness/harness/run.py with this directory pushed next to it.
HDIR = HERE if os.path.basename(HERE) == "focus-warps" else os.path.join(HERE, "focus-warps")
HOME = os.path.expanduser("~")
IN_GUEST = os.path.exists(f"{HOME}/rift-harness/bin/rift-cli") and HOME.startswith("/Users/vm")
GUEST_OUT = "rift-harness/focus-warps"
OUT = f"{HOME}/{GUEST_OUT}"
BASELINES = os.path.join(HDIR, "baseline")
GROUPS = ["activation", "displays", "spaces", "lifecycle"]
# Scenario observation keys whose differences are reported as notes, never
# as changes to review: what rift raised along the way is a means, not an
# outcome, and the cursor-visibility reading is not trustworthy (see README).
VOLATILE_SUFFIXES = (".raises", ".cursor_visible", ".ax_element", ".seq", ".decisions")


# ------------------------------------------------------------- comparison
#
# Shared by the guest's --check, the host's --check-file and the selftest, so
# what the selftest proves is the code that judges the real runs.

def evaluate(expects, observed):
    """Each expectation against what was observed: a list of verdicts.

    An expectation is (id, entry, key, op, value, why). The ops are few on
    purpose, so that what a guarantee says can be read off the scenario:
    eq/ne/in/notin compare a value; centre_of says the pointer is at the
    centre of the window another key names; same_as compares two observed
    keys; empty/lacks/has look into a list.
    A key that was never observed fails every op: a guarantee about a step
    that did not happen does not hold."""
    verdicts = []
    for ex in expects:
        gid, entry, key, op, value, why = ex
        missing = key not in observed
        got = observed.get(key)
        if missing:
            ok = False
        elif op == "eq":
            ok = got == value
        elif op == "ne":
            ok = got != value
        elif op == "in":
            ok = got in value
        elif op == "notin":
            ok = got not in value
        elif op == "centre_of":
            ok = value in observed and got == "centre:" + str(observed.get(value))
        elif op == "empty":
            ok = isinstance(got, list) and not got
        elif op == "has":
            ok = isinstance(got, list) and value in got
        elif op == "lacks":
            ok = isinstance(got, list) and not any(v in got for v in (value if isinstance(value, list) else [value]))
        elif op == "prefix":
            ok = isinstance(got, str) and got.startswith(value)
        elif op == "same_as":
            ok = value in observed and got == observed.get(value)
        else:
            ok = False
        verdicts.append({
            "id": gid, "entry": entry, "key": key, "op": op, "value": value,
            "got": "<not observed>" if missing else got, "holds": bool(ok), "why": why,
        })
    return verdicts


def same_displays(a, b):
    """The displays' roles and sizes, not their desktop counts: other runs
    create and leak desktops, and how many there are says nothing about
    where focus lands."""
    def shape(r):
        return sorted((d.get("role"), tuple(d.get("bounds") or ())) for d in r.get("displays") or [])
    return shape(a) == shape(b)


def compare(base, now):
    """Findings, worst first: (severity, scenario, text).

    FAIL     a guarantee that held in the baseline no longer does, a scenario
             that ran there and could not run here, or a guarantee new here
             that fails. These fail the check.
    REVIEW   anything else observed that differs, and a known failure that
             now holds. A difference is not a regression, but every one needs
             a reason before the merge lands.
    NOTE     known failures that still fail, volatile readings, new scenarios.
    """
    findings = []
    # A baseline recorded by another revision of this harness may lack
    # readings added since; their absence is the harness's, not rift's.
    harness_changed = base.get("harness_rev") != now.get("harness_rev")
    if not same_displays(base, now):
        return [("FAIL", "-", "refusing to compare: the displays differ "
                 f"(baseline {base.get('displays')}, now {now.get('displays')})")]
    bs, ns = base.get("scenarios") or {}, now.get("scenarios") or {}
    for name, b in bs.items():
        n = ns.get(name)
        if n is None:
            if now.get("only") and name not in now.get("only"):
                continue
            findings.append(("FAIL", name, "not run here (it ran in the baseline)"))
            continue
        if n.get("status") != "ok":
            if b.get("status") == n.get("status"):
                findings.append(("NOTE", name, f"{n.get('status')} in both: {n.get('reason', '')}"))
            elif b.get("status") == "ok":
                findings.append(("FAIL", name, f"could not run ({n.get('status')}): {n.get('reason', '')}"))
            else:
                findings.append(("REVIEW", name, f"{b.get('status')} -> {n.get('status')}: {n.get('reason', '')}"))
            continue
        if b.get("status") != "ok":
            findings.append(("REVIEW", name, f"ran here, {b.get('status')} in the baseline"))
        bg = {g["id"]: g for g in b.get("guarantees") or []}
        ng = {g["id"]: g for g in n.get("guarantees") or []}
        for gid, g in ng.items():
            was = bg.get(gid)
            tag = f"{g['entry']} {gid}: {g['key']} {g['op']} {json.dumps(g['value'])}"
            if was is None:
                if not g["holds"]:
                    findings.append(("REVIEW" if harness_changed else "FAIL", name,
                                     f"new guarantee fails: {tag}, got {json.dumps(g['got'])}"
                                     + (" (added since the baseline's harness)" if harness_changed else "")))
                continue
            if was["holds"] and not g["holds"]:
                findings.append(("FAIL", name, f"regressed: {tag}, got {json.dumps(g['got'])} "
                                 f"(baseline {json.dumps(was['got'])}) -- {g['why']}"))
            elif not was["holds"] and g["holds"]:
                findings.append(("REVIEW", name, f"now holds (failed in the baseline): {tag}"))
            elif not g["holds"]:
                findings.append(("NOTE", name, f"still fails, as in the baseline: {tag}, got {json.dumps(g['got'])}"))
        for gid in bg:
            if gid not in ng:
                findings.append(("FAIL", name, f"guarantee no longer evaluated: {gid}"))
        bo, no = b.get("observed") or {}, n.get("observed") or {}
        for key in sorted(set(bo) | set(no)):
            if bo.get(key) == no.get(key):
                continue
            sev = "NOTE" if key.endswith(VOLATILE_SUFFIXES) else "REVIEW"
            if harness_changed and key not in bo:
                sev = "NOTE"
            findings.append((sev, name, f"{key}: {json.dumps(bo.get(key, '<absent>'))} -> "
                             f"{json.dumps(no.get(key, '<absent>'))}"))
    for name in ns:
        if name not in bs:
            findings.append(("NOTE", name, "new scenario, not in the baseline"))
    order = {"FAIL": 0, "REVIEW": 1, "NOTE": 2}
    findings.sort(key=lambda f: (order[f[0]], f[1]))
    return findings


def report(findings, out=sys.stdout):
    counts = {"FAIL": 0, "REVIEW": 0, "NOTE": 0}
    for sev, name, text in findings:
        counts[sev] += 1
        print(f"  {sev:<6} {name}: {text}", file=out)
    print(f"focus-warps: {counts['FAIL']} regression(s), {counts['REVIEW']} change(s) to review, "
          f"{counts['NOTE']} note(s)", file=out)
    return counts["FAIL"] == 0


def newest_baseline(group, against=None):
    """The baseline run for one group: the named directory, or the newest."""
    if against:
        path = against if os.path.isabs(against) else os.path.join(BASELINES, against)
        f = os.path.join(path, f"{group}.json")
        return json.load(open(f)) if os.path.exists(f) else None
    best = None
    # The committed baselines, and in the guest also the ones recorded there
    # and not yet fetched, so a check can follow a baseline in one sitting.
    roots = [BASELINES] + ([os.path.join(OUT, "baseline")] if IN_GUEST else [])
    for root in roots:
        if not os.path.isdir(root):
            continue
        for d in os.listdir(root):
            f = os.path.join(root, d, f"{group}.json")
            if not os.path.exists(f):
                continue
            try:
                run = json.load(open(f))
            except ValueError:
                continue
            if best is None or run.get("recorded_unix", 0) > best.get("recorded_unix", 0):
                best = run
    return best


# --------------------------------------------------------------- host side

def ssh_opts():
    return (f"ssh -i {HOME}/.ssh/id_rift_vm -o IdentitiesOnly=yes "
            f"-o UserKnownHostsFile={HOME}/.ssh/known_hosts_rift_vm "
            "-o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=10")


def fetch():
    """Pull the guest's baselines and kept traces into this directory. The
    guest cannot reach the host, so results are pulled, not pushed."""
    host = f"{os.environ.get('RIFT_VM_USER', 'vm')}@{os.environ.get('RIFT_VM_IP', '192.168.64.6')}"
    rc = 0
    for src, dest in ((f"{GUEST_OUT}/baseline/", BASELINES + "/"),
                      (f"{GUEST_OUT}/keep/", os.path.join(HDIR, "traces") + "/"),
                      (f"{GUEST_OUT}/runs/", os.path.join(HDIR, ".runs") + "/")):
        os.makedirs(dest, exist_ok=True)
        r = subprocess.run(["rsync", "-a", "-e", ssh_opts(), f"{host}:{src}", dest])
        if r.returncode not in (0, 23):  # 23: nothing there yet
            print(f"fetch: rsync {src} exited {r.returncode}", file=sys.stderr)
            rc = r.returncode
    for root, _, files in os.walk(BASELINES):
        for f in sorted(files):
            print(f"  {os.path.relpath(os.path.join(root, f), HDIR)}")
    tdir = os.path.join(HDIR, "traces")
    for f in sorted(os.listdir(tdir)):
        print(f"  {os.path.getsize(os.path.join(tdir, f)):>9}  traces/{f}")
    return rc


def check_file(path, against=None):
    now = json.load(open(path))
    base = newest_baseline(now.get("group"), against)
    if base is None:
        print(f"focus-warps: no baseline for group {now.get('group')}")
        return 2
    print(f"focus-warps: {now.get('rift_version')} against baseline {base.get('rift_version')} "
          f"({base.get('recorded_at')}), group {now.get('group')}")
    return 0 if report(compare(base, now)) else 1


# -------------------------------------------------------------- guest side
#
# Everything below runs in the guest. chaos.py is pushed next to this file by
# vm-exec; it is imported lazily so the host commands above need nothing.

BIN = f"{HOME}/rift-harness/bin"
CLI = f"{BIN}/rift-cli"
MTOOL = f"{BIN}/mtool"
DTOOL = f"{BIN}/dtool"
FW_PROBE = f"{BIN}/fw-probe"
FW_AX = os.path.join(HDIR, "fw-ax.js")
TEST_APPS = ("TextEdit", "Safari", "Preview")
DOC = "/tmp/fw-{}.txt"
PDF = "/tmp/fw-preview.pdf"

# The developer's values for every setting a scenario touches. A run starts
# by putting these in place (and says so if it had to), and ends by putting
# back whatever it found.
HOME_CONFIG = {
    "settings.mouse_follows_focus": True,
    "settings.focus_follows_mouse": False,
    "settings.mouse_hides_on_focus": False,
    "settings.auto_focus_blacklist": [],
    "settings.mouse_follows_focus_blacklist": ["pl.maketheweb.cleanshotx"],
    "settings.layout.move_across_displays": False,
}


class SetupFailed(Exception):
    """The scenario could not reach the state it is about; nothing it would
    observe means anything."""


def sh(cmd, timeout=20):
    try:
        r = subprocess.run(["/bin/bash", "-lc", cmd], capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip()
    except subprocess.TimeoutExpired:
        return ""


def cli(*args, timeout=20):
    """rift-cli with its exit status and both streams, so a command that was
    refused says so instead of looking like one that did nothing."""
    try:
        r = subprocess.run([CLI] + [str(a) for a in args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def query(*args):
    rc, out = cli("query", *args)
    if rc != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def execute(*args, check=True):
    rc, out = cli("execute", *args)
    if check and rc != 0:
        raise SetupFailed(f"execute {' '.join(str(a) for a in args)}: rc={rc} {out[:200]}")
    return out


def probe():
    """Pointer and frontmost app, from fw-probe: fast enough to poll."""
    try:
        return json.loads(sh(f"{FW_PROBE} state", timeout=5) or "{}")
    except ValueError:
        return {}


def ax(*args, timeout=10):
    """fw-ax.js under osascript: the AX readings and all posted input. Killed
    on timeout, since osascript is what hangs in a LaunchAgent when an Apple
    Event slips in."""
    try:
        r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", FW_AX] + [str(a) for a in args],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": "osascript timed out"}
    try:
        return json.loads(r.stdout.strip() or "null")
    except ValueError:
        return {"error": (r.stdout + r.stderr).strip()[:300]}


def lsappinfo_front():
    """The frontmost app's name as LaunchServices has it, the reading the
    catalogue names; fw-probe's NSWorkspace answer is the fallback."""
    asn = sh("lsappinfo front", timeout=5)
    if not asn:
        return None
    m = re.search(r'^"([^"]*)"', sh(f"lsappinfo info -only name '{asn}'", timeout=5))
    return m.group(1) if m else None


def mtool(*args):
    return sh(f"{MTOOL} " + " ".join(str(a) for a in args), timeout=10)


def live_frames():
    """Window-server id -> (x, y, w, h) for every on-screen layer-0 window."""
    out = {}
    for line in sh(f"{DTOOL} frames").splitlines():
        parts = line.split()
        if len(parts) == 5:
            try:
                out[int(parts[0])] = tuple(int(float(v)) for v in parts[1:])
            except ValueError:
                pass
    return out


def cg_displays():
    """CoreGraphics id -> ((x, y, w, h), is_main), menu bar and Dock included."""
    out = {}
    for line in sh(f"{DTOOL} list").splitlines():
        parts = line.split()
        if len(parts) < 2 or "@" not in parts[1]:
            continue
        size, origin = parts[1].split("@", 1)
        try:
            w, h = (float(v) for v in size.split("x", 1))
            x, y = (float(v) for v in origin.split(",", 1))
            out[int(parts[0])] = ((x, y, w, h), "main=1" in line)
        except ValueError:
            continue
    return out


def centre(fr):
    return (fr[0] + fr[2] / 2.0, fr[1] + fr[3] / 2.0)


def inside(pt, fr, margin=0):
    return fr[0] - margin <= pt[0] < fr[0] + fr[2] + margin and fr[1] - margin <= pt[1] < fr[1] + fr[3] + margin


def dist(a, b):
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


def rect(frame_json):
    o, s = frame_json.get("origin", {}), frame_json.get("size", {})
    return (o.get("x", 0), o.get("y", 0), s.get("width", 0), s.get("height", 0))


def squeeze(items):
    out = []
    for it in items:
        if not out or out[-1] != it:
            out.append(it)
    return out


def is_tiled(w):
    return bool(w.get("is_tiled")) if "is_tiled" in w else not w.get("is_floating")


# The reactor events a step's timing is read from.
EVENT_KINDS = ("MouseUp", "ApplicationGloballyActivated", "ApplicationActivated", "ApplicationMainWindowChanged",
               "WindowServerFocusChanged", "SpaceStateChanged", "WindowCreated", "WindowDestroyed",
               "ApplicationGloballyDeactivated", "Command")


class Trace:
    """A `trace start`/`trace stop` recording around one scenario.

    The recording is the scenario's own slice of what rift did, with no ring
    to slice by timestamp: every warp and raise (`Act` lines), and every event
    the reactor handled. The race-shaped ones are kept for the trace replay
    harness; the rest are read for their acts and left in the guest."""

    def __init__(self, path):
        self.path = path
        self.t0 = None
        self.t_stop = None

    def start(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        try:
            os.remove(self.path)
        except OSError:
            pass
        before = time.time()
        rc, out = cli("execute", "trace", "start", self.path)
        self.t0 = (before + time.time()) / 2.0
        if rc != 0:
            raise SetupFailed(f"trace start: {out[:200]}")
        time.sleep(0.15)

    def stop(self):
        if self.t0 is None:
            return
        self.t_stop = time.time()
        cli("execute", "trace", "stop")
        time.sleep(0.3)

    def lines(self, prefix):
        out = []
        try:
            with open(self.path) as fh:
                for line in fh:
                    if line.startswith(prefix):
                        out.append(line)
        except OSError:
            pass
        return out

    def acts(self):
        """(wall time, kind, detail) for every Act line."""
        out = []
        for line in self.lines("Act "):
            try:
                a = json.loads(line[4:])
            except ValueError:
                continue
            out.append((self.t0 + a.get("ms", 0) / 1000.0, a.get("kind"), a.get("detail")))
        return out

    def events(self):
        out = []
        for line in self.lines("Ev "):
            parts = line.split(" ", 2)
            if len(parts) < 3:
                continue
            m = re.match(r'\{"([A-Za-z]+)"', parts[2]) or re.match(r'"([A-Za-z]+)"', parts[2])
            try:
                out.append((self.t0 + int(parts[1]) / 1000.0, m.group(1) if m else "?"))
            except ValueError:
                continue
        return out


def config_get():
    rc, out = cli("execute", "config", "get")
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def config_value(cfg, key):
    cur = cfg
    for part in key.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    return cur


def config_set(key, value):
    """`config set` and read it back: the setter answers before the reactor has
    the new config, and a value that never landed would make every scenario
    after it measure the wrong setting."""
    rc, out = cli("execute", "config", "set", key, json.dumps(value))
    deadline = time.time() + 4
    while time.time() < deadline:
        if config_value(config_get(), key) == value:
            time.sleep(0.2)
            return
        time.sleep(0.2)
    raise SetupFailed(f"config set {key} {json.dumps(value)} did not take (rc={rc}: {out[:160]})")


class Ctx:
    """One run's view of the guest: which display and desktop plays which
    role, which window is which, and what the current scenario has seen."""

    def __init__(self, mode):
        self.mode = mode
        self.registry = {}      # name -> {"pid", "idx", "wsid", "app"}
        self.desktops = {}      # role -> space id
        self.roles = {}         # display role -> description
        self.notes = []
        self.start_config = {}
        self.sa_ok = False
        self.version = ""
        # name -> app: a window that has gone (its app relaunched) is
        # replaced by the next unnamed window of that app rift lists.
        self.adopt = {}
        self.reset_scenario(None)

    # ------------------------------------------------------------ roles

    def reset_scenario(self, sc):
        self.sc = sc
        self.observed = {}
        self.raw = {}
        self.marks = []         # (label, wall time of the act, trace)
        self.traces = []
        self.trace = None
        self.touched_config = {}
        self.cleanups = []
        # Set when a scenario finds afterwards that it never reached the case
        # it is about; its verdicts would then be about something else.
        self.vacuous = None

    def read_displays(self):
        ds = query("displays") or []
        cg = cg_displays()
        main_id = next((i for i, (_, m) in cg.items() if m), None)
        roles = {}
        for i, d in enumerate(ds):
            sid = d.get("screen_id")
            if sid == main_id or (main_id is None and rect(d.get("frame") or {})[0] in (0, 0.0)):
                role = "builtin"
            else:
                role = "probe"
            roles[role] = {
                "index": i, "screen_id": sid, "uuid": d.get("uuid"), "name": d.get("name"),
                "frame": rect(d.get("frame") or {}), "bounds": cg.get(sid, ((0, 0, 0, 0), False))[0],
                "space": d.get("space"),
                "space_ids": d.get("space_ids") or ((d.get("active_space_ids") or []) + (d.get("inactive_space_ids") or [])),
            }
        self.roles = roles
        return roles

    def desktop_role(self, sid):
        if sid is None:
            return "fullscreen"
        for role, s in self.desktops.items():
            if s == sid:
                return role
        return f"other-desktop"

    def shown(self):
        roles = self.read_displays()
        return ",".join(f"{r}={self.desktop_role(roles[r]['space'])}" for r in ("builtin", "probe") if r in roles)

    def global_index(self, role):
        """`space switch-to` counts every display's desktops in Mission
        Control's order, which rift reports as each display's space_ids."""
        order = []
        for d in query("displays") or []:
            for s in d.get("space_ids") or []:
                if s not in order:
                    order.append(s)
        sid = self.desktops[role]
        if sid not in order:
            raise SetupFailed(f"desktop {role} ({sid}) is not listed any more")
        return order.index(sid) + 1

    # ---------------------------------------------------------- windows

    def windows_all(self):
        """(pid, idx) -> (desktop role, rift's record), across the run's
        desktops. Per desktop, because an unfiltered `query windows` answers
        for one display's shown desktop only."""
        out = {}
        for role, sid in self.desktops.items():
            for w in query("windows", "--space-id", str(sid)) or []:
                wid = w.get("id") or {}
                out[(wid.get("pid"), wid.get("idx"))] = (role, w)
        for name, app in self.adopt.items():
            r = self.registry.get(name)
            if r is not None and (r["pid"], r["idx"]) in out:
                continue
            named = {(x["pid"], x["idx"]) for x in self.registry.values()}
            for k, (_, w) in sorted(out.items(), key=lambda kv: str(kv[0])):
                if w.get("app_name") == app and k not in named:
                    register(self, name, w)
                    break
        # Titles are kept for windows rift stops listing: a window in native
        # fullscreen drops out of `query windows`, and the AX reading of it
        # is matched by title.
        for r in self.registry.values():
            _, w = out.get((r["pid"], r["idx"]), (None, None))
            if w is not None and w.get("title"):
                r["title"] = w["title"]
        return out

    def key_of(self, name):
        r = self.registry[name]
        return (r["pid"], r["idx"])

    def name_of(self, pid, idx):
        for name, r in self.registry.items():
            if r["pid"] == pid and r["idx"] == idx:
                return name
        return None

    def record(self, name, wins=None):
        wins = self.windows_all() if wins is None else wins
        return wins.get(self.key_of(name), (None, None))

    def where(self, name, wins=None):
        return self.record(name, wins)[0]

    def rift_focus(self, wins=None):
        wins = self.windows_all() if wins is None else wins
        for (pid, idx), (_, w) in wins.items():
            if w.get("is_focused"):
                return self.name_of(pid, idx) or f"other:{w.get('app_name')}"
        return "none"

    def frames(self, wins=None, live=None):
        """name -> (frame, on screen): the window server's frame while the
        window is on screen, rift's record otherwise."""
        wins = self.windows_all() if wins is None else wins
        live = live_frames() if live is None else live
        out = {}
        for name, r in self.registry.items():
            if r.get("wsid") in live:
                out[name] = (live[r["wsid"]], True)
                continue
            _, w = wins.get((r["pid"], r["idx"]), (None, None))
            if w and w.get("frame"):
                out[name] = (rect(w["frame"]), False)
        return out

    # --------------------------------------------------------- readings

    def classify(self, pt, ctxframes, start=None, prefer=None):
        """Where a point is, in the run's own words: unmoved, at the centre
        of a named window or of a display, inside a named window, or on a
        display. The warp aims at the centre of rift's frame, which matches
        the window server's within a pixel or two. Stacked windows share a
        frame, so among windows centred on the point the focused one wins,
        then any on screen."""
        if not pt:
            return "unknown"
        if start is not None and dist(pt, start) <= 3:
            return "unmoved"
        frames, displays = ctxframes
        centred = [(name != prefer, name) for name, (fr, on) in frames.items()
                   if on and dist(pt, centre(fr)) <= 4]
        if centred:
            return "centre:" + sorted(centred)[0][1]
        at = self.display_centre(pt, displays)
        if at:
            return "display-centre:" + at
        # A window not on screen only as a last resort: a warp aims at
        # something visible, and a hidden window's stale frame can sit
        # anywhere, the middle of the display included.
        hidden = [(name != prefer, name) for name, (fr, on) in frames.items()
                  if not on and dist(pt, centre(fr)) <= 4]
        if hidden:
            return "centre:" + sorted(hidden)[0][1]
        for name, (fr, on) in sorted(frames.items()):
            if on and inside(pt, fr):
                return "inside:" + name
        for role, d in sorted(displays.items()):
            if inside(pt, d["bounds"]):
                return "on:" + role
        return "off-screen"

    @staticmethod
    def display_centre(pt, displays):
        """The display whose centre the point is at, or "". Recorded beside
        the pointer reading because a window filling its display (doc3 on
        the probe) has the display's centre for its own: "warped to the
        window" and "warped to the display" are then the same point."""
        for role, d in sorted(displays.items()):
            if pt and (dist(pt, centre(d["frame"])) <= 4 or dist(pt, centre(d["bounds"])) <= 4):
                return role
        return ""

    def visible(self, fr, share=0.5):
        """Whether at least half of a frame lies on some display. rift hides
        an inactive workspace's windows by parking them in a display's
        corner, where all but a sliver is off screen."""
        area = max(fr[2] * fr[3], 1)
        on = 0.0
        for d in self.roles.values():
            b = d["bounds"]
            w = max(0.0, min(fr[0] + fr[2], b[0] + b[2]) - max(fr[0], b[0]))
            h = max(0.0, min(fr[1] + fr[3], b[1] + b[3]) - max(fr[1], b[1]))
            on += w * h
        return on / area >= share

    def display_of(self, pt):
        for role, d in self.roles.items():
            if pt and inside(pt, d["bounds"]):
                return role
        return "none"

    def name_ax(self, desc, wins, frames):
        """The run's name for a window the accessibility API described: by
        title among the named windows, by frame when titles tie, else its
        role and subrole -- a dialog or a panel rift does not track."""
        if not desc:
            return "none"
        title = desc.get("title") or ""
        cands = []
        for name, r in self.registry.items():
            _, w = wins.get((r["pid"], r["idx"]), (None, None))
            known = (w.get("title") if w is not None else None) or r.get("title") or ""
            if title and known == title:
                cands.append(name)
        if len(cands) > 1 and desc.get("frame"):
            cands.sort(key=lambda n: dist(centre(desc["frame"]), centre(frames[n][0])) if n in frames else 1e9)
        if cands:
            return cands[0] + ("+sheet" if desc.get("has_sheet") else "")
        label = f"{desc.get('role')}/{desc.get('subrole')}"
        return label + ("+sheet" if desc.get("has_sheet") else "")

    def quick(self):
        p = probe()
        ptr = p.get("pointer")
        return ((p.get("front") or {}).get("name"), self.rift_focus(),
                tuple(int(round(v)) for v in ptr) if ptr else None)

    def settle(self, min_wait=0.35, quiet=0.5, timeout=4.0):
        """Wait until the frontmost app, rift's focus and the pointer have
        stopped changing. Never a fixed sleep: a warp held for a window rift
        has not discovered yet lands up to a second late (FO-09), and an
        activation across desktops later still."""
        time.sleep(min_wait)
        deadline = time.time() + timeout
        last, since = None, time.time()
        while time.time() < deadline:
            now = self.quick()
            if now != last:
                last, since = now, time.time()
            elif time.time() - since >= quiet:
                return last
            time.sleep(0.1)
        return last

    def read(self, start=None):
        p = probe()
        ptr = p.get("pointer")
        wins = self.windows_all()
        live = live_frames()
        frames = self.frames(wins, live)
        self.read_displays()
        displays = {r: {"frame": d["frame"], "bounds": d["bounds"]} for r, d in self.roles.items()}
        ctxframes = (frames, displays)
        axr = ax("focus") or {}
        if not isinstance(axr, dict):
            axr = {"error": str(axr)}
        front = lsappinfo_front() or (p.get("front") or {}).get("name") or "none"
        focused = self.rift_focus(wins)
        ax_name = self.name_ax(axr.get("focused"), wins, frames) if not axr.get("error") else "ax-error"
        base = ax_name.split("+", 1)[0]
        # Whether rift's focused window is the one the app itself has key.
        # None when the app's key window is one the run does not name (a
        # dialog, Finder), when rift does not list it at all (a window in
        # native fullscreen drops out of `query windows`, so rift's focus
        # reads "none" for a window it has not lost), or when the reading
        # failed: there is nothing to agree on.
        listed = base in self.registry and self.key_of(base) in wins
        # A window parked off screen (an inactive workspace's, which is how
        # rift hides them) is not one the user can be on either.
        if listed and base in frames and not self.visible(frames[base][0]):
            listed = False
        agrees = (base == focused) if listed else None
        obs = {
            "front": front,
            "rift_focus": focused,
            "ax_focus": ax_name,
            "agrees": agrees,
            "ax_element": (self.name_ax(axr.get("element_window"), wins, frames) + "/" + (axr.get("element_role") or ""))
            if not axr.get("error") else "ax-error",
            "pointer": self.classify(ptr, ctxframes, start, prefer=focused),
            "focused_visible": (self.visible(frames[focused][0]) if focused in frames else None),
            "pointer_on": self.display_of(ptr),
            "at_display_centre": self.display_centre(ptr, displays),
            "shown": ",".join(f"{r}={self.desktop_role(self.roles[r]['space'])}" for r in ("builtin", "probe") if r in self.roles),
            "cursor_visible": p.get("cursor_visible"),
        }
        raw = {"pointer": ptr, "start": start, "ax": axr, "frames": {n: list(f) for n, (f, _) in frames.items()},
               "ctxframes": ctxframes, "focused": focused}
        return obs, raw

    # ------------------------------------------------------------ steps

    def step(self, label, action, start=None, min_wait=0.35, quiet=0.5, timeout=4.0, keep=None):
        """Act once and read what came of it, recorded as `<label>.<key>`.

        Each act gets a recording of its own, started before it and stopped
        once it has been read, so every warp and raise in the file is the
        act's. One recording per scenario was tried first and sliced by wall
        clock; the recorder's clock starts a little after `trace start`
        returns, and a step was charged with the next one's warps. With
        `keep`, the recording is kept for the trace replay harness."""
        own = Trace(f"{OUT}/traces/{self.sc.name}-{label}.trace")
        own.start()
        if keep:
            self.traces.append((own, keep))
        self.marks.append([label, time.time(), own, None])
        action()
        self.settle(min_wait, quiet, timeout)
        obs, raw = self.read(start)
        self.marks[-1][3] = time.time()
        own.stop()
        for k, v in obs.items():
            self.observed[f"{label}.{k}"] = v
        self.raw[label] = raw
        return obs

    def note(self, key, value):
        self.observed[key] = value

    def attribute_acts(self):
        """Give each step the warps, raises and focus decisions rift made
        between it and the next, from the recordings around them."""
        by_trace = {}
        for label, t, tr, t_read in self.marks:
            if tr is None:
                continue
            by_trace.setdefault(id(tr), (tr, []))[1].append((label, t, t_read))
        for tr, steps in by_trace.values():
            acts = tr.acts()
            events = [e for e in tr.events() if e[1] in EVENT_KINDS]
            for i, (label, t, t_read) in enumerate(steps):
                # The recording is the step's own, from just before the act to
                # just after the reading, and the guest was settled when it
                # began: everything in it is the act's. Times are shown
                # relative to the act, by the wall clock, for reading only.
                mine = acts
                ctxframes = self.raw.get(label, {}).get("ctxframes")
                warps, raises, decisions = [], [], []
                for _, kind, detail in mine:
                    if kind == "warp" and isinstance(detail, list) and len(detail) == 2 and ctxframes:
                        warps.append(self.classify(detail, ctxframes,
                                                   prefer=self.raw.get(label, {}).get("focused")))
                    elif kind == "raise" and isinstance(detail, list):
                        raises.extend(self.name_of(w.get("pid"), w.get("idx")) or "other"
                                      for w in detail if isinstance(w, dict))
                    elif kind in ("focus_sent_window", "retake_focus_for_sent_window"):
                        decisions.append(kind)
                # A warp or raise sent twice in a row to the same place is one
                # decision as far as where things end up; the count is noise.
                self.observed[f"{label}.warps"] = squeeze(warps)
                self.observed[f"{label}.raises"] = squeeze(raises)
                self.observed[f"{label}.decisions"] = squeeze(decisions)
                if label in self.raw:
                    self.raw[label]["acts"] = [[round(a[0] - t, 3), a[1], a[2]] for a in mine
                                               if a[1] in ("warp", "raise", "focus_sent_window",
                                                           "retake_focus_for_sent_window")]
                    self.raw[label]["events"] = [[round(e[0] - t, 3), e[1]] for e in events]

    # ---------------------------------------------------------- actions

    def focus(self, name, settle=True):
        r = self.registry[name]
        arg = json.dumps({"pid": r["pid"], "idx": r["idx"]})
        rc, out = cli("execute", "window", "focus", "--window-id", arg, "--window-server-id", str(r["wsid"]))
        if rc != 0 or "success" not in out.lower():
            raise SetupFailed(f"could not focus {name}: {out[:160]}")
        if settle:
            self.settle(min_wait=0.3, quiet=0.4)
        return True

    def point_in(self, name, fx=0.25, fy=0.3):
        fr = self.frames().get(name)
        if not fr:
            raise SetupFailed(f"{name} has no frame")
        (x, y, w, h), _ = fr
        return (round(x + w * fx), round(y + h * fy))

    def park(self, name=None, fx=0.25, fy=0.3, pt=None):
        """Put the pointer somewhere deliberate before an act, off any centre,
        so that "unmoved" and "warped" can be told apart afterwards."""
        pt = pt or self.point_in(name, fx, fy)
        mtool("move", pt[0], pt[1])
        time.sleep(0.25)
        return pt

    def dock_tile(self, title):
        tiles = ax("dock")
        if not isinstance(tiles, list):
            raise SetupFailed(f"could not read the Dock: {tiles}")
        for t in tiles:
            if t.get("title") == title and t.get("frame"):
                c = centre(t["frame"])
                return (round(c[0]), round(c[1]))
        raise SetupFailed(f"no Dock tile titled {title}")

    def wait_for(self, pred, timeout=5.0, every=0.2):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(every)
        return pred()

    def switch_to(self, role, check=True):
        display = "probe" if role.startswith("P") else "builtin"
        execute("space", "switch-to", self.global_index(role))
        ok = self.wait_for(lambda: self.read_displays().get(display, {}).get("space") == self.desktops[role], 5)
        if check and not ok:
            raise SetupFailed(f"space switch-to {role} did not show it")
        return ok

    def send_to(self, name, role, follow=False):
        self.focus(name)
        focused = self.rift_focus()
        args = ["space", "move-window", self.global_index(role)] + (["--follow"] if follow else [])
        reply = execute(*args)
        if not self.wait_for(lambda: self.where(name) == role, 6):
            # Which window the command moved, and what rift said: a move
            # that reports success and leaves the window where it was is
            # the merged build's, after a Safari relaunch (2026-11-22).
            raise SetupFailed(f"{name} did not reach {role}: rift had {focused} focused, "
                              f"move-window said {reply.strip()[:120]!r}, {name} is on "
                              f"{self.where(name)}")
        time.sleep(0.4)

    def tile(self, name):
        for _ in range(3):
            _, w = self.record(name)
            if w is not None and is_tiled(w):
                return True
            self.focus(name)
            time.sleep(0.3)
            execute("window", "toggle-float", check=False)
            time.sleep(0.6)
        _, w = self.record(name)
        return w is not None and is_tiled(w)

    def set_config(self, key, value):
        """Change a setting for this scenario only; put back afterwards
        whatever becomes of the scenario."""
        if key not in self.touched_config:
            self.touched_config[key] = HOME_CONFIG.get(key, config_value(config_get(), key))
        config_set(key, value)

    def restore_config(self):
        problems = []
        for key, value in self.touched_config.items():
            try:
                config_set(key, value)
            except SetupFailed as exc:
                problems.append(str(exc))
        self.touched_config = {}
        return problems


# ------------------------------------------------------------------- home
#
# doc1, doc2 and S1 tiled on B1, doc3 tiled on P1, B2 empty, the developer's
# focus settings. Every scenario starts here and is put back here.

HOME_PLACES = (("doc1", "B1"), ("doc2", "B1"), ("S1", "B1"), ("doc3", "P1"))


def running(app):
    return bool(sh(f"pgrep -x '{app}'", timeout=5))


def quit_apps(apps, ctx=None, why=""):
    for app in apps:
        if running(app):
            if ctx is not None and why:
                ctx.notes.append(f"quit {app} ({why})")
            sh(f"killall '{app}' 2>/dev/null; true")
    deadline = time.time() + 10
    while time.time() < deadline and any(running(a) for a in apps):
        time.sleep(0.3)
    for app in apps:
        if running(app):
            sh(f"killall -9 '{app}' 2>/dev/null; true")
    time.sleep(1.0)


def write_pdf(path):
    """A one-page PDF for Preview, written by hand: the guest has no PyObjC
    and Preview needs a document to open a window at all."""
    content = b"BT /F1 24 Tf 72 700 Td (focus-warps) Tj ET"
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    with open(path, "wb") as fh:
        fh.write(bytes(out))


def wait_for_windows(ctx, app, titles=None, count=1, timeout=20):
    """rift's records of an app's windows once it knows of enough of them.
    `titles` are prefixes: TextEdit shows a file's extension or not depending
    on a Finder setting."""
    deadline = time.time() + timeout
    found = []
    while time.time() < deadline:
        found = [(k, role, w) for k, (role, w) in ctx.windows_all().items() if w.get("app_name") == app]
        if titles is not None:
            found = [f for f in found if any((f[2].get("title") or "").startswith(t) for t in titles)]
        if len(found) >= count:
            return found
        time.sleep(0.5)
    return found


def register(ctx, name, w):
    wid = w.get("id") or {}
    ctx.registry[name] = {"pid": wid.get("pid"), "idx": wid.get("idx"),
                          "wsid": w.get("window_server_id"), "app": w.get("app_name")}


def rift_alive():
    return query("displays") is not None


def display_count():
    try:
        return int(sh(f"{DTOOL} count"))
    except ValueError:
        return -1


def ensure_rift(ctx, why):
    """rift has to be answering before anything here means anything. A run
    before this one can leave it dead (its LaunchAgent does not keep it
    alive), and then every harness after it fails at its first query. Wait a
    little for whoever is restarting it; failing that, start the guest's own
    job -- the state the guest boots into -- and say so."""
    if rift_alive():
        return True
    deadline = time.time() + 15
    while time.time() < deadline:
        time.sleep(1)
        if rift_alive():
            return True
    uid = os.getuid()
    state = sh(f"launchctl print gui/{uid}/rift-harness 2>&1 | grep -m1 -E '^[[:space:]]*state = '")
    tail = sh("grep -m1 -E 'panicked|error' /tmp/rift.err 2>/dev/null | tail -1")
    ctx.notes.append(f"rift was not answering ({why}); job {state.strip() or 'not loaded'}; "
                     f"its stderr: {tail[:200] or 'nothing'}; started it")
    print(f"  rift is not answering ({why}); starting the rift-harness job", flush=True)
    sh(f"launchctl kickstart gui/{uid}/rift-harness 2>/dev/null || "
       f"launchctl bootstrap gui/{uid} {HOME}/Library/LaunchAgents/rift-harness.plist", timeout=30)
    deadline = time.time() + 40
    while time.time() < deadline:
        time.sleep(1)
        if rift_alive():
            time.sleep(4)
            return True
    return False


def ensure_probe(ctx):
    """The probe display is part of the guest as it boots (the `vdisp` agent).
    A churn run that ended early can leave it detached; wait for it, then
    attach it the way login does."""
    def two():
        return display_count() == 2 and len(query("displays") or []) == 2
    if ctx.wait_for(two, 15, 0.5):
        return True
    uid = os.getuid()
    if "state = running" not in sh(f"launchctl print gui/{uid}/vdisp 2>&1 | grep -m1 -E '^[[:space:]]*state = '"):
        ctx.notes.append("the probe display (vdisp) was detached; attached it")
        print("  the probe display is detached; attaching it (vdisp)", flush=True)
        sh(f"launchctl kickstart gui/{uid}/vdisp 2>/dev/null || "
           f"launchctl bootstrap gui/{uid} {HOME}/Library/LaunchAgents/vdisp.plist", timeout=30)
    return ctx.wait_for(two, 20, 0.5)


def establish_home(ctx):
    if not ensure_rift(ctx, "at the start of the run"):
        raise SetupFailed("rift is not running and would not start")
    if not ensure_probe(ctx):
        raise SetupFailed(f"the probe display is not attached ({display_count()} display(s))")
    roles = ctx.read_displays()
    if set(roles) != {"builtin", "probe"}:
        raise SetupFailed(f"expected the built-in display and the probe, found {sorted(roles)}")
    b, p = roles["builtin"], roles["probe"]
    if len(b["space_ids"]) < 2 or not p["space_ids"]:
        raise SetupFailed(f"the built-in needs two desktops and the probe one "
                          f"(built-in {b['space_ids']}, probe {p['space_ids']})")
    ctx.desktops = {"B1": b["space_ids"][0], "B2": b["space_ids"][1], "P1": p["space_ids"][0]}
    # Quitting the test apps clears whatever another run left in them,
    # native fullscreen included (an app's fullscreen space goes with it),
    # and `open -F` below keeps them from restoring it.
    quit_apps(TEST_APPS + ("laggyapp", "hopapp"), ctx, "left running before this run")
    n = close_finder_windows(ctx)
    if n:
        ctx.notes.append(f"closed {n} Finder window(s)")
    if any(d["space"] is None for d in ctx.read_displays().values()):
        time.sleep(2)
        if any(d["space"] is None for d in ctx.read_displays().values()):
            raise SetupFailed("a display shows native fullscreen with the test apps quit; "
                              "some other app is fullscreen")
    cfg = config_get()
    if cfg is None:
        raise SetupFailed("config get answered nothing")
    ctx.start_config = {k: config_value(cfg, k) for k in HOME_CONFIG}
    for k, v in HOME_CONFIG.items():
        if ctx.start_config[k] != v:
            ctx.notes.append(f"{k} was {json.dumps(ctx.start_config[k])}; set to {json.dumps(v)} for the run")
            config_set(k, v)
    if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
        ctx.switch_to("B1")
    if ctx.read_displays()["probe"]["space"] != ctx.desktops["P1"]:
        ctx.switch_to("P1")
    # New windows open on the display that has focus; give it to the
    # built-in so the documents land on B1.
    execute("display", "focus", "--uuid", b["uuid"], check=False)
    time.sleep(0.8)
    for i in (1, 2, 3):
        with open(DOC.format(i), "w") as fh:
            fh.write(f"focus-warps document {i}\n")
    sh(f"open -F -a TextEdit {DOC.format(1)} {DOC.format(2)} {DOC.format(3)}")
    docs = wait_for_windows(ctx, "TextEdit", ["fw-1", "fw-2", "fw-3"], 3)
    if len(docs) < 3:
        raise SetupFailed(f"TextEdit opened {len(docs)} of the 3 documents")
    for _, _, w in docs:
        register(ctx, "doc" + (w.get("title") or "")[3], w)
    sh("open -F -a Safari")
    safari = wait_for_windows(ctx, "Safari", None, 1, timeout=25)
    if not safari:
        sh("open -a Safari")
        time.sleep(2)
        ax("key", 45, "cmd")
        safari = wait_for_windows(ctx, "Safari", None, 1, timeout=10)
    if not safari:
        raise SetupFailed("Safari opened no window")
    register(ctx, "S1", safari[0][2])
    # Safari opens with as many windows as it last had; one is the home.
    for _, _, w in safari[1:]:
        register(ctx, "extra", w)
        ctx.focus("extra")
        ax("key", 13, "cmd")
        time.sleep(0.8)
    ctx.registry.pop("extra", None)
    for name, want in HOME_PLACES:
        if ctx.where(name) == want:
            continue
        if want == "P1":
            ctx.focus(name)
            execute("display", "move-window", "--direction", "left")
            if not ctx.wait_for(lambda: ctx.where(name) == "P1", 6):
                ctx.send_to(name, "P1")
        else:
            ctx.send_to(name, want)
    for name, _ in HOME_PLACES:
        if not ctx.tile(name):
            raise SetupFailed(f"could not tile {name}")
    ctx.focus("doc1")
    execute("workspace", "set-layout", "bsp", check=False)
    execute("layout", "balance", check=False)
    ctx.focus("doc3")
    execute("workspace", "set-layout", "bsp", check=False)
    ctx.focus("doc1")
    problems = home_problems(ctx)
    if problems:
        raise SetupFailed("home not reached: " + "; ".join(problems))


def active_workspace(ctx, role="B1"):
    for w in query("workspaces", "--space-id", str(ctx.desktops[role])) or []:
        if w.get("is_active"):
            return w.get("index")
    return None


def layout_mode(ctx, role):
    lay = query("layout", "--space-id", str(ctx.desktops[role]))
    return lay.get("mode") if isinstance(lay, dict) else None


def leaf_names(ctx, role):
    """The leaves of a desktop's tree in order, by name."""
    lay = query("layout", "--space-id", str(ctx.desktops[role]))
    out = []

    def walk(node):
        if not isinstance(node, dict):
            return
        wid = node.get("window_id")
        if wid:
            out.append(ctx.name_of(wid.get("pid"), wid.get("idx")) or "other")
        for k in node.get("children") or []:
            walk(k)

    if isinstance(lay, dict):
        walk(lay.get("container_tree"))
    return out


def home_problems(ctx):
    probs = []
    roles = ctx.read_displays()
    if roles.get("builtin", {}).get("space") != ctx.desktops.get("B1"):
        probs.append(f"the built-in shows {ctx.desktop_role(roles.get('builtin', {}).get('space'))}")
    if roles.get("probe", {}).get("space") != ctx.desktops.get("P1"):
        probs.append(f"the probe shows {ctx.desktop_role(roles.get('probe', {}).get('space'))}")
    wins = ctx.windows_all()
    homes = {ctx.key_of(n) for n, _ in HOME_PLACES if n in ctx.registry}
    for name, want in HOME_PLACES:
        if name not in ctx.registry:
            probs.append(f"{name} was never registered")
            continue
        role, w = ctx.record(name, wins)
        if w is None:
            probs.append(f"{name} is gone")
        elif role != want:
            probs.append(f"{name} is on {role}")
        elif not is_tiled(w):
            probs.append(f"{name} is not tiled")
    for k, (role, w) in wins.items():
        if w.get("app_name") in TEST_APPS and k not in homes:
            probs.append(f"an extra {w.get('app_name')} window {w.get('title')!r} on {role}")
    n = len(query("workspaces", "--space-id", str(ctx.desktops.get("B1"))) or [])
    if n != 1:
        probs.append(f"B1 has {n} workspaces")
    for role in ("B1", "P1"):
        mode = layout_mode(ctx, role)
        if mode not in (None, "bsp"):
            probs.append(f"{role} is in {mode}")
    cfg = config_get()
    for k, v in HOME_CONFIG.items():
        if config_value(cfg, k) != v:
            probs.append(f"{k} is {json.dumps(config_value(cfg, k))}")
    return probs


def close_finder_windows(ctx):
    """Close Finder windows on the run's desktops. A click on the Dock's
    folder stack can open one, and Finder windows otherwise turn up in the
    guest unbidden; a floating Finder window is a focus target nobody asked
    for. Cmd-W on a Finder window touches no files."""
    closed = 0
    for k, (role, w) in ctx.windows_all().items():
        if w.get("app_name") == "Finder":
            register(ctx, "finder", w)
            try:
                ctx.focus("finder", settle=False)
                time.sleep(0.4)
                ax("key", 13, "cmd")
                time.sleep(0.5)
                closed += 1
            except SetupFailed:
                pass
            ctx.registry.pop("finder", None)
    return closed


def collapse_workspaces(ctx, role="B1"):
    """Destroy every workspace on a desktop but the first; a destroyed
    workspace's windows go to its successor."""
    for _ in range(4):
        ws = query("workspaces", "--space-id", str(ctx.desktops[role])) or []
        if len(ws) <= 1:
            return True
        for name in ("doc1", "doc2", "S1"):
            if ctx.where(name) == role:
                try:
                    ctx.focus(name)
                except SetupFailed:
                    continue
                break
        execute("workspace", "switch", len(ws) - 1, check=False)
        time.sleep(0.8)
        execute("workspace", "destroy", check=False)
        time.sleep(1.0)
    return len(query("workspaces", "--space-id", str(ctx.desktops[role])) or []) <= 1


def restore_home(ctx):
    """Put back what a scenario left out of place. Each repair is tried on its
    own; what is still wrong afterwards is returned."""
    for k, v in HOME_CONFIG.items():
        try:
            if config_value(config_get(), k) != v:
                config_set(k, v)
        except SetupFailed:
            pass
    if running("Preview"):
        quit_apps(("Preview",))
    close_finder_windows(ctx)
    homes = {ctx.key_of(n) for n, _ in HOME_PLACES if n in ctx.registry}
    for k, (role, w) in ctx.windows_all().items():
        if w.get("app_name") in ("TextEdit", "Safari") and k not in homes:
            register(ctx, "stray", w)
            try:
                ctx.focus("stray")
                ax("key", 53)
                ax("key", 13, "cmd")
                time.sleep(0.8)
            except SetupFailed:
                pass
            ctx.registry.pop("stray", None)
    try:
        collapse_workspaces(ctx, "B1")
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)
        for name, want in HOME_PLACES:
            if ctx.where(name) not in (want, None):
                ctx.send_to(name, want)
        for name, _ in HOME_PLACES:
            ctx.tile(name)
        if layout_mode(ctx, "B1") not in (None, "bsp"):
            ctx.focus("doc1")
            execute("workspace", "set-layout", "bsp", check=False)
            execute("layout", "balance", check=False)
        if layout_mode(ctx, "P1") not in (None, "bsp"):
            ctx.focus("doc3")
            execute("workspace", "set-layout", "bsp", check=False)
    except SetupFailed as exc:
        return home_problems(ctx) + [f"repair: {exc}"]
    return home_problems(ctx)


def teardown(ctx):
    """Put the guest back as the run found it, and say what could not be."""
    problems = []
    if not rift_alive():
        if getattr(ctx, "rift_crashed", False) or ctx.desktops:
            print("  rift is down at teardown; starting it so the guest is left usable", flush=True)
        if not ensure_rift(ctx, "at teardown"):
            return ["rift is down and would not start"]
    cli("execute", "trace", "stop")
    problems += ctx.restore_config()
    if ctx.desktops:
        try:
            collapse_workspaces(ctx, "B1")
            if layout_mode(ctx, "B2") not in (None, "bsp"):
                if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B2"]:
                    ctx.switch_to("B2", check=False)
                execute("workspace", "set-layout", "bsp", check=False)
        except (SetupFailed, KeyError) as exc:
            problems.append(f"workspaces: {exc}")
    quit_apps(TEST_APPS)
    for k, v in ctx.start_config.items():
        try:
            if config_value(config_get(), k) != v:
                config_set(k, v)
        except SetupFailed as exc:
            problems.append(str(exc))
    if ctx.desktops:
        try:
            if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
                ctx.switch_to("B1", check=False)
        except (SetupFailed, KeyError) as exc:
            problems.append(f"desktops: {exc}")
        for role in ("B1", "B2", "P1"):
            mode = layout_mode(ctx, role)
            if mode not in (None, "bsp"):
                problems.append(f"{role} left in {mode}")
        n = len(query("workspaces", "--space-id", str(ctx.desktops["B1"])) or [])
        if n > 1:
            problems.append(f"B1 left with {n} workspaces")
    if any(d["space"] is None for d in ctx.read_displays().values()):
        problems.append("a display is still showing native fullscreen")
    cfg = config_get()
    for k, v in ctx.start_config.items():
        if config_value(cfg, k) != v:
            problems.append(f"{k} not restored: {json.dumps(config_value(cfg, k))}, wanted {json.dumps(v)}")
    for f in os.listdir("/tmp"):
        if f.startswith("fw-") and (f.endswith(".txt") or f.endswith(".pdf")):
            try:
                os.remove(os.path.join("/tmp", f))
            except OSError:
                pass
    b = ctx.roles.get("builtin")
    if b:
        c = centre(b["frame"])
        mtool("move", round(c[0]), round(c[1]))
    return problems


# -------------------------------------------------------------- scenarios

SCENARIOS = []


class Scenario:
    def __init__(self, name, group, covers, doc, expects, fn, needs_sa, own_traces, post):
        self.name, self.group, self.covers, self.doc = name, group, covers, doc
        self.expects, self.fn, self.needs_sa, self.own_traces = expects, fn, needs_sa, own_traces
        self.post = post


def scenario(name, group, covers, doc, expects=(), needs_sa=False, own_traces=False, post=None):
    """`post`, when given, runs once the scenario's recordings are read, for
    observations that need them (a gap measured between two events)."""
    def deco(fn):
        SCENARIOS.append(Scenario(name, group, list(covers), doc, list(expects), fn, needs_sa, own_traces, post))
        return fn
    return deco


def E(gid, entry, key, op, value, why):
    return (gid, entry, key, op, value, why)


def pointer():
    p = probe().get("pointer")
    return (round(p[0]), round(p[1])) if p else None


def glide_to(ctx, name, fx=0.5, fy=0.5, steps=8):
    target = ctx.point_in(name, fx, fy)
    here = pointer() or target
    ax("glide", here[0], here[1], target[0], target[1], steps)
    return target


def wait_ax(pred, timeout=6.0):
    """Poll the AX reading until `pred` holds: a sheet or a dialog appears a
    beat after its key, and acting before it is there tests nothing."""
    deadline = time.time() + timeout
    r = {}
    while time.time() < deadline:
        r = ax("focus") or {}
        if isinstance(r, dict) and pred(r):
            return r
        time.sleep(0.3)
    return None


def has_sheet(r):
    return any((w or {}).get("has_sheet") for w in [r.get("focused"), r.get("main")] + (r.get("windows") or []))


def has_dialog(r):
    for w in [r.get("focused"), r.get("element_window")] + (r.get("windows") or []):
        if w and (w.get("subrole") in ("AXDialog", "AXSystemDialog") or w.get("role") == "AXSheet"):
            return True
    return has_sheet(r)


# --- activation: what an app coming forward does to the pointer

@scenario("cmd-tab", "activation", ["FO-10"],
          "Cmd-Tab from TextEdit back to Safari with the pointer parked inside doc1.",
          [E("tab-front", "FO-10", "tab.front", "eq", "Safari", "cmd-tab brings the previous app forward"),
           E("tab-focus", "FO-10", "tab.rift_focus", "eq", "S1", "rift follows macOS's main window"),
           E("tab-warp", "FO-10", "tab.pointer", "eq", "centre:S1",
             "mouse_follows_focus warps on every main-window change, cmd-tab included")])
def s_cmd_tab(ctx):
    ctx.focus("S1")
    ctx.focus("doc1")
    start = ctx.park("doc1", 0.25, 0.3)
    ctx.step("tab", lambda: ax("cmdtab", 1), start)


@scenario("click-no-warp", "activation", ["FO-10"],
          "A click inside doc2 while Safari is in front: the click focuses, the pointer stays put.",
          [E("click-front", "FO-10", "click.front", "eq", "TextEdit", "the click brings TextEdit forward"),
           E("click-focus", "FO-10", "click.rift_focus", "eq", "doc2", "on the window clicked"),
           E("click-unmoved", "FO-10", "click.pointer", "eq", "unmoved",
             "a focus change within 500 ms of a click is the click's doing and does not warp"),
           E("click-nowarp", "FO-10", "click.warps", "empty", None, "no warp at all")])
def s_click_no_warp(ctx):
    ctx.focus("doc2")
    ctx.focus("S1")
    pt = ctx.point_in("doc2", 0.3, 0.35)
    ctx.step("click", lambda: ax("click", pt[0], pt[1]), pt, min_wait=1.3)


def click_grace_measured(ctx):
    """Whether the cmd-tab's warp came inside the click's 500 ms grace. Past
    it the warp happens whatever rift thinks of keys, and the scenario would
    pass while testing nothing; the gap is read from the trace, not assumed."""
    raw = ctx.raw.get("clickkey", {})
    ups = [e[0] for e in raw.get("events") or [] if e[1] == "MouseUp"]
    warps = [a[0] for a in raw.get("acts") or [] if a[1] == "warp"]
    if ups and warps and warps[0] >= ups[0]:
        gap = warps[0] - ups[0]
        raw["click_to_warp_s"] = round(gap, 3)
        ctx.note("clickkey.within_grace", gap < 0.5)
        if gap >= 0.5:
            ctx.vacuous = f"the warp came {gap:.2f}s after the click, outside the grace it is about"
    else:
        ctx.note("clickkey.within_grace", None)


@scenario("click-then-key", "activation", ["FO-10"],
          "A click into doc1 (Safari in front) and cmd-tab straight after: the keyboard made the change.",
          [E("key-front", "FO-10", "clickkey.front", "eq", "Safari", "cmd-tab went back to Safari"),
           E("key-focus", "FO-10", "clickkey.rift_focus", "eq", "S1", "on Safari's window"),
           E("key-warp", "FO-10", "clickkey.pointer", "eq", "centre:S1",
             "a key pressed after the click makes the focus change the keyboard's, and it warps"),
           E("key-grace", "FO-10", "clickkey.within_grace", "eq", True,
             "the change landed inside the click's grace, so the key is what made it warp")],
          post=click_grace_measured)
def s_click_then_key(ctx):
    ctx.focus("doc2")
    ctx.focus("S1")
    pt = ctx.point_in("doc1", 0.3, 0.35)
    ctx.step("clickkey", lambda: ax("clickcmdtab", pt[0], pt[1], 60), pt, min_wait=0.8)


@scenario("open-a", "activation", ["FO-10"],
          "`open -a Safari` while TextEdit is in front and the pointer is on the probe display.",
          [E("open-front", "FO-10", "open.front", "eq", "Safari", "the activation brings Safari forward"),
           E("open-focus", "FO-10", "open.rift_focus", "eq", "S1", "on its window"),
           E("open-warp", "FO-10", "open.pointer", "eq", "centre:S1", "an app raising itself is followed too")])
def s_open_a(ctx):
    ctx.focus("S1")
    ctx.focus("doc2")
    start = ctx.park("doc3", 0.3, 0.3)
    ctx.step("open", lambda: sh("open -a Safari"), start)


@scenario("dock-click", "activation", ["FO-11"],
          "Clicks on the Dock: another app's tile, the tile of the app in front, a folder stack.",
          [E("other-front", "FO-11", "other.front", "eq", "TextEdit", "the tile activates TextEdit"),
           E("other-warp", "FO-11", "other.pointer", "centre_of", "other.rift_focus",
             "a Dock click warps the pointer to the window it summons, the one click that does"),
           E("other-focus", "FO-11", "other.rift_focus", "eq", "doc2", "TextEdit's main window, the last used"),
           E("same-warp", "FO-11", "same.pointer", "eq", "centre:doc2",
             "clicking the tile of the app already in front warps on mouse-up"),
           E("folder-nowarp", "FO-11", "folder.stack_warps", "empty", None,
             "a folder stack does not warp (judged only when the click opened a stack: this guest's "
             "Downloads tile opens a Finder window, a focus change that warps like any Dock click)")],
          post=lambda ctx: dock_folder_post(ctx))
def s_dock_click(ctx):
    ctx.focus("doc2")
    ctx.focus("S1")
    tile = ctx.dock_tile("TextEdit")
    # Kept as traces: on the baseline build these two steps leave TextEdit's
    # key window (doc3, on the probe) and rift's focus (doc2) apart.
    ctx.step("other", lambda: ax("click", tile[0], tile[1]), tile, keep="dock-click")
    ctx.step("same", lambda: ax("click", tile[0], tile[1]), tile, min_wait=0.8, keep="dock-click")
    folder = ctx.dock_tile("Downloads")
    # An empty Downloads stack does not open as a stack: the click opens the
    # folder in a Finder window, a real focus change that warps like any
    # other Dock click (seen on the first baseline run). One file in it makes
    # the click show the stack, which is the case FO-11 is about.
    stack_file = f"{HOME}/Downloads/focus-warps-stack.txt"
    made = not os.path.exists(stack_file)
    if made:
        with open(stack_file, "w") as fh:
            fh.write("focus-warps: makes the Downloads stack open as a stack; removed after the run\n")
    try:
        ctx.step("folder", lambda: ax("click", folder[0], folder[1]), folder, min_wait=1.3)
    finally:
        ax("key", 53)
        time.sleep(0.5)
        if made:
            try:
                os.remove(stack_file)
            except OSError:
                pass
        if close_finder_windows(ctx):
            ctx.note("folder.opened_finder_window", True)


def dock_folder_post(ctx):
    """What the folder click opened decides what it can be judged on: a stack
    (Dock UI, no focus change) must not warp; a Finder window is a window
    the click summoned, and the warp to it is recorded, not judged."""
    opened = "finder-window" if ctx.observed.get("folder.opened_finder_window") else "stack"
    ctx.note("folder.opened", opened)
    ctx.note("folder.stack_warps", ctx.observed.get("folder.warps", []) if opened == "stack" else [])


@scenario("command-focus", "activation", ["FO-10"],
          "`window focus` onto doc1 with the pointer parked inside S1.",
          [E("cmd-focus", "FO-10", "command.rift_focus", "eq", "doc1", "the command focuses doc1"),
           E("cmd-ax", "FO-10", "command.ax_focus", "eq", "doc1", "and TextEdit agrees"),
           E("cmd-warp", "FO-10", "command.pointer", "eq", "centre:doc1", "rift's own focus changes warp")])
def s_command_focus(ctx):
    ctx.focus("S1")
    start = ctx.park("S1", 0.3, 0.6)
    ctx.step("command", lambda: ctx.focus("doc1", settle=False), start)


@scenario("mouse-follows-focus-off", "activation", ["FO-10"],
          "mouse_follows_focus = false: neither a command nor cmd-tab moves the pointer.",
          [E("off-cmd-focus", "FO-10", "command.rift_focus", "eq", "doc2", "focus still moves"),
           E("off-cmd-unmoved", "FO-10", "command.pointer", "eq", "unmoved", "but the pointer does not"),
           E("off-cmd-nowarp", "FO-10", "command.warps", "empty", None, "no warp"),
           E("off-tab-front", "FO-10", "tab.front", "eq", "Safari", "cmd-tab still switches"),
           E("off-tab-unmoved", "FO-10", "tab.pointer", "eq", "unmoved", "without moving the pointer")])
def s_mff_off(ctx):
    ctx.focus("S1")
    ctx.focus("doc1")
    ctx.set_config("settings.mouse_follows_focus", False)
    start = ctx.park("S1", 0.3, 0.6)
    ctx.step("command", lambda: ctx.focus("doc2", settle=False), start, min_wait=1.3)
    start = ctx.park("doc1", 0.3, 0.3)
    ctx.step("tab", lambda: ax("cmdtab", 1), start, min_wait=1.3)


@scenario("warp-blacklist", "activation", ["FO-12"],
          "mouse_follows_focus_blacklist lists Safari: no warp onto it after a command or cmd-tab; "
          "an unlisted app still warps; focus_display is not gated.",
          [E("bl-cmd-focus", "FO-12", "command.rift_focus", "eq", "S1", "the blacklist leaves focus alone"),
           E("bl-cmd-unmoved", "FO-12", "command.pointer", "eq", "unmoved", "and stops the warp after a command"),
           E("bl-cmd-nowarp", "FO-12", "command.warps", "empty", None, "no warp"),
           E("bl-move-unmoved", "FO-12", "move-node.pointer", "eq", "unmoved", "nor after move_node"),
           E("bl-move-nowarp", "FO-12", "move-node.warps", "empty", None, "no warp at all"),
           E("bl-unlisted", "FO-12", "unlisted.pointer", "eq", "centre:doc1", "an app not listed still warps"),
           E("bl-tab-front", "FO-12", "tab.front", "eq", "Safari", "cmd-tab reaches Safari"),
           E("bl-tab-unmoved", "FO-12", "tab.pointer", "eq", "unmoved", "without a warp onto it"),
           E("bl-display", "FO-12", "display.pointer_on", "eq", "builtin",
             "the warp of focus_display is deliberately not gated")])
def s_warp_blacklist(ctx):
    ctx.focus("doc1")
    ctx.set_config("settings.mouse_follows_focus_blacklist", ["pl.maketheweb.cleanshotx", "com.apple.Safari"])
    start = ctx.park("doc1", 0.3, 0.3)
    ctx.step("command", lambda: ctx.focus("S1", settle=False), start, min_wait=1.3)
    # The warp that follows a window moved in the tree is the other path the
    # blacklist has to stop; moved one way and back, so the tree is as it was.
    fr = ctx.frames()
    way = "left" if fr["S1"][0][0] > min(fr["doc1"][0][0], fr["doc2"][0][0]) else "right"
    back = {"left": "right", "right": "left"}[way]
    start = ctx.park("doc2", 0.3, 0.3)
    try:
        ctx.step("move-node", lambda: execute("layout", "move-node", way), start, min_wait=1.3)
    finally:
        ctx.focus("S1")
        execute("layout", "move-node", back, check=False)
        time.sleep(0.6)
    start = ctx.park("S1", 0.3, 0.6)
    ctx.step("unlisted", lambda: ctx.focus("doc1", settle=False), start)
    start = ctx.park("doc2", 0.3, 0.3)
    ctx.step("tab", lambda: ax("cmdtab", 1), start, min_wait=1.3)
    ctx.focus("doc3")
    start = ctx.park("doc3", 0.3, 0.3)
    ctx.step("display", lambda: execute("display", "focus", "--direction", "right"), start)


@scenario("mouse-hides-on-focus", "activation", ["FO-10"],
          "mouse_hides_on_focus = true: the warp still happens; the cursor reading is recorded, not judged.",
          [E("hide-warp", "FO-10", "command.pointer", "eq", "centre:doc1", "the warp is unaffected")])
def s_mouse_hides(ctx):
    ctx.focus("S1")
    ctx.set_config("settings.mouse_hides_on_focus", True)
    start = ctx.park("S1", 0.3, 0.6)
    try:
        ctx.step("command", lambda: ctx.focus("doc1", settle=False), start)
    finally:
        p = pointer()
        if p:
            mtool("move", p[0] + 1, p[1] + 1)


@scenario("move-mouse-to-display", "activation", ["inv:move-mouse-to-index"],
          "`display move-mouse-to-index` 1 then 0: rift's own warp between displays, to each display's "
          "centre. Indices count displays left to right (`screens_in_physical_order`), so 0 is the probe.",
          [E("mm-builtin", "inv:move-mouse-to-index", "to-1.at_display_centre", "eq", "builtin",
             "index 1 is the built-in, the second display from the left"),
           E("mm-probe", "inv:move-mouse-to-index", "to-0.at_display_centre", "eq", "probe",
             "index 0 the probe, the leftmost")])
def s_move_mouse(ctx):
    ctx.focus("doc1")
    start = ctx.park("doc1", 0.3, 0.3)
    ctx.step("to-1", lambda: execute("display", "move-mouse-to-index", 1), start)
    ctx.step("to-0", lambda: execute("display", "move-mouse-to-index", 0), pointer())


# --- displays: directional focus, focus_display, workspaces

@scenario("directional-focus", "displays", ["FO-17"],
          "`window focus left/right` on B1, then left off the display's edge with "
          "layout.move_across_displays off (the developer's) and on.",
          [E("dir-back", "FO-17", "left.rift_focus", "same_as", "info.leftmost", "left comes back"),
           E("dir-edge", "FO-17", "edge.rift_focus", "same_as", "info.leftmost",
             "with move_across_displays off, focus stops at the display's edge"),
           E("dir-edge-nowarp", "FO-17", "edge.warps", "empty", None, "and nothing moves"),
           E("dir-across", "FO-17", "across.rift_focus", "eq", "doc3",
             "with it on, focus carries on to the neighbouring display"),
           E("dir-across-warp", "FO-17", "across.pointer", "eq", "centre:doc3", "and the pointer follows")])
def s_directional(ctx):
    fr = ctx.frames()
    leftmost = min(("doc1", "doc2", "S1"), key=lambda n: (fr[n][0][0], fr[n][0][1]))
    ctx.note("info.leftmost", leftmost)
    ctx.note("info.order", leaf_names(ctx, "B1"))
    ctx.focus(leftmost)
    ctx.step("right", lambda: execute("window", "focus", "right"))
    ctx.step("left", lambda: execute("window", "focus", "left"))
    ctx.step("edge", lambda: execute("window", "focus", "left", check=False), pointer(), min_wait=1.0)
    ctx.set_config("settings.layout.move_across_displays", True)
    ctx.focus(leftmost)
    ctx.step("across", lambda: execute("window", "focus", "left"))


@scenario("next-prev", "displays", ["FO-17"],
          "`window next` three times and `window prev` once from doc1, the order recorded.",
          [E("np-stays", "FO-17", "next3.rift_focus", "in", ["doc1", "doc2", "S1"],
             "cycling stays among the desktop's windows")])
def s_next_prev(ctx):
    ctx.focus("doc1")
    ctx.note("info.order", leaf_names(ctx, "B1"))
    for i in (1, 2, 3):
        ctx.step(f"next{i}", lambda: execute("window", "next"))
    ctx.step("prev", lambda: execute("window", "prev"))


@scenario("display-focus", "displays", ["FO-13", "FO-16"],
          "`display focus` left onto the probe, right back, and up where there is no display.",
          [E("df-left-focus", "FO-13", "left.rift_focus", "eq", "doc3", "the probe's window gets focus"),
           E("df-left-ax", "FO-13", "left.ax_focus", "eq", "doc3", "real keyboard focus, not only rift's"),
           E("df-left-front", "FO-13", "left.front", "eq", "TextEdit", "the app comes forward"),
           E("df-left-ptr", "FO-13", "left.pointer_on", "eq", "probe", "and the cursor goes with it"),
           E("df-right-focus", "FO-13", "right.rift_focus", "eq", "doc1", "back on the last window used there"),
           E("df-right-ptr", "FO-13", "right.pointer", "eq", "centre:doc1", "with the cursor"),
           E("df-up", "FO-13", "up.pointer", "eq", "unmoved", "no display above: nothing moves")])
def s_display_focus(ctx):
    ctx.focus("doc1")
    start = ctx.park("doc1", 0.3, 0.3)
    ctx.step("left", lambda: execute("display", "focus", "--direction", "left"), start)
    ctx.step("right", lambda: execute("display", "focus", "--direction", "right"))
    ctx.step("up", lambda: execute("display", "focus", "--direction", "up", check=False), pointer(), min_wait=1.0)


def s1_window(ctx):
    r = ctx.registry["S1"]
    return {"id": {"pid": r["pid"], "idx": r["idx"]}, "window_server_id": r["wsid"]}


@scenario("display-focus-fullscreen", "displays", ["FO-13"],
          "S1 in native fullscreen on the built-in: `display focus right` from the probe lands on it, "
          "and `display focus left` from it measures from the display holding the menu bar.",
          [E("fs-into-front", "FO-13", "into.front", "eq", "Safari", "focusing onto a fullscreen display focuses its window"),
           E("fs-into-ax", "FO-13", "into.ax_focus", "eq", "S1", "the fullscreen window itself"),
           E("fs-into-ptr", "FO-13", "into.pointer_on", "eq", "builtin", "not only the pointer"),
           E("fs-out-focus", "FO-13", "out.rift_focus", "eq", "doc3", "left from the fullscreen display reaches the probe"),
           E("fs-out-ptr", "FO-13", "out.pointer_on", "eq", "probe", "with the cursor")])
def s_display_focus_fullscreen(ctx):
    import chaos
    ctx.focus("S1")
    try:
        if not chaos.fullscreen_key("Safari", True, window=s1_window(ctx)):
            raise SetupFailed("Safari would not go fullscreen")
        if not ctx.wait_for(lambda: ctx.read_displays()["builtin"]["space"] is None, 6):
            raise SetupFailed("the built-in never showed the fullscreen space")
        ctx.note("info.shown", ctx.shown())
        ctx.focus("doc3")
        start = ctx.park("doc3", 0.3, 0.3)
        ctx.step("into", lambda: execute("display", "focus", "--direction", "right"), start, timeout=5)
        ctx.step("out", lambda: execute("display", "focus", "--direction", "left"), pointer(), timeout=5)
    finally:
        chaos.fullscreen_key("Safari", False, window=s1_window(ctx))
        ctx.wait_for(lambda: ctx.read_displays()["builtin"]["space"] is not None, 8)
        ctx.tile("S1")


@scenario("workspaces", "displays", ["FO-05", "FO-07", "inv:auto_focus_blacklist"],
          "A second workspace on B1: send doc2 there (focus goes to the window used before it), switch, "
          "follow it back; then S1 there and Safari activated, without and with auto_focus_blacklist.",
          [E("ws-send", "FO-05", "send.rift_focus", "eq", "doc1",
             "sending the focused window away lands on the one used before it"),
           E("ws-send-ws", "FO-05", "send.ws", "eq", 0, "without following it"),
           E("ws-switch", "FO-07", "switch.rift_focus", "eq", "doc2", "arriving focuses the workspace's own window"),
           E("ws-switch-visible", "FO-07", "switch.focused_visible", "eq", True,
             "and that window is on screen, not still parked in the display's corner"),
           E("ws-follow", "FO-05", "follow.rift_focus", "eq", "doc2", "--follow goes with the window"),
           E("ws-follow-ws", "FO-05", "follow.ws", "eq", 0, "back on the first workspace"),
           E("ws-follow-warp", "FO-05", "follow.pointer", "eq", "centre:doc2", "the pointer too"),
           E("ws-activate", "inv:auto_focus_blacklist", "activate.ws", "eq", 1,
             "activating an app whose window is on another workspace switches to it"),
           E("ws-activate-focus", "inv:auto_focus_blacklist", "activate.rift_focus", "eq", "S1", "and focuses it"),
           E("ws-activate-visible", "inv:auto_focus_blacklist", "activate.focused_visible", "eq", True,
             "on screen"),
           E("ws-blacklisted", "inv:auto_focus_blacklist", "blacklisted.ws", "eq", 0,
             "an app in auto_focus_blacklist does not switch the workspace when it activates")])
def s_workspaces(ctx):
    b1 = str(ctx.desktops["B1"])
    ctx.focus("doc1")
    execute("workspace", "create")
    if not ctx.wait_for(lambda: len(query("workspaces", "--space-id", b1) or []) == 2, 4):
        raise SetupFailed("workspace create did not make a second workspace")
    try:
        ctx.focus("doc1")
        ctx.focus("doc2")
        start = ctx.park("S1", 0.3, 0.6)
        ctx.step("send", lambda: execute("workspace", "move-window", 1), start)
        ctx.note("send.ws", active_workspace(ctx))
        ctx.step("switch", lambda: execute("workspace", "switch", 1))
        ctx.note("switch.ws", active_workspace(ctx))
        if ctx.rift_focus() != "doc2":
            ctx.focus("doc2")
        ctx.step("follow", lambda: execute("workspace", "move-window", 0, "--follow"), pointer())
        ctx.note("follow.ws", active_workspace(ctx))
        ctx.focus("S1")
        execute("workspace", "move-window", 1)
        time.sleep(0.8)
        ctx.focus("doc1")
        start = ctx.park("doc1", 0.3, 0.3)
        ctx.step("activate", lambda: sh("open -a Safari"), start, timeout=5)
        ctx.note("activate.ws", active_workspace(ctx))
        execute("workspace", "switch", 0)
        time.sleep(0.6)
        ctx.focus("doc1")
        ctx.set_config("settings.auto_focus_blacklist", ["com.apple.Safari"])
        start = ctx.park("doc1", 0.3, 0.3)
        ctx.step("blacklisted", lambda: sh("open -a Safari"), start, min_wait=1.2, timeout=5)
        ctx.note("blacklisted.ws", active_workspace(ctx))
    finally:
        ctx.restore_config()
        for name in ("S1", "doc2"):
            ws = query("workspaces", "--space-id", b1) or []
            for w in ws:
                if w.get("index") == 1 and any((x.get("id") or {}).get("idx") == ctx.registry[name]["idx"]
                                               for x in w.get("windows") or []):
                    execute("workspace", "switch", 1, check=False)
                    time.sleep(0.6)
                    ctx.focus(name)
                    execute("workspace", "move-window", 0, "--follow", check=False)
                    time.sleep(0.8)
        execute("workspace", "switch", 0, check=False)
        time.sleep(0.5)
        collapse_workspaces(ctx, "B1")
        for name in ("doc1", "doc2", "S1"):
            ctx.tile(name)


# --- spaces: switches rift commands and macOS makes, and moves that follow

@scenario("switch-other-display-empty", "spaces", ["FO-02"],
          "Key window and pointer on the probe; `space switch-to` B2, the built-in's empty desktop.",
          [E("soe-shown", "FO-02", "away.shown", "eq", "builtin=B2,probe=P1", "the built-in switches"),
           E("soe-centre", "FO-02", "away.at_display_centre", "eq", "builtin",
             "an empty desktop: rift focuses the desktop and warps to the display's centre")])
def s_switch_other_empty(ctx):
    ctx.focus("doc3")
    start = ctx.park("doc3", 0.3, 0.3)
    try:
        ctx.step("away", lambda: execute("space", "switch-to", ctx.global_index("B2")), start, timeout=5)
        ctx.step("back", lambda: execute("space", "switch-to", ctx.global_index("B1")), pointer(), timeout=5)
    finally:
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)


@scenario("switch-other-display-window", "spaces", ["FO-02", "FO-04"], 
          "doc2 sent to B2 (not following); from the probe, `space switch-to` B2; then doc2 sent back "
          "to B1 with --follow.",
          [E("sow-shown", "FO-02", "away.shown", "eq", "builtin=B2,probe=P1", "the built-in switches"),
           E("sow-focus", "FO-02", "away.rift_focus", "eq", "doc2", "rift focuses the window last used there"),
           E("sow-warp", "FO-02", "away.pointer", "in", ["centre:doc2", "inside:doc2"],
             "and warps to it (on the baseline build, to the frame it had before the arrival's arrange: "
             "inside the window, off its centre)"),
           E("sow-back-shown", "FO-04", "follow-back.shown", "eq", "builtin=B1,probe=P1", "--follow goes with it"),
           E("sow-back-focus", "FO-04", "follow-back.rift_focus", "eq", "doc2",
             "the window sent is the one in front on arrival")],
          needs_sa=True)
def s_switch_other_window(ctx):
    try:
        ctx.send_to("doc2", "B2")
        ctx.focus("doc1")
        ctx.focus("doc3")
        start = ctx.park("doc3", 0.3, 0.3)
        ctx.step("away", lambda: execute("space", "switch-to", ctx.global_index("B2")), start, timeout=5)
        if ctx.rift_focus() != "doc2":
            ctx.focus("doc2")
        ctx.step("follow-back", lambda: execute("space", "move-window", ctx.global_index("B1"), "--follow"),
                 pointer(), timeout=6)
    finally:
        if ctx.where("doc2") != "B1":
            ctx.send_to("doc2", "B1", follow=True)
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)
        ctx.tile("doc2")


@scenario("switch-already-shown", "spaces", ["FO-03"],
          "From the probe, `space switch-to` B1, which the built-in is already showing.",
          [E("sas-focus", "FO-03", "arrive.rift_focus", "eq", "doc2", "it takes you there: the window last used"),
           E("sas-warp", "FO-03", "arrive.pointer", "eq", "centre:doc2", "and the pointer"),
           E("sas-shown", "FO-03", "arrive.shown", "eq", "builtin=B1,probe=P1", "nothing switches")])
def s_switch_already_shown(ctx):
    ctx.focus("doc2")
    ctx.focus("doc3")
    start = ctx.park("doc3", 0.3, 0.3)
    ctx.step("arrive", lambda: execute("space", "switch-to", ctx.global_index("B1")), start)


@scenario("switch-under-pointer", "spaces", ["FO-02"],
          "Pointer and key window on the built-in; `space switch-to` B2 and back: left to macOS.",
          [E("sup-shown", "FO-02", "away.shown", "eq", "builtin=B2,probe=P1", "the built-in switches"),
           E("sup-nowarp", "FO-02", "away.warps", "empty", None,
             "a switch under the pointer is left to macOS: rift does not warp"),
           E("sup-back", "FO-02", "back.shown", "eq", "builtin=B1,probe=P1", "and back")])
def s_switch_under_pointer(ctx):
    ctx.focus("doc1")
    start = ctx.park("doc1", 0.3, 0.3)
    try:
        ctx.step("away", lambda: execute("space", "switch-to", ctx.global_index("B2")), start,
                 min_wait=1.0, timeout=5)
        ctx.step("back", lambda: execute("space", "switch-to", ctx.global_index("B1")), pointer(),
                 min_wait=1.0, timeout=5)
    finally:
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)


@scenario("move-follow-same-display", "spaces", ["FO-04"],
          "`space move-window B2 --follow` with doc2, and back to B1 the same way.",
          [E("mfs-shown", "FO-04", "there.shown", "eq", "builtin=B2,probe=P1", "the display follows"),
           E("mfs-focus", "FO-04", "there.rift_focus", "eq", "doc2", "the window sent is in front on arrival"),
           E("mfs-warp", "FO-04", "there.pointer", "in", ["centre:doc2", "inside:doc2"],
             "with the pointer, inside it (off-centre on the baseline build: aimed before the arrange)"),
           E("mfs-back-focus", "FO-04", "back.rift_focus", "eq", "doc2", "and on the way back"),
           E("mfs-back-shown", "FO-04", "back.shown", "eq", "builtin=B1,probe=P1", "home again")],
          needs_sa=True)
def s_move_follow_same(ctx):
    ctx.focus("doc2")
    start = ctx.park("doc1", 0.3, 0.3)
    try:
        ctx.step("there", lambda: execute("space", "move-window", ctx.global_index("B2"), "--follow"),
                 start, timeout=6)
        if ctx.rift_focus() != "doc2":
            ctx.focus("doc2")
        ctx.step("back", lambda: execute("space", "move-window", ctx.global_index("B1"), "--follow"),
                 pointer(), timeout=6)
    finally:
        if ctx.where("doc2") != "B1":
            ctx.send_to("doc2", "B1", follow=True)
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)
        ctx.tile("doc2")


@scenario("move-follow-other-display", "spaces", ["FO-02", "FO-04"],
          "`space move-window B2 --follow` with doc3 from the probe (a space on the other display), "
          "and back to P1.",
          [E("mfo-shown", "FO-02", "there.shown", "eq", "builtin=B2,probe=P1", "the other display switches"),
           E("mfo-focus", "FO-04", "there.rift_focus", "eq", "doc3", "the window sent is in front"),
           E("mfo-warp", "FO-02", "there.pointer", "in", ["centre:doc3", "inside:doc3"],
             "and the pointer crosses to it (off-centre on the baseline build: aimed before the arrange)"),
           E("mfo-back-focus", "FO-04", "back.rift_focus", "eq", "doc3", "on the way back too"),
           E("mfo-back-ptr", "FO-02", "back.pointer_on", "eq", "probe", "the pointer comes back with it")],
          needs_sa=True)
def s_move_follow_other(ctx):
    ctx.focus("doc3")
    start = ctx.park("doc3", 0.3, 0.3)
    try:
        ctx.step("there", lambda: execute("space", "move-window", ctx.global_index("B2"), "--follow"),
                 start, timeout=6)
        if ctx.rift_focus() != "doc3":
            ctx.focus("doc3")
        ctx.step("back", lambda: execute("space", "move-window", ctx.global_index("P1"), "--follow"),
                 pointer(), timeout=6)
    finally:
        if ctx.where("doc3") != "P1":
            ctx.focus("doc3")
            execute("display", "move-window", "--direction", "left", check=False)
            if not ctx.wait_for(lambda: ctx.where("doc3") == "P1", 5):
                ctx.send_to("doc3", "P1")
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)
        ctx.tile("doc3")


@scenario("macos-switch", "spaces", ["FO-02"],
          "Ctrl-Right and Ctrl-Left posted as keys: macOS's own desktop switch on the built-in.",
          [E("mac-shown", "FO-02", "right.shown", "eq", "builtin=B2,probe=P1", "macOS switches the desktop"),
           E("mac-nowarp", "FO-02", "right.warps", "empty", None,
             "a switch on the display under the pointer is left to macOS"),
           E("mac-back", "FO-02", "left.shown", "eq", "builtin=B1,probe=P1", "and back")])
def s_macos_switch(ctx):
    ctx.focus("doc1")
    start = ctx.park("doc1", 0.3, 0.3)
    try:
        ctx.step("right", lambda: ax("key", 124, "ctrl"), start, min_wait=1.0, timeout=5)
        ctx.step("left", lambda: ax("key", 123, "ctrl"), pointer(), min_wait=1.0, timeout=5)
    finally:
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)


DOCK_TRIALS = 3
OPEN_TRIALS = 2
LAUNCH_TRIALS = 2


def _activation_expects():
    out = []
    for kind, n in (("dock", DOCK_TRIALS), ("open", OPEN_TRIALS), ("launch", LAUNCH_TRIALS)):
        for i in range(1, n + 1):
            t = f"{kind}{i}"
            out += [
                E(f"{t}-front", "FO-01", f"{t}.front", "eq", "Safari", "the activation stands"),
                E(f"{t}-focus", "FO-01", f"{t}.rift_focus", "eq", "S1",
                  "rift does not override it with the desktop's previous window"),
                E(f"{t}-noraise", "FO-01", f"{t}.raises", "lacks", ["doc1", "doc2"],
                  "B1's windows are not raised over the app just activated"),
                E(f"{t}-warp", "FO-10" if kind == "open" else "FO-11", f"{t}.pointer", "in",
                  ["centre:S1", "inside:S1"],
                  "the pointer goes to the window summoned (the first arrival on B2 lands off-centre on the "
                  "baseline build: the warp is aimed before S1 is arranged there)"),
            ]
            # A relaunched Safari puts its window back where macOS remembers
            # it, which is not rift's to guarantee; where it went is recorded.
            if kind != "launch":
                out.append(E(f"{t}-shown", "FO-01", f"{t}.shown", "eq", "builtin=B2,probe=P1",
                             "macOS switched to the app's desktop"))
    return out


@scenario("activation-across-desktops", "spaces", ["FO-01", "FO-11", "FO-10", "FO-09"],
          "S1 alone on B2, B1 shown with doc1 in front. Safari activated by its Dock tile (pointer on the "
          "Dock, outside the built-in), by `open -a` (pointer on the probe), and launched from its Dock tile "
          "after a quit, so that its window is one rift has not admitted when macOS switches the built-in "
          "to it. The race of FO-01; each trial is recorded as a trace.",
          _activation_expects(), needs_sa=True, own_traces=True)
def s_activation_across(ctx):
    try:
        ctx.send_to("S1", "B2")
        for kind, n in (("dock", DOCK_TRIALS), ("open", OPEN_TRIALS), ("launch", LAUNCH_TRIALS)):
            for i in range(1, n + 1):
                if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
                    ctx.switch_to("B1")
                ctx.focus("doc1")
                if kind == "dock":
                    tile = ctx.dock_tile("Safari")
                    ctx.step(f"dock{i}", lambda: ax("click", tile[0], tile[1]), tile, timeout=6,
                             keep="activation-dock")
                elif kind == "open":
                    start = ctx.park("doc3", 0.3, 0.3)
                    ctx.step(f"open{i}", lambda: sh("open -a Safari"), start, timeout=6, keep="activation-open")
                else:
                    # Safari quit with S1 on B2 reopens it there, as a window
                    # rift has never seen: the record arrives after macOS has
                    # already switched desktops, which is the race.
                    if ctx.record("S1")[1] is None:
                        ctx.note(f"launch{i}.skipped", "Safari came back from the last trial with no window")
                        continue
                    if ctx.where("S1") != "B2":
                        ctx.send_to("S1", "B2")
                        ctx.focus("doc1")
                    quit_apps(("Safari",))
                    ctx.adopt["S1"] = "Safari"
                    tile = ctx.dock_tile("Safari")
                    ctx.step(f"launch{i}", lambda: ax("click", tile[0], tile[1]), tile, min_wait=2.0,
                             timeout=10, keep="activation-launch")
                    ctx.note(f"launch{i}.s1_on", ctx.where("S1"))
    finally:
        ctx.adopt.pop("S1", None)
        if ctx.record("S1")[1] is None:
            found = wait_for_windows(ctx, "Safari", None, 1, timeout=15) if running("Safari") else []
            if not found:
                sh("open -a Safari")
                found = wait_for_windows(ctx, "Safari", None, 1, timeout=20)
            if found:
                register(ctx, "S1", found[0][2])
        if ctx.where("S1") not in ("B1", None):
            ctx.send_to("S1", "B1", follow=True)
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B1"]:
            ctx.switch_to("B1", check=False)
        ctx.tile("S1")


# --- lifecycle: windows closing, children, focus follows mouse

def open_preview(ctx, name):
    write_pdf(PDF)
    ctx.focus("doc1")
    sh(f"open -F -a Preview {PDF}")
    found = wait_for_windows(ctx, "Preview", None, 1, timeout=20)
    if not found:
        raise SetupFailed("Preview opened no window rift knows of")
    register(ctx, name, found[0][2])
    time.sleep(0.5)


def close_preview(ctx, name):
    quit_apps(("Preview",))
    ctx.registry.pop(name, None)


@scenario("close-last-window", "lifecycle", ["FO-08"],
          "Preview's only window (PV) closed with Cmd-W after doc1 was used: focus and the pointer "
          "go back to doc1.",
          [E("cl-front", "FO-08", "close.front", "eq", "TextEdit", "not left on an app with nothing to show"),
           E("cl-focus", "FO-08", "close.rift_focus", "eq", "doc1", "the most recent window still visible"),
           E("cl-notclosed", "FO-08", "close.rift_focus", "ne", "PV", "never the window that closed"),
           E("cl-warp", "FO-08", "close.pointer", "eq", "centre:doc1", "with mouse_follows_focus, the pointer too")])
def s_close_last(ctx):
    open_preview(ctx, "PV")
    try:
        ctx.focus("doc1")
        ctx.focus("PV")
        start = ctx.park("S1", 0.3, 0.6)
        ctx.step("close", lambda: ax("key", 13, "cmd"), start, min_wait=0.8, timeout=5)
    finally:
        close_preview(ctx, "PV")


@scenario("minimise-last-window", "lifecycle", ["FO-08"],
          "Preview's only window minimised with Cmd-M: rift hands nothing back.",
          [E("min-noraise", "FO-08", "minimise.raises", "empty", None, "minimising does not trigger the hand-back"),
           E("min-nowarp", "FO-08", "minimise.warps", "empty", None, "nor a warp")])
def s_minimise_last(ctx):
    open_preview(ctx, "PV")
    try:
        ctx.focus("doc1")
        ctx.focus("PV")
        start = ctx.park("S1", 0.3, 0.6)
        ctx.step("minimise", lambda: ax("key", 46, "cmd"), start, min_wait=1.3, timeout=5)
    finally:
        close_preview(ctx, "PV")


@scenario("close-one-of-two", "lifecycle", ["FO-08", "FO-10"],
          "A fourth TextEdit document (t1) closed while the app keeps others: left to macOS.",
          [E("c2-front", "FO-08", "close.front", "eq", "TextEdit", "the app keeps focus"),
           E("c2-focus", "FO-08", "close.rift_focus", "in", ["doc1", "doc2", "doc3"], "on one of its windows"),
           E("c2-noraise", "FO-08", "close.raises", "empty", None, "rift raises nothing: macOS's pick stands")])
def s_close_one_of_two(ctx):
    with open(DOC.format("t1"), "w") as fh:
        fh.write("focus-warps temporary\n")
    ctx.focus("doc1")
    sh(f"open -a TextEdit {DOC.format('t1')}")
    found = wait_for_windows(ctx, "TextEdit", ["fw-t1"], 1)
    if not found:
        raise SetupFailed("the temporary document never appeared")
    register(ctx, "t1", found[0][2])
    try:
        ctx.focus("doc2")
        ctx.focus("t1")
        start = ctx.park("S1", 0.3, 0.6)
        ctx.step("close", lambda: ax("key", 13, "cmd"), start, min_wait=0.8)
    finally:
        if ctx.record("t1")[1] is not None:
            ctx.focus("t1")
            ax("key", 13, "cmd")
            time.sleep(0.6)
        ctx.registry.pop("t1", None)


@scenario("close-in-stack", "lifecycle", ["FO-08"],
          "Three temporary documents stacked on B2 (stack layout); the middle one closed, then the last, "
          "then the only one left.",
          [E("cs-middle", "FO-08", "close-middle.became", "in", ["prev", "next"],
             "focus stays in the stack, on a neighbour of the closed window"),
           E("cs-middle-front", "FO-08", "close-middle.front", "eq", "TextEdit", "in the same app"),
           E("cs-last", "FO-08", "close-last.became", "eq", "remaining", "then on the one left"),
           E("cs-only-notclosed", "FO-08", "close-only.rift_focus", "notin", ["t1", "t2", "t3"],
             "never a closed window")])
def s_close_in_stack(ctx):
    names = ("t1", "t2", "t3")
    for n in names:
        with open(DOC.format(n), "w") as fh:
            fh.write(f"focus-warps {n}\n")
    ctx.focus("doc1")
    ctx.park("doc1", 0.3, 0.3)
    try:
        ctx.switch_to("B2")
        sh("open -a TextEdit " + " ".join(DOC.format(n) for n in names))
        found = wait_for_windows(ctx, "TextEdit", [f"fw-{n}" for n in names], 3)
        if len(found) < 3:
            raise SetupFailed("the stack's documents never appeared")
        for _, _, w in found:
            register(ctx, (w.get("title") or "")[3:5], w)
        for n in names:
            if ctx.where(n) != "B2":
                ctx.send_to(n, "B2")
            if not ctx.tile(n):
                raise SetupFailed(f"could not tile {n}")
        ctx.focus("t1")
        execute("workspace", "set-layout", "stack")
        time.sleep(0.8)
        order = [n for n in leaf_names(ctx, "B2") if n in names]
        ctx.note("stack.order", order)
        if len(order) != 3:
            raise SetupFailed(f"the stack holds {order}")
        mid = order[1]
        ctx.focus(mid)
        start = ctx.park(mid, 0.3, 0.3)
        ctx.step("close-middle", lambda: ax("key", 13, "cmd"), start, min_wait=0.8)
        got = ctx.observed.get("close-middle.rift_focus")
        ctx.note("close-middle.became", "prev" if got == order[0] else "next" if got == order[2] else f"elsewhere:{got}")
        left = [n for n in order if n != mid]
        ctx.focus(left[1])
        ctx.step("close-last", lambda: ax("key", 13, "cmd"), pointer(), min_wait=0.8)
        got = ctx.observed.get("close-last.rift_focus")
        ctx.note("close-last.became", "remaining" if got == left[0] else f"elsewhere:{got}")
        ctx.focus(left[0])
        ctx.step("close-only", lambda: ax("key", 13, "cmd"), pointer(), min_wait=1.0, timeout=5)
    finally:
        for n in names:
            if n in ctx.registry and ctx.record(n)[1] is not None:
                ctx.focus(n)
                ax("key", 13, "cmd")
                time.sleep(0.6)
            ctx.registry.pop(n, None)
        if ctx.read_displays()["builtin"]["space"] != ctx.desktops["B2"]:
            ctx.switch_to("B2", check=False)
        if layout_mode(ctx, "B2") not in (None, "bsp"):
            execute("workspace", "set-layout", "bsp", check=False)
        ctx.switch_to("B1", check=False)


@scenario("child-sheet", "lifecycle", ["FO-14"],
          "B1 in stack layout (doc1, doc2, S1 on one frame); the print sheet opened on the document "
          "that is not first in the stack; Escape; cmd-tab away and back.",
          [E("sh-focus", "FO-14", "sheet.rift_focus", "same_as", "stack.target",
             "focus inside a child is credited to its real parent, not to the first sibling"),
           E("sh-appeared", "FO-14", "sheet.appeared", "eq", True, "the sheet was there to be focused"),
           E("sh-dismissed", "FO-14", "dismissed.rift_focus", "same_as", "stack.target", "still after it closes"),
           E("sh-back", "FO-14", "back.rift_focus", "same_as", "stack.target",
             "and switching back raises the right document")])
def s_child_sheet(ctx):
    ctx.focus("doc1")
    try:
        execute("workspace", "set-layout", "stack")
        time.sleep(0.8)
        order = leaf_names(ctx, "B1")
        ctx.note("stack.order", order)
        docs = [n for n in order if n.startswith("doc")]
        if len(docs) != 2:
            raise SetupFailed(f"the stack holds {order}")
        target = docs[-1]
        ctx.note("stack.target", target)
        ctx.focus("S1")
        ctx.focus(target)
        ctx.step("sheet", lambda: ax("key", 35, "cmd"), None, min_wait=1.5, timeout=6)
        # A sheet on macOS's own terms, or the print panel as a window of its
        # own; either is a child window of the document, which is the case.
        r = wait_ax(has_dialog, 5)
        if not r:
            ctx.note("sheet.appeared", False)
            raise SetupFailed("the print panel never appeared")
        ctx.note("sheet.appeared", True)
        ctx.note("sheet.kind", "sheet" if has_sheet(r) else "window")
        ctx.step("dismissed", lambda: ax("key", 53), None, min_wait=1.0)
        ctx.step("away", lambda: ax("cmdtab", 1), None)
        ctx.step("back", lambda: ax("cmdtab", 1), None)
    finally:
        r = ax("focus") or {}
        if isinstance(r, dict) and has_dialog(r):
            ax("key", 53)
            time.sleep(0.5)
        ctx.focus("doc1")
        execute("workspace", "set-layout", "bsp", check=False)
        execute("layout", "balance", check=False)
        time.sleep(0.5)


@scenario("dialog-and-new-window", "lifecycle", ["FO-15", "FO-09"],
          "Safari's Open dialog (a window rift does not manage) opened and cancelled; then a fresh "
          "TextEdit document (N1) from Cmd-N, focused before rift has discovered it, with the pointer "
          "parked on the probe.",
          [E("dl-front", "FO-15", "dialog.front", "eq", "Safari", "the dialog belongs to Safari"),
           E("dl-appeared", "FO-15", "dialog.appeared", "eq", True, "the dialog was there"),
           E("dl-dismissed", "FO-15", "dismissed.rift_focus", "eq", "S1", "S1 again once it is gone"),
           E("nw-not-sibling", "FO-15", "new.rift_focus", "notin", ["doc1", "doc2", "doc3"],
             "focus on a window not yet admitted is never remapped onto a sibling"),
           E("nw-focus", "FO-15", "new.rift_focus", "eq", "N1", "the new document has focus once rift has it"),
           E("nw-warp", "FO-09", "new.pointer", "eq", "centre:N1",
             "a window focused before rift discovers it is warped to once it is known")])
def s_dialog_and_new(ctx):
    ctx.focus("doc1")
    ctx.focus("S1")
    try:
        ctx.step("dialog", lambda: ax("key", 31, "cmd"), None, min_wait=1.5, timeout=6)
        ctx.note("dialog.appeared", bool(wait_ax(has_dialog, 5)))
        ctx.step("dismissed", lambda: ax("key", 53), None, min_wait=1.0)
    finally:
        r = ax("focus") or {}
        if isinstance(r, dict) and has_dialog(r) and (r.get("front") or {}).get("name") == "Safari":
            ax("key", 53)
            time.sleep(0.5)
    ctx.focus("doc2")
    seq = []

    def new_doc():
        ax("key", 45, "cmd")
        deadline = time.time() + 1.5
        while time.time() < deadline:
            f = ctx.rift_focus()
            if not seq or seq[-1] != f:
                seq.append(f)
            time.sleep(0.05)

    start = ctx.park("doc3", 0.3, 0.3)
    ctx.adopt["N1"] = "TextEdit"
    try:
        ctx.step("new", new_doc, start, min_wait=0.5)
        ctx.note("new.seq", seq)
    finally:
        ctx.adopt.pop("N1", None)
        ctx.registry.pop("N1", None)
        homes = {ctx.key_of(n) for n, _ in HOME_PLACES}
        for k, (role, w) in ctx.windows_all().items():
            if w.get("app_name") == "TextEdit" and k not in homes:
                register(ctx, "untitled", w)
                ctx.focus("untitled")
                ax("key", 13, "cmd")
                time.sleep(0.6)
                ctx.registry.pop("untitled", None)


@scenario("focus-follows-mouse", "lifecycle", ["FO-10", "inv:focus_follows_mouse"],
          "focus_follows_mouse = true: the pointer glides over each tile and onto the probe; then over "
          "another tile while a sheet is open, while a context menu is open, and while Safari's Open "
          "dialog is up.",
          [E("ffm-doc2", "inv:focus_follows_mouse", "over-doc2.rift_focus", "eq", "doc2", "focus follows the pointer"),
           E("ffm-s1", "inv:focus_follows_mouse", "over-S1.front", "eq", "Safari", "into another app"),
           E("ffm-doc1", "inv:focus_follows_mouse", "over-doc1.rift_focus", "eq", "doc1", "and back"),
           E("ffm-doc3", "inv:focus_follows_mouse", "over-doc3.rift_focus", "eq", "doc3", "onto the other display"),
           E("ffm-sheet", "inv:focus_follows_mouse", "sheet-over-S1.front", "eq", "TextEdit",
             "it does not take focus from an open sheet"),
           E("ffm-menu", "inv:focus_follows_mouse", "menu-over-doc1.rift_focus", "eq", "doc2",
             "nor while a context menu is open"),
           E("ffm-after-menu", "inv:focus_follows_mouse", "after-menu.rift_focus", "eq", "doc1",
             "and resumes once it closes"),
           E("ffm-dialog", "inv:focus_follows_mouse", "dialog-over-doc2.front", "eq", "Safari",
             "nor from a dialog")])
def s_ffm(ctx):
    ctx.focus("doc1")
    ctx.set_config("settings.focus_follows_mouse", True)
    try:
        ctx.step("over-doc2", lambda: glide_to(ctx, "doc2"), None, min_wait=0.6)
        ctx.step("over-S1", lambda: glide_to(ctx, "S1"), None, min_wait=0.6)
        ctx.step("over-doc1", lambda: glide_to(ctx, "doc1"), None, min_wait=0.6)
        ctx.step("over-doc3", lambda: glide_to(ctx, "doc3"), None, min_wait=0.6)
        # A sheet open on doc1.
        glide_to(ctx, "doc1", 0.4, 0.4)
        ctx.focus("doc1")
        ax("key", 35, "cmd")
        if wait_ax(has_dialog, 5):
            ctx.note("sheet.appeared", True)
            ctx.step("sheet-over-S1", lambda: glide_to(ctx, "S1"), None, min_wait=1.0)
        else:
            ctx.note("sheet.appeared", False)
        glide_to(ctx, "doc1", 0.4, 0.4)
        ctx.focus("doc1")
        ax("key", 53)
        time.sleep(0.6)
        # A context menu open on doc2.
        glide_to(ctx, "doc2", 0.35, 0.35)
        time.sleep(0.6)
        pt = ctx.point_in("doc2", 0.35, 0.35)
        ax("rclick", pt[0], pt[1])
        time.sleep(0.8)
        ctx.step("menu-over-doc1", lambda: glide_to(ctx, "doc1"), None, min_wait=1.0)
        ax("key", 53)
        time.sleep(0.5)
        ctx.step("after-menu", lambda: glide_to(ctx, "doc1", 0.45, 0.45, steps=6), None, min_wait=0.6)
        # Safari's Open dialog.
        glide_to(ctx, "S1", 0.5, 0.6)
        ctx.focus("S1")
        ax("key", 31, "cmd")
        if wait_ax(has_dialog, 5):
            ctx.note("dialog.appeared", True)
            ctx.step("dialog-over-doc2", lambda: glide_to(ctx, "doc2"), None, min_wait=1.0)
        else:
            ctx.note("dialog.appeared", False)
    finally:
        ctx.restore_config()
        for _ in range(2):
            r = ax("focus") or {}
            if isinstance(r, dict) and (has_dialog(r) or has_sheet(r)):
                ax("key", 53)
                time.sleep(0.5)
        if running("Safari"):
            sh("open -a Safari")
            time.sleep(1.0)
            r = ax("focus") or {}
            if isinstance(r, dict) and has_dialog(r):
                ax("key", 53)
                time.sleep(0.5)


# ----------------------------------------------------------------- runner

class Skip(Exception):
    pass


class HomeLost(Exception):
    pass


def display_summary(ctx):
    return [{"role": r, "name": d.get("name"), "bounds": [round(v) for v in d["bounds"]],
             "frame": [round(v) for v in d["frame"]], "desktops": len(d.get("space_ids") or [])}
            for r, d in sorted(ctx.roles.items())]


def spec_for(ctx, sc, label, path):
    """What the trace replay harness should find in a kept trace: the acts a
    correct build makes in it, in this run's names and with the ids it can
    match against the trace's own records."""
    raw = ctx.raw.get(label, {})
    frames = raw.get("frames") or {}
    out = {k[len(label) + 1:]: v for k, v in ctx.observed.items() if k.startswith(label + ".")}
    expected = []
    # The window a correct build lands on: the one the app itself made key,
    # which for the activation trials is S1.
    key = (out.get("ax_focus") or "").split("+", 1)[0]
    target = key if key in frames else ("S1" if sc.name == "activation-across-desktops" else None)
    if target and target in frames:
        r = ctx.registry.get(target) or {}
        expected.append({"kind": "warp", "near": [round(c, 1) for c in centre(frames[target])], "tolerance_px": 4,
                         "must": True, "window": {"pid": r.get("pid"), "idx": r.get("idx")},
                         "why": f"FO-10/FO-11: the pointer goes to {target}, the window the app has key"})
        expected.append({"kind": "focus", "window": {"pid": r.get("pid"), "idx": r.get("idx")}, "must": True,
                         "why": f"FO-16: rift's focused window is {target}, the app's own key window"})
    if sc.name == "activation-across-desktops":
        for name in ("doc1", "doc2"):
            r = ctx.registry.get(name)
            if r:
                expected.append({"kind": "raise", "window": {"pid": r["pid"], "idx": r["idx"]}, "must": False,
                                 "why": f"FO-01: {name}, B1's window, is not raised over the app just activated"})
    return {
        "harness": "focus-warps", "scenario": sc.name, "step": label, "trace": os.path.basename(path),
        "catalogue": sc.covers, "rift_version": ctx.version,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "displays": display_summary(ctx),
        "flow": sc.doc, "desktops": ctx.desktops,
        "windows": {n: dict(r) for n, r in ctx.registry.items()},
        "outcome": out,
        "expected_acts": expected,
        "recorded_acts": raw.get("acts", []),
        "recorded_events": raw.get("events", []),
        "note": "Act lines are replay-inert; these are for a golden trajectory to assert on, up to the "
                "trace's divergence point.",
    }


def run_scenario(ctx, sc, inject=None):
    ctx.reset_scenario(sc)
    t = time.time()
    status, reason = "ok", ""
    print(f"--- {sc.name} [{', '.join(sc.covers)}]: {sc.doc}", flush=True)
    try:
        if not rift_alive():
            ctx.rift_crashed = True
            tail = sh("grep -m1 -E 'panicked' /tmp/rift.err 2>/dev/null | tail -1")
            raise HomeLost(f"rift stopped answering before this scenario: {tail[:240] or 'no panic in /tmp/rift.err'}")
        if sc.needs_sa and not ctx.sa_ok:
            raise Skip("the scripting addition is not loaded")
        probs = home_problems(ctx)
        if probs:
            print(f"    home: {'; '.join(probs)}; repairing", flush=True)
            probs = restore_home(ctx)
            if probs:
                raise HomeLost("; ".join(probs))
        if inject:
            inject(ctx)
        sc.fn(ctx)
    except Skip as exc:
        status, reason = "skip", str(exc)
    except HomeLost as exc:
        status, reason = "error", f"home lost: {exc}"
        ctx.home_lost = True
    except SetupFailed as exc:
        status, reason = "error", str(exc)
    except Exception as exc:  # a harness bug must not take the restore down with it
        import traceback
        status, reason = "error", f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        cli("execute", "trace", "stop")
        try:
            ctx.attribute_acts()
            if sc.post and status == "ok":
                sc.post(ctx)
        except Exception as exc:
            print(f"    (could not read the acts: {exc})", flush=True)
        for p in ctx.restore_config():
            print(f"    RESTORE: {p}", flush=True)
    if status == "ok" and ctx.vacuous:
        status, reason = "error", f"vacuous: {ctx.vacuous}"
    verdicts = evaluate(sc.expects + agreement_expects(ctx.observed), ctx.observed) if status == "ok" else []
    raw = {}
    for label, r in ctx.raw.items():
        # What is kept to explain a finding: where the pointer was, what the
        # app said, the frames, and rift's acts and events with their times.
        # The AX window list is dropped; it is long and the readings above
        # already name the windows that matter.
        raw[label] = {k: v for k, v in r.items() if k not in ("ctxframes",)}
        if isinstance(raw[label].get("ax"), dict):
            raw[label]["ax"] = {k: v for k, v in raw[label]["ax"].items() if k != "windows"}
    result = {"covers": sc.covers, "doc": sc.doc, "status": status, "reason": reason,
              "observed": ctx.observed, "guarantees": verdicts, "seconds": round(time.time() - t, 1),
              "raw": raw}
    labels = []
    for k in ctx.observed:
        lab = k.split(".", 1)[0]
        if lab not in labels:
            labels.append(lab)
    for lab in labels:
        vals = {k.split(".", 1)[1]: v for k, v in ctx.observed.items() if k.split(".", 1)[0] == lab}
        shown = " ".join(f"{k}={json.dumps(v)}" for k, v in vals.items()
                         if k not in ("cursor_visible", "decisions", "ax_element"))
        print(f"    {lab}: {shown}", flush=True)
    for v in verdicts:
        if not v["holds"]:
            print(f"    FAILS {v['entry']} {v['id']}: {v['key']} {v['op']} {json.dumps(v['value'])}, "
                  f"got {json.dumps(v['got'])} -- {v['why']}", flush=True)
    held = sum(1 for v in verdicts if v["holds"])
    print(f"    {status}{': ' + reason if reason else ''} ({held}/{len(verdicts)} guarantees hold, "
          f"{result['seconds']}s)", flush=True)
    if ctx.mode == "baseline" and status == "ok":
        keepdir = f"{OUT}/keep"
        os.makedirs(keepdir, exist_ok=True)
        for tr, _ in ctx.traces:
            label = os.path.basename(tr.path)[len(sc.name) + 1:-len(".trace")]
            dest = f"{keepdir}/{sc.name}-{label}.trace"
            try:
                with open(tr.path, "rb") as src, open(dest, "wb") as out:
                    out.write(src.read())
                with open(dest[:-len(".trace")] + ".spec.json", "w") as fh:
                    json.dump(spec_for(ctx, sc, label, dest), fh, indent=1)
            except OSError as exc:
                print(f"    (could not keep {tr.path}: {exc})", flush=True)
    return result


def agreement_expects(observed):
    """One guarantee per step, beyond what the scenario declares: rift's
    focused window is the window the app itself has key, whenever the app's
    key window is one of the run's. The first baseline run found them apart
    after a Dock click on TextEdit, whose documents sit on both displays: the
    app had doc3 key on the probe while rift focused doc2 and warped to it --
    FO-16's "focused-window commands are one click behind"."""
    steps = sorted({k[:-len(".agrees")] for k in observed if k.endswith(".agrees")})
    return [E(f"{s}-agrees", "FO-16", f"{s}.agrees", "in", [True, None],
              "rift's focused window is the one the app itself has key") for s in steps]


def harness_rev():
    """A short hash of the harness's own files, so a comparison can tell a
    reading the baseline never took from one rift stopped giving."""
    import hashlib
    h = hashlib.sha256()
    for f in ("run.py", "fw-ax.js", "fw-probe.m"):
        p = os.path.join(HDIR, f) if f != "run.py" else os.path.abspath(__file__)
        try:
            h.update(open(p, "rb").read())
        except OSError:
            pass
    return h.hexdigest()[:12]


def ensure_fw_probe():
    import hashlib
    src = os.path.join(HDIR, "fw-probe.m")
    stamp = FW_PROBE + ".src-sha"
    digest = hashlib.sha256(open(src, "rb").read()).hexdigest()
    if os.path.exists(FW_PROBE) and os.path.exists(stamp) and open(stamp).read().strip() == digest:
        return
    out = sh(f"clang -fobjc-arc -framework AppKit -o '{FW_PROBE}.new' '{src}' && "
             f"mv '{FW_PROBE}.new' '{FW_PROBE}' && echo built", timeout=180)
    if "built" not in out:
        raise SetupFailed(f"could not build fw-probe: {out[:300]}")
    with open(stamp, "w") as fh:
        fh.write(digest)


def guest_run(mode, groups, only, against, inject_selftest=False):
    ensure_fw_probe()
    version = sh(f"{BIN}/rift --version") or "rift ?"
    print(f"focus-warps: {version} ({mode}, {', '.join(groups)})", flush=True)
    print(f"  rift-cli: {sh(CLI + ' --version')}; guest macOS {sh('sw_vers -productVersion')}", flush=True)
    ctx = Ctx(mode)
    ctx.version = version
    ctx.home_lost = False
    ctx.rift_crashed = False
    sa = sh(f"{BIN}/rift sa status", timeout=20)
    ctx.sa_ok = "loaded and healthy" in sa
    print(f"  scripting addition: {sa.splitlines()[0] if sa else 'no answer'}", flush=True)
    print(f"  rift answering: {rift_alive()}; displays (window server): {display_count()}", flush=True)
    budget = float(os.environ.get("FW_BUDGET", "420"))
    records, teardown_problems, setup_error, selftest_status = {}, [], None, None
    t0 = time.time()
    try:
        establish_home(ctx)
        ids = ", ".join("%s=%s:%s" % (n, r["pid"], r["idx"]) for n, r in ctx.registry.items())
        print(f"  home: B1={ctx.desktops['B1']} B2={ctx.desktops['B2']} P1={ctx.desktops['P1']}; {ids}; "
              f"B1 order {leaf_names(ctx, 'B1')} ({round(time.time() - t0)}s)", flush=True)
        for note in ctx.notes:
            print(f"  residue: {note}", flush=True)
        if inject_selftest:
            selftest_status = selftest_live(ctx, against)
            groups = []
        for group in groups:
            scen = {}
            for sc in [s for s in SCENARIOS if s.group == group and (not only or s.name in only)]:
                if ctx.home_lost:
                    scen[sc.name] = {"covers": sc.covers, "status": "error", "reason": "not run: home lost earlier"}
                    continue
                if time.time() - t0 > budget:
                    scen[sc.name] = {"covers": sc.covers, "status": "budget",
                                     "reason": f"not run: the {budget:.0f}s budget was spent"}
                    print(f"--- {sc.name}: not run, budget spent", flush=True)
                    continue
                scen[sc.name] = run_scenario(ctx, sc)
            records[group] = scen
            # The activation group ends by proving, live, that its check can
            # fail: the same sitting, the same home, one fault injected.
            if group == "activation" and mode in ("baseline", "check") and not only \
                    and not ctx.home_lost and time.time() - t0 < budget + 60 \
                    and (scen.get("cmd-tab") or {}).get("status") == "ok":
                base = None
                if mode == "baseline":
                    base = {"displays": display_summary(ctx), "harness_rev": harness_rev(),
                            "scenarios": {"cmd-tab": scen["cmd-tab"]}}
                proof_status = selftest_live(ctx, against, clean=scen["cmd-tab"], base=base)
                if proof_status != 0:
                    setup_error = "the live proof that the check can fail did not hold"
    except SetupFailed as exc:
        setup_error = str(exc)
        print(f"  SETUP FAILED: {exc}", flush=True)
    finally:
        teardown_problems = teardown(ctx)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ok = True
    for group, scen in records.items():
        run = {"harness": "focus-warps", "harness_rev": harness_rev(), "group": group, "mode": mode,
               "rift_version": version,
               "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "recorded_unix": time.time(),
               "displays": display_summary(ctx), "desktops": ctx.desktops, "notes": ctx.notes,
               "only": only or None, "scenarios": scen,
               "live_proof": getattr(ctx, "proofs", None) if group == "activation" else None}
        os.makedirs(f"{OUT}/runs", exist_ok=True)
        path = f"{OUT}/runs/{mode}-{group}-{stamp}.json"
        with open(path, "w") as fh:
            json.dump(run, fh, indent=1, sort_keys=True)
        print(f"  wrote {path}", flush=True)
        failing = [(n, v) for n, s in scen.items() for v in s.get("guarantees") or [] if not v["holds"]]
        if mode == "baseline":
            vdir = f"{OUT}/baseline/{version.replace('rift ', '')}"
            os.makedirs(vdir, exist_ok=True)
            bpath = f"{vdir}/{group}.json"
            # A run of named scenarios re-records those and keeps the rest of
            # the group's baseline from the same build.
            if only and os.path.exists(bpath):
                try:
                    prev = json.load(open(bpath))
                except ValueError:
                    prev = None
                if prev and prev.get("rift_version") == version:
                    merged = dict(prev.get("scenarios") or {})
                    merged.update(scen)
                    run = dict(run, scenarios=merged, only=None,
                               merged=sorted(set(prev.get("merged") or []) | set(scen)),
                               live_proof=prev.get("live_proof") if run.get("live_proof") is None
                               else run.get("live_proof"))
            with open(bpath, "w") as fh:
                json.dump(run, fh, indent=1, sort_keys=True)
            print(f"  baseline {bpath}" + (f" (re-recorded: {', '.join(sorted(scen))})" if only else ""),
                  flush=True)
            if failing:
                print(f"  GUARANTEES FAILING ON THIS BUILD ({len(failing)}), recorded as known failures:", flush=True)
                for n, v in failing:
                    print(f"    {n}: {v['entry']} {v['id']}: {v['key']} {v['op']} {json.dumps(v['value'])}, "
                          f"got {json.dumps(v['got'])}", flush=True)
            errors = [n for n, s in scen.items() if s.get("status") == "error"]
            if errors:
                print(f"  SCENARIOS THAT COULD NOT RUN: {', '.join(errors)}", flush=True)
                ok = False
        elif mode == "check":
            base = newest_baseline(group, against)
            if base is None:
                print(f"  no baseline for {group} in {BASELINES}", flush=True)
                ok = False
                continue
            print(f"focus-warps check, group {group}: {version} against {base.get('rift_version')} "
                  f"({base.get('recorded_at')})", flush=True)
            ok = report(compare(base, run)) and ok
    if setup_error:
        ok = False
    if teardown_problems:
        print("  RESTORE FAILED: " + "; ".join(teardown_problems), flush=True)
        return 3
    print(f"  restored; {round(time.time() - t0)}s in all", flush=True)
    if inject_selftest:
        return 1 if selftest_status is None else selftest_status
    return 0 if ok else 1


# --------------------------------------------------------------- selftest

def wrong_value(op, value):
    """A value that breaks a guarantee of this op."""
    if op == "eq":
        if isinstance(value, bool):
            return not value
        if isinstance(value, int):
            return value + 1
        return "WRONG"
    if op == "ne":
        return value
    if op == "notin":
        return value[0]
    if op == "empty":
        return ["WRONG"]
    if op == "has":
        return []
    if op == "lacks":
        return list(value) if isinstance(value, list) else [value]
    return "WRONG"


def satisfying_observation(sc):
    """An observation meeting every one of a scenario's guarantees, for the
    selftest when no baseline has been recorded yet."""
    obs = {}
    for _ in range(3):
        for gid, entry, key, op, value, why in sc.expects:
            if op == "eq":
                obs[key] = value
            elif op == "in":
                obs[key] = value[0]
            elif op == "notin" or op == "ne":
                obs[key] = "something-else"
            elif op in ("empty", "lacks"):
                obs[key] = []
            elif op == "has":
                obs[key] = [value]
            elif op == "prefix":
                obs[key] = value
            elif op == "centre_of":
                obs.setdefault(value, "S1")
                obs[key] = "centre:" + str(obs[value])
            elif op == "same_as":
                obs.setdefault(value, "doc2")
                obs[key] = obs[value]
    return obs


def selftest_offline():
    """The judging code can fail: every op fails where it should, every
    scenario's guarantees fail on nothing observed, a wrong observation
    breaks the guarantee that guards it, and compare() turns each kind of
    difference into the finding it promises."""
    failures = []

    def expect(cond, what):
        print(f"  {'ok  ' if cond else 'FAIL'} {what}")
        if not cond:
            failures.append(what)

    obs = {"a": "Safari", "p": "centre:S1", "f": "S1", "w": [], "r": ["doc1"], "x": "doc2", "y": "doc2", "n": 0}
    cases = [("eq", "a", "Safari", True), ("eq", "a", "TextEdit", False), ("ne", "a", "TextEdit", True),
             ("ne", "a", "Safari", False), ("in", "f", ["S1", "doc1"], True), ("in", "f", ["doc1"], False),
             ("notin", "f", ["doc1"], True), ("notin", "f", ["S1"], False), ("centre_of", "p", "f", True),
             ("centre_of", "p", "x", False), ("empty", "w", None, True), ("empty", "r", None, False),
             ("lacks", "r", ["doc2"], True), ("lacks", "r", ["doc1", "doc2"], False), ("has", "r", "doc1", True),
             ("has", "w", "doc1", False), ("same_as", "x", "y", True), ("same_as", "x", "f", False),
             ("prefix", "p", "centre:", True), ("prefix", "p", "inside:", False), ("eq", "n", 0, True),
             ("eq", "missing", None, False), ("empty", "missing", None, False), ("bogus-op", "a", "Safari", False)]
    for op, key, value, want in cases:
        got = evaluate([E("t", "T", key, op, value, "")], obs)[0]["holds"]
        expect(got == want, f"op {op} on {key} against {json.dumps(value)} {'holds' if want else 'fails'}")
    for sc in SCENARIOS:
        v = evaluate(sc.expects, {})
        expect(bool(v) and not any(x["holds"] for x in v), f"{sc.name}: every guarantee fails with nothing observed")

    for group in GROUPS:
        base = newest_baseline(group)
        source = "baseline"
        if base is None:
            source = "synthetic"
            base = {"displays": [{"role": "builtin", "bounds": [0, 0, 2147, 1168]}],
                    "scenarios": {}}
            for sc in SCENARIOS:
                if sc.group == group:
                    o = satisfying_observation(sc)
                    base["scenarios"][sc.name] = {"status": "ok", "observed": o,
                                                  "guarantees": evaluate(sc.expects, o)}
        print(f"  [{group}: against the {source} run]")
        expect(not [f for f in compare(base, base) if f[0] in ("FAIL", "REVIEW")],
               f"{group}: a run compared with itself has no findings")
        by_name = {s.name: s for s in SCENARIOS}
        tried = 0
        for name, s in base["scenarios"].items():
            if s.get("status") != "ok" or name not in by_name:
                continue
            held = [g for g in s.get("guarantees") or [] if g["holds"]]
            if not held:
                continue
            g = held[0]
            mutated = json.loads(json.dumps(base))
            m = mutated["scenarios"][name]
            m["observed"][g["key"]] = wrong_value(g["op"], g["value"])
            m["guarantees"] = evaluate(by_name[name].expects, m["observed"])
            broke = [x for x in m["guarantees"] if x["id"] == g["id"] and not x["holds"]]
            expect(bool(broke), f"{name}: a wrong {g['key']} breaks guarantee {g['id']}")
            f = compare(base, mutated)
            expect(any(x[0] == "FAIL" and x[1] == name and "regressed" in x[2] and g["id"] in x[2] for x in f),
                   f"{name}: --check reports it as a regression")
            tried += 1
            if tried >= 3:
                break
        expect(tried > 0 or source == "synthetic", f"{group}: at least one held guarantee to break")
        name = next(iter(base["scenarios"]), None)
        if name:
            gone = json.loads(json.dumps(base))
            del gone["scenarios"][name]
            expect(any(x[0] == "FAIL" and x[1] == name for x in compare(base, gone)),
                   f"{group}: a scenario that did not run fails the check")
            err = json.loads(json.dumps(base))
            err["scenarios"][name] = {"status": "error", "reason": "selftest"}
            expect(base["scenarios"][name].get("status") != "ok" or
                   any(x[0] == "FAIL" and x[1] == name for x in compare(base, err)),
                   f"{group}: a scenario that errored fails the check")
            changed = json.loads(json.dumps(base))
            o = changed["scenarios"][name].setdefault("observed", {})
            o["selftest.unguarded"] = "changed"
            expect(any(x[0] == "REVIEW" and x[1] == name for x in compare(base, changed)),
                   f"{group}: an unguarded difference is a change to review")
        other = json.loads(json.dumps(base))
        for d in other.get("displays") or []:
            d["bounds"] = [0, 0, 1216, 800]
        expect(compare(base, other)[0][0] == "FAIL" if base.get("displays") else True,
               f"{group}: runs on different displays are refused")
    print(f"focus-warps selftest: {len(failures)} failure(s)")
    return 0 if not failures else 1


def selftest_live(ctx, against, clean=None, base=None):
    """Inject a fault live and watch the harness catch it: cmd-tab with
    mouse_follows_focus turned off underneath the scenario, whose guarantees
    demand the warp. Then the same scenario clean, which must pass, so the
    failure is the fault's and not the harness's. `clean` and `base` are a
    run of cmd-tab already made in this sitting and the baseline to judge
    against, when the proof follows a group run."""
    sc = next(s for s in SCENARIOS if s.name == "cmd-tab")
    proofs = []
    if clean is None:
        clean = run_scenario(ctx, sc)
    proofs.append(("the clean run holds every guarantee",
                   clean.get("status") == "ok" and all(v["holds"] for v in clean.get("guarantees") or [])))

    def fault(c):
        c.set_config("settings.mouse_follows_focus", False)

    print("  [live proof: cmd-tab again, with mouse_follows_focus off underneath it]", flush=True)
    faulty = run_scenario(ctx, sc, inject=fault)
    broken = {v["id"] for v in faulty.get("guarantees") or [] if not v["holds"]}
    proofs.append(("the injected fault breaks the warp guarantee", "tab-warp" in broken))
    base = base or newest_baseline("activation", against)
    if base and "cmd-tab" in (base.get("scenarios") or {}):
        b = {"displays": base["displays"], "harness_rev": base.get("harness_rev"),
             "scenarios": {"cmd-tab": base["scenarios"]["cmd-tab"]}}
        f = compare(b, {"displays": display_summary(ctx), "harness_rev": harness_rev(),
                        "scenarios": {"cmd-tab": faulty}})
        print("  [what --check says of the faulted run; the regression below is the proof, not a finding]",
              flush=True)
        report(f)
        proofs.append(("--check against the baseline reports the fault as a regression",
                       any(x[0] == "FAIL" and "tab-warp" in x[2] for x in f)))
        f2 = compare(b, {"displays": display_summary(ctx), "harness_rev": harness_rev(),
                         "scenarios": {"cmd-tab": clean}})
        proofs.append(("--check against the baseline passes the clean run", not any(x[0] == "FAIL" for x in f2)))
    else:
        print("  (no activation baseline yet: the comparison half of the proof is skipped)")
    for what, ok in proofs:
        print(f"  {'ok  ' if ok else 'FAIL'} {what}", flush=True)
    ctx.proofs = [{"what": w, "ok": ok} for w, ok in proofs]
    return 0 if all(ok for _, ok in proofs) else 1


# ------------------------------------------------------------------- main

def main():
    argv = sys.argv[1:]

    def opt(name):
        if name in argv:
            i = argv.index(name)
            return argv[i + 1] if i + 1 < len(argv) else None
        return None

    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if argv[0] == "fetch":
        return fetch()
    if argv[0] == "list":
        for g in GROUPS:
            print(g)
            for s in SCENARIOS:
                if s.group == g:
                    print(f"  {s.name:<30} {', '.join(s.covers):<28} {len(s.expects):>2} guarantees")
        return 0
    if "--check-file" in argv:
        return check_file(opt("--check-file"), opt("--against"))
    if "--selftest" in argv and "--live" not in argv:
        return selftest_offline()
    only = [s for s in (opt("--only") or "").split(",") if s]
    unknown = [s for s in only if s not in {x.name for x in SCENARIOS}]
    if unknown:
        print(f"unknown scenario(s): {', '.join(unknown)} (see `run.py list`)")
        return 2
    group = opt("--group")
    if group:
        groups = GROUPS if group == "all" else group.split(",")
    elif only:
        groups = [g for g in GROUPS if any(s.group == g and s.name in only for s in SCENARIOS)]
    else:
        groups = []
    if any(g not in GROUPS for g in groups):
        print(f"groups are {', '.join(GROUPS)}")
        return 2
    if not IN_GUEST:
        print("focus-warps drives the guest; run it through vm-exec:\n"
              "  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/focus-warps harness/focus-warps/run.py "
              + " ".join(argv))
        return 2
    if "--selftest" in argv:
        return guest_run("selftest", ["activation"], ["cmd-tab"], opt("--against"), inject_selftest=True)
    mode = "baseline" if "--baseline" in argv else "check" if "--check" in argv else None
    if mode is None or not groups:
        print("usage: run.py --baseline|--check --group activation|displays|spaces|lifecycle [--only a,b]")
        return 2
    return guest_run(mode, groups, only, opt("--against"))


if __name__ == "__main__":
    sys.exit(main())
