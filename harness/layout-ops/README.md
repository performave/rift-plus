# layout-ops

Every layout operation, in every layout mode, applied to known arrangements:
what the running rift does to its tree and to the frames the window server
shows. Recorded from the pre-merge build as the baseline, so that the build
after the upstream v0.8.6 merge (PR 688's layout rework above all) can be told
exactly what changed, operation by operation, mode by mode.

This is harness idea 3 in [docs/regression-catalogue.md](../../docs/regression-catalogue.md),
"Layout-operation characterisation".

## Coverage

Catalogue entries (area LE):

| id | how |
| --- | --- |
| LE-01 | invariant on every recorded state: no window holds two leaves |
| LE-02 | `scenario-per-size`: the tree a new size gets is the split as it was, stack and ratios included |
| LE-03 | `scenario-per-size`: back at a size, the stored tree only if the shape matches, else the current arrangement; each size keeps its ratios |
| LE-04 | `set-layout-<mode>-and-back`, `toggle-layout-pair` and `toggle-layout-cycle3` must end on the seed's tree in every mode; `scenario-ghost`: an ordered-out window untiled at the next arrange is not re-tiled by a bsp/stack toggle |
| LE-05 | `scenario-min-size`: laggyapp's learnt minimum stays the one it declares |
| LE-06 | `scenario-min-size`: Calculator in a column too short for it, neighbours give way (overlap invariant) |
| LE-07 | partly: the minimum sizes rift reports are recorded after each refusal scenario; the drag half is the pointer harness's |
| LE-11 | `balance` in every mode and seed; `scenario-limits`: a row of three is thirds |
| LE-12 | `rotate-90/180/270`, `rotate-90-then-270`, `mirror-x/y`, `mirror-x-twice` in every mode (turning in bsp and traditional, nothing elsewhere) |
| LE-13 | `next-window`, `prev-window` and a four-step cycle on every seed, the stack seed and stack mode included |
| LE-14 | `toggle-layout` with the current mode in the list, absent from it, and a three-mode cycle |
| LE-15 | partly: every operation in floating mode, `toggle-float` there included; the rule re-application path itself is not driven |
| LE-17 | partly: `scenario-per-size` changes the screen size and the skeleton (split kinds included) must not change; landscape only |

Not covered: LE-08, LE-09, LE-10 (reactor resize bookkeeping, superseded
writes, cross-display chases), LE-16 (by construction only the shown desktop
is measured), LE-18, LE-19 (docks; the screen-geometry harness).

Behaviour surface inventory: the `layout` command group whole (ascend,
descend, move-node, join-window, consume-or-expel-window, toggle-stack,
toggle-orientation, unjoin, balance, next-window, prev-window, rotate, mirror,
toggle-focus-float, adjust-master-ratio, adjust-master-count,
promote-to-master, swap-master-stack, swap-windows, scroll-strip, snap-strip,
center-selection); from `window`, toggle-float, resize-grow and resize-shrink
with each `--orientation`, and resize-by; from `workspace`, set-layout (every
mode, floating's refusal included) and toggle-layout; and every row of "Layout
systems and operations" except directional focus, edge and boundary drags,
drop-to-split and fullscreen, which other harnesses own. `config
set-outer-gaps`/`set-inner-gaps` drive the gap pass; `save-layout` and
`load-layout` are the reset between cells (exercised in every chunk, judged
only as far as a reset that does not come back exact is counted).

Size of the matrix: 64 operations, 63 in each mode (its own
`set-layout-…-and-back` is left out), so 378 operation-mode pairs; on five
seeds at the large size and three at the small one, 3024 cells less those a
mode makes identical (`same_as`) and those skipped (below); plus a gap pass
per seed and the four scenarios.

## What it does

Four windows, `lo-A` to `lo-D`, from [fixtures/lowin.m](fixtures/lowin.m), a
one-window Cocoa app built in the guest at run time: named, resizable, with
no minimum size of its own, and able to order itself out without closing (the
ghost). TextEdit and Safari are not used here: Safari's 574 px floor and
TextEdit's state restoration both leak into a layout golden, and an app whose
floor sits above a slot is the commonest false failure in this area.

A **seed** is a recipe applied to a fresh insertion of A, B, C, D, in that
order, in the mode under test. The same five recipes run in every mode, and
each mode makes what it makes of them; that is part of the record:

| seed | recipe | subject |
| --- | --- | --- |
| `row` | insert A B C D | B |
| `column` | row, focus A, `toggle-orientation` | B |
| `nested` | row, focus C, `join-window right` | C |
| `stack` | nested, `toggle-stack` | C |
| `master-stack` | row, focus B, `join-window right`, focus D, `join-window left` | C |

In traditional mode these are `h(A B C D)`, `v(A B C D)`, `h(A B v(C D))`
and so on; bsp's `row` is its spiral `h(A v(B h(C D)))`; stack mode's seeds are
all one stack. Two seeds a mode turns into the same arrangement, with the same
subject, are run once (`same_as`).

Each **operation** then runs on each seed, with the subject focused and
selected first. There are 64 (`run.py --list`), 63 of them per mode
(`set-layout-<mode>-and-back` is skipped in its own mode). Everything runs in
a workspace the harness makes on the desktop for the purpose (`workspace
create`, `switch`, `destroy` at the end), so the desktop's own workspace is
never switched to another mode:

- `layout`: ascend, descend (after an ascend), move-node in four directions,
  join-window in four, consume-or-expel left and right and twice,
  unjoin, toggle-stack (plain, after ascend, twice), toggle-orientation (once,
  twice), balance (after two grows), next-window, prev-window, a four-step
  next-window cycle, rotate 90/180/270 and 90-then-270, mirror x, y and x twice,
  toggle-focus-float (alone, and with D floating), adjust-master-ratio ±0.1,
  adjust-master-count ±1, promote-to-master, swap-master-stack,
  swap-windows A C, scroll-strip ±0.5, snap-strip after a scroll,
  center-selection once and twice;
- `window`: toggle-float (once, twice), resize-grow and resize-shrink with
  `--orientation` horizontal, vertical and smart, resize-by ±0.1;
- `workspace`: set-layout to every other mode and back, toggle-layout with the
  current mode and another (twice), with two modes that exclude the current
  one, and a three-mode cycle, and `set-layout floating`, which this build's
  CLI rejects.

After each operation the harness waits until the window server shows what rift
laid out (or a window that refuses its slot has held still for four polls) and
records the **state**:

- `tree`: `query layout --space-id`'s `container_tree`, normalised: node ids
  dropped, window ids replaced by the labels A–D (fixed per window for the
  run, so a leaf order `B A C D` means B and A swapped), and kept: node type,
  layout kind, role, weight (4 decimals), selection, fullscreen flags, a
  pending split, and a leaf's target frame only where the window is not at it;
- `frames`: `dtool frames` for the four windows, relative to the display's
  visible frame, compared at 2 px;
- `mode`, `floating`, `selected`, `focused`.

Operations that step through intermediate states (`… -twice`, `…-and-back`,
cycles) also record each intermediate state. Between operations the seed is
put back: kept if the operation changed nothing, else `load-layout` of the
layout saved when the seed was built, else the seed rebuilt from nothing;
whichever happened is counted (`diag`) and never compared. A rebuild that
does not give back the seed's tree, ratios, floats, selection and frames is
tried once more, and if it still does not, the cell is recorded as `skipped`
with the difference rather than measured from somewhere else. (An emptied
traditional tree keeps its root's orientation, so the insertion a rebuild
starts from is held to the chunk's first one: before that, eight cells of the
first traditional run were measured from a row while their seed was the
column.)

After the operations, each seed is laid out once more with gaps that differ
on every side (outer 14/22/30/38, inner 9/17) and the gap invariants checked.

Four **scenarios** pin what the matrix cannot:

- `per-size`: bsp's row (its spiral) and traditional's stack seed, each with
  a grown split, taken to the small size and back twice, edited in between
  (LE-02, LE-03, LE-17);
- `limits`: 25 grows, 50 shrinks and 25 vertical grows in bsp and traditional
  (the [0.05, 0.95] clamp), balance on a row of three (thirds, LE-11), and
  `adjust-master-ratio` pushed past both ends;
- `min-size`: Calculator, which will not change size, tiled between A and B,
  then grown against and balanced (LE-06); `laggyapp 120 60` tiled and resized
  while it answers late, whose learnt minimum must stay its declared one
  (LE-05);
- `ghost`: C ordered out while tiled, then a bsp/stack toggle and back, then
  ordered in again (LE-04, memory `ghost-rule-lives-at-arrange`).

A **chunk** is one mode at one size, or one scenario. The large size runs
every seed, the small size `row`, `nested` and `stack`. Chunks are packed
into locked guest runs by measured cost, about eight minutes each (`run.py
--list` shows the packing): six runs for a full baseline. A run that has used
nine minutes defers its next chunk to a later run rather than hold the guest
past ten.

### Invariants checked on every state

Whatever the baseline says, these must hold, and `--check` reports a new
violation as a regression:

- one leaf per window (LE-01); no window both tiled and floating; each of A–D
  tiled or floating (except the ghost);
- no window that is not the harness's in the tree;
- bsp weights within [0.05, 0.95];
- no two tiled windows overlapping by more than 2 px unless they share a stack
  (windows parked beyond the screen edge by scrolling are skipped); a window not
  at its target is named as having refused its slot;
- every tiled window inside the tiling area (the visible frame less the outer
  gaps), outside scrolling and floating mode;
- every tile's edge is either at the outer gap or exactly one inner gap from a
  neighbour (horizontal gap between side-by-side tiles, vertical between
  stacked ones), when every window is at its target;
- round-trip operations end where they began (structure, weights, floats);
- the scenario guarantees: thirds after balance; the ghost holds no tile after
  being ordered out or across the toggle; a new size copies the split as it
  is, the old size takes the current arrangement when the shape changed and
  each size keeps its own ratios; laggyapp's learnt minimum is not above what
  it declares.

`--baseline` prints whatever already breaks one of these on the build it
records, and `summary.json` keeps the list as `already_wrong`.

## Findings

`--check` measures the same chunks again and prints one line per finding,
grouped across seeds:

```
  REGRESSION matrix-bsp-2147x1168 rotate-90 [row, nested]: tree: h(A v(B h(C D))) -> ... [LE-12]
  REVIEW     matrix-traditional-2147x1168 move-node-up [row]: selection: B -> C
```

A difference is a **regression** when it breaks an invariant, makes a command
that succeeded fail, breaks a round trip that held, ends a mode switch in the
wrong mode, or changes the tree, ratios, frames or floats of a cell that
guards a catalogue entry (the operation's tags: balance LE-11, rotate and
mirror LE-12, next/prev window LE-13, toggle-layout LE-14, the mode round
trips LE-04, and every scenario). Every other difference is a **change to
review**: the merge may change behaviour on purpose, and each difference needs
a reason, not necessarily a fix. Floating windows' positions are recorded and
not compared, because a float's place is its own history, not the operation's
doing. Selection and focus are compared only where they are the operation's
point (ascend, descend, next-window, prev-window, the cycle, toggle-focus-float):
a check of the same build against its own baseline found them differing in 24
other cells, because rift re-aligns its focus with whichever window macOS has
in front, which trails a focus change. The clamp states of `scenario-limits`
are compared on their weights only: past a titled window's floor the frames
are the window server's and rift's refusal learning, and moved by 44 px
between two runs of one build.

Floating-mode frames are compared as changes to review only: a floating
layout remembers each window's and each stack's frame across a rebuild, so
they carry the run's history.

Each chunk's header names the screen it was recorded on (`display`: the main
display's name and mode, its visible frame, and where every other display
sits) and the layout config in force. A check run refuses to measure on a
different screen (the guest aborts the chunk before measuring), and a
comparison of recordings from different screens is a single `confound`
regression rather than every frame. A different layout config is a
`confound` to review.

## Running it

Everything runs from the host; each chunk is one `scripts/vm-exec` run of this
same file with `--guest`, queued behind other harnesses with
`HX_LOCK_WAIT` (default here 14400 s).

```bash
harness/layout-ops/run.py --list                          # chunks, seeds, operations
harness/layout-ops/run.py --baseline                      # every chunk; writes baseline/<rift version>/
harness/layout-ops/run.py --baseline --only 'matrix-bsp-*' # some chunks (globs, comma-separated)
harness/layout-ops/run.py --check                         # against the newest baseline
harness/layout-ops/run.py --check --against baseline/<v> --only 'scenario-*'
harness/layout-ops/run.py --selftest                      # offline: the comparison must fail on purpose
harness/layout-ops/run.py --selftest --live               # and with faults injected into a real guest run
harness/layout-ops/run.py --probe --only matrix-stack-2147x1168 --seeds row --ops rotate-90,balance
harness/layout-ops/run.py --baseline --queue-all          # every run queued for the guest at once
harness/layout-ops/run.py --compare A.json B.json          # two recordings of one chunk, offline
harness/layout-ops/run.py --write-summary                  # rebuild summary.json from the chunk files
```

`--probe` runs one chunk cut down with `--seeds`/`--ops` and prints each cell's
tree, without writing anything (`--save` keeps the raw recording).

Run the long commands in the background: a full baseline or check is six
locked runs of about eight minutes, plus the queue for the shared guest. The
queue is first come, first served, so one run after another waits a whole
turn of it each time; `--queue-all` queues every run at once and they come up
together, and the lead can reserve the guest (`/tmp/rift-vm-exec.reserve`).
Measured: a large-size mode is 80 to 250 s of guest time (bsp 77 s on its two
seeds, traditional 252 s on five), a small-size mode 35 to 170 s, the four
scenarios about a minute together.

### The selftest

Offline, on a synthetic chunk and on one matrix chunk and one scenario of the
newest baseline: a recording compared with itself gives no finding; two
swapped leaves in a guarded cell, a weight moved by 0.05, a frame moved by
3 px, a duplicated leaf, a window dropped from the tree, a command that now
fails, a cell that now crashes rift, a cell not run, an overlap and a
different screen are each reported with the right severity, and so are two
swapped leaves and a 3 px move in a scenario state; a weight moved by 0.004
and a frame moved by 2 px are not. `--live` then runs bsp's `row` seed in the
guest with faults injected (`move-node-left` and `rotate-90` skipped, the seed
skewed by one grow) and requires the check to report all three. It passed on
the baseline build: 4 regressions and 70 changes to review, among them
`rotate-90 tree: v(h(B v(D C)) A) -> h(A v(B h(C D))) [LE-12]`.

## What the guest must look like

The developer's own config, as deployed: float by default (the harness tiles
with `window toggle-float`), one virtual workspace per desktop, `animate =
false`, gaps 5. The run measures on a desktop of the main display that holds
nobody else's windows: other harnesses leave their test windows on the shown
desktop between their runs, a foreign tile changes every slot, and a foreign
float is where `toggle-focus-float` goes. So when the shown desktop holds
anything, the main display is switched (`space switch-to`) to one of its empty
desktops, which leaves the other windows exactly where they were, since a
desktop nobody shows is not arranged, and switched back at the end; with no
empty desktop the run refuses. The main display needs both modes (`dtool
modes`); `dtool setmode` changes only the main display, and the run puts the
original mode back and fails loudly (`THE GUEST WAS NOT PUT BACK`, exit 4, no
further chunk) if it could not.

Everything the run changes, it puts back after its verdicts, and checks:
its windows (killed), the gaps and `workspace_rules` (`config get`), the
display mode and arrangement (`dtool list`), the desktop's workspaces and their
modes (`query workspaces`), its own workspace when it made one, and the
desktop the main display showed. Calculator
is left alone if it was already running.

### Floating mode

`workspace set-layout floating` is rejected by this build's CLI (its mode
parser lists only the five tiling modes; the menu bar and the config reach
floating). A workspace rule can switch a workspace's mode at runtime, but the
desktop's own workspace is named `1` like every other desktop's, rift's engine
remembers desktops no display shows (the guest's `layout.ron` had four
workspaces, one of them in scrolling mode), and a rule for `1` would switch all
of them. So floating mode is reached with a rule naming only the workspace the
harness made for the run (`virtual_workspaces.workspace_rules`, set and put
back at once). When a later build's CLI accepts `set-layout floating` the
harness uses it directly, and records which way it went (`lever`).

## Found while building it

### Two bsp crashes: `unjoin` (and `consume-or-expel-window`), and `join-window`

Both on main at `a51dbac` (guest build `rift 0.5.10-plus.9+a51dbac1e50d.dirty`),
both with the same panic, from the guest's `/tmp/rift.err`:

```
thread 'reactor' panicked at src/layout_engine/systems/bsp.rs:2167:25:
internal error: entered unreachable code: BSP layout contains a node without metadata
   2: <BspLayoutSystem as LayoutSystem>::container_tree::snapshot
   5: LayoutEngine::query_workspace_layout
   6: Reactor::query_workspaces
   7: Reactor::maybe_send_menu_update
   8: Reactor::apply_event_outcome
  11: Reactor::handle_ipc_command
```

The reactor thread dies and rift exits. Each time, every harness queued
behind this one then ran against a guest with no window manager until the
next restart (`scripts/vm-exec` now restarts a dead rift before each run).

**Crash 1, `consume-or-expel-window` (and `unjoin`)**, 2026-11-22 10:12:05 UTC:

1. bsp workspace; lo-A, lo-B, lo-C, lo-D each focused with `execute window
   focus --window-id` and tiled with `execute window toggle-float`, in that
   order, giving bsp's spiral `h(A v(B h(C D)))`; then `execute save-layout`;
2. `execute window focus --window-id` B (B focused and selected);
3. `execute layout join-window left`, `right`, `up`, `down`: each a no-op on B;
4. `execute layout consume-or-expel-window left`: the panic.

`consume_or_expel_selection` takes its unjoin branch whenever the selected
leaf has a grandparent, which B, C and D all have, and bsp's
`unjoin_selection` detaches the parent and hangs the windows' new leaves off
the grandparent; the next snapshot of the tree, taken for the menu bar, meets
a node with no metadata. `layout unjoin` reaches the same function directly.
That the join-window steps are irrelevant is from the code, not yet from a
run that leaves them out (the crash scenario below does).

**Crash 2, `join-window`**, 2026-11-22 12:02 UTC, the second baseline attempt:

1. as step 1 above, the same spiral `h(A v(B h(C D)))`;
2. `execute window focus --window-id` C (C focused and selected);
3. `execute layout join-window right`: the panic.

bsp's `join_selection_with_direction` acts only when the neighbour shares
the selection's parent and that parent has a parent of its own -- C and D in
`h(C D)` under `v(B h(C D))` do -- and then detaches the parent, drops its
metadata and indexes both windows to one new leaf; with B selected every
join is a no-op, which is why the first run got past them. This was the
first step of the `nested`, `stack` and `master-stack` seeds' recipes.

Both go to the layout-engine port: PR 688 rewrites bsp, and the merged
build should be checked with the crash scenario below before anyone drives
it by hand.

So, by default, the bsp cells `consume-or-expel-left`, `consume-or-expel-right`,
`consume-or-expel-right-twice` and `unjoin` are recorded as `skipped` (every
seed's subject has a grandparent in bsp), and so are bsp's `nested`, `stack`
and `master-stack` seeds, whose recipes begin with that join; bsp is measured
on `row` and `column`. The crash is pinned by `scenario-bsp-unjoin-crash`,
which is in no run unless asked for:

```bash
harness/layout-ops/run.py --check --include-crashers --only scenario-bsp-unjoin-crash
```

It builds the spiral three times and sends `layout unjoin` (B selected),
`layout consume-or-expel-window left` (B) and `layout join-window right` (C)
to one each, restarting rift after each crash (`launchctl kickstart -k gui/<uid>/rift-harness`, then `rift sa load`,
as `vm-exec` does). Expected today: all three crash, and the check says the crash
is still there; a merged build that no longer crashes is reported as such.
`--include-crashers` also runs the skipped cells and seeds.

Independently of the list, any cell that kills rift is recorded as `crashed`
with the panic from `/tmp/rift.err`, rift is restarted, the windows are
replaced and the seed rebuilt, and the chunk carries on; a cell that newly
crashes is a regression. A run that ends with rift dead restarts it in its
teardown.

### Scrolling parks windows on the display to the left

The scrolling layout parks a column that has scrolled wholly off the left of
the screen at the screen's left edge minus the column's width
(`scrolling.rs`, the comment says beyond the physical edge so as not to
overlap an adjacent display). In the guest a probe display sits left of the
main one, so the parked windows land on it, macOS hands them to that
display's desktop, they leave the workspace, and every command after that
follows focus onto the other display. Seen in the first master_stack run:
`workspace set-layout scrolling` from `h(master:D stack:v(C B A))` with B
selected left only `h(column:v(B) column:v(A))` on the main display, C and D
tiled on the probe display's desktop, and the `workspace set-layout
master_stack` that followed switched the *probe display's* desktop to
master_stack instead of the harness's (the harness put it back).

So when a display sits left of the main display (the chunk header's
`display.others` says where every other display is), the scrolling chunks are
not run (`not recorded`, with that reason) and every
`set-layout-scrolling-and-back` cell is `skipped`. Scrolling is measured only
on a guest with nothing left of the main display:

```bash
harness/layout-ops/run.py --baseline --only 'matrix-scrolling-*'   # with no display left of main
```

As a second line of defence, every run records each other display's shown
desktop and its workspace mode at the start, and puts back any that changed
by the end (`restored.other_desktops`).

### Smaller things, recorded as they are

- `workspace set-layout floating` and `workspace toggle-layout … floating` are
  refused by the CLI (`Invalid layout mode 'floating'; must be traditional,
  bsp, stack, master_stack, or scrolling`), though the menu bar and the
  config reach floating mode and the catalogue's LE-15 speaks of `workspace
  set-layout floating`. Upstream v0.8.6's CLI accepts it. Recorded as the
  `set-layout-floating-cli` cell.
- rift's workspace and layout commands act on the display whose menu bar is
  active, which is the display of the frontmost app's key window, not the one
  under the pointer. With the measured desktop empty and another app
  frontmost elsewhere, `workspace create` made its workspace on the other
  display (eleven of them, before the harness learnt to click its own
  desktop first).
- A workspace that has never been laid out at the current screen size has
  no tree, and `query layout --space-id` answers `Space or workspace not
  found` for it until its mode is switched once or a window is tiled into it.
- In master_stack, `toggle-orientation` twice and `toggle-stack` twice do not
  come back: the master's single window ends up wrapped, `h(master:D …)` ->
  `h(master:v(D) …)` (in `already_wrong`).
- In the floating mode every `set-layout <mode>-and-back` loses the tree it
  left, by design: a floating workspace is never parked (`engine.rs`,
  `switch_workspace_layout_mode`), so the return is a fresh insertion. 47 of
  the baseline's 51 `already_wrong` lines are this.
- An emptied traditional tree keeps its root's orientation, so floating every
  window of a column and tiling them again gives a column.
- A window whose app reorders it out while tiled is untiled at the next
  arrange, as the ghost rule says, and when it comes back it comes back
  floating (`scenario-ghost`, `ordered-in`).

## Exclusions

Owned by other harnesses: fullscreen, minimise and hide slots; drag and drop
and pointer resize; moves across displays; focus semantics (directional focus
is not driven; `focused` is recorded as a by-product); persistence across a
restart (`save-layout`/`load-layout` are used here as the reset, and a reset
that does not come back exact falls back to a rebuild rather than failing);
virtual-workspace commands (used only to make the floating chunk's workspace).

Also not covered: LE-08, LE-09 and LE-10 (the reactor's resize bookkeeping,
superseded writes and cross-display chases need display moves and a drag);
LE-16 (only the shown desktop is ever measured); LE-18 and LE-19 (external
docks and the Dock's side belong to the screen-geometry harness; the guest's
`external_docks` is empty); LE-17 is checked at a second landscape size, not
in portrait.

## False failures in this area

- **App minimum sizes.** A slot below an app's floor overflows into its
  neighbour and reads as an overlap. lowin has no floor of its own, and the
  overlap invariant names a window that refused its slot. Calculator's
  refusal in `min-size` is the point of that scenario.
- **bsp's ratio clamp** stops a boundary at 5% of its parent (about 107 px
  across this display), and the windows follow it there. Traditional's share
  goes lower, and a titled window will not go below about 87 px, so its clamp
  state shows a 55 px overlap that the invariant marks as a refused slot: the
  window server's floor, recorded, not hidden.
- **Calculator keeps its size**, so its tile leaves a hole and its edges sit
  nowhere near a gap; the gap invariant is off in `min-size`, the overlap one
  is what that scenario is for.
- **A stack's members' weights** shape nothing on screen and are not compared;
  stack mode's insertion leaves them at 1, 1, 0.5, 0.5 and a toggle evens them.
- **A saved split ratio** in `layout.ron` cannot leak in: every seed is built
  from a fresh insertion.
- **The guest display follows the host's VM window.** The header records the
  mode and visible frame; a different screen is refused as a confound.
- **The second display.** The guest currently has a virtual display left of
  the main one (another harness's). Commands act on the display under the
  pointer, so the run points at the main display first; scrolling parks an
  off-screen column beyond the screen's edge, which on the left is that other
  display.
- **`toggle-stack` does nothing in bsp** (by design), and `role == "stack"` is
  master-stack's column, not a stack: only a `layout_kind` ending `_stack` is.
- **Focusing the focused window sends no focus event**, so rift's selection
  can sit on another window; the harness bounces focus off a neighbour to put
  the selection back before every operation.
- **Hidden desktops are not arranged** (LE-16): only the main display's shown
  desktop is measured.

## Baselines

`baseline/<rift --version>/`, one file per chunk plus `summary.json`; sorted
keys, one state per line, no node ids, window ids, timings or run ids. A
chunk's `header` names the screen and the layout config it was recorded with.
`summary.json` lists the chunks and everything that already breaks an
invariant on that build (`already_wrong`).

The baseline here, `0.5.10-plus.9+a51dbac1e50d.dirty` (main at `a51dbac`;
the suffix is harness files in the working tree), was recorded on
2026-11-22 on the guest's main display "Apple Virtual" at 2147x1168 (visible
2147x1137) and 1920x1044 (visible 1920x1013), with the probe display at
1920x1080, -1920,0. It has 14 chunks: every mode but scrolling at both sizes,
and the four scenarios. The scrolling chunks are not recorded, because the
probe display sat left of the main one throughout (see above); record them
with `--baseline --only 'matrix-scrolling-*'` on a guest with nothing there,
on the same build, before the merged build is checked.

Checked against itself on the same build (six chunks): one regression and 24 changes to review, all of them the noise described under Findings (the clamp frames, and focus and selection in cells that do not touch them), which the comparison has since stopped comparing. The second self-check, with that comparison, over seven chunks (bsp at both sizes, traditional at the small one, the four scenarios): 0 regressions, 0 changes to review.
