//! The reactor's side of what the CLI and subscribers rely on: what a
//! command's reply says (IC-02), what `query metrics` reports (IC-03), and
//! which events are still published.

use std::collections::BTreeSet;

use test_log::test;

use super::*;
use crate::common::config::LayoutMode;

const SCREEN: CGRect = CGRect {
    origin: CGPoint { x: 0., y: 0. },
    size: CGSize { width: 1200., height: 1000. },
};

fn settled(count: usize) -> (Apps, Reactor, SpaceId) {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, SCREEN, space, 1, make_windows(count));
    (apps, reactor, space)
}

/// A command that ran answers success. Most of this file is about the ones
/// that did not, so the reply has to be shown to tell them apart.
#[test]
fn a_command_that_ran_reports_success() {
    let (_apps, mut reactor, _space) = settled(2);
    assert_eq!(
        reactor.handle_ipc_command(Command::Layout(LayoutCommand::ToggleOrientation)),
        Ok(())
    );
    assert_eq!(
        reactor.handle_ipc_command(Command::Reactor(ReactorCommand::Debug)),
        Ok(())
    );
}

/// The fork's commands whose machinery is not on the merged reactor and
/// layout engine yet still parse and reach the reactor, and answer that they
/// did nothing and which sync port brings them back. Each port deletes its
/// rows here with its arm in `ipc_reply::not_ported`.
#[test]
fn a_command_not_ported_yet_says_which_port_brings_it_back() {
    let (_apps, mut reactor, _space) = settled(2);
    let pending = [
        (
            Command::Layout(LayoutCommand::Rotate(rift_protocol::RotateDegrees::Ninety)),
            "sync port 5",
        ),
        (
            Command::Layout(LayoutCommand::Mirror(rift_protocol::MirrorAxis::X)),
            "sync port 5",
        ),
        (
            Command::Layout(LayoutCommand::ToggleWorkspaceLayout(vec![
                LayoutMode::Bsp,
                LayoutMode::Stack,
            ])),
            "sync port 5",
        ),
        (Command::Layout(LayoutCommand::DestroyWorkspace), "sync port 5"),
        (Command::Reactor(ReactorCommand::SwitchToSpace(1)), "sync port 9"),
        (
            Command::Reactor(ReactorCommand::MoveWindowToSpace { index: 1, follow: false }),
            "sync port 9",
        ),
        (Command::Reactor(ReactorCommand::CreateSpace), "sync port 9"),
        (Command::Reactor(ReactorCommand::DestroySpace), "sync port 9"),
        (
            Command::Reactor(ReactorCommand::RestoreDepartureLayout),
            "sync port 9",
        ),
    ];
    for (command, port) in pending {
        let error = reactor
            .handle_ipc_command(command.clone())
            .expect_err(&format!("{command:?} has nothing to run on"));
        assert!(
            error.contains(port) && error.contains("did nothing"),
            "{command:?}: {error:?}"
        );
    }
}

/// A desktop handed back to macOS leaves the layout commands nothing to act
/// on. Answered with silence, that reads as an app refusing to tile.
#[test]
fn a_layout_command_on_a_space_rift_does_not_manage_says_so() {
    let (_apps, mut reactor, space) = settled(2);
    assert_eq!(
        reactor.handle_ipc_command(Command::Reactor(ReactorCommand::ToggleSpaceActivated)),
        Ok(())
    );
    assert!(
        !reactor.is_space_active(space),
        "precondition: the space is handed back"
    );

    let error = reactor
        .handle_ipc_command(Command::Layout(LayoutCommand::ToggleOrientation))
        .expect_err("no managed space to act on");
    assert!(
        error.contains("not managing this space") && error.contains("toggle-activated"),
        "{error:?}"
    );
}

/// While macOS is still changing the displays, layout commands are dropped
/// rather than run against screens about to be replaced. Dropped is not done.
#[test]
fn a_command_dropped_while_the_displays_change_says_so() {
    let (_apps, mut reactor, _space) = settled(2);
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    assert!(
        reactor.refreshes_blocked(),
        "precondition: the topology is unstable"
    );

    let error = reactor
        .handle_ipc_command(Command::Layout(LayoutCommand::ToggleOrientation))
        .expect_err("the command was dropped");
    assert!(error.contains("finish changing the displays"), "{error:?}");
}

/// Nor did a trace recording that could not be started: the file is made
/// before anything is recorded, and a path that cannot be written answers
/// that instead of panicking the reactor.
#[test]
fn a_trace_that_cannot_be_written_says_so() {
    let mut reactor = test_reactor();
    let error = reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::RecordTrace {
            path: Some("/nonexistent/rift.trace".into()),
        }))
        .expect_err("there is no such directory");
    assert!(error.contains("could not record a trace"), "{error:?}");
    assert_eq!(
        reactor.handle_ipc_command(Command::Reactor(ReactorCommand::RecordTrace { path: None })),
        Ok(()),
        "stopping when nothing records is not an error"
    );
}

/// A flight-recorder dump that could not be written did nothing either.
#[test]
fn a_flight_recorder_dump_that_cannot_be_written_says_so() {
    let mut reactor = test_reactor();
    let error = reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::DumpTrace {
            path: "/nonexistent/rift-flight-recorder.trace".into(),
        }))
        .expect_err("there is no such directory");
    assert!(error.contains("could not dump the flight recorder"), "{error:?}");
}

/// An error recorded for one command is not carried into the next one's
/// reply: each reply describes its own command.
#[test]
fn a_failure_does_not_leak_into_the_next_reply() {
    let (_apps, mut reactor, _space) = settled(2);
    assert!(
        reactor
            .handle_ipc_command(Command::Reactor(ReactorCommand::CreateSpace))
            .is_err()
    );
    assert_eq!(
        reactor.handle_ipc_command(Command::Layout(LayoutCommand::ToggleOrientation)),
        Ok(())
    );
}

/// `query metrics` names the version of the rift answering, which is how
/// `rift status` tells a running rift older than the binary asking (IC-03).
#[test]
fn metrics_name_the_running_version() {
    let reactor = test_reactor();
    assert_eq!(
        reactor.query_metrics()["version"],
        serde_json::json!(env!("CARGO_PKG_VERSION"))
    );
}

fn kinds(broadcasts: &mut actor::Receiver<BroadcastEvent>) -> BTreeSet<&'static str> {
    std::iter::from_fn(|| broadcasts.try_recv().ok())
        .map(|(_, event)| event.kind().as_str())
        .collect()
}

/// Every event kind a subscriber can ask for by name is still published,
/// each by the change that has always published it. The broadcasts ride on
/// flags set deep in the reactor; the last merge nearly turned every layout
/// broadcast off with nothing in the diff to show for it (IC-12).
#[test]
fn every_event_kind_a_subscriber_names_is_still_published() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![SCREEN], vec![Some(space)]));
    let (tx, mut broadcasts) = actor::channel();
    reactor.communication_manager.event_broadcaster = tx;

    reactor.handle_events(apps.make_app(1, make_windows(3)));
    apps.simulate_until_quiet(&mut reactor);
    let opened = kinds(&mut broadcasts);
    assert!(opened.contains("windows_changed"), "{opened:?}");
    assert!(opened.contains("layout_changed"), "{opened:?}");

    reactor.handle_event(Event::WindowTitleChanged(WindowId::new(1, 1), "Renamed".into()));
    let renamed = kinds(&mut broadcasts);
    assert!(renamed.contains("window_title_changed"), "{renamed:?}");

    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    reactor.handle_event(Event::WindowServerFocusChanged(WindowId::new(1, 2), space));
    let focused = kinds(&mut broadcasts);
    assert!(focused.contains("focused_window_changed"), "{focused:?}");

    reactor.handle_test_layout_command(LayoutCommand::Ascend);
    let ascended = kinds(&mut broadcasts);
    assert!(ascended.contains("selection_changed"), "{ascended:?}");

    reactor.handle_test_layout_command(LayoutCommand::ToggleStack);
    apps.simulate_until_quiet(&mut reactor);
    let stacked = kinds(&mut broadcasts);
    assert!(stacked.contains("stacks_changed"), "{stacked:?}");
    assert!(stacked.contains("layout_changed"), "{stacked:?}");

    reactor.handle_test_layout_command(LayoutCommand::NextWorkspace(None));
    let switched = kinds(&mut broadcasts);
    assert!(switched.contains("workspace_changed"), "{switched:?}");
}
