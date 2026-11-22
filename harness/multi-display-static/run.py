#!/usr/bin/env python3
"""multi-display-static: how rift places and moves windows across two displays
that are not changing, recorded so the build after the upstream v0.8.6 merge
can be told exactly what it does differently.

Host side, from the rift checkout (each group is one locked run in the VM
guest through scripts/vm-exec, queued with HX_LOCK_WAIT, default 14400 s):

  harness/multi-display-static/run.py --baseline        record baseline/<rift --version>/
  harness/multi-display-static/run.py --check           measure again, compare with the newest baseline
  harness/multi-display-static/run.py --selftest        offline mutations, then the live selftest group
      --groups moves,hidpi+setmain   these locked runs ("+" shares one; default: all groups)
      --against DIR          compare with this recording instead of the newest baseline
      --offline              --selftest without the VM
      --allow-display-change compare even though the displays' sizes differ
  harness/multi-display-static/run.py --compare DIR1 DIR2   two recordings, no VM
  harness/multi-display-static/run.py --record DIR --groups G  measure into DIR, not a baseline

Guest side, which the host side runs (and which can be run by hand):

  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/multi-display-static \\
      harness/multi-display-static/run.py --measure moves

  writes ~/rift-harness/multi-display-static-out/<group>.json in the guest.

Exit status: 0 nothing regressed; 1 a regression (or, for --baseline, a
check that fails today); 2 could not measure; 3 the guest was not put back.
The guest runs Python 3.9, so nothing here may use newer syntax.
"""
import argparse
import copy
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time

THIS = os.path.abspath(__file__)
HERE = os.path.dirname(THIS)
# In the guest, vm-exec puts this file in ~/rift-harness/harness/ and the
# pushed directory beside it; on the host this file lives in that directory.
PKG = os.path.join(HERE, "multi-display-static") if os.path.isdir(
    os.path.join(HERE, "multi-display-static")) else HERE
sys.path.insert(0, PKG)

import compare  # noqa: E402

IN_GUEST = os.path.exists(os.path.expanduser("~/rift-harness/bin/rift-cli"))
REPO = os.path.dirname(os.path.dirname(PKG))
VM_EXEC = os.path.join(REPO, "scripts", "vm-exec")
VM_SSH = os.path.join(REPO, "scripts", "vm-ssh")
BASELINES = os.path.join(PKG, "baseline")
GUEST_OUT = "rift-harness/multi-display-static-out"
BUDGET = [480]   # seconds a locked run may spend measuring; --budget
GROUPS = ["moves", "select-h", "select-v", "hidpi", "setmain"]
# How a full run is split into locked runs: "+" joins groups that share one,
# each batch well under the ten minutes a locked run may take.
BATCHES = "moves,select-h,select-v,hidpi+setmain"


def say(msg=""):
    print(msg, flush=True)


# ================================================================ guest side

def guest_measure(groups, token):
    """Each group in turn, each restoring the guest before the next starts."""
    import scenarios
    for group in groups:
        if group not in scenarios.GROUPS:
            sys.exit("no group %r; the groups are %s" % (group, ", ".join(sorted(scenarios.GROUPS))))
    worst = 0
    # The whole batch shares one budget, under the ten minutes a locked run
    # may hold the guest; restore after the last step needs about a minute.
    budget = float(BUDGET[0])
    scenarios.DEADLINE[0] = time.time() + budget
    for group in groups:
        if time.time() > scenarios.DEADLINE[0] - 60:
            say("not starting %s: too little of this run's %ds budget is left" % (group, budget))
            worst = max(worst, 1)
            continue
        status = guest_measure_one(scenarios, group, token)
        worst = max(worst, status)
        if status == 3:
            say("not starting the rest: the guest was not put back")
            break
    return worst


def guest_measure_one(scenarios, group, token):
    say("multi-display-static %s, %s" % (group, time.strftime("%Y-%m-%d %H:%M:%S")))
    started = time.time()
    rec, status = scenarios.measure(group)
    data = rec.as_json()
    data["token"] = token
    data["seconds"] = round(time.time() - started)
    out = os.path.join(os.path.expanduser("~"), GUEST_OUT)
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "%s.json" % group)
    with open(path + ".tmp", "w") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)
    failed = [(s["id"], c["name"], c["detail"]) for s in data["steps"] for c in s["checks"] if not c["ok"]]
    checks = sum(len(s["checks"]) for s in data["steps"])
    say("")
    say("%s: %d steps, %d checks, %d failing, %ds; status %d%s" % (
        group, len(data["steps"]), checks, len(failed), data["seconds"], status,
        "" if not data["aborted"] else " (%s)" % data["aborted"]))
    for sid, name, detail in failed:
        say("  FAIL %s %s: %s" % (sid, name, detail))
    for p in data["problems"]:
        say("  RESTORE PROBLEM %s" % p)
    return status


# ================================================================= host side

def version_dir(data):
    v = ((data.get("meta") or {}).get("versions") or {}).get("rift") or ""
    return v.split(" ", 1)[1] if " " in v else (v or "unknown")


def run_group(group):
    """One locked run in the guest for a batch of groups joined with "+";
    returns ({group: recording}, vm-exec status), a group missing when it
    left no recording of this run."""
    if not os.path.exists(VM_EXEC):
        sys.exit("run this on the host, from the rift checkout (%s not found)" % VM_EXEC)
    token = "%016x" % random.getrandbits(64)
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env.setdefault("HX_TIMEOUT", "1200")
    batch = [g for g in group.split("+") if g]
    say("== %s: waiting for the guest (HX_LOCK_WAIT=%s), then a few minutes" % (group, env["HX_LOCK_WAIT"]))
    # vm-exec runs from a private copy taken now. bash reads a script as it
    # executes it, so an edit to scripts/vm-exec while this waits in its queue
    # (it has happened twice in one evening) has the waiting process carry on
    # in the middle of the new file; the copy cannot change under it. The
    # lock and the queue are shared /tmp paths, so the copy queues with
    # everyone else exactly as the original does. This file goes over under a
    # name of its own, which gives the guest job its own launchd label and log
    # instead of sharing hx-run with every other harness's run.py.
    private = tempfile.mkdtemp(prefix="mds-vm-exec-")
    for name in ("vm-exec", "vm-ssh"):
        shutil.copy2(os.path.join(REPO, "scripts", name), os.path.join(private, name))
    script = os.path.join(private, "multi_display_static.py")
    shutil.copy2(THIS, script)
    env["RIFT_REPO"] = REPO
    # Streamed through, and read: vm-exec says when rift was dead before the
    # run (it restarts it) and when this run left it dead, which makes the
    # recording worthless however clean it looks.
    proc = subprocess.Popen([os.path.join(private, "vm-exec"), "--push", PKG, script, "--measure", "+".join(batch),
                             "--token", token, "--budget", str(BUDGET[0])],
                            env=env, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    died, restarted = False, False
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        if "rift is NOT running after this run" in line:
            died = True
        if "rift was NOT running in the guest" in line:
            restarted = True
    code = proc.wait()
    shutil.rmtree(private, ignore_errors=True)
    out = {}
    for one in batch:
        r = subprocess.run([VM_SSH, "cat ~/%s/%s.json" % (GUEST_OUT, one)], capture_output=True, text=True,
                           timeout=60)
        try:
            data = json.loads(r.stdout)
        except ValueError:
            say("   %s left no recording (vm-exec exit %d)" % (one, code))
            continue
        if data.get("token") != token:
            say("   the recording of %s in the guest is not from this run (vm-exec exit %d)" % (one, code))
            continue
        data.pop("token", None)
        data["rift_restarted_before"] = restarted
        if died:
            # Which group was running when it died is not known from here, so
            # every group of the batch carries it.
            data["rift_died"] = True
            data.setdefault("problems", []).append(
                "rift was NOT running after this run: it crashed or was stopped (read /tmp/rift.err in the guest)")
        out[one] = data
    return out, code


def save(directory, group, data):
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "%s.json" % group), "w") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
        fh.write("\n")


def load(directory):
    groups = {}
    for name in sorted(os.listdir(directory)):
        if name.endswith(".json"):
            with open(os.path.join(directory, name)) as fh:
                data = json.load(fh)
            groups[data.get("group") or name[:-5]] = data
    return groups


def newest_baseline():
    if not os.path.isdir(BASELINES):
        return None
    dirs = [os.path.join(BASELINES, d) for d in os.listdir(BASELINES)
            if os.path.isdir(os.path.join(BASELINES, d)) and any(
                f.endswith(".json") for f in os.listdir(os.path.join(BASELINES, d)))]
    return max(dirs, key=os.path.getmtime) if dirs else None


def summarise(group, data):
    failed = [(s["id"], c["name"], c["detail"]) for s in data["steps"] for c in s["checks"] if not c["ok"]]
    v = (data.get("meta") or {}).get("versions") or {}
    say("   %s: %s | running %s | %d steps, %d failing checks, %ss" % (
        group, v.get("rift"), v.get("running"), len(data["steps"]), len(failed), data.get("seconds")))
    for sid, name, detail in failed:
        say("     FAIL %s %s: %s" % (sid, name, detail))
    if data.get("aborted"):
        say("     ABORTED: %s" % data["aborted"])
    for p in data.get("problems") or []:
        say("     RESTORE PROBLEM: %s" % p)
    return failed


def cmd_baseline(args):
    worst = 0
    written = None
    for batch in args.groups:
        got, code = run_group(batch)
        for group in [g for g in batch.split("+") if g not in got]:
            worst = max(worst, 2)
        for group, data in sorted(got.items()):
            worst, written = record_baseline(group, data, worst, written, into=args.record)
    if written:
        say("\n%s written to %s" % ("recording" if args.record else "baseline", written))
    if worst == 1:
        say("checks fail today (above); they are recorded as standing failures, and --check reports them "
            "as FIXED if they start passing")
    return worst


def record_baseline(group, data, worst, written, into=None):
    """Write one group's recording as the baseline (or into `into`), unless
    rift died under it."""
    failed = summarise(group, data)
    if data.get("rift_died"):
        say("   not recorded: rift died during the run, so nothing it measured is a baseline")
        return 3, written
    directory = into or os.path.join(BASELINES, version_dir(data))
    save(directory, group, data)
    if data.get("problems"):
        worst = 3
    elif (data.get("aborted") or "").startswith("unmeasurable"):
        worst = max(worst, 2)
    elif failed or data.get("aborted"):
        worst = max(worst, 1)
    return worst, directory


def cmd_check(args):
    against = args.against or newest_baseline()
    if not against:
        sys.exit("no baseline recorded yet; run --baseline first")
    base = load(against)
    out = os.path.join(tempfile.gettempdir(), "multi-display-static-check")
    say("baseline: %s (%s)" % (os.path.relpath(against, REPO),
                               ((next(iter(base.values()))["meta"].get("versions") or {}).get("rift")
                                if base else "empty")))
    current, worst = {}, 0
    for batch in args.groups:
        wanted = [g for g in batch.split("+") if g in base]
        for group in [g for g in batch.split("+") if g not in base]:
            say("   %s: no baseline for this group, skipped" % group)
        if not wanted:
            continue
        got, code = run_group("+".join(wanted))
        for group in wanted:
            if group not in got:
                worst = max(worst, 2)
        for group, data in sorted(got.items()):
            worst = check_one(args, base, out, current, group, data, worst)
    findings, refusal = compare.compare(base, current, args.allow_display_change)
    if refusal:
        say("refusing to compare: %s" % refusal)
        return 2
    say(compare.render(findings))
    say("\nthis run's recordings: %s" % out)
    return max(worst, compare.verdict(findings)) if worst != 2 else 2


def check_one(args, base, out, current, group, data, worst):
    """Keep one group's recording for comparison, unless it was measured under
    another display set than its baseline."""
    summarise(group, data)
    save(os.path.join(out, version_dir(data)), group, data)
    why = compare.comparable(base[group].get("meta") or {}, data.get("meta") or {})
    if why and not args.allow_display_change:
        say("   refusing to compare %s: %s (--allow-display-change to compare anyway)" % (group, why))
        return max(worst, 2)
    if (data.get("aborted") or "").startswith("unmeasurable"):
        worst = max(worst, 2)
    current[group] = data
    return worst


def cmd_compare(args):
    base, cur = load(args.compare[0]), load(args.compare[1])
    findings, refusal = compare.compare(base, cur, args.allow_display_change)
    if refusal:
        say("refusing to compare: %s" % refusal)
        return 2
    say(compare.render(findings) or "\nno differences")
    return compare.verdict(findings)


# ------------------------------------------------------------- offline selftest

def synthetic():
    """A small recording with every shape of step the comparator meets, for
    when no baseline exists yet."""
    def step(sid, result, checks):
        return {"id": sid, "title": sid, "cmd": "display move-window --uuid {uuid:B} --window-id {idx:a}",
                "exit": 0, "error": None, "result": result, "notes": [],
                "checks": [{"name": n, "ok": ok, "detail": "" if ok else "why"} for n, ok in checks]}
    return {"moves": {
        "group": "moves", "aborted": None, "problems": [],
        "meta": {"environment": {
            "displays": {"A": {"uuid": "A-UUID", "size": [2147, 1168], "scale": "1x", "at": [0, 0], "main": True,
                               "visible": [0, 31, 2147, 1137]},
                         "B": {"uuid": "B-UUID", "size": [1920, 1080], "scale": "1x", "at": [-1920, 0], "main": False,
                               "visible": [56, 31, 1864, 1049]}},
            "dock": {"orientation": "left", "autohide": "0"}, "menu_bar_autohide": "0"},
            "versions": {"rift": "rift synthetic"}},
        "steps": [
            step("MV-uuid-to-B", {"landed": "B", "trees": {"B": {"tree": "h(a)", "frames": {"a": [5, 5, 1854, 1039]}}}},
                 [("accepted", True), ("landed-where-asked", True), ("tiles-on-their-slots-B", True)]),
            step("SEL-above-node-up-A", {"picked": "none", "plain_meaning": "B"},
                 [("not-the-source", True), ("picks-the-adjacent-display", False)]),
        ]}}


def mutations(groups):
    """(name, mutate(current), expected kind, a substring the finding names)."""
    def first_step(g, pred):
        for group, data in sorted(g.items()):
            for s in data["steps"]:
                if pred(s):
                    return group, s
        return None, None

    def passing(s):
        return any(c["ok"] for c in s["checks"])

    def failing(s):
        return any(not c["ok"] for c in s["checks"])

    def landed(s):
        return isinstance(s["result"].get("landed"), str)

    def framed(s):
        trees = s["result"].get("trees") or {}
        return any((t or {}).get("frames") for t in trees.values())

    out = []

    def flip_check(g):
        group, s = first_step(g, passing)
        c = next(c for c in s["checks"] if c["ok"])
        c["ok"], c["detail"] = False, "injected"
        return "%s/%s" % (group, s["id"])
    out.append(("a passing check fails", flip_check, compare.REG))

    def unflip(g):
        group, s = first_step(g, failing)
        if s is None:
            return None
        c = next(c for c in s["checks"] if not c["ok"])
        c["ok"] = True
        return "%s/%s" % (group, s["id"])
    out.append(("a failing check passes", unflip, compare.FIXED))

    def relocate(g):
        group, s = first_step(g, landed)
        s["result"]["landed"] = "A" if s["result"]["landed"] != "A" else "B"
        return "%s/%s" % (group, s["id"])
    out.append(("a window lands on the other display", relocate, compare.CHANGE))

    def shift(g, by):
        group, s = first_step(g, framed)
        for t in s["result"]["trees"].values():
            for label, f in sorted(((t or {}).get("frames") or {}).items()):
                if f:
                    f[0] += by
                    return "%s/%s" % (group, s["id"])
        return None
    out.append(("a tile 50 px off", lambda g: shift(g, 50), compare.CHANGE))
    out.append(("a tile 1 px off (inside the tolerance)", lambda g: shift(g, 1), None))

    def drop(g):
        group, s = first_step(g, passing)
        g[group]["steps"] = [x for x in g[group]["steps"] if x is not s]
        return group
    out.append(("a step no longer runs", drop, compare.REG))

    def new_failing(g):
        group, s = first_step(g, passing)
        s["checks"].append({"name": "injected-new-check", "ok": False, "detail": "injected"})
        return "%s/%s" % (group, s["id"])
    out.append(("a new check fails", new_failing, compare.REG))

    def restore_problem(g):
        group = sorted(g)[0]
        g[group]["problems"] = ["injected: arrangement not restored"]
        return group
    out.append(("the guest was not put back", restore_problem, compare.RESTORE))

    def abort(g):
        group = sorted(g)[0]
        g[group]["aborted"] = "stopped: injected"
        return group
    out.append(("a group stops early", abort, compare.REG))

    def exit_status(g):
        group, s = first_step(g, lambda s: s.get("exit") == 0)
        s["exit"], s["error"] = 1, "injected"
        return "%s/%s" % (group, s["id"])
    out.append(("a command now exits 1", exit_status, compare.CHANGE))
    return out


def offline_selftest(groups, label):
    bad = []
    same, refusal = compare.compare(groups, copy.deepcopy(groups))
    noisy = [f for f in same if f[0] not in (compare.STANDING,)]
    if refusal or noisy:
        bad.append("%s compared with itself gave %s %s" % (label, refusal or "", noisy[:3]))
    for name, mutate, want in mutations(groups):
        cur = copy.deepcopy(groups)
        where = mutate(cur)
        if where is None:
            say("   skip   %s: nothing in %s to mutate" % (name, label))
            continue
        findings, refusal = compare.compare(groups, cur)
        hits = [f for f in findings if f[0] != compare.STANDING and (where in f[1] or f[1] in where)]
        if want is None:
            ok = not hits
        else:
            ok = any(f[0] == want for f in hits)
        say("   %s %s -> %s" % ("ok  " if ok else "FAIL", name,
                                ", ".join("%s %s" % (f[0], f[2][:70]) for f in hits) or "no finding"))
        if not ok:
            bad.append("%s: wanted %s, got %s" % (name, want, [f[0] for f in hits]))
    group = sorted(groups)[0]
    env = (groups[group].get("meta") or {}).get("environment") or {}
    for name, change in (
            ("another display size", lambda e: e["displays"]["A"].__setitem__("size", [1216, 1316])),
            ("the Dock moved to the bottom", lambda e: e["dock"].__setitem__("orientation", "bottom")),
            ("B on the other side", lambda e: e["displays"]["B"].__setitem__("at", [2147, 0])),
            ("B at 2x", lambda e: e["displays"]["B"].__setitem__("scale", "2x")),
            ("another probe display", lambda e: e["displays"]["B"].__setitem__("uuid", "SOMEONE-ELSES"))):
        if not env.get("displays") or "B" not in env["displays"]:
            say("   skip   refusal on %s: %s has no environment to vary" % (name, label))
            continue
        cur = copy.deepcopy(groups)
        change(cur[group]["meta"]["environment"])
        _, refusal = compare.compare(groups, cur)
        say("   %s a recording with %s is refused" % ("ok  " if refusal else "FAIL", name))
        if not refusal:
            bad.append("a recording with %s was compared" % name)
    return bad


def cmd_selftest(args):
    bad = []
    say("offline: the comparator against a synthetic recording")
    bad += offline_selftest(synthetic(), "the synthetic recording")
    against = args.against or newest_baseline()
    if against:
        say("offline: the comparator against %s" % os.path.relpath(against, REPO))
        bad += offline_selftest(load(against), os.path.relpath(against, REPO))
    if not args.offline:
        say("live: real moves judged against true and wrong expectations")
        got, code = run_group("selftest")
        data = got.get("selftest")
        if data is None:
            bad.append("the live selftest left no recording (vm-exec exit %d)" % code)
        else:
            summarise("selftest", data)
            verdict = next((c for s in data["steps"] if s["id"] == "ST-verdict" for c in s["checks"]), None)
            if not verdict or not verdict["ok"]:
                bad.append("live: %s" % (verdict["detail"] if verdict else "no verdict (%s)" % data.get("aborted")))
            if data.get("problems"):
                bad.append("live: the guest was not put back: %s" % data["problems"])
    say("")
    if bad:
        for b in bad:
            say("SELFTEST FAILED: %s" % b)
        return 1
    say("selftest passed: every injected fault was reported, and nothing else was")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--selftest", action="store_true")
    mode.add_argument("--compare", nargs=2, metavar=("BASE", "CURRENT"))
    mode.add_argument("--record", metavar="DIR", help="like --baseline, but into DIR (for trying a group out)")
    mode.add_argument("--measure", metavar="GROUP", help="guest side: run one group")
    ap.add_argument("--token", default="")
    ap.add_argument("--budget", type=int, default=480,
                    help="seconds a locked run may spend measuring before it stops and restores (default 480)")
    ap.add_argument("--groups", default=BATCHES,
                    help="comma-separated locked runs, each one group or several joined with + (default %s)"
                         % BATCHES)
    ap.add_argument("--against")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--allow-display-change", action="store_true")
    args = ap.parse_args()
    args.groups = [g for g in args.groups.split(",") if g]
    BUDGET[0] = args.budget
    if args.measure:
        if not IN_GUEST:
            sys.exit("--measure runs in the guest; on the host use --baseline or --check")
        BUDGET[0] = args.budget
        return guest_measure([g for g in args.measure.split("+") if g], args.token)
    if IN_GUEST:
        sys.exit("--baseline, --check and --selftest run on the host; in the guest use --measure GROUP")
    if args.compare:
        return cmd_compare(args)
    if args.selftest:
        return cmd_selftest(args)
    if args.baseline or args.record:
        return cmd_baseline(args)
    return cmd_check(args)


if __name__ == "__main__":
    sys.exit(main())
