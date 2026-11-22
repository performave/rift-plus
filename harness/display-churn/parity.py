#!/usr/bin/env python3
"""
display-churn parity: does a build's display battery behave as the baseline's
did, cell by cell -- one cell per scenario per `displaced_windows` mode?

  parity.py --baseline LOG [LOG ...]       record baseline/<rift --version>/ from runs
  parity.py --check LOG [--against DIR]    judge a run against the newest baseline
  parity.py --compare A.log B.log          judge B against A, both of one sitting
  parity.py --show LOG|DIR                 the grid of one run or one baseline
  parity.py --selftest                     prove every kind of finding can be raised

A LOG is any of: the output of `run.py matrix|run` through vm-exec (it carries
`DCRUN`/`DCOBS` lines: verdicts, the record's acts, convergence times), a
results file from the guest's ~/rift-harness/display-churn-results/, or a
plain chaos.py log from `vm-run`/`vm-ab` (verdicts and failure texts only:
chaos.py does not observe the record, so a plain log can show a verdict
change and which invariant broke, but not which act went missing).

Findings, per cell:
  regression  a verdict that always passed now fails; an observe verdict that
              passed now fails; an act of the record's core vocabulary that
              every baseline run had is gone
  review      a cell that changed in a way that needs a reason: fails
              differently, passes where it failed, an act appeared or its count
              moved, a convergence time or a duration outside its band
  noise       a change in a cell the baseline itself saw both ways

The battery moves by about two scenarios between sittings (docs/vm-harness.md,
"What a number is worth"), so a regression against a baseline from another
sitting is a lead, not a verdict: re-run main and the candidate in one sitting
and `--compare` them. --check exits 1 on any regression, 3 when the two runs
were measured on different display sizes, which it refuses to compare.

Host side, Python 3.9, standard library; it never talks to the guest.
"""
import argparse
import datetime
import glob
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
BASELINES = os.path.join(HERE, "baseline")

MODES = ("spaces", "float", "tile")

# The record's acts whose disappearance is a regression outright: the
# standing decision (docs/upstream-sync.md) is that the merge keeps the
# fork's record-and-return, and these are its decisions. Every other counted
# act going missing is a review.
CORE = ("record", "record_members", "settle", "reconcile", "pass_done", "record_arrival",
        "record_forget", "record_give_up", "record_revived", "record_edit", "litter_noted")
CORE_LABELS = ("pass_done:Back", "pass_done:Away")

# How far a convergence time may move before it is worth a look: outside
# [lo * LOW - SLACK, hi * HIGH + SLACK] of the baseline's own range.
LAT_LOW, LAT_HIGH, LAT_SLACK = 0.5, 1.5, 500
SECS_LOW, SECS_HIGH, SECS_SLACK = 0.7, 1.3, 20

# chaos.py's Violation texts, mapped to the check that raised them. Order
# matters: the first match wins.
INVARIANTS = (
    (r"the mode switch did not take", "mode-switch"),
    (r"^observe:", "observe-act"),
    (r"no stand-in desktop holds", "settle"),
    (r"stand-in was made again", "remade"),
    (r"the record forgot the stand-in", "forgot"),
    (r"reordered the laptop's desktops", "desktop-order"),
    (r"must float|tree must not be reshaped", "mode-float"),
    (r"must join (the survivor's tree|as one cluster)", "mode-tile"),
    (r"were split up|were merged with the survivor's", "grouping"),
    (r"user made \(\d+\) was destroyed", "litter"),
    (r"window\(s\) on no desktop at all", "window-lost"),
    (r"windows that shared a desktop no longer do", "grouping"),
    (r"left a desktop's windows split across two", "grouping"),
    (r"came back floating", "tiled-stayed-tiled"),
    (r"reordered their slots", "slot-order"),
    (r"split orientation changed", "orientation"),
    (r"layout mode changed", "layout-mode"),
    (r"stacks changed", "stacks"),
    (r"stack absorbed", "stack-swallow"),
    (r"tiled windows overlap", "overlap"),
    (r"degenerate frame", "degenerate-frame"),
    (r"overlap\(s\) lasting", "overlap-persisted"),
    (r"breakage mid-return", "overlap-persisted"),
    (r"of itself on (any one|the) display", "float-on-screen"),
    (r"is not inside any display", "off-display"),
    (r"neither tiled nor floating", "limbo"),
    (r"rift lists \d+ display\(s\), window server has", "display-count"),
    (r"workspace leak", "workspace-leak"),
    (r"empty desktops grew", "desktop-leak"),
    (r"left behind empty", "desktop-leak"),
    (r"did not return to|did not all go back|did not stay where|stayed on the laptop|"
     r"ended up on the arriving display|was sent to the laptop|sent them to the probe|"
     r"is no longer the laptop's|not one of its own desktops|not the desktop holding|"
     r"left the desktop it was on|not the desktop it was on|put the probe's windows back",
     "placement"),
    (r"was not kept|did not survive the return|tree came back changed|did not put the|"
     r"pulled \d+ back", "arrangement"),
    (r"menu bar", "menu-bar"),
    (r"brought back|left hanging|was moved back", "float-rescue"),
    (r"tiles moved across the cycle", "relocation"),
    (r"\(setup\)|\(harness\)|never attached|never detached|not visible to rift|"
     r"could not float|tested nothing|did not become main|needs two desktops|"
     r"nothing to switch between|would not go fullscreen", "setup"),
    (r"^(\w+Error|\w+Exception|KeyError|TypeError)", "harness-error"),
)


def classify(detail: str, verdict: str = "FAIL") -> str:
    if verdict == "PASS":
        return ""
    if verdict == "ERROR":
        return "harness-error"
    text = detail or ""
    # A message names its scenario first ("hot-swap: ..."); judge the rest.
    for pattern, name in INVARIANTS:
        if re.search(pattern, text, re.M):
            return name
    return "other"


# ----------------------------------------------------------------- parsing

VERDICT_MATRIX = re.compile(r"^  (PASS|FAIL|ERROR)\s+(\S+)\s+(\d+)s\s*$")
VERDICT_RUN = re.compile(r"^    (PASS|FAIL|ERROR) \((\d+)s\)\s*$")
MODE_MARK = re.compile(r"^#{6,} displaced_windows = (\w+) #{6,}")
RUN_MARK = re.compile(r"^--- (\S+) ---\s*$")
DELIMITS = re.compile(r"^(    \(reset:|    \(residue|  (PASS|FAIL|ERROR) |#{6,}|=== |"
                      r"\(displaced_windows put back|DC(OBS|RUN|END) |--- |\s*$)")


class Run:
    """One run of the battery: what it was measured on, and its cells."""

    def __init__(self, meta=None):
        self.meta = meta or {}
        self.cells = {}          # (scenario, mode) -> cell dict
        self.source = ""

    @property
    def version(self) -> str:
        v = (self.meta.get("version") or "").strip()
        return v[5:] if v.startswith("rift ") else (v or "unknown")

    def display_size(self):
        """The guest's own display, `dtool list`'s display 1: what every
        geometry result depends on (memory vm-guest-display-follows-host-
        window)."""
        for line in self.meta.get("displays") or []:
            parts = line.split()
            if parts and parts[0] == "1" and len(parts) > 1:
                return parts[1].split("@")[0]
        return None

    def to_json(self) -> dict:
        return {"meta": self.meta, "source": self.source,
                "cells": [dict(c, scenario=k[0], mode=k[1]) for k, c in sorted(self.cells.items())]}

    @classmethod
    def from_json(cls, data) -> "Run":
        run = cls(data.get("meta") or data.get("run") or {})
        run.source = data.get("source", "")
        for c in data.get("cells") or []:
            cell = normalise(c)
            run.cells[(c["scenario"], c.get("mode", "spaces"))] = cell
        return run


def normalise(c: dict) -> dict:
    verdict = c.get("verdict", "?")
    detail = c.get("detail") or ""
    return {
        "verdict": verdict,
        "detail": detail,
        "invariant": c.get("invariant") or classify(detail, verdict),
        "secs": c.get("secs"),
        "observe": c.get("observe"),
        "expect_missing": c.get("expect_missing") or [],
        "acts": c.get("acts") if c.get("acts") is not None else None,
        "seq": c.get("seq"),
        "lat": c.get("lat") or {},
        "mid_churn_writes": c.get("mid_churn_writes"),
        "faults": c.get("faults") or [],
        "new": bool(c.get("new")),
        "rift_alive": c.get("rift_alive", True),
    }


def parse_text(text: str, source: str = "") -> list:
    """Every run in a log. Observed cells (DCOBS) win over the same cell's
    plain chaos.py verdict line; a log with no DCRUN is one chaos.py run."""
    runs, cur = [], None
    mode = None
    pending = None            # (scenario, mode) awaiting its detail lines
    run_scenario = None

    def current():
        nonlocal cur
        if cur is None:
            cur = Run({})
            cur.source = source
            runs.append(cur)
        return cur

    def plain(name, md, verdict, secs):
        r = current()
        key = (name, md)
        if key in r.cells and r.cells[key].get("acts") is not None:
            return None       # observed already; the plain line adds nothing
        r.cells[key] = normalise({"verdict": verdict, "secs": secs})
        return key

    lines = text.splitlines()
    grid = None               # the modes of a `=== matrix ===` table being read
    summary = False           # inside a `run`'s `=== summary ===`
    for line in lines:
        # vm-ab prints only these two tables; the cells they name are the
        # last word on a verdict when nothing else in the log gave one.
        if line.startswith("=== matrix ==="):
            grid, summary, pending = [], False, None
            continue
        if line.startswith("=== summary ==="):
            summary, grid, pending = True, None, None
            continue
        if grid is not None:
            words = line.split()
            if words and words[0] == "scenario" and all(w in MODES for w in words[1:]):
                grid = words[1:]
                continue
            if grid and len(words) == len(grid) + 1 and all(
                    w in ("PASS", "FAIL", "ERROR") for w in words[1:]):
                for md, v in zip(grid, words[1:]):
                    if (words[0], md) not in current().cells:
                        current().cells[(words[0], md)] = normalise({"verdict": v})
                continue
            grid = None
        if summary:
            m = re.match(r"^  (PASS|FAIL|ERROR)\s+(\S+)\s+(\d+)s\s*$", line)
            if m:
                md = (current().meta.get("displaced_windows") or "spaces").split()[0]
                if (m.group(2), md) not in current().cells:
                    current().cells[(m.group(2), md)] = normalise(
                        {"verdict": m.group(1), "secs": int(m.group(3))})
                continue
            if line.strip() and not line.startswith(" "):
                summary = False
        if line.startswith("DCRUN "):
            try:
                meta = json.loads(line[6:])
            except ValueError:
                continue
            cur = Run(meta)
            cur.source = source
            runs.append(cur)
            mode = None
            pending = None
            continue
        if line.startswith("DCOBS "):
            try:
                c = json.loads(line[6:])
            except ValueError:
                continue
            current().cells[(c["scenario"], c.get("mode", "spaces"))] = normalise(c)
            pending = None
            continue
        m = MODE_MARK.match(line)
        if m:
            mode, pending = m.group(1), None
            continue
        m = RUN_MARK.match(line)
        if m:
            run_scenario, pending = m.group(1), None
            continue
        m = VERDICT_MATRIX.match(line)
        if m and mode:
            pending = plain(m.group(2), mode, m.group(1), int(m.group(3)))
            continue
        m = VERDICT_RUN.match(line)
        if m and run_scenario:
            md = (current().meta.get("displaced_windows") or "spaces").split()[0]
            pending = plain(run_scenario, md, m.group(1), int(m.group(2)))
            continue
        if pending is not None:
            if DELIMITS.match(line) or line.startswith("    trace: "):
                pending = None
                continue
            cell = current().cells[pending]
            cell["detail"] = (cell["detail"] + "\n" if cell["detail"] else "") + line.strip()
            cell["invariant"] = classify(cell["detail"], cell["verdict"])
    for r in runs:
        if not r.meta:
            r.meta = {"version": "unknown (plain chaos.py log)"}
    return [r for r in runs if r.cells]


def load(path: str) -> list:
    with open(path, errors="replace") as fh:
        text = fh.read()
    if text.lstrip().startswith("{"):
        data = json.loads(text)
        if "cells" in data and isinstance(data.get("cells"), list):
            run = Run.from_json(data)
            run.source = path
            return [run]
    return parse_text(text, path)


# ------------------------------------------------------------- aggregation

def summarise(runs: list) -> dict:
    """Each cell across the baseline's runs: how its verdicts went, which
    acts it always had, and the band each convergence time stayed in."""
    cells = {}
    keys = sorted({k for r in runs for k in r.cells})
    for key in keys:
        seen = [r.cells[key] for r in runs if key in r.cells]
        out = {"runs": len(seen), "verdicts": {}, "invariants": {}, "observe": {}}
        for c in seen:
            out["verdicts"][c["verdict"]] = out["verdicts"].get(c["verdict"], 0) + 1
            if c["invariant"]:
                out["invariants"][c["invariant"]] = out["invariants"].get(c["invariant"], 0) + 1
            if c.get("observe"):
                out["observe"][c["observe"]] = out["observe"].get(c["observe"], 0) + 1
        observed = [c for c in seen if c.get("acts") is not None]
        out["observed"] = len(observed)
        if observed:
            kinds = sorted({k for c in observed for k in c["acts"]})
            out["acts"] = {k: {"min": min(c["acts"].get(k, 0) for c in observed),
                               "max": max(c["acts"].get(k, 0) for c in observed),
                               "present": sum(1 for c in observed if c["acts"].get(k))}
                           for k in kinds}
            labels = sorted({s for c in observed for s in (c.get("seq") or []) if ":" in s})
            out["labels"] = {s: sum(1 for c in observed if s in (c.get("seq") or []))
                             for s in labels}
            lat = {}
            for c in observed:
                for metric, values in (c.get("lat") or {}).items():
                    if values:
                        lat.setdefault(metric, []).append(max(values))
            out["lat"] = {m: [min(v), max(v)] for m, v in lat.items()}
            writes = [c["mid_churn_writes"] for c in observed if c.get("mid_churn_writes") is not None]
            if writes:
                out["mid_churn_writes"] = [min(writes), max(writes)]
        secs = [c["secs"] for c in seen if c.get("secs") is not None]
        if secs:
            out["secs"] = [min(secs), max(secs)]
        cells[f"{key[0]}|{key[1]}"] = out
    return cells


def baseline_dir(version: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._+-]", "_", version)
    return os.path.join(BASELINES, safe)


def newest_baseline():
    dirs = [d for d in glob.glob(os.path.join(BASELINES, "*")) if os.path.isdir(d)
            and os.path.exists(os.path.join(d, "summary.json"))]
    return max(dirs, key=lambda d: os.path.getmtime(os.path.join(d, "summary.json"))) \
        if dirs else None


def load_baseline_runs(path: str):
    runs = []
    for p in sorted(glob.glob(os.path.join(path, "runs", "*.json"))):
        with open(p) as fh:
            runs.append(Run.from_json(json.load(fh)))
    return None, runs


def load_baseline(path: str):
    with open(os.path.join(path, "summary.json")) as fh:
        summary = json.load(fh)
    return summary, load_baseline_runs(path)[1]


def record_baseline(runs: list, out: str = None, version: str = None) -> str:
    """Write the runs into baseline/<version>/, adding to any runs already
    there (a second sitting's run makes the bands honest), and recompute the
    summary over all of them."""
    # A selftest cell failed on purpose; it is no part of what the build does.
    for run in runs:
        run.cells = {k: c for k, c in run.cells.items()
                     if not c.get("faults") and c.get("rift_alive", True)}
    runs = [r for r in runs if r.cells]
    if not runs:
        raise SystemExit("nothing to record: every cell in those logs was a selftest's")
    versions = {r.version for r in runs}
    version = version or (versions.pop() if len(versions) == 1 else None)
    if not version:
        raise SystemExit(f"runs from more than one version {sorted({r.version for r in runs})}; "
                         "record them separately or pass --version")
    sizes = {r.display_size() for r in runs} - {None}
    path = out or baseline_dir(version)
    os.makedirs(os.path.join(path, "runs"), exist_ok=True)
    if os.path.exists(os.path.join(path, "summary.json")):
        _, existing = load_baseline(path)
        sizes |= {r.display_size() for r in existing} - {None}
    if len(sizes) > 1:
        raise SystemExit(f"refusing to mix display sizes in one baseline: {sorted(sizes)}")
    # Named by when the run started, so recording the same log twice writes
    # the same file again rather than counting the run twice.
    for i, run in enumerate(runs):
        stamp = (run.meta.get("started") or datetime.datetime.utcnow().isoformat())
        stamp = re.sub(r"[^0-9TZ]", "", stamp)[:16] or "run"
        name = f"{stamp}-{run.meta.get('command', 'log')}-{i}.json"
        with open(os.path.join(path, "runs", name), "w") as fh:
            json.dump(run.to_json(), fh, indent=1, sort_keys=True)
    _, all_runs = load_baseline_runs(path)
    summary = {
        "harness": "display-churn",
        "version": version,
        "display": sorted(sizes)[0] if sizes else None,
        "runs": len(all_runs),
        "recorded": datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "cells": summarise(all_runs),
    }
    with open(os.path.join(path, "summary.json"), "w") as fh:
        json.dump(summary, fh, indent=1, sort_keys=True)
    with open(os.path.join(path, "grid.txt"), "w") as fh:
        fh.write(grid_text(summary["cells"]))
    return path


# ---------------------------------------------------------------- judgement

class Finding:
    def __init__(self, severity, scenario, mode, what):
        self.severity, self.scenario, self.mode, self.what = severity, scenario, mode, what

    def __repr__(self):
        return f"{self.severity:10} {self.scenario:30} {self.mode:6} {self.what}"


def first_line(detail: str) -> str:
    return (detail or "").strip().splitlines()[0][:160] if (detail or "").strip() else ""


def band(lo, hi, low, high, slack):
    return lo * low - slack, hi * high + slack


def judge_cell(scenario, mode, base: dict, now: dict) -> list:
    out = []

    def add(sev, what):
        out.append(Finding(sev, scenario, mode, what))

    verdicts = base.get("verdicts", {})
    n = base.get("runs", 0) or 1
    passes = verdicts.get("PASS", 0)
    v = now["verdict"]
    if v != "PASS":
        what = f"{v} ({now['invariant'] or 'unclassified'}): {first_line(now['detail'])}"
        if passes == n:
            add("regression", f"verdict PASS -> {what}")
        elif passes:
            add("noise", f"verdict {what}; the baseline passed {passes} of {n}")
        elif now["invariant"] and now["invariant"] not in base.get("invariants", {}):
            add("review", f"fails differently: was {sorted(base.get('invariants', {}))}, "
                          f"now {what}")
    elif passes < n:
        add("noise" if passes else "review",
            f"now passes; the baseline passed {passes} of {n} "
            f"({sorted(base.get('invariants', {}))})")
    obs = base.get("observe") or {}
    if now.get("observe") == "FAIL" and obs and obs.get("PASS", 0) == sum(obs.values()):
        add("regression", f"observe PASS -> FAIL: expected acts missing "
                          f"{now.get('expect_missing')}")
    elif now.get("observe") == "PASS" and obs.get("FAIL"):
        add("review", f"observe now passes; the baseline failed it {obs['FAIL']} of {sum(obs.values())}")
    if now.get("acts") is None or "acts" not in base:
        return out
    acts = base["acts"]
    observed = base.get("observed", 0) or 1
    for kind, stat in sorted(acts.items()):
        have = now["acts"].get(kind, 0)
        if stat["present"] == observed and have == 0:
            add("regression" if kind in CORE else "review",
                f"act `{kind}` went missing (every baseline run had {stat['min']}..{stat['max']})")
        elif have and not (stat["min"] - max(1, stat["min"] // 2)
                           <= have <= stat["max"] + max(1, stat["max"] // 2)):
            add("review", f"act `{kind}` x{have}, baseline {stat['min']}..{stat['max']}")
    for kind, have in sorted(now["acts"].items()):
        if kind not in acts and have:
            add("review", f"act `{kind}` x{have} appeared; no baseline run had it")
    labels = base.get("labels", {})
    for label in CORE_LABELS:
        if labels.get(label) == observed and label not in (now.get("seq") or []):
            add("regression", f"`{label}` went missing (every baseline run had it)")
    for metric, (lo, hi) in sorted((base.get("lat") or {}).items()):
        values = (now.get("lat") or {}).get(metric) or []
        if not values:
            continue
        worst = max(values)
        a, b = band(lo, hi, LAT_LOW, LAT_HIGH, LAT_SLACK)
        if not a <= worst <= b:
            add("review", f"convergence `{metric}` max {worst} ms outside its band "
                          f"{max(0, round(a))}..{round(b)} (baseline {lo}..{hi})")
    if base.get("mid_churn_writes") and now.get("mid_churn_writes") is not None:
        lo, hi = base["mid_churn_writes"]
        if not lo * 0.5 - 3 <= now["mid_churn_writes"] <= hi * 1.5 + 3:
            add("review", f"{now['mid_churn_writes']} frame(s) written mid-change, baseline "
                          f"{lo}..{hi} (DC-44: never while the change is under way)")
    if base.get("secs") and now.get("secs") is not None:
        a, b = band(base["secs"][0], base["secs"][1], SECS_LOW, SECS_HIGH, SECS_SLACK)
        if not a <= now["secs"] <= b:
            add("review", f"took {now['secs']:.0f}s, baseline {base['secs'][0]:.0f}.."
                          f"{base['secs'][1]:.0f}s")
    return out


def judge(base_summary: dict, base_meta: dict, run: Run, force=False, ran_only=False):
    """Every finding of `run` against a baseline summary."""
    findings = []
    want, got = base_meta.get("display"), run.display_size()
    if want and got and want != got and not force:
        return None, f"refusing to compare: the baseline was measured on a {want} display, " \
                     f"this run on {got} (pass --force to compare anyway)"
    cells = base_summary
    if run.meta.get("rift_running") is False or run.meta.get("rift_answering") is False:
        findings.append(Finding("review", "(run)", "-", "rift was not running or not answering "
                                "when this run started; its cells describe a restart"))
    for key, now in sorted(run.cells.items()):
        if now.get("faults"):
            continue          # a selftest cell: its FAIL is the point
        if not now.get("rift_alive", True):
            findings.append(Finding("regression", key[0], key[1],
                                    "rift was not running after this scenario: it crashed "
                                    "(read the guest's /tmp/rift.err)"))
        base = cells.get(f"{key[0]}|{key[1]}")
        if base is None:
            findings.append(Finding("review", key[0], key[1],
                                    f"not in the baseline; {now['verdict']} "
                                    f"{first_line(now['detail'])}"))
            continue
        findings += judge_cell(key[0], key[1], base, now)
    ran = {f"{k[0]}|{k[1]}" for k in run.cells}
    for key in sorted(cells):
        if key not in ran and not ran_only:
            s, m = key.split("|", 1)
            findings.append(Finding("review", s, m, "in the baseline, not in this run"))
    return findings, None


def report(findings, out=sys.stdout) -> int:
    order = {"regression": 0, "review": 1, "noise": 2}
    findings = sorted(findings, key=lambda f: (order.get(f.severity, 9), f.scenario, f.mode))
    for f in findings:
        print(f"  {f!r}", file=out)
    counts = {}
    for f in findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    print(f"\n{counts.get('regression', 0)} regression(s), {counts.get('review', 0)} to review, "
          f"{counts.get('noise', 0)} within the noise", file=out)
    return 1 if counts.get("regression") else 0


def grid_text(cells: dict) -> str:
    names = sorted({k.split("|")[0] for k in cells})
    lines = [f"{'scenario':32}" + "".join(f"{m:16}" for m in MODES)]
    for name in names:
        row = f"{name:32}"
        for mode in MODES:
            c = cells.get(f"{name}|{mode}")
            if not c:
                row += f"{'-':16}"
                continue
            v = "/".join(f"{k}{'' if n == 1 else n}" for k, n in sorted(c["verdicts"].items()))
            o = c.get("observe") or {}
            if o.get("FAIL"):
                v += " obs-F"
            row += f"{v:16}"
        lines.append(row)
    return "\n".join(lines) + "\n"


def run_grid(run: Run) -> str:
    return grid_text(summarise([run]))


# ------------------------------------------------------------------ selftest

def _obs(scenario, mode, verdict="PASS", detail="", acts=None, seq=None, lat=None, secs=60,
         observe="PASS", missing=()):
    return "DCOBS " + json.dumps({
        "scenario": scenario, "mode": mode, "verdict": verdict, "detail": detail,
        "secs": secs, "observe": observe, "expect_missing": list(missing),
        "acts": acts if acts is not None else {"record": 3, "reconcile": 3, "pass_done": 4,
                                               "record_members": 3, "display_churn_end": 6},
        "seq": seq if seq is not None else ["record_members", "record", "settle", "reconcile",
                                            "pass_done:Back"] * 3,
        "lat": lat if lat is not None else {"back_ms": [40, 60, 52], "churn_ms": [700, 900]},
        "mid_churn_writes": 4, "faults": [], "new": False,
    })


def _runlog(version="rift 0.5.10-plus.9+abc", size="2147x1168", cells=None) -> str:
    meta = {"harness": "display-churn", "command": "matrix", "version": version,
            "displays": [f"1 {size}@0,0 main=1 builtin=0 active=1"],
            "started": "2026-11-22T10:00:00Z"}
    rows = cells if cells is not None else [
        _obs("plain-replug", m) for m in MODES] + [_obs("short-unplug", "spaces")]
    return "\n".join([version, "DCRUN " + json.dumps(meta)] + rows) + "\n"


PLAIN_MATRIX = """
########## displaced_windows = spaces ##########
  baseline: 5 window(s), 5 tiled
    (reset: rift restarted; re-tiled 5)
  PASS   plain-replug                 95s
    (reset: rift restarted)
  FAIL   short-unplug                 61s
         short-unplug: windows that shared a desktop no longer do
      before: Safari+Safari | TextEdit+TextEdit+TextEdit
      after:  Safari | Safari+TextEdit+TextEdit+TextEdit
    (reset: rift restarted)

########## displaced_windows = float ##########
  baseline: 5 window(s), 5 tiled
  PASS   plain-replug                 90s
  ERROR  short-unplug                 3s
         KeyError: 'uuid'

(displaced_windows put back to spaces)

=== matrix ===
scenario                      spaces    float     tile
"""

PLAIN_RUN = """baseline: Apple Virtual(id=1 space=4)
--- hot-swap ---
    (reset: rift restarted)
      overlap for 0.42s: TextEdit 3 and TextEdit 4 overlap by 10x10px from +2.0s
    FAIL (88s)
    hot-swap to B: tiled window(s) came back floating: TextEdit 77 (desktop 4 -> 9)
    trace: /Users/vm/rift-harness/traces/hot-swap.trace
--- commute ---
    PASS (201s)

=== summary ===
  FAIL   hot-swap                     88s
  PASS   commute                      201s
"""


def selftest() -> int:
    """Every kind of finding, provoked on purpose, and silence where nothing
    changed. A parity tool that cannot report a regression is worse than
    none: it turns every run into a pass."""
    failures = []

    def expect(cond, what):
        print(f"  {'ok  ' if cond else 'FAIL'} {what}")
        if not cond:
            failures.append(what)

    tmp = tempfile.mkdtemp(prefix="dc-parity-")

    def write(name, text):
        p = os.path.join(tmp, name)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    base_log = write("base.log", _runlog())
    out = os.path.join(tmp, "baseline", "v")
    record_baseline(load(base_log), out=out)
    summary, _ = load_baseline(out)
    meta = {"display": summary["display"]}

    def findings_for(text):
        runs = parse_text(text, "selftest")
        f, refusal = judge(summary["cells"], meta, runs[0])
        return f or [], refusal

    same, _ = findings_for(_runlog())
    expect(not same, f"an identical run has no findings ({same})")

    cells = [_obs("plain-replug", "spaces", "FAIL",
                  "plain-replug: windows that shared a desktop no longer do\n      before: x")] + \
            [_obs("plain-replug", m) for m in ("float", "tile")] + [_obs("short-unplug", "spaces")]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any(x.severity == "regression" and "grouping" in x.what for x in f),
           "a verdict that always passed and now fails is a regression, with its invariant")

    acts = {"record": 3, "pass_done": 4, "record_members": 3, "display_churn_end": 6}
    cells = [_obs("plain-replug", "spaces", acts=acts)] + \
            [_obs("plain-replug", m) for m in ("float", "tile")] + [_obs("short-unplug", "spaces")]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any(x.severity == "regression" and "`reconcile` went missing" in x.what for x in f),
           "a core act every baseline run had, now gone, is a regression")

    seq = ["record_members", "record", "settle", "reconcile"]
    cells = [_obs("plain-replug", "spaces", seq=seq)] + \
            [_obs("plain-replug", m) for m in ("float", "tile")] + [_obs("short-unplug", "spaces")]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any("pass_done:Back" in x.what and x.severity == "regression" for x in f),
           "a return that never finished (no pass_done:Back) is a regression")

    cells = [_obs("plain-replug", "spaces", lat={"back_ms": [3050], "churn_ms": [800]})] + \
            [_obs("plain-replug", m) for m in ("float", "tile")] + [_obs("short-unplug", "spaces")]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any(x.severity == "review" and "back_ms" in x.what for x in f),
           "a convergence time outside its band is a finding to review")

    cells = [_obs("plain-replug", "spaces", observe="FAIL", missing=["record_arrival"])] + \
            [_obs("plain-replug", m) for m in ("float", "tile")] + [_obs("short-unplug", "spaces")]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any(x.severity == "regression" and "observe" in x.what for x in f),
           "an observe verdict that passed and now fails is a regression")

    a = dict(json.loads(_obs("plain-replug", "spaces")[6:])["acts"], record_give_up=1)
    cells = [_obs("plain-replug", "spaces", acts=a)] + \
            [_obs("plain-replug", m) for m in ("float", "tile")] + [_obs("short-unplug", "spaces")]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any("record_give_up" in x.what and "appeared" in x.what for x in f),
           "an act no baseline run had is reported when it appears")

    cells = [_obs(*k) for k in (("plain-replug", "spaces"), ("plain-replug", "float"),
                                ("plain-replug", "tile"))]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any("not in this run" in x.what and x.scenario == "short-unplug" for x in f),
           "a cell the baseline had and the run lacks is reported")

    _, refusal = findings_for(_runlog(size="1216x800"))
    expect(bool(refusal), "runs on different display sizes are refused")

    runs = parse_text(PLAIN_MATRIX, "plain")
    cells = runs[0].cells if runs else {}
    expect(cells.get(("plain-replug", "spaces"), {}).get("verdict") == "PASS"
           and cells.get(("short-unplug", "spaces"), {}).get("verdict") == "FAIL"
           and cells.get(("short-unplug", "float"), {}).get("verdict") == "ERROR",
           "a plain chaos.py matrix log is read per mode")
    expect(cells.get(("short-unplug", "spaces"), {}).get("invariant") == "grouping"
           and "after:" in cells.get(("short-unplug", "spaces"), {}).get("detail", ""),
           "a plain log's failure text is attached and classified")
    runs = parse_text(PLAIN_RUN, "plain-run")
    cells = runs[0].cells if runs else {}
    expect(cells.get(("hot-swap", "spaces"), {}).get("invariant") == "tiled-stayed-tiled"
           and cells.get(("commute", "spaces"), {}).get("verdict") == "PASS",
           "a plain chaos.py run log is read, its failure classified")

    crashed = json.loads(_obs("short-unplug", "spaces")[6:])
    crashed["rift_alive"] = False
    cells = [_obs("plain-replug", m) for m in MODES] + ["DCOBS " + json.dumps(crashed)]
    f, _ = findings_for(_runlog(cells=cells))
    expect(any(x.severity == "regression" and "crashed" in x.what for x in f),
           "a scenario after which rift was not running is a regression")

    vmab = ("guest load before the run: 1.2\nbaseline: 5 window(s), 5 tiled\n"
            "=== matrix ===\nscenario                      spaces    float     tile\n"
            "plain-replug                  PASS      FAIL      PASS\n"
            "short-unplug                  PASS      PASS      ERROR\n"
            "scripting addition during the run: 0 Dock restart(s)\n")
    runs = parse_text(vmab, "vm-ab")
    cells = runs[0].cells if runs else {}
    expect(cells.get(("plain-replug", "float"), {}).get("verdict") == "FAIL"
           and cells.get(("short-unplug", "tile"), {}).get("verdict") == "ERROR"
           and len(cells) == 6, "vm-ab's own matrix table is read when it is all there is")

    noisy = os.path.join(tmp, "baseline", "noisy")
    two = [_obs("plain-replug", "spaces", "FAIL", "x: tiled windows overlap by 9x9px")]
    record_baseline(load(base_log) + parse_text(_runlog(cells=two), "two"), out=noisy)
    s2, _ = load_baseline(noisy)
    f, _ = judge(s2["cells"], {"display": s2["display"]}, parse_text(_runlog(cells=two), "x")[0])
    expect(any(x.severity == "noise" for x in f) and not any(
        x.severity == "regression" and x.scenario == "plain-replug" and "verdict" in x.what
        for x in f), "a cell the baseline saw both ways is noise, not a regression")

    print(f"\n{'selftest passed' if not failures else 'SELFTEST FAILED'}: "
          f"{len(failures)} of the checks above did not hold")
    return 1 if failures else 0


# ---------------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--baseline", nargs="+", metavar="LOG")
    ap.add_argument("--check", metavar="LOG")
    ap.add_argument("--compare", nargs=2, metavar=("A", "B"))
    ap.add_argument("--show", metavar="LOG_OR_DIR")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--against", metavar="DIR", help="baseline directory for --check")
    ap.add_argument("--version", help="baseline version name, when the logs do not say")
    ap.add_argument("--out", help="write the baseline here instead of baseline/<version>/")
    ap.add_argument("--force", action="store_true", help="compare across display sizes")
    ap.add_argument("--ran-only", action="store_true",
                    help="judge only the cells the run has: a partial run against a full baseline")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if args.baseline:
        runs = [r for p in args.baseline for r in load(p)]
        if not runs:
            print("no runs in those logs", file=sys.stderr)
            return 2
        path = record_baseline(runs, out=args.out, version=args.version)
        print(f"recorded {len(runs)} run(s) into {os.path.relpath(path)}")
        with open(os.path.join(path, "grid.txt")) as fh:
            print(fh.read())
        return 0
    if args.check or args.compare:
        if args.compare:
            base_runs = load(args.compare[0])
            summary = {"cells": summarise(base_runs),
                       "display": next((r.display_size() for r in base_runs), None),
                       "version": base_runs[0].version if base_runs else "?"}
            runs = load(args.compare[1])
            label = args.compare[0]
        else:
            where = args.against or newest_baseline()
            if not where:
                print("no baseline recorded yet; run --baseline first", file=sys.stderr)
                return 2
            summary, _ = load_baseline(where)
            runs = load(args.check)
            label = os.path.relpath(where)
        if not runs:
            print("no runs in that log", file=sys.stderr)
            return 2
        status = 0
        for run in runs:
            print(f"{run.version} ({run.display_size()}) against {summary.get('version')} "
                  f"({summary.get('display')}) from {label}")
            if run.version == summary.get("version"):
                print("  (the same version on both sides: this measures the noise, not a change)")
            findings, refusal = judge(summary["cells"], {"display": summary.get("display")},
                                      run, force=args.force, ran_only=args.ran_only)
            if refusal:
                print(f"  {refusal}")
                return 3
            status = max(status, report(findings))
        return status
    if args.show:
        if os.path.isdir(args.show):
            summary, _ = load_baseline(args.show)
            print(grid_text(summary["cells"]))
        else:
            runs = load(args.show)
            if not runs:
                print("no scenario cells in that log (an `explore` run, or a run that died "
                      "before its first scenario)")
            for run in runs:
                print(f"{run.version} ({run.display_size()}), {len(run.cells)} cell(s)")
                print(run_grid(run))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
