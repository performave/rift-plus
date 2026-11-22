#!/usr/bin/env python3
"""
scripting-addition: how this build and rift's scripting addition behave together.

The addition (src/osax/, injected into Dock) is fork-only and the upstream
merge cannot change its code, but it changes everything that calls it: space
switching in the reactor, the supervisor that reloads it through run_on_start,
Dock visibility after a teleport. This records how the current build and
addition behave in the VM guest and tells, after the merge, exactly what
changed. Catalogue area SA, plus the SP entries on the teleport verdict and
the space_switch_method fallback (docs/regression-catalogue.md, idea 13).

Host side (needs scripts/vm-exec; every run takes the VM lock, honouring
HX_LOCK_WAIT, default 14400):

  harness/scripting-addition/run.py --baseline     record baseline/<rift --version>/
  harness/scripting-addition/run.py --check        compare with the newest baseline
  harness/scripting-addition/run.py --selftest     plant faults in the baseline; all must be caught
  harness/scripting-addition/run.py --selftest --live
                                                   also: a live run with a wrong expectation must fail
  harness/scripting-addition/run.py --record-last  keep the guest's last result (a direct vm-exec
                                                   run) as baseline/<rift --version>/
      --phases a,b,...       a subset (status sudoers switch special methods
                             forgotten desktop-move dock-visibility recovery,
                             and the opt-in space-crash); with --baseline a
                             subset is merged into the baseline already there
      --space-crash          add the opt-in space-crash cell to the default set:
                             the space_target = focus create/destroy sequence
                             that has crashed Dock (it restarts)
      --no-sudoers-roundtrip leave the sudoers rule file alone
      --against DIR          compare with this baseline instead of the newest

Guest side, what vm-exec runs (the lead's command, verbatim):

  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/scripting-addition \\
      harness/scripting-addition/run.py --baseline|--check [--phases ...]

In the guest the result is written to ~/rift-harness/scripting-addition/last.json
and printed between markers; the host side fetches it, adds the static checks
and keeps it. The guest runs Python 3.9, so nothing here may use newer syntax.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# vm-exec pushes this file to ~/rift-harness/harness/run.py and the directory
# beside it as ~/rift-harness/harness/scripting-addition/.
IN_GUEST = os.path.basename(HERE) == "harness" and os.path.isdir(os.path.join(HERE, "scripting-addition"))
PKG = os.path.join(HERE, "scripting-addition") if IN_GUEST else HERE
sys.path.insert(0, PKG)

import sa_judge  # noqa: E402

BEGIN = "===SA-HARNESS-RESULT-BEGIN==="
END = "===SA-HARNESS-RESULT-END==="
PHASES = ["status", "sudoers", "switch", "special", "methods", "forgotten", "desktop-move",
          "dock-visibility", "recovery"]
# Opt-in: each may restart the shared guest's Dock. Named in --phases, or
# added to the default set with --space-crash.
OPTIONAL = ["space-crash"]
# Which keys of a recording each phase owns, for merging a subset run into a
# baseline.
PHASE_KEYS = {"status": ["status", "dock_log"], "sudoers": ["sudoers"], "switch": ["switch"],
              "special": ["special"], "methods": ["methods"], "forgotten": ["forgotten"],
              "desktop-move": ["desktop_move", "occupants"], "dock-visibility": ["dock_visibility"],
              "recovery": ["recovery"], "space-crash": ["space_crash"]}
GUEST_WORK = "rift-harness/scripting-addition"


def newest_baseline(root):
    """The baseline recorded last, by the time inside it, not the name."""
    best, when = None, ""
    if not os.path.isdir(root):
        return None
    for name in os.listdir(root):
        path = os.path.join(root, name, "result.json")
        try:
            with open(path) as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if rec.get("recorded_at", "") >= when:
            best, when = path, rec.get("recorded_at", "")
    return best


def print_verdicts(verdicts):
    passed = failed = skipped = notes = 0
    known = 0
    for v in verdicts:
        if v["ok"] is None:
            tag, skipped = "SKIP", skipped + 1
        elif v["ok"]:
            tag, passed = "pass", passed + 1
        elif v.get("known"):
            tag, known = "KNOWN", known + 1
        elif v["guard"]:
            tag, failed = "FAIL", failed + 1
        else:
            tag, notes = "note", notes + 1
        detail = (" -- " + v["detail"]) if v["detail"] and (v["ok"] is not True) else ""
        print("  %s %-11s %s%s" % (tag, v["id"], v["check"], detail))
    print("  %d passed, %d failed, %d known failures, %d not measured, %d notes" % (
        passed, failed, known, skipped, notes))
    return failed


def print_findings(findings):
    order = {"incomparable": 0, "regression": 1, "review": 2, "info": 3}
    for f in sorted(findings, key=lambda f: order.get(f["severity"], 9)):
        print("  %-12s %-12s %s" % (f["severity"].upper(), f["where"], f["what"]))
    counts = {}
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    print("  findings: %s" % (", ".join("%d %s" % (n, k) for k, n in sorted(counts.items())) or "none"))
    return counts


# ================================================================== guest

def guest_main(args):
    import sa_guest as g
    import desktop_move
    expect = sa_judge.load_expect()
    if args.expect_wrong:
        sa_judge.plant_wrong_expectation(expect)
    run_id = "%s-%d" % (time.strftime("%Y%m%dT%H%M%S"), os.getpid())
    ctx = g.Ctx(expect, run_id)
    started = time.monotonic()
    ctx.result["recorded_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    phases = args.phases.split(",") if args.phases else list(PHASES)
    if args.space_crash and "space-crash" not in phases:
        phases.append("space-crash")
    unknown = [p for p in phases if p not in PHASES + OPTIONAL]
    if unknown:
        print("unknown phase(s): %s; known: %s" % (unknown, PHASES + OPTIONAL))
        return 2
    print("scripting-addition harness, run %s" % run_id, flush=True)
    leftovers = g.recover_leftovers(ctx)
    for note in leftovers:
        print("  leftover: " + note)
    ctx.result["leftovers"] = leftovers
    problems = g.phase_preflight(ctx)
    pf = ctx.preflight
    print("  %s on macOS %s (%s), displays %s" % (pf["rift_version"], pf["macos"]["version"],
                                                 pf["macos"]["build"], pf["display_signature"]), flush=True)
    print("  desktops %s; space_switch_method %s; run_on_start %s" % (
        [(d["spaces"], d["current"]) for d in pf["layout"]], pf["config"]["space_switch_method"],
        pf["config"]["run_on_start"]), flush=True)
    context = ctx.result.get("context") or {}
    dock = context.get("dock") or {}
    print("  visible frames %s" % json.dumps(context.get("visible_frames")), flush=True)
    print("  Dock on %s (%s), %s" % (dock.get("display"), dock.get("display_bounds"),
                                    json.dumps(dock.get("prefs"))), flush=True)
    code = 0
    try:
        if problems:
            for p in problems:
                print("  cannot measure: " + p)
            ctx.result["preconditions"] = problems
            code = 2
        elif not g.phase_canary(ctx, sa_judge.judge):
            print("  the judge passed a reading with a wrong expectation planted in it: refusing to run")
            code = 2
        else:
            table = {
                "status": (g.phase_status,),
                "sudoers": (g.phase_sudoers, not args.no_sudoers_roundtrip),
                "switch": (g.phase_switch,),
                "special": (g.phase_special,),
                "methods": (g.phase_methods,),
                "forgotten": (g.phase_forgotten,),
                "desktop-move": (desktop_move.run_phase,),
                "dock-visibility": (g.phase_dock_visibility,),
                "recovery": (g.phase_recovery,),
                "space-crash": (g.phase_space_crash,),
            }
            for name in phases:
                fn = table[name]
                g.run_phase(ctx, name, fn[0], *fn[1:])
    finally:
        print("\n  == restore", flush=True)
        restored = g.restore(ctx)
        for step in ctx.result["restore"]["steps"]:
            print("  " + step)
        for problem in ctx.result["restore"]["problems"]:
            print("  NOT RESTORED: " + problem)
    ctx.result["duration_s"] = round(time.monotonic() - started, 1)
    ctx.result["phases_requested"] = phases
    ctx.result["verdicts"] = sa_judge.judge(ctx.result, expect)
    print("\n  == verdicts (%.0fs)" % ctx.result["duration_s"])
    failed = print_verdicts(ctx.result["verdicts"])
    for name, tb in ctx.result["phases_failed"].items():
        print("  phase %s raised: %s" % (name, tb.strip().splitlines()[-1]))
    os.makedirs(g.WORK, exist_ok=True)
    with open(os.path.join(g.WORK, "last.json"), "w") as fh:
        json.dump(ctx.result, fh, indent=1, sort_keys=True)
    if args.check:
        base = args.against or newest_baseline(os.path.join(PKG, "baseline"))
        if base:
            with open(base) as fh:
                baseline = json.load(fh)
            print("\n  == compared with %s" % os.path.relpath(base, PKG))
            counts = print_findings(sa_judge.compare(baseline, ctx.result, expect))
            if counts.get("regression"):
                code = max(code, 1)
            if counts.get("incomparable"):
                code = max(code, 2)
        else:
            print("  no baseline to compare with")
    print(BEGIN)
    print(json.dumps({"run_id": run_id, "path": os.path.join(g.WORK, "last.json")}))
    print(END, flush=True)
    if not restored:
        return 3
    if failed or ctx.result["phases_failed"]:
        code = max(code, 1)
    return code


# =================================================================== host

def repo_root():
    return os.path.dirname(os.path.dirname(HERE))


def static_checks():
    """What the source says, checked on the host: OSAX_VERSION written twice
    and kept in step by hand (SA-02), and which macOS majors the payload's
    version gate admits on arm64 (SA-11)."""
    root = repo_root()
    out = {}

    def grab(path, pattern):
        try:
            with open(os.path.join(root, path)) as fh:
                m = re.search(pattern, fh.read())
            return m.group(1) if m else None
        except OSError:
            return None

    out["osax_version_common_h"] = grab("src/osax/common.h", r'#define\s+OSAX_VERSION\s+"([^"]+)"')
    out["osax_version_osax_rs"] = grab("src/sys/osax.rs", r'pub const OSAX_VERSION: &str = "([^"]+)"')
    try:
        with open(os.path.join(root, "src/osax/payload.m")) as fh:
            text = fh.read()
        gate = text.split("static bool verify_os_version", 1)[1].split("#elif __arm64__", 1)[1].split("#endif", 1)[0]
        out["payload_gate_arm64"] = sorted({int(x) for x in re.findall(r"majorVersion == (\d+)", gate)})
    except (OSError, IndexError):
        out["payload_gate_arm64"] = None
    code, head, _ = run_host(["git", "-C", root, "rev-parse", "--short", "HEAD"])
    out["checkout"] = head.strip() if code == 0 else None
    return out


def run_host(args, **kw):
    proc = subprocess.run(args, capture_output=True, text=True, **kw)
    return proc.returncode, proc.stdout, proc.stderr


def ssh_opts():
    home = os.path.expanduser("~")
    return ["-i", home + "/.ssh/id_rift_vm", "-o", "IdentitiesOnly=yes",
            "-o", "UserKnownHostsFile=" + home + "/.ssh/known_hosts_rift_vm",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


def guest_host():
    return "%s@%s" % (os.environ.get("RIFT_VM_USER", "vm"), os.environ.get("RIFT_VM_IP", "192.168.64.6"))


def run_in_guest(guest_args, log_path):
    """vm-exec this file with the directory pushed beside it, streaming its
    output, and return (exit status, run id)."""
    root = repo_root()
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env.setdefault("HX_TIMEOUT", "1500")
    # vm-exec from a private copy, with vm-ssh beside it and RIFT_REPO naming
    # the checkout: bash reads a script as it runs, and an edit to
    # scripts/vm-exec while a job waits in its queue made the waiting bash
    # read the middle of the new file and die after hours in line.
    import shutil
    import tempfile
    private = tempfile.mkdtemp(prefix="sa-vm-exec-", dir=scratch())
    for name in ("vm-exec", "vm-ssh"):
        shutil.copy2(os.path.join(root, "scripts", name), os.path.join(private, name))
    env["RIFT_REPO"] = root
    cmd = [os.path.join(private, "vm-exec"), "--push", "harness/scripting-addition",
           "harness/scripting-addition/run.py"] + guest_args
    print("$ HX_LOCK_WAIT=%s %s" % (env["HX_LOCK_WAIT"], " ".join(cmd[0:1] + [c for c in cmd[1:]])), flush=True)
    run_id = None
    grab = False
    notes = []
    with open(log_path, "w") as log:
        proc = subprocess.Popen(cmd, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            log.write(line)
            if line.strip() == BEGIN:
                grab = True
                continue
            if line.strip() == END:
                grab = False
                continue
            if grab:
                try:
                    run_id = json.loads(line).get("run_id")
                except ValueError:
                    pass
                continue
            m = re.match(r"scripting-addition harness, run (\S+)", line.strip())
            if m and run_id is None:
                run_id = m.group(1)
            if line.startswith("vm-exec: rift"):
                notes.append(line.strip())
            sys.stdout.write(line)
            sys.stdout.flush()
        code = proc.wait()
    return code, run_id, notes


def fetch_result(dest):
    code, _, err = run_host(["scp", "-q"] + ssh_opts() + ["%s:%s/last.json" % (guest_host(), GUEST_WORK), dest])
    if code != 0:
        print("could not fetch the guest's result: %s" % err.strip())
        return None
    with open(dest) as fh:
        return json.load(fh)


def scratch():
    path = os.environ.get("SA_HARNESS_TMP") or os.path.join("/tmp", "sa-harness-%d" % os.getuid())
    os.makedirs(path, exist_ok=True)
    return path


def host_run(args, mode):
    expect = sa_judge.load_expect()
    if args.expect_wrong:
        sa_judge.plant_wrong_expectation(expect)
    static = static_checks()
    print("static: OSAX_VERSION common.h %s, osax.rs %s; payload gate admits macOS %s; checkout %s" % (
        static["osax_version_common_h"], static["osax_version_osax_rs"], static["payload_gate_arm64"],
        static["checkout"]))
    guest_args = ["--" + mode]
    if args.phases:
        guest_args += ["--phases", args.phases]
    if getattr(args, "space_crash", False):
        guest_args.append("--space-crash")
    if args.no_sudoers_roundtrip:
        guest_args.append("--no-sudoers-roundtrip")
    if args.expect_wrong:
        guest_args.append("--expect-wrong")
    tmp = scratch()
    notes = []
    if mode == "record-last":
        # A run someone started with vm-exec directly: take its result as it
        # stands, with the exit status it would have had.
        code, run_id = 0, None
        result = fetch_result(os.path.join(tmp, "last.json"))
        if result is None:
            return 2
        restore_ok = (result.get("restore") or {}).get("ok", False)
        code = 0 if restore_ok else 3
        mode = "baseline"
    else:
        code, run_id, notes = run_in_guest(guest_args, os.path.join(tmp, "guest.log"))
        result = fetch_result(os.path.join(tmp, "last.json"))
        if result is None or run_id is None or result.get("run_id") != run_id:
            print("the guest's result is missing or from another run (wanted %s); guest exit %s" % (run_id, code))
            return 2
    result["vm_exec"] = notes
    major = (result.get("macos") or {}).get("version", "").split(".")[0]
    static["guest_macos_major"] = int(major) if major.isdigit() else None
    result["static"] = static
    result["verdicts"] = sa_judge.judge(result, expect)
    print("\n== verdicts, with the static checks")
    failed = print_verdicts(result["verdicts"])
    status = 0
    died = [n for n in result.get("vm_exec") or [] if "NOT running after this run" in n]
    if died:
        # vm-exec found no rift once the job ended: this run crashed it or
        # measured a guest that lost it, and nothing it recorded is trusted.
        print("rift was not running after this run (%s): a failed run; read /tmp/rift.err in the guest" % died[0])
        result.setdefault("verdicts", []).append({"id": "harness", "check": "rift was still running after the run",
                                                  "ok": False, "guard": True, "detail": died[0]})
        failed += 1
    if code == 3 or not (result.get("restore") or {}).get("ok", False):
        print("the guest run did NOT restore everything it moved; see `restore.problems` above")
        status = 3
    elif code == 2:
        status = 2
    elif failed or result.get("phases_failed"):
        status = 1
    if mode == "baseline" and (died or status in (2, 3) or result.get("phases_failed")):
        print("\nnot recording a baseline from this run: %s" % (
            "rift died" if died else "a phase raised" if result.get("phases_failed") else
            "it could not measure" if status == 2 else "it did not restore"))
        return max(status, 1)
    if mode == "baseline":
        version = result.get("rift_version", "unknown").replace("rift ", "").strip()
        out_dir = os.path.join(HERE, "baseline", version)
        os.makedirs(out_dir, exist_ok=True)
        existing = os.path.join(out_dir, "result.json")
        if args.phases and not os.path.exists(existing):
            print("\nnot recording: a subset (%s) only updates a baseline, and there is none for %s yet; "
                  "record a full one first" % (args.phases, version))
            return max(status, 2)
        if args.phases and os.path.exists(existing):
            # A subset run updates only its own phases in the baseline it was
            # recorded against, which must be of the same build and display set.
            with open(existing) as fh:
                merged = json.load(fh)
            if merged.get("display_signature") != result.get("display_signature"):
                print("not merging into %s: it was recorded on another display set" % existing)
                return max(status, 2)
            ran = [p for p in args.phases.split(",") if p in PHASE_KEYS]
            for phase in ran:
                for key in PHASE_KEYS[phase]:
                    if key in result:
                        merged[key] = result[key]
            merged.setdefault("merged_runs", []).append({"run_id": result.get("run_id"), "phases": ran,
                                                         "recorded_at": result.get("recorded_at")})
            merged["verdicts"] = sa_judge.judge(merged, expect)
            result = merged
            print("merged phases %s into %s" % (ran, os.path.relpath(existing, repo_root())))
        with open(os.path.join(out_dir, "result.json"), "w") as fh:
            json.dump(result, fh, indent=1, sort_keys=True)
            fh.write("\n")
        print("\nrecorded %s" % os.path.relpath(os.path.join(out_dir, "result.json"), repo_root()))
    else:
        base = args.against or newest_baseline(os.path.join(HERE, "baseline"))
        if not base:
            print("no baseline to compare with")
            return max(status, 2)
        with open(base) as fh:
            baseline = json.load(fh)
        print("\n== compared with %s" % os.path.relpath(base, repo_root()))
        counts = print_findings(sa_judge.compare(baseline, result, expect))
        if counts.get("incomparable"):
            status = max(status, 2)
        elif counts.get("regression"):
            status = max(status, 1)
        with open(os.path.join(tmp, "check.json"), "w") as fh:
            json.dump(result, fh, indent=1, sort_keys=True)
        print("this run's result: %s" % os.path.join(tmp, "check.json"))
    return status


def selftest(args):
    """Plant one fault at a time in the newest baseline and require that each
    is caught: as a failed verdict when the recording is judged again, and as
    a finding when it is compared with the untouched baseline."""
    expect = sa_judge.load_expect()
    base_path = args.against or newest_baseline(os.path.join(HERE, "baseline"))
    if not base_path:
        print("selftest needs a baseline; record one with --baseline first")
        return 2
    with open(base_path) as fh:
        base = json.load(fh)
    print("selftest against %s" % os.path.relpath(base_path, repo_root()))
    base["verdicts"] = sa_judge.judge(base, expect)
    problems = []
    clean = [f for f in sa_judge.compare(base, base, expect) if f["severity"] in ("regression", "incomparable")]
    print("  %s the baseline compared with itself: %d regressions" % ("ok  " if not clean else "FAIL", len(clean)))
    if clean:
        problems.append("the baseline is not clean against itself")
    faults = sa_judge.faults(base)
    missed = 0
    for name, rec, needle in faults:
        rec["verdicts"] = sa_judge.judge(rec, expect)
        before = {(v["id"], v["check"]) for v in base["verdicts"] if v["ok"] is False and v["guard"]}
        new_fail = [v for v in rec["verdicts"] if v["ok"] is False and v["guard"]
                    and (v["id"], v["check"]) not in before
                    and (needle in v["check"] or needle in v["detail"] or needle == v["id"])]
        findings = sa_judge.compare(base, rec, expect)
        hits = [f for f in findings if needle in f["what"] or needle == f["where"]]
        severe = [f for f in hits if f["severity"] == "regression"]
        caught = bool(severe) or (bool(new_fail) and bool(hits)) or (needle == "rose" and bool(hits))
        print("  %s %-62s verdicts %d, findings %s" % (
            "ok  " if caught else "MISS", name, len(new_fail), sorted({f["severity"] for f in hits}) or "-"))
        if not caught:
            problems.append(name)
            missed += 1
    print("  %d faults planted, %d caught" % (len(faults), len(faults) - missed))
    planted = {n for n, _, _ in faults}
    needed = {"a required flag lost (add space)", "one SPACE_FOCUS refused",
              "the Dock stayed up over a fullscreen space", "Dock died on a forgotten desktop id",
              "recovery took 45 s"}
    absent = needed - planted
    if absent:
        print("  FAIL the baseline lacks the readings to plant: %s" % sorted(absent))
        problems.extend(sorted(absent))
    status = 1 if problems else 0
    if args.live:
        print("\nlive: a guest run told DPPM is required must fail on it")
        args.phases = "status"
        args.expect_wrong = True
        live = host_run(args, "check")
        print("  %s the live run with a wrong expectation exited %d" % ("ok  " if live == 1 else "FAIL", live))
        if live != 1:
            status = 1
    print("selftest %s" % ("PASSED" if status == 0 else "FAILED"))
    return status


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--baseline", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--selftest", action="store_true")
    mode.add_argument("--record-last", action="store_true",
                      help="keep the guest's last result (from a direct vm-exec run) as a baseline")
    ap.add_argument("--live", action="store_true", help="with --selftest: also a live run that must fail")
    ap.add_argument("--phases", help="comma-separated subset of: " + ",".join(PHASES))
    ap.add_argument("--no-sudoers-roundtrip", action="store_true")
    ap.add_argument("--space-crash", action="store_true",
                    help="add the opt-in space-crash cell (may crash and restart the guest's Dock)")
    ap.add_argument("--against", help="a baseline result.json to compare with")
    ap.add_argument("--expect-wrong", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--guest", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if IN_GUEST or args.guest:
        if args.selftest:
            print("--selftest runs on the host")
            return 2
        return guest_main(args)
    if args.selftest:
        return selftest(args)
    if args.baseline:
        return host_run(args, "baseline")
    if args.record_last:
        return host_run(args, "record-last")
    if args.check:
        return host_run(args, "check")
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
