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
