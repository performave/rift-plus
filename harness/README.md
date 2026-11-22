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

Filled in as harnesses land.
