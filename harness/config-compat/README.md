# config-compat

How the current build reads configuration, recorded so that the build after
the upstream v0.8.6 merge can be told exactly what it reads differently. The
merge replaces `src/common/config.rs` with upstream's derive-based module, and
the one file this fork must go on reading identically is the developer's own
`~/.config/rift/config.toml`.

Two halves:

- **Offline** (`tests/config_compat.rs`, driven by `run.py`): 1185 fixtures
  read through the public `Config::read`, one dump each. No rift runs; nothing
  touches the window server.
- **Live** (`live.py`, in the guest): the running rift's hot reload, `config
  set/get/save/reload`, and a broken file during hot reload.

## Running it

```bash
harness/config-compat/run.py --baseline        # record baseline/<rift version>/ from this checkout
harness/config-compat/run.py --check           # dump this build, classify every difference
harness/config-compat/run.py --selftest        # inject 12 offline + 3 live faults into baseline copies
harness/config-compat/run.py --live-baseline   # live.py in the guest, records live.json
harness/config-compat/run.py --live-check      # again, and compare with the newest live.json
harness/config-compat/generate.py [--dev]      # rewrite the generated fixtures (--dev: re-copy both dev configs)

RIFT_CONFIG_COMPAT=check cargo test --locked --test config_compat   # the raw comparison, no classification
HX_LOCK_WAIT=3600 scripts/vm-exec harness/config-compat/live.py     # the live run alone; prints its JSON
```

The test does nothing without `RIFT_CONFIG_COMPAT` (`record`, `check` or
`dump`), so `cargo test` and CI are unaffected. `RIFT_CONFIG_COMPAT_DIR`
overrides where it writes or reads. Run `--live-*` in the background or with a
long timeout: vm-exec queues on the VM lock, and killing it host-side while
the guest job runs releases the lock under a live job.

`--check` exits 1 on any regression, 0 when there are only changes to review,
2 when it could not measure. `--baseline` exits 1 when a fixture's outcome
differs from the `expect:` line in its header, or when a key of the build's
own default config has no fixture; the baseline is written either way, and
the mismatch is either a generator mistake or a finding.

## What it covers

| group | fixtures | what |
|---|---|---|
| `dev/` | 2 | the developer's host config and the guest's, verbatim; `host-vs-guest.diff` beside them |
| `default/` | 34 | `rift.default.toml`, and one copy per commented-out example in it, uncommented in place |
| `generated/key/` | 500 | all 116 keys in 21 tables: every enum variant, valid values, a wrong type, an unknown variant, values `validate` refuses, values that fail to parse |
| `generated/_base/` | 24 | the minimal config, and each table present but empty |
| `generated/unknown/` | 132 | an unknown key at every table level as a line, a multi-line value, a dotted key, an inline table and a table header; the 16-key limit; typos |
| `generated/hotkey/` | 193 | 174 spellings (modifier names and sides, case, spacing, order, F1-F20, arrows, every named key, punctuation by name and by character) plus combinations and duplicates |
| `generated/action/` | 164 | every command variant in every argument shape, the forms rift.default.toml documents, deprecated and misspelt names |
| `generated/app_rule/`, `workspace_rule/`, `per_display/` | 74 | every matcher and effect, catch-alls, duplicates, inline vs array-of-tables, display UUID overrides |
| `generated/dev-derived/` | 19 | the developer's config with one unknown key at the top of each of its tables, and with upstream's `[settings.drag_drop]` |
| `generated/upstream/` | 14 | keys only upstream v0.8.6 has, written its way |
| `structure/`, `shape/`, `interplay/` | 29 | missing tables, syntax errors, BOM, CRLF, dotted and inline tables, cross-key validation |

Each generated fixture is one change against a base named in its header, and
its dump keeps only what that change did to the effective config, as the same
build reads the base. A default that moves therefore moves both sides alike
and is reported once, by the base. `builtin/default` (`Config::default()`) and
`builtin/commands` (every variant of `WmCmd`, `ConfiguredLayoutCommand`,
`LayoutCommand`, `ReactorCommand`, `MetricsCommand` -- 79 in all -- as each
enum's deserialiser lists them, with what it says to a bare name, an empty
table and an unknown string, which is the argument shape) are dumped too.

A dump holds: the outcome; the error text; every WARN logged while reading
(the fork reports dropped keys only there); the effective `settings` and
`virtual_workspaces` with every default filled in; each binding's parsed
hotkey, command JSON and the enum that claimed it; hotkeys two bindings share
(which upstream rejects); `validate()`'s issues; whether the config survives
the JSON round trip `config set` performs and the TOML round trip `config
save` performs; whether reading changed the file; and the keys the fixture
sets.

`--check` calls these regressions: a fixture newly rejected (named by key,
hotkey spelling or action), the developer's config rejected, a default that
changed, a value read differently, a setting that no longer takes effect, a
key newly dropped as unknown, a binding lost or read differently, a hotkey
parsed differently, an action variant gone, a newly failing `validate`, a
round trip that broke, a file rewritten by reading it. It calls these changes
to review: a changed error message, a fixture now accepted, new keys and
variants, changed warnings and conflicts. A regression that is intended goes
in `documented.json` (`{"documented": [{"path": ..., "fixtures": [...],
"old": ..., "new": ..., "why": ...}]}`), which downgrades exactly that change
to review.

## What the fork does with an unknown key today

`parse_config_file` cuts the key the "unknown field" error names out of the
source and tries again, up to 16 times, then logs one WARN naming them all;
the rest of the file applies. What gets cut depends on the TOML layout:

- **Dropped**: `key = value` on its own line in any table, including the root
  and an `[[array of tables]]` entry; a value spanning lines; an inline-table
  value; a dotted key whose *first* segment is the unknown one.
- **The whole file rejected**: an unknown table header (`[settings.zz]`,
  `[binding_modes]`, `[settings.drag_drop]`); a dotted key under a known
  parent (`ui.zz = 1` in `[settings]`); an unknown field inside an inline table
  (`{ app_id = ..., bundle_id = ... }` -- how app rules are usually written);
  a 17th unknown key.
- **Silently ignored, no warning**: anything under
  `[settings.layout.scrolling.gestures]`, whose struct lacks
  `deny_unknown_fields`.
- **Wrong**: see the first finding below.

A config rejected at startup is reported on stderr and rift runs on the
*defaults* -- for this developer that means every window tiles and only the
default hotkeys exist. A rejected hot reload or `config reload` leaves the old
config in force (verified live). `validate()` gates every reload and `config
set` but does not run at startup.

## The developer's config against upstream v0.8.6

`baseline/<version>/fork_only.json` has the full table. Of the 66 keys the
host config sets, 31 are not in upstream's `rift.default.toml`, and 29 of
those no upstream struct declares, so upstream's `deny_unknown_fields`
refuses them:

- `settings`: `mouse_follows_focus_blacklist`, `space_switch_method`,
  `restore_display_layouts`, `displaced_windows`
- `[settings.layout_restore]` `on_start`, `max_age_secs`, `autosave_secs`
- `[settings.mouse]` `modifier`, `action1`, `action2` (upstream's
  `[settings.drag_drop]` covers the same ground differently)
- `[settings.space_switch_animation]` `enabled`, `duration_ms`, `easing`
- `[settings.window_snapping]` `drag_swap_fraction` -- upstream does not
  refuse this table, it *deletes* it in a migration, silently
- `[settings.layout]` `external_docks`, `directional_focus_skips_floating`,
  `move_across_displays`
- `[settings.ui.drop_overlay]` `enabled`, `corner_radius`, `clear_style`,
  `follow_rate`; `[settings.ui.tile_halo]` `enabled`, `on_float`, `grow`,
  `thickness`, `corner_radius`, `duration_ms`, `stack_depth`
- `app_rules[].only_first_window` (six rules)

`app_rules[].ax_role` and `app_rules[].manage` are in upstream's schema but
not its default file. The guest's config also sets `[settings.mouse]
edge_resize`, fork-only. Seven of the developer's commands upstream lacks:
`switch_to_space` (5 bindings), `move_window_to_space` (8), `create_space`,
`destroy_space`, `rotate`, `mirror` (2), `toggle_workspace_layout`. The
fork's whole vocabulary adds `autosave_layout`, `destroy_workspace`,
`dump_trace`, `record_trace`, `restore_departure_layout`; upstream adds
`binding_mode`, `move_stack_tab`, `open_settings`, `switch_preset_column_width`.

## Already wrong today

Each is confirmed by its fixture's dump (`summary.json`,
`standing_findings`), not just asserted:

1. **The unknown-key repair cuts the wrong thing in `[settings.layout]` and
   the five per-layout tables.** They flatten `BaseLayoutSettings`, so the
   error's span is the table, and the cut removes the *header*; the table's
   keys fall into the table above. On the developer's config one unknown key
   in `[settings.layout]` silently loses `mode = "bsp"` (now traditional),
   `external_docks = []`, `move_across_displays = false`,
   `directional_focus_skips_floating` and `window_insertion_point`; in
   `[settings.layout.stack]` it also loses `stack_offset = 0` (now 40). This
   is what a rollback past the merge does if the new build ever writes a key
   into those tables. (`dev-derived/unknown-in-settings.layout*`)
2. **`focus_follows_mouse_disable_hotkey`, set at all, breaks `config set` and
   `config save`.** `HotkeySpec` serialises as `{"Hotkey": ...}`, which its own
   deserialiser refuses ("No key specified in hotkey map"): every later `config
   set` fails, and `config save` writes a file that does not read back. The
   commented example in rift.default.toml triggers it. Confirmed live (the
   trap step).
3. **Documented forms that do not parse**: `swap_windows = [123, 456]`,
   `focus_window = { window_id = 123, ... }`, `adjust_master_count = 1`,
   `move_window_to_workspace = { workspace = N }` (`follow` is required).
   `rift execute config set`'s help gives `--key ... --value ...`, which clap
   refuses; the arguments are positional.
4. **Uncommenting rift.default.toml's examples in place**: `[settings.mouse]`
   captures `run_on_start` and `hot_reload` beneath it (dropped with a
   warning); the `sudo rift sa load` line duplicates `run_on_start`; the
   `move_mouse_to_display` and `focus_display` examples collide with the
   `debug` and `toggle_fullscreen_within_gaps` bindings.
5. **A table's defaults depend on whether its header is present**: absent vs
   present, `move_across_displays` false vs true, `external_docks` `[]` vs
   DockDoor Pro, stack line thickness/spacing 0 vs 20/1, mission control fade
   0 vs 180 ms, `drag_swap_fraction` 0.0 vs 0.3 (a config without
   `[settings.window_snapping]` swaps on any overlap), `gestures.skip_empty`
   true vs false (and rift.default.toml says true).
6. **Two keys in one hotkey: the last wins silently**, so `Fn + T` binds plain
   T. Duplicate hotkeys in different spellings are both kept; upstream
   refuses the file.
7. A fixed-size array given too many elements (`tint`, the halo colours) is
   truncated silently; a UTF-8 BOM makes the whole file unreadable (rift
   starts on the defaults); `Alt_Left` fails because `Left` inside a token is
   rewritten to `ArrowLeft`.

Found live, in the guest:

8. **A hot reload that fails to parse says nothing.** The watcher drops the
   error `config reload` would have printed: a syntax or type error leaves
   only "requesting config reload" in the log, and the old config stays with
   no word why. Only a `validate` refusal warns.
9. **`set-mouse-follows-focus`, `set-mouse-hides-on-focus` and
   `set-focus-follows-mouse` can only turn a setting off.** `value: bool`
   makes clap read a positional that takes no value: `... true` fails with "0
   values required for '[VALUE]' but 1 was provided", and the bare command
   sets false.
10. `config set` with an empty key succeeds and changes nothing, and setting a
    whole table (`settings.ui.tile_halo` to `{"enabled": true}`) succeeds --
    by the code, filling every field the value leaves out with its default;
    in the guest those coincided.

## Live (`live.py`)

One vm-exec job, a few minutes once it has the lock. It reloads the guest's config first, so
it measures the file, not leftovers; every edit is undone before the next; it
ends by writing the file back byte for byte and reloading, and fails with
exit 3 unless both the SHA-256 and the running config match what it found,
leaving its backup in `~/rift-harness/config-compat/`. It never restarts
rift, and fails if the process it started with has gone. The atomic-replace
step leaves the file a new inode and mtime; its bytes are the original's.

Invariants (fail the run): every edit restored; a syntax error, a type error
and a value `validate` refuses each leave the running config untouched with
rift still running; the file and config as found at the end. Observations
(recorded; `--live-check` calls a true-to-false change a regression): hot
reload in place, through an atomic replace, and beside an unknown key; the
watcher surviving each refusal; `config set` round-tripping all 119 keys (106
changed and put back, 13 risky ones set to themselves -- `IDENTITY` in
live.py); the named setters in and out of range; invalid sets refused with
the config unchanged; what `config save` writes (all comments gone,
`[modifier_combinations]` emptied, bindings written expanded, app rules as
arrays of tables, every default spelled out) and whether it reads back; and
the hotkey trap above.

The 0.5.10-plus.9+a51dbac baseline: all 14 invariants held, and all 119 keys
round-tripped through `config set`. `config save` turned the guest's 25698-byte
file into 7152 bytes: 315 comment lines to none, `[modifier_combinations]`
emptied with `sa + T` written as `Shift + Alt + T`, `Cmd + Alt` written as
`Alt + Meta`, bindings in hash-map order and the structured ones as
`[keys."Alt + S"]` tables, the app rules as `[[virtual_workspaces.app_rules]]`,
every default spelled out -- and it read back to the identical config.

## False failures

- Single-character punctuation keys (`Alt + -`) map through the current
  keyboard layout; a baseline recorded under another layout reads them as
  other keys. Named keys (`Minus`) do not depend on it.
- A baseline recorded in a dirty shared checkout says so: `summary.json`
  lists the tracked files that differed. The 0.5.10-plus.9+a51dbac baseline
  had another harness's edit to `src/actor/reactor/replay.rs`, which config
  parsing does not reach.
- The shared target directory can hold another checkout's build script
  (build.rs bakes `CARGO_MANIFEST_DIR` in at compile time), failing with
  "no such file" under a temporary tree; `run.py` waits and retries.
- `--live-check` against a guest whose `config.toml` changed measures the
  change too; `dev/guest.toml` and `live.json`'s `config_sha256` say which file
  was measured.

## Gaps

- The offline TOML round trip mirrors `Config::save`'s serialisation (the
  same fields through `toml::to_string_pretty`, keyed as `key_specs`) rather
  than calling it, because upstream has no `Config::save`; the live run
  checks the real command.
- Not covered: `rift --config <path>`, the menu bar's Reload Config, a
  symlinked config, `hot_reload = false`, `run_on_start` execution, what the
  scripting addition does with `space_switch_animation`, the startup fallback
  to defaults (shown only as "rejected"), per-display gaps against a real
  display UUID, behaviour beyond `config get` reading a set value back.
- The live half measures the guest's config, not the host's (the two differ;
  see `fixtures/dev/host-vs-guest.diff`).

## After the merge

`tests/config_compat.rs` uses only `Config::read`, `Config::default`,
`Config::validate`, the `settings`/`keys`/`virtual_workspaces` fields, the
serialised `Config`, `Hotkey`'s `Display`/`Debug`/`modifiers.expand_to_specific()`/
`key_code`, and the five command enums -- all present in v0.8.6 by inspection,
not by compiling against it. Nothing needed to be made public. Run `--check`
against the 0.5.10-plus.9+a51dbac baseline before recording a new one, and
`--live-check` once the merged build is in the guest.
