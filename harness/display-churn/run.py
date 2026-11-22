#!/usr/bin/env python3
"""
display-churn: the VM display battery, with the record scenarios it lacked,
observed through rift's flight recorder. Runs INSIDE the guest.

  run.py list                         every scenario; this harness's are marked +
  run.py run [--mode M] <name>... | --new
                                      chaos.py's `run` over them, observed, in the
                                      config's displaced_windows mode or M; a name
                                      `scenario!fault` runs it with that fault injected
                                      (it must FAIL), beside the plain runs
  run.py matrix <name>... | --new | --focus | --all
                                      chaos.py's `matrix`: once per displaced_windows mode;
                                      --focus is the record's own battery scenarios plus
                                      this harness's
  run.py selftest <name>... | --new   each with its faults injected; passes only if every
                                      one of them FAILS
  run.py explore                      one plug/unplug cycle with every reading printed

From the host, one locked run at a time (docs/vm-harness.md):

  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/display-churn \\
      harness/display-churn/run.py run edit-while-away

The scenarios are registered into chaos.py's own SCENARIOS and run by
chaos.py's own `main()`, so the existing battery and these additions share one
reset, one baseline and one matrix. What this adds around each scenario, old
or new, is the observer: once it has run, the flight recorder is dumped and
the display record's decisions (observe.py) are printed as one `DCOBS` JSON
line, which parity.py reads. For the battery's own scenarios it also judges
the acts each one's catalogue entry names (EXPECT below) and reports that as
a separate `observe` verdict, leaving chaos.py's verdict as chaos.py gives it.

Afterwards it leaves the guest as it found it: a last reset (a fresh rift, the
test windows gathered and tiled), `displaced_windows` and
`restore_display_layouts` as they were, and the probe display attached again
if it was attached at the start.
"""
import datetime
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# In the guest vm-exec puts this script next to chaos.py and the pushed
# directory beside it; on the host it sits in harness/display-churn and
# chaos.py is in scripts/. The harness's own modules go first, so nothing
# another harness pushed next to chaos.py can shadow them.
for path in (os.path.join(HERE, "..", "..", "scripts"), HERE):
    if os.path.exists(os.path.join(path, "chaos.py")) and path not in sys.path:
        sys.path.insert(0, path)
for path in (os.path.join(HERE, "display-churn"), HERE):
    if os.path.exists(os.path.join(path, "scenarios.py")):
        sys.path.insert(0, path)
        break

import chaos  # noqa: E402
import observe  # noqa: E402
import scenarios  # noqa: E402

RESULTS_DIR = f"{chaos.HOME}/rift-harness/display-churn-results"
VDISP_LABEL = "vdisp"

# The acts each battery scenario's catalogue entries name, in `spaces` mode.
# `pass_done:Back` is a pass_done whose stage was Back; `record_arrival` means
# one that was taken, not skipped. A scenario missing from here is judged on
# the mode check alone. These are judged into `observe`, never into chaos.py's
# own verdict: the battery's verdicts stay comparable with every run before
# this harness existed.
EXPECT = {
    # Every scenario's first plug follows the reset's restart, so it is an
    # arrival with no record open, and in `spaces` it is recorded (DC-32;
    # seen in every dump the battery has left, `{"arrived": 1, ...}`).
    "plain-replug": (("record_arrival", "record_members", "record", "settle", "reconcile",
                      "pass_done:Back"), "DC-01 DC-06 DC-31 DC-32"),
    # A one-second blink can fold the departure and the return into one
    # change, which rightly records nothing (DC-54); only the arrival is sure.
    "short-unplug": (("record_arrival",), "DC-32 DC-54"),
    "fast-churn": (("record_arrival", "display_churn_end"), "DC-32 DC-35"),
    "different-monitor": (("record_arrival", "record"), "DC-05 DC-39"),
    "become-main": (("record_arrival", "record"), "DC-32 DC-33 DC-52"),
    "clamshell": (("record_arrival", "record", "settle", "reconcile", "pass_done:Back"),
                  "DC-15 DC-16 DC-52"),
    "churn-during-space-switch": (("record_arrival", "record"), "DC-55"),
    "fullscreen-across-churn": (("record_arrival", "record", "reconcile"), "DC-01"),
    "resolution-churn": (("record_arrival",), "DC-55"),
    "stack-across-churn": (("record_arrival", "record"), "DC-26 DC-13"),
    "stack-swallow": (("record_arrival", "record"), "DC-26"),
    "orientation-portrait": (("record_arrival", "record"), "DC-01"),
    "transient-glitch": (("record_arrival", "record", "reconcile", "pass_done:Back"),
                         "DC-56 DC-44"),
    "commute": (("record_arrival", "record", "record_refresh_survivor", "reconcile"),
                "DC-38 DC-40 DC-41 DC-43"),
    "hot-swap": (("record_arrival", "record"), "DC-39 DC-42"),
    "monitor-moved": (("record_arrival", "record", "reconcile"), "DC-48 DC-55"),
    "rearranged-while-attached": (("record_arrival",), "DC-48 DC-55"),
    "scale-change": (("record_arrival", "record"), "DC-55"),
    "dock-two-monitors": (("record_arrival", "record", "settle", "pass_done:Away", "reconcile",
                           "pass_done:Back"), "DC-37 DC-16 DC-42"),
    "one-of-two-drops": (("record_arrival", "record", "reconcile"), "DC-05 DC-55"),
    "desktop-to-home-monitor": (("record_arrival",), "DC-32 DC-34 DC-41"),
    "desktop-to-office-monitor": (("record_arrival",), "DC-32 DC-34"),
    "native-fullscreen-across-churn": (("record_arrival", "record", "fullscreen_slot"), "DC-01"),
    "straggler-after-return": (("record_arrival", "record", "reconcile", "pass_done:Back"),
                               "DC-29"),
    "long-absence": (("record_arrival", "record", "reconcile", "pass_done:Back"), "DC-17 DC-20"),
    "busy-absence": (("record_arrival", "record_give_up", "record_revived", "reconcile"),
                     "DC-17 DC-18 DC-50"),
}
# Acts that must NOT appear in `spaces` mode: an idle absence must not give up
# (DC-17), and a scenario with no display change takes no record.
FORBID = {
    "long-absence": (("record_give_up",), "DC-17"),
    "fullscreen-roundtrip": (("record", "record_members"), "no display change"),
}

# The battery scenarios that exercise the record itself, for a post-merge
# A/B that has to fit in one sitting: with this harness's own (`--focus`),
# about twenty scenarios a mode instead of thirty-seven.
FOCUS = ("plain-replug", "short-unplug", "fast-churn", "different-monitor", "become-main",
         "clamshell", "commute", "hot-swap", "dock-two-monitors", "one-of-two-drops",
         "straggler-after-return", "busy-absence")

RESULTS = []


def sh_quiet(cmd: str, timeout: int = 20) -> str:
    return chaos.sh(cmd, timeout=timeout)


def judge(name, mode, record):
    """The observe verdict: the acts the scenario's entries name are there
    in `spaces`; none of the record's are there in `float` or `tile`."""
    kinds = set(record.get("acts") or {})
    labels = set(record.get("seq") or [])

    def seen(token):
        if ":" in token or token in observe.SEQUENCE:
            return token in labels
        return token in kinds

    missing, refused = [], []
    if mode == "spaces":
        missing = [t for t in EXPECT.get(name, ((), ""))[0] if not seen(t)]
        refused = [t for t in FORBID.get(name, ((), ""))[0] if seen(t)]
    else:
        refused = [k for k in observe.SPACES_ONLY if k in kinds]
    return ("PASS" if not missing and not refused else "FAIL"), missing, refused


def observed(name, fn):
    """`fn` run as chaos.py would run it, then observed. Nothing here may
    change the verdict: the scenario's exception, if any, is re-raised as it
    was, and the observer's own failures are reported and swallowed."""
    def run(base):
        started = time.time()
        mode = scenarios.mode_now()
        verdict, exc = "PASS", None
        try:
            fn(base)
        except chaos.Violation as e:
            verdict, exc = "FAIL", e
        except BaseException as e:   # noqa: BLE001 -- re-raised below, unchanged
            verdict, exc = "ERROR", e
        record = {
            "scenario": name, "mode": mode, "verdict": verdict,
            "detail": (f"{type(exc).__name__}: {exc}" if verdict == "ERROR" else str(exc or ""))[:2000],
            "secs": round(time.time() - started, 1),
            "new": name.split("!")[0] in scenarios.NEW,
            # The fault a selftest variant injected, whatever its kind: by the
            # time this is written the variant has taken it out again.
            "faults": sorted(set(scenarios.FAULTS) | set(getattr(fn, "fault_names", ()))),
            "covers": list(getattr(fn, "covers", ())),
        }
        # A scenario that took rift down measured nothing after that point,
        # and the cells after it start on whatever the restart left.
        record["rift_alive"] = bool(chaos.sh("pgrep -x rift"))
        if not record["rift_alive"]:
            print("    RIFT IS NOT RUNNING after this scenario: it crashed or was stopped "
                  "(read /tmp/rift.err); this cell measured nothing", flush=True)
        try:
            dump = observe.Dump(outs=True)
            record.update(observe.summarise(dump, started))
            obs, missing, refused = judge(name, mode, record)
            record.update({"observe": obs, "expect_missing": missing, "expect_refused": refused})
            if verdict != "PASS" and dump.ok:
                # Kept per mode as well as per scenario: chaos.py's matrix
                # keeps no trace of a failure at all, and its `run` names the
                # file after the scenario only.
                os.makedirs(chaos.TRACES, exist_ok=True)
                shutil.copy(observe.DUMP, f"{chaos.TRACES}/{mode}-{name}.trace")
                record["trace"] = f"{chaos.TRACES}/{mode}-{name}.trace"
        except Exception as oe:      # noqa: BLE001 -- the verdict is not ours to change
            record["observer_error"] = f"{type(oe).__name__}: {oe}"
        RESULTS.append(record)
        print("DCOBS " + json.dumps(record, sort_keys=True), flush=True)
        if record.get("observe") == "FAIL":
            print(f"    observe FAIL: missing {record['expect_missing']} refused "
                  f"{record['expect_refused']} ({EXPECT.get(name, ((), ''))[1] or 'mode check'})",
                  flush=True)
        if exc is not None:
            raise exc
    for attr in ("doc", "covers", "faults"):
        setattr(run, attr, getattr(fn, attr, "" if attr == "doc" else ()))
    run.observed = True
    return run


def install_observer() -> None:
    for name, fn in list(chaos.SCENARIOS.items()):
        if not getattr(fn, "observed", False):
            chaos.SCENARIOS[name] = observed(name, fn)


# ------------------------------------------------------------- guest state

def config_value(key: str):
    try:
        with open(chaos.CONFIG) as fh:
            for line in fh:
                if line.split("=", 1)[0].strip() == key and not line.lstrip().startswith("#"):
                    return line.split("=", 1)[1].split("#")[0].strip()
    except OSError:
        pass
    return None


def read_config() -> str:
    with open(chaos.CONFIG) as fh:
        return fh.read()


def write_config(text: str) -> None:
    """Write the config back only if it differs: every write is a hot
    reload, and a reload is an event rift reacts to."""
    if read_config() != text:
        with open(chaos.CONFIG, "w") as fh:
            fh.write(text)
        time.sleep(3)             # hot_reload watches the directory


def set_config_value(key: str, value: str) -> None:
    """`key = value` in the top-level [settings] table, replacing any value
    there, as chaos.set_displaced_windows does for its own key."""
    lines = read_config().splitlines(True)
    out, placed, section = [], False, None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped
        if section == "[settings]" and not stripped.startswith("#") \
                and stripped.split("=", 1)[0].strip() == key:
            if not placed:
                out.append(f"{key} = {value}\n")
                placed = True
            continue
        out.append(line)
    if not placed:
        at = next((i for i, line in enumerate(out) if line.strip() == "[settings]"), None)
        if at is None:
            out.insert(0, f"[settings]\n{key} = {value}\n")
        else:
            out.insert(at + 1, f"{key} = {value}\n")
    write_config("".join(out))


def probe_job_running() -> bool:
    out = sh_quiet(f"launchctl print gui/{chaos.UID}/{VDISP_LABEL} 2>/dev/null | "
                   "grep -m1 -E '^\\s*state = '")
    return "running" in out and "not running" not in out


def save_guest() -> dict:
    state = {
        "probe": probe_job_running(),
        "plist": None,
        # The whole file, so whatever the run changed -- the matrix's mode,
        # a fault's `restore_display_layouts` -- goes back exactly, comments
        # and all.
        "config": read_config(),
        # Which desktop each display shows, by display uuid: part of what
        # the next harness finds (the guest's laptop is sometimes left on an
        # empty desktop of another harness's on purpose).
        "shown": {d.get("uuid"): d.get("space") for d in chaos.rift("displays") or []},
    }
    try:
        with open(chaos.VDISP_PLIST) as fh:
            state["plist"] = fh.read()
    except OSError:
        pass
    return state


def restore_guest(state: dict) -> None:
    """Undo what the run changed, after every verdict is in."""
    print("\n--- leaving the guest as found ---", flush=True)
    try:
        chaos.detach_all_monitors()
        chaos.unplug(quiet=True)
        chaos.settle(2)
        print(f"    (reset: {chaos.reset_between_scenarios()})", flush=True)
    except Exception as exc:          # noqa: BLE001
        print(f"    could not reset: {type(exc).__name__}: {exc}", flush=True)
    if read_config() != state["config"]:
        write_config(state["config"])
        print(f"    config put back as it was (displaced_windows = "
              f"{chaos.current_displaced_mode()}, restore_display_layouts = "
              f"{config_value('restore_display_layouts')})", flush=True)
    if state["probe"]:
        if state["plist"]:
            with open(chaos.VDISP_PLIST, "w") as fh:
                fh.write(state["plist"])
        chaos.sh(f"launchctl bootstrap gui/{chaos.UID} {chaos.VDISP_PLIST} 2>/dev/null; true")
        back = chaos.wait_for_displays(2 + len(chaos.EXTRA_MONITORS))
        chaos.settle(2)
        print(f"    probe display attached again, as it was at the start: "
              f"{'yes' if back else 'NO -- it did not come back'}", flush=True)
    for uuid, space in (state.get("shown") or {}).items():
        now = next((d for d in chaos.rift("displays") or [] if d.get("uuid") == uuid), None)
        if now is None or space is None or now.get("space") == space \
                or space not in (now.get("space_ids") or []):
            continue
        shown = chaos.show_desktop(space)
        print(f"    display {uuid[:8]} shown desktop {space} again: "
              f"{'yes' if shown else 'NO'}", flush=True)
    print(f"    displays: {' | '.join(chaos.sh(f'{chaos.DTOOL} list').splitlines())}", flush=True)


# ------------------------------------------------------------------ output

def header(command: str, names: list) -> dict:
    info = {
        "harness": "display-churn",
        "command": command,
        "scenarios": names,
        "version": chaos.sh(f"{chaos.BIN}/rift --version").splitlines()[:1],
        "cli": chaos.sh(f"{chaos.CLI} --version").splitlines()[:1],
        "displays": chaos.sh(f"{chaos.DTOOL} list").splitlines(),
        "displaced_windows": chaos.current_displaced_mode(),
        "sa": chaos.sh(f"sudo -n {chaos.BIN}/rift sa status 2>&1 | head -1", timeout=15),
        "started": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "load": chaos.sh("sysctl -n vm.loadavg"),
    }
    info["version"] = info["version"][0] if info["version"] else "?"
    info["cli"] = info["cli"][0] if info["cli"] else "?"
    # Asked, not assumed: a run that starts on a guest with no rift (it
    # crashed under another harness) measures the restart, not the build.
    info["rift_running"] = bool(chaos.sh("pgrep -x rift"))
    info["rift_answering"] = bool(chaos.rift("displays"))
    if not (info["rift_running"] and info["rift_answering"]):
        print("WARNING: rift is not running or not answering at the start of this run "
              f"(running={info['rift_running']}, answering={info['rift_answering']}); "
              "its results describe a restart, not the build", flush=True)
    # The first lines of every run: what was measured, on what.
    print(f"{info['version']}  (cli {info['cli']})", flush=True)
    print(f"displays: {' | '.join(info['displays'])}", flush=True)
    print(f"scripting addition: {info['sa']}", flush=True)
    print("DCRUN " + json.dumps(info, sort_keys=True), flush=True)
    return info


def footer(info: dict) -> None:
    cells = {}
    for r in RESULTS:
        cells[(r["scenario"], r["mode"])] = r
    print("\n=== display-churn ===")
    print(f"{'scenario':34}{'mode':8}{'chaos':7}{'observe':9}acts")
    for (name, mode), r in cells.items():
        acts = ", ".join(f"{k}x{v}" for k, v in sorted((r.get("acts") or {}).items())
                         if k not in ("display_reconfig", "layout_stale_cache"))
        mark = "+" if r.get("new") else " "
        print(f"{mark}{name:33}{mode:8}{r['verdict']:7}{r.get('observe', '?'):9}{acts[:90]}")
    alive = bool(chaos.sh("pgrep -x rift"))
    if not alive:
        print("RIFT IS NOT RUNNING at the end of this run", flush=True)
    print("DCEND " + json.dumps({"cells": len(cells), "rift_running": alive,
                                 "finished": datetime.datetime.utcnow()
                                 .isoformat(timespec="seconds") + "Z"}), flush=True)
    os.makedirs(RESULTS_DIR, exist_ok=True)
    stamp = datetime.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    path = f"{RESULTS_DIR}/{stamp}-{info['command']}.json"
    with open(path, "w") as fh:
        json.dump({"run": info, "cells": RESULTS}, fh, indent=1, sort_keys=True)
    print(f"results: {path}", flush=True)


# ---------------------------------------------------------------- commands

def resolve(args: list, default_new: bool = False) -> list:
    if "--all" in args:
        return list(chaos.SCENARIOS)
    if "--focus" in args:
        return [n for n in FOCUS if n in chaos.SCENARIOS] + list(scenarios.NEW)
    if "--new" in args or (default_new and not [a for a in args if not a.startswith("-")]):
        return list(scenarios.NEW)
    names = [a for a in args if not a.startswith("-")]
    # `name!fault` is the scenario with that fault injected, registered on
    # the spot, so a scenario and its fault injection can share one locked
    # run (one preamble, one final reset) instead of queueing twice.
    for token in names:
        if "!" in token and token not in chaos.SCENARIOS:
            base, fault = token.split("!", 1)
            fn = chaos.SCENARIOS.get(base)
            if fn is not None and fault in getattr(fn, "faults", ()):
                chaos.SCENARIOS[token] = with_fault(base, fault)
    unknown = [n for n in names if n not in chaos.SCENARIOS]
    if unknown:
        print(f"unknown scenario(s): {', '.join(unknown)}", file=sys.stderr)
        sys.exit(2)
    return names


def drive(command: str, names: list) -> int:
    """chaos.py's own `main()`, over the observed scenarios."""
    saved = sys.argv
    sys.argv = ["chaos.py", command] + names
    try:
        return chaos.main()
    finally:
        sys.argv = saved


def with_fault(name: str, fault: str):
    """A one-off scenario: `name` with `fault` injected for its run only.
    `record-off` is the one fault that is a config change: with
    `restore_display_layouts = false` rift keeps no record at all, which is
    upstream's behaviour and the one the merge could fall back to, so every
    record scenario must fail under it (and DC-04 holds if none of the
    record's acts appear)."""
    fn = chaos.SCENARIOS[name]

    def faulty(base):
        before = read_config()
        if fault == "record-off":
            set_config_value("restore_display_layouts", "false")
        else:
            scenarios.FAULTS.add(fault)
        try:
            fn(base)
        finally:
            scenarios.FAULTS.discard(fault)
            write_config(before)
    faulty.doc = f"{name} with the fault {fault}"
    faulty.covers = getattr(fn, "covers", ())
    faulty.fault_names = (fault,)
    return faulty


def verdicts(names: list) -> int:
    """The run's status: every plain cell passed, chaos.py's verdict and the
    observer's both, and every `name!fault` cell failed, as it must."""
    bad = 0
    faulty = [r for r in RESULTS if r.get("faults")]
    for r in RESULTS:
        if r.get("faults"):
            bad += r["verdict"] != "FAIL"
        else:
            bad += r["verdict"] != "PASS" or r.get("observe") == "FAIL"
    if faulty:
        print("\n=== injected faults: each must make its scenario FAIL ===")
        for r in faulty:
            ok = r["verdict"] == "FAIL"
            why = (r.get("detail") or "").splitlines()[0][:110] if r.get("detail") else ""
            print(f"  {'ok    ' if ok else 'BROKEN'} {r['scenario']:40} {r['verdict']:6} {why}")
    ran = {r["scenario"] for r in RESULTS}
    bad += sum(1 for n in names if n not in ran)
    return 1 if bad else 0


def selftest(names: list) -> int:
    pairs = []
    for name in names:
        for fault in getattr(chaos.SCENARIOS[name], "faults", ()):
            key = f"{name}!{fault}"
            chaos.SCENARIOS[key] = with_fault(name, fault)
            pairs.append((name, fault, key))
    if not pairs:
        print("nothing to selftest: none of these scenarios declares a fault")
        return 2
    install_observer()
    drive("run", [key for _, _, key in pairs])
    verdicts = {r["scenario"]: r for r in RESULTS}
    print("\n=== selftest: every fault must make its scenario FAIL ===")
    broken = 0
    for name, fault, key in pairs:
        r = verdicts.get(key, {})
        ok = r.get("verdict") == "FAIL"
        broken += 0 if ok else 1
        why = (r.get("detail") or "").splitlines()[0][:110] if r else "did not run"
        print(f"  {'ok    ' if ok else 'BROKEN'} {name:26} {fault:24} {r.get('verdict', '-'):6} {why}")
    print(f"\n{len(pairs) - broken} of {len(pairs)} fault(s) caught"
          + ("" if not broken else f"; {broken} scenario(s) passed with their fault in -- "
                                   "they cannot see what they claim to test"))
    return 1 if broken else 0


def explore() -> int:
    """One plug/unplug cycle with Safari on the probe, every reading printed:
    what macOS did with the desktops, and what the record decided. For
    calibrating a scenario, not for judging a build."""
    def show_state(tag):
        ds = chaos.rift("displays") or []
        print(f"  [{tag}]", flush=True)
        for d in ds:
            print(f"    display {d.get('screen_id')} {d.get('uuid', '')[:8]} shows "
                  f"{d.get('space')} of {d.get('space_ids')}", flush=True)
            for sid in d.get("space_ids") or []:
                ws = chaos.rift("windows", "--space-id", str(sid)) or []
                print(f"      desktop {sid}: " + ", ".join(
                    f"{w.get('app_name')}#{w.get('window_server_id')}"
                    f"{'' if chaos.is_tiled(w) else ('(float)' if w.get('is_floating') else '(limbo)')}"
                    for w in ws), flush=True)

    def acts_since(t, tag):
        d = observe.Dump(spaces=True)
        story = [(round(ms - d.ms_of(t)), observe.label(k, x), x) for ms, k, x in d.since(t)
                 if k in observe.SEQUENCE or k in ("display_churn_end", "litter_noted",
                                                    "pre_churn", "resize_ignored_relocation")]
        print(f"  acts since {tag}:", flush=True)
        for ms, label, x in story[:40]:
            print(f"    +{ms:6}ms {label} {json.dumps(x)[:160]}", flush=True)
        for line in scenarios.log_since(t, "display_record")[:20]:
            print(f"    log: {line[:300]}", flush=True)

    info = header("explore", [])
    state = save_guest()
    try:
        chaos.unplug(quiet=True)
        chaos.settle(2)
        print(f"    (reset: {chaos.reset_between_scenarios()})", flush=True)
        show_state("start")
        t = time.time()
        probe = scenarios.plug_probe()
        show_state("plugged")
        acts_since(t, "the plug")
        snap = chaos.snapshot("plugged")
        snap, moved = scenarios.send_app("Safari", probe, snap, "Safari on the probe")
        show_state(f"Safari on the probe ({moved})")
        t = time.time()
        chaos.unplug()
        chaos.settle(6)
        show_state("unplugged")
        acts_since(t, "the unplug")
        t = time.time()
        scenarios.plug_probe(settle_s=8)
        show_state("replugged")
        acts_since(t, "the replug")
    finally:
        restore_guest(state)
    _ = info
    return 0


def main() -> int:
    argv = sys.argv[1:]
    cmd = argv[0] if argv else "list"
    rest = argv[1:]
    if cmd == "list":
        for name, fn in chaos.SCENARIOS.items():
            mark = "+" if name in scenarios.NEW else " "
            covers = " ".join(getattr(fn, "covers", ()))
            print(f" {mark}{name:28} {fn.doc}" + (f"  [{covers}]" if covers else ""))
        return 0
    if cmd == "explore":
        return explore()
    if cmd not in ("run", "matrix", "selftest"):
        print(__doc__)
        return 2
    # `--mode float` (or tile, spaces) runs `run` under that
    # displaced_windows mode: one cell of the matrix without the other two.
    mode = None
    if "--mode" in rest:
        at = rest.index("--mode")
        mode = rest[at + 1] if at + 1 < len(rest) else None
        rest = rest[:at] + rest[at + 2:]
        if mode not in ("spaces", "float", "tile") or cmd != "run":
            print("--mode takes spaces, float or tile, and only with `run`", file=sys.stderr)
            return 2
    names = resolve(rest, default_new=(cmd == "selftest"))
    if not names:
        print("name the scenarios, or pass --new or --all", file=sys.stderr)
        return 2
    state = save_guest()
    if mode and chaos.current_displaced_mode().split()[0] != mode:
        chaos.set_displaced_windows(mode)
    info = header(cmd, names)
    status = 0
    try:
        if cmd == "selftest":
            status = selftest(names)
        else:
            install_observer()
            drive(cmd, names)
            status = verdicts(names)
    finally:
        restore_guest(state)
        footer(info)
    return status


if __name__ == "__main__":
    sys.exit(main())
