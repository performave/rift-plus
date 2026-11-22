# focus-warps

Which window and which app end up focused, and where the pointer ends up,
after every kind of activation rift has an opinion on: cmd-tab, a click, a
key straight after a click, `open -a`, a Dock tile, rift's own focus commands,
desktop switches rift makes and switches macOS makes, `--follow` moves, a
window closing, a sheet or a dialog opening, and focus following the mouse.
Harness idea 11 in [docs/regression-catalogue.md](../../docs/regression-catalogue.md)
("Focus and pointer warps"), catalogue area FO.

Upstream v0.8.6 reworked exactly this ground (focus follows mouse disabled
around dialogs, popups and sheets; the raise manager; popup focus theft;
focus paths across displays; focus after a window closes), so the harness
records what the current build does and says, after the merge, exactly what
changed.

## What it covers

Every scenario starts from the same arrangement, **home**: TextEdit documents
`doc1` and `doc2` and one Safari window `S1` tiled on the built-in display's
first desktop **B1**, a third document `doc3` tiled on the probe display's
desktop **P1** (the probe is to the left; the Dock is on its left edge), the
built-in's second desktop **B2** empty, and the developer's focus settings.
A scenario acts, reads, acts again, and is put back.

After each act it reads, from the system: the frontmost app (`lsappinfo
front`), the window the app calls focused (the accessibility API) and the
pointer; and from rift: the window `query windows` reports focused, and every
`warp` and `raise` act in a trace recorded around the scenario. Everything is
named by role (`doc2`, `S1`, `B2`, `centre:S1`, `display-centre:builtin`,
`unmoved`), never by id.

| scenario | group | catalogue | what it does |
|---|---|---|---|
| `cmd-tab` | activation | FO-10 | Cmd-Tab back to Safari: warp to S1 |
| `click-no-warp` | activation | FO-10 | click inside doc2: focus, no warp (click grace) |
| `click-then-key` | activation | FO-10 | click into doc1, cmd-tab at once: warps; the gap is measured from the trace |
| `open-a` | activation | FO-10 | `open -a Safari`, pointer on the probe: warp to S1 |
| `dock-click` | activation | FO-11 | another app's tile, the front app's own tile, a folder stack |
| `command-focus` | activation | FO-10 | `window focus` onto doc1 |
| `mouse-follows-focus-off` | activation | FO-10 | the setting off: no warp after a command or cmd-tab |
| `warp-blacklist` | activation | FO-12 | Safari blacklisted: no warp after a command, `move-node` or cmd-tab; an unlisted app warps; `focus_display` is not gated |
| `mouse-hides-on-focus` | activation | FO-10 | the setting on: the warp still happens; cursor visibility recorded, not judged |
| `move-mouse-to-display` | activation | inventory | `display move-mouse-to-index 1` and `0` |
| `directional-focus` | displays | FO-17 | `window focus` right/left, left off the edge with `layout.move_across_displays` off and on |
| `next-prev` | displays | FO-17 | `window next` ×3, `window prev` |
| `display-focus` | displays | FO-13, FO-16 | `display focus` left, right, up |
| `display-focus-fullscreen` | displays | FO-13 | S1 natively fullscreen; `display focus` onto it and off it |
| `workspaces` | displays | FO-05, FO-07, inventory | a second workspace: send doc2 away (focus to the one used before), switch, `--follow` back; S1 there and Safari activated, without and with `auto_focus_blacklist` |
| `switch-other-display-empty` | spaces | FO-02 | from the probe, `space switch-to` the built-in's empty B2: warp to its centre |
| `switch-other-display-window` | spaces | FO-02, FO-04 | B2 holding doc2, from the probe; then `--follow` back |
| `switch-already-shown` | spaces | FO-03 | from the probe, switch to B1, already shown |
| `switch-under-pointer` | spaces | FO-02 | switch the display under the pointer: left to macOS |
| `move-follow-same-display` | spaces | FO-04 | `space move-window B2 --follow` and back |
| `move-follow-other-display` | spaces | FO-02, FO-04 | the same from the probe onto the built-in, and back |
| `macos-switch` | spaces | FO-02 | Ctrl-Right/Ctrl-Left posted as keys: macOS's own switch |
| `activation-across-desktops` | spaces | FO-01, FO-11, FO-10, FO-09 | S1 alone on B2; Safari's Dock tile ×3, `open -a Safari` ×2, and Safari quit and launched from its tile ×2 (its window then one rift has never seen when macOS switches desktops: the race); each trial traced and kept |
| `close-last-window` | lifecycle | FO-08 | Preview's only window closed: focus and pointer back to doc1 |
| `minimise-last-window` | lifecycle | FO-08 | the same window minimised: nothing handed back |
| `close-one-of-two` | lifecycle | FO-08 | a fourth TextEdit document closed: left to macOS |
| `close-in-stack` | lifecycle | FO-08 | three documents stacked on B2; middle, last, only one closed |
| `child-sheet` | lifecycle | FO-14 | B1 stacked; the print sheet on the document not first in the stack |
| `dialog-and-new-window` | lifecycle | FO-15, FO-09 | Safari's Open dialog; a fresh Cmd-N document (N1) focused before rift discovers it: never a sibling, and warped to once known |
| `focus-follows-mouse` | lifecycle | FO-10, inventory | the setting on: glide over each tile and onto the probe, then with a sheet, a context menu and a dialog open |

`python3 harness/focus-warps/run.py list` prints the same with guarantee
counts.

**Config toggled inside the run, and restored:** `mouse_follows_focus`,
`mouse_follows_focus_blacklist` (fork-only), `focus_follows_mouse`,
`mouse_hides_on_focus`, `auto_focus_blacklist`,
`layout.move_across_displays`. Each scenario puts back what it changed even
when it fails; the run puts back whatever values it found when it started,
and fails loudly (exit 3, `RESTORE FAILED`) if it could not.

`follow_space_switch_across_displays` is not a setting: it is the reactor
function behind FO-01 and FO-02, gated by `mouse_follows_focus`. It is
exercised by the `spaces` group. The fork's only pointer warp between
displays that is not a focus change is `display move-mouse-to-index` /
`move-mouse-to-uuid`, covered by `move-mouse-to-display`.

## What it does not cover

- **Hotkey delivery** (that a key press reaches rift as a command) is the
  `hotkeys-input` harness. Here every rift action is a CLI command; the keys
  posted are macOS's own (cmd-tab, Ctrl-arrows, Cmd-W/-P/-O/-M/-N, Escape).
- **Space command semantics** (which desktop an index names, create,
  destroy) are `space-workspace`'s; this harness only asks where focus and the
  pointer land after a switch. **Window placement across displays** is
  `multi-display-static`'s.
- **FO-06** (a floating window's focus history) is not driven: every home
  window is tiled. **FO-16** has no scenario of its own; instead every step of
  every scenario is judged by an agreement guarantee (rift's focused window is
  the app's key window), which is how its failure was found. FO-09 is covered
  through a fresh window from the keyboard (`dialog-and-new-window`) and a
  relaunch (`activation-across-desktops`), not the Finder double-click of its
  symptom.
- **Trackpad gestures.** The guest has no multitouch device; desktop switches
  are rift's (`space switch-to`) or macOS's keyboard shortcut.
- **The Dock-activation race (FO-01) cannot be forced.** It depends on the
  desktop change beating the window's record by 32 to 137 ms; the scenario
  activates Safari seven times (three Dock clicks, two `open -a`, two launches
  from the Dock after a quit), records each as a trace, and judges every
  trial. A build without the fix fails only on the trials where macOS wins.
  The launch variant was meant to give macOS a window rift has never seen;
  in this guest Safari restores it onto the shown desktop, so no switch
  happens there.

## Running it

One group per locked run. Each takes 1.5 to 2.5 minutes of guest time
(activation 94 s, spaces 93 s, displays 97 s, lifecycle 136 s, setup about
20 s of that), well inside the ten-minute limit:

```bash
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/focus-warps harness/focus-warps/run.py --baseline --group activation
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/focus-warps harness/focus-warps/run.py --baseline --group displays
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/focus-warps harness/focus-warps/run.py --baseline --group spaces
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/focus-warps harness/focus-warps/run.py --baseline --group lifecycle
python3 harness/focus-warps/run.py fetch          # on the host: baseline/<version>/, traces/
```

After the merge, `--check --group <g>` in place of `--baseline` compares the
running build with the newest baseline (or `--against <dir>`), prints every
difference as a finding and exits 1 on a regression. `--only a,b` narrows a
run to named scenarios. `FW_BUDGET=<s>` changes the per-run scenario budget
(420 s); scenarios past it are reported `budget`, never silently dropped.

- `python3 harness/focus-warps/run.py --selftest` (host, a second): every
  comparison op fails where it should; every scenario's guarantees fail on
  nothing observed; against each recorded baseline, a wrong observation
  breaks the guarantee guarding it and `compare()` reports a regression; a
  missing or errored scenario fails; a difference nothing guards is a change
  to review; runs on other display sizes are refused.
- **The live proof.** Every full run of the `activation` group (`--baseline`
  or `--check`, without `--only`) ends by running `cmd-tab` again with
  `mouse_follows_focus` turned off underneath it: the warp guarantee must
  fail, and `compare()` against the clean run of the same sitting (baseline)
  or against the stored baseline (check) must call it a regression, while the
  clean run passes. The run fails if any of the four proofs does not hold;
  they are stored in the run as `live_proof`. `... run.py --selftest --live`
  (guest, about two minutes) runs the same proof on its own.
- `python3 harness/focus-warps/run.py --check-file F` judges a fetched run
  (`.runs/`) on the host.

### Findings

| severity | meaning |
|---|---|
| `FAIL` | a guarantee that held in the baseline fails; a scenario that ran there could not run here (an error, a vacuous run, or a budget cut); a new guarantee fails |
| `REVIEW` | any other observed difference, and a known failure that now holds |
| `NOTE` | a known failure still failing; volatile readings (`raises`, `decisions`, `cursor_visible`, `ax_element`, `seq`) |

Every run carries `harness_rev`, a hash of `run.py`, `fw-ax.js` and
`fw-probe.m`. Against a baseline recorded by another revision, a reading the
baseline never took is a `NOTE` and a newly added guarantee that fails is a
`REVIEW`, since both are the harness's doing; re-record the baseline after
changing the harness. All four committed baselines are revision
`8a4fa2d16115`.

## The current build (baseline `0.5.10-plus.9+a51dbac1e50d.dirty`)

What `main` at `a51dbac` does, as the baseline records it. Guarantees that
fail here are recorded as known failures: `--check` lists them as `NOTE`
while they still fail and as `REVIEW` ("now holds") if the merged build
fixes them; it fails only on a guarantee that held here.

### Found: rift's focus and the app's key window part after a Dock click (FO-16)

`dock-click`, steps `other` and `same`, in all four activation runs of
2026-11-22 (05:50, 11:17, the 11:19 check, 11:26). Safari in front, TextEdit's documents on both displays (doc1 and
doc2 on the built-in, doc3 on the probe), doc2 the last TextEdit window rift
focused. A click on TextEdit's Dock tile brings TextEdit forward, and then:

- TextEdit's own `AXFocusedWindow` and `AXMainWindow` are **doc3**, on the
  probe;
- rift's `query windows` reports **doc2** focused, and rift warps the pointer
  to doc2's centre on the built-in (`warp` at 231 ms after the click, right
  behind `ApplicationMainWindowChanged`);
- clicking the tile again (the app already in front) warps to doc2 again.

So the keyboard is on one display and the pointer and rift's focused-window
commands on the other: FO-16's "focused-window commands are one click behind",
for an activation rather than a click. Every step of every scenario now
carries an extra guarantee, `<step>-agrees` (FO-16): rift's focused window is
the window the app has key, whenever that is one of the run's windows. These
two steps fail it on this build. Their traces are kept for replay
(`traces/dock-click-other.trace`, `-same.trace`, with specs whose
`expected_acts` name the app's key window).

### Also found

- **A stray warp to the probe's window.** Four times in twelve runs with
  per-step traces (`mouse-hides-on-focus` in two of three activation runs;
  `move-follow-same-display` and `switch-other-display-window` follow-back in
  one of three spaces runs each), a focus change aimed at a window on the
  built-in first warped the pointer to **doc3's centre on the probe**, 30 to
  90 ms after the act and right behind `ApplicationMainWindowChanged`, then
  to the real target. The user would see
  the pointer flick across displays and back. It is intermittent (two runs of
  the same step disagree), which is why `warps` lists are compared as
  `REVIEW`, never guarded; it looks like the same TextEdit main-window flip to
  doc3 as the FO-16 finding.
- **A window on a second workspace stays parked after the switch.** In
  `workspaces`, after `workspace switch 1`, and after `open -a Safari`
  auto-switches to the workspace holding S1, rift reports the window focused
  (TextEdit and Safari agree) while it is still parked in the display's
  corner, where rift hides an inactive workspace's windows (frame at
  2146,1136, half a second after things settled), in all three runs. The
  developer's config has one workspace per desktop, so a runtime-created
  workspace is the only way here; guarded as `ws-switch-visible` and
  `ws-activate-visible` (known failures).
- **No warp after `workspace move-window --follow`.** The pointer sat in the
  5 px gap between doc1 and doc2 and stayed there (`ws-follow-warp`, known
  failure). FO-10 says workspace-switch warps are deferred, not dropped.
- **Arrival warps aim at the frame before the arrange.** After `space
  switch-to` onto a desktop holding the window, `space move-window --follow`
  and the first Dock activation onto B2, the pointer lands inside the window
  but off its centre: rift warps to where the window was before it is laid
  out on the new desktop. Guarantees accept the window's centre or inside;
  `pointer` records which, so a change after the merge shows as `REVIEW`.
- **focus_follows_mouse takes focus from an open sheet and from a dialog.**
  With the print sheet open on doc1, gliding over S1 brings Safari forward;
  with Safari's Open dialog up, gliding over doc2 brings TextEdit forward.
  Upstream v0.8.6 disables focus-follows-mouse around both, so these two known
  failures (`ffm-sheet`, `ffm-dialog`) are expected to turn into "now holds".
  A context menu does suspend it, and it resumes when the menu closes.
- **focus_follows_mouse and mouse_follows_focus fight over a glide.** Gliding
  from S1 to doc1 across doc2 made rift warp to doc2's centre and back to
  doc1's: the focus change for a window the pointer has already left is
  followed by a warp to it.

### Verdicts by group

On `0.5.10-plus.9+a51dbac1e50d.dirty`, guest macOS 27.2, built-in 2147x1168
and probe 1920x1080 (left), recorded 2026-11-22.

| group | scenarios | guarantees held | known failures | run time |
|---|---|---|---|---|
| activation | 10 | 55 of 57 | FO-16 agreement on both Dock-click steps | 94 s |
| displays | 5 | 44 of 47 | `workspaces`: parked window ×2, no `--follow` warp | 97 s |
| spaces | 8 | 79 of 79 | none | 93 s |
| lifecycle | 7 | 50 of 52 | focus-follows-mouse over a sheet and over a dialog | 136 s |

The activation baseline's `live_proof` holds all four proofs.

Per entry, as observed:

- **FO-01** holds in every trial: three Dock activations and two `open -a`
  onto S1 on the hidden desktop B2, with B1's doc1 in front and the pointer
  outside the built-in. macOS switched to B2 each time, rift kept Safari in
  front and focused S1, and raised nothing of B1's. The race did not show on
  this build (the fix is in it). The relaunch variant could not force the
  race: Safari restored S1 onto the shown desktop both times, so no desktop
  switch happened; it is recorded as such (`launch<N>.s1_on`).
- **FO-02, FO-03, FO-04**: hold, with arrival warps off-centre (above). An
  empty desktop gets the display-centre warp, but the frontmost app does not
  change (TextEdit and doc3 keep focus on the probe).
- **FO-05**: sending the focused window to another workspace lands on the one
  used before it; the `--follow` warp is missing (above).
- **FO-08** holds: Preview's last window closed hands focus and the pointer to
  doc1; minimising hands nothing back; closing one of TextEdit's windows
  leaves macOS's pick; in a stack, closing the middle member focuses the one
  before it, and closing the desktop's last window sends focus (and the
  pointer) to doc3 on the probe.
- **FO-09** holds: a fresh Cmd-N document is focused and warped to once rift
  knows it.
- **FO-10** holds: cmd-tab, `open -a`, rift commands warp; a click does not; a
  key 0.15 to 0.25 s after a click does (the gap is measured and must be under
  0.5 s, else the scenario reports itself vacuous); off and blacklisted, no
  warp.
- **FO-11**: another app's tile and the front app's own tile both warp to
  TextEdit's window as rift sees it (doc2, see FO-16). This guest's Downloads
  tile opens a Finder window rather than a stack, even with a file in it;
  rift warps to that window. The guarantee about stacks is judged only when a
  stack opens, so it is not exercised here.
- **FO-12** holds in full, `move-node` included; `focus_display` still warps
  onto a blacklisted app.
- **FO-13** holds, the native-fullscreen case included.
- **FO-14** holds: with doc1, doc2 and S1 in one stack and the print sheet on
  doc2 (not first in the stack), rift credits doc2, and doc2 is what comes
  back after cmd-tab away and back.
- **FO-15** holds: Safari's Open dialog (`AXWindow/AXDialog`) leaves rift on
  S1; a new document is never reported as a sibling.
- **FO-16**: fails on the Dock click (above); holds everywhere else it is
  judged.
- **FO-17** holds: focus stops at the display's edge with
  `move_across_displays` off and crosses with it on.
- **`display move-mouse-to-index`** counts displays left to right and also
  focuses the target display's last window.

A same-sitting `--check` of activation and of spaces (against the previous
revision of these baselines) found no regressions. Their changes to review
were a reading added between the two runs, and the stray doc3 warp, which
also made `switch-other-display-window`'s `follow-back` warps differ. Expect
`warps` lists to differ now and then between runs of the same build; the
guarantees do not depend on them.

## How it reads the guest

- **`fw-probe`** (`fw-probe.m`, built in the guest into
  `~/rift-harness/bin/fw-probe` at the start of each run when its source has
  changed): the pointer (`CGEventCreate(NULL)`), the frontmost app
  (NSWorkspace), on-screen windows. Needs no grant; polled while focus
  settles.
- **`fw-ax.js`** under `/usr/bin/osascript -l JavaScript`: the app's focused
  and main window, the window holding the focused element, sheets, the Dock's
  tiles and their frames, and *every key and click the harness posts*
  (FlagsChanged around each modifier, so cmd-tab commits on Command's
  release). The guest grants Accessibility per binary path, and a binary
  built for this harness has none: AX refuses it and CGEventPost drops its
  events without an error. `osascript` has the grant, and JXA reaches the AX
  and CoreGraphics C APIs through its bridge without an Apple Event, which is
  what hangs in a LaunchAgent. If the lead grants Accessibility to
  `~/rift-harness/bin/fw-probe`, nothing changes; the harness does not need it.
- **Traces.** Each step (one act and its reading) runs inside its own `rift
  execute trace start/stop`, so every `Act` line in the file is the act's:
  warps (target point), raises (window ids), and the focus decisions
  `focus_sent_window` and `retake_focus_for_sent_window`. Its `Ev` lines give
  the timing (`click-then-key` measures the click-to-warp gap and reports
  itself vacuous if it was outside the 500 ms grace). A first version kept
  one trace per scenario and sliced it by wall clock. The recorder's clock
  starts a little after `trace start` returns, so a step was charged with
  the next one's warps. The race trials and the two FO-16 Dock-click steps
  are kept for the trace replay harness.
- **Settling.** No fixed sleeps: after each act it polls until the frontmost
  app, rift's focus and the pointer have been still for half a second (four
  seconds at most), with a longer floor where the guarantee is that nothing
  moves (a held warp lands up to a second late, FO-09).

## Traces for the replay harness

`traces/activation-across-desktops-{dock1,dock2,dock3,open1,open2,launch1,launch2}.trace`
(FO-01) and `traces/dock-click-{other,same}.trace` (the FO-16 finding), each
with a `.spec.json`: the flow, the run's window names with their `pid:idx`
and window-server ids, the outcome as observed (`rift_focus`, `ax_focus`,
`agrees`, `pointer`, `warps`, `raises`), the acts recorded (time from the
act, kind, detail), the reactor events with their offsets, and the acts a
correct build makes (`expected_acts`: a warp within 4 px of the centre of the
window the app has key, and focus on it; for the activation trials, no raise
of doc1 or doc2). On this build the two Dock-click specs therefore describe
what the build does *not* do: rift warps to and focuses doc2 while TextEdit's
key window is doc3. They are recorded by `--baseline` only, about 820 KB in
all, and are not wired into `harness/trace-golden` or `tests/traces/`; that
is the lead's call.

## False failures in this area

- **A display showing native fullscreen reads `space: null`**, as `shown`
  `builtin=fullscreen`. Setup quits TextEdit, Safari and Preview, which takes
  their fullscreen spaces with them, and relaunches them with `open -F` so
  they restore nothing; a display still fullscreen after that is some other
  app, and the run refuses to start.
- **Unfiltered `query windows` is one display's desktop.** The harness asks
  per desktop (B1, B2, P1).
- **`window focus` needs `--window-id`**, and the harness passes the
  window-server id as well.
- **A window that fills its display has the display's centre for its own.**
  doc3 tiled alone on the probe is centred where the probe is, so "warped to
  doc3" and "warped to the probe's centre" are one point. Each reading records
  `pointer` (window centres first, on-screen windows only) and, separately,
  `at_display_centre`; guarantees about a display's centre use the latter.
- **rift dead before the run.** Another harness can crash it (one did at
  02:12 on 2026-11-22: `bsp.rs:2167`, "BSP layout contains a node without
  metadata", after `consume-or-expel-window`), and its LaunchAgent does not
  restart it. vm-exec now revives it before a run; setup also waits for it and
  starts the `rift-harness` job if it is still down, and re-attaches the probe
  display (`vdisp`) if a churn run left it detached, both listed as
  `residue:`. rift dying *during* a run ends the group with `home lost: rift
  stopped answering`, quotes the panic from `/tmp/rift.err`, and teardown
  starts it again so the guest is left usable.
- **The pointer already inside the target suppresses the warp by design**
  (FO-10). Every act parks the pointer off-centre and outside the target
  first; `unmoved` means it is still exactly where it was parked.
- **A focus change within 500 ms of a click does not warp, by design.**
  `click-no-warp` relies on it; `click-then-key` would pass vacuously outside
  it, so it measures the gap.
- **An empty Dock folder does not open as a stack.** A click on an empty
  Downloads tile opens the folder in a Finder window: a real focus change,
  which warps like any Dock click. FO-11's "folder stacks do not warp" is
  about the stack, so `dock-click` puts one file in `~/Downloads` for the
  click (removed after it) and closes any Finder window it opened.
- **`display move-mouse-to-index` counts displays left to right**
  (`screens_in_physical_order`), not in `query displays` order: index 0 is
  the probe here. It also focuses the target display's last-used window.
- **`delay()` under osascript in the guest sleeps three to four times what it
  is asked** (16 ms measured 50 to 70 ms under load). Nothing is timed by it;
  gaps that matter are read from the trace.
- **Safari's window title is the page's.** The AX reading is matched to the
  run's windows by title and, when titles tie, by frame.
- **Residue from other runs** (a split ratio, a stacked desktop, a second
  workspace, a config value, an app left running) is put right before the
  first scenario and listed as `residue:` in the log; between scenarios the
  home is checked and repaired, and a scenario that finds it beyond repair
  reports `home lost` rather than measuring the wrong arrangement.
- **The guest's display follows the host's VM window.** The run records both
  displays' bounds and `--check` refuses a baseline taken at other sizes.

## Files

```
README.md          this
run.py             entry point (guest: --baseline/--check/--selftest --live; host: fetch, --selftest, --check-file, list)
fw-probe.m         the fast reader, built in the guest into ~/rift-harness/bin/fw-probe
fw-ax.js           AX readings and posted input, under osascript
baseline/0.5.10-plus.9+a51dbac1e50d.dirty/{activation,displays,spaces,lifecycle}.json
traces/            kept traces with their .spec.json
.gitignore         keeps .runs/ (fetched runs, for reading on the host) out of git
```

In the guest the harness writes to `~/rift-harness/focus-warps/`: `runs/`
(every run), `baseline/` (what `fetch` pulls), `traces/` (one per step, the
last run's) and `keep/` (the kept traces).
