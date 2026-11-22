#!/usr/bin/env python3
"""
trace-golden, host side: golden trajectories for the trace replay harness.

  python3 harness/trace-golden/run.py --baseline   # record baseline/<git describe>/
  python3 harness/trace-golden/run.py --baseline --rev 0.5.10-plus.9+a51dbac1e50d.dirty
  python3 harness/trace-golden/run.py --check      # compare with the newest baseline
  python3 harness/trace-golden/run.py --selftest   # prove the check fails when it should
  python3 harness/trace-golden/run.py --check --only xdrag3,tile-untile
  python3 harness/trace-golden/run.py --check --against v0.5.10-plus.9-5-ga22e05e

All of it is `cargo test --locked --lib golden_trajectories` with
RIFT_TRACE_GOLDEN set (src/actor/reactor/replay_golden.rs); this script only
picks the mode, prints what it measured, and for --selftest adds the one proof
the Rust selftest cannot give itself: a fresh baseline written to disk by one
process, checked by another, passes, and fails once a single trusted write in
it is changed. Nothing here touches the VM or the rift serving this Mac; the
replay runs entirely in the test process.

Recording new traces is the VM half, in record.py.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
BASELINES = os.path.join(HERE, "baseline")


def describe() -> str:
    r = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"],
                       cwd=REPO, capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def crate_version() -> str:
    with open(os.path.join(REPO, "Cargo.toml")) as fh:
        for line in fh:
            if line.startswith("version"):
                return line.split("=", 1)[1].strip().strip('"')
    return "?"


def cargo(mode: str, only: str = "", against: str = "", out: str = "", rev: str = "",
          quiet=False):
    """One run of the golden test. Returns (exit status, output)."""
    env = dict(os.environ)
    # CI's setting: the replay drives one reactor through process-global
    # trace state, and the suite is written for one test at a time.
    env["RUST_TEST_THREADS"] = "1"
    env["RIFT_TRACE_GOLDEN"] = mode
    for key, value in (("RIFT_TRACE_GOLDEN_ONLY", only),
                       ("RIFT_TRACE_GOLDEN_BASELINE", against),
                       ("RIFT_TRACE_GOLDEN_OUT", out),
                       ("RIFT_TRACE_GOLDEN_REV", rev)):
        if value:
            env[key] = value
        else:
            env.pop(key, None)
    cmd = ["cargo", "test", "--locked", "--lib", "golden_trajectories", "--", "--nocapture"]
    p = subprocess.Popen(cmd, cwd=REPO, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    lines = []
    for line in p.stdout:
        lines.append(line)
        if not quiet:
            sys.stdout.write(line)
            sys.stdout.flush()
    return p.wait(), "".join(lines)


def trusted_write(report: dict):
    """Index of a write before the report's divergence point that is the
    trace's own, not the synthetic prelude's (the check compares those
    apart), or None."""
    writes = report.get("writes") or []
    horizon = len(writes)
    if report.get("divergence"):
        horizon = report["divergence"].get("write", 0)
    prelude = set(report.get("prelude") or [])
    own = [k for k in range(min(horizon, len(writes))) if writes[k].get("line") not in prelude]
    return own[-1] if own else None


def end_to_end(only: str) -> list:
    """Record a baseline into a scratch directory, check against it from a
    second process, then change one trusted write and check again."""
    missed = []
    scratch = tempfile.mkdtemp(prefix="trace-golden-selftest-")
    try:
        out = os.path.join(scratch, "fresh")
        status, _ = cargo("record", only=only, out=out, quiet=True)
        if status != 0:
            return [f"recording a scratch baseline failed (exit {status})"]
        status, text = cargo("check", only=only, against=out, quiet=True)
        ok = status == 0
        print(f"  {'ok  ' if ok else 'MISS'} a fresh baseline checks clean from another process")
        if not ok:
            missed.append("a check against a baseline this build just recorded failed:\n"
                          + "\n".join(l for l in text.splitlines() if l.startswith("FAIL")))
        target = None
        for name in sorted(os.listdir(out)):
            if not name.endswith(".json") or name == "MANIFEST.json":
                continue
            with open(os.path.join(out, name)) as fh:
                report = json.load(fh)
            k = trusted_write(report)
            if k is not None:
                target = (name, report, k)
                break
        if target is None:
            return missed + ["no report has a write before its divergence point to change"]
        name, report, k = target
        report["writes"][k]["frame"][2] += 37.0
        with open(os.path.join(out, name), "w") as fh:
            json.dump(report, fh, indent=1)
        status, text = cargo("check", only=only, against=out, quiet=True)
        trace = report.get("trace", name)
        named = any(l.startswith("FAIL") and trace in l and "write-changed" in l
                    for l in text.splitlines())
        ok = status != 0 and named
        print(f"  {'ok  ' if ok else 'MISS'} the same baseline with write #{k} of {trace} "
              f"widened by 37px fails (exit {status})")
        if not ok:
            missed.append(f"changing write #{k} of {trace} in the baseline did not fail the check")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return missed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", action="store_true", help="record baseline/<git describe>/")
    mode.add_argument("--check", action="store_true", help="compare with the newest baseline")
    mode.add_argument("--selftest", action="store_true", help="prove the check can fail")
    ap.add_argument("--only", default="", help="comma-separated substrings of trace names")
    ap.add_argument("--against", default="", help="a baseline name or directory to check against")
    ap.add_argument("--rev", default="",
                    help="name the baseline after this (the VM's `rift --version` string); "
                         "default `git describe --tags --always --dirty`")
    args = ap.parse_args()

    print(f"trace-golden: rift-wm {crate_version()} at {describe()}", flush=True)
    if args.baseline:
        status, _ = cargo("record", only=args.only, rev=args.rev)
        return status
    if args.check:
        status, _ = cargo("check", only=args.only, against=args.against)
        return status
    status, _ = cargo("selftest", only=args.only)
    missed = [] if status == 0 else ["the Rust selftest failed (see above)"]
    print("trace-golden: end-to-end through cargo", flush=True)
    missed += end_to_end(args.only)
    if missed:
        print("\nSELFTEST FAILED:\n  " + "\n  ".join(missed))
        return 1
    print("\nselftest passed: the check fails where it should and passes where it should")
    return 0


if __name__ == "__main__":
    sys.exit(main())
