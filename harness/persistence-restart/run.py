#!/usr/bin/env python3
"""persistence-restart: how rift saves its layout, and what a restart brings back.

Harness idea 14 of docs/regression-catalogue.md (PE, plus the DC and SP entries
about the display archive across a restart and about autosave). It builds
layout states in the VM guest, restarts rift under them four ways, at file ages
on both sides of `max_age_secs`, and from older schemas, and records what comes
back -- through `rift query` for intent and `dtool frames` for geometry, with
err.log and the flight recorder for the restore's own decisions. It also
records the on-disk format of `layout.ron` as a structural description, so
that after the upstream merge a check can say which parts of the format moved
and whether the files written today still load.

On the host (the developer's Mac) this file only drives the guest:

  run.py --baseline [--phases a,b]   record baseline/<rift --version>/
  run.py --check [--phases a,b]      record again, compare with the newest baseline
  run.py --selftest                  prove the comparison fails on wrong expectations
  run.py --compare DIR [--against B] compare an already-pulled recording
  run.py --make-fixtures DIR         regenerate fixtures/ from a recording

Every guest run goes through `scripts/vm-exec`, which takes the shared VM lock.
In the guest (`run.py --guest PHASE`) it refuses to run anywhere but there.
Python 3.9 standard library only: that is what the guest has.
"""
import argparse
import getpass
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
# vm-exec copies this script to ~/rift-harness/harness/run.py and the harness
# directory (pushed with --push) next to it, so in the guest the fixtures are
# one level down; on the host they are beside the script.
if os.path.isdir(os.path.join(HERE, "persistence-restart", "fixtures")):
    HARNESS = os.path.join(HERE, "persistence-restart")
else:
    HARNESS = HERE
FIXTURES = os.path.join(HARNESS, "fixtures")
BASELINE = os.path.join(HARNESS, "baseline")
NAME = "persistence-restart"


# ===================================================================== RON
#
# rift writes layout.ron with `ron::ser::to_string`: no struct names, no
# whitespace, maps as `{k:v}`, sequences as `[..]`, structs as `(f:v,..)`,
# tuples and newtypes as `(..)`, enum variants as `Name`, `Name(..)` or
# `Name(f:v,..)`, options as `Some(..)`/`None`. The parser below reads exactly
# that grammar, plus whitespace and comments so a hand-edited fixture loads.
# Nodes are tuples so they serialise to JSON as they are:
#   ("map", [[k, v], ..])  ("seq", [..])  ("struct", [[field, v], ..])
#   ("tuple", [..])  ("var", name, payload-or-None)  ("str", s)  ("int", n)
#   ("float", x)  ("bool", b)

class RonError(ValueError):
    pass


class _RonParser:
    IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    NUMBER = re.compile(r"[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?")

    def __init__(self, text):
        self.s = text
        self.i = 0

    def fail(self, what):
        raise RonError(f"{what} at offset {self.i}: {self.s[self.i:self.i + 40]!r}")

    def ws(self):
        s, n = self.s, len(self.s)
        while self.i < n:
            c = s[self.i]
            if c in " \t\r\n":
                self.i += 1
            elif s.startswith("//", self.i):
                end = s.find("\n", self.i)
                self.i = n if end < 0 else end + 1
            elif s.startswith("/*", self.i):
                end = s.find("*/", self.i)
                if end < 0:
                    self.fail("unterminated comment")
                self.i = end + 2
            else:
                break

    def peek(self):
        self.ws()
        return self.s[self.i] if self.i < len(self.s) else ""

    def expect(self, ch):
        if self.peek() != ch:
            self.fail(f"expected {ch!r}")
        self.i += 1

    def string(self):
        self.expect('"')
        out, s = [], self.s
        while True:
            if self.i >= len(s):
                self.fail("unterminated string")
            c = s[self.i]
            if c == '"':
                self.i += 1
                return "".join(out)
            if c == "\\":
                nxt = s[self.i + 1:self.i + 2]
                if nxt == "u":
                    if s[self.i + 2:self.i + 3] == "{":
                        end = s.index("}", self.i)
                        out.append(chr(int(s[self.i + 3:end], 16)))
                        self.i = end + 1
                    else:
                        out.append(chr(int(s[self.i + 2:self.i + 6], 16)))
                        self.i += 6
                    continue
                out.append({"n": "\n", "t": "\t", "r": "\r", "0": "\0"}.get(nxt, nxt))
                self.i += 2
                continue
            out.append(c)
            self.i += 1

    def items(self, close, keyed):
        out = []
        while True:
            if self.peek() == close:
                self.i += 1
                return out
            if keyed:
                k = self.value()
                self.expect(":")
                out.append([k, self.value()])
            else:
                out.append(self.value())
            c = self.peek()
            if c == ",":
                self.i += 1
            elif c != close:
                self.fail(f"expected ',' or {close!r}")

    def parens(self):
        """The inside of `( .. )`: named fields make a struct, anything else a tuple."""
        self.expect("(")
        self.ws()
        m = self.IDENT.match(self.s, self.i)
        if m:
            after = m.end()
            while after < len(self.s) and self.s[after] in " \t\r\n":
                after += 1
            if self.s[after:after + 1] == ":" and self.s[after + 1:after + 2] != ":":
                fields = []
                while True:
                    if self.peek() == ")":
                        self.i += 1
                        return ("struct", fields)
                    self.ws()
                    m = self.IDENT.match(self.s, self.i)
                    if not m:
                        self.fail("expected a field name")
                    self.i = m.end()
                    self.expect(":")
                    fields.append([m.group(0), self.value()])
                    c = self.peek()
                    if c == ",":
                        self.i += 1
                    elif c != ")":
                        self.fail("expected ',' or ')'")
        return ("tuple", self.items(")", False))

    def value(self):
        c = self.peek()
        if c == "{":
            self.i += 1
            return ("map", self.items("}", True))
        if c == "[":
            self.i += 1
            return ("seq", self.items("]", False))
        if c == "(":
            return self.parens()
        if c == '"':
            return ("str", self.string())
        if c == "'":
            end = self.s.index("'", self.i + 1)
            text = self.s[self.i + 1:end]
            self.i = end + 1
            return ("str", text)
        m = self.NUMBER.match(self.s, self.i)
        if m and (c.isdigit() or c in "-+."):
            self.i = m.end()
            text = m.group(0)
            if any(ch in text for ch in ".eE"):
                return ("float", float(text))
            return ("int", int(text))
        m = self.IDENT.match(self.s, self.i)
        if m:
            self.i = m.end()
            name = m.group(0)
            if name in ("true", "false"):
                return ("bool", name == "true")
            if name in ("inf", "NaN"):
                return ("float", float(name.lower().replace("nan", "nan")))
            if self.peek() == "(":
                return ("var", name, self.parens())
            return ("var", name, None)
        self.fail("unexpected input")

    def document(self):
        v = self.value()
        if self.peek():
            self.fail("trailing input")
        return v


def ron_parse(text):
    return _RonParser(text).document()


def ron_dump(node):
    """Back to compact RON, the way rift writes it. Fixtures are derived
    from recordings by editing the parsed tree and writing it out again."""
    kind = node[0]
    if kind == "map":
        return "{" + ",".join(f"{ron_dump(k)}:{ron_dump(v)}" for k, v in node[1]) + "}"
    if kind == "seq":
        return "[" + ",".join(ron_dump(v) for v in node[1]) + "]"
    if kind == "struct":
        return "(" + ",".join(f"{k}:{ron_dump(v)}" for k, v in node[1]) + ")"
    if kind == "tuple":
        return "(" + ",".join(ron_dump(v) for v in node[1]) + ")"
    if kind == "var":
        return node[1] + (ron_dump(node[2]) if node[2] is not None else "")
    if kind == "str":
        return json.dumps(node[1], ensure_ascii=False)
    if kind == "int":
        return str(node[1])
    if kind == "float":
        text = repr(float(node[1]))
        return text if ("." in text or "e" in text or "n" in text) else text + ".0"
    if kind == "bool":
        return "true" if node[1] else "false"
    raise RonError(f"cannot write {kind}")


def ron_field(node, name, default=None):
    """A field of a struct, or a string key of a map (the top level is a map:
    serde writes a struct with a flattened member as one)."""
    if node is None:
        return default
    if node[0] == "struct":
        for k, v in node[1]:
            if k == name:
                return v
    elif node[0] == "map":
        for k, v in node[1]:
            if k[0] == "str" and k[1] == name:
                return v
    return default


def ron_some(node):
    """The payload of `Some(x)`, or None for `None`."""
    if node and node[0] == "var" and node[1] == "Some" and node[2]:
        return node[2][1][0] if node[2][0] == "tuple" else node[2]
    return None


def ron_int(node):
    """An integer, unwrapping newtypes such as SpaceId's `(4)`."""
    while node and node[0] == "tuple" and len(node[1]) == 1:
        node = node[1][0]
    return node[1] if node and node[0] == "int" else None


def ron_key(node):
    """A hashable, printable key for a slotmap id `(idx:N,version:V)`, a
    WindowId `(pid:P,idx:I)`, a SpaceId `(N)` or anything else."""
    return ron_dump(node)


# ============================================================ the format
#
# A structural description of a layout file: every path through it, with the
# kinds of value seen there. Ids, frames and sizes are abstracted to their
# types; field names, variant names and the shape of every container are
# kept, because those are what a loader depends on. Two descriptions diff
# into "added", "removed" and "changed" paths, which is how the post-merge
# check names exactly which part of the format moved.

FIELD_KEY = re.compile(r"^[a-z_][a-z0-9_]*$")


def _kind(node):
    k = node[0]
    if k == "struct":
        return "struct(" + ",".join(sorted(f for f, _ in node[1])) + ")"
    if k == "tuple":
        return f"tuple/{len(node[1])}"
    if k == "var":
        return f"variant:{node[1]}"
    if k == "map":
        if node[1] and all(key[0] == "str" and FIELD_KEY.match(key[1]) for key, _ in node[1]):
            return "fieldmap(" + ",".join(sorted(key[1] for key, _ in node[1])) + ")"
        return "map"
    return k


def describe_format(node, path="$", out=None):
    """{path: set(kinds)} for one parsed file."""
    if out is None:
        out = {}
    out.setdefault(path, set()).add(_kind(node))
    k = node[0]
    if k == "struct":
        for field, value in node[1]:
            describe_format(value, f"{path}.{field}", out)
    elif k == "tuple":
        for i, value in enumerate(node[1]):
            describe_format(value, f"{path}.{i}", out)
    elif k == "seq":
        for value in node[1]:
            describe_format(value, f"{path}[]", out)
    elif k == "map":
        fieldmap = _kind(node).startswith("fieldmap")
        for key, value in node[1]:
            if fieldmap:
                describe_format(value, f"{path}.{key[1]}", out)
            else:
                describe_format(key, f"{path}{{k}}", out)
                describe_format(value, f"{path}{{v}}", out)
    elif k == "var" and node[2] is not None:
        describe_format(node[2], f"{path}<{node[1]}>", out)
    return out


def merge_formats(*descs):
    out = {}
    for d in descs:
        for path, kinds in d.items():
            out.setdefault(path, set()).update(kinds)
    return out


def format_to_json(desc):
    return {path: sorted(kinds) for path, kinds in sorted(desc.items())}


def format_from_json(data):
    return {path: set(kinds) for path, kinds in data.items()}


def diff_formats(old, new):
    """(added, removed, changed) paths between two descriptions."""
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = []
    for path in sorted(set(old) & set(new)):
        if old[path] != new[path]:
            changed.append((path, sorted(old[path] - new[path]), sorted(new[path] - old[path])))
    return added, removed, changed


def collapse_paths(paths):
    """Report a moved subtree once, by its shortest path, not once per leaf."""
    out = []
    for p in sorted(paths, key=len):
        if not any(p.startswith(q) and p[len(q):len(q) + 1] in (".", "[", "{", "<")
                   for q in out):
            out.append(p)
    return sorted(out)


# ======================================================= file summaries
#
# What a layout file says about the harness's own windows, read straight from
# the file: which workspace holds which titled window, in which mode, with
# which split ratios, and which windows float where. It is how a cell tells
# whether the save at a stop ran (the file reflects the latest state) or the
# last autosave carried (it reflects the state before the marker change).

def _walk(node, visit):
    visit(node)
    k = node[0]
    if k in ("struct", "map"):
        for a, b in node[1]:
            if k == "map":
                _walk(a, visit)
            _walk(b, visit)
    elif k in ("tuple", "seq"):
        for v in node[1]:
            _walk(v, visit)
    elif k == "var" and node[2] is not None:
        _walk(node[2], visit)


def _window_ids(node):
    """Every `(pid:P,idx:I)` under node, in document order."""
    found = []

    def visit(n):
        if n[0] == "struct" and sorted(f for f, _ in n[1]) == ["idx", "pid"]:
            key = ron_key(n)
            if key not in found:
                found.append(key)
    _walk(node, visit)
    return found


def _ratios(node):
    found = []

    def visit(n):
        if n[0] == "struct":
            for f, v in n[1]:
                if f in ("ratio", "size", "column_width_ratio", "width_offset") and v[0] == "float":
                    found.append(round(v[1], 3))
                elif f == "height_weights" and v[0] == "seq":
                    found.extend(round(e[1], 3) for e in v[1] if e[0] == "float")
    _walk(node, visit)
    return found


def _rename_windows(node, name):
    """node with every WindowId replaced by its window's title, and the
    node-id numbers scrolling keeps dropped: two saves of one state then
    dump identically, whatever pids and ids the windows had."""
    k = node[0]
    if k == "struct":
        if sorted(f for f, _ in node[1]) == ["idx", "pid"]:
            return ("str", name(ron_key(node)))
        return ("struct", [[f, ("int", 0) if f == "node_id" else _rename_windows(v, name)]
                           for f, v in node[1]])
    if k == "map":
        return ("map", sorted(([_rename_windows(a, name), _rename_windows(b, name)]
                               for a, b in node[1]), key=lambda kv: ron_dump(kv[0])))
    if k in ("tuple", "seq"):
        return (k, [_rename_windows(v, name) for v in node[1]])
    if k == "var" and node[2] is not None:
        return ("var", node[1], _rename_windows(node[2], name))
    return node


def summarize_layout_text(text):
    """A compact, comparable reading of one layout file, or {"error": ..}."""
    try:
        doc = ron_parse(text)
    except RonError as exc:
        return {"error": f"unparseable: {exc}"}
    summary = {"schema_version": ron_int(ron_field(doc, "schema_version")),
               "top_level": sorted(k[1] for k, _ in doc[1] if k[0] == "str") if doc[0] == "map" else []}
    titles = {}
    for wid, fp in (ron_field(doc, "persisted_windows") or ("map", []))[1]:
        title = ron_some(ron_field(fp, "title"))
        app = ron_some(ron_field(fp, "app_id"))
        titles[ron_key(wid)] = (title[1] if title and title[0] == "str" else None,
                                app[1] if app and app[0] == "str" else None)
    summary["fingerprints"] = len(titles)
    summary["fingerprinted_titles"] = sorted(t for t, _ in titles.values() if t)

    def name(wid):
        title = titles.get(wid, (None, None))[0]
        return title if title else "?"

    vwm = ron_field(doc, "virtual_workspace_manager")
    workspaces = []
    slot_ids = {}
    store = ron_field(vwm, "workspaces")
    if store and store[0] == "seq":
        for idx, slot in enumerate(store[1]):
            value = ron_some(ron_field(slot, "value"))
            if value is None:
                continue
            version = ron_int(ron_field(slot, "version"))
            key = f"(idx:{idx},version:{version})"
            system = ron_field(value, "layout_system")
            mode = ron_field(value, "layout_mode")
            named = _rename_windows(system, name) if system else None
            entry = {
                "id": key,
                "digest": hashlib.sha1(ron_dump(named).encode()).hexdigest()[:12] if named else None,
                "space": ron_int(ron_field(value, "space")),
                "name": (ron_field(value, "name") or ("str", None))[1],
                "mode": mode[1] if mode and mode[0] == "var" else None,
                "system": system[1] if system and system[0] == "var" else None,
                "windows": [name(w) for w in _window_ids(system)] if system else [],
                "ratios": _ratios(system) if system else [],
            }
            slot_ids[key] = entry
            workspaces.append(entry)
    by_space = ron_field(vwm, "workspaces_by_space")
    if by_space:
        summary["spaces"] = sorted(ron_int(k) for k, _ in by_space[1])
    else:
        # Schema 6 has no per-desktop index: each workspace names its own
        # desktop, and the active map is keyed by desktop.
        active = ron_field(vwm, "active_workspace_per_space")
        summary["spaces"] = sorted({ws["space"] for ws in workspaces if ws["space"] is not None}
                                   | {ron_int(k) for k, _ in (active[1] if active else [])})
    layouts = ron_field(ron_field(doc, "workspace_layouts"), "map")
    summary["layout_keys"] = []
    for key, info in (layouts[1] if layouts else []):
        configs = ron_field(info, "configurations")
        sizes = []
        for size, _ in (configs[1] if configs else []):
            sizes.append([ron_int(ron_field(size, "width")), ron_int(ron_field(size, "height"))])
        k = ron_key(key)
        summary["layout_keys"].append(k)
        ws = slot_ids.get(k)
        if ws is None and key[0] == "tuple" and len(key[1]) == 2:
            ws = slot_ids.get(ron_key(key[1][1]))   # schema 2: ((space),(idx,version))
        if ws is not None:
            ws["sizes"] = sorted(sizes)
    summary["workspaces"] = workspaces
    floating = ron_field(ron_field(doc, "floating"), "floating_windows")
    summary["floating"] = sorted(name(ron_key(w)) for w in (floating[1] if floating else []))
    positions = ron_field(ron_field(doc, "floating_positions"), "positions")
    summary["floating_positions"] = sorted(
        name(ron_key(k[1][2])) if k[0] == "tuple" and len(k[1]) == 3 else "?"
        for k, _ in (positions[1] if positions else []))
    summary["saved_active_space"] = ron_int(ron_some(ron_field(doc, "saved_active_space")))
    summary["display_last_space"] = len((ron_field(doc, "display_last_space") or ("map", []))[1])
    return summary


def workspace_of_titles(summary, titles):
    """The workspace entry of a file summary that holds the given titles."""
    want = set(titles)
    best = None
    for ws in summary.get("workspaces", []):
        have = set(ws.get("windows", [])) & want
        if have and (best is None or len(have) > len(set(best["windows"]) & want)):
            best = ws
    return best


# ================================================================= guest
#
# Everything below up to the host section runs only inside the guest's Aqua
# session (vm-exec starts it as a LaunchAgent in gui/<uid>, the one place
# rift-cli can reach rift). The guard is not decoration: on the developer's
# Mac these functions would kill and restart the rift managing their windows.

GHOME = os.path.expanduser("~")
GBIN = f"{GHOME}/rift-harness/bin"
CLI = f"{GBIN}/rift-cli"
RIFT_BIN = f"{GBIN}/rift"
DTOOL = f"{GBIN}/dtool"
MTOOL = f"{GBIN}/mtool"
LAYOUT = f"{GHOME}/.rift/layout.ron"
CONFIG = f"{GHOME}/.config/rift/config.toml"
ERRLOG = "/tmp/rift.err"
JOB = "rift-harness"
JOB_PLIST = f"{GHOME}/Library/LaunchAgents/rift-harness.plist"
DOCS = "/tmp/persistence-restart"
OUT_ROOT = f"{GHOME}/rift-harness/hx-out/{NAME}"
PREFIX = "prs-"
# A monitor of the harness's own for the archive state: a serial no other
# harness uses, so macOS keeps a separate arrangement and rift a separate
# record for it. Labelled outside chaos.MONITOR_SPECS on purpose, so it never
# lands in the shared monitors-used list.
PROBE_LABEL = "mon-prs"
PROBE_SPEC = dict(width=1600, height=900, serial=0x7e)


def require_guest():
    if (getpass.getuser() != "vm" or not os.path.exists(RIFT_BIN)
            or not os.path.exists(JOB_PLIST)):
        sys.exit(f"{NAME}: --guest runs only inside the VM guest (user vm, with "
                 f"{RIFT_BIN}); use --baseline or --check on the host")


def run_cmd(cmd, timeout=30):
    """(returncode, stdout, stderr) of a shell command; 124 on a timeout."""
    try:
        r = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def sh(cmd, timeout=30):
    return run_cmd(cmd, timeout)[1]


def q(*args):
    """A rift query, parsed. None when rift does not answer."""
    raw = sh(f"{CLI} query " + " ".join(args), timeout=20)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return {"unparsed": raw[:500]}


def x(*args, timeout=30):
    """A rift command; its output, which for most commands is a status line."""
    rc, out, err = run_cmd(f"{CLI} execute " + " ".join(args), timeout)
    return (out + ("\n" + err if err else "")).strip()


def note(msg):
    print(f"  {time.strftime('%H:%M:%S')} {msg}", flush=True)


def wait_for(pred, timeout=10.0, step=0.5):
    end = time.time() + timeout
    while True:
        try:
            value = pred()
        except Exception:      # a half-started rift answers garbage; keep asking
            value = None
        if value:
            return value
        if time.time() >= end:
            return value
        time.sleep(step)


# ------------------------------------------------------------ displays

def displays():
    ds = q("displays")
    return ds if isinstance(ds, list) else []


def space_ids_of(d):
    return d.get("space_ids") or ((d.get("active_space_ids") or []) +
                                  (d.get("inactive_space_ids") or []))


def all_space_ids(ds=None):
    out = []
    for d in ds if ds is not None else displays():
        for s in space_ids_of(d):
            if s not in out:
                out.append(s)
    return out


def display_by_screen(ds, screen_id):
    return next((d for d in ds if int(d.get("screen_id", -1)) == screen_id), None)


def main_display(ds):
    """The display at the origin: rift's frames are visible frames, so its
    origin is (0, menu bar height)."""
    return next((d for d in ds if (d.get("frame") or {}).get("origin", {}).get("x") in (0, 0.0)),
                ds[0] if ds else None)


def cg_displays():
    """`dtool list`: [(id, w, h, x, y, main)]."""
    out = []
    for line in sh(f"{DTOOL} list").splitlines():
        m = re.match(r"(\d+) (\d+)x(\d+)@(-?\d+),(-?\d+) main=(\d)", line)
        if m:
            out.append((int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        int(m.group(4)), int(m.group(5)), m.group(6) == "1"))
    return out


def ws_frames():
    """Window-server frames by window number: what is on screen, as against
    rift's record of it."""
    out = {}
    for line in sh(f"{DTOOL} frames").splitlines():
        parts = line.split()
        if len(parts) == 5 and all(p.lstrip("-").isdigit() for p in parts):
            out[int(parts[0])] = [int(p) for p in parts[1:]]
    return out


# ------------------------------------------------------------- windows

def windows_by_space(ds=None):
    out = {}
    for sid in all_space_ids(ds):
        ws = q("windows", "--space-id", str(sid))
        out[sid] = ws if isinstance(ws, list) else []
    return out


def short(title):
    """`prs-3.txt` -> `3`: the harness's windows are named by number."""
    return title[len(PREFIX):].split(".")[0] if title and title.startswith(PREFIX) else None


def mine(ds=None):
    """{short name: (space, window dict)} for the harness's own windows."""
    out = {}
    for sid, ws in windows_by_space(ds).items():
        for w in ws:
            n = short(w.get("title") or "")
            if n and w.get("app_name") == "TextEdit":
                out[n] = (sid, w)
    return out


def wid_key(wid):
    wid = wid or {}
    return (wid.get("pid"), wid.get("idx"))


def doc_path(n):
    return f"{DOCS}/{PREFIX}{n}.txt"


def open_docs(names, timeout=25.0):
    """Open TextEdit documents prs-<n>.txt and wait until rift lists them.
    A document name is the window's title, which is what lets a restored
    window be recognised after its app relaunched, and what lets this harness
    tell its windows from any another harness left behind."""
    os.makedirs(DOCS, exist_ok=True)
    want = [str(n) for n in names]
    have = mine()
    missing = [n for n in want if n not in have]
    if missing:
        for n in missing:
            with open(doc_path(n), "w") as fh:
                fh.write(f"{NAME} window {n}\n")
        sh("open -a TextEdit " + " ".join(doc_path(n) for n in missing))
    return wait_for(lambda: all(n in mine() for n in want) and mine(), timeout, 1.0) or {}


def close_docs(names=None):
    """Close the harness's windows the way Command-W would. Unmodified
    documents close without asking. Closes sent in quick succession can be
    dropped (three of eight stayed open after one run, tiled on the main
    desktop, for the next harness to find), so it goes round until rift
    lists none of them."""
    wanted = None if names is None else [str(v) for v in names]

    def left():
        return {n: v for n, v in mine().items() if wanted is None or n in wanted}
    for _ in range(4):
        remaining = left()
        if not remaining:
            return True
        for n, (sid, w) in sorted(remaining.items()):
            if w.get("window_server_id") is not None:
                x("window", "close", "--window-id", str(w["window_server_id"]))
                time.sleep(0.6)
        wait_for(lambda: not left(), 6.0, 0.5)
    return not left()


def focus(w):
    wid = w.get("id") or {}
    arg = json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")})
    extra = ""
    if w.get("window_server_id") is not None:
        extra = f" --window-server-id {w['window_server_id']}"
    return "success" in x("window", "focus", "--window-id", f"'{arg}'" + extra).lower()


def is_tiled(w):
    if "is_tiled" in w:
        return bool(w["is_tiled"])
    return not w.get("is_floating")


def set_tiled(n, want=True, tries=3):
    """Tile (or float) one of the harness's windows, checking that it took:
    `toggle-float` acts on whatever is focused, which lags a focus change."""
    for _ in range(tries):
        got = mine().get(str(n))
        if not got:
            return False
        sid, w = got
        if is_tiled(w) == want:
            return True
        if not focus(w):
            time.sleep(0.5)
            continue
        time.sleep(0.5)
        x("window", "toggle-float")
        time.sleep(0.5)
    got = mine().get(str(n))
    return bool(got) and is_tiled(got[1]) == want


def move_to_display(n, uuid):
    got = mine().get(str(n))
    if not got:
        return False
    sid, w = got
    x("display", "move-window", "--uuid", uuid, "--window-id", str(w["id"]["idx"]))
    return bool(wait_for(lambda: any(
        d.get("uuid") == uuid and mine().get(str(n), (None,))[0] in space_ids_of(d)
        for d in displays()), 6.0, 0.5))


def settle(seconds=1.5):
    time.sleep(seconds)


# --------------------------------------------------------------- rift job

def rift_pid():
    out = sh(f"launchctl print gui/{os.getuid()}/{JOB} 2>/dev/null")
    m = re.search(r"^\s*pid = (\d+)", out, re.M)
    return int(m.group(1)) if m else None


def rift_version():
    return sh(f"{RIFT_BIN} --version")


def rift_answers():
    ds = q("displays")
    return isinstance(ds, list) and len(ds) > 0


def wait_rift_up(timeout=40.0):
    """Until rift answers and lists every display the window server has."""
    def up():
        ds = q("displays")
        if not (isinstance(ds, list) and ds):
            return False
        return len(ds) == len(cg_displays()) and all(d.get("space") is not None for d in ds)
    return bool(wait_for(up, timeout, 0.5))


def wait_rift_gone(pid, timeout=12.0):
    def gone():
        return run_cmd(f"kill -0 {pid} 2>/dev/null")[0] != 0
    return bool(wait_for(gone, timeout, 0.1))


def file_state(path=LAYOUT):
    try:
        st = os.stat(path)
        with open(path, "rb") as fh:
            digest = hashlib.sha1(fh.read()).hexdigest()
        return {"mtime": st.st_mtime, "size": st.st_size, "sha1": digest,
                "age": round(time.time() - st.st_mtime, 1)}
    except OSError:
        return None


def read_text(path):
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None


def errlog_offset():
    try:
        return os.path.getsize(ERRLOG)
    except OSError:
        return 0


def errlog_since(offset):
    try:
        with open(ERRLOG, "rb") as fh:
            size = os.path.getsize(ERRLOG)
            fh.seek(offset if offset <= size else 0)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


PERSIST_LINES = re.compile(
    r"Loaded persisted layout|older than the restore window|Could not restore master|"
    r"No saved layout yet|Could not autosave|Ignored unmatched persisted windows|"
    r"Saved layout|Could not save master|Layout save did not finish|"
    r"Loading persisted layout for restore|Persisted layout restore completed|"
    r"Could not restore saved layout|Another Rift instance|panicked|reactor workflow failed")


def persistence_log(text):
    """The persistence lines of an err.log stretch, without timestamps."""
    out = []
    for line in text.splitlines():
        if PERSIST_LINES.search(line):
            line = re.sub(r"^[^A-Za-z]*\d{4}-\d\d-\d\d \d+:\d\d:\d\d\.\d+\s+(\d+ms\s+)?", "", line)
            out.append(line.strip()[:600])
    return out


def log_fields(line):
    """key=value fields of a tracing line."""
    return dict(re.findall(r"(\w+)=([^,\s]+)", line))


def set_age(seconds, path=LAYOUT):
    """Set the file's mtime `seconds` into the past with `touch -t`, which is
    how the restore window is put on one side or the other of a stale file."""
    stamp = time.strftime("%Y%m%d%H%M.%S", time.localtime(time.time() - seconds))
    rc, _, err = run_cmd(f"touch -t {stamp} '{path}'")
    return rc == 0


def start_job():
    """Start the loaded rift job again after its process exited.
    KeepAlive is off in the guest, so launchd does not do it by itself."""
    run_cmd(f"launchctl kickstart gui/{os.getuid()}/{JOB}")


def bootstrap_job():
    """What chaos.restart_rift does, minus deleting the layout file."""
    run_cmd(f"launchctl bootout gui/{os.getuid()}/{JOB} 2>/dev/null", timeout=30)
    time.sleep(1.0)
    run_cmd(f"launchctl bootstrap gui/{os.getuid()} {JOB_PLIST} 2>/dev/null", timeout=30)


KINDS = ("sigterm", "sigkill", "kickstart", "save_and_exit")


def stop_rift(kind):
    """Stop rift one of four ways. Returns what happened: the old pid, whether
    it went, and (for kickstart -k, which restarts in one step) the new pid."""
    pid = rift_pid()
    result = {"kind": kind, "pid_before": pid, "t": time.time()}
    if pid is None:
        result["error"] = "rift was not running"
        return result
    if kind == "sigterm":
        run_cmd(f"kill -TERM {pid}")
    elif kind == "sigkill":
        run_cmd(f"kill -9 {pid}")
    elif kind == "save_and_exit":
        # The client does not come back: rift exits after the save without
        # answering, and the call waits out its timeout (15 s, 2026-11-22).
        # Bounded short here; whether it returned is recorded.
        rc, out, err = run_cmd(f"{CLI} execute save-and-exit", timeout=4)
        result["reply"] = (out + err)[:300]
        result["cli_returned"] = rc != 124
    elif kind == "kickstart":
        run_cmd(f"launchctl kickstart -k gui/{os.getuid()}/{JOB}", timeout=30)
    result["gone"] = wait_rift_gone(pid)
    result["stopped_in"] = round(time.time() - result["t"], 2)
    return result


def start_rift(kind):
    t = time.time()
    if kind in ("sigterm", "sigkill"):
        start_job()
    elif kind == "save_and_exit":
        bootstrap_job()
    # kickstart -k restarted it already.
    up = wait_rift_up()
    return {"up": up, "pid_after": rift_pid(), "started_in": round(time.time() - t, 2)}


def ensure_rift_running():
    """Leave rift running the deployed binary whatever happened."""
    if rift_pid() is None:
        start_job()
        if not wait_rift_up(20):
            bootstrap_job()
            wait_rift_up(30)
    return rift_pid() is not None


# --------------------------------------------------------------- watcher

class MtimeWatcher(threading.Thread):
    """Notes every change of layout.ron's mtime, with the wall time it was
    seen. Running for a whole phase, it is the autosave cadence measurement:
    the gaps between changes nobody caused are the heartbeat."""

    def __init__(self, path=LAYOUT, step=0.25):
        super().__init__(daemon=True)
        self.path, self.step = path, step
        self.changes = []          # (seen_at, mtime, size)
        self.marks = []            # (t, label): saves the harness caused itself
        self.stop = threading.Event()
        self._last = None

    def run(self):
        while not self.stop.is_set():
            try:
                st = os.stat(self.path)
                cur = (st.st_mtime, st.st_size)
            except OSError:
                cur = None
            if cur != self._last:
                if cur is not None and self._last is not None:
                    self.changes.append((time.time(), cur[0], cur[1]))
                self._last = cur
            self.stop.wait(self.step)

    def mark(self, label):
        self.marks.append((time.time(), label))

    def last_change(self):
        return self.changes[-1][0] if self.changes else None

    def wait_tick(self, after=None, timeout=75.0):
        """Block until the file changes after `after` (default: now)."""
        after = time.time() if after is None else after
        end = time.time() + timeout
        while time.time() < end:
            if any(seen > after for seen, _, _ in self.changes):
                return next(seen for seen, _, _ in self.changes if seen > after)
            time.sleep(0.2)
        return None


# --------------------------------------------------------------- capture

def rnd(v, places=3):
    return None if v is None else round(float(v), places)


def norm_node(n, names):
    t = n.get("node_type")
    if t == "window":
        return {"w": names.get(wid_key(n.get("window_id")), "x"), "wt": rnd(n.get("weight")),
                "sel": bool(n.get("is_selected")), "role": n.get("role")}
    if t == "placeholder":
        return {"empty": True}
    return {"k": n.get("layout_kind"), "role": n.get("role"), "wt": rnd(n.get("weight")),
            "sel": bool(n.get("is_selected")),
            "c": [norm_node(c, names) for c in n.get("children") or []]}


def shape_str(n):
    if not n:
        return "-"
    if "w" in n:
        return n["w"]
    if n.get("empty"):
        return "_"
    head = (n.get("k") or "?") + (("/" + n["role"]) if n.get("role") else "")
    return head + "(" + ",".join(shape_str(c) for c in n.get("c", [])) + ")"


def weights_of(n, out=None):
    """Every child's share in tree order, containers' own included."""
    out = [] if out is None else out
    for c in n.get("c", []) if n else []:
        out.append(c.get("wt"))
        weights_of(c, out)
    return out


def selected_leaf(n):
    if not n:
        return None
    if "w" in n:
        return n["w"] if n.get("sel") else None
    for c in n.get("c", []):
        got = selected_leaf(c)
        if got:
            return got
    return None


def screen_role(ds, d):
    """`s1` for the main display, `s3` for this harness's own monitor, `s2`
    (then `s4`, ..) for the others by position. Never the screen number: the
    guest's vdisp monitor came back as screen 21 after a restart of its job,
    and every verdict keyed on `s2` would have judged nothing."""
    main = main_display(ds)
    if d is main:
        return "s1"
    if GUEST_STATE.get("probe_uuid") and d.get("uuid") == GUEST_STATE["probe_uuid"]:
        return "s3"
    others = sorted((o for o in ds if o is not main and o.get("uuid") != GUEST_STATE.get("probe_uuid")),
                    key=lambda o: (o.get("frame") or {}).get("origin", {}).get("x", 0))
    n = others.index(d) if d in others else len(others)
    return "s2" if n == 0 else f"s{n + 3}"


def desktop_label(ds, sid):
    """`d<screen role>:<position>` -- a desktop by its display and its place
    among that display's desktops, which is stable where the id is not."""
    for d in ds:
        ids = space_ids_of(d)
        if sid in ids:
            return f"d{screen_role(ds, d)[1:]}:{ids.index(sid) + 1}"
    return "unlisted"


def capture(label, names_of=None):
    """Everything the cells judge by, read at one moment."""
    ds = displays()
    wins = windows_by_space(ds)
    frames = ws_frames()
    names = {}
    mywins = {}
    for sid, ws in wins.items():
        for w in ws:
            n = short(w.get("title") or "")
            if n and w.get("app_name") == "TextEdit":
                names[wid_key(w.get("id"))] = n
                f = w.get("frame") or {}
                o, s = f.get("origin", {}), f.get("size", {})
                mywins[n] = {
                    "desktop": desktop_label(ds, sid),
                    "space": sid,
                    "floating": bool(w.get("is_floating")),
                    "tiled": is_tiled(w),
                    "rift_frame": [round(o.get("x", 0)), round(o.get("y", 0)),
                                   round(s.get("width", 0)), round(s.get("height", 0))],
                    "ws_frame": frames.get(w.get("window_server_id")),
                    "wsid": w.get("window_server_id"),
                }
    shown = {}
    for d in ds:
        sid = d.get("space")
        if sid is None:
            continue
        lay = q("layout", "--space-id", str(sid))
        entry = {"space": sid, "display": d.get("screen_id"), "name": d.get("name"),
                 "uuid": d.get("uuid")}
        if isinstance(lay, dict) and "container_tree" in lay:
            tree = norm_node(lay["container_tree"], names)
            entry.update({
                "mode": lay.get("mode"),
                "shape": shape_str(tree),
                "weights": weights_of(tree),
                "selected": names.get(wid_key(lay.get("selected_window")),
                                      "x" if lay.get("selected_window") else None),
                "focused": names.get(wid_key(lay.get("focused_window")),
                                     "x" if lay.get("focused_window") else None),
                "floating": sorted(names.get(wid_key(w), "x") for w in lay.get("floating_windows") or []),
                "tiled": sorted(names.get(wid_key(w), "x") for w in lay.get("tiled_windows") or []),
                "tree": tree,
            })
        else:
            entry["absent"] = True
            entry["answer"] = lay
        entry["desktop"] = desktop_label(ds, sid)
        shown[screen_role(ds, d)] = entry
    workspaces = {}
    for sid in all_space_ids(ds):
        got = q("workspaces", "--space-id", str(sid))
        if isinstance(got, list):
            workspaces[desktop_label(ds, sid)] = [
                {"index": w.get("index"), "name": w.get("name"), "mode": w.get("layout_mode"),
                 "active": w.get("is_active"),
                 "mine": sorted(short(v.get("title") or "") for v in w.get("windows") or []
                                if short(v.get("title") or "")),
                 "others": sum(1 for v in w.get("windows") or [] if not short(v.get("title") or ""))}
                for w in got]
    return {
        "label": label,
        "t": time.time(),
        "displays": [{"screen": d.get("screen_id"), "role": screen_role(ds, d), "name": d.get("name"),
                      "size": [round((d.get("frame") or {}).get("size", {}).get("width", 0)),
                               round((d.get("frame") or {}).get("size", {}).get("height", 0))],
                      "origin_x": round((d.get("frame") or {}).get("origin", {}).get("x", 0)),
                      "desktops": len(space_ids_of(d)),
                      "uuid": d.get("uuid")} for d in ds],
        "shown": shown,
        "workspaces": workspaces,
        "windows": mywins,
        "file": file_state(),
    }


def trace_acts(path, kinds=None):
    """Act lines of a fresh flight-recorder dump: {kind: count} and the
    details of the kinds asked for. The recorder starts with rift, so a dump
    after a restart's settle covers exactly the restore."""
    x("trace", "dump", path, timeout=60)
    counts, details = {}, []
    try:
        with open(path) as fh:
            for line in fh:
                if not line.startswith("Act "):
                    continue
                try:
                    entry = json.loads(line[4:])
                except ValueError:
                    continue
                kind = entry.get("kind")
                counts[kind] = counts.get(kind, 0) + 1
                if kinds and kind in kinds:
                    details.append([entry.get("ms"), kind, entry.get("detail")])
    except OSError:
        return {"error": "no dump"}
    try:
        os.remove(path)
    except OSError:
        pass
    return {"counts": counts, "details": details[-200:]}


# --------------------------------------------------------------- validate

_job_seq = [0]


def launchd_oneshot(label, argv, env=None, timeout=45.0):
    """Run argv as its own launchd job and return (exit code, output).

    `rift --validate` checks for Accessibility before it reads anything, and
    TCC grants the guest's rift by path to the responsible process. A child of
    this script would be judged as this script's (bash's) and fail the check
    after a 30 s prompt; a job of its own is its own responsible process, the
    way the rift-harness job is. The plist lives in /tmp, never in
    LaunchAgents: vm-ab refuses to run over strays there."""
    _job_seq[0] += 1
    label = f"{label}-{os.getpid()}-{_job_seq[0]}"
    plist, log = f"/tmp/{label}.plist", f"/tmp/{label}.out"
    envxml = "".join(f"<key>{k}</key><string>{v}</string>" for k, v in (env or {}).items())
    args = "".join(f"<string>{a}</string>" for a in argv)
    with open(plist, "w") as fh:
        fh.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>{args}</array>
  <key>EnvironmentVariables</key><dict>{envxml}</dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><false/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>""")
    uid = os.getuid()
    run_cmd(f"launchctl bootstrap gui/{uid} {plist}")
    code = None
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(0.5)
        info = sh(f"launchctl print gui/{uid}/{label} 2>/dev/null")
        if re.search(r"^\s*state = (not running|exited)", info, re.M) or not info:
            m = re.search(r"last exit code = (\d+)", info)
            code = int(m.group(1)) if m else None
            break
    text = read_text(log) or ""
    run_cmd(f"launchctl bootout gui/{uid}/{label} 2>/dev/null")
    for p in (plist, log):
        try:
            os.remove(p)
        except OSError:
            pass
    return code, text


def validate_text(text, tag):
    """`rift --validate` against a file, through a HOME of its own so the
    live ~/.rift/layout.ron is never touched: rift finds its master file as
    $HOME/.rift/layout.ron. Returns the verdict and rift's own words, with
    the temporary path taken out."""
    home = f"/tmp/prs-validate/{tag}"
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(f"{home}/.rift")
    if text is not None:
        with open(f"{home}/.rift/layout.ron", "w") as fh:
            fh.write(text)
    code, out = launchd_oneshot("prs-validate", [RIFT_BIN, "--validate"], {"HOME": home})
    shutil.rmtree(home, ignore_errors=True)
    lines = [l for l in out.splitlines() if "Master file" in l or "master file" in l]
    message = (lines[-1] if lines else out.strip()[-400:]).replace(home, "$HOME")
    return {"exit": code, "valid": code == 0 and "Master file is valid" in out,
            "message": message}


def abstract_message(message):
    """An error message with its numbers and ids taken out, for comparing
    across builds and sessions."""
    m = re.sub(r"VirtualWorkspaceId\(\d+v\d+\)", "VirtualWorkspaceId(N)", message or "")
    m = re.sub(r"\b\d+\b", "N", m)
    return m


# ----------------------------------------------------------- state helpers

def active_uuid_for(n):
    got = mine().get(str(n))
    if not got:
        return None
    for d in displays():
        if got[0] in space_ids_of(d):
            return d.get("uuid")
    return None


def place_on(names, uuid):
    """Put the given windows on the display's shown desktop."""
    ok = True
    for n in names:
        d = next((d for d in displays() if d.get("uuid") == uuid), None)
        got = mine().get(str(n))
        if not d or not got:
            ok = False
            continue
        if got[0] != d.get("space"):
            ok = move_to_display(n, uuid) and ok
    return ok


def set_mode_for(n, mode):
    """`workspace set-layout` on the desktop holding window n: it acts on the
    focused window's desktop, so focus one of its windows first."""
    got = mine().get(str(n))
    if not got:
        return "no window"
    focus(got[1])
    time.sleep(0.6)
    reply = x("workspace", "set-layout", mode)
    time.sleep(1.0)
    return reply


def float_all(names):
    for n in names:
        set_tiled(n, False)


def set_mode_on(uuid, mode):
    """`workspace set-layout` on a display's shown desktop, reached by
    focusing the display rather than a window: a window can have been
    carried to another display (scrolling's spill), and the mode then lands
    on the wrong desktop."""
    x("display", "focus", "--uuid", uuid)
    time.sleep(0.8)
    reply = x("workspace", "set-layout", mode)
    time.sleep(1.0)
    return reply


def build_tiled(names, mode, uuid):
    """The named windows tiled, in order, on the display's shown desktop, in
    the given mode: untiled first, wherever they are, so the tree is built
    the same way each time; the mode set while the tree is empty; then put on
    the display and tiled."""
    float_all(names)
    set_mode_on(uuid, mode)
    place_on(names, uuid)
    for n in names:
        set_tiled(n, True)
    settle(1.0)
    d = next((d for d in displays() if d.get("uuid") == uuid), {})
    return all(mine().get(str(n), (None, {}))[1].get("is_tiled") and
               mine().get(str(n), (None,))[0] == d.get("space") for n in names)


def skew(n, times=3, orientation="horizontal"):
    """Grow window n's split share `times` steps of about 5%."""
    got = mine().get(str(n))
    if got:
        focus(got[1])
        time.sleep(0.5)
        for _ in range(times):
            x("window", "resize-grow", "--orientation", orientation)
            time.sleep(0.3)
    settle(1.0)


def save_master():
    return x("save-layout", "--master")


def save_to(path):
    return x("save-layout", path)


# ------------------------------------------------------------- composite
#
# The state most cells restart under, across both of the guest's displays:
#   screen 1 (main): 1-4 tiled in bsp, nested, with two skewed splits, and 5
#     floating where TextEdit put it;
#   screen 2 (the vdisp monitor at x=-1864): 6-8 in stack mode, 7 selected.
# The marker change made after the save a cell is about (an autosave, or the
# reference save) is `layout balance` on screen 1 and selecting 8 on screen 2:
# whichever of the two states comes back says which save carried.

S1_TILED = ["1", "2", "3", "4"]
S1_FLOAT = "5"
S2_STACK = ["6", "7", "8"]
ALL_DOCS = S1_TILED + [S1_FLOAT] + S2_STACK
ACT_KINDS = {"layout_size_switch", "ghost_leaf", "hidden_tile_untiled", "ax_destroyed_retired",
             "record", "record_arrival", "record_members", "record_forget", "record_give_up",
             "record_edit", "record_revived", "record_aftercare", "pass_done", "pre_churn",
             "pre_churn_pinned", "archive_adopt", "remap_skipped_destroyed", "float_rescued",
             "litter_destroyed", "litter_noted", "settle", "display_churn_end"}


def screens():
    """(main display, the other one present at start), by uuid."""
    ds = displays()
    main = main_display(ds)
    other = next((d for d in ds if d is not main and d.get("name") != "rift-prs"
                  and d.get("uuid") != GUEST_STATE.get("probe_uuid")), None)
    return main, other


def composite_intact():
    c = capture("check")
    s1, s2 = c["shown"].get("s1", {}), c["shown"].get("s2", {})
    w = c["windows"]
    ok1 = s1.get("mode") == "bsp" and sorted(s1.get("tiled", [])) == S1_TILED
    ok2 = s2.get("mode") == "stack" and sorted(s2.get("tiled", [])) == S2_STACK
    ok5 = w.get(S1_FLOAT, {}).get("floating") and w.get(S1_FLOAT, {}).get("space") == s1.get("space")
    return bool(ok1 and ok2 and ok5)


def skew_composite():
    """Balance screen 1, then skew it the same way every time; select 7."""
    got = mine().get("2")
    if got:
        focus(got[1])
        time.sleep(0.5)
        x("layout", "balance")
        time.sleep(0.5)
    skew("1", 3, "horizontal")
    skew("3", 2, "vertical")
    got = mine().get("7")
    if got:
        focus(got[1])
        time.sleep(0.8)


def build_composite(force=False):
    """Make the composite state, rebuilding only what is not already there."""
    open_docs(ALL_DOCS)
    main, other = screens()
    GUEST_STATE.setdefault("main_uuid", main["uuid"])
    if other is None:
        raise RuntimeError("the guest's second display is missing")
    if force or not composite_intact():
        place_on(S1_TILED + [S1_FLOAT], main["uuid"])
        place_on(S2_STACK, other["uuid"])
        set_tiled(S1_FLOAT, False)
        build_tiled(S1_TILED, "bsp", main["uuid"])
        build_tiled(S2_STACK, "stack", other["uuid"])
    skew_composite()
    return composite_intact()


def marker_composite():
    """The recognisable change after the save a cell is about."""
    got = mine().get("2")
    if got:
        focus(got[1])
        time.sleep(0.5)
        x("layout", "balance")
    got = mine().get("8")
    if got:
        focus(got[1])
        time.sleep(0.8)
    # Focus ends on the float. A stack's selected member follows the window
    # macOS has focused, and a restart of rift does not change that: left on
    # 8, a kill -9 brought 8 back selected although the autosave held 7.
    got = mine().get(S1_FLOAT)
    if got:
        focus(got[1])
    time.sleep(1.0)
    return "balanced screen 1, selected 8 on screen 2, focused the float"


def wait_settled(names, minimum=4.0, timeout=20.0):
    """After a start: until every named window is listed again and two looks
    1.5 s apart agree. The restore runs as each app's windows are
    discovered, so there is no single moment it is done."""
    t0 = time.time()
    time.sleep(minimum)
    last = None
    while time.time() - t0 < timeout:
        c = capture("settling")
        key = json.dumps([{k: (e.get("shape"), e.get("mode"), e.get("selected"))
                           for k, e in sorted(c["shown"].items())},
                          {n: (w["floating"], w["tiled"], w["desktop"]) for n, w in
                           sorted(c["windows"].items())}], sort_keys=True)
        if last == key and all(str(n) in c["windows"] for n in names):
            return round(time.time() - t0, 1)
        last = key
        time.sleep(1.5)
    return None


def max_age_secs():
    """settings.layout_restore.max_age_secs as the guest's config sets it."""
    section, values = None, {}
    for line in (read_text(CONFIG) or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("["):
            section = line.strip("[]").strip()
        elif "=" in line and section == "settings.layout_restore":
            k, v = [p.strip() for p in line.split("=", 1)]
            values[k] = v
    return {"on_start": values.get("on_start", "false (default)"),
            "max_age_secs": int(values.get("max_age_secs", 120)),
            "autosave_secs": int(values.get("autosave_secs", 60))}


def ages():
    m = max_age_secs()["max_age_secs"]
    return {"young": max(m - 40, 5), "old": m + 60}


# The upgrade itself (`--upgrade-to BUILD`): every restart cell stops the
# deployed build, which saves its layout the way it always has, and starts
# BUILD from that file -- what happens to a user's layout.ron the first time
# a new release starts. The deployed build is put back after each cell, so
# the next cell's arrangement is made, and saved, by the build it came from.
UPGRADE = {}


def install_build(path):
    """Copy a build over the deployed binaries, with rift down. Signed ad hoc
    in the guest, as vm-deploy does, so the guest's grants still apply."""
    rc1, _, e1 = run_cmd(f"cp '{path}' '{RIFT_BIN}' && cp '{path}-cli' '{CLI}'")
    rc2, _, e2 = run_cmd(f"codesign --force --sign - '{RIFT_BIN}' '{CLI}'")
    return {"path": path, "copied": rc1 == 0, "signed": rc2 == 0, "error": (e1 + e2).strip()[:200],
            "version": rift_version()}


def upgrade_back(cell):
    """The deployed build running again after an upgrade cell. Its start
    refuses the file the new build wrote (a newer schema) and begins afresh,
    and the caller arranges the next cell from there."""
    stop_rift("sigterm")
    if rift_pid() is not None:
        stop_rift("sigkill")
    back = install_build(UPGRADE["from"])
    start_job()
    back["up"] = wait_rift_up(40) or ensure_rift_running()
    back["running"] = rift_version()
    cell["upgrade_back"] = back
    if back["running"] != UPGRADE["from_version"]:
        note(f"upgrade: could not put back {UPGRADE['from_version']}; running {back['running']}")


def restart_cell(out, cid, kind, age, watcher, names, marker=None, need_tick=False,
                 while_down=None, write_file=None):
    """One restart. S0 is the state the cell is about (the one the last
    autosave holds when `need_tick`), S1 the state after the marker change,
    S2 what came back. `write_file(text) -> text` replaces the file while
    rift is down (a fixture, an older schema); `while_down()` does anything
    else that has to happen with no rift running."""
    cell = {"id": cid, "kind": kind, "age": age}
    age_s = ages().get(age) if isinstance(age, str) else age
    cell["age_seconds"] = age_s
    if need_tick:
        tick = watcher.wait_tick(timeout=75)
        cell["tick"] = tick
        time.sleep(0.3)
        shutil.copy(LAYOUT, f"{out}/{cid}.autosave.ron")
    cell["S0"] = capture("S0")
    save_to(f"{out}/{cid}.S0.ron")
    if marker:
        cell["marker"] = marker()
        settle(1.0)
    cell["S1"] = capture("S1")
    save_to(f"{out}/{cid}.S1.ron")
    off = errlog_offset()
    if kind == "kickstart" and age_s:
        set_age(age_s)
    before = file_state()
    watcher.mark(f"{cid} stop")
    cell["stop"] = stop_rift(kind)
    cell["file_before_stop"] = before
    cell["file_at_stop"] = file_state()
    cell["saved_at_stop"] = bool(before and cell["file_at_stop"] and
                                 cell["file_at_stop"]["mtime"] != before["mtime"])
    if kind == "kickstart":
        # It restarted in the same step; the file it read is the one it wrote.
        cell["file_at_start"] = cell["file_at_stop"]
    if os.path.exists(LAYOUT):
        shutil.copy(LAYOUT, f"{out}/{cid}.stop.ron")
    if UPGRADE and kind == "kickstart":
        cell["upgrade"] = {"skipped": "kickstart -k restarts in one step; nothing to swap"}
    if kind != "kickstart":
        if write_file:
            text = write_file(read_text(LAYOUT))
            with open(LAYOUT, "w") as fh:
                fh.write(text)
            shutil.copy(LAYOUT, f"{out}/{cid}.written.ron")
        if UPGRADE:
            cell["upgrade"] = install_build(UPGRADE["to"])
        if while_down:
            cell["while_down"] = while_down()
        if age_s:
            set_age(age_s)
        cell["file_at_start"] = file_state()
    cell["start"] = start_rift(kind)
    if not cell["start"].get("up"):
        note(f"{cid}: rift did not come back up; starting it again")
        cell["start"]["recovered"] = ensure_rift_running()
    cell["settled_in"] = wait_settled(names)
    cell["S2"] = capture("S2")
    save_to(f"{out}/{cid}.after.ron")
    cell["log"] = persistence_log(errlog_since(off))
    cell["acts"] = trace_acts(f"{out}/{cid}.trace", ACT_KINDS)
    cell["files"] = {}
    for name in ("autosave", "S0", "S1", "stop", "written", "after"):
        text = read_text(f"{out}/{cid}.{name}.ron")
        if text is not None:
            cell["files"][name] = summarize_layout_text(text)
    w = cell["S2"]["windows"]
    note(f"{cid}: stop {cell['stop'].get('stopped_in')}s saved_at_stop={cell['saved_at_stop']} "
         f"start {cell['start'].get('started_in')}s settled {cell['settled_in']}s; "
         + " ".join(f"{k}={e.get('mode')}:{e.get('shape')}" for k, e in sorted(cell["S2"]["shown"].items()))
         + f"; tiled {sorted(n for n in w if w[n]['tiled'])}"
         + (f"; came back on {cell['upgrade'].get('version')}" if cell.get("upgrade", {}).get("path")
            else ""))
    if cell.get("upgrade", {}).get("path"):
        upgrade_back(cell)
    return cell


def file_ticks(watcher, since):
    """Autosave heartbeats seen since `since`: changes the harness did not cause."""
    caused = [t for t, _ in watcher.marks]
    out = []
    for seen, mtime, size in watcher.changes:
        if seen < since:
            continue
        if any(abs(seen - t) < 3.0 for t in caused):
            continue
        out.append(round(mtime, 2))
    return out


# ------------------------------------------------------------- phase: probe

def phase_probe(out):
    """A first look: the raw shapes the real phases are written against."""
    rec = {"phase": "probe", "version": rift_version()}
    watcher = MtimeWatcher()
    watcher.start()
    rec["file_before"] = file_state()
    if os.path.exists(LAYOUT):
        shutil.copy(LAYOUT, f"{out}/layout-before.ron")
    rec["start"] = capture("start")
    note(f"rift {rec['version']}; displays {[d['size'] for d in rec['start']['displays']]}")
    open_docs([1, 2, 3, 4, 5])
    main = main_display(displays())
    ok = build_tiled(["1", "2", "3", "4"], "bsp", main["uuid"])
    note(f"tiled 4 in bsp: {ok}")
    rec["tiled"] = capture("tiled")
    sid = rec["tiled"]["windows"].get("1", {}).get("space")
    rec["raw_layout_tiled"] = q("layout", "--space-id", str(sid))
    skew("1", 3)
    rec["skewed"] = capture("skewed")
    rec["raw_layout_skewed"] = q("layout", "--space-id", str(sid))
    rec["save_master_reply"] = save_master()
    shutil.copy(LAYOUT, f"{out}/bsp.ron")
    for mode in ("stack", "traditional", "master_stack", "scrolling"):
        rec[f"set_{mode}"] = set_mode_for("1", mode)
        rec[f"cap_{mode}"] = capture(mode)
        rec[f"save_{mode}"] = save_to(f"{out}/{mode}.ron")
    rec["set_back"] = set_mode_for("1", "bsp")
    rec["after_modes"] = capture("bsp again")
    # kickstart -k: is it a graceful stop? The file is set five minutes old
    # first; a save at the kick makes it young again.
    set_age(300)
    rec["age_set"] = file_state()
    off = errlog_offset()
    stop = stop_rift("kickstart")
    start = start_rift("kickstart")
    settle(6)
    rec["kickstart"] = {"stop": stop, "start": start, "file_after": file_state(),
                        "log": persistence_log(errlog_since(off))}
    rec["after_kick"] = capture("after kickstart")
    note(f"kickstart: {stop} {start}")
    rec["acts_after_kick"] = trace_acts(f"{out}/kick.trace")
    # validate through a launchd job of its own
    rec["validate_bsp"] = validate_text(read_text(f"{out}/bsp.ron"), "bsp")
    rec["validate_truncated"] = validate_text((read_text(f"{out}/bsp.ron") or "")[:200], "trunc")
    rec["validate_missing"] = validate_text(None, "missing")
    note(f"validate: {rec['validate_bsp']} {rec['validate_truncated']}")
    close_docs()
    rec["final_save"] = save_master()
    watcher.stop.set()
    rec["mtime_changes"] = watcher.changes
    rec["end"] = capture("end")
    return rec


# ------------------------------------------------------------ fixtures

def _top(doc, name):
    for kv in doc[1]:
        if kv[0][0] == "str" and kv[0][1] == name:
            return kv
    return None


def _space_of_workspaces(doc):
    """{workspace key: space id} from the file's own workspace store."""
    out = {}
    store = ron_field(ron_field(doc, "virtual_workspace_manager"), "workspaces")
    for idx, slot in enumerate(store[1] if store else []):
        value = ron_some(ron_field(slot, "value"))
        if value is not None:
            out[f"(idx:{idx},version:{ron_int(ron_field(slot, 'version'))})"] = ron_int(
                ron_field(value, "space"))
    return out


def is_fork_schema(text):
    """Whether `text` is in the fork's own format, the one the rewrites into
    older schemas start from: layouts kept beside the workspaces, in
    `workspace_layouts`. The merged build writes schema 6, upstream's shape,
    with each workspace's layouts inside it. No older build wrote that, so
    there is nothing to rewrite it back into."""
    try:
        doc = ron_parse(text)
    except Exception:
        return False
    return ron_field(ron_field(doc, "workspace_layouts"), "map") is not None


NOT_FORK_SCHEMA = ("this build writes schema 6, upstream's shape; the older schemas are "
                   "rewrites of the fork's schema 3, and the fixtures cover reading them")


def to_schema(text, version):
    """A schema-3 file rewritten the way an older build wrote it.

    Schema 2 (f2a2e56, 2026-07-23) keyed `workspace_layouts` by
    `(native space, workspace)`; 936ec54 (schema 3) dropped the space, and its
    loader migrates the two-part keys back. Schema 1 (3866b7e, 2026-07-22) is
    schema 2 without `space_display_map` and `display_last_space`. Schema 0 is
    a file from before the version field existed. `legacy-tags` additionally
    writes each layout system the internally tagged way
    (`(kind:"bsp",..)`), which `migrate_legacy_layout_system_tags` reads."""
    doc = ron_parse(text)
    if version == "future":
        # One past whatever this build writes: 4 for the fork's schema 3,
        # 7 for the merged build's schema 6.
        current = ron_int(_top(doc, "schema_version")[1]) or 0
        _top(doc, "schema_version")[1] = ("int", max(4, current + 1))
        return ron_dump(doc)
    spaces = _space_of_workspaces(doc)
    layouts = ron_field(ron_field(doc, "workspace_layouts"), "map")
    if version in (2, 1, 0, "legacy-tags"):
        rekeyed = []
        for key, value in layouts[1]:
            space = spaces.get(ron_key(key))
            rekeyed.append([("tuple", [("tuple", [("int", space)]), key]), value])
        layouts[1][:] = rekeyed
        _top(doc, "schema_version")[1] = ("int", 2)
    if version in (1, 0, "legacy-tags"):
        doc[1][:] = [kv for kv in doc[1] if kv[0][1] not in ("space_display_map", "display_last_space")]
        _top(doc, "schema_version")[1] = ("int", 1)
    if version in (0, "legacy-tags"):
        doc[1][:] = [kv for kv in doc[1] if kv[0][1] != "schema_version"]
    if version == "legacy-tags":
        def untag(node):
            k = node[0]
            if (k == "var" and node[1] in ("traditional", "bsp", "master_stack", "scrolling", "stack")
                    and node[2] is not None and node[2][0] == "tuple" and len(node[2][1]) == 1
                    and node[2][1][0][0] == "struct"):
                inner = node[2][1][0]
                return ("struct", [["kind", ("str", node[1])]] +
                        [[f, untag(v)] for f, v in inner[1]])
            if k in ("struct",):
                return (k, [[f, untag(v)] for f, v in node[1]])
            if k == "map":
                return (k, [[untag(a), untag(b)] for a, b in node[1]])
            if k in ("tuple", "seq"):
                return (k, [untag(v) for v in node[1]])
            if k == "var" and node[2] is not None:
                return ("var", node[1], untag(node[2]))
            return node
        doc = untag(doc)
    return ron_dump(doc)


def with_orphan_layout(text):
    """A layout entry for a workspace the store does not have: the dangling
    id that froze every autosave for 13 hours (PE-03).

    Schema 6 keeps each workspace's layouts inside it, so the dangling id
    there is one in the manager's `order` with no workspace behind it."""
    doc = ron_parse(text)
    layouts = ron_field(ron_field(doc, "workspace_layouts"), "map")
    if layouts is not None:
        key, value = layouts[1][0]
        layouts[1].append([ron_parse("(idx:99,version:1)"), value])
        return ron_dump(doc)
    order = ron_field(ron_field(doc, "virtual_workspace_manager"), "order")
    if order is None or order[0] != "seq":
        raise ValueError("no workspace_layouts and no virtual_workspace_manager.order to "
                         "dangle an id from")
    order[1].append(ron_parse("(idx:99,version:1)"))
    return ron_dump(doc)


def with_renamed_space(text, space, offset=9000):
    """Every mention of native space `space` renamed, as if the file came
    from a session where macOS had given the desktop another id. A start from
    it remaps the saved desktop onto the live one by display uuid
    (`reconcile_startup_spaces`), which deletes the fresh workspace the live
    desktop was given -- the path whose leftover layout entry once stopped
    every save (PE-03)."""
    new = space + offset

    def rename(node):
        k = node[0]
        if k == "tuple" and len(node[1]) == 1 and node[1][0] == ("int", space):
            return ("tuple", [("int", new)])
        if k == "struct":
            return (k, [[f, ("tuple", [("int", new)]) if f == "space" and ron_int(v) == space
                         else rename(v)] for f, v in node[1]])
        if k == "map":
            return (k, [[rename(a), rename(b)] for a, b in node[1]])
        if k in ("tuple", "seq"):
            return (k, [rename(v) for v in node[1]])
        if k == "var" and node[2] is not None:
            if node[1] == "Some" and node[2] == ("tuple", [("int", space)]):
                return ("var", "Some", ("tuple", [("int", new)]))
            return ("var", node[1], rename(node[2]))
        return node
    return ron_dump(rename(ron_parse(text)))


def fixture_variants(text, shown_space=None):
    """Every file the loader is asked about, derived from one recording."""
    fork = is_fork_schema(text)
    # `schema-3` is whatever this build writes, so the name holds the
    # recording's own file on a schema-6 build too.
    out = {"schema-3": text}
    for v in (2, 1, 0):
        out[f"schema-{v}"] = to_schema(text, v) if fork else None
    out["schema-0-legacy-tags"] = to_schema(text, "legacy-tags") if fork else None
    out["schema-4-future"] = to_schema(text, "future")
    out["orphan-layout"] = with_orphan_layout(text)
    if shown_space is not None:
        out["renamed-space"] = with_renamed_space(text, shown_space)
    out["truncated"] = text[: len(text) // 2]
    out["empty"] = ""
    out["not-ron"] = "this is not a layout file\n"
    return out


# --------------------------------------------------------------- phase: files

def phase_files(out):
    """Saving, loading and validating: no restarts. Also the time over which
    the autosave heartbeat is measured."""
    rec = {"phase": "files", "version": rift_version(), "config": max_age_secs()}
    watcher = MtimeWatcher()
    watcher.start()
    t0 = time.time()
    off = errlog_offset()
    rec["start"] = capture("start")
    if os.path.exists(LAYOUT):
        shutil.copy(LAYOUT, f"{out}/layout-at-start.ron")
    rec["built"] = build_composite(force=True)
    rec["composite"] = capture("composite")
    # The composite saved three ways: the master file, a path, a path that
    # cannot be written.
    watcher.mark("save --master")
    rec["save_master"] = save_master()
    shutil.copy(LAYOUT, f"{out}/state-composite.ron")
    rec["save_bad_path"] = save_to("/nonexistent-prs/x.ron")
    for n, label in (("2", "s1"), ("7", "s2")):
        got = mine().get(n)
        if got:
            focus(got[1])
            time.sleep(0.8)
        rec[f"save_path_{label}"] = save_to(f"{out}/saved-{label}.ron")
    rec["load"] = load_layout_cells(out, watcher)
    # Every mode's file, for the format: screen 1 through each mode.
    rec["mode_files"] = {}
    for mode in ("traditional", "stack", "master_stack"):
        rec["mode_files"][mode] = set_mode_for("1", mode)
        save_to(f"{out}/state-mode-{mode}.ron")
    # Scrolling with two windows only: with four, setting it put three of
    # them onto the monitor at the left (probe, 2026-11-22).
    set_mode_for("1", "bsp")
    for n in ("3", "4"):
        set_tiled(n, False)
    rec["mode_files"]["scrolling"] = set_mode_for("1", "scrolling")
    rec["scrolling_capture"] = capture("scrolling")
    save_to(f"{out}/state-mode-scrolling.ron")
    set_mode_for("1", "bsp")
    rec["rebuilt"] = build_composite(force=True)
    # The loader's verdict on every derived file and every committed fixture.
    composite = read_text(f"{out}/state-composite.ron")
    shown1 = rec["composite"]["shown"].get("s1", {}).get("space")
    os.makedirs(f"{out}/derived", exist_ok=True)
    rec["validate"] = {}
    for name, text in sorted(fixture_variants(composite, shown1).items()):
        if text is None:
            rec["validate"][f"derived/{name}"] = {"skipped": NOT_FORK_SCHEMA}
            continue
        with open(f"{out}/derived/{name}.ron", "w") as fh:
            fh.write(text)
        rec["validate"][f"derived/{name}"] = validate_text(text, name)
    for fname in sorted(os.listdir(FIXTURES)) if os.path.isdir(FIXTURES) else []:
        if fname.endswith(".ron"):
            rec["validate"][f"fixtures/{fname[:-4]}"] = validate_text(
                read_text(os.path.join(FIXTURES, fname)), "fx-" + fname[:-4])
    rec["validate"]["missing"] = validate_text(None, "missing")
    for k, v in sorted(rec["validate"].items()):
        if "skipped" in v:
            note(f"validate {k}: skipped ({v['skipped'][:60]}...)")
            continue
        note(f"validate {k}: {'valid' if v['valid'] else v['message'][:120]}")
    # Two heartbeats at least, so the cadence is measured, not assumed.
    while len(file_ticks(watcher, t0)) < 3 and time.time() - t0 < 200:
        time.sleep(1.0)
    rec["ticks"] = file_ticks(watcher, t0)
    rec["autosaved"] = read_text(LAYOUT) and summarize_layout_text(read_text(LAYOUT))
    shutil.copy(LAYOUT, f"{out}/autosaved.ron")
    rec["never_shown"] = never_shown_check(rec["autosaved"])
    rec["log"] = persistence_log(errlog_since(off))
    watcher.stop.set()
    rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
    rec["end"] = capture("end")
    return rec


def never_shown_check(summary):
    """PE-02: every desktop rift lists that has no layout state is left out
    of the file, and the save still succeeds."""
    ds = displays()
    listed = all_space_ids(ds)
    in_file = set(summary.get("spaces", [])) if isinstance(summary, dict) else set()
    return {"listed": len(listed),
            "listed_not_in_file": [desktop_label(ds, s) for s in listed if s not in in_file],
            "in_file_not_listed": len([s for s in in_file if s not in listed])}


def load_layout_cells(out, watcher=None):
    """`load-layout` both scopes, from a path and from the master file."""
    cells = {}

    def one(name, focus_n, change, args):
        for attempt in range(2):
            got = mine().get(focus_n)
            if got:
                focus(got[1])
                time.sleep(0.8)
            ref = capture(f"{name} ref")
            if "--master" in args:
                if watcher:
                    watcher.mark(f"load {name}: reference save")
                # The master file is the reference: written now, so the load
                # puts back this state and not whatever the last heartbeat
                # caught. A heartbeat landing between this save and the load
                # would write the changed state over it; the attempt is then
                # made again (the first run of this cell was lucky, the
                # second was not).
                save_master()
            written = (file_state() or {}).get("mtime")
            change()
            changed = capture(f"{name} changed")
            off = errlog_offset()
            # The CLI answers "Command executed successfully" whatever the
            # restore reports; what it did is in err.log.
            reply = x("load-layout", *args)
            raced = "--master" in args and (file_state() or {}).get("mtime") != written
            settle(2.0)
            after = capture(f"{name} after")
            cells[name] = {"args": list(args), "reply": reply, "ref": ref, "changed": changed,
                           "after": after, "log": persistence_log(errlog_since(off)),
                           "heartbeat_intervened": raced, "attempt": attempt + 1}
            if not raced:
                break
        note(f"load {name}: {reply[:140]}")

    def balance_s1():
        got = mine().get("2")
        if got:
            focus(got[1])
            time.sleep(0.5)
        x("layout", "balance")
        time.sleep(1.0)

    def select_6():
        got = mine().get("6")
        if got:
            focus(got[1])
        time.sleep(1.0)

    one("path-workspace", "2", balance_s1, [f"{out}/saved-s1.ron", "--scope", "workspace"])
    one("path-space", "7", select_6, [f"{out}/saved-s2.ron", "--scope", "space"])
    one("master-workspace", "2", balance_s1, ["--master"])
    one("master-space", "7", select_6, ["--master", "--scope", "space"])
    one("missing-path", "2", lambda: None, [f"{out}/nothing-here.ron"])
    # A file saved on screen 1 loaded onto screen 2's desktop: what a
    # portable file does when it lands somewhere else.
    one("path-cross", "7", lambda: None, [f"{out}/saved-s1.ron", "--scope", "workspace"])
    return cells


# -------------------------------------------------------------- phase: matrix

def phase_matrix(out, which):
    rec = {"phase": f"matrix-{which}", "version": rift_version(), "config": max_age_secs(),
           "ages": ages()}
    watcher = MtimeWatcher()
    watcher.start()
    rec["start"] = capture("start")
    rec["built"] = build_composite(force=True)
    cells = []
    for kind in ("sigterm", "save_and_exit", "kickstart", "sigkill"):
        intact = build_composite()
        cell = restart_cell(out, f"{kind}-{which}", kind, which, watcher, ALL_DOCS,
                            marker=marker_composite, need_tick=(kind == "sigkill"))
        cell["pre_intact"] = intact
        cells.append(cell)
    rec["cells"] = cells
    watcher.stop.set()
    rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
    return rec


def phase_matrix_young(out):
    return phase_matrix(out, "young")


def phase_matrix_old(out):
    return phase_matrix(out, "old")


# --------------------------------------------------------------- phase: modes

MODE_DOCS = ["1", "2", "3", "4"]


def phase_modes(out):
    """Each layout mode on screen 1 with four windows (two for scrolling),
    restarted by SIGTERM at a young age; then a mode toggle's parked tree, a
    stack inside a traditional tree, and the floating mode."""
    rec = {"phase": "modes", "version": rift_version(), "config": max_age_secs()}
    watcher = MtimeWatcher()
    watcher.start()
    close_docs([n for n in ALL_DOCS if n not in MODE_DOCS])
    open_docs(MODE_DOCS)
    main, _ = screens()
    cells = []

    def tweak(mode):
        if mode == "bsp":
            skew("1", 3)
            skew("3", 2, "vertical")
        elif mode == "traditional":
            skew("1", 3)
        elif mode == "master_stack":
            x("layout", "adjust-master-ratio", "0.1")
            settle(0.8)
        # A selection that is not the default one -- except in scrolling,
        # where the columns left of the selected one are laid out at
        # negative x and macOS hands them to the monitor on the left
        # (2026-11-22: window 1 went to screen 2 with 2 selected). With the
        # first column selected the rest run off the right edge, where there
        # is no display.
        got = mine().get("3" if mode != "scrolling" else "1")
        if got:
            focus(got[1])
            time.sleep(0.8)

    for mode in ("bsp", "traditional", "stack", "master_stack", "scrolling"):
        names = MODE_DOCS if mode != "scrolling" else ["1", "2"]
        for n in MODE_DOCS:
            if n not in names:
                set_tiled(n, False)
        pre = build_tiled(names, mode, main["uuid"])
        tweak(mode)
        cell = restart_cell(out, f"mode-{mode}", "sigterm", "young", watcher, MODE_DOCS)
        cell["pre_intact"] = pre
        cell["mode"] = mode
        cells.append(cell)

    # A toggle parks the tree it leaves and brings it back on the way back.
    # The parked trees are runtime state; whether one outlives a restart is
    # the question.
    build_tiled(MODE_DOCS, "bsp", main["uuid"])
    skew("1", 3)
    skew("3", 2, "vertical")
    before_toggle = capture("bsp before toggle")
    got = mine().get("2")
    focus(got[1])
    time.sleep(0.5)
    x("workspace", "toggle-layout", "bsp", "stack")
    settle(1.0)
    cell = restart_cell(out, "toggle-parked", "sigterm", "young", watcher, MODE_DOCS)
    got = mine().get("2")
    focus(got[1])
    time.sleep(0.5)
    x("workspace", "toggle-layout", "bsp", "stack")
    settle(1.5)
    cell["before_toggle"] = before_toggle
    cell["toggled_back"] = capture("toggled back")
    cells.append(cell)

    # A stacked container inside a traditional tree: 2 and 3 joined and
    # stacked between 1 and 4.
    build_tiled(MODE_DOCS, "traditional", main["uuid"])
    got = mine().get("3")
    focus(got[1])
    time.sleep(0.5)
    steps = [x("layout", "join-window", "left")]
    settle(0.8)
    steps.append(x("layout", "toggle-stack"))
    settle(1.0)
    cell = restart_cell(out, "traditional-stack", "sigterm", "young", watcher, MODE_DOCS)
    cell["steps"] = steps
    cells.append(cell)

    # The floating mode cannot be set from the CLI (parse_layout_mode refuses
    # it), only by a workspace rule. A rule names a workspace by index, and
    # every desktop's only workspace is index 0 in this config, so the rule
    # goes on a second workspace made on screen 1's desktop for the purpose,
    # set at runtime (`config set`, which leaves the file alone) and undone.
    cells.append(floating_mode_cell(out, watcher, main))
    rec["cells"] = cells
    watcher.stop.set()
    rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
    return rec


def workspaces_on(n):
    got = mine().get(n)
    if not got:
        return []
    ws = q("workspaces", "--space-id", str(got[0]))
    return ws if isinstance(ws, list) else []


def floating_mode_cell(out, watcher, main):
    cell = {"id": "mode-floating", "kind": "sigterm", "age": "young", "setup": []}
    build_tiled(MODE_DOCS, "bsp", main["uuid"])
    for n in ("3", "4"):
        set_tiled(n, False)
    got = mine().get("1")
    focus(got[1])
    time.sleep(0.5)
    try:
        cell["setup"].append(["create", x("workspace", "create")])
        settle(1.0)
        listed = workspaces_on("1")
        cell["setup"].append(["workspaces", [(w.get("index"), w.get("layout_mode")) for w in listed]])
        if len(listed) < 2:
            cell["skipped"] = "workspace create did not make a second workspace"
            return cell
        rule = json.dumps([{"workspace": 1, "layout": "floating"}])
        # Positional KEY VALUE (the `--key/--value` in the command's own doc
        # comment is refused by its parser).
        cell["setup"].append(["rule", x("config", "set", "virtual_workspaces.workspace_rules",
                                        f"'{rule}'")])
        settle(1.0)
        for n in ("1", "2"):
            got = mine().get(n)
            focus(got[1])
            time.sleep(0.5)
            cell["setup"].append([f"move {n}", x("workspace", "move-window", "1")])
            time.sleep(0.8)
        cell["setup"].append(["switch", x("workspace", "switch", "1")])
        settle(1.5)
        listed = workspaces_on("1") or workspaces_on("2")
        cell["setup"].append(["workspaces", [(w.get("index"), w.get("layout_mode"), w.get("window_count"))
                                             for w in listed]])
        floating_ws = next((w for w in listed if w.get("layout_mode") == "floating"), None)
        if not floating_ws:
            cell["skipped"] = "the rule did not make the workspace floating"
            return cell
        cell.update(restart_cell(out, "mode-floating", "sigterm", "young", watcher, MODE_DOCS))
        cell["workspaces_after"] = [(w.get("index"), w.get("layout_mode"), w.get("window_count"),
                                     sorted(short(v.get("title") or "") or "x" for v in w.get("windows") or []))
                                    for w in (workspaces_on("1") or workspaces_on("2"))]
    finally:
        # Undo, in the order that leaves nothing behind: the rule, the
        # workspace (its windows go to the neighbour), then the config as the
        # file has it.
        cell.setdefault("undo", [])
        cell["undo"].append(x("config", "set", "virtual_workspaces.workspace_rules", "'[]'"))
        got = mine().get("1") or mine().get("2")
        if got:
            focus(got[1])
            time.sleep(0.5)
        for _ in range(3):
            listed = workspaces_on("1") or workspaces_on("2")
            if len(listed) <= 1:
                break
            x("workspace", "switch", str(len(listed) - 1))
            time.sleep(0.8)
            cell["undo"].append(x("workspace", "destroy"))
            time.sleep(1.0)
        cell["undo"].append(x("config", "reload"))
        settle(1.0)
        cell["workspaces_final"] = [(w.get("index"), w.get("layout_mode")) for w in
                                    (workspaces_on("1") or workspaces_on("2"))]
    return cell


# ------------------------------------------------------------- phase: special

def show_desktop(sid, tries=3):
    """`space switch-to` by the global Mission Control index, checked."""
    for _ in range(tries):
        order = all_space_ids()
        if sid not in order:
            return False
        if any(d.get("space") == sid for d in displays()):
            return True
        x("space", "switch-to", str(order.index(sid) + 1))
        if wait_for(lambda: any(d.get("space") == sid for d in displays()), 5.0, 0.5):
            time.sleep(1.0)
            return True
    return False


def wait_main_size(width, timeout=15.0):
    return bool(wait_for(lambda: (main_display(displays()) or {}).get("frame", {}).get(
        "size", {}).get("width") == width, timeout, 0.5))


def set_main_mode(w, h):
    main = next((d for d in cg_displays() if d[5]), None)
    if not main:
        return "no main display"
    reply = sh(f"{DTOOL} setmode {w} {h} {main[0]}")
    time.sleep(2.0)
    return reply


def per_size_cell(out, watcher):
    """One workspace seen at two screen sizes keeps a tree per size. Each
    size's ratios are set apart, the restart is taken at the first size,
    and the second size is visited again after it."""
    cell = {"id": "per-size", "kind": "sigterm", "age": "young"}
    main_cg = next((d for d in cg_displays() if d[5]), None)
    orig = (main_cg[1], main_cg[2])
    GUEST_STATE["main_mode"] = orig
    alt = (1920, 1044) if orig != (1920, 1044) else (1600, 870)
    cell["sizes"] = [list(orig), list(alt)]
    close_docs([n for n in ALL_DOCS if n not in MODE_DOCS])
    open_docs(MODE_DOCS)
    main, _ = screens()
    build_tiled(MODE_DOCS, "bsp", main["uuid"])
    skew("1", 3)
    cell["A1"] = capture("size A")
    cell["to_alt"] = set_main_mode(*alt)
    wait_main_size(alt[0])
    settle(3.0)
    cell["B1"] = capture("size B, carried over")
    got = mine().get("2")
    focus(got[1])
    time.sleep(0.5)
    x("layout", "balance")
    skew("4", 4)
    cell["B2"] = capture("size B, own ratios")
    cell["to_orig"] = set_main_mode(*orig)
    wait_main_size(orig[0] - 0)
    settle(3.0)
    cell["A2"] = capture("size A again")
    restart = restart_cell(out, "per-size", "sigterm", "young", watcher, MODE_DOCS)
    cell.update({k: v for k, v in restart.items() if k not in ("id", "kind", "age")})
    cell["to_alt_after"] = set_main_mode(*alt)
    wait_main_size(alt[0])
    settle(3.0)
    cell["B3"] = capture("size B after the restart")
    cell["to_orig_after"] = set_main_mode(*orig)
    wait_main_size(orig[0])
    settle(3.0)
    cell["A3"] = capture("size A at the end")
    return cell


def never_shown_cell(out, watcher):
    """A desktop's layout survives two restarts in a row in which nobody
    shows it: loaded state is state, and a save must not prune it as if the
    desktop had never been shown (PE-02's pruning, upstream's "allow saving
    workspaces that were never shown")."""
    cell = {"id": "never-shown", "steps": []}
    ds = displays()
    main = main_display(ds)
    shown = main.get("space")
    hidden = [sid for sid in space_ids_of(main) if sid != shown]
    if not hidden:
        cell["skipped"] = "screen 1 has no second desktop"
        return cell
    h = hidden[-1]
    cell["desktop"] = desktop_label(ds, h)
    open_docs(["6"])
    if not show_desktop(h):
        cell["skipped"] = "could not show the hidden desktop"
        return cell
    # Onto the desktop by moving the window to the display that is showing
    # it: `space move-window` answered "there is no focused window to move"
    # here (2026-11-22), and the desktop went through the restarts empty.
    set_tiled("6", False)
    cell["steps"].append(["to the display", move_to_display("6", main["uuid"])])
    time.sleep(1.0)
    set_tiled("6", True)
    cell["steps"].append(set_mode_for("6", "stack"))
    cell["on_it"] = capture("on the desktop")
    show_desktop(shown)
    cell["away"] = capture("shown away")
    first = restart_cell(out, "never-shown-1", "sigterm", "young", watcher, ["6"])
    cell["first"] = {k: first[k] for k in ("S2", "log", "start", "files", "saved_at_stop")}
    second = restart_cell(out, "never-shown-2", "sigterm", "young", watcher, ["6"])
    cell["second"] = {k: second[k] for k in ("S2", "log", "start", "files", "saved_at_stop")}
    # The save at the second stop was made by a rift that never showed the
    # desktop: the same pruning every heartbeat applies.
    cell["file_after_tick"] = second["files"].get("stop") or {}
    if os.path.exists(f"{out}/never-shown-2.stop.ron"):
        shutil.copy(f"{out}/never-shown-2.stop.ron", f"{out}/never-shown.tick.ron")
    cell["shown_again"] = show_desktop(h)
    cell["on_it_after"] = capture("on the desktop after two restarts")
    # Put it back the way the guest had it: bsp, nothing on it, not shown.
    set_tiled("6", False)
    set_mode_for("6", "bsp")
    close_docs(["6"])
    show_desktop(shown)
    cell["end"] = capture("end")
    return cell


def ghost_cell(out, watcher):
    """TextEdit relaunched while rift was down, with every document but one:
    the file holds a tiled window no app will report again. Its slot must go
    once TextEdit's windows are discovered (PE-07), and the others must be
    recognised by title across the relaunch."""
    close_docs([n for n in ALL_DOCS if n not in MODE_DOCS])
    open_docs(MODE_DOCS)
    main, _ = screens()
    build_tiled(MODE_DOCS, "bsp", main["uuid"])
    skew("1", 3)
    got = mine().get("1")
    focus(got[1])
    time.sleep(0.5)

    def relaunch_without_4():
        before = sh("pgrep -x TextEdit")
        run_cmd("killall TextEdit")
        wait_for(lambda: run_cmd("pgrep -x TextEdit")[0] != 0, 10.0, 0.5)
        keep = [doc_path(n) for n in MODE_DOCS if n != "4"]
        # -F: fresh, without the windows TextEdit would restore by itself.
        run_cmd("open -F -a TextEdit " + " ".join(keep))
        # With no rift up there is nobody to ask about windows, and wtool's
        # titles come back empty from inside this LaunchAgent: a new pid and
        # a pause for the documents to open are what can be checked.
        after = wait_for(lambda: sh("pgrep -x TextEdit"), 10.0, 0.5)
        time.sleep(4.0)
        return {"relaunched": bool(after) and after != before, "pid": after}

    cell = restart_cell(out, "ghost-relaunch", "sigterm", "young", watcher,
                        [n for n in MODE_DOCS if n != "4"], while_down=relaunch_without_4)
    return cell


def phase_special_a(out):
    rec = {"phase": "special-a", "version": rift_version(), "config": max_age_secs()}
    watcher = MtimeWatcher()
    watcher.start()
    rec["start"] = capture("start")
    rec["cells"] = []
    for fn in (per_size_cell, never_shown_cell, ghost_cell):
        try:
            rec["cells"].append(fn(out, watcher))
        except Exception as exc:
            import traceback
            traceback.print_exc()
            rec["cells"].append({"id": fn.__name__, "crashed": repr(exc)})
            ensure_rift_running()
    watcher.stop.set()
    rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
    return rec


def composite_fixture():
    """The committed composite fixture and what it should bring back, or the
    one this run's files phase recorded."""
    for path in (os.path.join(FIXTURES, "state-composite.ron"),
                 f"{OUT_ROOT}/{GUEST_STATE.get('tag')}/files/state-composite.ron"):
        expect = path[:-4] + ".expect.json"
        if os.path.exists(path):
            if os.path.exists(expect):
                with open(expect) as fh:
                    return path, json.load(fh)
            rec = os.path.join(os.path.dirname(path), "record.json")
            if os.path.exists(rec):
                with open(rec) as fh:
                    return path, expectation_of(json.load(fh).get("composite"))
            return path, None
    return None, None


def expectation_of(cap):
    """What a capture says a restore of its file must bring back."""
    if not cap:
        return None
    return {"shown": {k: {f: e.get(f) for f in ("mode", "shape", "weights", "selected", "tiled",
                                               "floating")}
                      for k, e in cap.get("shown", {}).items()},
            "floating": sorted(n for n, w in cap.get("windows", {}).items() if w.get("floating")),
            "tiled": sorted(n for n, w in cap.get("windows", {}).items() if w.get("tiled"))}


def phase_special_b(out):
    rec = {"phase": "special-b", "version": rift_version(), "config": max_age_secs()}
    watcher = MtimeWatcher()
    watcher.start()
    rec["start"] = capture("start")
    cells = []
    build_composite(force=True)
    if not is_fork_schema(read_text(LAYOUT) or ""):
        rec["cells"] = [{"id": cid, "skipped": NOT_FORK_SCHEMA}
                        for cid in ("restart-schema-2", "restart-schema-legacy-tags",
                                    "restart-schema-2-old")]
        note(f"special-b: skipped, {NOT_FORK_SCHEMA}")
        watcher.stop.set()
        rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
        return rec
    # Schema 1 and plain schema 0 are left to `validate`: the loader treats
    # them as schema 2 minus fields it defaults, and the legacy-tags file is
    # schema 0 through both migrations at once.
    for variant in (2, "legacy-tags"):
        build_composite()
        cells.append(restart_cell(
            out, f"restart-schema-{variant}", "sigterm", "young", watcher, ALL_DOCS,
            write_file=lambda text, v=variant: to_schema(text, v)))
    # A schema-2 file past the restore window: the migration and the
    # windows' release together.
    build_composite()
    cells.append(restart_cell(
        out, "restart-schema-2-old", "sigterm", "old", watcher, ALL_DOCS,
        write_file=lambda text: to_schema(text, 2)))
    rec["cells"] = cells
    watcher.stop.set()
    rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
    return rec


def phase_special_c(out):
    rec = {"phase": "special-c", "version": rift_version(), "config": max_age_secs()}
    watcher = MtimeWatcher()
    watcher.start()
    rec["start"] = capture("start")
    cells = []
    # A file with a dangling workspace: refused, and the autosave that
    # follows must still write (PE-03).
    build_composite(force=True)
    cell = restart_cell(out, "orphan-layout", "sigterm", "young", watcher, ALL_DOCS,
                        write_file=with_orphan_layout)
    off = errlog_offset()
    cell["tick"] = watcher.wait_tick(after=time.time(), timeout=75)
    cell["after_tick"] = summarize_layout_text(read_text(LAYOUT) or "")
    cell["log_after_tick"] = persistence_log(errlog_since(off))
    cells.append(cell)
    # A file whose desktop has another id: remapped by display at startup.
    build_composite(force=True)
    shown1 = capture("ids")["shown"].get("s1", {}).get("space")
    cell = restart_cell(out, "renamed-space", "sigterm", "young", watcher, ALL_DOCS,
                        write_file=lambda text: with_renamed_space(text, shown1))
    cell["renamed"] = [shown1, shown1 + 9000]
    # The heartbeat is the orphan cell's to wait for; here the same save path
    # is asked for directly, which reports a failure instead of logging it.
    off = errlog_offset()
    before = file_state()
    watcher.mark("save --master")
    cell["save_reply"] = save_master()
    time.sleep(0.5)
    cell["log_after_tick"] = persistence_log(errlog_since(off))
    # The CLI reports success either way; the file and the log say whether
    # the save happened.
    wrote = (file_state() or {}).get("mtime") != (before or {}).get("mtime") and \
        any(f"Saved layout, path={LAYOUT}" in l for l in cell["log_after_tick"])
    cell["tick"] = time.time() if wrote else None
    cell["after_tick"] = summarize_layout_text(read_text(LAYOUT) or "")
    cells.append(cell)
    # Yesterday's file: the composite fixture, with the windows untiled and
    # both desktops back in bsp, so everything that comes back is the file's.
    path, expect = composite_fixture()
    if path:
        fixture, rekeyed = rekeyed_to_live_displays(read_text(path))
        if rekeyed:
            note("yesterday: the fixture's display ids under today's: "
                 + ", ".join(f"{a[:8]} -> {b[:8]}" for a, b in rekeyed.items()))
        float_all(S1_TILED + S2_STACK)
        for n in ("1", "6"):
            set_mode_for(n, "bsp")
        cell = restart_cell(out, "yesterday", "sigterm", "young", watcher, ALL_DOCS,
                            write_file=lambda text: fixture)
        cell["fixture"] = os.path.relpath(path, HARNESS) if path.startswith(HARNESS) else path
        cell["expect"] = expect
        cell["rekeyed"] = rekeyed
        cells.append(cell)
    cells.append(restore_flag_cell(out, watcher))
    rec["cells"] = cells
    watcher.stop.set()
    rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
    return rec


UUID = re.compile(r'"([0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})"')


def rekeyed_to_live_displays(text):
    """A recorded file under today's display ids, and which ids it changed.

    A saved desktop is found by its display's id, and the guest's main
    display came back under another one after a restart of the VM
    (FC9FF05D-... when the composite fixture was recorded, 593D6FCE-...
    since). Read as it was, the file's main desktop belonged to a display that
    was not there: neither build put its tree back, and the cell judged a
    change of display identity rather than the restore it is for (PE-01).
    One recorded display that is not live and one live display that is not
    recorded are taken to be the same display; anything less clear-cut is
    left as recorded."""
    recorded = set(UUID.findall(text or ""))
    live = {d.get("uuid") for d in displays() if d.get("uuid")}
    gone, new = sorted(recorded - live), sorted(live - recorded)
    if len(gone) == 1 and len(new) == 1:
        return text.replace(gone[0], new[0]), {gone[0]: new[0]}
    return text, {}


def restore_flag_cell(out, watcher):
    """`rift --restore` ignores the restore window (PE-01): an old file
    brings everything back. The deployed binary, run with the flag as a
    launchd job of its own, then stopped and the rift-harness job started
    again, so the guest ends on the service it started on."""
    cid = "restore-flag-old"
    cell = {"id": cid, "kind": "sigterm", "age": "old", "files": {}}
    build_composite()
    cell["S0"] = cell["S1"] = capture("S1")
    save_to(f"{out}/{cid}.S1.ron")
    cell["stop"] = stop_rift("sigterm")
    if os.path.exists(LAYOUT):
        shutil.copy(LAYOUT, f"{out}/{cid}.stop.ron")
    set_age(ages()["old"])
    cell["file_at_start"] = file_state()
    label, uid = "prs-rift-restore", os.getuid()
    plist, log = f"/tmp/{label}.plist", f"/tmp/{label}.err"
    with open(plist, "w") as fh:
        fh.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array><string>{RIFT_BIN}</string><string>--restore</string></array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><false/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>""")
    try:
        os.remove(log)
    except OSError:
        pass
    t = time.time()
    run_cmd(f"launchctl bootstrap gui/{uid} {plist}")
    cell["start"] = {"up": wait_rift_up(), "started_in": round(time.time() - t, 2)}
    cell["settled_in"] = wait_settled(ALL_DOCS)
    cell["S2"] = capture("S2 under --restore")
    save_to(f"{out}/{cid}.after.ron")
    cell["log"] = persistence_log(read_text(log) or "")
    cell["acts"] = trace_acts(f"{out}/{cid}.trace", ACT_KINDS)
    info = sh(f"launchctl print gui/{uid}/{label} 2>/dev/null")
    m = re.search(r"^\s*pid = (\d+)", info, re.M)
    if m:
        run_cmd(f"kill -TERM {m.group(1)}")
        wait_rift_gone(int(m.group(1)))
    run_cmd(f"launchctl bootout gui/{uid}/{label} 2>/dev/null; rm -f {plist}")
    start_job()
    cell["handed_back"] = {"up": wait_rift_up(), "pid": rift_pid()}
    wait_settled(ALL_DOCS)
    for name in ("S1", "stop", "after"):
        text = read_text(f"{out}/{cid}.{name}.ron")
        if text is not None:
            cell["files"][name] = summarize_layout_text(text)
    note(f"{cid}: " + " ".join(f"{k}={e.get('mode')}:{e.get('shape')}"
                               for k, e in sorted(cell["S2"]["shown"].items())))
    return cell


# ------------------------------------------------------------- phase: archive

def phase_archive(out):
    """A departed display's layout across a restart of rift while it is
    away. The archive itself (`DisplayArchive`) is in memory only; what the
    file keeps is the departed desktop's workspace. A monitor of the
    harness's own is attached, tiled on (traditional, skewed), and taken
    away and back twice: once with rift running throughout -- the control,
    which is the display record's own job (DC-01) -- and once with rift
    restarted while it is away."""
    import chaos
    rec = {"phase": "archive", "version": rift_version(), "config": max_age_secs(),
           "steps": []}
    watcher = MtimeWatcher()
    watcher.start()
    close_docs([n for n in ALL_DOCS if n not in ("1", "2", "3")])
    open_docs(["1", "2", "3"])
    main, _ = screens()
    rec["start"] = capture("start")
    before = [d.get("uuid") for d in displays()]
    chaos.EXTRA_MONITORS.clear()
    rec["attached"] = chaos.attach(PROBE_LABEL, **PROBE_SPEC)
    wait_rift_up(20)
    settle(3.0)
    mon = next((d for d in displays() if d.get("uuid") not in before), None)
    if not mon:
        rec["skipped"] = "rift never listed the monitor"
        return rec
    GUEST_STATE["probe_uuid"] = mon["uuid"]
    rec["monitor"] = {"size": (mon.get("frame") or {}).get("size")}

    def arrange():
        # The mode is checked and set again: set right after an attach it
        # can land before rift has the monitor's desktop (the baseline's
        # control cycle ran in bsp for that reason).
        for _ in range(3):
            build_tiled(["2", "3"], "traditional", mon["uuid"])
            d = next((d for d in displays() if d.get("uuid") == mon["uuid"]), {})
            if (q("layout", "--space-id", str(d.get("space"))) or {}).get("mode") == "traditional":
                break
            settle(2.0)
        skew("2", 3)
        got = mine().get("3")
        if got:
            focus(got[1])
            time.sleep(0.8)
        build_tiled(["1"], "bsp", main["uuid"])

    def away_and_back(label, restart):
        cyc = {"on_monitor": capture(f"{label}: tiled on the monitor")}
        chaos.detach(PROBE_LABEL)
        settle(4.0)
        cyc["away"] = capture(f"{label}: monitor away")
        if restart:
            watcher.mark("save --master")
            cyc["save_away"] = save_master()
            shutil.copy(LAYOUT, f"{out}/archive-away.ron")
            cyc["file_away"] = summarize_layout_text(read_text(LAYOUT))
            cyc["restart"] = restart_cell(out, "archive-restart", "sigterm", "young", watcher, ["1"])
            cyc["after_restart"] = capture(f"{label}: restarted with the monitor away")
        off = errlog_offset()
        chaos.attach(PROBE_LABEL, **PROBE_SPEC)
        wait_rift_up(20)
        settle(6.0)
        cyc["back"] = capture(f"{label}: monitor back")
        cyc["acts_back"] = trace_acts(f"{out}/{label}.trace", ACT_KINDS)
        cyc["log_back"] = persistence_log(errlog_since(off))
        return cyc

    arrange()
    rec["control"] = away_and_back("control", restart=False)
    arrange()
    rec["restarted"] = away_and_back("restarted", restart=True)
    # Home again before the monitor goes, so nothing is left on a desktop
    # macOS keeps for a display that is not there.
    for n in ("2", "3"):
        got = mine().get(n)
        if got:
            set_tiled(n, False)
            move_to_display(n, main["uuid"])
    chaos.detach(PROBE_LABEL)
    settle(4.0)
    GUEST_STATE.pop("probe_uuid", None)
    rec["end"] = capture("monitor gone again")
    watcher.stop.set()
    rec["mtime"] = {"changes": watcher.changes, "marks": watcher.marks}
    return rec


# ------------------------------------------------------------ phase: validate

def phase_cleanup(out):
    """Nothing but the cleanup every phase ends with: for a guest a run left
    untidy."""
    return {"phase": "cleanup", "version": rift_version(), "before": capture("before cleanup")}


def phase_validate(out):
    """`rift --validate` on every committed fixture: what "Master file is
    valid" says about each, the cheapest answer to "does yesterday's
    layout.ron still load". Runs no window manager and moves nothing."""
    rec = {"phase": "validate", "version": rift_version(), "validate": {}}
    for fname in sorted(os.listdir(FIXTURES)) if os.path.isdir(FIXTURES) else []:
        if fname.endswith(".ron"):
            rec["validate"][fname[:-4]] = validate_text(read_text(os.path.join(FIXTURES, fname)),
                                                        "fx-" + fname[:-4])
            v = rec["validate"][fname[:-4]]
            note(f"{fname}: {'valid' if v['valid'] else v['message'][:140]}")
    rec["validate"]["(missing file)"] = validate_text(None, "missing")
    return rec


# ------------------------------------------------------------- guest main

def guest_main(args):
    """One phase, or several in one locked run (`--guest a,b`): the VM is
    shared, and every run waits its turn for the lock, so phases that fit
    in ten minutes together go together. Each keeps its own record."""
    require_guest()
    tag = args.tag or time.strftime("%Y%m%d-%H%M%S")
    GUEST_STATE["tag"] = tag
    names = [n for n in args.guest.split(",") if n]
    unknown = [n for n in names if n not in PHASES]
    if unknown:
        print(f"unknown phase(s) {unknown}; known: {', '.join(PHASES)}")
        return 2
    if getattr(args, "upgrade_to", None):
        to = f"{GHOME}/rift-harness/builds/{args.upgrade_to}"
        if not (os.path.exists(to) and os.path.exists(to + "-cli")):
            print(f"{NAME}: --upgrade-to {args.upgrade_to}: no {to} and {to}-cli in the guest")
            return 2
        keep = f"/tmp/{PREFIX}upgrade-from"
        shutil.copy(RIFT_BIN, keep)
        shutil.copy(CLI, keep + "-cli")
        UPGRADE.update({"to": to, "from": keep, "from_version": rift_version(),
                        "to_version": sh(f"'{to}' --version")})
        print(f"{NAME}: upgrade run, {UPGRADE['from_version']} saves and "
              f"{UPGRADE['to_version']} starts from its file", flush=True)
    status = 0
    try:
        for name in names:
            status = max(status, run_guest_phase(name, tag))
    finally:
        if UPGRADE and rift_version() != UPGRADE["from_version"]:
            # A cell that died between its swap and its way back.
            stop_rift("sigterm")
            install_build(UPGRADE["from"])
            ensure_rift_running()
            print(f"{NAME}: put {rift_version()} back after the upgrade run", flush=True)
    return status


def dock_settings():
    """Where the Dock is and how big: it takes its strip out of one
    display's visible frame, and other harnesses legitimately move it."""
    out = {}
    for key, default in (("orientation", "bottom"), ("autohide", "0"), ("tilesize", "64")):
        rc, val, _ = run_cmd(f"defaults read com.apple.dock {key}")
        out[key] = val if rc == 0 and val else f"{default} (default)"
    return out


def geometry_context():
    """The display set and every display's visible frame, at one moment."""
    return {
        "displays": [{"id": d[0], "size": [d[1], d[2]], "origin": [d[3], d[4]], "main": d[5]}
                     for d in cg_displays()],
        "visible": [{"screen": d.get("screen_id"), "name": d.get("name"),
                     "frame": [round(v) for v in ((d.get("frame") or {}).get("origin", {}).get("x", 0),
                                                  (d.get("frame") or {}).get("origin", {}).get("y", 0),
                                                  (d.get("frame") or {}).get("size", {}).get("width", 0),
                                                  (d.get("frame") or {}).get("size", {}).get("height", 0))],
                     "desktops": len(space_ids_of(d))} for d in displays()],
        "dock": dock_settings(),
    }


def panics_since(offset):
    return [l.strip()[:300] for l in errlog_since(offset).splitlines() if "panicked" in l]


def run_guest_phase(name, tag):
    out = f"{OUT_ROOT}/{tag}/{name}"
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out, exist_ok=True)
    print(f"{NAME} {name}: {rift_version()} (guest), out {out}", flush=True)
    started = time.time()
    status = 0
    log_start = errlog_offset()
    context = geometry_context()
    note(f"displays {[(d['size'], d['origin']) for d in context['displays']]}, dock {context['dock']}")
    GUEST_STATE["start_modes"] = {d.get("uuid"): (d.get("space"), (q("layout", "--space-id", str(d.get("space"))) or {}).get("mode"))
                                  for d in displays() if d.get("space") is not None}
    try:
        rec = PHASES[name](out)
        if UPGRADE:
            rec["upgrade"] = {"from": UPGRADE["from_version"], "to": UPGRADE["to_version"]}
    except Exception as exc:          # keep the cleanup below no matter what
        import traceback
        traceback.print_exc()
        rec = {"phase": name, "crashed": repr(exc)}
        status = 1
    finally:
        rec_cleanup = guest_cleanup()
    rec["cleanup"] = rec_cleanup
    rec["context"] = context
    rec["context_end"] = geometry_context()
    # A rift that panicked mid-phase was measured dead for a while: the
    # phase is not to be trusted, whatever its cells say.
    rec["panics"] = panics_since(log_start)
    if rec["panics"]:
        note(f"rift PANICKED during {name}: {rec['panics'][0]}")
        status = max(status, 3)
    rec["seconds"] = round(time.time() - started, 1)
    with open(f"{out}/record.json", "w") as fh:
        json.dump(rec, fh, sort_keys=True, default=str)
    print(f"{NAME} {name}: done in {rec['seconds']}s -> {out}/record.json", flush=True)
    return status


def guest_cleanup():
    """What every phase leaves behind, whatever it did: the deployed rift
    running, the scripting addition loaded, the display mode it found, no
    monitor of its own attached, none of its windows open."""
    notes = {}
    try:
        import chaos
        chaos.EXTRA_MONITORS.setdefault(PROBE_LABEL, 0)
        chaos.detach(PROBE_LABEL, quiet=True)
    except Exception as exc:
        notes["detach"] = repr(exc)
    run_cmd(f"launchctl bootout gui/{os.getuid()}/{PROBE_LABEL} 2>/dev/null; rm -f /tmp/{PROBE_LABEL}.plist")
    mode = GUEST_STATE.get("main_mode")
    if mode:
        cur = next((d for d in cg_displays() if d[5]), None)
        if cur and (cur[1], cur[2]) != tuple(mode):
            notes["setmode"] = sh(f"{DTOOL} setmode {mode[0]} {mode[1]} {cur[0]}")
            time.sleep(3)
    notes["rift_running"] = ensure_rift_running()
    # The shown desktops back in the modes the phase found them in: a stack
    # left on the monitor's desktop would be the next harness's surprise.
    for uuid, (space, mode) in (GUEST_STATE.get("start_modes") or {}).items():
        d = next((d for d in displays() if d.get("uuid") == uuid), None)
        if not d or d.get("space") != space or not mode:
            continue
        now = (q("layout", "--space-id", str(space)) or {}).get("mode")
        if now != mode:
            x("display", "focus", "--uuid", uuid)
            time.sleep(0.8)
            notes.setdefault("modes_put_back", []).append(
                [desktop_label(displays(), space), now, mode, x("workspace", "set-layout", mode)])
            time.sleep(0.8)
    try:
        notes["closed_all"] = close_docs()
        notes["left_open"] = sorted(mine())
    except Exception as exc:
        notes["close"] = repr(exc)
    strays = [t for t in re.findall(r'"(' + PREFIX + r'\d+\.txt)"', sh(f"{GBIN}/wtool"))]
    if strays:
        # Open, but on no desktop rift lists: a desktop macOS keeps for a
        # monitor that is gone. Left alone, the next attach brings it back
        # into someone else's run. Quitting TextEdit is the only reach left.
        notes["strays"] = sorted(set(strays))
        run_cmd("killall TextEdit")
    # The file left behind is the running rift's own save of the cleaned-up
    # state, with no split ratio of the harness's in it (docs/vm-harness.md:
    # a saved ratio survives and fails other harnesses' geometry).
    for path in ("/tmp/prs-rift-restore.err", f"/tmp/{PROBE_LABEL}.out", f"/tmp/{PROBE_LABEL}.err"):
        try:
            os.remove(path)
        except OSError:
            pass
    shutil.rmtree("/tmp/prs-validate", ignore_errors=True)
    notes["final_save"] = save_master()
    notes["ratios_left"] = sorted(set(re.findall(r"ratio:([0-9.]+)", read_text(LAYOUT) or "")))
    notes["sa"] = sh(f"sudo -n {RIFT_BIN} sa load 2>&1 | tail -1", timeout=60)
    notes["version"] = rift_version()
    notes["file"] = file_state()
    return notes


GUEST_STATE = {}
PHASES = {"probe": phase_probe, "files": phase_files, "matrix-young": phase_matrix_young,
          "matrix-old": phase_matrix_old, "modes": phase_modes,
          "special-a": phase_special_a, "special-b": phase_special_b,
          "special-c": phase_special_c, "archive": phase_archive, "validate": phase_validate,
          "cleanup": phase_cleanup}
PHASE_ORDER = ["files", "matrix-young", "matrix-old", "modes", "special-a", "special-b",
               "special-c", "archive", "validate"]
# How the phases share locked runs: each group is one vm-exec run, kept under
# ten minutes of guest time (measured, see the README).
RUN_GROUPS = ["files,matrix-young", "matrix-old,special-b", "modes,archive",
              "special-a,special-c", "validate"]
# An upgrade run restarts, so it leaves out the two phases that do not; each
# cell's way back to the deployed build costs a restart more.
UPGRADE_GROUPS = ["matrix-young", "matrix-old,special-b", "modes,archive", "special-a,special-c"]
# The baseline was recorded in these groups, with `files,matrix-young,validate`
# run again last: once the fixtures existed, and with the marker that ends on
# the float (see `marker_composite`).


# ================================================================== host

REPO = os.path.abspath(os.path.join(HARNESS, "..", ".."))
VM_IP = os.environ.get("RIFT_VM_IP", "192.168.64.6")
VM_USER = os.environ.get("RIFT_VM_USER", "vm")
SSH_OPTS = ["-i", os.path.expanduser("~/.ssh/id_rift_vm"), "-o", "IdentitiesOnly=yes",
            "-o", "UserKnownHostsFile=" + os.path.expanduser("~/.ssh/known_hosts_rift_vm"),
            "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10"]


# ============================================================== judging
#
# The guest records raw captures; everything below turns them into verdicts
# on the host, so the judging can be refined without another VM run. A
# verdict compares what came back (S2) with what was there before the stop
# (S1) and, where a cell made a marker change, with the state before it (S0):
# "latest" means the save at the stop carried, "earlier" that the last
# autosave did.

TOL_WEIGHT = 0.02
TOL_FRAME = 6


def close_list(a, b, tol=TOL_WEIGHT):
    if a is None or b is None or len(a) != len(b):
        return False
    return all((x is None and y is None) or
               (x is not None and y is not None and abs(x - y) <= tol) for x, y in zip(a, b))


def frames_close(a, b, tol=TOL_FRAME):
    return bool(a) and bool(b) and len(a) == len(b) and all(abs(p - q) <= tol for p, q in zip(a, b))


def mine_tiled(entry):
    return sorted(n for n in (entry or {}).get("tiled", []) if n != "x")


def leaves(shape):
    return [t for t in re.split(r"[(),]", shape or "") if t and not re.match(r"^[a-z_/]+$", t)]


def pick(latest_ok, earlier_ok):
    if latest_ok and earlier_ok:
        return "kept"
    if latest_ok:
        return "latest"
    if earlier_ok:
        return "earlier"
    return "other"


def screen_verdict(key, S0, S1, S2):
    pre = (S1 or {}).get("shown", {}).get(key)
    post = (S2 or {}).get("shown", {}).get(key)
    early = (S0 or {}).get("shown", {}).get(key)
    if not pre or pre.get("absent"):
        return {"before": "absent"}
    if not post or post.get("absent"):
        return {"after": "absent"}
    v = {"mode": "kept" if post.get("mode") == pre.get("mode")
         else f"{pre.get('mode')}->{post.get('mode')}"}
    if post.get("shape") == pre.get("shape"):
        v["tree"] = "kept"
    elif mine_tiled(pre) and not mine_tiled(post):
        v["tree"] = "released"
    else:
        v["tree"] = "changed"
    if v["tree"] == "kept" and pre.get("weights"):
        v["weights"] = pick(close_list(post.get("weights"), pre.get("weights")),
                            bool(early) and close_list(post.get("weights"), early.get("weights")))
    if v["tree"] == "kept" and pre.get("selected") not in (None, "x"):
        v["selected"] = pick(post.get("selected") == pre.get("selected"),
                             bool(early) and post.get("selected") == early.get("selected"))
    return v


def windows_verdict(S1, S2, S0=None):
    pre, post = (S1 or {}).get("windows", {}), (S2 or {}).get("windows", {})
    early = (S0 or {}).get("windows", {})
    tiled = [n for n, w in pre.items() if w.get("tiled")]
    floats = [n for n, w in pre.items() if w.get("floating")]
    v = {
        "tiled": f"{sum(1 for n in tiled if post.get(n, {}).get('tiled') and post[n].get('desktop') == pre[n].get('desktop'))}/{len(tiled)}",
        "floats": f"{sum(1 for n in floats if post.get(n, {}).get('floating'))}/{len(floats)}",
        "float_frames": f"{sum(1 for n in floats if frames_close(post.get(n, {}).get('ws_frame'), pre[n].get('ws_frame')))}/{len(floats)}",
        "tiled_frames": f"{sum(1 for n in tiled if frames_close(post.get(n, {}).get('ws_frame'), pre[n].get('ws_frame')))}/{len(tiled)}",
    }
    if early:
        # Against the state before the marker change: what a kill -9 that
        # falls back on the autosave should match.
        v["tiled_frames_earlier"] = (f"{sum(1 for n in tiled if frames_close(post.get(n, {}).get('ws_frame'), early.get(n, {}).get('ws_frame')))}"
                                     f"/{len(tiled)}")
    gone = sorted(n for n in pre if n not in post)
    if gone:
        v["missing"] = gone
    return v


def log_verdict(lines):
    lines = lines or []
    loaded = [l for l in lines if "Loaded persisted layout for startup restore" in l]
    fields = log_fields(loaded[-1]) if loaded else {}
    return {
        "loaded": bool(loaded),
        "schema_version": fields.get("schema_version"),
        "stale": any("older than the restore window" in l for l in lines),
        "refused": any("Could not restore master file" in l for l in lines),
        "no_file": any("No saved layout yet" in l for l in lines),
        "ignored_after_discovery": sum(int(log_fields(l).get("windows_ignored", 0) or 0)
                                       for l in lines if "Ignored unmatched" in l),
        "autosave_failed": any("Could not autosave" in l for l in lines),
        "panicked": any("panicked" in l for l in lines),
    }


def my_workspaces(summary):
    return {ws["id"]: (ws.get("mode"), ws.get("digest"))
            for ws in (summary or {}).get("workspaces", [])
            if any((t or "").startswith(PREFIX) for t in ws.get("windows", []))}


def file_verdict(cell):
    f = cell.get("files", {})
    stop = f.get("stop")
    if not stop or "error" in stop:
        return "unreadable" if stop else "absent"
    mine = my_workspaces(stop)
    if "autosave" in f and mine == my_workspaces(f["autosave"]):
        return "autosave"
    if mine == my_workspaces(f.get("S1")):
        return "latest"
    if mine == my_workspaces(f.get("S0")):
        return "earlier"
    return "other"


def restart_verdict(cell, config):
    """The verdict of one restart cell, as flat comparable values."""
    v = {"log": log_verdict(cell.get("log")),
         "saved_at_stop": cell.get("saved_at_stop"),
         "file_at_stop": file_verdict(cell),
         "windows": windows_verdict(cell.get("S1"), cell.get("S2"), cell.get("S0"))}
    start = cell.get("file_at_start") or {}
    if start.get("age") is not None:
        v["started_with"] = "young file" if start["age"] < config.get("max_age_secs", 120) else "old file"
    for key in sorted(set((cell.get("S1") or {}).get("shown", {})) |
                      set((cell.get("S2") or {}).get("shown", {}))):
        v[key] = screen_verdict(key, cell.get("S0"), cell.get("S1"), cell.get("S2"))
    if not (cell.get("start") or {}).get("up", True):
        v["rift_came_back"] = False
    return v


def flatten(d, prefix=""):
    out = {}
    for k, val in (d or {}).items():
        path = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(val, dict):
            out.update(flatten(val, path))
        else:
            out[path] = val
    return out


def judge_special(cell, config):
    """Verdicts for the cells that are not a plain before-and-after."""
    cid = cell.get("id")
    if cell.get("skipped") or cell.get("crashed"):
        return {"skipped": cell.get("skipped") or cell.get("crashed")}
    v = {}
    if "S2" in cell:
        v.update(restart_verdict(cell, config))
    if cid == "per-size":
        a1 = cell.get("A1", {}).get("shown", {}).get("s1", {})
        b2 = cell.get("B2", {}).get("shown", {}).get("s1", {})

        def same(c, ref):
            got = (c or {}).get("shown", {}).get("s1", {})
            return ("same shape, " + ("same ratios" if close_list(got.get("weights"), ref.get("weights"))
                                      else "other ratios")) if got.get("shape") == ref.get("shape") \
                else "other shape"
        a2 = cell.get("A2", {}).get("shown", {}).get("s1", {})
        v["per_size"] = {
            "B_differs_from_A": not close_list(a1.get("weights"), b2.get("weights")),
            # LE-03 in one session: A again after B set its own ratios.
            "A_after_visiting_B": same(cell.get("A2"), a1),
            # The restart: each size as it was just before the restart.
            "A_kept_by_restart": same(cell.get("S2"), a2),
            "B_kept_by_restart": same(cell.get("B3"), b2),
            "A_at_end": same(cell.get("A3"), a2),
        }
        stop = (cell.get("files") or {}).get("stop") or {}
        ws = workspace_of_titles(stop, [f"{PREFIX}{n}.txt" for n in MODE_DOCS])
        v["per_size"]["sizes_in_file"] = len((ws or {}).get("sizes") or [])
    elif cid == "never-shown":
        target = None
        on_it = cell.get("on_it", {}).get("shown", {}).get("s1", {})
        for ws in (cell.get("file_after_tick") or {}).get("workspaces", []):
            if ws.get("space") == on_it.get("space"):
                target = ws
        v["never_shown"] = {
            "before": f"{on_it.get('mode')}:{on_it.get('shape')}",
            "file_after_a_restart_and_a_tick": (f"{target.get('mode')}:{','.join(target.get('windows'))}"
                                               if target else "pruned"),
            "first_restart": log_verdict((cell.get("first") or {}).get("log")),
            "second_restart": log_verdict((cell.get("second") or {}).get("log")),
            "shown_again": cell.get("shown_again"),
        }
        after = cell.get("on_it_after", {}).get("shown", {}).get("s1", {})
        v["never_shown"]["after_two_restarts"] = f"{after.get('mode')}:{after.get('shape')}"
    elif cid == "ghost-relaunch":
        post = cell.get("S2", {}).get("shown", {}).get("s1", {})
        pre = cell.get("S1", {}).get("shown", {}).get("s1", {})
        kept = [n for n in leaves(pre.get("shape")) if n != "4"]
        v["ghost"] = {
            "relaunched": (cell.get("while_down") or {}).get("relaunched"),
            "tiled_after": mine_tiled(post),
            "empty_slot": "_" in leaves(post.get("shape")) or "_" == post.get("shape"),
            "order_kept": leaves(post.get("shape")) == kept,
            "shape_after": post.get("shape"),
        }
    elif cid == "orphan-layout":
        after = cell.get("after_tick") or {}
        v["orphan"] = {"autosave_ran": cell.get("tick") is not None,
                       "file_after_tick": "error" if "error" in after else "valid-looking",
                       "autosave_failed_after": log_verdict(cell.get("log_after_tick"))["autosave_failed"]}
    elif cid == "renamed-space":
        after = cell.get("after_tick") or {}
        real, fake = (cell.get("renamed") or [None, None])
        v["renamed"] = {"save_after_start": "ok" if cell.get("tick") is not None else
                        abstract_message(cell.get("save_reply", ""))[:120],
                        "file_lists_live_desktop": real in after.get("spaces", []),
                        "file_lists_old_id": fake in after.get("spaces", []),
                        "autosave_failed_after": log_verdict(cell.get("log_after_tick"))["autosave_failed"]}
    elif cid == "yesterday":
        exp = cell.get("expect") or {}
        got = cell.get("S2", {})
        res = {}
        for key, e in (exp.get("shown") or {}).items():
            g = got.get("shown", {}).get(key, {})
            res[key] = ("restored" if g.get("mode") == e.get("mode") and g.get("shape") == e.get("shape")
                        and close_list(g.get("weights"), e.get("weights")) else
                        f"got {g.get('mode')}:{g.get('shape')} want {e.get('mode')}:{e.get('shape')}")
        res["floats"] = sorted(n for n, w in got.get("windows", {}).items() if w.get("floating")) == \
            sorted(exp.get("floating") or [])
        v["yesterday"] = res
    elif cid == "toggle-parked":
        before = cell.get("before_toggle", {}).get("shown", {}).get("s1", {})
        back = cell.get("toggled_back", {}).get("shown", {}).get("s1", {})
        v["parked"] = ("the parked tree came back" if back.get("shape") == before.get("shape")
                       and close_list(back.get("weights"), before.get("weights"))
                       else f"rebuilt: {back.get('shape')} {back.get('weights')}")
    elif cid == "mode-floating":
        v["floating_mode"] = {"setup": [step[0] for step in cell.get("setup", [])],
                              "workspaces_after": cell.get("workspaces_after"),
                              "workspaces_final": cell.get("workspaces_final")}
    return v


def judge_load(cells):
    out = {}
    targets = {"path-workspace": "s1", "path-space": "s2", "master-workspace": "s1",
               "master-space": "s2", "missing-path": "s1", "path-cross": "s2"}
    for name, c in (cells or {}).items():
        target = targets.get(name, "s1")
        ref = c.get("ref", {}).get("shown", {}).get(target, {})
        chg = c.get("changed", {}).get("shown", {}).get(target, {})
        aft = c.get("after", {}).get("shown", {}).get(target, {})
        changed = not (close_list(chg.get("weights"), ref.get("weights")) and
                       chg.get("selected") == ref.get("selected"))
        restored = (aft.get("shape") == ref.get("shape") and aft.get("mode") == ref.get("mode") and
                    close_list(aft.get("weights"), ref.get("weights")) and
                    aft.get("selected") == ref.get("selected"))
        done = [l for l in c.get("log") or [] if "Persisted layout restore completed" in l]
        fields = log_fields(done[-1]) if done else {}
        moved = sorted(n for n, w in c.get("after", {}).get("windows", {}).items()
                       if c.get("ref", {}).get("windows", {}).get(n, {}).get("desktop") not in (None, w.get("desktop")))
        out[name] = {"reply": abstract_message(c.get("reply", ""))[:200],
                     "restore_log": ({k: fields.get(k) for k in ("workspaces_replaced", "windows_matched",
                                                                  "windows_unmatched")} if done else
                                     abstract_message((c.get("log") or ["(nothing logged)"])[-1])[:160]),
                     "windows_that_changed_desktop": moved,
                     "change_took": changed,
                     "result": "restored" if restored else
                     ("unchanged" if aft.get("shape") == chg.get("shape") and
                      close_list(aft.get("weights"), chg.get("weights")) else
                      f"other: {aft.get('mode')}:{aft.get('shape')}")}
    return out


def heartbeats(files):
    """The autosave heartbeats of the files phase: mtime changes nobody in
    the harness caused. Recomputed here rather than trusted from the guest,
    because the master-load cells' own reference saves were not marked in
    the first recordings that made them."""
    caused = [t for t, _ in (files.get("mtime") or {}).get("marks", [])]
    for c in (files.get("load") or {}).values():
        if "--master" in (c.get("args") or []):
            t = (c.get("ref") or {}).get("t")
            if t:
                caused.append(t + 1.0)
    out = []
    for seen, mtime, _ in (files.get("mtime") or {}).get("changes", []):
        if any(-3.0 < seen - t < 4.0 for t in caused):
            continue
        out.append(round(mtime, 2))
    return out or (files.get("ticks") or [])


def tick_intervals(ticks):
    return [round(b - a, 1) for a, b in zip(ticks, ticks[1:])]


def judge(raw):
    """{phase: record} -> results: every verdict, the loader's answers, the
    autosave cadence and the displays, in one comparable document."""
    results = {"cells": {}, "validate": {}, "load": {}, "meta": {}}
    files = raw.get("files") or {}
    config = files.get("config") or next((r.get("config") for r in raw.values() if r.get("config")), {})
    context = next((r.get("context") for r in raw.values() if r.get("context")), {}) or {}
    results["meta"] = {"version": next((r.get("version") for r in raw.values() if r.get("version")), None),
                       "upgrade": next((r.get("upgrade") for r in raw.values() if r.get("upgrade")), None),
                       "config": config,
                       # The display set is what a comparison refuses on; the
                       # visible frames and the Dock are context, because
                       # every frame verdict here is taken within one cell.
                       "displays": sorted(f"{d['size'][0]}x{d['size'][1]}" for d in context.get("displays", [])),
                       "geometry": {"visible": sorted(f"{v['name']} {v['frame']}" for v in context.get("visible", [])),
                                    "dock": context.get("dock")},
                       "phases": {k: {"seconds": v.get("seconds"), "crashed": v.get("crashed"),
                                      "panics": len(v.get("panics") or []),
                                      "failed_run": v.get("_failed_run"),
                                      "context_changed": bool(v.get("context") and v.get("context_end") and
                                                              v["context"]["displays"] != v["context_end"]["displays"])}
                                  for k, v in raw.items()}}
    results["failed_phases"] = sorted(k for k, v in results["meta"]["phases"].items()
                                      if v["crashed"] or v["panics"] or v["failed_run"])
    for phase, rec in raw.items():
        for cell in rec.get("cells", []) or []:
            cid = cell.get("id")
            if cid in ("per-size", "never-shown", "ghost-relaunch", "orphan-layout", "renamed-space",
                       "yesterday", "toggle-parked", "mode-floating"):
                results["cells"][cid] = judge_special(cell, config)
            elif "S2" in cell:
                results["cells"][cid] = restart_verdict(cell, config)
            else:
                results["cells"][cid] = {"skipped": cell.get("skipped") or "no capture"}
    if files:
        loads = files.get("load") or {}
        if loads and not any("log" in c for c in loads.values()):
            # Recorded before each load kept its own log lines: hand the
            # phase's restore lines out in the order the loads ran.
            done = [l for l in files.get("log") or [] if "Persisted layout restore completed" in l
                    or "Could not restore saved layout" in l]
            for name in ("path-workspace", "path-space", "master-workspace", "master-space",
                         "missing-path", "path-cross"):
                if name in loads:
                    loads[name]["log"] = [] if name == "missing-path" or not done else [done.pop(0)]
        results["load"] = judge_load(loads)
        for name, val in (files.get("validate") or {}).items():
            if val.get("skipped"):
                results["validate"][name] = {"skipped": val["skipped"]}
                continue
            results["validate"][name] = {"valid": val.get("valid"),
                                         "message": abstract_message(val.get("message"))}
        ticks = heartbeats(files)
        results["autosave"] = {"intervals": tick_intervals(ticks),
                               "failed": log_verdict(files.get("log"))["autosave_failed"],
                               "never_shown": files.get("never_shown")}
        results["save"] = {"bad_path": abstract_message(files.get("save_bad_path", ""))[:200],
                           "master": abstract_message(files.get("save_master", ""))[:200]}
    for name, val in ((raw.get("validate") or {}).get("validate") or {}).items():
        results["validate"][f"fixtures/{name}"] = {"valid": val.get("valid"),
                                                   "message": abstract_message(val.get("message"))}
    arch = raw.get("archive")
    if arch:
        results["archive"] = judge_archive(arch)
    return results


def judge_archive(rec):
    """The monitor's desktop after each away-and-back: the control (rift up
    throughout) and the one with a restart while the monitor was away."""
    if rec.get("skipped") or rec.get("crashed"):
        return {"skipped": rec.get("skipped") or rec.get("crashed")}

    def monitor_entry(cap):
        uuid = None
        for e in (cap or {}).get("shown", {}).values():
            if "2" in mine_tiled(e) or "3" in mine_tiled(e):
                uuid = e.get("uuid")
        return uuid

    def cycle(cyc):
        if not cyc:
            return {"recorded": False}
        on_cap = cyc.get("on_monitor") or {}
        uuid = monitor_entry(on_cap)
        on = next((e for e in on_cap.get("shown", {}).values() if e.get("uuid") == uuid), {})
        back = next((e for e in (cyc.get("back") or {}).get("shown", {}).values()
                     if uuid and e.get("uuid") == uuid), {})
        away = (cyc.get("away") or {}).get("windows", {})
        acts = (cyc.get("acts_back") or {}).get("details", [])
        old_desktop = {n: away.get(n, {}).get("desktop") for n in ("2", "3")}
        left_behind = []
        for lab, wss in ((cyc.get("back") or {}).get("workspaces") or {}).items():
            if lab in old_desktop.values() and lab.startswith("d1"):
                left_behind.append(f"{lab} ({wss[0].get('mode') if wss else '?'}, "
                                   f"{sum(len(w.get('mine') or []) for w in wss)} of the windows)")
        out = {
            "before": f"{on.get('mode')}:{on.get('shape')}",
            "windows_while_away": old_desktop,
            "after_replug": ("restored" if back.get("shape") == on.get("shape") and
                             back.get("mode") == on.get("mode") and
                             close_list(back.get("weights"), on.get("weights")) else
                             f"{back.get('mode')}:{back.get('shape')} {back.get('weights')}" if back
                             else "monitor desktop absent"),
            "departed_desktop_after_replug": left_behind or ["gone or back on the monitor"],
            "record_acts": sorted({f"{a[1]}:{json.dumps(a[2], sort_keys=True)[:80]}" for a in acts
                                   if a[1].startswith("record") or a[1] == "pass_done"}),
        }
        if "file_away" in cyc:
            ws = workspace_of_titles(cyc["file_away"], [f"{PREFIX}2.txt", f"{PREFIX}3.txt"])
            out["file_while_away"] = (f"{ws.get('mode')}:{','.join(ws.get('windows'))}" if ws
                                      else "not in file")
            listed = (cyc.get("after_restart") or {}).get("windows", {})
            out["windows_listed_after_restart"] = sorted(n for n in ("2", "3") if n in listed)
            out["restart"] = log_verdict((cyc.get("restart") or {}).get("log"))
        return out

    return {"control": cycle(rec.get("control")), "restarted": cycle(rec.get("restarted")),
            "desktops": [[d.get("role"), d.get("desktops")] for d in (rec.get("start") or {}).get("displays", [])] +
                        ["->"] + [[d.get("role"), d.get("desktops")] for d in (rec.get("end") or {}).get("displays", [])]}


# ========================================================== expectations
#
# What the catalogue guarantees, per cell: these fail the baseline itself,
# because a harness that only prints what it guards is not guarding it. A
# verdict with no entry here is characterised -- recorded, compared across
# builds, reported as a change to review -- but not judged.

GRACEFUL = ("sigterm", "save_and_exit", "kickstart")
FULL_RESTORE = {"s1.mode": "kept", "s1.tree": "kept", "s2.mode": "kept", "s2.tree": "kept",
                "windows.tiled": "7/7", "windows.floats": "1/1", "log.loaded": True,
                "log.stale": False, "log.refused": False}


def expectations():
    e = {}
    for kind in GRACEFUL:
        e[f"{kind}-young"] = dict(FULL_RESTORE, **{
            "saved_at_stop": True, "file_at_stop": "latest", "s1.weights": "latest",
            "s2.selected": "latest", "windows.tiled_frames": "7/7", "windows.float_frames": "1/1"},
            _ref="PE-01")
    e["sigkill-young"] = dict(FULL_RESTORE, **{
        "saved_at_stop": False, "file_at_stop": "autosave", "s1.weights": "earlier",
        "s2.selected": "earlier", "windows.tiled_frames_earlier": "7/7"},
        _ref="PE-01 (the last autosave carries)")
    for kind in ("sigterm", "save_and_exit", "sigkill"):
        e[f"{kind}-old"] = {"log.loaded": True, "log.stale": True, "s1.mode": "kept",
                            "s2.mode": "kept", "s1.tree": "released", "s2.tree": "released",
                            "windows.tiled": "0/7", "_ref": "PE-05"}
    # The save at the kick rewrites the file: an old file cannot reach a
    # kickstart -k start.
    e["kickstart-old"] = dict(FULL_RESTORE, **{"saved_at_stop": True, "started_with": "young file",
                                               "_ref": "PE-01 (kickstart -k is a graceful stop)"})
    for mode in ("bsp", "traditional", "stack", "master_stack", "scrolling"):
        e[f"mode-{mode}"] = {"log.loaded": True, "s1.mode": "kept", "s1.tree": "kept",
                             "_ref": "PE-01 per layout mode"}
    e["mode-bsp"]["s1.weights"] = "kept"
    e["mode-traditional"]["s1.weights"] = "kept"
    e["traditional-stack"] = {"log.loaded": True, "s1.mode": "kept", "s1.tree": "kept",
                              "_ref": "PE-01 (a stack inside a tree)"}
    for v in ("2", "legacy-tags"):
        e[f"restart-schema-{v}"] = dict(FULL_RESTORE, _ref="PE-08 / the loader's migrations")
    e["restart-schema-2"]["log.schema_version"] = "2"
    e["restart-schema-legacy-tags"]["log.schema_version"] = "0"
    e["restart-schema-2-old"] = {"log.loaded": True, "log.stale": True, "s2.mode": "kept",
                                 "log.schema_version": "2", "_ref": "PE-05 + PE-08"}
    e["orphan-layout"] = {"log.refused": True, "orphan.autosave_ran": True,
                          "orphan.file_after_tick": "valid-looking",
                          "orphan.autosave_failed_after": False, "_ref": "PE-03"}
    e["renamed-space"] = {"log.loaded": True, "s1.tree": "kept", "renamed.save_after_start": "ok",
                          "renamed.file_lists_live_desktop": True,
                          "renamed.autosave_failed_after": False, "_ref": "PE-03 (remap path)"}
    e["ghost-relaunch"] = {"ghost.relaunched": True, "ghost.tiled_after": ["1", "2", "3"],
                           "ghost.empty_slot": False, "ghost.order_kept": True,
                           "_ref": "PE-07 + matching across an app relaunch"}
    e["never-shown"] = {"never_shown.after_two_restarts": None, "_ref": "PE-02"}
    e["per-size"] = {"per_size.B_differs_from_A": True,
                     "per_size.A_kept_by_restart": "same shape, same ratios",
                     "per_size.B_kept_by_restart": "same shape, same ratios",
                     "_ref": "PE-01 for per-size trees (LE-03's own claim is characterised)"}
    e["restore-flag-old"] = dict(FULL_RESTORE, **{"started_with": "old file",
                                                   "_ref": "PE-01 (--restore ignores the age)"})
    e["yesterday"] = {"yesterday.s1": "restored", "yesterday.s2": "restored",
                      "yesterday.floats": True, "_ref": "PE-01 from a recorded file"}
    return e


VALID_FIXTURES = ("schema-3", "schema-2", "schema-1", "schema-0", "schema-0-legacy-tags",
                  "renamed-space")
INVALID_FIXTURES = ("schema-4-future", "orphan-layout", "truncated", "empty", "not-ron")


def check_expectations(results, table=None):
    """[(cell, path, wanted, got, ref)] for every guarantee not met."""
    table = expectations() if table is None else table
    misses = []
    for cid, wants in table.items():
        got = flatten(results.get("cells", {}).get(cid))
        if not got:
            misses.append((cid, "(cell)", "recorded", "missing", wants.get("_ref")))
            continue
        if "skipped" in got:
            if got["skipped"] != NOT_FORK_SCHEMA:
                misses.append((cid, "(cell)", "recorded", f"skipped: {got['skipped']}",
                               wants.get("_ref")))
            continue
        for path, want in wants.items():
            if path.startswith("_"):
                continue
            if cid == "never-shown" and path == "never_shown.after_two_restarts":
                before = got.get("never_shown.before")
                if got.get(path) != before:
                    misses.append((cid, path, before, got.get(path), wants.get("_ref")))
                continue
            if got.get(path) != want:
                misses.append((cid, path, want, got.get(path), wants.get("_ref")))
    for name, val in results.get("validate", {}).items():
        base = name.split("/", 1)[-1]
        if val.get("skipped"):
            continue
        if (base in VALID_FIXTURES or base.startswith("state-")) and val.get("valid") is not True:
            misses.append((name, "valid", True, val.get("message"), "the loader's migrations"))
        if base in INVALID_FIXTURES and val.get("valid") is not False:
            misses.append((name, "valid", False, val.get("valid"), "the loader's validation"))
    au = results.get("autosave") or {}
    if au:
        cadence = (config_of(results).get("autosave_secs") or 60)
        if not au.get("intervals") or any(abs(i - cadence) > 5 for i in au["intervals"]):
            misses.append(("autosave", "intervals", f"~{cadence}s", au.get("intervals"), "PE-01"))
        if au.get("failed"):
            misses.append(("autosave", "failed", False, True, "PE-03/PE-04"))
    for name in ("path-workspace", "path-space", "master-workspace", "master-space"):
        got = (results.get("load") or {}).get(name)
        if got and got.get("change_took") and got.get("result") != "restored":
            misses.append((f"load {name}", "result", "restored", got.get("result"), "load-layout"))
    return misses


def config_of(results):
    return (results.get("meta") or {}).get("config") or {}


# ================================================================ format

def recorded_files(directory):
    """{name: path} of every layout file a recording holds that this build
    wrote itself (master saves, `save-layout` outputs, files at a stop) --
    not the older-schema files derived from them."""
    out = {}
    for root, _, names in os.walk(directory):
        if os.sep + "derived" in root:
            continue
        for n in names:
            if n.endswith(".ron") and not n.endswith(".written.ron"):
                rel = os.path.relpath(os.path.join(root, n), directory)
                out[rel[:-4]] = os.path.join(root, n)
    return out


def format_of(directory):
    """The format of every file the build wrote: each file's description is
    stored once per distinct shape, and the files name their shape."""
    shapes, per_file, errors = {}, {}, {}
    union = {}
    for name, path in sorted(recorded_files(directory).items()):
        with open(path) as fh:
            text = fh.read()
        try:
            desc = describe_format(ron_parse(text))
        except RonError as exc:
            errors[name] = str(exc)
            continue
        data = format_to_json(desc)
        key = hashlib.sha1(json.dumps(data, sort_keys=True).encode()).hexdigest()[:12]
        shapes.setdefault(key, data)
        per_file[name] = key
        union = merge_formats(union, desc)
    return {"written": format_to_json(union), "shapes": shapes, "per_file": per_file,
            "unparseable": errors}


def format_findings(base_fmt, new_fmt):
    """What moved in the format, judged only on files both runs wrote, each
    distinct change once with the files that show it."""
    findings = []
    common = sorted(set(base_fmt.get("per_file", {})) & set(new_fmt.get("per_file", {})))
    old_union, new_union = {}, {}
    for name in common:
        old_union = merge_formats(old_union, format_from_json(base_fmt["shapes"][base_fmt["per_file"][name]]))
        new_union = merge_formats(new_union, format_from_json(new_fmt["shapes"][new_fmt["per_file"][name]]))
    added, removed, changed = diff_formats(old_union, new_union)
    if removed:
        findings.append((REVIEW, "format: paths gone", "; ".join(collapse_paths(removed)[:40])))
    if added:
        findings.append((REVIEW, "format: paths new", "; ".join(collapse_paths(added)[:40])))
    for path, gone, came in changed[:60]:
        findings.append((REVIEW, f"format: {path}", f"lost {gone}, gained {came}"))
    pairs = {}
    for name in common:
        pair = (base_fmt["per_file"][name], new_fmt["per_file"][name])
        if pair[0] != pair[1]:
            pairs.setdefault(pair, []).append(name)
    if pairs:
        findings.append((REVIEW, "format: files written differently",
                         f"{sum(len(v) for v in pairs.values())} of {len(common)} files, "
                         f"{len(pairs)} distinct change(s); e.g. " +
                         ", ".join(sorted(v)[0] for v in pairs.values())[:300]))
    if base_fmt.get("written") and not common:
        findings.append((REVIEW, "format", "no file in common to compare"))
    return findings


def format_text(desc):
    """The format as lines a person can read, one path per line."""
    return "\n".join(f"{path}  :  {' | '.join(sorted(kinds))}" for path, kinds in sorted(desc.items())) + "\n"


# ============================================================== findings

REGRESSION, REVIEW = "REGRESSION", "REVIEW"


def compare(base, new, base_format=None, new_format=None):
    """Findings, each (severity, what, detail), between two results."""
    findings = []
    bm, nm = base.get("meta", {}), new.get("meta", {})
    if bm.get("displays") != nm.get("displays"):
        return None, f"display sets differ: {bm.get('displays')} vs {nm.get('displays')}"
    if new.get("failed_phases"):
        return None, (f"failed run(s): {', '.join(new['failed_phases'])} (rift crashed, panicked or "
                      "was found dead by vm-exec); re-run them")
    if bm.get("geometry") != nm.get("geometry"):
        findings.append((REVIEW, "geometry context differs",
                         f"was {bm.get('geometry')}, now {nm.get('geometry')}; frame verdicts are "
                         "taken within each cell, so they still compare"))
    table = expectations()
    for cid in sorted(set(base.get("cells", {})) | set(new.get("cells", {}))):
        b, n = flatten(base["cells"].get(cid)), flatten(new.get("cells", {}).get(cid))
        if not n:
            findings.append((REVIEW, f"cell {cid}", "not recorded by this build"))
            continue
        if not b:
            findings.append((REVIEW, f"cell {cid}", "new cell, no baseline"))
            continue
        if n.get("skipped") == NOT_FORK_SCHEMA:
            findings.append((REVIEW, f"cell {cid}", f"not compared: {NOT_FORK_SCHEMA}"))
            continue
        wants = table.get(cid, {})
        for path in sorted(set(b) | set(n)):
            if b.get(path) == n.get(path):
                continue
            want = wants.get(path)
            if path in wants and b.get(path) == want and n.get(path) != want:
                sev = REGRESSION
            else:
                sev = REVIEW
            findings.append((sev, f"cell {cid}: {path}",
                             f"was {b.get(path)!r}, now {n.get(path)!r}"
                             + (f" (guarantee: {want!r}, {wants.get('_ref')})" if path in wants else "")))
    for name in sorted(set(base.get("validate", {})) | set(new.get("validate", {}))):
        b, n = base.get("validate", {}).get(name), new.get("validate", {}).get(name)
        if not b or not n:
            if b and not n:
                findings.append((REVIEW, f"fixture {name}", "not validated by this run"))
            continue
        if b.get("skipped") or n.get("skipped"):
            if b.get("skipped") != n.get("skipped"):
                findings.append((REVIEW, f"fixture {name}",
                                 f"not compared: {n.get('skipped') or b.get('skipped')}"))
            continue
        if b.get("valid") and not n.get("valid"):
            findings.append((REGRESSION, f"fixture {name} no longer loads",
                             f"rift --validate: {n.get('message')}. No migration reads this file; "
                             "a layout.ron written by the pre-merge build is lost at the first "
                             "start (rift starts with a fresh layout)"))
        elif not b.get("valid") and n.get("valid"):
            findings.append((REVIEW, f"fixture {name} now loads", f"was refused: {b.get('message')}"))
        elif b.get("message") != n.get("message"):
            findings.append((REVIEW, f"fixture {name}: message",
                             f"was {b.get('message')!r}, now {n.get('message')!r}"))
    for section in ("load", "autosave", "save", "archive"):
        b, n = flatten(base.get(section)), flatten(new.get(section))
        for path in sorted(set(b) | set(n)):
            if b.get(path) != n.get(path):
                if section == "autosave" and path == "intervals":
                    continue
                findings.append((REVIEW, f"{section}: {path}", f"was {b.get(path)!r}, now {n.get(path)!r}"))
    if base_format and new_format:
        findings.extend(format_findings(base_format, new_format))
    for miss in check_expectations(new):
        if miss not in check_expectations(base):
            findings.append((REGRESSION, f"guarantee {miss[0]}: {miss[1]}",
                             f"wanted {miss[2]!r}, got {miss[3]!r} ({miss[4]})"))
    # De-duplicate: a guarantee failure is usually also a changed cell path.
    seen, out = set(), []
    for f in findings:
        if (f[0], f[1]) not in seen:
            seen.add((f[0], f[1]))
            out.append(f)
    return out, None


def print_findings(findings):
    if not findings:
        print("no differences")
        return
    for sev, what, detail in sorted(findings, key=lambda f: (f[0] != REGRESSION, f[1])):
        print(f"{sev:10s} {what}\n           {detail}")


# ================================================================== host

def host_guard():
    if getpass.getuser() == "vm":
        sys.exit(f"{NAME}: this is the guest; the host commands drive it from outside")


def vm_phase(phase, tag, dest, extra=()):
    """One phase in the guest, through vm-exec and its lock, then its
    recording pulled back into dest/<phase>. Returns (status, record)."""
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env.setdefault("HX_TIMEOUT", "900")
    # The live script, not a copy: it is replaced atomically now (a running
    # bash keeps the file it opened), and a copy would carry a stale reading
    # of the queue's schedule -- one taken an hour earlier deleted the whole
    # reservation list where the current script pops one entry.
    cmd = [os.path.join(REPO, "scripts", "vm-exec"), "--push", os.path.relpath(HARNESS, REPO),
           os.path.relpath(os.path.join(HARNESS, "run.py"), REPO), "--guest", phase, "--tag", tag] + list(extra)
    print(f"== {phase}: HX_LOCK_WAIT={env['HX_LOCK_WAIT']} {' '.join(cmd)}", flush=True)
    proc = subprocess.Popen(cmd, env=env, cwd=REPO, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    warnings = []
    for line in proc.stdout:
        print(line, end="", flush=True)
        if "rift is NOT running after this run" in line or "rift was NOT running" in line \
                or "PANICKED" in line:
            warnings.append(line.strip())
    status = proc.wait()
    os.makedirs(dest, exist_ok=True)
    record = {}
    for one in phase.split(","):
        # A re-run replaces the phase's recording whole, its failure marker
        # included.
        shutil.rmtree(os.path.join(dest, one), ignore_errors=True)
        src = f"{VM_USER}@{VM_IP}:rift-harness/hx-out/{NAME}/{tag}/{one}/"
        subprocess.call(["rsync", "-az", "--exclude", "*.trace", "-e", "ssh " + " ".join(SSH_OPTS), src,
                         os.path.join(dest, one) + "/"])
        path = os.path.join(dest, one, "record.json")
        if os.path.exists(path):
            with open(path) as fh:
                record[one] = json.load(fh)
        if warnings and os.path.isdir(os.path.join(dest, one)):
            # vm-exec found rift dead after the run (or before it): the run
            # measured a guest with no window manager for some of its time.
            with open(os.path.join(dest, one, "FAILED-RUN.txt"), "w") as fh:
                fh.write("\n".join(warnings) + "\n")
    if any("after this run" in w or "PANICKED" in w for w in warnings):
        status = status or 3
    return status, (record or None)


def load_raw(directory):
    raw = {}
    for phase in os.listdir(directory) if os.path.isdir(directory) else []:
        path = os.path.join(directory, phase, "record.json")
        if os.path.exists(path):
            with open(path) as fh:
                raw[phase] = json.load(fh)
            failed = os.path.join(directory, phase, "FAILED-RUN.txt")
            if os.path.exists(failed):
                with open(failed) as fh:
                    raw[phase]["_failed_run"] = fh.read().strip()
    return raw


def version_dir(version):
    return (version or "unknown").replace("rift ", "").strip()


def newest_baseline():
    if not os.path.isdir(BASELINE):
        return None
    dirs = [os.path.join(BASELINE, d) for d in os.listdir(BASELINE)
            if os.path.exists(os.path.join(BASELINE, d, "results.json"))]
    return max(dirs, key=lambda d: os.path.getmtime(os.path.join(d, "results.json"))) if dirs else None


def record_run(dest, groups, tag, extra=()):
    """Run each group of phases (one locked run each) into dest/raw, then
    judge the lot. Returns (results, format)."""
    raw_dir = os.path.join(dest, "raw")
    for group in groups:
        status, record = vm_phase(group, tag, raw_dir, extra)
        missing = [p for p in group.split(",") if not record or p not in record]
        if missing:
            print(f"  {', '.join(missing)}: no recording came back (vm-exec exit {status})")
    return summarize_dir(dest)


def summarize_dir(dest):
    raw = load_raw(os.path.join(dest, "raw"))
    results = judge(raw)
    fmt = format_of(os.path.join(dest, "raw"))
    with open(os.path.join(dest, "results.json"), "w") as fh:
        json.dump(results, fh, indent=1, sort_keys=True)
    with open(os.path.join(dest, "format.json"), "w") as fh:
        json.dump(fmt, fh, indent=1, sort_keys=True)
    with open(os.path.join(dest, "format.txt"), "w") as fh:
        fh.write(format_text(format_from_json(fmt["written"])))
    return results, fmt


def report_expectations(results):
    misses = check_expectations(results)
    for cid, path, want, got, ref in misses:
        print(f"FAIL       {cid}: {path}\n           wanted {want!r}, got {got!r} ({ref})")
    return misses


def make_fixtures(directory):
    """Copy the files a recording made into fixtures/ under stable names."""
    raw = os.path.join(directory, "raw") if os.path.isdir(os.path.join(directory, "raw")) else directory
    os.makedirs(FIXTURES, exist_ok=True)
    picks = {
        "files/state-composite.ron": "state-composite.ron",
        "files/state-mode-traditional.ron": "state-mode-traditional.ron",
        "files/state-mode-stack.ron": "state-mode-stack.ron",
        "files/state-mode-master_stack.ron": "state-mode-master_stack.ron",
        "files/state-mode-scrolling.ron": "state-mode-scrolling.ron",
        "special-a/per-size.stop.ron": "state-per-size.ron",
        "special-a/never-shown.tick.ron": "state-never-shown.ron",
        "special-a/ghost-relaunch.stop.ron": "state-ghost.ron",
        "archive/archive-away.ron": "state-archive-away.ron",
        "modes/mode-floating.stop.ron": "state-mode-floating.ron",
        "modes/traditional-stack.stop.ron": "state-traditional-stack.ron",
    }
    for name in ("schema-3", "schema-2", "schema-1", "schema-0", "schema-0-legacy-tags",
                 "schema-4-future", "orphan-layout", "renamed-space", "truncated", "not-ron", "empty"):
        picks[f"files/derived/{name}.ron"] = f"{name}.ron"
    copied = []
    for src, dst in sorted(picks.items()):
        path = os.path.join(raw, src)
        if os.path.exists(path):
            shutil.copy(path, os.path.join(FIXTURES, dst))
            copied.append(dst)
    files = load_raw(raw).get("files") or {}
    if files.get("composite"):
        with open(os.path.join(FIXTURES, "state-composite.expect.json"), "w") as fh:
            json.dump(expectation_of(files["composite"]), fh, indent=1, sort_keys=True)
        copied.append("state-composite.expect.json")
    return copied


def selftest():
    """Every comparison and guarantee fails when it should, on copies of the
    newest baseline with one fault each. Needs no VM."""
    base_dir = newest_baseline()
    if not base_dir:
        print("selftest: no baseline to work from; record one with --baseline")
        return 2
    with open(os.path.join(base_dir, "results.json")) as fh:
        base = json.load(fh)
    with open(os.path.join(base_dir, "format.json")) as fh:
        fmt = json.load(fh)
    print(f"selftest against {os.path.relpath(base_dir, HARNESS)}")
    failures = 0

    def expect(label, ok):
        nonlocal failures
        print(f"  {'caught' if ok else 'MISSED':7s} {label}")
        failures += 0 if ok else 1

    def mutated(fn):
        copy = json.loads(json.dumps(base))
        fn(copy)
        return copy

    base_misses = check_expectations(base)
    # 1. A wrong expectation fails: claim kill -9 keeps the latest state.
    table = expectations()
    table["sigkill-young"] = dict(table["sigkill-young"], **{"file_at_stop": "latest"})
    expect("a wrong expectation (kill -9 keeps the latest state) fails the baseline",
           len(check_expectations(base, table)) > len(base_misses))
    table = expectations()
    table["sigterm-old"] = dict(table["sigterm-old"], **{"windows.tiled": "7/7"})
    expect("a wrong expectation (an old file restores the windows) fails the baseline",
           len(check_expectations(base, table)) > len(base_misses))
    # 2. Behaviour changes are found and graded.
    cases = [
        ("a restored tree that changed after SIGTERM is a regression",
         lambda r: r["cells"]["sigterm-young"]["s1"].__setitem__("tree", "changed"), REGRESSION),
        ("a mode lost past the restore window is a regression",
         lambda r: r["cells"]["sigterm-old"]["s2"].__setitem__("mode", "stack->bsp"), REGRESSION),
        ("kill -9 no longer carrying the autosave is a regression",
         lambda r: r["cells"]["sigkill-young"].__setitem__("file_at_stop", "other"), REGRESSION),
        ("a valid fixture that stops loading is a regression",
         lambda r: r["validate"]["derived/schema-2"].update(valid=False, message="boom"), REGRESSION),
        ("a characterised verdict that moves is a change to review",
         lambda r: r["cells"]["toggle-parked"].__setitem__("parked", "something else"), REVIEW),
        ("a refused fixture's message changing is a change to review",
         lambda r: r["validate"]["derived/schema-4-future"].__setitem__("message", "new words"), REVIEW),
    ]
    for label, fn, sev in cases:
        try:
            new = mutated(fn)
        except KeyError as exc:
            expect(f"{label} (cell missing from baseline: {exc})", False)
            continue
        findings, err = compare(base, new, fmt, fmt)
        expect(label, bool(findings) and any(f[0] == sev for f in findings))
    # 3. The format diff names what moved.
    def reshaped(change):
        f2 = json.loads(json.dumps(fmt))
        for key in f2["shapes"]:
            change(f2["shapes"][key])
        return f2
    probe = next(iter(fmt["shapes"].values()))
    path = next(p for p in sorted(probe) if "workspace_layouts" in p and p.count(".") >= 3)
    findings, _ = compare(base, base, fmt, reshaped(lambda shape: shape.pop(path, None)))
    expect(f"a format path that disappears is named ({path[:60]})",
           any("format: paths gone" == f[1] for f in findings))
    findings, _ = compare(base, base, fmt, reshaped(lambda shape: shape.__setitem__("$.schema_version", ["str"])))
    expect("a format path whose kind changes is named",
           any(f[1] == "format: $.schema_version" for f in findings))
    findings, _ = compare(base, base, fmt, fmt)
    expect("the baseline compared with itself has no findings", findings == [])
    # 4. Different displays, or a run vm-exec found rift dead after, refuse
    #    to compare; a guaranteed cell the new run lacks is a regression.
    findings, err = compare(base, mutated(lambda r: r["meta"].__setitem__("displays", ["x 1x1"])))
    expect("recordings from different display sets are not compared", findings is None and bool(err))
    findings, err = compare(base, mutated(lambda r: r.__setitem__("failed_phases", ["matrix-young"])))
    expect("a failed run (rift found dead, panicked) is not compared", findings is None and bool(err))
    findings, err = compare(base, mutated(lambda r: r["cells"].pop("sigterm-young")))
    expect("a guaranteed cell missing from the new run is a regression",
           bool(findings) and any(f[0] == REGRESSION and "sigterm-young" in f[1] for f in findings))
    findings, err = compare(base, mutated(lambda r: r["meta"].__setitem__(
        "geometry", {"visible": ["moved"], "dock": {"orientation": "bottom"}})))
    expect("a moved Dock is reported as context, not refused",
           findings is not None and any(f[1] == "geometry context differs" for f in findings))
    # 5. The parser and the fixture derivations agree with the loader's own
    #    migrations, on every committed fixture.
    for fname in sorted(os.listdir(FIXTURES)) if os.path.isdir(FIXTURES) else []:
        if not fname.startswith("state-") or not fname.endswith(".ron"):
            continue
        with open(os.path.join(FIXTURES, fname)) as fh:
            text = fh.read()
        expect(f"{fname} round-trips through the RON parser", ron_dump(ron_parse(text)) == text.strip())
        two = to_schema(text, 2)
        expect(f"{fname} as schema 2 carries the two-part keys the loader migrates",
               bool(re.search(r"\(\(\d+\),(\(idx:\d+,version:\d+\))\)", two)))
        break
    print(f"selftest: {'all faults caught' if not failures else f'{failures} fault(s) missed'}")
    return 1 if failures else 0


def render_table(results):
    """The restart cells as a markdown table, for the README."""
    rows = ["| cell | started with | saved at stop | file at stop | screen 1 | screen 2 | windows | log |",
            "|---|---|---|---|---|---|---|---|"]
    for cid, v in sorted(results.get("cells", {}).items()):
        if "log" not in v:
            continue

        def scr(x):
            x = v.get(x) or {}
            if not x or "before" in x:
                return "-"
            return " ".join(f"{k} {x[k]}" for k in ("mode", "tree", "weights", "selected") if k in x)
        log = v["log"]
        flags = [k for k in ("loaded", "stale", "refused") if log.get(k)]
        rows.append(f"| `{cid}` | {v.get('started_with', '-')} | {v.get('saved_at_stop')} | "
                    f"{v.get('file_at_stop')} | {scr('s1')} | {scr('s2')} | "
                    f"tiled {v['windows'].get('tiled')}, floats {v['windows'].get('floats')} | "
                    f"{', '.join(flags)} (schema {log.get('schema_version')}) |")
    return "\n".join(rows)


def host_main(args):
    host_guard()
    if args.table:
        with open(os.path.join(args.table, "results.json")) as fh:
            print(render_table(json.load(fh)))
        return 0
    # `--phases a,b+c`: runs a and b together in one locked run, then c.
    default_groups = UPGRADE_GROUPS if args.upgrade_to else RUN_GROUPS
    groups = [g for g in (args.phases.split("+") if args.phases else default_groups) if g]
    phases = [p for g in groups for p in g.split(",") if p]
    for p in phases:
        if p not in PHASES:
            sys.exit(f"unknown phase {p}; known: {', '.join(PHASE_ORDER)}")
    tag = args.tag or time.strftime("%Y%m%d-%H%M%S")
    if args.run_phase:
        status, record = vm_phase(args.run_phase, tag, args.pull_to or f"/tmp/{NAME}-{tag}")
        print(f"phase {args.run_phase}: exit {status}, record {'pulled' if record else 'missing'}")
        return status
    if args.selftest:
        return selftest()
    if args.make_fixtures:
        copied = make_fixtures(args.make_fixtures)
        print(f"fixtures: {', '.join(copied) or 'nothing found'}")
        return 0 if copied else 1
    if args.summarize:
        results, fmt = summarize_dir(args.summarize)
        misses = report_expectations(results)
        print(f"{len(results['cells'])} cells; {len(misses)} guarantee(s) not met")
        return 1 if misses else 0
    if args.baseline:
        # Named after the version the guest reports; the directory is
        # renamed once the first phase says what that is.
        dest = os.path.join(BASELINE, f"incoming-{tag}")
        results, fmt = record_run(dest, groups, tag)
        if not results["meta"].get("version"):
            print(f"NOTHING RECORDED: no phase came back from the guest; nothing kept "
                  f"(see the vm-exec output above)")
            shutil.rmtree(dest, ignore_errors=True)
            return 2
        if results.get("failed_phases"):
            print(f"FAILED RUN: {', '.join(results['failed_phases'])} -- rift crashed, panicked or was "
                  f"found dead by vm-exec. Not a baseline; left in {os.path.relpath(dest, REPO)}. "
                  "Re-run those phases with --baseline --phases.")
            return 2
        version = version_dir(results["meta"].get("version"))
        final = os.path.join(BASELINE, version)
        if os.path.abspath(final) != os.path.abspath(dest):
            if os.path.exists(final) and args.phases:
                # A partial re-run: merge its phases into the existing baseline.
                for phase in os.listdir(os.path.join(dest, "raw")):
                    target = os.path.join(final, "raw", phase)
                    shutil.rmtree(target, ignore_errors=True)
                    shutil.move(os.path.join(dest, "raw", phase), target)
                shutil.rmtree(dest)
                results, fmt = summarize_dir(final)
            else:
                shutil.rmtree(final, ignore_errors=True)
                shutil.move(dest, final)
        print(f"baseline: {os.path.relpath(final, REPO)} ({results['meta'].get('version')})")
        misses = report_expectations(results)
        print(f"{len(results['cells'])} cells; {len(misses)} guarantee(s) not met")
        return 1 if misses else 0
    if args.check or args.compare:
        against = args.against or newest_baseline()
        if not against:
            print("no baseline to compare with")
            return 2
        if args.compare:
            dest = args.compare
            results, fmt = summarize_dir(dest)
        else:
            dest = args.out or f"/tmp/{NAME}-check-{tag}"
            extra = ("--upgrade-to", args.upgrade_to) if args.upgrade_to else ()
            results, fmt = record_run(dest, groups, tag, extra)
        with open(os.path.join(against, "results.json")) as fh:
            base = json.load(fh)
        with open(os.path.join(against, "format.json")) as fh:
            base_fmt = json.load(fh)
        if results["meta"].get("upgrade"):
            up = results["meta"]["upgrade"]
            print(f"upgrade run: {up.get('from')} saved, {up.get('to')} started from its file")
        print(f"rift measured: {results['meta'].get('version')}; baseline: {base['meta'].get('version')} "
              f"({os.path.relpath(against, REPO)})")
        if args.phases:
            # Compare only what was re-run.
            keep = set()
            for phase in phases:
                rec = load_raw(os.path.join(dest, "raw")).get(phase) or {}
                keep.update(c.get("id") for c in rec.get("cells", []) or [])
            base = dict(base, cells={k: v for k, v in base.get("cells", {}).items() if k in keep})
            results = dict(results, cells={k: v for k, v in results.get("cells", {}).items() if k in keep})
            if "files" not in phases:
                base = dict(base, load={}, autosave={}, save={})
                results = dict(results, load={}, autosave={}, save={})
            if "validate" not in phases and "files" not in phases:
                base, results = dict(base, validate={}), dict(results, validate={})
            if "archive" not in phases:
                base, results = dict(base, archive={}), dict(results, archive={})
        findings, err = compare(base, results, base_fmt, fmt)
        if findings is None:
            print(f"cannot compare: {err}")
            return 2
        print_findings(findings)
        with open(os.path.join(dest, "findings.json"), "w") as fh:
            json.dump(findings, fh, indent=1)
        regressions = sum(1 for f in findings if f[0] == REGRESSION)
        print(f"{regressions} regression(s), {len(findings) - regressions} change(s) to review")
        return 1 if regressions else 0
    print("nothing to do; see --help")
    return 2


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--baseline", action="store_true", help="record baseline/<rift --version>/")
    p.add_argument("--check", action="store_true", help="record again and compare with a baseline")
    p.add_argument("--selftest", action="store_true", help="prove the comparison fails when it should")
    p.add_argument("--compare", metavar="DIR", help="compare an already recorded run (no VM)")
    p.add_argument("--against", metavar="BASELINE_DIR", help="baseline to compare with (default newest)")
    p.add_argument("--phases", help=f"comma-separated subset of {','.join(PHASE_ORDER)}")
    p.add_argument("--out", help="where --check records (default /tmp)")
    p.add_argument("--summarize", metavar="DIR", help="re-judge a recording in place (no VM)")
    p.add_argument("--make-fixtures", metavar="DIR", help="refresh fixtures/ from a recording")
    p.add_argument("--table", metavar="DIR", help="print a recording's restart verdicts as markdown")
    p.add_argument("--upgrade-to", metavar="BUILD",
                   help="restart every cell into BUILD (a basename in the guest's "
                        "~/rift-harness/builds): the deployed build saves, BUILD starts from "
                        "its file. With --check, compared against the deployed build's baseline")
    p.add_argument("--guest", help="(inside the guest) run one phase")
    p.add_argument("--tag", help="recording tag shared by the phases of one run")
    p.add_argument("--run-phase", help="(host) run one guest phase and pull it")
    p.add_argument("--pull-to", help="(host) where --run-phase pulls the recording")
    args = p.parse_args()
    if args.guest:
        return guest_main(args)
    return host_main(args)


if __name__ == "__main__":
    sys.exit(main())
