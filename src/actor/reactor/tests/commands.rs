//! What the commands carried over in the reactor port answer, and what they
//! do: a target out of range is a failure, not success (IC-02), a query does
//! not make what it asks about, `workspace destroy` (SP-14), and the layout
//! broadcast for the layout commands the engine port brought back (IC-12).

use std::collections::BTreeSet;

use test_log::test;

use super::*;
use crate::common::config::LayoutMode;
use crate::sys::screen::{ManagedDisplaySpaces, set_managed_display_spaces_override};

const SCREEN: CGRect = CGRect {
    origin: CGPoint { x: 0., y: 0. },
    size: CGSize { width: 1000., height: 1000. },
};

fn settled(count: usize) -> (Apps, Reactor, SpaceId) {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, SCREEN, space, 1, make_windows(count));
    (apps, reactor, space)
}

/// `space switch-to 99` with two desktops reported success and did nothing.
#[test]
fn switching_to_a_desktop_past_the_end_says_so() {
    let (_apps, mut reactor, space) = settled(1);
    set_managed_display_spaces_override(Some(vec![ManagedDisplaySpaces {
        display_uuid: "test-display-0".into(),
        spaces: vec![space, SpaceId::new(2)],
    }]));
    let error = reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::SwitchToSpace(99)))
        .expect_err("there is no 99th desktop");
    set_managed_display_spaces_override(None);
    assert!(error.contains("no macOS space 99"), "{error:?}");
}

/// `workspace switch 999` reported success and did nothing.
#[test]
fn switching_to_a_workspace_past_the_end_says_so() {
    let (_apps, mut reactor, _space) = settled(1);
    let error = reactor
        .handle_ipc_command(Command::Layout(LayoutCommand::SwitchToWorkspace(999)))
        .expect_err("there is no workspace 999");
    assert!(error.contains("no workspace 999"), "{error:?}");
    // One that exists still switches.
    assert_eq!(
        reactor.handle_ipc_command(Command::Layout(LayoutCommand::SwitchToWorkspace(1))),
        Ok(())
    );
}

/// `display focus --index 99` reported success and did nothing.
#[test]
fn focusing_a_display_that_is_not_there_says_so() {
    let (_apps, mut reactor, _space) = settled(1);
    let error = reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::FocusDisplay(
            DisplaySelector::Index(99),
        )))
        .expect_err("there is no display 99");
    assert!(error.contains("no display 99"), "{error:?}");
}

/// `query workspaces --space-id N` made, and saved, a workspace for any N on
/// `main`. Upstream's query reads the catalog without initialising it; this
/// pins that.
#[test]
fn querying_the_workspaces_of_an_unknown_desktop_makes_none() {
    let (_apps, mut reactor, _space) = settled(1);
    let unknown = SpaceId::new(424_242);
    let before = reactor.layout_manager.layout_engine.workspaces().workspaces.len();
    assert!(reactor.query_workspaces(Some(unknown)).is_empty());
    assert!(reactor.query_workspace_layouts(Some(unknown), None).is_empty());
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().workspaces.len(),
        before,
        "asking made a workspace"
    );
}

/// `workspace destroy` hands the windows to the left-hand neighbour (the
/// right-hand one for the first), activates it, forgets the destroyed one
/// for `workspace last`, and never destroys a desktop's last workspace
/// (SP-14).
#[test]
fn destroying_a_workspace_hands_its_windows_to_its_neighbour() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(3);
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, SCREEN, space, 1, make_windows(2));
    let ids = reactor.test_workspace_ids(space);
    assert_eq!(ids.len(), 3);
    let doomed = ids[1];
    let window = WindowId::new(1, 2);
    assert!(reactor.assign_test_window_to_workspace(space, window, doomed));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(space),
        Some(doomed)
    );

    assert_eq!(
        reactor.handle_ipc_command(Command::Layout(LayoutCommand::DestroyWorkspace)),
        Ok(())
    );
    apps.simulate_until_quiet(&mut reactor);

    let workspaces = reactor.layout_manager.layout_engine.workspaces();
    assert!(!workspaces.workspaces.contains_key(doomed), "destroyed");
    assert_eq!(
        workspaces.active_workspace(space),
        Some(ids[0]),
        "its left-hand neighbour"
    );
    assert_ne!(
        workspaces.last_workspace(space),
        Some(doomed),
        "forgotten for `workspace last`"
    );
    assert_eq!(reactor.state.windows.workspace_for_window(window), Some(ids[0]));
    assert!(reactor.layout_manager.layout_engine.is_window_tiled(window));

    // Down to one, which stays.
    reactor.handle_test_layout_command(LayoutCommand::DestroyWorkspace);
    reactor.handle_test_layout_command(LayoutCommand::DestroyWorkspace);
    assert_eq!(reactor.test_workspace_ids(space).len(), 1);
    assert_eq!(
        reactor.state.windows.workspace_for_window(window).map(|_| ()),
        Some(())
    );
}

fn kinds(broadcasts: &mut actor::Receiver<BroadcastEvent>) -> BTreeSet<&'static str> {
    std::iter::from_fn(|| broadcasts.try_recv().ok())
        .map(|(_, event)| event.kind().as_str())
        .collect()
}

/// The layout commands that move windows publish `layout_changed`, however
/// the engine words its answer: `balance`, a join and an unjoin answer
/// `changed: false` as upstream does, and are published by the frames they
/// move (IC-12).
#[test]
fn the_layout_commands_brought_back_publish_layout_changed() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![SCREEN], vec![Some(space)]));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Bsp,
    });
    reactor.handle_events(apps.make_app(1, make_windows(3)));
    apps.simulate_until_quiet(&mut reactor);
    let (tx, mut broadcasts) = actor::channel();
    reactor.communication_manager.event_broadcaster = tx;

    for command in [
        LayoutCommand::Rotate(rift_protocol::RotateDegrees::Ninety),
        LayoutCommand::Mirror(rift_protocol::MirrorAxis::X),
        LayoutCommand::ResizeWindowGrow(rift_protocol::ResizeOrientation::Horizontal),
        LayoutCommand::Balance,
        LayoutCommand::JoinWindow(Direction::Right),
        LayoutCommand::UnjoinWindows,
        LayoutCommand::ToggleWorkspaceLayout(vec![LayoutMode::Bsp, LayoutMode::Stack]),
    ] {
        let _ = kinds(&mut broadcasts);
        assert_eq!(
            reactor.handle_ipc_command(Command::Layout(command.clone())),
            Ok(()),
            "{command:?}"
        );
        apps.simulate_until_quiet(&mut reactor);
        let published = kinds(&mut broadcasts);
        assert!(
            published.contains("layout_changed"),
            "{command:?}: {published:?}"
        );
    }
}

/// A config reload re-sends the space switch's timing to the scripting
/// addition, which holds it inside Dock: that is how a changed setting takes,
/// and how `sa load`, which asks rift to reload, hands a fresh payload rift's
/// settings (SA-07, SA-09). The merged reactor's service update had lost it.
#[test]
fn a_config_reload_sends_the_space_switch_animation_to_the_addition() {
    use crate::sys::scripting_addition::test_hooks as sa;
    let (_apps, mut reactor) = test_context();
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.))],
        vec![Some(SpaceId::new(1))],
    ));
    sa::set_available(true);
    let mut config = reactor.config.clone();
    config.settings.space_switch_animation.enabled = true;
    config.settings.space_switch_animation.duration_ms = 200;
    reactor.handle_event(Event::ConfigUpdated(config));
    let sent = sa::space_switch_animations();
    sa::set_available(false);
    assert_eq!(sent, vec![0.2]);
}
