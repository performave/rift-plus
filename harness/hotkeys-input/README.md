# hotkeys-input

Whether a bound key, pressed for real, reaches rift and runs its action — and
whether every key that is not rift's still reaches the app. Recorded on the
current build so that the build after the upstream v0.8.6 merge, which
rewrites input handling (`src/actor/input.rs`, upstream's combined event tap,
its tail-appended tap, binding modes and key sequences), can be told exactly
what changed.

The last merge broke every mouse gesture by taking upstream's tap mask, and the
fork's hotkeys were once all stolen by skhd's tap; neither failed a test. This
harness presses keys in the guest the way a keyboard does and reads three
things back for each one: the flight recorder (the input thread's `tap` act
consuming the KeyDown, then the reactor's `Command` event), the effect (the
window server's frames through `taptool windows`, `rift query` for intent, and
the test app's own record of which window is key and which keys it got), and
whether the key reached the app.

Config *parsing* of hotkey strings is `config-compat`'s; pointer gestures are
`pointer-resize`'s and `drag-drop`'s. This harness owns the press.

## Coverage

| id | what | how |
|---|---|---|
| Hotkey actions (inventory) | every `[keys]` action the config accepts: 97 bindings of 66 actions, all 59 the inventory lists and the 7 it does not (`save_layout`, `autosave_layout`, `restore_layout`, `dump_trace`, `record_trace`, `show_timing`, `toggle_window_floating_with_options`), several in more than one shape because each shape takes its own path to the reactor (`"next_workspace"` goes through the window manager, `{ next_workspace = true }` straight to the reactor; likewise `close_window`, `toggle_window_floating`, `move_window_to_workspace`, `exec` as string and array), and every direction of the directional ones | `actions` |
| IN-01 (live half) | keys without a character, pressed live: Backspace (`ca + Backspace`), arrows, F1–F12, punctuation (`Comma`, `Slash`, `Quote`, `BracketLeft`/`Right`, `Backslash`, `Equal`, `Minus`, `Semicolon`, `Period`) | `actions`; the round trip itself stays `unit:hotkey::*` |
| IN-02 | the tap chain: a competitor at the HID or session tap point, head-inserted or tail-appended, listening, passing or swallowing, started after rift (`input`) and before it (`restart`); `CGGetEventTapList` before, during and after | `input`, `restart` |
| harness idea 2, hotkey half | "posts every bound hotkey through CGEvent, expecting the `tap` act followed by the matching `Command` event" | `actions` |
| WL-13 / SP-11 | the tile key with an unmanaged window in front, and on a deactivated desktop, must change nothing | `input`, `actions` |
| — | the wrong modifier set, an unbound key, both reaching the app; side-specific bindings (`RAlt + F8`) and a generic one pressed with the right key | `input` |
| — | key repeat on a held binding (autorepeat-flagged and unflagged), ten quick distinct presses, a 300-key burst, a binding pressed during a modifier drag | `input` |
| — | the tap's recovery after the window server disables it (rift stopped for 3 s with a hotkey pressed into the stall) | `input` |
| — | `save_and_exit` and the restart that restores the layout; Mission Control's overlay with `enabled` at startup | `restart` |

Not covered: IN-03 (a key press after a click marks the next focus change;
`focus-warps`' territory), `focus_follows_mouse_disable_hotkey` (config-compat
found it breaks `config set`), and everything under "Gestures" below.

## Running it

```bash
harness/hotkeys-input/build-helpers.sh            # once per guest: builds keytool, taptool, keysink
harness/hotkeys-input/run.py --baseline           # all three parts; writes baseline/<rift --version>/
harness/hotkeys-input/run.py --check              # all three parts; compares with the newest baseline
harness/hotkeys-input/run.py --check --part input # one part
harness/hotkeys-input/run.py --selftest           # offline fault injection + the live selftest part
harness/hotkeys-input/run.py --selftest --offline # offline only, no guest
harness/hotkeys-input/run.py --compare A.json B.json
harness/hotkeys-input/run.py --baseline --via-cli # calibration: baseline/<version>/calibration-actions.json
harness/hotkeys-input/run.py --check --via-cli    # against the newest calibration
harness/hotkeys-input/run.py --import <guest path> # keep a result a by-hand vm-exec run printed
harness/hotkeys-input/run.py --write-fixture      # regenerate fixtures/all-actions.keys.toml

# one part by hand, exactly what --baseline/--check run for each part:
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/hotkeys-input harness/hotkeys-input/run.py --part actions
```

On the host the script only drives `vm-exec` (one locked job per part,
`HX_LOCK_WAIT=14400` by default, so it queues behind other harnesses) and keeps
the baselines; it never posts a key or installs a tap there. Each part prints
`rift --version` first, writes its result to
`~/rift-harness/hotkeys-input/results/` in the guest, and the host fetches it.
Run the host commands in the background or with a long timeout: killing the
host side while the guest job runs leaves the job running under a released
lock.

Run time once it has the lock: `actions` about four minutes (its halves,
`layout` and `system`, were measured at 162 s and 84 s, and run alone too);
`input` and `restart` have not run yet and are estimated at four and six;
the live `selftest` part 20 s.

Exit status: 0 as expected / no regression; 1 an action did not behave as its
expectation says (baseline) or a regression (check), an invariant broke, or
vm-exec found no rift after the job; 2 could not measure (keytool may not
post, rift not running, secure input on, the fixture did not take, the test
windows went missing); 3 the guest's own config could not be
verified back in place — the backup is then at
`~/rift-harness/hotkeys-input/config.backup.toml` with a `RESTORE-PENDING`
marker beside it, and the next run puts it back before doing anything else.

### The helpers

Three single Objective-C files in `helpers/`, each with its `clang` line at the
top, built in the guest into `~/rift-harness/bin` by `build-helpers.sh` (which
refuses to replace a binary of the same name it did not build).

**`keytool` and `taptool` need Accessibility in the guest, once.** Started by
a `vm-exec` or `vm-run1` job, each helper is judged by TCC on its own, which
is why `dtool` and `mtool` have rows of their own; over plain ssh TCC judges
`sshd-keygen-wrapper` instead, whose Accessibility the guest denies, so
`keytool access` over `scripts/vm-ssh` reads `post=0` whatever the helper's
row says. Ask from `scripts/vm-run1`, where the harness posts from. A post
TCC does not allow is dropped without a word and puts a permission dialog
(`universalAccessAuthWarn`) on the guest's screen, so every part asks
`keytool access` / `taptool access` first and refuses to measure (exit 2)
rather than report every action as undelivered. The grant must be keyed on
the path with no code requirement, as dtool's is, or every rebuild of the
helper loses it. It is the developer's to make, in the guest:

```bash
sudo sqlite3 '/Library/Application Support/com.apple.TCC/TCC.db' "
  delete from access where client in ('/Users/vm/rift-harness/bin/keytool','/Users/vm/rift-harness/bin/taptool');
  insert into access (service, client, client_type, auth_value, auth_reason, auth_version, flags) values
    ('kTCCServiceAccessibility', '/Users/vm/rift-harness/bin/keytool', 1, 2, 4, 1, 0),
    ('kTCCServiceAccessibility', '/Users/vm/rift-harness/bin/taptool', 1, 2, 4, 1, 0);"
```

and then, from the host, `scripts/vm-run1 '~/rift-harness/bin/keytool access'`
prints `post=1`. The guest has had the grant since 2026-11-23.

Without the grant, `--via-cli` runs the `actions` part with `rift execute` doing
what each key would have done. It proves the effect checks and the undo
steps, and records what each action does, but not the keyboard path: it is
kept as `calibration-actions.json`, compared only with another calibration,
and never stands in for a keyboard baseline.

- `keytool` posts keys the way a keyboard does: a FlagsChanged per modifier
  going down with the device-dependent side bits, the key, a FlagsChanged per
  modifier coming up, and a final flags-clear, because synthetic events latch
  the window server's modifier state (`docs/tracing.md`). Also held keys with
  autorepeat, bursts, and a modifier drag with a key pressed half way.
- `taptool` lists every event tap (`CGGetEventTapList`), holds a competing
  keyboard tap of any shape for a fixed time (it exits on its own, so a dead
  harness cannot leave a tap stealing keys), and reads the modifier flags
  state, secure input, the pointer and a process's on-screen windows.
- `keysink` is the test app: plain resizable windows that take any size, a
  log of every key event it is handed with the key window's title, and a state
  file naming the key window. It is both the tiling subject and the oracle for
  "did the app get the key".

## What a run does

Each part is self-contained: it backs up `~/.config/rift/config.toml` byte for
byte, writes the fixture over it (hot reload; the run waits until `config get`
binds every fixture key), starts keysink with four windows (`hk-1..3` tiled by
an app rule, `hk-float` floating), writes the fixture again with the windows'
ids (for `focus_window`, `swap_windows`, `close_window { window_server_id }`
and `move_window_to_display { window_id }`), and builds a canonical bsp tree by
floating and re-tiling the three in order. Every scenario starts from that
tree (`ensure`), rebuilding it when an earlier one left it otherwise. At the
end, after the verdicts: competitor taps killed, keysink quit (its windows go
with it), extra virtual workspaces destroyed, the original config written
back and verified twice (file SHA-256, and `config get` equal to what it was,
binding order aside), rift restarted on it if the part had restarted rift on
the fixture, the shown desktops put back. Each of those is an invariant that
fails the run.

The fixture is the guest's own config with its `[keys]` replaced by
`fixtures/all-actions.keys.toml`, three app rules for keysink put ahead of the
developer's, and Mission Control enabled. The developer's spellings are kept
wherever the developer binds the action (`"Alt + S" = { focus_display =
"left" }`, `sa`/`ca` combinations); the rest are Ctrl+Alt+Shift chords, which
type nothing and which macOS binds to nothing. Not the developer's `ca + Q`/`ca
+ R` (they stop or restart a Homebrew service) or `sa + S`/`sa + G` (they shell
out to a `rift` that is not on launchd's PATH in the guest).

**Delivered** means a consumed KeyDown `tap` act in the press's slice of the
recorder and, for actions that reach the reactor, a `Command` event of the
expected variant. Each press is bracketed by two marks -- `rift execute
save-layout` to a path of the run's own, whose `Ev` line the reactor writes
before the CLI hears back -- and owns the ring's lines between them, in the
ring's order. No clock is compared: tying the ring's `ms` to the wall clock
through a dump's `Flight` line was off by more than a press's length (a full
32 MB ring takes seconds to dump), and every press then owned its
predecessor's `Command`. Between the marks only the press and read-only
queries happen; rift's autosave heartbeat is dropped by path. The marks cost
two `Saved layout` lines in rift's logs per press. The recorder is read every
twenty presses so the ring cannot wrap past the early ones, and before every
press that may kill rift, whose ring dies with it. `record_trace` is read
back from its own recording, because while one runs every trace line goes
there instead.

**A press that kills rift** is a result: it is recorded with rift's panic
line from `/tmp/rift.err`, rift is started again on the fixture, and the run
goes on; the run then fails the invariant "rift survives <press>", and
teardown restarts rift once more on the original config. `--check` calls a
crash the baseline did not have a regression, and one it had "still broken".

**Effect** is a predicate per action on before/after snapshots, polled until
it holds or a timeout passes (or, where nothing should happen, after the
timeout once): the key window moved in the pressed direction; the window's
centre moved the way `move_node` pushed it; every centre reflected across the
display's axis for `mirror`; the float centred for `{ center = true }`; the
frame equal to the visible frame (`toggle_fullscreen`) or inset by the outer
gaps (`toggle_fullscreen_within_gaps`); the master column wider; the selected
node a container after `ascend`; the workspace count and the active
workspace; the desktop a display shows; the pointer on the other display; the
exec marker's line count; `Config reloaded successfully`, `Tree`,
`Histograms` and JSON in rift's logs; a file written; and so on.

`--check` calls a regression: an action no longer delivered, an effect no
longer seen, a key that used to reach the app now swallowed or one that used
to be swallowed now reaching it, an action firing more often per press, a
hotkey that a competitor now takes, a scenario missing, a broken invariant.
Changes to review: anything that started working, a different `Command`
payload, different counts and tap-chain observations, a changed guest config.
Recordings from different display sizes are refused.

## Gestures cannot be produced in the guest

The guest has no multitouch device, so the swipe and scroll paths rift reads
from IOHID never fire, and none of `[settings.gestures]` or
`[settings.layout.scrolling.gestures]` is covered here. `mtool gesture` can
post the two CGEvent-level gesture shapes (a dock-swipe's fields 110/123 and a
processed gesture's phase in field 132), but not the raw contact frames rift
decodes for swipes. A hardware recording would need:

- a Mac with a built-in or Magic trackpad, rift running the build under test,
  `settings.gestures.enabled = true` (and `layout.scrolling.gestures.enabled`
  with a scrolling desktop for the strip gestures), at the finger count and
  `distance_pct` of the config being tested;
- `rift execute trace start <file>` before and `trace stop` after a fixed
  script of swipes — three- or four-finger left and right, a short one under
  `distance_pct`, a diagonal past `swipe_vertical_tolerance`, one with a
  resting palm, one with `consume_dock_swipe` on and off — so the `Ev`, `Act`
  and `Sys` lines carry what rift decided per contact frame;
- the IOHID contact frames themselves, which the trace does not keep (only
  the decisions), recorded alongside with an `IOHIDManager` logger if the
  merged decoder is to be replayed against the same input;
- the same script on the pre-merge build in the same sitting, for the diff.

## False failures in this area

- **A modifier latched by someone else's synthetic events.** The guest was
  found with Command latched in the HID system state (`taptool flags`: `hid=0x20100000`),
  left by an earlier `dtool key … cmd`, which posts the key with flags and no
  FlagsChanged to release them. It turns plain synthetic clicks into Cmd-clicks
  and makes rift's tap-recovery read Cmd as held. Each part records the flags
  it found (`env.flags_found`) and clears them first.
- **Secure input** (a password field anywhere) hides every key from every tap;
  each part checks `taptool secure` and refuses to measure while it is on.
- **The test app not in front.** A key reaches whichever app is active, so a
  "pass-through" that nobody received is first a focus question: every
  scenario focuses its window through rift, falls back to the app activating
  itself, and checks keysink's state file before pressing.
- **`toggle_stack` does nothing in bsp** by design; the harness presses it in
  bsp (expecting nothing) and again on a traditional tree's selected container.
- **`show_mission_control_*` do nothing after a hot reload.** The overlay's
  actor reads `ui.mission_control.enabled` only at startup and never sees a
  reload, so under the hot-reloaded fixture these keys are consumed and do
  nothing (`actions`); the `restart` part starts rift on the fixture and sees
  them work. This is the current build's behaviour, not the harness.
- **`restore_departure_layout`** acts only when a display departed with a
  record standing; on a quiet guest it changes nothing.
- **`switch_to_space N` is a global index** (memory
  `space-switch-to-is-global-index`); the harness picks `N` from `dtool
  spaces`' order. Space, desktop and window ids are never compared across runs.
- **The press window and rift's own commands.** The autosave heartbeat is
  filtered by its path; anything else rift commands on its own inside a
  press's slice (none seen) would be counted against that press.
- **Dead hotkeys while the CLI works** is a tap-chain question first (IN-02):
  `env.taps_before`/`taps_after` hold the whole `CGGetEventTapList`.

## The current build (0.5.10-plus.9+a51dbac1e50d.dirty)

**The keyboard baseline** was recorded on 2026-11-22, once the helpers had
their grant: `actions.json` (102 presses, 89 as expected), `input.json` (28 of
28) and `restart.json` (11, 8 as expected), and the live selftest passed. What
it records as not behaving as expected is all the build's own:

- `ascend`/`descend` in bsp, and `scroll_strip`, `snap_strip` and
  `center_selection`, move nothing (as the calibration below found).
- The virtual-workspace keys vary from run to run: one run's
  `create_workspace` made no second workspace, so the scenarios after it
  skipped; in the next, `move_window_to_workspace` with a table and
  `destroy_workspace` did nothing.
- `focus_display` leaves the pointer or the active display behind;
  `move_workspace_to_display.left` takes only the focused window across.
- The tile key on a deactivated desktop acts (SP-11).
- `close_window` by id closes the window that was in front (keysink's log
  shows Command-W arriving with `key=hk-1`; fixed on main in `2e962350`, after
  this build), and a closed window stays in `query windows` for seconds, so
  neither close reads as done. keysink's log is the witness here, not rift.
- bsp `join_window`, `unjoin_windows` and `consume_or_expel_window` on a leaf
  with a grandparent kill rift (`bsp.rs:2167`), the `restart` part's three.
- The tap chain: rift's tap sits at the head of the HID chain, so a session
  tap never takes its keys, and an HID tap head-inserted after rift does
  (`tapchain.hid.head.swallow`, rift fires 0).

What was measured on 2026-11-22, through `--via-cli` (`rift execute` sending the
very `Command` each binding sends; the recordings are in
`baseline/0.5.10-plus.9+a51dbac1e50d.dirty/calibration-2026-11-22/`, made by the
harness as it stood then): the setup, the double fixture install, the canonical
tree, every effect check, every undo and the teardown (config restored and
verified, windows closed, desktops as found) all held, and of the 84 action
scenarios with a CLI form, 69 behaved as expected. Of the other 15, seven are
rift's (1 to 4 below; 5 behaves as designed but is worth knowing):

1. **bsp `join_window` kills rift.** `layout join-window down` on the top of
   the canonical tree's vertical pair: `thread 'reactor' panicked at
   src/layout_engine/systems/bsp.rs:2167:25: internal error: entered
   unreachable code: BSP layout contains a node without metadata`. The
   coordinator saw `unjoin` and `consume-or-expel-window` on such a leaf do the
   same. The hotkey sends the same `Command`, so the binding kills rift too;
   the `restart` part presses all three on purpose and expects rift to live.
2. **`ascend`/`descend` move nothing `query layout` reports in bsp**: the
   selected node stays the leaf. In traditional the selection goes to the
   container and back, as it should.
3. **`scroll_strip`, `snap_strip` and `center_selection` move nothing on
   screen.** The `Command` arrives; the engine answers `changed: false`
   (`engine.rs`, the `ScrollStrip`/`SnapStrip`/`CenterSelection` arms), so no
   arrange follows. Gestures arrange for their own reasons; a key does not.
4. **`focus_display` onto a display with no windows parks the pointer at
   (0, 1168)**, the main display's bottom-left corner, outside the target
   display (x -1920..0, visible to y 1080), while rift does make that display
   the active context. `focus_display` back onto a window warps correctly.
5. **`show_mission_control_*` are consumed and do nothing after a hot
   reload** (the overlay's actor reads `enabled` only at startup; see "False
   failures"). The `restart` part covers them with `enabled` at startup.

And eight were the harness, fixed since and not yet re-run: the resize keys
were aimed at a window with no vertical neighbour; `move_mouse_to_display` and
`move_window_to_display { selector = <index> }` counted displays in `query
displays`' order, where rift counts them left to right; keysink had no Close
item, and rift closes a window by posting Command-W to its app rather than
pressing its close button (an app without one ignores `close_window`); and the
crash in 1 took the virtual-workspace scenarios and one press's recorder slice
with it. An earlier run, before the crash, saw `create_workspace`,
`next/prev_workspace`, `switch_to_workspace`, `switch_to_last_workspace`,
`prev_workspace = false` (wraps) and `move_window_to_workspace = "next"` all
work, and `next_workspace = true` correctly stay put with only empty
workspaces ahead.

From the code, to be confirmed by the `input` part:

- **IN-02 is stale.** rift's tap is head-inserted at `kCGHIDEventTap`, not
  `kCGSessionEventTap` (`src/sys/event_tap.rs`; upstream `2ec98815` "perf:
  combine event taps", taken at the v0.5.10 sync), and `taptool list` in the
  guest shows it there: `point=hid options=active mask=0x14de` (KeyDown and
  FlagsChanged, not KeyUp; the mouse buttons and both drags). A session-level
  tapper like skhd can no longer take rift's keys; an HID-level tap
  head-inserted *after* rift can, and the `input` part expects exactly that
  (`tapchain.hid.head.swallow`: rift fires 0). Upstream v0.8.6 tail-appends
  instead (`80d54f0d`, #614, "so active taps installed earlier at the HID level,
  such as Raycast's Hyper Key remap, see events before rift does"), so after
  the merge a tap that started *before* rift goes first:
  `tapchain_before_rift.hid.*.swallow` will flip from 1 to 0.
- rift passes the KeyUp of a consumed hotkey through to the app (the mask has
  no KeyUp), and tells a repeat by the autorepeat field alone: a held key fires
  once, a key that chatters without the field fires on every down.

## After the merge

Checked on 2026-11-22 against the sync branch's build (`9e6e6f03`): `input`
unchanged, and the tap placement with it, since the fork keeps its head
insert; in `restart` the Overview opens with previews off and the three bsp
crashes are gone; in `actions` `scroll_strip`, `snap_strip`,
`center_selection`, `focus_display` and `move_workspace_to_display` now work,
the by-id close still closes the wrong window (the fix landed after), and
`restore_layout` once brought back the wrong tree after a workspace's round
trip to the other display. Both are fixed: the close raises its target
first (`ebf25b9b`), and the size a cross-display move clamped is asked for
again after a moment (the sync branch's `863c344f`; the short size had cost
the restore its match for hk-1, keysink having no bundle id). On the
branch's `55c0ff19` the `actions` part has no regressions. The sync
branch's `docs/upstream-sync-log.md` holds the detail.

`--check` against this baseline before recording a new one. The things most
likely to move, and how they will read:

- upstream appends its tap behind existing HID taps: `tapchain_before_rift.*`
  will show a competitor that started first seeing (and, swallowing, taking)
  the hotkey — a regression by design of the comparison, and the decision of
  whether to keep the fork's head insert;
- a combined tap that also consumes KeyUp, or stops passing FlagsChanged, shows
  in the pass-through scenarios' `app_keydowns` and in `tap.other_tap_acts`;
- binding modes and key sequences are new surface the fixture does not bind;
  add them to `BINDINGS` once the fork has them, and say so in this file;
- a renamed act or `Command` shape changes `tap.raw_type` or `command`, which
  is reported as a change to review, never silently matched.
