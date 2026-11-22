#!/usr/bin/env python3
"""config-compat, the live half: what the guest's running rift does with its config.

    HX_LOCK_WAIT=3600 scripts/vm-exec harness/config-compat/live.py

Runs INSIDE the guest's Aqua session, as one vm-exec job holding the VM lock.
Every step that edits ~/.config/rift/config.toml is undone before the next
one starts, and the whole run ends by putting the file back byte for byte and
reloading it, verified twice over: the file's SHA-256 against the one taken
first, and the running config against the one read first. A run that cannot
show both fails loudly with exit status 3, and leaves the backup it took at
~/rift-harness/config-compat/ for a person to put back. rift is never
restarted; the run fails if the process it started with is gone at the end.

What it measures, all through rift-cli against the one real rift:

  hot reload     an edit applied in place, through an atomic replace, with an
                 unknown key beside it, and the file put back; a syntax error,
                 a type error and a value validate refuses, each of which must
                 leave the running config exactly as it was
  config set     every settable key, set to a different valid value, read
                 back, and set back; the risky ones set to their own value
  dedicated      set-animate and the other named setters, in and out of range
  invalid sets   wrong type, out of range, unknown key, impossible path
  config save    what it writes against the file it overwrites -- comments,
                 table order, key spellings -- and whether it reads back
  config reload  of a good file and of a broken one
  the trap       focus_follows_mouse_disable_hotkey, after which no `config
                 set` succeeds until a reload

The result is printed as one JSON document between markers for run.py to
record, and every verdict that guards an invariant fails the run.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time

import chaos

CLI = chaos.CLI
RIFT = f"{chaos.BIN}/rift"
CONFIG = chaos.CONFIG
LOG = "/tmp/rift.err"
WORK = os.path.expanduser("~/rift-harness/config-compat")
BEGIN = "===CONFIG-COMPAT-LIVE-BEGIN==="
END = "===CONFIG-COMPAT-LIVE-END==="

# The harmless value every hot-reload step edits: how long the tile halo's
# flash lasts. Nothing else reads it, and the halo only draws on a toggle.
PROBE_TABLE = "settings.ui.tile_halo"
PROBE_KEY = "duration_ms"
PROBE_PATH = "settings.ui.tile_halo.duration_ms"

# Keys set only to the value they already have: changing them re-applies
# workspace rules, deactivates spaces, or stops the very watcher under test.
IDENTITY = {
    "settings.default_disable", "settings.hot_reload", "settings.run_on_start", "settings.layout.mode",
    "settings.focus_follows_mouse_disable_hotkey",
    "virtual_workspaces.enabled", "virtual_workspaces.default_workspace_count",
    "virtual_workspaces.default_workspace", "virtual_workspaces.app_rules", "virtual_workspaces.workspace_rules",
    "virtual_workspaces.auto_assign_windows", "virtual_workspaces.reapply_app_rules_on_title_change",
}

# Another valid value for every enum-valued key, by the last segments of its
# path, and for the keys that are null until set.
VARIANTS = {
    "animation_easing": ["ease_in_out", "linear"],
    "space_switch_method": ["auto", "gesture", "scripting_addition"],
    "space_target": ["pointer", "focus"],
    "displaced_windows": ["spaces", "float", "tile"],
    "mouse.action1": ["none", "move", "resize"],
    "mouse.action2": ["none", "move", "resize"],
    "window_insertion_point": ["next_to_selection", "end_of_tree"],
    "default_orientation": ["perpendicular", "same", "horizontal", "vertical"],
    "master_side": ["left", "right", "top", "bottom"],
    "new_window_placement": ["master", "stack", "focused"],
    "master_arrangement": ["horizontal", "vertical"],
    "stack_arrangement": ["horizontal", "vertical"],
    "alignment": ["left", "center", "right"],
    "focus_navigation_style": ["niri", "anchored"],
    "menu_bar.mode": ["all", "active"],
    "active_label": ["index", "name"],
    "display_style": ["layout", "label"],
    "hover": ["click", "hover"],
    "horiz_placement": ["top", "bottom"],
    "vert_placement": ["left", "right"],
    "haptic_pattern": ["generic", "alignment", "level_change"],
    "space_switch_animation.easing": ["linear", "ease", "ease-in", "ease-out", "ease-in-out", "apple-default"],
    "mouse.modifier": ["Alt", "Ctrl + Alt"],
    "layout_folder": ["~/.config/rift/layouts", "~/.config/rift/config-compat-layouts"],
}
NULL_SAMPLES = {
    "tile_color": [1.0, 0.0, 0.0],
    "float_color": [0.5, 0.5, 0.5],
    "tint": [1.0, 0.0, 0.0, 0.5],
    "master_arrangement": "vertical",
    "stack_arrangement": "vertical",
    "window_insertion_point": "end_of_tree",
    "scrolling.animate": False,
    "mouse.modifier": "Alt",
}
# Fractions that must stay inside a range validate enforces, by a word in the
# key's name -- a whole word, or `duration` would count as a ratio.
FRACTIONS = ("ratio", "fraction", "rate", "pct", "tolerance", "threshold")


class Broken(Exception):
    """An invariant broke; the run stops, restores, and fails."""


# ------------------------------------------------------------- primitives

def run(args, timeout=20):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"


def cli(*args, timeout=20):
    return run([CLI] + list(args), timeout=timeout)


def said(err):
    """What a failed command said, on one line: clap's usage error, or the
    JSON error body rift answers with, pretty-printed over several lines."""
    lines = [line.strip() for line in (err or "").splitlines() if line.strip()]
    text = " ".join(lines)
    return text if len(text) <= 400 else text[:397] + "..."


def get_config():
    for _ in range(3):
        code, out, err = cli("execute", "config", "get")
        if code == 0 and out:
            return json.loads(out)
        time.sleep(1)
    raise Broken(f"`config get` failed: {err}")


def effective(config):
    """The parts of `config get` the file decides. `keys` is the same bindings
    as `key_specs` in another shape, and `key_specs` comes out in hash-map
    order, which follows how each binding happened to be spelt -- so it is
    compared as a sorted list."""
    specs = sorted(json.dumps(spec, sort_keys=True) for spec in config.get("key_specs") or [])
    return {"settings": config.get("settings"), "virtual_workspaces": config.get("virtual_workspaces"),
            "key_specs": specs}


def lookup(config, path):
    value = config
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return "<absent>"
        value = value[part]
    return value


def leaves(prefix, value, out):
    if isinstance(value, dict) and value:
        for key in sorted(value):
            leaves(f"{prefix}.{key}", value[key], out)
    else:
        out.append((prefix, value))
    return out


def same(a, b):
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) < 1e-9
        except (TypeError, ValueError):
            return False
    return a == b


def sha(data):
    return hashlib.sha256(data).hexdigest()


def rift_pid():
    code, out, _ = run(["pgrep", "-f", f"^{RIFT}$"])
    pids = [line for line in out.splitlines() if line.strip()]
    return pids[0] if code == 0 and pids else None


def wait_for(predicate, timeout=10.0, step=0.25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def log_offset():
    try:
        return os.path.getsize(LOG)
    except OSError:
        return 0


LOG_LINE = re.compile(r"^[^\d]*\d{4}-\d\d-\d\d \S+\s+(?:\d+ms\s+)?(\w+) (\S+) (.*)$")


def config_log(since):
    """rift's own words about config since `since`, without the timestamps."""
    try:
        with open(LOG, "rb") as fh:
            fh.seek(since)
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        match = LOG_LINE.match(line)
        if match and ("config" in match.group(2)):
            out.append(f"{match.group(1)} {match.group(2)}: {match.group(3)}")
    return out


def set_in_table(text, table, key, value):
    """`text` with `key = value` in `[table]`: the existing line replaced, or
    a new one under the header."""
    lines = text.splitlines(keepends=True)
    header = f"[{table}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        raise Broken(f"the guest's config has no {header}")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    for i in range(start + 1, end):
        stripped = lines[i].lstrip()
        if stripped.startswith(key) and stripped[len(key):].lstrip().startswith("="):
            lines[i] = f"{key} = {value}\n"
            return "".join(lines)
    lines.insert(start + 1, f"{key} = {value}\n")
    return "".join(lines)


# ------------------------------------------------------------ the guard

class Guard:
    """The guest's config as it was found, and the means to put it back."""

    def __init__(self):
        with open(CONFIG, "rb") as fh:
            self.original = fh.read()
        self.sha = sha(self.original)
        self.mode = os.stat(CONFIG).st_mode & 0o7777
        os.makedirs(WORK, exist_ok=True)
        self.backup = os.path.join(WORK, f"config.toml.{os.getpid()}.bak")
        with open(self.backup, "wb") as fh:
            fh.write(self.original)
        self.text = self.original.decode("utf-8")

    def current(self):
        with open(CONFIG, "rb") as fh:
            return fh.read()

    def write(self, text):
        """In place, the way an editor that saves into the same file does."""
        with open(CONFIG, "wb") as fh:
            fh.write(text.encode("utf-8") if isinstance(text, str) else text)

    def replace(self, text):
        """Through a sibling and a rename, the way an atomic save does."""
        sibling = os.path.join(os.path.dirname(CONFIG), ".config-compat.toml.tmp")
        with open(sibling, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.chmod(sibling, self.mode)
        os.replace(sibling, CONFIG)

    def restore(self):
        if self.current() != self.original:
            self.write(self.original)
            os.chmod(CONFIG, self.mode)
        if sha(self.current()) != self.sha:
            raise Broken("RESTORE FAILED: the config file does not match its backup at " + self.backup)


# ------------------------------------------------------------------ steps

def probe_value():
    return lookup(get_config(), PROBE_PATH)


def hot_reload(guard, result, verdicts, start_value):
    """Edits picked up by the watcher, and edits it must refuse."""
    details, messages = {}, {}

    def edit(name, text, how, want, guarded=True):
        offset = log_offset()
        (guard.write if how == "in_place" else guard.replace)(text)
        took = wait_for(lambda: same(probe_value(), want))
        messages[name] = config_log(offset)
        details[name] = {"applied": took}
        if guarded:
            verdicts[f"hot_reload_{name}"] = took
        guard.restore()
        back = wait_for(lambda: same(probe_value(), start_value))
        details[name]["restored"] = back
        verdicts[f"hot_reload_{name}_restored"] = back
        if not back:
            raise Broken(f"hot reload: {PROBE_PATH} did not come back to {start_value} after {name}")

    edit("in_place", set_in_table(guard.text, PROBE_TABLE, PROBE_KEY, str(start_value + 1)), "in_place",
         start_value + 1)
    edit("atomic_replace", set_in_table(guard.text, PROBE_TABLE, PROBE_KEY, str(start_value + 2)), "replace",
         start_value + 2)
    healed = set_in_table(guard.text, PROBE_TABLE, PROBE_KEY, str(start_value + 3))
    healed = set_in_table(healed, "settings", "zz_config_compat_unknown", "1")
    edit("with_unknown_key", healed, "in_place", start_value + 3)

    before = effective(get_config())
    pid = rift_pid()
    refusals = [
        ("syntax_error", guard.text + "\n[settings\n"),
        ("type_error", set_in_table(guard.text, "settings", "animate", '"yes"')),
        ("validate_error", set_in_table(guard.text, "virtual_workspaces", "default_workspace", "3")),
    ]
    for name, text in refusals:
        offset = log_offset()
        guard.write(text)
        # The watcher debounces for 250 ms and a reload is milliseconds; three
        # seconds is long enough that a reload that was going to land, has.
        time.sleep(3)
        after = effective(get_config())
        alive = rift_pid() == pid and pid is not None
        messages[name] = config_log(offset)
        details[name] = {"kept_old_config": after == before, "rift_still_running": alive}
        verdicts[f"hot_reload_{name}_keeps_old_config"] = after == before
        verdicts[f"hot_reload_{name}_rift_still_running"] = alive
        # The watcher has to survive its own failure: the next good edit
        # still lands.
        recovered = set_in_table(guard.text, PROBE_TABLE, PROBE_KEY, str(start_value + 4))
        guard.write(recovered)
        took = wait_for(lambda: same(probe_value(), start_value + 4))
        details[name]["next_edit_applied"] = took
        verdicts[f"hot_reload_after_{name}_next_edit_applied"] = took
        guard.restore()
        if not wait_for(lambda: same(probe_value(), start_value)):
            raise Broken(f"hot reload: {PROBE_PATH} did not come back after {name}")
    result["hot_reload"] = details
    result["messages"].update({f"hot_reload.{k}": v for k, v in messages.items()})


def mutation(path, value):
    """A different valid value for `path`, or None to set it to itself."""
    if path in IDENTITY or any(path.startswith(p + ".") for p in IDENTITY):
        return None
    tail2 = ".".join(path.split(".")[-2:])
    tail1 = path.split(".")[-1]
    if value is None:
        for key in (tail2, tail1):
            if key in NULL_SAMPLES:
                return NULL_SAMPLES[key]
        return None
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, float):
        if any(word in tail1.split("_") for word in FRACTIONS):
            return round(value - 0.05 if value >= 0.5 else value + 0.05, 4)
        return round(value + 1.0, 4)
    if isinstance(value, str):
        for key in (tail2, tail1):
            if key in VARIANTS:
                choices = [choice for choice in VARIANTS[key] if choice != value]
                return choices[0] if choices else None
        return None
    if isinstance(value, list):
        if tail1 == "workspace_names":
            return ["config-compat"]
        if all(isinstance(item, str) for item in value):
            return value + ["com.example.ConfigCompat"]
        if value and all(isinstance(item, (int, float)) for item in value):
            return [round(float(value[0]) + 0.01, 4)] + [float(v) for v in value[1:]]
        return None
    return None


def set_key(path, value):
    # Positional, after `--` so a negative number is not read as a flag. The
    # command's own help text shows `--key`/`--value` flags, which clap
    # refuses; invalid_sets records that.
    code, _, err = cli("execute", "config", "set", "--", path, json.dumps(value))
    return code, said(err)


def set_round_trips(result, verdicts, start):
    """Every leaf of settings and virtual_workspaces through `config set`."""
    rows = {}
    paths = leaves("settings", start["settings"], []) + leaves("virtual_workspaces", start["virtual_workspaces"], [])
    for path, value in paths:
        target = mutation(path, value)
        mode = "identity" if target is None else "mutate"
        if target is None:
            target = value
        code, error = set_key(path, target)
        observed = lookup(get_config(), path)
        row = {"mode": mode, "set_exit": code, "took": same(observed, target)}
        if error and code != 0:
            row["error"] = error
        if mode == "mutate":
            row["value"], row["set_to"] = value, target
            back_code, back_error = set_key(path, value)
            restored = same(lookup(get_config(), path), value)
            row["restored"] = restored
            if not restored:
                # Put the whole config back from the untouched file before
                # anything else is measured on top of a wrong value.
                cli("execute", "config", "reload")
                if not same(lookup(get_config(), path), value):
                    raise Broken(f"config set: could not put {path} back to {value!r}: {back_error}")
        row["ok"] = code == 0 and row["took"] and row.get("restored", True)
        rows[path] = row
    result["set_round_trips"] = rows
    failed = [path for path, row in rows.items() if not row["ok"]]
    verdicts["config_set_every_key_round_trips"] = not failed
    result["set_round_trip_failures"] = failed


def dedicated_setters(result, verdicts, start):
    s = start["settings"]
    outer, inner = s["layout"]["gaps"]["outer"], s["layout"]["gaps"]["inner"]
    gap = lambda v: str(v)
    rows = {}
    # The three boolean setters declare `value: bool`, which clap turns into a
    # positional that takes no value. Both spellings are recorded -- the one
    # the usage line suggests, and the bare command -- and the setting is put
    # back through the generic set, since these cannot say `true`.
    for name, path in [("set-mouse-follows-focus", "settings.mouse_follows_focus"),
                       ("set-mouse-hides-on-focus", "settings.mouse_hides_on_focus"),
                       ("set-focus-follows-mouse", "settings.focus_follows_mouse")]:
        was = lookup(start, path)
        for label, args in [("positional", [str(not was).lower()]), ("bare", [])]:
            code, _, err = cli("execute", "config", name, *args)
            now = lookup(get_config(), path)
            set_key(path, was)
            if lookup(get_config(), path) != was:
                cli("execute", "config", "reload")
                if lookup(get_config(), path) != was:
                    raise Broken(f"{name}: could not put {path} back")
            rows[f"{name} ({label})"] = {"exit": code, "args": args, "result": now, "was": was,
                                         "error": said(err) if code else ""}
    cases = [
        ("set-animate", ["on" if not s["animate"] else "off"], ["true" if s["animate"] else "false"],
         "settings.animate", not s["animate"]),
        ("set-animation-duration", ["0.5"], [str(s["animation_duration"])], "settings.animation_duration", 0.5),
        ("set-animation-fps", ["60"], [str(s["animation_fps"])], "settings.animation_fps", 60.0),
        ("set-animation-easing", ["linear"], [s["animation_easing"]], "settings.animation_easing", "linear"),
        ("set-stack-offset", ["10"], [str(s["layout"]["stack"]["stack_offset"])], "settings.layout.stack.stack_offset",
         10.0),
        ("set-stack-default-orientation", ["same"], [s["layout"]["stack"]["default_orientation"]],
         "settings.layout.stack.default_orientation", "same"),
        ("set-outer-gaps", ["6", "7", "8", "9"], [gap(outer[k]) for k in ("top", "left", "bottom", "right")],
         "settings.layout.gaps.outer", {"top": 6.0, "left": 7.0, "bottom": 8.0, "right": 9.0}),
        ("set-inner-gaps", ["3", "4"], [gap(inner["horizontal"]), gap(inner["vertical"])],
         "settings.layout.gaps.inner", {"horizontal": 3.0, "vertical": 4.0}),
        ("set-workspace-names", ["config-compat"], list(start["virtual_workspaces"]["workspace_names"]) or [""],
         "virtual_workspaces.workspace_names", ["config-compat"]),
    ]
    for name, args, back, path, want in cases:
        code, _, err = cli("execute", "config", name, *args)
        took = same(lookup(get_config(), path), want)
        cli("execute", "config", name, *back)
        restored = lookup(get_config(), path) == lookup(start, path)
        if not restored:
            cli("execute", "config", "reload")
            if lookup(get_config(), path) != lookup(start, path):
                raise Broken(f"{name}: could not put {path} back")
        rows[name] = {"exit": code, "took": took, "restored": restored, "ok": code == 0 and took and restored}
        if code != 0:
            rows[name]["error"] = said(err)
    refused = [
        ("set-animation-duration", ["6"]), ("set-animation-fps", ["300"]), ("set-stack-offset", ["500"]),
        ("set-outer-gaps", ["--", "-1", "0", "0", "0"]), ("set-inner-gaps", ["--", "-1", "0"]),
        ("set-animate", ["maybe"]), ("set-animation-easing", ["bouncy"]),
        ("set-stack-default-orientation", ["diagonal"]),
    ]
    before = effective(get_config())
    for name, args in refused:
        code, _, err = cli("execute", "config", name, *args)
        unchanged = effective(get_config()) == before
        if not unchanged:
            cli("execute", "config", "reload")
        rows[f"{name} {' '.join(args)}"] = {
            "exit": code, "unchanged": unchanged, "ok": code != 0 and unchanged, "error": said(err),
        }
    result["dedicated_setters"] = rows
    verdicts["dedicated_setters_round_trip"] = all(rows[name]["ok"] for name, *_ in cases)
    verdicts["dedicated_setters_refuse_out_of_range"] = all(
        rows[f"{name} {' '.join(args)}"]["ok"] for name, args in refused)
    verdicts["boolean_setters_accept_a_value"] = all(
        rows[key]["exit"] == 0 for key in rows if key.endswith("(positional)"))


def invalid_sets(result, verdicts):
    cases = [
        ("wrong type", "settings.animate", '"yes"'),
        ("out of range for validate", "settings.animation_fps", "0"),
        ("master_ratio past validate", "settings.layout.master_stack.master_ratio", "2.0"),
        ("no workspaces", "virtual_workspaces.default_workspace_count", "0"),
        ("unknown variant", "settings.layout.mode", '"grid"'),
        ("unknown key", "settings.zz_config_compat_unknown", "1"),
        ("unknown table", "settings.zz_config_compat_table.key", "1"),
        ("path through a value", "settings.animate.deeper", "1"),
        ("empty key", "", "1"),
        ("a whole table", "settings.ui.tile_halo", '{"enabled": true}'),
    ]
    before = effective(get_config())
    rows = {}
    for label, path, value in cases:
        code, _, err = cli("execute", "config", "set", "--", path, value)
        unchanged = effective(get_config()) == before
        if not unchanged:
            cli("execute", "config", "reload")
            if effective(get_config()) != before:
                raise Broken(f"config set {path}: the config did not come back")
        rows[label] = {"key": path, "value": value, "exit": code, "unchanged": unchanged,
                       "error": said(err), "ok": code != 0 and unchanged}
    # The form the command's help text gives as its example.
    code, _, err = cli("execute", "config", "set", "--key", "settings.animate", "--value", "true")
    rows["the --key/--value form the help text documents"] = {
        "key": "settings.animate", "value": "true", "exit": code, "error": said(err),
        "unchanged": effective(get_config()) == before, "ok": code == 0}
    if effective(get_config()) != before:
        cli("execute", "config", "reload")
        if effective(get_config()) != before:
            raise Broken("config set --key/--value: the config did not come back")
    result["invalid_sets"] = rows
    verdicts["config_set_refuses_invalid_values"] = all(
        row["ok"] for label, row in rows.items() if label in {c[0] for c in cases} - {"a whole table", "empty key"})
    verdicts["config_set_documented_flag_form_works"] = rows["the --key/--value form the help text documents"]["ok"]


def headers(text):
    return [line.strip() for line in text.splitlines() if line.strip().startswith("[")]


def section(text, name):
    out, inside = [], False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            inside = stripped == f"[{name}]"
            continue
        if inside and stripped and not stripped.startswith("#"):
            out.append(stripped)
    return out


def save(guard, result, verdicts, start):
    """What `config save` writes over the hand-written file."""
    offset = log_offset()
    code, _, err = cli("execute", "config", "save")
    written = guard.current().decode("utf-8", "replace")
    # The save is itself an edit the watcher sees; give the reload it causes
    # time to land before reading what the saved file amounts to.
    time.sleep(3)
    reread = effective(get_config())
    reload_code, _, reload_err = cli("execute", "config", "reload")
    reloaded = effective(get_config())
    original = guard.text
    summary = {
        "exit": code,
        "error": said(err),
        "bytes": len(written.encode("utf-8")),
        "lines": len(written.splitlines()),
        "comment_lines": sum(1 for line in written.splitlines() if line.strip().startswith("#")),
        "original_comment_lines": sum(1 for line in original.splitlines() if line.strip().startswith("#")),
        "headers": headers(written),
        "original_headers": headers(original),
        "modifier_combinations": section(written, "modifier_combinations"),
        "original_modifier_combinations": section(original, "modifier_combinations"),
        "keys_written": len(section(written, "keys")),
        "original_keys": len(section(original, "keys")),
        "app_rules_as_array_of_tables": "[[virtual_workspaces.app_rules]]" in written,
        "sha256": sha(written.encode("utf-8")),
        "text": written,
        "reads_back_identically": reread == start,
        "reload_exit": reload_code,
        "reload_error": said(reload_err),
        "reload_reads_identically": reloaded == start,
    }
    if reread != start:
        old, new = dict(leaves("config", start, [])), dict(leaves("config", reread, []))
        summary["differences"] = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))[:50]
    result["messages"]["save"] = config_log(offset)
    result["save"] = summary
    verdicts["config_save_succeeds"] = code == 0
    verdicts["config_save_reads_back_identically"] = summary["reads_back_identically"]
    guard.restore()
    if not wait_for(lambda: effective(get_config()) == start, timeout=10):
        cli("execute", "config", "reload")
        if effective(get_config()) != start:
            raise Broken("config save: the running config did not come back after the file was restored")


def reload(guard, result, verdicts, start):
    rows = {}
    offset = log_offset()
    code, _, err = cli("execute", "config", "reload")
    rows["good_file"] = {"exit": code, "same_config": effective(get_config()) == start, "error": said(err)}
    guard.write(guard.text + "\n[settings\n")
    time.sleep(1)
    code, _, err = cli("execute", "config", "reload")
    rows["broken_file"] = {"exit": code, "kept_old_config": effective(get_config()) == start, "error": said(err)}
    guard.restore()
    time.sleep(1)
    cli("execute", "config", "reload")
    result["reload"] = rows
    result["messages"]["reload"] = config_log(offset)
    verdicts["config_reload_good_file"] = rows["good_file"]["exit"] == 0 and rows["good_file"]["same_config"]
    verdicts["config_reload_broken_file_refused"] = rows["broken_file"]["exit"] != 0
    verdicts["config_reload_broken_file_keeps_old_config"] = rows["broken_file"]["kept_old_config"]


def trap(result, verdicts, start):
    """focus_follows_mouse_disable_hotkey goes in through `config set`, and
    then nothing does: the running config no longer survives the JSON round
    trip every later set starts with. A reload of the untouched file is the
    way out."""
    offset = log_offset()
    rows = {}
    code, error = set_key("settings.focus_follows_mouse_disable_hotkey", "Fn")
    rows["set_hotkey"] = {"exit": code, "error": error,
                          "running_value": lookup(get_config(), "settings.focus_follows_mouse_disable_hotkey")}
    value = start["settings"]["animation_duration"]
    code, error = set_key("settings.animation_duration", value)
    rows["next_set"] = {"exit": code, "error": error}
    code, _, err = cli("execute", "config", "reload")
    rows["reload"] = {"exit": code, "recovered": effective(get_config()) == start, "error": said(err)}
    if not rows["reload"]["recovered"]:
        raise Broken("the hotkey trap: a reload did not bring the config back")
    result["trap"] = rows
    result["messages"]["trap"] = config_log(offset)
    verdicts["trap_reload_recovers"] = rows["reload"]["recovered"]
    verdicts["trap_hotkey_set_accepted"] = rows["set_hotkey"]["exit"] == 0
    verdicts["trap_next_set_succeeds"] = rows["next_set"]["exit"] == 0


# ------------------------------------------------------------------- main

def main():
    result = {"messages": {}}
    verdicts = {}
    result["verdicts"] = verdicts
    start = None
    _, version, _ = run([RIFT, "--version"])
    _, cli_version, _ = run([CLI, "--version"])
    result["rift_version"] = version.split()[-1] if version else "unknown"
    result["rift_cli_version"] = cli_version.split()[-1] if cli_version else "unknown"
    print(f"config-compat live: rift {result['rift_version']}, rift-cli {result['rift_cli_version']}", flush=True)
    displays = chaos.rift("displays") or []
    result["displays"] = sorted(
        f"{d.get('frame', {}).get('size', {}).get('width')}x{d.get('frame', {}).get('size', {}).get('height')}"
        for d in displays) if isinstance(displays, list) else []
    print(f"  displays: {result['displays']}", flush=True)
    pid = rift_pid()
    if not pid or not displays:
        print("config-compat live: rift is not running or not answering; nothing touched")
        return 2

    guard = Guard()
    result["config_sha256"] = guard.sha
    print(f"  config {CONFIG}: {len(guard.original)} bytes, sha256 {guard.sha[:16]}; backup {guard.backup}",
          flush=True)
    status = 0
    try:
        # Start from the file: whatever runtime `config set` an earlier run
        # left behind is not what this one measures.
        code, _, err = cli("execute", "config", "reload")
        if code != 0:
            raise Broken(f"the guest's own config does not reload: {err}")
        start = effective(get_config())
        start_value = lookup(start, PROBE_PATH)
        if not isinstance(start_value, (int, float)):
            raise Broken(f"{PROBE_PATH} is {start_value!r}, not a number")
        result["start"] = {"probe": start_value, "keys": len(start["key_specs"] or [])}

        print("  hot reload", flush=True)
        hot_reload(guard, result, verdicts, start_value)
        print("  config set, every key", flush=True)
        set_round_trips(result, verdicts, start)
        print("  dedicated setters", flush=True)
        dedicated_setters(result, verdicts, start)
        print("  invalid sets", flush=True)
        invalid_sets(result, verdicts)
        print("  config save", flush=True)
        save(guard, result, verdicts, start)
        print("  config reload", flush=True)
        reload(guard, result, verdicts, start)
        print("  the disable-hotkey trap", flush=True)
        trap(result, verdicts, start)
    except Broken as error:
        print(f"config-compat live: BROKEN: {error}", flush=True)
        result["broken"] = str(error)
        status = 1
    finally:
        # The restore is the last word, whatever happened above.
        try:
            guard.restore()
            cli("execute", "config", "reload")
            final = effective(get_config())
            verdicts["final_file_restored"] = sha(guard.current()) == guard.sha
            verdicts["final_config_as_found"] = start is not None and final == start
        except Exception as error:  # noqa: BLE001 -- anything here means a person must look
            print(f"config-compat live: RESTORE FAILED: {error}; the backup is at {guard.backup}", flush=True)
            verdicts["final_file_restored"] = False
            status = 3
        verdicts["rift_never_restarted"] = rift_pid() == pid
    if not verdicts.get("final_file_restored") or not verdicts.get("final_config_as_found"):
        print(f"config-compat live: RESTORE FAILED; the backup is at {guard.backup}", flush=True)
        status = 3
    else:
        os.remove(guard.backup)
    # Only the invariants fail the run: the file and the running config put
    # back, rift alive throughout, a refused edit leaving the old config in
    # force. Everything else is behaviour to record, and --live-check says
    # when it changes.
    failed = sorted(name for name, ok in verdicts.items() if not ok and is_invariant(name))
    for name in sorted(verdicts):
        mark = "ok  " if verdicts[name] else ("FAIL" if is_invariant(name) else "no  ")
        print(f"  {mark} {name}")
    if failed and status == 0:
        status = 1
    print(BEGIN)
    print(json.dumps(result, indent=1, sort_keys=True))
    print(END)
    invariants = [name for name in verdicts if is_invariant(name)]
    print(f"config-compat live: {len(invariants) - len(failed)} of {len(invariants)} invariants held"
          + (f"; failed: {', '.join(failed)}" if failed else "")
          + f"; {sum(1 for n in verdicts if not is_invariant(n) and verdicts[n])} of "
          + f"{sum(1 for n in verdicts if not is_invariant(n))} observations true", flush=True)
    return status


def is_invariant(name):
    return (name.endswith("_restored") or name.endswith("_keeps_old_config")
            or name.endswith("_rift_still_running") or name.startswith("final_")
            or name in ("rift_never_restarted", "trap_reload_recovers"))


if __name__ == "__main__":
    sys.exit(main())
