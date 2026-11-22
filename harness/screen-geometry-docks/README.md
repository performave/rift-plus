# screen-geometry-docks

How the running rift computes the tiling area, and how it draws its own
panels, recorded in the VM so that the upstream v0.8.6 merge can be told
exactly what changed. Upstream rewrote screen handling (`src/sys/screen.rs`
conflicts), the menu bar and the stack line; the tile halo, the drop overlay
and external-dock support are fork-only and have to come through intact.

This is harness idea 15 in
[docs/regression-catalogue.md](../../docs/regression-catalogue.md#harness-ideas)
("Screen geometry and docks") plus the catalogue's UI area at rest.

## What it covers

| Scenario | Catalogue | What is asserted |
|---|---|---|
| `geometry-as-found` | LE-19, the visible frame | Each display's usable frame (`query displays`) against first principles: the menu bar's height plus one, Apple's Dock's thickness on its own side of the one display it is on. The Dock's side agrees with AppKit's `visibleFrame`. Tiles read from the window server fill the frame less the outer gaps; tiles side by side and one above another sit `inner.horizontal` / `inner.vertical` apart. |
| `dock-bottom`, `dock-right` | LE-19 | The same, with Apple's Dock moved (`defaults write com.apple.dock orientation`, `killall Dock`). |
| `dock-left-autohide` | LE-19 | An auto-hidden Dock reserves nothing. |
| `dock-left-large` | LE-19 | 64pt Dock tiles: a thicker Dock, a narrower frame, still matching AppKit. |
| `dock-restored` | LE-19 | The guest's own Dock settings put back give the starting geometry. |
| `menubar-autohide` | the menu bar inset | The menu bar auto-hidden: rift's frame starts at the top of the display within 20 s, and comes back when the menu bar does. |
| `menubar-state-after-cue` | the menu bar inset | Characterised, not judged: the preference and its notification first, the window server's auto-hide state 1.5 s later. Records whether rift follows when the state changes after its cue. |
| `gaps-global` | gaps | Outer 20/30/40/50 and inner 15/25 set at runtime; every display follows. |
| `gaps-per-display` | gaps (`per_display`, untested before) | An override keyed by the side display's UUID moves only that display's tiles. |
| `external-dock` | LE-18 | `fakedock` listed in `settings.layout.external_docks`, step by step, with the tiles sampled every 20 ms across each step (below). |
| `tile-halo` | UI-06, UI-07 | The halo over a float toggle each way and over a window a rule tiles on arrival; quiet for a focus change and with `on_open = false`. The panel is level 25, on screen within 700 ms (1.5 s for an opening window), covers the usable frame of the window's display with the window inside it, and is gone within `duration_ms` plus AppKit's close animation (400 ms allowed). How AppKit animates it is recorded. |
| `panel-rebuilds` | UI-02 / UI-03 at rest, IC-11 | No overlay on screen at rest. Six runtime `config set`s, each followed by a flash: every flash uses a new panel (the set rebuilt it) and rift owns no more windows afterwards than before (nothing leaks). |
| `stack-line` | the stack line | With `stack_line.enabled`: one line for a stack, horizontal or vertical with the stack, beside it and running its length, in both orientations (cases are named by the stack's own orientation: switching a desktop back to stack restores the stack tree it last had, LE-04, so which comes first varies); none for a stack of one. None of the lines is a managed window. |
| `menu-bar-extra` | the menu bar | `menu_bar.enabled` on and off. What window, of any owner, appears in the menu bar strip is recorded; on macOS 27.2 none does, so presence is not asserted (see Not covered). rift's windows are not managed while it is on. |
| `own-windows` | admission | None of rift's own windows (halo, overlay, stack lines, status item) is ever listed by `query windows` on any desktop. |

The `external-dock` steps, each with its own expectation:

| Step | Kind | What it shows |
|---|---|---|
| `appear` | settled | The dock is found and its **bar** (inset 4 + 48 = 52pt), not its 180pt window, is reserved, after the 700 ms settle. |
| `hover-label` | none | A short element sticking 100pt out of the bar moves nothing. |
| `bar-grows` | settled | 72pt bar: 76pt reserved. |
| `blip` | none | Hidden for 300 ms: shorter than the settle, so nothing moves. |
| `hide`, `show` | settled | Ordered out and back: the space comes back, then goes again, each after the settle. |
| `slide-out`, `slide-in` | settled | The bar leaves its window (a dock that hides by animation) with an Accessibility layout notification: the space comes back. |
| `slide-out-silent` | characterised | The same with no notification. Recorded, not judged: the window list rift polls cannot see content move. |
| `jump-to-side-left` | characterised | The same edge and thickness on the other display. `offer` publishes a change that only moved displays without the settle; recorded, because that branch was written for displays moving, not docks. |
| `side-right` | settled | The dock moved to the other display's right edge: only that display gives way. |
| `side-left-under-apple-dock` | settled | On the edge where Apple's Dock already clears 56pt, a 52pt dock costs nothing more. |
| `main-bottom`, `main-top` | settled | The other edges; at the top it sits under the menu bar and the reservation is measured from the display's edge (30 + 4 + 48 = 82). |
| `config-off`, `config-on` | at once | Changing `external_docks` applies without the settle. |
| `quit` | at once | Quitting the dock app gives the space back without the settle. |

"Settled" means the tiles first moved between 700 ms and 4.5 s after the
change: the change must hold for the settle, and a change only the two-second
poll can see takes up to 2.9 s. "At once" means under 700 ms.

## Not covered, on purpose

- **The drop overlay during a drag** belongs to the `drag-drop` harness, and
  layout operations to `layout-ops`. Only the overlay at rest is here.
- **A Dock at the top** (macOS has none), **a notch** (the guest has none, so
  `menu_bar_inset`'s notch branch is unexercised), **mixed scale factors**
  and **"Displays have separate Spaces" off**.
- **DockDoor Pro itself.** It is not in the guest; `fakedock` reproduces the
  shape `src/sys/external_dock.rs` measures (a window much thicker than its
  bar, the bar three levels deep in the Accessibility tree). A dock that only
  fades, which docs/external-docks.md says rift cannot see, is not tested.
- **Where the halo's ring is drawn**, and its colour, glow, stack rims and
  Reduce Motion, the overlay's tint (UI-05) and glass. The window server
  reports the halo's *panel*, which covers the whole usable frame of the
  display; the ring is layer content inside it, and only a screen capture
  could see it. A LaunchAgent in the guest has no Screen Recording, and
  granting it is a security setting this harness does not touch. So "the halo
  appears over the window" is asserted as "the panel covering the window's
  display appears, with the window inside it".
- **UI-04** (no `NSGlassEffectView` before macOS 26) needs an older guest.
- **Whether rift's status item is showing.** Its actor creates it at runtime
  (`src/actor/menu_bar.rs`), but on macOS 27.2 the menu bar's extras are no
  window of their own in CGWindowList, of rift's or any other owner, and the
  guest gives no Accessibility to anything but rift.

## False failures in this area

Read these before believing a failure here.

- **A visible frame smaller than the display by exactly the menu bar and the
  Dock is the design**, and rift's top inset is the menu bar's height **plus
  one** (`src/sys/screen.rs`). The `+1` is expected.
- **AppKit's `visibleFrame` reserves no menu bar on the side display in this
  guest**, while a menu bar is drawn there and rift reserves 31pt. The
  harness compares rift with AppKit only on the Dock's side, and records
  AppKit's other insets as information.
- **A runtime config change does not survive a Dock restart.** `killall Dock`
  makes rift replay `run_on_start` (`sudo rift sa load`), and `sa load` reloads
  rift's config from its file. So no scenario holds a runtime `config set`
  across a Dock restart, and the restore sets config last.
- **Tiles under a newly shown dock for up to 2.9 s are the settle working**,
  not overlap: a dock change has to hold for 700 ms, and one the window-list
  poll finds can take two seconds to be seen. The threshold is the documented
  one plus slack, not the battery's 0.7 s overlap rule (memory
  `real-world-display-scenarios-noise`).
- **The halo panel's bounds move during a flash, and that is AppKit, not
  rift.** The panel keeps AppKit's default window animation: ordered in, it
  springs from about 98.5% of its size to full (bounds like
  `[16, 9, 2115, 1150]` on a 2147×1168 frame, then a point of overshoot);
  ordered out, it fades and shrinks for about 300 ms more. So the panel is on
  screen about 720 ms for a 420 ms flash, and the ring is drawn up to ~16pt
  off the window for the first ~140 ms. The memory note
  `overlay-panel-probe-and-reload` reads these bounds and alpha as tracking
  the drawn layer content; they track the window animation.
- **The halo's window is reused until a config change.** One panel per display
  is created on the first flash and kept; only a `config set` (or a flash on
  another display) replaces it. A new panel per flash *without* a config
  change would be a change, not a pass.
- **The halo flashes on the float toggle and on a window opening into the
  tree, not on focus.** A flash on focus change is a regression.
- **rift's status item is not necessarily rift's window.** On the guest no new
  window owned by rift's pid appeared when `menu_bar.enabled` was turned on,
  so the scenario looks for a new window of any owner in the menu bar strip
  and records the owner. Anything under 50pt high at level 25 is not counted
  as an overlay either way.
- **A bare executable has no bundle id as far as LaunchServices is
  concerned**, even with an Info.plist embedded in `__TEXT,__info_plist`:
  `NSBundle.mainBundle` reads it, `NSRunningApplication` does not. rift found
  nothing for `external_docks` and the on-open rule matched nothing until the
  fake dock ran from `fakedock.app`. The run prints the bundle id rift reports
  for it, and `external-dock` fails its precondition, not its guards, when
  rift does not see it.
- **The menu bar's auto-hide preference does not change the window server on
  macOS 27.2.** `defaults write NSGlobalDomain _HIHideMenuBar` and
  AppleInterfaceMenuBarHidingChangedNotification left
  `SLSGetMenuBarAutohideEnabled`, which rift reads, unchanged. The scenario
  sets that state with `SLSSetMenuBarAutohideEnabled` first and then writes
  the preference and posts the notification, so whatever cue rift takes comes
  after the state it reads has changed. Setting them in the other order made
  rift read the old state (run 1).
- **rift's stack line is a layer-0 window owned by rift**, so `dtool frames`
  lists it beside the tiles. The harness reads tiles by their window ids.
- **Display ids renumber** when the guest's virtual display is restarted (it
  was 2, then 18, in one afternoon). Displays are named by role, `main` and
  `side`, and matched by UUID.
- **A window another harness left tiled on a shown desktop** is part of the
  tree and fills the tiling area with the harness's own; the run prints them.
  Their minimum sizes can overflow a slot.

## Helpers

Two Objective-C files, each built in the guest by `run.py` itself into
`~/rift-harness/bin`, from the pushed source, the first time and whenever the
source changes (a `.<name>.sha256` stamp sits beside each binary). An existing
binary at either name that is not this harness's is never overwritten.

- **`fakedock`** — the fake dock (`fakedock dock …`, an accessory app, a
  level-20 borderless panel flush to an edge, with the Accessibility tree
  DockDoor Pro has) and the test windows (`fakedock tiles x,y,w,h …`, a regular
  app whose windows resize to anything, so a slot is never below an app's
  minimum). The binary is built to `~/rift-harness/bin/fakedock` and wrapped,
  ad-hoc signed, in `~/rift-harness/bin/fakedock.app` with the bundle id
  `dev.rift-harness.fakedock`, and the harness runs it from inside the
  wrapper: that is what gives it a bundle id rift can see. It takes commands
  on stdin and quits at end of input, so a dead harness never leaves a dock
  behind.
- **`sgdprobe`** — read-only: displays with AppKit's frames and the Dock and
  menu bar state rift itself reads (CoreDock, SkyLight); every window with
  owner, level, alpha and on-screen state; a sampler that prints a line per
  change; plus `notify` and `menubar-autohide` for the menu bar scenario.

By hand, from a pushed checkout:

```bash
scripts/vm-ssh 'cd ~/rift-harness/harness/screen-geometry-docks &&
  clang -fobjc-arc -framework Cocoa -o ~/rift-harness/bin/fakedock fakedock.m &&
  clang -fobjc-arc -framework Cocoa -o ~/rift-harness/bin/sgdprobe sgdprobe.m'
```

and the wrapper is `Contents/MacOS/fakedock` (a copy of the binary) plus an
Info.plist naming `dev.rift-harness.fakedock`, signed with `codesign --force
--sign -`; `run.py` writes both.

## Running it

Every run that moves anything goes through the lock, and queues behind other
harnesses:

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/screen-geometry-docks \
    harness/screen-geometry-docks/run.py --baseline      # record
harness/screen-geometry-docks/run.py --pull              # host: copy it back
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/screen-geometry-docks \
    harness/screen-geometry-docks/run.py --check         # compare
harness/screen-geometry-docks/run.py --selftest          # anywhere, no guest
```

`--baseline --then-check` does the first and third in one sitting, which is
how the committed baseline was made: it records, runs every scenario that does
not restart Dock or change the menu bar again and compares that with the
recording just made (a clean comparison is the noise check), and last runs
`gaps-global` with the `gap+7` fault injected, which has to be reported as a
regression. The guest's queue is long enough that a second sitting can be an
hour away, and a comparison only means something against a baseline taken in
the same one.

- `--baseline` writes `baseline/<rift --version>/` in the guest: `results.json`
  (verdicts and comparable observations), `raw.json` (every reading, samples
  included, which is what the selftest replays) and `summary.txt`. `--pull`
  copies it back into this checkout; do that before the next push, because
  `vm-exec --push` mirrors this directory and would delete it in the guest.
- `--check [--against <version>]` runs again and compares with the newest
  baseline: what changed, in which scenario, and how it is judged. Display
  sizes must match. Exit 1 is a regression (a check that passed now fails), 2
  the environment (a scenario's precondition failed, e.g. the Dock change did
  not take), 3 a change to review (an observed value moved, a check fixed or
  new), 5 a restore that did not complete, 0 nothing changed. Checks that
  failed in the baseline too are printed as `KNOWN` and do not fail the run.
- `--only a,b` runs some scenarios; `--list` names them.
- `--inject <fault>` perturbs one expectation in a live run (`gap+7`,
  `dock-mirror`, `reservation+10`, `settle-at-once`, `halo-duration/10`,
  `leak`, `stack-flip`, `admit-rift`). With `--check` the run passes only if the
  fault was caught: `--check --only gaps-global --inject gap+7`.
- `--selftest [--recording <version>]` replays a recording (the newest by
  default) through every judge. The replay must reproduce the recorded
  verdicts. Each data fault (tiles 9pt off, a frame 12pt narrow, a dock that
  never moves the tiles, a hide applied without the settle, a halo that never
  goes, leaked panels, an admitted rift window, a stack line for a stack of
  one) and each injected expectation must then fail a check that passes on
  the clean replay; a fault whose checks already fail in that recording is
  reported as `skip`, since the recording cannot show it. Last, the comparison
  must call a bent recording a regression. Exit 1 on any blind spot.
- `--restore` puts back what a run that died left behind. Every run writes
  what it is about to change to `~/rift-harness/screen-geometry-docks.state.json`
  first, and a run that finds that file restores it before doing anything else.
  With no such file it still checks rift's frames against the Dock and menu
  bar, and makes rift read its screens again if they disagree.

A full run takes about 200 s in the guest, five Dock restarts with the
scripting addition reloaded and checked after each among it; `--baseline
--then-check` takes about 6.5 minutes (200 + 160 + 30 s).

Every run prints and records the guest as it found it before changing
anything (`start:`: the display set with each display's bounds, AppKit's
visible frame and rift's frame; the Dock's side, display, thickness and
auto-hide; the menu bar), and prints the same after restoring (`end:`). Any
difference is a failed restore. A run during which rift died or was restarted
(its pid changed) is void: it says `VOID`, writes no baseline and exits 2;
vm-exec's "rift is NOT running after this run" means the same.

The restore at the end of every run, whatever happened: quits every
`fakedock`; puts back `_HIHideMenuBar` and the window server's auto-hide; puts
back `orientation`, `autohide` and `tilesize` in `com.apple.dock` exactly
(deleting keys that were not set), restarts Dock and reloads the addition
only if they differ; insists `rift sa status` is healthy; makes rift read its
screens again (a Dock restart) if its frames disagree with the Dock and menu
bar as they now are; then sets every config key it touched back and checks it
reads back equal, and compares the guest with the `start:` record. The Dock
is changed only during the five Dock scenarios, which put it back themselves
(`dock-restored`), so a run killed outright leaves it changed for at most
that stretch; the state file then lets the next run, or `--restore`, put it
back. Anything it could not put back is printed as `RESTORE FAILED` with exit
status 5.

## Fixtures

- `fixtures/gaps.json`: the gap values set at runtime, different on every side
  so a gap applied to the wrong edge cannot pass.
- `fixtures/fakedock.json`: the fake dock's geometry.

`--rejudge [--recording <version>]` derives a recording's verdicts again from
its raw readings with the current judges, leaving the readings alone. The
committed baseline was rejudged once after recording, for two judge fixes the
same-sitting repeat called for (stack cases named by orientation; the status
item characterised), and its `results.json` says when.

## Findings on the baseline build

`0.5.10-plus.9+a51dbac1e50d.dirty` (`main` at `a51dbac`; the `.dirty` is
harness files), recorded 2026-11-22 with `--baseline --then-check`. The
same-sitting repeat agreed with it on every check; the injected `gap+7` was
reported as a regression. Every pass left the guest as `start:` found it.

**Holding:**

- Apple's Dock, as found (left, on the side display), at the bottom, on the
  right, auto-hidden, and with 64pt tiles: rift's frame is the first-principles
  frame on both displays, and its Dock inset matches AppKit's `visibleFrame`
  (56, 56, 56, 0 and 90pt). Tiles fill the frame less the outer gaps, 5pt
  apart. Putting the Dock back gives the starting geometry (LE-19).
- Gaps changed at runtime reach both displays; a `per_display` override keyed
  by UUID moves only that display.
- The menu bar auto-hidden the way System Settings leaves it (window server
  state, then preference and notification): rift's frame starts at y=0 within
  0.2 s, and comes back when the menu bar does.
- The fake dock (LE-18): the bar is reserved, not the 180pt window (52pt; 82pt
  at the top under the menu bar, measured from the display's edge); a 100pt
  hover label and a 300 ms blip move nothing; showing, hiding and moving the
  dock between edges and displays land after the settle, 1.3 to 3.0 s later;
  on the edge where Apple's Dock clears 56pt a 52pt dock costs nothing; and
  `external_docks` changes apply at once (about 200 ms).
- The halo flashes for a float toggle each way and for a window a rule tiles
  on arrival, and not for a focus change or with `on_open = false` (UI-06,
  UI-07). No overlay is on screen at rest; every runtime `config set` gets a
  new halo panel and the old one is destroyed (IC-11, no leak). None of
  rift's windows is ever listed by `query windows`.

**Failing today, kept in the baseline as known failures:**

- *A one-window stack keeps its stack line*, and the 20pt the layout reserves
  for it. By construction: `collect_group_containers` reports every non-empty
  stack (`src/layout_engine/systems/traditional.rs`, around line 1515).
  Upstream's native tab bar replaces this; the check says what it does.
- *Changes inside the fake dock's window are never seen*: the bar growing from
  48 to 72pt, or sliding out of its window and back. rift re-measured only
  when the window itself appeared, moved or went (its log shows no publish
  for those steps). fakedock announces each change with
  `NSAccessibilityLayoutChangedNotification` on its NSView elements; window
  moves evidently do reach rift. Per memory `dockdoor-pro-third-party-dock`,
  DockDoor Pro's own `AXLayoutChanged` does reach rift, so this is more likely
  the fake dock's notifications than rift. Unresolved.
- *Quitting the fake dock gives the space back after 2.5 s*, by the poll and
  the settle, not at once (twice: 2472 and 2533 ms). fakedock is an accessory
  app the harness spawns itself rather than through LaunchServices; memory
  says DockDoor Pro's quit applied at once. Unresolved, as above.

**Characterised, not judged:**

- *rift's menu bar inset depends on ordering.* rift reads the window server's
  auto-hide state only when AppKit reports new screen parameters. Its own
  observers for `AppleInterfaceMenuBarHidingChangedNotification` and
  `com.apple.dock.prefchanged` are registered on
  `NSNotificationCenter.defaultCenter` (`src/actor/notification_center.rs`,
  around line 394), where another process's notification never arrives. With
  the window server's state changing 1.5 s after the preference and its
  notification, rift never follows (`menubar-state-after-cue`). In this
  harness's first run the reverse order left rift on the auto-hidden geometry
  with the menu bar showing, until a Dock restart: its frame started at y=0,
  so macOS pushed every tile 10pt down into the bottom gap.
- *The halo's panel keeps AppKit's default window animation*: on screen 680
  to 770 ms for a 420 ms flash, sprung in from about 98.5% (see False
  failures).
- A dock whose content slides out with no notification at all is not seen,
  as docs/external-docks.md says of a dock that only fades.
