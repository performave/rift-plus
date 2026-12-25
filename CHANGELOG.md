# Changelog

All notable changes to this fork are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html)
with the fork scheme described in [AGENTS.md](AGENTS.md): `<upstream>-plus.<n>`.

Entries describe this fork's changes relative to
[upstream rift](https://github.com/acsandmann/rift), not upstream's own history.

## [Unreleased]

### Fixed

- Closing a desktop and then making two more, after a display change had moved
  desktops between displays, could stop rift until it was restarted: it took
  the new desktops for an unfinished display change, so tiling and every other
  layout command did nothing. A display state rift cannot fully explain is now
  accepted once it has stayed the same for a couple of seconds.
- Reloading the config no longer fails for the rest of the session once a
  desktop has been removed. The reload was refused, so edited app rules had no
  effect until rift was restarted.

## [0.8.6-plus.1] - 2026-12-16

rift-plus now sits on upstream rift v0.8.6. The merge brings in upstream's
0.6, 0.7 and 0.8 releases at once, 262 commits since v0.5.10, and moves this
fork's own work onto the layout engine, reactor and spaces actor upstream
rebuilt in that time. Upstream's notes for each of its releases are on its
[releases page](https://github.com/acsandmann/rift/releases). This section is
what changes for someone upgrading from 0.5.10-plus.9.

### Added

From upstream:

- **A Settings window**, opened from the menu bar's Settings… (⌘,) or with
  the `open_settings` command. It runs in a process of its own and shows
  every setting. It cannot save yet: a save is refused with a message until a
  save is shown to keep this fork's own keys and the comments in your config
  file. Edit the file meanwhile.
- **Overview**, upstream's rewrite of Mission Control after niri's: every
  workspace and its windows at once, driven by the same focus and move
  bindings as the desktop. Off by default; `[settings.ui.mission_control]
  enabled = true` turns it on. Its window previews, on by default, need
  Screen Recording: without that permission the Overview asks for it and
  does not open, so `window_previews = false` is the way to use it without.
- **Binding modes.** A `[binding_modes.<name>]` table is a keymap that replaces
  `[keys]` while it is active, entered and left with the `binding_mode`
  command. The menu bar shows a mode other than the default.
- **A key binding can run a sequence of commands.**
- **Drag and drop actions** (`[settings.drag_drop]`): dropping a tiled window
  on another swaps or stacks them, and dropping near an edge inserts it on
  that side. The fn + drag move upstream turns on by default is off here; see
  Declined from upstream.
- **Minimized, fullscreened and hidden windows come back to the slot they
  left**, with the split sizes they had, in every tiling layout. This
  replaces this fork's own fullscreen slots. A minimized window used to come
  back at the end of the layout, and the windows of an app hidden with Cmd+H
  wherever the layout put new windows.
- **Shared workspaces**, numbered across all displays, as `[virtual_workspaces]
  mode = "global"`. Workspaces stay per display unless you ask for this; see
  Declined from upstream. With shared workspaces the display record is off:
  upstream places the workspaces of a display that leaves, and
  `restore_display_layouts` is ignored, with a warning in the log.
- **Window claims in `rift-client`.** Another program can take a window off
  rift's hands, for scratchpads, always-on-top windows and the like.
- **Focus follows the mouse holds back while a sheet, dialog or popup is
  open**, so crossing another window no longer hides it.
- **App rules can match a window's window-server tags** (`window_tags`).
- **Windows rift parked off screen are brought back in a cascade** if rift
  exits without putting them back itself.
- **The scrolling layout and its gestures were rewritten** after niri's, with
  per-display geometry overrides and `expand_single_column`. bsp gains
  `single_window_aspect_ratio`, and `horizontal_mouse_warp` treats stacked
  displays as side by side for the pointer.
- **The menu bar** can show every display, the active binding mode and a
  fullscreen indicator.

From this fork:

- **A desktop that stands in for a lost one takes its name.** When a display
  comes back and macOS does not bring a desktop back with it, rift puts
  another in its place: one macOS made for the return, or the one rift made to
  hold the windows. With the scripting addition loaded, rift now gives that
  desktop the lost one's name, so macOS treats it as the same desktop from then
  on. A name macOS is still keeping, to bring back with a display that is
  away, is left alone. The payload is now 1.4.0; `rift sa load` reinstalls it.
- **The tile halo also flashes when a window opens straight into the tree.**
  This covers an app rule with `floating = false` tiling a window as it
  arrives, or tiling being the default. Without the ring, the window snapped
  into its slot as if the app had placed itself. Windows rift merely finds,
  when it starts or after a wake or a display change, stay quiet. Set
  `on_open = false` under `[settings.ui.tile_halo]` to turn it off.
- **`rift` takes upstream's new client commands as well as `rift-cli`.** These
  are `rift settings`, `rift query binding-mode`, `rift execute binding-mode
  <mode>`, `rift execute layout switch-preset-column-width [--backwards]` and
  `rift execute load-layout --scope displays`. `rift subscribe` also knows the
  `binding_mode_changed` and `config_changed` events.
- **`rift execute workspace set-layout floating`**, and `floating` among
  `toggle-layout`'s modes. Upstream's client has taken the mode since its
  floating layout arrived in v0.5.9; this fork's own command tree was cut just
  before that, so the floating layout could be reached only from the menu bar
  or a workspace rule.
- **Settings can bind a key to dumping the flight recorder.** The shortcut
  editor offers "Dump flight recorder to file", the same dump as `rift
  execute trace dump <path>`.
- **Settings can bind keys to the desktop commands and the fork's layout
  commands**: switching to a desktop by number, moving a window to one,
  creating and destroying desktops, rotate, mirror, toggling a workspace's
  layout and destroying a workspace.
- **Settings can bind a key to recording a trace.** The shortcut editor offers
  "Record a trace to file", the same as `rift execute trace start <path>`;
  the same binding without a path stops it, as `trace stop` does.
- **A layout file rift cannot read is kept, not overwritten.** Rift saves the
  layout every minute, so a `~/.rift/layout.ron` it failed to load at startup
  was replaced by a fresh layout a minute later, and whatever it held was
  gone for good. The file is now copied to `~/.rift/layout.ron.unread` first,
  and the startup message says so.

### Changed

- **Taking a workspace rule's `layout` away puts the workspace back to
  `layout.mode`**, as upstream has it; 0.5.10-plus.9 left it in the rule's
  mode. A reload that does not change a workspace's configured mode still
  keeps a mode you switched it to at runtime.
- **A stack switched to another layout for the first time keeps the stack's
  order**; 0.5.10-plus.9 put the stack's top window first. Switching back and
  forth still restores each layout as you left it.
- **In `master_stack`, a master you resized stays that size** until
  `adjust-master-ratio` or `balance`. Closing a window, joining, stacking and
  toggling orientation used to put the split back to `master_ratio` each
  time, as upstream's layout now never does; `balance` still does.
- **Switching a desktop to `master_stack` makes the last window in tree order
  the master.** The merged layout engine re-adds the windows in order when the
  mode changes, so with `new_window_placement = master` the last one lands in
  the master slot; 0.5.10-plus.9 kept the window that was shown there.
  Switching back restores the earlier tree exactly.
- **A command that did nothing says so in two more cases.** Rift drops layout
  and display commands while macOS is still changing the displays, and a
  `rift execute trace dump` can fail to write its file. Both now make `rift
  execute` exit 1 and say why, where they used to answer "Command executed
  successfully".
- **`rift execute show-timing` prints its histograms only from a build with
  `--features timing`.** Upstream made timing collection a build feature, off
  by default, since it costs a little on every event rift handles. A release
  build answers that timing collection is disabled and how to turn it on.
- **`rift execute config get` prints the key bindings as
  `binding_mode_specs`**, one list for each binding mode, where it printed a
  single `key_specs` list.
- **`rift query windows` leaves out a window that is minimized, hidden or
  in native fullscreen**, as upstream lists them: it is listed again once it
  is back. 0.5.10-plus.9 listed every window of the workspace.

- **Merged upstream through v0.8.6** (`f13c2513`), this fork's second sync.
  Upstream rebuilt the parts this fork had built on most, so the fork's
  subsystems were ported onto the new code one by one rather than merged
  line by line. What has not landed yet is under Not ported yet.
- **What stays this fork's own**, each for the reason given under Declined
  from upstream: the scripting addition, so windows and desktops move
  between spaces without yabai; the display record, which gives a display
  that comes back its desktops, windows and trees;
  per-display workspaces by default; the `com.performave.rift-plus` signing
  identity, so rift-plus and a stock rift stay apart; rift's input
  tap at the head of the chain; the `[settings.mouse]` modifier drags;
  `rift-cli` as a deprecated alias of `rift`; and unknown config keys dropped
  with a warning, where upstream refuses the whole file.
- **The stack line is upstream's native tab bar**, 28 points high and flush
  against its windows, and it is on by default. `[settings.ui.stack_line]
  enabled = false` turns it off. A `thickness` below 20 points is raised to
  20.
- **The scrolling layout animates by default**, and its gesture has to carry
  a window further past the edge before it switches workspace: 0.55 of the
  screen's width, up from 0.15.
- **An empty `[settings.ui.menu_bar]` table turns the menu bar on**, as
  upstream reads it.
- **`[settings.window_snapping]` is gone**, with the overlap scoring it tuned.
  A drag picks its target by drop zone now (`[settings.drag_drop]
  drop_zone_fraction`). A config that still has the table loads, with a
  warning.
- **Key bindings are read strictly.** A config that binds one shortcut twice,
  puts two keys in one hotkey, uses Fn as a modifier, or has an empty part
  (`Alt ++ T`) is refused as upstream refuses it, and rift then runs on the
  default settings and says so in its log. This fork used to bind the last
  key it read and carry on.
- **A colour with too many components is refused** rather than cut short.
- **Building from source needs Rust 1.100 or newer**, because `cgs`, the
  crate upstream draws its interface with, calls `AtomicUsize::try_update`.
  That includes `brew install --HEAD`, which builds with Homebrew's `rust`.
  A release needs no Rust: it is universal, signed in CI with the same
  certificate and identity as 0.5.10-plus.9.
- **rift-plus installs as an app, `Rift.app`.** Homebrew puts it in the keg,
  `rift` on your PATH runs it, and the service runs it there. macOS keys an
  app's Accessibility grant on the app, its bundle id and signature, where it
  keys a bare program's on its file path too. Every Homebrew version lives at
  a path of its own, which is why the service used to run a copy of rift at a
  fixed path, `/opt/homebrew/var/rift-plus/rift`. That copy is no longer used.
  The app is still `com.performave.rift-plus`, not upstream's identifier, so a
  stock rift and rift-plus stay apart.

  **This costs you the Accessibility grant once**, because until now macOS
  knew rift by its path. After upgrading:
  1. `brew services restart rift-plus`, so the service runs the app.
  2. Approve `rift` under System Settings → Privacy & Security →
     Accessibility. Until you do, it exits at start and launchd keeps
     restarting it.
  3. Remove the old entry for `/opt/homebrew/var/rift-plus/rift` there, and
     the file: `rm /opt/homebrew/var/rift-plus/rift`.
  4. `sudo rift sa install-sudoers`, as after every upgrade.

  The release archive holds `Rift.app`, `rift-cli` and `rift.default.toml`. A
  formula from before this release cannot install it; the tap's formula takes
  either layout.
- **The saved layout carries over to this version, in a new format.** Every
  `layout.ron` this fork has written loads, and so do upstream rift's own
  layout files and files saved with `rift execute save-layout`. Rift now
  writes schema 6, a number neither this fork nor upstream had used before:
  an older build refuses such a file instead of misreading it. Going back to
  an earlier version therefore starts from a fresh layout, and that version's
  heartbeat then saves over the file. This fork's schema 3 and upstream's
  schema 3 were different formats under the same number, which is why the
  merged build has a number of its own.
- **A desktop keeps one arrangement at every display size,** as upstream does.
  This fork used to keep a separate tree for each size a desktop had been
  shown at, so plugging in a monitor that changed the size brought back that
  size's own split ratios. A layout saved by an earlier version keeps, for
  each desktop, the tree of the size it was last shown at, and the others are
  dropped the first time the desktop is shown. Ratios set at one size now
  hold at every size.

### Changed

- **A desktop keeps one layout tree, whatever size its screen is**, as
  upstream does. It used to keep a tree per screen size, so a desktop's
  splits and ratios at the laptop's size were separate from the ones it had
  with a monitor attached or the menu bar taken. Now whatever you arrange
  stays arranged across a size change and the way back; a ratio set at one
  size is the ratio at the other.
- **A tiled window the window server stops drawing keeps its place.** A
  window its app hides rather than closes, such as Spotify's after ⌘W or
  Calendar's popovers, used to be taken out of its desktop's tree so that no
  empty tile was left beside the others. It is now set aside the way a
  minimized window is: still no empty tile, and when the app shows the window
  again it is back in the same slot rather than wherever new windows go.
- **A window its app hides and shows again comes back to its own slot.**
  AppKit apps that hide a window rather than close it (`orderOut:`) report it
  destroyed when it goes, which rift read as a close: the window came back
  as a new one, floated by a catch-all rule. It is now set aside, like a
  minimized window, until it is shown again or really closed.
- **`next_window` and `prev_window` also step through a stack in bsp**,
  which can now hold one: `join_window` gathers windows into a single tile
  there, as it does in the other tree layouts. Outside a stack the keys still
  do nothing.
- **A `[settings.mouse]` modifier move of a tiled window carries it** with
  the pointer and drops it where you let go, as dragging it by its title bar
  does: onto another tile's middle to swap, near an edge to split. It used to
  move nothing until the button came up. Modifier moves of floats, modifier
  and edge resizes, the float-strip takeover and the exact modifier match
  behave as before.
- **Dropping a window near a tile's edge swaps the two when the split would
  leave the window where it already is**, such as the left of two windows
  dropped on the right one's left edge, as upstream has it. It used to
  perform the split, which changed nothing.
- **A window let go in the gap between two tiles goes between them.** The gap
  still belongs to the tile the pointer came from, so the overlay does not
  blink out crossing it, but the drop is the insert on that tile's nearer
  edge, which the overlay shows first. 0.5.10-plus.9 swapped the window with
  that tile.
- **With `[settings.ui.drop_overlay]` off, the default, a drag shows
  upstream's drop preview**, which `[settings.drag_drop] preview = false`
  turns off; it used to show nothing. With the overlay on, only the overlay
  draws, as before.
- **A tile its app resizes on its own is put back in its slot.** Only your
  drag of a tile's edge moves the split now, as upstream reads frame
  changes; an app or another tool resizing a tile by one edge used to move
  the split too.
- **A saved desktop whose display is missing when rift starts waits for that
  display**, as upstream has it: its layout is kept for the display's return,
  and the windows saved on it come back as new windows wherever macOS put
  them, so a catch-all floating rule floats them. 0.5.10-plus.9 gave them
  their saved tiled or floating state on whatever desktop they were on, in a
  fresh tree.

### Fixed

- **Desktops are told apart by macOS's own name for them, not only by their
  number.** macOS gives every desktop a uuid that it keeps across a reboot
  and gives back to a desktop it revives when a display returns. Rift now
  reads it, saves it with the layout and goes by it:
  - After a reboot that renumbered desktops, each layout went to whichever
    desktop now had its old number. A desktop deleted earlier shifted every
    later one along by one.
  - A returning display whose desktop macOS revived behind one it had just
    made got its windows on the new desktop.
  - Two desktops coming back at once were refused as ambiguous, and neither
    kept its layout.
- **Dock no longer dies when rift stops waiting for the scripting addition's
  answer.** If rift hung up before the addition replied, the reply killed Dock
  (SIGPIPE), and Dock's state for every desktop went with it.
- **`rift execute config set` refuses a key it does not know**, as
  0.5.10-plus.9 did, instead of reporting success and changing nothing. A
  value printed by `config get`, unset options and all, can be set back.
- **A config without a `[settings.layout]` table gets the documented default for
  `move_across_displays`.** It was `true` when the table existed without the
  key and `false` when the table was missing altogether. Both read `true`
  now; a config that sets the key is unaffected.
- **The mouse and focus switches under `rift execute config` take `true` or
  `false`.** `set-mouse-follows-focus`, `set-mouse-hides-on-focus` and
  `set-focus-follows-mouse` accepted no value, so they could only ever turn
  their setting off. Run without a value, they now ask for one.
- **`layout unjoin`, `consume-or-expel-window` and `join-window` no longer
  crash rift in bsp.** On a window with two levels of splits above it, the
  first two left the tree damaged, and so did joining two windows that share
  a split under another; the menu bar's next look at the tree took rift
  down. The merged layout engine keeps stacks the way upstream does, where
  the commands cannot do that.
- **Switching to a desktop whose only window rift does not manage no longer
  hands focus to Finder.** When rift found nothing of its own on the desktop
  you switched to, it focused the empty desktop, which belongs to Finder, even
  though macOS had just focused the window that was there. Premiere, after an
  update stopped its manage rule from matching, showed as focused for a split
  second and then lost to Finder. macOS then remembered Finder as that
  desktop's app and brought it back on every later switch. Rift now leaves
  focus alone when macOS has focused a window there that rift does not manage.
- **The float toggle works in apps that keep focus on a small attached
  window.** Some apps never give keyboard focus to their main window. Cra
  keeps it on a bar attached along the bottom of its browser window, and that
  bar is not one of the windows the app reports to rift. Rift only knew the
  bar as "the window in front", did not recognise it, and dropped every
  command aimed at the focused window, so the float toggle in Cra did
  nothing. Rift now asks macOS which window a window it has never seen
  belongs to, and treats focus on the bar as focus on the browser window. A
  newly opened window that belongs to no other window is left alone, as
  before.
- **An app that relaunches itself gets its windows back on their own
  desktops.** An update or a crash restarts an app as a new process, and
  macOS opens its windows on whatever desktop is showing at that moment.
  Claude updates itself that way while the screen is locked, so at the next
  unlock its window sat on the first desktop and its own desktop was empty,
  which looked like the desktops had not come back from sleep. Rift now
  remembers where an app's windows were when its process ends. If the same
  app launches again within a minute, each window it brings back with the
  title of an old one goes to that window's desktop before it is tiled, and
  keeps any float or tile choice you made for it. Time with the screen locked
  or the Mac asleep does not count toward that minute. A window the app opens
  later, or after a quit-and-start-again that took longer, opens where you
  are. Sending a window to another desktop needs the scripting addition, and
  rift only does it when the desktop is on the display the window came back
  on.
- **Desktops no longer reorder themselves at every wake after a display
  change.** If rift deleted an empty desktop just before a display left, it
  could still count that desktop as one macOS had destroyed. While that
  display stayed away, every wake then put the survivor's desktops back in
  the order rift had recorded, so a desktop you had moved kept jumping back to
  the front. Rift now drops a desktop from its records as soon as it deletes
  it. An empty desktop that disappears is also no longer a reason to reorder
  anything.
- **An app that restarts itself is no longer left unmanaged.** Rift used to
  get one chance to take an app on, when it launched. Claude installing an
  update and relaunching seconds after a wake lost that race: for hours every
  command on its window did nothing, with "the focused window is not managed"
  in the log, until rift was restarted. Rift now takes on any app it has no
  record of as soon as that app comes to the front, or when a command finds
  it there.
- **`space switch right` on the last desktop, or `left` on the first, does
  nothing.** With no desktop that way rift fell back to a synthesized swipe,
  and the swipe landed one desktop the other way instead.
- **Closing a window by its id closes that window, not the one in front.**
  Rift closes a window by making it the app's key window and then sending the
  app Command-W. An app that read the key before the focus change landed
  closed whichever window had been in front, and in an app already in front
  the focus never moved at all. Rift now raises the named window as a focus
  does, waits up to a second for the app to report it focused, and closes
  nothing if it never does.
- **`query displays` follows a desktop moved within its display.** After a
  desktop was dragged to another place on the same display, `space_ids` kept
  the old order until something else changed, while `space switch-to N`
  already counted the new one, so an index read off the list switched to
  another desktop. The order is read from the window server when asked.
- **A command aimed at something that is not there says so.** `workspace
  switch 999`, `display focus --index 99` and `space switch-to 99` reported
  success and did nothing; they now exit 1 and name what they could not
  find.
- **`rift query workspaces --space-id` and `query workspace-layout
  --space-id` no longer create a workspace** for a desktop rift does not
  know. They answer with an empty list.
- **`save-and-exit` answers before rift exits.** Its client used to wait for
  a reply that never came, until it gave up.
- **An open context menu leaves the focus on the window it was opened on**,
  as in 0.5.10-plus.9. Upstream's key-window query took the menu for the
  window it is attached to, a window of the menu's own on no desktop, so
  while the menu was open `rift query windows` named no window focused.
- **Release binaries keep their symbols**, as this changelog has said since
  0.5.3-plus.1. The release profile stripped them all along, a setting
  inherited from upstream, so a crash report from a Homebrew install could
  not name a single function of rift's. The download is about a tenth larger.
- **A recorded trace replays the apps' window inventories as rift received
  them.** A trace now records the inventory requests rift had in flight when
  it began, so the replay asks each app with the token rift asked with. It
  used to take a recorded inventory only when its own request count happened
  to match rift's, and drop the rest as unsolicited.
- **Replaying a trace no longer carries out the file commands it recorded.**
  A trace that caught the layout heartbeat or a save replayed it, writing the
  replay's layout to whatever path the recording machine had used, a
  `~/.rift/layout.ron` included; two of the traces every `cargo test` replays
  hold one. Saves, dumps, restores and `save_and_exit` are now counted and
  left out.
- **A display that was away when rift restarted gets its layout back when it
  returns.** The display record lived only in memory, so restarting rift
  while a monitor was unplugged lost it: the monitor came back to a fresh
  desktop, its windows in a new, balanced bsp tree, and its old desktop stayed
  on the laptop, empty. The record is saved in `layout.ron` now, and a
  restart picks it up, as long as the windows' apps are still running.
- **A window you move while a monitor is unplugged stays where you put it.**
  At an unplug, rift moves the laptop's windows onto the laptop's new
  desktop and notes those moves as its own. When macOS had already put a
  window there, the note was never cleared. Your next move of that window
  was then taken for rift's own and not remembered. When rift stopped
  waiting for the monitor, it sent the window back. A move now counts as
  rift's only if the window lands where rift sent it.
- **Swapping one display for another no longer costs you a desktop.** Waking
  the Mac on the laptop screen when it went to sleep on the monitor alone
  (lid shut), or the other way round, could make macOS delete a desktop,
  pile its windows onto your first one, and add a blank desktop in its
  place. Rift then removed the blank one as clutter. Rift kept no record of
  a change where no display stayed, so nothing put things back. It now keeps
  one. The old display's desktops become the new display's, and the
  windows go to the blank desktop with their layout. Rift also no longer
  removes a blank desktop macOS made until it has checked whether that
  desktop stands in for one it lost.
- **Upstream's fixes from 0.6.0 to 0.8.6 come with the merge**, among them
  crashes on a keyboard layout change and on promoting a window to master,
  bsp trees that held a window twice, focus lost after closing a window or
  stolen by a popup, Java apps and apps that turn regular only after their
  first window shows, and `manage = true` for `AXDialog` windows.

### Not ported yet

Parts of this fork that are not back on upstream's code yet. Each line goes
when its part lands.

- **Saving from the Settings window** (see Added).

### Declined from upstream

Taken in by merging upstream v0.8.6, and left out inside the resolution:

- `643ee84f` (shared "global" workspaces on by default). Workspaces stay per
  display unless `[virtual_workspaces] mode = "global"` asks otherwise. This
  fork's display record keeps a disconnected display's desktops and brings
  them back when it returns, which shared workspaces have no way to do.
- `80d54f0d` (append the input tap after existing HID remappers). Rift's tap
  stays at the head of the chain, so no tap installed earlier can swallow its
  hotkeys. Whoever needs a Hyper-key remapper to see keys first can ask for a
  setting.
- `c4551653` (sign as `git.acsandmann.rift`), which would make rift-plus and
  a stock rift one program to macOS. `92e086d3`'s `Rift.app` is taken, under
  this fork's identifier (see Changed), and so is its version stamp in the
  embedded Info.plist; its `rift service` changes are not.
- The default-on `fn` + drag window move of `dd4f3d99` (`[settings.drag_drop]
  action1 = "move"`). It is off unless asked for: this fork's modifier drags
  are `[settings.mouse]`.
- `4309b11b`'s eviction-ordinal and native-layout recovery, for as long as the
  display record runs, since both would move the same windows back, each from
  its own idea of where they were. With `restore_display_layouts = false`, or
  shared workspaces, the record is off and upstream's recovery runs.
- The workflows `tag.yml` (it auto-tags every push that changes `Cargo.toml`),
  `docs.yml` (`b391d560`; it dispatches to upstream's docs repository) and
  `rust.yml` (`89c907f2`, `d9fce409`, `e2d6f316`; this fork's CI is
  `test.yml`).
- Upstream's release workflow (`250d9923`, `96dd46dc`, `22a69793`), which
  publishes to upstream's tap and docs; this fork's keeps its own signing
  contract. Two of its ideas are taken: the two architectures build side by
  side, in one cargo invocation rather than on a runner each, and each binary
  is checked to hold both before it is signed.
- Upstream's README edits (`dcaaaa8d`, `b391d560`, `0fc841ef`), which are
  about upstream's own README.

## [0.5.10-plus.9] - 2026-11-12

0.5.10-plus.8 was tagged but never released, so this release also carries its
changes, listed under 0.5.10-plus.8 in
[CHANGELOG.md](https://github.com/performave/rift-plus/blob/main/CHANGELOG.md).

### Changed

- **Releases are signed with an Apple Development certificate and no longer
  notarized**, because there is no paid Apple Developer account behind them
  for now. The Developer ID that signed earlier releases has been revoked, and
  macOS now kills those binaries at launch, so 0.5.10-plus.7 and earlier no
  longer start. The new certificate means Accessibility has to be granted once
  more after this upgrade: remove rift's old entry in System Settings > Privacy
  & Security > Accessibility and approve it again. After that the grant
  survives upgrades as before. A Homebrew install never needed notarization,
  because Homebrew does not quarantine what a formula installs. Signing and
  notarization stay in the release workflow, behind the `MACOS_SIGNING`
  repository variable (see `docs/ci-setup.md`).

### Fixed

- **A window macOS is not drawing never gets a tile, however it got into the
  layout.** A window an app has hidden or closed without destroying, such as
  Spotify's main window after ⌘W, used to be taken out of the layout only when
  you switched desktops or when rift re-read the app's windows. Any other path
  could put it back as an empty slot beside your real windows. Toggling
  between bsp and stack was one such path: it brought those windows back on
  every toggle, and dragging a window onto one of the empty slots filed it
  under another desktop, where the float and tile keys could no longer reach
  it. rift now checks every tiled window on a shown desktop right before it
  lays that desktop out, so no path can give a hidden window a slot. The
  toggle also no longer re-adds windows that were taken out of the layout.
- **A window dropped onto a tile stays on the desktop you dropped it on.**
  rift filed the dropped window under whichever desktop macOS listed the
  tile's window on, and the two can disagree: macOS moves windows behind
  rift's back when a display is plugged in, and keeps listing a window it has
  stopped drawing wherever it last was. The dropped window then stayed on
  screen but belonged to no layout there, and the float and tile keys did
  nothing to it. The desktop whose layout drew the tile now decides, and
  macOS is asked only when no layout holds the window.
- **The trackpad space switch animation works again on macOS 27.2.** 27.2
  moved Dock's code, and the scripting addition only ever searched forward
  from where each routine used to start, so it found none of them: the swipe
  went back to Dock's own spring, and dock.spaces, add and remove space and
  the animation-time patch went missing too, though every one of them is
  byte-for-byte unchanged. When the usual search misses, the addition now scans
  all of Dock's code and takes a match only if it is the one place the pattern
  fits, so the next update that merely shuffles Dock needs no new release.
  The 27 patterns also match the `arm64e.x1` half of Dock that newer chips
  run, whose functions begin with a different instruction.
- **Switching desktops through the scripting addition no longer crashes Dock
  on macOS 27.2.** 27.2 renamed the Dock call that answers which desktop a
  display is showing, and an unknown call raises inside Dock. It went
  unnoticed only because the addition could not find Dock's spaces at all;
  with the fix above it would have taken Dock down on the first switch. The
  addition now asks Dock which spelling it has.
- **Desktops move between displays again on macOS 27.2,** which is how rift
  puts a monitor's desktops back after you replug it, and how it orders a
  display's desktops. 27.2 moved Mission Control out of Dock and took Dock's
  own way of moving a desktop with it, so every move rift asked for did
  nothing, silently, and rift counted it done. The addition now moves a
  desktop the way Mission Control does on 27.2, with one window server
  transaction, and then has Dock re-read the layout so its own order (what
  ⌃← and ⌃→ step through) agrees. `rift sa status` no longer asks for the
  desktop picture manager, which 27.2 does not have and the move no longer
  needs. `OSAX_VERSION` is `1.3.8`; run `sudo rift sa load`.

## [0.5.10-plus.8] - 2026-10-13

### Added

- **Tiles keep clear of docks drawn by other apps.** macOS gives no app a way
  to reserve screen space, so rift only ever made room for Apple's Dock, and
  windows tiled underneath a third-party one such as DockDoor Pro. rift now
  finds the dock of each app in `settings.layout.external_docks` against its
  screen edge, measures the bar itself through Accessibility (the window around
  it is often far wider, room for magnified icons and labels), and keeps that
  much of the display free, giving it back while the dock is hidden. DockDoor
  Pro is listed by default. See [docs/external-docks.md](docs/external-docks.md).

### Fixed

- **Focusing a display works when a fullscreen app is involved.** A display
  showing a native-fullscreen app has no desktop rift manages, so rift could
  not tell it was the display you were on, and measured the direction from
  another one: from a fullscreen DaVinci Resolve on the laptop, focusing the
  display to its right did nothing. Focusing *onto* that display only moved the
  pointer and left the keyboard where it was. rift now goes by the display
  holding the menu bar, which follows keyboard focus into fullscreen, and
  focuses the fullscreen window when it arrives.
- **Floating windows no longer end up hanging off a display's edge when their
  desktop changes display.** Moving a desktop to another display, whether by
  dragging it there in Mission Control or by plugging a monitor in or out, lets
  macOS place its windows wherever it likes, and it often left floating ones
  partly past the far edge. rift only brought back a float that was almost
  entirely off screen, and only right after a display change. Now any floating
  window on a desktop that has just changed display is nudged the shortest
  distance that puts it wholly on screen, once the desktop is showing. A few
  seconds on, a window you park off the edge yourself stays where you put it.
- **Plugging a monitor in no longer leaves blank desktops behind.** macOS
  mints a desktop for the arriving monitor, and often another for the laptop,
  and rift only removed one that was empty at the moment it looked, which it
  rarely is: macOS parks the laptop's windows on it until rift sends them
  home. Both were left, empty, on either display. A desktop macOS minted for a
  display change is now removed as soon as nothing is on it, no display is
  showing it, and it is not its display's only desktop, which for the
  monitor's own is once you have moved a desktop of yours onto it.
  This now holds for any change of displays, not just the first monitor
  joining the laptop: plugging a second monitor in beside the first used to
  leave two blank desktops on the laptop, which closing the lid then carried
  onto the monitor.
- **No more empty tiles for windows that are not there.** An app that hides
  a window rather than closing it (Spotify's main window, Calendar's popovers,
  Preview for a minute after a close) could leave rift holding a tile for it,
  an empty slot beside the real windows, once a display change, wake or
  desktop switch announced the window again. rift now takes the tile from any
  window the window server is not drawing on a desktop it is showing, however
  it got there, and gives it back if the window is shown again.
- **A monitor that was away a long time gets its own desktops back.** When
  it returned after rift had stopped waiting for it, a blank desktop macOS
  minted for the plug, with windows parked on it, was taken for one of yours
  and moved to the laptop. That could be the monitor's only desktop, so macOS
  minted it another, and the monitor's own desktops, placed after it, went to
  the laptop as well. Now the minted desktops stay where macOS made them until
  they can be removed, a desktop is never placed after one that has left the
  display, and a window macOS shows on every desktop no longer makes any one
  of them look occupied.
- **A window sent to another desktop is the one in front when you get
  there.** macOS brings forward whatever was frontmost on a desktop the last
  time it was shown, so after `move_window_to_space`, following the window put
  a different app on top of it. The window you sent now gets focus when you
  next arrive on that desktop, whether by `follow = true`, `switch_to_space` or
  a swipe.
- **Switching a workspace's layout and back keeps the arrangement.** bsp ->
  stack -> bsp rebuilt the tree from the stack, with the window on top first
  and the rest in an arbitrary order, so windows swapped places and every split
  and ratio was lost. Returning to a layout now restores the tree you left,
  with any windows that closed or opened in the meantime taken out or added.
- **A floating window stays floating when you unminimize it.** Minimizing
  dropped the window's floating mark, so it came back into the tiling tree
  and stayed there until you floated it again by hand.

## [0.5.10-plus.7] - 2026-09-28

### Fixed

- **Closing a Preview window gives its tile back straight away.** Preview
  closes a window but leaves its window-server window behind, hidden, for up
  to a minute, and rift kept any window the window server still knew about:
  the closed window's tile stood empty beside its neighbour until macOS let
  go. A window its app says it destroyed, and that is no longer drawn, is
  now treated as closed.

## [0.5.10-plus.6] - 2026-09-28

### Fixed

- **Switching tabs in a tabbed window no longer untiles it or leaves ghost
  tiles behind.** macOS keeps each tab of a Finder, TextEdit or Preview
  window as a window of its own, and switching tabs hides one and shows
  another at the same spot. rift read the hidden tab as a window gone
  fullscreen and the shown one as a stranger: under a float-everything rule
  the tab you switched to floated and its neighbour took the whole screen,
  and switching back could put hidden tabs back in the layout as empty
  tiles. A tab switch is now recognised as one, and the tab brought forward
  takes the place, tiled or floating, of the tab it replaces. Closing a tab
  hands its place to the next one.

## [0.5.10-plus.5] - 2026-09-28

### Fixed

- **A tiled window no longer covers its neighbour after a monitor comes
  back.** While the monitor settles, a window can be alone on its desktop for
  a moment and be written full width; the app's answer to that arrived after
  its neighbour had come back, and rift took it for the window being made
  fullscreen within its tile. In the seconds after a display change, a new
  size with no drag behind it is now put back in its tile instead of being
  read as a resize.
- **A window rift moved while monitors were still settling is moved again
  if the move did not take.** macOS can drop a move made in the middle of a
  display change without a word, and rift, which remembers where it sent the
  window, went on believing the window was there -- a TextEdit stayed
  stacked on its neighbour after two monitors were plugged in together. In
  the seconds after a display change, a move left unanswered is now sent
  again.
- **A floating window is no longer put off screen after the displays are
  rearranged.** rift keeps a float's place in screen coordinates, and those
  move whenever the arrangement does: unplug a monitor that was main and the
  laptop's screen moves to where the monitor's was. A float rift restored
  from its remembered place -- a window on a desktop nobody had been showing
  -- was written to where the laptop's screen used to be, off it, with macOS
  leaving a sliver showing. A float rift places now goes on the screen
  showing its desktop.
- **A monitor unplugged for more than two minutes gets its desktops back
  when it returns.** While a monitor is away rift keeps a record of where
  everything was, and lets the monitor go after two minutes of display
  reports without it, so that a lid shut for the rest of the day does not
  hold everything else up. Using the laptop meanwhile is what keeps those
  reports coming: an LG unplugged for eight minutes was let go, and when it
  came back its desktops stayed on the laptop -- the laptop showing the LG's
  desktop with its windows squeezed onto it, and the LG an empty one. rift now
  remembers a display it let go, and treats that display coming back as the
  return it is.
- **A monitor that arrives as main no longer takes the laptop's windows with
  it.** macOS hands the arriving monitor the desktop the laptop was showing
  -- sometimes only its id, the windows left behind on a new desktop, and
  sometimes windows and all, the laptop given an empty one. Either way the
  laptop's windows ended up on the monitor: in the first case rift, putting
  the laptop back as it was, sent every one of them to that id. The monitor
  keeps the desktop it is showing, and the laptop's windows and their layout
  come back to the laptop's.
- **Stepping through a stack no longer takes two presses after a restart.**
  An app that hides its window instead of closing it, like Spotify, left that
  window in the saved layout. rift put it back into its stack at startup and,
  because the app reported no windows at all, never took it out again. Next
  and previous window then stepped onto the hidden window and showed nothing.

## [0.5.10-plus.4] - 2026-09-25

### Fixed

- **Opening a file warps to its window every time, not only sometimes.**
  0.5.10-plus.2 made the pointer follow a window focused before rift knew of
  it, but the double-click that opened the file still counted against it: a
  focus change within half a second of a click is taken to be that click's
  doing, and Preview usually answers faster than that. A window that did not
  exist when the click landed cannot have been what it aimed at, so the click
  no longer holds the pointer back from it.

## [0.5.10-plus.3] - 2026-09-25

### Fixed

- **A floating window you used is the one focus comes back to.** Focusing a
  floating window was recorded only in one app-wide slot, never as the window
  last used on its workspace. On a display where everything floats -- Xcode
  and the app it runs -- switching away and back landed on whichever window
  the workspace had recorded long before, not the one just used.
- **Tiled windows are put back after a monitor is swapped for another.** The
  check added in 0.5.10-plus.1 -- a window's real frame, not rift's record of
  it, for a few seconds after a display change -- was timed from the window
  server's own clock, which does not move when one monitor is unplugged and
  another plugged in straight after. It now also counts from when rift
  finished handling the change. And a window found out of place while its
  last write was still unanswered was skipped as "already requested" by every
  arrange until none came: it is now looked at again once that write has had
  its second.

## [0.5.10-plus.2] - 2026-09-25

### Fixed

- **Focus in an Excel Find panel belongs to its own workbook.** A child
  window rift does not manage -- Excel's Find panel, Lightroom's filmstrip --
  counts as focus on the window around it, and rift told which window that was
  by frame: the first sibling whose frame contained the panel. One app's
  documents in a stack share a frame, so all of them contained it, and focus
  in one workbook's Find panel went to whichever sibling came first. Switching
  away and back then raised that other workbook. rift now asks the window
  server for the panel's parent and uses frames only when it does not say.
- **The pointer follows a window that opens already focused.** Opening a PDF
  from Finder hands focus to Preview's new window a few milliseconds before
  rift has discovered it. With `mouse_follows_focus` on, there was no frame to
  aim at yet, so the warp was dropped and nothing tried again: the pointer
  stayed on Finder. The warp is now held for up to a second and made once rift
  has the window and has placed it.
- **Closing an app's last window gives focus back.** Close the PDF and
  Preview stays in front with nothing to show: macOS moves focus nowhere, so
  keys go to an empty app and the pointer stays where it was. Focus, and with
  `mouse_follows_focus` the pointer, now go back to the window you used
  before, on whichever display it is. This applies only when the window is
  really gone; hiding, minimising and leaving fullscreen are unaffected, and
  an app with a window left still gets focus on it from macOS.

## [0.5.10-plus.1] - 2026-09-25

### Added

- **`query displays` reports each display's desktops in Mission Control
  order**, as `space_ids`, beside the `active_space_ids` / `inactive_space_ids`
  split it already had. The split cannot be zipped back together -- it throws
  away where the shown desktop sat -- and that position is exactly the index
  `space move-window` and `space switch` take. Anything scripting those
  commands had to guess at the numbering the user sees; now it can read it.

### Changed

- **Merged upstream through v0.5.10** (`c345d6a7`), the first sync since the
  fork diverged. Sixty-one commits, twenty-five files with conflicts, and one
  file that was not a conflict at all: upstream folds `actor/event_tap.rs` and
  `actor/gesture_tap.rs` into `actor/input.rs`, so this fork's edge-drag resize
  and drag coalescing had to come across with them. Notable upstream work now
  in: the display-churn gate released on an edge rather than a level (a
  screenshot overlay was costing 320 inventory refreshes and 241 raises), bulk
  window attributes, the combined input tap, `move-workspace-to-display`, the
  floating layout system, and an IPC memory-leak fix.

### Fixed

- **Focus goes back to the window you were using before.** With several
  windows of one app on a display, sending the focused one elsewhere --
  another display (`display move-window`) or another workspace
  (`move_window_to_space`) -- and then returning landed on whichever window
  the tree offered, rarely the one that had been in use. A workspace
  remembered only its last-focused window and forgot it the moment that
  window left. It now keeps a short history and falls back through it.
- **Switching desktops no longer swaps tiles.** A window that had once left a
  desktop could keep a fullscreen slot for it after it was tiled somewhere
  else. Switching desktops makes the window server show the new desktop's
  windows before rift hears that the desktop changed. So switching to the
  window's own desktop looked like a return from fullscreen to the old one:
  rift pulled the window into the old desktop's tree and replayed the
  arrangement the slot had saved, and two tiles traded places on every
  `switch_to_space`. The slot is now used only when the window server has the
  window on the slot's desktop; a slot left over from a move is dropped.
- **Tiled windows no longer sit on top of each other after a monitor
  arrives.** macOS moves windows to where they last were on a display as it
  arrives, and does not always say so -- Safari's windows moved without a
  single report, and a write rift made in the middle of it was undone just as
  silently. rift believed its own record of where it had put them, found them
  "already there" and left them overlapping until something else made it look.
  For a few seconds after a display change it now checks each window's real
  frame before deciding it is in place.
- **A floating window stays with its desktop when a monitor arrives as main.**
  With another monitor away, plugging one in that takes the menu bar makes
  macOS replace the laptop's desktop: the tiled windows moved to the
  replacement, but a floating one could land on the new monitor, and rift --
  looking for the desktop it had recorded, which no longer existed -- left it
  there. It now follows the windows recorded beside it.
- **Moving a desktop onto a monitor takes all its windows with it.** Dragging
  a desktop onto a monitor in Mission Control moves it before rift hears of
  the move, and rift went on laying the desktop out for the screen it had
  left: a window written at that screen's coordinates landed on the desktop
  the screen was showing and was left behind. rift now holds the layout of a
  desktop the window server has already moved until it has caught up.
- **A window alone on a desktop is no longer mistaken for a fullscreen one.**
  In bsp, a report of a window's frame matching the whole tiling area was read
  as the window being made fullscreen within the gaps -- but that is simply
  the tile of a window that has the desktop to itself. The mark outlived a
  second window joining, and the first went on covering the whole desktop
  over it. Only a window sharing its desktop is now read that way.
- **A floating window is no longer left almost off screen by a display
  change.** macOS moves the windows on a monitor that leaves, but not one that
  still has a sliver on a display that stayed -- a float that straddled onto a
  monitor or sat at its edge was left with a few pixels showing when the
  monitor was unplugged or moved. rift now brings such a window back onto the
  display showing its desktop, in the seconds after the change; a window
  parked off screen at any other time is left where it is.
- **A layout keeps its splits when the screen changes size.** In bsp, the
  first time a desktop was shown at a new screen size -- a monitor moved to
  the other side of the laptop takes the Dock with it, one that becomes main
  takes the menu bar -- rift rebuilt the layout by adding its windows one at a
  time, so splits came back in whatever direction insertion chose: two windows
  stacked one above the other came back side by side. The layout is now
  copied as it is.
- **Undocking from two monitors puts both monitors' windows aside.** When
  displays leave, macOS destroys the desktop each was showing, and rift makes
  a stand-in desktop for its windows. It did that for the first destroyed
  desktop only, so the second monitor's windows were left merged among the
  laptop's, out of their layout, and came back floating. Every destroyed
  desktop that held windows now gets its own.
- **Using a second monitor while another is away no longer scrambles the
  laptop.** Unplug the office monitor, use one at home, unplug that: rift was
  still going by its record of the laptop from when the office monitor left,
  moved the laptop's windows back to the desktops of then and out of their
  layouts, and they came back floating. A monitor the record never knew
  leaving now brings its picture of the laptop up to date; windows waiting
  for the office monitor still go back to it.
- **Unplugging a monitor no longer leaves a window hanging off the laptop's
  screen.** macOS moves windows for a display change a moment before rift
  hears of it, and an arrange in that moment laid the laptop out at its old
  place in the arrangement: with the laptop below an ultrawide, unplugging
  the ultrawide wrote a floating window below the bottom of the laptop's
  screen, and macOS left a sliver of it in the corner. rift now holds an
  arrange for a display the window server has already moved until it has
  caught up.
- **A stale minimum size no longer pins a window.** rift read the minimum an
  app declares once, when it found the window, and a minimum that later
  dropped held the window at the old figure for good, because the layout never
  asked for less. A window seen smaller than its minimum now lowers it to what
  was seen.
- **A modifier-drag resize no longer moves the window the opposite way.** A
  press in the half of a tiled window next to the screen edge picked that
  edge, which has nothing to trade width with, so the layout took the change
  out of the other edge in the other direction: dragging left moved the left
  edge right. The press now takes the edge that can move, and it follows the
  pointer.
- **Plugging in a display no longer takes a window off the laptop for good.**
  macOS moves a window it remembers on the arriving display there a moment
  after rift has repaired the arrival. rift left it there, took the external
  as its home from then on, and gave it a desktop of its own on the laptop at
  every unplug. It now sends the window back to where it was.
- **Making another display main no longer sends a window over to the old
  one.** When the arrangement changes, macOS moves a window whose position now
  falls in the other display's part of it to that display's desktop. rift knew
  where the window belonged but could not put it back because it was not
  there; it now sends it back when that happens during a display change.
- **A fullscreen window stays fullscreen when another window joins the
  layout.** Splitting a new window in rebuilt the fullscreen window's place as
  an ordinary one, so any window arriving while another was fullscreen --
  opened, or coming back after a replug -- took the fullscreen away, and the
  next toggle turned it on again rather than off. Separately, putting a window
  back after native fullscreen no longer restores a layout from before a
  layout command you have given since.
- **A window that will not shrink to its slot is noticed every time.** A
  resize rift had asked for was taken off its books whenever the window
  server confirmed the window was on the desktop it had always been on, which
  every visibility refresh does. The app's answer then had nothing to be
  checked against, so a window answering with its minimum instead of the size
  asked was accepted as it was -- Safari stayed 574 wide in a 460 slot, across
  the edge of its display, the shape of a window left over the seam. A resize
  stays on the books until its window reaches the frame asked for -- or for a
  second without an answer, after which it is sent again rather than left
  "already requested" for good.
- **A window stays with the others when a display takes over as main.** While
  macOS moves windows for a display change, its notices of which desktop a
  window is on flicker; one said Safari had moved to another desktop while the
  window server itself said it had not, and rift filed Safari there, apart
  from the rest. During a display change the window server's own answer now
  wins over the notice.
- **Windows keep their order when one is sent home after a replug.** The
  report that a window is back could come while it was still on the desktop
  macOS had dropped it on; rift restored the layout then, could not place that
  window, and used up the record of where it went anyway, so on arriving a
  moment later it was inserted beside its old neighbour the wrong way round.
- **A slow app is no longer taken to refuse its size.** rift learns an app's
  minimum size from a window answering a resize with a larger size -- and an
  app that simply had not applied the resize yet answers exactly the same way.
  Learnt from one reply, a TextEdit's old full height became its minimum and
  its neighbours were laid out 80px tall. rift now asks a second time and
  learns the size only if that is refused too.
- **A window macOS drops on the wrong desktop during a replug comes home to
  its own slot.** rift sends such a window back, and on the way it leaves the
  desktop it was dropped on; that removal was recorded as the window's new
  place, overwriting the slot it was going home to, and it came back at the end
  of the layout instead. A window rift is sending home keeps its slot.
- **A window macOS moves before a display change no longer drops out of the
  layout.** macOS relocates windows a moment ahead of telling anyone a display
  has changed, sometimes past the edge of every display rift knows of. rift
  worked out the window's desktop from that frame, took it out of its tree
  for another desktop, and never put it back -- it read as floating. A moved
  frame no longer changes a window's desktop while the window server still
  has it on the old one, unless you are dragging it.
- **Plugging a different monitor into the same port keeps your windows
  put.** While the display that left is away, macOS can carry a window it
  remembers on the newcomer onto it the moment it attaches, and rift tiled it
  there alone. The departure record still has the window on a desktop that is
  here, so rift now sends it back -- only while macOS is moving windows for the
  change; a window you move there afterwards stays.
- **A window leaving native fullscreen finds its slot after a display
  change.** The slot waits on the desktop the window left, and a display
  change can give that desktop a new id while the window is away. The slot
  kept the old id, so the returning window matched nothing and was tiled
  wherever it landed. Slots now follow their desktop to its new id.
- **Plugging in a display no longer squeezes tiles to slivers.** As a display
  arrives, macOS moves windows to where they last were on it -- resized,
  cascaded, partly off the display they are still on -- a beat before the
  display change reaches rift, which read those frames as the user dragging
  tile edges and moved the splits past the edge of the screen. The next
  arrange gave a window a 115px slot. A frame moved as a whole, or off the
  window's screens, is no longer taken for a resize; the window is laid back
  into its tile once the display change has settled. (Putting it back at once
  was tried: the moves come in the same instant as the display change, and a
  write then used geometry about to be wrong, moving the window onto the other
  display.)
- **A display that takes over as main no longer strands a window on it.**
  rift repairs what macOS scrambles when a display arrives from a snapshot
  taken as the first window leaves its tree. On a plug where macOS had only
  moved window frames by the time the arrival was seen there was no snapshot,
  and the repair was skipped. It is now taken from the live trees, which are
  still the state from before the arrival.
- **Unplugging soon after plugging in keeps the desktops' order.** A
  departure records the layout from a snapshot taken as the first window
  leaves, and that snapshot was treated as current for ten seconds -- so an
  unplug a few seconds after a plug recorded the trees the plug's own late
  window moves had left, and the return had no order to put back. A snapshot
  now lapses three quiet seconds after its last window leaves.
- **A window moved between displays is not given a false minimum size.**
  macOS resizes a window it carries to another display, and rift took the
  reply to its own resize, arriving mid-move, for the app refusing to go
  smaller. It learnt that size as the window's minimum and would not lay the
  window out narrower. Sizes answered within five seconds of the window server
  moving windows for a display change are no longer learnt.
- **A window sent home after a display returns stays tiled.** The window
  server can report a window leaving the desktop it has just arrived on while
  answering, in the same breath, that it is on that desktop and drawn. rift
  acted on the report: the window left its tree and was marked hidden while it
  stayed on screen, neither tiled nor floating, and the tile key did nothing
  for it. Such a report is now ignored.
- **No stand-in desktop for a desktop that had no windows.** When macOS
  reaps an empty desktop at an unplug -- one it minted the laptop when an
  arrival took the desktop it was showing -- rift made a stand-in "for its
  windows" anyway, every cycle, and the last one was left behind.
- **Replugging no longer leaves an extra desktop behind each time.** When an
  arriving display takes the desktop the laptop was showing, macOS mints the
  laptop a fresh one, and rift retires it -- but it cannot go while shown, and
  the next departure recorded it as one of the laptop's own. Its going then
  read as a loss: rift made a stand-in for an empty desktop, and the return
  kept macOS's next fresh desktop as its replacement. Desktops rift is
  retiring are no longer part of what a departure records.
- **The layout is saved again after rift destroys a desktop.** Destroying a
  desktop rift made for a display change -- a stand-in, or one macOS minted
  for a return -- detaches its workspaces but leaves them in place, because a
  stale workspace key elsewhere crashes rift. The save rejected exactly that
  state ("workspace ... is not indexed"), so from the first such desktop until
  rift restarted nothing was saved: the autosave failed every minute,
  `layout.ron` froze, and the next start found it too old to restore. The
  same check backs the snapshot a departing display's record is taken from.
  Saves now leave detached workspaces out of the file.
- **`next_window` / `prev_window` step through a stack again.** The upstream
  merge re-applied upstream's version of the cycle list on top of this fork's,
  shadowing it: the fork asks the layout for *every* window, upstream for the
  visible ones. In a stack those are the same single window, so the list had
  one entry and stepping through it landed back where it started -- alt-n and
  alt-p simply did nothing. The hidden members are the whole point of the
  command, and a test now says so.

- **A destroyed desktop is matched against its replacement on whichever
  display macOS put it.** The pairing ran display by display: a desktop the
  window server destroyed could only be matched against fresh desktops on the
  display that lost it. macOS makes no such promise -- a recorded clamshell
  trace has a space change display twenty times in one session, and the abuse
  trace fifteen -- so whenever the replacement was minted on the other display
  it was unfindable, the destroyed desktop got nothing to stand in for it, and
  its windows had nowhere to go. From the outside: windows on the wrong
  desktop, and a desktop missing. Matching is now global and scored on what is
  actually on each desktop, since the windows are the only thing a churn does
  not renumber; display and position remain as tie-breaks, worth less than a
  single shared window.

- **A reordering nobody asked for is put back.** A desktop whose windows came
  back in a different order was taken to have been rearranged by the user, and
  its recorded tree was left alone. But after the fact the user's reordering
  and the window server's are the same thing -- the same windows, a different
  order -- so a churn that rebuilt a tree had its rebuild preserved as though
  it had been asked for. The record now notes the layout commands rift runs
  rather than inferring them afterwards; the window server issues none.

- **A stack survives a display attach.** Windows leave a tree one at a time
  during a churn, and rift snapshotted each one's slot as it went -- so the
  second window's snapshot was a tree the first had already been cut out of,
  and the third's was missing both. Restoring them in arrival order let the
  last to arrive overwrite the rest with the most threadbare reading: the same
  windows, the same stack, a different order, and no stack at all once the
  container had been left empty long enough to be pruned. The snapshot taken
  once before the first window left was already correct for all of them, and is
  now what they come home to.

- **Dragging the outer edge of a window at the screen's edge resizes it.** No
  split owns that edge -- the rightmost window's right edge is the screen's,
  not a boundary between two windows -- so the walk up the tree found nothing
  to move and returned silently, in both directions, for the whole gesture.
  Whether a drag did anything came down to which half of the window the press
  landed in, which is what made it look intermittent and app-specific. The size
  being asked for is still reachable through the boundary the window does have,
  which is what it now moves.

- **A churn stops leaving one desktop behind.** When a display leaves, rift
  makes a desktop to hold the windows of the one macOS destroyed, and destroys
  it again when the display comes back and its windows have somewhere better to
  be. That was a single attempt: finding windows still on it -- which is the
  normal state the instant the return pass ends, and the certain one when the
  pass ends on its three-second deadline rather than on their arrival -- rift
  dropped the desktop from the list and never looked at it again. A moment
  later the windows landed on the replacement and rift's own desktop was left
  standing empty, on no record and owned by nobody, one more after every churn
  that ran slow. It is now kept and looked at again on every space change,
  exactly as a desktop a display is still showing already was.

- **Deleting a desktop no longer shuffles the one you land on.** To rift, a
  deleted desktop looks exactly like one macOS has renumbered, and for those
  it carries the old layout onto the desktop now shown -- which, after a
  delete, overwrote the arrangement of the desktop you landed on. rift now
  skips that for a desktop it deleted itself, as `space destroy` and its
  keybind do.

- **Plugging the display in no longer scrambles the one already there, even
  when rift has no record of it leaving.** rift remembers where everything was
  when a display is unplugged, and puts it back when it returns. But a display
  can arrive with nothing to return to -- after rift restarts or is updated
  while you are undocked, or around a lid close -- and macOS reshuffles then
  too: it can switch the laptop to a fresh empty desktop and move windows off
  the one you were using, breaking up stacks on the way. rift now records the
  display that was already there at that moment and puts its desktops, windows
  and layouts back, leaving the new display as macOS set it up.

- **A window no longer drifts off its desktop a little further with every
  replug.** After a display returns, rift sends home any window macOS put on
  the wrong desktop -- but it then refused to believe the window had arrived,
  and kept it filed under the desktop it had left. The next unplug recorded
  that as the window's home, and the next replug moved it there: onto a
  different desktop each cycle, until it ended up hidden and untiled on a
  desktop nothing was showing.

- **Plugging a display in no longer reshuffles the desktops of the one you
  already had.** rift remembers a layout per screen size, and going back to a
  size it had seen before brought back the layout it had there -- as it was
  the last time, not as you had arranged it since. Plugging in a display that
  becomes main takes the menu bar off the other one, which counts as a
  different size, so a replug could reorder a desktop's windows or turn a split
  round, and unplugging put it back, which made it look like the churn's fault.
  A remembered layout is now kept only when it is still the same arrangement,
  so a screen size keeps its own proportions without undoing what you did.

- **A window coming back from native fullscreen is put back where the layout
  wants it.** It could be left covering the whole display, on top of a
  perfectly good tiling, and stay there. rift skips writing a window's frame
  when the frame it has recorded already matches what the layout wants -- but
  macOS resizes a window for fullscreen itself, and the report of that is not
  always one rift keeps, so the recorded frame could be the one rift last wrote
  while the window was actually full-screen-sized. Every arrange after that
  compared the right answer against the wrong record, concluded there was
  nothing to do, and the window never moved again. Reproduced with a display
  attached: the layout said 61x1239, the window was at 0x2550, and it stayed
  there through twenty seconds and every arrange in them.

- **`query windows` reports `min_size`** — the smallest size rift will grant a
  window: the app's own declared minimum where it gives one, and otherwise the
  figure rift has inferred from watching the app refuse. It is what a resize is
  clamped against, and nothing could read it before, so an overlap between two
  tiled windows gave no way to tell rift's arithmetic from an app rendering
  larger than the slot it was handed. Omitted rather than reported as zero when
  rift knows neither.

- **`query windows` reports `is_tiled`.** `is_floating` only ever said whether
  a window was in the *floating* set, and a window can be in neither: one away
  in native fullscreen, or on a desktop rift has not laid out, is in no tree
  and is not floating either. Anything reading `is_floating: false` as "tiled"
  counted such a window into a tiling it has no part in. The two flags together
  now name that third state rather than hiding it.

- **A window on a desktop you have never visited comes back from a churn.**
  When a display leaves, rift records where everything was so it can put it
  back. That record was built from the layout trees, and the trees only cover
  desktops rift has laid out, which in practice means desktops that have been
  shown. A window sitting on a desktop you have never switched to is in no
  tree -- and `query windows` reported it as tiled, because it was not floating
  either -- so it was absent from the record, and the desktop macOS merged it
  onto is where it stayed. From the outside: one window does not come back with
  the rest of its desktop. The record now fills that gap from the snapshot
  taken before the churn, which knows where every window was whether or not it
  had a tree. Established by test rather than by the churn battery, whose
  run-to-run spread is wider than any difference one fix of this size makes.

- **A spasmed resize no longer walks the window the wrong way.** Dragging a
  window's edge fast -- eight or nine presses a second, reversing direction --
  moved it steadily *against* the hand, and a burst of equal left and right
  swings that should have ended where it began walked a window from 617px to
  460px and later to 260px. Every press captured the base its gesture measured
  from by asking the app where the window was, and an app reports a frame or
  two behind while writes are still in flight, so at that rate the base was
  always stale and usually smaller than the window really was: `base + dx` then
  came out below the current width for a drag moving right. Not a jump at the
  end, a steady pull the wrong way for as long as the gesture lasted, which is
  what made it read as the window resizing in the opposite direction. A tiled
  window's base now comes from its layout, which is the authority on where it
  is, and rift remembers where it drove a window rather than where it aimed.

  Three smaller faults of the same shape came with it: a gesture ending exactly
  where it began reported nothing at all, so the window kept the peak of the
  swing; coalescing dropped a gesture's final write for the same reason; and
  more than one frame in flight per window let the writes arrive out of order.
  Measured after: zero drift over a spam of whole press-drag-release cycles,
  and exact travel in all six directional cases.

- **A modifier-drag resize survives an app that is slow to apply it.** The
  resize worked and then undid itself a few milliseconds after the button came
  up, on ChatGPT and Zen. An app's move notifications trail rift's writes, so
  the last of them are generated before the release and delivered after it; an
  Electron app slow enough to have applied none of the writes -- they pile up
  and supersede one another -- answers with the frame it had before the drag
  began. Measured against the frame rift last asked for, that reads as a window
  refusing to shrink, and the minimum learnt from it was exactly the size the
  user was dragging away from: the next arrange pinned the tile back at it.
  Refusals are now ignored for as long as the drag's echoes keep arriving,
  which is what the neighbouring check already did for the same reports.

- **A desktop a departed display handed over is laid out for its new screen.**
  macOS carries a leaving display's desktops to a survivor with their trees
  intact, but the survivor goes on showing its own, and rift only ever arranged
  the desktop each display shows. The visitors kept the frames the geometry of
  a display that no longer exists gave them -- off the edge of the remaining
  screen, or piled on top of one another at identical coordinates -- while rift
  still counted them tiled. Each adopted desktop is now caught up once, when it
  arrives.

- **A window that opens on a desktop nobody is showing is laid out anyway.**
  The arrange pass visits the desktop each display shows, and — since the fix
  above — an adopted one, once. A window arriving in the background on any
  other desktop was admitted, filed in that desktop's tree and counted tiled,
  and then never given a frame: it kept whatever the app asked for, which for
  an app restoring its saved window is wherever it last sat. In the VM guest
  that was Safari at `(2600,260,1324x856)` on a Mac whose one screen ends at
  x=2550 -- off the edge of everything, in the window server and not only in
  rift's record, and it stayed there until a display churn happened to force
  the desktop to be arranged. Such a desktop now asks for one more visit.

- **The mouse gestures survive the sync.** Upstream's event tap subscribes to
  mouse down and up but not *dragged*, because it acquires drags through AX.
  This fork drives modifier drags, the tile-edge grab and the float-strip
  takeover from the tap itself, so taking upstream's mask captured every press
  and left nothing to continue it — Cmd-drag did nothing at all. Nothing failed
  to compile, every test passed, and the whole display-churn battery was
  identical, because none of it touches the pointer. Found by driving the mouse
  (`scripts/handson.py`). Restoring the subscription also made modifier-drag
  *resize* work, which it had not before.

- **A floating layout no longer loses a stack, or a window's frame, to an app
  rule.** `LayoutMode::Floating` is a layout whose tree *is* the arrangement:
  every window in it floats already, and the tree holds their frames. A rule
  matching `floating = true` was still taking the window out of that tree the
  way it does for a tiling layout, which dropped the frame and dissolved any
  stack the window had been joined into -- to grant the rule something it
  already had. It is now a no-op there.

### Declined from upstream

- `bff0dfdf` (allow duplicate `app_name` when a rule has another matcher).
  This fork's own `2f78a132` keys the duplicate check on the whole matcher,
  which subsumes upstream's field-by-field version.
- `83f3b666` (experimentally ignore `AXUIElementDestroyed`). It puts the whole
  handler behind a feature flag that returns early; this fork has a more
  careful fix in the same place -- `remove_stale_windows` for apps that never
  fire window-closed, and `is_current_window_element` so a late destroy for a
  superseded element cannot tear down its replacement.
- `9d6913cb` / `a3e6bfb7` (the docs workflows). `docs.yml` dispatches a
  rebuild at **acsandmann/rift-docs**, upstream's own docs repository, and
  fails with "Resource not accessible by personal access token" on every push
  touching `Cargo.toml`, `Cargo.lock`, `config.rs`, `rift-cli.rs`,
  `rift.default.toml` or the protocol crate. Removed for the same reason as
  the release workflow: it targets upstream's infrastructure.
- `072411b4` (release workflow). It targets upstream's tap on macos-14 and
  undoes this fork's pinned runner, hardened-runtime signing and notarization.
- The direct `CGEventSource::button_state` read in `sys/event.rs`. This fork's
  `get_mouse_state` goes through `trace::observe`, and the recorded traces in
  `tests/` depend on being able to answer it offline.
- Upstream's duplicated `rift-cli` command tree, which this fork replaced with
  a thin shim over `rift_wm::cli`.

## [0.5.5-plus.5] - 2026-09-21

### Changed

- **The fork answers to a name of its own: `com.performave.rift-plus`.** Every
  identifier rift is known by was still upstream's `git.acsandmann.rift` — the
  bundle id, the launchd label `rift service install` writes, the Mach
  bootstrap name the CLI looks up, and the scripting addition's two bundles.
  Sharing all four with upstream means a rift-plus and a stock rift cannot tell
  each other apart, and on a machine with both, one quietly answers for the
  other.

  **This costs you the Accessibility grant once.** macOS keys that grant on the
  signing identifier, which is taken from the bundle id, so the first rift-plus
  to start under the new name is a stranger to it: rift exits 1 until you
  approve it again under System Settings → Privacy & Security → Accessibility.
  The old entry is left behind and can be deleted.

  Nothing else needs doing by hand. An agent installed under the old label is
  unloaded and replaced the next time `rift service install` or `rift service
  start` runs, and until then `status`, `stop` and `restart` still find it; a
  `rift-cli` from this release still reaches a rift that started under the old
  Mach name, which is what keeps the CLI answering in the window between the
  binaries being swapped and the service restarting.

### Fixed

- **`rift service restart` no longer calls a healthy install missing.** On a
  Homebrew install — which is every install from the tap — the launchd job
  holding rift is Homebrew's, under `sh.brew.rift-plus`, and `rift service`
  only ever looked for the plist it writes itself. `restart` and `stop` failed
  with `service file '…/git.acsandmann.rift.plist' is not installed` while rift
  was running perfectly well in front of you. Both now act on whichever known
  job is actually loaded — the one `rift status` has been naming all along.
  `rift service start` learned it too, so it kickstarts the job already there
  instead of bootstrapping a second one beside it, which is the arrangement
  that leaves the loser respawning into the log every ten seconds.

- **Windows are no longer stranded on the wrong desktop after a display comes
  back.** The return pass waits only for the windows that look misplaced at the
  instant it runs, and the window server goes on reassigning desktops for
  several seconds after that. A window it moved in that window used to stay
  wrong for good, because the record that knew where the window belonged was
  dropped along with the pass — in one captured case a window arrived on the
  wrong desktop 1.24s after the pass reported itself finished and sat there for
  51s, until it was dragged back by hand. The record's answer now outlives it
  by a few seconds: a window that turns up somewhere the pass did not put it is
  sent home, once, and only while the window server itself says it has been
  moving windows for a display change — so a window *you* move in those seconds
  stays where you put it.

- **An unreadable config no longer stops rift from starting.** A config key the
  running binary does not know — after a downgrade, or a rollback — used to
  abort the parse, which launchd answered by respawning, so a single line left
  you with no window manager and a restart loop. Unknown keys are now reported
  and skipped, and the rest of the file still applies; a config that is broken
  in some other way is reported and rift starts on the defaults.

## [0.5.5-plus.4] - 2026-09-21

### Added

- **`mouse.edge_resize`.** Drag the boundary between two tiled windows to
  resize them, with no modifier held — what every other window manager does and
  what a stock rift does not, where resizing means reaching for a floating
  window's edge. The drag moves the boundary, so both neighbours resize
  together, and it changes the split ratio rather than writing a frame. Only
  interior boundaries are grabbed: the outer rim of the layout has nothing to
  trade space with, so an app's own edge-resize there is left alone.
  `mouse.edge_grab_px` sets how close the pointer has to be (default 8).

- **`ui.drop_overlay.tint`.** The wash of colour over the drop region was a
  fixed system blue at 0.28 alpha, and that alpha is most of what reads as
  frost: it is laid *over* the Liquid Glass material rather than through it, so
  no amount of `clear_style` gets past it. It is now `[r, g, b, a]` in the
  config, left out for the blue it always was. Pair a lower alpha with
  `clear_style = true` for a pane you see through rather than a tinted slab.

### Fixed

- **A press no longer panics the input thread when `mouse.edge_resize` is on.**
  The edge hit test read the mouse settings off the tap's own state cell, which
  the mouse-down handler already holds mutably, so the first click killed the
  input thread with "RefCell already mutably borrowed". The settings are passed
  in now.

- **Modifier-drag resize is smooth rather than stepped.** Updates were rate
  limited to one every 68ms — yabai's interval — which is a visible 15Hz
  staircase. The limit was not arbitrary: each update lays out the workspace,
  the reactor's channel is unbounded, and a rate it could not drain grew a
  queue until the window trailed the cursor and went on moving after the button
  came up. The reactor now collapses a run of drag updates into its last
  sample, which is lossless because each one carries the movement since the
  press rather than since the previous update. An update it cannot keep up with
  is dropped instead of queued, so the gesture clocks itself and the interval
  could come down to 8ms.

- **A modifier-drag resize no longer animates.** The arrange it requested was
  not marked as a resize, so with `layout.animate` on, every update started a
  fresh animation that the next update replaced — the window never reached the
  frame it was given and permanently lagged the cursor.

- **The space switch animation survives a Dock restart.** The animation lives
  inside Dock, because that is where the addition's payload lives, so anything
  that restarts Dock takes the setting with it — and a Dock *crash* is silent:
  Dock is back in a blink and the only sign is that the swipe has gone back to
  its own timing. The same gap swallowed the setting at every boot, where rift
  sent it immediately after kicking off `run_on_start` and so, since those
  commands run on their own threads, usually before `sudo rift sa load` had put
  a payload in Dock to receive it. rift now supervises the addition: a
  handshake every couple of seconds, and when the payload it knew is gone it
  asks for the addition back — running the user's own `run_on_start` line, with
  `sudo -n` so it can never wait at a prompt — and replays the settings the old
  payload was holding. Startup is the same path, which is why nothing has to
  assume `run_on_start` finished first. rift will not load an addition that
  `sa uninstall` removed, and with no `sa load` line to run it says so once
  rather than each time it looks.

- **Two app rules may share an `ax_role` again.** Validation treated a repeated
  `ax_role`, `ax_subrole`, `app_name`, `title_regex` or `title_substring` as a
  duplicate rule wherever it appeared, so the documented shape — an
  app-specific rule above a catch-all, both naming `AXWindow` — made the config
  invalid. Validation gates every reload, so the effect went well past a
  warning: `rift execute config set`, edits to `config.toml` and the reload
  `sudo rift sa load` asks for were all rejected, silently, leaving rift
  running on whatever it started with. A rule is now a duplicate only when its
  whole matcher repeats, which is the only case where the later rule can never
  match. A rejected config change also says so in the log, and the two lines
  that announced success before validation had run — `Updated <key> to <value>`
  and `Config reloaded successfully` — now wait until there is something to
  announce. `sudo rift sa load` likewise no longer reports that rift re-applied
  its settings when rift refused the reload.

- **The drop overlay no longer stops showing for the rest of the session.**
  The overlay's panel is built once and kept, and it was ordered on screen only
  on the edge of a `visible` flag kept beside it — correct exactly as long as
  nothing but rift's own `hide` ever takes the panel off screen. When something
  else did, the flag stayed true, the edge never came round again, and the
  overlay was gone for good while every other part of the drag — the target,
  the drop zones, the swap itself — went on working, which is what made it read
  as random. Only a config reload brought it back, because a reload is the one
  thing that throws the panel away. Both overlays now ask the panel whether it
  is on screen instead of remembering, so any frame can put it back, and the
  first one that has to says so in the log. The tile halo carried the same
  latch and is fixed with it.

- **A deactivated space no longer answers every layout command with silence.**
  `toggle_space_activated` hands a macOS space back to macOS, and until now the
  only trace of that was one `WARN` line per command in the log: the reactor
  saw no active space, returned no change, and the CLI reported "Command
  executed successfully". On a float-by-default configuration, where the tile
  key is the only thing that ever tiles a window, a space left deactivated —
  by an accidental keypress, or carried onto a fresh space id by display churn
  — presents as two or three particular apps that "refuse to be tiled", since
  the apps that happen to live on that desktop are the only ones affected.
  Layout commands on an unmanaged space now fail with a message naming the
  cause and the way back, so `rift execute ...` reports it and the log says it
  once rather than once per keypress.

- **A layout command aimed at an unmanaged window says so too.** The sibling
  of the above, and the one that fires while the space is perfectly healthy:
  a command targeting the focused window is dropped when that window is in
  neither the tiling tree nor the floating set, which is the state a window
  falls into after `WindowFocused ignored: ... not in active layout`. It was
  an `INFO` line; it now fails the command with the window in front and the
  engine's idea of focus named, which is the pair that identifies the stale
  focus behind it.

- **Space activation changes are logged.** Nothing recorded when a space was
  deactivated or why, which left no way to tell an accidental toggle from a
  disabled marker carried across a space id churn after a display came and
  went. Both paths now log at `INFO`.

## [0.5.5-plus.3] - 2026-09-18

### Added

- **`only_first_window`, for apps whose other windows are documents.** An app
  rule with `floating = false` tiles every window its app opens, and most apps
  open more than one kind. Outlook's drafts and message windows, a browser's
  Library and Page Info: each one split the desktop the moment it appeared. The
  usual answer is a `title_regex` exception, and it does not hold. Those windows
  report the same `ax_role` and `ax_subrole` as the main window, carry no size
  constraints to tell them apart, and are titled with whatever the user typed —
  an Outlook draft is `<Subject> • <account>` against a main window of
  `<Folder> • <account>`, two arbitrary words in the same position. Every
  pattern that works is one the app can invalidate by existing, so the list
  only ever grows.

  The difference that does hold is ordinality: the window worth tiling is the
  one the app opens for itself, and everything after it was spawned from that
  one. `only_first_window = true` applies a rule only while the app has no
  tiled window, leaving later windows to fall through to whatever comes next —
  a float-by-default catch-all, in the configuration this is for.

  It asks whether the app has a *tiled* window rather than whether one has been
  seen, which is what makes it survive the cases a counter would not. Close
  every window and reopen the app and it tiles again, because at that moment
  nothing of the app's is tiled. A splash screen cannot take the slot either:
  Outlook's is an `AXUnknown` window that fails admission, so it is never
  tiled, and a rule that counts appearances would have lost the slot to it on
  every launch.

  It is app-wide rather than per-desktop, because a draft opened from a desktop
  the main window is not on is still a draft; the cost is that an app cannot be
  auto-tiled on two desktops at once, which is the trade the key exists to
  make. It does not count toward rule specificity — it narrows *when* a rule
  applies, not which window it describes — and a rule setting it with no
  matcher is still ignored for having no matcher.

- **A focus ring confirms that the float toggle landed.**
  `[settings.ui.tile_halo]`, off by default. Under a float-by-default config
  the float toggle is the only thing that pulls a window into the tree, and it
  is also the one command whose effect can be entirely invisible. A window the
  user has already sized by hand frequently lands on a frame it was practically
  sitting on, so nothing moves; a window that joins a stack covers the windows
  already there exactly, so nothing moves *and* the result is actively
  misleading. Either way the key reads as broken when it worked.

  A ring in the accent colour the user chose in System Settings now springs
  onto the window's new frame, holds, and fades — inward when the window joins
  the tree, outward and in a neutral grey when it leaves, so the direction is
  legible from the motion without reading the colour. A stacked landing draws a
  fainter rim for each window sharing the stack, up to two, because the depth
  is the only thing on screen that distinguishes it from an ordinary tile.

  The ring is drawn *inside* the window's own edge rather than around it. The
  inner gap between two tiled windows is a handful of points, so a ring outside
  the frame lands on the neighbour, and two windows tiled in a row would flash
  rings into each other. The spring's overshoot is what makes the arrival read
  as a snap, and it carries the ring briefly past the frame — inward, where
  there is room. Nested rims take their corner radius from the outer one less
  their inset, so the curves stay concentric; macOS 26 ships that rule as
  `NSViewCornerRadius.containerConcentric`, and it is one subtraction here.

  Deliberately not gated on whether arrange actually wrote any frames, unlike
  the mouse warp it sits beside: a toggle that moves nothing writes nothing and
  reports no change, and that is the case the ring exists for. It respects
  Reduce Motion by dropping the travel and fading in place. Unlike the drop
  overlay it uses no `NSGlassEffectView` and so has no macOS 26 floor — glass
  is a filled shape, and an outline of it would need four bars merged by an
  `NSGlassEffectContainerView` on a rule documented only as "sufficiently
  similar". Its timer runs only while a flash is on screen.

### Changed

- **`space create` and `space destroy` go by the pointer.**
  `settings.space_target`, `"pointer"` by default; `"focus"` restores the old
  behaviour. Both commands used to act on whatever `CGSGetActiveSpace` named,
  which is the desktop of the display that owns the menu bar. Switching the
  *other* display to an empty desktop moves neither, because an empty desktop
  has no window that could take the focus — so a destroy aimed at the empty
  desktop in front of you took the desktop you were working in, windows and
  all. The workaround was to click the empty desktop first.

  The pointer is the signal that survives that, and it agrees with the intent
  in both directions: you reach a desktop on another display either by
  gesturing on that display or through a rift command that warps the pointer
  there, and when you do mean the desktop holding the focused window, the
  pointer is almost always on that display too, because that is where you were
  working. Emptiness is deliberately not the rule — the choice is between
  *this* desktop and *that* one, and keying it on whether a desktop happens to
  be empty would be wrong precisely when it mattered, and unpredictable in the
  meantime. The pointer falls back to the focused desktop when it is over no
  display rift manages, so a pointer parked off-screen changes nothing.

  Not fixed by moving focus with the switch instead: that is what
  `follow_space_switch_across_displays` does, and loosening its gate is what
  once carried the user away from an app they had just activated. The
  addition's destroy takes an arbitrary desktop id, so nothing here needed the
  target to be focused in the first place.

- **Layout state is keyed by workspace rather than by native macOS space.** The
  space in that key was redundant: workspace ids come from one slot map shared
  by every space, so they identify a workspace on their own. It was also a key
  macOS owns and re-mints — it destroys a desktop at an unplug and mints a fresh
  one at the replug — so every layout had to be carried by hand from the dead id
  onto the new one, and a carry that missed left a tree stranded under an id
  nothing pointed at any more. That is how a stacked desktop came back tiled.
  Keyed by the workspace there is nothing to carry, and one of the two
  remap paths is gone outright. Layout files written by earlier versions are
  migrated when they load.

### Fixed

- **A destroyed desktop now finds its replacement by its windows, not by
  list order.** macOS destroys a desktop on unplug and mints a fresh one on
  replug, and the two had to be paired for the tree to go back. They were
  paired by zipping two lists — the desktops that vanished against the ones
  that appeared, in the order macOS reports them — which is right only when
  macOS lists a replacement where the old one stood. When it does not, a
  desktop's tree lands on the desktop next to the one holding its windows and
  every window follows it there.

  A destroyed desktop cannot be identified, because it no longer exists, so
  the only thing that can speak for it is what outlives it: the windows that
  were on it. Window server ids survive a churn, an unplug and a restart of
  rift; desktop ids survive none of them. Each destroyed desktop now takes the
  fresh one holding most of its windows, best match first. Order remains the
  tie-break and the answer when the windows cannot speak — an empty desktop
  has nothing to match on — so a churn that moved nothing pairs as it always
  did.

- **A display that never comes back no longer holds up the whole return.**
  The return runs only once every recorded display is back, which is what
  makes it one coherent diff rather than a series of guesses; the cost was
  that a display which never returned wedged it for good. A laptop screen
  opened out of clamshell joins the record, and shutting the lid again leaves
  the record waiting on a display macOS has switched off — so nothing was ever
  put back, and rift settled the survivor over and over instead while macOS
  pulled the same windows off the desktop it kept putting them on.

  A recorded display the window server has stopped listing *at all* — not
  merely showing nothing, which is what a display mid-churn does — is given up
  on after two minutes. Its desktops are forgotten the way a desktop destroyed
  while a display is away already was, its windows are filed wherever they
  next turn up, and the displays that did come back reconcile without it. The
  survivor is never given up on.

  Two minutes because giving up on a display that does come back costs its
  trees: the return has nothing to pair it with and restores nothing, so the
  windows are not lost but nothing puts them back either. At twenty seconds
  that happened to a monitor unplugged for half a minute while the desktop was
  still in use, which is an ordinary thing to do. The absence is also only
  aged while reports keep arriving, so a machine sitting quiet with a display
  unplugged never gives up on it however long it stays away.

- **The window server's own shuffling is no longer mistaken for the user
  moving a window.** A window that turned up on another desktop while a
  display was away was taken as deliberate, and where it landed became where
  it belonged from then on. The test for "is the churn over?" measured from
  rift's last sighting of a reshuffle, ten seconds; the window server goes on
  moving windows far past that, and over a long absence — a monitor switched
  off for a minute, a lid opened and closed — it crossed the threshold easily.
  A desktop's worth of windows would then be filed where macOS had dumped
  them, and every later pass faithfully put them there: two displays' contents
  swapped over, with nothing in the layout engine wrong.

  It now also asks the window server how long ago it last moved windows for a
  reconfiguration, which the archive already treats as the only honest witness
  for the same question about desktops. Erring long costs a placement made
  just after a churn, and that window goes back where the record has it; erring
  short corrupts the record, which is not recoverable without moving everything
  back by hand.

- **A replug no longer swaps two tiles round.** Two windows sharing a desktop
  could come back from an unplug in the other order. When a display change
  hands the layout engine a snapshot whose windows have all gone, the restore
  matches nothing and every live window is re-projected instead — and they
  were walked in `WindowId` order, which is process id then AX index. That has
  nothing to do with where the user put them, so the tree came back sorted by
  which app happened to launch first. The order the windows were in before the
  trees are replaced is now the order they go back in, and a window that was
  not on the desktop still sorts by id, after the ones that were.

- **A replug no longer strands a desktop's windows on the stand-in made for
  them.** macOS destroys a desktop on unplug and mints a fresh one on replug,
  and rift pairs the two so the windows it parked on a stand-in desktop go
  home and the stand-in is destroyed. The pairing turns on which desktops the
  window server had listed before the displays came back — and a single report
  can carry a departure and a return at once, as it does when a pseudo display
  appears and goes again across a replug. Settling for that departure filed the
  return's own fresh desktops among the ones seen while a display was away, so
  the return read them as desktops the user had made: nothing was paired, the
  stand-in became permanent, and macOS's new desktop was left empty beside it.
  A settle is now skipped once every recorded display is back on screen, which
  is the return's business anyway.

- **An empty desktop macOS minted for a replug is now cleaned up.** It makes
  them freely across a reconfiguration and never takes them away again, so they
  accumulated, and a display churned often enough collected one after another.
  One that no destroyed desktop accounts for and that holds no window rift
  knows of is now retired the same way the stand-ins are — destroyed once no
  display is showing it, and left alone if a window turns up on it after all.

  Whose desktop it is turns on when it first appeared. The record notes every
  desktop the window server lists and whether it was still moving windows for
  a reconfiguration at the time, which is the one account of that worth
  trusting: macOS mints its desktops mid-reshuffle, when the reports are least
  coherent, and a desktop the user makes appears while the window server is
  quiet. Only the first sighting counts, so a desktop of the user's that is
  still listed through a later churn stays theirs, empty or not.

- **A screen snapshot with no desktop on it no longer reports no active
  desktop.** Resolving the command space and the menu-bar space both ended at
  the desktops on the incoming screens, so a snapshot that arrived mid-churn
  with none of them carrying a desktop yet answered "no active desktop" rather
  than holding the last one that had them. Both now fall back to the previous
  screens, which is what the test path had been doing all along — these two
  resolvers ran different logic under `cfg(test)` than in a release build, so
  the behaviour that shipped was the one nothing covered.

- **A modifier-drag resize now moves the boundary, not just the window.**
  Alt-dragging a tile's edge mostly did nothing, and when it did take, it left
  a gap between the two windows. Every frame rift writes during such a drag is
  followed a few milliseconds later by the app's own move/resize notification
  carrying the frame the window had *before* the write — unrequested, with the
  button still down. Rift read each of those as the user resizing the window by
  hand and rolled the split ratio back a step. The dragged window was written
  to the pointer again on the next update while its neighbour stayed behind, so
  the boundary between them opened; a drag short enough to end on a rollback,
  or whose last notification landed after the button was up, was undone
  entirely.

  Reports that reach the layout while rift is driving a resize from the
  pointer — and for a moment after the release, since the notifications trail
  the writes — are now read as what they are. Only rift moves tiles during a
  modifier drag, so there is nothing else they can be. Floats are untouched:
  their own geometry path is what records where a modifier-drag move left
  them. Which edge an update moves is also read against the frame rift last
  asked for rather than the one the app last reported, so a lagging report can
  no longer make both edges look like they moved and send the layout after the
  boundary the user was not dragging.

- **Reloading the config no longer throws away the layout mode you switched
  to.** Hot reload re-applies `virtual_workspaces.workspace_rules` to
  workspaces that already exist, so that editing a rule takes effect without a
  restart. But the mode it compared against fell through to the global
  `layout.mode` whenever no rule named the workspace, and a fallback is
  indistinguishable from an instruction once it reaches the comparison: every
  reload put every unruled workspace back to the default. `set_workspace_layout`
  and `toggle_workspace_layout` are runtime commands, so a desktop switched to
  `stack` by hand reverted to `bsp` the next time anything reloaded the config
  — including a reload prompted by an edit to an unrelated key, and including
  `Reload Config` in the menu bar.

  Only an explicit rule re-applies now. A workspace no rule names keeps the
  mode it has; `layout.mode` goes back to being what a workspace is *born*
  with, which is all it ever claimed to be. Configs that do set
  `workspace_rules` are unaffected, and the existing test for that path still
  covers it.

- **`preserve_focus_per_workspace` does something.** The key was declared,
  documented in `rift.default.toml` and defaulted to `true`, but nothing in the
  codebase ever read it: arriving on a workspace always returned focus to the
  window last used there, whatever the config said. It is a real switch now.
  Turning it off falls through to the workspace's own selection instead; the
  last-used window is still recorded either way, so turning it back on resumes
  where it left off. The key could not simply be deleted — the settings block
  is `deny_unknown_fields`, so removing it would reject every config that sets
  it, the shipped default among them. Anyone who set it to `false` expecting
  nothing will now get the behaviour they asked for.

- **Opening an app from the Dock no longer lands you on the desktop's
  previous window.** Clicking the Dock tile of an app whose window lives on
  another desktop makes macOS switch desktop by itself. rift follows a switch
  it sees on a display the pointer is not on, carrying focus to the window
  last used there — right for a switch you asked for, wrong here, because the
  activation had already decided who should be focused. It was meant to stand
  down for exactly this case: the check asks whether the key window is on
  either desktop and leaves the switch to macOS if it is. But the window
  server names the new key window the moment the app comes forward, while
  that window's own record only arrives with the next inventory, and in the
  gap rift cannot say which desktop it is on. An unplaceable key window read
  the same as no key window at all, so the guard passed and rift went. The
  pointer offers no second line of defence, because a Dock on a screen edge
  sits outside the display frame the guard tests. Recorded three times in one
  session, the margin between the desktop change and the window's record
  ranging from 32ms to 137ms, which is why it came and went. A key window
  rift cannot place now holds the switch rather than releasing it.

- **A departing display's windows get a desktop of their own, instead of
  landing on somebody else's layout.** macOS does not carry over the desktop a
  departing display was showing: it destroys that one and merges its windows
  into whatever the survivor is showing, while the display's other desktops
  migrate with their ids intact. Those windows are stranded exactly as the
  survivor's own are when the traffic goes the other way — but the settle
  looked for destroyed desktops only among the survivor's, found none, and
  left them where they landed. Close the lid with an external display
  attached and the laptop's windows piled onto whatever was on the external
  screen, on top of its tiling. It compounded from there: a stranded window
  drifts, and a drift seen more than ten seconds after the reshuffle is
  recorded as the user putting it there, so the record's memory of where the
  window belongs was overwritten with wherever it had wandered to, and the
  replug put it back in the wrong place. The settle now considers every
  recorded display's desktops, and a destroyed one with windows to rescue
  gets a desktop made for it, standing where it stood in its own display's
  order. A desktop that went empty still gets nothing — that is the first
  thing the window server reaps. Two things that hid the case are fixed with
  it: the list of what is still on screen was taken from rift's own display
  map, which is updated only *after* the settle runs and so still named the
  departing display's desktops as present.

- **A desktop macOS reaps no longer throws the record away.** macOS 27 garbage
  collects desktops of its own accord in the wake of a display change, seconds
  after the event announcing it has been handled and rift's churn flag
  cleared — including the desktop rift had just made to hold the merged
  windows, 3.6s after making it. rift read that as the user destroying a
  desktop, which means forgetting it, the desktop it stood in for, and every
  window filed on either. So the record was discarded moments after it was
  taken and there was nothing left to put back when the display returned.
  Whether a desktop went with a reshuffle or by the user's hand is now asked
  of the window server itself, which keeps the time it last moved windows for
  a display change, rather than inferred from rift's own event handling.

- **A desktop that was stacked comes back stacked after a reboot.** The saved
  layout is only restored if it is fresh, on the reasoning that after a reboot
  or an afternoon away the windows have moved on and putting them back would
  fight the user. That is true of the windows and of nothing else: which
  layout a desktop is in, and what workspaces it has, is a setting the user
  chose, as true after a reboot as before one. Restoring nothing at all when
  the snapshot aged out meant every reboot silently reset every desktop to the
  default layout — a 20-minute gap was enough, and the two-minute window makes
  one certain. The age now bounds putting the *windows* back; past it the
  desktops still come back in the layouts they were in, empty, and whatever is
  opened next tiles into them.

- **The scripting addition works on macOS 27.** The payload's version gate knew
  Tahoe and nothing after it, so on 27 it returned before a single symbol was
  looked up, and the handshake reported dock.spaces, the desktop picture
  manager and add, remove and move space all missing at once. Five at once
  reads like a Dock that changed everything; it was only the gate. Dock's
  internals are very nearly the same: every byte pattern still matches, and
  only the offsets the search starts from moved — far enough that Tahoe's
  hints now sit *past* their match for all but dock.spaces, and the search
  runs forward from its hint, never back. 27 now carries its own offsets and
  shares Tahoe's patterns, so sending a window to a desktop, creating and
  destroying desktops, and the teleporting space switch all work again.

  The two routines rift patches rather than calls needed reading again, and
  both turned out to be near-identical. The space-switch step gained a single
  instruction -- a `mov x8, #0x7fefffffffffffff` between the call and the
  `ldr d2`, for a magnitude check Tahoe did not make -- while its prologue,
  its tail and the distance between them are unchanged, so 27 reuses Tahoe's
  resume delta. `setFrontWindow` did not change at all: the pattern began at
  the `cbz w1` that returns on a zero window id, whose first byte carries the
  low bits of its own branch distance, and 27 branches further. That byte is
  now left open, and the prologue behind it still narrows to one match.

- **The layout is saved again after a desktop migration.** Layout state is now
  keyed by the workspace rather than by the native space, and the call that
  used to re-key it across a migration went with the change — but that call did
  two jobs. It carried a desktop's layout onto its new id, which is genuinely
  no longer needed, and it also dropped the layout state of the workspaces the
  migration deletes to make room, which still is. Left behind, that state sat
  under a workspace id that no longer resolved, and a save validates the whole
  file: every autosave from then on failed, once a minute, and `layout.ron`
  silently stopped being written. Since the migration runs at startup whenever
  a display comes up on a different desktop id than it was last seen on, a
  single unplug could cost an entire session's layout, with nothing to show for
  it but a warning in the log. The migration now drops that state with the
  workspaces it deletes.

- **A settling display change no longer builds a window a tile on a desktop it
  was never on.** The window server goes on moving windows between desktops for
  a second or two after a display change is done, and rift's trees follow it one
  desktop at a time, so which desktop holds a window answers differently from
  one millisecond to the next. The bookkeeping that remembers where a window
  sat before native fullscreen re-read that answer while it was still moving and
  kept the newest one, walking a window's remembered slot off its own desktop,
  onto the departed display's, and from there onto whichever surviving desktop
  sorted first by id. The restore then put a tile there for a window that was
  somewhere else entirely, and the window itself stopped taking focus on the
  desktop it was really on. The reading from before the shuffle started is now
  the one that is kept.

- **A window the window server had already moved no longer loses its desktop.**
  When macOS destroys a desktop and mints a fresh one, it puts windows on the
  new desktop before it tells rift the new desktop replaced the old. rift had
  already given that fresh desktop default workspaces and assigned those
  windows to them, so the migration deleted the workspaces — and struck out the
  assignments with them, leaving the windows on no desktop at all. The restore
  that follows a display's return then had nothing to match its saved tree
  against: the windows came back unmatched and were discarded from the layout.
  They now move to the migrated workspace holding the same position, keeping
  both the desktop and which of its workspaces they were on. The window store's
  own re-pointing had the same shape of bug and merged nothing — it overwrote
  the destination, dropping whatever the window server had put there — and now
  merges.

- **Windows no longer fall out of their layout when a display returns.** A
  display change makes every application busy at once, and a busy application
  answers rift's window enumeration with `kAXErrorCannotComplete`. That failure
  was the one case the refresh queue dropped outright: the successful-but-stale
  replies were queued again, the failed ones were forgotten. rift's idea of
  that application's windows then stayed as it was, and the restore that
  follows a display's return matched each saved tree against windows it had
  lost track of — they went unmatched, and unmatched candidates are discarded,
  so they left the layout for good. In one replug here that cost seven windows
  across two desktops, one of which matched nothing at all. A failed refresh is
  now queued again, to be asked at the sweep after the churn settles rather
  than in the same breath, since an application too busy to answer this instant
  is still too busy the next.

- **A desktop whose tree cannot be put back no longer comes back tiled.** The
  record taken at a display's departure keeps each desktop's workspaces' layout
  modes, but only ever compared them, to tell a desktop the user rearranged
  while away from one they did not. Putting a mode back was left to the tree
  restore, which carries the mode along with the tree — so whenever that
  restore failed, a stacked desktop came back on the default mode, and the
  failure was logged at `debug`, which the shipped log level drops. The modes
  the record holds are now put back on their own when the tree cannot be, and
  a desktop that needed it says so at `warn` instead of vanishing into a log
  level nobody runs.

- **Replugging a display no longer piles every desktop onto one screen.** With
  `displaced_windows = "spaces"`, rift records where each desktop lives when a
  display departs and puts them back when it returns. The two halves of that
  record come from different places — SkyLight lists each display's desktops,
  the display list says which displays are on screen — and an unplug parts
  them: SkyLight hands the departing display's desktops to the survivor a
  moment before the display list has lost the display. Caught in that moment,
  the record had the departing display owning a desktop *and* the survivor
  owning the same one, because a display SkyLight had already dropped fell
  back to being credited with whatever it was still showing. The return then
  did as it was told and dragged the departing display's own desktop to the
  survivor, taking every desktop filed behind it along — six desktops stacked
  on the laptop, and the monitor that had just come back left with a single
  empty one. A snapshot showing a display a desktop that SkyLight has already
  filed under a different display is now read as the reshuffle it is, and the
  record waits for one where the two agree; a desktop claimed by both a
  departing display and one that stays is the departing display's, since the
  survivor cannot have gained a desktop in the instant the other left.
- **A modal no longer knocks the window it covers out of the layout.** Open a
  JetBrains modal — Push Commits on Cmd+Shift+K, Confirm Exit — and the IDE
  re-reports its own document window as an `AXDialog` for as long as the modal
  is up. rift believed it: the same window, same id, still a resizable root
  `AXWindow`, was retired from its tree, everything tiled beside it reflowed to
  fill the gap, and only some later inventory — seconds away — put it back. A
  window rift has already admitted now keeps its place when a report still
  describes a root `AXWindow`; that report's identity is dropped whole rather
  than in half, since it also blanks the app id the layout is matched by. A
  promotion still counts, and a window that has genuinely changed shape is
  still retired.
- **A desktop macOS replaces during sleep keeps its layout.** With both
  displays still attached across a sleep, macOS can destroy the desktop a
  display is showing and put a new one in its place. The remap that carries
  the old desktop's layout onto its replacement only ran when the display
  topology changed, which a sleep does not do, so the new desktop arrived
  with the default layout — a stacked space came back tiled — and the layout
  it should have inherited was left orphaned in `layout.ron`. That remap now
  runs on an unchanged topology too, from any snapshot that lists the
  display's own desktops; that list is what tells a replaced desktop apart
  from one you merely switched away from, so a snapshot arriving without it
  still stands aside.
- **Destroying a desktop while a display is away no longer comes back to
  haunt the next wake.** With `displaced_windows = "spaces"`, rift makes a
  stand-in desktop for the one macOS destroys when a display goes. Destroy
  that stand-in yourself (`destroy_space`, Mission Control) and the record
  taken at departure still expected it: every later settle — the one after a
  wake included — made another, pulled the windows you had moved elsewhere
  onto it, switched to it and reordered the desktops around it. A desktop
  gone from the list with the same displays on screen and no reshuffle under
  way is now forgotten, together with the desktop it stood in for and the
  windows filed on either, which are filed again wherever they next turn up.
- **`rift status` notices when two launchd jobs are loaded for rift.** The
  agent `rift service install` writes and Homebrew's `brew services` job can
  both be loaded; one holds the process and the other starts, finds rift
  running, exits, and is respawned every ten seconds into the same log.
  `rift status` now recognises Homebrew's current `sh.brew.*` label, reports
  the extra job as degraded and names the command that removes it, and `just
  restart` stops Homebrew's job when the agent is the one it keeps.
- **Leaving native fullscreen puts the window back in its slot even when the
  window server orders it in last.** Coming out of a fullscreen video in Zen,
  the window server ordered the window out, moved it home, moved the display
  home, and only then ordered it back in. The inventory taken in between left
  the window out, the space change that would have re-tiled it had come and
  gone, and the window sat floating over the layout until the next switch to
  that space. The order-in now puts a window with a fullscreen slot waiting
  back where it was.

## [0.5.5-plus.2] - 2026-09-06

Against upstream `v0.5.5`.

### Fixed

- **Switching to a space the display holding it already shows now takes you
  to that display.** With every desktop but one on an external monitor, the
  space number that names the laptop's only desktop had nothing to switch:
  the laptop was already showing it, so rift returned without a switch, macOS
  activated nothing, and neither focus nor the pointer left the external
  display — the key did nothing at all. Rift now finishes such a command the
  way a switch that did change a display ends, by focusing the window last
  used on that space, or its desktop and the middle of the display when the
  space is empty. `move-window-to-space --follow` follows the window across
  the same way.

## [0.5.5-plus.1] - 2026-09-06

Against upstream `v0.5.5`. The previous release was already built on it and
named against `v0.5.3` by mistake; the base number is corrected here.

### Added

- **rift can say which version it is.** `rift --version` prints the build,
  `rift query metrics` carries the version of the rift that is running, and
  `rift status` names it in the window manager row — adding a note to restart
  when it is not the version of the binary asking, which is the state every
  upgrade leaves behind until the service restarts.
- **rift notices when the passwordless `sa load` rule no longer matches it.**
  The sudoers rule is pinned to the digest of the binary that installed it, so
  every upgrade, rebuild or move silently turns `sudo rift sa load` into a
  password prompt that launchd cannot answer, and the scripting addition is
  simply gone after the next Dock restart. `rift sa status` now reports the
  rule on a second line, and rift warns in its log at startup when
  `run_on_start` loads the addition through sudo and the rule is missing or
  pinned to another build. Both name the fix: `sudo rift sa install-sudoers`.
- **`rift sa uninstall` removes the sudoers rule along with the bundle**:
  everything `rift sa` leaves outside Homebrew's prefix, which
  `brew uninstall` cannot reach. Documented under "Uninstalling" in
  `docs/scripting-addition.md`.

### Fixed

- **An unplug no longer stops being put right after a display that is not
  coming back.** In `displaced_windows = "spaces"` mode the record taken when
  a display departs is reconciled once every display it waits for is back.
  Every later departure used to add its display to that list — a monitor at
  another desk that came and went, or the stand-in display macOS reports
  while a lid is closing, which is never a screen — and since the return
  needed all of them back at once, one such display held the record for
  good: from then on every unplug left the survivor's windows merged in
  among the visitors' with no desktop of their own, and every replug
  restored nothing. The record now waits only for the displays that were
  there when it was taken; a display that arrives and leaves meanwhile is
  neither recorded nor waited for.
- **The survivor gets a desktop for its merged windows at every departure,
  not only the first.** Each unplug costs the display that stays its first
  desktop — the one rift made at the previous unplug included — and its
  windows are merged into the leaving display's desktop. Only the first
  unplug used to be settled; the survivor is now settled again whenever a
  departure destroys one of its desktops.
- **A record taken at wake is taken from before the lid closed.** Closing the
  lid on an external display reshuffles the desktops before the Mac sleeps,
  and the display's departure is only seen on waking, minutes later. The
  layout snapshot from before the reshuffle used to expire after ten seconds,
  and the display list used to be read from the half-reported state, so the
  record had the already-merged trees and no display it could settle. The
  snapshot and the last whole display set are now held across the
  reshuffle until the displays are reported whole again.
- **A layout mode switched while a display was away survives the return.**
  The return puts each desktop's tree back the way it was at departure unless
  the user rearranged it meanwhile, and only a change of window order counted
  as rearranging: stacking or tiling a desktop keeps the order, so the return
  quietly put the old mode back. A changed mode now counts too.
- **An unplug the Mac sleeps through right after is finished at wake.** Closing
  the lid straight after unplugging leaves Dock asleep before it has carried
  out what rift asked of it — the desktop for the merged windows, the moves
  onto it. The first whole display report after a wake now checks the
  outcome and does again whatever was not done: a window that never reached
  its made desktop is sent again, a desktop never made is made.
- **A desktop rift made at an unplug is only destroyed once its windows have
  somewhere to go.** When the returning display brings no fresh desktop for
  the survivor, the made one is its desktop now and stays, windows and all.
- **`mouse_follows_focus` follows a cmd-tab that comes right after a click.**
  A focus change within half a second of a mouse release is taken to be the
  click's own doing — into a window, on another display's menu bar, to dismiss
  a popover — and the pointer is left where the user put it. That grace also
  swallowed a cmd-tab (or cmd-`, or a hotkey) pressed straight after a click,
  such as selecting text with a triple-click and switching apps to paste it:
  focus moved and the pointer stayed behind. A key pressed after the release
  now marks the change as the keyboard's, and the pointer follows. Clicks
  alone behave as before.

## [0.5.3-plus.1] - 2026-09-03

First tagged release of the fork, against upstream `v0.5.3`.

### Added

- **The trackpad space switch can run on your own timing.** After the fingers
  lift from a swipe between macOS spaces, Dock finishes the slide with a
  velocity spring of its own, and nothing in it is a duration to change. With
  the scripting addition loaded, a new setting replaces that spring with a
  fixed duration and a curve, while Dock keeps tracking the fingers, rendering,
  and committing the switch itself:

  ```toml
  [settings.space_switch_animation]
  enabled = true
  duration_ms = 200
  easing = "ease-out"   # linear | ease | ease-in | ease-out | ease-in-out |
                        # apple-default, or a cubic bezier: [0.4, 0, 0.2, 1]
  ```

  The payload hooks Dock's step routine for the animation (found by pattern;
  macOS 26 on Apple silicon for now) and reports it as the `space switch step`
  attribute. Nothing is patched until the setting is on, and turning it off
  puts Dock's original instructions back. rift sends the setting at startup
  and on every config reload, so after a `sudo rift sa load` while rift is
  running, reload the config once. `OSAX_VERSION` is `1.3.0`.
- **`rift` now accepts every `rift-cli` subcommand**: `rift query windows`,
  `rift execute …` and `rift subscribe …` work exactly as their `rift-cli`
  spellings do, so the one binary covers running the window manager, managing
  the service and the scripting addition, and driving a running instance.
  `rift-cli` keeps working unchanged — it is a second entry point into the same
  code, not a second implementation.
- **`rift status`** reports whether the window manager is running, whether
  launchd is keeping it alive, and whether the scripting addition inside Dock is
  loaded and healthy — each probed separately so the output says which one to
  fix. It round-trips a real query rather than only looking the Mach service up,
  so "running but not answering" is distinguishable from "not running". `--json`
  for scripts; the exit status follows the window manager alone, since rift runs
  without the scripting addition.

- **The layout survives a restart of rift.** rift could always write its layout
  and start from a written one, but only when told to by hand: nothing saved on
  the way out and nothing read on the way in, so every crash, `brew services
  restart` or rebuild dropped back to the app rules — under a float-by-default
  config, everything to be re-tiled. It now saves on SIGTERM and on a heartbeat
  (a crash and a `kill -9` reach neither the handler nor a manual save), and
  reads the file back at startup.

  The restore is deliberately conditional. A snapshot is only worth putting back
  if rift is coming straight back up; after a reboot or an afternoon away the
  windows have moved on without it, and reasserting a stale arrangement would
  fight the user rather than help. `max_age_secs` bounds how old a snapshot may
  be, measured from when it was written — which with the heartbeat running is
  the last moment rift was known to be alive, so the age is the length of the
  gap. `rift --restore` still restores by hand, ignoring the age.

  Restoring also records the snapshot's tiled/floating verdict as the user's own
  choice, the same standing a manual toggle has. Without that the restore held
  only until the next space activation re-ran the app rules and a catch-all
  `floating` rule floated everything back. Off by default; see
  `[settings.layout_restore]` in `rift.default.toml`.

- **A scripting addition of rift's own.** rift builds, installs and injects its
  own payload into Dock (`/Library/ScriptingAdditions/rift.osax`, serving
  `/tmp/rift-sa_$USER.socket`), so moving a window to a space, creating a space
  and destroying one no longer depend on yabai being installed. New commands:
  `rift sa status | load | install | uninstall | install-sudoers |
  uninstall-sudoers`. See [docs/scripting-addition.md](docs/scripting-addition.md).
- **Display layout restore.** A display's layout is remembered when it
  disconnects — unplug, sleep, lid close — and restored when the same display
  returns, including fullscreen windows. `displaced_windows` chooses whether a
  departed display's windows float over the survivor or join its tree.
- **Drag improvements.** Dropping on a window's edge splits it rather than only
  swapping; cross-display drops preview and perform the split; a drop overlay
  drawn in Liquid Glass shows where a dragged window will land.
- **Space commands.** Switch to a space by number instantly, move windows
  between spaces, create and destroy spaces, and toggle layout modes.
- **Layout commands.** Cycle through a stack and balance the tree; `rotate` and
  `mirror`; column/row ordering in the query API.
- **Modifier-drag.** Hold a modifier and drag anywhere in a window to move or
  resize it; resizing a tiled window adjusts its split ratios.
- **`manage = true`** lets nominally unmanageable windows into the layout, and
  a catch-all rule can make floating the default.
- **An always-on flight recorder** (`sys::trace`) capturing activity from every
  thread, with a replay harness for reproducing reported sequences.

### Deprecated

- **`rift-cli` is deprecated** in favour of `rift`, which now takes the same
  subcommands. It still works and still ships; the documentation and the
  `run_on_start` examples in `rift.default.toml` now say `rift`. Run by hand it
  prints a deprecation notice, and only then — the notice is suppressed unless
  stderr is a terminal, so `run_on_start`, `subscribe cli` and hotkeys stay
  silent.

### Fixed

- **`rift sa load` re-applies rift's settings to the fresh payload.** rift
  applies the addition-backed settings, the trackpad space switch animation
  above all, when it starts; a payload loaded afterwards, after a Dock restart
  or crash, had none of them until rift was restarted too. Loading the addition
  now asks the running rift to reload its config, which re-sends them.
- **The scripting addition no longer takes Dock down over a destroyed
  desktop.** Asked to move or focus a space the window server had already
  forgotten — one destroyed in a display reshuffle but still listed by the
  snapshot in hand — the payload compared a NULL display id and crashed Dock,
  and the addition was gone until reloaded. The payload now treats a space
  without a display as nothing to do, refuses to destroy the desktop a display
  is showing, and rift asks the window server for a display's current desktops
  before moving any.
- **No ghost tiles on the laptop after a replug.** A window on a desktop that
  is not being shown can have its frame reported on another display once the
  displays are back, and that report was read as a cross-space move: the
  window was pulled into the visible desktop's tree beside the windows really
  there, and the tiles split to make room, until discovery put it back a
  moment later. A frame report for a window the window server has on a
  hidden desktop no longer changes its desktop.
- **A display that comes back showing a different desktop keeps its layout.**
  When a returning display showed a desktop other than the one it left on, the
  space it left on was treated as replaced and its whole layout remapped onto
  the shown desktop, leaving the original with no tree at all; the desktop had
  only been switched, and every restore of that display's layout then failed
  with a workspace-count mismatch. A remap now happens only when the old
  desktop is actually gone.
- **No more flicker after a Mission Control drag between displays.** Frame
  writes queue on the app's thread, behind animations and slow accessibility
  calls, and a stale one aimed at the display a window had just left made macOS
  hand the window back, whose tree wrote it again — the two displays traded the
  window dozens of times a second. A frame write that a newer one for the same
  window has superseded is now dropped unapplied.
- **A dragged tile snaps back on the drop.** The drop's arrange skipped a
  target that matched a write still pending for the window, and the write that
  had put it in that very slot usually was, so a dragged tile stayed where it
  was dropped until a later discovery sweep happened to move it. Taking hold
  of a window now clears what was pending for it.
- **No more ghost tiles.** A BSP leaf the tree's window index had lost — after
  a window identity was replaced onto a window that already had a leaf, or an
  insert overwrote the entry — stayed in the tree, rendered and given its
  share of the screen, with nothing able to remove it. Worse, a ghost left in
  another display's tree had its frame written on that display, which made
  macOS hand the window over, whose own tree wrote it back — a flicker loop of
  dozens of moves a second after a Mission Control drag between displays.
  Inserting, replacing or removing a window now retires every leaf it has,
  indexed or not.

- **`mouse_follows_focus` follows a space switch onto the other display.**
  `switch-to-space` aimed at a space of the other display, or
  `move-window-to-space --follow`, switched that display and left the pointer
  and the key window behind on this one: macOS activates a window on the new
  space only when the switch is on the active display, and that activation is
  the focus change the pointer follows. rift now finishes such a switch
  itself — the window last used on the new space is focused, and the pointer
  goes to it as with any focus; an empty space gets its desktop focused and
  the pointer in the middle of the display. A switch on the display the
  pointer or the key window is already on is left to macOS as before.
- **The layout is actually saved, so it is actually restored.** The restart
  restore never fired: on any machine with a desktop rift had listed but never
  shown since starting — a spare desktop on the other display, say — every
  heartbeat save, the save on SIGTERM and `save layout` all failed with
  "workspace … has no layout state", the file on disk only aged, and the
  next start declined it as older than `max_age_secs`. The save checked the
  live engine against the loader's rules, which reject a desktop without
  layout state; the in-memory snapshot the display archive takes already
  prunes such desktops from a copy, and the file now gets the same treatment.
  A pruned desktop is laid out afresh on exposure, as it would have been
  anyway.
- **A window that goes native fullscreen and comes back lands where it was**,
  not beside whatever is selected, and without passing through the wrong place
  on the way. A browser tiled left of an editor came back on the right after a
  video was fullscreened and closed — or, in a layout of stacked columns, on top
  of the editor. rift already remembered the window's slot on the way out, but
  the transition itself defeated it at every step: the slot was read from a
  workspace assignment macOS clears first, so usually nothing was recorded;
  when something was, it was recorded on a later removal, after the transition
  had already shoved the window across; the exit handler and a transient
  "not admitted" removal each threw the slot away; and the window was put back
  into the tree by whichever of several paths noticed first, none of which
  consulted it. Now the slot is captured at the first removal with the space
  read off the tree, survives until the window is really gone, and is
  reinstated by whatever event actually re-inserts the window — before that
  event writes a frame. The whole layout is restored as it was; the "beside
  its old neighbour" fallback is used only when the snapshot matches nothing,
  since splitting a stacked neighbour puts the window into the stack.
- **Switching spaces away from a fullscreen game no longer flies to the leftmost
  desktop.** With `space_switch_method = "auto"`, rift asked the scripting
  addition to switch and then polled the window server for up to 40ms to
  confirm it had. With Roblox fullscreen on either display that first read
  could stall past the deadline while the switch landed anyway, so rift judged
  it a miss and posted the gesture fallback on top: one synthetic swipe per
  step from the *old* space, which from a fullscreen space at the end of the
  list meant several swipes left, ending on the first desktop and
  rubber-banding at the edge. From a normal desktop the same stall overshot by
  one space. The payload now answers a space-focus command with whether it
  issued the switch, and the gesture runs only on a refusal — the readback,
  its deadline, and the miss counter and 30s cooldown that came with them are
  gone. `OSAX_VERSION` is `1.1.0`; run `rift sa load` after updating.
- **The Dock comes back when a scripting-addition switch leaves a fullscreen
  space, and hides when one enters it.** Dock decides its own visibility from a
  controller that tracks which space the bar is on, and only Dock's own switch
  transition told that controller about a new space. The addition switches
  through the window server directly, so the controller kept the old answer:
  from a fullscreen space to a desktop the Dock stayed hidden, and the other
  way it stayed up over the fullscreen app. The payload now hands the new
  space to that controller after every switch, which is the same call Dock's
  own space-change listener makes. Switches still teleport; nothing falls
  back to the swipe. `OSAX_VERSION` is `1.2.0`; run `sudo rift sa load` after
  updating.

- **The drop overlay no longer promises a move a stack cannot make.** Dragging
  a window on a space in stack mode drew a screen-sized drop region for the
  length of the drag, and releasing it swapped the dragged window with an
  arbitrary member of the stack — a change nothing on screen reflects, since a
  stack hands every window the same rect and shows one at a time. Windows in
  one stack are no longer offered to each other as drop targets, so the drag
  shows nothing and does nothing. The same holds for a stacked container inside
  the traditional layout; drops between windows that really do occupy different
  places are untouched.
- `rift-cli service …` printed "service commands have been moved to the `rift`
  binary" and exited 0 without doing anything, so a script could not tell the
  difference between starting the service and not starting it. The subcommands
  work again.
- `rift service install` wrote a plist pointing at whichever `rift` came first
  on `$PATH` rather than the one being run, so `rift service start` from a dev
  build would install and restart Homebrew's rift instead.
- `rift status`'s launchd check looks for the Homebrew labels as well as rift's
  own, because `brew services` starts rift under `homebrew.mxcl.rift`, not the
  `git.acsandmann.rift` that `rift service` manages. Checking only the latter
  reports a perfectly healthy Homebrew install as "not installed".
- `just fmt` reformatted the whole crate whenever a change touched a module
  root such as `src/lib.rs`: rustfmt follows `mod` declarations, so naming one
  file pulled in every file below it — the wholesale reformat the recipe exists
  to prevent. It and the CI check now pass `--skip-children`.
- `rift-cli execute` reported `Command executed successfully` for every
  command, including the three that need the scripting addition and do nothing
  without it. They now print why they could not run and exit non-zero.
- `just dev` / `just install` ignored a `formula=` override, because they
  chained through nested `just` calls rather than dependencies — building one
  thing and installing into another.
- **A window taken into native fullscreen came back floating** — Discord
  fullscreening a video, or anything else that moves a window to a space of its
  own. From the space it left, such a window looks exactly like one that closed:
  it is no longer ordered in there. Rift retired it on that evidence alone,
  which destroyed its record and with it the manual float/tile choice that
  outranks a matching app rule, so the window returned as a stranger for the
  rules to place again. Departure now has to be corroborated by the window
  server having forgotten the id, which a window sitting in a fullscreen space
  has not.
- **A window came back from native fullscreen in the wrong slot** — tiled on
  the left, back on the right. The window server announces the transition
  twice, as a departure from the window's own space and an arrival on the
  fullscreen one, in either order. Rift only recorded the window's slot once it
  had seen the arrival, so whenever the departure landed first the slot was read
  after the window had already left its tree: no anchor and a snapshot that no
  longer held it, leaving it to come back beside whatever was selected. The slot
  is now taken from whichever removal still has one to take. A single tiled
  window on its space could not show this; two could.

- Focus follows the window a Dock click summons, rather than leaving the pointer
  behind.
- Focus resolves across all visible spaces for same-app windows, and is never
  remapped onto an untracked or unadmitted sibling.
- Floating windows stay where the user puts them across drags and seam drops.
- `mouse_follows_focus` no longer fights the pointer during a drag.
- The drop overlay checks for `NSGlassEffectView` before using it, so a
  system older than macOS 26 loses the overlay rather than the process.

### Changed

- **A departed display's windows now stay on their own desktops, and
  everything is put back in one pass when it returns.** The new default for
  `displaced_windows`, `"spaces"`, records where every window and every
  desktop was the moment a display leaves. The desktops macOS carries over
  from an unplugged main display are shown on the survivor as they are; the
  survivor's own windows, which macOS merges into one of them, get a desktop
  made for them with their layout, the survivor's own desktops are put first,
  and the survivor is switched back to the desktop it was showing. Beyond
  that nothing is done while the display is away, deliberately. The window
  server reshuffles
  desktops and windows on its own at both ends of an unplug and not in one
  consistent way — it destroys the survivor's first desktop and merges its
  windows into a visitor's, mints a fresh desktop on replug and sometimes puts
  those windows back on it itself, sends every desktop it filed behind the
  visitors along with them, and can dump a kept desktop's windows elsewhere
  while handing that desktop back — so reacting to each of those as it is
  noticed was a losing game, and every desktop operation asked of Dock during
  the reshuffle was a chance to take Dock down. On replug, once the topology
  is quiet, the record is diffed against what the window server reports and
  the differences are put right: destroyed desktops are paired with the fresh
  ones that replaced them, strayed desktops go back to their display in order,
  strayed windows go back to their desktops, each desktop's tree is restored
  by name, and the made desktop is destroyed once nothing shows it. Windows
  and desktops the user moved or made in the
  meantime, by any means including Mission Control, stay as they were left,
  and so does a desktop whose windows the user rearranged: that desktop keeps
  the arrangement it was given, scaled to its own screen, instead of the tree
  from before the unplug. For the times that is not wanted — a desktop
  shuffled to show something during a short unplug — the new
  `restore_departure_layout` command (`rift execute space restore-departure`,
  bindable like any other) puts the active desktop's layout back the way it
  was at the last departure. The old default, `"float"`, which moved the departed display's windows onto
  the surviving display's own desktop as floats, is still available, as is
  `"tile"`. Set `displaced_windows = "float"` to keep the previous behaviour.
- **`WindowServerAppeared` and `WindowServerDestroyed` are recorded in traces.**
  They were `#[serde(skip)]`, so `rift execute trace dump` silently omitted
  them — and since a window's arrival on and departure from a space is where
  native fullscreen is decided, every bug in that area was invisible to the one
  tool meant to explain it.

- Parity with yabai for directional focus, cross-display moves and space
  creation.
- The release profile ships unstripped, so crash reports symbolicate.

[Unreleased]: https://github.com/performave/rift-plus/compare/v0.8.6-plus.1...HEAD
[0.8.6-plus.1]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.9...v0.8.6-plus.1
[0.5.10-plus.9]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.8...v0.5.10-plus.9
[0.5.10-plus.8]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.7...v0.5.10-plus.8
[0.5.10-plus.7]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.6...v0.5.10-plus.7
[0.5.10-plus.6]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.5...v0.5.10-plus.6
[0.5.10-plus.5]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.4...v0.5.10-plus.5
[0.5.10-plus.4]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.3...v0.5.10-plus.4
[0.5.10-plus.3]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.2...v0.5.10-plus.3
[0.5.10-plus.2]: https://github.com/performave/rift-plus/compare/v0.5.10-plus.1...v0.5.10-plus.2
[0.5.10-plus.1]: https://github.com/performave/rift-plus/compare/v0.5.5-plus.5...v0.5.10-plus.1
[0.5.5-plus.5]: https://github.com/performave/rift-plus/compare/v0.5.5-plus.4...v0.5.5-plus.5
[0.5.5-plus.4]: https://github.com/performave/rift-plus/compare/v0.5.5-plus.3...v0.5.5-plus.4
[0.5.5-plus.3]: https://github.com/performave/rift-plus/compare/v0.5.5-plus.2...v0.5.5-plus.3
[0.5.5-plus.2]: https://github.com/performave/rift-plus/compare/v0.5.5-plus.1...v0.5.5-plus.2
[0.5.5-plus.1]: https://github.com/performave/rift-plus/compare/v0.5.3-plus.1...v0.5.5-plus.1
[0.5.3-plus.1]: https://github.com/performave/rift-plus/compare/v0.5.3...v0.5.3-plus.1
