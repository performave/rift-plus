# scripting-addition

How the current build and rift's scripting addition behave together, recorded
so that the build after the upstream v0.8.6 merge can be told exactly what
changed. Harness idea 13 in
[docs/regression-catalogue.md](../../docs/regression-catalogue.md)
("Scripting addition and Dock").

The addition (`src/osax/`, vendored from yabai and injected into Dock) is
fork-only and upstream has nothing like it, so the merge cannot change its
code. It changes everything that calls it: space switching in the reactor and
the spaces actor, the supervisor that reloads it through `run_on_start`, and
what happens to Dock around a teleport. This harness drives the one real Dock
in the VM guest, through rift's CLI and straight over the payload's socket,
and reads the answers back from the window server, Dock's log and Dock's own
window, never only from rift.

Read [docs/scripting-addition.md](../../docs/scripting-addition.md) first.
Nothing here edits `src/osax/`, `src/sys/osax.rs` or
`src/sys/scripting_addition.rs`, or changes how anything is signed.

## Running it

```bash
harness/scripting-addition/run.py --baseline        # record baseline/<rift --version>/result.json
harness/scripting-addition/run.py --check           # run again, compare with the newest baseline
harness/scripting-addition/run.py --selftest        # plant 15 faults in the baseline; all must be caught
harness/scripting-addition/run.py --selftest --live # also: a live run told DPPM is required must fail
harness/scripting-addition/run.py --record-last     # keep the guest's last result (a direct vm-exec run)
    --phases status,switch,...   a subset (status sudoers switch special methods forgotten
                                 desktop-move dock-visibility recovery, and the opt-in
                                 space-crash); with --baseline, merged into the baseline there
    --space-crash                add the opt-in space-crash cell (it can crash the guest's Dock)
    --no-sudoers-roundtrip       leave /private/etc/sudoers.d/rift alone
    --against PATH               compare with this result.json instead of the newest baseline
```

Every run but the offline selftest is one `vm-exec` job holding the VM lock,
the lead's command verbatim:

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/scripting-addition \
    harness/scripting-addition/run.py --check
```

`run.py` on the host is that, plus the static source checks, fetching the
guest's result (`~/rift-harness/scripting-addition/last.json`) and keeping or
comparing it. Run directly through `vm-exec`, the guest prints its verdicts
and, with `--check`, compares against the baseline pushed with the directory.
A full run takes about three and a half minutes in the guest (status and
sudoers seconds each, switching a minute, the desktop moves a minute and a
half, Dock visibility twenty seconds, recovery ten); the lock queue is extra. Run it
in the background: killing `vm-exec` host-side while the guest job runs
releases the lock under a live job.

Exit status: 0 clean; 1 a guarded verdict failed, a phase raised,
`--check` found a regression, or vm-exec reported rift not running after the
run (nothing such a run recorded is trusted, and no baseline is kept from
it); 2 could not measure (preconditions, no baseline, a different display
set); 3 the run could not put back what it moved, and says what is left in
`restore.problems`.

Every run first records its context, because other harnesses legitimately
change it between runs: the display set (sizes, arrangement, which is main),
each display's visible frame as rift reports it, and where the Dock is (its
display, from Dock's own window, and its `com.apple.dock` settings). Runs on
different display sets are not compared at all; a Dock that moved or hides
makes its own readings incomparable, which `--check` says, while the
verdicts still stand. A rift that is not running when the run starts is
started through its LaunchAgent (vm-exec does the same before every job),
and the panic its log ends in is recorded.

## What it covers

| phase | catalogue | what it does, and what fails the run |
|---|---|---|
| status | SA-01, SA-02, SA-03, SA-11, SA-13 | `rift sa status` (both lines, exit code), a handshake over `/tmp/rift-sa_$USER.socket`, the bundle's plist version, the loader's arm64e capability byte against the running Dock's (every slice of both is recorded), how the loader, payload and `rift` are signed. Fails on: unhealthy, a required flag missing (with the "all at once = the version gate" diagnosis), a slow handshake, a version disagreement, a capability-byte mismatch, an injected binary that is not ad-hoc or has the hardened runtime. |
| (static, host) | SA-02, SA-11 | `OSAX_VERSION` in `src/osax/common.h` and `src/sys/osax.rs` agree; the payload's arm64 version gate (`verify_os_version`) admits the guest's macOS major. |
| Dock's log | SA-11, SA-12 | The payload's own `[rift-sa]` lines for the Dock now running, read with `/usr/bin/log show` from Dock's start: the version gate, and for each of the eight Dock internals whether it was found by its hint, by the full-`__TEXT` fallback (with the offset to move the hint to), or not at all; the move route (Dock's `moveSpace`, or 27.2's SkyLight transaction); whether the payload listens; whether the swipe step is hooked. Fails on a failed gate, a required internal lost, or a payload that is not listening. |
| sudoers | SA-10 | The pin report with nothing rebuilt: a byte-identical copy of `rift` elsewhere must read the rule as current (the digest decides, not the path), and a copy re-signed under another identifier -- a rebuild, for this purpose -- as stale, naming the pinned path. Then a round trip of the rule file: `install-sudoers` from the copy (the deployed binary reads stale, the copy current), `uninstall-sudoers` (missing), `install-sudoers` from the deployed binary (current), and the file must end byte for byte as it began (it is rewritten from the saved copy, `visudo`-validated, if not). The rule state must never change `sa status`'s exit code. |
| switch | SA-05, SP-13 | 20 `space switch-to` through rift and 20 `SPACE_FOCUS` straight to the payload, between two desktops of the main display, then the same under load (two CPU burners per core and two `screencapture` loops keeping the window server compositing). Each switch is timed to the window server showing the target and then watched 400 ms for a second change, which is what a gesture fired on top of a landed teleport looks like. The flight recorder says how often rift asked the addition and what it was told. Fails on: any switch not landing in 2 s, any overshoot, rift not asking the addition exactly once per switch with a yes, any `SPACE_FOCUS` answered 0, a yes that did not land. Recorded as bands, compared as reviews: command-to-landed, the verdict's latency, and the readback rift used to make (verdict to the window server agreeing) with how many fell inside the old 40 ms deadline. |
| special | SP-13 | `switch-to` the desktop already shown and `switch-to` past the last desktop: neither may reach the addition; the reply text and exit status are recorded. |
| methods | SA-05, SP-12 | `space_switch_method` set to `auto`, `scripting_addition` and `gesture` with `execute config set`, three switches each, then put back. `auto` and `scripting_addition` must ask the addition every time and land; `gesture` must never ask it. Whether the synthetic swipe lands in the guest is recorded, not judged. |
| forgotten | SA-04 | A desktop the harness makes (`SPACE_CREATE`) and destroys (`SPACE_DESTROY`), whose id then goes through every space command: focus (must answer 0), destroy, move it, move a live desktop after it, create next to it, plus focus of id 0 and of an id never issued, and rift's `switch-to` the index it had. After each: Dock's pid unchanged, a handshake within 500 ms, the layout untouched. |
| desktop-move | SA-12 | Adapted from `scripts/desktop-move-test.py`: a desktop of the harness's own moved within the main display and back, to the probe display and back, and with focus, each checked against the window server's order, against Dock's own order walked with ⌃→, and by focusing the moved desktop through the addition. Adapted from `scripts/desktop-move-seam-test.py`: two `laggyapp` windows on it, one tiled and one floating, must sit inside the probe display after the desktop moves there. rift keeps running, so a window of the harness's own (`hopapp`) is parked on the probe display's desktop first: see "False failures" on litter. |
| dock-visibility | SA-06 | A TextEdit document of the harness's own put into native fullscreen on the display the Dock lives on, then two teleports out and two back in through `switch-to`. After each, a screenshot of the Dock's edge says whether the Dock is drawn: it must be up on the desktop and hidden over the fullscreen app. The detector is calibrated on the Dock's own desktop first and checked against the native transition, and a reading it cannot make is reported as not measured, never as a pass. |
| recovery | SA-08, SA-09, SA-07, SA-05 | `killall Dock`, timed to a new Dock, to the socket answering and to `sa status` healthy (bound 30 s). rift's log must show the supervisor noticing, reloading through `run_on_start` and re-applying its settings to the new Dock; the reloaded payload must report the flags the first one did (ANIM_TIME included, since it is the first payload in that Dock) and, with `space_switch_animation` on, hook the swipe step again. One switch is sent while the payload is gone (recorded: `auto` asks, hears nothing, falls back) and two after the reload, which must go through the addition at once. Then `sudo rift sa load` on the live payload must report healthy and that rift re-applied its settings. |

Opt-in, because each crash restarts the shared guest's Dock:

| phase | catalogue | what it does |
|---|---|---|
| space-crash | SA-04, SA-08 | Dock has crashed in the guest four times (`Dock-2026-11-22-{063311,084933,120603,120706}.ips`): SIGSEGV reading `0x38` inside Dock's `addSpace` (offset `0x18a750`) or `removeSpace` (`0x12dbcc`), called from the payload's create and destroy blocks, each time at the first desktop create or destroy on display B after a block of `space create`/`space destroy` run with `space_target = "focus"` (a settle after the config reload did not prevent it). The cell runs that sequence with rift's own commands on desktops it makes itself -- create on B, create on A, then with `space_target = "focus"`, the menu bar on A and the pointer on B a create and a destroy of the active desktop, then back to `"pointer"` a destroy and a create on B -- stopping at the first crash. Before the risky step it probes display B with a SPACE_FOCUS straight to the payload, which walks the same `_displaySpaces`/`_currentSpace` ivars as the create and destroy blocks but answers 0 instead of crashing. A crash is recorded with its report's faulting frames, the recovery and rift's supervisor lines; the supervisor must reload the addition through `run_on_start` within the recovery bound. A destroy is only ever sent while the desktop it would take is the cell's own. A crash is a known failure of the current build (`known_failures` in `fixtures/expect.json`): reported, compared, and not by itself a failed run. |

Every run also starts with a live canary: the judge is handed a reading with
a wrong expectation planted in it (a flag the running payload lacks, made
required; a switch that did not land) and must fail it, or the run stops.

## What it deliberately does not cover

- **Space and workspace command semantics** -- `space create` and `destroy`
  under `space_target`, `move-window`, global indexing, workspaces -- belong to
  the `space-workspace` harness. This one owns the addition, Dock and the
  switch mechanism; it calls the addition's own create, destroy and move
  directly.
- **The trackpad swipe hook's timing** (SA-07): the guest has no multitouch
  device, so `space_switch_animation` is checked only as found, hooked at
  start and replayed after a reload.
- **The startup warning about a stale pin** (SA-10): it needs a rift restart
  with a stale rule; the harness never restarts rift.
- **A second payload in one Dock** (`0x3f` vs `0x7f`, SA-13): loading another
  addition into the guest's Dock is not something to do to a shared guest.
- **The display record's destroys of stand-in desktops** (SA-04's other half):
  that needs display churn, the `display-churn` harness's ground.
- **A real fullscreen game** (SA-05's original trigger): the load here is CPU
  and window-server compositing, a proxy.
- **Release signing of the payload** (SA-03 in CI): `build-release` checks the
  workflow; this checks what is installed in the guest.

## False failures in this area

- **`0x3f` is healthy.** Only `dock.spaces` and add, remove and move space are
  required. A second payload in a Dock cannot find ANIM_TIME, because the first
  one overwrote the bytes it searches for. On macOS 27.2 the first payload
  reports `0xdd`: the desktop picture manager and `setFrontWindow` are gone
  from Dock, and `MOV_SPACE` is reported through the SkyLight route.
- **Every required flag missing at once is the version gate** (or search hints
  past their match), not pattern drift. Read Dock's log before disassembling.
- **The guest's sudo is blanket NOPASSWD** (`/private/etc/sudoers.d/rift-harness`),
  so a stale or missing pin never stops the supervisor's reload there; it only
  changes what `sa status` says. On a real machine it is the whole bug.
- **`run_on_start` must name the binary by path** in the guest. A bare `rift`
  made every reload fail after a Dock restart and invalidated whole batteries
  (memory `sa-reload-path-invalidated-batteries`). The harness reports the
  supervisor's failed reloads from rift's log.
- **The guest config's comment on `space_switch_method` is stale.** It still
  describes a readback, a miss counter and a 30 s cooldown; `586eda6` (OSAX
  1.1.0) replaced all three with the payload's verdict byte. There is no
  cooldown to measure; the harness pins its absence instead (the first switch
  after a reload goes through the addition).
- **The Dock lives on the leftmost display** when it is at the left edge, which
  in the guest is the probe display, not the main one. The visibility phase
  finds it from Dock's own window rather than assuming.
- **rift's display record retires "litter".** A desktop macOS minted at a
  display change in the last fifteen minutes (the probe display is replugged
  by other harnesses all the time) is destroyed by rift once it is blank,
  unshown and not its display's only desktop ("Destroyed a blank desktop
  macOS minted for a display change" in `/tmp/rift.err`). Moving a desktop
  onto the probe display with focus, or taking a window fullscreen there,
  makes the probe display's own desktop exactly that: in an early run rift
  destroyed it, macOS minted a replacement, and the move-with-focus check
  failed on a desktop that was no longer there. This is the record working
  as designed, not the addition. The harness now parks a window on that
  desktop for the phases that hide it, and the restore reports any desktop
  rift retired during the run (from its log) instead of failing on the id
  change; a desktop that vanished with no such line is still a failure.
- **`space: null` is native fullscreen.** The run refuses to start while any
  display holds a fullscreen space, and its own fullscreen document is closed
  from inside its space so the space goes with it.
- **The flight recorder writes to a file, not the ring, while a `trace start`
  recording runs.** A blind recorder makes the "rift asked the addition" counts
  read as not measured, never as zero.
- **ANIM_TIME is the programmatic jump, not the trackpad spring**, and the
  black Mission Control wallpaper is macOS, not the patch (memories
  `dock-space-switch-animation-internals`, `mission-control-black-wallpaper-not-rift`).
- **Latency is noisy.** Bands are compared as reviews, never as regressions,
  and only within one display set; load on the host slows the guest by 30 to
  50%.

## Files

- `run.py` -- the entry point on both sides.
- `sa_ws.py` -- the guest's ground truth: the window server through ctypes, the
  payload's socket, Dock's window, screenshots, Mach-O capability bytes.
- `sa_guest.py` -- the phases, the flight-recorder reader, restore.
- `desktop_move.py` -- the adapted desktop-move and seam tests.
- `sa_judge.py` -- verdicts, comparison and the selftest's faults, pure.
- `fixtures/expect.json` -- the attribute table, bounds and sample counts.
- `baseline/<rift --version>/result.json` -- a recording, with its verdicts.

## The baseline

`baseline/0.5.10-plus.9+a51dbac1e50d.dirty/result.json`, recorded on the
deployed build (the `.dirty` is harness files in the working tree, not code)
on macOS 27.2 (26B123), built-in 2147x1168 main with the 1920x1080 probe
display to its left, Dock at the left edge of the probe display. What the
current build and addition do there:

- **`sa status`**: loaded and healthy, payload v1.3.8, attributes `0xdd`
  (dock.spaces, add, remove and move space, ANIM_TIME, the swipe step; no
  desktop picture manager and no `setFrontWindow`, both gone from 27.2's
  Dock). Dock's log: gate passed for 27.2.0; dock.spaces, addSpace,
  removeSpace, the ANIM_TIME site and the swipe step found by their hints
  (no full-`__TEXT` fallbacks needed); dppm, moveSpace and setFrontWindow fit
  nowhere; moves go through the SkyLight transaction; the step is hooked.
  The loader's capability byte (`0x80`) matches both of Dock's arm64e slices;
  loader and payload are ad-hoc, no hardened runtime.
- **Sudoers**: current at the start; an identical copy elsewhere reads
  current, a re-signed copy reads stale naming `/Users/vm/rift-harness/bin/rift`;
  the round trip reads stale / missing / current and leaves the file byte
  for byte as it was; `sa status` exits 0 throughout.
- **Switching** (20 each, between two desktops of the main display):
  `switch-to` from the command to the window server showing the target, p50
  38 ms, p90 41 ms, max 141 ms (54 / 107 / 142 ms in the run before), about
  22 ms of it the CLI's own round trip. The payload's verdict comes back in
  about a millisecond (p90 1.0 ms), but the window server takes 11 to 56 ms to
  report the switch (p50 29 ms, p90 33 ms), and one of twenty unloaded switches
  (two of twenty in the run before) took longer than the 40 ms the old
  readback allowed; single reads of the current space stalled up to 133 ms.
  Every verdict was 1, every switch landed, none overshot, rift asked the
  addition exactly once per switch, and its `query displays` agreed with the
  window server after each block. Under load (two CPU burners per core and two
  `screencapture` loops, load average about 19 on four vCPUs) the guest is no
  slower -- p50 23 ms, readback p90 16 ms, twenty of twenty within 40 ms --
  because an idle vCPU wakes slower than a busy one.
- **Modes**: `auto` and `scripting_addition` go through the addition every
  time; `gesture` never asks it, and its synthetic swipe does not switch
  desktops in the guest at all (0 of 3), which is the guest, not the build.
- **`switch-to`** the desktop already shown, or past the last one: the
  addition is never asked, and the CLI answers `"Command executed
  successfully"` with exit 0 for both.
- **Forgotten desktop**: SPACE_FOCUS answers 0 (also for id 0 and an id never
  issued); destroy, both moves and create are no-ops; Dock stays up, the
  layout is untouched.
- **Desktop moves**: the window server's order and Dock's ⌃→ order agree
  after every move within the main display and across to the probe display
  and back; Dock finds the moved desktop on its new display; the seam windows
  (one tiled, one floating) sit wholly on the probe display after the move.
- **Dock visibility**: hidden after both teleports into the fullscreen space,
  up after both teleports out (the detector reads 0 lines hidden, about 200
  up), consistent with Dock's own transitions.
- **`killall Dock`**: a new Dock in 0.33 s, the socket answering in 1.9 s,
  `sa status` healthy in 1.94 s (0.35 / 1.41 / 1.44 s in the run before); rift's supervisor logged the loss,
  the reload and the re-applied animation; the reloaded payload reports
  `0xdd` again with the step hooked; a switch sent while the payload was gone
  asked it, heard nothing and fell back to the gesture (which does not land
  in the guest); the first two switches after the reload went through the
  addition. `sudo rift sa load` on the live payload: "loaded and healthy;
  rift re-applied its settings to it".

## Findings while building it

- **The readback the verdict byte replaced would misfire here too.** From
  the payload issuing a switch to the window server reporting it takes 11 to
  47 ms in the guest, unloaded (p90 38 ms), and one plain read of the current
  space stalled 135 ms. With the old 40 ms deadline two switches in twenty
  would have been judged misses and had a gesture fired on top. If the merge
  brings any readback back into the switch path, `--check` shows it as
  overshoots.
- **There is no 30 s cooldown.** `586eda6` (OSAX 1.1.0) removed the miss
  counter and the cooldown with the readback. The guest config's comment on
  `space_switch_method` (and the developer's config it was ported from, if it
  says the same) still describes them.
- **rift's litter retirement can take a display's own desktop.** Within
  fifteen minutes of any display change, moving a desktop onto a display with
  focus, or going fullscreen there, leaves that display's recently minted
  desktop blank and hidden, and the record destroys it -- as designed for the
  LG's minted desktops, but it caught the probe display's only real desktop
  and macOS minted a replacement. Worth a look by whoever owns the display
  record: a user who plugs in and immediately drags a desktop over gets the
  same.
- **`switch-to` past the last desktop reports success** (exit 0, "Command
  executed successfully") while doing nothing; only the flight recorder can
  tell.
- **The guest's rift died at 02:12** on `bsp.rs:2167` ("BSP layout contains a
  node without metadata") during another harness's `ConsumeOrExpelWindow`; the
  harness now starts a dead rift itself and records the panic line.

## Known gaps

- A real fullscreen game, which is what made the readback stall in the first
  place, and the trackpad swipe animation: the guest has neither.
- The startup warning about a stale pin (needs a rift restart) and a second
  payload in one Dock (needs another addition injected).
- `sa load` restarting Dock for a payload of another version (needs a second
  build of the payload).
- The display record's own scripting-addition traffic (stand-in creation and
  destruction, sending desktops home): display-churn's ground. This harness
  only records, from rift's log, what the record did during its run.
