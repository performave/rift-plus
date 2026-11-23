#!/usr/bin/env python3
"""hotkeys-input: whether a bound key, pressed for real, reaches rift and runs.

    harness/hotkeys-input/run.py --baseline [--part P]   from the host: run in the
                                                          guest, record baseline/<version>/
    harness/hotkeys-input/run.py --check [--part P]      run again, compare with the newest baseline
    harness/hotkeys-input/run.py --selftest              prove a wrong expectation fails
    harness/hotkeys-input/run.py --compare A B           compare two recorded result files

    HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/hotkeys-input \\
        harness/hotkeys-input/run.py --part actions        one part, in the guest, by hand

The parts, each one locked vm-exec job of a few minutes that sets itself up
and puts everything back:

  actions   every hotkey action the fork's config accepts, bound in a fixture
            config and pressed with keytool -- the tap's `tap` act consuming
            the KeyDown, the `Command` event that follows it in the flight
            recorder, and the action's effect read back from the window
            server and `rift query`, each then undone. Two halves that can
            run alone: `layout` (focus, the tree, floating and fullscreen,
            layout modes, virtual workspaces) and `system` (macOS desktops,
            displays, exec, files, logs, Mission Control, closing windows)
  input     what must NOT be consumed (a bound key with the wrong modifiers, an
            unbound key, both reaching the app), key repeat on a held binding,
            a binding pressed during a modifier drag, an unmanaged window in
            front of the tile key, a burst, the tap chain against competing
            taps of every shape, and the tap's recovery after the window
            server disables it
  restart   save_and_exit, the Mission Control overlay (enabled only at
            startup), and a competing tap that was there before rift started

Everything runs inside the guest's Aqua session; on the host this script only
drives vm-exec and keeps the baselines. Nothing here ever posts a key or
installs a tap on the host.
"""
import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# vm-exec puts this script in ~/rift-harness/harness/ and the pushed directory
# beside it as hotkeys-input/; on the host the script sits in that directory.
ROOT = HERE if os.path.isdir(os.path.join(HERE, "fixtures")) else os.path.join(HERE, "hotkeys-input")
FIXTURES = os.path.join(ROOT, "fixtures")
IN_GUEST = os.path.exists(os.path.expanduser("~/rift-harness/bin/rift-cli")) and \
    os.path.expanduser("~").startswith("/Users/vm")

BEGIN = "===HOTKEYS-INPUT-RESULT-BEGIN==="
END = "===HOTKEYS-INPUT-RESULT-END==="
PARTS = ("actions", "input", "restart")
# `actions` is `layout` then `system` in one session; each can be run alone.
SUBPARTS = ("layout", "system")

# Exit statuses, shared by both halves.
OK, FINDINGS, UNMEASURED, RESTORE_FAILED = 0, 1, 2, 3


# =================================================================== keys

# CG virtual key codes (ANSI) for every key a binding here names, and the name
# rift's `config get` gives the same key, so a probe can be checked against
# what the running config actually binds.
KEYS = {
    "A": (0, "KeyA"), "S": (1, "KeyS"), "D": (2, "KeyD"), "F": (3, "KeyF"), "H": (4, "KeyH"),
    "G": (5, "KeyG"), "Z": (6, "KeyZ"), "X": (7, "KeyX"), "C": (8, "KeyC"), "V": (9, "KeyV"),
    "B": (11, "KeyB"), "Q": (12, "KeyQ"), "W": (13, "KeyW"), "E": (14, "KeyE"), "R": (15, "KeyR"),
    "Y": (16, "KeyY"), "T": (17, "KeyT"), "O": (31, "KeyO"), "U": (32, "KeyU"), "I": (34, "KeyI"),
    "P": (35, "KeyP"), "L": (37, "KeyL"), "J": (38, "KeyJ"), "K": (40, "KeyK"), "N": (45, "KeyN"),
    "M": (46, "KeyM"),
    "1": (18, "Digit1"), "2": (19, "Digit2"), "3": (20, "Digit3"), "4": (21, "Digit4"),
    "5": (23, "Digit5"), "6": (22, "Digit6"), "7": (26, "Digit7"), "8": (28, "Digit8"),
    "9": (25, "Digit9"), "0": (29, "Digit0"),
    "Equal": (24, "Equal"), "Minus": (27, "Minus"), "BracketRight": (30, "BracketRight"),
    "BracketLeft": (33, "BracketLeft"), "Quote": (39, "Quote"), "Semicolon": (41, "Semicolon"),
    "Backslash": (42, "Backslash"), "Comma": (43, "Comma"), "Slash": (44, "Slash"),
    "Period": (47, "Period"), "Space": (49, "Space"), "Backspace": (51, "Backspace"),
    "Escape": (53, "Escape"), "Tab": (48, "Tab"), "Return": (36, "Enter"),
    "F1": (122, "F1"), "F2": (120, "F2"), "F3": (99, "F3"), "F4": (118, "F4"), "F5": (96, "F5"),
    "F6": (97, "F6"), "F7": (98, "F7"), "F8": (100, "F8"), "F9": (101, "F9"), "F10": (109, "F10"),
    "F11": (103, "F11"), "F12": (111, "F12"), "F13": (105, "F13"), "F14": (107, "F14"),
    "Left": (123, "ArrowLeft"), "Right": (124, "ArrowRight"), "Down": (125, "ArrowDown"),
    "Up": (126, "ArrowUp"),
}
# The developer's two combinations, kept in the fixture so the bindings keep
# their real spellings.
COMBOS = {"sa": ["shift", "alt"], "ca": ["ctrl", "alt"]}
MODS = {"alt": "alt", "option": "alt", "lalt": "lalt", "ralt": "ralt", "shift": "shift",
        "lshift": "lshift", "rshift": "rshift", "ctrl": "ctrl", "control": "ctrl",
        "cmd": "cmd", "command": "cmd", "meta": "cmd"}
# rift's Modifiers bits: (left, right) per family.
FAMILY_BITS = {"shift": (0x01, 0x02), "ctrl": (0x04, 0x08), "alt": (0x10, 0x20), "cmd": (0x40, 0x80)}


def parse_spec(spec: str):
    """'sa + H' -> (keycode, 'shift+alt', rift key name, rift modifier bits)."""
    tokens = [t.strip() for t in spec.split("+") if t.strip()]
    key = tokens[-1]
    mods = []
    for tok in tokens[:-1]:
        low = tok.lower()
        if low in COMBOS:
            mods += COMBOS[low]
        elif low in MODS:
            mods.append(MODS[low])
        else:
            raise ValueError(f"unknown modifier {tok!r} in {spec!r}")
    if key not in KEYS:
        raise ValueError(f"unknown key {key!r} in {spec!r}")
    code, name = KEYS[key]
    bits = 0
    for m in mods:
        side = "l"
        fam = m
        if m.startswith("l") and m[1:] in FAMILY_BITS:
            fam = m[1:]
        elif m.startswith("r") and m[1:] in FAMILY_BITS:
            fam, side = m[1:], "r"
        left, right = FAMILY_BITS[fam]
        bits |= left if side == "l" else right
    return code, "+".join(dict.fromkeys(mods)) or "-", name, bits


def binding_matches(bound_bits: int, pressed_bits: int) -> bool:
    """Whether a press with these specific sides matches a binding, as rift
    expands it: a generic family takes either side or both, a sided one that
    side only, and a family the binding leaves out must not be held."""
    for left, right in FAMILY_BITS.values():
        b_l, b_r = bool(bound_bits & left), bool(bound_bits & right)
        p_l, p_r = bool(pressed_bits & left), bool(pressed_bits & right)
        if b_l and b_r:
            if not (p_l or p_r):
                return False
        elif b_l:
            if not p_l or p_r:
                return False
        elif b_r:
            if not p_r or p_l:
                return False
        elif p_l or p_r:
            return False
    return True


# ============================================================ the actions

EXEC_LOG = "/tmp/hotkeys-input/exec.log"


def exec_marker(tag: str) -> str:
    return '{ exec = ["/bin/sh", "-c", "echo %s >> %s"] }' % (tag, EXEC_LOG)


# Every binding in the fixture: (id, spec, TOML value, the reactor Command's
# variant this binding should produce, or None where the action never reaches
# the reactor). Ids name the action and, where one action has several shapes,
# which. The developer's own spellings are kept where the developer binds the
# action; the rest are Ctrl+Alt+Shift chords, which type nothing and which
# macOS binds to nothing, so a regression that lets one through is harmless.
# `{...}` placeholders are filled in once the test windows exist.
BINDINGS = [
    # --- the developer's bindings, verbatim
    ("move_focus.left", "Alt + H", '{ move_focus = "left" }', "move_focus"),
    ("move_focus.down", "Alt + J", '{ move_focus = "down" }', "move_focus"),
    ("move_focus.up", "Alt + K", '{ move_focus = "up" }', "move_focus"),
    ("move_focus.right", "Alt + L", '{ move_focus = "right" }', "move_focus"),
    ("focus_display.left", "Alt + S", '{ focus_display = "left" }', "focus_display"),
    ("focus_display.right", "Alt + G", '{ focus_display = "right" }', "focus_display"),
    ("focus_display.up", "Alt + W", '{ focus_display = "up" }', "focus_display"),
    ("move_node.left", "sa + H", '{ move_node = "left" }', "move_node"),
    ("move_node.down", "sa + J", '{ move_node = "down" }', "move_node"),
    ("move_node.up", "sa + K", '{ move_node = "up" }', "move_node"),
    ("move_node.right", "sa + L", '{ move_node = "right" }', "move_node"),
    ("toggle_window_floating.options", "sa + T",
     '{ toggle_window_floating = { center = true, size = "smart" } }',
     "toggle_window_floating_with_options"),
    ("toggle_fullscreen_within_gaps", "sa + M", '"toggle_fullscreen_within_gaps"',
     "toggle_fullscreen_within_gaps"),
    ("toggle_fullscreen", "sa + F", '"toggle_fullscreen"', "toggle_fullscreen"),
    ("switch_to_space.1", "Alt + 1", "{ switch_to_space = 1 }", "switch_to_space"),
    ("switch_to_space.2", "Alt + 2", "{ switch_to_space = 2 }", "switch_to_space"),
    ("switch_to_space.3", "Alt + 3", "{ switch_to_space = 3 }", "switch_to_space"),
    ("switch_to_space.4", "Alt + 4", "{ switch_to_space = 4 }", "switch_to_space"),
    ("switch_to_space.5", "Alt + 5", "{ switch_to_space = 5 }", "switch_to_space"),
    ("switch_space.left", "ca + Left", '{ switch_space = "left" }', "switch_space"),
    ("switch_space.right", "ca + Right", '{ switch_space = "right" }', "switch_space"),
    ("move_window_to_space.1", "sa + 1", "{ move_window_to_space = { index = 1 } }", "move_window_to_space"),
    ("move_window_to_space.2", "sa + 2", "{ move_window_to_space = { index = 2 } }", "move_window_to_space"),
    ("move_window_to_space.3", "sa + 3", "{ move_window_to_space = { index = 3 } }", "move_window_to_space"),
    ("move_window_to_space.follow.1", "ca + Shift + 1",
     "{ move_window_to_space = { index = 1, follow = true } }", "move_window_to_space"),
    ("move_window_to_space.follow.2", "ca + Shift + 2",
     "{ move_window_to_space = { index = 2, follow = true } }", "move_window_to_space"),
    ("move_window_to_space.follow.3", "ca + Shift + 3",
     "{ move_window_to_space = { index = 3, follow = true } }", "move_window_to_space"),
    ("create_space", "ca + N", '"create_space"', "create_space"),
    ("destroy_space", "ca + Backspace", '"destroy_space"', "destroy_space"),
    ("next_window", "Alt + N", '"next_window"', "next_window"),
    ("prev_window", "Alt + P", '"prev_window"', "prev_window"),
    ("toggle_workspace_layout", "sa + Space", '{ toggle_workspace_layout = ["bsp", "stack"] }',
     "toggle_workspace_layout"),
    ("set_workspace_layout.bsp", "ca + 1", '{ set_workspace_layout = { mode = "bsp" } }',
     "set_workspace_layout"),
    ("set_workspace_layout.stack", "ca + 2", '{ set_workspace_layout = { mode = "stack" } }',
     "set_workspace_layout"),
    ("toggle_stack", "Alt + Comma", '"toggle_stack"', "toggle_stack"),
    ("toggle_orientation", "Alt + Slash", '"toggle_orientation"', "toggle_orientation"),
    ("rotate", "sa + R", '{ rotate = "270" }', "rotate"),
    ("mirror.y", "sa + Y", '{ mirror = "y" }', "mirror"),
    ("mirror.x", "sa + X", '{ mirror = "x" }', "mirror"),
    ("balance", "sa + E", '"balance"', "balance"),
    ("resize_window_grow", "ca + Equal", '{ resize_window_grow = "vertical" }', "resize_window_grow"),
    ("resize_window_shrink", "ca + Minus", '{ resize_window_shrink = "vertical" }', "resize_window_shrink"),
    ("toggle_space_activated", "Alt + Z", '"toggle_space_activated"', "toggle_space_activated"),
    ("toggle_focus_floating", "ca + Shift + Space", '"toggle_focus_floating"', "toggle_focus_floating"),
    # --- everything else the config accepts
    ("show_mission_control_all", "ca + Shift + A", '"show_mission_control_all"', None),
    ("ascend", "ca + Shift + B", '"ascend"', "ascend"),
    ("show_mission_control_current", "ca + Shift + C", '"show_mission_control_current"', None),
    ("dismiss_mission_control", "ca + Shift + D", '"dismiss_mission_control"', None),
    ("exec.array", "ca + Shift + E", exec_marker("exec-array"), None),
    ("descend", "ca + Shift + F", '"descend"', "descend"),
    ("join_window.down", "ca + Shift + G", '{ join_window = "down" }', "join_window"),
    ("join_window.right", "ca + Shift + N", '{ join_window = "right" }', "join_window"),
    ("unjoin_windows", "ca + Shift + H", '"unjoin_windows"', "unjoin_windows"),
    ("consume_or_expel_window", "ca + Shift + I", '{ consume_or_expel_window = "right" }',
     "consume_or_expel_window"),
    ("toggle_window_floating.bare", "ca + Shift + J", '"toggle_window_floating"', "toggle_window_floating"),
    ("toggle_window_floating_with_options", "ca + Shift + K",
     "{ toggle_window_floating_with_options = { center = true } }", "toggle_window_floating_with_options"),
    ("resize_window_by", "ca + Shift + L", "{ resize_window_by = { amount = 80.0 } }", "resize_window_by"),
    ("move_mouse_to_display", "ca + Shift + M", '{ move_mouse_to_display = "left" }', "move_mouse_to_display"),
    ("reload_config", "ca + Shift + O", '"reload_config"', None),
    ("promote_to_master", "ca + Shift + P", '"promote_to_master"', "promote_to_master"),
    ("close_window.by_id", "ca + Shift + Q", "{ close_window = { window_server_id = {WSID_CLOSE} } }",
     "close_window"),
    ("restore_departure_layout", "ca + Shift + R", '"restore_departure_layout"', "restore_departure_layout"),
    ("swap_windows", "ca + Shift + S",
     "{ swap_windows = [[{PID}, {IDX_1}], [{PID}, {IDX_2}]] }", "swap_windows"),
    ("focus_window", "ca + Shift + T", "{ focus_window = { window_id = [{PID}, {IDX_3}] } }", "focus_window"),
    ("swap_master_stack", "ca + Shift + V", '"swap_master_stack"', "swap_master_stack"),
    ("close_window.focused", "ca + Shift + W", '"close_window"', "close_window"),
    ("exec.string", "ca + Shift + X", '{ exec = "/usr/bin/touch /tmp/hotkeys-input/exec-string.flag" }', None),
    ("move_window_to_display", "ca + Shift + Z", '{ move_window_to_display = { selector = "left" } }',
     "move_window_to_display"),
    ("move_workspace_to_display.left", "ca + Shift + 4",
     '{ move_workspace_to_display = { selector = "left" } }', "move_workspace_to_display"),
    ("move_window_to_display.by_id", "ca + Shift + 5",
     "{ move_window_to_display = { selector = {OTHER_DISPLAY_INDEX}, window_id = {IDX_3} } }",
     "move_window_to_display"),
    ("center_selection", "ca + Shift + 6", '"center_selection"', "center_selection"),
    ("snap_strip", "ca + Shift + 7", '"snap_strip"', "snap_strip"),
    ("scroll_strip", "ca + Shift + 8", "{ scroll_strip = { delta = 0.5 } }", "scroll_strip"),
    ("adjust_master_ratio", "ca + Shift + 9", "{ adjust_master_ratio = 0.1 }", "adjust_master_ratio"),
    ("adjust_master_count", "ca + Shift + 0", "{ adjust_master_count = { delta = 1 } }", "adjust_master_count"),
    ("move_workspace_to_display.right", "ca + Shift + Comma",
     '{ move_workspace_to_display = { selector = "right", wrap_around = true } }', "move_workspace_to_display"),
    ("debug", "ca + Shift + Period", '"debug"', "debug"),
    ("serialize", "ca + Shift + Slash", '"serialize"', "serialize"),
    ("show_timing", "ca + Shift + Semicolon", '"show_timing"', "show_timing"),
    ("save_layout", "ca + Shift + Quote", '{ save_layout = { path = "/tmp/hotkeys-input/save.ron" } }',
     "save_layout"),
    ("autosave_layout", "ca + Shift + BracketLeft",
     '{ autosave_layout = { path = "/tmp/hotkeys-input/autosave.ron" } }', "autosave_layout"),
    ("restore_layout", "ca + Shift + BracketRight",
     '{ restore_layout = { path = "/tmp/hotkeys-input/save.ron", scope = "workspace" } }', "restore_layout"),
    ("dump_trace", "ca + Shift + Backslash",
     '{ dump_trace = { path = "/tmp/hotkeys-input/hotkey-dump.trace" } }', "dump_trace"),
    ("record_trace.start", "ca + Shift + Equal",
     '{ record_trace = { path = "/tmp/hotkeys-input/hotkey-record.trace" } }', "record_trace"),
    ("record_trace.stop", "ca + Shift + Minus", "{ record_trace = {} }", "record_trace"),
    # virtual workspaces: the Wm forms, then the table forms that skip the
    # window manager and go straight to the reactor
    ("create_workspace", "ca + Shift + F1", '"create_workspace"', "create_workspace"),
    ("next_workspace", "ca + Shift + F2", '"next_workspace"', "next_workspace"),
    ("prev_workspace", "ca + Shift + F3", '"prev_workspace"', "prev_workspace"),
    ("switch_to_workspace.1", "ca + Shift + F4", "{ switch_to_workspace = 1 }", "switch_to_workspace"),
    ("switch_to_workspace.0", "ca + Shift + F5", "{ switch_to_workspace = 0 }", "switch_to_workspace"),
    ("switch_to_last_workspace", "ca + Shift + F6", '"switch_to_last_workspace"', "switch_to_last_workspace"),
    ("move_window_to_workspace.next", "ca + Shift + F7", '{ move_window_to_workspace = "next" }',
     "move_window_to_workspace"),
    ("move_window_to_workspace.table", "ca + Shift + F8",
     "{ move_window_to_workspace = { workspace = 1, follow = true } }", "move_window_to_workspace"),
    ("destroy_workspace", "ca + Shift + F9", '"destroy_workspace"', "destroy_workspace"),
    ("next_workspace.skip_empty", "ca + Shift + F10", "{ next_workspace = true }", "next_workspace"),
    ("prev_workspace.no_skip", "ca + Shift + F11", "{ prev_workspace = false }", "prev_workspace"),
    ("save_and_exit", "ca + Shift + F12", '"save_and_exit"', "save_and_exit"),
    # probes for the input and restart parts: exec, because a line in a file
    # counts exactly how many times an action ran and nothing else reacts to it
    ("probe.a", "ca + F9", exec_marker("probe-a"), None),
    ("probe.b", "ca + F10", exec_marker("probe-b"), None),
    ("probe.repeat", "ca + F11", exec_marker("repeat"), None),
    ("probe.burst", "ca + F12", exec_marker("burst"), None),
    ("probe.drag", "Cmd + Alt + F6", exec_marker("drag"), None),
    ("probe.ralt", "RAlt + F8", exec_marker("ralt"), None),
]
ACTIONS = {b[0]: {"id": b[0], "spec": b[1], "toml": b[2], "ev": b[3]} for b in BINDINGS}

# The fixture's own app rules, ahead of the developer's: the test windows tile
# on arrival, one floats, one is never managed at all.
APP_RULES = [
    '{ app_name = "keysink", title_substring = "hk-unmanaged", manage = false },',
    '{ app_name = "keysink", title_substring = "hk-float", floating = true },',
    '{ app_name = "keysink", floating = false },',
]
SENTINEL = "# hotkeys-input fixture -- written by harness/hotkeys-input/run.py"


# ============================================================ host half

def write_fixture_file() -> str:
    """fixtures/all-actions.keys.toml, the readable form of BINDINGS."""
    lines = ["# The [keys] table of the hotkeys-input fixture: every hotkey action the",
             "# fork's config accepts, bound once (several actions in more than one shape,",
             "# because each shape takes a different path to the reactor), plus the probes",
             "# the input and restart parts count with.",
             "#",
             "# run.py writes the whole fixture at run time: the guest's own",
             "# ~/.config/rift/config.toml with its [keys] replaced by this table, three app",
             "# rules for the test app put ahead of the developer's, and",
             "# [settings.ui.mission_control] enabled. The {PLACEHOLDERS} are filled in",
             "# once the test windows exist: {PID} keysink's pid, {IDX_n} the rift window",
             "# index of hk-n, {WSID_CLOSE} hk-2's window-server id, {OTHER_DISPLAY_INDEX}",
             "# the other display's position in `query displays`. This file is generated",
             "# from BINDINGS in run.py (run.py --write-fixture) and is not read by the run.",
             "",
             "[modifier_combinations]",
             'sa = "Shift + Alt"',
             'ca = "Ctrl + Alt"',
             "",
             "# app_rules prepended to the developer's:",
             ] + ["#   " + r for r in APP_RULES] + ["", "[keys]"]
    lines += [f'"{b[1]}" = {b[2]}' for b in BINDINGS]
    path = os.path.join(FIXTURES, "all-actions.keys.toml")
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


def host_main(args) -> int:
    repo = os.path.abspath(os.path.join(ROOT, "..", ".."))
    if args.write_fixture:
        print(f"hotkeys-input: wrote {os.path.relpath(write_fixture_file(), repo)}")
        return OK
    if args.import_result:
        # A result a by-hand vm-exec run left in the guest, kept exactly as
        # --baseline would have kept it.
        fetched = subprocess.run([os.path.join(repo, "scripts", "vm-ssh"), f"cat {args.import_result}"],
                                 capture_output=True, text=True)
        try:
            result = json.loads(fetched.stdout)
        except ValueError:
            print(f"hotkeys-input: could not read {args.import_result} from the guest", flush=True)
            return UNMEASURED
        bad = [i for i in result.get("invariants", []) if not i.get("ok") and i.get("name") in
               ("config restored", "rift running", "competitor taps gone", "test windows closed")]
        if bad:
            print(f"hotkeys-input: not keeping a run whose clean-up failed: {bad}", flush=True)
            return FINDINGS
        name = ("calibration-" if result.get("via_cli") else "") + result["part"] + ".json"
        out = os.path.join(ROOT, "baseline", baseline_name(result["version"]))
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, name), "w") as fh:
            json.dump(result, fh, indent=1, sort_keys=True)
            fh.write("\n")
        print(f"hotkeys-input: kept {os.path.relpath(os.path.join(out, name), repo)}", flush=True)
        return OK
    if args.compare:
        a, b = (json.load(open(p)) for p in args.compare)
        findings = compare(a, b)
        print_findings(findings)
        return FINDINGS if any(f["level"] == "regression" for f in findings) else OK
    if args.selftest:
        return host_selftest(repo, args)
    # A calibration (--via-cli) is kept and compared under its own name,
    # `calibration-<part>.json`, never in place of a keyboard recording.
    prefix = "calibration-" if args.via_cli else ""
    parts = [args.part] if args.part else (["actions"] if args.via_cli else list(PARTS))
    worst = OK
    current = {}
    for part in parts:
        extra = (["--baseline"] if args.baseline else []) + (["--via-cli"] if args.via_cli else [])
        status, result = run_in_guest(repo, part, extra=extra)
        if result is None:
            print(f"hotkeys-input: part {part} produced no result (exit {status})", flush=True)
            return max(status, UNMEASURED)
        if bool(result.get("via_cli")) != bool(args.via_cli):
            print("hotkeys-input: the guest ran a different mode than asked for; not keeping it", flush=True)
            return UNMEASURED
        current[part] = result
        worst = max(worst, status)
        if status == RESTORE_FAILED:
            print("hotkeys-input: THE GUEST'S CONFIG WAS NOT RESTORED; stopping", flush=True)
            return RESTORE_FAILED
    if args.baseline:
        version = next(iter(current.values()))["version"]
        out = os.path.join(ROOT, "baseline", baseline_name(version))
        os.makedirs(out, exist_ok=True)
        for part, result in current.items():
            with open(os.path.join(out, f"{prefix}{part}.json"), "w") as fh:
                json.dump(result, fh, indent=1, sort_keys=True)
                fh.write("\n")
        print(f"hotkeys-input: baseline written to {os.path.relpath(out, repo)}", flush=True)
        return worst
    base_dir = newest_baseline(f"{prefix}*.json" if prefix else "[!c]*.json")
    if not base_dir:
        print(f"hotkeys-input: no {'calibration ' if prefix else ''}baseline to check against; "
              f"run --baseline{' --via-cli' if prefix else ''} first", flush=True)
        return UNMEASURED
    print(f"hotkeys-input: checking against {os.path.relpath(base_dir, repo)}", flush=True)
    findings = []
    for part, result in current.items():
        path = os.path.join(base_dir, f"{prefix}{part}.json")
        if not os.path.exists(path):
            findings.append(finding("review", part, "-", "no baseline for this part"))
            continue
        findings += compare(json.load(open(path)), result)
    print_findings(findings)
    if any(f["level"] == "regression" for f in findings):
        return max(worst, FINDINGS)
    return worst if worst in (UNMEASURED, RESTORE_FAILED) else OK


def run_in_guest(repo: str, part: str, extra=()):
    """One locked vm-exec job; returns (exit status, the result document)."""
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "14400")
    env.setdefault("HX_TIMEOUT", "1500")
    cmd = [os.path.join(repo, "scripts", "vm-exec"), "--push", ROOT,
           os.path.join(ROOT, "run.py"), "--part", part] + list(extra)
    print(f"hotkeys-input: {' '.join(os.path.relpath(c, repo) if c.startswith(repo) else c for c in cmd)}",
          flush=True)
    proc = subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    lines = []
    for line in proc.stdout:
        lines.append(line)
        sys.stdout.write(line)
        sys.stdout.flush()
    status = proc.wait()
    text = "".join(lines)
    if "rift is NOT running after this run" in text:
        # vm-exec looked after the job and found no rift: whatever the
        # result says, the run failed, and the next harness would measure a
        # guest without a window manager.
        print("hotkeys-input: vm-exec says rift is NOT running after this run -- a failed run", flush=True)
        status = max(status, FINDINGS)
    result = None
    if BEGIN in text and END in text:
        body = text.split(BEGIN, 1)[1].split(END, 1)[0]
        path = body.strip().splitlines()[0].strip() if body.strip() else ""
        if path:
            fetched = subprocess.run([os.path.join(repo, "scripts", "vm-ssh"), f"cat {path}"],
                                     capture_output=True, text=True)
            try:
                result = json.loads(fetched.stdout)
            except ValueError:
                result = None
    if result is not None:
        if "rift is NOT running after this run" in text:
            result.setdefault("invariants", []).append(
                {"name": "rift running after the run (vm-exec)", "ok": False,
                 "detail": "vm-exec found no rift in the guest once the job had ended"})
        if "rift was NOT running in the guest; restarting it before this run" in text:
            result.setdefault("notes", []).append("vm-exec found rift dead before this run and restarted it")
    return status, result


def baseline_name(version: str) -> str:
    """The baseline directory for a `rift --version` line: the version alone,
    as every harness names its baselines, without the binary's name in front."""
    return version.strip().removeprefix("rift ").strip()


def newest_baseline(pattern="*.json"):
    dirs = [d for d in glob.glob(os.path.join(ROOT, "baseline", "*"))
            if os.path.isdir(d) and glob.glob(os.path.join(d, pattern))]
    if not dirs:
        return None
    return max(dirs, key=lambda d: max((os.path.getmtime(p) for p in glob.glob(os.path.join(d, "*.json"))),
                                       default=0))


def finding(level: str, part: str, what: str, text: str) -> dict:
    return {"level": level, "part": part, "id": what, "text": text}


def print_findings(findings) -> None:
    if not findings:
        print("hotkeys-input: no differences", flush=True)
        return
    for f in sorted(findings, key=lambda f: (f["level"] != "regression", f["part"], f["id"])):
        print(f"  {f['level'].upper():10s} {f['part']:8s} {f['id']}: {f['text']}", flush=True)
    n = sum(1 for f in findings if f["level"] == "regression")
    print(f"hotkeys-input: {n} regression(s), {len(findings) - n} change(s) to review", flush=True)


def compare(base: dict, cur: dict) -> list:
    """Every difference between two recordings of one part, as findings.

    Regressions: an action no longer delivered (no consuming tap act, or not
    the Command it used to produce), an effect no longer observed, a key that
    used to reach the app no longer reaching it or one that did not now
    leaking through, more actions firing for one press, a hotkey a competitor
    now steals, a scenario missing. Changes to review: anything that started
    working, a different Command payload, different counts, different tap
    chain observations. Recordings from different display sizes are refused.
    """
    part = cur.get("part", base.get("part", "?"))
    out = []
    bsz = (base.get("env") or {}).get("display_sizes")
    csz = (cur.get("env") or {}).get("display_sizes")
    if bsz and csz and sorted(map(tuple, bsz)) != sorted(map(tuple, csz)):
        return [finding("regression", part, "env",
                        f"display sizes differ ({bsz} vs {csz}); refusing to compare")]
    if base.get("fixture", {}).get("guest_config_sha256") != cur.get("fixture", {}).get("guest_config_sha256"):
        out.append(finding("review", part, "env", "the guest's config.toml changed since the baseline, "
                                                  "so the fixture built from it changed too"))
    for key in ("sa_loaded", "visible_frames", "dock"):
        bv, cv = (base.get("env") or {}).get(key), (cur.get("env") or {}).get(key)
        if bv is not None and bv != cv:
            out.append(finding("review", part, "env", f"{key}: {bv} -> {cv}"))
    died_before = set((base.get("env") or {}).get("rift_restarts") or [])
    died_now = set((cur.get("env") or {}).get("rift_restarts") or [])
    if died_now - died_before:
        out.append(finding("regression", part, "env", f"rift died during the run, on {sorted(died_now - died_before)}"))
    if died_before - died_now:
        out.append(finding("review", part, "env", f"rift no longer dies on {sorted(died_before - died_now)}"))
    bres = {r["id"]: r for r in base.get("results", [])}
    cres = {r["id"]: r for r in cur.get("results", [])}
    for rid, b in bres.items():
        c = cres.get(rid)
        if c is None:
            out.append(finding("regression", part, rid, "not measured in this run"))
            continue
        if b.get("status") == "skipped" or c.get("status") == "skipped":
            if b.get("status") != c.get("status"):
                out.append(finding("review", part, rid, f"status {b.get('status')} -> {c.get('status')}"
                                                        f" ({c.get('why') or b.get('why') or ''})"))
            continue
        for field, worse in (("delivered", False), ("effect_observed", False)):
            bv, cv = b.get(field), c.get(field)
            if bv is None and cv is None:
                continue
            if bv != cv:
                level = "regression" if cv == worse and bv != worse else "review"
                out.append(finding(level, part, rid, f"{field} {bv} -> {cv}; {c.get('detail', '')}"))
        if b.get("command") != c.get("command") and b.get("command") is not None:
            out.append(finding("review", part, rid,
                               f"command {json.dumps(b.get('command'))} -> {json.dumps(c.get('command'))}"))
        if b.get("app_received") != c.get("app_received") and b.get("app_received") is not None:
            # A key the app used to get and no longer does has been swallowed;
            # a key it used to be spared and now gets has leaked through.
            out.append(finding("regression", part, rid,
                               f"app_received {b.get('app_received')} -> {c.get('app_received')}"))
        for field in ("fired", "tap_keydowns_consumed", "competitor_saw_hotkey",
                      "competitor_saw_passthrough", "app_keydowns"):
            if field in b and b.get(field) != c.get(field):
                level = "review"
                if field == "fired" and isinstance(b.get(field), int) and isinstance(c.get(field), int):
                    if c[field] > b[field] or (b[field] > 0 and c[field] == 0):
                        level = "regression"
                out.append(finding(level, part, rid, f"{field} {b.get(field)} -> {c.get(field)}"))
    for rid in cres:
        if rid not in bres:
            out.append(finding("review", part, rid, "new scenario, not in the baseline"))
    # A broken invariant is a regression the first time; one the baseline
    # broke too is the same bug still there (a known crash), and one only
    # the baseline broke is fixed.
    broken_before = {i.get("name") for i in base.get("invariants", []) if not i.get("ok")}
    for inv in cur.get("invariants", []):
        if not inv.get("ok"):
            level = "review" if inv.get("name") in broken_before else "regression"
            text = ("still broken, as in the baseline: " if level == "review" else "invariant broke: ") + \
                str(inv.get("detail"))
            out.append(finding(level, part, inv.get("name", "?"), text))
    broken_now = {i.get("name") for i in cur.get("invariants", []) if not i.get("ok")}
    for name in sorted(broken_before - broken_now):
        out.append(finding("review", part, name, "broken in the baseline, holds now"))
    return out


def host_selftest(repo: str, args) -> int:
    """Fail on purpose, twice over.

    Offline: the comparison is run against copies of the newest baseline with
    faults injected -- an action that stopped firing, an effect that stopped
    showing, a key that leaked through to the app, a hotkey a competitor now
    steals, a repeat that fires every time, a scenario that went missing, a
    broken invariant -- and each must come back a regression, while the
    baseline against itself must come back clean.

    Live: the guest's own `--part selftest` presses real keys against wrong
    expectations and must report every one of them as a failure, and its
    control as a pass.
    """
    failures = []
    base_dir = newest_baseline()
    docs = [json.load(open(p)) for p in sorted(glob.glob(os.path.join(base_dir, "*.json")))] if base_dir else []
    # The kept calibration recordings are real documents too, whatever mode
    # made them: faults injected into them prove the comparison on the shapes
    # a run actually produces.
    docs += [json.load(open(p)) for p in sorted(glob.glob(os.path.join(ROOT, "baseline", "*", "calibration-*",
                                                                       "*.json")))]
    # And a synthetic one, for the field kinds only the input part records
    # (keys reaching the app, how often an action fired), until a real input
    # recording exists to carry them.
    if not any("app_received" in r for d in docs for r in d.get("results", [])):
        docs.append(SYNTHETIC)
    for base in docs:
        part = base.get("part")
        clean = [f for f in compare(base, base) if f["level"] == "regression"]
        if clean:
            failures.append(f"{part}: the baseline against itself reported {len(clean)} regression(s)")
        injected = 0
        for rid, mutate, why in fault_plan(base):
            cur = json.loads(json.dumps(base))
            mutate(cur)
            found = [f for f in compare(base, cur) if f["level"] == "regression" and f["id"] in (rid, "env")]
            injected += 1
            if not found:
                failures.append(f"{part}: injected '{why}' on {rid} and the comparison did not call it a regression")
        print(f"hotkeys-input selftest: {part}: {injected} fault(s) injected offline", flush=True)
    if not args.offline:
        status, result = run_in_guest(repo, "selftest")
        if result is None:
            failures.append(f"the live selftest produced no result (exit {status})")
        elif status == UNMEASURED or not result.get("results"):
            why = "; ".join(n for n in result.get("notes", []) if n.startswith("UNMEASURABLE")) or f"exit {status}"
            failures.append(f"the live selftest could not measure: {why}")
        else:
            for r in result.get("results", []):
                want_fail = r.get("expect_fail", False)
                failed = r.get("status") != "pass"
                if want_fail and not failed:
                    failures.append(f"live: {r['id']} expected to fail and did not ({r.get('detail')})")
                if not want_fail and failed:
                    failures.append(f"live: control {r['id']} failed ({r.get('detail')})")
            if status == RESTORE_FAILED:
                failures.append("live: the guest's config was not restored")
            print(f"hotkeys-input selftest: live: {len(result.get('results', []))} case(s)", flush=True)
    for f in failures:
        print(f"  SELFTEST FAILURE: {f}", flush=True)
    print("hotkeys-input selftest: " + ("FAILED" if failures else "passed"), flush=True)
    return FINDINGS if failures else OK


SYNTHETIC = {
    "part": "synthetic", "version": "selftest",
    "env": {"display_sizes": [[2147, 1137], [1864, 1049]], "sa_loaded": True},
    "fixture": {"guest_config_sha256": "0"},
    "results": [
        {"id": "move_focus.left", "delivered": True, "effect_observed": True, "command": {"move_focus": "left"}},
        {"id": "wrong_mods.alt_h.plain", "delivered": False, "app_received": True, "effect_observed": False},
        {"id": "sided.ralt_f8.right_alt", "delivered": True, "app_received": False, "effect_observed": True},
        {"id": "repeat.held_autorepeat", "fired": 1, "delivered": True, "effect_observed": True},
        {"id": "tapchain.session.head.swallow", "fired": 1, "competitor_saw_hotkey": False},
    ],
    "invariants": [{"name": "config restored", "ok": True}],
}


def fault_plan(base: dict):
    """(scenario id, mutation, description) faults for one part's baseline."""
    plan = []
    results = base.get("results", [])

    def first(pred):
        return next((r for r in results if pred(r)), None)

    def setter(rid, field, value):
        def mutate(doc):
            for r in doc["results"]:
                if r["id"] == rid:
                    r[field] = value
        return mutate

    r = first(lambda r: r.get("delivered") is True)
    if r:
        plan.append((r["id"], setter(r["id"], "delivered", False), "delivered -> False"))
    r = first(lambda r: r.get("effect_observed") is True)
    if r:
        plan.append((r["id"], setter(r["id"], "effect_observed", False), "effect_observed -> False"))
    r = first(lambda r: r.get("app_received") is False)
    if r:
        plan.append((r["id"], setter(r["id"], "app_received", True), "a swallowed key leaks to the app"))
    r = first(lambda r: r.get("app_received") is True)
    if r:
        plan.append((r["id"], setter(r["id"], "app_received", False), "a pass-through key is swallowed"))
    r = first(lambda r: isinstance(r.get("fired"), int) and r.get("fired") == 1)
    if r:
        plan.append((r["id"], setter(r["id"], "fired", 16), "one press fires sixteen times"))
    r = first(lambda r: isinstance(r.get("fired"), int) and r.get("fired", 0) > 0)
    if r:
        plan.append((r["id"], setter(r["id"], "fired", 0), "a hotkey stops firing (stolen)"))
    if results:
        rid = results[-1]["id"]

        def drop(doc, rid=rid):
            doc["results"] = [x for x in doc["results"] if x["id"] != rid]
        plan.append((rid, drop, "scenario missing"))

        def broken(doc):
            doc.setdefault("invariants", []).append({"name": "selftest-invariant", "ok": False,
                                                     "detail": "injected"})
        plan.append(("selftest-invariant", broken, "a broken invariant"))
    return plan


# ============================================================ guest half
#
# Everything below runs inside the guest.

def guest_imports():
    global chaos
    sys.path.insert(0, HERE)
    import chaos as _chaos  # noqa: E402  pushed beside this script by vm-exec
    chaos = _chaos


HOME = os.path.expanduser("~")
BIN = f"{HOME}/rift-harness/bin"
CLI = f"{BIN}/rift-cli"
KEYTOOL = f"{BIN}/keytool"
TAPTOOL = f"{BIN}/taptool"
KEYSINK = f"{BIN}/keysink"
DTOOL = f"{BIN}/dtool"
WORK = f"{HOME}/rift-harness/hotkeys-input"
RUN = "/tmp/hotkeys-input"
CONFIG = f"{HOME}/.config/rift/config.toml"
BACKUP = f"{WORK}/config.backup.toml"
PENDING = f"{WORK}/RESTORE-PENDING"
RIFT_ERR = "/tmp/rift.err"
RIFT_OUT = "/tmp/rift.out"
LAYOUT = f"{HOME}/.rift/layout.ron"
UID = os.getuid()


class Unmeasurable(Exception):
    """The run cannot go on; whatever it changed is put back and it exits 2."""


def run(args, timeout=20):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def cli(*args, timeout=20):
    return run([CLI] + list(args), timeout=timeout)


def query(*args):
    rc, out, _ = cli("query", *args)
    if rc != 0 or not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def execute(*args, timeout=20):
    rc, out, err = cli("execute", *args, timeout=timeout)
    return rc == 0, (out + "\n" + err).strip()


def say(msg: str) -> None:
    print(msg, flush=True)


def rift_pid():
    rc, out, _ = run(["/usr/bin/pgrep", "-f", f"^{BIN}/rift$"])
    pids = [int(p) for p in out.split()] if rc == 0 and out else []
    return pids[0] if pids else None


def rift_version() -> str:
    rc, out, _ = run([f"{BIN}/rift", "--version"])
    return out.strip() if rc == 0 else "unknown"


def file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def read_from(path: str, offset: int) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def count_lines(path: str, tag: str) -> int:
    try:
        with open(path) as fh:
            return sum(1 for line in fh if line.strip() == tag)
    except OSError:
        return 0


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canon(doc):
    """`config get` with its hash-ordered binding lists sorted, so two reads of
    the same file compare equal."""
    if not isinstance(doc, dict):
        return json.dumps(doc, sort_keys=True)
    d = dict(doc)
    for k in ("key_specs", "keys"):
        if isinstance(d.get(k), list):
            d[k] = sorted(d[k], key=lambda e: json.dumps(e, sort_keys=True))
    return json.dumps(d, sort_keys=True)


def wait_for(pred, timeout: float, interval: float = 0.15):
    deadline = time.time() + timeout
    value = pred()
    while not value and time.time() < deadline:
        time.sleep(interval)
        value = pred()
    return value


# ---------------------------------------------------------------- config

class ConfigGuard:
    """The fixture goes over the guest's config.toml and the original comes back.

    The original is backed up byte for byte before anything is written, with a
    RESTORE-PENDING marker beside it until it has been put back and verified:
    the file's SHA-256 against the one taken first, and the running config
    (`config get`) against the one read first. A run that cannot show both
    exits 3 and leaves the backup and the marker for a person. A run that
    finds the marker from a crashed predecessor, with the fixture still in
    place, puts that run's backup back before it does anything else.
    """

    def __init__(self):
        self.original = None
        self.original_sha = None
        self.running_before = None
        self.installed = False
        self.restored = None
        self.last = None

    def recover_crashed_run(self) -> str:
        if not os.path.exists(PENDING) or not os.path.exists(BACKUP):
            return ""
        with open(CONFIG, "rb") as fh:
            now = fh.read()
        if SENTINEL.encode() not in now:
            # The marker outlived a restore that did happen (or a person put
            # the file back); the config on disk is not ours.
            os.remove(PENDING)
            return "stale RESTORE-PENDING marker removed; config.toml was not the fixture"
        with open(BACKUP, "rb") as fh:
            original = fh.read()
        self._write(original)
        probe = parse_spec(ACTIONS["probe.a"]["spec"])

        def gone():
            doc = self.running()
            return doc is not None and not any(k.get("key_code") == probe[2] and k.get("modifiers") == 60
                                               for k, _ in doc.get("keys") or [])
        ok = wait_for(gone, 10)
        try:
            os.remove(PENDING)
        except OSError:
            pass
        return ("restored a crashed run's backup over its fixture" if ok else
                "restored a crashed run's backup; rift did not confirm the reload")

    def backup(self):
        with open(CONFIG, "rb") as fh:
            self.original = fh.read()
        self.original_sha = sha256(self.original)
        if SENTINEL.encode() in self.original:
            raise Unmeasurable("config.toml is already a hotkeys-input fixture and no backup is pending; "
                               "put the developer's config back by hand first")
        os.makedirs(WORK, exist_ok=True)
        with open(BACKUP, "wb") as fh:
            fh.write(self.original)
        with open(PENDING, "w") as fh:
            fh.write(f"{time.ctime()} sha256={self.original_sha}\n")
        self.running_before = self.running()

    def running(self):
        rc, out, _ = cli("execute", "config", "get")
        if rc != 0:
            return None
        try:
            doc = json.loads(out)
        except ValueError:
            return None
        return doc

    @staticmethod
    def _write(data: bytes) -> None:
        # Atomic: the watcher must never read a half-written file, which it
        # would reject without a word (config-compat, finding 8).
        tmp = CONFIG + ".hotkeys-input.tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, CONFIG)

    def install(self, text: str, expect_specs: dict, prev=None, check=None, timeout: float = 12.0) -> dict:
        """Write the fixture and wait until the running config has changed from
        `prev` and binds every key it should. `check(have)` can insist on a
        value too. Returns (rift key name, modifier bits) -> command."""
        self.installed = True
        before = canon(prev) if prev is not None else None
        self._write(text.encode())

        def took():
            doc = self.running()
            if not doc or (before is not None and canon(doc) == before):
                return None
            # rift reports specs with the combinations expanded and its own
            # modifier names, so compare by parsed key and modifier bits.
            have = {}
            for (keyinfo, command) in doc.get("keys") or []:
                have[(keyinfo.get("key_code"), keyinfo.get("modifiers"))] = command
            for spec, (name, bits) in expect_specs.items():
                if (name, bits) not in have:
                    return None
            if check and not check(have):
                return None
            self.last = doc
            return have
        have = wait_for(took, timeout, 0.3)
        if not have:
            raise Unmeasurable("the fixture config did not take: hot reload never bound its keys")
        return have

    def restore(self) -> dict:
        """Put the original back; verified twice over. Never raises."""
        out = {"attempted": True}
        try:
            if self.original is None:
                out.update(ok=True, detail="nothing was backed up, nothing to restore")
                self.restored = out
                return out
            self._write(self.original)
            with open(CONFIG, "rb") as fh:
                now = fh.read()
            out["file_sha_ok"] = sha256(now) == self.original_sha

            def same():
                doc = self.running()
                return doc is not None and self.running_before is not None and \
                    canon(doc) == canon(self.running_before)
            out["running_ok"] = bool(wait_for(same, 15, 0.4))
            out["ok"] = out["file_sha_ok"] and out["running_ok"]
            if out["ok"]:
                try:
                    os.remove(PENDING)
                except OSError:
                    pass
            out["detail"] = ("original config.toml back byte for byte and running" if out["ok"] else
                             f"RESTORE NOT VERIFIED (file sha ok={out['file_sha_ok']}, running config "
                             f"ok={out['running_ok']}); backup left at {BACKUP}")
        except Exception as exc:  # the restore must report, never raise
            out.update(ok=False, detail=f"restore raised {exc!r}; backup left at {BACKUP}")
        self.restored = out
        return out


def overview_has_previews() -> bool:
    """Whether this build's Mission Control is upstream's Overview, whose
    window previews (on by default) need Screen Recording. Without that
    permission it asks for it and does not open at all, so every overlay
    check would measure the permission, not the key; the fixture turns
    previews off where the setting exists. The fork's Mission Control has
    no such setting and needs no permission."""
    rc, out, _ = cli("execute", "config", "get")
    try:
        mc = json.loads(out)["settings"]["ui"]["mission_control"]
    except (ValueError, KeyError, TypeError):
        return False
    return rc == 0 and isinstance(mc, dict) and "window_previews" in mc


def build_fixture(original: str, values: dict, previews_off: bool = False) -> str:
    """The developer's guest config with its keys replaced by every binding
    here, this harness's app rules ahead of its own, and Mission Control on
    (it takes effect only at startup; see the restart part), its window
    previews off where the build has them (`overview_has_previews`)."""
    lines = original.splitlines()
    try:
        keys_at = next(i for i, l in enumerate(lines) if l.strip() == "[keys]")
    except StopIteration:
        raise Unmeasurable("the guest's config has no [keys] table to replace")
    body = lines[:keys_at]
    try:
        rules_at = next(i for i, l in enumerate(body) if l.strip().startswith("app_rules = ["))
    except StopIteration:
        raise Unmeasurable("the guest's config has no app_rules array to extend")
    body = body[:rules_at + 1] + ["  " + r for r in APP_RULES] + body[rules_at + 1:]
    try:
        mc = next(i for i, l in enumerate(body) if l.strip() == "[settings.ui.mission_control]")
        en = next(i for i in range(mc + 1, min(mc + 6, len(body))) if body[i].strip().startswith("enabled"))
        body[en] = "enabled = true"
    except StopIteration:
        raise Unmeasurable("the guest's config has no [settings.ui.mission_control] enabled line")
    if previews_off:
        end = next((i for i in range(mc + 1, len(body)) if body[i].strip().startswith("[")), len(body))
        at = next((i for i in range(mc + 1, end) if body[i].strip().startswith("window_previews")), None)
        if at is None:
            body.insert(en + 1, "window_previews = false")
        else:
            body[at] = "window_previews = false"
    out = [SENTINEL,
           f"# The original is at {BACKUP} until the run puts it back.", ""] + body + ["[keys]"]
    for b in BINDINGS:
        value = b[2]
        for k, v in values.items():
            value = value.replace("{" + k + "}", str(v))
        out.append(f'"{b[1]}" = {value}')
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- keysink

class Keysink:
    """The test app: windows rift tiles, and a record of every key it got."""

    def __init__(self, titles):
        self.titles = list(titles)
        self.proc = None
        self.pid = None

    def start(self):
        os.makedirs(RUN, exist_ok=True)
        for name in ("keysink.log", "keysink.state"):
            try:
                os.remove(os.path.join(RUN, name))
            except OSError:
                pass
        self.proc = subprocess.Popen([KEYSINK, RUN] + self.titles, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self.pid = self.proc.pid
        if not wait_for(lambda: self.state().get("pid") == str(self.pid), 10):
            raise Unmeasurable("keysink did not start")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        run(["/usr/bin/pkill", "-f", f"^{KEYSINK} "])

    def state(self) -> dict:
        try:
            with open(os.path.join(RUN, "keysink.state")) as fh:
                return dict(l.split("=", 1) for l in fh.read().splitlines() if "=" in l)
        except OSError:
            return {}

    def key(self):
        st = self.state()
        return st.get("key") if st.get("active") == "1" else None

    def log_offset(self) -> int:
        return file_size(os.path.join(RUN, "keysink.log"))

    def events_since(self, offset: int) -> list:
        out = []
        for line in read_from(os.path.join(RUN, "keysink.log"), offset).splitlines():
            parts = line.split()
            if len(parts) < 6:
                continue
            fields = dict(p.split("=", 1) for p in parts[2:] if "=" in p)
            out.append({"ms": float(parts[0]), "kind": parts[1], "code": int(fields.get("code", -1)),
                        "flags": int(fields.get("flags", "0"), 16), "repeat": fields.get("repeat") == "1",
                        "key": fields.get("key"), "chars": fields.get("chars")})
        return out

    def open(self, title: str):
        with open(os.path.join(RUN, "keysink.open"), "w") as fh:
            fh.write(title)
        os.kill(self.pid, signal.SIGUSR1)
        if title not in self.titles:
            self.titles.append(title)

    def front(self, title: str) -> bool:
        with open(os.path.join(RUN, "keysink.front"), "w") as fh:
            fh.write(title)
        os.kill(self.pid, signal.SIGUSR2)
        return bool(wait_for(lambda: self.key() == title, 3))

    def frames(self) -> dict:
        """Window-server truth: on-screen keysink windows, front to back."""
        rc, out, _ = run([TAPTOOL, "windows", str(self.pid)])
        frames = {}
        order = []
        for line in out.splitlines():
            p = line.split()
            if len(p) >= 6 and p[1] == "0":
                wsid = int(p[0])
                frames[wsid] = tuple(int(float(v)) for v in p[2:6])
                order.append(wsid)
        return {"frames": frames, "order": order}


# ---------------------------------------------------------------- the press

class Press:
    counter = 0

    def __init__(self, rid, spec, kind="press"):
        Press.counter += 1
        self.seq = Press.counter
        self.sliced_by = None
        self.id = rid
        self.spec = spec
        self.kind = kind
        self.t0 = self.t1 = self.t_end = None
        self.pid = None
        self.output = ""
        self.collected = False
        self.acts, self.cmds, self.note = [], [], ""

    def done(self):
        """The observation is over: close the press's slice of the recorder."""
        self.t_end = time.time()
        if self.pid is not None and rift_pid() == self.pid:
            mark(f"{self.seq}-after")


# Calibration (`--via-cli`): every scenario run with `rift execute` doing what
# the key would have done, so the effect checks and the undo steps can be
# proved on a guest where keytool may not post. It measures the actions, not
# the keyboard path, and is never a baseline.
VIA_CLI = {"on": False, "values": {}}


def cli_equivalent(rid: str, values: dict):
    v = values
    wid = lambda n: json.dumps({"pid": v.get("PID"), "idx": v.get(f"IDX_{n}")})
    table = {
        "move_focus.left": ["window", "focus", "left"], "move_focus.right": ["window", "focus", "right"],
        "move_focus.up": ["window", "focus", "up"], "move_focus.down": ["window", "focus", "down"],
        "focus_display.left": ["display", "focus", "--direction", "left"],
        "focus_display.right": ["display", "focus", "--direction", "right"],
        "focus_display.up": ["display", "focus", "--direction", "up"],
        "move_node.left": ["layout", "move-node", "left"], "move_node.right": ["layout", "move-node", "right"],
        "move_node.up": ["layout", "move-node", "up"], "move_node.down": ["layout", "move-node", "down"],
        "toggle_fullscreen_within_gaps": ["window", "toggle-fullscreen-within-gaps"],
        "toggle_fullscreen": ["window", "toggle-fullscreen"],
        "switch_space.left": ["space", "switch", "left"], "switch_space.right": ["space", "switch", "right"],
        "create_space": ["space", "create"], "destroy_space": ["space", "destroy"],
        "next_window": ["layout", "next-window"], "prev_window": ["layout", "prev-window"],
        "toggle_workspace_layout": ["workspace", "toggle-layout", "bsp", "stack"],
        "set_workspace_layout.bsp": ["workspace", "set-layout", "bsp"],
        "set_workspace_layout.stack": ["workspace", "set-layout", "stack"],
        "toggle_stack": ["layout", "toggle-stack"], "toggle_orientation": ["layout", "toggle-orientation"],
        "rotate": ["layout", "rotate", "270"], "mirror.y": ["layout", "mirror", "y"],
        "mirror.x": ["layout", "mirror", "x"], "balance": ["layout", "balance"],
        "resize_window_grow": ["window", "resize-grow", "--orientation", "vertical"],
        "resize_window_shrink": ["window", "resize-shrink", "--orientation", "vertical"],
        "toggle_space_activated": ["space", "toggle-activated"],
        "toggle_focus_floating": ["layout", "toggle-focus-float"],
        "show_mission_control_all": ["mission-control", "show-all"],
        "show_mission_control_current": ["mission-control", "show-current"],
        "dismiss_mission_control": ["mission-control", "dismiss"],
        "ascend": ["layout", "ascend"], "descend": ["layout", "descend"],
        "join_window.down": ["layout", "join-window", "down"],
        "join_window.right": ["layout", "join-window", "right"],
        "unjoin_windows": ["layout", "unjoin"],
        "consume_or_expel_window": ["layout", "consume-or-expel-window", "right"],
        "toggle_window_floating.bare": ["window", "toggle-float"],
        "resize_window_by": ["window", "resize-by", "80"],
        "move_mouse_to_display": ["display", "move-mouse-to-index", str(v.get("OTHER_DISPLAY_INDEX", 1))],
        "reload_config": ["config", "reload"], "promote_to_master": ["layout", "promote-to-master"],
        "close_window.by_id": ["window", "close", "--window-id", str(v.get("WSID_CLOSE"))],
        "restore_departure_layout": ["space", "restore-departure"],
        "swap_windows": ["layout", "swap-windows", wid(1), wid(2)],
        "focus_window": ["window", "focus", "--window-id", wid(3)],
        "swap_master_stack": ["layout", "swap-master-stack"], "close_window.focused": ["window", "close"],
        "move_window_to_display": ["display", "move-window", "--direction", "left"],
        "move_window_to_display.by_id": ["display", "move-window", "--index", str(v.get("OTHER_DISPLAY_INDEX", 1)),
                                         "--window-id", str(v.get("IDX_3"))],
        "center_selection": ["layout", "center-selection"], "snap_strip": ["layout", "snap-strip"],
        "scroll_strip": ["layout", "scroll-strip", "0.5"],
        "adjust_master_ratio": ["layout", "adjust-master-ratio", "0.1"],
        "adjust_master_count": ["layout", "adjust-master-count", "1"],
        "debug": ["debug"], "serialize": ["serialize"], "show_timing": ["show-timing"],
        "save_layout": ["save-layout", f"{RUN}/save.ron"],
        "restore_layout": ["load-layout", f"{RUN}/save.ron", "--scope", "workspace"],
        "dump_trace": ["trace", "dump", f"{RUN}/hotkey-dump.trace"],
        "record_trace.start": ["trace", "start", f"{RUN}/hotkey-record.trace"],
        "record_trace.stop": ["trace", "stop"],
        "create_workspace": ["workspace", "create"], "next_workspace": ["workspace", "next"],
        "prev_workspace": ["workspace", "prev"], "switch_to_workspace.1": ["workspace", "switch", "1"],
        "switch_to_workspace.0": ["workspace", "switch", "0"], "switch_to_last_workspace": ["workspace", "last"],
        "move_window_to_workspace.next": ["workspace", "move-window", "1"],
        "move_window_to_workspace.table": ["workspace", "move-window", "1", "--follow"],
        "destroy_workspace": ["workspace", "destroy"], "next_workspace.skip_empty": ["workspace", "next", "true"],
        "prev_workspace.no_skip": ["workspace", "prev", "false"], "save_and_exit": ["save-and-exit"],
    }
    for n in range(1, 6):
        table[f"switch_to_space.{n}"] = ["space", "switch-to", str(n)]
        table[f"move_window_to_space.{n}"] = ["space", "move-window", str(n)]
        table[f"move_window_to_space.follow.{n}"] = ["space", "move-window", str(n), "--follow"]
    return table.get(rid)


def pointer_to(x: int, y: int) -> None:
    """Park the pointer. mtool, not keytool: it has its own grant, and moving
    the pointer is not what this harness measures."""
    run([f"{BIN}/mtool", "move", str(x), str(y)])


def keytool(*args, timeout=30):
    rc, out, err = run([KEYTOOL] + [str(a) for a in args], timeout=timeout)
    if rc != 0:
        raise Unmeasurable(f"keytool {' '.join(map(str, args))} failed: {err or out}")
    return out


def press_spec(rid: str, spec: str, kind="press", **kw) -> Press:
    """Press a chord for real and note when, for slicing the recorder."""
    code, mods, _, _ = parse_spec(spec)
    p = Press(rid, spec, kind)
    p.pid = rift_pid()
    mark(f"{p.seq}-before")
    p.t0 = time.time()
    if VIA_CLI["on"]:
        args = cli_equivalent(rid, VIA_CLI["values"]) if kind == "press" else None
        if args is None:
            p.kind = "cli-none"
            p.output = "no rift execute equivalent"
        else:
            p.kind = "cli"
            ok, out = execute(*args)
            p.output = out[:200]
        p.t1 = time.time()
        return p
    if kind == "press":
        p.output = keytool("press", code, mods)
    elif kind == "repeat":
        p.output = keytool("repeat", code, mods, kw.get("count", 15), kw.get("interval", 35),
                           "flag" if kw.get("flag", True) else "noflag")
    elif kind == "burst":
        p.output = keytool("burst", code, mods, kw.get("count", 10), kw.get("gap_us", 40000))
    p.t1 = time.time()
    return p


# ---------------------------------------------------------------- recorder

TAP_TYPES = {10: "KeyDown", 11: "KeyUp", 12: "FlagsChanged", 1: "LeftMouseDown", 2: "LeftMouseUp",
             6: "LeftMouseDragged", 3: "RightMouseDown", 4: "RightMouseUp", 7: "RightMouseDragged",
             5: "MouseMoved"}


def tap_type(raw) -> str:
    """The tap act names its event type with CGEventType's Debug, which is
    `CGEventType(10)` today; read either that or a plain name."""
    if isinstance(raw, str):
        m = re.match(r"CGEventType\((\d+)\)", raw)
        if m:
            return TAP_TYPES.get(int(m.group(1)), raw)
        return raw
    return str(raw)


MARKS = f"{RUN}/mark"


def mark(tag: str) -> str:
    """Put a line in rift's flight recorder that nothing else could have put
    there: `save-layout` to a path of this run's own. The reactor writes the
    command's `Ev` line before the CLI hears back, so a mark sent before a
    press precedes everything the press causes, and one sent after the
    observation follows it, whatever the two clocks say."""
    os.makedirs(MARKS, exist_ok=True)
    path = f"{MARKS}/{tag}.ron"
    execute("save-layout", path)
    return path


class Recorder:
    """Slices the flight recorder into what each press caused.

    Each press is bracketed by two marks (see `mark`), and owns the ring's
    lines between them, in the ring's own order: no clock is compared, which
    matters because the ring's `ms` and the wall clock were found to disagree
    by more than a press's length when tied together through a dump's
    `Flight` line (the dump of a full 32 MB ring takes seconds). A press
    whose marks are missing -- a recording diverted the ring's lines, or rift
    restarted -- falls back to the wall clock, anchored on the moment the
    dump was asked for. Between the marks only the press and read-only
    queries happen (queries are not recorded); rift's own autosave heartbeat
    is dropped by its path.
    """

    def __init__(self):
        self.dumps = 0

    def collect(self, presses, tag="dump"):
        if not presses:
            return
        pid_now = rift_pid()
        os.makedirs(RUN, exist_ok=True)
        self.dumps += 1
        path = f"{RUN}/{tag}-{self.dumps}.trace"
        before = time.time()
        ok, msg = execute("trace", "dump", path, timeout=90)
        lines = []
        try:
            with open(path, errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            pass
        if not ok or not lines or not lines[0].startswith("Flight "):
            for p in presses:
                p.collected = True
                p.acts, p.cmds, p.note = [], [], f"no flight-recorder dump ({msg[:120]})"
            return
        try:
            dumped_at = json.loads(lines[0][7:])["dumped_at_ms"]
        except (ValueError, KeyError):
            dumped_at = None
        offset = before * 1000 - (dumped_at or 0)
        first_ms = min(p.t0 for p in presses) * 1000 - offset - 30000
        # (index, ms, kind, payload) for every Act line and Command event
        # recent enough to matter, and where each mark landed.
        entries, marks = [], {}
        ms_re = re.compile(r'"ms":(\d+)')
        for i, line in enumerate(lines[1:]):
            if line.startswith("Act "):
                m = ms_re.search(line, 0, 40)
                if not m or int(m.group(1)) < first_ms:
                    continue
                try:
                    a = json.loads(line[4:])
                except ValueError:
                    continue
                entries.append((i, a.get("ms", 0), "act", a))
            elif line.startswith("Ev "):
                head = line[3:40]
                sp = head.find(" ")
                if sp < 0:
                    continue
                try:
                    ms = int(head[:sp])
                except ValueError:
                    continue
                if ms < first_ms or '"Command"' not in line[:60]:
                    continue
                try:
                    ev = json.loads(line[3 + sp + 1:])
                except ValueError:
                    continue
                cmd = ev.get("Command")
                sl = cmd.get("save_layout") if isinstance(cmd, dict) else None
                if isinstance(sl, dict) and str(sl.get("path", "")).startswith(MARKS + "/"):
                    marks[os.path.basename(sl["path"])[:-4]] = i
                    continue
                if is_background(cmd, path):
                    continue
                entries.append((i, ms, "cmd", cmd))
        for p in presses:
            p.collected = True
            if p.pid != pid_now:
                p.acts, p.cmds, p.note = [], [], "rift restarted before the dump"
                continue
            lo_i, hi_i = marks.get(f"{p.seq}-before"), marks.get(f"{p.seq}-after")
            # One mark missing (a recording took the ring's lines for a while):
            # the nearest mark of any press stands in for it.
            every = sorted(marks.values())
            if lo_i is not None and hi_i is None:
                hi_i = next((m for m in every if m > lo_i), None)
            elif hi_i is not None and lo_i is None:
                lo_i = next((m for m in reversed(every) if m < hi_i), None)
            if lo_i is not None and hi_i is not None:
                mine = [e for e in entries if lo_i < e[0] < hi_i]
                p.sliced_by = "marks"
            else:
                lo = p.t0 * 1000 - offset - 60
                hi = (p.t_end or p.t1 + 1.5) * 1000 - offset + 60
                mine = [e for e in entries if lo <= e[1] <= hi]
                p.sliced_by = "clock"
            p.acts = [e[3] for e in mine if e[2] == "act"]
            p.cmds = [e[3] for e in mine if e[2] == "cmd"]
            p.note = ""
        try:
            os.remove(path)
        except OSError:
            pass


def is_background(cmd, dump_path) -> bool:
    if isinstance(cmd, dict):
        if "autosave_layout" in cmd and (cmd["autosave_layout"] or {}).get("path", "").endswith("/.rift/layout.ron"):
            return True
        if "dump_trace" in cmd and (cmd["dump_trace"] or {}).get("path", "").startswith(RUN + "/"):
            path = cmd["dump_trace"]["path"]
            return os.path.basename(path).split("-")[0] in ("dump",) + PARTS + SUBPARTS + ("selftest",)
    return False


def variant_of(cmd):
    if isinstance(cmd, str):
        return cmd
    if isinstance(cmd, dict) and len(cmd) == 1:
        return next(iter(cmd))
    return None


def tap_summary(p: Press) -> dict:
    keydowns = [a for a in p.acts if a.get("kind") == "tap" and isinstance(a.get("detail"), list)
                and tap_type(a["detail"][0]) == "KeyDown"]
    consumed = [a for a in keydowns if len(a["detail"]) > 1 and a["detail"][1] is True]
    others = [a for a in p.acts if a.get("kind") == "tap" and a not in keydowns]
    return {
        "keydowns_consumed": len(consumed),
        "keydowns_seen": len(keydowns),
        "other_tap_acts": sorted({f"{tap_type(a['detail'][0])}:{a['detail'][1]}" for a in others
                                  if isinstance(a.get("detail"), list) and len(a["detail"]) > 1}),
        "src": sorted({a.get("src") for a in consumed}),
        "raw_type": sorted({str(a["detail"][0]) for a in consumed}),
    }


# ============================================================ the world

class World:
    """What the harness reads back: rift's record and the window server's."""

    def __init__(self, sink: Keysink):
        self.sink = sink
        self.desktop = None          # the test desktop's space id
        self.display_uuid = None     # the display it is on
        self.tiled_titles = []       # the windows the layout tests use, in tiling order
        self.float_title = None
        self.canonical = None

    def displays(self):
        return query("displays") or []

    def display_of_space(self, sid):
        for d in self.displays():
            if sid in (d.get("space_ids") or []) or sid in (d.get("active_space_ids") or []) \
                    or sid in (d.get("inactive_space_ids") or []):
                return d
        return None

    def all_spaces(self):
        return chaos.all_space_ids(self.displays())

    def my_windows(self, displays=None):
        """title -> rift's record of the window, from every desktop it is on.

        The shown desktops and the test desktop first, and every other one
        only when a test window is missing from those: the guest carries a
        dozen leaked desktops from other harnesses' churn, and asking each
        of them on every poll made a snapshot take most of a second.
        """
        ds = displays if displays is not None else self.displays()
        near = [d.get("space") for d in ds if d.get("space") is not None]
        if self.desktop is not None and self.desktop not in near:
            near.append(self.desktop)
        out = self._windows_on(near)
        want = [t for t in self.sink.titles if t != "hk-unmanaged"]
        if any(t not in out for t in want) and self.desktop is not None:
            # A window on a virtual workspace that is not active is listed
            # under its workspace, never under the desktop.
            for ws in query("workspaces", "--space-id", str(self.desktop)) or []:
                for rec in ws.get("windows") or []:
                    if (rec.get("app_name") or "").lower() == "keysink" and rec.get("title") not in out:
                        rec = dict(rec)
                        rec["space"] = self.desktop
                        rec["workspace"] = ws.get("index")
                        out[rec.get("title")] = rec
        if any(t not in out for t in want):
            rest = [sid for sid in chaos.all_space_ids(ds) if sid not in near]
            out.update(self._windows_on(rest))
        return out

    @staticmethod
    def _windows_on(spaces):
        out = {}
        for sid in spaces:
            for w in query("windows", "--space-id", str(sid)) or []:
                if (w.get("app_name") or "").lower() == "keysink":
                    w = dict(w)
                    w["space"] = sid
                    out[w.get("title")] = w
        return out

    def snap(self) -> dict:
        ds = self.displays()
        wins = self.my_windows(ds)
        lay = query("layout", "--space-id", str(self.desktop)) if self.desktop else None
        wss = query("workspaces", "--space-id", str(self.desktop)) if self.desktop else None
        fr = self.sink.frames()
        rc, cur, _ = run([TAPTOOL, "cursor"])
        try:
            cursor = tuple(int(float(v)) for v in cur.split()[:2])
        except ValueError:
            cursor = None
        st = self.sink.state()
        return {
            "t": time.time(), "displays": ds, "windows": wins,
            "layout": lay if isinstance(lay, dict) and "container_tree" in lay else None,
            "workspaces": wss if isinstance(wss, list) else [],
            "frames": fr["frames"], "order": fr["order"], "cursor": cursor,
            "key": st.get("key") if st.get("active") == "1" else None,
            "sink_windows": [t for t in (st.get("windows") or "").split(",") if t],
        }

    # -- readings off a snapshot

    @staticmethod
    def frame(s, title):
        w = s["windows"].get(title)
        if not w:
            return None
        return s["frames"].get(w.get("window_server_id"))

    @staticmethod
    def rift_frame(s, title):
        w = s["windows"].get(title)
        if not w:
            return None
        f = w.get("frame") or {}
        o, z = f.get("origin", {}), f.get("size", {})
        return (round(o.get("x", 0)), round(o.get("y", 0)), round(z.get("width", 0)), round(z.get("height", 0)))

    @staticmethod
    def shown(s, uuid):
        for d in s["displays"]:
            if d.get("uuid") == uuid:
                return d.get("space")
        return None

    def shape(self, s):
        """The tree with leaves named by title: orientation, nesting and order."""
        lay = s.get("layout")
        if not lay:
            return None
        names = {}
        for t, w in s["windows"].items():
            wid = w.get("id") or {}
            names[(wid.get("pid"), wid.get("idx"))] = t

        def walk(n):
            if not isinstance(n, dict):
                return None
            wid = n.get("window_id")
            if wid:
                return names.get((wid.get("pid"), wid.get("idx")), "other")
            kids = [walk(c) for c in n.get("children") or []]
            kids = [k for k in kids if k is not None]
            if not kids:
                return None
            return [n.get("layout_kind") or n.get("node_type")] + kids
        return walk(lay.get("container_tree"))

    def selected(self, s):
        """The selected node, as the window it holds or the kind of container
        it is with the windows under it -- never the node id, which renumbers."""
        lay = s.get("layout")
        if not lay:
            return None
        names = {}
        for t, rec in s["windows"].items():
            wid = rec.get("id") or {}
            names[(wid.get("pid"), wid.get("idx"))] = t
        found = []

        def under(n):
            wid = n.get("window_id")
            out = [names.get((wid.get("pid"), wid.get("idx")), "other")] if wid else []
            for c in n.get("children") or []:
                out += under(c)
            return out

        def walk(n):
            if not isinstance(n, dict):
                return
            if n.get("is_selected"):
                if n.get("window_id"):
                    found.append(under(n)[0])
                else:
                    found.append(f"{n.get('layout_kind') or n.get('node_type')}{under(n)}")
            for c in n.get("children") or []:
                walk(c)
        walk(lay.get("container_tree"))
        return found[-1] if found else None

    @staticmethod
    def active_workspace(s):
        for w in s["workspaces"]:
            if w.get("is_active"):
                return w.get("index")
        return None

    @staticmethod
    def mode(s):
        lay = s.get("layout")
        return lay.get("mode") if lay else None


def center(f):
    return (f[0] + f[2] / 2.0, f[1] + f[3] / 2.0)


def lies(direction, src, dst) -> bool:
    """Whether dst is a neighbour of src in that direction: its centre past
    src's on that axis, and the two overlapping on the other. Without the
    overlap a full-height window on the left read as having the bottom-right
    one "below" it, and the focus test then pressed Down where nothing was."""
    (sx, sy), (dx, dy) = center(src), center(dst)
    overlap_x = min(src[0] + src[2], dst[0] + dst[2]) - max(src[0], dst[0]) > 20
    overlap_y = min(src[1] + src[3], dst[1] + dst[3]) - max(src[1], dst[1]) > 20
    return {"left": dx < sx - 20 and overlap_y, "right": dx > sx + 20 and overlap_y,
            "up": dy < sy - 20 and overlap_x, "down": dy > sy + 20 and overlap_x}[direction]


def on_display(f, d) -> bool:
    fr = d.get("frame") or {}
    o, z = fr.get("origin", {}), fr.get("size", {})
    cx, cy = center(f)
    return o.get("x", 0) <= cx <= o.get("x", 0) + z.get("width", 0) and \
        o.get("y", 0) - 40 <= cy <= o.get("y", 0) + z.get("height", 0)


def display_frame(d):
    fr = d.get("frame") or {}
    o, z = fr.get("origin", {}), fr.get("size", {})
    return (round(o.get("x", 0)), round(o.get("y", 0)), round(z.get("width", 0)), round(z.get("height", 0)))


# ============================================================ the session

class Session:
    """One part's run: set up, press, observe, undo, put everything back."""

    def __init__(self, part: str, args):
        self.part = part
        self.args = args
        self.guard = ConfigGuard()
        self.sink = Keysink(["hk-1", "hk-2", "hk-3", "hk-float"])
        self.world = World(self.sink)
        self.rec = Recorder()
        self.presses = []          # Press objects awaiting the recorder
        self.results = []          # result dicts, joined to presses at the end
        self.invariants = []
        self.env = {}
        self.notes = []
        self.found = {}            # what was shown on each display at the start
        self.created_desktop = None
        self.competitors = []
        self.have = {}             # (rift key name, modifier bits) -> command, from config get
        self.values = {}

    # -------------------------------------------------- setup and teardown

    def setup(self):
        say(f"hotkeys-input: part {self.part}; {rift_version()}")
        if not rift_pid():
            raise Unmeasurable("rift is not running in the guest")
        for tool in (KEYTOOL, TAPTOOL, KEYSINK):
            if not os.path.exists(tool):
                raise Unmeasurable(f"{tool} is missing; run harness/hotkeys-input/build-helpers.sh")
        note = self.guard.recover_crashed_run()
        if note:
            self.notes.append(note)
            say(f"  {note}")
        shutil.rmtree(RUN, ignore_errors=True)
        os.makedirs(RUN, exist_ok=True)
        self.env["version"] = rift_version()
        self.env["rift_pid"] = rift_pid()
        # TCC judges each helper binary on its own, whatever launched it. A
        # post it does not allow is dropped without a word -- every action
        # would read as "not delivered" -- and the first attempt puts a
        # permission dialog on the guest's screen. So ask first, and post
        # nothing at all unless it is allowed.
        rc, kt, _ = run([KEYTOOL, "access"])
        rc, tt, _ = run([TAPTOOL, "access"])
        self.env["tcc"] = {"keytool": kt, "taptool": tt}
        self.can_post = "post=1" in kt
        self.can_tap = "listen=1" in tt or "ax=1" in tt
        if not self.can_post and not VIA_CLI["on"]:
            raise Unmeasurable(
                "keytool may not post events in the guest (TCC: " + kt + "); every press would be dropped "
                "unseen. Grant ~/rift-harness/bin/keytool and ~/rift-harness/bin/taptool Accessibility in "
                "the guest, keyed on the path as dtool's and mtool's grants are (README, 'The helpers'), "
                "or run with --via-cli to calibrate the effect checks without the keyboard")
        rc, flags, _ = run([TAPTOOL, "flags"])
        self.env["flags_found"] = flags
        # A modifier latched by someone's earlier synthetic events would turn
        # every pointer event in the guest into a chord; clear it, and say so.
        if self.can_post:
            keytool("clear")
        rc, flags, _ = run([TAPTOOL, "flags"])
        self.env["flags_after_clear"] = flags
        rc, secure, _ = run([TAPTOOL, "secure"])
        self.env["secure_input"] = secure
        if "secure=1" in secure:
            raise Unmeasurable(f"secure event input is on ({secure}); no tap sees keys while it is")
        self.env["taps_before"] = self.taps()
        rc, sa, _ = run([f"{BIN}/rift", "sa", "status"])
        self.env["sa_status"] = sa.splitlines()[0] if sa else ""
        self.env["sa_loaded"] = "loaded and healthy" in sa
        ds = self.world.displays()
        if not ds:
            raise Unmeasurable("rift reports no displays")
        self.record_screens(ds)
        self.found = {d["uuid"]: d.get("space") for d in ds}
        self.env["shown_at_start"] = self.found
        main = next((d for d in ds if int(d.get("screen_id", 0)) == 1), ds[0])
        self.world.display_uuid = main["uuid"]
        self.env["main_display"] = {"uuid": main["uuid"], "frame": display_frame(main),
                                    "space_ids": main.get("space_ids")}
        self.pick_desktop(main)

        # The fixture goes in twice: once so the windows tile on arrival, and
        # again with their ids, which only exist once rift has found them.
        self.guard.backup()
        self.env["guest_config_sha256"] = self.guard.original_sha
        original = self.guard.original.decode()
        placeholder = {"PID": 1, "IDX_1": 1, "IDX_2": 2, "IDX_3": 3, "WSID_CLOSE": 1,
                       "OTHER_DISPLAY_INDEX": 1}
        self.previews_off = overview_has_previews()
        self.env["overview_previews_off"] = self.previews_off
        self.have = self.guard.install(build_fixture(original, placeholder, self.previews_off),
                                       self.expected_specs(), prev=self.guard.running_before)
        # New windows open on the desktop of the display that has focus; put
        # the pointer, and with it rift's notion of the active display, on
        # the test display first.
        fr = display_frame(main)
        pointer_to(int(fr[0] + fr[2] / 2), int(fr[1] + fr[3] / 2))
        self.sink.start()
        self.world.tiled_titles = ["hk-1", "hk-2", "hk-3"]
        self.world.float_title = "hk-float"
        wins = wait_for(lambda: (lambda w: w if all(t in w for t in self.sink.titles) else None)(
            self.world.my_windows()), 15, 0.4)
        if not wins:
            raise Unmeasurable("rift never listed all of keysink's windows")
        self.values = self.dynamic_values(wins)
        VIA_CLI["values"] = self.values
        fixture = build_fixture(original, self.values, self.previews_off)
        pid = self.values["PID"]

        def has_ids(have):
            return any(isinstance(c, dict) and "focus_window" in c and
                       str(pid) in json.dumps(c) for c in have.values())
        self.have = self.guard.install(fixture, self.expected_specs(), prev=self.guard.last, check=has_ids)
        self.env["fixture_sha256"] = sha256(fixture.encode())
        with open(f"{WORK}/fixture-{self.part}.toml", "w") as fh:
            fh.write(fixture)
        self.rebuild()
        self.world.canonical = self.world.shape(self.world.snap())
        self.env["canonical_shape"] = self.world.canonical
        say(f"  test desktop {self.world.desktop} on {self.world.display_uuid[:8]}; "
            f"canonical tree {json.dumps(self.world.canonical)}")

    def record_screens(self, ds):
        """The display set and the Dock, which other harnesses legitimately
        change between runs: the full bounds of every display from the window
        server, the visible frame rift lays out in, and the Dock's side and
        auto-hide. Full bounds that differ make two recordings incomparable;
        a different visible frame or Dock is reported, since every geometric
        expectation here is computed from the frame of the moment."""
        rc, out, _ = run([DTOOL, "list"])
        full = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) > 1 and "x" in parts[1] and "@" in parts[1]:
                size, origin = parts[1].split("@", 1)
                try:
                    full.append([int(float(v)) for v in size.split("x", 1)] +
                                [int(float(v)) for v in origin.split(",", 1)])
                except ValueError:
                    pass
        self.env["display_sizes"] = sorted([f[:2] for f in full]) or \
            sorted([list(display_frame(d)[2:]) for d in ds])
        self.env["display_bounds"] = sorted(full)
        self.env["visible_frames"] = sorted([list(display_frame(d)) for d in ds])
        self.env["dtool_list"] = out.splitlines()
        dock = {}
        for key in ("orientation", "autohide", "tilesize"):
            rc, val, _ = run(["/usr/bin/defaults", "read", "com.apple.dock", key])
            dock[key] = val if rc == 0 else None
        rc, val, _ = run(["/usr/bin/defaults", "read", "NSGlobalDomain", "_HIHideMenuBar"])
        dock["menu_bar_autohide"] = val if rc == 0 else None
        self.env["dock"] = dock

    def expected_specs(self) -> dict:
        out = {}
        for b in BINDINGS:
            _, _, name, bits = parse_spec(b[1])
            # A generic family is reported with both of its side bits set.
            gen = 0
            for tok in [t.strip().lower() for t in b[1].split("+")[:-1]]:
                for m in COMBOS.get(tok, [MODS.get(tok, tok)]):
                    fam = m[1:] if m[:1] in "lr" and m[1:] in FAMILY_BITS else m
                    left, right = FAMILY_BITS[fam]
                    if m.startswith("l") and m[1:] in FAMILY_BITS:
                        gen |= left
                    elif m.startswith("r") and m[1:] in FAMILY_BITS:
                        gen |= right
                    else:
                        gen |= left | right
            out[b[1]] = (name, gen)
        return out

    def dynamic_values(self, wins) -> dict:
        def wid(t):
            return wins[t].get("id") or {}
        # DisplaySelector::Index counts displays in physical order -- left to
        # right, then top to bottom -- not in `query displays`' order.
        ds = sorted(self.world.displays(), key=lambda d: (display_frame(d)[0], display_frame(d)[1]))
        other = next((i for i, d in enumerate(ds) if d.get("uuid") != self.world.display_uuid), 0)
        return {"PID": wid("hk-1").get("pid"), "IDX_1": wid("hk-1").get("idx"),
                "IDX_2": wid("hk-2").get("idx"), "IDX_3": wid("hk-3").get("idx"),
                "WSID_CLOSE": wins["hk-2"].get("window_server_id"),
                "OTHER_DISPLAY_INDEX": other}

    def pick_desktop(self, main):
        """The shown desktop of the main display, unless something else is
        tiled there; then another of its desktops, or one made for the run."""
        shown = main.get("space")
        if shown is None:
            raise Unmeasurable("the main display shows no desktop rift manages (native fullscreen?)")

        def foreign_tiled(sid):
            return [w for w in (query("windows", "--space-id", str(sid)) or [])
                    if (w.get("app_name") or "").lower() != "keysink" and w.get("is_tiled")]
        if not foreign_tiled(shown):
            self.world.desktop = shown
            return
        order = self.space_order()
        for sid in main.get("space_ids") or []:
            if sid != shown and not foreign_tiled(sid) and sid in order:
                ok, _ = execute("space", "switch-to", str(order.index(sid) + 1))
                if wait_for(lambda: self.world.display_of_space(sid) and
                            self.world.display_of_space(sid).get("space") == sid, 5):
                    self.world.desktop = sid
                    self.notes.append(f"desktop {shown} had other windows tiled; used {sid}")
                    return
        ok, msg = execute("space", "create")
        now = next((d for d in self.world.displays() if d.get("uuid") == main["uuid"]), {})
        newest = [x for x in now.get("space_ids") or [] if x not in (main.get("space_ids") or [])]
        if ok and newest:
            self.created_desktop = newest[0]
            self.world.desktop = newest[0]
            self.notes.append(f"made desktop {newest[0]} for the run")
            return
        raise Unmeasurable(f"no desktop free of other tiled windows on the main display ({msg[:100]})")

    def space_order(self):
        """Every desktop in `space switch-to`'s global order: the window
        server's, display by display (memory `space-switch-to-is-global-index`)."""
        rc, out, _ = run([DTOOL, "spaces"])
        order = []
        for line in out.splitlines():
            for tok in line.split()[1:]:
                try:
                    order.append(int(tok))
                except ValueError:
                    pass
        return order or self.world.all_spaces()

    def taps(self):
        rc, out, _ = run([TAPTOOL, "list"])
        taps = []
        for line in out.splitlines():
            fields = dict(p.split("=", 1) for p in line.split()[1:] if "=" in p)
            taps.append(fields)
        return taps

    def teardown(self) -> dict:
        """Put back what the run moved, after its verdicts. Never raises."""
        steps = {}
        for c in self.competitors:
            try:
                if c.poll() is None:
                    c.terminate()
                    c.wait(3)
            except Exception:
                pass
        run(["/usr/bin/pkill", "-f", f"^{TAPTOOL} hold"])
        steps["competitors_gone"] = not any(t.get("proc") == "taptool" for t in self.taps())
        if getattr(self, "can_post", False):
            try:
                keytool("clear")
            except Exception:
                pass
        if rift_pid() is None:
            # save_and_exit or a crash: rift must be running when this ends.
            self.start_rift()
            steps["rift_restarted_in_teardown"] = True
        try:
            # Workspaces the run made would outlive it; keysink's windows go
            # with the app.
            self.sink.stop()
            wait_for(lambda: not self.world.my_windows(), 8)
        except Exception as exc:
            steps["sink_stop_error"] = repr(exc)
        steps["windows_closed"] = not self.world.my_windows()
        try:
            self.drop_extra_workspaces()
        except Exception as exc:
            steps["workspace_cleanup_error"] = repr(exc)
        if self.created_desktop:
            steps["created_desktop_destroyed"] = self.destroy_desktop(self.created_desktop)
        restore = self.guard.restore()
        steps["config"] = restore
        if getattr(self, "restarted_on_fixture", False):
            # Mission Control reads its config only at startup, so a rift last
            # started on the fixture would keep the overlay enabled.
            self.restart_rift()
            steps["rift_restarted_on_original"] = rift_pid() is not None
            restore["running_ok_after_restart"] = canon(self.guard.running()) == canon(self.guard.running_before)
            if not restore["running_ok_after_restart"]:
                restore["ok"] = False
                restore["detail"] = "the restarted rift is not running the original config"
        try:
            self.put_back_desktops()
        except Exception as exc:
            steps["desktop_restore_error"] = repr(exc)
        now = {d["uuid"]: d.get("space") for d in self.world.displays()}
        steps["shown_as_found"] = all(now.get(u) == s for u, s in self.found.items())
        steps["shown_now"] = now
        steps["rift_running"] = rift_pid() is not None
        rc, flags, _ = run([TAPTOOL, "flags"])
        steps["flags_at_end"] = flags
        self.env["taps_after"] = self.taps()
        return steps

    def drop_extra_workspaces(self):
        sid = self.world.desktop
        for _ in range(4):
            wss = query("workspaces", "--space-id", str(sid)) or []
            if len(wss) <= 1:
                return
            last = len(wss) - 1
            execute("workspace", "switch", str(last))
            time.sleep(0.4)
            execute("workspace", "destroy")
            time.sleep(0.5)
        execute("workspace", "switch", "0")

    def destroy_desktop(self, sid) -> bool:
        d = self.world.display_of_space(sid)
        if not d:
            return True
        if d.get("space") != sid:
            order = self.space_order()
            if sid in order:
                execute("space", "switch-to", str(order.index(sid) + 1))
                wait_for(lambda: (self.world.display_of_space(sid) or {}).get("space") == sid, 4)
        if [w for w in (query("windows", "--space-id", str(sid)) or [])]:
            return False
        execute("space", "destroy")
        return bool(wait_for(lambda: self.world.display_of_space(sid) is None, 6))

    def put_back_desktops(self):
        order = self.space_order()
        for uuid, sid in self.found.items():
            if sid is None:
                continue
            now = {d["uuid"]: d.get("space") for d in self.world.displays()}
            if now.get(uuid) == sid or sid not in order:
                continue
            execute("space", "switch-to", str(order.index(sid) + 1))
            wait_for(lambda: {d["uuid"]: d.get("space") for d in self.world.displays()}.get(uuid) == sid, 4)

    def start_rift(self):
        run(["/bin/launchctl", "kickstart", f"gui/{UID}/rift-harness"], timeout=30)
        wait_for(lambda: query("displays"), 30, 0.5)
        time.sleep(2)

    def restart_rift(self):
        run(["/bin/launchctl", "kickstart", "-k", f"gui/{UID}/rift-harness"], timeout=30)
        time.sleep(1.5)
        wait_for(lambda: rift_pid() and query("displays"), 30, 0.5)
        time.sleep(2)

    # -------------------------------------------------- the layout under test

    def focus(self, title: str) -> bool:
        w = self.world.my_windows().get(title)
        if not w:
            return False
        wid = w.get("id") or {}
        execute("window", "focus", "--window-id", json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")}),
                "--window-server-id", str(w.get("window_server_id")))
        if wait_for(lambda: self.sink.key() == title, 2.0):
            return True
        # rift's focus can land while keysink is not the active app; ask
        # the app itself, which is what a click would do.
        return self.sink.front(title)

    def rebuild(self):
        """Float every test window, then tile them again in a fixed order on a
        bsp desktop: the same tree every time, from nothing."""
        w = self.world
        self.show_test_desktop()
        if w.mode(w.snap()) != "bsp":
            execute("workspace", "set-layout", "bsp")
            time.sleep(0.4)
        for t in w.tiled_titles:
            rec = w.my_windows().get(t)
            if rec and rec.get("is_tiled"):
                self.focus(t)
                execute("window", "toggle-float")
                wait_for(lambda: not (w.my_windows().get(t) or {}).get("is_tiled"), 2)
        for t in w.tiled_titles:
            self.focus(t)
            rec = w.my_windows().get(t) or {}
            if not rec.get("is_tiled"):
                execute("window", "toggle-float")
                wait_for(lambda: (w.my_windows().get(t) or {}).get("is_tiled"), 2)
        f = w.my_windows().get(w.float_title)
        if f and f.get("is_tiled"):
            self.focus(w.float_title)
            execute("window", "toggle-float")
        execute("layout", "balance")
        time.sleep(0.6)

    def show_test_desktop(self):
        w = self.world
        d = w.display_of_space(w.desktop)
        if d and d.get("space") != w.desktop:
            order = self.space_order()
            if w.desktop in order:
                execute("space", "switch-to", str(order.index(w.desktop) + 1))
                wait_for(lambda: (w.display_of_space(w.desktop) or {}).get("space") == w.desktop, 4)
        s = w.snap()
        if w.active_workspace(s) not in (0, None):
            execute("workspace", "switch", "0")
            time.sleep(0.6)

    def ensure(self, focus=None, mode="bsp"):
        """The state every scenario starts from: the test windows on the test
        desktop, the three tiled in the canonical tree, balanced, the float
        floating, and the window named focused. Rebuilt when it is not."""
        w = self.world
        self.show_test_desktop()
        s = w.snap()
        stray = [t for t in w.tiled_titles + [w.float_title]
                 if t in s["windows"] and (s["windows"][t].get("space") != w.desktop or
                                           s["windows"][t].get("workspace") not in (None, 0))]
        for t in stray:
            self.fetch_back(t)
        s = w.snap()
        missing = [t for t in w.tiled_titles if t not in s["windows"]]
        if missing:
            # A window left on another virtual workspace is not listed for the
            # desktop; destroying the extra workspaces folds it back in.
            self.drop_extra_workspaces()
            s = w.snap()
            missing = [t for t in w.tiled_titles if t not in s["windows"]]
        if missing:
            raise Unmeasurable(f"test window(s) gone: {missing}")
        if w.mode(s) != "bsp" or w.shape(s) != w.canonical or \
                not (s["windows"].get(w.float_title) or {}).get("is_floating"):
            self.rebuild()
            got = w.shape(w.snap())
            if w.canonical is not None and got != w.canonical:
                note = f"a rebuild gave {json.dumps(got)}, not the canonical tree"
                if note not in self.notes:
                    self.notes.append(note)
        else:
            execute("layout", "balance")
            time.sleep(0.3)
        if mode != "bsp":
            execute("workspace", "set-layout", mode)
            wait_for(lambda: w.mode(w.snap()) == mode, 2)
        if focus:
            self.focus(focus)
        time.sleep(0.25)

    def fetch_back(self, title):
        """A test window left on another desktop, display or virtual
        workspace comes home."""
        w = self.world
        rec = w.my_windows().get(title)
        if not rec:
            return
        if rec.get("workspace") not in (None, 0):
            idx = (rec.get("id") or {}).get("idx")
            execute("workspace", "move-window", "0", str(idx))
            time.sleep(0.6)
            rec = w.my_windows().get(title) or rec
        d = w.display_of_space(rec["space"])
        home = w.display_of_space(w.desktop)
        if d and home and d.get("uuid") != home.get("uuid"):
            if self.focus(title):
                execute("display", "move-window", "--uuid", home["uuid"])
                time.sleep(0.8)
            rec = w.my_windows().get(title) or rec
        if rec.get("space") != w.desktop:
            order = self.space_order()
            if rec.get("space") in order and w.desktop in order:
                execute("space", "switch-to", str(order.index(rec["space"]) + 1))
                time.sleep(1.0)
                self.focus(title)
                execute("space", "move-window", str(order.index(w.desktop) + 1), "--follow")
                time.sleep(1.2)
        self.show_test_desktop()

    # -------------------------------------------------- one measured press

    def press(self, rid: str, kind="press", **kw) -> Press:
        return press_spec(rid, ACTIONS[rid]["spec"] if rid in ACTIONS else kw.pop("spec"), kind, **kw)

    def step(self, rid, effect=None, expect=True, timeout=2.5, label=None, setup=None, undo=None,
             detail_extra=None, risky=False):
        """Press one binding and judge it.

        `effect(before, after)` returns (happened, description). The harness
        polls until it says happened or the timeout passes; where nothing is
        meant to happen it waits the timeout out and asks once.

        A press that kills rift is a result in its own right: it is recorded
        with rift's panic line, rift is started again on the fixture and the
        run goes on. `risky` reads the recorder first, since the ring dies
        with the process.
        """
        label = label or rid
        if VIA_CLI["on"] and cli_equivalent(rid, VIA_CLI["values"]) is None:
            self.skip(label, rid, "calibration: no rift execute equivalent")
            return {"id": label, "status": "skipped"}, None, None
        if setup:
            setup()
        if risky:
            self.flush()
        pid0 = rift_pid()
        err0 = file_size(RIFT_ERR)
        before = self.world.snap()
        p = self.press(rid)
        happened, detail, after = False, "no check", before
        if effect is not None:
            deadline = time.time() + timeout
            while True:
                time.sleep(0.15 if expect else timeout)
                after = self.world.snap()
                if rift_pid() != pid0:
                    break
                happened, detail = effect(before, after)
                if happened or not expect or time.time() >= deadline:
                    break
        else:
            time.sleep(0.6)
        p.done()
        res = {"id": label, "action": rid, "spec": ACTIONS[rid]["spec"], "ev_expected": ACTIONS[rid]["ev"],
               "effect_expected": expect, "effect_observed": bool(happened), "detail": detail,
               "_press": p}
        if detail_extra:
            res.update(detail_extra)
        self.results.append(res)
        if wait_for(lambda: rift_pid() != pid0, 1.0 if risky else 0.0):
            self.crashed(res, err0)
            return res, before, after
        say(f"  {label:36s} {ACTIONS[rid]['spec']:24s} effect={'yes' if happened else 'no ':3s} "
            f"(expected {'yes' if expect else 'no'}) {detail}")
        if undo:
            try:
                undo(before, after)
            except Unmeasurable:
                raise
            except Exception as exc:
                self.notes.append(f"undo after {label} raised {exc!r}")
        if sum(1 for r in self.results if "_press" in r and not r["_press"].collected) >= 20:
            self.flush()
        return res, before, after

    def crashed(self, res, err_offset):
        """rift died on this press: say how, bring it back, carry on."""
        text = read_from(RIFT_ERR, err_offset)
        panic = [l.strip()[-220:] for l in text.splitlines() if "panicked" in l or "unreachable" in l]
        res["crashed"] = True
        res["panic"] = panic[:3]
        res["effect_observed"] = False
        res["status"] = "unexpected"
        res["detail"] = f"RIFT DIED on this press: {panic[:1] or 'no panic line in rift.err'}"
        say(f"  {res['id']:36s} {res['spec']:24s} RIFT DIED: {panic[:1]}")
        self.invariants.append({"name": f"rift survives {res['id']}", "ok": False, "detail": res["detail"]})
        self.start_rift()
        self.restarted_on_fixture = True
        if not rift_pid():
            raise Unmeasurable(f"rift did not come back after {res['id']} killed it")
        self.env.setdefault("rift_restarts", []).append(res["id"])
        wait_hotkeys_live(self)

    def flush(self, tag=None):
        """Read the recorder for every press not yet read. Done every score or
        so of presses, so a busy ring cannot wrap past the early ones, and
        before anything that restarts rift, whose ring dies with it."""
        pending = [p for p in self.presses if not p.collected and p.t_end is not None]
        pending += [r["_press"] for r in self.results if "_press" in r and not r["_press"].collected
                    and r["_press"].t_end is not None and r["_press"] not in pending]
        if pending:
            self.rec.collect(pending, tag=tag or self.part)

    def skip(self, label, rid, why):
        self.results.append({"id": label, "action": rid, "spec": ACTIONS[rid]["spec"],
                             "status": "skipped", "why": why})
        say(f"  {label:36s} skipped: {why}")

    def finish(self):
        """Join each press to what the recorder saw and give every result its
        verdict."""
        for p in self.presses + [r["_press"] for r in self.results if "_press" in r]:
            if p.t_end is None:
                p.t_end = p.t1 + 1.0 if p.t1 else time.time()
        self.flush()
        for r in self.results:
            p = r.pop("_press", None)
            if r.get("status") == "skipped":
                r.pop("_extra_acts", None)
                r.pop("_extra_cmds", None)
                continue
            if p is None:
                continue
            p.acts = list(getattr(p, "acts", [])) + r.pop("_extra_acts", [])
            if "_extra_cmds" in r:
                # Read back from a recording: the file is the authority for
                # what this press commanded, and the ring's stretch around
                # it holds the press that started the recording too.
                p.cmds = r.pop("_extra_cmds")
            else:
                p.cmds = list(getattr(p, "cmds", []))
            tap = tap_summary(p)
            r["tap"] = tap
            r["tap_keydowns_consumed"] = tap["keydowns_consumed"]
            commands = p.cmds
            r["commands_seen"] = [variant_of(c) for c in commands]
            want = r.get("ev_expected")
            match = [c for c in commands if variant_of(c) == want] if want else []
            r["command"] = match[0] if match else (commands[0] if commands and want else None)
            if getattr(p, "note", ""):
                r["recorder_note"] = p.note
            if p.kind.startswith("cli"):
                r["via"] = p.kind
                r["delivered"] = bool(match) if want else (p.kind == "cli")
            elif r.get("passthrough"):
                # judged by its own scenario: delivered means rift took it
                r["delivered"] = tap["keydowns_consumed"] > 0 or bool(commands)
            else:
                r["delivered"] = tap["keydowns_consumed"] > 0 and (bool(match) if want else True)
            if getattr(p, "note", "") and not p.acts:
                # rift restarted, or the dump failed, before this press was
                # read: what it delivered is not known, which is not "no".
                r["delivered"] = None
            if "status" not in r:
                ok = r["delivered"] and r.get("effect_observed") == r.get("effect_expected")
                if r.get("passthrough"):
                    ok = (not r["delivered"]) and r.get("app_received") is True
                if "expect_delivered" in r:
                    ok = (r["delivered"] == r["expect_delivered"]) and \
                        (r.get("effect_observed") == r.get("effect_expected") if r.get("effect_expected")
                         is not None else True)
                r["status"] = "pass" if ok else "unexpected"

    def document(self, teardown) -> dict:
        inv = list(self.invariants)
        cfg = teardown.get("config") or {}
        inv.append({"name": "config restored", "ok": bool(cfg.get("ok")), "detail": cfg.get("detail")})
        inv.append({"name": "rift running", "ok": bool(teardown.get("rift_running")), "detail": ""})
        inv.append({"name": "competitor taps gone", "ok": bool(teardown.get("competitors_gone")),
                    "detail": ""})
        inv.append({"name": "test windows closed", "ok": bool(teardown.get("windows_closed")), "detail": ""})
        inv.append({"name": "shown desktops as found", "ok": bool(teardown.get("shown_as_found")),
                    "detail": f"found {self.found}, now {teardown.get('shown_now')}"})
        return {
            "harness": "hotkeys-input", "part": self.part, "version": self.env.get("version"),
            "via_cli": VIA_CLI["on"],
            "recorded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "env": {k: v for k, v in self.env.items() if k not in ("guest_config_sha256",)},
            "fixture": {"guest_config_sha256": self.env.get("guest_config_sha256"),
                        "fixture_sha256": self.env.get("fixture_sha256"), "bindings": len(BINDINGS)},
            "results": self.results, "invariants": inv, "teardown": teardown, "notes": self.notes,
        }

    # -------------------------------------------------- helpers for checks

    def log_offsets(self):
        return {"err": file_size(RIFT_ERR), "out": file_size(RIFT_OUT)}

    def log_since(self, offs):
        return read_from(RIFT_ERR, offs["err"]), read_from(RIFT_OUT, offs["out"])

    def exec_count(self, tag):
        return count_lines(EXEC_LOG, tag)

    def start_competitor(self, seconds, loc, place, mode, swallow=None, tag="c"):
        log = f"{RUN}/competitor-{tag}.log"
        ready = f"{RUN}/competitor-{tag}.ready"
        for p in (log, ready):
            try:
                os.remove(p)
            except OSError:
                pass
        args = [TAPTOOL, "hold", str(seconds), loc, place, mode]
        if mode == "swallow":
            args.append(swallow)
        args += [log, ready]
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        self.competitors.append(proc)
        if not wait_for(lambda: os.path.exists(ready), 4):
            try:
                proc.terminate()
            except Exception:
                pass
            text = read_from(log, 0)
            return None, log, f"competitor never became ready: {text.strip()[:200]}"
        return proc, log, ""

    @staticmethod
    def stop_competitor(proc):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                proc.kill()


# ============================================================ part: actions

def part_layout(s: Session):
    """The layout actions: focus, the tree, floating and fullscreen, layout
    modes and their own operations, and virtual workspaces."""
    w = s.world
    W1, W2, W3 = w.tiled_titles
    FL = w.float_title

    def neighbours(snap, direction):
        """(source, target) pairs: a tiled test window with another in that direction."""
        pairs = []
        for a in w.tiled_titles:
            fa = w.frame(snap, a)
            if not fa:
                continue
            for b in w.tiled_titles:
                fb = w.frame(snap, b)
                if b != a and fb and lies(direction, fa, fb):
                    pairs.append((a, b))
        return pairs

    def focus_moved(direction, src):
        def check(b, a):
            fa, now = w.frame(b, src), a.get("key")
            if now == src or now is None:
                return False, f"key window still {now}"
            ft = w.frame(b, now)
            ok = bool(fa and ft and lies(direction, fa, ft))
            return ok, f"key window {src} -> {now}" + ("" if ok else f" (not {direction} of {src})")
        return check

    def moved(title, direction):
        def check(b, a):
            fb, fa = w.frame(b, title), w.frame(a, title)
            if not fb or not fa:
                return False, f"{title} not on screen"
            ok = lies(direction, fb, fa)
            return ok, f"{title} {fb[:2]} -> {fa[:2]}"
        return check

    def shape_changed(b, a):
        sb, sa = w.shape(b), w.shape(a)
        return sb != sa, f"tree {json.dumps(sa)}"

    def frames_changed(titles):
        def check(b, a):
            changed = [t for t in titles if w.frame(b, t) != w.frame(a, t)]
            return bool(changed), "frames changed: " + (",".join(changed) or "none")
        return check

    def floating_now(title, want=True, centered=False):
        def check(b, a):
            rec = a["windows"].get(title) or {}
            ok = bool(rec.get("is_floating")) == want and bool(rec.get("is_tiled")) != want
            detail = f"{title} floating={rec.get('is_floating')} tiled={rec.get('is_tiled')}"
            if ok and centered:
                f = w.frame(a, title)
                d = w.display_of_space(w.desktop) or {}
                dc, fc = center(display_frame(d)), center(f) if f else (0, 0)
                ok = f is not None and abs(dc[0] - fc[0]) < 60 and abs(dc[1] - fc[1]) < 80
                detail += f" centre {tuple(round(v) for v in fc)} vs display {tuple(round(v) for v in dc)}"
            return ok, detail
        return check

    def fills(title, inset):
        def check(b, a):
            f = w.frame(a, title)
            d = w.display_of_space(w.desktop)
            if not f or not d:
                return False, "no frame"
            vx, vy, vw, vh = display_frame(d)
            want = (vx + inset, vy + inset, vw - 2 * inset, vh - 2 * inset)
            ok = all(abs(x - y) <= 3 for x, y in zip(f, want))
            return ok, f"{title} {f} vs {want}"
        return check

    # ---------------------------------------------------------- focus
    s.ensure()
    base = w.snap()
    for direction, rid in (("left", "move_focus.left"), ("right", "move_focus.right"),
                           ("down", "move_focus.down"), ("up", "move_focus.up")):
        pairs = neighbours(base, direction)
        if not pairs:
            s.skip(rid, rid, f"no tiled window has a neighbour {direction} in the canonical tree")
            continue
        src = pairs[0][0]
        s.ensure(focus=src)
        s.step(rid, focus_moved(direction, src))

    # ascend and descend, read off the node `query layout` marks selected
    def selection_moved(b, a):
        return w.selected(a) != w.selected(b), f"selected {w.selected(b)} -> {w.selected(a)}"
    for mode in ("bsp", "traditional"):
        s.ensure(focus=W2, mode=mode)
        s.step("ascend", selection_moved, label=f"ascend:{mode}")
        s.step("descend", selection_moved, label=f"descend:{mode}")
    execute("workspace", "set-layout", "bsp")

    # ---------------------------------------------------------- tree edits
    s.ensure(focus=W2)
    s.step("toggle_orientation", shape_changed,
           undo=lambda b, a: execute("layout", "toggle-orientation"))
    for direction, rid in (("left", "move_node.left"), ("right", "move_node.right"),
                           ("down", "move_node.down"), ("up", "move_node.up")):
        s.ensure()
        pairs = neighbours(w.snap(), direction)
        if not pairs:
            s.skip(rid, rid, f"no tiled window has a neighbour {direction}")
            continue
        src = pairs[0][0]
        s.ensure(focus=src)
        s.step(rid, moved(src, direction))
    s.ensure()

    def swapped(b, a):
        f1b, f2b, f1a, f2a = w.frame(b, W1), w.frame(b, W2), w.frame(a, W1), w.frame(a, W2)
        ok = bool(f1b and f2b and f1a and f2a) and center(f1a) == center(f2b) and center(f2a) == center(f1b)
        near = bool(f1b and f2b and f1a and f2a) and \
            abs(center(f1a)[0] - center(f2b)[0]) < 15 and abs(center(f2a)[0] - center(f1b)[0]) < 15
        return ok or near, f"{W1} {f1b} -> {f1a}, {W2} {f2b} -> {f2a}"
    s.step("swap_windows", swapped)

    # resizes, in the vertical split
    s.ensure()
    pairs = neighbours(w.snap(), "down")
    vsrc = pairs[0][0] if pairs else W2
    s.ensure(focus=vsrc)
    s.step("resize_window_grow", lambda b, a: (
        (w.frame(a, vsrc) or (0, 0, 0, 0))[3] > (w.frame(b, vsrc) or (0, 0, 0, 0))[3] + 5,
        f"{vsrc} height {(w.frame(b, vsrc) or [0] * 4)[3]} -> {(w.frame(a, vsrc) or [0] * 4)[3]}"),
        undo=lambda b, a: execute("layout", "balance"))
    s.ensure(focus=vsrc)
    s.step("resize_window_shrink", lambda b, a: (
        (w.frame(a, vsrc) or (0, 0, 0, 0))[3] < (w.frame(b, vsrc) or (0, 0, 0, 0))[3] - 5,
        f"{vsrc} height {(w.frame(b, vsrc) or [0] * 4)[3]} -> {(w.frame(a, vsrc) or [0] * 4)[3]}"),
        undo=lambda b, a: execute("layout", "balance"))
    s.ensure(focus=W1)
    s.step("resize_window_by", frames_changed([W1]), undo=lambda b, a: execute("layout", "balance"))

    def skew():
        s.focus(W1)
        execute("window", "resize-grow")
        execute("window", "resize-grow")
        time.sleep(0.5)
    s.ensure(focus=W1)
    s.step("balance", lambda b, a: (
        abs((w.frame(a, W1) or [0] * 4)[2] - (w.frame(a, W2) or [0] * 4)[2]) <= 12 and
        abs((w.frame(b, W1) or [0] * 4)[2] - (w.frame(b, W2) or [0] * 4)[2]) > 12,
        f"widths {W1}/{W2} {(w.frame(b, W1) or [0] * 4)[2]}/{(w.frame(b, W2) or [0] * 4)[2]} -> "
        f"{(w.frame(a, W1) or [0] * 4)[2]}/{(w.frame(a, W2) or [0] * 4)[2]}"), setup=skew)

    s.ensure()
    s.step("rotate", frames_changed(w.tiled_titles),
           undo=lambda b, a: execute("layout", "rotate", "90"))
    def mirrored(axis):
        def check(b, a):
            d = display_frame(w.display_of_space(w.desktop) or {})
            mid = d[0] + d[2] / 2.0 if axis == "y" else d[1] + d[3] / 2.0
            k = 0 if axis == "y" else 1
            off = []
            for t in w.tiled_titles:
                fb, fa = w.frame(b, t), w.frame(a, t)
                if not fb or not fa:
                    return False, f"{t} not on screen"
                off.append(abs((2 * mid - center(fb)[k]) - center(fa)[k]))
            moved_any = any(w.frame(b, t) != w.frame(a, t) for t in w.tiled_titles)
            ok = moved_any and max(off) <= 30
            return ok, f"worst reflection error {round(max(off))} px across the {axis} axis"
        return check
    s.ensure()
    s.step("mirror.y", mirrored("y"), undo=lambda b, a: execute("layout", "mirror", "y"))
    s.ensure()
    s.step("mirror.x", mirrored("x"), undo=lambda b, a: execute("layout", "mirror", "x"))
    # join, unjoin and consume-or-expel. In bsp each of them, aimed at a pair
    # or a leaf with a grandparent, panics rift today: the tree is left with
    # a node that has no metadata and the next snapshot of it hits
    # `unreachable!` (bsp.rs, "BSP layout contains a node without
    # metadata"). The restart part, where rift is restarted anyway, presses
    # those on purpose. Here bsp gets only the cases that stop short of it --
    # a leaf directly under the root -- and traditional, a different
    # implementation, gets the real round trip.
    s.ensure(focus=W1)
    s.step("unjoin_windows", shape_changed, expect=False, timeout=1.0, label="unjoin_windows:bsp_no_grandparent",
           risky=True)
    s.ensure(focus=W1)
    s.step("consume_or_expel_window", shape_changed, expect=False, timeout=1.0,
           label="consume_or_expel_window:bsp_no_grandparent", risky=True)

    def traditional():
        execute("workspace", "set-layout", "traditional")
        wait_for(lambda: w.mode(w.snap()) == "traditional", 2)
        s.focus(W1)
        time.sleep(0.3)
    s.ensure(focus=W1)
    s.step("join_window.right", shape_changed, setup=traditional, label="join_window.right:traditional",
           risky=True)
    s.step("unjoin_windows", shape_changed, label="unjoin_windows:traditional", risky=True)
    s.ensure(focus=W1)
    s.step("consume_or_expel_window", shape_changed, setup=traditional,
           label="consume_or_expel_window:traditional", risky=True,
           undo=lambda b, a: execute("workspace", "set-layout", "bsp"))
    execute("workspace", "set-layout", "bsp")

    # toggle_stack: a no-op in bsp by design, then on a traditional tree's
    # selected container, where it stacks
    s.ensure(focus=W2)
    s.step("toggle_stack", shape_changed, expect=False, timeout=1.0, label="toggle_stack.bsp")

    def stacked(b, a):
        sh = json.dumps(w.shape(a))
        return "_stack" in sh and "_stack" not in json.dumps(w.shape(b)), f"tree {sh}"

    def to_traditional():
        execute("workspace", "set-layout", "traditional")
        time.sleep(0.5)
        s.focus(W2)
        execute("layout", "ascend")
        time.sleep(0.3)
    s.ensure(focus=W2)
    s.step("toggle_stack", stacked, label="toggle_stack.traditional", setup=to_traditional,
           undo=lambda b, a: (execute("layout", "toggle-stack"), execute("workspace", "set-layout", "bsp")))

    # ---------------------------------------------------------- floating, fullscreen
    s.ensure(focus=W2)
    s.step("toggle_window_floating.options", floating_now(W2, True, centered=True),
           label="toggle_window_floating.options:float")
    s.step("toggle_window_floating.options", floating_now(W2, False),
           label="toggle_window_floating.options:tile")
    s.ensure(focus=W2)
    s.step("toggle_window_floating.bare", floating_now(W2, True),
           undo=lambda b, a: execute("window", "toggle-float"))
    s.ensure(focus=W2)
    s.step("toggle_window_floating_with_options", floating_now(W2, True, centered=True),
           undo=lambda b, a: execute("window", "toggle-float"))

    def focus_layer(want_floating):
        def check(b, a):
            k = a.get("key")
            rec = a["windows"].get(k) or {}
            if want_floating:
                # any floating window will do, the test's own or not
                front = next((x for x in (query("windows", "--space-id", str(w.desktop)) or [])
                              if x.get("is_focused")), {})
                ok = bool(front.get("is_floating")) or bool(rec.get("is_floating"))
                return ok, f"focused {front.get('title') or k} floating={front.get('is_floating')}"
            ok = bool(rec.get("is_tiled"))
            return ok, f"focused {k} tiled={rec.get('is_tiled')}"
        return check
    s.ensure(focus=W2)
    s.step("toggle_focus_floating", focus_layer(True), label="toggle_focus_floating:to_float")
    s.step("toggle_focus_floating", focus_layer(False), label="toggle_focus_floating:to_tiled")

    gaps = 5
    s.ensure(focus=W2)
    s.step("toggle_fullscreen", fills(W2, 0), label="toggle_fullscreen:on")
    s.step("toggle_fullscreen", lambda b, a: (not fills(W2, 0)(b, a)[0], f"{W2} {w.frame(a, W2)}"),
           label="toggle_fullscreen:off")
    s.ensure(focus=W2)
    s.step("toggle_fullscreen_within_gaps", fills(W2, gaps), label="toggle_fullscreen_within_gaps:on")
    s.step("toggle_fullscreen_within_gaps", lambda b, a: (not fills(W2, gaps)(b, a)[0], f"{W2} {w.frame(a, W2)}"),
           label="toggle_fullscreen_within_gaps:off")

    # ---------------------------------------------------------- layout modes
    def mode_is(m):
        return lambda b, a: (w.mode(a) == m, f"mode {w.mode(b)} -> {w.mode(a)}")
    s.ensure(focus=W1)
    s.step("set_workspace_layout.stack", mode_is("stack"))
    s.step("set_workspace_layout.bsp", mode_is("bsp"))
    s.ensure(focus=W1)
    s.step("toggle_workspace_layout", mode_is("stack"), label="toggle_workspace_layout:to_stack")
    s.step("toggle_workspace_layout", mode_is("bsp"), label="toggle_workspace_layout:to_bsp")

    def key_changed(b, a):
        return a.get("key") not in (None, b.get("key")), f"key window {b.get('key')} -> {a.get('key')}"
    s.ensure(focus=W1, mode="stack")
    s.step("next_window", key_changed)
    s.step("prev_window", key_changed)
    execute("workspace", "set-layout", "bsp")

    def width_of(t):
        return lambda snap: (w.frame(snap, t) or [0] * 4)[2]

    def master_and_stack():
        """(master, stack windows) as the screen shows them: the master is
        the window alone in the widest column."""
        snap = w.snap()
        by_x = sorted(w.tiled_titles, key=lambda t: (w.frame(snap, t) or [9999])[0])
        if not by_x:
            return None, []
        first_x = (w.frame(snap, by_x[0]) or [0])[0]
        column = [t for t in by_x if abs((w.frame(snap, t) or [0])[0] - first_x) < 10]
        rest = [t for t in by_x if t not in column]
        return column[0], rest
    s.ensure(focus=W1, mode="master_stack")
    m, _ = master_and_stack()
    s.step("adjust_master_ratio", lambda b, a: (width_of(m)(a) > width_of(m)(b) + 20,
                                                f"master {m} width {width_of(m)(b)} -> {width_of(m)(a)}"),
           undo=lambda b, a: execute("layout", "adjust-master-ratio", "-0.1"))
    s.step("adjust_master_count", frames_changed(w.tiled_titles),
           undo=lambda b, a: execute("layout", "adjust-master-count", "-1"))
    time.sleep(0.5)
    m, stack = master_and_stack()
    if stack:
        s.focus(stack[-1])
        time.sleep(0.3)
        s.step("promote_to_master", lambda b, a, t=stack[-1]: (
            (w.frame(a, t) or [9999])[0] < (w.frame(b, t) or [0])[0] - 20,
            f"{t} x {(w.frame(b, t) or [0])[0]} -> {(w.frame(a, t) or [0])[0]}"))
    else:
        s.skip("promote_to_master", "promote_to_master", "no window in the stack column to promote")
    s.step("swap_master_stack", frames_changed(w.tiled_titles),
           undo=lambda b, a: execute("layout", "swap-master-stack"))
    execute("workspace", "set-layout", "bsp")

    s.ensure(focus=W1, mode="scrolling")
    s.step("scroll_strip", frames_changed(w.tiled_titles),
           undo=lambda b, a: execute("layout", "scroll-strip", "-0.5"))
    s.step("snap_strip", frames_changed(w.tiled_titles),
           setup=lambda: (execute("layout", "scroll-strip", "0.3"), time.sleep(0.5)))
    s.focus(W1)
    s.step("center_selection", frames_changed(w.tiled_titles),
           setup=lambda: (execute("layout", "scroll-strip", "-0.4"), time.sleep(0.5)))
    execute("workspace", "set-layout", "bsp")

    # ---------------------------------------------------------- virtual workspaces
    def ws_count(snap):
        return len(snap["workspaces"])

    def ws_active(want):
        return lambda b, a: (w.active_workspace(a) == want,
                             f"active workspace {w.active_workspace(b)} -> {w.active_workspace(a)}")
    # No ensure() from here to destroy_workspace: it folds extra workspaces
    # back in, which is this scenario's own subject.
    s.ensure(focus=W3)
    s.step("create_workspace", lambda b, a: (ws_count(a) == ws_count(b) + 1,
                                             f"workspaces {ws_count(b)} -> {ws_count(a)}"))
    if ws_count(w.snap()) >= 2:
        s.step("next_workspace", ws_active(1))
        s.step("prev_workspace", ws_active(0))
        s.step("switch_to_workspace.1", ws_active(1))
        s.step("switch_to_workspace.0", ws_active(0))
        s.step("switch_to_last_workspace", ws_active(1))
        execute("workspace", "switch", "0")
        time.sleep(0.6)
        s.step("next_workspace.skip_empty", lambda b, a: (w.active_workspace(a) != w.active_workspace(b),
                                                          f"active {w.active_workspace(b)} -> "
                                                          f"{w.active_workspace(a)} (the next one is empty)"),
               expect=False, timeout=1.0)
        s.step("prev_workspace.no_skip", ws_active(1),
               undo=lambda b, a: (execute("workspace", "switch", "0"), time.sleep(0.6)))
        s.focus(W3)

        def moved_to_ws(t, idx):
            def check(b, a):
                ws = a["workspaces"]
                into = ws[idx]["windows"] if len(ws) > idx else []
                ok = any(x.get("title") == t for x in into)
                return ok, f"{t} on workspace {idx}: {ok}"
            return check
        idx3 = (w.my_windows().get(W3) or {}).get("id", {}).get("idx")
        s.step("move_window_to_workspace.next", moved_to_ws(W3, 1),
               undo=lambda b, a: (execute("workspace", "move-window", "0", str(idx3)), time.sleep(0.6)))
        if (w.my_windows().get(W3) or {}).get("workspace") not in (None, 0):
            s.notes.append(f"{W3} did not come back from workspace 1 by `workspace move-window 0 {idx3}`")
        execute("workspace", "switch", "0")
        time.sleep(0.5)
        s.focus(W2)
        s.step("move_window_to_workspace.table", lambda b, a: (
            w.active_workspace(a) == 1 and moved_to_ws(W2, 1)(b, a)[0],
            f"active {w.active_workspace(a)}; {moved_to_ws(W2, 1)(b, a)[1]}"))
        s.step("destroy_workspace", lambda b, a: (ws_count(a) == ws_count(b) - 1 and w.active_workspace(a) == 0,
                                                  f"workspaces {ws_count(b)} -> {ws_count(a)}, active "
                                                  f"{w.active_workspace(a)}"))
    else:
        for rid in ("next_workspace", "prev_workspace", "switch_to_workspace.1", "switch_to_workspace.0",
                    "switch_to_last_workspace", "next_workspace.skip_empty", "prev_workspace.no_skip",
                    "move_window_to_workspace.next", "move_window_to_workspace.table", "destroy_workspace"):
            s.skip(rid, rid, "create_workspace made no second workspace to switch to")
    s.drop_extra_workspaces()


def part_actions(s: Session):
    """Every hotkey action: the layout ones, then the rest, in one session."""
    part_layout(s)
    part_system(s)


def part_system(s: Session):
    """The actions that reach past the layout: macOS desktops, displays,
    processes, files, the logs and the window list."""
    part_spaces(s)
    part_displays(s)
    part_misc(s)


def part_spaces(s: Session):
    w = s.world
    W1, W2, W3 = w.tiled_titles
    order = s.space_order()
    home = w.desktop
    d = w.display_of_space(home) or {}
    siblings = [x for x in (d.get("space_ids") or []) if x != home]
    shown = lambda snap: w.shown(snap, w.display_uuid)

    def shows(sid):
        return lambda b, a: (shown(a) == sid, f"display shows {shown(b)} -> {shown(a)}")

    if not siblings:
        for rid in ("switch_space.right", "switch_space.left"):
            s.skip(rid, rid, "the test display has one desktop")
    else:
        s.ensure(focus=W1)
        pos = (d.get("space_ids") or []).index(home)
        ids = d.get("space_ids") or []
        if pos + 1 < len(ids):
            s.step("switch_space.right", shows(ids[pos + 1]), timeout=5)
            s.step("switch_space.left", shows(home), timeout=5)
        else:
            s.step("switch_space.left", shows(ids[pos - 1]), timeout=5)
            s.step("switch_space.right", shows(home), timeout=5)
        s.show_test_desktop()

    # by global index: the developer binds Alt+1..5
    other = next((x for x in siblings if x in order and order.index(x) < 5), None)
    if other is None or home not in order or order.index(home) >= 5:
        s.skip("switch_to_space", "switch_to_space.1", "no second desktop within Alt+1..5's reach")
    else:
        s.ensure(focus=W1)
        s.step(f"switch_to_space.{order.index(other) + 1}", shows(other), timeout=5, label="switch_to_space:away")
        s.step(f"switch_to_space.{order.index(home) + 1}", shows(home), timeout=5, label="switch_to_space:home")
        s.show_test_desktop()
    # An index that names the desktop already shown: nothing should move.
    if home in order and order.index(home) < 5:
        s.ensure(focus=W1)
        s.step(f"switch_to_space.{order.index(home) + 1}", lambda b, a: (shown(a) != shown(b),
                                                                         f"display shows {shown(a)}"),
               expect=False, timeout=1.0, label="switch_to_space:already_shown")

    def on_space(t, sid):
        return lambda b, a: ((a["windows"].get(t) or {}).get("space") == sid,
                             f"{t} on desktop {(b['windows'].get(t) or {}).get('space')} -> "
                             f"{(a['windows'].get(t) or {}).get('space')}")

    if not s.env.get("sa_loaded"):
        for rid in ("move_window_to_space.follow", "move_window_to_space", "create_space", "destroy_space"):
            s.skip(rid, "create_space", "the scripting addition is not loaded")
    elif other is None or order.index(other) >= 3 or order.index(home) >= 3:
        s.skip("move_window_to_space.follow", "move_window_to_space.follow.1",
               "no second desktop within ca+Shift+1..3's reach")
    else:
        s.ensure(focus=W3)
        s.step(f"move_window_to_space.follow.{order.index(other) + 1}",
               lambda b, a: (on_space(W3, other)(b, a)[0] and shown(a) == other, on_space(W3, other)(b, a)[1] +
                             f"; display shows {shown(a)}"), timeout=6, label="move_window_to_space.follow:away")
        s.step(f"move_window_to_space.follow.{order.index(home) + 1}",
               lambda b, a: (on_space(W3, home)(b, a)[0] and shown(a) == home, on_space(W3, home)(b, a)[1] +
                             f"; display shows {shown(a)}"), timeout=6, label="move_window_to_space.follow:home")
        s.ensure(focus=W3)
        s.step(f"move_window_to_space.{order.index(other) + 1}",
               lambda b, a: (on_space(W3, other)(b, a)[0] and shown(a) == home, on_space(W3, other)(b, a)[1] +
                             f"; display shows {shown(a)}"), timeout=6, label="move_window_to_space")
        s.fetch_back(W3)

    if s.env.get("sa_loaded"):
        # create_space acts on the display under the pointer (space_target
        # defaults to pointer): park the pointer on the test display first.
        s.ensure(focus=W1)
        fr = display_frame(w.display_of_space(home) or {})
        pointer_to(int(fr[0] + fr[2] / 2), int(fr[1] + fr[3] / 2))
        before_ids = set((w.display_of_space(home) or {}).get("space_ids") or [])
        res, b, a = s.step("create_space", lambda b, a: (
            len(set((w.display_of_space(home) or {}).get("space_ids") or []) - before_ids) == 1,
            f"desktops {sorted(before_ids)} -> {(w.display_of_space(home) or {}).get('space_ids')}"), timeout=6)
        new = list(set((w.display_of_space(home) or {}).get("space_ids") or []) - before_ids)
        if len(new) == 1:
            new = new[0]
            # destroy_space destroys the desktop shown on the display under the
            # pointer, so it is pressed only once that is the new, empty one.
            if shown(w.snap()) != new:
                if new in s.space_order():
                    execute("space", "switch-to", str(s.space_order().index(new) + 1))
                    wait_for(lambda: shown(w.snap()) == new, 4)
            if shown(w.snap()) == new and not (query("windows", "--space-id", str(new)) or []):
                s.step("destroy_space", lambda b, a, new=new: (
                    w.display_of_space(new) is None, f"desktop {new} "
                    f"{'gone' if w.display_of_space(new) is None else 'still there'}"), timeout=6)
            else:
                s.skip("destroy_space", "destroy_space", f"the new desktop {new} was not shown, or not empty")
            if w.display_of_space(new) is not None:
                s.notes.append(f"desktop {new} made by create_space was left; destroying it")
                s.destroy_desktop(new)
        else:
            s.skip("destroy_space", "destroy_space", "create_space made no desktop to destroy")
        s.show_test_desktop()

    # Deactivating the desktop hands it back to macOS: the tile key must then
    # do nothing at all (SP-11), and reactivating brings the tree back.
    def active(snap):
        dd = next((x for x in snap["displays"] if x.get("uuid") == w.display_uuid), {})
        return home in (dd.get("active_space_ids") or [])
    s.ensure(focus=W2)
    s.step("toggle_space_activated", lambda b, a: (not active(a) and active(b),
                                                   f"active {active(b)} -> {active(a)}"),
           label="toggle_space_activated:off")
    if not active(w.snap()):
        s.sink.front(W2)
        s.step("toggle_window_floating.options", lambda b, a: (
            (a["windows"].get(W2) or {}).get("is_floating") != (b["windows"].get(W2) or {}).get("is_floating") or
            w.frame(a, W2) != w.frame(b, W2), f"{W2} frame {w.frame(b, W2)} -> {w.frame(a, W2)}"),
            expect=False, timeout=1.2, label="tile_key_on_deactivated_desktop")
    s.step("toggle_space_activated", lambda b, a: (active(a) and not active(b), f"active {active(b)} -> {active(a)}"),
           label="toggle_space_activated:on")
    if not active(w.snap()):
        execute("space", "toggle-activated")
        s.notes.append("toggle_space_activated did not reactivate the desktop; reactivated by CLI")

    s.ensure(focus=W1)
    s.step("restore_departure_layout", lambda b, a: (w.shape(a) != w.shape(b), f"tree {json.dumps(w.shape(a))}"),
           expect=False, timeout=1.2)


def part_displays(s: Session):
    w = s.world
    W1, W2, W3 = w.tiled_titles
    ds = w.displays()
    home = next((d for d in ds if d.get("uuid") == w.display_uuid), None)
    left = [d for d in ds if d.get("uuid") != w.display_uuid and
            display_frame(d)[0] + display_frame(d)[2] <= display_frame(home)[0] + 2]
    if not left:
        for rid in ("focus_display.left", "focus_display.right", "move_mouse_to_display",
                    "move_window_to_display", "move_workspace_to_display.left"):
            s.skip(rid, rid, "no display to the left of the test display")
        return
    other = left[0]

    def cursor_on(d):
        return lambda b, a: (a.get("cursor") is not None and on_display((a["cursor"][0], a["cursor"][1], 0, 0), d),
                             f"pointer {b.get('cursor')} -> {a.get('cursor')}")

    def ctx(d):
        return lambda snap: next((x.get("is_active_context") for x in snap["displays"] if x.get("uuid") == d["uuid"]),
                                 None)
    s.ensure(focus=W1)
    s.step("focus_display.left", lambda b, a: (cursor_on(other)(b, a)[0] and bool(ctx(other)(a)),
                                               cursor_on(other)(b, a)[1] + f"; active context {ctx(other)(a)}"))
    s.step("focus_display.right", lambda b, a: (cursor_on(home)(b, a)[0] and bool(ctx(home)(a)),
                                                cursor_on(home)(b, a)[1] + f"; active context {ctx(home)(a)}"))
    s.ensure(focus=W1)
    s.step("focus_display.up", lambda b, a: (a.get("cursor") != b.get("cursor") and not on_display(
        (a["cursor"][0], a["cursor"][1], 0, 0), home), f"pointer {b.get('cursor')} -> {a.get('cursor')}"),
        expect=False, timeout=1.0)
    s.ensure(focus=W1)
    s.step("move_mouse_to_display", cursor_on(other),
           undo=lambda b, a: (execute("display", "focus", "--uuid", home["uuid"]), s.focus(W1)))

    def window_on(t, d):
        return lambda b, a: (bool(w.frame(a, t)) and on_display(w.frame(a, t), d) or
                             (a["windows"].get(t) or {}).get("space") == d.get("space"),
                             f"{t} {w.frame(b, t)} -> {w.frame(a, t)} desktop {(a['windows'].get(t) or {}).get('space')}")
    s.ensure(focus=W3)
    s.step("move_window_to_display", window_on(W3, other), timeout=4, undo=lambda b, a: s.fetch_back(W3))
    s.ensure(focus=W1)
    s.step("move_window_to_display.by_id", window_on(W3, other), timeout=4, undo=lambda b, a: s.fetch_back(W3))

    def all_on(d):
        return lambda b, a: (all(window_on(t, d)(b, a)[0] for t in w.tiled_titles),
                             "; ".join(window_on(t, d)(b, a)[1] for t in w.tiled_titles))
    s.ensure(focus=W1)
    s.step("move_workspace_to_display.left", all_on(other), timeout=4)
    s.step("move_workspace_to_display.right", all_on(home), timeout=4)
    for t in w.tiled_titles + [w.float_title]:
        s.fetch_back(t)
    execute("display", "focus", "--uuid", home["uuid"])


def part_misc(s: Session):
    w = s.world
    W1, W2, W3 = w.tiled_titles

    def marker(tag):
        n0 = s.exec_count(tag)
        return lambda b, a: (s.exec_count(tag) == n0 + 1, f"{tag} lines {n0} -> {s.exec_count(tag)}")
    s.ensure(focus=W1)
    s.step("exec.array", marker("exec-array"))
    flag = f"{RUN}/exec-string.flag"
    s.step("exec.string", lambda b, a: (os.path.exists(flag), f"flag file {'made' if os.path.exists(flag) else 'absent'}"))

    def logged(stream, needles, offs):
        def check(b, a):
            err, out = s.log_since(offs)
            text = err if stream == "err" else out
            hit = next((n for n in needles if n in text), None)
            return hit is not None, f"{hit or needles[0]!r} {'in' if hit else 'not in'} rift.{stream}"
        return check

    # reload_config re-reads the file. Upstream's config actor (v0.8) skips a
    # file identical to the one it runs, without a word, so a press on the
    # unchanged fixture shows no effect there at all. Give the reload
    # something to take back: a runtime `config set` the file does not have.
    def running_animate():
        return ((s.guard.running() or {}).get("settings") or {}).get("animate")

    animate = running_animate()

    def put_back(b, a):
        if running_animate() != animate:
            execute("config", "set", "--", "settings.animate", json.dumps(animate))

    if isinstance(animate, bool):
        ok, why = execute("config", "set", "--", "settings.animate", json.dumps(not animate))
        if ok and wait_for(lambda: running_animate() == (not animate), 3):
            offs = s.log_offsets()

            def taken_back(b, a):
                now = running_animate()
                line = "Config reloaded successfully" in s.log_since(offs)[0]
                return now == animate, (f"settings.animate {json.dumps(now)}, the file's "
                                        f"{json.dumps(animate)}; 'Config reloaded successfully' "
                                        f"{'in' if line else 'not in'} rift.err")
            s.step("reload_config", taken_back, timeout=3, undo=put_back)
        else:
            put_back(None, None)
            s.skip("reload_config", "reload_config", f"config set settings.animate did not take: {why}")
    else:
        s.skip("reload_config", "reload_config", "the running config has no boolean settings.animate")
    # show_timing: upstream made timing collection a build feature (v0.8,
    # CHANGELOG), and a build without it answers that it is disabled.
    for rid, stream, needles in (("debug", "out", ("Tree",)),
                                 ("show_timing", "out", ("Histograms", "Timing collection is disabled")),
                                 ("serialize", "out", ("{",))):
        offs = s.log_offsets()
        s.step(rid, logged(stream, needles, offs), timeout=3)

    def made(path, check_flight=False):
        t0 = time.time()

        def check(b, a):
            try:
                st = os.stat(path)
            except OSError:
                return False, f"{path} absent"
            ok = st.st_mtime >= t0 - 1 and st.st_size > 0
            if ok and check_flight:
                with open(path, errors="replace") as fh:
                    ok = fh.readline().startswith("Flight ")
            return ok, f"{os.path.basename(path)} {st.st_size} bytes"
        return check
    s.ensure(focus=W1)
    s.step("save_layout", made(f"{RUN}/save.ron"))
    s.step("autosave_layout", made(f"{RUN}/autosave.ron"))
    if os.path.exists(f"{RUN}/save.ron"):
        def disturb():
            execute("layout", "mirror", "y")
            time.sleep(0.6)
        res, _, _ = s.step("restore_layout",
                           lambda b, a: (w.shape(a) == w.canonical and w.shape(b) != w.canonical,
                                         f"tree {json.dumps(w.shape(b))} -> {json.dumps(w.shape(a))}"),
                           setup=disturb, timeout=3)
        if res.get("status") != "skipped" and not res.get("effect_observed"):
            keep_restore_evidence(s)
    else:
        s.skip("restore_layout", "restore_layout", "save_layout wrote no file to restore from")
    s.step("dump_trace", made(f"{RUN}/hotkey-dump.trace", check_flight=True), timeout=3)

    # While a recording runs, every trace line goes to its file instead of
    # the ring, so the stop press is read back from the recording itself.
    rec_path = f"{RUN}/hotkey-record.trace"
    s.step("record_trace.start", made(rec_path), timeout=3)
    res, b, a = s.step("record_trace.stop", lambda b, a: (True, "judged from the recording"), timeout=0.8)
    time.sleep(0.5)
    p = res.get("_press")
    stopped = False
    lines = []
    try:
        with open(rec_path, errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        pass
    acts = []
    for l in lines:
        if l.startswith("Act ") and '"kind":"tap"' in l:
            try:
                a = json.loads(l[4:])
            except ValueError:
                continue
            d = a.get("detail")
            if isinstance(d, list) and len(d) > 1 and tap_type(d[0]) == "KeyDown" and d[1] is True:
                acts.append(a)
    cmds = []
    for l in lines:
        if l.startswith("Ev ") and '"Command"' in l[:60]:
            try:
                cmds.append(json.loads(l.split(" ", 2)[2]).get("Command"))
            except (ValueError, IndexError):
                pass
    stopped = any(isinstance(c, dict) and "record_trace" in c and (c["record_trace"] or {}).get("path") is None
                  for c in cmds)
    size1 = file_size(rec_path)
    execute("layout", "balance")
    time.sleep(0.6)
    size2 = file_size(rec_path)
    res["effect_observed"] = stopped and size2 == size1
    res["detail"] = f"recording holds the stop command: {stopped}; grew after the stop: {size2 != size1}"
    # The stop's own tap act is the recording's last; the start's lands in
    # the recording too when the reactor began writing it before the input
    # thread wrote its act, which is a race either side can win.
    res["_extra_acts"] = acts[-1:]
    res["_extra_cmds"] = [c for c in cmds if variant_of(c) == "record_trace" and
                          (c.get("record_trace") or {}).get("path") is None]
    start = next((r for r in s.results if r["id"] == "record_trace.start"), None)
    if start is not None and len(acts) >= 2:
        start["_extra_acts"] = acts[:1]
    if not stopped:
        execute("trace", "stop")

    # Mission Control's overlay reads `enabled` only at startup, so under a
    # hot-reloaded fixture these keys are swallowed and do nothing; the
    # restart part sees them work.
    for rid, label in (("show_mission_control_all", "show_mission_control_all"),
                       ("dismiss_mission_control", "dismiss_mission_control"),
                       ("show_mission_control_current", "show_mission_control_current"),
                       ("dismiss_mission_control", "dismiss_mission_control:again")):
        s.ensure(focus=W1)
        s.step(rid, lambda b, a: (len(overlay_windows()) > 0, f"overlay windows {len(overlay_windows())}"),
               expect=False, timeout=1.0, label=label)

    # Closing: by id with another window focused, then the focused window.
    # Closing any other test window is a failure in its own right, and is
    # named, since rift focuses the target and then sends its app
    # Command-W: an app that answers before the focus lands closes the
    # window that was in front. Whatever closed is reopened under its old
    # title and the tree rebuilt.
    everyone = (W1, W2, W3, w.float_title)

    def closed(target):
        def check(b, a):
            others = [t for t in everyone if t != target and t in b["windows"] and t not in a["windows"]]
            gone = target not in a["windows"] and target not in [*a["sink_windows"]]
            if gone:
                return not others, f"{target} gone" + (f"; also closed {others}" if others else "")
            return False, f"{target} still there" + (f"; closed {others} instead" if others else "")
        return check

    def reopen_all(b, a):
        for t in everyone:
            if t not in s.world.my_windows():
                reopen(s, t)
    s.ensure(focus=W1)
    s.step("close_window.by_id", closed(W2), timeout=3, undo=reopen_all)
    s.ensure(focus=W3)
    s.step("close_window.focused", closed(W3), timeout=3, undo=reopen_all)


def overlay_windows():
    pid = rift_pid()
    if not pid:
        return []
    rc, out, _ = run([TAPTOOL, "windows", str(pid)])
    big = []
    for line in out.splitlines():
        p = line.split()
        if len(p) >= 7 and float(p[4]) >= 600 and float(p[5]) >= 400 and float(p[6]) > 0.05:
            big.append(p)
    return big


def keep_restore_evidence(s: Session):
    """A restore that brought back the wrong tree: keep the file it read, the
    tree rift holds and the flight recorder, since the run's directory is
    reused by the next part. Seen once on the merged build (pass 2 of
    2026-11-22), after a workspace's round trip to the other display."""
    out = f"{WORK}/results/restore-{time.strftime('%Y%m%d-%H%M%S')}"
    os.makedirs(out, exist_ok=True)
    for name in ("save.ron", "autosave.ron"):
        try:
            shutil.copy(f"{RUN}/{name}", out)
        except OSError:
            pass
    with open(f"{out}/layout.json", "w") as fh:
        json.dump(query("layout", "--space-id", str(s.world.desktop)), fh, indent=1)
    execute("trace", "dump", f"{out}/flight.trace", timeout=60)
    s.notes.append(f"restore_layout missed; evidence kept in {out}")


def reopen(s: Session, title: str):
    """Put a closed test window back under its old title. Not while the old
    one is still there: two windows of one title would make every reading by
    title a coin toss."""
    if title in s.world.my_windows():
        s.notes.append(f"{title} was not closed, so it was not reopened")
        return
    s.sink.open(title)
    if not wait_for(lambda: title in s.world.my_windows(), 8):
        raise Unmeasurable(f"{title} did not come back after being closed")
    time.sleep(0.5)
    s.rebuild()
    s.world.canonical = s.world.canonical or s.world.shape(s.world.snap())


# ============================================================ part: input

def part_input(s: Session):
    w = s.world
    W1, W2, W3 = w.tiled_titles
    FL = w.float_title

    def through(label, spec, expect_app=True, note=""):
        """A chord that must reach the app, not rift."""
        s.ensure(focus=W1)
        code, mods, name, bits = parse_spec(spec)
        bound = [cmd for (kn, kb), cmd in s.have.items() if kn == name and binding_matches(kb, bits)]
        if s.sink.key() != W1 and not s.sink.front(W1):
            # A key reaches whichever app is in front; with keysink not in
            # front, "the app did not get it" would be about focus, not rift.
            s.results.append({"id": label, "action": "passthrough", "spec": spec, "status": "skipped",
                              "why": f"keysink was not in front (key window {s.sink.key()})"})
            say(f"  {label:36s} skipped: keysink not in front")
            return None
        off = s.sink.log_offset()
        before = w.snap()
        p = press_spec(label, spec)
        s.presses.append(p)
        time.sleep(0.5)
        after = w.snap()
        p.done()
        got = [e for e in s.sink.events_since(off) if e["kind"] == "down" and e["code"] == code]
        res = {"id": label, "action": "passthrough", "spec": spec, "ev_expected": None, "passthrough": True,
               "app_received": bool(got), "app_keydowns": len(got), "effect_expected": False,
               "effect_observed": after.get("key") != before.get("key"),
               "bound_in_running_config": [json.dumps(c) for c in bound],
               "detail": f"keysink got {len(got)} keydown(s) {[e['chars'] for e in got]}; "
                         f"key window {before.get('key')} -> {after.get('key')} {note}", "_press": p}
        if bound:
            res["status"] = "unexpected"
            res["detail"] += f"; BUT the running config binds it: {res['bound_in_running_config']}"
        s.results.append(res)
        say(f"  {label:36s} {spec:24s} app got it: {bool(got)}")
        return res

    # A bound chord with the wrong modifiers, and keys bound to nothing.
    through("wrong_mods.alt_h.plain", "H", note="(binding: Alt + H)")
    through("wrong_mods.alt_h.shift", "Shift + H", note="(binding: Alt + H)")
    through("wrong_mods.alt_h.ctrl_alt", "Ctrl + Alt + H", note="(binding: Alt + H)")
    through("wrong_mods.sa_t.alt_only", "Alt + T", note="(binding: Shift + Alt + T)")
    through("wrong_mods.sa_t.shift_only", "Shift + T", note="(binding: Shift + Alt + T)")
    through("wrong_mods.ralt_f8.left_alt", "LAlt + F8", note="(binding: RAlt + F8, right side only)")
    through("unbound.letter", "U")
    through("unbound.ca_shift_u", "ca + Shift + U")
    through("unbound.f13", "F13")
    through("unbound.ca_shift_y", "ca + Shift + Y")

    # The other side of the same coin: sides that must match.
    def fired(tag, n0):
        return lambda b, a: (s.exec_count(tag) == n0 + 1, f"{tag} lines {n0} -> {s.exec_count(tag)}")
    s.ensure(focus=W1)
    n0 = s.exec_count("ralt")
    s.step("probe.ralt", fired("ralt", n0), label="sided.ralt_f8.right_alt")
    s.ensure(focus=W2)
    res = press_generic(s, "sided.alt_comma.right_alt", "RAlt + Comma", ev="toggle_stack",
                        note="generic Alt pressed with the right key (toggle_stack; a no-op in bsp)")

    # Key repeat: one action per press, however long it is held.
    s.ensure(focus=W1)
    # rift tells a repeat by the event's autorepeat field (input.rs), so a held
    # key fires once and a key that chatters -- downs without the field --
    # fires on every down.
    for label, flag, want in (("repeat.held_autorepeat", True, 1), ("repeat.chatter_no_flag", False, 16)):
        n0 = s.exec_count("repeat")
        off = s.sink.log_offset()
        p = press_spec("probe.repeat", ACTIONS["probe.repeat"]["spec"], "repeat", count=15, interval=35, flag=flag)
        s.presses.append(p)
        time.sleep(1.0)
        p.done()
        n = s.exec_count("repeat") - n0
        got = [e for e in s.sink.events_since(off) if e["kind"] == "down" and e["code"] == KEYS["F11"][0]]
        s.results.append({"id": label, "action": "probe.repeat", "spec": ACTIONS["probe.repeat"]["spec"],
                          "ev_expected": None, "fired": n, "expected_fired": want, "app_keydowns": len(got),
                          "app_received": bool(got), "effect_expected": True, "effect_observed": n == want,
                          "detail": f"1 down + 15 {'autorepeat' if flag else 'unflagged'} downs: "
                                    f"{n} action(s) fired (expected {want}), app got {len(got)} keydown(s)",
                          "_press": p})
        say(f"  {label:36s} fired {n} time(s), app got {len(got)}")

    # Distinct presses in quick succession each fire.
    s.ensure(focus=W1)
    n0 = s.exec_count("burst")
    p = press_spec("probe.burst", ACTIONS["probe.burst"]["spec"], "burst", count=10, gap_us=60000)
    s.presses.append(p)
    wait_for(lambda: s.exec_count("burst") >= n0 + 10, 3)
    p.done()
    n = s.exec_count("burst") - n0
    s.results.append({"id": "rapid_presses.10", "action": "probe.burst", "spec": ACTIONS["probe.burst"]["spec"],
                      "ev_expected": None, "fired": n, "effect_expected": True, "effect_observed": n == 10,
                      "detail": f"10 presses 60 ms apart, chord held: {n} fired", "_press": p})
    say(f"  {'rapid_presses.10':36s} fired {n} of 10")

    # A binding pressed in the middle of a modifier drag of a floating window.
    s.ensure(focus=FL)
    snap = w.snap()
    f = w.frame(snap, FL)
    if not f:
        s.skip("binding_during_modifier_drag", "probe.drag", "the floating window is not on screen")
    else:
        n0 = s.exec_count("drag")
        x1, y1 = int(f[0] + f[2] / 2), int(f[1] + f[3] / 2)
        p = Press("probe.drag", ACTIONS["probe.drag"]["spec"], "dragkey")
        p.pid = rift_pid()
        mark(f"{p.seq}-before")
        p.t0 = time.time()
        p.output = keytool("dragkey", x1, y1, x1 + 180, y1 + 90, "cmd+alt", KEYS["F6"][0])
        p.t1 = time.time()
        s.presses.append(p)
        time.sleep(1.0)
        p.done()
        after = w.snap()
        f2 = w.frame(after, FL)
        n = s.exec_count("drag") - n0
        dx, dy = (f2[0] - f[0], f2[1] - f[1]) if f2 else (None, None)
        rc, flags, _ = run([TAPTOOL, "flags"])
        drag_ok = f2 is not None and abs(dx - 180) <= 25 and abs(dy - 90) <= 25
        s.results.append({"id": "binding_during_modifier_drag", "action": "probe.drag",
                          "spec": ACTIONS["probe.drag"]["spec"], "ev_expected": None, "fired": n,
                          "effect_expected": True, "effect_observed": n == 1 and drag_ok,
                          "drag_moved": [dx, dy], "flags_after": flags,
                          "detail": f"Cmd+Alt drag by (180,90) with F6 pressed half way: action fired {n}x, "
                                    f"window moved by ({dx},{dy}); flags after {flags}", "_press": p})
        say(f"  {'binding_during_modifier_drag':36s} fired {n}, moved ({dx},{dy})")

    # The tile key with a window rift does not manage in front (WL-13): it
    # must change nothing, the stale focus's window included.
    s.ensure(focus=W1)
    s.sink.open("hk-unmanaged")
    time.sleep(1.5)
    listed = "hk-unmanaged" in w.my_windows()
    if not s.sink.front("hk-unmanaged"):
        s.skip("tile_key_on_unmanaged_window", "toggle_window_floating.options",
               "could not bring the unmanaged window to the front")
    else:
        offs = s.log_offsets()

        def nothing(b, a):
            changed = [t for t in w.tiled_titles if (a["windows"].get(t) or {}).get("is_tiled") !=
                       (b["windows"].get(t) or {}).get("is_tiled")]
            um_b = [x for x in b["order"] if x not in {r.get("window_server_id") for r in b["windows"].values()}]
            frames_b = {k: v for k, v in b["frames"].items() if k in um_b}
            frames_a = {k: v for k, v in a["frames"].items() if k in um_b}
            moved = frames_a != frames_b
            return bool(changed) or moved, f"tiling changed for {changed or 'none'}; unmanaged window moved: {moved}"
        res, b, a = s.step("toggle_window_floating.options", nothing, expect=False, timeout=1.2,
                           label="tile_key_on_unmanaged_window")
        err, _ = s.log_since(offs)
        res["unmanaged_listed_by_rift"] = listed
        res["log"] = sorted({l.split("rift_wm")[-1][:160] for l in err.splitlines()
                             if "WindowFocused ignored" in l or "unmanaged" in l.lower() or "not managed" in l})

    # Every hotkey still lands after a burst of 300 unbound keys at full speed.
    s.ensure(focus=W1)
    off = s.sink.log_offset()
    p = press_spec("unbound.burst", "ca + Shift + Y", "burst", count=300, gap_us=0)
    s.presses.append(p)
    time.sleep(1.5)
    p.done()
    got = [e for e in s.sink.events_since(off) if e["kind"] == "down" and e["code"] == KEYS["Y"][0]]
    s.results.append({"id": "burst.unbound_300", "action": "passthrough", "spec": "ca + Shift + Y",
                      "ev_expected": None, "passthrough": True, "app_received": len(got) > 0,
                      "app_keydowns": len(got), "effect_expected": False, "effect_observed": False,
                      "detail": f"300 unbound presses back to back: app got {len(got)}", "_press": p})
    n0 = s.exec_count("probe-a")
    s.step("probe.a", fired("probe-a", n0), label="hotkey_after_burst")

    part_tapchain(s)
    part_reenable(s)


def press_generic(s: Session, label, spec, ev, note=""):
    before = s.world.snap()
    p = press_spec(label, spec)
    s.presses.append(p)
    time.sleep(0.8)
    p.done()
    res = {"id": label, "action": "generic", "spec": spec, "ev_expected": ev, "effect_expected": None,
           "effect_observed": None, "expect_delivered": True, "detail": note, "_press": p}
    s.results.append(res)
    say(f"  {label:36s} {spec:24s} {note}")
    return res


TAPCHAIN = [
    # (label, point, placement, mode, expected rift fires, expected competitor
    # sees the hotkey): every shape a competing keyboard tap can take, each
    # started while rift is already running. The expectations are the
    # current build's, read off src/sys/event_tap.rs: rift head-inserts an
    # active tap at the HID point, so it runs before every session tap and
    # before an HID tap appended behind it, and consumes the hotkey there; an
    # HID tap head-inserted after it runs first, and takes the key outright
    # when it swallows it -- the skhd theft, moved one tap point earlier.
    ("session.head.listen", "session", "head", "listen", 1, False),
    ("session.head.swallow", "session", "head", "swallow", 1, False),
    ("session.tail.swallow", "session", "tail", "swallow", 1, False),
    ("hid.head.listen", "hid", "head", "listen", 1, True),
    ("hid.head.pass", "hid", "head", "pass", 1, True),
    ("hid.head.swallow", "hid", "head", "swallow", 0, True),
    ("hid.tail.listen", "hid", "tail", "listen", 1, False),
    ("hid.tail.swallow", "hid", "tail", "swallow", 1, False),
]


def tapchain_round(s: Session, label, loc, place, mode, started="after rift", expect=None):
    """One competitor: does rift still get its hotkey, does the competitor see
    it, and does an unbound key still reach the app?"""
    w = s.world
    W1 = w.tiled_titles[0]
    spec = ACTIONS["probe.a"]["spec"]
    code, mods, _, _ = parse_spec(spec)
    swallow = f"{code}:ctrl+alt"
    s.ensure(focus=W1)
    proc, log, err = s.start_competitor(20, loc, place, mode, swallow, tag=label)
    if proc is None:
        s.results.append({"id": f"tapchain.{label}", "action": "probe.a", "spec": spec, "status": "skipped",
                          "why": err})
        say(f"  tapchain.{label:27s} skipped: {err}")
        return
    taps = s.taps()
    n0 = s.exec_count("probe-a")
    off = s.sink.log_offset()
    p = press_spec("probe.a", spec)
    s.presses.append(p)
    wait_for(lambda: s.exec_count("probe-a") > n0, 1.5)
    time.sleep(0.3)
    p.done()
    pass_spec = "ca + Shift + U"
    pcode = parse_spec(pass_spec)[0]
    q = press_spec("passthrough", pass_spec)
    s.presses.append(q)
    time.sleep(0.5)
    q.done()
    s.stop_competitor(proc)
    seen = read_from(log, 0).splitlines()
    saw_hotkey = any(f" down {code} " in l for l in seen)
    swallowed = any(f" down {code} " in l and l.endswith("swallowed") for l in seen)
    saw_pass = any(f" down {pcode} " in l for l in seen)
    app = [e for e in s.sink.events_since(off) if e["kind"] == "down"]
    n = s.exec_count("probe-a") - n0
    mine = [t for t in taps if t.get("proc") == "taptool"]
    rift_taps = [t for t in taps if t.get("proc") == "rift"]
    s.results.append({
        "id": f"tapchain.{label}", "action": "probe.a", "spec": spec, "ev_expected": None, "started": started,
        "fired": n, "competitor_saw_hotkey": saw_hotkey, "competitor_swallowed": swallowed,
        "competitor_saw_passthrough": saw_pass,
        "app_received_passthrough": any(e["code"] == pcode for e in app),
        "app_received_hotkey": any(e["code"] == code for e in app),
        "effect_expected": None, "effect_observed": n > 0,
        "expected": {"fired": expect[0], "competitor_saw_hotkey": expect[1]} if expect else None,
        "status": ("pass" if expect and n == expect[0] and saw_hotkey == expect[1] else "unexpected"),
        "competitor_tap": mine[0] if mine else None, "rift_tap": rift_taps[0] if rift_taps else None,
        "detail": f"competitor {loc}/{place}/{mode} started {started}: rift fired {n}, competitor saw hotkey "
                  f"{saw_hotkey} (swallowed {swallowed}), saw unbound key {saw_pass}",
        "_press": p})
    say(f"  tapchain.{label:27s} rift fired {n}; competitor saw hotkey {saw_hotkey}, swallowed {swallowed}")


def part_tapchain(s: Session):
    for label, loc, place, mode, fires, sees in TAPCHAIN:
        tapchain_round(s, label, loc, place, mode, expect=(fires, sees))


def part_reenable(s: Session):
    """The window server disables a tap that stops answering; rift must turn
    it back on and keep its hotkeys. Stopping rift is the honest way to make
    its tap stop answering: nothing in its callback is slow on purpose."""
    w = s.world
    s.ensure(focus=w.tiled_titles[0])
    pid = rift_pid()
    offs = s.log_offsets()
    n0 = s.exec_count("probe-a")
    off = s.sink.log_offset()
    code, mods, _, _ = parse_spec(ACTIONS["probe.a"]["spec"])
    os.kill(pid, signal.SIGSTOP)
    try:
        # keytool directly, not press_spec: a mark is a CLI call, and a
        # stopped rift would hold it, and the stop, until the CLI gave up.
        time.sleep(0.3)
        keytool("press", code, mods)
        time.sleep(0.2)
        keytool("press", KEYS["U"][0], "-")
        time.sleep(3.0)
    finally:
        os.kill(pid, signal.SIGCONT)
    time.sleep(1.5)
    err, _ = s.log_since(offs)
    disabled = [l.strip()[-140:] for l in err.splitlines() if "Event tap was disabled" in l or
                "did not re-enable" in l or "Mach port was invalidated" in l]
    during = s.exec_count("probe-a") - n0
    app = [e for e in s.sink.events_since(off) if e["kind"] == "down"]
    n1 = s.exec_count("probe-a")
    res, b, a = s.step("probe.a", lambda b, a: (s.exec_count("probe-a") == n1 + 1,
                                                f"probe-a lines {n1} -> {s.exec_count('probe-a')}"),
                       label="tap_reenabled_after_timeout")
    res["disabled_log"] = disabled
    res["fired_while_stopped"] = during
    res["app_got_keys_while_stopped"] = sorted({e["code"] for e in app})
    res["detail"] += f"; disable/re-enable lines: {disabled or 'none'}; the press made while rift was " \
                     f"stopped fired {during}x; app got {sorted({e['code'] for e in app})}"
    say(f"  {'':36s} re-enable log: {disabled or 'none'}")


# ============================================================ part: restart

def part_restart(s: Session):
    w = s.world
    W1 = w.tiled_titles[0]

    # save_and_exit: rift writes its layout and quits; started again it puts
    # the layout back (layout_restore.on_start, inside max_age_secs).
    s.ensure(focus=W1)
    mtime0 = os.path.getmtime(LAYOUT) if os.path.exists(LAYOUT) else 0
    pid0 = rift_pid()
    s.flush()      # the ring dies with the process
    p = press_spec("save_and_exit", ACTIONS["save_and_exit"]["spec"])
    gone = wait_for(lambda: rift_pid() is None, 6)
    p.done()
    saved = os.path.exists(LAYOUT) and os.path.getmtime(LAYOUT) > mtime0
    rc, job, _ = run(["/bin/launchctl", "print", f"gui/{UID}/rift-harness"])
    m = re.search(r"last exit code = (\S+)", job)
    exit_code = m.group(1) if m else "?"
    s.start_rift()
    s.restarted_on_fixture = True
    back = wait_for(lambda: all((w.my_windows().get(t) or {}).get("is_tiled") for t in w.tiled_titles), 20, 0.5)
    shape_back = w.shape(w.snap()) == w.canonical
    s.results.append({"id": "save_and_exit", "action": "save_and_exit", "spec": ACTIONS["save_and_exit"]["spec"],
                      "ev_expected": "save_and_exit", "effect_expected": True,
                      "effect_observed": bool(gone) and saved, "delivered": bool(gone),
                      "status": "pass" if gone and saved and exit_code == "0" else "unexpected",
                      "restored_after_restart": bool(back), "tree_restored": shape_back, "exit_code": exit_code,
                      "detail": f"rift {pid0} exited: {bool(gone)} (exit code {exit_code}); layout.ron rewritten: "
                                f"{saved}; after a restart the windows came back tiled: {bool(back)}, same tree: "
                                f"{shape_back}"})
    say(f"  {'save_and_exit':36s} exited {bool(gone)}, saved {saved}, restored {bool(back)}/{shape_back}")
    wait_hotkeys_live(s)

    # Mission Control, enabled at this startup by the fixture.
    s.ensure(focus=W1)
    for rid, expect in (("show_mission_control_all", True), ("dismiss_mission_control", False),
                        ("show_mission_control_current", True)):
        s.step(rid, lambda b, a, expect=expect: ((len(overlay_windows()) > 0) == expect,
                                                 f"overlay windows {len(overlay_windows())}"),
               timeout=3, label=f"{rid}:enabled_at_start")
    before = w.snap()
    p = press_spec("mission_control.escape", "Escape")
    s.presses.append(p)
    closed = wait_for(lambda: not overlay_windows(), 3)
    p.done()
    s.results.append({"id": "mission_control.escape", "action": "generic", "spec": "Escape",
                      "ev_expected": None, "effect_expected": True, "effect_observed": bool(closed),
                      "expect_delivered": True,
                      "detail": f"Escape closes the overlay: {bool(closed)}", "_press": p})
    if not closed:
        execute("mission-control", "dismiss")

    # bsp's join, unjoin and consume-or-expel aimed at a leaf that has a
    # grandparent -- the top of the canonical tree's vertical pair: rift
    # panics today on the next snapshot of the tree (bsp.rs, "BSP layout
    # contains a node without metadata"). Pressed here, where rift is
    # restarted anyway, and expected to survive and change the tree.
    for rid, label in (("join_window.down", "join_window.down:bsp_pair_with_grandparent"),
                       ("unjoin_windows", "unjoin_windows:bsp_leaf_with_grandparent"),
                       ("consume_or_expel_window", "consume_or_expel_window:bsp_leaf_with_grandparent")):
        s.ensure()
        deep = leaves_with_grandparent(w.canonical)
        if not deep:
            s.skip(label, rid, "the canonical tree has no leaf with a grandparent")
            continue
        s.ensure(focus=deep[0])
        s.step(rid, lambda b, a: (w.shape(a) != w.shape(b), f"tree {json.dumps(w.shape(a))}"),
               label=label, risky=True, timeout=2.0)

    # A competitor that was there first: rift restarted while it holds its tap.
    for label, loc, place, mode in (("hid.head.swallow", "hid", "head", "swallow"),
                                    ("hid.tail.swallow", "hid", "tail", "swallow"),
                                    ("session.head.swallow", "session", "head", "swallow")):
        tapchain_round_before(s, label, loc, place, mode)


def leaves_with_grandparent(shape, depth=0):
    """Titles of the leaves two or more levels below the root of a shape."""
    if isinstance(shape, str):
        return [shape] if depth >= 2 else []
    if not isinstance(shape, list):
        return []
    out = []
    for child in shape[1:]:
        out += leaves_with_grandparent(child, depth + 1)
    return out


def tapchain_round_before(s: Session, label, loc, place, mode):
    """rift restarted while a competitor held its tap, the competitor still
    holding it when the hotkey is pressed."""
    w = s.world
    spec = ACTIONS["probe.a"]["spec"]
    code, _, _, _ = parse_spec(spec)
    # Start the competitor, then restart rift under it, then press.
    proc, log, err = s.start_competitor(75, loc, place, mode, f"{code}:ctrl+alt", tag=f"first-{label}")
    if proc is None:
        s.results.append({"id": f"tapchain_before_rift.{label}", "action": "probe.a", "status": "skipped",
                          "spec": spec, "why": err})
        return
    s.flush()
    s.restart_rift()
    live = wait_hotkeys_live(s)
    s.ensure(focus=w.tiled_titles[0])
    taps = s.taps()
    n0 = s.exec_count("probe-a")
    p = press_spec("probe.a", spec)
    s.presses.append(p)
    wait_for(lambda: s.exec_count("probe-a") > n0, 1.5)
    p.done()
    s.stop_competitor(proc)
    seen = read_from(log, 0).splitlines()
    saw = any(f" down {code} " in l for l in seen)
    swallowed = any(f" down {code} " in l and l.endswith("swallowed") for l in seen)
    n = s.exec_count("probe-a") - n0
    s.results.append({
        "id": f"tapchain_before_rift.{label}", "action": "probe.a", "spec": spec, "ev_expected": None,
        "started": "before rift", "fired": n, "competitor_saw_hotkey": saw, "competitor_swallowed": swallowed,
        "effect_expected": None, "effect_observed": n > 0, "hotkeys_live": live,
        # rift head-inserts when it starts, so it lands in front of a tap that
        # was already there, at either placement; upstream v0.8.6 appends its
        # tap behind existing HID remappers instead, which would reverse this.
        "expected": {"fired": 1, "competitor_saw_hotkey": False},
        "status": "pass" if n == 1 and not saw else "unexpected",
        "competitor_tap": next((t for t in taps if t.get("proc") == "taptool"), None),
        "rift_tap": next((t for t in taps if t.get("proc") == "rift"), None),
        "detail": f"competitor {loc}/{place}/{mode} running before rift started: rift fired {n}, competitor saw "
                  f"the hotkey {saw} (swallowed {swallowed})", "_press": p})
    say(f"  tapchain_before_rift.{label:15s} rift fired {n}; competitor saw {saw}, swallowed {swallowed}")


def wait_hotkeys_live(s: Session) -> bool:
    """A restarted rift binds its keys a beat after it answers queries; press
    probe B until it fires."""
    if VIA_CLI["on"] or not getattr(s, "can_post", False):
        wait_for(lambda: query("displays"), 20, 0.5)
        time.sleep(3)
        s.ensure(focus=s.world.tiled_titles[0])
        return False
    s.ensure(focus=s.world.tiled_titles[0])
    for _ in range(12):
        n0 = s.exec_count("probe-b")
        keytool("press", parse_spec(ACTIONS["probe.b"]["spec"])[0], parse_spec(ACTIONS["probe.b"]["spec"])[1])
        if wait_for(lambda: s.exec_count("probe-b") > n0, 1.0):
            return True
        time.sleep(0.8)
    return False


# ============================================================ part: selftest

def part_selftest(s: Session):
    """Wrong expectations against real presses, each of which must fail, and
    one right one, which must pass."""
    w = s.world
    W1, W2, W3 = w.tiled_titles
    s.ensure()
    snap = w.snap()
    src = next((a for a in w.tiled_titles for b in w.tiled_titles
                if a != b and w.frame(snap, a) and w.frame(snap, b) and lies("left", w.frame(snap, a),
                                                                            w.frame(snap, b))), W2)

    def wrong_way(b, a):
        fa, ft = w.frame(b, src), w.frame(b, a.get("key") or "")
        return bool(fa and ft and lies("right", fa, ft)), f"key window -> {a.get('key')}"
    s.ensure(focus=src)
    r, _, _ = s.step("move_focus.left", wrong_way, label="selftest.focus_lands_the_wrong_way", timeout=1.5)
    r["expect_fail"] = True
    s.ensure(focus=src)
    r, _, _ = s.step("move_focus.left", lambda b, a: (a.get("key") not in (None, src),
                                                      f"key window {src} -> {a.get('key')}"),
                     label="selftest.control_focus_moves")
    r["expect_fail"] = False
    # An unbound chord declared bound: delivery must come back false.
    s.ensure(focus=W1)
    p = press_spec("selftest.unbound", "ca + Shift + U")
    s.presses.append(p)
    time.sleep(0.6)
    p.done()
    s.results.append({"id": "selftest.unbound_key_expected_delivered", "action": "selftest", "spec": "ca + Shift + U",
                      "ev_expected": "toggle_stack", "effect_expected": None, "effect_observed": None,
                      "expect_delivered": True, "expect_fail": True, "detail": "", "_press": p})
    # A bound chord declared pass-through: the app must not have it.
    off = s.sink.log_offset()
    p = press_spec("selftest.bound", ACTIONS["toggle_stack"]["spec"])
    s.presses.append(p)
    time.sleep(0.6)
    p.done()
    got = [e for e in s.sink.events_since(off) if e["kind"] == "down"]
    s.results.append({"id": "selftest.bound_key_expected_to_reach_the_app", "action": "selftest",
                      "spec": ACTIONS["toggle_stack"]["spec"], "ev_expected": None, "passthrough": True,
                      "app_received": bool(got), "effect_expected": False, "effect_observed": False,
                      "expect_fail": True, "detail": f"app got {len(got)}", "_press": p})


# ============================================================ guest main

def guest_main(args) -> int:
    guest_imports()
    part = args.part or "actions"
    VIA_CLI["on"] = bool(args.via_cli)
    if VIA_CLI["on"] and part not in ("actions",) + SUBPARTS:
        say("hotkeys-input: --via-cli calibrates the actions part (layout, system) only")
        return UNMEASURED
    s = Session(part, args)
    status = OK
    teardown = {}
    old_term = signal.getsignal(signal.SIGTERM)

    def on_term(sig, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)
    t_start = time.time()
    try:
        s.setup()
        {"actions": part_actions, "layout": part_layout, "system": part_system, "input": part_input,
         "restart": part_restart, "selftest": part_selftest}[part](s)
        s.finish()
    except Unmeasurable as exc:
        s.notes.append(f"UNMEASURABLE: {exc}")
        say(f"hotkeys-input: cannot measure: {exc}")
        status = UNMEASURED
        try:
            s.finish()
        except Exception:
            pass
    except KeyboardInterrupt:
        s.notes.append("interrupted")
        status = UNMEASURED
    except Exception as exc:
        import traceback
        traceback.print_exc()
        s.notes.append(f"harness error: {exc!r}")
        status = UNMEASURED
    finally:
        teardown = s.teardown()
        signal.signal(signal.SIGTERM, old_term)
    doc = s.document(teardown)
    doc["seconds"] = round(time.time() - t_start, 1)
    os.makedirs(f"{WORK}/results", exist_ok=True)
    path = f"{WORK}/results/{part}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=1, sort_keys=True, default=str)
    say_summary(doc)
    say(BEGIN)
    say(path)
    say(END)
    if not (teardown.get("config") or {}).get("ok"):
        say("hotkeys-input: THE ORIGINAL CONFIG WAS NOT VERIFIED BACK IN PLACE -- see the backup at " + BACKUP)
        return RESTORE_FAILED
    bad_inv = [i for i in doc["invariants"] if not i["ok"]]
    if bad_inv:
        for i in bad_inv:
            say(f"hotkeys-input: INVARIANT BROKE: {i['name']}: {i['detail']}")
        status = max(status, FINDINGS)
    unexpected = [r for r in doc["results"] if r.get("status") == "unexpected"]
    if part != "selftest" and unexpected and status == OK:
        status = FINDINGS
    return status


def say_summary(doc):
    rs = doc["results"]
    say(f"hotkeys-input: {doc['part']}: {len(rs)} result(s), "
        f"{sum(1 for r in rs if r.get('status') == 'pass')} as expected, "
        f"{sum(1 for r in rs if r.get('status') == 'unexpected')} unexpected, "
        f"{sum(1 for r in rs if r.get('status') == 'skipped')} skipped; {doc.get('seconds')} s")
    for r in rs:
        if r.get("status") == "unexpected":
            say(f"  UNEXPECTED {r['id']}: delivered={r.get('delivered')} effect={r.get('effect_observed')} "
                f"(expected {r.get('effect_expected')}) commands={r.get('commands_seen')} {r.get('detail', '')}")
    for n in doc.get("notes", []):
        say(f"  note: {n}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--offline", action="store_true", help="selftest: the offline half only")
    ap.add_argument("--part", choices=PARTS + SUBPARTS + ("selftest",))
    ap.add_argument("--compare", nargs=2, metavar=("BASE", "CURRENT"))
    ap.add_argument("--write-fixture", action="store_true", help="regenerate fixtures/all-actions.keys.toml")
    ap.add_argument("--import", dest="import_result", metavar="GUEST_PATH",
                    help="keep a result a by-hand vm-exec run printed, as --baseline would")
    ap.add_argument("--via-cli", action="store_true",
                    help="calibration: `rift execute` in place of each key (the actions part); kept as "
                         "baseline/<version>/calibration-actions.json")
    args = ap.parse_args()
    if IN_GUEST:
        if args.selftest:
            args.part = "selftest"
        return guest_main(args)
    if not (args.baseline or args.check or args.selftest or args.compare or args.write_fixture or
            args.import_result):
        ap.error("on the host give --baseline, --check, --selftest, --compare, --import or --write-fixture")
    return host_main(args)


if __name__ == "__main__":
    sys.exit(main())
