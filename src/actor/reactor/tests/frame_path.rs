//! The frame-report and write path after a display change (DC-42): a tile
//! the window server moved without saying so is written back while the
//! change is recent, and left alone at any other time.

use test_log::test;

use super::*;

fn settled_tile() -> (Apps, Reactor, SpaceId, WindowId, WindowServerId, CGRect) {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let wid = WindowId::new(1, 1);
    let wsid = reactor.test_window_server_id(wid);
    let tile = reactor.state.windows.window(wid).unwrap().frame_monotonic;
    apps.requests();
    (apps, reactor, space, wid, wsid, tile)
}

fn writes_to(apps: &mut Apps, wid: WindowId) -> Vec<CGRect> {
    apps.requests()
        .into_iter()
        .filter_map(|request| match request {
            Request::SetWindowFrames(frames, ..) => {
                frames.into_iter().find(|(w, _)| *w == wid).map(|(_, frame)| frame)
            }
            _ => None,
        })
        .collect()
}

#[test]
fn a_tile_moved_unreported_by_a_display_change_is_written_back() {
    let (mut apps, mut reactor, space, wid, wsid, tile) = settled_tile();
    // macOS cascaded the window as the display arrived, and said nothing.
    let cascaded = CGRect::new(CGPoint::new(337., 125.), tile.size);
    crate::sys::window_server::set_live_frame_override(wsid, Some(cascaded));
    crate::sys::display_churn::set_since_windows_last_moved(Some(Duration::from_secs(1)));

    let _ = reactor.arrange_test(false, Some(space));

    crate::sys::display_churn::set_since_windows_last_moved(None);
    crate::sys::window_server::set_live_frame_override(wsid, None);
    assert_eq!(writes_to(&mut apps, wid), vec![tile], "written back to its tile");
}

#[test]
fn a_tile_is_not_rewritten_outside_a_display_change() {
    let (mut apps, mut reactor, space, wid, wsid, tile) = settled_tile();
    let elsewhere = CGRect::new(CGPoint::new(337., 125.), tile.size);
    crate::sys::window_server::set_live_frame_override(wsid, Some(elsewhere));
    crate::sys::display_churn::set_since_windows_last_moved(None);

    let _ = reactor.arrange_test(false, Some(space));

    crate::sys::window_server::set_live_frame_override(wsid, None);
    assert!(writes_to(&mut apps, wid).is_empty(), "rift's own record stands");
}

/// A float the layout holds nothing for -- floated by a rule as it opened,
/// or by the toggle -- stays where its app put it. Upstream centred it
/// (DR-10).
#[test]
fn a_float_with_nothing_stored_stays_where_its_app_put_it() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.add_test_app(1);
    let wid = WindowId::new(1, 1);
    let frame = CGRect::new(CGPoint::new(1000., 600.), CGSize::new(300., 200.));
    reactor.add_test_window(wid, WindowServerId::new(101), Some(space), frame);
    let workspace = reactor.test_workspace(space, 0);
    assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
    reactor.layout_manager.layout_engine.mark_window_floating(wid);
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
    reactor.layout_manager.layout_engine.remove_floating_position(wid);

    let gaps = reactor.config.settings.layout.gaps.clone();
    let placed = reactor
        .layout_manager
        .layout_engine
        .calculate_layout_with_groups(
            &reactor.state.windows,
            space,
            screen,
            &gaps,
            Default::default(),
            |w| reactor.state.windows.window(w).map(|s| s.frame_monotonic),
            &[screen],
            None,
            false,
        )
        .into_iter()
        .find(|(w, _)| *w == wid)
        .map(|(_, f)| f);
    assert_eq!(placed, Some(frame), "where it is, not the middle of the screen");
}

/// A float its app moved without telling Accessibility (Lightroom) is laid
/// out where the window server has it, not written back to where rift last
/// saw it (DR-10).
#[test]
fn a_float_its_app_moved_without_a_report_is_not_pulled_back() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wid = WindowId::new(1, 1);
    let wsid = reactor.test_window_server_id(wid);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, wid));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(wid));
    apps.requests();

    let moved = CGRect::new(CGPoint::new(400., 300.), CGSize::new(300., 200.));
    crate::sys::window_server::set_live_frame_override(wsid, Some(moved));
    let _ = reactor.arrange_test(false, Some(space));
    crate::sys::window_server::set_live_frame_override(wsid, None);

    assert!(
        writes_to(&mut apps, wid).iter().all(|frame| frame.same_as(moved)),
        "left where the user put it"
    );
    assert!(reactor.state.windows.window(wid).unwrap().frame_monotonic.same_as(moved));
}
