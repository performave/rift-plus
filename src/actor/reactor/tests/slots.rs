//! A window that leaves the layout for a moment comes back to its own slot.
//!
//! Minimising, hiding the app with Cmd+H and native fullscreen all leave the
//! window's leaf where it is, marked as not taking part: the arrangement skips
//! it, its neighbours share its room, and nothing is drawn for it. Coming back
//! lifts the mark, and the window is in its slot again with the shares it had.
//! This is upstream's participation (`0677b05`), which replaced the fork's
//! `fullscreen_slots.rs` snapshots and the minimise restore (port 6 of the
//! v0.8.6 sync; docs/upstream-sync-plan.md, (c)). rift's own fullscreen never
//! takes the window out at all, so it is held to the same standard.
//!
//! Every transition is run in every layout kind, with nothing in between, with
//! a desktop switch in between, and with a display attached and detached in
//! between: the matrix harness/fullscreen-slots drives live.

use test_log::test;

use super::*;
use crate::common::config::LayoutMode;

pub(super) const SCREEN: CGRect = CGRect {
    origin: CGPoint { x: 0., y: 0. },
    size: CGSize { width: 1200., height: 1000. },
};

/// A second display to the right, for the churn.
const ARRIVING: CGRect = CGRect {
    origin: CGPoint { x: 1200., y: 0. },
    size: CGSize { width: 1000., height: 800. },
};

pub(super) fn home() -> SpaceId { SpaceId::new(1) }

fn other_desktop() -> SpaceId { SpaceId::new(2) }

fn arriving_desktop() -> SpaceId { SpaceId::new(3) }

fn fullscreen_space() -> SpaceId { SpaceId::new(0x400000001) }

/// The window every transition but the app hide is aimed at: the second of
/// four in the tree, so a return at the insertion point (after the selection,
/// or at the end) lands somewhere else.
pub(super) fn target() -> WindowId { WindowId::new(1, 1) }

/// Both windows of the app a Cmd+H hides.
fn hidden_app() -> [WindowId; 2] { [WindowId::new(1, 1), WindowId::new(1, 2)] }

#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) enum Away {
    Minimise,
    Hide,
    NativeFullscreen,
    RiftFullscreen,
    RiftFullscreenWithinGaps,
}

#[derive(Clone, Copy, Debug)]
pub(super) enum Between {
    Nothing,
    DesktopSwitch,
    DisplayChurn,
}

impl Away {
    fn windows(self) -> Vec<WindowId> {
        match self {
            Away::Hide => hidden_app().to_vec(),
            _ => vec![target()],
        }
    }

    /// rift's own fullscreen keeps the window in the arrangement, covering
    /// the others; the rest take it out.
    fn leaves_the_arrangement(self) -> bool {
        !matches!(self, Away::RiftFullscreen | Away::RiftFullscreenWithinGaps)
    }
}

pub(super) struct Scene {
    pub(super) apps: Apps,
    pub(super) reactor: Reactor,
}

impl Scene {
    /// Four windows from three apps on `home`: one, then two from app 1 (the
    /// one Cmd+H hides), then one. The first window's share is widened, so the
    /// shares are not what a fresh insertion would make.
    pub(super) fn new(mode: LayoutMode) -> Scene {
        let (mut apps, mut reactor) = test_context();
        reactor.handle_event(space_state_event(vec![SCREEN], vec![Some(home())]));
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode,
        });
        apps.make_app_and_settle(&mut reactor, 2, make_windows(1));
        apps.make_app_and_settle(&mut reactor, 1, make_windows(2));
        apps.make_app_and_settle(&mut reactor, 3, make_windows(1));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(home(), WindowId::new(2, 1)));
        reactor.handle_test_layout_command(LayoutCommand::ResizeWindowGrow(
            rift_protocol::ResizeOrientation::Horizontal,
        ));
        apps.simulate_until_quiet(&mut reactor);
        Scene { apps, reactor }
    }

    pub(super) fn layout(&mut self) -> Vec<(WindowId, CGRect)> {
        let mut layout = test_layout(&mut self.reactor, home(), SCREEN);
        layout.sort_by_key(|(wid, _)| *wid);
        layout
    }

    pub(super) fn settle(&mut self) { self.apps.simulate_until_quiet(&mut self.reactor); }

    pub(super) fn wsid(&self, wid: WindowId) -> WindowServerId {
        self.reactor.test_window_server_id(wid)
    }

    pub(super) fn focus(&mut self, wid: WindowId) {
        self.reactor.handle_test_layout_event(LayoutEvent::WindowFocused(home(), wid));
    }

    /// rift's own fullscreen acts on the focused window, and in a scrolling
    /// layout focusing it scrolls the strip to show it: that is the camera,
    /// not the slot, so the arrangement to compare against is the one taken
    /// with the window already focused.
    pub(super) fn aim(&mut self, away: Away) {
        if matches!(away, Away::RiftFullscreen | Away::RiftFullscreenWithinGaps) {
            self.focus(target());
            self.settle();
        }
    }

    pub(super) fn go(&mut self, away: Away) {
        match away {
            Away::Minimise => {
                self.reactor.handle_event(Event::WindowMinimized(target()));
            }
            Away::Hide => {
                // As the window server and the app actor tell it: the windows
                // are ordered out, and the app actor reports each one as
                // minimised for as long as its app is hidden.
                for wid in hidden_app() {
                    let wsid = self.wsid(wid);
                    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
                    self.reactor.handle_event(Event::WindowServerHidden(wsid));
                }
                for wid in hidden_app() {
                    self.reactor.handle_event(Event::WindowMinimized(wid));
                }
            }
            Away::NativeFullscreen => {
                self.reactor.space_state.fullscreen_spaces.insert(fullscreen_space());
                let wsid = self.wsid(target());
                self.reactor.handle_event(Event::WindowServerAppeared(
                    wsid,
                    fullscreen_space(),
                    SpaceEventKind::Fullscreen,
                ));
            }
            Away::RiftFullscreen => {
                self.focus(target());
                self.reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
            }
            Away::RiftFullscreenWithinGaps => {
                self.focus(target());
                self.reactor
                    .handle_test_layout_command(LayoutCommand::ToggleFullscreenWithinGaps);
            }
        }
        self.settle();
    }

    pub(super) fn come_back(&mut self, away: Away) {
        match away {
            Away::Minimise => {
                self.reactor.handle_event(Event::WindowDeminiaturized(target()));
            }
            Away::Hide => {
                for wid in hidden_app() {
                    let wsid = self.wsid(wid);
                    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
                    self.reactor.handle_event(Event::WindowServerUnhidden(wsid));
                }
                for wid in hidden_app() {
                    self.reactor.handle_event(Event::WindowDeminiaturized(wid));
                }
            }
            Away::NativeFullscreen => {
                let wsid = self.wsid(target());
                self.reactor.handle_event(Event::WindowServerAppeared(
                    wsid,
                    home(),
                    SpaceEventKind::User,
                ));
                self.reactor.space_state.fullscreen_spaces.remove(&fullscreen_space());
            }
            Away::RiftFullscreen => {
                self.focus(target());
                self.reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
            }
            Away::RiftFullscreenWithinGaps => {
                self.focus(target());
                self.reactor
                    .handle_test_layout_command(LayoutCommand::ToggleFullscreenWithinGaps);
            }
        }
        self.settle();
    }

    pub(super) fn meanwhile(&mut self, between: Between) {
        match between {
            Between::Nothing => {}
            Between::DesktopSwitch => {
                self.reactor
                    .handle_event(space_state_event(vec![SCREEN], vec![Some(other_desktop())]));
                self.settle();
                self.reactor.handle_event(space_state_event(vec![SCREEN], vec![Some(home())]));
                self.settle();
            }
            Between::DisplayChurn => {
                self.reactor.handle_event(space_state_event(vec![SCREEN, ARRIVING], vec![
                    Some(home()),
                    Some(arriving_desktop()),
                ]));
                self.settle();
                self.reactor.handle_event(space_state_event(vec![SCREEN], vec![Some(home())]));
                self.settle();
            }
        }
    }
}

/// The whole round trip, asserted at each step.
pub(super) fn round_trip(mode: LayoutMode, away: Away, between: Between) {
    let mut scene = Scene::new(mode);
    scene.aim(away);
    let before = scene.layout();
    assert_eq!(before.len(), 4, "{mode:?}: four windows laid out to start with");
    fn engine(scene: &Scene) -> &LayoutEngine { &scene.reactor.layout_manager.layout_engine }

    scene.go(away);
    let gone = away.windows();
    let while_away = scene.layout();
    for wid in &gone {
        // The leaf stays where it was, whatever happens to its window.
        assert!(
            engine(&scene).windows_on_space_in_layout_order(home()).contains(wid),
            "{mode:?} {away:?} {between:?}: {wid:?} lost its leaf going away"
        );
        if away.leaves_the_arrangement() {
            assert!(
                while_away.iter().all(|(window, _)| window != wid),
                "{mode:?} {away:?} {between:?}: {wid:?} still has a tile while away"
            );
            assert!(
                !engine(&scene).is_window_tiled(*wid),
                "{mode:?} {away:?} {between:?}: {wid:?} still reads as tiled while away"
            );
        }
    }
    if away.leaves_the_arrangement() {
        assert_eq!(
            while_away.len(),
            4 - gone.len(),
            "{mode:?} {away:?} {between:?}: the rest are all still laid out"
        );
    } else {
        let covered = while_away
            .iter()
            .find(|(wid, _)| *wid == target())
            .map(|(_, frame)| *frame)
            .expect("rift's own fullscreen keeps the window laid out");
        let tiling = crate::layout_engine::utils::compute_tiling_area(
            SCREEN,
            &scene.reactor.config.settings.layout.gaps,
        );
        let expected = if away == Away::RiftFullscreen {
            SCREEN
        } else {
            tiling
        };
        assert!(
            covered.same_as(expected),
            "{mode:?} {away:?}: the window covers {covered:?}, not {expected:?}"
        );
    }

    scene.meanwhile(between);
    scene.come_back(away);

    assert_eq!(
        scene.layout(),
        before,
        "{mode:?} {away:?} {between:?}: back, every window is in its own slot with its old shares"
    );
    for wid in &gone {
        assert!(
            engine(&scene).is_window_tiled(*wid),
            "{mode:?} {away:?} {between:?}: {wid:?} is tiled again"
        );
    }
}

macro_rules! round_trips {
    ($($name:ident: $mode:ident, $away:ident;)*) => {
        $(
            #[test]
            fn $name() {
                for between in [Between::Nothing, Between::DesktopSwitch, Between::DisplayChurn] {
                    round_trip(LayoutMode::$mode, Away::$away, between);
                }
            }
        )*
    };
}

round_trips! {
    a_minimised_window_comes_back_to_its_slot_in_bsp: Bsp, Minimise;
    a_minimised_window_comes_back_to_its_slot_in_traditional: Traditional, Minimise;
    a_minimised_window_comes_back_to_its_slot_in_stack: Stack, Minimise;
    a_minimised_window_comes_back_to_its_slot_in_master_stack: MasterStack, Minimise;
    a_minimised_window_comes_back_to_its_slot_in_scrolling: Scrolling, Minimise;
    a_hidden_apps_windows_come_back_to_their_slots_in_bsp: Bsp, Hide;
    a_hidden_apps_windows_come_back_to_their_slots_in_traditional: Traditional, Hide;
    a_hidden_apps_windows_come_back_to_their_slots_in_stack: Stack, Hide;
    a_hidden_apps_windows_come_back_to_their_slots_in_master_stack: MasterStack, Hide;
    a_hidden_apps_windows_come_back_to_their_slots_in_scrolling: Scrolling, Hide;
    a_window_back_from_native_fullscreen_is_in_its_slot_in_bsp: Bsp, NativeFullscreen;
    a_window_back_from_native_fullscreen_is_in_its_slot_in_traditional: Traditional, NativeFullscreen;
    a_window_back_from_native_fullscreen_is_in_its_slot_in_stack: Stack, NativeFullscreen;
    a_window_back_from_native_fullscreen_is_in_its_slot_in_master_stack: MasterStack, NativeFullscreen;
    a_window_back_from_native_fullscreen_is_in_its_slot_in_scrolling: Scrolling, NativeFullscreen;
    rifts_own_fullscreen_gives_the_slot_back_in_bsp: Bsp, RiftFullscreen;
    rifts_own_fullscreen_gives_the_slot_back_in_traditional: Traditional, RiftFullscreen;
    rifts_own_fullscreen_gives_the_slot_back_in_stack: Stack, RiftFullscreen;
    rifts_own_fullscreen_gives_the_slot_back_in_master_stack: MasterStack, RiftFullscreen;
    rifts_own_fullscreen_gives_the_slot_back_in_scrolling: Scrolling, RiftFullscreen;
    fullscreen_within_gaps_gives_the_slot_back_in_bsp: Bsp, RiftFullscreenWithinGaps;
    fullscreen_within_gaps_gives_the_slot_back_in_traditional: Traditional, RiftFullscreenWithinGaps;
    fullscreen_within_gaps_gives_the_slot_back_in_stack: Stack, RiftFullscreenWithinGaps;
    fullscreen_within_gaps_gives_the_slot_back_in_master_stack: MasterStack, RiftFullscreenWithinGaps;
    fullscreen_within_gaps_gives_the_slot_back_in_scrolling: Scrolling, RiftFullscreenWithinGaps;
}

/// A layout command given while a window is away is not undone when it comes
/// back. On the fork a slot was a snapshot of the whole layout, and one older
/// than a command replayed what the command had changed: a slot recorded at a
/// plug, restored after Safari had been made fullscreen, put Safari back in
/// its tile (FS-08). The leaf never leaves the tree under participation, so
/// there is nothing older to go back to.
#[test]
fn a_layout_command_given_while_a_window_is_away_is_not_undone_by_its_return() {
    for mode in [
        LayoutMode::Bsp,
        LayoutMode::Traditional,
        LayoutMode::MasterStack,
    ] {
        let mut scene = Scene::new(mode);
        let other = WindowId::new(3, 1);
        scene.go(Away::Minimise);
        scene.focus(other);
        scene.reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
        scene.settle();
        let covers = |scene: &mut Scene| {
            scene
                .layout()
                .into_iter()
                .any(|(window, frame)| window == other && frame.same_as(SCREEN))
        };
        assert!(
            covers(&mut scene),
            "{mode:?}: the command must take, or this tests nothing"
        );

        scene.come_back(Away::Minimise);

        assert!(
            covers(&mut scene),
            "{mode:?}: the return undid the fullscreen made since"
        );
        assert!(scene.reactor.layout_manager.layout_engine.is_window_tiled(target()));
    }
}

/// A window opened while another is away goes in at the insertion point, and
/// the absent one's leaf stays where it was. On the fork the slot was read
/// back against a tree that had moved, and when the snapshot no longer matched
/// the window was re-anchored beside its old neighbour, a fallback that could
/// drop it into a neighbouring stack (FS-01).
#[test]
fn a_window_opened_while_one_is_away_leaves_its_slot_alone() {
    for mode in [
        LayoutMode::Bsp,
        LayoutMode::Traditional,
        LayoutMode::Stack,
        LayoutMode::MasterStack,
        LayoutMode::Scrolling,
    ] {
        let mut scene = Scene::new(mode);
        let in_order = |scene: &Scene| {
            scene
                .reactor
                .layout_manager
                .layout_engine
                .windows_on_space_in_layout_order(home())
        };
        let before = in_order(&scene);
        scene.go(Away::Minimise);
        scene.apps.make_app_and_settle(&mut scene.reactor, 4, make_windows(1));
        scene.come_back(Away::Minimise);

        let after: Vec<_> =
            in_order(&scene).into_iter().filter(|window| before.contains(window)).collect();
        assert_eq!(
            after, before,
            "{mode:?}: the four keep their order around the newcomer"
        );
        assert!(
            scene.layout().iter().any(|(window, _)| *window == target()),
            "{mode:?}: and the one that was away has its tile back"
        );
    }
}

/// A desktop that comes back under a new id brings its tree, and with it the
/// leaf of a window that is away. On the fork a slot was keyed on the desktop
/// and had to be moved to the new id by hand, or the window's return did not
/// match it (FS-06).
#[test]
fn a_window_away_follows_its_desktop_to_a_new_id() {
    for away in [Away::Minimise, Away::Hide, Away::NativeFullscreen] {
        let mut scene = Scene::new(LayoutMode::Bsp);
        let before = scene.layout();
        scene.go(away);
        let renumbered = SpaceId::new(7);
        let reactor = &mut scene.reactor;
        reactor.layout_manager.layout_engine.remap_space(
            &mut reactor.state.windows,
            home(),
            renumbered,
        );
        reactor.handle_event(space_state_event(vec![SCREEN], vec![Some(renumbered)]));
        scene.settle();
        for wid in away.windows() {
            assert!(
                scene
                    .reactor
                    .layout_manager
                    .layout_engine
                    .windows_on_space_in_layout_order(renumbered)
                    .contains(&wid),
                "{away:?}: {wid:?}'s leaf went with its desktop"
            );
        }
        if away == Away::NativeFullscreen {
            let wsid = scene.wsid(target());
            scene.reactor.handle_event(Event::WindowServerAppeared(
                wsid,
                renumbered,
                SpaceEventKind::User,
            ));
            scene.reactor.space_state.fullscreen_spaces.remove(&fullscreen_space());
            scene.settle();
        } else {
            scene.come_back(away);
        }
        let mut after = test_layout(&mut scene.reactor, renumbered, SCREEN);
        after.sort_by_key(|(wid, _)| *wid);
        assert_eq!(
            after, before,
            "{away:?}: back in its slot on the renumbered desktop"
        );
    }
}

/// Cmd+H orders the app's windows out before its app actor reports them
/// minimised, and an arrange in between finds tiles the window server is not
/// drawing on a shown desktop: ghosts, set aside by the ghost rule. Whichever
/// comes back first, the minimise or the order-in, the windows end in their
/// own slots, each waiting for the other.
#[test]
fn a_hidden_app_taken_for_ghosts_first_comes_back_to_its_slots() {
    use crate::sys::window_server::{set_visible_spaces_override, set_window_ordered_in_override};
    for mode in [LayoutMode::Bsp, LayoutMode::Traditional, LayoutMode::Stack] {
        for order_in_first in [false, true] {
            let mut scene = Scene::new(mode);
            let before = scene.layout();
            set_visible_spaces_override(Some(vec![home().get()]));
            for wid in hidden_app() {
                let wsid = scene.wsid(wid);
                set_window_ordered_in_override(wsid, Some(false));
                scene.reactor.handle_event(Event::WindowServerHidden(wsid));
            }
            scene.reactor.arrange_test(false, None);
            for wid in hidden_app() {
                assert!(
                    scene.reactor.state.windows.is_held_as_ghost(wid),
                    "{mode:?}: precondition, {wid:?} was taken for a ghost"
                );
                scene.reactor.handle_event(Event::WindowMinimized(wid));
            }
            scene.settle();

            let unhide = |scene: &mut Scene| {
                for wid in hidden_app() {
                    let wsid = scene.wsid(wid);
                    set_window_ordered_in_override(wsid, Some(true));
                    scene.reactor.handle_event(Event::WindowServerUnhidden(wsid));
                }
            };
            let unminimise = |scene: &mut Scene| {
                for wid in hidden_app() {
                    scene.reactor.handle_event(Event::WindowDeminiaturized(wid));
                }
            };
            if order_in_first {
                unhide(&mut scene);
                unminimise(&mut scene);
            } else {
                unminimise(&mut scene);
                assert!(
                    scene.layout().iter().all(|(wid, _)| !hidden_app().contains(wid)),
                    "{mode:?}: a window still ordered out gets no tile yet"
                );
                unhide(&mut scene);
            }
            scene.settle();
            for wid in hidden_app() {
                set_window_ordered_in_override(scene.wsid(wid), None);
            }
            set_visible_spaces_override(None);
            assert_eq!(
                scene.layout(),
                before,
                "{mode:?}, order-in first: {order_in_first}: back in their own slots"
            );
        }
    }
}
