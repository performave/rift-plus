# space-workspace

Which desktop, and which virtual workspace, things end up on. Harness idea 12
in [docs/regression-catalogue.md](../../docs/regression-catalogue.md#harness-ideas)
("Space and workspace commands").

The upstream v0.8.6 merge rewrites virtual workspaces (`model/virtual_workspace.rs`:
a "global" catalogue shared across displays and on by default, workspaces kept
when a native desktop closes, the duplicate-workspace fixes) and the reactor
that carries out the space commands. The developer runs one workspace per
desktop, so nothing exercises the workspace half today, yet the fork ships it.
This records how the current build answers every space and workspace command
in the VM guest, so that the merged build can be told exactly what it does
differently.

## Running it

From the host, in the checkout. The host side runs `scripts/vm-exec` once,
queued on the VM lock with `HX_LOCK_WAIT` (default 14400 here), and the guest
runs the two groups back to back, each putting the guest back before the next
starts. **Run it in the background or with a long timeout**: the queue can be
an hour deep, and a host-side kill releases the lock under a guest job that
keeps going. A vm-exec that dies while still queueing (it is edited in place
while harnesses wait in it) is queued again; one that may have taken the lock
is not.

```bash
harness/space-workspace/run.py --baseline                 # record baseline/<rift --version>/
harness/space-workspace/run.py --check                    # compare with the newest baseline
harness/space-workspace/run.py --check --group spaces     # one group only
harness/space-workspace/run.py --check --recording F.json # compare a saved recording, no VM
harness/space-workspace/run.py --selftest                 # offline: prove the comparison can fail
harness/space-workspace/run.py --selftest --live          # ... and the live checks, in the VM
```

The same script runs in the guest, which is what the host side calls:

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/space-workspace \
    harness/space-workspace/run.py --baseline                      # or --group spaces
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/space-workspace \
    harness/space-workspace/run.py --check --group workspaces
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/space-workspace \
    harness/space-workspace/run.py --selftest
```

In the guest, `--baseline` prints the recording between
`===SPACE-WORKSPACE-BEGIN===` and `===SPACE-WORKSPACE-END===` and keeps a copy in
`~/rift-harness/space-workspace-state/recordings/`; only the host side writes
`baseline/`. `--check` compares with the newest baseline pushed with the
directory; the host side also keeps the last recording in `.last/` (not
committed).

`--fresh-rift` restarts the guest's rift (the same binary, through
`launchctl kickstart -k gui/<uid>/rift-harness`) before each group, so the
workspace store starts empty. The `workspaces` group needs it from its second
run in one rift process onwards; see `ws.fixture.order` below. It restarts the
one rift the guest shares, so the lead decides when to use it.

Exit status: 0 clean; 1 a guarded behaviour failed, or `--check` found a
regression; 2 could not measure (one display, no scripting addition, a display
set other than the baseline's, a measurement missing); 3 the guest could not be
put back as it was found -- the output names what is left and where the
original config is.

Run time: the `spaces` group takes 95 to 140 s and the `workspaces` group
about 80 s on the guest as it was on 2026-11-22, with ten to thirteen desktops
found (the spaces group switches to every one, and the workspaces group prunes
the workspaces its fixture grew on every one). One locked run of both is well
under the ten-minute limit; the wait for the lock is not, and is most of a
sitting.

## How it proves it can fail

Three ways, because a harness that passes while testing nothing is the failure
`harness/README.md` exists to prevent:

- **Every run proves its own live checks.** Near the end of each group the
  switch, parked-window, frame and config checks are run once more against an
  expectation known to be wrong (the desktop already shown expected to be
  another, a window on screen expected to be parked, a frame expected 50 px to
  the right, a config value rift is not running), into a scratch recording;
  the real recording keeps a `selftest.*.caught` guard per check, which fails
  if the check did not.
- **`--selftest`** (offline, no VM): lays wrong expectations into copies of the
  newest baseline -- a guarded outcome failing, a guard that failed in the
  baseline too, a pinned value changing, a trait changing, a measurement going
  missing, another display size, and an unchanged copy -- and demands that the
  comparison classifies each one as what it is and flags nothing else.
- **`--selftest --live`**: the same live checks aimed wrong on a desktop and a
  window of its own, as a separate short locked run.

## What a recording holds

Every entry is keyed so two builds' runs line up, and is one of:

- **guard** -- a catalogue guarantee checked live, with the expectation worked
  out from the guest's own state at that moment (which display the pointer is
  on, which index the window server gives a desktop, which display has the
  menu bar). It fails the run on the spot, in `--baseline` as much as in
  `--check`.
- **pinned** -- a value the catalogue fixes but that has no live expectation of
  its own: the error text that has to name the way back, a CLI refusal, the
  name a new workspace gets. A change is a regression.
- **trait** -- what the build did: which desktop a destroy landed on, the state
  a window arrives in on another desktop, where a parked window sits, the
  replies, the flight recorder's scripting-addition calls per command. A change
  is for review.

`--check` reports, most severe first: REGRESSION (a guard that passed now
fails, or a pinned value changed), STILL FAILING (a guard that failed in the
baseline too), NOT MEASURED (in the baseline, absent or skipped now), REVIEW
(a trait changed, or something new). It refuses to compare across display sets
(every display's bounds, recorded at the start of each run), and says once, as
a REVIEW, when the Dock or a visible frame differs from the baseline's, since
other harnesses move the Dock between runs.

A run after which vm-exec warns that rift is not running is a failed run: the
host side discards its recording and exits 1, and the guest side's own
`leave-as-found.rift-same-process` guard fails it too.

Desktops are named, never numbered: the ones found are `A1`, `A2`, `B1` by
display and position (A is the display at the origin, then left to right),
and the ones a run makes are named for their part in it (`land`, `made-B`,
`ws-home`). Windows are this run's own, titled `sw-*`.

## Coverage

The `spaces` group runs under the guest's own config (one workspace per
desktop, float by default), except for one overlay that sets `space_target`.

| Catalogue | What is checked |
| --- | --- |
| [SP-07](../../docs/regression-catalogue.md#sp-07) | `space switch-to N` for every N across both displays, counted in the window server's (Mission Control's) order: the right desktop shown on its own display, every other display left alone, rift's `query displays` agreeing with the window server. Again once B has two desktops, so B's indices follow all of A's. `0` refused by the CLI. |
| [SP-13](../../docs/regression-catalogue.md#sp-13) | the reply to each switch, including one already showing and one past the end (nothing moves); the `sa_focus_space` calls the flight recorder logged per command. |
| [SP-08](../../docs/regression-catalogue.md#sp-08) | `space create` and `space destroy` with the pointer on one display and the menu bar on the other, under `space_target = "pointer"` (the default) and `"focus"` (an overlay, reverted at once): which display each acts on. |
| [SP-09](../../docs/regression-catalogue.md#sp-09) | every `space create`: the new desktop sits right after the one its display was showing, and is shown. |
| [SP-06](../../docs/regression-catalogue.md#sp-06) | `space destroy` of a shown desktop: which desktop the display lands on (its first, on this guest, not the neighbour), that the landed-on desktop keeps the tree it had when the run last had it on screen, and that the run's own desktop next to the destroyed one keeps its tree (an order its tree would not produce by itself, as `scripts/destroy-landing-test.py` sets up), its mode and its window-server frames. |
| [SP-10](../../docs/regression-catalogue.md#sp-10) | `space move-window N` for a tiled window (the display stays, the tree left behind keeps its order), with `--follow` (the display goes too), a float moved within its display (it keeps a frame on that display, the 97% rule) and across to the other display's desktop and back; past the end and `0` refused. Absorbs `scripts/space-move-test.py`, which called a command the CLI does not have. |
| [SP-11](../../docs/regression-catalogue.md#sp-11) | `space toggle-activated` and the deprecated `toggle-space-activated`: the desktop leaves and rejoins `active_space_ids`, what `query layout` and `query windows` show meanwhile, the tile key refused with the message naming the way back -- both while the other display's desktop is still managed (the developer's two-display case) and once no shown desktop is -- the deprecation notice, one INFO line per toggle. |
| [SP-14](../../docs/regression-catalogue.md#sp-14) | `workspace destroy` hands the windows to the left-hand neighbour (the right-hand one for the first), activates it, forgets the destroyed one for `workspace last`, never destroys a desktop's last workspace, and leaves a layout that still saves. |
| Commands inventory | `space switch <dir>` (right, left, the ends, up); `space restore-departure` on a desktop no departure recorded; `query layout --space-id` for shown and hidden desktops; every `workspace` subcommand: `switch`, `next`/`prev` with and without `skip_empty`, `last` there and back, `move-window` with and without `--follow` and by window id, `create`, `destroy`, `toggle-layout` (in the list, outside it, one mode), `set-layout` for the active workspace and `--workspace-id`, an unknown mode. |
| Config keys | `space_target` (both values); `[virtual_workspaces]` `default_workspace_count`, `workspace_names`, `workspace_rules` (a mode by workspace name), `auto_assign_windows` with app rules naming a workspace by index and by name, `preserve_focus_per_workspace` (both), `workspace_auto_back_and_forth` (both), `prevent_wrapping` (both). |
| Desktop moves | `scripts/desktop-move-test.py`'s moves, through the addition's `SPACE_MOVE` (what a Mission Control drag ends in), with rift running: an empty desktop of this run's moved behind the first of its display, onto the other display ([SP-04](../../docs/regression-catalogue.md#sp-04): not a replacement) and home again. After each, rift's `query displays` follows the window server and `space switch-to` counts the new order; where the desktop is two seconds after the move is recorded, in case something puts it back. |
| Hidden workspaces | an inactive workspace's windows parked off screen in the window server's frames (`dtool frames`), no more than a 3 px sliver on any display, and back on return exactly where they were, a float included; a window an app rule files to an inactive workspace parked, how many samples showed it on screen while rift filed it, and that it is tiled, as its rule says, once its workspace is shown (rift logs "No active layout for workspace ... not added to tree" when it is filed to a workspace never laid out). |

The `workspaces` group makes a desktop of its own (`ws-home`), lays
[fixtures/workspaces.toml](fixtures/workspaces.toml) over the guest's config
(four workspaces named `1`, `sw-two`, `sw-three`, `sw-four`, a stack rule for
`sw-three`, app rules for this run's windows), and later
[fixtures/workspaces-variant.toml](fixtures/workspaces-variant.toml), which
flips every navigation setting at once. It also records what the reload did
to every other desktop: raising `default_workspace_count` grows every desktop
rift knows, which the merge's global catalogue will change outright.

## What the current build fails

The baseline in `baseline/0.5.10-plus.9+a51dbac1e50d.dirty/` holds the
`workspaces` run of 05:46 and the `spaces` run of 05:48 (host time,
2026-11-22), each its own locked run. Later workspaces runs found the reload
reordering described below, which broke the harness's assumption that index 0
is the desktop's own workspace. The group now goes by the order it finds and
judges the name rule by name. What those runs added is not in the baseline
yet:
- the `ws.fixture.order` and `ws.fixture.active-kept-its-place` guards;
- the four `ws.rules.*.tiled-when-shown` / `.on-screen-when-shown` guards;
- the 5 s settle after a reload;
- the check that ws-home is still the command desktop before every workspace
  command.

On the pre-merge build they cannot be recorded cleanly (the reorder below
cascades even after a restart), so `--check` lists them as new until a
baseline is recorded on a build where the reorder no longer happens.

These guards fail on the current build; those marked as not yet in the
baseline were seen in later runs. `--check` reports a guard that failed in the
baseline as STILL FAILING, not as a regression. Each is a finding about the
current build, not the harness.

- **`toggle-activated.land-off.tile-key-refused`** (SP-11). With the other
  display's desktop still managed, the tile key on a deactivated desktop
  answers "Command executed successfully" and floats the window, which stays
  unmanaged. The refusal `b318ba9` added is given only when no shown desktop is
  managed -- never the case on the developer's two displays.
- **`desktop-move.within-A.rift-agrees`** (SP-07). After a desktop is moved
  within its display, rift's `query displays` keeps the old `space_ids` order
  for more than ten seconds (until something else refreshes it), while
  `space switch-to` already counts the new one. A script taking indices from
  `space_ids`, as the catalogue's SP-07 Observe line says to, switches to the
  wrong desktop. The move brings none of the notifications rift refreshes on,
  so nothing tells it. The merged build reads the order from the window
  server when asked, and `--check` against this baseline lists the guard as
  passing now.
- **`ws.switch.to-0.restored.sw-float`, `ws.move.float-kept-its-frame.sw-float`**.
  A floating window parked with its workspace stays parked when the workspace
  comes back: still at the corner, one pixel on screen. The tiled windows
  beside it come back exactly.
- **`ws.fixture.order`, `ws.fixture.active-kept-its-place`** (not yet in the
  baseline). A config reload re-sorts every desktop's workspaces by their
  slotmap keys (`update_settings`, `workspaces.sort_unstable()`). Once rift
  has destroyed workspaces, a reload's new workspaces take reused keys
  (`VirtualWorkspaceId(49v7)`: slot 49, seventh use). Such a key can sort
  first, so the config's names land on other indices (seen:
  `1, sw-four, sw-three, sw-two`) and the desktop's own active workspace moves
  off index 0 (seen at index 2). Those workspaces also come up with no layout
  ("No active layout for workspace ... not added to tree"). A window opened on
  one joins no tree and is parked for good at the next switch. The group's own
  prune destroys about fifty workspaces, so this looked deterministic: the
  first workspaces run in a rift process was clean and the second cascaded.
  A restart does not cure it, though. The 09:41 run (host time) restarted
  rift with `--fresh-rift` first and the reload still put the order at
  `sw-four, sw-three, sw-two, 1`, with 21 guards failing in the cascade; the
  restart restores the workspace store from `layout.ron`, keys and all. So on
  a guest that has been through earlier runs this group cannot record a clean
  baseline on the pre-merge build, and the 05:46 recording stays the
  baseline. `--fresh-rift` is kept: on the merged build, whose workspace
  store is upstream's, it gives each run the same start.
- **`ws.rules.*.tiled-when-shown`, `.on-screen-when-shown`** (not yet in the
  baseline). A window an app
  rule files onto a workspace that has never been laid out joins no tree (rift
  logs "No active layout for workspace ... not added to tree"). It stays
  parked even after that workspace is shown, though its rule says
  `floating = false`. Filed onto a workspace that had been laid out, it tiles.
- **`ws.destroy.window-on-screen`** (SP-14). `workspace destroy` hands the
  window to the left-hand neighbour and activates it, as guaranteed, but the
  window stays parked off screen, already resized to its new slot.
- **Dock crashes** (not a guard of this harness; the scripting-addition
  harness's area). In all three spaces runs, Dock crashed at the same point:
  the first desktop create or destroy after the `space_target = "focus"` block
  (a create and a destroy on display A under that overlay, then the overlay
  reverted). SIGSEGV reading 0x38 in Dock's `addSpace` (first run) and
  `removeSpace` (second and third), called from the addition's blocks. The
  reports are `Dock-2026-11-22-063311.ips`, `-084933.ips`, `-120603.ips` and
  `-120706.ips` in the guest's `~/Library/Logs/DiagnosticReports/`. A 5 s
  settle after the reload did not stop it, so it is the sequence, not the
  reload's timing. rift's supervisor reloads the addition each time. The
  command lost is `destroy.pointer-on-B.target` (in the first run,
  `create.for-moves.*`). Each recording counts the crash reports written
  during it (`dock.crash-reports-during-run`). The cleanup asks again once the
  addition is back, and goes by the pointer alone once the run has seen a
  space command follow the pointer. Without that, the third run left its
  desktop on the second display, and it had to be destroyed by hand.

Recorded as traits, for the merge to be compared on: `space switch-to` past
the last desktop answers success while `space move-window` past it fails with
"there is no macOS space N"; a destroyed shown desktop lands its display on
the display's first desktop, not a neighbour; on a deactivated desktop `query
layout` still shows its tree (the memory note says empty) and its windows as
tiled with no slot; `query layout` answers nothing for a workspace that has
never been laid out.

## Deliberately not covered

- **SP-01 to SP-05, SP-15**: remaps across display churn and sleep. The
  display-churn battery and the unit tests own them; nothing here changes the
  display set.
- **SP-12**: the synthetic Dock swipe. The guest has no trackpad; `space switch`
  past an end posts the swipe and is recorded only for what it does to the
  shown desktop.
- **Lock and standby** (the `standby-lock` harness) and **the scripting
  addition's internals** (the `scripting-addition` harness), including
  `scripts/desktop-move-test.py`'s check that Dock's own order (what ⌃←/⌃→
  walks) follows a desktop move. That script stops rift and attaches a third
  display; its moves are absorbed here with rift running and judged through
  rift, and the Dock half is left to that harness.
- **Focus and pointer outcomes** (the `focus-warps` harness): which window has
  focus after a switch or a `--follow` is not recorded, except where it is the
  feature under test, `preserve_focus_per_workspace`.
- **`space restore-departure` with a departure recorded**: that needs a display
  to leave, which is the display-churn battery's.
- **`move_workspace_to_display`**: no CLI subcommand reaches it.
- **Deactivation following a desktop across space-id churn** (part of SP-11).

## How it leaves the guest

Everything is undone after the verdicts, never between them, and then proved,
as `leave-as-found.*` guards; a failure among them exits 3 with a banner.

- **Config**: the original bytes are copied to
  `~/rift-harness/space-workspace-state/config.toml.original` with a journal of
  every composition written over them, before the first write. The restore
  writes the original back in place and waits until `config get` is again what
  rift ran at the start. A run that dies half way leaves the journal; the next
  run restores from it first, but only when the file on disk is one this
  harness wrote.
- **Windows**: the test app is `swwin` (`swwin.m`, compiled in the guest into
  the state directory, never into `~/rift-harness/bin`): one process per
  window, nothing to restore, nothing to save, quitting through
  `-[NSApplication terminate:]` so rift is told the app went. The run checks
  that rift no longer lists it.
- **Desktops**: only desktops this run made are destroyed, one at a time, each
  shown on its display with the pointer and the menu bar both there, so that
  `space_target` cannot matter. A destroy whose target is the thing under test
  is only ever sent while every desktop on screen is this run's own, so a build
  that aims it wrong still destroys nothing of anyone else's. Then each display
  is put back on the desktop it showed, the pointer where it was, and the
  desktop lists are compared with the start.
- **Workspaces**: the fixture grows every desktop to four workspaces, and
  restoring the config does not shrink them. The run destroys each one it grew,
  only while empty and only after checking the desktop is the one rift's
  workspace commands act on, until every desktop has exactly the workspace ids
  it was found with, the same one active. The group refuses to start if any
  desktop has more than one workspace, because the fixture's names would
  rename someone else's for good.
- **rift**: never restarted; the run fails if its pid changed, and if the layout
  no longer validates for saving (`save-layout` to a scratch file, the same
  validation autosave runs).

## False failures in this area

- **`query windows --space-id` answers for that desktop's active workspace
  only.** A window parked on another workspace is in no `query windows` answer
  at all; read `query workspaces --space-id`, which lists every workspace's
  windows. `chaos.window_map` would call such a window lost.
- **The workspace commands act on the menu bar's display**, not the pointer's
  and not the one `space switch-to` last touched. A run that does not put the
  menu bar on the display it means sends `workspace switch` to the other
  display's desktop. This harness checks rift's `is_active_context` before
  each group of workspace commands.
- **`mouse_follows_focus` moves the pointer after every focus**, so the pointer
  has to be placed after the focus and its warp, or `space_target = "pointer"`
  acts on the window's display.
- **The tile key on a deactivated desktop is refused only when no shown
  desktop is managed** (`visible_spaces` empty in `handle_command_layout`).
  With the other display's desktop still managed it reaches the layout engine
  and toggles the window; this harness fails that, as SP-11 states no
  exception, and checks the refusal itself with both displays handed back.
- **Re-activating a desktop leaves its tiled windows tiled** on this build;
  memory `disabled-space-looks-like-app-wont-tile` says they come back
  floating. A window that comes back floating here is the one the tile key
  reached while the desktop was deactivated.
- **`query displays` keeps a desktop order a reorder has overtaken.** After a
  desktop moves within its display (Mission Control, or the addition's
  SPACE_MOVE), rift's `space_ids` keep the old order until something else
  refreshes them, while `space switch-to` counts the window server's live order.
  Take indices from `dtool spaces` (as this harness does), not `space_ids`.
- **A `space create` straight after a `space destroy` can crash Dock**
  (SIGSEGV in the addition's `__do_space_create_block_invoke`): the desktop is
  made but never moved into place, and rift's supervisor reloads the addition.
  The harness leaves Dock 2.5 s after every destroy.
- **`space create` acts on the display under the pointer** (SP-08), not the one
  owning the menu bar as `docs/vm-harness.md` says.
- **`space switch-to N` is a global index** across every display (SP-07).
- **A raised `default_workspace_count` stays raised** in rift after the config
  goes back: `update_settings` only ever grows a desktop's workspaces.
- **Mid-arrange frames.** Frames are read once they have held still for 0.8 s;
  a single read straight after a command catches the layout landing.
- **macOS 27 may reap an empty desktop** seconds after a display change. Nothing
  here changes the display set, but a desktop that vanished on its own shows
  as a `destroy` target of nothing; the cleanup counts it as gone.
- **Other harnesses leave desktops behind** (this guest has had nine on its
  built-in display). Recordings name every found desktop just "found" and a
  run of them as one, and every display is put on its first desktop before the
  run starts, so the keys and most values do not move with the count; the meta
  records the topology found, and `--check` says once when it differs.

## Files

- `run.py` -- the harness, host side and guest side.
- `swwin.m` -- the test-window app.
- `fixtures/workspaces.toml`, `fixtures/workspaces-variant.toml`,
  `fixtures/space-target-focus.toml` -- overlays laid over the guest's own
  config, one `key = value` per line (the guest's Python 3.9 has no TOML
  reader; `run.py` reads just this much).
- `baseline/<rift --version>/` -- `spaces.json`, `workspaces.json`, `meta.json`.
