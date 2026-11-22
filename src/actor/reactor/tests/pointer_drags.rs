//! The fork's pointer drags on the merged drag model (DR-16 to DR-25): what
//! the reactor does with the presses the input tap claims.

use test_log::test;

use super::*;
use crate::actor::drag::{DragMotion, MouseButton};
use crate::common::config::MouseDragAction;

fn settled_pair() -> (
    Apps,
    Reactor,
    SpaceId,
    CGRect,
    [WindowId; 2],
    [WindowServerId; 2],
) {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(2000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let wids = [WindowId::new(1, 1), WindowId::new(1, 2)];
    let wsids = wids.map(|wid| reactor.test_window_server_id(wid));
    (apps, reactor, space, screen, wids, wsids)
}

fn drag_to(reactor: &mut Reactor, point: CGPoint) {
    reactor.handle_event(Event::DragMotion(DragMotion { point }));
}

/// DR-23: a plain press on the boundary between two tiles, which the tap
/// hands on as an edge grab, resizes both: the edge it caught follows the
/// pointer, and the neighbour's follows with it.
#[test]
fn a_grabbed_tile_boundary_follows_the_pointer_with_both_tiles() {
    let (mut apps, mut reactor, _space, _screen, [left, right], [left_wsid, _]) = settled_pair();
    let start = apps.windows[&left].frame;
    let at = CGPoint::new(start.max().x, start.mid().y);
    reactor.handle_event(Event::EdgeMouseDown {
        window: left_wsid,
        point: at,
        horizontal: Some(false),
        vertical: None,
    });
    drag_to(&mut reactor, CGPoint::new(at.x + 150., at.y));
    apps.simulate_until_quiet(&mut reactor);

    let (l, r) = (apps.windows[&left].frame, apps.windows[&right].frame);
    assert!(
        (l.max().x - (start.max().x + 150.)).abs() < 2.,
        "the edge followed: {l:?}"
    );
    assert!(
        (r.origin.x - l.max().x).abs() < 2.,
        "and the neighbour with it: {r:?}"
    );
    assert_eq!(
        l.size.height, start.size.height,
        "an edge grab moves only its axis"
    );
    reactor.handle_event(Event::MouseUp(MouseButton::Left));
    assert!(!reactor.is_in_drag());
}

/// DR-25: a press on a surface rift never tracked -- an Electron child
/// surface -- belongs to the tracked window it landed in, the smallest first.
#[test]
fn a_press_on_an_untracked_surface_belongs_to_the_window_it_is_inside() {
    let (_apps, reactor, _space, _screen, [left, _], _) = settled_pair();
    let frame = reactor.state.windows.window(left).unwrap().frame_monotonic;
    let inside = CGPoint::new(frame.origin.x + 20., frame.origin.y + 20.);
    assert_eq!(
        reactor.window_for_press(WindowServerId::new(9999), inside),
        Some(left)
    );
    assert_eq!(
        reactor.window_for_press(WindowServerId::new(9999), CGPoint::new(-500., -500.)),
        None,
        "nothing contains the point"
    );
}

/// A float's modifier resize writes the float itself, interactively, with the
/// edges the press chose (DR-16).
#[test]
fn a_float_is_resized_from_the_edges_the_press_chose() {
    let (mut apps, mut reactor, space, _screen, [left, _], [left_wsid, _]) = settled_pair();
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, left));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(left));
    let start = apps.windows[&left].frame;
    // In the left and top halves: the left and top edges follow.
    let at = CGPoint::new(start.origin.x + 30., start.origin.y + 30.);
    reactor.handle_event(Event::ModifierMouseDown {
        button: MouseButton::Right,
        point: at,
        action: MouseDragAction::Resize,
        window: Some(left_wsid),
    });
    drag_to(&mut reactor, CGPoint::new(at.x - 40., at.y - 20.));
    apps.simulate_until_quiet(&mut reactor);

    let now = apps.windows[&left].frame;
    assert_eq!(
        (now.origin.x, now.origin.y),
        (start.origin.x - 40., start.origin.y - 20.)
    );
    assert_eq!(now.max().x, start.max().x, "the right edge stays");
    assert_eq!(now.max().y, start.max().y, "and so does the bottom");
    reactor.handle_event(Event::MouseUp(MouseButton::Right));
}

/// DR-21: while rift resizes from the pointer, a window whose last write has
/// not been answered is not written again; the release writes where the
/// gesture ended.
#[test]
fn a_resize_keeps_one_write_in_flight_and_the_release_writes_the_end() {
    let (mut apps, mut reactor, _space, _screen, [left, _], [left_wsid, _]) = settled_pair();
    let start = apps.windows[&left].frame;
    let at = CGPoint::new(start.max().x - 30., start.mid().y);
    reactor.handle_event(Event::ModifierMouseDown {
        button: MouseButton::Right,
        point: at,
        action: MouseDragAction::Resize,
        window: Some(left_wsid),
    });
    let writes_to_left = |apps: &mut Apps| {
        apps.requests()
            .into_iter()
            .filter_map(|request| match request {
                Request::SetWindowFrames(frames, ..) => {
                    frames.into_iter().find(|(w, _)| *w == left).map(|(_, f)| f)
                }
                _ => None,
            })
            .collect::<Vec<_>>()
    };

    drag_to(&mut reactor, CGPoint::new(at.x + 50., at.y));
    assert_eq!(writes_to_left(&mut apps).len(), 1, "the first step is written");
    // Unanswered, so the next two steps leave it alone.
    drag_to(&mut reactor, CGPoint::new(at.x + 100., at.y));
    drag_to(&mut reactor, CGPoint::new(at.x + 150., at.y));
    assert!(writes_to_left(&mut apps).is_empty(), "one write in flight");

    reactor.handle_event(Event::MouseUp(MouseButton::Right));
    let last = writes_to_left(&mut apps);
    assert_eq!(last.len(), 1);
    assert!(
        (last[0].max().x - (start.max().x + 150.)).abs() < 2.,
        "the release writes where the gesture ended: {:?}",
        last[0]
    );
}

/// DR-16: a float flung past its fixed edge stops at the app's own minimum,
/// and the next press is judged against the window as it now is. Pressed in
/// the right half of what is left and dragged right, it grows from the right.
///
/// While rift drags a window it hears nothing back: the app's reports are
/// silenced and the drag's writes are never read back. So where an app that
/// refused part of the gesture left the window, only the window server knows.
/// The pointer-resize harness's `fling-back` caught the merged build judging
/// the next press against the frame from before the fling: the press fell in
/// that frame's left half, the left edge followed the pointer, and the app,
/// refusing to narrow, slid the whole window right.
#[test]
fn a_float_flung_to_its_minimum_grows_from_the_edge_under_the_next_press() {
    const APP_MIN: f64 = 300.0;
    let (mut apps, mut reactor, space, _screen, [left, _], [left_wsid, _]) = settled_pair();
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, left));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    let start = apps.windows[&left].frame;
    assert!(start.size.width > APP_MIN + 200., "room to fling: {start:?}");
    let press = |reactor: &mut Reactor, at: CGPoint| {
        reactor.handle_event(Event::ModifierMouseDown {
            button: MouseButton::Right,
            point: at,
            action: MouseDragAction::Resize,
            window: Some(left_wsid),
        });
    };

    // Flung left from the right half, well past the left edge. The app takes
    // every write and stops at its minimum, and none of what it reports
    // reaches rift. Nothing is pending at the release, as in the guest.
    apps.windows.get_mut(&left).unwrap().min_width = Some(APP_MIN);
    let at = CGPoint::new(start.origin.x + 0.75 * start.size.width, start.mid().y);
    press(&mut reactor, at);
    for step in 1..=6 {
        let dx = -(start.size.width + 200.) * f64::from(step) / 6.;
        drag_to(&mut reactor, CGPoint::new(at.x + dx, at.y));
        let _silenced = apps.simulate_events();
    }
    let kept = apps.windows[&left].frame;
    assert_eq!(
        kept.size.width, APP_MIN,
        "the app stopped at its minimum: {kept:?}"
    );
    crate::sys::window_server::set_live_frame_override(left_wsid, Some(kept));
    reactor.transaction_manager.clear_target_for_window(left_wsid);
    reactor.handle_event(Event::MouseUp(MouseButton::Right));
    apps.simulate_until_quiet(&mut reactor);

    // Straight back, pressed in the right half of the window as it now is.
    let at = CGPoint::new(kept.origin.x + 0.75 * kept.size.width, kept.mid().y);
    press(&mut reactor, at);
    drag_to(&mut reactor, CGPoint::new(at.x + 400., at.y));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_event(Event::MouseUp(MouseButton::Right));
    apps.simulate_until_quiet(&mut reactor);
    crate::sys::window_server::set_live_frame_override(left_wsid, None);

    let back = apps.windows[&left].frame;
    assert_eq!(back.origin.x, kept.origin.x, "the left edge stays put: {back:?}");
    assert!(
        (back.max().x - (kept.max().x + 400.)).abs() < 2.,
        "the right edge follows the pointer: {back:?}"
    );
}

/// The same fling with a write still pending at the release -- the app had not
/// taken rift's last frame, so the release cannot vouch for where the window
/// is -- and the next press after the settle: it is measured against where
/// the window server has the window, not the model's frame from before the
/// fling, which the silenced drag never updated.
#[test]
fn a_float_grabbed_after_the_settle_is_measured_where_the_window_server_has_it() {
    const APP_MIN: f64 = 300.0;
    let (mut apps, mut reactor, space, _screen, [left, _], [left_wsid, _]) = settled_pair();
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, left));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    let start = apps.windows[&left].frame;
    let press = |reactor: &mut Reactor, at: CGPoint| {
        reactor.handle_event(Event::ModifierMouseDown {
            button: MouseButton::Right,
            point: at,
            action: MouseDragAction::Resize,
            window: Some(left_wsid),
        });
    };

    apps.windows.get_mut(&left).unwrap().min_width = Some(APP_MIN);
    let at = CGPoint::new(start.origin.x + 0.75 * start.size.width, start.mid().y);
    press(&mut reactor, at);
    for step in 1..=6 {
        let dx = -(start.size.width + 200.) * f64::from(step) / 6.;
        drag_to(&mut reactor, CGPoint::new(at.x + dx, at.y));
        let _silenced = apps.simulate_events();
    }
    let kept = apps.windows[&left].frame;
    crate::sys::window_server::set_live_frame_override(left_wsid, Some(kept));
    // Released with rift's last write still in flight, and nothing heard.
    reactor.handle_event(Event::MouseUp(MouseButton::Right));
    let _silenced = apps.simulate_events();
    std::thread::sleep(super::super::pointer_drags::SETTLE + std::time::Duration::from_millis(50));

    let at = CGPoint::new(kept.origin.x + 0.75 * kept.size.width, kept.mid().y);
    press(&mut reactor, at);
    drag_to(&mut reactor, CGPoint::new(at.x + 400., at.y));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_event(Event::MouseUp(MouseButton::Right));
    apps.simulate_until_quiet(&mut reactor);
    crate::sys::window_server::set_live_frame_override(left_wsid, None);

    let back = apps.windows[&left].frame;
    assert_eq!(back.origin.x, kept.origin.x, "the left edge stays put: {back:?}");
    assert!(
        back.max().x > kept.max().x + 100.,
        "the right edge follows the pointer: {back:?}"
    );
}
