# admission-rules

What rift decides to manage, and what it then tiles and floats, under which app
rules: the admission half of harness idea 9 in
[docs/regression-catalogue.md](../../docs/regression-catalogue.md). Upstream
v0.8.6 centralises admission (PR 702), honours `manage = true` for `AXDialog`
windows its own way (PR 684), matches app rules by SkyLight window tags and
lets rules for different apps share matchers. The developer's whole way of
working, float by default and tile on demand, rests on one catch-all rule and
on Alt+Shift+T. This harness records what the current build does with each
window shape under each rule shape, so that after the merge it can say exactly
which cells changed.

It is a black box. It drives the guest's one rift through `rift-cli`, reads
admission from `query windows`, reads the AX identity rift saw from rift's own
flight recorder, and makes its windows with a helper app, `admitapp`. It calls
into nothing in `src/`.

## What a run does

A group installs each of its fixture configs in turn into the guest's
`~/.config/rift/config.toml`. A fixture is the guest's own file with its
`app_rules` array replaced, plus a header line naming the backup. Hot reload
picks it up, and the run waits until `execute config get` reports exactly the
fixture's rules (or, for a fixture written to be refused, until three seconds
have passed with the old rules still in force). Then it launches `admitapp`
processes, waits for rift's answer to stop changing, and records for every
window:

| field | from | meaning |
| --- | --- | --- |
| `seen`, `ax`, `is_root` | `execute trace dump`, the last `WindowInfo` for the window's id | whether rift registered the window at all, and the role/subrole and rootness it read |
| `admitted` | `query windows --space-id` for every shown desktop | listed, so a managed window |
| `state` | the same | `tiled`, `floating`, `limbo` (listed, neither) or `absent` |
| `toggle` | `execute window toggle-float` | what Alt+Shift+T made of it, which other windows it changed, and that it was put back |
| `fidelity` | helper spec against `ax` | the helper's AX override reached rift (a run fails without it) |

An admitted window is focused through rift before the toggle. One rift does not
list is brought to the front by its own app (a `front <tag>` command), the way
a click would, and the toggle is pressed only once the window server confirms
that app is in front. Every window's state is compared before and after each
toggle, because a toggle that misses its window lands on another one; anything
that moved is toggled back.

Every fixture also lists rift's own windows by rift's pid in the window
server's list (overlay panels, the tile halo, and in `none` the menu bar item,
which that fixture turns on) and fails if any of them is admitted.

Each run first records what it ran against: rift's displays, every screen's
frame and visible frame (`admitapp screens`), and the Dock's orientation,
autohide and tile size. Other harnesses change both between runs. Windows are
placed relative to the main display's visible frame as measured then, and the
second-display window in the middle of whichever display is not the main one.
A check refuses to compare recordings from different display sets, and prints
a note when only the Dock differs (nothing here reads geometry). A run after
which `vm-exec` reports rift not running, or during which rift's pid changed,
is a failed run and never becomes a baseline.

## Coverage

Catalogue entries: WL-01 (the heuristic: role, subrole, root, layer, sticky,
level, and `manage` overriding it), WL-03 (Lightroom Classic's AXDialog main
window, the narrow `manage = true` rule, and a rule added under an open window
not reaching it until the app relaunches), WL-05 (the catch-all's floating
choice; a toggle is put back by toggling), WL-06 (`only_first_window`), WL-13
(limbo is reported, and what a toggle does with an unadmitted window in front),
IC-02 (the toggle's error when the window in front is unmanaged), IC-05
(unknown keys in a rule dropped, or the reload refused when the key shares an
inline table), IC-06 (shared matcher fields are fine, whole-matcher duplicates
refuse the config), IC-09 (`is_tiled`, `min_size`), and the Window admission
section of the surface inventory: `app_id`, `app_name` (substring, either
direction, case-insensitive), `title_regex`, `title_substring`, `ax_role`,
`ax_subrole`, `workspace` (index, existing name, missing name, out of range),
`floating`, `manage` both ways, `only_first_window`,
`reapply_app_rules_on_title_change`, activation policy, and rift's own panels.

Window kinds (`fixtures/windows.json`, 36 windows in 11 processes):

- one regular app, AdmitAlpha, with one window per characteristic: standard,
  fixed size, a declared minimum size, borderless, a plain `NSPanel`, utility
  and HUD panels, a non-activating panel, floating and status levels, sticky
  (`canJoinAllSpaces`), stationary and transient collection behaviours, AX
  subrole overrides (`AXDialog`, `AXSystemDialog`, `AXFloatingWindow`,
  `AXUnknown`), an AX role override (`AXLayoutArea`/`AXFloatingWindow`, which is
  Premiere Pro's), three title-matched windows, one renamed after discovery, and
  one on the second display;
- a sheet on its parent, a child window (`addChildWindow:`) on its parent, and
  an app-modal panel, each in a process of its own (a sheet holds its parent's
  focus, focus on a child is credited to its parent, and a modal session keeps
  every other window of the app from becoming key);
- a second app (AdmitBeta), and the bare binary with no bundle id;
- an install4j-shaped app (`com.install4j.*`, its bundle path naming "IBKR
  Desktop") with a large `AXDialog` main window, which upstream v0.8.6
  special-cases;
- an accessory app, a prohibited one, and two that show their window first and
  turn regular two seconds later.

Rule forms (`fixtures/rules/*.json`, 22 fixtures): the guest's config as found
(`dev`), no rules (`none`), `app_name`, `bundle_id`, `floating_true` without a
catch-all, `title` and `title_reapply`, `role` (role and subrole without
`manage`), `manage_true`, `manage_true_tile`, `manage_narrow` (the developer's
Lightroom and Premiere rules aimed at AdmitAlpha), `manage_false`,
`only_first`, `workspace`, `workspace_out_of_range`, `unknown_keys` (`display`
and `window_tags` on their own lines), `unknown_inline`, `dup_matcher_field`,
`dup_whole`, `shared`, `name_quirks`, and `reload` (rules changed under open
windows, then the app relaunched as the control).

Real apps, under `dev` and `none`: Finder (a browser window, Get Info, Connect
to Server), System Settings, Calculator, Script Editor (its launch panel and a
new document), TextEdit's open panel and Terminal.

## What the current build does

Recorded on `0.5.10-plus.9+a51dbac1e50d.dirty`: 685 cells in five groups
(`baseline/`; MATRIX.md has every one). Where `dev` (the guest's own config)
and `none` (no rules) agree, the heuristic decided and the rules only placed the
window. No run failed an invariant.

Admission:

- **Admitted:** a root `AXWindow`/`AXStandardWindow` at layer 0, whatever else
  it is: fixed size, a declared minimum, renamed after discovery, a sheet's
  parent, from the bare binary with no bundle id. Under `dev` every one floats
  and Alt+Shift+T tiles it; under `none` every one tiles on arrival and the
  toggle floats it. So does every real-app window tried: a Finder window, Get
  Info, Connect to Server, System Settings, Calculator, Script Editor's launch
  window and a new document, TextEdit's open panel and Terminal all read as
  `AXStandardWindow` on this guest. A rule that tiles TextEdit would tile its
  open panel.
- **Turned away:** borderless (`AXUnknown`), a plain `NSPanel` (`AXDialog`),
  utility and HUD panels (`AXFloatingWindow`, layer 3), a non-activating panel
  (`AXSystemDialog`), the floating (3) and status (25) levels, sticky, every AX
  override (`AXDialog`, `AXSystemDialog`, `AXFloatingWindow`, `AXUnknown`, role
  `AXLayoutArea`), an app-modal panel (`AXDialog`), and the install4j-shaped
  `AXDialog` main window, which upstream v0.8.6 special-cases
  (`is_ibkr_desktop_dialog`).
- **Never registered** (no `WindowInfo` in the flight recorder): a sheet, and
  every window of an accessory or prohibited app. An app that shows its window
  first and turns regular two seconds later is adopted at once, and the window
  admitted.
- **Admitted but out of reach:** windows with the stationary or transient
  collection behaviour (rift checks neither), and under a broad `manage = true`
  the raised-level windows and the utility and HUD panels. rift cannot focus
  any of them, through its own focus command or when their app fronts them, so
  Alt+Shift+T never acts on one: it toggles whatever rift last focused.
- **A child window is a race.** A window attached with `addChildWindow:` is
  admitted when rift reads it before the window server reports its parent, and
  turned away when after, with the helper attaching it before it is ever shown.
  It flips between fixtures of one recording.
- **`manage = true`** admits everything the heuristic turns away except sticky
  windows (never admitted at all) and sheets (never registered).
  `manage = false` keeps the app out entirely, and the toggle then exits 1.
  Without `manage`, a role or subrole rule only places windows the heuristic
  let in.
- **The developer's narrow manage rules work as written.** Keyed on Alpha,
  Lightroom's (`ax_subrole = "AXDialog"`) and Premiere's (`ax_role =
  "AXLayoutArea"`) admit exactly those windows, floating, and the toggle tiles
  them. The Lightroom rule also lets in every other `AXDialog` the app shows: a
  plain panel and its app-modal panel, both floating, both tileable.

Rules:

- `app_name` and `app_id` rules above the catch-all tile their app; `floating =
  true` without a catch-all floats its app and leaves the rest to tile.
- `app_name` matches as a case-insensitive substring **in either direction**: a
  rule naming `AdmitAlphaXL` tiles the app `AdmitAlpha`, and `betA` tiles
  `AdmitBeta`.
- `title_regex` and `title_substring` match the title at discovery. A window
  renamed into a match afterwards keeps what it got, unless
  `reapply_app_rules_on_title_change` is on, when it tiles.
- `only_first_window` tiles the first window of each process and floats the
  rest. The check is per pid: every helper process of Alpha tiles its own
  first window.
- Shared matcher fields resolve by specificity: Alpha's and Beta's rules both
  naming `AXWindow`, above the catch-all, tile Alpha and float Beta; two
  `app_name` rules, one narrowed by a title, float the titled window and tile
  the rest.
- `workspace` by index 0, by the existing name and by a missing name all file
  the window on workspace 0 and tile it; the missing name logs nothing.
  `workspace = 1` with one workspace, and a whole matcher repeated, are refused
  with a WARN naming the rule.
- An unknown key on its own line in a `[[virtual_workspaces.app_rules]]` table
  (`display`, `window_tags`) is dropped with a WARN and the rule applies. The
  same key inside an inline table makes the reload fail to parse, and **that
  failure is silent**: no log line at all, and the old rules stay in force.
- Rules changed under open windows did nothing within three seconds of the
  reload; the relaunched app followed them at once.

Around it:

- **Alt+Shift+T with an unadmitted window in front** never acts on that window.
  When its app has an admitted window, rift credits the focus to one of them
  and toggles that one instead, exit 0: the key pressed over a managed app's
  panel, dialog, raised or sticky window tiles or floats one of the app's
  documents. When the app has none (the install4j shape, the accessory app,
  `manage = false`) it exits 1, "the focused window is not managed, so the
  command did nothing".
- **A config with no catch-all reaches other apps' windows.** In one recording,
  `none` tiled two Safari windows and a TextEdit window belonging to another
  harness, with no toggle: rift applies rules again whenever it next
  inventories an app's windows. The run put them back, and now checks for this
  after every fixture.
- **rift's own windows** (one overlay panel at layer 25 on this guest) are
  never admitted. Turning `ui.menu_bar` on, which `none` does, added no window
  under rift's pid in the fixture's time.
- **`min_size` is not reported** for a window declaring a 900x600 content
  minimum: the window server does not pass AppKit's minimum on, and the window
  was never squeezed for rift to learn one.
- **Open question:** the window opened in the middle of the virtual display
  was listed under the main display's desktop in every fixture of the baseline,
  and under the virtual display's in one earlier recording. Cells now record
  the window server's bounds, to tell macOS moving it from rift filing it under
  the wrong desktop.

Read against upstream v0.8.6's source, three of these are where the merge will
show up first: its `is_ax_transient` vetoes any role but `AXWindow` even under
`manage = true` (Premiere's rule, `manage_narrow alpha:ax_layout_area`, a
guarded cell); its `AppWorkspaceRule` has no `only_first_window` (a guarded key
the developer's config uses five times); and it re-applies rules when a reload
changes them (`reload`).

## Deliberately not covered

- **Lifecycle transitions** (a window minimised, ordered out, closed, its
  subrole flipping under a modal, native tabs, a relaunch) belong to the
  `window-lifecycle` harness, and **config parsing** to `config-compat`. This
  harness only installs configs to see what their rules do to windows; the
  three refused fixtures are here because a refusal is what those rules do.
- **A workspace index above 0.** The guest runs one workspace per desktop.
  Raising `default_workspace_count` in a fixture adds a workspace to every
  desktop, and lowering it again never removes them before a restart, so the
  guest would be left changed. Index 0, the existing name, a missing name and
  the out-of-range refusal are covered.
- **WL-02**, re-judging a rejected window when it comes to the front, needs a
  window whose shape changes between discovery and fronting; nothing here does
  that.
- **Hotkeys.** Alt+Shift+T is driven as `execute window toggle-float`, the
  command the key sends; the key path itself is the config harness's.
- `position`, `size` and `focus` rule effects.

## False failures in this area

- **"This app won't tile" is usually not admission.** A deactivated desktop
  (`active_space_ids` empty), an app rift never adopted (`query
  applications`), or a window in limbo all look the same from outside. The run
  records `limbo` separately and the helper apps are always freshly launched.
- **A config hot reload does not re-judge open windows**, but the next
  inventory of their app does. Rules apply at discovery, at space activation
  and whenever rift inventories an app's windows again, so a rule added under
  an open window takes effect at some later moment nothing here controls
  (WL-03 says a restart). Every fixture therefore launches its windows after
  the reload has been confirmed, `reload` measures the open window three
  seconds after the reload, and every fixture puts back other apps' windows a
  rule-less config reached.
- **Panels hide while their app is inactive** (`hidesOnDeactivate`), and a
  hidden window is never registered. The helper keeps them up; a real app's
  utility panel may not be.
- **An open panel is the app's own window here.** On macOS 27.2 TextEdit's
  open panel, and Script Editor's launch window, are standard windows owned by
  the app, so rift admits them. The harness also collects windows of the `Open
  and Save Panel Service` process in case another macOS hosts the panel
  there.
- **The helper's AX overrides must reach rift**, or a cell tests nothing. The
  run reads back what rift saw and fails on a mismatch (`fidelity`).
- **App minimum sizes** overflow slots when many windows tile (`none` tiles
  about ten); admission and state do not depend on geometry, and this harness
  reads no geometry.
- **A toggle with an unadmitted window in front acts on another window** of the
  same app when the app has an admitted one (focus is credited to it), and is
  refused (exit 1) only when it has none. Pressed while another app is in front
  it would toggle that app's window, so the run never presses it unless the
  window server says the helper is in front, and it compares every window's
  state before and after. Which sibling the toggle lands on depends on frames,
  so only how many of the harness's own windows changed is compared.
- **Stationary and transient windows cannot be focused**, so their toggles land
  wherever rift's focus happens to be (`fixtures/unstable.json`).

## Running it

The helper is built in the guest, into `~/rift-harness/bin/admitapp`. A run
builds it itself whenever the pushed `admitapp.m` differs from the one it last
built (the hash is kept in `~/rift-harness/admission-rules/admitapp.sha256`),
and assembles the app bundles around a copy of it in
`~/rift-harness/admission-rules/apps/`. By hand, after any `vm-exec --push` of
this directory:

```bash
scripts/vm-ssh 'clang -fobjc-arc -framework Cocoa -o ~/rift-harness/bin/admitapp \
    ~/rift-harness/harness/admission-rules/admitapp.m'
```

From the host the groups go in three locked `vm-exec` runs: `core`, then
`manage` with `real`, then `rules` with `config` (`BATCHES` in run.py). The
host runs a copy of `scripts/vm-exec` taken at the start, because bash reads a
script as it runs it, and an edit to `vm-exec` while a run was waiting or
running has twice killed that run's end-of-run health check with a syntax
error. `HX_LOCK_WAIT` (14400 s by default) is how long a batch queues:

```bash
harness/admission-rules/run.py --list
harness/admission-rules/run.py --baseline                 # every group, into baseline/<rift --version>/
harness/admission-rules/run.py --baseline --groups core   # one locked run of the groups named
harness/admission-rules/run.py --check                    # every group against the newest baseline
harness/admission-rules/run.py --selftest                 # offline: mutations of the baseline must be caught
harness/admission-rules/run.py --selftest --live          # and wrong expectations must fail in the guest
harness/admission-rules/run.py --baseline --selftest-first  # the live selftest inside the first group's lock
```

The guest's lock is shared by every harness and queues in arrival order, and
on the day this was written a batch waited over an hour for it.
`--selftest-first` spends thirty seconds of the first batch's lock on the live
selftest instead of an acquisition of its own, and a group whose selftest fails
is a failed run.

Or the lead's form, one locked run for one or more groups (`--group
manage,real`); `--check` there compares with the baseline pushed alongside, and
a saved log can be recorded afterwards:

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/admission-rules \
    harness/admission-rules/run.py --record --group core > core.log
harness/admission-rules/run.py --ingest core.log            # record it as a baseline
harness/admission-rules/run.py --ingest core.log --check    # or compare it
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/admission-rules \
    harness/admission-rules/run.py --check --group core
```

Exit status: 0 clean; 1 a regression, or a run that failed its own invariants
(a helper override rift did not see, rift admitting its own window, another
app's window left changed, a fixture that raised, the live selftest failing,
rift's pid changing mid-run, or `vm-exec` reporting rift not running after it);
2 the harness could not run; 3 **the config could not be restored**, with the
backup's path printed. The last twenty backups stay in
`~/rift-harness/admission-rules/config-backups/`, and a run that finds a
fixture installed by a run that died puts that run's backup back first.

Run time on this guest: `core` 322 s (with the live selftest; dev and none
about 110 s each with every toggle, manage_narrow 80 s), `manage` 216 s, `real`
91 s, `rules` 170 s, `config` 118 s. So the three locked runs take about 5.5,
5 and 5 minutes, plus the queue. A locked run is held under ten minutes by one deadline
(`ADMISSION_BUDGET_S`, 540 s by default, shared by the groups in it): past it no
further fixture starts and toggles are skipped, the restore always runs, and a
group cut short is a failed run, never a baseline.

## Reading a check

Every difference from the baseline is printed as a finding, never a diff dump.
One that matches a rule in `fixtures/guards.json` is a REGRESSION: the
developer's config no longer managing a window it managed, the catch-all no
longer floating, Alt+Shift+T no longer tiling, the Lightroom or Premiere rule
shapes no longer admitting, `only_first_window` changing what it tiles or
vanishing as a key, `manage = false` leaking, shared matchers resolving
differently, sheets, panels and raised windows newly admitted, or rift
admitting its own window. A change in a cell `fixtures/unstable.json` lists
(with the evidence that it flips between runs of one build) is always a REVIEW
marked as known to vary. Anything else is a REVIEW: a change the merge may
well have made on purpose (upstream re-applies rules on reload, vetoes
`AXSystemDialog` and non-`AXWindow` roles under `manage = true`, and knows
`window_tags`), which still needs a reason. A comparison across different
display sets is refused.

## Files

- `admitapp.m`: the helper (clang line at the top): `run <spec.json>`,
  `bundle`, `list`, `front`, `screens`.
- `run.py`: host driver, guest runner, comparison and both selftests.
- `fixtures/windows.json`: the helper processes and their windows.
- `fixtures/rules/*.json`: one rule form each, rendered into the guest's config.
- `fixtures/guards.json`: which differences are regressions, and why.
- `fixtures/unstable.json`: cells known to vary between runs of one build.
- `baseline/<rift --version>/<group>.json` and `MATRIX.md`: the recordings.
