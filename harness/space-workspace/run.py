#!/usr/bin/env python3
"""
space-workspace: which desktop, and which virtual workspace, things end up on.

The merge with upstream v0.8.6 rewrites virtual workspaces -- a "global"
catalogue shared across displays, on by default, kept when a native desktop
closes -- and the reactor that carries out the space commands. This records how
the current build answers every space and workspace command in the VM guest:
which desktop a display shows after a switch, where `space create` puts the
desktop it makes and on which display, which desktop a `space destroy` lands
on and what it does to that desktop's tree, where a window sent to another
desktop or another workspace ends up and in what state, what each workspace is
called and in which mode it lays out, and where a window on an inactive
workspace is parked and whether it comes back exactly. The merged build can
then be told precisely what it does differently.

Host side (scripts/vm-exec underneath: one locked run for every group asked
for, a few minutes in all, queued on the VM lock with HX_LOCK_WAIT, default
14400 here):

  harness/space-workspace/run.py --baseline          record baseline/<rift --version>/
  harness/space-workspace/run.py --check             compare with the newest baseline
  harness/space-workspace/run.py --selftest          prove the comparison can fail (offline)
  harness/space-workspace/run.py --selftest --live   ... and that the live checks can (VM)
      --group spaces|workspaces   one group only (default: both, back to back in one run)
      --recording FILE            --check a saved recording instead of running one
      --against DIR               compare with this baseline instead of the newest

Guest side, under the lock -- what the host side runs, usable directly:

  HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/space-workspace \\
      harness/space-workspace/run.py --baseline [--group spaces|workspaces]
      --baseline   measure; print the recording between markers and keep a copy
                   in ~/rift-harness/space-workspace-state/recordings/
      --check      measure and compare with the newest baseline pushed with it
      --selftest   the offline selftest, then the live one

Exit status: 0 clean; 1 a guarded behaviour failed, or (--check) regressed;
2 could not measure (no second display, no scripting addition, another display
set than the baseline's); 3 the guest could not be put back as it was found,
which the output says how to finish by hand.

The guest runs Python 3.9: nothing here may use newer syntax.
"""

import argparse
import copy
import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import time

# ------------------------------------------------------------------ places

THIS = os.path.abspath(__file__)
HERE = os.path.dirname(THIS)
# vm-exec pushes this directory to ~/rift-harness/harness/space-workspace/ and
# run.py a second time to ~/rift-harness/harness/run.py, which is the copy that
# runs: the fixtures are beside this file in the checkout and one level down
# in the guest.
if os.path.isdir(os.path.join(HERE, "space-workspace", "fixtures")):
    PKG = os.path.join(HERE, "space-workspace")
else:
    PKG = HERE
FIXTURES = os.path.join(PKG, "fixtures")
BASELINES = os.path.join(PKG, "baseline")
SWWIN_SRC = os.path.join(PKG, "swwin.m")
REPO = os.path.dirname(os.path.dirname(PKG))
VM_EXEC = os.path.join(REPO, "scripts", "vm-exec")

GHOME = os.path.expanduser("~")
GBIN = os.path.join(GHOME, "rift-harness", "bin")
CLI = os.path.join(GBIN, "rift-cli")
RIFT = os.path.join(GBIN, "rift")
DTOOL = os.path.join(GBIN, "dtool")
MTOOL = os.path.join(GBIN, "mtool")
IN_GUEST = os.path.exists(CLI)
CONFIG = os.path.join(GHOME, ".config", "rift", "config.toml")
RIFT_LOG = "/tmp/rift.err"
# Kept across a guest reboot, unlike /tmp: the config backup and its journal
# above all, so that a run killed half way is put right by the next one.
STATE = os.path.join(GHOME, "rift-harness", "space-workspace-state")
JOURNAL = os.path.join(STATE, "config-journal.json")
TRACE_DUMP = "/tmp/space-workspace-trace.txt"
SAVE_PROBE = "/tmp/space-workspace-save-probe.ron"
BEGIN = "===SPACE-WORKSPACE-BEGIN==="
END = "===SPACE-WORKSPACE-END==="
GROUPS = ("spaces", "workspaces")
# Every window this harness opens is titled with this prefix, and nothing it
# counts, moves or closes is anything else's.
PREFIX = "sw-"


def say(msg=""):
    print(msg, flush=True)


def jdump(obj):
    return json.dumps(obj, sort_keys=True, indent=1) + "\n"


class Abort(Exception):
    """A step the rest of the group depends on did not happen."""


class Unrestorable(Exception):
    """The guest could not be put back as it was found."""


# ------------------------------------------------------------------ recording

class Recording:
    """Everything one group measured, keyed so that two builds' runs line up.

    Three kinds of entry. A *guard* is a catalogue guarantee checked live, its
    expectation worked out from the guest's own state at that moment -- which
    display the pointer is on, which index the window server gives a desktop --
    and it fails the run on the spot, in --baseline as much as in --check: a
    printed guardrail is not read. A *pinned* value is one the catalogue fixes
    but that has no live expectation of its own, such as the text of an error
    that has to name the way back; a change to it is a regression. Everything
    else is a *trait*, what the build did, recorded so that the next build can
    be told it does something else, and judged by a person.
    """

    def __init__(self, group):
        self.group = group
        self.entries = {}
        self.notes = []

    def _put(self, key, entry):
        base, n = key, 2
        while key in self.entries:
            key = "%s#%d" % (base, n)
            n += 1
        self.entries[key] = entry
        return key

    def guard(self, key, ok, value=None, detail="", ref=None):
        entry = {"kind": "guard", "ok": bool(ok), "value": plain(value)}
        if ref:
            entry["ref"] = ref
        if detail and not ok:
            entry["detail"] = detail
        key = self._put(key, entry)
        say("  %s %s%s" % ("ok  " if ok else "FAIL", key, "" if ok or not detail else "  -- " + detail))
        return bool(ok)

    def pinned(self, key, value, ref=None):
        entry = {"kind": "pinned", "value": plain(value)}
        if ref:
            entry["ref"] = ref
        self._put(key, entry)

    def trait(self, key, value, ref=None):
        entry = {"kind": "trait", "value": plain(value)}
        if ref:
            entry["ref"] = ref
        self._put(key, entry)

    def skip(self, key, why, ref=None):
        entry = {"kind": "skipped", "why": why}
        if ref:
            entry["ref"] = ref
        self._put(key, entry)
        say("  skip %s  -- %s" % (key, why))

    def note(self, text):
        self.notes.append(text)
        say("  note %s" % text)

    def failures(self):
        return [k for k, e in self.entries.items() if e["kind"] == "guard" and not e["ok"]]


def plain(value):
    """JSON-ready: tuples become lists, so a recording reads back as it was made."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


# ------------------------------------------------------------------ the guest's tools

def run(argv, timeout=20):
    try:
        proc = subprocess.run([str(a) for a in argv], capture_output=True, text=True,
                              timeout=timeout)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    except OSError as exc:
        return 127, "", str(exc)


def cli(*args, **kw):
    return run([CLI] + list(args), kw.get("timeout", 20))


def query(*args):
    code, out, _ = cli("query", *args)
    if code != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


class Reply:
    """What one `rift execute` said: its exit status and its message.

    A command rift carried out prints the JSON string "Command executed
    successfully"; one it could not prints `{"message": ...}` on stderr and
    exits 1; one the client refused before sending prints clap's text. The
    message is kept in whichever form, with every number that names a desktop
    or a window put back as the harness's own name for it, so that two runs
    compare.
    """

    def __init__(self, code, out, err):
        self.code, self.out, self.err = code, out, err

    @property
    def ok(self):
        return self.code == 0

    def message(self):
        for text in (self.out, self.err):
            value = _json_tail(text)
            if isinstance(value, str):
                return value
            if isinstance(value, dict) and isinstance(value.get("message"), str):
                return value["message"]
        lines = [l.strip() for l in (self.err or self.out or "").splitlines() if l.strip()]
        return lines[0] if lines else ""

    def notices(self):
        """stderr lines that are not the reply itself: a deprecation notice."""
        brace = self.err.find("{")
        head = self.err if brace < 0 else self.err[:brace]
        if brace < 0 and self.code != 0:
            return []
        return [l.strip() for l in head.splitlines() if l.strip()]


def _json_tail(text):
    if not text:
        return None
    for start in (0, text.find("{"), text.find('"')):
        if start < 0:
            continue
        try:
            return json.loads(text[start:])
        except ValueError:
            continue
    return None


def execute(*args, **kw):
    code, out, err = cli("execute", *args, timeout=kw.get("timeout", 20))
    return Reply(code, out, err)


def until(fn, timeout=5.0, step=0.2):
    """fn's first truthy answer within `timeout` seconds, else None. Never a
    fixed sleep: a move crosses the scripting addition, the window server and
    rift's event loop, and how long that takes depends on the guest's load."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = fn()
        except Exception:  # a query caught mid-change is a "not yet"
            value = None
        if value:
            return value
        if time.monotonic() >= deadline:
            return None
        time.sleep(step)


def stable(fn, settle=0.6, timeout=5.0, step=0.2):
    """fn's answer once it has stopped changing for `settle` seconds: a frame
    read while an arrange is still landing, or a focus read before the raise
    it waits on, is a reading of the moment rather than of the outcome."""
    deadline = time.monotonic() + timeout
    last, since = None, None
    while True:
        try:
            value = fn()
        except Exception:
            value = None
        now = time.monotonic()
        if since is None or value != last:
            last, since = value, now
        elif now - since >= settle:
            return value
        if now >= deadline:
            return value
        time.sleep(step)


# ------------------------------------------------------------------ the window server

class WindowServer:
    """The guest as the window server describes it, never as rift does.

    Which desktop a display shows, the order of every display's desktops, which
    display has the menu bar and where the pointer is: rift's own record of
    each of these is one of the things under test, so the verdicts read the
    window server and rift's answers are compared against it.
    """

    def __init__(self):
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.sl = ctypes.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
        self.cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf, sl, cg = self.cf, self.sl, self.cg
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        sl.SLSMainConnectionID.restype = ctypes.c_int
        sl.SLSManagedDisplayGetCurrentSpace.restype = ctypes.c_uint64
        sl.SLSManagedDisplayGetCurrentSpace.argtypes = [ctypes.c_int, ctypes.c_void_p]
        sl.SLSCopyActiveMenuBarDisplayIdentifier.restype = ctypes.c_void_p
        sl.SLSCopyActiveMenuBarDisplayIdentifier.argtypes = [ctypes.c_int]
        self.get_active = getattr(sl, "CGSGetActiveSpace", None) or getattr(cg, "CGSGetActiveSpace")
        self.get_active.restype = ctypes.c_uint64
        self.get_active.argtypes = [ctypes.c_int]

        class CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        cg.CGEventCreate.restype = ctypes.c_void_p
        cg.CGEventCreate.argtypes = [ctypes.c_void_p]
        cg.CGEventGetLocation.restype = CGPoint
        cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        self.cid = sl.SLSMainConnectionID()

    def current_space(self, uuid):
        s = self.cf.CFStringCreateWithCString(None, uuid.encode(), 0x08000100)
        try:
            return int(self.sl.SLSManagedDisplayGetCurrentSpace(self.cid, s))
        finally:
            self.cf.CFRelease(s)

    def active_space(self):
        """The desktop on the display with the menu bar: what `space_target =
        "focus"` acts on, and what `space switch` steps from."""
        return int(self.get_active(self.cid))

    def menu_bar_display(self):
        ref = self.sl.SLSCopyActiveMenuBarDisplayIdentifier(self.cid)
        if not ref:
            return None
        buf = ctypes.create_string_buffer(128)
        ok = self.cf.CFStringGetCString(ref, buf, 128, 0x08000100)
        self.cf.CFRelease(ref)
        return buf.value.decode() if ok else None

    def pointer(self):
        ev = self.cg.CGEventCreate(None)
        if not ev:
            return None
        p = self.cg.CGEventGetLocation(ev)
        self.cf.CFRelease(ev)
        return (round(p.x), round(p.y))

    @staticmethod
    def layout():
        """[(display uuid, [desktop ids])] in the window server's own order,
        which is Mission Control's and the one `space switch-to N` counts in."""
        _, out, _ = run([DTOOL, "spaces"])
        rows = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 1 and "-" in parts[0]:
                rows.append((parts[0], [int(p) for p in parts[1:] if p.isdigit()]))
        return rows

    @staticmethod
    def bounds():
        """{display id: (x, y, w, h, main)}, the whole display, menu bar and
        Dock included -- what a window has to be inside to be seen at all."""
        _, out, _ = run([DTOOL, "list"])
        found = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 3 or "@" not in parts[1]:
                continue
            size, origin = parts[1].split("@", 1)
            try:
                w, h = (float(v) for v in size.split("x", 1))
                x, y = (float(v) for v in origin.split(",", 1))
            except ValueError:
                continue
            found[int(parts[0])] = (x, y, w, h, "main=1" in line)
        return found

    @staticmethod
    def frames():
        """Window server id -> (x, y, w, h) for every window on a shown desktop."""
        _, out, _ = run([DTOOL, "frames"])
        live = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 5:
                try:
                    live[int(parts[0])] = tuple(int(float(v)) for v in parts[1:])
                except ValueError:
                    continue
        return live


def visible_on(rect, bounds):
    """How much of `rect` one display shows, as (width, height) of the overlap."""
    x, y, w, h = rect
    bx, by, bw, bh = bounds[:4]
    return (max(0, min(x + w, bx + bw) - max(x, bx)), max(0, min(y + h, by + bh) - max(y, by)))


def share_on(rect, bounds):
    x, y, w, h = rect
    if w <= 0 or h <= 0:
        return 0.0
    vw, vh = visible_on(rect, bounds)
    return vw * vh / float(w * h)


def parked(rect, all_bounds):
    """Hidden the way rift hides an inactive workspace's window: no more than a
    3 px sliver of it on any display (`HiddenWindowPlacement::is_hidden`)."""
    for b in all_bounds:
        vw, vh = visible_on(rect, b)
        if vw > 3 and vh > 3:
            return False
    return True


# ------------------------------------------------------------------ the config

class ConfigError(Exception):
    """The fixture could not be composed, or the reload did not take it."""


class _Toml:
    """Just enough TOML to read the fixtures' values: strings, integers,
    booleans, arrays and inline tables. The guest's Python 3.9 has no tomllib,
    and the fixtures are written to stay inside this."""

    NUMBER = re.compile(r"[-+]?\d+(\.\d+)?")
    KEY = re.compile(r"[A-Za-z0-9_-]+")

    def __init__(self, text):
        self.s, self.i = text, 0

    def ws(self):
        while self.i < len(self.s) and self.s[self.i] in " \t\r\n":
            self.i += 1

    def value(self):
        self.ws()
        c = self.s[self.i:self.i + 1]
        if c == '"':
            return self.string()
        if c == "[":
            return self.seq("[", "]", self.value)
        if c == "{":
            pairs = self.seq("{", "}", self.pair)
            return dict(pairs)
        for word, val in (("true", True), ("false", False)):
            if self.s.startswith(word, self.i):
                self.i += len(word)
                return val
        m = self.NUMBER.match(self.s, self.i)
        if not m:
            raise ConfigError("cannot read a value at %r" % self.s[self.i:self.i + 20])
        self.i = m.end()
        return float(m.group(0)) if m.group(1) else int(m.group(0))

    def string(self):
        out, self.i = [], self.i + 1
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == "\\":
                out.append({"n": "\n", "t": "\t"}.get(self.s[self.i + 1], self.s[self.i + 1]))
                self.i += 2
                continue
            if c == '"':
                self.i += 1
                return "".join(out)
            out.append(c)
            self.i += 1
        raise ConfigError("unterminated string")

    def pair(self):
        self.ws()
        if self.s[self.i:self.i + 1] == '"':
            key = self.string()
        else:
            m = self.KEY.match(self.s, self.i)
            if not m:
                raise ConfigError("cannot read a key at %r" % self.s[self.i:self.i + 20])
            key, self.i = m.group(0), m.end()
        self.ws()
        if self.s[self.i:self.i + 1] != "=":
            raise ConfigError("expected = after %s" % key)
        self.i += 1
        return (key, self.value())

    def seq(self, open_, close, item):
        self.i += 1
        items = []
        while True:
            self.ws()
            if self.s[self.i:self.i + 1] == close:
                self.i += 1
                return items
            items.append(item())
            self.ws()
            c = self.s[self.i:self.i + 1]
            if c == ",":
                self.i += 1
            elif c != close:
                raise ConfigError("expected , or %s at %r" % (close, self.s[self.i:self.i + 20]))


def toml_value(text):
    parser = _Toml(text.strip())
    value = parser.value()
    parser.ws()
    if parser.i != len(parser.s):
        raise ConfigError("trailing text after a value: %r" % parser.s[parser.i:])
    return value


HEADER = re.compile(r"^\[([A-Za-z0-9_.\"-]+)\]\s*(#.*)?$")


def read_overlay(path):
    """A fixture as {table: {"keys": [(key, line, value)], "rules": [(line, value)]}}."""
    tables, table, in_rules = {}, None, False
    with open(path) as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            text = line.strip()
            if in_rules:
                if text.startswith("]"):
                    in_rules = False
                elif text and not text.startswith("#"):
                    rule = text.rstrip(",").strip()
                    tables[table]["rules"].append((rule, toml_value(rule)))
                continue
            if not text or text.startswith("#"):
                continue
            m = HEADER.match(text)
            if m:
                table = m.group(1)
                tables.setdefault(table, {"keys": [], "rules": []})
                continue
            m = re.match(r"^([A-Za-z_]+)\s*=\s*(.*)$", text)
            if not m or table is None:
                raise ConfigError("%s: cannot read %r" % (os.path.basename(path), text))
            if m.group(1) == "app_rules" and m.group(2).strip() == "[":
                in_rules = True
                continue
            tables[table]["keys"].append((m.group(1), text, toml_value(m.group(2))))
    return tables


def _balanced(text):
    """Whether a value closes every bracket it opens, strings and comments aside."""
    depth, in_str, esc = 0, False, False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "#":
            break
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
    return depth == 0


def _overlay_table(lines, table, spec, name):
    starts = [i for i, l in enumerate(lines) if HEADER.match(l) and HEADER.match(l).group(1) == table]
    if len(starts) != 1:
        raise ConfigError("%s: [%s] appears %d times in the guest config" % (name, table, len(starts)))
    start = starts[0]
    end = start + 1
    while end < len(lines) and not HEADER.match(lines[end]):
        end += 1
    for key, line, _ in spec["keys"]:
        hits = [i for i in range(start + 1, end) if re.match(r"^%s\s*=" % re.escape(key), lines[i])]
        if len(hits) > 1:
            raise ConfigError("%s: %s is set %d times in [%s]" % (name, key, len(hits), table))
        if hits:
            if not _balanced(lines[hits[0]].split("=", 1)[1]):
                raise ConfigError("%s: %s spans several lines in the guest config, and an overlay "
                                  "replaces single lines only" % (name, key))
            lines[hits[0]] = line
        else:
            lines.insert(start + 1, line)
            end += 1
    if spec["rules"]:
        rules = ["  %s," % rule for rule, _ in spec["rules"]]
        hits = [i for i in range(start + 1, end) if re.match(r"^app_rules\s*=", lines[i])]
        if not hits:
            lines[start + 1:start + 1] = ["app_rules = ["] + rules + ["]"]
        else:
            at = hits[0]
            rest = lines[at].split("=", 1)[1].split("#", 1)[0].strip()
            if rest == "[":
                lines[at + 1:at + 1] = rules
            elif rest.startswith("[") and _balanced(rest):
                inner = rest[1:rest.rindex("]")].strip()
                lines[at:at + 1] = ["app_rules = ["] + rules + (["  " + inner] if inner else []) + ["]"]
            else:
                raise ConfigError("%s: cannot find where the guest's app_rules open" % name)
    return lines


def compose(text, overlays):
    """The guest's own config with each overlay laid over it, as text: the
    developer's keys, gaps and catch-all rule stay as they are run."""
    lines = text.split("\n")
    for path in overlays:
        for table, spec in read_overlay(path).items():
            lines = _overlay_table(lines, table, spec, os.path.basename(path))
    return "\n".join(lines)


def canonical(config):
    """The parts of `config get` the file decides, in a form two reads agree
    on: `keys` repeats `key_specs`, and `key_specs` comes out in hash-map
    order (harness/config-compat found the same)."""
    if not isinstance(config, dict):
        return None
    specs = sorted(json.dumps(s, sort_keys=True) for s in config.get("key_specs") or [])
    return {"settings": config.get("settings"), "virtual_workspaces": config.get("virtual_workspaces"),
            "key_specs": specs}


def expected_effective(original, overlays):
    """What `config get` has to say once the overlays are in: the original with
    each overlaid key replaced and the overlay's app rules at the head."""
    want = copy.deepcopy(original)
    for path in overlays:
        for table, spec in read_overlay(path).items():
            node = want
            for part in table.split("."):
                node = node.setdefault(part, {})
            for key, _, value in spec["keys"]:
                node[key] = value
            if spec["rules"]:
                node["app_rules"] = [v for _, v in spec["rules"]] + list(node.get("app_rules") or [])
    return want


def agrees(have, want):
    """`have` says everything `want` does. A fixture's app rule names only the
    fields it sets, and rift reports every field, defaults filled in."""
    if isinstance(want, dict):
        return isinstance(have, dict) and all(k in have and agrees(have[k], v) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(have, list) and len(have) == len(want) and all(
            agrees(h, w) for h, w in zip(have, want))
    if isinstance(want, float) or isinstance(have, float):
        try:
            return abs(float(have) - float(want)) < 1e-9
        except (TypeError, ValueError):
            return False
    return have == want


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def config_get():
    for _ in range(3):
        code, out, _ = cli("execute", "config", "get")
        if code == 0 and out:
            try:
                return canonical(json.loads(out))
            except ValueError:
                pass
        time.sleep(0.5)
    return None


def log_size():
    try:
        return os.path.getsize(RIFT_LOG)
    except OSError:
        return 0


def log_since(offset):
    try:
        with open(RIFT_LOG, "rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def write_in_place(path, data):
    # In place, so the file keeps its inode, owner and mode: what was found is
    # what is left, down to the metadata.
    with open(path, "r+b") as fh:
        fh.seek(0)
        fh.write(data)
        fh.truncate()
        fh.flush()
        os.fsync(fh.fileno())


class ConfigGuard:
    """The guest's config.toml, taken over for a group and given back.

    The original bytes are copied to STATE first, with a journal naming every
    composition written over them. A run that dies half way leaves the journal
    behind, and the next run puts the original back before doing anything else
    -- but only when the file on disk is one this harness wrote: a config
    someone changed since is not this harness's to overwrite.
    """

    def __init__(self, rec):
        self.rec = rec
        with open(CONFIG, "rb") as fh:
            self.original = fh.read()
        self.sha = sha256(self.original)
        self.effective = config_get()
        if self.effective is None:
            raise Abort("`execute config get` does not answer, so no reload could be confirmed")
        self.dirty = False

    @staticmethod
    def recover():
        """Put back what an earlier, interrupted run left. Returns a note, or
        raises Unrestorable when the file is neither the original nor ours."""
        if not os.path.exists(JOURNAL):
            return None
        with open(JOURNAL) as fh:
            journal = json.load(fh)
        with open(CONFIG, "rb") as fh:
            now = sha256(fh.read())
        if now == journal["original_sha"]:
            os.remove(JOURNAL)
            return "an earlier run's journal was left behind; the config was already its original"
        if now not in journal.get("written", []):
            raise Unrestorable(
                "an earlier run left %s, and the config has changed since to something this harness "
                "did not write. The original is at %s; put it back by hand if it should be."
                % (JOURNAL, journal["backup"]))
        with open(journal["backup"], "rb") as fh:
            data = fh.read()
        if sha256(data) != journal["original_sha"]:
            raise Unrestorable("the backup at %s does not match its journal" % journal["backup"])
        write_in_place(CONFIG, data)
        time.sleep(3)
        os.remove(JOURNAL)
        return "put back the config an earlier, interrupted run had left installed"

    def _journal(self, written_sha):
        os.makedirs(STATE, exist_ok=True)
        backup = os.path.join(STATE, "config.toml.original")
        if not os.path.exists(JOURNAL):
            with open(backup, "wb") as fh:
                fh.write(self.original)
            journal = {"original_sha": self.sha, "backup": backup, "written": [], "since": time.ctime()}
        else:
            with open(JOURNAL) as fh:
                journal = json.load(fh)
        journal["written"] = sorted(set(journal["written"]) | {written_sha})
        with open(JOURNAL + ".tmp", "w") as fh:
            json.dump(journal, fh)
        os.replace(JOURNAL + ".tmp", JOURNAL)

    def install(self, overlays, key, ref=None):
        """Lay the overlays over the original and wait until rift is running
        exactly that: every overlaid key, and nothing else changed."""
        names = [os.path.join(FIXTURES, o) for o in overlays]
        data = compose(self.original.decode("utf-8"), names).encode("utf-8")
        want = expected_effective(self.effective, names)
        self._journal(sha256(data))
        offset = log_size()
        write_in_place(CONFIG, data)
        self.dirty = True
        took = until(lambda: agrees(config_get(), want), timeout=15, step=0.5)
        logged = "Config reloaded successfully" in log_since(offset)
        ok = bool(took) and logged
        self.rec.guard(key + ".reload-took", ok, value=overlays, ref=ref,
                       detail="config get %s the overlay; the log %s a reload" % (
                           "shows" if took else "never showed", "has" if logged else "has no"))
        if not ok:
            raise Abort("the reload did not take %s" % ", ".join(overlays))
        time.sleep(RELOAD_SETTLE)

    def restore(self, key="leave-as-found"):
        """The original bytes back, and rift running them again."""
        with open(CONFIG, "rb") as fh:
            on_disk = fh.read()
        if on_disk != self.original or self.dirty:
            write_in_place(CONFIG, self.original)
        back = until(lambda: config_get() == self.effective, timeout=15, step=0.5)
        with open(CONFIG, "rb") as fh:
            same = sha256(fh.read()) == self.sha
        self.rec.guard(key + ".config-bytes", same, value=None,
                       detail="config.toml is not byte for byte what was found")
        self.rec.guard(key + ".config-running", bool(back),
                       detail="config get never came back to what rift ran at the start")
        if same and back:
            self.dirty = False
            if os.path.exists(JOURNAL):
                os.remove(JOURNAL)
            time.sleep(RELOAD_SETTLE)
            return True
        return False


# ------------------------------------------------------------------ test windows

def build_swwin():
    """The test-window app, compiled in the guest once per revision of its
    source. Kept in STATE, never in ~/rift-harness/bin, which other harnesses
    share."""
    with open(SWWIN_SRC, "rb") as fh:
        digest = sha256(fh.read())[:12]
    out = os.path.join(STATE, "swwin-" + digest)
    if not os.path.exists(out):
        os.makedirs(STATE, exist_ok=True)
        code, _, err = run(["clang", "-fobjc-arc", "-framework", "Cocoa", "-o", out + ".tmp", SWWIN_SRC],
                           timeout=180)
        if code != 0:
            raise Abort("could not build swwin: %s" % err[-400:])
        os.replace(out + ".tmp", out)
    return out


class Win:
    def __init__(self, title, proc):
        self.title, self.proc = title, proc
        self.pid = proc.pid
        self.wsid = None
        self.idx = None

    def ident(self):
        return json.dumps({"pid": self.pid, "idx": self.idx})


# ------------------------------------------------------------------ one run

class Run:
    """One group's run: the guest as found, the names given to its desktops
    and windows, and everything made along the way so it can all be undone."""

    def __init__(self, group):
        self.group = group
        self.rec = Recording(group)
        self.ws = WindowServer()
        self.labels = {}      # display uuid -> "A", "B", ...
        self.names = {}       # desktop id -> name, for the desktops this run made
        self.found_names = {} # desktop id -> A1, A2, B1 ..., for the ones it found
        self.created = []     # desktops this run made, oldest first
        self.wins = {}        # title -> Win
        self.swwin = None
        self.config = None
        self.started = time.monotonic()
        self.marks = []       # (monotonic time, label) of each command a trace slice covers
        self.log_offset = log_size()
        self.found = None
        self.made = set()     # every desktop this run made, destroyed or not
        self.pointer_targets = False  # a destroy was seen to follow the pointer
        self.seen = {}        # desktop id -> its raw tree when this run last had it on screen
        self.sa = False

    # ---- displays and desktops

    def name_displays(self):
        """A is the display at the origin (the main one), then the others left
        to right. The window server's display ids and rift's uuids are matched
        through rift's `screen_id`, which is the CoreGraphics id."""
        bounds = self.ws.bounds()
        rows = []
        for d in query("displays") or []:
            b = bounds.get(int(d.get("screen_id", -1)))
            rows.append((0 if b and b[0] == 0 and b[1] == 0 else 1, (b or (0, 0))[0], d["uuid"], b, d))
        rows.sort(key=lambda r: (r[0], r[1]))
        self.labels = {}
        self.bounds_by_label = {}
        self.visible_by_label = {}
        for n, (_, _, uuid, b, d) in enumerate(rows):
            label = "ABCDEF"[n]
            self.labels[uuid] = label
            self.bounds_by_label[label] = b[:4] if b else None
            f = d.get("frame") or {}
            o, s = f.get("origin", {}), f.get("size", {})
            self.visible_by_label[label] = (o.get("x", 0), o.get("y", 0), s.get("width", 0), s.get("height", 0))
        for uuid, ids in self.ws.layout():
            for pos, sid in enumerate(ids, 1):
                self.found_names.setdefault(sid, "%s%d" % (self.labels.get(uuid, "?"), pos))

    def uuid_of(self, label):
        for uuid, l in self.labels.items():
            if l == label:
                return uuid
        return None

    def label(self, uuid):
        return self.labels.get(uuid, "?")

    def name(self, sid):
        """A desktop's name in a recording: this run's own by the name it gave
        them, and every desktop it found as just "found". Other harnesses
        leave desktops behind and churn renumbers them, so how many there are
        and which one a display showed differ from sitting to sitting; the
        meta records that once instead of every entry changing with it."""
        if sid is None:
            return None
        if sid in self.names:
            return self.names[sid]
        return "found" if sid in self.found_names else "unnamed"

    def long(self, sid):
        """A desktop's name for a person reading a failure: found ones by
        display and position at the start (A1, A2, B1)."""
        if sid is None:
            return None
        return self.names.get(sid) or self.found_names.get(sid) or "unnamed %s" % sid

    def layout(self):
        return self.ws.layout()

    def order(self):
        return [sid for _, ids in self.layout() for sid in ids]

    def index_of(self, sid):
        order = self.order()
        return order.index(sid) + 1 if sid in order else None

    def display_of(self, sid):
        for uuid, ids in self.layout():
            if sid in ids:
                return uuid
        return None

    def shown(self, label):
        uuid = self.uuid_of(label)
        return self.ws.current_space(uuid) if uuid else None

    def showing(self):
        return {self.label(u): self.ws.current_space(u) for u, _ in self.layout()}

    def per_display(self, long=False):
        """{label: [desktop names in order]}. In a recording, a run of found
        desktops is one "found": how many there are is the sitting's, and
        where this run's own desktops sit among them is what is measured."""
        out = {}
        for u, ids in self.layout():
            if long:
                out[self.label(u)] = [self.long(s) for s in ids]
                continue
            names = []
            for sid in ids:
                n = self.name(sid)
                if not (n == "found" and names and names[-1] == "found"):
                    names.append(n)
            out[self.label(u)] = names
        return out

    def all_bounds(self):
        return [b for b in self.ws.bounds().values()]

    def rift_agrees(self):
        """Whether rift's `query displays` names the desktops the window server
        does, in the same order, shown the same."""
        mine = {u: (ids, self.ws.current_space(u)) for u, ids in self.layout()}
        theirs = {d["uuid"]: (d.get("space_ids") or [], d.get("space")) for d in query("displays") or []}
        return mine == {u: (list(ids), s) for u, (ids, s) in theirs.items()}

    def settle_agreement(self, key, ref=None, timeout=4.0):
        ok = until(self.rift_agrees, timeout=timeout, step=0.25)
        detail = ""
        if not ok:
            ws = {self.label(u): ([self.long(s) for s in ids], self.long(self.ws.current_space(u)))
                  for u, ids in self.layout()}
            rift = {self.label(d["uuid"]): ([self.long(s) for s in d.get("space_ids") or []],
                                            self.long(d.get("space"))) for d in query("displays") or []}
            detail = ("rift's `query displays` still disagrees with the window server after %.0fs: "
                      "rift %s, window server %s" % (timeout, rift, ws))
        return self.rec.guard(key, bool(ok), ref=ref, detail=detail)

    # ---- pointer and menu bar

    def center(self, label):
        x, y, w, h = self.visible_by_label[label]
        return (int(x + w / 2), int(y + h / 2))

    def pointer_to(self, label):
        x, y = self.center(label)
        run([MTOOL, "move", x, y])
        until(lambda: self.ws.pointer() == (x, y), timeout=1.0, step=0.1)

    def give_menu_bar(self, label, carry=False):
        """Make `label` the display the menu bar is on, which is what the
        workspace commands, `space switch` and `space_target = "focus"` all act
        on. First by focusing one of this run's windows on its shown desktop;
        failing that by clicking the middle of its menu bar, clear of the
        menus and the status items; and with `carry`, last of all by moving one
        of this run's windows onto the display and focusing it there (it then
        lives on that display's desktop until it is closed)."""
        uuid = self.uuid_of(label)
        if uuid is None:
            return False
        if self.ws.menu_bar_display() == uuid:
            return True
        shown = self.ws.current_space(uuid)
        for title in sorted(self.wins):
            found = self.find(title)
            if found and found["space"] == shown and found["active"]:
                self.focus(self.wins[title])
                if until(lambda: self.ws.menu_bar_display() == uuid, timeout=2.0):
                    return True
        b = self.bounds_by_label.get(label)
        if b:
            run([MTOOL, "click", int(b[0] + b[2] / 2), int(b[1] + 8)])
            if until(lambda: self.ws.menu_bar_display() == uuid, timeout=2.0):
                return True
        if carry:
            for title in sorted(self.wins):
                found = self.find(title)
                if not found or not found["active"] or found["space"] == shown:
                    continue
                if self.ws.current_space(self.display_of(found["space"]) or "") != found["space"]:
                    continue   # on a desktop nobody shows: there is nothing to carry
                win = self.wins[title]
                execute("display", "move-window", "--uuid", uuid, "--window-id", str(win.idx))
                if not until(lambda: (self.find(title) or {}).get("space") == shown, timeout=3):
                    continue
                self.focus(win)
                if until(lambda: self.ws.menu_bar_display() == uuid, timeout=2.0):
                    self.rec.note("carried %s onto display %s to give it the menu bar" % (title, label))
                    return True
        return False

    # ---- windows

    def find(self, title):
        """Where rift has a window: its desktop, its workspace index, whether
        that workspace is the active one, and rift's record of it. Asked of
        every desktop's workspaces, because `query windows` answers for one
        desktop's active workspace only and a window parked on another
        workspace is invisible to it."""
        for sid in self.order():
            for ws in query("workspaces", "--space-id", sid) or []:
                for w in ws.get("windows") or []:
                    if w.get("title") == title:
                        return {"space": sid, "workspace": ws.get("index"), "active": bool(ws.get("is_active")),
                                "workspace_name": ws.get("name"), "window": w}
        return None

    def launch(self, title, label, slot=0, size=(640, 420)):
        """One test window on `label`'s shown desktop, waited for until rift
        has it."""
        if self.swwin is None:
            self.swwin = build_swwin()
        x, y, w, h = self.visible_by_label[label]
        rect = (int(x + 60 + 90 * slot), int(y + 60 + 70 * slot), size[0], size[1])
        proc = subprocess.Popen([self.swwin, title] + [str(v) for v in rect], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        win = Win(title, proc)
        self.wins[title] = win
        found = until(lambda: self.find(title), timeout=12, step=0.3)
        if not found:
            return None
        win.wsid = found["window"].get("window_server_id")
        win.idx = (found["window"].get("id") or {}).get("idx")
        return found

    def focus(self, win):
        reply = execute("window", "focus", "--window-id", win.ident(), "--window-server-id", str(win.wsid))
        # mouse_follows_focus warps the pointer after the focus lands; a
        # pointer placed before the warp is overtaken by it.
        time.sleep(0.5)
        return reply.ok

    def tiled(self, title):
        found = self.find(title)
        return bool(found and found["window"].get("is_tiled"))

    def tile(self, title):
        """Tile one of this run's windows with the toggle, checked: the toggle
        acts on whatever is focused, and the developer's config floats every
        window until it is told otherwise."""
        win = self.wins[title]
        for _ in range(3):
            if self.tiled(title):
                return True
            self.focus(win)
            execute("window", "toggle-float")
            if until(lambda: self.tiled(title), timeout=2.0):
                return True
        return self.tiled(title)

    def close_all(self):
        """Every window this run opened, gone, and the apps with them."""
        for win in self.wins.values():
            if win.proc.poll() is None:
                win.proc.terminate()
        for win in self.wins.values():
            try:
                win.proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                win.proc.kill()
        gone = until(lambda: not any(self.find(t) for t in self.wins), timeout=8, step=0.5)
        self.wins = {}
        return bool(gone)

    def title_of(self, wsid):
        for t, w in self.wins.items():
            if w.wsid == wsid:
                return t
        return "other"

    def live(self, titles=None):
        """{title: window-server frame} of this run's windows on a shown desktop."""
        frames = self.ws.frames()
        out = {}
        for t, w in self.wins.items():
            if titles is not None and t not in titles:
                continue
            if w.wsid in frames:
                out[t] = frames[w.wsid]
        return out

    # ---- layouts

    def tree(self, sid, workspace=None, raw=False):
        """A desktop's layout as names: mode, leaf order and the shape of the
        containers, or None when rift has no layout to give for it. With
        `raw`, other harnesses' windows keep their own ids, for comparing a
        desktop with itself within one run."""
        args = ["layout", "--space-id", sid]
        if workspace is not None:
            args += ["--workspace-id", workspace]
        lay = query(*args)
        if not isinstance(lay, dict) or "container_tree" not in lay:
            return None
        by_id = {(w.pid, w.idx): t for t, w in self.wins.items()}

        def name_of(wid):
            key = ((wid or {}).get("pid"), (wid or {}).get("idx"))
            return by_id.get(key, "other:%s:%s" % key if raw else "other")

        def walk(node):
            if not isinstance(node, dict):
                return None
            if node.get("window_id"):
                return name_of(node["window_id"])
            kids = [k for k in (walk(c) for c in node.get("children") or []) if k is not None]
            return {"kind": node.get("layout_kind") or node.get("node_type"), "children": kids}

        leaves = []

        def collect(node):
            if isinstance(node, str):
                leaves.append(node)
            elif isinstance(node, dict):
                for c in node["children"]:
                    collect(c)

        shape = walk(lay.get("container_tree"))
        collect(shape)
        return {"mode": lay.get("mode"), "leaves": leaves, "shape": shape,
                "floating": sorted(name_of(w) for w in lay.get("floating_windows") or []),
                "tiled": sorted(name_of(w) for w in lay.get("tiled_windows") or [])}

    def workspaces(self, sid):
        """[(index, name, mode, active, [titles])] for one desktop."""
        out = []
        for ws in query("workspaces", "--space-id", sid) or []:
            titles = sorted(w.get("title") if (w.get("title") or "").startswith(PREFIX) else "other"
                            for w in ws.get("windows") or [])
            out.append((ws.get("index"), ws.get("name"), ws.get("layout_mode"), bool(ws.get("is_active")),
                        titles))
        return out

    def workspace_ids(self, sid):
        return [(ws.get("id"), ws.get("name"), bool(ws.get("is_active")))
                for ws in query("workspaces", "--space-id", sid) or []]

    def active_workspace(self, sid):
        for ws in query("workspaces", "--space-id", sid) or []:
            if ws.get("is_active"):
                return ws.get("index")
        return None

    # ---- normalising what rift says

    def words(self, text):
        """A reply with every desktop and window number in it replaced by this
        run's name for it, so that two runs compare. Only numbers in a place
        that names one -- "desktop 41", "space 41", SpaceId(41), "window 12" --
        since "1-based" and an index are numbers too."""
        if not text:
            return text
        spaces = dict((str(s), self.name(s)) for s in list(self.names) + list(self.found_names))
        windows = dict((str(w.wsid), t) for t, w in self.wins.items() if w.wsid is not None)

        def swap(m):
            table = windows if m.group(1).lower().startswith("window") else spaces
            return m.group(1) + table.get(m.group(2), m.group(2))

        return re.sub(r"((?:desktop|space|Space|SpaceId\(|window|Window)\s?)(\d+)", swap, text)

    def norm(self, value):
        """A trace payload with desktop ids and window ids as names."""
        if isinstance(value, dict):
            if "idx" in value and "pid" in value:
                return next((t for t, w in self.wins.items() if w.idx == value.get("idx")), "other window")
            return {k: self.norm(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.norm(v) for v in value]
        if isinstance(value, int) and not isinstance(value, bool):
            if value in self.names or value in self.found_names:
                return self.name(value)
            for t, w in self.wins.items():
                if w.wsid == value:
                    return t
                if w.pid == value:
                    return "pid of " + t
        return value

    def reply(self, r):
        out = {"code": r.code, "message": self.words(r.message())}
        notices = r.notices()
        if notices:
            out["notices"] = [self.words(n) for n in notices]
        return out

    # ---- the flight recorder

    def mark(self, label):
        self.marks.append((time.monotonic(), label))

    def trace(self):
        """What the reactor asked the scripting addition for during each marked
        command, from the always-on flight recorder: one dump, sliced by the
        recorder's own clock (its ring wraps, so never by line index)."""
        if not self.marks:
            return {}
        try:
            os.remove(TRACE_DUMP)
        except OSError:
            pass
        t_dump = time.monotonic()
        code, _, err = cli("execute", "trace", "dump", TRACE_DUMP, timeout=90)
        if code != 0 or not os.path.exists(TRACE_DUMP):
            self.rec.note("trace dump failed: %s" % err[:200])
            self.marks = []
            return {}
        entries = []
        with open(TRACE_DUMP, errors="replace") as fh:
            head = fh.readline()
            try:
                dumped_at = json.loads(head[len("Flight "):])["dumped_at_ms"]
            except (ValueError, KeyError):
                dumped_at = None
            for line in fh:
                if line.startswith("Sys ") and ('"sa_' in line):
                    try:
                        e = json.loads(line[4:])
                    except ValueError:
                        continue
                    entries.append((e.get("ms", 0), "sys", e.get("kind"), e.get("key"), e.get("answer")))
                elif line.startswith("Act ") and ('"sa_' in line or any(k in line for k in TRACE_ACTS)):
                    try:
                        e = json.loads(line[4:])
                    except ValueError:
                        continue
                    if e.get("kind") in TRACE_ACTS or str(e.get("kind", "")).startswith("sa_"):
                        entries.append((e.get("ms", 0), "act", e.get("kind"), json.dumps(e.get("detail")), None))
                elif line.startswith("Ev ") and '"Command"' in line[:40]:
                    ms, _, body = line[3:].partition(" ")
                    try:
                        entries.append((int(ms), "cmd", body.strip(), None, None))
                    except ValueError:
                        continue
        os.remove(TRACE_DUMP)
        out = {}
        if dumped_at is None:
            self.marks = []
            return out
        ring = lambda t: dumped_at - (t_dump - t) * 1000.0
        bounds = [(ring(t) - 30, label) for t, label in self.marks] + [(dumped_at, None)]
        for (lo, label), (hi, _) in zip(bounds, bounds[1:]):
            if label is None:
                continue
            got = []
            for ms, kind, what, key, answer in entries:
                if lo <= ms < hi - 30:
                    if kind == "sys":
                        got.append([what, self.norm(_loads(key)), _loads(answer)])
                    elif kind == "act":
                        got.append([what, self.norm(_loads(key))])
                    else:
                        kind = command_kind(what)
                        if not kind.startswith("autosave_layout"):
                            got.append(["command", kind])
            out.setdefault(label, []).extend(got)
        # The found desktops share one label; how many there were is the
        # sitting's, so they keep what was seen, not how often.
        for label in [l for l in out if l.endswith(".found")]:
            out[label] = [json.loads(v) for v in sorted(set(json.dumps(e, sort_keys=True) for e in out[label]))]
        self.marks = []
        return out


def command_kind(body):
    """A command event's variant path, `Reactor.SwitchToSpace`, without its
    payload: the payload carries pids and indices that change run to run."""
    value = _loads(body)
    path = []
    while isinstance(value, dict) and len(value) == 1:
        k, value = next(iter(value.items()))
        path.append(k)
    if isinstance(value, str):
        path.append(value)
    return ".".join(p for p in path if p != "Command") or "?"


def _loads(text):
    try:
        return json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return text


# Decision acts of other threads that bear on where a window or a desktop ends
# up: the follow-up focus after a window is sent to a desktop, the ghost rule
# untiling a hidden window, and the display record's own housekeeping.
TRACE_ACTS = ("focus_sent_window", "retake_focus_for_sent_window", "hidden_tile_untiled",
              "record_forget", "litter_noted", "litter_destroyed", "drag_space_sync")


# ------------------------------------------------------------------ desktops

# Seconds to leave Dock after a `space destroy` before the next space command.
# A `space create` 1.7 s after a destroy on the other display crashed Dock in
# the guest (SIGSEGV in the addition's __do_space_create_block_invoke, report
# Dock-2026-11-22-063311.ips): the create was made and never moved into place.
# That is a finding for the scripting-addition harness; crashing the shared
# guest's Dock on every run is not this harness's to do.
DESTROY_SETTLE = 2.5
# And after a config reload. Every Dock crash this harness has seen came from
# the first desktop create or destroy after the space_target = "focus" block
# (SIGSEGV reading 0x38 inside Dock's addSpace or removeSpace, called from the
# addition's blocks; Dock-2026-11-22-063311.ips, -084933.ips, -120603.ips and
# -120706.ips in the guest). This settle did not stop it, so it is the
# sequence rather than the reload's timing; it stays as a margin.
RELOAD_SETTLE = 5.0


def only_ours_on_screen(r):
    """Whether every desktop a display shows is one this run made: the state
    in which a `space destroy` aimed at the wrong desktop still destroys
    nothing of anyone else's."""
    return all(s in r.created for s in r.showing().values())


def show(r, sid, timeout=4.0):
    """Put a desktop on screen by its global index, quietly (no verdict)."""
    if sid is None or r.ws.current_space(r.display_of(sid) or "") == sid:
        return True
    n = r.index_of(sid)
    if n is None:
        return False
    execute("space", "switch-to", str(n))
    ok = until(lambda: r.ws.current_space(r.display_of(sid)) == sid, timeout=timeout)
    time.sleep(0.4)
    return bool(ok)


def create_desktop(r, key, name, expect, anchor, ref):
    """`space create`, judged against where the catalogue says it acts:
    `expect` is the display it should make the desktop on, `anchor` the
    desktop the new one should follow there, and the new one is shown."""
    rec = r.rec
    before = set(r.order())
    shown_before = r.showing()
    menu_bar_before = r.ws.menu_bar_display()
    r.mark(key)
    reply = execute("space", "create")
    new = until(lambda: [s for s in r.order() if s not in before], timeout=8, step=0.25)
    rec.trait(key + ".reply", r.reply(reply), ref=ref)
    if new:
        until(lambda: r.ws.current_space(r.display_of(new[0]) or "") == new[0], timeout=4)
    time.sleep(0.8)
    r.mark(None)
    if not new:
        rec.guard(key + ".made", False, ref=ref, detail="no desktop appeared: %s" % reply.message())
        return None
    for n, sid in enumerate(new):
        r.names[sid] = name if n == 0 else "%s-extra%d" % (name, n)
        r.created.append(sid)
        r.made.add(sid)
    sid = new[0]
    if len(new) > 1:
        rec.note("%s: %d desktops appeared, not one" % (key, len(new)))
    uuid = r.display_of(sid)
    until(lambda: r.ws.current_space(uuid) == sid, timeout=4)
    time.sleep(0.8)
    on = r.label(uuid)
    ids = dict(r.layout()).get(uuid, [])
    pos = ids.index(sid) if sid in ids else -1
    follows = r.name(ids[pos - 1]) if pos > 0 else None
    rec.guard(key + ".display", on == expect, value=on, ref=ref,
              detail="made on display %s, not %s" % (on, expect))
    # Made where the pointer was while the menu bar was elsewhere: the space
    # commands follow the pointer, which is what lets the cleanup go by it.
    if "pointer" in key and on == expect and menu_bar_before != r.uuid_of(expect):
        r.pointer_targets = True
    rec.guard(key + ".right-after", pos > 0 and ids[pos - 1] == anchor, value=follows, ref="SP-09",
              detail="follows %s, not %s" % (r.long(ids[pos - 1]) if pos > 0 else None, r.long(anchor)))
    rec.guard(key + ".shown", r.ws.current_space(uuid) == sid, value=r.name(r.ws.current_space(uuid)),
              ref="SP-09", detail="the new desktop is not the one its display shows")
    now = r.showing()
    rec.guard(key + ".other-displays", all(now.get(l) == s for l, s in shown_before.items() if l != on),
              value={l: r.name(s) for l, s in now.items()}, ref=ref,
              detail="another display changed desktop")
    rec.trait(key + ".topology", r.per_display(), ref=ref)
    r.settle_agreement(key + ".rift-agrees", ref)
    return sid


def destroy_desktop(r, key, expect_gone, ref):
    """`space destroy`, judged: `expect_gone` is the desktop the catalogue says
    it acts on. Only ever called while every desktop it could act on is one
    this run made (only_ours_on_screen), or while the pointer and the menu bar
    agree on the target, so that whichever rule the build follows, nothing of
    anyone else's goes."""
    rec = r.rec
    before = r.order()
    shown_before = r.showing()
    active_before = r.ws.active_space()
    neighbours = {}
    for uuid, ids in r.layout():
        if expect_gone in ids:
            i = ids.index(expect_gone)
            neighbours = {"left neighbour": ids[i - 1] if i > 0 else None,
                          "right neighbour": ids[i + 1] if i + 1 < len(ids) else None,
                          "first": ids[0], "last": ids[-1]}
    r.mark(key)
    reply = execute("space", "destroy")
    until(lambda: [s for s in before if s not in r.order()], timeout=8, step=0.25)
    time.sleep(DESTROY_SETTLE)
    r.mark(None)
    gone = [s for s in before if s not in r.order()]
    for s in gone:
        if s in r.created:
            r.created.remove(s)
    rec.trait(key + ".reply", r.reply(reply), ref=ref)
    rec.guard(key + ".target", gone == [expect_gone], value=[r.name(s) for s in gone], ref=ref,
              detail="destroyed %s, not %s" % ([r.long(s) for s in gone], r.long(expect_gone)))
    if gone == [expect_gone] and "pointer" in key and active_before != expect_gone:
        r.pointer_targets = True
    foreign = [s for s in gone if s not in r.made]
    if foreign:
        rec.guard(key + ".only-ours", False, value=[r.long(s) for s in foreign],
                  detail="a desktop this run did not make was destroyed; it cannot be put back")
    landed = {}
    for label, sid in r.showing().items():
        if shown_before.get(label) in gone:
            where_ = [k for k, v in neighbours.items() if v == sid]
            landed[label] = "%s (%s)" % ("/".join(where_), r.name(sid)) if where_ else r.name(sid)
            # SP-06 proper: the desktop landed on keeps the tree it had when
            # this run last saw it on screen, whosever desktop it is.
            seen = r.seen.get(sid)
            if seen is not None:
                now = until(lambda: r.tree(sid, raw=True), timeout=2)
                rec.guard(key + ".landed-kept-its-tree", now is not None and now == seen, ref="SP-06",
                          detail="%s was %s, now %s" % (r.long(sid), seen, now))
    rec.trait(key + ".landed-on", landed, ref="SP-06")
    r.settle_agreement(key + ".rift-agrees", ref)
    return gone


def destroy_ours(r, sid, tries=3):
    """destroy_ours_once, again after a Dock that crashed under it has its
    addition back: in the guest a destroy on the second display has crashed
    Dock (see RELOAD_SETTLE), and a run that gave up there left its desktop
    behind for the next harness."""
    for attempt in range(tries):
        if destroy_ours_once(r, sid):
            return True
        if sid not in r.order():
            return True
        until(lambda: sa_status()[0], timeout=20, step=1.0)
        time.sleep(3.0)
    return sid not in r.order()


def destroy_ours_once(r, sid):
    """Destroy one desktop this run made, at the end: shown on its display,
    the pointer and the menu bar both there, so `space_target` cannot matter,
    and nothing on it. Returns whether it went."""
    if sid not in r.order():
        return True
    uuid = r.display_of(sid)
    label = r.label(uuid)
    if any(r.find(t) and r.find(t)["space"] == sid for t in list(r.wins)):
        return False
    if not show(r, sid):
        return False
    r.pointer_to(label)
    r.give_menu_bar(label)
    if r.ws.active_space() != sid and not only_ours_on_screen(r) and not r.pointer_targets:
        # The menu bar is elsewhere and the other display shows someone
        # else's desktop: a build that ignores the pointer would destroy that.
        # Once this run has seen `space destroy` follow the pointer
        # (destroy.pointer-on-* passed), the pointer alone is safe to go by.
        return False
    before = r.order()
    execute("space", "destroy")
    until(lambda: sid not in r.order(), timeout=8, step=0.25)
    time.sleep(DESTROY_SETTLE)
    gone = [s for s in before if s not in r.order()]
    for s in gone:
        if s in r.created:
            r.created.remove(s)
    if any(s not in r.made for s in gone):
        r.rec.guard("leave-as-found.only-ours-destroyed", False, value=[r.long(s) for s in gone],
                    detail="cleanup destroyed a desktop this run did not make")
    return sid not in r.order()


def active_ids(r, label):
    for d in query("displays") or []:
        if d["uuid"] == r.uuid_of(label):
            return d.get("active_space_ids") or []
    return []


def window_states(r, sid):
    """[(title, tiled, floating, has a slot)] of this run's windows rift lists on a desktop."""
    out = []
    for w in query("windows", "--space-id", sid) or []:
        t = w.get("title") or ""
        if t.startswith(PREFIX):
            out.append((t, bool(w.get("is_tiled")), bool(w.get("is_floating")),
                        w.get("layout_position") is not None))
    return sorted(out)


def arrange(r, sid, key):
    """Give a desktop an order its tree would never produce on its own -- the
    first and last windows swapped, as scripts/destroy-landing-test.py does --
    so that a tree rebuilt from scratch cannot pass for one that was kept."""
    t = until(lambda: (lambda x: x if x and len(x["leaves"]) >= 3 else None)(r.tree(sid)), timeout=4)
    if not t:
        r.rec.guard(key, False, detail="the desktop has fewer than three tiled windows to arrange")
        return None
    leaves = t["leaves"]
    a, b = r.wins[leaves[0]], r.wins[leaves[-1]]
    r.focus(a)
    execute("layout", "swap-windows", json.dumps({"pid": a.pid, "idx": a.idx}),
            json.dumps({"pid": b.pid, "idx": b.idx}))
    after = until(lambda: (lambda x: x if x and x["leaves"] != leaves else None)(r.tree(sid)), timeout=3)
    r.rec.guard(key, after is not None, value=after["leaves"] if after else leaves,
                detail="swap-windows did not reorder the tree")
    return after


def switch_check(r, key, n, sid, ref="SP-07", mark=None):
    """`space switch-to n`, which must put `sid` on screen on its own display
    and leave every other display alone."""
    rec = r.rec
    uuid = r.display_of(sid)
    label = r.label(uuid)
    before = r.showing()
    r.mark(mark or key)
    reply = execute("space", "switch-to", str(n))
    until(lambda: r.ws.current_space(uuid) == sid, timeout=4)
    time.sleep(0.4)
    r.mark(None)
    now = r.showing()
    if now.get(label) == sid:
        r.seen[sid] = r.tree(sid, raw=True)
    rec.guard(key + ".shown", now.get(label) == sid, value=r.name(now.get(label)), ref=ref,
              detail="index %d showed %s on %s, not %s" % (n, r.long(now.get(label)), label, r.long(sid)))
    rec.guard(key + ".other-displays", all(now.get(l) == s for l, s in before.items() if l != label),
              value={l: r.name(s) for l, s in sorted(now.items())}, ref=ref,
              detail="another display changed desktop")
    rec.trait(key + ".reply", r.reply(reply), ref="SP-13")
    rec.trait(key + ".already-shown", before.get(label) == sid, ref="SP-13")
    r.settle_agreement(key + ".rift-agrees", ref)


def switch_all(r, key, ids):
    """switch_check for every desktop in `ids`: this run's own by name, and
    the found ones as one entry, so that a sitting with another number of
    leftover desktops records the same keys."""
    found = []
    for sid in ids:
        if sid in r.names:
            switch_check(r, "%s.%s" % (key, r.name(sid)), r.index_of(sid), sid)
        else:
            found.append(sid)
    if not found:
        return
    probe = Recording("found")
    real, r.rec = r.rec, probe
    try:
        for sid in found:
            switch_check(r, "%s.%s" % (key, r.long(sid)), r.index_of(sid), sid, mark=key + ".found")
    finally:
        r.rec = real
    for part in ("shown", "other-displays", "rift-agrees"):
        bad = [(k, e.get("detail", "")) for k, e in probe.entries.items()
               if k.endswith("." + part) and not e["ok"]]
        r.rec.guard("%s.found.%s" % (key, part), not bad, value=len(found), ref="SP-07",
                    detail="; ".join("%s: %s" % b for b in bad))
    replies = sorted(set(json.dumps(e["value"], sort_keys=True) for k, e in probe.entries.items()
                         if k.endswith(".reply")))
    r.rec.trait(key + ".found.replies", [json.loads(v) for v in replies], ref="SP-13")
    shown = sorted(set(str(e["value"]) for k, e in probe.entries.items() if k.endswith(".already-shown")))
    r.rec.trait(key + ".found.already-shown", shown, ref="SP-13")


# ------------------------------------------------------------------ the spaces group

SPACE_WINDOWS = ("sw-s1", "sw-s2", "sw-s3")


def group_spaces(r):
    rec = r.rec
    if r.uuid_of("B") is None:
        rec.skip("spaces", "only one display; the group needs the guest's second display", "SP-07")
        return
    rift_order = [s for d in query("displays") or [] for s in d.get("space_ids") or []]
    rec.trait("start.rift-orders-like-the-window-server", rift_order == r.order(), ref="SP-07")

    # ---- a desktop of our own on A, made where the pointer is (SP-08, SP-09)
    r.pointer_to("A")
    land = create_desktop(r, "create.pointer-on-A", "land", "A", r.shown("A"), "SP-08")
    if land is None:
        raise Abort("space create made no desktop to work on")
    for slot, title in enumerate(SPACE_WINDOWS):
        found = r.launch(title, "A", slot=slot)
        rec.guard("windows.%s.opened-on-land" % title, bool(found and found["space"] == land),
                  value=r.name(found["space"]) if found else None,
                  detail="the window opened on another desktop, or rift never listed it")
        if not found:
            raise Abort("%s never reached rift" % title)
    if not rec.guard("windows.tiled", all(r.tile(t) for t in SPACE_WINDOWS),
                     detail="the toggle did not tile every test window"):
        raise Abort("could not tile the test windows")
    arrange(r, land, "windows.arranged")

    # ---- space switch-to N counts every display's desktops (SP-07, SP-13)
    order = r.order()
    switch_all(r, "switch-to", order)
    before = r.showing()
    reply = execute("space", "switch-to", str(len(order) + 1))
    time.sleep(1.5)
    rec.guard("switch-to.past-the-end.nothing-moved", r.showing() == before,
              value={l: r.name(s) for l, s in sorted(r.showing().items())}, ref="SP-13",
              detail="an index past the last desktop changed what a display shows")
    rec.trait("switch-to.past-the-end.reply", r.reply(reply), ref="SP-13")
    reply = execute("space", "switch-to", "0")
    rec.guard("switch-to.zero.refused", reply.code != 0, value=reply.code, ref="SP-07",
              detail="index 0 was accepted")
    rec.pinned("switch-to.zero.reply", r.reply(reply), ref="SP-07")
    show(r, land)
    show(r, r.found["showing"]["B"])

    # ---- space switch <direction> steps the menu bar's display (inventory)
    if not r.give_menu_bar("A"):
        rec.skip("switch", "could not put the menu bar on display A")
    else:
        ids = dict(r.layout())[r.uuid_of("A")]
        for step, direction in enumerate(("right", "right", "left", "left", "left", "up", "right"), 1):
            if r.ws.menu_bar_display() != r.uuid_of("A"):
                r.give_menu_bar("A")
            cur = r.shown("A")
            pos = ids.index(cur)
            want = {"right": ids[min(pos + 1, len(ids) - 1)], "left": ids[max(pos - 1, 0)]}.get(direction, cur)
            r.mark("switch.%d-%s" % (step, direction))
            reply = execute("space", "switch", direction)
            if want != cur:
                until(lambda: r.shown("A") == want, timeout=3)
            time.sleep(1.2)
            r.mark(None)
            got = r.shown("A")
            rec.guard("switch.%d-%s" % (step, direction), got == want,
                      value=[ids.index(cur) - ids.index(land), ids.index(got) - ids.index(land) if got in ids else None],
                      detail="from %s went to %s, not %s" % (r.long(cur), r.long(got), r.long(want)))
            rec.trait("switch.%d-%s.reply" % (step, direction), r.reply(reply))
        show(r, land)
    rec.trait("switch-to.trace", r.trace(), ref="SP-13")

    # ---- restore-departure on a desktop no display ever left (inventory)
    r.give_menu_bar("A")
    reply = execute("space", "restore-departure")
    rec.guard("restore-departure.says-there-is-none", reply.code != 0, value=reply.code,
              detail="restore-departure reported success on a desktop no departure recorded")
    rec.pinned("restore-departure.reply", r.reply(reply))

    # ---- a desktop of our own on B, made where the pointer is, not where
    # the menu bar is (SP-08)
    r.give_menu_bar("A")
    r.pointer_to("B")
    made_b = create_desktop(r, "create.pointer-on-B", "made-B", "B", r.shown("B"), "SP-08")
    if made_b is not None:
        # Global numbering across displays: B's desktops follow all of A's.
        switch_all(r, "switch-to.B-side", dict(r.layout())[r.uuid_of("B")])
        show(r, made_b)
        show(r, land)
        deactivate_checks(r, land, made_b)
        for t in SPACE_WINDOWS:
            r.tile(t)
        arrange(r, land, "windows.re-arranged")

    # ---- space destroy lands without carrying a layout over (SP-06, SP-08)
    show(r, land)
    kept, kept_frames = r.tree(land), stable(lambda: r.live(list(SPACE_WINDOWS)), settle=0.8)
    r.pointer_to("A")
    made_a = create_desktop(r, "create.pointer-on-A-again", "made-A", "A", land, "SP-09")
    if made_a is not None and made_b is not None and only_ours_on_screen(r):
        r.pointer_to("A")
        destroy_desktop(r, "destroy.pointer-on-A", made_a, "SP-08")
        landing_check(r, "destroy.pointer-on-A", land, kept, kept_frames)
    elif made_a is not None:
        rec.skip("destroy.pointer-on-A", "not every shown desktop is ours, so a misaimed destroy could "
                 "take someone else's", "SP-08")

    # ---- space_target = "focus": the menu bar's display, whatever the pointer
    # is over (SP-08)
    if made_b is not None:
        r.config.install(["space-target-focus.toml"], "focus-target", ref="SP-08")
        show(r, land)
        show(r, made_b)
        kept, kept_frames = r.tree(land), stable(lambda: r.live(list(SPACE_WINDOWS)), settle=0.8)
        r.give_menu_bar("A")
        r.pointer_to("B")
        active = r.ws.active_space()
        rec.trait("create.focus-target.menu-bar-on", r.label(r.display_of(active)), ref="SP-08")
        made_f = create_desktop(r, "create.focus-target", "made-F", r.label(r.display_of(active)), active,
                                "SP-08")
        if made_f is not None and only_ours_on_screen(r):
            r.pointer_to("B")
            active = r.ws.active_space()
            rec.trait("destroy.focus-target.menu-bar-on", r.label(r.display_of(active)), ref="SP-08")
            if active in (made_f, made_b):
                destroy_desktop(r, "destroy.focus-target", active, "SP-08")
                if active == made_f:
                    landing_check(r, "destroy.focus-target", land, kept, kept_frames)
            else:
                rec.skip("destroy.focus-target", "the menu bar is on neither desktop this run made", "SP-08")
        r.config.restore("focus-target.restored")
        # And with the pointer back in charge, B's own desktop goes.
        if made_b in r.order() and only_ours_on_screen(r):
            r.give_menu_bar("A")
            r.pointer_to("B")
            destroy_desktop(r, "destroy.pointer-on-B", made_b, "SP-08")

    # ---- space move-window N [--follow] (SP-10)
    move_checks(r, land)

    # ---- desktops moved within a display and across, as Mission Control does
    desktop_moves(r, land)

    # ---- every check above, proved able to fail
    spaces_self_proof(r, land)

    # ---- query layout answers for shown desktops only (inventory, IC-10)
    hidden = [s for s in r.order() if s not in r.showing().values()]
    shown_now = sorted(set(r.showing().values()))
    answers = lambda ids: sorted(set("%s:%s" % (r.name(s), r.tree(s) is not None) for s in ids))
    rec.trait("query-layout.shown", answers(shown_now))
    rec.trait("query-layout.hidden", answers(hidden))
    rec.guard("query-layout.answers-for-shown", all(r.tree(s) is not None for s in shown_now if s in r.made),
              detail="query layout gave nothing for a desktop a display is showing")


SA_SOCKET = "/tmp/rift-sa_%s.socket" % os.environ.get("USER", "vm")


def sa_move_space_after(space, after):
    """The addition's SPACE_MOVE, spoken over its socket: what a Mission
    Control drag of a desktop ends in, and the drag itself cannot be scripted
    (chaos.sa_move_space_after, scripts/desktop-move-test.py)."""
    import socket
    import struct
    body = bytes([0x05]) + struct.pack("<QQQ?", space, after, 0, False)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5)
    try:
        sock.connect(SA_SOCKET)
        sock.sendall(struct.pack("<h", len(body)) + body)
        while sock.recv(64):
            pass
    except OSError:
        return False
    finally:
        sock.close()
    return True


def desktop_moves(r, land):
    """scripts/desktop-move-test.py's moves, with rift running and judged
    through rift: an empty desktop of this run's moved behind the first of its
    display, then onto the other display and home again. After each, rift's
    `query displays` has to follow the window server, and `space switch-to`
    has to count the new order. That test stops rift and walks Dock's own
    order with ctrl-arrows; Dock's model is the scripting-addition harness's."""
    rec = r.rec
    show(r, land)
    r.pointer_to("A")
    mover = create_desktop(r, "create.for-desktop-moves", "made-X", "A", r.shown("A"), "SP-09")
    if mover is None:
        rec.skip("desktop-move", "no desktop to move", "SP-07")
        return
    show(r, land)
    a_uuid, b_uuid = r.uuid_of("A"), r.uuid_of("B")

    def ids(uuid):
        return dict(r.layout()).get(uuid, [])

    def gone():
        if mover not in r.order():
            rec.note("made-X vanished on its own after a move (macOS reaping an empty desktop?)")
            r.created = [s for s in r.created if s != mover]
            return True
        return False

    before = ids(a_uuid)
    first = before[0]
    want = [first, mover] + [s for s in before[1:] if s != mover]
    sa_move_space_after(mover, first)
    until(lambda: ids(a_uuid) == want, timeout=5)
    if gone():
        return
    rec.guard("desktop-move.within-A.window-server", ids(a_uuid) == want, value=r.per_display().get("A"),
              ref="SP-07", detail="the addition did not reorder A's desktops as asked")
    # Ten seconds, not four: a reorder within a display brings no space change
    # with it, and whether rift catches up on its own is the question.
    t0 = time.monotonic()
    agreed = r.settle_agreement("desktop-move.within-A.rift-agrees", "SP-07", timeout=10.0)
    took = time.monotonic() - t0
    rec.trait("desktop-move.within-A.rift-caught-up",
              "within 2s" if agreed and took < 2 else "within 10s" if agreed else "not in 10s", ref="SP-07")
    switch_check(r, "desktop-move.within-A.switch-to", r.index_of(mover), mover)
    show(r, land)

    anchor = r.shown("B")
    sa_move_space_after(mover, anchor)
    until(lambda: mover in ids(b_uuid), timeout=5)
    if gone():
        return
    rec.guard("desktop-move.to-B.window-server", mover in ids(b_uuid), value=r.per_display(), ref="SP-04",
              detail="the addition did not move made-X onto display B")
    r.settle_agreement("desktop-move.to-B.rift-agrees", "SP-04")
    time.sleep(2.0)
    rec.trait("desktop-move.to-B.two-seconds-on", r.per_display(), ref="SP-04")
    switch_check(r, "desktop-move.to-B.switch-to", r.index_of(mover), mover)
    show(r, anchor)
    sa_move_space_after(mover, land)
    until(lambda: mover in ids(a_uuid), timeout=5)
    if gone():
        return
    rec.guard("desktop-move.home.window-server", mover in ids(a_uuid), value=r.per_display(), ref="SP-04",
              detail="the addition did not bring made-X back to display A")
    r.settle_agreement("desktop-move.home.rift-agrees", "SP-04")
    rec.trait("desktop-move.home.topology", r.per_display(), ref="SP-04")


def layout_summary(r, lay):
    if not isinstance(lay, dict):
        return None
    by_id = {(w.pid, w.idx): t for t, w in r.wins.items()}
    names = lambda ws: sorted(by_id.get(((w or {}).get("pid"), (w or {}).get("idx")), "other") for w in ws or [])
    tree = lay.get("container_tree") or {}
    return {"mode": lay.get("mode"), "tree-children": len(tree.get("children") or []),
            "tiled": names(lay.get("tiled_windows")), "floating": names(lay.get("floating_windows"))}


def activation_log(offset):
    return [m.group(1) == "true" for m in re.finditer(
        r"Space activation toggled by the user.*?was_enabled=(true|false)", log_since(offset))]


def deactivate_checks(r, land, made_b):
    """SP-11, as the two-display guest can see it.

    The tile key's refusal ("rift is not managing this space ... hands it
    back") is given only when no desktop on screen is managed. With the other
    display's desktop still managed, the key goes to the layout engine
    instead, so that case is recorded as a trait and the refusal is checked
    with both displays' desktops handed back -- B's being one this run made.
    """
    rec = r.rec
    show(r, land)
    show(r, made_b)
    if not r.give_menu_bar("A") or r.ws.active_space() != land:
        rec.skip("toggle-activated", "could not put the menu bar on display A while it shows land", "SP-11")
        return
    r.focus(r.wins["sw-s1"])
    offset = log_size()
    reply = execute("space", "toggle-activated")
    off = until(lambda: land not in active_ids(r, "A"), timeout=3)
    rec.guard("toggle-activated.land-off.unmanaged", bool(off),
              value=[r.name(s) for s in active_ids(r, "A")], ref="SP-11",
              detail="land is still among display A's active_space_ids")
    rec.trait("toggle-activated.land-off.reply", r.reply(reply), ref="SP-11")
    rec.trait("toggle-activated.land-off.layout", layout_summary(r, query("layout", "--space-id", land)),
              ref="SP-11")
    rec.trait("toggle-activated.land-off.windows", window_states(r, land), ref="SP-11")
    before = window_states(r, land)
    reply = execute("window", "toggle-float")
    time.sleep(0.8)
    after = window_states(r, land)
    rec.trait("toggle-activated.land-off.tile-key", {"reply": r.reply(reply), "changed": after != before},
              ref="SP-11")
    # The catalogue's guarantee has no "unless another display's desktop is
    # managed", and the developer runs two displays: the key must be refused
    # here too, and must not change the window.
    rec.guard("toggle-activated.land-off.tile-key-refused",
              reply.code != 0 and "toggle-activated" in reply.message() and after == before,
              value=reply.code, ref="SP-11",
              detail="with the other display's desktop managed, the tile key on the deactivated desktop "
              "answered %r and %s the window" % (reply.message(), "changed" if after != before else "left"))
    both = False
    if r.give_menu_bar("B") and r.ws.active_space() == made_b:
        reply = execute("space", "toggle-activated")
        both = bool(until(lambda: made_b not in active_ids(r, "B"), timeout=3))
        rec.guard("toggle-activated.both-off.unmanaged", both,
                  value=[r.name(s) for s in active_ids(r, "B")], ref="SP-11",
                  detail="made-B is still among display B's active_space_ids")
        if r.give_menu_bar("A"):
            reply = execute("window", "toggle-float")
            rec.guard("toggle-activated.both-off.tile-key-refused",
                      reply.code != 0 and "toggle-activated" in reply.message(), value=reply.code, ref="SP-11",
                      detail="the tile key on an unmanaged desktop did not fail naming the way back: %r"
                      % reply.message())
            rec.pinned("toggle-activated.both-off.tile-key-reply", r.reply(reply), ref="SP-11")
            rec.pinned("toggle-activated.both-off.balance-reply", r.reply(execute("layout", "balance")),
                       ref="SP-11")
        if r.give_menu_bar("B") and r.ws.active_space() == made_b and made_b not in active_ids(r, "B"):
            execute("space", "toggle-activated")
            rec.guard("toggle-activated.made-B-on.managed",
                      bool(until(lambda: made_b in active_ids(r, "B"), timeout=3)), ref="SP-11",
                      detail="made-B did not come back among display B's active_space_ids")
    else:
        rec.skip("toggle-activated.both-off", "could not put the menu bar on display B", "SP-11")
    show(r, land)
    if not r.give_menu_bar("A") or r.ws.active_space() != land:
        # The toggle acts on the menu bar's desktop; sent anywhere else it
        # would hand back a desktop that is managed.
        rec.guard("toggle-activated.land-on.managed", False, ref="SP-11",
                  detail="could not put the menu bar back on land to re-activate it")
        return
    reply = execute("toggle-space-activated")
    on = until(lambda: land in active_ids(r, "A"), timeout=3)
    rec.guard("toggle-activated.land-on.managed", bool(on), value=[r.name(s) for s in active_ids(r, "A")],
              ref="SP-11", detail="land did not come back among display A's active_space_ids")
    said = r.reply(reply)
    rec.pinned("toggle-activated.land-on.reply", said, ref="SP-11")
    rec.guard("toggle-activated.land-on.deprecation-notice",
              any("deprecated" in n for n in said.get("notices", [])), value=said.get("notices"),
              detail="the deprecated top-level spelling no longer says so")
    time.sleep(1.0)
    rec.trait("toggle-activated.land-on.windows", window_states(r, land), ref="SP-11")
    toggles = activation_log(offset)
    rec.guard("toggle-activated.logged", len(toggles) == (4 if both else 2), value=toggles, ref="SP-11",
              detail="expected one INFO line per toggle, saying whether the desktop was enabled")


def landing_check(r, key, land, kept, kept_frames):
    """SP-06: the desktop a destroy lands on keeps its own tree, and the window
    server shows its windows where they were."""
    rec = r.rec
    if kept is None:
        rec.skip(key + ".kept-its-tree", "no tree was read before the destroy", "SP-06")
        return
    # A remap from the destroyed desktop would ride on the next snapshot.
    time.sleep(1.5)
    show(r, land)
    now = until(lambda: r.tree(land), timeout=3)
    same = bool(now) and (now["leaves"], now["mode"], now["shape"]) == (kept["leaves"], kept["mode"], kept["shape"])
    rec.guard(key + ".kept-its-tree", same, value=now["leaves"] if now else None, ref="SP-06",
              detail="land was %s in %s, now %s" % (kept["leaves"], kept["mode"], now and (now["leaves"], now["mode"])))
    want = {t: f for t, f in kept_frames.items() if t in kept["leaves"]}
    got = until(lambda: (lambda f: f if all(t in f and close(f[t], want[t]) for t in want) else None)(r.live(list(want))),
                timeout=3) or r.live(list(want))
    rec.guard(key + ".frames-kept", all(t in got and close(got[t], want[t]) for t in want),
              value=None, ref="SP-06",
              detail="window server frames moved: %s -> %s" % (want, got))


def close(a, b, tol=2):
    return a is not None and b is not None and all(abs(x - y) <= tol for x, y in zip(a, b))


def where(r, title):
    found = r.find(title)
    return found["space"] if found else None


def move_checks(r, land):
    """SP-10: `space move-window N [--follow]` through the scripting addition,
    for a tiled window, a followed one, and a floating one moved within its
    display and across to the other."""
    rec = r.rec
    show(r, land)
    r.pointer_to("A")
    dest = create_desktop(r, "create.for-moves", "made-M", "A", land, "SP-09")
    if dest is None:
        rec.skip("move-window", "no desktop to move windows to", "SP-10")
        return
    show(r, land)
    a_bounds = r.bounds_by_label["A"]

    s1 = r.wins["sw-s1"]
    leaves = (r.tree(land) or {}).get("leaves", [])
    r.focus(s1)
    r.mark("move-window.tiled")
    reply = execute("space", "move-window", str(r.index_of(dest)))
    until(lambda: where(r, "sw-s1") == dest, timeout=5)
    time.sleep(0.8)
    r.mark(None)
    rec.guard("move-window.tiled.arrived", where(r, "sw-s1") == dest, value=r.name(where(r, "sw-s1")),
              ref="SP-10", detail="the window is not on the desktop it was sent to")
    rec.guard("move-window.tiled.display-stayed", r.shown("A") == land, value=r.name(r.shown("A")),
              ref="SP-10", detail="without --follow the display left its desktop")
    left = (r.tree(land) or {}).get("leaves", [])
    rec.guard("move-window.tiled.tree-left-in-order", left == [l for l in leaves if l != "sw-s1"], value=left,
              ref="SP-10", detail="land's remaining windows changed order: %s -> %s" % (leaves, left))
    rec.trait("move-window.tiled.reply", r.reply(reply), ref="SP-10")
    state = (r.find("sw-s1") or {}).get("window") or {}
    rec.trait("move-window.tiled.state-there", [bool(state.get("is_tiled")), bool(state.get("is_floating"))],
              ref="SP-10")

    s2 = r.wins["sw-s2"]
    r.focus(s2)
    r.mark("move-window.follow")
    reply = execute("space", "move-window", str(r.index_of(dest)), "--follow")
    until(lambda: where(r, "sw-s2") == dest and r.shown("A") == dest, timeout=5)
    time.sleep(1.0)
    r.mark(None)
    rec.guard("move-window.follow.arrived", where(r, "sw-s2") == dest, value=r.name(where(r, "sw-s2")),
              ref="SP-10", detail="the window is not on the desktop it was sent to")
    rec.guard("move-window.follow.display-followed", r.shown("A") == dest, value=r.name(r.shown("A")),
              ref="SP-10", detail="--follow did not take the display to the window's new desktop")
    rec.trait("move-window.follow.reply", r.reply(reply), ref="SP-10")
    rec.trait("move-window.follow.tree-there", r.tree(dest), ref="SP-10")
    rec.trait("move-window.follow.states-there", window_states(r, dest), ref="SP-10")
    live = r.live(["sw-s1", "sw-s2"])
    rec.guard("move-window.follow.on-screen",
              len(live) == 2 and all(share_on(f, a_bounds) >= 0.97 for f in live.values()),
              value=sorted(live), ref="SP-10", detail="window server frames: %s" % live)

    show(r, land)
    s3 = r.wins["sw-s3"]
    r.focus(s3)
    execute("window", "toggle-float")
    until(lambda: ((r.find("sw-s3") or {}).get("window") or {}).get("is_floating"), timeout=3)
    time.sleep(0.8)
    f0 = r.live(["sw-s3"]).get("sw-s3")
    r.focus(s3)
    r.mark("move-window.float")
    reply = execute("space", "move-window", str(r.index_of(dest)))
    until(lambda: where(r, "sw-s3") == dest, timeout=5)
    time.sleep(0.5)
    r.mark(None)
    show(r, dest)
    f1 = until(lambda: r.live(["sw-s3"]).get("sw-s3"), timeout=3)
    rec.guard("move-window.float.arrived", where(r, "sw-s3") == dest, value=r.name(where(r, "sw-s3")),
              ref="SP-10", detail="the float is not on the desktop it was sent to")
    rec.guard("move-window.float.on-its-display", f1 is not None and share_on(f1, a_bounds) >= 0.97,
              value=None, ref="SP-10", detail="the float came out at %s, not on display A %s" % (f1, a_bounds))
    rec.trait("move-window.float.moved-by", [b - a for a, b in zip(f0, f1)] if f0 and f1 else None, ref="SP-10")
    rec.guard("move-window.float.still-floating",
              bool(((r.find("sw-s3") or {}).get("window") or {}).get("is_floating")), ref="SP-10",
              detail="the float did not arrive floating")
    rec.trait("move-window.float.reply", r.reply(reply), ref="SP-10")

    b_desktop = r.shown("B")
    r.focus(s3)
    r.mark("move-window.float-across")
    reply = execute("space", "move-window", str(r.index_of(b_desktop)))
    until(lambda: where(r, "sw-s3") == b_desktop, timeout=5)
    time.sleep(1.2)
    r.mark(None)
    f2 = r.live(["sw-s3"]).get("sw-s3")
    shares = {l: round(share_on(f2, b), 2) for l, b in r.bounds_by_label.items() if b} if f2 else {}
    rec.guard("move-window.float-across.arrived", where(r, "sw-s3") == b_desktop,
              value=r.name(where(r, "sw-s3")), ref="SP-10", detail="the float is not on B's desktop")
    rec.guard("move-window.float-across.on-a-display", bool(shares) and max(shares.values()) >= 0.97,
              value=None, ref="SP-10", detail="the float is at %s, on no display %s" % (f2, shares))
    rec.trait("move-window.float-across.shares", shares, ref="SP-10")
    rec.trait("move-window.float-across.reply", r.reply(reply), ref="SP-10")
    r.focus(s3)
    execute("space", "move-window", str(r.index_of(dest)))
    rec.guard("move-window.float-across.came-back", bool(until(lambda: where(r, "sw-s3") == dest, timeout=5)),
              ref="SP-10", detail="could not send the float back from B's desktop")

    beyond = len(r.order()) + 5
    r.give_menu_bar("A")
    reply = execute("space", "move-window", str(beyond))
    said = r.reply(reply)
    said["message"] = re.sub(r"\b%d\b" % beyond, "<index>", reply.message())
    rec.guard("move-window.past-the-end.refused", reply.code != 0, value=reply.code, ref="SP-10",
              detail="moving to a desktop that does not exist reported success")
    rec.pinned("move-window.past-the-end.reply", said, ref="SP-10")
    reply = execute("space", "move-window", "0")
    rec.guard("move-window.zero.refused", reply.code != 0, value=reply.code, ref="SP-10",
              detail="index 0 was accepted")
    rec.pinned("move-window.zero.reply", r.reply(reply), ref="SP-10")
    rec.trait("trace.moves", r.trace(), ref="SP-10")


# ------------------------------------------------------------------ the workspaces group

WS_TILED = ("sw-w1", "sw-w2", "sw-w3")
WS_FLOAT = "sw-float"
WS_ALL = WS_TILED + (WS_FLOAT,)
FIXTURE_NAMES = ["1", "sw-two", "sw-three", "sw-four"]


def command_space(r):
    """The desktop rift's workspace commands act on: the one shown on the
    display rift calls the active context (the menu bar's)."""
    for d in query("displays") or []:
        if d.get("is_active_context"):
            return d.get("space")
    return None


def ws_exec(r, home, *args):
    """A workspace command, sent only while `home` is the desktop rift's
    workspace commands act on. Sent anywhere else it switches, re-lays-out or
    destroys another harness's workspace, which no cleanup could put back."""
    if command_space(r) != home:
        show(r, home)
        if not r.give_menu_bar(r.label(r.display_of(home))) or command_space(r) != home:
            raise Abort("ws-home stopped being the command desktop (it is %s) before `workspace %s`"
                        % (r.long(command_space(r)), " ".join(args)))
    return execute("workspace", *args)


def ws_go(r, home, index):
    """Quietly put `home` on workspace `index`; with auto back-and-forth on, a
    switch to the workspace already active goes elsewhere, so only switch when
    it is not."""
    if r.active_workspace(home) != index:
        ws_exec(r, home, "switch", str(index))
        until(lambda: r.active_workspace(home) == index, timeout=3)
        time.sleep(0.4)
    return r.active_workspace(home) == index


def ws_step(r, home, key, args, want, ref="inventory"):
    """One workspace command that must leave `home` on workspace `want`."""
    before = r.active_workspace(home)
    reply = ws_exec(r, home, *args)
    if want != before:
        until(lambda: r.active_workspace(home) == want, timeout=3)
    time.sleep(0.6)
    got = r.active_workspace(home)
    r.rec.guard(key, got == want, value=[before, got], ref=ref,
                detail="`workspace %s` from %s went to %s, not %s" % (" ".join(args), before, got, want))
    if not reply.ok:
        r.rec.trait(key + ".reply", r.reply(reply), ref=ref)
    return got


def step_expect(cur, count, direction, occupied, skip_empty, no_wrap):
    """Where next/prev should land, from the settings' documentation rather
    than from the code: one step at a time, wrapping unless prevent_wrapping,
    passing over empty workspaces when skip_empty, and staying put when there
    is nowhere to go."""
    i = cur
    for _ in range(count):
        if direction > 0:
            if i + 1 < count:
                i += 1
            elif not no_wrap:
                i = 0
            else:
                return cur
        else:
            if i > 0:
                i -= 1
            elif not no_wrap:
                i = count - 1
            else:
                return cur
        if not skip_empty or occupied[i]:
            return i
    return cur


def occupancy(r, home):
    return [bool(w[4]) for w in r.workspaces(home)]


def membership(r, home):
    return {w[1]: w[4] for w in r.workspaces(home)}


def corner(r, frame):
    """Where a parked window sits, relative to display A's bottom corners."""
    if frame is None:
        return None
    x, y, w, h = frame
    bx, by, bw, bh = r.bounds_by_label["A"]
    if x >= bx + bw - 3:
        return ["right of A", x - (bx + bw), y - (by + bh)]
    if x + w <= bx + 3:
        return ["left of A", x + w - bx, y - (by + bh)]
    return ["over A", x - bx, y - by]


def hidden_check(r, key, titles, ref="inventory"):
    """An inactive workspace's windows are parked off screen, with no more than
    a 3 px sliver showing on any display -- read from the window server, not
    from rift's record of where it put them."""
    bounds = r.all_bounds()
    want = list(titles)
    frames = until(lambda: (lambda f: f if all(t in f and parked(f[t], bounds) for t in want) else None)(
        r.live(want)), timeout=3) or r.live(want)
    for t in want:
        f = frames.get(t)
        r.rec.guard("%s.%s" % (key, t), f is not None and parked(f, bounds), value=corner(r, f), ref=ref,
                    detail="%s is at %s, not parked off every display" % (t, f))


def rift_frame(r, title):
    """rift's own record of a window's frame, to set beside the window
    server's when the two disagree: whether rift thinks it put it back."""
    f = ((r.find(title) or {}).get("window") or {}).get("frame") or {}
    o, sz = f.get("origin", {}), f.get("size", {})
    return [round(o.get("x", 0)), round(o.get("y", 0)), round(sz.get("width", 0)), round(sz.get("height", 0))] \
        if f else None


def shown_check(r, key, want, ref="inventory"):
    """Windows coming back onto the screen exactly where they were."""
    frames = until(lambda: (lambda f: f if all(t in f and close(f[t], want[t]) for t in want) else None)(
        r.live(list(want))), timeout=3) or r.live(list(want))
    for t, w in sorted(want.items()):
        got = frames.get(t)
        r.rec.guard("%s.%s" % (key, t), close(got, w), value=None, ref=ref,
                    detail="%s came back at %s, was %s (rift's record says %s)" % (t, got, w, rift_frame(r, t)))


def focus_memory(r, home, key, last_used):
    """preserve_focus_per_workspace: arriving back on workspace 0, after the
    tiled sw-w3 and then the float were focused there, focuses the float (the
    window last used) with it on, and sw-w3 (the workspace's own selection,
    which a float never takes) with it off."""
    ws_go(r, home, 0)
    r.focus(r.wins["sw-w3"])
    r.focus(r.wins[WS_FLOAT])
    ws_go(r, home, 1)
    ws_go(r, home, 0)
    want = WS_FLOAT if last_used else "sw-w3"
    focused = stable(lambda: [w.get("title") for w in query("windows", "--space-id", home) or []
                              if w.get("is_focused")], settle=0.8, timeout=4) or []
    r.rec.guard(key, focused == [want], value=focused, ref="inventory",
                detail="arriving back focused %s, not %s" % (focused, want))


def launch_watched(r, title, label):
    """Launch a window and watch the window server while rift files it: how
    many samples showed it on screen before it was parked, if it ever was."""
    if r.swwin is None:
        r.swwin = build_swwin()
    x, y, _, _ = r.visible_by_label[label]
    proc = subprocess.Popen([r.swwin, title, str(int(x + 400)), str(int(y + 300)), "640", "420"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    win = Win(title, proc)
    r.wins[title] = win
    samples, found, deadline = [], None, time.monotonic() + 12
    while time.monotonic() < deadline:
        samples.append(r.ws.frames())
        if found is None:
            found = r.find(title)
            if found:
                win.wsid = found["window"].get("window_server_id")
                win.idx = (found["window"].get("id") or {}).get("idx")
                deadline = min(deadline, time.monotonic() + 1.5)
        time.sleep(0.05)
    bounds = r.all_bounds()
    seen = sum(1 for s in samples if win.wsid in s and not parked(s[win.wsid], bounds))
    return found, {"samples": len(samples), "on-screen": seen}


def group_workspaces(r):
    rec = r.rec
    crowded = {r.long(s): len(ws) for s, ws in r.found["workspaces"].items() if len(ws) != 1}
    if crowded:
        rec.skip("workspaces", "desktops with other than one workspace at the start (%s), whose extra "
                 "workspaces the fixture's names would rename for good" % crowded)
        return
    default_mode = (r.config.effective.get("settings") or {}).get("layout", {}).get("mode", "traditional")

    # ---- a desktop of our own, so no other harness's windows share its trees
    r.pointer_to("A")
    home = create_desktop(r, "ws.setup", "ws-home", "A", r.shown("A"), "SP-09")
    if home is None:
        raise Abort("space create made no desktop for the workspace checks")
    rec.trait("ws.home.before-fixture", r.workspaces(home))
    active_id_before = [w[0] for w in r.workspace_ids(home) if w[2]]

    # ---- the fixture: four named workspaces, a layout rule, app rules
    r.config.install(["workspaces.toml"], "ws.fixture")
    grown = {}
    for s in r.order():
        grown.setdefault(r.name(s), set()).add(json.dumps([[w[1], w[2]] for w in r.workspaces(s)]))
    rec.trait("ws.fixture.every-desktop", {n: sorted(json.loads(v) for v in vs) for n, vs in grown.items()})
    listed = r.workspaces(home)
    names = [w[1] for w in listed]
    rec.guard("ws.fixture.names", sorted(names) == sorted(FIXTURE_NAMES), value=sorted(names),
              ref="inventory", detail="query workspaces does not list the names the config gives: %s" % names)
    # The reload re-sorts each desktop's workspaces by their slotmap keys
    # (`update_settings`: `workspaces.sort_unstable()`), and a key reused from
    # a destroyed workspace can sort before the desktop's own: the names then
    # land on other indices, and the active workspace itself can move. Whether
    # it happens depends on what rift destroyed before, so this is a guard
    # that fails in some sittings and not others, and every check after it
    # goes by the order found, not by the config's.
    rec.guard("ws.fixture.order", names == FIXTURE_NAMES, value=names, ref="inventory",
              detail="the config names index 0..3 %s; rift has them as %s" % (FIXTURE_NAMES, names))
    ids_after = [w[0] for w in r.workspace_ids(home)]
    rec.guard("ws.fixture.active-kept-its-place",
              bool(active_id_before) and active_id_before[0] in ids_after and ids_after.index(active_id_before[0]) == 0,
              value=ids_after.index(active_id_before[0]) if active_id_before and active_id_before[0] in ids_after else None,
              ref="inventory", detail="the reload moved the desktop's own workspace off index 0")
    by_name = {w[1]: w[2] for w in listed}
    want_modes = {n: ("stack" if n == "sw-three" else default_mode) for n in FIXTURE_NAMES}
    rec.guard("ws.fixture.modes", by_name == want_modes, value=by_name, ref="inventory",
              detail="the workspace rule naming sw-three did not set its mode, or the others are not in the "
              "default %s" % default_mode)
    # Index 0 active, whatever the reload did, so the rest starts from one place.
    ws_go(r, home, 0)
    for slot, t in enumerate(WS_ALL):
        found = r.launch(t, "A", slot=slot)
        rec.guard("ws.open.%s" % t, bool(found and found["space"] == home and found["workspace"] == 0),
                  value=[r.name(found["space"]), found["workspace"]] if found else None,
                  detail="the window did not open on ws-home's workspace 0")
        if not found:
            raise Abort("%s never reached rift" % t)
    states = {t: (r.find(t) or {}).get("window") or {} for t in WS_ALL}
    rec.guard("ws.open.rules-applied", all(states[t].get("is_tiled") for t in WS_TILED)
              and bool(states[WS_FLOAT].get("is_floating")),
              value={t: [bool(s.get("is_tiled")), bool(s.get("is_floating"))] for t, s in states.items()},
              detail="the fixture's app rules did not tile the three and float the fourth")
    if not r.give_menu_bar("A") or command_space(r) != home:
        raise Abort("rift's workspace commands would not act on ws-home (command space %s)"
                    % r.long(command_space(r)))
    until(lambda: len(r.live(WS_ALL)) == len(WS_ALL), timeout=4)
    shown = stable(lambda: r.live(WS_ALL), settle=0.8)
    rec.trait("ws.open.tree", r.tree(home))

    # ---- an inactive workspace's windows are parked, and come back exactly
    ws_step(r, home, "ws.switch.to-1", ["switch", "1"], 1)
    hidden_check(r, "ws.switch.to-1.parked", WS_ALL)
    rec.trait("ws.switch.to-1.query-windows",
              sorted(w.get("title") for w in query("windows", "--space-id", home) or []))
    rec.trait("ws.switch.to-1.layout", r.tree(home))
    ws_step(r, home, "ws.switch.to-0", ["switch", "0"], 0)
    shown_check(r, "ws.switch.to-0.restored", shown)

    # ---- the checks above, each aimed wrong once
    self_proof(r, "ws.selftest", [
        ("switch", lambda: ws_step(r, home, "switch", ["switch", "0"], 1)),
        ("parked", lambda: hidden_check(r, "parked", ["sw-w1"])),
        ("frames", lambda: shown_check(r, "frames", {t: (f[0] + 50,) + tuple(f[1:]) for t, f in shown.items()})),
    ])

    # ---- move-window: without --follow, with it, and by window id
    leaves = (r.tree(home) or {}).get("leaves", [])
    r.focus(r.wins["sw-w1"])
    reply = ws_exec(r, home, "move-window", "1")
    until(lambda: (r.find("sw-w1") or {}).get("workspace") == 1, timeout=3)
    rec.guard("ws.move.no-follow.arrived", (r.find("sw-w1") or {}).get("workspace") == 1,
              value=(r.find("sw-w1") or {}).get("workspace"), detail="sw-w1 is not on workspace 1")
    rec.guard("ws.move.no-follow.stayed", r.active_workspace(home) == 0, value=r.active_workspace(home),
              detail="without --follow the desktop left workspace 0")
    hidden_check(r, "ws.move.no-follow.parked", ["sw-w1"])
    left = (r.tree(home) or {}).get("leaves")
    rec.guard("ws.move.no-follow.tree-left-in-order", left == [l for l in leaves if l != "sw-w1"], value=left,
              detail="workspace 0's other windows changed order: %s -> %s" % (leaves, left))
    rec.trait("ws.move.no-follow.reply", r.reply(reply))
    r.focus(r.wins["sw-w2"])
    reply = ws_exec(r, home, "move-window", "2", "--follow")
    until(lambda: (r.find("sw-w2") or {}).get("workspace") == 2 and r.active_workspace(home) == 2, timeout=3)
    time.sleep(0.6)
    rec.guard("ws.move.follow.arrived", (r.find("sw-w2") or {}).get("workspace") == 2,
              value=(r.find("sw-w2") or {}).get("workspace"), detail="sw-w2 is not on workspace 2")
    rec.guard("ws.move.follow.followed", r.active_workspace(home) == 2, value=r.active_workspace(home),
              detail="--follow did not switch to workspace 2")
    rec.trait("ws.move.follow.tree-there", r.tree(home))
    f = until(lambda: r.live(["sw-w2"]).get("sw-w2"), timeout=2)
    rec.guard("ws.move.follow.on-screen", f is not None and share_on(f, r.bounds_by_label["A"]) >= 0.97,
              value=None, detail="sw-w2 is at %s after following it" % (f,))
    hidden_check(r, "ws.move.follow.parked", ["sw-w1", "sw-w3", WS_FLOAT])
    wf = r.wins[WS_FLOAT]
    ws_exec(r, home, "move-window", "1", str(wf.idx))
    rec.guard("ws.move.by-id.there", bool(until(lambda: (r.find(WS_FLOAT) or {}).get("workspace") == 1, 3)),
              value=(r.find(WS_FLOAT) or {}).get("workspace"), detail="the float did not go to workspace 1 by id")
    ws_exec(r, home, "move-window", "0", str(wf.idx))
    rec.guard("ws.move.by-id.back", bool(until(lambda: (r.find(WS_FLOAT) or {}).get("workspace") == 0, 3)),
              value=(r.find(WS_FLOAT) or {}).get("workspace"), detail="the float did not come back by id")
    ws_step(r, home, "ws.move.home-again", ["switch", "0"], 0)
    shown_check(r, "ws.move.float-kept-its-frame", {WS_FLOAT: shown[WS_FLOAT]} if WS_FLOAT in shown else {})
    rec.trait("ws.membership.after-moves", membership(r, home))

    # ---- next, prev (wrapping), skip_empty, last, back and forth
    count = len(r.workspaces(home))
    cur = r.active_workspace(home)
    steps = [("next", 1)] * 4 + [("prev", -1)] * 2
    for n, (verb, d) in enumerate(steps, 1):
        cur = ws_step(r, home, "ws.nav.%d-%s" % (n, verb), [verb],
                      step_expect(cur, count, d, occupancy(r, home), False, False))
    ws_go(r, home, 0)
    cur = 0
    for n, (verb, d) in enumerate([("next", 1), ("next", 1), ("next", 1), ("prev", -1)], 1):
        cur = ws_step(r, home, "ws.skip-empty.%d-%s" % (n, verb), [verb, "true"],
                      step_expect(cur, count, d, occupancy(r, home), True, False))
    ws_go(r, home, 0)
    ws_step(r, home, "ws.last.to-1", ["switch", "1"], 1)
    ws_step(r, home, "ws.last.back", ["last"], 0)
    ws_step(r, home, "ws.last.forth", ["last"], 1)
    ws_go(r, home, 0)
    ws_step(r, home, "ws.switch.current-is-no-op", ["switch", "0"], 0)
    ws_step(r, home, "ws.switch.past-the-end-is-no-op", ["switch", "9"], 0)

    # ---- layout modes, per workspace
    mode = lambda i: r.workspaces(home)[i][2]
    for n, (args, want) in enumerate([(["bsp", "stack"], "stack"), (["bsp", "stack"], "bsp"),
                                      (["traditional", "scrolling"], "traditional"),
                                      (["traditional", "scrolling"], "scrolling")], 1):
        ws_exec(r, home, "toggle-layout", *args)
        until(lambda: mode(0) == want, timeout=3)
        rec.guard("ws.toggle-layout.%d" % n, mode(0) == want, value=mode(0),
                  detail="toggle-layout %s gave %s, not %s" % (" ".join(args), mode(0), want))
    ws_exec(r, home, "set-layout", default_mode)
    ws_exec(r, home, "set-layout", "--workspace-id", "1", "master_stack")
    until(lambda: mode(1) == "master_stack", timeout=3)
    listed = r.workspaces(home)
    modes = [w[2] for w in listed]
    want = ["master_stack" if i == 1 else ("stack" if w[1] == "sw-three" else default_mode)
            for i, w in enumerate(listed)]
    rec.guard("ws.set-layout.per-workspace", modes == want, value=[[w[1], w[2]] for w in listed],
              detail="set-layout --workspace-id 1 did not change workspace 1 alone: %s, wanted %s" % (modes, want))
    ws_exec(r, home, "set-layout", "--workspace-id", "1", default_mode)
    reply = ws_exec(r, home, "set-layout", "bogus")
    rec.guard("ws.set-layout.unknown-mode-refused", reply.code != 0, value=reply.code,
              detail="an unknown layout mode was accepted")
    rec.pinned("ws.set-layout.unknown-mode-reply", r.reply(reply))
    before = [w[2] for w in r.workspaces(home)]
    reply = ws_exec(r, home, "set-layout", "--workspace-id", "9", "stack")
    rec.guard("ws.set-layout.missing-workspace-changes-nothing", [w[2] for w in r.workspaces(home)] == before,
              value=[w[2] for w in r.workspaces(home)], detail="set-layout on workspace 9 changed a mode")
    rec.trait("ws.set-layout.missing-workspace-reply", r.reply(reply))
    rec.trait("ws.toggle-layout.one-mode-reply", r.reply(ws_exec(r, home, "toggle-layout", default_mode)))

    # ---- app rules file a new window by workspace index and by name
    ws_go(r, home, 0)
    # The index rule is judged by index and the name rule by name: which
    # index carries which name is not fixed (see ws.fixture.names).
    for t, key, want in (("sw-rule-index", "workspace", 2), ("sw-rule-name", "workspace_name", "sw-four")):
        found, flash = launch_watched(r, t, "A")
        rec.guard("ws.rules.%s.filed" % t, bool(found and found["space"] == home and found[key] == want),
                  value=[r.name(found["space"]), found["workspace_name"]] if found else None, ref="inventory",
                  detail="the rule did not put the window on ws-home's workspace %r" % (want,))
        # The app activates itself as it starts, and rift follows an
        # activation to another workspace when real input preceded it; whether
        # the desktop stays put is recorded, not demanded.
        rec.trait("ws.rules.%s.active-workspace-after" % t, r.active_workspace(home))
        ws_go(r, home, 0)
        hidden_check(r, "ws.rules.%s.parked" % t, [t])
        rec.trait("ws.rules.%s.on-screen-while-filed" % t, flash)
    rec.trait("ws.membership.after-rules", membership(r, home))
    # Filed to a workspace that has never been shown, the window has no tree
    # to join yet ("No active layout for workspace ... not added to tree" in
    # the log); its workspace coming forward is when the rule's `floating =
    # false` has to take effect.
    for t in ("sw-rule-index", "sw-rule-name"):
        filed_on = (r.find(t) or {}).get("workspace")
        if filed_on is None:
            rec.skip("ws.rules.%s.tiled-when-shown" % t, "the window is on no workspace of ws-home")
            continue
        ws_go(r, home, filed_on)
        tiled = until(lambda: ((r.find(t) or {}).get("window") or {}).get("is_tiled"), timeout=3)
        f = until(lambda: r.live([t]).get(t), timeout=2)
        rec.guard("ws.rules.%s.tiled-when-shown" % t, bool(tiled), ref="WL-13",
                  value=[bool(((r.find(t) or {}).get("window") or {}).get(k)) for k in ("is_tiled", "is_floating")],
                  detail="the rule tiles it, but on its workspace it is neither in the tree nor shown as such")
        rec.guard("ws.rules.%s.on-screen-when-shown" % t,
                  f is not None and share_on(f, r.bounds_by_label["A"]) >= 0.97, ref="inventory",
                  detail="%s is at %s with its workspace shown" % (t, f))
    ws_go(r, home, 0)

    # ---- focus memory, with preserve_focus_per_workspace on
    focus_memory(r, home, "ws.focus-memory.on", last_used=True)

    # ---- the other value of every navigation setting
    r.config.install(["workspaces.toml", "workspaces-variant.toml"], "ws.variant")
    ws_go(r, home, count - 1)
    ws_step(r, home, "ws.no-wrap.next-at-the-end", ["next"], count - 1)
    ws_go(r, home, 0)
    ws_step(r, home, "ws.no-wrap.prev-at-the-start", ["prev"], 0)
    ws_go(r, home, 1)
    ws_step(r, home, "ws.no-wrap.skip-empty", ["next", "true"],
            step_expect(1, count, 1, occupancy(r, home), True, True))
    ws_go(r, home, 0)
    ws_step(r, home, "ws.back-and-forth.to-1", ["switch", "1"], 1)
    ws_step(r, home, "ws.back-and-forth.current-goes-back", ["switch", "1"], 0)
    focus_memory(r, home, "ws.focus-memory.off", last_used=False)

    # ---- create and destroy (SP-14)
    ws_go(r, home, 0)
    reply = ws_exec(r, home, "create")
    until(lambda: len(r.workspaces(home)) == count + 1, timeout=3)
    listed = r.workspaces(home)
    rec.guard("ws.create.appended", len(listed) == count + 1, value=len(listed), ref="SP-14",
              detail="workspace create did not add one workspace")
    if len(listed) == count + 1:
        rec.pinned("ws.create.name", re.sub(r"\d+", "N", listed[-1][1]), ref="SP-14")
        rec.trait("ws.create.mode", listed[-1][2], ref="SP-14")
        rec.trait("ws.create.active-after", r.active_workspace(home), ref="SP-14")
    ws_go(r, home, 2)
    r.focus(r.wins["sw-w2"])
    ws_exec(r, home, "move-window", str(count), "--follow")
    until(lambda: r.active_workspace(home) == count, timeout=3)
    reply = ws_exec(r, home, "destroy")
    until(lambda: len(r.workspaces(home)) == count, timeout=3)
    time.sleep(0.6)
    rec.guard("ws.destroy.windows-to-left-neighbour", (r.find("sw-w2") or {}).get("workspace") == count - 1,
              value=(r.find("sw-w2") or {}).get("workspace"), ref="SP-14",
              detail="the destroyed workspace's window did not go to its left-hand neighbour")
    rec.guard("ws.destroy.neighbour-active", r.active_workspace(home) == count - 1,
              value=r.active_workspace(home), ref="SP-14", detail="the neighbour is not the active workspace")
    f = until(lambda: r.live(["sw-w2"]).get("sw-w2"), timeout=2)
    rec.guard("ws.destroy.window-on-screen", f is not None and share_on(f, r.bounds_by_label["A"]) >= 0.97,
              ref="SP-14", detail="the rehomed window is at %s (rift's record says %s)"
              % (f, rift_frame(r, "sw-w2")))
    ws_step(r, home, "ws.destroy.last-forgets-it", ["last"], count - 1, ref="SP-14")
    ws_go(r, home, 0)
    first = [t for t in r.workspaces(home)[0][4] if t.startswith(PREFIX)]
    ws_exec(r, home, "destroy")
    until(lambda: len(r.workspaces(home)) == count - 1, timeout=3)
    time.sleep(0.6)
    listed = r.workspaces(home)
    rec.trait("ws.destroy.first.names", [w[1] for w in listed], ref="SP-14")
    rec.guard("ws.destroy.first.windows-to-right-neighbour",
              bool(first) and all((r.find(t) or {}).get("workspace") == 0 for t in first),
              value=membership(r, home), ref="SP-14",
              detail="the first workspace's windows did not go to the one on its right")
    while len(r.workspaces(home)) > 1:
        n = len(r.workspaces(home))
        ws_go(r, home, n - 1)
        ws_exec(r, home, "destroy")
        if not until(lambda: len(r.workspaces(home)) == n - 1, timeout=3):
            break
    reply = ws_exec(r, home, "destroy")
    time.sleep(1.0)
    rec.guard("ws.destroy.never-the-last", len(r.workspaces(home)) == 1, value=len(r.workspaces(home)),
              ref="SP-14", detail="the desktop's last workspace was destroyed")
    rec.trait("ws.destroy.never-the-last.reply", r.reply(reply), ref="SP-14")
    rec.guard("ws.destroy.every-window-kept", all(where(r, t) == home for t in r.wins), ref="SP-14",
              value=sorted(t for t in r.wins if where(r, t) == home),
              detail="a window was lost while its workspaces were destroyed")
    rec.guard("ws.destroy.layout-still-saves", save_probe(), ref="SP-14",
              detail="after the destroys the layout no longer validates; autosave would stop "
              "(memory autosave-dies-on-one-orphan-workspace)")
    r.config.restore("ws.restored")


# ------------------------------------------------------------------ as found, and back again

def save_probe():
    """Whether rift's layout still validates for saving, asked now rather than
    at the next autosave a minute away: `save-layout` to a scratch file runs
    the same validation, and one dangling workspace id fails all of it."""
    try:
        os.remove(SAVE_PROBE)
    except OSError:
        pass
    reply = execute("save-layout", SAVE_PROBE)
    ok = reply.ok and os.path.exists(SAVE_PROBE)
    try:
        os.remove(SAVE_PROBE)
    except OSError:
        pass
    return ok


def rift_pid():
    _, out, _ = run(["pgrep", "-x", "rift"])
    return out.split()[0] if out else None


def snapshot_found(r):
    return {
        "layout": r.layout(),
        "showing": r.showing(),
        "pointer": r.ws.pointer(),
        "menu_bar": r.label(r.ws.menu_bar_display() or ""),
        "workspaces": {sid: r.workspace_ids(sid) for sid in r.order()},
        "rift_pid": rift_pid(),
        "saves": save_probe(),
    }


def prune_workspaces(r):
    """The workspaces the fixture grew on every desktop this run did not make,
    destroyed one at a time and only while empty, until each desktop has
    exactly the workspaces it was found with, the same one active.

    A workspace command acts on the desktop the menu bar's display shows, so
    each desktop is shown, given the menu bar, and checked to be the command
    desktop before anything is switched; and each switch is checked to have
    landed on the workspace meant before that workspace is destroyed."""
    problems = []
    # The other displays first, while A still shows this run's own desktop:
    # its windows are what can carry the menu bar to a display with nothing
    # of this run's on it.
    a_uuid = r.uuid_of("A")
    for sid, found in sorted(r.found["workspaces"].items(), key=lambda kv: (r.display_of(kv[0]) == a_uuid, kv[0])):
        if sid not in r.order():
            continue
        keep = [w[0] for w in found]
        extra = [w for w in r.workspace_ids(sid) if w[0] not in keep]
        if not extra:
            continue
        label = r.label(r.display_of(sid))
        if not show(r, sid) or not r.give_menu_bar(label, carry=True) or command_space(r) != sid:
            problems.append("%s: could not make it the command desktop" % r.long(sid))
            continue
        for wid, name, _ in extra:
            ids = [w[0] for w in r.workspace_ids(sid)]
            if wid not in ids:
                continue
            execute("workspace", "switch", str(ids.index(wid)))
            if not until(lambda: any(w[0] == wid and w[2] for w in r.workspace_ids(sid)), timeout=3):
                problems.append("%s: could not switch to its workspace %s" % (r.long(sid), name))
                break
            if any(ws[4] for ws in r.workspaces(sid) if ws[3]):
                problems.append("%s: its workspace %s has windows; not destroyed" % (r.long(sid), name))
                break
            # Once more, straight before: a destroy sent while another
            # desktop is the command desktop destroys that one's workspace.
            if command_space(r) != sid:
                problems.append("%s: stopped being the command desktop" % r.long(sid))
                break
            execute("workspace", "destroy")
            if not until(lambda: wid not in [w[0] for w in r.workspace_ids(sid)], timeout=3):
                problems.append("%s: workspace %s would not go" % (r.long(sid), name))
                break
        was_active = [w[0] for w in found if w[2]]
        ids = [w[0] for w in r.workspace_ids(sid)]
        if was_active and was_active[0] in ids and r.active_workspace(sid) != ids.index(was_active[0]):
            execute("workspace", "switch", str(ids.index(was_active[0])))
            until(lambda: r.active_workspace(sid) == ids.index(was_active[0]), timeout=3)
    return problems


def leave_as_found(r):
    """Undo everything, after the verdicts, and prove it: the config, every
    window this run opened, every desktop it made, the workspaces the fixture
    grew, the desktop each display showed and the pointer. Returns whether the
    guest is back as it was found."""
    rec = r.rec
    key = "leave-as-found"
    if r.config is not None and r.config.dirty:
        r.config.restore(key)
    problems = None
    if r.group == "workspaces":
        # Before the windows close: one of them is the last way to give a
        # display with nothing on it the menu bar.
        problems = prune_workspaces(r)
    closed = r.close_all()
    rec.guard(key + ".windows-closed", closed, detail="a test window is still listed by rift")
    stray = run(["pgrep", "-f", os.path.join(STATE, "swwin-")])[1]
    rec.guard(key + ".no-test-apps", not stray, value=None, detail="swwin processes left: %s" % stray)
    apps = [a for a in query("applications") or [] if a.get("name") == "swwin"]
    rec.guard(key + ".rift-forgot-the-apps", bool(until(
        lambda: not [a for a in query("applications") or [] if a.get("name") == "swwin"], timeout=6)),
        value=len(apps), detail="rift still lists %d swwin app(s) after they quit" % len(apps))
    leftover = []
    for sid in reversed(list(r.created)):
        if not destroy_ours(r, sid):
            leftover.append(r.long(sid))
    rec.guard(key + ".desktops-destroyed", not leftover, value=leftover,
              detail="desktops this run made are still there: %s" % leftover)
    if problems is not None:
        rec.guard(key + ".workspaces-pruned", not problems, value=problems,
                  detail="; ".join(problems))
    for label, sid in sorted(r.found["showing"].items()):
        show(r, sid)
    if r.found.get("pointer"):
        run([MTOOL, "move"] + list(r.found["pointer"]))
    if r.found.get("menu_bar") in r.labels.values():
        r.give_menu_bar(r.found["menu_bar"])
        if r.found.get("pointer"):
            run([MTOOL, "move"] + list(r.found["pointer"]))
    rec.guard(key + ".desktops", r.layout() == r.found["layout"], value=None,
              detail="the desktops are not the ones found: %s, was %s" % (r.per_display(long=True), r.found["layout"]))
    rec.guard(key + ".shown", r.showing() == r.found["showing"],
              value=None,
              detail="a display shows another desktop than it did: %s" % {l: r.long(s) for l, s in sorted(r.showing().items())})
    now = {sid: r.workspace_ids(sid) for sid in r.order()}
    rec.guard(key + ".workspaces", now == r.found["workspaces"], value=None,
              detail="workspaces differ from the start: %s, was %s" % (now, r.found["workspaces"]))
    rec.guard(key + ".rift-same-process", rift_pid() == r.found["rift_pid"], value=None,
              detail="rift is not the process it was (pid %s, was %s): it crashed or was restarted"
              % (rift_pid(), r.found["rift_pid"]))
    if r.found["saves"]:
        rec.guard(key + ".layout-saves", save_probe(),
                  detail="the layout no longer validates for saving; autosave has stopped")
    if r.config is not None:
        rec.guard(key + ".config-unchanged", sha256(open(CONFIG, "rb").read()) == r.config.sha,
                  detail="config.toml is not the bytes found; the original is in %s" % STATE)
    return not [k for k in rec.failures() if k.startswith(key)]


# ------------------------------------------------------------------ the guest's run

DOCK_REPORTS = os.path.join(GHOME, "Library", "Logs", "DiagnosticReports")


def dock_reports():
    try:
        return set(f for f in os.listdir(DOCK_REPORTS) if f.startswith("Dock-") and f.endswith(".ips"))
    except OSError:
        return set()


def version():
    return run([RIFT, "--version"])[1].strip()


def dock_state():
    """Where the Dock is and whether it hides: other harnesses move it between
    runs, and it decides every display's visible frame."""
    out = {}
    for key in ("orientation", "autohide", "tilesize"):
        code, value, _ = run(["defaults", "read", "com.apple.dock", key])
        out[key] = value if code == 0 else None
    return out


def sa_status():
    code, out, err = run([RIFT, "sa", "status"], timeout=20)
    return code == 0 and "loaded and healthy" in out, (out or err).splitlines()[0] if (out or err) else ""


def restart_rift():
    """A fresh rift process for the run, the same binary. Every workspace the
    fixture grows and the prune destroys frees a slot in rift's workspace
    slotmap, and in a rift that has freed them a reload's new workspaces take
    reused keys: they sort out of the config's order and come up with no
    layout, so windows opened on them join no tree and are lost off screen
    after the next switch (see README, "What the current build fails"). The
    second workspaces run in one rift process cascades from that alone. Opt
    in (`--fresh-rift`): it is a restart of the guest's shared rift."""
    before = rift_pid()
    run(["launchctl", "kickstart", "-k", "gui/%d/rift-harness" % os.getuid()], timeout=60)
    until(lambda: rift_pid() and rift_pid() != before and query("displays"), timeout=40, step=1.0)
    until(lambda: sa_status()[0], timeout=40, step=1.0)
    time.sleep(4.0)
    return rift_pid() != before and bool(query("displays"))


def measure(group, fresh=False):
    """One group, start to finish, in the guest. Returns (recording, status)."""
    if fresh:
        say("restarting rift for a fresh workspace store: %s" % ("ok" if restart_rift() else "FAILED"))
    say(version())
    os.makedirs(STATE, exist_ok=True)
    note = ConfigGuard.recover()
    if note:
        say("  note %s" % note)
    r = Run(group)
    r.name_displays()
    if not r.labels:
        say("  no displays: is the guest locked, or rift stopped?")
        return None, 2
    for label in sorted(r.labels.values()):
        say("display %s: %s, visible %s" % (label, r.bounds_by_label[label], r.visible_by_label[label]))
    dock = dock_state()
    say("dock: %s" % dock)
    r.sa, sa_line = sa_status()
    say("scripting addition: %s" % sa_line)
    if not r.sa:
        say("  the scripting addition is not loaded: desktops cannot be made, moved or destroyed")
        return None, 2
    r.config = ConfigGuard(r.rec)
    r.found = snapshot_found(r)
    reports_before = dock_reports()
    say("found: %s, showing %s, menu bar on %s" % (
        r.per_display(long=True), {l: r.long(s) for l, s in sorted(r.found["showing"].items())}, r.found["menu_bar"]))
    if not r.found["saves"]:
        r.rec.note("the layout did not validate for saving before this run touched anything")
    meta = {
        "group": group,
        "rift": version(),
        "displays": {l: list(b) for l, b in sorted(r.bounds_by_label.items())},
        "visible": {l: list(v) for l, v in sorted(r.visible_by_label.items())},
        "dock": dock,
        "start": {"desktops": r.per_display(long=True),
                  "showing": {l: r.long(s) for l, s in sorted(r.found["showing"].items())}},
        "scripting_addition": sa_line,
        "macos": run(["sw_vers", "-productVersion"])[1],
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    # Each display on its first desktop, so that this run's desktops land in
    # the same place among the found ones whichever a display was showing.
    for uuid, ids in r.layout():
        if ids:
            show(r, ids[0])
    meta["canonical-start"] = {l: r.long(s) for l, s in sorted(r.showing().items())}
    status = 0
    try:
        if group == "spaces":
            group_spaces(r)
        elif group == "workspaces":
            group_workspaces(r)
        elif group == "live-selftest":
            live_selftest(r)
    except Abort as exc:
        r.rec.guard(group + ".completed", False, detail=str(exc))
    except Exception as exc:  # a fault in the harness, with where
        import traceback
        where_ = traceback.extract_tb(exc.__traceback__)[-4:]
        r.rec.guard(group + ".completed", False, detail="%s: %s at %s" % (
            type(exc).__name__, exc, " <- ".join("%s:%d" % (f.name, f.lineno) for f in reversed(where_))))
    finally:
        try:
            back = leave_as_found(r)
        except Exception as exc:
            back = False
            r.rec.guard("leave-as-found.ran", False, detail="%s: %s" % (type(exc).__name__, exc))
    crashed = sorted(dock_reports() - reports_before)
    # Not a guard: Dock crashing under the addition is the scripting-addition
    # harness's to judge. Said here so that a guard a crash took out is read
    # as that, not as rift.
    r.rec.trait("dock.crash-reports-during-run", len(crashed), ref="SA")
    if crashed:
        r.rec.note("Dock crashed during this run: %s in %s" % (", ".join(crashed), DOCK_REPORTS))
    meta["seconds"] = round(time.monotonic() - r.started)
    recording = {"meta": meta, "entries": r.rec.entries, "notes": r.rec.notes}
    failures = r.rec.failures()
    if not back:
        status = 3
        say("")
        say("!!! THE GUEST IS NOT AS IT WAS FOUND. What is left:")
        for k in failures:
            if k.startswith("leave-as-found"):
                say("!!!   %s: %s" % (k, r.rec.entries[k].get("detail", "")))
        say("!!! The original config is in %s; desktops this run made are named in the lines above." % STATE)
    elif failures:
        status = 1
    say("")
    say("%s: %d entries, %d guard(s) failed, %ds" % (group, len(r.rec.entries), len(failures), meta["seconds"]))
    for k in failures:
        say("  FAILED %s -- %s" % (k, r.rec.entries[k].get("detail", "")))
    return recording, status


def keep_copy(recording):
    out = os.path.join(STATE, "recordings", recording["meta"]["rift"].replace("rift ", ""))
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, recording["meta"]["group"] + ".json"), "w") as fh:
        fh.write(jdump(recording))
    return out


def emit(recording):
    say(BEGIN)
    print(json.dumps(recording, sort_keys=True), flush=True)
    say(END)


# ------------------------------------------------------------------ comparing two builds

REGRESSION, KNOWN, UNMEASURED, REVIEW = "REGRESSION", "STILL FAILING", "NOT MEASURED", "REVIEW"
SEVERITY = (REGRESSION, KNOWN, UNMEASURED, REVIEW)


def short(value, limit=160):
    text = json.dumps(value, sort_keys=True)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def compare(base, cur):
    """Every difference between a baseline recording and a new one of the same
    group, as findings: (class, key, what, catalogue ref). None and a reason
    when the two cannot be compared at all."""
    bm, cm = base["meta"], cur["meta"]
    if bm.get("group") != cm.get("group"):
        return None, "different groups: %s and %s" % (bm.get("group"), cm.get("group"))
    if bm.get("displays") != cm.get("displays"):
        return None, ("the display set differs, so every position and frame would: baseline %s, now %s"
                      % (bm.get("displays"), cm.get("displays")))
    findings = []
    if bm.get("dock") != cm.get("dock") or bm.get("visible") != cm.get("visible"):
        findings.append((REVIEW, "geometry", "the Dock or a visible frame differs (dock %s, baseline %s; "
                         "visible %s, baseline %s): frames and parked positions below may differ for that "
                         "alone" % (cm.get("dock"), bm.get("dock"), cm.get("visible"), bm.get("visible")), None))
    if bm.get("start") != cm.get("start"):
        findings.append((REVIEW, "start", "the guest started elsewhere (%s, baseline %s); entries naming "
                         "desktops by position shift with it" % (short(cm.get("start")), short(bm.get("start"))),
                         None))
    be, ce = base["entries"], cur["entries"]
    for key in sorted(set(be) | set(ce)):
        b, c = be.get(key), ce.get(key)
        ref = (c or b).get("ref")
        if c is None:
            findings.append((UNMEASURED, key, "measured in the baseline, absent now", ref))
            continue
        if c["kind"] == "skipped":
            if b is None or b["kind"] != "skipped":
                findings.append((UNMEASURED, key, "skipped now: %s" % c.get("why"), ref))
            continue
        if c["kind"] == "guard" and not c["ok"]:
            if b is not None and b.get("kind") == "guard" and not b.get("ok"):
                findings.append((KNOWN, key, "failed in the baseline too: %s" % c.get("detail", ""), ref))
            else:
                findings.append((REGRESSION, key, "fails now: %s" % c.get("detail", ""), ref))
            continue
        if b is None:
            findings.append((REVIEW, key, "new: %s" % short(c.get("value")), ref))
            continue
        if b["kind"] == "skipped":
            findings.append((REVIEW, key, "measured now, skipped in the baseline (%s)" % b.get("why"), ref))
            continue
        if b.get("kind") == "guard" and not b.get("ok"):
            findings.append((REVIEW, key, "passes now, failed in the baseline", ref))
            continue
        if c.get("value") != b.get("value"):
            cls = REGRESSION if c["kind"] == "pinned" else REVIEW
            findings.append((cls, key, "was %s, now %s" % (short(b.get("value")), short(c.get("value"))), ref))
    return findings, None


def report(group, findings):
    if not findings:
        say("%s: no differences from the baseline" % group)
        return 0
    say("%s: %d finding(s)" % (group, len(findings)))
    for cls in SEVERITY:
        rows = [f for f in findings if f[0] == cls]
        if not rows:
            continue
        say("  %s (%d)" % (cls, len(rows)))
        for _, key, what, ref in rows:
            say("    %s%s: %s" % (key, " [%s]" % ref if ref else "", what))
    if any(f[0] in (REGRESSION, KNOWN) for f in findings):
        return 1
    if any(f[0] == UNMEASURED for f in findings):
        return 2
    return 0


def newest_baseline(against=None):
    if against:
        return against
    if not os.path.isdir(BASELINES):
        return None
    best, when = None, ""
    for d in os.listdir(BASELINES):
        meta = os.path.join(BASELINES, d, "meta.json")
        if os.path.exists(meta):
            with open(meta) as fh:
                recorded = json.load(fh).get("recorded", "")
            if recorded > when:
                best, when = os.path.join(BASELINES, d), recorded
    return best


def load_baseline(directory, group):
    path = os.path.join(directory, group + ".json")
    if not os.path.exists(path):
        return None
    with open(path) as fh:
        return json.load(fh)


def check_against(recording, against=None):
    directory = newest_baseline(against)
    if not directory:
        say("no baseline to compare with in %s" % BASELINES)
        return 2
    group = recording["meta"]["group"]
    base = load_baseline(directory, group)
    if base is None:
        say("the baseline %s has no %s recording" % (directory, group))
        return 2
    say("comparing %s (%s) with the baseline %s (%s)" % (
        group, recording["meta"]["rift"], os.path.basename(directory), base["meta"]["rift"]))
    findings, refusal = compare(base, recording)
    if refusal:
        say("refusing to compare: %s" % refusal)
        return 2
    return report(group, findings)


# ------------------------------------------------------------------ proving it can fail

def pick(entries, kind, prefer, ok=None):
    keys = [k for k, e in sorted(entries.items()) if e["kind"] == kind and (ok is None or e.get("ok") == ok)]
    for pattern in prefer:
        for k in keys:
            if re.search(pattern, k):
                return k
    return keys[0] if keys else None


def selftest_offline(against=None):
    """Lay wrong expectations into copies of the newest baseline -- the build
    under test answering otherwise -- and demand that the comparison flags
    each one as what it is, and flags nothing in an unchanged copy."""
    directory = newest_baseline(against)
    if not directory:
        say("selftest: no baseline to work from in %s" % BASELINES)
        return 2
    say("selftest against %s" % directory)
    results = []
    for group in GROUPS:
        base = load_baseline(directory, group)
        if base is None:
            say("  %s: no recording in the baseline; skipped" % group)
            continue
        e = base["entries"]
        # A guard the build failed when the baseline was taken is reported
        # as still failing by every comparison; that is not a miss.
        known = set(k for k, v in e.items() if v["kind"] == "guard" and not v["ok"])
        expected_noise = lambda f: f[0] == KNOWN and f[1] in known
        cases = []
        k = pick(e, "guard", [r"switch-to\.B.*\.shown$", r"\.parked\.", r"\.shown$"], ok=True)
        if k:
            cases.append(("a guarded outcome now fails", k, REGRESSION,
                          lambda c, k=k: c["entries"][k].update(ok=False, detail="selftest: wrong desktop")))
        k = pick(e, "guard", [r"\.parked\.", r"kept-its-tree", r"\.arrived$"], ok=True)
        if k:
            cases.append(("a guard failing in the baseline too is told apart", k, KNOWN,
                          lambda c, k=k: c["entries"][k].update(ok=False)))
        k = pick(e, "pinned", [r"tile-key-reply", r"\.reply$", r"\.name"])
        if k:
            cases.append(("a pinned value changes", k, REGRESSION,
                          lambda c, k=k: c["entries"][k].update(value="selftest: something else")))
        k = pick(e, "trait", [r"landed-on", r"\.corner", r"moved-by", r"\.reply$"])
        if k:
            cases.append(("a recorded trait changes", k, REVIEW,
                          lambda c, k=k: c["entries"][k].update(value=["selftest"])))
        k = pick(e, "guard", [r"on-its-display", r"restored\.", r"\.target$"], ok=True)
        if k:
            cases.append(("a measurement goes missing", k, UNMEASURED,
                          lambda c, k=k: c["entries"].pop(k)))
        for name, key, want, mutate in cases:
            cur = copy.deepcopy(base)
            if want == KNOWN:
                base_used = copy.deepcopy(base)
                base_used["entries"][key].update(ok=False)
                mutate(cur)
            else:
                base_used = base
                mutate(cur)
            findings, refusal = compare(base_used, cur)
            got = [f for f in findings or [] if f[1] == key]
            others = [f for f in findings or [] if f[1] != key and not expected_noise(f)]
            ok = refusal is None and len(got) == 1 and got[0][0] == want and not others
            results.append(ok)
            say("  %s %s: %s on %s -> %s" % ("caught" if ok else "MISSED", group, name, key,
                                              got[0][0] if got else refusal or "nothing"))
        cur = copy.deepcopy(base)
        cur["meta"]["displays"] = dict(cur["meta"]["displays"], A=[0, 0, 1216, 800])
        findings, refusal = compare(base, cur)
        ok = findings is None and bool(refusal)
        results.append(ok)
        say("  %s %s: another display size is refused, not compared" % ("caught" if ok else "MISSED", group))
        findings, refusal = compare(base, copy.deepcopy(base))
        ok = refusal is None and all(expected_noise(f) for f in findings)
        results.append(ok)
        say("  %s %s: an unchanged recording has no findings" % ("ok    " if ok else "MISSED", group))
    passed = bool(results) and all(results)
    say("selftest (offline): %s, %d/%d" % ("PASS" if passed else "FAIL", sum(results), len(results)))
    return 0 if passed else 1


def self_proof(r, key, probes):
    """Run live checks against expectations known to be wrong, into a scratch
    recording, and record in the real one that each of them failed. Every run
    proves its own checks can fail, rather than one selftest run proving it
    once: a check that silently stops being able to fail is exactly what a
    merge does to a harness. `probes` is [(probe key, callable)], each callable
    making one check through r.rec, which points at the scratch recording."""
    real, probe = r.rec, Recording("probe")
    r.rec = probe
    try:
        say("  (the FAIL lines below are wanted: each is a check given a wrong expectation)")
        for _, run_probe in probes:
            try:
                run_probe()
            except Exception as exc:  # a probe that cannot run proves nothing
                probe.guard("probe-error", True, detail=str(exc))
    finally:
        r.rec = real
    for name, _ in probes:
        failed = [k for k, e in probe.entries.items() if k.startswith(name) and e["kind"] == "guard"
                  and not e["ok"]]
        real.guard("%s.%s.caught" % (key, name), bool(failed), value=len(failed),
                   detail="the check did not fail on an expectation known to be wrong")


def spaces_self_proof(r, land):
    """The spaces group's checks, each aimed wrong once, on the desktop of
    this run's that holds its windows."""
    holder = next((f["space"] for f in (r.find(t) for t in sorted(r.wins)) if f and f["space"] in r.created),
                  land)
    show(r, holder)
    shown_a = r.shown("A")
    others = [s for s in r.created if s != shown_a and r.display_of(s) == r.uuid_of("A")]
    visible = [t for t in sorted(r.wins) if (r.find(t) or {}).get("space") == shown_a]
    probes = []
    if others:
        # Switch to the desktop shown, and expect another of this run's.
        probes.append(("switch-to", lambda: switch_check(r, "switch-to", r.index_of(shown_a), others[0])))
    if visible:
        t = visible[0]
        probes.append(("parked", lambda: hidden_check(r, "parked", [t])))
        live = r.live([t]).get(t)
        if live:
            probes.append(("frames", lambda: shown_check(r, "frames", {t: (live[0] + 50,) + tuple(live[1:])})))
    wrong = copy.deepcopy(r.config.effective)
    wrong["settings"]["space_target"] = "nowhere"
    probes.append(("config", lambda: r.rec.guard("config", agrees(config_get(), wrong))))
    self_proof(r, "selftest", probes)


def live_selftest(r):
    """The live checks, aimed at expectations known to be wrong, must each
    report a failure; the guards recorded here say that they did. Run in the
    guest under the lock: a desktop and a window of its own, both gone after."""
    real = r.rec
    probe = Recording("probe")
    r.rec = probe
    try:
        say("  (the FAIL lines below are wanted: each is a check given a wrong expectation)")
        r.pointer_to("A")
        home = r.shown("A")
        made = create_desktop(r, "probe.create", "probe", "A", home, "SP-09")
        if made is None:
            raise Abort("space create made no desktop for the selftest")
        switch_check(r, "probe.switch", r.index_of(home), made)
        show(r, made)
        if not r.launch("sw-probe", "A"):
            raise Abort("the selftest window never reached rift")
        hidden_check(r, "probe.visible-window-parked", ["sw-probe"])
        live = r.live(["sw-probe"]).get("sw-probe")
        shown_check(r, "probe.frame-elsewhere", {"sw-probe": (live[0] + 50, live[1], live[2], live[3])} if live
                    else {"sw-probe": (0, 0, 1, 1)})
        wrong = copy.deepcopy(r.config.effective)
        wrong["virtual_workspaces"]["default_workspace_count"] = 99
        probe.guard("probe.config-agrees", agrees(config_get(), wrong), detail="rift is not running count 99")
    finally:
        r.rec = real
    expected = {"probe.switch.shown": False, "probe.visible-window-parked.sw-probe": False,
                "probe.frame-elsewhere.sw-probe": False, "probe.config-agrees": False}
    for key, want in sorted(expected.items()):
        got = probe.entries.get(key, {}).get("ok")
        real.guard("selftest.%s.caught" % key[len("probe."):], got is want, value=got,
                   detail="the check did not fail on a wrong expectation (it said %s)" % got)
    for key in ("probe.create.display", "probe.create.shown"):
        real.guard("selftest.control.%s" % key[len("probe."):], probe.entries.get(key, {}).get("ok") is True,
                   detail="a check that should pass did not, so the misses above prove nothing")


# ------------------------------------------------------------------ the host's side

def host_run(group, guest_args=None):
    """host_run_once, again if vm-exec itself fell over while queueing (it is
    edited in place while harnesses wait in it, and bash reads a script as it
    goes): such a death never reached the guest, so it is safe to queue anew."""
    for attempt in range(6):
        recordings, code, reached = host_run_once(group, guest_args)
        if recordings is not None or reached:
            return recordings, code
        say("%s: vm-exec exited %s before the guest was reached; queueing again" % (group, code))
        time.sleep(5)
    return None, 2


def host_run_once(group, guest_args=None):
    """Run one group in the guest through vm-exec, streaming its progress, and
    return the recording it printed. vm-exec queues on the VM lock; this must
    not be killed while the guest job runs (a host-side kill releases the lock
    under a live job), so run it in the background or with a long timeout."""
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    rel = os.path.relpath(PKG, REPO)
    cmd = [VM_EXEC, "--push", rel, os.path.join(rel, "run.py")] + (guest_args or ["--record", "--group", group]) \
        + HOST_EXTRA
    say("$ HX_LOCK_WAIT=%s %s" % (env["HX_LOCK_WAIT"], " ".join(cmd)))
    proc = subprocess.Popen(cmd, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    payloads, payload, inside, died, reached = [], [], False, False, False
    for line in proc.stdout:
        if "rift is NOT running after this run" in line:
            died = True
        # Anything but its own queueing chatter, or bash dying on an edited
        # vm-exec, means the lock may have been taken: never queue again then.
        if line.strip() and not re.match(r"\s+waiting for the guest", line) \
                and not re.search(r"vm-exec: line \d+: ", line):
            reached = True
        if line.startswith(BEGIN):
            inside, payload = True, []
            continue
        if line.startswith(END):
            inside = False
            payloads.append("".join(payload))
            continue
        if inside:
            payload.append(line)
        else:
            sys.stdout.write(line)
            sys.stdout.flush()
    proc.wait()
    if died:
        # Everything measured after the crash measured a guest with no window
        # manager; the run is a failure whatever its recording says.
        say("%s: FAILED RUN -- rift was not running after it (read /tmp/rift.err in the guest); "
            "its recording is discarded" % group)
        return None, 1, True
    if not payloads:
        say("%s: the guest printed no recording (vm-exec exited %s)" % (group, proc.returncode))
        return None, proc.returncode if proc.returncode else 2, reached
    return [json.loads(p) for p in payloads], proc.returncode, True


def host_group_arg(groups):
    return "all" if tuple(groups) == GROUPS else groups[0]


HOST_EXTRA = []   # guest flags the host passes through (--fresh-rift)


def host_baseline(groups):
    """Every group in one locked run (the guest runs them one after another,
    each putting the guest back before the next), recorded per group."""
    recordings, code = host_run(host_group_arg(groups))
    if recordings is None:
        return code or 2
    status = code
    for recording in recordings:
        group = recording["meta"]["group"]
        name = recording["meta"]["rift"].replace("rift ", "").strip()
        out = os.path.join(BASELINES, name)
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, group + ".json"), "w") as fh:
            fh.write(jdump(recording))
        meta_path = os.path.join(out, "meta.json")
        meta = {}
        if os.path.exists(meta_path):
            with open(meta_path) as fh:
                meta = json.load(fh)
        meta.update({"rift": recording["meta"]["rift"], "recorded": recording["meta"]["date"],
                     "macos": recording["meta"].get("macos"), "displays": recording["meta"]["displays"]})
        meta.setdefault("groups", {})[group] = {
            "seconds": recording["meta"]["seconds"],
            "failed": [k for k, e in recording["entries"].items() if e["kind"] == "guard" and not e["ok"]]}
        with open(meta_path, "w") as fh:
            fh.write(jdump(meta))
        say("wrote %s" % os.path.join(out, group + ".json"))
    return status


def host_check(groups, recording_path=None, against=None):
    status = 0
    if recording_path:
        with open(recording_path) as fh:
            recording = json.load(fh)
        return check_against(recording, against)
    recordings, code = host_run(host_group_arg(groups))
    if recordings is None:
        return code or 2
    for recording in recordings:
        group = recording["meta"]["group"]
        os.makedirs(os.path.join(PKG, ".last"), exist_ok=True)
        with open(os.path.join(PKG, ".last", group + ".json"), "w") as fh:
            fh.write(jdump(recording))
        status = max(status, check_against(recording, against), 3 if code == 3 else 0)
    return status


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(description="space-workspace harness (see the module docstring)")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--selftest", action="store_true")
    mode.add_argument("--record", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--group", choices=GROUPS + ("all",), default=None)
    ap.add_argument("--live", action="store_true", help="--selftest: also run the live selftest in the VM")
    ap.add_argument("--recording", help="--check: compare this saved recording instead of running")
    ap.add_argument("--against", help="compare with this baseline directory instead of the newest")
    ap.add_argument("--fresh-rift", action="store_true",
                    help="restart the guest's rift (same binary) before each group; see restart_rift")
    args = ap.parse_args()

    if not IN_GUEST:
        groups = GROUPS if args.group in (None, "all") else (args.group,)
        if args.fresh_rift:
            HOST_EXTRA.append("--fresh-rift")
        if args.baseline:
            return host_baseline(groups)
        if args.check:
            return host_check(groups, args.recording, args.against)
        if args.selftest:
            status = selftest_offline(args.against)
            if args.live:
                recordings, code = host_run("live-selftest", ["--selftest"])
                status = max(status, code if recordings is not None else 2)
            return status
        ap.error("--record runs in the guest only")

    if args.selftest:
        status = selftest_offline(args.against) if newest_baseline(args.against) else 0
        recording, code = measure("live-selftest")
        if recording is not None:
            emit(recording)
        return max(status, code)
    groups = GROUPS if args.group in (None, "all") else (args.group,)
    status = 0
    for group in groups:
        # Each group starts from the guest as the one before left it, which
        # is as it was found: leave_as_found proves that before it returns.
        recording, code = measure(group, fresh=args.fresh_rift)
        if recording is None:
            status = max(status, code)
            continue
        emit(recording)
        status = max(status, code)
        if args.baseline:
            say("kept a copy in %s" % keep_copy(recording))
        elif args.check:
            status = max(status, check_against(recording, args.against))
        if code == 3:
            say("not starting another group on a guest that was not put back")
            break
    return status


if __name__ == "__main__":
    sys.exit(main())
