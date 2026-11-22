# display-churn

Display-churn battery parity: does the merged build keep the fork's display
record? This is harness idea 4 of
[docs/regression-catalogue.md](../../docs/regression-catalogue.md#harness-ideas),
and its area is DC, the catalogue's largest (58 entries), minus the lock,
standby and sleep entries, which belong to `standby-lock`.

The merge takes upstream v0.8.6, whose display handling rebalances workspaces
over whatever displays are present and never brings anything back to a
display that returns on a new desktop id. The standing decision
([docs/upstream-sync.md](../../docs/upstream-sync.md)) is to keep the fork's
record-and-return and port it onto upstream's display code. This harness is
how that port is judged.

Two parts:

1. **New scenarios** (`scenarios.py`), registered into `scripts/chaos.py`'s
   own `SCENARIOS` with its own `@chaos.scenario` decorator, for the record
   paths the battery never exercised. `run.py` drives chaos.py's own `main()`,
   so the battery and these additions share one reset, one baseline and one
   matrix. Every new scenario asserts the flight-recorder acts its catalogue
   entries name, not only `check_full`.
2. **Parity** (`parity.py`, host side): two battery runs in, findings out, per
   scenario per `displaced_windows` mode.

Around every scenario, old or new, `run.py` adds an observer: once the
scenario has run it dumps the flight recorder and prints the record's
decisions as one `DCOBS` JSON line -- the acts it counted, their order, how
long each took after the display change it answered, frames written
mid-change -- and judges the battery's own scenarios on the acts their entries
name (`EXPECT` in `run.py`) as a separate **observe** verdict. chaos.py's own
verdict is never changed, so the battery stays comparable with every run
before this harness existed.

## The new scenarios

Each starts from chaos.py's reset (a fresh rift with no record, the test
windows tiled on the laptop, no probe) and leaves through it. "Acts" are what
the scenario fails without, in `spaces`.

| Scenario | Covers | What it does | Acts asserted |
| --- | --- | --- | --- |
| `edit-while-away` | DC-53, DC-25, DC-20, DC-01, DC-02, DC-03 | Safari on the probe, unplug; after `PLACEMENT_AFTER_CHURN` make a desktop on the laptop, move a TextEdit onto it, swap two TextEdits with `layout swap-windows`; replug. Every edit must stand; `space restore-departure` must then put the departure's order back without pulling the moved window. | `record`, `record_members`, `record_edit` (the moved window), `reconcile`, `pass_done:Back` |
| `standin-destroyed` | DC-11, DC-15, DC-10, DC-36 | Unplug so the settle makes the laptop a stand-in for the probe's destroyed desktop; past `REAP_AFTER_CHURN` destroy it as a user does (`space destroy`); replug. The record forgets it; the windows stay where the destroy left them; no stand-in is made again; the return reorders no desktop. | `record`, `settle`, `record_forget` (that desktop), `pass_done:Back` |
| `reaped-standin` | DC-14, DC-15, DC-01 | The same, but the stand-in goes five seconds after the unplug, as macOS 27's reaper takes them. The record must not forget; the return must put the probe's windows back. | `record`, `settle`, no `record_forget`, `reconcile`, `pass_done:Back` |
| `revived-return` | DC-17, DC-18, DC-19, DC-50 | `busy-absence`, asserted: the home monitor away 150 s while the laptop's desktops are switched, so the record gives up; it returns as main with the laptop's origin moved. The revival must send the monitor's own desktops back, never send the blank desktop macOS minted for the monitor to the laptop, leave one menu bar per display, and put the floated window on the screen showing its desktop. | `record_give_up`, `record_revived` (that display), `reconcile`, `pass_done:Back` |
| `arrival-as-main` | DC-32, DC-33, DC-34 | Plug the probe with no record open, then make it main, unplug, restart rift (forgetting the departure, as a restart while undocked does) and plug it again, so it arrives as main and is handed the laptop's desktop. Both times the laptop keeps its windows, desktop and tree, and the arriving display shows one of its own desktops. | `record_arrival` (taken, holding the laptop's windows), `pass_done:Back` |
| `minted-litter` | DC-22, DC-23, DC-36, DC-05 | A desktop the user made, then the probe and a second monitor (`mon-pair-b`) one after the other, then both gone. Every desktop first listed at a display change is noted; none is left empty behind; the user's desktop is never noted or destroyed. | `litter_noted` for every desktop first listed during the dock; none for the user's |
| `treeless-desktop` | DC-31, DC-35 | A TextEdit moved onto a laptop desktop this rift has never shown (so in no tree, reported as tiled), Safari on the probe; unplug, replug. The departure record must account for it from the pre-churn snapshot, and it must stay on its desktop. | `record_members` with the window not `missing` and `from_homes` > 0 |
| `mode-while-away` | DC-08, DC-13 | Unplug; set the laptop's desktop to `traditional`; replug. The mode survives the return. | `record`, `reconcile` |
| `relocation-before-plug` | DC-44, DC-45, DC-56, DC-42 | Safari on the probe, unplug and replug under the `Sampler`: macOS moves the windows it remembers on the probe before rift hears of the plug. The laptop's tiles end where they started (spaces, float), nothing overlaps past a second outside a change; frames written to relocated windows mid-change are counted. | `resize_ignored_relocation` |
| `off-edge-floats` | DC-48, DC-49 | `hopapp` plays macOS placing a float: almost off screen just after a plug (brought back), parked off screen once the change has settled (left), and hanging off the far edge after its desktop moves to the probe and back (brought back each time). Ports `scripts/float-desktop-move-test.py` into the battery. | `float_rescued`, and with `desktop_moved` after the desktop move |

In `float` and `tile`, which keep no record, each scenario still runs its
churn, checks what those modes promise -- the departed windows float on the
survivor without reshaping its tree (DC-02), or join its tree as one cluster
(DC-03) -- plus the state invariants, and fails if any of the record's own
acts appear: that means the mode switch did not take and the cell measured
`spaces` again.

## Coverage of the DC area

New: the scenario above that asserts it. Battery: an existing chaos.py
scenario, now also judged on its acts by the observer. Out: not this
harness's, and why.

| Entry | How |
| --- | --- |
| DC-01 | battery `plain-replug`, `short-unplug`, `fast-churn` (observe: `record`, `reconcile`, `pass_done:Back`); every new scenario's return |
| DC-02, DC-03 | every new scenario in `float` and `tile` (`check_away_state`), and the matrix |
| DC-04 | `run.py selftest`'s `record-off` fault: with `restore_display_layouts = false` every record scenario must fail and no record act may appear |
| DC-05 | battery `different-monitor`, `one-of-two-drops`; new `minted-litter` |
| DC-06 | battery `plain-replug` (three cycles; observe `settle`) |
| DC-07, DC-09, DC-21 | out: a lid's pseudo display, an unplug slept through and a single report carrying a departure and a return need real hardware (catalogue, "What the guest cannot test") |
| DC-08 | new `mode-while-away` |
| DC-10 | new `standin-destroyed` (the made desktop with nothing to replace it stays until the return) |
| DC-11 | new `standin-destroyed`; its wake half (the recheck at wake) is `standby-lock`'s |
| DC-12 | out: SkyLight and the display list disagreeing mid-unplug is a race the VM does not reproduce on demand; unit-tested |
| DC-13 | battery `stack-across-churn` (`check_mode`); new `mode-while-away` |
| DC-14 | new `reaped-standin` |
| DC-15, DC-16 | battery `clamshell`, `dock-two-monitors`; new `standin-destroyed`, `reaped-standin` (`settle`) |
| DC-17 | battery `long-absence` (observe: must not give up), `busy-absence`; new `revived-return` |
| DC-18, DC-19 | new `revived-return`; battery `busy-absence` (observe `record_revived`) |
| DC-20 | battery `long-absence`; new `edit-while-away` (`record_edit` only past `PLACEMENT_AFTER_CHURN`; the `edit-too-soon` fault is the other side) |
| DC-22, DC-23 | battery `plain-replug`, `fast-churn` (`check_no_desktop_leak`); new `minted-litter` |
| DC-24 | battery `plain-replug`, `fast-churn`, `different-monitor` (`check_no_workspace_leak`) |
| DC-25 | battery `plain-replug`, `short-unplug` (`check_slot_order`); new `edit-while-away` (the user's reorder is kept) |
| DC-26 | battery `stack-across-churn`, `stack-swallow` |
| DC-27, DC-28 | out: unit-tested; no scenario hands a departed display's desktop over unshown or opens a window on a hidden desktop on purpose |
| DC-29 | battery `straggler-after-return` (observe `pass_done:Back`; `record_aftercare` counted for parity) |
| DC-30 | out: `scripts/aftercare-drift-test.py`, still manual |
| DC-31 | new `treeless-desktop` |
| DC-32, DC-33, DC-34 | new `arrival-as-main`; battery `become-main`, `desktop-to-*-monitor` (observe `record_arrival`) |
| DC-35 | battery `short-unplug`, `fast-churn`; new `treeless-desktop` (`pre_churn`) |
| DC-36 | battery `plain-replug`; new `minted-litter`, `standin-destroyed` |
| DC-37 | battery `dock-two-monitors` (observe `settle`, `pass_done:Away`) |
| DC-38, DC-40 | battery `commute` (observe `record_refresh_survivor`) |
| DC-39 | battery `different-monitor`, `hot-swap` (`record_kept_off_unknown` counted for parity) |
| DC-41, DC-42, DC-43 | battery `commute`, `hot-swap`, `dock-two-monitors`, `fast-churn`; new `relocation-before-plug` (`layout_stale_cache`, `resize_ignored_after_display_change` counted for parity) |
| DC-44, DC-45 | new `relocation-before-plug`; battery `transient-glitch` |
| DC-46, DC-47 | battery `become-main` (DC-47); DC-46 is unit-tested only, out |
| DC-48, DC-49 | new `off-edge-floats`; battery `monitor-moved`, `rearranged-while-attached` (`check_on_screen`) |
| DC-50 | new `revived-return`; battery `busy-absence` |
| DC-51 | out: `standby-lock` |
| DC-52 | battery `become-main`, `clamshell` |
| DC-53 | new `edit-while-away` |
| DC-54 | battery `short-unplug` |
| DC-55 | battery `churn-during-space-switch`, `resolution-churn`, `scale-change`, `rearranged-while-attached`, `monitor-moved`, `one-of-two-drops` |
| DC-56 | battery `transient-glitch` and every `Sampler`; new `relocation-before-plug` |
| DC-57 | out: `just churn` runs on the host and moves the developer's windows; its grouping invariant is chaos.py's `check_windows` |
| DC-58 | out: unit tests from upstream; the observer's `churn_ms` is what would move if the quarantine release changed |

## Running a scenario

One at a time, through the lock, from the host. Each run prints `rift
--version` and the display sizes first, resets before each scenario, and
afterwards resets once more and puts back what it found: the config file
byte for byte, and the probe display if it was attached.

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/display-churn \
    harness/display-churn/run.py run edit-while-away
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/display-churn \
    harness/display-churn/run.py matrix mode-while-away       # all three modes
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/display-churn \
    harness/display-churn/run.py selftest standin-destroyed   # must FAIL with each fault
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/display-churn \
    harness/display-churn/run.py run mode-while-away 'mode-while-away!record-off'
```

A name `scenario!fault` runs the scenario with that one fault injected, beside
plain runs in the same locked run; the run passes only if every plain cell
passes and every faulted cell fails. `run --mode float|tile` runs the named
scenarios under that `displaced_windows` mode only: one column of the matrix.

Each locked run should stay under ten minutes. Measured on this guest: the
run's own preamble, final reset and putting the probe back take about a
minute and a half, and chaos.py's reset before each scenario about one minute
(it relaunches the apps whenever fewer than five windows come back tiled,
which on this guest is every time), so three or four scenarios fit in one
run. A run that finds rift dead or leaves it dead says so in its first or
last lines (`rift_running` in `DCRUN`, `rift_alive` per cell); such a run is
discarded, and parity reports a cell after which rift was not running as a
regression.

`run.py explore` runs one plug/unplug cycle with Safari on the probe and
prints every desktop, every window and every record act along the way: for
calibrating a scenario, not for judging a build.

Scenario times, the reset before it included: `revived-return` about five
minutes (150 s of it is the absence the give-up needs), `edit-while-away` and
`arrival-as-main` about two and a half, the rest one and a half to two. A
`matrix` run is three times that.

## Validation status

On `0.5.10-plus.9+a51dbac1e50d.dirty`, 2147x1168, 2026-11-22:

| Scenario | Verdict | Notes |
| --- | --- | --- |
| `reaped-standin` | PASS | stand-in 52 for destroyed desktop 49, destroyed 5.1 s after the unplug; no `record_forget`; the return put Safari back on the probe (`record_aftercare` once). Recorded as the baseline's first cell. |
| `explore` (calibration) | ran | the flow under "What the guest does at a churn" |
| the other nine, and every fault | queued, not run | the guest's schedule (one FIFO, then per-harness reservations) did not reach them |

The runs that finish validation, eight locked runs of under ten minutes
each (about an hour back to back), in priority order; every `!fault` cell
must FAIL and every plain cell must PASS:

```bash
# One locked run per line; the `!` names are single-quoted for zsh and bash.
run() { env HX_LOCK_WAIT=21600 HX_TIMEOUT=1500 scripts/vm-exec --push harness/display-churn \
          harness/display-churn/run.py run "$@" | tee -a /tmp/dc-validate.log; }
run standin-destroyed edit-while-away arrival-as-main
run revived-return mode-while-away
run 'edit-while-away!edit-too-soon' 'treeless-desktop!no-pre-churn' \
    'off-edge-floats!hop-after-settle' 'mode-while-away!record-off'
run treeless-desktop minted-litter relocation-before-plug
run plain-replug short-unplug off-edge-floats
run 'minted-litter!user-desktop-mid-churn'
run --mode float reaped-standin edit-while-away mode-while-away
run --mode tile reaped-standin edit-while-away mode-while-away
python3 harness/display-churn/parity.py --show /tmp/dc-validate.log
grep -A6 'injected faults' /tmp/dc-validate.log     # ok / BROKEN per fault
python3 harness/display-churn/parity.py --baseline /tmp/dc-validate.log
```

`standin-destroyed` and `reaped-standin` are each other's fault injection
(the same destroy, inside or past `REAP_AFTER_CHURN`): `reaped-standin`
passing is `standin-destroyed!destroy-too-soon` failing, as it must.

## Failing on purpose

`run.py selftest <scenario>...` runs each scenario once per fault it declares
and passes only if every one of them FAILS. Two kinds:

- `record-off`: `restore_display_layouts = false` for the run, which is
  upstream's behaviour (DC-04) -- the thing the merge could fall back to. A
  record scenario that passes without the record is testing nothing.
- A timing fault that does the scenario's own thing the wrong way round:
  `edit-too-soon` (the window moved inside `CHURN_SETTLE`, where it is the
  window server's), `destroy-too-soon` and `destroy-too-late` (the stand-in
  destroyed inside or past `REAP_AFTER_CHURN`, which turns `standin-destroyed`
  and `reaped-standin` into each other), `no-pre-churn` (nothing leaves a
  tree before the unplug), `hop-after-settle` (the float thrown off screen
  after the change has settled), `user-desktop-mid-churn` (the user's desktop
  made in the instant a display arrives, where nothing can tell it from
  macOS's).

`relocation-before-plug` declares none: nothing in the guest can make macOS
relocate windows differently, and its act assertion is what fails when the
relocation is not recognised.

## Parity

`parity.py` reads any mix of: `run.py` output (`DCRUN`/`DCOBS` lines), the
guest's results files (`~/rift-harness/display-churn-results/*.json`), and
plain chaos.py logs from `vm-run` or `vm-ab` (verdicts and failure texts only).
For each cell -- a scenario in a mode -- it reports:

- **regression**: a verdict that passed in every baseline run now fails (with
  the invariant that broke, classified from chaos.py's message); an observe
  verdict that passed now fails; an act of the record's core vocabulary that
  every baseline run had is gone, or a `pass_done:Back` (a return that never
  finished).
- **review**: fails differently; passes where the baseline failed; an act
  appeared that no baseline run had, or its count moved outside the
  baseline's range; a convergence time (`churn_ms`, `record_ms`, `settle_ms`,
  `away_ms`, `back_ms`, `arrival_ms`, `reconcile_ms`) or the cell's duration
  outside its band (`[lo * 0.5 - 500 ms, hi * 1.5 + 500 ms]` of the
  baseline's range; durations `[lo * 0.7 - 20 s, hi * 1.3 + 20 s]`); a cell
  missing from either side.
- **noise**: a change in a cell the baseline itself saw both ways.

`--ran-only` judges only the cells the run has, for a partial run against a
full baseline. `--check` exits 1 on any regression and 3 when the runs were measured on
different display sizes (the guest's display follows the host's VM window),
which it refuses to compare without `--force`.

### Baseline format

```
baseline/<rift --version, without "rift ">/
  summary.json   per cell: runs, verdict and invariant counts, observe counts,
                 each act's min..max per run and in how many runs it appeared,
                 the `pass_done:` labels, each latency's band, the duration band
  grid.txt       the verdict grid, scenario by mode
  runs/*.json    each run as parsed, so a summary can be rebuilt
```

`--baseline` adds runs to an existing version directory and recomputes the
summary over all of them, so a second sitting's run of the same build widens
the bands to what the build really does. One run is a baseline of one: the
noise floor is two scenarios between sittings, and only repeats show which
cells are noisy.

### What the lead runs

The full baseline, on a clean build of `main` (deployed in the guest as
`rift-main` / `rift-main-cli` in `~/rift-harness/builds/`; nothing else may hold
the guest for the whole run -- `vm-ab` reboots it and does not check
`vm-exec`'s lock):

```bash
# 1. A controlled start: reboot, deploy, prune, SA check, five tiled windows.
#    One cheap scenario, so the battery itself runs through this harness.
scripts/vm-ab rift-main short-unplug
# 2. The whole battery and the new scenarios, every mode, observed.
HX_LOCK_WAIT=14400 HX_TIMEOUT=36000 scripts/vm-exec --push harness/display-churn \
    harness/display-churn/run.py matrix --all | tee /tmp/dc-main.log
# 3. Record it.
python3 harness/display-churn/parity.py --baseline /tmp/dc-main.log
```

The post-merge check, in one sitting with a fresh run of main, because a
baseline from another sitting is only a lead:

```bash
scripts/vm-ab rift-main short-unplug
HX_LOCK_WAIT=14400 HX_TIMEOUT=36000 scripts/vm-exec --push harness/display-churn \
    harness/display-churn/run.py matrix --focus | tee /tmp/dc-main-again.log
scripts/vm-ab rift-merged short-unplug
HX_LOCK_WAIT=14400 HX_TIMEOUT=36000 scripts/vm-exec --push harness/display-churn \
    harness/display-churn/run.py matrix --focus | tee /tmp/dc-merged.log
python3 harness/display-churn/parity.py --compare /tmp/dc-main-again.log /tmp/dc-merged.log
python3 harness/display-churn/parity.py --check /tmp/dc-merged.log --ran-only   # vs the baseline
python3 harness/display-churn/parity.py --baseline /tmp/dc-main-again.log   # widen main's bands
```

`matrix --all` is 37 scenarios times three modes, about two minutes a cell
with its reset: budget four hours a side, which needs a reservation of the
guest rather than a ticket. `matrix --focus` (the twelve battery scenarios
that exercise the record, plus this harness's ten) is about two and a half
hours a side, and is the one to A/B in one sitting. A host timeout leaves the
job running in the guest, and every cell's
`DCOBS` line is also in `~/rift-harness/display-churn-results/` once the run
ends, so `scripts/vm-ssh cat ~/rift-harness/display-churn-results/<file>` is the
fallback.

A plain `vm-ab ... matrix` log works too (`parity.py --check` on it reads the
verdicts), but carries no acts: it can say a cell's verdict changed, not that
the record went quiet underneath a pass.

## What the guest does at a churn

Measured with `run.py explore` on `0.5.10-plus.9+a51dbac1e50d.dirty`, the
probe to the left of the laptop, Safari moved onto it:

- **Plug** (no record open): macOS moves the windows it remembers on the
  probe within about 300 ms, before the churn ends (`resize_ignored_relocation`
  at +302 ms, `display_churn_end` at +1.8 s); then `record_arrival`
  (`arrived: 1, minted: []`), `litter_noted` for the probe's fresh desktop,
  `reconcile`, `pass_done:Back`, all within 120 ms of the churn's end.
- **Unplug**: macOS destroys the probe's shown desktop and merges its
  windows into the laptop's; rift records (`record_members` with
  `pre_churn: true`, `record`) 0.7 s after the unplug, makes the laptop a
  stand-in ("Made the survivor a desktop ... gone=83, made=86"), sends the
  Safari windows there and restores their tree (`settle`, `pass_done:Away`).
- **Replug**: macOS mints the probe a fresh desktop and moves the Safari
  windows onto it itself (`windows_moved=0`); rift pairs the destroyed desktop
  with it (`replaced={83: 87}`), restores the trees, then destroys its
  stand-in ("Destroyed the desktop made at departure").

## False failures in this area

The battery's own list is in docs/vm-harness.md and the catalogue; these are
the ones a record scenario trips on.

- **Desktop ids renumber**, and the record substitutes a fresh desktop for
  each destroyed one. Every check here is by membership: which windows share a
  desktop, which display lists it.
- **`query layout` answers only for a shown desktop.** Orders are read only
  with the desktop on screen; reading one hidden is reported as a harness
  fault.
- **The record's clocks.** A placement inside `PLACEMENT_AFTER_CHURN` (30 s
  after the window server last moved windows) or `CHURN_SETTLE` (10 s after
  the record last saw a reshuffle) is the window server's, and a desktop gone
  inside `REAP_AFTER_CHURN` (30 s) is the reaper's. A scenario that edits too
  early is testing the guard, not the edit.
- **The give-up ages only while reports arrive.** An idle guest never gives up
  (`long-absence`); `revived-return` switches desktops throughout.
- **`setmain` is permanent per display set.** `arrival-as-main` hands the menu
  bar back with the probe attached before it leaves, or every later plug in
  the guest is an arrival as main.
- **The SA's desktop move keeps floats on screen**; macOS's Mission Control
  drag does not. `hopapp` stands in for the placement.
- **`missing` in `record_members` is not empty in the guest**: it lists every
  tracked window the record does not hold, system windows included. Only the
  test window's own id counts.

## Files

- `scenarios.py`: the new scenarios and their helpers.
- `observe.py`: flight-recorder reading: acts sliced by time, display changes
  as spans, latencies, mid-change writes.
- `run.py`: the guest-side driver: chaos.py's `main()` with the observer,
  selftest, explore, and putting the guest back.
- `parity.py`: host-side baseline, check, compare, selftest.
- `baseline/`: recordings, one directory per `rift --version`.
