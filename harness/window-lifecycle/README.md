# window-lifecycle

How rift follows one window through its life, recorded on the current build
so the merge with upstream v0.8.6 can be judged against it. The merge brings
upstream's own `native_tabs.rs` (the fork's has the same name), upstream's
window admission centralisation (PR 702), and a rewritten reactor, which is
where the fork's window-identity fixes live. Every one of those fixes is about
an app and the window server disagreeing for a while, and none of them had a
VM scenario.

This is the lifecycle half of harness idea 9 in
[docs/regression-catalogue.md](../../docs/regression-catalogue.md). The
admission matrix (roles, subroles, layers, rules, `manage`) is the
`admission-rules` harness's, and fullscreen, minimise and hide slots are the
`fullscreen-slots` harness's; neither is duplicated here.

## What it does

Each case starts `lifeapp` (below) with two or three windows on an empty
desktop of the main display (the shown one, unless another harness left
windows there), puts the desktop in `bsp` or `stack`, tiles the
windows with the float toggle (the developer's config floats everything by
default), then drives one lifecycle transition and observes, after every step:

- **the tree**: `query layout --space-id`, normalised (node types, layout
  kinds, leaves named by the harness, never by id);
- **each window's state**: listed by rift, a leaf, `is_tiled`, `is_floating`
  (`query windows --space-id`), drawn by the window server (`dtool frames`),
  and still known to it at all (`CGWindowListCopyWindowInfo`, through
  `lifeapp wsinfo`, which sees ordered-out windows `dtool` does not);
- **ghost tiles**: a leaf whose window the window server is not drawing.
  From 0.8.6-plus.1 a minimized, hidden or ordered-out window keeps its slot
  as a leaf the layout allocates nothing to (upstream's slot preservation,
  adopted in place of untiling it), and `query layout` gives that leaf no
  frame. Such a leaf is **set aside**, printed as such per phase, and is
  neither a ghost nor a leaf for the verdicts: it leaves no bare tile, which
  the coverage check confirms;
- **limbo**: a window that is drawn but neither tiled nor floating;
- **coverage**: the share of the tiling area under a drawn tile, which an
  empty slot leaves bare whatever the tree says (frame peek, not JSON);
- **the decisions** the flight recorder logged for the case's windows, sliced
  by phase out of one `execute trace dump`: `native_tab`,
  `hidden_tile_untiled`, `ax_destroyed_retired`, `fullscreen_slot`,
  `ghost_leaf`, `float_rescued` (and a count of `layout_stale_cache` and
  `layout_skip`, which fire on every write);
- **the lifecycle events** the reactor saw for them (`WindowInvalidated`,
  `WindowServerDestroyed`, `WindowServerAppeared`, `WindowsDiscovered`, ...),
  compacted, as evidence that the helper reproduced what it meant to;
- **the AX identity** the recorder kept of each window (`ax_role`,
  `ax_subrole`, `is_standard`, `is_root` out of the `WindowInfo` blobs), which
  is how admission questions are answered after the fact;
- **adoption**: whether `query applications` lists a process's pid, and
  whether one float toggle on its window changes anything.

### Verdicts

Every phase is held to three invariants: no ghost tile, no window in limbo,
and drawn tiles covering at least 90% of the tiling area (a healthy desktop
measures 99%; one ghost among three tiles leaves a quarter bare). Each case
adds **guards**, the guarantees its catalogue entries make, and
**preconditions**, which say the helper really produced the situation (the
window really was ordered out, the window server really did keep it). A
failed guard or invariant is `FAIL`; a failed precondition is `INVALID`, a
harness problem and not a verdict on rift. `--check` adds `CHANGE` for every
difference from the baseline (tree shape, leaf order, a window's flags, a
decision act gained or lost, adoption) and `NOTE` for differences it does not
weigh (event counts, a guard that passes now and failed before). A failure the
baseline build already had is `KNOWN`: the fork's behaviour today, pinned on
purpose (see "Current build"). `--check` exits 1 for a new `FAIL` or
`INVALID`, and with `--strict` for a `KNOWN` or a `CHANGE` too.

## Cases and coverage

| case | entries | transition | guarded |
|---|---|---|---|
| `close` | WL-07, WL-10, TR-03 | `-[NSWindow close]` | gone from rift and the tree, neighbours keep leaves, `WindowServerDestroyed` recorded |
| `appkit-hide` | WL-07, WL-08 | `-[NSWindow orderOut:]`, then `orderFront:` | gone from rift and the tree at once; whether it gets its tile back is recorded, not guarded (see below) |
| `spotify-hide` | WL-05, WL-07, WL-10 | ordered out at the window server only and dropped from the app's AX inventory, with no AX notification (Spotify's Cmd-W as rift saw it); then a layout toggle there and back, `layout balance`, a desktop switch away and back; then shown again | no leaf while hidden through every route, the others stay tiled across the space activation, back as a leaf when shown |
| `axdestroy` | WL-08, WL-14 | AX element destroyed while drawn, then ordered out at the window server | kept while drawn; gone the moment it is not |
| `axclose` | WL-08 | Preview's sequence: destroy, `orderOut:` 235 ms later, window-server window kept | gone at once, not a minute later |
| `axrevive` | WL-08, WL-14 | element destroyed and listed again, then an inventory (asked for by the app closing a fourth window), then ordered out and in at the window server | the destroyed mark cleared: not retired when ordered out, back in its place when ordered in |
| `axrecreate` | WL-08, WL-14 | element destroyed and created again (`AXWindowCreated`) with no inventory between, then ordered out and in | recorded, not guarded: WL-08 promises only the inventory route |
| `wsterm` | WL-14 | the window-server window destroyed under a live NSWindow and AX element (AppKit's `_termWindowIfOwner`), then ordered front again | no leaf for the dead id, no limbo; AppKit does not draw the window again, which is recorded |
| `retitle` | identity | title changed | same leaf, same order, new title |
| `tab-switch` | WL-09, WL-10, TR-03, TR-04 | a never-seen tab brought forward, switch back, switch again | one leaf for the group, the shown tab, in the old tab's place; `native_tab` and `WindowServerAppeared` recorded |
| `tab-small-slot` | WL-09 | six tiles, then a tab brought forward in the smallest slot whose content fits the tile only without a tab bar (bsp only) | as `tab-switch`: AppKit grows the window for the tab bar, and the switch must be recognised anyway |
| `tab-close` | WL-09 | the shown tab closed; a hidden tab added and closed | the next tab takes the leaf; a hidden tab never holds one |
| `tab-moveout` | WL-09 | `moveTabToNewWindow:` | the tab left behind takes the group's leaf back |
| `tab-merge` | WL-09, WL-10 | `mergeAllWindows:`, then one tab moved out | one leaf for the merged group |
| `relaunch` | WL-11 | quit and start again under a new pid | old windows gone, new pid adopted, one toggle acts on its window |
| `relaunch-stalled` | WL-11 | the new process blocks its main thread 3 s after showing its windows, so rift's AX calls to it time out; then it is clicked | adopted once activated; one toggle acts on its window |
| `textedit-relaunch` | WL-11 | TextEdit quit and opened again | same as `relaunch`, on a real app |
| `preview-close` | WL-08 | Preview's own close | gone at once (whether Preview kept its window-server window is recorded) |
| `finder-tabs` | WL-09 | Finder: Cmd-T, Ctrl-Tab twice, Cmd-W | as `tab-switch`, on the app where the bug was found |
| `terminal-tabs` | WL-09 | Terminal: the same | as `tab-switch` |

Every case's first phase also guards **TR-01** (the dump begins with a
`Flight` line) and the **retroactive AX identity** of its first window
(`AXWindow` / `AXStandardWindow`, standard and root, read back out of the
dump). Every case runs in `bsp` and in `stack` (`--modes` narrows it),
except `tab-small-slot`: a stack has no small slot.

**Not covered, and why:**

- **WL-14's superseded element.** A late destroy for an element that was
  replaced cannot be produced with AppKit, which gives one NSWindow one
  accessibility element for its whole life; `axrevive` and `wsterm` are the
  nearest splits between a window's identities that AppKit allows. The
  `remove_stale_windows` sweep for apps that never send window-closed is not
  reproduced either. Two other routes to a split were tried and do nothing on
  macOS 27: `oneShot` windows keep their window-server window when ordered
  out, and `SLSReleaseWindow` from the owning app leaves AppKit's reference
  holding it.
- **WL-10's real-world routes**: a wake, a display change and Calendar's
  popovers. The routes this can drive (an arrange, a layout toggle, a desktop
  switch) are covered; display churn is the display harnesses'.
- **WL-11 on a pre-fix build.** The stalled relaunch is the closest the guest
  comes to Claude's update after a wake, but nobody has run it against a build
  without `3c2144c`, so it is not proven to reproduce the bug.
- **WL-12** (a busy app's failed inventory during a churn), WL-13's command
  error text, and the admission entries WL-01 to WL-06 apart from WL-05's
  space-activation half, which `spotify-hide` exercises.
- `lifeapp hideapp` / `unhideapp` exist for the fullscreen-slots harness and
  are never used here.

## lifeapp

`lifeapp.m` is a single Objective-C file, built in the guest into
`~/rift-harness/bin/lifeapp`. `run.py` builds it at the start of every run when
the binary is missing or was built from a different source (it keeps the
source's SHA-256 in `~/rift-harness/window-lifecycle/lifeapp.sha256`), and
refuses to replace a `lifeapp` it did not build. By hand:

```bash
scp harness/window-lifecycle/lifeapp.m vm@192.168.64.6:rift-harness/window-lifecycle/   # or vm-exec --push
scripts/vm-ssh 'cd ~/rift-harness/window-lifecycle && clang -fobjc-arc -framework Cocoa -o ~/rift-harness/bin/lifeapp lifeapp.m'
```

It is driven over a unix socket, one line in and one line of JSON out per
connection (AppleScript hangs inside the harness's LaunchAgent):

```bash
~/rift-harness/bin/lifeapp --sock /tmp/wl-lifeapp.sock --windows 3 &
python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect("/tmp/wl-lifeapp.sock"); s.sendall(b"state\n"); print(s.recv(65536).decode())'
```

| command | what it does |
|---|---|
| `open N [W H]`, `close NAME` | ordinary windows; a proper close |
| `orderout NAME`, `orderin NAME`, `front NAME` | AppKit's own hide and show; AppKit posts `AXUIElementDestroyed` on the hide |
| `axkill NAME`, `axrevive NAME` | post `AXUIElementDestroyed` and stop listing the window to accessibility while it stays drawn; list it again and post `AXWindowCreated` |
| `axclose NAME [MS] [LINGER]` | Preview's close: `axkill`, order out MS later, really close LINGER seconds later |
| `wsorder NAME out\|in` | order the window at the window server only, behind AppKit's back: no AX notification |
| `axhide NAME`, `axshow NAME` | stop and start listing the window to accessibility, with no notification |
| `wsterm NAME` | destroy the window-server window under a live NSWindow and AX element (AppKit's `_termWindowIfOwner`); on 27.2 AppKit does not make a new one when the window is ordered front again |
| `retitle NAME TITLE` | |
| `tab NAME NEW [select] [MINH]`, `select NAME`, `moveout NAME`, `merge NAME` | `addTabbedWindow:ordered:` (optionally with a minimum content height), a tab brought forward, `moveTabToNewWindow:`, `mergeAllWindows:`; `close` closes a tab |
| `relaunch [STALL_MS] [N]` | a new process under a new pid, which waits for this one to exit, opens N windows, then blocks its main thread STALL_MS |
| `hideapp`, `unhideapp` | `[NSApp hide:]`, exposed for the fullscreen-slots harness |
| `wsinfo ID...`, `wslist PID` | the window server's record of any window, or every window a process owns, on screen or not |
| `state`, `ping`, `quit` | |

### What AppKit does that the helper has to work around

Measured in the guest on macOS 27.2, and the reason the cases look the way
they do:

- **`orderOut:` posts `AXUIElementDestroyed`.** AppKit drops a window it
  orders out from the accessibility tree and says so, and orders it back in
  under a new element (`AXWindowCreated`). To rift an AppKit hide is
  therefore Preview's close (`appkit-hide`). Spotify's window, which rift saw
  ordered out but never destroyed, has to be made by ordering the window at
  the window server behind AppKit's back (`wsorder`) and leaving it out of
  the app's inventory without a notification (`axhide`).
- **An ignored window's children are promoted.** Making a window
  accessibility-ignored put its title bar's close, minimise and zoom buttons
  into the app's window list, where rift's inventory found them. A "dead"
  window therefore reports no children either.
- **`oneShot` does nothing**, and `SLSReleaseWindow` from the owning process
  leaves AppKit's reference holding the window. `wsterm` calls AppKit's own
  teardown instead.
- **`CGWindowListCopyWindowInfo` with `IncludingWindow` answers only for
  windows on screen**, so an ordered-out window read as destroyed until
  `wsinfo` asked the full list.
- **A tab bar can change the window's frame.** Terminal grows its window
  by the tab bar in any slot, and Finder and lifeapp do in a slot too short
  for it. `native_tabs.rs` matches a tab switch by frame within 2 px, so such
  a tab is never recognised (finding 2). It first showed up because another
  harness's six tiles had squeezed the test windows, which is why the
  harness insists on an empty desktop.

## Running it

From the host; it goes through `scripts/vm-exec`, which queues on the guest's
lock (`HX_LOCK_WAIT` defaults to four hours here):

```bash
python3 harness/window-lifecycle/run.py --baseline --only core      # record baseline/<rift version>/
python3 harness/window-lifecycle/run.py --baseline --only tabs
python3 harness/window-lifecycle/run.py --baseline --only apps
python3 harness/window-lifecycle/run.py --check --only core         # compare with the newest baseline
python3 harness/window-lifecycle/run.py --selftest                  # live: proves it fails
python3 harness/window-lifecycle/run.py --selftest --offline        # the same faults on the baseline, no guest
python3 harness/window-lifecycle/run.py --list
python3 harness/window-lifecycle/run.py --cleanup --home 4 --desktops 4,5   # after a run that was cut short
```

Queue one of these at a time: each takes the guest's lock for its whole
length, and the guest refuses a second window-lifecycle run while one is
going (a `flock` in `~/rift-harness/window-lifecycle/run.lock`). The host side
runs a copy of `scripts/vm-exec` taken at its start, because bash reads a
script as it runs it, and an edit to vm-exec while a run waits in the queue
once killed three of them. `--cleanup` stops this harness's own runs and
lifeapp, quits app instances started since the cut-short run began, puts
the listed desktops back in bsp and shows `--home` again; the guest records
those in `~/rift-harness/window-lifecycle/state.json` while a run is going.

which is `HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/window-lifecycle
harness/window-lifecycle/run.py <args>`, plus, for `--baseline`, an rsync of
the guest's `~/rift-harness/window-lifecycle/recordings/<version>/` into
`baseline/<version>/`. `--check` writes its own recording to
`~/rift-harness/window-lifecycle/checks/<timestamp>/` in the guest. `--strict`
makes a `CHANGE` fail the run. `--budget` (540 s) stops one locked run from
starting cases past nine minutes; a group fits inside it.

Every run prints, records in `MANIFEST.json` and in each case, the display
set (every display's visible frame and `dtool list` bounds) and the Dock
(`orientation`, `autohide`, `tilesize`), because other harnesses change both
between runs. `--check` refuses a baseline whose main display's visible frame
differs, and notes any other difference. rift's pid is read before and after
every case: a case during which it changed is a `FAIL` (rift crashed or was
restarted, which is itself the finding), and the run stops there. vm-exec's
"rift is NOT running after this run" makes the host side discard the run and
exit 2 without pulling anything.

**After the merge:** deploy the merged build, `--check` each group, read every
`FAIL` and `CHANGE`, and once each has a reason, `--baseline` the merged build.
The native-tab hand-off is a race on the current build (finding 2 below), so a
`FAIL` in a tab case (`tab-*`, `finder-tabs`, `terminal-tabs`) counts only when
it repeats: run `--check --only <case>` again before calling it a regression.
The same goes for `relaunch-stalled`.

Exit status: 0 clean; 1 a guard or invariant failed (for `--check`, one the
baseline did not already fail; with `--strict`, any failure or change); 2 the
run could not start, rift died, or the guest could not reproduce a case; 3 the
desktop or its layout mode could not be put back.

**Run time** in one locked run: `core` and `tabs` together, 25 case-modes,
about 7 minutes (425 s); `apps`, 12, about 4 minutes; the live selftest about
1.5 minutes. Every case-mode takes 11 to 30 s. A case run alone, `--only
spotify-hide --modes bsp`, takes about 30 s with the lifeapp build check.

## Selftest

`--selftest` in the guest: runs `close` in bsp and requires a pass; puts eight
faults into that live recording and requires each to be reported by the same
code that judges a run (a leaf whose window is not drawn, a drawn window in
neither set, tiles drawn at a sliver of their slots, a wrong leaf expectation, a
`native_tab` act that was not logged, an app missing from `query
applications`, a baseline with another leaf order, tile state and act, and
rift's pid changing during the case); runs `selftest-wrong`, which expects a
closed window to keep its leaf, and requires it to fail against the live
build; and requires a baseline from a visible frame one pixel wider to be
refused. `--selftest --offline` runs the same faults over three committed
recordings (`close/bsp`, `spotify-hide/stack`, `tab-switch/bsp`), 24 in all,
without the guest. It found that a stack hid two of them, so the limbo
check's fullscreen allowance now needs a window that reaches over the menu
bar, and the coverage fault shrinks every tile.

## Current build: what the baseline pins

`rift 0.5.10-plus.9+a51dbac1e50d.dirty` (`main` at `a51dbac`), recorded on
2026-11-22 on the guest's 2147x1137 main display (Dock on the left), each
case on an empty desktop. Everything below is the fork's behaviour today,
pinned on purpose: the merged build, with upstream's `native_tabs.rs` in front
and the fork's heuristic behind it, is judged against it, not against what the
catalogue hoped for. A failure here is `KNOWN` to `--check`.

| case | bsp | stack | what the current build does |
|---|---|---|---|
| `close` | pass | pass | |
| `appkit-hide` | pass | pass | comes back floating (finding 1, recorded as evidence) |
| `spotify-hide` | **FAIL** | **FAIL** | a ghost tile until the next arrange (finding 3) |
| `axdestroy`, `axclose` | pass | pass | |
| `axrevive` | **FAIL** | **FAIL** | WL-08 holds (the inventory clears the mark, not retired); the hidden window is a ghost until the next arrange (finding 3) |
| `axrecreate` | pass | pass | retired anyway, then unmanaged (finding 4, evidence) |
| `wsterm` | pass | pass | dropped at once; AppKit does not draw it again |
| `retitle` | pass | pass | |
| `tab-switch` | pass | pass\* | \*passed 1 run of 3: the hand-off is a race (finding 2) |
| `tab-small-slot` | **FAIL** | - | the new tab floats, the group loses its tile (finding 2) |
| `tab-close`, `tab-moveout`, `tab-merge` | pass | pass | |
| `relaunch`, `textedit-relaunch` | pass | pass | the exited pid stays listed (finding 6, evidence) |
| `relaunch-stalled` | **FAIL**\* | pass | \*failed 1 run of 2: one window never discovered (finding 5) |
| `preview-close` | pass | pass | Preview kept its closed window-server window |
| `finder-tabs` | pass | pass | 2 runs of 2, in a full-size slot; in a short one see finding 2 |
| `terminal-tabs` | **FAIL** | **FAIL** | 2 runs of 2: the new tab floats, the group loses its tile (finding 2) |

### 1. An AppKit window hidden and shown again comes back floating

Reproduce: `run.py --baseline --only appkit-hide`, or by hand in the guest:
start `lifeapp --windows 3`, tile all three, send `orderout w2` and then
`orderin w2`, and read `query windows --space-id <desktop>`.

From the recorder: `-[NSWindow orderOut:]` makes AppKit post
`AXUIElementDestroyed` for the window. rift's app actor drops the element and
sends `WindowInvalidated(w2, AxDestroyedNotification)`, which sets WL-08's
mark. The inventory that follows does not list the window (AppKit lists no
ordered-out window), so the mark stands, and the window server's
`Visibility(false)` retires it (`ax_destroyed_retired`): rift's record of the
window is destroyed, as for Preview's close, and its tile goes at once.
`orderFront:` brings it back under a new element (`AXWindowCreated`), rift
sees a new window under the same window-server id, and the catch-all rule
floats it. The tile is not given back. This is every AppKit app whose close
only hides its window. It keeps to the letter of WL-08, and is at odds with
WL-07's principle that an ordered-out window is retired only when its element
is really gone.

### 2. A native tab whose frame is not the old tab's floats the group

`native_tabs.rs` recognises a tab switch only within 2 px of the leaving tab's
frame (`SAME_FRAME_TOLERANCE`). When the new tab comes out at another frame
there is no `native_tab` act at all: the old tab gets `fullscreen_slot
recorded`, the new one is placed as a stranger and floated by the catch-all
rule, and from then on every switch hands the float on (`native_tab ...
swapped in, true`). The group never gets its tile back. Three ways in:

- **Terminal, any slot** (`terminal-tabs`, both modes): Terminal keeps its
  content size and grows the window for the tab bar. The new tab was 36 px off
  the 1066x559 tile, `[1076, 573, 1066, 595]` against `[1076, 602, 1066, 559]`.
- **A slot too short for the tab bar** (`tab-small-slot`): six lifeapp tiles,
  then a tab in the smallest whose content needs all of the tile under the
  title bar. First seen by accident with Finder in a 476x252 tile, when
  another harness's six tiles crowded the desktop: Finder grew the old tab to
  288 px and the new one to 320. Finder in a full-size slot keeps its frame,
  and `finder-tabs` passes.
- **A race, even when the frames match**: `tab-switch` passed 3 runs of 3
  in bsp and 1 of 3 in a stack. The two stack failures went two ways. In one,
  the old tab was untiled as a ghost (`hidden_tile_untiled`) with no hand-off.
  In the other, it was "held for discovery" and stood as a ghost leaf until
  "hold released", while the new tab floated. A tab `FAIL` after the merge
  counts only when it repeats.

### 3. A hidden window keeps a ghost tile until something arranges

Reproduce: `run.py --baseline --only spotify-hide`. The window is ordered out
at the window server with no accessibility notification and dropped from the
app's inventory: Spotify's Cmd-W as rift saw it. rift gets
`Visibility(false)` and asks the app whether the element is alive; it is, and
nothing else happens. The tile stays in the tree with nothing drawn in it:
the ghost check fails and in bsp only 75% of the screen is under a drawn tile.
WL-10's rule runs at the next arrange, here the layout toggle
(`hidden_tile_untiled`), and from then on the window stays out through the
balance and the desktop switch and takes its place back when shown. WL-10
says no tile is held while the window is not drawn; between the hide and the
next arrange, one is.

### 4. An element destroyed and created again is still retired

Reproduce: `run.py --baseline --only axrecreate`. `axkill` then `axrevive`
posts `AXUIElementDestroyed` and then `AXWindowCreated` for the same window.
rift handles the `WindowCreated` but takes no inventory, and only an
inventory clears WL-08's mark, so the next time the window is not drawn it is
retired (`ax_destroyed_retired`). Ordered in again behind AppKit's back, it is
drawn and unknown to rift: not even floating, so the float toggle cannot
reach it. `axrevive` is the same with the inventory WL-08 promises in
between; see its row.

### 5. A relaunch that stalls can leave a window undiscovered

Reproduce: `run.py --baseline --only relaunch-stalled`, which failed in bsp
in one run of two and passed in stack twice. The new process shows two windows and blocks its main
thread for 3 s. rift adopted it during the stall (`ApplicationLaunched` with
no visible windows), then discovered one window from `WindowCreated` and
never the other: after the stall and a click, `query windows` listed one of
the two, and the float toggle had nothing to act on for the second. That is
WL-11's symptom for one window rather than the whole app, and it is a race.

### 6. An exited app stays in `query applications`

In `relaunch` and `textedit-relaunch` the old pid is still listed for the
rest of the case after it has exited (recorded as evidence). WL-11's Observe
line, `rift query applications | grep <bundle>`, can therefore find a stale
entry for an app that is not running.

### Noise, from a same-build `--check`

Two same-build `--check` runs against the baseline, in the same sitting
(`core,tabs`, then the tab, relaunch and Spotify cases again): every guarded
failure came back the same (`KNOWN`), with these differences. `tab-switch/stack`
failed both times (finding 2). `relaunch-stalled/bsp` passed the second time
(finding 5). `tab-merge/stack` moved its tab back out to the other side of
the leaf it had shared a group with, and logged different `fullscreen_slot`
and `native_tab` acts. Lifecycle event counts differed by one or two. Treat
those as the floor: one run of a tab case, or of `relaunch-stalled`, proves
little.

## False failures in this area

- **Ordered out is not limbo.** A window ordered out with its slot kept is
  listed by `query windows --space-id` with `is_tiled: false` and
  `is_floating: false`, exactly like a window in limbo. Limbo is a window that
  is *drawn* and in neither set; this harness asks the window server.
  `chaos.check_no_limbo` asks only rift, and its verdict is recorded as
  `chaos_limbo`. It reported the hidden tab of `tab-switch/bsp` as limbo, a
  false failure. In a stack its "about as large as a display" allowance
  excused the same window, which would excuse a real one too. And it cannot
  see `spotify-hide`'s ghost at all, because a ghost is tiled.
- **A hidden native tab is a window.** Each tab is its own window-server
  window at the group's frame, ordered out while another is shown. It is a
  ghost only if it holds a leaf.
- **The tab hold.** `native_tabs.rs` keeps a departed tab in its tree for up
  to a second while discovery names its replacement. A reading inside that
  second sees a hidden tab holding a leaf; the tab cases read 1.4 s after.
- **Preview keeps a closed window** in the window server for about a minute.
  The window still existing after a close is Preview, not rift.
- **New windows float.** The developer's catch-all rule floats every new
  window: a relaunched app's, a tab dragged out into a window, one coming back
  under a new window-server id. Floating is the config, not a lost tile.
- **`dtool frames` is on-screen only.** A window on a desktop no display shows
  is not drawn and not dead; only the main display's shown desktop is judged.
- **Other harnesses' windows.** The run moves to an empty desktop of the
  main display when the shown one has anything on it, and shows the original
  again at the end. If none is empty, anything already there is named
  `foreign:<app>`, left out of every verdict and comparison except coverage,
  and the tree comparison is skipped when one is a leaf. Real apps are opened
  as instances of their own (`open -n`), so a TextEdit another harness left
  running is never quit; Finder, which has one instance, only has the window
  this harness opened closed.
- **A restart that clears a ghost proves nothing** (layout.ron persists
  ghosts), which is one reason this harness never restarts rift.
- **The flight recorder is a ring** and its clock counts from rift's start;
  phases are sliced by the wall-clock distance back from the dump, so an act
  logged within a few milliseconds of a phase boundary can land in the
  neighbouring phase.

## Baselines

`baseline/<rift --version>/` holds one JSON file per case and mode, with every
phase's raw observations (so a recording can be judged again offline), its
summary, guards, verdicts, acts and events, and a `MANIFEST.json` with the
main display's visible frame, the display set and the Dock. `--check`
refuses a baseline recorded on a visible frame of another size.
