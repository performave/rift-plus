# Regression catalogue

Every behaviour this fork has fixed or added since it diverged from upstream
rift, written so that each one can be pinned by a harness before the merge with
upstream v0.8.6, which reworks the layout engine, the reactor, input handling
and display handling. Each entry is a guarantee, how it fails, why it failed
before, where it was fixed, how to make it happen, what already watches it and
which part of the merge most threatens it.

**As of 2026-11-22, `main` at `89552b9`.** At that revision the two standing
decisions quoted below were uncommitted edits to `docs/upstream-sync.md`; they
were committed shortly afterwards in `8e50f0d`, alongside the harness
conventions in `harness/README.md`.

**Sources, all read for this:** the 83 memory notes in the developer's project
memory (one, `aerial-video-wallpaper-temporal-layers`, is about a separate tool
and is out of scope); `CHANGELOG.md` through `[Unreleased]`; the 415 commits in
`c345d6a..main` (410 non-merge: 182 `fix`, 78 `test`, 58 `docs`, 39 `feat`),
bodies included; `docs/`; `scripts/` (the VM battery, the pointer pass and the
standalone tests); `tests/traces/` with `src/actor/reactor/replay.rs`; and the
970 unit tests, of which about 347 were added by the fork; the rest are
inherited from upstream v0.5.10.

## Using it to design a harness

1. Pick entries by area or by merge risk. The **Observe** line is the smallest
   reproduction known; **Coverage** says what already pins it; an entry whose
   coverage is `none` or `manual` is listed again under
   [Coverage gaps](#coverage-gaps).
2. Characterise before you judge. Record what the pre-merge build does across
   the whole surface ([Behaviour surface inventory](#behaviour-surface-inventory)),
   then diff the merged build against it. A difference is not automatically a
   regression, but every difference needs a reason.
3. Read [Known false failures and dead ends](#known-false-failures-and-dead-ends)
   before believing a failure. Most of the VM battery's early failures were the
   harness, and several scenarios passed for weeks while testing nothing.
4. Prove a harness against the bug: run it against a build without the fix (or
   revert the fix) and watch it fail. A clean pass on a build that still has the
   bug is worse than no harness.
5. The developer's standing preferences for testing: experiment in the VM guest,
   never reconfigure the host; assert on window-server frames and screenshots,
   not only on rift's JSON; sample continuously through a churn rather than
   comparing a before and an after; cover all three `displaced_windows` modes;
   and drive it by hand as well as by script. A merge is not landed until the VM
   battery and hands-on driving are both clean.

## Legend

**Coverage** tokens:

- `chaos:<scenario>` is a scenario of the VM battery, `scripts/chaos.py`, run in
  the guest through `scripts/vm-run` or `scripts/vm-ab`. Most call
  `check_full` (display count, limbo, on-screen, overlap on shown desktops,
  frames within the display, desktop groupings, tiled-stayed-tiled, slot order,
  orientation, layout mode); the `Sampler` scenarios also fail overlap that
  persists one second.
- `handson` is `scripts/handson.py`, the pointer pass (edge-resize drag,
  modifier resize, stack and unstack, native fullscreen and back, plug and
  unplug), screenshotting every step.
- `trace:<file>` is a fixture in `tests/traces/`, replayed by
  `recorded_traces_replay_cleanly` against five generic invariants. Replay is
  open-loop, so a fixture proves only the stretch before its first divergence.
- `unit:<module>::<test>` is `cargo test`. Reactor tests in
  `src/actor/reactor/tests.rs` are named by their submodule
  (`display_archive::`, `floating_placement::`, `fullscreen_slots::`,
  `hidden_but_tiled::`, `mouse_follows_focus::` …) or `reactor::` when top
  level; other modules by their file (`engine::`, `bsp::`, `persistence::`,
  `spaces::`, `config::` …). "(upstream test)" marks one inherited from
  upstream.
- `manual` means a person, or a standalone script someone has to remember to
  run, is the only check; the script is named.
- `none` means nothing found.

**Merge risk** names the upstream change most likely to break the entry:

- `PR 688`, the layout engine rework.
- `reactor rewrite`.
- `input.rs`, upstream's combined input tap and what follows it.
- `display balancing`, upstream's shared ("global") workspaces pinned by display
  UUID and a home space id and redistributed by `balance_display_workspaces`.
- `PR 702`, window admission centralisation.
- `79c1b7b`, the persistence subsystem fix.
- `native tabs`, upstream's own native-tab handling.
- `0677b05`, upstream's slot preservation through non-participating leaves.
- `low`, a fork-only module the merge is unlikely to touch.

## Standing decisions that shape the merge

Both are dated 2026-11-22, in `docs/upstream-sync.md`.

- **Keep the fork's display restoration.** `display_record`,
  `display_archive`, `restore_display_layouts` and the arrival and departure
  passes stay. Upstream at v0.8.6 rebalances workspaces across whatever
  displays are present and never brings back what a departing display took.
  Upstream issue 633, a display returning on a new space id, was closed as not
  planned, and PR 634, a community record-and-return fix, was closed unmerged.
  At the merge, take upstream's UUID pinning, display rules and churn
  quarantine, port the fork's record-and-return onto them, and pin
  `virtual_workspaces.mode = "per_display"` until the record logic has been
  checked under shared mode. The test for reversing the decision is the
  lock-screen standby cycle from issue 633, run in the VM battery.
- **Adopt upstream's slot preservation.** Upstream `0677b05` keeps a minimized,
  hidden or fullscreen window's leaf in the tree, marked non-participating. It
  replaces `src/actor/reactor/fullscreen_slots.rs` and the minimize slot
  handling. Every fork feature that walks the tree must then skip those leaves:
  the tile halo, directional focus, drop targets, display archive and restore,
  and the ghost rule in `update_layout`.

## Commit hashes

Every fork hash below was checked to be an ancestor of `main` at `89552b9`.
The exceptions are the upstream commits named as merge risks (`0677b05`,
`79c1b7b`), and the two stale hashes quoted in this paragraph. The developer
re-signs unpublished commits with `git resign`, which has rewritten history
twice, so some memory notes quote hashes from before a re-sign: the note's
`ee3af27e` is now `0e6a1f5`, and its `cbcdf021` is now `3253cf6`. Upstream
hashes inside v0.5.10 (`05fbe10d`, `83f3b666`, `bff0dfdf`) are ancestors
through the sync merge.

## What the last merge broke, or nearly broke, while every test passed

The v0.5.10 sync (`a7b5469`) compiled cleanly, passed all 790 tests, and scored
the same as the build before it on the churn battery. Some of what follows was
caught while resolving the merge and some only afterwards, but none of it by a
test:

- the input tap lost `MouseDragged`, which killed every gesture; the pointer pass found it ([DR-24](#dr-24));
- upstream's cycle list shadowed the stack cycle, fixed the day after ([LE-13](#le-13));
- `EventOutcome::layout_changed` came close to losing `broadcast_layout_changed`
  ([IC-12](#ic-12));
- `WindowServerDestroyed` came close to getting `serde(skip)` back
  ([TR-03](#tr-03));
- a plain union swallowed `move_across_displays`'s guard ([FO-17](#fo-17));
- a weakened upstream test hid a floating-layout rule bug ([LE-15](#le-15));
- `release.yml` was pushed with two `ref:` keys, which broke the release
  pipeline, and upstream's workflows began auto-tagging ([BR-06](#br-06));
- and a test global raced under parallel runs ([BR-08](#br-08)).

Expect the same kind of trouble again, multiplied. The trial merge against
v0.8.6 has 85 conflicted files and 388 hunks.

---

## Catalogue

<a id="dc"></a>
### DC — Display churn and the display record

At every reconfiguration macOS destroys desktop ids and mints new ones, moves
desktops between displays, and merges a destroyed desktop's windows into a
survivor; on macOS 27 it also reaps desktops seconds later. The WindowServer
does all of this, not Dock. The fork answers with a record-and-reconcile pass
in `src/actor/reactor/display_record.rs`, `display_archive.rs` and
`desktop_match.rs`, which matches desktops by the windows on them. To check a
churn after the fact, grep err.log for `display_record`: a day with unplugs and
no such lines means the record is wedged.

<a id="dc-01"></a>
**DC-01 · A display that comes back gets its desktops, windows and trees back in one pass, even on new desktop ids (`displaced_windows = "spaces"`, the default).**
- Symptom: every window piled on the survivor; the returning display shows an empty desktop; a stacked desktop comes back tiled.
- Cause: layouts were keyed by `SpaceId`, which macOS destroys at an unplug and re-mints at the replug.
- Fixed: `86cb1a8` (archive by display UUID), `4101da8` (spaces mode); 0.5.3-plus.1; memory `unplug-space-id-churn`, `spaceid-as-unstable-anchor`.
- Observe: `scripts/vm-run run plain-replug`. err.log logs `Displays back; put everything where the record has it`, with the destroyed-to-fresh pairing in `replaced={…}`; the flight recorder shows Act `reconcile` and `pass_done ["Back",N]`.
- Coverage: unit:display_archive::returning_display_gets_its_windows_and_layout_back_on_its_new_space, ::spaces_mode_is_the_default, ::spaces_mode_puts_a_destroyed_departed_desktop_back_on_replug, ::spaces_mode_puts_a_kept_desktop_and_its_window_back_however_macos_scattered_them; chaos:plain-replug, short-unplug, fast-churn.
- Merge risk: display balancing. Upstream rebalances and never returns anything.

<a id="dc-02"></a>
**DC-02 · With `displaced_windows = "float"` a departed display's windows float over the survivor, and the survivor's tree is not reshaped.**
- Fixed: `86cb1a8`; 0.5.3-plus.1 (the default until `4101da8`).
- Observe: the float pass of `chaos.py matrix`. In this mode a tiled window coming back floating is correct.
- Coverage: unit:display_archive::unplugged_display_windows_float_over_the_survivor_without_reshaping_it; chaos matrix (float).
- Merge risk: display balancing.

<a id="dc-03"></a>
**DC-03 · With `displaced_windows = "tile"` the departed windows join the survivor's tree as one cluster.**
- Fixed: `86cb1a8`; 0.5.3-plus.1.
- Coverage: unit:display_archive::tile_mode_clusters_the_departed_windows_into_the_survivor; chaos matrix (tile).
- Merge risk: display balancing.

<a id="dc-04"></a>
**DC-04 · With `restore_display_layouts = false` rift keeps no record and does no return, as upstream did.**
- Coverage: unit:display_archive::disabled_setting_keeps_the_old_behaviour.
- Merge risk: display balancing.

<a id="dc-05"></a>
**DC-05 · The record waits only for the displays present when it was taken. A display that comes and goes meanwhile, such as another desk's monitor or a lid's pseudo display, is neither recorded nor waited for.**
- Symptom: one display that never came back wedged the record for good. Later unplugs got no settle, replugs restored nothing, and there was not one `display_record` log line all day. Eric's rift had been in that state for two days.
- Cause: `record_departure` appended every later departed display, and `reconcile_record` needed all of them back at once.
- Fixed: `2948ca7`; 0.5.5-plus.1; memory `unplug-space-id-churn`.
- Coverage: unit:display_archive::a_display_that_comes_and_goes_while_another_is_away_is_not_waited_for; chaos:different-monitor, one-of-two-drops.
- Merge risk: display balancing.

<a id="dc-06"></a>
**DC-06 · The survivor is settled again at every departure that destroys one of its desktops, including the desktop rift made at the departure before.**
- Symptom: only the first unplug got a stand-in desktop. At later unplugs the survivor's windows stayed merged among the visitors'.
- Fixed: `2948ca7`; 0.5.5-plus.1.
- Coverage: unit:display_archive::the_survivor_is_settled_again_when_a_later_departure_destroys_its_made_desktop; chaos:plain-replug (three cycles).
- Merge risk: display balancing.

<a id="dc-07"></a>
**DC-07 · A record taken at wake describes the layout from before the lid closed: the pre-churn snapshot and the last whole display set are held across an incoherent report.**
- Symptom: after closing the lid with an external display attached, the record held trees that were already merged and no display it could settle, so nothing came back.
- Cause: the snapshot expired after 10 s, and the display list was read from a half-reported state. A lid close reports a pseudo managed display (`78D9F424-…`) that is never a screen, and `display_set_changed` stays false until wake.
- Fixed: `2948ca7`; 0.5.5-plus.1; memory `unplug-space-id-churn`.
- Observe: real hardware only: close the lid, wake, then dump the flight recorder.
- Coverage: unit:display_archive::the_record_is_taken_from_the_last_whole_display_set; trace:display_churn_clamshell (generic invariants only); chaos:clamshell approximates it by taking the main display away.
- Merge risk: display balancing.

<a id="dc-08"></a>
**DC-08 · A layout mode switched while a display was away survives the display's return. A change of mode counts as rearranging the desktop.**
- Fixed: `2948ca7`; 0.5.5-plus.1.
- Coverage: unit:display_archive::a_layout_mode_switched_while_the_display_was_away_is_kept.
- Merge risk: display balancing, PR 688.

<a id="dc-09"></a>
**DC-09 · An unplug the Mac sleeps through straight after is finished at wake. The settle is idempotent, and the first whole report after a wake redoes whatever Dock did not do.**
- Symptom: windows stayed merged although rift had reacted in time; Dock was asleep before it carried out the moves.
- Fixed: `58eb3cd`; 0.5.5-plus.1.
- Observe: real hardware: unplug, close the lid within a second, then wake.
- Coverage: unit:display_archive::a_settle_that_sleep_cut_short_is_done_again_at_wake.
- Merge risk: display balancing.

<a id="dc-10"></a>
**DC-10 · A desktop rift made at an unplug is destroyed only once its windows have somewhere to go. If the returning display brings no fresh desktop for the survivor, the made desktop stays, windows and all.**
- Fixed: `2948ca7`; 0.5.5-plus.1.
- Coverage: unit:display_archive::a_made_desktop_that_nothing_replaces_stays_with_its_windows.
- Merge risk: display balancing.

<a id="dc-11"></a>
**DC-11 · If the user destroys a stand-in desktop while a display is away, the record forgets it, along with the desktop it stood in for and the windows filed on either. The wake recheck does not make it again or reorder the desktops.**
- Symptom: "spaces moved around after sleep". Every wake made a new stand-in, pulled windows onto it, switched to it and walked the other desktops around it.
- Cause: the record assumed only macOS removes the survivor's desktops, and `recheck_after_wake` re-ran `settle_after_departure`.
- Fixed: `8b9b2f4`; 0.5.5-plus.3; memory `display-record-stale-stopgap-on-wake`.
- Observe: the log line `A desktop was destroyed while a display is away; the record forgets it` and Act `record_forget`. The regression's signature is `Made the survivor a desktop … gone=<made id>` after a wake with `display_set_changed: false`.
- Coverage: unit:display_archive::a_made_desktop_the_user_destroys_is_forgotten_and_not_made_again_at_wake. No VM scenario destroys a stand-in.
- Merge risk: display balancing.

<a id="dc-12"></a>
**DC-12 · A desktop claimed by both a departing display and the survivor belongs to the departing display. A snapshot in which SkyLight and the display list disagree is read as a reshuffle and not recorded.**
- Symptom: a replug piled all six desktops onto the laptop, and the returning monitor got one empty desktop.
- Cause: SkyLight hands a departing display's desktops to the survivor before the display list has dropped the display.
- Fixed: `47717ef`; 0.5.5-plus.3.
- Coverage: unit:display_archive::a_desktop_the_window_server_has_already_given_away_stays_the_departing_displays.
- Merge risk: display balancing.

<a id="dc-13"></a>
**DC-13 · When a recorded tree cannot be restored, the desktop's recorded layout modes are restored on their own, and the failure is logged at warn.**
- Symptom: a stacked desktop came back tiled after a replug, and the failure was logged at debug, below the level the service runs at.
- Fixed: `47717ef`; 0.5.5-plus.3.
- Coverage: unit:engine::adopting_layout_modes_puts_a_desktop_back_on_the_modes_it_had; chaos:stack-across-churn (`check_mode`).
- Merge risk: PR 688.

<a id="dc-14"></a>
**DC-14 · A desktop that macOS 27 reaps on its own after a reconfiguration does not throw the record away. A desktop that disappears within 30 s (`REAP_AFTER_CHURN`) of the window server last moving windows for a display change is the window server's doing, not the user's.**
- Symptom: the record was discarded moments after it was taken: rift's stand-in was reaped 3.56 s after it was made, so the replug restored nothing.
- Cause: `forget_desktops_destroyed_while_away` read any desktop that vanished with the display set unchanged as the user's act, and rift's churn flag clears within about 100 ms.
- Fixed: `8851663`; 0.5.5-plus.3; memory `macos27-reaps-desktops-and-owns-restoration`.
- Observe: compare `SLSGetDisplayReconfigureTimeWhenWindowsLastMoved()` (mach absolute time) with the log. `DestroySpace` is absent while desktops vanish.
- Coverage: unit:display_archive::a_made_desktop_the_window_server_reaps_leaves_the_record_standing, unit:display_churn::a_display_change_is_as_recent_as_either_clock_says. The guess that making a desktop and filling it in one pass dodges the reaper has never been checked live.
- Merge risk: display balancing (upstream's churn quarantine).

<a id="dc-15"></a>
**DC-15 · A departing display's destroyed desktop that held windows gets a stand-in, placed in its own display's order. An empty one gets none, because the reaper takes it first.**
- Symptom: closing the lid with an external attached piled the laptop's windows onto the tiling on the external screen. The drift was then recorded as the user's doing, and the replug put the windows back in the wrong place.
- Cause: the settle looked for destroyed desktops only among the survivor's. The list of what was still on screen came from rift's own display map, which is updated after the settle runs.
- Fixed: `d343050`; 0.5.5-plus.3.
- Coverage: unit:display_archive::a_departed_displays_destroyed_desktop_gets_a_desktop_of_its_own, ::a_departed_displays_empty_destroyed_desktop_gets_no_desktop; chaos:clamshell.
- Merge risk: display balancing.

<a id="dc-16"></a>
**DC-16 · A destroyed desktop is paired with its replacement by the windows on it, across all displays. The display and the position in the list only break ties, and count for less than one shared window.**
- Symptom: a desktop's tree landed on the desktop next to the one holding its windows. When macOS minted the replacement on the other display, windows ended up on the wrong desktop and a desktop went missing.
- Cause: the pairing zipped the vanished and appeared lists display by display, but recorded traces show a desktop changing display 20 times in one clamshell session.
- Fixed: `4ab2e07`, `9644c4a` (`desktop_match`), `64ac8a5`; 0.5.5-plus.3, 0.5.10-plus.1.
- Coverage: unit:desktop_match (9 tests, e.g. ::the_lid_case_two_displays_renumbered_at_once, ::content_outvotes_the_display_a_desktop_used_to_be_on, ::two_desktops_do_not_both_claim_one), unit:display_archive::a_replacement_minted_on_the_other_display_is_still_found; chaos:clamshell, dock-two-monitors.
- Merge risk: display balancing.

<a id="dc-17"></a>
**DC-17 · A recorded display that the window server has stopped listing is given up after two minutes (`GIVE_UP_ON_DISPLAY`), so the rest can be put back. The absence ages only while display reports keep arriving, and the survivor is never given up on.**
- Symptom: after opening a lid out of clamshell and shutting it again, the return never ran: there was no `Displays back` all session, and the survivor was settled five times.
- Fixed: `4ab2e07` (20 s), then `d0a4722` (raised to 120 s, because 20 s cost a 30-second unplug its trees); 0.5.5-plus.3.
- Observe: Act `record_give_up`; the log line `giving up on it so the rest can be put back`. On a quiet machine the timer never fires, so a harness must keep display reports flowing.
- Coverage: unit:display_archive::a_display_the_window_server_stops_listing_is_given_up_on; chaos:long-absence (idle, must not give up), chaos:busy-absence (must give up); trace:display_churn_clamshell.
- Merge risk: display balancing.

<a id="dc-18"></a>
**DC-18 · When a display the record gave up on comes back, that is treated as its return, and its desktops go back to it.**
- Symptom: with the LG away for eight minutes while the laptop was in use, on the replug the laptop kept the LG's desktops with their windows squeezed onto it, and the LG got an empty one ("all the windows just go offscreen").
- Fixed: `0c41b03` (`display_archive.given_up`, `revive_given_up_display`); 0.5.10-plus.5; memory `give-up-then-replug`.
- Observe: Act `record_revived`. The given-up record lives in memory only, so restarting rift while the display is away loses it.
- Coverage: unit:display_archive::a_display_given_up_on_that_comes_back_gets_its_desktops_back; chaos:busy-absence.
- Merge risk: display balancing.

<a id="dc-19"></a>
**DC-19 · A revived return never moves a display's only shown desktop, and leaves the blank desktop macOS minted on the monitor until it can be retired. It anchors desktop moves only on desktops listed on the target display, and a window listed on every desktop does not make any of them look occupied.**
- Symptom: the LG's blank desktop was sent to the laptop and then used as the anchor, so the LG's own desktops followed it there. The receiving display also showed a double menu bar.
- Cause: minted desktops with windows parked on them were filed as user-made (`unknown`); the guard that protects a display's shown desktop was gated on `record.arrival`, which is false for a revived record; and the anchor fell back to a stale `space_state.screens`.
- Fixed: `164aef9`; 0.5.10-plus.8; memory `revived-return-sends-lg-desktops-to-laptop`.
- Observe: the log line `Sent a desktop back … after=X`, where X was itself just sent to another display. Moving a display's shown desktop leaves two `Menubar` windows on the receiver; the guest's own `menubar-test.py` and `mbtool` count them (neither is in `scripts/`).
- Coverage: unit:display_archive::a_revived_return_leaves_the_monitor_its_blank_desktop_with_windows_parked_on_it; chaos:busy-absence, plain-replug, desktop-to-home-monitor.
- Merge risk: display balancing.

<a id="dc-20"></a>
**DC-20 · The window server's own reshuffling is not taken for the user moving a window. Placements during a display change are judged by the window server's last-moved clock as well as by rift's 10 s `CHURN_SETTLE`.**
- Symptom: two displays' contents swapped over, and the record was overwritten with wherever macOS had dumped the windows.
- Fixed: `c00680c`; 0.5.5-plus.3.
- Observe: a burst of `Window placed by the user while a display is away` means windows are being mis-attributed to the user.
- Coverage: unit:display_archive::a_window_the_window_server_is_still_moving_is_not_taken_for_the_users; chaos:long-absence.
- Merge risk: display balancing.

<a id="dc-21"></a>
**DC-21 · A single report that carries both a departure and a return, as when a pseudo display appears and goes again across a replug, does not run a settle. The settle is skipped once every recorded display is back.**
- Symptom: the stand-in became permanent, and macOS's new desktop sat empty beside it.
- Cause: the settle's `record.seen.extend(listed_all)` filed the return's fresh desktops as seen while a display was away. `seen` is only written during a settle, so it is not a timeline.
- Fixed: `c00680c`; 0.5.5-plus.3; memory `settle-and-return-in-one-report`.
- Observe: real hardware (a DELL U2724D with a P2419HC produced it). `settle_after_departure` and `reconcile_record` run inside one `handle_event`, about 40 ms apart.
- Coverage: unit:display_archive::a_settle_does_nothing_once_every_display_is_back. The VM cannot produce a pseudo display.
- Merge risk: display balancing.

<a id="dc-22"></a>
**DC-22 · Desktops that macOS mints when the set of displays changes in any way are retired once they are empty, not shown, and not their display's only desktop. A desktop made while the displays stayed the same belongs to the user and is left alone.**
- Symptom: one empty shell desktop was left per plug/unplug cycle (162 and 664 after an LG replug; 126 to 179 after twenty VM cycles). A second monitor joining left two blank desktops on the laptop, which a lid close then carried over to the monitor.
- Cause: a desktop was removed only if it was empty at the moment rift looked, and `record_arrival` noted litter only when exactly one display was already present.
- Fixed: `c00680c` (first sightings), `164aef9` (`note_minted_desktops` and litter retirement, watched for 15 minutes); 0.5.5-plus.3, 0.5.10-plus.8; memory `churn-leaks-empty-desktops`, `per-path-guards-keep-missing-routes`.
- Observe: Act `litter_noted` and `litter_destroyed`; the log line `A desktop macOS minted for the return holds nothing`.
- Coverage: unit:display_archive::only_the_desktops_macos_mints_mid_churn_are_up_for_retirement, unit:floating_placement::blank_desktops_minted_for_a_plug_go_once_nothing_needs_them, ::blank_desktops_minted_when_a_second_monitor_joins_go, ::a_desktop_made_with_the_displays_unchanged_is_left, ::a_blank_minted_desktop_on_screen_waits_for_the_switch_away; chaos:plain-replug, fast-churn (`check_no_desktop_leak`). The second-monitor mint does not reproduce in the VM.
- Merge risk: display balancing.

<a id="dc-23"></a>
**DC-23 · The desktop rift made for a departure stays on the retirement list until its windows have left. It is checked again on every space change and abandoned only after `RETIRE_GIVE_UP`.**
- Symptom: every churn whose return ended on its three-second deadline left behind one empty desktop that rift had made.
- Fixed: `37687ea`; 0.5.10-plus.1.
- Coverage: unit:display_archive::a_made_desktop_the_windows_have_not_left_yet_is_retired_once_they_have; chaos:plain-replug, fast-churn (`check_no_desktop_leak`).
- Merge risk: display balancing.

<a id="dc-24"></a>
**DC-24 · When rift destroys a desktop it made, it forgets that desktop's workspaces and their layout state without removing the slotmap entries (removing them panicked the reactor).**
- Symptom: `workspace leak N -> N+1` on every cycle. Or the reactor panicked with `invalid SlotMap key used` right after `Destroyed the desktop made at departure`, after which rift answered nothing and the harness reported "rift lists 0 displays".
- Fixed: `bdd5c7f` (`forget_space`), `e2a3db2` (`take_workspaces_of` detaches the workspaces instead of removing them); 0.5.10-plus.1.
- Coverage: unit:display_archive::spaces_mode_puts_the_survivors_window_back_after_a_takeover (its assertion that the destroyed desktop's workspaces go, added in `bdd5c7f`); chaos:plain-replug, fast-churn, different-monitor (`check_no_workspace_leak`).
- Merge risk: PR 688.

<a id="dc-25"></a>
**DC-25 · A desktop whose windows come back from a churn in a different order is put back in its recorded order. Only layout commands rift runs, placements and mode changes count as the user rearranging it.**
- Symptom: "kept every window but reordered their slots" after a plain replug, a fast churn or a short unplug.
- Fixed: `f918ecd`; 0.5.10-plus.1.
- Coverage: unit:display_archive::a_reordering_nobody_asked_for_is_put_back; chaos:plain-replug, short-unplug (`check_slot_order`).
- Merge risk: display balancing, PR 688.

<a id="dc-26"></a>
**DC-26 · A stack, and a tree's order, survive a display attach. Windows that leave their tree one by one all go back from the single pre-churn snapshot, not from per-window snapshots taken as the tree was cut down.**
- Symptom: a three-member `vertical_stack` was gone the moment a second display was plugged in, or came back with the same windows in a different order.
- Fixed: `3339529` (with `162c778`, which carried part of it); 0.5.10-plus.1; memory `churn-breaks-stacks-and-flashes-overlap`.
- Coverage: unit:reactor::a_stack_keeps_its_order_through_the_desktops_a_display_attach_walks_it_over, unit:display_archive::a_trees_order_survives_its_windows_leaving_and_returning; chaos:stack-across-churn, stack-swallow (`check_stacks`, keyed on each stack's ordered members).
- Merge risk: 0677b05, PR 688.

<a id="dc-27"></a>
**DC-27 · A desktop that a departed display handed over to the survivor is arranged once for its new screen.**
- Symptom: two windows sat at the identical frame (1925,36,2540,1306) on a (56,31,2494,1316) screen and a third at x=-1179, and rift counted all of them as tiled.
- Fixed: `4080961`; 0.5.10-plus.1.
- Coverage: unit:reactor::a_desktop_handed_over_by_a_departed_display_is_laid_out_for_its_new_screen.
- Merge risk: PR 688, display balancing.

<a id="dc-28"></a>
**DC-28 · A window that opens on a desktop no display is showing is still given a frame: that desktop asks for one more visit (`arrange_pending`).**
- Symptom: Safari reopened at (2600,260,1324x856) on a screen that ends at x=2550, off every display, until an unrelated churn arranged its desktop.
- Fixed: `02e7e65`; 0.5.10-plus.1.
- Coverage: unit:reactor::a_window_that_arrives_on_a_desktop_nobody_is_showing_is_still_laid_out.
- Merge risk: PR 688, reactor rewrite.

<a id="dc-29"></a>
**DC-29 · For five seconds after the return pass (`AFTERCARE`), a window that the window server puts somewhere the pass did not is sent home once, but only while the window server says it is still moving windows for the change.**
- Symptom: a window arrived on the wrong desktop 1.24 s after a pass that reported `windows_waited_for=0`, and sat there for 51 s until it was dragged back by hand.
- Cause: `finish_pass` drops the record at `Stage::Back`, and every guard that catches stragglers reads through the record.
- Fixed: `b1aa66b`; 0.5.5-plus.5; memory `back-pass-finishes-too-early`.
- Observe: Act `record_aftercare (wid, landed, home)`; `grep 'sent it home'` in the log.
- Coverage: unit:display_archive::a_window_the_window_server_moves_after_the_return_is_sent_home, ::a_window_moved_after_the_return_with_the_window_server_quiet_stays_put, ::a_window_is_only_sent_home_once_after_the_return; chaos:straggler-after-return.
- Merge risk: display balancing.

<a id="dc-30"></a>
**DC-30 · A window that aftercare sends home counts as arrived there, even while a frame write for its old tree is still pending.**
- Symptom: one window drifted a desktop further on every replug cycle (310, 314, 318 and on), and ended up hidden and untiled on a stand-in nobody was showing.
- Fixed: `2dd628d`; 0.5.10-plus.1; memory `aftercare-trusts-tree-over-server`. The resend on every cycle stopped with the record fixes of 2026-09-23: zero sends over six cycles.
- Coverage: unit:reactor::a_window_aftercare_sends_home_is_taken_to_have_arrived_there; manual (`scripts/aftercare-drift-test.py`, run after `straggler-after-return`).
- Merge risk: display balancing.

<a id="dc-31"></a>
**DC-31 · The departure record includes windows on desktops that have no tree because they were never shown. Their homes come from the pre-churn snapshot, never from a live reading.**
- Symptom: one window does not come back with the rest of its desktop. That was 7 of 12 matrix failures.
- Cause: the record was built from the layout trees, which exist only for desktops that have been shown. Such a window reported `is_floating: false`, so it looked tiled.
- Fixed: `0e6a1f5`; 0.5.10-plus.1; memory `departure-record-blind-to-treeless-desktops`.
- Observe: Act `record_members {"listed","recorded","missing":[…],"pre_churn"}`. The limbo itself is `query layout --space-id <hidden>` answering "not found" while `query windows --space-id <hidden>` lists the windows.
- Coverage: unit:display_archive::a_window_on_a_desktop_with_no_tree_is_still_recorded_at_departure.
- Merge risk: display balancing.

<a id="dc-32"></a>
**DC-32 · When a display arrives with no record open, rift records the display that was already there and puts its desktops, windows and trees back, leaving the newcomer as macOS set it up.**
- Symptom: after rift restarted while the laptop was undocked, plugging in the LG switched the laptop to a fresh empty desktop, moved windows off the one in use and broke stacks. The next departure then recorded that damage as the arrangement.
- Cause: only departures were recorded. `archive_departed_displays` clears the pre-churn snapshot on every change of display set, so the arrival hook has to run first.
- Fixed: `2c4e282`, `2e5e9fa` (record from the live trees when no window has left one yet); 0.5.10-plus.1; memory `arrival-has-no-record`. Scope: exactly one display before the arrival, spaces mode, and a fresh snapshot only.
- Coverage: unit:display_archive::an_arrival_with_no_record_puts_the_display_that_was_here_back, ::an_arrival_before_any_window_has_left_a_tree_is_still_recorded; trace:display_churn_clamshell; chaos:become-main, desktop-to-home-monitor, desktop-to-office-monitor.
- Merge risk: display balancing.

<a id="dc-33"></a>
**DC-33 · The repair after an arrival never stops a later departure from being recorded, and never takes the desktop the arriving display is showing.**
- Fixed: `a9bde7d`; 0.5.10-plus.1.
- Coverage: unit:display_archive::a_departure_is_recorded_even_while_an_arrival_is_being_repaired, ::an_arrival_pass_does_not_take_the_desktop_the_new_display_is_showing; chaos:become-main.
- Merge risk: display balancing.

<a id="dc-34"></a>
**DC-34 · When a monitor arrives as main and takes the desktop the laptop was showing, either just its id or windows and all, the laptop's windows and layout stay on the laptop.**
- Symptom: every laptop window ended up on the monitor. In the id-only case, rift's own Back pass sent them to that id.
- Fixed: `12cd956`, `ea47a9d`; 0.5.10-plus.5; memory `arrival-takes-laptop-desktop`.
- Observe: a harness message "laptop needs a desktop holding the windows … held {}", with the windows listed under the monitor, is this bug.
- Coverage: unit:display_archive::an_arrival_that_takes_a_desktops_id_leaves_its_windows_where_they_are, ::an_arrival_that_takes_a_desktop_with_its_windows_sends_the_windows_back; chaos:desktop-to-home-monitor, desktop-to-office-monitor.
- Merge risk: display balancing.

<a id="dc-35"></a>
**DC-35 · The pre-churn snapshot is taken fresh for each churn, and lapses three quiet seconds after its last window leaves.**
- Symptom: an unplug a few seconds after a plug recorded the trees as the plug's late window moves had left them, so the return had no order to put back.
- Fixed: `31d138c`, `32f571e` (it used to be a 10 s TTL, from `86cb1a8`); 0.5.10-plus.1.
- Coverage: unit:display_archive::a_window_leaving_after_a_quiet_spell_takes_a_new_pre_churn_snapshot, ::a_window_leaving_mid_burst_keeps_the_pre_churn_snapshot; chaos:short-unplug, fast-churn.
- Merge risk: display balancing.

<a id="dc-36"></a>
**DC-36 · Desktops rift is retiring are left out of a departure's record, and a lost desktop that held no windows gets no stand-in.**
- Symptom: an extra desktop was left behind on every replug, and rift made a stand-in "for its windows" for an empty desktop that macOS had reaped.
- Fixed: `94a0e44`, `3b54f5d`; 0.5.10-plus.1.
- Coverage: unit:display_archive::a_desktop_being_retired_is_left_out_of_a_departure_record, ::an_empty_desktop_macos_reaps_at_a_departure_gets_no_stand_in; chaos:plain-replug (`check_no_desktop_leak`).
- Merge risk: display balancing.

<a id="dc-37"></a>
**DC-37 · Undocking from two monitors gives every destroyed desktop that held windows a stand-in of its own, and an away display's desktops are never taken for the laptop's.**
- Fixed: `336e821`; 0.5.10-plus.1.
- Coverage: unit:display_archive::every_destroyed_desktop_with_windows_gets_a_desktop_of_its_own; chaos:dock-two-monitors.
- Merge risk: display balancing.

<a id="dc-38"></a>
**DC-38 · When a monitor the record never knew about leaves, the record's picture of the laptop is brought up to date. Windows waiting for the first monitor still go back to it.**
- Symptom (commute: unplug the office monitor, use the home one, unplug that): the laptop's windows went back to the desktops of when the office monitor left, out of their layouts, and came back floating.
- Fixed: `6096e28`; 0.5.10-plus.1.
- Coverage: unit:display_archive::a_monitor_the_record_never_saw_leaving_refreshes_the_laptop_not_the_office; chaos:commute.
- Merge risk: display balancing.

<a id="dc-39"></a>
**DC-39 · A window macOS carries onto a display the record does not know (a different monitor on the same port, or a hot swap) is sent back while the window server is still moving windows for the change. A window the user moves there afterwards stays.**
- Fixed: `e45dc2a`, `601898b` (looked for at every display report), `bf1da81` (counted as on its way home), `46e7dff` (the arrival's own windows are left to its pass); 0.5.10-plus.1.
- Coverage: unit:display_archive::a_window_carried_onto_a_display_the_record_does_not_know_is_sent_back, ::a_window_found_on_a_display_the_record_does_not_know_is_sent_back, ::a_window_moved_onto_an_unknown_display_after_the_change_stays, ::an_arrivals_record_does_not_pull_windows_off_the_arriving_display; chaos:different-monitor, hot-swap.
- Merge risk: display balancing.

<a id="dc-40"></a>
**DC-40 · A carried-off window whose recorded desktop no longer exists follows the windows recorded beside it. The case seen was a float, when a monitor arrived as main and macOS replaced the laptop's desktop.**
- Fixed: `c3afc8f`; 0.5.10-plus.1.
- Coverage: unit:display_archive::a_window_whose_home_was_replaced_goes_where_its_neighbours_went; chaos:commute (which floats one window).
- Merge risk: display balancing.

<a id="dc-41"></a>
**DC-41 · An arrange for a display or desktop that the window server has already moved is held until rift catches up, run again afterwards, and run anyway if the display goes on disagreeing.**
- Symptom: unplugging an ultrawide that sat above the laptop wrote a float below the bottom of the laptop's screen. A desktop dragged onto a monitor in Mission Control left a window behind, written at the old screen's coordinates.
- Fixed: `ce24238`, `5baa12b`, `9c5d200`; 0.5.10-plus.1.
- Coverage: unit:fullscreen_slots::an_arrange_for_a_display_that_has_moved_writes_nothing, ::an_arrange_for_a_desktop_moved_to_another_display_writes_nothing, ::a_held_arrange_is_run_again, ::a_display_that_goes_on_disagreeing_is_arranged_anyway; chaos:commute, desktop-to-home-monitor.
- Merge risk: reactor rewrite, display balancing.

<a id="dc-42"></a>
**DC-42 · For ten seconds after a display change, a window that looks "already there" is checked against its live window-server frame. The ten seconds are timed from either the window server's last move or the end of rift's own handling of the change. A stale window skipped as redundant gets a rearrange, and a write left unanswered for a second or more is sent again.**
- Symptom: tiled windows still overlapped 1.1 s after `display_churn_end`. Safari had moved without a single frame-change report, and a write rift made 6 ms before the reconfiguration was silently undone. A TextEdit stayed on top of its neighbour after two monitors arrived together.
- Fixed: `460bd4e`, `8fd0634`, `1abdf49`; 0.5.10-plus.1, plus.3, plus.5; memory `stale-frame-cache-after-display-change`.
- Observe: Act `layout_stale_cache`. Before the fix, every arrange logged `layout_skip … "already there"`.
- Coverage: unit:floating_placement::a_tile_moved_unreported_by_a_display_change_is_written_back, ::a_tile_is_not_rewritten_outside_a_display_change, ::a_write_left_unanswered_after_a_display_change_is_sent_again, ::a_tile_out_of_place_with_its_write_pending_is_looked_at_again; chaos:dock-two-monitors, hot-swap, fast-churn.
- Merge risk: reactor rewrite.

<a id="dc-43"></a>
**DC-43 · In the seconds after a display change, a size report with no drag behind it is an echo. The window is put back in its tile rather than the report being read as a resize or a request for fullscreen within the gaps.**
- Symptom: after a monitor came back, a window that had been written full width while briefly alone on its desktop covered its neighbour once the neighbour returned.
- Fixed: `64e92f8`; 0.5.10-plus.5.
- Observe: Act `resize_ignored_after_display_change`.
- Coverage: unit:reactor::a_size_report_right_after_a_display_change_is_not_a_resize; chaos:commute.
- Merge risk: reactor rewrite, PR 688.

<a id="dc-44"></a>
**DC-44 · When a display arrives, macOS moves the windows it remembers on it about 100 ms before rift hears of the change. A frame moved as a whole, or moved off the window's screens, is not taken for a resize; a self-fullscreen entry or exit is checked first. The window is laid back by the arrange after the change has settled, and never written while the change is under way.**
- Symptom: `bsp_resize` moved an edge to x=2930 on a 2494-wide screen, and the next arrange gave a neighbour a 115 px slot. Writing the window back at once threw it onto the other display.
- Fixed: `068da05`, `91df77a`; `d15c8f9` was reverted by `4851a76`; 0.5.10-plus.1; memory `macos-relocates-windows-before-plug`.
- Observe: Act `resize_ignored_relocation`. Before the fix, `bsp_resize` reported a `to` outside its `screen`. A flash of overlap lasting about 0.4 s is the accepted cost.
- Coverage: unit:reactor::a_window_moved_as_a_whole_is_not_taken_for_a_resize, ::a_window_going_fullscreen_is_not_put_back_as_a_relocation, ::a_window_resized_by_one_edge_is_still_a_resize; chaos:transient-glitch; manual (`scripts/mc-seam-test.py plug`).
- Merge risk: reactor rewrite.

<a id="dc-45"></a>
**DC-45 · A moved frame on its own does not change a window's desktop while the window server still has the window on the old one, unless the user is dragging it.**
- Symptom: a window macOS moved past the edge of every display was taken out of its tree for another desktop and never put back, so it read as floating.
- Fixed: `dd0e80d`; 0.5.10-plus.1.
- Coverage: unit:reactor::a_frame_move_the_window_server_does_not_confirm_keeps_the_desktop.
- Merge risk: reactor rewrite.

<a id="dc-46"></a>
**DC-46 · A report that a window has left the desktop it has just arrived on is ignored while the window server says the window is on that desktop and drawn.**
- Symptom: a window sent home after a return dropped out of its tree and was marked hidden while still on screen. It was neither tiled nor floating, and the tile key did nothing.
- Fixed: `8bef43d`; 0.5.10-plus.1.
- Coverage: unit:reactor::a_window_still_on_the_desktop_it_was_reported_leaving_stays_tiled.
- Merge risk: reactor rewrite.

<a id="dc-47"></a>
**DC-47 · During a display change, the window server's answer beats a flickering notice that a window appeared on another desktop. Outside a change, such a notice is still a move.**
- Symptom: Safari was filed on its own, apart from the other windows, when a display took over as main.
- Fixed: `c937ec5`; 0.5.10-plus.1.
- Coverage: unit:reactor::an_appearance_the_window_server_denies_mid_churn_is_not_a_move, ::an_appearance_outside_a_churn_is_still_a_move; chaos:become-main.
- Merge risk: reactor rewrite.

<a id="dc-48"></a>
**DC-48 · A float that a display change has left almost entirely off screen is brought back in the seconds after the change, onto the screen showing its own desktop. A float parked off screen at any other time stays where it is.**
- Fixed: `40701dc`, `230b03c`; 0.5.10-plus.1.
- Coverage: unit:floating_placement::a_float_a_display_change_left_off_screen_is_brought_back, ::a_rescued_float_comes_back_to_its_own_desktops_screen, ::a_float_still_mostly_on_screen_is_left, ::a_float_parked_off_screen_without_a_display_change_is_left; chaos:monitor-moved, rearranged-while-attached (both float one window).
- Merge risk: PR 688 (floating), reactor rewrite.

<a id="dc-49"></a>
**DC-49 · Every float on a desktop that has changed display, by a plug, an unplug or a Mission Control drag, is nudged wholly on screen once the desktop is shown, until it has been shown for three seconds. Nothing is written during a churn or while Mission Control is open.**
- Symptom: after a desktop was dragged onto the LG, Obsidian sat at x=2520 of 2560 and Preview hung a third off the edge.
- Fixed: `164aef9` (a second rule in `rescue_floats_left_off_screen`, plus `note_desktops_moved`); 0.5.10-plus.8; memory `off-edge-windows-are-floats`.
- Observe: before suspecting the tree, check whether the windows are floating at all, with `rift query workspaces --space-id N`.
- Coverage: unit:floating_placement::a_float_on_a_desktop_moved_to_another_display_is_brought_fully_on_screen, ::a_moved_desktops_floats_wait_until_it_is_shown, ::a_float_parked_off_an_edge_after_the_move_settled_is_left; manual (`scripts/float-desktop-move-test.py`, which uses `hopapp`).
- Merge risk: PR 688, display balancing.

<a id="dc-50"></a>
**DC-50 · A float that rift places from its remembered frame goes on the screen showing its desktop, not at stale global coordinates.**
- Symptom: after the display arrangement's origin moved from -2560 to 0, a parked float was written to x=-2193.
- Fixed: `23def02` (`onto_screen` with its 97% rule; live frames that are only followed are left alone); 0.5.10-plus.5.
- Coverage: unit:engine::a_stored_float_frame_off_the_screen_is_written_onto_it; chaos:busy-absence.
- Merge risk: PR 688.

<a id="dc-51"></a>
**DC-51 · While the screen is locked, rift buffers topology changes and keeps its last display snapshot, by design. Everything resumes at unlock.**
- Symptom when misread: "rift sees no displays", with status showing 0 screens during a lock.
- Fixed: by design. Upstream's session gating, fed by loginwindow-frontmost hints in `notification_center.rs` and `process.rs`; memory `locked-screen-zero-screens`.
- Observe: Act `screen_refresh ["buffered", false, true, false]`. Check `CGSSessionScreenIsLocked` before debugging.
- Coverage: unit:spaces::session_lock_buffers_space_updates_until_unlock_rescan, unit:reactor::session_gate_ignores_discovery_and_replays_one_refresh_after_unlock, unit:notification_center::unlock_fallback_* (all upstream tests). The issue-633 standby cycle, an external monitor asleep behind a locked screen that comes back on a new desktop id, has no coverage at all.
- Merge risk: display balancing. This cycle is the test for reversing the standing decision.

<a id="dc-52"></a>
**DC-52 · When the main display is taken over, the visitors are parked on the survivor's own desktop where it has one, and the survivor's lost desktop is restored once the other display is back. Without the scripting addition, the arrangement is left as macOS made it.**
- Fixed: `86cb1a8`; 0.5.3-plus.1.
- Coverage: unit:display_archive::main_display_space_taken_over_by_the_survivor_parks_windows_on_its_own_space, ::takeover_that_destroys_the_survivors_space_brings_its_windows_back_on_replug, ::spaces_mode_puts_the_survivors_window_back_after_a_takeover, ::takeover_without_the_scripting_addition_is_left_as_macos_made_it; chaos:become-main, clamshell.
- Merge risk: display balancing.

<a id="dc-53"></a>
**DC-53 · What the user did while a display was away still stands after it returns. Windows and desktops moved or made by any means, Mission Control included, stay as left, and a rearranged desktop keeps its arrangement scaled to its screen. `space restore-departure` puts such a desktop back on demand. An explicit hotkey, drop or modifier drag on a displaced window adopts it for the display it is on.**
- Fixed: `86cb1a8`, `4101da8`; 0.5.3-plus.1.
- Coverage: unit:display_archive::spaces_mode_leaves_a_window_where_the_user_put_it_while_away, ::spaces_mode_keeps_a_desktop_rearranged_while_away_and_can_put_it_back, ::spaces_mode_brings_a_desktop_made_while_away_back_to_the_survivor, ::a_displaced_window_the_user_handles_is_adopted_by_the_display_it_is_on. No VM scenario changes anything while a display is away.
- Merge risk: display balancing.

<a id="dc-54"></a>
**DC-54 · A display that comes back showing another of its desktops is switched back to the desktop its layout lives on. A display that blinks back on the same desktop is left alone.**
- Fixed: `86cb1a8`, `9053fdd`.
- Coverage: unit:display_archive::display_returning_on_its_other_desktop_is_switched_back_to_the_layouts_desktop, ::display_that_blinks_back_with_the_same_space_is_left_alone; chaos:short-unplug.
- Merge risk: display balancing.

<a id="dc-55"></a>
**DC-55 · Each of these settles with no window lost, none in limbo, and no overlap lasting past a second: a churn while a space switch is in flight, a resolution change (`SET_MODE`, with no add or remove), a scale change, a display rearranged in Settings, a monitor moved to the other side, and one of two monitors dropping out.**
- Fixed: there is no single fix. These are the battery's real-world scenarios (`8523ed2`, `7f4e973`, `cab6197`), run against the fixes above.
- Coverage: chaos:churn-during-space-switch, resolution-churn, scale-change, rearranged-while-attached, monitor-moved, one-of-two-drops.
- Merge risk: display balancing.

<a id="dc-56"></a>
**DC-56 · Overlap during a churn is bounded. Windows may overlap while macOS moves them to their remembered spots (measured at under 0.64 s), but no tiled overlap persists for one second outside a display change.**
- Symptom: two TextEdits overlapped by 1757x1054 in one of 29 samples taken mid-churn, while the settled states before and after were clean.
- Fixed: a policy (never write mid-change, [DC-44](#dc-44)) plus the sampler's threshold (`Sampler.PERSIST = 1.0`, `1ebb3ce`, `e6459d1`); memory `churn-breaks-stacks-and-flashes-overlap`, `real-world-display-scenarios-noise`.
- Observe: `dock-two-monitors` overlaps for 1.4 to 2.1 s while two monitors attach together, because rift waits for the churn to end. The threshold for that case is still an open decision for Eric.
- Coverage: chaos:transient-glitch and every scenario that runs the `Sampler`.
- Merge risk: reactor rewrite.

<a id="dc-57"></a>
**DC-57 · The host churn harness's invariants hold after every attach and every detach. Every display shows one of its own desktops, and no desktop is claimed by two displays. Exactly one display holds the active context. The display set returns to the baseline, and a display that never went away still shows the desktop it showed before. No window is lost, checked desktop by desktop, and windows that shared a desktop before still share one.**
- Fixed: `adff760` (`just churn`), and the grouping invariant on 2026-09-20; `docs/display-churn.md`; memory `display-churn-simulation-toolkit`.
- Coverage: manual (`just churn`, which is `scripts/display-churn.py`, run on the host with BetterDisplay; it moves the user's own windows); chaos `check_windows` covers the grouping invariant in the VM.
- Merge risk: display balancing.

<a id="dc-58"></a>
**DC-58 · A coherent snapshot releases the display-churn refresh quarantine on an edge, not on every snapshot. This came from upstream `05fbe10d` with the v0.5.10 sync.**
- Symptom (upstream's measurement): one screenshot overlay cost 320 inventory refreshes and 241 raises.
- Fixed: `a7b5469` (merge); 0.5.10-plus.1.
- Coverage: unit: the upstream tests that came with the change.
- Merge risk: display balancing, since upstream has reworked the churn quarantine since.

<a id="sp"></a>
### SP — Desktops, spaces and space ids

Desktop ids are transient. The fork keys layout state by workspace, guards the
remaps that carry a layout from a replaced desktop to its successor, and adds
the space commands that go through the scripting addition.

<a id="sp-01"></a>
**SP-01 · Layout trees are keyed by virtual workspace, not by native `SpaceId`, so a renumbered desktop keeps its tree with nothing to carry over.**
- Symptom: whenever carrying a tree over to a desktop's new id missed, the tree was stranded under a dead id, and "a stacked desktop came back tiled".
- Fixed: `936ec54` (`WorkspaceLayouts` re-keyed and `remap_space` deleted; layout files migrate from schema 2 to 3 on load); 0.5.5-plus.3; memory `spaceid-as-unstable-anchor`.
- Coverage: unit:persistence::a_schema_2_layout_file_migrates_its_workspace_keys; chaos:plain-replug (`check_mode`).
- Merge risk: PR 688, 79c1b7b. A full DesktopId refactor would re-key exactly the persisted maps.

<a id="sp-02"></a>
**SP-02 · A desktop migration moves the windows macOS has already put on the fresh desktop into the migrated workspace, at the same position. The window store's index merges rather than overwriting the destination.**
- Symptom: restores reported `matched=0/unmatched=3`. The windows were on no desktop at all and were discarded from the layout.
- Fixed: `936ec54`; 0.5.5-plus.3.
- Coverage: unit:virtual_workspace::remap_space_rehomes_windows_of_deleted_target_workspaces.
- Merge risk: display balancing.

<a id="sp-03"></a>
**SP-03 · A desktop macOS replaces during sleep, with every display still attached, keeps its layout. The remap runs even though the topology did not change, provided the snapshot lists the display's own desktops.**
- Symptom: after an overnight sleep, space 155 (stack) came back as 257 (bsp), and the old workspace was left orphaned in `layout.ron`.
- Cause: `allow_space_remap` required `should_force_refresh_layout`, which needs a topology change.
- Fixed: `27131d1`; 0.5.5-plus.3; memory `wake-space-renumber-loses-layout`.
- Observe: key a flight-recorder timeline on `SpaceStateChanged.display_space_ids`. In the `Out` lines, stacked windows all get one identical frame.
- Coverage: unit:spaces::desktop_replaced_during_sleep_is_remapped_without_a_topology_change, ::a_snapshot_that_does_not_list_the_display_cannot_claim_a_replacement. No harness sleeps the machine.
- Merge risk: display balancing.

<a id="sp-04"></a>
**SP-04 · A remap happens only when the old desktop is actually gone. A desktop that was merely switched away from, that some display still lists, that moved to the other display, or that the other display is showing is not a replacement.**
- Symptom: a display that came back on another of its desktops had its layout remapped onto the one it was showing. The original desktop was left with no tree, and every later restore failed with a workspace-count mismatch.
- Fixed: `07607af`, `9053fdd`; the guards are pinned by `8d38bf8`; 0.5.3-plus.1; memory `replug-remap-blocked-by-guards`.
- Observe: read `space_remaps` in the first two-screen `SpaceStateChanged`, not the gate flags. `topology_changed` and `allow_space_remap` can both be true while `space_remaps` is `[]`.
- Coverage: unit:spaces::switching_to_another_listed_desktop_is_not_a_replacement, ::a_desktop_that_moved_to_the_other_display_is_not_a_replacement, ::a_desktop_the_other_display_is_now_showing_is_not_a_replacement, unit:display_archive::homing_does_not_remap_a_space_another_display_still_lists.
- Merge risk: display balancing.

<a id="sp-05"></a>
**SP-05 · A snapshot that cannot be trusted leaves the history of whether a desktop was switched away from or replaced untouched; the next coherent snapshot decides.**
- Fixed: `b1aa66b`; 0.5.5-plus.5.
- Coverage: unit:spaces::an_untrusted_snapshot_does_not_cost_the_remap_that_follows_it.
- Merge risk: display balancing.

<a id="sp-06"></a>
**SP-06 · Deleting a desktop with `space destroy` or its keybind does not carry the deleted desktop's layout onto the desktop the display lands on.**
- Symptom: after a delete, the tiles on the desktop landed on swapped.
- Cause: from a snapshot, a destroy looks exactly like macOS replacing a desktop.
- Fixed: `7d596ec` first. The battery disproved that guard (5 of 17 against 10), and `8ad0377` replaced it: rift records the desktop it destroyed itself and skips any remap from it for ten seconds; 0.5.10-plus.1.
- Coverage: unit:reactor::a_desktop_destroyed_on_command_is_not_remapped_onto_the_one_landed_on; manual (`scripts/destroy-landing-test.py`). A delete from Mission Control is not covered.
- Merge risk: display balancing.

<a id="sp-07"></a>
**SP-07 · `space switch-to N` counts every display's desktops in `CGSCopyManagedDisplaySpaces` order, which is Mission Control order. The index is global, not per display.**
- Symptom when misused: indexing per display switched the wrong display, and harness fixtures sent windows to the wrong desktop.
- Fixed: `3646b88` (global Mission Control numbering); memory `space-switch-to-is-global-index`; harness `08b0a8c`, `defcee9`.
- Observe: take the index from `query displays` `space_ids`, never from active-then-inactive order.
- Coverage: chaos (every scenario's `show_desktop` checks that the switch took); unit:space_switch::steps_between_spaces_on_one_display.
- Merge risk: reactor rewrite.

<a id="sp-08"></a>
**SP-08 · `space create` and `space destroy` act on the desktop shown on the display under the pointer (`space_target = "pointer"`, the default), falling back to the focused desktop. `"focus"` keeps the old behaviour.**
- Symptom: a destroy aimed at the empty desktop in front of the user took the desktop they had been working in instead, windows and all.
- Fixed: `d5e5a85`; 0.5.5-plus.3.
- Coverage: unit:reactor::space_create_anchors_on_the_pointed_at_desktop, ::space_destroy_follows_the_pointer_onto_the_other_display, ::space_target_focus_ignores_the_pointer; chaos (scenarios move the pointer before `space create`, as `97c1b01` notes).
- Merge risk: reactor rewrite.

<a id="sp-09"></a>
**SP-09 · `create_space` puts the new desktop right after the active one and focuses it.**
- Fixed: `194d5bb` (a scripting-addition space move after the create); 0.5.3-plus.1.
- Coverage: none (checked by hand on macOS 26.6.2).
- Merge risk: reactor rewrite.

<a id="sp-10"></a>
**SP-10 · Moving a window to a desktop by its 1-based index (`space move-window N [--follow]`), and creating or destroying desktops, go through the scripting addition. They report failure when the addition is absent or the index is out of range.**
- Fixed: `3b98545`, `885c415`; 0.5.3-plus.1.
- Coverage: unit:reactor::space_commands_report_that_they_need_the_scripting_addition, ::moving_a_window_to_a_space_that_does_not_exist_reports_it; manual (`scripts/window-move-tests.py`).
- Merge risk: reactor rewrite.

<a id="sp-11"></a>
**SP-11 · A deactivated desktop (`space toggle-activated`, Alt+Z) is handed back to macOS. Deactivation follows the desktop across space-id churn, a layout command on such a desktop fails with a message naming the way back, and activation changes are logged at INFO.**
- Symptom: "Claude and Premiere won't tile" turned out to be desktop 360 deactivated: `active_space_ids` was `[]` while `space` named the desktop, and every command still printed success.
- Fixed: `b318ba9`; 0.5.5-plus.4; memory `disabled-space-looks-like-app-wont-tile`.
- Observe: `active_space_ids` in `rift query displays`. On such a desktop `query layout` lists windows under `tiled_windows` with `layout_position: null` and an empty `container_tree`.
- Coverage: unit:space_activation (15 upstream tests, including ::transfer_space_activation_on_space_id_churn_default_enable), unit:reactor::it_ignores_windows_on_disabled_spaces.
- Merge risk: display balancing.

<a id="sp-12"></a>
**SP-12 · The synthetic Dock swipe switches desktops on macOS 26. It posts three phases at the session tap, each with a plain gesture companion event, with field 135 holding the raw bits of `FLT_TRUE_MIN` and a terminal velocity of 400. The macOS 27 path posts the DockControl event shape instead.**
- Symptom: on 26.6.2, `switch_space` posted its gesture and the desktop did not change.
- Fixed: `c008ee6` (modelled on joshuarli/iss); 0.5.3-plus.1.
- Coverage: unit:space_switch::fixed_point_keeps_non_zero_epsilon, ::hid_layout_sizes_match_expected; manual. The VM can post the integer fields but has no trackpad.
- Merge risk: input.rs.

<a id="sp-13"></a>
**SP-13 · `switch_to_space` switches to a desktop by number instantly, either by an SA teleport or by stepped swipes, and reports separately whether it switched, found the desktop already showing, or did nothing.**
- Fixed: `cd148f3`, `55845a2`; 0.5.3-plus.1, 0.5.5-plus.2.
- Coverage: unit:mouse_follows_focus::switching_to_a_space_the_other_display_already_shows_arrives_on_it; chaos (`show_desktop`).
- Merge risk: reactor rewrite.

<a id="sp-14"></a>
**SP-14 · `workspace destroy` moves the workspace's windows to its neighbour first, never destroys a desktop's last workspace, and clears the destroyed workspace from the (last, active) pair.**
- Fixed: `e846807`; 0.5.3-plus.1.
- Coverage: none.
- Merge risk: display balancing (upstream's global workspaces).

<a id="sp-15"></a>
**SP-15 · When a snapshot arrives mid-churn with no desktop on the incoming screens, resolving the command desktop and the menu-bar desktop falls back to the previous screens. Tests and release builds run the same code for this.**
- Symptom: "no active desktop" mid-churn, in release builds only.
- Fixed: `f82e80c`; 0.5.5-plus.3.
- Coverage: unit:reactor::menu_bar_space_falls_back_when_preferred_space_is_not_visible, unit:spaces::active_display_space_falls_back_to_active_space_then_screen_order (both upstream tests).
- Merge risk: reactor rewrite.

<a id="sp-16"></a>
**SP-16 · A sample whose desktops cannot be paired never stops rift for good. Desktops the last accepted sample already showed are no part of the ambiguity, and a sample still ambiguous and unchanged after one retry burst is accepted with nothing paired.**
- Symptom: every layout command answered "rift is waiting for macOS to finish changing the displays" until a restart, with `Display snapshot still unavailable` in the log every two seconds.
- Cause: a display's desktop history is not updated while another display holds a desktop it lists. One of them was closed, two were made, and the stale history read that as two replacing one.
- Observe: `screen_refresh ["not ready", ...]` in the flight recorder with a desktop shown on every display.
- Coverage: unit:spaces::desktops_made_after_one_is_closed_are_not_read_as_replacing_it, ::an_ambiguous_replacement_that_lasts_is_accepted_unpaired.
- Merge risk: display balancing.

<a id="pe"></a>
### PE — Persistence, `layout.ron` and restart restore

<a id="pe-01"></a>
**PE-01 · The layout survives a restart of rift. It is saved on SIGTERM and every `autosave_secs` (60), and read back at startup when `layout_restore.on_start` is set and the file is younger than `max_age_secs` (120). `rift --restore` ignores the age. A restored tiled or floating verdict has the standing of a manual toggle.**
- Symptom before the fix: every crash, restart or rebuild fell back to the app rules, which under a float-by-default config meant everything floating.
- Fixed: `2c3ed7f`; 0.5.3-plus.1. The developer's config sets `on_start = true`.
- Observe: the mtime of `~/.rift/layout.ron` advances every minute, and err.log shows `Loaded persisted layout … native_spaces=N`.
- Coverage: unit:persistence::restore_gives_the_saved_tiled_state_the_standing_of_a_manual_choice, ::save_and_load_arms_fingerprint_reconciliation (upstream test). No end-to-end test restarts rift: the VM reset deletes `layout.ron` before every scenario.
- Merge risk: 79c1b7b.

<a id="pe-02"></a>
**PE-02 · A save never fails because some desktop has never been shown: the file prunes such desktops, as the in-memory snapshot already did.**
- Symptom: every heartbeat save, the save on SIGTERM and `save layout` all failed with "workspace … has no layout state", so the restore never fired.
- Fixed: `a443eee`; 0.5.3-plus.1.
- Coverage: unit:persistence::save_prunes_desktops_never_shown_and_the_file_loads.
- Merge risk: 79c1b7b.

<a id="pe-03"></a>
**PE-03 · A desktop migration drops the layout state of the workspaces it deletes, so `validate_persisted`, which is all-or-nothing, keeps passing.**
- Symptom: one unplug led to 752 consecutive autosave failures over 13 hours with `layout.ron` frozen, and the next start refused the stale file and came up with no layout at all.
- Fixed: `60c69ba`; 0.5.5-plus.3; memory `autosave-dies-on-one-orphan-workspace`.
- Observe: WARN `Could not autosave the layout … references missing workspace VirtualWorkspaceId(5v1)`. Check for it, and the file's mtime, before any `just dev`.
- Coverage: unit:persistence::remap_space_drops_the_layout_state_of_the_workspaces_it_deletes.
- Merge risk: 79c1b7b.

<a id="pe-04"></a>
**PE-04 · Saves leave out workspaces detached by a forgotten desktop, while the live engine keeps them. The same applies to `loadable_snapshot`, which backs the departure record and the pre-churn snapshot.**
- Symptom: after rift destroyed its first stand-in desktop, every save failed with `workspace … for native space N is not indexed` until rift restarted. The pre-churn snapshot's failure was logged only at debug.
- Fixed: `d7e9618` (`prune_detached_workspaces`); 0.5.10-plus.1.
- Observe: `grep 'Could not autosave' /tmp/rift.err` in the guest.
- Coverage: unit:persistence::a_forgotten_desktop_does_not_stop_the_layout_being_saved.
- Merge risk: 79c1b7b.

<a id="pe-05"></a>
**PE-05 · A snapshot older than `max_age_secs` still restores the desktops, their workspaces and their layout modes, empty. Only the windows age out.**
- Symptom: a stacked desktop came back as bsp after a reboot, or after any gap of 20 minutes.
- Fixed: `11cc4f1`; 0.5.5-plus.3.
- Coverage: unit:persistence::startup_restore_past_the_window_keeps_the_layout_and_lets_the_windows_go.
- Merge risk: 79c1b7b.

<a id="pe-06"></a>
**PE-06 · When none of a restore's saved windows match, the live windows are re-projected in the order they were in before the trees were replaced, not in `WindowId` (pid, AX index) order.**
- Symptom: two tiles swapped places after a replug.
- Fixed: `c00680c`; 0.5.5-plus.3.
- Coverage: unit:persistence::a_restore_that_matches_nothing_keeps_the_order_the_windows_were_in.
- Merge risk: 79c1b7b.

<a id="pe-07"></a>
**PE-07 · A saved window that its app no longer reports is let go once that app's discovery completes, so a restored stack holds only live windows.**
- Symptom: after a restart, stepping through a stack took two presses, because Spotify's hidden window had been restored into the stack.
- Fixed: `265b74a`; 0.5.10-plus.5. `layout.ron` persists ghosts, so a restart that clears a ghost proves nothing about the ghost rule.
- Coverage: unit:reactor::a_saved_window_its_app_no_longer_reports_leaves_the_restored_stack, unit:persistence::completed_app_discovery_discards_unmatched_startup_ghosts (upstream test).
- Merge risk: 79c1b7b.

<a id="pe-08"></a>
**PE-08 · The schema 2 to 3 migration rewrites only the keys of `workspace_layouts`. The `floating_positions` keys start with the same two elements and are left alone, so remembered float positions survive.**
- Fixed: `936ec54`; 0.5.5-plus.3.
- Coverage: unit:persistence::a_schema_2_layout_file_migrates_its_workspace_keys.
- Merge risk: 79c1b7b. Any schema bump there will collide with this one.

<a id="le"></a>
### LE — Layout engine

<a id="le-01"></a>
**LE-01 · A window has exactly one leaf. Inserting, replacing or removing a window retires every leaf holding it, indexed or not, and re-adding a window moves its leaf.**
- Symptom: a live tree held five leaves for two windows, so a newly tiled window got a fifth of the screen. A ghost leaf in another display's tree made macOS hand the window back and forth dozens of times a second.
- Fixed: `0f3dfbe`, `063df32`, `3646b88` (a removal scrubs every tree); 0.5.3-plus.1.
- Coverage: unit:bsp::inserting_a_window_retires_a_leaf_the_index_lost, ::removing_a_window_retires_a_leaf_the_index_lost, ::replacing_onto_a_window_with_a_leaf_keeps_one_leaf, ::re_adding_a_window_moves_it_instead_of_duplicating_its_leaf, unit:removal_scrubs_every_tree::a_window_reassigned_before_removal_leaves_its_old_tree; trace (replay invariant 3, one tree per window, over every fixture).
- Merge risk: PR 688.

<a id="le-02"></a>
**LE-02 · Copying a layout for a new screen size keeps its splits and moves the windows into the copy, so each window has one leaf across all the trees a workspace keeps per screen size.**
- Symptom: stacked windows came back side by side at a new size, for example when the Dock moved with a monitor or a main display took the menu bar. A deep copy that left two leaves per window reordered desktops (`resolution-churn`, `become-main`).
- Fixed: `d6a3442`, `e70fd76`; 0.5.10-plus.1; memory `bsp-one-leaf-per-window`. An engine-level order test did not catch the two-leaf bug; the invariant has to be tested in `bsp.rs`.
- Coverage: unit:bsp::a_copied_layout_leaves_each_window_one_leaf_in_the_copy, unit:engine::a_new_screen_size_copies_the_split_as_it_is; chaos:resolution-churn, become-main.
- Merge risk: PR 688.

<a id="le-03"></a>
**LE-03 · Returning to a screen size reuses the tree stored for that size only if it has the same shape as the current one: the same windows in the same places, under the same kinds of container, nested the same way. Otherwise the current arrangement is carried over. Each size keeps its own ratios.**
- Symptom: a replug reordered a desktop or turned a split round, and the unplug put it back. This was the "slot reorder" the matrix reported three times.
- Fixed: `3253cf6`; 0.5.10-plus.1; memory `churn-rebuilds-tree-in-insertion-order` (the note's first theory was wrong, and its fix never fired).
- Observe: the trace line added by `8ae8487` says which tree a size change lands on. `dtool setmode W H` changes the size deterministically in the guest.
- Coverage: unit:engine::going_back_to_a_screen_size_keeps_what_was_done_at_the_other_one, ::a_screen_size_keeps_its_own_ratios_when_the_arrangement_is_the_same, ::display_size_round_trip_restores_its_saved_layout (upstream test); manual (`scripts/per-size-order-test.py`, `scripts/slot-order-test.py`).
- Merge risk: PR 688.

<a id="le-04"></a>
**LE-04 · Switching a workspace's layout mode and back restores the tree that was left, taking out windows that closed meanwhile and adding ones that opened. A window untiled meanwhile is not re-tiled by the toggle.**
- Symptom: bsp to stack to bsp rebuilt the tree from the stack, with the top window first and the rest in arbitrary order, losing every split and ratio. Each bsp/stack toggle also brought untiled ghosts back.
- Fixed: `164aef9`, and `a8d5a9c` (the stack-hidden windows come from the old tree's `all_windows_in_layout`, not from the workspace's assignments); 0.5.10-plus.8, 0.5.10-plus.9.
- Coverage: unit:engine::toggling_bsp_to_stack_and_back_restores_the_tree, ::a_restored_tree_follows_windows_that_came_and_went_meanwhile, ::a_toggle_does_not_retile_a_window_taken_out_of_the_tree, unit:hidden_but_tiled::a_layout_toggle_does_not_bring_a_ghost_back.
- Merge risk: PR 688.

<a id="le-05"></a>
**LE-05 · A window's minimum size is learnt only when a second write, under a later transaction, is also refused; a compliant reply clears the candidate. Nothing is learnt within 5 s of a display change (`REFUSAL_AFTER_CHURN`) or while a drag's echoes are still arriving, and a refused size wider than the display is never a minimum.**
- Symptom: a TextEdit's old 1306 px height became its minimum, so its neighbours were laid out 80 px tall. ChatGPT's tile was pinned back at its pre-drag width right after a resize.
- Fixed: `ebe73fa`, `31d138c`, `0d65e87`, `9ca4bb5`, `3646b88`; 0.5.10-plus.1; memory `refusal-needs-two-writes`.
- Observe: Act `refusal`, `refusal_pending`, `refusal_stale` and `refusal_untracked` (added in `e64f5c3`); `min_size` in `query windows`.
- Coverage: unit:reactor::a_refusal_reported_twice_under_one_transaction_is_learnt, ::an_app_catching_up_on_a_resize_is_not_given_a_minimum, ::a_refusal_to_a_real_arrange_is_learnt, ::a_size_answered_while_the_window_server_moves_windows_is_not_learnt, ::a_slow_apps_report_delivered_after_the_release_is_not_a_refusal.
- Merge risk: PR 688, reactor rewrite.

<a id="le-06"></a>
**LE-06 · A window that refuses a size is laid out at the size it insists on, and its neighbour gives way rather than being covered.**
- Symptom: Finder, which has an unpublished minimum, covered its neighbour.
- Fixed: `a6c1d10`; 0.5.3-plus.1.
- Coverage: unit:reactor::a_window_that_refuses_its_size_is_given_at_least_that_size.
- Merge risk: PR 688.

<a id="le-07"></a>
**LE-07 · Size limits are corrected by observation. A window seen smaller than its declared minimum lowers that minimum, and a window seen to change size is no longer treated as fixed-size whatever `is_resizable` said. When a drag starts, the minimums rift inferred, for the grabbed window and its neighbours, are let go; the minimum the app declares is kept.**
- Symptom: a stale declared minimum pinned a window for the rest of its life. An Electron window that answered `is_resizable = false` while it was still being built stayed fixed-size for good. ChatGPT "would barely resize" because a minimum inferred for Zen, beside it, held the boundary.
- Fixed: `572faa2`, `e754a99`, `9ca4bb5`, `162c778`. Letting a drag go below the declared minimum was tried and reverted twice (`826a0c1`, `04d4ad3`), because it made windows overlap; 0.5.10-plus.1.
- Coverage: unit:engine::a_window_seen_below_its_declared_minimum_lowers_it, ::a_window_that_has_resized_is_not_the_fixed_size_window_it_was_observed_as, ::a_learnt_minimum_can_be_let_go_of_but_the_apps_own_cannot, ::a_neighbours_inferred_minimum_is_what_limits_the_window_you_grabbed; manual (`scripts/resize-limit-test.py`).
- Merge risk: PR 688.

<a id="le-08"></a>
**LE-08 · A resize stays on the books until its window reaches the frame asked for. A write left unanswered for a second is sent again rather than skipped as "already requested".**
- Symptom: Safari stayed 574 wide in a 460 slot, across the edge of its display, which looks just like a window left over the seam.
- Cause: the window server confirming that a window was still on its own desktop, which every visibility refresh does, cleared the pending target.
- Fixed: `ea7f2f6`, `a3bc59c`; 0.5.10-plus.1.
- Coverage: unit:reactor::confirming_a_windows_own_desktop_keeps_a_resize_in_flight, ::an_unanswered_write_is_sent_again, ::matching_rift_frame_clears_pending_target (upstream test).
- Merge risk: reactor rewrite.

<a id="le-09"></a>
**LE-09 · A frame write that a newer write for the same window has superseded is dropped unapplied, both on the way into the pending map and on the way out.**
- Symptom: after a Mission Control drag between displays, the two displays traded a window dozens of times a second.
- Fixed: `d45b852`; 0.5.3-plus.1.
- Coverage: trace (replay invariant 4, no bouncing between displays, over xdrag3 and the churn traces).
- Merge risk: reactor rewrite.

<a id="le-10"></a>
**LE-10 · A pending frame write younger than 1.5 s is believed over a space report that contradicts it, except for rift's own SA moves and display homing, so a slow app cannot start a chase between displays.**
- Fixed: `3646b88`; 0.5.3-plus.1.
- Coverage: unit:reactor::recent_cross_display_move_ignores_conflicting_geometry_space_change, ::central_space_resolution_prefers_recent_move_target_over_stale_server_space (upstream tests on neighbouring paths); trace:xdrag3.
- Merge risk: reactor rewrite.

<a id="le-11"></a>
**LE-11 · `layout balance` weights each split by the windows on each side of it, so a row of three gets thirds, as yabai's equalize does.**
- Symptom: the first version gave a row of three 50/25/25. Before that, bsp's `rebalance` was an empty function.
- Fixed: `f898cc6`, `a6c1d10`; 0.5.3-plus.1.
- Coverage: unit:bsp::balance_gives_a_row_of_three_equal_thirds, ::balance_shares_each_split_by_the_windows_on_each_side. Harness resets use it to clear a saved `ratio:0.95`.
- Merge risk: PR 688.

<a id="le-12"></a>
**LE-12 · `rotate` (90, 180 or 270) and `mirror` (x or y) turn the whole tree in bsp and traditional, with ratios travelling with the children they describe. They do nothing in stack, master_stack and scrolling.**
- Fixed: `e846807`; 0.5.3-plus.1.
- Coverage: unit:bsp::rotate_90_turns_the_split_and_reverses_it, ::rotate_180_reverses_without_turning, ::opposite_quarter_turns_restore_the_original_tree, ::mirror_reverses_only_the_matching_axis. The traditional layout has none.
- Merge risk: PR 688.

<a id="le-13"></a>
**LE-13 · `next_window` and `prev_window` step through every member of the selected stack, hidden ones included, and do nothing outside a stack.**
- Symptom: after the v0.5.10 merge re-applied upstream's cycle list, which holds only the visible windows, alt-n and alt-p did nothing in a stack. Earlier still, they walked every window in bsp.
- Fixed: `f898cc6`, `fc2e684`, `1e35ac4`, `194d5bb`, and `3253cf6` after the merge; 0.5.10-plus.1.
- Coverage: unit:engine::next_previous_cycle_the_hidden_members_of_a_stack, ::floating_next_previous_cycle_members_without_moving_them (upstream test).
- Merge risk: PR 688. This regressed at the last merge with every test green.

<a id="le-14"></a>
**LE-14 · `workspace toggle-layout <modes…>` cycles the active workspace through the listed modes (with two modes it is a toggle), landing on the first when the current mode is not in the list.**
- Fixed: `75b0080`; 0.5.3-plus.1. The developer's config binds it.
- Coverage: unit:engine::toggling_bsp_to_stack_and_back_restores_the_tree.
- Merge risk: PR 688.

<a id="le-15"></a>
**LE-15 · In the `floating` layout mode an app rule with `floating = true` does nothing. It does not take the window out of the tree that holds its frame and its stack.**
- Symptom: under `workspace set-layout floating`, such a rule dissolved a stack and dropped the window's frame.
- Fixed: `3df5fa5`; 0.5.10-plus.1. Upstream's own test for this had been retargeted by mistake, and its assertions were restored.
- Coverage: unit:engine::floating_rule_reapplication_preserves_joined_membership_and_frames (upstream test).
- Merge risk: PR 688.

<a id="le-16"></a>
**LE-16 · rift arranges a desktop when it is shown. It also arranges, once each, a desktop just handed over by a departed display and a desktop that gained a window while hidden. A hidden desktop otherwise keeps the frames last applied to it.**
- Symptom when misread: "windows stranded at x=2600" or "piled on each other" on a hidden desktop. Showing the desktop lays them out within seconds.
- Fixed: by design; the exceptions are `4080961` and `02e7e65`; memory `hidden-desktops-are-not-arranged`.
- Coverage: chaos (`check_frames` and `check_frames_within_display` judge shown desktops only); unit as for [DC-27](#dc-27) and [DC-28](#dc-28).
- Merge risk: PR 688. A rework that arranges every desktop would change what every frame check expects.

<a id="le-17"></a>
**LE-17 · Split orientation is never re-derived from display geometry: a portrait display does not flip a desktop's splits.**
- Fixed: an invariant of the VM battery since `664f4c2`.
- Coverage: chaos:orientation-portrait (`check_orientation`).
- Merge risk: PR 688.

<a id="le-18"></a>
**LE-18 · Tiles keep clear of docks drawn by apps listed in `settings.layout.external_docks` (DockDoor Pro by default). The dock is found against its screen edge, its bar is measured through Accessibility as the element that runs furthest along the edge, and the space is given back while the dock hides. A new measurement has to hold for 700 ms before tiles move, and the window list is polled every 2 s.**
- Symptom: tiles ran underneath DockDoor Pro, because macOS's `visibleFrame` makes room only for Apple's Dock and the menu bar.
- Fixed: `164aef9`; 0.5.10-plus.8; `docs/external-docks.md`; memory `dockdoor-pro-third-party-dock`, which records the live reading of Left / 46 pt with tiles at x=51.
- Coverage: unit:external_dock (12 tests, e.g. ::measures_the_bar_not_the_window, ::a_hover_label_does_not_widen_the_bar, ::full_screen_overlays_and_floating_panels_are_not_docks). How a hidden dock is handled has never been checked live, and the developer's config now sets `external_docks = []`.
- Merge risk: low (`src/sys/external_dock.rs`, `src/actor/external_dock.rs`), but it hooks `constrain_display_bounds` in `screen.rs`.

<a id="le-19"></a>
**LE-19 · A Dock on the left or right reserves its width on the correct side. `CoreDockGetOrientationAndPinning` reports top 1, bottom 2, left 3, right 4.**
- Symptom: a left Dock took the right-hand branch, so tiles began underneath the Dock and stopped short of the far edge.
- Fixed: `e846807`; 0.5.3-plus.1.
- Coverage: none.
- Merge risk: low (`screen.rs`).

<a id="wl"></a>
### WL — Window lifecycle, identity and admission

The developer's config floats every window by default, through a catch-all
`ax_role = "AXWindow"` rule, so Alt+Shift+T is the only thing that ever tiles a
window. A window rift has lost track of therefore shows up as "this app won't
tile", not as an error.

<a id="wl-01"></a>
**WL-01 · A window is admitted only if it is not minimized; has AX role `AXWindow` and subrole `AXStandardWindow`; is a root window (no window-server parent); and is on layer 0, not sticky, at the normal window level. An app rule's `manage` overrides this heuristic. No path, a drag's end included, can add a window that is not admitted to a tree.**
- Symptom: Lightroom's panels were tiled on mouse-up, and every arrange after that shoved them around.
- Fixed: `15a4651` (refused where layout events are applied); the heuristic is `refresh_heuristic` in `src/actor/reactor/utils.rs`.
- Coverage: unit:admission::a_drag_of_an_unmanageable_window_does_not_add_it_to_the_layout, unit:reactor::it_ignores_windows_on_nonzero_layers, ::unmanageable_window_crossing_spaces_is_not_reinserted_into_layout (both upstream tests).
- Merge risk: PR 702.

<a id="wl-02"></a>
**WL-02 · A rejected window is judged again, against a freshly queried window-server layer, when it comes to the front or a focused-window command targets it.**
- Symptom: Preview's second document, which sat on a non-zero layer for the instant it opened, stayed unmanaged for good.
- Fixed: `3646b88`; 0.5.3-plus.1.
- Coverage: none found by name.
- Merge risk: PR 702.

<a id="wl-03"></a>
**WL-03 · An app rule with `manage = true` admits a window the heuristic rejects. Lightroom Classic's document window reports `AXWindow` / `AXDialog` and is a root window, and keying the rule on that subrole keeps out its panels, which report `AXUnknown`. A rule's `manage` is applied when a window is discovered, and re-admission runs only the heuristic, so a window already rejected stays rejected after a config reload: a new `manage = true` rule needs a rift restart.**
- Symptom: Lightroom Classic could not be tiled at all. Its window was not even listed in `query windows`, so Alt+Shift+T had nothing to act on.
- Fixed: a config rule (2026-09-19); `manage` itself came in 0.5.3-plus.1; memory `lrc-main-window-is-axdialog`.
- Observe: `rift execute trace dump`, then grep the `WindowInfo` blobs for the app's pid to read `ax_role`, `ax_subrole` and `is_root`.
- Coverage: none. `readmit_rejected_window` never consults the rules.
- Merge risk: PR 702.

<a id="wl-04"></a>
**WL-04 · An admitted window keeps its place while reports still describe it as a root `AXWindow`, even when its subrole flips to `AXDialog` because a JetBrains modal is up. A promotion still counts, and a window whose shape really changed is still retired.**
- Symptom: opening Push Commits (Cmd+Shift+K) knocked the IDE's window out of its tree for up to five seconds.
- Fixed: `c67b9fd`; 0.5.5-plus.3.
- Coverage: unit:admission::a_modal_does_not_retire_the_window_it_covers.
- Merge risk: PR 702.

<a id="wl-05"></a>
**WL-05 · A manual float or tile choice outranks a matching app rule when the rules run again at a space activation, and a rule that floats a window takes it out of the tree.**
- Symptom: a catch-all `floating = true` rule re-floated every window on every space activation, and each time the user tiled one again another leaf was added for it.
- Fixed: `0f3dfbe`; 0.5.3-plus.1.
- Coverage: unit:float_frames_are_never_invented::a_users_tile_choice_survives_removal_from_a_workspace.
- Merge risk: PR 702.

<a id="wl-06"></a>
**WL-06 · A rule with `only_first_window = true` applies only while its app has no tiled window anywhere. The check is app-wide, leaves out the window being placed, and does not count toward the rule's specificity.**
- Symptom: Outlook's drafts and a browser's Library and Page Info windows split the desktop the moment they opened.
- Fixed: `1f4b4a5`; 0.5.5-plus.3. The developer's config uses it on five apps.
- Coverage: unit:engine::only_first_window_tiles_one_window_and_floats_the_rest.
- Merge risk: PR 702.

<a id="wl-07"></a>
**WL-07 · A window closed in an app that keeps running, which the window server orders out but goes on listing, leaves the layout at once. An ordered-out window is checked against its own AX element, which becomes invalid only when the window is really gone.**
- Symptom: the neighbour filled the gap only when something unrelated next swept the space.
- Fixed: `0fc4e01`, after `2610e6f` reverted a fix built on a wrong premise; 0.5.3-plus.1.
- Coverage: none specific. Upstream's `ax_destruction_*` tests cover neighbouring paths.
- Merge risk: reactor rewrite.

<a id="wl-08"></a>
**WL-08 · A window its app reports destroyed (`AxDestroyedNotification`) that the window server no longer draws is closed at once, even though the server keeps its id for up to a minute. The mark is cleared if an inventory lists the window again, and is not acted on while a display change or wake is settling.**
- Symptom: closing a Preview window left its empty tile beside the neighbour for about a minute.
- Fixed: `a677aaf` (`ax_destroyed_windows`, `retire_ax_destroyed_window_if_hidden`); 0.5.10-plus.7; memory `preview-leaves-closed-window-behind`.
- Observe: `WindowInvalidated(…, AxDestroyedNotification)`, then `Visibility(false)` 235 ms later, then `WindowServerDestroyed` 57 s later. This sequence was recorded in `medentry-ghost-slow-restore.trace`, which is not in `tests/traces/`.
- Coverage: unit:closed_but_left_behind::a_destroyed_window_ordered_out_leaves_the_layout_at_once, ::a_window_destroyed_after_it_was_ordered_out_leaves_too, ::a_destroyed_element_on_a_window_still_drawn_is_kept.
- Merge risk: reactor rewrite, PR 702.

<a id="wl-09"></a>
**WL-09 · A native tab switch is recognised as one: a window of the same pid, on the same desktop, at the same frame, within a second of another leaving. The arriving tab takes the leaving tab's leaf or float and its floating choice, and neither tab gets a fullscreen slot. A tab rift has never seen is held in the tree across `WindowServerDestroyed` until discovery names it, and closing a tab hands its place to the next.**
- Symptom: under a float-everything rule, the tab switched to floated while its neighbour took the whole screen. Switching back put other hidden tabs back in the layout as ghost tiles, and frame writes to hidden tabs resized the whole tab group.
- Fixed: `9e09133` (`src/actor/reactor/native_tabs.rs`, with `hand_off_native_tab` and `place_native_tab` in the engine); 0.5.10-plus.6; memory `native-tabs-look-like-fullscreen`.
- Observe: Act `native_tab`. Before the fix: `fullscreen_slot … recorded` for a window whose same-pid sibling appears at the same frame in the same millisecond.
- Coverage: unit:native_tabs (7 tests, e.g. ::switching_tabs_back_and_forth_leaves_no_ghosts, ::closing_a_tab_hands_its_tile_to_the_next, ::a_window_coming_back_is_not_a_tab_switch). No VM scenario, though the guest has TextEdit and Finder tabs.
- Merge risk: native tabs, 0677b05.

<a id="wl-10"></a>
**WL-10 · No tiled window on a shown user desktop holds a slot while the window server is not drawing it, whatever route put it in the tree. The check runs at the top of every arrange (`untile_ghosts_before_arrange` in `LayoutManager::update_layout`), after every space change and after every app inventory. Such a window is untiled through the fullscreen-slot path, wherever it is listed (native fullscreen included), and returns to its place when shown again.**
- Symptom: empty tiles beside real windows for Spotify after ⌘W, Calendar's popovers, Preview after a close, Google Drive's hidden window, and DaVinci Resolve's hidden window on its fullscreen desktop. They appeared whenever a wake, a display change or a desktop switch announced the window again.
- Fixed: `164aef9` (at space changes and inventories), `397a150` (wherever the window is listed), `a8d5a9c` (at every arrange); 0.5.10-plus.8, 0.5.10-plus.9; memory `ghost-rule-lives-at-arrange`, `per-path-guards-keep-missing-routes`, `spotify-hidden-window-ghost-tile`.
- Observe: Act `hidden_tile_untiled`. A ghost shows in `query layout` as a tiled window whose CGWindowList entry is off screen, often with `layout_stale_cache` repeating for it.
- Coverage: unit:hidden_but_tiled (11 tests, e.g. ::a_ghost_loses_its_tile_at_the_next_arrange_whatever_put_it_there, ::a_ghost_listed_on_another_desktop_loses_its_tile_too, ::it_comes_back_to_its_place_when_shown_again). No VM scenario reproduces a ghost; Calendar's Info window was tried for 20 minutes.
- Merge risk: 0677b05 (the ghost rule must skip non-participating leaves), reactor rewrite.

<a id="wl-11"></a>
**WL-11 · An app rift has no actor for is adopted when it is globally activated, or when a layout command finds it frontmost. The log line for a missed app is written only after the startup sweep.**
- Symptom: Claude relaunched itself to update three seconds after a wake and stayed unmanaged for hours, with every command answering "the focused window is not managed".
- Cause: adoption was a single attempt. `wm_controller::new_app` gave up when there was no NSRunningApplication yet, and the app actor gave up on the first refused AX registration.
- Fixed: `3c2144c`, `89552b9`; Unreleased; memory `app-never-adopted-after-relaunch`.
- Observe: `rift query applications | grep <bundle>`. `sample <rift pid>` shows no thread for the app.
- Coverage: unit:unmanaged_focus::a_command_on_an_app_with_no_actor_asks_for_it_to_be_adopted, ::a_command_on_a_known_app_does_not_ask_for_adoption. No harness relaunches an app.
- Merge risk: reactor rewrite.

<a id="wl-12"></a>
**WL-12 · When a busy app fails to list its windows (`kAXErrorCannotComplete`), the request is queued again for the sweep after the churn settles, so its windows stay matched to their saved trees.**
- Symptom: one replug lost seven windows across two desktops from the layout (`matched=0/unmatched=3`).
- Fixed: `de9666a`; 0.5.5-plus.3.
- Coverage: unit:reactor::a_failed_window_inventory_is_queued_again.
- Merge risk: reactor rewrite.

<a id="wl-13"></a>
**WL-13 · A window in neither the tree nor the floating set (limbo) is reported as such, with `is_tiled: false` and `is_floating: false`. A command aimed at it fails with a message naming the window in front and the engine's idea of focus, instead of printing success.**
- Symptom: `WARN WindowFocused ignored: wid=… not in active layout for space …`, after which the float and tile keys did nothing to the window. One log had 123 of these for Lightroom and 49 for Zen.
- Fixed: `3c938e7` (`is_tiled`), `b318ba9` (command errors); 0.5.10-plus.1, 0.5.5-plus.4; memory `window-limbo-neither-floating-nor-tiled`.
- Observe: `grep -o 'WindowFocused ignored: wid=WindowId { pid: [0-9]*' err.log | sort | uniq -c`.
- Coverage: unit:unmanaged_focus::toggle_floating_with_an_unmanaged_window_in_front_does_nothing, ::toggle_floating_acts_on_the_admitted_window_in_front_not_the_engines_stale_focus; chaos (`check_no_limbo` in every `check_full`).
- Merge risk: reactor rewrite.

<a id="wl-14"></a>
**WL-14 · A late AX destroy for a superseded element cannot tear down its replacement (`is_current_window_element`), and stale windows are removed for apps that never fire window-closed (`remove_stale_windows`).**
- Fixed: `130d6f7` and the fork's stale-window path. Upstream's `83f3b666`, which put the handler behind a feature flag that returns early, was declined at the v0.5.10 sync.
- Coverage: unit:reactor::stale_cleanup_*, ::repeated_ordered_out_ax_replacement_does_not_accumulate_layout_ghosts (upstream tests).
- Merge risk: reactor rewrite.

<a id="wl-15"></a>
**WL-15 · An app that relaunches (same bundle id, new process, within a minute of present time) gets each window it brings back with an old window's title sent to that window's desktop before it is tiled, keeping the user's float choice. Time asleep or locked does not count.**
- Symptom: Claude updated itself behind the lock screen; at the unlock its window sat on the desktop being shown and its own desktop was empty, read as "the desktops did not come back from sleep".
- Fixed: `relaunch.rs`, written on main against 0.5.10-plus.9 and ported to 0.8.6-plus.1 before it was ever committed. The port forwards `SystemWillSleep` and `SessionDidResignActive` from the spaces actor, which upstream's lifecycle keeps to itself, and the discovery path takes the desktop a window was sent to over the one it read before the move. Memory `app-relaunch-loses-window-desktop`.
- Coverage: unit:relaunch::tests::* (the clock and matching), unit:relaunch::reactor_tests::* (send home, filed on home, closed on the way out, other title, overlap, other display, sleep and lock edges), unit:spaces::sleep_and_lock_reach_the_reactor_with_their_ends. Not run live or in the VM: a real relaunch through the scripting addition is unverified on 0.8.6.
- Merge risk: reactor rewrite (the hooks sit in `retire_window`, `observe_created_window`, window discovery and the lifecycle arms).

<a id="fs"></a>
### FS — Fullscreen and minimize slots

Today `fullscreen_slots.rs` snapshots a window's place when it goes into native
fullscreen and reinserts it on the way back. The standing decision replaces
this with upstream's non-participating leaves (`0677b05`). Cmd+H hide has no
slot restore at all today. `chaos:fullscreen-roundtrip` and
`fullscreen-across-churn` use rift's own `window toggle-fullscreen`, which keeps
the window in its tree and never reaches `fullscreen_slots.rs`; only
`native-fullscreen-across-churn` and handson drive macOS's own fullscreen.

<a id="fs-01"></a>
**FS-01 · A window that goes into native fullscreen and comes back returns to its exact slot when nothing changed meanwhile, and otherwise goes beside its old neighbour, on the same side, with the same share.**
- Symptom: a browser tiled left of an editor came back on the right, or into the editor's stack.
- Cause: the slot was read from a workspace assignment that macOS clears first, and recorded too late. The exit handler then threw it away, and whichever path noticed first reinserted the window.
- Fixed: `86cb1a8`, `adcd1b7`, `d7bb28f`, `c27956c`; 0.5.3-plus.1.
- Observe: Act `fullscreen_slot` with its outcomes (`recorded`, `ordered in; restoring`, `restored`, `stale slot replaced`).
- Coverage: unit:fullscreen_slots::exit_puts_the_window_back_exactly_when_nothing_changed, ::exit_re_anchors_beside_the_old_neighbour_when_the_tree_changed, unit:reactor::fullscreen_exit_across_an_active_fullscreen_space_traditional, ::fullscreen_exit_across_an_active_fullscreen_space_bsp; chaos:native-fullscreen-across-churn; handson (native fullscreen and back, which checks desktop membership only).
- Merge risk: 0677b05.

<a id="fs-02"></a>
**FS-02 · The slot is recorded whichever of the two window-server announcements comes first: the departure from the window's own space or the arrival on the fullscreen space.**
- Fixed: `2c3ed7f`; 0.5.3-plus.1.
- Coverage: unit:reactor::fullscreen_exit_restores_the_slot_when_the_departure_is_seen_first.
- Merge risk: 0677b05.

<a id="fs-03"></a>
**FS-03 · A window in native fullscreen is not retired from the space it left unless the window server has forgotten its id, so it does not come back floating.**
- Symptom: Discord, after fullscreening a video, came back as a stranger for the app rules to place, which under a catch-all rule meant floating.
- Fixed: `2c3ed7f`; 0.5.3-plus.1.
- Coverage: unit:reactor::user_space_window_server_destroyed_keeps_window_the_window_server_still_knows, ::user_space_window_server_destroyed_removes_window_when_window_server_is_gone (upstream test).
- Merge risk: 0677b05, reactor rewrite.

<a id="fs-04"></a>
**FS-04 · When the window server orders the window back in last, after the display has already left the fullscreen space, the order-in itself puts a window with a slot waiting back in its place.**
- Symptom: Zen, out of a fullscreen YouTube video, floated over the layout until the next switch to that desktop.
- Fixed: `7a125e5`; 0.5.5-plus.3.
- Coverage: unit:reactor::fullscreen_exit_restores_the_slot_when_the_window_is_ordered_in_last.
- Merge risk: 0677b05.

<a id="fs-05"></a>
**FS-05 · An order-in during a desktop switch restores a slot only if the window server has the window on the slot's desktop. A slot left over from a move is dropped.**
- Symptom: two tiles swapped on every `switch_to_space` (sa+1, sa+2).
- Cause: the order-in arrives about 30 ms before `SpaceStateChanged`, so the desktop being left still counts as active.
- Fixed: `f6369dd`; 0.5.10-plus.1; memory `order-in-precedes-space-change`.
- Observe: a pair of `ordered in; restoring` and `restored without it; slot kept` repeating on every switch.
- Coverage: unit:reactor::ordering_in_a_window_on_another_desktop_leaves_its_tiles_alone.
- Merge risk: 0677b05, reactor rewrite.

<a id="fs-06"></a>
**FS-06 · While a display change is settling, a slot keeps the reading from before the shuffle instead of being walked onto another desktop by "stale slot replaced". A slot also follows its desktop to a new id.**
- Symptom: Vesktop's slot walked from desktop 5 to 204 to 3. A tile was built for it on desktop 1 beside a window it had never shared a desktop with, and the window itself stopped taking focus where it really was (`WindowFocused ignored`).
- Fixed: `0672133`, `cac979f`; 0.5.5-plus.3, 0.5.10-plus.1.
- Coverage: unit:fullscreen_slots::a_settling_display_change_does_not_move_a_slot_to_another_desktop, ::a_slot_follows_its_desktop_to_a_new_id; chaos:native-fullscreen-across-churn.
- Merge risk: 0677b05.

<a id="fs-07"></a>
**FS-07 · A slot survives a restore that could not place its window, and a window rift is sending home keeps its slot there.**
- Symptom: windows came back in the wrong order after a replug, and a window dropped on the wrong desktop came home at the end of the layout instead of its own slot.
- Fixed: `8859dac`, `7ca446b`; 0.5.10-plus.1.
- Coverage: unit:fullscreen_slots::a_restore_that_could_not_place_the_window_keeps_its_slot, ::a_window_being_sent_home_keeps_its_slot_there.
- Merge risk: 0677b05, display balancing.

<a id="fs-08"></a>
**FS-08 · A slot older than a layout command given since does not undo that command on the way back.**
- Fixed: `9afe8d1`; 0.5.10-plus.1.
- Coverage: unit:fullscreen_slots::a_slot_older_than_a_layout_command_does_not_undo_it.
- Merge risk: 0677b05.

<a id="fs-09"></a>
**FS-09 · A window macOS carries to another display in the middle of a change is sent back to its slot. This covers a main-display switch, an arriving display after its repair, and a window carried across as its slot is taken. A window the user moves after the change is not sent back.**
- Fixed: `a32014d`, `224c17b`, `0820714`; 0.5.10-plus.1.
- Coverage: unit:fullscreen_slots::a_window_macos_moved_across_displays_mid_change_is_sent_back_to_its_slot, ::a_window_carried_across_displays_is_sent_back_as_its_slot_is_taken, ::a_window_carried_onto_an_arriving_display_after_its_repair_is_sent_back, ::a_window_the_user_moved_after_a_display_change_is_not_sent_back; chaos:become-main.
- Merge risk: 0677b05, display balancing.

<a id="fs-10"></a>
**FS-10 · A window back from fullscreen is written into its tile even if rift's frame cache says it is already there. The mark is set where the fullscreen record is used up, and spent by the first arrange that writes the window.**
- Symptom: the tree said 61x1239, but the window stayed at 0x2550 for 20 seconds and through every arrange, covering a correct tiling.
- Fixed: `3c938e7`; 0.5.10-plus.1.
- Coverage: unit:reactor::a_window_back_from_fullscreen_is_written_even_if_the_cache_says_it_is_there.
- Merge risk: 0677b05, reactor rewrite.

<a id="fs-11"></a>
**FS-11 · rift's own fullscreen (`toggle-fullscreen`) stays on when another window is split in beside it, and the next toggle turns it off.**
- Fixed: `9afe8d1`; 0.5.10-plus.1.
- Coverage: unit:fullscreen_slots::a_window_joining_beside_a_fullscreen_one_leaves_it_fullscreen; chaos:fullscreen-roundtrip, fullscreen-across-churn.
- Merge risk: PR 688.

<a id="fs-12"></a>
**FS-12 · A lone window whose frame fills the tiling area is not making a fullscreen-within-gaps request. Only a window that shares its desktop is read that way.**
- Symptom: the fullscreen mark outlived a second window joining, so the first window went on covering the whole desktop on top of it.
- Fixed: `13d376b`; 0.5.10-plus.1.
- Coverage: unit:bsp::a_lone_window_filling_its_tile_is_not_made_fullscreen.
- Merge risk: PR 688.

<a id="fs-13"></a>
**FS-13 · When an app makes itself fullscreen by resizing its own window over the screen (not macOS fullscreen), only the transition across full screen is kept out of the layout: covering the screen now but not before, and the reverse. Any other resize of a screen-sized window is an ordinary resize.**
- Fixed: `7d49cb0`, `9605578`; 0.5.3-plus.1.
- Coverage: unit:reactor::only_transitions_across_full_screen_are_kept_out_of_the_layout, ::external_resize_requests_one_arrange_pass (upstream test).
- Merge risk: reactor rewrite.

<a id="fs-14"></a>
**FS-14 · A minimized float comes back floating, because minimizing it keeps the floating mark. A minimized tiled window comes back at the insertion point rather than its own slot, and Cmd+H has no slot restore at all: that is the gap `0677b05` is being adopted for.**
- Fixed: `164aef9`; 0.5.10-plus.8.
- Coverage: unit:reactor::a_minimized_float_comes_back_floating.
- Merge risk: 0677b05.

<a id="dr"></a>
### DR — Drag, drop, modifier resize and edge resize

<a id="dr-01"></a>
**DR-01 · Dropping a window in the middle half of a tiled target swaps the two. Dropping it in one of the four triangles running in from the target's edges inserts it on that side, splitting the target, wherever the layout can express a split (only bsp). Otherwise the drop swaps.**
- Fixed: `0e9edc4`, `a6c1d10`; 0.5.3-plus.1.
- Coverage: unit:drag_swap::edge_direction_divides_the_whole_target_into_four_triangles, ::drop_zones_follow_the_cursor_within_the_target, unit:reactor::drop_action_only_promises_a_split_the_layout_can_make, unit:bsp::inserting_beside_a_target_splits_it_without_duplicating_the_window; handson.
- Merge risk: PR 688, input.rs.

<a id="dr-02"></a>
**DR-02 · The drop target is the tiled window under the pointer, not the window the dragged frame overlaps most. Only windows in the layout qualify, the dragged window's own slot is never a target, and every pointer sample during the drag re-evaluates the target.**
- Symptom: drop zones seemed to come and go at random, and with only one window tiled, popups and minimized windows were highlighted as targets.
- Fixed: `a6c1d10`; 0.5.3-plus.1.
- Coverage: unit:reactor::drop_target_is_the_tiled_window_under_the_pointer_regardless_of_overlap, ::drag_swap_candidates_are_only_windows_in_the_layout, ::drop_action_needs_both_windows_in_the_layout, ::no_drop_target_while_the_pointer_is_over_the_dragged_windows_own_slot, ::pointer_samples_during_a_drag_re_evaluate_the_drop_target.
- Merge risk: input.rs, reactor rewrite.

<a id="dr-03"></a>
**DR-03 · Windows in one stack are never offered to each other as drop targets, so there is no screen-sized drop region and no swap with a hidden member. This holds in the stack layout and in a stacked container of the traditional layout.**
- Fixed: `388ec90`; 0.5.3-plus.1.
- Coverage: unit:reactor::a_stack_member_is_not_a_drop_target.
- Merge risk: PR 688.

<a id="dr-04"></a>
**DR-04 · A drag that ends without a swap still arranges the dragged window back into its tile, and a tile dropped onto a target is written there even if that write was still pending.**
- Symptom: a dropped window stayed where the drag ended until a later discovery sweep happened to move it.
- Fixed: `5f55d07`, and `9e4cad2` (taking hold of a window clears what was pending for it); 0.5.3-plus.1.
- Coverage: unit:reactor::dropping_with_no_swap_still_arranges_the_window_back, ::drop_after_a_drag_writes_the_slot_even_when_that_write_was_still_pending; trace:xdrag3.
- Merge risk: reactor rewrite.

<a id="dr-05"></a>
**DR-05 · An insert the target refuses never strands the dragged window outside every tree: the target is checked before the window is removed, and looked up again after.**
- Symptom: a lone tiled window dragged across floating ones ended up in no tree and stopped snapping back.
- Fixed: `30398f8`; 0.5.3-plus.1.
- Coverage: unit:reactor::drop_action_needs_both_windows_in_the_layout.
- Merge risk: PR 688.

<a id="dr-06"></a>
**DR-06 · During a drag across displays, the dragged window stays a member of its own tree while the display under the pointer supplies the drop candidates. The overlay previews the insert, and the drop does exactly what the overlay last showed, moving the window between trees before the split.**
- Symptom: drop tracking was torn down the moment the window's space changed, so there was no overlay and the drop landed in the tree's default slot. The overlay also blinked on every other evaluation.
- Fixed: `bc57386` (`current_drag_session` in both drag states, a 150 ms dwell on zone changes, a 24 px grace band, a cached preview); 0.5.3-plus.1.
- Coverage: unit:reactor::cross_display_drag_previews_and_splits_the_target_under_the_pointer, ::zone_boundary_wobble_does_not_flap_the_preview, ::split_preview_is_where_the_window_lands_not_half_of_the_target; trace:xdrag3; manual (`scripts/drag-across-displays.py`, `scripts/window-move-tests.py`).
- Merge risk: input.rs, PR 688.

<a id="dr-07"></a>
**DR-07 · A drop lands in the target's space and on the display under the pointer, however far the dragged frame hangs over the seam. The dropped window is pinned to the target's space (`DropPin`) until its frame lands.**
- Symptom: drops near a seam flickered the window between displays and tiled it on the wrong one, undone a beat later by the window server's report of the move.
- Fixed: `a6c1d10`, `86cb1a8`, `3646b88`; 0.5.3-plus.1.
- Coverage: unit:reactor::a_drop_on_a_target_lands_in_the_targets_space_however_the_window_hangs_over; trace:xdrag3.
- Merge risk: reactor rewrite.

<a id="dr-08"></a>
**DR-08 · A dropped window is filed under the desktop whose tree drew the target. The window server is asked only when no tree holds the target.**
- Symptom: Zen, dropped onto a ghost slot on desktop 101, was filed in desktop 5's tree while it stayed on 101. That left it in limbo, out of reach of the float and tile keys.
- Fixed: `9e62c4f`; 0.5.10-plus.9; memory `ghost-rule-lives-at-arrange`.
- Coverage: unit:reactor::a_drop_follows_the_tree_that_drew_the_target_not_the_window_servers_listing.
- Merge risk: reactor rewrite.

<a id="dr-09"></a>
**DR-09 · A window the window server hands to another display while the button is down is held, not re-tiled under the cursor. Discovery skips the held window, and the echoes of a modifier drag do not hold it.**
- Fixed: `3646b88`; 0.5.3-plus.1.
- Coverage: unit:reactor::window_that_changes_space_with_the_button_down_is_held_until_the_drop, ::modifier_drag_echoes_do_not_hold_the_window; trace:xdrag3, user_altdrag2.
- Merge risk: reactor rewrite.

<a id="dr-10"></a>
**DR-10 · Floats stay where the user puts them. A drop is followed, not enforced, and a visible float is laid out at its live frame. A stored frame is used only for a parked float or for a placement rift itself intends, and that intent is spent once the app answers or after 1.5 s. A float is never given an invented or empty frame.**
- Symptom: floats snapped back on release, and a centred frame was re-sent again and again to apps that refuse sizes.
- Fixed: `15a4651`, `1c02aee`; 0.5.3-plus.1.
- Coverage: unit:floating_placement::a_drop_follows_the_float_instead_of_replacing_it, ::a_visible_float_is_laid_out_where_it_is_not_where_it_was_remembered, ::a_float_without_a_stored_frame_stays_where_it_is, ::a_float_moved_without_a_drag_is_not_pulled_back_to_its_stored_frame, ::a_placement_the_app_answers_differently_is_not_reissued, unit:float_frames_are_never_invented (3 tests); trace:user_float (replay invariant 5).
- Merge risk: PR 688 (floating).

<a id="dr-11"></a>
**DR-11 · While a float is being dragged, its own move and resize AX notifications are silenced (`SetDragNotificationSilence`), its frame is read from the window server rather than the app, and its desktop follows the display under it (`sync_dragged_float_space`). A float dragged across displays stays floating.**
- Symptom: Warp's tab-bar drag glitched because its accessibility bridge ran on every animation frame.
- Fixed: `1c02aee`; 0.5.3-plus.1; memory `macos-seam-straddle-relocation`.
- Coverage: unit:reactor::cross_display_drag_of_a_float_keeps_it_floating, ::cross_display_drag_clears_source_floating_position (upstream test); trace:seam_drops_after_fix.
- Merge risk: input.rs.

<a id="dr-12"></a>
**DR-12 · A float dropped straddling the display seam is finished onto the pointer's display, clamped fully into it. 250 ms later the window server's frame is checked: if macOS stranded the window elsewhere, rift moves it to the landing desktop through the scripting addition and re-asserts the finish once. The watch lets go the moment the window is tiled.**
- Symptom: macOS relocates a window moved programmatically across the seam to a display of its own choosing (verified with rift stopped). A tile toggle within those 250 ms left the window at its drop position.
- Fixed: `1c02aee`, `34e4fe2`; 0.5.3-plus.1; memory `macos-seam-straddle-relocation`.
- Coverage: unit:floating_placement::a_seam_straddling_drop_is_finished_onto_the_pointer_display; trace:seam_drops_after_fix, seam_drops_tiled_premiere.
- Merge risk: input.rs, reactor rewrite.

<a id="dr-13"></a>
**DR-13 · With the opt-in `mouse.takeover_float_drags`, a plain drag on a float's top strip is consumed by the tap and rift moves the window itself, so the app and macOS cannot fight over the seam. The cost is tab tear-off and other native strip drags.**
- Fixed: `1c02aee`; 0.5.3-plus.1. Off by default, and not set in the developer's config.
- Coverage: none.
- Merge risk: input.rs.

<a id="dr-14"></a>
**DR-14 · Discovery sweeps are deferred while a drag is in flight, and the one census that is owed is run on mouse-up.**
- Symptom: a drag across the seam caused about eleven every-app AX censuses a second.
- Fixed: `263a468`; 0.5.3-plus.1.
- Coverage: unit:reactor::discovery_sweeps_are_deferred_while_a_drag_is_in_flight, ::display_churn_release_still_flushes_the_deferred_inventory_refresh (upstream test).
- Merge risk: reactor rewrite.

<a id="dr-15"></a>
**DR-15 · A modifier drag (`mouse.modifier`, with `action1` for the left button and `action2` for the right, each `move` or `resize`) needs the held modifiers to match exactly. It claims the press, the drag and the release, so the app never sees half a click, and resolves the window once at mouse-down; a right-button press is resolved through the window server's under-cursor query. The release ends the drag state.**
- Symptom: a right-button resize looked as if it was never captured, because the CGEvent's under-pointer field is empty for right-button events.
- Fixed: `e846807`, `1e35ac4`, `3646b88`; 0.5.3-plus.1. The developer's config uses `Cmd + Alt` with move and resize; plain Alt swallowed Photoshop's Option-drags.
- Coverage: unit:config::mouse_modifier_drag_settings_parse_and_default_to_off; handson (modifier resize with the right button).
- Merge risk: input.rs.

<a id="dr-16"></a>
**DR-16 · A modifier resize moves the edges on the side where the press landed, judged by which half of the window it is in. Movement is measured from the press, against the frame captured then, and a drag flung past the fixed edge stops there instead of turning the window inside out.**
- Symptom: half of every drag ran backwards, because the window grew from its origin, and incremental deltas drifted.
- Fixed: `194dc99`; 0.5.3-plus.1.
- Coverage: unit:reactor::modifier_resize_moves_the_edges_the_press_landed_on; trace:user_altdrag2.
- Merge risk: input.rs.

<a id="dr-17"></a>
**DR-17 · A modifier resize of a tiled window moves the boundary it grabbed: it changes the split that owns that boundary, other boundaries keep their absolute positions, and the neighbour follows.**
- Symptom: a window on the far side of a split moved its boundary away from the cursor, nested splits moved a fraction of the distance dragged, and dragging a middle window's left edge moved its right edge.
- Fixed: `be45877`, `bd01c52`, `a6c1d10`; 0.5.3-plus.1.
- Coverage: unit:reactor::a_modifier_resize_carries_the_neighbour_with_it, unit:bsp::dragging_the_left_edge_of_the_middle_window_moves_only_that_boundary, ::dragging_the_right_edge_of_the_middle_window_moves_only_that_boundary; handson.
- Merge risk: PR 688, input.rs.

<a id="dr-18"></a>
**DR-18 · During a modifier resize, and for a moment after the release, the app's trailing move and resize notifications are echoes of rift's own writes, not the user resizing. Which edge moved is judged against the frame rift last asked for.**
- Symptom: an Alt-drag on a tile's edge mostly did nothing, or opened a gap between the two windows, and a short drag was undone entirely.
- Fixed: `d5b6117`, `3646b88`; 0.5.5-plus.3.
- Coverage: unit:reactor::modifier_drag_echoes_do_not_hold_the_window; trace:user_altdrag2.
- Merge risk: reactor rewrite.

<a id="dr-19"></a>
**DR-19 · A modifier press in the half of a tiled window next to the screen edge moves the edge that has a neighbour (`Reactor::movable_edges`), and that edge follows the pointer.**
- Symptom: the pointer moved -327 and the left edge moved +327, so dragging left moved the left edge right. This was Eric's long-running complaint that resizing "goes the opposite way".
- Fixed: `c70ddfe`; 0.5.10-plus.1; memory `modifier-resize-screen-edge-reversal`.
- Observe: Act `modifier_drag_end`. `from`, `aimed` and `left_at` are `[x, width]`; `edges` is `[horizontal, vertical]`; and the cursor travels with each update (`ce2dd40`).
- Coverage: unit:fullscreen_slots::a_press_beside_the_screen_edge_moves_the_edge_that_can_follow_the_pointer, ::a_press_beside_a_neighbour_keeps_the_edge_it_chose; manual (`scripts/resize-direction-test.py`).
- Merge risk: input.rs, PR 688.

<a id="dr-20"></a>
**DR-20 · Dragging the outer edge of a window that sits against the screen edge resizes it through the boundary it does have, measured from the edge that cannot move. Asking for the same width again does not move the window.**
- Symptom: drags on the rightmost window did nothing for the whole gesture, depending on which half the press landed in, which is why it hit ChatGPT and not Zen.
- Fixed: `bd9529c`, `844d22e`, and the test from `41a8028`; 0.5.10-plus.1.
- Coverage: unit:bsp::dragging_the_screen_side_edge_resizes_through_the_other_boundary, ::dragging_the_screen_side_edge_follows_the_gesture_over_a_whole_drag, ::asking_for_the_same_width_again_does_not_move_the_window.
- Merge risk: PR 688.

<a id="dr-21"></a>
**DR-21 · Fast modifier resizes against a slow app do not ratchet. For a tiled window the base of each press comes from the layout, and rift remembers where it sent the window, clamped, rather than where it aimed. Each window has at most one write in flight during a drag, the gesture's last write is never coalesced away, and a drag that returns to where it began still reports its final position.**
- Symptom: sixteen cycles that should have cancelled out walked a window from 617 to 460 to 260 px (or 1155 to 433), and bursts of spam drifted -598 px.
- Fixed: `425e8e4`, `573ea60`, `476942a`, `7445cc0`, `e351407`, `b9bd2ab`; 0.5.10-plus.1.
- Observe: run against `laggyapp` with `mtool spam` or `mtool thrash` at eight or nine presses a second. TextEdit and Safari apply a frame within a millisecond and reproduce none of this.
- Coverage: manual (`scripts/resize-spam.py`, `scripts/resize-lag-test.py`, `scripts/resize-direction-test.py`).
- Merge risk: input.rs, reactor rewrite.

<a id="dr-22"></a>
**DR-22 · Modifier-drag updates go out every 8 ms. The reactor collapses a run of updates into its last sample, which is lossless because each carries the movement since the press, and drops an update it cannot keep up with rather than queueing it. Resize arranges are not animated.**
- Symptom: yabai's 68 ms interval was a visible 15 Hz staircase. At a higher rate, a queue built up until the window trailed the cursor and kept moving after release. With `layout.animate` on, the window never reached its frame.
- Fixed: `003aa08` (`MODIFIER_DRAG_INTERVAL`); 0.5.5-plus.4. Carried by hand into `input.rs` at the v0.5.10 merge (`a7b5469`).
- Coverage: unit:input::releases_only_wake_the_reactor_once_for_an_active_drag; handson.
- Merge risk: input.rs.

<a id="dr-23"></a>
**DR-23 · With `mouse.edge_resize`, pressing within `edge_grab_px` (8) of an interior boundary between two tiles and dragging moves the split, resizing both windows. The outer rim is left to the app. The press is hit-tested against a pushed table of tile frames, because a press in the gap between tiles lands in neither window, and it no longer panics the input thread.**
- Fixed: `003aa08`, and `a20d3bc` (a RefCell double borrow, found by the VM battery); 0.5.5-plus.4.
- Coverage: handson ("drag the boundary between two tiles"). The developer's config does not enable it.
- Merge risk: input.rs.

<a id="dr-24"></a>
**DR-24 · The input tap subscribes to left and right `MouseDragged` as well as the button presses and releases, because the fork drives modifier drags, edge grabs and the float-strip takeover from the tap itself.**
- Symptom: after the v0.5.10 merge every gesture was dead: the press was captured and nothing continued it. 790 tests and the churn battery passed.
- Fixed: `a7b5469` (the merge resolution); 0.5.10-plus.1; found by handson (`07a6bfc`).
- Coverage: unit:input::mask_tracks_enabled_features_without_a_mouse_baseline; handson.
- Merge risk: input.rs. Upstream acquires drags through AX and has no reason to subscribe.

<a id="dr-25"></a>
**DR-25 · A press on a child surface rift does not track is attributed to the tracked window it landed inside, smallest frame first, instead of being swallowed. Each way a modifier drag can fail to start logs at INFO.**
- Symptom: modifier drags on ChatGPT and Zen failed click by click.
- Fixed: `e754a99`, plus `a44182c` and `4dbdda6` for the logging; 0.5.10-plus.1.
- Coverage: none.
- Merge risk: input.rs.

<a id="fo"></a>
### FO — Focus and pointer warps

<a id="fo-01"></a>
**FO-01 · When activating an app from the Dock makes macOS switch desktops, rift does not override the activation. While the new key window cannot be placed yet (its record arrives with the next inventory), `follow_space_switch_across_displays` holds the switch instead of raising that desktop's previous window.**
- Symptom: the app opened from the Dock ended up behind the desktop's last-used window. It seemed random because three things must coincide: the window is on another desktop; the pointer is outside the arriving display's frame (a left Dock sits in that gap); and the desktop change beats the window's record by 32 to 137 ms.
- Fixed: `2e7ca40`; 0.5.5-plus.3; memory `dock-activation-space-switch-steals-focus`.
- Coverage: unit:mouse_follows_focus::a_space_switch_is_left_alone_while_an_activation_is_still_in_flight, ::macos_activating_another_app_on_arrival_is_answered_at_once. No live harness reproduces the race.
- Merge risk: reactor rewrite.

<a id="fo-02"></a>
**FO-02 · A space switch on a display that neither the pointer nor the key window is on finishes on that display. This covers `switch-to-space` for a space there and `move-window-to-space --follow`. Rift focuses the window last used on the new space and warps to it, or, if the space is empty, focuses the desktop and warps to the display's centre. A switch under the pointer, or on the key window's display, is left to macOS.**
- Fixed: `a515d69`; 0.5.3-plus.1.
- Coverage: unit:mouse_follows_focus::a_space_switch_on_the_other_display_focuses_its_last_window_and_warps_there, ::a_space_switch_on_the_other_display_warps_to_its_centre_when_the_space_is_empty, ::a_space_switch_under_the_pointer_is_left_alone, ::a_space_switch_on_the_key_windows_display_is_left_to_macos, ::a_space_switch_on_the_other_display_does_nothing_when_the_setting_is_off.
- Merge risk: reactor rewrite.

<a id="fo-03"></a>
**FO-03 · Switching to a space that its display is already showing takes you there: rift focuses the window last used on it, or the desktop and the display's centre if it is empty.**
- Symptom: with every desktop but one on the external monitor, the key for the laptop's only desktop did nothing at all.
- Fixed: `55845a2`; 0.5.5-plus.2.
- Coverage: unit:mouse_follows_focus::switching_to_a_space_the_other_display_already_shows_arrives_on_it, ::switching_to_the_space_already_under_the_user_arrives_nowhere, ::arriving_on_an_already_shown_empty_space_warps_to_its_display, ::arriving_on_an_already_shown_empty_space_leaves_the_pointer_alone.
- Merge risk: reactor rewrite.

<a id="fo-04"></a>
**FO-04 · A window sent to another desktop is the one in front when you next arrive there, whether by `follow = true`, `switch_to_space` or a swipe.**
- Symptom: following the window put a different app on top of it.
- Fixed: `164aef9`; 0.5.10-plus.8.
- Coverage: unit:mouse_follows_focus::arriving_on_a_desktop_focuses_the_window_sent_there, ::arriving_leaves_focus_alone_when_the_sent_window_has_moved_on.
- Merge risk: reactor rewrite.

<a id="fo-05"></a>
**FO-05 · Each workspace keeps a short focus history, so sending the focused window to another display or workspace and coming back lands on the window that was in use before it.**
- Symptom: with several Excel workbooks on one display, coming back landed on whichever window the tree offered, rarely the one in use.
- Fixed: `6399846`; 0.5.10-plus.1.
- Coverage: unit:engine::window_sent_to_another_display_leaves_the_one_used_before_it_to_return_to, ::window_sent_to_another_workspace_hands_focus_to_the_one_used_before_it.
- Merge risk: reactor rewrite.

<a id="fo-06"></a>
**FO-06 · Focusing a floating window records it as its workspace's last-focused window and adds it to the focus history.**
- Symptom: on a display where everything floats (MedEntry and Xcode), every Alt+1 raised Xcode, whatever had been used last.
- Fixed: `af6e797`; 0.5.10-plus.3.
- Coverage: unit:engine::focusing_a_floating_window_is_remembered_by_its_workspace.
- Merge risk: PR 688.

<a id="fo-07"></a>
**FO-07 · `preserve_focus_per_workspace` is honoured. Turned off, arriving on a workspace focuses its own selection; the last-used window is recorded either way.**
- Fixed: `0cbb91c`; 0.5.5-plus.3. The key had been declared and documented but never read.
- Coverage: unit:engine::preserve_focus_per_workspace_off_uses_the_selection_not_the_last_focused.
- Merge risk: display balancing (the virtual workspace settings).

<a id="fo-08"></a>
**FO-08 · Closing an app's last window hands focus, and with `mouse_follows_focus` the pointer, to the most recent window still visible on an active space. Hiding, minimising and leaving fullscreen do not trigger this.**
- Symptom: closing Preview's only PDF left Preview frontmost with nothing to show, so keys went to an empty app.
- Fixed: `07b20a4`; 0.5.10-plus.2.
- Coverage: unit:mouse_follows_focus::closing_an_apps_last_window_hands_focus_back, ::closing_one_of_an_apps_windows_leaves_focus_to_macos.
- Merge risk: reactor rewrite.

<a id="fo-09"></a>
**FO-09 · A window that gains focus before rift has discovered it is warped to once it is known, admitted and placed. The warp is held for up to a second and aims at the arranged frame. The click that opened the window cannot hold the warp back.**
- Symptom: opening a PDF from Finder left the pointer on Finder, a 4 ms race. Opens that took focus 387 to 495 ms after the double-click did not warp, because a focus change within half a second of a click was taken as the click's doing.
- Fixed: `270e069`, `acda3a2`; 0.5.10-plus.2, 0.5.10-plus.4.
- Coverage: unit:mouse_follows_focus::a_window_focused_before_rift_discovers_it_warps_once_it_is_known.
- Merge risk: reactor rewrite.

<a id="fo-10"></a>
**FO-10 · `mouse_follows_focus` warps on every main-window change (cmd-tab, a click in another app, an app raising its own window), not only on changes rift makes. It does not warp when the pointer is already inside the window, during drags and workspace switches (where the warp is deferred), under Mission Control, or while loginwindow replays activations after a wake. A focus change within 500 ms of a click is taken as the click's doing and does not warp, unless a key was pressed after the click.**
- Fixed: `9053fdd`, `a43a642`, `3646b88`, `a9e39c5`; 0.5.3-plus.1, 0.5.5-plus.1.
- Coverage: unit:mouse_follows_focus::focus_change_not_caused_by_rift_warps_the_pointer_even_for_floating_windows, ::focus_change_right_after_a_click_does_not_warp, ::focus_change_from_the_keyboard_right_after_a_click_warps, ::focus_returning_from_a_windowless_app_does_not_warp.
- Merge risk: reactor rewrite, input.rs.

<a id="fo-11"></a>
**FO-11 · A Dock click warps the pointer to the window it summons. The Dock is recognised by `kCGWindowOwnerName`, and only with the button up. Clicking the tile of the app already in front warps on mouse-up. Folder stacks, the Trash, the right button and drags onto a tile do not warp.**
- Fixed: `100bdd0`; 0.5.3-plus.1.
- Coverage: unit:mouse_follows_focus::focus_change_from_a_dock_click_warps, ::a_dock_click_on_the_app_already_in_front_warps, ::a_dock_click_that_opens_something_under_the_pointer_does_not_warp, ::a_drag_onto_a_dock_tile_does_not_warp.
- Merge risk: reactor rewrite.

<a id="fo-12"></a>
**FO-12 · `mouse_follows_focus_blacklist` stops every warp onto a listed app, including the warps after `move_node` and after commands, and leaves focus alone. The warp of `focus_display` is deliberately not gated.**
- Fixed: `e846807`, `4ebb19a`, `c6f687a`; 0.5.3-plus.1. The developer's config lists CleanShot X.
- Coverage: none found by name.
- Merge risk: reactor rewrite.

<a id="fo-13"></a>
**FO-13 · `focus_display` moves real keyboard focus and the cursor to the target display. When a native-fullscreen app is involved, it measures direction from the display holding the menu bar and focuses the fullscreen window on arrival.**
- Symptom: focus landed but the cursor stayed behind, so focus-follows-mouse stole focus straight back. From a fullscreen DaVinci Resolve, focusing the display to the right did nothing, and focusing onto a fullscreen display only moved the pointer.
- Fixed: `23dcc79`, `84d9030`, `b0fd181`; 0.5.10-plus.8; memory `fullscreen-space-reads-as-lost-display`.
- Coverage: unit:reactor::focus_display_measures_from_a_fullscreen_display_with_the_menu_bar. The other commands that act on "the current display" (`display move-window`, `move_workspace_to_display`) have not been checked against fullscreen.
- Merge risk: display balancing, reactor rewrite.

<a id="fo-14"></a>
**FO-14 · Focus on a child window rift does not manage, such as Excel's Find panel or Lightroom's filmstrip, is credited to the child's window-server parent, walking up to an admitted window of the same app. Frames are only a fallback.**
- Symptom: focus in one stacked workbook's Find panel was credited to whichever sibling came first, so switching back raised the wrong workbook.
- Fixed: `15a4651`, `ea574ae`; 0.5.10-plus.2.
- Coverage: unit:child_window_focus::focus_on_a_child_of_stacked_siblings_goes_to_its_real_parent, ::focus_on_a_child_window_targets_the_real_window_for_commands.
- Merge risk: PR 702, reactor rewrite.

<a id="fo-15"></a>
**FO-15 · Focus on a window rift does not track, or on a top-level window not yet admitted, is never remapped onto a sibling by frame or size. Focused-window commands do nothing until the window is admitted. The one exception is a window rift does not track whose window-server parent is an admitted window of the same app: focus on it is the parent's, as in FO-14.**
- Symptom: sa+T on a fresh Preview document toggled the previous document. The other way round, sa+T in Cra did nothing: Cra keeps key focus on a bar attached to its browser window that it never lists through AX.
- Fixed: `987ec7a`, `9c75741`; 0.5.3-plus.1. The parent exception: 0.8.6-plus.1; memory `cra-key-window-is-untracked-child`.
- Coverage: unit:admission::focus_on_an_untracked_window_never_remaps_to_a_sibling, unit:child_window_focus::focus_on_an_untracked_child_goes_to_its_server_parent.
- Merge risk: PR 702.

<a id="fo-16"></a>
**FO-16 · Focus between two windows of one app on different displays is resolved across every display's current desktop in one z-ordered query, so focused-window commands are not one click behind.**
- Fixed: `9c3f0b1`; 0.5.3-plus.1.
- Coverage: unit:window_notify::focus_space_prefers_the_visible_space_the_window_is_on.
- Merge risk: reactor rewrite.

<a id="fo-17"></a>
**FO-17 · `layout.move_across_displays` (default on) lets focus and swaps carry on to the neighbouring display. `layout.directional_focus_skips_floating` (default off) makes directional focus walk only the tree, as yabai's did.**
- Fixed: `194d5bb`; 0.5.3-plus.1. In the v0.5.10 merge a union swallowed the guard on `move_across_displays`, and it was restored by hand (`a7b5469`). The developer's config turns skipping floats on and `move_across_displays` off.
- Coverage: none.
- Merge risk: PR 688, reactor rewrite.

<a id="sa"></a>
### SA — Scripting addition and Dock

The payload in `src/osax/` is vendored from yabai and injected into Dock. It
needs SIP partly off and the `-arm64e_preview_abi` boot-arg. Space switching
works without it, but moving windows between desktops and creating or
destroying desktops do not.

<a id="sa-01"></a>
**SA-01 · rift builds, installs and injects its own scripting addition: the bundle `/Library/ScriptingAdditions/rift.osax`, listening on `/tmp/rift-sa_$USER.socket`. It patches the loader's arm64e capability byte to match the running Dock, and retries both the handshake after injection and the injection into a Dock restarted for a stale payload.**
- Fixed: `82b4ba6`; 0.5.3-plus.1. `rift sa load` checks SIP and the boot-arg, and says which is missing.
- Coverage: unit:osax::bundle_paths_agree_with_the_loader, ::installed_version_reads_the_plist_this_module_writes; manual (the VM guest, with SIP off).
- Merge risk: low.

<a id="sa-02"></a>
**SA-02 · `OSAX_VERSION` in `src/osax/common.h` and in `src/sys/osax.rs` cannot drift apart, because a test fails if they do. `sa load` restarts Dock only when the payload answers with a different version.**
- Coverage: unit:osax::version_matches_the_payload_header.
- Merge risk: low.

<a id="sa-03"></a>
**SA-03 · The injected loader and payload are only ever ad-hoc signed. Hardened-runtime signing applies to the main binary alone.**
- Source: AGENTS.md, `docs/scripting-addition.md`.
- Coverage: none. Nothing checks how a release signs the payload.
- Merge risk: low, but a release workflow edit could break it.

<a id="sa-04"></a>
**SA-04 · A desktop the window server has already forgotten cannot crash Dock. The payload treats a space without a display as nothing to do and refuses to destroy a desktop some display is showing, and rift reads a display's current desktops before any move.**
- Symptom: Dock crashed comparing a NULL display uuid, and the addition was gone until reloaded.
- Fixed: `eeeb9d0` (OSAX 1.3.3); 0.5.3-plus.1.
- Coverage: none.
- Merge risk: low.

<a id="sa-05"></a>
**SA-05 · A space switch through the addition is answered with a verdict byte: 1 if the switch was issued or the space was already current, 0 if Dock refused. In the `auto` and `scripting_addition` modes, rift falls back to the gesture only on an explicit refusal or when the addition is not loaded.**
- Symptom: with Roblox fullscreen, rift's 40 ms readback stalled, so rift posted swipes on top of a switch that had landed, ending on the leftmost desktop with the edge rubber-banding.
- Fixed: `586eda6` (OSAX 1.1.0); 0.5.3-plus.1; memory `fullscreen-game-stalls-space-readback`. The developer's config sets `space_switch_method = "auto"`.
- Coverage: unit:scripting_addition::verdict_reads_the_payload_byte_and_tolerates_none. The fix was never confirmed with a fresh live recording under a fullscreen game.
- Merge risk: reactor rewrite (the space-switch path).

<a id="sa-06"></a>
**SA-06 · After a teleporting switch, the payload hands the new space to Dock's visibility controller (`setDockVisibleOnSpace:alreadyLocked:` on the spaces object's DockBar delegate), so the Dock shows on a desktop and hides on a fullscreen space.**
- Symptom: after a teleport out of a fullscreen space the Dock stayed hidden, and after one into a fullscreen space it stayed up over the app.
- Fixed: `19078d0` (OSAX 1.2.0); 0.5.3-plus.1; memory `dock-visibility-and-reversing`.
- Coverage: none. It has to be checked by hand by teleporting out of a fullscreen space.
- Merge risk: low.

<a id="sa-07"></a>
**SA-07 · `space_switch_animation` replaces the spring that finishes a trackpad swipe with a fixed duration and bezier, by hooking `DockCore.SpaceSwitcher`'s step routine. Nothing is patched until the setting is on, and a zero duration restores the original bytes. The hook refuses to install unless the expected store sits at the resume delta. The setting is sent at startup and on every reload.**
- Fixed: `717d2ac` (OSAX 1.3.0); 0.5.3-plus.1; memory `dock-space-switch-animation-internals`. The developer's config has it on, at 200 ms with `apple-default`.
- Coverage: none. It needs a trackpad, which the guest does not have.
- Merge risk: low.

<a id="sa-08"></a>
**SA-08 · rift supervises the addition with a handshake every couple of seconds. When the payload it provisioned is gone, rift reruns the user's own `sudo … sa load` line from `run_on_start` with `-n`, so it can never wait at a prompt, and replays the settings the payload held. It backs off to a minute between attempts, and never reinstalls an addition removed with `sa uninstall`.**
- Symptom: a silent Dock crash took the swipe timing with it, and at boot the setting was sent before `sa load` had finished.
- Fixed: `e6549c3`; 0.5.5-plus.4.
- Coverage: unit:osax_supervisor::sudo_is_made_non_interactive_so_an_unattended_load_cannot_hang, ::an_existing_n_is_left_alone_and_other_programs_are_untouched, ::backoff_is_clamped_to_its_last_step. In the VM, `run_on_start` must name the binary by absolute path (memory `sa-reload-path-invalidated-batteries`).
- Merge risk: low.

<a id="sa-09"></a>
**SA-09 · `sa load` asks a running rift to reload its config, which re-sends the settings the addition holds, and it reports truthfully when rift refused the reload.**
- Fixed: `d6f5523`, `e6549c3`; 0.5.3-plus.1, 0.5.5-plus.4.
- Coverage: none.
- Merge risk: low.

<a id="sa-10"></a>
**SA-10 · The passwordless sudoers rule for `sa load` is pinned to the binary's sha256, and every rebuild breaks the pin. `rift sa status` reports a stale or missing rule on a second line, and rift warns at startup when `run_on_start` needs the rule. `sa uninstall` removes it; `just sa` re-pins it, loads the addition and restarts Dock if Dock holds an older payload; `just dev` says when it has left the pin stale.**
- Symptom: delayed and silent. At the next Dock restart, moving windows and creating or destroying desktops stop working while switching keeps working.
- Fixed: `dfa8778`, `ff9fb5f`, `358c5ed`, `de9666a`, and `6dab6b5` (`just sa` waits for a Dock with a new pid and retries for five seconds); 0.5.5-plus.1; memory `sa-sudoers-hash-pin`.
- Coverage: unit:osax::pinned_rules_survive_sudo_wrapping_the_listing; manual.
- Merge risk: low.

<a id="sa-11"></a>
**SA-11 · On macOS 27 every symbol lookup resolves. The version gate knows 27, 27 has its own search hints, the space-switch step reuses Tahoe's resume delta, and the byte of `setFrontWindow`'s pattern that carries a branch distance is wildcarded.**
- Symptom: `rift sa status` reported dock.spaces, the desktop picture manager and add, remove and move space all missing at once. All five missing at once means the version gate.
- Fixed: `4f1f1aa` (OSAX 1.3.5); 0.5.5-plus.3; memory `sa-version-gate-hides-pattern-drift`.
- Coverage: unit:scripting_addition::a_payload_that_found_nothing_is_missing_every_requirement, ::missing_required_attributes_are_named, ::required_attributes_exclude_what_rift_never_sends; manual (VM guests on 27.x).
- Merge risk: low.

<a id="sa-12"></a>
**SA-12 · On macOS 27.2 the addition still finds and drives Dock. A hinted search that misses falls back to scanning all of Dock's `__TEXT`, accepting only a unique match. `currentSpaceForDisplay:` is sent where `currentSpaceForDisplayUUID:` no longer exists. Desktops are moved with `SLSTransactionMoveManagedSpaceToDisplayAfterSpace` followed by `refreshSpacesIfNeeded`, and `MOV_SPACE` is reported only when a move can run end to end. The 27 patterns wildcard their first instruction, for the `arm64e.x1` slice.**
- Symptom: the swipe timing was gone and every desktop move silently did nothing, while rift counted it done. Fixing the hints alone would have crashed Dock on the first space focus.
- Fixed: `d2b1931` (OSAX 1.3.8); 0.5.10-plus.9.
- Observe: the Dock log line `[rift-sa] nothing past hint 0x…, but the pattern fits once in __TEXT, at 0x…`. Read it with `/usr/bin/log`, because zsh's `log` builtin shadows the tool.
- Coverage: manual (`scripts/desktop-move-test.py` in the 27.2 guest checks that the window server's desktop order and Dock's own ⌃← / ⌃→ order agree).
- Merge risk: low.

<a id="sa-13"></a>
**SA-13 · Only `dock.spaces` and add, remove and move space are required. `0x3f` from a second payload is healthy, because the first payload already patched ANIM_TIME. `SPACE_STEP` (0x80) and the picture-manager flag are informational.**
- Source: `docs/scripting-addition.md`.
- Coverage: unit:scripting_addition::required_attributes_exclude_what_rift_never_sends.
- Merge risk: low.

<a id="in"></a>
### IN — Input and hotkeys

<a id="in-01"></a>
**IN-01 · Every key code survives the Display-to-FromStr round trip a binding makes on its way to the tap. Keys without a character (Backspace, the numpad, CapsLock, the volume keys, ContextMenu) can be bound.**
- Symptom: 85 key codes, among them the letters I, J, K, L, M, N, O, P and U, rendered as "Other" and were skipped without a word, and "Ctrl + Alt + Backspace" could not be bound at all.
- Fixed: `54d6046`, `e846807`; 0.5.3-plus.1. The developer's Ctrl+Alt+Backspace (`destroy_space`) depends on it.
- Coverage: unit:hotkey::every_key_code_survives_a_display_round_trip, ::letter_hotkeys_round_trip_through_their_spec_string, ::parser_names_the_keys_that_have_no_character.
- Merge risk: input.rs.

<a id="in-02"></a>
**IN-02 · rift's key tap sits at the head of the session tap chain (`HeadInsertEventTap` at `kCGSessionEventTap`). Another process that inserts itself at the same point later takes every key, and rift cannot detect it.**
- Symptom: every hotkey dead while `rift execute …` works, with zero `tap` Act lines. skhd had started 10 s after rift.
- Source: memory `skhd-tap-race-steals-hotkeys`. skhd and yabai were removed on 2026-09-15; Hyperkey, DockDoor, BetterDisplay, Raycast and Command X still tap at that point.
- Observe: a `CGGetEventTapList` probe; `ioreg -l -d 1 -k IOConsoleUsers | grep kCGSSessionSecureInputPID` to rule out secure input.
- Coverage: none.
- Merge risk: input.rs.

<a id="in-03"></a>
**IN-03 · A real key press after a click marks the next focus change as the keyboard's doing. The tap notes key presses and forgets them at the next button release.**
- Fixed: `a9e39c5`; 0.5.5-plus.1. `8b872b3` pins the process-wide atomic this writes, for parallel test runs.
- Coverage: unit:mouse_follows_focus::focus_change_from_the_keyboard_right_after_a_click_warps.
- Merge risk: input.rs.

<a id="ic"></a>
### IC — IPC, CLI and config

<a id="ic-01"></a>
**IC-01 · `rift` accepts every `rift-cli` subcommand and runs the same code (`src/cli.rs`), while `sa` stays on `rift` alone. `rift-cli` prints its deprecation notice only when stderr is a terminal, and `rift-cli service …` works again.**
- Fixed: `02d0366`, `8e0d45b`; 0.5.3-plus.1. Upstream's duplicated rift-cli command tree was declined at the v0.5.10 sync.
- Coverage: unit:cli::execute_requests_use_typed_protocol_commands, ::config_commands_are_not_embedded_as_json_strings.
- Merge risk: reactor rewrite (the command enums).

<a id="ic-02"></a>
**IC-02 · A command that did nothing says why and exits 1. This covers the SA-only commands without the addition, no such space, no focused window, no window-server id, a deactivated space, and an unmanaged focused window.**
- Symptom: `space create` printed "Command executed successfully" and created nothing.
- Fixed: `885c415`, `b318ba9` (`EventOutcome.command_error`, drained into `fail_command`); 0.5.3-plus.1, 0.5.5-plus.4.
- Coverage: unit:reactor::space_commands_report_that_they_need_the_scripting_addition, ::moving_a_window_to_a_space_that_does_not_exist_reports_it, unit:unmanaged_focus (6 tests).
- Merge risk: reactor rewrite.

<a id="ic-03"></a>
**IC-03 · `rift status [--json]` probes three things separately: the window manager, with a real metrics round trip; the launchd job, under rift's own label and Homebrew's `sh.brew.*` and `homebrew.mxcl.*` labels, reporting two loaded jobs as degraded with the fix named; and the payload inside Dock. It names the running version and says when it differs from the binary asking. The exit status follows the window manager alone.**
- Fixed: `d6ab884`, `bd639f6`, `fc270af`; 0.5.3-plus.1, 0.5.5-plus.1, 0.5.5-plus.3.
- Coverage: unit:status (5 tests, e.g. ::exit_status_follows_the_window_manager_alone, ::metrics_summary_names_the_binary_when_the_running_rift_is_another).
- Merge risk: low.

<a id="ic-04"></a>
**IC-04 · rift answers to `com.performave.rift-plus`: the bundle id, the launchd label, the Mach name and the SA bundles all use it. Agents installed under the old label are still found and replaced, the client falls back to the old Mach name, `service start`, `stop` and `restart` act on whichever known job is loaded, and `service install` writes the plist for the binary being run.**
- Symptom: `rift service restart` failed on every install from the tap, and a dev build's `service start` restarted Homebrew's rift instead.
- Fixed: `0fbca15`, `f29793e`, `764f8db`; 0.5.5-plus.5, 0.5.3-plus.1. The rename cost the Accessibility grant once.
- Observe: deploy `rift` and `rift-cli` together. An old client against a new rift gets empty answers with no error.
- Coverage: unit:service::find_rift_executable_prefers_stable_symlink_path; manual.
- Merge risk: low.

<a id="ic-05"></a>
**IC-05 · A config key the binary does not know is reported and dropped: it is cut from the source and the parse retried, up to `MAX_UNKNOWN_KEYS` times. A config broken some other way starts rift on the defaults. `deny_unknown_fields` still catches typos.**
- Symptom: one key written by a newer rift aborted the parse, and launchd respawned rift in a loop with no window manager running.
- Fixed: `b3fb178`; 0.5.5-plus.5.
- Coverage: unit:config::an_unknown_key_is_dropped_rather_than_rejecting_the_config, ::an_unknown_key_with_a_multi_line_value_is_dropped_whole, ::a_malformed_value_is_still_an_error.
- Merge risk: high for the merge itself. Any fork key that upstream renames or removes will now be dropped with a single log line instead of failing loudly.

<a id="ic-06"></a>
**IC-06 · Two app rules may share any matcher field; a rule counts as a duplicate only when its whole matcher repeats. A rejected config change is logged at WARN, and the "Updated <key>" and "Config reloaded successfully" lines wait until validation has passed.**
- Symptom: an app-specific rule above a catch-all, both naming `AXWindow`, made the whole config invalid. Every reload was then silently refused, whether from `config set`, an edit to the file, or the reload `sa load` asks for.
- Fixed: `2f78a13`; 0.5.5-plus.4. Upstream's field-by-field `bff0dfdf` was declined.
- Coverage: unit:config::rules_may_share_a_matcher_field_and_only_a_repeated_whole_matcher_is_flagged.
- Merge risk: PR 702 (rule validation).

<a id="ic-07"></a>
**IC-07 · A config reload re-applies only the `workspace_rules` that exist. A workspace no rule names keeps the layout mode it was switched to at runtime.**
- Symptom: any reload, including Reload Config in the menu bar and an edit to an unrelated key, put a desktop switched to stack back to bsp.
- Fixed: `738215a`; 0.5.5-plus.3.
- Coverage: unit:engine::update_virtual_workspace_settings_keeps_a_runtime_layout_choice, ::update_virtual_workspace_settings_reapplies_workspace_rules (upstream test).
- Merge risk: display balancing (the virtual workspace settings).

<a id="ic-08"></a>
**IC-08 · `query displays` reports each display's desktops in Mission Control order as `space_ids`, beside `active_space_ids` and `inactive_space_ids`.**
- Fixed: `e32bff7`; 0.5.10-plus.1.
- Coverage: unit:server::display_data_serializes_with_legacy_shape.
- Merge risk: reactor rewrite.

<a id="ic-09"></a>
**IC-09 · `query windows` reports `is_tiled`, true for a leaf of its desktop's tree that is not away in native fullscreen, and `min_size`, the declared minimum or else the inferred one, omitted when neither is known.**
- Fixed: `3c938e7`, `8339813`; 0.5.10-plus.1.
- Coverage: unit:server::window_data_serializes_with_legacy_shape; chaos (`is_tiled` drives `check_no_limbo` and the overlap checks, falling back for older builds).
- Merge risk: reactor rewrite.

<a id="ic-10"></a>
**IC-10 · The harnesses rely on how queries are scoped. An unfiltered `query windows` answers for the active display's shown desktop only. `query layout --space-id` answers only for a desktop some display is showing ("Space or workspace not found" for a hidden or fullscreen desktop), and only for that desktop's active workspace.**
- Source: memory `vm-chaos-harness-mechanics`, `driving-native-fullscreen-in-guest`; `docs/vm-harness.md`.
- Coverage: none. This is current behaviour, and nothing pins it.
- Merge risk: reactor rewrite.

<a id="ic-11"></a>
**IC-11 · A runtime config change (`rift execute config set <dot.path> <json>`, with positional arguments) sends `ConfigUpdated`, which rebuilds both overlay panels.**
- Source: memory `overlay-panel-probe-and-reload`. `chaos.py` switches `displaced_windows` by editing the file and relying on hot reload ("There is no runtime setter for this one").
- Coverage: none.
- Merge risk: reactor rewrite.

<a id="ic-12"></a>
**IC-12 · Layout-change broadcasts stay on: `EventOutcome::layout_changed` keeps `broadcast_layout_changed: true`. Upstream's tidy-up to `..Self::default()` would have turned every layout broadcast off, with nothing in the diff to show for it.**
- Fixed: `a7b5469` (the merge resolution).
- Coverage: none.
- Merge risk: reactor rewrite.

<a id="ic-13"></a>
**IC-13 · A config reload works after rift has forgotten a desktop. The workspaces such a desktop leaves detached break the rules for a saved file (PE-04), not those for the live store.**
- Symptom: "configuration reload retained previous workspace graph: workspace ... is not indexed", and edited app rules did nothing until a restart.
- Coverage: unit:virtual_workspace::a_forgotten_desktop_does_not_stop_the_config_reloading.
- Merge risk: config.

<a id="ui"></a>
### UI — Overlays and indicators

<a id="ui-01"></a>
**UI-01 · The drop overlay shows the region the drop will actually use: the whole target, or the half it will occupy after the split. It is drawn in Liquid Glass (`NSGlassEffectView` in a borderless, non-activating panel that joins all spaces and ignores the mouse), only when both windows are tiled, and glides between zones on a dispatch-queue timer.**
- Symptom (history): the region hovered mirrored in the middle of the screen (window frames run y-down, layers y-up). A Tokio timer panicked with "there is no reactor running", putting rift in a launchd restart loop. A layer tree rendered as a snapshot stuttered.
- Fixed: `f53c108`, `30469cd`, `67bad60`, `e599144`; 0.5.3-plus.1. The developer's config has it on (`clear_style`, `follow_rate` 0.35, `corner_radius` 12).
- Coverage: unit:drop_overlay::approach_moves_toward_the_target_and_arrives, ::a_full_rate_lands_immediately, unit:reactor::split_preview_is_where_the_window_lands_not_half_of_the_target.
- Merge risk: low for the UI itself; reactor rewrite for drop resolution.

<a id="ui-02"></a>
**UI-02 · The overlay's visibility is reconciled after every event: it is shown exactly when a drop is pending, so no way of ending a drag can strand it on screen. A resize is not a drop.**
- Fixed: `a6c1d10`, `5f55d07`.
- Coverage: unit:reactor::drop_overlay_is_taken_down_when_the_drag_ends_without_a_drop, ::drop_overlay_stays_while_the_drop_is_still_pending, ::leaving_the_target_clears_the_pending_drop_and_the_overlay, ::a_resize_is_not_a_drop_and_raises_no_overlay.
- Merge risk: reactor rewrite.

<a id="ui-03"></a>
**UI-03 · Both overlays ask their panel `isVisible` before presenting instead of trusting a flag they keep themselves, so anything else taking a panel off screen cannot hide them for the rest of the session. The first disagreement is logged.**
- Symptom: the drop overlay was gone for the session while the drops themselves still worked, and only a config reload brought it back.
- Fixed: `4f36840`; 0.5.5-plus.4; memory `overlay-panel-probe-and-reload`.
- Observe: list rift's level-25 panels, one per display, with `CGWindowListCopyWindowInfo` filtered by pid; their bounds and alpha track what is drawn. This works without Screen Recording permission.
- Coverage: none.
- Merge risk: low.

<a id="ui-04"></a>
**UI-04 · On a system without `NSGlassEffectView` (before macOS 26) the drop overlay is simply absent rather than panicking the process. The class is resolved by name at run time, so the SDK rift links against does not matter.**
- Fixed: `ba4c971`; 0.5.3-plus.1; memory `linked-sdk-gates-tahoe-appearance`.
- Coverage: none.
- Merge risk: low.

<a id="ui-05"></a>
**UI-05 · `ui.drop_overlay.tint` takes `[r, g, b, a]`. Left out, the tint is the system blue at alpha 0.28.**
- Fixed: `47986ec`; 0.5.5-plus.4.
- Coverage: none.
- Merge risk: low.

<a id="ui-06"></a>
**UI-06 · The tile halo confirms a float toggle. A ring drawn inside the window's edge springs inward onto the new frame in the accent colour when the window joins the tree, and drifts outward in grey when it leaves. A stacked landing draws up to two fainter rims. Reduce Motion fades it in place, and it flashes even when nothing moved.**
- Fixed: `e7ac0ab`; 0.5.5-plus.3. The developer's config has it on.
- Coverage: unit:tile_halo (6 tests), unit:reactor::the_float_toggle_reports_which_way_it_went, ::a_toggle_that_moves_nothing_still_flashes, ::other_layout_commands_do_not_ask_for_a_halo.
- Merge risk: 0677b05 (must skip non-participating leaves), PR 688.

<a id="ui-07"></a>
**UI-07 · The halo also flashes, once, when a window opens straight into the tree, such as a rule with `floating = false` tiling it on arrival. Windows rift merely finds, at startup, after a wake or display change, or as a new AX element for a known window, stay quiet. `on_open = false` turns it off. An Electron app's relaunch is dated by the kernel's process start time.**
- Fixed: `1353767`; Unreleased.
- Coverage: unit:halo_on_open (7 tests, e.g. ::a_window_a_rule_tiles_on_arrival_flashes_on_its_tile, ::windows_found_at_discovery_do_not_flash, ::the_first_window_of_an_app_launched_since_start_flashes).
- Merge risk: reactor rewrite, PR 702.

<a id="br"></a>
### BR — Build, signing, release and test hygiene

<a id="br-01"></a>
**BR-01 · Local builds are signed with a real certificate, never ad-hoc, so the Accessibility grant survives rebuilds. The identity is the free account's Apple Development certificate (`2RTC9978WY`, team `S27FPHRRM2`).**
- Symptom: an ad-hoc build loses Accessibility on every rebuild, and rift exits 1 in a launchd respawn loop with a single line in `/tmp/rift_$USER.err.log` to explain it.
- Fixed: `eb38788`, `e7a94e5` (the paid team 8UR4G77744 was revoked on 2026-11-02); memory `codesign-with-developer-id`.
- Observe: `codesign -dv` shows TeamIdentifier `S27FPHRRM2` and Identifier `com.performave.rift-plus`.
- Coverage: manual.
- Merge risk: low.

<a id="br-02"></a>
**BR-02 · `just dev` swaps the build into whatever the formula installed, renaming it into place rather than copying over the running file. With the app ([BR-10](#br-10)) that is a fresh `Rift.app`, signed whole and renamed over the keg's; before it, the binaries in the keg and the fixed-path copy Homebrew's service ran (`/opt/homebrew/var/rift-plus/rift`). It then restarts whichever launchd job actually holds rift.**
- Symptom: the old rift went on serving after a "successful" deploy. Or the service pointed at a var copy that did not exist and never started (launchd status 78, empty logs).
- Fixed: `764f8db`, `0ffac25`; memory `just-dev-restarts-the-wrong-service`, `fixes-not-live-until-installed`.
- Observe: `pgrep -lf Rift.app/Contents/MacOS/rift` (before the app, `var/rift-plus/rift`), `rift --version`, and `ps -eo pid,lstart,comm | grep "[r]ift"` showing a start time after the swap.
- Coverage: manual; harness:build-release signing (`signing.just-dev-bundle-swap`).
- Merge risk: low.

<a id="br-03"></a>
**BR-03 · Pushing a `v*` tag builds a universal binary and signs it according to the `MACOS_SIGNING` variable (`adhoc` by default, `signed` now, `notarized` once there is a paid team again). The variable decides, not which secrets happen to be set. The workflow refuses a tag that disagrees with `Cargo.toml`, `Cargo.lock` or a `## [version]` section of the changelog, and lifts the release notes from `CHANGELOG.md` verbatim into a draft. Publishing the draft fires `tap.yml`.**
- Symptom: every release after plus.7 failed at Notarize. The revoked team's secrets are still set, and codesign signs with a revoked certificate without complaint.
- Fixed: `41540a1`, `4110cc6`; 0.5.10-plus.9.
- Coverage: manual (each release).
- Merge risk: the workflows a sync brings with it ([BR-06](#br-06)).

<a id="br-04"></a>
**BR-04 · The release runner stays on macos-26. It links SDK 26, and nothing rift draws depends on the Tahoe chrome the linked SDK picks (through the sdk field of `LC_BUILD_VERSION`). It also avoids pairing an Xcode older than its SDK, which makes the link of the osax payload fail on `arm64e.x1` tbd files.**
- Fixed: `25455c1`; memory `linked-sdk-gates-tahoe-appearance`, `arm64e-x1-toolchain-break`.
- Coverage: manual.
- Merge risk: low (upstream's release workflows are declined).

<a id="br-05"></a>
**BR-05 · The format gate judges only the fork's own changes. `just fmt` and `fmt-check` cover unpushed commits plus the working tree, pass `--skip-children`, and report how many files they checked. CI subtracts upstream's history (`--not --remotes=upstream`), skips merges and honours `(cherry picked from …)` trailers. Nobody runs `cargo fmt --all`.**
- Symptom: naming `src/lib.rs` reformatted the whole crate; the v0.5.5 sync flagged 37 files the fork never wrote; and `fmt-check` on a clean tree checked nothing and passed.
- Fixed: `a1336d6`, `a0ce72c`, `586f86d`, and `a4b0688` (formatting the lines a sync's hand edits left); memory `upstream-integration-cherry-pick-gate`, `just-fmt-formats-other-sessions-files`.
- Coverage: manual (CI).
- Merge risk: the v0.8.6 merge, whose hand-resolved hunks sit inside lines the gate will judge.

<a id="br-06"></a>
**BR-06 · The workflows a sync brings in are reviewed before pushing. Upstream's `docs.yml` is declined, the release checkout has a single `ref:`, and upstream's `tag.yml`, still present, auto-tags any push to main that changes `Cargo.toml`.**
- Symptom: after the v0.5.10 sync the release pipeline was rejected ("a workflow file issue", from two `ref:` keys that PyYAML had accepted), `docs.yml` failed on every push, and the sync's own version bump auto-created and pushed `v0.5.10-plus.1`.
- Fixed: `5a463ce`, `b5040d5`; "The workflows come too" in `docs/upstream-sync.md`.
- Coverage: manual (`git diff --name-status <base> HEAD -- .github/`).
- Merge risk: high, at every sync.

<a id="br-07"></a>
**BR-07 · The test suite never touches the live window server or Dock. Every SkyLight question answers inert under `cfg(test)` (`live_answer`), calls that act are stubbed, screen queries answer inert, and the scripting addition is mocked and records the commands it is sent.**
- Symptom: tests passed or failed depending on the developer's own desktop ids, CI aborted with SIGABRT in `SLSWindowManagementFallbackBridge`, and ten "machine-dependent" failures turned out to be tests acting on the real Dock.
- Fixed: `8bad3b4`, `fa89cb0`, `b23a9c1`, `358fb2d`, `86cb1a8`; memory `tests-read-live-window-server`, `space-window-list-unbacked-in-tests`.
- Observe: make `G_CONNECTION` panic under `cfg(test)` and run the suite. Zero panics means no test reaches SkyLight.
- Coverage: unit (the suite itself, on headless CI).
- Merge risk: high. Upstream tests arriving with the merge may query the live window server.

<a id="br-08"></a>
**BR-08 · Tests and release builds run one code path, with no `cfg(test)` algorithm splits, and a process-wide atomic that tests write is pinned by the tests that read it.**
- Fixed: `f82e80c`, and `8b872b3` (`focus_change_right_after_a_click_does_not_warp` was failing two runs in three when tests ran in parallel).
- Coverage: unit.
- Merge risk: reactor rewrite.

<a id="br-09"></a>
**BR-09 · The release profile ships unstripped, so crash reports symbolicate.**
- Fixed: 0.5.3-plus.1 (under Changed).
- Coverage: none.
- Merge risk: low, but watch for conflicts in the `Cargo.toml` profile.

<a id="br-10"></a>
**BR-10 · rift ships as `Rift.app` under the fork's own identifier, `com.performave.rift-plus`, never upstream's `git.acsandmann.rift`. macOS keys an app's Accessibility grant on its bundle id and designated requirement, where it keys a bare executable's on its path too, so the grant follows the app across Homebrew's per-version kegs and the formula's fixed-path copy is gone. The app is assembled by `scripts/bundle-app.sh` everywhere (release.yml, `just dev`, the formula's `--HEAD` build), which refuses a bundle whose `Info.plist` differs from the one any slice embeds, and is signed whole.**
- Decided: Eric, 2026-12-16, overturning the sync's decision 6 for the bundle (upstream's `92e086d3`) and keeping it for the identifier (`c4551653`). Switching from the bare layout costs the grant once, since macOS knew rift by path until then.
- Formula: installs either layout, so it can go out before the first release with the app; `tap.yml` moves only `version` and `sha256`.
- Coverage: harness:build-release (`workflows.archive`, `workflows.archive-bundle`, `signing.release_bundle`, `signing.bundle-*`). Not yet seen: a grant carried across a real `brew upgrade` between two app releases.
- Merge risk: release.yml and `src/sys/service.rs` are still the fork's own; upstream's service fixes from `92e086d3` (plist escaping, Nix symlinks, bootstrap/bootout) are not taken yet.

<a id="tr"></a>
### TR — Flight recorder and tracing

<a id="tr-01"></a>
**TR-01 · rift always records into a 32 MB in-memory ring. `rift execute trace dump <path>` writes it out after the fact, starting with a `Flight` line, and the replay loader refuses such a dump with a clear error.**
- Fixed: `eeb1562`; 0.5.3-plus.1; memory `rift-flight-recorder`.
- Observe: the ring's `ms` counts from process start and pauses while the Mac sleeps, while err.log is in UTC (memory `rift-log-clocks`). The ring covers somewhere between 25 minutes and two hours.
- Coverage: chaos (every failed scenario dumps to `~/rift-harness/traces/<scenario>.trace`, which `trace_acts` reads).
- Merge risk: reactor rewrite.

<a id="tr-02"></a>
**TR-02 · `Act` lines record what every thread did: tap events consumed and callbacks over 1 ms, AX notifications with their source and latency, raises, warps, drag silences and queries made off the reactor thread. Replay ignores them.**
- Fixed: `eeb1562`.
- Observe: an `Act … "src":"input","kind":"tap"` line just before an `Ev {"Command":…}` line means the command came from a real key press.
- Coverage: none of this vocabulary is pinned.
- Merge risk: input.rs, reactor rewrite.

<a id="tr-03"></a>
**TR-03 · Traces record the window server's appear and destroy events and its focus events instead of skipping them with `serde(skip)`, so native fullscreen and focus decisions can be seen after the fact.**
- Fixed: `2c3ed7f`, `eeb1562`; kept through the v0.5.10 merge (`a7b5469`).
- Coverage: unit:reactor::window_server_space_events_survive_the_recorder.
- Merge risk: reactor rewrite.

<a id="tr-04"></a>
**TR-04 · Named decision acts are what the harnesses observe. For the display record: `record_members`, `reconcile`, `pass_done`, `record_aftercare`, `record_give_up`, `record_revived`, `record_forget`, `litter_noted`, `litter_destroyed` and `display_churn_end`. For windows and layout: `fullscreen_slot`, `hidden_tile_untiled`, `native_tab`, `layout_skip`, `layout_stale_cache`, `resize_ignored_relocation` and `resize_ignored_after_display_change`. For sizes and drags: `refusal`, `refusal_pending`, `refusal_stale`, `refusal_untracked` and `modifier_drag_end`. There are also lines for the branch the frame-change gate took, what a drop resolved to, and why a screen refresh was buffered.**
- Fixed: `17d5f41`, `e64f5c3`, `89dffed`, `bab1168`, `ce2dd40`, `0ca69ec`, `8ae8487`, and the fixes that introduced each act.
- Coverage: chaos reads `fullscreen_slot` (native-fullscreen-across-churn) and `record_give_up` (busy-absence). Nothing pins the other names or their shapes.
- Merge risk: reactor rewrite.

<a id="tr-05"></a>
**TR-05 · `trace start` / `trace stop` record a replayable trace: the config (as JSON), the engine snapshot, the window store and the transaction state, then every event, every out-of-band answer and every frame written. `cargo test` replays everything in `tests/traces/` against five invariants: no write to a window the user is dragging, no empty frame, one tree per window, no window bounced between displays by rift on its own, and floats moved only on a command or to finish a drop. Replay is open-loop, and stops judging at the first divergence.**
- Fixed: `3646b88`, `17d5f41` (`RIFT_REPLAY_WATCH=<idx>`), and `53cfe9e` (the harness confined to tests); memory `rift-trace-harness-open-loop`.
- Coverage: unit:replay::recorded_traces_replay_cleanly over the seven fixtures (abuse, clamshell, the two seam_drops traces, user_altdrag2, user_float, xdrag3). Every drag fixture diverges within seconds, so each one proves only its first drop. unit:replay::a_trace_started_mid_session_replays_from_the_reactors_own_state records a trace mid-session on the merged build and replays it with no divergence (the header written against the reactor's store, the store, transaction and inventory headers, the launches at the windows' frames).
- Merge risk: reactor rewrite. A rewritten reactor diverges at its first write, so the fixtures must be recorded again.

<a id="tr-06"></a>
**TR-06 · Old traces keep loading. New fields carry serde defaults (`last` on drag reports), a missing inventory token is filled in from the replayed reactor, and mouse state is answered through `trace::observe`, which is why upstream's direct HID read was declined.**
- Fixed: `bab1168`, `36ce2e0`, `a7b5469`.
- Coverage: unit:replay::recorded_traces_replay_cleanly; harness:trace-golden, whose 19 traces were all recorded by the fork and all load on the merged build through `replay.rs`'s `LegacyReader` (docs/tracing.md, "Traces from before the merge").
- Merge risk: input.rs, reactor rewrite.

<a id="tr-07"></a>
**TR-07 · The default log filter is `rift_wm=info`, and the decisions a diagnosis needs are logged at info: the ways a modifier drag can fail to start, changes of space activation, and (at warn) a desktop whose tree could not be restored.**
- Fixed: `3646b88`, `a44182c`, `4dbdda6`, `b318ba9`, `47717ef`.
- Coverage: none.
- Merge risk: reactor rewrite.

---

## Known false failures and dead ends

Read this list before chasing a failure. Each item looked like a rift bug and
was not, or was a theory that cost time and was retracted.

### Harness false failures

- **`space: null` with `active_space_ids: []` is native fullscreen**, not a lost display. Apps restore fullscreen across relaunches and reboots, and bringing another app to the front hides the state without clearing it. That is why `clear_native_fullscreen` runs unconditionally (`ec7308f`, `5c97bbe`; memory `fullscreen-space-reads-as-lost-display`).
- **A locked screen reports zero screens** while rift holds its last snapshot ([DC-51](#dc-51)).
- **Stale frames on hidden desktops**, the largest source of false failures: rift does not arrange a desktop nobody is showing ([LE-16](#le-16); `365bde1`).
- **App minimum sizes.** Eight windows in a bsp spiral push slots below TextEdit's floor, and Safari's floor is 574 px; Calculator and Chess will not grow at all. Use four or five windows that resize freely (memory `app-min-size-fakes-tiling-bugs`).
- **rift's own ratio clamp.** bsp clamps every split ratio to [0.05, 0.95], which is a 124 px floor on a 2494 px display; a resize stopping there is the clamp, not an app (`0b386a1`, `8339813`).
- **A split ratio saved in `layout.ron`.** A `ratio:0.95` survives reboots and fails every geometry scenario on overlap; `rift execute layout balance` resets it (`dfaa25a`).
- **The guest display follows the host's VM window.** It has come back 1216 and 1443 px wide, too narrow for five windows' minimums. Check `query displays` and `dtool modes` first (memory `vm-guest-display-follows-host-window`).
- **Desktop ids renumber across a churn as a matter of course.** Compare who shares a desktop with whom, never the raw ids (`5c97bbe`).
- **Overlap in the middle of a churn**, under about 0.7 s, is expected ([DC-56](#dc-56)).
- **Modes working as designed:** a window coming back floating under `float`; a departed display's desktop with no layout; a visible frame smaller than the display by exactly the menu bar and the Dock.
- **CLI traps:**
  - unfiltered `query windows` answers for one display's shown desktop only;
  - `window focus` needs `--window-id '{"pid":P,"idx":I}'`, and with `--window-server-id` alone it exits 2;
  - `rift-cli displays` without the `query` subcommand returns empty rather than failing;
  - an old `rift-cli` against a new rift gets empty answers with no error (`3d5e9e0`; memory `vm-chaos-harness-mechanics`).
- **`docs/vm-harness.md` says `space create` acts on the display owning the menu bar.** It has acted on the display under the pointer since `d5e5a85` (`97c1b01`; [SP-08](#sp-08)).
- **`space switch-to N` is a global index** ([SP-07](#sp-07)).
- **`toggle-stack` does nothing in bsp** and acts on the selected container. `role == "stack"` is master-stack's secondary column; only a `layout_kind` ending in `_stack` is a stack (memory `churn-breaks-stacks-and-flashes-overlap`).
- **Stale LaunchAgents re-run harness jobs at login,** and two `vm-ab` runs can race on the single guest (`cae673b`, `1759702`).
- **A bare `rift` in the guest's `run_on_start`** made every scripting-addition reload fail after a Dock crash, invalidating whole batteries (memory `sa-reload-path-invalidated-batteries`).
- **The battery's noise floor is about two scenarios.** Judge a build only against a control run in the same sitting, and read the cells, not the count (`91b25de`, `0f3e5f2`; memory `vm-ab-needs-a-controlled-baseline`, `vm-battery-isolation`, `real-world-display-scenarios-noise`).
- **Real-world scenario pitfalls:**
  - Safari reopens windows on hidden desktops after a relaunch;
  - macOS remembers each monitor's arrangement;
  - load on the host slows the guest by 30 to 50%;
  - `dtool setmain` configures permanently;
  - mirroring a virtual display takes all of the guest's displays down (`a180f91`).
- **Do not bulk-destroy leaked desktops** with `space switch-to` plus `space destroy`, and do not send hundreds of destroys over the addition's socket: 306 in a row crashed Dock (`589bae2`).
- **The flight recorder is a ring.** Slice a dump by timestamp, not by line index (`5c97bbe`).
- **Synthetic CGEvent drags posted with modifier flags latch the synthetic modifier state.** Post explicit `FlagsChanged` events before and after (`docs/tracing.md`).
- **`osascript` hangs inside a LaunchAgent** whatever TCC grants. Use `dtool fullscreen` and `dtool key` instead (memory `driving-native-fullscreen-in-guest`).
- **`scripts/space-move-test.py` calls `execute window move-to-space`, which the CLI does not have** (the command is `space move-window <index>`), and its PASS condition can be met without any move. Treat the script as broken (found reading it on 2026-11-22).
- **A fix is not live until it is installed.** Check `rift --version`, and that the pid turned over (memory `fixes-not-live-until-installed`, `just-dev-restarts-the-wrong-service`).
- **Tooling traps:**
  - bare `gh` in this checkout resolves to upstream, so pass `--repo performave/rift-plus`;
  - `just fmt` formats other sessions' dirty files and reads only uncommitted changes;
  - quoted hashes go stale after `git resign` (memory `gh-resolves-to-upstream`, `just-fmt-formats-other-sessions-files`, `git-resign-stales-quoted-hashes`).
- **Tests that read the live window server**, and `space_window_list_for_connection`, which has no test backing, so every desktop looks empty under test ([BR-07](#br-07)).
- **Dead hotkeys while the CLI works** means another event tap won the chain ([IN-02](#in-02)).
- **"This app won't tile" is usually one of four rift states**, not the app: a deactivated desktop ([SP-11](#sp-11)), an app rift never adopted ([WL-11](#wl-11)), a window in limbo ([WL-13](#wl-13)), or a non-standard window without a `manage` rule ([WL-03](#wl-03)).
- **A restart that clears a ghost proves nothing**, because `layout.ron` persists ghosts ([PE-07](#pe-07)).
- **A clean trace replay proves the fix only up to the first divergence** (memory `rift-trace-harness-open-loop`).

### Retracted findings and reverted fixes

- **"Churn strands windows off screen"** was retracted: it was stale frames on hidden desktops, and the `setmain` variant measured clean too (`80317f7`, `21b371b`; memory `churn-strands-windows-offscreen`).
- **"A churn rebuilds the tree in insertion order"** was the wrong theory, and its fix never fired and was reverted (`e7ab5ac`). The real cause was a stale tree kept per screen size ([LE-03](#le-03)).
- **Guarding the spaces remap against targets another display listed** (`72f0669`, `6578688`) regressed the battery and was reverted (`35f7181`, `0aacb9a`). The commute bug it targeted, windows coming back floating after the home monitor is unplugged, is still open (memory `remap-guard-regression`).
- **The first destroy-landing guard** refused remaps onto any listed desktop and scored 5 of 17 against 10. `8ad0377` replaced it ([SP-06](#sp-06)).
- **"Treat a window the window server cannot describe as destroyed"** (`95e0969`) rested on a wrong premise, since `SLSWindowQuery` still reports closed windows, and was reverted (`2610e6f`).
- **Letting a drag ask for less than an app's declared minimum** (`e138bc4`, `cc1ae40`) was reverted twice (`826a0c1`, `04d4ad3`) because it made windows overlap. The "dead zone" at a window's size limits was withdrawn: it was the app's own floor (`1b2a412`, `b8a51fd`).
- **"Runaway against the drag"** was animation frames settling, and the "sixteen reversals" were an artefact of pairing requests with arranges by timestamp (`41a8028`, `89dffed`).
- **Putting a relocated window back at once** (`d15c8f9`) threw windows onto the other display and was reverted (`4851a76`).
- **The `forget_space` leak fix** treated a symptom `64ac8a5` had already removed; the slotmap-panic fix that came with it is still needed (`e2a3db2`).
- **Inconsistent per-display space lists cannot happen,** because `CGSCopyManagedDisplaySpaces` answers for every display in one call (`8d38bf8`).
- **The "2 versus 5" matrix reading and an apparent 6-to-4 regression were noise** (`0f3e5f2`, `91b25de`).
- **Mission Control's black wallpaper is macOS, not rift,** and removing the ANIM_TIME patch does not help (memory `mission-control-black-wallpaper-not-rift`).
- **ANIM_TIME is the duration of a programmatic jump, not the trackpad spring.** The spring has no constant to patch, which is why `space_switch_animation` hooks the step routine instead (memory `dock-space-switch-animation-internals`).
- **`RefocusState::Pending` was not the path behind the Dock-activation bug** (memory `dock-activation-space-switch-steals-focus`).
- **The DesktopId refactor is on hold.** Its marginal value dropped after `936ec54`, and it should be funded only if a live trace shows it is still needed (memory `spaceid-as-unstable-anchor`).
- **"The drop overlay is at risk from an old CI runner"** was wrong: `NSGlassEffectView` is exempt from the linked-SDK gate (memory `linked-sdk-gates-tahoe-appearance`).
- **A link failure in the osax payload on a macOS 27 SDK** is the toolchain (`arm64e.x1`), not the payload (memory `arm64e-x1-toolchain-break`).
- **The mid-drag seam vibration with Warp** reproduces with rift stopped (memory `macos-seam-straddle-relocation`).
- **DockDoor Pro's hide was never verified,** because its ⌥H collides with rift's Alt+H (memory `dockdoor-pro-third-party-dock`).
- **Still open (`docs/known-issues.md`):** dragging a desktop between displays in Mission Control feels imprecise. The flight recorder shows rift passing every event through untouched.

### Platform facts the harnesses must assume

- **Unplug and replug.** The WindowServer, not Dock, merges and destroys desktops at an unplug. An LG unplug keeps the LG's desktop ids and destroys the laptop's own desktop, and each replug mints the laptop a new one (memory `unplug-space-id-churn`).
- **Lid close.** With an external display attached, closing the lid reports a pseudo managed display (`78D9F424-…`) holding every desktop, and `display_set_changed` stays false until wake.
- **macOS 27.** It reaps desktops 3 to 11 s after a reconfiguration. It keeps its own restoration table, `SpacesDisplayConfiguration` in `com.apple.spaces` (`ManagedSpaceAssignments`, `ManagedSpaceOrdering`, and one `Collapsed Space` per absent display); rift reads none of it (memory `macos27-reaps-desktops-and-owns-restoration`).
- **macOS moves windows on its own.** It relocates remembered windows about 100 ms before rift hears of a plug, and relocates a window moved programmatically across the display seam; window-server drags are exempt.
- **Display UUIDs are unstable too:** four UUIDs for two panels in one day.
- **Timing.**
  - On a desktop switch, the order-in precedes `SpaceStateChanged` by about 30 ms.
  - An attach settles in 0.3 to 0.7 s and a detach in 0.7 to 1.2 s, so poll and never sleep a fixed time.
- **Virtual displays.**
  - `CGVirtualDisplay` works inside the VZ guest, despite VZ's one-display cap, and a display lives as long as its owning process.
  - Never change a virtual display's mode.
  - Every new display identity leaks a permanent ICC profile, so reuse a fixed few (memory `vz-guest-can-hotplug-virtual-display`, `display-churn-simulation-toolkit`).
- **What needs the scripting addition.** Switching desktops works without privileges, though Dock's own idea of the current desktop goes stale. Moving windows between desktops and creating or destroying desktops need code inside Dock (memory `macos26-unprivileged-space-apis`).
- **On 27.2, Mission Control lives in WindowManager.app.**
- **Native tabs and fullscreen.** Each native tab is its own window-server window at one frame, and apps restore their own fullscreen state across a relaunch and a reboot.

---

## Behaviour surface inventory

This enumerates the surface from the code, not from history, so that
characterisation harnesses can cover the whole of it. "Tested" comes from a
name search of the test code under `src/` and `crates/` and of `scripts/` on
2026-11-22:

- **U**: a unit test reaches the handler or the layout operation behind it;
- **V**: a VM script (`chaos.py`, `handson.py` or a `scripts/*-test.py`) drives it;
- **–**: neither was found.

A mark means something reaches the item, not that its behaviour is pinned.

### Commands

`rift` itself (`src/bin/rift.rs`, `src/sys/service.rs`, `src/sys/osax.rs`):

| Command | Arguments | Tested |
| --- | --- | --- |
| `rift` (runs the window manager) | `--one`, `--default-disable`, `--no-animate`, `--validate`, `--restore`, `--record <path>`, `--config <path>` | `--one` and `--default-disable` U (activation policy tests); the rest – |
| `rift --version` | | V (`vm-deploy` checks it) |
| `rift service` | `install`, `uninstall`, `start`, `stop`, `restart` | `install` U (plist path only); the rest – |
| `rift sa` | `status`, `load`, `install`, `uninstall`, `install-sudoers`, `uninstall-sudoers` | `status` V, `load` V, `install` U (paths), `install-sudoers` U (pin parsing); the rest – |
| `rift status` | `--json` | U |

`rift query` (`src/cli.rs` `QueryCommands`):

| Command | Arguments | Tested |
| --- | --- | --- |
| `query workspaces` | `--space-id` | U, V |
| `query windows` | `--space-id` | U (shape), V |
| `query displays` | | U (shape), V |
| `query window` | `<window_id>` | – |
| `query applications` | | – |
| `query layout` | `--space-id`, `--workspace-id` | U, V |
| `query workspace-layout` | `--space-id`, `--workspace-id` | – |
| `query metrics` | | U (status summary) |

`rift execute` (`ExecuteCommands`; protocol in `crates/rift-protocol/src/commands.rs`):

| Group | Subcommand and arguments | Tested |
| --- | --- | --- |
| `window` | `next`, `prev` | U |
| | `focus [<dir>] [--window-id <json> [--window-server-id <id>]]` | U, V |
| | `toggle-float` | U, V |
| | `toggle-fullscreen` | U, V |
| | `toggle-fullscreen-within-gaps` | U |
| | `resize-grow [--orientation horizontal/vertical/smart]`, `resize-shrink [--orientation …]` | U |
| | `resize-by <amount>` | U |
| | `close [--window-id <wsid>]` | – |
| `workspace` | `next [skip_empty]`, `prev [skip_empty]` | U |
| | `switch <n>`, `move-window <n> [--follow] [window_id]`, `create` | U |
| | `destroy`, `last` | – |
| | `toggle-layout <mode…>` | U |
| | `set-layout [--workspace-id <n>] <mode>` | U, V |
| `layout` | `ascend` | U, V |
| | `descend`, `move-node <dir>`, `join-window <dir>`, `consume-or-expel-window <dir>`, `toggle-orientation`, `unjoin` | U (layout systems) |
| | `toggle-stack` | U, V |
| | `balance` | U, V |
| | `next-window`, `prev-window` | U |
| | `rotate <90/180/270>`, `mirror <x/y>` | U (bsp only) |
| | `toggle-focus-float` | – |
| | `adjust-master-ratio <d>`, `adjust-master-count <d>`, `promote-to-master`, `swap-master-stack` | – |
| | `swap-windows <a> <b>` | U, V |
| | `scroll-strip <delta>`, `snap-strip`, `center-selection` | U (scrolling system) |
| `config` | `set-animate`, `set-animation-duration`, `set-animation-fps`, `set-animation-easing`, `set-mouse-follows-focus`, `set-mouse-hides-on-focus`, `set-focus-follows-mouse`, `set-stack-offset`, `set-stack-default-orientation`, `set-outer-gaps <t l b r>`, `set-inner-gaps <h v>`, `set-workspace-names <names…>` | `set-animate` U; the rest – |
| | `set <dot.path> <json>` | – |
| | `get`, `reload` | U |
| | `save` | – |
| `mission-control` | `show-all`, `show-current`, `dismiss` | – |
| `display` | `focus [--direction/--index/--uuid]` | U |
| | `move-mouse-to-index <i>`, `move-mouse-to-uuid <uuid>` | – |
| | `move-window [--direction/--index/--uuid] [--window-id <idx>]` | U, V |
| `space` | `toggle-activated` | U |
| | `switch-to <n>` | U, V |
| | `move-window <n> [--follow]`, `create`, `destroy` | U, V |
| | `restore-departure` | U |
| | `switch <dir>` | V |
| top level | `save-and-exit`, `debug`, `serialize`, `show-timing`, `toggle-space-activated` (deprecated) | – |
| | `save-layout <path>` or `--master` | U (engine save only) |
| | `load-layout <path>` or `--master` `[--scope workspace/space]` | U |
| | `trace start <path>`, `trace stop` | – |
| | `trace dump <path>` | V |

`rift subscribe` (`SubscribeCommands`):

| Command | Arguments | Tested |
| --- | --- | --- |
| `subscribe mach` | `<event>` | U (event kinds and wire shape only) |
| `subscribe cli` | `--event <kind> --command <cmd> [--args …]` | – |
| `unsub-mach`, `unsub-cli` | `<event>` | – |
| `list-cli` | | – |

`move_workspace_to_display` (with `wrap_around`) can be reached only from a
hotkey or raw IPC: the CLI has no subcommand for it. Its unit test is upstream's
`moving_workspace_to_display_preserves_workspace_ordinal_and_follows_it`.

### Hotkey actions

These are the `[keys]` values the config accepts (`WmCmd`,
`ConfiguredLayoutCommand`, `LayoutCommand` and `ReactorCommand`, in snake
case). The developer's config binds the ones marked ●. Behaviour coverage is
that of the matching command above. `config` tests cover parsing, and
`hotkey` tests cover key round trips.

- **WM:**
  - `toggle_space_activated` ●
  - `exec` ● (string or array)
  - `reload_config`
  - `next_workspace`, `prev_workspace` (optional skip-empty)
  - `switch_to_workspace`
  - `move_window_to_workspace` (n, "next" or "prev", or `{workspace, follow, window_id}`)
  - `create_workspace`, `destroy_workspace`, `switch_to_last_workspace`
  - `show_mission_control_all`, `show_mission_control_current`, `dismiss_mission_control`
  - `close_window` (optional `window_server_id`)
- **Layout:**
  - `next_window` ●, `prev_window` ●
  - `move_focus` ●, `move_node` ●
  - `ascend`, `descend`
  - `join_window`, `consume_or_expel_window`, `unjoin_windows`
  - `toggle_stack` ●, `toggle_orientation` ●
  - `balance` ●, `rotate` ●, `mirror` ●
  - `toggle_focus_floating` ●
  - `toggle_window_floating` ● (with optional `{center, size}`)
  - `toggle_fullscreen` ●, `toggle_fullscreen_within_gaps` ●
  - `resize_window_grow` ●, `resize_window_shrink` ● (optional orientation), `resize_window_by`
  - `scroll_strip`, `snap_strip`, `center_selection`
  - `set_workspace_layout` ●, `toggle_workspace_layout` ●
  - `swap_windows`
  - `adjust_master_ratio`, `adjust_master_count`, `promote_to_master`, `swap_master_stack`
- **Reactor:**
  - `switch_space` ●, `switch_to_space` ●
  - `move_window_to_space` ●, `create_space` ●, `destroy_space` ●
  - `restore_departure_layout`
  - `focus_window`, `focus_display` ●
  - `move_mouse_to_display`, `move_window_to_display`, `move_workspace_to_display`
  - `debug`, `serialize`, `save_and_exit`

### IPC subscribe events

`EventKind` and `RiftEvent` in `crates/rift-protocol/src/events.rs`. Every
payload carries `space_id` and `display_uuid`; most also carry the workspace's
id, index and name.

| Event | Payload beyond the workspace fields | Tested |
| --- | --- | --- |
| `workspace_changed` | – | – |
| `windows_changed` | `windows` (ids) | – |
| `window_title_changed` | `window_id`, `previous_title`, `new_title` | – |
| `focused_window_changed` | `window_id` | – |
| `stacks_changed` | `stacks`, `active_workspace_has_fullscreen` | – |
| `layout_changed` | `layout` (`LayoutStateData`) | U (typed kind and wire shape) |
| `selection_changed` | `layout` | U (typed kind) |
| `*` | everything | – |

No VM script subscribes, so nothing checks end to end that an event fires.
`subscribe cli` also exports the `RIFT_*` environment variables documented in
`rift.default.toml`.

### Config keys

These are the keys `rift.default.toml` documents. **Dev** marks a key the
developer's `~/.config/rift/config.toml` sets, with its value when that differs
from the default. **Tested** uses the marks above.

| Section | Key (default) | Dev | Tested |
| --- | --- | --- | --- |
| `[settings]` | `animate` (false), `animation_duration` (0.3), `animation_fps` (100) | `animate` ✓ | U (animation) |
| | `default_disable` (true when omitted) | false | U |
| | `focus_follows_mouse` (true) | false | U |
| | `mouse_follows_focus` (true) | ✓ | U |
| | `mouse_hides_on_focus` (true) | false | U |
| | `focus_follows_mouse_disable_hotkey` (unset) | – | – |
| | `auto_focus_blacklist` ([]) | ✓ | – |
| | `mouse_follows_focus_blacklist` ([]) | CleanShot X | – |
| | `restore_display_layouts` (true) | ✓ | U |
| | `displaced_windows` ("spaces") | ✓ | U, V (matrix) |
| | `space_target` ("pointer") | – | U |
| | `run_on_start` ([]) | `sudo rift sa load` | U (supervisor) |
| | `hot_reload` (true) | ✓ | V (chaos relies on it) |
| `[settings.mouse]` | `modifier` (unset), `action1` / `action2` ("none") | Cmd + Alt, move / resize | U (parse), V (handson) |
| `[settings.layout_restore]` | `on_start` (false), `max_age_secs` (120), `autosave_secs` (60) | `on_start = true` | U |
| `[settings.layout]` | `mode` ("traditional") | bsp | U |
| | `window_insertion_point` ("next_to_selection") | ✓ | U |
| | `external_docks` (["com.ejbills.DockDoorPro"]) | [] | U |
| `[settings.layout.traditional]` | `equalize_nodes` (true) | ✓ | U |
| `[settings.layout.master_stack]` | `master_ratio`, `master_count`, `master_side`, `new_window_placement`, `master_arrangement`, `stack_arrangement` | – | U |
| `[settings.layout.scrolling]` | `column_width_ratio`, `min_column_width_ratio`, `max_column_width_ratio`, `alignment`, `focus_navigation_style`, `animate` | – | U |
| `[settings.layout.scrolling.gestures]` | `enabled`, `invert_horizontal`, `fingers`, `propagate_to_workspace_swipe` | – | U (input) |
| `[settings.layout.stack]` | `stack_offset` (40), `default_orientation` ("perpendicular") | 0.0, ✓ | U |
| `[settings.layout.gaps]` | `outer.{top,left,bottom,right}`, `inner.{horizontal,vertical}`, `per_display` | 5 each | U (outer and inner; `per_display` –) |
| `[settings.ui.menu_bar]` | `enabled` (false), `show_empty`, `mode`, `active_label`, `display_style`, `layout_folder` | `enabled` ✓ | U |
| `[settings.ui.tile_halo]` | `enabled` (false), `on_float`, `on_open`, `grow`, `thickness`, `corner_radius`, `duration_ms`, `tile_color`, `float_color`, `stack_depth` | enabled | U |
| `[settings.ui.stack_line]` | `enabled` (false), `hover`, `horiz_placement`, `vert_placement`, `thickness`, `spacing` | `enabled` ✓ | U |
| `[settings.ui.mission_control]` | `enabled` (false), `fade_enabled`, `fade_duration_ms` | `enabled` ✓ | U (capture batching only) |
| `[settings.gestures]` | `enabled` (false), `consume_dock_swipe`, `invert_horizontal_swipe`, `swipe_vertical_tolerance`, `skip_empty`, `fingers`, `distance_pct`, `haptics_enabled`, `haptic_pattern` | `enabled` ✓ | U (input) |
| `[settings.window_snapping]` | `drag_swap_fraction` (0.3) | ✓ | U (drag_swap) |
| `[virtual_workspaces]` | `enabled` (true) | ✓ | – |
| | `default_workspace_count` (4) | 1 | U |
| | `auto_assign_windows` (true) | ✓ | U |
| | `preserve_focus_per_workspace` (true) | ✓ | U |
| | `workspace_auto_back_and_forth` (false) | ✓ | – |
| | `prevent_wrapping` (false) | ✓ | U |
| | `reapply_app_rules_on_title_change` (false) | ✓ | U |
| | `workspace_rules` ([]) | ✓ | U |
| | `default_workspace` (0) | – | U |
| | `workspace_names` | ["1"] | U |
| | `app_rules`: `app_id`, `app_name`, `title_regex`, `title_substring`, `ax_role`, `ax_subrole`, `workspace`, `floating`, `position`, `size`, `focus`, `manage`, `only_first_window` | `app_id`, `ax_role`, `ax_subrole`, `floating`, `manage`, `only_first_window` | U |
| `[modifier_combinations]` | any name | `sa`, `ca` | U |
| `[keys]` | see Hotkey actions | ✓ | U (parse) |

The code also accepts these keys, which `rift.default.toml` does not document.
Most of them are fork features, and the developer relies on several:

| Key (default) | Dev | Tested |
| --- | --- | --- |
| `settings.space_switch_method` ("gesture"; also "auto", "scripting_addition") | auto | U (verdict) |
| `settings.space_switch_animation.{enabled (false), duration_ms (250), easing}` | on, 200, apple-default | – |
| `settings.animation_easing` | – | – |
| `settings.mouse.takeover_float_drags` (false) | – | – |
| `settings.mouse.edge_resize` (false), `settings.mouse.edge_grab_px` (8) | – | V (handson) |
| `settings.layout.directional_focus_skips_floating` (false) | true | – |
| `settings.layout.move_across_displays` (true) | false | – |
| `settings.layout.bsp.window_insertion_point` | – | – |
| `settings.ui.drop_overlay.{enabled (false), corner_radius (10), clear_style (false), tint, follow_rate (0.35)}` | on, 12, true, 0.35 | U (follow rate) |
| `settings.layout.scrolling.gestures.{vertical_tolerance, distance_pct, workspace_switch_threshold}` | – | U (input) |

### Layout systems and operations

The six modes are `traditional`, `bsp`, `stack`, `master_stack`, `scrolling`
and `floating` (`src/layout_engine/systems/`). `stack`, `master_stack` and
`floating` wrap a traditional tree and forward some operations to it. In the
table:

- **own** means the system implements the operation itself;
- **trad** means it forwards to the traditional tree;
- **no-op** means the operation does nothing in that system;
- **(U)** means a unit test exercises the operation for that system.

| Operation (command) | traditional | bsp | stack | master_stack | scrolling | floating |
| --- | --- | --- | --- | --- | --- | --- |
| directional focus (`move_focus`) | own (U) | own (U) | trad | trad | own (U) | own (U) |
| `ascend` / `descend` | own (U) | own | trad | trad | own (U) | trad |
| `move_node` (`move_selection`) | own (U) | own | own | own (U) | own (U) | own |
| `swap_windows` | own | own | trad | trad | own | trad |
| resize grow / shrink / by | own (U) | own (U) | no-op (U) | own (U) | own (U) | own |
| edge or boundary drag (`on_window_resized`, bsp `move_edge_to`) | own (U) | own (U) | trad | trad | own | own |
| `join_window` | own (U) | own | no-op (U) | own | own | own |
| `consume_or_expel_window` | own (U) | own | default (join / unjoin) | default | own (U) | own |
| `unjoin_windows` | own (U) | own | no-op (U) | own | own | own |
| `toggle_stack` (`apply_stacking_to_parent_of_selection`) | own (U) | no-op | own (U, stays stacked) | own | own | own |
| `toggle_orientation` | own (U) | own | own | own | a stacked column only | own |
| `balance` (`rebalance`) | own (U) | own (U) | no-op (U) | own | no-op | no-op |
| `rotate` / `mirror` | own | own (U) | no-op | no-op | no-op | no-op |
| drop on an edge to split (`insert_window_next_to`) | no | own (U) | no | no | no | no |
| fullscreen, and fullscreen within gaps | own (U) | own (U) | trad (U) | trad | own | trad |
| stack cycle (`next_window` / `prev_window`) | engine (U) | nothing to cycle | engine | engine | engine | engine (U) |
| master operations (`adjust_master_*`, `promote_to_master`, `swap_master_stack`) | – | – | – | own | – | – |
| strip operations (`scroll_strip`, `snap_strip`, `center_selection`) | – | – | – | – | own (U) | – |
| float toggle | engine (U) | engine (U) | engine | engine | engine | a rule is a no-op ([LE-15](#le-15)) |

### Window admission

A window is admitted when all of these hold (`refresh_heuristic` in
`src/actor/reactor/utils.rs`; U: admission, `it_ignores_windows_on_nonzero_layers`):

- it is not minimized (U);
- its AX role is `AXWindow` and its subrole `AXStandardWindow`;
- it is a root window, with no window-server parent;
- it is on layer 0 (U), not sticky, and at `NSNormalWindowLevel`.

An app rule overrides the result in either direction: `manage = false` ignores
the window entirely, and `manage = true` admits it. `manage` takes effect when
a window is discovered, not on a config reload ([WL-03](#wl-03); –).
Rules match on `app_id`, `app_name`, `title_regex`, `title_substring`,
`ax_role` and `ax_subrole` (U: app_rules, config validation).
`only_first_window` narrows when a rule applies (U). A rule's floating choice
is applied when a window is discovered and again whenever its space activates,
and a manual toggle outranks it ([WL-05](#wl-05); U). A rejected window is re-judged when it
comes to the front ([WL-02](#wl-02); –). An already-admitted window keeps its
place through a subrole flip while it is still a root `AXWindow`
([WL-04](#wl-04); U). Focus on a child window is credited to its parent
([FO-14](#fo-14); U). The VM battery tests none of this, and its two apps,
TextEdit and Safari, are standard windows.

### Restore modes for displaced windows

| Mode | What happens while the display is away | At the return | Tested |
| --- | --- | --- | --- |
| `displaced_windows = "spaces"` (default) | windows stay on their own desktops; the survivor gets stand-ins for its destroyed desktops; the record is taken from the pre-churn snapshot | one pass: pairing, desktops and windows sent back, trees restored, made and minted desktops retired, aftercare | U (`display_archive`, 62 tests), V (every churn scenario; `matrix`) |
| `"float"` | windows float over the survivor, whose tree is untouched | archived layout restored onto the returning display | U, V (`matrix`) |
| `"tile"` | windows join the survivor's tree as one cluster | as for float | U, V (`matrix`) |
| `restore_display_layouts = false` | upstream's behaviour | nothing is restored | U |

The arrival record ([DC-32](#dc-32)) and the given-up revival
([DC-18](#dc-18)) exist only in `spaces` mode. A record scenario run in `float`
or `tile` therefore passes vacuously.

---

## Coverage gaps

### Entries with coverage `none` or `manual`

Ranked by how much fork work sits behind them: the number of fork commits
cited, plus the memory notes and changelog entries.

1. **Fast resize against a slow app.** [DR-21](#dr-21) has six fixes, three
   instrumentation commits and its own harness tooling (`laggyapp`, `mtool spam`
   and `thrash`), but only standalone scripts check it.
2. **The scripting addition's behaviour inside Dock.** [SA-12](#sa-12) (27.2),
   [SA-04](#sa-04) (Dock crash on a forgotten space), [SA-06](#sa-06) (Dock
   visibility), [SA-07](#sa-07) (the swipe animation hook), [SA-09](#sa-09)
   (`sa load` re-applying settings) and [SA-03](#sa-03) (ad-hoc signing only).
   That is about eight commits, and they are re-broken by every macOS point
   release.
3. **Build, install and release.** [BR-01](#br-01)–[BR-06](#br-06),
   [BR-09](#br-09) and [BR-10](#br-10) cover about fifteen commits. This is the area that silently
   ran the wrong binary, lost Accessibility, broke the release pipeline and
   auto-tagged.
4. **The observability vocabulary.** [TR-02](#tr-02), [TR-04](#tr-04) and
   [TR-07](#tr-07), about ten commits. Every other harness reads these acts, so
   a rename in the reactor rewrite blinds them all without failing anything.
5. **Merge resolutions that nearly regressed last time,** caught only by
   reading the resolution: [IC-12](#ic-12) (the layout broadcast flag) and
   [FO-17](#fo-17) (`move_across_displays` and
   `directional_focus_skips_floating`, both of which the developer's config
   sets away from their defaults).
6. **Window admission paths.** [WL-02](#wl-02) (re-judging a rejected window),
   [WL-03](#wl-03) (`manage` rules apply only at discovery) and
   [WL-07](#wl-07) (closing an ordered-out window).
7. **Overlay robustness.** [UI-03](#ui-03) (`isVisible` instead of a latch),
   [UI-04](#ui-04) (`NSGlassEffectView` missing) and [UI-05](#ui-05) (tint).
8. **The warp blacklist.** [FO-12](#fo-12) has three commits, and the
   developer's config uses it.
9. **Behaviour the harnesses themselves rely on.** [IC-10](#ic-10) (how queries
   are scoped) and [IC-11](#ic-11) (`config set` and the panel rebuild). If
   either changes, the harnesses' own readings go wrong.
10. **Pointer edge cases.** [DR-13](#dr-13) (`takeover_float_drags`) and
    [DR-25](#dr-25) (a press on an untracked surface).
11. **Space and workspace commands.** [SP-09](#sp-09) (`create_space` next to
    the active desktop) and [SP-14](#sp-14) (`workspace destroy`).
12. **Single points.** [IN-02](#in-02) (tap-chain theft), [LE-19](#le-19) (Dock
    orientation) and [IC-04](#ic-04) (the service identity; only partly unit
    tested).
13. **Host-only checks and untested commands.** [DC-57](#dc-57) (`just
    churn`) runs only on the host, where it moves the user's own windows. From
    the inventory, `subscribe cli`, `unsub-*`, `list-cli`, `query window` and
    `query applications` have no test at all.

### Unit-tested only, never exercised live by any harness

All of these pass their unit tests against a mocked window server, but no
recorded trace or VM scenario has shown the fix holding live:

- the lid and pseudo-display cases ([DC-07](#dc-07), [DC-21](#dc-21));
- an unplug slept through ([DC-09](#dc-09));
- a stand-in destroyed while a display is away ([DC-11](#dc-11));
- the macOS 27 reaper guard ([DC-14](#dc-14));
- the lock-screen standby cycle ([DC-51](#dc-51));
- user edits while a display is away ([DC-53](#dc-53));
- a desktop replaced during sleep ([SP-03](#sp-03));
- Preview's half-closed window ([WL-08](#wl-08)), native tabs ([WL-09](#wl-09)),
  the ghost rule ([WL-10](#wl-10)) and adoption after a relaunch
  ([WL-11](#wl-11));
- the Dock-activation race ([FO-01](#fo-01));
- the SA verdict under a fullscreen game ([SA-05](#sa-05)).

### Open, not guaranteed, but a harness should be able to see them

- Commute: unplug the main monitor while macOS hands the laptop one of the
  monitor's desktops, and windows come back floating (memory
  `remap-guard-regression`).
- Cmd+H hide has no slot restore ([FS-14](#fs-14)); this is what adopting
  `0677b05` is for.
- `dock-two-monitors` overlaps for 1.4 to 2.1 s while two monitors attach
  together ([DC-56](#dc-56)); whether that is acceptable is still Eric's call.
- Dragging a desktop between displays in Mission Control feels imprecise
  (`docs/known-issues.md`).
- The open performance findings in `docs/performance.md`:
  - the flight-recorder ring locks twice per line;
  - INFO-level spans Debug-format their payloads;
  - the menu-bar workspace list is built on every arrange;
  - each layout event triggers its own arrange;
  - floats are re-read once per screen per pass;
  - a space switch resolves every visible window twice;
  - broadcasts are built with no subscribers;
  - every save is a RON round trip plus an fsync on the reactor thread;
  - each main-window change reads the AX role of every window;
  - the spaces actor queries `window_space` on every snapshot.

---

## Harness ideas

Sixteen harnesses that, between them, cover the surface inventory and the gaps
above. Each is scoped so that a different engineer can own it without
overlapping the others. All of them follow `harness/README.md`: they drive rift
as a black box, through the CLI and the window server, in the VM; they have
`--baseline`, `--check` and `--selftest`; and they fail on purpose first.
Rust-level code is kept to fork-only modules and the trace replay harness,
since the layout engine and reactor APIs are what the merge replaces. Most are
characterisation harnesses: record the pre-merge build as the baseline, then
diff the merged build against it.

1. **CLI and IPC contract snapshot.** Drives every `query`, `execute` and `subscribe` command in the inventory, with valid and invalid arguments, against a fixed guest fixture, with and without the scripting addition. Records exit status, error text and the JSON shape of every reply and every event payload as golden files. It judges shapes only, not behaviour, which the other harnesses own. Runs: CLI/IPC in the VM guest.
2. **Config and hotkey surface.** Starts rift on configs that set every documented and undocumented key, each at its default and at one other value, with the developer's config as a named case. Records whether each key was accepted, dropped as unknown (with its log line) or rejected, and the effective settings from `config get`. Checks what a hot reload must change (overlay panels rebuilt) and must not (a runtime layout mode), and posts every bound hotkey through CGEvent, expecting the `tap` act followed by the matching `Command` event. Runs: VM.
3. **Layout-operation characterisation.** Through `rift execute`, applies every operation in the systems-by-operations table to seeded arrangements (row, column, nested, stacked, master/stack) in all six modes and at two screen sizes (`dtool setmode`). Records the normalised `container_tree` and the window-server frames as goldens. Also covers per-size tree switches, toggle round trips, balance, rotate and mirror, and the minimum sizes learnt from apps that refuse sizes (`laggyapp`, fixed-size windows). Runs: VM, CLI.
4. **Display-churn battery parity.** Runs the existing `chaos.py` battery in `matrix` mode, all three `displaced_windows` modes, for the pre-merge and merged builds through `vm-ab`, in one sitting. Asserts each entry's Observe acts, not only `check_full`. Adds the record scenarios nobody wrote: user edits while a display is away, a stand-in destroyed by the user, and a revived return onto a blank minted desktop. Runs: VM battery.
5. **Standby, lock and sleep.** Adds VM scenarios for the issue-633 cycle, the standing decision's reversal test: lock the session, detach and reattach a virtual display while it is locked, unlock. Also a lock with no churn, and a desktop replaced while the topology is unchanged. For what the guest cannot do (a lid close, real sleep, an unplug slept through), defines how to record `trace start` sessions on real hardware and hand them to harness 6. Runs: VM battery and recorded traces.
6. **Trace replay and observability contract.** Lets each fixture in `tests/traces/` carry its own assertions, evaluated up to its divergence point, and adds the hardware recordings from harness 5. Pins the act and log vocabulary, and the `Flight`, `Ev`, `Sys`, `Out` and `Act` line formats, that every other harness reads. Diffs the ordered decision acts of one scripted scenario between two builds. Runs: the trace replay harness (cargo test), fed by VM recordings.
7. **Modifier and edge resize.** Uses `mtool` in the guest for modifier move and resize with both buttons and an exact-modifier check (Cmd+Alt against Alt), the edge-resize boundary grab, presses next to the screen edge, and spam and thrash against `laggyapp`, absorbing the four standalone resize scripts. Observes window-server frames, `modifier_drag_end` acts and the net drift of each gesture. Runs: VM, pointer input.
8. **Drag, drop and overlay.** Drags tiled windows onto the middle and the four edge triangles of targets, onto stack members, onto floats, onto their own slot and across displays, plus float seam drops and `takeover_float_drags`. Observes the overlay panel through CGWindowList: its bounds and alpha in every sample, that it is present exactly while a drop is pending, and that it recovers after something else orders it out. Also observes the resulting tree and the desktop the dropped window is filed under. Runs: VM, pointer input.
9. **Window lifecycle and admission lab.** Helper apps in the guest reproduce what real apps do: order a window out without destroying it, destroy the AX element but keep the window-server window, flip a subrole to `AXDialog` under a modal, open an `AXDialog` root window with and without `manage = true`, show child panels, relaunch themselves, and open native tabs. An admission matrix runs over role, subrole, layer, sticky, level, the rules and `only_first_window`. Observes slots, `is_tiled`/`is_floating`, the `hidden_tile_untiled` and `native_tab` acts, and what is actually on screen. Runs: VM battery.
10. **Fullscreen, minimise and hide slots.** Round-trips native fullscreen (`dtool fullscreen`), rift's fullscreen, minimise (tiled and floating) and Cmd+H in bsp, traditional and stack, with a desktop switch or a churn in between. Asserts the exact leaf order, ratios and floating state. Record it before the `0677b05` port, Cmd+H gap included, and check it after. Runs: VM battery.
11. **Focus and pointer warps.** Drives activations (`open -a`, a click at a Dock tile's position, cmd-tab, a key just after a click), commanded and macOS-made space switches on either display, `--follow` moves, `focus_display` across a fullscreen app, closing an app's last window, and focus inside child panels. Observes the frontmost app (`lsappinfo front`), the key window, the pointer location and the warp acts. Timing races such as the Dock activation are pinned as recorded traces given to harness 6. Runs: VM, pointer input.
12. **Space and workspace commands.** Exercises `space switch-to` with global indices across two displays, `switch`, `create` under both `space_target` values, `destroy` without remapping the desktop it lands on, `move-window` with and without `--follow`, `restore-departure`, and `toggle-activated` with its error messages. Also every workspace command: create, destroy, move, next, prev, last, back-and-forth and `prevent_wrapping`. Observes `space_ids`, each desktop's layout, and focus. Runs: VM, CLI.
13. **Scripting addition and Dock.** On every guest macOS version, checks the `sa status` flags; the desktop-move test, comparing the window server's order with Dock's ⌃←/⌃→ order; the `SPACE_FOCUS` verdict under load; Dock visibility after teleporting into and out of fullscreen; recovery from `killall Dock` (the supervisor reload and settings replay); safety against a forgotten desktop id; and reporting of a stale sudoers pin. Observes the `[rift-sa]` lines in Dock's log and `rift sa status`. Runs: VM with SIP off.
14. **Persistence and restart.** Builds layout states (layout modes, stacks, ratios, floats with positions, per-size trees, never-shown desktops, forgotten stand-ins, ghosts), then restarts rift by SIGTERM, `kill -9` and a service restart, at ages on both sides of `max_age_secs` and from a schema-2 file. Asserts what comes back through `query`, and that autosave keeps succeeding as `layout.ron`'s mtime advances. Records a structural diff of `layout.ron` before and after the merge. Runs: VM, CLI.
15. **Screen geometry and docks.** Varies Apple's Dock (bottom, left, right, auto-hidden, set through `defaults` in the guest), the menu bar's auto-hide, per-display gaps, and a fake third-party dock app flush to an edge with AX elements. Asserts the tiling area each leaves, through tile frames read back from the window server, and that the space comes back when the dock hides or quits, after the 700 ms settle. Runs: VM; `external_dock.rs` is fork-only, so its measurement can also be unit-tested.
16. **Build, install and release gates.** CI and dev-loop checks:
    - tag, `Cargo.toml`, `Cargo.lock` and `CHANGELOG.md` agree;
    - a push fails when a sync adds or changes `.github/workflows/*`;
    - the format gate computes the right set of files;
    - `OSAX_VERSION` has not drifted;
    - the payload and loader in a release are ad-hoc signed while `rift` carries the expected designated requirement;
    - under `cfg(test)`, `G_CONNECTION` panics, proving no test reaches SkyLight;
    - after `just dev`, the pid turned over, the var copy was updated, the version matches and the sudoers pin is current.

    Runs: build and CI, plus read-only checks in the host dev loop.
