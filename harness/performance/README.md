# performance

What the running rift costs, in time and in machine, recorded on the current
build with honest noise bands, so that after the upstream v0.8.6 merge a run
can say which numbers moved and which way. Upstream claims a lot of
performance work in that range (a raise manager, "more CA, pause display
links", a revision-checked snapshot protocol, "blocked apps block rift less",
bulk window attributes, window_notify on one thread, timer tolerance, debounce
rewrites), and any of it can just as easily cost latency the fork tuned: the
8 ms modifier-drag interval, the event tap passing events through in under a
millisecond. This harness owns distributions and resources. Whether a resize
under a laggy app ends in the right place belongs to `pointer-resize`.

Everything runs in the VM guest, against the guest's rift. Nothing here
measures or touches the rift serving the host.

## What it measures

Two parts, `rest` and `load`, measured by default in one locked `vm-exec`
run with one setup and one teardown: eight and a half minutes, the opening
restart and its warm-up included (the guest is shared and nothing may hold
it past ten; the last restarts are skipped, and said so, if a run would).
Each part writes its own result.

**`rest`** — four TextEdit windows tiled on the main display, and:

| metric | what | how |
|---|---|---|
| `idle.cpu_pct` | CPU per second, nothing happening | three 60 s windows sampled at 1 Hz; kernel CPU time of the rift process, differenced |
| `idle.cpu_pct_window` | CPU over each whole 60 s window | catches a once-a-minute cost (the layout autosave) the per-second median does not |
| `idle.ps_cpu` | `ps -o %cpu` at 1 Hz | as asked; the kernel's decayed estimate, recorded beside the exact figure |
| `idle.footprint_early_mb`, `idle.footprint_settled_mb`, `idle.rss_early_mb`, `idle.rss_settled_mb` | phys footprint and RSS (`ps -o rss` at 1 Hz), less what the flight-recorder ring held at that moment, in the first idle window and in the last | rift settles about three minutes after a start: its footprint steps from 30 MB to 14 MB and its RSS from 84.5 MB to 68.5 MB, both sittings in the middle of the second window. The first window is before the step and the last after it; the pooled `idle.footprint_ex_ring_mb` and `idle.rss_ex_ring_mb` sit on the step and are recorded, not judged, as are the raw `idle.rss_mb` and `idle.footprint_mb` (the ring is up to 32 MB of them). RSS also counts shared framework pages, most of it |
| `idle.wakeups_per_s` | package-idle plus interrupt wakeups | what "pause display links" and timer tolerance are about |
| `idle.csw_per_s`, `idle.mach_msgs_per_s` | context switches, mach messages sent and received | every AX and SkyLight call is a mach message |
| `idle.ring_kb_per_min`, `idle.ring_lines_per_min` | flight-recorder volume while idle | the event-volume proxy: `Ev`/`Sys`/`Out`/`Act` lines stamped inside the windows |
| `tap.consumed_key_us` | tap callback time of a consumed hotkey | 20 × Ctrl+Alt+1, which is `set_workspace_layout bsp` here: on a bsp desktop the engine returns at once, so nothing moves |
| `tap.consumed_drag_us`, `tap.consumed_button_us` | the modifier-drag path | 4 Cmd+Alt drags of 20 samples over a tiled window, posted with `mtool`: the tap swallows press, samples and release; the reactor ignores a modifier *move* of a tiled window |
| `tap.consumed_share` | the least share, over the hotkey's KeyDowns and the modifier drags' presses, samples and releases, that the tap consumed | 1.0 when it swallows every event of the gesture; a tap that lets half the drag samples through keeps the types and fails this |
| `tap.slow_passed` | passed callbacks over 1 ms | 200 arrow keys, 80 FlagsChanged, 11 clicks and a drag the tap should pass; it logs a passed event only when it was slow |
| `tap.hotkey_to_command_ms` | the consumed KeyDown to the reactor taking its command | |
| `arrange.*` | one bsp↔stack toggle of four windows, twelve times | from the `Ev` of the command: to the first `Out` (`dispatch`), across the writes (`span`: this build writes one window at a time, each after the previous one's AX calls, so the span is three windows' AX time), to the last window's answer (`total`); `cli_ms` is the `rift-cli` round trip |
| `ax.write_ack_ms` | the AX cost of writing one window | from its `Out` (logged on the app thread just before the AX calls) to its `WindowFrameChanged` with requested=true (sent after the actor's own read-back), counted from whichever is later, its write or the previous window's answer |
| `appear.*` | a TextEdit document opened, five times | the app actor's `WindowCreated` (the earliest sign of the window: it arrives some 10-20 ms before the window server's `WindowServerAppeared`), `WindowServerAppeared`, and the wall clock at `open`, each to rift's first `Out` for the window |
| `switch.*` | 20 desktop switches on the main display through the scripting addition | `cli_ms` the command's round trip, `seen_after_return_ms` from its return to `query displays` showing the new desktop (polled at ~5 ms), `total_ms` both, `ring_ms` the `Ev` of the command to rift's `SpaceStateChanged` |

**`load`** — the same four windows, and:

| metric | what | how |
|---|---|---|
| `loop.*` | a 60 s loop of layout commands at 4 a second | orientation ×2, bsp↔stack ×2, balance: a cycle that ends where it began; CPU, CPU per command, the command round trip, footprint less the ring and its growth over the loop, wakeups, mach messages, flight-recorder volume, the AX answer per window write |
| `churn.*` | ten plug/unplug cycles of a virtual monitor of this harness's own | CPU over the cycles and per cycle, the time from the window server having the display to rift's `query displays` listing it (and unlisting it), footprint growth across the ten less the ring's |
| `startup.*` | `launchctl kickstart -k gui/$UID/rift-harness`, three times | to the IPC answering, to `rift-cli status` answering (polled at about a tenth of a second: it takes 40-70 ms), to the four windows adopted and to them tiled again from the saved layout; CPU seconds and footprint ten seconds in |

**Shapes**, decided by the build and the same every run, are compared exactly:
which event types the tap consumed in each phase (`tap.consumed`: KeyDown for
the hotkey, press, samples and release for the modifier drags, nothing for
the arrow keys, clicks and plain drag), frames written per toggle
(`arrange.writes_per_op`), and layout-loop commands that failed
(`loop.ops_failed`). A shape the baseline sittings disagree on is not judged.

Recorded but not judged (in each result's `extra`): the per-window line counts
by kind, the wall clock from `open` to `query windows` showing the window
tiled, the attach/detach time on the window server's side, the footprint slope
and how many cycles it rose, the named display-record acts over the churn
(`display_churn_end`, `record_arrival`, `pass_done`, `litter_*`), thread count,
disk writes, and how many `ax_notif` acts there were.

## How it measures

**Counters, not `ps`.** Each sample reads rift's cumulative counters straight
from the kernel (`proc_pid_rusage` and `proc_pidinfo`, through `ctypes`): CPU
time, wakeups, phys footprint, resident size, context switches, mach messages.
Nothing is spawned for them, they are exact rather than decayed, and a rate is
a difference of two of them over the samples' own timestamps. The times come
in mach ticks (125/3 ns in this guest), converted, and cross-checked against
`ps -o time`. `ps -o %cpu,rss` is still sampled every second, as asked, and
kept. `top -l` was not used: it needs two samples a second apart to give a CPU
figure at all and costs more than the process it measures.

**The flight recorder, once a part.** After the measurements the part dumps
the ring (`rift-cli execute trace dump`) and reads everything from that one
file. The ring's `ms` is milliseconds since rift started on the uptime clock,
the same clock Python's `time.monotonic()` reads in the guest, so the two
differ by a constant. The `Flight` line gives that constant to a few
milliseconds (the dump is evaluated when the reactor takes the command, a few
milliseconds after `rift-cli` is spawned). The hotkey presses then give it to
about a millisecond: each was posted at a known monotonic time and the tap
logged it within a millisecond. The two ties agreeing (2.7-3.5 ms apart in
the first runs) is the check that the recorder and Python read the same
clock; each result keeps both, and `load` reuses the hotkey tie when rift is
the same process. Commands are matched to the operations that sent them by
nearest time, not first-after: a Flight tie a few milliseconds out lost 30
of 96 loop commands that way. A part refuses to analyse a ring that wrapped
during it, or one that holds nothing from it (a `trace start` left running
sends every line to its file instead).

**Input** goes through the HID stream. Pointer events are `mtool` (`click`,
`drag`), as for every pointer harness. Keys are posted from Python with
`ctypes` CoreGraphics, because neither `mtool` nor `dtool key` can hold
Ctrl+Alt or send FlagsChanged events. Those matter twice: rift resolves a
hotkey from the modifier state FlagsChanged builds, and a synthetic drag
posted with modifier flags and no FlagsChanged latches the session's modifier
state, so that every later click becomes a rift modifier drag
(`docs/tracing.md`). Every modifier pressed is released, and the session's
flags are read back afterwards.

**Conditions, with every sample.** Each 1 Hz sample and each event-wise
record (a switch, an arrange, a restart, a churn cycle) carries the guest's
1-minute load average, the window server's display set and the Dock's
`orientation`, `autohide` and `tilesize`, all read in process (CoreGraphics
and CFPreferences through `ctypes`, nothing spawned, nothing asked of rift).
rift's visible frames are read at both ends of every measurement window. A
window across which any of them changed is dropped with a note; other
harnesses legitimately move the Dock and plug displays between runs, and
that changes every tile's size. Each result also records rift's pid, its
process start time and its uptime.

**Every run measures a rift of the same age.** A run begins by restarting
rift (`launchctl kickstart -k`), waits until it has been up 60 s, sets up,
and starts measuring at about 75-85 s of uptime; the idle windows then cover
roughly the second to the fifth minute of rift's life. Without that, the
memory figures said how long ago someone last restarted rift: its footprint
is about 30 MB for the first three minutes after a start and then steps down
to about 14 MB (in every sitting at the same moment, in the middle of the
second idle window; sitting E, on a rift seven minutes old, read 15.7 MB
throughout), and the ring and caches otherwise fill with whatever other
harnesses did. The config is read before the restart, so the teardown puts
back anything it dropped.

**Memory less the ring.** The flight recorder keeps up to 32 MB of lines,
starting empty at every launch, so raw footprint and RSS mostly say how long
rift has been running and how busy the guest was. Each sample's figure is
corrected by the bytes the ring held at that moment (from the dump: the lines
stamped before it, plus 32 bytes a line for the `String` and the allocator's
rounding, an estimate; at the cap, the ring's whole size), and that is what is
judged.

**Windows** are four TextEdit documents, `/tmp/rift-perf/perf-N.txt`, on an
empty desktop of the main display (the shown one when it is empty, otherwise
the first empty one, switched to and switched back from at the end: other
harnesses leave windows on the shown desktop, and a float there is re-read
from the window server on every arrange), tiled on arrival by a runtime app
rule (`{app_id = "com.apple.TextEdit", floating =
false}` put first in `virtual_workspaces.app_rules` with `config set`). The
guest's config floats every window, and a window that only floats is never
written a frame, so there would be no first write to time. TextEdit resizes
freely; four windows keep every slot far above its minimum.

**The monitor** plugged in by `churn` is `vdisp` under a label of its own,
`mon-perf`, 1920×1080, serial `0x5E`. Not `chaos.plug()`/`unplug()`: those boot
out the `vdisp` job that holds the guest's standing virtual display (at
x=-1864) and rewrite its plist, which would take that display away from every
other harness. A fixed serial, because every new display identity leaks a
permanent ICC profile into the guest.

## What a run changes, and how it puts it back

It restarts rift at the start (above) and three times more in `load`.

In order, at the end of the run, whatever happened before (`teardown`):
the probe is detached; the layout mode the windows were measured in is set
again; the documents it opened are closed by focusing each and pressing ⌘W
(and TextEdit quit, if it was not running before and nothing else of
TextEdit's is open), while their desktop is still shown; the files are
deleted; the main display is switched back to the desktop the run found it
showing; the config is compared key by key with what `config get` returned at
the start and every differing key is set back, then compared again whole.
Then it checks that rift answers `status`, the scripting addition is loaded,
the display count is what it was, and records any change in the desktop list
(it never destroys desktops itself: doing that by hand has needed a reboot
before). A failed restore is printed as `RESTORE FAILED`, marks the result,
and makes the guest side exit non-zero; such a run never feeds a band.

`load` restarts rift three times. The restart re-reads the config file and
restores the layout from `~/.rift/layout.ron` (which this harness never
deletes); rift's `run_on_start` loads the scripting addition again, and the
part then runs `sudo -n ~/rift-harness/bin/rift sa load` as well.

## Noise bands

A number from this guest is not worth much on its own: the same build's
battery score moves by two scenarios between sittings (`docs/vm-harness.md`,
"What a number is worth"), host load slows the guest by 30 to 50%, and the
guest's own load moves with fifteen other engineers' probes. So every metric
is a distribution, every part carries its own repeats, and a baseline is at
least two sittings of every part, recorded at different times.

For each metric, over every usable baseline run of the version:

- **within-run noise**: the standard deviation of the run's median under
  bootstrap resampling of its own samples (400 resamples, fixed seed). Each
  result prints this as its `+-` (three of them);
- **between-sitting noise**: the variance of the runs' medians;
- **centre**: the mean of the runs' medians;
- **half-width**: the largest of three standard deviations of the two noises
  combined, the metric's absolute floor, and its relative floor times the
  centre (the `SPEC` table at the top of `run.py`).

A check finds a metric only when the run's median falls outside centre ±
half-width. `bands.json` keeps, for every band, the run medians, both noise
terms, the p90s and maxima, and which of the three terms set the width.

The floors are there because two or three sittings cannot measure their own
spread well, and some numbers are coarser than their noise:

- the flight recorder stamps whole milliseconds, so a ring-derived latency of
  2 ms cannot move by less than 1 ms and the absolute floor is 2-4 ms;
- a `rift-cli` round trip is 5 ms with a few milliseconds of jitter;
- `status` takes 40-70 ms and the restart polls resolve to about a tenth of a
  second, so startup floors are 60-100 ms;
- per-second CPU at rest is a twentieth of a millisecond of CPU a second
  (median 0.005-0.014%), and the second with the 60 s layout autosave in it
  reaches 0.5-1.5%, a hundred times that. Relative floors mean nothing at
  that size, so the CPU floors are absolute: 0.05 percentage points, half a
  millisecond of CPU a second, the least worth a finding at rest (a display
  link left running costs ten times as much);
- the counts that are zero at baseline (slow passed callbacks, ring lines at
  rest) are judged against an absolute allowance (3 callbacks, 4 KB a
  minute);
- memory floors are 1-2 MB, and the memory figures are corrected for the
  flight-recorder ring (see "How it measures").

## The committed baseline

`baseline/0.5.10-plus.9+a51dbac1e50d.dirty/`, recorded on 2026-11-22 in a
slot the lead reserved: sittings F (05:19, host time) and G (05:28), both
parts each. They were consecutive, so the between-sitting term measures the
guest's short-term noise only; the floors stand in for the longer term, and
another `--baseline` sitting at another time widens the bands from data
(`bands.json` is recomputed from every run in `runs/`).

Sitting E (05:11) is in `runs/` but **not part of the bands**: it was taken
among another harness's residue, two Safari "Start Page" windows left on the
main display's shown desktop, before the harness learnt to measure on an
empty desktop. Its conditions (two other windows) differ from F's and G's,
so `bands.json` lists it under `excluded`, and its injected-fault window is
reported as not comparable.

Conditions: the main display 2147x1168 at the origin and the standing
virtual display 1920x1080 at x=-1920; the Dock on the left (`tilesize` 36,
`autohide` unset); four TextEdit windows on an empty desktop; guest load
1.6-2.3; the calibration loop 81-109 ms. The judged bands (all of them, with
the unjudged raw figures, are in `bands.json`):

**rest**: 2 sittings, guest load 1.65-2.31, calibration loop 81.3-109 ms

| metric | sittings' medians | p90 | max | within / between sd | band | set by |
|---|---|---|---|---|---|---|
| `appear.created_to_write_ms` | 42.0, 49.0 ms | 52.0, 137 | 52.0, 137 | 18.5 / 4.95 | -11.9 .. 103 ms | noise |
| `appear.open_to_write_ms` | 140, 140 ms | 163, 281 | 163, 281 | 26.0 / 0.247 | 61.8 .. 218 ms | noise |
| `appear.ws_to_write_ms` | 22.0, 30.0 ms | 33.0, 39.0 | 33.0, 39.0 | 8.44 / 5.66 | -4.47 .. 56.5 ms | noise |
| `arrange.cli_ms` | 24.9, 20.2 ms | 30.0, 25.3 | 31.2, 37.0 | 1.63 / 3.28 | 11.6 .. 33.6 ms | noise |
| `arrange.dispatch_ms` | 3.00, 3.00 ms | 5.00, 5.00 | 6.00, 5.00 | 0.457 / 0.000 | 1.00 .. 5.00 ms | abs floor |
| `arrange.span_ms` | 25.5, 24.0 ms | 58.0, 58.0 | 84.0, 75.0 | 6.57 / 1.06 | 4.77 .. 44.7 ms | noise |
| `arrange.total_ms` | 42.0, 48.0 ms | 75.0, 91.0 | 92.0, 94.0 | 10.2 / 4.24 | 12.0 .. 78.0 ms | noise |
| `ax.write_ack_ms` | 8.00, 10.5 ms | 24.0, 28.0 | 46.0, 50.0 | 1.94 / 1.77 | 1.37 .. 17.1 ms | noise |
| `idle.cpu_pct` | 0.005, 0.007 % | 0.042, 0.045 | 1.48, 1.28 | 0.009 / 0.001 | -0.044 .. 0.056 % | abs floor |
| `idle.cpu_pct_window` | 0.036, 0.030 % | 0.041, 0.039 | 0.041, 0.039 | 0.006 / 0.004 | -0.017 .. 0.083 % | abs floor |
| `idle.csw_per_s` | 0.934, 0.933 /s | 2.09, 2.10 | 13.2, 13.1 | 0.920 / 0.001 | -4.07 .. 5.93 /s | abs floor |
| `idle.footprint_early_mb` | 29.9, 30.0 MB | 29.9, 30.0 | 29.9, 30.0 | 0.000 / 0.060 | 26.9 .. 32.9 MB | rel floor |
| `idle.footprint_settled_mb` | 13.8, 13.8 MB | 13.8, 13.8 | 13.8, 13.8 | 0.000 / 0.060 | 12.3 .. 15.3 MB | abs floor |
| `idle.mach_msgs_per_s` | 1.40, 1.40 /s | 3.13, 3.12 | 7.09, 7.02 | 1.38 / 0.001 | -3.60 .. 6.40 /s | abs floor |
| `idle.ps_cpu` | 0.000, 0.000 % | 0.000, 0.000 | 2.50, 0.400 | 0.000 / 0.000 | -0.100 .. 0.100 % | abs floor |
| `idle.ring_kb_per_min` | 0.078, 0.078 KB | 0.078, 0.078 | 0.078, 0.078 | 0.000 / 0.000 | -3.92 .. 4.08 KB | abs floor |
| `idle.ring_lines_per_min` | 0.999, 0.999  | 0.999, 0.999 | 0.999, 0.999 | 0.000 / 0.000 | -19.0 .. 21.0  | abs floor |
| `idle.rss_early_mb` | 84.5, 84.6 MB | 84.5, 84.6 | 84.5, 84.6 | 0.000 / 0.082 | 76.1 .. 93.0 MB | rel floor |
| `idle.rss_settled_mb` | 68.5, 68.6 MB | 68.5, 68.6 | 68.5, 68.6 | 0.000 / 0.082 | 61.7 .. 75.4 MB | rel floor |
| `idle.wakeups_per_s` | 0.000, 0.467 /s | 2.03, 2.03 | 4.05, 2.82 | 0.470 / 0.330 | -1.77 .. 2.23 /s | abs floor |
| `switch.cli_ms` | 15.0, 11.9 ms | 17.6, 14.0 | 19.2, 17.6 | 0.908 / 2.21 | 6.30 .. 20.7 ms | noise |
| `switch.ring_ms` | 34.0, 29.0 ms | 44.0, 40.0 | 56.0, 50.0 | 2.49 / 3.54 | 18.5 .. 44.5 ms | noise |
| `switch.seen_after_return_ms` | 47.6, 43.7 ms | 69.8, 65.5 | 72.6, 76.9 | 3.31 / 2.76 | 22.8 .. 68.4 ms | rel floor |
| `switch.total_ms` | 62.7, 57.2 ms | 79.9, 77.1 | 88.5, 88.6 | 3.47 / 3.91 | 42.0 .. 78.0 ms | rel floor |
| `tap.consumed_button_us` | 232, 154 us | 904, 585 | 904, 585 | 171 / 55.5 | -347 .. 733 us | noise |
| `tap.consumed_drag_us` | 40.0, 45.5 us | 53.0, 59.0 | 71.0, 90.0 | 1.33 / 3.89 | 12.8 .. 72.8 us | abs floor |
| `tap.consumed_key_us` | 50.0, 53.5 us | 66.0, 61.0 | 122, 77.0 | 2.71 / 2.47 | 21.8 .. 81.8 us | abs floor |
| `tap.consumed_share` | 1.00, 1.00 share | 1.00, 1.00 | 1.00, 1.00 | 0.000 / 0.000 | 0.950 .. 1.05 share | abs floor |
| `tap.hotkey_to_command_ms` | 0.000, 0.000 ms | 1.00, 1.00 | 1.00, 1.00 | 0.000 / 0.000 | -2.00 .. 2.00 ms | abs floor |
| `tap.slow_passed` | 0.000, 0.000  | 0.000, 0.000 | 0.000, 0.000 | 0.000 / 0.000 | -3.00 .. 3.00  | abs floor |
| `arrange.writes_per_op` (shape) | `4.0` | | | | exact | stable |
| `tap.consumed` (shape) | `{"hotkey": ["KeyDown"], "keys_passed": [], "modifier_drag": ["LeftMouseDown", "LeftMouseDragged", "LeftMouseUp"], "pointer_passed": []}` | | | | exact | stable |

**load**: 2 sittings, guest load 1.57-2.24, calibration loop 81.3-109 ms

| metric | sittings' medians | p90 | max | within / between sd | band | set by |
|---|---|---|---|---|---|---|
| `churn.attach_seen_ms` | 442, 469 ms | 514, 510 | 579, 550 | 22.4 / 19.6 | 273 .. 637 ms | rel floor |
| `churn.cpu_pct` | 0.512, 0.578 % | 2.98, 2.68 | 3.54, 4.02 | 0.258 / 0.046 | -0.240 .. 1.33 % | noise |
| `churn.cpu_s_per_cycle` | 0.052, 0.054 s | 0.052, 0.054 | 0.052, 0.054 | 0.000 / 0.001 | 0.033 .. 0.073 s | abs floor |
| `churn.detach_seen_ms` | 428, 440 ms | 489, 569 | 513, 580 | 28.9 / 8.97 | 260 .. 607 ms | rel floor |
| `churn.footprint_growth_ex_ring_mb` | 0.603, 0.707 MB | 0.603, 0.707 | 0.603, 0.707 | 0.000 / 0.074 | -0.345 .. 1.65 MB | abs floor |
| `loop.cpu_ms_per_op` | 2.86, 2.90 ms | 2.86, 2.90 | 2.86, 2.90 | 0.000 / 0.026 | 2.16 .. 3.60 ms | rel floor |
| `loop.cpu_pct` | 1.14, 1.13 % | 1.42, 1.41 | 1.62, 2.66 | 0.042 / 0.005 | 0.633 .. 1.63 % | abs floor |
| `loop.footprint_ex_ring_mb` | 14.1, 14.3 MB | 14.1, 14.3 | 14.1, 14.3 | 0.005 / 0.148 | 12.7 .. 15.7 MB | abs floor |
| `loop.footprint_growth_ex_ring_mb` | 0.033, -0.001 MB | 0.033, -0.001 | 0.033, -0.001 | 0.000 / 0.024 | -0.984 .. 1.02 MB | abs floor |
| `loop.mach_msgs_per_s` | 246, 245 /s | 289, 294 | 307, 302 | 5.37 / 0.949 | 172 .. 319 /s | rel floor |
| `loop.op_cli_ms` | 18.6, 21.6 ms | 24.5, 25.7 | 31.3, 35.1 | 0.445 / 2.14 | 13.5 .. 26.7 ms | noise |
| `loop.ring_kb_per_min` | 1542, 1544 KB | 1542, 1544 | 1542, 1544 | 0.000 / 1.39 | 1080 .. 2006 KB | rel floor |
| `loop.wakeups_per_s` | 7.19, 6.83 /s | 8.85, 8.82 | 10.5, 9.35 | 0.286 / 0.258 | -2.99 .. 17.0 /s | abs floor |
| `loop.write_ack_ms` | 10.0, 8.00 ms | 18.0, 16.0 | 45.0, 61.0 | 0.382 / 1.41 | 4.61 .. 13.4 ms | noise |
| `startup.adopted_ms` | 551, 640 ms | 669, 695 | 669, 695 | 91.6 / 62.9 | 262 .. 929 ms | noise |
| `startup.cpu_s_10s` | 0.360, 0.416 s | 0.388, 0.431 | 0.388, 0.431 | 0.016 / 0.040 | 0.260 .. 0.516 s | noise |
| `startup.footprint_mb_10s` | 27.4, 27.4 MB | 27.5, 27.5 | 27.5, 27.5 | 0.085 / 0.044 | 24.7 .. 30.1 MB | rel floor |
| `startup.ipc_ms` | 512, 593 ms | 627, 638 | 627, 638 | 93.1 / 57.3 | 224 .. 880 ms | noise |
| `startup.restored_ms` | 557, 647 ms | 674, 704 | 674, 704 | 91.3 / 63.5 | 268 .. 935 ms | noise |
| `startup.status_ms` | 546, 633 ms | 664, 686 | 664, 686 | 91.7 / 61.4 | 258 .. 920 ms | noise |
| `loop.ops_failed` (shape) | `0` | | | | exact | stable |

**A same-build check** (05:38, the same build, a third sitting) came back
with every judged median inside its band in both parts: no false finding.
It is not part of the bands; its results are in the guest
(`~/rift-harness/perf-results/0.5.10-plus.9+a51dbac1e50d.dirty/rest-20261122-083929.json`
and `load-20261122-084401.json`) and can be judged again with `--pull`.

What the numbers say about the current build, beyond their bands:

- **At rest rift is nearly silent**: one flight-recorder line a minute (the
  autosave's command), under one wakeup and 1.4 mach messages a second, and
  0.03% CPU over a minute, most of it the autosave's second.
- **It settles three minutes after a start**, in both sittings at the same
  moment: footprint 30 to 14 MB, RSS 84.5 to 68.5 MB, and in F the wakeups
  and mach messages of the first minutes stop too.
- **The event tap**: a consumed hotkey costs 50 µs, a consumed drag sample
  40-45 µs, a press or release of a modifier drag 150-230 µs (it asks the
  window server what is under the pointer); no passed callback went over
  1 ms in either sitting; every event of every gesture was consumed.
- **Display churn grows the footprint** by 0.6-0.7 MB over ten cycles beyond
  the ring, rising at every cycle in both sittings: about 0.4 MB at the first
  plug, then 20-60 KB a cycle (sitting E, on a rift seven minutes old, 2.1 MB
  with a 1.5 MB step). That is the shape a leak has; on two sittings it is
  a finding to watch rather than a verdict, and
  `churn.footprint_growth_ex_ring_mb` will say if the merge changes it.
- **Under the layout loop** (four commands a second) rift spends 2.9 ms of CPU
  per command, writes 1.5 MB of flight-recorder lines a minute (two thirds of
  them window-server answers rift asked for on the reactor thread:
  `space_is_user`, `get_window` and `window_spaces` a fifth each), and each
  window write is answered in 8-10 ms.

## Proving it fails

`--selftest` (offline, seconds):

- the flight-recorder analysis, run on a dump written by the selftest with
  known answers (a hotkey burst, modifier drags, slow passed callbacks, an
  arrange, a switch, a window appearing): every latency, count and the clock
  tie must come back as planted;
- bands built from three synthetic sittings of known noise must hold the true
  centre and pass their own sittings, and runs moved 30% past either edge
  must come back `slower` (exit 1) and `faster` (exit 0, printed for review);
  a changed shape must come back `changed`, a lost metric `missing`, and a
  guest at another load, a slowed host, another display set or a one-sitting
  baseline must be refused (exit 2);
- against the committed baseline: every sitting the bands were built from
  must pass them, and every judged metric of a sitting, moved just past its
  band in either direction, must be reported that way;
- every injected-fault window saved with the baseline that the bands can
  judge must be caught, and there must be at least one.

**The injected fault.** Every `--baseline` run ends its `rest` part with one
more idle window, 20 s long, measured while a thread queries rift's windows
twenty times a second: real work for rift (IPC and the reactor) with nothing
else changed. The window is saved apart (`baseline/<version>/selftest/`),
never feeds a band, and `--selftest-live` (and `--selftest`) require it to
come back `slower` on `idle.cpu_pct` and `idle.mach_msgs_per_s`. In the
committed baseline both clean sittings' windows did: CPU 0.29% and 0.32% a
second against a band topping at 0.056%, mach messages 42 and 43 a second
against 6.4, and every other idle rate with them.

## Refusals

`--check` will not judge a run that differs from the baseline in a way that
moves every number: it prints `NOT COMPARED` and the reason, and exits 2.

- the display set (`dtool list`: sizes, origins, which is main);
- the number of test windows, or of other windows on the desktop;
- the guest's 1-minute load average: the run's median outside the baseline
  sittings' range widened by max(1.0, half the highest);
- the host's speed: a fixed CPU loop (the median of five short runs of it)
  timed at quiet moments, before the measuring, after the idle windows and
  after the teardown, outside the baseline's range by more than 35% either
  way. The guest's load average cannot see the host, which is the larger of
  the two effects; straight after a display churn the same loop read 70%
  slow, which is why it is never timed there;
- a baseline with fewer than two sittings of the part;
- a run that failed, or a `--quick` one;
- a run after which vm-exec reported "rift is NOT running after this run":
  it counts as failed, and never feeds a band;
- rift up less than 70 seconds when the measuring began (every run restarts
  rift and waits, so this means the run skipped that, as `--quick` does);
- the Dock (`orientation`, `autohide`, `tilesize`) or rift's visible frames
  differing from the baseline's.

A baseline's bands are computed from the sittings that share the newest
sitting's conditions (display set, Dock, visible frames, test windows, other
windows on the desktop); a sitting under other conditions is listed under
`excluded` in `bands.json`.

Not refused, but warned about: a different number of windows on what the
displays show. Other harnesses leave floats on the probe display as a matter
of course, and rift re-reads every float from the window server on every
arrange, so the arrange and loop numbers carry them.

## Running it

From the host, never with the Bash tool's foreground timeout in the way: a
run queues on the shared guest lock (`HX_LOCK_WAIT`, four hours by default
here; with twenty harnesses queued the wait has been over an hour) and then
holds it for about eight and a half minutes. Run it in the background.

```bash
harness/performance/run.py --baseline              # both parts in one locked run (one sitting); recomputes bands.json
harness/performance/run.py --baseline --part rest  # one part
harness/performance/run.py --check                 # both parts, judged against the newest baseline
harness/performance/run.py --check --against 0.5.10-plus.9+a51dbac1e50d.dirty
harness/performance/run.py --selftest              # offline: proves a number outside its band fails
harness/performance/run.py --selftest-live         # the injected faults: real idle windows with rift queried 20/s
harness/performance/run.py --bands                 # recompute and print the newest bands
harness/performance/run.py --pull PATH [--baseline]  # fetch a result the guest wrote; judge it or keep it
harness/performance/run.py --judge FILE...         # judge saved results again

# the guest half alone, as vm-exec runs it (prints PERF-RESULT <path> at the end)
HX_LOCK_WAIT=14400 scripts/vm-exec --push harness/performance harness/performance/run.py --measure rest,load
```

Exit statuses: 0 every judged median in its band, or only changes to review
(printed under `FOR REVIEW`); 1 at least one regression (printed under
`REGRESSIONS (slower)`); 2 could not measure or compare. In the guest, a part
exits 1 when it failed and 5 when it measured but did not restore the guest.
`--quick` shortens everything for debugging the harness; such a run is never
used for a band and never compared.

`--baseline` also measures the injected-fault window (20 s more); `--check`
does not. The host side retries a `vm-exec` that died of an unbound variable
before reaching the guest: bash reads a script as it runs it, and vm-exec was
edited under waiting copies twice in one afternoon. The guest keeps every
result it wrote in `~/rift-harness/perf-results/<version>/`, so a run whose
stream was lost (a killed `vm-exec`) can still be fetched with `--pull`.
Killing `vm-exec` on the host while the guest job runs releases the lock
under a live job; let it finish.

To judge the merged build: record a fresh `--baseline` sitting on `main` in
the same session first when anything about the guest has changed (a macOS
update, a reboot, a different display arrangement), deploy the merged build,
then `--check`. A regression is worth believing when a second `--check`
repeats it.

## What it cannot measure, and why

- **The tap's passed events under a millisecond.** The tap writes an `Act`
  only for an event it consumed or a callback over 1 ms, so the distribution
  of fast passes is invisible by design. The guarantee is checked as what can
  be seen: `tap.slow_passed`, the count of passed callbacks that went over.
- **`ax_notif` latency.** The app actor logs it only for move and resize
  notifications while a mouse button is down, and with the button down it
  takes the frame from the window server first and times only what follows.
  Producing any means dragging a window, which is `drag-drop`'s and
  `pointer-resize`'s ground; a run counts them (`extra.ax_notif_acts`, zero
  here). The AX cost is measured where rift pays it on every arrange instead:
  `ax.write_ack_ms`, three AX sets and a read-back per window into TextEdit.
- **Per-thread CPU** (tap, reactor, app actors, window-notify). The process
  counters do not split it; `proc_pidinfo` per thread could, but thread names
  are not stable across a merge that renames threads.
- **What rift's overlays cost the WindowServer.** "More CA" moves work out of
  rift's process into the render server, where it cannot be told from anyone
  else's. A drop in rift's CPU after the merge may be that move rather than a
  saving.
- **Energy, instructions and cycles.** `ri_billed_energy`,
  `ri_instructions` and `ri_cycles` read zero in this VM (no PMU).
- **Gestures, real displays, sleep.** As for every harness here
  (`docs/vm-harness.md`, "What the guest cannot test").
- **`top -l`**: not cheaper. It needs two samples a second apart for a CPU
  figure and costs more CPU than rift does at rest.

## Known false failures

- **The flight recorder grows until it is full.** The ring holds 32 MB of
  lines and starts empty at every launch, so rift's raw footprint climbs by
  itself until the ring is full, faster under load. That is why the judged
  memory figures are corrected for it, and why the raw ones are not judged.
  The correction is an estimate (32 bytes of overhead a line): a few hundred
  kilobytes of error on a full ring.
- **Host load.** A slow sitting reads as a slow build. The calibration loop
  refuses such a comparison; when it says so, re-run later.
- **Other people's probes.** Read-only `rift-cli query` calls from other
  engineers during an idle window are real work for rift (IPC and the
  reactor) and show in `idle.mach_msgs_per_s` and CPU. A lone spike in one
  idle window is that; a check repeats before anyone believes it.
- **TextEdit's key window on another display.** TextEdit opens a document on
  the screen of its key window, and another harness has left one on the probe
  display: the test documents then open there, tiled into someone else's
  desktop. The setup brings them to the main display (`display move-window`)
  and says so.
- **Leftovers from another harness.** Windows on the main display's shown
  desktop are stepped around (the run measures on an empty desktop); a
  different display arrangement or Dock is refused; a trace recording left
  running makes the part fail ("the flight recorder ring holds nothing from
  this part").
- **rift restarted under the part** (another harness, a crash): the part
  stops and says so rather than measure across two processes.
- **`pgrep -x rift` finds two processes for a few seconds after every
  start.** rift's `run_on_start` runs `sudo /Users/vm/rift-harness/bin/rift sa
  load`, a second process named `rift`. A harness that takes rift's pid then
  samples the wrong process or none (here it read pid -2, sampled nothing, and
  stopped with "rift restarted during the idle window"). The window manager
  is the `rift` running with no subcommand: `ps -axo pid=,args=` and match the
  bare binary path.
- **The first plug of a new display identity** is slower (macOS makes its
  profile and arrangement). `mon-perf` was plugged once before the baseline
  for that reason.
- **Footprint against uptime.** rift's footprint roughly halves about three
  minutes after a start (30 to 14 MB). Runs of this harness all start by
  restarting rift, so they agree with each other, and judge the first idle
  window and the last apart; a footprint read off a long-running rift (by
  hand, or by another harness) is not comparable with these. If the merge
  moves that step, the `settled` figures will say so.

