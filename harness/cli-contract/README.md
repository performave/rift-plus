# cli-contract

The contract of every command-line surface rift has: `rift` (its client tree,
`service` and `sa`), `rift-cli` (the deprecated second entry point, which must
stay identical below the top level), and the IPC behind them in
`crates/rift-protocol`. Scripts lean on all of it -- the hotkeys in the config
run `rift execute ...`, sketchybar hooks parse `rift query` JSON and the
`RIFT_*` environment of `subscribe cli`, chaos.py greps replies for "success"
-- and the upstream v0.8.6 merge rewrites the IPC underneath (typed snapshot
protocol, changed `commands.rs`, `--display` scopes, `resize-by --amount`).
This harness records how the build in the VM guest answers on each surface,
and after the merge says field by field and flag by flag what moved, so the
lead can decide per field whether to adapt the scripts or restore the shape.

## What it records

| file | what | how it is compared |
|---|---|---|
| `help.json` | every `-h` page of both binaries, parsed into subcommands, positionals (order, arity), options (value, required, default, possible values) and about text; `--version` format; whether rift-cli announces its deprecation on a tty and only there | renames are paired by help text and reported with the old name; a removed subcommand, option, positional or accepted value is a regression; a new one is to review; rift-cli must equal rift below the top level |
| `argv.json` | about 200 invalid invocations (missing arguments, wrong types, bad directions, bad `--window-id` JSON, unknown indices, upstream-only flags) through both binaries, with exit status, how far the input got (`parse`, `client`, `panic`, `sent`, `server`), and the first line or JSON message of stderr; read-only server-side rejections; and, from the exercise, the invalid input only rift itself rejects | an exit/stage change is a regression, except a parser now accepting something (an upstream flag) and a panic going away, which are to review; message wording is to review |
| `queries.json` | the JSON shape of every query form -- key sets, value types, nullability, optional keys, enumerations of `mode`/`layout_mode`/`layout_kind`/`role`/`node_type`/`health`/`type` -- both read-only against whatever the guest holds and in states the exercise builds (each layout mode, a stacked container, two workspaces, a floating window) | controlled probes are strict: a missing field, a type change, a value no longer taken, a field now always null are regressions; read-only probes report only what falls outside the baseline's vocabulary |
| `execute.json` | every `execute` and `subscribe` leaf run at least once with a valid argument: exit status, reply (the literal `"Command executed successfully"` or its shape), whether it reported success, and whether a follow-up query saw the effect (or the documented reason it has none here) | exit, reply and success changes are regressions; an effect that disappears is a regression |
| `events.json` | the event kinds a `subscribe mach '*'` saw during the exercise and their payload shapes; which kinds followed which command; what a `subscribe cli` command receives (`RIFT_*` names, payload); that a filtered subscription only delivers its kind; that `unsub-mach` from another client leaves a subscriber alone | a kind no longer emitted, a payload field gone, a lost `RIFT_*` variable are regressions; per-command attribution is to review (it is timing) |
| `protocol.json` | read from `crates/rift-protocol` and `src/status.rs` on the host: the declared shape of every response type, the wire vocabulary (every request, command and event variant with its fields), and for each observed query form which fields the protocol declares and which the server sends on its own | a variant removed or changed, a declared field gone, are regressions -- this is where upstream's `commands.rs` shows up before anything runs |

Ids, frames, titles and paths are never recorded; shapes are. A baseline is
`baseline/<rift --version>/`, and `baseline/LATEST` names the newest.

## Running it

```bash
harness/cli-contract/run.py --baseline   # record (read-only probes, then the exercise under the VM lock)
harness/cli-contract/run.py --check      # compare the guest's build with baseline/LATEST
harness/cli-contract/run.py --selftest   # plant changes in copies of the baseline and prove each is reported
```

All three run on the host from the checkout. `--static` skips the exercise
(no lock, about twenty seconds); `--exercise-json FILE` reuses a saved
exercise result; `--against DIR` picks a baseline; `--allow-display-change`
compares across display sets, which is otherwise refused; `--offline` keeps
`--selftest` off the VM. `--check` exits 1 on any regression and writes this
run's recording to `/tmp/cli-contract-check/<version>/`.

The read-only half (help pages, invalid input, queries) needs no lock: with
`--static`, and in `--selftest`, it is piped into the guest's python over
`scripts/vm-ssh` (`python3 - --collect`) and runs alongside anyone. Every
invalid invocation runs with `RIFT_BS_NAME` naming a service nobody
registered, so one that unexpectedly passes validation fails with "not
registered" instead of reaching rift -- which is also how the recording knows
how far each one got. A full run is one job,
`scripts/vm-exec harness/cli-contract/run.py --exercise`, started for you by
`--baseline` and `--check` with `HX_LOCK_WAIT` defaulting to 3600: the
read-only half first, then the exercise, under the same lock, so the whole
recording describes one guest state. It takes about five minutes once it has
the lock (the queue for it can be far longer).

## What the exercise does to the guest, and puts back

It starts by making a desktop of its own on the built-in display with
`execute space create` -- so whatever the last harness left on the existing
desktops (tiled windows, a layout mode, a second workspace) stays out of the
measurement and every run starts from rift's defaults -- and ends by
destroying it with `execute space destroy` once it is empty. On it, it opens
five TextEdit documents of its own (`open -F`, so nothing restored from an
earlier session joins them) plus one left floating, tiles the five with
`chaos.tile_all`, and runs every variant in the layout system it applies to:
master ratio and count in `master_stack`, the strip in `scrolling`,
`toggle-stack` in `traditional` after `ascend`, `next`/`prev` in `stack`
(they walk a stack and do nothing anywhere else). After every step it checks
that rift is still running; if not, the step is recorded as having crashed it,
rift is restarted the way the batteries restart it, and the run stops.

Config values are set, read back and restored one by one, and the whole
runtime config is compared with the one found. `execute config save` writes
the runtime config over the guest's hand-commented `config.toml`, so the
original bytes are journalled to `~/rift-harness/cli-contract-restore/` (a
reboot does not clear it), put back at once and checked by hash; a run that
finds the journal refuses to start until a person has put the file back.
Mission control is a documented no-op (the guest config disables it). At the
end every test window is closed, TextEdit quit if it was not running, the CLI
subscription removed, the displays shown their starting desktops, and
`save-and-exit` is followed by `chaos.restart_rift` -- which, like every
battery reset, starts rift on a fresh `layout.ron`. Each of these is checked
afterwards and any failure fails the run loudly (`RESTORE FAILED: ...`).

## Not a regression

- **Read-only shapes follow the guest's state.** With no windows there is no
  `$[]` in `query windows`; with no tiled window `layout_position` is only
  ever null. That is why read-only probes only flag what is new, and the
  exercise builds every state it compares strictly.
- **`window next`/`prev` and `layout next-window`/`prev-window` do nothing
  outside a stack**, by design (yabai's `--focus stack.next`).
- **`resize-grow`/`resize-shrink`/`resize-by` act along a split of their axis
  above the selection.** In a tree whose top is a vertical stack a window can
  have no horizontal split above it; the exercise picks one that has.
- **Directions are picked from the tree's frames.** A window that spans the
  display has no neighbour across it, and a move that way is correctly a no-op.
- **`--index` counts displays left to right** (`screens_in_physical_order`),
  not in the order `query displays` lists them.
- **Event-to-command attribution is timing.** A kind can land on the step
  after the one that caused it; those findings are only ever to review. Two
  runs of one build differ in about five of them (`no longer followed by
  [...]`), so read them only when an event kind or payload finding is there
  as well.
- **The window server takes scrolling columns to the other display.** A
  column laid entirely off the display, or moved across the seam with the
  second display (left of the main one here), ends up on that display's
  desktop and leaves the workspace -- and so, sometimes, does a column whose
  centre is past the display's edge. The scrolling phase therefore runs two
  columns at `column_width_ratio` 0.4 (set for the phase and restored after
  it), the first selected, centred before it is scrolled so nothing nears the
  seam, and fetches back any window that leaves anyway; how many did is
  recorded (`windows_left_desktop`) and only ever reported for review. It also runs
  late, and every phase starts by focusing a tiled test window on the test
  desktop: a window taken a beat after the phase once left focus on the other
  display, and the workspace steps after it all acted on that display's
  desktop.
- **`scroll-strip` cannot scroll left of the first column** (offset 0 is
  the clamp), and any scroll moves the columns toward the seam. The exercise
  centres the selected column first and scrolls a tenth of its width.
- **Focusing a display focuses a window on it.** A display with nothing rift
  manages only gets the pointer and stays inactive, so the floating test
  window is moved there before the `display focus` steps.
- **`window close --window-id` makes the window key and posts Command-W
  straight after;** a key change still in flight sends the keystroke to the
  app's previous key window. The exercise focuses the target first.
- **save-and-exit never answers.** rift exits before replying and the client
  waits for good; the exercise gives it ten seconds and records exit 124.

## Recorded as this build does it (worth a look, not this harness's to fix)

- **Known fault, deliberately not exercised:** in bsp, `execute layout unjoin`
  or `consume-or-expel-window` on a leaf with a grandparent panics the
  reactor ("node without metadata", `bsp.rs`, reached through the menu bar's
  layout query) and takes the guest's rift down for every harness. The
  exercise runs both only in `traditional`, refuses to run them anywhere else,
  and checks after every step that rift is still alive: a step after which it
  is not is recorded (`rift_died`), rift is restarted the way the batteries do
  it, and the rest of the run is skipped.
- `execute layout move-node|join-window|consume-or-expel-window <bad
  direction>` panic in the client (exit 101, `Direction::from(String)`),
  where every other bad direction is a clean `Error:`.
- `execute config set-mouse-follows-focus`, `set-mouse-hides-on-focus` and
  `set-focus-follows-mouse` can only turn the setting off: the `bool`
  positional is a clap SetTrue flag no argument can set, so the bare
  subcommand sends `false` and `true`/`false` are rejected ("0 values
  required"). Upstream v0.8.6 fixed it with `ArgAction::Set`.
- Negative numbers need `--` (`adjust-master-ratio -- -0.1`): clap reads
  `-0.1` as a flag, and `resize-by`'s own help shows `--amount -0.10`, a flag
  this build does not have (it is positional).
- `execute config set-workspace-names` refuses more names than
  `default_workspace_count`.
- `query workspaces --space-id N` and `query workspace-layout --space-id N`
  create a workspace for any N, a desktop or not, and it is persisted to
  `layout.ron`.
- Out-of-range indices (`workspace switch 999`, `display focus --index 99`,
  `space switch-to 99`) report success and do nothing; `space move-window 99`
  is the one that says "there is no macOS space 99".

## Known gaps

- `rift service ...` and `rift sa ...` are recorded as help pages and as
  rejected input only: every valid subcommand installs, stops or kills
  something on a guest other harnesses share.
- `trace start` to an unwritable path is not run: `Record::new` unwraps
  `File::create`, so it would abort the guest's rift.
- `window close` without `--window-id` (it closes whatever is focused) is not
  run; the `--window-id` form is.
- Mission control with its overlay enabled, and the protocol requests the CLI
  cannot send (`*_for_display`, `move_workspace_to_display`,
  `toggle_window_floating_with_options`), are only in the wire vocabulary.
- `query workspaces --space-id` and `query workspace-layout --space-id` are
  read-only probes only for desktops some display shows: asked about any other
  id they create a workspace for it. The exercise records that as a side
  effect of the server-side cases, and its final restart clears them.
