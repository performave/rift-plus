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
