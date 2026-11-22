# pointer-resize

Modifier move and resize, edge resize, and resize under a slow app, driven
the way a hand drives them. This is harness idea 7 in
[docs/regression-catalogue.md](../../docs/regression-catalogue.md) ("Modifier
and edge resize").

The display battery never touches the pointer, so it passes a build that has
broken every mouse gesture -- which the v0.5.10 merge did, by taking
upstream's event-tap mask without `*MouseDragged` ([DR-24](../../docs/regression-catalogue.md#dr-24)).
Upstream v0.8.6 rewrites `src/actor/input.rs`, where the fork keeps its own
modifier drags, edge grab, tile-frame hit test and 8 ms update interval. Every
one of those is exercised here with real CGEvents (`mtool`) in the guest, and
judged by what the window server shows afterwards.

## What a run does

Seven scenarios, 60-odd gestures, each on windows the harness opens itself:
`laggyapp` without its stall (a window that applies a frame at once),
`laggyapp 120 60` (one that cannot keep up), and `fixtures/probeapp.m`, which
the harness compiles in the guest for the two behaviours laggyapp cannot
produce (an undeclared size floor, an untracked child surface).

For every gesture it records, against the frames when that gesture began:

- **how far each edge of each window moved** (`d.<window>.<l|r|t|b>`), from
  `dtool frames`, after the frames have stopped changing; and for a gesture
  that undoes an earlier one, the **net drift** since before the first
  (`net.*`);
- what the **event tap consumed** (`tap.*`, from the flight recorder's `tap`
  acts), what the reactor **began** (`MouseModifierDragBegin` /
  `MouseEdgeDragBegin`; from 0.8.6-plus.1 `ModifierMouseDown` /
  `EdgeMouseDown`), how many **updates** it handled and how far apart
  (`MouseModifierDrag`; from 0.8.6-plus.1 `DragMotion`, with the release's
  `MouseUp` standing for the old `last` report), and the
  **`modifier_drag_end`** act: action, edges, aim and where the window was
  left. Either vocabulary gives the same metrics, so a build is compared with
  a baseline recorded on the other;
- **every frame rift wrote** to each window (`Out` lines), split at the
  reactor's handling of the release, and how the app's reports of them were
  **classified** (`frame_change` branches);
- the pointer warps, refusal acts and superseded writes in the window;
- how long the frames took to settle, how far behind the hand the reactor
  was, and whether two tiles overlapped at any sample.

Goldens are those relative numbers with a tolerance (10 px for the fast app,
30 for the slow one, 40 where a spasm is judged), never absolute coordinates.

Every recording starts with the environment it was made in: each display's
bounds (`dtool list`) and visible frame (rift's `frame`), the insets between
them -- which is where the menu bar and the Dock actually are -- and the
Dock's `orientation`, `autohide` and `tilesize`. Other harnesses change both
between runs. `--check` refuses to compare when the main display's bounds or
visible frame differ, since the fixture's geometry hangs on them, and reports
any other difference in the display set or the Dock as a `NOTE` at the top.

Each gesture also carries **guards**, judged on the spot whatever the
baseline says: the edges moved as the entry promises, the tap claimed every
event of a matching gesture and none of a non-matching one, the right edge
was chosen, no tile report was read as the user moving it, no frame was
written to a window while the user was dragging it, the modifiers were let
go, no tiles overlap once settled. A guard that fails in the baseline is
recorded as failing; `--check` then reports it as `KNOWN` rather than
`REGRESSION`, and a guard that fails now and passed then is a `REGRESSION`.

## Coverage

| entry | where |
|---|---|
| [DR-15](../../docs/regression-catalogue.md#dr-15) exact modifier match; the press, drag and release are claimed | `float/move`; `float/{alt-only-resize, alt-only-move, cmd-only-resize, superset-move, ctrl-alt-resize, no-modifier-move}` must claim nothing and move nothing; `tile-modifier/move-button-on-tile` |
| [DR-16](../../docs/regression-catalogue.md#dr-16) edges by the half pressed, measured from the press, stopped at the fixed edge | `float/resize-{right,left,bottom,corner}` and their returns, `float/fling`, `limits/tile-fling` |
| [DR-17](../../docs/regression-catalogue.md#dr-17) a tiled resize moves the grabbed boundary, the neighbour follows, other boundaries stay | `tile-modifier/left-interior`, `top-interior-vertical`, and every tile gesture's neighbour edges |
| [DR-18](../../docs/regression-catalogue.md#dr-18) the app's trailing reports are echoes | `tile-modifier/short-drag`; the `echoes` guard on every rift-driven tile drag |
| [DR-19](../../docs/regression-catalogue.md#dr-19) a press beside the screen edge moves the edge that has a neighbour | `tile-modifier/left-screen-side`, `right-screen-side`, `bottom-screen-side-vertical` (both axes), with `end.edges` |
| [DR-20](../../docs/regression-catalogue.md#dr-20) the outer edge resizes through the other boundary | `edge/outer-rim`: the app's own rim resize, the screen-side edge stays put, and no write while the button is down |
| [DR-21](../../docs/regression-catalogue.md#dr-21) no ratchet against a slow app | `slow-app/spam-8-{1..4}`, `spam-9`, `thrash-9`, `travel-left`, `long-drag-slow`; `limits/{floor, partial-return, six-reversals, control-turnaround}`; `refusal/*`; `float/update-rate` |
| [DR-22](../../docs/regression-catalogue.md#dr-22) 8 ms updates, collapsed not queued, not animated | `float/update-rate` (`gap_ms`, update count), `tile-modifier/animate-on`, `slow-app/long-drag-{slow,fast}` (writes, settle) |
| [DR-23](../../docs/regression-catalogue.md#dr-23) the gutter grab, its 8 px zone, the outer rim left to the app | `edge/{gutter-x, gutter-y, grab-inside, grab-miss, corner, outer-rim}` |
| [DR-24](../../docs/regression-catalogue.md#dr-24) the tap subscribes to `*MouseDragged` | the `tap-claims` guard on every claimed gesture, left and right button, with the edges guard beside it |
| [DR-25](../../docs/regression-catalogue.md#dr-25) a press on an untracked child surface acts on the window it is in | `child-surface/{move-on-child, resize-on-child}` |
| memory `refusal-needs-two-writes` | `refusal/refuse-shrink` (undeclared floor: the neighbour must give way), `slow-app/travel-left` (no minimum learnt from late answers) |

The standalone scripts this absorbs, adapted rather than called (the originals
are untouched): `scripts/resize-direction-test.py` is `tile-modifier/*-screen-side*`
and the spam half of `slow-app`; `resize-lag-test.py` and `resize-spam.py` are
`slow-app/spam-*` and `long-drag-*`; `resize-limit-test.py` is `limits/*`;
`scripts/handson.py`'s resize parts are `edge/gutter-x` and `float/resize-right`.

### Rates: why spam and thrash are not posted by mtool

mtool paces its events with `usleep`, and inside the guest's Aqua-session
LaunchAgent (where every harness runs) an 8 ms sleep takes about 41 ms --
timer coalescing; `taskpolicy -l 0 -t 0` does not lift it. So `mtool spam ...
8` runs near three cycles a second, a 16 ms drag step lands about 55 ms
apart, and the rates DR-21 is about (eight or nine presses a second, where
one press's writes and notifications are still in flight across the next)
are never reached. That also applies to `scripts/resize-spam.py`,
`resize-lag-test.py` and `resize-direction-test.py` run through `vm-run`.

So `spam`, `thrash` and the update-rate `sweep` go through `Poster` in run.py:
the same `CGEventCreateMouseEvent` / `CGEventPost(kCGHIDEventTap)` calls and
the same event sequences as mtool's (thrash draws from libc's `random()`
seeded 1, exactly as mtool does), paced by spinning on the clock. Every other
gesture is mtool's. Each gesture's achieved rate is read back from the tap's
own acts (`rate.presses_per_s`, `rate.drag_gap_ms`), and the spam, thrash and
sweep gestures carry a `rate` guard: a burst that reached rift at three
presses a second fails instead of passing a gentler test.

## Not covered

- **Drop, swap, overlay and seam** (DR-01 to DR-14, and modifier moves across
  the display seam): the `drag-drop` harness owns them.
- **Layouts other than bsp.** Every tiled expectation is written against
  `[left | top / bottom]` in bsp; stack, traditional, master-stack and
  scrolling resize are not driven.
- **Real hardware.** No trackpad, no 120 Hz pointer, no physical modifier
  keys: the modifiers here are synthetic FlagsChanged events.
- **The tap's own 8 ms flush.** What the trace shows is the reactor's
  handling of the updates, which trails the tap in the guest; `gap_ms` is
  characterised, not held to 8.
- **Real apps.** laggyapp and probeapp stand in for TextEdit, Safari and
  Electron. TextEdit is unusable here anyway: a right press that reaches it
  opens a context menu, which swallows every event after it.

## False failures in this area

- **The synthetic modifier latch.** A synthetic event posted with flags
  latches them, and later events without flags inherit them, so a plain edge
  drag after a Cmd+Alt one is a Cmd+Alt drag (docs/tracing.md). The guest has
  arrived with Cmd latched (`0x100000`) from an earlier run. The harness posts
  FlagsChanged for every key before the press and after the release, reads
  `CGEventSourceFlagsState` back, and stops (`BROKEN`) if anything is still
  latched.
- **bsp's ratio clamp.** Splits are clamped to [0.05, 0.95]: about 107 px on
  this display. laggyapp's floor (300 x 232, declared to the window server) is
  larger, so a boundary here stops at the app's floor, not the clamp. Neither
  is a bug; `limits/floor` measures it rather than assuming it.
- **`left_at` lags.** `modifier_drag_end.left_at` is the app's last report,
  which trails the write (memory `modifier-resize-screen-edge-reversal`):
  `end.err.*` is a change to review, never a regression.
- **The reactor can trail the hand in the guest.** On a rift that had been up
  for a while, a 20-step drag was handled about a second after the release:
  each update is interleaved with the app's reports of the last write, so it
  cannot be collapsed. On a freshly started rift the same drag was handled
  within a millisecond. Geometry is read only once the frames have held still;
  `lag.release_ms`, `settle_ms` and `gap_ms` are reviewed, with a loose
  tolerance, never failed.
- **`config set --key K --value V` is refused.** The command's own help text
  documents that form, but the CLI takes the key and value as positionals
  (`config set -- K V`), which is what the harness uses (config-compat holds
  the documented form as a verdict of its own).
- **The guest's config is not the host's.** The guest enables `edge_resize`;
  the developer's own config leaves it off, as DR-23 says. The harness sets
  the mouse settings it assumes for the run and puts them back, so it judges
  the same thing either way.
- **The press half.** The edge a press chooses is decided by which half of the
  window it is in, and a press at the exact middle is a coin toss on rounding.
  Presses meant to be "level" are at 0.55, not 0.5.
- **A press that lands on something else.** The harness checks the window
  under every press point (front to back, from `dtool frames`) and skips the
  gesture rather than measure a press on somebody else's window.
- **App minimum sizes** in general (memory `app-min-size-fakes-tiling-bugs`):
  the fixture is three windows, so every slot is three times laggyapp's floor.
- **`query windows` has no `min_size`.** chaos.py's `window_map` reads one; it
  is always absent. A learnt minimum shows only in the layout and the
  `refusal` / `refusal_pending` acts.

## The baseline (rift 0.5.10-plus.9+a51dbac1e50d)

Recorded 2026-11-22 13:58 in the guest (2147x1168 main display), 205 s: 56
cells pass and 6 fail. An earlier recording skipped nine cells because a
full-screen Safari window another run had left sat under the presses; it was
re-recorded after quitting the leftover TextEdit and Safari instances. The
failures are standing failures of the current build, which `--check` reports
as STILL FAILING rather than as regressions:

- `limits/floor`: a resize driven past the window's floor moved its top and
  bottom edges 193 px where the guard expects them to stay.
- `limits/tile-fling`: after a fast modifier resize of a tile, two tiles
  overlap by 13 px once settled.
- `refusal/refuse-shrink`, `refuse-shrink-again` (DR-21): against a window
  that refuses to go below 420 px, the boundary went 800 px where the guard
  expects 646, so the refusing neighbour did not give way as the catalogue
  says; rift logged 13 refusal acts and no pending refusal.
- `slow-app/spam-8-1`, `spam-8-2`: eight presses a second against `laggyapp`
  leave the right tile's left edge 40 px off its slot, and once 35 px of
  overlap.

## Running it

Everything that moves a window runs in the guest under the VM lock. On the
host, the flags wrap `scripts/vm-exec` (and wait for the lock up to
`HX_LOCK_WAIT`, default four hours, in vm-exec's first-come queue); run them
in the background from a tool with a short timeout, and do not cancel a
waiting run to restart it, which loses its place.

```bash
harness/pointer-resize/run.py --baseline        # record baseline/<rift --version>/
harness/pointer-resize/run.py --check           # judge the guest's build against the newest baseline
harness/pointer-resize/run.py --check --only edge,float
harness/pointer-resize/run.py --selftest        # offline, anywhere: the comparison fails on regressions
harness/pointer-resize/run.py --selftest-live   # in the guest: wrong expectations on real gestures fail
harness/pointer-resize/run.py --check --faults  # both in one locked run, which saves a turn in the queue
harness/pointer-resize/run.py --probe           # the guest facts the harness relies on
harness/pointer-resize/run.py --list
```

Or by hand, which is the same thing. Keep stderr: vm-exec reports rift's
death there.

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/pointer-resize \
    harness/pointer-resize/run.py --baseline 2>&1 | tee /tmp/pr.log
harness/pointer-resize/run.py --save /tmp/pr.log     # write baseline/<version>/ from the log
harness/pointer-resize/run.py --judge /tmp/pr.log    # or judge it, offline, against the baseline
```

Exit status: 0 clean; 1 a guard failed (`--baseline`) or a regression
(`--check`); 2 refused to start (rift not answering, a foreign tiled window on
the main desktop, no baseline, another main display); 3 the run could not
restore the guest, or rift was dead at the end of it.

**A run that leaves rift dead is a failed run**, whatever it printed: the run
says so itself (`rift is NOT running at the end of this run`, exit 3), the
host wrappers turn vm-exec's own `rift is NOT running after this run` into a
failure and write no baseline, and `--save` refuses a log that carries it. A
rift that restarted during the run (its pid changed) fails the run too. The
run also stops (`BROKEN`) the moment rift stops answering between scenarios,
rather than recording a guest with no window manager.

What it changes and puts back: `settings.mouse.*` and `settings.animate` if
they differ from the developer's config (they do not, today), and
`settings.animate` on for one gesture. It opens and closes its own windows,
and touches no window it did not open.

## Proving it can fail

`--selftest` (offline) writes the signature of each regression this harness
exists for into a copy of the newest baseline -- the numbers a build with that
bug would record -- and requires `--check`'s comparison to call it a
regression: the v0.5.10 dead gesture (press claimed, no dragged events
consumed, nothing moves) on float, tile and gutter gestures; DR-19's reversed
edge; DR-17's neighbour left behind; DR-21's ratchet under spam and thrash; an
inexact modifier set claiming the press; the edge grab no longer claimed; a
guard newly failing; a gesture newly skipped; a run that left rift dead. It
also requires the baseline against itself, and 3 px of jitter on every edge
of every gesture, to come back clean, a recording from another main display
to be refused, and a moved Dock to be reported. A case is only applied where
the baseline can tell the difference, and the selftest fails if one found
nowhere to apply.

`--selftest-live` (in the guest, about a minute) posts real gestures with
wrong expectations: DR-19's pre-fix expectation (the screen-side edge moves),
the move button where a resize is expected, and the resize posted with no
modifiers -- which is what a dead tap looks like from outside -- beside one
right expectation as the control. Each fault must fail and the control must
pass.

## Run time

(filled in from the baseline run)

## Files

- `run.py` -- everything: the guest run, the host wrappers, the comparison, both selftests.
- `fixtures/probeapp.m` -- the refusing window and the child surface; built in the guest into `~/rift-harness/pointer-resize/`.
- `baseline/<rift --version>/recording.json` -- every gesture's metrics and guards; `summary.txt` beside it.
