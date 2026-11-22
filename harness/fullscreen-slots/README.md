# fullscreen-slots

Does a window that leaves the layout for a moment come back to its own slot?
Native fullscreen, rift's own fullscreen, minimise and Cmd+H, each in bsp,
traditional and the stack layout, with nothing in between, with a desktop
switch in between, and with a display churn in between.

This is harness idea 10 in
[docs/regression-catalogue.md](../../docs/regression-catalogue.md). It records
what the build in the VM guest does **today**, gaps included, before upstream's
slot preservation (`0677b05`, PR 647) is ported over
`src/actor/reactor/fullscreen_slots.rs` and the minimise restore in
`events/window.rs` ([docs/upstream-sync.md](../../docs/upstream-sync.md),
"Standing decision: take upstream's slot preservation"). The post-port build
is then checked against that record: a fact that got worse is a regression, a
fact that got better is a change to review, and the changes the port is
expected to make are marked as such.

It is a black box. It drives rift through `rift-cli` and the window server
(`dtool`), reads geometry from the window server and intent from `rift
query`, and never calls into the layout engine, which is what the port
replaces.

## The scenarios

A scenario is `<layout>.<action>.<between>`; `run.py --list` prints all fifty.

| axis | values |
| --- | --- |
| layout | `bsp`: the spiral the insertion order A1, A2, B1, B2 makes, A1's split widened by one `resize-grow`. `traditional`: three columns, the middle one A2 over B1, made with `join-window right` and `toggle-orientation`, A1 widened. `stack`: the stack layout system, all four in one stack. |
| action | `rift-fs` and `rift-fs-gaps` (`window toggle-fullscreen`, `toggle-fullscreen-within-gaps` on B1); `min-float` (miniaturize on the float F); `min-tiled` (miniaturize on B1); `hide` (Cmd+H's hide on fsslots-a, which holds A1, A2 and the float F); `native-fs` (the green button's toggleFullScreen on B1) |
| between | `still` (nothing); `switch` (`space switch-to` the main display's other desktop and back, a global index, SP-07); `churn` (a third virtual display attached and detached) |

Plus two extras: `bsp.min-tiled.command` (a `layout balance` while B1 is
minimised, FS-08) and `bsp.order-in.switch` (FS-05: B2 moved to the other
desktop and back with `space move-window`, which leaves a stale slot, then
three desktop switches that must not move a tile).

The cast is opened by each run and closed at its end: two instances of the
harness's own app, [fsapp.m](fsapp.m), built in the guest into
`~/rift-harness/bin/fsapp` (with a `.sha256` stamp of its source; a binary of
that name without the stamp is somebody else's and is left alone).
`fsslots-a` holds A1, A2 and the float F, `fsslots-b` holds B1 and B2, so
Cmd+H takes two of the four slots and the float while the other two stay.
Each instance reads `<name>.cmd` in `/tmp/fsslots/` every 50ms and writes
`<name>.state` after every command: key, min, unmin, fs, hide, unhide, quit,
each aimed at one window by title. Every action first makes its window key
(the instance activates and makes it key, rift is asked to focus it, and it
counts once the instance is in front and rift calls it focused), as a user
acts on the window they are in.

The harness first drove TextEdit documents and Safari windows. The shared
guest defeated that: other harnesses leave documents and Safari windows on
hidden desktops and in fullscreen spaces, macOS activating an app goes to
wherever its other windows are, and new documents opened on the probe
display, on a hidden desktop, once inside somebody else's fullscreen space,
while keys posted to the front window went to the wrong one. No baseline was
recorded with that cast.

### What each scenario records and judges

Readings before, while away (once after the action, again after the switch or
the churn) and after the return, each taken only once two readings 0.6s apart
agree. A reading is rift's tree for the home desktop, normalised to labels
(`h[A1:.55 v[A2:.50 h[B1:.50 B2:.50]:.50]:.45]`: kind, children, each child's
share of its parent), the floating set, rift's slot frames, the window
server's frames (`dtool frames`) and both sides' display counts. Through the
return, a sampler reads the window server's frames every 150ms.

**Invariants** fail any build, the baseline included:

| id | what |
| --- | --- |
| I1 | every window is listed on its desktop again |
| I2 | nothing is left minimised, hidden or in native fullscreen (`dtool winfs`) |
| I3 | the window server has every tiled window in its slot (within 3pt) |
| I4 | no empty slot on screen after the return, nor while away (`I4.awayN`, when the home desktop is on screen) |
| I5 | rift lists as many displays as the window server, also while one shows a fullscreen space |
| I6 | no `fullscreen_slot` outcome that loses a slot (`landed elsewhere; dropped`, `nothing matched`), no `stale slot replaced` during a churn (FS-06), no `restored without it; slot kept` repeating (FS-05) |
| I7 | the float is floating, where it was |
| I8 | no tiled windows overlap (a stack's members excepted) |
| I9 | no overlap or empty slot lasting a second after the return (the sampler) |
| I10 | no rift fullscreen mark left behind |
| O1, O2 | `order-in` only: no tile moves across three switches, no slot replayed on every switch |

**Facts** are what this build does, and what `--check` compares:
`exact_slot` (same nesting, kinds and shares), `order_same`, `shape_same`,
`shares_same`, `targets_tiled_after`, `floating_after`, `leaf_kept_while_away`
(is the window's leaf still in `query layout` while it is away), the trees
while away, `away_display_space` (`null` while the display shows a fullscreen
space), and the flight recorder's acts for the cast: `fullscreen_slot`
outcomes, `hidden_tile_untiled`, `native_tab` and `layout_stale_cache`.

## Coverage

| catalogue | how |
| --- | --- |
| FS-01 | `*.native-fs.still`, `*.native-fs.switch`: exact slot, the `fullscreen_slot` outcomes. Across a churn: chaos `native-fullscreen-across-churn` (excluded here) |
| FS-02 | seen, not steered: whichever announcement comes first is the window server's choice; the outcome is what is judged |
| FS-03 | `*.native-fs.*`: `targets_tiled_after` (back tiled, not floating) |
| FS-04 | `*.native-fs.*`: the return's `ordered in; restoring` outcome |
| FS-05 | `bsp.order-in.switch` (O1, O2, and the measured lead of the order-in over `SpaceStateChanged`); every `*.switch` (I6) |
| FS-06, FS-07 | `*.churn` for the minimise, hide and fullscreen-within-gaps cases (I6, exact slot) |
| FS-08 | `bsp.min-tiled.command` |
| FS-09 | not reproduced: nothing is on the churn monitor for macOS to carry. chaos `become-main` |
| FS-10 | I3 after every return |
| FS-11 | `*.rift-fs.*` round trips (not the "window joining beside it" half: layout-ops) |
| FS-12, FS-13 | not covered: a lone window filling its tile, and an app making itself fullscreen by resizing, are layout and lifecycle questions; FS-13 needs an app that resizes itself |
| FS-14 | `*.min-float.*` (I7), `*.min-tiled.*`, `*.hide.*` |
| `space: null` (catalogue "Harness false failures"; memory `fullscreen-space-reads-as-lost-display`) | `*.native-fs.*`: I5 and `away_display_space` |
| SP-07 | every switch goes by global index in the window server's order and is checked to have taken |
| IC-09, IC-10 | observed: `is_tiled`, `query layout` refusing a desktop nobody shows |
| WL-10, TR-04 | the acts above are collected for every scenario |

Deliberately not here: native tabs and app relaunch (`window-lifecycle`),
rift's layout operations in general (`layout-ops`), fullscreen while the
display set changes (chaos `native-fullscreen-across-churn` and
`fullscreen-across-churn`, which drive exactly that; `native-fs.churn` and
`rift-fs.churn` are excluded rather than duplicated), and the three
`displaced_windows` modes: the churn monitor never holds a window, so the
mode has nothing to act on.

## Running it

Everything that moves a window runs in the VM guest under the vm-exec lock,
never against the rift serving this Mac. On the host, `run.py` only queues,
ingests and compares.

```bash
# record: queue the guest run, then write baseline/<rift --version>/
python3 harness/fullscreen-slots/run.py --baseline --layout bsp --between still,switch

# the same guest run by hand; --ingest then writes the saved log into baseline/
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/fullscreen-slots \
    harness/fullscreen-slots/run.py --baseline --layout bsp --between still,switch > run.log
python3 harness/fullscreen-slots/run.py --ingest run.log

# compare a build with the newest baseline (pushed along with the harness)
python3 harness/fullscreen-slots/run.py --check --layout bsp

python3 harness/fullscreen-slots/run.py --selftest        # offline, no VM, seconds
python3 harness/fullscreen-slots/run.py --selftest-live   # in the guest: a wrong state must fail
python3 harness/fullscreen-slots/run.py --report          # the newest baseline as a table
python3 harness/fullscreen-slots/run.py --list
```

`--layout`, `--action` and `--between` take comma lists, `--only` scenario
names or globs. A run stops starting scenarios after `--budget` seconds (480
by default), so that with setup and teardown a locked run stays under ten
minutes; what it did not start it says so. The whole matrix takes several
runs, one per layout and `between`; `--fetch` copies the guest's own copies of
its recordings (in `~/rift-harness/out/fullscreen-slots/`) when a log was
lost.

Exit status: 0 clean; 1 an invariant failed (`--baseline`) or a regression
(`--check`); 2 a scenario could not be driven or the run aborted; 3 **the guest
was not left as found** (a fullscreen space, an attached monitor, a display
reading `space: null`); 4 **the run is void**: rift's pid changed during the
run, or vm-exec printed `rift is NOT running after this run`. A void run is
never written into `baseline/`, whatever it printed; re-run it.

Every run starts by checking the guest: rift answers (vm-exec restarts a dead
one first; its pid is kept and compared at the end), rift and the window
server agree on the displays, no fullscreen space is open (by space type,
`CGSSpaceGetType` == 4, since nothing rift reports can tell an unshown
fullscreen space from no fullscreen at all), the main display has a second
desktop, and no window of another run is tiled on the home desktop (it is
floated and noted). It records the display set, each display's frame and
visible frame, and the Dock's side, auto-hide and the display it sits on
(`dock` in `runs/*.json`), because other harnesses change all of these between
runs and they move the tiling area. Only the main display's size has to match
for a check; a difference in the rest is printed with the findings. It ends by
taking everything out of fullscreen, unminimising and unhiding, detaching its
monitor, putting the home desktop's layout mode back, quitting its two
instances (each also quits on its own when the harness that started it
goes), and showing the desktop the display showed at the start.

## The baseline (rift 0.5.10-plus.9+a51dbac1e50d)

Recorded 2026-11-22 in three locked runs, one per layout, on the main
display at 2147x1168 with the probe display to its left: 47 of the 50
scenarios. `E` the exact slot, `O` the order kept with a split moved, `X` the
order changed, `!n` invariants failed, `?` not measured:

| bsp | still | switch | churn | traditional | still | switch | churn | stack | still | switch | churn |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| rift-fs | E | E | - | rift-fs | E | ? | - | rift-fs | E | ? | - |
| rift-fs-gaps | E | E | E | rift-fs-gaps | E | E | E | rift-fs-gaps | E | E | E |
| min-float | E | E | E | min-float | E | E | E | min-float | O | O | O |
| min-tiled | E | E | X!2 | min-tiled | X | X | X | min-tiled | X | X | X |
| hide | X | X | X | hide | X | X | X | hide | E | X | X |
| native-fs | X | X | - | native-fs | X | X | - | native-fs | X | E | - |

`bsp.min-tiled.command` came back `O`. Not measured: `bsp.order-in.switch`
(B2 would not take focus on the other desktop), and `rift-fs.switch` in
traditional and stack (the switch to the other desktop did not take while B1
was in rift's fullscreen). In `bsp.min-tiled.churn` two invariants failed:
while B1 was minimised across the churn, 32% of the tiling area was covered
by no tile.

This is the fork before upstream's slot preservation: hide and native
fullscreen change the order almost everywhere (Cmd+H had no slot restore at
all), and minimise keeps the slot in bsp only. The port is expected to turn
those cells to `E`; a cell that goes from `E` to anything else is the
regression to look for.

## False failures in this area

- **`space: null` is native fullscreen, not a lost display.** While B1 is
  fullscreen the main display reads `space: null`, `active_space_ids: []`.
  The harness counts displays (I5) instead of reading `space`, and records the
  `null` as a fact.
- **`query layout --space-id` refuses a desktop nobody shows** ("Space or
  workspace not found"), the home desktop included while its display shows the
  fullscreen space. Such a reading is unreadable, not empty; geometry and
  holes are judged only on readings where the home desktop is on screen.
- **A window in native fullscreen cannot be focused through rift.** The
  exit is sent by the window's own instance, which makes it key (taking the
  display to its fullscreen space) and toggles it out; `dtool winfs` is asked
  before every toggle, because a second one takes the window back in.
- **`osascript` hangs in a LaunchAgent**, which is one reason the cast is an
  app of the harness's own that takes its commands from a file.
- **Other harnesses' TextEdit and Safari windows** are never part of the
  cast. A fullscreen one an earlier run left is cleared before measuring
  (`clear_foreign_fullscreen`), and the run refuses to start if it will not
  clear.
- **The probe display at x=-1920 belongs to the guest's fixture.**
  `chaos.plug`/`unplug`, `reset_between_scenarios` and
  `clear_native_fullscreen` all boot it out or assume one display, so none of
  them is used. The churn is a third display with an identity of its own
  (`mon-fsslots`, serial 106 in `fixtures/matrix.json`); a new identity leaks
  one ICC profile, once.
- **rift is not restarted between scenarios** (a restart would untile every
  other harness's windows), so a slot an earlier scenario left in
  `fullscreen_slots.rs` can still be there. The scenario order is fixed, so a
  baseline and a check see the same history.
- **A churn can leave an empty desktop behind** (memory
  `churn-leaks-empty-desktops`). Teardown reports desktops that were not there
  at the start; it never destroys one (bulk destroys have crashed Dock).

## Known gaps of this harness

- **Fullscreen across a display change is not here**: `*.native-fs.churn` and
  `*.rift-fs.churn` are excluded in favour of chaos's two scenarios, which run
  in bsp only. Traditional and stack across a churn are therefore covered for
  minimise, hide and fullscreen-within-gaps, but not for either fullscreen.
- **One window away at a time**, and always the same one per action (B1, F,
  or fsslots-a's three). Two windows fullscreen at once, or a minimised window
  whose neighbour also leaves, are not driven.
- **Every action is the app's own call** (miniaturize, deminiaturize, hide,
  unhide, toggleFullScreen), not a posted key or a click on the Dock. The
  window server and rift see the same notifications either way; the Dock,
  the Window menu and `window focus` as routes back are not driven.
- **macOS may take the display elsewhere** when an instance unhides or makes
  a window key (recorded as `back_action.display_went_to`, after which the
  home desktop is shown again before judging).
- **rift is not restarted between scenarios**, so a slot an earlier scenario
  left in `fullscreen_slots.rs` is still in play later in the same run. The
  order is fixed (`action_order` in `fixtures/matrix.json`), so a baseline and
  a check share the history; a scenario run alone with `--only` may not.
- **Acts are sliced by wall clock**: the dump's `dumped_at_ms` is mapped to
  the guest's clock, and acts from up to 200ms before a scenario starts are
  included. Every scenario starts with at least one settled reading (over a
  second), so an earlier scenario's late acts do not land in it.
- **The sampler watches the four tiles only**: overlap between tiles and empty
  patches of the tiling area. A float left somewhere odd is I7's business, and
  only at rest.
- **The guest is shared**, so what is on it varies between runs: the probe
  display (another harness has booted it out mid-session), the Dock's side,
  windows other runs left on hidden desktops (`residue` in each run's
  metadata), and how many desktops the main display has. All of it is
  recorded per run; verdicts are relative and judged within a scenario so
  that it does not move them, but a check run in a very different guest is
  worth reading with the run metadata beside it.
