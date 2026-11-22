# standby-lock on real hardware

The guest cannot sleep, cannot close a lid, has no pseudo display and no
monitor with a real EDID, and cannot be unlocked unattended without its
password. Those cases are recorded on the developer's Mac instead, one
`rift execute trace start` session per case, and judged afterwards by
`spec.py` against `traces/<case>.spec.json`. This file is the protocol for
each recording and what its spec asserts.

A recording is evidence about the build that made it. Replay is open-loop
([docs/tracing.md](../../docs/tracing.md)): replaying an old recording through
a new build proves the new build only up to the point where its writes part
from the recorded ones. So a verdict on the merged build needs **a fresh
recording on the merged build**, judged by the same spec; the replay of the
pre-merge recording is the second, weaker check, up to its divergence point.

## Before any case

- **Run the build under test.** `rift --version` and the pid must have turned
  over after `just dev` (memory `fixes-not-live-until-installed`,
  `just-dev-restarts-the-wrong-service`). Write the version into the
  recording's notes.
- **The developer's own config**, unchanged, with `displaced_windows =
  "spaces"` (the default; `float` and `tile` keep no record, so every case
  below would pass vacuously in them) and `restore_display_layouts = true`.
- **A layout worth losing.** On the external monitor's shown desktop, at least
  three tiled windows, and that desktop set to stack (`Ctrl+Alt+2`, or `rift
  execute workspace set-layout stack`). On the laptop's desktop, at least two
  tiled windows in bsp. A lost tree comes back as the default bsp, and two
  windows in a fresh bsp tree can look exactly like the old one; a stack that
  comes back bsp cannot (the SP-03 signature).
- **Nothing else.** Do not touch the windows, switch desktops, open Mission
  Control or drag anything during a recording unless the protocol says so.
  The relations below compare where every window is shown before and after,
  and a desktop switched by hand reads as one rift failed to restore.
- **Files** go in `harness/standby-lock/traces/`: `<case>.trace` for the
  recording, `<case>.state.json` for the state captures, and a one-line
  `<case>.notes` with the date, `rift --version`, `sw_vers -productVersion`,
  the monitor's model and connection (DisplayPort, HDMI, Thunderbolt, dock),
  and anything that happened that the protocol did not ask for. Keep only the
  newest recording of a case (`tests/traces/` policy).

Each case is the same five commands around its own middle:

```bash
cd ~/Documents/GitHub/rift
python3 harness/standby-lock/spec.py capture <case> before     # read-only `rift query` calls
rift execute trace start ~/Documents/GitHub/rift/harness/standby-lock/traces/<case>.trace
# ... the case's steps ...
rift execute trace stop
python3 harness/standby-lock/spec.py capture <case> after
python3 harness/standby-lock/spec.py check <case>
```

`capture` reads every display, every desktop's windows and every shown
desktop's tree through `rift query`; it changes nothing. `check` prints each
point the spec looks for, with its time, each relation and forbidden pattern,
the counts of the display record's decisions (`observed`), and a verdict:

- **PASS**: every required point found in its window, nothing forbidden, every
  guard relation and the state judge clean.
- **FAIL**: rift did the wrong thing. This is the finding the case exists for.
- **INVALID**: a precondition is missing, so the recording is not of this case
  (the monitor never dropped off the bus, the session never locked, the desktop
  was never renumbered). Record it again; an INVALID is not evidence either way.

If the flight recorder is wanted as well (it covers the minutes before `trace
start`), `rift execute trace dump harness/standby-lock/traces/<case>.flight`
right after the stop. Dumps are for reading, not replay.

Timing facts that matter here: the recorder's clock is milliseconds since the
recording started and **pauses while the Mac sleeps**, so a sleep of eight
hours shows as a gap of nothing; err.log is in UTC (memory `rift-log-clocks`).
A trace file grows with every event while it records: the lid-close fixture in
`tests/traces/` is 3.9 MB for 85 s of churn. Behind a lock very little
happens, so a long lock costs little.

## Cases

### lock-standby-633 — the reversal test (DC-51, DC-01, SP-04, SP-05)

Upstream issue 633, on the hardware it was reported on. The standing decision
in `docs/upstream-sync.md` keeps the fork's display restoration until upstream
survives exactly this; it is also the fork's own guarantee, which nothing has
ever checked live.

1. Set the lock to take effect immediately: System Settings, Lock Screen,
   "Require password after screen saver begins or display is turned off" =
   Immediately. Note the old value and put it back afterwards.
2. `capture before`, `trace start`.
3. Wait 10 s, then lock: Ctrl+Cmd+Q.
4. Wait for the external monitor to go to standby. Most do within 5 to 30 s
   of the Mac turning its displays off. To force it, run `sleep 15; pmset
   displaysleepnow` in a terminal and lock within those 15 s. Confirm by the
   monitor's own light, then wait another **60 s** (macOS 27 reaps desktops 3
   to 11 s after a reconfiguration; the wait lets that happen behind the lock,
   as it does overnight).
5. Wake with a key press and unlock with the password. Do not touch anything
   else.
6. Wait **30 s** after the desktop appears, then `trace stop`, `capture after`,
   `check`.

What to look for live: within a few seconds of the unlock both monitors show
their desktops; the monitor's desktop is a stack again with its windows; the
laptop's windows are where they were. If the windows sit on the laptop, that
is issue 633 reproduced on the fork, and the most important result this
harness can produce.

The spec asserts, in order: loginwindow came to the front (the lock); the last
two-display snapshot before it; a `display_reconfig` with the REMOVE bit after
the lock (precondition: on a monitor that does not drop off the bus in standby
the case cannot happen, and the verdict is INVALID); the unlock after the
removal; an ADD; rift's first two-display snapshot after both the unlock and
the ADD, within two minutes; and the last snapshot within 20 s of that. Then
two relations between the snapshot before the lock and the settled one: the
monitor came back on desktop ids it did not have (precondition), and every
window shown on a display before is shown on the same display after (guard).
The state judge compares the two captures with the VM harness's own
`judge_return`: same display per window, same companions, and each desktop's
mode, leaf order, orientation and stacks, desktops paired by their windows.
A `pass_done ["Back", n]` is looked for but optional: behind a real lock the
user session reads no screens, rift may never see the departure, and a correct
outcome need not take the record's return pass. The counts of `record_members`,
`settle`, `reconcile`, `pass_done` Back, `record_give_up`, `record_revived`,
`record_aftercare` and gated refreshes are reported for reading.

### lock-standby-long (DC-51, DC-17, DC-18, DC-01)

The same steps with the lock held for **at least 10 minutes** after the
monitor goes to standby; overnight is the real case and is welcome. This
crosses `GIVE_UP_ON_DISPLAY` (120 s). The give-up ages only while display
reports arrive, and behind a lock none should, so no `record_give_up` is
expected; one is reported, not failed, because DC-18 revives a given-up
display when it returns. The guarantee is the same end state. The spec adds a
precondition that the unlock came at least 600 s after the removal.

### standby-unlocked (DC-51, DC-01)

Whether this monitor's standby reads as a removal at all when nothing is
locked, which decides whether issue 633 needs the lock.

1. Set "Require password after screen saver begins or display is turned off"
   to 1 hour (or Never) for the duration, and put it back afterwards.
2. `capture before`, `trace start`, wait 10 s.
3. `pmset displaysleepnow`. Wait until the monitor shows standby, then 60 s.
4. Wake with a key press (there must be no password prompt; if there is, the
   recording is INVALID by its own forbid rule and is a lock-standby-633).
5. Wait 30 s, `trace stop`, `capture after`, `check`.

The spec needs two displays at the start and the last two-display snapshot at
the end, forbids loginwindow coming to the front (precondition), and guards
`same_display_membership` and the state judge. `removals` in `observed` is the
answer to the question; a removal with a clean end state is DC-01 working; a
removal with windows on the laptop is the same bug as 633 without the lock.

### sleep-renumber (SP-03, SP-04, SP-05)

A desktop macOS replaces during a long sleep with every display still attached
(space 155, stacked, came back as 257 in bsp; memory
`wake-space-renumber-loses-layout`). macOS does this on its own schedule and
not on demand.

1. Both displays attached, the stacked desktop shown. Note every desktop id:
   `rift query displays`.
2. `capture before`, `trace start`.
3. Sleep the Mac (Apple menu, Sleep) and leave it **overnight**.
4. Wake, unlock, wait 30 s, `trace stop`, `capture after`.
5. `rift query displays` again. If no desktop id changed, the recording is
   INVALID for this case (the spec says so); keep it as a lock-standby
   control if the monitor dropped off, otherwise discard it.

The spec needs a `SystemWoke` and a desktop replaced across the wake with the
display set unchanged (precondition relation `desktop_renumbered`), then
guards that a snapshot within five minutes of the wake carries `space_remaps`
with `topology_changed: false`, which is SP-03's fix, plus
`same_display_membership` and the state judge (the stack must still be a
stack). The remap is a decision of the spaces actor, which replay does not
re-run, so only a fresh recording on the merged build judges it there.

### lid-close-wake (DC-07, DC-15, DC-16, DC-52)

1. External attached and on power, the laptop's lid open, windows on both.
2. `capture before`, `trace start`, wait 10 s.
3. Close the lid. Wait **60 s** (the Mac sleeps unless in clamshell mode;
   either is this case, note which).
4. Open the lid, unlock, wait 30 s, `trace stop`, `capture after`, `check`.

macOS reports a pseudo managed display (`78D9F424-D287-45B1-8F2A-89A48675ADA6`)
holding every desktop, `display_set_changed` stays false until wake when the
Mac sleeps, and desktops change display many times. The spec needs two
displays at the start and at the end, and a lid cycle between them
(precondition relation `lid_cycle`: a wake, a snapshot with fewer screens, or
a desktop owner that is not a screen, which is the pseudo display); a wake is
looked for but optional, since clamshell mode does not sleep. It guards
`same_display_membership` and the state judge, and counts the pseudo-display
reports. Checked against `tests/traces/display_churn_clamshell.trace` (an
older build's lid session, recorded before `record_members` existed): every
point and the lid cycle are found, and the membership relation fails there,
which is that session's known damage.

### unplug-slept-through (DC-09, DC-06, DC-15)

1. External attached, windows on both.
2. `capture before`, `trace start`, wait 10 s.
3. Pull the monitor's cable and close the lid **within one second**.
4. Wait 60 s, open the lid, unlock, wait 30 s, `trace stop`, `capture after`,
   `check`.

The spec needs the removal and a wake within ten recorder-minutes of it (the
sleep itself does not count), then guards an Act `settle` within 30 s of the
wake: the first whole report after a wake redoes the settle Dock did not get
to. The state judge here is `grouping`, since the monitor is gone: windows
that shared a desktop before still share one.

### wake-stand-in-destroyed (DC-11, DC-14) — `recheck_after_wake`

1. With the external attached, close the lid (sleep), unplug the external
   while asleep, open the lid and unlock. rift settles the survivor and makes
   a stand-in desktop for the laptop's destroyed one (log line `Made the
   survivor a desktop`). Note its id from `rift query displays`.
2. `trace start`.
3. Destroy that stand-in desktop by hand: switch to it and press the
   `destroy_space` key (Ctrl+Alt+Backspace in the developer's config). The log
   says `A desktop was destroyed while a display is away; the record forgets
   it`.
4. Sleep the Mac with **no display change** (Apple menu, Sleep), wait 60 s,
   wake, unlock, wait 30 s, `trace stop`, `check`.

The spec needs `record_forget` (DC-11's fix) and a wake after it; forbids,
after the wake, a `settle` that moved desktops or sent windows, and (as a
precondition) a display change; and guards `desktops_unchanged` between the
last snapshot before the wake and the settled one: no new stand-in, nothing
reordered. The regression's signature in the log is `Made the survivor a
desktop … gone=<made id>` after a wake with `display_set_changed: false`.

### pseudo-display-replug (DC-21, DC-05) — opportunistic

Seen once, with a Dell U2724D and a P2419HC: a replug whose single report
carries both a departure and a return. Record any replug on hardware that
produces a pseudo display (a hub, a daisy chain, a KVM). Unplug, wait 10 s,
replug, wait 30 s, between `trace start` and `trace stop`. The spec needs a
`reconcile` and forbids a `settle` within 150 ms before it (the settle and the
return ran in one `handle_event`, about 40 ms apart, and the stand-in became
permanent), and guards `same_display_membership` and the state judge.

### fullscreen-game-switch (SA-05, SP-13)

1. `space_switch_method = "auto"` (the developer's setting), scripting
   addition loaded (`rift sa status`).
2. A game fullscreen on one display (Roblox stalled the readback 35 to 50 ms;
   any game that holds the GPU will do). Two or more desktops on each display.
3. `trace start`, then switch by number between desktops of both displays,
   twenty times, a second apart, including into and out of the game's display.
4. `trace stop`, `check`.

The spec needs a fullscreen space in a snapshot and at least one
`sa_focus_space`, then guards `switch_lands`: every switch the addition
answered with 1 is followed, within 1.5 s, by a snapshot that shows the
desktop asked for. The old bug swiped on top of a switch that had landed and
ended on the leftmost desktop. The fix was never confirmed with a fresh live
recording; this is that recording.

## Spec format

`traces/<case>.spec.json`:

- `points`: evaluated in order. Each has an `id`, a `match` (`line`: `Ev`,
  `Act`, `Sys`, `Out` or a list of them; `event` for Ev, `kind` for Act and
  Sys; `where`: a map from a path to a value or an operator), and optionally
  `anchor` (an earlier point) with `within_ms: [lo, hi]` relative to it
  (negative for "before it", `null` for open-ended), `after_all` (it must also
  come after these points), `occurrence` (`first` or `last` in the window),
  `inclusive` (may be its anchor's own line). Flags: `precondition` (missing
  makes the verdict INVALID), `optional` (missing is a note), neither (missing
  is a FAIL). `source` says what the point is evidence of: `input` is what
  macOS and the window server reported, which a replay feeds in unchanged;
  `decision` is rift's own act, which a replay of the merged reactor would have
  to reproduce.
- Paths: `a.b.0` walks objects and lists, a trailing `#` is a length, the
  empty path is the value itself (an `ApplicationGloballyActivated` pid).
  Operators: `>`, `>=`, `<`, `<=`, `==`, `!=`, `in`, `contains`, `has_key`,
  `&` (bit test, for `display_reconfig` flags: ADD is 16, REMOVE 32). A value
  `{"pid_of": "<bundle id>"}` is that app's pid from the recording's
  `ApplicationLaunched` events.
- `forbid`: a `match` that must not appear `between` two points (`start` and
  `end` allowed), or `near` a point `within_ms`. `precondition: true` makes a
  hit INVALID instead of FAIL.
- `relations`, between two points that are snapshots (`SpaceStateChanged`):
  `new_desktop_at_return` (a display listed at both ends came back on desktop
  ids it did not have, after a removal between them), `same_display_membership`
  (every window shown on a display at the first is shown on it at the second,
  from the snapshots' `active_window_spaces`), `desktops_unchanged`,
  `desktop_renumbered` (a desktop replaced with the same display set), and
  `switch_lands` (between any two points).
- `observe`: counts of a `match` between two points, for reading only.
- `state.judge`: `return` or `grouping`, run on `<case>.state.json`.

## Wiring into replay (for the lead)

`spec.evaluate(spec, lines, until_ms, state)` takes a spec, the recording's
lines parsed by `spec.parse_lines`, the replay's divergence point in recorder
milliseconds (`ReplayReport::diverged.ms`), and the sidecar. Nothing at or
after `until_ms` is judged, and a point whose window reaches past it without
having matched is UNJUDGED rather than missing. `spec.py check <case>
--until-ms N --json` is the same from a shell.

What replay can and cannot re-judge: every `input` point and every relation
reads lines the replay feeds in unchanged, so they describe the recording build
and stay true of the recording whatever build replays it. The `decision`
points are rift's own Act lines, which replay does not reproduce today (Act
lines are replay-inert); for the merged build they are judged on a fresh
recording. What a replay does re-derive is the reactor's writes; the cases
whose guarantee shows in writes are the ones where windows are put back on the
returned display, and the trace-golden harness already compares those up to
the divergence point. The recordings should go into its corpus
(`harness/trace-golden/traces/` or `tests/traces/`) as well as here.
