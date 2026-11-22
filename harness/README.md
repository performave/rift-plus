# Regression harnesses

Behaviour characterisation for the upstream sync, and for every change after
it. Each directory here is one harness: a self-contained way to record how the
running rift behaves across one slice of its surface, and to say whether
another build behaves the same.

The sync with upstream v0.8.6 rewrites the layout engine, the reactor, input
handling and display handling underneath four hundred fork commits. `cargo
test` sees almost none of what those commits fixed: the bugs lived between the
window server, the apps and rift, in windows of a few hundred milliseconds. So
the harnesses here drive a real rift in the VM and read back what the window
server shows, and they record the current build's answers as a baseline before
anything is merged.

## Shape of a harness

```
harness/<name>/
  README.md        what it covers, what it deliberately does not, how to run it
  <entry point>    run.py / run.sh / a cargo test name; `--baseline` records,
                   `--check` compares, `--selftest` proves it can fail
  baseline/        committed recordings, one directory per rift version
  fixtures/        anything the runs need (configs, layout files, app lists)
```

Rules every harness follows, because each was learned the hard way (see
[docs/vm-harness.md](../docs/vm-harness.md), "False failures" and "Traps"):

- **It fails on purpose first.** A `--selftest` or an injected fault shows the
  harness reporting a failure before anyone trusts a pass. Several scenarios
  passed for weeks while testing nothing.
- **It prints the rift version it measured** (`rift --version`), in its first
  lines, and refuses to compare recordings from different display sizes.
- **It fails on a value it guards; it never just prints it.** Printed
  guardrails were not read, twice.
- **It reads the window server, not rift's own record,** for geometry (`dtool
  frames`), and rift's record (`rift query`) for intent. The two trail each
  other and a harness that confuses them finds nothing or everything.
- **It compares groupings, orders and shapes, never raw ids.** Desktop ids,
  window-server ids and `pid:idx` leaves all renumber as a matter of course.
- **It restores what it moved after its verdicts,** never between them, and it
  starts from a known state: the layout file it expects, the windows it opened,
  the arrangement it set.
- **Black box where possible.** A harness that drives rift through its CLI and
  the window server survives the merge; one that calls into `LayoutEngine`
  does not, because that API is what is being replaced. Rust-level tests are
  for fork-only modules and for the trace replay harness.
- **It knows what is not a bug.** Native fullscreen reads as `space: null`;
  hidden desktops are not arranged; app minimum sizes overflow slots; bsp
  clamps ratios to [0.05, 0.95]; macOS moves windows a beat before rift hears
  of a display change. Each harness README lists the false failures in its own
  area.

## Running in the VM

Nothing here runs against the rift serving this Mac. The VM is the only target
(`docs/vm-harness.md`), and one harness drives it at a time.

```bash
scripts/vm-exec harness/<name>/run.py --baseline     # push and run in the Aqua session
scripts/vm-exec --push harness/<name>/lib harness/<name>/run.py --check
scripts/vm-run1 '~/rift-harness/bin/rift-cli query displays'   # one read-only command
```

`vm-exec` pushes the script and `scripts/chaos.py` next to it, so a harness can
`import chaos` for the primitives the display battery already has: `sh`,
`rift`, `snapshot`, `spawn_windows`, `tile_all`, `settle`, `live_frames`,
`tree_shape`, `check_frames`, `clear_native_fullscreen`,
`reset_between_scenarios`. It exits with the script's exit status. Guest
helpers live in `~/rift-harness/bin`: `rift`, `rift-cli`, `dtool` (frames,
modes, setmain, fullscreen), `mtool` (pointer input), `vdisp` (virtual
display), `laggyapp`, `hopapp`, `wtool`, `mbtool`.

Read-only queries can run any time. Anything that moves a window, changes a
display, deploys a build or restarts rift waits for the lock `vm-exec` takes.

## Baselines

A baseline is the current build's answers, committed. `--baseline` writes
`baseline/<rift --version>/`; `--check` compares the running build against the
newest baseline and prints every difference as a finding, not a diff dump:
what changed, for which scenario, and whether the harness considers it a
regression or a change to review. The sync branch is judged against baselines
recorded on `main` in the same sitting where the number is a noisy one.

## Index

Baselines were recorded in the guest against `rift 0.5.10-plus.9+a51dbac1e50d`
on 2026-11-22 (the `.dirty` in the directory names comes from harness files in
the working tree, not code). Host-only harnesses need no guest.

| harness | what it pins | runs |
| --- | --- | --- |
| [test-ledger](test-ledger/) | every `#[test]` with its fork or upstream origin; a merge cannot drop or ignore a fork test without a retirement note | host |
| [build-release](build-release/) | build, binaries, scripting-addition signing, the designated requirement, version agreement, the release workflow's signing matrix | host |
| [config-compat](config-compat/) | how every config key is read: 1185 fixtures, hotkey spellings, all actions, unknown keys; a live hot-reload and `config set` round trip | host + guest |
| [trace-golden](trace-golden/) | the replay harness's write trajectory and divergence point per recorded trace, 19 traces | host (+ guest to record) |
| [cli-contract](cli-contract/) | every command's help, argument validation, reply shape and event kinds | guest |
| [layout-ops](layout-ops/) | every layout operation in every mode on seeded trees at two screen sizes, as tree and frame goldens | guest |
| [persistence-restart](persistence-restart/) | what survives SIGTERM, kill -9, kickstart and save-and-exit, young and old files, every schema | guest |
| [display-churn](display-churn/) | ten record scenarios asserting the display record's acts, plus parity for the chaos battery | guest |
| [standby-lock](standby-lock/) | the issue-633 cycle through display sleep and the session gate; recordings to make on real hardware | guest |
| [multi-display-static](multi-display-static/) | moves and directional selection across two stable displays, main-display swap, 2x | guest |
| [pointer-resize](pointer-resize/) | modifier move and resize, edge resize, refusals, spam and thrash against a laggy app | guest, pointer |
| [drag-drop](drag-drop/) | dragging tiles onto zones, stacks, floats and across displays; seam drops; the overlay | guest, pointer |
| [window-lifecycle](window-lifecycle/) | what rift does when windows hide, are destroyed, revive, retitle, tab and relaunch, with a socket-driven test app | guest |
| [admission-rules](admission-rules/) | what gets managed: roles, subroles, levels, activation policy and every app-rule form | guest |
| [fullscreen-slots](fullscreen-slots/) | slots across native fullscreen, rift's fullscreen, minimise and Cmd+H, with a desktop switch or churn between | guest |
| [focus-warps](focus-warps/) | where focus and the pointer end up after activations, commands, desktop moves and lifecycle events | guest |
| [space-workspace](space-workspace/) | every desktop and virtual-workspace command and setting, with a multi-workspace fixture | guest |
| [scripting-addition](scripting-addition/) | the addition's status, version gate, desktop order, switch latency, Dock recovery | guest, SIP off |
| [screen-geometry-docks](screen-geometry-docks/) | the tiling area under Dock, menu bar, gaps and a fake third-party dock; rift's own panels | guest |
| [hotkeys-input](hotkeys-input/) | every binding pressed and traced, competing taps; needs a path-keyed Accessibility row for its helpers | guest |
| [performance](performance/) | idle and loaded CPU and footprint, tap latency, arrange and switch timing, with noise bands | guest |

The catalogue the harnesses were designed against is
[docs/regression-catalogue.md](../docs/regression-catalogue.md).
