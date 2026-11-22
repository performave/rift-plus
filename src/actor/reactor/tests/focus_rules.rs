//! The fork's focus rules that had no test by name on `main`: the per-app
//! opt-out from the pointer following focus (FO-12), and where the pointer
//! goes when a display with nothing on it is focused (FO-13).

use test_log::test;

use super::*;

/// Two apps on one display, the first in front, the pointer far away so
/// that nothing is suppressed for already being inside a window.
fn two_apps() -> (Apps, Reactor, SpaceId, WindowId, WindowId) {
    let (mut apps, mut reactor) = test_context();
    reactor.config.settings.mouse_follows_focus = true;
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    let a = WindowId::new(1, 1);
    let b = WindowId::new(2, 1);
    crate::sys::window_server::set_cursor_location_override(Some(CGPoint::new(-5000., -5000.)));
    reactor.handle_events(apps.make_app_with_opts(1, make_windows(1), Some(a), true, true));
    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_events(apps.make_app_with_opts(2, make_windows(1), Some(b), false, true));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.main_window(), Some(a));
    reactor.test_mouse_warps.clear();
    (apps, reactor, space, a, b)
}

fn cmd_tab_to_second(reactor: &mut Reactor) {
    reactor.handle_event(Event::ApplicationDeactivated(1));
    reactor.handle_event(Event::ApplicationGloballyActivated(2));
    reactor.handle_event(Event::ApplicationActivated(2, Quiet::No));
}

/// A screenshot tool takes focus for an invisible window: the pointer stays
/// where the user was pointing (FO-12). The same focus change onto an app
/// not listed still warps, so the opt-out is what held it back.
#[test]
fn an_app_on_the_blacklist_never_has_the_pointer_brought_to_it() {
    let (_apps, mut reactor, _space, _a, b) = two_apps();
    reactor.config.settings.mouse_follows_focus_blacklist = vec!["com.testapp2".into()];
    cmd_tab_to_second(&mut reactor);
    assert_eq!(reactor.main_window(), Some(b));
    assert!(
        reactor.test_mouse_warps.is_empty(),
        "focus on a listed app leaves the pointer alone"
    );

    let (_apps, mut reactor, _space, _a, b) = two_apps();
    reactor.config.settings.mouse_follows_focus_blacklist = vec!["com.testapp9".into()];
    cmd_tab_to_second(&mut reactor);
    assert_eq!(reactor.test_mouse_warps, vec![
        reactor.live_frame_for(b).unwrap().mid()
    ]);
    crate::sys::window_server::set_cursor_location_override(None);
}

/// rift's own focus commands carry the warp in their raise; for a listed app
/// the raise focuses and does not move the pointer (FO-12).
#[test]
fn a_focus_command_onto_a_blacklisted_app_raises_without_a_warp() {
    for listed in [true, false] {
        let (_apps, mut reactor, space, a, b) = two_apps();
        if listed {
            reactor.config.settings.mouse_follows_focus_blacklist = vec!["com.testapp2".into()];
        }
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, a));
        let (from, to) = (
            reactor.window_center_on_known_screen(a).unwrap(),
            reactor.window_center_on_known_screen(b).unwrap(),
        );
        let direction = if to.x < from.x {
            Direction::Left
        } else {
            Direction::Right
        };
        reactor.handle_test_layout_command(LayoutCommand::MoveFocus(direction));
        assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(b));
        let mut focus = None;
        while let Ok((_, event)) = raise_rx.try_recv() {
            if let raise_manager::Event::RaiseRequest(request) = event {
                focus = request.focus_window.or(focus);
            }
        }
        let expected = (!listed).then_some(to);
        assert_eq!(focus, Some((b, expected)), "listed={listed}");
        crate::sys::window_server::set_cursor_location_override(None);
    }
}

/// Focusing a display with nothing rift manages on it moves the pointer to
/// the middle of that display, never to its corner, and focuses nothing in
/// the layout (FO-13). `focus_display`'s warp is not the per-app opt-out's
/// to stop: it is a request to go to a display, not a window (FO-12).
#[test]
fn focusing_an_empty_display_puts_the_pointer_in_its_middle() {
    let (mut apps, mut reactor) = test_context();
    reactor.config.settings.mouse_follows_focus = true;
    reactor.config.settings.mouse_follows_focus_blacklist = vec!["com.testapp1".into()];
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(SpaceId::new(1)),
        Some(SpaceId::new(2)),
    ]));
    crate::sys::window_server::set_cursor_location_override(Some(left.mid()));
    reactor.handle_events(apps.make_app_with_opts(
        1,
        make_windows(1),
        Some(WindowId::new(1, 1)),
        true,
        true,
    ));
    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    apps.simulate_until_quiet(&mut reactor);
    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;
    reactor.test_mouse_warps.clear();

    reactor.handle_event(Event::Command(Command::Reactor(ReactorCommand::FocusDisplay(
        DisplaySelector::Direction(Direction::Right),
    ))));

    assert_eq!(reactor.test_mouse_warps, vec![right.mid()]);
    let warped: Vec<_> = std::iter::from_fn(|| input_rx.try_recv().ok())
        .filter_map(|(_, request)| match request {
            input::Request::Warp(point) => Some(point),
            _ => None,
        })
        .collect();
    assert_eq!(warped, vec![right.mid()]);
    assert!(
        std::iter::from_fn(|| raise_rx.try_recv().ok()).all(|(_, event)| !matches!(
            event,
            raise_manager::Event::RaiseRequest(RaiseRequest { focus_window: Some(_), .. })
        )),
        "nothing on the display to focus"
    );
    crate::sys::window_server::set_cursor_location_override(None);
}
