#!/usr/bin/env python3
"""Generate the config-compat fixture matrix.

    harness/config-compat/generate.py            # rewrite fixtures/generated and the default examples
    harness/config-compat/generate.py --dev      # also re-copy the developer's two configs

The fixtures are committed and only change when this is re-run, which is the
point: after the upstream merge they are the same input, read by a different
build. `fixtures/dev/` holds the developer's host and guest configs verbatim,
`fixtures/default/` the fork's rift.default.toml and one copy per commented-out
example in it, uncommented, and `fixtures/generated/` everything below.

Every generated fixture is one change against a base fixture, named in its
header, and the dump keeps only what that change did to the effective config
as the same build reads it. The header also says what the fixture exercises
and what this generator expected of the build that produced the first
baseline; `run.py --baseline` lists every fixture whose outcome differed from
that expectation, which is how documented forms that never worked surface.
"""
import argparse
import difflib
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FIXTURES = HERE / "fixtures"
GENERATED = FIXTURES / "generated"
DEFAULTS = FIXTURES / "default"
DEV = FIXTURES / "dev"

HOST_CONFIG = Path.home() / ".config/rift/config.toml"
GUEST_CONFIG = "~/.config/rift/config.toml"

MINIMAL = "generated/_base/minimal"

# ------------------------------------------------------------------ schema
#
# Every key the fork's config.rs declares, by the table it lives in, with the
# values worth feeding it. `valid` values are written as TOML; `bad_type` is a
# value of the wrong TOML type; `variants` makes the key an enum and adds an
# unknown variant; `invalid` values parse but fail `Config::validate`, and
# `reject` values fail to parse for a reason other than their type.
#
# The defaults this mirrors are config.rs's serde defaults. Where a struct's
# `Default` disagrees with them, the `_base` fixture for its table shows it.

ANIMATION_EASINGS = [
    "ease_in_out", "linear", "ease_in_sine", "ease_out_sine", "ease_in_out_sine",
    "ease_in_quad", "ease_out_quad", "ease_in_out_quad", "ease_in_cubic", "ease_out_cubic",
    "ease_in_out_cubic", "ease_in_quart", "ease_out_quart", "ease_in_out_quart",
    "ease_in_quint", "ease_out_quint", "ease_in_out_quint", "ease_in_expo", "ease_out_expo",
    "ease_in_out_expo", "ease_in_circ", "ease_out_circ", "ease_in_out_circ",
]
LAYOUT_MODES = ["traditional", "bsp", "stack", "master_stack", "scrolling", "floating"]
INSERTION = ["next_to_selection", "end_of_tree"]


def k(name, **spec):
    spec["name"] = name
    return spec


BOOL = dict(valid=["true", "false"], bad_type=['"yes"'])
STRINGS = dict(valid=["[]", '["com.example.One", "com.example.Two"]'], bad_type=['"com.example.One"'])

SCHEMA = {
    "settings": [
        k("animate", **BOOL),
        k("animation_duration", valid=["0.15", "0", "2"], bad_type=['"fast"'], invalid=["-0.5"]),
        k("animation_fps", valid=["60.0", "120"], bad_type=['"smooth"'], invalid=["0.0", "-1.0"]),
        k("animation_easing", variants=ANIMATION_EASINGS, bad_type=["1"]),
        k("default_disable", **BOOL),
        k("mouse_follows_focus", **BOOL),
        k("mouse_hides_on_focus", **BOOL),
        k("focus_follows_mouse", **BOOL),
        k("focus_follows_mouse_disable_hotkey",
          valid=['"Fn"', '"Ctrl"', '"Ctrl + Alt"', '"Ctrl + A"', '"AltRight"',
                 '{ key_code = "Fn" }', '{ modifiers = 12 }', '{ modifiers = 48, key_code = "KeyA" }'],
          bad_type=["1"], reject=['"Hyper"', '""', '"Ctrl + Nope"', "{}"]),
        k("auto_focus_blacklist", **STRINGS),
        k("mouse_follows_focus_blacklist",
          valid=["[]", '["pl.maketheweb.cleanshotx"]'], bad_type=['"pl.maketheweb.cleanshotx"']),
        k("space_switch_method", variants=["auto", "gesture", "scripting_addition"], bad_type=["true"],
          reject=['"Auto"', '"sa"']),
        k("space_target", variants=["pointer", "focus"], bad_type=["1"]),
        k("restore_display_layouts", **BOOL),
        k("displaced_windows", variants=["spaces", "float", "tile"], bad_type=["false"],
          reject=['"Spaces"']),
        k("run_on_start",
          valid=["[]", '["sudo rift sa load"]',
                 '["/bin/echo one", "rift subscribe cli --event workspace_changed --command true"]'],
          bad_type=['"sudo rift sa load"', "[1]"]),
        k("hot_reload", **BOOL),
    ],
    "settings.space_switch_animation": [
        k("enabled", **BOOL),
        k("duration_ms", valid=["200", "0", "1000"], bad_type=["200.5", '"200"'], reject=["-1"]),
        k("easing",
          variants=["linear", "ease", "ease-in", "ease-out", "ease-in-out", "apple-default"],
          valid=["[0.25, 0.1, 0.25, 1.0]", "[0, 0, 1, 1]", "[0.5, -2.0, 0.5, 3.0]"],
          bad_type=["1"], invalid=["[1.5, 0.0, 0.5, 1.0]", "[0.5, 0.0, -0.1, 1.0]"],
          reject=["[0.1, 0.2]", '"ease_out"', "[0.1, 0.2, 0.3, 0.4, 0.5]"]),
    ],
    "settings.mouse": [
        k("modifier",
          valid=['"Alt"', '"Cmd + Alt"', '"Ctrl + Alt"', '"Shift"', '"Meta"', '"AltLeft"', '"option"',
                 '"Ctrl + Alt + Shift + Cmd"'],
          bad_type=["1"], reject=['"Alt + T"', '""', '"Hyper"', '"Fn"']),
        k("action1", variants=["none", "move", "resize"], bad_type=["1"]),
        k("action2", variants=["none", "move", "resize"], bad_type=["1"]),
        k("takeover_float_drags", **BOOL),
        k("edge_resize", **BOOL),
        k("edge_grab_px", valid=["12.0", "0"], bad_type=['"wide"']),
    ],
    "settings.layout": [
        k("window_insertion_point", variants=INSERTION, bad_type=["1"]),
        k("mode", variants=LAYOUT_MODES, bad_type=["1"], reject=['"BSP"', '"master-stack"', '"grid"']),
        k("directional_focus_skips_floating", **BOOL),
        k("move_across_displays", **BOOL),
        k("external_docks", valid=["[]", '["com.ejbills.DockDoorPro"]', '["com.example.Dock"]'],
          bad_type=['"com.ejbills.DockDoorPro"']),
    ],
    "settings.layout.traditional": [
        k("window_insertion_point", variants=INSERTION, bad_type=["1"]),
        k("equalize_nodes", **BOOL),
    ],
    "settings.layout.bsp": [
        k("window_insertion_point", variants=INSERTION, bad_type=["1"]),
    ],
    "settings.layout.stack": [
        k("window_insertion_point", variants=INSERTION, bad_type=["1"]),
        k("stack_offset", valid=["0.0", "30", "200.0"], bad_type=['"wide"'], invalid=["-1.0"]),
        k("default_orientation", variants=["perpendicular", "same", "horizontal", "vertical"],
          bad_type=["1"]),
    ],
    "settings.layout.master_stack": [
        k("window_insertion_point", variants=INSERTION, bad_type=["1"]),
        k("master_ratio", valid=["0.5", "0.05", "0.95"], bad_type=['"half"'], invalid=["0.99", "0.0"]),
        k("master_count", valid=["2", "1"], bad_type=["1.5"], invalid=["0"], reject=["-1"]),
        k("master_side", variants=["left", "right", "top", "bottom"], bad_type=["1"]),
        k("new_window_placement", variants=["master", "stack", "focused"], bad_type=["1"]),
        k("master_arrangement", variants=["horizontal", "vertical"], bad_type=["1"]),
        k("stack_arrangement", variants=["horizontal", "vertical"], bad_type=["1"]),
    ],
    "settings.layout.gaps.outer": [
        k(side, valid=["5", "5.5", "0"], bad_type=['"5"'], invalid=["-1"])
        for side in ["top", "left", "bottom", "right"]
    ],
    "settings.layout.gaps.inner": [
        k(axis, valid=["5", "2.5"], bad_type=['"5"'], invalid=["-1"])
        for axis in ["horizontal", "vertical"]
    ],
    "settings.layout.scrolling": [
        k("window_insertion_point", variants=INSERTION, bad_type=["1"]),
        k("animate", **BOOL),
        k("column_width_ratio", valid=["0.5", "0.9"], bad_type=['"wide"'], invalid=["1.5", "0.1"]),
        k("min_column_width_ratio", valid=["0.2", "0.7"], bad_type=['"narrow"'], invalid=["-0.1", "0.8"]),
        k("max_column_width_ratio", valid=["1.0", "0.7"], bad_type=['"wide"'], invalid=["1.2", "0.5"]),
        k("alignment", variants=["left", "center", "right"], bad_type=["1"]),
        k("focus_navigation_style", variants=["niri", "anchored"], bad_type=["1"]),
    ],
    "settings.layout.scrolling.gestures": [
        k("enabled", **BOOL),
        k("invert_horizontal", **BOOL),
        k("vertical_tolerance", valid=["0.2", "40.0"], bad_type=['"loose"'], invalid=["-0.1"]),
        k("fingers", valid=["4", "2"], bad_type=["3.5"], reject=["-3"]),
        k("distance_pct", valid=["0.15"], bad_type=['"far"']),
        k("propagate_to_workspace_swipe", **BOOL),
        k("workspace_switch_threshold", valid=["0.3"], bad_type=['"high"']),
    ],
    "settings.ui.menu_bar": [
        k("enabled", **BOOL),
        k("show_empty", **BOOL),
        k("mode", variants=["all", "active"], bad_type=["1"]),
        k("active_label", variants=["index", "name"], bad_type=["1"]),
        k("display_style", variants=["layout", "label"], bad_type=["1"]),
        k("layout_folder", valid=['"~/layouts"', '"/tmp/rift-layouts"', '"relative/layouts"'],
          bad_type=["1"]),
    ],
    "settings.ui.stack_line": [
        k("enabled", **BOOL),
        k("hover", variants=["click", "hover"], bad_type=["1"]),
        k("thickness", valid=["4.0", "0"], bad_type=['"thick"']),
        k("horiz_placement", variants=["top", "bottom"], bad_type=["1"]),
        k("vert_placement", variants=["left", "right"], bad_type=["1"]),
        k("spacing", valid=["3.0"], bad_type=['"tight"']),
    ],
    "settings.ui.mission_control": [
        k("enabled", **BOOL),
        k("fade_enabled", **BOOL),
        k("fade_duration_ms", valid=["250.0", "0"], bad_type=['"slow"']),
    ],
    "settings.ui.drop_overlay": [
        k("enabled", **BOOL),
        k("corner_radius", valid=["12.0", "0"], bad_type=['"round"']),
        k("clear_style", **BOOL),
        k("tint", valid=["[0.0, 0.48, 1.0, 0.28]", "[1, 1, 1, 0]"], bad_type=['"blue"'],
          reject=["[0.0, 0.48, 1.0]"], too_long=["[0.0, 0.48, 1.0, 0.28, 1.0]"]),
        k("follow_rate", valid=["1.0", "0.1"], bad_type=['"fast"']),
    ],
    "settings.ui.tile_halo": [
        k("enabled", **BOOL),
        k("on_float", **BOOL),
        k("on_open", **BOOL),
        k("grow", valid=["0", "20.0"], bad_type=['"big"']),
        k("thickness", valid=["2.0"], bad_type=['"thin"']),
        k("corner_radius", valid=["10.0"], bad_type=['"round"']),
        k("duration_ms", valid=["600.0", "100"], bad_type=['"long"']),
        k("tile_color", valid=["[0.0, 0.48, 1.0]", "[1, 0, 0]"], bad_type=['"accent"'],
          reject=["[0.0, 0.48]"], too_long=["[0.0, 0.48, 1.0, 1.0]"]),
        k("float_color", valid=["[0.62, 0.65, 0.70]"], bad_type=['"grey"'], reject=["[0.5]"]),
        k("stack_depth", **BOOL),
    ],
    "settings.gestures": [
        k("enabled", **BOOL),
        k("consume_dock_swipe", **BOOL),
        k("invert_horizontal_swipe", **BOOL),
        k("swipe_vertical_tolerance", valid=["0.2", "40.0"], bad_type=['"loose"'], invalid=["-1.0"]),
        k("skip_empty", **BOOL),
        k("fingers", valid=["4"], bad_type=["3.5"], reject=["-1"]),
        k("distance_pct", valid=["0.2"], bad_type=['"far"']),
        k("haptics_enabled", **BOOL),
        k("haptic_pattern", variants=["generic", "alignment", "level_change"], bad_type=["1"]),
    ],
    "settings.window_snapping": [
        k("drag_swap_fraction", valid=["0.5", "0.0", "1.0"], bad_type=['"half"']),
    ],
    "settings.layout_restore": [
        k("on_start", **BOOL),
        k("max_age_secs", valid=["0", "600"], bad_type=["1.5", '"2m"'], reject=["-1"]),
        k("autosave_secs", valid=["0", "30"], bad_type=["1.5"], reject=["-1"]),
    ],
    "virtual_workspaces": [
        k("enabled", **BOOL),
        k("default_workspace_count", valid=["9", "128"], bad_type=['"four"', "4.0"],
          invalid=["0", "129", "1", "3"], reject=["-1"]),
        k("auto_assign_windows", **BOOL),
        k("preserve_focus_per_workspace", **BOOL),
        k("workspace_auto_back_and_forth", **BOOL),
        k("prevent_wrapping", **BOOL),
        k("workspace_names", valid=["[]", '["one"]', '["a", "b", "c", "d"]'], bad_type=['"one"', "[1]"],
          invalid=['["a", "b", "c", "d", "e"]']),
        k("default_workspace", valid=["0", "3"], bad_type=['"first"'], invalid=["4"], reject=["-1"]),
        k("reapply_app_rules_on_title_change", **BOOL),
    ],
}

# Tables whose keys are not plain settings and get their own groups below, but
# which still need a base and the unknown-key probes.
EXTRA_TABLES = [
    "settings.layout.gaps",
    "settings.ui",
    "modifier_combinations",
]

# ---------------------------------------------------------------- fixtures

FIXTURE_LIST = []


def table_header_lines(table):
    return [] if table in ("", "settings", "keys") else [f"[{table}]"]


def render(settings=(), keys=(), tables=(), root=(), raw_tail=""):
    """A config with the two tables the fork requires, plus `tables`.

    `tables` is a sequence of (header, lines); a header of None appends the
    lines verbatim, for array-of-tables and other shapes a header cannot say.
    """
    out = list(root)
    if root:
        out.append("")
    out.append("[settings]")
    out.extend(settings)
    out.append("")
    out.append("[keys]")
    out.extend(keys)
    for header, lines in tables:
        out.append("")
        if header is not None:
            out.append(f"[{header}]")
        out.extend(lines)
    text = "\n".join(out) + "\n"
    return text + raw_tail


def add(fid, text, *, base, group, case, expect, key="", note="", finding="", finding_check=""):
    header = [
        "# config-compat fixture, written by harness/config-compat/generate.py -- do not edit",
        f"# id: {fid}",
        f"# group: {group}",
    ]
    if key:
        header.append(f"# key: {key}")
    header.append(f"# case: {case}")
    header.append(f"# expect: {expect}")
    if base:
        header.append(f"# base: {base}")
    if finding:
        header.append(f"# finding: {finding}")
    if finding_check:
        header.append(f"# finding-check: {finding_check}")
    for line in note.splitlines():
        header.append(f"# note: {line}" if line else "#")
    FIXTURE_LIST.append((fid, "\n".join(header) + "\n" + text))


def base_id(table):
    if table in ("", "settings", "keys"):
        return MINIMAL
    return f"generated/_base/{table}"


def parent_table(table):
    if "." not in table:
        return ""
    return table.rsplit(".", 1)[0]


def all_tables():
    tables = set(SCHEMA) | set(EXTRA_TABLES)
    # Every ancestor gets a base too, so a nested base differs from its parent
    # by the one header it adds.
    for table in list(tables):
        while "." in table:
            table = parent_table(table)
            tables.add(table)
    tables.discard("settings")
    return sorted(tables, key=lambda t: (t.count("."), t))


def with_table(table, lines):
    """A fixture body that puts `lines` in `table`, on top of that table's base."""
    if table in ("", "settings"):
        return render(settings=lines)
    return render(tables=[(table, lines)])


def gen_bases():
    add(MINIMAL, render(), base="", group="base", case="minimal", expect="accepted",
        note="The smallest config this fork accepts: the two tables it requires, empty.\n"
             "Every other generated fixture is a change against this or a base below it.")
    for table in all_tables():
        parent = parent_table(table)
        add(base_id(table), with_table(table, []), base=base_id(parent), group="base",
            case="section-present", expect="accepted", key=table,
            note=f"[{table}] present and empty. Its delta against its parent is what a\n"
                 "table's presence alone changes: serde's per-field defaults against the\n"
                 "struct's Default, which config.rs does not keep in step everywhere.",
            finding="a table's defaults depend on whether its header is present at all: the struct's "
                    "Default and its serde field defaults disagree",
            finding_check="effective_delta")


def slug(value):
    keep = []
    for ch in value.strip('"'):
        keep.append(ch if ch.isalnum() or ch in "-_." else "_")
    text = "".join(keep).strip("_") or "empty"
    return text[:40]


HOTKEY_SPEC_TRIP = ("a config that sets focus_follows_mouse_disable_hotkey cannot take a `config set`, and "
                    "`config save` writes a file that does not read back: HotkeySpec serialises in a "
                    "shape its own deserialiser refuses")


def gen_keys():
    for table, keys in SCHEMA.items():
        for spec in keys:
            name = spec["name"]
            path = f"{table}.{name}"
            where = f"generated/key/{path}"
            base = base_id(table)

            used = set()

            def one(case, value, expect, note="", finding="", finding_check=""):
                # Two values can slug alike ("" and {} are both empty); the
                # second gets a number rather than overwriting the first.
                stem, n = case, 2
                while case in used:
                    case, n = f"{stem}-{n}", n + 1
                used.add(case)
                body = with_table(table, [f"{name} = {value}"])
                if path == "settings.focus_follows_mouse_disable_hotkey" and expect == "accepted":
                    finding, finding_check = HOTKEY_SPEC_TRIP, "json_round_trip"
                add(f"{where}/{case}", body, base=base, group="key", case=case.split("-")[0],
                    expect=expect, key=path, note=note or f"{path} = {value}", finding=finding,
                    finding_check=finding_check)

            for value in spec.get("variants", []):
                one(f"valid-{slug(value)}", f'"{value}"', "accepted")
            for value in spec.get("valid", []):
                one(f"valid-{slug(value)}", value, "accepted")
            for value in spec.get("bad_type", []):
                one(f"bad_type-{slug(value)}", value, "rejected")
            if spec.get("variants"):
                one("bad_variant", '"zz_no_such_variant"', "rejected")
            for value in spec.get("invalid", []):
                one(f"invalid-{slug(value)}", value, "invalid",
                    note=f"{path} = {value}: parses, but Config::validate should object")
            for value in spec.get("reject", []):
                one(f"reject-{slug(value)}", value, "rejected")
            for value in spec.get("too_long", []):
                one(f"too_long-{slug(value)}", value, "accepted",
                    note=f"{path} = {value}: a fixed-size array given an extra element",
                    finding="a fixed-size array given too many elements keeps the first ones and drops "
                            "the rest without a word")


def gen_interplay():
    """Values that are only wrong, or only right, together."""
    group = "interplay"
    add("generated/interplay/space_switch_animation-enabled-zero-duration",
        with_table("settings.space_switch_animation", ["enabled = true", "duration_ms = 0"]),
        base=base_id("settings.space_switch_animation"), group=group, case="invalid",
        expect="invalid", key="settings.space_switch_animation.duration_ms",
        note="0 would hand the animation back to Dock, so validate refuses it when enabled")
    add("generated/interplay/scrolling-min-above-max",
        with_table("settings.layout.scrolling",
                   ["min_column_width_ratio = 0.8", "max_column_width_ratio = 0.4",
                    "column_width_ratio = 0.6"]),
        base=base_id("settings.layout.scrolling"), group=group, case="invalid", expect="invalid",
        key="settings.layout.scrolling.min_column_width_ratio")
    add("generated/interplay/workspaces-names-beyond-count",
        with_table("virtual_workspaces", ["default_workspace_count = 2", 'workspace_names = ["a", "b", "c"]']),
        base=base_id("virtual_workspaces"), group=group, case="invalid", expect="invalid",
        key="virtual_workspaces.workspace_names")
    add("generated/interplay/workspaces-default-beyond-count",
        with_table("virtual_workspaces", ["default_workspace_count = 2", "default_workspace = 2"]),
        base=base_id("virtual_workspaces"), group=group, case="invalid", expect="invalid",
        key="virtual_workspaces.default_workspace")
    add("generated/interplay/workspaces-one-like-the-developer",
        with_table("virtual_workspaces",
                   ["default_workspace_count = 1", 'workspace_names = ["1"]', "default_workspace = 0"]),
        base=base_id("virtual_workspaces"), group=group, case="valid", expect="accepted",
        key="virtual_workspaces.default_workspace_count",
        note="One workspace per macOS space, the shape the developer's config uses")
    add("generated/interplay/prevent_wrapping_around-alias",
        with_table("virtual_workspaces", ["prevent_wrapping_around = true"]),
        base=base_id("virtual_workspaces"), group=group, case="valid", expect="accepted",
        key="virtual_workspaces.prevent_wrapping", note="the alias config.rs accepts")
    add("generated/interplay/prevent_wrapping-and-alias",
        with_table("virtual_workspaces", ["prevent_wrapping = true", "prevent_wrapping_around = false"]),
        base=base_id("virtual_workspaces"), group=group, case="reject", expect="rejected",
        key="virtual_workspaces.prevent_wrapping", note="the key and its alias together")
    add("generated/interplay/mouse-modifier-with-actions",
        with_table("settings.mouse", ['modifier = "Cmd + Alt"', 'action1 = "move"', 'action2 = "resize"']),
        base=base_id("settings.mouse"), group=group, case="valid", expect="accepted",
        key="settings.mouse.modifier", note="the developer's modifier-drag block")
    add("generated/interplay/layout-mode-with-every-table",
        render(tables=[("settings.layout", ['mode = "master_stack"']),
                       ("settings.layout.master_stack", ["master_ratio = 0.7", "master_count = 2"]),
                       ("settings.layout.scrolling", ["column_width_ratio = 0.6"]),
                       ("settings.layout.stack", ["stack_offset = 10"])]),
        base=base_id("settings.layout"), group=group, case="valid", expect="accepted",
        key="settings.layout.mode")
    add("generated/interplay/insertion-point-global-and-per-layout",
        render(tables=[("settings.layout", ['window_insertion_point = "end_of_tree"']),
                       ("settings.layout.traditional", ['window_insertion_point = "next_to_selection"'])]),
        base=base_id("settings.layout"), group=group, case="valid", expect="accepted",
        key="settings.layout.window_insertion_point")


def gen_sections_inline():
    """Tables written as inline tables and dotted keys instead of headers."""
    group = "shape"
    add("generated/shape/settings-dotted-keys",
        render(settings=["layout.mode = \"bsp\"", "ui.tile_halo.enabled = true",
                         "layout.gaps.outer.top = 5"]),
        base=MINIMAL, group=group, case="valid", expect="accepted", key="settings.layout.mode",
        note="dotted keys inside [settings] rather than table headers")
    add("generated/shape/settings-inline-tables",
        render(settings=['mouse = { modifier = "Alt", action1 = "move" }',
                         "layout = { mode = \"stack\", gaps = { inner = { horizontal = 3, vertical = 3 } } }"]),
        base=MINIMAL, group=group, case="valid", expect="accepted", key="settings.mouse",
        note="whole tables as inline tables")
    add("generated/shape/top-level-dotted",
        "settings.animate = true\nkeys = {}\n",
        base=MINIMAL, group=group, case="valid", expect="accepted", key="settings.animate",
        note="no headers at all")
    add("generated/shape/crlf",
        render(settings=["animate = true"]).replace("\n", "\r\n"),
        base=MINIMAL, group=group, case="valid", expect="accepted", key="settings.animate",
        note="Windows line endings")
    add("generated/shape/bom",
        "\ufeff" + render(settings=["animate = true"]),
        base=MINIMAL, group=group, case="valid", expect="rejected", key="settings.animate",
        note="a UTF-8 byte order mark before the first table, as some editors save one",
        finding="a UTF-8 byte order mark makes the whole file unreadable, so rift starts on the defaults")
    add("generated/shape/no-trailing-newline",
        render(settings=["animate = true"]).rstrip("\n") + "\n" + "[virtual_workspaces]\nenabled = true",
        base=MINIMAL, group=group, case="valid", expect="accepted", key="virtual_workspaces.enabled")
    add("generated/shape/integer-for-float",
        with_table("settings.layout.gaps.outer", ["top = 5", "left = 5", "bottom = 5", "right = 5"]),
        base=base_id("settings.layout.gaps.outer"), group=group, case="valid", expect="accepted",
        key="settings.layout.gaps.outer.top", note="integer literals for f64 fields, as the developer writes gaps")


def gen_structure():
    group = "structure"
    add("generated/structure/empty-file", "", base="", group=group, case="reject", expect="rejected",
        note="no [settings] and no [keys]")
    add("generated/structure/settings-only", "[settings]\n", base="", group=group, case="reject",
        expect="rejected", note="[keys] is required by this fork")
    add("generated/structure/keys-only", "[keys]\n", base="", group=group, case="reject",
        expect="rejected", note="[settings] is required by this fork")
    add("generated/structure/all-tables-empty",
        render(tables=[("virtual_workspaces", []), ("modifier_combinations", [])]),
        base=MINIMAL, group=group, case="valid", expect="accepted")
    add("generated/structure/syntax-missing-value", render(settings=["animate ="]), base="",
        group=group, case="syntax", expect="rejected")
    add("generated/structure/syntax-unterminated-string", render(settings=['run_on_start = ["oops]']),
        base="", group=group, case="syntax", expect="rejected")
    add("generated/structure/syntax-duplicate-key", render(settings=["animate = true", "animate = false"]),
        base="", group=group, case="syntax", expect="rejected")
    add("generated/structure/syntax-duplicate-table", render() + "\n[settings]\nanimate = true\n",
        base="", group=group, case="syntax", expect="rejected")
    add("generated/structure/settings-not-a-table", "settings = 1\n\n[keys]\n", base="", group=group,
        case="bad_type", expect="rejected")
    add("generated/structure/keys-not-a-table", "keys = []\n\n[settings]\n", base="", group=group,
        case="bad_type", expect="rejected")
    add("generated/structure/virtual_workspaces-not-a-table",
        "virtual_workspaces = true\n" + render(), base="", group=group, case="bad_type", expect="rejected")
    add("generated/structure/garbage", "this is not toml\n", base="", group=group, case="syntax",
        expect="rejected")


# The tables whose struct flattens BaseLayoutSettings into itself. serde
# reads a flattened struct through a buffer, and the "unknown field" error that
# comes out of it carries the span of the whole table rather than of the key.
# The fork's repair cuts that span -- the table's header line -- and the keys
# under it fall into whichever table precedes it in the file.
FLATTENED = {
    "settings.layout", "settings.layout.traditional", "settings.layout.bsp", "settings.layout.stack",
    "settings.layout.master_stack", "settings.layout.scrolling",
}
HEADER_CUT = ("an unknown key in a table that flattens BaseLayoutSettings makes the repair cut the "
              "table's header, not the key")
# ScrollingGestureSettings is the one struct without deny_unknown_fields.
SILENT = {"settings.layout.scrolling.gestures"}
SILENT_NOTE = "ScrollingGestureSettings has no deny_unknown_fields: unknown keys are ignored without a word"


# Where each table level's unknown-key probes go. "root" is the document
# itself; [keys] is left out, since an unknown name there is a hotkey, and so
# is [modifier_combinations], where every name is a combination.
def gen_unknown():
    group = "unknown"
    levels = ["", "settings"] + [table for table in all_tables() if table != "modifier_combinations"]
    for table in levels:
        label = table or "root"
        where = f"generated/unknown/{label}"
        base = base_id(table)
        key = f"{table}.zz_unknown_key" if table else "zz_unknown_key"

        def body(lines):
            if table == "":
                return render(root=lines)
            return with_table(table, lines)

        if table in FLATTENED:
            dropped, finding = "rejected", HEADER_CUT
        elif table in SILENT:
            dropped, finding = "accepted", SILENT_NOTE
        else:
            dropped, finding = "dropped", ""
        add(f"{where}/line", body(["zz_unknown_key = 1"]), base=base, group=group, case="unknown-line",
            expect=dropped, key=key, note="an unknown key on a line of its own", finding=finding)
        add(f"{where}/multiline", body(["zz_unknown_key = [", "  1,", "  2,", "]"]), base=base,
            group=group, case="unknown-multiline", expect=dropped, key=key,
            note="an unknown key whose value spans lines", finding=finding)
        add(f"{where}/dotted", body(["zz_unknown_key.part = 1"]), base=base, group=group,
            case="unknown-dotted", expect=dropped, key=key, finding=finding,
            note="an unknown dotted key whose first segment is the unknown one, so it starts its line")
        header = f"{table}.zz_unknown_table" if table else "zz_unknown_table"
        add(f"{where}/header", body([]) + f"\n[{header}]\nsetting = 1\n", base=base, group=group,
            case="unknown-header", expect="accepted" if table in SILENT else "rejected", key=header,
            note="an unknown table, opened with a header: a header line cannot be cut",
            finding=SILENT_NOTE if table in SILENT else "")
        add(f"{where}/inline", body(["zz_unknown_key = { a = 1, b = 2 }"]), base=base, group=group,
            case="unknown-inline", expect=dropped, key=key, finding=finding,
            note="an unknown key whose value is an inline table")
    add("generated/unknown/settings/dotted-known-parent", render(settings=["ui.zz_unknown_key = 1"]),
        base=MINIMAL, group=group, case="unknown-dotted", expect="rejected", key="settings.ui.zz_unknown_key",
        note="a dotted key whose unknown segment is not the first: the error span is mid-line,\n"
             "so the line cannot be cut and the whole file is refused")
    add("generated/unknown/settings.layout/line-after-settings",
        "[settings]\n\n[settings.layout]\nzz_unknown_key = 1\n\n[keys]\n",
        base=MINIMAL, group=group, case="unknown-line", expect="dropped", key="settings.layout.zz_unknown_key",
        finding=HEADER_CUT,
        note="The same unknown key with [settings] right above the header: the cut header\n"
             "lets zz_unknown_key fall into [settings], where it is cut again. The warning\n"
             "names both cuts, and the first is not a key.")
    add("generated/unknown/modifier_combinations/string",
        with_table("modifier_combinations", ['zz_unknown_key = "Alt"']),
        base=base_id("modifier_combinations"), group=group, case="unknown-line", expect="accepted",
        key="modifier_combinations.zz_unknown_key", note="any name is a combination")
    add("generated/unknown/modifier_combinations/not-a-string",
        with_table("modifier_combinations", ["zz_unknown_key = 1"]),
        base=base_id("modifier_combinations"), group=group, case="unknown-line", expect="rejected",
        key="modifier_combinations.zz_unknown_key", note="a combination's value must be a string")
    add("generated/unknown/settings/typo", render(settings=["animat = true"]), base=MINIMAL,
        group=group, case="unknown-line", expect="dropped", key="settings.animat",
        note="a typo of `animate`: dropped like any other unknown key, so the setting silently\n"
             "keeps its default")
    add("generated/unknown/settings/trailing-comment",
        render(settings=["zz_unknown_key = 1 # a comment"]), base=MINIMAL, group=group,
        case="unknown-line", expect="dropped", key="settings.zz_unknown_key")
    add("generated/unknown/settings/multiline-string",
        render(settings=['zz_unknown_key = """', "line one", "line two", '"""']), base=MINIMAL,
        group=group, case="unknown-multiline", expect="dropped", key="settings.zz_unknown_key")
    add("generated/unknown/settings/last-line-no-newline",
        render(tables=[("virtual_workspaces", [])]) + "zz_unknown_key = 1",
        base=base_id("virtual_workspaces"), group=group, case="unknown-line", expect="dropped",
        key="virtual_workspaces.zz_unknown_key", note="the cut has to run to the end of the file")
    many = [f"zz_unknown_{n:02d} = {n}" for n in range(16)]
    add("generated/unknown/settings/sixteen", render(settings=many), base=MINIMAL, group=group,
        case="unknown-limit", expect="dropped", key="settings.zz_unknown_00",
        note="MAX_UNKNOWN_KEYS: sixteen are dropped")
    add("generated/unknown/settings/seventeen", render(settings=many + ["zz_unknown_16 = 16"]),
        base=MINIMAL, group=group, case="unknown-limit", expect="rejected", key="settings.zz_unknown_16",
        note="MAX_UNKNOWN_KEYS: the seventeenth is an error")
    add("generated/unknown/settings/spread-over-tables",
        render(settings=["zz_one = 1"], tables=[("settings.ui", ["zz_two = 2"]),
                                                ("virtual_workspaces", ["zz_three = 3"])]),
        base=MINIMAL, group=group, case="unknown-line", expect="dropped", key="settings.zz_one",
        note="three unknown keys in three tables, one parse")
    add("generated/unknown/settings/with-legacy-resize",
        render(settings=["zz_unknown_key = 1"], keys=['"Alt + Equal" = "resize_window_grow"']),
        base=MINIMAL, group=group, case="unknown-line", expect="dropped", key="settings.zz_unknown_key",
        note="both repairs in one parse: the unknown key is cut first, then the legacy binding\n"
             "is rewritten through toml::Value")


# Keys that exist only in upstream v0.8.6's schema, written the way its
# rift.default.toml writes them. Today they are dropped or rejected; after the
# merge they should read. Either way the change is one to review.
def gen_upstream_keys():
    group = "upstream"
    cases = [
        ("horizontal_mouse_warp", render(settings=['horizontal_mouse_warp = "top-to-bottom"']),
         MINIMAL, "settings.horizontal_mouse_warp", "dropped"),
        ("drag_drop-header", render(tables=[("settings.drag_drop",
                                             ["enabled = true", 'modifier = "fn"', 'action1 = "move"',
                                              'drop_action = "swap"', "drop_zone_fraction = 0.25",
                                              "preview = true"])]),
         MINIMAL, "settings.drag_drop", "rejected"),
        ("virtual_workspaces-mode", with_table("virtual_workspaces", ['mode = "per_display"']),
         base_id("virtual_workspaces"), "virtual_workspaces.mode", "dropped"),
        ("binding_modes", render() + '\n[binding_modes.resize]\n"Escape" = { binding_mode = "default" }\n',
         MINIMAL, "binding_modes", "rejected"),
        ("menu_bar-show_binding_mode", with_table("settings.ui.menu_bar", ["show_binding_mode = true"]),
         base_id("settings.ui.menu_bar"), "settings.ui.menu_bar.show_binding_mode", "dropped"),
        ("menu_bar-show_fullscreen_indicator",
         with_table("settings.ui.menu_bar", ["show_fullscreen_indicator = false"]),
         base_id("settings.ui.menu_bar"), "settings.ui.menu_bar.show_fullscreen_indicator", "dropped"),
        ("bsp-single_window_aspect_ratio", with_table("settings.layout.bsp", ["single_window_aspect_ratio = 1.5"]),
         base_id("settings.layout.bsp"), "settings.layout.bsp.single_window_aspect_ratio", "rejected"),
        ("scrolling-preset_column_widths",
         with_table("settings.layout.scrolling", ["preset_column_widths = [0.5, 0.7]"]),
         base_id("settings.layout.scrolling"), "settings.layout.scrolling.preset_column_widths", "rejected"),
        ("mission_control-activate_on_hotkey_release",
         with_table("settings.ui.mission_control", ["activate_on_hotkey_release = false"]),
         base_id("settings.ui.mission_control"),
         "settings.ui.mission_control.activate_on_hotkey_release", "dropped"),
        ("app_rule-window_tags",
         with_table("virtual_workspaces", ['app_rules = [{ app_id = "com.example.App", window_tags = 1 }]']),
         base_id("virtual_workspaces"), "virtual_workspaces.app_rules[].window_tags", "rejected"),
        ("workspace_rule-display",
         with_table("virtual_workspaces", ['workspace_rules = [{ workspace = 0, display = "builtin" }]']),
         base_id("virtual_workspaces"), "virtual_workspaces.workspace_rules[].display", "rejected"),
        ("action-sequence", render(keys=['"Alt + A" = ["toggle_stack", "balance"]']),
         MINIMAL, "keys.<action sequence>", "rejected"),
        ("action-binding_mode", render(keys=['"Alt + R" = { binding_mode = "resize" }']),
         MINIMAL, "keys.binding_mode", "rejected"),
        ("action-switch_preset_column_width", render(keys=['"Alt + W" = "switch_preset_column_width"']),
         MINIMAL, "keys.switch_preset_column_width", "rejected"),
    ]
    for name, body, base, key, expect in cases:
        flattened = key.rsplit(".", 1)[0] in FLATTENED
        add(f"generated/upstream/{name}", body, base=base, group=group, case="upstream-only",
            expect=expect, key=key, note="upstream v0.8.6 has this key; this fork does not",
            finding=HEADER_CUT if flattened else "")


# ------------------------------------------------------------------ hotkeys

TWO_KEYS = "two keys in one hotkey: the last one wins without a word, so a modifier can vanish"

HOTKEYS = [
    # (fixture name, spelling, expectation, note[, finding])
    ("alt", "Alt + T", "accepted", ""),
    ("option", "Option + T", "accepted", ""),
    ("opt", "Opt + T", "rejected", "not a spelling the fork knows"),
    ("ctrl", "Ctrl + T", "accepted", ""),
    ("control", "Control + T", "accepted", ""),
    ("shift", "Shift + T", "accepted", ""),
    ("meta", "Meta + T", "accepted", ""),
    ("cmd", "Cmd + T", "accepted", ""),
    ("command", "Command + T", "accepted", ""),
    ("super", "Super + T", "rejected", ""),
    ("hyper", "Hyper + T", "rejected", ""),
    ("fn-as-modifier", "Fn + T", "accepted",
     "Fn is a key, not a modifier: two keys, and the last one wins, so this binds plain T",
     "two keys in one hotkey: the last one wins without a word, so `Fn + T` binds plain T"),
    ("alt-left", "AltLeft + T", "accepted", ""),
    ("alt-right", "AltRight + T", "accepted", ""),
    ("lalt", "LAlt + T", "accepted", ""),
    ("ralt", "RAlt + T", "accepted", ""),
    ("left-alt", "LeftAlt + T", "accepted", ""),
    ("right-alt", "RightAlt + T", "accepted", ""),
    ("alt_l", "Alt_L + T", "rejected", ""),
    ("alt-underscore-left", "Alt_Left + T", "rejected",
     "normalize_hotkey_string rewrites the word Left to ArrowLeft even inside a token,\n"
     "so Alt_Left reaches the parser as Alt_ArrowLeft"),
    ("lctrl", "LCtrl + T", "accepted", ""),
    ("control-right", "ControlRight + T", "accepted", ""),
    ("rcmd", "RCmd + T", "accepted", ""),
    ("right-command", "RightCommand + T", "accepted", ""),
    ("shift-right", "ShiftRight + T", "accepted", ""),
    ("rshift-lowercase", "rshift + t", "accepted", ""),
    ("meta-left", "MetaLeft + T", "accepted", ""),
    ("left-option", "LeftOption + T", "accepted", ""),
    ("all-four", "Ctrl + Alt + Shift + Cmd + T", "accepted", ""),
    ("lowercase", "alt + shift + t", "accepted", ""),
    ("uppercase", "ALT + SHIFT + T", "accepted", ""),
    ("no-spaces", "alt+shift+t", "accepted", ""),
    ("no-spaces-capitalised", "Alt+Shift+T", "accepted", ""),
    ("extra-spaces", "  Alt  +  Shift  +  T  ", "accepted", ""),
    ("lopsided-spaces", "Alt +T", "accepted", ""),
    ("order-shift-first", "Shift + Alt + T", "accepted", ""),
    ("key-first", "T + Alt", "accepted", "order does not matter to the parser"),
    ("duplicate-modifier", "Alt + Alt + T", "accepted", ""),
    ("hyphen-separated", "Ctrl-Alt-T", "rejected", ""),
    ("space-separated", "Ctrl Alt T", "rejected", ""),
    ("plus-only", "Alt + +", "rejected", "a + cannot be named as a key"),
    ("double-plus", "Alt ++ T", "accepted", "empty segments are skipped"),
    ("modifier-only", "Alt", "rejected", ""),
    ("modifiers-only", "Alt + Shift", "rejected", ""),
    ("sided-modifier-only", "AltLeft", "rejected", ""),
    ("empty", "", "rejected", ""),
    ("two-keys", "Alt + A + B", "accepted", "two keys: the last one wins, silently", TWO_KEYS),
    ("unknown-key", "Alt + Foo", "rejected", ""),
    ("letter-lowercase", "Alt + a", "accepted", ""),
    ("letter-uppercase", "Alt + A", "accepted", ""),
    ("digit-0", "Alt + 0", "accepted", ""),
    ("digit-5", "Alt + 5", "accepted", ""),
    ("digit-9", "Alt + 9", "accepted", ""),
    ("bare-letter", "T", "accepted", "no modifiers at all"),
    ("bare-f13", "F13", "accepted", ""),
]
HOTKEYS += [(f"f{n}", f"Alt + F{n}", "accepted", "") for n in range(1, 21)]
HOTKEYS += [
    ("f1-lowercase", "Alt + f1", "accepted", ""),
    ("f0", "Alt + F0", "rejected", ""),
    ("f21", "Alt + F21", "rejected", ""),
    ("left", "Alt + Left", "accepted", ""),
    ("right", "Alt + Right", "accepted", ""),
    ("up", "Alt + Up", "accepted", ""),
    ("down", "Alt + Down", "accepted", ""),
    ("arrow-left", "Alt + ArrowLeft", "accepted", ""),
    ("arrow-up-lowercase", "alt + arrowup", "accepted", ""),
    ("left-lowercase", "alt + left", "accepted", ""),
    ("left-uppercase", "ALT + LEFT", "accepted", ""),
    ("leftarrow", "Alt + LeftArrow", "rejected", ""),
]
for name in [
    "Tab", "Space", "Enter", "Return", "Esc", "Escape", "Backspace", "BackwardDelete", "Delete",
    "Del", "Fn", "CapsLock", "Home", "End", "PageUp", "PageDown", "Insert", "ContextMenu", "Menu",
    "VolumeUp", "AudioVolumeUp", "VolumeDown", "AudioVolumeDown", "Mute", "AudioVolumeMute", "NumLock",
    "NumpadClear", "Lang1", "Lang2", "IntlBackslash", "IntlYen", "IntlRo", "Numpad0", "Numpad9", "KP5",
    "NumpadEnter", "KPEnter", "NumpadAdd", "KPPlus", "NumpadSubtract", "KPMinus", "NumpadMultiply",
    "KPMultiply", "NumpadDivide", "NumpadDecimal", "NumpadEqual", "NumpadComma",
]:
    HOTKEYS.append((f"key-{name.lower()}", f"Ctrl + {name}", "accepted", ""))
# A modifier key's own name is always read as the modifier, so it can never be
# the key half of a string hotkey -- only of the map form.
for name in ["ShiftLeft", "ControlRight", "AltLeft", "MetaRight"]:
    HOTKEYS.append((f"key-{name.lower()}", f"Ctrl + {name}", "rejected",
                    "a modifier key's name always reads as the modifier, leaving no key"))
for name in [
    "Minus", "Hyphen", "Equal", "Equals", "Comma", "Period", "Dot", "Slash", "ForwardSlash",
    "Semicolon", "Quote", "Apostrophe", "Backquote", "Grave", "Tilde", "Backslash", "BracketLeft",
    "LeftBracket", "LeftSquareBracket", "BracketRight", "RightBracket", "RightSquareBracket",
]:
    HOTKEYS.append((f"punct-{name.lower()}", f"Alt + {name}", "accepted", ""))
for name, char in [
    ("minus", "-"), ("equal", "="), ("comma", ","), ("period", "."), ("slash", "/"),
    ("semicolon", ";"), ("quote", "'"), ("backquote", "`"), ("backslash", "\\"),
    ("bracketleft", "["), ("bracketright", "]"),
]:
    HOTKEYS.append((f"char-{name}", f"Alt + {char}", "accepted",
                    "a punctuation character, mapped through the current keyboard layout"))
HOTKEYS += [
    ("char-e-acute", "Alt + é", "rejected", "not on an ASCII-capable layout's unshifted keys"),
    ("page-up-with-space", "Alt + Page Up", "rejected", ""),
    ("numpad-lowercase", "ctrl + numpad5", "accepted", ""),
]


def toml_string(text):
    out = ['"']
    for ch in text:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def gen_hotkeys():
    for entry in HOTKEYS:
        name, spelling, expect, note = entry[:4]
        finding = entry[4] if len(entry) > 4 else ""
        add(f"generated/hotkey/{name}", render(keys=[f"{toml_string(spelling)} = \"toggle_stack\""]),
            base=MINIMAL, group="hotkey", case="valid" if expect == "accepted" else "reject",
            expect=expect, key=f"keys.{spelling}", note=note or f"hotkey spelling {spelling!r}",
            finding=finding)

    combos = [
        ("combo", ['comb1 = "Alt + Shift"'], ['"comb1 + H" = "toggle_stack"'], "accepted", ""),
        ("combo-plus-modifier", ['ca = "Ctrl + Alt"'], ['"ca + Shift + 1" = "toggle_stack"'], "accepted",
         "the developer's `ca + Shift + 1` shape"),
        ("combo-no-spaces", ['comb1 = "Alt + Shift"'], ['"comb1+H" = "toggle_stack"'], "rejected",
         "expansion looks for the combination followed by \" + \""),
        ("combo-second-position", ['comb1 = "Alt + Shift"'], ['"Ctrl + comb1 + H" = "toggle_stack"'],
         "rejected", "only a leading combination is expanded"),
        ("combo-case", ['comb1 = "Alt + Shift"'], ['"Comb1 + H" = "toggle_stack"'], "rejected", ""),
        ("combo-unused", ['comb1 = "Alt + Shift"'], [], "accepted", ""),
        ("combo-of-combo", ['comb1 = "Alt + Shift"', 'comb2 = "comb1 + Ctrl"'],
         ['"comb2 + H" = "toggle_stack"'], "rejected", "expansion is not recursive"),
        ("combo-with-key", ['comb1 = "Alt + T"'], ['"comb1 + H" = "toggle_stack"'], "accepted",
         "the combination names a key: two keys, the last one wins"),
        ("combo-sided", ['lefty = "LAlt + LShift"'], ['"lefty + H" = "toggle_stack"'], "accepted", ""),
        ("combo-bad-value", ['comb1 = "Hyper"'], ['"comb1 + H" = "toggle_stack"'], "rejected", ""),
        ("combo-bad-type", ["comb1 = 1"], ['"Alt + H" = "toggle_stack"'], "rejected", ""),
        ("combo-developer", ['sa = "Shift + Alt"', 'ca = "Ctrl + Alt"'],
         ['"sa + T" = "toggle_stack"', '"ca + Backspace" = "destroy_space"', '"sa + Space" = "balance"'],
         "accepted", "the developer's two combinations"),
    ]
    for name, combo_lines, key_lines, expect, note in combos:
        add(f"generated/hotkey/{name}",
            render(keys=key_lines, tables=[("modifier_combinations", combo_lines)]),
            base=base_id("modifier_combinations"), group="hotkey",
            case="valid" if expect == "accepted" else "reject", expect=expect,
            key="modifier_combinations", note=note,
            finding=TWO_KEYS if name == "combo-with-key" else "")

    duplicates = [
        ("same-key-two-cases", ['"Alt + T" = "toggle_stack"', '"alt + t" = "balance"'],
         "one hotkey, two bindings; upstream refuses this"),
        ("same-key-two-orders", ['"Alt + Shift + T" = "toggle_stack"', '"Shift + Alt + T" = "balance"'], ""),
        ("generic-and-sided", ['"Alt + T" = "toggle_stack"', '"AltLeft + T" = "balance"'],
         "the generic binding covers the left-hand one"),
        ("left-and-right", ['"AltLeft + T" = "toggle_stack"', '"AltRight + T" = "balance"'],
         "distinct: no overlap"),
        ("arrow-two-spellings", ['"Alt + Left" = "toggle_stack"', '"Alt + ArrowLeft" = "balance"'], ""),
    ]
    clash = "two bindings answer to one hotkey and this fork keeps both; upstream refuses the file"
    for name, key_lines, note in duplicates:
        add(f"generated/hotkey/duplicate-{name}", render(keys=key_lines), base=MINIMAL, group="hotkey",
            case="duplicate", expect="accepted", key="keys", note=note,
            finding="" if name == "left-and-right" else clash)
    add("generated/hotkey/duplicate-via-combo",
        render(keys=['"sa + T" = "toggle_stack"', '"Shift + Alt + T" = "balance"'],
               tables=[("modifier_combinations", ['sa = "Shift + Alt"'])]),
        base=base_id("modifier_combinations"), group="hotkey", case="duplicate", expect="accepted",
        key="keys", finding=clash)
    add("generated/hotkey/duplicate-toml-key",
        render(keys=['"Alt + T" = "toggle_stack"', '"Alt + T" = "balance"']), base="", group="hotkey",
        case="syntax", expect="rejected", key="keys", note="the same string twice is a TOML error")


# ------------------------------------------------------------------ actions

DOC = "rift.default.toml documents this form, and it does not parse"

ACTIONS = [
    # (fixture name, TOML value, expectation, note[, finding])
    # WmCmd
    ("toggle_space_activated", '"toggle_space_activated"', "accepted", ""),
    ("exec-string", '{ exec = "open -a Terminal" }', "accepted", ""),
    ("exec-array", '{ exec = ["/bin/sh", "-c", "true"] }', "accepted", ""),
    ("exec-quoted-key", '{ "exec" = ["/bin/bash", "-c", "open -a Terminal"] }', "accepted",
     "the quoted spelling rift.default.toml uses"),
    ("exec-empty-array", "{ exec = [] }", "accepted", ""),
    ("exec-bad-type", "{ exec = 1 }", "rejected", ""),
    ("reload_config", '"reload_config"', "accepted", ""),
    ("next_workspace", '"next_workspace"', "accepted", ""),
    ("prev_workspace", '"prev_workspace"', "accepted", ""),
    ("next_workspace-skip-empty", "{ next_workspace = true }", "accepted", ""),
    ("prev_workspace-no-skip", "{ prev_workspace = false }", "accepted", ""),
    ("switch_to_workspace-index", "{ switch_to_workspace = 0 }", "accepted", ""),
    ("switch_to_workspace-name", '{ switch_to_workspace = "first" }', "accepted", ""),
    ("switch_to_workspace-negative", "{ switch_to_workspace = -1 }", "rejected", ""),
    ("move_window_to_workspace-index", "{ move_window_to_workspace = 1 }", "accepted", ""),
    ("move_window_to_workspace-next", '{ move_window_to_workspace = "next" }', "accepted", ""),
    ("move_window_to_workspace-prev", '{ move_window_to_workspace = "prev" }', "accepted", ""),
    ("move_window_to_workspace-table-full",
     "{ move_window_to_workspace = { workspace = 1, follow = true, window_id = 123 } }", "accepted", ""),
    ("move_window_to_workspace-table-follow",
     '{ move_window_to_workspace = { workspace = "next", follow = false } }', "accepted", ""),
    ("move_window_to_workspace-table-workspace-only", "{ move_window_to_workspace = { workspace = 1 } }", "rejected",
     "rift.default.toml documents follow and window_id as optional", DOC),
    ("create_workspace", '"create_workspace"', "accepted", ""),
    ("destroy_workspace", '"destroy_workspace"', "accepted", ""),
    ("switch_to_last_workspace", '"switch_to_last_workspace"', "accepted", ""),
    ("show_mission_control_all", '"show_mission_control_all"', "accepted", ""),
    ("show_mission_control_current", '"show_mission_control_current"', "accepted", ""),
    ("dismiss_mission_control", '"dismiss_mission_control"', "accepted", ""),
    ("close_window", '"close_window"', "accepted", ""),
    ("close_window-table", "{ close_window = { window_server_id = 123 } }", "accepted", ""),
    ("close_window-empty-table", "{ close_window = {} }", "accepted", ""),
    # ConfiguredLayoutCommand and its LayoutCommand twin
    ("toggle_window_floating", '"toggle_window_floating"', "accepted", ""),
    ("toggle_window_floating-center", "{ toggle_window_floating = { center = true } }", "accepted", ""),
    ("toggle_window_floating-smart", '{ toggle_window_floating = { center = true, size = "smart" } }',
     "accepted", "the developer's sa + T"),
    ("toggle_window_floating-dimensions",
     "{ toggle_window_floating = { center = true, size = { w = 640, h = 480 } } }", "accepted", ""),
    ("toggle_window_floating-size-only", '{ toggle_window_floating = { size = "smart" } }', "accepted", ""),
    ("toggle_window_floating-empty", "{ toggle_window_floating = {} }", "accepted", ""),
    ("toggle_window_floating-bad-size", '{ toggle_window_floating = { size = "large" } }', "rejected", ""),
    ("toggle_window_floating-half-size", "{ toggle_window_floating = { size = { w = 640 } } }", "rejected",
     "dimensions need both w and h"),
    ("toggle_window_floating-unknown-option", "{ toggle_window_floating = { centre = true } }", "rejected",
     "the options table denies unknown fields"),
    ("toggle_window_floating_with_options",
     "{ toggle_window_floating_with_options = { center = true } }", "accepted", ""),
    # LayoutCommand
    ("next_window", '"next_window"', "accepted", ""),
    ("prev_window", '"prev_window"', "accepted", ""),
    ("ascend", '"ascend"', "accepted", ""),
    ("descend", '"descend"', "accepted", ""),
    ("toggle_stack", '"toggle_stack"', "accepted", ""),
    ("toggle_orientation", '"toggle_orientation"', "accepted", ""),
    ("balance", '"balance"', "accepted", ""),
    ("unjoin_windows", '"unjoin_windows"', "accepted", ""),
    ("toggle_focus_floating", '"toggle_focus_floating"', "accepted", ""),
    ("toggle_fullscreen", '"toggle_fullscreen"', "accepted", ""),
    ("toggle_fullscreen_within_gaps", '"toggle_fullscreen_within_gaps"', "accepted", ""),
    ("snap_strip", '"snap_strip"', "accepted", ""),
    ("center_selection", '"center_selection"', "accepted", ""),
    ("promote_to_master", '"promote_to_master"', "accepted", ""),
    ("swap_master_stack", '"swap_master_stack"', "accepted", ""),
] + [
    (f"move_focus-{d}", f'{{ move_focus = "{d}" }}', "accepted", "") for d in ["left", "right", "up", "down"]
] + [
    (f"move_node-{d}", f'{{ move_node = "{d}" }}', "accepted", "") for d in ["left", "right", "up", "down"]
] + [
    ("join_window-left", '{ join_window = "left" }', "accepted", ""),
    ("join_window-down", '{ join_window = "down" }', "accepted", ""),
    ("consume_or_expel_window-right", '{ consume_or_expel_window = "right" }', "accepted", ""),
    ("consume_or_expel_window-up", '{ consume_or_expel_window = "up" }', "accepted", ""),
    ("move_focus-bad-direction", '{ move_focus = "north" }', "rejected", ""),
    ("move_focus-bad-type", "{ move_focus = 1 }", "rejected", ""),
    ("move_focus-bare", '"move_focus"', "rejected", "the direction is required"),
    ("rotate-90", '{ rotate = "90" }', "accepted", ""),
    ("rotate-180", '{ rotate = "180" }', "accepted", ""),
    ("rotate-270", '{ rotate = "270" }', "accepted", ""),
    ("rotate-integer", "{ rotate = 90 }", "rejected", "the degrees are a string"),
    ("rotate-45", '{ rotate = "45" }', "rejected", ""),
    ("mirror-x", '{ mirror = "x" }', "accepted", ""),
    ("mirror-y", '{ mirror = "y" }', "accepted", ""),
    ("mirror-x-axis", '{ mirror = "x-axis" }', "accepted", "yabai's spelling, an alias"),
    ("mirror-y-axis", '{ mirror = "y-axis" }', "accepted", ""),
    ("mirror-z", '{ mirror = "z" }', "rejected", ""),
    ("resize_window_grow-bare", '"resize_window_grow"', "accepted", "the legacy form, migrated to horizontal"),
    ("resize_window_shrink-bare", '"resize_window_shrink"', "accepted", ""),
] + [
    (f"resize_window_grow-{o}", f'{{ resize_window_grow = "{o}" }}', "accepted", "")
    for o in ["horizontal", "vertical", "smart"]
] + [
    (f"resize_window_shrink-{o}", f'{{ resize_window_shrink = "{o}" }}', "accepted", "")
    for o in ["horizontal", "vertical", "smart"]
] + [
    ("resize_window_grow-diagonal", '{ resize_window_grow = "diagonal" }', "rejected", ""),
    ("resize_window_by", "{ resize_window_by = { amount = 50.0 } }", "accepted", ""),
    ("resize_window_by-bare-number", "{ resize_window_by = 50.0 }", "rejected", ""),
    ("scroll_strip", "{ scroll_strip = { delta = 0.5 } }", "accepted", ""),
    ("set_workspace_layout-mode", '{ set_workspace_layout = { mode = "bsp" } }', "accepted", ""),
    ("set_workspace_layout-workspace", '{ set_workspace_layout = { workspace = 1, mode = "scrolling" } }',
     "accepted", ""),
    ("set_workspace_layout-bad-mode", '{ set_workspace_layout = { mode = "grid" } }', "rejected", ""),
    ("set_workspace_layout-workspace-name", '{ set_workspace_layout = { workspace = "first", mode = "bsp" } }',
     "rejected", "the workspace is an index here, not a selector"),
] + [
    (f"set_workspace_layout-{m}", f'{{ set_workspace_layout = {{ mode = "{m}" }} }}', "accepted", "")
    for m in LAYOUT_MODES if m != "bsp"
] + [
    ("toggle_workspace_layout-two", '{ toggle_workspace_layout = ["bsp", "stack"] }', "accepted", ""),
    ("toggle_workspace_layout-three", '{ toggle_workspace_layout = ["bsp", "stack", "scrolling"] }',
     "accepted", ""),
    ("toggle_workspace_layout-one", '{ toggle_workspace_layout = ["bsp"] }', "accepted", ""),
    ("toggle_workspace_layout-empty", "{ toggle_workspace_layout = [] }", "accepted", ""),
    ("toggle_workspace_layout-bad-mode", '{ toggle_workspace_layout = ["bsp", "grid"] }', "rejected", ""),
    ("swap_windows-documented", "{ swap_windows = [123, 456] }", "rejected",
     "the form rift.default.toml documents", DOC),
    ("swap_windows-pairs", "{ swap_windows = [[123, 1], [456, 2]] }", "accepted", ""),
    ("swap_windows-tables", "{ swap_windows = [{ pid = 123, idx = 1 }, { pid = 456, idx = 2 }] }",
     "accepted", ""),
    ("adjust_master_ratio", "{ adjust_master_ratio = 0.05 }", "accepted", ""),
    ("adjust_master_ratio-negative", "{ adjust_master_ratio = -0.05 }", "accepted", ""),
    ("adjust_master_count-documented", "{ adjust_master_count = 1 }", "rejected",
     "the form rift.default.toml documents", DOC),
    ("adjust_master_count-table", "{ adjust_master_count = { delta = 1 } }", "accepted", ""),
    # MetricsCommand
    ("show_timing", '"show_timing"', "accepted", ""),
    # ReactorCommand
    ("debug", '"debug"', "accepted", ""),
    ("serialize", '"serialize"', "accepted", ""),
    ("save_and_exit", '"save_and_exit"', "accepted", ""),
    ("create_space", '"create_space"', "accepted", ""),
    ("destroy_space", '"destroy_space"', "accepted", ""),
    ("restore_departure_layout", '"restore_departure_layout"', "accepted", ""),
    ("record_trace-path", '{ record_trace = { path = "/tmp/rift.trace" } }', "accepted", ""),
    ("record_trace-stop", "{ record_trace = {} }", "accepted", "no path stops a recording"),
    ("dump_trace", '{ dump_trace = { path = "/tmp/rift-dump.trace" } }', "accepted", ""),
    ("save_layout", '{ save_layout = { path = "/tmp/layout.ron" } }', "accepted", ""),
    ("autosave_layout", '{ autosave_layout = { path = "/tmp/layout.ron" } }', "accepted", ""),
    ("restore_layout-workspace", '{ restore_layout = { path = "/tmp/layout.ron", scope = "workspace" } }',
     "accepted", ""),
    ("restore_layout-space-current",
     '{ restore_layout = { path = "/tmp/layout.ron", scope = "space", source = "current_space" } }',
     "accepted", ""),
    ("restore_layout-no-scope", '{ restore_layout = { path = "/tmp/layout.ron" } }', "rejected", ""),
    ("switch_space-left", '{ switch_space = "left" }', "accepted", ""),
    ("switch_space-right", '{ switch_space = "right" }', "accepted", ""),
    ("switch_space-up", '{ switch_space = "up" }', "accepted", ""),
    ("switch_to_space", "{ switch_to_space = 1 }", "accepted", ""),
    ("switch_to_space-zero", "{ switch_to_space = 0 }", "accepted", "1-based; 0 parses"),
    ("switch_to_space-string", '{ switch_to_space = "1" }', "rejected", ""),
    ("move_window_to_space", "{ move_window_to_space = { index = 1 } }", "accepted", ""),
    ("move_window_to_space-follow", "{ move_window_to_space = { index = 2, follow = true } }", "accepted", ""),
    ("move_window_to_space-bare-number", "{ move_window_to_space = 1 }", "rejected", ""),
    ("focus_window-documented", "{ focus_window = { window_id = 123, window_server_id = 456 } }", "rejected",
     "the form rift.default.toml documents", DOC),
    ("focus_window-pair", "{ focus_window = { window_id = [123, 1] } }", "accepted", ""),
    ("focus_window-table", "{ focus_window = { window_id = { pid = 123, idx = 1 }, window_server_id = 456 } }",
     "accepted", ""),
    ("focus_window-debug-string", '{ focus_window = { window_id = "WindowId { pid: 123, idx: 1 }" } }',
     "accepted", ""),
    ("focus_window-zero-idx", "{ focus_window = { window_id = [123, 0] } }", "rejected",
     "a window index is never 0"),
    ("move_mouse_to_display-direction", '{ move_mouse_to_display = "left" }', "accepted", ""),
    ("move_mouse_to_display-index", "{ move_mouse_to_display = 0 }", "accepted", ""),
    ("move_mouse_to_display-uuid", '{ move_mouse_to_display = "e9a4f5a1-2f8b-45c1-9f4e-5a6b7c8d9e0f" }',
     "accepted", ""),
    ("focus_display-left", '{ focus_display = "left" }', "accepted", ""),
    ("focus_display-up", '{ focus_display = "up" }', "accepted", ""),
    ("focus_display-index", "{ focus_display = 1 }", "accepted", ""),
    ("focus_display-uuid", '{ focus_display = "e9a4f5a1-2f8b-45c1-9f4e-5a6b7c8d9e0f" }', "accepted", ""),
    ("focus_display-anything", '{ focus_display = "builtin" }', "accepted",
     "any string is taken as a display UUID"),
    ("move_window_to_display-direction", '{ move_window_to_display = { selector = "up" } }', "accepted", ""),
    ("move_window_to_display-index-window", "{ move_window_to_display = { selector = 0, window_id = 123 } }",
     "accepted", ""),
    ("move_window_to_display-bare", '{ move_window_to_display = "left" }', "rejected", ""),
    ("move_workspace_to_display-wrap", '{ move_workspace_to_display = { selector = "left", wrap_around = true } }',
     "accepted", ""),
    ("move_workspace_to_display-plain", '{ move_workspace_to_display = { selector = "right" } }', "accepted", ""),
    # Unknown, misspelt and deprecated
    ("unknown-typo", '"toggle_stak"', "rejected", "close enough to toggle_stack for a suggestion"),
    ("unknown-far", '"zz_frobnicate"', "rejected", ""),
    ("deprecated-stack_windows", '"stack_windows"', "rejected", "named in DEPRECATED_MAP"),
    ("deprecated-unstack_windows", '"unstack_windows"', "rejected", ""),
    ("deprecated-toggle_tile_orientation", '"toggle_tile_orientation"', "rejected", ""),
    ("unknown-table", "{ zz_frobnicate = 1 }", "rejected", ""),
    ("two-actions-in-one-table", '{ move_focus = "left", move_node = "right" }', "rejected", ""),
    ("bad-type-number", "1", "rejected", ""),
    ("bad-type-bool", "true", "rejected", ""),
    ("case-wrong", '"Toggle_Stack"', "rejected", ""),
]


def gen_actions():
    for entry in ACTIONS:
        name, value, expect, note = entry[:4]
        finding = entry[4] if len(entry) > 4 else ""
        add(f"generated/action/{name}", render(keys=[f'"Alt + A" = {value}']), base=MINIMAL,
            group="action", case="valid" if expect == "accepted" else "reject", expect=expect,
            key=f"keys.<{name}>", note=note or f"action {value}", finding=finding)


# ---------------------------------------------------------------- app rules

APP_RULES = [
    ("app_id", '{ app_id = "com.apple.Safari", floating = false }', "accepted", ""),
    ("app_id-workspace-index", '{ app_id = "com.apple.Safari", workspace = 1 }', "accepted", ""),
    ("app_id-workspace-name", '{ app_id = "com.apple.Safari", workspace = "second" }', "accepted", ""),
    ("app_id-workspace-unknown-name", '{ app_id = "com.apple.Safari", workspace = "nowhere" }', "accepted",
     "no workspace has that name; nothing checks"),
    ("app_name", '{ app_name = "Calendar", workspace = 2, floating = true }', "accepted", ""),
    ("title_regex", '{ title_regex = "^Preferences", floating = true }', "accepted", ""),
    ("title_substring", '{ title_substring = "Preferences", floating = true }', "accepted", ""),
    ("ax_role", '{ ax_role = "AXWindow", floating = true }', "accepted", "the developer's catch-all"),
    ("ax_subrole", '{ ax_subrole = "AXDialog", floating = true }', "accepted", ""),
    ("lightroom",
     '{ app_id = "com.adobe.LightroomClassicCC7", ax_subrole = "AXDialog", manage = true, floating = true }',
     "accepted", "the developer's LrC rule"),
    ("premiere",
     '{ app_id = "com.adobe.PremierePro.26", ax_role = "AXLayoutArea", manage = true, floating = true }',
     "accepted", "the developer's Premiere rule"),
    ("manage-false", '{ app_id = "pl.maketheweb.cleanshotx", manage = false }', "accepted",
     "the developer's CleanShot rule"),
    ("manage-false-with-effects", '{ app_id = "pl.maketheweb.cleanshotx", manage = false, floating = true }',
     "invalid", ""),
    ("only_first_window", '{ app_id = "com.microsoft.Outlook", floating = false, only_first_window = true }',
     "accepted", ""),
    ("position", '{ app_id = "com.example.Tool", floating = true, position = { x = 0.4, y = 0.7 } }',
     "accepted", ""),
    ("position-not-floating", '{ app_id = "com.example.Tool", position = { x = 0.4, y = 0.7 } }', "invalid", ""),
    ("position-out-of-range", '{ app_id = "com.example.Tool", floating = true, position = { x = 1.4, y = -0.1 } }',
     "invalid", ""),
    ("position-missing-y", '{ app_id = "com.example.Tool", floating = true, position = { x = 0.4 } }',
     "rejected", ""),
    ("size", '{ app_id = "com.example.Tool", size = { w = 640, h = 480 } }', "accepted", ""),
    ("size-height-only", '{ app_id = "com.example.Panel", size = { h = 320 } }', "accepted", ""),
    ("size-empty", '{ app_id = "com.example.Panel", size = {} }', "invalid", ""),
    ("size-negative", '{ app_id = "com.example.Panel", size = { w = -1 } }', "invalid", ""),
    ("size-unknown-field", '{ app_id = "com.example.Panel", size = { width = 640 } }', "rejected", ""),
    ("focus", '{ app_id = "com.example.Tool", focus = true, workspace = 1 }', "accepted", ""),
    ("placed-sized-focused",
     '{ app_id = "com.example.X", floating = true, position = { x = 0.4, y = 0.7 }, '
     'size = { w = 640, h = 480 }, focus = true }',
     "accepted", "the rift.default.toml example"),
    ("bad-regex", '{ title_regex = "[", floating = true }', "invalid", ""),
    ("empty-regex", '{ title_regex = "", floating = true }', "invalid", ""),
    ("empty-substring", '{ title_substring = "", floating = true }', "invalid", ""),
    ("empty-role", '{ ax_role = "", floating = true }', "invalid", ""),
    ("empty-subrole", '{ ax_subrole = "", floating = true }', "invalid", ""),
    ("suspicious-app_id", '{ app_id = "Safari", floating = true }', "invalid", "an app name in app_id"),
    ("empty-app_id-alone", '{ app_id = "", floating = true }', "invalid", "an empty app_id is no matcher"),
    ("workspace-out-of-range", '{ app_id = "com.apple.Safari", workspace = 9 }', "invalid", ""),
    ("workspace-negative", '{ app_id = "com.apple.Safari", workspace = -1 }', "rejected", ""),
    ("no-matcher", "{ floating = true }", "invalid", "a catch-all with nothing to match on"),
    ("bundle_id", '{ bundle_id = "com.apple.Safari", floating = true }', "rejected",
     "bundle_id is not a field; inside an inline table it cannot be cut out"),
    ("display", '{ app_id = "com.apple.Safari", display = 1 }', "rejected", "display is not a field"),
    ("floating-bad-type", '{ app_id = "com.apple.Safari", floating = "yes" }', "rejected", ""),
    ("manage-bad-type", '{ app_id = "com.apple.Safari", manage = "no" }', "rejected", ""),
    ("workspace-bad-type", '{ app_id = "com.apple.Safari", workspace = 1.5 }', "rejected", ""),
]
APP_RULE_LISTS = [
    ("specific-then-catch-all",
     ['{ app_id = "com.example.X", title_regex = "Dialog", floating = true },',
      '{ app_id = "com.example.X", floating = false },'], "accepted", "the rift.default.toml exception example"),
    ("same-app_name-different-matchers",
     ['{ app_name = "Safari", floating = true },',
      '{ app_name = "Safari", title_substring = "Downloads", floating = false },'], "accepted",
     "a repeated app_name with another matcher is not a duplicate"),
    ("shared-role-with-catch-all",
     ['{ app_id = "com.adobe.LightroomClassicCC7", ax_role = "AXWindow", ax_subrole = "AXDialog", '
      'manage = true, floating = true },',
      '{ ax_role = "AXWindow", floating = true },'], "accepted",
     "the shape that once failed validation and blocked every reload"),
    ("duplicate-matcher",
     ['{ ax_role = "AXWindow", floating = true },', '{ ax_role = "AXWindow", floating = false },'],
     "invalid", "the second rule can never apply"),
    ("outlook-and-catch-all",
     ['{ app_id = "com.microsoft.Outlook", floating = false, only_first_window = true },',
      '{ ax_role = "AXWindow", floating = true },'], "accepted", ""),
]


def gen_app_rules():
    base = base_id("virtual_workspaces")
    for name, rule, expect, note in APP_RULES:
        add(f"generated/app_rule/{name}", with_table("virtual_workspaces", [f"app_rules = [{rule}]"]),
            base=base, group="app_rule", case="valid" if expect == "accepted" else expect,
            expect=expect, key="virtual_workspaces.app_rules", note=note or rule)
    for name, rules, expect, note in APP_RULE_LISTS:
        lines = ["app_rules = ["] + [f"  {rule}" for rule in rules] + ["]"]
        add(f"generated/app_rule/{name}", with_table("virtual_workspaces", lines), base=base,
            group="app_rule", case="valid" if expect == "accepted" else expect, expect=expect,
            key="virtual_workspaces.app_rules", note=note)
    # The same rules written as an array of tables, where every key starts its
    # own line -- which is what decides whether an unknown one is cut out or
    # rejects the file.
    add("generated/app_rule/array-of-tables",
        render(tables=[("virtual_workspaces", []),
                       (None, ["[[virtual_workspaces.app_rules]]", 'app_id = "com.apple.Safari"',
                               "floating = false", "", "[[virtual_workspaces.app_rules]]",
                               'ax_role = "AXWindow"', "floating = true"])]),
        base=base, group="app_rule", case="valid", expect="accepted", key="virtual_workspaces.app_rules")
    add("generated/app_rule/array-of-tables-bundle_id",
        render(tables=[("virtual_workspaces", []),
                       (None, ["[[virtual_workspaces.app_rules]]", 'bundle_id = "com.apple.Safari"',
                               "floating = true"])]),
        base=base, group="app_rule", case="unknown-line", expect="dropped",
        key="virtual_workspaces.app_rules[].bundle_id",
        note="the same unknown field on its own line is cut out, leaving a rule with no matcher")
    add("generated/app_rule/array-of-tables-position-table",
        render(tables=[("virtual_workspaces", []),
                       (None, ["[[virtual_workspaces.app_rules]]", 'app_id = "com.example.Tool"',
                               "floating = true", "[virtual_workspaces.app_rules.position]", "x = 0.5",
                               "y = 0.5"])]),
        base=base, group="app_rule", case="valid", expect="accepted",
        key="virtual_workspaces.app_rules[].position")
    add("generated/app_rule/multiline-inline-table",
        with_table("virtual_workspaces", ["app_rules = [", "  {", '    app_id = "com.apple.Safari",',
                                          "    floating = false,", "  },", "]"]),
        base=base, group="app_rule", case="valid", expect="accepted", key="virtual_workspaces.app_rules",
        note="TOML 1.1 lets an inline table span lines; the toml crate here speaks 1.1")


WORKSPACE_RULES = [
    ("index", '{ workspace = 1, layout = "bsp" }', "accepted", ""),
    ("name", '{ workspace = "second", layout = "scrolling" }', "accepted", ""),
    ("unknown-name", '{ workspace = "nowhere", layout = "stack" }', "accepted", ""),
    ("out-of-range", '{ workspace = 9, layout = "stack" }', "accepted", "nothing checks the index"),
    ("missing-layout", "{ workspace = 1 }", "rejected", "layout is required here; upstream made it optional"),
    ("bad-layout", '{ workspace = 1, layout = "grid" }', "rejected", ""),
    ("negative", '{ workspace = -1, layout = "bsp" }', "rejected", ""),
    ("unknown-field", '{ workspace = 1, layout = "bsp", gaps = 4 }', "rejected", ""),
] + [(f"layout-{m}", f'{{ workspace = 0, layout = "{m}" }}', "accepted", "") for m in LAYOUT_MODES]


def gen_workspace_rules():
    base = base_id("virtual_workspaces")
    for name, rule, expect, note in WORKSPACE_RULES:
        add(f"generated/workspace_rule/{name}", with_table("virtual_workspaces", [f"workspace_rules = [{rule}]"]),
            base=base, group="workspace_rule", case="valid" if expect == "accepted" else expect,
            expect=expect, key="virtual_workspaces.workspace_rules", note=note or rule)
    add("generated/workspace_rule/documented-example",
        with_table("virtual_workspaces", ["workspace_rules = [", '  { workspace = 1, layout = "bsp" },',
                                          '  { workspace = "second", layout = "scrolling" }', "]"]),
        base=base, group="workspace_rule", case="valid", expect="accepted",
        key="virtual_workspaces.workspace_rules")


UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "37D8832A-2D66-02CA-B9F7-8F30A301B230"


def gen_per_display():
    base = base_id("settings.layout.gaps")
    group = "per_display"
    key = "settings.layout.gaps.per_display"

    def header(uuid, part):
        return f'settings.layout.gaps.per_display."{uuid}".{part}'

    add("generated/per_display/outer",
        render(tables=[("settings.layout.gaps", []),
                       (header(UUID_A, "outer"), ["top = 20", "left = 20", "bottom = 20", "right = 20"])]),
        base=base, group=group, case="valid", expect="accepted", key=key)
    add("generated/per_display/inner",
        render(tables=[("settings.layout.gaps", []), (header(UUID_A, "inner"), ["horizontal = 8", "vertical = 8"])]),
        base=base, group=group, case="valid", expect="accepted", key=key)
    add("generated/per_display/both-two-displays",
        render(tables=[("settings.layout.gaps", []),
                       (header(UUID_A, "outer"), ["top = 20", "left = 20", "bottom = 20", "right = 20"]),
                       (header(UUID_A, "inner"), ["horizontal = 8", "vertical = 8"]),
                       (header(UUID_B, "outer"), ["top = 2", "left = 2", "bottom = 2", "right = 2"])]),
        base=base, group=group, case="valid", expect="accepted", key=key)
    add("generated/per_display/partial-outer",
        render(tables=[("settings.layout.gaps", []), (header(UUID_A, "outer"), ["top = 30"])]),
        base=base, group=group, case="valid", expect="accepted", key=key,
        note="an override replaces the outer gaps whole: unnamed sides become 0, not the global value")
    add("generated/per_display/inline",
        with_table("settings.layout.gaps",
                   [f'per_display = {{ "{UUID_A}" = {{ outer = {{ top = 1, left = 1, bottom = 1, right = 1 }} }} }}']),
        base=base, group=group, case="valid", expect="accepted", key=key)
    add("generated/per_display/negative",
        render(tables=[("settings.layout.gaps", []), (header(UUID_A, "inner"), ["horizontal = -4", "vertical = 8"])]),
        base=base, group=group, case="invalid", expect="invalid", key=key)
    add("generated/per_display/unknown-field",
        render(tables=[("settings.layout.gaps", []), (f'settings.layout.gaps.per_display."{UUID_A}"', ["zz = 1"])]),
        base=base, group=group, case="unknown-line", expect="dropped", key=f"{key}.<uuid>.zz")
    add("generated/per_display/bad-type",
        render(tables=[("settings.layout.gaps", []), (header(UUID_A, "outer"), ['top = "20"'])]),
        base=base, group=group, case="bad_type", expect="rejected", key=key)
    add("generated/per_display/not-a-table",
        with_table("settings.layout.gaps", [f'per_display = {{ "{UUID_A}" = 5 }}']),
        base=base, group=group, case="bad_type", expect="rejected", key=key)
    add("generated/per_display/with-global-gaps",
        render(tables=[("settings.layout.gaps", []),
                       ("settings.layout.gaps.outer", ["top = 5", "left = 5", "bottom = 5", "right = 5"]),
                       ("settings.layout.gaps.inner", ["horizontal = 5", "vertical = 5"]),
                       (header(UUID_B, "inner"), ["horizontal = 0", "vertical = 0"])]),
        base=base, group=group, case="valid", expect="accepted", key=key,
        note="the developer's global 5s with one display's inner gaps zeroed")


# --------------------------------------------------------- default examples
#
# One fixture per commented-out example in rift.default.toml, uncommented the
# way a user would: in place. Where uncommenting in place breaks the file -- a
# duplicate key, or a table header that captures the keys after it -- a second
# fixture puts the example where it works, and the first records the trap.

def uncomment(block):
    out = []
    for line in block.splitlines():
        if line.startswith("# "):
            out.append(line[2:])
        elif line.startswith("#"):
            out.append(line[1:])
        else:
            out.append(line)
    tail = "\n" if block.endswith("\n") else ""
    return "\n".join(out) + tail


def dedent_example(block):
    """`#       app_rules = [` -> `app_rules = [`, keeping relative indentation."""
    lines = [line[1:] for line in block.splitlines()]
    pad = min(len(line) - len(line.lstrip()) for line in lines if line.strip())
    return "\n".join(line[pad:] for line in lines)


def once(text, old, new):
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"generate.py: expected one {old[:60]!r} in rift.default.toml, found {count}")
    return text.replace(old, new)


def gen_default_examples(default_text):
    examples = []

    def example(name, text, expect, note):
        examples.append((name, text, expect, note))

    t = default_text
    example("default_disable", once(t, "#default_disable = false", "default_disable = false"), "accepted", "")
    example("focus_follows_mouse_disable_hotkey",
            once(t, '#focus_follows_mouse_disable_hotkey = "Fn"', 'focus_follows_mouse_disable_hotkey = "Fn"'),
            "accepted", "")
    mouse = '#[settings.mouse]\n#modifier = "Alt"\n#action1 = "move"\n#action2 = "resize"\n'
    example("settings.mouse-in-place", once(t, mouse, uncomment(mouse)), "dropped",
            "Uncommented where it stands, the [settings.mouse] header captures every key after\n"
            "it up to the next header: run_on_start and hot_reload become unknown mouse fields.")
    example("settings.mouse-at-end", once(t, mouse, "") + "\n" + uncomment(mouse), "accepted",
            "the same block moved below the last table")
    sketchybar_start = t.index("# run_on_start = [\n")
    sketchybar_end = t.index("# ]\n", sketchybar_start) + len("# ]\n")
    sketchybar = t[sketchybar_start:sketchybar_end]
    example("run_on_start-sketchybar",
            once(once(t, sketchybar, uncomment(sketchybar)), "\nrun_on_start = []\n", "\n"), "accepted",
            "replaces the uncommented run_on_start = [] it would otherwise duplicate")
    example("run_on_start-sa-load",
            once(once(t, '# run_on_start = ["sudo rift sa load"]', 'run_on_start = ["sudo rift sa load"]'),
                 "\nrun_on_start = []\n", "\n"), "accepted", "")
    example("run_on_start-sa-load-in-place",
            once(t, '# run_on_start = ["sudo rift sa load"]', 'run_on_start = ["sudo rift sa load"]'),
            "rejected", "uncommented beside the existing run_on_start = []: a duplicate key")
    example("master_stack-arrangements",
            once(once(t, '# master_arrangement = "vertical"', 'master_arrangement = "vertical"'),
                 '# stack_arrangement = "vertical"', 'stack_arrangement = "vertical"'), "accepted", "")
    example("scrolling-animate", once(t, "# animate = false\n", "animate = false\n"), "accepted", "")
    gaps_start = t.index('# [settings.layout.gaps.per_display."11111111')
    gaps_end = t.index("# vertical = 8\n", gaps_start) + len("# vertical = 8\n")
    gaps = t[gaps_start:gaps_end]
    example("per_display-gaps", once(t, gaps, uncomment(gaps)), "accepted", "")
    example("tile_halo-colours",
            once(once(t, "# tile_color = [0.0, 0.48, 1.0]", "tile_color = [0.0, 0.48, 1.0]"),
                 "# float_color = [0.62, 0.65, 0.70]", "float_color = [0.62, 0.65, 0.70]"), "accepted", "")
    rules_start = t.index("# workspace_rules = [\n")
    rules_end = t.index("# ]\n", rules_start) + len("# ]\n")
    rules = t[rules_start:rules_end]
    example("workspace_rules",
            once(once(t, rules, uncomment(rules)), "\nworkspace_rules = []\n", "\n"), "accepted",
            "replaces the uncommented workspace_rules = []")
    example("default_workspace", once(t, "# default_workspace = 0", "default_workspace = 0"), "accepted", "")

    # The app_rules examples sit in prose, indented under a bullet.
    position = 0
    app_examples = []
    while True:
        start = t.find("#       app_rules = [\n", position)
        if start < 0:
            break
        end = t.index("#       ]\n", start) + len("#       ]\n")
        app_examples.append(t[start:end])
        position = end
    names = ["exception", "preferences-substring", "calendar-app_name", "placed-sized-focused",
             "ax-dialog", "outlook-only_first_window"]
    if len(app_examples) != len(names):
        raise SystemExit(f"generate.py: found {len(app_examples)} app_rules examples, expected {len(names)}")
    for name, block in zip(names, app_examples):
        example(f"app_rules-{name}", once(t, "\napp_rules = []\n", "\n" + dedent_example(block) + "\n"),
                "accepted", "replaces the uncommented app_rules = []")

    layout_keys = t[t.index('# "Alt + Ctrl + 1" = { set_workspace_layout'):]
    layout_keys = layout_keys[:layout_keys.index("\n\n") + 1]
    example("keys-set_workspace_layout", once(t, layout_keys, uncomment(layout_keys)), "accepted", "")
    for line in ['# "Alt + Shift + R" = { rotate = "270" }', '# "Alt + Shift + Y" = { mirror = "y" }',
                 '# "Alt + Shift + X" = { mirror = "x" }']:
        name = line.split("{ ")[1].split(" =")[0] + "-" + line.split('"')[3]
        example(f"keys-{name}", once(t, line, uncomment(line)), "accepted", "")
    floating = '"Alt + Shift + Space" = "toggle_window_floating"\n'
    for variant in ['# "Alt + Shift + Space" = { toggle_window_floating = { center = true } }',
                    '# "Alt + Shift + Space" = { toggle_window_floating = { center = true, size = { w = 640, h = 480 } } }',
                    '# "Alt + Shift + Space" = { toggle_window_floating = { center = true, size = "smart" } }']:
        label = "smart" if "smart" in variant else ("sized" if "640" in variant else "centered")
        example(f"keys-toggle_window_floating-{label}",
                once(once(t, variant, uncomment(variant)), floating, ""), "accepted",
                "replaces the plain binding it would otherwise duplicate")
    example("keys-resize-vertical",
            once(once(t, '# "Alt + Ctrl + Equal" = { resize_window_grow = "vertical" }',
                      '"Alt + Ctrl + Equal" = { resize_window_grow = "vertical" }'),
                 '# "Alt + Ctrl + Minus" = { resize_window_shrink = "vertical" }',
                 '"Alt + Ctrl + Minus" = { resize_window_shrink = "vertical" }'), "accepted", "")
    mouse_keys = ('# "Alt + Shift + A" = { move_mouse_to_display = 0 }\n'
                  '# "Alt + Shift + S" = { move_mouse_to_display = 1 }\n'
                  '# "Alt + Shift + D" = { move_mouse_to_display = "e9a4f5a1-2f8b-45c1-9f4e-5a6b7c8d9e0f" }\n')
    example("keys-move_mouse_to_display-in-place", once(t, mouse_keys, uncomment(mouse_keys)), "rejected",
            "Alt + Shift + D is already bound to debug further down: a duplicate key")
    example("keys-move_mouse_to_display",
            once(once(t, mouse_keys, uncomment(mouse_keys)), '"Alt + Shift + D" = "debug" # prints layout tree\n', ""),
            "accepted", "with the debug binding it collides with removed")
    focus = '# "Alt + Shift + F" = { focus_display = "right" }'
    example("keys-focus_display-in-place", once(t, focus, uncomment(focus)), "rejected",
            "Alt + Shift + F is already toggle_fullscreen_within_gaps: a duplicate key")
    example("keys-focus_display",
            once(once(t, focus, uncomment(focus)), '"Alt + Shift + F" = "toggle_fullscreen_within_gaps"\n', ""),
            "accepted", "with the binding it collides with removed")
    display_start = t.index('# "Alt + Ctrl + Up" = { move_window_to_display')
    display_end = t.index("\n\n", display_start) + 1
    text = t
    for line in t[display_start:display_end].splitlines():
        if line.startswith('# "'):
            text = once(text, line, uncomment(line))
    example("keys-move_window_to_display", text, "accepted",
            "includes the two move_workspace_to_display examples beneath it")
    mc_start = t.index('# "Alt + Ctrl + Shift + M"')
    mc = t[mc_start:t.index("\n\n", mc_start) + 1]
    mc_lines = "\n".join(line for line in mc.splitlines() if line.startswith('# "')) + "\n"
    text = t
    for line in mc_lines.splitlines():
        text = once(text, line, uncomment(line))
    example("keys-mission_control", text, "accepted", "")

    fixtures = []
    for name, text, expect, note in examples:
        if name == "focus_follows_mouse_disable_hotkey":
            note = (note + "\n" if note else "")
        header = [
            "# config-compat fixture, written by harness/config-compat/generate.py -- do not edit",
            f"# id: default/example-{name}",
            "# group: default-example",
            "# case: example",
            f"# expect: {expect}",
            "# base: default/rift.default",
        ]
        if name == "focus_follows_mouse_disable_hotkey":
            header += [f"# finding: {HOTKEY_SPEC_TRIP}", "# finding-check: json_round_trip"]
        header += [f"# note: {line}" for line in note.splitlines()]
        fixtures.append((f"default/example-{name}", "\n".join(header) + "\n" + text))
    return fixtures


# ------------------------------------------------------------ dev-derived
#
# The developer's own config with one key it does not know injected at the top
# of each of its tables: what a build that predates a key -- a rollback after
# the merge, say -- makes of the file a newer build left behind. The delta
# against dev/host is the whole of the damage.

def gen_dev_derived():
    host = DEV / "host.toml"
    if not host.exists():
        return
    lines = host.read_text().splitlines(keepends=True)
    headers = [(n, line.strip()[1:-1]) for n, line in enumerate(lines)
               if line.startswith("[") and not line.startswith("[[")]
    targets = [(0, "")] + [(n + 1, table) for n, table in headers
                           if table not in ("keys", "modifier_combinations")]
    for at, table in targets:
        injected = lines[:at] + ["zz_unknown_key = 1\n"] + lines[at:]
        label = table or "root"
        add(f"generated/dev-derived/unknown-in-{label}", "".join(injected), base="dev/host",
            group="dev-derived", case="unknown-line", expect="dropped",
            key=f"{table}.zz_unknown_key" if table else "zz_unknown_key",
            note=f"the developer's config with an unknown key at the top of [{label}]",
            finding=HEADER_CUT if table in FLATTENED else "")
    # A table a newer build might write: upstream's mouse table, by header.
    at = next(n for n, table in headers if table == "virtual_workspaces")
    drag = ["[settings.drag_drop]\n", "enabled = true\n", 'modifier = "fn"\n', "\n"]
    add("generated/dev-derived/upstream-drag_drop-table", "".join(lines[:at] + drag + lines[at:]),
        base="dev/host", group="dev-derived", case="upstream-only", expect="rejected",
        key="settings.drag_drop", note="the developer's config plus upstream's [settings.drag_drop] table",
        finding="an unknown table header cannot be cut, so the whole file is refused and rift starts "
                "on the defaults")


# ------------------------------------------------------------------ writing

def generate():
    FIXTURE_LIST.clear()
    gen_bases()
    gen_keys()
    gen_interplay()
    gen_sections_inline()
    gen_structure()
    gen_unknown()
    gen_upstream_keys()
    gen_hotkeys()
    gen_actions()
    gen_app_rules()
    gen_workspace_rules()
    gen_per_display()
    gen_dev_derived()

    default_text = (REPO / "rift.default.toml").read_text()
    ids = [fid for fid, _ in FIXTURE_LIST]
    duplicates = sorted({fid for fid in ids if ids.count(fid) > 1})
    if duplicates:
        raise SystemExit(f"generate.py: duplicate fixture ids: {duplicates}")

    if GENERATED.exists():
        shutil.rmtree(GENERATED)
    for path in DEFAULTS.glob("example-*.toml") if DEFAULTS.exists() else []:
        path.unlink()
    DEFAULTS.mkdir(parents=True, exist_ok=True)
    (DEFAULTS / "rift.default.toml").write_text(default_text)
    written = 0
    for fid, text in FIXTURE_LIST + gen_default_examples(default_text):
        path = FIXTURES / f"{fid}.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, newline="")
        written += 1
    print(f"generate.py: wrote {written} fixtures, plus default/rift.default.toml")


def copy_dev_configs():
    """The developer's two configs, verbatim, and the difference between them.

    Read-only on both sides: the host file is copied, the guest's is read over
    SSH with `cat`.
    """
    DEV.mkdir(parents=True, exist_ok=True)
    host = HOST_CONFIG.read_bytes()
    (DEV / "host.toml").write_bytes(host)
    guest = subprocess.run([str(REPO / "scripts/vm-ssh"), f"cat {GUEST_CONFIG}"], capture_output=True,
                           timeout=60)
    if guest.returncode != 0 or not guest.stdout:
        raise SystemExit(f"generate.py: could not read the guest's config: {guest.stderr.decode()!r}")
    (DEV / "guest.toml").write_bytes(guest.stdout)
    diff = difflib.unified_diff(host.decode().splitlines(keepends=True),
                                guest.stdout.decode().splitlines(keepends=True),
                                fromfile="host:~/.config/rift/config.toml",
                                tofile="guest:~/.config/rift/config.toml")
    (DEV / "host-vs-guest.diff").write_text("".join(diff))
    print(f"generate.py: copied host ({len(host)} bytes) and guest ({len(guest.stdout)} bytes) configs")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dev", action="store_true", help="also re-copy the host and guest configs")
    args = parser.parse_args()
    generate()
    if args.dev:
        copy_dev_configs()
    return 0


if __name__ == "__main__":
    sys.exit(main())
