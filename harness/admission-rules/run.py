#!/usr/bin/env python3
"""admission-rules: which windows rift manages, and what it tiles and floats, under which app rules.

On the host (drives the guest through a copy of scripts/vm-exec, one locked
run per batch of groups: core; manage,real; rules,config):

    run.py --baseline [--groups G,...]   record baseline/<rift --version>/<group>.json and MATRIX.md
    run.py --check [--groups G,...]      run again and classify every difference from the newest baseline
    run.py --baseline --selftest-first   the live selftest inside the first batch's lock
    run.py --selftest                    offline: mutate the newest baseline, require --check to catch each mutation
    run.py --selftest --live             and, in the guest, require wrong expectations to fail on a live run
    run.py --ingest LOG [--check]        take a saved vm-exec log instead of running (record, or check)
    run.py --list                        the groups and what they hold

In the guest (what vm-exec runs; the lead's form):

    scripts/vm-exec --push harness/admission-rules harness/admission-rules/run.py --record --group core
    scripts/vm-exec --push harness/admission-rules harness/admission-rules/run.py --record --group manage,real
    scripts/vm-exec --push harness/admission-rules harness/admission-rules/run.py --check --group core
    scripts/vm-exec --push harness/admission-rules harness/admission-rules/run.py --selftest-live

A group installs each of its fixture configs into ~/.config/rift/config.toml in
turn (the guest's own file with its app_rules array replaced; hot reload picks
it up, and the run waits until `config get` shows exactly the fixture's rules),
launches admitapp processes whose windows each carry one admission
characteristic, and records for every window: the AX identity rift itself read
(from its flight recorder), whether `query windows` lists it, whether it is
tiled, floating or in limbo, and what `window toggle-float` -- the developer's
Alt+Shift+T -- does to it, putting each toggle back afterwards. The original
config is backed up byte for byte before the first change and restored before
the run ends; a run that cannot show the file and the running config both back
as they were exits 3 and names the backup. Every fixture also checks that none
of rift's own windows (found by rift's pid in the window server's list) is ever
admitted.

The record is printed between markers for the host to keep. See README.md.
"""
import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# vm-exec pushes this script to ~/rift-harness/harness/run.py and the harness
# directory beside it as ~/rift-harness/harness/admission-rules/, together
# with chaos.py; in the checkout the data sits next to the script.
IN_GUEST = (HERE / "admission-rules").is_dir() and (HERE / "chaos.py").exists()
DATA = HERE / "admission-rules" if IN_GUEST else HERE
FIXTURES = DATA / "fixtures"
BASELINES = DATA / "baseline"
REPO = None if IN_GUEST else HERE.parent.parent

BEGIN = "===ADMISSION-RULES-BEGIN==="
END = "===ADMISSION-RULES-END==="
REGRESSION = "REGRESSION"
REVIEW = "REVIEW"
SCHEMA = 1

HOME = Path.home()
BIN = HOME / "rift-harness" / "bin"
CLI = str(BIN / "rift-cli")
RIFT = str(BIN / "rift")
DTOOL = str(BIN / "dtool")
ADMITAPP = BIN / "admitapp"
WORK = HOME / "rift-harness" / "admission-rules"
CONFIG = HOME / ".config" / "rift" / "config.toml"
RIFT_LOG = Path("/tmp/rift.err")
FIXTURE_HEADER = "# admission-rules fixture"

# The apps the helper runs as. Each bundle is a copy of admitapp inside an
# .app with its own Info.plist, assembled in the guest at the start of a run;
# "plain" is the bare binary, which has no bundle id at all.
APPS = {
    "alpha": {"bundle": "AdmitAlpha.app", "id": "com.performave.rift-harness.admit-alpha", "name": "AdmitAlpha"},
    "beta": {"bundle": "AdmitBeta.app", "id": "com.performave.rift-harness.admit-beta", "name": "AdmitBeta"},
    "gamma": {"bundle": "AdmitGamma.app", "id": "com.performave.rift-harness.admit-gamma", "name": "AdmitGamma"},
    # upstream v0.8.6 lets in an AXDialog main window from an install4j or
    # Zulu bundle whose path names "IBKR Desktop" (is_ibkr_desktop_dialog).
    "javalike": {"bundle": "IBKR Desktop (rift harness).app", "id": "com.install4j.rift-harness",
                 "name": "IBKR Desktop (rift harness)"},
    "plain": None,
}

# The developer's catch-all, exactly as his config spells it.
CATCHALL = {"ax_role": "AXWindow", "floating": True}

# Groups, each one locked vm-exec run kept under ten minutes.
GROUPS = {
    "core": {"doc": "the developer's config and no rules at all, every window kind, every toggle; the narrow manage rules",
             "fixtures": ["dev", "none", "manage_narrow"]},
    "manage": {"doc": "manage = true (floating and tiling), manage = false, and role/subrole rules without manage",
               "fixtures": ["manage_true", "manage_true_tile", "manage_false", "role"]},
    "rules": {"doc": "app_name, bundle_id, floating, title rules, only_first_window, shared matchers, name quirks",
              "fixtures": ["app_name", "bundle_id", "floating_true", "title", "title_reapply", "only_first",
                           "shared", "name_quirks", "dup_matcher_field"]},
    "config": {"doc": "workspace assignment, unknown keys (display, window_tags), refused configs, rules changed under open windows",
               "fixtures": ["workspace", "workspace_out_of_range", "unknown_keys", "unknown_inline", "dup_whole",
                            "reload"]},
    "real": {"doc": "real apps: Finder (browser, Get Info, Connect to Server), System Settings, Calculator, Script Editor, TextEdit's open panel, Terminal",
             "fixtures": ["dev", "none"], "real_apps": True},
}
REAL_APPS = ["finder", "system_settings", "calculator", "script_editor", "textedit_open_panel", "terminal"]

# Fields of a cell that a comparison reads.
CELL_FIELDS = ["seen", "ax", "admitted", "state", "display", "toggle"]
BOOL_DEFAULTS = {"floating", "focus", "only_first_window"}


class Broken(Exception):
    """The harness itself could not do what it set out to; the run fails."""


def log(*parts):
    print(*parts, flush=True)


# =================================================================== fixtures

def load_json(path):
    with open(path) as fh:
        return json.load(fh)


def fixture(name):
    fx = load_json(FIXTURES / "rules" / f"{name}.json")
    fx["name"] = name
    fx.setdefault("form", "inline")
    fx.setdefault("catchall", True)
    fx.setdefault("expect", "applied")
    fx.setdefault("processes", ["alpha", "alpha_sheet", "alpha_child", "alpha_modal", "beta", "plain"])
    fx.setdefault("toggle", [])
    return fx


def windows_spec():
    return load_json(FIXTURES / "windows.json")["processes"]


def guards():
    return load_json(FIXTURES / "guards.json")


def unstable():
    try:
        return load_json(FIXTURES / "unstable.json").get("cells", [])
    except OSError:
        return []


def fixture_rules(fx):
    rules = [dict(rule) for rule in fx.get("app_rules", [])]
    if fx["form"] != "original" and fx["catchall"]:
        rules.append(dict(CATCHALL))
    return rules


def toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {toml_value(v)}" for k, v in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    raise Broken(f"cannot write {value!r} as TOML")


def rules_block(rules):
    lines = ["app_rules = [\n"]
    for rule in rules:
        lines.append("  " + toml_value(rule) + ",\n")
    lines.append("]\n")
    return lines


def rules_tables(rules):
    out = []
    for rule in rules:
        out.append("\n[[virtual_workspaces.app_rules]]\n")
        for key, value in rule.items():
            out.append(f"{key} = {toml_value(value)}\n")
    return out


TABLE_HEADER = re.compile(r"^\s*\[\[?\s*[A-Za-z0-9_.\"-]+\s*\]\]?\s*(#.*)?$")


def table_headers(text):
    return [line.strip() for line in text.splitlines() if TABLE_HEADER.match(line)]


def table_bounds(lines, table):
    header = f"[{table}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        raise Broken(f"the guest's config has no {header}")
    end = next((i for i in range(start + 1, len(lines)) if TABLE_HEADER.match(lines[i])), len(lines))
    return start, end


def set_in_table(text, table, key, value):
    """`text` with `key = value` in `[table]`: the existing line replaced, or
    a new one under the header."""
    lines = text.splitlines(keepends=True)
    start, end = table_bounds(lines, table)
    for i in range(start + 1, end):
        stripped = lines[i].lstrip()
        if stripped.startswith(key) and stripped[len(key):].lstrip().startswith("="):
            lines[i] = f"{key} = {toml_value(value)}\n"
            return "".join(lines)
    lines.insert(start + 1, f"{key} = {toml_value(value)}\n")
    return "".join(lines)


def replace_rules(text, new_lines):
    """The guest's config with its inline `app_rules = [...]` replaced by
    `new_lines` (nothing, for the table form)."""
    lines = text.splitlines(keepends=True)
    start_vw, end_vw = table_bounds(lines, "virtual_workspaces")
    start = next((i for i in range(start_vw + 1, end_vw)
                  if re.match(r"^\s*app_rules\s*=\s*\[", lines[i])), None)
    if start is None:
        raise Broken("the guest's config has no app_rules array in [virtual_workspaces]")
    depth, end = 0, None
    for i in range(start, len(lines)):
        code = lines[i].split("#", 1)[0] if i > start else lines[i].split("=", 1)[1].split("#", 1)[0]
        # Brackets inside strings would miscount; the developer's rules hold
        # none, and a miscount fails loudly below rather than writing junk.
        depth += code.count("[") - code.count("]")
        if depth <= 0:
            end = i
            break
    if end is None:
        raise Broken("could not find the end of the app_rules array")
    return "".join(lines[:start] + new_lines + lines[end + 1:])


def render(fx, original, backup_path):
    """The config text a fixture installs."""
    if fx["form"] == "original":
        return original
    rules = fixture_rules(fx)
    if fx["form"] == "tables":
        text = replace_rules(original, [])
    else:
        text = replace_rules(original, rules_block(rules))
    for path, value in (fx.get("settings") or {}).items():
        table, key = path.rsplit(".", 1)
        text = set_in_table(text, table, key, value)
    for key, value in (fx.get("virtual_workspaces") or {}).items():
        text = set_in_table(text, "virtual_workspaces", key, value)
    if fx["form"] == "tables":
        text = text.rstrip("\n") + "\n" + "".join(rules_tables(rules))
    # A splice that ate a table would install a config missing half its
    # settings; check every table the original has is still there.
    kept = [h for h in table_headers(text) if h != "[[virtual_workspaces.app_rules]]"]
    if kept != table_headers(original):
        raise Broken(f"rendering {fx['name']} changed the config's tables: {table_headers(original)} -> {kept}")
    header = (f"{FIXTURE_HEADER} \"{fx['name']}\": an admission-rules run is using this file. "
              f"The original is {backup_path}\n")
    return header + text


def norm_rule(rule, known=None):
    out = {}
    for key, value in rule.items():
        if known is not None and key not in known:
            continue
        if value is None:
            continue
        if key in BOOL_DEFAULTS and value is False:
            continue
        out[key] = value
    return out


# ===================================================================== guest

def run(args, timeout=20):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", str(exc)


def cli(*args, timeout=20):
    return run([CLI] + [str(a) for a in args], timeout=timeout)


def query(*args):
    code, out, _ = cli("query", *args)
    if code != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def one_line(text, limit=300):
    text = " ".join(line.strip() for line in (text or "").splitlines() if line.strip())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def rift_pid():
    code, out, _ = run(["pgrep", "-f", f"^{RIFT}$"])
    pids = [line for line in out.splitlines() if line.strip()]
    return int(pids[0]) if code == 0 and pids else None


def rift_version():
    _, out, _ = run([RIFT, "--version"])
    return out.replace("rift ", "", 1).strip() or "unknown"


def get_config():
    for _ in range(4):
        code, out, err = cli("execute", "config", "get")
        if code == 0 and out:
            try:
                return json.loads(out)
            except ValueError:
                pass
        time.sleep(0.5)
    raise Broken(f"`config get` failed: {one_line(err)}")


def running_rules(config=None):
    config = config or get_config()
    return list(((config.get("virtual_workspaces") or {}).get("app_rules")) or [])


def effective(config):
    return {"settings": config.get("settings"), "virtual_workspaces": config.get("virtual_workspaces")}


def log_offset():
    try:
        return RIFT_LOG.stat().st_size
    except OSError:
        return 0


LOG_LINE = re.compile(r"^\S*\s*\d{4}-\d\d-\d\d \S+\s+(?:\d+ms\s+)?(\w+) (\S+) (.*)$")


def rift_said(since, words=("config", "rule", "Ignored", "rejected", "workspace")):
    """rift's own log lines about config and rules since `since`, without timestamps."""
    try:
        with open(RIFT_LOG, "rb") as fh:
            fh.seek(since)
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        match = LOG_LINE.match(line)
        if not match:
            continue
        level, target, message = match.groups()
        if level in ("WARN", "ERROR") and any(w.lower() in (target + message).lower() for w in words):
            out.append(one_line(f"{level} {target}: {message}", 400))
    return out


def reload_lines(since):
    try:
        with open(RIFT_LOG, "rb") as fh:
            fh.seek(since)
            return fh.read().decode("utf-8", "replace").count("Config reloaded successfully")
    except OSError:
        return 0


def wait_for(predicate, timeout=10.0, step=0.25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def cg_windows(pids=None):
    code, out, _ = run([str(ADMITAPP), "list"] + [str(p) for p in (pids or [])])
    rows = []
    for line in out.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def frontmost():
    _, out, _ = run([str(ADMITAPP), "front"])
    try:
        return json.loads(out)
    except ValueError:
        return {}


def displays():
    return query("displays") or []


def display_signature(ds=None):
    out = []
    for d in ds if ds is not None else displays():
        f = d.get("frame") or {}
        o, s = f.get("origin") or {}, f.get("size") or {}
        out.append([round(o.get("x", 0)), round(o.get("y", 0)), round(s.get("width", 0)), round(s.get("height", 0))])
    return sorted(out)


def environment():
    """What this run ran against: rift's displays, each screen's frame and
    visible frame, and the Dock's settings. Other harnesses change the
    display set and move the Dock between runs, legitimately, so every
    recording carries them."""
    code, out, _ = run([str(ADMITAPP), "screens"])
    try:
        screens = json.loads(out) if code == 0 else {}
    except ValueError:
        screens = {}
    ds = displays()
    return {
        "displays": display_signature(ds),
        "display_names": [d.get("name") for d in ds],
        "screens": screens.get("screens") or [],
        "dock": screens.get("dock") or {},
    }


def is_tiled(w):
    if "is_tiled" in w:
        return bool(w["is_tiled"])
    return not w.get("is_floating")


def observe():
    """Every window rift lists on a desktop some display is showing, by
    window-server id. Unfiltered `query windows` answers for one display's
    shown desktop only, so ask per desktop."""
    out = {}
    for d in displays():
        space = d.get("space")
        if space is None:
            continue
        for w in query("windows", "--space-id", space) or []:
            wsid = w.get("window_server_id")
            if wsid is None:
                continue
            out[int(wsid)] = {
                "display": d.get("name"),
                "tiled": is_tiled(w),
                "floating": bool(w.get("is_floating")),
                "focused": bool(w.get("is_focused")),
                "id": w.get("id"),
                "app": w.get("app_name"),
                "bundle_id": w.get("bundle_id"),
                "min_size": w.get("min_size"),
            }
    return out


def state_of(entry):
    if not entry:
        return "absent"
    if entry["tiled"]:
        return "tiled"
    if entry["floating"]:
        return "floating"
    return "limbo"


def states(snapshot):
    return {wsid: state_of(entry) for wsid, entry in snapshot.items()}


def rift_identities(wsids):
    """What rift itself read for each window: the last WindowInfo its flight
    recorder holds for that window-server id. This is the check that the
    helper's AX overrides reached rift -- a window asked to be an AXDialog
    that rift read as AXStandardWindow tests nothing -- and it tells a window
    rift turned away from one it never registered at all."""
    path = WORK / "trace-dump.txt"
    try:
        path.unlink()
    except OSError:
        pass
    code, _, err = cli("execute", "trace", "dump", path, timeout=90)
    if code != 0 or not path.exists():
        raise Broken(f"`trace dump` failed: {one_line(err)}")
    text = path.read_text(errors="replace")
    path.unlink()
    decoder = json.JSONDecoder()
    found = {}
    for wsid in wsids:
        needle = f'"sys_id":{wsid}'
        pos, last = 0, None
        while True:
            i = text.find(needle, pos)
            if i < 0:
                break
            pos = i + 1
            if text[i + len(needle):i + len(needle) + 1] not in (",", "}"):
                continue
            j = i
            # The object's own opening brace is a few nested ones back (its
            # frame comes first); try each until one decodes to the window.
            for _ in range(10):
                j = text.rfind("{", 0, j)
                if j < 0:
                    break
                try:
                    obj, _end = decoder.raw_decode(text, j)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("sys_id") == wsid and "ax_role" in obj:
                    last = obj
                    break
        if last is not None:
            found[wsid] = {
                "ax_role": last.get("ax_role"),
                "ax_subrole": last.get("ax_subrole"),
                "is_root": last.get("is_root"),
                "is_standard": last.get("is_standard"),
            }
    return found


# ------------------------------------------------------------------- the guard

class Guard:
    """The guest's config as it was found, and the means to put it back."""

    def __init__(self):
        WORK.mkdir(parents=True, exist_ok=True)
        self.marker = WORK / "restore-pending.json"
        self.recover_stale()
        self.original = CONFIG.read_bytes()
        self.text = self.original.decode("utf-8")
        if self.text.startswith(FIXTURE_HEADER):
            raise Broken("the guest's config is an admission-rules fixture, not the developer's; "
                         f"put the original back first ({self.text.splitlines()[0]})")
        self.sha = hashlib.sha256(self.original).hexdigest()
        self.mode = CONFIG.stat().st_mode & 0o7777
        backups = WORK / "config-backups"
        backups.mkdir(exist_ok=True)
        self.backup = backups / f"config.toml.{time.strftime('%Y%m%d-%H%M%S')}.{os.getpid()}"
        self.backup.write_bytes(self.original)
        self.marker.write_text(json.dumps({"backup": str(self.backup), "sha": self.sha, "pid": os.getpid()}))
        self.installed = None
        self.start_config = get_config()
        self.start_effective = effective(self.start_config)
        self.start_rules = running_rules(self.start_config)
        known = set()
        for rule in self.start_rules:
            known |= set(rule)
        self.known_keys = known or None

    def recover_stale(self):
        """A run that died before restoring leaves its marker; put its backup
        back if the file is still one of this harness's fixtures."""
        if not self.marker.exists():
            return
        try:
            stale = json.loads(self.marker.read_text())
        except ValueError:
            stale = {}
        pid = stale.get("pid")
        alive = False
        if pid:
            try:
                os.kill(int(pid), 0)
                alive = True
            except OSError:
                alive = False
        if alive:
            raise Broken(f"another admission-rules run (pid {pid}) holds the config")
        backup = Path(stale.get("backup", ""))
        current = CONFIG.read_bytes()
        if current.decode("utf-8", "replace").startswith(FIXTURE_HEADER) and backup.is_file():
            CONFIG.write_bytes(backup.read_bytes())
            log(f"admission-rules: a previous run left a fixture installed; restored {backup}")
            time.sleep(2)
        self.marker.unlink()

    def install(self, text):
        # In place, the way an editor that saves into the same file does.
        with open(CONFIG, "wb") as fh:
            fh.write(text.encode("utf-8"))
        self.installed = text

    def restore(self):
        """The file back byte for byte, and the running config back to what it
        was; raises if either cannot be shown."""
        if CONFIG.read_bytes() != self.original:
            with open(CONFIG, "wb") as fh:
                fh.write(self.original)
        os.chmod(CONFIG, self.mode)
        if hashlib.sha256(CONFIG.read_bytes()).hexdigest() != self.sha:
            raise Broken(f"RESTORE FAILED: {CONFIG} does not match its backup at {self.backup}")
        back = wait_for(lambda: effective(get_config()) == self.start_effective, timeout=8, step=0.5)
        if not back:
            cli("execute", "config", "reload")
            back = wait_for(lambda: effective(get_config()) == self.start_effective, timeout=6, step=0.5)
        if not back:
            raise Broken("RESTORE FAILED: the file is back but the running config is not the one found at the start; "
                         f"backup at {self.backup}")
        self.marker.unlink()
        self.installed = None


def install_fixture(guard, fx):
    """Install a fixture and wait for the running rules to be exactly its
    rules. Returns the fixture-level outcome."""
    text = render(fx, guard.text, guard.backup)
    expected = [norm_rule(r, guard.known_keys) for r in
                (guard.start_rules if fx["form"] == "original" else fixture_rules(fx))]
    before = [norm_rule(r, guard.known_keys) for r in running_rules()]
    if fx["form"] != "original" and before == expected:
        # A refusal leaves the old rules in force, and when they are already
        # the fixture's, a refused reload reads exactly like an applied one
        # (unknown_inline after unknown_keys did). Start from the original.
        guard.install(guard.text)
        wait_for(lambda: [norm_rule(r, guard.known_keys) for r in running_rules()] != expected, timeout=8, step=0.3)
        before = [norm_rule(r, guard.known_keys) for r in running_rules()]
    offset = log_offset()
    started = time.time()
    if fx["form"] == "original" and CONFIG.read_bytes() == guard.original and before == expected:
        took = True
    else:
        guard.install(text)
        if fx["expect"] == "refused":
            # The watcher debounces for 250 ms and a reload takes milliseconds;
            # three seconds is long enough that a reload that was going to
            # land, has.
            time.sleep(3)
            took = [norm_rule(r, guard.known_keys) for r in running_rules()] == expected
        else:
            took = bool(wait_for(lambda: [norm_rule(r, guard.known_keys) for r in running_rules()] == expected,
                                 timeout=8, step=0.3))
    raw_after = running_rules()
    after = [norm_rule(r, guard.known_keys) for r in raw_after]
    outcome = "applied" if took else ("refused" if after == before else "other")
    # Keys this build does not know: in the fixture, and in no rule the
    # running config reports (every known key is reported, null when unset).
    known = set(guard.known_keys or ()) | {k for r in raw_after for k in r}
    unknown = sorted({k for r in fixture_rules(fx) for k in r} - known) \
        if fx["form"] != "original" and known else []
    return {
        "outcome": outcome,
        "expected_outcome": fx["expect"],
        "unknown_to_build": unknown,
        "reload_s": round(time.time() - started, 2),
        "rift_said": rift_said(offset),
        # rift's own word that a reload went in, which a refused one never
        # gets: a parse failure during hot reload is otherwise silent.
        "reloaded_lines": reload_lines(offset),
    }


# ----------------------------------------------------------------- helpers

def prepare_helper():
    """Build ~/rift-harness/bin/admitapp from the pushed source when it is
    missing or older than the source, and assemble the bundles around it."""
    source = DATA / "admitapp.m"
    stamp = WORK / "admitapp.sha256"
    want = hashlib.sha256(source.read_bytes()).hexdigest() if source.exists() else None
    have = stamp.read_text().strip() if stamp.exists() else None
    if want and (not ADMITAPP.exists() or have != want):
        code, out, err = run(["clang", "-fobjc-arc", "-framework", "Cocoa", "-o", str(ADMITAPP), str(source)],
                             timeout=180)
        if code != 0:
            raise Broken(f"could not build admitapp: {one_line(err or out, 600)}")
        stamp.write_text(want + "\n")
        log(f"admission-rules: built {ADMITAPP} from {source}")
    if not ADMITAPP.exists():
        raise Broken(f"{ADMITAPP} is missing and there is no source to build it from")
    apps = WORK / "apps"
    apps.mkdir(parents=True, exist_ok=True)
    for key, app in APPS.items():
        if not app:
            continue
        code, out, err = run([str(ADMITAPP), "bundle", str(apps / app["bundle"]), app["id"], app["name"]])
        if code != 0:
            raise Broken(f"could not assemble {app['bundle']}: {one_line(err or out)}")
    return want


def placement_screens(screens):
    """The main display's visible frame and another display's, if any, as
    [x, y, w, h] in rift's coordinates."""
    rows = screens or []
    main = next((s["visible_frame"] for s in rows if s.get("main")), None) or [0, 31, 2147, 1137]
    second = next((s["visible_frame"] for s in rows if not s.get("main")), None)
    return main, second


def kill_stale_helpers(clear=False):
    """Kill any helper a previous run left behind (they all run from a spec
    under WORK/run/) and, at the start of a run, clear their files."""
    run(["pkill", "-9", "-f", str(WORK / "run") + "/"])
    if clear:
        shutil.rmtree(WORK / "run", ignore_errors=True)
        backups = sorted((WORK / "config-backups").glob("config.toml.*")) if (WORK / "config-backups").is_dir() else []
        for old in backups[:-20]:
            old.unlink()


class Helper:
    """One admitapp process and the windows it opened."""

    def __init__(self, name, spec, rundir, nonce, index):
        self.name, self.spec, self.rundir, self.nonce, self.index = name, spec, rundir, nonce, index
        self.app = APPS[spec["app"]]
        self.spec_path = rundir / f"{name}.json"
        self.status_path = rundir / f"{name}.status.json"
        self.cmd_path = rundir / f"{name}.cmd"
        self.log_path = rundir / f"{name}.log"
        self.proc = None
        self.tags = [w["tag"] for w in spec["windows"]]

    def executable(self):
        if self.app is None:
            return str(ADMITAPP)
        return str(WORK / "apps" / self.app["bundle"] / "Contents" / "MacOS" / "admitapp")

    def start(self, only=None, screens=None):
        main, second = placement_screens(screens)
        windows = []
        for i, w in enumerate(self.spec["windows"]):
            if only and w["tag"] not in only:
                continue
            w = {k: v for k, v in w.items() if k != "doc"}
            w["title"] = f"{w.get('title', w['tag'])} {self.nonce}"
            if "retitle" in w:
                w["retitle"] = dict(w["retitle"], title=f"{w['retitle']['title']} {self.nonce}")
            if w.get("frame") == "second_display":
                # Wherever the other display is today; on the main one when
                # there is none, which the cell's `display` then shows.
                x, y, sw, sh = second or main
                w["frame"] = [x + sw / 2 - 240, y + sh / 2 - 160, 480, 320]
            elif "frame" not in w:
                col, row = i % 6, i // 6
                x, y = main[0], main[1]
                w["frame"] = [x + 60 + col * 340 + self.index * 12, y + 60 + row * 230 + self.index * 12, 320, 200]
            elif isinstance(w["frame"], list):
                # Fixture frames are relative to the main display's visible area.
                w["frame"] = [main[0] + w["frame"][0], main[1] + w["frame"][1], w["frame"][2], w["frame"][3]]
            windows.append(w)
        spec = {
            "policy": self.spec.get("policy", "regular"),
            "activate": True,
            "status": str(self.status_path),
            "commands": str(self.cmd_path),
            "nonce": self.nonce,
            "windows": windows,
        }
        if self.spec.get("policy_after"):
            spec["policy_after"] = self.spec["policy_after"]
        self.spec_path.write_text(json.dumps(spec, indent=1))
        for p in (self.status_path, self.cmd_path):
            try:
                p.unlink()
            except OSError:
                pass
        self.expected = [w["tag"] for w in windows]
        self.log_fh = open(self.log_path, "w")
        self.proc = subprocess.Popen([self.executable(), "run", str(self.spec_path)], stdout=self.log_fh,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        self.started = time.time()

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    def status(self):
        try:
            return json.loads(self.status_path.read_text())
        except (OSError, ValueError):
            return None

    def windows(self):
        status = self.status() or {}
        return {w["tag"]: w for w in status.get("windows", [])}

    def ready(self):
        """Every window has its id and is on screen (sheets and children too)."""
        windows = self.windows()
        return all(tag in windows and windows[tag].get("wsid", 0) > 0 and windows[tag].get("visible")
                   for tag in self.expected)

    def command(self, line, wait=1.0):
        before = (self.status() or {}).get("written_at", 0)
        self.cmd_path.write_text(line + "\n")
        try:
            os.kill(self.pid, signal.SIGUSR1)
        except OSError:
            return False
        return bool(wait_for(lambda: (self.status() or {}).get("written_at", 0) > before, timeout=wait, step=0.05))

    def quit(self):
        if not self.proc or self.proc.poll() is not None:
            return
        self.command("quit", wait=0.5)
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        try:
            self.log_fh.close()
        except Exception:
            pass


# ------------------------------------------------------------------ toggles

def focus(entry, wsid):
    wid = entry.get("id") or {}
    if wid.get("pid") is None or wid.get("idx") is None:
        return False
    code, out, _ = cli("execute", "window", "focus", "--window-id",
                       json.dumps({"pid": wid["pid"], "idx": wid["idx"]}), "--window-server-id", wsid)
    return code == 0


def toggle_float():
    code, out, err = cli("execute", "window", "toggle-float")
    return code, one_line(err or out, 240)


OWN_WSIDS = set()


def toggle_cell(wsid, helper, tag, budget):
    """Alt+Shift+T against one window, and back. Admitted windows are focused
    through rift; one rift does not list is brought to the front by its own
    app, the way a click would. Every other window's state is compared before
    and after, because a toggle that misses its window lands on another."""
    if time.time() > budget:
        return {"attempted": False, "why": "out of time"}
    before_all = observe()
    before = state_of(before_all.get(wsid))
    result = {"attempted": True, "before": before}
    if before != "absent":
        if not wait_for(lambda: focus(before_all[wsid], wsid) and observe().get(wsid, {}).get("focused"),
                        timeout=2.5, step=0.4):
            result["focus"] = "rift could not focus it"
            # A person would click it. Its own app fronting it is the closest
            # thing, and whether rift then calls it focused is recorded too.
            if helper is not None:
                helper.command(f"front {tag}")
                if wait_for(lambda: observe().get(wsid, {}).get("focused"), timeout=1.5, step=0.2):
                    result["focus"] = "rift could not focus it; focused once its app fronted it"
                else:
                    result["focus"] = "rift could not focus it, nor saw it focused when its app fronted it"
    elif helper is not None:
        focused_before = {w for w, e in before_all.items() if e["focused"]}
        # Activation is a request macOS can turn down while another app is
        # being activated, so ask again before giving up on the window.
        front = {}
        for _ in range(3):
            helper.command(f"front {tag}")
            # rift hears of the new key window from the app's AX
            # notifications, a beat later. Wait for its focus to move off
            # whatever it was on, or the toggle lands on the window focused
            # before for the wrong reason.
            wait_for(lambda: {w for w, e in observe().items() if e["focused"]} != focused_before
                     or not focused_before, timeout=1.5, step=0.2)
            time.sleep(0.3)
            front = frontmost()
            if front.get("pid") == helper.pid:
                break
        result["front_pid_matches"] = front.get("pid") == helper.pid
        if not result["front_pid_matches"]:
            # Pressing the key now would toggle whatever is in front, which
            # is not this window and may not be ours.
            result["attempted"] = False
            result["why"] = f"could not bring it to the front ({front.get('name')} is)"
            return result
    else:
        result["attempted"] = False
        result["why"] = "not admitted and not ours to front"
        return result
    code, message = toggle_float()
    result["exit"] = code
    if code != 0:
        result["message"] = message
    after_all = wait_for(lambda: (lambda o: o if state_of(o.get(wsid)) != before else None)(observe()),
                         timeout=1.5, step=0.25) or observe()
    result["after"] = state_of(after_all.get(wsid))
    changed = []
    for other, was in states(before_all).items():
        if other == wsid:
            continue
        now = state_of(after_all.get(other))
        if now != was:
            changed.append({"wsid": other, "was": was, "now": now, "own": other in OWN_WSIDS})
    result["others_changed"] = changed
    # Put back what moved: this window first, then anything it hit instead.
    # A window the toggle pulled in from nowhere cannot be pushed out again
    # by toggling; it goes when its app quits at the end of the fixture.
    if before == "absent" and result["after"] != "absent":
        result["pulled_in"] = True
    elif result["after"] not in (before, "absent"):
        result["restored"] = bool(restore_state(wsid, before, after_all))
    for c in changed:
        if c["was"] != "absent" and c["now"] != "absent":
            c["restored"] = bool(restore_state(c["wsid"], c["was"], after_all))
    return result


def restore_state(wsid, want, snapshot):
    for _ in range(2):
        entry = snapshot.get(wsid) or observe().get(wsid)
        if not entry:
            return False
        if state_of(entry) == want:
            return True
        if wait_for(lambda: focus(entry, wsid) and observe().get(wsid, {}).get("focused"), timeout=2.0, step=0.4):
            toggle_float()
            if wait_for(lambda: state_of(observe().get(wsid)) == want, timeout=1.5, step=0.25):
                return True
        snapshot = observe()
    return state_of(observe().get(wsid)) == want


# ----------------------------------------------------------------- fixtures

def own_windows_check(pid=None):
    """None of rift's own windows -- overlay panels, the halo, the menu bar
    item -- is ever listed as a managed window. `pid` points the check at
    another process, which is how the selftest proves it can fail."""
    pid = pid or rift_pid()
    mine = cg_windows([pid]) if pid else []
    listed = observe()
    admitted = [w["wsid"] for w in mine if int(w["wsid"]) in listed]
    return {"rift_pid_found": pid is not None, "rift_windows": len(mine),
            "rift_layers": sorted({w.get("layer") for w in mine}), "admitted": admitted}


def settle(helpers, extra=0.0, timeout=14.0):
    """Wait for every helper's windows to be up, past any policy switch, and
    then for rift's answer to stop changing."""
    wait_for(lambda: all(h.ready() for h in helpers), timeout=8, step=0.25)
    latest = max([h.started for h in helpers] or [time.time()])
    for h in helpers:
        after = h.spec.get("policy_after")
        if after:
            latest = max(latest, h.started + float(after.get("delay", 2)))
        for w in h.spec["windows"]:
            if "retitle" in w:
                latest = max(latest, h.started + float(w["retitle"].get("delay", 2)))
    floor = latest + 2.5 + extra
    deadline = time.time() + timeout
    last, stable_since = None, None
    while time.time() < deadline:
        snap = states(observe())
        if snap == last:
            if stable_since and time.time() - stable_since >= 1.0 and time.time() >= floor:
                return snap
        else:
            last, stable_since = snap, time.time()
        time.sleep(0.4)
    return last


def fidelity(spec, ident):
    """Whether rift read the role and subrole the helper was asked to report:
    None when nothing was asked or rift never read the window."""
    asked_role, asked_subrole = spec.get("role"), spec.get("subrole")
    if not ident or not (asked_role or asked_subrole):
        return None
    return ((not asked_role or ident["ax_role"] == asked_role)
            and (not asked_subrole or ident["ax_subrole"] == asked_subrole))


def cells_for(helpers, snapshot, identities, fx_name):
    cells = {}
    for h in helpers:
        status = h.status() or {}
        windows = {w["tag"]: w for w in status.get("windows", [])}
        for tag in h.expected:
            w = windows.get(tag)
            key = f"{h.name}:{tag}"
            if not w or not w.get("wsid"):
                cells[key] = {"error": "the helper never reported this window"}
                continue
            wsid = int(w["wsid"])
            entry = snapshot.get(wsid)
            ident = identities.get(wsid)
            spec = next(s for s in h.spec["windows"] if s["tag"] == tag)
            cell = {
                "wsid": wsid,
                "helper": {k: w.get(k) for k in ("level", "layer", "behavior", "style", "class", "is_sheet",
                                                  "parent_wsid", "visible", "on_active_space", "bounds")},
                "app": {"bundle_id": status.get("bundle_id"), "name": status.get("name"),
                        "policy": status.get("policy")},
                "seen": ident is not None,
                "ax": f"{ident['ax_role']}/{ident['ax_subrole']}" if ident else None,
                "is_root": ident.get("is_root") if ident else None,
                "admitted": entry is not None,
                "state": state_of(entry),
                "display": entry.get("display") if entry else None,
            }
            if spec.get("min_size"):
                # What rift reports as the window's minimum (IC-09): the
                # declared one where the window server passes it on, else one
                # it has learnt, else nothing.
                cell["min_size"] = entry.get("min_size") if entry else None
            faithful = fidelity(spec, ident)
            if faithful is not None:
                cell["fidelity"] = faithful
            cells[key] = cell
    return cells


def wsid_helper_map(helpers):
    out = {}
    for h in helpers:
        for tag, w in h.windows().items():
            if w.get("wsid"):
                out[int(w["wsid"])] = (h, tag)
    return out


def launch(fx, nonce, only=None):
    procs = windows_spec()
    screens = environment()["screens"]
    rundir = WORK / "run" / f"{fx['name']}-{nonce}"
    rundir.mkdir(parents=True, exist_ok=True)
    helpers = []
    for i, name in enumerate(fx["processes"]):
        h = Helper(name, procs[name], rundir, nonce, i)
        h.start(only=(only or {}).get(name), screens=screens)
        helpers.append(h)
        time.sleep(0.15)
    return helpers


def toggles_for(fx, cells, helpers, budget):
    targets = fx["toggle"]
    owners = {}
    for h in helpers:
        for tag in h.expected:
            owners[f"{h.name}:{tag}"] = (h, tag)
    keys = list(cells) if targets == "all" else [k for k in targets if k in cells]
    for key in keys:
        cell = cells[key]
        if "wsid" not in cell:
            continue
        h, tag = owners[key]
        cell["toggle"] = toggle_cell(cell["wsid"], h, tag, budget)


def run_fixture(guard, fx, nonce, budget):
    started = time.time()
    try:
        result = run_fixture_inner(guard, fx, nonce, budget)
    except Broken:
        raise
    except Exception as exc:
        # One fixture's surprise must not cost the rest of a locked run;
        # it is recorded, and the run fails on it.
        import traceback
        log(f"    fixture {fx['name']} raised: {traceback.format_exc(limit=4)}")
        kill_stale_helpers()
        result = {"doc": fx.get("doc"), "error": f"{type(exc).__name__}: {exc}"}
    result["elapsed_s"] = round(time.time() - started, 1)
    return result


def run_fixture_inner(guard, fx, nonce, budget):
    log(f"--- fixture {fx['name']}: {fx.get('doc', '')[:110]}")
    if fx.get("kind") == "reload":
        result = {"doc": fx.get("doc")}
        result.update(run_reload(guard, fx, nonce, budget))
        log(f"    config {result['reload']['outcome']} under open windows")
        return result
    result = {"doc": fx.get("doc"), "reload": install_fixture(guard, fx)}
    log(f"    config {result['reload']['outcome']} (expected {fx['expect']}) in {result['reload']['reload_s']}s"
        + (f"; unknown to this build: {result['reload']['unknown_to_build']}" if result['reload']['unknown_to_build'] else ""))
    foreign_before = states(observe())
    helpers = launch(fx, nonce)
    try:
        settle(helpers)
        OWN_WSIDS.clear()
        OWN_WSIDS.update(wsid_helper_map(helpers))
        snapshot = observe()
        identities = rift_identities(sorted(wsid_helper_map(helpers)))
        cells = cells_for(helpers, snapshot, identities, fx["name"])
        if fx.get("record_workspace"):
            record_workspaces(cells)
        result["own_windows"] = own_windows_check()
        toggles_for(fx, cells, helpers, budget)
        result["own_windows_after_toggles"] = own_windows_check()
        result["cells"] = cells
    finally:
        for h in helpers:
            h.quit()
    gone = wait_for(lambda: not any(w for h in helpers for w in cg_windows([h.pid])), timeout=4)
    result["helpers_gone"] = bool(gone)
    # A config without a catch-all reaches other harnesses' windows too:
    # rift applies rules again whenever an app's windows are inventoried,
    # and with nothing to float them they tile. Put them back now, and say so.
    result["foreign_changed"] = foreign_check(foreign_before)
    if result["foreign_changed"]:
        log(f"    other apps' windows changed and were put back: {result['foreign_changed']}")
    summarise(fx["name"], result)
    return result


def record_workspaces(cells):
    """Which workspace each window was filed under, by name and index."""
    names = {}
    for d in displays():
        space = d.get("space")
        if space is None:
            continue
        for ws in query("workspaces", "--space-id", space) or []:
            for w in ws.get("windows") or []:
                if w.get("window_server_id") is not None:
                    names[int(w["window_server_id"])] = {"index": ws.get("index"), "name": ws.get("name"),
                                                         "active": ws.get("is_active")}
    for cell in cells.values():
        if "wsid" in cell:
            cell["workspace"] = names.get(cell["wsid"])


def run_reload(guard, fx, nonce, budget):
    """Windows opened under one config, the rules then changed under them."""
    base = fixture(fx["reload_from"])
    base_outcome = install_fixture(guard, base)
    only = {"alpha": fx["reload_windows"]}
    helpers = launch(dict(fx, processes=["alpha"]), nonce, only=only)
    out = {"reload_from": fx["reload_from"], "reload_from_outcome": base_outcome["outcome"]}
    try:
        settle(helpers)
        before = cells_for(helpers, observe(), {}, fx["name"])
        out["reload"] = install_fixture(guard, fx)
        # No space switch, no relaunch: only the reload.
        time.sleep(3)
        identities = rift_identities(sorted(wsid_helper_map(helpers)))
        after = cells_for(helpers, observe(), identities, fx["name"])
        cells = {}
        for key, cell in after.items():
            cell["before_reload"] = before.get(key, {}).get("state")
            cells[f"{key}@reload"] = cell
    finally:
        for h in helpers:
            h.quit()
    wait_for(lambda: not any(w for h in helpers for w in cg_windows([h.pid])), timeout=4)
    # The control: the same windows opened fresh under the new rules.
    helpers = launch(dict(fx, processes=["alpha"]), nonce + "r", only=only)
    try:
        settle(helpers)
        identities = rift_identities(sorted(wsid_helper_map(helpers)))
        for key, cell in cells_for(helpers, observe(), identities, fx["name"]).items():
            cells[f"{key}@relaunch"] = cell
        out["own_windows"] = own_windows_check()
    finally:
        for h in helpers:
            h.quit()
    wait_for(lambda: not any(w for h in helpers for w in cg_windows([h.pid])), timeout=4)
    out["cells"] = cells
    summarise(fx["name"], out)
    return out


def code_for(cell):
    if "error" in cell:
        return "ERR"
    letter = {"tiled": "T", "floating": "F", "limbo": "L", "absent": "-"}[cell["state"]]
    t = cell.get("toggle")
    if not t:
        return letter
    if not t.get("attempted"):
        return letter + "/?"
    after = {"tiled": "T", "floating": "F", "limbo": "L", "absent": "-"}.get(t.get("after"), "?")
    mark = "!" if t.get("others_changed") else ""
    return f"{letter}/{after}{mark}"


def summarise(name, result):
    cells = result.get("cells") or {}
    row = "  ".join(f"{k}={code_for(c)}" for k, c in cells.items())
    log(f"    {row}")


# ---------------------------------------------------------------- real apps

def pids_named(name):
    code, out, _ = run(["pgrep", "-x", name])
    return [int(p) for p in out.split() if p.strip().isdigit()]


def panel_service_pids():
    return [w["pid"] for w in cg_windows() if w.get("owner") == "Open and Save Panel Service"] + \
        pids_named("com.apple.appkit.xpc.openAndSavePanelService")


def new_windows(pids, before, timeout=6.0, min_size=100):
    def found():
        rows = [w for w in cg_windows(pids()) if int(w["wsid"]) not in before and w.get("onscreen")
                and 0 <= (w.get("layer") or 0) < 20 and w["bounds"][2] >= min_size and w["bounds"][3] >= min_size]
        return rows or None
    return wait_for(found, timeout=timeout, step=0.3) or []


def key(code, modifier=None, expect_front=None):
    if expect_front is not None:
        front = frontmost()
        if front.get("pid") not in expect_front:
            return False
    run([DTOOL, "key", str(code)] + ([modifier] if modifier else []))
    time.sleep(0.4)
    return True


def real_cell(label, w, snapshot, identities, owner):
    wsid = int(w["wsid"])
    entry = snapshot.get(wsid)
    ident = identities.get(wsid)
    return {
        "wsid": wsid,
        "owner": owner,
        "helper": {"layer": w.get("layer"), "bounds": w.get("bounds")},
        "seen": ident is not None,
        "ax": f"{ident['ax_role']}/{ident['ax_subrole']}" if ident else None,
        "is_root": ident.get("is_root") if ident else None,
        "admitted": entry is not None,
        "state": state_of(entry),
        "display": entry.get("display") if entry else None,
    }


def still_open(wsids):
    return [int(w["wsid"]) for w in cg_windows() if int(w["wsid"]) in wsids and w.get("onscreen")]


def close_windows(wsids, fallback_keys=(), front_pids=None):
    """Close what a scenario opened: through rift by window-server id first,
    which presses that window's own close button, then with keys sent only
    while the app that owns them is in front."""
    for wsid in wsids:
        cli("execute", "window", "close", "--window-id", wsid)
    wait_for(lambda: not still_open(wsids), timeout=3)
    for code, modifier in fallback_keys:
        for _ in range(len(still_open(wsids))):
            if not key(code, modifier, expect_front=front_pids):
                break
            wait_for(lambda: not still_open(wsids), timeout=1.5)
    return still_open(wsids)


def real_scenario(name, budget):
    """One real app. Returns cells keyed real:<app>:<window>."""
    cells, notes = {}, []
    toggled = []
    started_app = None
    opened = []
    try:
        if name == "finder":
            finder = pids_named("Finder")
            if not finder:
                return {}, ["Finder is not running"]
            before = {int(w["wsid"]) for w in cg_windows(finder)}
            target = WORK / "finder-target.txt"
            target.write_text("admission-rules\n")
            run(["open", "-R", str(target)])
            got = new_windows(lambda: finder, before)
            labels = [("browser", got)]
            before |= {int(w["wsid"]) for w in got}
            if key(34, "cmd", expect_front=finder):
                info = new_windows(lambda: finder, before)
                labels.append(("get_info", info))
                before |= {int(w["wsid"]) for w in info}
            if key(40, "cmd", expect_front=finder):
                connect = new_windows(lambda: finder, before)
                labels.append(("connect_to_server", connect))
            owner_pids = lambda: finder
            owner = "Finder"
        elif name in ("system_settings", "calculator", "terminal", "script_editor"):
            app, process = {
                "system_settings": (["-b", "com.apple.systempreferences"], "System Settings"),
                "calculator": (["-a", "Calculator"], "Calculator"),
                "terminal": (["-a", "Terminal"], "Terminal"),
                "script_editor": (["-a", "Script Editor"], "Script Editor"),
            }[name]
            was_running = bool(pids_named(process))
            before = {int(w["wsid"]) for w in cg_windows(pids_named(process) + panel_service_pids())}
            run(["open"] + app)
            wait_for(lambda: pids_named(process), timeout=8)
            if not was_running:
                started_app = process
            owner_pids = lambda: pids_named(process) + panel_service_pids()
            got = new_windows(owner_pids, before, timeout=8)
            labels = [("main", got)]
            if name == "script_editor":
                before |= {int(w["wsid"]) for w in got}
                if key(45, "cmd", expect_front=pids_named(process)):
                    labels.append(("new_document", new_windows(owner_pids, before)))
            owner = process
        elif name == "textedit_open_panel":
            was_running = bool(pids_named("TextEdit"))
            owner_pids = lambda: pids_named("TextEdit") + panel_service_pids()
            before = {int(w["wsid"]) for w in cg_windows(owner_pids())}
            run(["open", "-a", "TextEdit"])
            wait_for(lambda: pids_named("TextEdit"), timeout=8)
            if not was_running:
                started_app = "TextEdit"
            time.sleep(1.0)
            got = new_windows(owner_pids, before, timeout=1.5)
            if not got and key(31, "cmd", expect_front=pids_named("TextEdit")):
                got = new_windows(owner_pids, before)
            labels = [("open_panel", got)]
            owner = "TextEdit"
        else:
            return {}, [f"no scenario {name}"]
        time.sleep(2.0)  # let rift discover what just opened
        all_new = [w for _, ws in labels for w in ws]
        opened = [int(w["wsid"]) for w in all_new]
        snapshot = observe()
        identities = rift_identities(opened) if opened else {}
        for label, ws in labels:
            if not ws:
                notes.append(f"{label}: no window appeared")
            for i, w in enumerate(ws):
                owner_name = w.get("owner") or owner
                cells[f"real:{name}:{label}" + (f"#{i}" if i else "")] = real_cell(label, w, snapshot, identities,
                                                                                  owner_name)
        # Alt+Shift+T on what rift admitted, and back.
        for key_, cell in cells.items():
            if cell["admitted"]:
                cell["toggle"] = toggle_cell(cell["wsid"], None, None, budget)
                toggled.append(cell["wsid"])
    finally:
        if name == "finder":
            # Escape cancels Connect to Server; Cmd-W closes a Finder window
            # and touches no files (chaos.py closes the guest's stray Finder
            # windows the same way).
            left = close_windows(opened, fallback_keys=((53, None), (13, "cmd")), front_pids=pids_named("Finder"))
        elif name == "textedit_open_panel":
            # Cancel the panel; never a key that could touch a document. Other
            # harnesses use TextEdit, so a panel left up would stall them: try
            # Escape whichever of TextEdit and the panel's service is in front,
            # then rift's close on the panel itself.
            for _ in range(2):
                if not still_open(opened):
                    break
                key(53, expect_front=pids_named("TextEdit") + panel_service_pids())
                wait_for(lambda: not still_open(opened), timeout=1.5)
            left = close_windows(still_open(opened)) if still_open(opened) else []
            if started_app:
                run(["killall", started_app])
                left = []
        elif started_app:
            run(["killall", started_app])
            wait_for(lambda: not pids_named(started_app), timeout=5)
            left = []
        else:
            left = close_windows(opened)
        if left:
            notes.append(f"left open: {left}")
    return cells, notes


def run_real(guard, fx, nonce, budget):
    log(f"--- real apps under {fx['name']}")
    result = {"doc": f"real apps under the {fx['name']} fixture", "reload": install_fixture(guard, fx)}
    cells, notes = {}, []
    for name in REAL_APPS:
        if time.time() > budget:
            notes.append(f"{name}: skipped, out of time")
            continue
        try:
            got, said = real_scenario(name, budget)
        except Broken:
            raise
        except Exception as exc:
            import traceback
            log(f"    real app {name} raised: {traceback.format_exc(limit=4)}")
            got, said = {}, [f"raised {type(exc).__name__}: {exc}"]
            result.setdefault("errors", []).append(f"{name}: {type(exc).__name__}: {exc}")
        cells.update(got)
        notes.extend(f"{name}: {n}" for n in said)
    result["cells"] = cells
    result["notes"] = notes
    result["own_windows"] = own_windows_check()
    summarise(f"real/{fx['name']}", result)
    return result


# --------------------------------------------------------------------- group

def verdicts_for(result):
    """Invariants the run must hold whatever the build: a failure here is the
    harness's or the guest's, or rift admitting itself."""
    failures = []
    for name, fx in result["fixtures"].items():
        if fx.get("error"):
            failures.append(f"{name}: the fixture raised {fx['error']}")
        for err in fx.get("errors") or []:
            failures.append(f"{name}: {err}")
        rl = fx.get("reload", {})
        if rl.get("outcome") != rl.get("expected_outcome"):
            # Not an invariant of rift's -- a different build may well accept
            # what this one refuses -- but the run must say so loudly.
            result.setdefault("unexpected_outcomes", []).append(
                f"{name}: config {rl.get('outcome')} (fixture expects {rl.get('expected_outcome')})")
        for label in ("own_windows", "own_windows_after_toggles"):
            own = fx.get(label)
            if own and own.get("admitted"):
                failures.append(f"{name}: rift's own window(s) {own['admitted']} admitted")
            if own and not own.get("rift_pid_found"):
                failures.append(f"{name}: rift's pid not found")
        for key, cell in (fx.get("cells") or {}).items():
            if "error" in cell:
                failures.append(f"{name} {key}: {cell['error']}")
            if cell.get("fidelity") is False:
                failures.append(f"{name} {key}: asked for a role/subrole rift did not see ({cell.get('ax')})")
            t = cell.get("toggle") or {}
            # A window of the harness's own that a toggle left changed goes
            # when its app quits at the end of the fixture; only another
            # app's window left changed is a mark on the guest.
            for c in t.get("others_changed") or []:
                if c.get("restored") is False and not c.get("own", True):
                    failures.append(f"{name} {key}: toggle changed another app's window {c['wsid']} and it could not be put back")
        for c in fx.get("foreign_changed") or []:
            if not c.get("restored"):
                failures.append(f"{name}: another app's window {c['wsid']} went from {c['was']} to {c['now']} and stayed")
    return failures


def guest_group(group, selftest=False, budget=None):
    started = time.time()
    # Toggles stop and no further fixture starts after this, so a locked run
    # stays under ten minutes with its restore. Several groups in one run
    # share one deadline.
    budget = budget or started + float(os.environ.get("ADMISSION_BUDGET_S", "540"))
    version = rift_version()
    log(f"admission-rules: rift {version}, group {group}")
    pid = rift_pid()
    if not pid:
        raise Broken("rift is not running in the guest")
    helper_sha = prepare_helper()
    env = environment()
    log(f"admission-rules: displays {env['displays']} ({', '.join(str(n) for n in env['display_names'])}); "
        f"dock {env['dock']}; visible frames {[s.get('visible_frame') for s in env['screens']]}")
    if not env["displays"]:
        raise Broken("rift reports no displays (a locked screen, or rift lost its display set)")
    kill_stale_helpers(clear=True)
    guard = Guard()
    nonce = f"{int(time.time()) % 100000:05d}"
    result = {
        "schema": SCHEMA, "group": group, "rift_version": version, "rift_pid": pid,
        "displays": env["displays"], "display_names": env["display_names"], "environment": env,
        "config_sha256": guard.sha, "admitapp_sha256": helper_sha, "fixtures": {},
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    restore_error = None
    # Everyone else's windows, to show they were left as found.
    foreign_before = states(observe())
    try:
        if selftest:
            # The live selftest first, under the same lock: a run that cannot
            # fail on a wrong expectation is not worth recording.
            checks = selftest_checks(guard)
            result["selftest"] = [{"check": label, "passed": passed} for label, passed in checks]
        spec = GROUPS[group]
        for name in spec["fixtures"]:
            fx = fixture(name)
            if spec.get("real_apps"):
                result["fixtures"][f"real-{name}"] = run_real(guard, fx, nonce, budget)
            else:
                result["fixtures"][name] = run_fixture(guard, fx, nonce, budget)
            if time.time() > budget and name != spec["fixtures"][-1]:
                skipped = spec["fixtures"][spec["fixtures"].index(name) + 1:]
                result["skipped"] = skipped
                log(f"admission-rules: out of time; skipped {', '.join(skipped)}")
                break
    finally:
        kill_stale_helpers()
        try:
            guard.restore()
            log(f"admission-rules: config restored (sha256 {guard.sha[:12]}), running config matches the start")
        except Broken as exc:
            restore_error = str(exc)
            log(f"admission-rules: {exc}")
    result["foreign_changed"] = foreign_check(foreign_before)
    result["elapsed_s"] = round(time.time() - started, 1)
    result["rift_pid_at_end"] = rift_pid()
    failures = verdicts_for(result)
    for check in result.get("selftest") or []:
        if not check["passed"]:
            failures.append(f"selftest: {check['check']}")
    if result.get("skipped"):
        failures.append(f"out of time before {', '.join(result['skipped'])}: run this group on its own")
    for c in result["foreign_changed"]:
        if not c.get("restored"):
            failures.append(f"another app's window {c['wsid']} went from {c['was']} to {c['now']} and stayed")
    if result["rift_pid_at_end"] != pid:
        failures.append(f"rift's pid changed during the run ({pid} -> {result['rift_pid_at_end']})")
    if restore_error:
        failures.append(restore_error)
    result["failures"] = failures
    return result, restore_error


def foreign_check(before):
    """Windows that were there before the run and are still there, whose
    tiled/floating state differs now: put each back by toggling it."""
    now = observe()
    changed = []
    for wsid, was in before.items():
        entry = now.get(wsid)
        if entry is None or was == "absent":
            continue
        if state_of(entry) != was and {was, state_of(entry)} <= {"tiled", "floating"}:
            changed.append({"wsid": wsid, "app": entry.get("app"), "was": was, "now": state_of(entry),
                            "restored": restore_state(wsid, was, now)})
    return changed


def selftest_checks(guard):
    """Prove, against the live guest, that this harness can fail: wrong
    expectations about real windows must be reported, right ones must not.
    Returns (label, passed) pairs."""
    nonce = f"st{int(time.time()) % 10000:04d}"
    checks = []
    fx = fixture("dev")
    install_fixture(guard, fx)
    helpers = launch(dict(fx, processes=["alpha"]), nonce, only={"alpha": ["std", "ax_dialog"]})
    try:
        settle(helpers)
        snap = observe()
        ids = rift_identities(sorted(wsid_helper_map(helpers)))
        cells = cells_for(helpers, snap, ids, "dev")
        right = {"alpha:std": {"admitted": True, "state": "floating"}, "alpha:ax_dialog": {"admitted": False}}
        wrong = {"alpha:std": {"admitted": False}, "alpha:ax_dialog": {"admitted": True, "state": "tiled"}}
        checks.append(("right expectations pass", not expectation_misses(cells, right)))
        checks.append(("each wrong expectation fails", len(expectation_misses(cells, wrong)) == 3))
        # The fidelity check must catch a subrole rift did not see: ask it
        # about the AXDialog window as if AXSystemDialog had been asked.
        dialog = cells["alpha:ax_dialog"]
        checks.append(("fidelity holds for the subrole asked", dialog.get("fidelity") is True))
        checks.append(("fidelity fails for a subrole not asked",
                       fidelity({"subrole": "AXSystemDialog"}, ids.get(dialog.get("wsid"))) is False))
        # The own-window check must fail when the "rift" it is pointed at owns
        # an admitted window -- here, the helper -- and pass for rift.
        checks.append(("own-window check catches an admitted window",
                       bool(own_windows_check(pid=helpers[0].pid)["admitted"])))
        checks.append(("rift's own windows are not admitted", not own_windows_check()["admitted"]))
        # A toggle expectation that is wrong must fail too.
        std = cells["alpha:std"]
        std["toggle"] = toggle_cell(std["wsid"], helpers[0], "std", time.time() + 60)
        checks.append(("toggle tiles the floating window", std["toggle"].get("after") == "tiled"))
        checks.append(("a wrong toggle expectation fails",
                       bool(expectation_misses(cells, {"alpha:std": {"toggle": "floating"}}))))
    finally:
        for h in helpers:
            h.quit()
        wait_for(lambda: not any(w for h in helpers for w in cg_windows([h.pid])), timeout=4)
    for label, passed in checks:
        log(f"  {'ok  ' if passed else 'FAIL'} selftest: {label}")
    return checks


def guest_selftest():
    version = rift_version()
    log(f"admission-rules selftest: rift {version}")
    prepare_helper()
    env = environment()
    log(f"admission-rules selftest: displays {env['displays']}; dock {env['dock']}; "
        f"visible frames {[x.get('visible_frame') for x in env['screens']]}")
    kill_stale_helpers(clear=True)
    guard = Guard()
    try:
        checks = selftest_checks(guard)
    finally:
        kill_stale_helpers()
        guard.restore()
    ok = all(passed for _, passed in checks)
    log(f"admission-rules selftest: {'PASSED' if ok else 'FAILED'}")
    return 0 if ok else 1


def expectation_misses(cells, expect):
    misses = []
    for key, want in expect.items():
        cell = cells.get(key) or {}
        for field, value in want.items():
            got = (cell.get("toggle") or {}).get("after") if field == "toggle" else cell.get(field)
            if got != value:
                misses.append(f"{key}.{field}: expected {value!r}, got {got!r}")
    return misses


# ================================================================= comparing

def cell_view(cell):
    """The parts of a cell a comparison reads, normalised."""
    t = cell.get("toggle") or {}
    toggle = None
    if t.get("attempted"):
        toggle = t.get("after")
        # Only the harness's own windows count: another harness's window
        # changing state during the toggle is the guest's noise, and is put
        # back and reported by the foreign-window check instead.
        hits = [c for c in t.get("others_changed") or [] if c.get("own", True)]
        if hits:
            toggle = f"{toggle}+hit:{len(hits)}"
    elif t:
        toggle = "not attempted"
    return {"seen": cell.get("seen"), "ax": cell.get("ax"), "admitted": cell.get("admitted"),
            "state": cell.get("state"), "display": cell.get("display"), "toggle": toggle}


def guard_matches(rule, fixture_name, key, field, before, after):
    fixtures = rule.get("fixture", "*")
    if fixtures != "*" and fixture_name not in (fixtures if isinstance(fixtures, list) else [fixtures]):
        return False
    if rule.get("field") != field:
        return False
    process, _, tag = key.partition(":")
    if "cells" in rule and key not in rule["cells"]:
        return False
    if "process" in rule and process not in rule["process"]:
        return False
    if "tag_in" in rule and tag not in rule["tag_in"]:
        return False
    if "from" in rule and before != rule["from"]:
        return False
    if "to" in rule and after != rule["to"]:
        return False
    if "not_to" in rule and after == rule["not_to"]:
        return False
    return True


class Findings:
    def __init__(self):
        self.items = []

    def add(self, severity, fixture_name, key, field, before, after, why=""):
        self.items.append({"severity": severity, "fixture": fixture_name, "cell": key, "field": field,
                           "before": before, "after": after, "why": why})

    def regressions(self):
        return [f for f in self.items if f["severity"] == REGRESSION]

    def print(self):
        for f in sorted(self.items, key=lambda f: (f["severity"] != REGRESSION, f["fixture"], f["cell"])):
            why = f"  [{f['why']}]" if f["why"] else ""
            log(f"  {f['severity']:<10} {f['fixture']} {f['cell']} {f['field']}: {f['before']!r} -> {f['after']!r}{why}")


def compare(base, cur, guard_table=None, unstable_cells=None):
    guard_table = guard_table if guard_table is not None else guards()["rules"]
    unstable_cells = unstable_cells if unstable_cells is not None else unstable()
    findings = Findings()

    def varies(key, field):
        bare = key.split("@", 1)[0]
        for entry in unstable_cells:
            if entry["cell"] == bare and field in entry.get("fields", []):
                return entry.get("why", "known to vary")
        return None
    if base.get("displays") != cur.get("displays"):
        raise Broken(f"refusing to compare recordings from different display sets: "
                     f"{base.get('displays')} against {cur.get('displays')}")
    bdock = (base.get("environment") or {}).get("dock")
    cdock = (cur.get("environment") or {}).get("dock")
    if bdock and cdock and bdock != cdock:
        # Admission does not depend on the Dock, and nothing here reads
        # geometry; say so rather than refuse.
        log(f"admission-rules: NOTE the Dock differs from the baseline's ({bdock} -> {cdock})")

    def severity(fixture_name, key, field, before, after):
        for rule in guard_table:
            if guard_matches(rule, fixture_name, key, field, before, after):
                return REGRESSION, rule.get("why", "")
        return REVIEW, ""

    for name in sorted(set(base["fixtures"]) | set(cur["fixtures"])):
        b, c = base["fixtures"].get(name), cur["fixtures"].get(name)
        if b is None:
            findings.add(REVIEW, name, "-", "fixture", None, "new", "no baseline for this fixture")
            continue
        if c is None:
            findings.add(REVIEW, name, "-", "fixture", "recorded", None, "not run this time")
            continue
        for field in ("outcome",):
            bv, cv = (b.get("reload") or {}).get(field), (c.get("reload") or {}).get(field)
            if bv != cv:
                sev, why = severity(name, "-", "outcome", bv, cv)
                findings.add(sev, name, "-", "config " + field, bv, cv, why)
        bu, cu = (b.get("reload") or {}).get("unknown_to_build", []), (c.get("reload") or {}).get("unknown_to_build", [])
        if bu != cu:
            sev, why = REVIEW, ""
            for k in sorted(set(cu) - set(bu)):
                s, w = severity(name, "-", "unknown_key", None, k)
                if s == REGRESSION:
                    sev, why = s, w
            findings.add(sev, name, "-", "keys unknown to the build", bu, cu, why)
        for label in ("own_windows", "own_windows_after_toggles"):
            ba = len(((b.get(label) or {}).get("admitted")) or [])
            ca = len(((c.get(label) or {}).get("admitted")) or [])
            if ca > ba:
                findings.add(REGRESSION, name, "-", label, ba, ca, "rift admitted a window of its own")
        bcells, ccells = b.get("cells") or {}, c.get("cells") or {}
        for key in sorted(set(bcells) | set(ccells)):
            if key not in ccells:
                findings.add(REVIEW, name, key, "cell", "recorded", None, "not recorded this time")
                continue
            if key not in bcells:
                findings.add(REVIEW, name, key, "cell", None, "new", "no baseline for this cell")
                continue
            bv, cv = cell_view(bcells[key]), cell_view(ccells[key])
            for field in CELL_FIELDS:
                if bv[field] == cv[field]:
                    continue
                if field == "toggle" and (bv[field] in (None, "not attempted") or cv[field] in (None, "not attempted")):
                    # A toggle that was skipped this time (out of time, or
                    # nothing to front) is a gap, not a change of behaviour.
                    findings.add(REVIEW, name, key, field, bv[field], cv[field], "toggle not compared")
                    continue
                known = varies(key, field)
                if known:
                    findings.add(REVIEW, name, key, field, bv[field], cv[field], f"known to vary between runs: {known}")
                    continue
                sev, why = severity(name, key, field, bv[field], cv[field])
                findings.add(sev, name, key, field, bv[field], cv[field], why)
    return findings


# ===================================================================== host

def newest_baseline(group):
    if not BASELINES.is_dir():
        return None
    candidates = [d for d in BASELINES.iterdir() if (d / f"{group}.json").exists()]
    if not candidates:
        return None
    return max(candidates, key=lambda d: (d / f"{group}.json").stat().st_mtime)


def extract_all(text):
    """Every result in a log, one per group the run held, in order."""
    out = []
    for chunk in text.split(BEGIN)[1:]:
        if END in chunk:
            result = extract(BEGIN + chunk)
            if result is not None:
                out.append(result)
    return out


def extract(text):
    """The result printed between the markers. vm-exec streams the guest's
    log by re-reading it every few seconds, and a read that lands in the
    middle of the one long line prints that part twice, so take the last line
    between the markers that parses."""
    if BEGIN not in text or END not in text:
        return None
    body = text.rsplit(BEGIN, 1)[1].split(END, 1)[0]
    for line in reversed(body.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def vm_exec(args):
    """Run one locked vm-exec, from a copy of it: bash reads a script as it
    runs it, and vm-exec edited while a run was waiting or running has twice
    died of a syntax error at the end of that run, skipping its health check."""
    import tempfile
    snapshot = Path(tempfile.mkdtemp(prefix="admission-rules-vm-exec-"))
    for name in ("vm-exec", "vm-ssh"):
        target = snapshot / name
        target.write_bytes((REPO / "scripts" / name).read_bytes())
        target.chmod(0o755)
    env = dict(os.environ, HX_LOCK_WAIT=os.environ.get("HX_LOCK_WAIT", "14400"),
               HX_TIMEOUT=os.environ.get("HX_TIMEOUT", "1500"), RIFT_REPO=str(REPO))
    command = [str(snapshot / "vm-exec"), "--push", str(HERE), str(HERE / "run.py")] + args
    log(f"admission-rules: {' '.join(command)}")
    try:
        proc = subprocess.Popen(command, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        lines = []
        for line in proc.stdout:
            sys.stdout.write(line)
            lines.append(line)
        proc.wait()
    finally:
        shutil.rmtree(snapshot, ignore_errors=True)
    return proc.returncode, "".join(lines)


RIFT_DIED = "rift is NOT running after this run"
RIFT_RESTARTED = "rift was NOT running in the guest; restarting it before this run"


def vm_exec_health(text):
    """What vm-exec said about rift around the run: a run after which rift is
    not running measured a guest that lost its window manager somewhere, and
    is a failed run whatever it printed."""
    problems = []
    if RIFT_DIED in text:
        problems.append("vm-exec: rift was not running after this run")
    notes = []
    if RIFT_RESTARTED in text:
        notes.append("vm-exec restarted a dead rift before this run")
    return problems, notes


def write_baseline(result):
    target = BASELINES / result["rift_version"]
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{result['group']}.json"
    path.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
    log(f"admission-rules: wrote {path.relative_to(REPO) if REPO else path}")
    write_matrix(target)


def write_matrix(target):
    """MATRIX.md: the outcome table a person reads, from every group file."""
    groups = {}
    for path in sorted(target.glob("*.json")):
        try:
            groups[path.stem] = load_json(path)
        except ValueError:
            continue
    lines = [f"# Admission matrix, rift {next(iter(groups.values()))['rift_version'] if groups else '?'}", "",
             "Generated by `run.py` from the group files beside it; do not edit by hand.", "",
             "Cell codes: `F` floating, `T` tiled, `L` limbo (listed, neither), `-` not admitted (not in "
             "`query windows`). After a slash, what `window toggle-float` (Alt+Shift+T) made of it; `!` means "
             "the toggle changed another window instead or as well; `?` the toggle was not attempted. "
             "Every toggle was put back afterwards.", ""]
    for gname, g in groups.items():
        fixtures = [f for f in g["fixtures"] if g["fixtures"][f].get("cells")]
        lines.append(f"## Group `{gname}`")
        lines.append("")
        lines.append(f"{GROUPS.get(gname, {}).get('doc', '')}. Recorded {g.get('started')}, {g.get('elapsed_s')} s, "
                     f"displays {g.get('displays')}.")
        lines.append("")
        lines.append("| fixture | config | unknown keys | rift said |")
        lines.append("| --- | --- | --- | --- |")
        for f in g["fixtures"]:
            rl = g["fixtures"][f].get("reload") or {}
            said = "; ".join(rl.get("rift_said") or [])[:160].replace("|", "\\|")
            lines.append(f"| `{f}` | {rl.get('outcome')} | {', '.join(rl.get('unknown_to_build') or []) or ''} | {said} |")
        lines.append("")
        keys = []
        for f in fixtures:
            for k in g["fixtures"][f]["cells"]:
                if k not in keys:
                    keys.append(k)
        lines.append("| window | rift saw | " + " | ".join(f"`{f}`" for f in fixtures) + " |")
        lines.append("| --- | --- | " + " | ".join("---" for _ in fixtures) + " |")
        for k in keys:
            seen = [g["fixtures"][f]["cells"][k] for f in fixtures
                    if k in g["fixtures"][f]["cells"] and g["fixtures"][f]["cells"][k].get("ax")]
            axes = sorted({c["ax"] for c in seen})
            roots = {c.get("is_root") for c in seen}
            saw = " or ".join(axes) if axes else "not seen"
            if roots == {False}:
                saw += ", not root"
            elif len(roots - {None}) > 1:
                saw += ", root in some fixtures only"
            row = [code_for(g["fixtures"][f]["cells"][k]) if k in g["fixtures"][f]["cells"] else ""
                   for f in fixtures]
            lines.append(f"| `{k}` | {saw} | " + " | ".join(row) + " |")
        lines.append("")
        notes = [n for f in g["fixtures"].values() for n in (f.get("notes") or [])]
        if notes:
            lines.append("Notes: " + "; ".join(notes))
            lines.append("")
        if g.get("failures"):
            lines.append("Failures in this recording: " + "; ".join(g["failures"]))
            lines.append("")
    (target / "MATRIX.md").write_text("\n".join(lines) + "\n")


# Groups run together in one locked run, each batch under ten minutes: the
# guest's lock is shared by every harness, and each acquisition can take
# half an hour.
BATCHES = [["core"], ["manage", "real"], ["rules", "config"]]


def host_run(args):
    batches = [args.groups.split(",")] if args.groups else BATCHES
    if args.ingest:
        batches = [None]
    status = 0
    for n, batch in enumerate(batches):
        if args.ingest:
            text = Path(args.ingest).read_text(errors="replace")
            code = 0
        else:
            first = ["--selftest-first"] if args.selftest_first and n == 0 else []
            code, text = vm_exec(["--record", "--group", ",".join(batch)] + first)
        results = extract_all(text)
        if not results:
            log(f"admission-rules: {','.join(batch) if batch else args.ingest} produced no result (exit {code})")
            status = max(status, code or 2)
            continue
        status = max(status, host_results(args, results, text, code))
    return status


def host_results(args, results, text, code):
    status = 0
    for result in results:
        group = result["group"]
        problems, notes = vm_exec_health(text)
        for n in notes:
            log(f"admission-rules: NOTE {n}")
        if problems:
            result.setdefault("failures", []).extend(problems)
        if result.get("failures"):
            log(f"admission-rules: group {group}: {len(result['failures'])} failure(s) in the run itself:")
            for f in result["failures"]:
                log(f"  FAIL {f}")
        if args.check:
            against = newest_baseline(group)
            if against is None:
                log(f"admission-rules: no baseline for group {group}; run --baseline first")
                status = max(status, 2)
                continue
            base = load_json(against / f"{group}.json")
            log(f"admission-rules: group {group}, rift {result['rift_version']} against baseline {against.name}")
            try:
                findings = compare(base, result)
            except Broken as exc:
                log(f"admission-rules: {exc}")
                status = max(status, 2)
                continue
            findings.print()
            regressions = findings.regressions()
            log(f"admission-rules: group {group}: {len(regressions)} regression(s), "
                f"{len(findings.items) - len(regressions)} change(s) to review")
            if regressions or result.get("failures"):
                status = max(status, 1)
        else:
            if result.get("failures"):
                log("admission-rules: not writing a baseline from a run that failed its own invariants")
                status = max(status, 1)
                continue
            write_baseline(result)
    if code:
        status = max(status, code)
    return status


def host_selftest(args):
    """Mutate the newest baseline and require compare() to find each mutation;
    compare the baseline with itself and require silence."""
    total, caught = 0, 0
    found_any = False
    for group in GROUPS:
        against = newest_baseline(group)
        if against is None:
            continue
        found_any = True
        base = load_json(against / f"{group}.json")
        clean = compare(base, copy.deepcopy(base))
        total += 1
        if not clean.items:
            caught += 1
            log(f"  ok   {group}: the baseline compared with itself is clean")
        else:
            log(f"  FAIL {group}: the baseline compared with itself gave {len(clean.items)} finding(s)")
        for label, mutate, want in mutations(base):
            cur = copy.deepcopy(base)
            if not mutate(cur):
                log(f"  FAIL {group}: {label}: the baseline does not have the cell this mutation needs")
                total += 1
                continue
            findings = compare(base, cur)
            total += 1
            hit = [f for f in findings.items if want(f)]
            if hit:
                caught += 1
                log(f"  ok   {group}: {label} -> {hit[0]['severity']} {hit[0]['field']}")
            else:
                log(f"  FAIL {group}: {label}: not caught ({len(findings.items)} other finding(s))")
    if not found_any:
        log("admission-rules: no baseline to mutate; run --baseline first")
        return 2
    log(f"admission-rules selftest (offline): {caught}/{total} caught")
    status = 0 if caught == total else 1
    if args.live:
        code, text = vm_exec(["--selftest-live"])
        status = max(status, code)
    return status


def mutations(base):
    """(label, mutate(result) -> bool, wanted(finding) -> bool) for every
    kind of change --check must catch, built against the cells this baseline
    actually holds."""
    out = []
    fixtures = base["fixtures"]

    def cell(fx, key):
        return ((fixtures.get(fx) or {}).get("cells") or {}).get(key)

    def flip(fx, key, field, value):
        def mutate(cur):
            c = ((cur["fixtures"].get(fx) or {}).get("cells") or {}).get(key)
            if c is None:
                return False
            if field == "toggle":
                if not (c.get("toggle") or {}).get("attempted"):
                    return False
                c["toggle"]["after"] = value
            else:
                c[field] = value
            return True
        return mutate

    def wanted(fx, key, field, severity=None):
        return lambda f: f["fixture"] == fx and f["cell"] == key and f["field"] == field and \
            (severity is None or f["severity"] == severity)

    if "dev" in fixtures:
        std = cell("dev", "alpha:std")
        if std:
            out.append(("dev alpha:std no longer admitted", flip("dev", "alpha:std", "admitted", not std["admitted"]),
                        wanted("dev", "alpha:std", "admitted", REGRESSION if std["admitted"] else None)))
            out.append(("dev alpha:std tiles on arrival", flip("dev", "alpha:std", "state", "tiled"),
                        wanted("dev", "alpha:std", "state", REGRESSION if std["state"] == "floating" else None)))
            out.append(("dev alpha:std toggle no longer tiles", flip("dev", "alpha:std", "toggle", "floating"),
                        wanted("dev", "alpha:std", "toggle", REGRESSION)))
        sheet = cell("dev", "alpha_sheet:sheet")
        if sheet:
            out.append(("dev alpha_sheet:sheet admitted", flip("dev", "alpha_sheet:sheet", "admitted", True),
                        wanted("dev", "alpha_sheet:sheet", "admitted", REGRESSION if not sheet["admitted"] else None)))
        out.append(("dev beta:std disappears",
                    lambda cur: bool(cur["fixtures"]["dev"].get("cells", {}).pop("beta:std", None)),
                    wanted("dev", "beta:std", "cell")))

        def own(cur):
            cur["fixtures"]["dev"].setdefault("own_windows", {})["admitted"] = [1]
            return True
        out.append(("dev: one of rift's own windows admitted", own,
                    lambda f: f["fixture"] == "dev" and f["field"] == "own_windows" and f["severity"] == REGRESSION))
    if "manage_narrow" in fixtures and cell("manage_narrow", "alpha:ax_dialog"):
        c = cell("manage_narrow", "alpha:ax_dialog")
        out.append(("manage_narrow alpha:ax_dialog (Lightroom's pattern) turned away",
                    flip("manage_narrow", "alpha:ax_dialog", "admitted", not c["admitted"]),
                    wanted("manage_narrow", "alpha:ax_dialog", "admitted", REGRESSION if c["admitted"] else None)))
    if "manage_narrow" in fixtures and cell("manage_narrow", "alpha:ax_layout_area"):
        c = cell("manage_narrow", "alpha:ax_layout_area")
        out.append(("manage_narrow alpha:ax_layout_area (Premiere's pattern) turned away",
                    flip("manage_narrow", "alpha:ax_layout_area", "admitted", not c["admitted"]),
                    wanted("manage_narrow", "alpha:ax_layout_area", "admitted",
                           REGRESSION if c["admitted"] else None)))
    if "dev" in fixtures and cell("dev", "alpha_child:child"):
        c = cell("dev", "alpha_child:child")
        out.append(("dev alpha_child:child (a known race) flips, and is only a review",
                    flip("dev", "alpha_child:child", "admitted", not c["admitted"]),
                    lambda f: f["fixture"] == "dev" and f["cell"] == "alpha_child:child"
                    and f["field"] == "admitted" and f["severity"] == REVIEW and "known to vary" in f["why"]))
    if "workspace_out_of_range" in fixtures:
        def accept(cur):
            cur["fixtures"]["workspace_out_of_range"]["reload"]["outcome"] = "applied"
            return True
        out.append(("workspace_out_of_range accepted", accept,
                    lambda f: f["fixture"] == "workspace_out_of_range" and f["field"] == "config outcome"))
    if "only_first" in fixtures:
        def lose_key(cur):
            cur["fixtures"]["only_first"]["reload"]["unknown_to_build"] = ["only_first_window"]
            return True
        out.append(("only_first_window unknown to the build", lose_key,
                    lambda f: f["fixture"] == "only_first" and f["severity"] == REGRESSION))
    if "role" in fixtures and cell("role", "alpha:ax_dialog"):
        out.append(("role alpha:ax_dialog changes identity",
                    flip("role", "alpha:ax_dialog", "ax", "AXWindow/AXStandardWindow"),
                    wanted("role", "alpha:ax_dialog", "ax", REVIEW)))
    for fx in fixtures:
        if fx.startswith("real-"):
            for key, c in (fixtures[fx].get("cells") or {}).items():
                out.append((f"{fx} {key} admission flips", flip(fx, key, "admitted", not c.get("admitted")),
                            wanted(fx, key, "admitted")))
                break
    return out


# ===================================================================== main

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--baseline", action="store_true", help="host: record every group into baseline/")
    modes.add_argument("--check", action="store_true", help="compare against the newest baseline")
    modes.add_argument("--selftest", action="store_true", help="host: offline mutation selftest")
    modes.add_argument("--record", action="store_true", help="guest: run one group and print the result")
    modes.add_argument("--selftest-live", action="store_true", help="guest: wrong expectations must fail")
    modes.add_argument("--list", action="store_true")
    parser.add_argument("--group", help="guest: the group to run")
    parser.add_argument("--groups", help="host: comma-separated groups (default: all)")
    parser.add_argument("--ingest", help="host: a saved vm-exec log to take instead of running")
    parser.add_argument("--live", action="store_true", help="with --selftest: also run the guest selftest")
    parser.add_argument("--selftest-first", action="store_true",
                        help="guest: run the live selftest before the group, under the same lock")
    args = parser.parse_args()

    if args.list:
        for name, g in GROUPS.items():
            log(f"{name:8} {g['doc']}")
            log(f"         fixtures: {', '.join(g['fixtures'])}" + ("; real apps: " + ", ".join(REAL_APPS)
                                                                   if g.get("real_apps") else ""))
        return 0

    if IN_GUEST:
        # A SIGTERM from a bootout must still restore the config, which the
        # finally blocks do as SystemExit unwinds through them.
        def terminated(*_):
            raise SystemExit(143)
        signal.signal(signal.SIGTERM, terminated)
        if args.selftest_live:
            try:
                return guest_selftest()
            except Broken as exc:
                log(f"admission-rules selftest: {exc}")
                return 3 if "RESTORE" in str(exc) else 2
        groups = (args.group or "").split(",")
        if not all(g in GROUPS for g in groups):
            log(f"admission-rules: --group must be one or more of {', '.join(GROUPS)}, comma-separated")
            return 2
        deadline = time.time() + float(os.environ.get("ADMISSION_BUDGET_S", "540"))
        status = 0
        for i, group in enumerate(groups):
            try:
                result, restore_error = guest_group(group, selftest=args.selftest_first and i == 0, budget=deadline)
            except Broken as exc:
                log(f"admission-rules: {exc}")
                return 3 if "RESTORE" in str(exc) else 2
            log(BEGIN)
            log(json.dumps(result, sort_keys=True))
            log(END)
            for f in result["failures"]:
                log(f"  FAIL {f}")
            for f in result.get("unexpected_outcomes", []):
                log(f"  NOTE {f}")
            log(f"admission-rules: group {group} done in {result['elapsed_s']} s, "
                f"{sum(len(f.get('cells') or {}) for f in result['fixtures'].values())} cells, "
                f"{len(result['failures'])} failure(s)")
            if restore_error:
                return 3
            status = max(status, 1 if result["failures"] else 0)
            if args.check:
                against = newest_baseline(group)
                if against is None:
                    log(f"admission-rules: no baseline for group {group} in the pushed directory")
                    status = max(status, 2)
                    continue
                try:
                    findings = compare(load_json(against / f"{group}.json"), result)
                except Broken as exc:
                    log(f"admission-rules: {exc}")
                    status = max(status, 2)
                    continue
                findings.print()
                regressions = findings.regressions()
                log(f"admission-rules: group {group}: {len(regressions)} regression(s), "
                    f"{len(findings.items) - len(regressions)} change(s) to review, against {against.name}")
                status = max(status, 1 if regressions else 0)
        return status

    if args.selftest:
        return host_selftest(args)
    if args.baseline or args.check or args.ingest:
        return host_run(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
