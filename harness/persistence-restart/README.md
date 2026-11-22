# persistence-restart

How rift saves its layout, and what each way of restarting it brings back.
Harness idea 14 of [docs/regression-catalogue.md](../../docs/regression-catalogue.md)
("Persistence and restart"). It builds layout states in the VM guest,
restarts rift under them, and records what comes back -- through `rift
query` for intent, `dtool frames` for geometry, `/tmp/rift.err` and the
flight recorder for the restore's own decisions -- so that after the upstream
v0.8.6 merge (`79c1b7b` "fix: layout persistence subsystem", a reworked layout
engine, a deleted `reconcile.rs`) a check can say exactly what changed. It
also records the on-disk format of `layout.ron` as a structural description,
and commits the files this build wrote as fixtures, so the post-merge check
answers "does yesterday's `layout.ron` still load" from real files.

Black box: it drives rift through `rift-cli` and the window server, and reads
`layout.ron` with its own RON parser. It never calls into
`src/layout_engine/engine/persistence/`.

## What the baseline build does (a51dbac, 2026-11-22)

Recorded on `rift 0.5.10-plus.9+a51dbac1e50d.dirty` in the guest (displays
2147x1168 main, 1920x1080 vdisp monitor at x=-1920, Dock on the left at
tilesize 36), `on_start = true`, `max_age_secs = 120`, `autosave_secs = 60`.
`baseline/<v>/results.json` has every verdict; `run.py --table baseline/<v>`
prints the restart cells as a table.

**Restarts, young file (80 s old at the start):**

- SIGTERM, `save-and-exit` + bootstrap and `launchctl kickstart -k` all save
  on the way out and bring back everything: both desktops' trees, their
  modes, the split ratios as they were at the stop (`latest`), the stack's
  selected member, the float. Window-server frames match (6 px tolerance).
  `kickstart -k` is a graceful stop: the file is rewritten at the kick, which
  only rift's SIGTERM/SIGINT handler does.
- `kill -9` saves nothing (the file is the last heartbeat's, byte for byte),
  and what comes back is that heartbeat's state: the skew the marker change
  balanced away is back.

**Restarts, old file (180 s, past `max_age_secs`):** SIGTERM, `save-and-exit`
and `kill -9` log `Saved layout is older than the restore window; keeping the
desktops' layouts and dropping the saved window positions` and keep both
desktops' modes (bsp, and stack on screen 2), with every window released --
all eight float, under the catch-all rule. `kickstart -k` cannot start from
an old file: its own save at the kick makes the file young again, and it
restores everything. `rift --restore` on an old file ignores the age, as PE-01 says, and restores everything.

**Layout modes (SIGTERM, young):** bsp, traditional, stack and master_stack
come back with tree, ratios and selection. A stack inside a traditional tree
(`horizontal(1,vertical_stack(3,2),4)`) comes back. The floating mode, set on
a second workspace through a runtime workspace rule, comes back floating with
its two windows. Scrolling comes back as it was, but on this build it is
measured on a spilled state: tiling two windows in scrolling on screen 1 put
the first column at negative x, macOS handed it to the monitor on the left,
and rift tiled it there. A mode toggle's parked tree does not survive a
restart: bsp skewed, toggled to stack, restarted, toggled back gives a fresh
balanced bsp tree in another order (`parked_layouts` is runtime state).

**Older schemas:** a schema-2 file and a schema-0 file with legacy
`(kind:"bsp",..)` tags both load (the log reports `schema_version=2` / `0`)
and restore everything; a schema-2 file past the restore window keeps the
modes and releases the windows. The remembered float position survives the
schema-2 key migration (PE-08). `rift --validate` accepts schemas 0, 0 with
legacy tags, 1, 2 and 3 and the renamed-space file, and refuses: a future
schema (`layout schema version 4 is newer than supported version 3`), the
orphan (`invalid workspace layouts: layout state references missing
workspace`), truncation, an empty file and non-RON (`Expected opening {`), and
a missing file (exit 1 each).

**Autosave:** a heartbeat every 60.0-60.1 s, no `Could not autosave` in any
phase. In the first `files` run six desktops rift listed but had never shown
were left out of the file while the heartbeat went on succeeding (PE-02); by
the last one every listed desktop had been shown at some point. The file
also carries desktops that no longer exist (eight in the last one): loaded at
a start, never shown again, they are never pruned, so `layout.ron`
accumulates the layouts of dead desktops.

**`load-layout`:** from a path (`--scope workspace` and `--scope space`) and
from `--master` (both scopes) each puts back the state it was given, every
window matched (`Persisted layout restore completed ... windows_unmatched=0`).
A missing path is refused by the CLI. A file saved on screen 1's desktop
loaded onto screen 2's (`--scope workspace`, the portable-file case): matched
0, screen 2's mode became bsp, and in two runs of three window 8 left screen 2
for a slot in screen 1's tree, on the other display. A `save-layout` to a path that cannot
be written answers `Command executed successfully`; the failure is only a
WARN (`reactor workflow failed, error=Read-only file system`) in err.log.
`save-and-exit`'s client never returns (rift exits without answering; the
harness bounds the call).

**Special states:**

- *Per-size trees* (`dtool setmode` 2147 -> 1920 -> 2147 on the main display,
  restored after): the file keeps a configuration per size, and a restart
  keeps each size exactly as it was before it. Within one session, though,
  going back to 2147 brought the ratios set at 1920: in bsp one tree moves
  between sizes (one leaf per window, `e70fd76`), so LE-03's "each size keeps
  its own ratios" did not hold for bsp live. Characterised, not judged here:
  it is a layout-ops question.
- *A desktop nobody shows*: its stack mode survives two restarts in a row in
  which it is never shown, and the saves between them keep it. The baseline's
  desktop held no window (see gaps).
- *The ghost in the file*: TextEdit relaunched while rift was down with
  documents 1-3 but not 4 (`open -F`). 1-3 are recognised by title and go
  back into their slots in order (`horizontal(1,vertical(2,3))`); 4's slot is
  dropped once TextEdit's discovery completes (`Ignored unmatched persisted
  windows after application discovery`), with no empty slot (PE-07).
- *Orphan workspace*: the file is refused at start (`Could not restore master
  file ... layout state references missing workspace`), rift starts fresh,
  and the next heartbeat writes a good file with no `Could not autosave`
  (PE-03).
- *A desktop under another id* (the composite with screen 1's desktop
  renamed): remapped onto the live desktop by display uuid at start, trees
  intact, and the next save lists the live id and not the old one.
- *Yesterday's file*: a start from `fixtures/state-composite.ron` with the
  same documents open and every window untiled brings both desktops back as
  the fixture has them (by title; the pids are another session's).


**The departed display's archive** (a monitor of the harness's own, 1600x900):

- Control, rift running throughout: the monitor's tree (bsp, skewed) comes
  back on the replug exactly, the record's passes run (`pass_done` Away and
  Back), and no desktop is left behind.
- With rift restarted while the monitor is away: the file keeps the departed
  desktop's workspace (traditional, both windows) -- macOS parks that desktop
  on the main display meanwhile -- but after the restart rift lists neither
  window, and on the replug the monitor gets a fresh desktop where its windows
  are tiled into a new, balanced bsp tree. The mode and the ratios are lost,
  the old desktop stays on the main display, empty and still in traditional
  mode, and the arrival repair does not run (`record_arrival: skipped, more
  than one display was already here`; DC-32 is scoped to one display).
  `DisplayArchive` is memory-only, so this is the expected loss, now
  measured: the archive does not survive a restart.



## Running it

Everything that touches the guest goes through `scripts/vm-exec` and its lock
(`HX_LOCK_WAIT=14400` by default, so a run queues behind the other harnesses).
On the host:

```bash
harness/persistence-restart/run.py --baseline        # all phases -> baseline/<rift --version>/
harness/persistence-restart/run.py --check           # all phases again, compared with the newest baseline
harness/persistence-restart/run.py --check --phases validate        # only: do the committed fixtures still load
harness/persistence-restart/run.py --check --phases matrix-young,special-c
harness/persistence-restart/run.py --selftest        # no VM: injected faults must all be reported
harness/persistence-restart/run.py --compare DIR     # judge and compare an already pulled recording
harness/persistence-restart/run.py --summarize DIR   # re-judge a recording in place
harness/persistence-restart/run.py --make-fixtures baseline/<v>   # refresh fixtures/ from a recording
```

One phase by hand, the way the lead asked every mutation to be run:

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/persistence-restart \
    harness/persistence-restart/run.py --guest matrix-young --tag mytag
```

The guest writes to `~/rift-harness/hx-out/persistence-restart/<tag>/<phase>/`
(outside the pushed directory, which `vm-exec`'s rsync prunes); the host
commands pull it back with rsync. `--guest` refuses to run anywhere but the
guest (user `vm`, with `~/rift-harness/bin/rift`): on the host those functions
would kill and restart the rift managing the developer's windows.

Run the host commands in the background or with a long timeout. Killing
`vm-exec` host-side while its guest job runs releases the lock under a live
job.

`--baseline` exits 1 when a guarantee from the catalogue is not met by the
build it recorded (the table in `expectations()`), and writes the baseline
either way; `--check` exits 1 on any regression, 0 when there are only changes
to review, 2 when it could not measure (no baseline, different display sets).

### Phases and run time

The phases share locked runs in groups that stay under ten minutes of guest
time (`RUN_GROUPS`: `files,matrix-young`, `matrix-old,special-b`,
`modes,archive`, `special-a,special-c`, `validate`). `--phases a,b+c` runs a
and b in one locked run, then c in another; each phase still keeps its own
recording.

| phase | what | locked time |
|---|---|---|
| `files` | `save-layout`/`load-layout` both scopes and `--master`; `rift --validate` on every derived and committed fixture; each mode's file; the autosave heartbeats; never-shown desktops | 2.5-3 min |
| `matrix-young` | the composite state, restarted by SIGTERM, `save-and-exit` + bootstrap, `launchctl kickstart -k` and `kill -9`, file young | 3 min |
| `matrix-old` | the same four, file older than `max_age_secs` | 3.5 min |
| `modes` | bsp, traditional, stack, master_stack, scrolling, a toggle's parked tree, a stack inside a traditional tree, the floating mode | 4 min |
| `special-a` | per-size trees (`dtool setmode`), a desktop nobody shows across two restarts, TextEdit relaunched with a window gone | 2-2.5 min |
| `special-b` | starts from schema 2 and from schema 0 with legacy tags (young), schema 2 old | 1.5 min |
| `special-c` | a file with an orphan workspace, a file whose desktop has another id, yesterday's file (the committed fixture), `rift --restore` on an old file | 3 min |
| `archive` | a monitor of the harness's own, tiled in traditional with a skew, taken away and back twice: rift running throughout (control), then rift restarted while it is away | 1.5 min |
| `validate` | `rift --validate` on every committed fixture; nothing moves | 15 s |
| `cleanup` | only the cleanup every phase ends with, for a guest a run left untidy | <1 min |
| `probe` | the first look the phases were written against; not part of a run | ~1 min |

Measured on the baseline: a full `--baseline` or `--check` is about 25
minutes of guest time in five locked runs (the longest group, `modes,archive`,
under 6 minutes), plus the queue -- with twenty harnesses waiting on the one
guest the queue was the larger part by far (the baseline needed a reserved
slot; see `/tmp/rift-vm-exec.reserve` in `scripts/vm-exec`).

### A run that is not to be trusted

Every phase records, at its start and end, the display set (`dtool list`),
each display's visible frame and desktop count as rift reports them, and the
Dock's orientation, size and autohide (`defaults read com.apple.dock`): other
harnesses legitimately change both. `--check` refuses to compare a different
display set (exit 2) and reports a different Dock or visible frame as
context; every frame verdict here is taken within one cell, before and after
its own restart, so it still compares.

A run is failed, and neither becomes a baseline nor is compared, when
`vm-exec` reports `rift is NOT running after this run` (or found it dead
before the run), when rift panicked during a phase (err.log), or when a
phase crashed. `--baseline` then leaves the recording in
`baseline/incoming-<tag>/` and exits 2; re-run the phases named with the same
`--tag`.

## The states and the restarts

**The composite** (most cells): screen 1 (the VZ display, main) holds
TextEdit documents `prs-1..4` tiled in bsp, nested
(`horizontal(1,vertical(2,horizontal(3,4)))`), with two skewed splits, and
`prs-5` floating where TextEdit put it; screen 2 (the guest's vdisp monitor
at x=-1864) holds `prs-6..8` in stack mode with 7 selected. After the save a
cell is about, it makes a **marker change** -- `layout balance` on screen 1,
8 selected on screen 2, focus left on the float -- so what comes back says
which save carried:
`latest` (the save at the stop), `earlier` (the last autosave), `kept`
(indistinguishable), `other`.

**Restart kinds:** `sigterm` (`kill -TERM`, then `launchctl kickstart`),
`sigkill` (`kill -9` straight after an autosave heartbeat, then the marker),
`kickstart` (`launchctl kickstart -k gui/$UID/rift-harness`, what the Homebrew
service does), `save_and_exit` (`rift-cli execute save-and-exit`, then
bootout + bootstrap as `chaos.restart_rift` does, without deleting the file).
**Ages:** the file's mtime is set with `touch -t` while rift is down, to
`max_age_secs - 40` (young) or `max_age_secs + 60` (old), read from the
guest's config (120 there). `kickstart -k` restarts in one step, so its age is
set before the kick.

Windows are named by document (`prs-<n>.txt`): titles survive an app relaunch
(the restore's fallback matcher keys on bundle id + title), and they keep the
harness's windows apart from anything another harness left.

## Fixtures and schema versions

`fixtures/` holds one `layout.ron` per schema and per state, as recorded by
the baseline build (pids, window and desktop ids as they were; the matcher
finds the windows again by title):

| fixture | what | loads today |
|---|---|---|
| `schema-3.ron` | the composite as the current build writes it | yes |
| `schema-2.ron` | the same, `workspace_layouts` keyed `((space),(idx,version))` (f2a2e56, 2026-07-23 .. 936ec54, 2026-09-10) | yes, migrated |
| `schema-1.ron` | schema 2 without `space_display_map`/`display_last_space` (3866b7e, 2026-07-22) | yes |
| `schema-0.ron` | no `schema_version` field at all (pre-3866b7e) | yes |
| `schema-0-legacy-tags.ron` | schema 0 with layout systems tagged `(kind:"bsp",..)` | yes, migrated |
| `schema-4-future.ron` | a version this build does not know | refused |
| `orphan-layout.ron` | a layout entry for a workspace the store lacks (PE-03's dangling id) | refused |
| `renamed-space.ron` | the composite with screen 1's desktop under another id | yes (remapped at start) |
| `truncated.ron`, `empty.ron`, `not-ron.ron` | damage | refused |
| `state-*.ron` | the files each state left: composite, each mode, per-size, never-shown, ghost, archive-away, floating, traditional-stack | yes |

The fixtures `schema-0..2` are derived from `schema-3` by `to_schema()`,
which inverts the loader's two migrations (`migrate_workspace_layout_keys`,
`migrate_legacy_layout_system_tags`) and drops the fields each older schema
did not have. Upstream v0.8.6 is at schema 5 and numbers its versions
independently: its schema 3 means "no `workspace_layouts` at all" and 4 drops
the space from `floating_positions` keys, so the fork's schema 3 and
upstream's schema 3 are different files under the same number.

Read from upstream's source, not run: v0.8.6's loader takes
`workspace_layouts` only in its legacy form, keyed `((space),(idx,version))`,
and refuses one in a schema-3-or-later file ("legacy layout state in schema
3"). The fork's schema-3 files key it by workspace alone. Unless the merge
carries a migration for the fork's schema 3, every `schema-3` and `state-*`
fixture here fails `rift --validate` after the merge, and at the first start
rift logs `Could not restore master file` and starts fresh: `--check
--phases validate` reports each as a regression, naming the error.

`state-composite.expect.json` is what a restore of `state-composite.ron` must
bring back; the `yesterday` cell starts rift from that file, with the same
documents open and every window untiled, and judges the result against it.

## The format description

`baseline/<v>/format.txt` lists every path through the files this build
wrote, with the kinds of value seen there, ids and frames abstracted to their
types: `$.virtual_workspace_manager.workspaces[].value<Some>.0.layout_system<bsp>.0.kind[]  :  struct(value,version)`.
Field names, variant names and container shapes are kept -- they are what a
loader depends on. `format.json` has the same as data, per file and as a
union. The baseline's holds 619 paths over 124 files in 23 distinct shapes,
all six layout systems among them. `--check` compares only files both runs
wrote under the same name, diffs their union, and names the paths that went,
came, or changed kind, collapsed to the shallowest path of each moved
subtree, plus how many files changed shape.

## Coverage

| catalogue | cells | what is asserted |
|---|---|---|
| PE-01 | `sigterm-young`, `save_and_exit-young`, `kickstart-young`, `sigkill-young`, `kickstart-old`, `restore-flag-old`, `mode-*`, `traditional-stack`, `yesterday`; `files` (heartbeats) | a young file restores every tree, mode, split ratio, stack selection and float; a graceful stop saves the latest state, `kill -9` falls back on the last autosave; the heartbeat runs every `autosave_secs`; `rift --restore` ignores the age |
| PE-02 | `files` (never-shown), `never-shown` | a desktop with no layout state is left out of the file and the save still succeeds; a desktop nobody shows keeps its saved layout across two restarts |
| PE-03 | `orphan-layout`, `renamed-space`; every phase's err.log | a file with a dangling workspace is refused and the next autosave writes a good one; a start that remaps a desktop (deleting the fresh workspace) leaves autosave working |
| PE-04 | every phase's err.log (`Could not autosave`) | watched only: no cell makes rift destroy a stand-in desktop (see gaps) |
| PE-05 | `sigterm-old`, `sigkill-old`, `save_and_exit-old`, `restart-schema-2-old` | past `max_age_secs` the desktops and their modes come back, every window is let go |
| PE-06 | `files` load `path-cross` | characterised: a restore none of whose windows match |
| PE-07 | `ghost-relaunch` | a saved window no app reports is dropped once TextEdit's discovery completes; no empty slot; the others matched by title across the relaunch |
| PE-08, SP-01 | `restart-schema-2`, `restart-schema-legacy-tags`, `restart-schema-2-old`; `validate` (schemas 0, 1, 2) | older files load and restore fully; the remembered float stays in `floating_positions` |
| DC-18, DC-32 | `archive` | characterised: what a departed monitor's desktop keeps across a restart of rift while it is away, and what the replug brings back |
| LE-03 (per-size trees) | `per-size` | a restart keeps each screen size's tree as it was before it; LE-03's own in-session claim is characterised |
| IC (`save-layout`, `load-layout`, `--validate`) | `files` | both `CliRestoreScope` values, `--master`, a path that cannot be written, a missing file; what "Master file is valid" says |

"Characterised" means recorded and compared across builds, reported as a
change to review when it moves, but not judged against a guarantee.

### What "Master file is valid" means

`rift --validate` (src/bin/rift.rs) loads `~/.rift/layout.ron` with
`LayoutEngine::load` and prints `Master file is valid: <path>` (exit 0) or
`Could not load master file at <path>: <error>` (exit 1). The load parses the
file (retrying through the two migrations), refuses a schema newer than the
build's (3), and runs the loader's structural checks: workspace topology
(every indexed workspace exists, belongs to its space, has an active
workspace), every initialized desktop's workspaces have layout state with a
configuration for their active size, floating positions name real
workspaces, persisted sizes are finite and non-negative. It does not apply
`max_age_secs`, look at the desktops or windows that exist now, or say
whether a start would match anything: a file can be valid and restore
nothing. It runs after the Accessibility check and the separate-Spaces check,
so a binary without Accessibility never gets to the file -- which is why the
harness runs it as a launchd job of its own (the path-keyed TCC grant applies
to it there) with `HOME` pointed at a scratch directory holding the file.

## Exclusions

- Display churn as such (`display-churn`) and layout operations
  (`layout-ops`): this harness only changes what a state needs.
- Sleep and wake (SP-03), the lock screen, a reboot: the guest is never put
  to sleep or rebooted.
- Configs with more than one workspace per desktop, except the floating-mode
  cell's temporary second workspace.
- A forgotten stand-in desktop (PE-04): making rift create and then destroy a
  stand-in needs a churn of the main display (`become-main`, `clamshell`),
  which belongs to `display-churn`. Every phase watches err.log for
  `Could not autosave` instead.
- A live ghost (a window ordered out but still tiled): the guest's apps do not
  produce one on demand. `ghost-relaunch` covers the file side: a saved tiled
  window that no app reports any more.


## False failures in this area

- **The file's mtime is the restore clock.** Any save resets the age: the
  harness's own `save-layout --master`, every heartbeat, the save at a
  graceful stop. Ages are therefore set while rift is down, and the heartbeat
  cadence is measured only from changes the harness did not cause.
- **`kickstart -k` is a graceful stop.** launchd sends SIGTERM and rift saves
  on the way out, so an old file never reaches a `kickstart -k` start: the
  `kickstart-old` cell expects a young start, not a stale one.
- **The first heartbeat after a restart comes `autosave_secs` after the
  process started,** not after the last save. A `kill -9` before it falls back
  on whatever the previous process wrote; `sigkill` cells wait for a
  heartbeat first.
- **Under this config every window floats by default** (the catch-all rule),
  so a window coming back floating proves nothing about persistence. Tiled
  windows coming back tiled do, and so do modes that are not the default
  (screen 2 is in stack mode for that reason).
- **A stack's selected member follows the focused window.** macOS keeps its
  focus across a restart of rift, so a marker that ends focused on a stack
  member makes any restart bring that member back selected, whatever the
  file says: the first kill -9 run did exactly that. The marker ends focused
  on the float instead.
- **A restart does not move a float.** rift reapplies saved float frames only
  for `load-layout`; a float "kept" across a restart is where macOS left it.
- **A restart that clears a ghost proves nothing** (PE-07): `layout.ron`
  persists ghosts, which is why `ghost-relaunch` makes the ghost in the file.
- **A saved split ratio survives.** The skews this harness makes would fail
  other harnesses' geometry if left in `layout.ron`: every phase closes its
  windows, puts the shown desktops back in the modes it found them in, and
  saves; `cleanup.ratios_left` in each record is `grep -oE 'ratio:[0-9.]+'`
  of what it left.
- **Scrolling spills.** Setting scrolling on screen 1 with four windows put
  three of them onto the monitor at its left, where rift tiled them in that
  desktop's tree (probe, 2026-11-22). The scrolling cells use two windows.
- **Hidden desktops are not arranged, and `query layout --space-id` answers
  only for a shown desktop.** The never-shown cell shows the desktop before
  judging it.
- **TextEdit restores its own windows.** A relaunch without `open -F` brings
  back every document, so `ghost-relaunch` relaunches with `-F`.
- **`space: null` is native fullscreen.** A start waits until every display
  shows a desktop; an app another harness left fullscreen makes that wait
  time out, and the cell then reports rift as not back.
- **A heartbeat can land between a save and a load.** `load-layout --master`
  restores whatever the master file holds at that moment; a heartbeat after
  the change being undone writes the changed state over the reference. The
  cells save the reference themselves and try again when the file changed
  under them (the second baseline run hit it once).
- **The cross-desktop load is not repeatable.** A file saved on screen 1
  loaded onto screen 2's desktop moved window 8 into screen 1's tree in two
  runs of three and left it alone in the third; it is characterised, never
  judged.
- **Ids renumber.** pids, window ids and desktop ids change across restarts
  and relaunches; cells compare by document number and by display and desktop
  position (`d<screen>:<n>`), never by id.
- **err.log is UTC, the flight recorder's clock starts with the process.**
  A dump after a restart covers only the new process; cells dump after the
  restart's settle.


## Known gaps

- **A forgotten stand-in desktop (PE-04)** is not produced: that needs rift to
  make and then destroy a stand-in, which takes a churn of the main display
  (`display-churn`'s scenarios). Every phase still watches err.log for
  `Could not autosave`.
- **The never-shown desktop held no window in the baseline.** Moving a window
  onto a desktop while it is shown did not take (`space move-window`: "there
  is no focused window to move"; `display move-window` to the display that
  shows it reported success and left the window on its old desktop). The
  mode is what the cell proves survives; the window half is open.
- **A live ghost** (ordered out, still tiled) is not produced; the cell makes
  the file's ghost instead.
- **The control of the archive cycle ran in bsp, not traditional** (the mode
  set right after the attach landed before rift had the monitor's desktop);
  `arrange()` now checks and sets it again, untested on the VM.
- **One run of each phase.** Every verdict here is from a single sitting.
  Scrolling's spill and the cross-desktop load moved between runs; the rest
  repeated where a phase ran twice (`files`, `matrix-young`, `special-a`,
  `modes`).
- **Sleep, wake, reboot and the lock screen** are out of reach in the shared
  guest.

## What a run leaves in the guest

rift running `~/rift-harness/bin/rift` (the job is restarted if anything left
it down), the scripting addition loaded (`sudo -n rift sa load`), the main
display's mode as found, no monitor of the harness's own attached, none of
its windows open, the shown desktops back in the modes the phase found them
in, and `~/.rift/layout.ron` as the running rift's own save of that cleaned-up
state -- not a backup put back, which the next heartbeat would overwrite
anyway. `cleanup.ratios_left` in each record is the split ratios left in the
file. Each archive cycle with a restart leaves one empty desktop on the main
display (above). Recordings stay under
`~/rift-harness/hx-out/persistence-restart/<tag>/` in the guest.

## Incidental findings outside this area

Seen while building the states, reported to the lead, not judged here:
scrolling lays out the columns left of the selected one at negative x and
macOS hands them to the monitor on the left; `save-layout` to an unwritable
path answers `Command executed successfully` (a WARN in err.log is all);
`save-and-exit`'s client never returns; `config set`'s own doc comment shows
`--key/--value`, which its parser refuses (it takes `KEY VALUE`); and
`layout.ron` keeps the layouts of desktops that no longer exist (eight in
the last file), loaded at each start and never pruned.
