//! The display record and the archive of a departed display (DC-01 to
//! DC-54): the fork's tests, at their ids, on the merged reactor's snapshots.
//!
//! The fork's snapshots said more than upstream's: whether the display set had
//! been seen whole, whether the topology changed, a delta of windows moved,
//! and each display's last user desktop. Upstream's spaces actor settles all of
//! that before it forwards a snapshot, so the tests state the result instead:
//! each window's desktop in `active_window_spaces` with `membership_complete`,
//! and a display's last desktop as the engine records it from what is shown.

use test_log::test;

use super::*;
use crate::sys::scripting_addition::test_hooks as sa;
use crate::sys::window_server::{
    set_space_window_list_for_space_override, set_window_spaces_override,
};

const DISPLAY2: &str = "test-display-1";

/// Every snapshot here is one the spaces actor would forward: upstream's
/// reactor holds a sample that drops a desktop until the windows on screen
/// are listed with it (`membership_complete`), and the fork's tests script
/// the window server's word on every window they move.
fn space_state_event_with(
    frames: Vec<CGRect>,
    spaces: Vec<Option<SpaceId>>,
    update: impl FnOnce(&mut ForwardedSpaceState),
) -> Event {
    super::space_state_event_with(frames, spaces, |state| {
        state.membership_complete = true;
        update(state);
    })
}

fn space1() -> SpaceId { SpaceId::new(1) }
fn space2() -> SpaceId { SpaceId::new(2) }
/// The space macOS hands the second display when it comes back.
fn space2_returned() -> SpaceId { SpaceId::new(7) }
/// A spare desktop of the second display that is never shown.
fn space2_extra() -> SpaceId { SpaceId::new(9) }
/// The fresh space macOS gives the first display once its own was destroyed.
fn space1_returned() -> SpaceId { SpaceId::new(11) }

fn screen1() -> CGRect { CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.)) }

fn screen2() -> CGRect { CGRect::new(CGPoint::new(1440., 0.), CGSize::new(2560., 1440.)) }

struct Fixture {
    reactor: Reactor,
    /// The window on the display that survives.
    survivor: WindowId,
    /// The windows on the display that departs, in tree order.
    exiled: Vec<WindowId>,
    exiled_wsids: Vec<WindowServerId>,
    /// `test_layout` of the departing display before anything happened.
    layout_before: Vec<(WindowId, CGRect)>,
}

/// Two displays; a browser alone on the first, three windows in a
/// non-default arrangement on the second.
fn fixture() -> Fixture {
    let mut reactor = test_reactor();
    // These tests were written for float mode; the ones for the default
    // `spaces` mode set it themselves.
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Float;
    // The second display also has a spare desktop, `space2_extra`, that is
    // never shown: rift lists workspaces for it but has no layout state.
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2())],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![space1()]);
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![space2(), space2_extra()]);
        },
    ));
    reactor.add_test_app(1);
    let _ = reactor
        .layout_manager
        .layout_engine
        .workspaces_mut()
        .list_workspaces(space2_extra());

    let place = |reactor: &mut Reactor, idx: u32, space: SpaceId, frame: CGRect| {
        let wid = WindowId::new(1, idx);
        let wsid = WindowServerId::new(100 + idx);
        reactor.add_test_window(wid, wsid, Some(space), frame);
        // Real windows carry a bundle id, which is what lets a restore
        // recognise a window after another tree has resized it.
        reactor.state.windows.window_mut(wid).unwrap().info.bundle_id =
            Some("com.test.app".to_string());
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        (wid, wsid)
    };
    let (survivor, _) = place(
        &mut reactor,
        1,
        space1(),
        CGRect::new(CGPoint::new(10., 10.), CGSize::new(800., 600.)),
    );
    let mut exiled = Vec::new();
    let mut exiled_wsids = Vec::new();
    for idx in 2..=4 {
        let (wid, wsid) = place(
            &mut reactor,
            idx,
            space2(),
            CGRect::new(CGPoint::new(1500., 10.), CGSize::new(800., 600.)),
        );
        exiled.push(wid);
        exiled_wsids.push(wsid);
    }
    let default_layout = test_layout(&mut reactor, space2(), screen2());
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space2(), exiled[2]));
    // Straight to the engine: the fixture has no main window for the
    // reactor to route a command through.
    let _ = reactor.layout_manager.layout_engine.handle_command(
        &mut reactor.state.windows,
        Some(space2()),
        &[space1(), space2()],
        &crate::common::collections::HashMap::default(),
        LayoutCommand::MoveNode(Direction::Left),
    );
    let layout_before = test_layout(&mut reactor, space2(), screen2());
    assert_ne!(
        default_layout, layout_before,
        "fixture must build a non-default tree"
    );
    assert_eq!(layout_before.len(), 3);

    Fixture {
        reactor,
        survivor,
        exiled,
        exiled_wsids,
        layout_before,
    }
}

fn set_window_spaces(wsids: &[WindowServerId], space: SpaceId) {
    for wsid in wsids {
        set_window_spaces_override(*wsid, Some(vec![space.get()]));
    }
}

fn clear_overrides(wsids: &[WindowServerId]) {
    for wsid in wsids {
        set_window_spaces_override(*wsid, None);
    }
    for space in [space1(), space2(), space2_returned()] {
        set_space_window_list_for_space_override(space.get(), None);
    }
}

/// A snapshot that ends a display change. The fork's carried the windows the
/// change moved as a delta; upstream's says where every window on a shown
/// desktop is now, which is that delta, and the record asks the window server
/// itself for the rest.
fn topology_event(
    screens: Vec<CGRect>,
    spaces: Vec<Option<SpaceId>>,
    _moved: Vec<(WindowServerId, SpaceId, SpaceId)>,
    window_spaces: Vec<(WindowServerId, SpaceId)>,
) -> Event {
    space_state_event_with(screens, spaces, move |state| {
        state.display_set_changed = true;
        state.should_force_refresh_layout = true;
        state.membership_complete = true;
        for (wsid, space) in window_spaces {
            state.active_window_spaces.insert(wsid, space);
        }
    })
}

/// The second display goes away and macOS drops its windows on the first.
fn unplug(f: &mut Fixture) {
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&f.exiled_wsids, space1());
    set_space_window_list_for_space_override(
        space1().get(),
        Some(
            std::iter::once(survivor_wsid)
                .chain(f.exiled_wsids.iter().copied())
                .map(|wsid| wsid.as_u32())
                .collect(),
        ),
    );
    let moved = f.exiled_wsids.iter().map(|wsid| (*wsid, space2(), space1())).collect();
    let window_spaces = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space1())))
        .collect();
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(space1())],
        moved,
        window_spaces,
    ));
}

/// The second display comes back with a new space. Its windows are still
/// on the first display until the scripting addition has moved them.
fn replug(f: &mut Fixture) {
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let window_spaces = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space1())))
        .collect();
    f.reactor.handle_event(topology_event(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2_returned())],
        Vec::new(),
        window_spaces,
    ));
}

/// The window server reports the exiled windows on the returned display.
fn windows_land(f: &mut Fixture) {
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&f.exiled_wsids, space2_returned());
    set_space_window_list_for_space_override(space1().get(), Some(vec![survivor_wsid.as_u32()]));
    set_space_window_list_for_space_override(
        space2_returned().get(),
        Some(f.exiled_wsids.iter().map(|wsid| wsid.as_u32()).collect()),
    );
    let moved = f.exiled_wsids.iter().map(|wsid| (*wsid, space1(), space2_returned())).collect();
    let window_spaces = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2_returned())))
        .collect();
    f.reactor.handle_event(topology_event(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2_returned())],
        moved,
        window_spaces,
    ));
}

#[test]
fn unplugged_display_windows_float_over_the_survivor_without_reshaping_it() {
    let mut f = fixture();
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());
    assert_eq!(survivor_layout.len(), 1);

    unplug(&mut f);

    for wid in &f.exiled {
        assert_eq!(f.reactor.assigned_space_for_window_id(*wid), Some(space1()));
        assert!(
            f.reactor.layout_manager.layout_engine.is_window_floating(*wid),
            "{wid:?} should float on the surviving display"
        );
        assert!(!has_window_in_layout(&mut f.reactor, space1(), screen1(), *wid));
        assert_eq!(f.reactor.state.windows.user_floating(*wid), Some(true));
    }
    assert_eq!(
        test_layout(&mut f.reactor, space1(), screen1()),
        survivor_layout,
        "the surviving display's tree must be untouched"
    );
    assert!(f.reactor.display_archive.has(DISPLAY2));
    clear_overrides(&f.exiled_wsids);
}

#[test]
fn returning_display_gets_its_windows_and_layout_back_on_its_new_space() {
    let mut f = fixture();
    sa::set_available(true);
    unplug(&mut f);
    assert!(sa::window_moves().is_empty(), "an ordinary unplug moves nothing");
    replug(&mut f);

    assert!(
        f.reactor.display_archive.is_homing(DISPLAY2),
        "windows are still on the survivor, so the restore must wait for them"
    );
    let expected_moves: Vec<(u32, u64)> = f
        .exiled_wsids
        .iter()
        .map(|wsid| (wsid.as_u32(), space2_returned().get()))
        .collect();
    let mut moves = sa::window_moves();
    moves.sort_unstable();
    assert_eq!(moves, expected_moves, "every exiled window is sent home");
    assert!(
        !has_window_in_layout(&mut f.reactor, space2_returned(), screen2(), f.exiled[0]),
        "nothing has landed yet"
    );

    windows_land(&mut f);

    assert!(
        f.reactor.display_archive.is_empty(),
        "restore should have completed"
    );
    for wid in &f.exiled {
        assert_eq!(
            f.reactor.assigned_space_for_window_id(*wid),
            Some(space2_returned())
        );
        assert!(!f.reactor.layout_manager.layout_engine.is_window_floating(*wid));
        assert!(has_window_in_layout(
            &mut f.reactor,
            space2_returned(),
            screen2(),
            *wid
        ));
        assert!(!has_window_in_layout(&mut f.reactor, space1(), screen1(), *wid));
        assert_eq!(
            f.reactor.state.windows.user_floating(*wid),
            Some(false),
            "restored tiled windows are pinned tiled against a catch-all floating rule"
        );
    }
    assert_eq!(
        test_layout(&mut f.reactor, space2_returned(), screen2()),
        f.layout_before,
        "the tree must come back exactly as it was, on the new space id"
    );
    assert_eq!(test_layout(&mut f.reactor, space1(), screen1()).len(), 1);
    assert_eq!(
        f.reactor.layout_manager.layout_engine.last_space_for_display_uuid(DISPLAY2),
        Some(space2_returned())
    );
    assert!(
        !f.reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .initialized_spaces()
            .contains(&space2()),
        "the dead space's workspaces must be moved, not leaked"
    );
    clear_overrides(&f.exiled_wsids);
    sa::set_available(false);
}

#[test]
fn display_returning_on_its_other_desktop_is_switched_back_to_the_layouts_desktop() {
    let mut f = fixture();
    sa::set_available(true);
    unplug(&mut f);
    // Back, but showing its spare desktop; the one the layout lived on is
    // still there behind it.
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let window_spaces: Vec<_> = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space1())))
        .collect();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2_extra())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![space2_extra(), space2()]);
            for (wsid, space) in window_spaces {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    assert!(f.reactor.display_archive.is_homing(DISPLAY2));
    let mut moves = sa::window_moves();
    moves.sort_unstable();
    let expected: Vec<(u32, u64)> =
        f.exiled_wsids.iter().map(|wsid| (wsid.as_u32(), space2().get())).collect();
    assert_eq!(
        moves, expected,
        "windows go to the desktop the layout was built on"
    );
    assert_eq!(
        sa::space_focuses(),
        vec![space2().get()],
        "and the display is switched to it"
    );
    clear_overrides(&f.exiled_wsids);
    sa::set_available(false);
}

#[test]
fn a_displaced_window_the_user_handles_is_adopted_by_the_display_it_is_on() {
    let mut f = fixture();
    sa::set_available(true);
    unplug(&mut f);
    let adopted = f.exiled[1];
    let adopted_wsid = f.exiled_wsids[1];

    // A deliberate swap with the survivor's window: intent about the
    // displaced window, on the display it is now shown on.
    f.reactor.handle_event(Event::Command(crate::model::reactor::Command::Layout(
        LayoutCommand::SwapWindows(adopted.into(), f.survivor.into()),
    )));

    replug(&mut f);
    let mut moves = sa::window_moves();
    moves.sort_unstable();
    let expected: Vec<(u32, u64)> = f
        .exiled_wsids
        .iter()
        .filter(|wsid| **wsid != adopted_wsid)
        .map(|wsid| (wsid.as_u32(), space2_returned().get()))
        .collect();
    assert_eq!(moves, expected, "the adopted window is not sent back");

    // The others land.
    let others: Vec<WindowServerId> =
        f.exiled_wsids.iter().copied().filter(|wsid| *wsid != adopted_wsid).collect();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&others, space2_returned());
    set_space_window_list_for_space_override(
        space1().get(),
        Some(vec![survivor_wsid.as_u32(), adopted_wsid.as_u32()]),
    );
    set_space_window_list_for_space_override(
        space2_returned().get(),
        Some(others.iter().map(|wsid| wsid.as_u32()).collect()),
    );
    f.reactor.handle_event(topology_event(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2_returned())],
        others.iter().map(|wsid| (*wsid, space1(), space2_returned())).collect(),
        std::iter::once((survivor_wsid, space1()))
            .chain(std::iter::once((adopted_wsid, space1())))
            .chain(others.iter().map(|wsid| (*wsid, space2_returned())))
            .collect(),
    ));

    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(f.reactor.assigned_space_for_window_id(adopted), Some(space1()));
    assert!(!has_window_in_layout(
        &mut f.reactor,
        space2_returned(),
        screen2(),
        adopted
    ));
    let restored = test_layout(&mut f.reactor, space2_returned(), screen2());
    assert_eq!(
        restored.len(),
        2,
        "the restored tree has a slot for each window that came home"
    );
    assert!(restored.iter().all(|(wid, _)| *wid != adopted));
    clear_overrides(&f.exiled_wsids);
    sa::set_available(false);
}

#[test]
fn a_shown_space_without_a_layout_is_exposed_even_when_its_size_did_not_change() {
    let mut f = fixture();
    // The aftermath of a remap: space 2's workspaces now live under
    // another id, and space 2 itself has none.
    f.reactor.layout_manager.layout_engine.remap_space(
        &mut f.reactor.state.windows,
        space2(),
        SpaceId::new(99),
    );
    assert!(
        !f.reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .active_layout_for_space(space2())
            .is_some()
    );

    // The same screens again, same sizes: nothing "resized".
    f.reactor.handle_event(space_state_event(vec![screen1(), screen2()], vec![
        Some(space1()),
        Some(space2()),
    ]));
    assert!(
        f.reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .active_layout_for_space(space2())
            .is_some(),
        "a shown space must always have a layout to tile into"
    );
}

#[test]
fn homing_does_not_remap_a_space_another_display_still_lists() {
    let mut f = fixture();
    sa::set_available(true);
    unplug(&mut f);
    // The second display returns on a fresh space, but its old space is
    // now one of the first display's desktops.
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let window_spaces: Vec<_> = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space1())))
        .collect();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2_returned())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space1(), space2()]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![space2_returned()]);
            for (wsid, space) in window_spaces {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    assert!(
        f.reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .initialized_spaces()
            .contains(&space2()),
        "space 2 still belongs to a display and keeps its workspaces"
    );
    windows_land(&mut f);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(
        test_layout(&mut f.reactor, space2_returned(), screen2()),
        f.layout_before
    );
    clear_overrides(&f.exiled_wsids);
    sa::set_available(false);
}

#[test]
fn tile_mode_clusters_the_departed_windows_into_the_survivor() {
    let mut f = fixture();
    f.reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Tile;

    unplug(&mut f);

    for wid in &f.exiled {
        assert!(!f.reactor.layout_manager.layout_engine.is_window_floating(*wid));
        assert!(has_window_in_layout(&mut f.reactor, space1(), screen1(), *wid));
    }
    assert_eq!(test_layout(&mut f.reactor, space1(), screen1()).len(), 4);
    clear_overrides(&f.exiled_wsids);
}

#[test]
fn spaces_mode_is_the_default() {
    assert_eq!(
        crate::common::config::DisplacedWindows::default(),
        crate::common::config::DisplacedWindows::Spaces
    );
}

// ---- spaces mode: one record at departure, one reconciliation at return.
// Each test scripts what the window server does and asserts only the
// end state: every window on the desktop the record has for it, or where
// the user put it, desktops on their own display, layouts back.

fn spaces_fixture() -> Fixture {
    let mut f = fixture();
    f.reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    f
}

fn managed(displays: Vec<(&str, Vec<SpaceId>)>) {
    crate::sys::screen::set_managed_display_spaces_override(Some(
        displays
            .into_iter()
            .map(|(uuid, spaces)| crate::sys::screen::ManagedDisplaySpaces {
                display_uuid: uuid.to_string(),
                spaces,
            })
            .collect(),
    ));
}

fn spaces_cleanup(f: &Fixture, extra: &[WindowServerId]) {
    set_window_spaces_override(f.reactor.test_window_server_id(f.survivor), None);
    for wsid in extra {
        set_window_spaces_override(*wsid, None);
    }
    clear_overrides(&f.exiled_wsids);
    crate::sys::screen::set_managed_display_spaces_override(None);
    crate::sys::display_churn::set_since_windows_last_moved(None);
    sa::set_next_created_space(None);
    sa::set_available(false);
}

/// The main display departs: macOS hands its desktops to the survivor,
/// destroys the survivor's own desktop and merges its window in among
/// the visitors. `windows` is where the window server has every window
/// as the change is seen.
/// `live` is what the window server lists for the survivor once the
/// addition has made whatever it makes.
fn takeover(
    f: &mut Fixture,
    survivor_desktops: Vec<SpaceId>,
    live: Vec<SpaceId>,
    windows: Vec<(WindowServerId, SpaceId)>,
) {
    managed(vec![("test-display-0", live)]);
    let mut screens = make_screen_snapshots(vec![screen1()], vec![Some(space2())]);
    screens[0].display_uuid = "test-display-0".to_string();
    for (wsid, space) in &windows {
        set_window_spaces(&[*wsid], *space);
    }
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state.screens = screens;
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.membership_complete = true;
            state.display_space_ids.insert("test-display-0".to_string(), survivor_desktops);
            for (wsid, space) in windows {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
}

/// The main display returns. `laptop` and `lg` are what the window
/// server lists for each, `shown` what each shows, `windows` where it
/// has every window.
fn replug_after_takeover(
    f: &mut Fixture,
    laptop: Vec<SpaceId>,
    lg: Vec<SpaceId>,
    shown: (SpaceId, SpaceId),
    windows: Vec<(WindowServerId, SpaceId)>,
) {
    managed(vec![("test-display-0", laptop.clone()), (DISPLAY2, lg.clone())]);
    for (wsid, space) in &windows {
        set_window_spaces(&[*wsid], *space);
    }
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(shown.0), Some(shown.1)],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.membership_complete = true;
            state.display_space_ids.insert("test-display-0".to_string(), laptop);
            state.display_space_ids.insert(DISPLAY2.to_string(), lg);
            for (wsid, space) in windows {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
}

/// The window server reports every window where `windows` says.
fn land(f: &mut Fixture, shown: (SpaceId, SpaceId), windows: Vec<(WindowServerId, SpaceId)>) {
    let before: Vec<(WindowServerId, Option<SpaceId>)> = windows
        .iter()
        .map(|(wsid, _)| {
            let wid = f.reactor.state.windows.tracked_window_id(*wsid);
            (
                *wsid,
                wid.and_then(|wid| f.reactor.assigned_space_for_window_id(wid)),
            )
        })
        .collect();
    for (wsid, space) in &windows {
        set_window_spaces(&[*wsid], *space);
    }
    let moved = before
        .into_iter()
        .zip(windows.iter())
        .filter_map(|((wsid, from), (_, to))| {
            from.filter(|from| from != to).map(|from| (wsid, from, *to))
        })
        .collect();
    f.reactor.handle_event(topology_event(
        vec![screen1(), screen2()],
        vec![Some(shown.0), Some(shown.1)],
        moved,
        windows,
    ));
}

fn sorted_moves() -> Vec<(u32, u64)> {
    let mut moves = sa::window_moves();
    moves.sort_unstable();
    moves
}

/// The case the per-display pairing could not see. macOS does not
/// guarantee the desktop it mints for a return lands on the display that
/// lost one -- the recorded clamshell trace has a space change display
/// twenty times in one session -- and while the pairing looked only at the
/// returning display's own fresh desktops, a replacement minted anywhere
/// else was unfindable. The destroyed desktop then had nothing to stand in
/// for it and its windows had nowhere to go, which is what "windows on the
/// wrong desktop, and a desktop missing" looks like from the outside.
#[test]
fn a_replacement_minted_on_the_other_display_is_still_found() {
    let mut f = spaces_fixture();
    unplug(&mut f);
    assert!(f.reactor.display_archive.record().is_some());

    // The fresh desktop comes back under the *survivor*, not under the
    // display that lost one.
    managed(vec![
        ("test-display-0", vec![space1(), space2_returned()]),
        (DISPLAY2, vec![]),
    ]);
    replug(&mut f);

    let expected: Vec<(u32, u64)> = f
        .exiled_wsids
        .iter()
        .map(|wsid| (wsid.as_u32(), space2_returned().get()))
        .collect();
    assert_eq!(
        sorted_moves(),
        expected,
        "the exiled windows follow their desktop to whichever display it \
         was minted on"
    );
    spaces_cleanup(&f, &[]);
}

/// A tree's order survives its windows leaving and coming back one by one.
///
/// This is the property, and the engine already had it: re-adding in a
/// different order from the one they had still lands them where they were.
/// Worth pinning, but read the label -- it is *not* a test of
/// `restore_order_after_rebuild`, and it passes with that disabled.
///
/// The fault that motivated it is a display churn, where a desktop's tree
/// is rebuilt from `[]` one window at a time -- the guest trace shows it --
/// and the order that comes out is an accident of insertion. That path
/// resets more than a remove/add pair does, nothing here models it, and it
/// is *not fixed*: an attempt guarded on the pre-churn snapshot never
/// fired in the guest, because on an arrival nothing captures one, and it
/// was reverted rather than shipped as dead code. The reproduction is
/// `scripts/slot-order-test.py`; it needs a scenario run first to put the
/// guest in the state that provokes it. Do not read this test as cover.
#[test]
fn a_trees_order_survives_its_windows_leaving_and_returning() {
    let mut f = spaces_fixture();
    let order = |f: &mut Fixture| {
        f.reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(space2())
    };
    let was = order(&mut f);
    assert!(was.len() >= 3, "the fixture must have an order worth losing");

    // The window server takes them off the desktop one at a time, as a
    // display change does, and the tree is cut down with each.
    for wid in was.iter().rev() {
        f.reactor
            .handle_test_layout_event(LayoutEvent::WindowRemovedPreserveFloating(*wid));
    }
    let pre = f
        .reactor
        .display_archive
        .fresh_pre_churn()
        .expect("the first leave took a snapshot");
    assert_eq!(
        pre.members.get(&space2()),
        Some(&was),
        "the snapshot the record puts the tree back from is the one from before the first \
         window left, not one of the trees it was cut down to"
    );
    spaces_cleanup(&f, &[]);
}

/// A display arriving with no record must not leave the display that was
/// already here reshuffled.
///
/// The situation traced in the guest and present in the clamshell trace
/// from Eric's machine: the laptop alone, the LG arrives, and macOS
/// switches the laptop to a fresh desktop and moves a window onto it.
/// With no departure behind it there was no record, so nothing put either
/// back, and the next departure recorded the damage as the arrangement.
#[test]
fn an_arrival_with_no_record_puts_the_display_that_was_here_back() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let home = space1();
    managed(vec![("test-display-0", vec![home])]);
    reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(home)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![home]);
        },
    ));
    reactor.add_test_app(1);
    let mut wsids = Vec::new();
    for idx in 1..=3u32 {
        let wid = WindowId::new(1, idx);
        let wsid = WindowServerId::new(100 + idx);
        reactor.add_test_window(
            wid,
            wsid,
            Some(home),
            CGRect::new(CGPoint::new(10., 10.), CGSize::new(400., 400.)),
        );
        let workspace = reactor.test_workspace(home, 0);
        assert!(reactor.assign_test_window_to_workspace(home, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(home, wid));
        wsids.push(wsid);
    }
    set_window_spaces(&wsids, home);
    assert!(
        reactor.display_archive.whole_displays.is_some(),
        "the one-display set must be whole"
    );

    // The churn begins: the snapshot a first window leaving its tree takes.
    reactor.capture_pre_churn_layout();

    // The LG arrives. macOS switches the laptop to a fresh desktop and
    // moves the third window onto it.
    let fresh = SpaceId::new(50);
    let lg = SpaceId::new(60);
    managed(vec![("test-display-0", vec![home, fresh]), (DISPLAY2, vec![lg])]);
    set_window_spaces(&wsids[2..], fresh);
    let moves_before = sa::window_moves().len();
    let focuses_before = sa::space_focuses().len();
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(fresh), Some(lg)],
        |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![home, fresh]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![lg]);
        },
    ));

    assert!(
        sa::window_moves()[moves_before..].contains(&(wsids[2].as_u32(), home.get())),
        "the window macOS moved on the arrival was not sent back: {:?}",
        &sa::window_moves()[moves_before..]
    );
    assert!(
        sa::space_focuses()[focuses_before..].contains(&home.get()),
        "the laptop was not switched back to the desktop it was showing"
    );
    assert!(
        !sa::window_moves()[moves_before..].iter().any(|(_, to)| *to == lg.get()),
        "nothing is sent to the arriving display"
    );
    for wsid in &wsids {
        set_window_spaces_override(*wsid, None);
    }
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// An arrival seen before any window has left a tree is still recorded.
/// The record wanted the snapshot a first window leaving takes, and on a
/// plug where macOS only moved frames before the arrival was seen there
/// was none: `become-main` skipped the record and nothing undid the
/// window macOS then moved to the new display.
#[test]
fn an_arrival_before_any_window_has_left_a_tree_is_still_recorded() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let home = space1();
    managed(vec![("test-display-0", vec![home])]);
    reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(home)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![home]);
        },
    ));
    reactor.add_test_app(1);
    let mut wsids = Vec::new();
    for idx in 1..=3u32 {
        let wid = WindowId::new(1, idx);
        let wsid = WindowServerId::new(100 + idx);
        reactor.add_test_window(
            wid,
            wsid,
            Some(home),
            CGRect::new(CGPoint::new(10., 10.), CGSize::new(400., 400.)),
        );
        let workspace = reactor.test_workspace(home, 0);
        assert!(reactor.assign_test_window_to_workspace(home, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(home, wid));
        wsids.push(wsid);
    }
    set_window_spaces(&wsids, home);
    assert!(
        reactor.display_archive.whole_displays.is_some(),
        "the one-display set must be whole"
    );

    // No snapshot: macOS moved window frames on this plug but had not yet
    // moved a window off a desktop when the arrival was seen, so nothing
    // left a tree and nothing took one. The live trees are still the state
    // from before the arrival, and the record is taken from them.

    // The LG arrives. macOS switches the laptop to a fresh desktop and
    // moves the third window onto it.
    let fresh = SpaceId::new(50);
    let lg = SpaceId::new(60);
    managed(vec![("test-display-0", vec![home, fresh]), (DISPLAY2, vec![lg])]);
    set_window_spaces(&wsids[2..], fresh);
    let moves_before = sa::window_moves().len();
    let focuses_before = sa::space_focuses().len();
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(fresh), Some(lg)],
        |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![home, fresh]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![lg]);
        },
    ));

    assert!(
        sa::window_moves()[moves_before..].contains(&(wsids[2].as_u32(), home.get())),
        "the window macOS moved on the arrival was not sent back: {:?}",
        &sa::window_moves()[moves_before..]
    );
    assert!(
        sa::space_focuses()[focuses_before..].contains(&home.get()),
        "the laptop was not switched back to the desktop it was showing"
    );
    assert!(
        !sa::window_moves()[moves_before..].iter().any(|(_, to)| *to == lg.get()),
        "nothing is sent to the arriving display"
    );
    for wsid in &wsids {
        set_window_spaces_override(*wsid, None);
    }
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// One display alone, showing `shown` of `desktops`, as a coherent report.
fn alone_on(uuid: &str, frame: CGRect, desktops: Vec<SpaceId>, shown: SpaceId) -> Event {
    let mut screens = make_screen_snapshots(vec![frame], vec![Some(shown)]);
    screens[0].display_uuid = uuid.to_string();
    let uuid = uuid.to_string();
    space_state_event_with(vec![frame], vec![Some(shown)], move |state| {
        state.screens = screens;
        // The base report lists the screen under its default id; this one
        // display is all there is.
        state.display_space_ids.clear();
        state.display_space_order.clear();
        state.display_space_ids.insert(uuid, desktops);
    })
}

/// The same, as the report of a change of display.
fn swapped_to(uuid: &str, frame: CGRect, desktops: Vec<SpaceId>, shown: SpaceId) -> Event {
    let Event::SpaceStateChanged(mut state) = alone_on(uuid, frame, desktops, shown) else {
        unreachable!()
    };
    state.display_set_changed = true;
    state.should_force_refresh_layout = true;
    Event::SpaceStateChanged(state)
}

/// The LG alone with the laptop's three desktops: a window on the first,
/// three tiled on the third, which has been shown and so has a tree.
/// Returns the third desktop's windows in tree order.
fn lg_alone_with_three_desktops(
    reactor: &mut Reactor,
    desktops: [SpaceId; 3],
) -> (Vec<WindowId>, Vec<WindowServerId>, WindowServerId) {
    let [first, _, third] = desktops;
    managed(vec![(DISPLAY2, desktops.to_vec())]);
    reactor.handle_event(alone_on(DISPLAY2, screen2(), desktops.to_vec(), third));
    reactor.add_test_app(1);
    let mut wids = Vec::new();
    let mut wsids = Vec::new();
    for idx in 2..=4u32 {
        let wid = WindowId::new(1, idx);
        let wsid = WindowServerId::new(100 + idx);
        reactor.add_test_window(
            wid,
            wsid,
            Some(third),
            CGRect::new(CGPoint::new(1500., 10.), CGSize::new(800., 600.)),
        );
        reactor.state.windows.window_mut(wid).unwrap().info.bundle_id =
            Some("com.test.app".to_string());
        let workspace = reactor.test_workspace(third, 0);
        assert!(reactor.assign_test_window_to_workspace(third, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(third, wid));
        wids.push(wid);
        wsids.push(wsid);
    }
    set_window_spaces(&wsids, third);
    reactor.handle_event(alone_on(DISPLAY2, screen2(), desktops.to_vec(), first));
    let lone = WindowId::new(1, 1);
    let lone_wsid = WindowServerId::new(101);
    reactor.add_test_window(
        lone,
        lone_wsid,
        Some(first),
        CGRect::new(CGPoint::new(1500., 10.), CGSize::new(800., 600.)),
    );
    let workspace = reactor.test_workspace(first, 0);
    assert!(reactor.assign_test_window_to_workspace(first, lone, workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(first, lone));
    set_window_spaces(&[lone_wsid], first);
    let order = reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(third);
    assert_eq!(order.len(), 3, "the third desktop must have a tree to lose");
    (order, wsids, lone_wsid)
}

/// One display replaced by another, with none in common, gets back the
/// desktop macOS merged away (2026-11-26).
///
/// The Mac woke with the LG alone and macOS carried the laptop's three
/// desktops onto it; it woke again with the laptop alone, and macOS
/// destroyed the third, merged its windows into the first and minted a
/// blank desktop in its place. Neither a departure (no display stayed) nor
/// an arrival (the display that was here had gone) recorded anything, and
/// rift then destroyed the blank one as litter -- one desktop gone, its
/// windows piled onto the first.
#[test]
fn a_display_replaced_by_another_gets_back_the_desktop_macos_merged_away() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let (first, second, third, minted) = (
        SpaceId::new(4),
        SpaceId::new(5),
        SpaceId::new(6),
        SpaceId::new(80),
    );
    let (order, wsids, lone_wsid) =
        lg_alone_with_three_desktops(&mut reactor, [first, second, third]);

    // The laptop alone: the third desktop gone, its windows on the first,
    // a blank one in its place.
    managed(vec![("test-display-0", vec![first, second, minted])]);
    set_window_spaces(&wsids, first);
    reactor.handle_event(swapped_to(
        "test-display-0",
        screen1(),
        vec![first, second, minted],
        first,
    ));

    let mut sent: Vec<(u32, u64)> =
        sa::window_moves().into_iter().filter(|(_, to)| *to == minted.get()).collect();
    sent.sort_unstable();
    let mut expected: Vec<(u32, u64)> =
        wsids.iter().map(|wsid| (wsid.as_u32(), minted.get())).collect();
    expected.sort_unstable();
    assert_eq!(
        sent,
        expected,
        "the merged windows go to the blank desktop standing in for theirs: {:?}",
        sa::window_moves()
    );
    assert!(
        !sa::window_moves().iter().any(|(wsid, _)| *wsid == lone_wsid.as_u32()),
        "the first desktop's own window stays"
    );
    assert!(
        !sa::space_destroys().contains(&minted.get()),
        "the stand-in for the destroyed desktop is not litter"
    );

    // The window server reports them there.
    set_window_spaces(&wsids, minted);
    reactor.handle_event(alone_on(
        "test-display-0",
        screen1(),
        vec![first, second, minted],
        first,
    ));
    assert!(reactor.display_archive.record().is_none(), "the repair is over");
    assert_eq!(
        reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(minted),
        order,
        "the stand-in has the destroyed desktop's tree"
    );
    assert!(
        !sa::space_destroys().contains(&minted.get()),
        "the stand-in is still not litter once its windows are on it"
    );
    for wsid in wsids.iter().chain(std::iter::once(&lone_wsid)) {
        set_window_spaces_override(*wsid, None);
    }
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// The other half of the same morning: macOS carried every desktop across
/// intact, so the repair finds nothing to do and does nothing.
#[test]
fn a_display_replaced_by_another_with_nothing_lost_is_left_alone() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let desktops = [SpaceId::new(4), SpaceId::new(5), SpaceId::new(6)];
    let (order, wsids, lone_wsid) = lg_alone_with_three_desktops(&mut reactor, desktops);

    managed(vec![("test-display-0", desktops.to_vec())]);
    reactor.handle_event(swapped_to(
        "test-display-0",
        screen1(),
        desktops.to_vec(),
        desktops[0],
    ));

    assert!(sa::window_moves().is_empty(), "{:?}", sa::window_moves());
    assert!(sa::space_moves().is_empty(), "{:?}", sa::space_moves());
    assert!(sa::space_destroys().is_empty(), "{:?}", sa::space_destroys());
    assert!(sa::space_creations().is_empty(), "{:?}", sa::space_creations());
    assert!(
        reactor.display_archive.record().is_none(),
        "nothing left to wait on"
    );
    assert_eq!(
        reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(desktops[2]),
        order
    );
    for wsid in wsids.iter().chain(std::iter::once(&lone_wsid)) {
        set_window_spaces_override(*wsid, None);
    }
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// After an arrival, a desktop the arriving display is showing stays with
/// it. macOS can hand the arriving display the old display's desktop --
/// in the guest, what making the new display main does -- and the arrival
/// pass, which sends a display's recorded desktops back to it, took it
/// straight back, leaving the arriving display with nothing to show.
#[test]
fn an_arrival_pass_does_not_take_the_desktop_the_new_display_is_showing() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let home = space1();
    managed(vec![("test-display-0", vec![home])]);
    reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(home)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![home]);
        },
    ));
    reactor.add_test_app(1);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(101);
    reactor.add_test_window(
        wid,
        wsid,
        Some(home),
        CGRect::new(CGPoint::new(10., 10.), CGSize::new(400., 400.)),
    );
    let workspace = reactor.test_workspace(home, 0);
    assert!(reactor.assign_test_window_to_workspace(home, wid, workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(home, wid));
    set_window_spaces(&[wsid], home);
    reactor.capture_pre_churn_layout();

    // The new display arrives, takes `home` and shows it; the old one is
    // given a fresh desktop.
    let fresh = SpaceId::new(50);
    managed(vec![("test-display-0", vec![fresh]), (DISPLAY2, vec![home])]);
    let space_moves_before = sa::space_moves().len();
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(fresh), Some(home)],
        |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![fresh]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![home]);
        },
    ));

    assert!(
        !sa::space_moves()[space_moves_before..]
            .iter()
            .any(|(space, _)| *space == home.get()),
        "the desktop the arriving display is showing was taken off it: {:?}",
        &sa::space_moves()[space_moves_before..]
    );
    set_window_spaces_override(wsid, None);
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// And the windows stay behind with the display they were on. Making the
/// new display main gave it the laptop's desktop id and left the laptop's
/// windows on a desktop minted for the laptop; the pass sent every one of
/// them to the recorded id, onto the monitor (`desktop-to-home-monitor`).
#[test]
fn an_arrival_that_takes_a_desktops_id_leaves_its_windows_where_they_are() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let home = space1();
    managed(vec![("test-display-0", vec![home])]);
    reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(home)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![home]);
        },
    ));
    reactor.add_test_app(1);
    let mut wsids = Vec::new();
    for idx in 1..=3u32 {
        let wid = WindowId::new(1, idx);
        let wsid = WindowServerId::new(100 + idx);
        reactor.add_test_window(
            wid,
            wsid,
            Some(home),
            CGRect::new(CGPoint::new(10., 10.), CGSize::new(400., 400.)),
        );
        let workspace = reactor.test_workspace(home, 0);
        assert!(reactor.assign_test_window_to_workspace(home, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(home, wid));
        wsids.push(wsid);
    }
    set_window_spaces(&wsids, home);
    reactor.capture_pre_churn_layout();

    // The monitor arrives as main: it takes `home` and shows it, and the
    // laptop's windows are on a desktop minted for the laptop.
    let fresh = SpaceId::new(50);
    managed(vec![("test-display-0", vec![fresh]), (DISPLAY2, vec![home])]);
    set_window_spaces(&wsids, fresh);
    let moves_before = sa::window_moves().len();
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(fresh), Some(home)],
        |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![fresh]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![home]);
        },
    ));

    assert!(
        !sa::window_moves()[moves_before..].iter().any(|(_, to)| *to == home.get()),
        "the laptop's windows were sent onto the monitor: {:?}",
        &sa::window_moves()[moves_before..]
    );
    for wsid in &wsids {
        set_window_spaces_override(*wsid, None);
    }
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// Or macOS took the windows along with the desktop, onto the arriving
/// display, and gave the laptop an empty one to show. The monitor keeps
/// the desktop; the windows come back to the laptop's.
#[test]
fn an_arrival_that_takes_a_desktop_with_its_windows_sends_the_windows_back() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let home = space1();
    managed(vec![("test-display-0", vec![home])]);
    reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(home)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![home]);
        },
    ));
    reactor.add_test_app(1);
    let mut wsids = Vec::new();
    for idx in 1..=3u32 {
        let wid = WindowId::new(1, idx);
        let wsid = WindowServerId::new(100 + idx);
        reactor.add_test_window(
            wid,
            wsid,
            Some(home),
            CGRect::new(CGPoint::new(10., 10.), CGSize::new(400., 400.)),
        );
        let workspace = reactor.test_workspace(home, 0);
        assert!(reactor.assign_test_window_to_workspace(home, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(home, wid));
        wsids.push(wsid);
    }
    set_window_spaces(&wsids, home);
    reactor.capture_pre_churn_layout();

    // The monitor arrives as main and takes `home`, windows and all; the
    // laptop is given an empty desktop.
    let fresh = SpaceId::new(50);
    managed(vec![("test-display-0", vec![fresh]), (DISPLAY2, vec![home])]);
    let moves_before = sa::window_moves().len();
    let space_moves_before = sa::space_moves().len();
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(fresh), Some(home)],
        |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![fresh]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![home]);
        },
    ));

    let moves = &sa::window_moves()[moves_before..];
    for wsid in &wsids {
        assert!(
            moves.contains(&(wsid.as_u32(), fresh.get())),
            "window {wsid:?} was left on the monitor: {moves:?}"
        );
    }
    assert!(
        !sa::space_moves()[space_moves_before..]
            .iter()
            .any(|(space, _)| *space == home.get()),
        "the monitor's desktop was taken off it"
    );
    for wsid in &wsids {
        set_window_spaces_override(*wsid, None);
    }
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// A display the record gave up on, coming back, is a return. Eric's LG,
/// unplugged eight minutes while the laptop was in use: the record let it
/// go after two, macOS kept its desktop on the laptop, and the replug was
/// taken for an arrival -- the laptop put back showing the LG's desktop,
/// and the LG left on an empty one.
#[test]
fn a_display_given_up_on_that_comes_back_gets_its_desktops_back() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let home = space1();
    let lgs = SpaceId::new(60);
    // The laptop alone, still listing the LG's desktop and showing it.
    managed(vec![("test-display-0", vec![home, lgs])]);
    reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(lgs)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![home, lgs]);
        },
    ));
    reactor.add_test_app(1);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(101);
    reactor.add_test_window(
        wid,
        wsid,
        Some(lgs),
        CGRect::new(CGPoint::new(10., 10.), CGSize::new(400., 400.)),
    );
    let workspace = reactor.test_workspace(lgs, 0);
    assert!(reactor.assign_test_window_to_workspace(lgs, wid, workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(lgs, wid));
    set_window_spaces(&[wsid], lgs);
    reactor.display_archive.given_up.insert(
        DISPLAY2.to_string(),
        super::display_record::RecordedDisplay {
            uuid: DISPLAY2.to_string(),
            desktops: vec![lgs],
            shown: Some(lgs),
        },
    );
    reactor.capture_pre_churn_layout();

    // The LG comes back, given a fresh desktop; its own stays listed on
    // the laptop.
    let fresh = SpaceId::new(70);
    managed(vec![
        ("test-display-0", vec![home, lgs]),
        (DISPLAY2, vec![fresh]),
    ]);
    let space_moves_before = sa::space_moves().len();
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(lgs), Some(fresh)],
        |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![home, lgs]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![fresh]);
        },
    ));

    assert!(
        sa::space_moves()[space_moves_before..]
            .iter()
            .any(|(space, _)| *space == lgs.get()),
        "the LG's desktop was not sent back to it: {:?}",
        &sa::space_moves()[space_moves_before..]
    );
    assert!(
        !reactor.display_archive.given_up.contains_key(DISPLAY2),
        "the memory is spent once the display is back"
    );
    set_window_spaces_override(wsid, None);
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// The LG back after a give-up, 2026-10-08: macOS parked a laptop window
/// on the blank desktop it minted for the LG. Counted as occupied, that
/// desktop was taken for one the user made and carried to the laptop --
/// the LG's only desktop, so macOS minted it another -- and the LG's own
/// desktops, placed after it, followed it there.
#[test]
fn a_revived_return_leaves_the_monitor_its_blank_desktop_with_windows_parked_on_it() {
    let mut reactor = test_reactor();
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    sa::set_available(true);
    let home = space1();
    let lgs = SpaceId::new(60);
    managed(vec![("test-display-0", vec![home, lgs])]);
    reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(lgs)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![home, lgs]);
        },
    ));
    reactor.add_test_app(1);
    let frame = CGRect::new(CGPoint::new(10., 10.), CGSize::new(400., 400.));
    let (lg_wid, lg_wsid) = (WindowId::new(1, 1), WindowServerId::new(101));
    let (home_wid, home_wsid) = (WindowId::new(1, 2), WindowServerId::new(102));
    reactor.add_test_window(lg_wid, lg_wsid, Some(lgs), frame);
    reactor.add_test_window(home_wid, home_wsid, Some(home), frame);
    let lg_workspace = reactor.test_workspace(lgs, 0);
    assert!(reactor.assign_test_window_to_workspace(lgs, lg_wid, lg_workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(lgs, lg_wid));
    let home_workspace = reactor.test_workspace(home, 0);
    assert!(reactor.assign_test_window_to_workspace(home, home_wid, home_workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(home, home_wid));
    set_window_spaces(&[lg_wsid], lgs);
    set_window_spaces(&[home_wsid], home);
    reactor.display_archive.given_up.insert(
        DISPLAY2.to_string(),
        super::display_record::RecordedDisplay {
            uuid: DISPLAY2.to_string(),
            desktops: vec![lgs],
            shown: Some(lgs),
        },
    );
    reactor.capture_pre_churn_layout();

    // The LG comes back on a fresh desktop, and macOS parks the laptop's
    // window there.
    let fresh = SpaceId::new(70);
    managed(vec![
        ("test-display-0", vec![home, lgs]),
        (DISPLAY2, vec![fresh]),
    ]);
    set_window_spaces(&[home_wsid], fresh);
    let space_moves_before = sa::space_moves().len();
    reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(lgs), Some(fresh)],
        |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![home, lgs]);
            state.display_space_ids.insert(DISPLAY2.to_string(), vec![fresh]);
        },
    ));

    let moves = sa::space_moves()[space_moves_before..].to_vec();
    assert!(
        !moves.iter().any(|(space, _)| *space == fresh.get()),
        "the monitor's only desktop was carried to the laptop: {moves:?}"
    );
    assert!(
        moves.contains(&(lgs.get(), fresh.get())),
        "the LG's desktop was not sent back after one on the LG: {moves:?}"
    );
    for wsid in [lg_wsid, home_wsid] {
        set_window_spaces_override(wsid, None);
    }
    crate::sys::screen::set_managed_display_spaces_override(None);
    sa::set_available(false);
}

/// An arrival's record is a repair in progress, and must not stand in the
/// way of a departure that comes before the repair has finished --
/// `become-main` and `clamshell` unplug within seconds of plugging in. A
/// departure that found any record standing kept the old one, so the
/// display's return then had nothing to put back.
#[test]
fn a_departure_is_recorded_even_while_an_arrival_is_being_repaired() {
    let mut f = spaces_fixture();
    // The fixture's two displays are the whole set. Take an arrival record
    // against it by hand, as though a third display had just arrived and
    // the first two were all that was here.
    f.reactor.capture_pre_churn_layout();
    let whole = f.reactor.display_archive.whole_displays.clone().expect("a whole set");
    f.reactor.display_archive.whole_displays = Some(vec![whole[0].clone()]);
    f.reactor
        .record_arrival(&[whole[0].uuid.clone(), "test-display-arrived".to_string()]);
    assert!(
        f.reactor.display_archive.record.as_ref().is_some_and(|r| r.is_arrival()),
        "the arrival must be recorded for this to test anything"
    );
    f.reactor.display_archive.whole_displays = Some(whole);

    unplug(&mut f);

    let record = f.reactor.display_archive.record.as_ref().expect("the departure is recorded");
    assert!(
        !record.is_arrival(),
        "the arrival's record stood in the way and the departure went unrecorded"
    );
    spaces_cleanup(&f, &[]);
}

/// A desktop rift is retiring is not part of the layout a departure
/// records. macOS mints the laptop a fresh desktop when an arriving
/// display takes the one it was showing; the arrival retires it, but it
/// cannot go while it is shown. Recorded at the next departure as one of
/// the survivor's own, its disappearance read as a loss: the survivor got
/// a stand-in "for the windows of" an empty desktop, and the return kept
/// macOS's next fresh desktop as its replacement -- one desktop more per
/// plug and unplug, the workspace leak `plain-replug` reported in the VM.
#[test]
fn a_desktop_being_retired_is_left_out_of_a_departure_record() {
    let mut f = spaces_fixture();
    let minted = SpaceId::new(77);
    let mut whole = f.reactor.display_archive.whole_displays.clone().expect("a whole set");
    let survivor = whole
        .iter()
        .position(|d| d.desktops.contains(&space1()))
        .expect("the survivor is in the whole set");
    whole[survivor].desktops.push(minted);
    whole[survivor].shown = Some(minted);
    let survivor_uuid = whole[survivor].uuid.clone();
    f.reactor.display_archive.whole_displays = Some(whole);
    f.reactor.display_archive.retiring.push((minted, crate::sys::trace::now()));

    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);

    let (desktops, shown) = f
        .reactor
        .display_archive
        .record
        .as_ref()
        .expect("the departure is recorded")
        .recorded_display(&survivor_uuid)
        .expect("the survivor is recorded");
    assert!(
        !desktops.contains(&minted),
        "a desktop being retired was recorded as the survivor's: {desktops:?}"
    );
    assert_ne!(shown, Some(minted), "nor as the one it shows");
    spaces_cleanup(&f, &[]);
}

/// A snapshot a window leaving took seconds ago belongs to that churn, not
/// to the next. A churn is a burst -- the window server moves a display's
/// windows within a few hundred milliseconds -- and the snapshot stayed
/// fresh for ten seconds, so an unplug a few seconds after a plug recorded
/// the trees the plug's stragglers had left: in the VM, one window of four
/// still in a tree, and the return, with no order to put back, reordered
/// the desktop (`long-absence`).
#[test]
fn a_window_leaving_after_a_quiet_spell_takes_a_new_pre_churn_snapshot() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    let first = f.reactor.display_archive.churn_began().expect("a snapshot was taken");

    // A few seconds of nothing, within the snapshot's lifetime but past
    // the end of its burst: no longer fresh for anyone who asks -- a
    // departure that moves a desktop whole never takes a new one.
    f.reactor.display_archive.backdate_pre_churn(std::time::Duration::from_secs(4));
    assert!(
        f.reactor.display_archive.fresh_pre_churn().is_none(),
        "a snapshot from a burst that is over still counted as fresh"
    );
    f.reactor.capture_pre_churn_layout();

    let now = f.reactor.display_archive.churn_began().expect("a snapshot stands");
    assert!(
        now.elapsed() < std::time::Duration::from_secs(1),
        "the next churn reused the last one's snapshot, taken {:?} ago",
        now.elapsed()
    );
    assert!(now > first - std::time::Duration::from_secs(4));
    spaces_cleanup(&f, &[]);
}

/// Within a burst the first snapshot stands: the windows moved after it
/// are the churn, and a snapshot retaken between two of them would record
/// a half-moved desktop.
#[test]
fn a_window_leaving_mid_burst_keeps_the_pre_churn_snapshot() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    f.reactor
        .display_archive
        .backdate_pre_churn(std::time::Duration::from_millis(300));
    let first = f.reactor.display_archive.churn_began().expect("a snapshot was taken");
    f.reactor.capture_pre_churn_layout();
    assert_eq!(f.reactor.display_archive.churn_began(), Some(first));
    spaces_cleanup(&f, &[]);
}

/// Another monitor on the same port while the recorded one is away: macOS
/// carries a window it remembers on the newcomer onto it, and the record,
/// which has the window on a desktop still here, puts it back. In the VM
/// a TextEdit went from the laptop's desktop to the second monitor's the
/// instant it attached, and was tiled there alone (`different-monitor`).
#[test]
fn a_window_carried_onto_a_display_the_record_does_not_know_is_sent_back() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);
    assert!(
        f.reactor.display_archive.record.is_some(),
        "the departure is recorded"
    );

    let newcomer = SpaceId::new(90);
    managed(vec![
        ("test-display-0", vec![space1(), space2(), space2_extra()]),
        ("test-display-other", vec![newcomer]),
    ]);
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let moves_before = sa::window_moves().len();
    f.reactor.keep_record_window_off_an_unknown_display(f.survivor, newcomer);

    assert!(
        sa::window_moves()[moves_before..].contains(&(survivor_wsid.as_u32(), space1().get())),
        "the window macOS carried onto the newcomer was not sent back: {:?}",
        &sa::window_moves()[moves_before..]
    );
    assert_eq!(
        f.reactor.display_archive.homing_destination(f.survivor),
        Some(space1()),
        "the send is not known to be on its way home, so leaving the newcomer's \
         desktop replaces the slot it is going back to"
    );
    spaces_cleanup(&f, &[]);
}

/// With no notice of the move at all: rift can learn that macOS carried a
/// window onto the arriving display only from the display change's own
/// refresh, so a report of the display set looks for such windows too.
#[test]
fn a_window_found_on_a_display_the_record_does_not_know_is_sent_back() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);
    let newcomer = SpaceId::new(90);
    managed(vec![
        ("test-display-0", vec![space1(), space2(), space2_extra()]),
        ("test-display-other", vec![newcomer]),
    ]);
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], newcomer);
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    let moves_before = sa::window_moves().len();
    f.reactor.keep_record_windows_off_unknown_displays();
    assert!(
        sa::window_moves()[moves_before..].contains(&(survivor_wsid.as_u32(), space1().get())),
        "a record window the window server has on the newcomer was left there: {:?}",
        &sa::window_moves()[moves_before..]
    );
    spaces_cleanup(&f, &[]);
}

/// A commute: the office monitor leaves, a home monitor the record has
/// never seen arrives and leaves in its turn. The record stays the
/// office's -- coming back to the office must not wait on the home
/// monitor -- but its picture of the laptop is taken again: settling from
/// the one from when the office left moved every laptop window onto
/// desktop ids from then, out of their trees (`commute`: three TextEdits
/// came back floating). The office's windows keep their home.
#[test]
fn a_monitor_the_record_never_saw_leaving_refreshes_the_laptop_not_the_office() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);
    if let Some(record) = f.reactor.display_archive.record.as_mut() {
        record.clear_pass_for_test();
    }
    assert_eq!(
        f.reactor.display_archive.record.as_ref().unwrap().recorded_desktop(f.exiled[0]),
        Some(space2())
    );

    // The record's picture of the laptop is out of date: it has the
    // laptop's window on a desktop id from when the office left.
    let stale = SpaceId::new(26);
    if let Some(record) = f.reactor.display_archive.record.as_mut() {
        record.file_window_for_test(f.survivor, stale);
    }
    let laptop_now = space1();

    let home_desktop = SpaceId::new(70);
    f.reactor.display_archive.whole_displays = Some(vec![
        // macOS parks the office's desktops on the laptop while it is
        // away; they are still the office's.
        super::super::display_record::RecordedDisplay {
            uuid: "test-display-0".to_string(),
            desktops: vec![laptop_now, space2(), space2_extra()],
            shown: Some(laptop_now),
        },
        super::super::display_record::RecordedDisplay {
            uuid: "test-display-home".to_string(),
            desktops: vec![home_desktop],
            shown: Some(home_desktop),
        },
    ]);
    f.reactor.display_archive.clear_pre_churn_for_test();
    f.reactor.record_departure(vec!["test-display-home".to_string()], &[
        "test-display-0".to_string()
    ]);

    let record = f.reactor.display_archive.record.as_ref().expect("the record stands");
    assert_eq!(
        record.display_uuids(),
        vec!["test-display-0", DISPLAY2],
        "the home monitor is no part of the record"
    );
    assert_eq!(
        record.recorded_desktop(f.survivor),
        Some(laptop_now),
        "the laptop's window is filed where it is now, not where it was when the office left"
    );
    assert_eq!(
        record.recorded_desktop(f.exiled[0]),
        Some(space2()),
        "an office window waiting on the laptop still belongs on the office desktop"
    );
    assert_eq!(
        record.recorded_desktops("test-display-0"),
        vec![laptop_now],
        "the office's desktops parked on the laptop are not taken as the laptop's"
    );
    assert_eq!(record.recorded_desktops(DISPLAY2), vec![
        space2(),
        space2_extra()
    ]);
    spaces_cleanup(&f, &[]);
}

/// A window carried onto a display the record does not know goes back to
/// its home -- and when macOS has replaced that home since, to wherever
/// the windows recorded on it went. A display arriving as main replaces
/// the laptop's desktop; the tiled windows travel with the replacement,
/// and a floating one carried to the arriving display had nowhere to go
/// back to (`commute`: a TextEdit alone on the home monitor's desktop).
#[test]
fn a_window_whose_home_was_replaced_goes_where_its_neighbours_went() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);
    let gone = SpaceId::new(77);
    let replacement = space1();
    if let Some(record) = f.reactor.display_archive.record.as_mut() {
        record.clear_pass_for_test();
        record.file_window_for_test(f.survivor, gone);
        for wid in &f.exiled {
            record.file_window_for_test(*wid, gone);
        }
    }
    let newcomer = SpaceId::new(90);
    managed(vec![
        ("test-display-0", vec![replacement, space2_extra()]),
        ("test-display-other", vec![newcomer]),
    ]);
    set_window_spaces(&f.exiled_wsids, replacement);
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], newcomer);
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    let moves_before = sa::window_moves().len();

    f.reactor.keep_record_window_off_an_unknown_display(f.survivor, newcomer);

    assert!(
        sa::window_moves()[moves_before..].contains(&(survivor_wsid.as_u32(), replacement.get())),
        "the window was left on the unknown display: {:?}",
        &sa::window_moves()[moves_before..]
    );
    spaces_cleanup(&f, &[]);
}

/// An arrival's record is left to its own pass. Its "unknown" display is
/// the one arriving, and macOS handing it the desktop the laptop was
/// showing is exactly what that pass has its own rule for; taking the
/// windows off it here overruled that rule.
#[test]
fn an_arrivals_record_does_not_pull_windows_off_the_arriving_display() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);
    f.reactor
        .display_archive
        .record
        .as_mut()
        .expect("recorded")
        .mark_arrival_for_test();
    let newcomer = SpaceId::new(90);
    managed(vec![
        ("test-display-0", vec![space1(), space2(), space2_extra()]),
        ("test-display-other", vec![newcomer]),
    ]);
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], newcomer);
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    let moves_before = sa::window_moves().len();
    f.reactor.keep_record_windows_off_unknown_displays();
    f.reactor.keep_record_window_off_an_unknown_display(f.survivor, newcomer);
    assert!(sa::window_moves()[moves_before..].is_empty());
    spaces_cleanup(&f, &[]);
}

/// The same window moved by the user once the change has settled is theirs.
#[test]
fn a_window_moved_onto_an_unknown_display_after_the_change_stays() {
    let mut f = spaces_fixture();
    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);
    let newcomer = SpaceId::new(90);
    managed(vec![
        ("test-display-0", vec![space1(), space2(), space2_extra()]),
        ("test-display-other", vec![newcomer]),
    ]);
    crate::sys::display_churn::set_since_windows_last_moved(Some(std::time::Duration::from_secs(
        120,
    )));
    let moves_before = sa::window_moves().len();
    f.reactor.keep_record_window_off_an_unknown_display(f.survivor, newcomer);
    assert!(sa::window_moves()[moves_before..].is_empty());
    spaces_cleanup(&f, &[]);
}

/// No stand-in for a desktop that had no windows. The laptop's own
/// desktop can be an empty one macOS minted when an arrival took the one
/// it was showing; macOS reaps it at the next unplug, and rift made a
/// stand-in "for the windows of" it every time -- one of which was left
/// after the last unplug, a desktop more than before the display was
/// ever plugged in (`plain-replug` workspace leak).
#[test]
fn an_empty_desktop_macos_reaps_at_a_departure_gets_no_stand_in() {
    let mut f = spaces_fixture();
    let empty = SpaceId::new(77);
    let mut whole = f.reactor.display_archive.whole_displays.clone().expect("a whole set");
    let survivor = whole
        .iter()
        .position(|d| d.desktops.contains(&space1()))
        .expect("the survivor is in the whole set");
    whole[survivor].desktops.push(empty);
    f.reactor.display_archive.whole_displays = Some(whole);
    sa::set_next_created_space(Some(99));

    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);

    let record = f.reactor.display_archive.record.as_ref().expect("the departure is recorded");
    assert_eq!(
        record.stand_in_for(empty),
        None,
        "a stand-in was made for a desktop that had no windows"
    );
    spaces_cleanup(&f, &[]);
}

/// A window on a desktop rift has never shown must still come home.
///
/// The departure record was built from the layout trees, and the trees
/// speak only for desktops the workspace manager has initialised -- which
/// in practice means desktops that have been shown. A window on a desktop
/// that never has is in no tree, and `query windows` calls it tiled
/// because it is not in the floating set either, so it looked accounted
/// for and was not: the record simply had no entry for it, and a churn
/// that merged it onto the survivor had nothing to put it back with.
///
/// Found in the guest by instrumenting the record with what it missed:
/// three windows recorded where the display set held five, naming the two.
/// From the outside it is a window that does not travel with the desktop
/// it shared, which is what the grouping check had been reporting.
#[test]
fn a_window_on_a_desktop_with_no_tree_is_still_recorded_at_departure() {
    let mut f = spaces_fixture();
    // Tracked, on the second display's spare desktop, and in no tree:
    // `place` in the fixture assigns to a workspace, and this does not.
    let stray = WindowId::new(1, 9);
    let stray_wsid = WindowServerId::new(109);
    f.reactor.add_test_window(
        stray,
        stray_wsid,
        Some(space2_extra()),
        CGRect::new(CGPoint::new(1500., 10.), CGSize::new(400., 300.)),
    );
    set_window_spaces(&[stray_wsid], space2_extra());
    assert!(
        !f.reactor.layout_manager.layout_engine.is_window_floating(stray),
        "the case only bites for a window that is not floating either"
    );

    // A real churn takes this as the window server starts moving windows;
    // the fixture drives it by hand because nothing here leaves a tree.
    f.reactor.capture_pre_churn_layout();
    unplug(&mut f);

    let record = f.reactor.display_archive.record().expect("the departure is recorded");
    assert_eq!(
        record.desired(stray),
        Some(space2_extra()),
        "a window in no tree was left out of the record, so nothing could \
         put it back on the desktop it was on"
    );
    spaces_cleanup(&f, &[stray_wsid]);
}

#[test]
fn spaces_mode_puts_a_destroyed_departed_desktop_back_on_replug() {
    let mut f = spaces_fixture();
    // The second display goes and macOS destroys its desktop outright,
    // dumping its windows on the survivor.
    unplug(&mut f);
    assert!(
        sa::window_moves().is_empty(),
        "nothing is moved while the display is away"
    );
    assert!(f.reactor.display_archive.record().is_some());

    // It comes back with a fresh desktop.
    managed(vec![
        ("test-display-0", vec![space1()]),
        (DISPLAY2, vec![space2_returned()]),
    ]);
    replug(&mut f);
    let expected: Vec<(u32, u64)> = f
        .exiled_wsids
        .iter()
        .map(|wsid| (wsid.as_u32(), space2_returned().get()))
        .collect();
    assert_eq!(
        sorted_moves(),
        expected,
        "every exiled window is sent to the fresh desktop"
    );

    windows_land(&mut f);
    assert!(f.reactor.display_archive.is_empty());
    for wid in &f.exiled {
        assert_eq!(
            f.reactor.assigned_space_for_window_id(*wid),
            Some(space2_returned())
        );
    }
    assert_eq!(
        f.reactor.assigned_space_for_window_id(f.survivor),
        Some(space1())
    );
    assert_eq!(
        test_layout(&mut f.reactor, space2_returned(), screen2()),
        f.layout_before,
        "the departed display's layout is back on its fresh desktop"
    );
    spaces_cleanup(&f, &[]);
}

/// A desktop the user deactivated (SP-11) is still deactivated once the
/// record has carried its tree onto the desktop its display comes back with,
/// and onto the stand-in it was kept on meanwhile: the record's remaps move
/// what upstream's own move, not the tree alone.
#[test]
fn a_deactivated_desktop_stays_deactivated_across_the_return() {
    use crate::model::space_activation::{SpaceActivationConfig, ToggleSpaceContext};
    let cfg = SpaceActivationConfig {
        default_disable: false,
        one_space: false,
    };
    for stand_in in [false, true] {
        let mut f = spaces_fixture();
        f.reactor
            .space_activation_policy
            .toggle_space_activated(cfg, ToggleSpaceContext {
                space: space2(),
                display_uuid: Some(DISPLAY2.to_string()),
            });
        let made = SpaceId::new(41);
        if stand_in {
            sa::set_next_created_space(Some(made.get()));
            managed(vec![("test-display-0", vec![space1(), space2_extra()])]);
        }
        unplug(&mut f);
        let active = |f: &Fixture, space: SpaceId, display: &str| {
            f.reactor
                .space_activation_policy
                .compute_active_spaces(cfg, &[Some(space)], &[Some(display.to_string())])
        };
        if stand_in {
            assert_eq!(
                f.reactor.display_archive.record().expect("the record stands").made_desktops(),
                vec![made]
            );
            assert_eq!(
                active(&f, made, "test-display-0"),
                vec![None],
                "the stand-in was activated"
            );
        }
        managed(vec![
            ("test-display-0", vec![space1()]),
            (DISPLAY2, vec![space2_returned()]),
        ]);
        replug(&mut f);
        windows_land(&mut f);

        assert_eq!(
            active(&f, space2_returned(), DISPLAY2),
            vec![None],
            "the desktop came back activated (stand-in: {stand_in})"
        );
        spaces_cleanup(&f, &[]);
    }
}

/// Drive the whole round trip and leave the pass finished, with the
/// scripting addition log cleared so only what follows shows up in it.
fn round_trip(f: &mut Fixture) {
    unplug(f);
    managed(vec![
        ("test-display-0", vec![space1()]),
        (DISPLAY2, vec![space2_returned()]),
    ]);
    replug(f);
    windows_land(f);
    assert!(f.reactor.display_archive.is_empty(), "the pass is over");
    sa::set_available(true);
}

/// The return pass waits only for the windows that looked wrong at the
/// instant it ran, and the window server goes on reassigning desktops
/// after it has finished. A window it moves in that moment used to be
/// left there for good: everything that knew where the window belonged
/// was dropped along with the record. Reproduced from a host trace where
/// a window arrived on the wrong desktop 1.24s after `pass_done` and
/// stayed wrong until the user moved it back by hand.
#[test]
fn a_window_the_window_server_moves_after_the_return_is_sent_home() {
    let mut f = spaces_fixture();
    round_trip(&mut f);

    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    let stray = f.exiled_wsids[0];
    set_window_spaces(&[stray], space1());
    f.reactor.handle_event(Event::WindowServerAppeared(
        stray,
        space1(),
        SpaceEventKind::User,
    ));

    assert_eq!(
        sa::window_moves(),
        vec![(stray.as_u32(), space2_returned().get())],
        "the window goes back to the desktop the record had for it"
    );
    spaces_cleanup(&f, &[]);
}

/// The same arrival with the window server quiet is the user moving the
/// window, and it stays where they put it.
#[test]
fn a_window_moved_after_the_return_with_the_window_server_quiet_stays_put() {
    let mut f = spaces_fixture();
    round_trip(&mut f);

    crate::sys::display_churn::set_since_windows_last_moved(None);
    let stray = f.exiled_wsids[0];
    set_window_spaces(&[stray], space1());
    f.reactor.handle_event(Event::WindowServerAppeared(
        stray,
        space1(),
        SpaceEventKind::User,
    ));

    assert!(
        sa::window_moves().is_empty(),
        "a window the user moves is left alone"
    );
    spaces_cleanup(&f, &[]);
}

/// The window is taken home once. If the window server puts it back on
/// the wrong desktop again, rift does not answer -- two of them moving
/// the same window in turn is worse than the window being wrong.
#[test]
fn a_window_is_only_sent_home_once_after_the_return() {
    let mut f = spaces_fixture();
    round_trip(&mut f);

    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    let stray = f.exiled_wsids[0];
    for _ in 0..3 {
        set_window_spaces(&[stray], space1());
        f.reactor.handle_event(Event::WindowServerAppeared(
            stray,
            space1(),
            SpaceEventKind::User,
        ));
    }

    assert_eq!(
        sa::window_moves().len(),
        1,
        "one correction, however often the window server insists"
    );
    spaces_cleanup(&f, &[]);
}

/// macOS does not carry the desktop a departing display was showing over
/// to the survivor: it destroys that one and merges its windows into
/// whatever the survivor is showing, while the display's other desktops
/// migrate with their ids intact. Those windows are stranded exactly as
/// the survivor's own are after a takeover — on top of somebody else's
/// layout — but the settle used to look for destroyed desktops only among
/// the survivor's, so it found none and left them there.
#[test]
fn a_departed_displays_destroyed_desktop_gets_a_desktop_of_its_own() {
    let mut f = spaces_fixture();
    let made = SpaceId::new(41);
    sa::set_next_created_space(Some(made.get()));
    // The spare desktop migrates to the survivor keeping its id; the one
    // the display was showing is gone, and its windows are on `space1`.
    managed(vec![("test-display-0", vec![space1(), space2_extra()])]);
    unplug(&mut f);

    assert_eq!(
        f.reactor.display_archive.record().expect("the record stands").made_desktops(),
        vec![made],
        "the destroyed desktop gets one made to stand in for it"
    );
    let expected: Vec<(u32, u64)> =
        f.exiled_wsids.iter().map(|wsid| (wsid.as_u32(), made.get())).collect();
    assert_eq!(
        sorted_moves(),
        expected,
        "its windows go there rather than staying on the survivor's desktop"
    );
    spaces_cleanup(&f, &[]);
}

/// Every destroyed desktop that had windows gets one, not only the first.
/// Undocking from two monitors destroys the desktop each was showing;
/// with a stand-in for the first alone, the second's window was left
/// merged among the laptop's, out of any tree (`dock-two-monitors`: a
/// Safari came back floating).
#[test]
fn every_destroyed_desktop_with_windows_gets_a_desktop_of_its_own() {
    let mut f = spaces_fixture();
    let (first, second) = (SpaceId::new(41), SpaceId::new(42));
    sa::set_next_created_spaces(vec![first.get(), second.get()]);
    // One of the departing display's windows lives on its other desktop.
    let apart = f.exiled[2];
    let apart_wsid = f.exiled_wsids[2];
    f.reactor
        .handle_test_layout_event(LayoutEvent::WindowRemovedPreserveFloating(apart));
    let workspace = f.reactor.test_workspace(space2_extra(), 0);
    assert!(f.reactor.assign_test_window_to_workspace(space2_extra(), apart, workspace));
    set_window_spaces(&[apart_wsid], space2_extra());
    // Taking it out of its tree read as the start of a churn and was
    // snapshotted; the state to record is the one after the move.
    f.reactor.display_archive.clear_pre_churn_for_test();
    f.reactor.capture_pre_churn_layout();
    // Both of the display's desktops are gone; its windows are on space1.
    managed(vec![("test-display-0", vec![space1()])]);
    // As `unplug`, but the window apart comes from the other desktop.
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&f.exiled_wsids, space1());
    set_space_window_list_for_space_override(
        space1().get(),
        Some(
            std::iter::once(survivor_wsid)
                .chain(f.exiled_wsids.iter().copied())
                .map(|wsid| wsid.as_u32())
                .collect(),
        ),
    );
    let moved = f
        .exiled_wsids
        .iter()
        .map(|wsid| {
            let from = if *wsid == apart_wsid {
                space2_extra()
            } else {
                space2()
            };
            (*wsid, from, space1())
        })
        .collect();
    let window_spaces = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space1())))
        .collect();
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(space1())],
        moved,
        window_spaces,
    ));

    assert_eq!(
        f.reactor.display_archive.record().expect("the record stands").made_desktops(),
        vec![first, second],
        "each destroyed desktop gets one made to stand in for it"
    );
    let moves = sorted_moves();
    assert!(
        moves.contains(&(apart_wsid.as_u32(), second.get())),
        "the second desktop's window was left merged among the survivor's: {moves:?}"
    );
    assert!(
        moves.contains(&(f.exiled_wsids[0].as_u32(), first.get())),
        "the first desktop's windows go to its stand-in: {moves:?}"
    );
    spaces_cleanup(&f, &[apart_wsid]);
}

/// A desktop that keeps its display needs nothing made for it, and one
/// that went empty needs nothing either — an empty desktop is the first
/// thing the window server reaps, so making one to stand in for it just
/// feeds the reaper.
#[test]
fn a_departed_displays_empty_destroyed_desktop_gets_no_desktop() {
    let mut f = spaces_fixture();
    sa::set_next_created_space(Some(SpaceId::new(41).get()));
    // This time the showing desktop migrates and the spare — which never
    // held a window — is the one macOS destroys.
    managed(vec![("test-display-0", vec![space1(), space2()])]);
    unplug(&mut f);

    assert!(
        f.reactor
            .display_archive
            .record()
            .expect("the record stands")
            .made_desktops()
            .is_empty(),
        "nothing was stranded, so nothing is made"
    );
    assert!(sa::window_moves().is_empty());
    spaces_cleanup(&f, &[]);
}

/// A report can carry a departure and a return at once — a pseudo
/// display appearing and going again across a replug does exactly that.
/// Settling for the departure then would file the desktops macOS mints
/// for the return among those seen while a display was away, and the
/// return would no longer know them for the replacements they are: the
/// destroyed desktop would stand on its stopgap for good, with macOS's
/// new one left empty beside it.
#[test]
fn a_settle_does_nothing_once_every_display_is_back() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );
    assert!(
        f.reactor.display_archive.record().is_some(),
        "the takeover took a record"
    );

    // Both displays on screen again, the returning one listing the
    // desktop macOS minted for it.
    let fresh = SpaceId::new(13);
    managed(vec![
        ("test-display-0", vec![space2(), space2_extra()]),
        (DISPLAY2, vec![fresh]),
    ]);
    let screens =
        make_screen_snapshots(vec![screen1(), screen2()], vec![Some(space2()), Some(fresh)]);
    f.reactor.settle_after_departure(&mut Changes::default(), &screens);
    assert!(
        !f.reactor.display_archive.record().unwrap().has_seen(fresh),
        "the desktop minted for the return is not filed among those seen while away"
    );
    spaces_cleanup(&f, &[survivor_wsid]);
}

/// Which desktops may be retired at a return turns on who made them, and
/// the only honest witness is the window server's own account of when it
/// last moved windows for a reconfiguration. A desktop that appears while
/// it is still reshuffling is macOS's — it mints them freely across a
/// reconfiguration and never takes them away again — and one that appears
/// while it is quiet is the user's, and is kept whether or not it is empty.
#[test]
fn only_the_desktops_macos_mints_mid_churn_are_up_for_retirement() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    // The user makes one while the window server is quiet.
    let theirs = SpaceId::new(31);
    crate::sys::display_churn::set_since_windows_last_moved(None);
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![
                space2(),
                space2_extra(),
                theirs,
            ]);
        },
    ));

    // macOS mints one while it is still reshuffling.
    let macos = SpaceId::new(32);
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![
                space2(),
                space2_extra(),
                theirs,
                macos,
            ]);
        },
    ));

    let record = f.reactor.display_archive.record().unwrap();
    assert!(
        !record.has_minted(theirs),
        "a desktop that appeared while the window server was quiet is the user's"
    );
    assert!(
        record.has_minted(macos),
        "a desktop that appeared mid-reshuffle is macOS's"
    );
    // Still the user's on a later sighting: only the first one counts.
    assert!(
        !record.has_minted(theirs),
        "a desktop is judged by its first sighting, not its later ones"
    );
    spaces_cleanup(&f, &[survivor_wsid]);
}

/// The return waits for every recorded display, which is what makes it
/// one coherent diff. A display that never comes back then holds it up
/// for good — a laptop screen opened out of clamshell and shut again is
/// in the record and then gone, and nothing is ever put back. Being
/// listed by the window server at all is the test: mid-churn a display
/// is listed but shows nothing, while a disabled or unplugged one is not
/// listed.
#[test]
fn a_display_the_window_server_stops_listing_is_given_up_on() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );
    assert!(
        f.reactor.display_archive.record().unwrap().display_uuids().contains(&DISPLAY2),
        "the departed display is in the record, and the return waits for it"
    );

    // The window server lists only the survivor: the other display is
    // not off, it is gone.
    let listed: HashSet<String> = std::iter::once("test-display-0".to_string()).collect();
    let dropped = f
        .reactor
        .display_archive
        .record_mut()
        .unwrap()
        .give_up_on_displays_gone_for_good(&listed);
    assert!(
        dropped.is_empty(),
        "a gap this short is a churn, not a departure"
    );

    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .backdate_absence(std::time::Duration::from_secs(180));
    let dropped = f
        .reactor
        .display_archive
        .record_mut()
        .unwrap()
        .give_up_on_displays_gone_for_good(&listed);
    assert_eq!(
        dropped.iter().map(|d| d.uuid.as_str()).collect::<Vec<_>>(),
        vec![DISPLAY2],
        "a display gone this long is given up on"
    );
    assert!(
        !f.reactor.display_archive.record().unwrap().display_uuids().contains(&DISPLAY2),
        "and the return no longer waits for it"
    );

    // The survivor is never given up on, however long it goes unlisted.
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .give_up_on_displays_gone_for_good(&HashSet::default());
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .backdate_absence(std::time::Duration::from_secs(180));
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .give_up_on_displays_gone_for_good(&HashSet::default());
    assert!(
        f.reactor
            .display_archive
            .record()
            .unwrap()
            .display_uuids()
            .contains(&"test-display-0"),
        "the survivor is never given up on"
    );
    spaces_cleanup(&f, &[survivor_wsid]);
}

#[test]
fn spaces_mode_puts_the_survivors_window_back_after_a_takeover() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());
    let made = SpaceId::new(23);
    sa::set_next_created_space(Some(made.get()));

    // The churn merges the survivor's window into the main space before
    // the display change is seen, and rift follows it.
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra(), made],
        merged.clone(),
    );

    // Settled: a desktop made for the survivor's window, put first with
    // the visitors walked behind it, the window sent there, and the
    // survivor switched to it, since that is what it was showing.
    assert_eq!(
        sa::space_creations(),
        vec![space2_extra().get()],
        "made after the last visitor"
    );
    assert_eq!(sa::window_moves(), vec![(survivor_wsid.as_u32(), made.get())]);
    assert_eq!(
        sa::space_moves(),
        vec![
            (space2().get(), made.get()),
            (space2_extra().get(), space2().get())
        ],
        "the visitors are walked behind the made desktop, in order"
    );
    assert_eq!(sa::space_focuses(), vec![made.get()]);
    for wid in &f.exiled {
        assert_eq!(
            f.reactor.assigned_space_for_window_id(*wid),
            Some(space2()),
            "the visitors keep their desktop"
        );
    }
    // The window arrives; the destroyed desktop's tree is put back on
    // the made one.
    set_window_spaces(&[survivor_wsid], made);
    let on_made: Vec<_> = std::iter::once((survivor_wsid, made))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(made)],
        vec![(survivor_wsid, space2(), made)],
        on_made,
    ));
    assert!(
        f.reactor.display_archive.record().is_some(),
        "the record lives on while the display is away"
    );
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(made));
    assert_eq!(
        test_layout(&mut f.reactor, made, screen1()),
        survivor_layout,
        "the survivor's layout is on its made desktop"
    );

    // Back: macOS takes the made desktop along with the main display's
    // and gives the survivor a fresh one; the main display comes back
    // showing a different desktop than it left on — the made one, first
    // in the list it took along — and the switch back that rift orders
    // has not landed by the time the return is over.
    let fresh = SpaceId::new(13);
    crate::sys::screen::set_current_space_override(DISPLAY2, Some(made.get()));
    let moves_before = sa::window_moves().len();
    let focuses_before = sa::space_focuses().len();
    let space_moves_before = sa::space_moves().len();
    let back: Vec<_> = std::iter::once((survivor_wsid, made))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    replug_after_takeover(
        &mut f,
        vec![fresh],
        vec![space2(), space2_extra(), made],
        (fresh, space2_extra()),
        back,
    );
    assert_eq!(
        &sa::window_moves()[moves_before..],
        &[(survivor_wsid.as_u32(), fresh.get())],
        "only the survivor's window moves, to the fresh desktop"
    );
    assert_eq!(
        sa::space_moves().len(),
        space_moves_before,
        "the made desktop is not mistaken for one of the user's"
    );
    assert!(
        sa::space_focuses()[focuses_before..].contains(&space2().get()),
        "the main display is switched back to the desktop it was showing"
    );

    let landed: Vec<_> = std::iter::once((survivor_wsid, fresh))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    land(&mut f, (fresh, space2()), landed);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(fresh));
    assert_eq!(
        test_layout(&mut f.reactor, fresh, screen1()),
        survivor_layout,
        "the destroyed desktop's layout is on the fresh one"
    );
    assert_eq!(
        test_layout(&mut f.reactor, space2(), screen2()),
        f.layout_before,
        "the main display's layout is intact"
    );
    assert!(
        sa::space_destroys().is_empty(),
        "the made desktop is not destroyed while the main display still shows it"
    );
    // The switch lands; the next space change retires it.
    crate::sys::screen::set_current_space_override(DISPLAY2, None);
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(fresh), Some(space2())],
        |_| {},
    ));
    assert_eq!(
        sa::space_destroys(),
        vec![made.get()],
        "the made desktop is destroyed once nothing shows it"
    );
    // And is forgotten with it. Nothing can ever return to a destroyed
    // desktop's id, so workspaces left keyed on it are unreachable -- but
    // they used to stay, and the workspace count climbed by one for every
    // churn cycle that made and unmade a desktop and never came back down.
    // That is what the harness reports as a workspace leak.
    assert!(
        !f.reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .initialized_spaces()
            .contains(&made),
        "the destroyed desktop's workspaces go with it"
    );
    spaces_cleanup(&f, &[]);
}

#[test]
fn spaces_mode_restores_the_layout_of_a_window_macos_put_back_itself() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    // Back: the window is already on the fresh desktop, and rift has
    // already filed it under a workspace it made for that desktop.
    let fresh = SpaceId::new(13);
    let workspace = f.reactor.test_workspace(fresh, 0);
    assert!(f.reactor.assign_test_window_to_workspace(fresh, f.survivor, workspace));
    let back: Vec<_> = std::iter::once((survivor_wsid, fresh))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    replug_after_takeover(
        &mut f,
        vec![fresh],
        vec![space2(), space2_extra()],
        (fresh, space2()),
        back.clone(),
    );
    assert!(sa::window_moves().is_empty(), "nothing needs moving");
    if !f.reactor.display_archive.is_empty() {
        land(&mut f, (fresh, space2()), back);
    }
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(fresh));
    assert_eq!(
        test_layout(&mut f.reactor, fresh, screen1()),
        survivor_layout,
        "the destroyed desktop's layout is restored around the window macOS put back"
    );
    spaces_cleanup(&f, &[]);
}

/// A desktop the user rearranges while the display is away keeps the
/// arrangement when the display is back, scaled to that screen, while
/// an untouched desktop gets its tree from the record. The command puts
/// the tree from the departure back on demand.
/// The other side of the same coin. A reordering nobody asked for is the
/// window server rebuilding a tree during the churn, and it has to be put
/// back -- but it is indistinguishable, after the fact, from the user
/// swapping two windows: the same windows, a different order. Reading
/// every difference as the user's is why a plain replug came back with
/// every window kept and its slots shuffled.
#[test]
fn a_reordering_nobody_asked_for_is_put_back() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    // The same reordering as the test above, but reaching around the
    // reactor: nothing tells the record a command was issued, which is
    // exactly the position a churn leaves it in.
    let survivor = f.survivor;
    let order = move |layout: &[(WindowId, CGRect)]| -> Vec<WindowId> {
        layout.iter().map(|(wid, _)| *wid).filter(|wid| *wid != survivor).collect()
    };
    let first = order(&f.layout_before)[0];
    f.reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space2(), first));
    let _ = f.reactor.layout_manager.layout_engine.handle_command(
        &mut f.reactor.state.windows,
        Some(space2()),
        &[space2()],
        &crate::common::collections::HashMap::default(),
        LayoutCommand::MoveNode(Direction::Right),
    );
    assert_ne!(
        order(&test_layout(&mut f.reactor, space2(), screen2())),
        order(&f.layout_before),
        "the reordering must have taken effect, or this tests nothing"
    );

    let fresh = SpaceId::new(13);
    let now: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    replug_after_takeover(
        &mut f,
        vec![fresh],
        vec![space2(), space2_extra()],
        (fresh, space2()),
        now,
    );
    // Let the return pass finish, as its sibling above does. Asserting
    // before it did was asserting against whatever tree the workspace
    // last had at this screen size -- which happened to be the recorded
    // order, and passed for that reason alone. The record is what is
    // supposed to put the order back, so the record is what gets tested.
    let landed: Vec<_> = std::iter::once((survivor_wsid, fresh))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    land(&mut f, (fresh, space2()), landed);

    assert_eq!(
        order(&test_layout(&mut f.reactor, space2(), screen2())),
        order(&f.layout_before),
        "the recorded order comes back, because nothing asked for the other one"
    );
    spaces_cleanup(&f, &[]);
}

#[test]
fn spaces_mode_keeps_a_desktop_rearranged_while_away_and_can_put_it_back() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    // Shown on the laptop, the main display's desktop is rearranged:
    // its first window is moved right, past the next of its own.
    let survivor = f.survivor;
    let order = move |layout: &[(WindowId, CGRect)]| -> Vec<WindowId> {
        layout.iter().map(|(wid, _)| *wid).filter(|wid| *wid != survivor).collect()
    };
    let first = order(&f.layout_before)[0];
    f.reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space2(), first));
    // Through the reactor, not straight into the layout engine. The record
    // learns that a reordering was asked for from the command passing
    // through, and a test that reaches around that is testing a path no
    // user takes -- reordering by hand and by churn are indistinguishable
    // once they have happened.
    let _ = f.reactor.handle_event(Event::Command(Command::Layout(LayoutCommand::MoveNode(
        Direction::Right,
    ))));
    let rearranged = order(&test_layout(&mut f.reactor, space2(), screen2()));
    assert_ne!(
        rearranged,
        order(&f.layout_before),
        "the rearrangement must change the order"
    );

    let fresh = SpaceId::new(13);
    let now: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    replug_after_takeover(
        &mut f,
        vec![fresh],
        vec![space2(), space2_extra()],
        (fresh, space2()),
        now,
    );
    let landed: Vec<_> = std::iter::once((survivor_wsid, fresh))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    land(&mut f, (fresh, space2()), landed);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(
        order(&test_layout(&mut f.reactor, space2(), screen2())),
        rearranged,
        "the rearranged desktop goes back to its display as the user left it"
    );

    // On demand, the tree from the departure is put back.
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(fresh), Some(space2())],
        |state| {
            state.command_space = Some(space2());
        },
    ));
    f.reactor.handle_event(Event::Command(super::Command::Reactor(
        super::ReactorCommand::RestoreDepartureLayout,
    )));
    assert_eq!(
        test_layout(&mut f.reactor, space2(), screen2()),
        f.layout_before,
        "the departure's layout is back"
    );
    spaces_cleanup(&f, &[]);
}

/// The window server goes on moving windows between desktops for a long
/// time after a display change — far past `CHURN_SETTLE`, which measures
/// from rift's own last sighting of a reshuffle. Over a long absence its
/// shuffling would otherwise be written into the record as the user's
/// intent, and every later pass would faithfully put a desktop's worth of
/// windows somewhere the user never asked for.
#[test]
fn a_window_the_window_server_is_still_moving_is_not_taken_for_the_users() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    // Long enough since rift last saw a reshuffle, but the window server
    // says it is still moving windows for the reconfiguration.
    let moved = f.exiled[0];
    let moved_wsid = f.exiled_wsids[0];
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .backdate(std::time::Duration::from_secs(30));
    crate::sys::display_churn::set_since_windows_last_moved(Some(std::time::Duration::from_secs(
        1,
    )));
    set_window_spaces(&[moved_wsid], space2_extra());
    f.reactor.handle_event(Event::WindowServerAppeared(
        moved_wsid,
        space2_extra(),
        SpaceEventKind::User,
    ));
    assert_ne!(
        f.reactor.display_archive.record().unwrap().recorded_desktop(moved),
        Some(space2_extra()),
        "the window server's own shuffling is not the user's intent"
    );

    // Once it has stopped, the same arrival is the user's.
    crate::sys::display_churn::set_since_windows_last_moved(None);
    f.reactor.handle_event(Event::WindowServerAppeared(
        moved_wsid,
        space2_extra(),
        SpaceEventKind::User,
    ));
    assert_eq!(
        f.reactor.display_archive.record().unwrap().recorded_desktop(moved),
        Some(space2_extra()),
        "with the window server quiet the record follows the user"
    );
    spaces_cleanup(&f, &[survivor_wsid]);
}

#[test]
fn spaces_mode_leaves_a_window_where_the_user_put_it_while_away() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    // Well after the churn, the user drags one of the visitors to the
    // other visiting desktop.
    let moved = f.exiled[0];
    let moved_wsid = f.exiled_wsids[0];
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .backdate(std::time::Duration::from_secs(30));
    set_window_spaces(&[moved_wsid], space2_extra());
    f.reactor.handle_event(Event::WindowServerAppeared(
        moved_wsid,
        space2_extra(),
        SpaceEventKind::User,
    ));
    assert_eq!(
        f.reactor.display_archive.record().unwrap().recorded_desktop(moved),
        Some(space2_extra()),
        "the record follows the user"
    );

    let fresh = SpaceId::new(13);
    let now: Vec<_> = [(survivor_wsid, space2()), (moved_wsid, space2_extra())]
        .into_iter()
        .chain(f.exiled_wsids[1..].iter().map(|wsid| (*wsid, space2())))
        .collect();
    replug_after_takeover(
        &mut f,
        vec![fresh],
        vec![space2(), space2_extra()],
        (fresh, space2()),
        now.clone(),
    );
    assert_eq!(
        sa::window_moves(),
        vec![(survivor_wsid.as_u32(), fresh.get())],
        "the window the user moved is left where it is"
    );

    let landed: Vec<_> = now
        .into_iter()
        .map(|(wsid, space)| {
            if wsid == survivor_wsid {
                (wsid, fresh)
            } else {
                (wsid, space)
            }
        })
        .collect();
    land(&mut f, (fresh, space2()), landed);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(
        f.reactor.assigned_space_for_window_id(moved),
        Some(space2_extra())
    );
    spaces_cleanup(&f, &[]);
}
/// Sets up a takeover, files a move of rift's own for one of the visitors
/// to `sent_to`, and has the window then turn up on the other visiting
/// desktop well after the churn. Answers where the record has it, and
/// where it had it before.
fn recorded_after_arrival_following_own_move(
    sent_to: SpaceId,
) -> (Option<SpaceId>, Option<SpaceId>) {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    let moved = f.exiled[0];
    let moved_wsid = f.exiled_wsids[0];
    let record = f.reactor.display_archive.record_mut().unwrap();
    record.backdate(std::time::Duration::from_secs(30));
    record.note_own_move(moved, sent_to);
    let before = record.recorded_desktop(moved);
    set_window_spaces(&[moved_wsid], space2_extra());
    f.reactor.handle_event(Event::WindowServerAppeared(
        moved_wsid,
        space2_extra(),
        SpaceEventKind::User,
    ));
    let after = f.reactor.display_archive.record().unwrap().recorded_desktop(moved);
    spaces_cleanup(&f, &[survivor_wsid]);
    (after, before)
}

/// A move of rift's that changed nothing -- macOS had already put the
/// window there -- never reports an arrival. Its entry stood until the
/// window next moved, and took the user's own move for the tail of
/// rift's: Claude, moved to another desktop while the monitor was away,
/// was sent back when rift gave up on the monitor.
#[test]
fn spaces_mode_records_a_user_move_after_a_move_of_rifts_that_never_arrived() {
    let (after, _) = recorded_after_arrival_following_own_move(space2());
    assert_eq!(after, Some(space2_extra()), "the record follows the user");
}

/// Arriving where rift sent it, the window is still rift's doing.
#[test]
fn spaces_mode_does_not_record_the_arrival_of_a_move_of_rifts() {
    let (after, before) = recorded_after_arrival_following_own_move(space2_extra());
    assert_ne!(
        before,
        Some(space2_extra()),
        "the setup moves the window somewhere new"
    );
    assert_eq!(
        after, before,
        "rift's own move is not the user placing the window"
    );
}

/// With two desktops on the survivor, macOS destroys the *first* and
/// carries the second along; on replug it lists the fresh one first,
/// may bring the display back showing the kept one, sends the kept one
/// along with the main display, dumps the kept desktop's window on one
/// of the main display's, and puts the destroyed desktop's window on
/// the fresh one itself. All of it is put right.
#[test]
fn spaces_mode_puts_a_kept_desktop_and_its_window_back_however_macos_scattered_them() {
    let mut f = spaces_fixture();
    let extra = SpaceId::new(15);
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(extra), Some(space2())],
        |state| {
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space1(), extra]);
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![space2(), space2_extra()]);
        },
    ));
    let kept_window = WindowId::new(1, 9);
    let kept_wsid = WindowServerId::new(109);
    f.reactor.add_test_window(
        kept_window,
        kept_wsid,
        Some(extra),
        CGRect::new(CGPoint::new(20., 20.), CGSize::new(600., 400.)),
    );
    let kept_workspace = f.reactor.test_workspace(extra, 0);
    assert!(f.reactor.assign_test_window_to_workspace(extra, kept_window, kept_workspace));
    f.reactor.handle_test_layout_event(LayoutEvent::WindowAdded(extra, kept_window));

    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = [(survivor_wsid, space2()), (kept_wsid, extra)]
        .into_iter()
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra(), extra],
        vec![space2(), space2_extra(), extra],
        merged,
    );
    assert!(
        sa::window_moves().is_empty(),
        "the survivor's window stays put while the display is away"
    );
    assert_eq!(
        sa::space_moves(),
        vec![
            (space2().get(), extra.get()),
            (space2_extra().get(), space2().get())
        ],
        "the kept desktop is put ahead of the visitors"
    );
    let space_moves_before = sa::space_moves().len();

    let fresh = SpaceId::new(17);
    let scattered: Vec<_> = [(survivor_wsid, fresh), (kept_wsid, space2_extra())]
        .into_iter()
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    replug_after_takeover(
        &mut f,
        vec![fresh],
        vec![space2(), space2_extra(), extra],
        (fresh, space2()),
        scattered,
    );
    assert_eq!(
        &sa::space_moves()[space_moves_before..],
        &[(extra.get(), fresh.get())],
        "the kept desktop comes back behind the fresh one"
    );
    assert_eq!(
        sa::window_moves(),
        vec![(kept_wsid.as_u32(), extra.get())],
        "the dumped window goes back; the one macOS put on the fresh desktop is not sent again"
    );
    assert!(
        sa::space_focuses().contains(&extra.get()),
        "the survivor is switched back to the desktop it was showing"
    );

    let landed: Vec<_> = [(survivor_wsid, fresh), (kept_wsid, extra)]
        .into_iter()
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    land(&mut f, (fresh, space2()), landed);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(fresh));
    assert_eq!(f.reactor.assigned_space_for_window_id(kept_window), Some(extra));
    assert_eq!(test_layout(&mut f.reactor, fresh, screen1()), survivor_layout);
    assert!(has_window_in_layout(
        &mut f.reactor,
        extra,
        screen1(),
        kept_window
    ));
    assert_eq!(test_layout(&mut f.reactor, space2(), screen2()), f.layout_before);
    spaces_cleanup(&f, &[kept_wsid]);
}

#[test]
fn spaces_mode_brings_a_desktop_made_while_away_back_to_the_survivor() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra()],
        merged,
    );

    // While away the user makes a desktop and puts a visitor on it.
    let made = SpaceId::new(21);
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(made)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![
                space2(),
                space2_extra(),
                made,
            ]);
        },
    ));
    let moved = f.exiled[0];
    let moved_wsid = f.exiled_wsids[0];
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .backdate(std::time::Duration::from_secs(30));
    set_window_spaces(&[moved_wsid], made);
    f.reactor.handle_event(Event::WindowServerAppeared(
        moved_wsid,
        made,
        SpaceEventKind::User,
    ));

    // Back: macOS files the made desktop with the main display's.
    let fresh = SpaceId::new(13);
    let now: Vec<_> = [(survivor_wsid, space2()), (moved_wsid, made)]
        .into_iter()
        .chain(f.exiled_wsids[1..].iter().map(|wsid| (*wsid, space2())))
        .collect();
    replug_after_takeover(
        &mut f,
        vec![fresh],
        vec![space2(), space2_extra(), made],
        (fresh, space2()),
        now.clone(),
    );
    assert_eq!(
        sa::space_moves(),
        vec![(made.get(), fresh.get())],
        "the made desktop is the survivor's"
    );
    assert_eq!(
        sa::window_moves(),
        vec![(survivor_wsid.as_u32(), fresh.get())],
        "the window on it stays on it"
    );

    let landed: Vec<_> = now
        .into_iter()
        .map(|(wsid, space)| {
            if wsid == survivor_wsid {
                (wsid, fresh)
            } else {
                (wsid, space)
            }
        })
        .collect();
    land(&mut f, (fresh, space2()), landed);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(f.reactor.assigned_space_for_window_id(moved), Some(made));
    spaces_cleanup(&f, &[]);
}

#[test]
fn display_that_blinks_back_with_the_same_space_is_left_alone() {
    let mut f = fixture();
    // Off screen, but its windows never moved.
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(space1())],
        Vec::new(),
        vec![(f.reactor.test_window_server_id(f.survivor), space1())],
    ));
    assert!(f.reactor.display_archive.has(DISPLAY2));

    f.reactor.handle_event(topology_event(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2())],
        Vec::new(),
        std::iter::once((f.reactor.test_window_server_id(f.survivor), space1()))
            .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
            .collect(),
    ));

    assert!(f.reactor.display_archive.is_empty());
    for wid in &f.exiled {
        assert!(!f.reactor.layout_manager.layout_engine.is_window_floating(*wid));
        assert_eq!(f.reactor.state.windows.user_floating(*wid), Some(false));
    }
    assert_eq!(test_layout(&mut f.reactor, space2(), screen2()), f.layout_before);
}

#[test]
fn main_display_space_taken_over_by_the_survivor_parks_windows_on_its_own_space() {
    let mut f = fixture();
    sa::set_available(true);
    // The second display was the main one: macOS migrates its space onto
    // the first display and parks the first display's own space behind it.
    let mut screens = make_screen_snapshots(vec![screen1()], vec![Some(space2())]);
    screens[0].display_uuid = "test-display-0".to_string();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state.screens = screens;
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            // The survivor inherits every desktop the departed display
            // had, listed first, and has already been handed the
            // taken-over one as its "last user space".
            state.display_space_ids.insert("test-display-0".to_string(), vec![
                space2(),
                space2_extra(),
                space1(),
            ]);
        },
    ));

    assert!(f.reactor.display_archive.has(DISPLAY2));
    // The departed display's windows were sent to the survivor's own
    // space, as floats, and the survivor was switched back to it.
    let expected_moves: Vec<(u32, u64)> =
        f.exiled_wsids.iter().map(|wsid| (wsid.as_u32(), space1().get())).collect();
    let mut moves = sa::window_moves();
    moves.sort_unstable();
    assert_eq!(moves, expected_moves);
    assert_eq!(sa::space_focuses(), vec![space1().get()]);
    for wid in &f.exiled {
        assert!(f.reactor.layout_manager.layout_engine.is_window_floating(*wid));
        assert_eq!(f.reactor.state.windows.user_floating(*wid), Some(true));
    }
    sa::set_available(false);
}

#[test]
fn takeover_that_destroys_the_survivors_space_brings_its_windows_back_on_replug() {
    let mut f = fixture();
    sa::set_available(true);
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());

    // The window server moves the survivor's window into the main space
    // *before* the display change is seen, and rift follows it. Upstream
    // takes a window's desktop from the snapshot's membership, not from the
    // notice of its appearing there.
    set_window_spaces(&[survivor_wsid], space2());
    let exiled_wsids = f.exiled_wsids.clone();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2())],
        move |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![space1()]);
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![space2(), space2_extra()]);
            state.active_window_spaces.insert(survivor_wsid, space2());
            for wsid in exiled_wsids {
                state.active_window_spaces.insert(wsid, space2());
            }
        },
    ));
    assert_eq!(
        f.reactor.assigned_space_for_window_id(f.survivor),
        Some(space2())
    );
    assert_eq!(
        test_layout(&mut f.reactor, space1(), screen1()).len(),
        0,
        "the survivor's tree has already been emptied by the time the display change arrives"
    );

    // The second (main) display departs; its space lands on the first
    // display, whose own space macOS destroys, merging its window in.
    let mut screens = make_screen_snapshots(vec![screen1()], vec![Some(space2())]);
    screens[0].display_uuid = "test-display-0".to_string();
    let merged: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state.screens = screens;
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in merged {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    assert!(f.reactor.display_archive.has(DISPLAY2));
    assert!(
        f.reactor.display_archive.has("test-display-0"),
        "the survivor's destroyed space is archived too"
    );
    assert!(
        sa::window_moves().is_empty(),
        "nowhere to park, so nothing moves yet"
    );
    assert!(
        !f.reactor.display_archive.is_homing("test-display-0"),
        "the survivor waits for the other display"
    );

    // Replug: the main display takes its space back, and the first
    // display gets a fresh one. Every window is still on the main space.
    let all_on_main: Vec<_> = std::iter::once((survivor_wsid, space2()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
        .collect();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1_returned()), Some(space2())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space1_returned()]);
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in all_on_main {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    assert_eq!(
        sa::window_moves(),
        vec![(survivor_wsid.as_u32(), space1_returned().get())],
        "only the survivor's own window is sent to its new space"
    );
    assert!(
        !f.reactor.display_archive.has(DISPLAY2),
        "the main display came back intact"
    );

    // It lands.
    set_window_spaces(&[survivor_wsid], space1_returned());
    f.reactor.handle_event(topology_event(
        vec![screen1(), screen2()],
        vec![Some(space1_returned()), Some(space2())],
        vec![(survivor_wsid, space2(), space1_returned())],
        std::iter::once((survivor_wsid, space1_returned()))
            .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space2())))
            .collect(),
    ));
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(
        f.reactor.assigned_space_for_window_id(f.survivor),
        Some(space1_returned())
    );
    assert!(has_window_in_layout(
        &mut f.reactor,
        space1_returned(),
        screen1(),
        f.survivor
    ));
    assert_eq!(
        test_layout(&mut f.reactor, space1_returned(), screen1()),
        survivor_layout
    );
    assert_eq!(test_layout(&mut f.reactor, space2(), screen2()), f.layout_before);
    set_window_spaces_override(survivor_wsid, None);
    clear_overrides(&f.exiled_wsids);
    sa::set_available(false);
}

#[test]
fn takeover_without_the_scripting_addition_is_left_as_macos_made_it() {
    let mut f = fixture();
    sa::set_available(false);
    let mut screens = make_screen_snapshots(vec![screen1()], vec![Some(space2())]);
    screens[0].display_uuid = "test-display-0".to_string();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state.screens = screens;
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            // The survivor inherits every desktop the departed display
            // had, listed first, and has already been handed the
            // taken-over one as its "last user space".
            state.display_space_ids.insert("test-display-0".to_string(), vec![
                space2(),
                space2_extra(),
                space1(),
            ]);
        },
    ));
    assert!(f.reactor.display_archive.has(DISPLAY2));
    assert!(sa::window_moves().is_empty());
    for wid in &f.exiled {
        assert!(!f.reactor.layout_manager.layout_engine.is_window_floating(*wid));
        assert_eq!(f.reactor.state.windows.user_floating(*wid), None);
    }
    assert_eq!(test_layout(&mut f.reactor, space2(), screen1()).len(), 3);
}

#[test]
fn disabled_setting_keeps_the_old_behaviour() {
    let mut f = fixture();
    f.reactor.config.settings.restore_display_layouts = false;

    unplug(&mut f);
    assert!(f.reactor.display_archive.is_empty());
    for wid in &f.exiled {
        assert!(has_window_in_layout(&mut f.reactor, space1(), screen1(), *wid));
    }

    replug(&mut f);
    windows_land(&mut f);
    assert!(f.reactor.display_archive.is_empty());
    for wid in &f.exiled {
        assert_eq!(
            f.reactor.assigned_space_for_window_id(*wid),
            Some(space2_returned())
        );
    }
    clear_overrides(&f.exiled_wsids);
}

// ---- the record is about the displays that were there when it was
// taken, from the last whole report of them, and settles the survivor
// as often as a departure costs it a desktop.

const DISPLAY3: &str = "test-display-2";
/// What the window server files the desktops under while a lid is
/// closing: a managed display that is no screen.
const PSEUDO: &str = "78D9F424-0000-0000-0000-000000000000";

fn space3() -> SpaceId { SpaceId::new(21) }

fn screen3() -> CGRect { CGRect::new(CGPoint::new(-1920., 0.), CGSize::new(1920., 1080.)) }

/// Every window where the survivor's is on `survivor` and the exiled
/// ones are on `exiled`.
fn everyone(f: &Fixture, survivor: SpaceId, exiled: SpaceId) -> Vec<(WindowServerId, SpaceId)> {
    std::iter::once((f.reactor.test_window_server_id(f.survivor), survivor))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, exiled)))
        .collect()
}

/// The main display departs and takes the survivor's desktop with it;
/// rift makes the survivor `made` and its window lands there.
fn takeover_and_settle(f: &mut Fixture, made: SpaceId) {
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    sa::set_next_created_space(Some(made.get()));
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged = everyone(f, space2(), space2());
    takeover(
        f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra(), made],
        merged,
    );
    assert_eq!(sa::window_moves(), vec![(survivor_wsid.as_u32(), made.get())]);
    set_window_spaces(&[survivor_wsid], made);
    let on_made = everyone(f, made, space2());
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(made)],
        vec![(survivor_wsid, space2(), made)],
        on_made,
    ));
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(made));
}

/// A third display comes, with a desktop of its own. `survivor` is what
/// the survivor lists and shows first.
fn third_display_arrives(f: &mut Fixture, survivor: Vec<SpaceId>) {
    let shown = survivor[0];
    managed(vec![
        ("test-display-0", survivor.clone()),
        (DISPLAY3, vec![space3()]),
    ]);
    let mut screens =
        make_screen_snapshots(vec![screen1(), screen3()], vec![Some(shown), Some(space3())]);
    screens[1].display_uuid = DISPLAY3.to_string();
    let windows = everyone(f, shown, space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen3()],
        vec![Some(shown), Some(space3())],
        move |state| {
            state.screens = screens;
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), survivor);
            state.display_space_ids.insert(DISPLAY3.to_string(), vec![space3()]);
            for (wsid, space) in windows {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
}

/// The third display goes; its desktop stays with the survivor.
/// `survivor` is what the survivor lists after, `windows` where the
/// window server has every window.
fn third_display_departs(
    f: &mut Fixture,
    survivor: Vec<SpaceId>,
    live: Vec<SpaceId>,
    windows: Vec<(WindowServerId, SpaceId)>,
) {
    managed(vec![("test-display-0", live)]);
    for (wsid, space) in &windows {
        set_window_spaces(&[*wsid], *space);
    }
    let shown = survivor[0];
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(shown)],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.display_space_ids.insert("test-display-0".to_string(), survivor);
            for (wsid, space) in windows {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
}

#[test]
fn a_display_that_comes_and_goes_while_another_is_away_is_not_waited_for() {
    let mut f = spaces_fixture();
    unplug(&mut f);
    assert!(f.reactor.display_archive.record().is_some());

    third_display_arrives(&mut f, vec![space1()]);
    let windows = everyone(&f, space1(), space1());
    third_display_departs(
        &mut f,
        vec![space1(), space3()],
        vec![space1(), space3()],
        windows,
    );
    let record = f.reactor.display_archive.record().expect("the record stands");
    assert_eq!(
        record.display_uuids(),
        vec!["test-display-0", DISPLAY2],
        "the visitor is no part of the record"
    );
    assert!(sa::window_moves().is_empty());

    // The second display is back with a fresh desktop: reconciled at
    // once, the visitor never having been waited for.
    managed(vec![
        ("test-display-0", vec![space1(), space3()]),
        (DISPLAY2, vec![space2_returned()]),
    ]);
    replug(&mut f);
    let expected: Vec<(u32, u64)> = f
        .exiled_wsids
        .iter()
        .map(|wsid| (wsid.as_u32(), space2_returned().get()))
        .collect();
    assert_eq!(
        sorted_moves(),
        expected,
        "every exiled window is sent to the fresh desktop"
    );
    windows_land(&mut f);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(
        test_layout(&mut f.reactor, space2_returned(), screen2()),
        f.layout_before
    );
    spaces_cleanup(&f, &[]);
}

/// A desktop the record lists that is gone and had no windows leaves
/// nothing to do. Counted as destroyed, it never stopped being so --
/// nothing is made for an empty desktop -- and every later settle walked
/// the survivor's desktops back into the record's order: a desktop the
/// user had moved jumped back to the front at each wake (2026-11-29).
#[test]
fn a_vanished_empty_desktop_does_not_reorder_the_survivor_at_every_settle() {
    let mut f = spaces_fixture();
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);
    f.reactor
        .display_archive
        .record
        .as_mut()
        .expect("the record stands")
        .list_on_survivor_for_test(SpaceId::new(65));

    // The user puts the made desktop last; then a wake settles again.
    managed(vec![("test-display-0", vec![space2(), space2_extra(), made])]);
    let screens = make_screen_snapshots(vec![screen1()], vec![Some(made)]);
    let before = sa::space_moves().len();
    f.reactor.settle_after_departure(&mut Changes::default(), &screens);
    f.reactor.settle_after_departure(&mut Changes::default(), &screens);
    assert_eq!(
        sa::space_moves().len(),
        before,
        "the user's order is left alone: {:?}",
        sa::space_moves()
    );
    spaces_cleanup(&f, &[]);
}

/// A desktop rift destroys is forgotten at once, so a departure recorded
/// before the next space report does not list it as the display's own.
#[test]
fn a_desktop_rift_destroys_leaves_the_record_and_the_display_map() {
    let mut f = spaces_fixture();
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);
    let gone = SpaceId::new(65);
    f.reactor
        .display_archive
        .record
        .as_mut()
        .expect("the record stands")
        .list_on_survivor_for_test(gone);
    f.reactor
        .space_state
        .display_space_ids
        .entry("test-display-0".to_string())
        .or_default()
        .push(gone);

    f.reactor.forget_desktop_rift_destroyed(gone);

    assert!(!f.reactor.display_archive.record().unwrap().survivor_desktops().contains(&gone));
    assert!(!f.reactor.space_state.display_space_ids.values().flatten().any(|s| *s == gone));
    spaces_cleanup(&f, &[]);
}

#[test]
fn the_survivor_is_settled_again_when_a_later_departure_destroys_its_made_desktop() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);

    third_display_arrives(&mut f, vec![made, space2(), space2_extra()]);
    assert_eq!(sa::space_creations().len(), 1, "nothing to settle on an arrival");

    // It goes: macOS destroys the made desktop, first in the survivor's
    // list, merges its window into the third display's desktop and
    // hands that desktop to the survivor.
    let again = SpaceId::new(27);
    sa::set_next_created_space(Some(again.get()));
    let windows = everyone(&f, space3(), space2());
    third_display_departs(
        &mut f,
        vec![space3(), space2(), space2_extra()],
        vec![space3(), space2(), space2_extra(), again],
        windows,
    );
    assert_eq!(
        sa::space_creations(),
        vec![space2_extra().get(), space2_extra().get()],
        "the survivor gets another desktop, after the last visitor"
    );
    assert_eq!(
        sa::window_moves().last(),
        Some(&(survivor_wsid.as_u32(), again.get())),
        "its window is sent there"
    );
    let record = f.reactor.display_archive.record().expect("the record stands");
    assert_eq!(record.made_desktops(), vec![again]);

    set_window_spaces(&[survivor_wsid], again);
    let on_again = everyone(&f, again, space2());
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(again)],
        vec![(survivor_wsid, space3(), again)],
        on_again,
    ));
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(again));
    assert_eq!(
        test_layout(&mut f.reactor, again, screen1()),
        survivor_layout,
        "the survivor's layout follows its window"
    );
    spaces_cleanup(&f, &[]);
}

/// SkyLight files a departing display's desktops under the survivor a
/// moment before the display list loses the display. Recorded then, the
/// survivor owns a desktop that is really the departing display's, and
/// the return sends it there — which is how every desktop ends up piled
/// on the laptop and the display that came back gets a fresh empty one.
#[test]
fn a_desktop_the_window_server_has_already_given_away_stays_the_departing_displays() {
    let mut f = spaces_fixture();

    // Both displays still on screen and each still showing its own
    // desktop, but SkyLight has already handed space2 to the survivor
    // and dropped the main display.
    let both = everyone(&f, space1(), space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2())],
        move |state| {
            state.display_space_ids.clear();
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space2(), space1()]);
            for (wsid, space) in both {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));

    // The display list catches up and the record is taken.
    unplug(&mut f);

    let record = f.reactor.display_archive.record().expect("the departure is seen");
    assert_eq!(
        record.recorded_desktops(DISPLAY2),
        vec![space2(), space2_extra()],
        "the desktops stay the departing display's"
    );
    assert_eq!(
        record.recorded_desktops("test-display-0"),
        vec![space1()],
        "the survivor did not gain one in the instant the display left"
    );
    spaces_cleanup(&f, &[]);
}

#[test]
fn the_record_is_taken_from_the_last_whole_display_set() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());

    // The lid closes. The window server merges the survivor's window
    // into the main display's desktop, and reports the displays half
    // way: the built-in showing nothing, every desktop filed under a
    // managed display that is no screen at all.
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let mut screens = make_screen_snapshots(vec![screen2(), screen1()], vec![Some(space2()), None]);
    screens[0].display_uuid = DISPLAY2.to_string();
    screens[1].display_uuid = "test-display-0".to_string();
    let merged = everyone(&f, space2(), space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen2(), screen1()],
        vec![Some(space2()), None],
        move |state| {
            state.screens = screens;
            state.display_space_ids.clear();
            state
                .display_space_ids
                .insert(PSEUDO.to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in merged {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    assert!(
        f.reactor.display_archive.record().is_none(),
        "no display has departed yet"
    );

    // Minutes pass asleep; the main display is unplugged meanwhile.
    f.reactor
        .display_archive
        .backdate_pre_churn(std::time::Duration::from_secs(600));

    // Awake, the built-in is alone with the main display's desktops;
    // its own is gone.
    let made = SpaceId::new(23);
    sa::set_next_created_space(Some(made.get()));
    managed(vec![("test-display-0", vec![space2(), space2_extra(), made])]);
    let merged = everyone(&f, space2(), space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in merged {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    let record = f.reactor.display_archive.record().expect("the departure is seen at wake");
    assert_eq!(
        record.display_uuids(),
        vec!["test-display-0", DISPLAY2],
        "recorded from the displays as last reported whole"
    );
    assert_eq!(
        record.recorded_desktop(f.survivor),
        Some(space1()),
        "recorded from the trees as they were before the lid closed"
    );
    assert_eq!(sa::space_creations(), vec![space2_extra().get()]);
    assert_eq!(sa::window_moves(), vec![(survivor_wsid.as_u32(), made.get())]);
    assert_eq!(sa::space_moves(), vec![
        (space2().get(), made.get()),
        (space2_extra().get(), space2().get())
    ]);
    assert_eq!(sa::space_focuses(), vec![made.get()]);

    set_window_spaces(&[survivor_wsid], made);
    let on_made = everyone(&f, made, space2());
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(made)],
        vec![(survivor_wsid, space2(), made)],
        on_made,
    ));
    assert_eq!(
        test_layout(&mut f.reactor, made, screen1()),
        survivor_layout,
        "the survivor's layout is on its made desktop"
    );
    spaces_cleanup(&f, &[]);
}

#[test]
fn a_made_desktop_that_nothing_replaces_stays_with_its_windows() {
    let mut f = spaces_fixture();
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);

    // The main display is back, and macOS mints nothing for the
    // survivor: the made desktop is all it has.
    let moves_before = sa::window_moves().len();
    let windows = everyone(&f, made, space2());
    replug_after_takeover(
        &mut f,
        vec![made],
        vec![space2(), space2_extra()],
        (made, space2()),
        windows,
    );
    assert!(f.reactor.display_archive.is_empty(), "the record is done");
    assert_eq!(sa::window_moves().len(), moves_before, "nothing moves");
    assert!(
        f.reactor.display_archive.retiring.is_empty(),
        "the made desktop is not up for destruction"
    );
    assert!(sa::space_destroys().is_empty());
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(made));
    assert_eq!(
        test_layout(&mut f.reactor, made, screen1()),
        survivor_layout,
        "the survivor's layout stays on it"
    );
    assert_eq!(
        test_layout(&mut f.reactor, space2(), screen2()),
        f.layout_before,
        "the main display's layout is intact"
    );
    spaces_cleanup(&f, &[]);
}

/// The return pass ends on its deadline whenever the window server has
/// not finished moving the windows home, and they are then still on the
/// desktop rift made for them at departure. Retirement used to be a
/// single attempt: finding windows on it, it dropped the desktop from
/// the list and never looked again. The windows arrived on the
/// replacement a moment later and rift's own desktop was left standing
/// empty for good -- the desktop a churn leaks, one per churn that ran
/// slower than the pass waits.
#[test]
fn a_made_desktop_the_windows_have_not_left_yet_is_retired_once_they_have() {
    let mut f = spaces_fixture();
    let made = SpaceId::new(41);
    sa::set_next_created_space(Some(made.get()));
    // The departing display's desktop is destroyed on the way out; its
    // windows get one made for them, and land there.
    managed(vec![("test-display-0", vec![space1()])]);
    unplug(&mut f);
    assert_eq!(
        f.reactor.display_archive.record().expect("the record stands").made_desktops(),
        vec![made],
        "the destroyed desktop gets one made to stand in for it"
    );
    set_window_spaces(&f.exiled_wsids, made);

    // The display is back with a desktop macOS minted for it, and the
    // windows are still on the made one as the return pass runs.
    let waiting = everyone(&f, space1(), made);
    replug_after_takeover(
        &mut f,
        vec![space1(), made],
        vec![space2_returned()],
        (space1(), space2_returned()),
        waiting,
    );
    assert!(
        f.reactor.display_archive.record().is_some(),
        "the pass is waiting for the windows to arrive"
    );

    // They have not arrived by the deadline, so the pass ends without
    // them and the made desktop is not destroyed out from under them.
    f.reactor.handle_record_deadline(&mut Changes::default());
    assert!(
        sa::space_destroys().is_empty(),
        "a desktop with windows still on it is not destroyed"
    );

    // They arrive on the replacement a moment later.
    let landed = everyone(&f, space1(), space2_returned());
    replug_after_takeover(
        &mut f,
        vec![space1(), made],
        vec![space2_returned()],
        (space1(), space2_returned()),
        landed,
    );
    assert_eq!(
        sa::space_destroys(),
        vec![made.get()],
        "the desktop rift made is destroyed once its windows have left"
    );
    spaces_cleanup(&f, &[]);
}

#[test]
fn a_layout_mode_switched_while_the_display_was_away_is_kept() {
    let mut f = spaces_fixture();
    unplug(&mut f);
    assert_ne!(
        f.reactor.layout_manager.layout_engine.active_layout_mode_at(space1()),
        LayoutMode::Stack
    );

    // While the display is away, the user stacks the survivor's desktop.
    let response = f.reactor.layout_manager.layout_engine.handle_virtual_workspace_command(
        &mut f.reactor.state.windows,
        space1(),
        &LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Stack,
        },
    );
    assert!(response.changed);
    assert_eq!(
        f.reactor.layout_manager.layout_engine.active_layout_mode_at(space1()),
        LayoutMode::Stack
    );

    managed(vec![
        ("test-display-0", vec![space1()]),
        (DISPLAY2, vec![space2_returned()]),
    ]);
    replug(&mut f);
    windows_land(&mut f);
    assert!(f.reactor.display_archive.is_empty());
    assert_eq!(
        f.reactor.layout_manager.layout_engine.active_layout_mode_at(space1()),
        LayoutMode::Stack,
        "the return does not put the departure-time mode back"
    );
    assert_eq!(
        test_layout(&mut f.reactor, space2_returned(), screen2()),
        f.layout_before,
        "the departed display's own layout is still restored"
    );
    spaces_cleanup(&f, &[]);
}

#[test]
fn a_settle_that_sleep_cut_short_is_done_again_at_wake() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let survivor_layout = test_layout(&mut f.reactor, space1(), screen1());
    let made = SpaceId::new(23);
    sa::set_next_created_space(Some(made.get()));
    set_window_spaces(&[survivor_wsid], space2());
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let merged = everyone(&f, space2(), space2());
    takeover(
        &mut f,
        vec![space2(), space2_extra()],
        vec![space2(), space2_extra(), made],
        merged,
    );
    assert_eq!(sa::window_moves(), vec![(survivor_wsid.as_u32(), made.get())]);

    // The lid closes before Dock moves the window. The deadline passes
    // with it still on the visitors' desktop; then the Mac wakes.
    f.reactor.handle_event(Event::DisplayHomingDeadline(
        super::display_record::RECORD_DEADLINE_KEY.to_string(),
    ));
    assert!(f.reactor.display_archive.record().is_some());
    f.reactor.handle_event(Event::SystemWoke);

    // The first whole report after the wake changes nothing about the
    // displays; the window is still where the window server merged it.
    managed(vec![("test-display-0", vec![made, space2(), space2_extra()])]);
    let on_visitors = everyone(&f, space2(), space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(made)],
        move |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![
                made,
                space2(),
                space2_extra(),
            ]);
            for (wsid, space) in on_visitors {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    assert_eq!(
        sa::window_moves(),
        vec![
            (survivor_wsid.as_u32(), made.get()),
            (survivor_wsid.as_u32(), made.get())
        ],
        "the window is sent to the made desktop again"
    );
    assert_eq!(
        sa::space_creations().len(),
        1,
        "the made desktop is not made again"
    );

    set_window_spaces(&[survivor_wsid], made);
    let on_made = everyone(&f, made, space2());
    f.reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(made)],
        vec![(survivor_wsid, space2(), made)],
        on_made,
    ));
    assert_eq!(f.reactor.assigned_space_for_window_id(f.survivor), Some(made));
    assert_eq!(
        test_layout(&mut f.reactor, made, screen1()),
        survivor_layout,
        "the survivor's layout is on its made desktop"
    );
    spaces_cleanup(&f, &[]);
}

/// The window server reaps desktops of its own accord in the wake of a
/// display change — an empty one, and a freshly made one whose windows
/// have not arrived yet — seconds after the event announcing the change
/// has been handled and rift's own churn flag cleared. Reading that as
/// the user destroying a desktop threw the record away moments after it
/// was taken, so there was nothing left to put back when the display
/// returned. (Seen 2026-09-15 on macOS 27: the desktop rift made was
/// gone 3.6s later, and the record went with it.)
#[test]
fn a_made_desktop_the_window_server_reaps_leaves_the_record_standing() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);

    // The window server's own account: it was still moving windows for a
    // display change a moment ago, so the desktop went with the reshuffle.
    crate::sys::display_churn::set_since_windows_last_moved(Some(std::time::Duration::from_secs(
        4,
    )));
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .backdate(std::time::Duration::from_secs(30));
    set_window_spaces(&[survivor_wsid], space2());
    managed(vec![("test-display-0", vec![space2(), space2_extra()])]);
    let dropped = everyone(&f, space2(), space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in dropped {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));

    let record = f.reactor.display_archive.record().expect("the record stands");
    assert_eq!(
        record.made_desktops(),
        vec![made],
        "the desktop the window server took is still the record's"
    );
    assert_eq!(
        record.recorded_desktop(f.survivor),
        Some(space1()),
        "and the window still belongs where it did, not where it was dropped"
    );
    spaces_cleanup(&f, &[]);
}

/// The user destroys the desktop rift made — `destroy_space`, Mission
/// Control — and the window server drops its window on a visitor
/// desktop. The record forgets both, so the wake that re-checks the
/// settle has nothing to do: no desktop made again, no window sent
/// anywhere, no desktop reordered. (Seen 2026-09-06: every wake made a
/// desktop, pulled Discord onto it and walked the desktops around.)
#[test]
fn a_made_desktop_the_user_destroys_is_forgotten_and_not_made_again_at_wake() {
    let mut f = spaces_fixture();
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);
    assert_eq!(sa::space_creations().len(), 1);
    let space_moves = sa::space_moves().len();

    // Same displays, no reshuffle: the made desktop is simply gone from
    // the list, and its window is where the window server dropped it.
    f.reactor
        .display_archive
        .record_mut()
        .unwrap()
        .backdate(std::time::Duration::from_secs(30));
    set_window_spaces(&[survivor_wsid], space2());
    managed(vec![("test-display-0", vec![space2(), space2_extra()])]);
    let dropped = everyone(&f, space2(), space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in dropped {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    let record = f.reactor.display_archive.record().expect("the record stands");
    assert!(
        record.made_desktops().is_empty(),
        "the made desktop is forgotten"
    );
    f.reactor.handle_event(Event::WindowServerAppeared(
        survivor_wsid,
        space2(),
        SpaceEventKind::User,
    ));
    let record = f.reactor.display_archive.record().expect("the record stands");
    assert_eq!(
        record.recorded_desktop(f.survivor),
        Some(space2()),
        "the window is filed where it turned up"
    );

    // The Mac sleeps and wakes; the first whole report changes nothing.
    f.reactor.handle_event(Event::SystemWoke);
    let dropped = everyone(&f, space2(), space2());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space2())],
        move |state| {
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in dropped {
                state.active_window_spaces.insert(wsid, space);
            }
        },
    ));
    assert_eq!(
        sa::space_creations().len(),
        1,
        "no desktop is made again at wake"
    );
    assert_eq!(
        sa::window_moves().len(),
        1,
        "the window stays where the user left it"
    );
    assert_eq!(
        sa::space_moves().len(),
        space_moves,
        "no desktop is reordered at wake"
    );
    assert!(
        f.reactor.display_archive.record().is_some(),
        "the record still waits for the display"
    );
    spaces_cleanup(&f, &[]);
}

// ---- the record on upstream's snapshot flow.

/// Upstream keeps a departed display's windows' places itself (`4309b11b`):
/// the workspace ordinal a window was evicted from, and the tree it left. With
/// the record on, the record's return is what puts them back, and both doing
/// it is two owners for one move, so upstream's runs only with the record off
/// (decision 18 of the v0.8.6 merge, DC-04).
#[test]
fn upstreams_recovery_of_a_departed_displays_windows_runs_only_with_the_record_off() {
    for record in [true, false] {
        let mut f = spaces_fixture();
        f.reactor.config.settings.restore_display_layouts = record;
        unplug(&mut f);
        let remembered: Vec<WindowId> = f
            .exiled
            .iter()
            .copied()
            .filter(|wid| {
                f.reactor
                    .layout_manager
                    .layout_engine
                    .eviction_ordinal(&f.reactor.state.windows, *wid, space2())
                    .is_some()
            })
            .collect();
        if record {
            assert!(
                remembered.is_empty(),
                "upstream remembered where to put back windows the record is putting back: \
                 {remembered:?}"
            );
            assert!(f.reactor.display_archive.record().is_some());
        } else {
            assert_eq!(
                remembered, f.exiled,
                "with the record off, upstream's recovery runs"
            );
            assert!(f.reactor.display_archive.is_empty());
        }
        spaces_cleanup(&f, &[]);
    }
}

/// Upstream's spaces actor drops every window appearance while the topology
/// is not authoritative: from a display change or a desktop switch until its
/// snapshot is accepted. Aftercare is fed by them, so the snapshot that ends
/// such a stretch replays what it shows of them -- a window on a shown
/// desktop it was not on before (DC-29).
#[test]
fn an_appearance_the_spaces_actor_dropped_still_reaches_aftercare() {
    for dropped in [true, false] {
        let mut f = fixture();
        sa::set_available(true);
        let (wid, wsid) = (f.exiled[0], f.exiled_wsids[0]);
        f.reactor.display_archive.aftercare =
            Some(crate::actor::reactor::display_record::Aftercare::for_test(
                std::iter::once((wid, space2())).collect(),
            ));
        crate::sys::display_churn::set_since_windows_last_moved(Some(
            std::time::Duration::from_millis(50),
        ));
        // A click since the change keeps the window's carry across displays
        // from being sent back on its own account (FS-09), so only aftercare
        // can send it.
        f.reactor.display_archive.last_user_input = Some(crate::sys::trace::now());
        if dropped {
            f.reactor
                .handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
        }
        let moves_before = sa::window_moves().len();
        set_window_spaces(&[wsid], space1());
        let others: Vec<_> = f.exiled_wsids[1..].to_vec();
        f.reactor.handle_event(space_state_event_with(
            vec![screen1(), screen2()],
            vec![Some(space1()), Some(space2())],
            move |state| {
                state.display_space_ids.insert("test-display-0".to_string(), vec![space1()]);
                state
                    .display_space_ids
                    .insert(DISPLAY2.to_string(), vec![space2(), space2_extra()]);
                state.active_window_spaces.insert(wsid, space1());
                for other in others {
                    state.active_window_spaces.insert(other, space2());
                }
            },
        ));
        let moves = sa::window_moves()[moves_before..].to_vec();
        clear_overrides(&f.exiled_wsids);
        crate::sys::display_churn::set_since_windows_last_moved(None);
        sa::set_available(false);
        if dropped {
            assert_eq!(
                moves,
                vec![(wsid.as_u32(), space2().get())],
                "the straggler's dropped appearance never reached aftercare"
            );
        } else {
            assert!(
                moves.is_empty(),
                "with nothing dropped the window server's own notice is what aftercare hears; \
                 the snapshot is not read as one too: {moves:?}"
            );
        }
    }
}

/// A desktop a standing record holds is the record's to pair with its
/// replacement, by the windows on it (DC-16). Upstream's spaces actor pairs a
/// lone vanished desktop with a lone new one on the same display; carried
/// over first, the record's own pairing found nothing left to carry.
#[test]
fn upstreams_remap_leaves_the_records_desktops_to_the_record() {
    let mut f = spaces_fixture();
    unplug(&mut f);
    assert!(
        f.reactor
            .display_archive
            .record()
            .is_some_and(|record| record.holds_desktop(space2_extra()))
    );
    let fresh = SpaceId::new(77);
    let workspaces_before = f.reactor.test_workspace_ids(space2_extra());
    f.reactor.handle_event(space_state_event_with(
        vec![screen1()],
        vec![Some(space1())],
        move |state| {
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space1(), fresh]);
            state.space_remaps = vec![(space2_extra(), fresh)];
        },
    ));
    assert_eq!(
        f.reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .workspace_ids(space2_extra()),
        workspaces_before,
        "upstream carried a desktop of the record's onto a new one"
    );
    spaces_cleanup(&f, &[]);
}

/// A restart of rift while a display is away keeps its return. The record is
/// saved with the layout, as schema 6's `display_archive`, and taken up again
/// by the rift that reads the file, so the display coming back on a fresh
/// desktop gets its windows and its tree back in one pass (DC-01).
/// persistence-restart's `archive` cell measured the loss on the fork: the
/// monitor's windows came back tiled into a fresh, balanced bsp tree.
#[test]
fn a_restart_while_a_display_is_away_keeps_its_return() {
    let mut f = spaces_fixture();
    unplug(&mut f);
    assert!(f.reactor.display_archive.record().is_some());

    // rift saves on its way down, and a new one starts from the file.
    f.reactor.prepare_layout_save();
    let saved = f
        .reactor
        .layout_manager
        .layout_engine
        .serialize_to_string(&f.reactor.state.windows);
    assert!(saved.contains("display_archive"), "the record is in the file");
    let engine = LayoutEngine::deserialize_from_str(&saved).expect("the file loads");
    let mut reactor = Reactor::new_for_test(engine);
    assert!(
        reactor.display_archive.record().is_some(),
        "the new rift takes the record up from the file"
    );

    // Its apps are found again, every window where macOS left it: on the
    // survivor's desktop.
    reactor.config.settings.displaced_windows = crate::common::config::DisplacedWindows::Spaces;
    let window_spaces: Vec<_> = std::iter::once(f.reactor.test_window_server_id(f.survivor))
        .chain(f.exiled_wsids.iter().copied())
        .map(|wsid| (wsid, space1()))
        .collect();
    reactor.handle_event(topology_event(
        vec![screen1()],
        vec![Some(space1())],
        Vec::new(),
        window_spaces,
    ));
    reactor.add_test_app(1);
    for idx in 1..=4 {
        let wid = WindowId::new(1, idx);
        let wsid = WindowServerId::new(100 + idx);
        reactor.add_test_window(
            wid,
            wsid,
            Some(space1()),
            CGRect::new(CGPoint::new(10., 10.), CGSize::new(800., 600.)),
        );
        reactor.state.windows.window_mut(wid).unwrap().info.bundle_id =
            Some("com.test.app".to_string());
        let workspace = reactor.test_workspace(space1(), 0);
        assert!(reactor.assign_test_window_to_workspace(space1(), wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1(), wid));
    }
    f.reactor = reactor;

    // The display comes back with a fresh desktop.
    managed(vec![
        ("test-display-0", vec![space1()]),
        (DISPLAY2, vec![space2_returned()]),
    ]);
    replug(&mut f);
    let expected: Vec<(u32, u64)> = f
        .exiled_wsids
        .iter()
        .map(|wsid| (wsid.as_u32(), space2_returned().get()))
        .collect();
    assert_eq!(
        sorted_moves(),
        expected,
        "every window the departed display took is sent to its fresh desktop"
    );
    windows_land(&mut f);
    assert!(f.reactor.display_archive.is_empty(), "the return ran to the end");
    assert_eq!(
        test_layout(&mut f.reactor, space2_returned(), screen2()),
        f.layout_before,
        "the departed display's tree is back, as it was before rift restarted"
    );
    spaces_cleanup(&f, &[]);
}

/// The archive in the file is only what a restart needs: a save with the
/// record off, or nothing away, writes none, and a file whose archive this
/// build cannot read still loads.
#[test]
fn the_saved_archive_is_left_out_when_there_is_nothing_to_keep() {
    let mut f = spaces_fixture();
    f.reactor.prepare_layout_save();
    let saved = f
        .reactor
        .layout_manager
        .layout_engine
        .serialize_to_string(&f.reactor.state.windows);
    assert!(!saved.contains("display_archive"), "nothing is away: {saved}");

    unplug(&mut f);
    f.reactor.config.settings.restore_display_layouts = false;
    f.reactor.prepare_layout_save();
    let saved = f
        .reactor
        .layout_manager
        .layout_engine
        .serialize_to_string(&f.reactor.state.windows);
    assert!(!saved.contains("display_archive"), "the record is off");

    // The file is written as a map, its keys quoted (the identities are
    // flattened into it).
    let damaged = saved.replacen(
        "\"schema_version\":6,",
        "\"schema_version\":6,\"display_archive\":Some((record:Some((layout:3)))),",
        1,
    );
    assert!(damaged.contains("display_archive"));
    let mut engine = LayoutEngine::deserialize_from_str(&damaged).expect("the file still loads");
    assert!(
        engine.take_display_archive().is_none(),
        "and the archive is left out"
    );
    spaces_cleanup(&f, &[]);
}

fn desktop_names(pairs: &[(SpaceId, &str)]) -> HashMap<SpaceId, crate::sys::screen::DesktopName> {
    pairs
        .iter()
        .map(|(space, uuid)| (*space, crate::sys::screen::DesktopName::new(*uuid)))
        .collect()
}

/// macOS retires a departing display's desktop and revives it, under the
/// same name and a new id, when the display comes back -- here behind a
/// desktop it minted for the return. Order would hand the destroyed desktop
/// the minted one, as the first fresh desktop on its display; the name says
/// which desktop it is.
#[test]
fn a_destroyed_desktop_revived_under_its_name_is_paired_by_name() {
    let mut f = spaces_fixture();
    f.reactor.note_desktop_names(&desktop_names(&[
        (space1(), "LAPTOP"),
        (space2(), "MONITOR"),
        (space2_extra(), "MONITOR-SPARE"),
    ]));
    unplug(&mut f);
    assert!(f.reactor.display_archive.record().is_some());

    let minted = SpaceId::new(21);
    managed(vec![
        ("test-display-0", vec![space1()]),
        (DISPLAY2, vec![minted, space2_returned()]),
    ]);
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let window_spaces: Vec<_> = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space1())))
        .collect();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2_returned())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![minted, space2_returned()]);
            state
                .display_space_order
                .insert(DISPLAY2.to_string(), vec![minted, space2_returned()]);
            for (wsid, space) in window_spaces {
                state.active_window_spaces.insert(wsid, space);
            }
            state.space_names = desktop_names(&[
                (space1(), "LAPTOP"),
                (minted, "NEW"),
                (space2_returned(), "MONITOR"),
            ]);
        },
    ));

    let expected: Vec<(u32, u64)> = f
        .exiled_wsids
        .iter()
        .map(|wsid| (wsid.as_u32(), space2_returned().get()))
        .collect();
    assert_eq!(
        sorted_moves(),
        expected,
        "the windows go to the desktop of their desktop's name"
    );
    spaces_cleanup(&f, &[]);
}

/// A replacement macOS minted under a new name -- the display came back as
/// another display, so it revived nothing -- is named after the desktop it
/// stands in for, so that macOS revives it by itself the next time.
#[test]
fn a_minted_replacement_is_named_after_the_desktop_it_stands_in_for() {
    let mut f = spaces_fixture();
    f.reactor.note_desktop_names(&desktop_names(&[
        (space1(), "11111111-1111-1111-1111-111111111111"),
        (space2(), "22222222-2222-2222-2222-222222222222"),
        (space2_extra(), "99999999-9999-9999-9999-999999999999"),
    ]));
    unplug(&mut f);
    managed(vec![
        ("test-display-0", vec![space1()]),
        (DISPLAY2, vec![space2_returned()]),
    ]);
    let survivor_wsid = f.reactor.test_window_server_id(f.survivor);
    let window_spaces: Vec<_> = std::iter::once((survivor_wsid, space1()))
        .chain(f.exiled_wsids.iter().map(|wsid| (*wsid, space1())))
        .collect();
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(space1()), Some(space2_returned())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            for (wsid, space) in window_spaces {
                state.active_window_spaces.insert(wsid, space);
            }
            state.space_names = desktop_names(&[
                (space1(), "11111111-1111-1111-1111-111111111111"),
                (space2_returned(), "77777777-7777-7777-7777-777777777777"),
            ]);
        },
    ));
    assert_eq!(sa::space_renames(), vec![(
        space2_returned().get(),
        "22222222-2222-2222-2222-222222222222".to_string()
    )]);
    spaces_cleanup(&f, &[]);
}

/// A desktop rift made at departure that nothing replaces keeps the
/// destroyed desktop's windows for good, and so takes its name too.
#[test]
fn a_made_desktop_that_nothing_replaces_is_named_after_the_one_it_stands_in_for() {
    let mut f = spaces_fixture();
    f.reactor.note_desktop_names(&desktop_names(&[
        (space1(), "11111111-1111-1111-1111-111111111111"),
        (space2(), "22222222-2222-2222-2222-222222222222"),
        (space2_extra(), "99999999-9999-9999-9999-999999999999"),
    ]));
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);

    let windows = everyone(&f, made, space2());
    managed(vec![
        ("test-display-0", vec![made]),
        (DISPLAY2, vec![space2(), space2_extra()]),
    ]);
    for (wsid, space) in &windows {
        set_window_spaces(&[*wsid], *space);
    }
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(made), Some(space2())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.membership_complete = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![made]);
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in windows {
                state.active_window_spaces.insert(wsid, space);
            }
            state.space_names = desktop_names(&[
                (made, "55555555-5555-5555-5555-555555555555"),
                (space2(), "22222222-2222-2222-2222-222222222222"),
                (space2_extra(), "99999999-9999-9999-9999-999999999999"),
            ]);
        },
    ));
    assert!(f.reactor.display_archive.is_empty(), "the record is done");
    assert_eq!(sa::space_renames(), vec![(
        made.get(),
        "11111111-1111-1111-1111-111111111111".to_string()
    )]);
    spaces_cleanup(&f, &[]);
}

/// A name macOS is keeping for a display that is away is one it means to
/// revive there; a replacement given it would be carried off to that display
/// when it comes back. The replacement keeps its own.
#[test]
fn a_replacement_is_not_given_a_name_macos_still_keeps() {
    let mut f = spaces_fixture();
    f.reactor.note_desktop_names(&desktop_names(&[
        (space1(), "11111111-1111-1111-1111-111111111111"),
        (space2(), "22222222-2222-2222-2222-222222222222"),
        (space2_extra(), "99999999-9999-9999-9999-999999999999"),
    ]));
    crate::sys::screen::set_collapsed_names_override(
        std::iter::once("11111111-1111-1111-1111-111111111111".to_string()).collect(),
    );
    let made = SpaceId::new(23);
    takeover_and_settle(&mut f, made);

    let windows = everyone(&f, made, space2());
    managed(vec![
        ("test-display-0", vec![made]),
        (DISPLAY2, vec![space2(), space2_extra()]),
    ]);
    for (wsid, space) in &windows {
        set_window_spaces(&[*wsid], *space);
    }
    f.reactor.handle_event(space_state_event_with(
        vec![screen1(), screen2()],
        vec![Some(made), Some(space2())],
        move |state| {
            state.display_set_changed = true;
            state.should_force_refresh_layout = true;
            state.membership_complete = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![made]);
            state
                .display_space_ids
                .insert(DISPLAY2.to_string(), vec![space2(), space2_extra()]);
            for (wsid, space) in windows {
                state.active_window_spaces.insert(wsid, space);
            }
            state.space_names = desktop_names(&[
                (made, "55555555-5555-5555-5555-555555555555"),
                (space2(), "22222222-2222-2222-2222-222222222222"),
                (space2_extra(), "99999999-9999-9999-9999-999999999999"),
            ]);
        },
    ));
    crate::sys::screen::set_collapsed_names_override(Default::default());
    assert!(f.reactor.display_archive.is_empty(), "the record is done");
    assert!(
        sa::space_renames().is_empty(),
        "macOS still has a use for the name"
    );
    spaces_cleanup(&f, &[]);
}
