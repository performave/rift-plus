# Traces and the flight recorder

Most of rift's hard bugs are two of its records disagreeing — which tree a
window is in, whether it floats, which display it is on, where it was last seen
— and rift acting on the stale one, in a window of a few hundred milliseconds
that no log line at `info` captures. Reading code has found few of them. Traces
found most.

## The flight recorder: reproduce first, dump after

rift always records into a 32 MB in-memory ring, from startup. After something
goes wrong:

```bash
rift execute trace dump /tmp/what-happened.txt
```

The dump starts with a `Flight {"dumped_at_ms":…}` line (tie the recorder's
clock to the wall clock with it; the ring's `ms` is since process start and
pauses while the machine sleeps). It carries:

- `Ev` — every event the reactor handled, with full payloads. `WindowInfo`
  includes `ax_role`/`ax_subrole`, so a window's AX identity can be read
  retroactively.
- `Sys` — every out-of-band answer the reactor got from the system (window
  server, screens, space switching, mouse state, the scripting addition).
- `Out` — every frame rift wrote.
- `Act` — what every *other* thread did: event-tap events it consumed and slow
  (>1 ms) callbacks, app-actor AX notifications with their latency, raises,
  warps, and named decisions (`display_churn_end`, `native_tab`,
  `modifier_drag_end`, and the display record's `record_members`, `pass_done`
  and the rest once that is back, …).

A dump is for reading, not replay: it has no state header. It is a ring, so a
long churn can wrap it; slice it by timestamp, not by line index.

## Recording a replayable trace

```bash
rift execute trace start ~/Downloads/name.trace
# reproduce
rift execute trace stop
```

A trace starts with the config (JSON — RON cannot round-trip the flattened and
untagged serde types the events use), the layout engine snapshot (written
against the reactor's own window store, so every tiled window keeps its
leaf), then `Windows` (the window store), `Transactions` (each window's last
frame write and the sequence the next id comes from) and `Inventory` (the
window-inventory requests in flight and the counter, so the replay asks the
apps with the tokens live asked with). Then synthetic events bring a fresh
reactor to the moment recording began: the space snapshot, a launch for
every app with its windows at the frames they have, which app is in front and
which window has the window server's focus. After that, `Ev`, `Sys` and `Out`
lines as above. `rift --record <path>` records from startup with the same
header, empty.

Drop the file into `tests/traces/` and every `cargo test` replays it
(`recorded_traces_replay_cleanly`; `-- --nocapture` prints the report: the
state trajectory, every write, and live-versus-replay writes). To read one
trace from anywhere without adding it:

```bash
RIFT_REPLAY_TRACE=~/Downloads/name.trace cargo test --lib replay_one_trace -- --nocapture
```

## What replay checks

Replay runs a fresh reactor over the events, answering its system questions
from the recording by (kind, key) as the state at the current replay time, and
reads the clock from the recording too, so holds and grace periods elapse as
they did. Frames are captured, not sent, and checked against invariants no
window manager should break whatever the apps and the window server do (see
`src/actor/reactor/replay.rs`):

1. no frame written to a window while the user is dragging it;
2. no empty frame written;
3. a window is in at most one tree, and never floating and tiled at once;
4. no window bounced between displays by rift on its own;
5. a float is written a frame only on a command's behalf (or to finish a drop).

## Replay is open-loop

The recorded window server reacted to what *live* rift wrote. Once a fix
changes rift's writes, the recorded reactions no longer correspond, and nothing
after that point means anything. Replay detects this: it matches each replay
write to the nearest live one, and the first mismatch marks the trace
**diverged**; later violations are printed as `after_divergence` and do not
fail. So a trace recorded before a fix proves the fix up to its first changed
write and nothing after. A fix is validated by a fresh live recording on the
fixed build, which should not diverge at all.

Only the reactor thread is replayed. The app actors, the event tap and the
window-notify thread reach it through events, which is enough for replay but
means those threads' own behaviour is not re-run.

A replay does not carry out a command that acts outside the reactor: a save
or a dump (which would write the path the recording machine used, a
`layout.ron` included), a restore (which reads a file the trace does not
carry), `save_and_exit`, or the recording's own `trace stop`. Each is counted
in the report's `skipped`.

## Traces from before the merge

Every trace recorded before 0.8.6-plus.1 was recorded by the fork's own
reactor, whose events and headers differ from the merged one's in places. The
reader (`LegacyReader` in `replay.rs`) translates them, so they all load:

- the unit `MouseUp` is `MouseUp(Left)`; `MouseDragged` is `DragMotion`; a
  modifier move is `ModifierMouseDown` and `DragMotion`s;
  `WindowServerVisibilityChanged` is `WindowServerHidden`/`Unhidden`;
- a fork space snapshot becomes upstream's, numbered by the rule upstream's
  spaces actor uses for its revisions;
- the fork's window store is converted to the merged one, every field it
  never had at the merged default, and its frames correct the synthetic
  launches, which carried each window's first-seen frame;
- the fork counted transaction ids per window: an app's echo landing the
  frame the replay has pending is given the replay's id, or the write would
  stay pending and be sent again;
- `app_window_suitability`, which upstream asks where the fork asked
  `get_window`, answers false once the recording has the window server not
  knowing the window;
- the layout snapshot's floating positions are refreshed to where the floats
  were, since the merged layout enforces them and the fork's went stale;
- the fork's config is read leniently, every change a load note.

A modifier resize and a tile-edge drag have no equivalent until the fork's
resize drags are ported (sync port 8): they are skipped and counted, never a
load failure. The replay also holds the synthetic prelude's space snapshot
until the launches have run, so the restore of the header's layout adopts
every window before the reactor first arranges, and puts the transaction
store back to the header's once the prelude is over.

Keep `tests/traces/` small: a scenario needs only its latest recording, since
an older one's verdict covers less of it.

## Useful switches

- `RUST_LOG=rift_wm=debug`, set with `launchctl setenv` before restarting the
  service (and unset after), for the per-event debug stream. The default is
  `rift_wm=info`.
- `RIFT_KEEP_WM_BRIDGE=1` leaves the window-management bridge delegate alone
  instead of nulling it, for A/B-ing that.
- Synthetic CGEvent drags posted with modifier flags latch the synthetic
  modifier state. Post explicit `FlagsChanged` events before and after, or every
  later synthetic drag becomes a rift modifier-drag.
