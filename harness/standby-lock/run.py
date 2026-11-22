#!/usr/bin/env python3
"""standby-lock: the upstream issue-633 cycle, and the lock, standby and wake
cases around it.

The fork keeps its own display restoration through the upstream sync and
reverses that decision only if upstream lands a fix that survives "a display
returning on a new desktop" (docs/upstream-sync.md). Upstream issue 633 is the
test named for it: an external monitor goes to standby behind the lock screen,
macOS reports it removed, it comes back on a new desktop id, and the windows
stay on the built-in display. This harness drives that cycle in the VM guest as
far as the guest allows; HARDWARE.md defines the rest for real hardware.

Host side, which drives the guest through scripts/vm-exec and keeps baselines:

  harness/standby-lock/run.py --list
  harness/standby-lock/run.py --probe                  read-only, no VM lock
  harness/standby-lock/run.py --baseline [SCENARIO ...]
  harness/standby-lock/run.py --check [SCENARIO ...]
  harness/standby-lock/run.py --selftest               offline: the checks fail when they should
  harness/standby-lock/run.py --selftest --live        and the negative control, in the guest
  harness/standby-lock/run.py --real-lock --baseline   adds the real-lock scenarios (needs the
                                                       guest password: see README.md)

Guest side, which vm-exec runs and which refuses to run anywhere else:

  run.py --guest run [SCENARIO ...]
"""
import ctypes
import getpass
import json
import os
import plistlib
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
# No .pyc beside chaos.py in scripts/, which belongs to the battery.
sys.dont_write_bytecode = True
# chaos.py sits next to this file in the guest (vm-exec pushes it there) and in
# scripts/ in the checkout. Its primitives are the display battery's, and using
# them keeps this harness's idea of a window, a desktop and "settled" the same
# as every other harness's.
for _dir in (HERE, os.path.normpath(os.path.join(HERE, "..", "..", "scripts"))):
    if os.path.isfile(os.path.join(_dir, "chaos.py")) and _dir not in sys.path:
        sys.path.insert(0, _dir)
import chaos  # noqa: E402
from chaos import Violation, rift, rift_exec, sh  # noqa: E402

ENV_MARK = "@@SL-ENV "
RESULT_MARK = "@@SL-RESULT "

# The display-record vocabulary (catalogue TR-04). These are the decisions the
# return is judged by, so they are counted, sequenced and compared; everything
# else in the ring is context.
RECORD_ACTS = (
    "pre_churn", "pre_churn_pinned", "record_members", "record", "settle",
    "record_edit", "record_forget", "record_give_up", "record_revived",
    "record_arrival", "reconcile", "pass_done", "record_aftercare",
    "litter_noted", "litter_destroyed", "archive_adopt",
)
# `display_reconfig` flags that make rift treat a report as a display change.
CHURN_FLAGS = chaos.CHURN_FLAGS


class Invalid(Exception):
    """A precondition failed: the run measured something other than its name."""


class Skip(Exception):
    """The scenario cannot run here, or not without something it needs."""


# ------------------------------------------------------------------ analysis
#
# Pure functions over chaos snapshots and flight-recorder dumps. They run in
# the guest for the verdicts and on the host for --selftest, which is the
# point of keeping them free of any query.

def short(uuid) -> str:
    return (uuid or "?")[:8]


def space_display(snap: dict) -> dict:
    """Desktop id -> the uuid of the display rift lists it under."""
    out = {}
    for d in snap.get("displays") or []:
        for key in ("space_ids", "active_space_ids", "inactive_space_ids"):
            for sid in d.get(key) or []:
                out.setdefault(sid, d.get("uuid"))
        if d.get("space") is not None:
            out.setdefault(d["space"], d.get("uuid"))
    return out


def desktops_of(snap: dict) -> dict:
    """Desktop id -> the test windows on it."""
    out = {}
    for ident, rec in (snap.get("windows") or {}).items():
        out.setdefault(rec[0], set()).add(ident)
    return out


def paired_desktop(members: set, after_desktops: dict):
    """The desktop holding most of `members` now. Desktops are paired by
    content because their ids are exactly what a return renumbers."""
    best, overlap = None, 0
    for sid, now in after_desktops.items():
        n = len(members & now)
        if n > overlap:
            best, overlap = sid, n
    return best


def judge_return(before: dict, after: dict, phase: str) -> list:
    """Every window back on the display it was on, with the companions it had,
    in the tree it had. Returns the failures, worded for a person."""
    failures = []
    bmap, amap = space_display(before), space_display(after)
    bw, aw = before.get("windows") or {}, after.get("windows") or {}
    lost = sorted(set(bw) - set(aw))
    if lost:
        failures.append(f"{phase}: {len(lost)} window(s) on no desktop at all: "
                        + ", ".join(f"{bw[i][1]} {i}" for i in lost))
    for ident in sorted(set(bw) & set(aw)):
        b, a = bw[ident], aw[ident]
        if bmap.get(b[0]) != amap.get(a[0]):
            failures.append(f"{phase}: {b[1]} {ident} was on display {short(bmap.get(b[0]))} "
                            f"and is now on {short(amap.get(a[0]))} (desktop {b[0]} -> {a[0]})")
        if b[2] and not a[2]:
            failures.append(f"{phase}: {b[1]} {ident} was tiled and is now floating or in no tree")
    try:
        chaos.check_windows(bw, aw, phase)
    except Violation as exc:
        failures.append(str(exc))
    after_desktops = desktops_of(after)
    shown_before = {d.get("space") for d in before.get("displays") or [] if d.get("space") is not None}
    shown_after = {d.get("space") for d in after.get("displays") or [] if d.get("space") is not None}
    for sid, members in sorted(desktops_of(before).items(), key=lambda kv: str(kv[0])):
        shape = (before.get("shapes") or {}).get(sid) or {}
        if shape.get("absent") or not chaos.leaf_order(shape):
            continue
        twin = paired_desktop(members, after_desktops)
        if twin is None:
            continue    # every window lost, reported above
        now = (after.get("shapes") or {}).get(twin) or {}
        where = f"desktop {sid}" + (f" (now {twin})" if twin != sid else "")
        # DC-54: a display that comes back shows the desktop its layout lives
        # on, not a blank one macOS minted beside it.
        if sid in shown_before and twin not in shown_after:
            failures.append(f"{phase}: {where} was shown and is now on a desktop no display shows")
        if now.get("absent"):
            failures.append(f"{phase}: {where} has its windows but no layout rift will give")
            continue
        if shape.get("mode") != now.get("mode"):
            failures.append(f"{phase}: {where} came back in {now.get('mode')}, was "
                            f"{shape.get('mode')}: its tree was not carried over")
            continue
        if chaos.leaf_order(shape) != chaos.leaf_order(now):
            failures.append(f"{phase}: {where} reordered its slots: "
                            f"{chaos.leaf_order(shape)} -> {chaos.leaf_order(now)}")
        if chaos.orientations(shape) != chaos.orientations(now):
            failures.append(f"{phase}: {where} split orientation changed: "
                            f"{chaos.orientations(shape)} -> {chaos.orientations(now)}")
        if chaos.stacks(shape) != chaos.stacks(now):
            failures.append(f"{phase}: {where} stacks changed: "
                            f"{chaos.stacks(shape)} -> {chaos.stacks(now)}")
    return failures


def read_ring(path: str) -> dict:
    """The parts of a flight-recorder dump this harness judges by."""
    acts, evs, header = [], [], {}
    keep = {"SpaceStateChanged", "SystemWoke"}
    with open(path, errors="replace") as fh:
        first = fh.readline()
        if first.startswith("Flight "):
            try:
                header = json.loads(first[len("Flight "):])
            except ValueError:
                header = {}
        for line in fh:
            if line.startswith("Act "):
                try:
                    j = json.loads(line[4:])
                except ValueError:
                    continue
                acts.append((int(j.get("ms") or 0), j.get("kind"), j.get("detail")))
            elif line.startswith("Ev "):
                head, _, rest = line[3:].partition(" ")
                try:
                    ms = int(head)
                    payload = json.loads(rest)
                except ValueError:
                    continue
                if isinstance(payload, str):
                    name, data = payload, None
                elif isinstance(payload, dict) and payload:
                    name = next(iter(payload))
                    data = payload[name]
                else:
                    continue
                if name in keep:
                    evs.append((ms, name, data))
    return {"dumped_at_ms": header.get("dumped_at_ms"), "acts": acts, "evs": evs}


def act_label(kind: str, detail) -> str:
    if kind == "pass_done" and isinstance(detail, list) and detail:
        return f"pass_done:{detail[0]}"
    return kind


def record_sequence(ring: dict, lo: int, hi: int) -> list:
    """The display record's decisions in [lo, hi], in order, repeats folded."""
    seq = []
    for ms, kind, detail in ring["acts"]:
        if lo <= ms <= hi and kind in RECORD_ACTS:
            label = act_label(kind, detail)
            if not seq or seq[-1] != label:
                seq.append(label)
    return seq


def acts_between(ring: dict, kind: str, lo: int, hi: int) -> list:
    return [(ms, detail) for ms, k, detail in ring["acts"] if k == kind and lo <= ms <= hi]


def snapshots_between(ring: dict, lo: int, hi: int) -> list:
    return [(ms, data or {}) for ms, name, data in ring["evs"]
            if name == "SpaceStateChanged" and lo <= ms <= hi]


def judge_gate(ring: dict, lock_ms: int, unlock_ms: int) -> tuple:
    """Whether rift's session gate was shut for the whole lock and opened at
    the unlock. Returns (facts, invalid).

    The session events themselves are `serde(skip)` and never reach the ring,
    so the gate is read from what it does. While it is shut, a refresh is
    `screen_refresh ["buffered", sleeping, session_inactive=true, churn]`.
    When it opens, the next snapshot carries
    `releases_lifecycle_refresh_quarantine: true`, which the spaces actor sets
    only on a wake or on a session becoming active *after being inactive* --
    so that snapshot is proof of both ends. One arriving before the unlock
    means the gate opened early (an app activation does that: the Carbon
    front-switch fallback), and the cycle then ran with rift watching.
    """
    facts, invalid = {}, []
    margin = 300
    buffered = [ms for ms, d in acts_between(ring, "screen_refresh", lock_ms - margin, unlock_ms)
                if isinstance(d, list) and d[:1] == ["buffered"] and len(d) > 2 and d[2] is True]
    releases = [ms for ms, d in snapshots_between(ring, lock_ms - margin, unlock_ms + 15000)
                if d.get("releases_lifecycle_refresh_quarantine")]
    early = [ms for ms in releases if lock_ms + margin < ms < unlock_ms - margin]
    at_unlock = [ms for ms in releases if ms >= unlock_ms - margin]
    facts["gated_refreshes_seen"] = bool(buffered)
    facts["released_early"] = bool(early)
    facts["released_at_unlock"] = bool(at_unlock)
    engaged = bool(buffered) or bool(releases)
    facts["engaged"] = engaged
    if not engaged:
        invalid.append("rift never showed its session gate shut: no gated refresh while locked "
                       "and no lifecycle release afterwards")
        return facts, invalid
    if early:
        invalid.append(f"rift's session gate opened {(early[0] - lock_ms) / 1000:.1f}s into the lock, "
                       "before the unlock: the cycle ran with rift watching")
    elif not at_unlock:
        invalid.append("rift's session gate never visibly opened after the unlock")
    shut_until = early[0] if early else unlock_ms
    during = snapshots_between(ring, lock_ms + margin, shut_until - margin)
    facts["snapshots_while_locked"] = bool(during)
    facts["screens_seen_while_locked"] = sorted({len(d.get("screens") or []) for _, d in during})
    first = snapshots_between(ring, unlock_ms - margin, unlock_ms + 15000)
    if first:
        d = first[0][1]
        facts["first_snapshot_after_unlock"] = {
            "screens": len(d.get("screens") or []),
            "display_set_changed": bool(d.get("display_set_changed")),
            "topology_changed": bool(d.get("topology_changed")),
            "remaps": bool(d.get("space_remaps")),
        }
    return facts, invalid


def judge_one_pass(ring: dict, detach_ms: int, reattach_ms: int, end_ms: int) -> tuple:
    """The return in one pass, as the display record reports it (DC-01, DC-31):
    a departure record that accounts for every tracked window, then exactly one
    Back pass, with a reconcile, once the display is back. Returns
    (facts, failures)."""
    facts, failures = {}, []
    members = acts_between(ring, "record_members", detach_ms - 2000, end_ms)
    facts["departure_recorded"] = bool(members)
    if not members:
        failures.append("the display record never recorded the departure (no Act record_members): "
                        "nothing knew what the monitor took with it")
    else:
        missing = (members[-1][1] or {}).get("missing") if isinstance(members[-1][1], dict) else None
        facts["record_missed_windows"] = bool(missing)
        if missing:
            failures.append(f"the departure record does not account for tracked window(s) {missing}")
    backs = [ms for ms, d in acts_between(ring, "pass_done", reattach_ms - 500, end_ms)
             if isinstance(d, list) and d[:1] == ["Back"]]
    facts["back_passes"] = len(backs)
    if not backs:
        failures.append("no return pass after the monitor came back (no Act pass_done [\"Back\", n])")
    elif len(backs) > 1:
        failures.append(f"{len(backs)} return passes after the monitor came back, not one")
    reconciles = acts_between(ring, "reconcile", reattach_ms - 500, end_ms)
    facts["reconciled"] = bool(reconciles)
    if backs and not reconciles:
        failures.append("a return pass with no reconcile before it")
    facts["gave_up"] = bool(acts_between(ring, "record_give_up", detach_ms, end_ms))
    return facts, failures


def ring_facts(ring: dict, lo: int, hi: int) -> dict:
    """Comparable, id-free facts about what rift decided in [lo, hi]."""
    present = sorted({k for ms, k, _ in ring["acts"] if lo <= ms <= hi and k in RECORD_ACTS})
    reconfigs = [d for ms, d in acts_between(ring, "display_reconfig", lo, hi)
                 if isinstance(d, list) and len(d) > 1 and int(d[1]) & CHURN_FLAGS]
    snaps = snapshots_between(ring, lo, hi)
    return {
        "record_acts_present": present,
        "display_change_seen": bool(reconfigs),
        "remap_seen": any(d.get("space_remaps") for _, d in snaps),
        "display_set_change_seen": any(d.get("display_set_changed") for _, d in snaps),
    }


def parse_mon(text: str) -> list:
    """`dtool mon` lines -> the flag names of each reconfiguration callback."""
    out = []
    for line in text.splitlines():
        m = re.search(r"display=(\d+)\s+online=(\d+)\s+flags=0x[0-9a-f]+\s+(\S+)", line)
        if m:
            out.append((int(m.group(1)), int(m.group(2)), m.group(3).split("|")))
    return out


def normalise(text: str) -> str:
    """A failure's kind, without the ids and numbers that change every run."""
    text = re.sub(r"[0-9A-F]{8}(-[0-9A-F]{4}){3}-[0-9A-F]{12}", "<uuid>", text)
    text = re.sub(r"\b[0-9a-fA-F]{8}\b", "<uuid>", text)
    return re.sub(r"\d+(\.\d+)?", "#", text)


# --------------------------------------------------------------- the guest

GUEST_STATE = os.path.expanduser("~/rift-harness/standby-lock")
# The unlock password, when the developer supplies one: RIFT_VM_PASSWORD in
# the job's environment, or this file (mode 0600), which the host side writes
# over SSH standard input so the password never sits on a command line.
SECRET_FILE = os.path.join(GUEST_STATE, "unlock.secret")
# Written just before a recovery reboot. A second stuck lock within half an
# hour of the first is left for a person rather than rebooted again.
STUCK_FILE = os.path.join(GUEST_STATE, "STUCK-LOCKED")
MTOOL = os.path.join(chaos.BIN, "mtool")
# The guest's own second display: chaos.plug's identity (serial 1). Plugging
# the same serial back is what makes it the same monitor returning, with its
# own display uuid and macOS's remembered arrangement.
PROBE = dict(width=1920, height=1080, serial=1)
ABSENCE = 10.0           # long enough for macOS 27 to merge and reap (3-11 s)
GIVE_UP_ABSENCE = 135.0  # past GIVE_UP_ON_DISPLAY (120 s), with margin


def guard_guest() -> None:
    """Refuse to run anywhere but the VM guest.

    Everything below unplugs displays, restarts rift and can lock the console
    session. On the developer's own Mac that would be the worst thing this
    harness could do, so it checks for the hypervisor and the guest's user
    before touching anything.
    """
    vmm = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.hv_vmm_present"],
                         capture_output=True, text=True).stdout.strip()
    user = getpass.getuser()
    want = os.environ.get("RIFT_VM_USER", "vm")
    if vmm != "1" or user != want or not os.path.exists(os.path.join(chaos.BIN, "rift")):
        sys.exit(f"standby-lock: refusing to run the guest side here (hv_vmm_present={vmm!r}, "
                 f"user={user!r}); it belongs in the VM, through scripts/vm-exec")


def rift_version() -> str:
    return sh(f"{chaos.BIN}/rift --version") or "unknown"


def display_sizes() -> list:
    """The two displays every scenario runs on: the guest's own framebuffer
    (display 1, whose size follows the host's VM window) and the monitor.
    Measured from display 1, not from whatever happens to be attached when
    the run starts: another harness's leftover monitor is not part of it."""
    own = next((line.split()[1].split("@")[0] for line in sh(f"{chaos.DTOOL} list").splitlines()
                if line.split()[:1] == ["1"] and len(line.split()) > 1), "unknown")
    return sorted([own, f"{PROBE['width']}x{PROBE['height']}"])


def take_geometry() -> dict:
    """The display set and the Dock as found. Other harnesses change both
    between runs, legitimately (a monitor left attached, the Dock moved or
    hidden), and a run with neither on record cannot be told from one made on
    another layout. The visible frames are rift's (`query displays` reports
    each display's frame less the menu bar and the Dock)."""
    displays = []
    for line in sh(f"{chaos.DTOOL} list").splitlines():
        parts = line.split()
        if len(parts) > 1 and parts[0].isdigit():
            displays.append({"id": int(parts[0]), "bounds": parts[1], "main": "main=1" in line})
    frames = []
    for d in rift("displays") or []:
        f = d.get("frame") or {}
        o, z = f.get("origin") or {}, f.get("size") or {}
        frames.append({"name": d.get("name"), "uuid": short(d.get("uuid")),
                       "visible_frame": [o.get("x"), o.get("y"), z.get("width"), z.get("height")],
                       "desktops": len(chaos.all_space_ids([d]))})
    dock = {}
    for key, default in (("orientation", "bottom"), ("autohide", "0"), ("tilesize", "")):
        dock[key] = sh(f"defaults read com.apple.dock {key} 2>/dev/null") or default
    return {"displays": displays, "visible_frames": frames, "dock": dock}


def rift_alive() -> bool:
    return bool(sh("pgrep -x rift"))


def rift_err_tail(lines: int = 15) -> str:
    return sh(f"tail -n {lines} /tmp/rift.err 2>/dev/null")


def ws_spaces() -> dict:
    """Display uuid -> its desktops, from the window server itself
    (`dtool spaces`), which answers whatever rift's gate is holding."""
    out = {}
    for line in sh(f"{chaos.DTOOL} spaces").splitlines():
        parts = line.split()
        if parts:
            out[parts[0]] = [int(p) for p in parts[1:] if p.isdigit()]
    return out


def session_locked():
    """True or False from the console session's own record in the I/O
    registry, None when it cannot be read. The CGSession dictionary is the
    same record, but a ctypes read of it has mis-parsed before (memory
    locked-screen-zero-screens); ioreg's plist does not need parsing by hand.
    """
    try:
        raw = subprocess.run(["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"],
                             capture_output=True, timeout=15).stdout
        root = plistlib.loads(raw)
    except Exception:
        return None
    if isinstance(root, list):
        root = root[0] if root else {}
    if root.get("IOConsoleLocked"):
        return True
    for user in root.get("IOConsoleUsers") or []:
        if user.get("kCGSSessionOnConsoleKey"):
            return bool(user.get("CGSSessionScreenIsLocked", False))
    return None


def front_bundle() -> str:
    asn = sh("lsappinfo front")
    m = re.search(r'bundleID="([^"]*)"', sh(f"lsappinfo info -only bundleid '{asn}'"))
    return m.group(1) if m else ""


def displays_asleep() -> list:
    """CGDisplayIsAsleep for every online display."""
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        ids = (ctypes.c_uint32 * 16)()
        count = ctypes.c_uint32(0)
        cg.CGGetOnlineDisplayList(16, ids, ctypes.byref(count))
        cg.CGDisplayIsAsleep.restype = ctypes.c_uint32
        return [bool(cg.CGDisplayIsAsleep(ids[i])) for i in range(count.value)]
    except Exception:
        return []


_CF = None


def _cf():
    global _CF
    if _CF is None:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFNotificationCenterGetDistributedCenter.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFNotificationCenterPostNotification.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        _CF = cf
    return _CF


def post_distributed(name: str) -> None:
    """Post a distributed notification, as loginwindow does at a lock.

    rift listens for `com.apple.screenIsLocked` and `com.apple.screenIsUnlocked`
    on the distributed center (`notification_center.rs`) and shuts or opens its
    session gate on them. Posting them shuts exactly rift's half of a lock:
    the window server goes on reporting both displays, so this is not the lock
    screen's zero-screen state, only the gate.
    """
    cf = _cf()
    center = cf.CFNotificationCenterGetDistributedCenter()
    string = cf.CFStringCreateWithCString(None, name.encode(), 0x08000100)
    cf.CFNotificationCenterPostNotification(center, string, None, None, True)
    cf.CFRelease(string)


# The scripting addition, spoken to directly. A desktop replaced through rift's
# own `space` commands is one rift knows it destroyed, and it deliberately
# skips the remap for that (SP-06), so the replacement macOS makes during a
# sleep has to come from outside rift. The wire format is rift's own
# (`src/sys/scripting_addition.rs`): [i16 length][u8 opcode][args].
SA_SOCKET = f"/tmp/rift-sa_{getpass.getuser()}.socket"


def sa_send(op: int, args: bytes) -> bytes:
    body = bytes([op]) + args
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3)
    sock.connect(SA_SOCKET)
    sock.sendall(struct.pack("=h", len(body)) + body)
    reply = b""
    try:
        while True:
            chunk = sock.recv(64)
            if not chunk:
                break
            reply += chunk
    except OSError:
        pass
    sock.close()
    return reply


def sa_create(anchor: int) -> None:
    sa_send(0x03, struct.pack("=Q", anchor))


def sa_focus(space: int) -> bool:
    reply = sa_send(0x02, struct.pack("=Q", space))
    return not reply or reply[0] != 0


def sa_window_to_space(space: int, wsid: int) -> None:
    sa_send(0x13, struct.pack("=QI", space, wsid))


def sa_destroy(space: int) -> None:
    sa_send(0x04, struct.pack("=Q", space))


# ------------------------------------------------------------ the two locks

class SimulatedLock:
    """rift's session gate, shut and opened by the lock notifications.

    What it reproduces: everything rift does differently while it believes
    the screen is locked (topology buffered, window-space events quarantined,
    inventory refreshes blocked, one resample at the unlock). What it does
    not: the lock screen's own state, in which the user session reads zero
    screens, so that a departure and a return behind it reach rift as one
    snapshot at the unlock. Here the display-churn path still forwards each
    change as it happens, because the window server keeps reporting displays.

    Any app activation opens the gate early (the Carbon front-switch fallback
    in `process.rs`), so the fixture leaves a TextEdit on the built-in display
    frontmost and nothing here activates an app while the gate is shut.
    """
    kind = "simulated"

    def engage(self, run) -> None:
        post_distributed("com.apple.screenIsLocked")
        run.mark("lock (posted com.apple.screenIsLocked)")

    def release(self, run) -> None:
        post_distributed("com.apple.screenIsUnlocked")
        run.mark("unlock (posted com.apple.screenIsUnlocked)")

    def ensure_released(self) -> None:
        # Harmless when the gate is open: rift's hint ignores an unlock it
        # was not waiting for.
        post_distributed("com.apple.screenIsUnlocked")


def read_secret():
    secret = os.environ.get("RIFT_VM_PASSWORD")
    if secret:
        return secret
    try:
        st = os.stat(SECRET_FILE)
    except OSError:
        return None
    if st.st_mode & 0o077:
        print(f"  ignoring {SECRET_FILE}: readable by others (mode {oct(st.st_mode & 0o777)})", flush=True)
        return None
    with open(SECRET_FILE) as fh:
        secret = fh.read().rstrip("\n")
    return secret or None


def post_key(code: int, down_up: bool = True) -> None:
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cg.CGEventSourceCreate.restype = ctypes.c_void_p
    cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cf = _cf()
    source = cg.CGEventSourceCreate(1)       # kCGEventSourceStateHIDSystemState
    for down in ((True, False) if down_up else (True,)):
        event = cg.CGEventCreateKeyboardEvent(source, code, down)
        cg.CGEventPost(0, event)             # kCGHIDEventTap
        cf.CFRelease(event)
        time.sleep(0.03)
    if source:
        cf.CFRelease(source)


def type_secret(secret: str) -> None:
    """Type `secret` as Unicode key events at the HID tap. Never logged: a
    failure here says that typing failed, not what was typed."""
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cg.CGEventSourceCreate.restype = ctypes.c_void_p
    cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventKeyboardSetUnicodeString.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_uint16)]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cf = _cf()
    source = cg.CGEventSourceCreate(1)
    for ch in secret:
        units = ch.encode("utf-16-le")
        buf = (ctypes.c_uint16 * (len(units) // 2)).from_buffer_copy(units)
        for down in (True, False):
            event = cg.CGEventCreateKeyboardEvent(source, 0, down)
            cg.CGEventKeyboardSetUnicodeString(event, len(buf), buf)
            cg.CGEventPost(0, event)
            cf.CFRelease(event)
        time.sleep(0.04)
    if source:
        cf.CFRelease(source)


def recover_locked_guest(reason: str) -> None:
    """The guest is locked and the unlock did not work: reboot it.

    A locked guest blocks every other harness until someone logs in, and the
    guest reboots cleanly into its auto-login in about two minutes. This runs
    under the vm-exec lock, so nobody else is mid-run. It reboots once, ever:
    the marker it leaves stops the next one until a person deletes it, since a
    second stuck lock means the unlock path is broken and rebooting again
    would only hide that. (The first reboot it made, on 2026-11-22, was for a
    lock that had already lifted: see DimLock.)
    """
    os.makedirs(GUEST_STATE, exist_ok=True)
    if os.path.exists(STUCK_FILE):
        with open(STUCK_FILE) as fh:
            earlier = fh.read().strip()
        print(f"\n  !!! the guest is LOCKED ({reason}) and this harness has already rebooted it once "
              f"({STUCK_FILE}: {earlier}). Not rebooting again: someone has to log in to the guest "
              "by hand, and delete that file to allow another recovery reboot.", flush=True)
        sys.exit(4)
    with open(STUCK_FILE, "w") as fh:
        fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {reason}\n")
    print(f"\n  !!! the guest is LOCKED ({reason}); rebooting it to its auto-login "
          "(sudo shutdown -r now). Run it again once it is back.", flush=True)
    sh("sudo -n /sbin/shutdown -r now", timeout=30)
    time.sleep(300)
    sys.exit(4)


class RealLock:
    """The console session locked for real (SACLockScreenImmediate, what the
    lock-screen shortcut calls; CGSession is gone on macOS 27) and unlocked by
    typing the password at the lock screen.

    Never constructed without a password, and never used before
    `unlock-probe` has shown, in the same run, that the unlock works.
    """
    kind = "real"

    def __init__(self, secret: str):
        self._secret = secret

    def engage(self, run) -> None:
        state = session_locked()
        if state is not False:
            raise Invalid(f"cannot read the lock state, or the guest is already locked ({state}); "
                          "refusing to lock")
        login = ctypes.CDLL("/System/Library/PrivateFrameworks/login.framework/Versions/Current/login")
        login.SACLockScreenImmediate.restype = ctypes.c_int
        login.SACLockScreenImmediate()
        deadline = time.time() + 15
        while time.time() < deadline and session_locked() is not True:
            time.sleep(0.5)
        if session_locked() is not True:
            raise Invalid("SACLockScreenImmediate did not lock the session within 15 s")
        run.mark(f"lock (session locked; front app {front_bundle() or '?'})")

    def unlock(self) -> bool:
        for _attempt in range(2):
            sh("caffeinate -u -t 2", timeout=10)
            time.sleep(1.5)
            post_key(56)           # shift: brings up the password field, types nothing
            time.sleep(1.0)
            type_secret(self._secret)
            time.sleep(0.3)
            post_key(36)           # return
            deadline = time.time() + 20
            while time.time() < deadline:
                if session_locked() is False:
                    return True
                time.sleep(0.5)
            post_key(53)           # escape clears a half-typed field before the retry
            time.sleep(1.0)
        return False

    def release(self, run) -> None:
        if not self.unlock():
            run.mark("unlock FAILED")
            recover_locked_guest("the typed password did not unlock the session")
        run.mark(f"unlock (session unlocked; front app {front_bundle() or '?'})")

    def ensure_released(self) -> None:
        if session_locked() and not self.unlock():
            recover_locked_guest("the session was still locked when the scenario ended")


class StuckLocked(Exception):
    """The lock screen is still up after every way this harness has of
    taking it down: the run stops, and nothing else locks."""


def wake_and_unlock(rounds: int = 3) -> bool:
    """User activity until the session reads unlocked: what takes down a lock
    screen whose password delay has not run out. A pointer move and a Shift
    press as well as `caffeinate -u`, since any one of them is user activity."""
    for _ in range(rounds):
        sh("caffeinate -u -t 2", timeout=10)
        sh(f"{MTOOL} move 700 500")
        time.sleep(0.2)
        sh(f"{MTOOL} move 720 520")
        if wait_for(lambda: session_locked() is False, 15, every=0.5):
            return True
        post_key(56)
    return session_locked() is False


class DimLock:
    """The lock screen macOS raises when the displays sleep, which user
    activity takes down again with no password because the guest's screen
    lock delay is Never.

    Found the hard way, in the guest's own log at 05:44:52 on 2026-11-22:
    with `sysadminctl -screenLock off`, `pmset displaysleepnow` still makes
    loginwindow start a screen lock (`kLWLockFromDisplayDim`, with the lock
    delay at 2147483647 s), raise its shield and post `com.apple.screenIsLocked`,
    and the session reads as locked (CGSSessionScreenIsLocked). At the next
    user activity (`caffeinate -u`) it unlocks "with 'active user' as the
    reason", about a second later, with no password. So this is a real lock
    screen in front of sleeping displays, which is the setting of issue 633,
    with an unlock that needs nothing secret; and a lock read while the
    displays sleep is not a stuck lock, only one that survives user activity
    is. Reading it as stuck cost the guest a needless reboot that day.
    """
    kind = "dimlock"

    def engage(self, run) -> None:
        if "screenLock is off" not in sh("sysadminctl -screenLock status 2>&1"):
            raise Skip("the guest's screen lock is on: a display-sleep lock would want the password")
        if session_locked() is not False:
            raise Invalid("the guest reads as locked, or cannot be read, before the display sleep")
        sh("pmset displaysleepnow")
        if not wait_for(lambda: session_locked() is True, 10, every=0.25):
            raise Invalid("display sleep raised no lock screen: the session never read as locked")
        run.mark(f"lock (displays asleep behind the lock screen; front app {front_bundle() or '?'})")

    def release(self, run) -> None:
        if wake_and_unlock():
            run.mark(f"unlock (user activity took the lock screen down; front app {front_bundle() or '?'})")
            return
        run.mark("unlock FAILED")
        raise StuckLocked("the display-sleep lock screen stayed up through three rounds of user activity")

    def ensure_released(self) -> None:
        if session_locked():
            wake_and_unlock()


# ------------------------------------------------------------ bookkeeping

class Run:
    """One scenario's timeline, ring clock, facts and verdicts."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.started = time.monotonic()
        self.steps, self.failures, self.act_failures = [], [], []
        self.invalid, self.notes = [], []
        self.facts = {}
        self.marks = {}
        self.calibration = None
        self.ring = None
        self.ring_path = f"/tmp/standby-lock-{scenario.name}.ring"
        self.geometry = None

    def step(self, text: str) -> None:
        line = f"{time.monotonic() - self.started:6.1f}s {text}"
        self.steps.append(line)
        print(f"    {line}", flush=True)

    def mark(self, label: str) -> None:
        self.marks[label.split(" ")[0]] = time.monotonic()
        self.step(label)

    def dump(self) -> int:
        before = time.monotonic()
        sh(f"{chaos.CLI} execute trace dump {self.ring_path}", timeout=90)
        try:
            with open(self.ring_path) as fh:
                first = fh.readline()
            ms = int(json.loads(first[len("Flight "):])["dumped_at_ms"])
        except (OSError, ValueError, KeyError):
            raise Invalid("could not dump rift's flight recorder")
        # The header's clock is read as the dump starts, a round trip after
        # the call, before the ring is written out.
        self.calibration = (before + 0.02, ms) if self.calibration is None else self.calibration
        return ms

    def calibrate(self) -> None:
        self.calibration = None
        self.dump()

    def ring_ms(self, label: str) -> int:
        mono0, ms0 = self.calibration
        return int(ms0 + (self.marks[label] - mono0) * 1000)

    def read_ring(self) -> dict:
        self.dump()
        self.ring = read_ring(self.ring_path)
        return self.ring

    def expect(self, failures: list) -> None:
        self.failures.extend(failures)

    def check(self, fn, *args) -> None:
        try:
            fn(*args)
        except Violation as exc:
            self.failures.append(str(exc))

    def result(self, verdict_override=None) -> dict:
        if verdict_override:
            verdict = verdict_override
        elif self.invalid:
            verdict = "INVALID"
        elif self.failures or self.act_failures:
            verdict = "FAIL"
        else:
            verdict = "PASS"
        return {
            "scenario": self.scenario.name,
            "kind": self.scenario.kind,
            "covers": list(self.scenario.covers),
            "expect": self.scenario.expect,
            "verdict": verdict,
            "failures": self.failures,
            "act_failures": self.act_failures,
            "invalid": self.invalid,
            "notes": self.notes,
            "facts": self.facts,
            "steps": self.steps,
            "geometry": self.geometry,
            "seconds": round(time.monotonic() - self.started, 1),
        }


class FrameWatch:
    """Samples the window server's frames through a hold and keeps, per
    watched window, how far it ever strayed from where it started. A before
    and an after cannot see a window that moved and was put back."""

    INTERVAL = 0.5

    def __init__(self, idents):
        self.idents = {str(i) for i in idents}
        self.start = {}
        self.worst = {}
        self.samples = 0
        self._stop = False
        self._thread = None

    def _loop(self):
        while not self._stop:
            try:
                live = chaos.live_frames()
                self.samples += 1
                for ident in self.idents:
                    if ident in live and ident in self.start:
                        a, b = live[ident], self.start[ident]
                        dev = max(abs(x - y) for x, y in zip(a, b))
                        if dev > self.worst.get(ident, (0, None))[0]:
                            self.worst[ident] = (dev, a)
            except Exception:
                pass
            time.sleep(self.INTERVAL)

    def moved(self, tolerance: int = 2) -> list:
        return [f"{ident} strayed {dev}px to {frame} from {self.start[ident]}"
                for ident, (dev, frame) in sorted(self.worst.items()) if dev > tolerance]

    def __enter__(self):
        live = chaos.live_frames()
        self.start = {i: live[i] for i in self.idents if i in live}
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop = True
        if self._thread:
            self._thread.join(timeout=5)
        return False


# ---------------------------------------------------------------- fixture

class Fixture:
    pass


def two_display_fixture(run) -> "Fixture":
    """Both displays, with tiled windows on each, the monitor's desktop in a
    layout a fresh desktop never has.

    The monitor's desktop is set to `stack` because a lost tree comes back
    as the config's default, bsp, and two windows in a fresh bsp tree can
    look exactly like the old one. A stack that comes back bsp is the SP-03
    signature (space 155, stacked, back as 257 in bsp).

    A TextEdit on the built-in display is left frontmost: under the simulated
    lock any app activation opens rift's gate, and the monitor's windows
    leaving must not change which app is in front.
    """
    note = chaos.reset_between_scenarios()
    run.step(f"reset: {note or 'clean'}")
    before_plug = rift("displays") or []
    plug_probe()
    chaos.settle(4)
    snap = chaos.snapshot("plugged")
    probe = chaos.probe_display(snap["displays"], before_plug)
    if probe is None:
        raise Invalid("the monitor attached but rift does not list it")
    main = next((d for d in snap["displays"] if d.get("uuid") != probe.get("uuid")), None)
    if main is None:
        raise Invalid("rift lists no display beside the monitor")
    safari = sorted(i for i, r in snap["windows"].items() if r[1] == "Safari")
    textedit = sorted(i for i, r in snap["windows"].items() if r[1] == "TextEdit")
    if not safari or len(textedit) < 2:
        raise Invalid(f"fixture: {len(safari)} Safari and {len(textedit)} TextEdit window(s), "
                      "want at least 1 and 2")
    for ident in safari:
        chaos.send_to_display(ident, int(probe["screen_id"]), snap)
        time.sleep(1.0)
    chaos.settle(3)
    chaos.tile_all()
    probe_space = next((d.get("space") for d in rift("displays") or []
                        if d.get("uuid") == probe["uuid"]), None)
    if probe_space is None:
        raise Invalid("the monitor shows no desktop rift manages (native fullscreen?)")
    for _ in range(3):
        on_probe = [w for w in rift("windows", "--space-id", str(probe_space)) or []
                    if w.get("app_name") == "Safari"]
        if not on_probe:
            break
        f = (probe.get("frame") or {})
        o, s = f.get("origin", {}), f.get("size", {})
        sh(f"{MTOOL} move {o.get('x', 0) + s.get('width', 0) / 2:.0f} "
           f"{o.get('y', 0) + s.get('height', 0) / 2:.0f}")
        chaos.focus(on_probe[0])
        time.sleep(0.8)
        rift_exec("workspace set-layout stack")
        chaos.settle(1.5)
        if (chaos.tree_shape(probe_space) or {}).get("mode") == "stack":
            break
    for w in rift("windows", "--space-id", str(main.get("space"))) or []:
        if w.get("app_name") == "TextEdit" and chaos.is_tiled(w):
            chaos.focus(w)
            break
    chaos.settle(4)
    snap = chaos.snapshot("fixture")
    fx = Fixture()
    fx.probe_uuid, fx.main_uuid = probe["uuid"], main["uuid"]
    fx.probe_space = next((d.get("space") for d in snap["displays"] if d.get("uuid") == probe["uuid"]), None)
    fx.main_space = next((d.get("space") for d in snap["displays"] if d.get("uuid") == main["uuid"]), None)
    fx.probe_windows = sorted(i for i, r in snap["windows"].items() if r[0] == fx.probe_space and r[2])
    fx.main_windows = sorted(i for i, r in snap["windows"].items() if r[0] == fx.main_space and r[2])
    mode = (snap["shapes"].get(fx.probe_space) or {}).get("mode")
    run.geometry = take_geometry()
    run.step(f"fixture: monitor {short(fx.probe_uuid)} desktop {fx.probe_space} ({mode}) holds "
             f"{len(fx.probe_windows)} tiled, built-in desktop {fx.main_space} holds "
             f"{len(fx.main_windows)} tiled; front app {front_bundle() or '?'}")
    if not fx.probe_windows or len(fx.main_windows) < 2:
        raise Invalid("fixture: want tiled windows on both displays")
    if mode != "stack":
        raise Invalid(f"fixture: the monitor's desktop is {mode}, not stack")
    if front_bundle() != "com.apple.TextEdit":
        run.notes.append(f"front app is {front_bundle() or 'unknown'}, not TextEdit")
    return fx


def wait_for(predicate, deadline: float, every: float = 0.25):
    end = time.time() + deadline
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(every)
    return predicate()


def plug_probe() -> None:
    """chaos.plug, with a monitor that never attaches read as the guest's
    failure rather than rift's: the scenario is then unmeasured, not failed."""
    try:
        chaos.plug(**PROBE)
    except Violation as exc:
        raise Invalid(f"the guest could not attach the monitor: {exc}")


def detach_probe(lock) -> None:
    if lock.kind == "simulated":
        try:
            chaos.unplug()
        except Violation as exc:
            raise Invalid(f"the guest could not detach the monitor: {exc}")
        return
    # Behind a real lock (display sleep's or the shortcut's) the user session
    # may read no displays at all, so "one display left" can never be seen.
    # Wait for the count to drop, and settle for the process being gone when
    # it cannot be read.
    sh(f"launchctl bootout gui/{chaos.UID}/vdisp 2>/dev/null; true")
    wait_for(lambda: chaos.display_count() <= 1, 12)


def attach_probe(lock) -> None:
    if lock.kind == "simulated":
        plug_probe()
        return
    chaos.write_vdisp_plist(PROBE["width"], PROBE["height"], PROBE["serial"])
    sh(f"launchctl bootstrap gui/{chaos.UID} {chaos.VDISP_PLIST} 2>/dev/null; true")
    if not wait_for(lambda: chaos.display_count() >= 2 or chaos.display_count() == 0, 12):
        raise Invalid("the monitor never came back")
    time.sleep(3)


# -------------------------------------------------------------- scenarios

class Scenario:
    def __init__(self, name, fn, kind, covers, doc, expect="PASS", real_lock=False):
        self.name, self.fn, self.kind, self.covers = name, fn, kind, covers
        self.doc, self.expect, self.real_lock = doc, expect, real_lock


SCENARIOS = {}


def scenario(name, kind, covers, doc, expect="PASS", real_lock=False):
    def wrap(fn):
        SCENARIOS[name] = Scenario(name, fn, kind, covers, doc, expect, real_lock)
        return fn
    return wrap


def stacked_pairs(*snaps) -> set:
    """Pairs of windows that share a stack in any of these snapshots. A stack
    draws its members at one frame on purpose, and chaos's Sampler, which has
    no stacks in the scenarios it was written for, reads that as overlap."""
    pairs = set()
    for snap in snaps:
        for shape in (snap.get("shapes") or {}).values():
            for group in chaos.stacked_groups(shape or {}):
                ids = [str(m).split(":")[-1] for m in group]
                pairs.update(frozenset((a, b)) for a in ids for b in ids if a != b)
    return pairs


def overlaps_that_count(sampler, *snaps) -> list:
    """The sampler's overlaps of a second or more, less those between members
    of one stack."""
    exempt = stacked_pairs(*snaps)
    out = []
    for text, seconds in sampler.persisted():
        m = re.match(r"\S+ (\d+) \(.*?\) and \S+ (\d+) \(", text)
        if m and frozenset((m.group(1), m.group(2))) in exempt:
            continue
        out.append((text, seconds))
    return out


def judge_after(run, before: dict, after: dict, phase: str) -> None:
    run.expect(judge_return(before, after, phase))
    for fn in (chaos.check_display_count, chaos.check_on_screen,
               chaos.check_frames, chaos.check_frames_within_display):
        run.check(fn, after, phase)
    run.check(chaos.check_no_limbo, phase)


def hold(run, seconds: float, label: str) -> set:
    """Wait out a hold, reading (window server, rift) display counts as it goes."""
    readings = set()
    end = time.time() + seconds
    while True:
        readings.add((chaos.display_count(), len(rift("displays") or [])))
        left = end - time.time()
        if left <= 0:
            break
        time.sleep(min(2.0, left))
    run.step(f"{label}: held {seconds:.0f}s; (window server, rift) display counts {sorted(readings)}")
    return readings


def judge_lock_window(run, lock_ms: int, unlock_ms: int) -> dict:
    ring = run.read_ring()
    gate, invalid = judge_gate(ring, lock_ms, unlock_ms)
    run.facts["gate"] = gate
    run.invalid.extend(invalid)
    return ring


def quiet_lock(run, lock, seconds: float) -> None:
    fx = two_display_fixture(run)
    before = chaos.snapshot("before")
    ws0 = ws_spaces()
    run.calibrate()
    with FrameWatch(fx.probe_windows + fx.main_windows) as watch:
        try:
            lock.engage(run)
            readings = hold(run, seconds, "locked, no display change")
        finally:
            lock.release(run)
        chaos.settle(5)
    after = chaos.snapshot("after")
    ring = judge_lock_window(run, run.ring_ms("lock"), run.ring_ms("unlock"))
    end = ring["dumped_at_ms"]
    run.facts["record"] = ring_facts(ring, run.ring_ms("lock") - 500, end)
    seq = record_sequence(ring, run.ring_ms("lock") - 500, end)
    if seq:
        run.act_failures.append(f"the display record acted during a lock with no display change: {seq}")
    run.facts["desktops_renumbered"] = ws0 != ws_spaces()
    run.facts["rift_display_counts_while_locked"] = sorted({r for _, r in readings})
    run.facts["window_server_display_counts_while_locked"] = sorted({w for w, _ in readings})
    judge_after(run, before, after, "after the unlock")
    for line in watch.moved():
        run.failures.append(f"moved during a lock with no display change: {line}")
    run.notes.append(f"{watch.samples} frame samples through the hold")
    run.check(chaos.check_no_workspace_leak, before, after, "after the unlock")


def set_restore(run, on: bool) -> None:
    rift_exec(f"config set settings.restore_display_layouts {'true' if on else 'false'}")
    raw = sh(f"{chaos.CLI} execute config get")
    seen = None
    try:
        seen = json.loads(raw).get("settings", {}).get("restore_display_layouts")
    except (ValueError, AttributeError):
        m = re.search(r'"restore_display_layouts"\s*:\s*(true|false)', raw or "")
        seen = None if m is None else m.group(1) == "true"
    run.step(f"restore_display_layouts set {on} at runtime (config get says {seen})")
    if seen is not None and seen != on:
        raise Invalid(f"rift did not take restore_display_layouts = {on}")


def cycle_633(run, lock, absence: float, control: bool = False) -> None:
    """The issue-633 cycle: lock, the monitor leaves, the same monitor comes
    back (macOS mints it a new desktop), unlock, and everything must be back
    on it in one pass."""
    fx = two_display_fixture(run)
    before = chaos.snapshot("before")
    ws0 = ws_spaces()
    old_ids = ws0.get(fx.probe_uuid) or []
    if not old_ids:
        raise Invalid("the window server lists no desktop for the monitor")
    run.facts["monitor_desktops_before"] = len(old_ids)
    if control:
        set_restore(run, False)
    try:
        run.calibrate()
        try:
            lock.engage(run)
            time.sleep(2)
            run.mark("detach")
            detach_probe(lock)
            hold(run, absence, "monitor away")
            away = ws_spaces()
            run.facts["old_desktop_kept_while_away"] = any(set(ids) & set(old_ids) for ids in away.values())
            run.mark("reattach (the same serial)")
            attach_probe(lock)
            ws1 = wait_for(lambda: (lambda ws: ws if fx.probe_uuid in ws else None)(ws_spaces()), 15) or {}
            new_ids = ws1.get(fx.probe_uuid) or []
            time.sleep(4)
            if lock.kind != "simulated":
                # Whether the lock screen covered the return as well as the
                # departure: the monitor's arrival can wake the displays.
                run.facts["still_locked_at_unlock"] = session_locked() is True
        finally:
            lock.release(run)
        with chaos.Sampler(run.scenario.name) as sampler:
            chaos.settle(8)
        after = chaos.snapshot("after")
        if not new_ids:
            # Behind a lock the window server may not list the monitor's
            # desktops yet; it does once the session is back.
            new_ids = ws_spaces().get(fx.probe_uuid) or []
        minted = bool(new_ids) and not (set(new_ids) & set(old_ids))
        run.facts["new_desktop_id_at_return"] = minted
        run.step(f"monitor back on desktop(s) {new_ids} (had {old_ids})")
        if not new_ids:
            run.invalid.append("the monitor came back with no desktop the window server lists "
                               "under its uuid: not the same monitor returning")
        elif not minted:
            run.invalid.append(f"macOS brought the monitor back on a desktop it had before "
                               f"({sorted(set(new_ids) & set(old_ids))}): this run did not test "
                               "a return on a new desktop")
    finally:
        if control:
            set_restore(run, True)
    ring = judge_lock_window(run, run.ring_ms("lock"), run.ring_ms("unlock"))
    end = ring["dumped_at_ms"]
    one, act_failures = judge_one_pass(ring, run.ring_ms("detach"), run.ring_ms("reattach"), end)
    run.facts["return"] = one
    run.act_failures.extend(act_failures)
    run.facts["record"] = ring_facts(ring, run.ring_ms("lock") - 500, end)
    run.notes.append("record: " + " ".join(record_sequence(ring, run.ring_ms("lock") - 500, end)))
    judge_after(run, before, after, "after the unlock")
    for text, seconds in overlaps_that_count(sampler, before, after):
        run.failures.append(f"after the unlock: overlap lasting {seconds:.1f}s: {text}")
    run.check(chaos.check_no_workspace_leak, before, after, "after the unlock")
    run.check(chaos.check_no_desktop_leak, before, after, "after the unlock")


def desktop_replaced(run, lock) -> None:
    """A desktop replaced while the displays stay the same, out of rift's
    sight: what macOS does to a desktop during a long sleep (SP-03), done here
    through the scripting addition while rift's session gate is shut."""
    if not os.path.exists(SA_SOCKET):
        raise Skip("the scripting addition is not loaded")
    fx = two_display_fixture(run)
    before = chaos.snapshot("before")
    old = fx.probe_space
    ws0 = ws_spaces()
    if old not in (ws0.get(fx.probe_uuid) or []):
        raise Invalid(f"the window server does not list desktop {old} on the monitor")
    new = None
    run.calibrate()
    try:
        lock.engage(run)
        time.sleep(2)
        run.mark("replace")
        sa_create(old)

        def made():
            now = ws_spaces().get(fx.probe_uuid) or []
            fresh = [s for s in now if s not in (ws0.get(fx.probe_uuid) or [])]
            return fresh[0] if fresh else None

        new = wait_for(made, 6)
        if new is None:
            raise Invalid("the scripting addition made no desktop on the monitor")
        if not sa_focus(new):
            raise Invalid(f"the scripting addition would not show desktop {new}")
        time.sleep(1.0)
        for ident in fx.probe_windows:
            sa_window_to_space(new, int(ident))
            time.sleep(0.4)
        time.sleep(1.5)
        live = chaos.live_frames()
        strays = [i for i in fx.probe_windows if i not in live]
        if strays:
            raise Invalid(f"window(s) {strays} did not follow onto desktop {new}")
        sa_destroy(old)
        if not wait_for(lambda: all(old not in ids for ids in ws_spaces().values()), 6):
            raise Invalid(f"desktop {old} is still listed after the destroy")
        run.step(f"desktop {old} replaced by {new}; the monitor lists {ws_spaces().get(fx.probe_uuid)}")
        run.facts["replaced"] = True
        time.sleep(3)
    finally:
        lock.release(run)
    chaos.settle(6)
    after = chaos.snapshot("after")
    ring = judge_lock_window(run, run.ring_ms("lock"), run.ring_ms("unlock"))
    end = ring["dumped_at_ms"]
    snaps = snapshots_between(ring, run.ring_ms("unlock") - 300, end)
    run.facts["remap_at_unlock"] = any([old, new] in (d.get("space_remaps") or []) for _, d in snaps)
    run.facts["topology_changed_at_unlock"] = any(d.get("topology_changed") for _, d in snaps)
    run.facts["record"] = ring_facts(ring, run.ring_ms("lock") - 500, end)
    judge_after(run, before, after, "after the unlock")
    run.check(chaos.check_no_workspace_leak, before, after, "after the unlock")


@scenario("gate-quiet", "simulated-lock", ("DC-51",),
          "simulated lock, no display change: nothing moves, and rift resumes at the unlock")
def s_gate_quiet(run, lock):
    quiet_lock(run, lock, 20)


@scenario("standby-display", "standby", ("DC-51",),
          "display sleep with the screen lock delay Never: the lock screen goes up in front of the "
          "sleeping displays and user activity takes it down with no password. Does standby read "
          "as a removal here, and does anything move? Runs first: it proves the display-sleep "
          "unlock before any dimlock scenario relies on it")
def s_standby(run, lock):
    if "screenLock is off" not in sh("sysadminctl -screenLock status 2>&1"):
        raise Skip("the guest's screen lock is on: the lock display sleep raises would want the password")
    fx = two_display_fixture(run)
    before = chaos.snapshot("before")
    run.calibrate()
    mon_path = "/tmp/standby-lock-mon.log"
    with open(mon_path, "w") as out:
        mon = subprocess.Popen([chaos.DTOOL, "mon", "60"], stdout=out, stderr=subprocess.STDOUT)
    time.sleep(1.5)
    samples = []
    with FrameWatch(fx.probe_windows + fx.main_windows) as watch:
        run.mark("sleep (pmset displaysleepnow)")
        sh("pmset displaysleepnow")
        # Sampled through the sleep, and nothing here acts on a reading: the
        # lock screen is expected now, and only one that outlasts user
        # activity below is a stuck one.
        end = time.time() + 12
        while time.time() < end:
            samples.append((chaos.display_count(), len(rift("displays") or []),
                            tuple(displays_asleep()), session_locked()))
            time.sleep(1.0)
        run.mark("wake (user activity)")
        if not wake_and_unlock():
            raise StuckLocked("the lock screen display sleep raised stayed up through user activity")
        run.mark(f"unlock (front app {front_bundle() or '?'})")
        woke = bool(wait_for(lambda: not any(displays_asleep()), 10))
        chaos.settle(5)
    mon.terminate()
    try:
        mon.wait(timeout=5)
    except subprocess.TimeoutExpired:
        mon.kill()
    with open(mon_path) as fh:
        callbacks = parse_mon(fh.read())
    flags = sorted({f for _, _, names in callbacks for f in names})
    counts = sorted({s_[0] for s_ in samples})
    raised = any(s_[3] is True for s_ in samples)
    after = chaos.snapshot("after")
    ring = run.read_ring()
    run.facts["standby"] = {
        "slept": any(any(s_[2]) for s_ in samples),
        "woke": woke,
        "lock_screen_raised": raised,
        "reconfig_flags": flags,
        "reads_as_removal": any(f in ("REMOVE", "DISABLED") for f in flags) or min(counts or [2]) < 2,
        "window_server_display_counts": counts,
        "rift_display_counts": sorted({s_[1] for s_ in samples}),
    }
    if raised:
        gate, _invalid = judge_gate(ring, run.ring_ms("sleep"), run.ring_ms("unlock"))
        run.facts["gate"] = gate
    run.facts["record"] = ring_facts(ring, run.ring_ms("sleep"), ring["dumped_at_ms"])
    run.step(f"display sleep: lock screen {'up' if raised else 'never up'}, woke={woke}, callbacks "
             f"{flags or 'none'}, window-server display counts {counts}")
    judge_after(run, before, after, "after the wake")
    for line in watch.moved():
        run.failures.append(f"moved across a display sleep: {line}")


@scenario("gate-633", "simulated-lock", ("DC-51", "DC-01", "SP-04", "SP-05"),
          "simulated lock; the monitor leaves and the same monitor comes back on a new desktop "
          "behind it; unlock: windows and tree back on it, in one pass")
def s_gate_633(run, lock):
    cycle_633(run, lock, ABSENCE)


@scenario("gate-633-norestore", "control", ("DC-04",),
          "negative control: gate-633 with restore_display_layouts off at runtime, which is "
          "upstream's behaviour; it must FAIL, or this cycle cannot tell restoration from none",
          expect="FAIL")
def s_gate_633_norestore(run, lock):
    cycle_633(run, lock, ABSENCE, control=True)


@scenario("gate-desktop-replaced", "simulated-lock", ("SP-03", "SP-04", "DC-51"),
          "simulated lock; the monitor's desktop replaced through the scripting addition with "
          "the displays unchanged, as a long sleep does; unlock: the tree carried over")
def s_gate_desktop_replaced(run, lock):
    desktop_replaced(run, lock)


@scenario("gate-give-up", "simulated-lock", ("DC-17", "DC-18", "DC-51"),
          "simulated lock held past GIVE_UP_ON_DISPLAY (120 s) with the monitor away; "
          "back in one pass at the unlock")
def s_gate_give_up(run, lock):
    cycle_633(run, lock, GIVE_UP_ABSENCE)


@scenario("dimlock-633", "dimlock", ("DC-51", "DC-01", "SP-04", "SP-05"),
          "the issue-633 cycle behind a real lock screen: the displays sleep and lock, the monitor "
          "leaves and the same monitor comes back on a new desktop, user activity unlocks: windows "
          "and tree back on it, in one pass. The guest's closest run of the reversal test")
def s_dimlock_633(run, lock):
    cycle_633(run, lock, ABSENCE)


@scenario("dimlock-633-norestore", "control", ("DC-04",),
          "negative control for dimlock-633: restore_display_layouts off at runtime; it must FAIL, "
          "on the end state, or this cycle cannot tell restoration from none", expect="FAIL")
def s_dimlock_633_norestore(run, lock):
    cycle_633(run, lock, ABSENCE, control=True)


@scenario("dimlock-desktop-replaced", "dimlock", ("SP-03", "SP-04", "DC-51"),
          "the monitor's desktop replaced while the displays sleep behind the lock screen, the "
          "displays unchanged: the nearest the guest gets to a desktop renumbered over a sleep")
def s_dimlock_desktop_replaced(run, lock):
    desktop_replaced(run, lock)


@scenario("dimlock-give-up", "dimlock", ("DC-17", "DC-18", "DC-51"),
          "behind the display-sleep lock with the monitor away past GIVE_UP_ON_DISPLAY (120 s)")
def s_dimlock_give_up(run, lock):
    cycle_633(run, lock, GIVE_UP_ABSENCE)


@scenario("unlock-probe", "real-lock", ("DC-51",),
          "lock the session and unlock it at once: proves the unlock path before anything "
          "else locks", real_lock=True)
def s_unlock_probe(run, lock):
    run.calibrate()
    try:
        lock.engage(run)
        time.sleep(3)
        run.facts["front_app_is_loginwindow"] = front_bundle() == "com.apple.loginwindow"
        run.facts["rift_displays_while_locked"] = len(rift("displays") or [])
        run.facts["window_server_displays_while_locked"] = chaos.display_count()
    finally:
        lock.release(run)
    time.sleep(3)
    judge_lock_window(run, run.ring_ms("lock"), run.ring_ms("unlock"))


@scenario("lock-quiet", "real-lock", ("DC-51",),
          "real lock, no display change: rift holds its snapshot, nothing moves, and it "
          "resumes at the unlock", real_lock=True)
def s_lock_quiet(run, lock):
    quiet_lock(run, lock, 30)


@scenario("lock-633", "real-lock", ("DC-51", "DC-01", "SP-04", "SP-05"),
          "THE reversal test: real lock; the monitor leaves and comes back on a new desktop "
          "behind it; unlock: windows and tree back on it, in one pass", real_lock=True)
def s_lock_633(run, lock):
    cycle_633(run, lock, ABSENCE)


@scenario("lock-give-up", "real-lock", ("DC-17", "DC-18", "DC-51"),
          "real lock held past GIVE_UP_ON_DISPLAY with the monitor away", real_lock=True)
def s_lock_give_up(run, lock):
    cycle_633(run, lock, GIVE_UP_ABSENCE)


@scenario("lock-desktop-replaced", "real-lock", ("SP-03", "SP-04", "DC-51"),
          "real lock; the monitor's desktop replaced with the displays unchanged; unlock",
          real_lock=True)
def s_lock_desktop_replaced(run, lock):
    desktop_replaced(run, lock)


DEFAULT_SCENARIOS = ["standby-display", "dimlock-633", "dimlock-633-norestore",
                     "dimlock-desktop-replaced", "dimlock-give-up", "gate-quiet", "gate-633",
                     "gate-633-norestore", "gate-desktop-replaced", "gate-give-up"]
DIMLOCK_SCENARIOS = ["dimlock-633", "dimlock-633-norestore", "dimlock-desktop-replaced", "dimlock-give-up"]
REAL_SCENARIOS = ["unlock-probe", "lock-quiet", "lock-633", "lock-give-up", "lock-desktop-replaced"]


# ------------------------------------------------------------ guest main

def sa_loaded() -> bool:
    return "loaded and healthy" in sh(f"{chaos.BIN}/rift sa status", timeout=30)


def capture_found() -> dict:
    return {
        "displays": chaos.display_count(),
        "monitor_attached": "state = running" in sh(f"launchctl print gui/{chaos.UID}/vdisp 2>/dev/null"),
        "textedit": bool(sh("pgrep -x TextEdit")),
        "safari": bool(sh("pgrep -x Safari")),
        "sa_loaded": sa_loaded(),
        "other_monitors": len([l for l in sh("launchctl list").splitlines() if " mon-" in l]),
    }


def leave_as_found(found: dict) -> None:
    """Both displays if it had both, the same apps, rift running on a fresh
    layout, the addition loaded: what the next harness expects to find."""
    print("--- leaving the guest as found ---", flush=True)
    SimulatedLock().ensure_released()
    if session_locked():
        print(f"    the session reads locked; waking it: {'unlocked' if wake_and_unlock() else 'STILL LOCKED'}",
              flush=True)
    sh("caffeinate -u -t 2", timeout=10)
    try:
        note = chaos.reset_between_scenarios()
        print(f"    reset: {note or 'clean'}", flush=True)
    except Exception as exc:
        print(f"    reset failed: {type(exc).__name__}: {exc}", flush=True)
    if found.get("monitor_attached"):
        try:
            chaos.plug(**PROBE)
            chaos.settle(4)
        except Violation as exc:
            print(f"    could not put the monitor back: {exc}", flush=True)
    if not found.get("textedit"):
        sh("killall TextEdit 2>/dev/null")
    if not found.get("safari"):
        sh("killall Safari 2>/dev/null")
    if found.get("sa_loaded") and not sa_loaded():
        sh(f"sudo -n {chaos.BIN}/rift sa load", timeout=90)
    time.sleep(2)
    now = capture_found()
    print(f"    found {json.dumps(found, sort_keys=True)}\n    left  {json.dumps(now, sort_keys=True)}",
          flush=True)


def guest_run(names: list, real_lock: bool) -> int:
    guard_guest()
    os.makedirs(GUEST_STATE, exist_ok=True)
    secret = read_secret() if real_lock else None
    if os.path.exists(SECRET_FILE):
        os.remove(SECRET_FILE)       # read once; never left on the guest's disk
    found = capture_found()
    env = {
        "rift_version": rift_version(),
        "macos": sh("sw_vers -productVersion"),
        "display_sizes": display_sizes(),
        "screen_lock": (sh("sysadminctl -screenLock status 2>&1").strip().splitlines() or ["?"])[-1].split("] ")[-1],
        "password_supplied": bool(secret),
        "session_locked": session_locked(),
        "rift_running": rift_alive(),
        "geometry": take_geometry(),
        "found": found,
        "scenarios": names,
    }
    print(f"standby-lock: {env['rift_version']} on macOS {env['macos']}, displays {env['display_sizes']}",
          flush=True)
    print(ENV_MARK + json.dumps(env, sort_keys=True), flush=True)
    print(f"standby-lock: Dock {env['geometry']['dock']}, visible frames "
          f"{[(f['name'], f['visible_frame']) for f in env['geometry']['visible_frames']]}", flush=True)
    if not env["rift_running"]:
        print("standby-lock: rift is not running in the guest; nothing here would measure it", flush=True)
        return 2
    if env["session_locked"] is not False:
        print("standby-lock: the guest reads as locked (or unreadable) before anything ran; stopping",
              flush=True)
        return 2
    simulated = SimulatedLock()
    simulated.ensure_released()   # a gate a dead run left shut
    real = RealLock(secret) if secret else None
    dim = DimLock()
    unlock_proven = None
    dim_proven = False
    stuck = False
    results = []
    try:
        for name in names:
            sc = SCENARIOS[name]
            run = Run(sc)
            print(f"--- {name} ({sc.kind}): {sc.doc}", flush=True)
            lock = simulated
            override = None
            try:
                if sc.real_lock:
                    if real is None:
                        raise Skip("needs the guest password (RIFT_VM_PASSWORD; see README.md)")
                    if os.path.exists(STUCK_FILE):
                        raise Skip(f"no recovery reboot is left ({STUCK_FILE} exists), so nothing locks "
                                   "the guest with a password until a person deletes that file")
                    if name != "unlock-probe" and unlock_proven is not True:
                        raise Skip("the unlock path has not been proven in this run: "
                                   "unlock-probe has to pass first")
                    lock = real
                elif name in DIMLOCK_SCENARIOS:
                    if not dim_proven:
                        raise Skip("the display-sleep unlock has not been proven in this run: "
                                   "standby-display has to raise the lock screen and take it down first")
                    lock = dim
                sc.fn(run, lock)
            except StuckLocked as exc:
                override = "ERROR"
                stuck = True
                run.notes.append(f"{exc}. The guest is behind its lock screen; no password is needed, "
                                 "any pointer move or key press takes it down. Nothing else runs.")
            except Skip as exc:
                override = "SKIP"
                run.notes.append(str(exc))
            except Invalid as exc:
                run.invalid.append(str(exc))
            except Violation as exc:
                run.failures.append(str(exc))
            except Exception as exc:
                where = traceback.extract_tb(exc.__traceback__)[-3:]
                override = "ERROR"
                run.notes.append(f"{type(exc).__name__}: {exc} at "
                                 + " <- ".join(f"{f.name}:{f.lineno}" for f in reversed(where)))
            finally:
                try:
                    lock.ensure_released()
                except Exception as exc:
                    run.notes.append(f"could not confirm the lock released: {exc}")
            alive = rift_alive()
            if not alive:
                override = "ERROR"
                run.notes.append("rift was NOT running when this scenario ended: it crashed or was "
                                 "stopped, and every verdict above is void. /tmp/rift.err ends:\n"
                                 + rift_err_tail())
            res = run.result(override)
            if name == "unlock-probe":
                unlock_proven = res["verdict"] == "PASS"
            if name == "standby-display" and not stuck:
                dim_proven = bool(((res["facts"].get("standby") or {}).get("lock_screen_raised")))
            if res["verdict"] not in ("PASS", "SKIP") and os.path.exists(run.ring_path):
                os.makedirs(chaos.TRACES, exist_ok=True)
                kept = os.path.join(chaos.TRACES, f"standby-lock-{name}.trace")
                sh(f"cp {run.ring_path} {kept}")
                res["notes"].append(f"flight recorder kept at {kept}")
            for path in (run.ring_path,):
                try:
                    os.remove(path)
                except OSError:
                    pass
            results.append(res)
            print(f"    {res['verdict']} ({res['seconds']:.0f}s)", flush=True)
            for line in res["invalid"] + res["failures"] + res["act_failures"]:
                print(f"      {line}", flush=True)
            print(RESULT_MARK + json.dumps(res, sort_keys=True), flush=True)
            if not alive:
                print(f"standby-lock: rift died during {name}; stopping the run", flush=True)
                break
            if stuck:
                print(f"\n  !!! standby-lock: the lock screen is still up after {name}; stopping the run. "
                      "No reboot: one was already used. Any user activity in the guest takes it down.",
                      flush=True)
                break
    finally:
        leave_as_found(found)
    print("\n=== standby-lock summary ===", flush=True)
    for res in results:
        tag = res["verdict"]
        if res["expect"] == "FAIL":
            tag += " (control: must FAIL)"
        print(f"  {tag:32} {res['scenario']}", flush=True)
    bad = [r for r in results if r["verdict"] in ("ERROR", "INVALID")
           or (r["expect"] == "PASS" and r["verdict"] == "FAIL")
           or (r["expect"] == "FAIL" and r["verdict"] == "PASS")]
    return 1 if bad else 0


# ------------------------------------------------------------------- host

REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
BASELINES = os.path.join(HERE, "baseline")
VM_SSH = os.path.join(REPO, "scripts", "vm-ssh")
VM_EXEC = os.path.join(REPO, "scripts", "vm-exec")


def ship_secret(secret: str) -> bool:
    """Put the unlock password in the guest as a 0600 file, through SSH's
    standard input. vm-exec's plist carries no environment, and an argument
    would show the password in `ps` on both machines; stdin shows it nowhere.
    The guest deletes the file as soon as it has read it."""
    proc = subprocess.run(
        [VM_SSH, "umask 077; mkdir -p ~/rift-harness/standby-lock && "
                 "cat > ~/rift-harness/standby-lock/unlock.secret"],
        input=secret, text=True, capture_output=True)
    return proc.returncode == 0


def unship_secret() -> None:
    subprocess.run([VM_SSH, "rm -f ~/rift-harness/standby-lock/unlock.secret"],
                   capture_output=True, text=True)


# vm-exec's own verdicts on the guest's window manager. Before a run it
# restarts a rift that is not running; after one it says so if rift died. A
# run that leaves rift dead measured nobody knows what from the moment it died.
RIFT_DEAD_AFTER = "rift is NOT running after this run"
RIFT_DEAD_BEFORE = "rift was NOT running in the guest"


def run_in_guest(names: list, real_lock: bool) -> tuple:
    """Run scenarios in the guest through vm-exec; returns
    (status, env, results, warnings)."""
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env.setdefault("HX_TIMEOUT", str(900 + 330 * len(names)))
    secret = env.pop("RIFT_VM_PASSWORD", None)
    shipped = False
    if real_lock:
        if not secret:
            print("standby-lock: --real-lock needs RIFT_VM_PASSWORD in this shell's environment; "
                  "the real-lock scenarios will SKIP")
        elif ship_secret(secret):
            shipped = True
        else:
            print("standby-lock: could not put the password in the guest; the real-lock scenarios will SKIP")
    cmd = [VM_EXEC, "--push", HERE, os.path.join(HERE, "run.py"), "--guest", "run"]
    cmd += (["--real-lock"] if real_lock else []) + names
    print(f"standby-lock: {' '.join(os.path.relpath(c, REPO) if c.startswith(REPO) else c for c in cmd)} "
          f"(HX_LOCK_WAIT={env['HX_LOCK_WAIT']}, HX_TIMEOUT={env['HX_TIMEOUT']})", flush=True)
    info, results, warnings = None, {}, {"rift_dead_after": False, "rift_dead_before": False}
    try:
        proc = subprocess.Popen(cmd, cwd=REPO, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            # vm-exec can print a line it caught half-written and then the
            # whole of it; a half line is not JSON, and the whole one wins.
            if line.startswith(RESULT_MARK):
                try:
                    res = json.loads(line[len(RESULT_MARK):])
                    results[res["scenario"]] = res
                except ValueError:
                    pass
                continue
            if line.startswith(ENV_MARK):
                try:
                    info = json.loads(line[len(ENV_MARK):])
                except ValueError:
                    pass
                continue
            if RIFT_DEAD_AFTER in line:
                warnings["rift_dead_after"] = True
            if RIFT_DEAD_BEFORE in line:
                warnings["rift_dead_before"] = True
            sys.stdout.write(line)
            sys.stdout.flush()
        proc.wait()
    finally:
        if shipped:
            unship_secret()
    return proc.returncode, info, [results[n] for n in names if n in results], warnings


def failed_run(warnings: dict) -> bool:
    """A run that left rift dead is a failed run, whatever its verdicts say."""
    if warnings.get("rift_dead_after"):
        print("\nstandby-lock: FAILED RUN: vm-exec reports rift NOT running after it. Nothing from "
              "this run is recorded or compared; if a scenario above was the last to run before the "
              "death, that scenario crashed rift, which is a finding (see /tmp/rift.err in the guest).")
        return True
    if warnings.get("rift_dead_before"):
        print("standby-lock: (vm-exec found rift dead before this run and restarted it; the run "
              "itself started on a fresh rift)")
    return False


def version_dir(info: dict) -> str:
    return (info or {}).get("rift_version", "unknown").replace("rift ", "", 1).strip() or "unknown"


def write_baseline(info: dict, results: list) -> str:
    target = os.path.join(BASELINES, version_dir(info))
    os.makedirs(target, exist_ok=True)
    manifest_path = os.path.join(target, "MANIFEST.json")
    manifest = {}
    if os.path.exists(manifest_path):
        with open(manifest_path) as fh:
            manifest = json.load(fh)
    scenarios = dict(manifest.get("scenarios") or {})
    for res in results:
        with open(os.path.join(target, f"{res['scenario']}.json"), "w") as fh:
            json.dump(res, fh, indent=2, sort_keys=True)
            fh.write("\n")
        scenarios[res["scenario"]] = res["verdict"]
    manifest.update({
        "rift_version": info.get("rift_version"),
        "macos": info.get("macos"),
        "display_sizes": info.get("display_sizes"),
        "screen_lock": info.get("screen_lock"),
        "geometry_at_start": info.get("geometry"),
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "recorded_at_unix": int(time.time()),
        "scenarios": scenarios,
    })
    with open(manifest_path, "w") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return target


def newest_baseline():
    best, when = None, -1
    if not os.path.isdir(BASELINES):
        return None
    for name in os.listdir(BASELINES):
        path = os.path.join(BASELINES, name, "MANIFEST.json")
        if not os.path.exists(path):
            continue
        with open(path) as fh:
            stamp = json.load(fh).get("recorded_at_unix", 0)
        if stamp > when:
            best, when = os.path.join(BASELINES, name), stamp
    return best


def load_baseline(path: str) -> tuple:
    with open(os.path.join(path, "MANIFEST.json")) as fh:
        manifest = json.load(fh)
    results = {}
    for name in manifest.get("scenarios") or {}:
        p = os.path.join(path, f"{name}.json")
        if os.path.exists(p):
            with open(p) as fh:
                results[name] = json.load(fh)
    return manifest, results


def flatten(facts, prefix="") -> dict:
    out = {}
    for key, value in (facts or {}).items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(flatten(value, name + "."))
        else:
            out[name] = value
    return out


def compare(manifest: dict, old: dict, info: dict, new: list) -> list:
    """Findings as (level, scenario, text). REGRESSION fails --check;
    UNMEASURED makes it exit 2; REVIEW and NOTE are for a person to read."""
    findings = []
    if sorted(manifest.get("display_sizes") or []) != sorted((info or {}).get("display_sizes") or []):
        return [("UNMEASURED", "*", f"display sizes differ: baseline {manifest.get('display_sizes')}, "
                 f"now {(info or {}).get('display_sizes')}; recordings from different displays "
                 "are not compared")]
    dock_was = ((manifest.get("geometry_at_start") or {}).get("dock")) or {}
    dock_now = (((info or {}).get("geometry") or {}).get("dock")) or {}
    if dock_was and dock_now and dock_was != dock_now:
        findings.append(("NOTE", "*", f"the Dock differs from the baseline's ({dock_was} -> {dock_now}): "
                         "visible frames differ, so geometry is not comparable; these verdicts are "
                         "structural and still are"))
    for res in new:
        name = res["scenario"]
        was = old.get(name)
        verdict = res["verdict"]
        reasons = res["invalid"] + res["failures"] + res["act_failures"] + res["notes"][:1]
        if verdict in ("INVALID", "ERROR", "SKIP"):
            findings.append(("UNMEASURED", name, f"{verdict}: " + ("; ".join(reasons) or "no reason given")))
            continue
        if res.get("expect") == "FAIL":
            findings.append(control_finding(res))
            continue
        if was is None:
            findings.append(("REVIEW", name, f"{verdict}, with no baseline to compare"))
            continue
        before = was["verdict"]
        if before == "PASS" and verdict == "FAIL":
            findings.append(("REGRESSION", name, "passed in the baseline, fails now:\n        "
                             + "\n        ".join(res["failures"] + res["act_failures"])))
        elif before == "FAIL" and verdict == "PASS":
            findings.append(("REVIEW", name, "failed in the baseline and passes now"))
        elif before == "FAIL" and verdict == "FAIL":
            kinds_was = {normalise(t) for t in was["failures"] + was["act_failures"]}
            kinds_now = {normalise(t) for t in res["failures"] + res["act_failures"]}
            if kinds_now - kinds_was:
                findings.append(("REGRESSION", name, "fails in a new way:\n        "
                                 + "\n        ".join(t for t in res["failures"] + res["act_failures"]
                                                     if normalise(t) not in kinds_was)))
            else:
                findings.append(("NOTE", name, "still fails as it did in the baseline"))
        elif before in ("INVALID", "ERROR", "SKIP"):
            findings.append(("REVIEW", name, f"{verdict} now; the baseline could not measure it ({before})"))
        a, b = flatten(was.get("facts")), flatten(res.get("facts"))
        for key in sorted(set(a) | set(b)):
            if a.get(key) != b.get(key):
                findings.append(("REVIEW", name, f"{key}: {a.get(key)!r} -> {b.get(key)!r}"))
    return findings


def control_finding(res: dict) -> tuple:
    """What the negative control says about the cycle it controls.

    It has to fail on the end state for a pass of the real cycle to mean the
    fork's restoration did the work. Failing only on the record's acts says
    the end state came back whole without it, so the end-state checks of the
    real cycle cannot tell restoration from none in this guest, and only its
    act checks can."""
    name = res["scenario"]
    if res["verdict"] == "PASS":
        return ("UNMEASURED", name, "the negative control passed: with restoration off the cycle "
                "still came back whole and in one pass, so this cycle cannot tell the fork from upstream")
    if res["failures"]:
        return ("NOTE", name, "the negative control failed on the end state, as it must")
    if res["act_failures"]:
        cycle = name.replace("-norestore", "")
        return ("REVIEW", name, "the negative control failed only on the record's acts: with "
                "restoration off the end state still came back whole, so in this guest the end-state "
                f"checks of {cycle} cannot tell restoration from none, and only its act checks can")
    return ("UNMEASURED", name, f"the negative control did not run to a verdict ({res['verdict']})")


def print_results(results: list) -> None:
    print("\n=== standby-lock ===")
    for res in results:
        tag = res["verdict"] + (" (control, must FAIL)" if res.get("expect") == "FAIL" else "")
        print(f"  {tag:30} {res['scenario']:24} {res['seconds']:.0f}s")
        for line in res["invalid"] + res["failures"] + res["act_failures"]:
            print(f"      {line}")


def host_baseline(names: list, real_lock: bool) -> int:
    status, info, results, warnings = run_in_guest(names, real_lock)
    if failed_run(warnings):
        print_results(results)
        return 2
    if info is None or not results:
        print(f"standby-lock: the guest produced no results (exit {status})")
        return 2
    target = write_baseline(info, results)
    print_results(results)
    print(f"\nstandby-lock: wrote {os.path.relpath(target, REPO)}")
    failing = [r["scenario"] for r in results if r.get("expect") == "PASS" and r["verdict"] == "FAIL"]
    if failing:
        print(f"standby-lock: the current build FAILS {', '.join(failing)}. That is a finding, recorded "
              "as this build's behaviour; read the failures above before trusting a later pass.")
    control = [r for r in results if r.get("expect") == "FAIL" and r["verdict"] == "PASS"]
    for r in results:
        if r.get("expect") == "FAIL":
            level, _, text = control_finding(r)
            print(f"standby-lock: {level}: {text}")
    unmeasured = [r["scenario"] for r in results if r["verdict"] in ("INVALID", "ERROR")]
    if unmeasured:
        print(f"standby-lock: could not measure {', '.join(unmeasured)}")
        return 2
    return 1 if failing or control else 0


def host_check(names: list, real_lock: bool) -> int:
    against = newest_baseline()
    if against is None:
        print("standby-lock: no baseline; run --baseline first")
        return 2
    manifest, old = load_baseline(against)
    status, info, results, warnings = run_in_guest(names, real_lock)
    if failed_run(warnings):
        print_results(results)
        return 2
    if info is None or not results:
        print(f"standby-lock: the guest produced no results (exit {status})")
        return 2
    print_results(results)
    print(f"\nstandby-lock: {info.get('rift_version')} against {os.path.basename(against)}")
    findings = compare(manifest, old, info, results)
    for level, name, text in findings:
        print(f"  {level:10} {name}: {text}")
    if any(level == "REGRESSION" for level, _, _ in findings):
        return 1
    if any(level == "UNMEASURED" for level, _, _ in findings):
        return 2
    return 0


def host_probe() -> int:
    """What the guest can do, read without the VM lock: nothing here mutates."""
    script = r'''
B=~/rift-harness/bin
echo "macos=$(sw_vers -productVersion) ($(sw_vers -buildVersion))"
echo "rift=$($B/rift --version 2>&1)"
echo "hypervisor=$(sysctl -n kern.hv_vmm_present)"
test -x "/System/Library/CoreServices/Menu Extras/User.menu/Contents/Resources/CGSession" && echo "cgsession=present" || echo "cgsession=absent"
/usr/bin/python3 -I -c 'import ctypes; l=ctypes.CDLL("/System/Library/PrivateFrameworks/login.framework/Versions/Current/login"); print("SACLockScreenImmediate=" + ("present" if hasattr(l, "SACLockScreenImmediate") else "absent"))' 2>&1
echo "screen_lock=$(sysadminctl -screenLock status 2>&1 | tail -1 | sed 's/.*] //')"
echo "displaysleep=$(pmset -g | awk '/ displaysleep /{print $2}')"
ioreg -n Root -d1 -a | /usr/bin/python3 -I -c 'import plistlib,sys; r=plistlib.loads(sys.stdin.buffer.read()); u=[x for x in r.get("IOConsoleUsers",[]) if x.get("kCGSSessionOnConsoleKey")]; print("locked=" + str(bool(r.get("IOConsoleLocked")) or any(x.get("CGSSessionScreenIsLocked") for x in u)) + " console_user=" + (u[0].get("kCGSSessionUserNameKey","?") if u else "none"))'
echo "front=$(lsappinfo info -only bundleid "$(lsappinfo front)" | sed -n 's/.*bundleID="\([^"]*\)".*/\1/p')"
sudo -n true 2>/dev/null && echo "sudo=passwordless" || echo "sudo=needs a password"
echo "autologin=$(sudo -n defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null || echo none)"
echo "sa=$($B/rift sa status 2>&1 | head -1)"
echo "monitor=$(launchctl print gui/$(id -u)/vdisp 2>/dev/null | awk '/state = /{print $3; exit}') ($(tr -d '\n' < ~/Library/LaunchAgents/vdisp.plist | sed -n 's/.*vdisp<\/string><string>\([0-9]*\)<\/string>[^<]*<string>\([0-9]*\)<\/string>[^<]*<string>\([0-9a-fx]*\)<\/string>.*/\1x\2 serial \3/p'))"
$B/dtool list | sed 's/^/display: /'
$B/dtool spaces | sed 's/^/desktops: /'
'''
    proc = subprocess.run([VM_SSH, script], capture_output=True, text=True)
    print(proc.stdout.rstrip())
    if proc.returncode:
        print(proc.stderr.rstrip())
    print(f"password supplied on this host: {bool(os.environ.get('RIFT_VM_PASSWORD'))}")
    return proc.returncode


# ---------------------------------------------------------------- selftest

def _snap(layout: dict) -> dict:
    """A chaos-shaped snapshot from {display: {desktop: (mode, [window ids], shown)}}.
    Leaves are `pid:idx` with idx the window-server id, as rift names them."""
    displays, windows, shapes = [], {}, {}
    for n, (uuid, desktops) in enumerate(layout.items(), 1):
        shown = next((sid for sid, (_, _, s) in desktops.items() if s), None)
        displays.append({"uuid": uuid, "screen_id": n, "space": shown,
                         "space_ids": list(desktops), "name": uuid,
                         "frame": {"origin": {"x": 0, "y": 0}, "size": {"width": 100, "height": 100}}})
        for sid, (mode, members, _) in desktops.items():
            for ident in members:
                windows[ident] = (sid, "Safari" if ident.startswith("2") else "TextEdit", True,
                                  (0, 0, 10, 10), (0, 0))
            kind = "vertical_stack" if mode == "stack" else "horizontal"
            shapes[sid] = {"mode": mode, "floating": 0, "tree": {
                "type": "container", "layout": kind,
                "children": [{"type": "window", "window": f"900:{i}", "children": []} for i in members]}}
    return {"displays": displays, "windows": windows, "shapes": shapes, "workspace_total": 3}


def _ring(acts=(), snaps=()) -> dict:
    return {"dumped_at_ms": 99999,
            "acts": [(ms, kind, detail) for ms, kind, detail in acts],
            "evs": [(ms, "SpaceStateChanged", data) for ms, data in snaps]}


def selftest_offline() -> list:
    """Each case states what the check must say; a check that stays quiet
    where it should fail is reported, which is the point of running this."""
    problems = []

    def expect(label, got, want):
        ok = bool(got) == want
        print(f"  {'ok  ' if ok else 'BAD '} {label}" + ("" if ok else f"  (got {got!r})"))
        if not ok:
            problems.append(label)

    M, P = "MAIN-0000-0000", "PROBE-000-0000"
    base = _snap({M: {4: ("bsp", ["101", "102", "103"], True), 5: ("bsp", [], False)},
                  P: {13: ("stack", ["201", "202"], True)}})
    print("judge_return:")
    expect("an identical state passes", judge_return(base, base, "t"), False)
    renumbered = _snap({M: {4: ("bsp", ["101", "102", "103"], True), 5: ("bsp", [], False)},
                        P: {31: ("stack", ["201", "202"], True)}})
    expect("a return on a new desktop id with the tree carried over passes",
           judge_return(base, renumbered, "t"), False)
    stayed = _snap({M: {4: ("bsp", ["101", "102", "103", "201", "202"], True)},
                    P: {31: ("bsp", [], True)}})
    out = judge_return(base, stayed, "t")
    expect("issue 633 itself (windows stay on the built-in) fails", out, True)
    expect("... and says which window is on the wrong display", any("is now on" in t for t in out), True)
    fresh = _snap({M: {4: ("bsp", ["101", "102", "103"], True), 5: ("bsp", [], False)},
                   P: {31: ("bsp", ["201", "202"], True)}})
    out = judge_return(base, fresh, "t")
    expect("a stack that comes back bsp (SP-03's signature) fails", out, True)
    expect("... as a tree not carried over", any("not carried over" in t for t in out), True)
    swapped = _snap({M: {4: ("bsp", ["101", "102", "103"], True), 5: ("bsp", [], False)},
                     P: {31: ("stack", ["202", "201"], True)}})
    expect("slots swapped fail", any("reordered" in t for t in judge_return(base, swapped, "t")), True)
    lost = _snap({M: {4: ("bsp", ["101", "102", "103"], True)}, P: {31: ("stack", ["201"], True)}})
    expect("a lost window fails", any("no desktop at all" in t for t in judge_return(base, lost, "t")), True)
    floated = json.loads(json.dumps(renumbered))
    floated["windows"] = {k: tuple(v) for k, v in floated["windows"].items()}
    floated["shapes"] = {int(k): v for k, v in floated["shapes"].items()}
    floated["windows"]["202"] = (31, "Safari", False, (0, 0, 10, 10), (0, 0))
    expect("a tiled window come back floating fails",
           any("floating" in t for t in judge_return(base, floated, "t")), True)

    hidden = _snap({M: {4: ("bsp", ["101", "102", "103"], True), 5: ("bsp", [], False)},
                    P: {31: ("stack", ["201", "202"], False), 32: ("bsp", [], True)}})
    expect("a monitor back showing a blank desktop beside its windows (DC-54) fails",
           any("no display shows" in t for t in judge_return(base, hidden, "t")), True)

    print("judge_gate:")
    lock, unlock = 1000, 21000
    shut = [(1500, "screen_refresh", ["buffered", False, True, True])]
    opened = [(unlock + 900, {"screens": [1, 2], "releases_lifecycle_refresh_quarantine": True})]
    facts, invalid = judge_gate(_ring(shut, opened), lock, unlock)
    expect("a gate shut for the lock and opened at the unlock is valid", invalid, False)
    facts, invalid = judge_gate(_ring((), opened), lock, unlock)
    expect("a release at the unlock alone proves the gate was shut", invalid, False)
    facts, invalid = judge_gate(_ring(), lock, unlock)
    expect("no sign of the gate at all is INVALID", invalid, True)
    early = [(6000, {"screens": [1, 2], "releases_lifecycle_refresh_quarantine": True})]
    facts, invalid = judge_gate(_ring(shut, early), lock, unlock)
    expect("a gate an app activation opened mid-lock is INVALID",
           any("before the unlock" in t for t in invalid), True)
    facts, invalid = judge_gate(_ring(shut), lock, unlock)
    expect("a gate that never opened after the unlock is INVALID", invalid, True)

    print("judge_one_pass:")
    good = [(4000, "record_members", {"missing": [], "recorded": 5}), (16000, "reconcile", [1, 2, 0, 1]),
            (16100, "pass_done", ["Back", 1])]
    expect("one recorded departure, one reconcile and one Back pass is clean",
           judge_one_pass(_ring(good), 3000, 15000, 30000)[1], False)
    twice = good + [(19000, "pass_done", ["Back", 1])]
    expect("two Back passes fail", judge_one_pass(_ring(twice), 3000, 15000, 30000)[1], True)
    expect("no departure record fails", judge_one_pass(_ring(good[1:]), 3000, 15000, 30000)[1], True)
    blind = [(4000, "record_members", {"missing": [311], "recorded": 4})] + good[1:]
    expect("a record that missed a window fails", judge_one_pass(_ring(blind), 3000, 15000, 30000)[1], True)
    expect("no return pass fails", judge_one_pass(_ring(good[:1]), 3000, 15000, 30000)[1], True)

    print("compare:")
    sizes = ["1920x1080", "2147x1168"]
    manifest = {"display_sizes": sizes}
    info = {"display_sizes": sizes}

    def res(name, verdict, expect_="PASS", failures=(), facts=None):
        return {"scenario": name, "verdict": verdict, "expect": expect_, "failures": list(failures),
                "act_failures": [], "invalid": [], "notes": [], "facts": facts or {}}

    old = {"gate-633": res("gate-633", "PASS", facts={"gate": {"engaged": True}})}
    f = compare(manifest, old, info, [res("gate-633", "FAIL", failures=["t: Safari 201 was on display x"])])
    expect("PASS -> FAIL is a REGRESSION", [x for x in f if x[0] == "REGRESSION"], True)
    f = compare(manifest, old, info, [res("gate-633", "PASS", facts={"gate": {"engaged": False}})])
    expect("a changed fact is a REVIEW, not a REGRESSION",
           [x for x in f if x[0] == "REVIEW"] and not [x for x in f if x[0] == "REGRESSION"], True)
    f = compare(manifest, {}, info, [res("gate-633-norestore", "PASS", "FAIL")])
    expect("a negative control that passes is UNMEASURED", [x for x in f if x[0] == "UNMEASURED"], True)
    acts_only = res("gate-633-norestore", "FAIL", "FAIL")
    acts_only["act_failures"] = ["no return pass after the monitor came back"]
    f = compare(manifest, {}, info, [acts_only])
    expect("a control that fails only on acts says the end state cannot discriminate",
           [x for x in f if x[0] == "REVIEW" and "only on the record's acts" in x[2]], True)
    f = compare(manifest, {}, info, [res("gate-633-norestore", "FAIL", "FAIL", failures=["t: x is now on y"])])
    expect("a control that fails on the end state is the discriminating case",
           [x for x in f if x[0] == "NOTE" and "end state" in x[2]], True)
    f = compare({"display_sizes": ["1216x800"]}, old, info, [res("gate-633", "PASS")])
    expect("different display sizes refuse to compare", [x for x in f if x[0] == "UNMEASURED"], True)
    known = {"gate-633": res("gate-633", "FAIL", failures=["t: Safari 201 was on display ab12cd34"])}
    f = compare(manifest, known, info, [res("gate-633", "FAIL", failures=["t: Safari 377 was on display 99ffee00"])])
    expect("the same failure with other ids is not new", [x for x in f if x[0] == "REGRESSION"], False)
    f = compare(manifest, known, info, [res("gate-633", "FAIL", failures=["t: desktop 5 came back in bsp"])])
    expect("a failure of a new kind is a REGRESSION", [x for x in f if x[0] == "REGRESSION"], True)

    geo_was = {"display_sizes": sizes, "geometry_at_start": {"dock": {"orientation": "bottom", "autohide": "0"}}}
    geo_now = {"display_sizes": sizes, "geometry": {"dock": {"orientation": "left", "autohide": "0"}}}
    f = compare(geo_was, old, geo_now, [res("gate-633", "PASS", facts={"gate": {"engaged": True}})])
    expect("a moved Dock is noted, and the structural verdicts still compare",
           [x for x in f if x[0] == "NOTE" and "Dock" in x[2]] and not [x for x in f if x[0] in ("UNMEASURED", "REGRESSION")], True)

    print("vm-exec's warnings:")
    with open(os.path.join(REPO, "scripts", "vm-exec")) as fh:
        vm_exec = fh.read()
    expect("vm-exec still prints the rift-dead-after warning this harness reads",
           RIFT_DEAD_AFTER in vm_exec, True)
    expect("... and the restarted-before one", RIFT_DEAD_BEFORE in vm_exec, True)
    expect("a run that left rift dead is a failed run", failed_run({"rift_dead_after": True}), True)
    expect("one that found it dead and restarted it first is not",
           failed_run({"rift_dead_before": True}), False)

    print("overlaps_that_count:")

    class _Sampler:
        def persisted(self):
            return [("Safari 201 (0,0 9x9) and Safari 202 (0,0 9x9) overlap by 9x9px from +0.1s", 8.0),
                    ("TextEdit 101 (0,0 9x9) and TextEdit 102 (4,4 9x9) overlap by 5x5px from +1.0s", 2.0)]
    kept = overlaps_that_count(_Sampler(), base)
    expect("a stack's members drawn at one frame are not overlap", any("Safari" in t for t, _ in kept), False)
    expect("two tiles overlapping for two seconds are", any("TextEdit" in t for t, _ in kept), True)

    print("parse_mon:")
    sample = ("     312ms display=2          online=1 flags=0x00000221 REMOVE|DISABLED|DESKTOP_SHAPE_CHANGED\n"
              "monitoring 60s (online=2 at start)\n")
    expect("dtool mon lines parse", [f for _, _, fl in parse_mon(sample) for f in fl if f == "REMOVE"], True)

    sys.path.insert(0, HERE)
    import spec  # noqa: E402
    print("spec:")
    problems += spec.selftest(expect)
    return problems


def host_selftest(live: bool) -> int:
    problems = selftest_offline()
    if live:
        print("\nlive: the negative control in the guest")
        status, info, results, warnings = run_in_guest(["gate-633-norestore"], False)
        verdict = results[0]["verdict"] if results else None
        if failed_run(warnings):
            verdict = "FAILED RUN (rift dead after it)"
        print(f"  gate-633-norestore: {verdict}")
        if verdict != "FAIL":
            problems.append(f"the live negative control did not fail ({verdict})")
    print(f"\nstandby-lock selftest: {'all checks failed when they should' if not problems else 'PROBLEMS: ' + '; '.join(problems)}")
    return 1 if problems else 0


# ------------------------------------------------------------------ main

def main(argv: list) -> int:
    if argv[:1] == ["--guest"]:
        rest = argv[1:]
        if rest[:1] != ["run"]:
            print("usage: run.py --guest run [--real-lock] [SCENARIO ...]", file=sys.stderr)
            return 2
        rest = rest[1:]
        real = "--real-lock" in rest
        names = [n for n in rest if n != "--real-lock"]
        if not names:
            names = (["unlock-probe"] + [n for n in REAL_SCENARIOS if n != "unlock-probe"] if real else []) \
                + DEFAULT_SCENARIOS
        unknown = [n for n in names if n not in SCENARIOS]
        if unknown:
            print(f"unknown scenario(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        if real and any(SCENARIOS[n].real_lock for n in names) and names[0] != "unlock-probe":
            names = ["unlock-probe"] + [n for n in names if n != "unlock-probe"]
        if any(n in DIMLOCK_SCENARIOS for n in names):
            # The display-sleep unlock is proven by standby-display, so it
            # goes first whenever anything depends on it.
            names = ["standby-display"] + [n for n in names if n != "standby-display"]
        return guest_run(names, real)

    import argparse
    parser = argparse.ArgumentParser(description="standby-lock regression harness (host side)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--probe", action="store_true")
    mode.add_argument("--baseline", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--selftest", action="store_true")
    parser.add_argument("--live", action="store_true", help="with --selftest: run the negative control in the guest")
    parser.add_argument("--real-lock", action="store_true", help="add the real-lock scenarios (needs RIFT_VM_PASSWORD)")
    parser.add_argument("scenarios", nargs="*")
    args = parser.parse_args(argv)
    if args.list:
        for name, sc in SCENARIOS.items():
            tag = sc.kind + (", must FAIL" if sc.expect == "FAIL" else "")
            print(f"  {name:24} [{tag}] {', '.join(sc.covers)}\n      {sc.doc}")
        return 0
    if args.probe:
        return host_probe()
    if args.selftest:
        return host_selftest(args.live)
    names = args.scenarios or ((REAL_SCENARIOS if args.real_lock else []) + DEFAULT_SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    if args.baseline:
        return host_baseline(names, args.real_lock)
    return host_check(names, args.real_lock)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
