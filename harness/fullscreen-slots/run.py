#!/usr/bin/env python3
"""
fullscreen-slots: does a window that leaves the layout for a moment -- native
fullscreen, rift's own fullscreen, minimise, Cmd+H -- come back to its slot?

Harness idea 10 in docs/regression-catalogue.md: the FS entries, the order-in
that beats `SpaceStateChanged` on a desktop switch (FS-05), and a fullscreen
space reading `space: null`. It records what the build in the VM guest does
today, the gaps included, so that the port of upstream's slot preservation
(0677b05, PR 647) can be judged against it. See README.md.

The same file runs in two places. In the guest, under vm-exec, it drives rift:

  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/fullscreen-slots \\
      harness/fullscreen-slots/run.py --baseline --layout bsp --between still,switch
  ... run.py --check --layout bsp      compare with the newest baseline pushed along
  ... run.py --selftest-live           a wrong state on screen has to fail

On the host it never talks to a rift. It queues that same command, writes
what the guest printed into baseline/, and does everything offline:

  python3 harness/fullscreen-slots/run.py --baseline --layout bsp
  python3 harness/fullscreen-slots/run.py --check --layout bsp
  python3 harness/fullscreen-slots/run.py --selftest      # no VM needed
  python3 harness/fullscreen-slots/run.py --ingest LOG    # a saved vm-exec log -> baseline/
  python3 harness/fullscreen-slots/run.py --fetch         # the guest's copies -> baseline/
  python3 harness/fullscreen-slots/run.py --report        # the newest baseline as a table
  python3 harness/fullscreen-slots/run.py --list

Selection: --layout, --action and --between take comma lists, --only takes
scenario names (`bsp.min-tiled.still`). Python 3.9, standard library only:
it has to run in the guest.
"""
from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# vm-exec copies this file to ~/rift-harness/harness/run.py and rsyncs the
# pushed directory beside it, so in the guest the harness's own files are one
# level down; on the host they sit next to the script.
ROOT = (os.path.join(HERE, "fullscreen-slots")
        if os.path.isdir(os.path.join(HERE, "fullscreen-slots", "fixtures")) else HERE)
FIXTURES = os.path.join(ROOT, "fixtures")
BASELINES = os.path.join(ROOT, "baseline")
GUEST_CLI = os.path.expanduser("~/rift-harness/bin/rift-cli")
IN_GUEST = os.path.exists(GUEST_CLI)
# Outside the pushed directory: vm-exec's rsync --delete would remove anything
# written inside it at the next push.
GUEST_OUT = os.path.expanduser("~/rift-harness/out/fullscreen-slots")
# Where the harness's own app (fsapp.m) reads its commands and writes its
# state, one file of each per instance.
CONTROL_DIR = "/tmp/fsslots"
FSAPP = os.path.expanduser("~/rift-harness/bin/fsapp")
SCHEMA = 1

REGRESSION, KNOWN, REVIEW, INFO = "REGRESSION", "KNOWN", "REVIEW", "INFO"
KEYS = {"M": 46, "H": 4, "W": 13, "N": 45, "Q": 12}

chaos = None   # scripts/chaos.py, imported in the guest only


class Abort(Exception):
    """The run cannot go on: the guest is not in a state anything can be measured from."""


class ScenarioError(Exception):
    """The harness could not drive this scenario (a key that never landed, a
    switch that never took). Not a verdict on rift; the scenario is reported as
    not measured."""


def load_matrix() -> dict:
    with open(os.path.join(FIXTURES, "matrix.json")) as fh:
        return json.load(fh)


# ------------------------------------------------------------- scenario names

def all_scenarios(matrix: dict) -> list:
    out = []
    for layout in matrix["layouts"]:
        for action in matrix["action_order"]:
            for between in matrix["betweens"]:
                if f"{action}.{between}" not in matrix["excluded"]:
                    out.append(f"{layout}.{action}.{between}")
    out += list(matrix["extra"])
    return out


def select(matrix: dict, layouts=None, actions=None, betweens=None, only=None) -> list:
    names = []
    for name in all_scenarios(matrix):
        layout, action, between = name.split(".")
        if only and not any(fnmatch.fnmatch(name, pat) for pat in only):
            continue
        if layouts and layout not in layouts:
            continue
        if actions and action not in actions:
            continue
        if betweens and between not in betweens:
            continue
        names.append(name)
    return names


def csv(value):
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


# ----------------------------------------------------------- tree arithmetic
#
# Everything below up to the guest section is pure, so that --selftest can
# judge a doctored recording with exactly the code that judged the real one.

def rect(frame):
    if not isinstance(frame, dict):
        return None
    o, s = frame.get("origin") or {}, frame.get("size") or {}
    return [int(round(o.get("x", 0))), int(round(o.get("y", 0))),
            int(round(s.get("width", 0))), int(round(s.get("height", 0)))]


def leaves(tree) -> list:
    """Left-to-right leaf labels: slot identity, independent of geometry."""
    if tree is None:
        return []
    if isinstance(tree, str):
        return [tree]
    out = []
    for child in tree.get("c") or []:
        out += leaves(child)
    return out


def shape(tree):
    """The tree without its shares: nesting, kinds and who sits where."""
    if tree is None or isinstance(tree, str):
        return tree
    return {"k": tree.get("k"), "c": [shape(c) for c in tree.get("c") or []]}


def shares_close(a, b, tol: float) -> bool:
    if a is None or isinstance(a, str) or b is None or isinstance(b, str):
        return a == b
    if a.get("k") != b.get("k") or len(a.get("c") or []) != len(b.get("c") or []):
        return False
    for x, y in zip(a.get("s") or [], b.get("s") or []):
        if x is None or y is None or abs(x - y) > tol:
            return False
    return all(shares_close(x, y, tol) for x, y in zip(a["c"], b["c"]))


def stack_groups(tree) -> dict:
    """Leaf -> group number for every leaf under a stacked container. A stack
    draws all its members at one frame, so they overlap by design."""
    groups = {}
    count = [0]

    def walk(node, group):
        if node is None:
            return
        if isinstance(node, str):
            if group is not None:
                groups[node] = group
            return
        here = group
        if here is None and str(node.get("k") or "").endswith("_stack"):
            count[0] += 1
            here = count[0]
        for child in node.get("c") or []:
            walk(child, here)

    walk(tree, None)
    return groups


def render(tree) -> str:
    """h[S1:.55 v[S2:.50 h[T1:.50 T2:.50]:.50]:.45] -- for people, not for comparing."""
    if tree is None:
        return "(no tree)"
    if isinstance(tree, str):
        return tree
    kind = str(tree.get("k") or "?")
    short = {"horizontal": "h", "vertical": "v", "horizontal_stack": "hs",
             "vertical_stack": "vs"}.get(kind, kind)
    parts = []
    for child, share in zip(tree.get("c") or [], tree.get("s") or []):
        text = render(child)
        if share is None:
            parts.append(text)
        else:
            parts.append(text + ":" + f"{share:.2f}".lstrip("0"))
    return f"{short}[{' '.join(parts)}]"


def uncovered(area, rects, step: int = 16, grow: int = 4):
    """Share of the tiling area no tiled window covers, and roughly where.

    Each frame is grown by a few points so the 5pt gaps between tiles do not
    count; what is left is a slot nobody fills -- an empty tile on screen."""
    if not area:
        return 0.0, None
    x0, y0, w, h = area
    total = miss = 0
    box = None
    for y in range(y0 + 3, y0 + h - 3, step):
        for x in range(x0 + 3, x0 + w - 3, step):
            total += 1
            if any(rx - grow <= x <= rx + rw + grow and ry - grow <= y <= ry + rh + grow
                   for rx, ry, rw, rh in rects):
                continue
            miss += 1
            box = [x, y, x, y] if box is None else [min(box[0], x), min(box[1], y),
                                                    max(box[2], x), max(box[3], y)]
    return (miss / total if total else 0.0), box


def overlaps(rects: dict, groups: dict, skip=()) -> list:
    out = []
    labels = sorted(rects)
    for i, a in enumerate(labels):
        for b in labels[i + 1:]:
            if a in skip or b in skip:
                continue
            if a in groups and groups.get(b) == groups[a]:
                continue
            ax, ay, aw, ah = rects[a]
            bx, by, bw, bh = rects[b]
            ox = min(ax + aw, bx + bw) - max(ax, bx)
            oy = min(ay + ah, by + bh) - max(ay, by)
            if ox > 2 and oy > 2:
                out.append((a, b, ox, oy))
    return out


# ------------------------------------------------------------------ verdicts

def readable(state) -> bool:
    """The home desktop is on screen and rift gave its tree: geometry on it
    means something. A desktop no display shows is not arranged, and while
    its display shows a fullscreen space `query layout` has nothing to say."""
    return bool(state and state.get("home_shown") and state.get("tree") is not None)


def check_slots(state, tol: int):
    if not readable(state):
        return None
    problems = []
    for label in leaves(state["tree"]):
        if label.startswith("?") or label in (state.get("flags") or {}):
            continue
        live, slot = (state.get("live") or {}).get(label), (state.get("slots") or {}).get(label)
        if live is None:
            problems.append(f"{label} holds a slot but is not on screen")
        elif slot and any(abs(a - b) > tol for a, b in zip(live, slot)):
            problems.append(f"{label} is at {live}, its slot is {slot}")
    return problems


def check_hole(state, fraction: float):
    if not readable(state) or not state.get("area"):
        return None
    rects = [state["live"][l] for l in leaves(state["tree"])
             if not l.startswith("?") and (state.get("live") or {}).get(l)]
    share, box = uncovered(state["area"], rects)
    if share < fraction:
        return []
    return [f"{share:.0%} of the tiling area {state['area']} is covered by no tiled window "
            f"(around {box})"]


def check_overlap(state):
    if not readable(state):
        return None
    tree = state["tree"]
    rects = {l: state["live"][l] for l in leaves(tree)
             if not l.startswith("?") and (state.get("live") or {}).get(l)}
    found = overlaps(rects, stack_groups(tree), skip=tuple(state.get("flags") or {}))
    return [f"{a} and {b} overlap by {ox}x{oy}px" for a, b, ox, oy in found]


def act_outcomes(trace: dict, kind: str = "fullscreen_slot") -> dict:
    out = {}
    for ms, k, label, outcome in (trace or {}).get("acts") or []:
        if k == kind:
            out.setdefault(label, []).append(outcome)
    return out


def judge(rec: dict, matrix: dict):
    """Facts and invariant verdicts from one recorded scenario.

    Pure: it reads only the recording, so the selftest can doctor a real
    recording and judge it again with exactly this code. Invariants are what
    any build has to do (they fail a baseline run too). Facts are what this
    build does, gaps included; --check compares them and calls a change in one
    a regression only when it gets worse."""
    if rec.get("kind") == "order-in":
        return judge_order_in(rec, matrix)
    tol = matrix["tolerance"]
    before, after, away = rec["before"], rec["after"], rec.get("away") or []
    targets, cast = rec["targets"], rec["cast"]
    invariants = []

    def add(ident, problems, what):
        if problems is None:
            return
        invariants.append({"id": ident, "what": what, "ok": not problems, "detail": problems})

    add("I1", [f"{l} is not listed on its desktop" for l in cast if l not in after["windows"]],
        "every window is back on its desktop")
    add("I2", [f"{l} is not on screen" for l in cast if after["live"].get(l) is None]
        + [f"{l} is still in native fullscreen" for l, fs in (rec.get("winfs_after") or {}).items() if fs],
        "nothing left minimised, hidden or fullscreen")
    add("I3", check_slots(after, tol["frame_px"]),
        "the window server has every tiled window in its slot")
    add("I4", check_hole(after, tol["hole_fraction"]), "no empty slot on screen after the return")
    for n, sample in enumerate(away):
        add(f"I4.away{n}", check_hole(sample, tol["hole_fraction"]),
            f"no empty slot on screen while away ({sample.get('label')})")
    add("I5", [f"{s.get('label')}: rift lists {s['displays']} display(s), the window server {s['cg']}"
               for s in [before] + away + [after] if s.get("displays") != s.get("cg")],
        "rift lists every display, also while one shows a fullscreen space")
    bad = set(matrix["bad_outcomes"])
    problems = []
    trace = rec.get("trace") or {}
    churn = (trace.get("marks_ms") or {}).get("between_start") if rec["between"] == "churn" else None
    pairs = {}
    for ms, kind, label, outcome in trace.get("acts") or []:
        if kind != "fullscreen_slot" or label.startswith("?"):
            continue
        if outcome in bad:
            problems.append(f"{label}: {outcome}")
        # A slot replaced while a display change settles walks it off its desktop (FS-06).
        if churn is not None and outcome == "stale slot replaced" and ms >= churn:
            problems.append(f"{label}: stale slot replaced during the churn")
        if outcome == "restored without it; slot kept":
            pairs[label] = pairs.get(label, 0) + 1
    # FS-05's signature: the pair repeating, once per switch.
    problems += [f"{l}: 'restored without it; slot kept' {n} times" for l, n in pairs.items() if n > 1]
    add("I6", problems, "no fullscreen_slot outcome that drops, loses or keeps replaying a slot")
    if "F" in cast:
        p = []
        if not after["windows"].get("F", {}).get("floating"):
            p.append("F is not floating")
        fb, fa = before["live"].get("F"), after["live"].get("F")
        if fb and fa and any(abs(a - b) > tol["frame_px"] for a, b in zip(fa, fb)):
            p.append(f"F moved from {fb} to {fa}")
        add("I7", p, "the float is still floating where it was")
    add("I8", check_overlap(after), "no tiled windows overlap")
    sampler = rec.get("sampler") or {}
    add("I9", [f"{e['what']} for {e['after_mark']}s after the return"
               for e in sampler.get("episodes") or [] if e.get("after_mark", 0) >= tol["persist_s"]],
        "no overlap or empty slot lasting a second after the return")
    add("I10", [f"{l} is still marked {v}" for l, v in (after.get("flags") or {}).items()],
        "no rift fullscreen mark left behind")

    bt, at = before.get("tree"), after.get("tree")
    facts = {
        "before": render(bt),
        "after": render(at),
        "before_leaves": leaves(bt),
        "after_leaves": leaves(at),
        "order_same": leaves(bt) == leaves(at),
        "shape_same": shape(bt) == shape(at),
    }
    facts["shares_same"] = facts["shape_same"] and shares_close(bt, at, tol["share"])
    facts["exact_slot"] = facts["shape_same"] and facts["shares_same"]
    facts["moved"] = sorted(l for l in leaves(bt) if l in leaves(at)
                            and leaves(bt).index(l) != leaves(at).index(l))
    facts["targets_tiled_after"] = {l: after["windows"].get(l, {}).get("tiled") for l in targets}
    facts["floating_after"] = sorted(l for l, w in after["windows"].items() if w.get("floating"))
    kept = {}
    for label in targets:
        seen = [label in leaves(s.get("tree")) for s in away if s.get("tree") is not None]
        kept[label] = None if not seen else all(seen)
    facts["leaf_kept_while_away"] = kept
    facts["away_trees"] = [render(s.get("tree")) if s.get("tree") is not None
                           else (s.get("layout_message") or "unreadable") for s in away]
    facts["away_display_space"] = ["null" if s.get("home_display_space") is None
                                   else ("home" if s.get("home_shown") else "other")
                                   for s in away]
    facts["slot_acts"] = {l: v for l, v in act_outcomes(trace).items() if not l.startswith("?")}
    others = {}
    for kind in ("hidden_tile_untiled", "native_tab", "layout_stale_cache"):
        got = {l: v for l, v in act_outcomes(trace, kind).items() if not l.startswith("?")}
        if got:
            others[kind] = got
    facts["other_acts"] = others
    facts["fullscreen_spaces_while_away"] = [s.get("fullscreen_spaces") for s in away]
    return facts, invariants


def judge_order_in(rec: dict, matrix: dict):
    """FS-05: after a tiled window has been to the other desktop and back,
    switching desktops must not move a single tile."""
    tol = matrix["tolerance"]
    cycles = rec.get("cycles") or []
    settled = rec.get("settled_home") or {}
    want = leaves(settled.get("tree"))
    invariants = []

    def add(ident, problems, what):
        if problems is not None:
            invariants.append({"id": ident, "what": what, "ok": not problems, "detail": problems})

    add("O1", [f"switch {n + 1}: {c['leaves']} after {want}" for n, c in enumerate(cycles)
               if c.get("leaves") != want] or ([] if cycles else ["no switch was measured"]),
        "switching desktops leaves every tile where it was")
    restoring = [o for ms, kind, label, o in (rec.get("trace") or {}).get("acts") or []
                 if kind == "fullscreen_slot" and label == rec["targets"][0]
                 and ms >= (rec["trace"].get("marks_ms") or {}).get("cycles", 0)
                 and o in ("ordered in; restoring", "restored without it; slot kept")]
    add("O2", [f"{len(restoring)} restore(s) of a slot during the switches: {restoring}"]
        if len(restoring) > 1 else [],
        "no slot is replayed on every switch")
    last = cycles[-1]["state"] if cycles else None
    add("I3", check_slots(last, tol["frame_px"]), "the window server has every tiled window in its slot")
    add("I4", check_hole(last, tol["hole_fraction"]), "no empty slot on screen")
    facts = {
        "before": render((rec.get("before") or {}).get("tree")),
        "moved_out_tiled": rec.get("moved_out_tiled"),
        "came_home_tiled": rec.get("came_home_tiled"),
        "home_after_return": render(settled.get("tree")),
        "back_in_its_slot": leaves((rec.get("before") or {}).get("tree")) == want,
        "slot_acts": act_outcomes(rec.get("trace")).get(rec["targets"][0], []),
        "order_in_before_space_change_ms": rec.get("order_in_lead_ms"),
    }
    return facts, invariants


# --------------------------------------------------------------- comparing

GOOD_WHEN_TRUE = ("exact_slot", "order_same", "shape_same", "shares_same",
                  "back_in_its_slot")


def expectation_for(matrix: dict, scenario: str, fact: str):
    for exp in matrix.get("post_port") or []:
        if fnmatch.fnmatch(scenario, exp["scenario"]) and exp["fact"] == fact:
            return exp
    return None


def compare(base: dict, new: dict, matrix: dict) -> list:
    """Every difference between a baseline recording and a new one, as
    (severity, scenario, text). A fact that was good and is not is a
    regression; anything else that moved is a change to review, marked when
    the 0677b05 port is expected to make it."""
    name = new["scenario"]
    out = []

    def note(severity, fact, text):
        exp = expectation_for(matrix, name, fact) if fact else None
        if exp and severity != REGRESSION:
            text += f"  [expected after the 0677b05 port: {exp['why']}]"
        out.append((severity, name, text))

    if base.get("error") or new.get("error"):
        if new.get("error"):
            note(INFO, None, f"not measured this time: {new['error']}")
        if base.get("error") and not new.get("error"):
            note(INFO, None, f"not measured in the baseline: {base['error']}")
        return out
    was = {i["id"]: i for i in base.get("invariants") or []}
    for inv in new.get("invariants") or []:
        if inv["ok"]:
            continue
        old = was.get(inv["id"])
        severity = KNOWN if old is not None and not old["ok"] else REGRESSION
        note(severity, None, f"{inv['id']} {inv['what']}: {'; '.join(inv['detail'])}")
    now = {i["id"]: i for i in new.get("invariants") or []}
    for ident, old in was.items():
        if not old["ok"] and now.get(ident, {}).get("ok"):
            note(REVIEW, None, f"{ident} {old['what']}: failed in the baseline, passes now")
    bf, nf = base.get("facts") or {}, new.get("facts") or {}
    for key in GOOD_WHEN_TRUE:
        if key not in bf and key not in nf:
            continue
        if bf.get(key) == nf.get(key):
            continue
        severity = REGRESSION if bf.get(key) is True else REVIEW
        note(severity, key, f"{key}: {bf.get(key)} -> {nf.get(key)} "
             f"(before {nf.get('before')}, after {nf.get('after') or nf.get('home_after_return')}; "
             f"baseline after {bf.get('after') or bf.get('home_after_return')})")
    for label, was_tiled in (bf.get("targets_tiled_after") or {}).items():
        is_tiled = (nf.get("targets_tiled_after") or {}).get(label)
        if was_tiled == is_tiled:
            continue
        severity = REGRESSION if was_tiled else REVIEW
        note(severity, "targets_tiled_after",
             f"{label} {'came back floating' if was_tiled else 'now comes back tiled'} "
             f"(was tiled: {was_tiled}, now: {is_tiled})")
    if bf.get("exact_slot") is False and nf.get("exact_slot") is False and bf.get("after") != nf.get("after"):
        note(REVIEW, "after", f"comes back differently: baseline {bf.get('after')}, now {nf.get('after')}")
    if bf.get("before") != nf.get("before") and shape_of_render(bf.get("before")) != shape_of_render(nf.get("before")):
        note(REVIEW, None, f"started from a different arrangement: baseline {bf.get('before')}, "
             f"now {nf.get('before')}")
    for key in ("leaf_kept_while_away", "away_trees", "away_display_space", "slot_acts",
                "other_acts", "moved_out_tiled", "came_home_tiled", "floating_after"):
        if key in bf or key in nf:
            if bf.get(key) != nf.get(key):
                note(REVIEW, key, f"{key}: {json.dumps(bf.get(key))} -> {json.dumps(nf.get(key))}")
    return out


def shape_of_render(text):
    """The rendered tree without its shares, for telling a different starting
    arrangement from a starting ratio a point or two off."""
    return re.sub(r":\.?\d+(\.\d+)?", "", text or "")


def comparable(base_meta: dict, new_meta: dict):
    """None when two recordings can be compared, else why not.

    Every slot is on the main display, so its size is what has to match. The
    other displays come and go with the other harnesses (the probe display
    has been booted out under this one), and they move the Dock, which moves
    the tiling area; verdicts are relative (order, nesting, shares) and are
    judged within one scenario, so that is noted, not refused."""
    a, b = (base_meta.get("display_set") or {}), (new_meta.get("display_set") or {})
    if a.get("main") != b.get("main"):
        return f"main display differs: baseline {a.get('main')}, now {b.get('main')}"
    return None


def expectations_report(matrix: dict, base: dict, new: dict) -> list:
    """For each change the port is expected to make: did it happen?"""
    lines = []
    for exp in matrix.get("post_port") or []:
        if not exp.get("report", True):
            continue
        hits = [n for n in sorted(new) if fnmatch.fnmatch(n, exp["scenario"]) and n in base]
        for name in hits:
            b = (base[name].get("facts") or {}).get(exp["fact"])
            v = (new[name].get("facts") or {}).get(exp["fact"])
            if json.dumps(b) == json.dumps(v):
                status = "unchanged"
            elif "to" in exp and json.dumps(v) == json.dumps(exp["to"]):
                status = "changed as expected"
            else:
                status = "changed"
            lines.append(f"  {status:20} {name:34} {exp['fact']}: {json.dumps(b)} -> {json.dumps(v)}")
    return lines


# ------------------------------------------------------------- baselines

def baseline_dirs() -> list:
    if not os.path.isdir(BASELINES):
        return []
    dirs = [os.path.join(BASELINES, d) for d in os.listdir(BASELINES)
            if os.path.isdir(os.path.join(BASELINES, d, "scenarios"))]
    return sorted(dirs, key=lambda d: max((os.path.getmtime(os.path.join(d, "scenarios", f))
                                           for f in os.listdir(os.path.join(d, "scenarios"))),
                                          default=0))


def load_baseline(path: str):
    recs = {}
    sdir = os.path.join(path, "scenarios")
    for f in sorted(os.listdir(sdir)):
        if f.endswith(".json"):
            with open(os.path.join(sdir, f)) as fh:
                rec = json.load(fh)
            recs[rec["scenario"]] = rec
    meta = {}
    if os.path.exists(os.path.join(path, "meta.json")):
        with open(os.path.join(path, "meta.json")) as fh:
            meta = json.load(fh)
    return meta, recs


def write_baseline(version: str, meta: dict, recs: list) -> str:
    target = os.path.join(BASELINES, version)
    existing = os.path.join(target, "meta.json")
    if os.path.exists(existing) and meta.get("display_set"):
        with open(existing) as fh:
            had = json.load(fh).get("display_set")
        # One baseline, one main display size: geometry from two sizes
        # compared against each other is a finding about the sizes.
        if had and had.get("main") != meta["display_set"].get("main"):
            raise SystemExit(f"fullscreen-slots: refusing to add a run on display set "
                             f"{meta['display_set']} to {version}, recorded on {had}")
    os.makedirs(os.path.join(target, "scenarios"), exist_ok=True)
    os.makedirs(os.path.join(target, "runs"), exist_ok=True)
    for rec in recs:
        with open(os.path.join(target, "scenarios", rec["scenario"] + ".json"), "w") as fh:
            json.dump(rec, fh, indent=1, sort_keys=True)
            fh.write("\n")
    run_id = meta.get("run_id") or time.strftime("%Y%m%d-%H%M%S")
    with open(os.path.join(target, "runs", run_id + ".json"), "w") as fh:
        json.dump(meta, fh, indent=1, sort_keys=True)
        fh.write("\n")
    keep = {k: meta.get(k) for k in ("version", "display_set", "schema")}
    with open(os.path.join(target, "meta.json"), "w") as fh:
        json.dump(keep, fh, indent=1, sort_keys=True)
        fh.write("\n")
    return target


def summary_table(matrix: dict, recs: dict) -> list:
    """One cell per scenario: E exact slot, O order kept (shares moved),
    X order changed, ! an invariant failed, ? not measured, - excluded."""
    lines = ["  cell: E exact slot  O order kept, split moved  X order changed  "
             "!n invariant(s) failed  ? not measured  - excluded (see README)"]
    for layout in matrix["layouts"]:
        head = f"  {layout:12}" + "".join(f"{b:>9}" for b in matrix["betweens"])
        lines.append(head)
        for action in matrix["action_order"]:
            row = f"    {action:10}"
            for between in matrix["betweens"]:
                name = f"{layout}.{action}.{between}"
                row += f"{cell(matrix, name, recs.get(name)):>9}"
            lines.append(row)
    for name in matrix["extra"]:
        lines.append(f"    {name:30} {cell(matrix, name, recs.get(name))}")
    return lines


def cell(matrix: dict, name: str, rec) -> str:
    action_between = ".".join(name.split(".")[1:])
    if action_between in matrix["excluded"]:
        return "-"
    if rec is None:
        return ""
    if rec.get("error"):
        return "?"
    failed = sum(1 for i in rec.get("invariants") or [] if not i["ok"])
    facts = rec.get("facts") or {}
    if rec.get("kind") == "order-in":
        mark = "E" if facts.get("back_in_its_slot") else "X"
    else:
        mark = "E" if facts.get("exact_slot") else ("O" if facts.get("order_same") else "X")
    return mark + (f"!{failed}" if failed else "")


def print_findings(findings: list) -> None:
    order = {REGRESSION: 0, KNOWN: 1, REVIEW: 2, INFO: 3}
    for severity, name, text in sorted(findings, key=lambda f: (order[f[0]], f[1])):
        print(f"  {severity:10} {name:32} {text}")


def check_against(matrix: dict, base_dir: str, meta: dict, recs: dict) -> int:
    base_meta, base = load_baseline(base_dir)
    why = comparable(base_meta, meta)
    print(f"fullscreen-slots: checking rift {meta.get('version')} against "
          f"baseline {os.path.basename(base_dir)}", flush=True)
    if why:
        print(f"fullscreen-slots: refusing to compare: {why}")
        return 2
    if (base_meta.get("display_set") or {}) != (meta.get("display_set") or {}):
        print(f"  (other displays differ: baseline {base_meta.get('display_set')}, "
              f"now {meta.get('display_set')}; the main display is the same)")
    findings = []
    for name in sorted(recs):
        if name not in base:
            findings.append((INFO, name, "not in the baseline"))
            continue
        findings += compare(base[name], recs[name], matrix)
    print_findings(findings)
    report = expectations_report(matrix, base, recs)
    if report:
        print("  changes the 0677b05 port is expected to make:")
        for line in report:
            print(line)
    regressions = [f for f in findings if f[0] == REGRESSION]
    print(f"fullscreen-slots: {len(regressions)} regression(s), "
          f"{sum(1 for f in findings if f[0] == KNOWN)} known failure(s), "
          f"{sum(1 for f in findings if f[0] == REVIEW)} change(s) to review")
    return 1 if regressions else 0


# ------------------------------------------------------------------ selftest

def selftest(matrix: dict) -> int:
    """Prove that the verdicts and the comparison fail when they should.

    Runs offline on the newest baseline (or the recording kept in fixtures/
    when there is none): every recording judged again must give the verdicts
    it was saved with, a recording compared with itself must find nothing,
    and each doctored copy below -- one wrong thing apiece, the kind of thing
    the port could get wrong -- must be reported as a regression."""
    dirs = baseline_dirs()
    if dirs:
        meta, recs = load_baseline(dirs[-1])
        source = os.path.relpath(dirs[-1], ROOT)
    else:
        with open(os.path.join(FIXTURES, "selftest-recording.json")) as fh:
            rec = json.load(fh)
        meta, recs = {}, {rec["scenario"]: rec}
        source = "fixtures/selftest-recording.json"
    print(f"fullscreen-slots selftest, on {source} ({len(recs)} recording(s))")
    failures = []
    for name, rec in sorted(recs.items()):
        if rec.get("error"):
            continue
        facts, invariants = judge(rec, matrix)
        if json.dumps(facts, sort_keys=True) != json.dumps(rec["facts"], sort_keys=True) \
                or json.dumps(invariants, sort_keys=True) != json.dumps(rec["invariants"], sort_keys=True):
            failures.append(f"{name}: judging the recording again gives different verdicts")
        if any(f[0] in (REGRESSION, REVIEW) for f in compare(rec, rec, matrix)):
            failures.append(f"{name}: a recording compared with itself has findings")
    pick = next((r for n, r in sorted(recs.items())
                 if not r.get("error") and r.get("kind") != "order-in"
                 and (r.get("facts") or {}).get("exact_slot")
                 and all(i["ok"] for i in r.get("invariants") or [])
                 and n.split(".")[1] in ("min-tiled", "native-fs", "hide")), None)
    pick = pick or next((r for r in recs.values() if not r.get("error") and r.get("kind") != "order-in"
                         and (r.get("facts") or {}).get("exact_slot")), None)
    if pick is None:
        print("  no recording with an exact return to doctor")
        return 1
    print(f"  doctoring {pick['scenario']} (came back exactly, every invariant held)")

    def swap_leaves(r):
        tree = r["after"]["tree"]
        seq = leaves(tree)
        a, b = seq[0], seq[-1]

        def walk(n):
            if isinstance(n, str):
                return b if n == a else (a if n == b else n)
            return dict(n, c=[walk(c) for c in n["c"]])
        r["after"]["tree"] = walk(tree)
        r["after"]["slots"][a], r["after"]["slots"][b] = r["after"]["slots"][b], r["after"]["slots"][a]
        r["after"]["live"][a], r["after"]["live"][b] = r["after"]["live"][b], r["after"]["live"][a]

    def nudge_share(r):
        def walk(n):
            if isinstance(n, dict) and len(n.get("s") or []) >= 2:
                n["s"][0] = round(n["s"][0] + 0.1, 3)
                n["s"][1] = round(n["s"][1] - 0.1, 3)
                return True
            return any(walk(c) for c in (n.get("c") or [])) if isinstance(n, dict) else False
        if not walk(r["after"]["tree"]):
            raise ValueError("no split to nudge")

    def float_tiles(r):
        r["after"]["windows"]["F"]["floating"] = False

    def shift_live(r):
        label = next(l for l in leaves(r["after"]["tree"]) if r["after"]["live"].get(l))
        x, y, w, h = r["after"]["live"][label]
        r["after"]["live"][label] = [x + 40, y, w, h]

    def drop_live(r):
        label = leaves(r["after"]["tree"])[0]
        r["after"]["live"][label] = None

    def hole_while_away(r):
        sample = next((s for s in r["away"] if readable(s)), None)
        if sample is None:
            sample = copy.deepcopy(r["after"])
            sample["label"] = "doctored away sample"
            r["away"].append(sample)
        victim = leaves(sample["tree"])[0]
        sample["live"][victim] = None

    def bad_act(r):
        r.setdefault("trace", {}).setdefault("acts", []).append(
            [10 ** 9, "fullscreen_slot", r["targets"][0], "nothing matched"])

    def lost_display(r):
        sample = r["away"][0] if r["away"] else r["after"]
        sample["displays"] = sample["cg"] - 1

    def long_overlap(r):
        r.setdefault("sampler", {}).setdefault("episodes", []).append(
            {"what": "T1 and T2 overlap by 300x200px", "from": 1.0, "seconds": 2.5, "after_mark": 2.5})

    def mark_left(r):
        r["after"]["flags"] = {r["targets"][0]: {"fullscreen": True, "within_gaps": False}}

    def came_back_floating(r):
        label = r["targets"][0]
        r["after"]["windows"][label]["tiled"] = False

    faults = [
        ("two windows swapped slots", swap_leaves, ("exact_slot", "order_same", "I3")),
        ("a split moved by a tenth", nudge_share, ("shares_same",)),
        ("the float came back tiled", float_tiles, ("I7",)),
        ("a tiled window 40px off its slot", shift_live, ("I3",)),
        ("a tiled window missing from the screen", drop_live, ("I2", "I3", "I4")),
        ("an empty slot on screen while away", hole_while_away, ("I4.away",)),
        ("a slot outcome that loses the slot", bad_act, ("I6",)),
        ("rift lost a display while one showed fullscreen", lost_display, ("I5",)),
        ("an overlap that outlasts a second", long_overlap, ("I9",)),
        ("a rift fullscreen mark left behind", mark_left, ("I10",)),
        ("the window came back floating", came_back_floating, ("targets_tiled_after",)),
    ]
    for label, fn, expect in faults:
        doctored = copy.deepcopy(pick)
        try:
            fn(doctored)
        except (ValueError, StopIteration, KeyError, IndexError) as exc:
            failures.append(f"could not apply '{label}': {exc!r}")
            continue
        doctored["facts"], doctored["invariants"] = judge(doctored, matrix)
        found = [f for f in compare(pick, doctored, matrix) if f[0] == REGRESSION]
        hit = [e for e in expect if any(f[2].startswith(e) or f" {e} " in f" {f[2]} "
                                        or (e == "targets_tiled_after" and "came back floating" in f[2])
                                        for f in found)]
        verdict = "caught" if hit else "MISSED"
        print(f"  {verdict:7} {label}: {len(found)} regression(s)"
              + (f", e.g. {found[0][2][:110]}" if found else ""))
        if not hit:
            failures.append(f"'{label}' was not reported as a regression")
    # A wrong expectation: a baseline claiming the gap is closed must make
    # the real recording a regression when checked against it.
    gap = next((r for r in recs.values() if not r.get("error") and r.get("kind") != "order-in"
                and (r.get("facts") or {}).get("exact_slot") is False), None)
    if gap is not None:
        claim = copy.deepcopy(gap)
        claim["facts"]["exact_slot"] = True
        found = [f for f in compare(claim, gap, matrix) if f[0] == REGRESSION]
        print(f"  {'caught' if found else 'MISSED':7} a baseline wrongly claiming {gap['scenario']} "
              f"comes back exactly")
        if not found:
            failures.append("a wrong expectation was not reported")
    else:
        print("  (no recording with a gap to state a wrong expectation about)")
    other = dict(meta or {}, display_set={"main": [1216, 900], "count": 2})
    if comparable(meta if (meta or {}).get("display_set") else
                  {"display_set": {"main": [2147, 1168], "count": 2}}, other) is None:
        failures.append("recordings from a different display size were not refused")
    else:
        print("  caught  a recording from a different display size is refused")
    if failures:
        print("fullscreen-slots selftest: FAILED")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("fullscreen-slots selftest: every doctored recording was caught")
    return 0


# ===================================================================== guest

def sh(cmd: str, timeout: int = 20) -> str:
    return chaos.sh(cmd, timeout)


def query(*args):
    return chaos.rift(*args)


def execute(args: str) -> str:
    return chaos.sh(f"{chaos.CLI} execute {args}")


def wait_until(pred, timeout: float, interval: float = 0.25) -> bool:
    end = time.time() + timeout
    while True:
        try:
            if pred():
                return True
        except Exception:
            pass
        if time.time() >= end:
            return False
        time.sleep(interval)


def rift_version() -> str:
    parts = sh(f"{chaos.BIN}/rift --version").split()
    return parts[1] if len(parts) > 1 else "unknown"


def displays() -> list:
    return query("displays") or []


def cg_list() -> dict:
    out = {}
    for line in sh(f"{chaos.DTOOL} list").splitlines():
        p = line.split()
        if len(p) < 2 or not p[0].isdigit() or "@" not in p[1]:
            continue
        size, origin = p[1].split("@", 1)
        w, h = size.split("x", 1)
        x, y = origin.split(",", 1)
        out[int(p[0])] = {"w": int(float(w)), "h": int(float(h)), "x": int(float(x)),
                          "y": int(float(y)), "main": "main=1" in line}
    return out


def ws_spaces() -> list:
    """Each display's desktops in the window server's own order -- the order
    `space switch-to` and `space move-window` count in, fullscreen spaces
    included."""
    out = []
    for line in sh(f"{chaos.DTOOL} spaces").splitlines():
        p = line.split()
        if p:
            out.append((p[0], [int(s) for s in p[1:] if s.isdigit()]))
    return out


def global_index(space: int):
    flat = [s for _, ids in ws_spaces() for s in ids]
    return flat.index(space) + 1 if space in flat else None


_CG = None


def space_types(ids) -> dict:
    """The window server's type for each space: 0 a desktop, 4 a fullscreen
    space. Read straight from CoreGraphics, because nothing rift reports can
    tell a fullscreen space nobody is showing from no fullscreen at all."""
    global _CG
    import ctypes
    if _CG is None:
        _CG = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        _CG.CGSMainConnectionID.restype = ctypes.c_int
        _CG.CGSSpaceGetType.argtypes = [ctypes.c_int, ctypes.c_uint64]
        _CG.CGSSpaceGetType.restype = ctypes.c_int
    cid = _CG.CGSMainConnectionID()
    return {sid: int(_CG.CGSSpaceGetType(cid, sid)) for sid in ids}


def fullscreen_spaces() -> list:
    ids = [s for _, spaces in ws_spaces() for s in spaces]
    return sorted(s for s, t in space_types(ids).items() if t == 4)


def front_app() -> str:
    out = sh('lsappinfo info -only name "$(lsappinfo front)"')
    m = re.search(r'"LSDisplayName"\s*=\s*"([^"]+)"', out) or re.search(r'"([^"]+)"', out)
    return m.group(1) if m else ""


def key(code: int, mod: str = "cmd") -> None:
    sh(f"{chaos.DTOOL} key {code} {mod}")


def winfs(wsid) -> bool:
    return sh(f"{chaos.DTOOL} winfs {wsid}") == "1"


def app_running(app: str) -> bool:
    return bool(sh(f'pgrep -x "{app}"'))


def front_pid():
    """The pid of the app macOS has in front. Both of the harness's
    instances are the one executable, so the name cannot tell them apart."""
    out = sh('lsappinfo info -only pid "$(lsappinfo front)"')
    m = re.search(r'"?pid"?\s*=\s*(\d+)', out)
    return int(m.group(1)) if m else None


# ------------------------------------------------------- the harness's app

def build_fsapp() -> None:
    """Compile fsapp.m into the guest's bin, once per change to the source.
    The binary carries a stamp of the source it was built from; one without
    that stamp was put there by somebody else and is never replaced."""
    src = os.path.join(ROOT, "fsapp.m")
    with open(src, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    stamp = FSAPP + ".sha256"
    if os.path.exists(FSAPP):
        try:
            with open(stamp) as fh:
                have = fh.read().strip()
        except OSError:
            raise Abort(f"{FSAPP} exists without {stamp}: it is not this harness's, so it is left alone")
        if have == digest:
            return
    out = subprocess.run(["clang", "-fobjc-arc", "-framework", "Cocoa", "-o", FSAPP, src],
                         capture_output=True, text=True, timeout=180)
    if out.returncode != 0:
        raise Abort(f"fsapp did not build: {out.stderr.strip()[-400:]}")
    with open(stamp, "w") as fh:
        fh.write(digest + "\n")


def instance_of(ctx, label: str) -> str:
    return ctx.matrix["windows"][label]["app"]


def title_of(ctx, label: str) -> str:
    return ctx.matrix["windows"][label]["title"]


def fsapp_state(inst: str):
    try:
        with open(os.path.join(CONTROL_DIR, inst + ".state")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def fsapp(ctx, inst: str, verb: str, label: str = None, timeout: float = 3.0):
    """One command to one instance, and its state once it has acted on it.

    The instance polls its command file every 50ms and acts on a line whose
    sequence number is new; its state file then carries that number. A
    command it never answers (it quit, or it hung) gives None."""
    n = ctx.seq.get(inst, 0) + 1
    ctx.seq[inst] = n
    line = f"{n} {verb}" + (f" {title_of(ctx, label)}" if label else "") + "\n"
    path = os.path.join(CONTROL_DIR, inst + ".cmd")
    # Written whole and renamed into place: the instance must never read half
    # a line, or a line with the last command's number and this one's verb.
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(line)
    os.replace(tmp, path)
    if wait_until(lambda: (fsapp_state(inst) or {}).get("seq", -1) >= n, timeout, 0.1):
        return fsapp_state(inst)
    return None


def rift_pid():
    out = sh("pgrep -x rift").split()
    return int(out[0]) if out and out[0].isdigit() else None


def dock_reading(ds: list, cgs: dict) -> dict:
    """Where the Dock is, from its preferences and from the displays' visible
    frames: the display whose visible frame is inset on more than the menu
    bar is the one holding it. Other harnesses move the Dock between runs
    (it follows the leftmost display when it sits on the left), and it moves
    the tiling area with it, so every run records it."""
    def pref(key, default):
        out = sh(f"defaults read com.apple.dock {key} 2>/dev/null")
        return out if out else default
    insets = []
    for d in ds:
        cg = cgs.get(int(d.get("screen_id", -1)))
        fr = rect(d.get("frame"))
        if not cg or not fr:
            continue
        left, top = fr[0] - cg["x"], fr[1] - cg["y"]
        right = (cg["x"] + cg["w"]) - (fr[0] + fr[2])
        bottom = (cg["y"] + cg["h"]) - (fr[1] + fr[3])
        insets.append({"display": d.get("name"), "screen_id": d.get("screen_id"),
                       "cg": [cg["x"], cg["y"], cg["w"], cg["h"]], "visible": fr,
                       "inset": {"left": left, "top": top, "right": right, "bottom": bottom}})
    side = pref("orientation", "bottom")
    holder = next((i["display"] for i in insets
                   if i["inset"].get(side if side in ("left", "right", "bottom") else "bottom", 0) > 4), None)
    return {"orientation": side, "autohide": pref("autohide", "0"), "on_display": holder,
            "displays": insets}


class Ctx:
    """What one run knows about the guest and the windows it opened."""

    def __init__(self, matrix: dict, version: str):
        self.matrix = matrix
        self.version = version
        self.cast = {}        # label -> {"app" (the instance), "wsid", "pid", "idx"}
        self.procs = {}       # instance -> its subprocess.Popen
        self.seq = {}         # instance -> the last command number sent
        self.by_wsid = {}     # str(window server id) -> label
        self.foreign = {}     # str(idx) -> app, for leaves that are not ours
        self.home = self.other = None
        self.home_uuid = None
        self.start_shown = None
        self.start_mode = None
        self.start_spaces = None
        self.launched = {}
        self.monitor = None
        self.canonical = {}
        self.layout = None
        self.notes = []
        self.trace_copies = 0
        self.rift_pid = None
        self.opened_on = {}
        self.t0 = time.time()

    def note(self, text: str) -> None:
        print(f"    ({text})", flush=True)
        self.notes.append(text)

    def wsid(self, label: str) -> str:
        return str(self.cast[label]["wsid"])


def home_space_shown(ctx: Ctx):
    d = next((d for d in displays() if d.get("uuid") == ctx.home_uuid), None)
    return d.get("space") if d else None


def shown_anywhere(space: int) -> bool:
    return any(d.get("space") == space for d in displays())


def show(ctx: Ctx, space: int, timeout: float = 6.0) -> bool:
    """Put `space` on whichever display holds it with `space switch-to`, a
    global index counted in the window server's order (SP-07), and wait until
    rift says so."""
    if shown_anywhere(space):
        return True
    index = global_index(space)
    if index is None:
        return False
    execute(f"space switch-to {index}")
    return wait_until(lambda: shown_anywhere(space), timeout)


def windows_everywhere():
    for sid in chaos.all_space_ids(displays()):
        for w in query("windows", "--space-id", str(sid)) or []:
            yield sid, w


def locate(ctx: Ctx, label: str):
    """(desktop, window) for one window of the cast, looking on the home
    desktop first because that is where it nearly always is."""
    want = ctx.wsid(label)
    for w in query("windows", "--space-id", str(ctx.home)) or []:
        if str(w.get("window_server_id")) == want:
            return ctx.home, w
    for sid, w in windows_everywhere():
        if str(w.get("window_server_id")) == want:
            return sid, w
    return None, None


def live() -> dict:
    return chaos.live_frames()


def on_screen(ctx: Ctx, label: str) -> bool:
    return ctx.wsid(label) in live()


def make_key(ctx: Ctx, label: str, timeout: float = 4.0) -> bool:
    """Make one window key as macOS and rift both see it: its instance is
    told to activate and make that window key, rift is asked to focus it, and
    the window counts as key once its instance is in front and rift calls it
    focused. A user acts on the window they are in, so every action starts
    here."""
    inst = instance_of(ctx, label)
    pid = ctx.cast[label]["pid"]
    fsapp(ctx, inst, "key", label)
    _, w = locate(ctx, label)
    if w is not None:
        chaos.focus(w)
        time.sleep(0.3)

    def focused():
        if front_pid() != pid:
            return False
        sid, now = locate(ctx, label)
        if now and now.get("is_focused"):
            return True
        # `is_focused` and the layout's own `focused_window` are updated on
        # different paths; either is rift agreeing.
        lay = query("layout", "--space-id", str(sid)) if sid is not None else None
        return isinstance(lay, dict) and \
            str((lay.get("focused_window") or {}).get("idx")) == str(ctx.cast[label]["idx"])
    if wait_until(focused, timeout, 0.3):
        return True
    fsapp(ctx, inst, "key", label)
    if w is not None:
        chaos.focus(w)
    return wait_until(focused, 2.0, 0.3)


def tree_of(ctx: Ctx, space: int):
    lay = query("layout", "--space-id", str(space))
    if isinstance(lay, dict) and isinstance(lay.get("container_tree"), dict):
        return lay
    return None


def normalise(node: dict, ctx: Ctx):
    """rift's container tree in labels: a container is {"k": kind, "c": children,
    "s": shares}, a window its label. Shares are each child's weight over its
    siblings', which is the split ratio whatever the layout system calls it."""
    slots, flags = {}, {}

    def label_of(window_id) -> str:
        idx = str((window_id or {}).get("idx"))
        return ctx.by_wsid.get(idx) or f"?{ctx.foreign.get(idx, 'window')}"

    def walk(n):
        if n.get("window_id"):
            label = label_of(n["window_id"])
            slots[label] = rect(n.get("frame"))
            if n.get("is_fullscreen") or n.get("is_fullscreen_within_gaps"):
                flags[label] = {"fullscreen": bool(n.get("is_fullscreen")),
                                "within_gaps": bool(n.get("is_fullscreen_within_gaps"))}
            return label
        kids, weights = [], []
        for child in n.get("children") or []:
            if not isinstance(child, dict):
                continue
            sub = walk(child)
            if sub is None:
                continue
            kids.append(sub)
            weights.append(float(child.get("weight") or 0.0))
        if not kids:
            return None
        if n.get("is_fullscreen") or n.get("is_fullscreen_within_gaps"):
            # rift marks the selected node, which can be a container; named by
            # its leaves so a leftover mark on one is still seen (I10).
            flags["+".join(leaves({"c": kids}))] = {
                "fullscreen": bool(n.get("is_fullscreen")),
                "within_gaps": bool(n.get("is_fullscreen_within_gaps"))}
        total = sum(weights)
        return {"k": n.get("layout_kind"), "c": kids,
                "s": [round(w / total, 3) if total > 0 else None for w in weights]}

    return walk(node), slots, flags


def read_state(ctx: Ctx, label: str = "") -> dict:
    """One reading of everything a verdict is made from: rift's tree and
    floats for the home desktop (intent), the window server's frames (what is
    on screen), and both sides' display counts."""
    ds = displays()
    if not ds and rift_pid() != ctx.rift_pid:
        # A rift that crashed, or one restarted under the run, answers nothing
        # or answers from an empty start; either way nothing after this is a
        # measurement of the build.
        raise Abort(f"rift stopped answering (pid {ctx.rift_pid} at the start, now {rift_pid()})")
    cg = chaos.display_count()
    home_d = next((d for d in ds if d.get("uuid") == ctx.home_uuid), None)
    shown = home_d.get("space") if home_d else None
    ws = query("windows", "--space-id", str(ctx.home)) or []
    for w in ws:
        ident = str(w.get("window_server_id"))
        if ident not in ctx.by_wsid:
            ctx.foreign[str((w.get("id") or {}).get("idx"))] = w.get("app_name") or "window"
    lay = tree_of(ctx, ctx.home) if shown == ctx.home else None
    frames = live()
    st = {
        "label": label,
        "t": round(time.time() - ctx.t0, 2),
        "displays": len(ds),
        "cg": cg,
        "readings": [{"name": d.get("name"), "space": d.get("space"),
                      "active": d.get("active_space_ids")} for d in ds],
        "home_display_space": shown,
        "home_shown": shown == ctx.home,
    }
    if lay is not None:
        tree, slots, flags = normalise(lay["container_tree"], ctx)
        # Floats of the cast only: other harnesses' floats come and go on this
        # desktop (Safari's launch window, a Finder window) and say nothing
        # about our slots.
        st.update(tree=tree, slots=slots, flags=flags, mode=lay.get("mode"),
                  area=rect(lay["container_tree"].get("frame")),
                  floating=sorted(ctx.by_wsid[str(f.get("idx"))]
                                  for f in lay.get("floating_windows") or []
                                  if str(f.get("idx")) in ctx.by_wsid))
    else:
        message = None
        if shown is not None and shown != ctx.home:
            message = "home desktop not shown"
        elif shown is None:
            message = "display shows a fullscreen space (space: null)"
        st.update(tree=None, slots={}, flags={}, mode=None, area=None, floating=None,
                  layout_message=message)
    st["windows"] = {}
    for w in ws:
        lab = ctx.by_wsid.get(str(w.get("window_server_id")))
        if lab:
            st["windows"][lab] = {"tiled": bool(w.get("is_tiled")),
                                  "floating": bool(w.get("is_floating")),
                                  "focused": bool(w.get("is_focused"))}
    st["live"] = {lab: (list(frames[ctx.wsid(lab)]) if ctx.wsid(lab) in frames else None)
                  for lab in ctx.cast}
    return st


def same_reading(a: dict, b: dict) -> bool:
    if a.get("home_display_space") != b.get("home_display_space"):
        return False
    if json.dumps(a.get("tree"), sort_keys=True) != json.dumps(b.get("tree"), sort_keys=True):
        return False
    if a.get("floating") != b.get("floating") or a.get("flags") != b.get("flags"):
        return False
    if a.get("windows") != b.get("windows"):
        return False
    for lab in set(a.get("live") or {}) | set(b.get("live") or {}):
        x, y = (a.get("live") or {}).get(lab), (b.get("live") or {}).get(lab)
        if (x is None) != (y is None):
            return False
        if x is not None and any(abs(p - q) > 2 for p, q in zip(x, y)):
            return False
    return True


def settle_state(ctx: Ctx, label: str, need=None, timeout: float = 8.0) -> dict:
    """Read until two readings 0.6s apart agree, and `need` holds of them.

    A fixed sleep is a guess, and both directions of the guess have cost runs:
    too short reads an app mid-transition, too long hides that rift took
    seconds. So poll, and say in the reading whether it settled at all."""
    end = time.time() + timeout
    last = None
    while True:
        st = read_state(ctx, label)
        ok = need is None or need(st)
        if last is not None and ok and same_reading(last, st):
            st["settled"] = True
            return st
        if time.time() >= end:
            st["settled"] = False
            st["need_met"] = ok
            return st
        last = st
        time.sleep(0.6)


# ------------------------------------------------------------- the cast

def find_window_titled(title: str, pid: int, timeout: float = 10.0):
    """(desktop, window) for the window of process `pid` titled `title`,
    once rift lists it on any desktop."""
    found = {}

    def look():
        for sid, w in windows_everywhere():
            if (w.get("title") or "") == title and (w.get("id") or {}).get("pid") == pid:
                found["w"] = (sid, w)
                return True
        return False
    wait_until(look, timeout, 0.5)
    return found.get("w")


def make_cast(ctx: Ctx) -> None:
    """Open the run's own windows: two instances of the harness's own app,
    fsslots-a with A1, A2 and the float F, fsslots-b with B1 and B2. Nothing
    in the cast is anybody else's. The harness first drove TextEdit and
    Safari, and other harnesses' documents and windows on hidden desktops and
    in fullscreen spaces kept pulling new windows and posted keys elsewhere
    (fsapp.m says how); an app of its own opens its windows where it is told
    and acts on the one window it is named."""
    build_fsapp()
    # A command file left by a run that died would be read by the new
    # instance as its first command.
    shutil.rmtree(CONTROL_DIR, ignore_errors=True)
    os.makedirs(CONTROL_DIR)
    main = next(d for d in displays() if d.get("uuid") == ctx.home_uuid)
    f = main.get("frame") or {}
    cx = f.get("origin", {}).get("x", 0) + f.get("size", {}).get("width", 0) / 2
    cy = f.get("origin", {}).get("y", 0) + f.get("size", {}).get("height", 0) / 2
    # The instance places its windows on the main display; the home desktop is
    # put in front first so they open on it, and the pointer is moved there so
    # macOS takes the main display for the active one.
    sh(f"{chaos.BIN}/mtool move {cx:.0f} {cy:.0f}")
    show(ctx, ctx.home)
    for inst, labels in ctx.matrix["apps"].items():
        titles = [title_of(ctx, label) for label in labels]
        # A child of this process: the instance quits when its parent goes, so
        # a harness that dies does not leave the cast on the guest.
        ctx.procs[inst] = subprocess.Popen([FSAPP, CONTROL_DIR, inst] + titles,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL)
        if not wait_until(lambda: fsapp_state(inst) is not None, 10.0, 0.3):
            raise Abort(f"{inst} never started (no {inst}.state in {CONTROL_DIR})")
        pid = fsapp_state(inst)["pid"]
        for label in labels:
            got = find_window_titled(title_of(ctx, label), pid)
            if got is None:
                raise Abort(f"rift never listed {label} ({title_of(ctx, label)!r}, pid {pid})")
            add_to_cast(ctx, label, ctx.matrix["windows"][label], got[1], None)
    time.sleep(1.0)
    ctx.opened_on = {}
    for label in ctx.cast:
        sid, _ = locate(ctx, label)
        ctx.opened_on[label] = sid
        if sid != ctx.home:
            if not bring_home(ctx, label):
                raise Abort(f"{label} opened on desktop {sid} and would not come to {ctx.home}")
            ctx.note(f"{label} opened on desktop {sid}; moved to the home desktop")
    show(ctx, ctx.home)
    print("  cast: " + ", ".join(f"{l}={c['app']}#{c['wsid']}" for l, c in ctx.cast.items()),
          flush=True)


def bring_home(ctx: Ctx, label: str) -> bool:
    """Move one window of the cast to the home desktop, wherever it is.

    The instances open their windows on the main display's shown desktop,
    so this is for the odd one macOS puts elsewhere. The window's own desktop
    is shown first, so rift can focus it, and the scripting addition moves
    it."""
    sid, _ = locate(ctx, label)
    if sid == ctx.home:
        return True
    if sid is not None:
        show(ctx, sid)
    for _ in range(2):
        if make_key(ctx, label):
            execute(f"space move-window {global_index(ctx.home)}")
            if wait_until(lambda: locate(ctx, label)[0] == ctx.home, 6.0, 0.5):
                break
    show(ctx, ctx.home)
    return locate(ctx, label)[0] == ctx.home


def add_to_cast(ctx: Ctx, label: str, spec: dict, w: dict, path) -> None:
    wid = w.get("id") or {}
    ctx.cast[label] = {"app": spec["app"], "wsid": w.get("window_server_id"),
                       "pid": wid.get("pid"), "idx": wid.get("idx"), "path": path}
    ctx.by_wsid[str(w.get("window_server_id"))] = label


def set_float(ctx: Ctx, label: str, floating: bool) -> bool:
    """Float or tile one window, checking each toggle: `window toggle-float`
    acts on whatever is focused, and a focus that has not landed yet makes it
    toggle a neighbour instead."""
    for _ in range(4):
        _, w = locate(ctx, label)
        if w is None:
            return False
        if bool(w.get("is_floating")) == floating and (floating or w.get("is_tiled")):
            return True
        if not make_key(ctx, label):
            continue
        execute("window toggle-float")
        time.sleep(0.5)
    _, w = locate(ctx, label)
    return bool(w) and bool(w.get("is_floating")) == floating and (floating or bool(w.get("is_tiled")))


def build(ctx: Ctx, layout: str) -> dict:
    """Lay the four windows out from nothing, the same way every time: all
    floating, the mode set, then tiled one by one in a fixed order, so the
    insertion point (`next_to_selection` in this config) makes the same tree.
    Then the recipe's restructuring, `layout balance`, and one deliberate
    resize so a split is off even -- a window put back at the insertion point
    with a fresh 50/50 split is then visibly not in its old slot."""
    spec = ctx.matrix["layouts"][layout]
    order = ctx.matrix["tile_order"]
    for label in order + ["F"]:
        if not set_float(ctx, label, True):
            raise Abort(f"could not float {label} to rebuild the {layout} layout")
    make_key(ctx, "F")
    execute(f"workspace set-layout {spec['mode']}")
    if not wait_until(lambda: (query("layout", "--space-id", str(ctx.home)) or {}).get("mode") == spec["mode"],
                      4.0):
        raise Abort(f"the home desktop did not switch to {spec['mode']}")
    for label in order:
        if not set_float(ctx, label, False):
            raise Abort(f"could not tile {label}")
    for step in spec["restructure"]:
        if step[0] == "focus":
            make_key(ctx, step[1])
        elif step[0] == "exec":
            execute(step[1])
            time.sleep(0.6)
    make_key(ctx, order[0])
    execute("layout balance")
    time.sleep(0.6)
    if spec.get("skew"):
        make_key(ctx, spec["skew"])
        execute("window resize-grow --orientation horizontal")
        time.sleep(0.6)
    st = settle_state(ctx, f"{layout} built", need=lambda s: set(leaves(s.get("tree"))) == set(order))
    tiled = leaves(st.get("tree"))
    if sorted(tiled) != sorted(order):
        raise Abort(f"the {layout} build tiled {tiled}, not {order}")
    if "F" not in (st.get("floating") or []):
        raise Abort(f"F is not floating after the {layout} build")
    print(f"  {layout}: {render(st['tree'])}  floating {st.get('floating')}", flush=True)
    return st


def arrangement_matches(cur: dict, want: dict, tol: dict) -> bool:
    if shape(cur.get("tree")) != shape(want.get("tree")):
        return False
    if not shares_close(cur.get("tree"), want.get("tree"), tol["share"]):
        return False
    if cur.get("floating") != want.get("floating") or cur.get("flags"):
        return False
    if any(v is None for v in (cur.get("live") or {}).values()):
        return False
    return True


def ensure_canonical(ctx: Ctx, layout: str) -> dict:
    """Start every scenario from the same arrangement: the one this run built
    first for the layout. A scenario that put a window back somewhere else
    would otherwise hand its gap to the next one."""
    recover(ctx)
    if ctx.layout != layout or layout not in ctx.canonical:
        st = build(ctx, layout)
        ctx.canonical[layout] = st
        ctx.layout = layout
        return {"built": True}
    cur = settle_state(ctx, "setup check")
    if arrangement_matches(cur, ctx.canonical[layout], ctx.matrix["tolerance"]):
        return {"built": False}
    was = render(cur.get("tree"))
    st = build(ctx, layout)
    same = arrangement_matches(st, ctx.canonical[layout], ctx.matrix["tolerance"])
    if not same:
        ctx.note(f"the {layout} rebuild came out {render(st.get('tree'))}, not "
                 f"{render(ctx.canonical[layout].get('tree'))}")
    return {"built": True, "rebuilt_from": was, "matches_first_build": same}


# -------------------------------------------------------- away and back

def flagged(ctx: Ctx, label: str, which: str) -> bool:
    st = read_state(ctx, "flag")
    return bool((st.get("flags") or {}).get(label, {}).get(which))


def away_rift_fs(ctx: Ctx, targets: list, cmd: str, which: str) -> dict:
    label = targets[0]
    if not make_key(ctx, label):
        return {"ok": False, "why": f"{label} would not take focus"}
    execute(cmd)
    ok = wait_until(lambda: flagged(ctx, label, which), 4.0, 0.4)
    return {"ok": ok, "command": cmd}


def back_rift_fs(ctx: Ctx, targets: list, cmd: str, which: str) -> dict:
    label = targets[0]
    keyed = make_key(ctx, label)
    execute(cmd)
    ok = wait_until(lambda: not flagged(ctx, label, which), 4.0, 0.4)
    return {"ok": ok, "keyed": keyed, "command": cmd}


def away_minimise(ctx: Ctx, targets: list) -> dict:
    """The window is made key, as a user's Cmd+M acts on the window they are
    in, then miniaturized by its own app."""
    label = targets[0]
    inst = instance_of(ctx, label)
    tries = []
    for _ in range(3):
        if not on_screen(ctx, label):
            return {"ok": True, "tries": tries}
        keyed = make_key(ctx, label)
        acked = fsapp(ctx, inst, "min", label) is not None
        tries.append({"keyed": keyed, "acked": acked})
        if wait_until(lambda: not on_screen(ctx, label), 4.0):
            return {"ok": True, "tries": tries}
    return {"ok": not on_screen(ctx, label), "tries": tries}


def back_minimise(ctx: Ctx, targets: list) -> dict:
    """Deminiaturized by its own app, as a click on it in the Dock does."""
    label = targets[0]
    inst = instance_of(ctx, label)
    for n in range(3):
        fsapp(ctx, inst, "unmin", label)
        if wait_until(lambda: on_screen(ctx, label), 5.0):
            return {"ok": True, "tries": n + 1, "how": "deminiaturize"}
    return {"ok": False, "tries": 3}


def away_hide(ctx: Ctx, targets: list) -> dict:
    """Cmd+H on fsslots-a: one of its windows made key, then the app hides
    itself, which takes two of the four slots and the float."""
    inst = instance_of(ctx, targets[0])
    tries = []
    for _ in range(3):
        if not any(on_screen(ctx, l) for l in targets):
            return {"ok": True, "tries": tries}
        front = make_key(ctx, targets[0])
        acked = fsapp(ctx, inst, "hide") is not None
        tries.append({"front": front, "acked": acked})
        if wait_until(lambda: not any(on_screen(ctx, l) for l in targets), 4.0):
            return {"ok": True, "tries": tries}
    return {"ok": not any(on_screen(ctx, l) for l in targets), "tries": tries}


def back_hide(ctx: Ctx, targets: list) -> dict:
    """The app unhides and activates itself, as clicking it in the Dock does.
    Should macOS take the display elsewhere on the way, that is recorded and
    the home desktop shown again before anything is judged."""
    inst = instance_of(ctx, targets[0])
    for n in range(3):
        fsapp(ctx, inst, "unhide")
        if wait_until(lambda: all(on_screen(ctx, l) for l in targets)
                      or home_space_shown(ctx) != ctx.home, 5.0):
            break
    went = home_space_shown(ctx)
    result = {"how": f"{inst} unhide", "display_went_to": None if went == ctx.home else went}
    if went != ctx.home:
        show(ctx, ctx.home)
    result["ok"] = wait_until(lambda: all(on_screen(ctx, l) for l in targets), 5.0)
    return result


def away_native_fs(ctx: Ctx, targets: list) -> dict:
    """The green button's toggleFullScreen, sent by the window's own app. The
    state is asked of the window itself (`dtool winfs`) before every try: a
    second toggle to a window already on its way in takes it back out."""
    label = targets[0]
    wsid = ctx.wsid(label)
    inst = instance_of(ctx, label)
    tries = []
    for _ in range(3):
        if winfs(wsid):
            break
        keyed = make_key(ctx, label)
        tries.append({"keyed": keyed})
        if winfs(wsid):
            continue
        fsapp(ctx, inst, "fs", label)
        if wait_until(lambda: winfs(wsid), 6.0, 0.4):
            break
    ok = winfs(wsid)
    if ok:
        # The window is on its space before the display has moved there.
        wait_until(lambda: home_space_shown(ctx) is None, 5.0)
    return {"ok": ok, "tries": tries}


def back_native_fs(ctx: Ctx, targets: list) -> dict:
    """Out again, by the window's own app: it makes that window key, which
    takes the display to its fullscreen space, and toggles it out. A window
    in native fullscreen cannot be focused through rift, so this is the one
    way to aim at it."""
    label = targets[0]
    wsid = ctx.wsid(label)
    inst = instance_of(ctx, label)
    tries = []
    for _ in range(3):
        if not winfs(wsid):
            break
        acked = fsapp(ctx, inst, "fs", label) is not None
        tries.append({"acked": acked})
        if wait_until(lambda: not winfs(wsid), 8.0, 0.4):
            break
    ok = not winfs(wsid)
    if ok:
        wait_until(lambda: home_space_shown(ctx) == ctx.home, 6.0)
    return {"ok": ok, "tries": tries}


AWAY = {
    "rift-fs": lambda c, t: away_rift_fs(c, t, "window toggle-fullscreen", "fullscreen"),
    "rift-fs-gaps": lambda c, t: away_rift_fs(c, t, "window toggle-fullscreen-within-gaps", "within_gaps"),
    "min-float": away_minimise,
    "min-tiled": away_minimise,
    "hide": away_hide,
    "native-fs": away_native_fs,
}
BACK = {
    "rift-fs": lambda c, t: back_rift_fs(c, t, "window toggle-fullscreen", "fullscreen"),
    "rift-fs-gaps": lambda c, t: back_rift_fs(c, t, "window toggle-fullscreen-within-gaps", "within_gaps"),
    "min-float": back_minimise,
    "min-tiled": back_minimise,
    "hide": back_hide,
    "native-fs": back_native_fs,
}


def away_condition(action: str, targets: list):
    if action == "rift-fs":
        return lambda s: all((s.get("flags") or {}).get(l, {}).get("fullscreen") for l in targets)
    if action == "rift-fs-gaps":
        return lambda s: all((s.get("flags") or {}).get(l, {}).get("within_gaps") for l in targets)
    if action == "native-fs":
        return lambda s: s.get("home_display_space") is None
    return lambda s: all(s["live"].get(l) is None for l in targets)


def back_condition(ctx: Ctx, action: str, targets: list):
    if action in ("rift-fs", "rift-fs-gaps"):
        return lambda s: not s.get("flags") and s.get("home_shown")
    return lambda s: s.get("home_shown") and all(s["live"].get(l) is not None for l in targets)


def between_still(ctx: Ctx, rec: dict) -> list:
    time.sleep(1.0)
    rec["between_info"] = {"kind": "still"}
    return []


def between_switch(ctx: Ctx, rec: dict) -> list:
    """To the main display's other desktop and back while the window is away.
    Coming back, the window server orders the home desktop's windows in about
    30ms before rift hears the desktop changed (FS-05)."""
    went = show(ctx, ctx.other)
    there = read_state(ctx, "on the other desktop")
    time.sleep(1.0)
    came = show(ctx, ctx.home)
    rec["between_info"] = {"kind": "switch", "to_other": went, "to_home": came,
                           "other_display_space": there.get("home_display_space")}
    if not (went and came):
        raise ScenarioError(f"the desktop switch did not take (to {ctx.other}: {went}, "
                            f"back to {ctx.home}: {came})")
    return [there, settle_state(ctx, "away, back on the home desktop")]


def between_churn(ctx: Ctx, rec: dict) -> list:
    """A third display attached and detached while the window is away. The
    probe at x=-1920 is another harness's fixture and is never touched; this
    monitor has an identity of its own (serial in matrix.json), so macOS keeps
    no arrangement or window memory for it that another harness made."""
    mon = ctx.matrix["monitor"]
    spaces_before = ws_spaces()
    count = chaos.display_count()
    try:
        display_id = chaos.attach(mon["label"], width=mon["width"], height=mon["height"],
                                  serial=mon["serial"])
    except chaos.Violation as exc:
        raise ScenarioError(f"the churn monitor never attached: {exc}")
    ctx.monitor = mon["label"]
    chaos.settle(4)
    attached = read_state(ctx, "churn monitor attached")
    where = cg_list().get(display_id)
    try:
        chaos.detach(mon["label"])
    except chaos.Violation as exc:
        raise ScenarioError(f"the churn monitor never detached: {exc}")
    ctx.monitor = None
    chaos.settle(4)
    if chaos.display_count() != count:
        raise ScenarioError("the display count did not come back after the churn")
    after = settle_state(ctx, "away, after the churn")
    rec["between_info"] = {"kind": "churn", "monitor_at": where,
                           "desktops_before": spaces_before, "desktops_after": ws_spaces()}
    return [attached, after]


def between_command(ctx: Ctx, rec: dict) -> list:
    """FS-08: a layout command while the window is away. A slot recorded
    before it must not undo it on the way back."""
    make_key(ctx, ctx.matrix["tile_order"][0])
    execute("layout balance")
    rec["between_info"] = {"kind": "command", "command": "layout balance"}
    return [settle_state(ctx, "away, after layout balance")]


BETWEEN = {"still": between_still, "switch": between_switch, "churn": between_churn,
           "command": between_command}


class FrameSampler:
    """The window server's frames, sampled every 150ms through the return.

    A before and an after cannot see a window that sat on top of its
    neighbour for two seconds before rift moved it. Each overlap between
    tiles (a stack's members excepted: they share a frame by design) and each
    empty patch of the tiling area is followed as an episode; what counts is
    how long one lasts after the window is back."""

    def __init__(self, ctx: Ctx, before: dict, interval: float = 0.15):
        self.ctx = ctx
        self.labels = [l for l in leaves(before.get("tree")) if l in ctx.cast]
        self.groups = stack_groups(before.get("tree"))
        self.area = before.get("area")
        self.interval = interval
        self.mark = None
        self.samples = 0
        self.open = {}
        self.episodes = []
        self._stop = False
        self._thread = None
        self.t0 = time.time()

    def _loop(self):
        while not self._stop:
            try:
                frames = live()
                now = time.time()
                rects = {l: frames[self.ctx.wsid(l)] for l in self.labels if self.ctx.wsid(l) in frames}
                seen = {}
                for a, b, ox, oy in overlaps(rects, self.groups):
                    seen[("overlap", a, b)] = f"{a} and {b} overlap by {ox}x{oy}px"
                share, box = uncovered(self.area, list(rects.values()), step=24)
                if share >= self.ctx.matrix["tolerance"]["hole_fraction"]:
                    seen[("hole",)] = f"{share:.0%} of the tiling area empty around {box}"
                self.samples += 1
                for k, text in seen.items():
                    if k not in self.open:
                        self.open[k] = (now, text)
                for k in [k for k in self.open if k not in seen]:
                    self._close(k, now)
            except Exception:
                pass
            time.sleep(self.interval)

    def _close(self, k, now):
        first, text = self.open.pop(k)
        mark = self.mark or now
        self.episodes.append({"what": text, "from": round(first - self.t0, 2),
                              "seconds": round(now - first, 2),
                              "after_mark": round(max(0.0, now - max(first, mark)), 2)})

    def __enter__(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop = True
        if self._thread:
            self._thread.join(timeout=5)
        now = time.time()
        for k in list(self.open):
            self._close(k, now)
        return False

    def summary(self) -> dict:
        return {"samples": self.samples, "mark": round((self.mark or self.t0) - self.t0, 2),
                "episodes": self.episodes}


def dump_trace(ctx: Ctx) -> dict:
    """The flight recorder, dumped retroactively. Its `dumped_at_ms` ties the
    ring's clock to the wall clock, so a scenario is sliced by time, never by
    line index: the ring wraps."""
    path = "/tmp/fsslots-trace.txt"
    t0 = time.time()
    sh(f"{chaos.CLI} execute trace dump {path}", timeout=60)
    dump = {"path": path, "wall": t0, "dumped_at": None}
    try:
        with open(path) as fh:
            first = fh.readline()
        m = re.match(r"Flight (\{.*\})", first)
        if m:
            dump["dumped_at"] = json.loads(m.group(1)).get("dumped_at_ms")
    except OSError:
        pass
    return dump


def ms_at(dump: dict, wall: float) -> int:
    return int(dump["dumped_at"] - (dump["wall"] - wall) * 1000.0)


ACT_KINDS = ("fullscreen_slot", "hidden_tile_untiled", "native_tab", "layout_stale_cache")


def collect_trace(ctx: Ctx, marks: dict, events: bool = False) -> dict:
    dump = dump_trace(ctx)
    if dump["dumped_at"] is None:
        return {"error": "no flight recorder dump"}
    since = ms_at(dump, marks["start"]) - 200
    acts, evs = [], []
    with open(dump["path"]) as fh:
        for line in fh:
            if line.startswith("Act "):
                m = re.match(r'Act \{"ms":(\d+)', line)
                if not m or int(m.group(1)) < since:
                    continue
                try:
                    entry = json.loads(line[4:])
                except ValueError:
                    continue
                if entry.get("kind") not in ACT_KINDS:
                    continue
                detail = entry.get("detail")
                label, outcome = "?", None
                if isinstance(detail, list) and detail:
                    label = ctx.by_wsid.get(str(detail[0]), "?")
                    outcome = next((d for d in detail[1:] if isinstance(d, str)), None)
                acts.append([entry["ms"], entry["kind"], label, outcome])
            elif events and line.startswith("Ev "):
                parts = line.split(" ", 2)
                if len(parts) < 3 or not parts[1].isdigit() or int(parts[1]) < since:
                    continue
                body = parts[2]
                if body.startswith('{"SpaceStateChanged"'):
                    evs.append([int(parts[1]), "SpaceStateChanged", None])
                elif body.startswith('{"WindowServerVisibilityChanged"'):
                    nums = re.findall(r"\d+", body[:80])
                    evs.append([int(parts[1]), "VisibilityChanged",
                                [int(nums[0]) if nums else None, "true" in body[:120]]])
    return {"acts": acts, "events": evs,
            "marks_ms": {k: ms_at(dump, v) for k, v in marks.items()}}


def keep_trace(ctx: Ctx, name: str) -> None:
    """A failed scenario keeps its flight recorder, a few per run."""
    if ctx.trace_copies >= 3:
        return
    dest = os.path.join(chaos.TRACES, f"fsslots-{name}-{time.strftime('%H%M%S')}.txt")
    os.makedirs(chaos.TRACES, exist_ok=True)
    sh(f"cp /tmp/fsslots-trace.txt '{dest}'")
    ctx.trace_copies += 1
    ctx.note(f"flight recorder kept at {dest}")


def run_scenario(ctx: Ctx, name: str) -> dict:
    layout, action, between = name.split(".")
    matrix = ctx.matrix
    rec = {"schema": SCHEMA, "scenario": name, "layout": layout, "action": action,
           "between": between, "version": ctx.version, "cast": sorted(ctx.cast)}
    if action == "order-in":
        return run_order_in(ctx, rec)
    spec = matrix["actions"][action]
    targets = spec["targets"]
    rec.update(targets=targets, catalogue=spec["catalogue"] + matrix["between_catalogue"][between])
    started = time.time()
    rec["setup"] = ensure_canonical(ctx, layout)
    rec["before"] = settle_state(ctx, "before")
    marks = {"start": time.time()}
    away_info = AWAY[action](ctx, targets)
    rec["away_action"] = away_info
    marks["away"] = time.time()
    if not away_info.get("ok"):
        raise ScenarioError(f"{action} never took: {away_info}")
    first = settle_state(ctx, "away", need=away_condition(action, targets))
    first["fullscreen_spaces"] = fullscreen_spaces() if action == "native-fs" else None
    away = [first]
    marks["between_start"] = time.time()
    away += BETWEEN[between](ctx, rec)
    marks["between_end"] = time.time()
    with FrameSampler(ctx, rec["before"]) as sampler:
        marks["back"] = time.time()
        back = BACK[action](ctx, targets)
        rec["back_action"] = back
        sampler.mark = time.time()
        if not back.get("ok"):
            raise ScenarioError(f"could not bring {targets} back: {back}")
        rec["after"] = settle_state(ctx, "after", need=back_condition(ctx, action, targets), timeout=12.0)
    rec["away"] = away
    rec["sampler"] = sampler.summary()
    rec["winfs_after"] = {l: winfs(ctx.wsid(l)) for l in ctx.cast}
    marks["end"] = time.time()
    rec["trace"] = collect_trace(ctx, marks)
    rec["facts"], rec["invariants"] = judge(rec, matrix)
    rec["seconds"] = round(time.time() - started, 1)
    if any(not i["ok"] for i in rec["invariants"]):
        keep_trace(ctx, name)
    return rec


def run_order_in(ctx: Ctx, rec: dict) -> dict:
    """FS-05 as it happened: two tiles swapped on every desktop switch.

    The recipe is the one the unit test spells out. A tiled window moved to
    the other desktop and back passes through that desktop's tree, and its
    removal from it records a slot keyed on that desktop. Back home it is
    tiled by a path that never consults the slot, so the slot is left over.
    Then, on every switch home, the window server orders the window in about
    30ms before rift hears the desktop changed, while the desktop being left
    still counts as active -- and the build before f6369dd replayed the
    leftover slot into the wrong tree each time."""
    matrix = ctx.matrix
    target = "B2"
    rec.update(kind="order-in", targets=[target],
               catalogue=["FS-05", "SP-07", "SP-10"])
    if not ctx.sa:
        raise ScenarioError("`space move-window` needs the scripting addition, which is not loaded")
    started = time.time()
    rec["setup"] = ensure_canonical(ctx, "bsp")
    rec["before"] = settle_state(ctx, "before")
    marks = {"start": time.time()}
    other_index = global_index(ctx.other)
    if not make_key(ctx, target):
        raise ScenarioError(f"{target} would not take focus")
    execute(f"space move-window {other_index}")
    if not wait_until(lambda: locate(ctx, target)[0] == ctx.other, 6.0, 0.5):
        raise ScenarioError(f"{target} did not reach desktop {ctx.other}")
    _, w = locate(ctx, target)
    rec["moved_out_tiled"] = bool(w and w.get("is_tiled"))
    if not show(ctx, ctx.other):
        raise ScenarioError("could not show the other desktop")
    if not rec["moved_out_tiled"]:
        # The slot that lingers is recorded as the window leaves a tree, so it
        # has to be in the other desktop's tree before it goes home.
        set_float(ctx, target, False)
    time.sleep(1.0)
    if not make_key(ctx, target):
        raise ScenarioError(f"{target} would not take focus on the other desktop")
    execute(f"space move-window {global_index(ctx.home)}")
    if not wait_until(lambda: locate(ctx, target)[0] == ctx.home, 6.0, 0.5):
        raise ScenarioError(f"{target} did not come back to desktop {ctx.home}")
    if not show(ctx, ctx.home):
        raise ScenarioError("could not show the home desktop")
    _, w = locate(ctx, target)
    rec["came_home_tiled"] = bool(w and w.get("is_tiled"))
    if not rec["came_home_tiled"]:
        set_float(ctx, target, False)
    rec["settled_home"] = settle_state(ctx, "home again")
    marks["cycles"] = time.time()
    cycles = []
    for n in range(3):
        went = show(ctx, ctx.other)
        time.sleep(1.0)
        t_home = time.time()
        marks[f"home{n}"] = t_home
        came = show(ctx, ctx.home)
        st = settle_state(ctx, "after a switch home")
        cycles.append({"to_other": went, "to_home": came, "t_home": t_home,
                       "leaves": leaves(st.get("tree")), "tree": render(st.get("tree")), "state": st})
        if not (went and came):
            raise ScenarioError("a desktop switch did not take")
    rec["cycles"] = cycles
    marks["end"] = time.time()
    rec["trace"] = collect_trace(ctx, marks, events=True)
    rec["order_in_lead_ms"] = order_in_leads(ctx, rec)
    rec["facts"], rec["invariants"] = judge(rec, matrix)
    rec["seconds"] = round(time.time() - started, 1)
    if any(not i["ok"] for i in rec["invariants"]):
        keep_trace(ctx, rec["scenario"])
    return rec


def order_in_leads(ctx: Ctx, rec: dict) -> list:
    """For each switch home: how many ms the first order-in of a home window
    came before the `SpaceStateChanged` that announced the switch (positive:
    the order-in first, which is the race FS-05 lost). A platform fact, kept
    to show the race was there to be lost; None when either is missing."""
    trace = rec.get("trace") or {}
    evs = trace.get("events") or []
    marks = trace.get("marks_ms") or {}
    ours = {int(c["wsid"]) for c in ctx.cast.values() if c.get("wsid") is not None}
    out = []
    for n in range(len(rec.get("cycles") or [])):
        start = marks.get(f"home{n}")
        if start is None:
            out.append(None)
            continue
        window = [e for e in evs if start - 100 <= e[0] <= start + 3000]
        order_in = next((ms for ms, kind, p in window
                         if kind == "VisibilityChanged" and p and p[1] and p[0] in ours), None)
        change = next((ms for ms, kind, _ in window if kind == "SpaceStateChanged"), None)
        out.append(None if order_in is None or change is None else change - order_in)
    return out


# ------------------------------------------------------------ recovery

def recover(ctx: Ctx) -> list:
    """Bring back anything a scenario left away, before the next one starts
    or the run ends: native fullscreen first, because a fullscreen window
    holds its display and every other repair would be aimed past it."""
    done = []
    for label, c in ctx.cast.items():
        if winfs(c["wsid"]):
            r = back_native_fs(ctx, [label])
            done.append(f"{label} out of native fullscreen: {r['ok']}")
    if home_space_shown(ctx) not in (ctx.home, None):
        done.append(f"home desktop shown again: {show(ctx, ctx.home)}")
    st = read_state(ctx, "recover")
    for label, flag in (st.get("flags") or {}).items():
        if label not in ctx.cast:
            continue
        cmd = "window toggle-fullscreen" if flag.get("fullscreen") else "window toggle-fullscreen-within-gaps"
        make_key(ctx, label)
        execute(cmd)
        done.append(f"{label} out of rift's fullscreen")
    for inst in ctx.procs:
        if (fsapp_state(inst) or {}).get("hidden"):
            labels = [l for l in ctx.cast if instance_of(ctx, l) == inst]
            done.append(f"{inst} unhidden: {back_hide(ctx, labels)['ok']}")
    for label in ctx.cast:
        if not on_screen(ctx, label):
            done.append(f"{label} back on screen: {back_minimise(ctx, [label])['ok']}")
    if ctx.monitor:
        chaos.detach(ctx.monitor, quiet=True)
        ctx.monitor = None
        chaos.settle(3)
        done.append("churn monitor detached")
    if done:
        ctx.note("recovered: " + "; ".join(done))
    return done


def close_cast(ctx: Ctx) -> list:
    """Quit the run's own app instances. Every window in the cast is theirs,
    so there is no Cmd+W to aim and none to land on somebody else's window."""
    problems = []
    for inst, proc in ctx.procs.items():
        if proc.poll() is not None:
            continue
        fsapp(ctx, inst, "quit", timeout=1.0)
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                problems.append(f"{inst} would not quit and was killed")
    # rift forgetting the windows of an app that quit is rift's to do; a
    # window it still lists a few seconds later is noted, not a teardown
    # failure, since nothing of the run's is left on the guest.
    for label in ctx.cast:
        if not wait_until(lambda: locate(ctx, label)[1] is None, 4.0, 0.5):
            ctx.note(f"rift still lists {label} ({ctx.cast[label]['app']} #{ctx.wsid(label)}) "
                     "after its app quit")
    shutil.rmtree(CONTROL_DIR, ignore_errors=True)
    return problems


def teardown(ctx: Ctx) -> list:
    """Leave the guest as it was found. Every check here fails the run loudly:
    a Safari left fullscreen survives relaunches and reboots, and poisons the
    geometry of every harness that runs after this one."""
    problems = []
    if ctx.home is None:
        return problems
    try:
        recover(ctx)
    except Exception as exc:
        problems.append(f"recovery failed: {exc!r}")
    try:
        if ctx.start_mode:
            lay = query("layout", "--space-id", str(ctx.home)) or {}
            if lay.get("mode") and lay.get("mode") != ctx.start_mode and "F" in ctx.cast:
                make_key(ctx, "F")
                execute(f"workspace set-layout {ctx.start_mode}")
                if not wait_until(lambda: (query("layout", "--space-id", str(ctx.home)) or {}).get("mode")
                                  == ctx.start_mode, 4.0):
                    problems.append(f"home desktop not put back to {ctx.start_mode}")
        if ctx.cast:
            problems += close_cast(ctx)
        if ctx.start_shown is not None and home_space_shown(ctx) != ctx.start_shown:
            show(ctx, ctx.start_shown)
    except Exception as exc:
        problems.append(f"teardown failed: {exc!r}")
    left = fullscreen_spaces()
    if left:
        problems.append(f"fullscreen space(s) still open: {left}")
    for label, c in ctx.cast.items():
        if locate(ctx, label)[1] is not None and winfs(c["wsid"]):
            problems.append(f"{label} is still in native fullscreen")
    mon = ctx.matrix["monitor"]["label"]
    if mon in sh(f"launchctl list | grep -w {mon}"):
        problems.append(f"churn monitor {mon} is still attached")
    if any(d.get("space") is None for d in displays()):
        problems.append("a display still reads space: null")
    now = ws_spaces()
    start = {u: set(ids) for u, ids in (ctx.start_spaces or [])}
    grew = [(u, sorted(set(ids) - start.get(u, set()))) for u, ids in now
            if set(ids) - start.get(u, set())]
    if grew:
        ctx.note(f"desktops that were not there at the start: {grew} (churn leaks one per cycle at most)")
    return problems


def clear_foreign_fullscreen(ctx: Ctx, spaces: list) -> None:
    """A fullscreen space this run did not make: some app, ours or another
    harness's, was left in native fullscreen. Apps restore it across relaunches
    and reboots, so it is still there and every geometry reading would be
    about it. Clear it when the window can be named unambiguously; refuse to
    run otherwise."""
    candidates = []
    for line in sh(f"{chaos.BIN}/wtool").splitlines():
        m = re.match(r"^(.+?) wsid=(\d+) ", line)
        if m and m.group(1) in ("TextEdit", "Safari") and winfs(m.group(2)):
            candidates.append((m.group(1), m.group(2)))
    for app, wsid in candidates:
        same_app = [c for c in candidates if c[0] == app]
        if len(same_app) != 1:
            continue
        for _ in range(2):
            sh(f'open -a "{app}"')
            time.sleep(2.0)
            if winfs(wsid):
                sh(f"{chaos.DTOOL} fullscreen")
                wait_until(lambda: not winfs(wsid), 8.0)
            if not winfs(wsid):
                ctx.note(f"cleared a fullscreen {app} window #{wsid} left by an earlier run")
                break
    left = fullscreen_spaces()
    if left:
        raise Abort(f"fullscreen space(s) {left} were open before this run and would not clear "
                    f"(candidates {candidates}); clear them by hand before measuring anything")


def preflight(ctx: Ctx) -> dict:
    # vm-exec restarts a rift it finds dead before the run; give it the time
    # to answer rather than reading its first seconds as a lost display set.
    wait_until(lambda: bool(displays()), 20.0, 1.0)
    ctx.rift_pid = rift_pid()
    if ctx.rift_pid is None:
        raise Abort("rift is not running in the guest")
    ds = displays()
    cgs = cg_list()
    if len(ds) != len(cgs) or not ds:
        raise Abort(f"rift lists {len(ds)} display(s), the window server {len(cgs)}: "
                    "the guest needs fixing (a reboot clears this) before anything is measured")
    main_id = next((i for i, d in cgs.items() if d["main"]), None)
    main = next((d for d in ds if int(d.get("screen_id", -1)) == main_id), None)
    if main is None:
        raise Abort("rift does not list the main display")
    ctx.home_uuid = main["uuid"]
    # A run that died leaves no instances behind (each quits when its parent
    # goes), but one that was killed with its parent still waiting might.
    if sh("pgrep -x fsapp"):
        sh("pkill -x fsapp")
        wait_until(lambda: not sh("pgrep -x fsapp"), 5.0)
        ctx.note("quit fsapp instances an earlier run left running")
    stale = fullscreen_spaces()
    if stale:
        clear_foreign_fullscreen(ctx, stale)
        main = next(d for d in displays() if d.get("uuid") == ctx.home_uuid)
    ids = main.get("space_ids") or []
    if len(ids) < 2:
        raise Abort("the main display has one desktop; the switch scenarios need two")
    ctx.home, ctx.other = ids[0], ids[1]
    ctx.start_shown = main.get("space")
    ctx.start_spaces = ws_spaces()
    ctx.start_mode = (query("layout", "--space-id", str(ctx.home)) or {}).get("mode") \
        if ctx.start_shown == ctx.home else None
    ctx.sa = "loaded and healthy" in sh(f"{chaos.BIN}/rift sa status")
    if not show(ctx, ctx.home):
        raise Abort(f"could not show the home desktop {ctx.home}")
    if ctx.start_mode is None:
        ctx.start_mode = (query("layout", "--space-id", str(ctx.home)) or {}).get("mode")
    # Windows somebody else tiled on the home desktop would sit in the tree
    # being measured. Float them (a minimal change, noted) rather than measure
    # around them.
    floated, stuck = [], []
    for w in query("windows", "--space-id", str(ctx.home)) or []:
        if not w.get("is_tiled"):
            continue
        ident = str(w.get("window_server_id"))

        def still_tiled():
            return any(str(o.get("window_server_id")) == ident and o.get("is_tiled")
                       for o in query("windows", "--space-id", str(ctx.home)) or [])
        for _ in range(3):
            if chaos.focus(w):
                time.sleep(0.5)
                execute("window toggle-float")
                time.sleep(0.5)
            if not still_tiled():
                break
        (stuck if still_tiled() else floated).append(f"{w.get('app_name')} {w.get('title')!r}")
    if floated:
        ctx.note(f"floated windows another run left tiled on the home desktop: {floated}")
    if stuck:
        raise Abort(f"windows another run left tiled on the home desktop would not float: {stuck}")
    main_cg = cgs[main_id]
    ds = displays()
    return {
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "rift_pid": ctx.rift_pid,
        "display_set": {"main": [main_cg["w"], main_cg["h"]], "count": len(cgs),
                        "others": sorted([d["w"], d["h"]] for i, d in cgs.items() if i != main_id)},
        "dock": dock_reading(ds, cgs),
        "displays": [{"name": d.get("name"), "frame": rect(d.get("frame")),
                      "space_ids": d.get("space_ids")} for d in ds],
        "main_visible_frame": rect(main.get("frame")),
        "switch_on_activate": sh("defaults read -g AppleSpacesSwitchOnActivate 2>/dev/null") or "default (on)",
        "residue": sorted(f"{w.get('app_name')} {w.get('title')!r} on {sid}"
                          f"{' tiled' if w.get('is_tiled') else ''}"
                          for sid, w in windows_everywhere()
                          if w.get("app_name") in ("TextEdit", "Safari")),
        "home": ctx.home, "other": ctx.other, "start_shown": ctx.start_shown,
        "start_mode": ctx.start_mode, "scripting_addition": ctx.sa,
        "cleared_fullscreen": stale,
    }


# ------------------------------------------------------------- live selftest

def selftest_live(ctx: Ctx) -> int:
    """A wrong state on screen has to fail. One real round trip that should
    pass; then the same measurement twice more with a real fault left in
    place while the "after" is read -- a second window still minimised, and a
    window still in rift's fullscreen -- each of which the live readings must
    report; and the real recording checked against a baseline that expects
    the opposite of what happened."""
    good = run_scenario(ctx, "bsp.min-tiled.still")
    emit(good)
    failed = [i["id"] for i in good["invariants"] if not i["ok"]]
    print(f"  real round trip: {'invariants held' if not failed else 'FAILED ' + str(failed)}")

    def faulty(name, fault, undo):
        rec = {"schema": SCHEMA, "scenario": f"selftest.{name}", "layout": "bsp",
               "action": "min-tiled", "between": "still", "targets": ["B1"],
               "cast": sorted(ctx.cast), "version": ctx.version}
        ensure_canonical(ctx, "bsp")
        rec["before"] = settle_state(ctx, "before")
        away_minimise(ctx, ["B1"])
        rec["away"] = [settle_state(ctx, "away", need=away_condition("min-tiled", ["B1"]))]
        fault()
        back_minimise(ctx, ["B1"])
        rec["after"] = settle_state(ctx, f"after, {name}",
                                    need=lambda s: s["live"].get("B1") is not None)
        rec["winfs_after"], rec["trace"], rec["sampler"] = {}, {}, {}
        rec["facts"], rec["invariants"] = judge(rec, ctx.matrix)
        undo()
        return rec

    gone = faulty("B2-left-minimised", lambda: away_minimise(ctx, ["B2"]),
                  lambda: back_minimise(ctx, ["B2"]))
    gone_failed = sorted(i["id"] for i in gone["invariants"] if not i["ok"])
    print(f"  B2 left minimised: failed {gone_failed}, exact slot {gone['facts']['exact_slot']}")
    marked = faulty("B2-left-fullscreen",
                    lambda: away_rift_fs(ctx, ["B2"], "window toggle-fullscreen", "fullscreen"),
                    lambda: back_rift_fs(ctx, ["B2"], "window toggle-fullscreen", "fullscreen"))
    marked_failed = sorted(i["id"] for i in marked["invariants"] if not i["ok"])
    print(f"  B2 left in rift's fullscreen: failed {marked_failed}")
    claim = copy.deepcopy(good)
    for key_ in ("exact_slot", "order_same"):
        claim["facts"][key_] = not good["facts"][key_]
    wrong = [f for f in compare(claim, good, ctx.matrix) if f[0] in (REGRESSION, REVIEW)]
    print(f"  checked against a baseline expecting the opposite: {len(wrong)} finding(s)")
    ok = (not failed and "I2" in gone_failed and gone["facts"]["exact_slot"] is False
          and "I10" in marked_failed and bool(wrong))
    print(f"fullscreen-slots selftest-live: {'PASS' if ok else 'FAILED'}")
    return 0 if ok else 1


# ----------------------------------------------------------------- guest main

def emit(rec: dict) -> None:
    os.makedirs(os.path.join(GUEST_OUT, rec.get("version", "unknown")), exist_ok=True)
    with open(os.path.join(GUEST_OUT, rec.get("version", "unknown"), rec["scenario"] + ".json"), "w") as fh:
        json.dump(rec, fh, sort_keys=True)
    print("FSSLOTS-SCENARIO " + json.dumps(rec, sort_keys=True), flush=True)


def describe(rec: dict) -> str:
    if rec.get("error"):
        return f"NOT MEASURED: {rec['error']}"
    facts = rec["facts"]
    failed = [f"{i['id']}: {'; '.join(i['detail'])[:160]}" for i in rec["invariants"] if not i["ok"]]
    if rec.get("kind") == "order-in":
        text = (f"home {facts['home_after_return']}  back in its slot: {facts['back_in_its_slot']}  "
                f"acts {facts['slot_acts']}  order-in lead {facts['order_in_before_space_change_ms']}ms")
    else:
        verdict = "exact slot" if facts["exact_slot"] else (
            "order kept, split moved" if facts["order_same"] else "ORDER CHANGED")
        text = f"{verdict}: {facts['before']} -> {facts['after']}"
        if facts.get("slot_acts"):
            text += "  acts " + ", ".join(f"{l}: {'>'.join(v)}" for l, v in facts["slot_acts"].items())
    if failed:
        text += "\n        INVARIANT FAILED " + "\n        INVARIANT FAILED ".join(failed)
    return text


def guest_main(args) -> int:
    global chaos
    import chaos as _chaos
    chaos = _chaos
    matrix = load_matrix()
    version = rift_version()
    print(f"fullscreen-slots: rift {version} (guest, {time.strftime('%Y-%m-%d %H:%M:%S')})", flush=True)
    if args.selftest:
        return selftest(matrix)
    names = select(matrix, csv(args.layout), csv(args.action), csv(args.between), csv(args.only))
    if not names and not args.selftest_live:
        print("fullscreen-slots: nothing selected")
        return 2
    ctx = Ctx(matrix, version)
    meta = {"version": version, "schema": SCHEMA, "run_id": time.strftime("%Y%m%d-%H%M%S"),
            "selected": names, "argv": sys.argv[1:]}
    recs, status = [], 0
    try:
        meta.update(preflight(ctx))
        print(f"  displays {meta['display_set']}; home desktop {ctx.home}, other {ctx.other}; "
              f"scripting addition {'loaded' if ctx.sa else 'NOT loaded'}", flush=True)
        make_cast(ctx)
        if args.selftest_live:
            status = selftest_live(ctx)
            names = []
        for name in names:
            if time.time() - ctx.t0 > args.budget:
                ctx.note(f"time budget spent; {name} not started")
                continue
            print(f"  {name}", flush=True)
            try:
                rec = run_scenario(ctx, name)
            except Abort:
                raise
            except ScenarioError as exc:
                rec = {"schema": SCHEMA, "scenario": name, "version": version, "error": str(exc)}
                status = max(status, 2)
                try:
                    recover(ctx)
                except Exception as rexc:
                    ctx.note(f"recovery after the error failed: {rexc!r}")
            recs.append(rec)
            emit(rec)
            print(f"      {rec.get('seconds', '-')}s  {describe(rec)}", flush=True)
            if any(not i["ok"] for i in rec.get("invariants") or []):
                status = max(status, 1)
    except Abort as exc:
        print(f"fullscreen-slots: ABORTED: {exc}", flush=True)
        status = 2
    finally:
        try:
            problems = teardown(ctx)
        except Abort as exc:
            problems = [f"teardown could not run: {exc}"]
        meta["teardown"] = problems
        meta["notes"] = ctx.notes
        meta["seconds"] = round(time.time() - ctx.t0, 1)
        # A rift that died or was restarted during the run makes every
        # reading after that moment a reading of no window manager, or of a
        # fresh one with nothing tiled: the whole run is void.
        meta["rift_pid_end"] = rift_pid()
        meta["void"] = None
        if ctx.rift_pid is not None and meta["rift_pid_end"] != ctx.rift_pid:
            meta["void"] = (f"rift was pid {ctx.rift_pid} at the start and is "
                            f"{meta['rift_pid_end'] or 'not running'} now")
            print(f"fullscreen-slots: THE RUN IS VOID: {meta['void']}; read /tmp/rift.err", flush=True)
            status = 4
        if problems:
            print("fullscreen-slots: THE GUEST WAS NOT LEFT AS FOUND:", flush=True)
            for p in problems:
                print(f"  - {p}", flush=True)
            status = max(status, 3)
        print("FSSLOTS-META " + json.dumps(meta, sort_keys=True), flush=True)
    by_name = {r["scenario"]: r for r in recs}
    for line in summary_table(matrix, by_name):
        print(line)
    if args.check and recs:
        dirs = baseline_dirs()
        if not dirs:
            print("fullscreen-slots: no baseline to check against")
            return 2
        result = check_against(matrix, dirs[-1], meta, by_name)
        status = max(status if status != 1 else 0, result)
    print(f"fullscreen-slots: done in {meta['seconds']}s, exit {status}")
    return status


# ===================================================================== host

def repo_root() -> str:
    return os.path.abspath(os.path.join(ROOT, "..", ".."))


def parse_payload(text: str):
    meta, recs = None, []
    for line in text.splitlines():
        if line.startswith("FSSLOTS-SCENARIO "):
            recs.append(json.loads(line[len("FSSLOTS-SCENARIO "):]))
        elif line.startswith("FSSLOTS-META "):
            meta = json.loads(line[len("FSSLOTS-META "):])
    return meta, recs


RIFT_DIED = "rift is NOT running after this run"


def ingest(text: str) -> int:
    meta, recs = parse_payload(text)
    if meta is None:
        print("fullscreen-slots: no run metadata in that output; nothing written")
        return 2
    # vm-exec says this when the guest's rift is dead after the run; the run
    # measured a guest with no window manager from some point on.
    if RIFT_DIED in text or meta.get("void"):
        print(f"fullscreen-slots: the run is void ({meta.get('void') or RIFT_DIED}); nothing written")
        return 4
    good = [r for r in recs if not r.get("error") and not r["scenario"].startswith("selftest")]
    if not good:
        print("fullscreen-slots: no measured scenario in that output; nothing written")
        return 2
    target = write_baseline(meta["version"], meta, good)
    print(f"fullscreen-slots: wrote {len(good)} scenario(s) to {os.path.relpath(target, repo_root())}")
    skipped = [r["scenario"] for r in recs if r.get("error")]
    if skipped:
        print(f"  not measured, not written: {', '.join(skipped)}")
    return 0


def host_run(args, mode: str) -> int:
    """Queue the guest run with vm-exec, exactly the command in the README,
    and stream it. vm-exec takes the lock; HX_LOCK_WAIT queues behind the
    other harnesses rather than refusing."""
    repo = repo_root()
    rel = os.path.relpath(ROOT, repo)
    guest_args = [f"--{mode}"]
    for opt in ("layout", "action", "between", "only"):
        value = getattr(args, opt)
        if value:
            guest_args += [f"--{opt}", value]
    if args.budget != DEFAULT_BUDGET:
        guest_args += ["--budget", str(args.budget)]
    # A frozen copy of vm-exec and its helpers, not the file itself. bash reads
    # a script as it runs it, and vm-exec has been edited in the checkout
    # while runs sat in its queue for an hour: the waiting bash then read the
    # new file at its old offset and died ("line 61: pid: unbound variable")
    # before its turn came. RIFT_REPO keeps the copy pushing this checkout's
    # chaos.py.
    import shutil
    import tempfile
    frozen = tempfile.mkdtemp(prefix="fsslots-vm-exec-")
    for name in ("vm-exec", "vm-ssh"):
        shutil.copy2(os.path.join(repo, "scripts", name), os.path.join(frozen, name))
    command = [os.path.join(frozen, "vm-exec"), "--push", rel, os.path.join(rel, "run.py")] + guest_args
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env["RIFT_REPO"] = repo
    print(f"fullscreen-slots (host): HX_LOCK_WAIT={env['HX_LOCK_WAIT']} {' '.join(command[0:1] + command[1:])}",
          flush=True)
    proc = subprocess.Popen(command, cwd=repo, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    chunks = []
    for line in proc.stdout:
        chunks.append(line)
        if not line.startswith(("FSSLOTS-SCENARIO ", "FSSLOTS-META ")):
            sys.stdout.write(line)
            sys.stdout.flush()
    proc.wait()
    text = "".join(chunks)
    log = os.path.join(os.environ.get("TMPDIR", "/tmp"), f"fsslots-{mode}-{time.strftime('%Y%m%d-%H%M%S')}.log")
    with open(log, "w") as fh:
        fh.write(text)
    print(f"fullscreen-slots (host): guest exit {proc.returncode}; log kept at {log}")
    if RIFT_DIED in text:
        print("fullscreen-slots (host): FAILED RUN: vm-exec found rift dead after it; "
              "nothing from it is a measurement (read /tmp/rift.err in the guest)")
        return 4
    if mode == "baseline":
        return max(proc.returncode, ingest(text))
    return proc.returncode


def fetch() -> int:
    """Copy the guest's own copies of its recordings (read only on the guest)."""
    repo = repo_root()
    out = subprocess.run([os.path.join(repo, "scripts", "vm-ssh"),
                          f"cd {GUEST_OUT.replace(os.path.expanduser('~'), '~')} 2>/dev/null && "
                          "for f in */*.json; do echo \"FSSLOTS-SCENARIO $(cat \"$f\")\"; done"],
                         capture_output=True, text=True, timeout=120)
    meta, recs = parse_payload(out.stdout)
    if not recs:
        print("fullscreen-slots: the guest has no recordings")
        return 2
    by_version = {}
    for r in recs:
        by_version.setdefault(r["version"], []).append(r)
    for version, group in by_version.items():
        good = [r for r in group if not r.get("error") and not r["scenario"].startswith("selftest")]
        existing = os.path.join(BASELINES, version, "meta.json")
        meta = {"version": version, "schema": SCHEMA, "run_id": "fetched-" + time.strftime("%Y%m%d-%H%M%S")}
        if os.path.exists(existing):
            with open(existing) as fh:
                meta.update(json.load(fh))
        target = write_baseline(version, meta, good)
        print(f"fullscreen-slots: {len(good)} recording(s) for {version} -> {os.path.relpath(target, repo)}")
    return 0


def report() -> int:
    matrix = load_matrix()
    dirs = baseline_dirs()
    if not dirs:
        print("fullscreen-slots: no baseline yet")
        return 2
    meta, recs = load_baseline(dirs[-1])
    print(f"fullscreen-slots baseline {os.path.basename(dirs[-1])}: {len(recs)} scenario(s), "
          f"display set {meta.get('display_set')}")
    for line in summary_table(matrix, recs):
        print(line)
    for name, rec in sorted(recs.items()):
        print(f"  {name:32} {describe(rec)}")
    return 0


DEFAULT_BUDGET = 480


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline", action="store_true", help="record (guest) or queue and record (host)")
    parser.add_argument("--check", action="store_true", help="compare with the newest baseline")
    parser.add_argument("--selftest", action="store_true", help="offline: doctored recordings must fail")
    parser.add_argument("--selftest-live", action="store_true", help="guest: a wrong state on screen must fail")
    parser.add_argument("--layout")
    parser.add_argument("--action")
    parser.add_argument("--between")
    parser.add_argument("--only", help="scenario names or globs, comma separated")
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET,
                        help="seconds after which no new scenario starts (default %(default)s), "
                             "so a locked run stays under ten minutes")
    parser.add_argument("--ingest", metavar="LOG", help="host: write a saved vm-exec log into baseline/")
    parser.add_argument("--fetch", action="store_true", help="host: copy the guest's recordings into baseline/")
    parser.add_argument("--report", action="store_true", help="the newest baseline as a table")
    parser.add_argument("--list", action="store_true", help="every scenario, and what is excluded")
    args = parser.parse_args()
    matrix = load_matrix()
    if args.list:
        for name in all_scenarios(matrix):
            print(f"  {name}")
        for key_, why in matrix["excluded"].items():
            print(f"  (excluded *.{key_}: {why})")
        return 0
    if args.selftest and not IN_GUEST:
        return selftest(matrix)
    if args.report:
        return report()
    if IN_GUEST:
        if not (args.baseline or args.check or args.selftest or args.selftest_live):
            parser.error("say --baseline, --check, --selftest or --selftest-live")
        return guest_main(args)
    # The host. Nothing below may reach a rift: the one on this Mac manages
    # the developer's own windows.
    if args.ingest:
        with open(args.ingest) as fh:
            return ingest(fh.read())
    if args.fetch:
        return fetch()
    if args.baseline:
        return host_run(args, "baseline")
    if args.check:
        return host_run(args, "check")
    if args.selftest_live:
        return host_run(args, "selftest-live")
    parser.error("say --baseline, --check, --selftest, --selftest-live, --ingest, --fetch, --report or --list")
    return 2


if __name__ == "__main__":
    sys.exit(main())
