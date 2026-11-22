#!/usr/bin/env python3
"""window-lifecycle -- what rift does with a window through its life.

A window closed, ordered out but kept alive, destroyed to accessibility while
the window server goes on drawing it (and the other way round), retitled,
switched away from as a native tab, merged into a tab group or dragged out of
one, and an app relaunched under a new pid. For each transition, in bsp and in
a stack, this records the tree rift keeps for the desktop, which windows rift
calls tiled or floating, whether a slot is held by a window the window server
is not drawing (a ghost tile), whether a window on screen is in neither the
tree nor the floating set (limbo), the decisions the flight recorder logged
(`native_tab`, `hidden_tile_untiled`, `ax_destroyed_retired`,
`fullscreen_slot`), and for a relaunch whether rift adopted the new process.

Run it from the host. It drives the guest through vm-exec, which holds the
guest's lock while it runs:

  python3 harness/window-lifecycle/run.py --baseline [--only CASES] [--modes bsp,stack]
  python3 harness/window-lifecycle/run.py --check    [--only CASES] [--against NAME]
  python3 harness/window-lifecycle/run.py --selftest             # live, in the guest
  python3 harness/window-lifecycle/run.py --selftest --offline   # on the baseline, here
  python3 harness/window-lifecycle/run.py --list

which is exactly

  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/window-lifecycle \\
      harness/window-lifecycle/run.py --baseline ...

followed, for --baseline, by copying the guest's recording back into
baseline/<rift version>/. CASES are case names or the groups `core`, `tabs`
and `apps`, comma-separated. Exit status: 0 clean, 1 a guarded value failed or
(with --strict) anything changed, 2 the harness could not run or reproduce or
rift died, 3 the desktop or its layout mode could not be put back.
"""
import argparse
import copy
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
# In the guest vm-exec puts this script in ~/rift-harness/harness/ and the
# pushed directory beside it; on the host the script sits inside it.
ROOT = (os.path.join(HERE, "window-lifecycle")
        if os.path.isdir(os.path.join(HERE, "window-lifecycle")) else HERE)
BASELINES = os.path.join(ROOT, "baseline")
FIXTURES = os.path.join(ROOT, "fixtures")
HOME = os.path.expanduser("~")
_WHERE = os.environ.get("WL_WHERE")
IN_GUEST = _WHERE == "guest" or (
    _WHERE != "host" and os.path.exists(os.path.join(HOME, "rift-harness/bin/rift-cli")))

BIN = os.path.join(HOME, "rift-harness/bin")
CLI = os.path.join(BIN, "rift-cli")
RIFT = os.path.join(BIN, "rift")
DTOOL = os.path.join(BIN, "dtool")
MTOOL = os.path.join(BIN, "mtool")
LIFEAPP = os.path.join(BIN, "lifeapp")
WORK = os.path.join(HOME, "rift-harness/window-lifecycle")
SOCK = "/tmp/wl-lifeapp.sock"
LIFELOG = "/tmp/wl-lifeapp.log"
DUMP = "/tmp/wl-flight.txt"

VM_HOST = "{}@{}".format(os.environ.get("RIFT_VM_USER", "vm"),
                         os.environ.get("RIFT_VM_IP", "192.168.64.6"))
SSH = ["ssh", "-i", os.path.join(HOME, ".ssh/id_rift_vm"), "-o", "IdentitiesOnly=yes",
       "-o", "UserKnownHostsFile=" + os.path.join(HOME, ".ssh/known_hosts_rift_vm"),
       "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
       "-o", "ConnectTimeout=10"]

# A slot whose window is not drawn leaves its share of the tiling area bare.
# With 5 px gaps the drawn tiles of a healthy desktop cover about 99% of it,
# and one ghost among three tiles leaves at least a quarter uncovered.
COVERAGE_MIN = 0.90
COVERAGE_STEP = 10
# native_tabs.rs holds a departed tab for one second (TAB_SWITCH_WINDOW)
# while discovery names its replacement; reading before then reads the hold.
TAB_SETTLE = 1.4

# The decisions compared against the baseline. TR-04 names the first three as
# what the harnesses observe; a rename in the reactor rewrite would blind every
# harness that reads them without failing anything, so losing one is a change.
DECISION_ACTS = ("native_tab", "hidden_tile_untiled", "ax_destroyed_retired",
                 "fullscreen_slot", "ghost_leaf", "float_rescued")
# Logged for a window again and again -- while it is out of place, and on
# every frame write the arrange found already done -- so counted only.
NOISY_ACTS = ("layout_stale_cache", "layout_skip")
# The reactor events that make up a window's identity and lifecycle. Recorded
# as evidence that the helper reproduced what it meant to, and compared only by
# count: the reactor rewrite is free to rename them. The exception is TR-03,
# which guarantees the window server's appear and destroy events are in the
# recorder at all, and is guarded in `close` and `tab-switch`.
LIFECYCLE_EVENTS = (
    "WindowCreated", "WindowDestroyed", "WindowInvalidated", "WindowServerDestroyed",
    "WindowServerAppeared", "WindowServerVisibilityChanged", "WindowsDiscovered",
    "ApplicationLaunched", "ApplicationTerminated", "ApplicationThreadTerminated",
    "WindowTitleChanged", "ApplicationGloballyActivated",
)


class Invalid(Exception):
    """The case could not set up or reproduce what it is about."""


class Skip(Exception):
    """The case cannot run in the guest as it is now (an app in someone's use)."""


class Cannot(Exception):
    """The run cannot start: rift not answering, a fullscreen display, a helper
    in the way. Exit status 2, never a verdict on rift."""


# =========================================================== pure: summaries
#
# Everything from here to the guest section works on recorded observations
# only, so the offline selftest and --check can judge a recording again
# without the guest.

def wid_key(wid):
    wid = wid or {}
    return "{}:{}".format(wid.get("pid"), wid.get("idx"))


def window_ws(w):
    """The window-server id rift reports for a window, as a string key."""
    ws = w.get("window_server_id")
    if ws is None:
        ws = (w.get("id") or {}).get("idx")
    return str(ws)


def rect_of(fr):
    fr = fr or {}
    o, s = fr.get("origin") or {}, fr.get("size") or {}
    return (float(o.get("x", 0)), float(o.get("y", 0)),
            float(s.get("width", 0)), float(s.get("height", 0)))


def coverage(area, rects, step=COVERAGE_STEP):
    """Share of `area` under at least one of `rects`, sampled on a grid."""
    x0, y0, w, h = area
    if w <= 0 or h <= 0:
        return None
    total = covered = 0
    y = y0 + step / 2.0
    while y < y0 + h:
        x = x0 + step / 2.0
        while x < x0 + w:
            total += 1
            for rx, ry, rw, rh in rects:
                if rx <= x < rx + rw and ry <= y < ry + rh:
                    covered += 1
                    break
            x += step
        y += step
    return covered / total if total else None


def covers_a_display(rect, displays):
    """A window in native fullscreen covers its whole display, menu bar
    included, and is in neither set without being in limbo. chaos's allowance
    ("about as large as a display") also excuses every tile of a stack, which
    fills the visible frame, so here the window has to reach above the
    visible frame -- over the menu bar -- as only fullscreen does."""
    x, y, w, h = rect
    return any(abs(x - dx) <= 2 and abs(w - dw) <= 2 and h >= dh + 20
               for dx, dy, dw, dh in displays)


def is_mine(label):
    return bool(label) and not label.startswith("foreign:")


def summarize(raw, labels, procs):
    """One observation, reduced to what is judged and compared.

    `labels` maps window-server ids to the names this harness gave its own
    windows (`g1.w2`, `Finder.1`). Anything else is `foreign:<app>`: another
    harness's window, kept out of the verdicts but not out of the geometry.
    """
    lay = raw.get("layout") if isinstance(raw.get("layout"), dict) else {}
    wins = [w for w in (raw.get("windows") or []) if isinstance(w, dict)]
    frames = raw.get("frames") or {}
    ws_info = raw.get("ws") or {}
    by_ws = {window_ws(w): w for w in wins}
    by_key = {wid_key(w.get("id")): window_ws(w) for w in wins}
    app_of = {window_ws(w): w.get("app_name") for w in wins}

    def ws_of(wid):
        return by_key.get(wid_key(wid), str((wid or {}).get("idx")))

    def name(ws):
        return labels.get(ws) or "foreign:" + str(app_of.get(ws) or "?")

    tree_raw = lay.get("container_tree") if isinstance(lay.get("container_tree"), dict) else None
    leaves = []
    # From 0.8.6-plus.1 a window that is minimized, hidden or ordered out
    # keeps its slot as a leaf that takes no part in the layout (upstream's
    # slot preservation, adopted in place of the fork's untiling). The layout
    # query gives such a leaf no frame: the layout allocated it nothing, so it
    # leaves no bare tile, and it is set aside rather than a leaf. A build
    # that reports no frames reports every leaf as taking part.
    set_aside = []

    def allocated(node):
        f = node.get("frame")
        if not isinstance(f, dict):
            return True
        size = f.get("size") if isinstance(f.get("size"), dict) else f
        return (size.get("width") or 0) > 0 and (size.get("height") or 0) > 0

    def walk(node):
        if not isinstance(node, dict):
            return
        if node.get("window_id"):
            (leaves if allocated(node) else set_aside).append(ws_of(node["window_id"]))
        for child in node.get("children") or []:
            walk(child)

    walk(tree_raw)

    def norm(node):
        out = {"type": node.get("node_type")}
        if node.get("layout_kind"):
            out["kind"] = node["layout_kind"]
        if node.get("role"):
            out["role"] = node["role"]
        if node.get("window_id"):
            out["window"] = name(ws_of(node["window_id"]))
        if node.get("is_fullscreen"):
            out["fullscreen"] = True
        kids = [norm(c) for c in node.get("children") or [] if isinstance(c, dict)]
        if kids:
            out["children"] = kids
        return out

    # `is_tiled` is the fork's (3c938e7). A build that stops reporting it
    # would otherwise read as every tiled window being in limbo, so then a
    # window is tiled when it is a leaf, and the summary says which was used.
    reports_tiled = any("is_tiled" in w for w in wins) or not wins

    def tiled(ws, w):
        return bool(w.get("is_tiled")) if reports_tiled else ws in leaves

    windows = {}
    for ws, label in labels.items():
        w = by_ws.get(ws)
        info = ws_info.get(ws) or {}
        windows[label] = {
            "listed": w is not None,
            "tiled": bool(w and tiled(ws, w)),
            "floating": bool(w and w.get("is_floating")),
            "leaf": ws in leaves,
            "set_aside": ws in set_aside,
            "drawn": ws in frames,
            "exists": info.get("exists"),
            "title": (w or {}).get("title"),
        }

    leaf_names = [name(ws) for ws in leaves]
    ghosts = [name(ws) for ws in leaves if ws not in frames]
    displays = [tuple(r) for r in raw.get("display_rects") or []]
    limbo = []
    for ws, w in by_ws.items():
        if tiled(ws, w) or w.get("is_floating") or ws not in frames:
            continue
        if covers_a_display(tuple(frames[ws]), displays):
            continue
        limbo.append(name(ws))
    area = rect_of(tree_raw.get("frame")) if tree_raw else None
    drawn_tiles = [tuple(frames[ws]) for ws in leaves if ws in frames]
    cov = coverage(area, drawn_tiles) if (area and leaves) else None
    app_pids = {a.get("pid") for a in raw.get("apps") or [] if isinstance(a, dict)}
    focused = next((name(window_ws(w)) for w in wins if w.get("is_focused")), None)
    return {
        "mode": lay.get("mode"),
        "tree": norm(tree_raw) if tree_raw else None,
        "leaves": leaf_names,
        "set_aside": [name(ws) for ws in set_aside],
        "mine_leaves": [l for l in leaf_names if is_mine(l)],
        "foreign": sorted({l for l in leaf_names if not is_mine(l)}),
        "windows": windows,
        "ghosts": [g for g in ghosts if is_mine(g)],
        "foreign_ghosts": [g for g in ghosts if not is_mine(g)],
        "limbo": [l for l in limbo if is_mine(l)],
        "foreign_limbo": [l for l in limbo if not is_mine(l)],
        "coverage": round(cov, 3) if cov is not None else None,
        "focused": focused,
        "procs": dict(procs),
        "adopted": {k: (pid in app_pids) for k, pid in procs.items()},
        "is_tiled_reported": reports_tiled,
    }


# ============================================================ pure: verdicts

def _state_text(label, st):
    if not st:
        return "{}: never seen".format(label)
    flags = [k for k in ("listed", "leaf", "set_aside", "tiled", "floating", "drawn") if st.get(k)]
    if st.get("exists") is False:
        flags.append("gone from the window server")
    return "{}: {}".format(label, ", ".join(flags) if flags else "not listed, not drawn")


def _phase(phases, name):
    return next((p for p in phases if p["name"] == name), None)


def _live_frame(ph, label):
    ws = next((k for k, v in (ph.get("labels") or {}).items() if v == label), None)
    fr = ((ph.get("raw") or {}).get("frames") or {}).get(ws)
    return list(fr) if fr else None


def describe_guard(g):
    k = g[0]
    text = {
        "gone": "{} has left rift's record and its tree",
        "leaf": "{} holds a leaf",
        "not_leaf": "{} holds no leaf",
        "listed": "rift lists {}",
        "tiled": "{} is tiled",
        "floating": "{} is floating",
    }
    if k in text:
        return text[k].format(g[1])
    if k == "drawn":
        return "the window server {} {}".format("draws" if g[2] else "does not draw", g[1])
    if k == "ws_exists":
        return "the window server {} {}".format("still has" if g[2] else "has destroyed", g[1])
    if k == "leaf_count":
        return "{} of this harness's windows{} hold leaves".format(g[1], " named " + g[2] + "*" if g[2] else "")
    if k == "one_leaf_of":
        return "exactly one of {} holds a leaf, a drawn one{}".format(
            "/".join(g[1]), ", " + g[2] if g[2] else "")
    if k == "order_like":
        return "leaf order as in {}{}".format(g[1], " with " + json.dumps(g[2]) if g[2] else "")
    if k == "order_kept":
        return "the leaves of {} keep their order{}, whatever joined them".format(
            g[1], " with " + json.dumps(g[2]) if g[2] else "")
    if k == "mode":
        return "the desktop is in {}".format(g[1])
    if k == "title":
        return "{} is titled {!r}".format(g[1], g[2])
    if k == "adopted":
        return "rift has adopted {} (query applications lists its pid)".format(g[1])
    if k == "proc_gone":
        return "rift has let go of the exited {}".format(g[1])
    if k == "flipped":
        return "toggle-float changed {} from what it was at {}".format(g[1], g[2])
    if k == "same_frame":
        return "{} is drawn at the frame {} had at {}, within the 2 px a tab switch is matched by".format(
            g[3], g[1], g[2])
    if k == "frame_differs":
        return "{} is drawn more than 2 px from the frame {} had at {} (the tab bar changed it)".format(
            g[3], g[1], g[2])
    if k == "flight":
        return "the flight recorder dumps, starting with a Flight line (TR-01)"
    if k == "identity":
        return "the dump carries {}'s AX identity, {} (TR-01, TR-03)".format(
            g[1], ", ".join("{}={}".format(f, v) for f, v in sorted(g[2].items())))
    if k in ("act", "no_act", "event"):
        what = "{}{}{}".format(g[1], " for " + g[2] if g[2] else "", " ~" + g[3] if g[3] else "")
        return {"act": "the recorder logged {}", "no_act": "the recorder did not log {}",
                "event": "the recorder saw {}"}[k].format(what)
    return json.dumps(g)


def judge(g, ph, phases):
    """(ok, detail) for one guard against one phase."""
    s = ph["summary"]
    win = s.get("windows") or {}
    k = g[0]

    def st(label):
        return win.get(label) or {}

    if k == "gone":
        x = st(g[1])
        return (not x.get("listed") and not x.get("leaf"), _state_text(g[1], x))
    if k == "listed":
        # A window set aside (see `summarize`) is one rift still holds, slot
        # and all, though from 0.8.6-plus.1 `query windows` leaves out a
        # window that is minimized, ordered out or in native fullscreen.
        x = st(g[1])
        return (bool(x.get("listed") or x.get("set_aside")), _state_text(g[1], x))
    if k in ("leaf", "tiled", "floating"):
        return (bool(st(g[1]).get(k)), _state_text(g[1], st(g[1])))
    if k == "not_leaf":
        return (not st(g[1]).get("leaf"), _state_text(g[1], st(g[1])))
    if k == "drawn":
        return (bool(st(g[1]).get("drawn")) == bool(g[2]), _state_text(g[1], st(g[1])))
    if k == "ws_exists":
        have = st(g[1]).get("exists")
        return (have is bool(g[2]), "window server: {}".format(
            {True: "has it", False: "does not have it", None: "not asked"}[have]))
    if k == "leaf_count":
        leaves = [l for l in s.get("mine_leaves") or [] if not g[2] or l.startswith(g[2])]
        return (len(leaves) == g[1], "{} leaves {}".format(len(leaves), leaves))
    if k == "one_leaf_of":
        held = [l for l in g[1] if st(l).get("leaf")]
        ok = len(held) == 1 and bool(st(held[0]).get("drawn")) and (not g[2] or held == [g[2]])
        drawn = [l for l in g[1] if st(l).get("drawn")]
        return (ok, "leaves {}, drawn {}".format(held, drawn))
    if k == "order_like":
        ref = _phase(phases, g[1])
        if not ref:
            return (False, "no phase {}".format(g[1]))
        subst = g[2] or {}
        want = [subst.get(l, l) for l in ref["summary"].get("mine_leaves") or []]
        have = s.get("mine_leaves") or []
        return (have == want, "{} (want {})".format(have, want))
    if k == "order_kept":
        ref = _phase(phases, g[1])
        if not ref:
            return (False, "no phase {}".format(g[1]))
        subst = g[2] or {}
        want = [subst.get(l, l) for l in ref["summary"].get("mine_leaves") or []]
        have = [l for l in s.get("mine_leaves") or [] if l in want]
        return (have == want, "{} among {} (want {})".format(have, s.get("mine_leaves"), want))
    if k == "mode":
        return (s.get("mode") == g[1], "mode {}".format(s.get("mode")))
    if k == "title":
        return (st(g[1]).get("title") == g[2], "title {!r}".format(st(g[1]).get("title")))
    if k == "adopted":
        pid = (s.get("procs") or {}).get(g[1])
        ok = bool((s.get("adopted") or {}).get(g[1]))
        return (ok, "pid {} {} in query applications".format(pid, "is" if ok else "is not"))
    if k == "proc_gone":
        pid = (s.get("procs") or {}).get(g[1])
        ok = not (s.get("adopted") or {}).get(g[1])
        return (ok, "pid {} {} in query applications".format(pid, "is not" if ok else "is still"))
    if k == "flipped":
        ref = _phase(phases, g[2])
        if not ref:
            return (False, "no phase {}".format(g[2]))
        a = (ref["summary"].get("windows") or {}).get(g[1]) or {}
        b = st(g[1])
        before = (bool(a.get("tiled")), bool(a.get("floating")))
        after = (bool(b.get("tiled")), bool(b.get("floating")))
        fmt = lambda t: "tiled" if t[0] else "floating" if t[1] else "neither"
        listed = "" if b.get("listed") else " (rift does not list it)"
        return (before != after, "{} -> {}{}".format(fmt(before), fmt(after), listed))
    if k in ("same_frame", "frame_differs"):
        # The drawn frame of g[3] now against the drawn frame g[1] had at
        # phase g[2]: how native_tabs.rs matches a tab to the one it replaces.
        ref = _phase(phases, g[2])
        a = _live_frame(ref, g[1]) if ref else None
        b = _live_frame(ph, g[3])
        if a is None or b is None:
            return (False, "no drawn frame for {} at {} or {} now".format(g[1], g[2], g[3]))
        delta = max(abs(x - y) for x, y in zip(a, b))
        same = delta <= 2
        return (same if k == "same_frame" else not same,
                "{} {} at {}, {} {} now: {} px apart".format(g[1], a, g[2], g[3], b, delta))
    if k == "flight":
        return (bool(ph.get("flight")), "dumped" if ph.get("flight") else
                "no Flight line: the dump failed or its format changed")
    if k == "identity":
        info = (ph.get("identity") or {}).get(g[1])
        if not info:
            return (False, "no WindowInfo for {} in the dump".format(g[1]))
        bad = sorted(f for f, want in (g[2] or {}).items() if info.get(f) != want)
        return (not bad, json.dumps(info, sort_keys=True))
    if k in ("act", "no_act", "event"):
        pool = ph.get("events" if k == "event" else "acts") or []
        hits = [x for x in pool if x.split(" ", 1)[0] == g[1]
                and (not g[2] or '"{}"'.format(g[2]) in x)
                and (not g[3] or g[3] in x)]
        ok = not hits if k == "no_act" else bool(hits)
        return (ok, "; ".join(hits[:3]) if hits else "none logged")
    return (False, "unknown guard {}".format(g))


def invariants(s):
    """What every phase of every case must show, whatever the case says."""
    out = [("no ghost tile", not s.get("ghosts"),
            "leaves the window server is not drawing: {}".format(s.get("ghosts"))),
           ("no window in limbo", not s.get("limbo"),
            "drawn, but neither tiled nor floating: {}".format(s.get("limbo")))]
    cov = s.get("coverage")
    if cov is not None and not s.get("foreign_ghosts"):
        out.append(("the drawn tiles cover the tiling area", cov >= COVERAGE_MIN,
                    "{:.0%} of it is under a drawn tile".format(cov)))
    return out


def evaluate(ph, phases):
    verdicts = []
    for what, ok, detail in invariants(ph["summary"]):
        verdicts.append({"severity": "FAIL", "what": what, "ok": ok, "detail": detail,
                         "guard": ["invariant", what]})
    for key, severity in (("guards", "FAIL"), ("pre", "INVALID"), ("evidence", "NOTE")):
        for g in ph.get(key) or []:
            ok, detail = judge(g, ph, phases)
            verdicts.append({"severity": severity, "what": describe_guard(g), "ok": ok,
                             "detail": detail, "guard": g})
    return verdicts


def rejudge(rec):
    """Summaries and verdicts again from a recording's raw observations."""
    for ph in rec.get("phases") or []:
        ph["summary"] = summarize(ph["raw"], ph["labels"], ph.get("procs") or {})
    for ph in rec.get("phases") or []:
        ph["verdicts"] = evaluate(ph, rec["phases"])
    return rec


def failures(rec):
    out = []
    for ph in rec.get("phases") or []:
        for v in ph.get("verdicts") or []:
            if not v["ok"] and v["severity"] in ("FAIL", "INVALID"):
                out.append((v["severity"], ph["name"], v["what"], v["detail"], v["guard"]))
    if rec.get("status") == "invalid":
        out.append(("INVALID", "-", "the case could not reproduce its situation",
                    rec.get("reason") or "", ["status"]))
    if rec.get("status") == "error":
        out.append(("INVALID", "-", "the harness raised", rec.get("reason") or "", ["status"]))
    if rec.get("status") == "rift-died":
        out.append(("FAIL", "-", "rift crashed or was restarted during this case",
                    rec.get("reason") or "", ["status"]))
    return out


# ========================================================== pure: comparing

def decision_acts(ph):
    return sorted({a for a in ph.get("acts") or [] if a.split(" ", 1)[0] in DECISION_ACTS})


def compare(now, base):
    """Findings for one case against its baseline: (severity, phase, text).

    A guard or invariant failing now is reported by `failures`; this says
    what changed. A change is not a regression by itself, but every change
    needs a reason before the build is accepted.
    """
    out = []
    if base is None:
        return [("NOTE", "-", "no baseline recording for this case")]
    if now.get("status") != base.get("status"):
        out.append(("CHANGE", "-", "status {} -> {}".format(base.get("status"), now.get("status"))))
    bph = {p["name"]: p for p in base.get("phases") or []}
    seen = set()
    for p in now.get("phases") or []:
        seen.add(p["name"])
        b = bph.get(p["name"])
        if not b:
            out.append(("CHANGE", p["name"], "phase not in the baseline"))
            continue
        s, t = p["summary"], b["summary"]
        if s.get("mode") != t.get("mode"):
            out.append(("CHANGE", p["name"], "mode {} -> {}".format(t.get("mode"), s.get("mode"))))
        if s.get("mine_leaves") != t.get("mine_leaves"):
            out.append(("CHANGE", p["name"], "leaves {} -> {}".format(
                t.get("mine_leaves"), s.get("mine_leaves"))))
        for label in sorted(set(s.get("windows") or {}) | set(t.get("windows") or {})):
            a = (t.get("windows") or {}).get(label) or {}
            c = (s.get("windows") or {}).get(label) or {}
            diff = ["{} {}->{}".format(f, bool(a.get(f)), bool(c.get(f)))
                    for f in ("listed", "leaf", "tiled", "floating", "drawn")
                    if bool(a.get(f)) != bool(c.get(f))]
            if diff:
                out.append(("CHANGE", p["name"], "{}: {}".format(label, ", ".join(diff))))
        if (not s.get("foreign") and not t.get("foreign")
                and s.get("tree") != t.get("tree")):
            out.append(("CHANGE", p["name"], "tree {} -> {}".format(
                json.dumps(t.get("tree"), sort_keys=True), json.dumps(s.get("tree"), sort_keys=True))))
        if s.get("is_tiled_reported", True) != t.get("is_tiled_reported", True):
            out.append(("CHANGE", p["name"], "query windows {} is_tiled; tiled is read from the tree".format(
                "no longer reports" if not s.get("is_tiled_reported", True) else "reports again")))
        if (s.get("adopted") or {}) != (t.get("adopted") or {}):
            out.append(("CHANGE", p["name"], "adopted {} -> {}".format(t.get("adopted"), s.get("adopted"))))
        was, now_acts = set(decision_acts(b)), set(decision_acts(p))
        for a in sorted(was - now_acts):
            out.append(("CHANGE", p["name"], "no longer logged: " + a))
        for a in sorted(now_acts - was):
            out.append(("CHANGE", p["name"], "newly logged: " + a))
        if len(p.get("events") or []) != len(b.get("events") or []):
            out.append(("NOTE", p["name"], "lifecycle events {} -> {}".format(
                len(b.get("events") or []), len(p.get("events") or []))))
        bfail = {json.dumps(v["guard"]) for v in b.get("verdicts") or []
                 if not v["ok"] and v["severity"] in ("FAIL", "INVALID")}
        nfail = {json.dumps(v["guard"]) for v in p.get("verdicts") or []
                 if not v["ok"] and v["severity"] in ("FAIL", "INVALID")}
        for g in sorted(bfail - nfail):
            out.append(("NOTE", p["name"], "passes now, failed in the baseline: " + g))
    for name in bph:
        if name not in seen:
            out.append(("CHANGE", name, "phase missing from this run"))
    return out


# ============================================================ pure: selftest

def injected_faults(rec):
    """Faults put into one recording, each of which the harness must report.

    Each is (name, what it must produce, function(recording) -> bool caught).
    They run on the raw observations, so a fault is found by the same code
    that judges a live run -- not by a parallel path that could pass alone.
    """
    phases = [p for p in rec.get("phases") or [] if (p["summary"].get("mine_leaves"))]
    if not phases:
        return []
    target = phases[-1]
    leaf = target["summary"]["mine_leaves"][0]
    ws = next(k for k, v in target["labels"].items() if v == leaf)
    gone = next((l for l, st in (target["summary"].get("windows") or {}).items()
                 if not st.get("leaf")), None)

    def mutated(fn):
        r = copy.deepcopy(rec)
        ph = next(p for p in r["phases"] if p["name"] == target["name"])
        fn(r, ph)
        return rejudge(r), ph["name"]

    def failed(r, phase, what):
        return any(f[0] == "FAIL" and f[1] == phase and what in f[2] for f in failures(r))

    def ghost(r, ph):
        ph["raw"]["frames"].pop(ws, None)

    def limbo(r, ph):
        for w in ph["raw"]["windows"]:
            if window_ws(w) == ws:
                w["is_tiled"] = False
                w["is_floating"] = False

    def bare(r, ph):
        # Every tile, so a stack (whose members share one frame) shows it too.
        for label in ph["summary"]["mine_leaves"]:
            key = next(k for k, v in ph["labels"].items() if v == label)
            if key in ph["raw"]["frames"]:
                x, y, w, h = ph["raw"]["frames"][key]
                ph["raw"]["frames"][key] = [x, y, 10, 10]

    def wrong_leaf(r, ph):
        ph["guards"].append(["leaf", gone or "g1.nosuch"])

    def wrong_act(r, ph):
        ph["guards"].append(["act", "native_tab", None, "no such detail"])

    def unadopted(r, ph):
        ph["raw"]["apps"] = []
        ph["procs"] = dict(ph.get("procs") or {}, g1=ph.get("procs", {}).get("g1", 1))
        ph["guards"].append(["adopted", "g1"])

    def changed():
        b = copy.deepcopy(rec)
        bt = next(p for p in b["phases"] if p["name"] == target["name"])
        bt["summary"]["mine_leaves"] = list(reversed(bt["summary"]["mine_leaves"])) + ["g1.extra"]
        bt["summary"]["windows"][leaf]["tiled"] = not bt["summary"]["windows"][leaf]["tiled"]
        bt["acts"] = list(bt.get("acts") or []) + ['native_tab ["g1.extra","swapped in"]']
        found = compare(rec, b)
        texts = [f[2] for f in found if f[0] == "CHANGE" and f[1] == target["name"]]
        return (any(t.startswith("leaves ") for t in texts)
                and any(t.startswith(leaf + ":") for t in texts)
                and any("no longer logged" in t for t in texts))

    def check(fn, what):
        r, phase = mutated(fn)
        return failed(r, phase, what)

    return [
        ("a leaf whose window is not drawn", "FAIL no ghost tile",
         lambda: check(ghost, "no ghost tile")),
        ("a drawn window in neither the tree nor the floating set", "FAIL no window in limbo",
         lambda: check(limbo, "no window in limbo")),
        ("tiles drawn at a sliver of their slots", "FAIL the drawn tiles cover the tiling area",
         lambda: check(bare, "cover the tiling area")),
        ("a wrong expectation: {} holds a leaf".format(gone), "FAIL holds a leaf",
         lambda: check(wrong_leaf, "holds a leaf")),
        ("a wrong expectation: a native_tab act", "FAIL the recorder logged",
         lambda: check(wrong_act, "the recorder logged")),
        ("an app missing from query applications", "FAIL rift has adopted",
         lambda: check(unadopted, "rift has adopted")),
        ("a baseline with another leaf order, tile state and act", "CHANGE x3", changed),
        ("rift's pid changing during the case", "FAIL rift crashed",
         lambda: any(f[0] == "FAIL" and "rift crashed" in f[2]
                     for f in failures(dict(copy.deepcopy(rec), status="rift-died",
                                            reason="pid 1 before, None after")))),
    ]


def run_faults(rec, label):
    rows = injected_faults(rejudge(copy.deepcopy(rec)))
    if not rows:
        print("  {}: no phase with leaves to put faults into".format(label))
        return 0, 1
    caught = 0
    for name, want, fn in rows:
        try:
            ok = bool(fn())
        except Exception as exc:          # a fault that crashes the judge is not caught
            ok = False
            name += " (raised {})".format(exc)
        caught += ok
        print("  {} {:<58} {}".format("caught " if ok else "MISSED ", name, want), flush=True)
    return caught, len(rows)


# ============================================================ recordings

def baseline_dirs():
    out = []
    if os.path.isdir(BASELINES):
        for name in os.listdir(BASELINES):
            manifest = os.path.join(BASELINES, name, "MANIFEST.json")
            if os.path.exists(manifest):
                with open(manifest) as fh:
                    out.append((json.load(fh).get("recorded_at", 0), name))
    return [name for _, name in sorted(out)]


def load_baseline(name=None):
    names = baseline_dirs()
    if not names:
        return None, None, {}
    name = name or names[-1]
    path = os.path.join(BASELINES, name)
    if not os.path.isdir(path):
        raise SystemExit("no baseline {} (have: {})".format(name, ", ".join(names)))
    with open(os.path.join(path, "MANIFEST.json")) as fh:
        manifest = json.load(fh)
    cases = {}
    for f in sorted(os.listdir(path)):
        if f.endswith(".json") and f != "MANIFEST.json":
            with open(os.path.join(path, f)) as fh:
                rec = json.load(fh)
            cases["{}/{}".format(rec["case"], rec["mode"])] = rec
    return name, manifest, cases


def display_mismatch(manifest, display):
    """Why a baseline cannot be compared with this display, or None. Slots,
    minimum sizes and coverage all scale with the main display's visible
    frame -- the display less the menu bar and the Dock -- so a recording
    from another size measures something else."""
    want = (manifest.get("display") or {}).get("size")
    if want != display.get("size"):
        return "the baseline was recorded on a {} visible frame, this one is {}".format(
            want, display.get("size"))
    return None


def geometry_notes(manifest, geometry):
    """Differences in the rest of the display set and the Dock, which other
    harnesses change between runs. The cases here use only the main
    display, so these are reported, and the main display's visible frame is
    what decides whether a comparison is refused."""
    was = manifest.get("geometry") or {}
    notes = []
    if not was:
        return ["the baseline did not record the display set or the Dock"]
    a = sorted((d.get("name"), tuple(d.get("visible_frame") or [])) for d in was.get("displays") or [])
    b = sorted((d.get("name"), tuple(d.get("visible_frame") or [])) for d in geometry.get("displays") or [])
    if a != b:
        notes.append("display set {} -> {}".format(a, b))
    if (was.get("dock") or {}) != (geometry.get("dock") or {}):
        notes.append("Dock {} -> {}".format(was.get("dock"), geometry.get("dock")))
    return notes


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


# ======================================================== guest: primitives

def run_cmd(args, timeout=20):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", str(exc)


def query(*args):
    rc, out, _ = run_cmd([CLI, "query"] + list(args))
    if rc != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def execute(*args, timeout=30):
    rc, out, err = run_cmd([CLI, "execute"] + list(args), timeout=timeout)
    return rc, (out + " " + err).strip()


def live_frames():
    """Window-server id -> [x, y, w, h] of every on-screen layer-0 window."""
    rc, out, _ = run_cmd([DTOOL, "frames"])
    frames = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 5:
            try:
                frames[parts[0]] = [int(float(v)) for v in parts[1:]]
            except ValueError:
                pass
    return frames


def pids_of(name):
    rc, out, _ = run_cmd(["pgrep", "-x", name])
    return [int(p) for p in out.split() if p.isdigit()]


_CHILDREN = {}


def pid_alive(pid):
    # A lifeapp this script started stays a zombie until it is reaped, and a
    # zombie answers kill(0): the relaunch would wait for an exit forever.
    child = _CHILDREN.get(pid)
    if child is not None:
        return child.poll() is None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def wait_exit(pid, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def rift_pid():
    pids = pids_of("rift")
    return pids[0] if pids else None


def geometry_now():
    """The display set and the Dock as the run found them. Other harnesses
    legitimately move the Dock, hide it and add or resize displays between
    runs, and a geometry baseline that does not say which it saw is noise."""
    displays = query("displays") or []
    rc, bounds, _ = run_cmd([DTOOL, "list"])
    dock = {}
    for key in ("orientation", "autohide", "tilesize"):
        rc, value, _ = run_cmd(["defaults", "read", "com.apple.dock", key])
        dock[key] = value if rc == 0 else None   # unset: the default, bottom and shown
    return {
        "displays": [{"name": d.get("name"), "screen_id": d.get("screen_id"),
                      "visible_frame": [int(v) for v in rect_of(d.get("frame"))]}
                     for d in displays],
        "bounds": bounds.splitlines(),
        "dock": dock,
    }


def rift_version():
    rc, out, _ = run_cmd([RIFT, "--version"])
    return out.split()[-1] if rc == 0 and out else None


class Lifeapp:
    """The helper's socket. One connection per command."""

    def __init__(self, sock=SOCK):
        self.sock = sock

    def send(self, line, timeout=8.0):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(self.sock)
            s.sendall((line + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        return json.loads(buf.decode() or "{}")

    def ask(self, line, timeout=2.0):
        try:
            return self.send(line, timeout)
        except (OSError, ValueError):
            return None

    def wait(self, generation=None, timeout=15.0):
        end = time.time() + timeout
        while time.time() < end:
            r = self.ask("ping", 1.0)
            if r and r.get("ok") and (generation is None or r.get("generation") == generation):
                return r
            time.sleep(0.2)
        return None


def ensure_lifeapp():
    """Build lifeapp in the guest from the pushed source, unless the binary
    there was built from exactly this source. A binary at that path that this
    harness did not build is someone else's helper, and is left alone."""
    src = os.path.join(ROOT, "lifeapp.m")
    stamp = os.path.join(WORK, "lifeapp.sha256")
    with open(src, "rb") as fh:
        want = hashlib.sha256(fh.read()).hexdigest()
    have = open(stamp).read().strip() if os.path.exists(stamp) else None
    if os.path.exists(LIFEAPP) and have == want:
        return "lifeapp up to date ({})".format(want[:12])
    if os.path.exists(LIFEAPP) and have is None:
        raise Cannot("{} exists and was not built by this harness; refusing to replace it".format(LIFEAPP))
    os.makedirs(WORK, exist_ok=True)
    tmp = os.path.join(WORK, "lifeapp.new")
    rc, out, err = run_cmd(["clang", "-fobjc-arc", "-framework", "Cocoa", "-o", tmp, src], timeout=180)
    if rc != 0:
        raise Cannot("lifeapp did not build:\n" + out + err)
    os.replace(tmp, LIFEAPP)
    with open(stamp, "w") as fh:
        fh.write(want + "\n")
    return "lifeapp built ({})".format(want[:12])


def start_lifeapp(at, windows, generation=1, stall_ms=0, size=(640, 420)):
    log = open(LIFELOG, "a")
    proc = subprocess.Popen(
        [LIFEAPP, "--sock", SOCK, "--at", str(int(at[0])), str(int(at[1])),
         "--size", str(size[0]), str(size[1]), "--windows", str(windows),
         "--generation", str(generation), "--stall-ms", str(stall_ms), "--log", LIFELOG],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    log.close()
    _CHILDREN[proc.pid] = proc
    return proc


def stop_lifeapp():
    """Quit every lifeapp, politely first. The name is this harness's own."""
    life = Lifeapp()
    if life.ask("quit", 1.5):
        time.sleep(0.5)
    for pid in pids_of("lifeapp"):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for pid in pids_of("lifeapp"):
        if not wait_exit(pid, 3.0):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    try:
        os.remove(SOCK)
    except OSError:
        pass


ACT_MS = re.compile(r'^Act \{"ms":(\d+),')
EV_MS = re.compile(r'^Ev (\d+) ')
ACT_KIND = re.compile(r'"kind":"([A-Za-z_]+)"')
EV_KIND = re.compile(r'^Ev \d+ \{?"([A-Za-z]+)"')


def read_dump(path):
    """(dumped_at_ms, [(ms, line)] acts, [(ms, line)] events) of a flight
    recorder dump. Only lines are kept; JSON is parsed for the slices asked."""
    acts, evs, dumped = [], [], None
    try:
        with open(path, errors="replace") as fh:
            first = fh.readline()
            if first.startswith("Flight "):
                try:
                    dumped = json.loads(first[7:]).get("dumped_at_ms")
                except ValueError:
                    pass
            for line in fh:
                if line.startswith("Act "):
                    m = ACT_MS.match(line)
                    if m:
                        acts.append((int(m.group(1)), line))
                elif line.startswith("Ev "):
                    m = EV_MS.match(line)
                    if m:
                        evs.append((int(m.group(1)), line))
    except OSError:
        pass
    return dumped, acts, evs


def _ints(v, acc):
    if isinstance(v, bool):
        return
    if isinstance(v, int):
        acc.add(v)
    elif isinstance(v, dict):
        for x in v.values():
            _ints(x, acc)
    elif isinstance(v, list):
        for x in v:
            _ints(x, acc)


def compact(v, labels, pidnames, sid):
    """A payload with this harness's ids replaced by its labels and every
    number that renumbers (other ids, frames, tokens) blanked, so that two
    runs of the same case read the same."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, int):
        if str(v) in labels:
            return labels[str(v)]
        if v in pidnames:
            return "pid:" + pidnames[v]
        if v == sid:
            return "S"
        return "#"
    if isinstance(v, float):
        return "~"
    if isinstance(v, list):
        return [compact(x, labels, pidnames, sid) for x in v[:16]]
    if isinstance(v, dict):
        if set(v) == {"pid", "idx"}:
            return labels.get(str(v.get("idx"))) or "pid:{}:?".format(pidnames.get(v.get("pid"), "?"))
        if "title" in v and "frame" in v:
            sub = v.get("ax_subrole")
            return "info:" + (labels.get(str(v.get("sys_id"))) or "?") + (
                ":" + sub if sub and sub != "AXStandardWindow" else "")
        return {k: compact(x, labels, pidnames, sid) for k, x in sorted(v.items())
                if k not in ("frame", "token", "title", "path", "bundle_id", "localized_name")}
    return "?"


def slice_lines(lines, lo, hi, kinds, labels, pids, sid, kind_of):
    numbers = {int(k) for k in labels if k.lstrip("-").isdigit()}
    pidnames = {pid: key for key, pid in pids.items() if isinstance(pid, int)}
    out = []
    quick = ACT_KIND if kind_of is act_kind else EV_KIND
    for ms, line in lines:
        if ms < lo or ms >= hi:
            continue
        m = quick.search(line)
        if not m or m.group(1) not in kinds:
            continue
        kind, payload = kind_of(line)
        if kind is None or kind not in kinds:
            continue
        acc = set()
        _ints(payload, acc)
        if not (acc & numbers) and not (acc & set(pidnames)):
            continue
        out.append("{} {}".format(kind, json.dumps(compact(payload, labels, pidnames, sid),
                                                   sort_keys=True, separators=(",", ":"))))
    return out


def _window_infos(v):
    if isinstance(v, dict):
        if "sys_id" in v and "ax_role" in v:
            yield v
        for x in v.values():
            for info in _window_infos(x):
                yield info
    elif isinstance(v, list):
        for x in v:
            for info in _window_infos(x):
                yield info


def act_kind(line):
    try:
        entry = json.loads(line[4:])
    except ValueError:
        return None, None
    return entry.get("kind"), entry.get("detail")


def ev_kind(line):
    body = line.split(" ", 2)[2] if line.count(" ") >= 2 else ""
    try:
        entry = json.loads(body)
    except ValueError:
        return None, None
    if isinstance(entry, str):
        return entry, None
    if isinstance(entry, dict) and len(entry) == 1:
        kind = next(iter(entry))
        return kind, entry[kind]
    return None, None


# ============================================================== guest: cases

CASES = []


class Case:
    def __init__(self, name, group, ids, doc, fn, modes):
        self.name, self.group, self.ids, self.doc, self.fn, self.modes = name, group, ids, doc, fn, modes


def case(name, group, ids, doc, modes=("bsp", "stack")):
    def deco(fn):
        CASES.append(Case(name, group, ids, doc, fn, modes))
        return fn
    return deco


def gone(l): return ["gone", l]
def leaf(l): return ["leaf", l]
def not_leaf(l): return ["not_leaf", l]
def listed(l): return ["listed", l]
def drawn(l, yes=True): return ["drawn", l, yes]
def ws_exists(l, yes=True): return ["ws_exists", l, yes]
def leaf_count(n, prefix=None): return ["leaf_count", n, prefix]
def one_leaf_of(labels, which=None): return ["one_leaf_of", list(labels), which]
def order_like(phase, subst=None): return ["order_like", phase, subst or {}]
def order_kept(phase, subst=None): return ["order_kept", phase, subst or {}]
def mode_is(m): return ["mode", m]
def title_is(l, t): return ["title", l, t]
def adopted(key): return ["adopted", key]
def proc_gone(key): return ["proc_gone", key]
def flipped(l, phase): return ["flipped", l, phase]
def act(kind, l=None, text=None): return ["act", kind, l, text]
def no_act(kind, l=None, text=None): return ["no_act", kind, l, text]
def event(kind, l=None, text=None): return ["event", kind, l, text]
def same_frame(old, phase, new): return ["same_frame", old, phase, new]
def frame_differs(old, phase, new): return ["frame_differs", old, phase, new]


# What every window this harness tiles reports to accessibility, and what the
# flight recorder must have kept of it: reading a window's AX identity back
# out of a dump is how the admission questions get answered after the fact.
STANDARD = {"ax_role": "AXWindow", "ax_subrole": "AXStandardWindow",
            "is_standard": True, "is_root": True}
FLIGHT = ["flight"]


def identity_of(l): return ["identity", l, STANDARD]


def tiled_guards(n, *labels):
    return [leaf_count(n), FLIGHT] + [identity_of(l) for l in labels]


class Env:
    """One case in one layout mode: its windows, labels, phases and cleanup."""

    def __init__(self, run, case_, mode):
        self.run, self.case, self.mode = run, case_, mode
        self.sid = run.sid
        self.labels = {}
        self.procs = {}
        self.gen = 0
        self.phases = []
        self.notes = []
        self.started = []          # apps this case launched, quit at the end
        self.closers = []          # windows of always-running apps to close
        self.life = Lifeapp()
        self.life_state = None
        self.t0 = time.time()
        self.mark = self.t0

    # ---------------------------------------------------------- lifeapp

    def lifeapp(self, n):
        """Start a fresh lifeapp with n windows; returns their labels."""
        stop_lifeapp()
        self.gen = 1
        start_lifeapp(self.run.at, n, generation=1)
        reply = self.life.wait(generation=1, timeout=15)
        if not reply:
            raise Invalid("lifeapp did not come up (see {})".format(LIFELOG))
        self.procs["g1"] = reply["pid"]
        names = ["g1.w{}".format(i) for i in range(1, n + 1)]
        self.wait_listed(names)
        # Under the catch-all float rule they open floating; the layout mode
        # is set before anything is tiled, so the tiles land in it.
        if not self.set_mode(self.mode, names[0]):
            raise Invalid("could not put the desktop in {}".format(self.mode))
        return names

    def cmd(self, line, timeout=8.0):
        r = self.life.ask(line, timeout)
        if not r or not r.get("ok"):
            raise Invalid("lifeapp {!r}: {}".format(line, r))
        return r

    def refresh_labels(self):
        st = self.life.ask("state", 1.5)
        if not st or not st.get("ok"):
            return None
        g = st.get("generation")
        self.procs.setdefault("g{}".format(g), st.get("pid"))
        for w in st.get("windows") or []:
            num = int(w.get("number") or 0)
            label = "g{}.{}".format(g, w.get("name"))
            if num <= 0 or self.labels.get(str(num)) == label:
                continue
            # A window that came back under a new number keeps its name; the
            # number it had is the one a stale record would still hold.
            for k, v in list(self.labels.items()):
                if v == label:
                    self.labels[k] = self._superseded(label)
            self.labels[str(num)] = label
        self.life_state = st
        return st

    def _superseded(self, label):
        n = 1
        while "{}~old{}".format(label, n if n > 1 else "") in self.labels.values():
            n += 1
        return "{}~old{}".format(label, n if n > 1 else "")

    def number(self, label):
        return next((int(k) for k, v in self.labels.items() if v == label), None)

    def wait_listed(self, labels, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end:
            self.refresh_labels()
            listed_now = {window_ws(w) for w in self.rift_windows()}
            if all(str(self.number(l)) in listed_now for l in labels):
                return True
            time.sleep(0.4)
        raise Invalid("rift did not list {} on desktop {}".format(labels, self.sid))

    def relaunch(self, stall_ms=0, windows=2, wait=True):
        old = self.procs.get("g{}".format(self.gen))
        self.cmd("relaunch {} {}".format(stall_ms, windows))
        self.gen += 1
        if old and not wait_exit(old, 8.0):
            raise Invalid("the old lifeapp (pid {}) did not exit".format(old))
        key = "g{}".format(self.gen)
        end = time.time() + 10
        while time.time() < end and key not in self.procs:
            rc, out, _ = run_cmd(["pgrep", "-f", "lifeapp --sock {} --generation {}".format(SOCK, self.gen)])
            if out.split():
                self.procs[key] = int(out.split()[0])
            time.sleep(0.1)
        if key not in self.procs:
            raise Invalid("no generation {} lifeapp started".format(self.gen))
        if wait:
            self.wait_relaunched(timeout=15 + stall_ms / 1000.0)

    def wait_relaunched(self, timeout=15.0):
        if not self.life.wait(generation=self.gen, timeout=timeout):
            raise Invalid("generation {} lifeapp never answered".format(self.gen))
        self.refresh_labels()

    def click(self, label):
        st = self.refresh_labels() or {}
        w = next((x for x in st.get("windows") or []
                  if "g{}.{}".format(st.get("generation"), x.get("name")) == label), None)
        if not w:
            raise Invalid("no window {} to click".format(label))
        x, y, ww, hh = w["frame"]
        run_cmd([MTOOL, "click", str(int(x + ww / 2)), str(int(y + hh / 2))])

    # ---------------------------------------------------------- real apps

    def open_app(self, app, argv, timeout=15.0, closer=False, own=True):
        """Open a real app's window on the test desktop and name it.

        `own` launches a fresh instance (`open -n`) that this case owns and
        quits, so an instance another harness left running -- TextEdit nearly
        always is -- is never touched. Finder has one instance and is never
        quit: its window is closed instead (`closer`).
        """
        before = {window_ws(w) for w in self.rift_windows()}
        run_cmd(argv)
        end = time.time() + timeout
        while time.time() < end:
            for w in self.rift_windows():
                ws = window_ws(w)
                if w.get("app_name") == app and ws not in before and ws not in self.labels:
                    label = self.new_label(app, ws)
                    self.procs[app] = (w.get("id") or {}).get("pid")
                    if own and app not in self.started:
                        self.started.append(app)
                    if closer:
                        self.closers.append(label)
                    return label
            time.sleep(0.4)
        raise Invalid("{} did not open a window on desktop {}".format(app, self.sid))

    def new_label(self, app, ws):
        n = 1 + sum(1 for v in self.labels.values() if v.startswith(app + "."))
        label = "{}.{}".format(app, n)
        self.labels[str(ws)] = label
        return label

    def app_numbers(self, app):
        """Every layer-0 window-server window the app owns, on screen or not."""
        pid = self.procs.get(app)
        r = self.life.ask("wslist {}".format(pid), 2.0) if pid else None
        return sorted(str(item.get("number")) for item in (r or {}).get("windows") or []
                      if item.get("layer") == 0)

    def label_new_windows(self, app, before):
        """Name the app's windows that were not there before -- a tab just
        opened, whether or not rift lists it yet."""
        return [self.new_label(app, ws) for ws in self.app_numbers(app)
                if ws not in before and ws not in self.labels]

    def quit_app(self, app):
        pid = self.procs.get(app)
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            if not wait_exit(pid, 6.0):
                os.kill(pid, signal.SIGKILL)
        if app in self.started:
            self.started.remove(app)

    def key(self, code, mod=None):
        run_cmd([DTOOL, "key", str(code)] + ([mod] if mod else []))

    # ---------------------------------------------------------- rift

    def rift_windows(self):
        return [w for w in query("windows", "--space-id", str(self.sid)) or [] if isinstance(w, dict)]

    def rift_window(self, label):
        nums = {k for k, v in self.labels.items() if v == label}
        return next((w for w in self.rift_windows() if window_ws(w) in nums), None)

    def focus(self, label):
        w = self.rift_window(label)
        if not w:
            return False
        wid = w.get("id") or {}
        args = ["window", "focus", "--window-id", json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")})]
        if w.get("window_server_id") is not None:
            args += ["--window-server-id", str(w["window_server_id"])]
        rc, _ = execute(*args)
        return rc == 0

    def tile(self, labels):
        """Tile each window with the float toggle, the only way anything
        tiles under the developer's config, checking each one landed. A
        toggle can land on the window focused a moment before, untiling one
        already done, so the whole set is checked again until it holds."""
        for _pass in range(3):
            left = [l for l in labels if not (self.rift_window(l) or {}).get("is_tiled")]
            if not left:
                break
            for label in left:
                for _ in range(4):
                    w = self.rift_window(label)
                    if w and w.get("is_tiled"):
                        break
                    if w:
                        self.focus(label)
                        time.sleep(0.5)
                        execute("window", "toggle-float")
                    time.sleep(0.6)
        left = [l for l in labels if not (self.rift_window(l) or {}).get("is_tiled")]
        if left:
            raise Invalid("could not tile {}".format(left))
        self.settle()

    def toggle_once(self, label):
        """One focus and one toggle, as a person presses Alt+Shift+T once.
        Not sent at all when rift does not list the window, since it would
        then land on whatever rift thinks is focused."""
        if not self.rift_window(label):
            self.notes.append("toggle-float not sent: rift does not list {}".format(label))
            return
        ok = self.focus(label)
        time.sleep(0.5)
        rc, out = execute("window", "toggle-float")
        self.notes.append("toggle-float on {}: focus {}, rc {} {}".format(
            label, "ok" if ok else "failed", rc, out[:100]))

    def command(self, *args, via=None):
        if via:
            self.focus(via)
            time.sleep(0.4)
        rc, out = execute(*args)
        self.notes.append("execute {}: rc {} {}".format(" ".join(args), rc, out[:100]))
        return rc

    def set_mode(self, mode, via):
        for _ in range(3):
            lay = query("layout", "--space-id", str(self.sid)) or {}
            if lay.get("mode") == mode:
                return True
            self.focus(via)
            time.sleep(0.4)
            execute("workspace", "set-layout", mode)
            time.sleep(0.6)
        return (query("layout", "--space-id", str(self.sid)) or {}).get("mode") == mode

    def switch_away_and_back(self):
        """Show another desktop of the main display and come back: the route
        by which most ghosts got in (the order-in precedes the space change).
        False when the display has no other desktop or the switch did not
        take; an Invalid when it cannot get back, which would strand the run."""
        d = main_display(query("displays") or []) or {}
        others = [sid for sid in d.get("space_ids") or [] if sid != self.sid]
        if not others or not show_desktop(others[0]):
            self.notes.append("no desktop switch: nothing else to show on the main display")
            return False
        time.sleep(0.5)
        if not show_desktop(self.sid):
            raise Invalid("could not show desktop {} again after switching away".format(self.sid))
        return True

    # ---------------------------------------------------------- phases

    def digest(self):
        lay = query("layout", "--space-id", str(self.sid)) or {}
        leaves = []

        def walk(n):
            if isinstance(n, dict):
                if n.get("window_id"):
                    leaves.append(wid_key(n["window_id"]))
                for c in n.get("children") or []:
                    walk(c)

        walk(lay.get("container_tree"))
        wins = sorted((window_ws(w), bool(w.get("is_tiled")), bool(w.get("is_floating")))
                      for w in self.rift_windows())
        mine = set(self.labels)
        frames = sorted((k, v) for k, v in live_frames().items() if k in mine)
        return json.dumps([lay.get("mode"), leaves, wins, frames])

    def settle(self, at_least=0.8, quiet=0.4, timeout=6.0):
        """The pause, then until two readings in a row agree. A fixed sleep
        was a guess every harness here has paid for."""
        time.sleep(at_least)
        last, end = None, time.time() + timeout
        while time.time() < end:
            cur = self.digest()
            if cur == last:
                return True
            last = cur
            time.sleep(quiet)
        self.notes.append("did not settle within {:.0f}s".format(timeout))
        return False

    def observe(self):
        lay = query("layout", "--space-id", str(self.sid))
        wins = query("windows", "--space-id", str(self.sid)) or []
        frames = live_frames()
        apps = query("applications") or []
        ws = {}
        nums = sorted(k for k in self.labels if k.lstrip("-").isdigit())
        if nums:
            r = self.life.ask("wsinfo " + " ".join(nums), 1.5)
            for item in (r or {}).get("windows") or []:
                ws[str(item.get("number"))] = {"exists": item.get("exists"),
                                               "onscreen": item.get("onscreen")}
        life = None
        if self.life_state:
            life = [{k: w.get(k) for k in ("name", "number", "visible", "tabs", "selected",
                                          "ax_dead", "one_shot", "title")}
                    for w in self.life_state.get("windows") or []]
        return {
            "layout": lay,
            "windows": wins,
            "frames": frames,
            "apps": [{"pid": a.get("pid"), "name": a.get("name"), "bundle_id": a.get("bundle_id")}
                     for a in apps if isinstance(a, dict)],
            "ws": ws,
            "display_rects": self.run.display_rects,
            "life": life,
        }

    def phase(self, name, guards=(), pre=(), evidence=(), settle=True, at_least=0.8,
              chaos_limbo=False):
        if settle:
            self.settle(at_least)
        self.refresh_labels()
        raw = self.observe()
        if chaos_limbo:
            # What the display battery's own limbo check makes of the same
            # moment. It counts every listed window that is neither tiled nor
            # floating, drawn or not, so a window ordered out with its slot
            # kept is limbo to it -- recorded, never judged, for the README.
            raw["chaos_limbo"] = chaos_limbo_verdict()
        ph = {"name": name, "since": self.mark, "t": time.time(), "labels": dict(self.labels),
              "procs": dict(self.procs), "raw": raw, "guards": [list(g) for g in guards],
              "pre": [list(g) for g in pre], "evidence": [list(g) for g in evidence]}
        ph["summary"] = summarize(raw, ph["labels"], ph["procs"])
        self.mark = ph["t"]
        self.phases.append(ph)
        s = ph["summary"]
        mine_aside = [l for l in s.get("set_aside") or [] if is_mine(l)]
        print("      {:<20} leaves {}{}{}{}".format(
            name, s["mine_leaves"],
            "  set aside {}".format(mine_aside) if mine_aside else "",
            "  ghosts {}".format(s["ghosts"]) if s["ghosts"] else "",
            "  limbo {}".format(s["limbo"]) if s["limbo"] else ""), flush=True)
        return ph

    def finish(self):
        """One flight-recorder dump for the whole case, sliced by phase.

        The recorder's clock counts from rift's start, so the slices are
        placed by the wall-clock distance back from the moment of the dump.
        """
        t_dump = time.time()
        rc, out = execute("trace", "dump", DUMP, timeout=60)
        dumped, acts, evs = read_dump(DUMP)
        try:
            os.remove(DUMP)
        except OSError:
            pass
        if dumped is None:
            self.notes.append("no flight recorder dump: rc {} {}".format(rc, out[:100]))
        for ph in self.phases:
            if dumped is None:
                ph["acts"], ph["events"], ph["noise"] = [], [], {}
                continue
            lo = dumped - (t_dump - ph["since"]) * 1000.0
            hi = dumped - (t_dump - ph["t"]) * 1000.0
            ph["acts"] = slice_lines(acts, lo, hi, DECISION_ACTS + NOISY_ACTS, ph["labels"],
                                     ph["procs"], self.sid, act_kind)
            noise = {}
            for a in ph["acts"]:
                kind = a.split(" ", 1)[0]
                if kind in NOISY_ACTS:
                    noise[kind] = noise.get(kind, 0) + 1
            ph["acts"] = [a for a in ph["acts"] if a.split(" ", 1)[0] not in NOISY_ACTS]
            ph["noise"] = noise
            ph["events"] = slice_lines(evs, lo, hi, LIFECYCLE_EVENTS, ph["labels"], ph["procs"],
                                       self.sid, ev_kind)
        # The AX identity of each window, as the recorder kept it in the
        # WindowInfo blobs of launches, inventories and creations.
        identity = {}
        if dumped is not None:
            since = dumped - (t_dump - self.t0) * 1000.0
            for ms, line in evs:
                if ms < since or '"ax_role"' not in line:
                    continue
                _, payload = ev_kind(line)
                for info in _window_infos(payload):
                    label = self.labels.get(str(info.get("sys_id")))
                    if label:
                        identity[label] = {f: info.get(f) for f in
                                           ("ax_role", "ax_subrole", "is_standard", "is_root", "title")}
        for ph in self.phases:
            ph["flight"] = dumped is not None
            ph["identity"] = identity
        for ph in self.phases:
            ph["verdicts"] = evaluate(ph, self.phases)

    def cleanup(self):
        """Put the desktop back as the case found it, after the verdicts."""
        if self.mode != self.run.original_mode:
            via = next((v for v in self.labels.values() if self.rift_window(v)), None)
            if via:
                self.set_mode(self.run.original_mode, via)
        for label in self.closers:
            num = self.number(label)
            if num and str(num) in {window_ws(w) for w in self.rift_windows()}:
                execute("window", "close", "--window-id", str(num))
        stop_lifeapp()
        for app in list(self.started):
            self.quit_app(app)
        time.sleep(1.0)
        self.run.restore_mode()
        mine = set(p for p in self.procs.values() if isinstance(p, int))
        left = [w for w in self.rift_windows() if (w.get("id") or {}).get("pid") in mine]
        if left:
            self.notes.append("residue: rift still lists {} window(s) of this case".format(len(left)))

    def record(self, status, reason=None):
        return {
            "case": self.case.name, "group": self.case.group, "mode": self.mode,
            "ids": self.case.ids, "doc": self.case.doc, "status": status, "reason": reason,
            "version": self.run.version, "display": self.run.display,
            "geometry": self.run.geometry,
            "recorded_at": int(time.time()), "elapsed_s": round(time.time() - self.t0, 1),
            "foreign_at_start": self.run.foreign, "notes": self.notes, "phases": self.phases,
        }


def windows_on(sid):
    return [w for w in query("windows", "--space-id", str(sid)) or [] if isinstance(w, dict)]


def shown_on_main():
    d = main_display(query("displays") or [])
    return d.get("space") if d else None


def show_desktop(sid, timeout=4.0):
    """Show a desktop of the main display; `space switch-to` counts every
    display's desktops, in Mission Control order (SP-07)."""
    order = all_space_ids(query("displays") or [])
    if sid not in order:
        return False
    for _ in range(2):
        execute("space", "switch-to", str(order.index(sid) + 1))
        end = time.time() + timeout
        while time.time() < end:
            if shown_on_main() == sid:
                time.sleep(1.0)
                return True
            time.sleep(0.2)
    return False


def chaos_limbo_verdict():
    try:
        sys.path.insert(0, HERE)
        import chaos
        chaos.check_no_limbo("window-lifecycle")
        return None
    except ImportError as exc:
        return "chaos.py not importable: {}".format(exc)
    except Exception as exc:
        return str(exc)


def main_display(displays):
    return next((d for d in displays if d.get("screen_id") == 1), None) or (
        displays[0] if displays else None)


def all_space_ids(displays):
    """Every desktop in Mission Control order, which `space switch-to` counts
    globally across displays (SP-07)."""
    out = []
    for d in displays or []:
        for sid in d.get("space_ids") or (d.get("active_space_ids") or []) + (d.get("inactive_space_ids") or []):
            if sid not in out:
                out.append(sid)
    return out


# ----------------------------------------------------------------- core

@case("close", "core", ["WL-07", "WL-10", "TR-03"],
      "An ordinary close takes the tile away at once and the neighbours fill it.")
def c_close(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("close w2")
    env.phase("closed", guards=[gone(w2), leaf(w1), leaf(w3), leaf_count(2),
                                event("WindowServerDestroyed", w2)],
              pre=[ws_exists(w2, False)])


@case("appkit-hide", "core", ["WL-07", "WL-08"],
      "-[NSWindow orderOut:] and back. AppKit posts AXUIElementDestroyed for a window "
      "it orders out, so to rift this is Preview's close: the window is retired at "
      "once, and ordered in again it is a new window. Whether it gets its tile back "
      "is recorded, not guarded: WL-08 cannot tell this from a close.")
def c_appkit_hide(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("orderout w2")
    env.phase("ordered-out", pre=[drawn(w2, False), ws_exists(w2, True)],
              guards=[gone(w2), leaf_count(2)],
              evidence=[event("WindowInvalidated", w2, "AxDestroyedNotification"),
                        act("ax_destroyed_retired", w2)])
    env.cmd("orderin w2")
    env.phase("ordered-in", pre=[drawn(w2, True)], evidence=[leaf(w2)])


@case("spotify-hide", "core", ["WL-05", "WL-07", "WL-10"],
      "Spotify's Cmd-W as rift saw it: ordered out at the window server, never "
      "AX-destroyed, missing from the app's inventory. It gives up its leaf, stays out "
      "through every route a ghost came back by -- a layout toggle there and back, a "
      "balance, a desktop switch away and back -- and the others stay tiled through the "
      "space activation; shown again it takes its place back.")
def c_spotify_hide(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("axhide w2")
    env.cmd("wsorder w2 out")
    env.phase("hidden", at_least=1.2, pre=[drawn(w2, False), ws_exists(w2, True)],
              guards=[not_leaf(w2), leaf_count(2)], chaos_limbo=True)
    other = "stack" if env.mode == "bsp" else "bsp"
    env.command("workspace", "toggle-layout", env.mode, other, via=w1)
    env.settle()
    env.command("workspace", "toggle-layout", env.mode, other, via=w1)
    # AppKit still believes w2 is on screen, and could order it in again of
    # its own accord; then a leaf for it is no ghost, and the phase says so.
    env.phase("toggled-there-and-back", pre=[drawn(w2, False)],
              guards=[not_leaf(w2), leaf_count(2), mode_is(env.mode)])
    env.command("layout", "balance", via=w1)
    env.phase("balanced", pre=[drawn(w2, False)], guards=[not_leaf(w2), leaf_count(2)])
    if env.switch_away_and_back():
        env.phase("desktop-switched-back", at_least=1.5, pre=[drawn(w2, False)],
                  guards=[not_leaf(w2), leaf_count(2)])
    env.cmd("wsorder w2 in")
    env.cmd("axshow w2")
    env.phase("shown", at_least=1.2, pre=[drawn(w2, True)], guards=[leaf(w2), leaf_count(3)])


@case("axdestroy", "core", ["WL-08", "WL-14"],
      "The app destroys the window's accessibility element and the window server goes "
      "on drawing it: kept while drawn, retired the moment the server stops drawing it.")
def c_axdestroy(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("axkill w2")
    env.phase("element-destroyed", at_least=1.2, pre=[drawn(w2, True)],
              guards=[leaf(w2), leaf_count(3)],
              evidence=[event("WindowInvalidated", w2, "AxDestroyedNotification")])
    env.cmd("wsorder w2 out")
    env.phase("ordered-out", at_least=1.2, pre=[drawn(w2, False), ws_exists(w2, True)],
              guards=[gone(w2), leaf_count(2)],
              evidence=[act("ax_destroyed_retired", w2)])


@case("axclose", "core", ["WL-08"],
      "Preview's close as recorded: the element destroyed while the window is still "
      "drawn, the window ordered out 235 ms later, and the window-server window kept "
      "for a minute. The tile goes at once, not a minute later.")
def c_axclose(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("axclose w2 235 50")
    env.phase("closed", at_least=1.2, pre=[drawn(w2, False), ws_exists(w2, True)],
              guards=[gone(w2), leaf_count(2)],
              evidence=[act("ax_destroyed_retired", w2),
                        event("WindowInvalidated", w2, "AxDestroyedNotification")])


@case("axrevive", "core", ["WL-08", "WL-14"],
      "An element destroyed and then listed again by an inventory is a replaced "
      "element, not a dead window: WL-08's mark is cleared, so the window ordered out "
      "stays alive (no ax_destroyed_retired) and ordered in takes its place back. The "
      "inventory is asked for by the app closing another window: an element destroyed "
      "is what makes rift take one (opening a window did not).")
def c_axrevive(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("axkill w2")
    env.phase("element-destroyed", at_least=1.2, guards=[leaf(w2)])
    env.cmd("axrevive w2")
    env.cmd("open 1")
    time.sleep(1.0)
    env.cmd("close w4")
    env.phase("element-back", at_least=1.5, guards=[leaf(w2), listed(w2)],
              pre=[event("WindowsDiscovered", w2)])
    env.cmd("wsorder w2 out")
    env.phase("ordered-out", at_least=1.2, pre=[drawn(w2, False)],
              guards=[not_leaf(w2), listed(w2), no_act("ax_destroyed_retired", w2)])
    env.cmd("wsorder w2 in")
    env.phase("ordered-in", at_least=1.2, pre=[drawn(w2, True)], guards=[leaf(w2), leaf_count(3)])


@case("axrecreate", "core", ["WL-08", "WL-14"],
      "An element destroyed and created again (AXWindowCreated) with no inventory in "
      "between. Only an inventory clears WL-08's mark, so today the window is retired "
      "when it is next ordered out, and comes back unmanaged. Recorded as evidence: "
      "WL-08 promises the inventory route only (axrevive).")
def c_axrecreate(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("axkill w2")
    env.phase("element-destroyed", at_least=1.2, guards=[leaf(w2)])
    env.cmd("axrevive w2")
    env.phase("element-back", at_least=1.2, guards=[leaf(w2)], evidence=[event("WindowCreated", w2)])
    env.cmd("wsorder w2 out")
    env.phase("ordered-out", at_least=1.2, pre=[drawn(w2, False)], guards=[not_leaf(w2)],
              evidence=[listed(w2), no_act("ax_destroyed_retired", w2)])
    env.cmd("wsorder w2 in")
    env.phase("ordered-in", at_least=1.2, pre=[drawn(w2, True)], evidence=[listed(w2), leaf(w2)])


@case("wsterm", "core", ["WL-14"],
      "The window-server window is destroyed under a live window whose accessibility "
      "element lives on, then the window is shown again under a new window-server id. "
      "No slot stays behind for the dead id, and the window is not left in limbo.")
def c_wsterm(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    r = env.cmd("wsterm w2")
    env.notes.append("wsterm: {}".format(json.dumps({k: r.get(k) for k in ("how", "number_before", "server")})))
    env.phase("server-window-gone", at_least=1.2, pre=[ws_exists(w2, False)],
              guards=[not_leaf(w2), leaf_count(2)])
    env.cmd("front w2")
    env.phase("shown-again", at_least=1.5, guards=[not_leaf(w2 + "~old")],
              evidence=[drawn(w2, True), listed(w2)])


@case("retitle", "core", ["identity"],
      "A title change is not a new window: it keeps its leaf and its place.")
def c_retitle(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("retitle w2 lifeapp renamed w2")
    env.phase("retitled", guards=[leaf(w2), order_like("tiled"),
                                  title_is(w2, "lifeapp renamed w2")])


# ----------------------------------------------------------------- tabs

@case("tab-switch", "tabs", ["WL-09", "WL-10", "TR-03", "TR-04"],
      "A tab rift has never seen is brought forward: it takes the leaving tab's leaf "
      "in place (held for discovery, then swapped in), and switching back and forth "
      "swaps the one leaf without a ghost or a float.")
def c_tab_switch(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    t1 = "g1.t1"
    env.cmd("tab w2 t1 select")
    env.phase("new-tab", at_least=TAB_SETTLE, pre=[drawn(t1, True), drawn(w2, False)],
              guards=[one_leaf_of([w2, t1], t1), order_like("tiled", {w2: t1}),
                      act("native_tab", t1), event("WindowServerAppeared", t1)],
              evidence=[same_frame(w2, "tiled", t1)], chaos_limbo=True)
    env.cmd("select w2")
    env.phase("switched", at_least=TAB_SETTLE, pre=[drawn(w2, True), drawn(t1, False)],
              guards=[one_leaf_of([w2, t1], w2), order_like("tiled"), act("native_tab", w2)])
    env.cmd("select t1")
    env.phase("switched-back", at_least=TAB_SETTLE, pre=[drawn(t1, True)],
              guards=[one_leaf_of([w2, t1], t1), order_like("tiled", {w2: t1})])


@case("tab-small-slot", "tabs", ["WL-09"],
      "A tab brought forward that its slot cannot hold once the tab bar is added, so "
      "AppKit grows the window and the new tab's frame is not the old tab's. The tab "
      "switch has to be recognised anyway. First seen by accident, Finder in a short "
      "tile; reproduced here with a tab whose minimum height is the slot's. bsp only.",
      modes=("bsp",))
def c_tab_small_slot(env):
    names = env.lifeapp(6)
    env.tile(names)
    env.phase("tiled", guards=tiled_guards(6, names[0]))
    small = names[-1]
    # A content height that fits the tile under the title bar (28 px) with
    # 4 px to spare, and so cannot fit once a tab bar is added: the tab comes
    # out taller than the tile it replaces, as Finder's did in a short tile.
    frame = _live_frame(env.phases[-1], small) or [0, 0, 0, 300]
    env.cmd("tab {} t1 select {}".format(small.split(".", 1)[1], max(80, int(frame[3]) - 32)))
    t1 = "g1.t1"
    env.phase("new-tab", at_least=TAB_SETTLE,
              pre=[drawn(t1, True), drawn(small, False), frame_differs(small, "tiled", t1)],
              guards=[one_leaf_of([small, t1], t1), order_like("tiled", {small: t1}),
                      act("native_tab", t1)])


@case("tab-close", "tabs", ["WL-09"],
      "Closing the tab on show hands its leaf to the tab shown next; closing a "
      "hidden tab changes nothing on screen.")
def c_tab_close(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("tab w2 t1 select")
    env.phase("new-tab", at_least=TAB_SETTLE, pre=[drawn("g1.t1", True)],
              guards=[one_leaf_of([w2, "g1.t1"], "g1.t1")])
    env.cmd("close t1")
    env.phase("shown-tab-closed", at_least=TAB_SETTLE, pre=[drawn(w2, True)],
              guards=[leaf(w2), gone("g1.t1"), order_like("tiled")])
    env.cmd("tab w2 t2")
    env.cmd("select w2")
    env.phase("hidden-tab-added", at_least=TAB_SETTLE, pre=[drawn(w2, True), drawn("g1.t2", False)],
              guards=[one_leaf_of([w2, "g1.t2"], w2), order_like("tiled")])
    env.cmd("close t2")
    env.phase("hidden-tab-closed", at_least=TAB_SETTLE,
              guards=[leaf(w2), not_leaf("g1.t2"), order_like("tiled")])


@case("tab-moveout", "tabs", ["WL-09"],
      "A tab dragged out into a window of its own: the tab left behind takes the "
      "group's leaf back, and the new window is a window like any other.")
def c_tab_moveout(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("tab w2 t1 select")
    env.phase("new-tab", at_least=TAB_SETTLE, pre=[drawn("g1.t1", True)],
              guards=[one_leaf_of([w2, "g1.t1"], "g1.t1")])
    env.cmd("moveout t1")
    env.phase("moved-out", at_least=TAB_SETTLE, pre=[drawn(w2, True), drawn("g1.t1", True)],
              guards=[leaf(w2), order_kept("tiled")])


@case("tab-merge", "tabs", ["WL-09", "WL-10"],
      "Merging every window into one tab group hides all but one: the hidden ones "
      "give up their leaves, and moving one back out makes a window again.")
def c_tab_merge(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("merge w1")
    env.phase("merged", at_least=TAB_SETTLE, guards=[one_leaf_of([w1, w2, w3]), leaf_count(1)])
    env.cmd("moveout w3")
    env.phase("moved-out", at_least=TAB_SETTLE, pre=[drawn(w3, True)])


# ----------------------------------------------------------------- apps

@case("relaunch", "apps", ["WL-11"],
      "An app that quits and comes back under a new pid, as an auto-update does, is "
      "adopted: query applications lists the new pid and the float toggle acts on its "
      "window. Nothing of the old process stays in the tree.")
def c_relaunch(env):
    w1, w2 = env.lifeapp(2)
    env.tile([w1, w2])
    env.phase("tiled", guards=tiled_guards(2, w1) + [adopted("g1")])
    env.relaunch(stall_ms=0, windows=2)
    env.phase("relaunched", at_least=1.5,
              guards=[gone(w1), gone(w2), leaf_count(0), adopted("g2"), listed("g2.w1")],
              evidence=[proc_gone("g1")])
    env.toggle_once("g2.w1")
    env.phase("toggled", guards=[flipped("g2.w1", "relaunched")])


@case("relaunch-stalled", "apps", ["WL-11"],
      "The relaunched process shows its windows and then blocks its main thread for "
      "3 s, so every accessibility call rift makes to it times out (Claude's update "
      "after a wake). Once it is activated by a click it is adopted, and the float "
      "toggle acts on its window.")
def c_relaunch_stalled(env):
    w1, w2 = env.lifeapp(2)
    env.tile([w1, w2])
    env.phase("tiled", guards=tiled_guards(2, w1) + [adopted("g1")])
    env.relaunch(stall_ms=3000, windows=2, wait=False)
    time.sleep(1.0)
    env.phase("stalled", settle=False, guards=[gone(w1), gone(w2)], evidence=[proc_gone("g1")])
    env.wait_relaunched(timeout=12)
    env.phase("stall-over", at_least=1.5)
    env.click("g2.w1")
    env.phase("clicked", at_least=1.5, guards=[adopted("g2"), listed("g2.w1")])
    env.toggle_once("g2.w1")
    env.phase("toggled", guards=[flipped("g2.w1", "clicked")])


@case("textedit-relaunch", "apps", ["WL-11"],
      "TextEdit quit and opened again (an instance of its own, so another harness's "
      "TextEdit is never touched): the old window leaves the tree, the new process is "
      "adopted and the float toggle acts on its window.")
def c_textedit(env):
    doc = "/tmp/wl-textedit.txt"
    shutil.copy(os.path.join(FIXTURES, "wl-textedit.txt"), doc)
    w1, w2 = env.lifeapp(2)
    te1 = env.open_app("TextEdit", ["open", "-n", "-F", "-a", "TextEdit", doc])
    env.tile([w1, w2, te1])
    env.phase("tiled", guards=tiled_guards(3, w1, te1) + [adopted("TextEdit")])
    env.quit_app("TextEdit")
    env.phase("quit", at_least=1.2, guards=[gone(te1), leaf_count(2)],
              evidence=[proc_gone("TextEdit")])
    te2 = env.open_app("TextEdit", ["open", "-n", "-F", "-a", "TextEdit", doc])
    env.phase("relaunched", at_least=1.5, guards=[adopted("TextEdit"), listed(te2)])
    env.toggle_once(te2)
    env.phase("toggled", guards=[flipped(te2, "relaunched")])


@case("preview-close", "apps", ["WL-08"],
      "Preview itself: Cmd-W (rift's close command) destroys the element and orders "
      "the window out, and Preview keeps the window-server window for about a minute. "
      "The tile goes at once.")
def c_preview(env):
    pdf = "/tmp/wl-preview.pdf"
    shutil.copy(os.path.join(FIXTURES, "wl-preview.pdf"), pdf)
    w1, w2 = env.lifeapp(2)
    pv = env.open_app("Preview", ["open", "-n", "-F", "-a", "Preview", pdf])
    env.tile([w1, w2, pv])
    env.phase("tiled", guards=tiled_guards(3, w1, pv))
    env.command("window", "close", "--window-id", str(env.number(pv)))
    env.phase("closed", at_least=1.5, pre=[drawn(pv, False)],
              guards=[gone(pv), leaf_count(2)],
              evidence=[ws_exists(pv, True), act("ax_destroyed_retired", pv)])


def _real_tabs(env, app, open_argv, closer):
    w1, w2 = env.lifeapp(2)
    a1 = env.open_app(app, open_argv, closer=closer, own=not closer)
    env.tile([w1, w2, a1])
    env.phase("tiled", guards=tiled_guards(3, w1, a1))
    env.focus(a1)
    time.sleep(0.6)
    before = env.app_numbers(app)
    env.key(17, "cmd")                          # Cmd-T: a new tab, brought forward
    time.sleep(TAB_SETTLE)
    new = env.label_new_windows(app, before)
    if not new:
        raise Invalid("{} opened no new tab window".format(app))
    a2 = new[0]
    if closer:
        env.closers.append(a2)
    env.phase("new-tab", at_least=0.5, pre=[drawn(a2, True), drawn(a1, False)],
              guards=[one_leaf_of([a1, a2], a2), order_like("tiled", {a1: a2}),
                      act("native_tab", a2)],
              evidence=[same_frame(a1, "tiled", a2)])
    env.focus(a2)
    time.sleep(0.4)
    env.key(48, "ctrl")                         # Ctrl-Tab: the next tab
    env.phase("switched", at_least=TAB_SETTLE, pre=[drawn(a1, True)],
              guards=[one_leaf_of([a1, a2], a1), order_like("tiled")])
    env.focus(a1)
    time.sleep(0.4)
    env.key(48, "ctrl")
    env.phase("switched-back", at_least=TAB_SETTLE, pre=[drawn(a2, True)],
              guards=[one_leaf_of([a1, a2], a2), order_like("tiled", {a1: a2})])
    env.focus(a2)
    time.sleep(0.4)
    env.key(13, "cmd")                          # Cmd-W: close the tab on show
    env.phase("tab-closed", at_least=TAB_SETTLE, pre=[drawn(a1, True)],
              guards=[leaf(a1), not_leaf(a2), order_like("tiled")])


@case("finder-tabs", "apps", ["WL-09"],
      "Finder's own tabs, where 'Finder randomly untiles' and the ghost tiles were "
      "first seen: new tab, switch, switch back, close.")
def c_finder_tabs(env):
    folder = "/tmp/wl-finder-{}".format(os.getpid())
    os.makedirs(folder, exist_ok=True)
    try:
        _real_tabs(env, "Finder", ["open", folder], closer=True)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@case("terminal-tabs", "apps", ["WL-09"],
      "Terminal's native tabs: new tab, switch, switch back, close.")
def c_terminal_tabs(env):
    _real_tabs(env, "Terminal", ["open", "-n", "-F", "-a", "Terminal"], closer=False)


# A case that must fail: the selftest's live wrong expectation.
@case("selftest-wrong", "selftest", ["selftest"],
      "Expects a window that was closed to keep its leaf. rift is right to take it "
      "away, so this case failing is the proof that a wrong expectation fails.", modes=("bsp",))
def c_selftest_wrong(env):
    w1, w2, w3 = env.lifeapp(3)
    env.tile([w1, w2, w3])
    env.phase("tiled", guards=tiled_guards(3, w1))
    env.cmd("close w2")
    env.phase("closed", guards=[leaf(w2), leaf_count(3)])


# ============================================================== guest: run

class Run:
    def __init__(self, args):
        self.args = args
        self.t0 = time.time()
        self.version = rift_version()
        displays = query("displays") or []
        main = main_display(displays)
        if self.version is None or not main:
            raise Cannot("rift is not answering in the guest (version {}, displays {})".format(
                self.version, displays))
        if main.get("space") is None:
            raise Cannot("the main display shows a native fullscreen space (space: null); "
                         "clear it before running")
        self.home = main["space"]
        self.sid = self.home
        self.switched = False
        self.restore_failed = []
        x, y, w, h = rect_of(main.get("frame"))
        self.display = {"name": main.get("name"), "size": [int(w), int(h)],
                        "displays": len(displays)}
        self.display_rects = [list(rect_of(d.get("frame"))) for d in displays]
        self.at = (x + 100, y + 80)
        self.geometry = geometry_now()
        self.rift_pid = rift_pid()
        self.pick_desktop(main)
        lay = query("layout", "--space-id", str(self.sid)) or {}
        self.original_mode = lay.get("mode") or "bsp"
        self.foreign = sorted("{}{}".format(w.get("app_name"), " (tiled)" if w.get("is_tiled") else "")
                              for w in windows_on(self.sid))

    def pick_desktop(self, main):
        """Run on a desktop of the main display with nobody else's windows.

        Another harness's windows change every slot this one measures. Six
        tiles of residue once squeezed the test windows under a tab bar's
        minimum height, and the tab hand-off being measured failed for that
        reason alone. So when the shown desktop is occupied the run moves to
        an empty desktop of the same display, and shows the original again
        when it ends (`go_home`); with none empty it stays, and says so.
        """
        if not windows_on(self.home):
            return
        for sid in main.get("space_ids") or []:
            if sid == self.home or windows_on(sid):
                continue
            if show_desktop(sid) and not windows_on(sid):
                self.sid, self.switched = sid, True
                return
        if shown_on_main() != self.home:
            show_desktop(self.home)

    def go_home(self):
        if self.switched and shown_on_main() != self.home and not show_desktop(self.home):
            self.restore_failed.append("the main display was left showing desktop {}, not {}".format(
                shown_on_main(), self.home))

    def restore_mode(self):
        """The desktop's layout mode back to what it was at the start. A
        workspace command needs a focused window on the desktop to aim at,
        so with nothing of ours left a one-window lifeapp is started for it."""
        lay = query("layout", "--space-id", str(self.sid)) or {}
        if lay.get("mode") in (None, self.original_mode):
            return True
        env = Env(self, CASES[0], self.original_mode)
        try:
            names = env.lifeapp(1)
        except Invalid:
            names = None
        ok = bool(names) and env.set_mode(self.original_mode, names[0])
        stop_lifeapp()
        if not ok:
            self.restore_failed.append("desktop {} left in {}, not {}".format(
                self.sid, lay.get("mode"), self.original_mode))
        return ok


def select_cases(only, modes):
    chosen = []
    names = [x for x in (only or "").split(",") if x]
    for c in CASES:
        if names:
            if c.name not in names and c.group not in names:
                continue
        elif c.group == "selftest":
            continue
        for m in c.modes:
            if modes and m not in modes:
                continue
            chosen.append((c, m))
    unknown = [n for n in names if n not in {c.name for c in CASES} | {c.group for c in CASES}]
    if unknown:
        raise SystemExit("unknown case or group: {}".format(", ".join(unknown)))
    return chosen


def run_case(run, c, mode):
    env = Env(run, c, mode)
    status, reason = "ok", None
    print("  {}/{}".format(c.name, mode), flush=True)
    before = rift_pid()
    try:
        c.fn(env)
    except Skip as exc:
        status, reason = "skipped", str(exc)
    except Invalid as exc:
        status, reason = "invalid", str(exc)
    except Exception as exc:
        status, reason = "error", "{}: {}".format(type(exc).__name__, exc)
        traceback.print_exc()
    try:
        env.finish()
    except Exception as exc:
        env.notes.append("finish raised {}".format(exc))
    try:
        env.cleanup()
    except Exception as exc:
        env.notes.append("cleanup raised {}".format(exc))
        stop_lifeapp()
    after = rift_pid()
    if before is None or after != before:
        # Every reading after this point is of a guest with no window
        # manager, or a fresh one: the case is a crash report, and the run
        # stops rather than measure nothing.
        status = "rift-died"
        reason = "rift pid {} before the case, {} after; read /tmp/rift.err in the guest".format(before, after)
    rec = env.record(status, reason)
    report_case(rec)
    return rec


def report_case(rec):
    fails = failures(rec)
    head = "    -> {} ({:.0f}s)".format(
        "SKIP: " + (rec.get("reason") or "") if rec["status"] == "skipped"
        else "PASS" if not fails else "FAIL", rec["elapsed_s"])
    print(head, flush=True)
    for sev, phase, what, detail, _ in fails:
        print("       {:<8} {}: {} -- {}".format(sev, phase, what, detail), flush=True)
    for note in rec.get("notes") or []:
        if note.startswith(("residue", "quit an idle", "did not settle", "no flight", "space switch")):
            print("       note: " + note, flush=True)


STATE = os.path.join(WORK, "state.json")
RUNLOCK = os.path.join(WORK, "run.lock")
# The exact command lines of this harness's runs, for --cleanup to stop when a
# run outlived the host that started it.
OWN_RUNS = ("--baseline --only", "--selftest", "--check --only", "--baseline", "--check")


def guest_runlock():
    """One window-lifecycle run in the guest at a time, whatever the host's
    queue does: two at once share lifeapp's socket, kill each other's helper
    and pick different desktops (it happened, through a race in vm-exec)."""
    import fcntl
    os.makedirs(WORK, exist_ok=True)
    fh = open(RUNLOCK, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Cannot("another window-lifecycle run is already running in the guest")
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def guest_cleanup(args):
    """Undo what a run that was cut short left: its own processes, lifeapp,
    the app instances it opened, a desktop left in a stack, and the desktop
    the main display was showing. Only what this harness can own is touched:
    its four exact command lines, lifeapp, and apps started after the run
    recorded in the state file began."""
    state = {}
    if os.path.exists(STATE):
        with open(STATE) as fh:
            state = json.load(fh)
    since = float(args.since or state.get("started") or time.time())
    me = os.getpid()
    rc, out, _ = run_cmd(["ps", "-axo", "pid=,command="])
    stopped = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit() or int(parts[0]) == me:
            continue
        cmd = parts[1]
        if "rift-harness/harness/run.py" in cmd and "--cleanup" not in cmd and \
                any(cmd.rstrip().endswith(tail) or (" " + tail + " ") in cmd + " " for tail in (
                    "--baseline --only core,tabs", "--baseline --only apps", "--selftest",
                    "--check --only core,tabs")):
            os.kill(int(parts[0]), signal.SIGTERM)
            stopped.append(cmd.split("run.py", 1)[1].strip())
    time.sleep(1.0)
    stop_lifeapp()
    print("  stopped runs: {}".format(stopped or "none"), flush=True)
    rc, out, _ = run_cmd(["ps", "-axo", "pid=,lstart=,comm="])
    quit_apps = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 7 or not parts[0].isdigit():
            continue
        name = os.path.basename(" ".join(parts[6:]))
        if name not in ("TextEdit", "Preview", "Terminal"):
            continue
        started = time.mktime(time.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y"))
        if started >= since:
            os.kill(int(parts[0]), signal.SIGTERM)
            quit_apps.append("{} ({})".format(name, parts[0]))
    print("  quit app instances started since the run: {}".format(quit_apps or "none"), flush=True)
    closed = 0
    for sid in all_space_ids(query("displays") or []):
        for w in windows_on(sid):
            if w.get("app_name") == "Finder" and str(w.get("title") or "").startswith("wl-finder-"):
                execute("window", "close", "--window-id", str(w.get("window_server_id")))
                closed += 1
    print("  closed {} Finder window(s) of this harness".format(closed), flush=True)
    home = int(args.home) if args.home else state.get("home")
    modes = state.get("modes") or {}
    desktops = [int(x) for x in (args.desktops.split(",") if args.desktops else state.get("desktops") or [])]
    for sid in desktops:
        want = modes.get(str(sid), "bsp")
        if shown_on_main() != sid and not show_desktop(sid):
            continue
        lay = query("layout", "--space-id", str(sid)) or {}
        if lay.get("mode") not in (None, want):
            env = Env(type("R", (), {"sid": sid, "at": (100, 111)})(), CASES[0], want)
            try:
                env.lifeapp(1)
            except Invalid:
                pass
            stop_lifeapp()
            print("  desktop {} was {}, set back to {}".format(sid, lay.get("mode"), want), flush=True)
    if home and shown_on_main() != home:
        print("  showing desktop {} again: {}".format(home, "ok" if show_desktop(home) else "FAILED"), flush=True)
    print("  main display shows desktop {}".format(shown_on_main()), flush=True)
    try:
        os.remove(STATE)
    except OSError:
        pass
    return 0


def save_state(run, extra=None):
    state = {"started": run.t0, "home": run.home, "desktops": sorted({run.home, run.sid}),
             "modes": {str(run.sid): run.original_mode}}
    state.update(extra or {})
    write_json(STATE, state)


def guest_main(args):
    started = time.time()
    if args.cleanup:
        return guest_cleanup(args)
    lock = guest_runlock()
    run = Run(args)
    save_state(run)
    print("window-lifecycle: rift {}".format(run.version), flush=True)
    print("  display {} {}x{} visible ({} displays), desktop {} in {}{}".format(
        run.display["name"], run.display["size"][0], run.display["size"][1],
        run.display["displays"], run.sid, run.original_mode,
        " (moved off desktop {}, which has other windows)".format(run.home) if run.switched else ""),
        flush=True)
    print("  displays {}".format("; ".join("{} {}".format(d["name"], d["visible_frame"])
                                         for d in run.geometry["displays"])), flush=True)
    print("  Dock {}, rift pid {}".format(
        ", ".join("{}={}".format(k, v if v is not None else "default")
                  for k, v in sorted(run.geometry["dock"].items())), run.rift_pid), flush=True)
    try:
        return guest_cases(args, run, started)
    finally:
        stop_lifeapp()
        run.go_home()
        if run.restore_failed:
            print("RESTORE FAILED: {}".format("; ".join(run.restore_failed)), flush=True)
        else:
            try:
                os.remove(STATE)
            except OSError:
                pass
        lock.close()


def guest_cases(args, run, started):
    print("  {}".format(ensure_lifeapp()), flush=True)
    if run.foreign:
        print("  already on the desktop: {}".format(", ".join(run.foreign)), flush=True)
    stop_lifeapp()

    if args.selftest:
        return guest_selftest(run)

    modes = [m for m in (args.modes or "").split(",") if m]
    chosen = select_cases(args.only, modes)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = os.path.join(WORK, "recordings", run.version) if args.baseline else \
        os.path.join(WORK, "checks", stamp)
    os.makedirs(out_dir, exist_ok=True)
    recs, not_run = [], []
    for c, mode in chosen:
        if time.time() - started > args.budget:
            not_run.append("{}/{}".format(c.name, mode))
            continue
        rec = run_case(run, c, mode)
        write_json(os.path.join(out_dir, "{}.{}.json".format(c.name, mode)), rec)
        recs.append(rec)
        if rec["status"] == "rift-died":
            print("RIFT DIED during {}/{}: the run stops here. {}".format(
                c.name, mode, rec["reason"]), flush=True)
            break
    if not_run:
        print("  not run (the {}s budget for one locked run is spent): {}".format(
            args.budget, ", ".join(not_run)), flush=True)
    run.restore_mode()

    if args.baseline:
        manifest_path = os.path.join(out_dir, "MANIFEST.json")
        manifest = {}
        if os.path.exists(manifest_path):
            with open(manifest_path) as fh:
                manifest = json.load(fh)
        manifest.update({"version": run.version, "display": run.display,
                         "geometry": run.geometry, "recorded_at": int(time.time()),
                         "harness": "window-lifecycle"})
        manifest.setdefault("cases", {})
        for rec in recs:
            manifest["cases"]["{}/{}".format(rec["case"], rec["mode"])] = {
                "status": rec["status"], "recorded_at": rec["recorded_at"],
                "failures": len(failures(rec))}
        write_json(manifest_path, manifest)
        print("RECORDED {} {}".format(run.version, out_dir), flush=True)

    worst = 0
    if args.check:
        worst = check_against_baseline(run, recs, args)
    else:
        for rec in recs:
            if failures(rec):
                worst = max(worst, 1)
    run.go_home()
    if run.restore_failed:
        worst = max(worst, 3)
    if any(r["status"] == "rift-died" for r in recs):
        worst = max(worst, 2)
    print("window-lifecycle: {} case(s) in {:.0f}s".format(len(recs), time.time() - started), flush=True)
    return worst


def check_against_baseline(run, recs, args):
    name, manifest, base = load_baseline(args.against)
    if not name:
        print("  no baseline to check against in {}".format(BASELINES), flush=True)
        return 2
    print("  against baseline {} (rift {})".format(name, manifest.get("version")), flush=True)
    why = display_mismatch(manifest, run.display)
    if why:
        print("  refusing to compare: " + why, flush=True)
        return 2
    for note in geometry_notes(manifest, run.geometry):
        print("  NOTE     geometry: " + note, flush=True)
    worst, changes, known = 0, 0, 0
    for rec in recs:
        key = "{}/{}".format(rec["case"], rec["mode"])
        b = base.get(key)
        bfails = {(f[1], json.dumps(f[4])) for f in failures(b)} if b else set()
        for sev, phase, what, detail, guard in failures(rec):
            # A guard the baseline build already failed is the fork's
            # behaviour today, pinned on purpose (the README's "Current
            # build"); the merged build is judged on what it breaks anew.
            if (phase, json.dumps(guard)) in bfails:
                print("  {:<8} {} {}: {} -- {} (as in the baseline)".format(
                    "KNOWN", key, phase, what, detail), flush=True)
                known += 1
                if args.strict:
                    worst = max(worst, 1)
                continue
            print("  {:<8} {} {}: {} -- {}".format(sev, key, phase, what, detail), flush=True)
            worst = max(worst, 1)
        for sev, phase, text in compare(rec, b):
            print("  {:<8} {} {}: {}".format(sev, key, phase, text), flush=True)
            if sev == "CHANGE":
                changes += 1
    print("  {} change(s) to review, {} known failure(s) as in the baseline".format(changes, known),
          flush=True)
    if changes and args.strict:
        worst = max(worst, 1)
    return worst


def guest_selftest(run):
    """Proves the harness fails: a real case passes, the same recording with
    faults put in fails on each, and a case with a wrong expectation fails
    against the live build."""
    print("  selftest 1: a real case passes", flush=True)
    close = next(c for c in CASES if c.name == "close")
    rec = run_case(run, close, "bsp")
    good = rec["status"] == "ok" and not failures(rec)
    print("  {} close/bsp {}".format("ok    " if good else "BROKEN", "passes" if good else "does not pass"))
    print("  selftest 2: faults put into that recording", flush=True)
    caught, total = run_faults(rec, "close/bsp")
    print("  selftest 3: a wrong expectation against the live build", flush=True)
    wrong = next(c for c in CASES if c.name == "selftest-wrong")
    rec2 = run_case(run, wrong, "bsp")
    hit = any(f[0] == "FAIL" and "holds a leaf" in f[2] for f in failures(rec2))
    print("  {} the wrong expectation {}".format("caught " if hit else "MISSED ",
                                                 "failed" if hit else "passed"), flush=True)
    refused = display_selftest({"display": run.display})
    run.restore_mode()
    ok = good and caught == total and hit and refused
    print("selftest: {} ({}/{} faults caught, real case {}, wrong expectation {})".format(
        "PASS" if ok else "FAIL", caught, total, "passed" if good else "failed",
        "failed" if hit else "passed"), flush=True)
    return 0 if ok else 1


# ================================================================ host side

def display_selftest(manifest):
    display = dict(manifest.get("display") or {})
    same = display_mismatch(manifest, display) is None
    other = display_mismatch(manifest, dict(display, size=[(display.get("size") or [0, 0])[0] + 1,
                                                          (display.get("size") or [0, 0])[1]]))
    ok = same and other is not None
    print("  {} a baseline from a display one pixel wider is refused".format(
        "caught " if ok else "MISSED "), flush=True)
    return ok


def host_selftest_offline(args):
    name, manifest, cases = load_baseline(args.against)
    if not name:
        print("no baseline to run the offline selftest on")
        return 2
    print("window-lifecycle offline selftest on baseline {}".format(name))
    caught = total = 0
    for key in ("close/bsp", "spotify-hide/stack", "tab-switch/bsp"):
        if key in cases:
            c, t = run_faults(cases[key], key)
            caught, total = caught + c, total + t
    refused = display_selftest(manifest)
    ok = total > 0 and caught == total and refused
    print("selftest (offline): {} ({}/{} faults caught)".format("PASS" if ok else "FAIL", caught, total))
    return 0 if ok else 1


def host_main(args, argv):
    if args.list:
        for c in CASES:
            print("{:<18} {:<8} {:<22} {}".format(c.name, c.group, ",".join(c.ids), "/".join(c.modes)))
        return 0
    if args.selftest and args.offline:
        return host_selftest_offline(args)
    repo = os.path.dirname(os.path.dirname(ROOT))
    # bash reads a script as it runs it, so scripts/vm-exec edited while this
    # waits in its queue -- it was, twice in one hour -- kills the wait with
    # an unbound variable at whatever line the old offset lands on. A copy
    # taken now is the same program, with the same lock, tickets and
    # reservations, that nobody edits underneath it.
    snap = tempfile.mkdtemp(prefix="wl-vm-exec-")
    for name in ("vm-exec", "vm-ssh"):
        shutil.copy2(os.path.join(repo, "scripts", name), os.path.join(snap, name))
    env = dict(os.environ, RIFT_REPO=repo)
    env.setdefault("HX_LOCK_WAIT", "14400")
    cmd = [os.path.join(snap, "vm-exec"), "--push", ROOT, os.path.join(ROOT, "run.py")] + argv
    print("$ HX_LOCK_WAIT={} scripts/vm-exec {}   (run from a copy in {})".format(
        env["HX_LOCK_WAIT"], " ".join(cmd[1:]), snap), flush=True)
    try:
        return _host_run(args, cmd, env)
    finally:
        shutil.rmtree(snap, ignore_errors=True)


def _host_run(args, cmd, env):
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    recorded, rift_dead, died_in_run = None, False, False
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        if line.startswith("RECORDED "):
            parts = line.split()
            recorded = (parts[1], parts[2])
        # vm-exec checks rift after the job. Dead at the end means some of
        # what was measured may have been a guest with no window manager.
        if "rift is NOT running after this run" in line:
            rift_dead = True
        if line.startswith("RIFT DIED"):
            died_in_run = True
    rc = proc.wait()
    if rift_dead or died_in_run:
        print("window-lifecycle: this run is not trustworthy -- rift {}; nothing is recorded "
              "from it".format("was not running at its end" if rift_dead else "died during it"),
              flush=True)
        return max(rc, 2)
    if args.baseline and recorded:
        version, guest_dir = recorded
        dest = os.path.join(BASELINES, version)
        os.makedirs(dest, exist_ok=True)
        pull = ["rsync", "-az", "-e", " ".join(SSH), "{}:{}/".format(VM_HOST, guest_dir), dest + "/"]
        prc = subprocess.call(pull)
        print("pulled the recording into {} (rsync {})".format(dest, prc), flush=True)
        if prc != 0:
            rc = max(rc, 2)
    return rc


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--baseline", action="store_true", help="record baseline/<rift version>/")
    mode.add_argument("--check", action="store_true", help="compare with the newest baseline")
    mode.add_argument("--selftest", action="store_true", help="prove the harness fails when it should")
    mode.add_argument("--list", action="store_true", help="list the cases")
    mode.add_argument("--cleanup", action="store_true",
                      help="undo what a run cut short left in the guest (its processes, lifeapp, "
                           "app instances, a stack left on a desktop, the desktop shown)")
    ap.add_argument("--offline", action="store_true", help="with --selftest: on the baseline, no guest")
    ap.add_argument("--only", help="comma-separated case names or groups (core, tabs, apps)")
    ap.add_argument("--modes", help="comma-separated layout modes (bsp, stack)")
    ap.add_argument("--against", help="the baseline directory name to check against")
    ap.add_argument("--strict", action="store_true", help="with --check: a change fails the run too")
    ap.add_argument("--home", help="with --cleanup: the desktop the main display should show")
    ap.add_argument("--desktops", help="with --cleanup: desktops whose layout mode goes back to bsp")
    ap.add_argument("--since", help="with --cleanup: epoch seconds the cut-short run began")
    ap.add_argument("--budget", type=int, default=540,
                    help="seconds of cases one locked run may start (default 540)")
    argv = sys.argv[1:]
    args = ap.parse_args(argv)
    if not (args.baseline or args.check or args.selftest or args.list or args.cleanup):
        ap.error("one of --baseline, --check, --selftest, --list or --cleanup")
    try:
        if IN_GUEST and not args.list:
            return guest_main(args)
        return host_main(args, argv)
    except Cannot as exc:
        print("window-lifecycle cannot run: {}".format(exc), flush=True)
        stop_lifeapp() if IN_GUEST else None
        return 2


if __name__ == "__main__":
    sys.exit(main())
