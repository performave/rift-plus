# trace-golden

Golden trajectories for the trace replay harness. Every recorded trace is
replayed through this build's reactor, and what it did — every frame it wrote,
in order, every change of a window's place, every invariant verdict, and the
point where the replay parted from the live recording — is kept as a baseline.
After the upstream merge the same traces are replayed through the merged build
and compared, finding by finding.

Two halves:

- **Host, cargo.** A golden mode for the replay test, switched by an
  environment variable so the CLI does not change:
  `src/actor/reactor/replay_golden.rs`, declared by one `mod` line appended to
  `replay.rs`. Nothing else in `replay.rs` or `tests.rs` is touched, and with
  the variable unset the new test returns at once. `run.py` wraps it.
- **VM.** `record.py` records ordinary flows in the guest, one short trace
  each, to grow the corpus past the seven fixtures in `tests/traces/`. Those
  were recorded to chase drag and display bugs on older builds and part from
  their recordings within their first three writes; the VM corpus, recorded
  on the build under test, mostly never does.

## What it covers, and what it does not

It covers **the reactor's decisions given a fixed history of events**: which
window gets which frame, when, in answer to which event; whether a window is
tiled, floating, or in which desktop's tree after each event; whether the five
replay invariants hold (no write during a drag, no empty frame, one place per
window, no display bounce, no uncommanded float move); and whether the trace
still loads at all.

It does not cover, by construction:

- **Anything after the divergence point** — see the next section.
- **The other threads.** Only the reactor is replayed. App actors, the event
  tap and the window-notify thread reach it through recorded events, so input
  handling (`src/actor/input.rs`), AX enumeration and the scripting addition
  are not re-run.
- **Focus and raise order.** The report holds frame writes and placement. A
  focus move that writes nothing leaves only the request counts to compare
  (`focus-moves` is in the corpus for its writes, and for the day the report
  grows a focus trajectory).
- **Geometry as the window server shows it.** These are the frames rift asked
  for. Whether an app honoured them is the VM harnesses' business.
- **Code reached only through IPC queries.** The replay never asks the
  reactor for `query layout` or the menu-bar snapshot; the panic noted under
  *Findings* lives there and replays clean.

## Replay is open-loop: the divergence point is the signal

A trace records what the apps and the window server did *in reaction to what
the recording build wrote*. When a replay writes something live did not, the
recording's later answers are reactions to a run that no longer exists: a
window acknowledges a frame the replay never sent, a frame report arrives for
a layout the replay does not have. From that point nothing means anything.

`replay.rs` detects the point (`ReplayReport::diverged`): the first replay
write that matches no live write within 500 ms, the first acknowledgement of
a write the replay did not make, or a live write the replay never reproduced.
The report keeps it as `divergence: {ms, line, write, kind}`, `write` being
the index into `writes` of the first write made after the runs parted.

The check weighs every difference by where it falls relative to the
**baseline's** divergence point:

| difference | before the divergence point | after it |
|---|---|---|
| a write (window, frame ±0.5 px, or replay time) | FAIL `write-changed` | NOTE `write-changed-after-divergence` |
| a state change | FAIL `trajectory-changed` | NOTE `trajectory-changed-after-divergence` |
| a new invariant violation | FAIL `violation-new` | NOTE `after-divergence-verdicts` |
| a violation gone | REVIEW `violation-gone` | NOTE `after-divergence-verdicts` |
| the end state | FAIL `final-state-changed` if the baseline never diverged | NOTE |

and the divergence point itself:

| | |
|---|---|
| FAIL `divergence-earlier` | the build stops reproducing the recording sooner: a regression |
| FAIL `divergence-new` | the baseline reproduced the whole recording and this build does not |
| REVIEW `divergence-later`, `divergence-gone` | it reproduces more of the recording: an improvement, and still a change |

So a trace proves its prefix up to the baseline's divergence point and
nothing after it. A trace recorded *before* a fix cannot prove the fix: record
it again on the fixed build, where it should not diverge at all.

### The prelude's writes are compared apart

The replay opens with a synthetic prelude (the space snapshot, a launch per
app, the front app and the focus) that rebuilds the state live was in when
the recording began. Live made none of the writes the reactor makes while it
is rebuilt: a recording begins on a reactor already in that state. The
merged reactor arranges every desktop once at the prelude's snapshot, its
first display set, and writes every tile in place (a display-set change
forces frames); 0.5.10-plus.9's replay did that in five traces of nineteen.
The replay judges each of those writes against the header's window store as
it is made, and one that moves a window parts the runs there, which is a
`divergence-new` or `divergence-earlier` FAIL. Short of that, every prelude
write puts a window where it already was, so the check sets them aside on
both sides before comparing writes (the report keeps the prelude's lines as
`prelude`) and only notes a difference in them (NOTE `prelude-writes`). The
write counts in `write-changed` ("in order, X of the baseline's Y writes")
are counted after the prelude.

### Accepted differences

`accepted.toml` lists the differences from the baseline that are meant: a
decision of the upstream sync (`docs/upstream-sync-plan.md`, "Decisions
taken"), upstream behaviour the plan took, or a port's recorded judgement.
Each entry names a trace and what to set aside before the comparison, on one
side:

| `what` | sets aside | on |
|---|---|---|
| `writes` | the writes whose `pid:idx <- (x,y wxh)` matches `matches`, at `lines` | `side = "now"` or `"baseline"` |
| `trajectory` | the steps whose text matches, at `lines` | `side` |
| `divergence` | nothing; a divergence point whose text matches is trusted up to where it now parts, and its `divergence-earlier` or `divergence-new` is reviewed instead of failed | this run |

Every entry used is a REVIEW `accepted` with its `reason` and `by` (the
decision or port), so the difference stays in front of whoever reads the
check; whatever else differs still FAILs, since only the named writes and
steps go. An entry that matches nothing is NOTE `accepted-unused`. The file
names the baseline it was written against (`baseline = "<rev>"`); checked
against any other, as a scratch or a freshly recorded baseline is, it does
nothing and says so (NOTE `accepted-other-baseline`). Never edit a baseline
to hide a difference: record a new one, and empty this file then.

## Running it

```bash
python3 harness/trace-golden/run.py --baseline --rev 0.5.10-plus.9+a51dbac1e50d.dirty
python3 harness/trace-golden/run.py --check      # replay, compare with the newest baseline
python3 harness/trace-golden/run.py --selftest   # prove the check fails when it should
python3 harness/trace-golden/run.py --check --only xdrag3,tile-untile
python3 harness/trace-golden/run.py --check --against 0.5.10-plus.9+a51dbac1e50d.dirty
```

`run.py` prints the crate version and `git describe`, then runs

```bash
RUST_TEST_THREADS=1 RIFT_TRACE_GOLDEN=record|check|selftest \
    cargo test --locked --lib golden_trajectories -- --nocapture
```

which is the whole interface. Knobs: `RIFT_TRACE_GOLDEN_ONLY` (comma-separated
substrings of trace names), `RIFT_TRACE_GOLDEN_BASELINE` (a baseline name or
directory to check against; default the one whose `MANIFEST.json` has the
latest `recorded_at_unix`), `RIFT_TRACE_GOLDEN_REV` / `--rev` (what to name a
baseline; default `git describe --tags --always --dirty`, and the manifest
keeps `git_describe` either way), `RIFT_TRACE_GOLDEN_OUT` (record somewhere
else).

**How long:** replaying the whole corpus (19 traces, 11 MB) takes 1.5 s. A
run is cargo: 20–40 s when the test binary needs relinking, and the shared
target directory can make it wait on another build's lock. `--selftest` is
four cargo runs, a few seconds each once built.

**After the merge:** build the merged tree, `run.py --check` (it picks the
newest baseline, the one recorded on `main` before the merge), read the
findings, and once they are understood, `run.py --baseline --rev <merged
rift --version>` to record the merged build's own.

### Selftest

`--selftest` proves on real replays that the check is not vacuous:

- two replays of one trace compare clean;
- a write before the divergence point, changed, FAILs; one after it is only
  noted; one the prelude made is only noted, unless a run parts inside the
  prelude, when it FAILs again;
- a changed write accepted on both sides is for review, and an accepted
  difference that matches nothing hides nothing;
- a divergence point moved earlier FAILs, one moved later is for review, a
  divergence where the baseline had none FAILs;
- a new violation FAILs; a trace changed under its baseline FAILs;
- a config header with a key this build does not know and without one it has,
  and one binding a hotkey to a command this build lacks, both load leniently
  and replay identically;
- a window-store header that does not read is dropped and the trace replays;
- a layout header that does not load is reported as `could not load header:
  layout: …` and as nothing else, never as a divergence; a config header that
  is not a config says so; an event that no longer deserializes is dropped and
  counted;
- a report survives its own JSON; the on-disk check against a report passes,
  and fails once one trusted write in it is changed;
- end to end through cargo: a baseline recorded by one process checks clean
  from another, and fails once one trusted write in it is widened by 37 px.

The selftest itself was shown to fail: with the frame comparison blinded
(`FRAME_SLACK` 100 px), two expectations reported MISS and the test failed.

## Recording traces in the VM

```bash
HX_LOCK_WAIT=3600 scripts/vm-exec harness/trace-golden/record.py list
HX_LOCK_WAIT=3600 scripts/vm-exec harness/trace-golden/record.py tile-untile focus-moves
HX_LOCK_WAIT=3600 HX_TIMEOUT=1500 scripts/vm-exec harness/trace-golden/record.py all   # ~7 min
python3 harness/trace-golden/record.py fetch [scenario ...]    # on the host
```

`all` takes about seven minutes; the corpus was recorded in two runs of six
and seven scenarios, three and a half minutes each. Each scenario sets the
guest up outside the recording (TextEdit documents `/tmp/golden-N.txt`, tiled
into an even bsp tree), then brackets one short flow with `rift-cli execute
trace start` / `trace stop`, checking each step live: a toggle that did not
tile, a window that never minimized, a monitor that never attached fails the
scenario instead of leaving a trace that records something else. A run that
sees rift stop answering reports CRASH with the panic line from
`/tmp/rift.err`. `fetch` pulls `~/rift-harness/trace-golden/` into `traces/`,
with a `<scenario>.meta.json` beside each trace: the guest's `rift
--version`, the displays, the steps with their times, line counts, notes.

The guest runs the developer's own config: windows float until
`window toggle-float` tiles them (the Alt+Shift+T action), one virtual
workspace per desktop, `mouse_follows_focus`, `animate = false`. Three things
the recorder does so the replay stays faithful, each learnt here:

- **No stale app.** A TextEdit ended with `killall` stays in rift's app list.
  A recording begun over that record replays a second launch of the bundle
  that takes the live instance's windows out of the tree at 0 ms. The
  recorder restarts rift whenever such a record is left.
- **A fresh reactor before inventory-heavy flows** (fullscreen, minimize,
  display, join). A recorded window inventory carries live's request counter
  and topology revision and the header carries neither, so the replay
  accepts an inventory answered after the recording started only when the
  counts agree, which they are likelier to right after a restart (not
  always: see *Known gaps*).
- **The pointer and TextEdit's key window on the main display.** New windows
  open on the active display, and a scenario that strands documents on the
  probe (scrolling does) otherwise has every later document open there.

| scenario | flow |
|---|---|
| `bsp-open-close` | open and tile three documents beside a floating golden-9, close them |
| `tile-untile` | float two tiled documents out of the tree and back |
| `focus-moves` | directional focus four ways, window next/prev, layout next/prev |
| `layout-tree-ops` | move-node right/left, swap-windows, toggle-stack ×2 (bsp) |
| `layout-join-unjoin` | join-window right, unjoin |
| `layout-join-after-swap` | move-node ×2, swap-windows, join-window, unjoin: the sequence that panicked 9e62c4f |
| `layout-shape-ops` | toggle-orientation ×2, rotate 90, mirror x, resize-grow ×2, resize-shrink, balance |
| `layout-modes` | set-layout traditional (ascend, toggle-stack ×2), bsp, stack, master_stack, scrolling, floating (refused by the CLI), bsp |
| `native-fullscreen` | the green-button fullscreen of a tiled document (`dtool fullscreen`) and back |
| `minimize` | Cmd-M a tiled document, reopen it to bring it back |
| `display-attach-detach` | plug a 1920×1080 monitor of the harness's own (`mon-golden`), unplug it |
| `restart-restore` | restart rift with three tiles; the trace starts the moment the new process answers |

`restart-restore` cannot start before what it is about: a recording begins on
a running reactor, and the restore of `layout.ron` happens as the new process
discovers windows, before `trace start` can reach it (0.3 s after the
bootstrap). Its header is the restored state — worth guarding, since it must
load in the merged build — and its events are the rest of startup and a
focus move. Live writes nothing in it. The replay re-runs a restore pass over
the header's fingerprints (pending candidates are not serialized, so the
loader re-arms them), tiles one document and floats two, and parts at that
first write at 119 ms: the trace guards its header and its first 100 ms.

The run ends by putting back what it found: documents gathered to the main
display and TextEdit quit (with rift restarted to drop its record of it),
`mon-golden` detached, the probe attached if it was, bsp on the main desktop,
the pointer on the main display, rift running.

### Where the traces live

In `harness/trace-golden/traces/`, not `tests/traces/`. The golden test
replays both; `recorded_traces_replay_cleanly` replays only `tests/traces/`
and demands every trace be *loadable* (`expect("trace replays")`) and *clean*.
Kept here, a VM trace the merged build cannot load is a golden finding instead
of a panic that turns every `cargo test` red, and a fresh trace is not held to
a verdict it was not recorded for. Their replay costs about 0.2 s, paid only
when the golden test runs. A trace worth gating every `cargo test` on can be
copied into `tests/traces/` too, under another name (reports are named after
their trace).

## Cross-merge risk: the trace header

A trace starts with up to four header lines, then synthetic events that bring
a fresh reactor to the moment recording began, then the recording:

1. **The config**, JSON of the fork's `Config`:
   `{"settings":{…},"keys":[…],"key_specs":[…],"virtual_workspaces":{…}}`.
   Every settings struct is `deny_unknown_fields`, so a fork setting the merged
   build drops, or a required field it adds, fails the strict load.
2. **The layout engine snapshot**, RON of the fork's `PersistedLayout`:
   `schema_version` (2 in the five older fixtures, 3 in the rest),
   `workspace_layouts`, `floating`, `floating_positions`,
   `virtual_workspace_manager`, `space_display_map`, `display_last_space`,
   `persisted_windows`, `saved_active_space`.
3. **`Windows`**: JSON of the fork's `WindowStore` — `windows`, `app_windows`,
   `window_servers`, `workspace_windows`, `native_fullscreen_*`.
4. **`Transactions`**: JSON of `[TxSnapshotEntry {window, txid, target}]`.

then `Ev <ms> <Event JSON>` (externally tagged `Event` variants), `Sys`
(`SysLine {ms, kind, key, answer}`), `Out` (`OutLine {ms, pid, idx, frame}`)
and replay-inert `Act` lines.

**Assessment against upstream v0.8.6**, which rewrote three of the four:

- **The layout snapshot is the hard one.** Upstream is at its own schema 5,
  and *its schema 3 is not the fork's schema 3*: the fork's keys
  `workspace_layouts` by workspace id, upstream's 3+ has no `workspace_layouts`
  (layout state lives in each workspace) and rejects legacy layout state in a
  schema-3 file. Upstream still reads schema 2 through a migration, and the
  fork's schema 2 is the merge base's, so the five schema-2 fixtures have a
  chance; every schema-3 trace (both churn fixtures and the whole VM corpus)
  loads only if the merged loader keeps the fork's schema-3 reader. The same
  requirement protects every fork user's `~/.rift/layout.ron`, which is schema
  3: the numbers collide, so the merged loader has to tell the two apart by
  shape, or renumber.
- `WindowStore` (`src/model/window_store.rs`) and `tx_store.rs` were rewritten
  upstream (+1700 and +170 lines since the merge base).
- `Config` moved to `src/common/config/` with a derive crate; still
  `deny_unknown_fields`, with `binding_mode_specs` where the fork has
  `key_specs`.

**What the merged build must keep accepting** for the corpus to replay without
a converter:

- `Config` JSON with the field names above. Unknown and missing fields are
  mended by the lenient loader; a changed *type* is mended one value at a time.
- `LayoutEngine::deserialize_snapshot_from_str` reading fork schema 2 and 3
  snapshots. No leniency is possible here; this is the converter decision.
- The `Event` variants the corpus uses, by their serde names and payload
  shapes: `WindowsDiscovered`, `MouseDragged`, `WindowFrameChanged`,
  `WindowServerVisibilityChanged`, `WindowServerAppeared`,
  `WindowServerFocusChanged`, `SpaceStateChanged`, `WindowServerDestroyed`,
  `ApplicationLaunched`, `MouseUp`, `Command`, `ApplicationGloballyActivated`,
  `ApplicationGloballyDeactivated`, `ApplicationDeactivated`,
  `ApplicationActivated`, `MouseModifierDrag`, `ApplicationMainWindowChanged`,
  `RaiseCompleted`, `WindowCreated`, `MouseModifierDragBegin`,
  `WindowDestroyed`, `WindowTitleChanged`, `SystemWoke`, `WindowInvalidated`,
  `WindowMinimized`, `WindowDeminiaturized`, `ApplicationThreadTerminated`;
  and inside `Command` the reactor commands `focus_window`, `record_trace`,
  `toggle_window_floating`, `set_workspace_layout`, `move_focus`,
  `toggle_stack`, `move_node`, `next_window`, `prev_window`, `close_window`,
  `join_window`, `unjoin_windows`, `swap_windows`, `toggle_orientation`,
  `rotate`, `mirror`, `balance`, `ascend`, `resize_window_grow`,
  `resize_window_shrink`, `autosave_layout`. An event that no longer reads is
  dropped and counted, and the replay is faithful only up to the first.
- `SysLine` and `OutLine` as they are, and — for the replay to stay faithful
  rather than merely load — the same `Sys` question kinds and keys: a question
  the recording never heard is *unanswered*, answered from this machine, and
  reported.
- For the golden module to compile: `replay_trace`, `ReplayReport`'s fields,
  `ReplayWrite`, `DESERIALIZE_THREAD_HANDLE`, `legacy_windows_discovered`,
  `Config::default`, `WindowStore`, `TxSnapshotEntry`, and the text formats of
  `replay.rs`'s state-change, divergence and violation messages, which the
  report parses.

**Since sync port 4** (0.8.6-plus.1) the replay's own reader reads every one
of these traces: the fork's events are mapped onto upstream's (or, for a
modifier resize and a tile-edge drag, skipped and counted), the fork's window
store is converted, its config read leniently, and the layout snapshot's
float positions refreshed; `docs/tracing.md`, "Traces from before the merge",
lists each. The report says so: `load` is `lenient` with the config's notes,
and `skipped` counts what was left out. The loader below is what runs when
that reader still refuses a line.

**Since the trace triage** the reader also gives the fork's transaction ids
and the questions the fork never asked their merged meaning, and the
conversion of the fork's window store cannot be broken silently again:

- The fork's store is converted onto the merged store's own defaults, so a
  field a port adds to the merged store does not make the conversion fail.
  One did (port 6's ghost hold and reassert set): every fork header was then
  dropped as unreadable, the store was rebuilt from the launches with each
  window's first-seen frame, and nine traces parted at their prelude,
  writing windows where they already were. Pinned by
  `every_fixtures_fork_window_store_header_converts`; a `skipped` entry "the
  fork's window-store header" in a report is that failure.
- The fork counted transaction ids per window and the merged reactor draws
  one sequence, so a fork trace's echoes never answered the replay's writes:
  every write stayed pending, and LE-08 sent it again a second later to a
  window already there. An echo landing the frame the replay has pending is
  given its id (`fill_legacy_echo_txid`).
- Upstream tells a closed window from a hidden one by
  `app_window_suitability`, which the fork did not ask then. Once a fork
  recording has `get_window` answering `null`, that window is unsuitable too
  (`answer_suitability_once_gone`); before, every closed document stayed in
  the store as hidden.

**What the lenient loader does**, only when the strict load fails, so a trace
this build reads is never rewritten:

- config: keys this build does not know are dropped, keys it has and the
  recording lacks get this build's defaults, and failing that, recorded values
  go back to defaults one at a time, each replacement kept only if it moves
  the parse error further into the text (a key binding to a command that no
  longer exists: hotkeys are not replayed, the trace carries the commands).
  Every change lands in the report's `load.notes` and surfaces as NOTE
  `header-leniency`. A setting the merged build dropped runs at the merged
  default; if that changes behaviour, the write comparison says so.
- `Windows` and `Transactions` headers that no longer read are dropped: the
  replay builds the window store from the synthetic launch events and seeds
  transaction ids from the apps' echoes, the paths older traces take. Expect
  the divergence point to move.
- an `Ev`, `Sys` or `Out` line that no longer reads is dropped and counted.
- the layout snapshot gets no leniency: a replay from a substituted layout
  would compare nothing.

A trace that still does not load is **FAIL `load-failed`**: `could not load
header: config|layout: <reason>`, `could not load events: <reason>`, or
`could not load the replay, which panicked: <reason>` — never a divergence. If
the whole corpus fails on the same header part, the corpus needs a converter
for it, or the merged loader a compatibility path; surfacing that decision
early is what the finding is for.

## Reading a report

`baseline/<rev>/<trace>.json`, one per trace, one entry per line:

- `load`: `strict`, `lenient` (with `notes`) or `failed` (`stage`, `reason`);
- `lines`, `lines_agree`: how many lines the loader numbered, and whether this
  module's reading of every line's time agreed with every write's. When it
  does not, the loader's numbering moved and positions are compared by time;
- `prelude`: the lines of the synthetic prelude, whose writes are compared
  apart (absent from the `main` baseline, which is read with this run's);
- `divergence`: `{ms, line, write, kind, text}` or `null`, `kind` one of
  `replay-write-unmatched`, `ack-unmatched`, `live-write-unreproduced`;
- `writes`: `{ms, line, window: "pid:idx", frame: [x, y, w, h]}`. Writes caused
  by one event are sorted by window (the reactor's walk across windows is not
  behaviour); the order of writes to one window is kept. A negative size is a
  position-only write;
- `violations`, `after_divergence`: `{ms, line, invariant, window, text}`;
- `trajectory`: every change of a window's place, `{ms, line, text}`;
- `misses` (questions the recording could not answer), `drifts` (count),
  `final_windows`, `request_kinds`.

Windows are `pid:idx`, stable within a trace because the replay takes both
from the recording. Window-server and desktop ids appear only inside texts,
also from the recording, and are never compared across traces.
`MANIFEST.json` lists each trace with its FNV-1a hash; a trace whose bytes
changed under its baseline FAILs `trace-changed` instead of being compared.

## Baseline

`baseline/0.5.10-plus.9+a51dbac1e50d.dirty/`, named after the guest's `rift
--version` for this build so every harness's baseline carries one name. It
was replayed by the host's test build of the same code: `main` at `a51dbac`
plus later commits that touch only `harness/` and `build.rs`, and this
harness's own files (`git describe` at the time is in `MANIFEST.json`). The
VM traces were all recorded on that guest build, 2026-11-22. Checked clean
against itself three times, from separate processes.

| trace | from | bytes | events | writes | divergence | trusted writes | unanswered |
|---|---|---:|---:|---:|---|---:|---:|
| `bsp-open-close` | VM | 117,246 | 93 | 7 | never | 7 | 0 |
| `tile-untile` | VM | 52,095 | 46 | 10 | never | 10 | 0 |
| `focus-moves` | VM | 48,886 | 25 | 3 | never | 3 | 0 |
| `layout-tree-ops` | VM | 54,183 | 45 | 10 | never | 10 | 0 |
| `layout-join-unjoin` | VM | 35,018 | 9 | 0 | never | 0 (trajectory only) | 0 |
| `layout-join-after-swap` | VM | 50,433 | 31 | 6 | never | 6 | 0 |
| `layout-shape-ops` | VM | 81,727 | 101 | 34 | never | 34 | 0 |
| `layout-modes` | VM | 126,751 | 144 | 31 | 10244 ms, write 24, ack-unmatched | 24 | 0 |
| `native-fullscreen` | VM | 189,214 | 112 | 3 | 7753 ms, write 3, ack-unmatched | 3 | 1 |
| `minimize` | VM | 78,968 | 34 | 2 | never | 2 | 0 |
| `display-attach-detach` | VM | 100,397 | 39 | 4 | 701 ms, write 1, ack-unmatched | 1 | 0 |
| `restart-restore` | VM | 56,582 | 20 | 3 | 119 ms, write 0, replay-write-unmatched | 0 (header, 100 ms of trajectory) | 0 |
| `display_churn_abuse` | fixture | 2,395,357 | 1453 | 49 | 4356 ms, write 2, replay-write-unmatched | 2 | 99 |
| `display_churn_clamshell` | fixture | 3,879,065 | 2386 | 196 | 18160 ms, write 0, replay-write-unmatched | 0 | 177 |
| `seam_drops_after_fix` | fixture | 325,011 | 250 | 5 | 9909 ms, write 1, replay-write-unmatched | 1 | 54 |
| `seam_drops_tiled_premiere` | fixture | 810,331 | 487 | 9 | 10085 ms, write 2, ack-unmatched | 2 | 121 |
| `user_altdrag2` | fixture | 1,405,370 | 1080 | 165 | 9628 ms, write 2, replay-write-unmatched | 2 | 173 |
| `user_float` | fixture | 721,127 | 778 | 2 | 4170 ms, write 0, ack-unmatched | 0 | 42 |
| `xdrag3` | fixture | 570,828 | 777 | 11 | 1166 ms, write 2, ack-unmatched | 2 | 89 |

Every trace loads strictly and none has a violation before its divergence
point. The twelve VM traces are 970 KB and 699 events; 100 of their 113
writes are trusted, against 9 of 437 in the seven fixtures. The baseline
directory is 220 KB.

## Known gaps

- **Inventory tokens.** A recorded `WindowsDiscovered` carries live's request
  counter and topology revision, and the replay accepts one only when its own
  token agrees. Since 0.8.6-plus.1 a recording's header has an `Inventory`
  line (`next_request_id`, the requests `in_flight` and `pending`), the
  replay seeds its reactor from it, and the tokens agree for as long as the
  runs do. Every trace in this corpus predates the line: its inventories
  still carry the fork's counter, which agrees with the merged reactor's only
  by chance. Answering them with the replay's in-flight token instead, as
  `fill_legacy_inventory_token` does for traces from before tokens, was tried
  on the whole corpus and moved no divergence point, so it is not done; the
  merged corpus will not need it.
- **Native fullscreen.** `native-fullscreen` parts 0.5 s after the exit,
  where live wrote golden-1 a frame the replay did not; the entry, the
  untiling and the re-tiling are before it and trusted.
- **Scrolling onto another display.** `layout-modes` parts where macOS moves
  scrolled-out columns onto the probe (see *Findings*): everything up to and
  including the scrolling writes is trusted, the move is not.
- **Restore.** `restart-restore` cannot record the restore itself (above).
- **Focus** is not in the report (above).

## Findings from building it

Observed while recording, in the guest; none is a harness problem:

- **A panic on unjoin** (9e62c4f, once): `layout join-window right` then
  `layout unjoin` on four tiled documents, after move-node and swap-windows,
  panicked the reactor at `src/layout_engine/systems/bsp.rs:2167`, "BSP
  layout contains a node without metadata", in
  `BspLayoutSystem::container_tree`, called from `query_workspace_layout` by
  `maybe_send_menu_update` in `apply_event_outcome`. The same sequence did not
  panic again on 9e62c4f or a51dbac (bsp.rs is the same on both); the replay
  of that recording did not panic either, the menu update not being replayed.
  Backtrace in the guest's `/tmp/rift.err`, crash report
  `~/Library/Logs/DiagnosticReports/rift-2026-11-22-040435.ips`.
- **Scrolling moves windows onto the next display.** `set-layout scrolling`
  writes off-screen columns at negative x; with the probe display to the left
  (x -1864), macOS moved two of three documents onto the probe and its
  desktop, rift tiled them there, and they stayed there through the return to
  bsp. Reproduced on 9e62c4f and a51dbac.
- **A killed app outlives itself in rift.** After `killall TextEdit`,
  `rift-cli query applications` still lists the dead pid until rift restarts.
- **Finder took the front after a fullscreen entry** (a51dbac, once): 0.4 s
  after golden-2 went fullscreen, Finder was activated and TextEdit
  deactivated, so the exit key went to Finder. On 9e62c4f the same flow kept
  TextEdit in front. The recorder now fronts TextEdit through Launch Services
  for the exit; whether rift or macOS moved the front is not established.

## False failures

- **A trace changed under its baseline.** Re-recording a scenario replaces the
  trace; record the baseline again in the same change.
- **Unanswered questions move.** A build that asks a new question gets no
  recorded answer; the replay computes it on this machine (inert under
  `cfg(test)` for almost every query) and the check NOTEs it. Before the
  divergence point that can still change a decision, and then a write differs.
- **`line-numbering`.** A loader that numbers lines differently shifts every
  `line`; the check then compares positions by time, and says so.
- **Leniency changing a setting.** A fork setting dropped by the merged
  `Config` runs at the merged default. If the writes then differ before the
  divergence point the check FAILs, correctly, but the cause is in the
  `header-leniency` note, not the reactor.
- **Recording in a guest someone else left dirty.** Another harness's TextEdit
  windows share the main desktop's tree; `record.py` quits a TextEdit it finds
  running before it records.

## Files

```
README.md        this
accepted.toml    the differences from the baseline that are meant
run.py           host entry point: --baseline, --check, --selftest
record.py        guest recorder (via vm-exec) and the host's `fetch`
traces/          the VM corpus: <scenario>.trace + <scenario>.meta.json
baseline/<rev>/  MANIFEST.json + one <trace>.json per trace
```
