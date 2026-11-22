#!/usr/bin/env python3
"""Assertions for the standby-lock hardware recordings (HARDWARE.md).

Each case is `traces/<case>.spec.json`, next to the recording it judges
(`traces/<case>.trace`, from `rift execute trace start`) and, for most cases,
a state sidecar (`traces/<case>.state.json`) captured with `capture` just
before and after the recording. A spec names points in the trace, in order,
each within a time window of an earlier one; lines that must not appear
between two points; relations between two recorded snapshots; and how to
judge the sidecar.

  spec.py list
  spec.py capture <case> before|after       read-only `rift query` calls, on the Mac being recorded
  spec.py check <case> [--until-ms N] [--json]
  spec.py check --spec FILE --trace FILE [--state FILE] [--until-ms N] [--json]
  spec.py selftest

`--until-ms` is the replay's divergence point: nothing at or after it is
judged, and a point whose window reaches past it without having matched is
UNJUDGED, not missing. A recording is open-loop (docs/tracing.md); what it
proves stops where a replay parts from it.

Verdicts: INVALID when a precondition point or relation fails (the recording
did not capture the case); FAIL when a required point is missing, a forbidden
line appears, a guard relation fails or the sidecar judge finds a failure;
PASS otherwise. Points marked "optional" only ever produce notes.
"""
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.dont_write_bytecode = True
TRACES = os.path.join(HERE, "traces")
INF = float("inf")


# ------------------------------------------------------------------ lines

class Line:
    __slots__ = ("index", "ms", "type", "name", "data")

    def __init__(self, index, ms, type_, name, data):
        self.index, self.ms, self.type, self.name, self.data = index, ms, type_, name, data


def parse_lines(lines) -> list:
    """Ev, Act, Sys and Out lines of a `trace start` recording or a flight
    dump. Header lines (config, layout, Windows, Transactions, Flight) carry
    no time and are skipped."""
    out = []
    for raw in lines:
        if raw.startswith("Ev "):
            head, _, rest = raw[3:].partition(" ")
            try:
                ms, payload = int(head), json.loads(rest)
            except ValueError:
                continue
            if isinstance(payload, str):
                name, data = payload, None
            elif isinstance(payload, dict) and payload:
                name = next(iter(payload))
                data = payload[name]
            else:
                continue
            out.append(Line(len(out), ms, "Ev", name, data))
        elif raw.startswith(("Act ", "Sys ", "Out ")):
            try:
                j = json.loads(raw[4:])
            except ValueError:
                continue
            kind = raw[:3]
            name = j.get("kind") if kind in ("Act", "Sys") else "Out"
            out.append(Line(len(out), int(j.get("ms") or 0), kind, name, j))
    return out


def load_trace(path: str) -> list:
    with open(path, errors="replace") as fh:
        return parse_lines(fh)


# --------------------------------------------------------------- matching

def get_path(data, path: str):
    """`a.b.0` walks dicts and lists; a trailing `#` is the length of what is
    there; an empty path is the value itself. Missing is None."""
    count = path.endswith("#")
    if count:
        path = path[:-1]
    value = data
    for part in [p for p in path.split(".") if p != ""]:
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.lstrip("-").isdigit():
            i = int(part)
            value = value[i] if -len(value) <= i < len(value) else None
        else:
            return None
        if value is None:
            return None
    if count:
        return len(value) if isinstance(value, (list, dict, str)) else 0
    return value


def resolve(expected, ctx):
    if isinstance(expected, dict) and set(expected) == {"pid_of"}:
        return ctx["pids"].get(expected["pid_of"])
    return expected


def holds(value, expected, ctx) -> bool:
    if isinstance(expected, dict) and expected and set(expected) != {"pid_of"}:
        for op, want in expected.items():
            want = resolve(want, ctx)
            try:
                ok = {
                    ">": lambda: value is not None and value > want,
                    ">=": lambda: value is not None and value >= want,
                    "<": lambda: value is not None and value < want,
                    "<=": lambda: value is not None and value <= want,
                    "!=": lambda: value != want,
                    "==": lambda: value == want,
                    "in": lambda: value in want,
                    "contains": lambda: want in (value or []),
                    "has_key": lambda: isinstance(value, dict) and want in value,
                    "&": lambda: isinstance(value, int) and bool(value & int(want)),
                }[op]()
            except (KeyError, TypeError):
                return False
            if not ok:
                return False
        return True
    return value == resolve(expected, ctx)


def matches(line: Line, match: dict, ctx) -> bool:
    want = match.get("line")
    if want and line.type not in (want if isinstance(want, list) else [want]):
        return False
    if "event" in match and line.name != match["event"]:
        return False
    if "kind" in match and line.name != match["kind"]:
        return False
    for path, expected in (match.get("where") or {}).items():
        if not holds(get_path(line.data, path), expected, ctx):
            return False
    return True


def context(lines: list) -> dict:
    pids = {}
    for line in lines:
        if line.type == "Ev" and line.name == "ApplicationLaunched" and isinstance(line.data, dict):
            bundle = ((line.data.get("info") or {}).get("bundle_id"))
            if bundle and bundle not in pids:
                pids[bundle] = line.data.get("pid")
    return {"pids": pids}


# --------------------------------------------------------------- relations

def screens_of(line: Line) -> dict:
    return {s.get("display_uuid"): s.get("space") for s in (line.data or {}).get("screens") or []}


def windows_per_display(line: Line) -> dict:
    """Display uuid -> the windows on the desktop it shows, from the
    snapshot's own `active_window_spaces`."""
    shown = {space: uuid for uuid, space in screens_of(line).items() if space is not None}
    out = {}
    for wid, space in ((line.data or {}).get("active_window_spaces") or {}).items():
        if space in shown:
            out.setdefault(shown[space], set()).add(str(wid))
    return out


def removal_between(lines, a: Line, b: Line) -> bool:
    for line in lines[a.index + 1:b.index]:
        if line.type == "Act" and line.name == "display_reconfig":
            flags = get_path(line.data, "detail.1")
            if isinstance(flags, int) and flags & 0x20:
                return True
        if line.type == "Ev" and line.name == "SpaceStateChanged":
            if set(screens_of(a)) & set(screens_of(b)) - set(screens_of(line)):
                return True
    return False


def relation(kind: str, lines, a: Line, b: Line, opts: dict) -> tuple:
    """(ok, text) for a relation between two SpaceStateChanged points."""
    if kind != "switch_lands":
        for p in (a, b):
            if p.type != "Ev" or p.name != "SpaceStateChanged":
                return False, f"{kind}: this relation needs two SpaceStateChanged points"
    if kind == "new_desktop_at_return":
        ia, ib = (a.data.get("display_space_ids") or {}), (b.data.get("display_space_ids") or {})
        fresh = [u for u in set(ia) & set(ib) if ia[u] and ib[u] and not set(ia[u]) & set(ib[u])]
        if not removal_between(lines, a, b):
            return False, "no display was reported removed between the two snapshots"
        if not fresh:
            return False, ("no display came back on a new desktop: every display listed at both "
                           "ends shares a desktop id across them")
        return True, f"display(s) {', '.join(u[:8] for u in sorted(fresh))} came back on new desktops"
    if kind == "same_display_membership":
        wa, wb = windows_per_display(a), windows_per_display(b)
        moved = []
        for uuid in sorted(set(wa) & set(screens_of(b))):
            gone = sorted(wa[uuid] - wb.get(uuid, set()))
            if gone:
                where = {w: next((u[:8] for u, ws in wb.items() if w in ws), "no shown desktop") for w in gone}
                moved.append(f"display {uuid[:8]} lost {', '.join(f'{w} (now {where[w]})' for w in gone)}")
        if moved:
            return False, "; ".join(moved)
        return True, "every window shown before is shown on the same display after"
    if kind == "lid_cycle":
        # Whatever the lid did, it left a mark between the two snapshots: a
        # wake (the Mac slept), a snapshot with fewer screens (the built-in
        # went dark in clamshell mode), or the pseudo managed display that a
        # lid close reports, which owns every desktop and is never a screen.
        n = len(screens_of(a))
        for line in lines[a.index + 1:b.index]:
            if line.type == "Ev" and line.name == "SystemWoke":
                return True, "a wake between the two snapshots"
            if line.type == "Ev" and line.name == "SpaceStateChanged":
                screens = set(screens_of(line))
                if len(screens) < n:
                    return True, "a snapshot with fewer screens between them"
                if set((line.data or {}).get("display_space_ids") or {}) - screens:
                    return True, "a desktop owner that is not a screen (the pseudo display) between them"
        return False, "no wake, no lost screen and no pseudo display between the two snapshots"
    if kind == "desktops_unchanged":
        ia, ib = (a.data.get("display_space_ids") or {}), (b.data.get("display_space_ids") or {})
        changed = [f"{u[:8]} {ia.get(u)} -> {ib.get(u)}" for u in sorted(set(ia) | set(ib)) if ia.get(u) != ib.get(u)]
        if changed:
            return False, "desktops changed: " + "; ".join(changed)
        return True, "the same desktops, in the same order"
    if kind == "desktop_renumbered":
        ia, ib = (a.data.get("display_space_ids") or {}), (b.data.get("display_space_ids") or {})
        same_set = set(screens_of(a)) == set(screens_of(b))
        renumbered = [u for u in set(ia) & set(ib) if set(ia[u]) - set(ib[u]) and set(ib[u]) - set(ia[u])]
        if not same_set:
            return False, "the display set changed: this is not a renumbering with the displays unchanged"
        if not renumbered:
            return False, "no desktop was replaced across the two snapshots"
        return True, f"display(s) {', '.join(u[:8] for u in sorted(renumbered))} had a desktop replaced"
    if kind == "switch_lands":
        window = int(opts.get("within_ms", 1500))
        misses, seen = [], 0
        for line in lines[a.index:b.index + 1]:
            if line.name != "sa_focus_space" or line.type not in ("Sys", "Act"):
                continue
            key = line.data.get("key", get_path(line.data, "detail.key"))
            answer = line.data.get("answer", get_path(line.data, "detail.answer"))
            if answer is not True:
                continue
            seen += 1
            after = [l for l in lines[line.index + 1:] if l.type == "Ev" and l.name == "SpaceStateChanged"
                     and line.ms <= l.ms <= line.ms + window]
            if not any(key in ((l.data or {}).get("active_spaces") or []) for l in after):
                misses.append(f"{key} at {line.ms}ms")
        if not seen:
            return False, "no switch through the addition was answered between the two points"
        if misses:
            return False, f"{len(misses)} of {seen} switches did not land on their desktop: {', '.join(misses)}"
        return True, f"all {seen} switches landed on the desktop asked for"
    return False, f"unknown relation {kind}"


# ------------------------------------------------------------- evaluation

def evaluate(spec: dict, lines: list, until_ms=None, state=None) -> dict:
    ctx = context(lines)
    limit = INF if until_ms is None else until_ms
    found, report = {}, {"case": spec.get("case"), "points": [], "forbid": [], "relations": [],
                         "state": [], "notes": [], "unjudged": []}
    invalid, failed = [], []
    for point in spec.get("points") or []:
        pid = point["id"]
        anchor_id = point.get("anchor")
        anchor = found.get(anchor_id) if anchor_id else None
        status, line = None, None
        # `after_all`: the point must also come after each of these, which
        # is how "after both the unlock and the display's return, whichever
        # was later" is said with one anchor.
        later_than = [found.get(i) for i in point.get("after_all") or []]
        if (anchor_id and anchor is None) or any(p is None for p in later_than):
            status = "blocked"
        else:
            lo, hi = point.get("within_ms", [0, None])
            hi = INF if hi is None else hi
            base_ms = anchor.ms if anchor else 0
            start, end = base_ms + lo, base_ms + hi
            candidates = []
            for l in lines:
                if l.ms < start or l.ms > end or l.ms >= limit:
                    continue
                if anchor is not None:
                    if lo >= 0 and (l.index < anchor.index or
                                    (l.index == anchor.index and not point.get("inclusive"))):
                        continue
                    if hi <= 0 and l.index >= anchor.index:
                        continue
                if any(l.index <= p.index for p in later_than):
                    continue
                if matches(l, point["match"], ctx):
                    candidates.append(l)
            if candidates:
                line = candidates[-1] if point.get("occurrence") == "last" else candidates[0]
                status = "ok"
            elif end >= limit:
                status = "unjudged"
            else:
                status = "missing"
        if line is not None:
            found[pid] = line
        entry = {"id": pid, "status": status, "ms": line.ms if line else None,
                 "source": point.get("source", "input"), "why": point.get("why", "")}
        report["points"].append(entry)
        if status == "unjudged":
            report["unjudged"].append(pid)
        elif status in ("missing", "blocked"):
            text = f"point {pid} {status}: {point.get('why', '')}".rstrip(": ")
            if point.get("precondition"):
                invalid.append(text)
            elif point.get("optional"):
                report["notes"].append(text)
            elif status == "missing":
                failed.append(text)
            else:
                report["notes"].append(text)
    for rule in spec.get("forbid") or []:
        if "near" in rule:
            at = found.get(rule["near"])
            if at is None:
                report["forbid"].append({"rule": rule.get("why", ""), "status": "unjudged"})
                continue
            lo_off, hi_off = rule.get("within_ms", [-100, 0])
            lo, hi = at.ms + lo_off, min(at.ms + hi_off, limit)
            offenders = [l for l in lines if lo <= l.ms <= hi and l.index != at.index
                         and matches(l, rule["match"], ctx)]
        else:
            a = found.get(rule["between"][0]) if rule["between"][0] != "start" else None
            b = found.get(rule["between"][1]) if rule["between"][1] != "end" else None
            if rule["between"][0] != "start" and a is None:
                report["forbid"].append({"rule": rule.get("why", ""), "status": "unjudged"})
                continue
            lo = a.ms if a else -INF
            hi = min(b.ms if b else INF, limit)
            offenders = [l for l in lines if lo <= l.ms <= hi and (a is None or l.index > a.index)
                         and (b is None or l.index < b.index) and matches(l, rule["match"], ctx)]
        status = "violated" if offenders else "ok"
        report["forbid"].append({"rule": rule.get("why", ""), "status": status,
                                 "at_ms": [l.ms for l in offenders[:5]]})
        if offenders:
            text = f"forbidden: {rule.get('why', rule['match'])} at {offenders[0].ms}ms"
            (invalid if rule.get("precondition") else failed).append(text)
    for obs in spec.get("observe") or []:
        a = found.get(obs.get("between", ["start", "end"])[0])
        b = found.get(obs.get("between", ["start", "end"])[1])
        lo = a.ms if a else -INF
        hi = min(b.ms if b else INF, limit)
        n = sum(1 for l in lines if lo <= l.ms <= hi and matches(l, obs["match"], ctx))
        report.setdefault("observed", {})[obs["id"]] = n
    for rel in spec.get("relations") or []:
        a, b = found.get(rel["from"]), found.get(rel["to"])
        if a is None or b is None:
            report["relations"].append({"type": rel["type"], "status": "unjudged"})
            if rel.get("precondition") and until_ms is None:
                invalid.append(f"relation {rel['type']}: its points were not found")
            continue
        if b.ms >= limit:
            report["relations"].append({"type": rel["type"], "status": "unjudged"})
            continue
        ok, text = relation(rel["type"], lines, a, b, rel)
        report["relations"].append({"type": rel["type"], "status": "ok" if ok else "failed", "text": text})
        if not ok:
            (invalid if rel.get("precondition") else failed).append(f"relation {rel['type']}: {text}")
    judge = (spec.get("state") or {}).get("judge")
    if judge and state is not None:
        report["state"] = judge_state(judge, state)
        failed.extend(f"state: {t}" for t in report["state"])
    elif judge:
        report["notes"].append(f"no state sidecar: the {judge} judge was not run")
    report["invalid"], report["failed"] = invalid, failed
    report["verdict"] = "INVALID" if invalid else ("FAIL" if failed else "PASS")
    return report


# ------------------------------------------------------------- the sidecar

def _rift_cli():
    exe = os.environ.get("RIFT_CLI") or shutil.which("rift") or shutil.which("rift-cli")
    if not exe:
        sys.exit("spec.py: no rift on PATH (set RIFT_CLI)")
    return exe


def _query(exe, *args):
    out = subprocess.run([exe, "query", *args], capture_output=True, text=True, timeout=30).stdout
    try:
        return json.loads(out) if out.strip() else None
    except ValueError:
        return None


def take_state() -> dict:
    """A snapshot of every window on every desktop and every shown tree, in
    the shape `run.judge_return` reads (chaos's, with every app counted)."""
    sys.path.insert(0, HERE)
    import run  # noqa: E402  (brings chaos for the tree walk)
    exe = _rift_cli()
    run.chaos.CLI = exe
    displays = _query(exe, "displays") or []
    windows, shapes = {}, {}
    for sid in run.chaos.all_space_ids(displays):
        for w in _query(exe, "windows", "--space-id", str(sid)) or []:
            wid = w.get("id") or {}
            ident = str(w.get("window_server_id") or f"{wid.get('pid')}:{wid.get('idx')}")
            fr = w.get("frame") or {}
            windows[ident] = [sid, w.get("app_name") or "?", run.chaos.is_tiled(w),
                              [round(fr.get("origin", {}).get("x", 0)), round(fr.get("origin", {}).get("y", 0)),
                               round(fr.get("size", {}).get("width", 0)), round(fr.get("size", {}).get("height", 0))],
                              [0, 0]]
        shapes[str(sid)] = run.chaos.tree_shape(sid)
    return {"displays": displays, "windows": windows, "shapes": shapes}


def _thaw(snap: dict) -> dict:
    return {
        "displays": snap.get("displays") or [],
        "windows": {k: tuple(v) for k, v in (snap.get("windows") or {}).items()},
        "shapes": {int(k): v for k, v in (snap.get("shapes") or {}).items()},
    }


def judge_state(judge: str, state: dict) -> list:
    sys.path.insert(0, HERE)
    import run  # noqa: E402
    if "before" not in state or "after" not in state:
        return ["the sidecar needs both a before and an after capture"]
    before, after = _thaw(state["before"]), _thaw(state["after"])
    if judge == "return":
        return run.judge_return(before, after, "after")
    if judge == "grouping":
        try:
            run.chaos.check_windows(before["windows"], after["windows"], "after")
        except run.chaos.Violation as exc:
            return [str(exc)]
        return []
    return [f"unknown state judge {judge}"]


def capture(case: str, phase: str) -> int:
    if phase not in ("before", "after"):
        sys.exit("spec.py capture <case> before|after")
    path = os.path.join(TRACES, f"{case}.state.json")
    state = {}
    if os.path.exists(path) and phase == "after":
        with open(path) as fh:
            state = json.load(fh)
    state[phase] = take_state()
    state.setdefault("captured", {})[phase] = __import__("time").strftime("%Y-%m-%dT%H:%M:%S%z")
    os.makedirs(TRACES, exist_ok=True)
    with open(path, "w") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
        fh.write("\n")
    print(f"spec.py: {phase} state of {len(state[phase]['windows'])} window(s) on "
          f"{len(state[phase]['displays'])} display(s) -> {os.path.relpath(path)}")
    return 0


def check(spec_path: str, trace_path: str, state_path, until_ms, as_json: bool) -> int:
    with open(spec_path) as fh:
        spec = json.load(fh)
    if not os.path.exists(trace_path):
        print(f"spec.py: no recording at {trace_path} (HARDWARE.md says how to make one)")
        return 2
    state = None
    if state_path and os.path.exists(state_path):
        with open(state_path) as fh:
            state = json.load(fh)
    report = evaluate(spec, load_trace(trace_path), until_ms, state)
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"{report['case']}: {report['verdict']}" + (f" (judged up to {until_ms}ms)" if until_ms is not None else ""))
        for p in report["points"]:
            print(f"  point {p['id']:20} {p['status']:9} {'' if p['ms'] is None else str(p['ms']) + 'ms'}")
        for r in report["relations"]:
            print(f"  relation {r['type']:30} {r['status']}  {r.get('text', '')}")
        for f in report["forbid"]:
            print(f"  forbid {f['status']:9} {f['rule']}")
        for name, n in sorted((report.get("observed") or {}).items()):
            print(f"  observed {name:28} {n}")
        for t in report["invalid"] + report["failed"] + report["notes"]:
            print(f"  - {t}")
    return {"PASS": 0, "FAIL": 1}.get(report["verdict"], 2)


# ---------------------------------------------------------------- selftest

def selftest(expect) -> list:
    """The evaluator fails when it should. `expect(label, got, want_truthy)`
    is run.py's reporter; returns the labels that misbehaved."""
    problems = []

    def check_(label, got, want):
        before = len(problems)
        expect(label, got, want)
        return before

    def ssc(ms, screens, ids, windows):
        return (f'Ev {ms} ' + json.dumps({"SpaceStateChanged": {
            "screens": [{"display_uuid": u, "space": s} for u, s in screens],
            "display_space_ids": ids, "active_window_spaces": windows,
            "space_remaps": [], "active_spaces": [s for _, s in screens]}}))

    lw = 'Ev 0 {"ApplicationLaunched":{"pid":171,"info":{"bundle_id":"com.apple.loginwindow"}}}'
    te = 'Ev 0 {"ApplicationLaunched":{"pid":500,"info":{"bundle_id":"com.apple.TextEdit"}}}'
    good = [lw, te,
            ssc(10, [("L", 4), ("X", 13)], {"L": [4], "X": [13]}, {"1": 4, "2": 13}),
            'Ev 1000 {"ApplicationGloballyActivated":171}',
            'Act {"ms":5000,"src":"main","kind":"display_reconfig","detail":[2,32]}',
            'Act {"ms":9000,"src":"main","kind":"display_reconfig","detail":[3,16]}',
            'Ev 9500 {"ApplicationGloballyActivated":500}',
            ssc(9800, [("L", 4), ("X", 31)], {"L": [4], "X": [31]}, {"1": 4, "2": 4}),
            'Act {"ms":9900,"src":"reactor","kind":"pass_done","detail":["Back",1]}',
            ssc(12000, [("L", 4), ("X", 31)], {"L": [4], "X": [31]}, {"1": 4, "2": 31})]
    spec = {
        "case": "t",
        "points": [
            {"id": "lock", "match": {"line": "Ev", "event": "ApplicationGloballyActivated",
                                     "where": {"": {"pid_of": "com.apple.loginwindow"}}}, "precondition": True},
            {"id": "before", "anchor": "lock", "within_ms": [-60000, 0], "occurrence": "last",
             "match": {"line": "Ev", "event": "SpaceStateChanged", "where": {"screens#": {">=": 2}}}},
            {"id": "unlock", "anchor": "lock", "within_ms": [0, None],
             "match": {"line": "Ev", "event": "ApplicationGloballyActivated",
                       "where": {"": {"!=": {"pid_of": "com.apple.loginwindow"}}}}},
            {"id": "back", "anchor": "unlock", "within_ms": [0, 5000], "source": "decision",
             "match": {"line": "Act", "kind": "pass_done", "where": {"detail.0": "Back"}}},
            {"id": "settled", "anchor": "unlock", "within_ms": [0, 30000], "occurrence": "last",
             "match": {"line": "Ev", "event": "SpaceStateChanged"}},
        ],
        "forbid": [{"between": ["lock", "settled"], "why": "no give-up",
                    "match": {"line": "Act", "kind": "record_give_up"}}],
        "relations": [{"type": "new_desktop_at_return", "from": "before", "to": "settled", "precondition": True},
                      {"type": "same_display_membership", "from": "before", "to": "settled"}],
    }
    r = evaluate(spec, parse_lines(good))
    check_("a recording that has everything passes", r["verdict"] != "PASS", False)
    r = evaluate(spec, parse_lines(good[:-1] + [ssc(12000, [("L", 4), ("X", 31)], {"L": [4], "X": [31]},
                                                     {"1": 4, "2": 4})]))
    check_("windows left on the built-in (issue 633) FAIL the membership relation",
           r["verdict"] == "FAIL" and any("same_display_membership" in t for t in r["failed"]), True)
    same_id = [l.replace('"X": [31]', '"X": [13]') for l in good]
    r = evaluate(spec, parse_lines(same_id))
    check_("a return on the old desktop id is INVALID, not a pass", r["verdict"] == "INVALID", True)
    no_back = [l for l in good if "pass_done" not in l]
    r = evaluate(spec, parse_lines(no_back))
    check_("a missing decision point FAILs", r["verdict"] == "FAIL", True)
    r = evaluate(spec, parse_lines(no_back), until_ms=9600)
    check_("... but is UNJUDGED past the divergence point", "back" in r["unjudged"] and r["verdict"] != "FAIL", True)
    gave_up = good[:6] + ['Act {"ms":9200,"src":"reactor","kind":"record_give_up","detail":["X",1]}'] + good[6:]
    r = evaluate(spec, parse_lines(gave_up))
    check_("a forbidden line between two points FAILs", r["verdict"] == "FAIL", True)
    no_lock = [l for l in good if "ApplicationGloballyActivated\":171" not in l]
    r = evaluate(spec, parse_lines(no_lock))
    check_("a recording with no lock in it is INVALID", r["verdict"] == "INVALID", True)
    late = [l.replace('"ms":9900', '"ms":15900') for l in good]
    r = evaluate(spec, parse_lines(late))
    check_("a decision outside its window FAILs", r["verdict"] == "FAIL", True)
    lands = ['Sys {"ms":100,"kind":"sa_focus_space","key":31,"answer":true}',
             ssc(140, [("L", 4), ("X", 31)], {"L": [4], "X": [31]}, {}),
             'Sys {"ms":900,"kind":"sa_focus_space","key":13,"answer":true}',
             ssc(950, [("L", 4), ("X", 13)], {"L": [4], "X": [13, 31]}, {})]
    lines = parse_lines(lands)
    ok, _ = relation("switch_lands", lines, lines[0], lines[-1], {})
    check_("switches that land on their desktop pass switch_lands", ok, True)
    missed = lands[:3] + [ssc(950, [("L", 4), ("X", 4)], {"L": [4], "X": [13, 31]}, {})]
    lines = parse_lines(missed)
    ok, text = relation("switch_lands", lines, lines[0], lines[-1], {})
    check_("a switch that lands one desktop off fails switch_lands", ok, False)
    near = {"case": "n", "points": [
        {"id": "ret", "match": {"line": "Act", "kind": "reconcile"}}],
        "forbid": [{"near": "ret", "within_ms": [-150, 0], "why": "settle in the return's report",
                    "match": {"line": "Act", "kind": "settle"}}]}
    both = ['Act {"ms":1000,"src":"reactor","kind":"settle","detail":[0,1]}',
            'Act {"ms":1040,"src":"reactor","kind":"reconcile","detail":[1,1,0,1]}']
    check_("a settle 40 ms before the return (DC-21) is forbidden",
           evaluate(near, parse_lines(both))["verdict"] == "FAIL", True)
    apart = [both[0].replace('"ms":1000', '"ms":200'), both[1]]
    check_("... and one well before it is not", evaluate(near, parse_lines(apart))["verdict"] == "PASS", True)
    incl = {"case": "i", "points": [
        {"id": "a", "match": {"line": "Ev", "event": "SpaceStateChanged"}},
        {"id": "b", "anchor": "a", "within_ms": [0, 100], "inclusive": True, "occurrence": "last",
         "match": {"line": "Ev", "event": "SpaceStateChanged"}}]}
    check_("an inclusive point may be its anchor's own line",
           evaluate(incl, parse_lines([ssc(5, [("L", 4)], {"L": [4]}, {})]))["verdict"] == "PASS", True)
    lid = [ssc(5, [("L", 4), ("X", 13)], {"L": [4], "X": [13]}, {}),
           ssc(900, [("X", 13)], {"78D9F424-D287-45B1-8F2A-89A48675ADA6": [4, 13]}, {}),
           ssc(5000, [("L", 4), ("X", 13)], {"L": [4], "X": [13]}, {})]
    lines = parse_lines(lid)
    check_("a lost screen between two snapshots is a lid cycle",
           relation("lid_cycle", lines, lines[0], lines[2], {})[0], True)
    lines = parse_lines([lid[0], lid[2]])
    check_("two snapshots with nothing between them are not",
           relation("lid_cycle", lines, lines[0], lines[1], {})[0], False)
    check_("get_path reads lengths and indexes",
           get_path({"a": [1, {"b": [5, 6]}]}, "a.1.b#") == 2 and get_path({"a": [7]}, "a.0") == 7, True)
    check_("the & operator tests flag bits", holds(0x30, {"&": 0x20}, {"pids": {}}) and not holds(0x10, {"&": 0x20}, {"pids": {}}), True)
    for name in sorted(os.listdir(TRACES)) if os.path.isdir(TRACES) else []:
        if name.endswith(".spec.json"):
            with open(os.path.join(TRACES, name)) as fh:
                try:
                    s = json.load(fh)
                    ok = isinstance(s.get("points"), list) and all("id" in p and "match" in p for p in s["points"])
                except ValueError:
                    ok = False
            check_(f"{name} is a well-formed spec", ok, True)
    return problems


def main(argv: list) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "list":
        for name in sorted(os.listdir(TRACES)):
            if name.endswith(".spec.json"):
                case = name[:-len(".spec.json")]
                with open(os.path.join(TRACES, name)) as fh:
                    s = json.load(fh)
                have = os.path.exists(os.path.join(TRACES, f"{case}.trace"))
                print(f"  {case:28} {', '.join(s.get('covers', [])):24} "
                      f"{'recorded' if have else 'not recorded yet'}")
        return 0
    if cmd == "capture" and len(rest) == 2:
        return capture(rest[0], rest[1])
    if cmd == "selftest":
        bad = []

        def expect(label, got, want):
            ok = bool(got) == want
            print(f"  {'ok  ' if ok else 'BAD '} {label}")
            if not ok:
                bad.append(label)
        selftest(expect)
        return 1 if bad else 0
    if cmd == "check":
        until = None
        as_json = "--json" in rest
        rest = [r for r in rest if r != "--json"]
        opts = {}
        i = 0
        while i < len(rest):
            if rest[i] in ("--until-ms", "--spec", "--trace", "--state") and i + 1 < len(rest):
                opts[rest[i]] = rest[i + 1]
                i += 2
            else:
                opts.setdefault("case", rest[i])
                i += 1
        if "--until-ms" in opts:
            until = int(opts["--until-ms"])
        case = opts.get("case")
        spec_path = opts.get("--spec") or os.path.join(TRACES, f"{case}.spec.json")
        trace_path = opts.get("--trace") or os.path.join(TRACES, f"{case}.trace")
        state_path = opts.get("--state") or (os.path.join(TRACES, f"{case}.state.json") if case else None)
        return check(spec_path, trace_path, state_path, until, as_json)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
