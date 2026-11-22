# standby-lock

The reversal test for the standing decision to keep the fork's display
restoration ([docs/upstream-sync.md](../../docs/upstream-sync.md), "Standing
decision: keep the fork's display restoration"), and the lock, standby, sleep
and wake cases around it. Upstream issue 633 is the test the decision names: an
external monitor goes to standby behind the lock screen, macOS reports it
removed, it comes back on a new desktop id, and the windows stay on the
built-in display. The fork keeps its record-and-return machinery until upstream
survives that cycle, and nothing had ever run it live.

Harness idea 5 in [docs/regression-catalogue.md](../../docs/regression-catalogue.md).
Plain plug and unplug belong to `display-churn`; this harness only adds the
lock, the standby, the sleep and the wake to them.

## What it covers

| catalogue | guarantee | VM scenario | hardware case ([HARDWARE.md](HARDWARE.md)) |
|---|---|---|---|
| DC-51 | while locked rift holds its last display snapshot and resumes at the unlock | `standby-display`, `gate-quiet`, `lock-quiet`* | `lock-standby-633` |
| DC-51, DC-01, SP-04, SP-05 | **issue 633**: a monitor that leaves and returns on a new desktop behind the lock screen gets its windows and tree back, in one pass | `dimlock-633`, `gate-633`, `lock-633`* | `lock-standby-633` |
| DC-04 | negative controls: with restoration off (upstream's behaviour) each cycle must fail | `dimlock-633-norestore`, `gate-633-norestore` | |
| DC-17, DC-18 | a lock held past `GIVE_UP_ON_DISPLAY` (120 s) with the monitor away | `dimlock-give-up`, `gate-give-up`, `lock-give-up`* | `lock-standby-long` |
| SP-03, SP-04 | a desktop replaced with the displays unchanged, as a long sleep does, keeps its layout | `dimlock-desktop-replaced`, `gate-desktop-replaced`, `lock-desktop-replaced`* | `sleep-renumber` |
| DC-51 | the displays' standby: does it read as a removal, and does anything move | `standby-display` | `standby-unlocked` |
| DC-07, DC-15, DC-16, DC-52 | a lid close with the external attached, and the wake | | `lid-close-wake` |
| DC-09 | an unplug the Mac sleeps through is finished at wake | | `unplug-slept-through` |
| DC-11, DC-14 | `recheck_after_wake` does not re-make a stand-in the user destroyed | | `wake-stand-in-destroyed` |
| DC-21, DC-05 | a single report carrying a departure and a return | | `pseudo-display-replug` |
| SA-05, SP-13 | a space switch under a fullscreen game lands once | | `fullscreen-game-switch` |

\* needs the guest's password and a re-armed recovery reboot; see "Unlocking" below.

## What the guest can and cannot do

Found by probing the guest (macOS 27.2, `rift 0.5.10-plus.9+a51dbac1e50d.dirty`)
on 2026-11-22; `run.py --probe` reads all of it again without the VM lock.

- **Display sleep raises a real lock screen, and user activity takes it down
  without a password.** This is the finding that makes the reversal test
  runnable here. The guest's screen lock delay is Never (`sysadminctl
  -screenLock status`: off), yet `pmset displaysleepnow` still makes
  loginwindow start a screen lock (`kLWLockFromDisplayDim`, with the lock
  delay at 2147483647 s), raise its shield, post `com.apple.screenIsLocked`
  and set `CGSSessionScreenIsLocked`. At the next user activity (`caffeinate
  -u`, a pointer move, a key) it unlocks "with 'active user' as the reason",
  about a second later, and asks for nothing (the guest's own log, 05:44:52 to
  05:44:54 on 2026-11-22). So the `dimlock-*` scenarios put a real lock screen
  in front of sleeping displays, which is the setting issue 633 describes, and
  take it down unattended. `standby-display` runs first in every run that has
  them and proves the unlock before anything relies on it.
- **The shortcut's lock works; `CGSession` does not exist.** macOS 27 removed `User.menu`
  and with it `CGSession -suspend`. `SACLockScreenImmediate` in the private
  `login.framework`, which the lock-screen shortcut calls, is present, and the
  real-lock scenarios call it. It has not been called: nothing here locks the
  guest without a proven way back.
- **Unlocking needs the password, which is not known here.** The guest user
  `vm` logs in automatically and has passwordless `sudo`, but neither unlocks a
  console session: killing `loginwindow` logs the session out (rift, the
  monitor and every window go with it), and rewriting the authorization rule
  or the password is a security change this harness does not make. The one
  route is to type the password at the lock screen; `run.py` does that with
  CGEvents at the HID tap (`type_secret`), and whether macOS 27's lock screen
  takes synthetic keys from the session's own processes is the first thing
  `unlock-probe` finds out. If it does not, the guest is rebooted to its
  auto-login (below) and the real-lock scenarios cannot run.
- **The screen lock delay must stay Never.** Every display-sleep scenario
  checks `sysadminctl -screenLock status` first and refuses (SKIP) if it is
  anything else, since the lock display sleep raises would then want the
  password.
- **rift's half of a lock can be simulated.** rift shuts its session gate on
  the distributed notifications `com.apple.screenIsLocked` /
  `com.apple.screenIsUnlocked` (`notification_center.rs`), and any process can
  post those. The `gate-*` scenarios do. They reproduce what rift does
  differently while it believes the screen is locked: topology buffered
  (`screen_refresh ["buffered", false, true, …]`), window-space events
  quarantined, inventory refreshes blocked, one resample after the unlock.
  They do **not** reproduce the lock screen itself, in which the user session
  reads zero screens: the window server goes on reporting both displays, so
  the display-churn path (`attempt_finish_display_churn`, which does not ask
  the gate) forwards the departure and the return as they happen. Whether a
  real lock screen hides them from rift is what `dimlock-633` (and, with the
  password, `lock-633`) measures; the hold readings in its steps say what
  the window server and rift reported while it was up.
- **The simulated gate opens on any app activation** (the Carbon front-switch
  fallback in `process.rs` sends `SessionDidBecomeActive` for every front app
  that is not loginwindow). The fixture leaves a TextEdit on the built-in
  display frontmost and nothing activates an app while the gate is shut; a
  gate that opened early anyway makes the run INVALID, not a pass.
- **Standby**: `pmset displaysleepnow` and `caffeinate -u` work in the guest.
  Whether sleeping displays read as a removal here is recorded by
  `standby-display` (see Baseline below).
- **In the simulated cycle the end state comes back whole without the
  fork's restoration.** With `restore_display_layouts` off, `gate-633` still
  ends with every window back on the monitor in its stack: macOS moves the
  windows back to a returning monitor of the same serial by itself, and the
  spaces actor's remap carries the tree to the new desktop. Only the record's
  acts are missing. So a `gate-633` pass on its end state is not evidence of
  restoration; its act checks (one recorded departure, one Back pass) are.
  `dimlock-633-norestore` asks the same of the display-sleep cycle.
- **Real sleep is out of reach.** A VZ guest does not sleep usefully, and
  rift's sleep and wake come from NSWorkspace's in-process notifications,
  which no other process can post. (In a recording only the wake shows, as
  `SystemWoke`: `SystemWillSleep` and the session events are `serde(skip)`.)
  SP-03's replacement is approximated instead by replacing the desktop through
  the scripting addition while rift's gate is shut.
- **Hardware only**: a lid close and its pseudo display, an unplug slept
  through, a monitor with a real EDID dropping off the bus in standby, a game
  holding the GPU. HARDWARE.md is the protocol for each.

## Unlocking (what the lead has to supply)

The display-sleep lock needs nothing. The shortcut's lock does: the `lock-*`
scenarios and `unlock-probe` lock with `SACLockScreenImmediate`, which wants
the password at once whatever the delay, and they refuse to run without it
(SKIP). Nobody here knows the password, and the harness never guesses one.

**Preferred, no change to `scripts/vm-exec`:** set `RIFT_VM_PASSWORD` in the
host shell that runs `run.py --real-lock`. The host side writes it into the
guest as `~/rift-harness/standby-lock/unlock.secret` (mode 0600) through SSH's
standard input, so it never appears on a command line; the guest reads it once
and deletes it at the start of the run, and the host deletes it again
afterwards. It is never printed or logged.

**If it must come through vm-exec's plist** instead, as `RIFT_VM_PASSWORD` in
the job's environment (the guest reads that first), vm-exec has to add an
`EnvironmentVariables` dict to the plist it writes, next to
`ProgramArguments`:

```xml
<key>EnvironmentVariables</key><dict>
  <key>RIFT_VM_PASSWORD</key><string>…the password, XML-escaped…</string>
</dict>
```

That route puts the password in the SSH command vm-exec builds (visible in
`ps` on the host for the length of the call), in the plist on the guest's disk
until vm-exec deletes it after the bootstrap, and in `launchctl print` output
for as long as the job runs. The secret file has none of those.

**Before the first lock**, `unlock-probe` runs on its own in every real-lock
run: lock, then unlock at once. Every other real-lock scenario SKIPs unless it
passed. If the typed password does not unlock the session within two tries,
the harness writes `~/rift-harness/standby-lock/STUCK-LOCKED` and reboots the
guest (`sudo shutdown -r now`; it comes back logged in, with rift, the monitor
and the scripting addition, in about two minutes). It reboots **once**: while
that file exists it never reboots again, and the real-lock scenarios SKIP,
since without a fallback nothing may lock the guest with a password. A person
deletes the file to re-arm it. vm-exec keeps polling a rebooted job until
`HX_TIMEOUT`, holding the VM lock, so run real-lock scenarios with a short
timeout, or stop vm-exec by hand once the guest is back:

```bash
RIFT_VM_PASSWORD=… HX_TIMEOUT=1200 harness/standby-lock/run.py --baseline --real-lock unlock-probe
```

## Running it

```bash
harness/standby-lock/run.py --list                  # scenarios, kinds, catalogue ids
harness/standby-lock/run.py --probe                 # what the guest can do, read-only, no VM lock
harness/standby-lock/run.py --selftest              # offline: every check fails when it should (1 s)
harness/standby-lock/run.py --selftest --live       # and the negative control in the guest (~4 min)
harness/standby-lock/run.py --baseline              # all VM scenarios -> baseline/<rift version>/
harness/standby-lock/run.py --check                 # again, compared with the newest baseline
harness/standby-lock/run.py --check gate-633        # one scenario
harness/standby-lock/run.py --baseline --real-lock  # adds unlock-probe and the lock-* scenarios
harness/standby-lock/spec.py check <case>           # a hardware recording against its spec
```

The host side runs `scripts/vm-exec --push harness/standby-lock
harness/standby-lock/run.py --guest run …` with `HX_LOCK_WAIT=14400` unless
set, and reads the guest's results from `@@SL-RESULT` lines. Run it in the
background or with a long timeout: it queues on the VM lock. The guest side
refuses to run anywhere but the VM (it checks `kern.hv_vmm_present` and the
user), since it unplugs displays, restarts rift and can lock the session.

**Run time**: about 35 minutes for the ten VM scenarios once the guest is
free (`--baseline` with no names runs them all; name a few to run less), most
of it chaos's reset between scenarios (rift restarted on a fresh layout file,
windows gathered, fullscreen cleared, apps relaunched when a scenario left
fewer than five tiled: 65 to 90 s each). The two give-up scenarios each hold
their lock for 135 s. Measured: `gate-633` 72 s, `gate-633-norestore` 112 s,
`gate-quiet` 111 s, `gate-desktop-replaced` 102 s, `gate-give-up` 239 s.

**Exit codes**: `--check` exits 1 on a regression, 2 when it could not
measure (a scenario INVALID, ERROR or SKIP, the negative control passing, or
display sizes differing from the baseline's), 0 otherwise. `--baseline` exits
1 when the current build fails a scenario or the control passes, which is a
finding, and still writes the baseline.

**A run that leaves rift dead is a failed run.** vm-exec restarts a rift it
finds dead before a run and says `rift is NOT running after this run` when one
dies during it; the host side then records and compares nothing and exits 2.
The guest side checks `pgrep -x rift` after every scenario as well: the
scenario that ends with rift dead is an ERROR, with the tail of
`/tmp/rift.err` in its notes, and the run stops there. A scenario that crashes
rift is itself a finding.

**Geometry as found.** Other harnesses legitimately leave a monitor attached
or move the Dock between runs. Each run records, at its start, the display set
(`dtool list`), rift's visible frame for each display and the Dock's
orientation, auto-hide and tile size, and each scenario records the same for
the fixture it actually ran on (`geometry` in its result). `--check` refuses
to compare across different display sizes and notes a different Dock; the
verdicts here are structural (memberships, trees, gates), so a moved Dock does
not void them.

Every scenario starts from chaos's `reset_between_scenarios` and builds the
same fixture: the guest's own display and its second display (the `vdisp`
monitor, 1920×1080, serial 1, so the monitor that returns is the same one,
with the same display uuid), the three TextEdit documents tiled in bsp on the
built-in, the Safari windows moved onto the monitor and its desktop set to
`stack`. A lost tree comes back as the config's default bsp; two windows in a
fresh bsp tree can look like the old one, a stack cannot. At the end the guest
is left as found: rift restarted on a fresh layout, the monitor attached if it
was, TextEdit and Safari quit if they were not running, the scripting addition
loaded (reloaded if a scenario lost it).

## Verdicts

Each scenario ends PASS, FAIL, INVALID (a precondition failed, so it measured
something other than its name), SKIP or ERROR (the harness itself broke).

- **The end state is the guard.** `judge_return` pairs every desktop before
  and after by the windows on it, never by id, and requires each window back
  on the display it was on, with the companions it had, tiled if it was, in a
  desktop with the same mode, leaf order, orientations and stacks. Then chaos's
  own checks: display count, no limbo, every window on screen, no tiled
  overlap on shown desktops, frames inside a display, no workspace or empty
  desktop leak, and (after an unlock) no overlap lasting a second.
- **The return in one pass** (`gate-633`, `gate-give-up`): a departure record
  (Act `record_members`) that accounts for every tracked window, exactly one
  `pass_done ["Back", n]` after the monitor is back, with a `reconcile` before
  it. These are printed separately from the end-state failures, so a merged
  build whose acts were renamed (TR-04) reads as such.
- **Preconditions** make a run INVALID, never PASS: the monitor must come back
  on desktop ids it did not have (macOS can bring it back on an old one, and
  then the run did not test issue 633); rift's gate must have been shut for
  the whole lock and opened at the unlock (read from the ring: the session
  events are `serde(skip)`, so the evidence is gated refreshes while locked and
  a snapshot with `releases_lifecycle_refresh_quarantine` after the unlock,
  which the spaces actor sets only for a session that was inactive); the
  replacement desktop must really have replaced the old one.
- **The negative control** `gate-633-norestore` runs `gate-633` with
  `restore_display_layouts` set false at runtime (`config set`; the restart in
  the next reset undoes it). It must FAIL. If it passes, the guest's cycle
  comes back whole without the fork's restoration, and a pass of `gate-633`
  proves nothing about it.
- **Facts** (whether standby read as a removal, which record acts appeared,
  whether a remap was seen at the unlock, how many Back passes, whether the
  old desktop was kept while away) are recorded without ids and compared by
  `--check` as changes to review, not regressions.

## False failures and traps in this area

- **A locked screen reports zero screens**, and rift's `query displays` reads
  `[]` while it holds its last snapshot by design (DC-51; memory
  `locked-screen-zero-screens`). Check the lock first: `run.py --probe`, or
  `ioreg -n Root -d1 -a` (`IOConsoleLocked`, `CGSSessionScreenIsLocked`).
- **The simulated lock is not the lock screen.** Under it the window server
  keeps both displays and rift sees the departure as it happens. A `gate-633`
  pass says the record and the gate work together; only `lock-633` or the
  hardware recording says issue 633 is handled.
- **An app activation opens the simulated gate.** A run that focused or
  activated anything while "locked" is INVALID by its gate check; rift itself
  raising a window during a return would do the same.
- **macOS may return the monitor on its old desktop.** Then there is no new
  desktop id to survive, and the run is INVALID, not a pass.
- **Desktop ids renumber at every return**: desktops are compared by the
  windows on them, never by id.
- **Hidden desktops are not arranged**: stale frames there are not failures
  (chaos's geometry checks take shown desktops only).
- **Mid-churn overlap under a second is expected**; the sampler runs only
  after the unlock, when nothing should be moving.
- **`CGDisplayIsAsleep` may never read true for a virtual display**; that is
  recorded as a fact of the guest, not a failure.
- **Do not leave the gate shut.** A run that dies between the two
  notifications leaves rift buffering until the next app activation; every run
  posts the unlock notification at its start and after every scenario.

## The reboot of 2026-11-22

The first `standby-display` (02:44 host time, 05:44 in the guest) read the
session as locked while the displays slept, and the harness, as it was then,
took that reading for a stuck lock and rebooted the guest at 05:45:00, under
its own VM lock. The guest's log shows the lock screen had already gone down
by itself at 05:44:54, on the harness's own `caffeinate -u`: the reboot was
needless. `~/rift-harness/standby-lock/STUCK-LOCKED` in the guest records it;
it is left in place, so no further automatic reboot can happen until someone
deletes it. A lock read during display sleep now counts for nothing until user
activity has failed to clear it, and the display-sleep scenarios never reboot
at all: a lock screen that survives user activity stops the run, with the
guest left as it is (no password is needed; any pointer move or key press
takes the shield down).

## Baseline

See below; filled in from the recorded runs.

## Files

```
README.md        this
HARDWARE.md      the real-hardware protocol, one recording per case, and the spec format
run.py           host entry point (--baseline/--check/--selftest/--probe/--list) and the guest scenarios
spec.py          evaluates a recording against its spec; `capture` takes the state sidecar
traces/          <case>.spec.json now; <case>.trace, .state.json and .notes once recorded
baseline/<rift version>/   MANIFEST.json + one <scenario>.json per scenario
```
