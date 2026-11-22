#!/usr/bin/env python3
"""
performance -- what rift costs in time and machine, recorded with noise bands.

One file with two halves, because vm-exec pushes one script into the guest:

  on the host   run.py --baseline [--part rest|load]
                run.py --check    [--part rest|load] [--against VERSION]
                run.py --selftest | --selftest-live
                run.py --bands | --judge FILE... | --pull GUEST_PATH [--baseline]
      drives the guest through scripts/vm-exec (which takes the shared lock),
      fetches the JSON the guest wrote, and judges it against
      baseline/<version>/bands.json.

  in the guest  run.py --measure rest,load [--mode baseline|check] [--quick]
      does the measuring inside the Aqua session vm-exec runs it in (both
      parts in one locked run, one setup), and writes one JSON result per
      part under ~/rift-harness/perf-results/<version>/.

Every number here is a distribution, not a reading: per-second rates over a
sampled window, or one latency per repeated operation. A baseline is two or
more sittings of every part; a metric's band comes from how far its medians
moved between those repeats (see README.md, "Noise bands"). --check reports a
finding only when a median leaves its band, and says which way: "slower" is a
regression, "faster" is for review.

Python 3.9, standard library only: the guest has nothing else.
"""
import argparse
import ctypes
import random
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time

HARNESS = os.path.dirname(os.path.abspath(__file__))
SCHEMA = 1

# ====================================================================== shared

def median(xs):
    return statistics.median(xs) if xs else None


def pct(xs, q):
    """Nearest-rank percentile: with twenty samples the p90 is the eighteenth,
    a value that actually happened rather than an interpolation between two."""
    if not xs:
        return None
    s = sorted(xs)
    return s[max(0, min(len(s) - 1, math.ceil(q * len(s)) - 1))]


def summary(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return {"n": 0, "median": None, "p90": None, "max": None, "min": None}
    return {"n": len(xs), "median": median(xs), "p90": pct(xs, 0.9),
            "max": max(xs), "min": min(xs)}


def boot_sd(xs, rounds=400, seed=7):
    """The standard deviation of the median of `xs` under resampling: how far
    this run's median could have landed by the luck of its own samples."""
    if len(xs) < 3:
        return 0.0
    rnd = random.Random(seed)
    meds = [median([rnd.choice(xs) for _ in xs]) for _ in range(rounds)]
    return statistics.pstdev(meds)


def derive(res):
    """Metrics computed from a result's stored samples rather than in the
    guest, so a rule learnt after a sitting applies to it too. The idle
    windows are stored one chunk each; rift settles three minutes after a
    start, between the first window and the last."""
    m = res.get("metrics") or {}
    for src_name, stem in (("idle.footprint_ex_ring_mb", "idle.footprint"), ("idle.rss_ex_ring_mb", "idle.rss")):
        chunks = (m.get(src_name) or {}).get("chunks") or []
        if len(chunks) >= 2 and f"{stem}_early_mb" not in m:
            for suffix, chunk in (("early", chunks[0]), ("settled", chunks[-1])):
                d = {"unit": "MB", "chunks": [list(chunk)]}
                d.update(summary(chunk))
                d["noise"] = 3.0 * boot_sd(chunk)
                m[f"{stem}_{suffix}_mb"] = d
    return res


def pooled(metric):
    return [x for chunk in metric.get("chunks", []) for x in chunk if x is not None]


def fmt(v, unit=""):
    if v is None:
        return "-"
    if isinstance(v, float):
        a = abs(v)
        s = f"{v:.0f}" if a >= 100 else f"{v:.1f}" if a >= 10 else f"{v:.2f}" if a >= 1 else f"{v:.3f}"
    else:
        s = str(v)
    return s + (unit if unit and unit not in ("count",) else "")


# The metrics a check judges, and what a change in each means. `better` is the
# direction that is an improvement; "equal" is a shape (a count the build
# decides, like how many events the tap swallows), where any change is for
# review. The floors are the least a median may move before it is a finding
# whatever the repeats said: `abs` is about the measurement's resolution (the
# flight recorder stamps whole milliseconds, a rift-cli round trip jitters by
# a few), `rel` about what is worth anyone's time. README.md gives the reason
# for each.
SPEC = {
    # idle: four tiled windows, nothing happening
    "idle.cpu_pct":            dict(unit="%", better="lower", abs=0.05, rel=0.30),
    "idle.cpu_pct_window":     dict(unit="%", better="lower", abs=0.05, rel=0.30),
    "idle.ps_cpu":             dict(unit="%", better="lower", abs=0.10, rel=0.40),
    # Raw RSS and footprint are recorded but not judged: the flight recorder's
    # ring is up to 32 MB of them and fills with rift's history, not its build.
    # Nor are the ring-corrected figures pooled over the three idle windows:
    # rift's footprint drops from about 30 MB to about 14 MB some three
    # minutes after a start, in the middle of the second window, so the pooled
    # median sits on the step. The first window (before it) and the last
    # (after it) are judged instead; see `derive`.
    "idle.footprint_early_mb": dict(unit="MB", better="lower", abs=1.5, rel=0.10),
    "idle.footprint_settled_mb": dict(unit="MB", better="lower", abs=1.5, rel=0.10),
    "idle.rss_early_mb":       dict(unit="MB", better="lower", abs=2.0, rel=0.10),
    "idle.rss_settled_mb":     dict(unit="MB", better="lower", abs=2.0, rel=0.10),
    "idle.wakeups_per_s":      dict(unit="/s", better="lower", abs=2.0, rel=0.30),
    "idle.csw_per_s":          dict(unit="/s", better="lower", abs=5.0, rel=0.30),
    "idle.mach_msgs_per_s":    dict(unit="/s", better="lower", abs=5.0, rel=0.30),
    "idle.ring_kb_per_min":    dict(unit="KB", better="lower", abs=4.0, rel=0.30),
    "idle.ring_lines_per_min": dict(unit="count", better="lower", abs=20, rel=0.30),
    # the event tap
    "tap.consumed_key_us":     dict(unit="us", better="lower", abs=30, rel=0.30),
    "tap.consumed_drag_us":    dict(unit="us", better="lower", abs=30, rel=0.30),
    "tap.consumed_button_us":  dict(unit="us", better="lower", abs=100, rel=0.40),
    "tap.slow_passed":         dict(unit="count", better="lower", abs=3, rel=0.50),
    # The least share of any type of event posted to be consumed (the hotkey's
    # KeyDowns, the modifier drag's press, samples and release) that was.
    "tap.consumed_share":      dict(unit="share", better="higher", abs=0.05, rel=0.0),
    "tap.hotkey_to_command_ms": dict(unit="ms", better="lower", abs=2.0, rel=0.50),
    # one arrange: a bsp<->stack toggle of four windows
    "arrange.cli_ms":          dict(unit="ms", better="lower", abs=3.0, rel=0.30),
    "arrange.dispatch_ms":     dict(unit="ms", better="lower", abs=2.0, rel=0.50),
    "arrange.span_ms":         dict(unit="ms", better="lower", abs=3.0, rel=0.40),
    "arrange.total_ms":        dict(unit="ms", better="lower", abs=4.0, rel=0.30),
    "ax.write_ack_ms":         dict(unit="ms", better="lower", abs=2.0, rel=0.40),
    # a window appearing, tiled on arrival
    "appear.ws_to_write_ms":   dict(unit="ms", better="lower", abs=10.0, rel=0.30),
    "appear.created_to_write_ms": dict(unit="ms", better="lower", abs=10.0, rel=0.30),
    "appear.open_to_write_ms": dict(unit="ms", better="lower", abs=30.0, rel=0.30),
    # desktop switches through the scripting addition
    "switch.cli_ms":           dict(unit="ms", better="lower", abs=5.0, rel=0.30),
    "switch.seen_after_return_ms": dict(unit="ms", better="lower", abs=8.0, rel=0.50),
    "switch.total_ms":         dict(unit="ms", better="lower", abs=8.0, rel=0.30),
    "switch.ring_ms":          dict(unit="ms", better="lower", abs=4.0, rel=0.40),
    # the layout loop
    "loop.cpu_pct":            dict(unit="%", better="lower", abs=0.5, rel=0.25),
    "loop.cpu_ms_per_op":      dict(unit="ms", better="lower", abs=0.2, rel=0.25),
    "loop.op_cli_ms":          dict(unit="ms", better="lower", abs=3.0, rel=0.30),
    "loop.footprint_ex_ring_mb": dict(unit="MB", better="lower", abs=1.5, rel=0.10),
    "loop.footprint_growth_ex_ring_mb": dict(unit="MB", better="lower", abs=1.0, rel=0.50),
    "loop.wakeups_per_s":      dict(unit="/s", better="lower", abs=10.0, rel=0.30),
    "loop.mach_msgs_per_s":    dict(unit="/s", better="lower", abs=50.0, rel=0.30),
    "loop.ring_kb_per_min":    dict(unit="KB", better="lower", abs=20.0, rel=0.30),
    "loop.write_ack_ms":       dict(unit="ms", better="lower", abs=2.0, rel=0.40),
    # display plug and unplug
    "churn.cpu_pct":           dict(unit="%", better="lower", abs=0.5, rel=0.30),
    "churn.cpu_s_per_cycle":   dict(unit="s", better="lower", abs=0.02, rel=0.30),
    "churn.attach_seen_ms":    dict(unit="ms", better="lower", abs=50.0, rel=0.40),
    "churn.detach_seen_ms":    dict(unit="ms", better="lower", abs=50.0, rel=0.40),
    "churn.footprint_growth_ex_ring_mb": dict(unit="MB", better="lower", abs=1.0, rel=0.50),
    # restart
    "startup.ipc_ms":          dict(unit="ms", better="lower", abs=60.0, rel=0.30),
    "startup.status_ms":       dict(unit="ms", better="lower", abs=60.0, rel=0.30),
    "startup.adopted_ms":      dict(unit="ms", better="lower", abs=80.0, rel=0.30),
    "startup.restored_ms":     dict(unit="ms", better="lower", abs=100.0, rel=0.30),
    "startup.cpu_s_10s":       dict(unit="s", better="lower", abs=0.03, rel=0.30),
    "startup.footprint_mb_10s": dict(unit="MB", better="lower", abs=1.0, rel=0.10),
}

# Shapes: decided by the build, the same every run, so any change is a finding
# for review whichever way it goes.
SHAPES = {
    "tap.consumed": "the event types the tap swallowed, by phase",
    "arrange.writes_per_op": "frames written per bsp<->stack toggle of four windows",
    "loop.ops_failed": "layout-loop commands that exited non-zero",
}

# ======================================================================= guest

HOME = os.path.expanduser("~")
BIN = f"{HOME}/rift-harness/bin"
CLI = f"{BIN}/rift-cli"
RIFT = f"{BIN}/rift"
DTOOL = f"{BIN}/dtool"
MTOOL = f"{BIN}/mtool"
UID = os.getuid()
RESULTS = f"{HOME}/rift-harness/perf-results"
DOCS = "/tmp/rift-perf"
LAUNCHD_JOB = f"gui/{UID}/rift-harness"
# The probe this harness plugs in. Its own label, so the `vdisp` job that holds
# the guest's standing virtual display (x=-1864) is never touched -- chaos.py's
# plug()/unplug() boot that job out and rewrite its plist, which would take a
# display away from everyone else. A fixed serial, because every new identity
# leaks a permanent ICC profile into the guest.
MONITOR = dict(label="mon-perf", width=1920, height=1080, serial=0x5E)


def mono_ms() -> float:
    return time.monotonic() * 1000.0


def run(argv, timeout=20.0):
    """(exit status, stdout, stderr, milliseconds). No shell: a login shell per
    call costs tens of milliseconds, which is more than several of the
    latencies measured here."""
    t = time.monotonic()
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr, (time.monotonic() - t) * 1000.0
    except subprocess.TimeoutExpired:
        return 124, "", "timeout", (time.monotonic() - t) * 1000.0
    except OSError as exc:
        return 127, "", str(exc), (time.monotonic() - t) * 1000.0


def cli(*args, timeout=20.0):
    return run([CLI, *args], timeout=timeout)


def query(*args):
    rc, out, _, _ = cli("query", *args)
    if rc != 0 or not out.strip():
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


class Log:
    def __init__(self):
        self.t0 = time.monotonic()
        self.notes = []

    def __call__(self, msg):
        print(f"[{time.monotonic() - self.t0:6.1f}s] {msg}", flush=True)

    def note(self, msg):
        self.notes.append(msg)
        self(f"NOTE {msg}")


LOG = Log()

# ------------------------------------------------------- process counters

class _RUsageV4(ctypes.Structure):
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups",
        "ri_pageins", "ri_wired_size", "ri_resident_size", "ri_phys_footprint",
        "ri_proc_start_abstime", "ri_proc_exit_abstime", "ri_child_user_time",
        "ri_child_system_time", "ri_child_pkg_idle_wkups", "ri_child_interrupt_wkups",
        "ri_child_pageins", "ri_child_elapsed_abstime", "ri_diskio_bytesread",
        "ri_diskio_byteswritten", "ri_cpu_time_qos_default", "ri_cpu_time_qos_maintenance",
        "ri_cpu_time_qos_background", "ri_cpu_time_qos_utility", "ri_cpu_time_qos_legacy",
        "ri_cpu_time_qos_user_initiated", "ri_cpu_time_qos_user_interactive",
        "ri_billed_system_time", "ri_serviced_system_time", "ri_logical_writes",
        "ri_lifetime_max_phys_footprint", "ri_instructions", "ri_cycles", "ri_billed_energy",
        "ri_serviced_energy", "ri_interval_max_phys_footprint", "ri_runnable_time")]


class _TaskInfo(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in (
        "pti_virtual_size", "pti_resident_size", "pti_total_user", "pti_total_system",
        "pti_threads_user", "pti_threads_system")] + [(n, ctypes.c_int32) for n in (
        "pti_policy", "pti_faults", "pti_pageins", "pti_cow_faults", "pti_messages_sent",
        "pti_messages_received", "pti_syscalls_mach", "pti_syscalls_unix", "pti_csw",
        "pti_threadnum", "pti_numrunning", "pti_priority")]


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


_SYS = {}


def _libsystem():
    if "lib" not in _SYS:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                     ctypes.c_void_p, ctypes.c_int]
        tb = _Timebase()
        lib.mach_timebase_info(ctypes.byref(tb))
        _SYS["lib"] = lib
        # rusage and task-info times are mach ticks on Apple silicon (125/3 ns
        # in this guest), not nanoseconds; unconverted, rift would read as
        # using 1/41st of the CPU it does. Cross-checked against `ps -o time`.
        _SYS["tick_ns"] = tb.numer / tb.denom
    return _SYS["lib"]


def counters(pid):
    """rift's cumulative counters, read from the kernel without spawning
    anything: CPU time, wakeups, footprint, context switches and mach
    messages. `ps` alone gives a decayed %cpu and an RSS that counts shared
    framework pages; these are what the samples are judged on."""
    lib = _libsystem()
    ru = _RUsageV4()
    if lib.proc_pid_rusage(pid, 4, ctypes.byref(ru)) != 0:
        return None
    ti = _TaskInfo()
    if lib.proc_pidinfo(pid, 4, 0, ctypes.byref(ti), ctypes.sizeof(ti)) != ctypes.sizeof(ti):
        return None
    tick = _SYS["tick_ns"]
    return {
        "cpu_ns": (ru.ri_user_time + ru.ri_system_time) * tick,
        "wk": ru.ri_pkg_idle_wkups + ru.ri_interrupt_wkups,
        "fp": ru.ri_phys_footprint,
        "rss": ru.ri_resident_size,
        "csw": ti.pti_csw,
        "msgs": ti.pti_messages_sent + ti.pti_messages_received,
        "sysc": ti.pti_syscalls_mach + ti.pti_syscalls_unix,
        "threads": ti.pti_threadnum,
        "disk_w": ru.ri_diskio_byteswritten,
    }


class _CGRect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double),
                ("w", ctypes.c_double), ("h", ctypes.c_double)]


class Screens:
    """The window server's display set and the Dock's preferences, read in
    process. Other harnesses move the Dock and plug displays between runs,
    and either changes every tile's size, so each sample records both: a
    window whose set changed under it is thrown away, and a run whose set
    differs from the baseline's is not compared."""

    def __init__(self):
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGGetActiveDisplayList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                              ctypes.POINTER(ctypes.c_uint32)]
        cg.CGDisplayBounds.restype = _CGRect
        cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFPreferencesCopyAppValue.restype = ctypes.c_void_p
        cf.CFPreferencesCopyAppValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFPreferencesAppSynchronize.argtypes = [ctypes.c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFStringGetTypeID.restype = ctypes.c_ulong
        cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetTypeID.restype = ctypes.c_ulong
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cg, self.cf = cg, cf
        self._dock = self._cfstr("com.apple.dock")
        self._keys = {k: self._cfstr(k) for k in ("orientation", "autohide", "tilesize")}

    def _cfstr(self, s):
        return self.cf.CFStringCreateWithCString(None, s.encode(), 0x08000100)

    def displays(self):
        ids = (ctypes.c_uint32 * 16)()
        n = ctypes.c_uint32(0)
        if self.cg.CGGetActiveDisplayList(16, ids, ctypes.byref(n)) != 0:
            return None
        main = self.cg.CGMainDisplayID()
        out = []
        for i in range(n.value):
            r = self.cg.CGDisplayBounds(ids[i])
            out.append(f"{r.w:.0f}x{r.h:.0f}@{r.x:.0f},{r.y:.0f} main={int(ids[i] == main)}")
        return "|".join(sorted(out))

    def dock(self):
        cf = self.cf
        cf.CFPreferencesAppSynchronize(self._dock)
        out = []
        for key, ref in self._keys.items():
            v = cf.CFPreferencesCopyAppValue(ref, self._dock)
            if not v:
                out.append(f"{key}=-")
                continue
            t = cf.CFGetTypeID(v)
            if t == cf.CFStringGetTypeID():
                buf = ctypes.create_string_buffer(64)
                cf.CFStringGetCString(v, buf, 64, 0x08000100)
                val = buf.value.decode()
            elif t == cf.CFBooleanGetTypeID():
                val = str(int(cf.CFBooleanGetValue(v)))
            elif t == cf.CFNumberGetTypeID():
                d = ctypes.c_double()
                cf.CFNumberGetValue(v, 13, ctypes.byref(d))
                val = f"{d.value:g}"
            else:
                val = "?"
            cf.CFRelease(v)
            out.append(f"{key}={val}")
        return " ".join(out)


SCREENS = []


def screens():
    if not SCREENS:
        SCREENS.append(Screens())
    return SCREENS[0]


def env_now():
    """The load, display set and Dock at this moment, for a record that is
    not a 1 Hz sample (a switch, an arrange, a restart)."""
    out = {"load1": os.getloadavg()[0], "wall": time.time()}
    try:
        sc = screens()
        out["disp"], out["dock"] = sc.displays(), sc.dock()
    except Exception:
        out["disp"] = out["dock"] = None
    return out


def rift_started(pid):
    """When the rift process started, as epoch seconds, from its elapsed
    time. A run that starts minutes after a restart (vm-exec revives a rift
    another harness killed) measures a cold rift: its ring is empty and its
    caches are not warm."""
    rc, out, _, _ = run(["/bin/ps", "-o", "etime=", "-p", str(pid)], timeout=5)
    text = out.strip()
    if rc != 0 or not text:
        return None
    days, _, rest = text.rpartition("-")
    parts = [int(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    secs = (int(days) if days else 0) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
    return time.time() - secs


def rift_pid():
    """The window manager's pid: the `rift` process running with no
    subcommand. `pgrep -x rift` also finds the `sudo rift sa load` that
    rift's own run_on_start spawns for a few seconds after every start, and
    a run that sampled that one measured nothing."""
    rc, out, _, _ = run(["/bin/ps", "-axo", "pid=,args="])
    pids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and os.path.basename(parts[1]) == "rift":
            pids.append(int(parts[0]))
    return pids[0] if len(pids) == 1 else (None if not pids else -len(pids))


def ps_sample(pid):
    rc, out, _, _ = run(["/bin/ps", "-o", "%cpu=,rss=", "-p", str(pid)], timeout=5)
    parts = out.split()
    if rc != 0 or len(parts) < 2:
        return None, None
    try:
        return float(parts[0]), int(parts[1])
    except ValueError:
        return None, None


def take_sample(pid, with_ps=True):
    s = {"t": time.monotonic(), "wall": time.time(), "load1": os.getloadavg()[0]}
    try:
        sc = screens()
        s["disp"], s["dock"] = sc.displays(), sc.dock()
    except Exception:
        s["disp"] = s["dock"] = None
    c = counters(pid)
    s["alive"] = c is not None
    if c:
        s.update(c)
    if with_ps:
        s["ps_cpu"], s["ps_rss_kb"] = ps_sample(pid)
    return s


class Sampler(threading.Thread):
    """One sample a second, on its own thread so a loop of operations can run
    meanwhile. The interval is kept by deadline, not by sleeping a second
    after each sample, so a slow `ps` does not stretch the window."""

    def __init__(self, pid, interval=1.0, with_ps=True):
        super().__init__(daemon=True)
        self.pid, self.interval, self.with_ps = pid, interval, with_ps
        self.samples = []
        self._halt = threading.Event()

    def run(self):
        nxt = time.monotonic()
        while not self._halt.is_set():
            self.samples.append(take_sample(self.pid, self.with_ps))
            nxt += self.interval
            self._halt.wait(max(0.0, nxt - time.monotonic()))

    def finish(self):
        self._halt.set()
        self.join(10)
        self.samples.append(take_sample(self.pid, self.with_ps))
        return self.samples


def steady(samples, displays_too=True):
    """Whether the display set and the Dock held still across a window. A
    change means something outside this run moved them, and the window's
    numbers are about that."""
    keys = ("disp", "dock") if displays_too else ("dock",)
    first = samples[0] if samples else {}
    return all(s.get(k) == first.get(k) for s in samples for k in keys)


def window_rates(samples):
    """Per-second rates between consecutive samples, and the window's own
    totals. The window mean is CPU seconds over wall seconds, which a
    one-second spike (the 60 s autosave, for one) moves and the median of the
    per-second values does not -- so both are kept."""
    live = [s for s in samples if s.get("alive")]
    out = {k: [] for k in ("cpu_pct", "wakeups", "csw", "msgs", "sysc")}
    for a, b in zip(live, live[1:]):
        dt = b["t"] - a["t"]
        if dt < 0.3:
            continue
        out["cpu_pct"].append((b["cpu_ns"] - a["cpu_ns"]) / (dt * 1e9) * 100.0)
        out["wakeups"].append((b["wk"] - a["wk"]) / dt)
        out["csw"].append((b["csw"] - a["csw"]) / dt)
        out["msgs"].append((b["msgs"] - a["msgs"]) / dt)
        out["sysc"].append((b["sysc"] - a["sysc"]) / dt)
    out["ps_cpu"] = [s["ps_cpu"] for s in samples if s.get("ps_cpu") is not None]
    out["rss_mb"] = [s["ps_rss_kb"] / 1024.0 for s in samples if s.get("ps_rss_kb")]
    out["fp_mb"] = [s["fp"] / 1048576.0 for s in live]
    out["load1"] = [s["load1"] for s in samples]
    if len(live) >= 2:
        span = live[-1]["t"] - live[0]["t"]
        out["cpu_pct_window"] = (live[-1]["cpu_ns"] - live[0]["cpu_ns"]) / (span * 1e9) * 100.0
        out["cpu_s"] = (live[-1]["cpu_ns"] - live[0]["cpu_ns"]) / 1e9
        out["fp_growth_mb"] = (live[-1]["fp"] - live[0]["fp"]) / 1048576.0
        out["span_s"] = span
        out["threads_max"] = max(s["threads"] for s in live)
        out["disk_w_kb"] = (live[-1]["disk_w"] - live[0]["disk_w"]) / 1024.0
    return out


def calibrate():
    """A fixed CPU-bound loop, timed: the median of five runs of it, scaled
    to the 2M-iteration loop the README quotes. The guest's load average
    cannot see the host: host load slows the whole guest by 30 to 50%, and a
    run measured under it must not be judged against one that was not.
    Taken only when the guest is quiet; straight after a display churn the
    WindowServer is still busy and the loop read 70% slow."""
    runs = []
    for _ in range(5):
        t = time.perf_counter()
        x = 0
        for i in range(400_000):
            x += i * i
        runs.append((time.perf_counter() - t) * 1000.0 * 5)
    return median(runs)

# ----------------------------------------------------------- posting input

FLAG_SHIFT, FLAG_CTRL, FLAG_ALT, FLAG_CMD = 0x20000, 0x40000, 0x80000, 0x100000
DEV_LCTRL, DEV_LALT, DEV_LCMD, NONCOALESCED = 0x1, 0x20, 0x8, 0x100
KEY_LEFT, KEY_RIGHT, KEY_1, KEY_LCTRL, KEY_LALT, KEY_LCMD, KEY_W = 123, 124, 18, 59, 58, 55, 13
CG_FLAGS_CHANGED = 12


class Keys:
    """Keyboard events posted straight to the HID stream through ctypes.

    mtool posts pointer events only, and dtool's `key` holds Command or
    Control alone, so neither can press Ctrl+Alt+1 or send the FlagsChanged
    events a real modifier makes. Those matter twice over: rift resolves a
    hotkey from the modifier state the FlagsChanged events build, and a
    synthetic drag posted with modifier flags and no FlagsChanged latches the
    session's modifier state, turning every later click into a rift modifier
    drag (docs/tracing.md). Everything pressed here is released here, and the
    session's flags are checked at the end."""

    def __init__(self):
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg = self.cg
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventSetType.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CGEventSourceFlagsState.restype = ctypes.c_uint64
        cg.CGEventSourceFlagsState.argtypes = [ctypes.c_int32]
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]

    def post(self, code, down, flags, flags_changed=False):
        e = self.cg.CGEventCreateKeyboardEvent(None, code, down)
        if not e:
            return False
        if flags_changed:
            self.cg.CGEventSetType(e, CG_FLAGS_CHANGED)
        self.cg.CGEventSetFlags(e, flags)
        self.cg.CGEventPost(0, e)   # kCGHIDEventTap: in front of rift's session tap
        self.cf.CFRelease(e)
        return True

    def tap_key(self, code, flags=0):
        self.post(code, True, flags)
        self.post(code, False, flags)

    def hold(self, mods):
        """Press modifiers one at a time, as a hand does; `mods` is a list of
        (keycode, family flag, device bit)."""
        flags = NONCOALESCED
        for code, fam, dev in mods:
            flags |= fam | dev
            self.post(code, True, flags, flags_changed=True)
        return flags

    def release(self, mods):
        flags = NONCOALESCED
        for _, fam, dev in mods:
            flags |= fam | dev
        for code, fam, dev in reversed(mods):
            flags &= ~(fam | dev)
            self.post(code, False, flags, flags_changed=True)

    def session_modifiers(self):
        return self.cg.CGEventSourceFlagsState(0) & (FLAG_SHIFT | FLAG_CTRL | FLAG_ALT | FLAG_CMD)


CTRL_ALT = [(KEY_LCTRL, FLAG_CTRL, DEV_LCTRL), (KEY_LALT, FLAG_ALT, DEV_LALT)]
CMD_ALT = [(KEY_LCMD, FLAG_CMD, DEV_LCMD), (KEY_LALT, FLAG_ALT, DEV_LALT)]

# ---------------------------------------------------------- flight recorder

_MS = re.compile(r'\{"ms":(\d+)')
TAP_TYPES = {1: "LeftMouseDown", 2: "LeftMouseUp", 3: "RightMouseDown", 4: "RightMouseUp",
             5: "MouseMoved", 6: "LeftMouseDragged", 7: "RightMouseDragged", 10: "KeyDown",
             11: "KeyUp", 12: "FlagsChanged", 22: "ScrollWheel", 29: "Gesture",
             30: "DockControl"}


def norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def tap_type(raw):
    """`CGEventType(10)` from this build; a name from a build whose Debug
    prints one. Either way, the name."""
    m = re.search(r"\((\d+)\)", str(raw))
    if m:
        return TAP_TYPES.get(int(m.group(1)), f"type{m.group(1)}")
    return str(raw)


class Ring:
    """A flight-recorder dump, parsed once.

    Every line carries the recorder's clock: milliseconds since rift started,
    on the same uptime clock Python's monotonic reads, so the two differ by a
    constant. `offset` is that constant (ring ms = monotonic ms + offset),
    taken from the Flight line and refined by the hotkey presses when there
    are any (see `tie`)."""

    def __init__(self, path, asked_mono_ms):
        self.path = path
        self.ev, self.outs, self.acts, self.vol = [], [], [], []
        self.dumped_at = None
        self.bytes = 0
        with open(path, errors="replace") as fh:
            first = fh.readline()
            m = re.match(r'Flight \{"dumped_at_ms":(\d+)', first)
            if not m:
                raise RuntimeError(f"{path} is not a flight-recorder dump: {first[:80]!r}")
            self.dumped_at = int(m.group(1))
            for line in fh:
                line = line.rstrip("\n")
                self.bytes += len(line) + 1
                head = line[:4]
                if head.startswith("Ev "):
                    sp = line.find(" ", 3)
                    try:
                        ms = int(line[3:sp])
                    except ValueError:
                        continue
                    body = line[sp + 1:]
                    name = re.match(r'[{"]*([A-Za-z_]+)', body)
                    self.ev.append((ms, name.group(1) if name else "?", body))
                    self.vol.append((ms, "Ev", len(line) + 1))
                    continue
                if head not in ("Sys ", "Out ", "Act "):
                    continue
                m = _MS.match(line, 4)
                if not m:
                    continue
                ms = int(m.group(1))
                self.vol.append((ms, head[:3], len(line) + 1))
                if head == "Out ":
                    try:
                        o = json.loads(line[4:])
                        self.outs.append((ms, o.get("pid"), o.get("idx"), o.get("frame")))
                    except ValueError:
                        pass
                elif head == "Act ":
                    self.acts.append((ms, line[4:]))
        self._prefix()
        # The dump is evaluated when the reactor takes the command, a few
        # milliseconds after rift-cli was spawned: half a query round trip,
        # measured at 2-3 ms in this guest.
        self.offset = self.dumped_at - (asked_mono_ms + 2.5)
        self.offset_source = "flight"
        self.first_ms = min((v[0] for v in self.vol), default=None)

    RING_CAP = 32 * 1024 * 1024

    def _prefix(self):
        import bisect
        self._bisect = bisect.bisect_right
        pairs = sorted((ms, n - 1) for ms, _, n in self.vol)
        self._ms = [p[0] for p in pairs]
        self._raw = [0]
        for _, raw in pairs:
            self._raw.append(self._raw[-1] + raw)
        self.raw_bytes = self._raw[-1]
        # At the cap the ring evicts a line for every line it takes, so its
        # size held steady for as long as it was full.
        self.full = self.raw_bytes >= self.RING_CAP - 256 * 1024

    def mem_at(self, ring_ms):
        """Bytes the ring held at `ring_ms`: its lines, plus a String's header
        and the allocator's rounding (32 bytes a line, an estimate) -- what
        has to come off rift's footprint before two runs of different
        uptime can be compared."""
        if self.full:
            return self.raw_bytes + 32 * len(self._ms)
        i = self._bisect(self._ms, ring_ms)
        return self._raw[i] + 32 * i

    def ring(self, mono):
        return mono + self.offset

    def tie(self, pairs):
        """Refine the clock offset from (monotonic ms an event was posted,
        ring ms the tap logged it). A tap callback runs within a millisecond
        of the post, so the median of those differences beats the Flight line
        by an order of magnitude."""
        diffs = [r - m for m, r in pairs if r is not None]
        if len(diffs) >= 5:
            # Kept: the two ties agreeing to a few milliseconds is the check
            # that the recorder and Python read the same clock.
            self.flight_minus_tap = self.offset - median(diffs)
            self.tie_spread = max(diffs) - min(diffs)
            self.offset = median(diffs)
            self.offset_source = f"tap ({len(diffs)} presses)"
            return True
        return False

    def tap_acts(self, a, b):
        out = []
        for ms, text in self.acts:
            if ms < a or ms > b or '"kind":"tap"' not in text:
                continue
            try:
                d = json.loads(text)["detail"]
                out.append((ms, tap_type(d[0]), bool(d[1]), int(d[2])))
            except (ValueError, KeyError, IndexError, TypeError):
                continue
        return out

    def acts_of(self, kind, a=None, b=None):
        key = f'"kind":"{kind}"'
        out = []
        for ms, text in self.acts:
            if (a is not None and ms < a) or (b is not None and ms > b) or key not in text:
                continue
            try:
                out.append((ms, json.loads(text)))
            except ValueError:
                continue
        return out

    def events(self, name, a=None, b=None):
        return [(ms, body) for ms, n, body in self.ev
                if n == name and (a is None or ms >= a) and (b is None or ms <= b)]

    def match_commands(self, needle, starts, tolerance, lead=4.0):
        """For each operation started at ring time `starts[i]`, its command:
        the nearest unclaimed one to the moment it should have arrived
        (`lead` ms after the CLI was spawned), within `tolerance`. Nearest
        rather than first-after, because the Flight-line tie can be several
        milliseconds out when the reactor was busy as the dump arrived, and
        a command logged in that gap was then missed (30 of 96 in one loop)."""
        cands = [ms for ms, _ in self.commands(needle)]
        used, out = set(), []
        for s in starts:
            best = None
            for i, ms in enumerate(cands):
                if i in used or abs(ms - (s + lead)) > tolerance:
                    continue
                if best is None or abs(ms - (s + lead)) < abs(cands[best] - (s + lead)):
                    best = i
            if best is None:
                out.append(None)
            else:
                used.add(best)
                out.append(cands[best])
        return out

    def commands(self, needle, a=None, b=None):
        """Command events whose payload names `needle`, compared without case
        or punctuation: this build writes {"Command":{"switch_to_space":1}},
        and a rewritten reactor may well write SwitchToSpace."""
        n = norm(needle)
        return [(ms, body) for ms, name, body in self.ev
                if name == "Command" and n in norm(body)
                and (a is None or ms >= a) and (b is None or ms <= b)]

    def volume(self, a, b):
        lines = {"Ev": 0, "Sys": 0, "Out": 0, "Act": 0}
        nbytes = 0
        for ms, kind, n in self.vol:
            if a <= ms <= b:
                lines[kind] += 1
                nbytes += n
        return lines, nbytes


def dump_ring(tag, since_mono_ms=None):
    path = f"/tmp/rift-perf-{tag}.trace"
    try:
        os.remove(path)
    except OSError:
        pass
    asked = mono_ms()
    rc, out, err, ms = cli("execute", "trace", "dump", path, timeout=60)
    if rc != 0 or not os.path.exists(path):
        raise RuntimeError(f"trace dump failed (rc {rc}): {err.strip() or out.strip()}")
    ring = Ring(path, asked)
    LOG(f"flight recorder: {len(ring.vol)} lines, {ring.bytes / 1048576:.1f} MB, dumped in {ms:.0f} ms")
    if since_mono_ms is not None:
        a = ring.ring(since_mono_ms)
        if ring.first_ms is not None and ring.first_ms > a:
            raise RuntimeError("the flight recorder wrapped during the part; its numbers would be partial")
        lines, _ = ring.volume(a, ring.dumped_at)
        if sum(lines.values()) == 0:
            # A `trace start` left running (by anyone) sends every line to its
            # file instead of the ring, and this part would then find nothing.
            raise RuntimeError("the flight recorder ring holds nothing from this part: "
                               "is a `trace start` recording still running?")
    return ring

# ----------------------------------------------------------- guest state

def displays():
    return query("displays") or []


def cg_displays():
    rc, out, _, _ = run([DTOOL, "list"])
    return [line.strip() for line in out.splitlines() if line.strip()[:1].isdigit()]


def display_set(lines):
    """The display arrangement without the window server's display ids, which
    change every time a virtual display is plugged in again: size, origin
    and which one is main, sorted."""
    out = []
    for line in lines or []:
        parts = line.split()
        if len(parts) >= 3:
            out.append(f"{parts[1]} {parts[2]}")
    return sorted(out)


def cg_count():
    rc, out, _, _ = run([DTOOL, "count"])
    try:
        return int(out.strip())
    except ValueError:
        return -1


def main_display():
    """The display holding the menu bar, by the window server's own word
    (`main=1`), matched to rift's record by screen id."""
    main_id = None
    for line in cg_displays():
        if "main=1" in line:
            main_id = int(line.split()[0])
    for d in displays():
        if main_id is None or int(d.get("screen_id", -1)) == main_id:
            return d
    return None


def visible_frames():
    """rift's visible frame of each display (the screen less the menu bar and
    the Dock), sorted: what the tiles are laid out in."""
    out = []
    for d in displays():
        f = d.get("frame") or {}
        o, s = f.get("origin", {}), f.get("size", {})
        out.append(f"{s.get('width', 0):.0f}x{s.get('height', 0):.0f}@{o.get('x', 0):.0f},{o.get('y', 0):.0f}")
    return sorted(out)


def shown_on(uuid):
    for d in displays():
        if d.get("uuid") == uuid:
            return d.get("space")
    return None


def space_order():
    """Desktops in the order `space switch-to` counts them: every display's,
    in Mission Control order, which rift reports as `space_ids`."""
    out = []
    for d in displays():
        for sid in d.get("space_ids") or (d.get("active_space_ids") or []) + (d.get("inactive_space_ids") or []):
            if sid not in out:
                out.append(sid)
    return out


def windows_on(space):
    return query("windows", "--space-id", str(space)) or []


def titled(w, names):
    """Whether a window is one of the named documents. TextEdit titles a
    window with the file name, extension included or not as Finder is set."""
    t = w.get("title") or ""
    return any(t == n or t == n.rsplit(".", 1)[0] for n in names)


def is_tiled(w):
    if "is_tiled" in w:
        return bool(w["is_tiled"])
    return not w.get("is_floating")


def live_frames():
    rc, out, _, _ = run([DTOOL, "frames"])
    live = {}
    for line in out.splitlines():
        p = line.split()
        if len(p) == 5:
            try:
                live[p[0]] = tuple(int(float(v)) for v in p[1:])
            except ValueError:
                pass
    return live


def tree_shape(space):
    lay = query("layout", "--space-id", str(space))
    if not isinstance(lay, dict) or "container_tree" not in lay:
        return None

    def walk(node):
        if not isinstance(node, dict):
            return None
        kids = [k for k in (walk(c) for c in node.get("children") or []) if k]
        wid = node.get("window_id")
        return [node.get("node_type"), node.get("layout_kind"),
                f"{wid.get('pid')}:{wid.get('idx')}" if wid else None, kids]

    return {"mode": lay.get("mode"), "tree": walk(lay.get("container_tree"))}


def status_text():
    rc, out, err, ms = cli("status", timeout=10)
    return rc, out + err, ms


def addition_ok(text):
    for line in text.splitlines():
        if line.startswith("scripting addition"):
            return " ok " in f" {line} "
    return False


def focus(w):
    wid = w["id"]
    arg = json.dumps({"pid": wid["pid"], "idx": wid["idx"]})
    extra = ["--window-server-id", str(w["window_server_id"])] if w.get("window_server_id") else []
    rc, out, err, _ = cli("execute", "window", "focus", "--window-id", arg, *extra)
    return rc == 0


def pointer_to(x, y):
    run([MTOOL, "move", f"{x:.0f}", f"{y:.0f}"])


def wait_until(pred, timeout, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def config_get():
    rc, out, err, _ = cli("execute", "config", "get")
    if rc != 0:
        raise RuntimeError(f"config get failed: {err.strip() or out.strip()}")
    return json.loads(out)


def config_set(key, value):
    rc, out, err, _ = cli("execute", "config", "set", key, json.dumps(value))
    return rc == 0, (err.strip() or out.strip())


def config_diffs(want, have, prefix=""):
    """Dotted paths where two configs differ, as shallow as the difference
    allows: a list (app_rules) is replaced whole."""
    if isinstance(want, dict) and isinstance(have, dict):
        out = []
        for k in sorted(set(want) | set(have)):
            path = f"{prefix}.{k}" if prefix else k
            if k not in want or k not in have:
                out.append(path)
            else:
                out.extend(config_diffs(want[k], have[k], path))
        return out
    return [] if want == have else [prefix]


def config_at(cfg, path):
    for part in path.split("."):
        cfg = cfg[part]
    return cfg


def write_monitor_plist():
    path = f"/tmp/{MONITOR['label']}.plist"
    with open(path, "w") as fh:
        fh.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>{MONITOR['label']}</string>
  <key>ProgramArguments</key><array>
    <string>{BIN}/vdisp</string><string>{MONITOR['width']}</string>
    <string>{MONITOR['height']}</string><string>{MONITOR['serial']}</string>
  </array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><false/>
  <key>StandardOutPath</key><string>/tmp/{MONITOR['label']}.out</string>
  <key>StandardErrorPath</key><string>/tmp/{MONITOR['label']}.err</string>
</dict></plist>""")
    return path


def monitor_attached():
    rc, out, _, _ = run(["/bin/launchctl", "list", MONITOR["label"]])
    return rc == 0


def attach_monitor(expect):
    path = write_monitor_plist()
    run(["/bin/launchctl", "bootstrap", f"gui/{UID}", path])
    return wait_until(lambda: cg_count() == expect, 12, step=0.02)


def detach_monitor(expect=None):
    run(["/bin/launchctl", "bootout", f"gui/{UID}/{MONITOR['label']}"])
    try:
        os.remove(f"/tmp/{MONITOR['label']}.plist")
    except OSError:
        pass
    if expect is None:
        return True
    return wait_until(lambda: cg_count() == expect, 12, step=0.02)


class Guest:
    """What a part changed, so the teardown can put it back and say so."""

    def __init__(self, quick):
        self.quick = quick
        self.pid = None
        self.main = None          # rift's record of the main display
        self.space = None         # the desktop the windows live on
        self.other_space = None   # a second desktop on that display, for switches
        self.config0 = None
        self.mode0 = None
        self.mode_measure = None
        self.cg0 = None
        self.cg_list0 = None
        self.spaces0 = None
        self.textedit_was_running = False
        self.foreign = []
        self.mine = []            # windows this part opened: {title, id, wsid}
        self.opened_paths = []
        self.restore = {}
        self.calib = []
        self.conditions = {}

    # ---------------------------------------------------------- setup
    def preflight(self):
        rc, out, _, _ = run([RIFT, "--version"])
        self.version = out.strip().replace("rift ", "", 1)
        rc, out, _, _ = run([CLI, "--version"])
        self.cli_version = out.strip()
        LOG(f"rift {self.version}  ({self.cli_version})")
        rc, text, _ = status_text()
        if rc != 0:
            raise RuntimeError(f"rift is not answering `rift-cli status`:\n{text}")
        self.addition0 = addition_ok(text)
        self.pid = rift_pid()
        if not self.pid or self.pid < 0:
            raise RuntimeError(f"expected one rift process, pgrep says {self.pid}")
        self.started = rift_started(self.pid)
        self.uptime0 = (time.time() - self.started) if self.started else None
        self.config0 = config_get()
        if not self.quick:
            # Every run measures a rift of the same age. Its footprint is
            # about 30 MB for the first few minutes after a start and about
            # 15 MB once it has settled, five minutes in; the ring and the
            # caches fill with whatever other harnesses did before. Measured
            # on whatever rift happened to be running, the memory figures
            # said how long ago someone restarted it. The config is read
            # first, so the teardown can put back anything the restart
            # (which re-reads the file) dropped.
            LOG(f"restarting rift (pid {self.pid}, up {fmt(self.uptime0)} s) so every run measures "
                "the same age of it")
            run(["/bin/launchctl", "kickstart", "-k", LAUNCHD_JOB], timeout=30)
            old = self.pid
            if not wait_until(lambda: (lambda p: p if p and p > 0 and p != old else None)(rift_pid()), 20.0, 0.05):
                raise RuntimeError("rift did not come back after the opening restart")
            if not wait_until(lambda: cli("status", timeout=5)[0] == 0, 30.0, 0.1):
                raise RuntimeError("rift did not answer status after the opening restart")
            self.pid = rift_pid()
            self.started = rift_started(self.pid)
            time.sleep(2.0)
            rc, text, _ = status_text()
            self.addition0 = addition_ok(text) or self.addition0
        self.cg0 = cg_count()
        self.cg_list0 = cg_displays()
        self.main = main_display()
        if not self.main or self.main.get("space") is None:
            raise RuntimeError("the main display shows no desktop rift manages "
                               "(native fullscreen? a locked screen?)")
        self.space_found = self.main["space"]
        own = self.main.get("space_ids") or []
        self.spaces0 = {d.get("uuid"): list(d.get("space_ids") or []) for d in displays()}
        # Measure on an empty desktop. Other harnesses leave windows on the
        # main display's shown desktop as a matter of course (two Safari
        # floats, once), and every float there is re-read from the window
        # server on every arrange; a baseline recorded among someone's
        # leftovers could only ever be compared with the same leftovers.
        # The desktop found is shown again at the end.
        empty = [s for s in own if not windows_on(s)]
        self.space = self.space_found if self.space_found in empty else (empty[0] if empty else self.space_found)
        self.other_space = next((s for s in empty if s != self.space), None) \
            or next((s for s in own if s != self.space), None)
        if self.space != self.space_found:
            order = space_order()
            cli("execute", "space", "switch-to", str(order.index(self.space) + 1))
            if not wait_until(lambda: shown_on(self.main.get("uuid")) == self.space, 4.0, step=0.05):
                raise RuntimeError(f"could not show empty desktop {self.space} to measure on")
            time.sleep(1.0)
            self.main = main_display()
            LOG(f"measuring on empty desktop {self.space} (the main display was showing "
                f"{self.space_found}, which has windows on it)")
        elif not empty:
            LOG.note("no empty desktop on the main display; measuring among the windows already there")
        shape = tree_shape(self.space)
        self.mode0 = (shape or {}).get("mode")
        self.textedit_was_running = bool(run(["/usr/bin/pgrep", "-x", "TextEdit"])[1].strip())
        self.foreign = [w for w in windows_on(self.space)]
        # Windows on what the other displays show cost rift work on every
        # arrange too (it re-reads each float's frame per screen per pass):
        # recorded, not gated, since another harness's stray float elsewhere
        # should not stop a comparison.
        self.foreign_all = [w for d in displays() if d.get("space") is not None
                            for w in windows_on(d["space"])]
        sc = screens()
        self.disp0, self.dock0 = sc.displays(), sc.dock()
        self.frames0 = visible_frames()
        LOG(f"displays: {' | '.join(self.cg_list0)}; in process: {self.disp0}")
        LOG(f"dock: {self.dock0}; visible frames {self.frames0}")
        LOG(f"rift pid {self.pid}, up {fmt(self.uptime0)} s")
        LOG(f"main display {self.main.get('name')} showing desktop {self.space} "
            f"(desktops {own}); layout {self.mode0}; "
            f"{len(self.foreign)} window(s) already there; TextEdit "
            f"{'running' if self.textedit_was_running else 'not running'}")
        if self.foreign:
            LOG.note(f"{len(self.foreign)} window(s) on the desktop before this run: "
                     + ", ".join(f"{w.get('app_name')}:{w.get('title')!r}" for w in self.foreign[:6]))
        if self.addition0 is False:
            LOG.note("the scripting addition is not loaded; desktop switches will use the fallback")

    def open_docs(self, names, tile_timeout=20.0):
        os.makedirs(DOCS, exist_ok=True)
        paths = []
        for name in names:
            p = f"{DOCS}/{name}"
            with open(p, "w") as fh:
                fh.write(f"{name}\n")
            paths.append(p)
        self.opened_paths.extend(paths)
        fresh = [] if run(["/usr/bin/pgrep", "-x", "TextEdit"])[1].strip() else ["-F"]
        run(["/usr/bin/open", *fresh, "-a", "TextEdit", *paths], timeout=30)

        def tiled():
            ws = [w for w in windows_on(self.space) if titled(w, names)]
            return ws if len(ws) == len(names) and all(is_tiled(w) for w in ws) else None

        def anywhere():
            ws = [(d, w) for d in displays() if d.get("space") is not None
                  for w in windows_on(d["space"]) if titled(w, names)]
            return ws if len(ws) == len(names) else None

        # TextEdit opens a new document on the screen of its key window, and
        # another harness can leave that on the probe display: there the
        # documents tile into someone else's desktop. Wait for them wherever
        # they land, and bring any that landed elsewhere to the main display.
        found = wait_until(anywhere, tile_timeout, step=0.25) or []
        strays = [w for d, w in found if d.get("uuid") != self.main.get("uuid")]
        for w in strays:
            cli("execute", "display", "move-window", "--uuid", str(self.main["uuid"]),
                "--window-id", str(w["id"]["idx"]))
            time.sleep(0.6)
        if strays:
            LOG.note(f"{len(strays)} document window(s) opened on another display "
                     "(TextEdit's key window was there); moved to the main display")
        got = wait_until(tiled, 8.0 if strays else 2.0, step=0.25)
        if not got:
            # The rule did not take (or a window landed elsewhere). Tile by
            # hand rather than measure a different layout, and say so.
            for w in windows_on(self.space):
                if titled(w, names) and not is_tiled(w):
                    if focus(w):
                        time.sleep(0.5)
                        cli("execute", "window", "toggle-float")
                        time.sleep(0.5)
            got = wait_until(tiled, 5.0, step=0.25)
            LOG.note("windows did not tile on arrival; tiled by toggle-float")
        if not got:
            # Say what rift could see, or the next person debugging this
            # starts from nothing.
            for d in displays():
                LOG(f"  display {d.get('name')} shows {d.get('space')}: " + ", ".join(
                    f"{w.get('app_name')}:{w.get('title')!r} tiled={is_tiled(w)}"
                    for w in windows_on(d["space"])) if d.get("space") is not None else "")
            apps = query("applications") or []
            LOG("  applications: " + ", ".join(f"{a.get('name')}({a.get('window_count')})" for a in apps))
        return got

    def setup(self):
        # Tile TextEdit on arrival. The guest's config floats every window
        # (a catch-all rule), and a window that only floats is never written
        # a frame -- there would be no first write to time. A runtime rule,
        # restored at the end and checked.
        rules = list(self.config0.get("virtual_workspaces", {}).get("app_rules") or [])
        # Shaped like a rule rift already holds that leaves `manage` unset, so
        # a field the merge adds or renames is carried rather than refused.
        # Not shaped like any rule: `manage = false` would make rift ignore
        # TextEdit outright.
        template = next((r for r in rules if r.get("manage") is None), {})
        mine = {k: (v if isinstance(v, bool) else None) for k, v in template.items()}
        mine.update({"app_id": "com.apple.TextEdit", "floating": False, "manage": None})
        ok, msg = config_set("virtual_workspaces.app_rules", [mine] + rules)
        if not ok:
            raise RuntimeError(f"could not add the TextEdit rule: {msg}")
        self.restore["config_changed"] = True
        f = self.main["frame"]
        self.center = (f["origin"]["x"] + f["size"]["width"] / 2, f["origin"]["y"] + f["size"]["height"] / 2)
        pointer_to(*self.center)
        time.sleep(0.3)
        names = [f"perf-{i}.txt" for i in (1, 2, 3, 4)]
        got = self.open_docs(names)
        if not got:
            raise RuntimeError("could not get four tiled TextEdit windows")
        self.mine = [{"title": w["title"], "id": w["id"], "wsid": w.get("window_server_id")} for w in got]
        cli("execute", "layout", "balance")
        time.sleep(1.5)
        self.shape0 = tree_shape(self.space)
        self.mode_measure = (self.shape0 or {}).get("mode") or self.mode0
        LOG(f"four TextEdit windows tiled: "
            + ", ".join(f"{w['title']}={w['id']['pid']}:{w['id']['idx']}" for w in self.mine))

    def my_ids(self):
        return {(w["id"]["pid"], w["id"]["idx"]) for w in self.mine}

    def check_pid(self, what):
        now = rift_pid()
        if now != self.pid:
            raise RuntimeError(f"rift restarted during {what} (pid {self.pid} -> {now}); "
                               "nothing measured across it means anything")

    # -------------------------------------------------------- teardown
    def teardown(self):
        r = self.restore
        if monitor_attached():
            detach_monitor(self.cg0)
            r["monitor_detached"] = not monitor_attached()
        # The layout mode it started in.
        shape = tree_shape(self.space) if self.space else None
        want = self.mode0 or getattr(self, "mode_measure", None)
        if shape and want and shape.get("mode") != want:
            cli("execute", "workspace", "set-layout", str(want))
            time.sleep(1.0)
            shape = tree_shape(self.space)
        r["layout_mode"] = (shape or {}).get("mode") == want if (want and shape) else True
        # Close what this part opened, and only that.
        titles = {os.path.basename(p) for p in self.opened_paths}
        for _ in range(3):
            left = [w for sid in space_order() for w in windows_on(sid)
                    if w.get("app_name") == "TextEdit" and titled(w, titles)]
            if not left:
                break
            for w in left:
                if focus(w):
                    time.sleep(0.4)
                    run([DTOOL, "key", str(KEY_W), "cmd"])
                    time.sleep(0.6)
        left = [w for sid in space_order() for w in windows_on(sid)
                if w.get("app_name") == "TextEdit" and titled(w, titles)]
        others = [w for sid in space_order() for w in windows_on(sid)
                  if w.get("app_name") == "TextEdit" and not titled(w, titles)]
        if not self.textedit_was_running and not others:
            run(["/usr/bin/killall", "TextEdit"])
            time.sleep(1.0)
            left = []
        r["windows_closed"] = not left
        for p in self.opened_paths:
            try:
                os.remove(p)
            except OSError:
                pass
        try:
            os.rmdir(DOCS)
        except OSError:
            pass
        # Back to the desktop the run found the main display showing.
        found = getattr(self, "space_found", None) or self.space
        try:
            m = main_display()
            if m and found and m.get("space") != found:
                order = space_order()
                if found in order:
                    cli("execute", "space", "switch-to", str(order.index(found) + 1))
                    wait_until(lambda: shown_on(m.get("uuid")) == found, 4.0, step=0.1)
                    time.sleep(0.5)
            m = main_display()
            r["desktop_shown"] = bool(m) and m.get("space") == found
        except Exception as exc:
            r["desktop_shown"] = f"error: {exc}"
        # The config as found, key by key, then compared whole.
        if self.config0 is not None:
            try:
                diffs = config_diffs(self.config0, config_get())
                for path in diffs:
                    config_set(path, config_at(self.config0, path))
                after = config_diffs(self.config0, config_get())
                r["config"] = not after
                if after:
                    r["config_still_different"] = after
                if diffs:
                    r["config_keys_put_back"] = diffs
            except Exception as exc:
                r["config"] = f"error: {exc}"
        rc, text, _ = status_text()
        if rc != 0:
            # rift down at the end (a restart that did not take): start it
            # again rather than leave the guest without a window manager.
            run(["/bin/launchctl", "kickstart", LAUNCHD_JOB], timeout=30)
            wait_until(lambda: cli("status", timeout=5)[0] == 0, 20.0, step=0.2)
            rc, text, _ = status_text()
            r["rift_restarted_by_teardown"] = rc == 0
        r["rift_running"] = rc == 0
        r["addition_loaded"] = addition_ok(text) or not getattr(self, "addition0", True)
        if self.cg0 is not None:
            r["displays"] = cg_count() == self.cg0
        now = {d.get("uuid"): list(d.get("space_ids") or []) for d in displays()}
        if self.spaces0 is not None and now != self.spaces0:
            # Not put right here: destroying desktops by hand has needed a
            # reboot before (docs/vm-harness.md). rift retires the ones churn
            # leaves; what is left is reported for whoever reads the run.
            r["desktops_changed"] = {"before": self.spaces0, "after": now}
        bad = [k for k, v in r.items() if v is False or (isinstance(v, str) and v.startswith("error"))]
        LOG("restore: " + ", ".join(f"{k}={v}" for k, v in r.items() if not isinstance(v, (dict, list))))
        if bad:
            LOG(f"RESTORE FAILED: {', '.join(bad)} -- the guest is not as this run found it")
        return not bad

# ------------------------------------------------------------ measurements

def metric(chunks, unit):
    """One metric of one run: its samples, kept in the repeats they came
    from, the distribution's median, p90 and max, and the run's own noise
    band on that median (three bootstrap standard deviations)."""
    chunks = [[float(x) for x in c if x is not None] for c in chunks]
    m = {"unit": unit, "chunks": chunks}
    m.update(summary(pooled(m)))
    m["noise"] = 3.0 * boot_sd(pooled(m))
    return m


def idle_windows(g, n, secs):
    """Four tiled windows and nothing happening. Each window is one repeat;
    nothing in this process touches rift while they run (ps and the kernel's
    counters do not)."""
    out = []
    for i in range(n):
        LOG(f"idle {i + 1}/{n}: {secs}s")
        frames = visible_frames()
        s = Sampler(g.pid)
        s.start()
        t0 = time.monotonic()
        time.sleep(secs)
        samples = s.finish()
        out.append({"t0": t0, "t1": time.monotonic(), "samples": samples,
                    "frames": [frames, visible_frames()]})
        g.check_pid("the idle window")
    return out


def tap_burst(g, keys, quick):
    """Pointer and key events through rift's event tap, in four phases whose
    answers are known: keys it passes, a hotkey it swallows, clicks and a drag
    it passes, and modifier drags it swallows. The tap logs a callback only
    when it consumed the event or took over 1 ms, so a passed event shows up
    only when it was slow -- which is the guarantee: passing in under 1 ms."""
    frames = live_frames()
    mine = [(w, frames.get(str(w["wsid"]))) for w in g.mine]
    mine = [(w, f) for w, f in mine if f]
    if not mine:
        raise RuntimeError("no live frame for any test window")
    w, (x, y, fw, fh) = max(mine, key=lambda p: p[1][2] * p[1][3])
    cx, cy = x + fw / 2, y + fh / 2
    focus(w)
    time.sleep(0.8)
    pointer_to(cx, cy)
    time.sleep(0.5)
    phases, posted = {}, {}
    n_keys = 60 if quick else 200
    n_hot = 8 if quick else 20
    n_drags = 2 if quick else 4
    steps = 20

    t = mono_ms()
    for i in range(n_keys):
        keys.tap_key(KEY_LEFT if i % 2 else KEY_RIGHT)
        time.sleep(0.01)
    phases["keys_passed"] = (t, mono_ms())
    posted["keys_passed"] = {"KeyDown": n_keys}
    time.sleep(1.0)

    # Ctrl+Alt+1 is set_workspace_layout bsp in this config: on a desktop
    # already in bsp the engine returns at once, so twenty presses change
    # nothing -- but each is consumed by the tap and dispatched.
    t = mono_ms()
    presses = []
    for i in range(n_hot):
        flags = keys.hold(CTRL_ALT)
        presses.append(mono_ms())
        keys.tap_key(KEY_1, flags)
        keys.release(CTRL_ALT)
        time.sleep(0.25)
    phases["hotkey"] = (t, mono_ms())
    posted["hotkey"] = {"KeyDown": n_hot, "FlagsChanged": 4 * n_hot}
    time.sleep(1.0)

    # Plain clicks and a plain drag in the middle of the text view: well away
    # from any tile boundary (a press there is rift's edge grab) and from the
    # title bar (a drag there is a window drag).
    t = mono_ms()
    for i in range(10):
        run([MTOOL, "click", f"{cx:.0f}", f"{cy:.0f}"])
        time.sleep(0.05)
    run([MTOOL, "drag", f"{cx - 60:.0f}", f"{cy:.0f}", f"{cx + 60:.0f}", f"{cy + 20:.0f}", "", str(steps)])
    phases["pointer_passed"] = (t, mono_ms())
    posted["pointer_passed"] = {"LeftMouseDown": 11, "LeftMouseUp": 11, "LeftMouseDragged": steps}
    time.sleep(1.0)

    # Cmd+Alt drags over a tiled window: the tap claims the whole gesture
    # (press, every drag sample, release) and the reactor ignores a modifier
    # move of a tiled window, so nothing moves. This is the path the 8 ms
    # modifier-drag interval lives on.
    t = mono_ms()
    for i in range(n_drags):
        flags = keys.hold(CMD_ALT)
        time.sleep(0.05)
        run([MTOOL, "drag", f"{cx - 40:.0f}", f"{cy:.0f}", f"{cx + 40:.0f}", f"{cy:.0f}", "cmd+alt", str(steps)])
        time.sleep(0.05)
        keys.release(CMD_ALT)
        time.sleep(0.3)
    phases["modifier_drag"] = (t, mono_ms())
    posted["modifier_drag"] = {"LeftMouseDown": n_drags, "LeftMouseUp": n_drags,
                               "LeftMouseDragged": n_drags * steps, "FlagsChanged": 4 * n_drags}
    time.sleep(1.0)
    held = keys.session_modifiers()
    if held:
        keys.release(CMD_ALT)
        keys.release(CTRL_ALT)
        LOG.note(f"session modifier flags still set after the burst (0x{held:x}); released again")
    return {"phases": phases, "posted": posted, "presses": presses, **env_now()}


def arrange_ops(g, n):
    """bsp<->stack toggles of the four windows, far enough apart that each
    one's writes and the app's answers are over before the next."""
    ops = []
    for i in range(n):
        t0 = mono_ms()
        rc, out, err, ms = cli("execute", "workspace", "toggle-layout", "bsp", "stack")
        ops.append({"t0": t0, "cli_ms": ms, "rc": rc, **env_now()})
        time.sleep(1.5)
    shape = tree_shape(g.space)
    want = g.mode_measure or g.mode0
    if shape and want and shape.get("mode") != want:
        cli("execute", "workspace", "set-layout", str(want))
        LOG.note(f"toggles ended in {shape.get('mode')}; set back to {want}")
        time.sleep(1.0)
    return ops


def appear(g, n):
    """A TextEdit document opened while TextEdit is running, tiled on arrival
    by the runtime rule. The wall clock at `open` is kept; the flight
    recorder supplies when the window server announced the window, when the
    app actor reported it and when rift first wrote it a frame."""
    out = []
    for i in range(n):
        name = f"perf-new-{i + 1}.txt"
        p = f"{DOCS}/{name}"
        with open(p, "w") as fh:
            fh.write(f"{name}\n")
        g.opened_paths.append(p)
        focus({"id": g.mine[0]["id"], "window_server_id": g.mine[0]["wsid"]})
        time.sleep(0.5)
        t_open = mono_ms()
        run(["/usr/bin/open", "-a", "TextEdit", p], timeout=20)
        t_ret = mono_ms()

        def tiled():
            for w in windows_on(g.space):
                if titled(w, [name]) and is_tiled(w):
                    return w
            return None

        w = wait_until(tiled, 8.0, step=0.02)
        t_seen = mono_ms()
        rec = {"name": name, "t_open": t_open, "open_ms": t_ret - t_open,
               "tiled_seen_ms": (t_seen - t_open) if w else None, **env_now()}
        if w:
            rec.update({"pid": w["id"]["pid"], "idx": w["id"]["idx"], "wsid": w.get("window_server_id")})
            time.sleep(1.0)
            if focus(w):
                time.sleep(0.4)
                run([DTOOL, "key", str(KEY_W), "cmd"])
            wait_until(lambda: not any(titled(x, [name]) for x in windows_on(g.space)), 5.0, step=0.1)
        else:
            LOG.note(f"{name} never came up tiled")
        out.append(rec)
        time.sleep(1.5)
    pointer_to(*g.center)
    return out


def switches(g, n):
    """Desktop switches on the main display, through the scripting addition
    (`space_switch_method = "auto"` asks the addition first). Each is timed
    from the command's return to rift's `query displays` showing the new
    desktop, polled as fast as the CLI answers (about 5 ms a round trip)."""
    if g.other_space is None:
        LOG.note("the main display has one desktop: no switches measured")
        return []
    out = []
    for i in range(n):
        target = g.other_space if i % 2 == 0 else g.space
        order = space_order()
        if target not in order:
            LOG.note(f"desktop {target} vanished from the space list; switches stopped")
            break
        t0 = mono_ms()
        rc, o, e, ms = cli("execute", "space", "switch-to", str(order.index(target) + 1))
        t1 = mono_ms()
        seen = None
        end = time.monotonic() + 3.0
        while time.monotonic() < end:
            if shown_on(g.main.get("uuid")) == target:
                seen = mono_ms()
                break
        out.append({"t0": t0, "t1": t1, "cli_ms": t1 - t0, "rc": rc, "target": target,
                    "seen_ms": (seen - t1) if seen else None,
                    "total_ms": (seen - t0) if seen else None, **env_now()})
        time.sleep(0.7)
    m = main_display()
    if m and m.get("space") != g.space:
        order = space_order()
        cli("execute", "space", "switch-to", str(order.index(g.space) + 1))
        time.sleep(1.0)
    return out


LOOP_CYCLE = [("layout", "toggle-orientation"), ("layout", "toggle-orientation"),
              ("workspace", "toggle-layout", "bsp", "stack"),
              ("workspace", "toggle-layout", "bsp", "stack"), ("layout", "balance")]


def layout_loop(g, secs, period=0.25):
    """Layout commands at a fixed rate for `secs`: orientation toggles,
    bsp<->stack toggles and a balance, a cycle that ends where it began. A
    fixed rate keeps the workload the same whichever build is serving it;
    CPU per operation normalises what is left."""
    s = Sampler(g.pid)
    s.start()
    t_start = mono_ms()
    end = time.monotonic() + secs
    nxt = time.monotonic()
    ops, i = [], 0
    while time.monotonic() < end or i % len(LOOP_CYCLE):
        op = LOOP_CYCLE[i % len(LOOP_CYCLE)]
        t0 = mono_ms()
        rc, out, err, ms = cli("execute", *op)
        ops.append({"t0": t0, "ms": ms, "rc": rc, "op": " ".join(op)})
        i += 1
        nxt += period
        time.sleep(max(0.0, nxt - time.monotonic()))
    samples = s.finish()
    g.check_pid("the layout loop")
    return {"t0": t_start, "t1": mono_ms(), "samples": samples, "ops": ops,
            "frames": [g.frames0, visible_frames()]}


def churn(g, cycles, hold=2.0):
    """Plug and unplug a virtual monitor of this harness's own, sampling
    throughout. Each step waits for the window server and then for rift's
    own `query displays` to agree, and records how long rift took."""
    base_cg = g.cg0
    base_rift = len(displays())
    s = Sampler(g.pid)
    s.start()
    t_start = mono_ms()
    out = []
    try:
        for i in range(cycles):
            rec = {}
            ta = mono_ms()
            if not attach_monitor(base_cg + 1):
                err = f"/tmp/{MONITOR['label']}.err"
                why = open(err).read().strip() if os.path.exists(err) else ""
                raise RuntimeError(f"the probe never attached ({why})")
            tc = mono_ms()
            seen = wait_until(lambda: len(displays()) == base_rift + 1, 15.0, step=0.02)
            tr = mono_ms()
            rec["attach_cg_ms"] = tc - ta
            rec["attach_seen_ms"] = (tr - tc) if seen else None
            time.sleep(hold)
            td = mono_ms()
            if not detach_monitor(base_cg):
                raise RuntimeError("the probe never detached")
            tdc = mono_ms()
            gone = wait_until(lambda: len(displays()) == base_rift, 15.0, step=0.02)
            tdr = mono_ms()
            rec["detach_cg_ms"] = tdc - td
            rec["detach_seen_ms"] = (tdr - tdc) if gone else None
            time.sleep(hold)
            c = counters(g.pid)
            rec["fp_mb"] = c["fp"] / 1048576.0 if c else None
            rec["rss_mb"] = c["rss"] / 1048576.0 if c else None
            rec["t"] = mono_ms()
            rec.update(env_now())
            out.append(rec)
            LOG(f"churn {i + 1}/{cycles}: attach seen +{fmt(rec['attach_seen_ms'])} ms, "
                f"detach seen +{fmt(rec['detach_seen_ms'])} ms, footprint {fmt(rec['fp_mb'])} MB")
    finally:
        if monitor_attached():
            detach_monitor(base_cg)
        samples = s.finish()
    g.check_pid("the display churn")
    return {"t0": t_start, "t1": mono_ms(), "samples": samples, "cycles": out}


# A locked run must not hold the shared guest past ten minutes. The restarts
# come last; one that would run past this many seconds is skipped and said so.
RUN_BUDGET_S = 560


def restarts(g, n):
    """`launchctl kickstart -k` and the time until rift answers `status`,
    has adopted the test windows again, and has them tiled again from its
    saved layout. Then CPU and footprint ten seconds in: what a start costs."""
    out = []
    names = {w["title"] for w in g.mine}
    for i in range(n):
        if getattr(g, "run_started", None) and time.time() + 16 > g.run_started + RUN_BUDGET_S:
            LOG.note(f"restarts stopped after {i} of {n}: another would hold the guest past ten minutes")
            break
        old = rift_pid()
        t0 = mono_ms()
        run(["/bin/launchctl", "kickstart", "-k", LAUNCHD_JOB], timeout=30)
        pid = wait_until(lambda: (lambda p: p if p and p > 0 and p != old else None)(rift_pid()), 20.0, step=0.02)
        t_pid = mono_ms()
        if not pid:
            raise RuntimeError("rift did not come back after kickstart -k")
        # The IPC answering first (a 5 ms query, polled finely), then the
        # `status` the question was asked about (40-70 ms a call here, so it
        # resolves the moment to about a tenth of a second).
        ipc = wait_until(lambda: query("metrics") is not None, 30.0, step=0.01)
        t_ipc = mono_ms()
        ok = wait_until(lambda: cli("status", timeout=5)[0] == 0, 30.0, step=0.02)
        t_status = mono_ms()

        def adopted():
            m = query("metrics") or {}
            return (m.get("windows_managed") or 0) >= len(names)
        ad = wait_until(adopted, 30.0, step=0.05)
        t_adopt = mono_ms()

        def restored():
            ws = [w for w in windows_on(g.space) if titled(w, names)]
            return len(ws) == len(names) and all(is_tiled(w) for w in ws)
        rs = wait_until(restored, 30.0, step=0.1)
        t_tiled = mono_ms()
        rest = 10.0 - (time.monotonic() * 1000 - t0) / 1000.0
        if rest > 0:
            time.sleep(rest)
        c = counters(pid) if pid else None
        rec = {"pid_ms": (t_pid - t0) if pid else None,
               "ipc_ms": (t_ipc - t0) if ipc else None,
               "status_ms": (t_status - t0) if ok else None,
               "adopted_ms": (t_adopt - t0) if ad else None,
               "restored_ms": (t_tiled - t0) if rs else None,
               "cpu_s_10s": c["cpu_ns"] / 1e9 if c else None,
               "footprint_mb_10s": c["fp"] / 1048576.0 if c else None,
               "started": rift_started(pid) if pid else None, **env_now()}
        out.append(rec)
        LOG(f"restart {i + 1}/{n}: status +{fmt(rec['status_ms'])} ms, adopted +{fmt(rec['adopted_ms'])} ms, "
            f"tiled +{fmt(rec['restored_ms'])} ms, {fmt(rec['cpu_s_10s'])} s CPU in 10 s")
        if not rs:
            LOG.note(f"restart {i + 1}: the windows did not come back tiled from the saved layout")
        time.sleep(3.0)
    g.pid = rift_pid()
    # The scripting addition outlives rift (it lives in Dock), and rift's
    # run_on_start loads it again; this is the belt to that, as asked.
    rc, out_, err, _ = run(["/usr/bin/sudo", "-n", RIFT, "sa", "load"], timeout=60)
    rc2, text, _ = status_text()
    if not addition_ok(text):
        LOG.note(f"scripting addition not healthy after the restarts: {(out_ + err).strip()[:200]}")
    # A restart re-reads the config file, so the runtime TextEdit rule is gone
    # and anything else set at runtime before this run with it; the teardown
    # puts the found config back key by key.
    return out

# ------------------------------------------------------------- analysis

def analyse_idle(windows, ring, metrics, extra):
    chunks = {k: [] for k in ("cpu_pct", "ps_cpu", "rss_mb", "fp_mb", "wakeups", "csw", "msgs")}
    win_cpu, ring_kb, ring_lines, loads, fp_ex, rss_ex = [], [], [], [], [], []
    for w in windows:
        if not steady(w["samples"]) or w["frames"][0] != w["frames"][1]:
            LOG.note("an idle window saw the display set, the Dock or a visible frame change; dropped")
            continue
        r = window_rates(w["samples"])
        if ring:
            fp_ex.append([s["fp"] / 1048576.0 - ring.mem_at(ring.ring(s["t"] * 1000)) / 1048576.0
                          for s in w["samples"] if s.get("alive")])
            rss_ex.append([s["rss"] / 1048576.0 - ring.mem_at(ring.ring(s["t"] * 1000)) / 1048576.0
                           for s in w["samples"] if s.get("alive")])
        for k in chunks:
            chunks[k].append(r[k])
        win_cpu.append([r.get("cpu_pct_window")])
        loads.extend(r["load1"])
        if ring:
            a, b = ring.ring(w["t0"] * 1000), ring.ring(w["t1"] * 1000)
            lines, nbytes = ring.volume(a, b)
            mins = (b - a) / 60000.0
            ring_kb.append([nbytes / 1024.0 / mins])
            ring_lines.append([sum(lines.values()) / mins])
            extra.setdefault("idle_ring_lines", []).append(lines)
        extra.setdefault("idle_threads_max", []).append(r.get("threads_max"))
        extra.setdefault("idle_disk_w_kb", []).append(r.get("disk_w_kb"))
    metrics["idle.cpu_pct"] = metric(chunks["cpu_pct"], "%")
    metrics["idle.cpu_pct_window"] = metric(win_cpu, "%")
    metrics["idle.ps_cpu"] = metric(chunks["ps_cpu"], "%")
    metrics["idle.rss_mb"] = metric(chunks["rss_mb"], "MB")
    metrics["idle.footprint_mb"] = metric(chunks["fp_mb"], "MB")
    if ring:
        metrics["idle.footprint_ex_ring_mb"] = metric(fp_ex, "MB")
        metrics["idle.rss_ex_ring_mb"] = metric(rss_ex, "MB")
        extra["ring_mb_at_dump"] = ring.raw_bytes / 1048576.0
        extra["ring_full"] = ring.full
    metrics["idle.wakeups_per_s"] = metric(chunks["wakeups"], "/s")
    metrics["idle.csw_per_s"] = metric(chunks["csw"], "/s")
    metrics["idle.mach_msgs_per_s"] = metric(chunks["msgs"], "/s")
    if ring_kb:
        metrics["idle.ring_kb_per_min"] = metric(ring_kb, "KB")
        metrics["idle.ring_lines_per_min"] = metric(ring_lines, "count")
    return loads


def analyse_tap(burst, ring, metrics, shapes, extra):
    pairs = []
    a, b = burst["phases"]["hotkey"]
    acts = ring.tap_acts(ring.ring(a) - 200, ring.ring(b) + 200)
    keydowns = [ms for ms, ty, consumed, us in acts if ty == "KeyDown" and consumed]
    # Pair each press with the first consumed KeyDown logged after it, on the
    # Flight-line clock, which is good to a few milliseconds.
    for t in burst["presses"]:
        r = next((ms for ms in keydowns if ms >= ring.ring(t) - 15), None)
        pairs.append((t, r))
        if r is not None:
            keydowns.remove(r)
    ring.tie(pairs)
    consumed, slow_passed, by_phase = {}, [], {}
    key_us, drag_us, button_us = [], [], []
    # Each phase reads until 300 ms after its last post (a callback is logged
    # when it ends), and never into the next phase.
    order = sorted(burst["phases"].items(), key=lambda kv: kv[1][0])
    for i, (phase, (a, b)) in enumerate(order):
        stop = ring.ring(b) + 300
        if i + 1 < len(order):
            stop = min(stop, ring.ring(order[i + 1][1][0]) - 5)
        acts = ring.tap_acts(ring.ring(a) - 5, stop)
        counts = {}
        for ms, ty, was_consumed, us in acts:
            if was_consumed:
                counts[ty] = counts.get(ty, 0) + 1
                if phase == "hotkey" and ty == "KeyDown":
                    key_us.append(us)
                elif phase == "modifier_drag" and ty == "LeftMouseDragged":
                    drag_us.append(us)
                elif phase == "modifier_drag" and ty in ("LeftMouseDown", "LeftMouseUp"):
                    button_us.append(us)
            else:
                slow_passed.append(us)
        by_phase[phase] = counts
    # Judged as which event types each phase's events were consumed as -- the
    # tap's contract -- and, separately, what share of the events posted to be
    # consumed were: a tap that swallows the press and release of a modifier
    # drag but lets half its samples through keeps the first and fails the
    # second. The raw counts stay in `extra`.
    shapes["tap.consumed"] = {phase: sorted(c) for phase, c in by_phase.items()}
    shares = []
    for phase, want_types in (("hotkey", ("KeyDown",)),
                              ("modifier_drag", ("LeftMouseDown", "LeftMouseDragged", "LeftMouseUp"))):
        posted = burst["posted"].get(phase) or {}
        for ty in want_types:
            if posted.get(ty):
                shares.append(by_phase.get(phase, {}).get(ty, 0) / posted[ty])
    metrics["tap.consumed_share"] = metric([[min(shares)]] if shares else [[]], "share")
    extra["tap_consumed_counts"] = by_phase
    extra["tap_posted"] = burst["posted"]
    extra["tap_slow_passed_us"] = slow_passed
    metrics["tap.consumed_key_us"] = metric([key_us], "us")
    metrics["tap.consumed_drag_us"] = metric([drag_us], "us")
    metrics["tap.consumed_button_us"] = metric([button_us], "us")
    metrics["tap.slow_passed"] = metric([[len(slow_passed)]], "count")
    # From the tap's consumed KeyDown to the reactor taking the command it
    # sent: the hotkey's trip across the channel into the reactor's queue.
    a, b = burst["phases"]["hotkey"]
    cmds = [ms for ms, _ in ring.commands("set_workspace_layout", ring.ring(a) - 50, ring.ring(b) + 500)]
    taps = [ms for ms, ty, c, us in ring.tap_acts(ring.ring(a) - 50, ring.ring(b) + 300) if ty == "KeyDown" and c]
    lat = []
    for t in taps:
        nxt = next((c for c in cmds if c >= t), None)
        if nxt is not None and nxt - t < 1000:
            lat.append(nxt - t)
            cmds.remove(nxt)
    metrics["tap.hotkey_to_command_ms"] = metric([lat], "ms")
    extra["tap_clock_tie"] = ring.offset_source
    extra["clock_flight_minus_tap_ms"] = getattr(ring, "flight_minus_tap", None)
    extra["clock_tap_tie_spread_ms"] = getattr(ring, "tie_spread", None)


def analyse_arrange(ops, g, ring, needle="toggle_workspace_layout", bounds=None, reach=400):
    """Per operation, from the flight recorder: when the reactor took the
    command, when it wrote the windows' frames (`Out`, logged on the app
    actor's thread just before the AX calls), and when each window's write
    came back (`WindowFrameChanged` with requested=true, sent after the
    actor's own read-back). The writes of one app go out as one batch and the
    actor works through them in turn, so a window's AX cost is counted from
    whichever is later, its write or the previous window's answer."""
    mine = g.my_ids()
    starts = ring.match_commands(needle, [ring.ring(op["t0"]) for op in ops], reach)
    acks = {}
    for ms, body in ring.events("WindowFrameChanged"):
        try:
            payload = json.loads(body)["WindowFrameChanged"]
            wid, requested = payload[0], payload[3]
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        if requested is True and (wid.get("pid"), wid.get("idx")) in mine:
            acks.setdefault((wid["pid"], wid["idx"]), []).append(ms)
    outs = [(ms, pid, idx) for ms, pid, idx, frame in ring.outs if (pid, idx) in mine]
    edges = sorted(bounds) if bounds else []
    res = {"dispatch": [], "span": [], "total": [], "ack": [], "writes": [], "cli": [],
           "found": sum(1 for s in starts if s is not None)}
    for i, (op, t_cmd) in enumerate(zip(ops, starts)):
        res["cli"].append(op.get("cli_ms", op.get("ms")))
        if t_cmd is None:
            continue
        nxt = next((e for e in edges if e > t_cmd + 2), None)
        later = next((s for s in starts[i + 1:] if s is not None), None)
        stop = min(x for x in (nxt, later, t_cmd + 1500) if x is not None)
        batch = [(ms, pid, idx) for ms, pid, idx in outs if t_cmd <= ms < stop]
        res["writes"].append(len(batch))
        if not batch:
            continue
        res["dispatch"].append(batch[0][0] - t_cmd)
        res["span"].append(batch[-1][0] - batch[0][0])
        answered = []
        for ms, pid, idx in batch:
            a = next((x for x in acks.get((pid, idx), []) if ms <= x < ms + 1000), None)
            if a is not None:
                answered.append((a, ms))
        answered.sort()
        free = None
        for a, out_ms in answered:
            res["ack"].append(a - max(out_ms, free if free is not None else out_ms))
            free = a
        if answered:
            res["total"].append(answered[-1][0] - t_cmd)
    if res["found"] < len(ops):
        LOG.note(f"{len(ops) - res['found']} of {len(ops)} {needle} commands not found in the flight recorder")
    return res


def analyse_appear(recs, ring, metrics, extra):
    ws_to, created_to, open_to, seen = [], [], [], []
    detail = []
    for rec in recs:
        if rec.get("pid") is None:
            continue
        pid, idx, wsid = rec["pid"], rec["idx"], rec.get("wsid")
        t_open = ring.ring(rec["t_open"])
        first_out = next((ms for ms, p, i, f in ring.outs if p == pid and i == idx and ms >= t_open - 50), None)
        t_ws = None
        if wsid is not None:
            for ms, body in ring.events("WindowServerAppeared", t_open - 50, t_open + 10000):
                if body.startswith('{"WindowServerAppeared":[' + str(wsid) + ","):
                    t_ws = ms
                    break
        t_created = None
        needle = f'"pid":{pid},"idx":{idx}'
        for name in ("WindowCreated", "WindowsDiscovered", "ApplicationLaunched"):
            for ms, body in ring.events(name, t_open - 50, t_open + 10000):
                if needle in body.replace(" ", ""):
                    t_created = ms if t_created is None else min(t_created, ms)
                    break
        d = {"first_out": first_out, "ws_appeared": t_ws, "created": t_created, "t_open": t_open}
        detail.append(d)
        if first_out is None:
            continue
        open_to.append(first_out - t_open)
        if t_ws is not None:
            ws_to.append(first_out - t_ws)
        if t_created is not None:
            created_to.append(first_out - t_created)
        if rec.get("tiled_seen_ms") is not None:
            seen.append(rec["tiled_seen_ms"])
    metrics["appear.ws_to_write_ms"] = metric([ws_to], "ms")
    metrics["appear.created_to_write_ms"] = metric([created_to], "ms")
    metrics["appear.open_to_write_ms"] = metric([open_to], "ms")
    extra["appear_open_to_tiled_query_ms"] = seen
    extra["appear_detail"] = detail


def analyse_switches(recs, g, ring, metrics, extra):
    if not recs:
        return
    uuid = g.main.get("uuid")
    states = []
    for ms, body in ring.events("SpaceStateChanged"):
        try:
            st = json.loads(body)["SpaceStateChanged"]
            shown = {s.get("display_uuid"): s.get("space") for s in st.get("screens") or []}
            states.append((ms, shown.get(uuid)))
        except (ValueError, KeyError, TypeError):
            continue
    ring_ms = []
    cmds = ring.match_commands("switch_to_space", [ring.ring(r["t0"]) for r in recs], 300)
    for rec, t_cmd in zip(recs, cmds):
        if t_cmd is None:
            continue
        t_state = next((ms for ms, sp in states if ms >= t_cmd and sp == rec["target"]), None)
        if t_state is not None and t_state - t_cmd < 3000:
            ring_ms.append(t_state - t_cmd)
    metrics["switch.cli_ms"] = metric([[r["cli_ms"] for r in recs]], "ms")
    metrics["switch.seen_after_return_ms"] = metric([[r["seen_ms"] for r in recs]], "ms")
    metrics["switch.total_ms"] = metric([[r["total_ms"] for r in recs]], "ms")
    metrics["switch.ring_ms"] = metric([ring_ms], "ms")
    missed = sum(1 for r in recs if r["seen_ms"] is None)
    if missed:
        LOG.note(f"{missed} of {len(recs)} switches never showed in query displays within 3 s")
    extra["switch_failed_rc"] = sum(1 for r in recs if r["rc"] != 0)


def analyse_loops(loops, g, ring, metrics, shapes, extra):
    cpu, cpu_per_op, op_ms, rss, fp, growth, wk, msgs, ring_kb, acks = ([] for _ in range(10))
    fp_ex, growth_ex = [], []
    failed, writes = 0, []
    loads = []
    for lp in loops:
        if not steady(lp["samples"]) or lp["frames"][0] != lp["frames"][1]:
            LOG.note("a layout loop saw the display set, the Dock or a visible frame change; dropped")
            continue
        r = window_rates(lp["samples"])
        loads.extend(r["load1"])
        live = [s for s in lp["samples"] if s.get("alive")]
        if ring and len(live) >= 2:
            ex = [s["fp"] / 1048576.0 - ring.mem_at(ring.ring(s["t"] * 1000)) / 1048576.0 for s in live]
            fp_ex.append(ex)
            growth_ex.append([ex[-1] - ex[0]])
        cpu.append(r["cpu_pct"])
        ok_ops = [o for o in lp["ops"] if o["rc"] == 0]
        failed += len(lp["ops"]) - len(ok_ops)
        cpu_per_op.append([r["cpu_s"] * 1000.0 / max(1, len(ok_ops))] if "cpu_s" in r else [])
        op_ms.append([o["ms"] for o in ok_ops])
        rss.append(r["rss_mb"])
        fp.append(r["fp_mb"])
        growth.append([r.get("fp_growth_mb")])
        wk.append(r["wakeups"])
        msgs.append(r["msgs"])
        if ring:
            a, b = ring.ring(lp["t0"]), ring.ring(lp["t1"])
            lines, nbytes = ring.volume(a, b)
            ring_kb.append([nbytes / 1024.0 / ((b - a) / 60000.0)])
            extra.setdefault("loop_ring_lines", []).append(lines)
            res = analyse_arrange([o for o in lp["ops"] if o["op"].startswith("workspace toggle-layout")],
                                  g, ring, bounds=[ring.ring(o["t0"]) for o in lp["ops"]], reach=110)
            acks.append(res["ack"])
            writes.extend(res["writes"])
    metrics["loop.cpu_pct"] = metric(cpu, "%")
    metrics["loop.cpu_ms_per_op"] = metric(cpu_per_op, "ms")
    metrics["loop.op_cli_ms"] = metric(op_ms, "ms")
    metrics["loop.rss_mb"] = metric(rss, "MB")
    metrics["loop.footprint_mb"] = metric(fp, "MB")
    metrics["loop.footprint_growth_mb"] = metric(growth, "MB")
    if ring:
        metrics["loop.footprint_ex_ring_mb"] = metric(fp_ex, "MB")
        metrics["loop.footprint_growth_ex_ring_mb"] = metric(growth_ex, "MB")
    metrics["loop.wakeups_per_s"] = metric(wk, "/s")
    metrics["loop.mach_msgs_per_s"] = metric(msgs, "/s")
    if ring_kb:
        metrics["loop.ring_kb_per_min"] = metric(ring_kb, "KB")
        metrics["loop.write_ack_ms"] = metric(acks, "ms")
    shapes["loop.ops_failed"] = failed
    extra["loop_ops"] = [len(lp["ops"]) for lp in loops]
    extra["loop_op_times"] = [[round(o["t0"], 1), round(o["ms"], 1), o["rc"], o["op"]]
                              for lp in loops for o in lp["ops"]]
    extra["loop_toggle_writes"] = writes
    return loads


def analyse_churn(ch, g, ring, metrics, extra):
    r = window_rates(ch["samples"])
    cyc = ch["cycles"]
    metrics["churn.cpu_pct"] = metric([r["cpu_pct"]], "%")
    metrics["churn.cpu_s_per_cycle"] = metric([[r["cpu_s"] / max(1, len(cyc))]] if "cpu_s" in r else [[]], "s")
    metrics["churn.attach_seen_ms"] = metric([[c["attach_seen_ms"] for c in cyc]], "ms")
    metrics["churn.detach_seen_ms"] = metric([[c["detach_seen_ms"] for c in cyc]], "ms")
    metrics["churn.rss_mb"] = metric([r["rss_mb"]], "MB")
    if not steady(ch["samples"], displays_too=False):
        LOG.note("the Dock changed during the display churn")
    fps = [c["fp_mb"] for c in cyc if c.get("fp_mb") is not None]
    growth = (fps[-1] - fps[0]) if len(fps) >= 2 else None
    metrics["churn.footprint_growth_mb"] = metric([[growth]], "MB")
    if ring:
        ex = [c["fp_mb"] - ring.mem_at(ring.ring(c["t"])) / 1048576.0 for c in cyc if c.get("fp_mb") is not None]
        metrics["churn.footprint_growth_ex_ring_mb"] = metric([[ex[-1] - ex[0]]] if len(ex) >= 2 else [[]], "MB")
        extra["churn_fp_ex_ring_mb"] = ex
    # A leak is a slope, not a difference: least squares over the per-cycle
    # footprints, and how many steps went up. Ten steps all up is a leak;
    # up, down and up again is the allocator.
    if len(fps) >= 3:
        xs = list(range(len(fps)))
        mx, my = statistics.mean(xs), statistics.mean(fps)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, fps)) / sum((x - mx) ** 2 for x in xs)
        ups = sum(1 for a, b in zip(fps, fps[1:]) if b > a)
        extra["churn_fp_slope_kb_per_cycle"] = slope * 1024.0
        extra["churn_fp_steps_up"] = f"{ups}/{len(fps) - 1}"
    extra["churn_cycles"] = cyc
    extra["churn_attach_cg_ms"] = [c["attach_cg_ms"] for c in cyc]
    extra["churn_detach_cg_ms"] = [c["detach_cg_ms"] for c in cyc]
    if ring:
        a, b = ring.ring(ch["t0"]), ring.ring(ch["t1"])
        lines, nbytes = ring.volume(a, b)
        extra["churn_ring_kb"] = nbytes / 1024.0
        extra["churn_ring_lines"] = lines
        extra["churn_ring_mb_total"] = ring.bytes / 1048576.0
        extra["churn_named_acts"] = {k: len(ring.acts_of(k, a, b)) for k in (
            "display_churn_end", "record_arrival", "pass_done", "litter_noted", "litter_destroyed")}
    return r["load1"]


def analyse_restarts(recs, metrics):
    for key in ("ipc_ms", "status_ms", "adopted_ms", "restored_ms", "cpu_s_10s", "footprint_mb_10s"):
        unit = "ms" if key.endswith("_ms") else ("s" if key.startswith("cpu") else "MB")
        metrics[f"startup.{key}"] = metric([[r[key] for r in recs]], unit)

# ------------------------------------------------------------ the parts

# How long rift must have been running before anything is measured. vm-exec
# restarts a rift another harness killed just before the next run, and in its
# first minutes rift is still discovering windows and its ring is empty.
WARM_S = 75

PHASES = {"rest": ("idle", "tap", "arrange", "appear", "switch"),
          "load": ("loop", "churn", "restart")}


class Hammer(threading.Thread):
    """The live selftest's fault: rift asked for a desktop's windows twenty
    times a second, which is real work for it (IPC, the reactor, a window
    query) while nothing else changes."""

    def __init__(self, space):
        super().__init__(daemon=True)
        self.space = space
        self.calls = 0
        self._halt = threading.Event()

    def run(self):
        while not self._halt.is_set():
            query("windows", "--space-id", str(self.space))
            self.calls += 1
            self._halt.wait(0.05)

    def finish(self):
        self._halt.set()
        self.join(5)
        return self.calls


def measure_part(g, part, want, quick, inject, with_fault=False):
    """The phases of one part on an already set-up guest; returns
    (metrics, shapes, extra, loads, fault) where `fault` is the injected-fault
    window's own (metrics, extra, loads) when one was asked for."""
    metrics, shapes, extra, loads = {}, {}, {}, []
    fault = None
    if part == "rest":
        idle = burst = ops = apps = sw = None
        t_first = time.monotonic()
        if "idle" in want:
            hammer = Hammer(g.space) if inject else None
            if hammer:
                LOG("INJECTED FAULT: rift queried twenty times a second through the idle windows")
                hammer.start()
            idle = idle_windows(g, 1 if quick else 3, 15 if quick else 60)
            if hammer:
                extra["injected_queries"] = hammer.finish()
            g.calib.append(calibrate())
        if "tap" in want:
            LOG("tap burst")
            burst = tap_burst(g, Keys(), quick)
        if "arrange" in want:
            LOG("arrange: bsp<->stack toggles")
            ops = arrange_ops(g, 6 if quick else 12)
        if "appear" in want:
            LOG("window appearance")
            apps = appear(g, 2 if quick else 5)
        if "switch" in want:
            LOG("desktop switches")
            sw = switches(g, 6 if quick else 20)
        fault_win = None
        if with_fault:
            # The live selftest, carried by an ordinary run so it costs no
            # queue slot of its own: one more idle window, with rift queried
            # twenty times a second. Its result is kept apart and never feeds
            # a band; judged against the bands it must come back slower.
            hammer = Hammer(g.space)
            LOG("INJECTED FAULT: one more idle window, rift queried twenty times a second")
            hammer.start()
            fault_win = idle_windows(g, 1, 10 if quick else 20)
            calls = hammer.finish()
        ring = dump_ring("rest", t_first * 1000)
        g.ring_tie = None
        if fault_win:
            fm, fx = {}, {"injected_queries": calls}
            fl = analyse_idle(fault_win, ring, fm, fx)
            fault = (fm, fx, fl)
        if idle:
            loads += analyse_idle(idle, ring, metrics, extra)
        if burst:
            analyse_tap(burst, ring, metrics, shapes, extra)
            loads.append(burst["load1"])
            if ring.offset_source.startswith("tap"):
                g.ring_tie = (g.pid, ring.offset, ring.offset_source)
        loads += [r["load1"] for r in (ops or []) + (apps or []) + (sw or [])]
        if ops:
            extra["arrange_op_times"] = [[round(o["t0"], 1), round(o["cli_ms"], 1), o["rc"]] for o in ops]
            res = analyse_arrange(ops, g, ring)
            metrics["arrange.cli_ms"] = metric([res["cli"]], "ms")
            metrics["arrange.dispatch_ms"] = metric([res["dispatch"]], "ms")
            metrics["arrange.span_ms"] = metric([res["span"]], "ms")
            metrics["arrange.total_ms"] = metric([res["total"]], "ms")
            metrics["ax.write_ack_ms"] = metric([res["ack"]], "ms")
            shapes["arrange.writes_per_op"] = median(res["writes"]) if res["writes"] else None
            extra["arrange_writes"] = res["writes"]
        if apps:
            analyse_appear(apps, ring, metrics, extra)
        if sw:
            extra["switch_times"] = [[round(r["t0"], 1), round(r["t1"], 1), r["target"]] for r in sw]
            analyse_switches(sw, g, ring, metrics, extra)
        extra["ring_offset_source"] = ring.offset_source
        extra["ax_notif_acts"] = len(ring.acts_of("ax_notif"))
    else:
        loops, ch = [], None
        if "loop" in want:
            LOG(f"layout loop: {15 if quick else 60}s")
            loops.append(layout_loop(g, 15 if quick else 60))
            if g.shape0 and tree_shape(g.space) != g.shape0:
                cli("execute", "layout", "balance")
                time.sleep(1.0)
                if tree_shape(g.space) != g.shape0:
                    LOG.note("the layout loop did not end where it began")
            time.sleep(3)
        if "churn" in want:
            LOG(f"display churn: {2 if quick else 10} cycles")
            ch = churn(g, 2 if quick else 10)
            time.sleep(3)
        if loops or ch:
            ring = dump_ring("load", (loops[0]["t0"] if loops else ch["t0"]))
            tie = getattr(g, "ring_tie", None)
            if tie and tie[0] == g.pid:
                extra["clock_flight_minus_rest_tie_ms"] = ring.offset - tie[1]
                ring.offset, ring.offset_source = tie[1], tie[2] + ", from the rest part"
            extra["ring_offset_source"] = ring.offset_source
            if loops:
                loads += analyse_loops(loops, g, ring, metrics, shapes, extra)
            if ch:
                loads += analyse_churn(ch, g, ring, metrics, extra)
        if "restart" in want:
            LOG(f"restarts: {1 if quick else 3}")
            rs = restarts(g, 1 if quick else 3)
            analyse_restarts(rs, metrics)
            loads += [r["load1"] for r in rs]
    return metrics, shapes, extra, loads, fault


def measure(parts, mode, quick, only=None, inject=False, with_fault=False):
    """Every part asked for, in one locked run: one setup, the parts' phases
    in order (rest before load, because load ends by restarting rift), one
    teardown. One result file per part."""
    LOG.notes = []
    LOG.t0 = time.monotonic()
    parts = [p for p in PARTS if p in parts]
    g = Guest(quick)
    started = time.time()
    g.run_started = started
    base = {"harness": "performance", "schema": SCHEMA, "mode": mode, "quick": quick,
            "injected": inject}
    done = []          # (part, phases, metrics, shapes, extra, loads, notes, error, started, pid)
    faults = []        # the same, for injected-fault windows
    error = None
    try:
        g.preflight()
        base.update({"rift_version": g.version, "cli_version": g.cli_version})
        if g.started and not quick:
            up = time.time() - g.started
            if up < WARM_S - 15:
                LOG(f"rift up {up:.0f} s; waiting until it has been up {WARM_S - 15} s before setting up")
                time.sleep(WARM_S - 15 - up)
        g.setup()
        time.sleep(4 if quick else 10)
        if g.started and not quick:
            up = time.time() - g.started
            if up < WARM_S:
                time.sleep(WARM_S - up)
        g.uptime_measure = (time.time() - g.started) if g.started else None
        g.calib.append(calibrate())
        for part in parts:
            want = set(only or PHASES[part]) & set(PHASES[part])
            if not want:
                continue
            part_started, notes_before, pid_before = time.time(), len(LOG.notes), g.pid
            perr = None
            m = s = x = fault = None
            ld = []
            try:
                m, s, x, ld, fault = measure_part(g, part, want, quick, inject, with_fault)
            except Exception as exc:
                import traceback
                perr = f"{type(exc).__name__}: {exc}"
                LOG(f"ERROR in {part}: {perr}")
                traceback.print_exc()
            done.append((part, sorted(want), m or {}, s or {}, x or {}, ld, LOG.notes[notes_before:],
                         perr, part_started, pid_before))
            if fault:
                faults.append((part, ["idle"], fault[0], {}, fault[1], fault[2], [], None,
                               time.time(), pid_before))
            if perr:
                # A part that failed half-way may have left the guest anywhere;
                # the next part would be measuring that.
                break
    except Exception as exc:
        import traceback
        error = f"{type(exc).__name__}: {exc}"
        LOG(f"ERROR {error}")
        traceback.print_exc()
    finally:
        try:
            ok_restore = g.teardown()
        except Exception as exc:
            LOG(f"RESTORE FAILED with {type(exc).__name__}: {exc}")
            ok_restore = False
        try:
            g.calib.append(calibrate())
        except Exception:
            pass
    if not done:
        done.append((parts[0] if parts else "rest", [], {}, {}, {}, [], LOG.notes, error, started, g.pid))
    version = base.get("rift_version") or "unknown"
    os.makedirs(f"{RESULTS}/{version}", exist_ok=True)
    status = 0
    rift_displays = [(d.get("name"), d.get("frame")) for d in (displays() or [])]
    for item in [(d, False) for d in done] + [(f, True) for f in faults]:
        (part, phases, metrics, shapes, extra, loads, notes, perr, pstarted, pid), injected = item
        err = perr or error
        result = dict(base)
        if injected:
            result["injected"] = True
        result.update({
            "part": part, "phases": phases,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(pstarted)),
            "run_started": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started)),
            "duration_s": time.time() - started, "error": err,
            "conditions": {
                "load1": summary(loads),
                "calib_ms": list(g.calib),
                "displays": display_set(g.cg_list0),
                "displays_raw": g.cg_list0,
                "display_set": getattr(g, "disp0", None),
                "dock": getattr(g, "dock0", None),
                "visible_frames": getattr(g, "frames0", None),
                "rift_started": getattr(g, "started", None),
                "rift_uptime_at_start_s": getattr(g, "uptime0", None),
                "rift_uptime_at_measure_s": getattr(g, "uptime_measure", None),
                "rift_pid": pid,
                "rift_displays": rift_displays,
                "test_windows": len(g.mine),
                "foreign_windows": len(g.foreign),
                "windows_on_shown_desktops": len(getattr(g, "foreign_all", [])),
                "ncpu": os.cpu_count(),
            },
            "metrics": metrics, "shapes": shapes, "extra": extra,
            "notes": notes, "restore": g.restore, "restore_ok": ok_restore,
        })
        stem = f"{part}-fault" if injected else part
        path = f"{RESULTS}/{version}/{stem}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(pstarted))}.json"
        with open(path, "w") as fh:
            json.dump(result, fh, indent=1, sort_keys=True)
        print_result(result)
        print(f"PERF-RESULT {path}", flush=True)
        status = max(status, 0 if err is None and ok_restore else (5 if err is None else 1))
    return status


def print_result(res):
    print(f"\n== performance {res['part']} on rift {res.get('rift_version')} "
          f"({res.get('duration_s', 0):.0f} s, load {fmt((res['conditions']['load1'] or {}).get('median'))}, "
          f"calib {[round(c) for c in res['conditions']['calib_ms']]} ms) ==")
    for name in sorted(res["metrics"]):
        m = res["metrics"][name]
        u = m.get("unit", "")
        print(f"  {name:30} n={m['n']:<4} median {fmt(m['median'], u):>10} +-{fmt(m.get('noise'), u):<9}"
              f" p90 {fmt(m['p90'], u):>10}  max {fmt(m['max'], u):>10}")
    for name, v in sorted(res["shapes"].items()):
        print(f"  {name:30} {json.dumps(v, sort_keys=True)}")
    if res.get("error"):
        print(f"  ERROR: {res['error']}")
    for n in res.get("notes") or []:
        print(f"  note: {n}")

# ======================================================================== host

REPO = os.path.abspath(os.path.join(HARNESS, "..", ".."))
VM_EXEC = os.path.join(REPO, "scripts", "vm-exec")
VM_SSH = os.path.join(REPO, "scripts", "vm-ssh")
BASELINES = os.path.join(HARNESS, "baseline")
PARTS = ("rest", "load")
# How many standard deviations of a median the band allows on each side. At
# 3, a metric whose noise really is what the repeats showed leaves its band on
# a same-build run about one time in three hundred.
Z = 3.0
# A part's band needs two sittings at least: one sitting cannot say how far a
# number moves between sittings, which is the larger of the two noises here.
MIN_SITTINGS = 2


def on_host():
    return os.path.exists(VM_EXEC)


def guest_run(parts, mode, quick=False, extra=()):
    """The parts in the guest through vm-exec, which queues on the shared
    lock (HX_LOCK_WAIT, four hours by default here) and streams the guest's
    log. Results are fetched from the files the guest wrote, not scraped from
    the log, so a dropped stream loses nothing (`--pull` fetches them later).

    vm-exec is a bash script that is still being improved while people queue
    on it, and bash reads a script as it runs: an edit under a waiting copy
    kills it with an unbound variable before it ever reaches the guest. Such
    a death is retried (it never touched the guest); any other is not."""
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env.setdefault("HX_TIMEOUT", "1500")
    cmd = [VM_EXEC, "--push", HARNESS, os.path.join(HARNESS, "run.py"),
           "--measure", ",".join(parts), "--mode", mode] + (["--quick"] if quick else []) + list(extra)
    for attempt in range(4):
        print(f"$ {' '.join(cmd)}", flush=True)
        proc = subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, env=env)
        paths, revived, died, started, broken = [], False, False, False, False
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            if line.startswith("PERF-RESULT "):
                paths.append(line.split(None, 1)[1].strip())
            if line.startswith("[") and "s] " in line[:12]:
                started = True
            if re.search(r"vm-exec: line \d+: .*(unbound variable|syntax error|command not found)", line):
                broken = True
            # vm-exec's own word on rift's health around the run.
            if "rift was NOT running in the guest" in line:
                revived = True
            if "rift is NOT running after this run" in line:
                died = True
        rc = proc.wait()
        if paths or started or not broken:
            break
        print(f"vm-exec died before reaching the guest (edited under it?); queueing again ({attempt + 1}/3)",
              flush=True)
        time.sleep(5)
    if not paths:
        raise RuntimeError(f"the guest produced no result (vm-exec exited {rc})")
    out = []
    for path in paths:
        res = fetch(path)
        res["vm_exec"] = {"exit": rc, "revived_rift_before": revived, "rift_dead_after": died}
        if died:
            # Whatever this run measured, it measured on the way to a dead rift.
            res["error"] = (res.get("error") or "") + " rift was not running after the run (vm-exec)"
        out.append(res)
    if died:
        print("vm-exec: rift is NOT running after this run -- the run counts as failed")
    return out, rc


def fetch(path):
    p = subprocess.run([VM_SSH, f"cat '{path}'"], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"could not fetch {path}: {p.stderr.strip()}")
    res = derive(json.loads(p.stdout))
    res["guest_path"] = path
    return res


def version_dir(version):
    return os.path.join(BASELINES, version)


def save_run(res):
    # Injected-fault windows are kept beside the runs, never among them.
    d = os.path.join(version_dir(res["rift_version"]), "selftest" if res.get("injected") else "runs")
    os.makedirs(d, exist_ok=True)
    name = os.path.basename(res.get("guest_path") or f"{res['part']}-{int(time.time())}.json")
    path = os.path.join(d, name)
    with open(path, "w") as fh:
        json.dump(res, fh, indent=1, sort_keys=True)
        fh.write("\n")
    return path


def load_runs(version):
    d = os.path.join(version_dir(version), "runs")
    out = []
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if name.endswith(".json"):
            with open(os.path.join(d, name)) as fh:
                r = derive(json.load(fh))
            r["_file"] = name
            out.append(r)
    return out


def usable(run_):
    """Whether a run may feed a band: whole, not --quick, not carrying an
    injected fault, and it put the guest back."""
    return (not run_.get("error") and not run_.get("quick") and not run_.get("injected")
            and run_.get("restore_ok", True)
            and set(run_.get("phases") or PHASES[run_["part"]]) == set(PHASES[run_["part"]]))


def compute_bands(runs, version):
    """A band per metric from every usable baseline run of this version.

    centre  the mean of the runs' medians;
    noise   sqrt(mean within-run variance of the median, by bootstrap, plus
            the variance of the run medians between sittings);
    half    max(Z * noise, the metric's absolute floor, its relative floor
            times the centre).
    The derivation is kept beside every band so a reader can see which term
    set it."""
    runs = [r for r in runs if usable(r)]
    out = {"version": version, "computed": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "z": Z, "runs": {}, "metrics": {}, "shapes": {}, "conditions": {}}
    for part in PARTS:
        mine = [r for r in runs if r["part"] == part]
        if not mine:
            continue
        # Sittings under different displays, Dock or windows are not repeats of
        # one another; the newest sitting's conditions decide which count.
        def key(r):
            c = r["conditions"]
            return json.dumps([c.get("displays"), c.get("dock"), c.get("visible_frames"),
                               c.get("test_windows"), c.get("foreign_windows")], sort_keys=True)
        newest = max(mine, key=lambda r: r.get("started", ""))
        excluded = [r["_file"] for r in mine if key(r) != key(newest)]
        mine = [r for r in mine if key(r) == key(newest)]
        out["runs"][part] = [r["_file"] for r in mine]
        if excluded:
            out.setdefault("excluded", {})[part] = excluded
        loads = [r["conditions"]["load1"]["median"] for r in mine if r["conditions"]["load1"].get("median") is not None]
        calib = [c for r in mine for c in r["conditions"]["calib_ms"]]
        out["conditions"][part] = {
            "load1": [min(loads), max(loads)] if loads else None,
            "calib_ms": [min(calib), max(calib)] if calib else None,
            "displays": mine[0]["conditions"]["displays"],
            "dock": mine[0]["conditions"].get("dock"),
            "visible_frames": mine[0]["conditions"].get("visible_frames"),
            "test_windows": mine[0]["conditions"]["test_windows"],
            "foreign_windows": sorted({r["conditions"]["foreign_windows"] for r in mine}),
            "windows_on_shown_desktops": sorted({r["conditions"].get("windows_on_shown_desktops")
                                                 for r in mine} - {None}),
            "sittings": len(mine),
        }
        names = sorted({n for r in mine for n in r["metrics"]})
        for name in names:
            ms = [r["metrics"][name] for r in mine if name in r["metrics"]]
            meds = [median(pooled(m)) for m in ms if pooled(m)]
            if not meds:
                continue
            spec = SPEC.get(name, {})
            within = [boot_sd(pooled(m)) ** 2 for m in ms if pooled(m)]
            between = statistics.variance(meds) if len(meds) >= 2 else 0.0
            noise = math.sqrt(statistics.mean(within) + between)
            centre = statistics.mean(meds)
            floor_abs = spec.get("abs", 0.0)
            floor_rel = spec.get("rel", 0.0) * abs(centre)
            half = max(Z * noise, floor_abs, floor_rel)
            set_by = max((("noise", Z * noise), ("abs floor", floor_abs), ("rel floor", floor_rel)),
                         key=lambda kv: kv[1])[0]
            out["metrics"][name] = {
                "part": part, "unit": spec.get("unit", ms[0].get("unit", "")),
                "better": spec.get("better", "info"), "judged": name in SPEC,
                "lo": centre - half, "hi": centre + half, "centre": centre, "half": half,
                "set_by": set_by, "run_medians": meds,
                "within_sd": math.sqrt(statistics.mean(within)), "between_sd": math.sqrt(between),
                "p90": [m.get("p90") for m in ms], "max": [m.get("max") for m in ms],
                "n": [m.get("n") for m in ms],
            }
        for name in sorted({n for r in mine for n in r["shapes"]}):
            vals = [json.dumps(r["shapes"].get(name), sort_keys=True) for r in mine]
            out["shapes"][name] = {"part": part, "value": json.loads(vals[0]),
                                   "stable": len(set(vals)) == 1,
                                   "values": [json.loads(v) for v in vals]}
    return out


def newest_bands(prefer=None):
    if prefer:
        path = os.path.join(version_dir(prefer), "bands.json")
        with open(path) as fh:
            return json.load(fh), path
    best = None
    for v in os.listdir(BASELINES) if os.path.isdir(BASELINES) else []:
        path = os.path.join(BASELINES, v, "bands.json")
        if os.path.exists(path) and (best is None or os.path.getmtime(path) > os.path.getmtime(best)):
            best = path
    if not best:
        raise RuntimeError("no baseline yet: run --baseline (twice, at different times) first")
    with open(best) as fh:
        return json.load(fh), best


def comparable(res, bands):
    """Reasons a run cannot be judged against this baseline at all. A run
    measured under different conditions is not a regression or an
    improvement, and saying it is would be worse than saying nothing."""
    part = res["part"]
    cond = bands["conditions"].get(part)
    why = []
    if cond is None:
        return [f"the baseline has no {part} runs"]
    if cond["sittings"] < MIN_SITTINGS:
        why.append(f"the baseline has {cond['sittings']} sitting(s) of {part}; "
                   f"its bands need {MIN_SITTINGS}")
    if res.get("error"):
        why.append(f"the run failed: {res['error']}")
    if res.get("quick"):
        why.append("a --quick run measures less of everything")
    c = res["conditions"]
    if c["displays"] != cond["displays"]:
        why.append(f"display set differs: {c['displays']} vs {cond['displays']}")
    if cond.get("dock") and c.get("dock") != cond["dock"]:
        why.append(f"the Dock differs: {c.get('dock')} vs {cond['dock']}")
    if cond.get("visible_frames") and c.get("visible_frames") != cond["visible_frames"]:
        why.append(f"visible frames differ: {c.get('visible_frames')} vs {cond['visible_frames']}")
    up = c.get("rift_uptime_at_measure_s")
    if up is not None and up < WARM_S - 5:
        why.append(f"rift had been running {up:.0f} s when the measuring began (cold)")
    if c["test_windows"] != cond["test_windows"]:
        why.append(f"{c['test_windows']} test windows vs {cond['test_windows']}")
    if c["foreign_windows"] not in cond["foreign_windows"]:
        why.append(f"{c['foreign_windows']} other window(s) on the desktop vs {cond['foreign_windows']}")
    load = (c.get("load1") or {}).get("median")
    if cond.get("load1") and load is not None:
        lo, hi = cond["load1"]
        slack = max(1.0, 0.5 * hi)
        if load > hi + slack or load < lo - slack:
            why.append(f"guest load {load:.2f} against {lo:.2f}-{hi:.2f} at baseline "
                       f"(allowed {max(0.0, lo - slack):.2f}-{hi + slack:.2f})")
    if cond.get("calib_ms") and c.get("calib_ms"):
        lo, hi = cond["calib_ms"]
        cm = median(c["calib_ms"])
        if cm > hi * 1.35 or cm < lo / 1.35:
            why.append(f"the guest ran the calibration loop in {cm:.0f} ms against {lo:.0f}-{hi:.0f} "
                       "at baseline: the host is loaded differently")
    return why


def judge(res, bands):
    """Findings for one run: (kind, metric, text). kind is "slower"
    (a regression), "faster" (for review), "changed" (a shape moved, for
    review) or "missing" (the baseline has it, this run does not)."""
    part = res["part"]
    findings = []
    for name, b in sorted(bands["metrics"].items()):
        if b["part"] != part or not b.get("judged"):
            continue
        m = res["metrics"].get(name)
        val = median(pooled(m)) if m else None
        if val is None:
            findings.append(("missing", name, f"{name}: measured at baseline, not in this run"))
            continue
        u = b["unit"]
        where = f"median {fmt(val, u)} against band {fmt(b['lo'], u)}..{fmt(b['hi'], u)} " \
                f"(baseline {fmt(b['centre'], u)}; p90 {fmt(m.get('p90'), u)}, max {fmt(m.get('max'), u)})"
        if val > b["hi"]:
            kind = "slower" if b["better"] == "lower" else "faster"
        elif val < b["lo"]:
            kind = "faster" if b["better"] == "lower" else "slower"
        else:
            continue
        findings.append((kind, name, f"{name}: {where}"))
    for name, s in sorted(bands["shapes"].items()):
        if s["part"] != part or not s["stable"]:
            continue
        have = res["shapes"].get(name)
        if json.dumps(have, sort_keys=True) != json.dumps(s["value"], sort_keys=True):
            findings.append(("changed", name, f"{name}: {json.dumps(have, sort_keys=True)} "
                             f"where the baseline had {json.dumps(s['value'], sort_keys=True)} "
                             f"({SHAPES.get(name, '')})"))
    return findings


def report(res, bands, path=None):
    """Prints the verdict for one run; returns its exit status."""
    print(f"\n== {res['part']}: rift {res.get('rift_version')} against baseline "
          f"{bands['version']}{f' ({path})' if path else ''} ==")
    c = res["conditions"]
    print(f"   load {fmt((c.get('load1') or {}).get('median'))}, calibration {[round(x) for x in c.get('calib_ms') or []]} ms, "
          f"displays {c.get('displays')}")
    why = comparable(res, bands)
    if why:
        print("   NOT COMPARED:")
        for w in why:
            print(f"     - {w}")
        return 2
    findings = judge(res, bands)
    if not res.get("restore_ok", True):
        print(f"   WARNING: this run did not restore the guest: {res.get('restore')}")
    cond = bands["conditions"].get(res["part"]) or {}
    have, had = c.get("windows_on_shown_desktops"), cond.get("windows_on_shown_desktops")
    if have is not None and had and have not in had:
        # Not refused: other harnesses leave floats on the probe display as a
        # matter of course. But rift re-reads every float's frame from the
        # window server once per screen per arrange, so the loop's and the
        # arrange's numbers carry them.
        print(f"   WARNING: {have} window(s) on the shown desktops against {had} at baseline; "
              "arrange and loop numbers include rift re-reading each float on every pass")
    flagged = {f[1]: f[0] for f in findings}
    for name, b in sorted(bands["metrics"].items()):
        if b["part"] != res["part"] or not b.get("judged"):
            continue
        m = res["metrics"].get(name)
        val = median(pooled(m)) if m else None
        u = b["unit"]
        print(f"   {flagged.get(name, ''):7} {name:34} {fmt(val, u):>10}   band {fmt(b['lo'], u)} .. {fmt(b['hi'], u)}")
    if not findings:
        print("   every judged median is inside its band")
        return 0
    for label, kinds in (("REGRESSIONS (slower)", ("slower",)), ("FOR REVIEW (faster)", ("faster",)),
                         ("FOR REVIEW (changed)", ("changed",)), ("FOR REVIEW (missing)", ("missing",))):
        hits = [f for f in findings if f[0] in kinds]
        if hits:
            print(f"   {label}:")
            for _, _, text in hits:
                print(f"     - {text}")
    return 1 if any(f[0] == "slower" for f in findings) else 0


def write_bands(version):
    runs = load_runs(version)
    bands = compute_bands(runs, version)
    path = os.path.join(version_dir(version), "bands.json")
    with open(path, "w") as fh:
        json.dump(bands, fh, indent=1, sort_keys=True)
        fh.write("\n")
    return bands, path


def print_bands(bands):
    print(f"\nbands for {bands['version']} (z={bands['z']}):")
    for part in PARTS:
        cond = bands["conditions"].get(part)
        if not cond:
            continue
        print(f"  [{part}] {cond['sittings']} sitting(s), load {cond['load1']}, calibration {cond['calib_ms']} ms")
        for name, b in sorted(bands["metrics"].items()):
            if b["part"] != part:
                continue
            u = b["unit"]
            meds = ", ".join(fmt(x) for x in b["run_medians"])
            print(f"    {name:30} {fmt(b['lo'], u):>9} .. {fmt(b['hi'], u):<9} medians [{meds}]  "
                  f"sd in/between {fmt(b['within_sd'])}/{fmt(b['between_sd'])}  set by {b['set_by']}"
                  + ("" if b["judged"] else "  (not judged)"))
        for name, s in sorted(bands["shapes"].items()):
            if s["part"] == part:
                print(f"    {name:30} {json.dumps(s['value'], sort_keys=True)}{'' if s['stable'] else '  (unstable: not judged)'}")

# ------------------------------------------------------------- selftest

def selftest_analysis(expect):
    """The flight-recorder analysis read back from a dump written here with
    known answers: a hotkey burst, modifier drags, slow passed callbacks, an
    arrange, a switch and a window appearing, each at latencies chosen for
    the test. Proves the parsing and the pairing, which the guest runs cannot
    tell apart from rift's own numbers."""
    import tempfile
    off = 1000.0                      # ring ms = monotonic ms + off
    lines = []

    def ev(ms, body):
        lines.append(f"Ev {int(ms)} {body}")

    def act(ms, src_, kind, detail):
        lines.append("Act " + json.dumps({"ms": int(ms), "src": src_, "kind": kind, "detail": detail},
                                         separators=(",", ":")))

    def out(ms, pid, idx):
        lines.append("Out " + json.dumps({"ms": int(ms), "pid": pid, "idx": idx,
                                          "frame": [0.0, 0.0, 100.0, 100.0]}, separators=(",", ":")))

    presses = [5000.0 + 250 * i for i in range(20)]
    for p in presses:
        act(p + off + 1, "input", "tap", ["CGEventType(10)", True, 50])
        ev(p + off + 3, '{"Command":{"set_workspace_layout":{"workspace":null,"mode":"bsp"}}}')
    drag0 = 12000.0
    act(drag0 + off, "input", "tap", ["CGEventType(1)", True, 300])
    for k in range(20):
        act(drag0 + off + 20 + 16 * k, "input", "tap", ["CGEventType(6)", True, 40])
    act(drag0 + off + 400, "input", "tap", ["CGEventType(2)", True, 200])
    act(3100 + off, "input", "tap", ["CGEventType(10)", False, 1500])
    act(10500 + off, "input", "tap", ["CGEventType(1)", False, 2200])
    mine = [(77, i) for i in (1, 2, 3, 4)]
    for j, t in enumerate((20000.0, 21500.0)):
        ev(t + off, '{"Command":{"toggle_workspace_layout":["bsp","stack"]}}')
        for pid, idx in mine:
            out(t + off + 1, pid, idx)
        for k, (pid, idx) in enumerate(mine):
            ev(t + off + 3 + 2 * k, '{"WindowFrameChanged":[{"pid":%d,"idx":%d},{},%d,true,null]}' % (pid, idx, j))
    ev(30000 + off, '{"Command":{"switch_to_space":2}}')
    ev(30012 + off, '{"SpaceStateChanged":{"screens":[{"display_uuid":"U1","space":5}]}}')
    ev(40100 + off, '{"WindowServerAppeared":[901,4,"User"]}')
    ev(40120 + off, '{"WindowCreated":[{"pid":77,"idx":9},{},null,null]}')
    out(40150 + off, 77, 9)
    lines.sort(key=lambda l: int(re.search(r"(?:Ev |\"ms\":)(\d+)", l).group(1)))
    dumped = 50000 + off
    fd, path = tempfile.mkstemp(suffix=".trace")
    with os.fdopen(fd, "w") as fh:
        fh.write('Flight {"dumped_at_ms":%d,"lines":%d}\n' % (dumped, len(lines)))
        fh.write("\n".join(lines) + "\n")
    try:
        # The Flight line puts the clock 3 ms out on purpose: the hotkey tie
        # has to pull it back.
        ring = Ring(path, dumped - off - 2.5 + 3.0)

        class G:
            main = {"uuid": "U1"}

            @staticmethod
            def my_ids():
                return set(mine)

        burst = {"phases": {"keys_passed": (3000.0, 3200.0), "hotkey": (presses[0] - 1, presses[-1] + 1),
                            "pointer_passed": (10400.0, 10600.0), "modifier_drag": (drag0 - 5, drag0 + 450)},
                 "posted": {"hotkey": {"KeyDown": 20},
                            "modifier_drag": {"LeftMouseDown": 1, "LeftMouseDragged": 25, "LeftMouseUp": 1}},
                 "presses": presses, "load1": 1.0}
        metrics, shapes, extra = {}, {}, {}
        analyse_tap(burst, ring, metrics, shapes, extra)
        expect("analysis: the hotkey presses tie the clock", round(ring.offset, 1), off + 1.0)
        expect("analysis: consumed KeyDown us", metrics["tap.consumed_key_us"]["median"], 50.0)
        expect("analysis: consumed drag us", (metrics["tap.consumed_drag_us"]["n"],
                                              metrics["tap.consumed_drag_us"]["median"]), (20, 40.0))
        expect("analysis: consumed buttons us", sorted(pooled(metrics["tap.consumed_button_us"])), [200.0, 300.0])
        expect("analysis: slow passed callbacks", metrics["tap.slow_passed"]["median"], 2.0)
        expect("analysis: hotkey to command ms", metrics["tap.hotkey_to_command_ms"]["median"], 2.0)
        expect("analysis: least consumed share (20 of 25 drag samples)",
               metrics["tap.consumed_share"]["median"], 0.8)
        expect("analysis: consumed shape", shapes["tap.consumed"]["modifier_drag"],
               ["LeftMouseDown", "LeftMouseDragged", "LeftMouseUp"])
        expect("analysis: nothing consumed while keys passed", shapes["tap.consumed"]["keys_passed"], [])
        ops = [{"t0": 20000.0, "cli_ms": 6.0}, {"t0": 21500.0, "cli_ms": 7.0}]
        res = analyse_arrange(ops, G, ring)
        expect("analysis: arrange dispatch/span/total ms", (median(res["dispatch"]), median(res["span"]),
                                                          median(res["total"])), (1, 0, 9))
        expect("analysis: per-window AX answer ms", sorted(set(res["ack"])), [2])
        expect("analysis: writes per toggle", res["writes"], [4, 4])
        metrics = {}
        analyse_switches([{"t0": 29999.0, "t1": 30005.0, "cli_ms": 6.0, "rc": 0, "target": 5,
                           "seen_ms": 9.0, "total_ms": 15.0}], G, ring, metrics, extra)
        expect("analysis: switch command to SpaceStateChanged ms", metrics["switch.ring_ms"]["median"], 12.0)
        metrics = {}
        analyse_appear([{"pid": 77, "idx": 9, "wsid": 901, "t_open": 40000.0, "tiled_seen_ms": 180.0}],
                       ring, metrics, extra)
        # Read through the tie, which carries the tap's own delivery time
        # (1 ms here, under one in the guest), the wall-clock figure is short
        # by that much; the in-ring ones are exact.
        expect("analysis: appearance ws/created/open to first write ms",
               (metrics["appear.ws_to_write_ms"]["median"], metrics["appear.created_to_write_ms"]["median"],
                metrics["appear.open_to_write_ms"]["median"]), (50.0, 30.0, 149.0))
        expect("analysis: ring memory before and after the toggles",
               ring.mem_at(19000 + off) < ring.mem_at(23000 + off), True)
    finally:
        os.remove(path)


def selftest():
    """Proves --check can fail: the bands are rebuilt from synthetic sittings
    of known noise and from the committed baseline, and runs moved outside
    them must come back as the finding they are -- slower as a regression,
    faster and changed for review, a different guest as not compared -- while
    the baseline's own runs come back clean. Nothing here touches the guest."""
    import copy
    failures = []

    def expect(label, got, want):
        ok = got == want
        print(f"  {'ok  ' if ok else 'FAIL'} {label}: got {got}, want {want}")
        if not ok:
            failures.append(label)

    print("flight-recorder analysis on a synthetic dump")
    try:
        selftest_analysis(expect)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        expect("the synthetic analysis ran", f"{type(exc).__name__}: {exc}", "no exception")

    def fake_run(part, med, rnd, sd, file, n=60):
        samples = [rnd.gauss(med, sd) for _ in range(n)]
        return {"part": part, "_file": file, "error": None, "quick": False, "restore_ok": True,
                "conditions": {"load1": {"median": 1.5}, "calib_ms": [140.0, 142.0],
                               "displays": ["1 2147x1168@0,0 main=1"], "test_windows": 4,
                               "foreign_windows": 0},
                "metrics": {"switch.cli_ms": {"unit": "ms", "chunks": [samples]}},
                "shapes": {"tap.consumed": {"hotkey": ["KeyDown"]}}}

    print("synthetic sittings: switch.cli_ms ~ N(40 ms, 4 ms), three sittings")
    rnd = random.Random(1)
    runs = [fake_run("rest", 40.0 + rnd.gauss(0, 1.0), rnd, 4.0, f"s{i}.json") for i in range(3)]
    bands = compute_bands(runs, "synthetic")
    b = bands["metrics"]["switch.cli_ms"]
    print(f"  band {b['lo']:.1f}..{b['hi']:.1f} ms, set by {b['set_by']}")
    expect("the band holds the true centre", b["lo"] < 40.0 < b["hi"], True)
    for r in runs:
        expect(f"sitting {r['_file']} judged against its own band", judge(r, bands), [])
    slow = fake_run("rest", b["hi"] * 1.3, rnd, 4.0, "slow.json")
    expect("30% past the top of the band", [f[0] for f in judge(slow, bands)], ["slower"])
    expect("exit status for a regression", report(slow, bands), 1)
    fast = fake_run("rest", b["lo"] * 0.7, rnd, 4.0, "fast.json")
    expect("30% under the bottom of the band", [f[0] for f in judge(fast, bands)], ["faster"])
    expect("exit status for review only", report(fast, bands), 0)
    inside = fake_run("rest", 40.0, rnd, 4.0, "inside.json")
    expect("a fresh same-build run", [f[0] for f in judge(inside, bands)], [])
    changed = copy.deepcopy(inside)
    changed["shapes"]["tap.consumed"]["hotkey"] = []
    expect("the tap stopped consuming the hotkey", [f[0] for f in judge(changed, bands)], ["changed"])
    gone = copy.deepcopy(inside)
    del gone["metrics"]["switch.cli_ms"]
    expect("a metric the run lost", [f[0] for f in judge(gone, bands)], ["missing"])
    loaded = copy.deepcopy(inside)
    loaded["conditions"]["load1"]["median"] = 4.5
    expect("a guest at load 4.5 against 1.5 is refused", report(loaded, bands), 2)
    host = copy.deepcopy(inside)
    host["conditions"]["calib_ms"] = [230.0, 236.0]
    expect("a host slowed by 60% is refused", report(host, bands), 2)
    other = copy.deepcopy(inside)
    other["conditions"]["displays"] = ["1 1216x1168@0,0 main=1"]
    expect("a different display set is refused", report(other, bands), 2)
    one = compute_bands(runs[:1], "synthetic")
    expect("one sitting is not a baseline", report(inside, one), 2)

    try:
        real, path = newest_bands()
    except RuntimeError as exc:
        print(f"\nno committed baseline to test against ({exc}); synthetic cases only")
        real = None
    if real:
        print(f"\ncommitted baseline {path}")
        banded = {f for files in real["runs"].values() for f in files}
        runs = [r for r in load_runs(real["version"]) if r["_file"] in banded]
        for name in sorted({f for fs in (real.get("excluded") or {}).values() for f in fs}):
            print(f"  (sitting {name} is excluded from the bands: other conditions)")
        for r in runs:
            expect(f"baseline run {r['_file']} against its own bands",
                   [f[0] for f in judge(r, real)], [])
        for part in PARTS:
            base = next((r for r in runs if r["part"] == part), None)
            if not base:
                continue
            judged = [n for n, b in real["metrics"].items() if b["part"] == part and b["judged"]
                      and n in base["metrics"] and pooled(base["metrics"][n])]
            for name in judged:
                b = real["metrics"][name]
                med = median(pooled(base["metrics"][name]))
                for direction in ("slower", "faster"):
                    up = (direction == "slower") == (b["better"] == "lower")
                    target = b["hi"] + max(b["half"], 1e-6) if up else b["lo"] - max(b["half"], 1e-6)
                    if not up and target <= 0:
                        continue
                    moved = copy.deepcopy(base)
                    m = moved["metrics"][name]
                    shift = target - med
                    m["chunks"] = [[x + shift for x in c] for c in m["chunks"]]
                    kinds = [f[0] for f in judge(moved, real) if f[1] == name]
                    expect(f"{part} {name} moved {direction} past its band", kinds, [direction])
        # The fault injected for real in the guest: every saved window the
        # bands can judge must come back slower on the idle CPU and the IPC it
        # added, and there must be at least one such window.
        judged = 0
        for res in saved_faults(real["version"]):
            ok, lines = judge_fault(res, real)
            if ok is None:
                print(f"  (injected fault {res['_file']} not comparable: {lines[-1]})")
                continue
            judged += 1
            expect(f"injected fault {res['_file']} caught against the real bands", ok, True)
        expect("at least one injected fault judged against the real bands", judged > 0, True)
    print(f"\nselftest: {'FAILED ' + str(len(failures)) if failures else 'all cases as expected'}")
    return 1 if failures else 0

LIVE_WANT = ("idle.cpu_pct", "idle.mach_msgs_per_s")


def judge_fault(res, bands):
    """An injected-fault window judged against the bands: (caught?, lines).
    Only the metrics the window measured count; the rest of the part was not
    in it."""
    lines = [f"injected {res['extra'].get('injected_queries')} queries over a "
             f"{fmt(res['metrics'].get('idle.cpu_pct', {}).get('n'))} s idle window"]
    why = comparable(res, bands)
    if why:
        return None, lines + ["NOT COMPARED: " + "; ".join(why)]
    findings = [f for f in judge(res, bands) if f[1] in res["metrics"]]
    lines += [f"  {kind:8} {text}" for kind, name, text in findings]
    caught = {name for kind, name, _ in findings if kind == "slower"}
    ok = set(LIVE_WANT) <= caught
    lines.append(f"{'caught' if ok else 'MISSED'} {sorted(set(LIVE_WANT) & caught)} of {list(LIVE_WANT)}")
    return ok, lines


def saved_faults(version):
    d = os.path.join(version_dir(version), "selftest")
    out = []
    for name in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if name.endswith(".json"):
            with open(os.path.join(d, name)) as fh:
                r = derive(json.load(fh))
            r["_file"] = name
            out.append(r)
    return out


def selftest_live():
    """The fault injected for real: an idle window measured while rift is
    queried twenty times a second, judged against the committed idle bands.
    The harness passes only by reporting the extra CPU and IPC as a
    regression. Every `--baseline` run carries one such window; this judges
    the saved ones, or measures one when there are none."""
    bands, path = newest_bands()
    faults = saved_faults(bands["version"])
    if not faults:
        results, rc = guest_run(["rest"], "selftest", extra=["--only", "idle", "--with-fault"])
        faults = [r for r in results if r.get("injected")]
    status = 0
    for res in faults:
        ok, lines = judge_fault(res, bands)
        print(f"\n{res.get('_file', res.get('guest_path'))}:")
        for line in lines:
            print(f"  {line}")
        status = max(status, 2 if ok is None else (0 if ok else 1))
    print(f"\nselftest-live: {'every injected fault caught' if status == 0 else 'FAILED'}")
    return status


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--baseline", action="store_true", help="measure and add to baseline/<version>/ (host)")
    ap.add_argument("--check", action="store_true", help="measure and judge against the newest baseline (host)")
    ap.add_argument("--selftest", action="store_true", help="prove a number outside its band fails (offline)")
    ap.add_argument("--bands", action="store_true", help="recompute and print the bands (host)")
    ap.add_argument("--judge", nargs="+", metavar="FILE", help="judge saved result files (host)")
    ap.add_argument("--pull", metavar="GUEST_PATH", help="fetch a result the guest wrote (host)")
    ap.add_argument("--part", action="append", choices=PARTS, help="which part(s); default both")
    ap.add_argument("--against", metavar="VERSION", help="judge against this baseline instead of the newest")
    ap.add_argument("--measure", help=argparse.SUPPRESS)
    ap.add_argument("--mode", default="check", help=argparse.SUPPRESS)
    ap.add_argument("--quick", action="store_true", help="short durations, for debugging the harness")
    ap.add_argument("--only", help="comma-separated phases (rest: idle,tap,arrange,appear,switch; "
                                   "load: loop,churn,restart), for debugging")
    ap.add_argument("--inject", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--with-fault", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--selftest-live", action="store_true",
                    help="inject a fault in the guest and prove --check catches it")
    args = ap.parse_args()

    if args.measure or not on_host():
        # In the guest. `--baseline` or `--check` given straight to vm-exec
        # lands here too; judging needs the committed baselines, so it happens
        # on the host (`--pull` the path printed at the end).
        parts = args.measure.split(",") if args.measure else (args.part or list(PARTS))
        mode = args.mode if args.measure else ("baseline" if args.baseline else "check")
        only = [p for p in (args.only or "").split(",") if p] or None
        return measure(parts, mode, args.quick, only, args.inject, args.with_fault)

    if args.selftest:
        return selftest()
    if args.selftest_live:
        return selftest_live()
    if args.bands:
        bands, path = newest_bands(args.against)
        bands, path = write_bands(bands["version"])
        print_bands(bands)
        return 0
    if args.judge:
        bands, bpath = newest_bands(args.against)
        status = 0
        for f in args.judge:
            with open(f) as fh:
                status = max(status, report(derive(json.load(fh)), bands, bpath))
        return status
    if args.pull:
        res = fetch(args.pull)
        print_result(res)
        if args.baseline:
            print(f"saved {save_run(res)}")
            bands, path = write_bands(res["rift_version"])
            print_bands(bands)
            return 0
        bands, bpath = newest_bands(args.against)
        return report(res, bands, bpath)
    if args.baseline or args.check:
        # Both parts in one locked run by default (one setup, seven and a half
        # to nine minutes); `--part` for one.
        parts = args.part or list(PARTS)
        extra = ["--with-fault"] if args.baseline and "rest" in parts else []
        results, rc = guest_run(parts, "baseline" if args.baseline else "check", args.quick, extra)
        status = 0
        if args.baseline:
            for res in results:
                if res.get("quick"):
                    print("(a --quick run is kept for reading, never used for a band)")
                print(f"saved {save_run(res)}")
                if not res.get("injected"):
                    status = max(status, 0 if usable(res) else 2)
            bands, path = write_bands(results[0]["rift_version"])
            print_bands(bands)
            if (bands["conditions"].get("rest") or {}).get("sittings", 0) >= MIN_SITTINGS:
                print("\nthe live selftest, on every injected-fault window saved so far:")
                for res in saved_faults(bands["version"]):
                    ok, lines = judge_fault(res, bands)
                    print(f"  {res['_file']}: " + " / ".join(lines[1:]))
            return status
        bands, bpath = newest_bands(args.against)
        for res in results:
            status = max(status, report(res, bands, bpath))
        return status
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
