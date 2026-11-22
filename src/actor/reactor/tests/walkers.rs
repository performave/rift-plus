//! Everything that walks a layout tree leaves a window set aside alone.
//!
//! Under participation a minimised, hidden or fullscreened window keeps its
//! leaf (see `slots`), so whatever goes looking through a tree finds it there.
//! Upstream's own systems skip it; these pin the paths the fork relies on:
//! directional focus, the stack cycle, focusing a display, swaps, balance,
//! drop targets and their preview, the stack line, a stack's members as the
//! halo counts them, `query windows`' `is_tiled`, and the ghost rule. Each
//! sets a window aside and asserts the walker never lands on it.

use test_log::test;

use super::slots::{Scene, home, target};
use super::*;
use crate::common::config::LayoutMode;

const TREES: [LayoutMode; 4] = [
    LayoutMode::Bsp,
    LayoutMode::Traditional,
    LayoutMode::MasterStack,
    LayoutMode::Scrolling,
];

/// The scene with the target minimised: set aside, its leaf kept.
fn with_one_away(mode: LayoutMode) -> Scene {
    let mut scene = Scene::new(mode);
    scene.reactor.handle_event(Event::WindowMinimized(target()));
    scene.settle();
    assert!(
        scene
            .reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(home())
            .contains(&target()),
        "{mode:?}: precondition, the window set aside keeps its leaf"
    );
    scene
}

fn engine(scene: &Scene) -> &LayoutEngine { &scene.reactor.layout_manager.layout_engine }

fn others(scene: &Scene) -> Vec<WindowId> {
    engine(scene)
        .windows_on_space_in_layout_order(home())
        .into_iter()
        .filter(|window| *window != target())
        .collect()
}

#[test]
fn directional_focus_never_lands_on_a_window_set_aside() {
    for mode in TREES {
        let mut scene = with_one_away(mode);
        for start in others(&scene) {
            for direction in [
                Direction::Left,
                Direction::Right,
                Direction::Up,
                Direction::Down,
            ] {
                scene.focus(start);
                scene.reactor.handle_test_layout_command(LayoutCommand::MoveFocus(direction));
                assert_ne!(
                    engine(&scene).focused_window(),
                    Some(target()),
                    "{mode:?}: focus {direction:?} from {start:?} reached the window set aside"
                );
            }
        }
    }
}

/// LE-13's cycle steps through a stack's members, the hidden ones included,
/// but not one that is set aside.
#[test]
fn next_and_previous_window_skip_a_stack_member_set_aside() {
    let mut scene = with_one_away(LayoutMode::Stack);
    let start = others(&scene)[0];
    for command in [LayoutCommand::NextWindow, LayoutCommand::PrevWindow] {
        scene.focus(start);
        let mut seen = Vec::new();
        for _ in 0..6 {
            scene.reactor.handle_test_layout_command(command.clone());
            seen.extend(engine(&scene).focused_window());
        }
        assert!(
            !seen.contains(&target()),
            "{command:?} stepped onto the member set aside: {seen:?}"
        );
        assert!(
            seen.len() > 1,
            "{command:?} must step at all, or this tests nothing"
        );
    }
}

/// Focusing a display goes to its last-used window that is there, not to one
/// its workspace still lists while it is minimised.
#[test]
fn focusing_a_display_skips_a_window_set_aside() {
    let (mut reactor, left, _right) = display_focus_context();
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;
    reactor.add_test_app(1);
    let workspace = reactor.test_workspace(left, 0);
    let (away, there) = (WindowId::new(1, 1), WindowId::new(1, 2));
    for (window, x) in [(away, 100.), (there, 500.)] {
        let frame = CGRect::new(CGPoint::new(x, 100.), CGSize::new(300., 300.));
        let wsid = WindowServerId::new(100 + window.idx.get());
        reactor.add_test_window(window, wsid, Some(left), frame);
        reactor.state.windows.mark_window_visible(wsid);
        assert!(reactor.assign_test_window_to_workspace(left, window, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(left, window));
    }
    reactor.layout_manager.layout_engine.commit_workspace_focus(
        &mut reactor.state.windows,
        left,
        Some(away),
    );
    reactor.handle_event(Event::WindowMinimized(away));
    while raise_rx.try_recv().is_ok() {}

    reactor.handle_event(Event::Command(Command::Reactor(ReactorCommand::FocusDisplay(
        DisplaySelector::Index(0),
    ))));

    let raised = std::iter::from_fn(|| raise_rx.try_recv().ok())
        .filter_map(|(_, event)| match event {
            raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) => {
                focus_window.map(|(window, _)| window)
            }
            _ => None,
        })
        .collect::<Vec<_>>();
    assert_eq!(
        raised,
        vec![there],
        "the display's focus went to the window set aside"
    );
}

#[test]
fn a_window_set_aside_is_not_swapped_with() {
    for mode in TREES {
        let mut scene = with_one_away(mode);
        let before = scene.layout();
        let other = others(&scene)[0];
        scene
            .reactor
            .handle_test_layout_command(LayoutCommand::SwapWindows(other.into(), target().into()));
        scene.settle();
        assert_eq!(
            scene.layout(),
            before,
            "{mode:?}: a swap with a window set aside moved tiles"
        );
    }
}

/// Balance evens out the windows on screen (LE-11), counting nothing for a
/// leaf that is set aside, and keeps the share the absent window comes back
/// to. Counted, the windows on screen were left uneven; evened against zero,
/// the absent window would have come back at the five percent clamp.
#[test]
fn balance_weighs_only_the_windows_taking_part() {
    // The last window in, which shares its row with the one before it: set
    // aside but counted, it would keep the left-hand window to a third.
    let last = WindowId::new(3, 1);
    let mut away = Scene::new(LayoutMode::Bsp);
    away.reactor.handle_event(Event::WindowMinimized(last));
    away.settle();
    away.reactor.handle_test_layout_command(LayoutCommand::Balance);
    away.settle();

    let mut closed = Scene::new(LayoutMode::Bsp);
    closed.reactor.handle_event(Event::WindowDestroyed(last));
    closed.settle();
    closed.reactor.handle_test_layout_command(LayoutCommand::Balance);
    closed.settle();
    assert_eq!(
        away.layout(),
        closed.layout(),
        "balance with a window set aside must even out the rest as if it were not there"
    );

    away.reactor.handle_event(Event::WindowDeminiaturized(last));
    away.settle();
    let back = away
        .layout()
        .into_iter()
        .find_map(|(window, frame)| (window == last).then_some(frame))
        .expect("the window comes back with a tile");
    assert!(
        back.size.width > super::slots::SCREEN.size.width * 0.1
            && back.size.height > super::slots::SCREEN.size.height * 0.1,
        "the window came back squeezed: {back:?}"
    );
}

/// A window set aside is not there to drop onto, in any tree, and no preview
/// is drawn for it. Port 6 pinned it on the stack layout's members, which
/// upstream offered as targets; the fork offers a dragged window none of its
/// own stack's members, since each is given the stack's whole rect (DR-03),
/// so the stack layout now offers nothing at all.
#[test]
fn a_stack_member_set_aside_is_no_drop_target() {
    let stack_line = crate::common::config::StackLineSettings::default();
    for mode in TREES {
        let scene = with_one_away(mode);
        let source = others(&scene)[0];
        let engine = engine(&scene);
        let targets = engine.drop_scene_windows(home(), source);
        assert!(
            !targets.is_empty(),
            "{mode:?}: precondition, the tree offers targets"
        );
        assert!(
            !targets.contains(&target()),
            "{mode:?}: the window set aside is a drop target: {targets:?}"
        );
        assert!(
            engine
                .drop_preview_frame(
                    home(),
                    source,
                    target(),
                    crate::layout_engine::WindowDropAction::Swap,
                    super::slots::SCREEN,
                    None,
                    &stack_line,
                )
                .is_none(),
            "{mode:?}: a preview was drawn for a drop onto the window set aside"
        );
    }
    let scene = with_one_away(LayoutMode::Stack);
    let source = others(&scene)[0];
    assert!(
        engine(&scene).drop_scene_windows(home(), source).is_empty(),
        "a stack's members are not each other's drop targets"
    );
}

/// The stack line draws a tab per member taking part, and the halo counts a
/// stack's members the same way.
#[test]
fn the_stack_line_and_the_halo_count_no_member_set_aside() {
    let mut scene = with_one_away(LayoutMode::Stack);
    let gaps = scene.reactor.config.settings.layout.gaps.clone();
    let groups = scene.reactor.layout_manager.layout_engine.collect_group_containers(
        home(),
        super::slots::SCREEN,
        &gaps,
        Default::default(),
    );
    assert!(!groups.is_empty(), "precondition: the stack has a tab bar");
    for group in &groups {
        assert!(
            !group.window_ids.contains(&target()),
            "a tab for the member set aside: {:?}",
            group.window_ids
        );
    }
    let members = engine(&scene).stack_members_taking_part(home(), others(&scene)[0]);
    assert_eq!(
        members.len(),
        3,
        "the halo counts the three members there: {members:?}"
    );
    assert!(!members.contains(&target()));
}

/// `query windows` reports a window as tiled only while it takes part (IC-09);
/// one set aside is not reported as a tile on the desktop.
#[test]
fn query_windows_never_reports_a_window_set_aside_as_tiled() {
    for mode in TREES {
        let scene = with_one_away(mode);
        let windows = scene.reactor.query_windows(Some(home()));
        assert!(
            windows.iter().all(|window| !(window.id == target() && window.is_tiled)),
            "{mode:?}: the window set aside reads as tiled"
        );
        assert!(
            windows.iter().filter(|window| window.is_tiled).count() >= 3,
            "{mode:?}: the windows there still read as tiled"
        );
    }
}

/// A minimised window is ordered out on a shown desktop, as a ghost is, but
/// it has no tile to lose: the ghost rule leaves it to its own suspension, and
/// unminimising it brings it back.
#[test]
fn the_ghost_rule_leaves_a_window_set_aside_alone() {
    use crate::sys::window_server::{set_visible_spaces_override, set_window_ordered_in_override};
    let mut scene = with_one_away(LayoutMode::Bsp);
    let wsid = scene.wsid(target());
    set_window_ordered_in_override(wsid, Some(false));
    set_visible_spaces_override(Some(vec![home().get()]));
    scene.reactor.arrange_test(false, None);
    assert!(
        !scene.reactor.state.windows.is_held_as_ghost(target()),
        "a minimised window was taken for a ghost"
    );
    set_window_ordered_in_override(wsid, None);
    scene.reactor.handle_event(Event::WindowDeminiaturized(target()));
    scene.settle();
    set_visible_spaces_override(None);
    assert!(engine(&scene).is_window_tiled(target()));
}
