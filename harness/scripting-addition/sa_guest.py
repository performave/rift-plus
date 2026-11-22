"""The guest side of the scripting-addition harness: the phases themselves.

Each phase reads or drives the one real Dock, the one real rift and the one
display set in the VM guest, records what it saw into the run's result, and
leaves judging to `sa_judge`. Phases own their cleanup where they can; the
run's `restore` puts back whatever a failed phase left, after every verdict
has been taken (`harness/README.md`: restore after the verdicts, never
between them).

Runs in the guest's Aqua session under Python 3.9, started by run.py.
"""
import hashlib
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback

import sa_ws as ws
from sa_judge import decode_flags, missing_required, stats

WORK = ws.HOME + "/rift-harness/scripting-addition"
STATE = WORK + "/state.json"
RIFT_LOG = "/tmp/rift.err"
SUDOERS = "/private/etc/sudoers.d/rift"
FULLSCREEN_DOC = "sa-harness-fullscreen"
SEAM_ARGS = (["0", "997"], ["0", "998"])
OCCUPANT_ARGS = ["0", "996"]


# ------------------------------------------------------------------ context

class Ctx:
    def __init__(self, expect, run_id):
        self.expect = expect
        self.run_id = run_id
        self.result = {"harness": "scripting-addition", "schema": 1, "run_id": run_id,
                       "phases_run": [], "phases_failed": {}}
        self.temp_spaces = []
        self.load_procs = []
        self.children = []
        self.original_method = None
        self.sudoers_original = None
        self.fullscreen = None
        self.preflight = {}
        self.occupant = None

    def save_state(self):
        os.makedirs(WORK, exist_ok=True)
        with open(STATE, "w") as fh:
            json.dump({"run_id": self.run_id, "temp_spaces": self.temp_spaces,
                       "original_method": self.original_method,
                       "sudoers_original": self.sudoers_original,
                       "children": [p.pid for p in self.children]}, fh)


def say(msg=""):
    print("  " + msg if msg else "", flush=True)


def cli(*args, timeout=20):
    return ws.run([ws.CLI] + [str(a) for a in args], timeout=timeout)


def query(*args):
    code, out, _ = cli("query", *args)
    if code != 0 or not out.strip():
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def config_get():
    for _ in range(3):
        code, out, _ = cli("execute", "config", "get")
        if code == 0 and out.strip():
            try:
                return json.loads(out)
            except ValueError:
                pass
        time.sleep(1)
    return None


def switch_method():
    cfg = config_get() or {}
    return (cfg.get("settings") or {}).get("space_switch_method")


def set_switch_method(method):
    # Positional, after `--`: the command's help shows --key/--value flags that
    # clap refuses (config-compat records that).
    code, out, err = cli("execute", "config", "set", "--", "settings.space_switch_method", json.dumps(method))
    return code == 0 and switch_method() == method


def main_uuid():
    for d in ws.displays():
        if d["main"]:
            return d["uuid"]
    return None


def spaces_on(uuid):
    for d in ws.layout():
        if d["uuid"] == uuid:
            return list(d["spaces"])
    return []


def desktops_on(uuid):
    for d in ws.layout():
        if d["uuid"] == uuid:
            return [s for s in d["spaces"] if d["types"].get(s, 0) == 0]
    return []


def display_bounds(uuid):
    for d in ws.displays():
        if d["uuid"] == uuid:
            return d
    return None


def park_pointer(away_from=None):
    """Put the pointer in the middle of a display other than `away_from`
    (falling back to the middle of that one), well away from any Dock edge."""
    ds = ws.displays()
    others = [d for d in ds if d["uuid"] != away_from] or ds
    if not others:
        return
    x, y, w, h = others[0]["bounds"]
    ws.post_pointer(x + w / 2, y + h / 2)
    time.sleep(0.15)


def wait_for(pred, timeout, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = pred()
        if value:
            return value
        time.sleep(step)
    return pred()


# ------------------------------------------------------------ flight recorder

class Flight:
    """rift's always-on flight recorder, read back for what rift decided:
    every `sa_focus_space` it asked (a Sys line, with the payload's answer)
    and every `switch_to_space` command it handled (an Ev line). A dump is the
    whole ring; a block of work is bracketed by the dump before it."""

    SWITCH = re.compile(r'"switch_to_space"\s*:\s*(\d+)')

    def __init__(self, path):
        self.path = path

    def dump(self):
        try:
            os.remove(self.path)
        except OSError:
            pass
        code, out, err = cli("execute", "trace", "dump", self.path, timeout=90)
        found = {"dumped_at_ms": None, "sa": [], "switches": [], "ok": False}
        if code != 0 or not os.path.exists(self.path):
            found["error"] = (err or out).strip()[:300]
            return found
        with open(self.path, errors="replace") as fh:
            for line in fh:
                if line.startswith("Flight "):
                    try:
                        found["dumped_at_ms"] = json.loads(line[7:]).get("dumped_at_ms")
                    except ValueError:
                        pass
                elif line.startswith("Sys ") and '"sa_' in line:
                    try:
                        j = json.loads(line[4:])
                    except ValueError:
                        continue
                    found["sa"].append({"ms": j.get("ms"), "kind": j.get("kind"), "key": j.get("key"),
                                        "answer": j.get("answer")})
                elif line.startswith("Act ") and '"kind":"sa_' in line:
                    try:
                        j = json.loads(line[4:])
                    except ValueError:
                        continue
                    detail = j.get("detail") or {}
                    found["sa"].append({"ms": j.get("ms"), "kind": j.get("kind"),
                                        "key": json.dumps(detail.get("key")),
                                        "answer": json.dumps(detail.get("answer")), "off_reactor": True})
                elif line.startswith("Ev ") and "switch_to_space" in line:
                    m = self.SWITCH.search(line)
                    try:
                        ms = int(line.split(" ", 2)[1])
                    except (IndexError, ValueError):
                        continue
                    if m:
                        found["switches"].append({"ms": ms, "index": int(m.group(1))})
        found["ok"] = found["dumped_at_ms"] is not None
        return found

    def mark(self):
        return self.dump().get("dumped_at_ms")

    def since(self, mark, commands=0):
        """What rift asked the addition and which switch commands it handled
        after `mark`, paired by order: each command owns the focus requests
        until the next command. None when the recorder cannot answer -- no
        dump, or none of the `commands` switch commands sent since the mark
        in it, which is what a file recording running elsewhere does to the
        ring (it writes to the file instead) and what a renamed command would
        do. A blind reading is reported as unmeasured, never as zero."""
        d = self.dump()
        if not d["ok"] or mark is None:
            return None
        focus = [s for s in d["sa"] if s["kind"] == "sa_focus_space" and s["ms"] is not None and s["ms"] >= mark]
        cmds = [c for c in d["switches"] if c["ms"] >= mark]
        if commands and not cmds:
            return None
        paired = []
        for i, c in enumerate(cmds):
            end = cmds[i + 1]["ms"] if i + 1 < len(cmds) else float("inf")
            asked = [f for f in focus if c["ms"] <= f["ms"] < end]
            paired.append({"index": c["index"], "asked": len(asked),
                           "answers": [f["answer"] for f in asked]})
        return {"focus": focus, "commands": paired, "next_mark": d["dumped_at_ms"],
                "asked": len(focus), "true": sum(1 for f in focus if f["answer"] == "true")}


# --------------------------------------------------------------- leftovers

def recover_leftovers(ctx):
    """A run that died before its restore leaves state.json behind: desktops
    it made, the switch method it changed, the sudoers rule it moved. Put
    those back before measuring anything, and say so."""
    notes = []
    ws.run(["/usr/bin/pkill", "-f", "sa-harness-load"], timeout=5)
    for args in SEAM_ARGS + (OCCUPANT_ARGS,):
        ws.run(["/usr/bin/pkill", "-f", "%s %s" % (ws.LAGGYAPP, " ".join(args))], timeout=5)
    if not os.path.exists(STATE):
        return notes
    try:
        with open(STATE) as fh:
            old = json.load(fh)
    except (OSError, ValueError):
        old = {}
    for pid in old.get("children") or []:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except (OSError, ValueError):
            pass
    for sid in old.get("temp_spaces") or []:
        if sid in ws.order():
            ok = destroy_space(sid)
            notes.append("destroyed desktop %s a previous run left (%s)" % (sid, "ok" if ok else "FAILED"))
    method = old.get("original_method")
    if method and switch_method() not in (None, method):
        set_switch_method(method)
        notes.append("put space_switch_method back to %s" % method)
    rule = old.get("sudoers_original")
    if rule is not None and read_rule() != rule:
        notes.append("put the sudoers rule back: %s" % ("ok" if write_rule(rule) else "FAILED"))
    try:
        os.remove(STATE)
    except OSError:
        pass
    return notes


# -------------------------------------------------------------- preflight

def ensure_rift(ctx):
    """Start rift through its own LaunchAgent when it is not running at all.
    The guest has one rift for every harness, and a panic in someone else's
    run leaves it down for the next one; a run that measured nothing because
    of that would only push the problem along. A rift that is running but not
    answering is left alone and reported."""
    if ws.rift_pid():
        return None
    label = "gui/%d/rift-harness" % os.getuid()
    if ws.run(["/bin/launchctl", "print", label], timeout=10)[0] != 0:
        return "rift is not running and its LaunchAgent (%s) is not registered" % label
    tail = read_lines_from(RIFT_LOG, max(0, count_lines(RIFT_LOG) - 400))
    panic = next((l for l in reversed(tail) if "panicked at" in l), None)
    say("rift is not running%s; starting it with launchctl kickstart" % (
        " (its log ends in a panic: %s)" % panic.strip() if panic else ""))
    ws.run(["/bin/launchctl", "kickstart", label], timeout=20)
    if not wait_for(lambda: ws.rift_pid() and query("displays"), 40.0, 1.0):
        return "rift was not running and did not answer within 40 s of a kickstart"
    # run_on_start's `sa load` and the supervisor's first tick, before the
    # baseline readings are taken.
    time.sleep(10.0)
    ctx.result["started_rift"] = {"panic": panic}
    return None


def phase_preflight(ctx):
    pf = ctx.preflight
    not_started = ensure_rift(ctx)
    pf["rift_version"] = ws.run([ws.RIFT, "--version"])[1].strip()
    code, out, _ = ws.run(["/usr/bin/sw_vers"])
    fields = dict(l.split(":", 1) for l in out.splitlines() if ":" in l)
    pf["macos"] = {"version": fields.get("ProductVersion", "").strip(),
                   "build": fields.get("BuildVersion", "").strip(),
                   "arch": ws.run(["/usr/bin/uname", "-m"])[1].strip()}
    pf["rift_pid"] = ws.rift_pid()
    pf["dock_pid"] = ws.dock_pid()
    pf["dock_started"] = ws.run(["/bin/ps", "-o", "lstart=", "-p", str(pf["dock_pid"])])[1].strip() \
        if pf["dock_pid"] else None
    pf["layout"] = ws.shape()
    pf["types"] = {str(k): v for d in ws.layout() for k, v in d["types"].items()}
    pf["displays"] = ws.displays()
    pf["display_signature"] = ws.display_signature()
    pf["pointer"] = ws.pointer()
    pf["dock_orientation"] = ws.dock_orientation()
    cfg = config_get() or {}
    settings = cfg.get("settings") or {}
    pf["config"] = {"space_switch_method": settings.get("space_switch_method"),
                    "run_on_start": settings.get("run_on_start"),
                    "space_switch_animation": settings.get("space_switch_animation")}
    ctx.original_method = settings.get("space_switch_method")
    rd = query("displays") or []
    pf["rift_displays"] = [{"uuid": d.get("uuid"), "space": d.get("space"), "space_ids": d.get("space_ids"),
                            "frame": d.get("frame")} for d in rd]
    # What other harnesses legitimately change between runs, recorded first:
    # the display set, each display's visible frame (rift's `frame`, inset by
    # the menu bar and the Dock), and where the Dock is and how it is set.
    dock_display, bar = ws.dock_display()
    ctx.result["context"] = {
        "display_signature": ws.display_signature(),
        "displays": [{"uuid": d["uuid"], "main": d["main"], "bounds": d["bounds"]} for d in pf["displays"]],
        "visible_frames": {d.get("uuid"): d.get("frame") for d in rd},
        "dock": {"display": dock_display["uuid"] if dock_display else None,
                 "display_bounds": dock_display["bounds"] if dock_display else None,
                 "window": (bar or {}).get("bounds"), "prefs": ws.dock_prefs()},
    }
    pf["textedit_running"] = ws.run(["/usr/bin/pgrep", "-x", "TextEdit"])[0] == 0
    pf["rift_log_lines"] = count_lines(RIFT_LOG)
    pf["loadavg"] = [round(x, 2) for x in os.getloadavg()]
    ctx.result["rift_version"] = pf["rift_version"]
    ctx.result["macos"] = pf["macos"]
    ctx.result["display_signature"] = pf["display_signature"]
    ctx.result["preflight"] = pf
    ctx.save_state()
    problems = [not_started] if not_started else []
    if pf["rift_pid"] is None or not rd:
        problems.append("rift is not running or does not answer `query displays`")
    if ws.handshake() is None:
        say("the addition does not answer; one `sudo -n rift sa load` before measuring")
        ws.run(["/usr/bin/sudo", "-n", ws.RIFT, "sa", "load"], timeout=60)
        if ws.handshake() is None:
            problems.append("the addition is not loaded and `sudo -n rift sa load` did not bring it back")
    if any(t == 4 for t in pf["types"].values()):
        problems.append("a display already shows or holds a native-fullscreen space; clear it first "
                        "(docs/vm-harness.md: `space: null` is native fullscreen)")
    return problems


def count_lines(path):
    try:
        with open(path, errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def read_lines_from(path, start):
    try:
        with open(path, errors="replace") as fh:
            return [l.rstrip("\n") for i, l in enumerate(fh) if i >= start]
    except OSError:
        return []


# ------------------------------------------------------------------ canary

def phase_canary(ctx, judge_fn):
    """Fail on purpose first, live: the run's own judge is handed a reading
    with a wrong expectation planted in it and must fail it, or the run stops
    -- a judge that cannot fail is not measuring anything."""
    import copy
    hs = ws.handshake() or {"attributes": 0, "version": "?", "ms": 0}
    fake = {"status": {"healthy": True, "exit": 0, "line1": "canary", "version": hs["version"],
                       "attributes": hs["attributes"], "handshake": hs,
                       "bundle": {"installed": True, "plist_version": hs["version"]}}}
    expect = copy.deepcopy(ctx.expect)
    unset = next((a for a in expect["attributes"] if not hs["attributes"] & a["bit"]), None)
    if unset is None:
        expect["attributes"].append({"bit": 1 << 30, "name": "canary", "required": True, "meaning": ""})
    else:
        unset["required"] = True
    flag_caught = any(v["ok"] is False and v["guard"] for v in judge_fn(fake, expect))
    uuid = main_uuid()
    shown = ws.current_space(uuid) if uuid else None
    landing = {"unloaded": {"rift": {"n": 1, "landed": 0, "overshoot": 0},
                            "socket": {"n": 1, "verdict_1": 1, "verdict_0": 0, "no_reply": 0,
                                       "landed": 0, "overshoot": 0}}}
    landing_caught = any(v["ok"] is False and v["guard"]
                         for v in judge_fn({"switch": landing}, ctx.expect))
    ctx.result["canary"] = {"wrong_flag_failed": flag_caught, "wrong_landing_failed": landing_caught,
                            "shown_at_start": shown}
    return flag_caught and landing_caught


# ------------------------------------------------------------------ status

RULE_STATES = (("is pinned to this binary", "current"), ("pinned to a different build of", "stale"),
               ("no passwordless", "missing"), ("could not check", "unknown"))


def rule_state(line):
    for needle, state in RULE_STATES:
        if needle in (line or ""):
            return state
    return None


def stale_path(line):
    m = re.search(r"pinned to a different build of (\S+?),", line or "")
    return m.group(1) if m else None


def sa_status(binary=None):
    code, out, err = ws.run([binary or ws.RIFT, "sa", "status"], timeout=30)
    lines = [l for l in (out + err).splitlines() if l.strip()]
    if lines and lines[0].startswith("rift: "):
        lines[0] = lines[0][len("rift: "):]
    line1 = lines[0] if lines else ""
    line2 = lines[1] if len(lines) > 1 else ""
    m = re.search(r"payload v([0-9][0-9.]*), attributes (0x[0-9a-fA-F]+)", line1)
    return {"exit": code, "line1": line1, "line2": line2,
            "healthy": "loaded and healthy" in line1,
            "version": m.group(1) if m else None,
            "attributes": int(m.group(2), 16) if m else None,
            "rule_state": rule_state(line2)}


def phase_status(ctx):
    st = sa_status()
    st["socket"] = ws.SOCKET
    st["handshake"] = ws.handshake()
    if st["attributes"] is not None:
        st["attributes_hex"] = hex(st["attributes"])
        st["flags"] = decode_flags(st["attributes"], ctx.expect)
        st["missing_required"] = missing_required(st["attributes"], ctx.expect)
    st["bundle"] = {"installed": os.path.isdir(ws.OSAX_DIR), "plist_version": ws.plist_version(ws.PAYLOAD_PLIST)}
    dock = ws.arm64e_slices(ws.DOCK_BIN) or []
    loader = ws.arm64e_slices(ws.LOADER) or []
    first = lambda slices: next((s["caps"] for s in slices if s["subtype"] == 2), None)
    st["caps"] = {"dock": dock, "loader": loader,
                  "match": first(dock) is not None and first(dock) == first(loader)}
    st["signing"] = {"loader": ws.signature(ws.LOADER), "payload": ws.signature(ws.PAYLOAD),
                     "rift": ws.signature(ws.RIFT)}
    ctx.result["status"] = st
    say("sa status: %s | %s" % (st["line1"], st["line2"]))
    # The payload's own account of loading, from Dock's log: which of Dock's
    # internals it found and how. The current Dock's lines date from its own
    # start, possibly hours back.
    ctx.result["dock_log"] = dock_log_since(ctx.preflight.get("dock_started"), ctx.preflight.get("dock_pid"))
    syms = ctx.result["dock_log"].get("symbols") or {}
    say("payload symbols: " + ", ".join("%s=%s%s" % (k, v.get("state"), "/" + v["via"] if v.get("via") else "")
                                         for k, v in syms.items()))
    # The animation patch, in the terms of its two halves: ANIM_TIME zeroes
    # Dock's 0.25 s programmatic jump at load time and is reported only by
    # the first payload in a Dock; the space-switch step is hooked only while
    # space_switch_animation is on.
    attrs = st["attributes"] or 0
    anim = (ctx.preflight.get("config") or {}).get("space_switch_animation") or {}
    st["animation"] = {"anim_time_patched": bool(attrs & 0x40), "space_step_found": bool(attrs & 0x80),
                       "space_step_hooked": ctx.result["dock_log"].get("hooked"),
                       "space_switch_animation": anim}
    say("animation: ANIM_TIME patched %s, step found %s, hooked %s, config %s" % (
        st["animation"]["anim_time_patched"], st["animation"]["space_step_found"],
        st["animation"]["space_step_hooked"], anim))


# ------------------------------------------------------------- Dock's log

SYMBOL_LINES = (
    ("dock.spaces", "dock.spaces found at address", "could not locate pointer to dock.spaces"),
    ("dppm", "dppm found at address", "could not locate pointer to dppm"),
    ("addSpace", "addSpace found at address", "failed to get pointer to addSpace"),
    ("removeSpace", "removeSpace found at address", "failed to get pointer to removeSpace"),
    ("moveSpace", "moveSpace found at address", "failed to get pointer to moveSpace"),
    ("setFrontWindow", "setFrontWindow found at address", "failed to get pointer to setFrontWindow"),
    ("animation_time", "animation_time_addr found at address", "failed to get pointer to animation-time"),
    ("space switch step", "space switch step found at address", "failed to get pointer to space switch step"),
)


def lstart_to_log_time(lstart):
    try:
        t = time.strptime(" ".join(lstart.split()), "%a %b %d %H:%M:%S %Y")
        return time.strftime("%Y-%m-%d %H:%M:%S", t)
    except (ValueError, AttributeError):
        return None


def dock_log_since(start, dock_pid, already_log_time=False):
    """The [rift-sa] lines Dock logged since `start`, parsed into what the
    payload found. `/usr/bin/log`, never a bare `log`: zsh's builtin shadows it."""
    when = start if already_log_time else lstart_to_log_time(start)
    if not when:
        return {"lines": [], "why": "no start time to read the log from"}
    code, out, err = ws.run(["/usr/bin/log", "show", "--style", "compact", "--start", when, "--predicate",
                             'process == "Dock" AND eventMessage CONTAINS "rift-sa"'], timeout=120)
    lines = [l for l in out.splitlines() if "[rift-sa]" in l]
    if dock_pid:
        mine = [l for l in lines if "Dock[%d:" % dock_pid in l]
        lines = mine or lines
    parsed = parse_payload_log(lines)
    parsed["read_from"] = when
    if code != 0:
        parsed["why"] = (err or "").strip()[:200]
    return parsed


def parse_payload_log(lines):
    """What one payload load reported, from its own [rift-sa] lines. The last
    load in the slice is the one serving now."""
    starts = [i for i, l in enumerate(lines) if "loaded payload" in l]
    block = lines[starts[-1]:] if starts else lines
    out = {"lines": [l.split("[rift-sa]", 1)[1].strip() for l in block], "symbols": {},
           "gate": None, "macos": None, "move_route": "dock", "listening": None, "hooked": None,
           "full_scans": []}
    pending = None
    for line in block:
        text = line.split("[rift-sa]", 1)[1].strip() if "[rift-sa]" in line else line
        m = re.search(r"checking for macOS ([0-9.]+) compatibility", text)
        if m:
            out["macos"] = m.group(1)
        if "Detected macOS" in text or "Detected Tahoe" in text:
            out["gate"] = "passed"
        if "spaces functionality is only supported" in text:
            out["gate"] = "failed"
        m = re.search(r"nothing past hint (0x[0-9a-fA-F]+), but the pattern fits once in __TEXT, at (0x[0-9a-fA-F]+)", text)
        if m:
            pending = ("full-scan", m.group(2))
            out["full_scans"].append({"hint": m.group(1), "at": m.group(2)})
            continue
        m = re.search(r"nothing past hint (0x[0-9a-fA-F]+), and the pattern fits (.+?) in __TEXT", text)
        if m:
            pending = ("none", m.group(2))
            continue
        for name, found, missing in SYMBOL_LINES:
            if found in text:
                offs = re.findall(r"\((0x[0-9a-fA-F]+)\)", text)
                addr = re.search(r"found at address (0x[0-9a-fA-F]+)", text)
                offset = offs[-1] if offs and name not in ("dock.spaces", "dppm") else (addr.group(1) if addr else None)
                out["symbols"][name] = {"state": "found",
                                        "via": "full-scan" if pending and pending[0] == "full-scan" else "hint",
                                        "offset": offset.lower() if offset else None}
                pending = None
                break
            if missing in text:
                out["symbols"][name] = {"state": "missing",
                                        "why": pending[1] if pending and pending[0] == "none" else "not found"}
                pending = None
                break
        if "SpaceSwitcher has no ivar" in text or ("space switch step tail" in text and "not hooking" in text):
            out["symbols"]["space switch step"] = {"state": "refused", "why": text}
        if "moving spaces through SLSTransactionMoveManagedSpaceToDisplayAfterSpace" in text:
            out["move_route"] = "skylight"
        if "now listening" in text:
            out["listening"] = True
        if "failed to spawn thread" in text:
            out["listening"] = False
        if "space switch step hooked at" in text:
            out["hooked"] = True
        if "space switch step restored" in text:
            out["hooked"] = False
    return out


# ----------------------------------------------------------------- sudoers

def read_rule():
    code, out, _ = ws.run(["/usr/bin/sudo", "-n", "/bin/cat", SUDOERS], timeout=10)
    return out if code == 0 else None


def write_rule(text):
    """Put a sudoers rule back exactly, validated before it is moved into
    place, as `rift sa install-sudoers` itself does: a malformed file in
    /etc/sudoers.d breaks sudo outright. The temporary name has a dot in it,
    which sudo's includedir skips."""
    os.makedirs(WORK, exist_ok=True)
    tmp = WORK + "/rule.txt"
    with open(tmp, "w") as fh:
        fh.write(text)
    if ws.run(["/usr/bin/sudo", "-n", "/usr/sbin/visudo", "-cf", tmp], timeout=10)[0] != 0:
        return False
    staged = SUDOERS + ".harness-tmp"
    if ws.run(["/usr/bin/sudo", "-n", "/usr/bin/install", "-m", "0440", "-o", "root", "-g", "wheel",
               tmp, staged], timeout=10)[0] != 0:
        return False
    if ws.run(["/usr/bin/sudo", "-n", "/bin/mv", "-f", staged, SUDOERS], timeout=10)[0] != 0:
        return False
    return read_rule() == text


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def phase_sudoers(ctx, roundtrip=True):
    s = {"real_path": ws.RIFT, "texts": {}, "status_exits": {}}
    ctx.result["sudoers"] = s
    original = read_rule()
    s["rule_present"] = original is not None
    ctx.sudoers_original = original
    ctx.save_state()
    bindir = WORK + "/bin"
    os.makedirs(bindir, exist_ok=True)
    identical, resigned = bindir + "/rift-identical", bindir + "/rift-resigned"
    for path in (identical, resigned):
        shutil.copy2(ws.RIFT, path)
    # A rebuild is a binary with other bytes; re-signing under another
    # identifier gives exactly that without building anything.
    ws.run(["/usr/bin/codesign", "-f", "-s", "-", "-i", "org.rift.harness.sa-resigned", resigned], timeout=60)
    s["digests_differ"] = sha256(resigned) != sha256(ws.RIFT)
    s["identical_digest_same"] = sha256(identical) == sha256(ws.RIFT)

    def state(binary, label):
        st = sa_status(binary)
        s["status_exits"][label] = st["exit"]
        if st["rule_state"]:
            s["texts"].setdefault(st["rule_state"], st["line2"])
        return st["rule_state"], st["line2"]

    try:
        s["real"], _ = state(ws.RIFT, "real")
        s["copy_identical"], _ = state(identical, "identical")
        s["copy_resigned"], line = state(resigned, "resigned")
        s["stale_names"] = stale_path(line)
        say("sudoers: real %s, identical copy %s, re-signed copy %s (names %s)" % (
            s["real"], s["copy_identical"], s["copy_resigned"], s["stale_names"]))
        if not roundtrip:
            return
        if original is None:
            s["roundtrip"] = {"error": "no rule at %s to round-trip" % SUDOERS}
            return
        sudoers_roundtrip(s, original, resigned, state)
    finally:
        for path in (identical, resigned):
            try:
                os.remove(path)
            except OSError:
                pass


def sudoers_roundtrip(s, original, resigned, state):
    rt = {}
    s["roundtrip"] = rt
    try:
        code, out, err = ws.run(["/usr/bin/sudo", "-n", resigned, "sa", "install-sudoers"], timeout=30)
        rt["install_from_copy"] = {"exit": code, "out": (out + err).strip()}
        rt["pinned_to_copy"] = {"real": state(ws.RIFT, "real_pinned_to_copy")[0],
                                "copy": state(resigned, "copy_pinned_to_copy")[0]}
        code, out, err = ws.run(["/usr/bin/sudo", "-n", ws.RIFT, "sa", "uninstall-sudoers"], timeout=30)
        rt["uninstall"] = {"exit": code, "out": (out + err).strip()}
        rt["uninstalled"] = {"real": state(ws.RIFT, "real_uninstalled")[0]}
        code, out, err = ws.run(["/usr/bin/sudo", "-n", ws.RIFT, "sa", "install-sudoers"], timeout=30)
        rt["install"] = {"exit": code, "out": (out + err).strip()}
        rt["reinstalled"] = {"real": state(ws.RIFT, "real_reinstalled")[0]}
    except Exception as error:  # noqa: BLE001 -- the rule goes back whatever went wrong
        rt["error"] = "round trip raised: %s" % error
    finally:
        now = read_rule()
        if now == original:
            rt["rule_restored"], rt["rule_detail"] = True, "identical"
        else:
            ok = write_rule(original)
            rt["rule_restored"] = ok
            rt["rule_detail"] = "rewritten from the saved copy" if ok else "COULD NOT put the rule back"
    say("sudoers round trip: pinned-to-copy %s, uninstalled %s, reinstalled %s, restored %s" % (
        rt.get("pinned_to_copy"), rt.get("uninstalled"), rt.get("reinstalled"), rt.get("rule_restored")))


# --------------------------------------------------------------- switching

def switch_pair():
    """Two desktops on one display to switch between, preferring the main
    display, and starting from the one it shows."""
    main = main_uuid()
    lay = sorted(ws.layout(), key=lambda d: d["uuid"] != main)
    for d in lay:
        desks = [s for s in d["spaces"] if d["types"].get(s, 0) == 0]
        if len(desks) >= 2:
            cur = d["current"]
            if cur in desks:
                i = desks.index(cur)
                other = desks[i + 1] if i + 1 < len(desks) else desks[i - 1]
                return d["uuid"], [cur, other]
            return d["uuid"], desks[:2]
    return None, None


def watch(uuid, target, ms):
    seen = []
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        cur = ws.current_space(uuid)
        if cur != target and (not seen or seen[-1] != cur):
            seen.append(cur)
        time.sleep(0.004)
    return seen


def rift_switch(ctx, uuid, target, deadline_ms=None):
    """`rift-cli execute space switch-to N`, timed from the command to the
    window server showing the target, then watched for a second change: a
    gesture fired on top of a switch that landed shows up as exactly that."""
    deadline_ms = deadline_ms or ctx.expect["bounds"]["switch_landed_ms"]
    idx = ws.global_index(target)
    rec = {"target": target, "index": idx}
    if idx is None:
        rec["error"] = "target not in the window server's list"
        return rec
    t0 = time.monotonic()
    proc = subprocess.Popen([ws.CLI, "execute", "space", "switch-to", str(idx)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    landed = cli_done = None
    max_read = 0.0
    end = t0 + deadline_ms / 1000.0
    while time.monotonic() < end:
        if cli_done is None and proc.poll() is not None:
            cli_done = time.monotonic()
        r0 = time.monotonic()
        cur = ws.current_space(uuid)
        r1 = time.monotonic()
        max_read = max(max_read, r1 - r0)
        if cur == target:
            landed = r1
            break
        time.sleep(0.0005)
    try:
        out, err = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    if cli_done is None:
        cli_done = time.monotonic()
    rec.update({"exit": proc.returncode, "out": (out or "").strip()[:200], "err": (err or "").strip()[:200],
                "cli_ms": round((cli_done - t0) * 1000, 2), "max_read_ms": round(max_read * 1000, 2)})
    if landed is None:
        rec["landed"] = False
        rec["now"] = ws.current_space(uuid)
        return rec
    rec["landed"] = True
    rec["latency_ms"] = round((landed - t0) * 1000, 2)
    after = watch(uuid, target, ctx.expect["bounds"]["overshoot_watch_ms"])
    rec["overshoot"] = bool(after)
    if after:
        rec["after"] = after
    return rec


def socket_switch(ctx, uuid, target):
    """SPACE_FOCUS straight to the payload: the verdict byte and how long it
    took, then the readback rift used to make -- how long until the window
    server shows the target, and whether that fell inside the old 40 ms."""
    rec = {"target": target}
    verdict, vms = ws.sa_focus(target)
    t1 = time.monotonic()
    rec["verdict"], rec["verdict_ms"] = verdict, vms
    landed = None
    max_read = 0.0
    end = t1 + ctx.expect["bounds"]["switch_landed_ms"] / 1000.0
    while time.monotonic() < end:
        r0 = time.monotonic()
        cur = ws.current_space(uuid)
        r1 = time.monotonic()
        max_read = max(max_read, r1 - r0)
        if cur == target:
            landed = r1
            break
        time.sleep(0.0005)
    rec["max_read_ms"] = round(max_read * 1000, 2)
    rec["landed"] = landed is not None
    if landed is not None:
        rec["readback_ms"] = round(max(0.0, landed - t1) * 1000, 2)
        after = watch(uuid, target, ctx.expect["bounds"]["overshoot_watch_ms"])
        rec["overshoot"] = bool(after)
        if after:
            rec["after"] = after
    return rec


def summarize_rift(recs, flight):
    out = {"n": len(recs), "landed": sum(1 for r in recs if r.get("landed")),
           "overshoot": sum(1 for r in recs if r.get("overshoot")),
           "latency_ms": stats([r.get("latency_ms") for r in recs]),
           "cli_ms": stats([r.get("cli_ms") for r in recs]),
           "max_read_ms": max([r.get("max_read_ms", 0) for r in recs] or [0])}
    if flight is not None:
        out["sa_asked"] = flight["asked"]
        out["sa_true"] = flight["true"]
        out["commands_seen"] = len(flight["commands"])
        out["per_command"] = flight["commands"]
    return out


def summarize_socket(recs, deadline):
    rb = [r.get("readback_ms") for r in recs if r.get("readback_ms") is not None]
    return {"n": len(recs), "verdict_1": sum(1 for r in recs if r.get("verdict") == 1),
            "verdict_0": sum(1 for r in recs if r.get("verdict") == 0),
            "no_reply": sum(1 for r in recs if r.get("verdict") is None),
            "no_byte": sum(1 for r in recs if r.get("verdict") == "none"),
            "landed": sum(1 for r in recs if r.get("landed") and r.get("verdict") == 1),
            "overshoot": sum(1 for r in recs if r.get("overshoot")),
            "verdict_ms": stats([r.get("verdict_ms") for r in recs]),
            "readback_ms": stats(rb),
            "readback_within_deadline": sum(1 for x in rb if x <= deadline),
            "readback_within_deadline_rate": round(sum(1 for x in rb if x <= deadline) / float(len(rb)), 3) if rb else None,
            "max_read_ms": max([r.get("max_read_ms", 0) for r in recs] or [0])}


def rift_view(uuid):
    """Whether rift's record agrees with the window server about what the
    display shows, a second after the last switch: rift's intent read back
    against the truth (`query displays` against SLSManagedDisplayGetCurrentSpace).
    A teleport rift did not hear about leaves the two apart."""
    time.sleep(1.0)
    shows = ws.current_space(uuid)
    for d in query("displays") or []:
        if d.get("uuid") == uuid:
            return {"rift": d.get("space"), "window_server": shows, "agrees": d.get("space") == shows}
    return {"rift": None, "window_server": shows, "agrees": False}


def switch_block(ctx, uuid, pair, n_rift, n_socket, label):
    flight = Flight(WORK + "/flight.txt")
    block = {"pair": pair}
    mark = flight.mark()
    recs = []
    for i in range(n_rift):
        cur = ws.current_space(uuid)
        target = pair[1] if cur == pair[0] else pair[0]
        recs.append(rift_switch(ctx, uuid, target))
        time.sleep(0.25)
    seen = flight.since(mark, commands=len(recs))
    block["rift"] = summarize_rift(recs, seen)
    block["rift"]["switches"] = recs
    block["rift_view"] = rift_view(uuid)
    srecs = []
    for i in range(n_socket):
        cur = ws.current_space(uuid)
        target = pair[1] if cur == pair[0] else pair[0]
        srecs.append(socket_switch(ctx, uuid, target))
        time.sleep(0.25)
    block["socket"] = summarize_socket(srecs, ctx.expect["readback_deadline_ms"])
    block["socket"]["switches"] = srecs
    block["rift_view_after_socket"] = rift_view(uuid)
    r, s = block["rift"], block["socket"]
    say("%s: switch-to %d/%d landed, p50 %s p90 %s ms, overshoot %d, SA asked %s true %s | "
        "SPACE_FOCUS %d/%d said 1, verdict p90 %s ms, readback p90 %s ms, within %d ms %s/%s" % (
            label, r["landed"], r["n"], (r["latency_ms"] or {}).get("p50"), (r["latency_ms"] or {}).get("p90"),
            r["overshoot"], r.get("sa_asked"), r.get("sa_true"), s["verdict_1"], s["n"],
            (s["verdict_ms"] or {}).get("p90"), (s["readback_ms"] or {}).get("p90"),
            ctx.expect["readback_deadline_ms"], s["readback_within_deadline"], s["n"]))
    return block


BURN = "import sys, time\nend = time.time() + float(sys.argv[1])\nwhile time.time() < end:\n    pass\n"


def start_load(ctx):
    """CPU burners on every core, and screencapture loops that make the window
    server composite flat out -- the nearest the guest comes to a fullscreen
    game. Each one dies by itself after `max_s` even if this run does not."""
    cfg = ctx.expect["load"]
    os.makedirs(WORK, exist_ok=True)
    script = WORK + "/burn.py"
    with open(script, "w") as fh:
        fh.write(BURN)
    procs = []
    for _ in range((os.cpu_count() or 4) * cfg["cpu_burners_per_core"]):
        procs.append(subprocess.Popen(["/usr/bin/python3", script, str(cfg["max_s"]), "sa-harness-load"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True))
    for i in range(cfg["capture_loops"]):
        loop = ("end=$((SECONDS+%d)); while (( SECONDS < end )); do /usr/sbin/screencapture -x %s/load-%d.png; done"
                % (cfg["max_s"], WORK, i))
        procs.append(subprocess.Popen(["/bin/bash", "-c", loop, "sa-harness-load"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True))
    ctx.load_procs.extend(procs)
    time.sleep(cfg["ramp_s"])
    return len(procs)


def stop_load(ctx):
    for p in ctx.load_procs:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            pass
    for p in ctx.load_procs:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
    ctx.load_procs = []
    ws.run(["/usr/bin/pkill", "-f", "sa-harness-load"], timeout=5)


def phase_switch(ctx):
    sw = {}
    ctx.result["switch"] = sw
    uuid, pair = switch_pair()
    if not uuid:
        sw["error"] = "no display has two desktops to switch between"
        return
    sw["display"] = uuid
    sw["main_display"] = uuid == main_uuid()
    counts = ctx.expect["switch_counts"]
    sw["unloaded"] = switch_block(ctx, uuid, pair, counts["rift"], counts["socket"], "unloaded")
    before = os.getloadavg()[0]
    try:
        n = start_load(ctx)
        loaded = switch_block(ctx, uuid, pair, counts["loaded_rift"], counts["loaded_socket"], "loaded")
        loaded["load"] = {"processes": n, "loadavg_before": round(before, 2),
                          "loadavg_during": round(os.getloadavg()[0], 2)}
        sw["loaded"] = loaded
    finally:
        stop_load(ctx)
    back = ctx.preflight["layout"]
    for d in back:
        if d["uuid"] == uuid and d["current"] in spaces_on(uuid):
            ws.sa_focus(d["current"])


def phase_special(ctx):
    """SP-13: `switch-to` the desktop already shown, and past the last one.
    Neither should reach the addition at all."""
    sp = {}
    ctx.result["special"] = sp
    flight = Flight(WORK + "/flight.txt")
    uuid = main_uuid()
    shown = ws.current_space(uuid)
    before = ws.shape()
    mark = flight.mark()
    code, out, err = cli("execute", "space", "switch-to", ws.global_index(shown))
    time.sleep(0.8)
    seen = flight.since(mark, commands=1)
    sp["already_showing"] = {"exit": code, "out": out.strip()[:200], "err": err.strip()[:200],
                             "sa_asked": seen["asked"] if seen else None, "layout_same": ws.shape() == before}
    before = ws.shape()
    pid = ws.dock_pid()
    mark = flight.mark()
    code, out, err = cli("execute", "space", "switch-to", len(ws.order()) + 1)
    time.sleep(0.8)
    seen = flight.since(mark, commands=1)
    sp["out_of_range"] = {"exit": code, "out": out.strip()[:200], "err": err.strip()[:200],
                          "sa_asked": seen["asked"] if seen else None, "layout_same": ws.shape() == before,
                          "dock_alive": ws.dock_pid() == pid and ws.handshake() is not None}
    say("special: already shown asked %s; out of range asked %s, exit %s" % (
        sp["already_showing"]["sa_asked"], sp["out_of_range"]["sa_asked"], sp["out_of_range"]["exit"]))


def phase_methods(ctx):
    m = {"original": ctx.original_method}
    ctx.result["methods"] = m
    uuid, pair = switch_pair()
    if not uuid:
        m["error"] = "no display has two desktops to switch between"
        return
    flight = Flight(WORK + "/flight.txt")
    n = ctx.expect["switch_counts"]["per_method"]
    try:
        for method in ("auto", "scripting_addition", "gesture"):
            r = {"set": set_switch_method(method)}
            m[method] = r
            if not r["set"]:
                continue
            mark = flight.mark()
            recs = []
            for _ in range(n):
                cur = ws.current_space(uuid)
                target = pair[1] if cur == pair[0] else pair[0]
                recs.append(rift_switch(ctx, uuid, target))
                time.sleep(0.4)
            # Gesture mode sends commands too, so a blind recorder still
            # reads as None there rather than as "never asked".
            seen = flight.since(mark, commands=len(recs))
            r.update({"n": len(recs), "landed": sum(1 for x in recs if x.get("landed")),
                      "overshoot": sum(1 for x in recs if x.get("overshoot")),
                      "latency_ms": stats([x.get("latency_ms") for x in recs]),
                      "sa_asked": seen["asked"] if seen else None, "sa_true": seen["true"] if seen else None,
                      "switches": recs})
            say("method %s: landed %d/%d, SA asked %s (true %s), overshoot %d" % (
                method, r["landed"], r["n"], r["sa_asked"], r["sa_true"], r["overshoot"]))
    finally:
        if ctx.original_method:
            set_switch_method(ctx.original_method)
        m["final"] = switch_method()
        m["restored"] = m["final"] == ctx.original_method
    for d in ctx.preflight["layout"]:
        if d["uuid"] == uuid and d["current"] in spaces_on(uuid) and ws.current_space(uuid) != d["current"]:
            ws.sa_focus(d["current"])


# ----------------------------------------------------------------- occupant

def occupy(ctx, uuid):
    """Park a window of the harness's own on the desktop `uuid` shows now, in
    the middle of the display, and keep it there until the run restores.

    rift's display record destroys "litter": a desktop macOS minted at a
    display change (any plug or unplug in the last fifteen minutes, which the
    other harnesses make all the time) once it is blank, unshown and not its
    display's only desktop. Moving a desktop onto the probe display with
    focus, or taking a window fullscreen there, leaves the probe display's own
    desktop exactly that, and the record destroyed it in an early run -- the
    guest lost a desktop to this harness. A window on it makes it occupied,
    which the record respects. The middle of the display keeps it clear of
    any Dock edge the visibility phase reads."""
    shown = ws.current_space(uuid)
    occ = getattr(ctx, "occupant", None)
    if occ and occ.get("space") == shown and occ["proc"].poll() is None \
            and ws.window_spaces(occ["number"]) == [shown]:
        return occ
    # A laggyapp window (no stall) that rift itself carries to the display,
    # with `display move-window`: a window an app moves onto another display
    # with its own setFrame was never put on any desktop by the window server
    # in the guest, so it protected nothing.
    proc = subprocess.Popen([ws.LAGGYAPP] + OCCUPANT_ARGS, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    ctx.children.append(proc)
    ctx.save_state()
    title = "laggy %sms/%sms" % tuple(OCCUPANT_ARGS)
    win = wait_for(lambda: next((w for w in ws.window_list(owner="laggyapp") if w["pid"] == proc.pid
                                 and w["name"] == title and w["layer"] == 0), None), 10.0, 0.25)
    if not win:
        return None
    rw = wait_for(lambda: rift_window(win["number"]), 8.0, 0.5)
    moved = None
    if rw and ws.window_spaces(win["number"]) != [shown]:
        wid = rw.get("id") or {}
        cli("execute", "window", "focus", "--window-id", json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")}),
            "--window-server-id", win["number"])
        time.sleep(0.6)
        code, out, err = cli("execute", "display", "move-window", "--uuid", uuid, "--window-id", wid.get("idx"))
        moved = {"exit": code, "reply": (out or err).strip()[:120]}
    # The window server's word, which is what the record asks.
    on = wait_for(lambda: ws.window_spaces(win["number"]) == [shown], 6.0, 0.25)
    rec = rift_window(win["number"])
    bounds = next((v["bounds"] for v in ws.window_list(owner="laggyapp") if v["number"] == win["number"]), None)
    ctx.occupant = {"proc": proc, "space": shown, "number": win["number"], "frame": bounds, "moved": moved,
                    "window_server_spaces": ws.window_spaces(win["number"]),
                    "rift_files_it_under": (rec or {}).get("_space"), "ok": bool(on)}
    ctx.result.setdefault("occupants", []).append({k: v for k, v in ctx.occupant.items() if k != "proc"})
    say("occupant window %s on desktop %s: window server %s, rift %s, frame %s" % (
        win["number"], shown, ctx.occupant["window_server_spaces"], ctx.occupant["rift_files_it_under"], bounds))
    return ctx.occupant


# ---------------------------------------------------------- desktops of ours

def create_space(ctx, anchor):
    """A desktop of the harness's own, made by the addition's SPACE_CREATE next
    to `anchor`, recorded before anything else can go wrong."""
    uuid = ws.display_of(anchor)
    before = set(ws.order())
    reply, ms = ws.sa_create(anchor)
    new = wait_for(lambda: [s for s in spaces_on(uuid) if s not in before], 5.0)
    if not new:
        return None
    ctx.temp_spaces.append(new[0])
    ctx.save_state()
    return new[0]


def destroy_space(sid, ctx=None):
    """SPACE_DESTROY one desktop, first showing a neighbour if it is the one
    on screen, and wait for the window server to drop it."""
    uuid = ws.display_of(sid)
    if uuid is None:
        if ctx and sid in ctx.temp_spaces:
            ctx.temp_spaces.remove(sid)
        return True
    if ws.current_space(uuid) == sid:
        others = [s for s in desktops_on(uuid) if s != sid]
        if others:
            ws.sa_focus(others[0])
            time.sleep(0.8)
    ws.sa_destroy(sid)
    gone = wait_for(lambda: sid not in ws.order(), 5.0)
    if gone and ctx and sid in ctx.temp_spaces:
        ctx.temp_spaces.remove(sid)
        ctx.save_state()
    return bool(gone)


# --------------------------------------------------------------- forgotten

def phase_forgotten(ctx):
    """SA-04: a desktop id the window server has forgotten, sent through every
    space command the payload has. Dock crashed comparing a NULL display uuid
    once, and the addition was gone until reloaded."""
    f = {"probes": []}
    ctx.result["forgotten"] = f
    uuid = main_uuid()
    desks = desktops_on(uuid)
    if not desks:
        f["why"] = "no desktop on the main display to anchor a new one"
        return
    anchor = desks[-1]
    sid = create_space(ctx, anchor)
    if sid is None:
        f["why"] = "SPACE_CREATE made no desktop"
        return
    f["created_after"] = anchor
    f["created_last"] = spaces_on(uuid)[-1] == sid
    if not destroy_space(sid, ctx):
        f["why"] = "SPACE_DESTROY did not remove the harness's own desktop %s" % sid
        return
    f["forgotten_id"] = sid
    before = ws.shape()
    pid = ws.dock_pid()

    def probe(op, send, expect_reply=False):
        reply, ms = send()
        time.sleep(0.6)
        hs = ws.handshake(timeout=1.0)
        rec = {"op": op, "reply": (reply[0] if reply else ("closed" if reply == b"" else None)),
               "ms": ms, "dock_alive": ws.dock_pid() == pid and hs is not None,
               "handshake_ms": hs["ms"] if hs else None, "layout_same": ws.shape() == before}
        f["probes"].append(rec)

    probe("focus", lambda: ws.sa_send(ws.OP_SPACE_FOCUS, struct.pack("=Q", sid)))
    probe("destroy", lambda: ws.sa_destroy(sid))
    probe("move it after a live desktop", lambda: ws.sa_move(sid, anchor))
    probe("move a live desktop after it", lambda: ws.sa_move(anchor, sid))
    probe("create next to it", lambda: ws.sa_create(sid))
    probe("focus id 0", lambda: ws.sa_send(ws.OP_SPACE_FOCUS, struct.pack("=Q", 0)))
    probe("focus an id never issued", lambda: ws.sa_send(ws.OP_SPACE_FOCUS, struct.pack("=Q", 0x7FFFFFFFFFFF)))
    # rift's own path to it: the global index the desktop had is now past the
    # end of the list.
    flight = Flight(WORK + "/flight.txt")
    mark = flight.mark()
    idx = len(ws.order()) + 1
    code, out, err = cli("execute", "space", "switch-to", idx)
    time.sleep(0.8)
    seen = flight.since(mark, commands=1)
    hs = ws.handshake(timeout=1.0)
    f["rift_switch"] = {"index": idx, "exit": code, "out": out.strip()[:200], "err": err.strip()[:200],
                        "sa_asked": seen["asked"] if seen else None,
                        "dock_alive": ws.dock_pid() == pid and hs is not None,
                        "layout_same": ws.shape() == before}
    created_by_probe = [s for s in ws.order() if s not in [x for d in before for x in d["spaces"]]]
    for s in created_by_probe:
        destroy_space(s, ctx)
    f["stray_desktops"] = created_by_probe
    say("forgotten desktop %s: %s" % (sid, ", ".join("%s->%s%s" % (p["op"], p["reply"], "" if p["dock_alive"] else " DOCK DIED")
                                                    for p in f["probes"])))


# ------------------------------------------------------------ Dock visibility

def observe_dock(ctx, display, orientation, label):
    park_pointer(away_from=display["uuid"])
    time.sleep(0.9)
    reading = ws.dock_strip_rows(display, orientation, WORK + "/shot-" + re.sub(r"\W+", "-", label))
    bars = [w for w in ws.window_list(owner="Dock") if w["layer"] == 20]
    reading["dock_window"] = bars[0] if bars else None
    return reading


def classify(rows, calibration):
    if calibration <= 0:
        return "unknown"
    if rows >= 0.5 * calibration:
        return "visible"
    if rows <= 0.15 * calibration:
        return "hidden"
    return "unclear"


def find_window(owner, name_part, timeout=10.0):
    def look():
        for w in ws.window_list(owner=owner):
            if name_part in (w["name"] or "") and w["layer"] == 0:
                return w
        return None
    return wait_for(look, timeout, 0.25)


def rift_window(wsid):
    for sid in ws.order():
        for w in query("windows", "--space-id", sid) or []:
            if w.get("window_server_id") == wsid:
                w["_space"] = sid
                return w
    return None


def phase_dock_visibility(ctx):
    """SA-06: after a teleport into a native-fullscreen space the Dock hides,
    and after one out of it the Dock comes back. Dock's visibility controller
    hears of a switch only from Dock's own transition, so the payload has to
    hand it the new space itself; without that the Dock stayed hidden on the
    desktop and up over the app."""
    dv = {"steps": []}
    ctx.result["dock_visibility"] = dv
    display, bar = ws.dock_display()
    if display is None:
        dv["error"] = "could not tell which display the Dock is on (Dock windows: %s)" % bar
        return
    orientation = ws.dock_orientation()
    dv.update({"dock_display": display["bounds"], "orientation": orientation})
    uuid = display["uuid"]
    home = ws.current_space(uuid)
    flight = Flight(WORK + "/flight.txt")
    occupy(ctx, uuid)
    cal = observe_dock(ctx, display, orientation, "calibration")
    dv["calibration_rows"] = cal["rows"]
    dv["detector_ok"] = cal["rows"] >= 60
    if not dv["detector_ok"]:
        dv["error"] = "the detector does not see the Dock on its own desktop (%d lines)" % cal["rows"]
        return
    doc_dir = WORK + "/fs"
    os.makedirs(doc_dir, exist_ok=True)
    doc = "%s/%s.txt" % (doc_dir, FULLSCREEN_DOC)
    with open(doc, "w") as fh:
        fh.write("scripting-addition harness: Dock visibility across a teleport\n")
    ctx.fullscreen = {"doc": doc, "textedit_was_running": ctx.preflight.get("textedit_running"),
                      "home": home, "uuid": uuid, "wsid": None, "space": None}
    ws.run(["/usr/bin/open", "-F", "-a", "TextEdit", doc], timeout=20)
    w = find_window("TextEdit", FULLSCREEN_DOC, 15.0)
    if not w:
        dv["error"] = "TextEdit never showed the harness's document"
        return
    ctx.fullscreen["wsid"] = w["number"]
    rw = wait_for(lambda: rift_window(w["number"]), 8.0, 0.5)
    if not rw:
        dv["error"] = "rift does not know the harness's TextEdit window"
        return
    wid = rw.get("id") or {}
    if ws.display_of(rw["_space"]) != uuid:
        cli("execute", "display", "move-window", "--uuid", uuid, "--window-id", wid.get("idx"))
        time.sleep(1.5)
    cli("execute", "window", "focus", "--window-id", json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")}),
        "--window-server-id", w["number"])
    time.sleep(1.0)
    before = set(ws.order())
    for _ in range(3):
        ws.run([ws.DTOOL, "fullscreen"], timeout=10)
        fs = wait_for(lambda: [s for s in spaces_on(uuid) if s not in before and
                               next((d["types"].get(s) for d in ws.layout() if d["uuid"] == uuid), None) == 4], 6.0, 0.3)
        if fs:
            break
        ws.run(["/usr/bin/open", "-a", "TextEdit"], timeout=10)
        time.sleep(1.0)
    else:
        fs = None
    if not fs:
        dv["error"] = "TextEdit did not go native fullscreen on the Dock's display (layout %s)" % ws.layout()
        return
    space = fs[0]
    ctx.fullscreen["space"] = space
    dv["fullscreen_space_type"] = 4
    time.sleep(1.5)

    def step(name, expect, target=None):
        rec = {"step": name, "expect": expect}
        if target is not None:
            mark = flight.mark()
            sw = rift_switch(ctx, uuid, target)
            seen = flight.since(mark, commands=1)
            rec.update({"teleport": True, "landed": sw.get("landed"), "latency_ms": sw.get("latency_ms"),
                        "sa_asked": seen["asked"] if seen else None,
                        "sa_true": (seen["true"] == seen["asked"] and seen["asked"] > 0) if seen else None})
        reading = observe_dock(ctx, display, orientation, name)
        rec["rows"] = reading["rows"]
        rec["seen"] = classify(reading["rows"], dv["calibration_rows"])
        rec["dock_window"] = reading.get("dock_window")
        rec["shows"] = ws.current_space(uuid)
        dv["steps"].append(rec)
        say("dock: %s -> %s (%d lines)" % (name, rec["seen"], rec["rows"]))
        return rec

    native = step("native fullscreen (control)", None)
    dv["control_hidden"] = native["seen"] == "hidden"
    for i in (1, 2):
        step("teleport out of fullscreen #%d" % i, "visible", home)
        step("teleport into fullscreen #%d" % i, "hidden", space)
    close_fullscreen_doc(ctx)
    after = step("after the fullscreen window closed (control)", None)
    dv["control_visible_after"] = after["seen"] == "visible"


def close_fullscreen_doc(ctx):
    """Close the harness's own document from inside its fullscreen space,
    which takes the space with it, and quit TextEdit if this run started it."""
    fs = ctx.fullscreen
    if not fs or not fs.get("wsid"):
        return True
    uuid, wsid = fs["uuid"], fs["wsid"]
    gone = lambda: not ws.window_list(owner="TextEdit", numbers={wsid})
    for attempt in range(3):
        if gone():
            break
        if fs.get("space") in spaces_on(uuid) and ws.current_space(uuid) != fs["space"]:
            ws.sa_focus(fs["space"])
            time.sleep(1.0)
        ws.run(["/usr/bin/open", "-a", "TextEdit"], timeout=10)
        time.sleep(1.0)
        if attempt == 2:
            ws.run([ws.DTOOL, "fullscreen"], timeout=10)
            time.sleep(2.5)
        ws.run([ws.DTOOL, "key", "13", "cmd"], timeout=10)
        wait_for(gone, 5.0, 0.3)
    closed = gone()
    # The space goes with its last window, a beat after it, at the end of
    # the transition back.
    if fs.get("space"):
        wait_for(lambda: fs["space"] not in ws.order(), 6.0, 0.3)
    if not fs.get("textedit_was_running"):
        ws.run(["/usr/bin/killall", "TextEdit"], timeout=10)
        time.sleep(1.0)
    left = bool(fs.get("space")) and fs["space"] in ws.order()
    if not left and fs.get("home") in spaces_on(uuid) and ws.current_space(uuid) != fs["home"]:
        ws.sa_focus(fs["home"])
        time.sleep(0.8)
    if closed and not left:
        ctx.fullscreen = None
    return closed and not left


# ---------------------------------------------------------------- recovery

def phase_recovery(ctx):
    """SA-08: `killall Dock` takes the payload with it. rift's supervisor
    notices within a poll, reruns the user's own `sudo ... sa load` from
    run_on_start with -n, and replays the settings the payload held. Timed
    from the kill to `sa status` healthy, then checked by switching."""
    r = {}
    ctx.result["recovery"] = r
    bound = ctx.expect["bounds"]["recovery_healthy_s"]
    before = ws.handshake()
    r["attributes_before"] = before["attributes"] if before else None
    r["dock_pid_before"] = ws.dock_pid()
    log_start = count_lines(RIFT_LOG)
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 1))
    uuid, pair = switch_pair()
    flight = Flight(WORK + "/flight.txt")
    mark = flight.mark()
    t0 = time.monotonic()
    ws.run(["/usr/bin/killall", "Dock"], timeout=10)
    # One switch while the payload is gone, sent without waiting on it so the
    # recovery clock below is not held up: `auto` must ask, hear nothing, and
    # fall back to the gesture rather than stall.
    wait_for(lambda: ws.handshake(timeout=0.2) is None, 3.0, 0.05)
    outage = {}
    proc = None
    if uuid:
        cur = ws.current_space(uuid)
        outage["target"] = pair[1] if cur == pair[0] else pair[0]
        outage["at_s"] = round(time.monotonic() - t0, 2)
        proc = subprocess.Popen([ws.CLI, "execute", "space", "switch-to", str(ws.global_index(outage["target"]))],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    dock_back = socket_back = healthy = None
    status_after = None
    while time.monotonic() - t0 < bound + 15:
        pid = ws.dock_pid()
        if dock_back is None and pid and pid != r["dock_pid_before"]:
            dock_back = time.monotonic() - t0
        hs = ws.handshake(timeout=0.3)
        if hs and socket_back is None:
            socket_back = time.monotonic() - t0
        if hs:
            st = sa_status()
            if st["healthy"]:
                healthy = time.monotonic() - t0
                status_after = st
                break
        time.sleep(0.1)
    if proc is not None:
        try:
            outage["exit"] = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    r.update({"dock_back_s": round(dock_back, 2) if dock_back is not None else None,
              "socket_back_s": round(socket_back, 2) if socket_back is not None else None,
              "healthy_s": round(healthy, 2) if healthy is not None else None,
              "dock_pid_after": ws.dock_pid(), "status_after": status_after})
    seen = flight.since(mark, commands=1 if proc else 0)
    if outage and seen:
        mine = seen["commands"][0] if seen["commands"] else {}
        outage["sa_asked"] = mine.get("asked")
        outage["sa_true"] = sum(1 for a in mine.get("answers", []) if a == "true")
    if outage:
        outage["landed"] = ws.current_space(uuid) == outage["target"]
    r["outage_switch"] = {k: outage.get(k) for k in ("at_s", "exit", "landed", "sa_asked", "sa_true")}
    if healthy is None:
        r["error"] = "the addition was not healthy %ds after killall Dock" % (bound + 15)
    after = ws.handshake()
    r["attributes_after"] = after["attributes"] if after else None
    # The supervisor re-applies the animation on its next tick after the
    # payload answers; give it two polls before reading its log.
    pid_after = r["dock_pid_after"]
    wait_for(lambda: any("re-applied the space switch animation" in l and "dock=%s" % pid_after in l
                         for l in read_lines_from(RIFT_LOG, log_start)), 8.0, 0.5)
    lines = read_lines_from(RIFT_LOG, log_start)
    keep = [l for l in lines if "osax" in l or "scripting addition" in l]
    r["supervisor"] = {
        "stopped": any("stopped answering" in l for l in lines),
        "asked_back": any("asked for the scripting addition back" in l for l in lines),
        "reapplied": any("re-applied the space switch animation" in l and "dock=%s" % pid_after in l for l in lines),
        "failed": [l[-240:] for l in lines if "could not reload the scripting addition" in l],
        "lines": [l[-240:] for l in keep][:20]}
    r["dock_log"] = dock_log_since(since, pid_after, already_log_time=True)
    # No cooldown: the first switches after the reload go through the addition.
    if uuid:
        mark = flight.mark()
        recs = []
        for _ in range(2):
            cur = ws.current_space(uuid)
            target = pair[1] if cur == pair[0] else pair[0]
            recs.append(rift_switch(ctx, uuid, target))
            time.sleep(0.3)
        seen = flight.since(mark, commands=len(recs))
        r["post_switch"] = {"n": len(recs), "landed": sum(1 for x in recs if x.get("landed")),
                            "sa_asked": seen["asked"] if seen else None, "sa_true": seen["true"] if seen else None,
                            "seconds_after_kill": round(time.monotonic() - t0, 1)}
    code, out, err = ws.run(["/usr/bin/sudo", "-n", ws.RIFT, "sa", "load"], timeout=90)
    r["sa_load"] = {"exit": code, "out": out.strip(), "err": err.strip()}
    say("recovery: dock back %ss, socket %ss, healthy %ss; supervisor %s; outage switch %s; post %s; sa load: %s" % (
        r["dock_back_s"], r["socket_back_s"], r["healthy_s"],
        {k: r["supervisor"][k] for k in ("stopped", "asked_back", "reapplied")},
        r["outage_switch"], r.get("post_switch"), out.strip() or err.strip()))


# ------------------------------------------------------------ reload race

REPORTS = ws.HOME + "/Library/Logs/DiagnosticReports"


def dock_reports():
    try:
        return sorted(f for f in os.listdir(REPORTS) if f.startswith("Dock-") and f.endswith(".ips"))
    except OSError:
        return []


def read_report(name):
    """The parts of a Dock crash report that say where it died: the exception
    and the faulting thread's top frames, by image and symbol."""
    try:
        with open(os.path.join(REPORTS, name)) as fh:
            head, body = fh.read().split("\n", 1)
        j = json.loads(body)
    except (OSError, ValueError):
        return {"name": name, "unreadable": True}
    images = j.get("usedImages") or []
    thread = (j.get("threads") or [{}])[j.get("faultingThread", 0)]
    frames = []
    for fr in (thread.get("frames") or [])[:5]:
        img = images[fr["imageIndex"]] if fr.get("imageIndex") is not None and fr["imageIndex"] < len(images) else {}
        frames.append("%s+%s %s" % (img.get("name") or "?", hex(fr.get("imageOffset", 0)), fr.get("symbol") or ""))
    exc = j.get("exception") or {}
    return {"name": name, "exception": "%s %s" % (exc.get("signal"), exc.get("subtype")),
            "queue": thread.get("queue"), "frames": frames}


def wait_recovered(ctx, pid_before, t0, bound):
    out = {}
    while time.monotonic() - t0 < bound:
        pid = ws.dock_pid()
        if "dock_back_s" not in out and pid and pid != pid_before:
            out["dock_back_s"] = round(time.monotonic() - t0, 2)
        hs = ws.handshake(timeout=0.3)
        if hs and "socket_back_s" not in out:
            out["socket_back_s"] = round(time.monotonic() - t0, 2)
        if hs and sa_status()["healthy"]:
            out["healthy_s"] = round(time.monotonic() - t0, 2)
            return out
        time.sleep(0.2)
    return out


def phase_space_crash(ctx):
    """Opt-in. Dock has crashed in the guest four times (SIGSEGV reading 0x38
    inside Dock's addSpace, then its removeSpace, called from the addition's
    create and destroy blocks), each time at the first desktop create or
    destroy on display B after a block of `space create` and `space destroy`
    run with `space_target = "focus"`. This runs that sequence with rift's own
    commands on desktops it makes itself, and stops at the first crash:

      1. pointer on B, `space create`: made-B, shown on B
      2. pointer on A, `space create`: made-A, shown on A
      3. space_target = "focus", the menu bar on A, the pointer on B:
         `space create` (made-F), then `space destroy` of the active desktop
      4. space_target back to "pointer", the pointer on B: first a
         SPACE_FOCUS probe of display B straight to the addition, which reads
         the same ivars the create and destroy blocks do but cannot crash,
         then `space destroy` (B shows made-B), and if Dock survived that,
         `space create` on B

    A destroy is only ever sent while the desktop it would take is one this
    cell made. A crash is recorded with its report's faulting frames, the
    recovery and rift's supervisor lines, then everything the cell made is
    destroyed through the addition. Every Dock restart is disruptive for the
    shared guest, which is why nothing runs this unless asked."""
    sc = {"steps": []}
    ctx.result["space_crash"] = sc
    lay = ws.layout()
    main = main_uuid()
    other = next((d["uuid"] for d in lay if d["uuid"] != main), None)
    if other is None or ws.handshake() is None:
        sc["error"] = "needs two displays and the addition loaded"
        return
    labels = {main: "A", other: "B"}
    original_target = ((config_get() or {}).get("settings") or {}).get("space_target")
    sc["space_target_before"] = original_target
    reports_before = set(dock_reports())
    mine = []
    bound = ctx.expect["bounds"]["recovery_healthy_s"]
    crashed = {}

    def centre(uuid):
        x, y, w, h = display_bounds(uuid)["bounds"]
        return x + w / 2, y + h / 2

    def pointer_to(uuid):
        ws.post_pointer(*centre(uuid))
        wait_for(lambda: ws.pointer() == [int(c) for c in centre(uuid)], 1.0, 0.1)

    def menu_bar_to(uuid):
        # A click in the middle of that display's menu bar, clear of the
        # menus on its left and the status items on its right.
        if ws.menu_bar_display() == uuid:
            return True
        x, y, w, h = display_bounds(uuid)["bounds"]
        ws.run([ws.MTOOL, "click", str(int(x + w / 2)), str(int(y + 8))], timeout=5)
        return bool(wait_for(lambda: ws.menu_bar_display() == uuid, 2.0, 0.1))

    def step(name, op, guard=None):
        """Run one rift space command; record what it did and whether Dock
        survived it. `guard` is the desktop a destroy would take, which must
        be this cell's own, or the step is skipped."""
        rec = {"step": name, "op": op, "pointer_on": labels.get(next(
                   (d["uuid"] for d in ws.displays() if _inside(ws.pointer(), d["bounds"])), None)),
               "menu_bar_on": labels.get(ws.menu_bar_display()), "active": ws.active_space()}
        if op == "destroy" and (guard is None or guard not in mine):
            rec["skipped"] = "the desktop it would take (%s) is not one this cell made" % guard
            sc["steps"].append(rec)
            say("space crash: %s skipped (%s)" % (name, rec["skipped"]))
            return rec
        before = list(ws.order())
        pid = ws.dock_pid()
        log_start = count_lines(RIFT_LOG)
        t0 = time.monotonic()
        code, out, err = cli("execute", "space", op, timeout=30)
        wait_for(lambda: list(ws.order()) != before or ws.dock_pid() != pid, 4.0, 0.2)
        time.sleep(2.5)
        rec.update({"exit": code, "reply": (out or err).strip()[:160]})
        if ws.dock_pid() != pid:
            rec["crashed"] = True
            rec["recovery"] = wait_recovered(ctx, pid, t0, bound + 15)
            pid_after = ws.dock_pid()
            wait_for(lambda: any("re-applied the space switch animation" in l and "dock=%s" % pid_after in l
                                 for l in read_lines_from(RIFT_LOG, log_start)), 8.0, 0.5)
            lines = read_lines_from(RIFT_LOG, log_start)
            rec["supervisor"] = {
                "stopped": any("stopped answering" in l for l in lines),
                "asked_back": any("asked for the scripting addition back" in l for l in lines),
                "reapplied": any("re-applied the space switch animation" in l and "dock=%s" % pid_after in l
                                 for l in lines),
                "failed": [l[-200:] for l in lines if "could not reload the scripting addition" in l]}
            wait_for(lambda: set(dock_reports()) - reports_before, 10.0, 0.5)
            new = sorted(set(dock_reports()) - reports_before)
            rec["reports"] = [read_report(n) for n in new]
            reports_before.update(new)
            crashed[name] = True
        after = list(ws.order())
        rec["made"] = [x for x in after if x not in before]
        rec["took"] = [x for x in before if x not in after]
        for x in rec["made"]:
            mine.append(x)
            ctx.temp_spaces.append(x)
        for x in rec["took"]:
            if x in mine:
                mine.remove(x)
            if x in ctx.temp_spaces:
                ctx.temp_spaces.remove(x)
        ctx.save_state()
        rec["made_on"] = [labels.get(ws.display_of(x)) for x in rec["made"]]
        sc["steps"].append(rec)
        say("space crash: %s: %s -> %s%s" % (name, op, "DOCK CRASHED" if rec.get("crashed") else "Dock survived",
                                             " (made %s on %s)" % (rec["made"], rec["made_on"]) if rec["made"] else
                                             " (took %s)" % rec["took"] if rec["took"] else ""))
        return rec

    try:
        pointer_to(other)
        made_b = step("1 create, pointer on B", "create")
        if crashed:
            return
        if not made_b.get("made"):
            sc["error"] = "`space create` with the pointer on B made no desktop to work with"
            return
        pointer_to(main)
        made_a = step("2 create, pointer on A", "create")
        if crashed or not made_a.get("made"):
            return
        set_config("settings.space_target", "focus")
        time.sleep(1.0)
        menu_bar_to(main)
        pointer_to(other)
        made_f = step("3a create, space_target focus, menu bar on A, pointer on B", "create")
        if crashed:
            return
        time.sleep(1.0)
        menu_bar_to(main)
        pointer_to(other)
        step("3b destroy, space_target focus, menu bar on A, pointer on B", "destroy", guard=ws.active_space())
        if crashed:
            return
        set_config("settings.space_target", original_target or "pointer")
        time.sleep(1.0)
        pointer_to(other)
        # The probe: the payload's own lookup of display B, through a command
        # that answers instead of crashing. SPACE_FOCUS finds the display's
        # entry in Dock's _displaySpaces by its _currentSpace -- the same walk
        # the create and destroy blocks make before calling into Dock.
        shown_b = ws.current_space(other)
        others_b = [x for x in desktops_on(other) if x != shown_b]
        probe = {"shown": shown_b}
        if others_b:
            verdict, ms = ws.sa_focus(others_b[0])
            time.sleep(0.8)
            probe.update({"to": others_b[0], "verdict": verdict, "landed": ws.current_space(other) == others_b[0]})
            back, _ = ws.sa_focus(shown_b)
            time.sleep(0.8)
            probe["back"] = back
        sc["probe_b"] = probe
        say("space crash: SPACE_FOCUS probe of display B: %s" % probe)
        step("4a destroy, pointer on B", "destroy", guard=ws.current_space(other))
        if crashed:
            return
        time.sleep(1.0)
        pointer_to(other)
        step("4b create, pointer on B", "create")
    finally:
        if ((config_get() or {}).get("settings") or {}).get("space_target") != (original_target or "pointer"):
            set_config("settings.space_target", original_target or "pointer")
        sc["crashed_at"] = sorted(crashed)
        # What the cell made goes, through the addition directly, once Dock
        # is answering again.
        wait_for(lambda: ws.handshake(timeout=0.3) is not None, bound, 0.5)
        time.sleep(3.0)
        for x in list(mine):
            if x in ws.order() and destroy_space(x, ctx):
                mine.remove(x)
        sc["left_behind"] = [x for x in mine if x in ws.order()]


def _inside(point, bounds):
    if not point:
        return False
    x, y, w, h = bounds
    return x <= point[0] < x + w and y <= point[1] < y + h


def set_config(path, value):
    code, out, err = cli("execute", "config", "set", "--", path, json.dumps(value))
    return code == 0


# ---------------------------------------------------------------- restore

def end_children(procs):
    for p in procs:
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:  # noqa: BLE001
            try:
                p.kill()
            except OSError:
                pass


def restore(ctx):
    problems, steps = [], []
    stop_load(ctx)
    # The occupant goes last, once every display shows its own desktop again:
    # until then it is what keeps the probe display's desktop from being
    # retired as litter.
    occupant = ctx.occupant["proc"] if ctx.occupant else None
    end_children([p for p in ctx.children if p is not occupant])
    ctx.children = [p for p in ctx.children if p is occupant]
    for args in SEAM_ARGS:
        ws.run(["/usr/bin/pkill", "-f", "%s %s" % (ws.LAGGYAPP, " ".join(args))], timeout=5)
    if ctx.fullscreen:
        if close_fullscreen_doc(ctx):
            steps.append("closed the harness's fullscreen document")
        else:
            problems.append("the harness's TextEdit document or its fullscreen space is still there")
    if ctx.original_method and switch_method() != ctx.original_method:
        if set_switch_method(ctx.original_method):
            steps.append("space_switch_method back to %s" % ctx.original_method)
        else:
            problems.append("could not put space_switch_method back to %s" % ctx.original_method)
    for sid in list(ctx.temp_spaces):
        if destroy_space(sid, ctx):
            steps.append("destroyed the harness's desktop %s" % sid)
        else:
            problems.append("the harness's desktop %s is still there" % sid)
    hs = ws.handshake()
    version = (ctx.result.get("status") or {}).get("version")
    if hs is None or (version and hs["version"] != version):
        code, out, err = ws.run(["/usr/bin/sudo", "-n", ws.RIFT, "sa", "load"], timeout=90)
        steps.append("sa load: %s" % (out or err).strip())
        if ws.handshake() is None:
            problems.append("the addition is not loaded at the end of the run")
    if ctx.sudoers_original is not None and read_rule() != ctx.sudoers_original:
        if write_rule(ctx.sudoers_original):
            steps.append("put the sudoers rule back")
        else:
            problems.append("the sudoers rule differs from what it was")
    for d in ctx.preflight.get("layout") or []:
        if d["current"] in spaces_on(d["uuid"]) and ws.current_space(d["uuid"]) != d["current"]:
            ws.sa_focus(d["current"])
            time.sleep(0.6)
    final = ws.shape()
    before = ctx.preflight.get("layout") or []
    had = {s for d in before for s in d["spaces"]}
    now = {s for d in final for s in d["spaces"]}
    record = display_record_actions(ctx)
    ctx.result["display_record_actions"] = record
    retired = {a["desktop"] for a in record if a.get("desktop")}
    vanished, appeared = sorted(had - now), sorted(now - had)
    ctx.result["layout_change"] = {"vanished": vanished, "appeared": appeared, "retired_by_rift": sorted(retired)}
    for sid in vanished:
        if sid in retired:
            steps.append("desktop %s was destroyed by rift's display record as litter during the run" % sid)
        else:
            problems.append("desktop %s disappeared during the run and nothing in rift's log says why" % sid)
    if appeared:
        steps.append("desktops %s appeared during the run (macOS mints one for a display left without)" % appeared)
    for d in before:
        if d["current"] in now and next((x["current"] for x in final if x["uuid"] == d["uuid"]), None) != d["current"]:
            problems.append("display %s shows %s, not %s as it did" % (
                d["uuid"], next((x["current"] for x in final if x["uuid"] == d["uuid"]), None), d["current"]))
    shape_before = [(len(d["spaces"]), d["spaces"].index(d["current"]) if d["current"] in d["spaces"] else None)
                    for d in before]
    shape_now = [(len(d["spaces"]), d["spaces"].index(d["current"]) if d["current"] in d["spaces"] else None)
                 for d in final]
    if shape_before != shape_now and not vanished:
        problems.append("the desktops are not as they were: %s, was %s" % (final, before))
    if occupant is not None:
        end_children([occupant])
        ctx.children = []
        ctx.occupant = None
        time.sleep(1.0)
    ws.run(["/usr/bin/pkill", "-f", "%s %s" % (ws.LAGGYAPP, " ".join(OCCUPANT_ARGS))], timeout=5)
    if ctx.preflight.get("pointer"):
        ws.post_pointer(*ctx.preflight["pointer"])
    if ws.rift_pid() != ctx.preflight.get("rift_pid"):
        problems.append("rift's pid changed during the run (%s -> %s)" % (ctx.preflight.get("rift_pid"), ws.rift_pid()))
    ctx.result["restore"] = {"ok": not problems, "problems": problems, "steps": steps,
                             "final_layout": final}
    if not problems:
        try:
            os.remove(STATE)
        except OSError:
            pass
    else:
        ctx.save_state()
    return not problems


def display_record_actions(ctx):
    """What rift's display record did to desktops during the run, from its
    log: the litter it destroyed and the desktops it sent back."""
    out = []
    for line in read_lines_from(RIFT_LOG, ctx.preflight.get("rift_log_lines") or 0):
        if "Destroyed a blank desktop" in line or "Sent a desktop back" in line:
            m = re.search(r"desktop=(\d+)", line)
            out.append({"desktop": int(m.group(1)) if m else None, "line": line.strip()[-200:]})
    return out


def run_phase(ctx, name, fn, *args):
    say("")
    say("== %s" % name)
    started = time.monotonic()
    try:
        fn(ctx, *args)
        ctx.result["phases_run"].append(name)
    except Exception:  # noqa: BLE001 -- one phase failing must not cost the others
        tb = traceback.format_exc()
        ctx.result["phases_failed"][name] = tb[-1500:]
        say("phase %s raised:\n%s" % (name, tb))
    ctx.result.setdefault("phase_seconds", {})[name] = round(time.monotonic() - started, 1)
