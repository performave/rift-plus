# multi-display-static

How the current build places and moves windows across two displays that are
not changing, recorded so that the build after the upstream v0.8.6 merge can
be told exactly what it does differently. Upstream rewrote display handling
round shared workspaces pinned to displays, changed directional focus and
move across vertically arranged displays, fixed windows crossing displays
without a frame update, and changed how the next display is found. The fork
keeps its own rule: with `move_across_displays = false`, a window changes
display only when told to.

Every number below is in points, in the window server's global space (y grows
downward); A is the display that is main at the origin when a run starts, B
the `vdisp` probe beside it (in the guest as found, 1920x1080 at x=-1920, so
rift's visible frame starts at x=-1864), and C a 1280x720 display at 2x that
the `hidpi` group attaches for its own steps.

## Running it

From the rift checkout on the host. The host side runs each batch of groups
as one locked run in the guest through `scripts/vm-exec` (`HX_LOCK_WAIT`,
default 14400 s, queues behind the other harnesses); a full baseline is six
locked runs, each well under ten minutes, and other work runs in between.

```bash
harness/multi-display-static/run.py --baseline                 # baseline/<rift --version>/, every group
harness/multi-display-static/run.py --check                    # measure again, compare with the newest baseline
harness/multi-display-static/run.py --check --groups moves,select-v      # comma: separate locked runs
harness/multi-display-static/run.py --check --groups hidpi+setmain       # plus: one locked run
harness/multi-display-static/run.py --selftest                 # offline comparator faults, then the live selftest group
harness/multi-display-static/run.py --selftest --offline       # no VM
harness/multi-display-static/run.py --compare DIR1 DIR2        # two recordings, no VM

# one or more groups by hand, which is what the host side runs:
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/multi-display-static \
    harness/multi-display-static/run.py --measure moves+selftest
```

Run the host side in the background or with a long timeout: it waits for the
lock, and killing `vm-exec` while the guest job runs releases the lock under a
live job. The host side sends `run.py` under its own name,
`multi-display-static.py`, so its guest job has its own launchd label and
log rather than sharing `hx-run` with every other harness's `run.py`; the
name keeps `multi-display-static` in the script path, which is what the
lead's reservation schedule (`/tmp/rift-vm-exec.reserve`) matches on. The guest writes each group to
`~/rift-harness/multi-display-static-out/<group>.json`, tagged with a token
the host checks, so a stale file is never mistaken for this run's.

Exit status: 0 nothing regressed; 1 a regression (for `--baseline`: a check
that fails today, which is recorded either way); 2 could not measure (the
guest was not in a measurable state, or it is not the display set the
baseline was recorded under); 3 the guest was not put back, or rift was not
running when the run ended (vm-exec's "rift is NOT running after this run"),
which is reported loudly because it poisons whoever runs next. A group whose
run left rift dead is never written as a baseline.

Every run records the display set it found before touching anything
(`meta.environment`): each display's uuid, size, scale, position relative
to A, which is main, and rift's visible frame inside its bounds (the menu
bar and the Dock), plus the Dock's orientation and auto-hide and the menu
bar's. Other harnesses legitimately change these between runs (display-churn
attaches probes, screen-geometry moves the Dock), so `--check` refuses to
compare against a baseline recorded under a different set, naming what
differs, unless told `--allow-display-change`. The `moves`, `hidpi`,
`setmain` and `selftest` groups follow whichever side of A the probe is on
(their step ids name the directions used) and refuse to measure unless it is
plainly beside A.

| group | what | run time |
|---|---|---|
| `moves` | `display move-window` by uuid, index and direction, tiled and floating, the focused window by default; `move-mouse-to-index/uuid`; per-display layout modes across moves; `layout move-node` at the layout edge, crossing off and on; the "current display" with focus and pointer on different displays; a tile too big for B, and one sent the moment it is tiled, three attempts each | 112 s |
| `select-h` | the selection matrix with B beside A: left and top-aligned (as found), and right | 131 s |
| `select-o` | the matrix with B left of A, dropped by half A's height and raised by half its own (overlapping, offset) | 120 s |
| `select-v` | the matrix with B stacked: centred above and centred below | ~120 s |
| `select-d` | the matrix with B above and shifted left, and touching only at a corner | 121 s |
| `hidpi` | a third display at 2x: frames in points, tiles and floats moved 1x to 2x and back, directions and indices with three displays | stops at `HD-attach` today (see below) |
| `setmain` | `dtool setmain B` and back: every window keeps its place on its own display while the origin moves | 28 s |
| `selftest` | live: real moves and picks judged against true and deliberately wrong expectations | 17 s; passes |

A locked run stops measuring at `--budget` (480 s by default), restores and
records itself as stopped, so a batch never holds the guest past ten minutes.

The `moves` baseline was recorded before `MV-just-tiled-to-B` was added,
so `--check` reports that step as NEW until `moves` is recorded again.

The selection matrix runs, for each arrangement, `display focus --direction`
from each display in all four directions (the pick read from where the
pointer goes, since `display focus` always warps when it picks), `display
focus --index 0..2`, `display move-window --direction` for a small float from
each display in all four directions, one tile each way by uuid (its frames on
B wherever B sits, negative y included), and `layout move-node` from the tile
at each edge in all four directions with `move_across_displays` turned on
(then, wherever that crossed, again with it off, which must not cross).

### Only windows that fit

rift sends a window to another display by first writing its old frame
centred on the new display, then laying it out there. A frame bigger than the
target hangs over the seam or off its edge on the way, and macOS throws a
window it is asked to put across the seam back to a display of its choosing
(memory `macos-seam-straddle-relocation`). The first live run caught exactly
that: a full-size tile of A sent to B stayed on A, off its slot, and the same
move a moment later landed. So every window a probe or the harness itself
sends fits the display it goes to: A always holds three or four tiles (each
at most half of A, and a window arriving on A splits one of them, so it is
small enough to go back), the directional moves carry a small float, and
each phase's tree shape is pinned and rebuilt (float the display's tiles,
tile them again in order) whenever a window sent back is re-inserted
somewhere else. The too-big case is measured on purpose, and only in
`MV-too-tall-to-B` and `MV-too-big-to-B`, three attempts each, whose check
is that the move lands every time; their notes list each attempt, and a
failed landing anywhere dumps the flight recorder into
`~/rift-harness/traces/mds-<step>-<time>.trace` in the guest. (Later runs
showed the move that stayed behind was not about size: a tile that fits
bounced back too, for the reason under "Already wrong today".)

## What a step records, and what fails it

Each step's `result` is characterisation: where each window is by every
reading, each display's tree as a string (`h(a,v(b,c))`, `vs(a,b)` for a
stack, `_` for an empty root) with leaf frames relative to the display's
visible frame, which display a direction picked (`picked`) and what the
direction plainly means (`plain_meaning`), float frames, exit status and
error text. A window's place is read three ways -- rift's window list, the
window server's desktop for it (`SLSCopySpacesForWindows` against each
display's current desktop) and the centre of its live frame (`dtool
frames`) -- plus its tree or floating set; a disagreement is recorded as
`split(...)`, never resolved.

Its `checks` are the guarantees. The ones that matter most:

- `landed-where-asked`, `readings-agree`, `still-tiled` / `still-floating`:
  a window sent to a display is on it by every reading and keeps its state.
- `tiles-on-their-slots-<display>`: every tile's live frame is the frame its
  tree gives it, within 2 px. This is upstream's "windows moving across
  displays and not receiving a frame update" from the other side.
- `tiles-inside-<display>`, `no-overlap-`, `no-hole-` (tiles cover at least
  98% of the tiling area), `no-placeholder-`, `no-slot-left-behind`: nothing
  is left where a moved window was, and nothing spills off its display.
- `negative-origin-kept`, `lone-tile-fills-B`: a tile on the display left of
  the origin sits at negative x, inside B's tiling area (no sign error).
- `size-kept`, `float-inside-its-display`: a float moved between displays,
  including 1x to 2x, keeps its size in points and lands wholly on screen
  (DC-50's stale global coordinates would put it elsewhere).
- `picks-the-adjacent-display`, `picks-nothing-where-nothing-lies`,
  `not-the-source`: whatever rule a build uses to choose among candidates,
  a display lying wholly on one side and overlapping across the other axis is
  what that direction means, and a direction with no display's centre on that
  side picks nothing. Arrangements where a direction is a judgement call (a
  display only diagonally there) are recorded and compared, not checked.
- `index-picks-physical-order`: `--index` counts displays left to right by
  origin, then top to bottom.
- `stays` and `trees-unchanged` on every `layout move-node` with crossing
  off: the fork's rule.
- `<label>-kept-its-place` across `setmain`: frames relative to their own
  display do not move when the global origin does.
- `started-home`: a probe found every window where the previous probe left
  it; a failure here is a late move by the previous probe.

`--check` reports a check that passed in the baseline and fails now (or is
gone) as a REGRESSION, a failing one that now passes as FIXED, any other
difference in `result` (2 px tolerance on numbers) as a CHANGE to review, a
check failing in both as STANDING, and a guest left changed as RESTORE.

## Coverage

| catalogue | how far |
|---|---|
| Commands: `display move-window --uuid/--index/--direction [--window-id]` | full: tiled and floating, focused-window default, bogus uuid and out-of-range index, every direction in eight arrangements and with three displays |
| Commands: `display focus --direction/--index` | which display is picked (selection only; what gets focused is `focus-warps`') in eight arrangements, with three displays, and with focus and pointer on different displays |
| Commands: `display move-mouse-to-index`, `move-mouse-to-uuid` | which display each names (inventory said untested) |
| Commands: `layout move-node <dir>` across displays | at the layout edge with crossing off and on, all directions, eight arrangements |
| Commands: `execute config set settings.layout.move_across_displays` | set, read back with `config get`, restored |
| Commands: `workspace set-layout` per display | stack on B with bsp on A, windows crossing both ways |
| [FO-17](../../docs/regression-catalogue.md#fo-17) | the swap half (`move_node`) of `move_across_displays`, both values; the focus half is `focus-warps`' |
| [DC-50](../../docs/regression-catalogue.md#dc-50) | floats moved between displays and across `setmain` stay on their own screen; the remembered-frame write after an origin move is exercised by `setmain` |
| [DC-48](../../docs/regression-catalogue.md#dc-48) | partial: the float must stay on screen across `setmain` and every arrangement change |
| [DC-41](../../docs/regression-catalogue.md#dc-41), [DC-44](../../docs/regression-catalogue.md#dc-44) | partial: after each arrangement change and `setmain`, tiles end on their slots inside their own display at their old size |
| [DC-55](../../docs/regression-catalogue.md#dc-55) | partial, at rest only: a display moved to the other side, above and below, settles with no window lost or overlapping (the churn sampler is `chaos:rearranged-while-attached`'s) |
| [LE-02](../../docs/regression-catalogue.md#le-02), [LE-03](../../docs/regression-catalogue.md#le-03) | partial: moving the arrangement moves the Dock between displays, which changes A's tiling area; the trees and frames after are recorded |
| [LE-16](../../docs/regression-catalogue.md#le-16) | by design: only shown desktops are judged |

Not covered, deliberately: display connect and disconnect as a subject
(`display-churn`; the `hidpi` group attaches C only as a fixture and detaches
it empty), what a focus command focuses and where the pointer warps
(`focus-warps`), space and workspace commands (`space-workspace`), gaps, docks
and the tiling area (`screen-geometry-docks`), pointer drags across the seam
(`drag-drop`). Of `scripts/window-move-tests.py` and
`scripts/drag-across-displays.py`, the non-drag parts are absorbed: the two
failure modes the drag script names (a window landing with the old display's
geometry, or still counted on the display it left) are judged on every
command-driven move here, and the space move belongs to `space-workspace`.

Known gaps:

- `move_workspace_to_display` has no CLI subcommand (hotkey and raw IPC only),
  so nothing here reaches it; upstream's "ignore source display when
  wrapping" fix lives there.
- Native fullscreen on either display ([FO-13](../../docs/regression-catalogue.md#fo-13)
  says `display move-window` was never checked against it); a run refuses to
  measure while a display shows fullscreen.
- A float placed straddling the seam (macOS relocates it; memory
  `macos-seam-straddle-relocation`) cannot be built without a drag.
- Portrait displays and mixed scale with the 2x display as main.

## False failures in this area

- **The Dock moves with the arrangement.** The guest's Dock is on the left of
  the leftmost display, so putting B on the right moves it to A and A's
  tiling area starts at x=56. Every expectation is computed from live frames,
  never from this README's numbers.
- **`display focus` warps to the centre of the window it focuses.** A pointer
  already there cannot show the warp, so probes park the pointer off-centre
  inside the source window first (inside it, `mouse_follows_focus` leaves it
  alone).
- **Hidden desktops are not arranged** ([LE-16](../../docs/regression-catalogue.md#le-16)):
  only shown desktops are judged.
- **App minimum sizes:** TextEdit only, at most four tiles on a display
  (the smallest slot is 530x561).
- **Someone else's windows.** A run refuses to measure (exit 2) while a
  window that is not its own is tiled on a shown desktop, since every slot
  would be measured against it, and while a display shows native fullscreen
  (`space: null`; memory `fullscreen-space-reads-as-lost-display`).
- **macOS may not place a display where asked:** a corner-only arrangement
  can be snapped to an edge. `ARR-*` records where B actually went
  (`placed-where-asked`) and every expectation uses the actual bounds.
- **`dtool setmain` configures permanently.** The group puts A back and
  checks macOS's saved arrangement for these two displays is unchanged.
- **Late moves.** A move that lands after a probe's 1.2 s quiet period shows
  as the next probe's `started-home` failing; read the previous step first.
- **Window ids and desktop ids renumber.** Displays are compared by role and
  windows by label, never by id.

## Already wrong today

Recorded on 2026-11-22 against `0.5.10-plus.9+a51dbac1e50d.dirty` as
standing failures, so the merged build shows up as FIXED wherever upstream's
rework corrects them:

- **`layout move-node` across displays picks the wrong display** (34 checks
  across `select-h`, `select-o`, `select-d`, plus `select-v`). With
  `move_across_displays = true`, `next_space_for_direction`
  (`src/layout_engine/engine.rs`) compares display centres, and:
  - for left and right it falls back to any other display when none lies
    that way, so "right" from the rightmost display wraps to the leftmost;
  - for up and down the sign is inverted (y grows downward, and "up" takes
    the candidate with the larger y). "Down" from A goes to B even when B
    sits beside A and is merely shorter (`SEL-left-top-node-down-A`), and
    "up" finds nothing when B lies directly above A
    (`SEL-above-left-node-up-A`).

  `display focus` and `display move-window` use a different rule
  (`screen_for_direction_from_point`, edges from the source display's
  centre) and pass every plain-meaning check in every arrangement. Upstream
  v0.8.6 replaces the centre rule with an edge-gap one.
- **A commanded move bounces back.** `SEL-right-top-tile-to-A`: b, a tile
  that fits A, was sent from B to A by uuid and ended back in B's tree. The
  flight recorder shows rift moving it (written onto A, `window_spaces`
  answering A's desktop throughout), then 42 ms later a
  `WindowServerAppeared` notice for the window on B's desktop, which rift
  took for a move (outside a display change DC-47 treats such a notice as a
  move) and laid the tile out on B again. The same failure hit the first
  live run's first move. The harness's own sends retry through it.
- **Moving the main display moves every window to the other display**
  (`setmain`, 16 checks). After `dtool setmain B` all four of A's windows
  were tiled on B and B's tile on A, and `dtool setmain A` swapped them
  back again. The windows keep their global coordinates across the origin
  move, which puts each on the other display, and rift follows the window
  server there instead of keeping them home. Whether macOS alone does this
  for a real change of main display is not known from the VM.
- **A display moved across the other carries a window with it**
  (`ARR-below` in `select-v`). Moving B from above A to below A left B's
  only tile on A, and a later rebuild found another window gone to B.
- **The 2x fixture is not 2x.** `vdisp 1280 720 86 hidpi` (the identity
  chaos.py's `scale-change` uses) came up as 2560x1440 at 1x. `HD-attach`
  fails on it and the `hidpi` group stops there rather than measure a third
  1x display; no HiDPI behaviour is covered until the fixture is fixed.

## Restoring the guest

`restore` runs after every verdict, even when a group stops early: config
values back, any attached display detached (its windows sent home first, or
macOS keeps them on that monitor's desktop for whoever plugs it next), the
main display and B's origin back, layout modes back, the run's TextEdit
documents closed, the pointer back, and rift's display frames and macOS's
saved arrangement compared with what was found. A run that dies before then
leaves `~/rift-harness/multi-display-static.journal.json` in the guest, and
the next run undoes what it lists before measuring.
