# drag-drop

Harness idea 8 in [docs/regression-catalogue.md](../../docs/regression-catalogue.md),
"Drag, drop and overlay". It records what dragging a window by its title bar
does in the running build -- onto a tile's middle and each of its four edge
triangles, into its own slot, onto nothing, onto a float, over a stack, across
the seam to the other display, a float carried over the seam with and without
`mouse.takeover_float_drags` -- and what the drop overlay does while it
happens, so that the build after the upstream v0.8.6 merge (which rewrites
input handling and deletes `src/actor/drag_swap.rs`, whose drop zones this
harness pins from the outside) can be held to it.

Black box throughout: pointer input posted with `mtool dragpath`, rift read
through `rift-cli query`, the window server through CGWindowList (`cgwin.py`,
ctypes, no helper to build), decisions through the flight recorder. Nothing
calls into rift's code.

## Coverage

| Entry | What the harness pins | Scenarios |
| --- | --- | --- |
| DR-01 | the middle half swaps; each edge triangle inserts on its side (bsp) | `swap-middle`, `insert-left/right/up/down`, `overlay-disabled` |
| DR-02 | the target is the tiled window under the pointer; the dragged window's own slot never is; a float never is | `own-slot`, `onto-float`, `empty-menubar`, every tile drop's `acts.drops` |
| DR-03 | members of one stack are never each other's targets | `stack-member`; `cross-onto-stack` records the cross-display case |
| DR-04 | a drag that ends with no drop arranges the window back into its tile | `own-slot`, `retreat`, `empty-menubar`, `escape` (`dragged.in_slot`) |
| DR-06 | a drop from another display is always an insert (no swap across trees), previewed on the target's display; the 150 ms dwell; the 24 px gap grace | `cross-insert`, `cross-middle`, `cross-back`, `zone-change`, `gap-grace` |
| DR-07 | a drop lands on the pointer's display however far the frame hangs over the seam | `insert-left` (C hangs over onto the probe), `cross-*` |
| DR-08 | the dropped window is filed under the desktop whose tree drew the target, and the window server agrees | every scenario: `dragged.display`, `dragged.server_agrees`, invariant `filed_where_the_server_shows_it` |
| DR-09 | (partly) the dragged window is held for the drag | `acts.held` |
| DR-10 | a float's drop is followed, not enforced | `float-onto-tile`, `float-cross`, `float-straddle` (`float.followed`) |
| DR-11 | a dragged float stays floating, its desktop follows the display, its AX notifications are silenced | `float-cross`, `float-straddle` (`acts.space_sync`, `acts.silenced`) |
| DR-12 | a window-server straddle rests where it was let go (the seam watch); a programmatic one is finished onto the pointer's display | `float-straddle`, `takeover-straddle` |
| DR-13 | `takeover_float_drags`: rift consumes the strip drag and moves the float itself | `takeover-straddle`, `takeover-move` |
| DR-24 | the tap sees `LeftMouseDragged`, which the takeover is driven from | `takeover-*` (`acts.tap_consumed`, `acts.modifier_drag`) |
| UI-01 | the overlay comes up only for a tile dropped on a tile, on the target's display, and not at all when disabled | every tile scenario; every float scenario (absent); `overlay-disabled` |
| UI-02 | the overlay is up exactly while a drop is pending: gone on leaving the target, gone after every release, never stranded | `retreat`, `empty-menubar`, `own-slot`; invariant `overlay_not_stranded` everywhere |
| UI-03 | the overlay comes back after its panel is thrown away or taken off screen | `overlay-rebuilt`; `overlay-hidden` tries an order-out from outside (below) |
| IC-11 | a run-time `config set` throws the panels away and the next drag builds a new one | `overlay-rebuilt` (`phase.new_panel`) |
| DC-44, DC-45 | a frame moved behind rift's back with the button up -- what macOS does to remembered windows a beat before a display arrives -- is not read as a drag or a resize, and does not move the window to another desktop | `relocate-whole`, `relocate-offscreen`, with `relocate-one-edge` as the control that is read as a resize |

`run.py --list` prints the same, from the code.

Deliberately not covered:

- **Modifier resize, edge resize, spam and thrash** (DR-15 to DR-23, DR-25):
  the `pointer-resize` harness. `edge_resize` is on in the guest's config, so
  every press here is placed to avoid it (below).
- **Overlay panel geometry in general** (the tile halo, the stack line): the
  `screen-geometry-docks` harness.
- **The region the overlay draws.** The panel covers the target display's
  visible frame and the Liquid Glass region is a view inside it, so
  CGWindowList reports which display and when, with the order-in pop and the
  fade-out as a few samples of shrunken bounds and falling alpha, but not the
  rectangle drawn. UI-01's "the whole target, or the half it will occupy" stays
  with `unit:reactor::split_preview_is_where_the_window_lands_not_half_of_the_target`.
  Reading it from pixels would need Screen Recording and an image diff around a
  moving window. UI-04 (macOS before 26) and UI-05 (the tint) are likewise out
  of reach.
- **DR-05** (an insert the target refuses) and **DR-14** (discovery deferred
  during a drag): no gesture produces the first on demand, and the second has
  no clean outside observable.
- **UI-03's order-out behind rift's back.** Nothing outside rift can take its
  panel off screen in this guest: `-[NSRunningApplication hide]` is refused
  for rift, an accessory app, and no other process may order another's
  windows. `overlay-hidden` still asks (and records `phase.hide_sent` false),
  so a build that becomes hideable is reported; the recovery itself is only
  exercised through the rebuild in `overlay-rebuilt`.
- **A real display plug.** The lead's brief asked for drags macOS reports before
  rift hears of a display change. The guest's one virtual display must not be
  detached, so the relocate group has `hopapp` move its own window exactly as
  macOS moves a remembered one (a whole-frame move at the app's natural size,
  no pointer, no rift transaction). That exercises the reading of such frames
  (`events/window.rs`, `resize_ignored_relocation`), not the race with the
  display reconfiguration; `scripts/mc-seam-test.py plug` remains the manual
  check for that, and the churn battery owns DC-44 as a whole.

`scripts/drag-across-displays.py` is absorbed as `cross-empty` (a tile carried
to a display with nothing tiled lands tiled there, inside it).
`scripts/mc-seam-test.py` is about dragging desktops in Mission Control, not
windows; what it shares with this area -- windows over the seam after a move --
is absorbed as the float seam scenarios and the relocate group. Neither
original is changed.

## What a scenario records

Each scenario starts from an arrangement, rebuilt from all-floating whenever
what is on screen is not exactly what that arrangement produced earlier in the
run: A, B and C tiled on the built-in display in that order (bsp lays that out
`H[A,V[B,C]]`), P tiled on the probe or parked there floating, F a float, H a
`hopapp` window. Then one drag, sampled every few tens of milliseconds while it
runs, then the state it settled into. The golden for a scenario:

- `start`, `after`: each display's shown tree, canonical (single-child
  containers collapsed, a split nested in a split of the same orientation
  flattened, so bsp's `H[H[C,A],B]` reads `H[C,A,B]`); `start_raw`,
  `after_raw` keep rift's nesting.
- `windows`: every test window's display role and state, found across every
  desktop (an unfiltered `query windows` sees one display's shown desktop).
- `dragged`: where the dropped window is filed, its state, whether the window
  server has it on that desktop (`CGSCopySpacesForWindows`), and whether its
  window-server frame sits in its slot.
- `overlay`: from CGWindowList, rift's level-25 windows on screen with alpha
  above zero during the drag -- seen or not, on which displays (by the panel's
  centre) and on which one last before the release (the drop's), whether its
  bounds fit that display, blinks between first up and release, gone before
  the release, time to first up and to gone after the release, stranded at the
  end of sampling, back after it went.
- `float`: a float's share of each display, inside one, straddling, flush to
  an edge, and how far it rests from where the drag carried it.
- `acts`: from a flight-recorder dump sliced to the gesture -- the `drop`
  decisions by label and role (pending target, session, origin and landing
  display), the second empty `drop` each release produces, whether rift held
  the window, wrote it a frame mid-drag (`Out` lines before rift's own
  `MouseUp`), synced a float's desktop, silenced it, drove a `modifier_drag`,
  and which tap events it consumed. From 0.8.6-plus.1 a taken-over move has
  no `modifier_drag` acts: the claimed press is a `ModifierMouseDown` naming
  the window, which counts the same. The merged build also logs one `drop`
  per release, not two, and its `held` is always null (a held window is a
  native drag session), so those two readings differ from a 0.5.10-plus.9
  baseline without anything having changed for the user.
- `verdicts`: invariants judged live and guarded: every test window accounted
  for, none in limbo, tiles in their slots and on their display, the dropped
  window filed where the window server shows it, the overlay never stranded
  and steady (no blinks) where the pointer stays on one target, no frame
  written to a window while it is dragged (except where rift drives the drag),
  a float still floating.
- `expect`: the catalogue's claim, from `fixtures/expectations.json`,
  evaluated against the recording. Tree claims are computed from the start
  trees by a small model of the drop (swap two leaves; remove the dragged leaf
  and split the target), so they hold whatever start shape the build produces.

`detail` keeps the sample timeline, the points, every act count and the frames,
for reading a difference; it is never compared. A scenario that errors keeps
its samples there too.

Each recording's `environment` holds what the run found: the display set
(`dtool list`) and how the probe sits beside the built-in, the visible frames,
the Dock (edge, auto-hide, the display it is on), the drag-related config
keys, the layout modes, rift's pid, and notes (foreign windows floated, a
latched modifier released). `--check` refuses to compare across a different
display set or arrangement, and compares through a moved Dock -- every golden
is relative to the visible frames -- reporting it as an `(environment)`
finding.

## Running it

From the host. Each group is its own locked run, queued first come first
served (`HX_LOCK_WAIT`, default 14400 s here), and each sets the guest up and
puts it back on its own: `tiled` holds the guest about five minutes, `cross`,
`float`, `overlay` and `relocate` two or three each. The harness never
creates or destroys a desktop, and reads every display's `space_ids` rather
than assuming how many there are.

```bash
python3 harness/drag-drop/run.py --baseline              # every group, one locked run each; writes baseline/<rift version>/<group>.json
python3 harness/drag-drop/run.py --check                 # every group; compares each with its newest baseline
python3 harness/drag-drop/run.py --check --group tiled   # the groups named, in one locked run
python3 harness/drag-drop/run.py --selftest              # offline, seconds
python3 harness/drag-drop/run.py --list
```

The guest half is the same file. Driven by hand it compares against the
baselines pushed with it:

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/drag-drop harness/drag-drop/run.py --check --group tiled
```

`--baseline` and `--record` run that way print the recording between
`===DRAG-DROP-RESULT-BEGIN===` markers; `run.py --baseline --import LOG` on
the host files a saved log. The host keeps each run's raw log and `--check`
recording under `$TMPDIR/drag-drop-runs/` (outside this directory, which
vm-exec pushes whole).

`--check` prints every difference as a finding: REGRESSION for a changed tree
after a drop, a dropped window filed elsewhere or in another state, the overlay
appearing or vanishing or moving display or stranding, a changed drop decision,
a write to a window mid-drag, a float clamped or left, an invariant or
expectation that held and no longer does, a scenario that stopped running;
REVIEW for the rest (nesting, timings past 350 ms, act counts). It refuses to
compare recordings made on a different display set.

`--selftest` proves the harness can fail: the oracle on known trees; the
newest baseline compared with itself is clean; timing jitter and renumbered
panels are not findings; each kind of injected fault (a changed tree, the
overlay missing, appearing, on the other display, stranded or blinking, a drop
filed elsewhere or left floating, another target, a write mid-drag, a float
clamped, a broken invariant or expectation, a window gone) is reported as a
regression in every scenario it applies to, one at a time; a scenario that
stopped running; a recording from another display set refused, a moved Dock
compared through and reported; and every expectation the build meets today,
made wrong (the wrong pair swapped, the other side, the overlay the other way,
the other display, a float clamped, no takeover), must fail.

Exit status: 0 clean; 1 a regression, a broken invariant, an expectation not
met, or a scenario that could not run; 2 nothing to compare or an environment
it cannot measure; 3 the guest was not put back as found (read the RESTORE
lines and finish it by hand), or rift died during the run.

**A run during which rift died is discarded**: rift's pid is taken at the start
and compared at the end, and vm-exec's "rift is NOT running after this run" is
watched for. Either way the host neither files the recording as a baseline nor
compares it, and exits 3.

## The baseline (rift 0.5.10-plus.9+a51dbac1e50d)

Recorded 2026-11-22 14:01 to 14:16 in five locked runs, one per group, with
the test windows from `ddapp`. Every scenario ran; one fails a catalogue
expectation on the current build, recorded as a standing failure:

- `takeover-straddle` (float group): a float dragged with
  `takeover_float_drags` on and dropped straddling the seam between the two
  displays does not end inside one display and flush with its edge
  (`float.inside`, `float.flush`).

## What it changes in the guest, and puts back

- Opens five windows titled `DD-{A,B,C,P,F}`, one process of its own
  [ddapp.m](ddapp.m) each (built in the guest into `~/rift-harness/bin/ddapp`
  with a `.sha256` stamp of its source; a binary of that name without the
  stamp is left alone), and for the relocate group one `hopapp`; quits them
  all at the end. Each instance also quits when the run that started it
  goes. The harness first opened TextEdit documents; on a guest other
  harnesses had left TextEdit windows on hidden desktops and in fullscreen
  spaces, `open -a TextEdit` stopped showing them, and three groups' runs on
  2026-11-22 measured nothing. A run whose setup fails is never filed as a
  baseline or compared.
- Floats any window an earlier run left tiled on a shown desktop, for the run,
  and tiles it again after.
- Sets `settings.mouse.takeover_float_drags`, `settings.ui.drop_overlay.enabled`
  and `settings.ui.drop_overlay.follow_rate` at run time for the scenarios that
  need them and sets each back straight after, then compares every drag key
  with what it found; `config reload` is the fallback (a run-time set never
  touches the file). A key it cannot put back fails the run with status 3.
- Switches the built-in desktop to the stack layout and back to bsp.
- Asks AppKit to hide and unhide rift (`overlay-hidden`; refused on this
  guest), checking it is not left hidden.
- Posts FlagsChanged releases for every modifier before each drag, after its
  Cmd-W and at the end, so it leaves no modifier latched behind it.
- Never restarts rift, never touches a display, never creates or destroys a
  desktop, and leaves `layout.ron` alone.

## False failures in this area

- **The drag is slow.** `mtool`'s 16 ms steps run at about 50 ms in a
  LaunchAgent (timer coalescing), so a leg takes about 1.6 s and a drag five or
  more. Same in every run; overlay timings are REVIEW-only, with 350 ms slack.
- **Zones need dwell and movement.** A zone change is believed only after the
  pointer has been in the new zone for 150 ms, and is only evaluated when the
  dragged window moves. A pointer that arrives in a zone and stops drops with
  the zone it came through. Every scenario's last leg therefore runs between two
  points inside the final zone.
- **A latched modifier.** A key posted with modifier flags (`dtool key 13
  cmd`, the Cmd-W and Cmd-N every harness that opens or closes windows uses)
  leaves those flags set in the guest's synthetic input state, and every later
  `mtool` event carries them (docs/tracing.md). On 2026-11-22 Command was found
  latched for a whole sitting: rift logged `held modifiers do not match ...
  held=Modifiers(192)` at every press, every drag here was a Command-drag, and
  a Command-press on a document's title opened its path menu instead of moving
  the window. So each gesture first posts a FlagsChanged release for every
  modifier and checks that a fresh event carries none, failing the scenario if
  one stays set; the run releases them again after its own Cmd-W and at the
  end, and notes it when it found one latched.
- **The press must land on the title bar.** 12 px down and 30% across:
  past the traffic lights, clear of a centred title, and more than
  `edge_grab_px` (8) from any interior boundary, because `edge_resize` is on in
  this config and a press near a boundary grabs it. Floats are pressed a third
  of the way across, clear of the centred document title. The window is raised
  through rift first and the window server is asked what is front-most at the
  point; a covered press is a harness error, not a finding. A drag in which
  the window never moved is reported the same way.
- **A focus that does not take.** A float or tile toggle and Cmd-W act on the
  window in front -- rift's main-window tracker (`is_focused` in `query
  windows`) -- not on the window `window focus` last named. After a drop
  across displays, `window focus` was seen to be accepted while TextEdit kept
  another window main, and every toggle then hit that one. So the harness
  checks `is_focused` after every focus, falls back to a click on an uncovered
  part of the title bar, and never sends Cmd-W unless the window it means to
  close is the one in front. Each fallback is recorded on the scenario as
  `focus_fallbacks`.
- **`mouse_follows_focus` warps the pointer** after the harness's own focus
  commands; each drag's first move puts it back.
- **Two `drop` acts per release.** The second is empty (`session` null); it is
  counted, not compared as a decision.
- **The overlay's pop and fade.** For a few samples after ordering in and
  during the fade-out, the panel's bounds are scaled about its centre and its
  alpha falls; the display is judged by the centre and "up" means alpha above
  zero.
- **A window-server straddle is legal.** macOS lets a title-bar drag rest over
  the seam, clipped; only programmatic placements are relocated. A straddling
  float after `float-straddle` is the design (the seam watch in
  `events/drag.rs`), and DR-12's wording in the catalogue reads as if every
  straddle were clamped.
- **No arrange follows a relocation without a display change.** `rift` leaves a
  relocated tile where macOS (here `hopapp`) put it until the change settles,
  so in the relocate group H is left out of its slot (or, past the edge, off
  every display) by design; `tiles_settled` and `tiles_on_their_display` are
  not judged there.
- **Escape is not rift's.** rift has no Escape handling for a drag, and the key
  goes to the frontmost app; `escape` records what happens, it claims nothing
  about the tree.
- **Foreign windows.** Another harness's leftovers on a shown desktop would be
  leaves in every tree; the run floats them for its duration and says so in
  `environment.notes`.
- **Ids renumber.** Desktops, window-server numbers and panel numbers change
  between runs; only roles, labels and shapes are compared.
